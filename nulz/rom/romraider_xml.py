"""Native RomRaider ECU XML definition provider (``RomFormatProvider``).

All stdlib ``xml`` parsing in ``nulz.rom`` is isolated to this module.
"""

from __future__ import annotations

import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path
from typing import TYPE_CHECKING
from xml.parsers import expat

from nulz.rom.def_sharded import (
    MAX_DEF_FILE_BYTES,
    MAX_DEF_ZIP_ENTRIES,
    MAX_DEF_ZIP_TOTAL_BYTES,
    safe_read_file_bytes,
)
from nulz.rom.models import SCHEMA_VERSION, RomDefinition, RomDefinitionPack, XmlChecksumDef
from nulz.rom.romraider_materialize import (
    _index_axes_by_slot,
    _materialize_axis,
    _materialize_rom,
    _materialize_scaling,
    _materialize_table,
    _parse_userlevel_safe,
)
from nulz.rom.romraider_merge import (
    _effective_scaling_units,
    _InheritanceSafetyError,
    _is_placeholder_identity_scaling,
    _merge_axis,
    _merge_bits_by_position,
    _merge_named_pairs,
    _merge_scalings,
    _merge_table,
    _normalize_scaling_attrs,
    _resolve_raw_rom,
    _resolve_scaling_base_chain,
    _scaling_merge_key,
    _UnknownBaseRomError,
)
from nulz.rom.romraider_parse import (
    MAX_INHERITANCE_DEPTH,
    _axis_slot,
    _collect_xml_payloads_from_path,
    _is_ignored_zip_member,
    _iter_dir_xml_files,
    _normalize_category,
    _normalize_table_type,
    _parse_bool,
    _parse_endian,
    _parse_explicit_endian,
    _parse_filesize,
    _parse_float_opt,
    _parse_hex_addr,
    _parse_hex_bytes,
    _parse_int_auto,
    _parse_signed_hex_int,
    _parse_static_values,
    _RawAxis,
    _RawRom,
    _RawTable,
    _register_file_raw_roms,
    _register_multifile_raw_roms,
    _register_parsed_docs,
    _strip_ns,
    clear_logparam_aliases,
    register_logparam_aliases,
)

if TYPE_CHECKING:
    from collections.abc import Iterable, Mapping, Sequence


def _parse_checksum_elem(elem: ET.Element) -> XmlChecksumDef:
    attrs = {k.lower(): v.strip() for k, v in elem.attrib.items()}
    known = {"type", "start", "end", "sumloc", "xorloc", "skiploc"}
    extra = tuple(sorted((k, v) for k, v in attrs.items() if k not in known))
    return XmlChecksumDef(
        type=attrs.get("type", ""),
        start=_parse_hex_addr(attrs.get("start")),
        end=_parse_hex_addr(attrs.get("end")),
        sum_loc=_parse_hex_addr(attrs.get("sumloc")),
        xor_loc=_parse_hex_addr(attrs.get("xorloc")),
        skip_loc=_parse_hex_addr(attrs.get("skiploc")),
        extra=extra,
    )


def _parse_raw_axis_elem(child: ET.Element, seen_slots: set[str]) -> _RawAxis:
    ax_attrs = {k.lower(): v for k, v in child.attrib.items()}
    slot_info = _axis_slot(ax_attrs.get("type"))
    explicit_slot = slot_info is not None
    if slot_info is None:
        if "sizex" in ax_attrs and "sizey" not in ax_attrs:
            slot_info = ("x", False)
        elif "sizey" in ax_attrs and "sizex" not in ax_attrs:
            slot_info = ("y", False)
        else:
            slot_info = ("x", False) if "x" not in seen_slots else ("y", False)
    slot, is_static = slot_info
    seen_slots.add(slot)
    ax = _RawAxis(
        slot=slot,
        is_static=is_static,
        explicit_slot=explicit_slot,
        attrs=ax_attrs,
    )
    for ax_child in child:
        ac_tag = _strip_ns(ax_child.tag)
        if ac_tag == "description":
            desc = (ax_child.text or "").strip()
            if desc:
                ax.description = desc
        elif ac_tag == "scaling":
            ax.scalings.append({k.lower(): v for k, v in ax_child.attrib.items()})
        elif ac_tag == "data":
            ax.data_values.append((ax_child.text or "").strip())
    if ax.data_values and not ax.attrs.get("storageaddress", ""):
        ax.is_static = True
    return ax


