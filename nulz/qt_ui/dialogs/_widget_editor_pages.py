"""Option page builders and collectors for WidgetEditorDialog."""

from __future__ import annotations

import contextlib
from typing import TYPE_CHECKING

from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDoubleSpinBox,
    QGroupBox,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QListWidget,
    QPlainTextEdit,
    QPushButton,
    QTableWidget,
    QVBoxLayout,
    QWidget,
)

from nulz.channels import DEFAULT_ALERT_MODE
from nulz.qt_ui.widgets.road_dyno import (
    _DYNO_PROFILE_KEYS,
    classify_dyno_options,
)
from nulz.road_dyno import VEHICLE_DYNO_PRESETS, VehicleDynoProfile

if TYPE_CHECKING:
    from nulz.qt_ui.dialogs.widget_editor import WidgetEditorDialog
    from nulz.workspace import WidgetSpec

TIMER_PRESETS: tuple[tuple[str, float, float], ...] = (
    ("+ 0-60", 0.0, 60.0),
    ("+ 0-100", 0.0, 100.0),
    ("+ 60-120", 60.0, 120.0),
    ("+ 100-200", 100.0, 200.0),
    ("+ 0-200", 0.0, 200.0),
)


def _build_number_page(dlg: WidgetEditorDialog, opts: dict[str, object]) -> QWidget:
    num_page = QWidget()
    nbox = QHBoxLayout(num_page)
    nbox.setContentsMargins(0, 4, 0, 4)
    nbox.setSpacing(8)
    dlg.spark_check = QCheckBox("Show sparkline")
    spark_on = opts.get("face", "history") != "plain" and bool(opts.get("sparkline", True))
    dlg.spark_check.setChecked(spark_on)
    nbox.addWidget(dlg.spark_check)
    dlg._scale_min_lbl = QLabel("Scale Min:")  # noqa: SLF001
    nbox.addWidget(dlg._scale_min_lbl)  # noqa: SLF001
    dlg.scale_min_edit = QLineEdit("" if opts.get("min") is None else str(opts.get("min")))
    dlg.scale_min_edit.setPlaceholderText("auto")
    dlg.scale_min_edit.setMaximumWidth(110)
    nbox.addWidget(dlg.scale_min_edit)
    dlg._scale_max_lbl = QLabel("Max:")  # noqa: SLF001
    nbox.addWidget(dlg._scale_max_lbl)  # noqa: SLF001
    dlg.scale_max_edit = QLineEdit("" if opts.get("max") is None else str(opts.get("max")))
    dlg.scale_max_edit.setPlaceholderText("auto")
    dlg.scale_max_edit.setMaximumWidth(110)
    nbox.addWidget(dlg.scale_max_edit)
    nbox.addStretch(1)
    return num_page


def _build_plot_page(dlg: WidgetEditorDialog, opts: dict[str, object]) -> QWidget:
    plot_page = QWidget()
    pouter = QVBoxLayout(plot_page)
    pouter.setContentsMargins(0, 2, 0, 2)
    pbox_group = QGroupBox("Plot Layout && Panes", plot_page)
    pbox = QVBoxLayout(pbox_group)
    pbox.setSpacing(6)
    prow1 = QHBoxLayout()
    prow1.setSpacing(6)
    prow1.addWidget(QLabel("Y-Axis"))
    dlg.ymode_combo = QComboBox()
    for val, lbl in (
        ("auto", "Shared Auto"),
        ("dual", "Dual-Y"),
        ("normalized", "Normalized 0-100%"),
    ):
        dlg.ymode_combo.addItem(lbl, val)
    y_idx = dlg.ymode_combo.findData(opts.get("yMode", "auto"))
    if y_idx >= 0:
        dlg.ymode_combo.setCurrentIndex(y_idx)
    prow1.addWidget(dlg.ymode_combo)
    prow1.addStretch(1)
    combine_btn = QPushButton("1 Pane")
    combine_btn.setToolTip("Combine all channels into a single pane")
    combine_btn.clicked.connect(dlg._panes_combine)  # noqa: SLF001
    sep_btn = QPushButton("Split")
    sep_btn.setToolTip("Place each channel in its own pane")
    sep_btn.clicked.connect(dlg._panes_separate)  # noqa: SLF001
    unit_btn = QPushButton("By Unit")
    unit_btn.setToolTip("Group channels that share the same unit into panes")
    unit_btn.clicked.connect(dlg._panes_by_unit)  # noqa: SLF001
    prow1.addWidget(combine_btn)
    prow1.addWidget(sep_btn)
    prow1.addWidget(unit_btn)
    pbox.addLayout(prow1)

    dlg.pane_table = QTableWidget(0, 2, pbox_group)
    dlg.pane_table.setHorizontalHeaderLabels(["Channel", "Pane"])
    hdr = dlg.pane_table.horizontalHeader()
    hdr.setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
    hdr.setSectionResizeMode(1, QHeaderView.ResizeMode.Fixed)
    dlg.pane_table.setColumnWidth(1, 124)
    dlg.pane_table.verticalHeader().setVisible(False)
    dlg.pane_table.setSelectionMode(QTableWidget.SelectionMode.NoSelection)
    dlg.pane_table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
    dlg.pane_table.setMaximumHeight(112)
    pbox.addWidget(dlg.pane_table)
    pouter.addWidget(pbox_group)
    return plot_page


