"""Protocol-agnostic DiagnosticsProvider (DTC Manager, Freeze Frame) and ECU Tools / LTV.

Provides:
- ``DtcDescriptionCatalog``: self-contained SAE J2012 / ISO 14229-1 DTC lookup
  augmented with plugin-provided ``DiagnosticsExtensionProvider`` catalogs,
  optional RomRaider ``logger.xml``, and loaded ROM DTC descriptions.
- ``DiagnosticsProvider``: unified read DTC, read Freeze Frame, and operator-confirmed
  Clear DTC facade across OBD-II, UDS, and plugin protocol sessions.
- ``EcuToolsProvider``: ECU identification, operator-confirmed ECU Reset / Learned
  Value Reset, and Learning Table Values (LTV) grid & trim snapshot reader.
"""

from __future__ import annotations

from dataclasses import dataclass, field
import math
from typing import Any, Mapping, Sequence

from nulz.protocols.base import (
    DtcEntry,
    EcuInfo,
    NegativeResponseError,
    ProtocolError,
    ProtocolSession,
    decode_j2012_dtc,
)
from nulz.transport.isotp import IsoTpTimeoutError
from nulz.protocols.logger_xml import LoggerXmlDefinition
from nulz.protocols.obd2 import Obd2Session
from nulz.protocols.ssm import SsmSession
from nulz.protocols.uds import UdsSession


@dataclass(frozen=True)
class DiagnosticTargetSpec:
    """One addressable vehicle control module / diagnostic target for the generic DTC Manager."""

    target_id: str
    name: str
    protocol_id: str
    transport_hint: str = "can"  # "can" | "kline" | ""
    protocol_options: Mapping[str, Any] = field(default_factory=dict)
    supports_clear: bool = True
    supports_freeze_frame: bool = False
    description: str = ""
    order: int = 100


BUILTIN_OBD2_TARGET = DiagnosticTargetSpec(
    target_id="core.obd2.standard",
    name="OBD-II Standard (Engine)",
    protocol_id="obd2",
    transport_hint="can",
    protocol_options={"tx_id": 0x7E0, "rx_id": 0x7E8},
    supports_clear=True,
    supports_freeze_frame=True,
    description="Generic SAE J1979 OBD-II engine diagnostics",
    order=10,
)


_NRC_USER_REASONS: Mapping[int, str] = {
    0x11: "operation is not supported by this module",
    0x12: "option is not supported by this module",
    0x13: "request was rejected (invalid format or length)",
    0x21: "module is busy – wait a moment and try again",
    0x22: "conditions not met (check ignition ON, engine OFF, immobilizer/session state)",
    0x24: "request sequence error",
    0x31: "requested parameter or group is out of range",
    0x33: "security access required",
    0x78: "module timed out while processing the request",
    0x7E: "operation is not allowed in the current diagnostic session",
    0x7F: "service is not allowed in the current diagnostic session",
}


def format_target_tooltip(target: DiagnosticTargetSpec) -> str:
    """Build a technical hover tooltip for a ``DiagnosticTargetSpec``."""
    parts: list[str] = []
    if target.description:
        parts.append(target.description)
    proto = (target.protocol_id or "").strip()
    bus = (target.transport_hint or "").strip().upper()
    opts = target.protocol_options or {}
    addr_bits: list[str] = []
    if "tx_id" in opts and "rx_id" in opts:
        try:
            tx = int(opts["tx_id"], 0) if isinstance(opts["tx_id"], str) else int(opts["tx_id"])
            rx = int(opts["rx_id"], 0) if isinstance(opts["rx_id"], str) else int(opts["rx_id"])
            addr_bits.append(f"0x{tx:X}/0x{rx:X}")
        except (TypeError, ValueError):
            pass
    elif "target_addr" in opts:
        try:
            ta = int(opts["target_addr"], 0) if isinstance(opts["target_addr"], str) else int(opts["target_addr"])
            addr_bits.append(f"target 0x{ta:02X}")
        except (TypeError, ValueError):
            pass
    tech = " · ".join(p for p in (proto, bus, " ".join(addr_bits)) if p)
    if tech:
        parts.append(f"Protocol: {tech}")
    return "\n".join(parts)


