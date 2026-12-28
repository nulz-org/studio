"""Declarative demo scenes, manual clock, showcase workspace, and AI chat fixtures."""

from __future__ import annotations

import os
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Literal

from nulz.agent.types import ChatMessage, ToolActivityRecord
from nulz.presets import default_virtuals
from nulz.workspace import TabSpec, WidgetSpec, Workspace

if TYPE_CHECKING:
    from collections.abc import Sequence

SceneMode = Literal["live", "replay"]
LiveTuningSceneState = Literal["armed", "disarmed_keep_ram", "off"]


def configure_deterministic_qt_env() -> None:
    """Pin Qt offscreen platform, scale factor, fonts, and UTF-8 locale before PySide6 import."""
    os.environ["QT_QPA_PLATFORM"] = "offscreen"
    os.environ["QT_SCALE_FACTOR"] = "1"
    os.environ["QT_AUTO_SCREEN_SCALE_FACTOR"] = "0"
    os.environ["QT_ENABLE_HIGHDPI_SCALING"] = "0"
    os.environ["TZ"] = "UTC"
    os.environ["LC_ALL"] = "C.UTF-8"
    if sys.platform == "win32" and "QT_QPA_FONTDIR" not in os.environ:
        fonts = Path(os.environ.get("WINDIR", r"C:\Windows")) / "Fonts"
        if fonts.is_dir():
            os.environ["QT_QPA_FONTDIR"] = str(fonts)


@dataclass(frozen=True, slots=True)
class DemoSceneSpec:
    """Declarative specification for one isolated showcase scene in docs/assets/demo.gif."""

    name: str
    title: str
    tab_key: str
    dock_id: str
    mode: SceneMode
    frames: int
    live_start_elapsed_s: float = 2.40
    live_warmup_ticks: int = 100
    live_tuning_state: LiveTuningSceneState = "off"
    pin_dyno_baseline: bool = False
    surface_widget_id: str | None = None
    yaw_start: float = -0.92
    yaw_end: float = -0.48
    pitch: float = 0.56
    zoom: float = 1.34
    replay_start_offset_s: float = 0.0
    replay_end_offset_s: float = 0.0


DEMO_SCENES: tuple[DemoSceneSpec, ...] = (
    DemoSceneSpec(
        name="rom-calibration",
        title="ROM Calibration & Live RAM Tuning",
        tab_key="rom",
        dock_id="rom_tree",
        mode="live",
        frames=20,
        live_start_elapsed_s=2.40,
        live_warmup_ticks=100,
        live_tuning_state="armed",
        surface_widget_id="rc-3d-surface",
        yaw_start=-0.92,
        yaw_end=-0.48,
        pitch=0.56,
        zoom=1.34,
    ),
    DemoSceneSpec(
        name="telemetry-replay",
        title="Telemetry & Replay Analysis",
        tab_key="telemetry",
        dock_id="channels",
        mode="replay",
        frames=18,
        live_tuning_state="off",
        replay_start_offset_s=0.6,
        replay_end_offset_s=0.3,
    ),
    DemoSceneSpec(
        name="performance-dyno",
        title="Virtual Road Dyno & Timers",
        tab_key="dyno",
        dock_id="channels",
        mode="replay",
        frames=18,
        live_tuning_state="off",
        pin_dyno_baseline=True,
        replay_start_offset_s=1.4,
        replay_end_offset_s=0.0,
    ),
    DemoSceneSpec(
        name="fuel-ai-assist",
        title="Fueling, Live RAM & AI Assist",
        tab_key="ai_fuel",
        dock_id="agent_chat",
        mode="live",
        frames=18,
        live_start_elapsed_s=5.60,
        live_warmup_ticks=100,
        live_tuning_state="armed",
        surface_widget_id="af-3d-surface",
        yaw_start=-0.76,
        yaw_end=-0.34,
        pitch=0.58,
        zoom=1.34,
    ),
)

SCENE_BY_NAME: dict[str, DemoSceneSpec] = {scene.name: scene for scene in DEMO_SCENES}


