"""ROM Diff Summary dialog with search, sorting, axis diff info, and Copy From Compare."""

from __future__ import annotations

import math
from typing import TYPE_CHECKING, Literal

from PySide6.QtCore import QModelIndex, QPersistentModelIndex, QRectF, QSize, Qt
from PySide6.QtGui import QBrush, QColor, QFont, QFontMetrics, QIcon, QPainter, QPalette, QPen
from PySide6.QtWidgets import (
    QApplication,
    QComboBox,
    QDialog,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPushButton,
    QSizePolicy,
    QStyle,
    QStyledItemDelegate,
    QStyleOptionViewItem,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from nulz.qt_ui.rom.compare_ui import (
    COMPARE_FALLBACK_SYMBOL,
    format_feature_compare_summary,
    format_feature_compare_tooltip,
)
from nulz.qt_ui.rom.heatmap import rom_mono_font
from nulz.qt_ui.theme import scaled_px, theme_tokens
from nulz.qt_ui.ui_ids import set_ui_ids
from nulz.rom.manager import copy_table_from_compare
from nulz.rom.ops import (
    FeatureCompareSummary,
    TableDiffSummary,
    compare_table_availability,
    compare_table_status,
    compute_diff_summary,
    compute_feature_compare_summary,
    format_delta_value,
)

if TYPE_CHECKING:
    from collections.abc import Callable

    from nulz.rom.engine import RomSession


DIFF_TAG_ROLE = Qt.ItemDataRole.UserRole + 1


class _DiffTableNameDelegate(QStyledItemDelegate):
    """Paints a right-aligned compare-baseline pill without eliding it behind long table names."""

    @staticmethod
    def _tag_font() -> QFont:
        return rom_mono_font(max(9, scaled_px(10)), bold=True)

    @classmethod
    def _extract_tag(cls, index: QModelIndex | QPersistentModelIndex) -> str | None:
        raw = index.data(DIFF_TAG_ROLE)
        if isinstance(raw, str) and raw:
            return raw
        return None

    @classmethod
    def _pill_width(cls, tag_text: str) -> int:
        fm = QFontMetrics(cls._tag_font())
        return max(18, fm.horizontalAdvance(tag_text) + scaled_px(8))

    def sizeHint(
        self,
        option: QStyleOptionViewItem,
        index: QModelIndex | QPersistentModelIndex,
    ) -> QSize:
        size = super().sizeHint(option, index)
        tag = self._extract_tag(index)
        if tag is None:
            return size
        return QSize(size.width() + self._pill_width(tag) + 10, size.height())

    def paint(
        self,
        painter: QPainter,
        option: QStyleOptionViewItem,
        index: QModelIndex | QPersistentModelIndex,
    ) -> None:
        tag = self._extract_tag(index)
        if tag is None:
            super().paint(painter, option, index)
            return

        pill_w = self._pill_width(tag)
        if option.rect.width() < pill_w + 16:
            super().paint(painter, option, index)
            return

        pill_h = max(12.0, min(float(option.rect.height() - 4), float(scaled_px(16))))
        pill_right = float(option.rect.right() - 5)
        pill_left = pill_right - float(pill_w)
        pill_rect = QRectF(
            pill_left,
            float(option.rect.top()) + (float(option.rect.height()) - pill_h) * 0.5,
            float(pill_w),
            pill_h,
        )

        opt = QStyleOptionViewItem(option)
        self.initStyleOption(opt, index)
        style = opt.widget.style() if opt.widget is not None else QApplication.style()

        bg_opt = QStyleOptionViewItem(opt)
        bg_opt.text = ""
        bg_opt.icon = QIcon()
        bg_opt.features &= ~(
            QStyleOptionViewItem.ViewItemFeature.HasDisplay
            | QStyleOptionViewItem.ViewItemFeature.HasDecoration
        )
        style.drawControl(QStyle.ControlElement.CE_ItemViewItem, bg_opt, painter, opt.widget)

        text_right = int(pill_left) - 4
        if text_right > option.rect.left():
            text_opt = QStyleOptionViewItem(opt)
            text_opt.rect = option.rect.adjusted(0, 0, -(option.rect.right() - text_right), 0)
            text_opt.textElideMode = Qt.TextElideMode.ElideRight
            text_opt.state &= ~(QStyle.StateFlag.State_MouseOver | QStyle.StateFlag.State_HasFocus)
            text_opt.backgroundBrush = QBrush(Qt.BrushStyle.NoBrush)
            pal = QPalette(text_opt.palette)
            pal.setColor(QPalette.ColorRole.Highlight, QColor(0, 0, 0, 0))
            pal.setBrush(QPalette.ColorRole.Highlight, QBrush(Qt.BrushStyle.NoBrush))
            text_opt.palette = pal
            style.drawControl(QStyle.ControlElement.CE_ItemViewItem, text_opt, painter, opt.widget)

        is_dark = option.palette.window().color().lightness() < 128
        accent = QColor(theme_tokens("dark" if is_dark else "light").cyan)
        border_col = QColor(accent)
        border_col.setAlpha(155)
        painter.save()
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.setPen(QPen(border_col, 1.0))
        painter.drawRoundedRect(pill_rect, 2.5, 2.5)
        painter.setFont(self._tag_font())
        painter.setPen(accent)
        painter.drawText(pill_rect, Qt.AlignmentFlag.AlignCenter, tag)
        painter.restore()


class _SortableDiffItem(QTableWidgetItem):
    """Table item supporting numeric sorting without relying on formatted display strings."""

    def __init__(self, text: str, sort_key: float | str | None = None) -> None:
        super().__init__(text)
        self._sort_key: float | str | None = sort_key

    def __lt__(self, other: QTableWidgetItem) -> bool:
        if isinstance(other, _SortableDiffItem):
            a = self._sort_key
            b = other._sort_key
            if a is None and b is None:
                return False
            if a is None:
                return True
            if b is None:
                return False
            if isinstance(a, (int, float)) and isinstance(b, (int, float)):
                return float(a) < float(b)
            return str(a).casefold() < str(b).casefold()
        return super().__lt__(other)


def _format_changed_label(item: TableDiffSummary) -> str:
    base = f"{item.changed_cells} / {item.total_cells}"
    if not item.changed_axes:
        return base
    axes_txt = "/".join(a.upper() for a in item.changed_axes)
    return f"{base} (+{axes_txt})"


class RomDiffSummaryDialog(QDialog):
    """Table-by-table diff summary against Stock or Compare image with search, sort, and copy."""

    def __init__(
        self,
        session: RomSession,
        *,
        on_jump: Callable[[str], None] | None = None,
        on_changed: Callable[[], None] | None = None,
        on_copy_from_compare: Callable[[str], object] | None = None,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._session = session
        self._on_jump = on_jump
        self._on_changed = on_changed
        self._on_copy_from_compare = on_copy_from_compare
        self._rows: list[TableDiffSummary] = []
        self._all_rows: list[TableDiffSummary] = []
        self._summary_by_id: dict[str, TableDiffSummary] = {}
        self._unavailable_rows: list[tuple[str, str, str, str, str]] = []
        self._feature_cmp: FeatureCompareSummary | None = None

        self.setWindowTitle(f"ROM Diff Summary \u2014 {session.definition.rom_id.xmlid}")
        self.resize(860, 500)

        root = QVBoxLayout(self)
        root.addLayout(self._build_top_bar())
        self.feature_summary_label = QLabel("", self)
        self.feature_summary_label.setWordWrap(True)
        self.feature_summary_label.setSizePolicy(
            QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Minimum
        )
        self.feature_summary_label.setProperty("role", "warn-box")
        self.feature_summary_label.hide()
        root.addWidget(self.feature_summary_label)
        root.addLayout(self._build_filter_bar())
        self.table = self._build_diff_table()
        root.addWidget(self.table, 1)
        root.addLayout(self._build_action_bar(on_jump=on_jump))

        set_ui_ids(
            (
                (self, "dialog.rom_diff"),
                (self.against_combo, "dialog.rom_diff.against"),
                (self.feature_summary_label, "dialog.rom_diff.feature_summary"),
                (self.search_input, "dialog.rom_diff.search"),
                (self.summary_label, "dialog.rom_diff.summary"),
                (self.table, "dialog.rom_diff.table"),
                (self.jump_btn, "dialog.rom_diff.jump_btn"),
                (self.copy_from_compare_btn, "dialog.rom_diff.copy_from_compare_btn"),
                (self.revert_table_btn, "dialog.rom_diff.revert_table_btn"),
                (self.revert_all_btn, "dialog.rom_diff.revert_all_btn"),
            )
        )
        self.refresh()

    def _build_top_bar(self) -> QHBoxLayout:
        top = QHBoxLayout()
        top.addWidget(QLabel("Compare against:"))
        self.against_combo = QComboBox(self)
        self.against_combo.setSizeAdjustPolicy(
            QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon
        )
        self.against_combo.setMinimumContentsLength(14)
        self.against_combo.setMaximumWidth(360)
        self.against_combo.addItem("Original Loaded Image (Stock)", "stock")
        if self._session.has_compare:
            name = self._session.compare_label or (
                self._session.compare_path.name if self._session.compare_path else "Compare ROM"
            )
            self.against_combo.addItem(f"Compare ROM ({name})", "compare")
            self.against_combo.setCurrentIndex(1)
        self.against_combo.currentIndexChanged.connect(self.refresh)
        top.addWidget(self.against_combo, 1)
        top.addStretch(1)
        self.summary_label = QLabel("")
        self.summary_label.setProperty("role", "muted")
        top.addWidget(self.summary_label)
        return top

    def _build_filter_bar(self) -> QHBoxLayout:
        row = QHBoxLayout()
        self.search_input = QLineEdit(self)
        self.search_input.setPlaceholderText("Filter tables by name, category, or type...")
        self.search_input.setClearButtonEnabled(True)
        self.search_input.textChanged.connect(self._apply_filter_and_populate)
        row.addWidget(self.search_input, 1)
        return row

    def _build_diff_table(self) -> QTableWidget:
        table = QTableWidget(0, 7, self)
        table.setHorizontalHeaderLabels(
            ["Table", "Category", "Type", "Changed", "Min \u0394", "Max \u0394", "Mean \u0394"]
        )
        hdr = table.horizontalHeader()
        hdr.setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        for col in range(1, 7):
            hdr.setSectionResizeMode(col, QHeaderView.ResizeMode.ResizeToContents)
        table.verticalHeader().setVisible(False)
        table.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
        table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        table.setWordWrap(False)
        table.setTextElideMode(Qt.TextElideMode.ElideRight)
        self._name_delegate = _DiffTableNameDelegate(table)
        table.setItemDelegateForColumn(0, self._name_delegate)
        table.setSortingEnabled(True)
        table.sortByColumn(3, Qt.SortOrder.DescendingOrder)
        table.cellDoubleClicked.connect(self._jump_selected)
        table.currentCellChanged.connect(lambda *_a: self._sync_action_buttons())
        return table

    def _build_action_bar(self, *, on_jump: Callable[[str], None] | None) -> QHBoxLayout:
        actions = QHBoxLayout()
        self.jump_btn = QPushButton("Open Table", self)
        self.jump_btn.clicked.connect(self._jump_selected)
        self.jump_btn.setVisible(on_jump is not None)
        actions.addWidget(self.jump_btn)

        self.copy_from_compare_btn = QPushButton("Copy From Compare", self)
        self.copy_from_compare_btn.setToolTip(
            "Copy selected table values (and compatible axes) from the Compare ROM"
        )
        self.copy_from_compare_btn.clicked.connect(self._copy_selected_from_compare)
        actions.addWidget(self.copy_from_compare_btn)

        self.revert_table_btn = QPushButton("Revert Table to Stock", self)
        self.revert_table_btn.clicked.connect(self._revert_selected)
        actions.addWidget(self.revert_table_btn)

        self.revert_all_btn = QPushButton("Revert All to Stock", self)
        self.revert_all_btn.clicked.connect(self._revert_all)
        actions.addWidget(self.revert_all_btn)

        actions.addStretch(1)
        close_btn = QPushButton("Close", self)
        close_btn.clicked.connect(self.accept)
        actions.addWidget(close_btn)
        return actions

    def _current_against(self) -> Literal["stock", "compare"]:
        return "compare" if self.against_combo.currentData() == "compare" else "stock"

    def refresh(self) -> None:
        against = self._current_against()
        self._all_rows = compute_diff_summary(self._session, against=against)
        self._summary_by_id = {item.table_id: item for item in self._all_rows}
        self._feature_cmp = (
            compute_feature_compare_summary(self._session) if against == "compare" else None
        )
        self._unavailable_rows = []
        if against == "compare" and self._feature_cmp is not None:
            for tid, tname, fid, reason in self._feature_cmp.unavailable_tables:
                if fid is None:
                    continue
                tbl = self._session.definition.table_by_id(tid)
                cat = tbl.category if tbl is not None else "General"
                ttype = tbl.type if tbl is not None else ""
                self._unavailable_rows.append((tid, tname, cat, ttype, reason))
        if self._feature_cmp is not None and self._feature_cmp.differs:
            self.feature_summary_label.setText(format_feature_compare_summary(self._feature_cmp))
            self.feature_summary_label.setToolTip(format_feature_compare_tooltip(self._feature_cmp))
            self.feature_summary_label.show()
        else:
            self.feature_summary_label.setText("")
            self.feature_summary_label.setToolTip("")
            self.feature_summary_label.hide()
        self._apply_filter_and_populate()

    def _apply_filter_and_populate(self) -> None:
        against = self._current_against()
        query = self.search_input.text().strip().lower()
        if query:
            visible = [
                item
                for item in self._all_rows
                if query in item.name.lower()
                or query in item.category.lower()
                or query in item.type.lower()
                or (item.via_base_fallback and query in "[vs stock] base")
            ]
            visible_unavail = [
                row
                for row in self._unavailable_rows
                if query in row[1].lower()
                or query in row[2].lower()
                or query in row[3].lower()
                or query in row[4].lower()
                or query in "n/a"
            ]
        else:
            visible = list(self._all_rows)
            visible_unavail = list(self._unavailable_rows)
        self._rows = visible

        was_sorting = self.table.isSortingEnabled()
        self.table.setSortingEnabled(False)
        self.table.setRowCount(len(visible) + len(visible_unavail))
        total_cells = 0
        for i, item in enumerate(visible):
            total_cells += item.changed_cells
            scaling = self._session.active_scaling(item.table_id)
            name_item = _SortableDiffItem(item.name, item.name)
            name_item.setData(Qt.ItemDataRole.UserRole, item.table_id)
            if item.via_base_fallback:
                name_item.setData(DIFF_TAG_ROLE, COMPARE_FALLBACK_SYMBOL)
                base_name = item.compare_table_name or item.compare_table_id or "Stock base"
                name_item.setToolTip(
                    f"Comparing against Stock base table '{base_name}' — "
                    "Copy From Compare resets this slot to stock base values"
                )
            self.table.setItem(i, 0, name_item)
            self.table.setItem(i, 1, _SortableDiffItem(item.category, item.category))
            self.table.setItem(i, 2, _SortableDiffItem(item.type, item.type))
            changed_sort = item.changed_cells * 10 + len(item.changed_axes)
            self.table.setItem(i, 3, _SortableDiffItem(_format_changed_label(item), changed_sort))
            for col_idx, delta_val in (
                (4, item.min_delta),
                (5, item.max_delta),
                (6, item.mean_delta),
            ):
                txt = format_delta_value(delta_val, scaling, mode="delta")
                skey = delta_val if (delta_val is not None and math.isfinite(delta_val)) else None
                self.table.setItem(i, col_idx, _SortableDiffItem(txt, skey))

        muted_fg = QColor("#8b949e")
        base_row = len(visible)
        for offset, (tid, tname, cat, ttype, reason) in enumerate(visible_unavail):
            row_idx = base_row + offset
            row_items = (
                _SortableDiffItem(tname, tname),
                _SortableDiffItem(cat, cat),
                _SortableDiffItem(ttype, ttype),
                _SortableDiffItem("N/A", -1),
                _SortableDiffItem("--", None),
                _SortableDiffItem("--", None),
                _SortableDiffItem("--", None),
            )
            row_items[0].setData(Qt.ItemDataRole.UserRole, tid)
            for col_idx, cell_item in enumerate(row_items):
                cell_item.setForeground(muted_fg)
                cell_item.setToolTip(reason)
                self.table.setItem(row_idx, col_idx, cell_item)

        self.table.setSortingEnabled(was_sorting)

        stock_mod_tables = sum(
            1 for cnt in self._session.modified_table_counts().values() if cnt > 0
        )
        mod_bytes = self._session.modified_byte_count()
        extra_bytes = (
            f" \u00b7 {mod_bytes} modified byte(s) (axes/raw)"
            if not self._all_rows and mod_bytes > 0 and against == "stock"
            else ""
        )
        na_sfx = f" \u00b7 {len(visible_unavail)} N/A" if visible_unavail else ""
        if query:
            self.summary_label.setText(
                f"{len(visible)} of {len(self._all_rows)} modified table(s) "
                f"\u00b7 {total_cells} cell(s){na_sfx}"
            )
        else:
            self.summary_label.setText(
                f"{len(self._all_rows)} modified table(s) \u00b7 "
                f"{total_cells} cell(s){extra_bytes}{na_sfx}"
            )
        self.revert_all_btn.setEnabled(stock_mod_tables > 0 or mod_bytes > 0)
        self.copy_from_compare_btn.setVisible(against == "compare" and self._session.has_compare)
        self._sync_action_buttons()

    def _selected_table_id(self) -> str | None:
        row = self.table.currentRow()
        if row < 0:
            return None
        name_item = self.table.item(row, 0)
        if name_item is not None:
            tid = name_item.data(Qt.ItemDataRole.UserRole)
            if isinstance(tid, str) and tid:
                return tid
        return None

    def _sync_action_buttons(self) -> None:
        tid = self._selected_table_id()
        item = self._summary_by_id.get(tid) if tid is not None else self._selected_summary()
        has_sel = tid is not None or item is not None
        eff_tid = tid if tid is not None else (item.table_id if item is not None else None)
        self.jump_btn.setEnabled(has_sel)
        is_tbl_mod = eff_tid is not None and self._session.is_table_modified(eff_tid)
        self.revert_table_btn.setEnabled(is_tbl_mod)
        if (
            item is not None
            and not is_tbl_mod
            and self._current_against() == "stock"
            and item.changed_cells == 0
            and bool(item.changed_axes)
        ):
            self.revert_table_btn.setToolTip(
                "Axis-only changes can be reverted in Axis Setup or via Revert All to Stock"
            )
        else:
            self.revert_table_btn.setToolTip("")
        can_copy = (
            eff_tid is not None
            and self._current_against() == "compare"
            and self._session.has_compare
            and self._can_copy_table(eff_tid)
        )
        self.copy_from_compare_btn.setEnabled(can_copy)
        if (
            eff_tid is not None
            and self._current_against() == "compare"
            and self._session.has_compare
        ):
            status = compare_table_status(self._session, eff_tid)
            if not status.available and status.reason:
                self.copy_from_compare_btn.setToolTip(f"Unavailable: {status.reason}")
            elif status.via_base_fallback:
                self.copy_from_compare_btn.setToolTip(
                    "Copy Stock base values from the Compare ROM to reset this table"
                )
            else:
                self.copy_from_compare_btn.setToolTip(
                    "Copy selected table values (and compatible axes) from the Compare ROM"
                )
        else:
            self.copy_from_compare_btn.setToolTip(
                "Copy selected table values (and compatible axes) from the Compare ROM"
            )

    def _can_copy_table(self, table_id: str) -> bool:
        avail, _reason = compare_table_availability(self._session, table_id)
        if not avail:
            return False
        try:
            tbl = self._session.table(table_id)
        except KeyError:
            return False
        if tbl.is_switch:
            return True
        if tbl.storage_type == "bloblist":
            return False
        return tbl.is_bitwise or self._session.active_scaling(tbl.id).is_writable

    def _selected_summary(self) -> TableDiffSummary | None:
        row = self.table.currentRow()
        if row < 0:
            return None
        name_item = self.table.item(row, 0)
        if name_item is not None:
            tid = name_item.data(Qt.ItemDataRole.UserRole)
            if isinstance(tid, str) and tid in self._summary_by_id:
                return self._summary_by_id[tid]
        if 0 <= row < len(self._rows):
            return self._rows[row]
        return None

    def _jump_selected(self) -> None:
        tid = self._selected_table_id()
        if tid is not None and self._on_jump is not None:
            self._on_jump(tid)
            self.accept()

    def _copy_selected_from_compare(self) -> None:
        tid = self._selected_table_id()
        if tid is None or not self._session.has_compare:
            return
        if not self._can_copy_table(tid):
            return
        try:
            if self._on_copy_from_compare is not None:
                self._on_copy_from_compare(tid)
            else:
                result = copy_table_from_compare(self._session, tid, copy_axes=True)
                if result.warnings:
                    QMessageBox.information(
                        self,
                        "Copy From Compare",
                        "\n".join(result.warnings),
                    )
                if self._on_changed is not None:
                    self._on_changed()
        except Exception as exc:  # noqa: BLE001
            QMessageBox.warning(self, "Copy From Compare Failed", str(exc))
            return
        self.refresh()

    def _revert_selected(self) -> None:
        tid = self._selected_table_id()
        if tid is None:
            return
        if self._session.revert_table(tid):
            if self._on_changed is not None:
                self._on_changed()
            self.refresh()

    def _revert_all(self) -> None:
        stock_mod_tables = sum(
            1 for cnt in self._session.modified_table_counts().values() if cnt > 0
        )
        mod_bytes = self._session.modified_byte_count()
        if stock_mod_tables == 0 and mod_bytes == 0:
            return
        prompt_txt = (
            f"Revert all {stock_mod_tables} modified table(s) to stock?"
            if stock_mod_tables > 0
            else f"Revert all {mod_bytes} modified byte(s) to stock?"
        )
        ans = QMessageBox.question(
            self,
            "Revert All Tables",
            prompt_txt,
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if ans != QMessageBox.StandardButton.Yes:
            return
        if self._session.revert_all():
            if self._on_changed is not None:
                self._on_changed()
            self.refresh()


__all__ = ["DIFF_TAG_ROLE", "RomDiffSummaryDialog"]
