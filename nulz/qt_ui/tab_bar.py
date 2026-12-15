"""Flat underlined workspace tab bar with horizontal overflow scroll, drag-reorder, rename, and dock toggles."""

from __future__ import annotations

from PySide6.QtCore import QEvent, QPoint, QSize, Qt, Signal
from PySide6.QtGui import QColor, QPainter, QPen, QWheelEvent
from PySide6.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QMenu,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QToolButton,
    QWidget,
)

from tools.can_dashboard.qt_ui.icons import render_icon
from tools.can_dashboard.qt_ui.theme import DARK_THEME, ThemeTokens, scaled_px
from tools.can_dashboard.workspace import TabSpec


class _TabDropOverlay(QWidget):
    """Mouse-transparent overlay painting the vertical insertion bar during tab drag-reorder."""

    def __init__(self, parent: QWidget) -> None:
        super().__init__(parent)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        self._color: QColor = QColor(DARK_THEME.cyan)
        self._insert_x: int | None = None
        self.hide()

    def set_color(self, color: QColor) -> None:
        self._color = color
        if self.isVisible():
            self.update()

    def set_insert_x(self, x: int | None) -> None:
        self._insert_x = x
        if x is None:
            self.hide()
        else:
            parent = self.parentWidget()
            if parent is not None:
                self.setGeometry(parent.rect())
            self.show()
            self.raise_()
            self.update()

    def paintEvent(self, _event) -> None:
        if self._insert_x is None:
            return
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        x = max(2, min(self.width() - 3, self._insert_x))
        h = self.height()
        painter.setPen(QPen(self._color, 2.0))
        painter.drawLine(x, 3, x, h - 3)
        painter.setBrush(self._color)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.drawRect(x - 3, 2, 6, 3)
        painter.drawRect(x - 3, h - 5, 6, 3)
        painter.end()


class _TabScrollArea(QScrollArea):
    """Frameless horizontal scroll strip for tabs so many tabs never force window resize or clip text."""

    scroll_state_changed = Signal()

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setFrameShape(QFrame.Shape.NoFrame)
        self.setWidgetResizable(True)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Fixed)
        self.setMinimumWidth(0)
        self.setStyleSheet("QScrollArea { background: transparent; border: none; }")
        self.viewport().setStyleSheet("background: transparent;")
        self.horizontalScrollBar().rangeChanged.connect(lambda _a, _b: self.scroll_state_changed.emit())
        self.horizontalScrollBar().valueChanged.connect(lambda _v: self.scroll_state_changed.emit())

    def sizeHint(self) -> QSize:
        w = self.widget()
        content_w = w.minimumWidth() if w is not None else 0
        if content_w <= 0 and w is not None:
            content_w = w.sizeHint().width()
        return QSize(max(0, content_w), scaled_px(30))

    def minimumSizeHint(self) -> QSize:
        sh_w = self.sizeHint().width()
        return QSize(min(48, sh_w), scaled_px(24))

    def wheelEvent(self, event: QWheelEvent) -> None:
        hbar = self.horizontalScrollBar()
        if hbar.maximum() <= 0:
            event.ignore()
            return
        px = event.pixelDelta()
        ang = event.angleDelta()
        if not px.isNull():
            delta = px.x() if abs(px.x()) >= abs(px.y()) else px.y()
            step = -delta
        else:
            delta = ang.x() if abs(ang.x()) >= abs(ang.y()) else ang.y()
            step = -int(delta / 2)
        if step != 0:
            hbar.setValue(max(0, min(hbar.maximum(), hbar.value() + step)))
            event.accept()
            return
        super().wheelEvent(event)

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        self.scroll_state_changed.emit()


