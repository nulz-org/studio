"""Human-readable descriptions for universal and built-in demo telemetry channels."""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Mapping

DESCRIPTIONS: dict[str, str] = {
    "engine_rpm": "Engine rotational speed in revolutions per minute (RPM).",
    "vehicle_speed_kmh": "Vehicle ground speed in kilometers per hour (km/h).",
    "throttle_pct": "Throttle body opening angle in percent (0-100%).",
    "throttle_target_pct": "Commanded target throttle body opening in percent (0-100%).",
    "accel_pedal_pct": "Driver accelerator pedal position in percent (0-100%).",
    "engine_load_pct": "Calculated engine load in percent (0-100%).",
    "ignition_timing_deg": (
        "Commanded ignition spark advance in degrees before top dead center (deg BTDC)."
    ),
    "knock_retard_deg": (
        "Active ignition timing retard applied for knock control in degrees (negative when active)."
    ),
    "knock_count": "Cumulative count of detected knock events.",
    "knock_cyl1_deg": "Cylinder 1 knock-induced ignition timing retard in degrees.",
    "knock_cyl2_deg": "Cylinder 2 knock-induced ignition timing retard in degrees.",
    "knock_cyl3_deg": "Cylinder 3 knock-induced ignition timing retard in degrees.",
    "knock_cyl4_deg": "Cylinder 4 knock-induced ignition timing retard in degrees.",
    "afr": "Measured air-fuel ratio (stoichiometric gasoline ~= 14.7).",
    "target_afr": "Commanded target air-fuel ratio.",
    "stft_pct": "Short-term closed-loop fuel trim correction in percent.",
    "ltft_pct": "Long-term learned fuel trim correction in percent.",
    "maf_gps": "Intake mass air flow rate in grams per second (g/s).",
    "manifold_kpa": "Intake manifold absolute pressure (MAP) in kilopascals.",
    "baro_kpa": "Ambient barometric pressure in kilopascals.",
    "injector_duty_pct": "Fuel injector duty cycle in percent (0-100%).",
    "gear": "Selected or calculated transmission gear (0 = neutral).",
    "target_boost_kpa": "Commanded target boost gauge pressure in kilopascals.",
    "wgdc_pct": "Wastegate boost control solenoid duty cycle in percent (0-100%).",
    "vvt_intake_target_deg": "Commanded intake camshaft variable valve timing advance in degrees.",
    "vvt_intake_actual_deg": "Measured intake camshaft variable valve timing advance in degrees.",
    "vvt_exhaust_target_deg": "Commanded exhaust camshaft variable valve timing phase in degrees.",
    "vvt_exhaust_actual_deg": "Measured exhaust camshaft variable valve timing phase in degrees.",
    "coolant_temp_c": "Engine coolant temperature in degrees Celsius.",
    "intake_air_temp_c": "Intake air temperature (IAT) in degrees Celsius.",
    "oil_temp_c": "Engine oil temperature in degrees Celsius.",
    "oil_pressure_kpa": "Engine oil gallery pressure in kilopascals.",
    "fuel_pressure_kpa": "Fuel rail pressure in kilopascals.",
    "egt_cyl1_c": "Cylinder 1 exhaust gas temperature (EGT) in degrees Celsius.",
    "egt_cyl2_c": "Cylinder 2 exhaust gas temperature (EGT) in degrees Celsius.",
    "egt_cyl3_c": "Cylinder 3 exhaust gas temperature (EGT) in degrees Celsius.",
    "egt_cyl4_c": "Cylinder 4 exhaust gas temperature (EGT) in degrees Celsius.",
    "battery_v": "ECU supply and charging system battery voltage in volts.",
    "lateral_g": "Vehicle lateral acceleration in units of standard gravity (G).",
    "longitudinal_g": "Vehicle longitudinal acceleration in units of standard gravity (G).",
    "yaw_rate_deg_s": "Vehicle yaw angular velocity in degrees per second (deg/s).",
    "steering_angle_deg": "Steering wheel angle in degrees.",
    "brake_switch": "Brake pedal switch state (0 = released, 1 = applied).",
    "wheel_speed_fl_kmh": "Front-left wheel speed in kilometers per hour (km/h).",
    "wheel_speed_fr_kmh": "Front-right wheel speed in kilometers per hour (km/h).",
    "wheel_speed_rl_kmh": "Rear-left wheel speed in kilometers per hour (km/h).",
    "wheel_speed_rr_kmh": "Rear-right wheel speed in kilometers per hour (km/h).",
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
