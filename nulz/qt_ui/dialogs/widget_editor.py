"""WidgetEditorDialog: configure widget type, channels, plot panes, table/bars/timers options, and alerts."""

from __future__ import annotations

import copy
from pathlib import Path
from typing import Callable, Sequence
import uuid

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QDoubleSpinBox,
    QFileDialog,
    QFormLayout,
    QGroupBox,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QPlainTextEdit,
    QPushButton,
    QSizePolicy,
    QStackedWidget,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from tools.can_dashboard.channels import (
    ALERT_OPS,
    AlertRule,
    ChannelCatalog,
    sanitize_alerts,
)
from tools.can_dashboard.extensions import WidgetRegistry
from tools.can_dashboard.qt_ui.theme import DARK_THEME, ThemeTokens, configure_form_layout
from tools.can_dashboard.workspace import (
    TimerRange,
    WidgetSpec,
    group_ids_by_unit,
    resolve_plot_panes,
    sanitize_timer_ranges,
)

TIMER_PRESETS: tuple[tuple[str, float, float], ...] = (
    ("+ 0-60", 0.0, 60.0),
    ("+ 0-100", 0.0, 100.0),
    ("+ 60-120", 60.0, 120.0),
    ("+ 100-200", 100.0, 200.0),
    ("+ 0-200", 0.0, 200.0),
)


