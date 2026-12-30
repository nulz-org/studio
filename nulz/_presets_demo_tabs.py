"""Tab layout builders for the built-in 8-tab Demo Preset workspace."""

from __future__ import annotations

from nulz.workspace import TabSpec, WidgetSpec, sanitize_widget_options


def _w(
    identity: tuple[str, str, str],
    ids: tuple[str, ...] | list[str],
    rect: tuple[int, int, int, int],
    options: dict[str, object] | None = None,
) -> WidgetSpec:
    widget_id, widget_type, title = identity
    x, y, w, h = rect
    return WidgetSpec(
        id=widget_id,
        type=widget_type,
        title=title,
        ids=tuple(ids),
        x=x,
        y=y,
        w=w,
        h=h,
        options=sanitize_widget_options(widget_type, options or {}),
    )


def _kpi(
    spec: tuple[str, str, str],
    x: int,
    *,
    w: int = 4,
    options: dict[str, object] | None = None,
) -> WidgetSpec:
    wid, title, key = spec
    opts: dict[str, object] = {"face": "history"}
    if options is not None:
        opts.update(options)
    return _w((wid, "instrument", title), (key,), (x, 0, w, 3), opts)


def _scale(
    spec: tuple[str, str, str],
    x: int,
    bounds: tuple[float, float],
    *,
    w: int = 4,
    options: dict[str, object] | None = None,
) -> WidgetSpec:
    wid, title, key = spec
    opts: dict[str, object] = {"face": "scale", "min": bounds[0], "max": bounds[1]}
    if options is not None:
        opts.update(options)
    return _w((wid, "scale", title), (key,), (x, 0, w, 3), opts)


def _plot(
    wid: str,
    title: str,
    panes: list[list[str]],
    rect: tuple[int, int, int, int],
    options: dict[str, object] | None = None,
) -> WidgetSpec:
    ids = tuple(dict.fromkeys(key for pane in panes for key in pane))
    opts: dict[str, object] = {"panes": panes}
    if options is not None:
        opts.update(options)
    return _w((wid, "plot", title), ids, rect, opts)


def _table(
    wid: str,
    title: str,
    ids: tuple[str, ...],
    rect: tuple[int, int, int, int],
    options: dict[str, object] | None = None,
) -> WidgetSpec:
    return _w((wid, "table", title), ids, rect, options)


def _bars(
    wid: str,
    title: str,
    ids: tuple[str, ...],
    rect: tuple[int, int, int, int],
    options: dict[str, object],
) -> WidgetSpec:
    return _w((wid, "bars", title), ids, rect, options)


_AFR_LOAD_ALERT: dict[str, object] = {
    "alert_mode": "all",
    "alerts": [
        {"channel": "engine_load_pct", "op": ">", "value": "70"},
        {"channel": "afr", "op": ">", "value": "13.6"},
    ],
}

_SAFETY_UNCONDITIONAL_ALERTS: dict[str, object] = {
    "alert_mode": "any",
    "alerts": [
        {"channel": "coolant_temp_c", "op": ">", "value": "100"},
        {"channel": "oil_temp_c", "op": ">", "value": "125"},
        {"channel": "battery_v", "op": "<", "value": "12.2"},
    ],
}

_COOLANT_ALERT: dict[str, object] = {
    "alerts": [{"channel": "coolant_temp_c", "op": ">", "value": "100"}]
}
_IDC_ALERT: list[dict[str, str]] = [{"channel": "injector_duty_pct", "op": ">", "value": "85"}]
_KR_ALERT: list[dict[str, str]] = [{"channel": "knock_retard_deg", "op": "<", "value": "0"}]
_ANY_KR_ALERT: list[dict[str, str]] = [{"channel": "*", "op": "<", "value": "0"}]
_ANY_EGT_ALERT: list[dict[str, str]] = [{"channel": "*", "op": ">", "value": "900"}]
_TRIM_OUTSIDE_ALERT: list[dict[str, str]] = [
    {"channel": "fx:total_trim_pct", "op": "outside", "value": "-5", "value_max": "5"}
]

