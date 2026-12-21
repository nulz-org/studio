"""ROM calibration dialogs: table math, Axis Setup, Diff Summary, ROM Info, and Definition Manager."""

from __future__ import annotations

import math
from pathlib import Path
from typing import Callable, Iterable

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFileDialog,
    QFormLayout,
    QGroupBox,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QTableWidget,
    QTableWidgetItem,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from nulz.channels import ChannelCatalog
from nulz.qt_ui.theme import MONO_CSS, format_axis_value
from nulz.rom.def_manager import (
    DefinitionManager,
    DefinitionSourceEntry,
    DefinitionSourceStatus,
)
from nulz.rom.defs import (
    RomDefinitionPack,
    ScalingDef,
    default_definition_pack_path,
)
from nulz.rom.engine import RomSession
from nulz.rom.ops import (
    TableDiffSummary,
    apply_pclink_math,
    compute_diff_summary,
    interpolate_axis,
    preview_pclink_math,
)
from nulz.rom.tracker import (
    TRAIL_LENGTH_CHOICES,
    RomLiveTracker,
)


class PclinkMathDialog(QDialog):
    """Enter New Value dialog supporting math expressions (=+-*/% and c/r/t scopes) with live preview."""

    def __init__(
        self,
        session: RomSession,
        table_id: str,
        cells: Iterable[tuple[int, int]],
        parent: QWidget | None = None,
        *,
        initial_text: str | None = None,
    ) -> None:
        super().__init__(parent)
        self._session = session
        self._table_id = table_id
        self._cells = sorted(set(cells))
        self._tbl = session.table(table_id)
        self.applied_count = 0

        self.setWindowTitle(f"Enter New Value — {self._tbl.name}")
        self.resize(520, 420)

        root = QVBoxLayout(self)
        root.setSpacing(8)

        hint = QLabel(
            "Syntax:  =V (set)  |  +V / -V (offset)  |  *V / /V (scale)  |  "
            "%V / +V% / -V% (percent)\n"
            "Scopes:  c = selected cells (default)  |  r = selected rows  |  t = entire table"
        )
        hint.setWordWrap(True)
        hint.setProperty("role", "muted")
        root.addWidget(hint)

        form = QHBoxLayout()
        form.addWidget(QLabel("Expression:"))
        self.expr_input = QLineEdit(self)
        self.expr_input.setPlaceholderText("e.g. +1.5, -5%, *1.02r, =14.7t")
        self.expr_input.textChanged.connect(self._update_preview)
        form.addWidget(self.expr_input, 1)
        root.addLayout(form)

        self.status_label = QLabel("")
        self.status_label.setProperty("role", "muted")
        root.addWidget(self.status_label)

        self.preview_table = QTableWidget(0, 4, self)
        self.preview_table.setHorizontalHeaderLabels(["Cell", "Before", "After", "Delta"])
        self.preview_table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Stretch)
        self.preview_table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        root.addWidget(self.preview_table, 1)

        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel,
            parent=self,
        )
        self._ok_btn = buttons.button(QDialogButtonBox.StandardButton.Ok)
        self._ok_btn.setEnabled(False)
        buttons.accepted.connect(self._apply_and_accept)
        buttons.rejected.connect(self.reject)
        root.addWidget(buttons)

        if initial_text:
            self.expr_input.setText(initial_text)
            self.expr_input.setCursorPosition(len(initial_text))
        elif self._cells:
            r0, c0 = self._cells[0]
            scaling = session.active_scaling(table_id)
            try:
                cur_val = session.read_cell(table_id, r0, c0)
            except (ValueError, IndexError):
                cur_val = math.nan
            formatted = scaling.format_edit_value(cur_val)
            if formatted:
                # Prefix negative values with '=' so Enter assigns rather than subtracts.
                prefill = f"={formatted}" if formatted.startswith("-") else formatted
                self.expr_input.setText(prefill)
                self.expr_input.selectAll()

    def _update_preview(self) -> None:
        text = self.expr_input.text().strip()
        self.preview_table.setRowCount(0)
        scaling = self._session.active_scaling(self._table_id)
        if not scaling.is_writable:
            self.status_label.setText(
                f"Read-only scaling ({scaling.units}): no inverse expression (to_byte/to_raw)."
            )
            self._ok_btn.setEnabled(False)
            return
        if not text:
            self.status_label.setText("Enter an expression to preview changes.")
            self._ok_btn.setEnabled(False)
            return
        try:
            preview = preview_pclink_math(self._session, self._table_id, self._cells, text)
        except (ValueError, ZeroDivisionError, IndexError, OverflowError) as exc:
            self.status_label.setText(f"Invalid expression: {exc}")
            self._ok_btn.setEnabled(False)
            return
        items = list(preview.items())
        finite_count = sum(1 for _coord, (_b, a) in items if math.isfinite(a))
        shown = items[:64]
        self.preview_table.setRowCount(len(shown))
        for idx, ((r, c), (before, after)) in enumerate(shown):
            delta = after - before
            delta_txt = f"{delta:+g}" if math.isfinite(delta) else "--"
            self.preview_table.setItem(idx, 0, QTableWidgetItem(f"R{r}, C{c}"))
            self.preview_table.setItem(idx, 1, QTableWidgetItem(scaling.format_value(before)))
            self.preview_table.setItem(idx, 2, QTableWidgetItem(scaling.format_value(after)))
            self.preview_table.setItem(idx, 3, QTableWidgetItem(delta_txt))
        extra = f" (showing first {len(shown)} of {len(items)})" if len(items) > len(shown) else ""
        if finite_count == 0:
            self.status_label.setText("Expression produces no finite updates.")
            self._ok_btn.setEnabled(False)
            return
        skipped = len(items) - finite_count
        skip_note = f" ({skipped} non-finite skipped)" if skipped else ""
        self.status_label.setText(f"Will update {finite_count} cell(s){skip_note}{extra}.")
        self._ok_btn.setEnabled(True)

    def _apply_and_accept(self) -> None:
        text = self.expr_input.text().strip()
        try:
            self.applied_count = apply_pclink_math(
                self._session, self._table_id, self._cells, text
            )
        except (ValueError, ZeroDivisionError, IndexError, OverflowError) as exc:
            QMessageBox.warning(self, "Invalid Expression", str(exc))
            return
        self.accept()


