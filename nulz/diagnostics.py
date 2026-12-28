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

from collections.abc import Mapping, Sequence
from typing import TYPE_CHECKING

from nulz_studio_sdk.diagnostics import (
    DiagnosticsProviderProtocol,
    DiagnosticTargetSpec,
    FreezeFrameField,
    FreezeFrameSnapshot,
)

from nulz._diagnostics_ltv import (
    ConfirmationRequiredError,
    EcuToolsProvider,
    LearningTableSnapshot,
    LtvBand,
    LtvField,
    LtvGrid,
    SsmLtvProfile,
    _require_open_tx_session,
    _session_is_listen_only,
    _session_is_open,
)
from nulz.model import DEFAULT_BITRATE, is_valid_live_can_bitrate
from nulz.protocols.base import (
    DtcEntry,
    NegativeResponseError,
    ProtocolSession,
    decode_j2012_dtc,
)
from nulz.protocols.obd2 import Obd2Session
from nulz.protocols.uds import UdsSession
from nulz.transport.base import TransportConfig
from nulz.transport.isotp import IsoTpTimeoutError

if TYPE_CHECKING:
    from nulz_studio_sdk.api_providers import DiagnosticsRegistry

    from nulz.protocols.logger_xml import LoggerXmlDefinition

__all__ = [
    "BUILTIN_DTC_DESCRIPTIONS",
    "BUILTIN_OBD2_TARGET",
    "ConfirmationRequiredError",
    "DiagnosticTargetSpec",
    "DiagnosticsProvider",
    "DtcDescriptionCatalog",
    "EcuToolsProvider",
    "FreezeFrameField",
    "FreezeFrameSnapshot",
    "LearningTableSnapshot",
    "LtvBand",
    "LtvField",
    "LtvGrid",
    "SsmLtvProfile",
    "_require_open_tx_session",
    "_session_is_listen_only",
    "_session_is_open",
    "format_diagnostic_error",
    "format_target_tooltip",
]


BUILTIN_OBD2_TARGET = DiagnosticTargetSpec(
    target_id="core.obd2.standard",
    name="OBD-II Standard (Engine)",
    protocol_id="obd2",
    transport_hint="can",
    protocol_options={"tx_id": 0x7E0, "rx_id": 0x7E8},
    supports_clear=True,
    supports_freeze_frame=True,
    supports_live_polling=True,
    description="Generic SAE J1979 OBD-II engine diagnostics",
    order=10,
)


_NRC_USER_REASONS: Mapping[int, str] = {
    0x11: "operation is not supported by this module",
    0x12: "option is not supported by this module",
    0x13: "request was rejected (invalid format or length)",
    0x21: "module is busy - wait a moment and try again",
    0x22: "conditions not met (check ignition ON, engine OFF, immobilizer/session state)",
    0x23: "routine is not complete yet - wait and retry",
    0x24: "request sequence error",
    0x31: "requested parameter or group is out of range",
    0x33: "security access required",
    0x78: "module timed out while processing the request",
    0x7E: "operation is not allowed in the current diagnostic session",
    0x7F: "service is not allowed in the current diagnostic session",
}