_DUAL: dict[str, object] = {"yMode": "dual"}
_TABLE_TREND: dict[str, object] = {"history": True}
_PLAIN: dict[str, object] = {"face": "plain"}
_EGT_CYLS = ("egt_cyl1_c", "egt_cyl2_c", "egt_cyl3_c", "egt_cyl4_c")
_KNOCK_CYLS = ("knock_cyl1_deg", "knock_cyl2_deg", "knock_cyl3_deg", "knock_cyl4_deg")
_WHEEL_SPEEDS = (
    "wheel_speed_fl_kmh",
    "wheel_speed_fr_kmh",
    "wheel_speed_rl_kmh",
    "wheel_speed_rr_kmh",
)
_VVT_CAMS = (
    "vvt_intake_target_deg",
    "vvt_intake_actual_deg",
    "vvt_exhaust_target_deg",
    "vvt_exhaust_actual_deg",
)


def _overview_tab() -> TabSpec:
    fuel_cols = (
        "afr",
        "target_afr",
        "fx:lambda_eq",
        "fx:total_trim_pct",
        "maf_gps",
        "manifold_kpa",
    )
    eng_cols = (
        "engine_rpm",
        "vehicle_speed_kmh",
        "gear",
        "accel_pedal_pct",
        "ignition_timing_deg",
        "knock_retard_deg",
        "knock_count",
        "fx:manifold_gauge_kpa",
    )
    temp_cols = (
        "coolant_temp_c",
        "intake_air_temp_c",
        "oil_temp_c",
        "oil_pressure_kpa",
        "fuel_pressure_kpa",
        "fx:diff_fuel_pressure_kpa",
        "baro_kpa",
        "battery_v",
    )
    widgets = (
        _scale(("ovr-rpm", "ENGINE SPEED", "engine_rpm"), 0, (0.0, 8000.0)),
        _kpi(("ovr-vss", "VEHICLE SPEED", "vehicle_speed_kmh"), 4),
        _kpi(("ovr-gear", "GEAR", "gear"), 8, w=3, options=_PLAIN),
        _scale(("ovr-boost", "MANIFOLD GAUGE", "fx:manifold_gauge_kpa"), 11, (-80.0, 140.0)),
        _scale(("ovr-tps", "THROTTLE", "throttle_pct"), 15, (0.0, 100.0), w=3),
        _scale(("ovr-load", "ENGINE LOAD", "engine_load_pct"), 18, (0.0, 100.0), w=3),
        _kpi(("ovr-afr", "AFR", "afr"), 21, options=_AFR_LOAD_ALERT),
        _kpi(("ovr-ect", "COOLANT", "coolant_temp_c"), 25, w=3, options=_COOLANT_ALERT),
        _plot(
            "ovr-main-plot",
            "Engine Overview",
            [["engine_rpm", "throttle_pct"], ["engine_load_pct", "afr", "target_afr"]],
            (0, 3, 18, 12),
            _DUAL,
        ),
        _bars(
            "ovr-duty-bars",
            "Engine Utilization",
            ("throttle_pct", "engine_load_pct", "injector_duty_pct", "wgdc_pct"),
            (18, 3, 10, 5),
            {"orientation": "horizontal", "scaleMode": "fixed", "min": 0.0, "max": 100.0},
        ),
        _table("ovr-fuel-table", "Air & Fuel", fuel_cols, (18, 8, 10, 7), _TABLE_TREND),
        _table("ovr-engine-table", "Engine & Ignition", eng_cols, (0, 15, 9, 9), _TABLE_TREND),
        _plot(
            "ovr-press-plot",
            "Boost, Spark & Pressures",
            [
                ["fx:manifold_gauge_kpa", "ignition_timing_deg"],
                ["oil_pressure_kpa", "fuel_pressure_kpa"],
            ],
            (9, 15, 9, 9),
            _DUAL,
        ),
        _table(
            "ovr-temps-table",
            "Temperatures & Pressures",
            temp_cols,
            (18, 15, 10, 9),
            {**_SAFETY_UNCONDITIONAL_ALERTS, **_TABLE_TREND},
        ),
    )
    return TabSpec(id="tab-overview", name="Overview", widgets=widgets)