def resolve_scenes(names: Sequence[str] | None) -> tuple[DemoSceneSpec, ...]:
    """Resolve an optional list of scene names into ordered scene specs."""
    if names is None or not names:
        return DEMO_SCENES
    resolved: list[DemoSceneSpec] = []
    seen: set[str] = set()
    for raw in names:
        key = raw.strip().lower()
        if not key:
            continue
        spec = SCENE_BY_NAME.get(key)
        if spec is None:
            valid = ", ".join(SCENE_BY_NAME)
            raise ValueError(f"Unknown scene {raw!r}; valid scenes: {valid}")
        if key not in seen:
            seen.add(key)
            resolved.append(spec)
    return tuple(resolved) if resolved else DEMO_SCENES


class ManualClock:
    """Deterministic manual clock implementing ``nulz.controller_types.Clock``."""

    def __init__(
        self,
        *,
        monotonic_start: float = 1000.0,
        wall_start: float = 1_775_952_000.0,
    ) -> None:
        self._mono = float(monotonic_start)
        self._wall = float(wall_start)

    def monotonic(self) -> float:
        return self._mono

    def wall_time(self) -> float:
        return self._wall

    def strftime(self, fmt: str) -> str:
        return time.strftime(fmt, time.gmtime(self._wall))

    def advance(self, dt_s: float) -> float:
        delta = max(0.0, float(dt_s))
        self._mono += delta
        self._wall += delta
        return self._mono


def _build_rom_tab() -> TabSpec:
    return TabSpec(
        id="tab-rom-calibration",
        name="ROM Calibration",
        widgets=(
            WidgetSpec(
                id="rc-3d-table",
                type="rom3d",
                title="High-Octane Ignition Timing",
                ids=(),
                x=0,
                y=0,
                w=15,
                h=15,
                options={"table_id": "tbl-ign-main"},
            ),
            WidgetSpec(
                id="rc-3d-surface",
                type="rom3d",
                title="Ignition Timing · 3D Surface",
                ids=(),
                x=15,
                y=0,
                w=13,
                h=15,
                options={"table_id": "tbl-ign-main"},
            ),
            WidgetSpec(
                id="rc-2d-dbw",
                type="rom2d",
                title="Drive-by-Wire Torque Request",
                ids=(),
                x=0,
                y=15,
                w=10,
                h=8,
                options={"table_id": "tbl-dbw-2d"},
            ),
            WidgetSpec(
                id="rc-params",
                type="romparams",
                title="ROM Parameters",
                ids=(),
                x=10,
                y=15,
                w=8,
                h=8,
                options={},
            ),
            WidgetSpec(
                id="rc-trace",
                type="plot",
                title="Live Ignition & AFR Trace",
                ids=("ignition_timing_deg", "afr"),
                x=18,
                y=15,
                w=10,
                h=8,
                options={"panes": [["ignition_timing_deg", "afr"]]},
            ),
            WidgetSpec(
                id="rc-3d-fuel-peek",
                type="rom3d",
                title="Target Fuel Lambda",
                ids=(),
                x=0,
                y=23,
                w=15,
                h=14,
                options={"table_id": "tbl-fuel-main"},
            ),
            WidgetSpec(
                id="rc-3d-cam-peek",
                type="rom3d",
                title="Intake Cam Advance (VTC)",
                ids=(),
                x=15,
                y=23,
                w=13,
                h=14,
                options={"table_id": "tbl-cam-intake"},
            ),
        ),
    )


