"""Offscreen PySide6 regression tests for incremental WorkspaceTabBar sync and drag-reorder."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from typing import TYPE_CHECKING
from unittest.mock import patch

from PySide6.QtCore import QPoint, Qt
from PySide6.QtGui import QColor
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QToolButton

from nulz.qt_ui.shell import DashboardMainWindow
from nulz.qt_ui.tab_bar import WorkspaceTabBar
from nulz.workspace import TabSpec, WidgetSpec, Workspace
from qt_tests._qt_workbench_helpers import ensure_qt_app, make_plan

if TYPE_CHECKING:
    from PySide6.QtWidgets import QTabBar


def _visible_tab_limit_x(qtabbar: QTabBar) -> int:
    """Return the rightmost x coordinate available to tabs before overflow scroll buttons."""
    scroll_buttons = [
        btn for btn in qtabbar.findChildren(QToolButton) if btn.isVisible() and btn.width() > 0
    ]
    if scroll_buttons:
        return min(btn.geometry().left() for btn in scroll_buttons)
    return qtabbar.width()


def _qtabbar_ids(qtabbar: QTabBar) -> list[str | None]:
    return [qtabbar.tabData(idx) for idx in range(qtabbar.count())]


def _make_overflow_tabs(count: int = 18) -> tuple[TabSpec, ...]:
    return tuple(
        TabSpec(
            id=f"mt-{idx}",
            name=f"Analysis & Tab {idx}",
            widgets=(
                WidgetSpec(
                    id=f"w-{idx}",
                    type="instrument",
                    title=f"RPM {idx}",
                    ids=("engine_rpm",),
                    x=0,
                    y=0,
                    w=10,
                    h=5,
                ),
            ),
        )
        for idx in range(count)
    )


class QtWorkspaceTabBarSyncTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.app = ensure_qt_app()

    def _pump(self, rounds: int = 3) -> None:
        for _ in range(rounds):
            self.app.processEvents()

    def _drag_tab(self, qtabbar: QTabBar, from_index: int, to_index: int, steps: int = 32) -> None:
        start = qtabbar.tabRect(from_index).center()
        end = qtabbar.tabRect(to_index).center()
        QTest.mousePress(qtabbar, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier, start)
        self._pump(2)
        for step in range(1, steps + 1):
            x = round(start.x() + (end.x() - start.x()) * step / steps)
            QTest.mouseMove(qtabbar, QPoint(x, start.y()))
            self._pump(1)
        QTest.mouseRelease(qtabbar, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier, end)
        self._pump(3)

    def _open_window(self, root: Path) -> DashboardMainWindow:
        win = DashboardMainWindow(make_plan(root / "settings.json"))
        win.resize(900, 600)
        win.show()
        self._pump()
        return win

    def test_overflowed_tab_switch_and_widget_commit_preserve_horizontal_scroll(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            win = self._open_window(Path(directory))
            try:
                tabs = _make_overflow_tabs(18)
                win.commit_workspace(
                    Workspace(
                        version=win.workspace.version,
                        tabs=tabs,
                        active_tab_id="mt-0",
                        virtuals=(),
                        colors={},
                        color_mode=win.workspace.color_mode,
                    )
                )
                self._pump()
                qb = win.tab_bar.qtabbar
                limit_x = _visible_tab_limit_x(qb)
                self.assertLess(limit_x, qb.width())

                # Scroll right to mt-11 so a mid-range tab (which fits inside the initial viewport
                # at scroll offset 0) sits near the left edge of the visible strip.
                win.select_tab("mt-11")
                self._pump()
                mid_scroll_x = qb.tabRect(0).x()
                self.assertLess(mid_scroll_x, -200)

                visible_left = [
                    idx
                    for idx in range(qb.count())
                    if qb.tabRect(idx).left() >= 0 and qb.tabRect(idx).right() < limit_x
                ]
                self.assertGreaterEqual(len(visible_left), 3)
                target_idx = visible_left[0]
                target_id = qb.tabData(target_idx)
                assert isinstance(target_id, str)
                target_rect_before = qb.tabRect(target_idx)

                # Clicking an already-visible tab must keep the exact scroll offset (no snap to 0).
                QTest.mouseClick(
                    qb,
                    Qt.MouseButton.LeftButton,
                    Qt.KeyboardModifier.NoModifier,
                    target_rect_before.center(),
                )
                self._pump()
                self.assertEqual(win.workspace.active_tab_id, target_id)
                self.assertEqual(qb.tabRect(0).x(), mid_scroll_x)
                self.assertEqual(qb.tabRect(target_idx), target_rect_before)

                # Scroll to the far right end and verify click, programmatic select_tab,
                # and same-tab widget commits all preserve the horizontal scroll offset.
                win.select_tab("mt-17")
                self._pump()
                far_scroll_x = qb.tabRect(0).x()
                self.assertLess(far_scroll_x, -800)

                r14_before = qb.tabRect(14)
                self.assertGreaterEqual(r14_before.left(), 0)
                self.assertLess(r14_before.right(), limit_x)
                QTest.mouseClick(
                    qb,
                    Qt.MouseButton.LeftButton,
                    Qt.KeyboardModifier.NoModifier,
                    r14_before.center(),
                )
                self._pump()
                self.assertEqual(win.workspace.active_tab_id, "mt-14")
                self.assertEqual(qb.tabRect(0).x(), far_scroll_x)

                win.select_tab("mt-15")
                self._pump()
                self.assertEqual(win.workspace.active_tab_id, "mt-15")
                self.assertEqual(qb.tabRect(0).x(), far_scroll_x)

                # Mutating widgets on the active tab triggers commit_workspace -> set_tabs(),
                # which must not disturb the tab bar scroll position.
                win.add_channel_widget("coolant_temp_c")
                self._pump()
                self.assertEqual(qb.tabRect(0).x(), far_scroll_x)
            finally:
                win.shutdown()
                win.deleteLater()
                self._pump()

    def test_overflowed_tab_delete_preserves_scroll_and_selects_neighbor(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            win = self._open_window(Path(directory))
            try:
                tabs = _make_overflow_tabs(18)
                win.commit_workspace(
                    Workspace(
                        version=win.workspace.version,
                        tabs=tabs,
                        active_tab_id="mt-17",
                        virtuals=(),
                        colors={},
                        color_mode=win.workspace.color_mode,
                    )
                )
                self._pump()
                qb = win.tab_bar.qtabbar
                limit_x = _visible_tab_limit_x(qb)

                win.select_tab("mt-15")
                self._pump()
                self.assertLess(qb.tabRect(0).x(), -800)

                # 1. Deleting an inactive visible tab keeps the active tab visible and scrolled.
                win.delete_tab("mt-14")
                self._pump()
                self.assertEqual(win.workspace.active_tab_id, "mt-15")
                self.assertLess(qb.tabRect(0).x(), -800)
                cur_rect = qb.tabRect(qb.currentIndex())
                self.assertGreaterEqual(cur_rect.left(), 0)
                self.assertLessEqual(cur_rect.right(), limit_x)

                # 2. Deleting the active middle tab activates its right neighbor without
                # snapping back to tab 0.
                win.delete_tab("mt-15")
                self._pump()
                self.assertEqual(win.workspace.active_tab_id, "mt-16")
                self.assertEqual(qb.tabData(qb.currentIndex()), "mt-16")
                self.assertLess(qb.tabRect(0).x(), -800)
                cur_rect = qb.tabRect(qb.currentIndex())
                self.assertGreaterEqual(cur_rect.left(), 0)
                self.assertLessEqual(cur_rect.right(), limit_x)

                # 3. Deleting the last active tab activates its left neighbor and stays scrolled.
                win.select_tab("mt-17")
                self._pump()
                win.delete_tab("mt-17")
                self._pump()
                self.assertEqual(win.workspace.active_tab_id, "mt-16")
                self.assertEqual(qb.tabData(qb.currentIndex()), "mt-16")
                self.assertLess(qb.tabRect(0).x(), -800)
                cur_rect = qb.tabRect(qb.currentIndex())
                self.assertGreaterEqual(cur_rect.left(), 0)
                self.assertLessEqual(cur_rect.right(), limit_x)
            finally:
                win.shutdown()
                win.deleteLater()
                self._pump()

    def test_single_gesture_multi_position_drag_reorder(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            win = self._open_window(Path(directory))
            try:
                tabs = (
                    TabSpec(id="t0", name="Fuel & Spark"),
                    TabSpec(id="t1", name="Boost"),
                    TabSpec(id="t2", name="Knock Audit Overview"),
                    TabSpec(id="t3", name="Idle"),
                    TabSpec(id="t4", name="VVT Timing"),
                    TabSpec(id="t5", name="Logs"),
                )
                win.commit_workspace(
                    Workspace(
                        version=win.workspace.version,
                        tabs=tabs,
                        active_tab_id="t0",
                        virtuals=(),
                        colors={},
                        color_mode=win.workspace.color_mode,
                    )
                )
                self._pump()
                qb = win.tab_bar.qtabbar

                # 1. Drag active tab forward across 4 positions (0 -> 4) in one gesture.
                self._drag_tab(qb, 0, 4)
                expected_fwd = ["t1", "t2", "t3", "t4", "t0", "t5"]
                self.assertEqual([t.id for t in win.workspace.tabs], expected_fwd)
                self.assertEqual(_qtabbar_ids(qb), expected_fwd)
                self.assertEqual(win.workspace.active_tab_id, "t0")
                self.assertEqual(qb.currentIndex(), 4)

                # 2. Drag active tab backward across 3 positions (4 -> 1) in one gesture.
                self._drag_tab(qb, 4, 1)
                expected_back = ["t1", "t0", "t2", "t3", "t4", "t5"]
                self.assertEqual([t.id for t in win.workspace.tabs], expected_back)
                self.assertEqual(_qtabbar_ids(qb), expected_back)
                self.assertEqual(win.workspace.active_tab_id, "t0")
                self.assertEqual(qb.currentIndex(), 1)

                # 3. Drag an INACTIVE tab backward across 4 positions (5 -> 1) in one gesture.
                self._drag_tab(qb, 5, 1)
                expected_inactive = ["t1", "t5", "t0", "t2", "t3", "t4"]
                self.assertEqual([t.id for t in win.workspace.tabs], expected_inactive)
                self.assertEqual(_qtabbar_ids(qb), expected_inactive)
                self.assertEqual(win.workspace.active_tab_id, "t5")
                self.assertEqual(qb.currentIndex(), 1)

                # 4. Multi-position drag inside an overflowed, scrolled tab strip preserves scroll.
                overflow_tabs = _make_overflow_tabs(18)
                win.commit_workspace(
                    Workspace(
                        version=win.workspace.version,
                        tabs=overflow_tabs,
                        active_tab_id="mt-17",
                        virtuals=(),
                        colors={},
                        color_mode=win.workspace.color_mode,
                    )
                )
                self._pump()
                limit_x = _visible_tab_limit_x(qb)
                visible = [
                    idx
                    for idx in range(qb.count())
                    if qb.tabRect(idx).left() >= 0 and qb.tabRect(idx).right() < limit_x
                ]
                self.assertGreaterEqual(len(visible), 4)
                src_idx, dst_idx = visible[0], visible[3]
                moved_id = qb.tabData(src_idx)
                assert isinstance(moved_id, str)
                self._drag_tab(qb, src_idx, dst_idx)
                self.assertEqual(win.workspace.tabs[dst_idx].id, moved_id)
                self.assertEqual(qb.tabData(dst_idx), moved_id)
                self.assertLess(qb.tabRect(0).x(), -500)
            finally:
                win.shutdown()
                win.deleteLater()
                self._pump()

    def test_incremental_reconciliation_rename_insert_reorder_and_fallback(self) -> None:
        bar = WorkspaceTabBar()
        try:
            bar.resize(560, 32)
            bar.show()
            self._pump()
            qb = bar.qtabbar

            # Overflowed rename keeps scroll position and updates escaped label & tooltip.
            many = _make_overflow_tabs(16)
            bar.set_tabs(many, "mt-15")
            self._pump()
            self.assertLess(qb.tabRect(0).x(), -600)

            renamed = tuple(
                TabSpec(id=t.id, name="A & B Renamed", widgets=t.widgets) if t.id == "mt-14" else t
                for t in many
            )
            bar.set_tabs(renamed, "mt-15")
            self._pump()
            self.assertEqual(qb.tabText(14), "A && B Renamed")
            self.assertIn("A & B Renamed", qb.tabToolTip(14))
            self.assertLess(qb.tabRect(0).x(), -600)

            # Active/inactive tab text colors stay synchronized on switch and rename.
            self.assertEqual(qb.tabTextColor(15), QColor(bar._theme.text))
            self.assertEqual(qb.tabTextColor(14), QColor(bar._theme.muted))
            bar.set_tabs(renamed, "mt-14")
            self._pump()
            self.assertEqual(qb.tabTextColor(14), QColor(bar._theme.text))
            self.assertEqual(qb.tabTextColor(15), QColor(bar._theme.muted))

            # Programmatic reorder, front/middle insert, and replacement keep '+' adjacent.
            small = (
                TabSpec(id="a", name="Alpha"),
                TabSpec(id="b", name="Beta"),
                TabSpec(id="c", name="Gamma"),
            )
            bar.set_tabs(small, "b")
            self._pump()
            self.assertEqual(_qtabbar_ids(qb), ["a", "b", "c"])
            self.assertEqual(qb.currentIndex(), 1)

            reordered = (small[1], small[2], small[0])
            bar.set_tabs(reordered, "a")
            self._pump()
            self.assertEqual(_qtabbar_ids(qb), ["b", "c", "a"])
            self.assertEqual(qb.currentIndex(), 2)

            inserted = (TabSpec(id="x", name="Lead"), *reordered, TabSpec(id="z", name="Tail"))
            bar.set_tabs(inserted, "x")
            self._pump()
            self.assertEqual(_qtabbar_ids(qb), ["x", "b", "c", "a", "z"])
            self.assertEqual(qb.currentIndex(), 0)
            last_span = bar.tab_rect_in_bar("z")
            assert last_span is not None
            self.assertLessEqual(abs(bar.new_tab_btn.geometry().left() - last_span[1]), 24)

            # Degenerate duplicate/empty IDs safely fall back to full rebuild, then recover.
            dup_tabs = (
                TabSpec(id="dup", name="One"),
                TabSpec(id="dup", name="Two"),
            )
            bar.set_tabs(dup_tabs, "dup")
            self._pump()
            self.assertEqual(qb.count(), 2)
            self.assertEqual([qb.tabText(0), qb.tabText(1)], ["One", "Two"])

            bar.set_tabs(small, "c")
            self._pump()
            self.assertEqual(_qtabbar_ids(qb), ["a", "b", "c"])
            self.assertEqual(qb.currentIndex(), 2)

            # Clearing all tabs leaves an empty QTabBar cleanly.
            bar.set_tabs((), None)
            self._pump()
            self.assertEqual(qb.count(), 0)
            self.assertEqual(qb.currentIndex(), -1)
        finally:
            bar.close()
            bar.deleteLater()
            self._pump()

    def test_reorder_tab_noop_skips_commit(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            win = self._open_window(Path(directory))
            try:
                tabs = (TabSpec(id="a", name="A"), TabSpec(id="b", name="B"))
                win.commit_workspace(
                    Workspace(
                        version=win.workspace.version,
                        tabs=tabs,
                        active_tab_id="a",
                        virtuals=(),
                        colors={},
                        color_mode=win.workspace.color_mode,
                    )
                )
                self._pump()

                with patch.object(
                    win, "commit_workspace", wraps=win.commit_workspace
                ) as mock_commit:
                    win.reorder_tab("a", 0)
                    win.reorder_tab("b", 99)
                    self.assertEqual(mock_commit.call_count, 0)

                    win.reorder_tab("a", 1)
                    self.assertEqual(mock_commit.call_count, 1)
                    self.assertEqual([t.id for t in win.workspace.tabs], ["b", "a"])
                    self.assertEqual(_qtabbar_ids(win.tab_bar.qtabbar), ["b", "a"])
            finally:
                win.shutdown()
                win.deleteLater()
                self._pump()

    def test_programmatic_reorder_keeps_active_visible_without_disturbing_inactive_scroll(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as directory:
            win = self._open_window(Path(directory))
            try:
                tabs = _make_overflow_tabs(18)
                win.commit_workspace(
                    Workspace(
                        version=win.workspace.version,
                        tabs=tabs,
                        active_tab_id="mt-0",
                        virtuals=(),
                        colors={},
                        color_mode=win.workspace.color_mode,
                    )
                )
                self._pump()
                qb = win.tab_bar.qtabbar
                limit_x = _visible_tab_limit_x(qb)

                selected_signals: list[str] = []
                win.tab_bar.tab_selected.connect(selected_signals.append)

                # Programmatically moving active tab to the far right keeps it visible cleanly.
                win.reorder_tab("mt-0", 17)
                self._pump()
                self.assertEqual(qb.currentIndex(), 17)
                self.assertEqual(qb.tabData(17), "mt-0")
                rect_end = qb.tabRect(17)
                self.assertGreaterEqual(rect_end.left(), 0)
                self.assertLess(rect_end.right(), limit_x)
                self.assertEqual(selected_signals, [])

                # Moving it back to index 0 scrolls back to keep it visible without signals.
                win.reorder_tab("mt-0", 0)
                self._pump()
                self.assertEqual(qb.currentIndex(), 0)
                self.assertEqual(qb.tabData(0), "mt-0")
                rect_start = qb.tabRect(0)
                self.assertGreaterEqual(rect_start.left(), 0)
                self.assertLess(rect_start.right(), limit_x)
                self.assertEqual(selected_signals, [])

                # Manually scroll right while mt-0 stays active; swapping inactive tabs at the
                # far end must NOT reset manual horizontal scroll back to mt-0.
                scroll_buttons = [
                    btn
                    for btn in qb.findChildren(QToolButton)
                    if btn.isVisible() and btn.width() > 0
                ]
                right_btn = max(scroll_buttons, key=lambda btn: btn.geometry().x())
                for _ in range(10):
                    if right_btn.isEnabled():
                        right_btn.click()
                        self._pump(1)
                scrolled_x = qb.tabRect(0).x()
                self.assertLess(scrolled_x, -300)

                win.reorder_tab("mt-16", 17)
                self._pump()
                self.assertEqual(qb.tabRect(0).x(), scrolled_x)
                self.assertEqual(selected_signals, [])
            finally:
                win.shutdown()
                win.deleteLater()
                self._pump()

    def test_reorder_tab_skips_canvas_relayout_and_repaint(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            win = self._open_window(Path(directory))
            try:
                tabs = _make_overflow_tabs(5)
                win.commit_workspace(
                    Workspace(
                        version=win.workspace.version,
                        tabs=tabs,
                        active_tab_id="mt-0",
                        virtuals=(),
                        colors={},
                        color_mode=win.workspace.color_mode,
                    )
                )
                self._pump()

                canvas = win.workspace_area.canvas
                with (
                    patch.object(canvas, "set_widgets", wraps=canvas.set_widgets) as spy_widgets,
                    patch.object(canvas, "refresh_all", wraps=canvas.refresh_all) as spy_refresh,
                ):
                    win.reorder_tab("mt-0", 3)
                    self._pump()
                    self._drag_tab(win.tab_bar.qtabbar, 3, 1)

                self.assertEqual(spy_widgets.call_count, 0)
                self.assertEqual(spy_refresh.call_count, 0)
                self.assertEqual([t.id for t in win.workspace.tabs][1], "mt-0")
            finally:
                win.shutdown()
                win.deleteLater()
                self._pump()


if __name__ == "__main__":
    unittest.main()