def _parse_int_opt(value: object) -> int:
    if isinstance(value, str):
        return int(value, 0)
    if isinstance(value, int) and not isinstance(value, bool):
        return value
    raise ValueError(f"expected int or hex string, got {type(value).__name__}")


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
            tx = _parse_int_opt(opts["tx_id"])
            rx = _parse_int_opt(opts["rx_id"])
            addr_bits.append(f"0x{tx:X}/0x{rx:X}")
        except (TypeError, ValueError):
            pass
    elif "target_addr" in opts:
        try:
            ta = _parse_int_opt(opts["target_addr"])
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
    """Return ``(user_message, technical_detail)`` without raw protocol noise in primary text."""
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
            msg = (
                f"{action} failed{scope}: no response from module "
                "(check ignition, wiring, and adapter)."
            )
            return msg, tech or str(cur).strip()
        cur = cur.__cause__ if cur.__cause__ is not None else cur.__context__
    return f"{action} failed{scope}: {tech}", tech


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
    """Human-readable DTC lookup combining built-in, plugin, logger.xml, and ROM tables."""

    def __init__(
        self,
        *,
        extra: Mapping[str, str] | None = None,
        logger_def: LoggerXmlDefinition | None = None,
        rom_session: object = None,
        providers: Sequence[object] | None = None,
    ) -> None:
        self._table: dict[str, str] = dict(BUILTIN_DTC_DESCRIPTIONS)
        self._target_overrides: dict[str, dict[str, str]] = {}
        self._target_providers: list[object] = []
        self._provider_target_cache: dict[str, dict[str, str]] = {}
        if logger_def is not None:
            self._load_logger_def(logger_def)
        if rom_session is not None:
            self._load_rom_session(rom_session)
        if providers is not None:
            for provider in providers:
                self.merge(provider)
        if extra is not None:
            self.register_many(extra)

    def _load_logger_def(self, logger_def: LoggerXmlDefinition) -> None:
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

    def _load_rom_session(self, rom_session: object) -> None:
        definition = getattr(rom_session, "definition", None)
        tables = getattr(definition, "tables", None)
        if not isinstance(tables, Sequence):
            return
        for tbl in tables:
            raw_name = getattr(tbl, "name", "")
            name = str(raw_name or "").strip()
            first = name.split(" ", 1)[0].strip().upper()
            if (
                len(first) == 5
                and first[0] in _SYSTEM_PREFIX
                and all(c in "0123456789ABCDEF" for c in first[1:])
            ):
                rest = name[5:].strip(" -:")
                if rest and first not in self._table:
                    self._table[first] = rest

    def _resolve_provider_target_table(self, target_id: str) -> Mapping[str, str]:
        tid_raw = str(target_id or "").strip()
        tid_key = tid_raw.lower()
        if not tid_key:
            return dict[str, str]()
        cached = self._provider_target_cache.get(tid_key)
        if cached is not None:
            return cached
        merged: dict[str, str] = {}
        for provider in self._target_providers:
            fn = getattr(provider, "dtc_descriptions_for_target", None)
            if not callable(fn):
                continue
            mapping = fn(tid_raw)
            if (not mapping) and tid_raw != tid_key:
                mapping = fn(tid_key)
            if isinstance(mapping, Mapping):
                for code, text in mapping.items():
                    norm = str(code or "").strip().upper()
                    desc = str(text or "").strip()
                    if norm and desc:
                        merged[norm] = desc
        self._provider_target_cache[tid_key] = merged
        return merged

    def descriptions(self, *, target_id: str | None = None) -> Mapping[str, str]:
        """Return a read-only view of registered DTC descriptions (optionally target-scoped)."""
        out = dict(self._table)
        if target_id is not None and target_id.strip():
            tid_key = target_id.strip().lower()
            out.update(self._resolve_provider_target_table(target_id))
            out.update(self._target_overrides.get(tid_key, {}))
        return out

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

    def register_for_target(self, target_id: str, code: str, description: str) -> None:
        """Register or override one target-scoped DTC description."""
        tid_key = str(target_id or "").strip().lower()
        norm = str(code or "").strip().upper()
        text = str(description or "").strip()
        if tid_key and norm and text:
            self._target_overrides.setdefault(tid_key, {})[norm] = text

    def register_many_for_target(
        self,
        target_id: str,
        descriptions: Mapping[str, str],
    ) -> None:
        """Register multiple target-scoped DTC descriptions for ``target_id``."""
        for code, text in descriptions.items():
            self.register_for_target(target_id, code, text)

    def _add_target_provider(self, provider: object) -> None:
        if (
            callable(getattr(provider, "dtc_descriptions_for_target", None))
            and provider not in self._target_providers
        ):
            self._target_providers.append(provider)
            self._provider_target_cache.clear()

    def target_overrides(self) -> Mapping[str, Mapping[str, str]]:
        """Return a shallow snapshot of explicit per-target DTC override tables."""
        return {tid: dict(tbl) for tid, tbl in self._target_overrides.items()}

    def target_providers(self) -> tuple[object, ...]:
        """Return providers attached to this catalog for target-scoped DTC lookup."""
        return tuple(self._target_providers)

    def _merge_callable_map(self, source: object, attr: str) -> bool:
        fn = getattr(source, attr, None)
        if not callable(fn):
            return False
        mapping = fn()
        if isinstance(mapping, Mapping):
            self.register_many(mapping)
        return True

    def _merge_catalog(self, other: DtcDescriptionCatalog) -> None:
        self.register_many(other.descriptions())
        for prov in other.target_providers():
            self._add_target_provider(prov)
        for tid, tbl in other.target_overrides().items():
            self.register_many_for_target(tid, tbl)

    def merge(self, source: object) -> None:
        """Merge another ``DtcDescriptionCatalog``, mapping, or ``DiagnosticsExtensionProvider``."""
        if source is None:
            return
        if isinstance(source, DtcDescriptionCatalog):
            self._merge_catalog(source)
            return
        if isinstance(source, Mapping):
            self.register_many(source)
            return
        providers_fn = getattr(source, "providers", None)
        if callable(providers_fn):
            provs = providers_fn()
            if isinstance(provs, Sequence):
                for prov in provs:
                    self.merge(prov)
                return
        if self._merge_callable_map(source, "merged_dtc_descriptions"):
            return
        self._merge_callable_map(source, "dtc_descriptions")
        self._add_target_provider(source)

    @staticmethod
    def _fallback_j2012_description(base: str, ftb_suffix: str) -> str:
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

    def _lookup_target(
        self,
        target_id: str,
        norm: str,
        base: str,
        ftb_suffix: str,
    ) -> str | None:
        tid_key = str(target_id).strip().lower()
        if not tid_key:
            return None
        overrides = self._target_overrides.get(tid_key, {})
        prov_map = self._resolve_provider_target_table(target_id)
        for table in (overrides, prov_map):
            if norm in table:
                return table[norm]
            if base in table:
                return f"{table[base]}{ftb_suffix}"
        return None

    def describe(
        self,
        code: str,
        fallback: str = "",
        *,
        target_id: str | None = None,
    ) -> str:
        """Return a human-readable description for a J2012 or UDS ``P0300-12`` DTC."""
        norm = (code or "").strip().upper()
        if not norm:
            return fallback
        base, sep, raw_ftb = norm.partition("-")
        valid_ftb = sep and len(raw_ftb) == 2 and all(c in "0123456789ABCDEF" for c in raw_ftb)
        ftb_suffix = f" (FTB 0x{raw_ftb})" if valid_ftb else ""
        if target_id is not None and target_id.strip():
            scoped = self._lookup_target(target_id, norm, base, ftb_suffix)
            if scoped is not None:
                return scoped
        if norm in self._table:
            return self._table[norm]
        if base in self._table:
            return f"{self._table[base]}{ftb_suffix}"
        if fallback.strip():
            return f"{fallback.strip()}{ftb_suffix}"
        return self._fallback_j2012_description(base, ftb_suffix)


