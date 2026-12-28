"""Deterministic physics-based road telemetry CSV generator for demo replay."""

from __future__ import annotations

import csv
import math
from dataclasses import dataclass
from typing import TYPE_CHECKING

from nulz.road_dyno import VehicleDynoProfile

if TYPE_CHECKING:
    from pathlib import Path

_DT = 0.05
_RHO_AIR = 1.2041


@dataclass(slots=True)
class _SimContext:
    prof: VehicleDynoProfile
    peak_torque_nm: float
    tire_circ_m: float
    total_3rd: float
    wheel_radius_m: float
    rows: list[dict[str, float]]
    marks: dict[str, float]
    t: float = 0.0

    def torque_nm(self, rpm: float) -> float:
        x = (rpm - 4850.0) / 2550.0
        shape = 1.0 - 0.23 * (x * x) + 0.045 * math.sin((rpm - 1900.0) / 850.0)
        if rpm > 6500.0:
            shape -= 0.075 * ((rpm - 6500.0) / 1000.0) ** 2
        return self.peak_torque_nm * max(0.62, shape)

    def emit(  # noqa: PLR0913
        self,
        *,
        rpm: float,
        speed_kmh: float,
        tps: float,
        load: float,
        ign: float,
        afr: float,
        stft: float,
        ltft: float,
        ect: float,
        iat: float,
        oil: float,
        map_kpa: float,
        batt: float,
    ) -> None:
        self.rows.append(
            {
                "time_s": round(self.t, 3),
                "engine_rpm": round(rpm, 1),
                "vehicle_speed_kmh": round(speed_kmh, 2),
                "throttle_pct": round(tps, 1),
                "engine_load_pct": round(load, 1),
                "ignition_timing_deg": round(ign, 2),
                "afr": round(afr, 2),
                "stft_pct": round(stft, 2),
                "ltft_pct": round(ltft, 2),
                "coolant_temp_c": round(ect, 1),
                "intake_air_temp_c": round(iat, 1),
                "oil_temp_c": round(oil, 1),
                "manifold_kpa": round(map_kpa, 1),
                "battery_v": round(batt, 2),
            }
        )


def _sim_sprint_0_200(ctx: _SimContext) -> float:
    prof = ctx.prof
    v_mps: float = 0.0
    gears = ((58.0, 3.84), (108.0, 2.35), (164.0, prof.gear_ratio), (260.0, 1.15))
    gear_idx = 0
    shift_cd = 0.0
    for _ in range(440):
        kmh = v_mps * 3.6
        while gear_idx + 1 < len(gears) and kmh >= gears[gear_idx][0]:
            gear_idx += 1
            shift_cd = 0.25
        gear = gears[gear_idx][1]
        rpm = max(1450.0, min(7350.0, (v_mps / ctx.tire_circ_m) * gear * prof.final_drive * 60.0))
        shifting = shift_cd > 0.0
        if shifting:
            shift_cd -= _DT
        tps = 24.0 if shifting else min(100.0, 25.0 + ctx.t * 240.0)
        tq = ctx.torque_nm(rpm) * (0.25 if shifting else 1.28)
        f_drive = min(11800.0, (tq * gear * prof.final_drive) / ctx.wheel_radius_m)
        f_drag = 0.5 * _RHO_AIR * prof.cd * prof.frontal_area_m2 * v_mps * v_mps
        f_roll = prof.crr * prof.mass_kg * 9.80665
        acc = max(0.35 if not shifting else -0.4, (f_drive - f_drag - f_roll) / prof.mass_kg)
        load_wave = math.sin(min(1.0, rpm / 5500.0) * math.pi * 0.65)
        load = 34.0 if shifting else min(100.0, 82.0 + 18.0 * load_wave + 1.2 * math.sin(ctx.t * 7))
        ign = 29.0 if shifting else 18.5 + 10.5 * (rpm / 7300.0) + 0.4 * math.sin(ctx.t * 5.0)
        afr = 14.2 if shifting else 12.45 - 0.35 * (rpm / 7300.0) + 0.08 * math.sin(ctx.t * 8.0)
        ctx.emit(
            rpm=rpm,
            speed_kmh=kmh,
            tps=tps,
            load=load,
            ign=ign,
            afr=afr,
            stft=1.2 * math.sin(ctx.t * 1.4) + 0.4,
            ltft=-0.55,
            ect=86.0 + 0.09 * ctx.t,
            iat=34.8 - 0.14 * min(ctx.t, 16.0),
            oil=91.5 + 0.18 * ctx.t,
            map_kpa=48.0 if shifting else 98.5 + 1.4 * math.sin(ctx.t * 3.1),
            batt=14.18 - 0.02 * math.sin(ctx.t * 2.0),
        )
        v_mps = float(max(0.0, v_mps + acc * _DT))
        ctx.t += _DT
        if kmh >= 206.0:
            break
    return float(v_mps)