def format_diagnostic_error(
    exc: Exception,
    *,
    action: str,
    target_name: str = "",
) -> tuple[str, str]:
    """Return ``(user_message, technical_detail)`` without raw protocol noise in the primary text."""
    scope = f" ({target_name})" if target_name else ""
    tech = str(exc).strip()
    seen: set[int] = set()
    cur: BaseException | None = exc
    while cur is not None and id(cur) not in seen:
        seen.add(id(cur))
        if isinstance(cur, NegativeResponseError):
            reason = _NRC_USER_REASONS.get(int(cur.nrc), "rejected by module")
            return f"{action} failed{scope}: {reason}.", str(cur).strip() or tech
        if isinstance(cur, (IsoTpTimeoutError, TimeoutError)):
            return (
                f"{action} failed{scope}: no response from module (check ignition, wiring, and adapter).",
                tech or str(cur).strip(),
            )
        cur = cur.__cause__ if cur.__cause__ is not None else cur.__context__
    return f"{action} failed{scope}: {tech}", tech


class ConfirmationRequiredError(ProtocolError):
    """Raised when a state-mutating ECU action is invoked without operator confirmation."""


# Curated SAE J2012 standard OBD-II / ISO 14229-1 DTC descriptions (self-contained).
BUILTIN_DTC_DESCRIPTIONS: dict[str, str] = {
    "P0011": "Intake Valve Timing Control Performance Bank 1",
    "P0014": "Exhaust Valve Timing Control Performance Bank 1",
    "P0021": "Intake Valve Timing Control Performance Bank 2",
    "P0024": "Exhaust Valve Timing Control Performance Bank 2",
    "P0031": "HO2S Heater Control Circuit Low Bank 1 Sensor 1",
    "P0037": "HO2S Heater Control Circuit Low Bank 1 Sensor 2",
    "P0051": "HO2S Heater Control Circuit Low Bank 2 Sensor 1",
    "P0057": "HO2S Heater Control Circuit Low Bank 2 Sensor 2",
    "P0101": "Mass Air Flow Sensor Circuit Range/Performance",
    "P0102": "Mass Air Flow Sensor Circuit Low Input",
    "P0103": "Mass Air Flow Sensor Circuit High Input",
    "P0107": "Manifold Absolute Pressure Sensor Circuit Low",
    "P0108": "Manifold Absolute Pressure Sensor Circuit High",
    "P0112": "Intake Air Temperature Sensor 1 Circuit Low",
    "P0113": "Intake Air Temperature Sensor 1 Circuit High",
    "P0117": "Engine Coolant Temperature Circuit Low",
    "P0118": "Engine Coolant Temperature Circuit High",
    "P0122": "Throttle Position Sensor A Circuit Low",
    "P0123": "Throttle Position Sensor A Circuit High",
    "P0128": "Coolant Thermostat Below Regulating Temperature",
    "P0130": "O2 Sensor Circuit Bank 1 Sensor 1",
    "P0137": "O2 Sensor Circuit Low Voltage Bank 1 Sensor 2",
    "P0138": "O2 Sensor Circuit High Voltage Bank 1 Sensor 2",
    "P0139": "O2 Sensor Circuit Slow Response Bank 1 Sensor 2",
    "P0150": "O2 Sensor Circuit Bank 2 Sensor 1",
    "P0157": "O2 Sensor Circuit Low Voltage Bank 2 Sensor 2",
    "P0158": "O2 Sensor Circuit High Voltage Bank 2 Sensor 2",
    "P0159": "O2 Sensor Circuit Slow Response Bank 2 Sensor 2",
    "P0171": "System Too Lean Bank 1",
    "P0172": "System Too Rich Bank 1",
    "P0174": "System Too Lean Bank 2",
    "P0175": "System Too Rich Bank 2",
    "P0222": "Throttle Position Sensor B Circuit Low",
    "P0223": "Throttle Position Sensor B Circuit High",
    "P0300": "Random/Multiple Cylinder Misfire Detected",
    "P0301": "Cylinder 1 Misfire Detected",
    "P0302": "Cylinder 2 Misfire Detected",
    "P0303": "Cylinder 3 Misfire Detected",
    "P0304": "Cylinder 4 Misfire Detected",
    "P0305": "Cylinder 5 Misfire Detected",
    "P0306": "Cylinder 6 Misfire Detected",
    "P0327": "Knock Sensor 1 Circuit Low Bank 1",
    "P0328": "Knock Sensor 1 Circuit High Bank 1",
    "P0332": "Knock Sensor 2 Circuit Low Bank 2",
    "P0335": "Crankshaft Position Sensor A Circuit",
    "P0340": "Camshaft Position Sensor A Circuit Bank 1",
    "P0345": "Camshaft Position Sensor A Circuit Bank 2",
    "P0420": "Catalyst System Efficiency Below Threshold Bank 1",
    "P0430": "Catalyst System Efficiency Below Threshold Bank 2",
    "P0441": "Evaporative Emission System Incorrect Purge Flow",
    "P0442": "Evaporative Emission System Small Leak Detected",
    "P0443": "Evaporative Emission System Purge Control Valve Circuit",
    "P0455": "Evaporative Emission System Large Leak Detected",
    "P0456": "Evaporative Emission System Very Small Leak Detected",
    "P0500": "Vehicle Speed Sensor A",
    "P0505": "Idle Air Control System",
    "P0507": "Idle Air Control System RPM Higher Than Expected",
    "P0562": "System Voltage Low",
    "P0563": "System Voltage High",
    "P0603": "Internal Control Module Keep Alive Memory (KAM) Error",
    "P0605": "Internal Control Module Read Only Memory (ROM) Error",
    "P0700": "Transmission Control System (MIL Request)",
    "U0100": "Lost Communication With ECM/PCM",
    "U0101": "Lost Communication With TCM",
}

