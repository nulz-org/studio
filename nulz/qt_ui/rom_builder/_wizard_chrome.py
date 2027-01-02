"""Shared visual chrome, vector status icons, callouts, tables, and wizard stepper."""

from __future__ import annotations

from functools import lru_cache
from typing import TYPE_CHECKING, Literal

from PySide6.QtCore import QByteArray, QRectF, QSize, Qt, Signal
from PySide6.QtGui import QBrush, QColor, QPainter, QPaintEvent, QPen, QPixmap
from PySide6.QtSvg import QSvgRenderer
from PySide6.QtWidgets import (
    QCheckBox,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QSizePolicy,
    QStyle,
    QStyleOptionButton,
    QVBoxLayout,
    QWidget,
)

from nulz.qt_ui.theme import DARK_THEME, MONO_CSS, ThemeTokens, scaled_px
from nulz.qt_ui.ui_ids import set_ui_id
from nulz.qt_ui.widgets.pill_badge import PillBadge, PillVariant

if TYPE_CHECKING:
    from collections.abc import Sequence

CalloutSeverity = Literal["info", "warn", "error", "ok", "muted"]

__all__ = [
    "CalloutBanner",
    "CalloutSeverity",
    "ElidedContextLabel",
    "HatchedSwatch",
    "KeyValueTable",
    "PillBadge",
    "PillVariant",
    "WizardStepHeader",
    "checkbox_text_indent",
    "render_rom_chip_pixmap",
    "render_status_pixmap",
    "rgba_tint",
    "severity_color",
]

_STATUS_SVGS: dict[str, str] = {
    "ok": (
        '<circle cx="12" cy="12" r="9.5" fill="{color}" fill-opacity="0.16" '
        'stroke="{color}" stroke-width="1.8"/>'
        '<path d="M7.8 12.4l2.9 2.9 5.6-6.2" fill="none" stroke="{color}" '
        'stroke-width="2.0" stroke-linecap="round" stroke-linejoin="round"/>'
    ),
    "warn": (
        '<path d="M12 3.2L2.6 19.6a1 1 0 0 0 .87 1.5h17.06a1 1 0 0 0 .87-1.5L12 3.2z" '
        'fill="{color}" fill-opacity="0.14" stroke="{color}" stroke-width="1.7" '
        'stroke-linejoin="round"/>'
        '<path d="M12 9.4v4.6" stroke="{color}" stroke-width="1.9" stroke-linecap="round"/>'
        '<circle cx="12" cy="17.1" r="1.05" fill="{color}" stroke="none"/>'
    ),
    "error": (
        '<circle cx="12" cy="12" r="9.5" fill="{color}" fill-opacity="0.16" '
        'stroke="{color}" stroke-width="1.8"/>'
        '<path d="M9 9l6 6M15 9l-6 6" fill="none" stroke="{color}" '
        'stroke-width="1.9" stroke-linecap="round"/>'
    ),
    "info": (
        '<circle cx="12" cy="12" r="9.5" fill="{color}" fill-opacity="0.14" '
        'stroke="{color}" stroke-width="1.7"/>'
        '<path d="M12 11.2v5" stroke="{color}" stroke-width="1.9" stroke-linecap="round"/>'
        '<circle cx="12" cy="8.1" r="1.05" fill="{color}" stroke="none"/>'
    ),
    "muted": (
        '<circle cx="12" cy="12" r="9.5" fill="{color}" fill-opacity="0.10" '
        'stroke="{color}" stroke-width="1.6"/>'
        '<path d="M8.5 12h7" stroke="{color}" stroke-width="1.8" stroke-linecap="round"/>'
    ),
}


def rgba_tint(hex_color: str, alpha: float) -> str:
    """Return a QSS ``rgba(r, g, b, a)`` tint derived from ``hex_color``."""
    c = QColor(hex_color)
    a = max(0, min(255, round(alpha * 255)))
    return f"rgba({c.red()}, {c.green()}, {c.blue()}, {a})"


def severity_color(theme: ThemeTokens, severity: CalloutSeverity) -> str:
    return {
        "ok": theme.green,
        "warn": theme.amber,
        "error": theme.red,
        "info": theme.cyan,
        "muted": theme.muted,
    }.get(severity, theme.muted)


