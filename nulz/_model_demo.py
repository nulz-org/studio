"""Universal synthetic multi-channel telemetry generator and built-in demo channel catalog."""

from __future__ import annotations

import math
import time
from dataclasses import dataclass
from functools import lru_cache
from typing import TYPE_CHECKING

from nulz import descriptions
from nulz._model_core import SnapshotRecord
from nulz.channels import UNIVERSAL_SEMANTIC_PRIORITY, ChannelSpec

if TYPE_CHECKING:
    from collections.abc import Mapping

_CANONICAL_PERIOD_S = 24.0
_CYCLE_DT_S = 0.02
_CYCLE_STEPS = 1200  # 24.0 / 0.02
_MASS_KG = 1450.0
_CD = 0.30
_FRONTAL_AREA_M2 = 2.08
_CRR = 0.013
_GRAVITY = 9.80665
_AIR_DENSITY = 1.2041  # 20 degC, 101.325 kPa, 0% RH
_AERO_K = 0.5 * _AIR_DENSITY * _CD * _FRONTAL_AREA_M2
_F_ROLL = _CRR * _MASS_KG * _GRAVITY
_FINAL_DRIVE = 3.730
_TIRE_DIAMETER_M = 0.6532  # 245/40R18
_TIRE_RADIUS_M = _TIRE_DIAMETER_M * 0.5
_TIRE_CIRCUMFERENCE_M = math.pi * _TIRE_DIAMETER_M
_TRACK_WIDTH_M = 1.56
_GEAR_RATIOS: tuple[float, ...] = (3.40, 2.15, 1.450, 1.08, 0.86, 0.70)
_IDLE_RPM = 800.0
_KNOCK_EVENTS_PER_CYCLE = 3

