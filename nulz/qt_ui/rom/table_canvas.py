"""Pure QPainter 3D/2D heatmap table canvas with keyboard editing and table context menu."""

from __future__ import annotations

import contextlib
from typing import TYPE_CHECKING

from PySide6.QtCore import QPoint, Qt
from PySide6.QtWidgets import QMenu, QWidget

from nulz.qt_ui.rom.compare_ui import (
    populate_compare_view_menu,
    session_allows_compare_view,
)
from nulz.qt_ui.rom.table_canvas_core import (
    LIVE_SYNC_INDICATOR_COLORS,
    classify_nudge_key,
    live_badge_presentation,
)
from nulz.qt_ui.rom.table_canvas_paint import _RomTableCanvasPaintBase
from nulz.qt_ui.rom.ui_helpers import attach_rom_table_to_chat, has_agent_plugin
from nulz.rom.ops import (
    extrapolate_horizontal,
    extrapolate_vertical,
    interpolate_2d,
    interpolate_horizontal,
    interpolate_vertical,
    nudge_selection,
    smooth_selection,
)
from nulz.rom.tracker import TRAIL_LENGTH_CHOICES, RomLiveTracker

if TYPE_CHECKING:
    from collections.abc import Callable

    from PySide6.QtGui import QKeyEvent, QMouseEvent

    from nulz.qt_ui.services import DialogService
    from nulz.rom.defs import TableDef
    from nulz.rom.engine import RomSession
    from nulz.rom.live_tuning import LiveSyncState
    from nulz.rom.ops import TableViewMode


