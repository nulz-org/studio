"""Built-in starter workspace preset for VQ HR telemetry.

Provides one practical four-tab preset (Street, Fuel & Airflow, Ignition &
Knock, Rolling Launch) referencing only verified canonical channel keys and
built-in virtual (fx) parameters. None of these tabs are locked or protected
by the workspace engine: deleting every tab yields a valid empty workspace.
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
    "Four-tab starter layout for VQ25HR / VQ35HR / VQ37VHR telemetry: "
    "Street, Fuel & Airflow, Ignition & Knock, and Rolling Launch."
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


def _street_tab() -> TabSpec:
    widgets = (
        _w("st-rpm", "scale", "Engine speed", ("rpm",), 0, 0, 4, 3, {"face": "scale"}),
        _w("st-vss", "instrument", "Vehicle speed", ("vehicle_speed_kmh",), 4, 0, 4, 3, {"face": "history"}),
        _w("st-load", "scale", "Engine load", ("normalized_load",), 8, 0, 4, 3, {"face": "scale"}),
        _w("st-ign", "instrument", "Timing command", ("final_timing",), 12, 0, 4, 3, {"face": "history"}),
        _w("st-maf", "instrument", "Total airflow", ("maf_total",), 16, 0, 4, 3, {"face": "history"}),
        _w(
            "st-ect",
            "scale",
            "Coolant",
            ("coolant",),
            20,
            0,
            4,
            3,
            {
                "face": "scale",
                "alerts": [{"channel": "coolant", "op": ">", "value": "100"}],
            },
        ),
        _w(
            "st-vbat",
            "instrument",
            "Battery",
            ("battery_voltage",),
            24,
            0,
            4,
            3,
            {
                "face": "history",
                "alerts": [{"channel": "battery_voltage", "op": "<", "value": "12.2"}],
            },
        ),
        _w(
            "st-overview-plot",
            "plot",
            "Engine overview",
            ("rpm", "normalized_load", "final_timing", "knock_timing_state"),
            0,
            3,
            18,
            9,
            {
                "panes": [
                    ["rpm", "normalized_load"],
                    ["final_timing", "knock_timing_state"],
                ],
                "alerts": [{"channel": "knock_timing_state", "op": "<", "value": "0"}],
            },
        ),
        _w(
            "st-timers",
            "timers",
            "Accel timers",
            ("vehicle_speed_kmh",),
            18,
            3,
            10,
            5,
            {"ranges": [{"from": 0.0, "to": 100.0}, {"from": 100.0, "to": 200.0}]},
        ),
        _w(
            "st-context",
            "table",
            "Drivetrain & context",
            (
                "selected_map",
                "gear",
                "tcm_gear",
                "rolling_launch_phase",
                "iat",
                "oil_temperature_did_source",
            ),
            18,
            8,
            10,
            4,
            {},
        ),
        _w(
            "st-banks",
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
            0,
            12,
            14,
            8,
            {"paired": True, "history": True},
        ),
        _w(
            "st-knock-bars",
            "bars",
            "Knock margins",
            KNOCK_MARGIN_KEYS,
            14,
            12,
            14,
            8,
            {
                "orientation": "vertical",
                "scaleMode": "fixed",
                "min": 0.0,
                "max": 50.0,
                "alerts": [{"channel": "*", "op": "<", "value": "20"}],
            },
        ),
    )
    return TabSpec(id="tab-street", name="Street", widgets=widgets)


def _fuel_airflow_tab() -> TabSpec:
    widgets = (
        _w("fa-maf-total", "instrument", "Total airflow", ("maf_total",), 0, 0, 4, 3, {"face": "history"}),
        _w("fa-maf-avg", "instrument", "MAF AVG", ("fx:maf_avg",), 4, 0, 4, 3, {"face": "history"}),
        _w(
            "fa-maf-delta",
            "instrument",
            "MAF Delta",
            ("fx:maf_delta",),
            8,
            0,
            4,
            3,
            {
                "face": "history",
                "alerts": [{"channel": "fx:maf_delta", "op": ">", "value": "0.15"}],
            },
        ),
        _w("fa-bfs", "scale", "BFS", ("bfs",), 12, 0, 4, 3, {"face": "scale"}),
        _w("fa-afr1", "instrument", "Measured AFR B1", ("measured_afr_b1",), 16, 0, 4, 3, {"face": "history"}),
        _w("fa-afr2", "instrument", "Measured AFR B2", ("measured_afr_b2",), 20, 0, 4, 3, {"face": "history"}),
        _w("fa-af-state", "instrument", "A/F state factor", ("af_state_factor",), 24, 0, 4, 3, {"face": "history"}),
        _w(
            "fa-maf-plot",
            "plot",
            "MAF & Airflow",
            ("maf_b1", "maf_b2", "fx:maf_avg", "maf_total", "bfs"),
            0,
            3,
            14,
            9,
            {
                "panes": [
                    ["maf_b1", "maf_b2", "fx:maf_avg"],
                    ["maf_total", "bfs"],
                ]
            },
        ),
        _w(
            "fa-trim-plot",
            "plot",
            "AFR & Fuel Trims",
            ("measured_afr_b1", "measured_afr_b2", "stft_b1", "stft_b2", "fx:stft_delta"),
            14,
            3,
            14,
            9,
            {
                "panes": [
                    ["measured_afr_b1", "measured_afr_b2"],
                    ["stft_b1", "stft_b2", "fx:stft_delta"],
                ]
            },
        ),
        _w(
            "fa-trims-table",
            "table",
            "Fuel trims & AFR",
            (
                "measured_afr_b1",
                "measured_afr_b2",
                "stft_b1",
                "stft_b2",
                "ltft_b1",
                "ltft_b2",
                "ltft_learned_b1",
                "ltft_learned_b2",
                "ltft_adjustment_b1",
                "ltft_adjustment_b2",
            ),
            0,
            12,
            10,
            9,
            {"paired": True, "extrema": True},
        ),
        _w(
            "fa-throttle-table",
            "table",
            "Throttle & Injection",
            (
                "absolute_throttle",
                "throttle_target_channel_0",
                "throttle_target_channel_1",
                "tps_b1",
                "tps_b2",
                "app1",
                "app2",
                "injection_average_ms",
                "injection_0",
                "injection_1",
                "alpha_n_flow",
            ),
            10,
            12,
            9,
            9,
            {},
        ),
        _w(
            "fa-delta-bars",
            "bars",
            "MAF & Trim deltas",
            (
                "maf_b1",
                "maf_b2",
                "fx:maf_avg",
                "fx:maf_delta",
                "fx:stft_delta",
                "fx:afr_delta",
            ),
            19,
            12,
            9,
            9,
            {"orientation": "horizontal", "scaleMode": "per-channel"},
        ),
    )
    return TabSpec(id="tab-fuel-airflow", name="Fuel & Airflow", widgets=widgets)


def _ignition_knock_tab() -> TabSpec:
    widgets = (
        _w("ik-rpm", "scale", "Engine speed", ("rpm",), 0, 0, 4, 3, {"face": "scale"}),
        _w("ik-load", "scale", "Engine load", ("normalized_load",), 4, 0, 4, 3, {"face": "scale"}),
        _w("ik-timing", "instrument", "Timing command", ("final_timing",), 8, 0, 4, 3, {"face": "history"}),
        _w("ik-apc", "instrument", "APC command", ("apc_command",), 12, 0, 4, 3, {"face": "history"}),
        _w(
            "ik-knock-ret",
            "instrument",
            "Knock timing state",
            ("knock_timing_state",),
            16,
            0,
            4,
            3,
            {
                "face": "history",
                "alerts": [{"channel": "knock_timing_state", "op": "<", "value": "0"}],
            },
        ),
        _w(
            "ik-knock-cnt",
            "instrument",
            "Knock count",
            ("knock_count_latched",),
            20,
            0,
            4,
            3,
            {
                "face": "history",
                "alerts": [{"channel": "knock_count_latched", "op": ">", "value": "0"}],
            },
        ),
        _w(
            "ik-iat",
            "scale",
            "Intake air",
            ("iat",),
            24,
            0,
            4,
            3,
            {
                "face": "scale",
                "alerts": [{"channel": "iat", "op": ">", "value": "55"}],
            },
        ),
        _w(
            "ik-plot",
            "plot",
            "Ignition, Knock & CVTC",
            (
                "final_timing",
                "apc_command",
                "knock_timing_state",
                "intake_cvtc_actual_b1",
                "intake_cvtc_actual_b2",
                "intake_cvtc_target",
            ),
            0,
            3,
            18,
            9,
            {
                "panes": [
                    ["final_timing", "apc_command"],
                    ["knock_timing_state"],
                    [
                        "intake_cvtc_actual_b1",
                        "intake_cvtc_actual_b2",
                        "intake_cvtc_target",
                    ],
                ],
                "alerts": [{"channel": "knock_timing_state", "op": "<", "value": "0"}],
            },
        ),
        _w(
            "ik-margins",
            "bars",
            "Knock margins",
            KNOCK_MARGIN_KEYS,
            18,
            3,
            10,
            9,
            {
                "orientation": "vertical",
                "scaleMode": "fixed",
                "min": 0.0,
                "max": 50.0,
                "alerts": [{"channel": "*", "op": "<", "value": "20"}],
            },
        ),
        _w(
            "ik-knock-table",
            "table",
            "Knock state",
            (
                "knock_timing_state",
                "knock_surface_state",
                "knock_count_latched",
                "knock_channel_mask_latched",
                "knock_state_snapshot",
                "knock_branch_state",
                "fuel_inhibit_mask",
            ),
            0,
            12,
            10,
            9,
            {
                "extrema": True,
                "alerts": [
                    {"channel": "knock_timing_state", "op": "<", "value": "0"},
                    {
                        "channel": "knock_surface_state",
                        "op": "==",
                        "value": "HIGH DETONATION",
                    },
                ],
            },
        ),
        _w(
            "ik-cvtc-table",
            "table",
            "CVTC & Timing",
            (
                "intake_cvtc_actual_b1",
                "intake_cvtc_actual_b2",
                "intake_cvtc_target",
                "fx:cvtc_in_delta",
                "exhaust_cvtc_actual_b1",
                "exhaust_cvtc_actual_b2",
                "exhaust_cvtc_target",
                "intake_cvtc_duty_b1",
                "intake_cvtc_duty_b2",
                "injection_end_angle",
            ),
            10,
            12,
            10,
            9,
            {"paired": True},
        ),
        _w(
            "ik-torque-table",
            "table",
            "Torque & Load",
            (
                "calculated_load",
                "normalized_load",
                "engine_torque_state",
                "throttle_request_bounded",
                "request_flow",
                "throttle_target_shared",
                "transmission_reduction_state",
                "torque_transition_state",
            ),
            20,
            12,
            8,
            9,
            {},
        ),
    )
    return TabSpec(id="tab-ignition-knock", name="Ignition & Knock", widgets=widgets)


def _rolling_launch_tab() -> TabSpec:
    widgets = (
        _w("rl-rpm", "scale", "Engine speed", ("rpm",), 0, 0, 4, 3, {"face": "scale"}),
        _w("rl-vss", "instrument", "Speed 0x284", ("vehicle_speed_284_kmh",), 4, 0, 4, 3, {"face": "history"}),
        _w("rl-phase", "instrument", "Launch phase", ("rolling_launch_phase",), 8, 0, 4, 3, {"face": "history"}),
        _w("rl-reason", "instrument", "Launch reason", ("rolling_launch_abort_reason",), 12, 0, 4, 3, {"face": "history"}),
        _w("rl-apc", "instrument", "APC command", ("apc_command",), 16, 0, 4, 3, {"face": "history"}),
        _w("rl-dwell", "instrument", "Dwell angle", ("ignition_dwell_angle",), 20, 0, 4, 3, {"face": "history"}),
        _w("rl-map", "instrument", "Selected map", ("selected_map",), 24, 0, 4, 3, {"face": "history"}),
        _w(
            "rl-plot",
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
            "rl-bars",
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
            9,
            {
                "orientation": "horizontal",
                "scaleMode": "fixed",
                "min": 0.0,
                "max": 100.0,
            },
        ),
        _w(
            "rl-state-table",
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
            9,
            {},
        ),
        _w(
            "rl-samples-table",
            "table",
            "Timing & speed samples",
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
            9,
            {"history": True},
        ),
    )
    return TabSpec(id="tab-rolling-launch", name="Rolling Launch", widgets=widgets)


def default_workspace() -> Workspace:
    """Return a fresh copy of the built-in 4-tab VQ HR starter workspace."""
    tabs = (
        _street_tab(),
        _fuel_airflow_tab(),
        _ignition_knock_tab(),
        _rolling_launch_tab(),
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
    """Return the built-in preset catalog."""
    return (
        SessionPreset(
            id=BUILTIN_PRESET_ID,
            name=BUILTIN_PRESET_NAME,
            workspace=default_workspace(),
            builtin=True,
            description=BUILTIN_PRESET_DESCRIPTION,
        ),
    )