class DiagnosticsProvider:
    """Protocol-agnostic DTC read, Freeze Frame read, and operator-confirmed Clear DTC."""

    def __init__(
        self,
        session: ProtocolSession,
        *,
        catalog: DtcDescriptionCatalog | None = None,
        target_id: str | None = None,
        delegate: DiagnosticsProviderProtocol | None = None,
    ) -> None:
        self.session = session
        self.catalog = catalog or DtcDescriptionCatalog(
            logger_def=getattr(session, "logger_def", None)
        )
        self.target_id = target_id.strip() if target_id is not None and target_id.strip() else None
        self._delegate = delegate

    @classmethod
    def for_session(
        cls,
        session: ProtocolSession,
        *,
        catalog: DtcDescriptionCatalog | None = None,
        target_id: str | None = None,
        diagnostics_registry: DiagnosticsRegistry | None = None,
    ) -> DiagnosticsProvider:
        """Build a ``DiagnosticsProvider``, honoring plugin ``create_provider(session)`` hooks."""
        delegate = (
            diagnostics_registry.create_provider(session)
            if diagnostics_registry is not None
            else None
        )
        return cls(
            session,
            catalog=catalog,
            target_id=target_id,
            delegate=delegate,
        )

    @property
    def protocol_id(self) -> str:
        if self._delegate is not None:
            proto = str(getattr(self._delegate, "protocol_id", "") or "").strip()
            if proto:
                return proto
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
        if self._delegate is not None:
            raw_list = self._delegate.read_dtcs(
                include_pending=include_pending,
                include_permanent=include_permanent,
                timeout_s=timeout_s,
            )
        elif isinstance(self.session, Obd2Session):
            raw_list = self.session.read_dtcs(
                timeout_s=timeout_s,
                include_pending=include_pending,
                include_permanent=include_permanent,
            )
        else:
            raw_list = self.session.read_dtcs(timeout_s=timeout_s)
        enriched: list[DtcEntry] = []
        for entry in raw_list:
            desc = self.catalog.describe(
                entry.code,
                fallback=entry.description,
                target_id=self.target_id,
            )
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
        delegate_ff = (
            getattr(self._delegate, "read_freeze_frame", None)
            if self._delegate is not None
            else None
        )
        if callable(delegate_ff):
            result = delegate_ff(
                dtc_entry=dtc_entry,
                frame_number=frame_number,
                timeout_s=timeout_s,
            )
            if isinstance(result, FreezeFrameSnapshot):
                return result
        if isinstance(self.session, Obd2Session):
            eff_frame = 0 if frame_number is None else int(frame_number)
            ff_dtc, data = self.session.read_freeze_frame(
                frame_number=eff_frame,
                timeout_s=timeout_s,
            )
            fields = tuple(
                FreezeFrameField(name=k, value=val, unit=unit) for k, (val, unit) in data.items()
            )
            has_ff = bool(fields) or bool(ff_dtc)
            return FreezeFrameSnapshot(
                protocol_id=self.protocol_id,
                dtc_code=ff_dtc,
                fields=fields,
                note="" if has_ff else "No OBD-II Mode 02 freeze frame stored",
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
            raw_hex = raw.hex(" ").upper()
            return FreezeFrameSnapshot(
                protocol_id=self.protocol_id,
                dtc_code=dtc_entry.code,
                fields=(FreezeFrameField(name="Raw snapshot payload", value=raw_hex),),
                raw_hex=raw_hex,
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
        if self._delegate is not None:
            return bool(self._delegate.clear_dtcs(confirmed=True, timeout_s=timeout_s))
        return self.session.clear_dtcs(timeout_s=timeout_s)


def _opt_int_value(options: Mapping[str, object] | None, key: str) -> int:
    if options is None or not options:
        return -1
    raw = options.get(key)
    if isinstance(raw, bool) or raw is None:
        return -1
    if isinstance(raw, int):
        return raw
    try:
        return int(str(raw), 0)
    except ValueError:
        return -1


def build_target_transport_config(  # noqa: PLR0913
    target: DiagnosticTargetSpec,
    *,
    provider_id: str,
    interface: str,
    channel: str,
    bitrate: int,
    reset_channel: bool = False,
    transport_options: Mapping[str, object] | None = None,
) -> TransportConfig:
    """Build an active-TX ``TransportConfig`` tailored to ``target`` (CAN/ISO-TP/K-Line)."""
    hint = (target.transport_hint or "").strip().lower()
    eff_iface = str(interface or "").strip().lower()
    eff_bitrate = int(bitrate or 0)
    options: dict[str, object] = dict(transport_options or {})
    if hint == "kline":
        if provider_id in {"j2534", "sm2"} and eff_iface not in {"iso14230", "iso9141"}:
            eff_iface = "iso14230"
        elif provider_id == "serial-kline" and not eff_iface:
            eff_iface = "kline"
        if eff_bitrate <= 0 or is_valid_live_can_bitrate(eff_bitrate):
            eff_bitrate = 10_400
        protocol = eff_iface if eff_iface in {"iso14230", "iso9141"} else "kline"
    elif hint == "can":
        if provider_id in {"j2534", "sm2"} and eff_iface in {"iso14230", "iso9141"}:
            eff_iface = "can"
        if not is_valid_live_can_bitrate(eff_bitrate):
            eff_bitrate = DEFAULT_BITRATE
        protocol = (
            "iso15765" if (provider_id in {"j2534", "sm2"} and eff_iface == "iso15765") else "can"
        )
        if protocol == "iso15765":
            tx_id = _opt_int_value(target.protocol_options, "tx_id")
            rx_id = _opt_int_value(target.protocol_options, "rx_id")
            if tx_id >= 0 and rx_id >= 0:
                options["isotp_tx_id"] = tx_id
                options["isotp_rx_id"] = rx_id
    else:
        protocol = eff_iface or "can"

    return TransportConfig(
        provider_id=provider_id,
        interface=eff_iface,
        channel=channel,
        bitrate=eff_bitrate,
        listen_only=False,
        reset_channel=reset_channel,
        protocol=protocol,
        options=options,
    )
