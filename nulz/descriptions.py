"""Human-readable descriptions for universal telemetry channels."""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Mapping

DESCRIPTIONS: dict[str, str] = {
    "engine_rpm": "Engine rotational speed in revolutions per minute (RPM).",
    "rpm": "Engine rotational speed in revolutions per minute (RPM).",
    "vehicle_speed_kmh": "Vehicle ground speed in kilometers per hour (km/h).",
    "throttle_pct": "Throttle body opening angle in percent (0-100%).",
    "coolant_temp_c": "Engine coolant temperature in degrees Celsius.",
    "coolant": "Engine coolant temperature in degrees Celsius.",
    "intake_air_temp_c": "Intake air temperature (IAT) in degrees Celsius.",
    "engine_load_pct": "Calculated engine load in percent (0-100%).",
    "ignition_timing_deg": (
        "Commanded ignition spark advance in degrees before top dead center (deg BTDC)."
    ),
    "afr": "Measured or estimated air-fuel ratio (stoichiometric gasoline ~= 14.7).",
    "stft_pct": "Short-term closed-loop fuel trim correction in percent.",
    "ltft_pct": "Long-term learned fuel trim correction in percent.",
    "battery_v": "ECU supply / charging system battery voltage in volts.",
    "manifold_kpa": "Intake manifold absolute pressure (MAP) in kilopascals.",
    "oil_temp_c": "Engine oil temperature in degrees Celsius.",
    "gear": "Selected or calculated transmission gear.",
    "zero_to_100_s": (
        "Last 0-100 km/h acceleration run time derived from vehicle speed. "
        "Arms at standstill and starts at the first positive speed sample."
    ),
    "hundred_to_200_s": (
        "Last 100-200 km/h rolling acceleration run time interpolated between "
        "100 km/h and 200 km/h crossings."
    ),
    "gps_lat": "GNSS latitude coordinate in decimal degrees.",
    "gps_lon": "GNSS longitude coordinate in decimal degrees.",
    "gps_status": "GNSS receiver fix status or coordinate source.",
}


def describe(
    key: str,
    extra_descriptions: Mapping[str, str] | None = None,
) -> str:
    """Return the description of ``key``, checking optional plugin descriptions first."""
    if extra_descriptions is not None and key in extra_descriptions:
        text = str(extra_descriptions[key] or "").strip()
        if text:
            return text
    return DESCRIPTIONS.get(key, "")


__all__ = ["DESCRIPTIONS", "describe"]
