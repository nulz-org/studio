"""Official Nissan/Infiniti VQ HR workbench plugin built strictly on the public Plugin API."""

from __future__ import annotations

import math
from typing import Any, Mapping

from tools.can_dashboard.events import EventRecord
from tools.can_dashboard.extensions import (
    MenuContribution,
    MenuItemSpec,
    StatusPillSpec,
)
from tools.can_dashboard.plugins.api import (
    PLUGIN_API_VERSION,
    AxisBindingRule,
    EventRule,
    EventRuleProvider,
    McpExtensionProvider,
    PluginManifest,
    PresetProvider,
)
from tools.can_dashboard.plugins.host import PluginContext, UiPluginContext
from tools.can_dashboard.plugins.vq_hr.data_pack import (
    VqDataPack,
    discover_default_data_pack,
)
from tools.can_dashboard.plugins.vq_hr.protocol import VqTelemetryV3Protocol
from tools.can_dashboard.rom.checksums import HitachiSh705xChecksumProvider
from tools.can_dashboard.virtuals import VirtualParam
from tools.can_dashboard.workspace import SessionPreset

VQ_HR_PLUGIN_ID = "vq_hr"
VQ_HR_PLUGIN_VERSION = "1.0.0"
KNOCK_RETARD_THRESHOLD_DEG = 1e-4


class _VqKnockEventRule(EventRule):
    rule_id = "vq_hr.knock"
    event_kinds = ("Knock",)

    def __init__(self) -> None:
        self._active: bool | None = None

    def reset(self) -> None:
        self._active = None

    def observe(self, time_s: float, model: Any) -> tuple[EventRecord, ...]:
        knock_count = model.value("knock_count_latched")
        knock_timing = model.value("knock_timing_state")
        has_signal = (
            isinstance(knock_count, (int, float)) and math.isfinite(knock_count)
        ) or (
            isinstance(knock_timing, (int, float)) and math.isfinite(knock_timing)
        )
        if not has_signal:
            return ()
        active = (
            isinstance(knock_count, (int, float))
            and math.isfinite(knock_count)
            and knock_count > 0
        ) or (
            isinstance(knock_timing, (int, float))
            and math.isfinite(knock_timing)
            and knock_timing < -KNOCK_RETARD_THRESHOLD_DEG
        )
        if self._active is None:
            self._active = active
            return ()
        if active != self._active:
            self._active = active
            return (
                EventRecord(
                    time=time_s,
                    kind="Knock",
                    label="Knock retard begins" if active else "Knock retard ends",
                    source="auto",
                ),
            )
        return ()


class _VqSelectedMapEventRule(EventRule):
    rule_id = "vq_hr.selected_map"
    event_kinds = ("MAP",)

    def __init__(self) -> None:
        self._selected_map: int | None = None

    def reset(self) -> None:
        self._selected_map = None

    def observe(self, time_s: float, model: Any) -> tuple[EventRecord, ...]:
        selected_map = getattr(model, "selected_map", None)
        if not isinstance(selected_map, int):
            return ()
        if self._selected_map is None:
            self._selected_map = selected_map
            return ()
        if selected_map != self._selected_map:
            previous = self._selected_map
            self._selected_map = selected_map
            return (
                EventRecord(
                    time=time_s,
                    kind="MAP",
                    label=f"MAP {previous} to MAP {selected_map}",
                    source="auto",
                ),
            )
        return ()


class _VqLaunchControlEventRule(EventRule):
    rule_id = "vq_hr.launch_control"
    event_kinds = ("Launch Control",)

    def __init__(self) -> None:
        self._phase: str | None = None

    def reset(self) -> None:
        self._phase = None

    def observe(self, time_s: float, model: Any) -> tuple[EventRecord, ...]:
        phase = model.value("rolling_launch_phase")
        if not isinstance(phase, str) or not phase:
            return ()
        normalized = phase.strip().upper()
        if self._phase is None:
            self._phase = normalized
            return ()
        if normalized != self._phase:
            self._phase = normalized
            return (
                EventRecord(
                    time=time_s,
                    kind="Launch Control",
                    label=f"Launch Control {normalized.lower()}",
                    source="auto",
                ),
            )
        return ()


class VqEventRuleProvider(EventRuleProvider):
    """VQ HR auto-event detector rules (Knock, MAP switch, Launch Control)."""

    provider_id = "vq_hr.events"
    display_name = "VQ HR Auto-Event Rules"
    event_kinds = ("Knock", "MAP", "Launch Control")

    def create_rules(self) -> tuple[EventRule, ...]:
        return (
            _VqKnockEventRule(),
            _VqSelectedMapEventRule(),
            _VqLaunchControlEventRule(),
        )