def _append_table_child(raw: _RawTable, child: ET.Element, seen_slots: set[str]) -> None:
    ctag = _strip_ns(child.tag)
    if ctag == "description":
        text = (child.text or "").strip()
        if text:
            raw.description = text
    elif ctag == "scaling":
        raw.scalings.append({k.lower(): v for k, v in child.attrib.items()})
    elif ctag == "state":
        st_attrs = {k.lower(): v for k, v in child.attrib.items()}
        st_name = st_attrs.get("name", "").strip()
        st_data = st_attrs.get("data", "").strip()
        if st_name and st_data:
            raw.states.append((st_name, st_data))
    elif ctag == "bit":
        b_attrs = {k.lower(): v for k, v in child.attrib.items()}
        b_name = b_attrs.get("name", "").strip()
        pos = _parse_int_auto(b_attrs.get("position") or b_attrs.get("bit"))
        if b_name and pos is not None:
            raw.bits.append((b_name, pos))
    elif ctag == "table":
        raw.axes.append(_parse_raw_axis_elem(child, seen_slots))


def _parse_raw_table_elem(elem: ET.Element) -> _RawTable | None:
    attrs = {k.lower(): v for k, v in elem.attrib.items()}
    name = attrs.get("name", "").strip()
    if not name:
        return None
    raw = _RawTable(name=name, attrs=attrs)
    seen_slots: set[str] = set()
    for child in elem:
        _append_table_child(raw, child, seen_slots)
    return raw


def _safe_parse_xml_root(payload: bytes | str) -> ET.Element:
    """Parse XML bytes or text using Expat with DTD and entity declarations forbidden."""
    builder = ET.TreeBuilder()
    expat_parser = expat.ParserCreate(namespace_separator="}")

    def _reject_dtd(*_args: object) -> None:
        raise ValueError("RomRaider XML DOCTYPE/ENTITY declarations are not permitted for safety")

    expat_parser.StartDoctypeDeclHandler = _reject_dtd
    expat_parser.EntityDeclHandler = _reject_dtd
    expat_parser.UnparsedEntityDeclHandler = _reject_dtd
    expat_parser.NotationDeclHandler = _reject_dtd
    expat_parser.ExternalEntityRefHandler = lambda *_a: _reject_dtd() or 0
    expat_parser.StartElementHandler = builder.start
    expat_parser.EndElementHandler = builder.end
    expat_parser.CharacterDataHandler = builder.data
    expat_parser.buffer_text = True

    try:
        expat_parser.Parse(payload, True)  # noqa: FBT003
        root = builder.close()
    except expat.ExpatError as exc:
        raise ValueError(f"invalid RomRaider XML: {exc}") from exc
    if root is None:
        raise ValueError("invalid RomRaider XML: empty document")
    return root


def _extract_memmodel_endian(elem: ET.Element) -> str | None:
    for attr_k, attr_v in elem.attrib.items():
        if attr_k.lower() == "endian":
            return _parse_explicit_endian(attr_v)
    return None


