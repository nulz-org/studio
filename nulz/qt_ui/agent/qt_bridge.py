"""Thread-safe QtWorkbenchBridge marshaling MCP calls onto the Qt main thread."""

from __future__ import annotations

import contextlib
import logging
import sys
import tempfile
from concurrent.futures import Future
from concurrent.futures import TimeoutError as FutureTimeoutError
from pathlib import Path
from typing import TYPE_CHECKING, Literal, TypeVar, cast

from PySide6.QtCore import QBuffer, QByteArray, QIODevice, QObject, Qt, QThread, Signal
from PySide6.QtWidgets import QMessageBox, QWidget

from nulz import settings as dashboard_settings
from nulz.mcp.bridge import (
    CanTxApprovalDecision,
    CanTxConfirmationRequest,
    CanTxGate,
    RomEditConfirmationRequest,
    UiFocusSnapshot,
)
from nulz.mcp.bus_sessions import close_bus_sessions
from nulz.mcp.errors import BridgeClosedError, McpToolError
from nulz.qt_ui.agent.can_confirm_dialog import CanTxConfirmDialog
from nulz.rom.defs import RomDefinitionPack, default_definition_pack_path
from nulz.rom.engine import RomSession
from nulz.rom.live_tuning import LiveTuningManagerProtocol
from nulz.rom.tracker import RomLiveTracker

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping, Sequence

    from nulz.controller import DashboardController
    from nulz.qt_ui.rom.plugin import RomWorkbenchPlugin
    from nulz.qt_ui.shell import DashboardMainWindow
    from nulz.raw_bus import RawBusMonitor
    from nulz.rom.manager import ManagedRomSession
    from nulz.workspace import SessionPreset, Workspace

T = TypeVar("T")
_LOG = logging.getLogger(__name__)


def _loaded_rom_class(module_name: str, class_name: str) -> type | None:
    mod = sys.modules.get(module_name)
    cls = getattr(mod, class_name, None) if mod is not None else None
    return cls if isinstance(cls, type) else None


def _refresh_rom_table_canvas(
    card: object,
    cells: Sequence[tuple[int, int]],
    *,
    is_3d: bool,
) -> None:
    table_canvas = getattr(card, "table_canvas", None)
    if table_canvas is not None:
        inv_fn = getattr(table_canvas, "_invalidate_static", None)
        if callable(inv_fn):
            inv_fn()
        if cells:
            table_canvas.select_cells([(int(r), int(c)) for r, c in cells])
        else:
            table_canvas.update()
    aux = getattr(card, "surface_canvas" if is_3d else "curve_canvas", None)
    if aux is not None:
        aux.update()