_SYSTEM_PREFIX: dict[str, str] = {
    "P": "Powertrain",
    "C": "Chassis",
    "B": "Body",
    "U": "Network",
}

_POWERTRAIN_SUBSYSTEM: dict[str, str] = {
    "0": "Fuel/Air Metering & Auxiliary Emission Controls",
    "1": "Fuel and Air Metering",
    "2": "Fuel and Air Metering (Injector Circuit)",
    "3": "Ignition System or Misfire",
    "4": "Auxiliary Emission Controls",
    "5": "Vehicle Speed Control and Idle Control",
    "6": "Computer and Auxiliary Output Circuits",
    "7": "Transmission",
    "8": "Transmission",
    "9": "Transmission",
}


class DtcDescriptionCatalog:
    """Human-readable DTC description lookup combining built-in, plugin, logger.xml, and ROM tables."""

    def __init__(
        self,
        *,
        extra: Mapping[str, str] | None = None,
        logger_def: LoggerXmlDefinition | None = None,
        rom_session: Any = None,
        providers: Sequence[Any] | None = None,
    ) -> None:
        self._table: dict[str, str] = dict(BUILTIN_DTC_DESCRIPTIONS)
        if logger_def is not None:
            for dtc in logger_def.dtcodes:
                code = dtc.dtc_code.strip().upper()
                if not code:
                    continue
                desc = dtc.description.strip()
                if not desc:
                    name_text = dtc.name.strip()
                    if name_text.upper().startswith(code):
                        name_text = name_text[len(code) :].strip(" -:")
                    desc = name_text
                if desc:
                    self._table[code] = desc
        if rom_session is not None:
            try:
                for tbl in rom_session.definition.tables:
                    name = (tbl.name or "").strip()
                    first = name.split(" ", 1)[0].strip().upper()
                    if (
                        len(first) == 5
                        and first[0] in _SYSTEM_PREFIX
                        and all(c in "0123456789ABCDEF" for c in first[1:])
                    ):
                        rest = name[5:].strip(" -:")
                        if rest and first not in self._table:
                            self._table[first] = rest
            except Exception:
                pass
        if providers:
            for provider in providers:
                self.merge(provider)
        if extra:
            self.register_many(extra)

    def register(self, code: str, description: str) -> None:
        """Register or override a single DTC description."""
        norm = str(code or "").strip().upper()
        text = str(description or "").strip()
        if norm and text:
            self._table[norm] = text

    def register_many(self, descriptions: Mapping[str, str]) -> None:
        """Register multiple DTC code -> description mappings."""
        for k, v in descriptions.items():
            self.register(k, v)

    def merge(self, source: Any) -> None:
        """Merge another ``DtcDescriptionCatalog``, mapping, or ``DiagnosticsExtensionProvider``."""
        if source is None:
            return
        if isinstance(source, DtcDescriptionCatalog):
            self.register_many(source._table)
            return
        if isinstance(source, Mapping):
            self.register_many(source)
            return
        merged_fn = getattr(source, "merged_dtc_descriptions", None)
        if callable(merged_fn):
            self.register_many(merged_fn())
            return
        dtc_fn = getattr(source, "dtc_descriptions", None)
        if callable(dtc_fn):
            self.register_many(dtc_fn())
            return
        providers_fn = getattr(source, "providers", None)
        if callable(providers_fn):
            for prov in providers_fn():
                self.merge(prov)

    def describe(self, code: str, fallback: str = "") -> str:
        """Return a human-readable description for a J2012 or UDS ``P0300-12`` DTC."""
        norm = (code or "").strip().upper()
        if not norm:
            return fallback
        if norm in self._table:
            return self._table[norm]
        base, sep, raw_ftb = norm.partition("-")
        ftb = raw_ftb if (sep and len(raw_ftb) == 2 and all(c in "0123456789ABCDEF" for c in raw_ftb)) else ""
        ftb_suffix = f" (FTB 0x{ftb})" if ftb else ""
        if base in self._table:
            return f"{self._table[base]}{ftb_suffix}"
        if fallback.strip():
            return f"{fallback.strip()}{ftb_suffix}"
        if (
            len(base) == 5
            and base[0] in _SYSTEM_PREFIX
            and base[1] in "0123"
            and all(c in "0123456789ABCDEF" for c in base[2:])
        ):
            sys_name = _SYSTEM_PREFIX[base[0]]
            if base[0] == "P":
                scope = "SAE Standard" if base[1] in ("0", "2") else "Manufacturer Specific"
            else:
                scope = "SAE Standard" if base[1] in ("0", "3") else "Manufacturer Specific"
            if base[0] == "P" and base[2] in _POWERTRAIN_SUBSYSTEM:
                return f"{sys_name} ({scope}) - {_POWERTRAIN_SUBSYSTEM[base[2]]}{ftb_suffix}"
            return f"{sys_name} ({scope}){ftb_suffix}"
        return "Diagnostic Trouble Code"


