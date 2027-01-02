"""Unified in-place ROM definition rebinding for open sessions and compare bindings."""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING

from nulz.rom.checksums import resolve_checksum_provider
from nulz.rom.overlays import (
    definitions_effectively_equal,
    materialize_rom_overlay,
    resolve_compare_image_definition,
    resolve_rom_image,
)
from nulz.rom.session_rw import _raw_scaling_for

if TYPE_CHECKING:
    from nulz_studio_sdk.rom_overlays import (
        RomDefinitionOverlayRegistry,
        RomImageResolution,
        RomImageResolverRegistry,
    )

    from nulz.plugins.api import ChecksumRegistry
    from nulz.rom.engine import RomSession
    from nulz.rom.manager import RomSessionManager
    from nulz.rom.models import AxisDef, RomDefinition, RomDefinitionPack, ScalingDef, TableDef


def _axis_storage_signature(ax: AxisDef | None) -> tuple[object, ...] | None:
    if ax is None:
        return None
    return (
        ax.kind,
        ax.address,
        ax.length,
        ax.storage_type,
        ax.endian,
        ax.mirrors,
        ax.flip,
    )


def _table_storage_signature(tbl: TableDef) -> tuple[object, ...]:
    return (
        tbl.type,
        tbl.address,
        tbl.size_x,
        tbl.size_y,
        tbl.storage_type,
        tbl.endian,
        tbl.mirrors,
        tbl.swap_xy,
        tbl.flip_x,
        tbl.flip_y,
        tbl.bit_mask,
        tbl.bitwise_address_masks,
        tbl.switch_regions,
        _axis_storage_signature(tbl.x_axis),
        _axis_storage_signature(tbl.y_axis),
    )


def _scaling_is_compatible(
    selected: ScalingDef,
    available: tuple[ScalingDef, ...],
    storage_type: str | None,
) -> bool:
    return selected in available or selected == _raw_scaling_for(storage_type)


def _prune_table_state(session: RomSession, old_tables: dict[str, TableDef]) -> None:
    new_tables = session._table_index  # noqa: SLF001
    short_term = session._short_term  # noqa: SLF001
    for tid in list(short_term):
        old_tbl = old_tables.get(tid)
        new_tbl = new_tables.get(tid)
        if (
            old_tbl is None
            or new_tbl is None
            or _table_storage_signature(old_tbl) != _table_storage_signature(new_tbl)
        ):
            del short_term[tid]

    table_scalings = session._active_table_scalings  # noqa: SLF001
    for tid, selected in list(table_scalings.items()):
        new_tbl = new_tables.get(tid)
        if new_tbl is None or not _scaling_is_compatible(
            selected, new_tbl.available_scalings, new_tbl.storage_type
        ):
            del table_scalings[tid]

    axis_scalings = session._active_axis_scalings  # noqa: SLF001
    for (tid, axis_name), selected in list(axis_scalings.items()):
        new_tbl = new_tables.get(tid)
        ax = (
            (new_tbl.x_axis if axis_name == "x" else new_tbl.y_axis)
            if new_tbl is not None
            else None
        )
        if ax is None or not _scaling_is_compatible(
            selected, ax.available_scalings, ax.storage_type
        ):
            del axis_scalings[(tid, axis_name)]


def _apply_rebound_definition(  # noqa: PLR0913, PLR0917
    session: RomSession,
    new_def: RomDefinition,
    new_base: RomDefinition,
    new_res: RomImageResolution | None,
    resolve_warnings: list[str],
    cs_reg: ChecksumRegistry | None,
    res_reg: RomImageResolverRegistry | None,
    ov_reg: RomDefinitionOverlayRegistry | None,
) -> None:
    old_tables = dict(session._table_index)  # noqa: SLF001
    session.definition = new_def
    session.base_definition = new_base
    session.resolution = new_res
    session._checksum_registry = cs_reg  # noqa: SLF001
    session._resolver_registry = res_reg  # noqa: SLF001
    session._overlay_registry = ov_reg  # noqa: SLF001
    session._explicit_checksum_registry = cs_reg is not None  # noqa: SLF001
    session._table_index = {table.id: table for table in new_def.tables}  # noqa: SLF001

    new_cs = resolve_checksum_provider(new_def, registry=cs_reg)
    session.checksum_provider = new_cs
    _prune_table_state(session, old_tables)

    warnings = list(resolve_warnings)
    if new_cs is None:
        warnings.append(
            f"No checksum provider registered for {new_def.rom_id.xmlid}; "
            "manual-override mode (offline .bin save preserves existing checksum bytes; "
            "ECU flashing remains blocked until checksums are verified)."
        )
    warnings.extend(
        f"Mirrored copy mismatch: {mismatch.describe()}"
        for mismatch in session.check_mirror_parity(source="current")
    )
    session.warnings = warnings


