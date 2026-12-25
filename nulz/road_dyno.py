"""Toolkit-free Road Dyno physics calculator for live and replayed WOT pulls.

Computes smoothed wheel (or flywheel-estimated) horsepower and torque curves
versus RPM from time-stamped RPM + vehicle speed (or RPM + gear/final-drive/tire
geometry), vehicle mass, aerodynamic drag (Cd * A), rolling resistance (Crr),
and atmospheric SAE J1349 / DIN 70020 correction factors.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import TYPE_CHECKING, Literal

from nulz_studio_sdk.dyno import (
    DRY_AIR_R,  # noqa: F401
    GRAVITY_MPS2,
    NM_TO_LBFT,
    VEHICLE_DYNO_PRESETS,  # noqa: F401
    WATTS_PER_HP,
    CorrectionStandard,  # noqa: F401
    VehicleDynoProfile,
    tire_diameter_mm_from_size,  # noqa: F401
)

if TYPE_CHECKING:
    from collections.abc import Sequence


@dataclass(frozen=True)
class DynoPoint:
    """One RPM-binned power and torque sample along a Road Dyno pull curve."""

    rpm: float
    hp: float
    kw: float
    torque_nm: float
    torque_lbft: float
    speed_kmh: float
    accel_mps2: float


@dataclass(frozen=True)
class DynoPullResult:
    """Complete smoothed Road Dyno pull curve and peak summary metrics."""

    profile_name: str
    points: tuple[DynoPoint, ...]
    peak_hp: float
    peak_hp_rpm: float
    peak_kw: float
    peak_torque_nm: float
    peak_torque_lbft: float
    peak_torque_rpm: float
    correction_factor: float
    t_start: float
    t_end: float
    speed_source: Literal["vss", "rpm_gear"]
    sample_count: int


def _weighted_smooth(values: Sequence[float], window: int) -> list[float]:
    """Symmetric triangular-weighted moving average preserving endpoints."""
    n = len(values)
    if n < 3 or window <= 1:
        return list(values)
    half = min(window // 2, (n - 1) // 2)
    if half <= 0:
        return list(values)
    out: list[float] = []
    for i in range(n):
        lo = max(0, i - half)
        hi = min(n - 1, i + half)
        # Keep symmetry around i so boundary points are not biased toward the interior.
        span = min(i - lo, hi - i)
        if span == 0:
            out.append(values[i])
            continue
        w_sum = 0.0
        v_sum = 0.0
        for off in range(-span, span + 1):
            w = float(span + 1 - abs(off))
            v_sum += w * values[i + off]
            w_sum += w
        out.append(v_sum / w_sum)
    return out


def _derivative_nonuniform(times: Sequence[float], values: Sequence[float]) -> list[float]:
    """Second-order accurate central derivative on non-uniform time stamps."""
    n = len(times)
    if n < 2:
        return [0.0] * n
    deriv = [0.0] * n
    dt0 = times[1] - times[0]
    deriv[0] = (values[1] - values[0]) / dt0 if dt0 > 1e-9 else 0.0
    for i in range(1, n - 1):
        dt = times[i + 1] - times[i - 1]
        if dt > 1e-9:
            deriv[i] = (values[i + 1] - values[i - 1]) / dt
        else:
            deriv[i] = deriv[i - 1]
    dtn = times[-1] - times[-2]
    deriv[-1] = (values[-1] - values[-2]) / dtn if dtn > 1e-9 else deriv[-2]
    return deriv


def _local_linear_smooth_and_slope(
    times: Sequence[float],
    values: Sequence[float],
    window: int,
) -> tuple[list[float], list[float]]:
    """Estimate smoothed values and local linear dv/dt over a moving window including edges."""
    n = len(times)
    if n == 0:
        return [], []
    if n == 1:
        return [float(values[0])], [0.0]
    win = max(3, min(n, int(window)))
    if win % 2 == 0 and win < n:
        win += 1
    half = win // 2
    smooth_vals: list[float] = []
    slopes: list[float] = []
    for i in range(n):
        lo = i - half
        hi = i + half
        if lo < 0:
            hi = min(n - 1, hi - lo)
            lo = 0
        if hi >= n:
            lo = max(0, lo - (hi - (n - 1)))
            hi = n - 1
        cnt = hi - lo + 1
        t_mean = sum(times[lo : hi + 1]) / cnt
        v_mean = sum(values[lo : hi + 1]) / cnt
        s_tt = 0.0
        s_tv = 0.0
        for k in range(lo, hi + 1):
            dt_k = times[k] - t_mean
            s_tt += dt_k * dt_k
            s_tv += dt_k * (values[k] - v_mean)
        slope = (s_tv / s_tt) if s_tt > 1e-12 else 0.0
        slopes.append(slope)
        smooth_vals.append(v_mean + slope * (times[i] - t_mean))
    return smooth_vals, slopes


def _segment_score(seg: Sequence[tuple[float, float, float]]) -> float:
    if len(seg) < 5:
        return 0.0
    return max(0.0, seg[-1][1] - seg[0][1])


def _extract_best_pull_segment(
    samples: Sequence[tuple[float, float, float]],
    *,
    min_rpm: float,
    max_rpm: float,
    max_gap_s: float = 0.5,
    rpm_drop_tol: float = 120.0,
) -> list[tuple[float, float, float]]:
    """Find the longest monotonic accelerating segment ``(t, rpm, v_mps)``."""
    best: list[tuple[float, float, float]] = []
    cur: list[tuple[float, float, float]] = []
    peak_rpm = -math.inf

    for t, rpm, v_mps in samples:
        if rpm < min_rpm or rpm > max_rpm or v_mps <= 0.5:
            if _segment_score(cur) > _segment_score(best):
                best = cur
            cur = []
            peak_rpm = -math.inf
            continue
        if cur:
            dt = t - cur[-1][0]
            if abs(dt) <= 1e-6:
                prev_t, prev_rpm, prev_v = cur[-1]
                merged_rpm = 0.5 * (prev_rpm + rpm)
                cur[-1] = (prev_t, merged_rpm, 0.5 * (prev_v + v_mps))
                peak_rpm = max(peak_rpm, merged_rpm)
                continue
            if dt < -1e-6 or dt > max_gap_s or rpm < (peak_rpm - rpm_drop_tol):
                if _segment_score(cur) > _segment_score(best):
                    best = cur
                cur = [(t, rpm, v_mps)]
                peak_rpm = rpm
                continue
        cur.append((t, rpm, v_mps))
        peak_rpm = max(peak_rpm, rpm)

    return cur if _segment_score(cur) > _segment_score(best) else best


def _count_valid_positive(values: Sequence[float | None], limit: int, min_val: float) -> int:
    count = 0
    for i in range(min(limit, len(values))):
        val = values[i]
        if val is not None:
            fval = float(val)
            if math.isfinite(fval) and fval > min_val:
                count += 1
    return count


def _count_valid_finite(values: Sequence[float | None], limit: int) -> int:
    count = 0
    for i in range(min(limit, len(values))):
        val = values[i]
        if val is not None and math.isfinite(float(val)):
            count += 1
    return count


def _sample_passes_throttle(
    throttle_pct: Sequence[float | None] | None,
    idx: int,
    min_throttle_pct: float,
) -> bool:
    if throttle_pct is None:
        return True
    if idx >= len(throttle_pct):
        return False
    tv = throttle_pct[idx]
    return tv is not None and math.isfinite(float(tv)) and float(tv) >= min_throttle_pct


def _sample_speed_mps(
    speeds_kmh: Sequence[float | None] | None,
    idx: int,
    rpm: float,
    prof: VehicleDynoProfile,
) -> float | None:
    if speeds_kmh is None:
        return prof.speed_mps_for_rpm(rpm)
    if idx >= len(speeds_kmh):
        return None
    sv = speeds_kmh[idx]
    if sv is None or not math.isfinite(float(sv)):
        return None
    return float(sv) / 3.6


def _collect_dyno_samples(
    times: Sequence[float | None],
    rpms: Sequence[float | None],
    prof: VehicleDynoProfile,
    *,
    active_speeds: Sequence[float | None] | None,
    throttle_pct: Sequence[float | None] | None,
) -> list[tuple[float, float, float]]:
    n = min(len(times), len(rpms))
    active_tps = (
        throttle_pct
        if (
            throttle_pct is not None
            and prof.min_throttle_pct > 0.0
            and _count_valid_finite(throttle_pct, n) >= 5
        )
        else None
    )
    raw_samples: list[tuple[float, float, float]] = []
    for i in range(n):
        t_val = times[i]
        r_val = rpms[i]
        if t_val is None or r_val is None:
            continue
        tf = float(t_val)
        rf = float(r_val)
        if not (math.isfinite(tf) and math.isfinite(rf)) or rf <= 0.0:
            continue
        if not _sample_passes_throttle(active_tps, i, prof.min_throttle_pct):
            continue
        v_mps = _sample_speed_mps(active_speeds, i, rf, prof)
        if v_mps is not None and v_mps > 0.5:
            raw_samples.append((tf, rf, v_mps))
    return raw_samples


def _compute_raw_power_points(
    seg: Sequence[tuple[float, float, float]],
    prof: VehicleDynoProfile,
    cf: float,
) -> list[tuple[float, float, float, float, float, float]]:
    seg_t = [s[0] for s in seg]
    seg_rpm_raw = [s[1] for s in seg]
    seg_v_raw = [s[2] for s in seg]

    seg_rpm, _ = _local_linear_smooth_and_slope(seg_t, seg_rpm_raw, prof.smoothing_window)
    seg_v, seg_a_raw = _local_linear_smooth_and_slope(seg_t, seg_v_raw, prof.smoothing_window)
    seg_a = _weighted_smooth(seg_a_raw, prof.smoothing_window)

    rho = prof.air_density_kg_m3()
    drivetrain_mult = 1.0 / (1.0 - prof.drivetrain_loss_pct / 100.0)
    f_roll = prof.crr * prof.mass_kg * GRAVITY_MPS2
    aero_k = 0.5 * rho * prof.cd * prof.frontal_area_m2

    computed: list[tuple[float, float, float, float, float, float]] = []
    for rpm, v, a in zip(seg_rpm, seg_v, seg_a, strict=True):
        if rpm <= 100.0 or v <= 0.5:
            continue
        f_total = (prof.mass_kg * a) + (aero_k * v * v) + f_roll
        power_w = f_total * v * cf * drivetrain_mult
        if not math.isfinite(power_w) or power_w <= 0.0:
            continue
        kw = power_w / 1000.0
        hp = power_w / WATTS_PER_HP
        omega = (2.0 * math.pi * rpm) / 60.0
        tq_nm = power_w / omega
        computed.append((rpm, hp, kw, tq_nm, v * 3.6, a))
    return computed


def _resample_dyno_grid(
    computed: list[tuple[float, float, float, float, float, float]],
    rpm_step: float,
) -> list[DynoPoint]:
    computed.sort(key=lambda item: item[0])
    dedup: list[tuple[float, float, float, float, float, float]] = []
    for pt in computed:
        if dedup and abs(pt[0] - dedup[-1][0]) < 1.0:
            prev = dedup[-1]
            dedup[-1] = (
                (prev[0] + pt[0]) * 0.5,
                (prev[1] + pt[1]) * 0.5,
                (prev[2] + pt[2]) * 0.5,
                (prev[3] + pt[3]) * 0.5,
                (prev[4] + pt[4]) * 0.5,
                (prev[5] + pt[5]) * 0.5,
            )
        else:
            dedup.append(pt)
    if len(dedup) < 2:
        return []

    r_min = math.ceil(dedup[0][0] / rpm_step) * rpm_step
    r_max = math.floor(dedup[-1][0] / rpm_step) * rpm_step
    grid_rpms: list[float] = []
    if r_max >= r_min + rpm_step:
        r_cur = r_min
        while r_cur <= r_max + 1e-6:
            grid_rpms.append(r_cur)
            r_cur += rpm_step
    else:
        grid_rpms = [pt[0] for pt in dedup]

    points: list[DynoPoint] = []
    j = 0
    for r_target in grid_rpms:
        while j + 1 < len(dedup) - 1 and dedup[j + 1][0] < r_target:
            j += 1
        p0 = dedup[j]
        p1 = dedup[min(j + 1, len(dedup) - 1)]
        span = p1[0] - p0[0]
        frac = 0.0 if span <= 1e-9 else max(0.0, min(1.0, (r_target - p0[0]) / span))
        kw = p0[2] + frac * (p1[2] - p0[2])
        power_w = kw * 1000.0
        hp = power_w / WATTS_PER_HP
        omega = (2.0 * math.pi * r_target) / 60.0
        tq_nm = (power_w / omega) if omega > 1e-6 else 0.0
        spd = p0[4] + frac * (p1[4] - p0[4])
        acc = p0[5] + frac * (p1[5] - p0[5])
        points.append(
            DynoPoint(
                rpm=round(r_target, 1),
                hp=hp,
                kw=kw,
                torque_nm=tq_nm,
                torque_lbft=tq_nm * NM_TO_LBFT,
                speed_kmh=spd,
                accel_mps2=acc,
            )
        )
    return points


def compute_road_dyno_pull(  # noqa: PLR0913
    times: Sequence[float | None],
    rpms: Sequence[float | None],
    *,
    speeds_kmh: Sequence[float | None] | None = None,
    throttle_pct: Sequence[float | None] | None = None,
    profile: VehicleDynoProfile | None = None,
    prefer_rpm_speed: bool = False,
) -> DynoPullResult | None:
    """Compute a smoothed HP & Torque vs RPM pull curve from time-series arrays.

    When ``speeds_kmh`` is omitted, has fewer than 4 finite positive samples, or
    ``prefer_rpm_speed=True``, vehicle speed is derived from ``rpm`` and the
    profile's ``gear_ratio`` / ``final_drive`` / ``tire_diameter_mm`` (matching
    RomRaider Road Dyno's gear-ratio mode).
    """
    prof = (profile or VehicleDynoProfile()).validated()
    n = min(len(times), len(rpms))
    if n < 5:
        return None

    use_vss = (
        speeds_kmh is not None
        and not prefer_rpm_speed
        and _count_valid_positive(speeds_kmh, n, 2.0) >= 5
    )
    raw_samples = _collect_dyno_samples(
        times,
        rpms,
        prof,
        active_speeds=speeds_kmh if use_vss else None,
        throttle_pct=throttle_pct,
    )
    if len(raw_samples) < 5:
        return None

    seg = _extract_best_pull_segment(
        raw_samples,
        min_rpm=prof.min_rpm,
        max_rpm=prof.max_rpm,
    )
    if len(seg) < 5 or (seg[-1][1] - seg[0][1]) < max(300.0, prof.rpm_step * 2.0):
        return None

    cf = prof.atmospheric_correction_factor()
    computed = _compute_raw_power_points(seg, prof, cf)
    if len(computed) < 3:
        return None

    points = _resample_dyno_grid(computed, prof.rpm_step)
    if not points:
        return None

    peak_hp_pt = max(points, key=lambda p: p.hp)
    peak_tq_pt = max(points, key=lambda p: p.torque_nm)
    return DynoPullResult(
        profile_name=prof.name,
        points=tuple(points),
        peak_hp=peak_hp_pt.hp,
        peak_hp_rpm=peak_hp_pt.rpm,
        peak_kw=peak_hp_pt.kw,
        peak_torque_nm=peak_tq_pt.torque_nm,
        peak_torque_lbft=peak_tq_pt.torque_lbft,
        peak_torque_rpm=peak_tq_pt.rpm,
        correction_factor=cf,
        t_start=seg[0][0],
        t_end=seg[-1][0],
        speed_source="vss" if use_vss else "rpm_gear",
        sample_count=len(seg),
    )