@dataclass(frozen=True)
class FreezeFrameField:
    """One parameter captured in an ECU freeze-frame snapshot."""

    name: str
    value: float | str
    unit: str = ""


@dataclass(frozen=True)
class FreezeFrameSnapshot:
    """Freeze-frame snapshot returned by ``DiagnosticsProvider.read_freeze_frame``."""

    protocol_id: str
    dtc_code: str | None = None
    fields: tuple[FreezeFrameField, ...] = ()
    raw_hex: str = ""
    note: str = ""


def _session_is_listen_only(session: Any) -> bool:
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


def _session_is_open(session: Any) -> bool:
    """Fail-closed open-state check for a diagnostic protocol session and its transport."""
    if session is None or not getattr(session, "is_open", False):
        return False
    conn = getattr(session, "connection", None)
    return conn is not None and bool(getattr(conn, "is_open", False))


def _require_open_tx_session(session: Any, action: str) -> None:
    if session is None:
        raise ProtocolError(f"No active diagnostic protocol session for {action}")
    if not getattr(session, "is_open", False):
        raise ProtocolError(f"Cannot {action}: protocol session is closed")
    conn = getattr(session, "connection", None)
    if conn is None or not getattr(conn, "is_open", False):
        raise ProtocolError(f"Cannot {action}: transport connection is not open")
    if _session_is_listen_only(session):
        raise ProtocolError(f"Cannot {action} while transport is in listen-only mode")


