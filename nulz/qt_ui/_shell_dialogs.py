"""Workbench dialog launchers for settings, diagnostics, presets, and editors."""

from __future__ import annotations

import uuid
from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING, Any

from nulz import PRODUCT_NAME, PRODUCT_SLUG
from nulz import analytics as dashboard_analytics
from nulz import logfile as dashboard_log
from nulz import settings as dashboard_settings
from nulz.channels import assign_workspace_colors
from nulz.qt_ui._shell_modeless import (
    apply_general_chrome_effects,
    build_diag_transport_kwargs,
    build_general_settings_store_kwargs,
    diagnostic_session_sig,
    finish_settings_dialog,
    is_modal_parent,
    prepare_settings_for_modal_parent,
    present_singleton_dialog,
    reveal_singleton_dialog,
    show_modeless_singleton,
    sync_open_diagnostic_connection_settings,
    update_prefs_blocker_reason,
)
from nulz.qt_ui._shell_protocol_menu import (
    logger_xml_settings_kwargs,
    open_dynamic_watch_dialog,
)
from nulz.qt_ui.dialogs import (
    ColorPickerDialog,
    ColorsDialog,
    DtcManagerDialog,
    EcuToolsDialog,
    EventsDialog,
    ExportLoopDialog,
    PresetsDialog,
    ProtocolInfoDialog,
    ServiceFunctionsDialog,
    SettingsDialog,
    VirtualsDialog,
    WidgetEditorDialog,
)
from nulz.qt_ui.dialogs._settings_dialog_apply import (
    connection_settings_from_result,
    general_settings_from_result,
)
from nulz.workspace import SessionPreset, TabSpec, WidgetSpec, Workspace, find_free_rect

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping

    from PySide6.QtWidgets import QWidget

    from nulz.qt_ui.dialogs._settings_dialog_apply import (
        ConnectionSettingsValues,
        GeneralSettingsValues,
    )
    from nulz.qt_ui.dialogs.settings_dialog import SettingsDialogResult
    from nulz.qt_ui.shell import DashboardMainWindow


