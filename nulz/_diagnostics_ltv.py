"""ECU identification, operator-confirmed ECU reset, and Learning Table Values (LTV) reader."""

from __future__ import annotations

import math
from collections.abc import Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING

from nulz.protocols.base import (
    EcuInfo,
    NegativeResponseError,
    ProtocolError,
    ProtocolSession,
)
from nulz.protocols.logger_xml import decode_logger_raw_bytes
from nulz.protocols.obd2 import Obd2Session
from nulz.protocols.ssm import SsmSession
from nulz.protocols.uds import UdsSession
from nulz.transport.isotp import IsoTpTimeoutError

if TYPE_CHECKING:
    from collections.abc import Callable

    from nulz.protocols.base import ProtocolParameter


class ConfirmationRequiredError(ProtocolError):
    """Raised when a state-mutating ECU action is invoked without operator confirmation."""


def _session_is_listen_only(session: object) -> bool:
    """Fail-closed listen-only check for diagnostic protocol sessions."""
    if session is None:
        return True
    conn = getattr(session, "connection", None)
    if conn is None:
        return True
    cfg = getattr(conn, "config", None)
    if cfg is None:
        return True
    return bool(getattr(cfg, "listen_only", True))


def _session_is_open(session: object) -> bool:
    """Fail-closed open-state check for a diagnostic protocol session and its transport."""
    if session is None or not getattr(session, "is_open", False):
        return False
    conn = getattr(session, "connection", None)
    return conn is not None and bool(getattr(conn, "is_open", False))


def _require_open_tx_session(
    session: ProtocolSession | None,
    action: str,
) -> ProtocolSession:
    if session is None:
        raise ProtocolError(f"No active diagnostic protocol session for {action}")
    if not getattr(session, "is_open", False):
        raise ProtocolError(f"Cannot {action}: protocol session is closed")
    conn = getattr(session, "connection", None)
    if conn is None or not getattr(conn, "is_open", False):
        raise ProtocolError(f"Cannot {action}: transport connection is not open")
    if _session_is_listen_only(session):
        raise ProtocolError(f"Cannot {action} while transport is in listen-only mode")
    return session


@dataclass(frozen=True)
class LtvField:
    """Single scalar learned/trim parameter shown in the LTV summary table."""

    label: str
    value: float
    unit: str = ""
    digits: int = 2


@dataclass(frozen=True)
class LtvBand:
    """One airflow/load range band of A/F Learning (e.g. A/B/C/D bands)."""

    band_label: str
    range_label: str
    value: float
    unit: str = "%"


@dataclass(frozen=True)
class LtvGrid:
    """2D Learning Table Values grid (e.g. Fine Learning Knock Correction RPM x Load)."""

    title: str
    unit: str
    x_label: str
    y_label: str
    x_breakpoints: tuple[float, ...]
    y_breakpoints: tuple[float, ...]
    values: tuple[tuple[float, ...], ...]


@dataclass(frozen=True)
class SsmLtvProfile:
    """Optional RAM address layout for reading SSM2 A/F Learning & FLKC grids."""

    af_band_addresses: tuple[tuple[str, str, int], ...] = ()
    af_scale: float = 100.0 / 128.0
    af_offset: float = -100.0
    flkc_address: int | None = None
    flkc_rows: int = 0
    flkc_cols: int = 0
    flkc_x_breakpoints: tuple[float, ...] = ()
    flkc_y_breakpoints: tuple[float, ...] = ()
    flkc_scale: float = 0.3515625
    flkc_signed: bool | None = None
    flkc_storage_type: str = "int8"


@dataclass(frozen=True)
class LearningTableSnapshot:
    """Complete Learning Table Values (LTV) snapshot for UI display or export."""

    protocol_id: str
    ecu_id: str = ""
    summary_fields: tuple[LtvField, ...] = ()
    af_bands: tuple[LtvBand, ...] = ()
    knock_grid: LtvGrid | None = None
    note: str = ""


