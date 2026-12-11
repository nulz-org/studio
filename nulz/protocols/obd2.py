"""SAE J1979 OBD-II diagnostic and live logging protocol over ISO-TP CAN.

Implements:
- Mode 01 live PID polling with support-bitmask discovery (0x00/0x20/0x40/0x60/0x80/0xA0/0xC0)
  and multi-PID batched requests (up to 6 PIDs per ISO-TP frame, with automatic single-PID fallback)
- Mode 03 (confirmed), Mode 07 (pending), and Mode 0A (permanent) DTC reads
- Mode 04 DTC / diagnostic clear
- Mode 09 vehicle identification: VIN (0x02), CALID (0x04), CVN (0x06)
"""

from __future__ import annotations

from dataclasses import dataclass
import time
from typing import Any, Callable, Sequence

from tools.can_dashboard.protocols.base import (
    DtcEntry,
    EcuInfo,
    IsoTpRequestClient,
    NegativeResponseError,
    ProtocolCapabilities,
    ProtocolError,
    ProtocolParameter,
    ProtocolProvider,
    ProtocolSample,
    ProtocolSession,
    decode_j2012_dtc,
)
from tools.can_dashboard.transport.base import TransportConnection
from tools.can_dashboard.transport.isotp import IsoTpTimeoutError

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