def _build_table_page(dlg: WidgetEditorDialog, opts: dict[str, object]) -> QWidget:
    tbl_page = QWidget()
    tbox = QHBoxLayout(tbl_page)
    dlg.tbl_paired = QCheckBox("Pair B1 / B2")
    dlg.tbl_paired.setChecked(bool(opts.get("paired", False)))
    dlg.tbl_minmax = QCheckBox("Min / Max")
    dlg.tbl_minmax.setChecked(bool(opts.get("extrema", opts.get("minMax", False))))
    dlg.tbl_mean = QCheckBox("Mean")
    dlg.tbl_mean.setChecked(bool(opts.get("mean", False)))
    dlg.tbl_spark = QCheckBox("History sparkline")
    dlg.tbl_spark.setChecked(bool(opts.get("history", opts.get("sparkline", False))))
    for cb in (dlg.tbl_paired, dlg.tbl_minmax, dlg.tbl_mean, dlg.tbl_spark):
        tbox.addWidget(cb)
    tbox.addStretch(1)
    return tbl_page


def _build_bars_page(dlg: WidgetEditorDialog, opts: dict[str, object]) -> QWidget:
    bars_page = QWidget()
    bbox = QHBoxLayout(bars_page)
    bbox.addWidget(QLabel("Orientation"))
    dlg.bars_orient = QComboBox()
    dlg.bars_orient.addItem("Vertical Columns", "vertical")
    dlg.bars_orient.addItem("Horizontal Bars", "horizontal")
    o_idx = dlg.bars_orient.findData(opts.get("orientation", "vertical"))
    if o_idx >= 0:
        dlg.bars_orient.setCurrentIndex(o_idx)
    bbox.addWidget(dlg.bars_orient)
    bbox.addWidget(QLabel("Scale"))
    dlg.bars_scale = QComboBox()
    dlg.bars_scale.addItem("Auto Shared", "auto")
    dlg.bars_scale.addItem("Per-Channel", "per-channel")
    dlg.bars_scale.addItem("Fixed", "fixed")
    raw_scale = str(opts.get("scaleMode", opts.get("scale_mode", "auto")))
    if raw_scale == "per_channel":
        raw_scale = "per-channel"
    s_idx = dlg.bars_scale.findData(raw_scale)
    if s_idx >= 0:
        dlg.bars_scale.setCurrentIndex(s_idx)
    dlg.bars_scale.currentIndexChanged.connect(dlg._sync_bars_fixed_inputs)  # noqa: SLF001
    bbox.addWidget(dlg.bars_scale)

    bbox.addWidget(QLabel("Min"))
    dlg.bars_min_spin = QDoubleSpinBox()
    dlg.bars_min_spin.setRange(-100000.0, 100000.0)
    dlg.bars_min_spin.setDecimals(2)
    min_val = opts.get("min", 0.0)
    dlg.bars_min_spin.setValue(float(min_val) if isinstance(min_val, (int, float, str)) else 0.0)
    bbox.addWidget(dlg.bars_min_spin)

    bbox.addWidget(QLabel("Max"))
    dlg.bars_max_spin = QDoubleSpinBox()
    dlg.bars_max_spin.setRange(-100000.0, 100000.0)
    dlg.bars_max_spin.setDecimals(2)
    max_val = opts.get("max", 100.0)
    dlg.bars_max_spin.setValue(float(max_val) if isinstance(max_val, (int, float, str)) else 100.0)
    bbox.addWidget(dlg.bars_max_spin)
    dlg._sync_bars_fixed_inputs()  # noqa: SLF001
    return bars_page