@lru_cache(maxsize=128)
def render_status_pixmap(kind: CalloutSeverity, color: str, size: int = 18) -> QPixmap:
    """Render a crisp HiDPI vector status icon into a transparent QPixmap."""
    dpr = 2
    px = max(1, int(size)) * dpr
    body = _STATUS_SVGS.get(kind, _STATUS_SVGS["info"]).format(color=color)
    svg = f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24">{body}</svg>'.encode()
    pm = QPixmap(px, px)
    pm.fill(Qt.GlobalColor.transparent)
    renderer = QSvgRenderer(QByteArray(svg))
    painter = QPainter(pm)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing, on=True)
    renderer.render(painter, QRectF(0.0, 0.0, float(px), float(px)))
    painter.end()
    pm.setDevicePixelRatio(float(dpr))
    return pm


@lru_cache(maxsize=32)
def render_rom_chip_pixmap(color: str, size: int = 28) -> QPixmap:
    """Render a minimal monochrome ROM chip vector icon for empty states."""
    dpr = 2
    px = max(1, int(size)) * dpr
    svg = (
        '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24">'
        f'<rect x="6.5" y="6.5" width="11" height="11" rx="2" fill="{color}" '
        f'fill-opacity="0.10" stroke="{color}" stroke-width="1.5"/>'
        f'<rect x="9.5" y="9.5" width="5" height="5" rx="0.8" fill="none" '
        f'stroke="{color}" stroke-width="1.2" stroke-opacity="0.75"/>'
        f'<path d="M9.5 3.5v3M14.5 3.5v3M9.5 17.5v3M14.5 17.5v3'
        f'M3.5 9.5h3M3.5 14.5h3M17.5 9.5h3M17.5 14.5h3" '
        f'stroke="{color}" stroke-width="1.4" stroke-linecap="round"/>'
        "</svg>"
    ).encode()
    pm = QPixmap(px, px)
    pm.fill(Qt.GlobalColor.transparent)
    renderer = QSvgRenderer(QByteArray(svg))
    painter = QPainter(pm)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing, on=True)
    renderer.render(painter, QRectF(0.0, 0.0, float(px), float(px)))
    painter.end()
    pm.setDevicePixelRatio(float(dpr))
    return pm


def checkbox_text_indent(checkbox: QCheckBox) -> int:
    """Return the exact pixel x-offset where ``checkbox`` label text begins."""
    opt = QStyleOptionButton()
    checkbox.initStyleOption(opt)
    rect = checkbox.style().subElementRect(QStyle.SubElement.SE_CheckBoxContents, opt, checkbox)
    return max(0, rect.left()) if rect.isValid() and rect.left() > 0 else 19


class ElidedContextLabel(QLabel):
    """Single-line label that elides overflow on paint while preserving full ``text()``."""

    def __init__(self, text: str = "", parent: QWidget | None = None) -> None:
        super().__init__(text, parent)
        self.setMinimumWidth(0)
        self.setWordWrap(False)
        self.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self.setToolTip(text)

    def setText(self, text: str) -> None:
        super().setText(text)
        self.setToolTip(text)
        self.update()

    def minimumSizeHint(self) -> QSize:
        sh = super().sizeHint()
        return QSize(0, sh.height())

    def paintEvent(self, _event: QPaintEvent) -> None:
        painter = QPainter(self)
        rect = self.contentsRect()
        avail = max(0, rect.width())
        elided = self.fontMetrics().elidedText(self.text(), Qt.TextElideMode.ElideRight, avail)
        painter.setPen(self.palette().color(self.foregroundRole()))
        painter.setFont(self.font())
        painter.drawText(rect, int(self.alignment()) | int(Qt.TextFlag.TextSingleLine), elided)
        painter.end()


