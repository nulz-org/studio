"""RomRaider ``logger_*.xml`` definition provider (``RomRaiderLoggerXmlProvider``).

Parses standard RomRaider Logger XML files (e.g. ``logger_STD_EN_v*.xml``,
``logger_METRIC_EN_v*.xml``) safely (allowing harmless empty-subset DOCTYPE headers
while rejecting ``<!ENTITY`` / DTD declarations and external entity references)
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

import math
import xml.etree.ElementTree as ET
from pathlib import Path
from xml.parsers import expat

from nulz.protocols.logger_xml_models import (
    LoggerConversionDef,
    LoggerDtcDef,
    LoggerEcuAddressDef,
    LoggerEcuParamDef,
    LoggerParamDef,
    LoggerSwitchDef,
    LoggerXmlDefinition,
    _normalize_logger_storage_type,
    decode_logger_raw_bytes,
)
from nulz.rom.defs import (
    MAX_DEF_FILE_BYTES,
    normalize_endian,
    safe_read_file_bytes,
)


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


_RELATIVE_PRESSURE_UNITS: dict[str, str] = {
    "kpa": "kPa(g)",
    "bar": "bar(g)",
    "psi": "psi(g)",
}


def _is_relative_pressure_param(param_id: str, name: str, *, protocol_id: str) -> bool:
    if protocol_id.strip().upper() == "SSM" and param_id.strip().upper() == "P25":
        return True
    return "relative pressure" in name.strip().lower()


def _normalize_conversion_unit(units_txt: str, *, relative_pressure: bool) -> str:
    if not relative_pressure or not units_txt:
        return units_txt
    return _RELATIVE_PRESSURE_UNITS.get(units_txt.strip().lower(), units_txt)


def _safe_parse_xml(raw_bytes: bytes, source_name: str = "<logger.xml>") -> ET.Element:
    """Parse XML bytes safely (allowing empty-subset DOCTYPE, blocking entities/XXE)."""
    parser = expat.ParserCreate()
    parser.SetParamEntityParsing(expat.XML_PARAM_ENTITY_PARSING_NEVER)
    tb = ET.TreeBuilder()
    in_doctype = False

    def _reject_dtd(*_args: object) -> None:
        raise ValueError(f"XML ENTITY/DTD declarations are disallowed in {source_name}")

    def _start_doctype(*_args: object) -> None:
        nonlocal in_doctype
        in_doctype = True

    def _end_doctype() -> None:
        nonlocal in_doctype
        in_doctype = False

    def _default_handler(data: str) -> None:
        if in_doctype and data.strip():
            raise ValueError(f"XML internal DTD subset content is disallowed in {source_name}")

    def _reject_skipped_entity(entity_name: str, is_parameter_entity: bool) -> None:  # noqa: FBT001
        del is_parameter_entity
        raise ValueError(
            f"XML external or undefined entity reference &{entity_name}; is disallowed in "
            f"{source_name}"
        )

    parser.StartDoctypeDeclHandler = _start_doctype
    parser.EndDoctypeDeclHandler = _end_doctype
    parser.DefaultHandler = _default_handler
    parser.EntityDeclHandler = _reject_dtd
    parser.UnparsedEntityDeclHandler = _reject_dtd
    parser.NotationDeclHandler = _reject_dtd
    parser.ElementDeclHandler = _reject_dtd
    parser.AttlistDeclHandler = _reject_dtd
    parser.ExternalEntityRefHandler = lambda *_a: 0
    parser.SkippedEntityHandler = _reject_skipped_entity
    parser.StartElementHandler = tb.start
    parser.EndElementHandler = tb.end
    parser.CharacterDataHandler = tb.data
    try:
        is_final = True
        parser.Parse(raw_bytes, is_final)
    except expat.ExpatError as exc:
        raise ValueError(f"failed to parse logger XML {source_name}: {exc}") from exc
    return tb.close()


def _parse_conversions(
    elem: ET.Element,
    *,
    relative_pressure: bool = False,
) -> tuple[LoggerConversionDef, ...]:
    out: list[LoggerConversionDef] = []
    for child in elem:
        if _strip_ns(child.tag) != "conversions":
            continue
        for c_el in child:
            if _strip_ns(c_el.tag) != "conversion":
                continue
            units_txt = _normalize_conversion_unit(
                (c_el.attrib.get("units") or "").strip(),
                relative_pressure=relative_pressure,
            )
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


def _find_protocol_element(root: ET.Element, want_proto: str, source_name: str) -> ET.Element:
    protocols_el = next((c for c in root if _strip_ns(c.tag) == "protocols"), None)
    if protocols_el is None and _strip_ns(root.tag) == "protocols":
        protocols_el = root

    if protocols_el is not None:
        for child in protocols_el:
            if _strip_ns(child.tag) == "protocol":
                pid = (child.attrib.get("id") or "").strip().upper()
                if not want_proto or pid == want_proto:
                    return child
        if want_proto:
            raise ValueError(f"protocol {want_proto!r} not found in {source_name}")
        raise ValueError(f"no <protocol> element found in {source_name}")

    if _strip_ns(root.tag) == "protocol":
        pid = (root.attrib.get("id") or "").strip().upper()
        if want_proto and pid and pid != want_proto:
            raise ValueError(f"protocol {want_proto!r} not found in {source_name} (found {pid!r})")
        return root

    raise ValueError(f"no <protocol> element found in {source_name}")


def _parse_parameter_element(
    p_el: ET.Element,
    *,
    protocol_id: str = "SSM",
) -> LoggerParamDef | None:
    pid = (p_el.attrib.get("id") or "").strip()
    if not pid:
        return None
    name = (p_el.attrib.get("name") or pid).strip()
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
            depends.extend(
                r_id
                for ref in sub
                if _strip_ns(ref.tag) == "ref"
                and (r_id := (ref.attrib.get("parameter") or "").strip())
            )
    rel_pressure = _is_relative_pressure_param(pid, name, protocol_id=protocol_id)
    return LoggerParamDef(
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
        conversions=_parse_conversions(p_el, relative_pressure=rel_pressure),
        depends_refs=tuple(depends),
    )


def _parse_parameters_section(
    section: ET.Element,
    *,
    protocol_id: str = "SSM",
) -> list[LoggerParamDef]:
    params: list[LoggerParamDef] = []
    for p_el in section:
        if _strip_ns(p_el.tag) != "parameter":
            continue
        parsed = _parse_parameter_element(p_el, protocol_id=protocol_id)
        if parsed is not None:
            params.append(parsed)
    return params


def _parse_ecu_binding(sub: ET.Element) -> LoggerEcuAddressDef | None:
    raw_ids = (sub.attrib.get("id") or "").strip()
    ecu_ids = tuple(tok.strip().upper() for tok in raw_ids.split(",") if tok.strip())
    if not ecu_ids:
        return None
    addr_el = next((ch for ch in sub if _strip_ns(ch.tag) == "address"), None)
    if addr_el is None:
        return None
    a_val = _parse_hex_addr(addr_el.text)
    if a_val is None:
        return None
    parsed_len = _parse_hex_or_int(addr_el.attrib.get("length"))
    a_len = max(1, parsed_len) if parsed_len is not None else 1
    return LoggerEcuAddressDef(
        ecu_ids=ecu_ids,
        address=a_val,
        length=a_len,
        length_explicit=parsed_len is not None,
        bit=_parse_hex_or_int(addr_el.attrib.get("bit")),
    )


def _parse_ecuparams_section(
    section: ET.Element,
    *,
    protocol_id: str = "SSM",
) -> list[LoggerEcuParamDef]:
    ecu_params: list[LoggerEcuParamDef] = []
    for ep_el in section:
        if _strip_ns(ep_el.tag) != "ecuparam":
            continue
        epid = (ep_el.attrib.get("id") or "").strip()
        if not epid:
            continue
        name = (ep_el.attrib.get("name") or epid).strip()
        bindings: list[LoggerEcuAddressDef] = []
        for sub in ep_el:
            if _strip_ns(sub.tag) == "ecu":
                binding = _parse_ecu_binding(sub)
                if binding is not None:
                    bindings.append(binding)
        rel_pressure = _is_relative_pressure_param(epid, name, protocol_id=protocol_id)
        ecu_params.append(
            LoggerEcuParamDef(
                id=epid,
                name=name,
                description=(ep_el.attrib.get("desc") or "").strip(),
                target=_parse_hex_or_int(ep_el.attrib.get("target")) or 1,
                ecu_bindings=tuple(bindings),
                conversions=_parse_conversions(ep_el, relative_pressure=rel_pressure),
            )
        )
    return ecu_params


def _parse_switches_section(section: ET.Element) -> list[LoggerSwitchDef]:
    switches: list[LoggerSwitchDef] = []
    for sw_el in section:
        if _strip_ns(sw_el.tag) != "switch":
            continue
        sid = (sw_el.attrib.get("id") or "").strip()
        if not sid:
            continue
        addr = _parse_hex_addr(sw_el.attrib.get("byte"))
        if addr is None:
            continue
        bit = _parse_hex_or_int(sw_el.attrib.get("bit")) or 0
        ecu_byte_index = _parse_hex_or_int(sw_el.attrib.get("ecubyteindex"))
        ecu_bit = _parse_hex_or_int(sw_el.attrib.get("ecubit"))
        if ecu_byte_index is not None and ecu_bit is None:
            ecu_bit = bit
        switches.append(
            LoggerSwitchDef(
                id=sid,
                name=(sw_el.attrib.get("name") or sid).strip(),
                description=(sw_el.attrib.get("desc") or "").strip(),
                address=addr,
                bit=bit,
                ecu_byte_index=ecu_byte_index,
                ecu_bit=ecu_bit,
                target=_parse_hex_or_int(sw_el.attrib.get("target")) or 1,
            )
        )
    return switches


def _parse_dtcodes_section(section: ET.Element) -> list[LoggerDtcDef]:
    dtcodes: list[LoggerDtcDef] = []
    for d_el in section:
        if _strip_ns(d_el.tag) != "dtcode":
            continue
        did = (d_el.attrib.get("id") or "").strip()
        if not did:
            continue
        dtcodes.append(
            LoggerDtcDef(
                id=did,
                name=(d_el.attrib.get("name") or did).strip(),
                description=(d_el.attrib.get("desc") or "").strip(),
                tmp_addr=_parse_hex_addr(d_el.attrib.get("tmpaddr")),
                mem_addr=_parse_hex_addr(d_el.attrib.get("memaddr")),
                bit=_parse_hex_or_int(d_el.attrib.get("bit")) or 0,
            )
        )
    return dtcodes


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
    proto_el = _find_protocol_element(root, want_proto, source_name)

    actual_proto = (proto_el.attrib.get("id") or want_proto or "SSM").strip()
    params: list[LoggerParamDef] = []
    ecu_params: list[LoggerEcuParamDef] = []
    switches: list[LoggerSwitchDef] = []
    dtcodes: list[LoggerDtcDef] = []

    for section in proto_el:
        sec_tag = _strip_ns(section.tag)
        if sec_tag == "parameters":
            params.extend(_parse_parameters_section(section, protocol_id=actual_proto))
        elif sec_tag == "ecuparams":
            ecu_params.extend(_parse_ecuparams_section(section, protocol_id=actual_proto))
        elif sec_tag == "switches":
            switches.extend(_parse_switches_section(section))
        elif sec_tag == "dtcodes":
            dtcodes.extend(_parse_dtcodes_section(section))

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


__all__ = [
    "LoggerConversionDef",
    "LoggerDtcDef",
    "LoggerEcuAddressDef",
    "LoggerEcuParamDef",
    "LoggerParamDef",
    "LoggerSwitchDef",
    "LoggerXmlDefinition",
    "RomRaiderLoggerXmlProvider",
    "decode_logger_raw_bytes",
    "load_logger_xml",
    "parse_logger_xml_bytes",
]