# Channel descriptor rows: key, label, group, unit, digits, alias, semantics.
_DEMO_SPECS: tuple[tuple[str, str, str, str, int, str, tuple[str, ...]], ...] = (
    # Engine, fuel, airflow, ignition, knock, throttle, and gearing channels.
    ("engine_rpm", "Engine speed", "Engine", "RPM", 0, "rpm", ("engine_speed",)),
    ("vehicle_speed_kmh", "Vehicle speed", "Vehicle", "km/h", 1, "vss", ("vehicle_speed",)),
    ("throttle_pct", "Throttle position", "Engine", "%", 1, "tps", ("throttle_pos",)),
    ("throttle_target_pct", "Throttle target", "Engine", "%", 1, "tps_tgt", ()),
    ("accel_pedal_pct", "Accelerator pedal", "Engine", "%", 1, "app", ("accel_pedal_pos",)),
    ("engine_load_pct", "Engine load", "Engine", "%", 1, "load", ("engine_load",)),
    ("ignition_timing_deg", "Ignition timing", "Ignition", "deg", 1, "ign", ("ignition_timing",)),
    ("knock_retard_deg", "Knock retard", "Ignition", "deg", 1, "kr", ("knock_retard",)),
    ("knock_count", "Knock count", "Ignition", "", 0, "knock_cnt", ("knock_count",)),
    ("knock_cyl1_deg", "Knock Cyl 1", "Ignition", "deg", 1, "kr_c1", ()),
    ("knock_cyl2_deg", "Knock Cyl 2", "Ignition", "deg", 1, "kr_c2", ()),
    ("knock_cyl3_deg", "Knock Cyl 3", "Ignition", "deg", 1, "kr_c3", ()),
    ("knock_cyl4_deg", "Knock Cyl 4", "Ignition", "deg", 1, "kr_c4", ()),
    ("afr", "Air-fuel ratio", "Fuel & Air", "AFR", 2, "afr", ("afr_b1",)),
    ("target_afr", "Target AFR", "Fuel & Air", "AFR", 2, "tgt_afr", ("target_afr",)),
    ("stft_pct", "Short-term fuel trim", "Fuel & Air", "%", 2, "stft", ("stft_b1",)),
    ("ltft_pct", "Long-term fuel trim", "Fuel & Air", "%", 2, "ltft", ("ltft_b1",)),
    ("maf_gps", "Mass air flow", "Fuel & Air", "g/s", 1, "maf", ("maf_total",)),
    ("manifold_kpa", "Manifold pressure", "Fuel & Air", "kPa", 1, "map", ("manifold_pressure",)),
    ("baro_kpa", "Barometric pressure", "Fuel & Air", "kPa", 1, "baro", ("baro_pressure",)),
    ("injector_duty_pct", "Injector duty cycle", "Fuel & Air", "%", 1, "idc", ()),
    ("gear", "Gear", "Vehicle", "", 0, "gear", ("gear_current",)),
    # Boost and VVT channels.
    ("target_boost_kpa", "Target boost", "Boost & VVT", "kPa", 1, "boost_tgt", ()),
    ("wgdc_pct", "Wastegate duty", "Boost & VVT", "%", 1, "wgdc", ()),
    ("vvt_intake_target_deg", "VVT intake target", "Boost & VVT", "deg", 1, "vvt_in_tgt", ()),
    ("vvt_intake_actual_deg", "VVT intake actual", "Boost & VVT", "deg", 1, "vvt_in", ()),
    ("vvt_exhaust_target_deg", "VVT exhaust target", "Boost & VVT", "deg", 1, "vvt_ex_tgt", ()),
    ("vvt_exhaust_actual_deg", "VVT exhaust actual", "Boost & VVT", "deg", 1, "vvt_ex", ()),
    # Thermal, pressure, and electrical supply channels.
    ("coolant_temp_c", "Coolant temperature", "Temperatures", "degC", 1, "ect", ("coolant_temp",)),
    (
        "intake_air_temp_c",
        "Intake air temperature",
        "Temperatures",
        "degC",
        1,
        "iat",
        ("intake_air_temp",),
    ),
    ("oil_temp_c", "Oil temperature", "Temperatures", "degC", 1, "oil_t", ("oil_temp",)),
    ("oil_pressure_kpa", "Oil pressure", "Pressures", "kPa", 0, "oil_p", ()),
    ("fuel_pressure_kpa", "Fuel pressure", "Pressures", "kPa", 0, "fuel_p", ()),
    ("egt_cyl1_c", "EGT Cyl 1", "Temperatures", "degC", 0, "egt_c1", ()),
    ("egt_cyl2_c", "EGT Cyl 2", "Temperatures", "degC", 0, "egt_c2", ()),
    ("egt_cyl3_c", "EGT Cyl 3", "Temperatures", "degC", 0, "egt_c3", ()),
    ("egt_cyl4_c", "EGT Cyl 4", "Temperatures", "degC", 0, "egt_c4", ()),
    ("battery_v", "Battery voltage", "Supply", "V", 2, "vbat", ("battery_voltage",)),
    # Chassis dynamics and wheel speed channels.
    ("lateral_g", "Lateral G", "Dynamics", "G", 2, "lat_g", ("lateral_g",)),
    ("longitudinal_g", "Longitudinal G", "Dynamics", "G", 2, "lon_g", ("longitudinal_g",)),
    ("yaw_rate_deg_s", "Yaw rate", "Dynamics", "deg/s", 1, "yaw", ("yaw_rate",)),
    ("steering_angle_deg", "Steering angle", "Dynamics", "deg", 1, "steer", ("steering_angle",)),
    ("brake_switch", "Brake switch", "Dynamics", "", 0, "brake", ("brake_switch",)),
    ("wheel_speed_fl_kmh", "Wheel speed FL", "Dynamics", "km/h", 1, "ws_fl", ("wheel_speed_fl",)),
    ("wheel_speed_fr_kmh", "Wheel speed FR", "Dynamics", "km/h", 1, "ws_fr", ("wheel_speed_fr",)),
    ("wheel_speed_rl_kmh", "Wheel speed RL", "Dynamics", "km/h", 1, "ws_rl", ("wheel_speed_rl",)),
    ("wheel_speed_rr_kmh", "Wheel speed RR", "Dynamics", "km/h", 1, "ws_rr", ("wheel_speed_rr",)),
)


def demo_channels(
    extra_descriptions: Mapping[str, str] | None = None,
) -> tuple[ChannelSpec, ...]:
    """Return ``ChannelSpec`` descriptors for all 47 built-in Demo telemetry channels."""
    return tuple(
        ChannelSpec(
            key=key,
            label=label,
            group=group,
            unit=unit,
            digits=digits,
            alias=alias,
            numeric=True,
            description=descriptions.describe(key, extra_descriptions),
            source="telemetry",
            raw_name=key,
            semantics=semantics,
            semantic_priority=UNIVERSAL_SEMANTIC_PRIORITY if semantics else 100,
        )
        for key, label, group, unit, digits, alias, semantics in _DEMO_SPECS
    )


DEMO_CHANNEL_KEYS: tuple[str, ...] = tuple(spec.key for spec in demo_channels())

