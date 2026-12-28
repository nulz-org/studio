"""SAE J1979 OBD-II diagnostic and live logging protocol over ISO-TP CAN.

Implements:
- Mode 01 live PID polling with support-bitmask discovery (0x00/0x20/0x40/0x60/0x80/0xA0/0xC0)
  and multi-PID batched requests (up to 6 PIDs per ISO-TP frame, with automatic single-PID fallback)
- Mode 03 (confirmed), Mode 07 (pending), and Mode 0A (permanent) DTC reads
- Mode 04 DTC / diagnostic clear
- Mode 09 vehicle identification: VIN (0x02), CALID (0x04), CVN (0x06)
"""

from __future__ import annotations

import time
from typing import TYPE_CHECKING, Any

from nulz.protocols.base import (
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
from nulz.protocols.obd2_pids import (
    _SUPPORT_BITMAP_PIDS,
    OBD2_FUNCTIONAL_TX_ID,
    OBD2_MAX_PIDS_PER_REQUEST,
    OBD2_MODE01_PIDS,
    OBD2_PHYSICAL_RX_ID,
    OBD2_PHYSICAL_TX_ID,
    Obd2PidSpec,
    _clean_ascii_strings,
    parse_mode01_response,
    parse_obd2_dtc_response,
    parse_supported_pid_bitmap,
)
from nulz.transport.isotp import IsoTpTimeoutError

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping, Sequence

    from nulz.transport.base import TransportConnection

_DEFAULT_POLL_KEYS: tuple[str, ...] = (
    "obd:rpm",
    "obd:ect",
    "obd:iat",
    "obd:calc_load",
    "obd:tps",
    "obd:timing",
    "obd:stft_b1",
    "obd:ltft_b1",
    "obd:stft_b2",
    "obd:ltft_b2",
    "obd:maf",
    "obd:map",
    "obd:vss",
    "obd:vbat",
)

_DEFAULT_FREEZE_FRAME_PIDS: tuple[int, ...] = (
    0x0C,
    0x04,
    0x05,
    0x0D,
    0x0E,
    0x0F,
    0x11,
    0x06,
    0x07,
    0x10,
    0x0B,
    0x08,
    0x09,
)


class Obd2Session(ProtocolSession):
    """Active SAE J1979 OBD-II session over ISO-TP CAN."""

    protocol_id = "obd2"

    def __init__(  # noqa: PLR0913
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
        self.functional_tx_id = int(functional_tx_id) if functional_tx_id is not None else None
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
        self._supported_pids: frozenset[int] | None = None
        self._params_by_key: dict[str, tuple[Obd2PidSpec, ProtocolParameter]] = {
            f"obd:{spec.key}": (spec, spec.to_parameter()) for spec in OBD2_MODE01_PIDS.values()
        }

    def available_parameters(self) -> tuple[ProtocolParameter, ...]:
        with self._state_lock:
            supported = self._supported_pids
        if supported is None:
            return tuple(pair[1] for pair in self._params_by_key.values())
        return tuple(pair[1] for pair in self._params_by_key.values() if pair[0].pid in supported)

    def _require_active_tx(self, action: str) -> None:
        if not self.is_open:
            raise ProtocolError("OBD-II session is closed")
        if getattr(self.connection.config, "listen_only", False):
            raise ProtocolError(f"cannot {action} in listen-only mode")
        if not getattr(self.connection, "is_open", True):
            raise ProtocolError("OBD-II transport connection is not open")

    def _is_recoverable_timeout(self, exc: ProtocolError) -> bool:
        return (
            not bool(getattr(self.connection.config, "listen_only", False))
            and bool(getattr(self.connection, "is_open", True))
            and isinstance(exc.__cause__, IsoTpTimeoutError)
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
        tx = (
            self.functional_tx_id
            if (use_functional and self.functional_tx_id is not None)
            else self.tx_id
        )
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
                if raw_mask is None or len(raw_mask) < 4:
                    break
                page_pids = parse_supported_pid_bitmap(base_pid, raw_mask)
                supported.update(page_pids)
                next_base = base_pid + 0x20
                if next_base not in page_pids:
                    break
            with self._state_lock:
                self._supported_pids = frozenset(supported)
            return set(supported)

    def discover_parameters(self) -> tuple[ProtocolParameter, ...]:
        self.discover_supported_pids()
        return self.available_parameters()

    def default_poll_keys(self) -> tuple[str, ...]:
        avail = self.available_parameters()
        avail_keys = {p.key for p in avail}
        preferred = tuple(k for k in _DEFAULT_POLL_KEYS if k in avail_keys)
        if preferred:
            return preferred
        return tuple(p.key for p in avail[:12])

    def probe_capabilities(self, *, timeout_s: float = 2.0) -> Mapping[str, str]:
        with self._lock:
            self._require_active_tx("probe OBD-II capabilities")
            supported = self.discover_supported_pids(timeout_s=timeout_s)
            known = sorted(p for p in supported if p in OBD2_MODE01_PIDS)
            out: dict[str, str] = {
                "Supported Mode 01 PIDs": f"{len(supported)} total ({len(known)} mapped)",
                "Multi-PID Batching": "enabled" if self.multi_pid else "single-PID fallback",
            }
            for base_pid in _SUPPORT_BITMAP_PIDS:
                page = sorted(
                    p for p in supported if base_pid < p <= base_pid + 0x20 and p != base_pid + 0x20
                )
                if page:
                    out[f"PID Page 0x{base_pid:02X}"] = ", ".join(f"0x{p:02X}" for p in page)
            return out

    def supported_reset_modes(self) -> tuple[tuple[str, str], ...]:
        return (("learned", "OBD-II Learned Fuel Trim & DTC Reset"),)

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

    def _poll_fallback_specs(
        self,
        fallback_specs: Sequence[Obd2PidSpec],
        parsed: dict[int, bytes],
        *,
        partial_batch: bool,
        timeout_s: float,
    ) -> tuple[bool, NegativeResponseError | None]:
        recovered_any = False
        last_nrc: NegativeResponseError | None = None
        for sp in fallback_specs:
            if self._stop_event.is_set():
                break
            try:
                single_resp = self._obd_request(bytes([0x01, sp.pid]), timeout_s=timeout_s)
                single_parsed = parse_mode01_response(single_resp)
                parsed.update(single_parsed)
                raw_sp = single_parsed.get(sp.pid)
                if raw_sp is not None and len(raw_sp) >= sp.length:
                    recovered_any = True
            except NegativeResponseError as exc:
                last_nrc = exc
                continue
            except ProtocolError as exc:
                if partial_batch and isinstance(exc.__cause__, IsoTpTimeoutError):
                    continue
                raise
        return recovered_any, last_nrc

    def _poll_chunk(
        self,
        chunk: Sequence[tuple[str, Obd2PidSpec]],
        *,
        total_specs: int,
        timeout_s: float,
    ) -> tuple[dict[int, bytes], NegativeResponseError | None]:
        req = bytes([0x01, *(sp.pid for _k, sp in chunk)])
        parsed: dict[int, bytes] = {}
        fallback_specs: list[Obd2PidSpec] = []
        partial_batch = False
        batch_nrc: int | None = None
        last_nrc: NegativeResponseError | None = None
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
            elif total_specs == 1 and not self._stop_event.is_set():
                raise
            else:
                last_nrc = exc

        if fallback_specs:
            recovered_any, fb_nrc = self._poll_fallback_specs(
                fallback_specs,
                parsed,
                partial_batch=partial_batch,
                timeout_s=timeout_s,
            )
            if fb_nrc is not None:
                last_nrc = fb_nrc
            if (partial_batch and recovered_any) or (
                batch_nrc is not None and (batch_nrc == 0x13 or recovered_any)
            ):
                # ECU rejected multi-PID framing or answered omitted PIDs individually.
                self.multi_pid = False
        return parsed, last_nrc

    def poll_once(self, *, timeout_s: float = 1.0) -> ProtocolSample:
        """Poll all selected Mode 01 PIDs (batched up to 6 PIDs/request with fallback)."""
        with self._lock:
            sel_keys = self.selected_parameters()
            selected = (
                list(sel_keys)
                if sel_keys
                else [p.key for p in self.available_parameters()[:OBD2_MAX_PIDS_PER_REQUEST]]
            )
            specs: list[tuple[str, Obd2PidSpec]] = [
                (key, pair[0])
                for key in selected
                if (pair := self._params_by_key.get(key)) is not None
            ]

            values: dict[str, float] = {}
            logparam_values: dict[str, float] = {}
            last_nrc_error: NegativeResponseError | None = None

            idx = 0
            while idx < len(specs):
                if self._stop_event.is_set():
                    break
                batch_size = OBD2_MAX_PIDS_PER_REQUEST if self.multi_pid else 1
                chunk = specs[idx : idx + batch_size]
                idx += len(chunk)
                parsed, chunk_nrc = self._poll_chunk(
                    chunk,
                    total_specs=len(specs),
                    timeout_s=timeout_s,
                )
                if chunk_nrc is not None:
                    last_nrc_error = chunk_nrc
                for key, sp in chunk:
                    raw = parsed.get(sp.pid)
                    if raw is None or len(raw) < sp.length:
                        continue
                    val = float(sp.decoder(raw))
                    values[key] = val
                    if sp.logparam is not None and sp.logparam:
                        logparam_values[sp.logparam] = val

            if not values and last_nrc_error is not None and not self._stop_event.is_set():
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
            self._require_active_tx("read OBD-II DTCs")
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
                    if req_mode == 0x03 or not self._is_recoverable_timeout(exc):
                        raise
            return entries

    def _query_freeze_frame_dtc(
        self,
        frame_idx: int,
        *,
        default_pids: bool,
        timeout_s: float,
    ) -> tuple[str | None, bool, bool, ProtocolError | None]:
        """Return ``(dtc_code, empty_frame, saw_reply, timeout_err)`` for Mode 02 PID 0x02."""
        try:
            resp = self._obd_request(bytes([0x02, 0x02, frame_idx]), timeout_s=timeout_s)
        except NegativeResponseError:
            return None, False, True, None
        except ProtocolError as exc:
            if not self._is_recoverable_timeout(exc):
                raise
            return None, False, False, exc
        if len(resp) >= 5 and resp[0] == 0x42 and resp[1] == 0x02 and resp[2] == frame_idx:
            raw16 = (resp[3] << 8) | resp[4]
            if raw16 == 0x0000 and default_pids:
                return None, True, True, None
            return decode_j2012_dtc(raw16), False, True, None
        return None, False, True, None

    def _filter_supported_ff_pids(
        self,
        query_pids: tuple[int, ...],
        frame_idx: int,
        *,
        timeout_s: float,
    ) -> tuple[tuple[int, ...], int, ProtocolError | None]:
        try:
            sup_resp = self._obd_request(bytes([0x02, 0x00, frame_idx]), timeout_s=timeout_s)
        except NegativeResponseError:
            return query_pids, 0, None
        except ProtocolError as exc:
            if not self._is_recoverable_timeout(exc):
                raise
            return query_pids, 1, exc
        if (
            len(sup_resp) >= 7
            and sup_resp[0] == 0x42
            and sup_resp[1] == 0x00
            and sup_resp[2] == frame_idx
        ):
            mask = int.from_bytes(sup_resp[3:7], "big")
            supported_ff = {p for p in range(1, 0x21) if mask & (1 << (32 - p))}
            if supported_ff:
                return tuple(p for p in query_pids if p in supported_ff), 0, None
        return query_pids, 0, None

    def _read_freeze_frame_pid(
        self,
        pid: int,
        spec: Obd2PidSpec,
        frame_idx: int,
        *,
        timeout_s: float,
    ) -> tuple[tuple[float, str] | None, bool, ProtocolError | None]:
        try:
            resp = self._obd_request(bytes([0x02, pid & 0xFF, frame_idx]), timeout_s=timeout_s)
        except NegativeResponseError:
            return None, True, None
        except ProtocolError as exc:
            if not self._is_recoverable_timeout(exc):
                raise
            return None, False, exc
        if (
            len(resp) >= 3 + spec.length
            and resp[0] == 0x42
            and resp[1] == pid
            and resp[2] == frame_idx
        ):
            raw_bytes = resp[3 : 3 + spec.length]
            return (float(spec.decoder(raw_bytes)), spec.unit), True, None
        return None, True, None

    def _read_freeze_frame_values(  # noqa: PLR0913
        self,
        query_pids: Sequence[int],
        frame_idx: int,
        *,
        allow_early_abort: bool,
        saw_ecu_reply: bool,
        consecutive_timeouts: int,
        first_timeout: ProtocolError | None,
        timeout_s: float,
    ) -> tuple[dict[str, tuple[float, str]], bool, ProtocolError | None]:
        values: dict[str, tuple[float, str]] = {}
        for pid in query_pids:
            spec = OBD2_MODE01_PIDS.get(pid)
            if spec is None:
                continue
            decoded, replied, err = self._read_freeze_frame_pid(
                pid, spec, frame_idx, timeout_s=timeout_s
            )
            if err is not None:
                if first_timeout is None:
                    first_timeout = err
                consecutive_timeouts += 1
                if allow_early_abort and (
                    (not saw_ecu_reply and consecutive_timeouts >= 1)
                    or (saw_ecu_reply and consecutive_timeouts >= 3)
                ):
                    break
                continue
            saw_ecu_reply = saw_ecu_reply or replied
            consecutive_timeouts = 0
            if decoded is not None:
                values[spec.label] = decoded
        return values, saw_ecu_reply, first_timeout

    def read_freeze_frame(
        self,
        *,
        frame_number: int = 0,
        pids: Sequence[int] | None = None,
        timeout_s: float = 1.0,
    ) -> tuple[str | None, dict[str, tuple[float, str]]]:
        """Query SAE J1979 Mode 02 freeze-frame DTC (PID 0x02) and snapshot PIDs."""
        with self._lock:
            self._require_active_tx("read OBD-II freeze frame")
            frame_idx = int(frame_number)
            if frame_idx < 0 or frame_idx > 0xFF:
                raise ProtocolError(f"freeze frame number {frame_idx} out of 8-bit range")

            ff_dtc, empty_frame, saw_ecu_reply, first_timeout = self._query_freeze_frame_dtc(
                frame_idx,
                default_pids=pids is None,
                timeout_s=timeout_s,
            )
            if empty_frame:
                return None, {}

            query_pids = (
                tuple(int(p) for p in pids) if pids is not None else _DEFAULT_FREEZE_FRAME_PIDS
            )
            consecutive_timeouts = 0
            if pids is None and saw_ecu_reply:
                query_pids, consecutive_timeouts, sup_timeout = self._filter_supported_ff_pids(
                    query_pids,
                    frame_idx,
                    timeout_s=timeout_s,
                )
                if sup_timeout is not None and first_timeout is None:
                    first_timeout = sup_timeout

            values, saw_ecu_reply, first_timeout = self._read_freeze_frame_values(
                query_pids,
                frame_idx,
                allow_early_abort=pids is None,
                saw_ecu_reply=saw_ecu_reply,
                consecutive_timeouts=consecutive_timeouts,
                first_timeout=first_timeout,
                timeout_s=timeout_s,
            )

            if not saw_ecu_reply and first_timeout is not None:
                raise first_timeout
            return ff_dtc, values

    def clear_dtcs(self, *, timeout_s: float = 1.0) -> bool:
        """Issue SAE J1979 Mode 04 clear diagnostic trouble codes and freeze frames."""
        with self._lock:
            self._require_active_tx("clear OBD-II DTCs")
            resp = self._obd_request(b"\x04", timeout_s=timeout_s)
            if not resp or resp[0] != 0x44:
                raise ProtocolError(f"unexpected OBD-II Mode 04 response: {resp.hex(' ')}")
            return True

    def close(self) -> None:
        with self._lock:
            self._client.reset_hw_filters()
            super().close()

    def _query_mode09_pid(
        self,
        pid: int,
        *,
        timeout_s: float,
    ) -> tuple[bytes | None, bool, ProtocolError | None]:
        try:
            resp = self._obd_request(bytes([0x09, pid]), timeout_s=timeout_s)
        except NegativeResponseError:
            return None, True, None
        except ProtocolError as exc:
            if not self._is_recoverable_timeout(exc):
                raise
            return None, False, exc
        return resp, True, None

    def read_ecu_info(self, *, timeout_s: float = 1.0) -> EcuInfo:
        """Query Mode 09 VIN (0x02), CALID (0x04), and CVN (0x06)."""
        with self._lock:
            self._require_active_tx("read OBD-II ECU info")
            vin = ""
            cal_id = ""
            cvn = ""
            saw_ecu_reply = False
            first_timeout: ProtocolError | None = None

            resp_vin, replied, err = self._query_mode09_pid(0x02, timeout_s=timeout_s)
            saw_ecu_reply = saw_ecu_reply or replied
            if err is not None:
                first_timeout = err
            if resp_vin is not None and len(resp_vin) >= 3 and resp_vin[:2] == b"\x49\x02":
                # Byte 2 is NODI (number of data items, typically 1), followed by 17 ASCII bytes.
                raw_vin = resp_vin[3:] if len(resp_vin) >= 20 else resp_vin[2:]
                vin = _clean_ascii_strings(raw_vin)[:17]

            resp_cal, replied, err = self._query_mode09_pid(0x04, timeout_s=timeout_s)
            saw_ecu_reply = saw_ecu_reply or replied
            if err is not None and first_timeout is None:
                first_timeout = err
            if resp_cal is not None and len(resp_cal) >= 4 and resp_cal[:2] == b"\x49\x04":
                nodi = resp_cal[2]
                body = resp_cal[3:]
                if nodi > 0 and len(body) >= nodi * 16:
                    cals = [
                        cleaned
                        for i in range(nodi)
                        if (cleaned := _clean_ascii_strings(body[i * 16 : (i + 1) * 16]))
                    ]
                    cal_id = ", ".join(cals)
                else:
                    cal_id = _clean_ascii_strings(body)

            resp_cvn, replied, err = self._query_mode09_pid(0x06, timeout_s=timeout_s)
            saw_ecu_reply = saw_ecu_reply or replied
            if err is not None and first_timeout is None:
                first_timeout = err
            if resp_cvn is not None and len(resp_cvn) >= 7 and resp_cvn[:2] == b"\x49\x06":
                nodi = resp_cvn[2]
                body = resp_cvn[3:]
                count = min(nodi, len(body) // 4) if nodi > 0 else (len(body) // 4)
                cvn = ", ".join(body[i * 4 : (i + 1) * 4].hex().upper() for i in range(count))

            if not saw_ecu_reply and first_timeout is not None:
                raise first_timeout

            return EcuInfo(
                protocol_id=self.protocol_id,
                vin=vin,
                cal_id=cal_id,
                cvn=cvn,
                extra={},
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

    def supported_reset_modes(self) -> tuple[tuple[str, str], ...]:
        return (("learned", "OBD-II Learned Fuel Trim & DTC Reset"),)

    def create_session(
        self,
        connection: TransportConnection,
        **options: Any,  # noqa: ANN401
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


__all__ = [
    "OBD2_FUNCTIONAL_TX_ID",
    "OBD2_MAX_PIDS_PER_REQUEST",
    "OBD2_MODE01_PIDS",
    "OBD2_PHYSICAL_RX_ID",
    "OBD2_PHYSICAL_TX_ID",
    "Obd2PidSpec",
    "Obd2Protocol",
    "Obd2Session",
    "parse_mode01_response",
    "parse_obd2_dtc_response",
    "parse_supported_pid_bitmap",
]
