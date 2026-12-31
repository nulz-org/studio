"""Multi-ROM session manager, cross-ROM table matching, and full-table copy (#243)."""

from __future__ import annotations

import math
from collections.abc import Set as AbstractSet
from dataclasses import dataclass, replace
from pathlib import Path
from typing import TYPE_CHECKING, Literal

from nulz import analytics as dashboard_analytics
from nulz.rom.codec import (
    match_bitwise_bit_names,
    match_compatible_scaling,
    match_table_in_definition,
    match_table_with_fallback,
)
from nulz.rom.engine import RomSession
from nulz.rom.manager_paths import paths_equal as _paths_equal
from nulz.rom.manager_paths import resolve_path as _resolve_path
from nulz.rom.rebind import rebind_manager_definitions

if TYPE_CHECKING:
    from collections.abc import Sequence

    from nulz_studio_sdk.rom_overlays import (
        RomDefinitionOverlayRegistry,
        RomImageResolverRegistry,
    )

    from nulz.rom.checksums import ChecksumRegistry
    from nulz.rom.models import RomDefinition, RomDefinitionPack, TableDef


@dataclass
class ManagedRomSession:
    """One open ROM session tracked inside ``RomSessionManager``."""

    session_id: str
    session: RomSession
    label: str
    compare_session_id: str | None = None

    @property
    def xmlid(self) -> str:
        return self.session.definition.rom_id.xmlid

    @property
    def is_dirty(self) -> bool:
        return self.session.is_dirty

    def stable_title(self) -> str:
        return f"{self.xmlid} · {self.label}"

    def display_title(self) -> str:
        star = " *" if self.is_dirty else ""
        return f"{self.stable_title()}{star}"


@dataclass(frozen=True)
class CrossRomCopyResult:
    """Summary of copying one calibration table between two open ROM sessions."""

    source_rom_id: str
    target_rom_id: str
    source_table_id: str
    target_table_id: str
    table_name: str
    cells_copied: int
    axes_copied: tuple[str, ...] = ()
    warnings: tuple[str, ...] = ()
    via_base_fallback: bool = False


@dataclass(frozen=True)
class SaveSessionAsResult:
    """Outcome of saving and rebinding a managed ROM session to a destination path."""

    path: Path
    label: str
    closed_conflicts: tuple[ManagedRomSession, ...] = ()


class RomPathCollisionError(ValueError):
    """Raised when saving/rebinding a ROM path collides with other open ROM sessions."""

    def __init__(
        self,
        path: Path,
        conflicting_sessions: tuple[ManagedRomSession, ...],
    ) -> None:
        self.path = path
        self.conflicting_sessions = conflicting_sessions
        titles = ", ".join(entry.display_title() for entry in self.conflicting_sessions)
        super().__init__(
            f"ROM image path {self.path} is already open in another session ({titles})."
        )


def find_matching_table(
    source_tbl: TableDef,
    target_def: RomDefinition,
    *,
    source_base_def: RomDefinition | None = None,
    target_base_def: RomDefinition | None = None,
) -> TableDef | None:
    """Match ``source_tbl`` in ``target_def`` prioritizing exact ID/type before name."""
    return match_table_in_definition(
        source_tbl,
        target_def,
        source_base_def=source_base_def,
        target_base_def=target_base_def,
    )


def find_matching_table_with_fallback(
    source_tbl: TableDef,
    target_def: RomDefinition,
    *,
    source_base_def: RomDefinition | None = None,
    target_base_def: RomDefinition | None = None,
) -> tuple[TableDef, bool] | None:
    """Match ``source_tbl`` in ``target_def`` directly or via ``compare_base_table_id``."""
    return match_table_with_fallback(
        source_tbl,
        target_def,
        source_base_def=source_base_def,
        target_base_def=target_base_def,
    )