_DISCRETE_KEYS: frozenset[str] = frozenset({"gear", "brake_switch", "knock_count"})
_CONT_KEYS: tuple[str, ...] = tuple(k for k in DEMO_CHANNEL_KEYS if k not in _DISCRETE_KEYS)
_KEY_ROUND_DIGITS: dict[str, int] = {
    key: min(3, digits + 1) if digits > 0 else 1 for key, _l, _g, _u, digits, _a, _s in _DEMO_SPECS
}


def _clamp(value: float, lo: float, hi: float) -> float:
    return max(lo, min(hi, value))


def _lag(current: float, target: float, dt: float, tau: float) -> float:
    alpha = 1.0 - math.exp(-dt / max(1e-4, tau))
    return current + alpha * (target - current)


def _rpm_for_speed(v_mps: float, gear: int) -> float:
    if gear <= 0:
        return _IDLE_RPM
    ratio = _GEAR_RATIOS[gear - 1]
    return (v_mps / _TIRE_CIRCUMFERENCE_M) * 60.0 * ratio * _FINAL_DRIVE


def _engine_wot_torque_nm(rpm: float) -> float:
    """Smooth turbo wheel-equivalent torque curve (~375 Nm plateau, ~310 WHP @ 6400 RPM)."""
    if rpm <= 1200.0:
        return 190.0
    if rpm < 3200.0:
        u = (rpm - 1200.0) / 2000.0
        s = 0.5 - 0.5 * math.cos(u * math.pi)
        return 190.0 + 198.0 * s
    if rpm <= 5400.0:
        u = (rpm - 3200.0) / 2200.0
        return 388.0 + 8.0 * math.sin(u * math.pi)
    u = _clamp((rpm - 5400.0) / 2100.0, 0.0, 1.0)
    return 388.0 - 118.0 * math.pow(u, 1.85)


@dataclass
class _SimState:
    phase: str = "idle"
    phase_t: float = 0.0
    v_mps: float = 0.0
    accel_mps2: float = 0.0
    gear: int = 0
    rpm: float = _IDLE_RPM
    shift_timer: float = 0.0
    shift_from_rpm: float = _IDLE_RPM
    shift_to_gear: int = 0
    accel_pedal: float = 0.0
    tps_target: float = 3.2
    tps: float = 3.2
    boost_kpa: float = -65.0
    wgdc: float = 0.0
    vvt_in_act: float = 0.0
    vvt_ex_act: float = 0.0
    afr: float = 14.7
    iat_c: float = 28.0
    coolant_c: float = 87.5
    oil_c: float = 93.0
    egt_c: float = 435.0
    brake: int = 1
    steer_deg: float = 0.0
    lat_g: float = 0.0
    yaw_deg_s: float = 0.0
    knock_count: int = 0
    knock_stage: int = 0


@dataclass(frozen=True)
class _ControlTargets:
    target_boost_kpa: float
    wgdc_target: float
    load_pct: float
    target_afr: float
    dfco_active: bool
    rear_slip_frac: float


def _step_idle_phase(st: _SimState, t: float) -> None:
    st.v_mps = 0.0
    st.accel_mps2 = 0.0
    st.gear = 0
    st.rpm = _IDLE_RPM + 18.0 * math.sin(t * 2.5)
    st.accel_pedal = 0.0
    st.tps_target = 3.2 + 0.2 * math.sin(t * 2.1)
    st.brake = 1 if t < 0.80 else 0
    st.steer_deg = 0.0
    st.lat_g = 0.0
    st.yaw_deg_s = 0.0
    if t >= 1.00:
        st.phase = "pull"
        st.phase_t = 0.0
        st.gear = 1
        st.brake = 0


def _step_pull_shift(st: _SimState, dt: float) -> None:
    st.shift_timer = max(0.0, st.shift_timer - dt)
    st.accel_pedal = 20.0
    st.tps_target = 16.0
    drag = _AERO_K * st.v_mps * st.v_mps + _F_ROLL
    st.accel_mps2 = -drag / _MASS_KG
    st.v_mps = max(0.0, st.v_mps + st.accel_mps2 * dt)
    next_rpm = _rpm_for_speed(st.v_mps, st.shift_to_gear)
    frac = 1.0 - (st.shift_timer / 0.16)
    st.rpm = st.shift_from_rpm + (next_rpm - st.shift_from_rpm) * _clamp(frac, 0.0, 1.0)
    if st.shift_timer <= 0.0:
        st.gear = st.shift_to_gear
        st.rpm = next_rpm