def _build_telemetry_tab() -> TabSpec:
    return TabSpec(
        id="tab-telemetry-replay",
        name="Telemetry & Replay",
        widgets=(
            WidgetSpec(
                id="tr-rpm",
                type="scale",
                title="ENGINE SPEED",
                ids=("engine_rpm",),
                x=0,
                y=0,
                w=6,
                h=3,
                options={"face": "scale"},
            ),
            WidgetSpec(
                id="tr-load",
                type="instrument",
                title="ENGINE LOAD",
                ids=("engine_load_pct",),
                x=6,
                y=0,
                w=5,
                h=3,
                options={"face": "history"},
            ),
            WidgetSpec(
                id="tr-tps",
                type="instrument",
                title="THROTTLE",
                ids=("throttle_pct",),
                x=11,
                y=0,
                w=4,
                h=3,
                options={"face": "history"},
            ),
            WidgetSpec(
                id="tr-ign",
                type="instrument",
                title="IGNITION TIMING",
                ids=("ignition_timing_deg",),
                x=15,
                y=0,
                w=5,
                h=3,
                options={"face": "history"},
            ),
            WidgetSpec(
                id="tr-afr",
                type="instrument",
                title="AFR",
                ids=("afr",),
                x=20,
                y=0,
                w=4,
                h=3,
                options={"face": "history"},
            ),
            WidgetSpec(
                id="tr-spd",
                type="instrument",
                title="VEHICLE SPEED",
                ids=("vehicle_speed_kmh",),
                x=24,
                y=0,
                w=4,
                h=3,
                options={"face": "history"},
            ),
            WidgetSpec(
                id="tr-plot-hero",
                type="plot",
                title="3rd Gear WOT Pull · Synchronized Multi-Pane Telemetry",
                ids=(
                    "engine_rpm",
                    "engine_load_pct",
                    "throttle_pct",
                    "manifold_kpa",
                    "ignition_timing_deg",
                    "afr",
                ),
                x=0,
                y=3,
                w=19,
                h=17,
                options={
                    "panes": [
                        ["engine_rpm"],
                        ["engine_load_pct", "throttle_pct", "manifold_kpa"],
                        ["ignition_timing_deg", "afr"],
                    ]
                },
            ),
            WidgetSpec(
                id="tr-bars",
                type="bars",
                title="Fuel Trim Balance",
                ids=("stft_pct", "ltft_pct", "fx:total_trim_pct"),
                x=0,
                y=20,
                w=19,
                h=5,
                options={
                    "orientation": "horizontal",
                    "scaleMode": "fixed",
                    "min": -5.0,
                    "max": 5.0,
                },
            ),
            WidgetSpec(
                id="tr-plot-peek",
                type="plot",
                title="Thermal Trend · Coolant, Oil & Intake Air",
                ids=("coolant_temp_c", "oil_temp_c", "intake_air_temp_c"),
                x=0,
                y=25,
                w=19,
                h=7,
                options={"panes": [["coolant_temp_c", "oil_temp_c", "intake_air_temp_c"]]},
            ),
            WidgetSpec(
                id="tr-airfuel",
                type="table",
                title="Air & Fuel",
                ids=(
                    "afr",
                    "fx:lambda_eq",
                    "stft_pct",
                    "ltft_pct",
                    "fx:total_trim_pct",
                    "manifold_kpa",
                    "fx:manifold_gauge_kpa",
                ),
                x=19,
                y=3,
                w=9,
                h=7,
                options={},
            ),
            WidgetSpec(
                id="tr-temps",
                type="table",
                title="Temperatures & Supply",
                ids=(
                    "coolant_temp_c",
                    "intake_air_temp_c",
                    "oil_temp_c",
                    "battery_v",
                    "vehicle_speed_kmh",
                ),
                x=19,
                y=10,
                w=9,
                h=5,
                options={},
            ),
            WidgetSpec(
                id="tr-note",
                type="note",
                title="Calibration Notes",
                ids=(),
                x=19,
                y=15,
                w=9,
                h=8,
                options={
                    "markdown": (
                        "**ECU-DEMO-01 · Stage 1 (98 RON)**\n\n"
                        "- **2400-5400 RPM:** `+2.0°` base timing clean, `0°` knock\n"
                        "- **5580 RPM / 99%:** lean bump `12.70 AFR` -> `-1.8°` dip\n"
                        "- **Action:** live-enrich Target Lambda `-0.02 λ` (`85-95%`)\n"
                        "- **Thermals:** Coolant `89°C`, Oil `97°C`, IAT `31°C`"
                    )
                },
            ),
            WidgetSpec(
                id="tr-eng-peek",
                type="table",
                title="Engine & Ignition",
                ids=("engine_rpm", "throttle_pct", "engine_load_pct", "ignition_timing_deg"),
                x=19,
                y=23,
                w=9,
                h=6,
                options={},
            ),
        ),
    )