class DiagnosticsProvider:
    """Protocol-agnostic DTC read, Freeze Frame read, and operator-confirmed Clear DTC."""

    def __init__(
        self,
        session: ProtocolSession,
        *,
        catalog: DtcDescriptionCatalog | None = None,
    ) -> None:
        self.session = session
        self.catalog = catalog or DtcDescriptionCatalog(
            logger_def=getattr(session, "logger_def", None)
        )

    @property
    def protocol_id(self) -> str:
        return self.session.protocol_id

    @property
    def is_listen_only(self) -> bool:
        return _session_is_listen_only(self.session)

    def read_dtcs(
        self,
        *,
        include_pending: bool = True,
        include_permanent: bool = False,
        timeout_s: float = 1.0,
    ) -> list[DtcEntry]:
        """Read DTCs from the active session and enrich each entry with descriptions."""
        _require_open_tx_session(self.session, "read DTCs")
        if isinstance(self.session, Obd2Session):
            raw_list = self.session.read_dtcs(
                timeout_s=timeout_s,
                include_pending=include_pending,
                include_permanent=include_permanent,
            )
        else:
            raw_list = self.session.read_dtcs(timeout_s=timeout_s)
        enriched: list[DtcEntry] = []
        for entry in raw_list:
            desc = self.catalog.describe(entry.code, fallback=entry.description)
            enriched.append(
                DtcEntry(
                    code=entry.code,
                    raw_code=entry.raw_code,
                    status=entry.status,
                    status_byte=entry.status_byte,
                    description=desc,
                )
            )
        return enriched

    def read_freeze_frame(
        self,
        *,
        dtc_entry: DtcEntry | None = None,
        frame_number: int | None = None,
        timeout_s: float = 1.0,
    ) -> FreezeFrameSnapshot:
        """Read Freeze Frame data for supported protocols (OBD-II Mode 02 / UDS 0x19 0x04)."""
        _require_open_tx_session(self.session, "read freeze frame")
        if isinstance(self.session, Obd2Session):
            eff_frame = 0 if frame_number is None else int(frame_number)
            ff_dtc, data = self.session.read_freeze_frame(
                frame_number=eff_frame,
                timeout_s=timeout_s,
            )
            fields = tuple(
                FreezeFrameField(name=k, value=val, unit=unit)
                for k, (val, unit) in data.items()
            )
            return FreezeFrameSnapshot(
                protocol_id=self.protocol_id,
                dtc_code=ff_dtc,
                fields=fields,
                note="" if (fields or ff_dtc) else "No OBD-II Mode 02 freeze frame stored",
            )
        if isinstance(self.session, UdsSession):
            if dtc_entry is None:
                return FreezeFrameSnapshot(
                    protocol_id=self.protocol_id,
                    note="Select a DTC row to query UDS freeze frame data",
                )
            rec_num = 0xFF if frame_number is None else int(frame_number)
            raw_int = int(dtc_entry.raw_code)
            is_16bit = (
                "-" not in (dtc_entry.code or "")
                and 0 <= raw_int <= 0xFFFF
                and decode_j2012_dtc(raw_int) == (dtc_entry.code or "").strip().upper()
            )
            try:
                raw = self.session.read_dtc_freeze_frame(
                    dtc_entry.raw_code,
                    record_number=rec_num,
                    is_16bit_dtc=is_16bit,
                    timeout_s=timeout_s,
                )
            except NegativeResponseError as exc:
                reason = _NRC_USER_REASONS.get(int(exc.nrc), "rejected by module")
                return FreezeFrameSnapshot(
                    protocol_id=self.protocol_id,
                    dtc_code=dtc_entry.code,
                    note=f"Freeze frame unavailable: {reason}",
                )
            return FreezeFrameSnapshot(
                protocol_id=self.protocol_id,
                dtc_code=dtc_entry.code,
                fields=(FreezeFrameField(name="Raw snapshot payload", value=raw.hex(" ").upper()),),
                raw_hex=raw.hex(" ").upper(),
            )
        return FreezeFrameSnapshot(
            protocol_id=self.protocol_id,
            dtc_code=dtc_entry.code if dtc_entry is not None else None,
            note=f"Freeze frame readout is not supported by protocol {self.protocol_id!r}",
        )

    def clear_dtcs(
        self,
        *,
        confirmed: bool = False,
        timeout_s: float = 2.0,
    ) -> bool:
        """Clear ECU DTCs. Requires explicit ``confirmed=True`` and active TX (not listen-only)."""
        if confirmed is not True:
            raise ConfirmationRequiredError(
                "Clearing DTCs requires explicit operator confirmation (confirmed=True)"
            )
        _require_open_tx_session(self.session, "clear DTCs")
        return self.session.clear_dtcs(timeout_s=timeout_s)