def _step_pull_phase(st: _SimState, dt: float) -> None:
    st.brake = 0
    st.steer_deg = 0.0
    st.lat_g = 0.0
    st.yaw_deg_s = 0.0
    if st.shift_timer > 0.0:
        _step_pull_shift(st, dt)
        return

    if st.gear == 1:
        ramp = _clamp(st.phase_t / 0.42, 0.0, 1.0)
        st.accel_pedal = 100.0 * (0.5 - 0.5 * math.cos(ramp * math.pi))
        st.tps_target = st.accel_pedal
        throttle_scale = _clamp(st.tps / 100.0, 0.25, 1.0)
    else:
        st.accel_pedal = 100.0
        st.tps_target = 100.0
        throttle_scale = 1.0

    gear_rpm = _rpm_for_speed(st.v_mps, st.gear)
    st.rpm = max(_IDLE_RPM + 1200.0 * (st.accel_pedal / 100.0), gear_rpm)
    ratio = _GEAR_RATIOS[st.gear - 1]
    tq_nm = _engine_wot_torque_nm(st.rpm) * throttle_scale
    f_drive = (tq_nm * ratio * _FINAL_DRIVE) / _TIRE_RADIUS_M
    if st.gear == 1:
        f_drive = min(f_drive, 0.74 * _MASS_KG * _GRAVITY)
    elif st.gear == 2:
        f_drive = min(f_drive, 0.68 * _MASS_KG * _GRAVITY)

    f_resist = _AERO_K * st.v_mps * st.v_mps + _F_ROLL
    st.accel_mps2 = (f_drive - f_resist) / _MASS_KG
    st.v_mps = max(0.0, st.v_mps + st.accel_mps2 * dt)
    st.rpm = max(_IDLE_RPM + 800.0, _rpm_for_speed(st.v_mps, st.gear))

    shift_rpms = {1: 5600.0, 2: 5050.0, 3: 7250.0}
    if st.gear in shift_rpms and st.rpm >= shift_rpms[st.gear]:
        st.shift_from_rpm = st.rpm
        st.shift_to_gear = st.gear + 1
        st.shift_timer = 0.16
    elif st.gear == 4 and st.v_mps >= 205.5 / 3.6:
        st.phase = "decel_dfco"
        st.phase_t = 0.0


def _step_decel_phase(st: _SimState, t: float, dt: float) -> None:
    st.accel_pedal = 0.0
    st.tps_target = 2.5
    st.brake = 1
    target_v = 56.0 / 3.6
    remaining = max(0.35, 20.1 - t)
    req_decel = (st.v_mps - target_v) / remaining
    ramp = _clamp(st.phase_t / 0.28, 0.0, 1.0)
    decel = _clamp(req_decel * (1.28 if st.v_mps > target_v + 1.5 else 1.0), 0.5, 10.2) * ramp
    st.accel_mps2 = -decel if st.v_mps > target_v else 0.0
    st.v_mps = max(target_v, st.v_mps + st.accel_mps2 * dt)
    st.gear = 4 if st.v_mps * 3.6 > 125.0 else 3
    st.rpm = max(1800.0, _rpm_for_speed(st.v_mps, st.gear))

    chicane_dur = 4.2
    if st.phase_t <= chicane_dur:
        u = st.phase_t / chicane_dur
        env = math.sin(u * math.pi)
        wave = math.sin(u * 2.0 * math.pi)
        st.steer_deg = 54.0 * env * wave
        st.lat_g = 0.74 * env * wave
        st.yaw_deg_s = math.degrees((st.lat_g * _GRAVITY) / max(st.v_mps, 6.0))
    else:
        st.steer_deg = 0.0
        st.lat_g = 0.0
        st.yaw_deg_s = 0.0

    if t >= 20.15:
        st.phase = "cruise"
        st.phase_t = 0.0
        st.brake = 0
        st.steer_deg = 0.0
        st.lat_g = 0.0
        st.yaw_deg_s = 0.0


def _step_cruise_phase(st: _SimState, t: float, dt: float) -> None:
    st.brake = 0
    st.gear = 3
    cruise_v = 56.0 / 3.6 + 0.3 * math.sin(st.phase_t * 3.0)
    st.accel_mps2 = _clamp((cruise_v - st.v_mps) * 2.0, -1.5, 1.5)
    st.v_mps = max(10.0, st.v_mps + st.accel_mps2 * dt)
    st.rpm = _rpm_for_speed(st.v_mps, st.gear)
    st.accel_pedal = 17.5 + 1.5 * math.sin(st.phase_t * 2.4)
    st.tps_target = st.accel_pedal
    st.steer_deg = 4.0 * math.sin(st.phase_t * 2.0)
    st.lat_g = 0.04 * math.sin(st.phase_t * 2.0)
    st.yaw_deg_s = math.degrees((st.lat_g * _GRAVITY) / max(st.v_mps, 6.0))
    if t >= 21.45:
        st.phase = "stop"
        st.phase_t = 0.0