def _copy_switch_table(
    source_session: RomSession,
    src_tbl: TableDef,
    target_session: RomSession,
    dst_tbl: TableDef,
) -> CrossRomCopyResult:
    src_rid = source_session.definition.rom_id.xmlid
    dst_rid = target_session.definition.rom_id.xmlid
    if not (src_tbl.is_switch and dst_tbl.is_switch):
        raise ValueError(
            f"Cannot copy between incompatible table types {src_tbl.type!r} and {dst_tbl.type!r}"
        )
    src_name, src_raw = source_session.read_switch_state(src_tbl.id)
    chosen_state: str | None = None
    dst_states = dst_tbl.states or ()
    if src_name is not None:
        chosen_state = next(
            (st.name for st in dst_states if st.name.casefold() == src_name.casefold()),
            None,
        )
    if chosen_state is None:
        for st in dst_states:
            st_bytes = (
                b"".join(seg_data for _a, seg_data in st.segments)
                if st.is_multi_segment
                else st.data
            )
            if st_bytes == src_raw:
                chosen_state = st.name
                break
    if chosen_state is None:
        raise ValueError(
            f"Source switch state {src_name or src_raw.hex()!r} has no matching state in "
            f"{dst_rid}:{dst_tbl.name}"
        )
    cells_copied = 1 if target_session.write_switch_state(dst_tbl.id, chosen_state) else 0
    return CrossRomCopyResult(
        source_rom_id=src_rid,
        target_rom_id=dst_rid,
        source_table_id=src_tbl.id,
        target_table_id=dst_tbl.id,
        table_name=dst_tbl.name,
        cells_copied=cells_copied,
    )


def _copy_bitwise_table(
    source_session: RomSession,
    src_tbl: TableDef,
    target_session: RomSession,
    dst_tbl: TableDef,
) -> CrossRomCopyResult:
    src_rid = source_session.definition.rom_id.xmlid
    dst_rid = target_session.definition.rom_id.xmlid
    if not (src_tbl.is_bitwise and dst_tbl.is_bitwise):
        raise ValueError(
            f"Cannot copy between incompatible table types {src_tbl.type!r} and {dst_tbl.type!r}"
        )
    src_bits = source_session.read_bitwise_state(src_tbl.id)
    dst_names = [b.name for b in (dst_tbl.bits or ())]
    matched = match_bitwise_bit_names(src_bits, dst_names)
    bit_updates: dict[str, bool] = {}
    warnings: list[str] = []
    for bname, enabled in src_bits.items():
        dst_name = matched.get(bname)
        if dst_name is None:
            warnings.append(f"Skipped unmatched bit {bname!r}")
            continue
        bit_updates[dst_name] = enabled
    cells_copied = (
        target_session.write_bitwise_bits(
            dst_tbl.id, bit_updates, label=f"Copy {src_tbl.name} from {src_rid}"
        )
        if bit_updates
        else 0
    )
    return CrossRomCopyResult(
        source_rom_id=src_rid,
        target_rom_id=dst_rid,
        source_table_id=src_tbl.id,
        target_table_id=dst_tbl.id,
        table_name=dst_tbl.name,
        cells_copied=cells_copied,
        warnings=tuple(warnings),
    )


