"""RomRaider ``logger_*.xml`` definition provider (``RomRaiderLoggerXmlProvider``).

Parses standard RomRaider Logger XML files (e.g. ``logger_STD_EN_v*.xml``,
``logger_METRIC_EN_v*.xml``) safely (rejecting ``<!DOCTYPE`` / ``<!ENTITY``)
and exposes:
- Standard ECU parameters (``P*``) with byte addresses, bitmask capability index
  (``ecubyteindex`` / ``ecubit``), and multi-unit ``<conversion>`` lists
- Extended RAM parameters (``E*``) matched by active ECU ID (including comma-
  separated ``<ecu id="...,...">`` lists and ``uint*``/``int*``/``float`` storage)
- Binary switches (``S*``) with byte address, bit index, and capability bitmask
- Subaru SSM DTC definitions (``<dtcodes><dtcode .../>``) with ``tmpaddr``,
  ``memaddr``, and ``bit`` positions
- Multi-unit Metric/Imperial conversion selection and direct ``logparam`` IDs
  mapping straight into ``ChannelCatalog`` and ``RomLiveTracker``
"""

from __future__ import annotations

from dataclasses import dataclass, field
import math
from pathlib import Path
import re
import struct
from typing import Iterable, Mapping, Sequence
import xml.etree.ElementTree as ET
from xml.parsers import expat

from tools.can_dashboard.protocols.base import (
    ConversionSpec,
    ProtocolParameter,
)
from tools.can_dashboard.rom.defs import (
    MAX_DEF_FILE_BYTES,
    eval_scaling_expr,
    normalize_endian,
    normalize_storage_type,
    safe_read_file_bytes,
)
from tools.can_dashboard import units as unit_conv


_FORMAT_DECIMALS_RE = re.compile(r"\.([0#]+)")


def _strip_ns(tag: str) -> str:
    if "}" in tag:
        return tag.rsplit("}", 1)[1].lower()
    return tag.lower()


def _parse_hex_or_int(raw: str | None) -> int | None:
    if raw is None:
        return None
    text = raw.strip()
    if not text:
        return None
    if text.lower().startswith("0x"):
        return int(text, 16)
    # RomRaider logger addresses often omit 0x (or use pure hex like "00000E").
    try:
        return int(text, 10)
    except ValueError:
        return int(text, 16)


def _parse_hex_addr(raw: str | None) -> int | None:
    if raw is None:
        return None
    text = raw.strip()
    if not text:
        return None
    if text.lower().startswith("0x"):
        text = text[2:]
    return int(text, 16)


def _parse_float_opt(raw: str | None) -> float | None:
    if raw is None:
        return None
    text = raw.strip()
    if not text:
        return None
    try:
        v = float(text)
    except ValueError:
        return None
    return v if math.isfinite(v) else None


def _digits_from_format(fmt: str | None, default: int = 2) -> int:
    if not fmt:
        return default
    m = _FORMAT_DECIMALS_RE.search(fmt)
    if m:
        return min(6, len(m.group(1)))
    if fmt.strip() in ("0", "#"):
        return 0
    return default


def _safe_parse_xml(raw_bytes: bytes, source_name: str = "<logger.xml>") -> ET.Element:
    """Parse XML bytes while rejecting DOCTYPE/ENTITY declarations (XXE defense)."""
    parser = expat.ParserCreate()
    tb = ET.TreeBuilder()

    def _reject_doctype(*_args: object) -> None:
        raise ValueError(f"XML DOCTYPE/ENTITY declarations are disallowed in {source_name}")

    parser.StartDoctypeDeclHandler = _reject_doctype
    parser.EntityDeclHandler = _reject_doctype
    parser.UnparsedEntityDeclHandler = _reject_doctype
    parser.ExternalEntityRefHandler = lambda *_a: 0
    parser.StartElementHandler = tb.start
    parser.EndElementHandler = tb.end
    parser.CharacterDataHandler = tb.data
    try:
        parser.Parse(raw_bytes, True)
    except expat.ExpatError as exc:
        raise ValueError(f"failed to parse logger XML {source_name}: {exc}") from exc
    return tb.close()


