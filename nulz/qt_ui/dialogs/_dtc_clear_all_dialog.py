"""Confirmation dialog and inline summary helpers for multi-module Clear DTC."""

from __future__ import annotations

from typing import TYPE_CHECKING

from PySide6.QtCore import Qt
from PySide6.QtGui import QColor, QPalette
from PySide6.QtWidgets import (
    QDialog,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QPushButton,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from nulz.diagnostics import DiagnosticTargetSpec, format_target_tooltip
from nulz.qt_ui.dialogs._dialog_ids import attach_dtc_clear_all_ui_ids
from nulz.qt_ui.dialogs._dtc_clear_all import (
    ClearAllReport,
    ModuleClearOutcome,
    ModuleClearStatus,
    format_clear_all_status,
    format_scan_badge,
    format_target_bus_protocol,
    has_clearable_dtcs,
    is_powertrain_target,
)
from nulz.qt_ui.dialogs._dtc_dialog_ui import TargetScanSummary

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

    from nulz.protocols.base import DtcEntry
    from nulz.qt_ui.dialogs.dtc_manager_dialog import DtcManagerDialog

_OUTCOME_COLORS: dict[ModuleClearStatus, str] = {
    "cleared": "#16a34a",
    "failed": "#ef4444",
    "skipped": "#888888",
}


class MultiModuleClearConfirmDialog(QDialog):
    """Confirmation dialog for clearing DTCs across selected compatible vehicle modules."""

    def __init__(
        self,
        targets: Sequence[DiagnosticTargetSpec],
        *,
        scan_summaries: Mapping[str, TargetScanSummary] | None = None,
        unsupported_targets: Sequence[DiagnosticTargetSpec] = (),
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._targets: list[DiagnosticTargetSpec] = [t for t in targets if t.supports_clear]
        extra_unsupported = [t for t in targets if not t.supports_clear]
        self._unsupported: list[DiagnosticTargetSpec] = [*unsupported_targets, *extra_unsupported]
        self._scan_summaries: dict[str, TargetScanSummary] = {
            k.strip().lower(): v for k, v in (scan_summaries or {}).items()
        }
        self._has_scan_results = bool(self._scan_summaries)
        self._targets_with_dtcs: set[str] = {
            t.target_id.strip().lower()
            for t in self._targets
            if (summary := self._scan_summaries.get(t.target_id.strip().lower())) is not None
            and has_clearable_dtcs(summary.entries)
        }
        self._updating_checks = False

        self.setWindowTitle("Confirm Clear DTCs")
        self.setModal(True)
        self.setMinimumWidth(600)

        root = QVBoxLayout(self)
        root.setContentsMargins(16, 14, 16, 14)
        root.setSpacing(10)

        intro = QLabel(
            "Select the compatible modules to clear stored/pending DTCs and freeze frames on:",
            self,
        )
        intro.setWordWrap(True)
        root.addWidget(intro)

        self._build_selection_bar(root)
        self._build_targets_table(root)
        self._build_notices_and_buttons(root)

        self._sync_selection_state()
        attach_dtc_clear_all_ui_ids(self)
        self.adjustSize()

    def _build_selection_bar(self, root: QVBoxLayout) -> None:
        bar = QHBoxLayout()
        bar.setSpacing(6)
        self.selection_summary_label = QLabel("", self)
        self.selection_summary_label.setProperty("role", "muted")
        bar.addWidget(self.selection_summary_label, 1)

        self.select_with_dtcs_btn = QPushButton("With DTCs", self)
        self.select_with_dtcs_btn.setToolTip(
            "Select only modules that had active or pending DTCs in the last scan."
        )
        self.select_with_dtcs_btn.clicked.connect(self._select_with_dtcs)

        self.select_all_btn = QPushButton("Select All", self)
        self.select_all_btn.clicked.connect(lambda: self._set_all_checked(checked=True))

        self.select_none_btn = QPushButton("Select None", self)
        self.select_none_btn.clicked.connect(lambda: self._set_all_checked(checked=False))

        for btn in (self.select_with_dtcs_btn, self.select_all_btn, self.select_none_btn):
            btn.setAutoDefault(False)
            btn.setDefault(False)
            bar.addWidget(btn)

        self.select_with_dtcs_btn.setVisible(bool(self._targets_with_dtcs))
        root.addLayout(bar)

    def _populate_target_row(self, row: int, tgt: DiagnosticTargetSpec) -> None:
        tid_key = tgt.target_id.strip().lower()
        default_checked = tid_key in self._targets_with_dtcs if self._has_scan_results else True
        tip = format_target_tooltip(tgt)

        mod_item = QTableWidgetItem(tgt.name)
        mod_item.setFlags(
            Qt.ItemFlag.ItemIsEnabled
            | Qt.ItemFlag.ItemIsSelectable
            | Qt.ItemFlag.ItemIsUserCheckable
        )
        mod_item.setCheckState(
            Qt.CheckState.Checked if default_checked else Qt.CheckState.Unchecked
        )
        if tip:
            mod_item.setToolTip(tip)

        proto_item = QTableWidgetItem(format_target_bus_protocol(tgt))
        proto_item.setFlags(Qt.ItemFlag.ItemIsEnabled | Qt.ItemFlag.ItemIsSelectable)
        if tip:
            proto_item.setToolTip(tip)

        badge_text, badge_color, badge_tip = format_scan_badge(self._scan_summaries.get(tid_key))
        scan_item = QTableWidgetItem(badge_text)
        scan_item.setFlags(Qt.ItemFlag.ItemIsEnabled | Qt.ItemFlag.ItemIsSelectable)
        if badge_color is not None:
            scan_item.setForeground(QColor(badge_color))
        if badge_tip:
            scan_item.setToolTip(badge_tip)

        self.targets_table.setItem(row, 0, mod_item)
        self.targets_table.setItem(row, 1, proto_item)
        self.targets_table.setItem(row, 2, scan_item)

    def _build_targets_table(self, root: QVBoxLayout) -> None:
        self.targets_table = QTableWidget(len(self._targets), 3, self)
        self.targets_table.setHorizontalHeaderLabels(["Module", "Bus / Protocol", "Last Scan"])
        self.targets_table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self.targets_table.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
        self.targets_table.setSelectionMode(QTableWidget.SelectionMode.SingleSelection)
        self.targets_table.setAlternatingRowColors(True)
        self.targets_table.setWordWrap(False)
        self.targets_table.verticalHeader().setVisible(False)
        self.targets_table.verticalHeader().setDefaultSectionSize(28)
        pal = self.targets_table.palette()
        if pal.color(QPalette.ColorRole.Base).lightness() < 128:
            self.targets_table.setStyleSheet(
                "QTableWidget::indicator:unchecked {"
                " border: 1px solid #6b6b6b;"
                " background-color: #1f1f1f;"
                " border-radius: 2px;"
                "}"
            )

        hdr = self.targets_table.horizontalHeader()
        hdr.setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        hdr.setSectionResizeMode(1, QHeaderView.ResizeMode.ResizeToContents)
        hdr.setSectionResizeMode(2, QHeaderView.ResizeMode.ResizeToContents)

        self._updating_checks = True
        try:
            for row, tgt in enumerate(self._targets):
                self._populate_target_row(row, tgt)
        finally:
            self._updating_checks = False

        row_h = self.targets_table.verticalHeader().defaultSectionSize()
        hdr_h = max(26, self.targets_table.horizontalHeader().sizeHint().height())
        visible_rows = max(2, min(len(self._targets), 8))
        table_h = hdr_h + (row_h * visible_rows) + 4
        self.targets_table.setMinimumHeight(table_h)
        if len(self._targets) <= 8:
            self.targets_table.setMaximumHeight(table_h)
        else:
            self.targets_table.setMaximumHeight(hdr_h + (row_h * 10) + 4)

        self.targets_table.itemChanged.connect(self._on_item_changed)
        self.targets_table.cellDoubleClicked.connect(self._on_cell_double_clicked)
        root.addWidget(self.targets_table, 1)

    def _build_notices_and_buttons(self, root: QVBoxLayout) -> None:
        self.no_dtcs_hint_label = QLabel(
            "Last scan found no active or pending DTCs. "
            "Select modules manually if you still want to send Clear DTC.",
            self,
        )
        self.no_dtcs_hint_label.setProperty("role", "muted")
        self.no_dtcs_hint_label.setWordWrap(True)
        self.no_dtcs_hint_label.setVisible(self._has_scan_results and not self._targets_with_dtcs)
        root.addWidget(self.no_dtcs_hint_label)

        self.excluded_label = QLabel("", self)
        self.excluded_label.setProperty("role", "muted")
        self.excluded_label.setWordWrap(True)
        if self._unsupported:
            names = ", ".join(t.name for t in self._unsupported)
            self.excluded_label.setText(f"Excluded (clearing DTCs not supported): {names}")
            root.addWidget(self.excluded_label)
        else:
            self.excluded_label.setVisible(False)

        self.powertrain_warning_label = QLabel("", self)
        self.powertrain_warning_label.setProperty("role", "warn-box")
        self.powertrain_warning_label.setWordWrap(True)
        root.addWidget(self.powertrain_warning_label)

        self.note_label = QLabel(
            "Clearing DTCs mutates module diagnostic memory and deletes stored freeze frames "
            "on each selected module. Keep ignition ON and do not disconnect the adapter.",
            self,
        )
        self.note_label.setProperty("role", "muted")
        self.note_label.setWordWrap(True)
        root.addWidget(self.note_label)

        btn_row = QHBoxLayout()
        btn_row.addStretch(1)
        self.cancel_btn = QPushButton("Cancel", self)
        self.confirm_btn = QPushButton("Clear Selected", self)
        self.confirm_btn.setProperty("danger", "true")
        for btn in (self.cancel_btn, self.confirm_btn):
            btn.setAutoDefault(False)
            btn.setDefault(False)
            btn.setMinimumWidth(116)
        self.cancel_btn.clicked.connect(self.reject)
        self.confirm_btn.clicked.connect(self.accept)
        btn_row.addWidget(self.cancel_btn)
        btn_row.addWidget(self.confirm_btn)
        root.addLayout(btn_row)

    def _on_item_changed(self, item: QTableWidgetItem) -> None:
        if self._updating_checks or item.column() != 0:
            return
        self._sync_selection_state()

    def _on_cell_double_clicked(self, row: int, col: int) -> None:
        if col == 0:
            return
        item = self.targets_table.item(row, 0)
        if item is None:
            return
        new_state = (
            Qt.CheckState.Unchecked
            if item.checkState() == Qt.CheckState.Checked
            else Qt.CheckState.Checked
        )
        item.setCheckState(new_state)

    def _set_all_checked(self, *, checked: bool) -> None:
        state = Qt.CheckState.Checked if checked else Qt.CheckState.Unchecked
        self._updating_checks = True
        try:
            for row in range(len(self._targets)):
                item = self.targets_table.item(row, 0)
                if item is not None:
                    item.setCheckState(state)
        finally:
            self._updating_checks = False
        self._sync_selection_state()

    def _select_with_dtcs(self) -> None:
        self._updating_checks = True
        try:
            for row, tgt in enumerate(self._targets):
                item = self.targets_table.item(row, 0)
                if item is not None:
                    checked = tgt.target_id.strip().lower() in self._targets_with_dtcs
                    item.setCheckState(
                        Qt.CheckState.Checked if checked else Qt.CheckState.Unchecked
                    )
        finally:
            self._updating_checks = False
        self._sync_selection_state()

    def selected_targets(self) -> list[DiagnosticTargetSpec]:
        """Return currently checked ``DiagnosticTargetSpec`` items in display order."""
        chosen: list[DiagnosticTargetSpec] = []
        for row, tgt in enumerate(self._targets):
            item = self.targets_table.item(row, 0)
            if item is not None and item.checkState() == Qt.CheckState.Checked:
                chosen.append(tgt)
        return chosen

    def _sync_selection_state(self) -> None:
        chosen = self.selected_targets()
        total = len(self._targets)
        self.selection_summary_label.setText(f"Selected: {len(chosen)} of {total} module(s)")
        self.confirm_btn.setText(f"Clear Selected ({len(chosen)})")
        self.confirm_btn.setEnabled(bool(chosen))
        self.select_all_btn.setEnabled(len(chosen) < total)
        self.select_none_btn.setEnabled(bool(chosen))

        pt_names = [t.name for t in chosen if is_powertrain_target(t)]
        if pt_names:
            joined = ", ".join(pt_names)
            self.powertrain_warning_label.setText(
                f"Powertrain warning: Clearing {joined} resets emissions readiness monitors "
                "and may reset learned fuel trims and adaptation values."
            )
            self.powertrain_warning_label.setVisible(True)
        else:
            self.powertrain_warning_label.clear()
            self.powertrain_warning_label.setVisible(False)


def _outcome_display_priority(outcome: ModuleClearOutcome) -> int:
    if outcome.status == "failed":
        return 0
    if outcome.status == "cleared":
        return 1
    if outcome.cancelled:
        return 2
    return 3


def populate_clear_summary_panel(dlg: DtcManagerDialog, report: ClearAllReport) -> None:
    """Populate and reveal the inline per-module Clear DTC summary panel."""
    ordered = sorted(report.outcomes, key=_outcome_display_priority)
    dlg.clear_summary_table.setRowCount(len(ordered))
    for row, outcome in enumerate(ordered):
        mod_item = QTableWidgetItem(outcome.target_name)
        res_item = QTableWidgetItem(outcome.status.upper())
        res_item.setForeground(QColor(_OUTCOME_COLORS[outcome.status]))
        det_item = QTableWidgetItem(outcome.detail)
        if outcome.technical_detail:
            res_item.setToolTip(outcome.technical_detail)
            det_item.setToolTip(outcome.technical_detail)
        dlg.clear_summary_table.setItem(row, 0, mod_item)
        dlg.clear_summary_table.setItem(row, 1, res_item)
        dlg.clear_summary_table.setItem(row, 2, det_item)

    parts: list[str] = []
    if report.cancelled:
        parts.append("Cancelled")
    parts.append(f"{len(report.cleared)} cleared")
    parts.append(f"{len(report.failed)} failed")
    if report.skipped:
        parts.append(f"{len(report.skipped)} skipped")
    dlg.clear_summary_label.setText(" · ".join(parts))
    dlg.ff_box.hide()
    dlg.clear_summary_box.show()


def hide_clear_summary_panel(dlg: DtcManagerDialog) -> None:
    """Hide and clear the inline per-module Clear DTC summary panel."""
    dlg.clear_summary_table.setRowCount(0)
    dlg.clear_summary_label.setText("")
    dlg.clear_summary_box.hide()
    dlg.ff_box.show()


def apply_clear_all_result(dlg: DtcManagerDialog, report: ClearAllReport) -> None:
    """Update DTC table, cached scan summaries, inline summary box, and status bar."""
    dlg._last_clear_report = report  # noqa: SLF001
    cleared_ids = report.cleared_target_ids
    if cleared_ids:
        kept_rows: list[tuple[str, str, DtcEntry]] = []
        kept_tids: list[str] = []
        for row, tid in zip(dlg._table_rows, dlg._table_row_target_ids, strict=False):  # noqa: SLF001
            if tid in cleared_ids and (row[2].status or "").strip().lower() != "permanent":
                continue
            kept_rows.append(row)
            kept_tids.append(tid)
        dlg._table_rows = kept_rows  # noqa: SLF001
        dlg._table_row_target_ids = kept_tids  # noqa: SLF001
        dlg._populate_dtc_table(kept_rows)  # noqa: SLF001
        for tid in cleared_ids:
            prev = dlg._scan_summaries.get(tid)  # noqa: SLF001
            if prev is not None:
                rem = tuple(
                    e for e in prev.entries if (e.status or "").strip().lower() == "permanent"
                )
                dlg._scan_summaries[tid] = TargetScanSummary(  # noqa: SLF001
                    target_id=prev.target_id, responded=True, entries=rem
                )
        if dlg.ff_table.rowCount() > 0:
            dlg.ff_table.setRowCount(0)
            dlg.ff_header_label.setText("Freeze frame cleared.")
    populate_clear_summary_panel(dlg, report)
    status, tip = format_clear_all_status(report)
    dlg._set_status(status, tip)  # noqa: SLF001