class VqPresetProvider(PresetProvider):
    """VQ HR starter workspace presets, default virtuals, descriptions, and aliases."""

    provider_id = "vq_hr.presets"
    display_name = "VQ HR Workspace Presets"
    default_preset_id = "vq-hr-standard"

    def presets(self) -> tuple[SessionPreset, ...]:
        from tools.can_dashboard import presets as vq_presets

        return vq_presets.builtin_presets()

    def default_virtuals(self) -> tuple[VirtualParam, ...]:
        from tools.can_dashboard import presets as vq_presets

        return vq_presets.default_virtuals()

    def channel_descriptions(self) -> Mapping[str, str]:
        from tools.can_dashboard import descriptions as vq_descriptions

        return vq_descriptions.CHANNEL_DESCRIPTIONS

    def channel_aliases(self) -> Mapping[str, str]:
        from tools.can_dashboard import channels as dashboard_channels

        return dashboard_channels.EXPLICIT_ALIASES


class VqMcpExtensionProvider(McpExtensionProvider):
    """VQ HR MCP repo proxies (vq_kb, vq_consult) and domain prompt fragment."""

    extension_id = "vq_hr.mcp"
    display_name = "VQ HR Repository & Calibration Context"

    def build_readonly_servers(self, agent_settings: Any) -> Mapping[str, Any]:
        from tools.can_dashboard.mcp.repo_proxy import (
            build_optional_repo_servers,
            detect_repo_root,
        )

        root = detect_repo_root(getattr(agent_settings, "repo_root", ""))
        return build_optional_repo_servers(
            root,
            expose_vq_kb=bool(getattr(agent_settings, "expose_vq_kb", True)),
            expose_vq_consult=bool(getattr(agent_settings, "expose_vq_consult", True)),
        )

    def system_prompt_fragment(self, agent_settings: Any = None) -> str:
        del agent_settings
        return (
            "Active vehicle profile: Hitachi SH7058/SH7059 ROM calibration and "
            "CAN Telemetry v3 for Nissan/Infiniti VQ HR engines. "
            "Never claim an image was flashed; flashing to hardware still requires "
            "`make preflash` qualification."
        )


VQ_QH0_AXIS_RULES: tuple[AxisBindingRule, ...] = (
    AxisBindingRule(
        rule_id="vq_hr.qh0_flow_qty_pct",
        channel_key="alpha_n_flow",
        units_all=("qh0 flow quantity", "%"),
        scale_expr="100 / 256",
        priority=10,
    ),
    AxisBindingRule(
        rule_id="vq_hr.qh0_flow_qty_raw",
        channel_key="alpha_n_flow",
        units_all=("qh0 flow quantity",),
        scale_expr="1",
        priority=20,
    ),
    AxisBindingRule(
        rule_id="vq_hr.qh0_flow_pot_pct",
        channel_key="request_flow",
        units_all=("qh0 flow potential", "%"),
        scale_expr="100 / 65536",
        priority=10,
    ),
    AxisBindingRule(
        rule_id="vq_hr.qh0_flow_pot_raw",
        channel_key="request_flow",
        units_all=("qh0 flow potential",),
        scale_expr="1",
        priority=20,
    ),
)


def create_live_feed_publisher(*args: Any, **kwargs: Any) -> Any:
    """Create the legacy RomRaider UDP live-feed publisher contributed by the VQ HR plugin."""
    from tools.can_dashboard.live_feed import LiveFeedPublisher

    return LiveFeedPublisher(*args, **kwargs)


