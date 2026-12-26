"""ROM calibration editing dialogs: table math expressions and Axis Setup."""

from __future__ import annotations

import math
from typing import TYPE_CHECKING, Literal

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFormLayout,
    QGroupBox,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPushButton,
    QTableWidget,
    QTableWidgetItem,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from nulz.qt_ui.ui_ids import set_ui_ids
from nulz.rom.ops import (
    _parse_numeric_token,
    apply_pclink_math,
    preview_pclink_math,
)
from nulz.rom.tracker import TRAIL_LENGTH_CHOICES, RomLiveTracker

if TYPE_CHECKING:
    from collections.abc import Iterable

    from nulz.channels import ChannelCatalog
    from nulz.rom.engine import RomSession


AxisKey = Literal["x", "y"]


class PclinkMathDialog(QDialog):
    """Enter New Value dialog supporting math expressions (=+-*/% and c/r/t scopes)."""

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

        self.setWindowTitle(f"Enter New Value \u2014 {self._tbl.name}")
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

        set_ui_ids(
            (
                (self, "dialog.rom_math"),
                (self.expr_input, "dialog.rom_math.expr"),
                (self.status_label, "dialog.rom_math.status"),
                (self.preview_table, "dialog.rom_math.preview"),
                (self._ok_btn, "dialog.rom_math.ok_btn"),
            )
        )
        self._prefill_expression(initial_text)

    def _prefill_expression(self, initial_text: str | None) -> None:
        if initial_text is not None and initial_text:
            self.expr_input.setText(initial_text)
            self.expr_input.setCursorPosition(len(initial_text))
            return
        if not self._cells:
            return
        r0, c0 = self._cells[0]
        scaling = self._session.active_scaling(self._table_id)
        try:
            cur_val = self._session.read_cell(self._table_id, r0, c0)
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
            self.applied_count = apply_pclink_math(self._session, self._table_id, self._cells, text)
        except (ValueError, ZeroDivisionError, IndexError, OverflowError) as exc:
            QMessageBox.warning(self, "Invalid Expression", str(exc))
            return
        self.accept()