def _resolve_session_definition(
    session: RomSession,
    pack: RomDefinitionPack | None,
    *,
    res_reg: RomImageResolverRegistry | None,
    ov_reg: RomDefinitionOverlayRegistry | None,
) -> tuple[RomDefinition, RomDefinition, RomImageResolution | None, list[str]]:
    resolve_warnings: list[str] = []
    new_base: RomDefinition | None = None
    new_res: RomImageResolution | None = None
    if pack is not None:
        new_base, new_res = resolve_rom_image(
            session.stock_bytes,
            pack,
            resolver_registry=res_reg,
            overlay_registry=ov_reg,
            warnings=resolve_warnings,
        )
    if new_base is None:
        fallback_base = session.base_definition
        new_base, new_res = resolve_rom_image(
            session.stock_bytes,
            None,
            base_definition=fallback_base,
            resolver_registry=res_reg,
            overlay_registry=ov_reg,
            warnings=resolve_warnings,
        )
        if new_base is None:
            new_base = fallback_base
        resolve_warnings.append(
            f"ROM definition {fallback_base.rom_id.xmlid} is no longer in active definition "
            "sources; keeping last loaded base definition."
        )
    try:
        new_def = materialize_rom_overlay(new_base, new_res)
    except ValueError as exc:
        resolve_warnings.append(f"ROM overlay materialization failed: {exc}")
        new_def = new_base
        new_res = None
    return new_def, new_base, new_res, resolve_warnings


def _rebind_standalone_compare(
    session: RomSession,
    pack: RomDefinitionPack | None,
    *,
    cs_reg: ChecksumRegistry | None,
    res_reg: RomImageResolverRegistry | None,
    ov_reg: RomDefinitionOverlayRegistry | None,
) -> None:
    if session.compare_session is not None:
        cmp_sess = session.compare_session
        cmp_data = cmp_sess.stock_bytes
        cmp_path = cmp_sess.source_path or session.compare_path
        cmp_name = cmp_path.name if cmp_path is not None else cmp_sess.definition.rom_id.xmlid
        cmp_base, cmp_def, cmp_res, cmp_notes = resolve_compare_image_definition(
            cmp_data,
            session.base_definition,
            pack=pack,
            resolver_registry=res_reg,
            overlay_registry=ov_reg,
            tolerate_overlay_error=True,
        )
        if cmp_base is not None and cmp_def is not None:
            if not definitions_effectively_equal(session.definition, cmp_def):
                _apply_rebound_definition(
                    cmp_sess, cmp_def, cmp_base, cmp_res, cmp_notes, cs_reg, res_reg, ov_reg
                )
                cmp_sess._bump_revision()  # noqa: SLF001
                session.compare_label = f"{cmp_def.rom_id.xmlid} \u00b7 {cmp_name}"
            else:
                session.compare_bytes = cmp_data
                session.compare_session = None
                session.compare_path = cmp_path
                session.compare_label = cmp_name
            return

        primary_has_overlay = not definitions_effectively_equal(
            session.definition, session.base_definition
        )
        if primary_has_overlay and session.base_definition.match_image(cmp_data):
            _apply_rebound_definition(
                cmp_sess,
                session.base_definition,
                session.base_definition,
                None,
                cmp_notes,
                cs_reg,
                res_reg,
                ov_reg,
            )
            cmp_sess._bump_revision()  # noqa: SLF001
            session.compare_label = f"{session.base_definition.rom_id.xmlid} \u00b7 {cmp_name}"
            return

        rebind_session_definitions(
            cmp_sess,
            None,
            checksum_registry=cs_reg,
            resolver_registry=res_reg,
            overlay_registry=ov_reg,
            rebind_compare=False,
        )
        if definitions_effectively_equal(session.definition, cmp_sess.definition):
            session.compare_bytes = cmp_data
            session.compare_session = None
            session.compare_path = cmp_path
            session.compare_label = cmp_name
        else:
            session.compare_label = f"{cmp_sess.definition.rom_id.xmlid} \u00b7 {cmp_name}"
        return

    if session.compare_bytes is not None:
        cmp_data = session.compare_bytes
        cmp_path = session.compare_path
        attach_path = (
            cmp_path if cmp_path is not None else Path(session.compare_label or "compare.bin")
        )
        cmp_base, cmp_def, cmp_res, cmp_notes = resolve_compare_image_definition(
            cmp_data,
            session.base_definition,
            pack=pack,
            resolver_registry=res_reg,
            overlay_registry=ov_reg,
            tolerate_overlay_error=True,
        )
        if cmp_base is not None and cmp_def is not None:
            if not definitions_effectively_equal(session.definition, cmp_def):
                session._attach_compare_session(  # noqa: SLF001
                    cmp_def,
                    cmp_base,
                    cmp_data,
                    attach_path,
                    cmp_res=cmp_res,
                    warnings=cmp_notes,
                    cs_reg=cs_reg,
                    res_reg=res_reg,
                    ov_reg=ov_reg,
                )
            return
        primary_has_overlay = not definitions_effectively_equal(
            session.definition, session.base_definition
        )
        if primary_has_overlay and session.base_definition.match_image(cmp_data):
            session._attach_compare_session(  # noqa: SLF001
                session.base_definition,
                session.base_definition,
                cmp_data,
                attach_path,
                cmp_res=None,
                warnings=cmp_notes,
                cs_reg=cs_reg,
                res_reg=res_reg,
                ov_reg=ov_reg,
            )


