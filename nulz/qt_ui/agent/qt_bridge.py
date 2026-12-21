"""Thread-safe QtWorkbenchBridge marshaling MCP calls onto the Qt main thread."""

from __future__ import annotations

from concurrent.futures import Future, TimeoutError as FutureTimeoutError
from pathlib import Path
import tempfile
from typing import TYPE_CHECKING, Any, Callable, Sequence, TypeVar

from PySide6.QtCore import QBuffer, QByteArray, QIODevice, QObject, Qt, QThread, Signal
from PySide6.QtWidgets import QMessageBox, QWidget

from nulz import settings as dashboard_settings
from nulz.controller import DashboardController
from nulz.mcp.bridge import (
    CanTxApprovalDecision,
    CanTxConfirmationRequest,
    CanTxGate,
    RomEditConfirmationRequest,
    UiFocusSnapshot,
)
from nulz.mcp.errors import BridgeClosedError, McpToolError
from nulz.qt_ui.agent.can_confirm_dialog import CanTxConfirmDialog
from nulz.raw_bus import RawBusMonitor
from nulz.rom.defs import RomDefinitionPack, default_definition_pack_path
from nulz.rom.engine import RomSession
from nulz.rom.tracker import RomLiveTracker
from nulz.workspace import Workspace

if TYPE_CHECKING:
    from nulz.qt_ui.shell import DashboardMainWindow

T = TypeVar("T")