@dataclass(frozen=True)
class LtvField:
    """Single scalar learned/trim parameter shown in the LTV summary table."""

    label: str
    value: float
    unit: str = ""
    digits: int = 2


@dataclass(frozen=True)
class LtvBand:
    """One airflow/load range band of A/F Learning (e.g. Subaru A/B/C/D bands)."""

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
    """Optional RAM address layout for reading Subaru SSM2 A/F Learning & FLKC grids."""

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


class EcuToolsProvider:
    """ECU Identification, operator-confirmed ECU Reset / Learned Value Reset, and LTV reader."""

    def __init__(self, session: ProtocolSession | None = None) -> None:
        self.session = session

    @property
    def is_listen_only(self) -> bool:
        return _session_is_listen_only(self.session)

    def read_ecu_info(self, *, timeout_s: float = 1.0) -> EcuInfo:
        _require_open_tx_session(self.session, "read ECU info")
        return self.session.read_ecu_info(timeout_s=timeout_s)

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
                "ECU Reset / Learned Value Reset requires explicit operator confirmation (confirmed=True)"
            )
        _require_open_tx_session(self.session, "reset ECU")

        norm_mode = (mode or "learned").strip().lower()
        if norm_mode not in ("learned", "hard", "soft"):
            raise ValueError(f"unsupported ECU reset mode {mode!r}")

        if isinstance(self.session, SsmSession):
            self.session.clear_dtcs(timeout_s=timeout_s)
            return "SSM2 ECU Reset / Learned Values cleared (0xB8 0x000060 = 0x40)"

        if isinstance(self.session, UdsSession):
            if norm_mode == "hard":
                self.session.ecu_reset(0x01, timeout_s=timeout_s)
                return "UDS Hard Reset (0x11 0x01) completed"
            if norm_mode == "soft":
                self.session.ecu_reset(0x03, timeout_s=timeout_s)
                return "UDS Soft Reset (0x11 0x03) completed"
            self.session.clear_dtcs(timeout_s=timeout_s)
            return "UDS Clear Diagnostic / Learned Values (0x14) completed"

        if isinstance(self.session, Obd2Session):
            if norm_mode in ("hard", "soft"):
                raise ProtocolError(
                    "Standard SAE J1979 OBD-II only supports Mode 04 learned/DTC reset (mode='learned')"
                )
            self.session.clear_dtcs(timeout_s=timeout_s)
            return "OBD-II Mode 04 Learned Fuel Trim & DTC Reset completed"

        if norm_mode in ("hard", "soft"):
            raise ProtocolError(
                f"Protocol {self.session.protocol_id!r} does not support {norm_mode!r} ECU reset"
            )
        self.session.clear_dtcs(timeout_s=timeout_s)
        return f"{self.session.protocol_id} learned reset completed"

    def read_learning_table_values(
        self,
        *,
        ssm_profile: SsmLtvProfile | None = None,
        model: Any = None,
        timeout_s: float = 1.0,
    ) -> LearningTableSnapshot:
        """Read Learning Table Values (A/F trims & knock learning grid) from session or model."""
        if self.session is not None and (
            self.is_listen_only or not _session_is_open(self.session)
        ):
            if model is not None:
                return self.from_model(model)
            if not _session_is_open(self.session):
                raise ProtocolError("Cannot read Learning Table Values: protocol session is closed")
            raise ProtocolError(
                "Cannot read Learning Table Values while transport is in listen-only mode"
            )
        if isinstance(self.session, SsmSession):
            return self._read_ssm_ltv(self.session, ssm_profile=ssm_profile, timeout_s=timeout_s)
        if isinstance(self.session, UdsSession):
            return self._read_uds_ltv(self.session, timeout_s=timeout_s)
        if isinstance(self.session, Obd2Session):
            return self._read_obd2_ltv(self.session, timeout_s=timeout_s)
        if model is not None:
            return self.from_model(model)
        return LearningTableSnapshot(
            protocol_id="none",
            note="Connect a diagnostic protocol session (OBD-II, UDS, or plugin protocol) or live telemetry to view LTV",
        )

    def _read_ssm_ltv(
        self,
        session: SsmSession,
        *,
        ssm_profile: SsmLtvProfile | None = None,
        timeout_s: float = 1.0,
    ) -> LearningTableSnapshot:
        from nulz.protocols.logger_xml import (
            _STORAGE_WIDTHS,
            decode_logger_raw_bytes,
        )

        ecu_id = session.ecu_id
        summary: list[LtvField] = []
        af_bands: list[LtvBand] = []
        knock_grid: LtvGrid | None = None
        notes: list[str] = []

        with session._lock:
            if ssm_profile is not None:
                if ssm_profile.af_band_addresses:
                    addrs = [addr for _lbl, _rng, addr in ssm_profile.af_band_addresses]
                    raw = session.read_addresses(addrs, timeout_s=timeout_s)
                    for idx, (lbl, rng, _addr) in enumerate(ssm_profile.af_band_addresses):
                        val = float(raw[idx]) * ssm_profile.af_scale + ssm_profile.af_offset
                        if math.isfinite(val):
                            af_bands.append(LtvBand(band_label=lbl, range_label=rng, value=val, unit="%"))
                if (
                    ssm_profile.flkc_address is not None
                    and ssm_profile.flkc_rows > 0
                    and ssm_profile.flkc_cols > 0
                ):
                    st = (ssm_profile.flkc_storage_type or "int8").strip().lower()
                    if st != "float" and ssm_profile.flkc_signed is not None:
                        if ssm_profile.flkc_signed and st.startswith("uint"):
                            st = "int" + st[4:]
                        elif not ssm_profile.flkc_signed and st.startswith("int"):
                            st = "u" + st
                    if st not in _STORAGE_WIDTHS:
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
                    elem_bytes = _STORAGE_WIDTHS[st]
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
                            raw_v = decode_logger_raw_bytes(
                                chunk,
                                storage_type=st,
                                endian="big",
                            )
                            scaled = float(raw_v) * ssm_profile.flkc_scale
                            row_vals.append(scaled if math.isfinite(scaled) else math.nan)
                        matrix.append(tuple(row_vals))
                    x_bp = ssm_profile.flkc_x_breakpoints or tuple(float(i) for i in range(ssm_profile.flkc_cols))
                    y_bp = ssm_profile.flkc_y_breakpoints or tuple(float(i) for i in range(ssm_profile.flkc_rows))
                    knock_grid = LtvGrid(
                        title="Fine Learning Knock Correction (FLKC)",
                        unit="deg",
                        x_label="Engine Load",
                        y_label="Engine Speed (RPM)",
                        x_breakpoints=tuple(x_bp),
                        y_breakpoints=tuple(y_bp),
                        values=tuple(matrix),
                    )

            # Also include live-polled A/F trim & IAM parameters if defined in logger.xml.
            if session.logger_def is not None:
                avail = session.available_parameters()
                interesting = [
                    p for p in avail
                    if p.logparam in ("P3", "P4", "P5", "P6", "P10", "P17")
                    or any(tok in p.label.lower() for tok in ("learning", "correction", "iam", "knock", "trim"))
                ][:8]
                if interesting:
                    prev_sel = list(session._selected_keys)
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
                        if af_bands or knock_grid is not None:
                            notes.append(f"Optional live trim poll failed: {exc}")
                        else:
                            raise
                    finally:
                        session._selected_keys = prev_sel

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

    def _read_uds_ltv(self, session: UdsSession, *, timeout_s: float = 1.0) -> LearningTableSnapshot:
        avail = session.available_parameters()
        target_params = [
            p for p in avail
            if p.logparam in ("P2", "P3", "P4", "P5", "P6", "P8", "P10", "P17")
            or any(tok in p.label.lower() for tok in ("trim", "stft", "ltft", "alpha", "knock", "timing"))
        ]
        summary: list[LtvField] = []
        saw_ecu_reply = False
        first_timeout: ProtocolError | None = None
        consecutive_timeouts = 0
        with session._lock:
            specs_map = getattr(session, "_specs_by_key", {})
            for p in target_params:
                pair = specs_map.get(p.key)
                if pair is None:
                    continue
                sp = pair[0]
                try:
                    if sp.did is not None:
                        body = session.read_data_by_identifier([sp.did], timeout_s=timeout_s)
                        saw_ecu_reply = True
                        consecutive_timeouts = 0
                        if len(body) < 2 + sp.length or int.from_bytes(body[:2], "big") != sp.did:
                            continue
                        val = float(sp.decode(body[2 : 2 + sp.length]))
                    elif sp.ram_address is not None:
                        raw = session.read_memory_by_address(sp.ram_address, sp.length, timeout_s=timeout_s)
                        saw_ecu_reply = True
                        consecutive_timeouts = 0
                        val = float(sp.decode(raw))
                    else:
                        continue
                except NegativeResponseError:
                    saw_ecu_reply = True
                    consecutive_timeouts = 0
                    continue
                except ProtocolError as exc:
                    if (
                        _session_is_listen_only(session)
                        or not _session_is_open(session)
                        or not isinstance(exc.__cause__, IsoTpTimeoutError)
                    ):
                        raise
                    if first_timeout is None:
                        first_timeout = exc
                    consecutive_timeouts += 1
                    if (not saw_ecu_reply and consecutive_timeouts >= 2) or (
                        saw_ecu_reply and consecutive_timeouts >= 3
                    ):
                        break
                    continue
                if math.isfinite(val):
                    summary.append(LtvField(label=p.label, value=val, unit=p.unit, digits=p.digits))
            if not saw_ecu_reply and first_timeout is not None:
                raise first_timeout
        return LearningTableSnapshot(
            protocol_id=session.protocol_id,
            summary_fields=tuple(summary),
            af_bands=(),
            note="" if summary else "No fuel-trim or knock DIDs available on this UDS session",
        )

    def _read_obd2_ltv(self, session: Obd2Session, *, timeout_s: float = 1.0) -> LearningTableSnapshot:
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
        summary: list[LtvField] = []
        saw_ecu_reply = False
        first_timeout: ProtocolError | None = None
        consecutive_timeouts = 0
        with session._lock:
            params_map = getattr(session, "_params_by_key", {})
            for k in keys:
                pair = params_map.get(k)
                if pair is None:
                    continue
                sp, p = pair
                try:
                    val = float(session.read_pid(sp.pid, timeout_s=timeout_s))
                    saw_ecu_reply = True
                    consecutive_timeouts = 0
                except NegativeResponseError:
                    saw_ecu_reply = True
                    consecutive_timeouts = 0
                    continue
                except ProtocolError as exc:
                    if (
                        _session_is_listen_only(session)
                        or not _session_is_open(session)
                        or not isinstance(exc.__cause__, IsoTpTimeoutError)
                    ):
                        raise
                    if first_timeout is None:
                        first_timeout = exc
                    consecutive_timeouts += 1
                    if (not saw_ecu_reply and consecutive_timeouts >= 2) or (
                        saw_ecu_reply and consecutive_timeouts >= 3
                    ):
                        break
                    continue
                if math.isfinite(val):
                    summary.append(LtvField(label=p.label, value=val, unit=p.unit, digits=p.digits))
            if not saw_ecu_reply and first_timeout is not None:
                raise first_timeout
        return LearningTableSnapshot(
            protocol_id=session.protocol_id,
            summary_fields=tuple(summary),
            af_bands=(),
            note="" if summary else "ECU returned no OBD-II trim parameters",
        )

    @staticmethod
    def from_model(model: Any) -> LearningTableSnapshot:
        """Build an LTV summary snapshot from live or replayed ``DashboardModel`` state."""
        nums = model.numeric_values() if hasattr(model, "numeric_values") else {}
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
        for key, label, unit, digits in candidates:
            val = nums.get(key)
            if val is not None and math.isfinite(val):
                summary.append(LtvField(label=label, value=float(val), unit=unit, digits=digits))
        return LearningTableSnapshot(
            protocol_id="live_model",
            summary_fields=tuple(summary),
            af_bands=(),
            note="Read from active live/replay telemetry model" if summary else "No learned trim values in telemetry",
        )
