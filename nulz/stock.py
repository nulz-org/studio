"""Stock-bus recording fields from the CAN specification, shift audit, and chassis bus.

See defs/analysis/can/JK08A.can.md and tools/logs/tcm_shift_audit.py. These host-only
fields harvest free powertrain and chassis signals already present on primary CAN
without consuming ECU telemetry mailboxes or bus bandwidth.
"""

from dataclasses import dataclass


@dataclass(frozen=True)
class StockField:
    key: str
    label: str
    unit: str
    digits: int = 0
    category: str = "Vehicle bus"


FIELDS = (
    # Powertrain & ECU stock CAN (free replacements for retired telemetry fields)
    StockField("app_180_pct", "Accelerator pedal 0x180", "%", 1, "Throttle"),
    StockField("throttle_monitor_182", "Throttle monitor 0x182", "cnt", 0, "Throttle"),
    StockField("coolant_551_c", "Coolant temperature", "degC", 0, "Temperatures"),
    StockField("mil_on_551", "MIL active", "", 0, "Diagnostics"),
    # TCM & torque arbitration
    StockField("tcm_target_gear", "TCM target gear", "gear"),
    StockField("tcm_output_speed", "TCM output speed", "cnt"),
    StockField("tcm_turbine_speed", "TCM turbine speed", "cnt"),
    StockField("tcm_speed_ratio", "TCM output / turbine ratio", "ratio", 4),
    StockField("vehicle_speed_284_kmh", "Vehicle speed 0x284", "km/h", 2),
    StockField("tcm_word_a", "TCM word A", "cnt"),
    StockField("tcm_word_b", "TCM word B", "cnt"),
    StockField("tcm_status", "TCM status", "code"),
    StockField("tcm_gear_phase", "TCM gear phase", "index"),
    StockField("tcm_reduction", "TCM reduction byte", "cnt"),
    StockField("tcm_shift_code", "TCM shift code", "index"),
    StockField("can_actual_torque", "CAN actual torque word", "cnt"),
    StockField("can_request", "CAN pre-limiter request word", "cnt"),
    StockField("can_limited_request", "CAN limited request word", "cnt"),
    StockField("can_parallel_torque", "CAN parallel torque word", "cnt"),
    # Chassis & vehicle dynamics (VDC / steering / wheel speeds / G-sensor)
    StockField("wheel_speed_fl_kmh", "Wheel speed FL", "km/h*", 2, "Vehicle dynamics"),
    StockField("wheel_speed_fr_kmh", "Wheel speed FR", "km/h*", 2, "Vehicle dynamics"),
    StockField("wheel_speed_rl_kmh", "Wheel speed RL", "km/h*", 2, "Vehicle dynamics"),
    StockField("wheel_speed_rr_kmh", "Wheel speed RR", "km/h*", 2, "Vehicle dynamics"),
    StockField("steering_angle_deg", "Steering angle", "deg", 1, "Vehicle dynamics"),
    StockField("steering_rate_raw", "Steering rate", "raw", 0, "Vehicle dynamics"),
    StockField("lateral_g", "Lateral G", "g*", 3, "Vehicle dynamics"),
    StockField("yaw_rate_deg_s", "Yaw rate", "deg/s*", 2, "Vehicle dynamics"),
    StockField("brake_pressure_raw", "Brake pressure", "raw", 0, "Vehicle dynamics"),
    StockField("brake_switch", "Brake switch", "", 0, "Vehicle dynamics"),
    StockField("vdc_status_raw", "VDC status", "raw", 0, "Vehicle dynamics"),
)
IDS = (0x002, 0x160, 0x176, 0x177, 0x182, 0x284, 0x285, 0x2A0, 0x2B4, 0x354)


def _word_pair(data):
    return data[0] << 4 | data[1] >> 4, (data[1] & 15) << 8 | data[2]


def _wheel_speed(raw):
    return None if raw == 0xFFFF else raw / 200.0


def decode(can_id, data):
    if can_id == 0x002 and len(data) >= 3:
        angle = int.from_bytes(data[0:2], "little", signed=True) * 0.1
        return dict(steering_angle_deg=angle, steering_rate_raw=data[2])
    if can_id == 0x174 and len(data) >= 4:
        a, b = _word_pair(data)
        target = data[3] >> 4
        return dict(
            tcm_target_gear=target if 1 <= target <= 7 else None,
            tcm_word_a=a,
            tcm_word_b=b,
            tcm_status=data[4] >> 5 if len(data) >= 5 else None,
        )
    if can_id == 0x176 and len(data) >= 4:
        output = int.from_bytes(data[:2], "big")
        turbine = int.from_bytes(data[2:4], "big")
        return dict(
            tcm_output_speed=output,
            tcm_turbine_speed=turbine,
            tcm_speed_ratio=output / turbine if turbine else None,
        )
    if can_id == 0x177 and len(data) >= 6:
        return dict(
            tcm_gear_phase=data[2] & 7,
            tcm_reduction=data[4],
            tcm_shift_code=15 if data[5] & 128 else (data[5] >> 3) & 15,
        )
    if can_id == 0x180 and len(data) >= 7:
        a, b = _word_pair(data[2:5])
        app_raw = (data[5] << 2) | (data[6] >> 6)
        return dict(
            can_actual_torque=None if a == 4095 else a,
            can_request=None if b == 4095 else b,
            app_180_pct=app_raw / 8.0,
        )
    if can_id == 0x180 and len(data) >= 5:
        a, b = _word_pair(data[2:5])
        return dict(
            can_actual_torque=None if a == 4095 else a,
            can_request=None if b == 4095 else b,
        )
    if can_id == 0x182 and len(data) >= 5:
        return dict(throttle_monitor_182=data[4])
    if can_id == 0x160 and len(data) >= 3:
        a, b = _word_pair(data[:3])
        return dict(
            can_limited_request=None if a == 4095 else a,
            can_parallel_torque=None if b == 4095 else b,
        )
    if can_id == 0x284 and len(data) >= 6:
        fl = int.from_bytes(data[0:2], "big")
        fr = int.from_bytes(data[2:4], "big")
        vss = int.from_bytes(data[4:6], "big")
        return dict(
            wheel_speed_fl_kmh=_wheel_speed(fl),
            wheel_speed_fr_kmh=_wheel_speed(fr),
            vehicle_speed_284_kmh=None if vss == 0xFFFF else vss / 100.0,
        )
    if can_id == 0x285 and len(data) >= 4:
        rl = int.from_bytes(data[0:2], "big")
        rr = int.from_bytes(data[2:4], "big")
        return dict(
            wheel_speed_rl_kmh=_wheel_speed(rl),
            wheel_speed_rr_kmh=_wheel_speed(rr),
        )
    if can_id == 0x2A0 and len(data) >= 5:
        lat_raw = int.from_bytes(data[1:3], "big")
        yaw_raw = int.from_bytes(data[3:5], "big")
        return dict(
            lateral_g=-(lat_raw - 0x8000) * 0.005,
            yaw_rate_deg_s=-(yaw_raw - 0x8000) * 0.20,
        )
    if can_id == 0x2B4 and len(data) >= 2:
        return dict(brake_pressure_raw=int.from_bytes(data[0:2], "big"))
    if can_id == 0x354 and len(data) >= 7:
        return dict(
            vdc_status_raw=data[5],
            brake_switch=(data[6] >> 4) & 1,
        )
    if can_id == 0x551 and len(data) >= 4:
        return dict(
            coolant_551_c=float(data[0] - 40),
            mil_on_551=(data[3] >> 5) & 1,
        )
    return {}