class KeyValueTable(QWidget):
    """Clean aligned two-column key/value metadata table with uniform typography."""

    def __init__(
        self,
        *,
        key_min_width: int = 132,
        theme: ThemeTokens = DARK_THEME,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._key_min_width = key_min_width
        self._theme = theme
        self._rows: list[tuple[str, str]] = []
        self._row_specs: tuple[tuple[str, str, bool], ...] = ()
        self.setObjectName("RomBuilderKVTable")
        self._grid = QGridLayout(self)
        self._grid.setContentsMargins(0, 0, 0, 0)
        self._grid.setHorizontalSpacing(14)
        self._grid.setVerticalSpacing(4)
        self._grid.setColumnStretch(1, 1)
        self.apply_theme(theme)

    def apply_theme(self, theme: ThemeTokens) -> None:
        self._theme = theme
        px = scaled_px(12)
        self.setStyleSheet(
            f"QWidget#RomBuilderKVTable QLabel[kv_kind='key'] {{"
            f" color: {theme.muted}; font-size: {px}px; background: transparent; border: none; }}"
            f"QWidget#RomBuilderKVTable QLabel[kv_kind='val'] {{"
            f" color: {theme.text}; font-size: {px}px; background: transparent; border: none; }}"
            f"QWidget#RomBuilderKVTable QLabel[kv_kind='mono'] {{"
            f" color: {theme.text}; font-family: {MONO_CSS}; font-size: {px}px;"
            " background: transparent; border: none; }"
        )

    def clear(self) -> None:
        self._rows.clear()
        self._row_specs = ()
        while self._grid.count():
            item = self._grid.takeAt(0)
            if item is None:
                continue
            w = item.widget()
            if w is not None:
                w.hide()
                w.setParent(None)
                w.deleteLater()

    def set_rows(self, rows: Sequence[tuple[str, str, bool]]) -> None:
        """Populate table from ``(key, value, is_mono)`` tuples."""
        normalized = tuple((k, v, bool(is_mono)) for k, v, is_mono in rows if v)
        if normalized == self._row_specs:
            return
        self.clear()
        self._row_specs = normalized
        for idx, (key, value, is_mono) in enumerate(normalized):
            self._rows.append((key, value))
            k_lbl = QLabel(key, self)
            k_lbl.setProperty("kv_kind", "key")
            k_lbl.setMinimumWidth(scaled_px(self._key_min_width))
            k_lbl.setAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignTop)

            v_lbl = QLabel(value, self)
            v_lbl.setProperty("kv_kind", "mono" if is_mono else "val")
            v_lbl.setWordWrap(True)
            v_lbl.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
            v_lbl.setAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignTop)

            self._grid.addWidget(k_lbl, idx, 0)
            self._grid.addWidget(v_lbl, idx, 1)
            k_lbl.ensurePolished()
            v_lbl.ensurePolished()
            if not self.isHidden():
                k_lbl.show()
                v_lbl.show()
        self._grid.invalidate()
        self._grid.activate()
        self.updateGeometry()

    def text(self) -> str:
        """Return plain ``Key: Value`` lines for diagnostics and automated tests."""
        return "\n".join(f"{k}: {v}" for k, v in self._rows)