def _collect_axis_copy_updates(
    source_session: RomSession,
    src_tbl: TableDef,
    target_session: RomSession,
    dst_tbl: TableDef,
    warnings: list[str],
) -> dict[Literal["x", "y"], dict[int, float]]:
    axis_updates: dict[Literal["x", "y"], dict[int, float]] = {}
    axis_pairs: tuple[tuple[Literal["x", "y"], object, object], ...] = (
        ("x", src_tbl.x_axis, dst_tbl.x_axis),
        ("y", src_tbl.y_axis, dst_tbl.y_axis),
    )
    for axis_name, _s, _d in axis_pairs:
        src_ax = src_tbl.x_axis if axis_name == "x" else src_tbl.y_axis
        dst_ax = dst_tbl.x_axis if axis_name == "x" else dst_tbl.y_axis
        if src_ax is None or dst_ax is None or not dst_ax.is_editable:
            continue
        dst_ax_sc = target_session.active_axis_scaling(dst_tbl.id, axis_name)
        if not dst_ax_sc.is_writable:
            continue
        if src_ax.kind == "static":
            src_ax_sc = src_ax.scaling
            src_ax_avail = (src_ax.scaling,)
        else:
            src_ax_sc = source_session.active_axis_scaling(src_tbl.id, axis_name)
            src_ax_avail = src_ax.available_scalings
        compat_ax_sc = match_compatible_scaling(src_ax_avail, src_ax_sc, dst_ax_sc)
        if compat_ax_sc is None:
            warnings.append(
                f"Skipped {axis_name.upper()} axis copy: unit mismatch "
                f"({src_ax_sc.units or 'raw'} vs {dst_ax_sc.units or 'raw'})"
            )
            continue
        try:
            src_vals = source_session.read_axis_values(src_tbl.id, axis_name, scaling=compat_ax_sc)
        except (IndexError, ValueError):
            continue
        ax_len = min(len(src_vals), dst_ax.length)
        ax_map = {
            idx: float(src_vals[idx])
            for idx in range(ax_len)
            if isinstance(src_vals[idx], (int, float)) and math.isfinite(float(src_vals[idx]))
        }
        if ax_map:
            axis_updates[axis_name] = ax_map
    return axis_updates


def _snapshot_cell_bytes(
    target_session: RomSession,
    dst_tbl: TableDef,
    coords: dict[tuple[int, int], float],
) -> dict[tuple[int, int], tuple[bytes, ...]]:
    w = dst_tbl.element_width
    buf = target_session.working
    buf_len = len(buf)
    snaps_by_coord: dict[tuple[int, int], tuple[bytes, ...]] = {}
    for r, c in coords:
        snaps_by_coord[(r, c)] = tuple(
            bytes(buf[off : off + w])
            for base_addr in dst_tbl.all_addresses
            for off in (base_addr + dst_tbl.storage_index(r, c) * w,)
            if off >= 0 and off + w <= buf_len
        )
    return snaps_by_coord


def _resolve_copy_target_table(
    source_session: RomSession,
    src_tbl: TableDef,
    target_session: RomSession,
    target_table_id: str | None,
) -> TableDef:
    if target_table_id is not None:
        return target_session.table(target_table_id)
    matched = find_matching_table(
        src_tbl,
        target_session.definition,
        source_base_def=source_session.base_definition,
        target_base_def=target_session.base_definition,
    )
    if matched is None:
        raise KeyError(
            f"Target ROM {target_session.definition.rom_id.xmlid!r} has no table "
            f"matching {src_tbl.name!r}"
        )
    return matched


