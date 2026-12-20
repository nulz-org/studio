"""Built-in universal starter workspace preset for nulz."""

from __future__ import annotations

from nulz.virtuals import VirtualParam
from nulz.workspace import (
    SessionPreset,
    TabSpec,
    WidgetSpec,
    Workspace,
    WORKSPACE_VERSION,
)


BUILTIN_PRESET_ID = "starter-telemetry"
BUILTIN_PRESET_NAME = "Starter Telemetry"
BUILTIN_PRESET_DESCRIPTION = (
    "Universal two-tab engine telemetry layout: Overview and Performance."
)


def default_virtuals() -> tuple[VirtualParam, ...]:
    """Return universal sample derived virtual (fx) parameters."""
    return (
        VirtualParam(
            id="vp-total-trim",
            name="Total Fuel Trim",
            alias="total_trim_pct",
            formula="stft_pct + ltft_pct",
            unit="%",
            digits=2,
            description="Combined short-term and long-term fuel trim correction (%).",
        ),
        VirtualParam(
            id="vp-lambda-eq",
            name="Lambda",
            alias="lambda_eq",
            formula="afr / 14.7",
            unit="lambda",
            digits=3,
            description="Equivalence ratio (lambda) derived from gasoline AFR.",
        ),
        VirtualParam(
            id="vp-boost-kpa",
            name="Manifold Gauge",
            alias="manifold_gauge_kpa",
            formula="manifold_kpa - 101.325",
            unit="kPa",
            digits=1,
            description="Manifold pressure relative to standard sea-level atmosphere (kPa).",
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
        _w(f"{prefix}-rpm", "scale", "ENGINE SPEED", ("engine_rpm",), 0, 0, 4, 3, {"face": "scale"}),
        _w(f"{prefix}-vss", "instrument", "VEHICLE SPEED", ("vehicle_speed_kmh",), 4, 0, 4, 3, {"face": "history"}),
        _w(f"{prefix}-tps", "instrument", "THROTTLE", ("throttle_pct",), 8, 0, 4, 3, {"face": "history"}),
        _w(f"{prefix}-load", "instrument", "ENGINE LOAD", ("engine_load_pct",), 12, 0, 4, 3, {"face": "history"}),
        _w(f"{prefix}-ign", "instrument", "IGNITION TIMING", ("ignition_timing_deg",), 16, 0, 4, 3, {"face": "history"}),
        _w(f"{prefix}-afr", "instrument", "AFR", ("afr",), 20, 0, 4, 3, {"face": "history"}),
        _w(
            f"{prefix}-ect",
            "instrument",
            "COOLANT",
            ("coolant_temp_c",),
            24,
            0,
            4,
            3,
            {
                "face": "history",
                "alerts": [{"channel": "coolant_temp_c", "op": ">", "value": "100"}],
            },
        ),
    )


def _overview_tab() -> TabSpec:
    widgets = (
        *_starter_hero("ovr"),
        _w(
            "ovr-main-plot",
            "plot",
            "Engine telemetry",
            ("engine_rpm", "throttle_pct", "engine_load_pct", "afr"),
            0,
            3,
            19,
            9,
            {
                "panes": [
                    ["engine_rpm", "throttle_pct"],
                    ["engine_load_pct", "afr"],
                ]
            },
        ),
        _w(
            "ovr-fuel-table",
            "table",
            "Air & Fuel",
            (
                "afr",
                "fx:lambda_eq",
                "stft_pct",
                "ltft_pct",
                "fx:total_trim_pct",
                "manifold_kpa",
                "fx:manifold_gauge_kpa",
            ),
            19,
            3,
            9,
            9,
            {},
        ),
        _w(
            "ovr-engine-table",
            "table",
            "Engine & Ignition",
            (
                "engine_rpm",
                "vehicle_speed_kmh",
                "throttle_pct",
                "engine_load_pct",
                "ignition_timing_deg",
            ),
            0,
            12,
            14,
            9,
            {},
        ),
        _w(
            "ovr-temps-table",
            "table",
            "Temperatures & Supply",
            (
                "coolant_temp_c",
                "intake_air_temp_c",
                "oil_temp_c",
                "battery_v",
            ),
            14,
            12,
            14,
            9,
            {
                "alerts": [
                    {"channel": "coolant_temp_c", "op": ">", "value": "100"},
                    {"channel": "battery_v", "op": "<", "value": "12.2"},
                ],
            },
        ),
    )
    return TabSpec(id="tab-overview", name="Overview", widgets=widgets)


def _performance_tab() -> TabSpec:
    widgets = (
        *_starter_hero("perf"),
        _w(
            "perf-pull-plot",
            "plot",
            "Pull trace",
            ("engine_rpm", "vehicle_speed_kmh", "ignition_timing_deg", "manifold_kpa"),
            0,
            3,
            18,
            9,
            {
                "panes": [
                    ["engine_rpm", "vehicle_speed_kmh"],
                    ["ignition_timing_deg", "manifold_kpa"],
                ]
            },
        ),
        _w(
            "perf-timers",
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
            "perf-trims-bars",
            "bars",
            "Fuel trims",
            ("stft_pct", "ltft_pct", "fx:total_trim_pct"),
            18,
            8,
            10,
            4,
            {"orientation": "horizontal", "scaleMode": "auto"},
        ),
    )
    return TabSpec(id="tab-performance", name="Performance", widgets=widgets)


def default_workspace() -> Workspace:
    """Return the built-in universal Starter Telemetry workspace."""
    tabs = (
        _overview_tab(),
        _performance_tab(),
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


__all__ = [
    "BUILTIN_PRESET_DESCRIPTION",
    "BUILTIN_PRESET_ID",
    "BUILTIN_PRESET_NAME",
    "builtin_presets",
    "default_virtuals",
    "default_workspace",
]