class VqHrPlugin:
    """Reference VQ HR plugin using strictly public ``PluginContext`` and ``UiPluginContext`` APIs."""

    manifest = PluginManifest(
        plugin_id=VQ_HR_PLUGIN_ID,
        name="Nissan/Infiniti VQ HR",
        version=VQ_HR_PLUGIN_VERSION,
        api_version=PLUGIN_API_VERSION,
        description=(
            "VQ HR CAN Telemetry v3, Dynamic Watch (0x6F9), stock CAN context, "
            "Hitachi SH705x checksums, QH0 tracker rules, VQ presets/events, and repo MCP proxies."
        ),
        capabilities=(
            "protocol",
            "checksum",
            "axis_binding",
            "event_rule",
            "preset",
            "mcp_extension",
            "menu",
            "settings_section",
        ),
        builtin=True,
        source="builtin",
    )

    def __init__(self, *, data_pack: VqDataPack | None = None) -> None:
        self.data_pack: VqDataPack = data_pack or discover_default_data_pack()
        self.protocol = VqTelemetryV3Protocol(data_pack=self.data_pack)

    def register_core(self, ctx: PluginContext) -> None:
        ctx.register_protocol(self.protocol)
        ctx.register_checksum(HitachiSh705xChecksumProvider())
        for rule in VQ_QH0_AXIS_RULES:
            ctx.register_axis_binding(rule)
        ctx.register_event_rule(VqEventRuleProvider())
        ctx.register_preset(VqPresetProvider())
        ctx.register_mcp_extension(VqMcpExtensionProvider())

    def register_ui(self, ctx: UiPluginContext) -> None:
        """Mount VQ HR ECU toolbar, Settings section, status bar segments, and Protocol Info rows."""
        from PySide6.QtGui import QAction
        from PySide6.QtWidgets import (
            QCheckBox,
            QFormLayout,
            QLabel,
            QLineEdit,
            QToolButton,
            QVBoxLayout,
            QWidget,
        )

        from tools.can_dashboard.cli import parse_standard_can_id
        from tools.can_dashboard.controller import schema_status
        from tools.can_dashboard.extensions import SettingsSectionSpec
        from tools.can_dashboard.qt_ui.theme import configure_form_layout

        window = ctx.window
        vq_toolbar = (
            window.ensure_plugin_toolbar("vq_hr", "VQ HR ECU")
            if hasattr(window, "ensure_plugin_toolbar")
            else None
        )
        if vq_toolbar is not None and hasattr(window, "act_stream"):
            window.act_stream.setVisible(True)
            if hasattr(window, "add_toolbar_action_button"):
                window.stream_btn = window.add_toolbar_action_button(
                    vq_toolbar, window.act_stream
                )
            else:
                if window.act_stream not in vq_toolbar.actions():
                    vq_toolbar.addAction(window.act_stream)
                window.stream_btn = vq_toolbar.widgetForAction(window.act_stream)

        # Mount Watch as a native QAction button so QToolBar overflow extension ('>>') works cleanly.
        watch_action = QAction("Watch: OFF", window)
        watch_action.setToolTip("Configure ECU Dynamic Watch (0x6F9)")
        watch_action.triggered.connect(window.open_dynamic_watch_quick_menu)
        watch_btn: QToolButton | None = None
        if vq_toolbar is not None:
            if hasattr(window, "add_toolbar_action_button"):
                watch_btn = window.add_toolbar_action_button(vq_toolbar, watch_action)
            else:
                vq_toolbar.addAction(watch_action)
                w = vq_toolbar.widgetForAction(watch_action)
                watch_btn = w if isinstance(w, QToolButton) else None
            if watch_btn is not None:
                watch_btn.setObjectName("PageSwitchBtn")
                watch_btn.setProperty("dropdown_indicator", True)
                watch_btn.setToolButtonStyle(
                    watch_btn.toolButtonStyle().ToolButtonTextOnly
                )
        window.map_badge = None
        window.page_switch_btn = watch_btn

        state: dict[str, Any] = {
            "watch_action": watch_action,
            "page_switch_btn": watch_btn,
            "last_page_sig": None,
        }

        def _sync_chrome(view: Any, theme: Any) -> None:
            del view
            if window.plugin_host.get_plugin(VQ_HR_PLUGIN_ID) is None:
                state["page_switch_btn"] = None
                return
            btn = state["page_switch_btn"]
            if btn is not None and getattr(window, "page_switch_btn", None) is not btn:
                state["page_switch_btn"] = None
                btn = None
            if btn is None:
                return
            in_replay = window.controller.player is not None
            watch_gen = getattr(window.controller.model, "watch_active_generation", None)
            watch_label = window.controller.watch_metric("watch_status") or "OFF"
            page_sig = (theme.name, watch_gen, watch_label, in_replay)
            if page_sig != state["last_page_sig"]:
                state["last_page_sig"] = page_sig
                watch_action.setVisible(not in_replay)
                watch_action.setText(f"Watch: {watch_label}")
                btn.setText(f"Watch: {watch_label}")

        def _on_theme(_theme: Any) -> None:
            state["last_page_sig"] = None
            if window.plugin_host.get_plugin(VQ_HR_PLUGIN_ID) is None:
                state["page_switch_btn"] = None
                return

        def _on_menu_state(actions: Mapping[str, Any]) -> None:
            if window.plugin_host.get_plugin(VQ_HR_PLUGIN_ID) is None:
                return
            act = actions.get("ch.dynpage")
            if act is not None:
                watch_label = window.controller.watch_metric("watch_status") or "OFF"
                label = f"ECU Dynamic Watch ({watch_label})..."
                if act.text() != label:
                    act.setText(label)

        def _status_bar_segments(view: Any, theme: Any) -> list[tuple[str, str]]:
            if window.plugin_host.get_plugin(VQ_HR_PLUGIN_ID) is None:
                return []
            if not view.source_active and window.controller.player is None:
                return []
            segs: list[tuple[str, str]] = []
            model = window.controller.model
            if view.status.label == "SCHEMA MISMATCH":
                segs.append(
                    (
                        f'<span style="color:{theme.red};font-weight:700;">SCHEMA MISMATCH</span>',
                        f"Protocol:   {view.schema_text}",
                    )
                )
            elif model.protocol_version is not None and model.schema_crc16 is not None:
                segs.append(
                    (
                        f'<span style="color:{theme.muted};">v{model.protocol_version} '
                        f'<b style="color:{theme.soft};">0x{model.schema_crc16:04X}</b></span>',
                        f"Protocol:   v{model.protocol_version} / 0x{model.schema_crc16:04X} (ID 0x{window._can_id:03X})",
                    )
                )
            watch_label = window.controller.watch_metric("watch_status") or "OFF"
            if watch_label != "OFF":
                segs.append(
                    (
                        f'<span style="color:{theme.muted};">Watch '
                        f'<b style="color:{theme.soft};">{watch_label}</b></span>',
                        f"Dynamic Watch: {watch_label}",
                    )
                )
            return segs

        def _protocol_info_rows() -> tuple[list[tuple[str, str]], str]:
            if window.plugin_host.get_plugin(VQ_HR_PLUGIN_ID) is None:
                return ([], "")
            ctrl = window.controller
            model = ctrl.model
            stats = model.stats(ctrl.clock.monotonic())
            decoder = getattr(model, "decoder", None)
            if decoder is None:
                return ([], "")
            expected = decoder.expected_identity
            received = decoder.reported_identity
            exp_text = f"VQ HR Telemetry v{expected[0]} / 0x{expected[1]:04X}"
            rec_text = (
                f"v{received[0]} / 0x{received[1]:04X}"
                if received is not None
                else "waiting"
            )
            watch_status = ctrl.watch_metric("watch_status") or "OFF"
            watch_echo = ctrl.watch_metric("watch_echo") or "--"
            cmd_status = model.value("cmd_status") or "--"
            rows = [
                ("Protocol / Decoder", exp_text),
                ("Reported ECU identity", rec_text),
                ("Schema verification", f"{schema_status(model)} (mismatch {stats.schema_mismatches})"),
                ("Telemetry CAN IDs", f"0x{model.can_id:03X}..0x{model.can_id + 9:03X} (ctrl 0x{model.can_id + 0x0F:03X})"),
                ("ECU Dynamic Watch", f"{watch_status} (echo: {watch_echo}, cmd: {cmd_status})"),
                ("Group rate", f"{stats.snapshot_hz:.1f} Hz (loss {stats.missed_snapshots}, incomplete {stats.incomplete_groups})"),
            ]
            note = (
                "VQ HR Telemetry v3 schema CRC is verified continuously against the ECU stream."
            )
            return (rows, note)

        def _build_vq_settings_page(parent: QWidget) -> QWidget:
            page = QWidget(parent)
            outer = QVBoxLayout(page)
            outer.setContentsMargins(6, 4, 6, 4)
            outer.setSpacing(10)
            hdr = QLabel("VQ HR Telemetry Protocol", page)
            hdr.setStyleSheet("font-size: 13px; font-weight: 600; padding-bottom: 2px;")
            outer.addWidget(hdr)
            hint = QLabel(
                "Hitachi SH7058/SH7059 custom CAN telemetry (base ID + 10 stream frames, control frame +0x0F).",
                page,
            )
            hint.setProperty("role", "muted")
            hint.setWordWrap(True)
            outer.addWidget(hint)
            form = configure_form_layout(QFormLayout(), spacing=9)
            can_id_edit = QLineEdit(f"0x{window._can_id:03X}", page)
            can_id_edit.setPlaceholderText("0x6F0")
            form.addRow("Base CAN Frame ID:", can_id_edit)
            auto_check = QCheckBox("AUTO \u00b7 ECU EEPROM telemetry autostart", page)
            auto_check.setChecked(bool(window.controller.model.telemetry_autostart_enabled))
            form.addRow("", auto_check)
            outer.addLayout(form)
            outer.addStretch(1)
            page.can_id_edit = can_id_edit  # type: ignore[attr-defined]
            page.auto_check = auto_check  # type: ignore[attr-defined]
            return page

        def _validate_vq_settings(page: QWidget) -> None:
            can_id_edit = getattr(page, "can_id_edit", None)
            if can_id_edit is not None:
                parse_standard_can_id(can_id_edit.text().strip())

        def _apply_vq_settings(page: QWidget) -> None:
            can_id_edit = getattr(page, "can_id_edit", None)
            if can_id_edit is not None:
                window._can_id = parse_standard_can_id(can_id_edit.text().strip())
            auto_check = getattr(page, "auto_check", None)
            if auto_check is not None:
                want_auto = bool(auto_check.isChecked())
                if want_auto != bool(window.controller.model.telemetry_autostart_enabled):
                    window.controller.toggle_autostart()

        ctx.register_settings_section(
            SettingsSectionSpec(
                section_id="vq_hr.telemetry",
                title="VQ HR",
                order=50,
                factory=_build_vq_settings_page,
                validate=_validate_vq_settings,
                on_apply=_apply_vq_settings,
            )
        )
        ctx.register_menu(
            MenuContribution(
                menu_id="tools",
                title="Tools",
                items=(
                    MenuItemSpec(
                        item_id="ch.dynpage",
                        action_id="ch.dynpage",
                        label="ECU Dynamic Watch...",
                        shortcut="Alt+P",
                        order=40,
                        handler=window.open_dynamic_page_dialog,
                    ),
                ),
            )
        )

        def _cleanup_ui() -> None:
            if hasattr(window, "unregister_chrome_sync_listener"):
                window.unregister_chrome_sync_listener(_sync_chrome)
            if hasattr(window, "unregister_theme_listener"):
                window.unregister_theme_listener(_on_theme)
            if hasattr(window, "unregister_menu_state_listener"):
                window.unregister_menu_state_listener(_on_menu_state)
            if hasattr(window, "unregister_status_bar_contributor"):
                window.unregister_status_bar_contributor(_status_bar_segments)
            if hasattr(window, "unregister_protocol_info_contributor"):
                window.unregister_protocol_info_contributor(_protocol_info_rows)
            if hasattr(window, "set_dynamic_watch_ui_available"):
                window.set_dynamic_watch_ui_available(False)
            if hasattr(window, "act_stream"):
                window.act_stream.setVisible(False)
            if hasattr(window, "stream_btn"):
                window.stream_btn = None
            if hasattr(window, "page_switch_btn"):
                window.page_switch_btn = None
            if hasattr(window, "map_badge"):
                window.map_badge = None
            if hasattr(window, "remove_plugin_toolbar"):
                window.remove_plugin_toolbar("vq_hr")
            state["page_switch_btn"] = None

        ctx.add_cleanup(_cleanup_ui)
        if hasattr(window, "register_chrome_sync_listener"):
            window.register_chrome_sync_listener(_sync_chrome)
        if hasattr(window, "register_theme_listener"):
            window.register_theme_listener(_on_theme)
        if hasattr(window, "register_menu_state_listener"):
            window.register_menu_state_listener(_on_menu_state)
        if hasattr(window, "register_status_bar_contributor"):
            window.register_status_bar_contributor(_status_bar_segments)
        if hasattr(window, "register_protocol_info_contributor"):
            window.register_protocol_info_contributor(_protocol_info_rows)
        if hasattr(window, "set_dynamic_watch_ui_available"):
            window.set_dynamic_watch_ui_available(True)


def create_plugin(*, data_pack: VqDataPack | None = None) -> VqHrPlugin:
    """Entry-point factory returning a ``VqHrPlugin`` instance."""
    return VqHrPlugin(data_pack=data_pack)


__all__ = [
    "KNOCK_RETARD_THRESHOLD_DEG",
    "VQ_HR_PLUGIN_ID",
    "VQ_HR_PLUGIN_VERSION",
    "VQ_QH0_AXIS_RULES",
    "VqEventRuleProvider",
    "VqHrPlugin",
    "VqMcpExtensionProvider",
    "VqPresetProvider",
    "create_live_feed_publisher",
    "create_plugin",
]