def _copy_numeric_table(
    source_session: RomSession,
    src_tbl: TableDef,
    target_session: RomSession,
    dst_tbl: TableDef,
    *,
    copy_axes: bool,
) -> CrossRomCopyResult:
    src_rid = source_session.definition.rom_id.xmlid
    dst_rid = target_session.definition.rom_id.xmlid
    dst_scaling = target_session.active_scaling(dst_tbl.id)
    if not dst_scaling.is_writable:
        raise ValueError(
            f"Target table {dst_tbl.name!r} scaling ({dst_scaling.units}) is read-only"
        )
    src_active_sc = source_session.active_scaling(src_tbl.id)
    src_compat_sc = match_compatible_scaling(src_tbl.available_scalings, src_active_sc, dst_scaling)
    if src_compat_sc is None:
        raise ValueError(
            f"Unit mismatch copying {src_tbl.name!r}: source {src_rid} uses "
            f"{src_active_sc.units or 'raw'!r}, target {dst_rid} uses "
            f"{dst_scaling.units or 'raw'!r}. Switch to matching units first."
        )

    warnings: list[str] = []
    src_mat = source_session.read_table_matrix(src_tbl.id, source="current", scaling=src_compat_sc)
    rows = min(src_tbl.rows, dst_tbl.rows)
    cols = min(src_tbl.cols, dst_tbl.cols)
    if (src_tbl.rows, src_tbl.cols) != (dst_tbl.rows, dst_tbl.cols):
        warnings.append(
            f"Shape mismatch ({src_tbl.rows}x{src_tbl.cols} -> {dst_tbl.rows}x{dst_tbl.cols}); "
            f"copied overlapping {rows}x{cols} region"
        )

    updates = {
        (r, c): src_mat[r][c]
        for r in range(rows)
        for c in range(cols)
        if math.isfinite(src_mat[r][c])
    }
    axis_updates = (
        _collect_axis_copy_updates(source_session, src_tbl, target_session, dst_tbl, warnings)
        if copy_axes
        else {}
    )

    cells_copied = 0
    axes_copied: list[str] = []
    if updates or axis_updates:
        before_snaps = _snapshot_cell_bytes(target_session, dst_tbl, updates) if updates else {}
        changed, axes_done = target_session.write_table_and_axes(
            dst_tbl.id,
            updates,
            axis_updates,
            label=f"Copy {src_tbl.name} from {src_rid}",
        )
        if changed:
            if updates:
                after_snaps = _snapshot_cell_bytes(target_session, dst_tbl, updates)
                cells_copied = sum(
                    1 for coord, prev in before_snaps.items() if after_snaps[coord] != prev
                )
            axes_copied.extend(axes_done)

    return CrossRomCopyResult(
        source_rom_id=src_rid,
        target_rom_id=dst_rid,
        source_table_id=src_tbl.id,
        target_table_id=dst_tbl.id,
        table_name=dst_tbl.name,
        cells_copied=cells_copied,
        axes_copied=tuple(axes_copied),
        warnings=tuple(warnings),
    )


def copy_table_between_sessions(
    source_session: RomSession,
    source_table_id: str,
    target_session: RomSession,
    target_table_id: str | None = None,
    *,
    copy_axes: bool = True,
) -> CrossRomCopyResult:
    """Copy a full table (values + optional editable axes) between two ROM sessions."""
    src_tbl = source_session.table(source_table_id)
    dst_tbl = _resolve_copy_target_table(source_session, src_tbl, target_session, target_table_id)

    if src_tbl.is_switch or dst_tbl.is_switch:
        return _copy_switch_table(source_session, src_tbl, target_session, dst_tbl)
    if src_tbl.is_bitwise or dst_tbl.is_bitwise:
        return _copy_bitwise_table(source_session, src_tbl, target_session, dst_tbl)
    if src_tbl.storage_type == "bloblist" or dst_tbl.storage_type == "bloblist":
        raise ValueError("Cannot numerically copy bloblist tables across ROMs")
    return _copy_numeric_table(
        source_session, src_tbl, target_session, dst_tbl, copy_axes=copy_axes
    )


