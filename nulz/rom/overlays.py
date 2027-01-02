"""Dynamic ROM image resolution and additive definition overlay materialization."""

from __future__ import annotations

import logging
from collections.abc import Mapping
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Any

from nulz_studio_sdk.rom_overlays import (
    OverlayTableSpec,
    RomDefinitionOverlay,
    RomDefinitionOverlayRegistry,
    RomImageResolution,
    RomImageResolverRegistry,
    RomMatchKind,
)

from nulz.rom.codec import (
    MAX_ROM_IMAGE_BYTES,
    _format_id_mismatch_warning,
    _match_image_fallback,
)
from nulz.rom.def_parsing import _parse_table_dict
from nulz.rom.models import RomDefinition, RomDefinitionPack, TableDef

if TYPE_CHECKING:
    from nulz_studio_sdk.rom_supersession import LiveTuningTableMeta

_logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class _ResolveCtx:
    image_bytes: bytes
    pack: RomDefinitionPack | None
    explicit_base: bool
    warnings: list[str]


def _resolve_base_from_resolution(
    res: RomImageResolution,
    matched_base: RomDefinition | None,
    ctx: _ResolveCtx,
    source_id: str,
) -> tuple[RomDefinition | None, bool]:
    """Resolve target ``RomDefinition`` from ``res`` while honoring explicit caller selection."""
    res_xmlid = res.resolved_xmlid
    if ctx.explicit_base:
        if matched_base is None:
            return None, False
        matches_explicit = not res_xmlid or res_xmlid.upper() == matched_base.rom_id.xmlid.upper()
        return matched_base, matches_explicit

    if res.base_definition is not None:
        resolved: RomDefinition | None = (
            res.base_definition
            if isinstance(res.base_definition, RomDefinition)
            else (ctx.pack.by_id(res_xmlid) if ctx.pack is not None and res_xmlid else None)
        )
        if resolved is None:
            raise ValueError(
                f"ROM resolver {source_id!r} returned non-RomDefinition base_definition "
                f"({type(res.base_definition).__name__}) that could not be matched in pack"
            )
        return resolved, True
    if res.base_xmlid:
        found = ctx.pack.by_id(res.base_xmlid) if ctx.pack is not None else None
        if found is None:
            raise ValueError(
                f"ROM resolver {source_id!r} referenced unknown base_xmlid {res.base_xmlid!r}"
            )
        return found, True
    return matched_base, True


def _merged_match_kind(
    existing_kind: RomMatchKind,
    incoming_kind: RomMatchKind,
    overlay: RomDefinitionOverlay | None,
) -> RomMatchKind:
    if existing_kind != "known_stock":
        return existing_kind
    if incoming_kind != "known_stock":
        return incoming_kind
    if overlay is not None and not overlay.is_empty:
        return "patched"
    return "known_stock"


def _run_image_resolvers(
    ctx: _ResolveCtx,
    matched_base: RomDefinition | None,
    resolver_registry: RomImageResolverRegistry | None,
) -> tuple[RomDefinition | None, RomImageResolution | None]:
    if resolver_registry is None:
        return matched_base, None
    for resolver in resolver_registry.providers():
        rid = str(getattr(resolver, "resolver_id", resolver))
        try:
            res = resolver.resolve_image(
                ctx.image_bytes, base_definition=matched_base, pack=ctx.pack
            )
        except Exception as exc:
            _logger.debug("RomImageResolver %r failed", rid, exc_info=True)
            ctx.warnings.append(f"ROM image resolver {rid!r} failed: {exc}")
            continue
        if res is None:
            continue
        if not isinstance(res, RomImageResolution):
            raise TypeError(
                f"RomImageResolver {rid!r} must return RomImageResolution or None, "
                f"got {type(res).__name__}"
            )
        try:
            next_base, accepted = _resolve_base_from_resolution(res, matched_base, ctx, rid)
        except ValueError as exc:
            _logger.debug("RomImageResolver %r returned invalid resolution", rid, exc_info=True)
            ctx.warnings.append(f"ROM image resolver {rid!r} failed: {exc}")
            continue
        if not accepted:
            continue
        ctx.warnings.extend(res.warnings)
        if next_base is not None and not isinstance(res.base_definition, RomDefinition):
            res = replace(
                res,
                base_definition=next_base,
                base_xmlid=res.base_xmlid or next_base.rom_id.xmlid,
            )
        if not res.resolver_id and rid:
            res = replace(res, resolver_id=rid)
        return next_base, res
    return matched_base, None


