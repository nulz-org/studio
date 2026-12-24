"""Fusion proxy style, focus-rect suppressor, and elided tooltip filter."""

from __future__ import annotations

import contextlib
from typing import TYPE_CHECKING

from PySide6.QtCore import QEvent, QObject, QRect, QRectF, QSize, Qt
from PySide6.QtGui import QColor, QHelpEvent, QIcon, QPainter, QPainterPath, QPalette, QPen
from PySide6.QtWidgets import (
    QAbstractItemView,
    QApplication,
    QComboBox,
    QHeaderView,
    QLabel,
    QProxyStyle,
    QPushButton,
    QStyle,
    QStyleOption,
    QStyleOptionComboBox,
    QStyleOptionComplex,
    QStyleOptionFrame,
    QStyleOptionHeader,
    QStyleOptionSpinBox,
    QStyleOptionTab,
    QStyleOptionToolButton,
    QToolButton,
    QToolTip,
    QWidget,
)

if TYPE_CHECKING:
    from collections.abc import Callable

_TOOLTIP_EVENT = QEvent.Type.ToolTip


class NoFocusRectStyle(QProxyStyle):
    """Suppress Qt's dotted PE_FrameFocusRect on buttons, checkboxes, combos, and item views."""

    def drawPrimitive(
        self,
        element: QStyle.PrimitiveElement,
        option: QStyleOption,
        painter: QPainter,
        /,
        widget: QWidget | None = None,
    ) -> None:
        if element == QStyle.PrimitiveElement.PE_FrameFocusRect:
            return
        super().drawPrimitive(element, option, painter, widget)


class ElidedToolTipFilter(QObject):
    """Show full text as a tooltip whenever hovering an elided or clipped label/button/item."""

    @staticmethod
    def _maybe_show_widget_tooltip(obj: QWidget, event: QHelpEvent) -> bool:
        existing = obj.toolTip().strip()
        if isinstance(obj, QLabel):
            if obj.textFormat() == Qt.TextFormat.RichText:
                return False
            text = obj.text().strip()
            avail = obj.contentsRect().width()
            margin = -1
        elif isinstance(obj, QPushButton):
            text = obj.text().replace("&&", "&").strip()
            avail = obj.contentsRect().width() - 12
            margin = 0
        elif isinstance(obj, QComboBox):
            text = obj.currentText().strip()
            avail = obj.width() - 26
            margin = 0
        else:
            return False
        if not text or (existing and len(existing) >= len(text)):
            return False
        if avail > 0 and obj.fontMetrics().horizontalAdvance(text) > avail - margin:
            QToolTip.showText(event.globalPos(), text, obj)
            return True
        return False

    @staticmethod
    def _maybe_show_item_view_tooltip(view: QAbstractItemView, event: QHelpEvent) -> bool:
        index = view.indexAt(event.pos())
        if not index.isValid():
            return False
        tip = index.data(Qt.ItemDataRole.ToolTipRole)
        text = index.data(Qt.ItemDataRole.DisplayRole)
        if not isinstance(text, str) or not text.strip():
            return False
        rect = view.visualRect(index)
        text_w = view.fontMetrics().horizontalAdvance(text)
        if (not tip) and rect.width() > 0 and text_w > rect.width() - 8:
            QToolTip.showText(event.globalPos(), text, view)
            return True
        return False

    def eventFilter(self, obj: QObject, event: QEvent) -> bool:
        if (
            event.type() != _TOOLTIP_EVENT
            or not isinstance(obj, QWidget)
            or not isinstance(event, QHelpEvent)
        ):
            return False
        # Never intercept tooltip events targeting Qt's own QTipLabel popup (avoids macOS crash).
        if (
            bool(obj.windowFlags() & Qt.WindowType.ToolTip)
            or obj.metaObject().className() == "QTipLabel"
        ):
            return False
        if self._maybe_show_widget_tooltip(obj, event):
            return True
        parent = obj.parent()
        if isinstance(parent, QAbstractItemView):
            return self._maybe_show_item_view_tooltip(parent, event)
        return False