def _fuel_tab() -> TabSpec:
    checklist = (
        "### Fueling Verification\n"
        "- [x] **Closed-loop trims**: `STFT + LTFT` within `+/-5%`\n"
        "- [x] **WOT enrichment**: `AFR < 13.6` above `70%` load\n"
        "- [ ] **Injector headroom**: `IDC < 85%` at redline\n"
        "- [ ] **Rail delta**: `dFP ~380 kPa` steady under boost"
    )
    lam_cols = (
        "afr",
        "target_afr",
        "fx:lambda_eq",
        "fx:afr_error",
        "fx:lambda_error_pct",
        "stft_pct",
        "ltft_pct",
        "fx:total_trim_pct",
    )
    air_cols = (
        "maf_gps",
        "manifold_kpa",
        "baro_kpa",
        "fx:manifold_gauge_kpa",
        "engine_load_pct",
        "injector_duty_pct",
        "fuel_pressure_kpa",
        "fx:diff_fuel_pressure_kpa",
    )
    widgets = (
        _kpi(("fuel-afr", "AFR", "afr"), 0, options=_AFR_LOAD_ALERT),
        _kpi(("fuel-tgt-afr", "TARGET AFR", "target_afr"), 4, w=3),
        _kpi(("fuel-lambda", "LAMBDA", "fx:lambda_eq"), 7, w=3),
        _kpi(("fuel-lam-err", "LAMBDA ERR", "fx:lambda_error_pct"), 10, w=3),
        _kpi(
            ("fuel-total-trim", "TOTAL TRIM", "fx:total_trim_pct"),
            13,
            options={"alerts": _TRIM_OUTSIDE_ALERT},
        ),
        _kpi(("fuel-maf", "MAF", "maf_gps"), 17, w=3),
        _kpi(("fuel-diff-fp", "DIFF FUEL PRESS", "fx:diff_fuel_pressure_kpa"), 20),
        _scale(
            ("fuel-idc", "INJECTOR DUTY", "injector_duty_pct"),
            24,
            (0.0, 100.0),
            options={"alerts": _IDC_ALERT},
        ),
        _plot(
            "fuel-plot",
            "Fueling & Airflow",
            [
                ["afr", "target_afr"],
                ["fx:lambda_error_pct", "stft_pct", "ltft_pct", "fx:total_trim_pct"],
                ["maf_gps", "manifold_kpa", "injector_duty_pct"],
            ],
            (0, 3, 18, 12),
            {"yMode": "dual", "alerts": _IDC_ALERT},
        ),
        _bars(
            "fuel-trims-bars",
            "Fuel trims",
            ("stft_pct", "ltft_pct", "fx:total_trim_pct", "fx:lambda_error_pct"),
            (18, 3, 10, 6),
            {
                "orientation": "horizontal",
                "scaleMode": "fixed",
                "min": -15.0,
                "max": 15.0,
                "alerts": _TRIM_OUTSIDE_ALERT,
            },
        ),
        _w(("fuel-note", "note", "Tuning Checklist"), (), (18, 9, 10, 6), {"markdown": checklist}),
        _plot(
            "fuel-rail-plot",
            "Fuel Rail & Duty Headroom",
            [
                ["fuel_pressure_kpa", "fx:diff_fuel_pressure_kpa"],
                ["injector_duty_pct", "engine_load_pct"],
            ],
            (0, 15, 9, 9),
            {"yMode": "dual", "alerts": _IDC_ALERT},
        ),
        _table("fuel-lambda-table", "Lambda & AFR", lam_cols, (9, 15, 9, 9), _TABLE_TREND),
        _table("fuel-air-table", "Airflow & Load", air_cols, (18, 15, 10, 9), _TABLE_TREND),
    )
    return TabSpec(id="tab-fuel", name="Fuel", widgets=widgets)


