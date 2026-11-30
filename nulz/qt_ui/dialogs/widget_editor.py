"""WidgetEditorDialog: configure widget type, channels, plot panes, table/bars/timers options, and alerts."""

from __future__ import annotations

import copy
import uuid

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDialog,
    QDoubleSpinBox,
    QFormLayout,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QPushButton,
    QStackedWidget,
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
from tools.can_dashboard.qt_ui.theme import DARK_THEME, ThemeTokens
from tools.can_dashboard.workspace import (
    TimerRange,
    WidgetSpec,
    group_ids_by_unit,
    resolve_plot_panes,
    sanitize_timer_ranges,
)


class WidgetEditorDialog(QDialog):
    """Add or edit a workbench widget, its bound channels, type-specific options, and alerts."""

    def __init__(
        self,
        *,
        widget: WidgetSpec | None,
        catalog: ChannelCatalog,
        widget_registry: WidgetRegistry,
        colors: dict[str, str],
        theme: ThemeTokens = DARK_THEME,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._editing = widget
        self._catalog = catalog
        self._registry = widget_registry
        self._colors = colors
        self._theme = theme
        self.result_spec: WidgetSpec | None = None

        self.setWindowTitle("Edit Widget" if widget is not None else "Add Widget")
        self.setMinimumSize(640, 520)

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
        hdr = QFormLayout()
        self.type_combo = QComboBox()
        for spec in widget_registry.all():
            if spec.category == "telemetry":
                self.type_combo.addItem(spec.label, spec.type_id)
        if widget is not None:
            idx = self.type_combo.findData(widget.type)
            if idx >= 0:
                self.type_combo.setCurrentIndex(idx)
        self.type_combo.currentIndexChanged.connect(self._on_type_changed)
        hdr.addRow("Widget Type", self.type_combo)

        self.title_edit = QLineEdit(widget.title if widget is not None else "")
        self.title_edit.setPlaceholderText("Auto from channel")
        hdr.addRow("Title", self.title_edit)
        root.addLayout(hdr)

        # Channel selector (hidden for timers)
        self.channels_box = QGroupBox("Channels", self)
        cbox = QVBoxLayout(self.channels_box)
        self.search_edit = QLineEdit()
        self.search_edit.setPlaceholderText("Search channels...")
        self.search_edit.textChanged.connect(self._rebuild_channel_lists)
        cbox.addWidget(self.search_edit)

        lists_row = QHBoxLayout()
        self.avail_list = QListWidget()
        self.avail_list.itemDoubleClicked.connect(lambda _it: self._add_selected_channel())
        lists_row.addWidget(self.avail_list, 1)

        mid_btns = QVBoxLayout()
        add_ch_btn = QPushButton("->")
        add_ch_btn.setFixedWidth(36)
        add_ch_btn.clicked.connect(self._add_selected_channel)
        rem_ch_btn = QPushButton("<-")
        rem_ch_btn.setFixedWidth(36)
        rem_ch_btn.clicked.connect(self._remove_selected_channel)
        mid_btns.addStretch(1)
        mid_btns.addWidget(add_ch_btn)
        mid_btns.addWidget(rem_ch_btn)
        mid_btns.addStretch(1)
        lists_row.addLayout(mid_btns)

        self.selected_list = QListWidget()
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
        self.error_label.setStyleSheet("color: #ff5752;")
        root.addWidget(self.error_label)

        footer = QHBoxLayout()
        footer.addStretch(1)
        cancel_btn = QPushButton("Cancel")
        cancel_btn.clicked.connect(self.reject)
        save_btn = QPushButton("Save" if widget is not None else "Add Widget")
        save_btn.setProperty("accent", "true")
        save_btn.clicked.connect(self._on_save)
        footer.addWidget(cancel_btn)
        footer.addWidget(save_btn)
        root.addLayout(footer)

        self._rebuild_channel_lists()
        self._rebuild_alerts()
        self._on_type_changed()

    def _build_options_pages(self, widget: WidgetSpec | None) -> None:
        opts = widget.options if widget is not None else {}

        # Page 0: Number / Scale
        num_page = QWidget()
        nbox = QHBoxLayout(num_page)
        self.spark_check = QCheckBox("Show sparkline (Number)")
        self.spark_check.setChecked(bool(opts.get("sparkline", True)))
        nbox.addWidget(self.spark_check)
        nbox.addWidget(QLabel("Scale Min"))
        self.scale_min_edit = QLineEdit("" if opts.get("min") is None else str(opts.get("min")))
        self.scale_min_edit.setPlaceholderText("auto")
        nbox.addWidget(self.scale_min_edit)
        nbox.addWidget(QLabel("Max"))
        self.scale_max_edit = QLineEdit("" if opts.get("max") is None else str(opts.get("max")))
        self.scale_max_edit.setPlaceholderText("auto")
        nbox.addWidget(self.scale_max_edit)
        self.options_stack.addWidget(num_page)

        # Page 1: Time plot
        plot_page = QWidget()
        pbox = QVBoxLayout(plot_page)
        prow1 = QHBoxLayout()
        prow1.addWidget(QLabel("Y-Axis Mode"))
        self.ymode_combo = QComboBox()
        for val, lbl in (("auto", "Shared Auto"), ("dual", "Dual-Y"), ("normalized", "Normalized 0-100%")):
            self.ymode_combo.addItem(lbl, val)
        y_idx = self.ymode_combo.findData(opts.get("yMode", "auto"))
        if y_idx >= 0:
            self.ymode_combo.setCurrentIndex(y_idx)
        prow1.addWidget(self.ymode_combo)
        combine_btn = QPushButton("Combine (1 Pane)")
        combine_btn.clicked.connect(self._panes_combine)
        sep_btn = QPushButton("Separate Panes")
        sep_btn.clicked.connect(self._panes_separate)
        unit_btn = QPushButton("Group by Unit")
        unit_btn.clicked.connect(self._panes_by_unit)
        prow1.addWidget(combine_btn)
        prow1.addWidget(sep_btn)
        prow1.addWidget(unit_btn)
        pbox.addLayout(prow1)
        self.panes_summary = QLabel("")
        self.panes_summary.setProperty("role", "muted")
        pbox.addWidget(self.panes_summary)
        self.options_stack.addWidget(plot_page)

        # Page 2: Channel table
        tbl_page = QWidget()
        tbox = QHBoxLayout(tbl_page)
        self.tbl_paired = QCheckBox("Pair B1 / B2")
        self.tbl_paired.setChecked(bool(opts.get("paired", False)))
        self.tbl_minmax = QCheckBox("Min / Max")
        self.tbl_minmax.setChecked(bool(opts.get("minMax", False)))
        self.tbl_mean = QCheckBox("Mean")
        self.tbl_mean.setChecked(bool(opts.get("mean", False)))
        self.tbl_spark = QCheckBox("Sparkline")
        self.tbl_spark.setChecked(bool(opts.get("sparkline", False)))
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
        self.bars_scale.addItem("Per-Channel", "per_channel")
        self.bars_scale.addItem("Fixed", "fixed")
        s_idx = self.bars_scale.findData(opts.get("scaleMode", "auto"))
        if s_idx >= 0:
            self.bars_scale.setCurrentIndex(s_idx)
        bbox.addWidget(self.bars_scale)
        self.options_stack.addWidget(bars_page)

        # Page 4: Accel timers
        timer_page = QWidget()
        tmbox = QVBoxLayout(timer_page)
        self.ranges_list = QListWidget()
        self.ranges_list.setMaximumHeight(72)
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
        page_map = {"instrument": 0, "scale": 0, "plot": 1, "table": 2, "bars": 3, "timers": 4}
        self.options_stack.setCurrentIndex(page_map.get(wtype, 0))
        self._update_panes_summary()
        self._rebuild_alert_channel_combo()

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
        if not self._panes:
            self.panes_summary.setText("Panes: (none)")
            return
        parts = [
            f"Pane {i + 1}: " + ", ".join(self._catalog.label_for(k) for k in pane)
            for i, pane in enumerate(self._panes)
        ]
        self.panes_summary.setText(" | ".join(parts))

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
        self.alert_ch_combo.clear()
        self.alert_ch_combo.addItem("Any channel (*)", "*")
        for key in self._selected_ids:
            self.alert_ch_combo.addItem(self._catalog.label_for(key), key)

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
            if wtype == "timers":
                title = "Acceleration Timers"
            elif self._selected_ids:
                title = self._catalog.label_for(self._selected_ids[0])
            else:
                title = w_spec.label if w_spec is not None else wtype.title()

        options: dict = {}
        if self._alerts:
            options["alerts"] = [
                {"channel": r.channel, "op": r.op, "value": r.value}
                for r in self._alerts
            ]
        if wtype in ("instrument", "scale"):
            options["sparkline"] = self.spark_check.isChecked()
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
            options["minMax"] = self.tbl_minmax.isChecked()
            options["mean"] = self.tbl_mean.isChecked()
            options["sparkline"] = self.tbl_spark.isChecked()
        elif wtype == "bars":
            options["orientation"] = str(self.bars_orient.currentData())
            options["scaleMode"] = str(self.bars_scale.currentData())
        elif wtype == "timers":
            options["ranges"] = [r.to_dict() for r in self._ranges]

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
            ids=() if wtype == "timers" else tuple(self._selected_ids),
            x=x,
            y=y,
            w=w,
            h=h,
            options=options,
        )
        self.accept()
