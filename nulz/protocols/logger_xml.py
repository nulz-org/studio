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
    if text.startswith("-"):
        raise ValueError(f"negative logger XML address is not allowed: {raw!r}")
    if text.lower().startswith("0x"):
        text = text[2:]
    if not text or text.startswith(("+", "-")):
        raise ValueError(f"invalid logger XML hex address: {raw!r}")
    return int(text, 16)


_STORAGE_WIDTHS: dict[str, int] = {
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


def _storage_type_for_length(length: int) -> str:
    n = max(1, int(length))
    return {1: "uint8", 2: "uint16", 3: "uint24", 4: "uint32"}.get(n, f"uint{n * 8}")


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
    storage_type: str | None = None
    endian: str = "big"
    gauge_min: float | None = None
    gauge_max: float | None = None

    @property
    def digits(self) -> int:
        return _digits_from_format(self.format, default=2)

    def resolved_storage_type(self, byte_length: int = 1) -> str:
        if self.storage_type:
            return self.storage_type
        return _storage_type_for_length(byte_length)

    def resolved_length(self, declared_length: int, *, length_explicit: bool = True) -> int:
        if length_explicit:
            return max(1, int(declared_length))
        if self.storage_type and self.storage_type in _STORAGE_WIDTHS:
            return _STORAGE_WIDTHS[self.storage_type]
        return max(1, int(declared_length))

    def to_spec(self, byte_length: int = 1) -> ConversionSpec:
        return ConversionSpec(
            units=self.units,
            expr=self.expr,
            digits=self.digits,
            storage_type=self.resolved_storage_type(byte_length),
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
    length_explicit: bool = False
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
        eff_len = conv.resolved_length(self.length, length_explicit=self.length_explicit)
        eff_st = conv.resolved_storage_type(eff_len)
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
            length=eff_len,
            bit=self.bit,
            storage_type=eff_st,
            endian=conv.endian,
            conversions=tuple(c.to_spec(eff_len) for c in self.conversions),
            ecu_byte_index=self.ecu_byte_index,
            ecu_bit=self.ecu_bit,
        )


@dataclass(frozen=True)
class LoggerEcuAddressDef:
    """One ``<ecu id="...">`` binding inside an ``<ecuparam id="E*">``."""

    ecu_ids: tuple[str, ...]
    address: int
    length: int = 1
    length_explicit: bool = False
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
        eff_len = conv.resolved_length(
            binding.length,
            length_explicit=binding.length_explicit,
        )
        eff_st = conv.resolved_storage_type(eff_len)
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
            length=eff_len,
            bit=binding.bit,
            storage_type=eff_st,
            endian=conv.endian,
            conversions=tuple(c.to_spec(eff_len) for c in self.conversions),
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
        first = self.name.strip().split(" ", 1)[0].strip().upper()
        if (
            len(first) == 5
            and first[0] in ("P", "C", "B", "U")
            and all(ch in "0123456789ABCDEF" for ch in first[1:])
        ):
            return first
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

    def resolve_parameters_for_ecu(
        self,
        *,
        ecu_id: str | None = None,
        capability_bytes: bytes | None = None,
        protocol_prefix: str = "ssm",
        unit_system: str = "metric",
        include_switches: bool = True,
        target_mask: int | None = None,
        include_computed: bool = False,
    ) -> tuple[tuple[ProtocolParameter, LoggerParamDef | LoggerEcuParamDef | LoggerSwitchDef], ...]:
        """Resolve active ``(ProtocolParameter, defn)`` pairs matching ECU/target/capabilities."""
        out: list[tuple[ProtocolParameter, LoggerParamDef | LoggerEcuParamDef | LoggerSwitchDef]] = []
        seen_keys: set[str] = set()
        for p in self.parameters:
            if target_mask is not None and not (p.target & target_mask):
                continue
            if not include_computed and p.address is None:
                continue
            if not _capability_matches(capability_bytes, p.ecu_byte_index, p.ecu_bit):
                continue
            pp = p.to_protocol_parameter(
                protocol_prefix=protocol_prefix,
                unit_system=unit_system,
            )
            if pp.key not in seen_keys:
                seen_keys.add(pp.key)
                out.append((pp, p))
        if ecu_id:
            for ep in self.ecu_params:
                if target_mask is not None and not (ep.target & target_mask):
                    continue
                resolved = ep.to_protocol_parameter(
                    ecu_id,
                    protocol_prefix=protocol_prefix,
                    unit_system=unit_system,
                )
                if resolved is not None and resolved.key not in seen_keys:
                    seen_keys.add(resolved.key)
                    out.append((resolved, ep))
        if include_switches:
            for sw in self.switches:
                if target_mask is not None and not (sw.target & target_mask):
                    continue
                if not _capability_matches(capability_bytes, sw.ecu_byte_index, sw.ecu_bit):
                    continue
                sp = sw.to_protocol_parameter(protocol_prefix=protocol_prefix)
                if sp.key not in seen_keys:
                    seen_keys.add(sp.key)
                    out.append((sp, sw))
        return tuple(out)

    def parameters_for_ecu(
        self,
        *,
        ecu_id: str | None = None,
        capability_bytes: bytes | None = None,
        protocol_prefix: str = "ssm",
        unit_system: str = "metric",
        include_switches: bool = True,
        target_mask: int | None = None,
        include_computed: bool = False,
    ) -> tuple[ProtocolParameter, ...]:
        """Resolve active ``P*``, ECU-matched ``E*``, and ``S*`` parameters."""
        return tuple(
            pp
            for pp, _defn in self.resolve_parameters_for_ecu(
                ecu_id=ecu_id,
                capability_bytes=capability_bytes,
                protocol_prefix=protocol_prefix,
                unit_system=unit_system,
                include_switches=include_switches,
                target_mask=target_mask,
                include_computed=include_computed,
            )
        )

    def param_by_id(
        self,
        param_id: str,
        *,
        target_mask: int | None = None,
    ) -> LoggerParamDef | LoggerEcuParamDef | LoggerSwitchDef | None:
        want = param_id.strip()
        for p in self.parameters:
            if p.id == want and (target_mask is None or (p.target & target_mask)):
                return p
        for ep in self.ecu_params:
            if ep.id == want and (target_mask is None or (ep.target & target_mask)):
                return ep
        for sw in self.switches:
            if sw.id == want and (target_mask is None or (sw.target & target_mask)):
                return sw
        return None


def _capability_matches(
    capability_bytes: bytes | None,
    byte_index: int | None,
    bit_index: int | None,
) -> bool:
    if capability_bytes is None or byte_index is None or bit_index is None:
        return True
    # RomRaider ecubyteindex indexes into ecuInitBytes (SSM 0xBF response payload[1:]
    # after 0xFF, where bytes 0..2 are SSM ID, 3..7 are ECU ID, and 8+ are capability bytes).
    if byte_index < 0 or byte_index >= len(capability_bytes):
        return False
    if bit_index < 0 or bit_index > 7:
        return False
    return bool(capability_bytes[byte_index] & (1 << bit_index))


_INT_STORAGE_RE = re.compile(r"(u?int)(\d+)")


def _normalize_logger_storage_type(raw_st: str) -> str:
    st = (raw_st or "").strip().lower()
    if not st:
        return ""
    if st in _STORAGE_WIDTHS:
        return st
    m = _INT_STORAGE_RE.fullmatch(st)
    if m is not None:
        bits = int(m.group(2))
        if bits >= 8 and bits % 8 == 0:
            return st
    return normalize_storage_type(st)


def decode_logger_raw_bytes(
    raw: bytes,
    *,
    storage_type: str = "",
    endian: str = "big",
    bit: int | None = None,
) -> float:
    """Decode raw ECU bytes into a scalar numeric value before JEP conversion."""
    if not raw:
        raise ValueError("cannot decode empty logger raw bytes")
    be = normalize_endian(endian, default="big") == "big"
    byteorder: str = "big" if be else "little"
    if bit is not None:
        bit_i = int(bit)
        if bit_i < 0 or bit_i >= len(raw) * 8:
            raise ValueError(f"bit index {bit_i} out of range for {len(raw)}-byte value")
        val_int = int.from_bytes(raw, byteorder=byteorder, signed=False)
        return 1.0 if (val_int & (1 << bit_i)) else 0.0
    st = (storage_type or "").strip().lower()
    if not st:
        st = _storage_type_for_length(len(raw))
    else:
        st = _normalize_logger_storage_type(st)
    prefix = ">" if be else "<"
    if st == "float":
        if len(raw) < 4:
            raise ValueError(f"float storage_type requires 4 bytes, got {len(raw)}")
        return float(struct.unpack(prefix + "f", raw[:4])[0])
    if st == "uint8":
        return float(raw[0])
    if st == "int8":
        return float(struct.unpack(">b", raw[:1])[0])
    if st == "uint16":
        if len(raw) < 2:
            raise ValueError(f"uint16 storage_type requires 2 bytes, got {len(raw)}")
        return float(struct.unpack(prefix + "H", raw[:2])[0])
    if st == "int16":
        if len(raw) < 2:
            raise ValueError(f"int16 storage_type requires 2 bytes, got {len(raw)}")
        return float(struct.unpack(prefix + "h", raw[:2])[0])
    if st == "uint24":
        if len(raw) < 3:
            raise ValueError(f"uint24 storage_type requires 3 bytes, got {len(raw)}")
        return float(int.from_bytes(raw[:3], byteorder=byteorder, signed=False))
    if st == "int24":
        if len(raw) < 3:
            raise ValueError(f"int24 storage_type requires 3 bytes, got {len(raw)}")
        return float(int.from_bytes(raw[:3], byteorder=byteorder, signed=True))
    if st == "uint32":
        if len(raw) < 4:
            raise ValueError(f"uint32 storage_type requires 4 bytes, got {len(raw)}")
        return float(struct.unpack(prefix + "I", raw[:4])[0])
    if st == "int32":
        if len(raw) < 4:
            raise ValueError(f"int32 storage_type requires 4 bytes, got {len(raw)}")
        return float(struct.unpack(prefix + "i", raw[:4])[0])
    m = _INT_STORAGE_RE.fullmatch(st)
    if m is not None:
        width = int(m.group(2)) // 8
        if len(raw) < width:
            raise ValueError(f"{st} storage_type requires {width} bytes, got {len(raw)}")
        return float(int.from_bytes(raw[:width], byteorder=byteorder, signed=st.startswith("int")))
    return float(int.from_bytes(raw, byteorder=byteorder, signed=st.startswith("int")))


def _parse_conversions(elem: ET.Element) -> tuple[LoggerConversionDef, ...]:
    out: list[LoggerConversionDef] = []
    for child in elem:
        if _strip_ns(child.tag) == "conversions":
            for c_el in child:
                if _strip_ns(c_el.tag) != "conversion":
                    continue
                units_txt = (c_el.attrib.get("units") or "").strip()
                expr_txt = (c_el.attrib.get("expr") or "x").strip() or "x"
                fmt_txt = (c_el.attrib.get("format") or "0.00").strip()
                raw_st = (c_el.attrib.get("storagetype") or "").strip().lower()
                st: str | None = None
                if raw_st:
                    try:
                        st = _normalize_logger_storage_type(raw_st)
                    except ValueError:
                        st = None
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
    want_proto = str(protocol_id or "").strip().upper()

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
                if (want_proto and pid == want_proto) or (not want_proto and proto_el is None):
                    proto_el = child
                    break
        if proto_el is None and want_proto:
            raise ValueError(f"protocol {want_proto!r} not found in {source_name}")
    elif _strip_ns(root.tag) == "protocol":
        pid = (root.attrib.get("id") or "").strip().upper()
        if want_proto and pid and pid != want_proto:
            raise ValueError(f"protocol {want_proto!r} not found in {source_name} (found {pid!r})")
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
                length_explicit = False
                bit: int | None = None
                depends: list[str] = []
                for sub in p_el:
                    stag = _strip_ns(sub.tag)
                    if stag == "address":
                        addr = _parse_hex_addr(sub.text)
                        parsed_len = _parse_hex_or_int(sub.attrib.get("length"))
                        if parsed_len is not None:
                            length = max(1, parsed_len)
                            length_explicit = True
                        bit = _parse_hex_or_int(sub.attrib.get("bit"))
                    elif stag == "depends":
                        for ref in sub:
                            if _strip_ns(ref.tag) == "ref":
                                r_id = (ref.attrib.get("parameter") or "").strip()
                                if r_id:
                                    depends.append(r_id)
                convs = _parse_conversions(p_el)
                params.append(
                    LoggerParamDef(
                        id=pid,
                        name=name,
                        description=(p_el.attrib.get("desc") or "").strip(),
                        address=addr,
                        length=max(1, length),
                        length_explicit=length_explicit,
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
                                parsed_len = _parse_hex_or_int(addr_el.attrib.get("length"))
                                a_len = max(1, parsed_len) if parsed_len is not None else 1
                                a_bit = _parse_hex_or_int(addr_el.attrib.get("bit"))
                                bindings.append(
                                    LoggerEcuAddressDef(
                                        ecu_ids=ecu_ids,
                                        address=a_val,
                                        length=a_len,
                                        length_explicit=parsed_len is not None,
                                        bit=a_bit,
                                    )
                                )
                convs = _parse_conversions(ep_el)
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