def _parse_romid_elem(elem: ET.Element) -> tuple[dict[str, str], str | None]:
    fields: dict[str, str] = {}
    memmodel_endian: str | None = None
    for field_elem in elem:
        tag = _strip_ns(field_elem.tag)
        val = (field_elem.text or "").strip()
        if tag == "endian":
            parsed_endian = _parse_explicit_endian(val)
            if parsed_endian is not None:
                fields["endian"] = parsed_endian
        elif val:
            fields[tag] = val
        if tag == "memmodel":
            parsed_mm = _extract_memmodel_endian(field_elem)
            if parsed_mm is not None:
                memmodel_endian = parsed_mm
    return fields, memmodel_endian


def _parse_rom_elem(
    rom_elem: ET.Element,
    top_scaling_bases: Mapping[str, dict[str, str]],
    source_path: Path | None,
) -> _RawRom | None:
    rom_attrs = {k.lower(): v for k, v in rom_elem.attrib.items()}
    base_id = rom_attrs.get("base", "").strip() or None
    romid_fields: dict[str, str] = {}
    memmodel_endian: str | None = None
    rom_bases: dict[str, dict[str, str]] = {}
    checksums: list[XmlChecksumDef] = []
    tables: list[_RawTable] = []

    for child in rom_elem:
        ctag = _strip_ns(child.tag)
        if ctag == "romid":
            parsed_fields, parsed_mm_endian = _parse_romid_elem(child)
            romid_fields.update(parsed_fields)
            if parsed_mm_endian is not None:
                memmodel_endian = parsed_mm_endian
        elif ctag == "scalingbase":
            sb_attrs = {k.lower(): v for k, v in child.attrib.items()}
            sb_name = sb_attrs.get("name", "").strip()
            if sb_name:
                rom_bases[sb_name.lower()] = sb_attrs
        elif ctag == "checksum":
            checksums.append(_parse_checksum_elem(child))
        elif ctag == "table":
            parsed_tbl = _parse_raw_table_elem(child)
            if parsed_tbl is not None:
                tables.append(parsed_tbl)

    xmlid = (
        romid_fields.get("xmlid", "").strip()
        or romid_fields.get("internalidstring", "").strip()
        or romid_fields.get("internalidhex", "").strip()
    )
    if not xmlid:
        return None
    return _RawRom(
        xmlid=xmlid,
        base=base_id,
        romid_fields=romid_fields,
        file_scaling_bases={k: dict(v) for k, v in top_scaling_bases.items()},
        rom_scaling_bases=rom_bases,
        checksums=checksums,
        tables=tables,
        source_path=source_path,
        memmodel_endian=memmodel_endian,
    )


def _parse_xml_document(
    payload: bytes | str, *, source_path: Path | None = None
) -> tuple[list[_RawRom], dict[str, dict[str, str]]]:
    root = _safe_parse_xml_root(payload)
    root_tag = _strip_ns(root.tag)
    top_scaling_bases: dict[str, dict[str, str]] = {}
    rom_elems: list[ET.Element] = []

    if root_tag == "roms":
        for child in root:
            ctag = _strip_ns(child.tag)
            if ctag == "scalingbase":
                sb_attrs = {k.lower(): v for k, v in child.attrib.items()}
                sb_name = sb_attrs.get("name", "").strip()
                if sb_name:
                    top_scaling_bases[sb_name.lower()] = sb_attrs
            elif ctag == "rom":
                rom_elems.append(child)
    elif root_tag == "rom":
        rom_elems.append(root)
    else:
        raise ValueError(
            f"unexpected RomRaider XML root element <{root.tag}>; expected <roms> or <rom>"
        )

    raw_roms: list[_RawRom] = []
    for rom_elem in rom_elems:
        parsed_rom = _parse_rom_elem(rom_elem, top_scaling_bases, source_path)
        if parsed_rom is not None:
            raw_roms.append(parsed_rom)
    return raw_roms, top_scaling_bases


def _parse_raw_roms_from_xml_text(
    xml_text: bytes | str, *, source_path: Path | None = None
) -> list[_RawRom]:
    raw_roms, _top_bases = _parse_xml_document(xml_text, source_path=source_path)
    return raw_roms