def _ignition_tab() -> TabSpec:
    thermal_cols = ("intake_air_temp_c", "coolant_temp_c", *_EGT_CYLS, "afr")
    ign_cols = ("ignition_timing_deg", "knock_retard_deg", "knock_count", *_KNOCK_CYLS)
    widgets = (
        _kpi(("ign-timing", "IGNITION TIMING", "ignition_timing_deg"), 0),
        _kpi(("ign-kr", "KNOCK RETARD", "knock_retard_deg"), 4, options={"alerts": _KR_ALERT}),
        _kpi(("ign-kcnt", "KNOCK CNT", "knock_count"), 8, w=3, options=_PLAIN),
        _scale(("ign-rpm", "ENGINE SPEED", "engine_rpm"), 11, (0.0, 8000.0)),
        _scale(("ign-load", "ENGINE LOAD", "engine_load_pct"), 15, (0.0, 100.0), w=3),
        _kpi(("ign-iat", "INTAKE AIR", "intake_air_temp_c"), 18, w=3),
        _kpi(("ign-afr", "AFR", "afr"), 21, options=_AFR_LOAD_ALERT),
        _kpi(("ign-ect", "COOLANT", "coolant_temp_c"), 25, w=3, options=_COOLANT_ALERT),
        _plot(
            "ign-plot",
            "Timing & Knock",
            [
                ["ignition_timing_deg", "knock_retard_deg"],
                ["engine_rpm", "engine_load_pct"],
                ["afr", "intake_air_temp_c"],
            ],
            (0, 3, 18, 12),
            {"yMode": "dual", "alerts": _KR_ALERT},
        ),
        _bars(
            "ign-cyl-bars",
            "Per-cylinder knock",
            _KNOCK_CYLS,
            (18, 3, 10, 7),
            {
                "orientation": "vertical",
                "scaleMode": "fixed",
                "min": -10.0,
                "max": 0.0,
                "alerts": _ANY_KR_ALERT,
            },
        ),
        _bars(
            "ign-egt-bars",
            "Cylinder EGT Balance",
            _EGT_CYLS,
            (18, 10, 10, 5),
            {
                "orientation": "horizontal",
                "scaleMode": "fixed",
                "min": 200.0,
                "max": 1000.0,
                "alerts": _ANY_EGT_ALERT,
            },
        ),
        _plot(
            "ign-cyl-plot",
            "Per-Cylinder Knock Trace",
            [["knock_cyl1_deg", "knock_cyl2_deg"], ["knock_cyl3_deg", "knock_cyl4_deg"]],
            (0, 15, 10, 9),
            {"alerts": _ANY_KR_ALERT},
        ),
        _table("ign-thermal-table", "Thermal Context", thermal_cols, (10, 15, 8, 9), _TABLE_TREND),
        _table(
            "ign-table",
            "Ignition & Knock",
            ign_cols,
            (18, 15, 10, 9),
            {"alerts": _KR_ALERT, **_TABLE_TREND},
        ),
    )
    return TabSpec(id="tab-ignition", name="Ignition & Knock", widgets=widgets)


def _boost_vvt_tab() -> TabSpec:
    boost_vvt_cols = (
        "target_boost_kpa",
        "fx:manifold_gauge_kpa",
        "fx:boost_error_kpa",
        "wgdc_pct",
        *_VVT_CAMS,
    )
    ctx_cols = (
        "manifold_kpa",
        "baro_kpa",
        "maf_gps",
        "engine_load_pct",
        "engine_rpm",
        "throttle_pct",
        "intake_air_temp_c",
    )
    widgets = (
        _scale(("bv-boost", "MANIFOLD GAUGE", "fx:manifold_gauge_kpa"), 0, (-80.0, 140.0)),
        _kpi(("bv-tgt-boost", "TARGET BOOST", "target_boost_kpa"), 4),
        _kpi(("bv-boost-err", "BOOST ERR", "fx:boost_error_kpa"), 8, w=3),
        _scale(("bv-wgdc", "WASTEGATE DUTY", "wgdc_pct"), 11, (0.0, 100.0)),
        _kpi(("bv-vvt-in", "VVT IN", "vvt_intake_actual_deg"), 15, w=3),
        _kpi(("bv-vvt-ex", "VVT EX", "vvt_exhaust_actual_deg"), 18, w=3),
        _kpi(("bv-maf", "MASS AIR FLOW", "maf_gps"), 21),
        _kpi(("bv-iat", "INTAKE AIR", "intake_air_temp_c"), 25, w=3),
        _plot(
            "bv-plot",
            "Boost & VVT Tracking",
            [
                ["target_boost_kpa", "fx:manifold_gauge_kpa"],
                ["wgdc_pct", "fx:boost_error_kpa"],
                list(_VVT_CAMS),
            ],
            (0, 3, 18, 12),
            _DUAL,
        ),
        _bars(
            "bv-vvt-bars",
            "VVT Cam Phasing",
            _VVT_CAMS,
            (18, 3, 10, 7),
            {"orientation": "vertical", "scaleMode": "fixed", "min": -30.0, "max": 45.0},
        ),
        _bars(
            "bv-boost-bars",
            "Boost Control",
            ("target_boost_kpa", "fx:manifold_gauge_kpa", "wgdc_pct"),
            (18, 10, 10, 5),
            {"orientation": "horizontal", "scaleMode": "per-channel"},
        ),
        _plot(
            "bv-airflow-plot",
            "Airflow & Charge Cooling",
            [["maf_gps", "manifold_kpa"], ["intake_air_temp_c", "engine_rpm"]],
            (0, 15, 10, 9),
            _DUAL,
        ),
        _table(
            "bv-context-table", "Intake & Boost Context", ctx_cols, (10, 15, 8, 9), _TABLE_TREND
        ),
        _table(
            "bv-main-table",
            "Boost & VVT",
            boost_vvt_cols,
            (18, 15, 10, 9),
            {"paired": False, **_TABLE_TREND},
        ),
    )
    return TabSpec(id="tab-boost-vvt", name="Boost & VVT", widgets=widgets)