@dataclass(frozen=True)
class LoggerConversionDef:
    """One ``<conversion>`` child inside a RomRaider logger parameter."""

    units: str
    expr: str = "x"
    format: str = "0.00"
    storage_type: str = "uint8"
    endian: str = "big"
    gauge_min: float | None = None
    gauge_max: float | None = None

    @property
    def digits(self) -> int:
        return _digits_from_format(self.format, default=2)

    def to_spec(self) -> ConversionSpec:
        return ConversionSpec(
            units=self.units,
            expr=self.expr,
            digits=self.digits,
            storage_type=self.storage_type,
            gauge_min=self.gauge_min,
            gauge_max=self.gauge_max,
        )

    def evaluate(self, raw_value: float) -> float:
        return float(eval_scaling_expr(self.expr, float(raw_value)))


@dataclass(frozen=True)
class LoggerParamDef:
    """Standard RomRaider ``<parameter id="P*">`` definition."""

    id: str
    name: str
    description: str = ""
    address: int | None = None
    length: int = 1
    bit: int | None = None
    ecu_byte_index: int | None = None
    ecu_bit: int | None = None
    target: int = 1
    conversions: tuple[LoggerConversionDef, ...] = ()
    depends_refs: tuple[str, ...] = ()

    def select_conversion(
        self,
        *,
        unit_system: str = "metric",
        preferred_unit: str | None = None,
    ) -> LoggerConversionDef:
        if not self.conversions:
            return LoggerConversionDef(units="", expr="x", format="0")
        if preferred_unit:
            want = unit_conv.normalize_unit_key(preferred_unit) or preferred_unit.strip().lower()
            for conv in self.conversions:
                ck = unit_conv.normalize_unit_key(conv.units) or conv.units.strip().lower()
                if ck == want:
                    return conv
        want_imperial = unit_conv.normalize_unit_system(unit_system) == "imperial"
        for conv in self.conversions:
            if want_imperial and unit_conv.is_imperial_unit(conv.units):
                return conv
            if not want_imperial and unit_conv.is_metric_unit(conv.units):
                return conv
        return self.conversions[0]

    def to_protocol_parameter(
        self,
        *,
        protocol_prefix: str = "ssm",
        unit_system: str = "metric",
    ) -> ProtocolParameter:
        conv = self.select_conversion(unit_system=unit_system)
        return ProtocolParameter(
            key=f"{protocol_prefix}:{self.id}",
            param_id=self.id,
            label=self.name,
            group=f"{protocol_prefix.upper()} Parameters",
            unit=conv.units,
            digits=conv.digits,
            numeric=True,
            description=self.description or f"{self.id}: {self.name}",
            logparam=self.id,
            address=self.address,
            length=self.length,
            bit=self.bit,
            storage_type=conv.storage_type,
            endian=conv.endian,
            conversions=tuple(c.to_spec() for c in self.conversions),
            ecu_byte_index=self.ecu_byte_index,
            ecu_bit=self.ecu_bit,
        )


@dataclass(frozen=True)
class LoggerEcuAddressDef:
    """One ``<ecu id="...">`` binding inside an ``<ecuparam id="E*">``."""

    ecu_ids: tuple[str, ...]
    address: int
    length: int = 1
    bit: int | None = None