class _RomTableCanvas(_RomTableCanvasPaintBase):
    """Pure QPainter 3D/2D heatmap table with static-layer cache, keyboard editing, and overlay."""

    def __init__(  # noqa: PLR0913
        self,
        get_session: Callable[[], RomSession | None],
        get_tracker: Callable[[], RomLiveTracker],
        table_id: str,
        parent: QWidget | None = None,
        *,
        cell_live_state_fn: Callable[[int], LiveSyncState] | None = None,
        get_dialogs: Callable[[], DialogService] | None = None,
    ) -> None:
        super().__init__(
            get_session,
            get_tracker,
            table_id,
            parent=parent,
            cell_live_state_fn=cell_live_state_fn,
            get_dialogs=get_dialogs,
        )
        self.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.customContextMenuRequested.connect(self._open_context_menu)

    def mousePressEvent(self, event: QMouseEvent) -> None:
        if event.button() == Qt.MouseButton.LeftButton:
            cell = self._cell_at(event.position().toPoint())
            if cell is not None:
                self.setFocus()
                if event.modifiers() & Qt.KeyboardModifier.ShiftModifier:
                    self._set_rect_selection(self._anchor, cell)
                else:
                    self._anchor = cell
                    self._selecting = True
                    self._set_rect_selection(cell, cell)
                event.accept()
                return
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event: QMouseEvent) -> None:
        if self._selecting and (event.buttons() & Qt.MouseButton.LeftButton):
            cell = self._cell_at(event.position().toPoint())
            if cell is not None:
                self._set_rect_selection(self._anchor, cell)
                event.accept()
                return
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event: QMouseEvent) -> None:
        if event.button() == Qt.MouseButton.LeftButton and self._selecting:
            self._selecting = False
            event.accept()
            return
        super().mouseReleaseEvent(event)

    def mouseDoubleClickEvent(self, event: QMouseEvent) -> None:
        if event.button() == Qt.MouseButton.LeftButton:
            cell = self._cell_at(event.position().toPoint())
            if cell is not None:
                if self._ensure_editable_view():
                    self.math_requested.emit("")
                event.accept()
                return
        super().mouseDoubleClickEvent(event)

    def _handle_arrow_key(self, key: int, tbl: TableDef, *, shift: bool) -> bool:
        if key not in (Qt.Key.Key_Left, Qt.Key.Key_Right, Qt.Key.Key_Up, Qt.Key.Key_Down):
            return False
        step_r = -1 if key == Qt.Key.Key_Up else (1 if key == Qt.Key.Key_Down else 0)
        if tbl.is_3d and self._reverse_y:
            step_r = -step_r
        dc = -1 if key == Qt.Key.Key_Left else (1 if key == Qt.Key.Key_Right else 0)
        nr = max(0, min(tbl.rows - 1, self._cursor[0] + step_r))
        nc = max(0, min(tbl.cols - 1, self._cursor[1] + dc))
        if shift:
            self._set_rect_selection(self._anchor, (nr, nc))
        else:
            self._anchor = (nr, nc)
            self._set_rect_selection((nr, nc), (nr, nc))
        return True

    def _handle_ctrl_shortcut(
        self, key: int, session: RomSession, tbl: TableDef, *, shift: bool
    ) -> bool:
        if key == Qt.Key.Key_A:
            self._anchor = (0, 0)
            self._set_rect_selection((0, 0), (tbl.rows - 1, tbl.cols - 1))
            return True
        if key == Qt.Key.Key_C:
            self._copy_tsv()
            return True
        if key == Qt.Key.Key_V:
            self._paste_tsv()
            return True
        if key in (Qt.Key.Key_Z, Qt.Key.Key_Y):
            if self._ensure_editable_view():
                do_redo = key == Qt.Key.Key_Y or shift
                if (session.redo() if do_redo else session.undo()) is not None:
                    self._after_edit()
            return True
        return False

    def _handle_table_letter_shortcut(
        self, key: int, session: RomSession, tbl: TableDef, *, shift: bool
    ) -> bool:
        if key == Qt.Key.Key_V:
            self._run_op(interpolate_vertical)
            return True
        if key == Qt.Key.Key_B:
            self._run_op(interpolate_2d)
            return True
        if key == Qt.Key.Key_H:
            if len(self._selected) > 1:
                self._run_op(interpolate_horizontal)
            else:
                self.set_gradient(not self._gradient)
            return True
        if key == Qt.Key.Key_K:
            if len(self._selected) > 1:
                self._run_op(smooth_selection)
            else:
                self.view_toggle_requested.emit()
            return True
        if key == Qt.Key.Key_O:
            if len(self._selected) > 1:
                self._run_op(smooth_selection)
            elif self._ensure_editable_view() and session.undo_short_term(tbl.id):
                self._after_edit()
            return True
        return self._handle_revert_or_axis_shortcut(key, session, tbl, shift=shift)

    def _handle_revert_or_axis_shortcut(
        self, key: int, session: RomSession, tbl: TableDef, *, shift: bool
    ) -> bool:
        if key == Qt.Key.Key_U or (key == Qt.Key.Key_X and shift):
            if self._ensure_editable_view():
                with contextlib.suppress(KeyError, ValueError, IndexError):
                    if session.revert_selection(tbl.id, self._clamp_selection(tbl)):
                        self._after_edit()
            return True
        if key == Qt.Key.Key_X:
            self.axis_setup_requested.emit()
            return True
        return False

    def _dispatch_key_event(self, event: QKeyEvent, session: RomSession, tbl: TableDef) -> bool:
        key = event.key()
        mods = event.modifiers()
        ctrl = bool(mods & (Qt.KeyboardModifier.ControlModifier | Qt.KeyboardModifier.MetaModifier))
        shift = bool(mods & Qt.KeyboardModifier.ShiftModifier)
        alt = bool(mods & Qt.KeyboardModifier.AltModifier)

        if self._handle_arrow_key(key, tbl, shift=shift):
            return True
        if ctrl and self._handle_ctrl_shortcut(key, session, tbl, shift=shift):
            return True
        if key in (Qt.Key.Key_Return, Qt.Key.Key_Enter, Qt.Key.Key_F2):
            if self._ensure_editable_view():
                self.math_requested.emit("")
            return True
        nudge = classify_nudge_key(event)
        if nudge is not None:
            if self._ensure_editable_view():
                steps, coarse = nudge
                self._run_op(
                    lambda s, tid, cells, st=steps, co=coarse: nudge_selection(
                        s, tid, cells, steps=st, coarse=co
                    )
                )
            return True
        if not ctrl and not alt:
            typed = event.text()
            if typed and len(typed) == 1 and (typed.isdigit() or typed in (".", "*", "/", "%")):
                if self._ensure_editable_view():
                    self.math_requested.emit(typed)
                return True
        return not ctrl and self._handle_table_letter_shortcut(key, session, tbl, shift=shift)

    def keyPressEvent(self, event: QKeyEvent) -> None:
        session = self._get_session()
        tbl = self._table_def()
        if session is None or tbl is None:
            super().keyPressEvent(event)
            return
        if self._dispatch_key_event(event, session, tbl):
            event.accept()
            return
        super().keyPressEvent(event)

    def _add_edit_menu_actions(self, menu: QMenu, session: RomSession, tbl: TableDef) -> None:
        editable = self._view_mode == "current"
        multi = editable and len(self._selected) > 1
        edit_act = menu.addAction("Edit Value...\tEnter", lambda: self.math_requested.emit(""))
        edit_act.setEnabled(editable)
        undo_st = menu.addAction(
            "Undo Short Term Changes",
            lambda: self._run_session_bool(lambda: session.undo_short_term(tbl.id)),
        )
        undo_st.setEnabled(editable and session.has_short_term_baseline(tbl.id))
        rev_sel = menu.addAction(
            "Revert Selected to Stock\tU",
            lambda: self._run_session_bool(
                lambda: session.revert_selection(tbl.id, self._selected)
            ),
        )
        rev_sel.setEnabled(editable)
        rev_all = menu.addAction(
            "Revert Entire Table to Stock",
            lambda: self._run_session_bool(lambda: session.revert_table(tbl.id)),
        )
        rev_all.setEnabled(editable)

        menu.addSeparator()
        for label, fn in (
            ("Smooth Selection\tO", smooth_selection),
            ("Interpolate Horizontal\tH", interpolate_horizontal),
        ):
            act = menu.addAction(label, lambda f=fn: self._run_op(f))
            act.setEnabled(multi)
        if tbl.is_3d:
            for label, fn in (
                ("Interpolate Vertical\tV", interpolate_vertical),
                ("Interpolate 2D Bilinear\tB", interpolate_2d),
            ):
                act = menu.addAction(label, lambda f=fn: self._run_op(f))
                act.setEnabled(multi)
        ext_menu = menu.addMenu("Extrapolate")
        ext_menu.setEnabled(editable)
        ext_h = ext_menu.addAction(
            "Extrapolate Horizontal", lambda: self._run_op(extrapolate_horizontal)
        )
        ext_h.setEnabled(editable)
        if tbl.is_3d:
            ext_v = ext_menu.addAction(
                "Extrapolate Vertical", lambda: self._run_op(extrapolate_vertical)
            )
            ext_v.setEnabled(editable)

    def _add_tracking_menu_actions(
        self, menu: QMenu, tracker: RomLiveTracker, tbl: TableDef
    ) -> None:
        menu.addAction("Axis Setup...\tX", self.axis_setup_requested.emit)
        if tbl.is_3d:
            grad_act = menu.addAction("Colour Gradient Visible\tH")
            grad_act.setCheckable(True)
            grad_act.setChecked(self._gradient)
            grad_act.triggered.connect(lambda checked=False: self.set_gradient(bool(checked)))

            rev_act = menu.addAction("Reverse Load Axis")
            rev_act.setCheckable(True)
            rev_act.setChecked(self._reverse_y)
            rev_act.triggered.connect(lambda checked=False: self.set_reverse_y(bool(checked)))

        menu.addSeparator()
        cross_act = menu.addAction("Logged Value Cross Hairs")
        cross_act.setCheckable(True)
        cross_act.setChecked(self._crosshair)
        cross_act.triggered.connect(lambda checked=False: self.set_crosshair(bool(checked)))

        trail_act = menu.addAction(f"Snake Trail ({tracker.trail_length} pts)")
        trail_act.setCheckable(True)
        trail_act.setChecked(self._snake_trail)
        trail_act.triggered.connect(lambda checked=False: self.set_snake_trail(bool(checked)))

        tlen_menu = menu.addMenu("Trail Length")
        for n_pts in TRAIL_LENGTH_CHOICES:
            ta = tlen_menu.addAction(f"{n_pts} pts")
            ta.setCheckable(True)
            ta.setChecked(tracker.trail_length == n_pts)
            ta.triggered.connect(
                lambda _c=False, n=n_pts: (tracker.set_trail_length(n), self.update())
            )
        menu.addAction(
            "Clear Snake Trail",
            lambda: (tracker.reset(tbl.id, scope="trail"), self.update()),
        )

        hit_menu = menu.addMenu("Hit Overlay")
        for hm_key, hm_lbl in (("off", "Off"), ("hits", "Hit Count"), ("avg", "Avg Log")):
            ha = hit_menu.addAction(hm_lbl)
            ha.setCheckable(True)
            ha.setChecked(self._hit_mode == hm_key)
            ha.triggered.connect(lambda _c=False, m=hm_key: self.set_hit_mode(m))
        menu.addAction(
            "Reset Hit Count",
            lambda: (tracker.reset(tbl.id, scope="hits"), self.update()),
        )

    def _emit_view_mode(self, mode: TableViewMode) -> None:
        self.view_mode_requested.emit(mode)

    def _open_context_menu(self, pos: QPoint) -> None:
        session = self._get_session()
        tbl = self._table_def()
        if session is None or tbl is None:
            return
        tracker = self._get_tracker()
        menu = QMenu(self)

        self._add_edit_menu_actions(menu, session, tbl)
        menu.addSeparator()
        self._add_tracking_menu_actions(menu, tracker, tbl)

        menu.addSeparator()
        if tbl.is_3d:
            proj_menu = menu.addMenu("3D Projection")
            for pk, pl in (("persp", "Perspective"), ("iso", "Isometric")):
                pa = proj_menu.addAction(pl)
                pa.setCheckable(True)
                pa.setChecked(self._projection == pk)
                pa.triggered.connect(
                    lambda _c=False, p=pk: (
                        self.set_projection_state(p),
                        self.projection_requested.emit(p),
                    )
                )
        menu.addAction("Switch to Graphic View\tK", self.view_toggle_requested.emit)
        cmp_menu = menu.addMenu("Compare View")
        populate_compare_view_menu(
            cmp_menu,
            self._view_mode,
            self._emit_view_mode,
            allow_compare_modes=session_allows_compare_view(session),
        )

        menu.addSeparator()
        menu.addAction("Copy TSV\tCtrl+C", self._copy_tsv)
        paste_act = menu.addAction("Paste TSV\tCtrl+V", self._paste_tsv)
        paste_act.setEnabled(self._view_mode == "current")
        menu.addAction("Export Table CSV...", self._export_csv)

        if has_agent_plugin(self):
            menu.addSeparator()
            sel_cells = list(self.selected_cells)
            lbl = (
                f"Attach Selected Cells ({len(sel_cells)}) to AI Chat"
                if sel_cells
                else "Attach Table to AI Chat"
            )
            menu.addAction(
                lbl,
                lambda cells_arg=sel_cells: attach_rom_table_to_chat(
                    self, tbl.id, cells=cells_arg or None
                ),
            )

        menu.exec(self.mapToGlobal(pos))


__all__ = [
    "LIVE_SYNC_INDICATOR_COLORS",
    "_RomTableCanvas",
    "classify_nudge_key",
    "live_badge_presentation",
]