def rebind_session_definitions(  # noqa: PLR0913
    session: RomSession,
    pack: RomDefinitionPack | None = None,
    *,
    checksum_registry: ChecksumRegistry | None = None,
    resolver_registry: RomImageResolverRegistry | None = None,
    overlay_registry: RomDefinitionOverlayRegistry | None = None,
    rebind_compare: bool = True,
) -> bool:
    """Re-resolve ``session`` against ``pack`` while preserving working edits and undo history."""
    cs_reg = (
        checksum_registry if checksum_registry is not None else session._checksum_registry  # noqa: SLF001
    )
    res_reg = (
        resolver_registry if resolver_registry is not None else session._resolver_registry  # noqa: SLF001
    )
    ov_reg = (
        overlay_registry if overlay_registry is not None else session._overlay_registry  # noqa: SLF001
    )
    new_def, new_base, new_res, resolve_warnings = _resolve_session_definition(
        session,
        pack,
        res_reg=res_reg,
        ov_reg=ov_reg,
    )
    _apply_rebound_definition(
        session,
        new_def,
        new_base,
        new_res,
        resolve_warnings,
        cs_reg,
        res_reg,
        ov_reg,
    )
    if rebind_compare:
        _rebind_standalone_compare(
            session,
            pack,
            cs_reg=cs_reg,
            res_reg=res_reg,
            ov_reg=ov_reg,
        )
    session._bump_revision()  # noqa: SLF001
    return True


def rebind_manager_definitions(
    manager: RomSessionManager,
    pack: RomDefinitionPack | None = None,
    *,
    checksum_registry: ChecksumRegistry | None = None,
    resolver_registry: RomImageResolverRegistry | None = None,
    overlay_registry: RomDefinitionOverlayRegistry | None = None,
) -> int:
    """Rebind every managed ROM session and standalone compare session in ``manager``."""
    cs_reg = (
        checksum_registry if checksum_registry is not None else manager._checksum_registry  # noqa: SLF001
    )
    res_reg = (
        resolver_registry if resolver_registry is not None else manager._resolver_registry  # noqa: SLF001
    )
    ov_reg = (
        overlay_registry if overlay_registry is not None else manager._overlay_registry  # noqa: SLF001
    )
    count = 0
    for sid in tuple(manager._order):  # noqa: SLF001
        entry = manager._entries.get(sid)  # noqa: SLF001
        if entry is None:
            continue
        entry.session.rebind_definitions(
            pack,
            checksum_registry=cs_reg,
            resolver_registry=res_reg,
            overlay_registry=ov_reg,
            rebind_compare=(entry.compare_session_id is None),
        )
        count += 1
    for sid in tuple(manager._order):  # noqa: SLF001
        entry = manager._entries.get(sid)  # noqa: SLF001
        if entry is None or entry.compare_session_id is None:
            continue
        cmp_entry = manager._entries.get(entry.compare_session_id)  # noqa: SLF001
        if cmp_entry is not None:
            entry.session.refresh_compare_label(
                cmp_entry.stable_title(),
                cmp_entry.session.source_path,
            )
    return count


__all__ = [
    "rebind_manager_definitions",
    "rebind_session_definitions",
]