def _build_timer_page(dlg: WidgetEditorDialog) -> QWidget:
    timer_page = QWidget()
    tmbox = QVBoxLayout(timer_page)
    preset_row = QHBoxLayout()
    preset_row.setSpacing(4)
    for caption, lo, hi in TIMER_PRESETS:
        pbtn = QPushButton(caption)
        pbtn.setFixedHeight(22)
        pbtn.clicked.connect(
            lambda _c=False, a=lo, b=hi: dlg._add_preset_range(a, b)  # noqa: SLF001
        )
        preset_row.addWidget(pbtn)
    preset_row.addStretch(1)
    tmbox.addLayout(preset_row)

    dlg.ranges_list = QListWidget()
    dlg.ranges_list.setMaximumHeight(68)
    tmbox.addWidget(dlg.ranges_list)
    rrow = QHBoxLayout()
    rrow.addWidget(QLabel("From km/h"))
    dlg.from_spin = QDoubleSpinBox()
    dlg.from_spin.setRange(0, 300)
    dlg.from_spin.setValue(60)
    rrow.addWidget(dlg.from_spin)
    rrow.addWidget(QLabel("To km/h"))
    dlg.to_spin = QDoubleSpinBox()
    dlg.to_spin.setRange(1, 350)
    dlg.to_spin.setValue(130)
    rrow.addWidget(dlg.to_spin)
    add_r = QPushButton("Add Interval")
    add_r.clicked.connect(dlg._add_timer_range)  # noqa: SLF001
    del_r = QPushButton("Remove")
    del_r.clicked.connect(dlg._remove_timer_range)  # noqa: SLF001
    rrow.addWidget(add_r)
    rrow.addWidget(del_r)
    tmbox.addLayout(rrow)
    return timer_page


def _build_rom_page(dlg: WidgetEditorDialog) -> QWidget:
    rom_page = QWidget()
    rbox = QVBoxLayout(rom_page)
    rbox.setContentsMargins(0, 4, 0, 4)
    rbox.setSpacing(6)
    dlg.rom_target_row = QWidget(rom_page)
    rt_layout = QHBoxLayout(dlg.rom_target_row)
    rt_layout.setContentsMargins(0, 0, 0, 0)
    rt_layout.addWidget(QLabel("ROM Table"))
    dlg.rom_table_combo = QComboBox(dlg.rom_target_row)
    dlg.rom_table_combo.currentIndexChanged.connect(
        dlg._update_auto_title_placeholder  # noqa: SLF001
    )
    rt_layout.addWidget(dlg.rom_table_combo, 1)
    rbox.addWidget(dlg.rom_target_row)
    dlg.rom_hint_label = QLabel("")
    dlg.rom_hint_label.setProperty("role", "muted")
    dlg.rom_hint_label.setWordWrap(True)
    rbox.addWidget(dlg.rom_hint_label)
    return rom_page


def _build_note_page(dlg: WidgetEditorDialog, widget: WidgetSpec | None) -> QWidget:
    note_page = QWidget()
    nbox = QVBoxLayout(note_page)
    nbox.setContentsMargins(0, 4, 0, 4)
    nbox.setSpacing(6)
    raw_images = widget.options.get("images", []) if widget is not None else []
    dlg._note_images = (  # noqa: SLF001
        [dict(im) for im in raw_images if isinstance(im, dict)]
        if widget is not None and widget.type == "note" and isinstance(raw_images, list)
        else []
    )
    dlg.note_markdown_edit = QPlainTextEdit(note_page)
    dlg.note_markdown_edit.setMinimumHeight(140)
    dlg.note_markdown_edit.setPlaceholderText(
        "Markdown text (tables, checklists, links like [Map](rom://...), images)..."
    )
    if widget is not None and widget.type == "note":
        dlg.note_markdown_edit.setPlainText(str(widget.options.get("markdown", "")))
    nbox.addWidget(dlg.note_markdown_edit, 1)

    img_row = QHBoxLayout()
    dlg.note_images_list = QListWidget(note_page)
    dlg.note_images_list.setMaximumHeight(68)
    img_row.addWidget(dlg.note_images_list, 1)
    img_btns = QVBoxLayout()
    add_img_btn = QPushButton("Add Image...", note_page)
    add_img_btn.clicked.connect(dlg._note_add_image)  # noqa: SLF001
    rem_img_btn = QPushButton("Remove", note_page)
    rem_img_btn.clicked.connect(dlg._note_remove_image)  # noqa: SLF001
    img_btns.addWidget(add_img_btn)
    img_btns.addWidget(rem_img_btn)
    img_btns.addStretch(1)
    img_row.addLayout(img_btns)
    nbox.addLayout(img_row)
    return note_page


