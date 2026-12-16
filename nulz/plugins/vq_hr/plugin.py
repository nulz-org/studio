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
            "status_pill",
            "menu",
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
        """Mount TopBar MAP/WATCH pills and ECU Dynamic Watch menu via public UI contracts."""
        from PySide6.QtCore import Qt
        from PySide6.QtWidgets import QLabel, QToolButton

        from tools.can_dashboard.qt_ui.theme import MONO_CSS, scaled_px

        window = ctx.window
        state: dict[str, Any] = {
            "map_badge": None,
            "page_switch_btn": None,
            "last_map_html": "",
            "last_page_sig": None,
        }

        def _make_map_badge(parent: Any) -> QLabel:
            badge = QLabel("MAP --", parent)
            badge.setTextFormat(Qt.TextFormat.RichText)
            state["map_badge"] = badge
            window.map_badge = badge
            return badge

        def _make_watch_btn(parent: Any) -> QToolButton:
            btn = QToolButton(parent)
            btn.setObjectName("PageSwitchBtn")
            btn.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextOnly)
            btn.setCursor(Qt.CursorShape.PointingHandCursor)
            btn.setFixedHeight(scaled_px(22))
            btn.setToolTip("Configure ECU Dynamic Watch (0x6F9)")
            btn.setText("WATCH: OFF \u25be")
            btn.clicked.connect(window.open_dynamic_watch_quick_menu)
            state["page_switch_btn"] = btn
            window.page_switch_btn = btn
            return btn

        def _sync_chrome(view: Any, theme: Any) -> None:
            del view
            if window.plugin_host.get_plugin(VQ_HR_PLUGIN_ID) is None:
                state["map_badge"] = None
                state["page_switch_btn"] = None
                return
            badge = state["map_badge"]
            if badge is not None and getattr(window, "map_badge", None) is not badge:
                state["map_badge"] = None
                badge = None
            btn = state["page_switch_btn"]
            if btn is not None and getattr(window, "page_switch_btn", None) is not btn:
                state["page_switch_btn"] = None
                btn = None
            if badge is None and btn is None:
                return
            badge_fs = scaled_px(11)
            if badge is not None:
                sel_map = getattr(window.controller.model, "selected_map", None)
                map_val = str(sel_map) if sel_map is not None else "--"
                map_html = (
                    f'<span style="color:{theme.muted};font-family:{MONO_CSS};'
                    f'font-size:{badge_fs}px;">MAP</span> '
                    f'<b style="color:{theme.text};font-family:{MONO_CSS};'
                    f'font-size:{badge_fs}px;">{map_val}</b>'
                )
                if map_html != state["last_map_html"]:
                    state["last_map_html"] = map_html
                    badge.setText(map_html)
            if btn is not None:
                in_replay = window.controller.player is not None
                watch_gen = getattr(window.controller.model, "watch_active_generation", None)
                watch_label = window.controller.watch_metric("watch_status") or "OFF"
                watch_active = bool(watch_gen)
                page_sig = (theme.name, badge_fs, watch_gen, watch_label, in_replay)
                if page_sig != state["last_page_sig"]:
                    state["last_page_sig"] = page_sig
                    btn.setVisible(not in_replay)
                    accent_col = theme.cyan if watch_active else theme.soft
                    border_col = theme.cyan if watch_active else theme.line
                    btn.setText(f"WATCH: {watch_label} \u25be")
                    btn.setStyleSheet(
                        f"QToolButton#PageSwitchBtn {{ color: {accent_col}; background: {theme.cell}; "
                        f"border: 1px solid {border_col}; border-radius: 4px; "
                        f"padding: 0px {scaled_px(7)}px; font-family: {MONO_CSS}; "
                        f"font-size: {scaled_px(10)}px; font-weight: 600; }}"
                        f"QToolButton#PageSwitchBtn:hover {{ border-color: {theme.cyan}; color: {theme.text}; }}"
                    )

        def _on_theme(_theme: Any) -> None:
            state["last_map_html"] = ""
            state["last_page_sig"] = None
            if window.plugin_host.get_plugin(VQ_HR_PLUGIN_ID) is None:
                state["map_badge"] = None
                state["page_switch_btn"] = None
                return
            btn = state["page_switch_btn"]
            if btn is not None and getattr(window, "page_switch_btn", None) is btn:
                btn.setFixedHeight(scaled_px(22))

        def _on_menu_state(actions: Mapping[str, Any]) -> None:
            if window.plugin_host.get_plugin(VQ_HR_PLUGIN_ID) is None:
                return
            act = actions.get("ch.dynpage")
            if act is not None:
                watch_label = window.controller.watch_metric("watch_status") or "OFF"
                label = f"ECU Dynamic Watch ({watch_label})..."
                if act.text() != label:
                    act.setText(label)

        ctx.register_status_pill(
            StatusPillSpec(
                pill_id="vq_hr.map_badge",
                label="MAP",
                tooltip="Active VQ HR map slot",
                order=10,
                factory=_make_map_badge,
            )
        )
        ctx.register_status_pill(
            StatusPillSpec(
                pill_id="vq_hr.watch_pill",
                label="WATCH",
                tooltip="Configure ECU Dynamic Watch (0x6F9)",
                order=20,
                factory=_make_watch_btn,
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
        if hasattr(window, "register_chrome_sync_listener"):
            window.register_chrome_sync_listener(_sync_chrome)
        if hasattr(window, "register_theme_listener"):
            window.register_theme_listener(_on_theme)
        if hasattr(window, "register_menu_state_listener"):
            window.register_menu_state_listener(_on_menu_state)
        if hasattr(window, "set_dynamic_watch_ui_available"):
            window.set_dynamic_watch_ui_available(True)

        def _cleanup_ui() -> None:
            if hasattr(window, "unregister_chrome_sync_listener"):
                window.unregister_chrome_sync_listener(_sync_chrome)
            if hasattr(window, "unregister_theme_listener"):
                window.unregister_theme_listener(_on_theme)
            if hasattr(window, "unregister_menu_state_listener"):
                window.unregister_menu_state_listener(_on_menu_state)
            if hasattr(window, "set_dynamic_watch_ui_available"):
                window.set_dynamic_watch_ui_available(False)
            state["map_badge"] = None
            state["page_switch_btn"] = None

        ctx.add_cleanup(_cleanup_ui)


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
