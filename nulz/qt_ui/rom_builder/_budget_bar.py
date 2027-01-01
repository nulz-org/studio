"""CPU-raster QPainter StackedWindowBar for Flash and RAM memory windows."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

from nulz_studio_sdk.rom_builder import ExcludedAddressRange, MemoryAllocationSpan
from PySide6.QtCore import QEvent, QPointF, QRectF, QSize, Qt
from PySide6.QtGui import QBrush, QColor, QFont, QHelpEvent, QPainter, QPaintEvent, QPen
from PySide6.QtWidgets import QSizePolicy, QToolTip, QWidget

from nulz.qt_ui.theme import DARK_THEME, ThemeTokens, scaled_px

if TYPE_CHECKING:
    from collections.abc import Mapping

    from nulz_studio_sdk.rom_builder import MemoryWindowSpec

_TRACE_COLOR_ORDER: tuple[str, ...] = (
    "trace_blue",
    "trace_cyan",
    "trace_green",
    "trace_violet",
    "trace_orange",
    "trace_yellow",
)


def format_bytes(count: int) -> str:
    n = max(0, int(count))
    if n >= 1024 and n % 1024 == 0:
        return f"{n // 1024} KiB ({n:,} B)"
    if n >= 4096:
        return f"{n / 1024.0:.1f} KiB ({n:,} B)"
    return f"{n:,} B"


def format_bytes_compact(count: int) -> str:
    n = max(0, int(count))
    if n >= 1024 and n % 1024 == 0:
        return f"{n // 1024} KiB"
    if n >= 4096:
        return f"{n / 1024.0:.1f} KiB"
    return f"{n:,} B"


def is_dynamic_ram_pool_span(span: MemoryAllocationSpan, space: str) -> bool:
    if space != "ram":
        return False
    return "pool" in span.kind.strip().lower()


def assign_feature_colors(
    feature_ids: list[str],
    theme: ThemeTokens,
) -> dict[str, QColor]:
    palette = [QColor(getattr(theme, attr)) for attr in _TRACE_COLOR_ORDER]
    return {fid: palette[idx % len(palette)] for idx, fid in enumerate(feature_ids)}


def _contrast_text_color(bg: QColor) -> QColor:
    luminance = 0.299 * bg.red() + 0.587 * bg.green() + 0.114 * bg.blue()
    return QColor("#101214") if luminance >= 150.0 else QColor("#F5F7FA")


def window_summary_tooltip(
    window: MemoryWindowSpec,
    allocations: tuple[MemoryAllocationSpan, ...],
) -> str:
    used = sum(a.size for a in allocations)
    free = max(0, window.usable_bytes - used)
    lines = [
        f"{window.display_label} (0x{window.start:06X}..0x{window.end:06X})",
        (
            f"Usable: {format_bytes(window.usable_bytes)} | "
            f"Used: {format_bytes(used)} | Free: {format_bytes(free)}"
        ),
    ]
    if window.in_cal_region:
        lines.append("Cal Region: Full Write Only (calibration-only block writes blocked).")
    if not window.audited:
        space_label = "RAM" if window.space == "ram" else "Flash"
        lines.append(f"Unaudited {space_label} window: verify address safety before flashing.")
    if window.excluded_ranges:
        lines.append("Excluded ranges:")
        for ex in window.excluded_ranges:
            reason_suffix = f" - {ex.reason}" if ex.reason else ""
            lines.append(f"  0x{ex.start:06X}..0x{ex.end:06X} ({ex.size:,} B){reason_suffix}")
    if allocations:
        lines.append("Allocations:")
        for alloc in allocations:
            grp = f" [atomic: {alloc.atomic_group}]" if alloc.atomic_group else ""
            lines.append(
                f"  {alloc.display_label} ({alloc.kind}): "
                f"0x{alloc.start:06X}..0x{alloc.end:06X} ({alloc.size:,} B){grp}"
            )
    if window.notes:
        lines.append(window.notes)
    return "\n".join(lines)


@dataclass(frozen=True)
class _BarSegment:
    x0: float
    x1: float
    kind: str  # "alloc" | "excluded" | "free"
    tooltip: str
    label: str = ""
    color: QColor | None = None
    is_pool: bool = False


class StackedWindowBar(QWidget):
    """Pure QPainter horizontal bar showing allocations, excluded ranges, and free gaps."""

    def __init__(  # noqa: PLR0913
        self,
        window: MemoryWindowSpec,
        *,
        allocations: tuple[MemoryAllocationSpan, ...] = (),
        feature_colors: Mapping[str, QColor] | None = None,
        theme: ThemeTokens = DARK_THEME,
        overflow: bool = False,
        fragmentation_blocked: bool = False,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._window = window
        self._allocations = tuple(sorted(allocations, key=lambda a: (a.start, a.end)))
        self._feature_colors: dict[str, QColor] = dict(feature_colors or {})
        self._theme = theme
        self._overflow = bool(overflow)
        self._fragmentation_blocked = bool(fragmentation_blocked)
        self._segments: list[_BarSegment] = []
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.setMouseTracking(True)
        self.setToolTip(window_summary_tooltip(self._window, self._allocations))

    @property
    def window_spec(self) -> MemoryWindowSpec:
        return self._window

    @property
    def allocations(self) -> tuple[MemoryAllocationSpan, ...]:
        return self._allocations

    def set_theme(self, theme: ThemeTokens, feature_colors: Mapping[str, QColor]) -> None:
        self._theme = theme
        self._feature_colors = dict(feature_colors)
        self.update()

    def sizeHint(self) -> QSize:
        return QSize(scaled_px(260), scaled_px(24))

    def minimumSizeHint(self) -> QSize:
        return QSize(scaled_px(120), scaled_px(22))

    def _compute_segments(self, inner: QRectF) -> list[_BarSegment]:
        win = self._window
        total = max(1, win.total_bytes)
        left = inner.left()
        width = max(1.0, inner.width())

        def _addr_x(addr: int) -> float:
            frac = max(0.0, min(1.0, (addr - win.start) / total))
            return left + frac * width

        occupied: list[tuple[int, int, ExcludedAddressRange | MemoryAllocationSpan]] = [
            (ex.start, ex.end, ex) for ex in win.excluded_ranges
        ]
        occupied.extend((alloc.start, alloc.end, alloc) for alloc in self._allocations)
        occupied.sort(key=lambda item: (item[0], item[1]))

        summary_tip = window_summary_tooltip(win, self._allocations)
        segments: list[_BarSegment] = []
        cursor = win.start
        for start, end, item in occupied:
            if start > cursor:
                gap = start - cursor
                segments.append(
                    _BarSegment(
                        x0=_addr_x(cursor),
                        x1=_addr_x(start),
                        kind="free",
                        tooltip=(
                            f"Free gap: 0x{cursor:06X}..0x{start:06X} ({gap:,} B)\n{summary_tip}"
                        ),
                    )
                )
            if isinstance(item, ExcludedAddressRange):
                ex_start = max(cursor, start)
                if end > ex_start:
                    reason_part = f"\nReason: {item.reason}" if item.reason else ""
                    segments.append(
                        _BarSegment(
                            x0=_addr_x(ex_start),
                            x1=_addr_x(end),
                            kind="excluded",
                            tooltip=(
                                f"Excluded range: 0x{start:06X}..0x{end:06X} "
                                f"({end - start:,} B){reason_part}"
                            ),
                        )
                    )
            else:
                color = self._feature_colors.get(item.feature_id, QColor(self._theme.cyan))
                is_pool = is_dynamic_ram_pool_span(item, win.space)
                grp = f"\nAtomic group: {item.atomic_group}" if item.atomic_group else ""
                pool_note = "\nDynamic RAM pool" if is_pool else ""
                segments.append(
                    _BarSegment(
                        x0=_addr_x(item.start),
                        x1=_addr_x(item.end),
                        kind="alloc",
                        label=item.display_label,
                        color=color,
                        is_pool=is_pool,
                        tooltip=(
                            f"{item.display_label} ({item.feature_id})\n"
                            f"Range: 0x{item.start:06X}..0x{item.end:06X} "
                            f"({item.size:,} B, {item.kind}){pool_note}{grp}"
                        ),
                    )
                )
            cursor = max(cursor, end)

        if cursor < win.end:
            gap = win.end - cursor
            segments.append(
                _BarSegment(
                    x0=_addr_x(cursor),
                    x1=_addr_x(win.end),
                    kind="free",
                    tooltip=(
                        f"Free gap: 0x{cursor:06X}..0x{win.end:06X} ({gap:,} B)\n{summary_tip}"
                    ),
                )
            )
        return segments

    def paintEvent(self, _event: QPaintEvent) -> None:
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, on=True)
        rect = QRectF(self.rect()).adjusted(0.5, 0.5, -0.5, -0.5)
        if rect.width() <= 2.0 or rect.height() <= 2.0:
            painter.end()
            return

        radius = 3.0
        track_bg = QColor(self._theme.raised if self._theme.is_dark else self._theme.panel_head)
        border_hex = self._theme.line
        painter.setPen(QPen(QColor(border_hex), 1.0))
        painter.setBrush(QBrush(track_bg))
        painter.drawRoundedRect(rect, radius, radius)

        inner = rect.adjusted(1.0, 1.0, -1.0, -1.0)
        self._segments = self._compute_segments(inner)
        painter.setClipRect(inner)
        self._paint_segments(painter, inner)

        painter.setClipping(False)
        painter.setPen(QPen(QColor(border_hex), 1.0))
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.drawRoundedRect(rect, radius, radius)
        painter.end()

    def _paint_segments(self, painter: QPainter, inner: QRectF) -> None:
        hatch_color = QColor(self._theme.muted)
        hatch_color.setAlpha(155 if self._theme.is_dark else 135)
        hatch_bg = QColor(self._theme.thin)
        sep_pen = QPen(QColor(self._theme.dialog_bg), 1.0)

        label_font = QFont(self.font())
        label_font.setPixelSize(max(9, scaled_px(10)))
        label_font.setBold(True)
        painter.setFont(label_font)

        for seg in self._segments:
            seg_w = max(0.0, seg.x1 - seg.x0)
            if seg_w <= 0.2:
                continue
            seg_rect = QRectF(seg.x0, inner.top(), max(2.0, seg_w), inner.height())
            if seg.kind == "excluded":
                painter.fillRect(seg_rect, hatch_bg)
                painter.fillRect(seg_rect, QBrush(hatch_color, Qt.BrushStyle.BDiagPattern))
                painter.setPen(QPen(QColor(self._theme.line), 1.0))
                painter.drawLine(
                    QPointF(seg_rect.left(), inner.top()),
                    QPointF(seg_rect.left(), inner.bottom()),
                )
                painter.drawLine(
                    QPointF(seg_rect.right(), inner.top()),
                    QPointF(seg_rect.right(), inner.bottom()),
                )
            elif seg.kind == "alloc" and seg.color is not None:
                painter.fillRect(seg_rect, seg.color)
                if seg.is_pool:
                    stripe = _contrast_text_color(seg.color)
                    stripe.setAlpha(60)
                    painter.fillRect(seg_rect, QBrush(stripe, Qt.BrushStyle.FDiagPattern))
                painter.setPen(sep_pen)
                painter.drawLine(
                    QPointF(seg_rect.right(), inner.top()),
                    QPointF(seg_rect.right(), inner.bottom()),
                )
                if seg_w >= scaled_px(44) and seg.label:
                    painter.setPen(_contrast_text_color(seg.color))
                    fm = painter.fontMetrics()
                    elided = fm.elidedText(
                        seg.label,
                        Qt.TextElideMode.ElideRight,
                        int(seg_w) - scaled_px(6),
                    )
                    painter.drawText(
                        seg_rect.adjusted(3.0, 0.0, -3.0, 0.0),
                        Qt.AlignmentFlag.AlignCenter,
                        elided,
                    )

    def event(self, event: QEvent) -> bool:
        if event.type() == QEvent.Type.ToolTip and isinstance(event, QHelpEvent):
            pos = event.pos()
            for seg in self._segments:
                if seg.x0 <= pos.x() <= seg.x1:
                    QToolTip.showText(event.globalPos(), seg.tooltip, self)
                    return True
            QToolTip.showText(event.globalPos(), self.toolTip(), self)
            return True
        return super().event(event)
