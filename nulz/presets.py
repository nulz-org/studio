"""Built-in starter workspace preset for VQ HR Telemetry v3."""

from __future__ import annotations

from tools.can_dashboard.virtuals import VirtualParam
from tools.can_dashboard.workspace import (
    SessionPreset,
    TabSpec,
    WidgetSpec,
    Workspace,
    WORKSPACE_VERSION,
)


BUILTIN_PRESET_ID = "vq-hr-standard"
BUILTIN_PRESET_NAME = "VQ HR Standard"
BUILTIN_PRESET_DESCRIPTION = (
    "Three-tab starter layout for VQ25HR / VQ35HR / VQ37VHR Telemetry v3: "
    "Primary, Extended, and Vehicle Dynamics."
)

KNOCK_MARGIN_KEYS: tuple[str, ...] = (
    "knock_margin_min_ch1",
    "knock_margin_min_ch2",
    "knock_margin_min_ch4",
    "knock_margin_min_ch6",
)


def default_virtuals() -> tuple[VirtualParam, ...]:
    """Return built-in bank-average and bank-delta virtual (fx) parameters."""
    return (
        VirtualParam(
            id="vp-maf-avg",
            name="MAF AVG",
            alias="maf_avg",
            formula="(mafb1 + mafb2) / 2",
            unit="V",
            digits=2,
            description="Average MAF sensor voltage across Bank 1 and Bank 2.",
        ),
        VirtualParam(
            id="vp-maf-delta",
            name="MAF Delta",
            alias="maf_delta",
            formula="mafb1 - mafb2",
            unit="V",
            digits=2,
            description="Bank-to-bank MAF voltage imbalance (B1 - B2).",
        ),
        VirtualParam(
            id="vp-stft-delta",
            name="STFT Delta",
            alias="stft_delta",
            formula="stft1 - stft2",
            unit="%",
            digits=2,
            description="Short-term fuel trim spread between Bank 1 and Bank 2.",
        ),
        VirtualParam(
            id="vp-afr-delta",
            name="AFR Delta",
            alias="afr_delta",
            formula="afr1 - afr2",
            unit="AFR",
            digits=2,
            description="Measured wideband AFR spread between Bank 1 and Bank 2.",
        ),
        VirtualParam(
            id="vp-cvtc-in-delta",
            name="Intake Cam Delta",
            alias="cvtc_in_delta",
            formula="cvtc_in1 - cvtc_in2",
            unit="degCA",
            digits=1,
            description="Intake CVTC actual phase spread between Bank 1 and Bank 2.",
        ),
    )


def _w(
    widget_id: str,
    widget_type: str,
    title: str,
    ids: tuple[str, ...] | list[str],
    x: int,
    y: int,
    w: int,
    h: int,
    options: dict | None = None,
) -> WidgetSpec:
    return WidgetSpec(
        id=widget_id,
        type=widget_type,
        title=title,
        ids=tuple(ids),
        x=x,
        y=y,
        w=w,
        h=h,
        options=dict(options or {}),
    )


def _starter_hero(prefix: str) -> tuple[WidgetSpec, ...]:
    """Top 7-instrument strip spanning 28 columns x 3 rows."""
    return (
        _w(f"{prefix}-rpm", "scale", "ENGINE SPEED", ("rpm",), 0, 0, 4, 3, {"face": "scale"}),
        _w(f"{prefix}-vss", "instrument", "VEHICLE SPEED", ("vehicle_speed_kmh",), 4, 0, 4, 3, {"face": "history"}),
        _w(f"{prefix}-load", "instrument", "NORMALIZED LOAD", ("normalized_load",), 8, 0, 4, 3, {"face": "history"}),
        _w(f"{prefix}-ign", "instrument", "TIMING COMMAND", ("final_timing",), 12, 0, 4, 3, {"face": "history"}),
        _w(f"{prefix}-maf", "instrument", "TOTAL AIRFLOW", ("maf_total",), 16, 0, 4, 3, {"face": "history"}),
        _w(f"{prefix}-inj", "instrument", "INJECTION CALC", ("injection_average_ms",), 20, 0, 4, 3, {"face": "history"}),
        _w(
            f"{prefix}-ect",
            "instrument",
            "COOLANT",
            ("coolant",),
            24,
            0,
            4,
            3,
            {
                "face": "history",
                "alerts": [{"channel": "coolant", "op": ">", "value": "100"}],
            },
        ),
    )