_FLKC_STORAGE_WIDTHS: dict[str, int] = {
    "uint8": 1,
    "int8": 1,
    "uint16": 2,
    "int16": 2,
    "uint24": 3,
    "int24": 3,
    "uint32": 4,
    "int32": 4,
    "float": 4,
}


def _resolve_flkc_storage_type(ssm_profile: SsmLtvProfile) -> str:
    st = (ssm_profile.flkc_storage_type or "int8").strip().lower()
    if st != "float" and ssm_profile.flkc_signed is not None:
        if ssm_profile.flkc_signed and st.startswith("uint"):
            st = "int" + st[4:]
        elif not ssm_profile.flkc_signed and st.startswith("int"):
            st = "u" + st
    if st not in _FLKC_STORAGE_WIDTHS:
        raise ValueError(f"unsupported SSM FLKC storage_type {ssm_profile.flkc_storage_type!r}")
    if (
        ssm_profile.flkc_x_breakpoints
        and len(ssm_profile.flkc_x_breakpoints) != ssm_profile.flkc_cols
    ):
        raise ValueError(
            f"flkc_x_breakpoints length ({len(ssm_profile.flkc_x_breakpoints)}) "
            f"does not match flkc_cols ({ssm_profile.flkc_cols})"
        )
    if (
        ssm_profile.flkc_y_breakpoints
        and len(ssm_profile.flkc_y_breakpoints) != ssm_profile.flkc_rows
    ):
        raise ValueError(
            f"flkc_y_breakpoints length ({len(ssm_profile.flkc_y_breakpoints)}) "
            f"does not match flkc_rows ({ssm_profile.flkc_rows})"
        )
    return st


def _read_ssm_af_bands(
    session: SsmSession,
    ssm_profile: SsmLtvProfile,
    *,
    timeout_s: float,
) -> list[LtvBand]:
    if not ssm_profile.af_band_addresses:
        return []
    addrs = [addr for _lbl, _rng, addr in ssm_profile.af_band_addresses]
    raw = session.read_addresses(addrs, timeout_s=timeout_s)
    bands: list[LtvBand] = []
    for idx, (lbl, rng, _addr) in enumerate(ssm_profile.af_band_addresses):
        val = float(raw[idx]) * ssm_profile.af_scale + ssm_profile.af_offset
        if math.isfinite(val):
            bands.append(LtvBand(band_label=lbl, range_label=rng, value=val, unit="%"))
    return bands


def _read_ssm_flkc_grid(
    session: SsmSession,
    ssm_profile: SsmLtvProfile,
    *,
    timeout_s: float,
) -> LtvGrid | None:
    if ssm_profile.flkc_address is None or ssm_profile.flkc_rows <= 0 or ssm_profile.flkc_cols <= 0:
        return None
    st = _resolve_flkc_storage_type(ssm_profile)
    elem_bytes = _FLKC_STORAGE_WIDTHS[st]
    total_cells = ssm_profile.flkc_rows * ssm_profile.flkc_cols
    raw_block = session.read_block(
        ssm_profile.flkc_address,
        total_cells * elem_bytes,
        timeout_s=timeout_s,
    )
    matrix: list[tuple[float, ...]] = []
    for r in range(ssm_profile.flkc_rows):
        row_vals: list[float] = []
        for c in range(ssm_profile.flkc_cols):
            off = (r * ssm_profile.flkc_cols + c) * elem_bytes
            chunk = raw_block[off : off + elem_bytes]
            raw_v = decode_logger_raw_bytes(chunk, storage_type=st, endian="big")
            scaled = float(raw_v) * ssm_profile.flkc_scale
            row_vals.append(scaled if math.isfinite(scaled) else math.nan)
        matrix.append(tuple(row_vals))
    x_bp = ssm_profile.flkc_x_breakpoints or tuple(float(i) for i in range(ssm_profile.flkc_cols))
    y_bp = ssm_profile.flkc_y_breakpoints or tuple(float(i) for i in range(ssm_profile.flkc_rows))
    return LtvGrid(
        title="Fine Learning Knock Correction (FLKC)",
        unit="deg",
        x_label="Engine Load",
        y_label="Engine Speed (RPM)",
        x_breakpoints=tuple(x_bp),
        y_breakpoints=tuple(y_bp),
        values=tuple(matrix),
    )