def _build_dyno_tab() -> TabSpec:
    return TabSpec(
        id="tab-performance-dyno",
        name="Performance & Dyno",
        widgets=(
            WidgetSpec(
                id="pd-dyno",
                type="road_dyno",
                title="Virtual Road Dyno · Stage 1 vs Stock Baseline",
                ids=(),
                x=0,
                y=0,
                w=19,
                h=16,
                options={},
            ),
            WidgetSpec(
                id="pd-timers",
                type="timers",
                title="Acceleration Timers",
                ids=(),
                x=19,
                y=0,
                w=9,
                h=5,
                options={},
            ),
            WidgetSpec(
                id="pd-summary",
                type="table",
                title="Pull Telemetry Summary",
                ids=(
                    "engine_rpm",
                    "vehicle_speed_kmh",
                    "engine_load_pct",
                    "ignition_timing_deg",
                    "afr",
                    "manifold_kpa",
                    "oil_temp_c",
                ),
                x=19,
                y=5,
                w=9,
                h=7,
                options={},
            ),
            WidgetSpec(
                id="pd-bars",
                type="bars",
                title="Fuel Trim Balance",
                ids=("stft_pct", "ltft_pct", "fx:total_trim_pct"),
                x=19,
                y=12,
                w=9,
                h=4,
                options={
                    "orientation": "horizontal",
                    "scaleMode": "fixed",
                    "min": -5.0,
                    "max": 5.0,
                },
            ),
            WidgetSpec(
                id="pd-plot-spd",
                type="plot",
                title="Acceleration Speed Profile",
                ids=("vehicle_speed_kmh",),
                x=0,
                y=16,
                w=14,
                h=8,
                options={"panes": [["vehicle_speed_kmh"]]},
            ),
            WidgetSpec(
                id="pd-plot-ign",
                type="plot",
                title="Ignition Advance & AFR",
                ids=("ignition_timing_deg", "afr"),
                x=14,
                y=16,
                w=14,
                h=8,
                options={"panes": [["ignition_timing_deg", "afr"]]},
            ),
            WidgetSpec(
                id="pd-rpm-peek",
                type="plot",
                title="Engine Speed & Load Profile",
                ids=("engine_rpm", "engine_load_pct"),
                x=0,
                y=24,
                w=19,
                h=7,
                options={"panes": [["engine_rpm"]]},
            ),
            WidgetSpec(
                id="pd-temps-peek",
                type="table",
                title="Temperatures & Supply",
                ids=("coolant_temp_c", "intake_air_temp_c", "oil_temp_c", "battery_v"),
                x=19,
                y=24,
                w=9,
                h=7,
                options={},
            ),
        ),
    )


def _build_ai_fuel_tab() -> TabSpec:
    return TabSpec(
        id="tab-ai-calibration",
        name="Fuel & AI Assist",
        widgets=(
            WidgetSpec(
                id="af-3d-table",
                type="rom3d",
                title="Target Fuel Lambda",
                ids=(),
                x=0,
                y=0,
                w=15,
                h=15,
                options={"table_id": "tbl-fuel-main"},
            ),
            WidgetSpec(
                id="af-3d-surface",
                type="rom3d",
                title="Target Fuel Lambda · 3D Surface",
                ids=(),
                x=15,
                y=0,
                w=13,
                h=15,
                options={"table_id": "tbl-fuel-main"},
            ),
            WidgetSpec(
                id="af-trace",
                type="plot",
                title="Live AFR, Load & Ignition",
                ids=("engine_load_pct", "ignition_timing_deg", "afr"),
                x=0,
                y=15,
                w=18,
                h=8,
                options={"panes": [["ignition_timing_deg", "afr"]]},
            ),
            WidgetSpec(
                id="af-airfuel",
                type="table",
                title="Live Air & Fuel",
                ids=(
                    "afr",
                    "fx:lambda_eq",
                    "stft_pct",
                    "ltft_pct",
                    "fx:total_trim_pct",
                    "manifold_kpa",
                    "coolant_temp_c",
                ),
                x=18,
                y=15,
                w=10,
                h=8,
                options={},
            ),
            WidgetSpec(
                id="af-ign-peek",
                type="rom3d",
                title="High-Octane Ignition Timing",
                ids=(),
                x=0,
                y=23,
                w=15,
                h=14,
                options={"table_id": "tbl-ign-main"},
            ),
            WidgetSpec(
                id="af-cam-peek",
                type="rom3d",
                title="Intake Cam Advance (VTC)",
                ids=(),
                x=15,
                y=23,
                w=13,
                h=14,
                options={"table_id": "tbl-cam-intake"},
            ),
        ),
    )