def _primary_tab() -> TabSpec:
    widgets = (
        *_starter_hero("pri"),
        _w(
            "pri-maf-plot",
            "plot",
            "Mass airflow",
            ("maf_b1", "maf_b2"),
            0,
            3,
            19,
            8,
            {"panes": [["maf_b1", "maf_b2"]]},
        ),
        _w(
            "pri-banks",
            "table",
            "Bank comparison",
            (
                "maf_b1",
                "maf_b2",
                "measured_afr_b1",
                "measured_afr_b2",
                "stft_b1",
                "stft_b2",
                "ltft_b1",
                "ltft_b2",
            ),
            19,
            3,
            9,
            8,
            {"paired": True},
        ),
        _w(
            "pri-air-fuel",
            "table",
            "Air and fuel",
            (
                "maf_b1",
                "maf_b2",
                "bfs",
                "normalized_load",
                "alpha_n_flow",
                "measured_afr_b1",
                "measured_afr_b2",
                "target_afr",
                "lambda_error_b1_pct",
                "lambda_error_b2_pct",
                "total_fuel_trim_b1_pct",
                "total_fuel_trim_b2_pct",
            ),
            0,
            11,
            7,
            15,
            {},
        ),
        _w(
            "pri-ign-cvtc",
            "table",
            "Ignition, throttle, and CVTC",
            (
                "apc_command",
                "app_180_pct",
                "throttle_target_channel_0",
                "absolute_throttle",
                "intake_cvtc_actual_b1",
                "intake_cvtc_actual_b2",
                "intake_cvtc_target",
                "exhaust_cvtc_target",
                "intake_cvtc_duty_b1",
                "intake_cvtc_duty_b2",
            ),
            7,
            11,
            7,
            15,
            {},
        ),
        _w(
            "pri-inj-knock",
            "table",
            "Injection and knock",
            (
                "injection_0",
                "injection_1",
                "idc_b1_pct",
                "idc_b2_pct",
                "fuel_inhibit_mask",
                "knock_timing_state",
                "knock_surface_state",
                "knock_count_latched",
                "knock_channel_mask_latched",
            ),
            14,
            11,
            7,
            9,
            {
                "alerts": [
                    {"channel": "knock_timing_state", "op": "<", "value": "0"},
                    {"channel": "knock_surface_state", "op": "==", "value": "HIGH DETONATION"},
                ]
            },
        ),
        _w(
            "pri-knock-bars",
            "bars",
            "Knock margins",
            KNOCK_MARGIN_KEYS,
            14,
            20,
            7,
            6,
            {
                "orientation": "vertical",
                "scaleMode": "fixed",
                "min": 0.0,
                "max": 50.0,
                "alerts": [{"channel": "*", "op": "<", "value": "20"}],
            },
        ),
        _w(
            "pri-temp-ctx",
            "table",
            "Temperatures and context",
            (
                "coolant",
                "iat",
                "oil_temperature_did_source",
                "battery_voltage",
                "stock_rpm",
                "gear",
                "tcm_gear",
                "selected_map",
                "rolling_launch_phase",
                "rolling_launch_abort_reason",
                "ascd_button",
                "dashboard_state",
            ),
            21,
            11,
            7,
            15,
            {},
        ),
    )
    return TabSpec(id="tab-primary", name="Primary", widgets=widgets)