class WidgetEditorDialog(QDialog):
    """Add or edit a workbench widget, its bound channels, ROM table, type-specific options, and alerts."""

    def __init__(
        self,
        *,
        widget: WidgetSpec | None,
        catalog: ChannelCatalog,
        widget_registry: WidgetRegistry,
        colors: dict[str, str],
        theme: ThemeTokens = DARK_THEME,
        rom_tables: Sequence[tuple[str, str, str]] = (),
        on_pick_color: Callable[[str], str | None] | None = None,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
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
        self._ranges: list[TimerRange] = (
            list(sanitize_timer_ranges(widget.options.get("ranges")))
            if widget is not None
            else [TimerRange(0.0, 100.0), TimerRange(100.0, 200.0)]
        )

        root = QVBoxLayout(self)
        root.setSpacing(8)

        # Header fields: Type & Title
        hdr = configure_form_layout(QFormLayout(), spacing=8)
        self.type_combo = QComboBox()
        for spec in widget_registry.all():
            self.type_combo.addItem(spec.label, spec.type_id)
        if widget is not None:
            idx = self.type_combo.findData(widget.type)
            if idx >= 0:
                self.type_combo.setCurrentIndex(idx)
        self.type_combo.currentIndexChanged.connect(self._on_type_changed)
        hdr.addRow("Widget Type:", self.type_combo)

        initial_title = widget.title if widget is not None else ""
        if widget is not None and initial_title:
            if self._is_auto_title(widget):
                initial_title = ""
        self.title_edit = QLineEdit(initial_title)
        self.title_edit.setPlaceholderText("Auto from channel or ROM table")
        hdr.addRow("Title:", self.title_edit)
        root.addLayout(hdr)

        # Channel selector (hidden for timers and calibration widgets)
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
        root.addWidget(self.channels_box, 1)

        # Type-specific options stack
        self.options_stack = QStackedWidget(self)
        self._build_options_pages(widget)
        root.addWidget(self.options_stack)

        # Alert rules
        self.alerts_box = QGroupBox("Alert Threshold Rules", self)
        abox = QVBoxLayout(self.alerts_box)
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
        self.alert_val_edit = QLineEdit()
        self.alert_val_edit.setPlaceholderText("Threshold (e.g. 95 or ACTIVE)")
        add_alert_btn = QPushButton("Add Rule")
        add_alert_btn.clicked.connect(self._add_alert)
        del_alert_btn = QPushButton("Remove")
        del_alert_btn.clicked.connect(self._remove_alert)
        arow.addWidget(self.alert_ch_combo, 1)
        arow.addWidget(self.alert_op_combo)
        arow.addWidget(self.alert_val_edit, 1)
        arow.addWidget(add_alert_btn)
        arow.addWidget(del_alert_btn)
        abox.addLayout(arow)
        root.addWidget(self.alerts_box)

        self.error_label = QLabel("")
        self.error_label.setProperty("role", "error")
        root.addWidget(self.error_label)

        box = QDialogButtonBox(QDialogButtonBox.StandardButton.Cancel, self)
        if widget is not None:
            self.dup_btn = box.addButton("Duplicate", QDialogButtonBox.ButtonRole.ActionRole)
            self.dup_btn.clicked.connect(self._on_duplicate)
            self.remove_btn = box.addButton("Remove", QDialogButtonBox.ButtonRole.DestructiveRole)
            self.remove_btn.clicked.connect(self._on_remove)
        save_btn = box.addButton(
            "Save" if widget is not None else "Add Widget",
            QDialogButtonBox.ButtonRole.AcceptRole,
        )
        save_btn.setDefault(True)
        save_btn.clicked.connect(self._on_save)
        box.rejected.connect(self.reject)
        root.addWidget(box)

        self._rebuild_channel_lists()
        self._rebuild_alerts()
        self._on_type_changed()

    def _build_options_pages(self, widget: WidgetSpec | None) -> None:
        opts = widget.options if widget is not None else {}

        # Page 0: Number / Scale
        num_page = QWidget()
        nbox = QHBoxLayout(num_page)
        nbox.setContentsMargins(0, 4, 0, 4)
        nbox.setSpacing(8)
        self.spark_check = QCheckBox("Show sparkline")
        spark_on = opts.get("face", "history") != "plain" and bool(opts.get("sparkline", True))
        self.spark_check.setChecked(spark_on)
        nbox.addWidget(self.spark_check)
        self._scale_min_lbl = QLabel("Scale Min:")
        nbox.addWidget(self._scale_min_lbl)
        self.scale_min_edit = QLineEdit("" if opts.get("min") is None else str(opts.get("min")))
        self.scale_min_edit.setPlaceholderText("auto")
        self.scale_min_edit.setMaximumWidth(110)
        nbox.addWidget(self.scale_min_edit)
        self._scale_max_lbl = QLabel("Max:")
        nbox.addWidget(self._scale_max_lbl)
        self.scale_max_edit = QLineEdit("" if opts.get("max") is None else str(opts.get("max")))
        self.scale_max_edit.setPlaceholderText("auto")
        self.scale_max_edit.setMaximumWidth(110)
        nbox.addWidget(self.scale_max_edit)
        nbox.addStretch(1)
        self.options_stack.addWidget(num_page)

        # Page 1: Time plot
        plot_page = QWidget()
        pouter = QVBoxLayout(plot_page)
        pouter.setContentsMargins(0, 2, 0, 2)
        pbox_group = QGroupBox("Plot Layout && Panes", plot_page)
        pbox = QVBoxLayout(pbox_group)
        pbox.setSpacing(6)
        prow1 = QHBoxLayout()
        prow1.setSpacing(6)
        prow1.addWidget(QLabel("Y-Axis"))
        self.ymode_combo = QComboBox()
        for val, lbl in (("auto", "Shared Auto"), ("dual", "Dual-Y"), ("normalized", "Normalized 0-100%")):
            self.ymode_combo.addItem(lbl, val)
        y_idx = self.ymode_combo.findData(opts.get("yMode", "auto"))
        if y_idx >= 0:
            self.ymode_combo.setCurrentIndex(y_idx)
        prow1.addWidget(self.ymode_combo)
        prow1.addStretch(1)
        combine_btn = QPushButton("1 Pane")
        combine_btn.setToolTip("Combine all channels into a single pane")
        combine_btn.clicked.connect(self._panes_combine)
        sep_btn = QPushButton("Split")
        sep_btn.setToolTip("Place each channel in its own pane")
        sep_btn.clicked.connect(self._panes_separate)
        unit_btn = QPushButton("By Unit")
        unit_btn.setToolTip("Group channels that share the same unit into panes")
        unit_btn.clicked.connect(self._panes_by_unit)
        prow1.addWidget(combine_btn)
        prow1.addWidget(sep_btn)
        prow1.addWidget(unit_btn)
        pbox.addLayout(prow1)

        self.pane_table = QTableWidget(0, 2, pbox_group)
        self.pane_table.setHorizontalHeaderLabels(["Channel", "Pane"])
        self.pane_table.horizontalHeader().setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        self.pane_table.horizontalHeader().setSectionResizeMode(1, QHeaderView.ResizeMode.Fixed)
        self.pane_table.setColumnWidth(1, 124)
        self.pane_table.verticalHeader().setVisible(False)
        self.pane_table.setSelectionMode(QTableWidget.SelectionMode.NoSelection)
        self.pane_table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self.pane_table.setMaximumHeight(112)
        pbox.addWidget(self.pane_table)
        pouter.addWidget(pbox_group)
        self.options_stack.addWidget(plot_page)

        # Page 2: Channel table
        tbl_page = QWidget()
        tbox = QHBoxLayout(tbl_page)
        self.tbl_paired = QCheckBox("Pair B1 / B2")
        self.tbl_paired.setChecked(bool(opts.get("paired", False)))
        self.tbl_minmax = QCheckBox("Min / Max")
        self.tbl_minmax.setChecked(bool(opts.get("extrema", opts.get("minMax", False))))
        self.tbl_mean = QCheckBox("Mean")
        self.tbl_mean.setChecked(bool(opts.get("mean", False)))
        self.tbl_spark = QCheckBox("History sparkline")
        self.tbl_spark.setChecked(bool(opts.get("history", opts.get("sparkline", False))))
        for cb in (self.tbl_paired, self.tbl_minmax, self.tbl_mean, self.tbl_spark):
            tbox.addWidget(cb)
        tbox.addStretch(1)
        self.options_stack.addWidget(tbl_page)

        # Page 3: Combined bars
        bars_page = QWidget()
        bbox = QHBoxLayout(bars_page)
        bbox.addWidget(QLabel("Orientation"))
        self.bars_orient = QComboBox()
        self.bars_orient.addItem("Vertical Columns", "vertical")
        self.bars_orient.addItem("Horizontal Bars", "horizontal")
        o_idx = self.bars_orient.findData(opts.get("orientation", "vertical"))
        if o_idx >= 0:
            self.bars_orient.setCurrentIndex(o_idx)
        bbox.addWidget(self.bars_orient)
        bbox.addWidget(QLabel("Scale"))
        self.bars_scale = QComboBox()
        self.bars_scale.addItem("Auto Shared", "auto")
        self.bars_scale.addItem("Per-Channel", "per-channel")
        self.bars_scale.addItem("Fixed", "fixed")
        raw_scale = str(opts.get("scaleMode", opts.get("scale_mode", "auto")))
        if raw_scale == "per_channel":
            raw_scale = "per-channel"
        s_idx = self.bars_scale.findData(raw_scale)
        if s_idx >= 0:
            self.bars_scale.setCurrentIndex(s_idx)
        self.bars_scale.currentIndexChanged.connect(self._sync_bars_fixed_inputs)
        bbox.addWidget(self.bars_scale)

        bbox.addWidget(QLabel("Min"))
        self.bars_min_spin = QDoubleSpinBox()
        self.bars_min_spin.setRange(-100000.0, 100000.0)
        self.bars_min_spin.setDecimals(2)
        self.bars_min_spin.setValue(float(opts.get("min", 0.0)))
        bbox.addWidget(self.bars_min_spin)

        bbox.addWidget(QLabel("Max"))
        self.bars_max_spin = QDoubleSpinBox()
        self.bars_max_spin.setRange(-100000.0, 100000.0)
        self.bars_max_spin.setDecimals(2)
        self.bars_max_spin.setValue(float(opts.get("max", 100.0)))
        bbox.addWidget(self.bars_max_spin)
        self._sync_bars_fixed_inputs()
        self.options_stack.addWidget(bars_page)

        # Page 4: Accel timers
        timer_page = QWidget()
        tmbox = QVBoxLayout(timer_page)
        preset_row = QHBoxLayout()
        preset_row.setSpacing(4)
        for caption, lo, hi in TIMER_PRESETS:
            pbtn = QPushButton(caption)
            pbtn.setFixedHeight(22)
            pbtn.clicked.connect(
                lambda _c=False, a=lo, b=hi: self._add_preset_range(a, b)
            )
            preset_row.addWidget(pbtn)
        preset_row.addStretch(1)
        tmbox.addLayout(preset_row)

        self.ranges_list = QListWidget()
        self.ranges_list.setMaximumHeight(68)
        tmbox.addWidget(self.ranges_list)
        rrow = QHBoxLayout()
        rrow.addWidget(QLabel("From km/h"))
        self.from_spin = QDoubleSpinBox()
        self.from_spin.setRange(0, 300)
        self.from_spin.setValue(60)
        rrow.addWidget(self.from_spin)
        rrow.addWidget(QLabel("To km/h"))
        self.to_spin = QDoubleSpinBox()
        self.to_spin.setRange(1, 350)
        self.to_spin.setValue(130)
        rrow.addWidget(self.to_spin)
        add_r = QPushButton("Add Interval")
        add_r.clicked.connect(self._add_timer_range)
        del_r = QPushButton("Remove")
        del_r.clicked.connect(self._remove_timer_range)
        rrow.addWidget(add_r)
        rrow.addWidget(del_r)
        tmbox.addLayout(rrow)
        self.options_stack.addWidget(timer_page)
        self._rebuild_ranges()

        # Page 5: ROM calibration target (rom3d / rom2d / romparams)
        rom_page = QWidget()
        rbox = QVBoxLayout(rom_page)
        rbox.setContentsMargins(0, 4, 0, 4)
        rbox.setSpacing(6)
        self.rom_target_row = QWidget(rom_page)
        rt_layout = QHBoxLayout(self.rom_target_row)
        rt_layout.setContentsMargins(0, 0, 0, 0)
        rt_layout.addWidget(QLabel("ROM Table"))
        self.rom_table_combo = QComboBox(self.rom_target_row)
        self.rom_table_combo.currentIndexChanged.connect(self._update_auto_title_placeholder)
        rt_layout.addWidget(self.rom_table_combo, 1)
        rbox.addWidget(self.rom_target_row)
        self.rom_hint_label = QLabel("")
        self.rom_hint_label.setProperty("role", "muted")
        self.rom_hint_label.setWordWrap(True)
        rbox.addWidget(self.rom_hint_label)
        self.options_stack.addWidget(rom_page)

        # Page 6: Note (Markdown + embedded images)
        note_page = QWidget()
        nbox = QVBoxLayout(note_page)
        nbox.setContentsMargins(0, 4, 0, 4)
        nbox.setSpacing(6)
        self._note_images: list[dict[str, str]] = (
            [dict(im) for im in widget.options.get("images", []) if isinstance(im, dict)]
            if widget is not None and widget.type == "note"
            else []
        )
        self.note_markdown_edit = QPlainTextEdit(note_page)
        self.note_markdown_edit.setMinimumHeight(140)
        self.note_markdown_edit.setPlaceholderText(
            "Markdown text (tables, checklists, links like [Map](rom://...), images)..."
        )
        if widget is not None and widget.type == "note":
            self.note_markdown_edit.setPlainText(str(widget.options.get("markdown", "")))
        nbox.addWidget(self.note_markdown_edit, 1)

        img_row = QHBoxLayout()
        self.note_images_list = QListWidget(note_page)
        self.note_images_list.setMaximumHeight(68)
        img_row.addWidget(self.note_images_list, 1)
        img_btns = QVBoxLayout()
        add_img_btn = QPushButton("Add Image...", note_page)
        add_img_btn.clicked.connect(self._note_add_image)
        rem_img_btn = QPushButton("Remove", note_page)
        rem_img_btn.clicked.connect(self._note_remove_image)
        img_btns.addWidget(add_img_btn)
        img_btns.addWidget(rem_img_btn)
        img_btns.addStretch(1)
        img_row.addLayout(img_btns)
        nbox.addLayout(img_row)
        self.options_stack.addWidget(note_page)
        self._rebuild_note_images()

        # Page 7: Road Dyno vehicle preset
        from tools.can_dashboard.qt_ui.widgets.road_dyno import (
            _DYNO_PROFILE_KEYS,
            classify_dyno_options,
        )
        from tools.can_dashboard.road_dyno import VEHICLE_DYNO_PRESETS, VehicleDynoProfile

        dyno_page = QWidget()
        dbox = QVBoxLayout(dyno_page)
        dbox.setContentsMargins(0, 4, 0, 4)
        dbox.setSpacing(6)
        drow = QHBoxLayout()
        drow.addWidget(QLabel("Vehicle Preset"))
        self.dyno_preset_combo = QComboBox(dyno_page)
        self._dyno_initial_options = (
            dict(widget.options)
            if (widget is not None and widget.type == "road_dyno")
            else {}
        )
        self._dyno_initial_preset, self._dyno_initial_is_custom = classify_dyno_options(
            self._dyno_initial_options
        )
        if self._dyno_initial_is_custom:
            custom_prof = VehicleDynoProfile.from_dict(self._dyno_initial_options)
            custom_name = str(
                self._dyno_initial_options.get("name") or custom_prof.name or "Profile"
            ).strip()
            self.dyno_preset_combo.addItem(f"Custom ({custom_name})", "__custom__")
        for pkey, prof in VEHICLE_DYNO_PRESETS.items():
            self.dyno_preset_combo.addItem(prof.name, pkey)
        if self._dyno_initial_is_custom:
            c_idx = self.dyno_preset_combo.findData("__custom__")
            if c_idx >= 0:
                self.dyno_preset_combo.setCurrentIndex(c_idx)
        elif self._dyno_initial_preset in VEHICLE_DYNO_PRESETS:
            d_idx = self.dyno_preset_combo.findData(self._dyno_initial_preset)
            if d_idx >= 0:
                self.dyno_preset_combo.setCurrentIndex(d_idx)
        self._dyno_profile_keys = _DYNO_PROFILE_KEYS
        drow.addWidget(self.dyno_preset_combo, 1)
        dbox.addLayout(drow)
        dyno_hint = QLabel(
            "Computes smoothed wheel HP/kW and Torque vs RPM from WOT pulls (live or replay)."
        )
        dyno_hint.setProperty("role", "muted")
        dyno_hint.setWordWrap(True)
        dbox.addWidget(dyno_hint)
        self.options_stack.addWidget(dyno_page)

    def _rebuild_note_images(self) -> None:
        self.note_images_list.clear()
        for entry in self._note_images:
            lbl = f"{entry.get('name', entry.get('id', 'image'))}  (note-img://{entry.get('id', '')})"
            item = QListWidgetItem(lbl)
            item.setData(Qt.ItemDataRole.UserRole, entry.get("id", ""))
            self.note_images_list.addItem(item)

    def _note_add_image(self) -> None:
        from tools.can_dashboard.qt_ui.widgets.note import (
            MAX_NOTE_IMAGES,
            encode_image_file_to_note_entry,
        )

        files, _ = QFileDialog.getOpenFileNames(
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
        item = self.note_images_list.currentItem()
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
        if widget.type in ("rom3d", "rom2d"):
            cur_tid = str(widget.options.get("table_id", ""))
            for tid, name, _kind in self._rom_tables:
                if tid == cur_tid and title == name:
                    return True
        if widget.ids and title == self._catalog.label_for(widget.ids[0]):
            return True
        spec = self._registry.get(widget.type)
        if spec is not None and title == spec.label:
            return True
        return False

    def _compute_auto_title(self) -> str:
        wtype = self._current_type()
        w_spec = self._registry.get(wtype)
        if wtype == "timers":
            return "Acceleration Timers"
        if wtype in ("rom3d", "rom2d") and self.rom_table_combo.currentText():
            return self.rom_table_combo.currentText()
        if self._selected_ids and (w_spec is None or w_spec.requires_channels):
            return self._catalog.label_for(self._selected_ids[0])
        return w_spec.label if w_spec is not None else wtype.title()

    def _update_auto_title_placeholder(self) -> None:
        auto = self._compute_auto_title()
        self.title_edit.setPlaceholderText(f"Auto: {auto}" if auto else "Auto from channel or ROM table")

    def _populate_rom_tables(self, wtype: str) -> None:
        want = "3D" if wtype == "rom3d" else ("2D" if wtype == "rom2d" else "")
        self.rom_table_combo.blockSignals(True)
        self.rom_table_combo.clear()
        if not want:
            self.rom_table_combo.blockSignals(False)
            self.rom_target_row.hide()
            self.rom_hint_label.setText(
                "Displays all scalar, switch, and bitwise calibration parameters from the open ROM."
            )
            self._update_auto_title_placeholder()
            return
        self.rom_target_row.show()
        matching = [(tid, name) for tid, name, kind in self._rom_tables if kind == want]
        for tid, name in matching:
            self.rom_table_combo.addItem(name, tid)
        cur_tid = str(self._editing.options.get("table_id", "")) if self._editing is not None else ""
        if cur_tid:
            idx = self.rom_table_combo.findData(cur_tid)
            if idx >= 0:
                self.rom_table_combo.setCurrentIndex(idx)
        self.rom_table_combo.blockSignals(False)
        self._update_auto_title_placeholder()
        if matching:
            self.rom_hint_label.setText(f"{len(matching)} {want} table(s) available in the open ROM.")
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
        page_map = {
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
        page_idx = page_map.get(wtype, 0)
        self.options_stack.setCurrentIndex(page_idx)
        # Keep stacked options tightly sized to the active page only (no ghost vertical gaps).
        for idx in range(self.options_stack.count()):
            page_w = self.options_stack.widget(idx)
            if page_w is not None:
                if idx == page_idx:
                    page_w.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)
                else:
                    page_w.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Ignored)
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
        if wtype in ("rom3d", "rom2d", "romparams"):
            self._populate_rom_tables(wtype)
        else:
            self._update_auto_title_placeholder()
        self._update_panes_summary()
        self._rebuild_alert_channel_combo()
        self.options_stack.updateGeometry()
        self.adjustSize()

    def _pick_selected_channel_color(self) -> None:
        item = self.selected_list.currentItem() or self.avail_list.currentItem()
        if item is None:
            return
        key = item.data(Qt.ItemDataRole.UserRole)
        if not isinstance(key, str) or not key:
            return
        if self._on_pick_color is not None:
            new_spec = self._on_pick_color(key)
            if new_spec:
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
            if needle and needle not in spec.label.lower() and needle not in spec.key.lower() and needle not in spec.alias.lower():
                continue
            item = QListWidgetItem(f"■ {spec.label} ({spec.unit})" if spec.unit else f"■ {spec.label}")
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
        item = self.avail_list.currentItem()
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
        item = self.selected_list.currentItem()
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
            self.alerts_list.addItem(f"{ch_lbl} {rule.op} {rule.value}")

    def _add_alert(self) -> None:
        ch = str(self.alert_ch_combo.currentData() or "*")
        op = str(self.alert_op_combo.currentData() or ">")
        val = self.alert_val_edit.text().strip()
        cleaned = sanitize_alerts([{"channel": ch, "op": op, "value": val}])
        if not cleaned:
            self.error_label.setText("Enter a valid alert threshold value.")
            return
        self.error_label.setText("")
        self._alerts.append(cleaned[0])
        self.alert_val_edit.clear()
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
            title = "" if wtype in ("rom3d", "rom2d") else self._compute_auto_title()

        options: dict = {}
        if self._alerts:
            options["alerts"] = [
                {"channel": r.channel, "op": r.op, "value": r.value}
                for r in self._alerts
            ]
        if wtype in ("instrument", "scale"):
            options["face"] = "scale" if wtype == "scale" else ("history" if self.spark_check.isChecked() else "plain")
            if self.scale_min_edit.text().strip():
                try:
                    options["min"] = float(self.scale_min_edit.text().strip())
                except ValueError:
                    pass
            if self.scale_max_edit.text().strip():
                try:
                    options["max"] = float(self.scale_max_edit.text().strip())
                except ValueError:
                    pass
        elif wtype == "plot":
            self._sync_panes_with_ids()
            options["yMode"] = str(self.ymode_combo.currentData())
            options["panes"] = [list(p) for p in self._panes]
        elif wtype == "table":
            options["paired"] = self.tbl_paired.isChecked()
            options["extrema"] = self.tbl_minmax.isChecked()
            options["mean"] = self.tbl_mean.isChecked()
            options["history"] = self.tbl_spark.isChecked()
        elif wtype == "bars":
            options["orientation"] = str(self.bars_orient.currentData())
            scale_mode = str(self.bars_scale.currentData())
            options["scaleMode"] = scale_mode
            if scale_mode == "fixed":
                options["min"] = float(self.bars_min_spin.value())
                options["max"] = float(self.bars_max_spin.value())
        elif wtype == "timers":
            options["ranges"] = [r.to_dict() for r in self._ranges]
        elif wtype in ("rom3d", "rom2d"):
            tid = self.rom_table_combo.currentData()
            options["table_id"] = str(tid) if isinstance(tid, str) else ""
        elif wtype == "romparams":
            options = {}
        elif wtype == "note":
            options = {
                "markdown": self.note_markdown_edit.toPlainText(),
                "images": [dict(im) for im in self._note_images],
            }
        elif wtype == "road_dyno":
            from tools.can_dashboard.road_dyno import VEHICLE_DYNO_PRESETS

            chosen_preset = str(self.dyno_preset_combo.currentData() or "").strip().lower()
            if chosen_preset == "__custom__" and self._dyno_initial_options:
                options = dict(self._dyno_initial_options)
            elif chosen_preset in VEHICLE_DYNO_PRESETS:
                options = {
                    k: v
                    for k, v in self._dyno_initial_options.items()
                    if k not in self._dyno_profile_keys and k != "preset"
                }
                options.update(VEHICLE_DYNO_PRESETS[chosen_preset].to_dict())
                options["preset"] = chosen_preset
            elif self._dyno_initial_options:
                options = dict(self._dyno_initial_options)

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
            ids=() if wtype in ("timers", "note", "road_dyno") else tuple(self._selected_ids),
            x=x,
            y=y,
            w=w,
            h=h,
            options=options,
        )
        self.accept()