def _resolve_keys_to_roms(
    keys: Sequence[str],
    raw_by_key: Mapping[str, _RawRom],
    *,
    extra_scaling_bases: Mapping[str, Mapping[str, str]] | None,
    extra_logparam_aliases: Mapping[str, str] | None,
    isolate: bool,
) -> tuple[list[RomDefinition], list[Exception]]:
    resolved_cache: dict[str, _RawRom] = {}
    concrete: list[RomDefinition] = []
    resolve_errors: list[Exception] = []
    for key in keys:
        try:
            resolved = _resolve_raw_rom(
                key,
                raw_by_key,
                resolved_cache,
                set(),
                extra_scaling_bases=extra_scaling_bases,
            )
            rom_def = _materialize_rom(
                resolved,
                extra_scaling_bases=extra_scaling_bases,
                extra_logparam_aliases=extra_logparam_aliases,
            )
            if rom_def is not None:
                concrete.append(rom_def)
        except _InheritanceSafetyError:
            raise
        except Exception as exc:
            if not isolate:
                raise
            resolve_errors.append(exc)
    return concrete, resolve_errors


def parse_romraider_xml(
    xml_text: bytes | str,
    *,
    source_path: Path | None = None,
    extra_base_roms: Mapping[str, _RawRom] | None = None,
    extra_scaling_bases: Mapping[str, Mapping[str, str]] | None = None,
    extra_logparam_aliases: Mapping[str, str] | None = None,
) -> RomDefinitionPack:
    """Parse a RomRaider ECU XML document string or bytes into a ``RomDefinitionPack``."""
    raw_roms, top_scaling_bases = _parse_xml_document(xml_text, source_path=source_path)
    if not raw_roms and not top_scaling_bases:
        raise ValueError("RomRaider XML contains no <rom> definitions")

    raw_by_key: dict[str, _RawRom] = {}
    if extra_base_roms is not None:
        raw_by_key.update(extra_base_roms)
    claimed_local: set[str] = set()
    order = _register_file_raw_roms(raw_roms, raw_by_key, claimed_local, allow_local_override=True)
    concrete, resolve_errors = _resolve_keys_to_roms(
        order,
        raw_by_key,
        extra_scaling_bases=extra_scaling_bases,
        extra_logparam_aliases=extra_logparam_aliases,
        isolate=len(order) > 1,
    )
    if not concrete and resolve_errors:
        raise resolve_errors[0]

    return RomDefinitionPack(
        schema_version=SCHEMA_VERSION,
        source_path=source_path,
        roms=tuple(concrete),
    )


def load_romraider_xml_files(
    paths: Iterable[Path],
    *,
    extra_base_roms: Mapping[str, _RawRom] | None = None,
    extra_scaling_bases: Mapping[str, Mapping[str, str]] | None = None,
    extra_logparam_aliases: Mapping[str, str] | None = None,
) -> dict[Path, RomDefinitionPack]:
    """Load multiple RomRaider XML files sharing a cross-file ``<rom base="...">`` pool."""
    raw_by_key: dict[str, _RawRom] = dict(extra_base_roms) if extra_base_roms is not None else {}
    shared_scalings: dict[str, dict[str, str]] = (
        {k: dict(v) for k, v in extra_scaling_bases.items()}
        if extra_scaling_bases is not None
        else {}
    )
    claimed_local: set[str] = set()
    claimed_scalings: set[str] = set()
    per_file_docs: list[tuple[Path, list[_RawRom]]] = []

    for path in paths:
        payload = safe_read_file_bytes(path)
        raw_roms, top_bases = _parse_xml_document(payload, source_path=path)
        for k, v in top_bases.items():
            if k not in claimed_scalings:
                shared_scalings[k] = dict(v)
                claimed_scalings.add(k)
        per_file_docs.append((path, raw_roms))

    per_file_keys = _register_multifile_raw_roms(per_file_docs, raw_by_key, claimed_local)
    resolved_cache: dict[str, _RawRom] = {}
    results: dict[Path, RomDefinitionPack] = {}
    for path, keys in per_file_keys:
        concrete: list[RomDefinition] = []
        for key in keys:
            resolved = _resolve_raw_rom(
                key,
                raw_by_key,
                resolved_cache,
                set(),
                extra_scaling_bases=shared_scalings,
            )
            if resolved.source_path == path:
                rom_def = _materialize_rom(
                    resolved,
                    extra_scaling_bases=shared_scalings,
                    extra_logparam_aliases=extra_logparam_aliases,
                )
                if rom_def is not None:
                    concrete.append(rom_def)
        results[path] = RomDefinitionPack(
            schema_version=SCHEMA_VERSION,
            source_path=path,
            roms=tuple(concrete),
        )
    return results