class AxisSetupDialog(QDialog):
    """Configure live telemetry channel bindings and optionally edit ROM axis breakpoints."""

    def __init__(
        self,
        session: RomSession,
        tracker: RomLiveTracker,
        table_id: str,
        catalog: ChannelCatalog | None,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._session = session
        self._tracker = tracker
        self._table_id = table_id
        self._tbl = session.table(table_id)
        self._catalog = catalog
        self._interp_buttons: list[QPushButton] = []
        self._editable_tables: list[tuple[str, QTableWidget]] = []

        self.setWindowTitle(f"Axis Setup \u2014 {self._tbl.name}")
        self.resize(640, 460)

        root = QVBoxLayout(self)
        root.setSpacing(8)

        shared_warnings, shared_other_count = self._shared_axis_info()
        self.shared_badge: QLabel | None = None
        if shared_warnings:
            hdr_row = QHBoxLayout()
            hdr_row.setContentsMargins(0, 0, 0, 0)
            hdr_row.setSpacing(8)
            tbl_lbl = QLabel(self._tbl.name, self)
            tbl_lbl.setProperty("role", "muted")
            hdr_row.addWidget(tbl_lbl, 1)
            self.shared_badge = QLabel(
                f"Shared axis ({shared_other_count} other table{'s' if shared_other_count != 1 else ''})",
                self,
            )
            self.shared_badge.setProperty("role", "warn-pill")
            self.shared_badge.setToolTip("\n".join(shared_warnings))
            hdr_row.addWidget(self.shared_badge, 0)
            root.addLayout(hdr_row)

        self.tabs = QTabWidget(self)

        # Tab 1: Live Telemetry Tracking (safe, never modifies ROM bytes).
        track_tab = QWidget(self.tabs)
        track_v = QVBoxLayout(track_tab)
        track_v.setSpacing(8)
        safe_note = QLabel(
            "Maps live CAN telemetry channels to the crosshair, snake trail, and hit counters. "
            "Changes on this tab never modify ROM bytes.",
            track_tab,
        )
        safe_note.setWordWrap(True)
        safe_note.setProperty("role", "muted")
        track_v.addWidget(safe_note)

        bind_box = QGroupBox("Live Telemetry Channel Bindings", track_tab)
        bind_form = QFormLayout(bind_box)
        binding = tracker.binding_for(table_id)

        self.x_combo = self._channel_combo(binding.x_channel)
        bind_form.addRow("X Axis Channel:", self.x_combo)

        self.y_combo: QComboBox | None = None
        if self._tbl.is_3d:
            self.y_combo = self._channel_combo(binding.y_channel)
            bind_form.addRow("Y Axis Channel:", self.y_combo)

        self.overlay_combo = self._channel_combo(binding.overlay_channel)
        bind_form.addRow("Logged Avg Overlay:", self.overlay_combo)

        self.trail_len_combo = QComboBox(track_tab)
        for length in TRAIL_LENGTH_CHOICES:
            self.trail_len_combo.addItem(f"{length} samples", length)
        t_idx = self.trail_len_combo.findData(tracker.trail_length)
        if t_idx >= 0:
            self.trail_len_combo.setCurrentIndex(t_idx)
        bind_form.addRow("Snake Trail Length:", self.trail_len_combo)

        self.hit_mode_combo = QComboBox(track_tab)
        self.hit_mode_combo.addItem("Cadence (timed)", "cadence")
        self.hit_mode_combo.addItem("On cell entry", "on_entry")
        h_idx = self.hit_mode_combo.findData(tracker.hit_mode)
        if h_idx >= 0:
            self.hit_mode_combo.setCurrentIndex(h_idx)
        bind_form.addRow("Hit Count Mode:", self.hit_mode_combo)
        track_v.addWidget(bind_box)
        track_v.addStretch(1)
        self.tabs.addTab(track_tab, "Tracking")

        # Tab 2: ROM Axis Breakpoints (locked by default with shared-axis warning).
        bp_tab = QWidget(self.tabs)
        bp_v = QVBoxLayout(bp_tab)
        bp_v.setSpacing(8)

        if shared_warnings:
            warn_lbl = QLabel("\n".join(shared_warnings), bp_tab)
            warn_lbl.setWordWrap(True)
            warn_lbl.setProperty("role", "warn-box")
            bp_v.addWidget(warn_lbl)

        self.unlock_edit_check = QCheckBox(
            "Unlock ROM axis breakpoint editing (writes ROM bytes at axis addresses; table dimensions do not change)",
            bp_tab,
        )
        self.unlock_edit_check.setChecked(False)
        self.unlock_edit_check.toggled.connect(self._set_breakpoints_unlocked)
        bp_v.addWidget(self.unlock_edit_check)

        axes_row = QHBoxLayout()
        self.x_table = self._build_axis_editor("x", axes_row)
        self.y_table = self._build_axis_editor("y", axes_row) if self._tbl.is_3d else None
        bp_v.addLayout(axes_row, 1)
        self.tabs.addTab(bp_tab, "ROM Breakpoints")

        root.addWidget(self.tabs, 1)

        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel,
            parent=self,
        )
        buttons.accepted.connect(self._save_and_accept)
        buttons.rejected.connect(self.reject)
        root.addWidget(buttons)
        self._set_breakpoints_unlocked(False)

    def _shared_axis_info(self) -> tuple[list[str], int]:
        warnings: list[str] = []
        unique_others: set[str] = set()
        for axis_label, ax in (("X", self._tbl.x_axis), ("Y", self._tbl.y_axis)):
            if ax is None or ax.address is None or not ax.is_editable:
                continue
            ax_addrs = set(ax.all_addresses)
            others: list[str] = []
            for other in self._session.definition.tables:
                if other.id == self._tbl.id:
                    continue
                if (
                    other.x_axis is not None
                    and bool(ax_addrs & set(other.x_axis.all_addresses))
                ) or (
                    other.y_axis is not None
                    and bool(ax_addrs & set(other.y_axis.all_addresses))
                ):
                    others.append(other.name)
                    unique_others.add(other.id)
            if others:
                shown = ", ".join(others[:4])
                extra = f" (+{len(others) - 4} more)" if len(others) > 4 else ""
                warnings.append(
                    f"Shared {axis_label} axis at 0x{ax.address:06X}: editing affects {len(others)} other table(s): {shown}{extra}."
                )
        return warnings, len(unique_others)

    def _shared_axis_warnings(self) -> list[str]:
        return self._shared_axis_info()[0]

    def _set_breakpoints_unlocked(self, unlocked: bool) -> None:
        for _axis, table in self._editable_tables:
            for r in range(table.rowCount()):
                item = table.item(r, 1)
                if item is None:
                    continue
                if unlocked:
                    item.setFlags(item.flags() | Qt.ItemFlag.ItemIsEditable)
                else:
                    item.setFlags(item.flags() & ~Qt.ItemFlag.ItemIsEditable)
        for btn in self._interp_buttons:
            btn.setEnabled(unlocked)

    def _channel_combo(self, selected_key: str | None) -> QComboBox:
        combo = QComboBox(self)
        combo.addItem("(None)", None)
        if self._catalog is not None:
            for spec in self._catalog:
                if spec.numeric:
                    combo.addItem(f"{spec.label} ({spec.key})", spec.key)
        if selected_key:
            eff_key = selected_key
            if self._catalog is not None and self._catalog.get(eff_key) is None:
                mapped = self._catalog.resolve_logparam(eff_key)
                if mapped is not None:
                    eff_key = mapped
            idx = combo.findData(eff_key)
            if idx < 0:
                combo.addItem(selected_key, selected_key)
                idx = combo.count() - 1
            combo.setCurrentIndex(idx)
        return combo

    def _build_axis_editor(
        self, axis: str, container: QHBoxLayout
    ) -> QTableWidget | None:
        ax = self._tbl.x_axis if axis == "x" else self._tbl.y_axis
        if ax is None:
            return None
        if ax.address is not None:
            addr_sfx = f" @ 0x{ax.address:06X}"
            if ax.mirrors:
                mirrors_txt = ", ".join(f"0x{m:06X}" for m in ax.mirrors)
                addr_sfx += f" (synced: {mirrors_txt})"
        else:
            addr_sfx = " (static)"
        ax_scaling = self._session.active_axis_scaling(self._table_id, axis)  # type: ignore[arg-type]
        box = QGroupBox(f"{axis.upper()} Axis: {ax.name} ({ax_scaling.units}){addr_sfx}", self)
        vbox = QVBoxLayout(box)
        if ax.description:
            desc_lbl = QLabel(ax.description, box)
            desc_lbl.setWordWrap(True)
            desc_lbl.setProperty("role", "muted")
            vbox.addWidget(desc_lbl)

        table = QTableWidget(ax.length, 2, box)
        table.setHorizontalHeaderLabels(["Idx", "Value"])
        table.horizontalHeader().setSectionResizeMode(0, QHeaderView.ResizeMode.ResizeToContents)
        table.horizontalHeader().setSectionResizeMode(1, QHeaderView.ResizeMode.Stretch)
        table.verticalHeader().setVisible(False)
        self._initial_axis_texts: dict[tuple[str, int], str] = getattr(
            self, "_initial_axis_texts", {}
        )
        try:
            values = self._session.read_axis_values(self._table_id, axis)  # type: ignore[arg-type]
        except (IndexError, ValueError):
            values = ["--"] * ax.length
        for idx, val in enumerate(values):
            idx_item = QTableWidgetItem(str(idx))
            idx_item.setFlags(idx_item.flags() & ~Qt.ItemFlag.ItemIsEditable)
            table.setItem(idx, 0, idx_item)
            text = (
                ax_scaling.format_value(val)
                if isinstance(val, (int, float))
                else str(val)
            )
            self._initial_axis_texts[(axis, idx)] = text
            val_item = QTableWidgetItem(text)
            val_item.setFlags(val_item.flags() & ~Qt.ItemFlag.ItemIsEditable)
            table.setItem(idx, 1, val_item)
        vbox.addWidget(table, 1)

        if ax.is_editable and ax_scaling.is_writable:
            self._editable_tables.append((axis, table))
            interp_btn = QPushButton("Interpolate Selected", box)
            interp_btn.setEnabled(False)
            interp_btn.clicked.connect(
                lambda _checked=False, a=axis, t=table: self._interp_axis(a, t)
            )
            self._interp_buttons.append(interp_btn)
            vbox.addWidget(interp_btn)
        else:
            note_text = (
                "Read-only scaling (no inverse expression)"
                if ax.is_editable and not ax_scaling.is_writable
                else "Static read-only axis"
            )
            note = QLabel(note_text, box)
            note.setProperty("role", "muted")
            vbox.addWidget(note)

        container.addWidget(box, 1)
        return table

    def _interp_axis(self, axis: str, table: QTableWidget) -> None:
        from nulz.rom.ops import _parse_numeric_token

        rows = sorted({idx.row() for idx in table.selectedIndexes()})
        if len(rows) < 3:
            rows = list(range(table.rowCount()))
        if len(rows) < 3:
            return
        ax_scaling = self._session.active_axis_scaling(self._table_id, axis)  # type: ignore[arg-type]
        try:
            v0 = _parse_numeric_token(table.item(rows[0], 1).text(), scaling=ax_scaling)
            v1 = _parse_numeric_token(table.item(rows[-1], 1).text(), scaling=ax_scaling)
        except (AttributeError, ValueError):
            return
        for r in rows[1:-1]:
            t = (r - rows[0]) / (rows[-1] - rows[0])
            table.item(r, 1).setText(ax_scaling.format_value(v0 + t * (v1 - v0)))

    def _save_and_accept(self) -> None:
        from nulz.rom.ops import _parse_numeric_token

        # 1. Validate ALL modified editable ROM axis rows before committing anything.
        pending_axis_writes: list[tuple[str, dict[int, float]]] = []
        if self.unlock_edit_check.isChecked():
            initial_map = getattr(self, "_initial_axis_texts", {})
            for axis, table in (("x", self.x_table), ("y", self.y_table)):
                if table is None:
                    continue
                ax = self._tbl.x_axis if axis == "x" else self._tbl.y_axis
                if ax is None or not ax.is_editable:
                    continue
                ax_scaling = self._session.active_axis_scaling(self._table_id, axis)  # type: ignore[arg-type]
                updates: dict[int, float] = {}
                for r in range(table.rowCount()):
                    item = table.item(r, 1)
                    if item is None:
                        continue
                    cur_txt = item.text().strip()
                    if cur_txt == initial_map.get((axis, r), "").strip():
                        continue
                    try:
                        val = _parse_numeric_token(cur_txt, scaling=ax_scaling)
                    except ValueError:
                        QMessageBox.warning(
                            self,
                            "Invalid Breakpoint",
                            f"{axis.upper()} axis row {r} has invalid numeric value {item.text()!r}.",
                        )
                        return
                    if not ax_scaling.is_writable:
                        QMessageBox.warning(
                            self,
                            "Read-Only Axis Scaling",
                            f"{axis.upper()} axis scaling ({ax_scaling.units}) has no inverse expression.",
                        )
                        return
                    try:
                        raw_check = ax_scaling.eng_to_raw(val)
                        if not math.isfinite(raw_check):
                            raise ValueError("non-finite raw value")
                    except (ValueError, ZeroDivisionError, OverflowError) as exc:
                        QMessageBox.warning(
                            self,
                            "Invalid Breakpoint",
                            f"{axis.upper()} axis row {r} cannot be encoded: {exc}",
                        )
                        return
                    updates[r] = val
                if updates:
                    buf_len = len(self._session.working)
                    for base_addr in ax.all_addresses:
                        if base_addr < 0 or base_addr + ax.byte_length > buf_len:
                            QMessageBox.warning(
                                self,
                                "Axis Write Failed",
                                f"{axis.upper()} axis address 0x{base_addr:X} is out of bounds "
                                f"for image of {buf_len} bytes.",
                            )
                            return
                    pending_axis_writes.append((axis, updates))

        # 2. Commit axis writes (all pre-validated), rolling back nothing partially.
        for axis, updates in pending_axis_writes:
            try:
                self._session.write_axis_values(
                    self._table_id,
                    axis,  # type: ignore[arg-type]
                    updates,
                    label=f"Edit {axis.upper()} axis ({self._tbl.name})",
                )
            except (ValueError, ZeroDivisionError, IndexError, OverflowError) as exc:
                QMessageBox.warning(
                    self,
                    "Axis Write Failed",
                    str(exc),
                )
                return

        # 3. Commit channel bindings and tracking options only after axis writes succeed.
        self._tracker.set_binding(
            self._table_id,
            x_channel=self.x_combo.currentData(),
            y_channel=self.y_combo.currentData() if self.y_combo is not None else None,
            overlay_channel=self.overlay_combo.currentData(),
        )
        trail_len = self.trail_len_combo.currentData()
        if isinstance(trail_len, int):
            self._tracker.set_trail_length(trail_len)
        hit_mode = self.hit_mode_combo.currentData()
        if hit_mode in ("cadence", "on_entry"):
            self._tracker.set_hit_mode(hit_mode)
        self.accept()


