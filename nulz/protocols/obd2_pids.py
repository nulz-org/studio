"""SAE J1979 OBD-II Mode 01 PID specifications and pure payload parsers."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

from nulz.protocols.base import (
    DtcEntry,
    ProtocolError,
    ProtocolParameter,
    decode_j2012_dtc,
)

if TYPE_CHECKING:
    from collections.abc import Callable

OBD2_FUNCTIONAL_TX_ID = 0x7DF
OBD2_PHYSICAL_TX_ID = 0x7E0
OBD2_PHYSICAL_RX_ID = 0x7E8
OBD2_MAX_PIDS_PER_REQUEST = 6


@dataclass(frozen=True)
class Obd2PidSpec:
    """SAE J1979 Mode 01 PID definition."""

    pid: int
    key: str
    label: str
    group: str
    unit: str
    length: int
    decoder: Callable[[bytes], float]
    digits: int = 2
    logparam: str | None = None
    description: str = ""

    def to_parameter(self) -> ProtocolParameter:
        return ProtocolParameter(
            key=f"obd:{self.key}",
            param_id=f"01_{self.pid:02X}",
            label=self.label,
            group=f"OBD-II / {self.group}",
            unit=self.unit,
            digits=self.digits,
            numeric=True,
            description=self.description or f"SAE J1979 Mode 01 PID 0x{self.pid:02X}",
            logparam=self.logparam,
            address=self.pid,
            length=self.length,
        )


def _u8(b: bytes) -> float:
    return float(b[0])


def _u16(b: bytes) -> float:
    return float((b[0] << 8) | b[1])


def _s8_offset40(b: bytes) -> float:
    return float(b[0]) - 40.0


def _pct_255(b: bytes) -> float:
    return float(b[0]) * (100.0 / 255.0)


def _trim_pct(b: bytes) -> float:
    return (float(b[0]) - 128.0) * (100.0 / 128.0)


def _wideband_lambda_v(b: bytes) -> float:
    return ((b[0] << 8) | b[1]) * (2.0 / 65536.0)


def _cat_temp(b: bytes) -> float:
    return (((b[0] << 8) | b[1]) / 10.0) - 40.0


def _fuel_pressure(b: bytes) -> float:
    return float(b[0]) * 3.0


def _rpm(b: bytes) -> float:
    return _u16(b) / 4.0


def _timing(b: bytes) -> float:
    return float(b[0]) / 2.0 - 64.0


def _maf(b: bytes) -> float:
    return _u16(b) / 100.0


def _o2_voltage(b: bytes) -> float:
    return float(b[0]) * 0.005


def _frp_rel(b: bytes) -> float:
    return _u16(b) * 0.079


def _frp_gauge(b: bytes) -> float:
    return _u16(b) * 10.0


def _vbat(b: bytes) -> float:
    return _u16(b) / 1000.0


def _abs_load(b: bytes) -> float:
    return _u16(b) * (100.0 / 255.0)


def _cmd_lambda(b: bytes) -> float:
    return _u16(b) * (2.0 / 65536.0)


def _fuel_rate(b: bytes) -> float:
    return _u16(b) / 20.0


def _torque_pct(b: bytes) -> float:
    return float(b[0]) - 125.0


# Canonical SAE J1979 Mode 01 PID table (Metric base units).
OBD2_MODE01_PIDS: dict[int, Obd2PidSpec] = {
    spec.pid: spec
    for spec in (
        Obd2PidSpec(
            0x04, "calc_load", "Calculated Engine Load", "Engine", "%", 1, _pct_255, 1, "P1"
        ),
        Obd2PidSpec(
            0x05, "ect", "Coolant Temperature", "Temperatures", "degC", 1, _s8_offset40, 1, "P2"
        ),
        Obd2PidSpec(0x06, "stft_b1", "Short Term Fuel Trim B1", "Fuel", "%", 1, _trim_pct, 2, "P3"),
        Obd2PidSpec(0x07, "ltft_b1", "Long Term Fuel Trim B1", "Fuel", "%", 1, _trim_pct, 2, "P4"),
        Obd2PidSpec(0x08, "stft_b2", "Short Term Fuel Trim B2", "Fuel", "%", 1, _trim_pct, 2, "P5"),
        Obd2PidSpec(0x09, "ltft_b2", "Long Term Fuel Trim B2", "Fuel", "%", 1, _trim_pct, 2, "P6"),
        Obd2PidSpec(0x0A, "fuel_pressure", "Fuel Pressure", "Fuel", "kPa(g)", 1, _fuel_pressure, 1),
        Obd2PidSpec(0x0B, "map", "Intake Manifold Pressure", "Airflow", "kPa", 1, _u8, 1, "P7"),
        Obd2PidSpec(0x0C, "rpm", "Engine Speed", "Engine", "RPM", 2, _rpm, 0, "P8"),
        Obd2PidSpec(0x0D, "vss", "Vehicle Speed", "Vehicle", "km/h", 1, _u8, 1, "P9"),
        Obd2PidSpec(
            0x0E, "timing", "Ignition Timing Advance", "Ignition", "degBTDC", 1, _timing, 1, "P10"
        ),
        Obd2PidSpec(
            0x0F, "iat", "Intake Air Temperature", "Temperatures", "degC", 1, _s8_offset40, 1, "P11"
        ),
        Obd2PidSpec(0x10, "maf", "Mass Air Flow", "Airflow", "g/s", 2, _maf, 2, "P12"),
        Obd2PidSpec(0x11, "tps", "Throttle Position", "Throttle", "%", 1, _pct_255, 1, "P13"),
        Obd2PidSpec(0x14, "o2_b1s1_v", "O2 Bank 1 Sensor 1 Voltage", "O2", "V", 2, _o2_voltage, 3),
        Obd2PidSpec(0x15, "o2_b1s2_v", "O2 Bank 1 Sensor 2 Voltage", "O2", "V", 2, _o2_voltage, 3),
        Obd2PidSpec(0x18, "o2_b2s1_v", "O2 Bank 2 Sensor 1 Voltage", "O2", "V", 2, _o2_voltage, 3),
        Obd2PidSpec(0x19, "o2_b2s2_v", "O2 Bank 2 Sensor 2 Voltage", "O2", "V", 2, _o2_voltage, 3),
        Obd2PidSpec(0x1F, "run_time", "Engine Run Time", "Engine", "s", 2, _u16, 0),
        Obd2PidSpec(0x21, "mil_distance", "Distance With MIL On", "Diagnostics", "km", 2, _u16, 0),
        Obd2PidSpec(0x22, "frp_rel", "Fuel Rail Pressure (Rel)", "Fuel", "kPa", 2, _frp_rel, 1),
        Obd2PidSpec(
            0x23, "frp_gauge", "Fuel Rail Gauge Pressure", "Fuel", "kPa(g)", 2, _frp_gauge, 0
        ),
        Obd2PidSpec(
            0x24, "wb_lambda_1", "Wideband O2 Lambda 1", "O2", "lambda", 4, _wideband_lambda_v, 3
        ),
        Obd2PidSpec(
            0x25, "wb_lambda_2", "Wideband O2 Lambda 2", "O2", "lambda", 4, _wideband_lambda_v, 3
        ),
        Obd2PidSpec(0x2C, "cmd_egr", "Commanded EGR", "Emissions", "%", 1, _pct_255, 1),
        Obd2PidSpec(
            0x2E, "cmd_evap", "Commanded Evaporative Purge", "Emissions", "%", 1, _pct_255, 1
        ),
        Obd2PidSpec(0x2F, "fuel_level", "Fuel Tank Level", "Fuel", "%", 1, _pct_255, 1),
        Obd2PidSpec(
            0x31,
            "dist_since_clear",
            "Distance Since Codes Cleared",
            "Diagnostics",
            "km",
            2,
            _u16,
            0,
        ),
        Obd2PidSpec(0x33, "baro", "Barometric Pressure", "Airflow", "kPa", 1, _u8, 1),
        Obd2PidSpec(
            0x34,
            "wb_lambda_curr_1",
            "Wideband O2 Lambda 1 (mA)",
            "O2",
            "lambda",
            4,
            _wideband_lambda_v,
            3,
        ),
        Obd2PidSpec(
            0x35,
            "wb_lambda_curr_2",
            "Wideband O2 Lambda 2 (mA)",
            "O2",
            "lambda",
            4,
            _wideband_lambda_v,
            3,
        ),
        Obd2PidSpec(
            0x3C, "cat_temp_b1s1", "Catalyst Temp B1S1", "Temperatures", "degC", 2, _cat_temp, 1
        ),
        Obd2PidSpec(
            0x3D, "cat_temp_b2s1", "Catalyst Temp B2S1", "Temperatures", "degC", 2, _cat_temp, 1
        ),
        Obd2PidSpec(
            0x3E, "cat_temp_b1s2", "Catalyst Temp B1S2", "Temperatures", "degC", 2, _cat_temp, 1
        ),
        Obd2PidSpec(
            0x3F, "cat_temp_b2s2", "Catalyst Temp B2S2", "Temperatures", "degC", 2, _cat_temp, 1
        ),
        Obd2PidSpec(0x42, "vbat", "Control Module Voltage", "Electrical", "V", 2, _vbat, 2, "P17"),
        Obd2PidSpec(0x43, "abs_load", "Absolute Load Value", "Engine", "%", 2, _abs_load, 1),
        Obd2PidSpec(
            0x44, "cmd_lambda", "Commanded Equivalence Ratio", "Fuel", "lambda", 2, _cmd_lambda, 3
        ),
        Obd2PidSpec(0x45, "rel_tps", "Relative Throttle Position", "Throttle", "%", 1, _pct_255, 1),
        Obd2PidSpec(
            0x46,
            "ambient_temp",
            "Ambient Air Temperature",
            "Temperatures",
            "degC",
            1,
            _s8_offset40,
            1,
        ),
        Obd2PidSpec(
            0x47, "abs_tps_b", "Absolute Throttle Position B", "Throttle", "%", 1, _pct_255, 1
        ),
        Obd2PidSpec(0x49, "app_d", "Accelerator Pedal Position D", "Throttle", "%", 1, _pct_255, 1),
        Obd2PidSpec(0x4A, "app_e", "Accelerator Pedal Position E", "Throttle", "%", 1, _pct_255, 1),
        Obd2PidSpec(
            0x4C, "cmd_throttle", "Commanded Throttle Actuator", "Throttle", "%", 1, _pct_255, 1
        ),
        Obd2PidSpec(0x52, "ethanol_pct", "Ethanol Fuel Percentage", "Fuel", "%", 1, _pct_255, 1),
        Obd2PidSpec(0x5A, "rel_app", "Relative Accelerator Pedal", "Throttle", "%", 1, _pct_255, 1),
        Obd2PidSpec(
            0x5C, "oil_temp", "Engine Oil Temperature", "Temperatures", "degC", 1, _s8_offset40, 1
        ),
        Obd2PidSpec(0x5E, "fuel_rate", "Engine Fuel Rate", "Fuel", "L/h", 2, _fuel_rate, 2),
        Obd2PidSpec(
            0x61, "driver_torque", "Driver Demand Torque", "Engine", "%", 1, _torque_pct, 1
        ),
        Obd2PidSpec(
            0x62, "actual_torque", "Actual Engine Torque", "Engine", "%", 1, _torque_pct, 1
        ),
        Obd2PidSpec(0x63, "ref_torque", "Engine Reference Torque", "Engine", "Nm", 2, _u16, 0),
    )
}

_SUPPORT_BITMAP_PIDS: tuple[int, ...] = (0x00, 0x20, 0x40, 0x60, 0x80, 0xA0, 0xC0)


def parse_supported_pid_bitmap(base_pid: int, data: bytes) -> set[int]:
    """Decode a 4-byte SAE J1979 supported-PID bitmask rooted at ``base_pid``."""
    if len(data) < 4:
        return set()
    word = int.from_bytes(data[:4], "big")
    supported: set[int] = set()
    for bit_idx in range(32):
        if word & (1 << (31 - bit_idx)):
            supported.add(base_pid + bit_idx + 1)
    return supported


def parse_mode01_response(payload: bytes) -> dict[int, bytes]:
    """Parse a Mode 01 positive response (``0x41 [PID DATA]+``) into raw per-PID bytes."""
    if len(payload) < 2 or payload[0] != 0x41:
        raise ProtocolError(f"unexpected OBD-II Mode 01 response: {payload.hex(' ')}")
    out: dict[int, bytes] = {}
    pos = 1
    while pos < len(payload):
        pid = payload[pos]
        pos += 1
        if pid in _SUPPORT_BITMAP_PIDS:
            width = 4
        else:
            spec = OBD2_MODE01_PIDS.get(pid)
            if spec is None:
                break
            width = spec.length
        if pos + width > len(payload):
            break
        out[pid] = bytes(payload[pos : pos + width])
        pos += width
    return out


def parse_obd2_dtc_response(
    payload: bytes,
    expected_sid: int,
    status: str,
    *,
    has_count_byte: bool | None = None,
) -> list[DtcEntry]:
    """Decode Mode 03 (0x43), Mode 07 (0x47), or Mode 0A (0x4A) DTC payloads."""
    if not payload or payload[0] != expected_sid:
        raise ProtocolError(
            f"unexpected OBD-II DTC response (expected 0x{expected_sid:02X}): {payload.hex(' ')}"
        )
    # ISO 15765-4 CAN format: [resp_sid, dtc_count, hi, lo, ...] (odd body length).
    # Legacy ISO 9141 / KWP2000 format: [resp_sid, hi, lo, ...] (even body length, no count byte).
    body = payload[1:]
    if not body:
        return []
    use_count = (len(body) % 2 == 1) if has_count_byte is None else bool(has_count_byte)
    if use_count:
        count = body[0]
        avail_bytes = ((len(body) - 1) // 2) * 2
        raw_pairs = body[1 : 1 + min(count * 2, avail_bytes)]
    else:
        raw_pairs = body[: (len(body) // 2) * 2]
    entries: list[DtcEntry] = []
    for idx in range(0, len(raw_pairs), 2):
        word = (raw_pairs[idx] << 8) | raw_pairs[idx + 1]
        code = decode_j2012_dtc(word)
        if code is not None:
            entries.append(DtcEntry(code=code, raw_code=word, status=status))
    return entries


def _clean_ascii_strings(raw: bytes) -> str:
    cleaned = bytes(b for b in raw if 0x20 <= b <= 0x7E)
    return cleaned.decode("ascii", errors="ignore").strip()


__all__ = [
    "OBD2_FUNCTIONAL_TX_ID",
    "OBD2_MAX_PIDS_PER_REQUEST",
    "OBD2_MODE01_PIDS",
    "OBD2_PHYSICAL_RX_ID",
    "OBD2_PHYSICAL_TX_ID",
    "Obd2PidSpec",
    "parse_mode01_response",
    "parse_obd2_dtc_response",
    "parse_supported_pid_bitmap",
]