def _transient_idle_tab() -> TabSpec:
    tipin_cols = (
        "accel_pedal_pct",
        "throttle_target_pct",
        "throttle_pct",
        "engine_load_pct",
        "maf_gps",
        "fx:afr_error",
        "fx:lambda_error_pct",
        "ignition_timing_deg",
    )
    idle_cols = (
        "engine_rpm",
        "throttle_pct",
        "manifold_kpa",
        "afr",
        "target_afr",
        "stft_pct",
        "ltft_pct",
        "fx:total_trim_pct",
        "coolant_temp_c",
    )
    widgets = (
        _scale(("ti-app", "ACCEL PEDAL", "accel_pedal_pct"), 0, (0.0, 100.0)),
        _kpi(("ti-tps-tgt", "TPS TARGET", "throttle_target_pct"), 4, w=3),
        _scale(("ti-tps", "THROTTLE", "throttle_pct"), 7, (0.0, 100.0)),
        _kpi(("ti-afr-err", "AFR ERR", "fx:afr_error"), 11, w=3),
        _kpi(("ti-stft", "STFT", "stft_pct"), 14, w=3),
        _scale(("ti-rpm", "ENGINE SPEED", "engine_rpm"), 17, (0.0, 8000.0)),
        _kpi(("ti-map", "MANIFOLD PRESS", "manifold_kpa"), 21),
        _kpi(("ti-ign", "TIMING", "ignition_timing_deg"), 25, w=3),
        _plot(
            "ti-plot",
            "Throttle & Transient Response",
            [
                ["accel_pedal_pct", "throttle_target_pct", "throttle_pct"],
                ["afr", "target_afr", "fx:afr_error"],
                ["engine_rpm", "ignition_timing_deg"],
            ],
            (0, 3, 18, 12),
            _DUAL,
        ),
        _bars(
            "ti-trims-bars",
            "Fuel trim balance",
            ("stft_pct", "ltft_pct", "fx:total_trim_pct", "fx:afr_error"),
            (18, 3, 10, 6),
            {
                "orientation": "horizontal",
                "scaleMode": "fixed",
                "min": -10.0,
                "max": 10.0,
                "alerts": _TRIM_OUTSIDE_ALERT,
            },
        ),
        _bars(
            "ti-dbw-bars",
            "Drive-by-Wire Tracking",
            ("accel_pedal_pct", "throttle_target_pct", "throttle_pct", "engine_load_pct"),
            (18, 9, 10, 6),
            {"orientation": "horizontal", "scaleMode": "fixed", "min": 0.0, "max": 100.0},
        ),
        _plot(
            "ti-air-plot",
            "Manifold & Trim Response",
            [["manifold_kpa", "maf_gps"], ["stft_pct", "fx:total_trim_pct"]],
            (0, 15, 10, 9),
            _DUAL,
        ),
        _table("ti-tipin-table", "Tip-In & Response", tipin_cols, (10, 15, 8, 9), _TABLE_TREND),
        _table("ti-idle-table", "Idle & Closed-Loop", idle_cols, (18, 15, 10, 9), _TABLE_TREND),
    )
    return TabSpec(id="tab-transient-idle", name="Transient & Idle", widgets=widgets)


