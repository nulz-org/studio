"""Unified per-window Flash and RAM budget visualizer panel."""

from __future__ import annotations

from typing import TYPE_CHECKING

from PySide6.QtGui import QColor
from PySide6.QtWidgets import QFrame, QHBoxLayout, QLabel, QVBoxLayout, QWidget

from nulz.qt_ui.rom_builder._budget_bar import (
    StackedWindowBar,
    assign_feature_colors,
    format_bytes,
    format_bytes_compact,
    is_dynamic_ram_pool_span,
)
from nulz.qt_ui.rom_builder._wizard_chrome import (
    CalloutBanner,
    HatchedSwatch,
    PillBadge,
    PillVariant,
    rgba_tint,
)
from nulz.qt_ui.theme import DARK_THEME, ThemeTokens, scaled_px
from nulz.qt_ui.ui_ids import set_ui_id

if TYPE_CHECKING:
    from collections.abc import Mapping

    from nulz_studio_sdk.rom_builder import (
        MemoryAllocationSpan,
        MemoryWindowSpec,
        ResourceBudgetSummary,
    )

__all__ = ["ResourceBudgetPanel", "StackedWindowBar"]


def _clear_layout(layout: QVBoxLayout) -> None:
    while layout.count():
        item = layout.takeAt(0)
        if item is None:
            continue
        w = item.widget()
        if w is not None:
            w.hide()
            w.setParent(None)
            w.deleteLater()
        else:
            sub = item.layout()
            if isinstance(sub, QVBoxLayout):
                _clear_layout(sub)


def _excluded_ranges_tooltip(window: MemoryWindowSpec) -> str:
    if not window.excluded_ranges:
        return "Reserved / excluded bytes inside this window (shown hatched in the bar)."
    lines = ["Excluded / reserved ranges (shown hatched in the bar):"]
    for ex in window.excluded_ranges:
        reason = f" - {ex.reason}" if ex.reason else ""
        lines.append(f"  0x{ex.start:06X}..0x{ex.end:06X} ({ex.size:,} B){reason}")
    return "\n".join(lines)


