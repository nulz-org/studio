"""Transactional binary ROM image session, cell/axis I/O, undo/redo, and export."""

from __future__ import annotations

import math
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Literal

from nulz.rom.codec import (
    _FLOAT32_MAX,
    _RAW_EQ_CODE,
    _STRUCT_OBJ,
    _STRUCT_SPEC,
    _UNSIGNED_SPEC,
    MAX_ROM_IMAGE_BYTES,
    MAX_UNDO_HISTORY,
    ByteChange,
    ImageSource,
    MirrorMismatch,
    MirrorParityError,
    Transaction,
    TransactionListener,
    _eval_eng_safe,
    _is_raw_scaling,
    _merge_byte_edits,
    _norm_unit,
    _pack_masked_from_source,
    _pack_scalar,
    _table_effective_bit_mask,
    _unpack_array,
    _unpack_scalar,
    match_compatible_scaling,
    match_table_in_definition,
    match_table_with_fallback,
)
from nulz.rom.def_sharded import safe_read_file_bytes
from nulz.rom.overlays import (
    _resolve_and_materialize_rom_bytes,
    definitions_effectively_equal,
    resolve_compare_image_definition,
)
from nulz.rom.scaling import ScalingDef
from nulz.rom.session_history import _normalize_optional_path, _RomSessionBase
from nulz.rom.session_rw import (
    _build_bitwise_bits_edits,
    _build_switch_edits,
    _pack_axis_updates,
    _raw_scaling_for,
    _read_axis_def_values,
    _read_bitwise_state_from_buf,
    _read_matrix_values,
    _read_switch_state_from_buf,
    _read_table_raw_bytes_from_buf,
    _resolve_scaling_selector,
    _stage_mirror_resync_edits,
)

if TYPE_CHECKING:
    from collections.abc import Iterable

    from nulz_studio_sdk.rom_overlays import (
        RomDefinitionOverlayRegistry,
        RomImageResolution,
        RomImageResolverRegistry,
    )

    from nulz.rom.checksums import ChecksumRegistry
    from nulz.rom.models import AxisDef, RomDefinition, RomDefinitionPack, TableDef


@dataclass(frozen=True)
class CompareTableMatch:
    """Resolved counterpart table in ``compare_session`` (direct or via base fallback)."""

    session: RomSession
    table: TableDef
    via_base_fallback: bool = False


