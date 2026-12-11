"""Protocol-agnostic DiagnosticsProvider (DTC Manager, Freeze Frame) and ECU Tools / LTV.

Provides:
- ``DtcDescriptionCatalog``: self-contained SAE J2012 / Nissan / Subaru DTC lookup
  augmented with optional RomRaider ``logger.xml`` and loaded ROM DTC descriptions.
- ``DiagnosticsProvider``: unified read DTC, read Freeze Frame, and operator-confirmed
  Clear DTC facade across OBD-II, UDS / Nissan NCS, and Subaru SSM2 sessions.
- ``EcuToolsProvider``: ECU identification, operator-confirmed ECU Reset / Learned
  Value Reset, and Learning Table Values (LTV) grid & trim snapshot reader.
"""

from __future__ import annotations

from dataclasses import dataclass, field
import math
from typing import Any, Mapping, Sequence

from tools.can_dashboard.protocols.base import (
    DtcEntry,
    EcuInfo,
    NegativeResponseError,
    ProtocolError,
    ProtocolSession,
)
from tools.can_dashboard.protocols.logger_xml import LoggerXmlDefinition
from tools.can_dashboard.protocols.obd2 import Obd2Session
from tools.can_dashboard.protocols.ssm import SsmSession
from tools.can_dashboard.protocols.uds import (
    NISSAN_WORK_SUPPORT_APPLY,
    NISSAN_WORK_SUPPORT_FINISH,
    UdsSession,
)


class ConfirmationRequiredError(ProtocolError):
    """Raised when a state-mutating ECU action is invoked without operator confirmation."""