@dataclass(frozen=True)
class LoggerEcuParamDef:
    """Extended RAM ``<ecuparam id="E*">`` definition matched by ECU ID."""

    id: str
    name: str
    description: str = ""
    target: int = 1
    ecu_bindings: tuple[LoggerEcuAddressDef, ...] = ()
    conversions: tuple[LoggerConversionDef, ...] = ()

    def binding_for_ecu(self, ecu_id: str | None) -> LoggerEcuAddressDef | None:
        if not ecu_id:
            return None
        needle = ecu_id.strip().upper()
        if not needle:
            return None
        for b in self.ecu_bindings:
            if needle in b.ecu_ids:
                return b
        return None

    def select_conversion(
        self,
        *,
        unit_system: str = "metric",
        preferred_unit: str | None = None,
    ) -> LoggerConversionDef:
        if not self.conversions:
            return LoggerConversionDef(units="", expr="x", format="0.00")
        if preferred_unit:
            want = unit_conv.normalize_unit_key(preferred_unit) or preferred_unit.strip().lower()
            for conv in self.conversions:
                ck = unit_conv.normalize_unit_key(conv.units) or conv.units.strip().lower()
                if ck == want:
                    return conv
        want_imperial = unit_conv.normalize_unit_system(unit_system) == "imperial"
        for conv in self.conversions:
            if want_imperial and unit_conv.is_imperial_unit(conv.units):
                return conv
            if not want_imperial and unit_conv.is_metric_unit(conv.units):
                return conv
        return self.conversions[0]

    def to_protocol_parameter(
        self,
        ecu_id: str,
        *,
        protocol_prefix: str = "ssm",
        unit_system: str = "metric",
    ) -> ProtocolParameter | None:
        binding = self.binding_for_ecu(ecu_id)
        if binding is None:
            return None
        conv = self.select_conversion(unit_system=unit_system)
        return ProtocolParameter(
            key=f"{protocol_prefix}:{self.id}",
            param_id=self.id,
            label=self.name,
            group=f"{protocol_prefix.upper()} Extended RAM",
            unit=conv.units,
            digits=conv.digits,
            numeric=True,
            description=self.description or f"{self.id}: {self.name} (RAM 0x{binding.address:06X})",
            logparam=self.id,
            address=binding.address,
            length=binding.length,
            bit=binding.bit,
            storage_type=conv.storage_type,
            endian=conv.endian,
            conversions=tuple(c.to_spec() for c in self.conversions),
        )


@dataclass(frozen=True)
class LoggerSwitchDef:
    """Binary ``<switch id="S*">`` definition."""

    id: str
    name: str
    description: str = ""
    address: int = 0
    bit: int = 0
    ecu_byte_index: int | None = None
    ecu_bit: int | None = None
    target: int = 1

    def to_protocol_parameter(self, *, protocol_prefix: str = "ssm") -> ProtocolParameter:
        return ProtocolParameter(
            key=f"{protocol_prefix}:{self.id}",
            param_id=self.id,
            label=self.name,
            group=f"{protocol_prefix.upper()} Switches",
            unit="bool",
            digits=0,
            numeric=True,
            description=self.description or f"{self.id}: {self.name}",
            logparam=self.id,
            address=self.address,
            length=1,
            bit=self.bit,
            storage_type="uint8",
            ecu_byte_index=self.ecu_byte_index,
            ecu_bit=self.ecu_bit,
        )


@dataclass(frozen=True)
class LoggerDtcDef:
    """RomRaider ``<dtcode>`` entry (Subaru SSM temporary/stored bit addresses)."""

    id: str
    name: str
    description: str = ""
    tmp_addr: int | None = None
    mem_addr: int | None = None
    bit: int = 0

    @property
    def dtc_code(self) -> str:
        first = self.name.strip().split(" ", 1)[0].strip()
        if len(first) == 5 and first[0] in ("P", "C", "B", "U"):
            return first.upper()
        return self.id


@dataclass(frozen=True)
class LoggerXmlDefinition:
    """Parsed RomRaider ``logger_*.xml`` document for one protocol (default SSM)."""

    protocol_id: str = "SSM"
    version: str = ""
    source_path: str = ""
    parameters: tuple[LoggerParamDef, ...] = ()
    ecu_params: tuple[LoggerEcuParamDef, ...] = ()
    switches: tuple[LoggerSwitchDef, ...] = ()
    dtcodes: tuple[LoggerDtcDef, ...] = ()

    def parameters_for_ecu(
        self,
        *,
        ecu_id: str | None = None,
        capability_bytes: bytes | None = None,
        protocol_prefix: str = "ssm",
        unit_system: str = "metric",
        include_switches: bool = True,
    ) -> tuple[ProtocolParameter, ...]:
        """Resolve active ``P*``, ECU-matched ``E*``, and ``S*`` parameters."""
        out: list[ProtocolParameter] = []
        for p in self.parameters:
            if not _capability_matches(capability_bytes, p.ecu_byte_index, p.ecu_bit):
                continue
            out.append(
                p.to_protocol_parameter(
                    protocol_prefix=protocol_prefix,
                    unit_system=unit_system,
                )
            )
        if ecu_id:
            for ep in self.ecu_params:
                resolved = ep.to_protocol_parameter(
                    ecu_id,
                    protocol_prefix=protocol_prefix,
                    unit_system=unit_system,
                )
                if resolved is not None:
                    out.append(resolved)
        if include_switches:
            for sw in self.switches:
                if not _capability_matches(capability_bytes, sw.ecu_byte_index, sw.ecu_bit):
                    continue
                out.append(sw.to_protocol_parameter(protocol_prefix=protocol_prefix))
        return tuple(out)

    def param_by_id(self, param_id: str) -> LoggerParamDef | LoggerEcuParamDef | LoggerSwitchDef | None:
        want = param_id.strip()
        for p in self.parameters:
            if p.id == want:
                return p
        for ep in self.ecu_params:
            if ep.id == want:
                return ep
        for sw in self.switches:
            if sw.id == want:
                return sw
        return None