class AxisSetupDialog(QDialog):
    """Configure live telemetry channel bindings and optionally edit ROM axis breakpoints."""

    def __init__(  # noqa: PLR0913
        self,
        session: RomSession,
        tracker: RomLiveTracker,
        table_id: str,
        catalog: ChannelCatalog | None,
        parent: QWidget | None = None,
        *,
        allow_rom_edits: bool = True,
    ) -> None:
        super().__init__(parent)
        self._session = session
        self._tracker = tracker
        self._table_id = table_id
        self._tbl = session.table(table_id)
        self._catalog = catalog
        self._allow_rom_edits = allow_rom_edits
        self._interp_buttons: list[QPushButton] = []
        self._editable_tables: list[tuple[AxisKey, QTableWidget]] = []
        self._initial_axis_texts: dict[tuple[AxisKey, int], str] = {}

        self.setWindowTitle(f"Axis Setup \u2014 {self._tbl.name}")
        self.resize(640, 460)

        root = QVBoxLayout(self)
        root.setSpacing(8)

        shared_warnings, shared_other_count = self._shared_axis_info()
        self.shared_badge: QLabel | None = None
        if shared_warnings:
            root.addLayout(self._build_shared_header(shared_warnings, shared_other_count))

        self.tabs = QTabWidget(self)
        self.tabs.addTab(self._build_tracking_tab(), "Tracking")
        self.tabs.addTab(self._build_breakpoints_tab(shared_warnings), "ROM Breakpoints")
        root.addWidget(self.tabs, 1)

        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel,
            parent=self,
        )
        buttons.accepted.connect(self._save_and_accept)
        buttons.rejected.connect(self.reject)
        root.addWidget(buttons)
        set_ui_ids(
            (
                (self, "dialog.rom_axis"),
                (self.tabs, "dialog.rom_axis.tabs"),
                (self.x_combo, "dialog.rom_axis.x_combo"),
                (self.y_combo, "dialog.rom_axis.y_combo"),
                (self.overlay_combo, "dialog.rom_axis.overlay_combo"),
                (self.unlock_edit_check, "dialog.rom_axis.unlock_edit_check"),
                (self.x_table, "dialog.rom_axis.x_table"),
                (self.y_table, "dialog.rom_axis.y_table"),
            )
        )
        self._set_breakpoints_unlocked(unlocked=False)

    def _build_shared_header(
        self, shared_warnings: list[str], shared_other_count: int
    ) -> QHBoxLayout:
        hdr_row = QHBoxLayout()
        hdr_row.setContentsMargins(0, 0, 0, 0)
        hdr_row.setSpacing(8)
        tbl_lbl = QLabel(self._tbl.name, self)
        tbl_lbl.setProperty("role", "muted")
        hdr_row.addWidget(tbl_lbl, 1)
        plural = "s" if shared_other_count != 1 else ""
        self.shared_badge = QLabel(
            f"Shared axis ({shared_other_count} other table{plural})",
            self,
        )
        self.shared_badge.setProperty("role", "warn-pill")
        self.shared_badge.setToolTip("\n".join(shared_warnings))
        hdr_row.addWidget(self.shared_badge, 0)
        return hdr_row

    def _build_tracking_tab(self) -> QWidget:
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
        binding = self._tracker.binding_for(self._table_id)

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
        t_idx = self.trail_len_combo.findData(self._tracker.trail_length)
        if t_idx >= 0:
            self.trail_len_combo.setCurrentIndex(t_idx)
        bind_form.addRow("Snake Trail Length:", self.trail_len_combo)

        self.hit_mode_combo = QComboBox(track_tab)
        self.hit_mode_combo.addItem("Cadence (timed)", "cadence")
        self.hit_mode_combo.addItem("On cell entry", "on_entry")
        h_idx = self.hit_mode_combo.findData(self._tracker.hit_mode)
        if h_idx >= 0:
            self.hit_mode_combo.setCurrentIndex(h_idx)
        bind_form.addRow("Hit Count Mode:", self.hit_mode_combo)
        track_v.addWidget(bind_box)
        track_v.addStretch(1)
        return track_tab

    def _build_breakpoints_tab(self, shared_warnings: list[str]) -> QWidget:
        bp_tab = QWidget(self.tabs)
        bp_v = QVBoxLayout(bp_tab)
        bp_v.setSpacing(8)

        if shared_warnings:
            warn_lbl = QLabel("\n".join(shared_warnings), bp_tab)
            warn_lbl.setWordWrap(True)
            warn_lbl.setProperty("role", "warn-box")
            bp_v.addWidget(warn_lbl)

        self.unlock_edit_check = QCheckBox(
            "Unlock ROM axis breakpoint editing "
            "(writes ROM bytes at axis addresses; table dimensions do not change)",
            bp_tab,
        )
        self.unlock_edit_check.setChecked(False)
        self.unlock_edit_check.toggled.connect(
            lambda checked: self._set_breakpoints_unlocked(
                unlocked=bool(checked and self._allow_rom_edits)
            )
        )
        bp_v.addWidget(self.unlock_edit_check)
        if not self._allow_rom_edits:
            self.unlock_edit_check.setEnabled(False)
            self.unlock_edit_check.setToolTip("Switch to Current view to edit ROM axis breakpoints")
            ro_note = QLabel(
                "Switch to Current view to edit ROM axis breakpoints. "
                "Telemetry channel bindings on the Tracking tab remain editable.",
                bp_tab,
            )
            ro_note.setWordWrap(True)
            ro_note.setProperty("role", "muted")
            bp_v.addWidget(ro_note)

        axes_row = QHBoxLayout()
        self.x_table = self._build_axis_editor("x", axes_row)
        self.y_table = self._build_axis_editor("y", axes_row) if self._tbl.is_3d else None
        bp_v.addLayout(axes_row, 1)
        return bp_tab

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
                x_shared = other.x_axis is not None and bool(
                    ax_addrs & set(other.x_axis.all_addresses)
                )
                y_shared = other.y_axis is not None and bool(
                    ax_addrs & set(other.y_axis.all_addresses)
                )
                if x_shared or y_shared:
                    others.append(other.name)
                    unique_others.add(other.id)
            if others:
                shown = ", ".join(others[:4])
                extra = f" (+{len(others) - 4} more)" if len(others) > 4 else ""
                warnings.append(
                    f"Shared {axis_label} axis at 0x{ax.address:06X}: editing affects "
                    f"{len(others)} other table(s): {shown}{extra}."
                )
        return warnings, len(unique_others)

    def _shared_axis_warnings(self) -> list[str]:
        return self._shared_axis_info()[0]

    def _set_breakpoints_unlocked(self, *, unlocked: bool) -> None:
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
        if selected_key is not None and selected_key:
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

    def _build_axis_editor(self, axis: AxisKey, container: QHBoxLayout) -> QTableWidget | None:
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
        ax_scaling = self._session.active_axis_scaling(self._table_id, axis)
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
        try:
            values: list[float | str] = list(self._session.read_axis_values(self._table_id, axis))
        except (IndexError, ValueError):
            values = ["--"] * ax.length
        for idx, val in enumerate(values):
            idx_item = QTableWidgetItem(str(idx))
            idx_item.setFlags(idx_item.flags() & ~Qt.ItemFlag.ItemIsEditable)
            table.setItem(idx, 0, idx_item)
            text = ax_scaling.format_value(val) if isinstance(val, (int, float)) else str(val)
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

    def _interp_axis(self, axis: AxisKey, table: QTableWidget) -> None:
        rows = sorted({idx.row() for idx in table.selectedIndexes()})
        if len(rows) < 3:
            rows = list(range(table.rowCount()))
        if len(rows) < 3:
            return
        ax_scaling = self._session.active_axis_scaling(self._table_id, axis)
        first_item = table.item(rows[0], 1)
        last_item = table.item(rows[-1], 1)
        if first_item is None or last_item is None:
            return
        try:
            v0 = _parse_numeric_token(first_item.text(), scaling=ax_scaling)
            v1 = _parse_numeric_token(last_item.text(), scaling=ax_scaling)
        except ValueError:
            return
        for r in rows[1:-1]:
            item = table.item(r, 1)
            if item is None:
                continue
            t = (r - rows[0]) / (rows[-1] - rows[0])
            item.setText(ax_scaling.format_value(v0 + t * (v1 - v0)))

    def _collect_axis_updates(self, axis: AxisKey, table: QTableWidget) -> dict[int, float] | None:
        ax = self._tbl.x_axis if axis == "x" else self._tbl.y_axis
        if ax is None or not ax.is_editable:
            return {}
        updates: dict[int, float] = {}
        for r in range(table.rowCount()):
            item = table.item(r, 1)
            if item is None:
                continue
            cur_txt = item.text().strip()
            if cur_txt == self._initial_axis_texts.get((axis, r), "").strip():
                continue
            val = self._parse_and_validate_axis_value(axis, r, item.text(), cur_txt)
            if val is None:
                return None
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
                    return None
        return updates

    def _parse_and_validate_axis_value(
        self, axis: AxisKey, row: int, raw_text: str, stripped: str
    ) -> float | None:
        ax_scaling = self._session.active_axis_scaling(self._table_id, axis)
        try:
            val = _parse_numeric_token(stripped, scaling=ax_scaling)
        except ValueError:
            QMessageBox.warning(
                self,
                "Invalid Breakpoint",
                f"{axis.upper()} axis row {row} has invalid numeric value {raw_text!r}.",
            )
            return None
        if not ax_scaling.is_writable:
            QMessageBox.warning(
                self,
                "Read-Only Axis Scaling",
                f"{axis.upper()} axis scaling ({ax_scaling.units}) has no inverse expression.",
            )
            return None
        try:
            raw_check = ax_scaling.eng_to_raw(val)
        except (ValueError, ZeroDivisionError, OverflowError) as exc:
            QMessageBox.warning(
                self,
                "Invalid Breakpoint",
                f"{axis.upper()} axis row {row} cannot be encoded: {exc}",
            )
            return None
        if not math.isfinite(raw_check):
            QMessageBox.warning(
                self,
                "Invalid Breakpoint",
                f"{axis.upper()} axis row {row} cannot be encoded: non-finite raw value",
            )
            return None
        return val

    def _save_and_accept(self) -> None:
        # 1. Validate ALL modified editable ROM axis rows before committing anything.
        pending_axis_writes: list[tuple[AxisKey, dict[int, float]]] = []
        if self._allow_rom_edits and self.unlock_edit_check.isChecked():
            axis_tables: tuple[tuple[AxisKey, QTableWidget | None], ...] = (
                ("x", self.x_table),
                ("y", self.y_table),
            )
            for axis, table in axis_tables:
                if table is None:
                    continue
                updates = self._collect_axis_updates(axis, table)
                if updates is None:
                    return
                if updates:
                    pending_axis_writes.append((axis, updates))

        # 2. Commit axis writes (all pre-validated), rolling back nothing partially.
        for axis, updates in pending_axis_writes:
            try:
                self._session.write_axis_values(
                    self._table_id,
                    axis,
                    updates,
                    label=f"Edit {axis.upper()} axis ({self._tbl.name})",
                )
            except (ValueError, ZeroDivisionError, IndexError, OverflowError) as exc:
                QMessageBox.warning(self, "Axis Write Failed", str(exc))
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
