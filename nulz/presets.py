"""Built-in starter workspace preset for VQ HR telemetry.

Provides the prototype-aligned three-tab preset (Primary, Extended, Dynamic)
referencing only verified canonical channel keys and built-in virtual (fx)
parameters. None of these tabs are locked or protected by the workspace engine:
deleting every tab yields a valid empty workspace.
"""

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
    "Three-tab starter layout for VQ25HR / VQ35HR / VQ37VHR telemetry: "
    "Primary, Extended, and Dynamic."
)

KNOCK_MARGIN_KEYS: tuple[str, ...] = tuple(
    f"knock_margin_min_ch{channel}" for channel in range(1, 7)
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
    """Top 7-instrument strip spanning 28 columns x 3 rows (matches prototype)."""
    return (
        _w(f"{prefix}-rpm", "scale", "ENGINE SPEED", ("rpm",), 0, 0, 4, 3, {"face": "scale"}),
        _w(f"{prefix}-vss", "instrument", "VEHICLE SPEED", ("vehicle_speed_kmh",), 4, 0, 4, 3, {"face": "history"}),
        _w(f"{prefix}-load", "instrument", "CALCULATED LOAD", ("calculated_load",), 8, 0, 4, 3, {"face": "history"}),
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
                "af_state_factor",
                "stft_b1",
                "stft_b2",
                "ltft_b1",
                "ltft_b2",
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
                "app1",
                "app2",
                "tps_b1",
                "tps_b2",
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
                    {"channel": "knock_surface_state", "op": "==", "value": "High Detonation"},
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
                "iat",
                "fuel_temperature_did_source",
                "oil_temperature_did_source",
                "stock_rpm",
                "gear",
                "tcm_gear",
                "selected_map",
                "rolling_launch_phase",
                "rolling_launch_abort_reason",
                "ascd_button",
                "dashboard_state",
                "gps_lat",
                "gps_lon",
                "gps_status",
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
            "ext-torque",
            "table",
            "Torque and requests",
            (
                "engine_torque_state",
                "throttle_request_bounded",
                "request_flow",
                "throttle_target_shared",
                "throttle_target_channel_0",
                "throttle_target_channel_1",
                "injection_end_angle",
                "transmission_reduction_state",
                "torque_transition_state",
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
                "ltft_learned_b1",
                "ltft_learned_b2",
                "ltft_adjustment_b1",
                "ltft_adjustment_b2",
                "af_adjustment_b1",
                "af_adjustment_b2",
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
            "ext-tps-proto",
            "table",
            "Throttle sensors and protocol",
            (
                "secondary_tps_b1",
                "secondary_tps_b2",
                "protocol_version",
                "profile_crc16",
            ),
            19,
            3,
            9,
            8,
            {},
        ),
        _w(
            "ext-learning",
            "table",
            "Learning and knock state",
            (
                "fuel_learning_permit_b",
                "fuel_learning_permit_a",
                "ltft_publication_neutral_control",
                "knock_state_snapshot",
                "knock_branch_state",
            ),
            19,
            11,
            9,
            11,
            {},
        ),
    )
    return TabSpec(id="tab-extended", name="Extended", widgets=widgets)


def _dynamic_tab() -> TabSpec:
    widgets = (
        *_starter_hero("dyn"),
        _w(
            "dyn-launch-plot",
            "plot",
            "Rolling Launch dynamics",
            (
                "rolling_launch_torque_fraction",
                "rolling_launch_law_output",
                "rolling_launch_integrator",
                "rolling_launch_effective_command",
                "rolling_launch_stock_command",
            ),
            0,
            3,
            18,
            9,
            {
                "panes": [
                    [
                        "rolling_launch_torque_fraction",
                        "rolling_launch_law_output",
                        "rolling_launch_integrator",
                    ],
                    [
                        "rolling_launch_effective_command",
                        "rolling_launch_stock_command",
                    ],
                ]
            },
        ),
        _w(
            "dyn-launch-bars",
            "bars",
            "Launch fractions",
            (
                "rolling_launch_torque_fraction",
                "rolling_launch_law_output",
                "rolling_launch_integrator",
                "rolling_launch_cut_fraction",
            ),
            18,
            3,
            10,
            5,
            {"orientation": "horizontal", "scaleMode": "fixed", "min": 0.0, "max": 100.0},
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
            "dyn-state-table",
            "table",
            "Launch control state",
            (
                "rolling_launch_status",
                "rolling_launch_mode_trim",
                "rolling_launch_speed_error",
                "rolling_launch_control_error",
                "rolling_launch_selected_target",
                "rolling_launch_cut_counter",
                "rolling_launch_consumed_q_sum",
                "rolling_launch_efficiency",
                "rolling_launch_accepted_button",
            ),
            0,
            12,
            14,
            10,
            {},
        ),
        _w(
            "dyn-samples-table",
            "table",
            "Timing and speed samples",
            (
                "rolling_launch_rpm_sample",
                "rolling_launch_speed_sample",
                "rolling_launch_stock_command",
                "rolling_launch_effective_command",
                "ignition_dwell_angle",
                "speed_frame_receive_age",
                "rolling_launch_speed_age",
            ),
            14,
            12,
            14,
            10,
            {"history": True},
        ),
    )
    return TabSpec(id="tab-dynamic", name="Dynamic", widgets=widgets)


def default_workspace() -> Workspace:
    """Return the built-in VQ HR Standard three-tab workspace."""
    tabs = (
        _primary_tab(),
        _extended_tab(),
        _dynamic_tab(),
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