def _sim_coastdown(ctx: _SimContext, v_mps: float) -> None:
    target_v = (2250.0 / (ctx.total_3rd * 60.0)) * ctx.tire_circ_m
    for step in range(44):
        frac = (step + 1) / 44.0
        smooth = 0.5 - 0.5 * math.cos(frac * math.pi)
        v_cur = v_mps * (1.0 - smooth) + target_v * smooth
        rpm = (v_cur / ctx.tire_circ_m) * ctx.total_3rd * 60.0
        coasting = frac < 0.55
        tps = 4.0 + 1.5 * math.sin(ctx.t * 3.0) if coasting else 18.0 + 4.0 * math.sin(ctx.t * 2.4)
        load = 18.0 + 2.0 * math.sin(ctx.t * 2) if coasting else 31.0 + 4.5 * math.sin(ctx.t * 2.4)
        ign = 33.5 + 1.2 * math.sin(ctx.t * 2.1) if coasting else 28.5 + 1.8 * math.sin(ctx.t * 2.4)
        afr = 17.8 - 3.0 * frac if coasting else 14.70 + 0.18 * math.sin(ctx.t * 5.2)
        ctx.emit(
            rpm=rpm,
            speed_kmh=v_cur * 3.6,
            tps=tps,
            load=load,
            ign=ign,
            afr=afr,
            stft=-0.8 + 0.9 * math.sin(ctx.t * 2.5),
            ltft=-0.55,
            ect=88.0 + 0.1 * math.sin(ctx.t),
            iat=32.4 + 0.2 * math.sin(ctx.t * 0.7),
            oil=95.0,
            map_kpa=28.0 if coasting else 44.0 + 4.0 * math.sin(ctx.t * 2.4),
            batt=14.16,
        )
        ctx.t += _DT


def _sim_cruise_approach(ctx: _SimContext) -> float:
    v_mps = (2250.0 / (ctx.total_3rd * 60.0)) * ctx.tire_circ_m
    for step in range(44):
        wobble = math.sin(step * 0.35)
        rpm = (v_mps / ctx.tire_circ_m) * ctx.total_3rd * 60.0 + 22.0 * wobble
        ctx.emit(
            rpm=rpm,
            speed_kmh=v_mps * 3.6,
            tps=19.5 + 3.2 * wobble,
            load=33.0 + 4.0 * wobble,
            ign=28.8 + 1.4 * math.sin(step * 0.42),
            afr=14.68 + 0.22 * math.sin(step * 0.95),
            stft=0.9 * math.sin(step * 0.55),
            ltft=-0.55,
            ect=88.0,
            iat=32.5 - 0.01 * step,
            oil=95.1,
            map_kpa=45.5 + 3.8 * wobble,
            batt=14.15,
        )
        ctx.t += _DT
    return v_mps