class WorkspaceTabBar(QFrame):
    """Flat underlined tab strip (signal-nav) with horizontal overflow scroll and right-hand dock tools."""

    tab_selected = Signal(str)
    tab_reordered = Signal(str, int)
    new_tab_requested = Signal()
    rename_tab_requested = Signal(str)
    duplicate_tab_requested = Signal(str)
    delete_tab_requested = Signal(str)
    add_widget_requested = Signal()

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("WorkspaceTabBar")
        self.setFixedHeight(scaled_px(30))
        self.setMinimumWidth(240)
        self._theme: ThemeTokens = DARK_THEME
        self._tabs: tuple[TabSpec, ...] = ()
        self._active_id: str | None = None
        self._buttons: dict[str, QPushButton] = {}
        self._drag_tab_id: str | None = None
        self._drag_start: QPoint | None = None
        self._dragging: bool = False
        self._insert_index: int | None = None

        self._layout = QHBoxLayout(self)
        self._layout.setContentsMargins(10, 0, 10, 0)
        self._layout.setSpacing(4)

        self.scroll_left_btn = QToolButton(self)
        self.scroll_left_btn.setObjectName("NewTabBtn")
        self.scroll_left_btn.setFixedSize(scaled_px(20), scaled_px(22))
        self.scroll_left_btn.setText("<")
        self.scroll_left_btn.setToolTip("Scroll tabs left")
        self.scroll_left_btn.clicked.connect(lambda: self._scroll_tabs(-160))
        self.scroll_left_btn.hide()
        self._layout.addWidget(self.scroll_left_btn, 0, Qt.AlignmentFlag.AlignVCenter)

        self._tab_scroll = _TabScrollArea(self)
        self._tab_scroll.setFixedHeight(scaled_px(30))
        self._tab_scroll.scroll_state_changed.connect(self._update_scroll_buttons)
        self._tabs_container = QWidget(self._tab_scroll)
        self._tabs_container.setStyleSheet("background: transparent;")
        self._tabs_box = QHBoxLayout(self._tabs_container)
        self._tabs_box.setContentsMargins(0, 0, 0, 0)
        self._tabs_box.setSpacing(2)
        self._tab_scroll.setWidget(self._tabs_container)
        self._layout.addWidget(self._tab_scroll, 1)

        self.scroll_right_btn = QToolButton(self)
        self.scroll_right_btn.setObjectName("NewTabBtn")
        self.scroll_right_btn.setFixedSize(scaled_px(20), scaled_px(22))
        self.scroll_right_btn.setText(">")
        self.scroll_right_btn.setToolTip("Scroll tabs right")
        self.scroll_right_btn.clicked.connect(lambda: self._scroll_tabs(160))
        self.scroll_right_btn.hide()
        self._layout.addWidget(self.scroll_right_btn, 0, Qt.AlignmentFlag.AlignVCenter)

        self.new_tab_btn = QToolButton(self)
        self.new_tab_btn.setObjectName("NewTabBtn")
        self.new_tab_btn.setFixedSize(scaled_px(24), scaled_px(24))
        self.new_tab_btn.setIconSize(QSize(scaled_px(13), scaled_px(13)))
        self.new_tab_btn.setIcon(render_icon("plus", DARK_THEME.soft, scaled_px(13)))
        self.new_tab_btn.setToolTip("New tab (Alt+T)")
        self.new_tab_btn.clicked.connect(self.new_tab_requested.emit)
        self._layout.addWidget(self.new_tab_btn, 0, Qt.AlignmentFlag.AlignVCenter)

        # Expanding spacer keeps the '+' button directly next to the last tab while
        # pushing HUD widgets (FPS pill) and right-hand dock tools to the far right.
        self._layout.addStretch(0)

        self._hud_box = QHBoxLayout()
        self._hud_box.setContentsMargins(0, 0, 0, 0)
        self._hud_box.setSpacing(4)
        self._layout.addLayout(self._hud_box)

        self._tools_box = QHBoxLayout()
        self._tools_box.setContentsMargins(4, 0, 0, 0)
        self._tools_box.setSpacing(6)
        self._layout.addLayout(self._tools_box)

        self._drop_overlay = _TabDropOverlay(self)

    def minimumSizeHint(self) -> QSize:
        return QSize(240, self.height())

    def _scroll_tabs(self, delta_px: int) -> None:
        hbar = self._tab_scroll.horizontalScrollBar()
        hbar.setValue(max(0, min(hbar.maximum(), hbar.value() + int(delta_px))))

    def _update_scroll_buttons(self) -> None:
        hbar = self._tab_scroll.horizontalScrollBar()
        content_w = self._tabs_container.minimumWidth()
        scroll_w = self._tab_scroll.width()
        if scroll_w > 0 and content_w > 0:
            spacing = max(0, self._layout.spacing())
            reclaimable = 0
            if not self.scroll_left_btn.isHidden():
                reclaimable += self.scroll_left_btn.width() + spacing
            if not self.scroll_right_btn.isHidden():
                reclaimable += self.scroll_right_btn.width() + spacing
            overflow = content_w > (scroll_w + reclaimable + 1)
        else:
            overflow = hbar.maximum() > 1
        was_visible = not self.scroll_right_btn.isHidden()
        self.scroll_left_btn.setVisible(overflow)
        self.scroll_right_btn.setVisible(overflow)
        if was_visible != overflow:
            self._layout.invalidate()
            self._layout.activate()
        if overflow:
            self.scroll_left_btn.setEnabled(hbar.value() > 0)
            self.scroll_right_btn.setEnabled(hbar.value() < hbar.maximum())

    def _ensure_active_visible(self) -> None:
        if self._active_id is None:
            return
        btn = self._buttons.get(self._active_id)
        if btn is not None:
            self._tab_scroll.ensureWidgetVisible(btn, 24, 0)

    def _sync_tabs_width(self) -> None:
        ordered = [self._buttons[t.id] for t in self._tabs if t.id in self._buttons]
        spacing = max(0, self._tabs_box.spacing())
        content_w = 0
        for idx, btn in enumerate(ordered):
            btn.ensurePolished()
            w = btn.sizeHint().width()
            content_w += max(0, w)
            if idx > 0:
                content_w += spacing
        self._tabs_container.setFixedWidth(content_w)
        self._tabs_box.invalidate()
        self._tabs_box.activate()
        self._tab_scroll.setMaximumWidth(content_w)
        self._tab_scroll.updateGeometry()
        self._layout.invalidate()
        self._layout.activate()

    def set_theme(self, theme: ThemeTokens) -> None:
        self._theme = theme
        bar_h = scaled_px(30)
        self.setFixedHeight(bar_h)
        self._tab_scroll.setFixedHeight(bar_h)
        btn_s = scaled_px(24)
        ico_s = scaled_px(13)
        self.new_tab_btn.setFixedSize(btn_s, btn_s)
        self.new_tab_btn.setIconSize(QSize(ico_s, ico_s))
        self.scroll_left_btn.setFixedSize(scaled_px(20), scaled_px(22))
        self.scroll_right_btn.setFixedSize(scaled_px(20), scaled_px(22))
        self._drop_overlay.set_color(QColor(theme.cyan))
        self.new_tab_btn.setIcon(render_icon("plus", theme.soft, ico_s))
        tab_h = max(22, bar_h - 1)
        for btn in self._buttons.values():
            btn.setFixedHeight(tab_h)
            btn.style().unpolish(btn)
            btn.style().polish(btn)
            btn.updateGeometry()
            btn.adjustSize()
        self._sync_tabs_width()
        self._update_scroll_buttons()
        self._ensure_active_visible()

    def add_hud_widget(self, widget: QWidget) -> None:
        """Mount a compact non-overlapping HUD widget (e.g. FPS pill) before the right tool buttons."""
        self._hud_box.addWidget(widget, 0, Qt.AlignmentFlag.AlignVCenter)

    def add_tool_button(self, widget: QWidget, *, prepend: bool = False) -> None:
        """Mount a right-aligned workspace tool button (e.g. ROM, Channels)."""
        if prepend:
            self._tools_box.insertWidget(0, widget)
        else:
            self._tools_box.addWidget(widget)

    def remove_tool_button(self, widget: QWidget) -> None:
        """Remove a right-aligned workspace tool button and refresh overflow layout."""
        self._tools_box.removeWidget(widget)
        widget.hide()
        widget.setParent(None)
        widget.deleteLater()
        self._layout.invalidate()
        self._layout.activate()
        self._update_scroll_buttons()

    def set_tabs(self, tabs: tuple[TabSpec, ...], active_tab_id: str | None) -> None:
        self._cancel_drag()
        self._tabs = tabs
        self._active_id = active_tab_id
        while self._tabs_box.count():
            item = self._tabs_box.takeAt(0)
            w = item.widget()
            if w is not None:
                w.hide()
                w.setParent(None)
                w.deleteLater()
        self._buttons.clear()

        tab_h = max(22, scaled_px(30) - 1)
        for tab in tabs:
            # Escape '&' so Qt does not render it as an Alt mnemonic underline.
            btn = QPushButton(tab.name.replace("&", "&&"), self._tabs_container)
            btn.setObjectName("TabBtn")
            btn.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
            btn.setFixedHeight(tab_h)
            btn.setProperty("active", "true" if tab.id == active_tab_id else "false")
            btn.setProperty("dragging", "false")
            btn.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
            btn.setToolTip(f"{tab.name} - Click to switch, double-click to rename, drag to reorder")
            btn.clicked.connect(lambda _checked=False, tid=tab.id: self._on_tab_clicked(tid))
            btn.customContextMenuRequested.connect(
                lambda pos, tid=tab.id, b=btn: self._show_tab_menu(tid, b.mapToGlobal(pos))
            )
            btn.installEventFilter(self)
            btn.setProperty("tab_id", tab.id)
            btn.show()
            self._tabs_box.addWidget(btn)
            self._buttons[tab.id] = btn
        self._sync_tabs_width()
        self._update_scroll_buttons()
        self._ensure_active_visible()

    def _on_tab_clicked(self, tab_id: str) -> None:
        if self._dragging:
            return
        self.tab_selected.emit(tab_id)

    def _set_btn_dragging(self, tab_id: str | None, active: bool) -> None:
        if tab_id is None:
            return
        btn = self._buttons.get(tab_id)
        if btn is not None:
            btn.setProperty("dragging", "true" if active else "false")
            btn.style().unpolish(btn)
            btn.style().polish(btn)

    def _cancel_drag(self) -> None:
        if self._drag_tab_id is not None:
            self._set_btn_dragging(self._drag_tab_id, False)
        self._drag_tab_id = None
        self._drag_start = None
        self._dragging = False
        self._insert_index = None
        self._drop_overlay.set_insert_x(None)

    def _compute_insert_slot(self, global_pos: QPoint) -> tuple[int, int]:
        """Return ``(insert_index, indicator_x_in_bar)`` in ``0..len(self._tabs)``."""
        if not self._tabs:
            return 0, 10
        ordered = [self._buttons[t.id] for t in self._tabs if t.id in self._buttons]
        if not ordered:
            return 0, 10
        scroll_geom = self._tab_scroll.geometry()
        clamp_lo = scroll_geom.left() if scroll_geom.width() > 0 else 2
        clamp_hi = scroll_geom.right() if scroll_geom.width() > 0 else max(2, self.width() - 3)
        container_x = self._tabs_container.mapFromGlobal(global_pos).x()
        for idx, btn in enumerate(ordered):
            mid = btn.x() + btn.width() // 2
            if container_x < mid:
                bar_x = self.mapFromGlobal(
                    self._tabs_container.mapToGlobal(QPoint(btn.x() - 1, 0))
                ).x()
                return idx, max(clamp_lo, min(clamp_hi, bar_x))
        last = ordered[-1]
        bar_x = self.mapFromGlobal(
            self._tabs_container.mapToGlobal(QPoint(last.x() + last.width() + 1, 0))
        ).x()
        return len(ordered), max(clamp_lo, min(clamp_hi, bar_x))

    def eventFilter(self, obj, event) -> bool:
        tab_id = obj.property("tab_id") if isinstance(obj, QPushButton) else None
        if isinstance(tab_id, str):
            etype = event.type()
            if etype == QEvent.Type.MouseButtonDblClick and event.button() == Qt.MouseButton.LeftButton:
                self._cancel_drag()
                self.rename_tab_requested.emit(tab_id)
                return True
            if etype == QEvent.Type.MouseButtonPress and event.button() == Qt.MouseButton.LeftButton:
                self._drag_tab_id = tab_id
                self._drag_start = event.globalPosition().toPoint()
                self._dragging = False
                self._insert_index = None
            elif etype == QEvent.Type.MouseMove and self._drag_tab_id == tab_id and self._drag_start is not None:
                gpos = event.globalPosition().toPoint()
                delta = gpos - self._drag_start
                if not self._dragging and abs(delta.x()) >= 6:
                    self._dragging = True
                    self._set_btn_dragging(tab_id, True)
                if self._dragging:
                    ins_idx, ins_x = self._compute_insert_slot(gpos)
                    self._insert_index = ins_idx
                    self._drop_overlay.set_insert_x(ins_x)
                    return True
            elif etype == QEvent.Type.MouseButtonRelease and self._drag_tab_id == tab_id:
                was_dragging = self._dragging
                ins_idx = self._insert_index
                self._cancel_drag()
                if was_dragging and ins_idx is not None:
                    cur_idx = next((i for i, t in enumerate(self._tabs) if t.id == tab_id), -1)
                    if cur_idx >= 0:
                        target_idx = ins_idx - 1 if ins_idx > cur_idx else ins_idx
                        target_idx = max(0, min(len(self._tabs) - 1, target_idx))
                        if target_idx != cur_idx:
                            self.tab_reordered.emit(tab_id, target_idx)
                    return True
        return super().eventFilter(obj, event)

    def _show_tab_menu(self, tab_id: str, global_pos: QPoint) -> None:
        menu = QMenu(self)
        menu.addAction("Rename Tab...", lambda: self.rename_tab_requested.emit(tab_id))
        menu.addAction("Duplicate Tab", lambda: self.duplicate_tab_requested.emit(tab_id))
        menu.addAction("Add Widget...", self.add_widget_requested.emit)
        menu.addSeparator()
        menu.addAction("Delete Tab", lambda: self.delete_tab_requested.emit(tab_id))
        menu.exec(global_pos)
