"""Interactive state, projection, and input handling for ``_Rom3DSurfaceCanvas``."""

from __future__ import annotations

import contextlib
import math
from typing import TYPE_CHECKING

from PySide6.QtCore import QEvent, QPoint, QPointF, QRectF, Qt, Signal
from PySide6.QtWidgets import QWidget

from nulz.qt_ui.rom.table_canvas import classify_nudge_key
from nulz.qt_ui.rom.ui_helpers import push_window_toast
from nulz.qt_ui.theme import DARK_THEME, ThemeTokens
from nulz.rom.ops import TableViewMode, nudge_selection

if TYPE_CHECKING:
    from collections.abc import Callable

    from PySide6.QtGui import QKeyEvent, QMouseEvent, QWheelEvent

    from nulz.rom.engine import RomSession
    from nulz.rom.tracker import RomLiveTracker


class _Rom3DSurfaceCanvasBase(QWidget):
    """Camera, projection, selection, and mouse/keyboard input for the 3D surface viewer."""

    edited = Signal()
    math_requested = Signal(str)
    projection_toggled = Signal()
    edit_mode_toggled = Signal()
    view_toggle_requested = Signal()

    DEFAULT_YAW = -0.68
    DEFAULT_PITCH = 0.55
    DEFAULT_ZOOM = 1.0

    def __init__(  # noqa: PLR0913
        self,
        get_session: Callable[[], RomSession | None],
        get_tracker: Callable[[], RomLiveTracker],
        table_id: str,
        *,
        get_selected: Callable[[], list[tuple[int, int]]] | None = None,
        set_selected: Callable[[list[tuple[int, int]], tuple[int, int] | None], None] | None = None,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._get_session = get_session
        self._get_tracker = get_tracker
        self._get_selected = get_selected
        self._set_selected = set_selected
        self._table_id = table_id
        self._theme: ThemeTokens = DARK_THEME
        self._projection: str = "iso"  # "iso" | "persp"
        self._mode: str = "orbit"  # "orbit" | "edit"
        self._view_mode: TableViewMode = "current"
        self._yaw = self.DEFAULT_YAW
        self._pitch = self.DEFAULT_PITCH
        self._zoom = self.DEFAULT_ZOOM
        self._drag_last: QPoint | None = None
        self._box_start: QPointF | None = None
        self._box_cur: QPointF | None = None
        self._hover_node: tuple[int, int] | None = None
        self._edit_node: tuple[int, int] | None = None
        self._edit_start_vals: dict[tuple[int, int], float] = {}
        self._edit_start_y: float = 0.0
        self._edit_last_delta: float = 0.0
        self._projected_nodes: dict[tuple[int, int], QPointF] = {}
        self.setMinimumHeight(140)
        self.setMouseTracking(True)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)

    def set_table_id(self, table_id: str) -> None:
        self._table_id = table_id
        self._edit_node = None
        self._hover_node = None
        self._edit_start_vals.clear()
        self.update()

    def set_theme(self, theme: ThemeTokens) -> None:
        self._theme = theme
        self.update()

    def set_projection(self, proj: str) -> None:
        self._projection = "iso" if proj == "iso" else "persp"
        self.update()

    def set_interaction_mode(self, mode: str) -> None:
        self._mode = "edit" if mode == "edit" else "orbit"
        self._sync_cursor()
        self.update()

    def set_view_mode(self, mode: TableViewMode) -> None:
        self._view_mode = mode
        if mode != "current":
            self._edit_node = None
            self._edit_start_vals.clear()
        self._sync_cursor()
        self.update()

    def set_camera(
        self,
        *,
        yaw: float | None = None,
        pitch: float | None = None,
        zoom: float | None = None,
    ) -> None:
        if yaw is not None:
            self._yaw = float(yaw)
        if pitch is not None:
            self._pitch = float(pitch)
        if zoom is not None:
            self._zoom = float(zoom)
        self.update()

    def reset_camera(self) -> None:
        self._yaw = self.DEFAULT_YAW
        self._pitch = self.DEFAULT_PITCH
        self._zoom = self.DEFAULT_ZOOM
        self.update()

    def _selected_set(self) -> set[tuple[int, int]]:
        if self._get_selected is None:
            return set()
        return set(self._get_selected())

    def _anchor_cell(self) -> tuple[int, int] | None:
        if self._get_selected is None:
            return None
        cells = self._get_selected()
        return cells[0] if cells else None

    def _hit_vertex(self, pt: QPointF, max_dist: float = 14.0) -> tuple[int, int] | None:
        best: tuple[int, int] | None = None
        best_dist = max_dist
        for coord, scr in self._projected_nodes.items():
            d = math.hypot(scr.x() - pt.x(), scr.y() - pt.y())
            if d < best_dist:
                best_dist = d
                best = coord
        return best

    def _sync_cursor(self, mods: Qt.KeyboardModifier = Qt.KeyboardModifier.NoModifier) -> None:
        if self._edit_node is not None:
            self.setCursor(Qt.CursorShape.SizeVerCursor)
            return
        if self._box_start is not None:
            self.setCursor(Qt.CursorShape.CrossCursor)
            return
        if self._drag_last is not None:
            self.setCursor(Qt.CursorShape.ClosedHandCursor)
            return
        shift = bool(mods & Qt.KeyboardModifier.ShiftModifier)
        alt = bool(mods & Qt.KeyboardModifier.AltModifier)
        if self._hover_node is not None:
            want_edit = self._view_mode == "current" and (
                (self._mode == "edit" and not alt and not shift)
                or (
                    self._mode == "orbit" and not shift and self._hover_node in self._selected_set()
                )
            )
            self.setCursor(
                Qt.CursorShape.SizeVerCursor if want_edit else Qt.CursorShape.PointingHandCursor
            )
        elif shift or (self._mode == "edit" and not alt):
            self.setCursor(Qt.CursorShape.CrossCursor)
        else:
            self.setCursor(Qt.CursorShape.OpenHandCursor)

    def _project_point(self, nx: float, ny: float, nz: float, w: float, h: float) -> QPointF:
        cx = nx * 2.0 - 1.0
        cy = ny * 2.0 - 1.0
        cz = nz * 1.15 - 0.45
        cos_y, sin_y = math.cos(self._yaw), math.sin(self._yaw)
        cos_p, sin_p = math.cos(self._pitch), math.sin(self._pitch)

        rx = cx * cos_y - cy * sin_y
        ry = cx * sin_y + cy * cos_y
        rz = cz * cos_p - ry * sin_p
        depth = cz * sin_p + ry * cos_p

        scale = min(w, h) * 0.24 * self._zoom
        if self._projection == "persp":
            persp = 3.2 / max(1.2, 3.2 - depth * 0.85)
            scale *= persp
        return QPointF(w * 0.56 + rx * scale, h * 0.46 - rz * scale)

    def wheelEvent(self, event: QWheelEvent) -> None:
        dy = event.angleDelta().y()
        if dy != 0:
            factor = 1.1 if dy > 0 else (1.0 / 1.1)
            self._zoom = max(0.55, min(1.85, self._zoom * factor))
            self.update()
            event.accept()
            return
        super().wheelEvent(event)

    def _dispatch_surface_key(self, event: QKeyEvent) -> bool:
        key = event.key()
        mods = event.modifiers()
        ctrl = bool(mods & (Qt.KeyboardModifier.ControlModifier | Qt.KeyboardModifier.MetaModifier))
        shift = bool(mods & Qt.KeyboardModifier.ShiftModifier)
        session = self._get_session()

        if not ctrl:
            if key == Qt.Key.Key_P:
                self.projection_toggled.emit()
                return True
            if key == Qt.Key.Key_E:
                self.edit_mode_toggled.emit()
                return True
            if key == Qt.Key.Key_K:
                self.view_toggle_requested.emit()
                return True
            if key == Qt.Key.Key_R:
                self.reset_camera()
                return True
        if key in (Qt.Key.Key_Return, Qt.Key.Key_Enter, Qt.Key.Key_F2):
            if self._view_mode != "current":
                push_window_toast(self, "Switch to Current view to edit cells")
            else:
                self.math_requested.emit("")
            return True
        return self._dispatch_surface_edit_key(event, session, ctrl=ctrl, shift=shift)

    def _dispatch_surface_edit_key(
        self,
        event: QKeyEvent,
        session: RomSession | None,
        *,
        ctrl: bool,
        shift: bool,
    ) -> bool:
        key = event.key()
        nudge = classify_nudge_key(event)
        if nudge is not None and session is not None and self._table_id:
            if self._view_mode != "current":
                push_window_toast(self, "Switch to Current view to edit cells")
                return True
            steps, coarse = nudge
            sel = self._selected_set() or {(0, 0)}
            with contextlib.suppress(KeyError, ValueError, ZeroDivisionError, IndexError):
                if session.active_scaling(self._table_id).is_writable and nudge_selection(
                    session, self._table_id, sel, steps=steps, coarse=coarse
                ):
                    self.edited.emit()
                    self.update()
            return True
        if ctrl and key in (Qt.Key.Key_Z, Qt.Key.Key_Y) and session is not None:
            if self._view_mode != "current":
                push_window_toast(self, "Switch to Current view to edit cells")
                return True
            do_redo = key == Qt.Key.Key_Y or shift
            if (session.redo() if do_redo else session.undo()) is not None:
                self.edited.emit()
                self.update()
            return True
        return False

    def keyPressEvent(self, event: QKeyEvent) -> None:
        if self._dispatch_surface_key(event):
            event.accept()
            return
        super().keyPressEvent(event)

    def mouseDoubleClickEvent(self, event: QMouseEvent) -> None:
        if event.button() == Qt.MouseButton.LeftButton:
            best = self._hit_vertex(event.position())
            if best is not None:
                if self._set_selected is not None and best not in self._selected_set():
                    self._set_selected([best], best)
                if self._view_mode != "current":
                    push_window_toast(self, "Switch to Current view to edit cells")
                else:
                    self.math_requested.emit("")
                event.accept()
                return
        super().mouseDoubleClickEvent(event)

    def _toggle_vertex_selection(self, best: tuple[int, int]) -> None:
        if self._set_selected is None:
            return
        sel = self._selected_set()
        if best in sel and len(sel) > 1:
            sel.remove(best)
            next_anchor = self._anchor_cell()
            if next_anchor not in sel:
                next_anchor = min(sel)
            self._set_selected(sorted(sel), next_anchor)
        else:
            sel.add(best)
            self._set_selected(sorted(sel), best)
        self.update()

    def _select_vertex_range(self, best: tuple[int, int]) -> None:
        if self._set_selected is None:
            return
        anchor = self._anchor_cell() or best
        r0, r1 = min(anchor[0], best[0]), max(anchor[0], best[0])
        c0, c1 = min(anchor[1], best[1]), max(anchor[1], best[1])
        cells = [(r, c) for r in range(r0, r1 + 1) for c in range(c0, c1 + 1)]
        self._set_selected(cells, anchor)
        self.update()

    def _capture_drag_start_vals(
        self, session: RomSession, targets: list[tuple[int, int]]
    ) -> dict[tuple[int, int], float]:
        start_vals: dict[tuple[int, int], float] = {}
        for cell in targets:
            try:
                val = session.read_cell(self._table_id, cell[0], cell[1])
            except (KeyError, ValueError, IndexError):
                continue
            if math.isfinite(val):
                start_vals[cell] = val
        return start_vals

    def _begin_z_edit_drag(
        self, best: tuple[int, int], pt: QPointF, mods: Qt.KeyboardModifier
    ) -> bool:
        session = self._get_session()
        if session is None:
            return False
        try:
            scaling = session.active_scaling(self._table_id)
        except KeyError:
            scaling = None
        if scaling is not None and not scaling.is_writable:
            push_window_toast(self, f"Read-only scaling ({scaling.units}): cannot drag surface")
            return True
        sel = self._selected_set()
        if best in sel and len(sel) > 1:
            targets = sorted(sel)
        else:
            targets = [best]
            if self._set_selected is not None:
                self._set_selected(targets, best)
        try:
            anchor_val = session.read_cell(self._table_id, best[0], best[1])
        except (KeyError, ValueError, IndexError):
            anchor_val = math.nan
        if not math.isfinite(anchor_val):
            return True
        self._edit_node = best
        self._edit_start_vals = self._capture_drag_start_vals(session, targets)
        self._edit_start_y = float(pt.y())
        self._edit_last_delta = 0.0
        self._sync_cursor(mods)
        self.update()
        return True

    def mousePressEvent(self, event: QMouseEvent) -> None:
        if event.button() != Qt.MouseButton.LeftButton:
            super().mousePressEvent(event)
            return
        self.setFocus()
        pt = event.position()
        mods = event.modifiers()
        shift = bool(mods & Qt.KeyboardModifier.ShiftModifier)
        ctrl = bool(mods & (Qt.KeyboardModifier.ControlModifier | Qt.KeyboardModifier.MetaModifier))
        alt = bool(mods & Qt.KeyboardModifier.AltModifier)
        best = self._hit_vertex(pt)

        if ctrl and best is not None and self._set_selected is not None:
            self._toggle_vertex_selection(best)
            event.accept()
            return
        if shift and best is not None and self._set_selected is not None:
            self._select_vertex_range(best)
            event.accept()
            return
        if (shift and best is None) or (self._mode == "edit" and not alt and best is None):
            self._box_start = pt
            self._box_cur = pt
            self._sync_cursor(mods)
            self.update()
            event.accept()
            return

        if (
            self._view_mode == "current"
            and best is not None
            and not alt
            and (self._mode == "edit" or best in self._selected_set())
            and self._begin_z_edit_drag(best, pt, mods)
        ):
            event.accept()
            return
        if best is not None and not alt and self._set_selected is not None:
            self._set_selected([best], best)
        self._drag_last = pt.toPoint()
        self._sync_cursor(mods)
        self.update()
        event.accept()

    def mouseMoveEvent(self, event: QMouseEvent) -> None:
        pt = event.position()
        mods = event.modifiers()
        if not (event.buttons() & Qt.MouseButton.LeftButton):
            hovered = self._hit_vertex(pt)
            if hovered != self._hover_node:
                self._hover_node = hovered
                self.update()
            self._sync_cursor(mods)
            return
        if self._box_start is not None:
            self._box_cur = pt
            box = QRectF(self._box_start, self._box_cur).normalized()
            if self._set_selected is not None:
                picked = sorted(
                    coord for coord, scr in self._projected_nodes.items() if box.contains(scr)
                )
                if picked:
                    self._set_selected(picked, picked[0])
            self.update()
            event.accept()
            return
        if self._edit_node is not None and self._edit_start_vals:
            session = self._get_session()
            if session is not None:
                with contextlib.suppress(
                    KeyError, ValueError, ZeroDivisionError, IndexError, OverflowError
                ):
                    scaling = session.active_scaling(self._table_id)
                    dy = self._edit_start_y - float(pt.y())
                    delta = (dy / 12.0) * scaling.fine_step()
                    self._edit_last_delta = delta
                    updates = {
                        cell: base_val + delta
                        for cell, base_val in self._edit_start_vals.items()
                        if math.isfinite(base_val + delta)
                    }
                    if updates and session.write_table_cells(
                        self._table_id,
                        updates,
                        label="3D surface drag",
                    ):
                        self.edited.emit()
                self.update()
            event.accept()
            return
        if self._drag_last is not None:
            pt_i = pt.toPoint()
            dx = pt_i.x() - self._drag_last.x()
            dy = pt_i.y() - self._drag_last.y()
            self._yaw += dx * 0.012
            self._pitch = max(0.15, min(1.35, self._pitch + dy * 0.01))
            self._drag_last = pt_i
            self.update()
            event.accept()

    def mouseReleaseEvent(self, event: QMouseEvent) -> None:
        self._drag_last = None
        self._box_start = None
        self._box_cur = None
        self._edit_node = None
        self._edit_start_vals.clear()
        self._sync_cursor(event.modifiers())
        self.update()
        super().mouseReleaseEvent(event)

    def leaveEvent(self, event: QEvent) -> None:
        if self._hover_node is not None:
            self._hover_node = None
            self.update()
        super().leaveEvent(event)