def _merge_overlay_provider_result(
    ov_res: RomImageResolution | RomDefinitionOverlay,
    existing: RomImageResolution | None,
    matched_base: RomDefinition,
    ctx: _ResolveCtx,
    provider_id: str,
) -> tuple[RomDefinition, RomImageResolution] | None:
    if isinstance(ov_res, RomDefinitionOverlay):
        if existing is None:
            has_patch = not ov_res.is_empty
            return (
                matched_base,
                RomImageResolution(
                    match_kind="patched" if has_patch else "known_stock",
                    base_definition=matched_base,
                    base_xmlid=matched_base.rom_id.xmlid,
                    overlay=ov_res,
                    overlay_provider_id=provider_id,
                ),
            )
        merged = RomImageResolution(
            match_kind=_merged_match_kind(existing.match_kind, "known_stock", ov_res),
            code_layout_id=existing.code_layout_id,
            checksum_layout_id=existing.checksum_layout_id,
            base_definition=matched_base,
            base_xmlid=matched_base.rom_id.xmlid,
            overlay=ov_res,
            warnings=existing.warnings,
            details=existing.details,
            resolver_id=existing.resolver_id,
            overlay_provider_id=provider_id,
        )
        return matched_base, merged

    next_base, accepted = _resolve_base_from_resolution(ov_res, matched_base, ctx, provider_id)
    if not accepted or next_base is None:
        return None
    if existing is None:
        final_res = RomImageResolution(
            match_kind=_merged_match_kind("known_stock", ov_res.match_kind, ov_res.overlay),
            code_layout_id=ov_res.code_layout_id,
            checksum_layout_id=ov_res.checksum_layout_id,
            base_definition=next_base,
            base_xmlid=next_base.rom_id.xmlid,
            overlay=ov_res.overlay,
            warnings=ov_res.warnings,
            details=ov_res.details,
            resolver_id=ov_res.resolver_id,
            overlay_provider_id=ov_res.overlay_provider_id or provider_id,
        )
        ctx.warnings.extend(ov_res.warnings)
        return next_base, final_res
    merged = RomImageResolution(
        match_kind=_merged_match_kind(existing.match_kind, ov_res.match_kind, ov_res.overlay),
        code_layout_id=existing.code_layout_id or ov_res.code_layout_id,
        checksum_layout_id=existing.checksum_layout_id or ov_res.checksum_layout_id,
        base_definition=next_base,
        base_xmlid=next_base.rom_id.xmlid,
        overlay=ov_res.overlay,
        warnings=(*existing.warnings, *ov_res.warnings),
        details={**dict(ov_res.details), **dict(existing.details)},
        resolver_id=existing.resolver_id or ov_res.resolver_id,
        overlay_provider_id=ov_res.overlay_provider_id or provider_id,
    )
    ctx.warnings.extend(ov_res.warnings)
    return next_base, merged


def _run_overlay_providers(
    ctx: _ResolveCtx,
    matched_base: RomDefinition,
    existing: RomImageResolution | None,
    overlay_registry: RomDefinitionOverlayRegistry | None,
) -> tuple[RomDefinition, RomImageResolution | None]:
    if overlay_registry is None or (existing is not None and existing.overlay is not None):
        return matched_base, existing
    for provider in overlay_registry.providers():
        pid = str(getattr(provider, "provider_id", provider))
        try:
            ov_res = provider.resolve_overlay(ctx.image_bytes, matched_base)
        except Exception as exc:
            _logger.debug("RomDefinitionOverlayProvider %r failed", pid, exc_info=True)
            ctx.warnings.append(f"ROM overlay provider {pid!r} failed: {exc}")
            continue
        if ov_res is None:
            continue
        if not isinstance(ov_res, (RomImageResolution, RomDefinitionOverlay)):
            raise TypeError(
                f"RomDefinitionOverlayProvider {pid!r} must return RomImageResolution, "
                f"RomDefinitionOverlay, or None, got {type(ov_res).__name__}"
            )
        try:
            merged = _merge_overlay_provider_result(ov_res, existing, matched_base, ctx, pid)
        except ValueError as exc:
            _logger.debug("RomDefinitionOverlayProvider %r merge failed", pid, exc_info=True)
            ctx.warnings.append(f"ROM overlay provider {pid!r} failed: {exc}")
            continue
        if merged is not None:
            return merged
    return matched_base, existing


