"""Toolkit-free Road Dyno physics calculator for live and replayed WOT pulls.

Computes smoothed wheel (or flywheel-estimated) horsepower and torque curves
versus RPM from time-stamped RPM + vehicle speed (or RPM + gear/final-drive/tire
geometry), vehicle mass, aerodynamic drag (Cd * A), rolling resistance (Crr),
and atmospheric SAE J1349 / DIN 70020 correction factors.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
import math
from typing import Any, Literal, Mapping, Sequence


GRAVITY_MPS2 = 9.80665
DRY_AIR_R = 287.058  # J / (kg * K)
WATTS_PER_HP = 745.699872
NM_TO_LBFT = 0.737562149

CorrectionStandard = Literal["none", "sae_j1349", "din_70020"]


def tire_diameter_mm_from_size(width_mm: float, aspect_pct: float, rim_inches: float) -> float:
    """Compute nominal outer tire diameter in mm from e.g. ``(225, 55, 17)``."""
    w = max(100.0, float(width_mm))
    ar = max(20.0, float(aspect_pct))
    rim = max(10.0, float(rim_inches))
    return rim * 25.4 + 2.0 * (w * ar / 100.0)


@dataclass(frozen=True)
class VehicleDynoProfile:
    """Vehicle mass, gearing, aero, tire, and atmospheric settings for Road Dyno."""

    name: str = "Generic Sedan (3rd gear)"
    mass_kg: float = 1620.0
    cd: float = 0.29
    frontal_area_m2: float = 2.22
    crr: float = 0.013
    gear_ratio: float = 1.531
    final_drive: float = 3.692
    tire_diameter_mm: float = 679.3  # 225/55R17
    drivetrain_loss_pct: float = 0.0  # 0.0 = WHP; >0 estimates crank HP
    ambient_temp_c: float = 20.0
    baro_kpa: float = 101.325
    humidity_pct: float = 0.0
    correction_std: CorrectionStandard = "sae_j1349"
    smoothing_window: int = 5
    min_rpm: float = 2000.0
    max_rpm: float = 7500.0
    rpm_step: float = 100.0
    min_throttle_pct: float = 70.0

    def validated(self) -> VehicleDynoProfile:
        std = str(self.correction_std or "sae_j1349").strip().lower()
        if std not in ("none", "sae_j1349", "din_70020"):
            std = "sae_j1349"
        win = int(self.smoothing_window)
        if win < 1:
            win = 1
        elif win > 31:
            win = 31
        if win % 2 == 0:
            win += 1
        min_r = max(500.0, min(15000.0, float(self.min_rpm)))
        max_r = max(min_r + 500.0, min(20000.0, float(self.max_rpm)))
        return VehicleDynoProfile(
            name=str(self.name or "Custom").strip() or "Custom",
            mass_kg=max(300.0, min(10000.0, float(self.mass_kg))),
            cd=max(0.10, min(1.50, float(self.cd))),
            frontal_area_m2=max(0.5, min(10.0, float(self.frontal_area_m2))),
            crr=max(0.001, min(0.10, float(self.crr))),
            gear_ratio=max(0.3, min(10.0, float(self.gear_ratio))),
            final_drive=max(1.0, min(10.0, float(self.final_drive))),
            tire_diameter_mm=max(300.0, min(1200.0, float(self.tire_diameter_mm))),
            drivetrain_loss_pct=max(0.0, min(40.0, float(self.drivetrain_loss_pct))),
            ambient_temp_c=max(-40.0, min(70.0, float(self.ambient_temp_c))),
            baro_kpa=max(60.0, min(115.0, float(self.baro_kpa))),
            humidity_pct=max(0.0, min(100.0, float(self.humidity_pct))),
            correction_std=std,  # type: ignore[arg-type]
            smoothing_window=win,
            min_rpm=min_r,
            max_rpm=max_r,
            rpm_step=max(25.0, min(500.0, float(self.rpm_step))),
            min_throttle_pct=max(0.0, min(100.0, float(self.min_throttle_pct))),
        )

    def speed_mps_for_rpm(self, rpm: float) -> float:
        """Theoretical vehicle speed (m/s) at ``rpm`` in the configured gear."""
        circumference_m = math.pi * (self.tire_diameter_mm / 1000.0)
        wheel_rps = float(rpm) / (60.0 * self.gear_ratio * self.final_drive)
        return wheel_rps * circumference_m

    def air_density_kg_m3(self) -> float:
        """Moist air density in kg/m^3 at ambient temperature, baro, and relative humidity."""
        temp_k = self.ambient_temp_c + 273.15
        # Buck/Tetens saturation vapor pressure (kPa)
        p_sat_kpa = 0.61078 * math.exp((17.27 * self.ambient_temp_c) / (self.ambient_temp_c + 237.3))
        pv_kpa = (self.humidity_pct / 100.0) * p_sat_kpa
        pd_pa = max(1000.0, (self.baro_kpa - pv_kpa) * 1000.0)
        pv_pa = max(0.0, pv_kpa * 1000.0)
        return (pd_pa / (DRY_AIR_R * temp_k)) + (pv_pa / (461.495 * temp_k))

    def atmospheric_correction_factor(self) -> float:
        """Compute SAE J1349 or DIN 70020 atmospheric power correction factor."""
        if self.correction_std == "none":
            return 1.0
        temp_k = self.ambient_temp_c + 273.15
        p_sat_kpa = 0.61078 * math.exp((17.27 * self.ambient_temp_c) / (self.ambient_temp_c + 237.3))
        pv_kpa = (self.humidity_pct / 100.0) * p_sat_kpa
        pd_kpa = max(50.0, self.baro_kpa - pv_kpa)
        if self.correction_std == "din_70020":
            # DIN 70020 uses total barometric pressure (101.325 kPa / 293.15 K reference).
            cf = (101.325 / max(50.0, self.baro_kpa)) * math.sqrt(temp_k / 293.15)
        else:
            # SAE J1349 (298 K, 99 kPa dry air reference)
            cf = 1.180 * (99.0 / pd_kpa) * math.sqrt(temp_k / 298.0) - 0.180
        return max(0.75, min(1.30, cf))

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "mass_kg": self.mass_kg,
            "cd": self.cd,
            "frontal_area_m2": self.frontal_area_m2,
            "crr": self.crr,
            "gear_ratio": self.gear_ratio,
            "final_drive": self.final_drive,
            "tire_diameter_mm": self.tire_diameter_mm,
            "drivetrain_loss_pct": self.drivetrain_loss_pct,
            "ambient_temp_c": self.ambient_temp_c,
            "baro_kpa": self.baro_kpa,
            "humidity_pct": self.humidity_pct,
            "correction_std": self.correction_std,
            "smoothing_window": self.smoothing_window,
            "min_rpm": self.min_rpm,
            "max_rpm": self.max_rpm,
            "rpm_step": self.rpm_step,
            "min_throttle_pct": self.min_throttle_pct,
        }

    @classmethod
    def from_dict(
        cls,
        raw: Mapping[str, Any] | None,
        *,
        extra_presets: Mapping[str, VehicleDynoProfile] | None = None,
    ) -> VehicleDynoProfile:
        if not isinstance(raw, Mapping):
            return cls().validated()
        preset_key = str(raw.get("preset", "") or "").strip().lower()
        base = None
        if extra_presets:
            base = extra_presets.get(preset_key)
        if base is None:
            base = VEHICLE_DYNO_PRESETS.get(preset_key, cls())

        def _f(key: str, default: float) -> float:
            val = raw.get(key)
            if val is None or isinstance(val, bool):
                return default
            try:
                num = float(val)
                return num if math.isfinite(num) else default
            except (TypeError, ValueError):
                return default

        def _i(key: str, default: int) -> int:
            val = raw.get(key)
            if val is None or isinstance(val, bool):
                return default
            try:
                num = float(val)
                if not math.isfinite(num):
                    return default
                return int(round(num))
            except (TypeError, ValueError, OverflowError):
                return default

        return replace(
            base,
            name=str(raw.get("name", base.name) or base.name),
            mass_kg=_f("mass_kg", base.mass_kg),
            cd=_f("cd", base.cd),
            frontal_area_m2=_f("frontal_area_m2", base.frontal_area_m2),
            crr=_f("crr", base.crr),
            gear_ratio=_f("gear_ratio", base.gear_ratio),
            final_drive=_f("final_drive", base.final_drive),
            tire_diameter_mm=_f("tire_diameter_mm", base.tire_diameter_mm),
            drivetrain_loss_pct=_f("drivetrain_loss_pct", base.drivetrain_loss_pct),
            ambient_temp_c=_f("ambient_temp_c", base.ambient_temp_c),
            baro_kpa=_f("baro_kpa", base.baro_kpa),
            humidity_pct=_f("humidity_pct", base.humidity_pct),
            correction_std=str(raw.get("correction_std", base.correction_std) or base.correction_std),  # type: ignore[arg-type]
            smoothing_window=_i("smoothing_window", base.smoothing_window),
            min_rpm=_f("min_rpm", base.min_rpm),
            max_rpm=_f("max_rpm", base.max_rpm),
            rpm_step=_f("rpm_step", base.rpm_step),
            min_throttle_pct=_f("min_throttle_pct", base.min_throttle_pct),
        ).validated()


VEHICLE_DYNO_PRESETS: dict[str, VehicleDynoProfile] = {
    "generic_sedan": VehicleDynoProfile(
        name="Generic Sedan (3rd gear)",
        mass_kg=1550.0,
        cd=0.29,
        frontal_area_m2=2.22,
        crr=0.013,
        gear_ratio=1.500,
        final_drive=3.700,
        tire_diameter_mm=tire_diameter_mm_from_size(225, 50, 17),
        max_rpm=7000.0,
    ),
    "generic_coupe": VehicleDynoProfile(
        name="Generic Sports Coupe (3rd gear)",
        mass_kg=1450.0,
        cd=0.30,
        frontal_area_m2=2.08,
        crr=0.013,
        gear_ratio=1.450,
        final_drive=3.730,
        tire_diameter_mm=tire_diameter_mm_from_size(245, 40, 18),
        max_rpm=7500.0,
    ),
    "generic_hatchback": VehicleDynoProfile(
        name="Generic Hatchback (3rd gear)",
        mass_kg=1380.0,
        cd=0.32,
        frontal_area_m2=2.16,
        crr=0.014,
        gear_ratio=1.380,
        final_drive=3.900,
        tire_diameter_mm=tire_diameter_mm_from_size(225, 45, 17),
        max_rpm=7000.0,
    ),
}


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

    def _score(seg: Sequence[tuple[float, float, float]]) -> float:
        if len(seg) < 5:
            return 0.0
        return max(0.0, seg[-1][1] - seg[0][1])

    for t, rpm, v_mps in samples:
        if rpm < min_rpm or rpm > max_rpm or v_mps <= 0.5:
            if _score(cur) > _score(best):
                best = cur
            cur = []
            peak_rpm = -math.inf
            continue
        if cur:
            dt = t - cur[-1][0]
            if abs(dt) <= 1e-6:
                prev_t, prev_rpm, prev_v = cur[-1]
                merged_rpm = 0.5 * (prev_rpm + rpm)
                merged_v = 0.5 * (prev_v + v_mps)
                cur[-1] = (prev_t, merged_rpm, merged_v)
                if merged_rpm > peak_rpm:
                    peak_rpm = merged_rpm
                continue
            if dt < -1e-6 or dt > max_gap_s or rpm < (peak_rpm - rpm_drop_tol):
                if _score(cur) > _score(best):
                    best = cur
                cur = [(t, rpm, v_mps)]
                peak_rpm = rpm
                continue
        cur.append((t, rpm, v_mps))
        if rpm > peak_rpm:
            peak_rpm = rpm

    if _score(cur) > _score(best):
        best = cur
    return best


def compute_road_dyno_pull(
    times: Sequence[float],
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

    # Decide whether to use measured VSS or RPM+gear speed.
    use_vss = False
    if speeds_kmh is not None and not prefer_rpm_speed:
        valid_vss = sum(
            1
            for i in range(min(n, len(speeds_kmh)))
            if speeds_kmh[i] is not None
            and math.isfinite(float(speeds_kmh[i]))
            and float(speeds_kmh[i]) > 2.0
        )
        use_vss = valid_vss >= 5

    use_tps = False
    if throttle_pct is not None and prof.min_throttle_pct > 0.0:
        valid_tps = sum(
            1
            for i in range(min(n, len(throttle_pct)))
            if throttle_pct[i] is not None and math.isfinite(float(throttle_pct[i]))
        )
        use_tps = valid_tps >= 5

    raw_samples: list[tuple[float, float, float]] = []
    for i in range(n):
        t = times[i]
        r = rpms[i]
        if t is None or r is None:
            continue
        tf = float(t)
        rf = float(r)
        if not (math.isfinite(tf) and math.isfinite(rf)) or rf <= 0.0:
            continue
        if use_tps:
            if throttle_pct is None or i >= len(throttle_pct):
                continue
            tv = throttle_pct[i]
            if tv is None or not math.isfinite(float(tv)) or float(tv) < prof.min_throttle_pct:
                continue
        if use_vss:
            if speeds_kmh is None or i >= len(speeds_kmh):
                continue
            sv = speeds_kmh[i]
            if sv is None or not math.isfinite(float(sv)):
                continue
            v_mps = float(sv) / 3.6
        else:
            v_mps = prof.speed_mps_for_rpm(rf)
        if v_mps <= 0.5:
            continue
        raw_samples.append((tf, rf, v_mps))

    if len(raw_samples) < 5:
        return None

    seg = _extract_best_pull_segment(
        raw_samples,
        min_rpm=prof.min_rpm,
        max_rpm=prof.max_rpm,
    )
    if len(seg) < 5 or (seg[-1][1] - seg[0][1]) < max(300.0, prof.rpm_step * 2.0):
        return None

    seg_t = [s[0] for s in seg]
    seg_rpm_raw = [s[1] for s in seg]
    seg_v_raw = [s[2] for s in seg]

    seg_rpm, _ = _local_linear_smooth_and_slope(seg_t, seg_rpm_raw, prof.smoothing_window)
    seg_v, seg_a_raw = _local_linear_smooth_and_slope(seg_t, seg_v_raw, prof.smoothing_window)
    seg_a = _weighted_smooth(seg_a_raw, prof.smoothing_window)

    rho = prof.air_density_kg_m3()
    cf = prof.atmospheric_correction_factor()
    drivetrain_mult = 1.0 / (1.0 - prof.drivetrain_loss_pct / 100.0)
    f_roll = prof.crr * prof.mass_kg * GRAVITY_MPS2
    aero_k = 0.5 * rho * prof.cd * prof.frontal_area_m2

    # Compute raw (rpm, hp, kw, torque_nm, speed_kmh, accel) per sample.
    computed: list[tuple[float, float, float, float, float, float]] = []
    for rpm, v, a in zip(seg_rpm, seg_v, seg_a):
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

    if len(computed) < 3:
        return None

    # Sort by RPM and resample onto uniform rpm_step grid via linear interpolation.
    computed.sort(key=lambda item: item[0])
    # Deduplicate near-identical RPMs by averaging.
    dedup: list[tuple[float, float, float, float, float, float]] = []
    for pt in computed:
        if dedup and abs(pt[0] - dedup[-1][0]) < 1.0:
            prev = dedup[-1]
            dedup[-1] = tuple((a + b) * 0.5 for a, b in zip(prev, pt))  # type: ignore[assignment]
        else:
            dedup.append(pt)
    if len(dedup) < 2:
        return None

    r_min = math.ceil(dedup[0][0] / prof.rpm_step) * prof.rpm_step
    r_max = math.floor(dedup[-1][0] / prof.rpm_step) * prof.rpm_step
    grid_rpms: list[float] = []
    if r_max >= r_min + prof.rpm_step:
        r_cur = r_min
        while r_cur <= r_max + 1e-6:
            grid_rpms.append(r_cur)
            r_cur += prof.rpm_step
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
        t_start=seg_t[0],
        t_end=seg_t[-1],
        speed_source="vss" if use_vss else "rpm_gear",
        sample_count=len(seg),
    )