def _safety_tab() -> TabSpec:
    summary_cols = (
        "oil_pressure_kpa",
        "fuel_pressure_kpa",
        "fx:diff_fuel_pressure_kpa",
        "coolant_temp_c",
        "oil_temp_c",
        "intake_air_temp_c",
        "battery_v",
        *_EGT_CYLS,
    )
    egt_supply_alerts = [
        *[{"channel": ch, "op": ">", "value": "900"} for ch in _EGT_CYLS],
        {"channel": "battery_v", "op": "<", "value": "12.2"},
    ]
    widgets = (
        _scale(
            ("saf-oilp", "OIL PRESSURE", "oil_pressure_kpa"),
            0,
            (0.0, 600.0),
            options={
                "alert_mode": "all",
                "alerts": [
                    {"channel": "engine_rpm", "op": ">", "value": "1500"},
                    {"channel": "oil_pressure_kpa", "op": "<", "value": "150"},
                ],
            },
        ),
        _kpi(
            ("saf-diff-fp", "DIFF FUEL PRESS", "fx:diff_fuel_pressure_kpa"),
            4,
            options={
                "alert_mode": "all",
                "alerts": [
                    {"channel": "manifold_kpa", "op": ">", "value": "140"},
                    {"channel": "fx:diff_fuel_pressure_kpa", "op": "<", "value": "280"},
                ],
            },
        ),
        _kpi(("saf-fp", "FUEL PRESSURE", "fuel_pressure_kpa"), 8),
        _kpi(("saf-ect", "COOLANT", "coolant_temp_c"), 12, options=_COOLANT_ALERT),
        _kpi(
            ("saf-oilt", "OIL TEMP", "oil_temp_c"),
            16,
            options={"alerts": [{"channel": "oil_temp_c", "op": ">", "value": "125"}]},
        ),
        _kpi(("saf-iat", "INTAKE AIR", "intake_air_temp_c"), 20),
        _kpi(
            ("saf-vbat", "BATTERY", "battery_v"),
            24,
            options={"alerts": [{"channel": "battery_v", "op": "<", "value": "12.2"}]},
        ),
        _plot(
            "saf-plot",
            "Pressures & Temperatures",
            [
                ["oil_pressure_kpa", "engine_rpm"],
                ["fuel_pressure_kpa", "fx:diff_fuel_pressure_kpa"],
                ["coolant_temp_c", "oil_temp_c", "intake_air_temp_c"],
            ],
            (0, 3, 18, 12),
            {
                "yMode": "dual",
                "alerts": [
                    {"channel": "coolant_temp_c", "op": ">", "value": "100"},
                    {"channel": "oil_temp_c", "op": ">", "value": "125"},
                ],
            },
        ),
        _bars(
            "saf-egt-bars",
            "EGT Cyl 1-4",
            _EGT_CYLS,
            (18, 3, 10, 8),
            {
                "orientation": "vertical",
                "scaleMode": "fixed",
                "min": 200.0,
                "max": 1000.0,
                "alerts": _ANY_EGT_ALERT,
            },
        ),
        _bars(
            "saf-press-bars",
            "Pressure Margins",
            ("oil_pressure_kpa", "fuel_pressure_kpa", "fx:diff_fuel_pressure_kpa"),
            (18, 11, 10, 4),
            {"orientation": "horizontal", "scaleMode": "per-channel"},
        ),
        _plot(
            "saf-egt-plot",
            "EGT Cylinder Balance & Supply",
            [list(_EGT_CYLS), ["battery_v", "baro_kpa"]],
            (0, 15, 18, 10),
            {"yMode": "dual", "alerts": egt_supply_alerts},
        ),
        _table(
            "saf-summary-table",
            "Safety Summary",
            summary_cols,
            (18, 15, 10, 10),
            {**_SAFETY_UNCONDITIONAL_ALERTS, **_TABLE_TREND},
        ),
    )
    return TabSpec(id="tab-safety", name="Safety & Pressures", widgets=widgets)