def _parse_dir_xml_documents(
    source: Path,
) -> tuple[list[tuple[Path, list[_RawRom], dict[str, dict[str, str]]]], list[Exception]]:
    xml_files = _iter_dir_xml_files(source)
    if not xml_files:
        raise FileNotFoundError(f"no *.xml files found in {source}")
    if len(xml_files) > MAX_DEF_ZIP_ENTRIES:
        raise ValueError(
            f"directory {source.name} has {len(xml_files)} XML files (limit {MAX_DEF_ZIP_ENTRIES})"
        )
    parsed_docs: list[tuple[Path, list[_RawRom], dict[str, dict[str, str]]]] = []
    errors: list[Exception] = []
    multi = len(xml_files) > 1
    remaining = MAX_DEF_ZIP_TOTAL_BYTES
    for fp in xml_files:
        try:
            payload = safe_read_file_bytes(fp, max_bytes=min(MAX_DEF_FILE_BYTES, max(0, remaining)))
            remaining -= len(payload)
            raw_roms, top_bases = _parse_xml_document(payload, source_path=fp)
            parsed_docs.append((fp, raw_roms, top_bases))
        except Exception as exc:
            if not multi:
                raise
            errors.append(exc)
    if not parsed_docs and errors:
        raise errors[0]
    return parsed_docs, errors


def _parse_source_xml_documents(
    source: Path,
) -> tuple[list[tuple[Path, list[_RawRom], dict[str, dict[str, str]]]], list[Exception]]:
    """Read and parse all XML payloads from a file, directory, or ZIP once."""
    if source.is_dir():
        return _parse_dir_xml_documents(source)

    parsed_docs: list[tuple[Path, list[_RawRom], dict[str, dict[str, str]]]] = []
    errors: list[Exception] = []
    payloads = _collect_xml_payloads_from_path(source)
    multi = len(payloads) > 1
    for entry_path, payload in payloads:
        try:
            raw_roms, top_bases = _parse_xml_document(payload, source_path=entry_path)
            parsed_docs.append((entry_path, raw_roms, top_bases))
        except Exception as exc:
            if not multi:
                raise
            errors.append(exc)
    if not parsed_docs and errors:
        raise errors[0]
    return parsed_docs, errors