def copy_table_from_compare(
    session: RomSession,
    target_table_id: str,
    *,
    copy_axes: bool = True,
) -> CrossRomCopyResult:
    """Copy a table from the attached Compare ROM (session or raw bytes) into ``session``."""
    if not session.has_compare:
        raise ValueError("No compare ROM is loaded.")
    dst_tbl = session.table(target_table_id)
    if session.compare_session is not None:
        resolved = session.resolve_compare_table(target_table_id)
        if resolved is None:
            feat = (
                session.definition.feature_by_id(dst_tbl.feature_id)
                if dst_tbl.feature_id is not None
                else None
            )
            if dst_tbl.feature_id is not None:
                feat_lbl = feat.label if feat is not None else dst_tbl.feature_id
                raise KeyError(
                    f"Feature {feat_lbl!r} table {dst_tbl.name!r} is not present in compare ROM "
                    f"{session.compare_session.definition.rom_id.xmlid}"
                )
            raise KeyError(
                f"Table {dst_tbl.name!r} not found in compare ROM "
                f"{session.compare_session.definition.rom_id.xmlid}"
            )
        result = copy_table_between_sessions(
            resolved.session,
            resolved.table.id,
            session,
            target_table_id,
            copy_axes=copy_axes,
        )
        return replace(result, via_base_fallback=True) if resolved.via_base_fallback else result
    if session.compare_bytes is None:
        raise ValueError("No compare ROM is loaded.")
    cmp_sess = RomSession(
        session.definition,
        session.compare_bytes,
        source_path=session.compare_path,
    )
    cmp_sess.set_table_scaling(target_table_id, session.active_scaling(target_table_id))
    if dst_tbl.x_axis is not None:
        cmp_sess.set_axis_scaling(
            target_table_id, "x", session.active_axis_scaling(target_table_id, "x")
        )
    if dst_tbl.y_axis is not None:
        cmp_sess.set_axis_scaling(
            target_table_id, "y", session.active_axis_scaling(target_table_id, "y")
        )
    return copy_table_between_sessions(
        cmp_sess,
        target_table_id,
        session,
        target_table_id,
        copy_axes=copy_axes,
    )