def _poll_ssm_live_trims(
    session: SsmSession,
    *,
    timeout_s: float,
    has_profile_data: bool,
) -> tuple[list[LtvField], list[str]]:
    summary: list[LtvField] = []
    notes: list[str] = []
    if session.logger_def is None:
        return summary, notes
    if session.init_info is None:
        try:
            session.ecu_init(timeout_s=timeout_s)
        except ProtocolError as exc:
            if has_profile_data:
                notes.append(f"Optional live trim init failed: {exc}")
                return summary, notes
            raise
    avail = session.available_parameters()
    tokens = ("learning", "correction", "iam", "knock", "trim")
    interesting = [
        p
        for p in avail
        if p.logparam in ("P3", "P4", "P5", "P6", "P10", "P17")
        or any(tok in p.label.lower() for tok in tokens)
    ][:8]
    if not interesting:
        return summary, notes
    prev_sel = session.selected_parameters()
    try:
        session.select_parameters([p.key for p in interesting])
        sample = session.poll_once(timeout_s=timeout_s)
        for p in interesting:
            v = sample.values.get(p.key)
            if v is not None and math.isfinite(v):
                summary.append(
                    LtvField(label=p.label, value=float(v), unit=p.unit, digits=p.digits)
                )
    except ProtocolError as exc:
        if has_profile_data:
            notes.append(f"Optional live trim poll failed: {exc}")
        else:
            raise
    finally:
        session.select_parameters(prev_sel)
    return summary, notes


def _read_single_uds_param(
    session: UdsSession,
    spec: object,
    *,
    timeout_s: float,
) -> tuple[bool, float | None]:
    did = getattr(spec, "did", None)
    ram_address = getattr(spec, "ram_address", None)
    length = int(getattr(spec, "length", 0))
    decode_fn = getattr(spec, "decode", None)
    if not callable(decode_fn):
        return False, None
    if isinstance(did, int):
        body = session.read_data_by_identifier([did], timeout_s=timeout_s)
        if len(body) < 2 + length or int.from_bytes(body[:2], "big") != did:
            return True, None
        return True, float(decode_fn(body[2 : 2 + length]))
    if isinstance(ram_address, int):
        raw = session.read_memory_by_address(ram_address, length, timeout_s=timeout_s)
        return True, float(decode_fn(raw))
    return False, None


def _is_recoverable_timeout(session: ProtocolSession, exc: ProtocolError) -> bool:
    return (
        not _session_is_listen_only(session)
        and _session_is_open(session)
        and isinstance(exc.__cause__, IsoTpTimeoutError)
    )


def _should_abort_timeouts(*, saw_ecu_reply: bool, consecutive_timeouts: int) -> bool:
    return (not saw_ecu_reply and consecutive_timeouts >= 2) or (
        saw_ecu_reply and consecutive_timeouts >= 3
    )


def _poll_ltv_entries(
    session: ProtocolSession,
    entries: list[tuple[ProtocolParameter, object]],
    read_value: Callable[[object], tuple[bool, float | None]],
) -> list[LtvField]:
    summary: list[LtvField] = []
    saw_ecu_reply = False
    first_timeout: ProtocolError | None = None
    consecutive_timeouts = 0
    for param, spec in entries:
        try:
            replied, val = read_value(spec)
            if replied:
                saw_ecu_reply = True
                consecutive_timeouts = 0
        except NegativeResponseError:
            saw_ecu_reply = True
            consecutive_timeouts = 0
            continue
        except ProtocolError as exc:
            if not _is_recoverable_timeout(session, exc):
                raise
            first_timeout = first_timeout or exc
            consecutive_timeouts += 1
            if _should_abort_timeouts(
                saw_ecu_reply=saw_ecu_reply,
                consecutive_timeouts=consecutive_timeouts,
            ):
                break
            continue
        if val is not None and math.isfinite(val):
            summary.append(
                LtvField(label=param.label, value=val, unit=param.unit, digits=param.digits)
            )
    if not saw_ecu_reply and first_timeout is not None:
        raise first_timeout
    return summary