class RomDiffSummaryDialog(QDialog):
    """Table-by-table diff summary against Stock or Compare image with quick jump and revert."""

    def __init__(
        self,
        session: RomSession,
        *,
        on_jump: Callable[[str], None] | None = None,
        on_changed: Callable[[], None] | None = None,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._session = session
        self._on_jump = on_jump
        self._on_changed = on_changed
        self._rows: list[TableDiffSummary] = []

        self.setWindowTitle(f"ROM Diff Summary — {session.definition.rom_id.xmlid}")
        self.resize(740, 440)

        root = QVBoxLayout(self)
        top = QHBoxLayout()
        top.addWidget(QLabel("Compare against:"))
        self.against_combo = QComboBox(self)
        self.against_combo.addItem("Original Loaded Image (Stock)", "stock")
        if session.has_compare:
            name = (
                session.compare_label
                or (session.compare_path.name if session.compare_path else "Compare ROM")
            )
            self.against_combo.addItem(f"Compare ROM ({name})", "compare")
            self.against_combo.setCurrentIndex(1)
        self.against_combo.currentIndexChanged.connect(self.refresh)
        top.addWidget(self.against_combo)
        top.addStretch(1)
        self.summary_label = QLabel("")
        self.summary_label.setProperty("role", "muted")
        top.addWidget(self.summary_label)
        root.addLayout(top)

        self.table = QTableWidget(0, 7, self)
        self.table.setHorizontalHeaderLabels(
            ["Table", "Category", "Type", "Changed", "Min \u0394", "Max \u0394", "Mean \u0394"]
        )
        hdr = self.table.horizontalHeader()
        hdr.setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        for col in range(1, 7):
            hdr.setSectionResizeMode(col, QHeaderView.ResizeMode.ResizeToContents)
        self.table.verticalHeader().setVisible(False)
        self.table.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
        self.table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self.table.cellDoubleClicked.connect(self._jump_selected)
        self.table.currentCellChanged.connect(lambda *_a: self._sync_revert_buttons())
        root.addWidget(self.table, 1)

        actions = QHBoxLayout()
        self.jump_btn = QPushButton("Open Table", self)
        self.jump_btn.clicked.connect(self._jump_selected)
        self.jump_btn.setVisible(on_jump is not None)
        actions.addWidget(self.jump_btn)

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
        root.addLayout(actions)

        self.refresh()

    def refresh(self) -> None:
        against = self.against_combo.currentData() or "stock"
        self._rows = compute_diff_summary(self._session, against=against)
        self.table.setRowCount(len(self._rows))
        total_cells = 0
        def _fmt_delta(val: float | None) -> str:
            if val is None:
                return "--"
            sign = "+" if val > 0 else ""
            return f"{sign}{format_axis_value(val, abs(val))}"

        for i, item in enumerate(self._rows):
            total_cells += item.changed_cells
            self.table.setItem(i, 0, QTableWidgetItem(item.name))
            self.table.setItem(i, 1, QTableWidgetItem(item.category))
            self.table.setItem(i, 2, QTableWidgetItem(item.type))
            self.table.setItem(
                i, 3, QTableWidgetItem(f"{item.changed_cells} / {item.total_cells}")
            )
            self.table.setItem(i, 4, QTableWidgetItem(_fmt_delta(item.min_delta)))
            self.table.setItem(i, 5, QTableWidgetItem(_fmt_delta(item.max_delta)))
            self.table.setItem(i, 6, QTableWidgetItem(_fmt_delta(item.mean_delta)))
        stock_mod_tables = sum(
            1 for cnt in self._session.modified_table_counts().values() if cnt > 0
        )
        mod_bytes = self._session.modified_byte_count()
        extra_bytes = (
            f" · {mod_bytes} modified byte(s) (axes/raw)"
            if not self._rows and mod_bytes > 0 and against == "stock"
            else ""
        )
        self.summary_label.setText(
            f"{len(self._rows)} modified table(s) · {total_cells} cell(s){extra_bytes}"
        )
        self.revert_all_btn.setEnabled(stock_mod_tables > 0 or mod_bytes > 0)
        self._sync_revert_buttons()

    def _sync_revert_buttons(self) -> None:
        item = self._selected_summary()
        self.revert_table_btn.setEnabled(
            item is not None and self._session.is_table_modified(item.table_id)
        )

    def _selected_summary(self) -> TableDiffSummary | None:
        row = self.table.currentRow()
        if 0 <= row < len(self._rows):
            return self._rows[row]
        return None

    def _jump_selected(self) -> None:
        item = self._selected_summary()
        if item is not None and self._on_jump is not None:
            self._on_jump(item.table_id)
            self.accept()

    def _revert_selected(self) -> None:
        item = self._selected_summary()
        if item is None:
            return
        if self._session.revert_table(item.table_id):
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


class RomInfoDialog(QDialog):
    """Display ROM identity metadata, mirror parity status, warnings, and checksum domains."""

    def __init__(
        self,
        session: RomSession,
        parent: QWidget | None = None,
        *,
        on_changed: Callable[[], None] | None = None,
    ) -> None:
        super().__init__(parent)
        self._session = session
        self._on_changed = on_changed
        rid = session.definition.rom_id

        self.setWindowTitle(f"ROM Info & Checksums — {rid.xmlid}")
        self.resize(660, 540)

        root = QVBoxLayout(self)

        meta_box = QGroupBox("ROM Identity", self)
        form = QFormLayout(meta_box)
        form.addRow("ROM ID / ECU ID:", QLabel(f"{rid.xmlid} / {rid.ecu_id or '--'}"))
        form.addRow("Case / MCU:", QLabel(f"{rid.case_id or '--'} · {rid.memmodel} ({rid.endian})"))
        form.addRow(
            "Vehicle:",
            QLabel(f"{rid.make} {rid.model} {rid.submodel} ({rid.market}, {rid.transmission})"),
        )
        form.addRow(
            "Image:",
            QLabel(
                f"{session.source_path or '(in-memory)'} · {len(session.working):,} bytes "
                f"· {session.modified_byte_count()} modified byte(s)"
            ),
        )
        if session.warnings:
            warn_lbl = QLabel("\n".join(session.warnings))
            warn_lbl.setWordWrap(True)
            warn_lbl.setProperty("role", "warn")
            form.addRow("Warnings:", warn_lbl)
        root.addWidget(meta_box)

        mirrored_tables = [t for t in session.definition.tables if t.has_mirrors]
        self.mirror_status: QLabel | None = None
        self.mirror_table: QTableWidget | None = None
        self.resync_mirrors_btn: QPushButton | None = None
        if mirrored_tables:
            mirror_box = QGroupBox("Synchronized Mirrored Tables", self)
            m_layout = QVBoxLayout(mirror_box)
            m_top = QHBoxLayout()
            self.mirror_status = QLabel("", mirror_box)
            m_top.addWidget(self.mirror_status, 1)
            self.resync_mirrors_btn = QPushButton("Resync Diverged Mirrors", mirror_box)
            self.resync_mirrors_btn.clicked.connect(self._resync_mirrors)
            m_top.addWidget(self.resync_mirrors_btn)
            m_layout.addLayout(m_top)

            self.mirror_table = QTableWidget(0, 4, mirror_box)
            self.mirror_table.setHorizontalHeaderLabels(
                ["Table", "Scope", "Addresses", "Status"]
            )
            m_hdr = self.mirror_table.horizontalHeader()
            m_hdr.setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
            m_hdr.setSectionResizeMode(1, QHeaderView.ResizeMode.ResizeToContents)
            m_hdr.setSectionResizeMode(2, QHeaderView.ResizeMode.ResizeToContents)
            m_hdr.setSectionResizeMode(3, QHeaderView.ResizeMode.ResizeToContents)
            self.mirror_table.verticalHeader().setVisible(False)
            self.mirror_table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
            self.mirror_table.setMaximumHeight(130)
            m_layout.addWidget(self.mirror_table)
            root.addWidget(mirror_box)

        cs_box = QGroupBox("Checksum Verification", self)
        cs_layout = QVBoxLayout(cs_box)
        self.cs_status = QLabel("")
        cs_layout.addWidget(self.cs_status)
        self.cs_table = QTableWidget(0, 5, cs_box)
        self.cs_table.setHorizontalHeaderLabels(
            ["Domain", "Field", "Stored", "Calculated", "Status"]
        )
        cs_hdr = self.cs_table.horizontalHeader()
        cs_hdr.setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        for col in range(1, 5):
            cs_hdr.setSectionResizeMode(col, QHeaderView.ResizeMode.ResizeToContents)
        self.cs_table.verticalHeader().setVisible(False)
        self.cs_table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        cs_layout.addWidget(self.cs_table, 1)
        root.addWidget(cs_box, 1)

        btns = QHBoxLayout()
        verify_export_btn = QPushButton("Verify Export Preview", self)
        self.verify_btn = verify_export_btn
        verify_export_btn.setEnabled(session.has_checksum_provider)
        verify_export_btn.clicked.connect(self._verify_export_preview)
        btns.addWidget(verify_export_btn)
        btns.addStretch(1)
        close_btn = QPushButton("Close", self)
        close_btn.clicked.connect(self.accept)
        btns.addWidget(close_btn)
        root.addLayout(btns)

        self._populate_mirrors()
        self._populate_checksums(recalculated=False)

    @staticmethod
    def _set_label_role(label: QLabel, role: str) -> None:
        label.setProperty("role", role)
        label.style().unpolish(label)
        label.style().polish(label)

    def _populate_mirrors(self) -> None:
        if self.mirror_table is None or self.mirror_status is None:
            return
        mismatches = self._session.check_mirror_parity(source="current")
        mismatch_by_key = {
            (m.table_id, m.target, m.mirror_address): m for m in mismatches
        }
        rows: list[tuple[str, str, str, str]] = []
        for tbl in self._session.definition.tables:
            if not tbl.has_mirrors:
                continue
            if tbl.mirrors:
                addrs = ", ".join(f"0x{a:05X}" for a in tbl.all_addresses)
                bad = [
                    mismatch_by_key[(tbl.id, "table", ma)]
                    for ma in tbl.mirrors
                    if (tbl.id, "table", ma) in mismatch_by_key
                ]
                status = (
                    f"DIVERGED ({sum(m.differing_bytes for m in bad)}B)"
                    if bad
                    else "IN SYNC"
                )
                rows.append((tbl.name, f"Table ({tbl.copy_count}x)", addrs, status))
            for axis_key, label, ax in (
                ("x_axis", "X Axis", tbl.x_axis),
                ("y_axis", "Y Axis", tbl.y_axis),
            ):
                if ax is None or not ax.mirrors:
                    continue
                addrs = ", ".join(f"0x{a:05X}" for a in ax.all_addresses)
                bad = [
                    mismatch_by_key[(tbl.id, axis_key, ma)]
                    for ma in ax.mirrors
                    if (tbl.id, axis_key, ma) in mismatch_by_key
                ]
                status = (
                    f"DIVERGED ({sum(m.differing_bytes for m in bad)}B)"
                    if bad
                    else "IN SYNC"
                )
                rows.append((tbl.name, f"{label} ({len(ax.all_addresses)}x)", addrs, status))
        self.mirror_table.setRowCount(len(rows))
        for idx, (tname, scope, addrs, status) in enumerate(rows):
            self.mirror_table.setItem(idx, 0, QTableWidgetItem(tname))
            self.mirror_table.setItem(idx, 1, QTableWidgetItem(scope))
            self.mirror_table.setItem(idx, 2, QTableWidgetItem(addrs))
            self.mirror_table.setItem(idx, 3, QTableWidgetItem(status))
        if mismatches:
            self.mirror_status.setText(
                f"WARNING: {len(mismatches)} mirrored region(s) differ from primary."
            )
            self._set_label_role(self.mirror_status, "warn")
        else:
            self.mirror_status.setText(
                f"All {len(rows)} synchronized mirror region(s) match primary."
            )
            self._set_label_role(self.mirror_status, "")
        if self.resync_mirrors_btn is not None:
            self.resync_mirrors_btn.setEnabled(bool(mismatches))

    def _resync_mirrors(self) -> None:
        synced = self._session.resync_mirrors()
        if synced > 0 and self._on_changed is not None:
            self._on_changed()
        self._populate_mirrors()
        self._populate_checksums(recalculated=False)

    def _populate_checksums(self, *, recalculated: bool) -> None:
        provider = self._session.checksum_provider
        if provider is None:
            xml_cs = self._session.definition.xml_checksums
            cs_mod = self._session.definition.rom_id.checksum_module
            self.verify_btn.setEnabled(False)
            self._set_label_role(self.cs_status, "warn")
            if xml_cs or cs_mod:
                mod_note = f"module={cs_mod}" if cs_mod else "XML checksum rules"
                self.cs_status.setText(
                    f"Manual override (no registered checksum provider for {mod_note}) · "
                    f"{len(xml_cs)} domain(s) declared — export allowed without recalculation"
                )
                self.cs_table.setHorizontalHeaderLabels(
                    ["Type", "Locations", "Range", "Skip", "Status"]
                )
                self.cs_table.setRowCount(len(xml_cs))
                for i, item in enumerate(xml_cs):
                    loc_parts = []
                    if item.sum_loc is not None:
                        loc_parts.append(f"sum=0x{item.sum_loc:06X}")
                    if item.xor_loc is not None:
                        loc_parts.append(f"xor=0x{item.xor_loc:06X}")
                    range_txt = (
                        f"0x{item.start:06X}..0x{item.end:06X}"
                        if (item.start is not None and item.end is not None)
                        else "--"
                    )
                    self.cs_table.setItem(i, 0, QTableWidgetItem(item.type or "xml"))
                    self.cs_table.setItem(
                        i, 1, QTableWidgetItem(", ".join(loc_parts) or "--")
                    )
                    self.cs_table.setItem(i, 2, QTableWidgetItem(range_txt))
                    self.cs_table.setItem(
                        i,
                        3,
                        QTableWidgetItem(
                            f"skip=0x{item.skip_loc:06X}"
                            if item.skip_loc is not None
                            else "--"
                        ),
                    )
                    self.cs_table.setItem(i, 4, QTableWidgetItem("MANUAL"))
                return
            self.cs_status.setText(
                f"Manual override: no checksum provider registered for "
                f"{self._session.definition.rom_id.xmlid} — read/export allowed without verification."
            )
            self.cs_table.setRowCount(0)
            return
        self._set_label_role(self.cs_status, "")
        self.cs_table.setHorizontalHeaderLabels(
            ["Domain", "Field", "Stored", "Calculated", "Status"]
        )
        from nulz.rom.checksums import ChecksumError

        try:
            if recalculated:
                exported = self._session.export_bytes(
                    recalculate_checksums=True, verify_mirrors=False
                )
                report = provider.verify(exported, self._session.definition)
                mode = "Export preview (recalculated)"
            else:
                report = self._session.verify_checksums()
                mode = "Working buffer (before export recalculation)"
        except ChecksumError as exc:
            mod = self._session.definition.rom_id.checksum_module.strip()
            mod_tag = f"{provider.provider_id} / {mod}" if (mod and mod != provider.provider_id) else provider.provider_id
            self._set_label_role(self.cs_status, "error")
            self.cs_status.setText(f"Checksum verification error ({mod_tag}): {exc}")
            self.cs_table.setRowCount(0)
            if hasattr(self, "verify_btn"):
                self.verify_btn.setEnabled(False)
            return
        assert report is not None
        verdict = "VALID" if report.valid else f"{len(report.mismatches)} domain(s) will be updated on export"
        self.cs_status.setText(
            f"{mode} · provider={provider.display_name} · layout={report.layout_key} · {verdict}"
        )
        self.cs_table.setRowCount(len(report.domains))
        for i, dom in enumerate(report.domains):
            self.cs_table.setItem(i, 0, QTableWidgetItem(dom.key))
            self.cs_table.setItem(i, 1, QTableWidgetItem(f"0x{dom.field:06X}"))
            self.cs_table.setItem(i, 2, QTableWidgetItem(f"0x{dom.stored:X}"))
            self.cs_table.setItem(i, 3, QTableWidgetItem(f"0x{dom.calculated:X}"))
            status = "RETAINED" if dom.retained else ("OK" if dom.valid else "PENDING")
            self.cs_table.setItem(i, 4, QTableWidgetItem(status))

    def _verify_export_preview(self) -> None:
        self._populate_checksums(recalculated=True)


_FORMAT_LABELS: dict[str, str] = {
    "nulz-json": "nulz JSON",
    "romraider-xml": "RomRaider XML",
    "mixed": "Mixed",
}


class DefinitionManagerDialog(QDialog):
    """Manage ordered ROM definition files (.xml / .json / .zip / folders) with priority."""

    def __init__(
        self,
        manager: DefinitionManager,
        *,
        default_dir_provider: Callable[[], str] | None = None,
        on_remember_dir: Callable[[str], None] | None = None,
        default_packs_provider: Callable[[], Sequence[Path]] | None = None,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._working_manager = DefinitionManager(
            manager.entries(), registry=manager.registry
        )
        self._default_dir_provider = default_dir_provider
        self._on_remember_dir = on_remember_dir
        self._default_packs_provider = default_packs_provider
        self._updating_table = False

        self.setWindowTitle("ROM Definition Manager")
        self.resize(760, 440)

        root = QVBoxLayout(self)
        root.setSpacing(8)

        hint = QLabel(
            "Ordered priority list of ROM definition packs (.xml, .json, .zip, or folders). "
            "Top entries match first when opening a .bin image. Cross-file RomRaider "
            "<rom base=\"...\"> inheritance is resolved automatically across enabled XML sources.",
            self,
        )
        hint.setWordWrap(True)
        hint.setProperty("role", "muted")
        root.addWidget(hint)

        body = QHBoxLayout()
        body.setSpacing(8)

        self.table = QTableWidget(0, 5, self)
        self.table.setHorizontalHeaderLabels(
            ["Priority", "Source", "Format", "ROMs", "Status"]
        )
        hdr = self.table.horizontalHeader()
        hdr.setSectionResizeMode(0, QHeaderView.ResizeMode.ResizeToContents)
        hdr.setSectionResizeMode(1, QHeaderView.ResizeMode.Stretch)
        hdr.setSectionResizeMode(2, QHeaderView.ResizeMode.ResizeToContents)
        hdr.setSectionResizeMode(3, QHeaderView.ResizeMode.ResizeToContents)
        hdr.setSectionResizeMode(4, QHeaderView.ResizeMode.ResizeToContents)
        self.table.verticalHeader().setVisible(False)
        self.table.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
        self.table.setSelectionMode(QTableWidget.SelectionMode.SingleSelection)
        self.table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self.table.itemChanged.connect(self._on_item_changed)
        self.table.currentCellChanged.connect(lambda *_args: self._sync_buttons())
        body.addWidget(self.table, 1)

        btn_col = QVBoxLayout()
        btn_col.setSpacing(6)
        self.add_file_btn = QPushButton("Add Files...", self)
        self.add_file_btn.clicked.connect(self._prompt_add_files)
        btn_col.addWidget(self.add_file_btn)

        self.add_folder_btn = QPushButton("Add Folder...", self)
        self.add_folder_btn.clicked.connect(self._prompt_add_folder)
        btn_col.addWidget(self.add_folder_btn)

        self.add_default_btn = QPushButton("Add Default Pack", self)
        self.add_default_btn.clicked.connect(self._add_default_pack)
        btn_col.addWidget(self.add_default_btn)

        btn_col.addSpacing(8)
        self.move_up_btn = QPushButton("Move Up", self)
        self.move_up_btn.clicked.connect(lambda: self.move_selected(-1))
        btn_col.addWidget(self.move_up_btn)

        self.move_down_btn = QPushButton("Move Down", self)
        self.move_down_btn.clicked.connect(lambda: self.move_selected(1))
        btn_col.addWidget(self.move_down_btn)

        self.remove_btn = QPushButton("Remove", self)
        self.remove_btn.clicked.connect(self.remove_selected)
        btn_col.addWidget(self.remove_btn)
        btn_col.addStretch(1)
        body.addLayout(btn_col)
        root.addLayout(body, 1)

        self.summary_label = QLabel("", self)
        self.summary_label.setProperty("role", "muted")
        root.addWidget(self.summary_label)

        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel,
            parent=self,
        )
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        root.addWidget(buttons)

        self._reload_preview()

    def result_entries(self) -> tuple[DefinitionSourceEntry, ...]:
        return self._working_manager.entries()

    def result_pack(self) -> RomDefinitionPack:
        return self._working_manager.pack()

    def result_statuses(self) -> tuple[DefinitionSourceStatus, ...]:
        return self._working_manager.statuses()

    def add_paths(self, paths: Iterable[Path | str]) -> int:
        added = 0
        for raw in paths:
            p = Path(raw).expanduser().resolve()
            if self._working_manager.add(p, enabled=True):
                added += 1
        if added:
            self._reload_preview(select_row=len(self._working_manager.entries()) - 1)
        return added

    def move_selected(self, delta: int) -> bool:
        row = self.table.currentRow()
        if row < 0:
            return False
        if not self._working_manager.move(row, delta):
            return False
        self._reload_preview(select_row=row + delta)
        return True

    def remove_selected(self) -> bool:
        row = self.table.currentRow()
        if row < 0:
            return False
        if not self._working_manager.remove(row):
            return False
        next_row = min(row, len(self._working_manager.entries()) - 1)
        self._reload_preview(select_row=next_row if next_row >= 0 else None)
        return True

    def set_row_enabled(self, row: int, enabled: bool) -> bool:
        if not self._working_manager.set_enabled(row, enabled):
            return False
        self._reload_preview(select_row=row)
        return True

    def _start_dir(self) -> str:
        if self._default_dir_provider is not None:
            return self._default_dir_provider()
        return ""

    def _prompt_add_files(self) -> None:
        chosen, _ = QFileDialog.getOpenFileNames(
            self,
            "Add ROM Definition Files",
            self._start_dir(),
            "ROM Definitions (*.xml *.json *.zip);;RomRaider ECU XML (*.xml);;Native JSON Packs (*.json *.zip);;All files (*)",
        )
        if not chosen:
            return
        if self._on_remember_dir is not None:
            self._on_remember_dir(chosen[0])
        self.add_paths(chosen)

    def _prompt_add_folder(self) -> None:
        chosen = QFileDialog.getExistingDirectory(
            self,
            "Add ROM Definitions Folder",
            self._start_dir(),
        )
        if not chosen:
            return
        if self._on_remember_dir is not None:
            self._on_remember_dir(chosen)
        self.add_paths([chosen])

    def _default_pack_paths(self) -> list[Path]:
        if self._default_packs_provider is not None:
            try:
                return [Path(p) for p in self._default_packs_provider() if p is not None]
            except Exception:
                return []
        default_pack = default_definition_pack_path()
        return [default_pack] if default_pack is not None else []

    def _add_default_pack(self) -> None:
        defaults = self._default_pack_paths()
        if defaults:
            self.add_paths(defaults)

    def _on_item_changed(self, item: QTableWidgetItem) -> None:
        if self._updating_table or item.column() != 0:
            return
        row = item.row()
        enabled = item.checkState() == Qt.CheckState.Checked
        self._working_manager.set_enabled(row, enabled)
        self._reload_preview(select_row=row)

    def _reload_preview(self, *, select_row: int | None = None) -> None:
        pack, statuses = self._working_manager.load_all()
        self._updating_table = True
        try:
            self.table.setRowCount(len(statuses))
            for idx, st in enumerate(statuses):
                prio_item = QTableWidgetItem(f"#{idx + 1}")
                prio_item.setFlags(
                    Qt.ItemFlag.ItemIsEnabled
                    | Qt.ItemFlag.ItemIsSelectable
                    | Qt.ItemFlag.ItemIsUserCheckable
                )
                prio_item.setCheckState(
                    Qt.CheckState.Checked
                    if st.entry.enabled
                    else Qt.CheckState.Unchecked
                )
                self.table.setItem(idx, 0, prio_item)

                src_path = Path(st.entry.path)
                src_item = QTableWidgetItem(src_path.name or st.entry.path)
                src_item.setToolTip(st.entry.path)
                self.table.setItem(idx, 1, src_item)

                fmt_label = _FORMAT_LABELS.get(st.format_id, st.format_id or "--")
                self.table.setItem(idx, 2, QTableWidgetItem(fmt_label))

                self.table.setItem(idx, 3, QTableWidgetItem(str(st.rom_count)))

                if not st.entry.enabled:
                    status_txt = "Disabled"
                elif st.loaded:
                    if st.rom_count == 1 and st.rom_ids:
                        status_txt = f"OK ({st.rom_ids[0]})"
                    elif st.rom_count == 0:
                        status_txt = "OK (base only)"
                    else:
                        status_txt = "OK"
                else:
                    status_txt = f"Error: {st.error}"
                status_item = QTableWidgetItem(status_txt)
                if st.error and st.entry.enabled:
                    status_item.setToolTip(st.error)
                self.table.setItem(idx, 4, status_item)
        finally:
            self._updating_table = False

        if select_row is not None and 0 <= select_row < self.table.rowCount():
            self.table.selectRow(select_row)

        loaded_n = sum(1 for st in statuses if st.loaded)
        err_n = sum(1 for st in statuses if st.entry.enabled and not st.loaded)
        summary = f"Total: {len(pack.roms)} matchable ROM(s) across {loaded_n} active source(s)"
        if err_n:
            summary += f" · {err_n} source error(s)"
        self.summary_label.setText(summary)
        self._sync_buttons()

    def _sync_buttons(self) -> None:
        row = self.table.currentRow()
        count = self.table.rowCount()
        self.move_up_btn.setEnabled(row > 0)
        self.move_down_btn.setEnabled(0 <= row < count - 1)
        self.remove_btn.setEnabled(0 <= row < count)
        default_packs = self._default_pack_paths()
        if not default_packs:
            self.add_default_btn.setEnabled(False)
        else:
            import os

            existing_keys: set[str] = set()
            for e in self._working_manager.entries():
                try:
                    existing_keys.add(
                        os.path.normcase(str(Path(e.path).expanduser().resolve()))
                    )
                except OSError:
                    existing_keys.add(os.path.normcase(e.path))
            has_missing = False
            for dp in default_packs:
                try:
                    key = os.path.normcase(str(dp.expanduser().resolve()))
                except OSError:
                    key = os.path.normcase(str(dp))
                if key not in existing_keys:
                    has_missing = True
                    break
            self.add_default_btn.setEnabled(has_missing)


def format_hex_dump(
    base_addr: int,
    data: bytes,
    *,
    stock: bytes | None = None,
    bytes_per_row: int = 16,
) -> str:
    """Format raw ROM bytes into a classic hex + ASCII dump with optional stock diff markers."""
    if not data:
        return "(empty)"
    lines: list[str] = []
    for off in range(0, len(data), bytes_per_row):
        chunk = data[off : off + bytes_per_row]
        hex_parts: list[str] = []
        changed_here = False
        for i, byte in enumerate(chunk):
            pos = off + i
            if stock is not None and pos < len(stock) and stock[pos] != byte:
                hex_parts.append(f"{byte:02X}*")
                changed_here = True
            else:
                hex_parts.append(f"{byte:02X} ")
        hex_str = " ".join(hex_parts).ljust(bytes_per_row * 4 - 1)
        ascii_str = "".join(chr(b) if 32 <= b < 127 else "." for b in chunk)
        mark = "  <-- modified" if changed_here else ""
        lines.append(f"0x{base_addr + off:06X}  {hex_str}  |{ascii_str}|{mark}")
    return "\n".join(lines)


class TablePropertiesDialog(QDialog):
    """Table metadata properties and raw ROM hex inspector (#243)."""

    def __init__(
        self,
        session: RomSession,
        table_id: str,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._session = session
        self._table_id = table_id
        self._tbl = session.table(table_id)
        tbl = self._tbl

        self.setWindowTitle(f"Table Properties & Raw Hex — {tbl.name}")
        self.resize(700, 520)

        root = QVBoxLayout(self)
        tabs = QTabWidget(self)

        # Tab 1: Structured metadata
        prop_tab = QWidget(tabs)
        prop_layout = QVBoxLayout(prop_tab)
        meta_form = QFormLayout()
        meta_form.addRow("Name:", QLabel(tbl.name))
        meta_form.addRow("Table ID:", QLabel(tbl.id))
        meta_form.addRow("Category:", QLabel(tbl.category))
        meta_form.addRow("Type / User Level:", QLabel(f"{tbl.type} · Level {tbl.userlevel}"))
        if tbl.is_multi_segment_switch:
            addrs = ", ".join(
                f"0x{addr:06X}..0x{addr + seg_len - 1:06X} ({seg_len}B)"
                if seg_len > 1
                else f"0x{addr:06X} (1B)"
                for addr, seg_len in tbl.switch_regions
            )
            self.addresses_label = QLabel(addrs)
            self.addresses_label.setWordWrap(True)
            meta_form.addRow("ROM Address(es):", self.addresses_label)
            meta_form.addRow(
                "Storage:",
                QLabel(
                    f"{tbl.storage_type} ({tbl.endian}-endian, "
                    f"{len(tbl.switch_regions)} segments, {tbl.byte_length} bytes total)"
                ),
            )
        else:
            addrs = ", ".join(f"0x{a:06X}" for a in tbl.all_addresses)
            self.addresses_label = QLabel(addrs)
            meta_form.addRow("ROM Address(es):", self.addresses_label)
            mask_txt = f" · bit_mask=0x{tbl.bit_mask:X}" if tbl.bit_mask is not None else ""
            meta_form.addRow(
                "Storage:",
                QLabel(
                    f"{tbl.storage_type} ({tbl.endian}-endian, {tbl.element_width}B/elem"
                    f"{mask_txt}) · {tbl.rows}x{tbl.cols} ({tbl.byte_length} bytes)"
                ),
            )
        flags = [
            name
            for name, flag in (
                ("swap_xy", tbl.swap_xy),
                ("flip_x", tbl.flip_x),
                ("flip_y", tbl.flip_y),
            )
            if flag
        ]
        meta_form.addRow("Layout Flags:", QLabel(", ".join(flags) if flags else "none"))
        if tbl.is_switch or tbl.is_bitwise or tbl.storage_type == "bloblist":
            meta_form.addRow(
                "Encoding:",
                QLabel(f"{tbl.type} ({tbl.storage_type})"),
            )
        else:
            active_sc = session.active_scaling(tbl.id)
            meta_form.addRow(
                "Active Scaling:",
                QLabel(
                    f"{active_sc.units or 'raw'} · expr={active_sc.expression!r} · "
                    f"to_raw={active_sc.to_raw!r} · fmt={active_sc.format!r} · "
                    f"{'writable' if active_sc.is_writable else 'read-only'}"
                ),
            )
            if len(tbl.available_scalings) > 1:
                sc_list = ", ".join(
                    f"{s.units or s.name or 'raw'} ({s.expression})"
                    for s in tbl.available_scalings
                )
                meta_form.addRow("Available Scalings:", QLabel(sc_list))
        for ax_key, ax_label, ax in (("x", "X Axis", tbl.x_axis), ("y", "Y Axis", tbl.y_axis)):
            if ax is None:
                continue
            ax_sc = session.active_axis_scaling(tbl.id, ax_key)  # type: ignore[arg-type]
            if ax.kind == "rom" and ax.address is not None:
                ax_info = (
                    f"{ax.name} @ 0x{ax.address:06X} ({ax.storage_type} {ax.endian}, "
                    f"len={ax.length}, units={ax_sc.units or 'raw'})"
                )
            else:
                ax_info = f"{ax.name} (static, len={ax.length}, units={ax_sc.units or 'raw'})"
            meta_form.addRow(f"{ax_label}:", QLabel(ax_info))
        if tbl.description:
            desc = QLabel(tbl.description)
            desc.setWordWrap(True)
            meta_form.addRow("Description:", desc)
        prop_layout.addLayout(meta_form)
        prop_layout.addStretch(1)
        tabs.addTab(prop_tab, "Properties")

        # Tab 2: Raw Hex Inspector (primary table + optional axes)
        hex_tab = QWidget(tabs)
        hex_layout = QVBoxLayout(hex_tab)
        bar = QHBoxLayout()
        bar.addWidget(QLabel("Region:"))
        self.region_combo = QComboBox(hex_tab)
        self.region_combo.currentIndexChanged.connect(self._refresh_hex)
        bar.addWidget(self.region_combo, 1)

        self.source_combo = QComboBox(hex_tab)
        self.source_combo.addItem("Current (working)", "current")
        self.source_combo.addItem("Original (stock)", "stock")
        if session.has_compare:
            cmp_lbl = session.compare_label or "Compare ROM"
            self.source_combo.addItem(f"Compare ({cmp_lbl})", "compare")
        self.source_combo.currentIndexChanged.connect(self._on_source_changed)
        bar.addWidget(self.source_combo)
        hex_layout.addLayout(bar)

        self.hex_view = QPlainTextEdit(hex_tab)
        self.hex_view.setReadOnly(True)
        self.hex_view.setLineWrapMode(QPlainTextEdit.LineWrapMode.NoWrap)
        self.hex_view.setStyleSheet(f"font-family: {MONO_CSS}; font-size: 11px;")
        hex_layout.addWidget(self.hex_view, 1)
        tabs.addTab(hex_tab, "Raw Hex")

        root.addWidget(tabs, 1)
        btns = QDialogButtonBox(QDialogButtonBox.StandardButton.Close, self)
        btns.rejected.connect(self.accept)
        btns.accepted.connect(self.accept)
        root.addWidget(btns)

        self._rebuild_region_combo()
        self._refresh_hex()

    _MAX_RAW_HEX_BYTES = 16384

    def _active_hex_table(self) -> tuple[RomSession | None, TableDef | None]:
        source = self.source_combo.currentData() or "current"
        if source == "compare" and self._session.compare_session is not None:
            matched = self._session.find_compare_table(self._tbl.id)
            if matched is None:
                return (self._session.compare_session, None)
            return matched
        return (self._session, self._tbl)

    def _rebuild_region_combo(self) -> None:
        prev_region = self.region_combo.currentData()
        _sess, tbl = self._active_hex_table()
        self.region_combo.blockSignals(True)
        try:
            self.region_combo.clear()
            if tbl is not None:
                if tbl.is_multi_segment_switch:
                    for idx_seg, (seg_addr, seg_len) in enumerate(tbl.switch_regions):
                        self.region_combo.addItem(
                            f"Segment {idx_seg + 1} @ 0x{seg_addr:06X} ({seg_len}B)",
                            f"segment:{idx_seg}",
                        )
                else:
                    self.region_combo.addItem(
                        f"Table @ 0x{tbl.address:06X} ({tbl.byte_length}B)", "table"
                    )
                if tbl.x_axis is not None and tbl.x_axis.kind == "rom" and tbl.x_axis.address is not None:
                    self.region_combo.addItem(
                        f"X Axis @ 0x{tbl.x_axis.address:06X} ({tbl.x_axis.byte_length}B)", "x_axis"
                    )
                if tbl.y_axis is not None and tbl.y_axis.kind == "rom" and tbl.y_axis.address is not None:
                    self.region_combo.addItem(
                        f"Y Axis @ 0x{tbl.y_axis.address:06X} ({tbl.y_axis.byte_length}B)", "y_axis"
                    )
                idx = self.region_combo.findData(prev_region) if prev_region is not None else -1
                self.region_combo.setCurrentIndex(idx if idx >= 0 else 0)
        finally:
            self.region_combo.blockSignals(False)

    def _on_source_changed(self) -> None:
        self._rebuild_region_combo()
        self._refresh_hex()

    def _refresh_hex(self) -> None:
        region = self.region_combo.currentData() or "table"
        source = self.source_combo.currentData() or "current"
        sess, tbl = self._active_hex_table()
        if tbl is None:
            rid = sess.definition.rom_id.xmlid if sess is not None else "Compare ROM"
            self.hex_view.setPlainText(
                f"Table {self._tbl.name!r} has no name-matched counterpart in compare ROM {rid}."
            )
            return
        if isinstance(region, str) and region.startswith("segment:"):
            seg_idx = int(region.split(":", 1)[1])
            regions = tbl.switch_regions
            if 0 <= seg_idx < len(regions):
                addr, length = regions[seg_idx]
            else:
                addr = tbl.address
                length = tbl.byte_length
        elif region == "x_axis" and tbl.x_axis is not None and tbl.x_axis.address is not None:
            addr = tbl.x_axis.address
            length = tbl.x_axis.byte_length
        elif region == "y_axis" and tbl.y_axis is not None and tbl.y_axis.address is not None:
            addr = tbl.y_axis.address
            length = tbl.y_axis.byte_length
        elif tbl.is_multi_segment_switch and tbl.switch_regions:
            addr, length = tbl.switch_regions[0]
        else:
            addr = tbl.address
            length = tbl.byte_length
        try:
            if source == "compare" and self._session.compare_session is not None:
                assert sess is not None
                buf = sess.working
            else:
                buf = self._session._buffer(source)  # type: ignore[arg-type]
            if addr < 0 or addr + length > len(buf):
                self.hex_view.setPlainText(
                    f"Range [0x{addr:06X}, 0x{addr + length:06X}) out of bounds for buffer of {len(buf)} bytes."
                )
                return
            truncated = max(0, length - self._MAX_RAW_HEX_BYTES)
            show_len = min(length, self._MAX_RAW_HEX_BYTES)
            data = bytes(buf[addr : addr + show_len])
            stock = (
                bytes(self._session.stock_bytes[addr : addr + show_len])
                if source == "current" and addr + show_len <= len(self._session.stock_bytes)
                else None
            )
            text = format_hex_dump(addr, data, stock=stock)
            if truncated > 0:
                text += f"\n... truncated {truncated} remaining byte(s) (showing first {show_len} of {length} bytes)"
            self.hex_view.setPlainText(text)
        except (ValueError, IndexError) as exc:
            self.hex_view.setPlainText(f"Unable to read raw bytes: {exc}")