class _ShellDialogsMixin:
    """Settings, ECU diagnostics, plugins, presets, widget editor, and color dialogs."""

    def _persist_sound_settings(
        self: DashboardMainWindow,
        sound_effects: bool,  # noqa: FBT001
        sound_scheme: str,
        sound_overrides: Mapping[str, str],
    ) -> None:
        norm_scheme = dashboard_settings.normalize_sound_scheme(sound_scheme)
        norm_overrides = dashboard_settings.normalize_sound_overrides(sound_overrides)
        self.controller.store_settings(
            sound_effects=bool(sound_effects),
            sound_scheme=norm_scheme,
            sound_overrides=norm_overrides,
        )
        self.controller.flush_settings(timeout=1.5)
        self.audio.configure(
            enabled=bool(sound_effects),
            scheme=norm_scheme,
            overrides=norm_overrides,
        )

    def _current_connection_snapshot(
        self: DashboardMainWindow,
    ) -> tuple[object, ...]:
        return (
            self._transport_provider,
            self._effective_live_interface(),
            self._channel,
            self._bitrate,
            self._ack,
            self._connect_mode,
            self._connect_target_id,
            tuple(sorted(self._transport_options.items())),
        )

    def _stage_connection_state(
        self: DashboardMainWindow,
        conn: ConnectionSettingsValues,
    ) -> dict[str, object]:
        self._transport_provider = conn.provider_id
        self._transport_interface = conn.interface
        self._transport_options = dict(conn.transport_options)
        self._channel = conn.channel
        if conn.channel_label and conn.provider_id in {"j2534", "sm2", "gs_usb"}:
            self._set_channel_display_label(conn.provider_id, conn.channel, conn.channel_label)
        self._bitrate = conn.bitrate
        self._ack = conn.ack
        self._demo = conn.demo
        self._connect_mode = conn.connect_mode
        self._connect_target_id = conn.connect_target_id
        self._demo_source = self.controller.set_demo_source_selection(conn.demo_source)
        sync_open_diagnostic_connection_settings(self)

        prev_conn = self.controller.settings.connection
        saved_mode = (
            prev_conn.connect_mode
            if conn.demo
            else (conn.connect_mode if conn.connect_mode in {"can", "protocol"} else "can")
        )
        saved_tid = (
            prev_conn.connect_target_id
            if conn.demo
            else (conn.connect_target_id if saved_mode == "protocol" else "")
        )
        return {
            "auto_connect": conn.auto_connect,
            "connection": dashboard_settings.ConnectionSettings(
                provider_id=conn.provider_id,
                interface=conn.interface,
                channel=conn.channel,
                channel_label=conn.channel_label,
                bitrate=conn.bitrate,
                listen_only=not conn.ack,
                options=dict(conn.transport_options),
                connect_mode=saved_mode,
                connect_target_id=saved_tid,
            ),
        }

    def _apply_general_settings(
        self: DashboardMainWindow,
        general: GeneralSettingsValues,
        *,
        ui_rate: int | None = None,
        extra_store_kwargs: Mapping[str, object] | None = None,
        sync_menus: bool = True,
    ) -> None:
        prev_settings = self.controller.settings
        prev_log_level = prev_settings.log_level
        fields = general.changed_fields
        store_kwargs, changed_keys, logger_toast = build_general_settings_store_kwargs(
            self,
            general,
            ui_rate=ui_rate,
            extra_store_kwargs=extra_store_kwargs,
        )
        if store_kwargs:
            self.controller.store_settings(**store_kwargs)
            self.controller.flush_settings(timeout=1.5)
        cur = self.controller.settings
        dashboard_analytics.update_context(theme=cur.theme, unit_system=cur.unit_system)
        if fields is None or "telemetry_enabled" in fields:
            dashboard_analytics.set_enabled(bool(cur.telemetry_enabled))
        if changed_keys:
            dashboard_analytics.track(
                "settings_changed",
                {
                    "changed_keys": changed_keys,
                    "theme": cur.theme,
                    "unit_system": cur.unit_system,
                    "ui_rate": cur.ui_rate,
                    "log_level": cur.log_level,
                },
            )
        self._apply_general_side_effects(
            prev_log_level=prev_log_level,
            fields=fields,
            changed_keys=changed_keys,
            ui_rate=ui_rate,
            sync_menus=sync_menus,
            logger_toast=logger_toast,
        )

    def _apply_general_side_effects(  # noqa: PLR0913
        self: DashboardMainWindow,
        *,
        prev_log_level: str,
        fields: frozenset[str] | None,
        changed_keys: list[str],
        ui_rate: int | None,
        sync_menus: bool,
        logger_toast: str | None,
    ) -> None:
        cur = self.controller.settings
        apply_general_chrome_effects(
            self,
            prev_log_level=prev_log_level,
            fields=fields,
            changed_keys=changed_keys,
        )
        self.controller.sync_workspace_runtime()
        self._sync_workspace_ui(paint=False)
        if fields is None or any(
            k in fields for k in ("sound_effects", "sound_scheme", "sound_overrides")
        ):
            self.audio.configure(
                enabled=bool(cur.sound_effects),
                scheme=cur.sound_scheme,
                overrides=cur.sound_overrides,
            )
        if ui_rate is not None:
            self._apply_ui_rate(ui_rate)
        if fields is None or "theme" in fields or "ui_scale" in fields:
            self.apply_theme_name(cur.theme, ui_scale=cur.ui_scale)
        if self._last_widget_paint_sig is None:
            self._paint_active_widgets_now()
        if fields is None or "show_fps_overlay" in fields:
            self.fps_overlay.setVisible(cur.show_fps_overlay)
            if cur.show_fps_overlay:
                self.fps_overlay.reposition()
        if sync_menus:
            self._sync_menu_states(force=True)
        if logger_toast is not None and logger_toast:
            self.toasts.push(logger_toast)

    def _apply_connection_settings(
        self: DashboardMainWindow,
        conn: ConnectionSettingsValues,
    ) -> None:
        prev_demo = self._demo
        prev_demo_source = self._demo_source
        prev_conn = self._current_connection_snapshot()
        store_kwargs = self._stage_connection_state(conn)
        self.controller.store_settings(**store_kwargs)
        self.controller.flush_settings(timeout=1.5)
        self._reconnect_after_settings_change(
            prev_demo=prev_demo,
            prev_demo_source=prev_demo_source,
            prev_conn=prev_conn,
        )
        self._sync_controller_adapter_config()
        self._sync_menu_states(force=True)

    def _apply_settings_result(
        self: DashboardMainWindow,
        res: SettingsDialogResult,
        *,
        prev_demo: bool,
        prev_conn: tuple[object, ...],
        prev_demo_source: str | None = None,
    ) -> None:
        eff_prev_demo_source = self._demo_source if prev_demo_source is None else prev_demo_source
        conn_updated = bool(getattr(res, "connection_updated", True))
        extra_store = (
            self._stage_connection_state(connection_settings_from_result(res))
            if conn_updated
            else None
        )
        self._apply_general_settings(
            general_settings_from_result(res),
            ui_rate=res.ui_rate,
            extra_store_kwargs=extra_store,
            sync_menus=False,
        )
        if conn_updated:
            self._reconnect_after_settings_change(
                prev_demo=prev_demo,
                prev_demo_source=eff_prev_demo_source,
                prev_conn=prev_conn,
            )
            self._sync_controller_adapter_config()
        self._sync_menu_states(force=True)
        cur = self.controller.settings
        scale_pct = round(cur.ui_scale * 100)
        self.toasts.push(
            f"Settings updated \u00b7 {cur.theme.title()} {scale_pct}% "
            f"\u00b7 {self._format_channel_display()}"
        )

    def _apply_log_level(
        self: DashboardMainWindow,
        prev_level: str,
        new_level: str,
    ) -> None:
        old_val = dashboard_log.resolve_level(prev_level)
        new_val = dashboard_log.resolve_level(new_level)
        if new_val == old_val:
            return
        log = dashboard_log.logger()
        if new_val > old_val:
            log.info("application log level set to %s", new_level.upper())
            dashboard_log.set_level(new_level)
        else:
            dashboard_log.set_level(new_level)
            log.info("application log level set to %s", new_level.upper())

    def _reconnect_after_settings_change(
        self: DashboardMainWindow,
        *,
        prev_demo: bool,
        prev_demo_source: str,
        prev_conn: tuple[object, ...],
    ) -> None:
        from nulz.qt_ui._shell_protocol_menu import reconnect_after_settings_change  # noqa: PLC0415

        reconnect_after_settings_change(
            self, prev_demo=prev_demo, prev_demo_source=prev_demo_source, prev_conn=prev_conn
        )

    def _settings_apply_blocker(self: DashboardMainWindow) -> str:
        if self.bus_exclusive_active:
            return "Cannot apply settings while an exclusive bus operation is active."
        return ""

    def _reveal_active_settings_dialog(
        self: DashboardMainWindow,
        section: str | int | None,
    ) -> bool:
        def _select(existing: SettingsDialog) -> None:
            if isinstance(section, int):
                existing.select_section(section)
            elif isinstance(section, str) and section.strip():
                existing.select_section_by_key(section)

        return reveal_singleton_dialog(self, "_active_settings_dialog", before_raise=_select)

    def _open_updates_from_settings(
        self: DashboardMainWindow,
        dlg_ref: list[SettingsDialog],
        *,
        modal_mode: bool,
    ) -> None:
        cur_prefs = dlg_ref[0].current_update_preferences() if dlg_ref else None
        upd_parent = dlg_ref[0] if (modal_mode and dlg_ref) else self
        prefs_modified, quit_req = self.open_update_dialog(
            auto_check=True,
            initial_preferences=cur_prefs,
            parent=upd_parent,
        )
        if quit_req and dlg_ref:
            dlg_ref[0]._committed = True  # noqa: SLF001
            dlg_ref[0].reject()
            return
        if prefs_modified and dlg_ref:
            s = self.controller.settings
            dlg_ref[0].sync_update_preferences(
                auto_check_updates=bool(s.auto_check_updates),
                update_channel=s.update_channel,
                skipped_version=s.skipped_version,
            )

    def open_settings_dialog(
        self: DashboardMainWindow,
        *,
        section: str | int | None = None,
        parent: QWidget | None = None,
    ) -> bool:
        if self.closed:
            return False
        modal_mode = is_modal_parent(self, parent)
        already_open = (
            prepare_settings_for_modal_parent(self, section)
            if modal_mode
            else self._reveal_active_settings_dialog(section)
        )
        if already_open or self.bus_exclusive_active:
            return False
        prev_ui_scale = self.controller.settings.ui_scale
        dlg_ref: list[SettingsDialog] = []
        open_conn_state = (self._demo, self._demo_source, self._current_connection_snapshot())
        persisted_conn = False

        def _persist_connection_live(conn: ConnectionSettingsValues) -> None:
            nonlocal open_conn_state, persisted_conn
            if self.closed or self.bus_exclusive_active:
                return
            self._apply_connection_settings(conn)
            persisted_conn = True
            open_conn_state = (self._demo, self._demo_source, self._current_connection_snapshot())

        eff_parent = parent if (modal_mode and parent is not None) else self
        dlg = SettingsDialog(
            theme=self.controller.settings.theme,
            logs_dir=self.controller.settings.logs_dir,
            log_level=self.controller.settings.log_level,
            telemetry_enabled=bool(self.controller.settings.telemetry_enabled),
            app_logs_dir=dashboard_log.log_directory(
                PRODUCT_NAME,
                PRODUCT_SLUG,
                log_file=self.plan.log_file,
            ),
            show_fps_overlay=self.controller.settings.show_fps_overlay,
            channel=self._channel,
            channel_label=self._cached_channel_display_label(),
            ack=self._ack,
            demo=self._demo,
            demo_source=self._demo_source,
            demo_source_options=[
                (sid, label) for sid, label, _mode in self.controller.available_demo_sources()
            ],
            record_trc=self.controller.settings.record_trc,
            provider_id=self._transport_provider,
            interface=self._transport_interface,
            bitrate=self._bitrate,
            transport_options=dict(self._transport_options),
            auto_connect=bool(self.controller.settings.auto_connect),
            connect_mode=self._connect_mode,
            connect_target_id=self._connect_target_id,
            **logger_xml_settings_kwargs(self),
            live_polling_targets=self.controller.live_polling_targets(),
            validate_protocol_target=self.controller.validate_protocol_target_transport,
            transport_registry=self.controller.transport_registry,
            ui_rate=self.controller.settings.ui_rate,
            ui_scale=prev_ui_scale,
            unit_system=self.controller.settings.unit_system,
            sound_effects=self.controller.settings.sound_effects,
            sound_scheme=self.controller.settings.sound_scheme,
            sound_overrides=dict(self.controller.settings.sound_overrides),
            audio_player=self.audio,
            auto_check_updates=bool(self.controller.settings.auto_check_updates),
            update_channel=self.controller.settings.update_channel,
            skipped_version=self.controller.settings.skipped_version,
            toolbar_button_style=self.controller.settings.toolbar_button_style,
            dock_hover_open=bool(self.controller.settings.dock_hover_open),
            on_check_updates=lambda: self._open_updates_from_settings(
                dlg_ref, modal_mode=modal_mode
            ),
            on_preview_appearance=lambda th, sc: (
                None if self.closed else self.apply_theme_name(th, ui_scale=sc)
            ),
            on_persist_sound_settings=lambda eff, sch, ovr: (
                None if self.closed else self._persist_sound_settings(eff, sch, ovr)
            ),
            on_persist_general_settings=lambda gen: (
                None if self.closed else self._apply_general_settings(gen)
            ),
            on_persist_connection_settings=_persist_connection_live,
            apply_blocker_provider=self._settings_apply_blocker,
            update_prefs_blocker_provider=lambda: update_prefs_blocker_reason(self),
            plugin_sections=self.settings_section_registry.all(),
            initial_section=section,
            dialogs=self.services.dialogs,
            parent=eff_parent,
        )
        dlg_ref.append(dlg)

        def _on_done(finished_dlg: SettingsDialog, code: int) -> bool:
            return finish_settings_dialog(
                self,
                finished_dlg,
                accepted=(code == int(finished_dlg.DialogCode.Accepted)),
                open_conn_state=open_conn_state,
            )

        res = present_singleton_dialog(
            self,
            "_active_settings_dialog",
            dlg,
            modal=modal_mode,
            on_finished=_on_done,
        )
        if modal_mode:
            return bool(res) or (persisted_conn and not bool(getattr(self, "closed", False)))
        return True

    def _open_diag_transport_dialog(
        self: DashboardMainWindow,
        attr_name: str,
        factory: Callable[
            [dict[str, Any]],
            DtcManagerDialog | EcuToolsDialog | ServiceFunctionsDialog,
        ],
        *,
        on_finished: Callable[[Any, int], None] | None = None,
    ) -> None:
        if self.closed or reveal_singleton_dialog(self, attr_name) or self.bus_exclusive_active:
            return
        dlg = factory(build_diag_transport_kwargs(self))
        self._last_diag_dialog_session_sig = diagnostic_session_sig(self)
        show_modeless_singleton(self, attr_name, dlg, on_finished=on_finished)

    def open_dtc_manager_dialog(self: DashboardMainWindow) -> None:
        self._open_diag_transport_dialog(
            "_active_dtc_dialog",
            lambda kw: DtcManagerDialog(
                self.controller,
                rom_session_provider=lambda: (
                    self.rom_plugin.session if self.rom_plugin is not None else None
                ),
                **kw,
            ),
        )

    def open_ecu_tools_dialog(self: DashboardMainWindow) -> None:
        self._open_diag_transport_dialog(
            "_active_ecu_tools_dialog",
            lambda kw: EcuToolsDialog(self.controller, **kw),
        )

    def open_service_functions_dialog(self: DashboardMainWindow) -> None:
        self._open_diag_transport_dialog(
            "_active_service_functions_dialog",
            lambda kw: ServiceFunctionsDialog(
                self.controller,
                service_action_registry=self.plugin_host.service_actions,
                on_active_changed=self._set_service_action_active,
                **kw,
            ),
            on_finished=lambda _dlg, _code: self._set_service_action_active(False),  # noqa: FBT003
        )

    def open_dynamic_watch_dialog(self: DashboardMainWindow) -> None:
        open_dynamic_watch_dialog(self)

    def open_protocol_info_dialog(self: DashboardMainWindow) -> None:
        if self.bus_exclusive_active:
            return
        ProtocolInfoDialog(
            self.controller,
            channel=self._format_channel_display() or self._channel,
            ack=self._ack,
            hardware_listen_only=self.hardware_listen_only_supported,
            bitrate=self._bitrate,
            on_open_settings=lambda: self.open_settings_dialog(section="connection"),
            plugin_contributors=tuple(self._protocol_info_contributors),
            parent=self,
        ).exec()

    def open_events_dialog(self: DashboardMainWindow) -> None:
        EventsDialog(
            self.controller,
            on_seek=self._on_replay_seek,
            on_events_changed=self._paint_tick,
            parent=self,
        ).exec()

    def open_export_loop_dialog(self: DashboardMainWindow) -> None:
        if self.controller.player is None:
            return
        dlg = ExportLoopDialog(
            self.controller,
            default_dir=self.dialog_dir("export_loop"),
            dialogs=self.services.dialogs,
            parent=self,
        )
        if dlg.exec() == dlg.DialogCode.Accepted and dlg.exported_path is not None:
            self.remember_dialog_dir("export_loop", dlg.exported_path)
            dashboard_analytics.track(
                "replay_loop_exported",
                {"format": dlg.exported_path.suffix.lstrip(".").lower() or "unknown"},
            )
            self.toasts.push(f"Exporting loop \u00b7 {dlg.exported_path.name}")

    def open_presets_dialog(self: DashboardMainWindow) -> None:
        def _load_imported(ws: Workspace, name: str) -> None:
            self.commit_workspace(ws, notice=f"Loaded session · {name}")
            self._set_active_session_baseline("", Path(name).stem, ws)

        def _on_renamed(old_id: str, renamed: SessionPreset) -> None:
            if self._active_preset_id == old_id:
                self._active_preset_id = renamed.id
                self._active_preset_name = renamed.name
                self.controller.store_settings(
                    active_preset_id=renamed.id,
                    active_preset_name=renamed.name,
                )
                self._refresh_window_title()

        def _on_deleted(deleted: SessionPreset) -> None:
            if self._active_preset_id == deleted.id:
                self._active_preset_id = ""
                self._active_preset_name = ""
                self.controller.store_settings(active_preset_id="", active_preset_name="")
                self._refresh_window_title()

        def _store_presets(presets: tuple[SessionPreset, ...]) -> None:
            self.controller.store_settings(presets=presets)

        dlg = PresetsDialog(
            current_workspace=self._workspace,
            user_presets=self.controller.settings.presets,
            widget_registry=self.widget_registry,
            on_load_workspace=_load_imported,
            on_load_preset=self._apply_loaded_session_preset,
            builtin_presets=self.controller.builtin_and_plugin_presets(),
            on_presets_changed=_store_presets,
            active_preset_id=self._active_preset_id,
            active_preset_name=self._active_preset_name,
            is_dirty=self.is_workspace_dirty(),
            on_confirm_switch=lambda target: self.confirm_unsaved_workspace_changes(
                f'switch to "{target}"'
            ),
            on_preset_saved=lambda preset: self._set_active_session_baseline(
                preset.id, preset.name, preset.workspace
            ),
            on_preset_renamed=_on_renamed,
            on_preset_deleted=_on_deleted,
            get_dir=self.dialog_dir,
            remember_dir=self.remember_dialog_dir,
            dialogs=self.services.dialogs,
            parent=self,
        )
        dlg.exec()

    def _collect_rom_table_choices(self: DashboardMainWindow) -> list[tuple[str, str, str]]:
        rom_tables: list[tuple[str, str, str]] = []
        rom_session = self.rom_plugin.session if self.rom_plugin is not None else None
        if rom_session is not None:
            for tbl in rom_session.definition.tables:
                if tbl.is_3d:
                    rom_tables.append((tbl.id, tbl.name, "3D"))
                elif tbl.is_2d:
                    rom_tables.append((tbl.id, tbl.name, "2D"))
        return rom_tables

    def _apply_widget_editor_result(
        self: DashboardMainWindow,
        active: TabSpec | None,
        target: WidgetSpec | None,
        spec: WidgetSpec,
    ) -> None:
        if active is None:
            tid = f"tab-{uuid.uuid4().hex[:8]}"
            active = TabSpec(id=tid, name="Tab 1", widgets=())
            self._workspace = Workspace(
                version=self._workspace.version,
                tabs=(active,),
                active_tab_id=tid,
                virtuals=self._workspace.virtuals,
                colors=dict(self._workspace.colors),
                color_mode=self._workspace.color_mode,
            )
        if target is None:
            rect = find_free_rect(
                active.widgets, spec.w, spec.h, max_cols=self.workspace_area.canvas.cols
            )
            if rect is not None:
                spec = spec.with_rect(rect)
            self._replace_active_tab_widgets((*active.widgets, spec))
            dashboard_analytics.track("widget_added", {"widget_type": spec.type})
        else:
            updated = tuple(spec if w.id == target.id else w for w in active.widgets)
            self._replace_active_tab_widgets(updated)

    def open_widget_editor(self: DashboardMainWindow, widget_id: str | None) -> None:
        active = self._workspace.active_tab
        target = (
            next((w for w in active.widgets if w.id == widget_id), None)
            if active is not None and widget_id is not None
            else None
        )
        if self._widget_editor_opener is not None:
            self._widget_editor_opener(target)
            return
        if self.controller.catalog is None:
            return
        colors = assign_workspace_colors(
            self._workspace.tabs,
            self.controller.catalog,
            color_mode=self._workspace.color_mode,
            overrides=self._workspace.colors,
        ).effective

        def _pick_inline_color(ch_key: str) -> str | None:
            self.open_channel_color_picker(ch_key)
            if self.controller.catalog is None:
                return None
            return assign_workspace_colors(
                self._workspace.tabs,
                self.controller.catalog,
                color_mode=self._workspace.color_mode,
                overrides=self._workspace.colors,
            ).effective.get(ch_key)

        dlg = WidgetEditorDialog(
            widget=target,
            catalog=self.controller.catalog,
            widget_registry=self.widget_registry,
            colors=colors,
            theme=self._theme,
            rom_tables=self._collect_rom_table_choices(),
            on_pick_color=_pick_inline_color,
            dialogs=self.services.dialogs,
            parent=self,
        )
        if dlg.exec() != dlg.DialogCode.Accepted:
            return
        if target is not None and dlg.action_taken == "duplicate":
            self.duplicate_widget(target.id)
            return
        if target is not None and dlg.action_taken == "remove":
            self.remove_widget(target.id, confirm=True)
            return
        if dlg.result_spec is not None:
            self._apply_widget_editor_result(active, target, dlg.result_spec)

    def open_virtuals_dialog(self: DashboardMainWindow) -> None:
        if self._virtuals_dialog_opener is not None:
            self._virtuals_dialog_opener()
            return
        base_catalog = self.controller.base_catalog()
        dlg = VirtualsDialog(
            controller=self.controller,
            base_catalog=base_catalog,
            virtuals=self._workspace.virtuals,
            parent=self,
        )
        if dlg.exec() != dlg.DialogCode.Accepted or dlg.result_virtuals is None:
            return
        ws = replace(self._workspace, virtuals=dlg.result_virtuals)
        self.commit_workspace(ws, notice=f"Updated virtual parameters ({len(dlg.result_virtuals)})")
        dashboard_analytics.track(
            "virtual_channel_saved",
            {"total_virtuals": len(dlg.result_virtuals)},
        )

    def open_colors_dialog(self: DashboardMainWindow) -> None:
        if self._colors_dialog_opener is not None:
            self._colors_dialog_opener()
            return
        if self.controller.catalog is None:
            return
        dlg = ColorsDialog(
            workspace=self._workspace,
            catalog=self.controller.catalog,
            theme=self._theme,
            dialogs=self.services.dialogs,
            parent=self,
        )
        if dlg.exec() != dlg.DialogCode.Accepted:
            return
        ws = replace(self._workspace, colors=dict(dlg.overrides), color_mode=dlg.color_mode)
        self.commit_workspace(ws, notice="Updated channel colors")

    def open_channel_color_picker(self: DashboardMainWindow, channel_key: str) -> None:
        if self.controller.catalog is None:
            return
        assignment = assign_workspace_colors(
            self._workspace.tabs,
            self.controller.catalog,
            color_mode=self._workspace.color_mode,
            overrides=self._workspace.colors,
        )
        spec = self.controller.catalog.get(channel_key)
        raw_val = self.controller.metric_value(channel_key)
        preview = ""
        if raw_val is not None:
            if isinstance(raw_val, (int, float)):
                digits = spec.digits if spec is not None else 2
                txt = f"{raw_val:.0f}" if digits <= 0 else f"{raw_val:.{digits}f}"
            else:
                txt = str(raw_val)
            unit = f" {spec.unit}" if (spec is not None and spec.unit) else ""
            preview = f"{txt}{unit}"
        dlg = ColorPickerDialog(
            channel_label=self.controller.catalog.label_for(channel_key),
            current_override=self._workspace.colors.get(channel_key),
            auto_spec=assignment.auto.get(channel_key, "neutral"),
            value_preview=preview,
            on_open_all_colors=self.open_colors_dialog,
            theme=self._theme,
            dialogs=self.services.dialogs,
            parent=self,
        )
        if dlg.exec() != dlg.DialogCode.Accepted:
            return
        updated_colors = dict(self._workspace.colors)
        if dlg.reset_to_auto:
            updated_colors.pop(channel_key, None)
        elif dlg.chosen_override is not None:
            updated_colors[channel_key] = dlg.chosen_override
        ws = replace(self._workspace, colors=updated_colors)
        self.commit_workspace(ws)