class RomSessionManager:
    """Manages multiple simultaneously open ``RomSession`` instances and cross-ROM compare/copy."""

    def __init__(
        self,
        *,
        checksum_registry: ChecksumRegistry | None = None,
        resolver_registry: RomImageResolverRegistry | None = None,
        overlay_registry: RomDefinitionOverlayRegistry | None = None,
    ) -> None:
        self._entries: dict[str, ManagedRomSession] = {}
        self._order: list[str] = []
        self._active_id: str | None = None
        self._seq: int = 0
        self._checksum_registry = checksum_registry
        self._resolver_registry = resolver_registry
        self._overlay_registry = overlay_registry

    def _next_id(self) -> str:
        self._seq += 1
        return f"rom-{self._seq}"

    def _unique_label(self, base: str) -> str:
        existing = {entry.label for entry in self._entries.values()}
        if base not in existing:
            return base
        n = 2
        while f"{base} ({n})" in existing:
            n += 1
        return f"{base} ({n})"

    @property
    def active_session_id(self) -> str | None:
        return self._active_id

    @property
    def active_session(self) -> RomSession | None:
        if self._active_id is None:
            return None
        entry = self._entries.get(self._active_id)
        return entry.session if entry is not None else None

    @property
    def active_entry(self) -> ManagedRomSession | None:
        if self._active_id is None:
            return None
        return self._entries.get(self._active_id)

    @property
    def sessions(self) -> tuple[ManagedRomSession, ...]:
        return tuple(self._entries[sid] for sid in self._order if sid in self._entries)

    def __len__(self) -> int:
        return len(self._order)

    def has_session(self, session_id: str) -> bool:
        return session_id in self._entries

    def entry(self, session_id: str) -> ManagedRomSession:
        item = self._entries.get(session_id)
        if item is None:
            raise KeyError(f"Unknown ROM session_id: {session_id!r}")
        return item

    def get(self, session_id: str) -> RomSession:
        return self.entry(session_id).session

    def find_path_conflicts(
        self,
        path: Path | str,
        *,
        exclude_session_id: str | None = None,
    ) -> tuple[ManagedRomSession, ...]:
        """Return open sessions bound to ``path``, excluding ``exclude_session_id``."""
        target = _resolve_path(path)
        if target is None:
            return ()
        conflicts: list[ManagedRomSession] = []
        for entry in self.sessions:
            if exclude_session_id is not None and entry.session_id == exclude_session_id:
                continue
            src = entry.session.source_path
            if src is None:
                continue
            resolved_src = _resolve_path(src)
            if resolved_src is not None and _paths_equal(resolved_src, target):
                conflicts.append(entry)
        return tuple(conflicts)

    def find_by_path(
        self,
        path: Path | str,
        *,
        definition: RomDefinition | None = None,
    ) -> ManagedRomSession | None:
        target = _resolve_path(path)
        if target is None:
            return None
        for entry in self.sessions:
            src = entry.session.source_path
            if src is None:
                continue
            resolved_src = _resolve_path(src)
            if (
                resolved_src is not None
                and _paths_equal(resolved_src, target)
                and (
                    definition is None
                    or definition in (entry.session.definition, entry.session.base_definition)
                )
            ):
                return entry
        return None

    def open_session(
        self,
        session: RomSession,
        *,
        label: str | None = None,
        activate: bool = True,
    ) -> str:
        base_label = (
            label.strip()
            if label is not None and label.strip()
            else (
                session.source_path.name
                if session.source_path is not None
                else session.definition.rom_id.xmlid
            )
        )
        sid = self._next_id()
        managed = ManagedRomSession(
            session_id=sid,
            session=session,
            label=self._unique_label(base_label),
        )
        self._entries[sid] = managed
        self._order.append(sid)
        if activate or self._active_id is None:
            self._active_id = sid
        dashboard_analytics.track_rom_opened(
            def_format=str(getattr(session.definition, "format_id", "") or "unknown"),
            has_checksum_provider=session.has_checksum_provider,
            open_rom_count=len(self._entries),
        )
        return sid

    def open_image(
        self,
        image_path: Path | str,
        pack: RomDefinitionPack,
        *,
        definition: RomDefinition | None = None,
        activate: bool = True,
        reuse_existing: bool = False,
    ) -> tuple[str, RomSession]:
        if reuse_existing:
            existing = self.find_by_path(image_path, definition=definition)
            if existing is not None:
                if activate:
                    self._active_id = existing.session_id
                return existing.session_id, existing.session
        session = RomSession.open_image(
            image_path,
            pack,
            definition=definition,
            checksum_registry=self._checksum_registry,
            resolver_registry=self._resolver_registry,
            overlay_registry=self._overlay_registry,
        )
        sid = self.open_session(session, activate=activate)
        return sid, session

    def set_active(self, session_id: str) -> RomSession:
        item = self.entry(session_id)
        self._active_id = item.session_id
        return item.session

    def _close_conflicting_sessions(
        self,
        owner_session_id: str,
        conflicts: Sequence[ManagedRomSession],
    ) -> tuple[ManagedRomSession, ...]:
        closed: list[ManagedRomSession] = []
        active_was_closed = False
        for conflict in conflicts:
            if conflict.session_id == owner_session_id or conflict.session_id not in self._entries:
                continue
            if conflict.session_id == self._active_id:
                active_was_closed = True
            self.close_session(conflict.session_id)
            closed.append(conflict)
        if active_was_closed and owner_session_id in self._entries:
            self._active_id = owner_session_id
        return tuple(closed)

    def save_session_as(
        self,
        session_id: str,
        output_path: Path | str,
        *,
        recalculate_checksums: bool = True,
        verify_mirrors: bool = True,
        on_collision: Literal["error", "replace"] | AbstractSet[str] = "error",
    ) -> SaveSessionAsResult:
        """Atomically save and rebind ``session_id`` to ``output_path`` with collision handling.

        ``on_collision`` may be ``"error"`` (reject any colliding open session), ``"replace"``
        (close any colliding open session after atomic write), or a set of approved colliding
        ``session_id`` values (close only those sessions; reject any unapproved collision before
        writing).
        """
        is_allowlist = isinstance(on_collision, AbstractSet)
        if not is_allowlist and on_collision not in ("error", "replace"):
            raise ValueError(f"Unsupported on_collision policy: {on_collision!r}")
        item = self.entry(session_id)
        normalized_path = Path(output_path).expanduser()
        pre_conflicts = self.find_path_conflicts(normalized_path, exclude_session_id=session_id)
        if pre_conflicts:
            resolved = _resolve_path(normalized_path) or normalized_path
            if on_collision == "error":
                raise RomPathCollisionError(resolved, pre_conflicts)
            if is_allowlist:
                unapproved = tuple(c for c in pre_conflicts if c.session_id not in on_collision)
                if unapproved:
                    raise RomPathCollisionError(resolved, unapproved)

        out = item.session.save_as(
            normalized_path,
            recalculate_checksums=recalculate_checksums,
            verify_mirrors=verify_mirrors,
        )

        closed: tuple[ManagedRomSession, ...] = ()
        if pre_conflicts:
            closed = self._close_conflicting_sessions(session_id, pre_conflicts)

        label = self.rename_session(session_id, out.name)
        return SaveSessionAsResult(path=out, label=label, closed_conflicts=closed)

    def rename_session(self, session_id: str, base_label: str) -> str:
        item = self.entry(session_id)
        clean = base_label.strip() or item.xmlid
        existing = {e.label for sid, e in self._entries.items() if sid != session_id}
        if clean not in existing:
            item.label = clean
        else:
            n = 2
            while f"{clean} ({n})" in existing:
                n += 1
            item.label = f"{clean} ({n})"
        for other in self._entries.values():
            if (
                other.compare_session_id == session_id
                and other.session.compare_session is item.session
            ):
                other.session.refresh_compare_label(item.stable_title(), item.session.source_path)
        return item.label

    def close_session(self, session_id: str) -> RomSession | None:
        item = self._entries.pop(session_id, None)
        if item is None:
            return None
        if session_id in self._order:
            self._order.remove(session_id)
        # Detach any sessions comparing against the closed session (keep unrelated file compares).
        for other in self._entries.values():
            if other.compare_session_id == session_id:
                other.compare_session_id = None
            if other.session.compare_session is item.session:
                other.compare_session_id = None
                other.session.clear_compare()
        if self._active_id == session_id:
            self._active_id = self._order[-1] if self._order else None
        return item.session

    def dirty_sessions(self) -> tuple[ManagedRomSession, ...]:
        return tuple(entry for entry in self.sessions if entry.is_dirty)

    def rebind_definitions(
        self,
        pack: RomDefinitionPack | None = None,
        *,
        checksum_registry: ChecksumRegistry | None = None,
        resolver_registry: RomImageResolverRegistry | None = None,
        overlay_registry: RomDefinitionOverlayRegistry | None = None,
    ) -> int:
        """Rebind every open ROM session and standalone compare against updated definitions."""
        return rebind_manager_definitions(
            self,
            pack,
            checksum_registry=checksum_registry,
            resolver_registry=resolver_registry,
            overlay_registry=overlay_registry,
        )

    def set_compare_session(self, target_session_id: str, compare_session_id: str | None) -> None:
        target = self.entry(target_session_id)
        if compare_session_id is None:
            target.compare_session_id = None
            target.session.clear_compare()
            return
        if compare_session_id == target_session_id:
            raise ValueError("Cannot compare a ROM session against itself.")
        compare = self.entry(compare_session_id)
        target.session.set_compare_session(compare.session, label=compare.stable_title())
        target.compare_session_id = compare.session_id
        dashboard_analytics.track("rom_compare_started", {"source": "open_rom"})

    def other_sessions(self, session_id: str | None = None) -> tuple[ManagedRomSession, ...]:
        exclude = session_id if session_id is not None else self._active_id
        return tuple(e for e in self.sessions if e.session_id != exclude)

    def copy_table(
        self,
        source_session_id: str,
        target_session_id: str,
        source_table_id: str,
        *,
        target_table_id: str | None = None,
        copy_axes: bool = True,
    ) -> CrossRomCopyResult:
        src = self.get(source_session_id)
        dst = self.get(target_session_id)
        if src is dst:
            raise ValueError("Source and target ROM sessions must be different.")
        return copy_table_between_sessions(
            src,
            source_table_id,
            dst,
            target_table_id,
            copy_axes=copy_axes,
        )