def _parse_ltv_fields(items: object) -> tuple[LtvField, ...]:
    out: list[LtvField] = []
    if not isinstance(items, (tuple, list)):
        return ()
    for item in items:
        if isinstance(item, LtvField):
            out.append(item)
        elif isinstance(item, Mapping):
            val = item.get("value")
            if isinstance(val, (int, float)) and not isinstance(val, bool) and math.isfinite(val):
                out.append(
                    LtvField(
                        label=str(item.get("label") or ""),
                        value=float(val),
                        unit=str(item.get("unit") or ""),
                        digits=int(item.get("digits", 2)),
                    )
                )
    return tuple(out)


def _parse_ltv_bands(items: object) -> tuple[LtvBand, ...]:
    out: list[LtvBand] = []
    if not isinstance(items, (tuple, list)):
        return ()
    for item in items:
        if isinstance(item, LtvBand):
            out.append(item)
        elif isinstance(item, Mapping):
            val = item.get("value")
            if isinstance(val, (int, float)) and not isinstance(val, bool) and math.isfinite(val):
                out.append(
                    LtvBand(
                        band_label=str(item.get("band_label") or ""),
                        range_label=str(item.get("range_label") or ""),
                        value=float(val),
                        unit=str(item.get("unit") or "%"),
                    )
                )
    return tuple(out)


def _parse_ltv_grid(raw: object) -> LtvGrid | None:
    if isinstance(raw, LtvGrid):
        return raw
    if not isinstance(raw, Mapping):
        return None
    raw_vals = raw.get("values")
    if not isinstance(raw_vals, (tuple, list)) or not raw_vals:
        return None
    matrix: list[tuple[float, ...]] = []
    for row in raw_vals:
        if not isinstance(row, (tuple, list)):
            return None
        matrix.append(tuple(float(v) for v in row))
    x_bp = raw.get("x_breakpoints", ())
    y_bp = raw.get("y_breakpoints", ())
    return LtvGrid(
        title=str(raw.get("title") or "Knock Learning"),
        unit=str(raw.get("unit") or "deg"),
        x_label=str(raw.get("x_label") or "Load"),
        y_label=str(raw.get("y_label") or "RPM"),
        x_breakpoints=tuple(float(v) for v in x_bp) if isinstance(x_bp, (tuple, list)) else (),
        y_breakpoints=tuple(float(v) for v in y_bp) if isinstance(y_bp, (tuple, list)) else (),
        values=tuple(matrix),
    )


def _coerce_custom_ltv_snapshot(
    protocol_id: str,
    raw: object,
) -> LearningTableSnapshot | None:
    if isinstance(raw, LearningTableSnapshot):
        return raw
    if not isinstance(raw, Mapping):
        return None
    return LearningTableSnapshot(
        protocol_id=str(raw.get("protocol_id") or protocol_id),
        ecu_id=str(raw.get("ecu_id") or ""),
        summary_fields=_parse_ltv_fields(raw.get("summary_fields", ())),
        af_bands=_parse_ltv_bands(raw.get("af_bands", ())),
        knock_grid=_parse_ltv_grid(raw.get("knock_grid")),
        note=str(raw.get("note") or ""),
    )