def _extended_tab() -> TabSpec:
    widgets = (
        *_starter_hero("ext"),
        _w(
            "ext-tcm",
            "table",
            "Transmission and torque",
            (
                "request_flow",
                "tcm_gear",
                "tcm_target_gear",
                "tcm_output_speed",
                "tcm_turbine_speed",
                "tcm_speed_ratio",
                "can_actual_torque",
                "can_request",
                "can_limited_request",
                "can_parallel_torque",
            ),
            0,
            3,
            10,
            16,
            {},
        ),
        _w(
            "ext-trims",
            "table",
            "Trims and supply",
            (
                "stft_b1",
                "stft_b2",
                "ltft_b1",
                "ltft_b2",
                "total_fuel_trim_b1_pct",
                "total_fuel_trim_b2_pct",
                "af_state_factor",
                "battery_voltage",
            ),
            10,
            3,
            9,
            13,
            {
                "alerts": [{"channel": "battery_voltage", "op": "<", "value": "12.2"}],
            },
        ),
        _w(
            "ext-cvtc",
            "table",
            "CVTC detail",
            (
                "exhaust_cvtc_actual_b1",
                "exhaust_cvtc_actual_b2",
                "fx:cvtc_in_delta",
            ),
            10,
            16,
            9,
            6,
            {},
        ),
        _w(
            "ext-proto",
            "table",
            "Protocol and diagnostics",
            (
                "protocol_version",
                "schema_crc16",
                "telemetry_status",
                "snapshot_overrun_count",
                "tx_abort_count",
                "watch_state",
                "cmd_status",
                "mil_on_551",
            ),
            19,
            3,
            9,
            14,
            {},
        ),
    )
    return TabSpec(id="tab-extended", name="Extended", widgets=widgets)


def _dynamics_tab() -> TabSpec:
    widgets = (
        *_starter_hero("dyn"),
        _w(
            "dyn-g-plot",
            "plot",
            "Vehicle dynamics",
            ("lateral_g", "longitudinal_g", "yaw_rate_deg_s", "steering_angle_deg"),
            0,
            3,
            18,
            9,
            {
                "panes": [
                    ["lateral_g", "longitudinal_g"],
                    ["yaw_rate_deg_s", "steering_angle_deg"],
                ]
            },
        ),
        _w(
            "dyn-wheels-bars",
            "bars",
            "Wheel speeds",
            (
                "wheel_speed_fl_kmh",
                "wheel_speed_fr_kmh",
                "wheel_speed_rl_kmh",
                "wheel_speed_rr_kmh",
            ),
            18,
            3,
            10,
            5,
            {"orientation": "horizontal", "scaleMode": "auto"},
        ),
        _w(
            "dyn-timers",
            "timers",
            "Accel timers",
            ("vehicle_speed_kmh",),
            18,
            8,
            10,
            4,
            {"ranges": [{"from": 0.0, "to": 100.0}, {"from": 100.0, "to": 200.0}]},
        ),
        _w(
            "dyn-chassis-table",
            "table",
            "Chassis and brakes",
            (
                "lateral_g",
                "longitudinal_g",
                "yaw_rate_deg_s",
                "steering_angle_deg",
                "rear_wheel_slip_pct",
                "brake_pressure_raw",
                "brake_switch",
                "vdc_status_raw",
            ),
            0,
            12,
            14,
            10,
            {},
        ),
        _w(
            "dyn-watch-table",
            "table",
            "Dynamic Watch",
            (
                "watch_status",
                "watch_echo",
                "watch_slots",
                "watch_rate",
                "watch_unknown",
            ),
            14,
            12,
            14,
            10,
            {},
        ),
    )
    return TabSpec(id="tab-dynamics", name="Dynamics", widgets=widgets)


def default_workspace() -> Workspace:
    """Return the built-in VQ HR Standard three-tab workspace."""
    tabs = (
        _primary_tab(),
        _extended_tab(),
        _dynamics_tab(),
    )
    return Workspace(
        version=WORKSPACE_VERSION,
        active_tab_id=tabs[0].id,
        tabs=tabs,
        color_mode="significant",
        colors={},
        virtuals=default_virtuals(),
    )


def builtin_presets() -> tuple[SessionPreset, ...]:
    """Return the read-only catalog of built-in session presets."""
    return (
        SessionPreset(
            id=BUILTIN_PRESET_ID,
            name=BUILTIN_PRESET_NAME,
            workspace=default_workspace(),
            description=BUILTIN_PRESET_DESCRIPTION,
            builtin=True,
        ),
    )