def _capability_matches(
    capability_bytes: bytes | None,
    byte_index: int | None,
    bit_index: int | None,
) -> bool:
    if capability_bytes is None or byte_index is None or bit_index is None:
        return True
    # RomRaider ecubyteindex is the offset into the SSM 0xBF Init capability block
    # (starting at byte 0 of the capability bytes, or offset-adjusted by caller).
    if byte_index < 0 or byte_index >= len(capability_bytes):
        return False
    return bool(capability_bytes[byte_index] & (1 << (bit_index & 7)))


def decode_logger_raw_bytes(
    raw: bytes,
    *,
    storage_type: str = "uint8",
    endian: str = "big",
    bit: int | None = None,
) -> float:
    """Decode raw ECU bytes into a scalar numeric value before JEP conversion."""
    if not raw:
        raise ValueError("cannot decode empty logger raw bytes")
    if bit is not None:
        return 1.0 if (raw[0] & (1 << (int(bit) & 7))) else 0.0
    st = (storage_type or "").strip().lower()
    if not st:
        st = {1: "uint8", 2: "uint16", 4: "uint32"}.get(len(raw), "uint8")
    else:
        try:
            st = normalize_storage_type(st)
        except ValueError:
            st = {1: "uint8", 2: "uint16", 4: "uint32"}.get(len(raw), "uint8")
    be = normalize_endian(endian, default="big") == "big"
    prefix = ">" if be else "<"
    if st == "float" and len(raw) >= 4:
        return float(struct.unpack(prefix + "f", raw[:4])[0])
    if st == "uint8":
        return float(raw[0])
    if st == "int8":
        return float(struct.unpack(">b", raw[:1])[0])
    if st == "uint16" and len(raw) >= 2:
        return float(struct.unpack(prefix + "H", raw[:2])[0])
    if st == "int16" and len(raw) >= 2:
        return float(struct.unpack(prefix + "h", raw[:2])[0])
    if st == "uint32" and len(raw) >= 4:
        return float(struct.unpack(prefix + "I", raw[:4])[0])
    if st == "int32" and len(raw) >= 4:
        return float(struct.unpack(prefix + "i", raw[:4])[0])
    return float(int.from_bytes(raw, byteorder="big" if be else "little", signed=st.startswith("int")))


def _parse_conversions(elem: ET.Element, default_length: int) -> tuple[LoggerConversionDef, ...]:
    out: list[LoggerConversionDef] = []
    default_storage = {1: "uint8", 2: "uint16", 4: "uint32"}.get(default_length, "uint8")
    for child in elem:
        if _strip_ns(child.tag) == "conversions":
            for c_el in child:
                if _strip_ns(c_el.tag) != "conversion":
                    continue
                units_txt = (c_el.attrib.get("units") or "").strip()
                expr_txt = (c_el.attrib.get("expr") or "x").strip() or "x"
                fmt_txt = (c_el.attrib.get("format") or "0.00").strip()
                raw_st = (c_el.attrib.get("storagetype") or "").strip().lower()
                if raw_st:
                    try:
                        st = normalize_storage_type(raw_st)
                    except ValueError:
                        st = default_storage
                else:
                    st = default_storage
                endian_txt = normalize_endian(c_el.attrib.get("endian"), default="big")
                out.append(
                    LoggerConversionDef(
                        units=units_txt,
                        expr=expr_txt,
                        format=fmt_txt,
                        storage_type=st,
                        endian=endian_txt,
                        gauge_min=_parse_float_opt(c_el.attrib.get("gauge_min")),
                        gauge_max=_parse_float_opt(c_el.attrib.get("gauge_max")),
                    )
                )
    return tuple(out)