def build_showcase_workspace(version: int) -> tuple[Workspace, dict[str, str]]:
    """Build 4 full-bleed dark-theme tabs with zero gaps and below-the-fold scroll."""
    tab_rom = _build_rom_tab()
    tab_telemetry = _build_telemetry_tab()
    tab_dyno = _build_dyno_tab()
    tab_ai_fuel = _build_ai_fuel_tab()
    ws = Workspace(
        version=version,
        tabs=(tab_rom, tab_telemetry, tab_dyno, tab_ai_fuel),
        active_tab_id=tab_rom.id,
        virtuals=default_virtuals(),
        colors={},
        color_mode="significant",
    )
    tab_ids = {
        "rom": tab_rom.id,
        "telemetry": tab_telemetry.id,
        "dyno": tab_dyno.id,
        "ai_fuel": tab_ai_fuel.id,
    }
    return ws, tab_ids


def build_demo_chat_turns() -> tuple[ChatMessage, ...]:
    """Build realistic vendor-agnostic multi-turn AI chat messages for the demo."""
    return (
        ChatMessage(
            id="demo-m1",
            role="user",
            text=(
                "Analyze 3rd-gear WOT pull #3 around 5600 RPM: why did timing dip "
                "and what changed vs stock?"
            ),
        ),
        ChatMessage(
            id="demo-m2",
            role="assistant",
            text=(
                "**Pull #3 diagnosis (5450-5750 RPM):**\n"
                "- At **5580 RPM / 99% load**, AFR briefly leaned to **12.70** (`0.86 λ`) "
                "while Stage 1 added **+2.0°** spark over stock, triggering `-1.8°` knock retard.\n"
                "- Virtual Road Dyno still shows **+19.0 kW / +31.1 Nm** over stock.\n\n"
                "Recommend live-enriching **Target Fuel Lambda** (`85-95%`, `4800-6400 RPM`) "
                "by `-0.02 λ` and trimming `-0.5°` at `5600-6400 RPM / 95%`."
            ),
            tool_activities=(
                ToolActivityRecord(
                    tool="replay_query_window",
                    label="Query WOT pull 5400-5900 RPM",
                    status="done",
                    duration_ms=38,
                ),
                ToolActivityRecord(
                    tool="rom_diff_summary",
                    label="Diff ecu01_stage1 vs stock",
                    status="done",
                    duration_ms=16,
                ),
            ),
        ),
        ChatMessage(
            id="demo-m3",
            role="user",
            text=(
                "Apply the -0.02 λ enrichment across 85-95% load (4800-6400 RPM) and "
                "-0.5° trim at 5600-6400 RPM / 95% in ECU RAM, then verify readback."
            ),
        ),
        ChatMessage(
            id="demo-m4",
            role="assistant",
            text=(
                "Synced **6 cells** in `Target Fuel Lambda` (`-0.02 λ`, e.g. `0.834 -> 0.814` "
                "at `5600 / 85%`, `0.792 -> 0.772` at `5600 / 95%`) and trimmed "
                "`High-Octane Ignition Timing` (`5600-6400 RPM / 95%`) by `-0.5°`.\n\n"
                "- **Live RAM:** 2/8 overlay slots active, readback verified OK\n"
                "- **Storage:** RAM overlay only; flash image untouched\n"
                "- Ready for a verification log pull before flashing."
            ),
            tool_activities=(
                ToolActivityRecord(
                    tool="rom_edit_cells",
                    label="Sync Target Fuel Lambda & Timing to ECU RAM",
                    status="done",
                    duration_ms=14,
                ),
                ToolActivityRecord(
                    tool="live_ram_readback",
                    label="Verify ECU RAM overlay readback (2/8 slots)",
                    status="done",
                    duration_ms=22,
                ),
            ),
        ),
    )