def _sim_wot_pull(ctx: _SimContext, v_mps: float) -> float:
    prof = ctx.prof
    ctx.marks["wot_start"] = ctx.t
    for pull_step in range(260):
        rpm = (v_mps / ctx.tire_circ_m) * ctx.total_3rd * 60.0
        if rpm >= 7250.0:
            break
        ramp = min(1.0, pull_step / 8.0)
        tps = 20.0 + 80.0 * (1.0 - (1.0 - ramp) ** 2)
        tq_wheel = ctx.torque_nm(rpm) * ctx.total_3rd * (0.4 + 0.6 * ramp)
        f_drive = tq_wheel / ctx.wheel_radius_m
        f_drag = 0.5 * _RHO_AIR * prof.cd * prof.frontal_area_m2 * v_mps * v_mps
        f_roll = prof.crr * prof.mass_kg * 9.80665
        acc = (f_drive - f_drag - f_roll) / prof.mass_kg

        r_n = (rpm - 2250.0) / 5000.0
        load_sin = math.sin(min(1.0, r_n * 1.15) * math.pi * 0.72)
        load = min(100.0, 34.0 + 64.0 * ramp * (0.86 + 0.16 * load_sin))
        ign_target = (
            17.8
            + 11.8 * (r_n**0.9)
            - 2.4 * math.exp(-(((r_n - 0.45) / 0.22) ** 2))
            + 0.25 * math.sin(pull_step * 0.6)
        )
        ign = 28.5 * (1.0 - ramp) + ign_target * ramp
        afr_target = 12.68 - 0.58 * r_n + 0.06 * math.sin(pull_step * 0.75)
        afr = 14.65 * (1.0 - ramp) + afr_target * ramp

        knock_env = math.exp(-(((rpm - 5580.0) / 140.0) ** 2))
        if knock_env > 0.35 and "knock" not in ctx.marks:
            ctx.marks["knock"] = ctx.t
        ign -= 1.8 * knock_env
        afr += 0.42 * knock_env

        if rpm >= 6700.0 and "peak_power" not in ctx.marks:
            ctx.marks["peak_power"] = ctx.t

        ctx.emit(
            rpm=rpm,
            speed_kmh=v_mps * 3.6,
            tps=tps,
            load=load,
            ign=ign,
            afr=afr,
            stft=0.65 + 1.15 * r_n + 1.1 * knock_env,
            ltft=-0.55,
            ect=88.0 + 1.5 * r_n,
            iat=32.4 - 2.3 * r_n,
            oil=95.1 + 3.2 * r_n,
            map_kpa=46.0 + 54.5 * ramp + 0.9 * math.sin(pull_step * 0.35),
            batt=14.14 + 0.03 * math.sin(pull_step * 0.2),
        )
        v_mps += acc * _DT
        ctx.t += _DT
    ctx.marks["wot_end"] = ctx.t
    return v_mps


def _sim_decel_tail(ctx: _SimContext, v_mps: float) -> None:
    for step in range(28):
        frac = step / 27.0
        v_mps = max(24.0, v_mps - 1.3 * _DT)
        rpm = (v_mps / ctx.tire_circ_m) * ctx.total_3rd * 60.0
        ctx.emit(
            rpm=rpm,
            speed_kmh=v_mps * 3.6,
            tps=5.5 + 1.0 * math.sin(step * 0.4),
            load=17.5 + 1.2 * math.sin(step * 0.3),
            ign=33.2 - 1.5 * frac,
            afr=16.8 - 2.0 * frac if step > 4 else 12.2 + step * 1.1,
            stft=-1.1 + 0.5 * frac,
            ltft=-0.55,
            ect=89.4,
            iat=30.6,
            oil=98.1,
            map_kpa=26.5 + 2.0 * frac,
            batt=14.21,
        )
        ctx.t += _DT


def simulate_organic_road_log(
    out_path: Path,
    *,
    peak_torque_nm: float,
    include_0_200: bool,
) -> dict[str, float]:
    """Simulate a deterministic road session: 0-206 sprint, cruise, and 3rd-gear WOT dyno pull."""
    prof = VehicleDynoProfile()
    ctx = _SimContext(
        prof=prof,
        peak_torque_nm=peak_torque_nm,
        tire_circ_m=math.pi * (prof.tire_diameter_mm / 1000.0),
        total_3rd=prof.gear_ratio * prof.final_drive,
        wheel_radius_m=(prof.tire_diameter_mm / 1000.0) / 2.0,
        rows=[],
        marks={},
    )
    if include_0_200:
        v_sprint = _sim_sprint_0_200(ctx)
        _sim_coastdown(ctx, v_sprint)
    v_cruise = _sim_cruise_approach(ctx)
    v_wot = _sim_wot_pull(ctx, v_cruise)
    _sim_decel_tail(ctx, v_wot)

    out_path.parent.mkdir(parents=True, exist_ok=True)
    with out_path.open("w", newline="", encoding="utf-8") as fh:
        writer = csv.DictWriter(fh, fieldnames=list(ctx.rows[0].keys()), lineterminator="\n")
        writer.writeheader()
        writer.writerows(ctx.rows)
    return ctx.marks