def resolve_rom_image(  # noqa: PLR0913
    image_bytes: bytes,
    pack: RomDefinitionPack | None,
    *,
    base_definition: RomDefinition | None = None,
    resolver_registry: RomImageResolverRegistry | None = None,
    overlay_registry: RomDefinitionOverlayRegistry | None = None,
    warnings: list[str] | None = None,
) -> tuple[RomDefinition | None, RomImageResolution | None]:
    """Resolve ``image_bytes`` to a canonical stock base definition and optional overlay."""
    warn_list = warnings if warnings is not None else []
    initial_warn_len = len(warn_list)
    explicit_base = base_definition is not None
    fallback_base: RomDefinition | None = None
    fallback_warnings: list[str] = []
    if explicit_base:
        matched_base: RomDefinition | None = base_definition
    elif pack is not None:
        matched_base = pack.match_image(image_bytes)
        if matched_base is None:
            fallback_base = _match_image_fallback(image_bytes, pack, fallback_warnings)
            matched_base = fallback_base
    else:
        matched_base = None

    ctx = _ResolveCtx(
        image_bytes=image_bytes,
        pack=pack,
        explicit_base=explicit_base,
        warnings=warn_list,
    )
    matched_base, resolution = _run_image_resolvers(ctx, matched_base, resolver_registry)
    if matched_base is None:
        return None, resolution

    matched_base, resolution = _run_overlay_providers(
        ctx, matched_base, resolution, overlay_registry
    )
    if fallback_base is not None and matched_base is fallback_base and fallback_warnings:
        warn_list[initial_warn_len:initial_warn_len] = fallback_warnings
    return matched_base, resolution


def _resolve_and_materialize_rom_bytes(  # noqa: PLR0913
    image_bytes: bytes | bytearray,
    pack: RomDefinitionPack | None,
    *,
    definition: RomDefinition | None = None,
    source_label: str = "in-memory ROM image",
    warnings: list[str] | None = None,
    resolver_registry: RomImageResolverRegistry | None = None,
    overlay_registry: RomDefinitionOverlayRegistry | None = None,
) -> tuple[bytes, RomDefinition, RomDefinition, RomImageResolution | None, list[str]]:
    """Validate, resolve, and materialize a ROM image buffer via the canonical SDK 1.5 pipeline."""
    data = bytes(image_bytes)
    if len(data) > MAX_ROM_IMAGE_BYTES:
        raise ValueError(
            f"ROM image ({len(data)} bytes) exceeds size limit ({MAX_ROM_IMAGE_BYTES} bytes)"
        )
    warn_list: list[str] = list(warnings) if warnings is not None else []
    if definition is not None and not definition.match_image(data):
        warn_list.append(_format_id_mismatch_warning(definition, data))
    base_def, resolution = resolve_rom_image(
        data,
        pack,
        base_definition=definition,
        resolver_registry=resolver_registry,
        overlay_registry=overlay_registry,
        warnings=warn_list,
    )
    if base_def is None:
        pack_desc = (
            f"in definition pack ({len(pack.roms)} ROMs)"
            if pack is not None
            else "without a definition pack"
        )
        raise ValueError(
            f"Could not auto-detect ROM identity for {source_label} ({len(data)} bytes) {pack_desc}"
        )
    effective_def = materialize_rom_overlay(base_def, resolution)
    return data, base_def, effective_def, resolution, warn_list


