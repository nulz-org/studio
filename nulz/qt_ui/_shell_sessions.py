"""Session presets, dirty tracking, and transport/recording/replay actions."""

from __future__ import annotations

import contextlib
import json
import shutil
from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING, Any

from PySide6.QtCore import QTimer
from PySide6.QtWidgets import QInputDialog, QMenu, QMessageBox

from nulz import PRODUCT_NAME, __version__
from nulz import analytics as dashboard_analytics
from nulz import presets as dashboard_presets
from nulz import settings as dashboard_settings
from nulz.controller import default_recording_name, format_replay_time
from nulz.controller_types import demo_source_id_for_preset_id
from nulz.qt_ui import _shell_onboarding as _onboarding
from nulz.qt_ui._shell_protocol_menu import (
    find_live_polling_target,
    open_load_logger_xml_dialog,
    open_protocol_parameters_dialog,
    populate_diagnostic_polling_menu,
    reconnect_primary_protocol_if_active,
    start_protocol_target_checked,
)
from nulz.qt_ui.icons import render_icon
from nulz.qt_ui.theme import scaled_px
from nulz.recording import sync_channels_sidecar
from nulz.workspace import SessionPreset, Workspace

if TYPE_CHECKING:
    from nulz.qt_ui.shell import DashboardMainWindow


def workspace_content_snapshot(workspace: Workspace) -> dict[str, object]:
    """Return a canonical content dict of ``workspace`` ignoring active tab selection."""
    doc: dict[str, object] = dict(workspace.to_dict())
    doc.pop("active", None)
    doc.pop("active_tab_id", None)
    return doc


_CONN_ERROR_TOAST_KEY = "connection_error"