def _step_stop_phase(st: _SimState, t: float, dt: float) -> None:
    st.accel_pedal = 0.0
    st.tps_target = 3.2
    st.brake = 1
    st.steer_deg = 0.0
    st.lat_g = 0.0
    st.yaw_deg_s = 0.0
    if st.v_mps > 0.08:
        rem = max(0.25, 23.40 - t)
        decel = _clamp((st.v_mps / rem) * 1.4, 2.0, 9.2)
        st.accel_mps2 = -decel
        st.v_mps = max(0.0, st.v_mps + st.accel_mps2 * dt)
    else:
        st.v_mps = 0.0
        st.accel_mps2 = 0.0
    if st.v_mps * 3.6 < 16.0:
        st.gear = 0
        st.rpm = _lag(st.rpm, _IDLE_RPM, dt, 0.14)
    else:
        st.gear = 2 if st.v_mps * 3.6 < 38.0 else 3
        st.rpm = max(_IDLE_RPM, _rpm_for_speed(st.v_mps, st.gear))


def _compute_control_targets(st: _SimState) -> _ControlTargets:
    if st.phase == "pull" and st.shift_timer <= 0.0:
        spool = _clamp((st.rpm - 1800.0) / 1800.0, 0.0, 1.0)
        taper = _clamp((st.rpm - 5800.0) / 1600.0, 0.0, 1.0)
        tps_scale = _clamp(st.tps / 100.0, 0.0, 1.0)
        target_boost = (110.0 * spool - 14.0 * taper) * tps_scale
        wgdc_target = (74.0 - 12.0 * taper) * tps_scale if target_boost > 5.0 else 0.0
        load_pct = _clamp(24.0 + 72.0 * tps_scale * (0.45 + 0.55 * spool), 20.0, 97.5)
        target_afr = 14.7 - 2.95 * _clamp((load_pct - 45.0) / 50.0, 0.0, 1.0)
        slip_by_gear = {1: 0.032, 2: 0.018, 3: 0.006, 4: 0.002}
        rear_slip = slip_by_gear.get(st.gear, 0.0) * tps_scale
        return _ControlTargets(
            target_boost_kpa=target_boost,
            wgdc_target=wgdc_target,
            load_pct=load_pct,
            target_afr=target_afr,
            dfco_active=False,
            rear_slip_frac=rear_slip,
        )

    if st.phase == "pull":
        return _ControlTargets(
            target_boost_kpa=0.0,
            wgdc_target=0.0,
            load_pct=22.0,
            target_afr=14.4,
            dfco_active=False,
            rear_slip_frac=0.0,
        )

    if st.phase == "decel_dfco":
        dfco = st.rpm > 1700.0 and st.phase_t > 0.14
        return _ControlTargets(
            target_boost_kpa=0.0,
            wgdc_target=0.0,
            load_pct=14.0,
            target_afr=14.7,
            dfco_active=dfco,
            rear_slip_frac=-0.006,
        )

    if st.phase == "cruise":
        return _ControlTargets(
            target_boost_kpa=0.0,
            wgdc_target=0.0,
            load_pct=34.0,
            target_afr=14.7,
            dfco_active=False,
            rear_slip_frac=0.0,
        )

    if st.phase == "stop":
        dfco = st.gear > 0 and st.rpm > 1650.0
        load_pct = 15.0 if dfco else 19.0
        rear_slip = -0.004 if st.v_mps > 3.0 else 0.0
        return _ControlTargets(
            target_boost_kpa=0.0,
            wgdc_target=0.0,
            load_pct=load_pct,
            target_afr=14.7,
            dfco_active=dfco,
            rear_slip_frac=rear_slip,
        )

    return _ControlTargets(
        target_boost_kpa=0.0,
        wgdc_target=0.0,
        load_pct=19.0,
        target_afr=14.7,
        dfco_active=False,
        rear_slip_frac=0.0,
    )


