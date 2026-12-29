"""WidgetEditorDialog: configure widget type, channels, plot panes, options, and alerts."""

from __future__ import annotations

import uuid
from pathlib import Path
from typing import TYPE_CHECKING, cast

from PySide6.QtCore import QSignalBlocker, Qt
from PySide6.QtWidgets import (
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFormLayout,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QPushButton,
    QSizePolicy,
    QStackedWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from nulz.channels import (
    ALERT_OPS,
    DEFAULT_ALERT_MODE,
    RANGE_ALERT_OPS,
    AlertRule,
    ChannelCatalog,
    format_alert_rule,
    sanitize_alerts,
)
from nulz.qt_ui.dialogs._dialog_ids import attach_widget_editor_ui_ids
from nulz.qt_ui.dialogs._widget_editor_pages import (
    TIMER_PRESETS,
    build_options_pages,
    collect_widget_options,
)
from nulz.qt_ui.services import resolve_dialog_service
from nulz.qt_ui.theme import DARK_THEME, ThemeTokens, configure_form_layout
from nulz.qt_ui.widgets.note import (
    MAX_NOTE_IMAGES,
    encode_image_file_to_note_entry,
)
from nulz.workspace import (
    TimerRange,
    WidgetSpec,
    group_ids_by_unit,
    resolve_plot_panes,
    sanitize_timer_ranges,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence

    from PySide6.QtWidgets import QCheckBox, QDoubleSpinBox, QPlainTextEdit, QTableWidget

    from nulz.extensions import WidgetRegistry
    from nulz.qt_ui.services import DialogService

__all__ = ["TIMER_PRESETS", "WidgetEditorDialog"]

_PAGE_MAP: dict[str, int] = {
    "instrument": 0,
    "scale": 0,
    "plot": 1,
    "table": 2,
    "bars": 3,
    "timers": 4,
    "rom3d": 5,
    "rom2d": 5,
    "romparams": 5,
    "note": 6,
    "road_dyno": 7,
}


class WidgetEditorDialog(QDialog):
    """Add or edit a workbench widget, its bound channels, ROM table, options, and alerts."""

    spark_check: QCheckBox
    _scale_min_lbl: QLabel
    scale_min_edit: QLineEdit
    _scale_max_lbl: QLabel
    scale_max_edit: QLineEdit
    ymode_combo: QComboBox
    pane_table: QTableWidget
    tbl_paired: QCheckBox
    tbl_minmax: QCheckBox
    tbl_mean: QCheckBox
    tbl_spark: QCheckBox
    bars_orient: QComboBox
    bars_scale: QComboBox
    bars_min_spin: QDoubleSpinBox
    bars_max_spin: QDoubleSpinBox
    ranges_list: QListWidget
    from_spin: QDoubleSpinBox
    to_spin: QDoubleSpinBox
    rom_target_row: QWidget
    rom_table_combo: QComboBox
    rom_hint_label: QLabel
    note_markdown_edit: QPlainTextEdit
    note_images_list: QListWidget
    dyno_preset_combo: QComboBox
    _note_images: list[dict[str, str]]
    _dyno_initial_options: dict[str, object]
    _dyno_initial_preset: str
    _dyno_initial_is_custom: bool
    _dyno_profile_keys: frozenset[str]

    def __init__(  # noqa: PLR0913
        self,
        *,
        widget: WidgetSpec | None,
        catalog: ChannelCatalog,
        widget_registry: WidgetRegistry,
        colors: dict[str, str],
        theme: ThemeTokens = DARK_THEME,
        rom_tables: Sequence[tuple[str, str, str]] = (),
        on_pick_color: Callable[[str], str | None] | None = None,
        dialogs: DialogService | None = None,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._dialogs = dialogs
        self._editing = widget
        self._catalog = catalog
        self._registry = widget_registry
        self._colors = dict(colors)
        self._theme = theme
        self._rom_tables = list(rom_tables)
        self._on_pick_color = on_pick_color
        self.result_spec: WidgetSpec | None = None
        self.action_taken: str = "save"  # "save" | "duplicate" | "remove"

        self.setWindowTitle("Edit Widget" if widget is not None else "Add Widget")
        self.setMinimumWidth(620)

        self._selected_ids: list[str] = list(widget.ids) if widget is not None else []
        self._panes: list[list[str]] = (
            [list(p) for p in resolve_plot_panes(widget, catalog)]
            if widget is not None and widget.type == "plot"
            else ([list(self._selected_ids)] if self._selected_ids else [])
        )
        self._alerts: list[AlertRule] = list(widget.alerts) if widget is not None else []
        self._alert_mode: str = widget.alert_mode if widget is not None else DEFAULT_ALERT_MODE
        self._ranges: list[TimerRange] = (
            list(sanitize_timer_ranges(widget.options.get("ranges")))
            if widget is not None
            else [TimerRange(0.0, 100.0), TimerRange(100.0, 200.0)]
        )

        root = QVBoxLayout(self)
        root.setSpacing(8)
        root.addLayout(self._build_header(widget))
        root.addWidget(self._build_channels_box(), 1)

        self.options_stack = QStackedWidget(self)
        build_options_pages(self, widget)
        root.addWidget(self.options_stack)

        root.addWidget(self._build_alerts_box())

        self.error_label = QLabel("")
        self.error_label.setProperty("role", "error")
        root.addWidget(self.error_label)
        root.addWidget(self._build_dialog_buttons(widget))

        self._rebuild_channel_lists()
        self._rebuild_alerts()
        self._on_type_changed()
        attach_widget_editor_ui_ids(self)

    def _build_header(self, widget: WidgetSpec | None) -> QFormLayout:
        hdr = configure_form_layout(QFormLayout(), spacing=8)
        self.type_combo = QComboBox()
        for spec in self._registry.all():
            self.type_combo.addItem(spec.label, spec.type_id)
        if widget is not None:
            idx = self.type_combo.findData(widget.type)
            if idx >= 0:
                self.type_combo.setCurrentIndex(idx)
        self.type_combo.currentIndexChanged.connect(self._on_type_changed)
        hdr.addRow("Widget Type:", self.type_combo)

        initial_title = widget.title if widget is not None else ""
        if widget is not None and initial_title and self._is_auto_title(widget):
            initial_title = ""
        self.title_edit = QLineEdit(initial_title)
        self.title_edit.setPlaceholderText("Auto from channel or ROM table")
        hdr.addRow("Title:", self.title_edit)
        return hdr

    def _build_channels_box(self) -> QGroupBox:
        self.channels_box = QGroupBox("Channels", self)
        cbox = QVBoxLayout(self.channels_box)
        self.search_edit = QLineEdit()
        self.search_edit.setPlaceholderText("Search channels...")
        self.search_edit.textChanged.connect(self._rebuild_channel_lists)
        cbox.addWidget(self.search_edit)

        lists_row = QHBoxLayout()
        self.avail_list = QListWidget()
        self.avail_list.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.avail_list.setTextElideMode(Qt.TextElideMode.ElideRight)
        self.avail_list.itemDoubleClicked.connect(lambda _it: self._add_selected_channel())
        lists_row.addWidget(self.avail_list, 1)

        mid_btns = QVBoxLayout()
        add_ch_btn = QPushButton("->")
        add_ch_btn.setFixedWidth(48)
        add_ch_btn.clicked.connect(self._add_selected_channel)
        rem_ch_btn = QPushButton("<-")
        rem_ch_btn.setFixedWidth(48)
        rem_ch_btn.clicked.connect(self._remove_selected_channel)
        self.color_ch_btn = QPushButton("Color")
        self.color_ch_btn.setFixedWidth(48)
        self.color_ch_btn.setToolTip("Set color for selected channel")
        self.color_ch_btn.clicked.connect(self._pick_selected_channel_color)
        mid_btns.addStretch(1)
        mid_btns.addWidget(add_ch_btn)
        mid_btns.addWidget(rem_ch_btn)
        mid_btns.addSpacing(6)
        mid_btns.addWidget(self.color_ch_btn)
        mid_btns.addStretch(1)
        lists_row.addLayout(mid_btns)

        self.selected_list = QListWidget()
        self.selected_list.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.selected_list.setTextElideMode(Qt.TextElideMode.ElideRight)
        self.selected_list.itemDoubleClicked.connect(lambda _it: self._remove_selected_channel())
        lists_row.addWidget(self.selected_list, 1)
        cbox.addLayout(lists_row)
        return self.channels_box

    def _build_alerts_box(self) -> QGroupBox:
        self.alerts_box = QGroupBox("Alert Threshold Rules", self)
        abox = QVBoxLayout(self.alerts_box)
        mode_row = QHBoxLayout()
        mode_row.addWidget(QLabel("Trigger when:"))
        self.alert_mode_combo = QComboBox()
        self.alert_mode_combo.addItem("ANY rule matches (OR)", "any")
        self.alert_mode_combo.addItem("ALL rules match (AND)", "all")
        mode_idx = self.alert_mode_combo.findData(self._alert_mode)
        if mode_idx >= 0:
            self.alert_mode_combo.setCurrentIndex(mode_idx)
        mode_row.addWidget(self.alert_mode_combo)
        mode_row.addStretch(1)
        abox.addLayout(mode_row)
        self.alerts_list = QListWidget()
        self.alerts_list.setMaximumHeight(68)
        abox.addWidget(self.alerts_list)
        arow = QHBoxLayout()
        self.alert_ch_combo = QComboBox()
        self.alert_op_combo = QComboBox()
        for op in ALERT_OPS:
            self.alert_op_combo.addItem(op, op)
        gt_idx = self.alert_op_combo.findData(">")
        if gt_idx >= 0:
            self.alert_op_combo.setCurrentIndex(gt_idx)
        self.alert_op_combo.currentIndexChanged.connect(self._sync_alert_inputs)
        self.alert_val_edit = QLineEdit()
        self.alert_val_edit.setPlaceholderText("Threshold (e.g. 95 or ACTIVE)")
        self._alert_range_sep = QLabel("..")
        self.alert_val_max_edit = QLineEdit()
        self.alert_val_max_edit.setPlaceholderText("Max (e.g. 30)")
        add_alert_btn = QPushButton("Add Rule")
        add_alert_btn.clicked.connect(self._add_alert)
        del_alert_btn = QPushButton("Remove")
        del_alert_btn.clicked.connect(self._remove_alert)
        arow.addWidget(self.alert_ch_combo, 1)
        arow.addWidget(self.alert_op_combo)
        arow.addWidget(self.alert_val_edit, 1)
        arow.addWidget(self._alert_range_sep)
        arow.addWidget(self.alert_val_max_edit, 1)
        arow.addWidget(add_alert_btn)
        arow.addWidget(del_alert_btn)
        abox.addLayout(arow)
        self._sync_alert_inputs()
        return self.alerts_box

    def _sync_alert_inputs(self) -> None:
        op = str(self.alert_op_combo.currentData() or ">")
        is_range = op in RANGE_ALERT_OPS
        self._alert_range_sep.setVisible(is_range)
        self.alert_val_max_edit.setVisible(is_range)
        if is_range:
            self.alert_val_edit.setPlaceholderText("Min (e.g. 15.5)")
        else:
            self.alert_val_edit.setPlaceholderText("Threshold (e.g. 95 or ACTIVE)")

    def _build_dialog_buttons(self, widget: WidgetSpec | None) -> QDialogButtonBox:
        box = QDialogButtonBox(QDialogButtonBox.StandardButton.Cancel, self)
        if widget is not None:
            self.dup_btn = box.addButton("Duplicate", QDialogButtonBox.ButtonRole.ActionRole)
            self.dup_btn.clicked.connect(self._on_duplicate)
            self.remove_btn = box.addButton("Remove", QDialogButtonBox.ButtonRole.DestructiveRole)
            self.remove_btn.clicked.connect(self._on_remove)
        self.save_btn = box.addButton(
            "Save" if widget is not None else "Add Widget",
            QDialogButtonBox.ButtonRole.AcceptRole,
        )
        self.save_btn.setDefault(True)
        self.save_btn.clicked.connect(self._on_save)
        box.rejected.connect(self.reject)
        return box

    def _rebuild_note_images(self) -> None:
        self.note_images_list.clear()
        for entry in self._note_images:
            name = entry.get("name", entry.get("id", "image"))
            img_id = entry.get("id", "")
            lbl = f"{name}  (note-img://{img_id})"
            item = QListWidgetItem(lbl)
            item.setData(Qt.ItemDataRole.UserRole, img_id)
            self.note_images_list.addItem(item)

    def _note_add_image(self) -> None:
        files, _ = resolve_dialog_service(self, self._dialogs).open_files(
            self,
            "Insert Image into Note",
            "",
            "Images (*.png *.jpg *.jpeg *.webp *.bmp *.gif)",
        )
        for f in files:
            if len(self._note_images) >= MAX_NOTE_IMAGES:
                break
            entry = encode_image_file_to_note_entry(Path(f))
            if entry is not None:
                self._note_images.append(entry)
                cur = self.note_markdown_edit.toPlainText()
                prefix = "\n" if (cur and not cur.endswith("\n")) else ""
                self.note_markdown_edit.setPlainText(
                    f"{cur}{prefix}![{entry['name']}](note-img://{entry['id']})\n"
                )
        self._rebuild_note_images()

    def _note_remove_image(self) -> None:
        item = cast("QListWidgetItem | None", self.note_images_list.currentItem())
        if item is None:
            return
        img_id = item.data(Qt.ItemDataRole.UserRole)
        self._note_images = [e for e in self._note_images if e.get("id") != img_id]
        self._rebuild_note_images()

    def _sync_bars_fixed_inputs(self) -> None:
        is_fixed = str(self.bars_scale.currentData()) == "fixed"
        self.bars_min_spin.setEnabled(is_fixed)
        self.bars_max_spin.setEnabled(is_fixed)

    def _is_auto_title(self, widget: WidgetSpec) -> bool:
        title = (widget.title or "").strip()
        if not title:
            return True
        if widget.type == "timers" and title == "Acceleration Timers":
            return True
        if widget.type in {"rom3d", "rom2d"}:
            cur_tid = str(widget.options.get("table_id", ""))
            if any(tid == cur_tid and title == name for tid, name, _kind in self._rom_tables):
                return True
        if widget.ids and title == self._catalog.label_for(widget.ids[0]):
            return True
        spec = self._registry.get(widget.type)
        return spec is not None and title == spec.label

    def _compute_auto_title(self) -> str:
        wtype = self._current_type()
        w_spec = self._registry.get(wtype)
        if wtype == "timers":
            return "Acceleration Timers"
        if wtype in {"rom3d", "rom2d"} and self.rom_table_combo.currentText():
            return self.rom_table_combo.currentText()
        if self._selected_ids and (w_spec is None or w_spec.requires_channels):
            return self._catalog.label_for(self._selected_ids[0])
        return w_spec.label if w_spec is not None else wtype.title()

    def _update_auto_title_placeholder(self) -> None:
        auto = self._compute_auto_title()
        self.title_edit.setPlaceholderText(
            f"Auto: {auto}" if auto else "Auto from channel or ROM table"
        )

    def _populate_rom_tables(self, wtype: str) -> None:
        want = "3D" if wtype == "rom3d" else ("2D" if wtype == "rom2d" else "")
        with QSignalBlocker(self.rom_table_combo):
            self.rom_table_combo.clear()
            if not want:
                self.rom_target_row.hide()
                self.rom_hint_label.setText(
                    "Displays all scalar, switch, and bitwise calibration parameters "
                    "from the open ROM."
                )
                self._update_auto_title_placeholder()
                return
            self.rom_target_row.show()
            matching = [(tid, name) for tid, name, kind in self._rom_tables if kind == want]
            for tid, name in matching:
                self.rom_table_combo.addItem(name, tid)
            cur_tid = (
                str(self._editing.options.get("table_id", ""))
                if self._editing is not None and self._editing.type == wtype
                else ""
            )
            if cur_tid:
                idx = self.rom_table_combo.findData(cur_tid)
                if idx >= 0:
                    self.rom_table_combo.setCurrentIndex(idx)
                else:
                    self.rom_table_combo.addItem(f"{cur_tid} (not in open ROM)", cur_tid)
                    self.rom_table_combo.setCurrentIndex(self.rom_table_combo.count() - 1)
        self._update_auto_title_placeholder()
        if matching:
            self.rom_hint_label.setText(
                f"{len(matching)} {want} table(s) available in the open ROM."
            )
        else:
            self.rom_hint_label.setText(
                f"No ROM loaded yet. Open a ROM (.bin) to bind this {want} map widget."
            )

    def _current_type(self) -> str:
        return str(self.type_combo.currentData())

    def _on_type_changed(self) -> None:
        wtype = self._current_type()
        spec = self._registry.get(wtype)
        needs_ch = spec.requires_channels if spec is not None else True
        self.channels_box.setVisible(needs_ch)
        self.alerts_box.setVisible(spec.supports_alerts if spec is not None else True)
        if spec is not None and spec.max_channels == 1 and len(self._selected_ids) > 1:
            self._selected_ids = self._selected_ids[:1]
            self._rebuild_channel_lists()
        page_idx = _PAGE_MAP.get(wtype, 0)
        self.options_stack.setCurrentIndex(page_idx)
        # Keep stacked options tightly sized to the active page only (no ghost vertical gaps).
        for idx in range(self.options_stack.count()):
            page_w = self.options_stack.widget(idx)
            if page_w is not None:
                if idx == page_idx:
                    page_w.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)
                else:
                    page_w.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Ignored)
        self._sync_scale_controls(wtype)
        if wtype in {"rom3d", "rom2d", "romparams"}:
            self._populate_rom_tables(wtype)
        else:
            self._update_auto_title_placeholder()
        self._update_panes_summary()
        self._rebuild_alert_channel_combo()
        self.options_stack.updateGeometry()
        self.adjustSize()

    def _sync_scale_controls(self, wtype: str) -> None:
        if wtype == "instrument":
            self.spark_check.show()
            self._scale_min_lbl.hide()
            self.scale_min_edit.hide()
            self._scale_max_lbl.hide()
            self.scale_max_edit.hide()
        elif wtype == "scale":
            self.spark_check.hide()
            self._scale_min_lbl.show()
            self.scale_min_edit.show()
            self._scale_max_lbl.show()
            self.scale_max_edit.show()

    def _pick_selected_channel_color(self) -> None:
        selected = cast("QListWidgetItem | None", self.selected_list.currentItem())
        item = (
            selected
            if selected is not None
            else cast("QListWidgetItem | None", self.avail_list.currentItem())
        )
        if item is None:
            return
        key = item.data(Qt.ItemDataRole.UserRole)
        if not isinstance(key, str) or not key:
            return
        if self._on_pick_color is not None:
            new_spec = self._on_pick_color(key)
            if new_spec is not None and new_spec:
                self._colors[key] = new_spec
                self._rebuild_channel_lists()

    def _assign_channel_pane(self, ch_key: str, target_pane: int) -> None:
        for pane in self._panes:
            if ch_key in pane:
                pane.remove(ch_key)
        if target_pane < 0 or target_pane >= len(self._panes):
            self._panes.append([ch_key])
        else:
            self._panes[target_pane].append(ch_key)
        self._panes = [p for p in self._panes if p]
        self._update_panes_summary()

    def _add_preset_range(self, lo: float, hi: float) -> None:
        for existing in self._ranges:
            if abs(existing.from_kph - lo) < 1e-6 and abs(existing.to_kph - hi) < 1e-6:
                return
        self._ranges.append(TimerRange(lo, hi))
        self._rebuild_ranges()

    def _on_duplicate(self) -> None:
        self.action_taken = "duplicate"
        self.accept()

    def _on_remove(self) -> None:
        self.action_taken = "remove"
        self.accept()

    def _rebuild_channel_lists(self) -> None:
        needle = self.search_edit.text().strip().lower()
        self.avail_list.clear()
        for spec in self._catalog:
            if spec.key in self._selected_ids:
                continue
            if (
                needle
                and needle not in spec.label.lower()
                and needle not in spec.key.lower()
                and needle not in spec.alias.lower()
            ):
                continue
            text = f"■ {spec.label} ({spec.unit})" if spec.unit else f"■ {spec.label}"
            item = QListWidgetItem(text)
            item.setData(Qt.ItemDataRole.UserRole, spec.key)
            item.setForeground(self._theme.trace_color(self._colors.get(spec.key)))
            self.avail_list.addItem(item)

        self.selected_list.clear()
        for key in self._selected_ids:
            spec = self._catalog.get(key)
            lbl = spec.label if spec is not None else key
            item = QListWidgetItem(f"■ {lbl}")
            item.setData(Qt.ItemDataRole.UserRole, key)
            item.setForeground(self._theme.trace_color(self._colors.get(key)))
            self.selected_list.addItem(item)
        self._rebuild_alert_channel_combo()
        self._update_panes_summary()

    def _add_selected_channel(self) -> None:
        item = cast("QListWidgetItem | None", self.avail_list.currentItem())
        if item is None:
            return
        key = item.data(Qt.ItemDataRole.UserRole)
        if not isinstance(key, str):
            return
        w_spec = self._registry.get(self._current_type())
        if w_spec is not None and w_spec.max_channels == 1:
            self._selected_ids = [key]
        elif key not in self._selected_ids:
            self._selected_ids.append(key)
        self._sync_panes_with_ids()
        self._rebuild_channel_lists()

    def _remove_selected_channel(self) -> None:
        item = cast("QListWidgetItem | None", self.selected_list.currentItem())
        if item is None:
            return
        key = item.data(Qt.ItemDataRole.UserRole)
        if key in self._selected_ids:
            self._selected_ids.remove(key)
            self._sync_panes_with_ids()
            self._rebuild_channel_lists()

    def _sync_panes_with_ids(self) -> None:
        draft = WidgetSpec(
            id=self._editing.id if self._editing is not None else "w-draft",
            type="plot",
            title="",
            ids=tuple(self._selected_ids),
            x=0,
            y=0,
            w=12,
            h=6,
            options={"panes": [list(p) for p in self._panes]},
        )
        self._panes = [list(p) for p in resolve_plot_panes(draft, self._catalog)]

    def _panes_combine(self) -> None:
        self._panes = [list(self._selected_ids)] if self._selected_ids else []
        self._update_panes_summary()

    def _panes_separate(self) -> None:
        self._panes = [[k] for k in self._selected_ids]
        self._update_panes_summary()

    def _panes_by_unit(self) -> None:
        groups = group_ids_by_unit(self._selected_ids, self._catalog)
        self._panes = [list(g) for g in groups]
        self._update_panes_summary()

    def _update_panes_summary(self) -> None:
        self.pane_table.setRowCount(0)
        if not self._selected_ids:
            return
        pane_lookup: dict[str, int] = {}
        for idx, pane in enumerate(self._panes):
            for key in pane:
                pane_lookup[key] = idx
        pane_count = max(1, len(self._panes))
        self.pane_table.setRowCount(len(self._selected_ids))
        for row, ch_key in enumerate(self._selected_ids):
            cur_pane = pane_lookup.get(ch_key, 0)
            spec = self._catalog.get(ch_key)
            unit_sfx = f" ({spec.unit})" if (spec is not None and spec.unit) else ""
            item = QTableWidgetItem(f"{self._catalog.label_for(ch_key)}{unit_sfx}")
            item.setForeground(self._theme.trace_color(self._colors.get(ch_key)))
            self.pane_table.setItem(row, 0, item)

            combo = QComboBox(self.pane_table)
            for p_idx in range(pane_count):
                combo.addItem(f"Pane {p_idx + 1}", p_idx)
            combo.addItem("+ New Pane", -1)
            c_idx = combo.findData(cur_pane)
            if c_idx >= 0:
                combo.setCurrentIndex(c_idx)
            combo.currentIndexChanged.connect(
                lambda _i, k=ch_key, cb=combo: self._assign_channel_pane(k, int(cb.currentData()))
            )
            self.pane_table.setCellWidget(row, 1, combo)
            self.pane_table.setRowHeight(row, 26)
        visible_rows = min(4, max(1, len(self._selected_ids)))
        self.pane_table.setFixedHeight(26 + visible_rows * 26 + 4)

    def _rebuild_ranges(self) -> None:
        self.ranges_list.clear()
        for tr in self._ranges:
            self.ranges_list.addItem(f"{tr.from_kph:g} - {tr.to_kph:g} km/h")

    def _add_timer_range(self) -> None:
        lo, hi = float(self.from_spin.value()), float(self.to_spin.value())
        if hi <= lo:
            self.error_label.setText("End speed must exceed start speed.")
            return
        self.error_label.setText("")
        self._ranges.append(TimerRange(lo, hi))
        self._rebuild_ranges()

    def _remove_timer_range(self) -> None:
        row = self.ranges_list.currentRow()
        if 0 <= row < len(self._ranges) and len(self._ranges) > 1:
            self._ranges.pop(row)
            self._rebuild_ranges()

    def _rebuild_alert_channel_combo(self) -> None:
        prev = self.alert_ch_combo.currentData()
        self.alert_ch_combo.clear()
        for key in self._selected_ids:
            self.alert_ch_combo.addItem(self._catalog.label_for(key), key)
        self.alert_ch_combo.addItem("Any channel (*)", "*")
        if prev is not None and prev != "*":
            idx = self.alert_ch_combo.findData(prev)
            if idx >= 0:
                self.alert_ch_combo.setCurrentIndex(idx)
                return
        if self._selected_ids:
            self.alert_ch_combo.setCurrentIndex(0)

    def _rebuild_alerts(self) -> None:
        self.alerts_list.clear()
        for rule in self._alerts:
            ch_lbl = "Any" if rule.channel == "*" else self._catalog.label_for(rule.channel)
            self.alerts_list.addItem(format_alert_rule(rule, ch_lbl))

    def _add_alert(self) -> None:
        ch = str(self.alert_ch_combo.currentData() or "*")
        op = str(self.alert_op_combo.currentData() or ">")
        val = self.alert_val_edit.text().strip()
        raw_rule: dict[str, str] = {"channel": ch, "op": op, "value": val}
        if op in RANGE_ALERT_OPS:
            raw_rule["value_max"] = self.alert_val_max_edit.text().strip()
        cleaned = sanitize_alerts([raw_rule])
        if not cleaned:
            if op in RANGE_ALERT_OPS:
                self.error_label.setText("Enter valid numeric min and max bounds (min <= max).")
            else:
                self.error_label.setText("Enter a valid alert threshold value.")
            return
        self.error_label.setText("")
        self._alerts.append(cleaned[0])
        self.alert_val_edit.clear()
        self.alert_val_max_edit.clear()
        self._rebuild_alerts()

    def _remove_alert(self) -> None:
        row = self.alerts_list.currentRow()
        if 0 <= row < len(self._alerts):
            self._alerts.pop(row)
            self._rebuild_alerts()

    def _on_save(self) -> None:
        wtype = self._current_type()
        w_spec = self._registry.get(wtype)
        if w_spec is not None and w_spec.requires_channels and not self._selected_ids:
            self.error_label.setText("Select at least one channel for this widget.")
            return
        title = self.title_edit.text().strip()
        if not title:
            title = "" if wtype in {"rom3d", "rom2d"} else self._compute_auto_title()

        options = collect_widget_options(self, wtype)
        self.action_taken = "save"

        if self._editing is not None:
            wid = self._editing.id
            x, y, w, h = self._editing.x, self._editing.y, self._editing.w, self._editing.h
        else:
            wid = f"w-{uuid.uuid4().hex[:8]}"
            x, y = 0, 0
            w = w_spec.default_w if w_spec is not None else 8
            h = w_spec.default_h if w_spec is not None else 5

        self.result_spec = WidgetSpec(
            id=wid,
            type=wtype,
            title=title,
            ids=() if wtype in {"timers", "note", "road_dyno"} else tuple(self._selected_ids),
            x=x,
            y=y,
            w=w,
            h=h,
            options=options,
        )
        self.accept()