def _build_dyno_page(dlg: WidgetEditorDialog, widget: WidgetSpec | None) -> QWidget:
    dyno_page = QWidget()
    dbox = QVBoxLayout(dyno_page)
    dbox.setContentsMargins(0, 4, 0, 4)
    dbox.setSpacing(6)
    drow = QHBoxLayout()
    drow.addWidget(QLabel("Vehicle Preset"))
    dlg.dyno_preset_combo = QComboBox(dyno_page)
    initial_opts: dict[str, object] = (
        dict(widget.options) if (widget is not None and widget.type == "road_dyno") else {}
    )
    dlg._dyno_initial_options = initial_opts  # noqa: SLF001
    initial_preset, is_custom = classify_dyno_options(initial_opts)
    dlg._dyno_initial_preset = initial_preset  # noqa: SLF001
    dlg._dyno_initial_is_custom = is_custom  # noqa: SLF001
    if is_custom:
        custom_prof = VehicleDynoProfile.from_dict(initial_opts)
        custom_name = str(initial_opts.get("name") or custom_prof.name or "Profile").strip()
        dlg.dyno_preset_combo.addItem(f"Custom ({custom_name})", "__custom__")
    for pkey, prof in VEHICLE_DYNO_PRESETS.items():
        dlg.dyno_preset_combo.addItem(prof.name, pkey)
    if is_custom:
        c_idx = dlg.dyno_preset_combo.findData("__custom__")
        if c_idx >= 0:
            dlg.dyno_preset_combo.setCurrentIndex(c_idx)
    elif initial_preset in VEHICLE_DYNO_PRESETS:
        d_idx = dlg.dyno_preset_combo.findData(initial_preset)
        if d_idx >= 0:
            dlg.dyno_preset_combo.setCurrentIndex(d_idx)
    dlg._dyno_profile_keys = _DYNO_PROFILE_KEYS  # noqa: SLF001
    drow.addWidget(dlg.dyno_preset_combo, 1)
    dbox.addLayout(drow)
    dyno_hint = QLabel(
        "Computes smoothed wheel HP/kW and Torque vs RPM from WOT pulls (live or replay)."
    )
    dyno_hint.setProperty("role", "muted")
    dyno_hint.setWordWrap(True)
    dbox.addWidget(dyno_hint)
    return dyno_page


def build_options_pages(dlg: WidgetEditorDialog, widget: WidgetSpec | None) -> None:
    opts: dict[str, object] = dict(widget.options) if widget is not None else {}
    dlg.options_stack.addWidget(_build_number_page(dlg, opts))
    dlg.options_stack.addWidget(_build_plot_page(dlg, opts))
    dlg.options_stack.addWidget(_build_table_page(dlg, opts))
    dlg.options_stack.addWidget(_build_bars_page(dlg, opts))
    dlg.options_stack.addWidget(_build_timer_page(dlg))
    dlg._rebuild_ranges()  # noqa: SLF001
    dlg.options_stack.addWidget(_build_rom_page(dlg))
    dlg.options_stack.addWidget(_build_note_page(dlg, widget))
    dlg._rebuild_note_images()  # noqa: SLF001
    dlg.options_stack.addWidget(_build_dyno_page(dlg, widget))


def _collect_number_scale_options(dlg: WidgetEditorDialog, wtype: str) -> dict[str, object]:
    face = "scale" if wtype == "scale" else ("history" if dlg.spark_check.isChecked() else "plain")
    out: dict[str, object] = {"face": face}
    min_txt = dlg.scale_min_edit.text().strip()
    if min_txt:
        with contextlib.suppress(ValueError):
            out["min"] = float(min_txt)
    max_txt = dlg.scale_max_edit.text().strip()
    if max_txt:
        with contextlib.suppress(ValueError):
            out["max"] = float(max_txt)
    return out