def resolve_compare_image_definition(  # noqa: PLR0913
    data: bytes,
    primary_base: RomDefinition,
    *,
    pack: RomDefinitionPack | None,
    resolver_registry: RomImageResolverRegistry | None,
    overlay_registry: RomDefinitionOverlayRegistry | None,
    tolerate_overlay_error: bool = False,
) -> tuple[RomDefinition | None, RomDefinition | None, RomImageResolution | None, list[str]]:
    """Resolve a compare ROM image with optional pack, image resolvers, and overlay providers."""
    cmp_notes: list[str] = []
    if pack is not None:
        cmp_base, cmp_res = resolve_rom_image(
            data,
            pack,
            resolver_registry=resolver_registry,
            overlay_registry=overlay_registry,
            warnings=cmp_notes,
        )
    else:
        cmp_base, cmp_res = None, None
        probe_notes: list[str] = []
        if resolver_registry is not None:
            cmp_base, cmp_res = resolve_rom_image(
                data,
                None,
                base_definition=None,
                resolver_registry=resolver_registry,
                overlay_registry=overlay_registry,
                warnings=probe_notes,
            )
        if cmp_base is not None:
            cmp_notes.extend(probe_notes)
        elif primary_base.match_image(data) and (
            resolver_registry is not None or overlay_registry is not None
        ):
            cmp_base, cmp_res = resolve_rom_image(
                data,
                None,
                base_definition=primary_base,
                resolver_registry=resolver_registry,
                overlay_registry=overlay_registry,
                warnings=cmp_notes,
            )
        else:
            cmp_notes.extend(probe_notes)
    if cmp_base is None:
        cmp_def = None
    elif tolerate_overlay_error:
        try:
            cmp_def = materialize_rom_overlay(cmp_base, cmp_res)
        except ValueError as exc:
            cmp_notes.append(f"ROM overlay materialization failed: {exc}")
            cmp_def = cmp_base
            cmp_res = None
    else:
        cmp_def = materialize_rom_overlay(cmp_base, cmp_res)
    return cmp_base, cmp_def, cmp_res, cmp_notes


def _parse_overlay_added_table(entry: Any) -> TableDef:  # noqa: ANN401
    if isinstance(entry, TableDef):
        return entry
    if isinstance(entry, OverlayTableSpec):
        raw = dict(entry.definition)
        raw["id"] = entry.id
        if entry.feature_id is not None:
            raw["feature_id"] = entry.feature_id
        if entry.compare_base_table_id is not None:
            raw["compare_base_table_id"] = entry.compare_base_table_id
        return _parse_table_dict(raw)
    if isinstance(entry, Mapping):
        return _parse_table_dict(entry)
    raise TypeError(
        "RomDefinitionOverlay.added_tables entry must be TableDef, OverlayTableSpec, "
        f"or Mapping, got {type(entry).__name__}"
    )


def _apply_table_live_tuning(
    tbl: TableDef,
    *,
    allow_live_tuning: bool,
    table_live_tuning: Mapping[str, LiveTuningTableMeta],
    axis_live_tuning: Mapping[tuple[str, str], LiveTuningTableMeta],
    display_name: str | None = None,
) -> TableDef:
    next_name = display_name if display_name is not None else tbl.name
    if not allow_live_tuning:
        next_lt = None
        next_x = (
            replace(tbl.x_axis, live_tuning=None)
            if tbl.x_axis is not None and tbl.x_axis.live_tuning is not None
            else tbl.x_axis
        )
        next_y = (
            replace(tbl.y_axis, live_tuning=None)
            if tbl.y_axis is not None and tbl.y_axis.live_tuning is not None
            else tbl.y_axis
        )
    else:
        next_lt = table_live_tuning.get(tbl.id, tbl.live_tuning)
        x_meta = axis_live_tuning.get((tbl.id, "x"))
        y_meta = axis_live_tuning.get((tbl.id, "y"))
        next_x = (
            replace(tbl.x_axis, live_tuning=x_meta)
            if tbl.x_axis is not None and x_meta is not None
            else tbl.x_axis
        )
        next_y = (
            replace(tbl.y_axis, live_tuning=y_meta)
            if tbl.y_axis is not None and y_meta is not None
            else tbl.y_axis
        )

    if (
        next_name == tbl.name
        and next_lt == tbl.live_tuning
        and next_x == tbl.x_axis
        and next_y == tbl.y_axis
    ):
        return tbl
    return replace(tbl, name=next_name, live_tuning=next_lt, x_axis=next_x, y_axis=next_y)