def _compute_knock_state(st: _SimState) -> tuple[float, float, float, float, float]:
    if not (st.phase == "pull" and st.gear == 3 and st.shift_timer <= 0.0):
        return 0.0, 0.0, 0.0, 0.0, 0.0
    if not (5400.0 <= st.rpm <= 5920.0):
        return 0.0, 0.0, 0.0, 0.0, 0.0

    u = (st.rpm - 5400.0) / 520.0
    if st.knock_stage == 0 and u >= 0.05:
        st.knock_count += 1
        st.knock_stage = 1
    elif st.knock_stage == 1 and u >= 0.25:
        st.knock_count += 1
        st.knock_stage = 2
    elif st.knock_stage == 2 and u >= 0.45:
        st.knock_count += 1
        st.knock_stage = 3

    c2 = -2.5 * math.sin(_clamp(u, 0.0, 1.0) * math.pi)
    u3 = _clamp((u - 0.14) / 0.80, 0.0, 1.0)
    c3 = -1.5 * math.sin(u3 * math.pi) if u >= 0.14 else 0.0
    kr = min(0.0, c2, c3)
    return 0.0, c2, c3, 0.0, kr


def _vvt_targets(st: _SimState, load_pct: float) -> tuple[float, float]:
    if st.gear == 0 or st.rpm < 1100.0:
        return 0.0, 0.0
    if st.phase == "cruise":
        return 12.0, -14.0
    if st.phase in ("decel_dfco", "stop"):
        return 4.0, -6.0
    mid = math.sin(_clamp((st.rpm - 1800.0) / 5400.0, 0.0, 1.0) * math.pi)
    load_s = _clamp(load_pct / 95.0, 0.0, 1.0)
    vvt_in = (14.0 + 20.0 * mid) * load_s
    vvt_ex = -(6.0 + 12.0 * mid) * load_s
    return vvt_in, vvt_ex


def _base_ignition_timing(st: _SimState, load_pct: float) -> float:
    if st.gear == 0 and st.v_mps < 0.5:
        return 14.5
    if st.phase == "cruise":
        return 33.0
    if st.phase in ("decel_dfco", "stop"):
        return 25.0
    rpm_adv = _clamp((st.rpm - 3200.0) / 4000.0, 0.0, 1.0) * 7.0
    load_ret = _clamp((load_pct - 40.0) / 55.0, 0.0, 1.0) * 18.0
    return _clamp(28.5 - load_ret + rpm_adv, 9.5, 36.0)


def _update_thermal_state(
    st: _SimState,
    ctrl: _ControlTargets,
    manifold_kpa: float,
    dt: float,
) -> tuple[float, float, float, float]:
    iat_target = 27.0 + 13.5 * _clamp((manifold_kpa - 101.3) / 110.0, 0.0, 1.0)
    st.iat_c = _lag(st.iat_c, iat_target, dt, 1.8)
    st.coolant_c = _lag(st.coolant_c, 87.5 + 2.2 * (ctrl.load_pct / 100.0), dt, 6.0)
    st.oil_c = _lag(st.oil_c, 92.5 + 8.5 * (ctrl.load_pct / 100.0), dt, 8.0)
    egt_target = (
        390.0
        if ctrl.dfco_active
        else (430.0 + 425.0 * (ctrl.load_pct / 100.0) * (0.45 + 0.55 * (st.rpm / 7250.0)))
    )
    st.egt_c = _lag(st.egt_c, egt_target, dt, 1.2)
    return (
        _clamp(st.egt_c - 5.0, 380.0, 845.0),
        _clamp(st.egt_c + 16.0, 380.0, 860.0),
        _clamp(st.egt_c + 9.0, 380.0, 855.0),
        _clamp(st.egt_c - 8.0, 380.0, 842.0),
    )


def _wheel_speeds_kmh(
    v_kmh: float,
    yaw_deg_s: float,
    rear_slip_frac: float,
) -> tuple[float, float, float, float]:
    if v_kmh <= 0.01:
        return 0.0, 0.0, 0.0, 0.0
    dv_corner_kmh = 0.5 * _TRACK_WIDTH_M * math.radians(yaw_deg_s) * 3.6
    rear_mult = 1.0 + rear_slip_frac
    return (
        max(0.0, v_kmh + dv_corner_kmh),
        max(0.0, v_kmh - dv_corner_kmh),
        max(0.0, (v_kmh + dv_corner_kmh) * rear_mult),
        max(0.0, (v_kmh - dv_corner_kmh) * rear_mult),
    )