class _ShellSessionsMixin:
    """Session baseline/preset persistence and live transport, recording, and replay actions."""

    def _find_preset_by_id(self: DashboardMainWindow, preset_id: str) -> SessionPreset | None:
        if not preset_id:
            return None
        for preset in self.controller.all_presets():
            if preset.id == preset_id:
                return preset
        return None

    def refresh_session_baseline_from_settings(self: DashboardMainWindow) -> None:
        """Re-sync saved session baseline after extension plugins hydrate additional widgets."""
        matched_preset = self._find_preset_by_id(self._active_preset_id)
        if matched_preset is not None:
            self._active_preset_name = matched_preset.name
            self._saved_workspace = matched_preset.workspace
        else:
            self._saved_workspace = self._workspace
        self._saved_workspace_snapshot = workspace_content_snapshot(self._saved_workspace)
        self._refresh_window_title()

    def reset_clean_session_baseline(self: DashboardMainWindow, workspace: Workspace) -> None:
        """Mark ``workspace`` as the clean starting baseline without persisting to disk."""
        self._saved_workspace = workspace
        self._saved_workspace_snapshot = workspace_content_snapshot(workspace)
        self._refresh_window_title()

    def active_user_preset(self: DashboardMainWindow) -> SessionPreset | None:
        """Return the active user-saved SessionPreset if one is currently loaded."""
        if not self._active_preset_id:
            return None
        protected_ids = {p.id for p in self.controller.builtin_and_plugin_presets()}
        if self._active_preset_id in protected_ids:
            return None
        for preset in self.controller.settings.presets:
            if preset.id == self._active_preset_id:
                return preset
        return None

    def is_workspace_dirty(self: DashboardMainWindow) -> bool:
        """Return True when tabs, widgets, virtuals, or colors differ from saved baseline."""
        return workspace_content_snapshot(self._workspace) != self._saved_workspace_snapshot

    def _active_rom_title_segment(self: DashboardMainWindow) -> str:
        rom_plugin = self.rom_plugin
        if rom_plugin is None:
            return ""
        sess = rom_plugin.session
        if sess is None:
            return ""
        entry = rom_plugin.session_manager.active_entry
        if sess.source_path is not None:
            rom_name = sess.source_path.name
        elif entry is not None and entry.label:
            rom_name = entry.label
        else:
            rom_name = sess.definition.rom_id.xmlid
        if sess.is_dirty:
            rom_name = f"{rom_name}*"
        if sess.has_compare:
            cmp_name = _onboarding.compare_rom_title_name(sess)
            if cmp_name:
                return f"{rom_name} (vs {cmp_name})"
        return rom_name

    def _refresh_window_title(self: DashboardMainWindow) -> None:
        parts: list[str] = []
        rom_part = self._active_rom_title_segment()
        if rom_part:
            parts.append(rom_part)
        ws_dirty = self.is_workspace_dirty()
        session_name = self._active_preset_name.strip()
        if session_name:
            parts.append(f"{session_name}*" if ws_dirty else session_name)
        app_part = f"{PRODUCT_NAME} v{__version__}"
        if ws_dirty and not session_name:
            app_part = f"{app_part} *"
        parts.append(app_part)
        self.setWindowTitle(" \u00b7 ".join(parts))

    def refresh_window_title(self: DashboardMainWindow) -> None:
        """Recompute the main window title from active ROM, compare ROM, and session state."""
        self._refresh_window_title()

    def _set_active_session_baseline(
        self: DashboardMainWindow,
        preset_id: str,
        preset_name: str,
        workspace: Workspace,
        *,
        persist: bool = True,
    ) -> None:
        self._active_preset_id = preset_id
        self._active_preset_name = preset_name
        self._saved_workspace = workspace
        self._saved_workspace_snapshot = workspace_content_snapshot(workspace)
        if persist:
            self.controller.store_settings(
                active_preset_id=preset_id,
                active_preset_name=preset_name,
            )
        self._refresh_window_title()

    def _persist_user_preset(
        self: DashboardMainWindow,
        name: str,
        workspace: Workspace,
        *,
        preset_id: str | None = None,
    ) -> SessionPreset | None:
        cleaned = name.strip()
        protected_ids = {p.id for p in self.controller.builtin_and_plugin_presets()}
        pid, err = dashboard_presets.validate_user_preset_id(
            cleaned, protected_ids, preset_id=preset_id
        )
        if pid is None:
            self.toasts.push(err)
            return None
        new_preset = SessionPreset(id=pid, name=cleaned, workspace=workspace)
        updated = [p for p in self.controller.settings.presets if p.id != pid and p.name != cleaned]
        updated.append(new_preset)
        self.controller.store_settings(
            presets=tuple(updated),
            workspace=workspace,
            active_preset_id=pid,
            active_preset_name=cleaned,
        )
        self._set_active_session_baseline(pid, cleaned, workspace, persist=False)
        return new_preset

    def save_current_session(self: DashboardMainWindow) -> bool:
        """Save current workspace into the active user session, or prompt for a new name."""
        cur = self.active_user_preset()
        if cur is not None:
            saved = self._persist_user_preset(cur.name, self._workspace, preset_id=cur.id)
            if saved is None:
                return False
            _onboarding.push_session_saved_toast(self, saved.name)
            return True
        return self.save_session_as()

    def save_session_as(self: DashboardMainWindow, *, suggested_name: str = "") -> bool:
        """Prompt for a name and save the current workspace as a user session preset."""
        default_name = suggested_name.strip() or (
            f"{self._active_preset_name} (copy)" if self._active_preset_name else "My Session"
        )
        prompt = (
            "Session layout name (saves workspace tabs/widgets only; "
            "use ROM -> Save ROM to save .bin edits):"
            if _onboarding.has_dirty_rom_session(self)
            else "Session name (saves workspace layout & tabs):"
        )
        name, ok = QInputDialog.getText(self, "Save Session As", prompt, text=default_name)
        cleaned = name.strip()
        if not ok or not cleaned:
            return False
        preset = self._persist_user_preset(cleaned, self._workspace)
        if preset is None:
            return False
        _onboarding.push_session_saved_toast(self, preset.name)
        return True

    def _prompt_unsaved_workspace_choice(
        self: DashboardMainWindow,
        action_label: str,
        cur: SessionPreset | None,
    ) -> str:
        box = QMessageBox(self)
        box.setIcon(QMessageBox.Icon.Question)
        box.setWindowTitle("Unsaved Session Changes")
        save_btn = None
        if cur is not None:
            box.setText(
                f'Session "{cur.name}" has unsaved changes to tabs, widgets, or virtual channels.'
            )
            box.setInformativeText(f"Save your changes before you {action_label}?")
            save_btn = box.addButton(f'Save to "{cur.name}"', QMessageBox.ButtonRole.AcceptRole)
            save_as_btn = box.addButton("Save as New...", QMessageBox.ButtonRole.ActionRole)
            discard_btn = box.addButton("Discard Changes", QMessageBox.ButtonRole.DestructiveRole)
            box.addButton("Cancel", QMessageBox.ButtonRole.RejectRole)
            box.setDefaultButton(save_btn)
        else:
            label = self._active_preset_name or "Current workspace"
            box.setText(f'"{label}" has unsaved changes to tabs, widgets, or virtual channels.')
            box.setInformativeText(f"Save as a new session before you {action_label}?")
            save_as_btn = box.addButton("Save as New...", QMessageBox.ButtonRole.AcceptRole)
            discard_btn = box.addButton("Discard Changes", QMessageBox.ButtonRole.DestructiveRole)
            box.addButton("Cancel", QMessageBox.ButtonRole.RejectRole)
            box.setDefaultButton(save_as_btn)
        box.exec()
        clicked = box.clickedButton()
        if save_btn is not None and clicked is save_btn:
            return "save"
        if clicked is save_as_btn:
            return "save_as"
        if clicked is discard_btn:
            return "discard"
        return "cancel"

    def _confirm_save_as(self: DashboardMainWindow, new_name_override: str | None) -> bool:
        if new_name_override is None:
            return self.save_session_as()
        cleaned = new_name_override.strip()
        if not cleaned:
            return False
        preset = self._persist_user_preset(cleaned, self._workspace)
        if preset is None:
            return False
        self.toasts.push(f"Saved session \u00b7 {preset.name}")
        return True

    def confirm_unsaved_workspace_changes(
        self: DashboardMainWindow,
        action_label: str = "leave this session",
        *,
        discard_reverts_workspace: bool = False,
        choice_override: str | None = None,
        new_name_override: str | None = None,
    ) -> bool:
        """Prompt to save, save as new, discard, or cancel when workspace is dirty."""
        if not self.is_workspace_dirty():
            return True

        cur = self.active_user_preset()
        choice = (
            choice_override
            if choice_override is not None
            else self._prompt_unsaved_workspace_choice(action_label, cur)
        )
        if choice == "save":
            return self.save_current_session()
        if choice == "save_as":
            return self._confirm_save_as(new_name_override)
        if choice == "discard":
            if discard_reverts_workspace:
                self._workspace = self._saved_workspace
                self.controller.store_settings(workspace=self._saved_workspace)
                self.controller.flush_settings(timeout=1.5)
                self._refresh_window_title()
            return True
        return False

    def _apply_loaded_session_preset(self: DashboardMainWindow, preset: SessionPreset) -> None:
        self.controller.apply_catalog_source_for_preset(preset)
        self._set_active_session_baseline(preset.id, preset.name, preset.workspace, persist=False)
        self.commit_workspace(preset.workspace, notice=f"Loaded session \u00b7 {preset.name}")
        target_demo = demo_source_id_for_preset_id(self.plugin_host, preset.id)
        if target_demo is not None:
            self._demo_source = target_demo
            self.controller.set_demo_source_selection(target_demo)
            if (
                self._demo
                and self.controller.demo_source
                and self.controller.player is None
                and self.controller.active_demo_source_id != target_demo
            ):
                self._start_demo_checked()
            self._sync_menu_states(force=True)

    def apply_session_preset(self: DashboardMainWindow, preset: SessionPreset) -> None:
        """Load ``preset`` onto the workbench and align the active catalog source."""
        self._apply_loaded_session_preset(preset)

    def commit_workspace(
        self: DashboardMainWindow,
        workspace: Workspace,
        *,
        notice: str | None = None,
        preserve_clean_state: bool = False,
        paint: bool = True,
        tabs_only: bool = False,
    ) -> None:
        was_clean = preserve_clean_state and not self.is_workspace_dirty()
        self._workspace = workspace
        changes: dict[str, Any] = {"workspace": workspace}
        if self.controller.settings.active_preset_id != self._active_preset_id:
            changes["active_preset_id"] = self._active_preset_id
        if self.controller.settings.active_preset_name != self._active_preset_name:
            changes["active_preset_name"] = self._active_preset_name
        self.controller.store_settings(**changes)
        if was_clean:
            self._saved_workspace = workspace
            self._saved_workspace_snapshot = workspace_content_snapshot(workspace)
        if tabs_only:
            self.tab_bar.set_tabs(self._workspace.tabs, self._workspace.active_tab_id)
        else:
            self._sync_workspace_ui(paint=paint)
        self._refresh_window_title()
        if notice is not None and notice != "":
            self.toasts.push(notice)

    def dialog_dir(self: DashboardMainWindow, kind: str) -> str:
        """Return the remembered starting directory for file dialogs of ``kind``."""
        saved = self.controller.settings.last_dirs.get(kind, "")
        if saved and Path(saved).exists():
            return saved
        if kind in ("replay", "logs", "export_loop"):
            logs = self.resolved_logs_dir()
            if logs.exists():
                return str(logs)
        return ""

    def remember_dialog_dir(self: DashboardMainWindow, kind: str, path: str | Path) -> None:
        """Persist the parent directory of ``path`` under dialog category ``kind``."""
        p = Path(path)
        folder = p if p.is_dir() else p.parent
        folder_str = str(folder)
        if not folder_str:
            return
        updated = dict(self.controller.settings.last_dirs)
        if updated.get(kind) == folder_str:
            return
        updated[kind] = folder_str
        self.controller.store_settings(last_dirs=updated)

    def resolved_logs_dir(self: DashboardMainWindow) -> Path:
        raw = self.controller.settings.logs_dir.strip()
        if raw:
            return Path(raw).expanduser()
        return dashboard_settings.default_logs_dir(PRODUCT_NAME)

    def _open_connection_settings_from_toast(self: DashboardMainWindow) -> None:
        self.open_settings_dialog(section="connection")

    def _dismiss_connection_error_toast(self: DashboardMainWindow) -> None:
        dismiss_fn = getattr(self.toasts, "dismiss", None)
        if callable(dismiss_fn):
            dismiss_fn(_CONN_ERROR_TOAST_KEY)

    def _show_connection_error_toast(
        self: DashboardMainWindow, detail: str, *, play_cue: bool = True
    ) -> None:
        msg = (detail or "").strip() or "Unable to start live CAN connection"
        if not msg.lower().startswith("connection failed"):
            msg = f"Connection failed: {msg}"
        self.toasts.push(
            msg,
            persistent=True,
            toast_key=_CONN_ERROR_TOAST_KEY,
            action_label="Settings...",
            on_action=self._open_connection_settings_from_toast,
            dismiss_on_action=True,
        )
        if play_cue:
            self.play_cue("error")

    def _effective_live_interface(self: DashboardMainWindow) -> str:
        pid = (self._transport_provider or "").strip().lower()
        iface = (self._transport_interface or "").strip().lower()
        # Hardware ISO-TP (ISO 15765) shares the same physical CAN bus as raw CAN on SM2/J2534;
        # live telemetry automatically opens raw CAN without forcing a manual Settings toggle.
        if pid in {"sm2", "j2534"} and iface == "iso15765":
            return "can"
        return self._transport_interface

    @property
    def live_can_mode_selected(self: DashboardMainWindow) -> bool:
        """Return True when the configured adapter/protocol supports live CAN telemetry."""
        if not (self._transport_provider or "").strip():
            return False
        ok, _err, _np, _ni = self.controller.validate_live_can_transport(
            self._transport_provider,
            self._effective_live_interface(),
        )
        return ok

    @property
    def hardware_listen_only_supported(self: DashboardMainWindow) -> bool:
        """Return True when the active live CAN provider enforces hardware listen-only."""
        if not (self._transport_provider or "").strip():
            return False
        ok, _err, norm_prov, norm_iface = self.controller.validate_live_can_transport(
            self._transport_provider,
            self._effective_live_interface(),
        )
        if not ok:
            return False
        try:
            prov = self.controller.transport_registry.get(norm_prov)
        except KeyError:
            return False
        return bool(prov.supports_hardware_listen_only(norm_iface))

    def _reconnect_primary_protocol_if_active(self: DashboardMainWindow) -> bool:
        return reconnect_primary_protocol_if_active(self)

    def select_raw_can_mode(self: DashboardMainWindow) -> bool:
        if self.bus_exclusive_active or self.controller.player is not None:
            return False
        self._connect_mode = "can"
        self._connect_target_id = ""
        self._demo = False
        return self._start_live_transport()

    def connect_protocol_target(self: DashboardMainWindow, target_id: str) -> bool:
        if self.bus_exclusive_active or self.controller.player is not None:
            return False
        tgt = find_live_polling_target(self, target_id)
        if tgt is None:
            self.toasts.push(f"Unknown diagnostic polling target: {target_id}")
            return False
        return start_protocol_target_checked(self, tgt)

    def open_protocol_parameters_dialog(self: DashboardMainWindow) -> bool:
        return open_protocol_parameters_dialog(self)

    def open_load_logger_xml_dialog(self: DashboardMainWindow) -> bool:
        return open_load_logger_xml_dialog(self)

    def _rebuild_diag_polling_menu(self: DashboardMainWindow) -> None:
        menu = getattr(self, "_diag_polling_menu", None)
        if isinstance(menu, QMenu):
            populate_diagnostic_polling_menu(self, menu)

    def _start_live_transport(self: DashboardMainWindow) -> bool:
        self._dismiss_connection_error_toast()
        resolved_proto_tgt = None
        if getattr(self, "_connect_mode", "can") == "protocol":
            tgt = find_live_polling_target(self, getattr(self, "_connect_target_id", ""))
            if tgt is not None:
                ok_t, _err_t, _hint = self.controller.validate_protocol_target_transport(
                    tgt, self._transport_provider, self._transport_interface
                )
                if ok_t:
                    resolved_proto_tgt = tgt
            if resolved_proto_tgt is None:
                self._connect_mode = "can"
                self._connect_target_id = ""
        if _onboarding.handle_unconfigured_connect(self, open_settings=False):
            return False
        if resolved_proto_tgt is not None:
            return start_protocol_target_checked(self, resolved_proto_tgt)
        if (
            hasattr(self.controller, "validate_live_can_transport")
            and hasattr(self.controller, "compatible_live_polling_targets")
            and not self.live_can_mode_selected
        ):
            compat = self.controller.compatible_live_polling_targets(
                self._transport_provider, self._transport_interface
            )
            if compat:
                return start_protocol_target_checked(self, compat[0])
        ok = self.controller.start_pcan(
            self._channel,
            listen_only=not self._ack,
            provider_id=self._transport_provider,
            interface=self._effective_live_interface(),
            bitrate=self._bitrate,
            transport_options=dict(self._transport_options),
        )
        if not ok and not self.controller.source_is_active():
            self._show_connection_error_toast(self.controller.source_detail)
        return ok

    def toggle_connect(self: DashboardMainWindow) -> None:
        if self.bus_exclusive_active or self.controller.player is not None:
            return
        if self._demo:
            if self.controller.source_is_active():
                self.controller.stop_source()
            else:
                self._start_demo_checked()
            return
        if self.controller.source_is_active():
            self.controller.stop_source()
        elif not _onboarding.handle_unconfigured_connect(self, open_settings=True):
            self._start_live_transport()

    def toggle_ack(self: DashboardMainWindow) -> None:
        if (
            self.bus_exclusive_active
            or not self.live_can_mode_selected
            or self.controller.connection_mode() == "protocol"
        ):
            return
        self._ack = not self._ack
        self.controller.store_settings(
            connection=replace(
                self.controller.settings.connection,
                listen_only=not self._ack,
            )
        )
        if self.controller.source_is_active() and not self._demo and self.controller.player is None:
            self._start_live_transport()
        self._sync_menu_states(force=True)

    def toggle_demo(self: DashboardMainWindow) -> None:
        if self.bus_exclusive_active:
            return
        self._demo = not self._demo
        if self._demo:
            self._start_demo_checked()
        else:
            self.controller.stop_source()

    def select_demo_source(self: DashboardMainWindow, source_id: str) -> None:
        """Select a session-only demo source ('auto', 'universal', or plugin source_id)."""
        if self.bus_exclusive_active:
            return
        self._demo_source = self.controller.set_demo_source_selection(source_id)
        if self._demo and self.controller.player is None:
            self._start_demo_checked()
        self._sync_menu_states(force=True)

    def toggle_record_trc(self: DashboardMainWindow) -> None:
        if self.bus_exclusive_active:
            return
        self.controller.toggle_record_trc()

    def toggle_record(self: DashboardMainWindow) -> None:
        if self.bus_exclusive_active or self.controller.player is not None:
            return
        if self.controller.recorder is not None:
            self.controller.stop_recording()
            self.audio.play("rec_stop")
            return
        logs_dir = self.resolved_logs_dir()
        try:
            logs_dir.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            QMessageBox.warning(
                self, "Recording Folder Error", f"Cannot create logs folder:\n{exc}"
            )
            return
        path = logs_dir / f"{default_recording_name(self.controller.clock)}.mlg"
        if not self.controller.start_recording(path, force=True):
            self.toasts.push(self.controller.record_status or "Recording could not start")
            return
        self._last_recording_path = path
        self.audio.play("rec_start")
        self.toasts.push(f"Recording started \u00b7 {path.name}")

    def save_recording_as(self: DashboardMainWindow) -> None:
        """Save a copy of the active replay file or the last recorded log to a chosen path."""
        src: Path | None = None
        if self.controller.player is not None:
            src = self.controller.player.timeline.path
        elif self._last_recording_path is not None and self._last_recording_path.exists():
            src = self._last_recording_path
        if src is None or not src.exists():
            self.toasts.push("No recording available to save")
            return
        start_dir = self.dialog_dir("logs")
        initial = str(Path(start_dir) / src.name) if start_dir else src.name
        chosen, _ = self.services.dialogs.save_file(
            self,
            "Save Recording As",
            initial,
            "Recordings (*.mlg *.trc *.csv *.tsv);;All files (*)",
        )
        if not chosen:
            return
        dst = Path(chosen)
        if not dst.suffix:
            dst = dst.with_suffix(src.suffix or ".mlg")
        self.remember_dialog_dir("logs", dst)
        try:
            if src.resolve() != dst.resolve():
                shutil.copy2(src, dst)
                if dst.suffix.lower() == ".mlg":
                    with contextlib.suppress(OSError):
                        sync_channels_sidecar(src, dst)
        except OSError as exc:
            QMessageBox.warning(self, "Save Recording Failed", str(exc))
            return
        self._last_recording_path = dst
        self.toasts.push(f"Saved recording \u00b7 {dst.name}")

    def mark_now(self: DashboardMainWindow) -> None:
        if self.bus_exclusive_active:
            return
        marker = self.controller.mark_now()
        if marker is not None:
            dashboard_analytics.track(
                "manual_marker_added",
                {"context": "replay" if self.controller.player is not None else "live"},
            )
            self.audio.play("marker")
            self.toasts.push(f"{marker.label} set · {format_replay_time(marker.time)}")
            self._flash_mark_button()

    def _flash_mark_button(self: DashboardMainWindow) -> None:
        t = self._theme
        self.act_mark.setIcon(render_icon("mark", t.cyan, scaled_px(16)))
        if self.mark_btn is not None:
            self._set_btn_prop(self.mark_btn, "active", "true")

        def _clear() -> None:
            if not self.closed:
                if self.mark_btn is not None:
                    self._set_btn_prop(self.mark_btn, "active", "false")
                self._last_icon_sig = None
                self._refresh_top_icons()

        QTimer.singleShot(350, _clear)

    def toggle_replay_mode(self: DashboardMainWindow) -> None:
        if self.bus_exclusive_active:
            return
        if self.controller.replay_loading is not None:
            self.controller.cancel_replay_load()
            self._replay_bar_open = False
            self.replay_bar.hide()
            self._refresh_top_icons()
            self._sync_menu_states(force=True)
            return
        if self.controller.player is not None:
            self.controller.stop_source()
            self._replay_bar_open = False
            self.replay_bar.hide()
            if self._demo:
                self._start_demo_checked()
            self._refresh_top_icons()
            self._sync_menu_states(force=True)
            return
        self._replay_bar_open = not self._replay_bar_open
        if self._replay_bar_open:
            self.replay_bar.sync_empty()
            self.replay_bar.show()
        else:
            self.replay_bar.hide()
        self._refresh_top_icons()
        self._sync_menu_states(force=True)

    def start_csv_recording_dialog(self: DashboardMainWindow) -> None:
        if self.bus_exclusive_active:
            return
        if self.controller.player is not None:
            self.toasts.push("Stop replay before starting CSV recording")
            return
        if self.controller.recorder is not None:
            self.toasts.push("Recording already active; stop it before starting CSV")
            return
        logs_dir = self.resolved_logs_dir()
        with contextlib.suppress(OSError):
            logs_dir.mkdir(parents=True, exist_ok=True)
        start_dir = self.dialog_dir("logs") or str(logs_dir)
        initial = str(Path(start_dir) / f"{default_recording_name(self.controller.clock)}.csv")
        chosen, selected_filter = self.services.dialogs.save_file(
            self,
            "Record CSV Log",
            initial,
            "CSV Logs (*.csv);;TSV Logs (*.tsv);;All files (*)",
        )
        if not chosen:
            return
        path = Path(chosen)
        filt_low = (selected_filter or "").lower()
        wants_tsv = "tsv" in filt_low
        wants_csv = "csv" in filt_low
        suffix_low = path.suffix.lower()
        if wants_tsv and suffix_low == ".csv":
            path = path.with_suffix(".tsv")
        elif wants_csv and suffix_low == ".tsv":
            path = path.with_suffix(".csv")
        elif suffix_low not in (".csv", ".tsv"):
            default_ext = ".tsv" if wants_tsv else ".csv"
            path = path.with_name(f"{path.name}{default_ext}")
        self.remember_dialog_dir("logs", path)
        if self.controller.start_recording(path, force=True):
            self._last_recording_path = path
            self.audio.play("rec_start")
            self.toasts.push(f"CSV recording started \u00b7 {path.name}")
        else:
            self.toasts.push(
                self.controller.record_status or f"CSV recording failed \u00b7 {path.name}"
            )

    def open_replay_file_dialog(self: DashboardMainWindow) -> None:
        if self.bus_exclusive_active:
            return
        chosen, _ = self.services.dialogs.open_file(
            self,
            "Open Recording for Replay",
            self.dialog_dir("replay"),
            "Recordings (*.mlg *.trc *.csv *.tsv *.log);;All files (*)",
        )
        if chosen:
            path = Path(chosen)
            self.remember_dialog_dir("replay", path)
            self._last_recording_path = path
            self.controller.start_replay(path)

    def open_last_recording(self: DashboardMainWindow) -> None:
        if self.bus_exclusive_active:
            return
        if self._last_recording_path is not None and self._last_recording_path.exists():
            self.controller.start_replay(self._last_recording_path)

    def export_session_json(self: DashboardMainWindow) -> None:
        start_dir = self.dialog_dir("session")
        initial = str(Path(start_dir) / "nulz-session.json") if start_dir else "nulz-session.json"
        chosen, _ = self.services.dialogs.save_file(
            self,
            "Export Session Layout",
            initial,
            "Session JSON (*.json)",
        )
        if not chosen:
            return
        path = Path(chosen)
        if path.suffix.lower() != ".json":
            path = path.with_suffix(".json")
        self.remember_dialog_dir("session", path)
        payload = json.dumps(self._workspace.to_dict(), indent=2) + "\n"
        path.write_text(payload, encoding="utf-8")
        self.toasts.push(f"Exported session \u00b7 {path.name}")

    def import_session_json(self: DashboardMainWindow, *, confirm: bool = True) -> None:
        chosen, _ = self.services.dialogs.open_file(
            self,
            "Import Session Layout",
            self.dialog_dir("session"),
            "Session JSON (*.json);;All files (*)",
        )
        if not chosen:
            return
        self.remember_dialog_dir("session", chosen)
        try:
            data = json.loads(Path(chosen).read_text(encoding="utf-8"))
            ws = Workspace.from_dict(data, registry=self.widget_registry)
        except (OSError, ValueError, TypeError) as exc:
            QMessageBox.warning(self, "Import Session Failed", str(exc))
            return
        if confirm and self._workspace.tabs:
            if self.is_workspace_dirty():
                if not self.confirm_unsaved_workspace_changes(f'import "{Path(chosen).name}"'):
                    return
            else:
                ans = QMessageBox.question(
                    self,
                    "Import Session",
                    f'Replace the current workspace with "{Path(chosen).name}"?',
                    QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                    QMessageBox.StandardButton.No,
                )
                if ans != QMessageBox.StandardButton.Yes:
                    return
        self._set_active_session_baseline("", Path(chosen).stem, ws, persist=False)
        self.commit_workspace(ws, notice=f"Imported session \u00b7 {Path(chosen).name}")

    def _on_replay_speed_changed(self: DashboardMainWindow, speed: float) -> None:
        if self.controller.player is not None:
            self.controller.player.set_speed(speed, self.controller.clock.monotonic())

    def _on_replay_seek(self: DashboardMainWindow, target: float) -> None:
        self.controller.replay_seek(target)