def parse_logger_xml_bytes(
    raw_bytes: bytes,
    *,
    protocol_id: str = "SSM",
    source_name: str = "<logger.xml>",
) -> LoggerXmlDefinition:
    """Parse RomRaider ``logger_*.xml`` bytes for ``protocol_id`` (case-insensitive)."""
    if len(raw_bytes) > MAX_DEF_FILE_BYTES:
        raise ValueError(
            f"logger XML {source_name} exceeds maximum size ({MAX_DEF_FILE_BYTES} bytes)"
        )
    root = _safe_parse_xml(raw_bytes, source_name=source_name)
    version = (root.attrib.get("version") or "").strip()
    want_proto = (protocol_id or "SSM").strip().upper()

    protocols_el = None
    for child in root:
        if _strip_ns(child.tag) == "protocols":
            protocols_el = child
            break
    if protocols_el is None and _strip_ns(root.tag) == "protocols":
        protocols_el = root

    proto_el = None
    if protocols_el is not None:
        for child in protocols_el:
            if _strip_ns(child.tag) == "protocol":
                pid = (child.attrib.get("id") or "").strip().upper()
                if pid == want_proto or (proto_el is None and not want_proto):
                    proto_el = child
                    break
        if proto_el is None:
            for child in protocols_el:
                if _strip_ns(child.tag) == "protocol":
                    proto_el = child
                    break
    elif _strip_ns(root.tag) == "protocol":
        proto_el = root

    if proto_el is None:
        raise ValueError(f"no <protocol> element found in {source_name}")

    actual_proto = (proto_el.attrib.get("id") or want_proto or "SSM").strip()
    params: list[LoggerParamDef] = []
    ecu_params: list[LoggerEcuParamDef] = []
    switches: list[LoggerSwitchDef] = []
    dtcodes: list[LoggerDtcDef] = []

    for section in proto_el:
        sec_tag = _strip_ns(section.tag)
        if sec_tag == "parameters":
            for p_el in section:
                if _strip_ns(p_el.tag) != "parameter":
                    continue
                pid = (p_el.attrib.get("id") or "").strip()
                name = (p_el.attrib.get("name") or pid).strip()
                if not pid:
                    continue
                addr: int | None = None
                length = 1
                bit: int | None = None
                depends: list[str] = []
                for sub in p_el:
                    stag = _strip_ns(sub.tag)
                    if stag == "address":
                        addr = _parse_hex_addr(sub.text)
                        length = int(sub.attrib.get("length") or 1)
                        bit = _parse_hex_or_int(sub.attrib.get("bit"))
                    elif stag == "depends":
                        for ref in sub:
                            if _strip_ns(ref.tag) == "ref":
                                r_id = (ref.attrib.get("parameter") or "").strip()
                                if r_id:
                                    depends.append(r_id)
                convs = _parse_conversions(p_el, default_length=length)
                params.append(
                    LoggerParamDef(
                        id=pid,
                        name=name,
                        description=(p_el.attrib.get("desc") or "").strip(),
                        address=addr,
                        length=max(1, length),
                        bit=bit,
                        ecu_byte_index=_parse_hex_or_int(p_el.attrib.get("ecubyteindex")),
                        ecu_bit=_parse_hex_or_int(p_el.attrib.get("ecubit")),
                        target=_parse_hex_or_int(p_el.attrib.get("target")) or 1,
                        conversions=convs,
                        depends_refs=tuple(depends),
                    )
                )
        elif sec_tag == "ecuparams":
            for ep_el in section:
                if _strip_ns(ep_el.tag) != "ecuparam":
                    continue
                epid = (ep_el.attrib.get("id") or "").strip()
                name = (ep_el.attrib.get("name") or epid).strip()
                if not epid:
                    continue
                bindings: list[LoggerEcuAddressDef] = []
                default_len = 1
                for sub in ep_el:
                    if _strip_ns(sub.tag) == "ecu":
                        raw_ids = (sub.attrib.get("id") or "").strip()
                        ecu_ids = tuple(
                            tok.strip().upper()
                            for tok in raw_ids.split(",")
                            if tok.strip()
                        )
                        addr_el = None
                        for ch in sub:
                            if _strip_ns(ch.tag) == "address":
                                addr_el = ch
                                break
                        if ecu_ids and addr_el is not None:
                            a_val = _parse_hex_addr(addr_el.text)
                            if a_val is not None:
                                a_len = max(1, int(addr_el.attrib.get("length") or 1))
                                a_bit = _parse_hex_or_int(addr_el.attrib.get("bit"))
                                default_len = a_len
                                bindings.append(
                                    LoggerEcuAddressDef(
                                        ecu_ids=ecu_ids,
                                        address=a_val,
                                        length=a_len,
                                        bit=a_bit,
                                    )
                                )
                convs = _parse_conversions(ep_el, default_length=default_len)
                ecu_params.append(
                    LoggerEcuParamDef(
                        id=epid,
                        name=name,
                        description=(ep_el.attrib.get("desc") or "").strip(),
                        target=_parse_hex_or_int(ep_el.attrib.get("target")) or 1,
                        ecu_bindings=tuple(bindings),
                        conversions=convs,
                    )
                )
        elif sec_tag == "switches":
            for sw_el in section:
                if _strip_ns(sw_el.tag) != "switch":
                    continue
                sid = (sw_el.attrib.get("id") or "").strip()
                name = (sw_el.attrib.get("name") or sid).strip()
                if not sid:
                    continue
                addr = _parse_hex_addr(sw_el.attrib.get("byte"))
                if addr is None:
                    continue
                bit = _parse_hex_or_int(sw_el.attrib.get("bit")) or 0
                switches.append(
                    LoggerSwitchDef(
                        id=sid,
                        name=name,
                        description=(sw_el.attrib.get("desc") or "").strip(),
                        address=addr,
                        bit=bit,
                        ecu_byte_index=_parse_hex_or_int(sw_el.attrib.get("ecubyteindex")),
                        ecu_bit=_parse_hex_or_int(sw_el.attrib.get("ecubit")),
                        target=_parse_hex_or_int(sw_el.attrib.get("target")) or 1,
                    )
                )
        elif sec_tag == "dtcodes":
            for d_el in section:
                if _strip_ns(d_el.tag) != "dtcode":
                    continue
                did = (d_el.attrib.get("id") or "").strip()
                name = (d_el.attrib.get("name") or did).strip()
                if not did:
                    continue
                dtcodes.append(
                    LoggerDtcDef(
                        id=did,
                        name=name,
                        description=(d_el.attrib.get("desc") or "").strip(),
                        tmp_addr=_parse_hex_addr(d_el.attrib.get("tmpaddr")),
                        mem_addr=_parse_hex_addr(d_el.attrib.get("memaddr")),
                        bit=_parse_hex_or_int(d_el.attrib.get("bit")) or 0,
                    )
                )

    return LoggerXmlDefinition(
        protocol_id=actual_proto,
        version=version,
        source_path=source_name,
        parameters=tuple(params),
        ecu_params=tuple(ecu_params),
        switches=tuple(switches),
        dtcodes=tuple(dtcodes),
    )


class RomRaiderLoggerXmlProvider:
    """Loader and manager for RomRaider ``logger_*.xml`` definitions."""

    def load_file(
        self,
        path: str | Path,
        *,
        protocol_id: str = "SSM",
    ) -> LoggerXmlDefinition:
        p = Path(path)
        raw = safe_read_file_bytes(p, max_bytes=MAX_DEF_FILE_BYTES)
        return parse_logger_xml_bytes(
            raw,
            protocol_id=protocol_id,
            source_name=str(p),
        )

    def load_bytes(
        self,
        raw_bytes: bytes,
        *,
        protocol_id: str = "SSM",
        source_name: str = "<logger.xml>",
    ) -> LoggerXmlDefinition:
        return parse_logger_xml_bytes(
            raw_bytes,
            protocol_id=protocol_id,
            source_name=source_name,
        )


def load_logger_xml(
    path: str | Path,
    *,
    protocol_id: str = "SSM",
) -> LoggerXmlDefinition:
    """Convenience helper to parse a RomRaider ``logger_*.xml`` file."""
    return RomRaiderLoggerXmlProvider().load_file(path, protocol_id=protocol_id)