class RomRaiderXmlProvider:
    """``RomFormatProvider`` for standard RomRaider ECU XML files, directories, and ZIPs."""

    format_id: str = "romraider-xml"
    display_name: str = "RomRaider ECU XML"
    extensions: tuple[str, ...] = (".xml", ".zip")

    def can_load(self, path: Path) -> bool:
        if not path.exists():
            return False
        if path.is_dir():
            return bool(_iter_dir_xml_files(path))
        if not path.is_file():
            return False
        suffix = path.suffix.lower()
        if suffix == ".xml":
            return True
        return suffix == ".zip" and self._zip_has_xml(path)

    @staticmethod
    def _zip_has_xml(path: Path) -> bool:
        try:
            with zipfile.ZipFile(path, "r") as archive:
                return any(
                    name.lower().endswith(".xml") and not _is_ignored_zip_member(name)
                    for name in archive.namelist()
                )
        except (OSError, zipfile.BadZipFile):
            return False

    def load(  # noqa: PLR0913
        self,
        path: Path,
        *,
        extra_base_roms: Mapping[str, _RawRom] | None = None,
        extra_scaling_bases: Mapping[str, Mapping[str, str]] | None = None,
        extra_logparam_aliases: Mapping[str, str] | None = None,
        preparsed_docs: Sequence[tuple[Path, list[_RawRom], dict[str, dict[str, str]]]]
        | None = None,
        preparsed_errors: Sequence[Exception] | None = None,
    ) -> RomDefinitionPack:
        source = Path(path)
        if not source.exists():
            raise FileNotFoundError(f"RomRaider XML not found: {source}")
        if preparsed_docs is None:
            parsed_docs, parse_errors = _parse_source_xml_documents(source)
        else:
            parsed_docs = list(preparsed_docs)
            parse_errors = list(preparsed_errors) if preparsed_errors is not None else []
        multi = source.is_dir() or source.suffix.lower() == ".zip"

        raw_by_key: dict[str, _RawRom] = (
            dict(extra_base_roms) if extra_base_roms is not None else {}
        )
        shared_scalings: dict[str, dict[str, str]] = (
            {k: dict(v) for k, v in extra_scaling_bases.items()}
            if extra_scaling_bases is not None
            else {}
        )
        unique_keys = _register_parsed_docs(parsed_docs, raw_by_key, shared_scalings, multi=multi)
        concrete, resolve_errors = _resolve_keys_to_roms(
            unique_keys,
            raw_by_key,
            extra_scaling_bases=shared_scalings,
            extra_logparam_aliases=extra_logparam_aliases,
            isolate=multi or len(unique_keys) > 1,
        )
        if not concrete and resolve_errors:
            raise resolve_errors[0]
        if not concrete and parse_errors:
            raise parse_errors[0]

        return RomDefinitionPack(
            schema_version=SCHEMA_VERSION,
            source_path=source,
            roms=tuple(concrete),
        )


__all__ = [
    "MAX_INHERITANCE_DEPTH",
    "RomRaiderXmlProvider",
    "_InheritanceSafetyError",
    "_RawAxis",
    "_RawRom",
    "_RawTable",
    "_UnknownBaseRomError",
    "_axis_slot",
    "_collect_xml_payloads_from_path",
    "_effective_scaling_units",
    "_index_axes_by_slot",
    "_is_ignored_zip_member",
    "_is_placeholder_identity_scaling",
    "_iter_dir_xml_files",
    "_materialize_axis",
    "_materialize_rom",
    "_materialize_scaling",
    "_materialize_table",
    "_merge_axis",
    "_merge_bits_by_position",
    "_merge_named_pairs",
    "_merge_scalings",
    "_merge_table",
    "_normalize_category",
    "_normalize_scaling_attrs",
    "_normalize_table_type",
    "_parse_bool",
    "_parse_checksum_elem",
    "_parse_endian",
    "_parse_explicit_endian",
    "_parse_filesize",
    "_parse_float_opt",
    "_parse_hex_addr",
    "_parse_hex_bytes",
    "_parse_int_auto",
    "_parse_raw_roms_from_xml_text",
    "_parse_raw_table_elem",
    "_parse_signed_hex_int",
    "_parse_source_xml_documents",
    "_parse_static_values",
    "_parse_userlevel_safe",
    "_parse_xml_document",
    "_register_file_raw_roms",
    "_resolve_raw_rom",
    "_resolve_scaling_base_chain",
    "_safe_parse_xml_root",
    "_scaling_merge_key",
    "_strip_ns",
    "clear_logparam_aliases",
    "load_romraider_xml_files",
    "parse_romraider_xml",
    "register_logparam_aliases",
]