class QtWorkbenchBridge(QObject):
    """Marshal background MCP tool calls safely onto the Qt main UI thread."""

    _dispatch_requested = Signal(object)

    def __init__(
        self,
        window: DashboardMainWindow,
        *,
        artifacts_dir: Path | None = None,
    ) -> None:
        super().__init__(window)
        self.window = window
        self._closed = False
        self._can_tx_gate = CanTxGate()
        if hasattr(window.controller, "add_source_stop_listener"):
            window.controller.add_source_stop_listener(
                self._can_tx_gate.revoke_session_grants
            )
        self._can_tx_confirmer_override: Callable[
            [CanTxConfirmationRequest], CanTxApprovalDecision
        ] | None = None
        self._rom_edit_confirmer_override: Callable[
            [RomEditConfirmationRequest], bool
        ] | None = None
        self._artifacts_dir = Path(artifacts_dir) if artifacts_dir is not None else None
        self._temp_artifacts: tempfile.TemporaryDirectory[str] | None = None
        self._dispatch_requested.connect(
            self._run_dispatched,
            Qt.ConnectionType.QueuedConnection,
        )

    def set_can_tx_confirmer(
        self,
        confirmer: Callable[[CanTxConfirmationRequest], CanTxApprovalDecision] | None,
    ) -> None:
        """Install an optional custom confirmer (e.g. inline chat CanTxConfirmCard)."""
        self._can_tx_confirmer_override = confirmer

    def set_rom_edit_confirmer(
        self,
        confirmer: Callable[[RomEditConfirmationRequest], bool] | None,
    ) -> None:
        self._rom_edit_confirmer_override = confirmer

    def close(self) -> None:
        self._closed = True
        if hasattr(self.window.controller, "remove_source_stop_listener"):
            self.window.controller.remove_source_stop_listener(
                self._can_tx_gate.revoke_session_grants
            )
        if self._temp_artifacts is not None:
            try:
                self._temp_artifacts.cleanup()
            except OSError:
                pass
            self._temp_artifacts = None

    def _is_closed(self) -> bool:
        return bool(
            self._closed
            or getattr(self.window, "closed", False)
            or self.window.controller.closing
        )

    def _run_dispatched(self, payload: tuple[Callable[[], object], Future]) -> None:
        fn, future = payload
        if not future.set_running_or_notify_cancel():
            return
        if self._is_closed():
            future.set_exception(BridgeClosedError("Dashboard window is closing."))
            return
        try:
            future.set_result(fn())
        except BaseException as error:
            future.set_exception(error)

    def invoke(self, fn: Callable[[], T], *, timeout_s: float = 15.0) -> T:
        if self._is_closed():
            raise BridgeClosedError("Dashboard window is closing.")
        if QThread.currentThread() == self.thread():
            return fn()
        future: Future = Future()
        self._dispatch_requested.emit((fn, future))
        try:
            return future.result(timeout=timeout_s)
        except FutureTimeoutError as error:
            future.cancel()
            raise McpToolError(
                f"Timed out waiting {timeout_s:.1f}s for the Qt UI thread."
            ) from error

    def controller(self) -> DashboardController:
        return self.window.controller

    def workspace(self) -> Workspace:
        return self.window.workspace

    def rom_session(self) -> RomSession | None:
        rom_plugin = getattr(self.window, "rom_plugin", None)
        return getattr(rom_plugin, "session", None)

    def rom_tracker(self) -> RomLiveTracker | None:
        rom_plugin = getattr(self.window, "rom_plugin", None)
        return getattr(rom_plugin, "tracker", None)

    def raw_bus_monitor(self) -> RawBusMonitor:
        return self.window.controller.raw_bus_monitor

    def can_tx_gate(self) -> CanTxGate:
        return self._can_tx_gate

    def is_flashing_active(self) -> bool:
        return bool(getattr(self.window, "_flashing_active", False))

    def confirm_can_tx(
        self, request: CanTxConfirmationRequest
    ) -> CanTxApprovalDecision:
        if self.is_flashing_active():
            return CanTxApprovalDecision("deny", "Blocked while ECU flashing is active.")
        if self._can_tx_confirmer_override is not None:
            return self._can_tx_confirmer_override(request)
        dlg = CanTxConfirmDialog(request, parent=self.window)
        dlg.exec()
        return dlg.decision()

    def confirm_rom_edit(self, request: RomEditConfirmationRequest) -> bool:
        if self.is_flashing_active():
            return False
        if self._rom_edit_confirmer_override is not None:
            return bool(self._rom_edit_confirmer_override(request))
        ans = QMessageBox.question(
            self.window,
            "Confirm In-Memory ROM Edit",
            f"Apply {request.op} to {request.table_name} ({request.changed_cells} cell(s))?\n\n"
            f"Rationale: {request.rationale}\n\n"
            "Changes remain in memory only and can be undone with Ctrl+Z.",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        return ans == QMessageBox.StandardButton.Yes

    def _find_rom_card(self, table_id: str):
        canvas = self.window.workspace_area.canvas
        for card in canvas.all_cards():
            body = getattr(card, "body", None)
            if getattr(body, "table_id", None) == table_id:
                return card
            opts = getattr(card.spec, "options", None) or {}
            if opts.get("table_id") == table_id:
                return card
        return None

    def _table_canvas_for_card(self, card):
        if card is None:
            return None
        for obj in (card, getattr(card, "body", None)):
            if obj is None:
                continue
            for attr in ("table_canvas", "_table_canvas", "canvas"):
                tc = getattr(obj, attr, None)
                if tc is not None and hasattr(tc, "select_cells"):
                    return tc
        return None

    def ui_focus(self) -> UiFocusSnapshot:
        ws = self.window.workspace
        active_tab = ws.active_tab
        canvas = self.window.workspace_area.canvas
        focused_id = getattr(canvas, "_selected_id", None)
        cards = getattr(canvas, "_cards", {})
        focused_card = cards.get(focused_id) if focused_id else None
        focused_type = (
            focused_card.spec.type if focused_card is not None else None
        )

        active_rom_table_id: str | None = None
        selected_rom_cells: tuple[tuple[int, int], ...] = ()
        candidate_cards = []
        if focused_card is not None:
            candidate_cards.append(focused_card)
        for card in cards.values():
            if card is not focused_card:
                candidate_cards.append(card)
        for card in candidate_cards:
            body = getattr(card, "body", None)
            table_id = getattr(body, "table_id", None)
            if not table_id:
                opts = getattr(card.spec, "options", None) or {}
                raw_tid = opts.get("table_id")
                table_id = raw_tid if isinstance(raw_tid, str) and raw_tid else None
            if table_id:
                active_rom_table_id = table_id
                tcanvas = self._table_canvas_for_card(card)
                if tcanvas is not None and hasattr(tcanvas, "selected_cells"):
                    raw_sel = tcanvas.selected_cells
                    sel_list = raw_sel() if callable(raw_sel) else raw_sel
                    selected_rom_cells = tuple(
                        (int(r), int(c)) for r, c in sel_list
                    )
                break

        visible_docks = tuple(
            spec.dock_id
            for spec in self.window.dock_registry.all()
            if self.window.dock_host.is_dock_visible(spec.dock_id)
        )
        rom_plugin = getattr(self.window, "rom_plugin", None)
        compare_view = str(getattr(rom_plugin, "_compare_view", "current"))
        footer = getattr(self.window, "footer", None)

        return UiFocusSnapshot(
            active_tab_id=active_tab.id if active_tab is not None else None,
            active_tab_name=active_tab.name if active_tab is not None else None,
            focused_widget_id=focused_id if isinstance(focused_id, str) else None,
            focused_widget_type=focused_type,
            active_rom_table_id=active_rom_table_id,
            selected_rom_cells=selected_rom_cells,
            visible_docks=visible_docks,
            theme=self.window.controller.settings.theme,
            rom_compare_view=compare_view,
            health_footer_expanded=bool(getattr(footer, "expanded", False)),
            fps_overlay=bool(self.window.controller.settings.show_fps_overlay),
        )

    def commit_workspace(
        self, workspace: Workspace, *, notice: str | None = None
    ) -> None:
        self.window.commit_workspace(workspace, notice=notice)

    def store_settings(self, **changes: Any) -> None:
        self.window.controller.store_settings(**changes)

    def _require_rom_plugin(self):
        plugin = getattr(self.window, "rom_plugin", None)
        if plugin is None:
            raise McpToolError("ROM calibration plugin is not installed.")
        return plugin

    def load_definition_pack(self, path: Path) -> RomDefinitionPack:
        plugin = self._require_rom_plugin()
        return plugin.load_definition_pack(path, persist=True, replace_sources=False)

    def open_rom(
        self, rom_path: Path, *, defs_path: Path | None = None
    ) -> RomSession:
        plugin = self._require_rom_plugin()
        prev_entries = list(plugin.def_manager.entries())
        prev_pack = plugin.pack
        loaded_defs = False
        if defs_path is not None:
            plugin.load_definition_pack(defs_path, persist=False, replace_sources=False)
            loaded_defs = True
        elif plugin.pack is None:
            cand_fn = getattr(plugin, "_default_definition_candidates", None)
            default_packs = (
                list(cand_fn())
                if callable(cand_fn)
                else (
                    [p] if (p := default_definition_pack_path()) is not None else []
                )
            )
            if not default_packs:
                raise McpToolError("No ROM definition pack loaded; pass defs_path.")
            loaded_any = False
            for cand in reversed(default_packs):
                try:
                    plugin.load_definition_pack(
                        cand, persist=False, replace_sources=False
                    )
                    loaded_any = True
                except Exception:
                    continue
            if not loaded_any or plugin.pack is None:
                raise McpToolError("No ROM definition pack loaded; pass defs_path.")
            loaded_defs = True
        existing = plugin.session_manager.find_by_path(rom_path)
        reuse_existing = existing is not None and defs_path is None
        if reuse_existing and existing is not None and not existing.is_dirty:
            try:
                disk_bytes = Path(rom_path).expanduser().resolve().read_bytes()
                if disk_bytes != existing.session._saved_bytes:
                    reuse_existing = False
            except OSError:
                pass
        try:
            session = plugin.open_rom(
                rom_path, interactive=False, reuse_existing=reuse_existing
            )
        except Exception:
            if loaded_defs:
                # Roll back definition manager entries so failed open_rom has no side effects.
                try:
                    plugin.apply_definition_sources(prev_entries, persist=False)
                except Exception:
                    plugin.pack = prev_pack
            raise
        if (
            existing is not None
            and not reuse_existing
            and not existing.is_dirty
            and existing.session is not session
        ):
            old_label = existing.label
            new_sid = plugin.session_manager.active_session_id
            plugin.session_manager.close_session(existing.session_id)
            if new_sid is not None and new_sid != existing.session_id:
                plugin.session_manager.rename_session(new_sid, old_label)
            plugin.tree_dock.set_open_sessions(
                plugin.session_manager.sessions,
                plugin.session_manager.active_session_id,
            )
            plugin._refresh_chrome(tree_mode="badges")
        if defs_path is not None:
            plugin.apply_definition_sources(
                list(plugin.def_manager.entries()), persist=True
            )
        return session

    def load_compare_rom(self, path: Path) -> list[str]:
        plugin = self._require_rom_plugin()
        return plugin.load_compare(path)

    def clear_compare_rom(self) -> None:
        plugin = self._require_rom_plugin()
        plugin.clear_compare()

    def notify_rom_edited(
        self,
        *,
        summary: str = "",
        table_id: str | None = None,
        cells: Sequence[tuple[int, int]] = (),
        can_undo: bool = False,
    ) -> None:
        plugin = getattr(self.window, "rom_plugin", None)
        edited_sid = (
            plugin.session_manager.active_session_id if plugin is not None else None
        )
        if plugin is not None:
            plugin._on_rom_edited()
            if table_id is None:
                plugin._refresh_open_cards()
            else:
                from nulz.qt_ui.rom.card_2d import Rom2DWidgetCard
                from nulz.qt_ui.rom.card_3d import Rom3DWidgetCard
                from nulz.qt_ui.rom.card_params import RomParamsWidgetCard

                for card in self.window.workspace_area.canvas.all_cards():
                    if isinstance(card, RomParamsWidgetCard):
                        card.sync_values_in_place(only_table_id=table_id)
                    elif isinstance(card, Rom3DWidgetCard) and card._table_id == table_id:
                        card._last_meta_sig = None
                        card._last_static_sig = None
                        card._last_render_sig = None
                        card.table_canvas._invalidate_static()
                        card._update_meta()
                        if cells:
                            card.table_canvas.select_cells([(int(r), int(c)) for r, c in cells])
                        else:
                            card.table_canvas.update()
                        card.surface_canvas.update()
                    elif isinstance(card, Rom2DWidgetCard) and card._table_id == table_id:
                        card._last_meta_sig = None
                        card._last_static_sig = None
                        card._last_render_sig = None
                        card.table_canvas._invalidate_static()
                        card._update_meta()
                        if cells:
                            card.table_canvas.select_cells([(int(r), int(c)) for r, c in cells])
                        else:
                            card.table_canvas.update()
                        card.curve_canvas.update()
        if summary:
            if can_undo and plugin is not None and edited_sid is not None:
                def _undo_edited_session(sid: str = edited_sid) -> None:
                    if plugin.session_manager.active_session_id == sid:
                        plugin.undo_edit()
                        return
                    try:
                        target_sess = plugin.session_manager.get(sid)
                    except KeyError:
                        return
                    tx = target_sess.undo()
                    if tx is not None:
                        plugin._refresh_chrome(tree_mode="badges")
                        self.window.toasts.push(f"Undo: {tx.label}")

                self.window.toasts.push(
                    summary,
                    action_label="Undo",
                    on_action=_undo_edited_session,
                )
            else:
                self.window.toasts.push(summary)

    def notify_rom_exported(self, path: Path, *, summary: str = "") -> None:
        self.window.remember_dialog_dir("export_rom", str(path))
        plugin = getattr(self.window, "rom_plugin", None)
        if plugin is not None:
            plugin._refresh_chrome(tree_mode="badges")
        self.window.toasts.push(summary or f"Exported verified ROM · {path.name}")

    def open_rom_table_widget(
        self,
        table_id: str,
        *,
        select_cells: Sequence[tuple[int, int]] = (),
        force_new: bool = False,
    ) -> str | None:
        plugin = self._require_rom_plugin()
        spec = plugin.open_table_widget(table_id, force_new=force_new)
        widget_id = spec.id if spec is not None else None
        card = (
            self.window.workspace_area.canvas.card(widget_id)
            if widget_id is not None
            else self._find_rom_card(table_id)
        )
        tcanvas = self._table_canvas_for_card(card)
        if tcanvas is not None and select_cells:
            tcanvas.select_cells([(int(r), int(c)) for r, c in select_cells])
        return widget_id

    def set_rom_compare_view(self, mode: str) -> None:
        plugin = self._require_rom_plugin()
        plugin.set_compare_view(mode)

    def focus_widget(self, widget_id: str) -> bool:
        ws = self.window.workspace
        for tab in ws.tabs:
            for w in tab.widgets:
                if w.id == widget_id:
                    if ws.active_tab_id != tab.id:
                        self.window.select_tab(tab.id)
                    self.window.focus_widget(widget_id)
                    return True
        return False

    def set_dock_visible(self, dock_id: str, visible: bool) -> bool:
        if not self.window.dock_registry.has(dock_id):
            raise McpToolError(f"Unknown dock_id: {dock_id!r}")
        self.window.dock_host.set_dock_visible(dock_id, bool(visible))
        self.window._refresh_top_icons()
        self.window._sync_menu_states(force=True)
        return self.window.dock_host.is_dock_visible(dock_id)

    def set_ui_flags(
        self,
        *,
        theme: str | None = None,
        health_footer_expanded: bool | None = None,
        fps_overlay: bool | None = None,
    ) -> None:
        if theme is not None:
            norm = dashboard_settings.normalize_theme(theme)
            self.window.controller.store_settings(theme=norm)
            self.window.apply_theme_name(norm)
        if health_footer_expanded is not None:
            self.window.footer.set_expanded(bool(health_footer_expanded))
        if fps_overlay is not None:
            enabled = bool(fps_overlay)
            self.window.controller.store_settings(show_fps_overlay=enabled)
            self.window.fps_overlay.setVisible(enabled)
            if enabled:
                self.window.fps_overlay.reposition()
        self.window._sync_menu_states(force=True)

    def capture_image(
        self,
        target: str,
        *,
        widget_id: str | None = None,
        dock_id: str | None = None,
        max_edge: int = 1600,
    ) -> tuple[bytes, int, int]:
        widget: QWidget | None = None
        if target == "window":
            widget = self.window
        elif target == "canvas":
            widget = self.window.workspace_area
        elif target == "widget":
            if widget_id:
                widget = self.window.workspace_area.canvas.card(widget_id)
            if widget is None:
                raise McpToolError(f"Widget not visible on active tab: {widget_id!r}")
        elif target == "dock":
            if dock_id:
                widget = self.window.dock_host.dock_widget(dock_id)
            if widget is None:
                raise McpToolError(f"Dock widget not found: {dock_id!r}")
        else:
            raise McpToolError(f"Unsupported capture target: {target!r}")

        pixmap = widget.grab()
        if pixmap.isNull():
            raise McpToolError(f"Failed to grab screenshot for target {target!r}.")
        if max(pixmap.width(), pixmap.height()) > max_edge:
            pixmap = pixmap.scaled(
                max_edge,
                max_edge,
                Qt.AspectRatioMode.KeepAspectRatio,
                Qt.TransformationMode.SmoothTransformation,
            )
        byte_array = QByteArray()
        buf = QBuffer(byte_array)
        buf.open(QIODevice.OpenModeFlag.WriteOnly)
        ok = pixmap.save(buf, "PNG")
        buf.close()
        if not ok:
            raise McpToolError("Failed to encode screenshot as PNG.")
        return bytes(byte_array.data()), pixmap.width(), pixmap.height()

    def artifacts_dir(self) -> Path:
        if self._artifacts_dir is None:
            self._temp_artifacts = tempfile.TemporaryDirectory(
                prefix="nulz-mcp-artifacts-"
            )
            self._artifacts_dir = Path(self._temp_artifacts.name)
        self._artifacts_dir.mkdir(parents=True, exist_ok=True)
        return self._artifacts_dir

    def sync_source_mode(
        self,
        *,
        channel: str | None = None,
        can_id: int | None = None,
        ack: bool | None = None,
        demo: bool | None = None,
        provider_id: str | None = None,
        interface: str | None = None,
        bitrate: int | None = None,
    ) -> None:
        if provider_id is not None:
            self.window._transport_provider = str(provider_id).strip().lower() or "python-can"
        if interface is not None:
            self.window._transport_interface = str(interface).strip().lower() or "pcan"
        if bitrate is not None and int(bitrate) > 0:
            self.window._bitrate = int(bitrate)
        if channel is not None:
            self.window._channel = channel
        del can_id
        if ack is not None:
            self.window._ack = bool(ack)
        if demo is not None:
            self.window._demo = bool(demo)
        self.window._refresh_top_icons(force=True)
        self.window._sync_menu_states(force=True)