def _default_reset_ecu(session: ProtocolSession, norm_mode: str, *, timeout_s: float) -> str:
    if norm_mode not in ("learned", "hard", "soft"):
        raise ProtocolError(
            f"Protocol {session.protocol_id!r} does not support {norm_mode!r} ECU reset"
        )
    if isinstance(session, SsmSession):
        session.clear_dtcs(timeout_s=timeout_s)
        return "SSM2 ECU Reset / Learned Values cleared (0xB8 0x000060 = 0x40)"
    if isinstance(session, UdsSession):
        if norm_mode == "hard":
            session.ecu_reset(0x01, timeout_s=timeout_s)
            return "UDS Hard Reset (0x11 0x01) completed"
        if norm_mode == "soft":
            session.ecu_reset(0x03, timeout_s=timeout_s)
            return "UDS Soft Reset (0x11 0x03) completed"
        session.clear_dtcs(timeout_s=timeout_s)
        return "UDS Clear Diagnostic / Learned Values (0x14) completed"
    if isinstance(session, Obd2Session):
        if norm_mode in ("hard", "soft"):
            raise ProtocolError(
                "Standard SAE J1979 OBD-II only supports Mode 04 learned/DTC reset (mode='learned')"
            )
        session.clear_dtcs(timeout_s=timeout_s)
        return "OBD-II Mode 04 Learned Fuel Trim & DTC Reset completed"
    if norm_mode in ("hard", "soft"):
        raise ProtocolError(
            f"Protocol {session.protocol_id!r} does not support {norm_mode!r} ECU reset"
        )
    session.clear_dtcs(timeout_s=timeout_s)
    return f"{session.protocol_id} learned reset completed"