def install_app_polish(app: QApplication) -> None:
    """Install the global elided-text tooltip filter once (focus outlines suppressed via QSS)."""
    if not app.property("_nulz_elided_tooltip_installed"):
        flt = ElidedToolTipFilter(app)
        app.installEventFilter(flt)
        installed = True
        app.setProperty("_nulz_elided_tooltip_installed", installed)
        app.setProperty("_nulz_elided_tooltip_filter", flt)


class WorkbenchFusionStyle(QProxyStyle):
    """Cross-platform Fusion proxy style with symmetric tool buttons and crisp dark frames."""

    _LEFT_ALIGN_TOOLBUTTONS = frozenset({"AgentWorkToggleBtn", "AgentStepToggleBtn"})
    _WIDGET_HEADER_ELEMENTS = frozenset(
        {
            QStyle.ControlElement.CE_HeaderSection,
            QStyle.ControlElement.CE_HeaderEmptyArea,
            QStyle.ControlElement.CE_HeaderLabel,
        }
    )

    def __init__(self, scaled_px_fn: Callable[[float], int] | None = None) -> None:
        super().__init__("Fusion")
        self.setObjectName("WorkbenchFusion")
        self._scaled_px: Callable[[float], int] = scaled_px_fn or self._default_scaled_px

    @staticmethod
    def _default_scaled_px(px: float) -> int:
        from nulz.qt_ui.theme import scaled_px  # noqa: PLC0415

        return scaled_px(px)

    @staticmethod
    def _is_dark_palette(opt: QStyleOption | None) -> bool:
        if opt is None:
            return False
        try:
            return bool(opt.palette.window().color().lightness() < 96)
        except (AttributeError, RuntimeError):
            return False

    @staticmethod
    def _is_raised_toolbar_button(widget: QWidget | None) -> bool:
        return (
            isinstance(widget, QToolButton)
            and not widget.autoRaise()
            and widget.maximumHeight() > 100
        )

    @staticmethod
    def _is_inside_widget_card(widget: QWidget | None) -> bool:
        """Return True when ``widget`` lives inside a ``WidgetCard`` without crossing windows."""
        cur = widget
        while cur is not None:
            if cur.objectName() == "WidgetCard":
                return True
            if cur.isWindow():
                return False
            cur = cur.parentWidget()
        return False

    @classmethod
    def _widget_header_colors(
        cls,
        opt: QStyleOption,
        *,
        interactive: bool = True,
    ) -> tuple[QColor, QColor, QColor, QColor]:
        is_dark = cls._is_dark_palette(opt)
        sunken = interactive and bool(opt.state & QStyle.StateFlag.State_Sunken)
        hovered = interactive and bool(opt.state & QStyle.StateFlag.State_MouseOver)
        if is_dark:
            fill = "#1e1e1e" if sunken else ("#141414" if hovered else "#000000")
            edge = "#2e2e2e"
            sep = "#252525"
            text = "#bdbdbd" if (sunken or hovered) else "#969696"
        else:
            fill = "#e8e8e8" if sunken else ("#f2f2f2" if hovered else "#ffffff")
            edge = "#d0d0d0"
            sep = "#e2e2e2"
            text = "#141414" if (sunken or hovered) else "#5e5e5e"
        return QColor(fill), QColor(edge), QColor(sep), QColor(text)

    def _draw_widget_header_section(
        self,
        opt: QStyleOptionHeader,
        painter: QPainter,
        widget: QWidget,
    ) -> None:
        rect = opt.rect
        if rect.isEmpty():
            return
        fill, edge, sep, _text = self._widget_header_colors(opt)
        painter.save()
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, on=False)
        painter.fillRect(rect, fill)
        if not isinstance(widget, QHeaderView):
            painter.fillRect(QRect(rect.left(), rect.bottom(), rect.width(), 1), edge)
            painter.fillRect(QRect(rect.right(), rect.top(), 1, rect.height()), edge)
            painter.restore()
            return
        vp = widget.viewport()
        is_end = opt.position in (
            QStyleOptionHeader.SectionPosition.End,
            QStyleOptionHeader.SectionPosition.OnlyOneSection,
        )
        if opt.orientation == Qt.Orientation.Vertical:
            painter.fillRect(QRect(rect.right(), rect.top(), 1, rect.height()), edge)
            if ((not is_end) or rect.bottom() < vp.height() - 2) and rect.width() > 2:
                painter.fillRect(QRect(rect.left() + 1, rect.bottom(), rect.width() - 2, 1), sep)
        else:
            painter.fillRect(QRect(rect.left(), rect.bottom(), rect.width(), 1), edge)
            if ((not is_end) or rect.right() < vp.width() - 2) and rect.height() > 2:
                painter.fillRect(QRect(rect.right(), rect.top() + 1, 1, rect.height() - 2), sep)
        painter.restore()

    def _draw_widget_header_empty_area(
        self,
        opt: QStyleOption,
        painter: QPainter,
        widget: QWidget,
    ) -> None:
        rect = opt.rect
        if rect.isEmpty():
            return
        fill, edge, _sep, _text = self._widget_header_colors(opt, interactive=False)
        painter.save()
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, on=False)
        painter.fillRect(rect, fill)
        if isinstance(widget, QHeaderView) and widget.orientation() == Qt.Orientation.Vertical:
            painter.fillRect(QRect(rect.right(), rect.top(), 1, rect.height()), edge)
        else:
            painter.fillRect(QRect(rect.left(), rect.bottom(), rect.width(), 1), edge)
        painter.restore()

    def _draw_widget_header_label(
        self,
        opt: QStyleOptionHeader,
        painter: QPainter,
        widget: QWidget,
    ) -> None:
        _fill, _edge, _sep, text_col = self._widget_header_colors(opt)
        lbl_opt = QStyleOptionHeader(opt)
        pal = QPalette(lbl_opt.palette)
        pal.setColor(QPalette.ColorGroup.Active, QPalette.ColorRole.ButtonText, text_col)
        pal.setColor(QPalette.ColorGroup.Inactive, QPalette.ColorRole.ButtonText, text_col)
        lbl_opt.palette = pal
        super().drawControl(QStyle.ControlElement.CE_HeaderLabel, lbl_opt, painter, widget)

    def _draw_widget_card_header(
        self,
        element: QStyle.ControlElement,
        option: QStyleOption,
        painter: QPainter,
        widget: QWidget,
    ) -> bool:
        if element == QStyle.ControlElement.CE_HeaderSection and isinstance(
            option, QStyleOptionHeader
        ):
            self._draw_widget_header_section(option, painter, widget)
            return True
        if element == QStyle.ControlElement.CE_HeaderEmptyArea:
            self._draw_widget_header_empty_area(option, painter, widget)
            return True
        if element == QStyle.ControlElement.CE_HeaderLabel and isinstance(
            option, QStyleOptionHeader
        ):
            self._draw_widget_header_label(option, painter, widget)
            return True
        return False

    def pixelMetric(
        self,
        metric: QStyle.PixelMetric,
        /,
        option: QStyleOption | None = None,
        widget: QWidget | None = None,
    ) -> int:
        if metric == QStyle.PixelMetric.PM_ToolBarHandleExtent:
            return self._scaled_px(12)
        return super().pixelMetric(metric, option, widget)

    def sizeFromContents(
        self,
        ct: QStyle.ContentsType,
        option: QStyleOption,
        size: QSize,
        widget: QWidget,
        /,
    ) -> QSize:
        if (
            ct == QStyle.ContentsType.CT_ToolButton
            and isinstance(option, QStyleOptionToolButton)
            and self._is_raised_toolbar_button(widget)
        ):
            tb_style = option.toolButtonStyle
            has_icon = not option.icon.isNull()
            has_text = bool(option.text)
            h_pad = self._scaled_px(8)
            gap = self._scaled_px(5)
            has_menu = bool(
                option.features & QStyleOptionToolButton.ToolButtonFeature.HasMenu
            ) or bool(widget.property("dropdown_indicator"))
            menu_w = self._scaled_px(14) if has_menu else 0
            icon_w = option.iconSize.width() if has_icon else 0
            icon_h = option.iconSize.height() if has_icon else 0
            text_w = (
                option.fontMetrics.horizontalAdvance(option.text.replace("&", ""))
                if has_text
                else 0
            )
            text_h = option.fontMetrics.height() if has_text else 0
            h = max(self._scaled_px(26), max(icon_h, text_h) + self._scaled_px(8))
            if tb_style == Qt.ToolButtonStyle.ToolButtonIconOnly and has_icon:
                w = max(h, icon_w + h_pad * 2 + menu_w)
                return QSize(w, h)
            if tb_style == Qt.ToolButtonStyle.ToolButtonTextOnly or not has_icon:
                return QSize(text_w + h_pad * 2 + menu_w, h)
            if tb_style == Qt.ToolButtonStyle.ToolButtonTextBesideIcon and has_text:
                return QSize(h_pad + icon_w + gap + text_w + h_pad + menu_w, h)
        return super().sizeFromContents(ct, option, size, widget)

    def _draw_toolbutton_icon_text(
        self,
        opt: QStyleOptionToolButton,
        painter: QPainter,
    ) -> None:
        rect = QRect(opt.rect)
        has_menu = bool(opt.features & QStyleOptionToolButton.ToolButtonFeature.HasMenu)
        split_menu = bool(opt.features & QStyleOptionToolButton.ToolButtonFeature.MenuButtonPopup)
        if has_menu and not split_menu:
            rect.adjust(0, 0, -self._scaled_px(10), 0)
        if opt.state & QStyle.StateFlag.State_Sunken:
            rect.translate(1, 1)
        gap = self._scaled_px(5)
        icon_sz = opt.iconSize
        text = opt.text
        text_w = opt.fontMetrics.horizontalAdvance(text.replace("&", ""))
        total_w = icon_sz.width() + gap + text_w
        start_x = rect.x() + max(0, (rect.width() - total_w) // 2)
        icon_y = rect.y() + (rect.height() - icon_sz.height()) // 2
        mode = QIcon.Mode.Normal
        if not (opt.state & QStyle.StateFlag.State_Enabled):
            mode = QIcon.Mode.Disabled
        elif opt.state & QStyle.StateFlag.State_MouseOver:
            mode = QIcon.Mode.Active
        state = QIcon.State.On if (opt.state & QStyle.StateFlag.State_On) else QIcon.State.Off
        pm = opt.icon.pixmap(icon_sz, mode, state)
        painter.drawPixmap(start_x, icon_y, pm)
        text_rect = QRect(start_x + icon_sz.width() + gap, rect.y(), text_w + 2, rect.height())
        self.drawItemText(
            painter,
            text_rect,
            int(
                Qt.AlignmentFlag.AlignLeft
                | Qt.AlignmentFlag.AlignVCenter
                | Qt.TextFlag.TextShowMnemonic
            ),
            opt.palette,
            bool(opt.state & QStyle.StateFlag.State_Enabled),
            text,
            QPalette.ColorRole.ButtonText,
        )

    def _draw_toolbutton_text_only(
        self,
        opt: QStyleOptionToolButton,
        painter: QPainter,
        widget: QWidget | None,
    ) -> None:
        rect = QRect(opt.rect)
        has_menu = bool(opt.features & QStyleOptionToolButton.ToolButtonFeature.HasMenu) or bool(
            widget is not None and widget.property("dropdown_indicator")
        )
        split_menu = bool(opt.features & QStyleOptionToolButton.ToolButtonFeature.MenuButtonPopup)
        if has_menu and not split_menu:
            rect.adjust(0, 0, -self._scaled_px(10), 0)
        if opt.state & QStyle.StateFlag.State_Sunken:
            rect.translate(1, 1)
        self.drawItemText(
            painter,
            rect,
            int(Qt.AlignmentFlag.AlignCenter | Qt.TextFlag.TextShowMnemonic),
            opt.palette,
            bool(opt.state & QStyle.StateFlag.State_Enabled),
            opt.text,
            QPalette.ColorRole.ButtonText,
        )

    def _draw_workspace_tab_shape(self, opt: QStyleOptionTab, painter: QPainter) -> None:
        is_dark = self._is_dark_palette(opt)
        selected = bool(opt.state & QStyle.StateFlag.State_Selected)
        hovered = bool(opt.state & QStyle.StateFlag.State_MouseOver)
        rect = QRectF(opt.rect)
        left = rect.left() + 0.5
        right = rect.right() - 1.5
        if selected:
            fill = QColor("#000000" if is_dark else "#ffffff")
            border = QColor("#444444" if is_dark else "#b8b8b8")
            top = rect.top() + 0.5
            bottom = rect.bottom()
        else:
            if is_dark:
                fill = QColor("#141414" if hovered else "#000000")
                border = QColor("#383838" if hovered else "#282828")
            else:
                fill = QColor("#f2f2f2" if hovered else "#ffffff")
                border = QColor("#c0c0c0" if hovered else "#d0d0d0")
            top = rect.top() + 2.5
            bottom = rect.bottom() - 1.0
        if right <= left or bottom <= top:
            return
        radius = min(3.0, (right - left) * 0.5, (bottom - top) * 0.5)
        outline = QPainterPath()
        outline.moveTo(left, bottom)
        outline.lineTo(left, top + radius)
        outline.quadTo(left, top, left + radius, top)
        outline.lineTo(right - radius, top)
        outline.quadTo(right, top, right, top + radius)
        outline.lineTo(right, bottom)

        fill_path = QPainterPath(outline)
        fill_path.lineTo(left, bottom)
        fill_path.closeSubpath()

        painter.save()
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, on=True)
        painter.fillPath(fill_path, fill)
        painter.setPen(QPen(border, 1.0, Qt.PenStyle.SolidLine, Qt.PenCapStyle.FlatCap))
        painter.drawPath(outline)
        painter.restore()

    def drawControl(
        self,
        element: QStyle.ControlElement,
        option: QStyleOption,
        painter: QPainter,
        /,
        widget: QWidget | None = None,
    ) -> None:
        if (
            element == QStyle.ControlElement.CE_TabBarTabShape
            and isinstance(option, QStyleOptionTab)
            and widget is not None
            and widget.objectName() == "WorkspaceQTabBar"
        ):
            self._draw_workspace_tab_shape(option, painter)
            return
        if (
            element in self._WIDGET_HEADER_ELEMENTS
            and widget is not None
            and self._is_inside_widget_card(widget)
            and self._draw_widget_card_header(element, option, painter, widget)
        ):
            return
        if (
            element == QStyle.ControlElement.CE_ToolButtonLabel
            and isinstance(option, QStyleOptionToolButton)
            and (widget is None or widget.objectName() not in self._LEFT_ALIGN_TOOLBUTTONS)
        ):
            tb_style = option.toolButtonStyle
            has_icon = not option.icon.isNull()
            has_text = bool(option.text)
            if tb_style == Qt.ToolButtonStyle.ToolButtonTextBesideIcon and has_icon and has_text:
                self._draw_toolbutton_icon_text(option, painter)
                return
            if (
                (tb_style == Qt.ToolButtonStyle.ToolButtonTextOnly or not has_icon)
                and has_text
                and self._is_raised_toolbar_button(widget)
            ):
                self._draw_toolbutton_text_only(option, painter, widget)
                return
        super().drawControl(element, option, painter, widget)

    def _draw_toolbar_handle(self, opt: QStyleOption, painter: QPainter) -> None:
        is_dark = self._is_dark_palette(opt)
        dot_col = QColor("#555555" if is_dark else "#a0a0a0")
        r = opt.rect
        painter.save()
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(dot_col)
        if opt.state & QStyle.StateFlag.State_Horizontal:
            # 2 cols x 5 rows of 2px dots for symmetric gap between adjacent toolbars.
            cx = r.x() + 1
            total_h = 5 * 2 + 4 * 2
            cy = r.y() + (r.height() - total_h) // 2
            for row in range(5):
                for col in range(2):
                    painter.drawRect(cx + col * 3, cy + row * 4, 2, 2)
        else:
            total_w = 5 * 2 + 4 * 2
            cx = r.x() + (r.width() - total_w) // 2
            cy = r.y() + 1
            for col in range(5):
                for row in range(2):
                    painter.drawRect(cx + col * 4, cy + row * 3, 2, 2)
        painter.restore()

    def _draw_dark_rounded_frame(self, opt: QStyleOption, painter: QPainter) -> None:
        focused = bool(opt.state & QStyle.StateFlag.State_HasFocus)
        border = QColor("#686868" if focused else "#383838")
        painter.save()
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, on=True)
        painter.setPen(QPen(border, 1.0))
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.drawRoundedRect(QRectF(opt.rect).adjusted(0.5, 0.5, -0.5, -0.5), 2.5, 2.5)
        painter.restore()

    def drawPrimitive(
        self,
        element: QStyle.PrimitiveElement,
        option: QStyleOption,
        painter: QPainter,
        /,
        widget: QWidget | None = None,
    ) -> None:
        if element == QStyle.PrimitiveElement.PE_IndicatorToolBarHandle:
            self._draw_toolbar_handle(option, painter)
            return
        super().drawPrimitive(element, option, painter, widget)
        if not self._is_dark_palette(option):
            return
        if element == QStyle.PrimitiveElement.PE_FrameLineEdit:
            line_w = getattr(option, "lineWidth", 1)
            if line_w <= 0:
                return
            self._draw_dark_rounded_frame(option, painter)
        elif element == QStyle.PrimitiveElement.PE_Frame and isinstance(option, QStyleOptionFrame):
            if option.lineWidth <= 0:
                return
            focused = bool(option.state & QStyle.StateFlag.State_HasFocus)
            border = QColor("#585858" if focused else "#2e2e2e")
            painter.save()
            painter.setRenderHint(QPainter.RenderHint.Antialiasing, on=False)
            painter.setPen(QPen(border, 1.0))
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.drawRect(QRectF(option.rect).adjusted(0.5, 0.5, -0.5, -0.5))
            painter.restore()

    def drawComplexControl(
        self,
        control: QStyle.ComplexControl,
        option: QStyleOptionComplex,
        painter: QPainter,
        /,
        widget: QWidget | None = None,
    ) -> None:
        super().drawComplexControl(control, option, painter, widget)
        if (
            control == QStyle.ComplexControl.CC_ToolButton
            and isinstance(option, QStyleOptionToolButton)
            and widget is not None
            and widget.property("dropdown_indicator")
        ):
            arrow_opt = QStyleOptionToolButton(option)
            aw = self._scaled_px(10)
            ah = self._scaled_px(8)
            arrow_opt.rect = QRect(
                option.rect.right() - aw - self._scaled_px(5),
                option.rect.center().y() - ah // 2 + 1,
                aw,
                ah,
            )
            self.drawPrimitive(
                QStyle.PrimitiveElement.PE_IndicatorArrowDown,
                arrow_opt,
                painter,
                widget,
            )
        if not self._is_dark_palette(option):
            return
        is_spin = control == QStyle.ComplexControl.CC_SpinBox and isinstance(
            option, QStyleOptionSpinBox
        )
        is_edit_combo = (
            control == QStyle.ComplexControl.CC_ComboBox
            and isinstance(option, QStyleOptionComboBox)
            and option.editable
        )
        if is_spin or is_edit_combo:
            self._draw_dark_rounded_frame(option, painter)


def ensure_fusion_style(app: QApplication | None = None) -> None:
    """Switch the QApplication to the cross-platform WorkbenchFusion style once."""
    raw = app if app is not None else QApplication.instance()
    if not isinstance(raw, QApplication):
        return
    if bool(raw.property("_nulz_fusion_style_installed")):
        return
    with contextlib.suppress(RuntimeError):
        installed = True
        cur_style = raw.style()
        if cur_style.objectName() == "WorkbenchFusion":
            raw.setProperty("_nulz_fusion_style_installed", installed)
            return
        style = WorkbenchFusionStyle()
        raw.setStyle(style)
        raw.setProperty("_nulz_fusion_style_installed", installed)
        # Keep the Python wrapper alive for the lifetime of QApplication so
        # Shiboken6 never drops or double-decrefs the active QProxyStyle.
        raw.setProperty("_nulz_fusion_style_ref", style)