class _SpaceBudgetSection(QFrame):
    """Unified Flash or RAM section: summary header + per-window bars + banners."""

    def __init__(
        self,
        space: str,
        *,
        theme: ThemeTokens = DARK_THEME,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._space = space
        self._theme = theme
        self._status_variant: PillVariant = "neutral"
        self._bars: list[StackedWindowBar] = []
        self._swatches: list[tuple[QFrame, str]] = []
        self._hatched_swatches: list[HatchedSwatch] = []
        self._window_pills: list[PillBadge] = []
        self.setObjectName(f"RomBuilderBudgetSection_{space}")
        self.setFrameShape(QFrame.Shape.NoFrame)
        set_ui_id(self, f"dialog.rom_builder.budget.{space}")

        root = QVBoxLayout(self)
        root.setContentsMargins(10, 8, 10, 8)
        root.setSpacing(5)
        self._build_header(root)
        self._build_banners(root)
        self._build_body(root)
        self._apply_section_surface(theme)

    def _apply_section_surface(self, theme: ThemeTokens) -> None:
        bg = rgba_tint(theme.text, 0.03 if theme.is_dark else 0.025)
        self.setStyleSheet(
            f"QFrame#RomBuilderBudgetSection_{self._space} {{"
            f" background-color: {bg}; border: 1px solid {theme.thin}; border-radius: 5px; }}"
        )

    def _build_header(self, root: QVBoxLayout) -> None:
        header = QHBoxLayout()
        header.setSpacing(8)
        title_txt = "Flash Budget" if self._space == "flash" else "RAM Budget"
        self.title_label = QLabel(title_txt, self)
        title_font = self.title_label.font()
        title_font.setBold(True)
        self.title_label.setFont(title_font)

        self.status_badge = PillBadge("", variant="neutral", theme=self._theme, parent=self)
        self.status_badge.setVisible(False)
        set_ui_id(self.status_badge, f"dialog.rom_builder.budget.{self._space}.status")

        self.pool_badge = PillBadge("", variant="accent", theme=self._theme, parent=self)
        self.pool_badge.setVisible(False)
        if self._space == "ram":
            set_ui_id(self.pool_badge, "dialog.rom_builder.budget.ram.pool_badge")

        header.addWidget(self.title_label)
        header.addStretch(1)
        header.addWidget(self.pool_badge)
        header.addWidget(self.status_badge)
        root.addLayout(header)

        self.summary_label = QLabel("--", self)
        self.summary_label.setProperty("role", "mono")
        self.summary_label.setWordWrap(True)
        self.summary_label.setMinimumWidth(0)
        set_ui_id(self.summary_label, f"dialog.rom_builder.budget.{self._space}.summary")
        root.addWidget(self.summary_label)

    def _build_banners(self, root: QVBoxLayout) -> None:
        self.fragmentation_banner = CalloutBanner(
            "warn", theme=self._theme, compact=True, parent=self
        )
        self.fragmentation_banner.setVisible(False)
        set_ui_id(
            self.fragmentation_banner,
            f"dialog.rom_builder.budget.{self._space}.fragmentation_banner",
        )
        root.addWidget(self.fragmentation_banner)

        self.overflow_banner = CalloutBanner("error", theme=self._theme, compact=True, parent=self)
        self.overflow_banner.setVisible(False)
        set_ui_id(self.overflow_banner, f"dialog.rom_builder.budget.{self._space}.overflow_banner")
        root.addWidget(self.overflow_banner)

    def _build_body(self, root: QVBoxLayout) -> None:
        self._windows_host = QWidget(self)
        self._windows_layout = QVBoxLayout(self._windows_host)
        self._windows_layout.setContentsMargins(0, 0, 0, 0)
        self._windows_layout.setSpacing(6)
        root.addWidget(self._windows_host)

        self._legend_host = QWidget(self)
        self._legend_layout = QVBoxLayout(self._legend_host)
        self._legend_layout.setContentsMargins(0, 2, 0, 0)
        self._legend_layout.setSpacing(2)
        self._legend_host.setVisible(False)
        root.addWidget(self._legend_host)

        self.notes_label = QLabel("", self)
        self.notes_label.setProperty("role", "muted")
        self.notes_label.setWordWrap(True)
        self.notes_label.setVisible(False)
        root.addWidget(self.notes_label)

    @property
    def bars(self) -> tuple[StackedWindowBar, ...]:
        return tuple(self._bars)

    def _set_status(self, text: str, variant: PillVariant) -> None:
        self._status_variant = variant
        self.status_badge.setText(text)
        self.status_badge.set_variant(variant)
        self.status_badge.setVisible(bool(text))

    def set_theme(self, theme: ThemeTokens, feature_colors: Mapping[str, QColor]) -> None:
        self._theme = theme
        self._apply_section_surface(theme)
        self.fragmentation_banner.apply_theme(theme)
        self.overflow_banner.apply_theme(theme)
        self.status_badge.set_theme(theme)
        self.pool_badge.set_theme(theme)
        for pill in self._window_pills:
            pill.set_theme(theme)
        for swatch in self._hatched_swatches:
            swatch.set_theme(theme)
        for bar in self._bars:
            bar.set_theme(theme, feature_colors)
        for swatch_frame, fid in self._swatches:
            color = feature_colors.get(fid, QColor(theme.cyan))
            swatch_frame.setStyleSheet(
                f"background-color: {color.name()}; border-radius: 2px; border: none;"
            )

    def _build_window_chips_row(self, row: QWidget, window: MemoryWindowSpec) -> QHBoxLayout:
        chips_row = QHBoxLayout()
        chips_row.setSpacing(8)
        if not window.audited:
            chip_text = "Unaudited RAM" if window.space == "ram" else "Unaudited Flash"
            un_chip = PillBadge(chip_text, variant="warn", theme=self._theme, parent=row)
            un_chip.setToolTip(
                "This memory window has not been fully audited across all runtime paths."
            )
            set_ui_id(
                un_chip,
                f"dialog.rom_builder.budget.window.{window.window_id}.unaudited_chip",
            )
            self._window_pills.append(un_chip)
            chips_row.addWidget(un_chip)
        if window.excluded_bytes > 0:
            ex_tip = _excluded_ranges_tooltip(window)
            ex_wrap = QWidget(row)
            ex_lay = QHBoxLayout(ex_wrap)
            ex_lay.setContentsMargins(0, 0, 0, 0)
            ex_lay.setSpacing(5)
            swatch = HatchedSwatch(self._theme, ex_wrap)
            swatch.setToolTip(ex_tip)
            self._hatched_swatches.append(swatch)
            ex_lbl = QLabel(
                f"{format_bytes_compact(window.excluded_bytes)} excluded (reserved)",
                ex_wrap,
            )
            ex_lbl.setProperty("role", "muted")
            ex_lbl.setToolTip(ex_tip)
            ex_lay.addWidget(swatch)
            ex_lay.addWidget(ex_lbl)
            chips_row.addWidget(ex_wrap)
        chips_row.addStretch(1)
        return chips_row

    def _build_window_row(
        self,
        window: MemoryWindowSpec,
        allocs: tuple[MemoryAllocationSpan, ...],
        feature_colors: Mapping[str, QColor],
        *,
        overflow: bool,
        fragmentation_blocked: bool,
    ) -> QWidget:
        row = QWidget(self._windows_host)
        set_ui_id(row, f"dialog.rom_builder.budget.window.{window.window_id}")
        lay = QVBoxLayout(row)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(4)

        top = QHBoxLayout()
        top.setSpacing(6)
        name_lbl = QLabel(
            f"{window.display_label}  0x{window.start:06X}..0x{window.end:06X}",
            row,
        )
        name_lbl.setProperty("role", "mono")
        top.addWidget(name_lbl)
        top.addStretch(1)
        win_used = sum(a.size for a in allocs)
        usage_lbl = QLabel(
            f"{format_bytes_compact(win_used)} / {format_bytes_compact(window.usable_bytes)}",
            row,
        )
        usage_lbl.setProperty("role", "muted")
        top.addWidget(usage_lbl)
        lay.addLayout(top)

        if not window.audited or window.excluded_bytes > 0:
            lay.addLayout(self._build_window_chips_row(row, window))

        bar = StackedWindowBar(
            window,
            allocations=allocs,
            feature_colors=feature_colors,
            theme=self._theme,
            overflow=overflow,
            fragmentation_blocked=fragmentation_blocked,
            parent=row,
        )
        set_ui_id(bar, f"dialog.rom_builder.budget.window.{window.window_id}.bar")
        self._bars.append(bar)
        lay.addWidget(bar)
        return row

    def _populate_legend(
        self,
        allocations: tuple[MemoryAllocationSpan, ...],
        feature_colors: Mapping[str, QColor],
        feature_labels: Mapping[str, str],
    ) -> None:
        _clear_layout(self._legend_layout)
        self._swatches.clear()
        if not allocations:
            self._legend_host.setVisible(False)
            return

        totals: dict[str, int] = {}
        order: list[str] = []
        for alloc in allocations:
            if alloc.feature_id not in totals:
                order.append(alloc.feature_id)
                totals[alloc.feature_id] = 0
            totals[alloc.feature_id] += alloc.size

        for fid in order:
            row_w = QWidget(self._legend_host)
            row_l = QHBoxLayout(row_w)
            row_l.setContentsMargins(0, 0, 0, 0)
            row_l.setSpacing(6)
            swatch = QFrame(row_w)
            swatch.setFixedSize(scaled_px(10), scaled_px(10))
            color = feature_colors.get(fid, QColor(self._theme.cyan))
            swatch.setStyleSheet(
                f"background-color: {color.name()}; border-radius: 2px; border: none;"
            )
            self._swatches.append((swatch, fid))
            name_lbl = QLabel(feature_labels.get(fid, fid), row_w)
            name_lbl.setProperty("role", "muted")
            size_lbl = QLabel(format_bytes_compact(totals[fid]), row_w)
            size_lbl.setProperty("role", "mono")
            row_l.addWidget(swatch)
            row_l.addWidget(name_lbl)
            row_l.addStretch(1)
            row_l.addWidget(size_lbl)
            self._legend_layout.addWidget(row_w)
        self._legend_host.setVisible(True)

    def render_windows_preview(
        self,
        windows: tuple[MemoryWindowSpec, ...],
        feature_colors: Mapping[str, QColor],
    ) -> None:
        self._bars.clear()
        self._hatched_swatches.clear()
        self._window_pills.clear()
        _clear_layout(self._windows_layout)
        _clear_layout(self._legend_layout)
        self._swatches.clear()
        self._legend_host.setVisible(False)
        self.fragmentation_banner.setVisible(False)
        self.overflow_banner.setVisible(False)
        self.pool_badge.setVisible(False)
        self.notes_label.setVisible(False)
        if not windows:
            self.setVisible(False)
            return
        self.setVisible(True)
        total = sum(w.usable_bytes for w in windows)
        self.summary_label.setText(f"0 B / {format_bytes_compact(total)} (0.0%)")
        self._set_status("Idle", "neutral")
        for win in windows:
            row = self._build_window_row(
                win,
                (),
                feature_colors,
                overflow=False,
                fragmentation_blocked=False,
            )
            self._windows_layout.addWidget(row)

    def render_budget(
        self,
        budget: ResourceBudgetSummary | None,
        fallback_windows: tuple[MemoryWindowSpec, ...],
        feature_colors: Mapping[str, QColor],
        feature_labels: Mapping[str, str],
        *,
        overflow_detail: str = "",
    ) -> None:
        if budget is None:
            self.render_windows_preview(fallback_windows, feature_colors)
            return
        self._bars.clear()
        self._hatched_swatches.clear()
        self._window_pills.clear()
        _clear_layout(self._windows_layout)
        windows = budget.windows or fallback_windows
        self.setVisible(bool(windows) or budget.total_bytes > 0 or not budget.fits)

        pct = (100.0 * budget.used_bytes / budget.total_bytes) if budget.total_bytes > 0 else 0.0
        self.summary_label.setText(
            f"{format_bytes_compact(budget.used_bytes)} / "
            f"{format_bytes_compact(budget.total_bytes)} ({pct:.1f}%) \u00b7 "
            f"{format_bytes_compact(budget.free_bytes)} free"
        )
        self._render_pool_badge(budget)
        notes_in_banner = self._render_status_and_banners(budget, overflow_detail=overflow_detail)

        for win in windows:
            allocs = budget.allocations_for_window(win.window_id)
            row = self._build_window_row(
                win,
                allocs,
                feature_colors,
                overflow=(not budget.fits and not budget.fragmentation_blocked),
                fragmentation_blocked=budget.fragmentation_blocked,
            )
            self._windows_layout.addWidget(row)

        self._populate_legend(budget.allocations, feature_colors, feature_labels)
        if budget.notes and not notes_in_banner:
            self.notes_label.setText(budget.notes)
            self.notes_label.setVisible(True)
        else:
            self.notes_label.setVisible(False)

    def _render_pool_badge(self, budget: ResourceBudgetSummary) -> None:
        pool_spans = [a for a in budget.allocations if is_dynamic_ram_pool_span(a, self._space)]
        if not pool_spans:
            self.pool_badge.setVisible(False)
            return
        pool_total = sum(a.size for a in pool_spans)
        pool_name = pool_spans[0].display_label if len(pool_spans) == 1 else "RAM Pool"
        self.pool_badge.setText(f"{pool_name}: {format_bytes_compact(pool_total)}")
        self.pool_badge.setToolTip(f"Dynamic RAM pool allocation: {format_bytes(pool_total)}")
        self.pool_badge.setVisible(True)

    def _render_status_and_banners(
        self,
        budget: ResourceBudgetSummary,
        *,
        overflow_detail: str = "",
    ) -> bool:
        """Update status pill and failure banners; return True if ``budget.notes`` was embedded."""
        if budget.fragmentation_blocked:
            self._set_status("Fragmentation Blocked", "error")
            has_structured_gap = bool(
                budget.unplaced_unit_label
                or budget.unplaced_unit_bytes > 0
                or budget.largest_free_gap_bytes > 0
            )
            detail = budget.notes.strip() or overflow_detail.strip()
            if has_structured_gap:
                unit_lbl = budget.unplaced_unit_label or "contiguous block"
                unit_req = (
                    f"{budget.unplaced_unit_bytes:,} B"
                    if budget.unplaced_unit_bytes > 0
                    else "a contiguous span"
                )
                gap_txt = f"{budget.largest_free_gap_bytes:,} B"
                frag_body = (
                    f"{unit_lbl} requires {unit_req} contiguous bytes "
                    f"(largest contiguous free gap: {gap_txt}; "
                    f"total free: {budget.free_bytes:,} B)."
                )
                used_notes = False
            else:
                frag_body = detail or (
                    f"{self.title_label.text()} is fragmented and cannot place a contiguous block."
                )
                used_notes = bool(budget.notes.strip())
            self.fragmentation_banner.set_content(
                frag_body,
                title="Fragmentation Blocked",
                severity="warn",
            )
            self.fragmentation_banner.setVisible(True)
            self.overflow_banner.setVisible(False)
            return used_notes
        if not budget.fits:
            over_txt = (
                f"+{budget.overflow_bytes:,} B" if budget.overflow_bytes > 0 else "exceeds capacity"
            )
            self._set_status(f"Overflow {over_txt}", "error")
            self.fragmentation_banner.setVisible(False)
            detail = budget.notes.strip() or overflow_detail.strip()
            if budget.overflow_bytes > 0:
                unit_note = (
                    f" ({budget.unplaced_unit_label}: {budget.unplaced_unit_bytes:,} B)"
                    if budget.unplaced_unit_label and budget.unplaced_unit_bytes > 0
                    else ""
                )
                headline = (
                    f"{self.title_label.text()} exceeded by {budget.overflow_bytes:,} B{unit_note}."
                )
                body = (
                    f"{headline}\n{detail}"
                    if (detail and detail.lower() != headline.lower())
                    else headline
                )
            else:
                body = detail or f"{self.title_label.text()} capacity exceeded."
            self.overflow_banner.set_content(
                body,
                title="Capacity Exceeded",
                severity="error",
            )
            self.overflow_banner.setVisible(True)
            return bool(budget.notes.strip())
        self._set_status("Fits", "ok")
        self.fragmentation_banner.setVisible(False)
        self.overflow_banner.setVisible(False)
        return False


class ResourceBudgetPanel(QWidget):
    """Unified Flash + RAM per-window budget panel rendered identically across all layouts."""

    def __init__(
        self,
        *,
        theme: ThemeTokens = DARK_THEME,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._theme = theme
        self._feature_order: list[str] = []
        self._feature_colors: dict[str, QColor] = {}
        self._feature_labels: dict[str, str] = {}
        self._flash_windows: tuple[MemoryWindowSpec, ...] = ()
        self._ram_windows: tuple[MemoryWindowSpec, ...] = ()
        self.setObjectName("RomBuilderBudgetPanel")
        set_ui_id(self, "dialog.rom_builder.budget")

        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(8)

        self.empty_label = QLabel(
            "Select a supported .bin ROM image to inspect Flash and RAM windows.",
            self,
        )
        self.empty_label.setProperty("role", "muted")
        self.empty_label.setWordWrap(True)
        root.addWidget(self.empty_label)

        self.flash_section = _SpaceBudgetSection("flash", theme=theme, parent=self)
        self.ram_section = _SpaceBudgetSection("ram", theme=theme, parent=self)
        self.flash_section.setVisible(False)
        self.ram_section.setVisible(False)
        root.addWidget(self.flash_section)
        root.addWidget(self.ram_section)
        root.addStretch(1)

    @property
    def flash_bars(self) -> tuple[StackedWindowBar, ...]:
        return self.flash_section.bars

    @property
    def ram_bars(self) -> tuple[StackedWindowBar, ...]:
        return self.ram_section.bars

    def clear(self) -> None:
        self._feature_order.clear()
        self._feature_colors.clear()
        self._feature_labels.clear()
        self._flash_windows = ()
        self._ram_windows = ()
        self.flash_section.setVisible(False)
        self.ram_section.setVisible(False)
        self.empty_label.setVisible(True)

    def _refresh_feature_colors(
        self,
        extra_feature_ids: list[str] | None = None,
    ) -> None:
        for fid in extra_feature_ids or ():
            if fid not in self._feature_order:
                self._feature_order.append(fid)
        self._feature_colors = assign_feature_colors(self._feature_order, self._theme)

    def set_inspection_windows(
        self,
        flash_windows: tuple[MemoryWindowSpec, ...],
        ram_windows: tuple[MemoryWindowSpec, ...],
        *,
        feature_labels: Mapping[str, str] | None = None,
    ) -> None:
        self._flash_windows = tuple(flash_windows)
        self._ram_windows = tuple(ram_windows)
        self._feature_labels = dict(feature_labels or {})
        self._feature_order = list(self._feature_labels.keys())
        self._refresh_feature_colors()
        has_any = bool(self._flash_windows or self._ram_windows)
        self.empty_label.setVisible(not has_any)
        self.flash_section.render_windows_preview(self._flash_windows, self._feature_colors)
        self.ram_section.render_windows_preview(self._ram_windows, self._feature_colors)

    def set_budgets(
        self,
        flash_budget: ResourceBudgetSummary | None,
        ram_budget: ResourceBudgetSummary | None,
        *,
        feature_labels: Mapping[str, str] | None = None,
        flash_overflow_detail: str = "",
        ram_overflow_detail: str = "",
    ) -> None:
        if feature_labels is not None:
            self._feature_labels = dict(feature_labels)
        extra_ids: list[str] = list(self._feature_labels.keys())
        for bud in (flash_budget, ram_budget):
            if bud is not None:
                extra_ids.extend(a.feature_id for a in bud.allocations)
        self._refresh_feature_colors(extra_ids)
        has_any = bool(
            flash_budget is not None
            or ram_budget is not None
            or self._flash_windows
            or self._ram_windows
        )
        self.empty_label.setVisible(not has_any)
        self.flash_section.render_budget(
            flash_budget,
            self._flash_windows,
            self._feature_colors,
            self._feature_labels,
            overflow_detail=flash_overflow_detail,
        )
        self.ram_section.render_budget(
            ram_budget,
            self._ram_windows,
            self._feature_colors,
            self._feature_labels,
            overflow_detail=ram_overflow_detail,
        )

    def set_theme(self, theme: ThemeTokens) -> None:
        self._theme = theme
        self._refresh_feature_colors()
        self.flash_section.set_theme(theme, self._feature_colors)
        self.ram_section.set_theme(theme, self._feature_colors)