class EcuToolsProvider:
    """ECU Identification, operator-confirmed ECU Reset / Learned Value Reset, and LTV reader."""

    def __init__(self, session: ProtocolSession | None = None) -> None:
        self.session = session

    @property
    def is_listen_only(self) -> bool:
        return _session_is_listen_only(self.session)

    def read_ecu_info(self, *, timeout_s: float = 1.0) -> EcuInfo:
        session = _require_open_tx_session(self.session, "read ECU info")
        return session.read_ecu_info(timeout_s=timeout_s)

    def probe_capabilities(self, *, timeout_s: float = 2.0) -> dict[str, str]:
        session = _require_open_tx_session(self.session, "probe ECU capabilities")
        probe_fn = getattr(session, "probe_capabilities", None)
        if not callable(probe_fn):
            return {}
        raw = probe_fn(timeout_s=timeout_s)
        if not isinstance(raw, Mapping):
            return {}
        return {str(k): str(v) for k, v in raw.items() if str(k).strip()}

    def supported_reset_modes(self) -> tuple[tuple[str, str], ...]:
        if self.session is None:
            return (("learned", "Reset Learned Values / Clear DTCs"),)
        modes_fn = getattr(self.session, "supported_reset_modes", None)
        if callable(modes_fn):
            raw = modes_fn()
            if isinstance(raw, (tuple, list)):
                parsed = tuple(
                    (str(m).strip().lower(), str(lbl).strip()) for m, lbl in raw if str(m).strip()
                )
                if parsed:
                    return parsed
        return (("learned", "Reset Learned Values / Clear DTCs"),)

    def reset_ecu(
        self,
        *,
        mode: str = "learned",
        confirmed: bool = False,
        timeout_s: float = 2.0,
    ) -> str:
        """Reset ECU or clear learned trims/IAM. Requires ``confirmed=True`` and active TX.

        Supported ``mode`` values:
        - ``"learned"``: Reset learned fuel trims / IAM / DTCs (SSM 0xB8 0x60=0x40,
          OBD-II Mode 04, UDS 0x14).
        - ``"hard"``: UDS 0x11 0x01 Hard Reset (or SSM 0xB8 reset).
        - ``"soft"``: UDS 0x11 0x03 Soft Reset (or SSM 0xB8 reset).
        """
        if confirmed is not True:
            raise ConfirmationRequiredError(
                "ECU Reset / Learned Value Reset requires explicit operator confirmation "
                "(confirmed=True)"
            )
        session = _require_open_tx_session(self.session, "reset ECU")

        norm_mode = (mode or "learned").strip().lower()
        if not norm_mode:
            raise ValueError(f"unsupported ECU reset mode {mode!r}")

        supported_ids = {m for m, _lbl in self.supported_reset_modes()}
        if norm_mode not in supported_ids:
            raise ProtocolError(
                f"Protocol {session.protocol_id!r} does not support {norm_mode!r} ECU reset"
            )

        custom_reset_fn = getattr(session, "perform_ecu_reset", None)
        if callable(custom_reset_fn):
            custom_msg = custom_reset_fn(mode=norm_mode, timeout_s=timeout_s)
            if isinstance(custom_msg, str) and custom_msg.strip():
                return custom_msg

        return _default_reset_ecu(session, norm_mode, timeout_s=timeout_s)

    def _read_active_session_ltv(
        self,
        session: ProtocolSession,
        *,
        ssm_profile: SsmLtvProfile | None,
        timeout_s: float,
    ) -> LearningTableSnapshot | None:
        custom_ltv_fn = getattr(session, "read_learning_table_values", None)
        if callable(custom_ltv_fn):
            coerced = _coerce_custom_ltv_snapshot(
                session.protocol_id, custom_ltv_fn(timeout_s=timeout_s)
            )
            if coerced is not None:
                return coerced
        if isinstance(session, SsmSession):
            return self._read_ssm_ltv(session, ssm_profile=ssm_profile, timeout_s=timeout_s)
        if isinstance(session, UdsSession):
            return self._read_uds_ltv(session, timeout_s=timeout_s)
        if isinstance(session, Obd2Session):
            return self._read_obd2_ltv(session, timeout_s=timeout_s)
        return None

    def read_learning_table_values(
        self,
        *,
        ssm_profile: SsmLtvProfile | None = None,
        model: object = None,
        allow_model_fallback: bool = True,
        timeout_s: float = 1.0,
    ) -> LearningTableSnapshot:
        """Read Learning Table Values (A/F trims & knock learning grid) from session or model."""
        session = self.session
        if session is not None and (self.is_listen_only or not _session_is_open(session)):
            if allow_model_fallback and model is not None:
                return self.from_model(model)
            if not _session_is_open(session):
                raise ProtocolError("Cannot read Learning Table Values: protocol session is closed")
            raise ProtocolError(
                "Cannot read Learning Table Values while transport is in listen-only mode"
            )
        if session is not None:
            snap = self._read_active_session_ltv(
                session, ssm_profile=ssm_profile, timeout_s=timeout_s
            )
            if snap is not None:
                return snap
        if allow_model_fallback and model is not None:
            return self.from_model(model)
        note = (
            "Learning Table Values (LTV) are not supported for this module."
            if session is not None
            else (
                "Connect a diagnostic protocol session (OBD-II, UDS, or plugin protocol) "
                "or live telemetry to view LTV"
            )
        )
        return LearningTableSnapshot(
            protocol_id=session.protocol_id if session is not None else "none",
            note=note,
        )

    def _read_ssm_ltv(
        self,
        session: SsmSession,
        *,
        ssm_profile: SsmLtvProfile | None = None,
        timeout_s: float = 1.0,
    ) -> LearningTableSnapshot:
        af_bands: list[LtvBand] = []
        knock_grid: LtvGrid | None = None

        with session._lock:  # noqa: SLF001
            if ssm_profile is not None:
                af_bands = _read_ssm_af_bands(session, ssm_profile, timeout_s=timeout_s)
                knock_grid = _read_ssm_flkc_grid(session, ssm_profile, timeout_s=timeout_s)
            summary, notes = _poll_ssm_live_trims(
                session,
                timeout_s=timeout_s,
                has_profile_data=bool(af_bands or knock_grid is not None),
            )
            ecu_id = session.ecu_id

        note = "; ".join(notes)
        if not note and not (summary or af_bands or knock_grid):
            note = "No LTV parameters configured for this SSM2 ECU"
        return LearningTableSnapshot(
            protocol_id=session.protocol_id,
            ecu_id=ecu_id,
            summary_fields=tuple(summary),
            af_bands=tuple(af_bands),
            knock_grid=knock_grid,
            note=note,
        )

    def _read_uds_ltv(
        self,
        session: UdsSession,
        *,
        timeout_s: float = 1.0,
    ) -> LearningTableSnapshot:
        tokens = ("trim", "stft", "ltft", "alpha", "knock", "timing")
        target_params: list[ProtocolParameter] = [
            p
            for p in session.available_parameters()
            if p.logparam in ("P2", "P3", "P4", "P5", "P6", "P8", "P10", "P17")
            or any(tok in p.label.lower() for tok in tokens)
        ]
        with session._lock:  # noqa: SLF001
            specs_map = getattr(session, "_specs_by_key", {})
            entries = [
                (p, specs_map[p.key][0]) for p in target_params if specs_map.get(p.key) is not None
            ]
            summary = _poll_ltv_entries(
                session,
                entries,
                lambda spec: _read_single_uds_param(session, spec, timeout_s=timeout_s),
            )
        return LearningTableSnapshot(
            protocol_id=session.protocol_id,
            summary_fields=tuple(summary),
            af_bands=(),
            note="" if summary else "No fuel-trim or knock DIDs available on this UDS session",
        )

    def _read_obd2_ltv(
        self,
        session: Obd2Session,
        *,
        timeout_s: float = 1.0,
    ) -> LearningTableSnapshot:
        want = [
            "obd:ect",
            "obd:calc_load",
            "obd:iat",
            "obd:timing",
            "obd:stft_b1",
            "obd:ltft_b1",
            "obd:stft_b2",
            "obd:ltft_b2",
        ]
        avail = {p.key: p for p in session.available_parameters()}
        keys = [k for k in want if k in avail]
        with session._lock:  # noqa: SLF001
            params_map = getattr(session, "_params_by_key", {})
            entries = [
                (params_map[k][1], params_map[k][0]) for k in keys if params_map.get(k) is not None
            ]
            summary = _poll_ltv_entries(
                session,
                entries,
                lambda spec: (
                    True,
                    float(session.read_pid(getattr(spec, "pid", 0), timeout_s=timeout_s)),
                ),
            )
        return LearningTableSnapshot(
            protocol_id=session.protocol_id,
            summary_fields=tuple(summary),
            af_bands=(),
            note="" if summary else "ECU returned no OBD-II trim parameters",
        )

    @staticmethod
    def from_model(model: object) -> LearningTableSnapshot:
        """Build an LTV summary snapshot from live or replayed ``DashboardModel`` state."""
        num_fn = getattr(model, "numeric_values", None)
        nums = num_fn() if callable(num_fn) else {}
        candidates: tuple[tuple[str, str, str, int], ...] = (
            ("stft_pct", "Short Term Fuel Trim", "%", 2),
            ("ltft_pct", "Long Term Fuel Trim", "%", 2),
            ("stft_b1", "Short Term Fuel Trim B1", "%", 2),
            ("ltft_b1", "Long Term Fuel Trim B1", "%", 2),
            ("stft_b2", "Short Term Fuel Trim B2", "%", 2),
            ("ltft_b2", "Long Term Fuel Trim B2", "%", 2),
            ("total_fuel_trim_b1_pct", "Total Fuel Trim B1", "%", 2),
            ("total_fuel_trim_b2_pct", "Total Fuel Trim B2", "%", 2),
            ("ignition_timing_deg", "Ignition Timing", "deg", 1),
            ("ignition_timing", "Ignition Timing", "deg", 1),
            ("coolant_temp_c", "Coolant Temperature", "degC", 1),
            ("coolant", "Coolant Temperature", "degC", 1),
            ("intake_air_temp_c", "Intake Air Temperature", "degC", 1),
            ("iat", "Intake Air Temperature", "degC", 1),
        )
        summary: list[LtvField] = []
        if isinstance(nums, dict):
            for key, label, unit, digits in candidates:
                val = nums.get(key)
                if isinstance(val, (int, float)) and math.isfinite(val):
                    summary.append(
                        LtvField(label=label, value=float(val), unit=unit, digits=digits)
                    )
        note = (
            "Read from active live/replay telemetry model"
            if summary
            else "No learned trim values in telemetry"
        )
        return LearningTableSnapshot(
            protocol_id="live_model",
            summary_fields=tuple(summary),
            af_bands=(),
            note=note,
        )