# Curated SAE J2012 + common Nissan VQ HR / Subaru DTC descriptions (self-contained).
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
    "P1078": "Exhaust Valve Timing Control Position Sensor Bank 1",
    "P1084": "Exhaust Valve Timing Control Position Sensor Bank 2",
    "P1148": "Closed Loop Control Function Bank 1",
    "P1168": "Closed Loop Control Function Bank 2",
    "P1212": "TCS/CAN Communication Line",
    "P1610": "NATS Lock Mode",
    "P1614": "NATS Chain of IMMU-Key",
    "U0100": "Lost Communication With ECM/PCM",
    "U0101": "Lost Communication With TCM",
    "U1000": "CAN Communication Circuit",
    "U1001": "CAN Communication Circuit",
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
    """Human-readable DTC description lookup combining built-in, logger.xml, and ROM tables."""

    def __init__(
        self,
        *,
        extra: Mapping[str, str] | None = None,
        logger_def: LoggerXmlDefinition | None = None,
        rom_session: Any = None,
    ) -> None:
        self._table: dict[str, str] = dict(BUILTIN_DTC_DESCRIPTIONS)
        if logger_def is not None:
            for dtc in logger_def.dtcodes:
                code = dtc.dtc_code.strip().upper()
                desc = dtc.description.strip() or dtc.name.strip()
                if code and desc:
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
        if extra:
            for k, v in extra.items():
                code = str(k).strip().upper()
                if code and str(v).strip():
                    self._table[code] = str(v).strip()

    def describe(self, code: str, fallback: str = "") -> str:
        """Return a human-readable description for a J2012 or UDS ``P0300-12`` DTC."""
        norm = (code or "").strip().upper()
        if not norm:
            return fallback
        if norm in self._table:
            return self._table[norm]
        base = norm.split("-", 1)[0]
        if base in self._table:
            ftb = norm.split("-", 1)[1] if "-" in norm else ""
            return f"{self._table[base]} (FTB 0x{ftb})" if ftb else self._table[base]
        if fallback.strip():
            return fallback.strip()
        if len(base) == 5 and base[0] in _SYSTEM_PREFIX:
            sys_name = _SYSTEM_PREFIX[base[0]]
            scope = "SAE Standard" if base[1] in ("0", "2") else "Manufacturer Specific"
            if base[0] == "P" and base[2] in _POWERTRAIN_SUBSYSTEM:
                return f"{sys_name} ({scope}) - {_POWERTRAIN_SUBSYSTEM[base[2]]}"
            return f"{sys_name} ({scope})"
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
        return bool(getattr(self.session.connection.config, "listen_only", False))

    def read_dtcs(
        self,
        *,
        include_pending: bool = True,
        include_permanent: bool = False,
        timeout_s: float = 1.0,
    ) -> list[DtcEntry]:
        """Read DTCs from the active session and enrich each entry with descriptions."""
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
        frame_number: int = 0,
        timeout_s: float = 1.0,
    ) -> FreezeFrameSnapshot:
        """Read Freeze Frame data for supported protocols (OBD-II Mode 02 / UDS 0x19 0x04 / KWP 0x12)."""
        if isinstance(self.session, Obd2Session):
            ff_dtc, data = self.session.read_freeze_frame(
                frame_number=frame_number,
                timeout_s=timeout_s,
            )
            fields = tuple(
                FreezeFrameField(name=k, value=val, unit=unit)
                for k, (val, unit) in data.items()
            )
            return FreezeFrameSnapshot(
                protocol_id=self.protocol_id,
                dtc_code=ff_dtc or (dtc_entry.code if dtc_entry is not None else None),
                fields=fields,
                note="" if (fields or ff_dtc) else "No OBD-II Mode 02 freeze frame stored",
            )
        if isinstance(self.session, UdsSession):
            if dtc_entry is None:
                return FreezeFrameSnapshot(
                    protocol_id=self.protocol_id,
                    note="Select a DTC row to query UDS / KWP freeze frame data",
                )
            try:
                raw = self.session.read_dtc_freeze_frame(
                    dtc_entry.raw_code,
                    record_number=0xFF if frame_number == 0 else frame_number,
                    timeout_s=timeout_s,
                )
            except NegativeResponseError as exc:
                return FreezeFrameSnapshot(
                    protocol_id=self.protocol_id,
                    dtc_code=dtc_entry.code,
                    note=f"ECU returned NRC 0x{exc.nrc:02X} ({exc.nrc_name}) for freeze frame",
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
        if not confirmed:
            raise ConfirmationRequiredError(
                "Clearing DTCs requires explicit operator confirmation (confirmed=True)"
            )
        if self.is_listen_only:
            raise ProtocolError("Cannot clear DTCs while transport is in listen-only mode")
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
    flkc_signed: bool = True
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
        if self.session is None:
            return True
        return bool(getattr(self.session.connection.config, "listen_only", False))

    def read_ecu_info(self, *, timeout_s: float = 1.0) -> EcuInfo:
        if self.session is None:
            raise ProtocolError("No active diagnostic protocol session")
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
          OBD-II Mode 04, UDS 0x14 + soft reset, Nissan NCS Work Support / 0x14).
        - ``"hard"``: UDS 0x11 0x01 Hard Reset (or SSM 0xB8 reset).
        - ``"soft"``: UDS 0x11 0x03 Soft Reset (or SSM 0xB8 reset).
        """
        if not confirmed:
            raise ConfirmationRequiredError(
                "ECU Reset / Learned Value Reset requires explicit operator confirmation (confirmed=True)"
            )
        if self.session is None:
            raise ProtocolError("No active diagnostic protocol session")
        if self.is_listen_only:
            raise ProtocolError("Cannot reset ECU while transport is in listen-only mode")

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
            # Learned value reset: Nissan NCS uses Work Support 0x3B (or falls back to 0x14).
            if self.session.profile == "nissan_ncs":
                try:
                    self.session.nissan_work_support(NISSAN_WORK_SUPPORT_APPLY, timeout_s=timeout_s)
                    self.session.nissan_work_support(NISSAN_WORK_SUPPORT_FINISH, timeout_s=timeout_s)
                    return "Nissan NCS Self-Learning Reset (0x3B) completed"
                except NegativeResponseError:
                    self.session.clear_dtcs(timeout_s=timeout_s)
                    return "Nissan NCS Clear Diagnostics / Learned Reset (0x14) completed"
            self.session.clear_dtcs(timeout_s=timeout_s)
            return "UDS Clear Diagnostic / Learned Values (0x14) completed"

        if isinstance(self.session, Obd2Session):
            if norm_mode in ("hard", "soft"):
                raise ProtocolError(
                    "Standard SAE J1979 OBD-II only supports Mode 04 learned/DTC reset (mode='learned')"
                )
            self.session.clear_dtcs(timeout_s=timeout_s)
            return "OBD-II Mode 04 Learned Fuel Trim & DTC Reset completed"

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
            note="Connect a diagnostic protocol session (OBD-II, UDS/NCS, SSM2) or live telemetry to view LTV",
        )

    def _read_ssm_ltv(
        self,
        session: SsmSession,
        *,
        ssm_profile: SsmLtvProfile | None = None,
        timeout_s: float = 1.0,
    ) -> LearningTableSnapshot:
        ecu_id = session.ecu_id
        summary: list[LtvField] = []
        af_bands: list[LtvBand] = []
        knock_grid: LtvGrid | None = None

        if ssm_profile is not None:
            if ssm_profile.af_band_addresses:
                addrs = [addr for _lbl, _rng, addr in ssm_profile.af_band_addresses]
                raw = session.read_addresses(addrs, timeout_s=timeout_s)
                for idx, (lbl, rng, _addr) in enumerate(ssm_profile.af_band_addresses):
                    val = float(raw[idx]) * ssm_profile.af_scale + ssm_profile.af_offset
                    af_bands.append(LtvBand(band_label=lbl, range_label=rng, value=val, unit="%"))
            if (
                ssm_profile.flkc_address is not None
                and ssm_profile.flkc_rows > 0
                and ssm_profile.flkc_cols > 0
            ):
                elem_bytes = 4 if ssm_profile.flkc_storage_type == "float" else (
                    2 if "16" in ssm_profile.flkc_storage_type else 1
                )
                total_cells = ssm_profile.flkc_rows * ssm_profile.flkc_cols
                raw_block = session.read_block(
                    ssm_profile.flkc_address,
                    total_cells * elem_bytes,
                    timeout_s=timeout_s,
                )
                from tools.can_dashboard.protocols.logger_xml import decode_logger_raw_bytes

                matrix: list[tuple[float, ...]] = []
                for r in range(ssm_profile.flkc_rows):
                    row_vals: list[float] = []
                    for c in range(ssm_profile.flkc_cols):
                        off = (r * ssm_profile.flkc_cols + c) * elem_bytes
                        chunk = raw_block[off : off + elem_bytes]
                        raw_v = decode_logger_raw_bytes(
                            chunk,
                            storage_type=ssm_profile.flkc_storage_type,
                            endian="big",
                        )
                        row_vals.append(raw_v * ssm_profile.flkc_scale)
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
                        if p.key in sample.values:
                            summary.append(
                                LtvField(label=p.label, value=sample.values[p.key], unit=p.unit, digits=p.digits)
                            )
                finally:
                    session.select_parameters(prev_sel)

        return LearningTableSnapshot(
            protocol_id=session.protocol_id,
            ecu_id=ecu_id,
            summary_fields=tuple(summary),
            af_bands=tuple(af_bands),
            knock_grid=knock_grid,
            note="" if (summary or af_bands or knock_grid) else "No LTV parameters configured for this SSM2 ECU",
        )

    def _read_uds_ltv(self, session: UdsSession, *, timeout_s: float = 1.0) -> LearningTableSnapshot:
        avail = session.available_parameters()
        target_keys = [
            p for p in avail
            if p.logparam in ("P2", "P3", "P4", "P5", "P6", "P8", "P10", "P17")
            or any(tok in p.label.lower() for tok in ("trim", "stft", "ltft", "alpha", "knock", "timing"))
        ]
        summary: list[LtvField] = []
        af_bands: list[LtvBand] = []
        if target_keys:
            prev_sel = list(session._selected_keys)
            try:
                session.select_parameters([p.key for p in target_keys])
                sample = session.poll_once(timeout_s=timeout_s)
                for p in target_keys:
                    if p.key not in sample.values:
                        continue
                    v = sample.values[p.key]
                    summary.append(LtvField(label=p.label, value=v, unit=p.unit, digits=p.digits))
                    if p.logparam in ("P3", "P4", "P5", "P6"):
                        af_bands.append(
                            LtvBand(band_label=p.logparam, range_label=p.label, value=v, unit=p.unit or "%")
                        )
            finally:
                session.select_parameters(prev_sel)
        return LearningTableSnapshot(
            protocol_id=session.protocol_id,
            summary_fields=tuple(summary),
            af_bands=tuple(af_bands),
            note="" if summary else "No fuel-trim or knock DIDs available on this UDS/NCS session",
        )

    def _read_obd2_ltv(self, session: Obd2Session, *, timeout_s: float = 1.0) -> LearningTableSnapshot:
        want = [
            "obd:stft_b1",
            "obd:ltft_b1",
            "obd:stft_b2",
            "obd:ltft_b2",
            "obd:timing",
            "obd:ect",
            "obd:iat",
            "obd:calc_load",
        ]
        avail = {p.key: p for p in session.available_parameters()}
        keys = [k for k in want if k in avail]
        summary: list[LtvField] = []
        af_bands: list[LtvBand] = []
        if keys:
            prev_sel = list(session._selected_keys)
            try:
                session.select_parameters(keys)
                sample = session.poll_once(timeout_s=timeout_s)
                for k in keys:
                    if k not in sample.values:
                        continue
                    p = avail[k]
                    v = sample.values[k]
                    summary.append(LtvField(label=p.label, value=v, unit=p.unit, digits=p.digits))
                    if k in ("obd:stft_b1", "obd:ltft_b1", "obd:stft_b2", "obd:ltft_b2"):
                        af_bands.append(
                            LtvBand(band_label=p.logparam or k, range_label=p.label, value=v, unit="%")
                        )
            finally:
                session.select_parameters(prev_sel)
        return LearningTableSnapshot(
            protocol_id=session.protocol_id,
            summary_fields=tuple(summary),
            af_bands=tuple(af_bands),
            note="" if summary else "ECU returned no OBD-II trim parameters",
        )

    @staticmethod
    def from_model(model: Any) -> LearningTableSnapshot:
        """Build an LTV summary snapshot from live or replayed ``DashboardModel`` state."""
        nums = model.numeric_values() if hasattr(model, "numeric_values") else {}
        candidates: tuple[tuple[str, str, str, int], ...] = (
            ("stft_b1", "Short Term Fuel Trim B1", "%", 2),
            ("ltft_b1", "Long Term Fuel Trim B1", "%", 2),
            ("stft_b2", "Short Term Fuel Trim B2", "%", 2),
            ("ltft_b2", "Long Term Fuel Trim B2", "%", 2),
            ("total_fuel_trim_b1_pct", "Total Fuel Trim B1", "%", 2),
            ("total_fuel_trim_b2_pct", "Total Fuel Trim B2", "%", 2),
            ("ignition_timing", "Ignition Timing", "deg", 1),
            ("knock_timing_state", "Knock Timing State", "deg", 1),
            ("coolant", "Coolant Temperature", "degC", 1),
            ("iat", "Intake Air Temperature", "degC", 1),
        )
        summary: list[LtvField] = []
        af_bands: list[LtvBand] = []
        for key, label, unit, digits in candidates:
            val = nums.get(key)
            if val is not None and math.isfinite(val):
                summary.append(LtvField(label=label, value=float(val), unit=unit, digits=digits))
                if key in ("stft_b1", "ltft_b1", "stft_b2", "ltft_b2"):
                    af_bands.append(LtvBand(band_label=key.upper(), range_label=label, value=float(val), unit=unit))
        return LearningTableSnapshot(
            protocol_id="live_model",
            summary_fields=tuple(summary),
            af_bands=tuple(af_bands),
            note="Read from active live/replay telemetry model" if summary else "No learned trim values in telemetry",
        )