def _record_step_sample(
    st: _SimState,
    ctrl: _ControlTargets,
    t: float,
    dt: float,
) -> tuple[tuple[float, ...], tuple[int, int, int]]:
    baro = 101.3
    desired_map = (
        baro + ctrl.target_boost_kpa
        if ctrl.target_boost_kpa > 1.0
        else (24.0 if ctrl.dfco_active else (24.0 + 0.65 * ctrl.load_pct))
    )
    tau_boost = 0.24 if desired_map > baro + st.boost_kpa else 0.14
    st.boost_kpa = _lag(st.boost_kpa, desired_map - baro, dt, tau_boost)
    manifold_kpa = _clamp(baro + st.boost_kpa, 20.0, 214.0)
    st.wgdc = _lag(st.wgdc, ctrl.wgdc_target, dt, 0.12)

    vvt_in_tgt, vvt_ex_tgt = _vvt_targets(st, ctrl.load_pct)
    st.vvt_in_act = _lag(st.vvt_in_act, vvt_in_tgt, dt, 0.14)
    st.vvt_ex_act = _lag(st.vvt_ex_act, vvt_ex_tgt, dt, 0.14)

    desired_afr = 20.2 if ctrl.dfco_active else ctrl.target_afr
    if st.phase == "pull" and st.gear == 1 and st.phase_t < 0.25 and ctrl.load_pct < 60.0:
        desired_afr = min(14.9, desired_afr + 0.3)
    st.afr = _lag(st.afr, desired_afr, dt, 0.18 if ctrl.dfco_active else 0.08)
    if ctrl.load_pct > 70.0:
        st.afr = min(st.afr, 12.6)

    closed_loop = not ctrl.dfco_active and ctrl.load_pct < 55.0
    stft = (1.6 * math.sin(t * 1.1) - 0.5 * math.cos(t * 2.3)) if closed_loop else 0.0
    ve = 0.72 + 0.21 * _clamp((st.rpm - 800.0) / 5600.0, 0.0, 1.0)
    maf_gps = max(2.5, 2.2 * (st.rpm / 120.0) * (manifold_kpa / 101.325) * ve * 1.18)
    idc = (
        0.0
        if ctrl.dfco_active
        else _clamp(
            ((maf_gps / max(10.0, st.afr)) / 30.0) * 100.0 + 0.9 * (st.rpm / 1200.0),
            0.0,
            79.5,
        )
    )

    kr1, kr2, kr3, kr4, kr = _compute_knock_state(st)
    ign = _base_ignition_timing(st, ctrl.load_pct) + kr
    egt1, egt2, egt3, egt4 = _update_thermal_state(st, ctrl, manifold_kpa, dt)
    oil_p = _clamp(170.0 + 0.075 * st.rpm, 210.0, 475.0)
    fuel_p = 380.0 + manifold_kpa + 1.5 * math.sin(t * 3.2)
    vbat = 14.15 + 0.06 * math.sin(t * 0.7) - (0.10 if st.rpm < 950.0 else 0.0)
    v_kmh = st.v_mps * 3.6
    ws_fl, ws_fr, ws_rl, ws_rr = _wheel_speeds_kmh(v_kmh, st.yaw_deg_s, ctrl.rear_slip_frac)

    row_map: dict[str, float] = {
        "engine_rpm": st.rpm,
        "vehicle_speed_kmh": v_kmh,
        "throttle_pct": st.tps,
        "throttle_target_pct": st.tps_target,
        "accel_pedal_pct": st.accel_pedal,
        "engine_load_pct": ctrl.load_pct,
        "ignition_timing_deg": ign,
        "knock_retard_deg": kr,
        "knock_cyl1_deg": kr1,
        "knock_cyl2_deg": kr2,
        "knock_cyl3_deg": kr3,
        "knock_cyl4_deg": kr4,
        "afr": st.afr,
        "target_afr": ctrl.target_afr,
        "stft_pct": stft,
        "ltft_pct": -0.9,
        "maf_gps": maf_gps,
        "manifold_kpa": manifold_kpa,
        "baro_kpa": baro,
        "injector_duty_pct": idc,
        "target_boost_kpa": ctrl.target_boost_kpa,
        "wgdc_pct": st.wgdc,
        "vvt_intake_target_deg": vvt_in_tgt,
        "vvt_intake_actual_deg": st.vvt_in_act,
        "vvt_exhaust_target_deg": vvt_ex_tgt,
        "vvt_exhaust_actual_deg": st.vvt_ex_act,
        "coolant_temp_c": st.coolant_c,
        "intake_air_temp_c": st.iat_c,
        "oil_temp_c": st.oil_c,
        "oil_pressure_kpa": oil_p,
        "fuel_pressure_kpa": fuel_p,
        "egt_cyl1_c": egt1,
        "egt_cyl2_c": egt2,
        "egt_cyl3_c": egt3,
        "egt_cyl4_c": egt4,
        "battery_v": vbat,
        "lateral_g": st.lat_g,
        "longitudinal_g": st.accel_mps2 / _GRAVITY,
        "yaw_rate_deg_s": st.yaw_deg_s,
        "steering_angle_deg": st.steer_deg,
        "wheel_speed_fl_kmh": ws_fl,
        "wheel_speed_fr_kmh": ws_fr,
        "wheel_speed_rl_kmh": ws_rl,
        "wheel_speed_rr_kmh": ws_rr,
    }
    return tuple(row_map[k] for k in _CONT_KEYS), (st.gear, st.brake, st.knock_count)