# Canonical SAE J1979 Mode 01 PID table (Metric base units).
OBD2_MODE01_PIDS: dict[int, Obd2PidSpec] = {
    spec.pid: spec
    for spec in (
        Obd2PidSpec(0x04, "calc_load", "Calculated Engine Load", "Engine", "%", 1, _pct_255, 1, "P1"),
        Obd2PidSpec(0x05, "ect", "Coolant Temperature", "Temperatures", "degC", 1, _s8_offset40, 1, "P2"),
        Obd2PidSpec(0x06, "stft_b1", "Short Term Fuel Trim B1", "Fuel", "%", 1, _trim_pct, 2, "P3"),
        Obd2PidSpec(0x07, "ltft_b1", "Long Term Fuel Trim B1", "Fuel", "%", 1, _trim_pct, 2, "P4"),
        Obd2PidSpec(0x08, "stft_b2", "Short Term Fuel Trim B2", "Fuel", "%", 1, _trim_pct, 2, "P5"),
        Obd2PidSpec(0x09, "ltft_b2", "Long Term Fuel Trim B2", "Fuel", "%", 1, _trim_pct, 2, "P6"),
        Obd2PidSpec(0x0A, "fuel_pressure", "Fuel Pressure", "Fuel", "kPa(g)", 1, lambda b: float(b[0]) * 3.0, 1),
        Obd2PidSpec(0x0B, "map", "Intake Manifold Pressure", "Airflow", "kPa", 1, _u8, 1, "P7"),
        Obd2PidSpec(0x0C, "rpm", "Engine Speed", "Engine", "RPM", 2, lambda b: _u16(b) / 4.0, 0, "P8"),
        Obd2PidSpec(0x0D, "vss", "Vehicle Speed", "Vehicle", "km/h", 1, _u8, 1, "P9"),
        Obd2PidSpec(0x0E, "timing", "Ignition Timing Advance", "Ignition", "degBTDC", 1, lambda b: float(b[0]) / 2.0 - 64.0, 1, "P10"),
        Obd2PidSpec(0x0F, "iat", "Intake Air Temperature", "Temperatures", "degC", 1, _s8_offset40, 1, "P11"),
        Obd2PidSpec(0x10, "maf", "Mass Air Flow", "Airflow", "g/s", 2, lambda b: _u16(b) / 100.0, 2, "P12"),
        Obd2PidSpec(0x11, "tps", "Throttle Position", "Throttle", "%", 1, _pct_255, 1, "P13"),
        Obd2PidSpec(0x14, "o2_b1s1_v", "O2 Bank 1 Sensor 1 Voltage", "O2", "V", 2, lambda b: float(b[0]) * 0.005, 3),
        Obd2PidSpec(0x15, "o2_b1s2_v", "O2 Bank 1 Sensor 2 Voltage", "O2", "V", 2, lambda b: float(b[0]) * 0.005, 3),
        Obd2PidSpec(0x18, "o2_b2s1_v", "O2 Bank 2 Sensor 1 Voltage", "O2", "V", 2, lambda b: float(b[0]) * 0.005, 3),
        Obd2PidSpec(0x19, "o2_b2s2_v", "O2 Bank 2 Sensor 2 Voltage", "O2", "V", 2, lambda b: float(b[0]) * 0.005, 3),
        Obd2PidSpec(0x1F, "run_time", "Engine Run Time", "Engine", "s", 2, _u16, 0),
        Obd2PidSpec(0x21, "mil_distance", "Distance With MIL On", "Diagnostics", "km", 2, _u16, 0),
        Obd2PidSpec(0x22, "frp_rel", "Fuel Rail Pressure (Rel)", "Fuel", "kPa", 2, lambda b: _u16(b) * 0.079, 1),
        Obd2PidSpec(0x23, "frp_gauge", "Fuel Rail Gauge Pressure", "Fuel", "kPa(g)", 2, lambda b: _u16(b) * 10.0, 0),
        Obd2PidSpec(0x24, "wb_lambda_1", "Wideband O2 Lambda 1", "O2", "lambda", 4, _wideband_lambda_v, 3),
        Obd2PidSpec(0x25, "wb_lambda_2", "Wideband O2 Lambda 2", "O2", "lambda", 4, _wideband_lambda_v, 3),
        Obd2PidSpec(0x2C, "cmd_egr", "Commanded EGR", "Emissions", "%", 1, _pct_255, 1),
        Obd2PidSpec(0x2E, "cmd_evap", "Commanded Evaporative Purge", "Emissions", "%", 1, _pct_255, 1),
        Obd2PidSpec(0x2F, "fuel_level", "Fuel Tank Level", "Fuel", "%", 1, _pct_255, 1),
        Obd2PidSpec(0x31, "dist_since_clear", "Distance Since Codes Cleared", "Diagnostics", "km", 2, _u16, 0),
        Obd2PidSpec(0x33, "baro", "Barometric Pressure", "Airflow", "kPa", 1, _u8, 1),
        Obd2PidSpec(0x34, "wb_lambda_curr_1", "Wideband O2 Lambda 1 (mA)", "O2", "lambda", 4, _wideband_lambda_v, 3),
        Obd2PidSpec(0x35, "wb_lambda_curr_2", "Wideband O2 Lambda 2 (mA)", "O2", "lambda", 4, _wideband_lambda_v, 3),
        Obd2PidSpec(0x3C, "cat_temp_b1s1", "Catalyst Temp B1S1", "Temperatures", "degC", 2, _cat_temp, 1),
        Obd2PidSpec(0x3D, "cat_temp_b2s1", "Catalyst Temp B2S1", "Temperatures", "degC", 2, _cat_temp, 1),
        Obd2PidSpec(0x3E, "cat_temp_b1s2", "Catalyst Temp B1S2", "Temperatures", "degC", 2, _cat_temp, 1),
        Obd2PidSpec(0x3F, "cat_temp_b2s2", "Catalyst Temp B2S2", "Temperatures", "degC", 2, _cat_temp, 1),
        Obd2PidSpec(0x42, "vbat", "Control Module Voltage", "Electrical", "V", 2, lambda b: _u16(b) / 1000.0, 2, "P17"),
        Obd2PidSpec(0x43, "abs_load", "Absolute Load Value", "Engine", "%", 2, lambda b: _u16(b) * (100.0 / 255.0), 1),
        Obd2PidSpec(0x44, "cmd_lambda", "Commanded Equivalence Ratio", "Fuel", "lambda", 2, lambda b: _u16(b) * (2.0 / 65536.0), 3),
        Obd2PidSpec(0x45, "rel_tps", "Relative Throttle Position", "Throttle", "%", 1, _pct_255, 1),
        Obd2PidSpec(0x46, "ambient_temp", "Ambient Air Temperature", "Temperatures", "degC", 1, _s8_offset40, 1),
        Obd2PidSpec(0x47, "abs_tps_b", "Absolute Throttle Position B", "Throttle", "%", 1, _pct_255, 1),
        Obd2PidSpec(0x49, "app_d", "Accelerator Pedal Position D", "Throttle", "%", 1, _pct_255, 1),
        Obd2PidSpec(0x4A, "app_e", "Accelerator Pedal Position E", "Throttle", "%", 1, _pct_255, 1),
        Obd2PidSpec(0x4C, "cmd_throttle", "Commanded Throttle Actuator", "Throttle", "%", 1, _pct_255, 1),
        Obd2PidSpec(0x52, "ethanol_pct", "Ethanol Fuel Percentage", "Fuel", "%", 1, _pct_255, 1),
        Obd2PidSpec(0x5A, "rel_app", "Relative Accelerator Pedal", "Throttle", "%", 1, _pct_255, 1),
        Obd2PidSpec(0x5C, "oil_temp", "Engine Oil Temperature", "Temperatures", "degC", 1, _s8_offset40, 1),
        Obd2PidSpec(0x5E, "fuel_rate", "Engine Fuel Rate", "Fuel", "L/h", 2, lambda b: _u16(b) / 20.0, 2),
        Obd2PidSpec(0x61, "driver_torque", "Driver Demand Torque", "Engine", "%", 1, lambda b: float(b[0]) - 125.0, 1),
        Obd2PidSpec(0x62, "actual_torque", "Actual Engine Torque", "Engine", "%", 1, lambda b: float(b[0]) - 125.0, 1),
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


class Obd2Session(ProtocolSession):
    """Active SAE J1979 OBD-II session over ISO-TP CAN."""

    protocol_id = "obd2"

    def __init__(
        self,
        connection: TransportConnection,
        *,
        tx_id: int = OBD2_PHYSICAL_TX_ID,
        rx_id: int = OBD2_PHYSICAL_RX_ID,
        functional_tx_id: int | None = None,
        is_extended_id: bool = False,
        use_hardware_isotp: bool | None = None,
        multi_pid: bool = True,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        super().__init__(connection)
        self.tx_id = int(tx_id)
        self.rx_id = int(rx_id)
        self.functional_tx_id = (
            int(functional_tx_id) if functional_tx_id is not None else None
        )
        self.multi_pid = bool(multi_pid)
        self._clock = clock
        self._client = IsoTpRequestClient(
            connection,
            tx_id=self.tx_id,
            rx_id=self.rx_id,
            is_extended_id=is_extended_id,
            use_hardware_isotp=use_hardware_isotp,
            pad_byte=0x00,
            clock=clock,
            sleep=sleep,
        )
        self._supported_pids: set[int] | None = None
        self._params_by_key: dict[str, tuple[Obd2PidSpec, ProtocolParameter]] = {
            f"obd:{spec.key}": (spec, spec.to_parameter())
            for spec in OBD2_MODE01_PIDS.values()
        }

    def available_parameters(self) -> tuple[ProtocolParameter, ...]:
        if self._supported_pids is None:
            return tuple(pair[1] for pair in self._params_by_key.values())
        return tuple(
            pair[1]
            for pair in self._params_by_key.values()
            if pair[0].pid in self._supported_pids
        )

    def _obd_request(
        self,
        payload: bytes,
        *,
        timeout_s: float = 1.0,
        use_functional: bool = False,
    ) -> bytes:
        if not self.is_open:
            raise ProtocolError("OBD-II session is closed")
        if not getattr(self.connection, "is_open", True):
            raise ProtocolError("OBD-II transport connection is not open")
        tx = self.functional_tx_id if (use_functional and self.functional_tx_id is not None) else self.tx_id
        resp = self._client.request(payload, timeout_s=timeout_s, tx_id=tx)
        if len(resp) >= 3 and resp[0] == 0x7F:
            raise NegativeResponseError(resp[1], resp[2])
        return resp

    def discover_supported_pids(self, *, timeout_s: float = 1.0) -> set[int]:
        """Walk Mode 01 support bitmasks (0x00, 0x20, 0x40, ...) to discover ECU PIDs."""
        with self._lock:
            supported: set[int] = set()
            for base_pid in _SUPPORT_BITMAP_PIDS:
                try:
                    resp = self._obd_request(bytes([0x01, base_pid]), timeout_s=timeout_s)
                except ProtocolError:
                    if base_pid == 0x00:
                        raise
                    break
                parsed = parse_mode01_response(resp)
                raw_mask = parsed.get(base_pid)
                if not raw_mask or len(raw_mask) < 4:
                    break
                page_pids = parse_supported_pid_bitmap(base_pid, raw_mask)
                supported.update(page_pids)
                next_base = base_pid + 0x20
                if next_base not in page_pids:
                    break
            self._supported_pids = supported
            return set(supported)

    def discover_parameters(self) -> tuple[ProtocolParameter, ...]:
        self.discover_supported_pids()
        return self.available_parameters()

    def read_pid(self, pid: int, *, timeout_s: float = 1.0) -> float:
        """Query a single Mode 01 PID and return its decoded engineering value."""
        with self._lock:
            spec = OBD2_MODE01_PIDS.get(int(pid))
            if spec is None:
                raise ProtocolError(f"unsupported OBD-II Mode 01 PID 0x{int(pid):02X}")
            resp = self._obd_request(bytes([0x01, spec.pid]), timeout_s=timeout_s)
            parsed = parse_mode01_response(resp)
            raw = parsed.get(spec.pid)
            if raw is None or len(raw) < spec.length:
                raise ProtocolError(f"OBD-II response missing PID 0x{spec.pid:02X}")
            return float(spec.decoder(raw))

    def poll_once(self, *, timeout_s: float = 1.0) -> ProtocolSample:
        """Poll all selected Mode 01 PIDs (batched up to 6 PIDs/request with fallback)."""
        with self._lock:
            if not self._selected_keys:
                default_keys = [
                    p.key for p in self.available_parameters()[:OBD2_MAX_PIDS_PER_REQUEST]
                ]
                selected = default_keys
            else:
                selected = list(self._selected_keys)

            specs: list[tuple[str, Obd2PidSpec]] = []
            for key in selected:
                pair = self._params_by_key.get(key)
                if pair is not None:
                    specs.append((key, pair[0]))

            values: dict[str, float] = {}
            logparam_values: dict[str, float] = {}
            last_nrc_error: NegativeResponseError | None = None

            idx = 0
            while idx < len(specs):
                batch_size = OBD2_MAX_PIDS_PER_REQUEST if self.multi_pid else 1
                chunk = specs[idx : idx + batch_size]
                idx += len(chunk)
                req = bytes([0x01, *(sp.pid for _k, sp in chunk)])
                parsed: dict[int, bytes] = {}
                fallback_specs: list[Obd2PidSpec] = []
                partial_batch = False
                batch_nrc: int | None = None
                try:
                    resp = self._obd_request(req, timeout_s=timeout_s)
                    parsed = parse_mode01_response(resp)
                    if len(chunk) > 1:
                        missing = [
                            sp
                            for _k, sp in chunk
                            if sp.pid not in parsed or len(parsed[sp.pid]) < sp.length
                        ]
                        if missing:
                            partial_batch = True
                            fallback_specs = missing
                except NegativeResponseError as exc:
                    if len(chunk) > 1:
                        batch_nrc = exc.nrc
                        fallback_specs = [sp for _k, sp in chunk]
                    elif len(specs) == 1:
                        raise
                    else:
                        last_nrc_error = exc
                if fallback_specs:
                    recovered_any = False
                    for sp in fallback_specs:
                        try:
                            single_resp = self._obd_request(
                                bytes([0x01, sp.pid]), timeout_s=timeout_s
                            )
                            single_parsed = parse_mode01_response(single_resp)
                            parsed.update(single_parsed)
                            raw_sp = single_parsed.get(sp.pid)
                            if raw_sp is not None and len(raw_sp) >= sp.length:
                                recovered_any = True
                        except NegativeResponseError as exc:
                            last_nrc_error = exc
                            continue
                        except ProtocolError as exc:
                            if partial_batch and isinstance(exc.__cause__, IsoTpTimeoutError):
                                continue
                            raise
                    if (partial_batch and recovered_any) or (
                        batch_nrc is not None and (batch_nrc == 0x13 or recovered_any)
                    ):
                        # ECU rejected multi-PID framing or answered omitted PIDs individually.
                        self.multi_pid = False
                for key, sp in chunk:
                    raw = parsed.get(sp.pid)
                    if raw is None or len(raw) < sp.length:
                        continue
                    val = float(sp.decoder(raw))
                    values[key] = val
                    if sp.logparam:
                        logparam_values[sp.logparam] = val

            if not values and last_nrc_error is not None:
                raise last_nrc_error

            return ProtocolSample(
                protocol_id=self.protocol_id,
                timestamp=self._clock(),
                values=values,
                logparam_values=logparam_values,
            )

    def read_dtcs(
        self,
        *,
        timeout_s: float = 1.0,
        include_pending: bool = True,
        include_permanent: bool = False,
    ) -> list[DtcEntry]:
        """Read Mode 03 (confirmed), optionally Mode 07 (pending) and Mode 0A (permanent) DTCs."""
        with self._lock:
            if not self.is_open:
                raise ProtocolError("OBD-II session is closed")
            if getattr(self.connection.config, "listen_only", False):
                raise ProtocolError("cannot read OBD-II DTCs in listen-only mode")
            if not getattr(self.connection, "is_open", True):
                raise ProtocolError("OBD-II transport connection is not open")
            entries: list[DtcEntry] = []
            modes: list[tuple[int, int, str]] = [(0x03, 0x43, "confirmed")]
            if include_pending:
                modes.append((0x07, 0x47, "pending"))
            if include_permanent:
                modes.append((0x0A, 0x4A, "permanent"))
            for req_mode, resp_sid, status in modes:
                try:
                    resp = self._obd_request(bytes([req_mode]), timeout_s=timeout_s)
                    entries.extend(parse_obd2_dtc_response(resp, resp_sid, status))
                except NegativeResponseError:
                    if req_mode == 0x03:
                        raise
                except ProtocolError as exc:
                    if (
                        req_mode == 0x03
                        or getattr(self.connection.config, "listen_only", False)
                        or not getattr(self.connection, "is_open", True)
                        or not isinstance(exc.__cause__, IsoTpTimeoutError)
                    ):
                        raise
            return entries

    def read_freeze_frame(
        self,
        *,
        frame_number: int = 0,
        pids: Sequence[int] | None = None,
        timeout_s: float = 1.0,
    ) -> tuple[str | None, dict[str, tuple[float, str]]]:
        """Query SAE J1979 Mode 02 freeze-frame DTC (PID 0x02) and snapshot PIDs."""
        with self._lock:
            if not self.is_open:
                raise ProtocolError("OBD-II session is closed")
            if getattr(self.connection.config, "listen_only", False):
                raise ProtocolError("cannot read OBD-II freeze frame in listen-only mode")
            if not getattr(self.connection, "is_open", True):
                raise ProtocolError("OBD-II transport connection is not open")
            frame_idx = int(frame_number)
            if frame_idx < 0 or frame_idx > 0xFF:
                raise ProtocolError(f"freeze frame number {frame_idx} out of 8-bit range")
            ff_dtc: str | None = None
            values: dict[str, tuple[float, str]] = {}
            saw_ecu_reply = False
            first_timeout: ProtocolError | None = None

            # Mode 02 PID 0x02: DTC that caused freeze frame storage.
            try:
                resp = self._obd_request(bytes([0x02, 0x02, frame_idx]), timeout_s=timeout_s)
                saw_ecu_reply = True
                if (
                    len(resp) >= 5
                    and resp[0] == 0x42
                    and resp[1] == 0x02
                    and resp[2] == frame_idx
                ):
                    raw16 = (resp[3] << 8) | resp[4]
                    if raw16 == 0x0000 and pids is None:
                        return None, {}
                    ff_dtc = decode_j2012_dtc(raw16)
            except NegativeResponseError:
                saw_ecu_reply = True
            except ProtocolError as exc:
                if (
                    getattr(self.connection.config, "listen_only", False)
                    or not getattr(self.connection, "is_open", True)
                    or not isinstance(exc.__cause__, IsoTpTimeoutError)
                ):
                    raise
                first_timeout = exc

            # Put universally supported PIDs before optional sensors (MAP 0x0B, Bank 2 0x08/0x09)
            # so single-bank MAF-only ECUs cannot hit consecutive silent timeouts mid-list.
            default_pids = (
                0x0C, 0x04, 0x05, 0x0D, 0x0E, 0x0F, 0x11, 0x06, 0x07, 0x10, 0x0B, 0x08, 0x09
            )
            query_pids = tuple(int(p) for p in pids) if pids is not None else default_pids
            consecutive_timeouts = 0

            # When querying default freeze-frame PIDs on a responsive ECU, probe Mode 02 PID 0x00
            # (supported PIDs 0x01..0x20 bitmask) to skip unsupported optional PIDs cleanly.
            if pids is None and saw_ecu_reply:
                try:
                    sup_resp = self._obd_request(
                        bytes([0x02, 0x00, frame_idx]), timeout_s=timeout_s
                    )
                    consecutive_timeouts = 0
                    if (
                        len(sup_resp) >= 7
                        and sup_resp[0] == 0x42
                        and sup_resp[1] == 0x00
                        and sup_resp[2] == frame_idx
                    ):
                        mask = int.from_bytes(sup_resp[3:7], "big")
                        supported_ff = {
                            p for p in range(1, 0x21) if mask & (1 << (32 - p))
                        }
                        if supported_ff:
                            query_pids = tuple(p for p in query_pids if p in supported_ff)
                except NegativeResponseError:
                    consecutive_timeouts = 0
                except ProtocolError as exc:
                    if (
                        getattr(self.connection.config, "listen_only", False)
                        or not getattr(self.connection, "is_open", True)
                        or not isinstance(exc.__cause__, IsoTpTimeoutError)
                    ):
                        raise
                    if first_timeout is None:
                        first_timeout = exc
                    consecutive_timeouts += 1
            for pid in query_pids:
                spec = OBD2_MODE01_PIDS.get(pid)
                if spec is None:
                    continue
                try:
                    resp = self._obd_request(
                        bytes([0x02, pid & 0xFF, frame_idx]), timeout_s=timeout_s
                    )
                    saw_ecu_reply = True
                    consecutive_timeouts = 0
                    if (
                        len(resp) >= 3 + spec.length
                        and resp[0] == 0x42
                        and resp[1] == pid
                        and resp[2] == frame_idx
                    ):
                        raw_bytes = resp[3 : 3 + spec.length]
                        values[spec.label] = (float(spec.decoder(raw_bytes)), spec.unit)
                except NegativeResponseError:
                    saw_ecu_reply = True
                    consecutive_timeouts = 0
                    continue
                except ProtocolError as exc:
                    if (
                        getattr(self.connection.config, "listen_only", False)
                        or not getattr(self.connection, "is_open", True)
                        or not isinstance(exc.__cause__, IsoTpTimeoutError)
                    ):
                        raise
                    if first_timeout is None:
                        first_timeout = exc
                    consecutive_timeouts += 1
                    # Avoid 14x sequential timeout stalls when ECU is offline, ignores Mode 02,
                    # or drops off the bus mid-readout.
                    if pids is None and (
                        (not saw_ecu_reply and consecutive_timeouts >= 1)
                        or (saw_ecu_reply and consecutive_timeouts >= 3)
                    ):
                        break
                    continue
            if not saw_ecu_reply and first_timeout is not None:
                raise first_timeout
            return ff_dtc, values

    def clear_dtcs(self, *, timeout_s: float = 1.0) -> bool:
        """Issue SAE J1979 Mode 04 clear diagnostic trouble codes and freeze frames."""
        with self._lock:
            if not self.is_open:
                raise ProtocolError("OBD-II session is closed")
            if getattr(self.connection.config, "listen_only", False):
                raise ProtocolError("cannot clear OBD-II DTCs in listen-only mode")
            if not getattr(self.connection, "is_open", True):
                raise ProtocolError("OBD-II transport connection is not open")
            resp = self._obd_request(b"\x04", timeout_s=timeout_s)
            if not resp or resp[0] != 0x44:
                raise ProtocolError(f"unexpected OBD-II Mode 04 response: {resp.hex(' ')}")
            return True

    def close(self) -> None:
        with self._lock:
            self._client.reset_hw_filters()
            super().close()

    def read_ecu_info(self, *, timeout_s: float = 1.0) -> EcuInfo:
        """Query Mode 09 VIN (0x02), CALID (0x04), and CVN (0x06)."""
        with self._lock:
            if not self.is_open:
                raise ProtocolError("OBD-II session is closed")
            if getattr(self.connection.config, "listen_only", False):
                raise ProtocolError("cannot read OBD-II ECU info in listen-only mode")
            if not getattr(self.connection, "is_open", True):
                raise ProtocolError("OBD-II transport connection is not open")
            vin = ""
            cal_id = ""
            cvn = ""
            extra: dict[str, str] = {}
            saw_ecu_reply = False
            first_timeout: ProtocolError | None = None

            # Mode 09 PID 0x02: VIN
            try:
                resp = self._obd_request(b"\x09\x02", timeout_s=timeout_s)
                saw_ecu_reply = True
                if len(resp) >= 3 and resp[0] == 0x49 and resp[1] == 0x02:
                    # Byte 2 is NODI (number of data items, typically 1), followed by 17 ASCII bytes.
                    raw_vin = resp[3:] if len(resp) >= 20 else resp[2:]
                    vin = _clean_ascii_strings(raw_vin)[:17]
            except NegativeResponseError:
                saw_ecu_reply = True
            except ProtocolError as exc:
                if (
                    getattr(self.connection.config, "listen_only", False)
                    or not getattr(self.connection, "is_open", True)
                    or not isinstance(exc.__cause__, IsoTpTimeoutError)
                ):
                    raise
                if first_timeout is None:
                    first_timeout = exc

            # Mode 09 PID 0x04: Calibration ID(s)
            try:
                resp = self._obd_request(b"\x09\x04", timeout_s=timeout_s)
                saw_ecu_reply = True
                if len(resp) >= 4 and resp[0] == 0x49 and resp[1] == 0x04:
                    nodi = resp[2]
                    body = resp[3:]
                    if nodi > 0 and len(body) >= nodi * 16:
                        cals = [
                            _clean_ascii_strings(body[i * 16 : (i + 1) * 16])
                            for i in range(nodi)
                        ]
                        cals = [c for c in cals if c]
                        cal_id = ", ".join(cals)
                    else:
                        cal_id = _clean_ascii_strings(body)
            except NegativeResponseError:
                saw_ecu_reply = True
            except ProtocolError as exc:
                if (
                    getattr(self.connection.config, "listen_only", False)
                    or not getattr(self.connection, "is_open", True)
                    or not isinstance(exc.__cause__, IsoTpTimeoutError)
                ):
                    raise
                if first_timeout is None:
                    first_timeout = exc

            # Mode 09 PID 0x06: Calibration Verification Number(s)
            try:
                resp = self._obd_request(b"\x09\x06", timeout_s=timeout_s)
                saw_ecu_reply = True
                if len(resp) >= 7 and resp[0] == 0x49 and resp[1] == 0x06:
                    nodi = resp[2]
                    body = resp[3:]
                    count = min(nodi, len(body) // 4) if nodi > 0 else (len(body) // 4)
                    cvns = [
                        body[i * 4 : (i + 1) * 4].hex().upper() for i in range(count)
                    ]
                    cvn = ", ".join(cvns)
            except NegativeResponseError:
                saw_ecu_reply = True
            except ProtocolError as exc:
                if (
                    getattr(self.connection.config, "listen_only", False)
                    or not getattr(self.connection, "is_open", True)
                    or not isinstance(exc.__cause__, IsoTpTimeoutError)
                ):
                    raise
                if first_timeout is None:
                    first_timeout = exc

            if not saw_ecu_reply and first_timeout is not None:
                raise first_timeout

            return EcuInfo(
                protocol_id=self.protocol_id,
                vin=vin,
                cal_id=cal_id,
                cvn=cvn,
                extra=extra,
            )


class Obd2Protocol(ProtocolProvider):
    """ProtocolProvider for SAE J1979 OBD-II over ISO-TP CAN."""

    protocol_id = "obd2"
    display_name = "OBD-II (SAE J1979 / ISO-TP CAN)"
    capabilities = ProtocolCapabilities(
        live_polling=True,
        fast_poll=True,
        read_dtc=True,
        clear_dtc=True,
        read_ecu_info=True,
        supported_transports=("can", "iso15765"),
    )

    def create_session(
        self,
        connection: TransportConnection,
        **options: Any,
    ) -> Obd2Session:
        return Obd2Session(
            connection,
            tx_id=int(options.get("tx_id", OBD2_PHYSICAL_TX_ID)),
            rx_id=int(options.get("rx_id", OBD2_PHYSICAL_RX_ID)),
            functional_tx_id=options.get("functional_tx_id"),
            is_extended_id=bool(options.get("is_extended_id", False)),
            use_hardware_isotp=options.get("use_hardware_isotp"),
            multi_pid=bool(options.get("multi_pid", True)),
        )