class HatchedSwatch(QWidget):
    """Tiny hatched legend swatch matching ``StackedWindowBar`` excluded ranges."""

    def __init__(self, theme: ThemeTokens = DARK_THEME, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._theme = theme
        sz = scaled_px(11)
        self.setFixedSize(sz, sz)

    def set_theme(self, theme: ThemeTokens) -> None:
        self._theme = theme
        self.update()

    def paintEvent(self, _event: QPaintEvent) -> None:
        painter = QPainter(self)
        rect = QRectF(self.rect()).adjusted(0.5, 0.5, -0.5, -0.5)
        painter.fillRect(rect, QColor(self._theme.thin))
        hatch = QColor(self._theme.muted)
        hatch.setAlpha(175 if self._theme.is_dark else 155)
        painter.fillRect(rect, QBrush(hatch, Qt.BrushStyle.BDiagPattern))
        painter.setPen(QPen(QColor(self._theme.line), 1.0))
        painter.drawRect(rect)
        painter.end()


class CalloutBanner(QFrame):
    """Clean borderless tinted callout with SVG status icon and 3px left accent strip."""

    def __init__(  # noqa: PLR0913
        self,
        severity: CalloutSeverity = "info",
        *,
        title: str = "",
        body: str = "",
        theme: ThemeTokens = DARK_THEME,
        compact: bool = False,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._severity: CalloutSeverity = severity
        self._theme = theme
        self._compact = compact
        self.setObjectName("RomBuilderCallout")
        self.setFrameShape(QFrame.Shape.NoFrame)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Minimum)

        lay = QHBoxLayout(self)
        pad_v = 6 if compact else 8
        lay.setContentsMargins(10, pad_v, 10, pad_v)
        lay.setSpacing(8)

        self.icon_label = QLabel(self)
        self.icon_label.setAlignment(Qt.AlignmentFlag.AlignTop | Qt.AlignmentFlag.AlignHCenter)
        self.icon_label.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        lay.addWidget(self.icon_label, 0, Qt.AlignmentFlag.AlignTop)

        text_col = QVBoxLayout()
        text_col.setContentsMargins(0, 0, 0, 0)
        text_col.setSpacing(2)

        self.title_label = QLabel(title, self)
        self.title_label.setWordWrap(True)
        self.title_label.setVisible(bool(title))
        text_col.addWidget(self.title_label)

        self.body_label = QLabel(body, self)
        self.body_label.setWordWrap(True)
        self.body_label.setMinimumWidth(0)
        self.body_label.setVisible(bool(body))
        text_col.addWidget(self.body_label)
        lay.addLayout(text_col, 1)

        self.apply_theme(theme)

    def text(self) -> str:
        """Return visible banner text (title + body) for diagnostics and tests."""
        t = self.title_label.text().strip()
        b = self.body_label.text().strip()
        if t and b:
            return f"{t}\n{b}"
        return b or t

    def setText(self, text: str) -> None:
        self.body_label.setText(text)
        self.body_label.setVisible(bool(text))

    def set_content(
        self,
        body: str,
        *,
        title: str = "",
        severity: CalloutSeverity | None = None,
    ) -> None:
        if severity is not None:
            self._severity = severity
        self.title_label.setText(title)
        self.title_label.setVisible(bool(title))
        self.body_label.setText(body)
        self.body_label.setVisible(bool(body))
        self.apply_theme(self._theme)

    def set_severity(self, severity: CalloutSeverity) -> None:
        self._severity = severity
        self.apply_theme(self._theme)

    def apply_theme(self, theme: ThemeTokens) -> None:
        self._theme = theme
        accent = severity_color(theme, self._severity)
        bg = rgba_tint(accent, 0.09 if theme.is_dark else 0.07)
        obj = self.objectName() or "RomBuilderCallout"
        self.setStyleSheet(
            f"QFrame#{obj} {{ background-color: {bg}; border: none; "
            f"border-left: 3px solid {accent}; border-radius: 3px; }}"
        )
        icon_sz = scaled_px(15 if self._compact else 17)
        self.icon_label.setPixmap(render_status_pixmap(self._severity, accent, size=icon_sz))
        self.title_label.setStyleSheet(
            f"QLabel {{ color: {accent}; font-weight: 700; font-size: 11px; "
            "background: transparent; border: none; }"
        )
        body_color = (
            theme.text
            if self._severity in {"info", "ok", "muted"}
            else (theme.text if self.title_label.isVisible() else accent)
        )
        self.body_label.setStyleSheet(
            f"QLabel {{ color: {body_color}; font-size: 11px; "
            "background: transparent; border: none; }"
        )


class WizardStepHeader(QWidget):
    """Compact horizontal multi-step wizard stepper with clickable completed steps."""

    step_clicked = Signal(int)

    def __init__(
        self,
        steps: Sequence[tuple[str, str]],
        *,
        theme: ThemeTokens = DARK_THEME,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._theme = theme
        self._steps = tuple(steps)
        self._current = 0
        self._max_reachable = 0
        self._interactive = True
        self._buttons: list[QPushButton] = []
        self._connectors: list[QFrame] = []
        self.setObjectName("RomBuilderWizardStepper")
        set_ui_id(self, "dialog.rom_builder.stepper")

        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 4)
        root.setSpacing(6)

        row = QHBoxLayout()
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(8)
        for idx, (step_id, label) in enumerate(self._steps):
            btn = QPushButton(f"{idx + 1}. {label}".replace("&", "&&"), self)
            btn.setAutoDefault(False)
            btn.setDefault(False)
            btn.setFlat(True)
            btn.setCursor(Qt.CursorShape.PointingHandCursor)
            btn.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
            set_ui_id(btn, f"dialog.rom_builder.step.{step_id}")
            btn.clicked.connect(lambda _c=False, i=idx: self._on_btn_clicked(i))
            self._buttons.append(btn)
            row.addWidget(btn)
            if idx + 1 < len(self._steps):
                line = QFrame(self)
                line.setFrameShape(QFrame.Shape.HLine)
                line.setFixedHeight(1)
                self._connectors.append(line)
                row.addWidget(line, 1)
        root.addLayout(row)

        self._bottom_rule = QFrame(self)
        self._bottom_rule.setFrameShape(QFrame.Shape.HLine)
        self._bottom_rule.setFixedHeight(1)
        root.addWidget(self._bottom_rule)

        self.set_state(0, max_reachable=0, interactive=True)

    def _on_btn_clicked(self, idx: int) -> None:
        if self._interactive and idx <= self._max_reachable and idx != self._current:
            self.step_clicked.emit(idx)

    def set_state(self, current: int, *, max_reachable: int, interactive: bool = True) -> None:
        self._current = max(0, min(len(self._steps) - 1, current))
        self._max_reachable = max(self._current, min(len(self._steps) - 1, max_reachable))
        self._interactive = bool(interactive)
        self._apply_styles()

    def set_theme(self, theme: ThemeTokens) -> None:
        self._theme = theme
        self._apply_styles()

    def _apply_styles(self) -> None:
        t = self._theme
        for idx, ((_sid, label), btn) in enumerate(zip(self._steps, self._buttons, strict=True)):
            is_cur = idx == self._current
            is_done = idx < self._current
            can_click = self._interactive and idx <= self._max_reachable and not is_cur
            btn.setEnabled(is_cur or can_click)
            btn.setCursor(
                Qt.CursorShape.PointingHandCursor if can_click else Qt.CursorShape.ArrowCursor
            )
            btn.setText(f"{idx + 1}. {label}".replace("&", "&&"))
            if is_done:
                btn.setIcon(render_status_pixmap("ok", t.green, size=14))
                btn.setIconSize(QSize(scaled_px(14), scaled_px(14)))
            else:
                btn.setIcon(QPixmap())

            if is_cur:
                bg = rgba_tint(t.cyan, 0.14 if t.is_dark else 0.12)
                bd = rgba_tint(t.cyan, 0.36 if t.is_dark else 0.32)
                btn.setStyleSheet(
                    f"QPushButton {{ color: {t.text}; background-color: {bg}; "
                    f"border: 1px solid {bd}; border-radius: 4px; padding: 3px 11px; "
                    "min-height: 0px; font-size: 11px; font-weight: 700; }"
                )
            elif is_done:
                hover_bg = rgba_tint(t.text, 0.08 if t.is_dark else 0.06)
                btn.setStyleSheet(
                    f"QPushButton {{ color: {t.soft}; background: transparent; border: none; "
                    "border-radius: 4px; padding: 3px 9px; min-height: 0px; "
                    "font-size: 11px; font-weight: 600; }"
                    f"QPushButton:hover {{ background-color: {hover_bg}; color: {t.text}; }}"
                )
            elif can_click:
                hover_bg = rgba_tint(t.text, 0.08 if t.is_dark else 0.06)
                btn.setStyleSheet(
                    f"QPushButton {{ color: {t.soft}; background: transparent; border: none; "
                    "border-radius: 4px; padding: 3px 9px; min-height: 0px; font-size: 11px; }"
                    f"QPushButton:hover {{ background-color: {hover_bg}; color: {t.text}; }}"
                )
            else:
                btn.setStyleSheet(
                    f"QPushButton {{ color: {t.muted}; background: transparent; border: none; "
                    "border-radius: 4px; padding: 3px 9px; min-height: 0px; font-size: 11px; }"
                )

        for idx, line in enumerate(self._connectors):
            color = t.green if idx < self._current else t.thin
            line.setStyleSheet(f"background-color: {color}; border: none;")
        self._bottom_rule.setStyleSheet(f"background-color: {t.thin}; border: none;")