@lru_cache(maxsize=1)
def _canonical_cycle() -> tuple[
    tuple[tuple[float, ...], ...],
    tuple[tuple[int, int, int], ...],
]:
    """Precompute one deterministic 24.0 s physics trajectory at 50 Hz."""
    st = _SimState()
    cont_rows: list[tuple[float, ...]] = []
    disc_rows: list[tuple[int, int, int]] = []
    dt = _CYCLE_DT_S

    for step_idx in range(_CYCLE_STEPS + 1):
        t = step_idx * dt
        if st.phase == "idle":
            _step_idle_phase(st, t)
        elif st.phase == "pull":
            _step_pull_phase(st, dt)
        elif st.phase == "decel_dfco":
            _step_decel_phase(st, t, dt)
        elif st.phase == "cruise":
            _step_cruise_phase(st, t, dt)
        else:
            _step_stop_phase(st, t, dt)

        st.tps = _lag(st.tps, st.tps_target, dt, 0.06)
        ctrl = _compute_control_targets(st)
        cont_row, disc_row = _record_step_sample(st, ctrl, t, dt)
        cont_rows.append(cont_row)
        disc_rows.append(disc_row)
        st.phase_t += dt

    return tuple(cont_rows), tuple(disc_rows)


class DemoGenerator:
    """Universal synthetic 47-channel telemetry generator for demo and benchmarks.

    Produces deterministic idle, tip-in, multi-gear WOT pull, DFCO braking,
    chicane cornering, and cruise cycles matching ``VEHICLE_DYNO_PRESETS["generic_coupe"]``.
    """

    def __init__(self, *, period_seconds: float = _CANONICAL_PERIOD_S) -> None:
        self.period_seconds = max(4.0, float(period_seconds))
        self._elapsed: float = 0.0

    def reset(self) -> None:
        self._elapsed = 0.0

    def sample(self, elapsed_s: float) -> dict[str, float]:
        """Generate one deterministic 47-channel dictionary at ``elapsed_s`` seconds."""
        t = max(0.0, float(elapsed_s))
        completed_cycles = int(t // self.period_seconds)
        cycle_frac = (t % self.period_seconds) / self.period_seconds
        pos = cycle_frac * _CYCLE_STEPS
        idx0 = min(_CYCLE_STEPS - 1, int(pos))
        idx1 = idx0 + 1
        alpha = pos - idx0

        cont_rows, disc_rows = _canonical_cycle()
        row0 = cont_rows[idx0]
        row1 = cont_rows[idx1]
        gear, brake, cycle_knock = disc_rows[idx0]

        warmup = 1.0 - math.exp(-t / 50.0)
        out: dict[str, float] = {}
        for i, key in enumerate(_CONT_KEYS):
            val = row0[i] + alpha * (row1[i] - row0[i])
            if key == "coolant_temp_c":
                val = _clamp(val + 1.4 * warmup, 85.0, 92.0)
            elif key == "oil_temp_c":
                val = _clamp(val + 2.4 * warmup, 90.0, 104.0)
            out[key] = round(val, _KEY_ROUND_DIGITS[key])

        out["gear"] = float(gear)
        out["brake_switch"] = float(brake)
        out["knock_count"] = float(completed_cycles * _KNOCK_EVENTS_PER_CYCLE + cycle_knock)
        return out

    def next_snapshot(
        self,
        *,
        timestamp: float | None = None,
        received_monotonic: float | None = None,
    ) -> SnapshotRecord:
        ts = self._elapsed if timestamp is None else float(timestamp)
        mono = time.monotonic() if received_monotonic is None else float(received_monotonic)
        return SnapshotRecord(
            timestamp=ts,
            values=self.sample(ts),
            received_monotonic=mono,
            decoded=True,
        )

    def step(
        self,
        dt: float = 0.02,
        *,
        received_monotonic: float | None = None,
    ) -> SnapshotRecord:
        self._elapsed += max(0.0, float(dt))
        return self.next_snapshot(
            timestamp=self._elapsed,
            received_monotonic=received_monotonic,
        )


__all__ = [
    "DEMO_CHANNEL_KEYS",
    "DemoGenerator",
    "demo_channels",
]
