"""What each code metric of the dashboard means, shown on hover over its name.

The code metrics are the quantities of the stock frames, the drive runs, and
the GPS source. A description states the quantity the ECU or the bus carries
and the direction of its scale where that matters. A telemetry field carries
its description in its presentation in the schema.
"""

from __future__ import annotations


DESCRIPTIONS = {
    "rpm": (
        "Engine speed that the ECU measures from crank events, from the "
        "stock frame 0x180 at 3.125 RPM per count."
    ),
    "vehicle_speed_kmh": (
        "Vehicle speed from the ABS frame 0x280 at 0.01 km/h per count. "
        "It reads 0 below about 1.5 km/h."
    ),
    "injection_average_ms": (
        "Mean of the six calculated injection pulses in ms: compensated "
        "software commands, not measured injector-open times."
    ),
    "gear": (
        "Selector lever position from frame 0x421: P, R, N, D, DS, or the "
        "manual gears M1..M5. TRANSITION while the lever moves between "
        "positions."
    ),
    "tcm_gear": (
        "Current gear that the transmission control module reports in the "
        "low nibble of frame 0x174 byte 3, in D and DS as well as in manual "
        "mode. The high nibble holds the target gear of a shift. P, R, and N "
        "carry no forward gear and read --."
    ),
    "selected_map": (
        "Map selected through the ASCD switch. The telemetry stream carries "
        "the zero-based index of the map-switching runtime, shown as index + "
        "1; the runtime reads an index outside Maps 1..5 as Map 1. Until a "
        "verified stream publishes the index, the map follows the stock "
        "bus: every controller start selects Map 1, and a SET + CANCEL "
        "gesture that the CRUISE and SET lamps answer with N pulses selects "
        "Map N."
    ),
    "zero_to_100_s": (
        "Last 0-100 km/h time from the ABS speed. A run arms at standstill "
        "and starts at the first speed above zero. The 0-100 button shows "
        "the timer bar with the best times."
    ),
    "hundred_to_200_s": (
        "Last 100-200 km/h time from the ABS speed, timed between the "
        "crossings of 100 and 200 km/h. The 0-100 button shows the timer bar "
        "with the best times."
    ),
    "stock_rpm": (
        "Engine speed in the stock frame 0x180 at 3.125 RPM per count, taken "
        "when the frame is serialized. Engine speed shows the same frame, so "
        "the row is not an independent sensor."
    ),
    "ascd_button": (
        "Cruise control (ASCD) switch input from frame 0x239: RELEASE, SET, "
        "RES, or CANCEL. The map selection gesture uses this input."
    ),
    "dashboard_state": (
        "ASCD lamp state that the ECU sends to the combination meter in "
        "frame 0x551 byte 5. The runtime pulses state 4 to confirm a map "
        "selection and holds it while Launch Control is active."
    ),
    "gps_lat": (
        "No latitude signal is decoded on the primary CAN network, so the "
        "row reads --."
    ),
    "gps_lon": (
        "No longitude signal is decoded on the primary CAN network, so the "
        "row reads --."
    ),
    "gps_status": "Source of the coordinates, when one is decoded.",
    "coolant": "Engine coolant temperature from stock CAN frame 0x551 byte 0 (raw - 40 degC, 9.77 Hz).",
    "coolant_551_c": "Engine coolant temperature from stock CAN frame 0x551 byte 0 (raw - 40 degC, 9.77 Hz).",
    "app_180_pct": "Accelerator pedal position from stock CAN frame 0x180 (10-bit / 8 %, 100 Hz).",
    "throttle_monitor_182": "Throttle monitor byte from stock CAN frame 0x182 byte 4 (100 Hz).",
    "mil_on_551": "Malfunction indicator lamp state from stock CAN frame 0x551 byte 3 bit 5.",
    "target_afr": "Commanded target AFR derived from af_state_factor (14.7 / af_state_factor).",
    "lambda_error_b1_pct": "Bank 1 closed-loop AFR error relative to target_afr (%).",
    "lambda_error_b2_pct": "Bank 2 closed-loop AFR error relative to target_afr (%).",
    "total_fuel_trim_b1_pct": "Bank 1 combined short-term and long-term fuel trim offset from 100% (%).",
    "total_fuel_trim_b2_pct": "Bank 2 combined short-term and long-term fuel trim offset from 100% (%).",
    "idc_b1_pct": "Bank 1 estimated injector duty cycle from injection_0 and RPM (%).",
    "idc_b2_pct": "Bank 2 estimated injector duty cycle from injection_1 and RPM (%).",
    "wheel_speed_fl_kmh": "Front-left wheel speed from VDC frame 0x284 bytes 0..1 (u16 / 200 km/h*).",
    "wheel_speed_fr_kmh": "Front-right wheel speed from VDC frame 0x284 bytes 2..3 (u16 / 200 km/h*).",
    "wheel_speed_rl_kmh": "Rear-left wheel speed from VDC frame 0x285 bytes 0..1 (u16 / 200 km/h*).",
    "wheel_speed_rr_kmh": "Rear-right wheel speed from VDC frame 0x285 bytes 2..3 (u16 / 200 km/h*).",
    "rear_wheel_slip_pct": "Rear-to-front average wheel speed slip ratio (%).",
    "steering_angle_deg": "Steering wheel angle from frame 0x002 bytes 0..1 (s16le * 0.1 deg, 100 Hz).",
    "steering_rate_raw": "Steering angular rate byte from frame 0x002 byte 2.",
    "lateral_g": "Lateral acceleration from VDC G-sensor frame 0x2A0 bytes 1..2 (g*).",
    "longitudinal_g": "Smoothed longitudinal acceleration derived from vehicle speed rate of change (g).",
    "yaw_rate_deg_s": "Yaw rate from VDC gyro frame 0x2A0 bytes 3..4 (deg/s*).",
    "brake_pressure_raw": "Master cylinder brake pressure count from VDC frame 0x2B4 bytes 0..1.",
    "brake_switch": "Brake pedal switch bit from VDC frame 0x354 byte 6 bit 4.",
    "vdc_status_raw": "VDC status byte from frame 0x354 byte 5.",
    "watch_status": "Active Dynamic Watch generation and group count echoed on 0x6F8.",
    "watch_echo": "Whether the ECU watch_state echo matches the requested Dynamic Watch generation.",
    "watch_slots": "Number of active Dynamic Watch RAM slots streaming on 0x6F9.",
    "watch_rate": "Effective Dynamic Watch tick divider (1/2/4/8).",
    "watch_unknown": "Count of 0x6F9 frames whose generation did not match the host Watch session.",
}


def describe(key):
    """Return the description of a code metric key, or an empty string."""
    return DESCRIPTIONS.get(key, "")