class RomSession(_RomSessionBase):
    """Offline calibration editing session bound to one ROM image and definition."""

    def __init__(  # noqa: PLR0913
        self,
        definition: RomDefinition,
        image_bytes: bytes,
        *,
        source_path: Path | None = None,
        warnings: Iterable[str] = (),
        checksum_registry: ChecksumRegistry | None = None,
        base_definition: RomDefinition | None = None,
        resolution: RomImageResolution | None = None,
        resolver_registry: RomImageResolverRegistry | None = None,
        overlay_registry: RomDefinitionOverlayRegistry | None = None,
        never_saved: bool = False,
        suggested_save_path: Path | str | None = None,
    ) -> None:
        super().__init__(
            definition,
            image_bytes,
            source_path=source_path,
            warnings=warnings,
            checksum_registry=checksum_registry,
            base_definition=base_definition,
            resolution=resolution,
            resolver_registry=resolver_registry,
            overlay_registry=overlay_registry,
            never_saved=never_saved,
            suggested_save_path=suggested_save_path,
        )

    @classmethod
    def from_bytes(  # noqa: PLR0913
        cls,
        image_bytes: bytes | bytearray,
        pack: RomDefinitionPack | None = None,
        *,
        definition: RomDefinition | None = None,
        source_path: Path | str | None = None,
        suggested_save_path: Path | str | None = None,
        never_saved: bool | None = None,
        warnings: Iterable[str] = (),
        checksum_registry: ChecksumRegistry | None = None,
        resolver_registry: RomImageResolverRegistry | None = None,
        overlay_registry: RomDefinitionOverlayRegistry | None = None,
    ) -> RomSession:
        src_path = _normalize_optional_path(source_path)
        sugg_path = _normalize_optional_path(suggested_save_path)
        source_label = (
            src_path.name
            if src_path is not None
            else (sugg_path.name if sugg_path is not None else "in-memory ROM image")
        )
        data, base_def, effective_def, resolution, warn_list = _resolve_and_materialize_rom_bytes(
            image_bytes,
            pack,
            definition=definition,
            source_label=source_label,
            warnings=list(warnings),
            resolver_registry=resolver_registry,
            overlay_registry=overlay_registry,
        )
        eff_never_saved = (src_path is None) if never_saved is None else bool(never_saved)
        return cls(
            effective_def,
            data,
            source_path=src_path,
            warnings=warn_list,
            checksum_registry=checksum_registry,
            base_definition=base_def,
            resolution=resolution,
            resolver_registry=resolver_registry,
            overlay_registry=overlay_registry,
            never_saved=eff_never_saved,
            suggested_save_path=sugg_path,
        )

    @classmethod
    def open_image(  # noqa: PLR0913
        cls,
        image_path: Path | str,
        pack: RomDefinitionPack,
        *,
        definition: RomDefinition | None = None,
        checksum_registry: ChecksumRegistry | None = None,
        resolver_registry: RomImageResolverRegistry | None = None,
        overlay_registry: RomDefinitionOverlayRegistry | None = None,
    ) -> RomSession:
        path = Path(image_path)
        data = safe_read_file_bytes(path, max_bytes=MAX_ROM_IMAGE_BYTES)
        return cls.from_bytes(
            data,
            pack,
            definition=definition,
            source_path=path,
            never_saved=False,
            checksum_registry=checksum_registry,
            resolver_registry=resolver_registry,
            overlay_registry=overlay_registry,
        )

    def _attach_compare_session(  # noqa: PLR0913
        self,
        cmp_def: RomDefinition,
        cmp_base: RomDefinition,
        data: bytes,
        path: Path,
        *,
        cmp_res: RomImageResolution | None,
        warnings: list[str],
        cs_reg: ChecksumRegistry | None,
        res_reg: RomImageResolverRegistry | None,
        ov_reg: RomDefinitionOverlayRegistry | None,
    ) -> None:
        cmp_sess = type(self)(
            cmp_def,
            data,
            source_path=path,
            warnings=warnings,
            checksum_registry=cs_reg,
            base_definition=cmp_base,
            resolution=cmp_res,
            resolver_registry=res_reg,
            overlay_registry=ov_reg,
        )
        self.set_compare_session(
            cmp_sess,
            label=f"{cmp_def.rom_id.xmlid} \u00b7 {path.name}",
        )

    def load_compare(
        self,
        compare_path: Path | str,
        *,
        pack: RomDefinitionPack | None = None,
        checksum_registry: ChecksumRegistry | None = None,
        resolver_registry: RomImageResolverRegistry | None = None,
        overlay_registry: RomDefinitionOverlayRegistry | None = None,
    ) -> list[str]:
        path = Path(compare_path)
        data = safe_read_file_bytes(path, max_bytes=MAX_ROM_IMAGE_BYTES)
        res_reg = resolver_registry if resolver_registry is not None else self._resolver_registry
        ov_reg = overlay_registry if overlay_registry is not None else self._overlay_registry
        cs_reg = checksum_registry if checksum_registry is not None else self._checksum_registry

        cmp_base, cmp_def, cmp_res, cmp_notes = resolve_compare_image_definition(
            data,
            self.base_definition,
            pack=pack,
            resolver_registry=res_reg,
            overlay_registry=ov_reg,
        )
        notes: list[str] = []
        if cmp_base is not None and cmp_def is not None:
            if not definitions_effectively_equal(self.definition, cmp_def):
                self._attach_compare_session(
                    cmp_def,
                    cmp_base,
                    data,
                    path,
                    cmp_res=cmp_res,
                    warnings=cmp_notes,
                    cs_reg=cs_reg,
                    res_reg=res_reg,
                    ov_reg=ov_reg,
                )
                return cmp_notes
            id_matched_same_def = True
            notes.extend(cmp_notes)
        else:
            primary_has_overlay = not definitions_effectively_equal(
                self.definition, self.base_definition
            )
            if primary_has_overlay and self.base_definition.match_image(data):
                out_notes = [
                    *cmp_notes,
                    (
                        f"Compare image {path.name} matched base ROM "
                        f"{self.base_definition.rom_id.xmlid} without definition pack or "
                        "overlay providers; comparing against stock base definition."
                    ),
                ]
                self._attach_compare_session(
                    self.base_definition,
                    self.base_definition,
                    data,
                    path,
                    cmp_res=None,
                    warnings=out_notes,
                    cs_reg=cs_reg,
                    res_reg=res_reg,
                    ov_reg=ov_reg,
                )
                return out_notes
            notes.extend(cmp_notes)
            id_matched_same_def = (not primary_has_overlay) and self.definition.match_image(data)

        if not id_matched_same_def:
            if len(data) != len(self.stock_bytes):
                notes.append(
                    f"Compare image size {len(data)} differs from primary {len(self.stock_bytes)}"
                )
            notes.append(
                f"Compare image {path.name} does not match primary ROM ID "
                f"{self.definition.rom_id.xmlid}"
                + (
                    " and no matching ROM definition was found in loaded definition packs"
                    if pack is not None
                    else ""
                )
            )
        elif len(data) != len(self.stock_bytes) and not any(
            n.startswith("Image size ") for n in notes
        ):
            notes.append(
                f"Compare image size {len(data)} differs from primary {len(self.stock_bytes)}"
            )
        self.compare_bytes = data
        self.compare_path = path
        self.compare_session = None
        self.compare_label = path.name
        self._bump_revision(clear_compare_only=True)
        return notes

    def set_compare_session(self, other: RomSession | None, *, label: str = "") -> None:
        """Attach another open ``RomSession`` for cross-ROM comparison by table ID or name."""
        if other is self:
            raise ValueError("Cannot compare a ROM session against itself.")
        if other is None:
            self.clear_compare()
            return
        self.compare_session = other
        self.compare_bytes = None
        self.compare_path = other.source_path
        self.compare_label = label.strip() or (
            other.source_path.name if other.source_path else other.definition.rom_id.xmlid
        )
        self._bump_revision(clear_compare_only=True)

    def resolve_compare_table(self, table_id: str) -> CompareTableMatch | None:
        """Locate the matching table in ``compare_session`` (direct or via base fallback)."""
        other = self.compare_session
        if other is None:
            return None
        tbl = self.table(table_id)
        matched = match_table_with_fallback(
            tbl,
            other.definition,
            source_base_def=self.base_definition,
            target_base_def=other.base_definition,
        )
        if matched is None:
            return None
        other_tbl, via_fallback = matched
        return CompareTableMatch(
            session=other,
            table=other_tbl,
            via_base_fallback=via_fallback,
        )

    def find_compare_table(self, table_id: str) -> tuple[RomSession, TableDef] | None:
        """Locate the matching table in ``compare_session`` (direct or via base fallback)."""
        resolved = self.resolve_compare_table(table_id)
        if resolved is None:
            return None
        return (resolved.session, resolved.table)

    def clear_compare(self) -> None:
        self.compare_bytes = None
        self.compare_path = None
        self.compare_session = None
        self.compare_label = ""
        self._bump_revision(clear_compare_only=True)

    def refresh_compare_label(self, label: str, path: Path | None = None) -> None:
        """Update attached compare session metadata and invalidate compare caches."""
        self.compare_label = label
        self.compare_path = path
        self._bump_revision(clear_compare_only=True)

    def rebind_definitions(
        self,
        pack: RomDefinitionPack | None = None,
        *,
        checksum_registry: ChecksumRegistry | None = None,
        resolver_registry: RomImageResolverRegistry | None = None,
        overlay_registry: RomDefinitionOverlayRegistry | None = None,
        rebind_compare: bool = True,
    ) -> bool:
        """Re-resolve ROM definitions and checksum provider in place, preserving edits."""
        from nulz.rom.rebind import rebind_session_definitions  # noqa: PLC0415

        return rebind_session_definitions(
            self,
            pack,
            checksum_registry=checksum_registry,
            resolver_registry=resolver_registry,
            overlay_registry=overlay_registry,
            rebind_compare=rebind_compare,
        )

    def active_scaling(self, table_id: str) -> ScalingDef:
        """Return the currently active unit scaling for ``table_id``."""
        selected = self._active_table_scalings.get(table_id)
        if selected is not None:
            return selected
        tbl = self.table(table_id)
        if tbl.scaling is not None:
            return tbl.scaling
        if tbl.scalings:
            return tbl.scalings[0]
        return ScalingDef()

    @staticmethod
    def _validate_axis_name(axis: str) -> Literal["x", "y"]:
        if axis == "x":
            return "x"
        if axis == "y":
            return "y"
        raise ValueError(f"axis must be 'x' or 'y', got {axis!r}")

    @staticmethod
    def _axis_is_flipped(tbl: TableDef, axis: Literal["x", "y"], ax: AxisDef | None) -> bool:
        if ax is not None and ax.kind == "static":
            return bool(ax.flip)
        if axis == "x":
            tbl_flip = (tbl.flip_x or tbl.flip_y) if tbl.type == "2D" else tbl.flip_x
        else:
            tbl_flip = False if tbl.type == "2D" else tbl.flip_y
        ax_flip = bool(ax.flip) if ax is not None else False
        return bool(tbl_flip ^ ax_flip)

    @staticmethod
    def _raw_scaling_for(storage_type: str | None) -> ScalingDef:
        return _raw_scaling_for(storage_type)

    def set_table_scaling(self, table_id: str, selector: int | str | ScalingDef) -> ScalingDef:
        """Select active display/edit scaling for ``table_id``."""
        tbl = self.table(table_id)
        chosen = _resolve_scaling_selector(
            selector,
            tbl.available_scalings,
            tbl.storage_type,
            owner_name=tbl.name,
            kind_label="scaling",
        )
        self._active_table_scalings[table_id] = chosen
        for key in [k for k in self._matrix_cache if k[0] == table_id]:
            del self._matrix_cache[key]
        self._revision += 1
        return chosen

    def active_axis_scaling(self, table_id: str, axis: Literal["x", "y"]) -> ScalingDef:
        """Return the currently active unit scaling for an axis of ``table_id``."""
        ax_key = self._validate_axis_name(axis)
        selected = self._active_axis_scalings.get((table_id, ax_key))
        if selected is not None:
            return selected
        tbl = self.table(table_id)
        ax = tbl.x_axis if ax_key == "x" else tbl.y_axis
        if ax is None:
            return ScalingDef()
        return ax.scaling

    def set_axis_scaling(
        self,
        table_id: str,
        axis: Literal["x", "y"],
        selector: int | str | ScalingDef,
    ) -> ScalingDef:
        """Select active display/edit scaling for an axis of ``table_id``."""
        ax_key = self._validate_axis_name(axis)
        tbl = self.table(table_id)
        ax = tbl.x_axis if ax_key == "x" else tbl.y_axis
        if ax is None:
            raise ValueError(f"table {tbl.name!r} has no {ax_key}-axis")
        chosen = _resolve_scaling_selector(
            selector,
            ax.available_scalings,
            ax.storage_type,
            owner_name=ax.name,
            kind_label="axis scaling",
        )
        self._active_axis_scalings[(table_id, ax_key)] = chosen
        for key in [k for k in self._axis_cache if k[0] == table_id and k[1] == ax_key]:
            del self._axis_cache[key]
        self._revision += 1
        return chosen

    def resync_mirrors(self, table_id: str | None = None) -> int:
        """Copy primary bytes into every diverged mirror copy in one atomic transaction."""
        mismatches = self.check_mirror_parity(source="current", table_id=table_id)
        if not mismatches:
            return 0
        edits, synced_regions = _stage_mirror_resync_edits(
            self.working, mismatches, self._table_index
        )
        label = (
            f"Resync mirrors ({self.table(table_id).name})"
            if table_id is not None
            else f"Resync {synced_regions} mirrored region(s)"
        )
        committed = self._commit(
            edits,
            label=label,
            table_id=table_id,
            capture_short_term=False,
            analytics_op="resync_mirrors",
            analytics_cells=synced_regions,
        )
        return synced_regions if committed else 0

    def read_cell_raw(
        self, table_id: str, row: int, col: int, *, source: ImageSource = "current"
    ) -> int | float:
        tbl = self.table(table_id)
        buf = self._buffer(source)
        offset = self._cell_offset(tbl, row, col)
        return _unpack_scalar(buf, offset, tbl.storage_type, tbl.endian, tbl.bit_mask)

    def read_cell_bytes(
        self, table_id: str, row: int, col: int, *, source: ImageSource = "current"
    ) -> bytes:
        tbl = self.table(table_id)
        buf = self._buffer(source)
        offset = self._cell_offset(tbl, row, col)
        width = tbl.element_width
        if offset < 0 or offset + width > len(buf):
            raise IndexError(
                f"cell range [0x{offset:X}, 0x{offset + width:X}) "
                f"out of bounds for buffer of length {len(buf)}"
            )
        return bytes(buf[offset : offset + width])

    def read_table_raw_bytes(self, table_id: str, *, source: ImageSource = "current") -> bytes:
        return _read_table_raw_bytes_from_buf(self._buffer(source), self.table(table_id))

    def read_cell(
        self, table_id: str, row: int, col: int, *, source: ImageSource = "current"
    ) -> float:
        raw = self.read_cell_raw(table_id, row, col, source=source)
        scaling = self.active_scaling(table_id)
        try:
            return scaling.raw_to_eng(raw)
        except (ZeroDivisionError, ValueError, OverflowError):
            return math.nan

    def read_table_matrix_cached(
        self, table_id: str, *, source: ImageSource = "current"
    ) -> tuple[tuple[float, ...], ...]:
        """Return a cached immutable engineering-unit matrix for ``table_id``."""
        cache_key = (table_id, source)
        cached = self._matrix_cache.get(cache_key)
        if cached is not None:
            return cached
        tbl = self.table(table_id)
        buf = self._buffer(source)
        scaling = self.active_scaling(table_id)
        matrix = tuple(tuple(row) for row in _read_matrix_values(buf, tbl, scaling))
        self._matrix_cache[cache_key] = matrix
        return matrix

    def read_table_matrix(
        self,
        table_id: str,
        *,
        source: ImageSource = "current",
        scaling: ScalingDef | None = None,
    ) -> list[list[float]]:
        if scaling is None:
            return [list(row) for row in self.read_table_matrix_cached(table_id, source=source)]
        tbl = self.table(table_id)
        buf = self._buffer(source)
        return _read_matrix_values(buf, tbl, scaling)

    def read_axis_values_cached(
        self,
        table_id: str,
        axis: Literal["x", "y"],
        *,
        source: ImageSource = "current",
    ) -> tuple[float | str, ...]:
        """Return cached immutable axis breakpoints for ``table_id``."""
        ax_key = self._validate_axis_name(axis)
        cache_key = (table_id, ax_key, source)
        cached = self._axis_cache.get(cache_key)
        if cached is not None:
            return cached
        tbl = self.table(table_id)
        ax = tbl.x_axis if ax_key == "x" else tbl.y_axis
        if ax is None:
            length = tbl.cols if ax_key == "x" else tbl.rows
            vals: list[float | str] = [float(i) for i in range(length)]
        else:
            scaling = self.active_axis_scaling(table_id, ax_key)
            vals = self.read_axis_def(ax, source=source, scaling=scaling)
        if self._axis_is_flipped(tbl, ax_key, ax):
            vals = list(reversed(vals))
        result = tuple(vals)
        self._axis_cache[cache_key] = result
        return result

    def read_axis_values(
        self,
        table_id: str,
        axis: Literal["x", "y"],
        *,
        source: ImageSource = "current",
        scaling: ScalingDef | None = None,
    ) -> list[float | str]:
        if scaling is None:
            return list(self.read_axis_values_cached(table_id, axis, source=source))
        ax_key = self._validate_axis_name(axis)
        tbl = self.table(table_id)
        ax = tbl.x_axis if ax_key == "x" else tbl.y_axis
        if ax is None:
            length = tbl.cols if ax_key == "x" else tbl.rows
            vals: list[float | str] = [float(i) for i in range(length)]
        else:
            vals = self.read_axis_def(ax, source=source, scaling=scaling)
        if self._axis_is_flipped(tbl, ax_key, ax):
            vals = list(reversed(vals))
        return vals

    def read_axis_def(
        self,
        ax: AxisDef,
        *,
        source: ImageSource = "current",
        scaling: ScalingDef | None = None,
    ) -> list[float | str]:
        buf = (
            self._buffer(source)
            if ax.kind != "static" and ax.address is not None and ax.storage_type is not None
            else None
        )
        return _read_axis_def_values(buf, ax, scaling)

    def read_switch_state(
        self, table_id: str, *, source: ImageSource = "current"
    ) -> tuple[str | None, bytes]:
        return _read_switch_state_from_buf(self._buffer(source), self.table(table_id))

    def read_bitwise_state(
        self, table_id: str, *, source: ImageSource = "current"
    ) -> dict[str, bool]:
        return _read_bitwise_state_from_buf(self._buffer(source), self.table(table_id))

    def write_table_cells(
        self,
        table_id: str,
        updates: dict[tuple[int, int], float],
        *,
        label: str = "Edit cells",
    ) -> bool:
        tbl = self.table(table_id)
        if tbl.is_switch or tbl.is_bitwise:
            raise ValueError(
                f"table {tbl.name!r} ({tbl.type}) does not support numeric cell writes; "
                f"use write_switch_state/write_bitwise_bit"
            )
        scaling = self.active_scaling(table_id)
        edits: dict[int, bytes] = {}
        for (row, col), eng_val in updates.items():
            raw_val = scaling.eng_to_raw(float(eng_val))
            for base_addr in tbl.all_addresses:
                offset = self._cell_offset(tbl, row, col, base_address=base_addr)
                edits[offset] = _pack_scalar(
                    self.working, offset, tbl.storage_type, tbl.endian, raw_val, tbl.bit_mask
                )
        return self._commit(edits, label=label, table_id=table_id)

    def write_axis_values(
        self,
        table_id: str,
        axis: Literal["x", "y"],
        updates: dict[int, float],
        *,
        label: str = "Edit axis",
    ) -> bool:
        ax_key = self._validate_axis_name(axis)
        tbl = self.table(table_id)
        ax = tbl.x_axis if ax_key == "x" else tbl.y_axis
        if ax is None or not ax.is_editable or ax.address is None or ax.storage_type is None:
            raise ValueError(f"table {tbl.name!r} {ax_key}-axis is not editable in ROM")
        edits, _changed = _pack_axis_updates(
            self.working,
            ax,
            updates,
            self.active_axis_scaling(table_id, ax_key),
            flipped=self._axis_is_flipped(tbl, ax_key, ax),
        )
        return self._commit(
            edits,
            label=label,
            table_id=table_id,
            capture_short_term=False,
            analytics_op="axis_edit",
        )

    def write_switch_state(self, table_id: str, state_name: str) -> bool:
        tbl = self.table(table_id)
        edits = _build_switch_edits(self.working, tbl, state_name)
        return self._commit(
            edits, label=f"Set {tbl.name} = {state_name}", table_id=table_id, analytics_op="switch"
        )

    def write_table_and_axes(
        self,
        table_id: str,
        cell_updates: dict[tuple[int, int], float],
        axis_updates: dict[Literal["x", "y"], dict[int, float]] | None = None,
        *,
        label: str = "Edit table",
    ) -> tuple[bool, tuple[str, ...]]:
        """Atomically write table cells and optional editable axes in a single Undo transaction."""
        tbl = self.table(table_id)
        if tbl.is_switch or tbl.is_bitwise:
            raise ValueError(
                f"table {tbl.name!r} ({tbl.type}) does not support numeric cell writes"
            )
        edits: dict[int, bytes] = {}
        if cell_updates:
            scaling = self.active_scaling(table_id)
            for (row, col), eng_val in cell_updates.items():
                raw_val = scaling.eng_to_raw(float(eng_val))
                for base_addr in tbl.all_addresses:
                    offset = self._cell_offset(tbl, row, col, base_address=base_addr)
                    edits[offset] = _pack_scalar(
                        self.working, offset, tbl.storage_type, tbl.endian, raw_val, tbl.bit_mask
                    )
        copied_axes: list[str] = []
        for axis_name, updates in (axis_updates or {}).items():
            if not updates:
                continue
            ax_key = self._validate_axis_name(axis_name)
            ax = tbl.x_axis if ax_key == "x" else tbl.y_axis
            if ax is None or not ax.is_editable or ax.address is None or ax.storage_type is None:
                raise ValueError(f"table {tbl.name!r} {ax_key}-axis is not editable in ROM")
            ax_edits, ax_changed = _pack_axis_updates(
                self.working,
                ax,
                updates,
                self.active_axis_scaling(table_id, ax_key),
                flipped=self._axis_is_flipped(tbl, ax_key, ax),
            )
            edits.update(ax_edits)
            if ax_changed:
                copied_axes.append(ax_key)
        changed = self._commit(
            edits, label=label, table_id=table_id, capture_short_term=bool(cell_updates)
        )
        return changed, tuple(copied_axes) if changed else ()

    def write_bitwise_bits(
        self,
        table_id: str,
        bit_updates: dict[str, bool],
        *,
        label: str | None = None,
    ) -> int:
        """Atomically update multiple bits of a ``BitwiseSwitch`` in one Undo transaction."""
        tbl = self.table(table_id)
        edits, changed_count = _build_bitwise_bits_edits(self.working, tbl, bit_updates)
        if not edits:
            return 0
        committed = self._commit(
            edits,
            label=label or f"Update {tbl.name} bits",
            table_id=table_id,
            analytics_op="bitwise" if label is None else None,
        )
        return changed_count if committed else 0

    def write_bitwise_bit(
        self,
        table_id: str,
        bit_name: str,
        enabled: bool,  # noqa: FBT001
    ) -> bool:
        tbl = self.table(table_id)
        edits, _changed_count = _build_bitwise_bits_edits(self.working, tbl, {bit_name: enabled})
        lbl = f"Toggle {bit_name} = {'ON' if enabled else 'OFF'}"
        return self._commit(edits, label=lbl, table_id=table_id, analytics_op="bitwise")


__all__ = [
    "MAX_ROM_IMAGE_BYTES",
    "MAX_UNDO_HISTORY",
    "_FLOAT32_MAX",
    "_RAW_EQ_CODE",
    "_STRUCT_OBJ",
    "_STRUCT_SPEC",
    "_UNSIGNED_SPEC",
    "ByteChange",
    "CompareTableMatch",
    "ImageSource",
    "MirrorMismatch",
    "MirrorParityError",
    "RomSession",
    "Transaction",
    "TransactionListener",
    "_eval_eng_safe",
    "_is_raw_scaling",
    "_merge_byte_edits",
    "_norm_unit",
    "_pack_masked_from_source",
    "_pack_scalar",
    "_table_effective_bit_mask",
    "_unpack_array",
    "_unpack_scalar",
    "match_compatible_scaling",
    "match_table_in_definition",
    "match_table_with_fallback",
    "safe_read_file_bytes",
]