def _refresh_rom_card_in_place(
    card: object,
    table_id: str,
    cells: Sequence[tuple[int, int]],
) -> None:
    params_cls = _loaded_rom_class("nulz.qt_ui.rom.card_params", "RomParamsWidgetCard")
    if params_cls is not None and isinstance(card, params_cls):
        sync_fn = getattr(card, "sync_values_in_place", None)
        if callable(sync_fn):
            sync_fn(only_table_id=table_id)
        return

    card3d_cls = _loaded_rom_class("nulz.qt_ui.rom.card_3d", "Rom3DWidgetCard")
    card2d_cls = _loaded_rom_class("nulz.qt_ui.rom.card_2d", "Rom2DWidgetCard")
    is_3d = card3d_cls is not None and isinstance(card, card3d_cls)
    is_2d = card2d_cls is not None and isinstance(card, card2d_cls)
    if not (is_3d or is_2d) or getattr(card, "_table_id", None) != table_id:
        return

    for attr in ("_last_meta_sig", "_last_static_sig", "_last_render_sig"):
        setattr(card, attr, None)
    upd_meta = getattr(card, "_update_meta", None)
    if callable(upd_meta):
        upd_meta()
    _refresh_rom_table_canvas(card, cells, is_3d=is_3d)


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
            window.controller.add_source_stop_listener(self._on_source_stopped)
        self._can_tx_confirmer_override: (
            Callable[[CanTxConfirmationRequest], CanTxApprovalDecision] | None
        ) = None
        self._session_can_tx_confirmer: (
            Callable[[str, CanTxConfirmationRequest], CanTxApprovalDecision | None] | None
        ) = None
        self._rom_edit_confirmer_override: Callable[[RomEditConfirmationRequest], bool] | None = (
            None
        )
        self._artifacts_dir = Path(artifacts_dir) if artifacts_dir is not None else None
        self._temp_artifacts: tempfile.TemporaryDirectory[str] | None = None
        self._dispatch_requested.connect(
            self._run_dispatched,
            Qt.ConnectionType.QueuedConnection,
        )

    def _on_source_stopped(self) -> None:
        self._can_tx_gate.revoke_session_grants(bus_type="can")
        if self._is_closed() or self.is_flashing_active() or self.is_service_action_active():
            self._can_tx_gate.revoke_session_grants()
            close_bus_sessions(self)

    def set_can_tx_confirmer(
        self,
        confirmer: Callable[[CanTxConfirmationRequest], CanTxApprovalDecision] | None,
    ) -> None:
        """Install an optional custom confirmer (e.g. inline chat CanTxConfirmCard)."""
        self._can_tx_confirmer_override = confirmer

    def set_session_can_tx_confirmer(
        self,
        confirmer: Callable[[str, CanTxConfirmationRequest], CanTxApprovalDecision | None] | None,
    ) -> None:
        """Install an off-GUI-thread confirmer for embedded agent sessions."""
        self._session_can_tx_confirmer = confirmer

    def confirm_can_tx_for_session(
        self,
        session_id: str,
        request: CanTxConfirmationRequest,
    ) -> CanTxApprovalDecision | None:
        """Route embedded agent CAN TX confirmation off the Qt main thread."""
        confirmer = self._session_can_tx_confirmer
        if confirmer is None:
            return None
        return confirmer(session_id, request)

    def set_rom_edit_confirmer(
        self,
        confirmer: Callable[[RomEditConfirmationRequest], bool] | None,
    ) -> None:
        self._rom_edit_confirmer_override = confirmer

    def close(self) -> None:
        self._closed = True
        close_bus_sessions(self)
        if hasattr(self.window.controller, "remove_source_stop_listener"):
            self.window.controller.remove_source_stop_listener(self._on_source_stopped)
        if self._temp_artifacts is not None:
            with contextlib.suppress(OSError):
                self._temp_artifacts.cleanup()
            self._temp_artifacts = None

    def _is_closed(self) -> bool:
        return bool(
            self._closed or getattr(self.window, "closed", False) or self.window.controller.closing
        )

    def _run_dispatched(self, payload: tuple[Callable[[], object], Future[object]]) -> None:
        fn, future = payload
        if not future.set_running_or_notify_cancel():
            return
        if self._is_closed():
            future.set_exception(BridgeClosedError("Dashboard window is closing."))
            return
        try:
            future.set_result(fn())
        except BaseException as error:  # noqa: BLE001
            future.set_exception(error)

    def invoke(self, fn: Callable[[], T], *, timeout_s: float = 15.0) -> T:
        if self._is_closed():
            raise BridgeClosedError("Dashboard window is closing.")
        if QThread.currentThread() == self.thread():
            return fn()
        future: Future[T] = Future()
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
        sess = getattr(rom_plugin, "session", None)
        return sess if isinstance(sess, RomSession) else None

    def rom_tracker(self) -> RomLiveTracker | None:
        rom_plugin = getattr(self.window, "rom_plugin", None)
        tracker = getattr(rom_plugin, "tracker", None)
        return tracker if isinstance(tracker, RomLiveTracker) else None

    def live_tuning_manager(self) -> LiveTuningManagerProtocol | None:
        rom_plugin = getattr(self.window, "rom_plugin", None)
        mgr = getattr(rom_plugin, "live_tuning", None)
        return mgr if isinstance(mgr, LiveTuningManagerProtocol) else None

    def raw_bus_monitor(self) -> RawBusMonitor:
        return self.window.controller.raw_bus_monitor

    def can_tx_gate(self) -> CanTxGate:
        return self._can_tx_gate

    def is_flashing_active(self) -> bool:
        return bool(getattr(self.window, "_flashing_active", False))

    def is_service_action_active(self) -> bool:
        return bool(getattr(self.window, "_service_action_active", False))

    def confirm_can_tx(self, request: CanTxConfirmationRequest) -> CanTxApprovalDecision:
        if self.is_flashing_active():
            return CanTxApprovalDecision("deny", "Blocked while ECU flashing is active.")
        if self.is_service_action_active():
            return CanTxApprovalDecision("deny", "Blocked while a service function is active.")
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

    def _find_rom_card(self, table_id: str) -> object | None:
        canvas = self.window.workspace_area.canvas
        for card in canvas.all_cards():
            body = getattr(card, "body", None)
            if getattr(body, "table_id", None) == table_id:
                return card
            opts = getattr(card.spec, "options", None) or {}
            if opts.get("table_id") == table_id:
                return card
        return None

    def _table_canvas_for_card(self, card: object) -> object | None:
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

    def _active_rom_focus(
        self, cards: Mapping[object, object], focused_card: object | None
    ) -> tuple[str | None, tuple[tuple[int, int], ...]]:
        candidate_cards: list[object] = []
        if focused_card is not None:
            candidate_cards.append(focused_card)
        candidate_cards.extend(c for c in cards.values() if c is not focused_card)
        for card in candidate_cards:
            body = getattr(card, "body", None)
            raw_tid = getattr(body, "table_id", None)
            table_id = raw_tid if isinstance(raw_tid, str) and raw_tid else None
            if table_id is None:
                spec = getattr(card, "spec", None)
                opts = getattr(spec, "options", None) or {}
                opt_tid = opts.get("table_id")
                table_id = opt_tid if isinstance(opt_tid, str) and opt_tid else None
            if table_id is None:
                continue
            selected: tuple[tuple[int, int], ...] = ()
            tcanvas = self._table_canvas_for_card(card)
            if tcanvas is not None and hasattr(tcanvas, "selected_cells"):
                raw_sel = getattr(tcanvas, "selected_cells", ())
                sel_list = raw_sel() if callable(raw_sel) else raw_sel
                if isinstance(sel_list, (list, tuple)):
                    selected = tuple((int(r), int(c)) for r, c in sel_list)
            return table_id, selected
        return None, ()

    def ui_focus(self) -> UiFocusSnapshot:
        ws = self.window.workspace
        active_tab = ws.active_tab
        canvas = self.window.workspace_area.canvas
        focused_id = getattr(canvas, "_selected_id", None)
        raw_cards = getattr(canvas, "_cards", None)
        cards: dict[object, object] = {}
        if isinstance(raw_cards, dict):
            cards.update(raw_cards)
        focused_card = cards.get(focused_id) if focused_id else None
        focused_spec = getattr(focused_card, "spec", None)
        focused_type = getattr(focused_spec, "type", None) if focused_spec is not None else None
        active_rom_table_id, selected_rom_cells = self._active_rom_focus(cards, focused_card)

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
            focused_widget_type=str(focused_type) if isinstance(focused_type, str) else None,
            active_rom_table_id=active_rom_table_id,
            selected_rom_cells=selected_rom_cells,
            visible_docks=visible_docks,
            theme=self.window.controller.settings.theme,
            rom_compare_view=compare_view,
            health_footer_expanded=bool(getattr(footer, "expanded", False)),
            fps_overlay=bool(self.window.controller.settings.show_fps_overlay),
        )

    def commit_workspace(self, workspace: Workspace, *, notice: str | None = None) -> None:
        self.window.commit_workspace(workspace, notice=notice)

    def apply_preset(self, preset: SessionPreset) -> None:
        self.window.apply_session_preset(preset)

    def store_settings(self, **changes: object) -> None:
        self.window.controller.store_settings(**changes)
        if "active_preset_id" in changes or "active_preset_name" in changes:
            st = self.window.controller.settings
            self.window._active_preset_id = st.active_preset_id  # noqa: SLF001
            self.window._active_preset_name = st.active_preset_name  # noqa: SLF001
            self.window._refresh_window_title()  # noqa: SLF001

    def _require_rom_plugin(self) -> RomWorkbenchPlugin:
        plugin = getattr(self.window, "rom_plugin", None)
        if plugin is None:
            raise McpToolError("ROM calibration plugin is not installed.")
        return cast("RomWorkbenchPlugin", plugin)

    def load_definition_pack(self, path: Path) -> RomDefinitionPack:
        plugin = self._require_rom_plugin()
        return plugin.load_definition_pack(path, persist=True, replace_sources=False)

    @staticmethod
    def _ensure_definition_pack(plugin: RomWorkbenchPlugin, defs_path: Path | None) -> bool:
        if defs_path is not None:
            plugin.load_definition_pack(defs_path, persist=False, replace_sources=False)
            return True
        if getattr(plugin, "pack", None) is not None:
            return False
        cand_fn = getattr(plugin, "_default_definition_candidates", None)
        default_packs = (
            list(cand_fn())
            if callable(cand_fn)
            else ([p] if (p := default_definition_pack_path()) is not None else [])
        )
        if not default_packs:
            raise McpToolError("No ROM definition pack loaded; pass defs_path.")
        loaded_any = False
        for cand in reversed(default_packs):
            try:
                plugin.load_definition_pack(cand, persist=False, replace_sources=False)
                loaded_any = True
            except Exception:  # noqa: BLE001
                _LOG.debug("Skipping unusable default ROM definition pack %s", cand)
        if not loaded_any or getattr(plugin, "pack", None) is None:
            raise McpToolError("No ROM definition pack loaded; pass defs_path.")
        return True

    @staticmethod
    def _should_reuse_rom_session(
        existing: ManagedRomSession | None, rom_path: Path, defs_path: Path | None
    ) -> bool:
        if existing is None or defs_path is not None:
            return False
        if not existing.is_dirty:
            with contextlib.suppress(OSError):
                disk_bytes = Path(rom_path).expanduser().resolve().read_bytes()
                saved = getattr(existing.session, "_saved_bytes", None)
                if saved is not None and disk_bytes != saved:
                    return False
        return True

    def open_rom(self, rom_path: Path, *, defs_path: Path | None = None) -> RomSession:
        plugin = self._require_rom_plugin()
        prev_entries = list(plugin.def_manager.entries())
        prev_pack = getattr(plugin, "pack", None)
        loaded_defs = self._ensure_definition_pack(plugin, defs_path)
        existing = plugin.session_manager.find_by_path(rom_path)
        reuse_existing = self._should_reuse_rom_session(existing, rom_path, defs_path)
        try:
            session = plugin.open_rom(rom_path, interactive=False, reuse_existing=reuse_existing)
        except Exception:
            if loaded_defs:
                try:
                    plugin.apply_definition_sources(prev_entries, persist=False)
                except Exception:  # noqa: BLE001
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
            refresh_chrome = getattr(plugin, "_refresh_chrome", None)
            if callable(refresh_chrome):
                refresh_chrome(tree_mode="badges")
        if defs_path is not None:
            plugin.apply_definition_sources(list(plugin.def_manager.entries()), persist=True)
        return session

    def load_compare_rom(self, path: Path) -> list[str]:
        plugin = self._require_rom_plugin()
        return list(plugin.load_compare(path))

    def clear_compare_rom(self) -> None:
        plugin = self._require_rom_plugin()
        plugin.clear_compare()

    def _push_rom_edit_toast(
        self,
        plugin: RomWorkbenchPlugin | None,
        summary: str,
        edited_sid: str | None,
        *,
        can_undo: bool,
    ) -> None:
        if not summary:
            return
        if not (can_undo and plugin is not None and edited_sid is not None):
            self.window.toasts.push(summary)
            return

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
                refresh_chrome = getattr(plugin, "_refresh_chrome", None)
                if callable(refresh_chrome):
                    refresh_chrome(tree_mode="badges")
                self.window.toasts.push(f"Undo: {tx.label}")

        self.window.toasts.push(summary, action_label="Undo", on_action=_undo_edited_session)

    def notify_rom_edited(
        self,
        *,
        summary: str = "",
        table_id: str | None = None,
        cells: Sequence[tuple[int, int]] = (),
        can_undo: bool = False,
    ) -> None:
        plugin = getattr(self.window, "rom_plugin", None)
        edited_sid = plugin.session_manager.active_session_id if plugin is not None else None
        if plugin is not None:
            on_edited = getattr(plugin, "_on_rom_edited", None)
            if callable(on_edited):
                on_edited()
            if table_id is None:
                refresh_cards = getattr(plugin, "_refresh_open_cards", None)
                if callable(refresh_cards):
                    refresh_cards()
            else:
                for card in self.window.workspace_area.canvas.all_cards():
                    _refresh_rom_card_in_place(card, table_id, cells)
        self._push_rom_edit_toast(plugin, summary, edited_sid, can_undo=can_undo)

    def notify_rom_exported(self, path: Path, *, summary: str = "") -> None:
        self.window.remember_dialog_dir("export_rom", str(path))
        plugin = getattr(self.window, "rom_plugin", None)
        refresh_chrome = getattr(plugin, "_refresh_chrome", None) if plugin is not None else None
        if callable(refresh_chrome):
            refresh_chrome(tree_mode="badges")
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
        widget_id: str | None = str(spec.id) if spec is not None else None
        card = (
            self.window.workspace_area.canvas.card(widget_id)
            if widget_id is not None
            else self._find_rom_card(table_id)
        )
        tcanvas = self._table_canvas_for_card(card)
        select_fn = getattr(tcanvas, "select_cells", None) if tcanvas is not None else None
        if callable(select_fn) and select_cells:
            select_fn([(int(r), int(c)) for r, c in select_cells])
        return widget_id

    def set_rom_compare_view(self, mode: str) -> None:
        plugin = self._require_rom_plugin()
        plugin.set_compare_view(cast("Literal['current', 'compare', 'delta', 'pct_diff']", mode))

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

    def _sync_window_chrome(
        self, *, refresh_icons: bool = False, force_icons: bool = False
    ) -> None:
        if refresh_icons:
            refresh_fn = getattr(self.window, "_refresh_top_icons", None)
            if callable(refresh_fn):
                if force_icons:
                    refresh_fn(force=True)
                else:
                    refresh_fn()
        sync_fn = getattr(self.window, "_sync_menu_states", None)
        if callable(sync_fn):
            sync_fn(force=True)

    def set_dock_visible(self, dock_id: str, visible: bool) -> bool:  # noqa: FBT001
        if not self.window.dock_registry.has(dock_id):
            raise McpToolError(f"Unknown dock_id: {dock_id!r}")
        self.window.dock_host.set_dock_visible(dock_id, visible=bool(visible))
        self._sync_window_chrome(refresh_icons=True)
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
        self._sync_window_chrome()

    def _resolve_capture_widget(
        self, target: str, widget_id: str | None, dock_id: str | None
    ) -> QWidget:
        widget: QWidget | None = None
        if target == "window":
            widget = self.window
        elif target == "canvas":
            widget = self.window.workspace_area
        elif target == "widget":
            if widget_id is not None and widget_id != "":
                widget = self.window.workspace_area.canvas.card(widget_id)
            if widget is None:
                raise McpToolError(f"Widget not visible on active tab: {widget_id!r}")
        elif target == "dock":
            if dock_id is not None and dock_id != "":
                widget = self.window.dock_host.dock_widget(dock_id)
            if widget is None:
                raise McpToolError(f"Dock widget not found: {dock_id!r}")
        else:
            raise McpToolError(f"Unsupported capture target: {target!r}")
        return widget

    def capture_image(
        self,
        target: str,
        *,
        widget_id: str | None = None,
        dock_id: str | None = None,
        max_edge: int = 1600,
    ) -> tuple[bytes, int, int]:
        widget = self._resolve_capture_widget(target, widget_id, dock_id)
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
            self._temp_artifacts = tempfile.TemporaryDirectory(prefix="nulz-mcp-artifacts-")
            self._artifacts_dir = Path(self._temp_artifacts.name)
        self._artifacts_dir.mkdir(parents=True, exist_ok=True)
        return self._artifacts_dir

    def sync_source_mode(  # noqa: PLR0913
        self,
        *,
        channel: str | None = None,
        can_id: int | None = None,
        ack: bool | None = None,
        demo: bool | None = None,
        provider_id: str | None = None,
        interface: str | None = None,
        bitrate: int | None = None,
        transport_options: Mapping[str, object] | None = None,
        connect_mode: str | None = None,
        connect_target_id: str | None = None,
    ) -> None:
        del can_id
        optional_fields: tuple[tuple[str, object], ...] = (
            (
                "_transport_provider",
                (str(provider_id).strip().lower() or "python-can")
                if provider_id is not None
                else None,
            ),
            (
                "_transport_interface",
                (str(interface).strip().lower() or "pcan") if interface is not None else None,
            ),
            ("_bitrate", int(bitrate) if bitrate is not None and int(bitrate) > 0 else None),
            ("_channel", channel),
            ("_ack", bool(ack) if ack is not None else None),
            ("_demo", bool(demo) if demo is not None else None),
            (
                "_transport_options",
                dict(transport_options) if transport_options is not None else None,
            ),
            (
                "_connect_mode",
                (str(connect_mode).strip().lower() or "can") if connect_mode is not None else None,
            ),
            (
                "_connect_target_id",
                str(connect_target_id).strip() if connect_target_id is not None else None,
            ),
        )
        for attr, value in optional_fields:
            if value is not None:
                setattr(self.window, attr, value)
        self._sync_window_chrome(refresh_icons=True, force_icons=True)