def _pull_dyno_tab() -> TabSpec:
    pull_cols = (
        "engine_rpm",
        "vehicle_speed_kmh",
        "gear",
        "throttle_pct",
        "fx:manifold_gauge_kpa",
        "ignition_timing_deg",
        "knock_retard_deg",
        "afr",
        "injector_duty_pct",
    )
    ranges = [
        {"from": 0.0, "to": 100.0},
        {"from": 80.0, "to": 120.0},
        {"from": 100.0, "to": 200.0},
    ]
    widgets = (
        _scale(("pd-rpm", "ENGINE SPEED", "engine_rpm"), 0, (0.0, 8000.0)),
        _kpi(("pd-vss", "SPEED", "vehicle_speed_kmh"), 4, w=3),
        _kpi(("pd-gear", "GEAR", "gear"), 7, w=3, options=_PLAIN),
        _scale(("pd-boost", "BOOST", "fx:manifold_gauge_kpa"), 10, (-80.0, 140.0), w=3),
        _scale(
            ("pd-idc", "IDC", "injector_duty_pct"),
            13,
            (0.0, 100.0),
            w=3,
            options={"alerts": _IDC_ALERT},
        ),
        _w(
            ("pd-timers", "timers", "Accel Timers"),
            ("vehicle_speed_kmh",),
            (16, 0, 12, 5),
            {"ranges": ranges},
        ),
        _plot(
            "pd-plot",
            "WOT Pull Trace",
            [
                ["engine_rpm", "vehicle_speed_kmh", "gear"],
                ["ignition_timing_deg", "knock_retard_deg", "fx:manifold_gauge_kpa"],
                ["afr", "target_afr", "injector_duty_pct"],
            ],
            (0, 3, 16, 11),
            {"yMode": "normalized"},
        ),
        _table("pd-summary-table", "Pull Summary", pull_cols, (16, 5, 12, 9), _TABLE_TREND),
        _w(
            ("pd-road-dyno", "road_dyno", "Road Dyno"),
            (),
            (0, 14, 28, 11),
            {"preset": "generic_coupe"},
        ),
    )
    return TabSpec(id="tab-pull-dyno", name="Pull & Dyno", widgets=widgets)


def _dynamics_tab() -> TabSpec:
    dyn_cols = (
        "vehicle_speed_kmh",
        "lateral_g",
        "longitudinal_g",
        "yaw_rate_deg_s",
        "steering_angle_deg",
        "brake_switch",
        *_WHEEL_SPEEDS,
        "fx:rear_slip_pct",
    )
    widgets = (
        _kpi(("dyn-lat-g", "LATERAL G", "lateral_g"), 0),
        _kpi(("dyn-lon-g", "LONGITUDINAL G", "longitudinal_g"), 4),
        _kpi(("dyn-yaw", "YAW RATE", "yaw_rate_deg_s"), 8),
        _kpi(("dyn-steer", "STEERING", "steering_angle_deg"), 12),
        _kpi(("dyn-slip", "REAR SLIP", "fx:rear_slip_pct"), 16, w=3),
        _scale(("dyn-tps", "THROTTLE", "throttle_pct"), 19, (0.0, 100.0), w=3),
        _kpi(("dyn-gear", "GEAR", "gear"), 22, w=3, options=_PLAIN),
        _kpi(("dyn-brake", "BRAKE", "brake_switch"), 25, w=3, options=_PLAIN),
        _plot(
            "dyn-plot",
            "Chassis Dynamics",
            [["lateral_g", "longitudinal_g"], ["yaw_rate_deg_s", "steering_angle_deg"]],
            (0, 3, 17, 11),
            _DUAL,
        ),
        _bars(
            "dyn-wheels-bars",
            "Wheel speeds",
            _WHEEL_SPEEDS,
            (17, 3, 11, 6),
            {"orientation": "horizontal", "scaleMode": "fixed", "min": 0.0, "max": 240.0},
        ),
        _bars(
            "dyn-g-bars",
            "G-Force & Slip Balance",
            ("lateral_g", "longitudinal_g", "fx:rear_slip_pct"),
            (17, 9, 11, 5),
            {"orientation": "horizontal", "scaleMode": "fixed", "min": -3.5, "max": 3.5},
        ),
        _plot(
            "dyn-wheels-plot",
            "Wheel Speeds & Slip",
            [list(_WHEEL_SPEEDS), ["fx:rear_slip_pct", "brake_switch"]],
            (0, 14, 17, 10),
            _DUAL,
        ),
        _table("dyn-table", "Chassis, Brakes & Slip", dyn_cols, (17, 14, 11, 10), _TABLE_TREND),
    )
    return TabSpec(id="tab-dynamics", name="Dynamics", widgets=widgets)


def build_demo_tabs() -> tuple[TabSpec, ...]:
    """Return all 8 tabs of the built-in Demo Preset."""
    return (
        _overview_tab(),
        _fuel_tab(),
        _ignition_tab(),
        _boost_vvt_tab(),
        _transient_idle_tab(),
        _safety_tab(),
        _pull_dyno_tab(),
        _dynamics_tab(),
    )
