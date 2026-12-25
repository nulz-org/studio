"""Toolkit-free Road Dyno vehicle profile models and atmospheric helpers."""

from __future__ import annotations

import math
from collections.abc import Mapping
from dataclasses import dataclass, replace
from typing import Any, Literal

GRAVITY_MPS2 = 9.80665
DRY_AIR_R = 287.058  # J / (kg * K)
WATTS_PER_HP = 745.699872
NM_TO_LBFT = 0.737562149

CorrectionStandard = Literal["none", "sae_j1349", "din_70020"]


def _parse_float(raw: Mapping[str, Any], key: str, default: float) -> float:
    val = raw.get(key)
    if val is None or isinstance(val, bool):
        return default
    try:
        num = float(val)
    except (TypeError, ValueError):
        return default
    else:
        return num if math.isfinite(num) else default


def _parse_int(raw: Mapping[str, Any], key: str, default: int) -> int:
    val = raw.get(key)
    if val is None or isinstance(val, bool):
        return default
    try:
        num = float(val)
    except (TypeError, ValueError):
        return default
    if not math.isfinite(num):
        return default
    try:
        return round(num)
    except OverflowError:
        return default


def _normalize_correction_std(value: object) -> CorrectionStandard:
    std = str(value or "sae_j1349").strip().lower()
    if std == "none":
        return "none"
    if std == "din_70020":
        return "din_70020"
    return "sae_j1349"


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
        std = _normalize_correction_std(self.correction_std)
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
            correction_std=std,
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
        p_sat_kpa = 0.61078 * math.exp(
            (17.27 * self.ambient_temp_c) / (self.ambient_temp_c + 237.3)
        )
        pv_kpa = (self.humidity_pct / 100.0) * p_sat_kpa
        pd_pa = max(1000.0, (self.baro_kpa - pv_kpa) * 1000.0)
        pv_pa = max(0.0, pv_kpa * 1000.0)
        return (pd_pa / (DRY_AIR_R * temp_k)) + (pv_pa / (461.495 * temp_k))

    def atmospheric_correction_factor(self) -> float:
        """Compute SAE J1349 or DIN 70020 atmospheric power correction factor."""
        if self.correction_std == "none":
            return 1.0
        temp_k = self.ambient_temp_c + 273.15
        p_sat_kpa = 0.61078 * math.exp(
            (17.27 * self.ambient_temp_c) / (self.ambient_temp_c + 237.3)
        )
        pv_kpa = (self.humidity_pct / 100.0) * p_sat_kpa
        pd_kpa = max(50.0, self.baro_kpa - pv_kpa)
        if self.correction_std == "din_70020":
            cf = (101.325 / max(50.0, self.baro_kpa)) * math.sqrt(temp_k / 293.15)
        else:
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
        base = extra_presets.get(preset_key) if extra_presets is not None else None
        if base is None:
            base = VEHICLE_DYNO_PRESETS.get(preset_key, cls())

        return replace(
            base,
            name=str(raw.get("name", base.name) or base.name),
            mass_kg=_parse_float(raw, "mass_kg", base.mass_kg),
            cd=_parse_float(raw, "cd", base.cd),
            frontal_area_m2=_parse_float(raw, "frontal_area_m2", base.frontal_area_m2),
            crr=_parse_float(raw, "crr", base.crr),
            gear_ratio=_parse_float(raw, "gear_ratio", base.gear_ratio),
            final_drive=_parse_float(raw, "final_drive", base.final_drive),
            tire_diameter_mm=_parse_float(raw, "tire_diameter_mm", base.tire_diameter_mm),
            drivetrain_loss_pct=_parse_float(raw, "drivetrain_loss_pct", base.drivetrain_loss_pct),
            ambient_temp_c=_parse_float(raw, "ambient_temp_c", base.ambient_temp_c),
            baro_kpa=_parse_float(raw, "baro_kpa", base.baro_kpa),
            humidity_pct=_parse_float(raw, "humidity_pct", base.humidity_pct),
            correction_std=_normalize_correction_std(
                raw.get("correction_std", base.correction_std)
            ),
            smoothing_window=_parse_int(raw, "smoothing_window", base.smoothing_window),
            min_rpm=_parse_float(raw, "min_rpm", base.min_rpm),
            max_rpm=_parse_float(raw, "max_rpm", base.max_rpm),
            rpm_step=_parse_float(raw, "rpm_step", base.rpm_step),
            min_throttle_pct=_parse_float(raw, "min_throttle_pct", base.min_throttle_pct),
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

__all__ = [
    "DRY_AIR_R",
    "GRAVITY_MPS2",
    "NM_TO_LBFT",
    "VEHICLE_DYNO_PRESETS",
    "WATTS_PER_HP",
    "CorrectionStandard",
    "VehicleDynoProfile",
    "tire_diameter_mm_from_size",
]