def _collect_bars_options(dlg: WidgetEditorDialog) -> dict[str, object]:
    scale_mode = str(dlg.bars_scale.currentData())
    out: dict[str, object] = {
        "orientation": str(dlg.bars_orient.currentData()),
        "scaleMode": scale_mode,
    }
    if scale_mode == "fixed":
        out["min"] = float(dlg.bars_min_spin.value())
        out["max"] = float(dlg.bars_max_spin.value())
    return out


def _collect_dyno_options(dlg: WidgetEditorDialog) -> dict[str, object]:
    chosen_preset = str(dlg.dyno_preset_combo.currentData() or "").strip().lower()
    initial_opts = dlg._dyno_initial_options  # noqa: SLF001
    if chosen_preset == "__custom__" and initial_opts:
        return dict(initial_opts)
    if chosen_preset in VEHICLE_DYNO_PRESETS:
        out: dict[str, object] = {
            k: v
            for k, v in initial_opts.items()
            if k not in dlg._dyno_profile_keys and k != "preset"  # noqa: SLF001
        }
        out.update(VEHICLE_DYNO_PRESETS[chosen_preset].to_dict())
        out["preset"] = chosen_preset
        return out
    if initial_opts:
        return dict(initial_opts)
    return {}


def _collect_rom_card_options(dlg: WidgetEditorDialog, wtype: str) -> dict[str, object]:
    tid = dlg.rom_table_combo.currentData()
    new_tid = str(tid) if isinstance(tid, str) else ""
    if dlg._editing is not None and dlg._editing.type == wtype:  # noqa: SLF001
        result: dict[str, object] = {
            str(k): v
            for k, v in dlg._editing.options.items()  # noqa: SLF001
        }
        prev_tid = str(result.get("table_id") or "")
        if wtype == "rom2d" and prev_tid != new_tid:
            result.pop("display_mode", None)
        result["table_id"] = new_tid
        return result
    return {"table_id": new_tid}


def _collect_type_options(dlg: WidgetEditorDialog, wtype: str) -> dict[str, object]:
    result: dict[str, object] = {}
    if wtype in {"instrument", "scale"}:
        result = _collect_number_scale_options(dlg, wtype)
    elif wtype == "plot":
        dlg._sync_panes_with_ids()  # noqa: SLF001
        result = {
            "yMode": str(dlg.ymode_combo.currentData()),
            "panes": [list(p) for p in dlg._panes],  # noqa: SLF001
        }
    elif wtype == "table":
        result = {
            "paired": dlg.tbl_paired.isChecked(),
            "extrema": dlg.tbl_minmax.isChecked(),
            "mean": dlg.tbl_mean.isChecked(),
            "history": dlg.tbl_spark.isChecked(),
        }
    elif wtype == "bars":
        result = _collect_bars_options(dlg)
    elif wtype == "timers":
        result = {"ranges": [r.to_dict() for r in dlg._ranges]}  # noqa: SLF001
    elif wtype in {"rom3d", "rom2d"}:
        result = _collect_rom_card_options(dlg, wtype)
    elif wtype == "note":
        result = {
            "markdown": dlg.note_markdown_edit.toPlainText(),
            "images": [dict(im) for im in dlg._note_images],  # noqa: SLF001
        }
    elif wtype == "road_dyno":
        result = _collect_dyno_options(dlg)
    return result


def collect_widget_options(dlg: WidgetEditorDialog, wtype: str) -> dict[str, object]:
    w_spec = dlg._registry.get(wtype)  # noqa: SLF001
    supports_alerts = w_spec.supports_alerts if w_spec is not None else True
    options: dict[str, object] = {}
    if supports_alerts and dlg._alerts:  # noqa: SLF001
        options["alerts"] = [r.to_dict() for r in dlg._alerts]  # noqa: SLF001
        alert_mode = str(dlg.alert_mode_combo.currentData() or DEFAULT_ALERT_MODE)
        if alert_mode != DEFAULT_ALERT_MODE:
            options["alert_mode"] = alert_mode
    options.update(_collect_type_options(dlg, wtype))
    return options