def materialize_rom_overlay(
    base_definition: RomDefinition,
    resolution: RomImageResolution | None,
) -> RomDefinition:
    """Materialize ``resolution`` and its additive overlay onto ``base_definition``."""
    if resolution is None:
        return base_definition

    overlay = resolution.overlay
    match_kind = resolution.match_kind
    code_layout_id = resolution.code_layout_id or base_definition.code_layout_id
    checksum_layout_id = resolution.checksum_layout_id or base_definition.checksum_layout_id

    if overlay is None or overlay.is_empty:
        tables = base_definition.tables
        if base_definition.live_tuning is None:
            tables = tuple(
                _apply_table_live_tuning(
                    tbl,
                    allow_live_tuning=False,
                    table_live_tuning={},
                    axis_live_tuning={},
                )
                for tbl in tables
            )
        return replace(
            base_definition,
            tables=tables,
            detected_features=(),
            match_kind=match_kind,
            code_layout_id=code_layout_id,
            checksum_layout_id=checksum_layout_id,
        )

    effective_live_tuning = (
        overlay.live_tuning if overlay.live_tuning is not None else base_definition.live_tuning
    )
    allow_live_tuning = effective_live_tuning is not None

    updated_tables: list[TableDef] = []
    seen_ids: set[str] = set()
    for tbl in base_definition.tables:
        seen_ids.add(tbl.id)
        updated_tables.append(
            _apply_table_live_tuning(
                tbl,
                allow_live_tuning=allow_live_tuning,
                table_live_tuning=overlay.table_live_tuning,
                axis_live_tuning=overlay.axis_live_tuning,
                display_name=overlay.table_renames.get(tbl.id),
            )
        )

    for raw_entry in overlay.added_tables:
        parsed = _parse_overlay_added_table(raw_entry)
        if parsed.id in seen_ids:
            raise ValueError(
                f"overlay added_table id {parsed.id!r} collides with existing table id "
                f"in {base_definition.rom_id.xmlid!r}"
            )
        if parsed.compare_base_table_id is not None and parsed.compare_base_table_id == parsed.id:
            raise ValueError(
                f"overlay added_table {parsed.id!r} compare_base_table_id cannot equal table id"
            )
        seen_ids.add(parsed.id)
        updated_tables.append(
            _apply_table_live_tuning(
                parsed,
                allow_live_tuning=allow_live_tuning,
                table_live_tuning=overlay.table_live_tuning,
                axis_live_tuning=overlay.axis_live_tuning,
            )
        )

    return replace(
        base_definition,
        tables=tuple(updated_tables),
        live_tuning=effective_live_tuning,
        detected_features=overlay.detected_features,
        match_kind=match_kind,
        code_layout_id=code_layout_id,
        checksum_layout_id=checksum_layout_id,
    )


def definitions_effectively_equal(left: RomDefinition, right: RomDefinition) -> bool:
    """Return True when two materialized definitions represent the exact same ROM layout/state."""
    if left is right:
        return True
    return (
        left.rom_id == right.rom_id
        and left.tables == right.tables
        and left.checksum_layout == right.checksum_layout
        and left.xml_checksums == right.xml_checksums
        and left.live_tuning == right.live_tuning
        and left.detected_features == right.detected_features
        and left.match_kind == right.match_kind
        and left.code_layout_id == right.code_layout_id
        and left.checksum_layout_id == right.checksum_layout_id
    )


__all__ = [
    "definitions_effectively_equal",
    "materialize_rom_overlay",
    "resolve_compare_image_definition",
    "resolve_rom_image",
]
