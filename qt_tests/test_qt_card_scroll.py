"""Offscreen PySide6 tests for nested card wheel scroll handoff and momentum suppression."""

from __future__ import annotations

import itertools
import unittest
from typing import TYPE_CHECKING

import shiboken6
from PySide6.QtCore import QEvent, QPoint, QPointF, Qt
from PySide6.QtGui import QWheelEvent
from PySide6.QtWidgets import (
    QApplication,
    QListWidget,
    QScrollArea,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from nulz.extensions import default_widget_registry
from nulz.qt_ui.card_base import WidgetCardBase
from nulz.qt_ui.grid import GRID_MIN_COLS, WidgetFactoryRegistry, WorkspaceArea
from nulz.qt_ui.theme import ensure_fusion_style
from nulz.qt_ui.widgets import register_telemetry_widgets
from nulz.qt_ui.widgets.channel_table import ChannelTableWidgetCard
from nulz.qt_ui.widgets.note import NoteWidgetCard
from nulz.workspace import TabSpec, WidgetSpec, Workspace
from qt_tests._qt_workbench_helpers import ensure_qt_app

if TYPE_CHECKING:
    from collections.abc import Callable


def _dispatch_wheel(
    root: QWidget,
    target: QWidget,
    *,
    angle_delta: tuple[int, int] = (0, 0),
    pixel_delta: tuple[int, int] = (0, 0),
    phase: Qt.ScrollPhase = Qt.ScrollPhase.NoScrollPhase,
    local_pos: QPoint | None = None,
    inverted: bool = False,
) -> bool:
    """Propagate a wheel event from ``target`` up to ``root`` matching Qt's wheel delivery loop."""
    pos = local_pos if local_pos is not None else target.rect().center()
    global_pos = target.mapToGlobal(pos)
    cursor: QWidget | None = target
    while cursor is not None:
        rel = cursor.mapFromGlobal(global_pos)
        ev = QWheelEvent(
            QPointF(rel),
            QPointF(global_pos),
            QPoint(*pixel_delta),
            QPoint(*angle_delta),
            Qt.MouseButton.NoButton,
            Qt.KeyboardModifier.NoModifier,
            phase,
            inverted,
        )
        handled = QApplication.sendEvent(cursor, ev)
        if handled and ev.isAccepted():
            return True
        if cursor is root:
            break
        cursor = cursor.parentWidget()
    return False


def _hit_test_deepest_child(root: QWidget, pos_in_root: QPoint) -> QWidget:
    """Return the deepest visible descendant of ``root`` at ``pos_in_root``."""
    cur = root
    pos = pos_in_root
    while True:
        child = cur.childAt(pos)
        if child is None or child is cur:
            return cur
        pos = child.mapFrom(cur, pos)
        cur = child


def _dispatch_wheel_at_viewport_pos(
    area: WorkspaceArea,
    viewport_pos: QPoint,
    *,
    angle_delta: tuple[int, int] = (0, 0),
    pixel_delta: tuple[int, int] = (0, 0),
    phase: Qt.ScrollPhase = Qt.ScrollPhase.NoScrollPhase,
    inverted: bool = False,
) -> QWidget:
    """Hit-test the deepest widget at fixed ``viewport_pos`` and dispatch a wheel event."""
    vp = area.scroll.viewport()
    target = _hit_test_deepest_child(vp, viewport_pos)
    local_pos = target.mapFrom(vp, viewport_pos)
    _dispatch_wheel(
        area,
        target,
        angle_delta=angle_delta,
        pixel_delta=pixel_delta,
        phase=phase,
        local_pos=local_pos,
        inverted=inverted,
    )
    return target


class _ScrollAreaCard(WidgetCardBase):
    """Test card embedding a QScrollArea with configurable inner content dimensions."""

    def __init__(
        self,
        spec: WidgetSpec,
        parent: QWidget | None = None,
        *,
        inner_size: tuple[int, int] = (200, 900),
    ) -> None:
        super().__init__(spec, parent)
        lay = QVBoxLayout(self.body)
        lay.setContentsMargins(0, 0, 0, 0)
        self.scroll_area = QScrollArea(self.body)
        self.content = QWidget(self.scroll_area)
        self.content.setFixedSize(*inner_size)
        self.scroll_area.setWidget(self.content)
        lay.addWidget(self.scroll_area)


class _ListCard(WidgetCardBase):
    """Test card embedding a scrollable QListWidget."""

    def __init__(self, spec: WidgetSpec, parent: QWidget | None = None) -> None:
        super().__init__(spec, parent)
        lay = QVBoxLayout(self.body)
        lay.setContentsMargins(0, 0, 0, 0)
        self.list_widget = QListWidget(self.body)
        for idx in range(45):
            self.list_widget.addItem(f"Row {idx:02d}")
        lay.addWidget(self.list_widget)


class _NestedScrollCard(WidgetCardBase):
    """Test card embedding an inner QScrollArea inside an outer QScrollArea."""

    def __init__(self, spec: WidgetSpec, parent: QWidget | None = None) -> None:
        super().__init__(spec, parent)
        lay = QVBoxLayout(self.body)
        lay.setContentsMargins(0, 0, 0, 0)
        self.outer_scroll = QScrollArea(self.body)
        host = QWidget(self.outer_scroll)
        host.setFixedSize(260, 720)
        host_lay = QVBoxLayout(host)
        host_lay.setContentsMargins(4, 4, 4, 4)
        self.inner_scroll = QScrollArea(host)
        self.inner_scroll.setFixedSize(220, 150)
        inner_content = QWidget(self.inner_scroll)
        inner_content.setFixedSize(180, 500)
        self.inner_scroll.setWidget(inner_content)
        host_lay.addWidget(self.inner_scroll)
        host_lay.addStretch(1)
        self.outer_scroll.setWidget(host)
        lay.addWidget(self.outer_scroll)


def _populate_channel_table(card: ChannelTableWidgetCard, rows: int = 35) -> None:
    tbl = card.table
    tbl.setRowCount(rows)
    for row in range(rows):
        tbl.setItem(row, 0, QTableWidgetItem(f"Signal {row}"))
        tbl.setItem(row, 1, QTableWidgetItem(f"{row:.1f}"))
        tbl.setItem(row, 2, QTableWidgetItem("rpm"))


def _build_workspace_with_card(
    factory: Callable[[WidgetSpec, QWidget | None], WidgetCardBase],
    *,
    widget_type: str = "test_scroll",
    wide_workspace: bool = False,
    options: dict[str, object] | None = None,
) -> tuple[WorkspaceArea, WidgetCardBase]:
    reg = register_telemetry_widgets(WidgetFactoryRegistry(default_widget_registry()))
    if not reg.has(widget_type):
        reg.register(widget_type, factory)
    area = WorkspaceArea(reg)
    widgets: list[WidgetSpec] = [
        WidgetSpec(
            id="w-top",
            type="instrument",
            title="TOP",
            ids=("engine_rpm",),
            x=0,
            y=0,
            w=14,
            h=6,
        ),
        WidgetSpec(
            id="w-card",
            type=widget_type,
            title="Scrollable Card",
            ids=("engine_rpm",),
            x=0,
            y=6,
            w=16,
            h=10,
            options=dict(options or {}),
        ),
        WidgetSpec(
            id="w-bottom",
            type="instrument",
            title="BOTTOM",
            ids=("coolant_temp_c",),
            x=0,
            y=34,
            w=14,
            h=8,
        ),
    ]
    if wide_workspace:
        widgets.append(
            WidgetSpec(
                id="w-far-right",
                type="instrument",
                title="RIGHT",
                ids=("engine_rpm",),
                x=GRID_MIN_COLS + 8,
                y=6,
                w=10,
                h=8,
            )
        )
    tab = TabSpec(id="tab-scroll", name="Scroll", widgets=tuple(widgets))
    ws = Workspace(version=1, tabs=(tab,), active_tab_id=tab.id)
    area.resize(780, 440)
    area.sync_workspace(ws)
    area.show()
    card = area.canvas.card("w-card")
    assert card is not None
    return area, card


class QtNestedCardScrollHandoffTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.app = ensure_qt_app()
        ensure_fusion_style()

    def _pump(self, rounds: int = 4) -> None:
        for _ in range(rounds):
            self.app.processEvents()

    def _teardown_area(self, area: WorkspaceArea) -> None:
        area.close()
        area.deleteLater()
        self._pump()

    def test_mouse_wheel_captures_inner_travel_and_hands_off_at_vertical_boundaries(self) -> None:
        area, card = _build_workspace_with_card(
            lambda spec, parent: _ScrollAreaCard(spec, parent, inner_size=(200, 900))
        )
        self._pump()
        try:
            assert isinstance(card, _ScrollAreaCard)
            inner_v = card.scroll_area.verticalScrollBar()
            outer_v = area.scroll.verticalScrollBar()
            self.assertGreater(inner_v.maximum(), 100)
            self.assertGreater(outer_v.maximum(), 100)

            # Mid-scroll stays captured inside the card; parent workspace does not move.
            inner_v.setValue(inner_v.maximum() // 2)
            outer_v.setValue(60)
            mid_before = inner_v.value()
            _dispatch_wheel(area, card.scroll_area.viewport(), angle_delta=(0, -120))
            self.assertGreater(inner_v.value(), mid_before)
            self.assertEqual(outer_v.value(), 60)

            # Direct card.wheelEvent while inner still has travel stays captured.
            direct_ev = QWheelEvent(
                QPointF(card.body.geometry().center()),
                QPointF(card.mapToGlobal(card.body.geometry().center())),
                QPoint(0, 0),
                QPoint(0, -120),
                Qt.MouseButton.NoButton,
                Qt.KeyboardModifier.NoModifier,
                Qt.ScrollPhase.NoScrollPhase,
                False,
            )
            direct_ev.ignore()
            card.wheelEvent(direct_ev)
            self.assertTrue(direct_ev.isAccepted())

            # Fresh mouse wheel at bottom boundary cleanly scrolls parent workspace down.
            inner_v.setValue(inner_v.maximum())
            outer_v.setValue(60)
            _dispatch_wheel(area, card.scroll_area.viewport(), angle_delta=(0, -120))
            self.assertEqual(inner_v.value(), inner_v.maximum())
            self.assertGreater(outer_v.value(), 60)

            # Fresh mouse wheel at top boundary cleanly scrolls parent workspace up.
            inner_v.setValue(inner_v.minimum())
            outer_v.setValue(120)
            _dispatch_wheel(area, card.scroll_area.viewport(), angle_delta=(0, 120))
            self.assertEqual(inner_v.value(), inner_v.minimum())
            self.assertLess(outer_v.value(), 120)
        finally:
            self._teardown_area(area)

    def test_momentum_tail_hitting_boundary_is_suppressed_then_fresh_gesture_hands_off(
        self,
    ) -> None:
        area, card = _build_workspace_with_card(
            lambda spec, parent: _ScrollAreaCard(spec, parent, inner_size=(200, 900))
        )
        self._pump()
        try:
            assert isinstance(card, _ScrollAreaCard)
            inner_v = card.scroll_area.verticalScrollBar()
            outer_v = area.scroll.verticalScrollBar()
            vp = card.scroll_area.viewport()

            # 1) Standalone ScrollMomentum at bottom boundary must not fling parent workspace.
            inner_v.setValue(inner_v.maximum())
            outer_v.setValue(80)
            _dispatch_wheel(
                area,
                vp,
                pixel_delta=(0, -24),
                angle_delta=(0, -24),
                phase=Qt.ScrollPhase.ScrollMomentum,
            )
            self.assertEqual(outer_v.value(), 80)

            # 2) Real trackpad gesture: zero-delta ScrollBegin -> inner scrolls to bottom ->
            # trailing ScrollUpdate and ScrollMomentum must be swallowed.
            inner_v.setValue(inner_v.maximum() - 10)
            outer_v.setValue(80)
            _dispatch_wheel(area, vp, phase=Qt.ScrollPhase.ScrollBegin)
            _dispatch_wheel(
                area,
                vp,
                pixel_delta=(0, -40),
                angle_delta=(0, -40),
                phase=Qt.ScrollPhase.ScrollUpdate,
            )
            self.assertEqual(inner_v.value(), inner_v.maximum())
            self.assertEqual(outer_v.value(), 80)

            for phase in (
                Qt.ScrollPhase.ScrollUpdate,
                Qt.ScrollPhase.ScrollMomentum,
                Qt.ScrollPhase.ScrollMomentum,
            ):
                _dispatch_wheel(
                    area,
                    vp,
                    pixel_delta=(0, -30),
                    angle_delta=(0, -30),
                    phase=phase,
                )
                self.assertEqual(outer_v.value(), 80)
            _dispatch_wheel(area, vp, phase=Qt.ScrollPhase.ScrollEnd)

            # 3) New trackpad gesture starting ALREADY at bottom (macOS Cocoa zero-delta
            # ScrollBegin -> ScrollUpdate -> ScrollMomentum) smoothly scrolls parent workspace.
            _dispatch_wheel(area, vp, phase=Qt.ScrollPhase.ScrollBegin)
            self.assertEqual(outer_v.value(), 80)
            _dispatch_wheel(
                area,
                vp,
                pixel_delta=(0, -24),
                angle_delta=(0, -24),
                phase=Qt.ScrollPhase.ScrollUpdate,
            )
            after_update = outer_v.value()
            self.assertGreater(after_update, 80)
            _dispatch_wheel(
                area,
                vp,
                pixel_delta=(0, -20),
                angle_delta=(0, -20),
                phase=Qt.ScrollPhase.ScrollMomentum,
            )
            self.assertGreater(outer_v.value(), after_update)
            _dispatch_wheel(area, vp, phase=Qt.ScrollPhase.ScrollEnd)

            # 4) New trackpad gesture starting at top with non-zero ScrollBegin hands off.
            inner_v.setValue(inner_v.minimum())
            outer_v.setValue(120)
            _dispatch_wheel(
                area,
                vp,
                pixel_delta=(0, 24),
                angle_delta=(0, 24),
                phase=Qt.ScrollPhase.ScrollBegin,
            )
            after_begin = outer_v.value()
            self.assertLess(after_begin, 120)
            _dispatch_wheel(
                area,
                vp,
                pixel_delta=(0, 24),
                angle_delta=(0, 24),
                phase=Qt.ScrollPhase.ScrollUpdate,
            )
            self.assertLess(outer_v.value(), after_begin)
            _dispatch_wheel(area, vp, phase=Qt.ScrollPhase.ScrollEnd)
        finally:
            self._teardown_area(area)

    def test_scroll_update_without_scroll_begin_hands_off_at_boundary_and_captures_after_inner(
        self,
    ) -> None:
        area, card = _build_workspace_with_card(
            lambda spec, parent: _ScrollAreaCard(spec, parent, inner_size=(200, 900))
        )
        self._pump()
        try:
            assert isinstance(card, _ScrollAreaCard)
            inner_v = card.scroll_area.verticalScrollBar()
            outer_v = area.scroll.verticalScrollBar()
            vp = card.scroll_area.viewport()

            # Fresh ScrollUpdate-only sequence (no ScrollBegin) at bottom boundary scrolls parent.
            inner_v.setValue(inner_v.maximum())
            outer_v.setValue(40)
            positions = [outer_v.value()]
            for _ in range(4):
                _dispatch_wheel(
                    area,
                    vp,
                    pixel_delta=(0, -30),
                    angle_delta=(0, -30),
                    phase=Qt.ScrollPhase.ScrollUpdate,
                )
                positions.append(outer_v.value())
            self.assertTrue(
                all(b > a for a, b in itertools.pairwise(positions)),
                f"expected strictly increasing workspace scroll without ScrollBegin: {positions}",
            )
            _dispatch_wheel(area, vp, phase=Qt.ScrollPhase.ScrollEnd)

            # ScrollUpdate-only sequence starting with inner travel must still suppress boundary
            # overshoot and momentum once the inner scroller hits bottom.
            inner_v.setValue(inner_v.maximum() - 8)
            outer_v.setValue(40)
            _dispatch_wheel(
                area,
                vp,
                pixel_delta=(0, -30),
                angle_delta=(0, -30),
                phase=Qt.ScrollPhase.ScrollUpdate,
            )
            self.assertEqual(inner_v.value(), inner_v.maximum())
            self.assertEqual(outer_v.value(), 40)
            for phase in (Qt.ScrollPhase.ScrollUpdate, Qt.ScrollPhase.ScrollMomentum):
                _dispatch_wheel(
                    area,
                    vp,
                    pixel_delta=(0, -30),
                    angle_delta=(0, -30),
                    phase=phase,
                )
                self.assertEqual(outer_v.value(), 40)
            _dispatch_wheel(area, vp, phase=Qt.ScrollPhase.ScrollEnd)
        finally:
            self._teardown_area(area)

    def test_hit_test_workspace_scroll_never_stalls_across_cards_headers_and_nested_areas(
        self,
    ) -> None:
        reg = register_telemetry_widgets(WidgetFactoryRegistry(default_widget_registry()))
        reg.register(
            "test_scroll_sa",
            lambda spec, parent: _ScrollAreaCard(spec, parent, inner_size=(200, 900)),
        )
        reg.register("test_nested", _NestedScrollCard)
        area = WorkspaceArea(reg)
        widgets = (
            WidgetSpec(
                id="w-tbl",
                type="table",
                title="Channel Table",
                ids=("engine_rpm",),
                x=0,
                y=0,
                w=16,
                h=10,
            ),
            WidgetSpec(
                id="w-c1",
                type="test_scroll_sa",
                title="Card One",
                ids=(),
                x=0,
                y=10,
                w=16,
                h=10,
            ),
            WidgetSpec(
                id="w-c2",
                type="test_scroll_sa",
                title="Card Two",
                ids=(),
                x=0,
                y=20,
                w=16,
                h=10,
            ),
            WidgetSpec(
                id="w-nested",
                type="test_nested",
                title="Nested",
                ids=(),
                x=16,
                y=0,
                w=12,
                h=14,
            ),
            WidgetSpec(
                id="w-tail",
                type="instrument",
                title="Tail",
                ids=("coolant_temp_c",),
                x=0,
                y=40,
                w=16,
                h=8,
            ),
        )
        tab = TabSpec(id="tab-hit", name="HitTest", widgets=widgets)
        area.resize(860, 420)
        area.sync_workspace(Workspace(version=1, tabs=(tab,), active_tab_id=tab.id))
        area.show()
        self._pump()
        try:
            tbl_card = area.canvas.card("w-tbl")
            c1 = area.canvas.card("w-c1")
            c2 = area.canvas.card("w-c2")
            nested = area.canvas.card("w-nested")
            assert isinstance(tbl_card, ChannelTableWidgetCard)
            assert isinstance(c1, _ScrollAreaCard)
            assert isinstance(c2, _ScrollAreaCard)
            assert isinstance(nested, _NestedScrollCard)
            _populate_channel_table(tbl_card, rows=35)
            self._pump()

            outer_v = area.scroll.verticalScrollBar()
            vp = area.scroll.viewport()

            # 1) Scrolling UP in workspace as ChannelTableWidgetCard (at v=0) slides under cursor.
            tbl_card.table.verticalScrollBar().setValue(0)
            c1.scroll_area.verticalScrollBar().setValue(0)
            outer_v.setValue(180)
            fixed_pt = QPoint(120, 120)
            _dispatch_wheel_at_viewport_pos(area, fixed_pt, phase=Qt.ScrollPhase.ScrollBegin)
            saw_table = False
            up_vals = [outer_v.value()]
            for step in range(10):
                phase = Qt.ScrollPhase.ScrollUpdate if step < 7 else Qt.ScrollPhase.ScrollMomentum
                target = _dispatch_wheel_at_viewport_pos(
                    area,
                    fixed_pt,
                    pixel_delta=(0, 30),
                    angle_delta=(0, 30),
                    phase=phase,
                )
                if target is tbl_card.table.viewport() or tbl_card.table.isAncestorOf(target):
                    saw_table = True
                up_vals.append(outer_v.value())
            _dispatch_wheel_at_viewport_pos(area, fixed_pt, phase=Qt.ScrollPhase.ScrollEnd)
            self.assertTrue(saw_table, "expected ChannelTableWidgetCard to slide under cursor")
            self.assertTrue(
                all(b < a for a, b in itertools.pairwise(up_vals)),
                f"upward workspace scroll stalled over ChannelTableWidgetCard(v=0): {up_vals}",
            )

            # 2) Scrolling DOWN from c1 (at bottom) as c2 (at bottom) slides under cursor.
            c1.scroll_area.verticalScrollBar().setValue(
                c1.scroll_area.verticalScrollBar().maximum()
            )
            c2.scroll_area.verticalScrollBar().setValue(
                c2.scroll_area.verticalScrollBar().maximum()
            )
            outer_v.setValue(120)
            c1_center = vp.mapFromGlobal(c1.mapToGlobal(c1.body.geometry().center()))
            _dispatch_wheel_at_viewport_pos(area, c1_center, phase=Qt.ScrollPhase.ScrollBegin)
            saw_c1 = False
            saw_c2 = False
            down_vals = [outer_v.value()]
            for step in range(16):
                phase = Qt.ScrollPhase.ScrollUpdate if step < 12 else Qt.ScrollPhase.ScrollMomentum
                target = _dispatch_wheel_at_viewport_pos(
                    area,
                    c1_center,
                    pixel_delta=(0, -30),
                    angle_delta=(0, -30),
                    phase=phase,
                )
                if c1.isAncestorOf(target):
                    saw_c1 = True
                if c2.isAncestorOf(target):
                    saw_c2 = True
                down_vals.append(outer_v.value())
            _dispatch_wheel_at_viewport_pos(area, c1_center, phase=Qt.ScrollPhase.ScrollEnd)
            self.assertTrue(saw_c1 and saw_c2, "expected cursor to cross from c1 into c2")
            self.assertTrue(
                all(b > a for a, b in itertools.pairwise(down_vals)),
                f"downward workspace scroll stalled crossing c1 -> c2: {down_vals}",
            )

            # 3) Scrolling DOWN from card header as card body (at bottom) slides under cursor.
            outer_v.setValue(120)
            hdr_pt = vp.mapFromGlobal(c1.mapToGlobal(c1._header.geometry().center()))
            _dispatch_wheel_at_viewport_pos(area, hdr_pt, phase=Qt.ScrollPhase.ScrollBegin)
            saw_header = False
            saw_body = False
            hdr_vals = [outer_v.value()]
            for _ in range(6):
                target = _dispatch_wheel_at_viewport_pos(
                    area,
                    hdr_pt,
                    pixel_delta=(0, -30),
                    angle_delta=(0, -30),
                    phase=Qt.ScrollPhase.ScrollUpdate,
                )
                if target is c1._header or c1._header.isAncestorOf(target):
                    saw_header = True
                if target is c1.body or c1.body.isAncestorOf(target):
                    saw_body = True
                hdr_vals.append(outer_v.value())
            _dispatch_wheel_at_viewport_pos(area, hdr_pt, phase=Qt.ScrollPhase.ScrollEnd)
            self.assertTrue(saw_header and saw_body, "expected scroll to cross header -> body")
            self.assertTrue(
                all(b > a for a, b in itertools.pairwise(hdr_vals)),
                f"workspace scroll stalled crossing header -> body: {hdr_vals}",
            )

            # 4) Cursor shifting inner -> outer inside _NestedScrollCard preserves active handoff.
            nested.inner_scroll.verticalScrollBar().setValue(0)
            nested.outer_scroll.verticalScrollBar().setValue(0)
            outer_v.setValue(100)
            inner_pt = vp.mapFromGlobal(
                nested.inner_scroll.viewport().mapToGlobal(
                    nested.inner_scroll.viewport().rect().center()
                )
            )
            outer_only_pt = vp.mapFromGlobal(
                nested.outer_scroll.viewport().mapToGlobal(
                    QPoint(
                        nested.outer_scroll.viewport().width() - 12,
                        nested.outer_scroll.viewport().height() - 12,
                    )
                )
            )
            _dispatch_wheel_at_viewport_pos(
                area,
                inner_pt,
                pixel_delta=(0, 30),
                angle_delta=(0, 30),
                phase=Qt.ScrollPhase.ScrollBegin,
            )
            after_inner = outer_v.value()
            self.assertLess(after_inner, 100)
            _dispatch_wheel_at_viewport_pos(
                area,
                outer_only_pt,
                pixel_delta=(0, 30),
                angle_delta=(0, 30),
                phase=Qt.ScrollPhase.ScrollUpdate,
            )
            after_outer = outer_v.value()
            self.assertLess(after_outer, after_inner)
            _dispatch_wheel_at_viewport_pos(
                area,
                outer_only_pt,
                pixel_delta=(0, 24),
                angle_delta=(0, 24),
                phase=Qt.ScrollPhase.ScrollMomentum,
            )
            self.assertLess(outer_v.value(), after_outer)
            _dispatch_wheel_at_viewport_pos(area, outer_only_pt, phase=Qt.ScrollPhase.ScrollEnd)
        finally:
            self._teardown_area(area)

    def test_scroll_per_item_fractional_delta_and_programmatic_updates_are_handled_accurately(
        self,
    ) -> None:
        # 1) QTableWidget (ScrollPerItem): tiny UP pixelDelta=(0, 2) at v=max is accepted by Qt
        # without changing scrollbar value -> must mark inner ownership and block trailing DOWN.
        area_tbl, tbl_card = _build_workspace_with_card(ChannelTableWidgetCard, widget_type="table")
        self._pump()
        try:
            assert isinstance(tbl_card, ChannelTableWidgetCard)
            _populate_channel_table(tbl_card, rows=35)
            self._pump()
            vbar = tbl_card.table.verticalScrollBar()
            outer_v = area_tbl.scroll.verticalScrollBar()
            vp = tbl_card.table.viewport()
            vbar.setValue(vbar.maximum())
            outer_v.setValue(80)

            _dispatch_wheel(area_tbl, vp, phase=Qt.ScrollPhase.ScrollBegin)
            _dispatch_wheel(
                area_tbl,
                vp,
                pixel_delta=(0, 2),
                angle_delta=(0, 2),
                phase=Qt.ScrollPhase.ScrollUpdate,
            )
            self.assertEqual(vbar.value(), vbar.maximum())
            _dispatch_wheel(
                area_tbl,
                vp,
                pixel_delta=(0, -24),
                angle_delta=(0, -24),
                phase=Qt.ScrollPhase.ScrollUpdate,
            )
            self.assertEqual(outer_v.value(), 80)
            _dispatch_wheel(
                area_tbl,
                vp,
                pixel_delta=(0, -24),
                angle_delta=(0, -24),
                phase=Qt.ScrollPhase.ScrollMomentum,
            )
            self.assertEqual(outer_v.value(), 80)
            _dispatch_wheel(area_tbl, vp, phase=Qt.ScrollPhase.ScrollEnd)

            # 2) Programmatic setRowCount() during active handoff must NOT freeze workspace scroll.
            vbar.setValue(vbar.maximum())
            outer_v.setValue(80)
            _dispatch_wheel(area_tbl, vp, phase=Qt.ScrollPhase.ScrollBegin)
            _dispatch_wheel(
                area_tbl,
                vp,
                pixel_delta=(0, -24),
                angle_delta=(0, -24),
                phase=Qt.ScrollPhase.ScrollUpdate,
            )
            after_first = outer_v.value()
            self.assertGreater(after_first, 80)
            tbl_card.table.setRowCount(34)
            self._pump()
            vbar.setValue(vbar.maximum())
            _dispatch_wheel(
                area_tbl,
                vp,
                pixel_delta=(0, -24),
                angle_delta=(0, -24),
                phase=Qt.ScrollPhase.ScrollUpdate,
            )
            self.assertGreater(outer_v.value(), after_first)
            _dispatch_wheel(area_tbl, vp, phase=Qt.ScrollPhase.ScrollEnd)
        finally:
            self._teardown_area(area_tbl)

        # 3) Orthogonal scrollbar change during active vertical handoff must NOT freeze handoff.
        area_2d, card_2d = _build_workspace_with_card(
            lambda spec, parent: _ScrollAreaCard(spec, parent, inner_size=(900, 900)),
            widget_type="test_2d_ortho",
        )
        self._pump()
        try:
            assert isinstance(card_2d, _ScrollAreaCard)
            iv = card_2d.scroll_area.verticalScrollBar()
            ih = card_2d.scroll_area.horizontalScrollBar()
            ov = area_2d.scroll.verticalScrollBar()
            vp = card_2d.scroll_area.viewport()
            iv.setValue(iv.maximum())
            ov.setValue(60)
            _dispatch_wheel(
                area_2d,
                vp,
                pixel_delta=(0, -24),
                angle_delta=(0, -24),
                phase=Qt.ScrollPhase.ScrollBegin,
            )
            after_begin = ov.value()
            self.assertGreater(after_begin, 60)
            ih.setValue(20)
            _dispatch_wheel(
                area_2d,
                vp,
                pixel_delta=(0, -24),
                angle_delta=(0, -24),
                phase=Qt.ScrollPhase.ScrollUpdate,
            )
            self.assertGreater(ov.value(), after_begin)
            _dispatch_wheel(area_2d, vp, phase=Qt.ScrollPhase.ScrollEnd)
        finally:
            self._teardown_area(area_2d)

        # 4) NoteWidgetCard._render_preview() (setHtml + vbar.setValue) during active handoff.
        long_md = "\n\n".join(
            f"Paragraph {idx}: calibration notes for boost and ignition." for idx in range(30)
        )
        area_note, note_card = _build_workspace_with_card(
            NoteWidgetCard, widget_type="note", options={"markdown": long_md}
        )
        self._pump()
        try:
            assert isinstance(note_card, NoteWidgetCard)
            nv = note_card.viewer.verticalScrollBar()
            ov = area_note.scroll.verticalScrollBar()
            vp = note_card.viewer.viewport()
            nv.setValue(nv.maximum())
            ov.setValue(40)
            _dispatch_wheel(
                area_note,
                vp,
                pixel_delta=(0, -24),
                angle_delta=(0, -24),
                phase=Qt.ScrollPhase.ScrollBegin,
            )
            after_begin = ov.value()
            self.assertGreater(after_begin, 40)
            note_card._render_preview(force=True)
            nv.setValue(nv.maximum())
            _dispatch_wheel(
                area_note,
                vp,
                pixel_delta=(0, -24),
                angle_delta=(0, -24),
                phase=Qt.ScrollPhase.ScrollUpdate,
            )
            self.assertGreater(ov.value(), after_begin)
            _dispatch_wheel(area_note, vp, phase=Qt.ScrollPhase.ScrollEnd)
        finally:
            self._teardown_area(area_note)

    def test_bounce_back_to_initial_boundary_in_same_gesture_still_suppresses_momentum(
        self,
    ) -> None:
        area, card = _build_workspace_with_card(
            lambda spec, parent: _ScrollAreaCard(spec, parent, inner_size=(200, 900))
        )
        self._pump()
        try:
            assert isinstance(card, _ScrollAreaCard)
            inner_v = card.scroll_area.verticalScrollBar()
            outer_v = area.scroll.verticalScrollBar()
            vp = card.scroll_area.viewport()

            inner_v.setValue(0)
            outer_v.setValue(100)
            _dispatch_wheel(area, vp, phase=Qt.ScrollPhase.ScrollBegin)
            _dispatch_wheel(
                area,
                vp,
                pixel_delta=(0, -40),
                angle_delta=(0, -40),
                phase=Qt.ScrollPhase.ScrollUpdate,
            )
            self.assertGreater(inner_v.value(), 0)
            _dispatch_wheel(
                area,
                vp,
                pixel_delta=(0, 80),
                angle_delta=(0, 80),
                phase=Qt.ScrollPhase.ScrollUpdate,
            )
            self.assertEqual(inner_v.value(), 0)
            self.assertEqual(outer_v.value(), 100)

            _dispatch_wheel(
                area,
                vp,
                pixel_delta=(0, 30),
                angle_delta=(0, 30),
                phase=Qt.ScrollPhase.ScrollUpdate,
            )
            _dispatch_wheel(
                area,
                vp,
                pixel_delta=(0, 30),
                angle_delta=(0, 30),
                phase=Qt.ScrollPhase.ScrollMomentum,
            )
            self.assertEqual(outer_v.value(), 100)
            _dispatch_wheel(area, vp, phase=Qt.ScrollPhase.ScrollEnd)
        finally:
            self._teardown_area(area)

    def test_reversing_direction_mid_handoff_and_orthogonal_jitter_during_inner_capture(
        self,
    ) -> None:
        area, card = _build_workspace_with_card(
            lambda spec, parent: _ScrollAreaCard(spec, parent, inner_size=(200, 900))
        )
        self._pump()
        try:
            assert isinstance(card, _ScrollAreaCard)
            inner_v = card.scroll_area.verticalScrollBar()
            outer_v = area.scroll.verticalScrollBar()
            vp = card.scroll_area.viewport()

            inner_v.setValue(inner_v.maximum())
            outer_v.setValue(60)
            _dispatch_wheel(
                area,
                vp,
                pixel_delta=(0, -24),
                angle_delta=(0, -24),
                phase=Qt.ScrollPhase.ScrollBegin,
            )
            self.assertGreater(outer_v.value(), 60)

            # Reverse UP into inner content, then back DOWN to bottom.
            _dispatch_wheel(
                area,
                vp,
                pixel_delta=(0, 30),
                angle_delta=(0, 30),
                phase=Qt.ScrollPhase.ScrollUpdate,
            )
            self.assertLess(inner_v.value(), inner_v.maximum())
            _dispatch_wheel(
                area,
                vp,
                pixel_delta=(0, -60),
                angle_delta=(0, -60),
                phase=Qt.ScrollPhase.ScrollUpdate,
            )
            self.assertEqual(inner_v.value(), inner_v.maximum())

            # Small horizontal jitter frame on a vertical-only card must not switch owner away
            # from "inner" and leak subsequent vertical momentum to the parent workspace.
            outer_before = outer_v.value()
            _dispatch_wheel(
                area,
                vp,
                pixel_delta=(-3, -1),
                angle_delta=(-3, -1),
                phase=Qt.ScrollPhase.ScrollMomentum,
            )
            _dispatch_wheel(
                area,
                vp,
                pixel_delta=(0, -30),
                angle_delta=(0, -30),
                phase=Qt.ScrollPhase.ScrollMomentum,
            )
            self.assertEqual(outer_v.value(), outer_before)
            _dispatch_wheel(area, vp, phase=Qt.ScrollPhase.ScrollEnd)
        finally:
            self._teardown_area(area)

    def test_horizontal_boundaries_diagonal_jitter_and_orthogonal_axis_passthrough(self) -> None:
        area, card = _build_workspace_with_card(
            lambda spec, parent: _ScrollAreaCard(spec, parent, inner_size=(900, 900)),
            widget_type="test_scroll_2d",
            wide_workspace=True,
        )
        self._pump()
        try:
            assert isinstance(card, _ScrollAreaCard)
            inner_v = card.scroll_area.verticalScrollBar()
            inner_h = card.scroll_area.horizontalScrollBar()
            outer_v = area.scroll.verticalScrollBar()
            outer_h = area.scroll.horizontalScrollBar()
            vp = card.scroll_area.viewport()
            self.assertGreater(inner_h.maximum(), 100)
            self.assertGreater(outer_h.maximum(), 50)

            inner_h.setValue(inner_h.maximum())
            outer_h.setValue(20)
            _dispatch_wheel(
                area,
                vp,
                pixel_delta=(-24, 0),
                angle_delta=(-24, 0),
                phase=Qt.ScrollPhase.ScrollMomentum,
            )
            self.assertEqual(outer_h.value(), 20)
            _dispatch_wheel(area, vp, angle_delta=(-120, 0))
            self.assertGreater(outer_h.value(), 20)

            inner_h.setValue(inner_h.minimum())
            outer_h.setValue(40)
            _dispatch_wheel(area, vp, angle_delta=(120, 0))
            self.assertLess(outer_h.value(), 40)

            inner_v.setValue(inner_v.maximum())
            inner_h.setValue(inner_h.maximum() // 2)
            outer_v.setValue(60)
            _dispatch_wheel(
                area,
                vp,
                pixel_delta=(3, -30),
                angle_delta=(3, -30),
                phase=Qt.ScrollPhase.ScrollBegin,
            )
            self.assertGreater(outer_v.value(), 60)
            _dispatch_wheel(area, vp, phase=Qt.ScrollPhase.ScrollEnd)
        finally:
            self._teardown_area(area)

        area_h, card_h = _build_workspace_with_card(
            lambda spec, parent: _ScrollAreaCard(spec, parent, inner_size=(900, 40)),
            widget_type="test_scroll_h_only",
        )
        self._pump()
        try:
            assert isinstance(card_h, _ScrollAreaCard)
            self.assertEqual(card_h.scroll_area.verticalScrollBar().maximum(), 0)
            self.assertGreater(card_h.scroll_area.horizontalScrollBar().maximum(), 100)
            outer_v = area_h.scroll.verticalScrollBar()
            outer_v.setValue(60)
            _dispatch_wheel(
                area_h,
                card_h.scroll_area.viewport(),
                pixel_delta=(0, -30),
                angle_delta=(0, -30),
                phase=Qt.ScrollPhase.ScrollMomentum,
            )
            self.assertGreater(outer_v.value(), 60)
        finally:
            self._teardown_area(area_h)

    def test_builtin_table_note_and_list_cards_handoff_cleanly(self) -> None:
        area_tbl, tbl_card = _build_workspace_with_card(ChannelTableWidgetCard, widget_type="table")
        self._pump()
        try:
            assert isinstance(tbl_card, ChannelTableWidgetCard)
            _populate_channel_table(tbl_card, rows=35)
            self._pump()
            vbar = tbl_card.table.verticalScrollBar()
            outer_v = area_tbl.scroll.verticalScrollBar()
            self.assertGreater(vbar.maximum(), 5)

            vbar.setValue(0)
            outer_v.setValue(50)
            _dispatch_wheel(area_tbl, tbl_card.table.viewport(), angle_delta=(0, -120))
            self.assertGreater(vbar.value(), 0)
            self.assertEqual(outer_v.value(), 50)

            vbar.setValue(vbar.maximum())
            _dispatch_wheel(
                area_tbl,
                tbl_card.table.viewport(),
                pixel_delta=(0, -24),
                angle_delta=(0, -24),
                phase=Qt.ScrollPhase.ScrollMomentum,
            )
            self.assertEqual(outer_v.value(), 50)
            _dispatch_wheel(area_tbl, tbl_card.table.viewport(), angle_delta=(0, -120))
            self.assertGreater(outer_v.value(), 50)
        finally:
            self._teardown_area(area_tbl)

        long_md = "\n\n".join(
            f"Paragraph {idx}: calibration notes for boost and ignition." for idx in range(30)
        )
        area_note, note_card = _build_workspace_with_card(
            NoteWidgetCard, widget_type="note", options={"markdown": long_md}
        )
        self._pump()
        try:
            assert isinstance(note_card, NoteWidgetCard)
            outer_v = area_note.scroll.verticalScrollBar()
            viewer_v = note_card.viewer.verticalScrollBar()
            self.assertGreater(viewer_v.maximum(), 20)

            viewer_v.setValue(viewer_v.maximum())
            outer_v.setValue(40)
            _dispatch_wheel(
                area_note,
                note_card.viewer.viewport(),
                pixel_delta=(0, -24),
                angle_delta=(0, -24),
                phase=Qt.ScrollPhase.ScrollMomentum,
            )
            self.assertEqual(outer_v.value(), 40)
            _dispatch_wheel(area_note, note_card.viewer.viewport(), angle_delta=(0, -120))
            self.assertGreater(outer_v.value(), 40)

            note_card.set_edit_mode(True)
            self._pump()
            editor_v = note_card.editor.verticalScrollBar()
            self.assertGreater(editor_v.maximum(), 5)
            editor_v.setValue(editor_v.maximum())
            outer_v.setValue(40)
            _dispatch_wheel(area_note, note_card.editor.viewport(), angle_delta=(0, -120))
            self.assertGreater(outer_v.value(), 40)
        finally:
            self._teardown_area(area_note)

        area_list, list_card = _build_workspace_with_card(_ListCard, widget_type="test_list")
        self._pump()
        try:
            assert isinstance(list_card, _ListCard)
            lbar = list_card.list_widget.verticalScrollBar()
            outer_v = area_list.scroll.verticalScrollBar()
            self.assertGreater(lbar.maximum(), 5)
            lbar.setValue(lbar.maximum())
            outer_v.setValue(40)
            _dispatch_wheel(
                area_list,
                list_card.list_widget.viewport(),
                pixel_delta=(0, -20),
                angle_delta=(0, -20),
                phase=Qt.ScrollPhase.ScrollMomentum,
            )
            self.assertEqual(outer_v.value(), 40)
            _dispatch_wheel(area_list, list_card.list_widget.viewport(), angle_delta=(0, -120))
            self.assertGreater(outer_v.value(), 40)
        finally:
            self._teardown_area(area_list)

    def test_nested_scroll_areas_workspace_reset_and_standalone_fallback(self) -> None:
        area, card = _build_workspace_with_card(_NestedScrollCard, widget_type="test_nested_scroll")
        self._pump()
        try:
            assert isinstance(card, _NestedScrollCard)
            inner_v = card.inner_scroll.verticalScrollBar()
            mid_v = card.outer_scroll.verticalScrollBar()
            outer_v = area.scroll.verticalScrollBar()
            self.assertGreater(inner_v.maximum(), 50)
            self.assertGreater(mid_v.maximum(), 50)

            inner_v.setValue(inner_v.maximum())
            mid_v.setValue(0)
            outer_v.setValue(120)
            inner_vp = card.inner_scroll.viewport()
            _dispatch_wheel(area, inner_vp, angle_delta=(0, -120))
            self.assertGreater(mid_v.value(), 0)
            self.assertEqual(outer_v.value(), 120)

            inner_v.setValue(0)
            mid_v.setValue(0)
            outer_v.setValue(120)
            _dispatch_wheel(area, inner_vp, angle_delta=(0, 120))
            self.assertLess(outer_v.value(), 120)

            # Leaving the enclosing WorkspaceArea resets gesture ownership cleanly.
            _dispatch_wheel(
                area,
                inner_vp,
                pixel_delta=(0, 20),
                angle_delta=(0, 20),
                phase=Qt.ScrollPhase.ScrollBegin,
            )
            QApplication.sendEvent(area, QEvent(QEvent.Type.Leave))
            outer_before = outer_v.value()
            _dispatch_wheel(
                area,
                inner_vp,
                pixel_delta=(0, 20),
                angle_delta=(0, 20),
                phase=Qt.ScrollPhase.ScrollMomentum,
            )
            self.assertEqual(outer_v.value(), outer_before)

            # Deleting a watched inner scroll area mid-gesture must not raise on hide/reset.
            _dispatch_wheel(
                area,
                inner_vp,
                pixel_delta=(0, 20),
                angle_delta=(0, 20),
                phase=Qt.ScrollPhase.ScrollBegin,
            )
            shiboken6.delete(card.inner_scroll)
            area.hide()
            self._pump()
        finally:
            self._teardown_area(area)

        # Standalone WidgetCardBase (without WorkspaceArea) still enforces boundary handoff
        # and momentum suppression via its fallback coordinator, and resets on Leave.
        standalone = _ScrollAreaCard(
            WidgetSpec(id="w-solo", type="test_solo", title="Solo", ids=(), x=0, y=0, w=8, h=8),
            inner_size=(200, 900),
        )
        standalone.resize(260, 180)
        standalone.show()
        self._pump()
        try:
            sv = standalone.scroll_area.verticalScrollBar()
            sv.setValue(sv.maximum())
            vp = standalone.scroll_area.viewport()
            # Fresh ScrollBegin at boundary propagates (returns False when nothing above card).
            self.assertFalse(
                _dispatch_wheel(
                    standalone,
                    vp,
                    pixel_delta=(0, -24),
                    angle_delta=(0, -24),
                    phase=Qt.ScrollPhase.ScrollBegin,
                )
            )
            QApplication.sendEvent(standalone, QEvent(QEvent.Type.Leave))
            # After Leave, standalone fallback resets so ScrollMomentum is swallowed (True).
            self.assertTrue(
                _dispatch_wheel(
                    standalone,
                    vp,
                    pixel_delta=(0, -24),
                    angle_delta=(0, -24),
                    phase=Qt.ScrollPhase.ScrollMomentum,
                )
            )
        finally:
            standalone.close()
            standalone.deleteLater()
            self._pump()


if __name__ == "__main__":
    unittest.main()
