"""Session state base, undo/redo, revert, modified-cell tracking, and persistence."""

from __future__ import annotations

import contextlib
import struct
from pathlib import Path
from typing import TYPE_CHECKING

from nulz import analytics as dashboard_analytics
from nulz.rom.checksums import (
    ChecksumProvider,
    ChecksumRegistry,
    ChecksumReport,
    resolve_checksum_provider,
    subaru32_descriptor_offsets,
)
from nulz.rom.checksums import recalculate_checksums as recalc_rom_checksums
from nulz.rom.checksums import verify_checksums as verify_rom_checksums
from nulz.rom.codec import (
    _RAW_EQ_CODE,
    _UNSIGNED_SPEC,
    MAX_UNDO_HISTORY,
    ImageSource,
    MirrorMismatch,
    MirrorParityError,
    Transaction,
    TransactionListener,
    _merge_byte_edits,
    _pack_masked_from_source,
    _table_effective_bit_mask,
    _unpack_array,
    _write_bytes_atomic,
)
from nulz.rom.session_rw import _check_mirror_parity_for_tables

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable, Sequence

    from nulz_studio_sdk.rom_overlays import (
        RomDefinitionOverlay,
        RomDefinitionOverlayRegistry,
        RomImageResolution,
        RomImageResolverRegistry,
    )

    from nulz.rom.engine import RomSession
    from nulz.rom.models import RomDefinition, TableDef
    from nulz.rom.scaling import ScalingDef

_BYTE_DIFF_CHUNK = 16384
_BYTE_DIFF_LO7 = int.from_bytes(b"\x7f" * _BYTE_DIFF_CHUNK, "little")
_BYTE_DIFF_HI1 = int.from_bytes(b"\x80" * _BYTE_DIFF_CHUNK, "little")


def _count_differing_bytes(working: bytearray, stock_bytes: bytes) -> int:
    """Count differing bytes between equal-length buffers using fast C equality + SWAR XOR."""
    n = len(working)
    if n != len(stock_bytes):
        raise ValueError(f"ROM buffer length mismatch: working={n}, stock={len(stock_bytes)}")
    if working == stock_bytes:
        return 0
    total = 0
    chunk = _BYTE_DIFF_CHUNK
    for offset in range(0, n, chunk):
        end = offset + chunk
        cw = working[offset:end]
        cs = stock_bytes[offset:end]
        if cw != cs:
            seg_len = len(cw)
            if seg_len == chunk:
                lo7 = _BYTE_DIFF_LO7
                hi1 = _BYTE_DIFF_HI1
            else:
                lo7 = int.from_bytes(b"\x7f" * seg_len, "little")
                hi1 = int.from_bytes(b"\x80" * seg_len, "little")
            diff = int.from_bytes(cw, "little") ^ int.from_bytes(cs, "little")
            total += ((((diff & lo7) + lo7) | diff) & hi1).bit_count()
    return total


def _capture_table_baseline(working: bytearray, tbl: TableDef) -> dict[int, bytes]:
    buf_len = len(working)
    if tbl.is_multi_segment_switch:
        snap: dict[int, bytes] = {}
        for addr, seg_len in tbl.switch_regions:
            if addr < 0 or addr + seg_len > buf_len:
                raise IndexError(
                    f"switch {tbl.name!r} segment [0x{addr:X}, 0x{addr + seg_len:X}) "
                    f"out of bounds for ROM image ({buf_len} bytes)"
                )
            snap[addr] = bytes(working[addr : addr + seg_len])
        return snap
    if tbl.is_multi_address_bitwise:
        snap = {}
        for addr, seg_len in tbl.bitwise_regions:
            if addr < 0 or addr + seg_len > buf_len:
                raise IndexError(
                    f"bitwise switch {tbl.name!r} range [0x{addr:X}, 0x{addr + seg_len:X}) "
                    f"out of bounds for ROM image ({buf_len} bytes)"
                )
            snap[addr] = bytes(working[addr : addr + seg_len])
        return snap
    byte_len = tbl.byte_length
    snap = {}
    for addr in tbl.all_addresses:
        if addr < 0 or addr + byte_len > buf_len:
            raise IndexError(
                f"table {tbl.name!r} range [0x{addr:X}, 0x{addr + byte_len:X}) "
                f"out of bounds for ROM image ({buf_len} bytes)"
            )
        snap[addr] = bytes(working[addr : addr + byte_len])
    return snap


def _build_undo_short_term_edits(
    working: bytearray, tbl: TableDef, baseline: dict[int, bytes]
) -> dict[int, bytes]:
    if tbl.is_multi_address_bitwise:
        edits: dict[int, bytes] = {}
        width = tbl.element_width
        for addr, mask in tbl.bitwise_address_masks:
            snap = baseline.get(addr)
            if snap is not None and len(snap) >= width:
                edits[addr] = _pack_masked_from_source(
                    working, addr, snap, 0, width, tbl.endian, mask
                )
        return edits
    eff_mask = _table_effective_bit_mask(tbl)
    if eff_mask is None:
        return dict(baseline)
    edits = {}
    total = tbl.rows * tbl.cols
    width = tbl.element_width
    for base_addr, snap in baseline.items():
        if len(snap) < total * width:
            continue
        for idx in range(total):
            off = base_addr + idx * width
            edits[off] = _pack_masked_from_source(
                working, off, snap, idx * width, width, tbl.endian, eff_mask
            )
    return edits


def _append_stale_checksum_revert(
    working: bytearray,
    stock_bytes: bytes,
    synced_checksum_offsets: set[int],
    edits: dict[int, bytes],
) -> None:
    """Restore save-synced checksum bytes to stock when a revert leaves no other diffs."""
    if not synced_checksum_offsets or not edits:
        return
    tmp = bytearray(working)
    buf_len = len(tmp)
    for off, data in edits.items():
        if off >= 0 and off + len(data) <= buf_len:
            tmp[off : off + len(data)] = data
    restored: dict[int, bytes] = {}
    for off in synced_checksum_offsets:
        if 0 <= off < buf_len and tmp[off] != stock_bytes[off]:
            tmp[off] = stock_bytes[off]
            restored[off] = bytes([stock_bytes[off]])
    if restored and bytes(tmp) == stock_bytes:
        for off, val in restored.items():
            edits.setdefault(off, val)


def _build_revert_switch_or_whole_edits(
    working: bytearray, stock_bytes: bytes, tbl: TableDef, eff_mask: int | None
) -> dict[int, bytes]:
    edits: dict[int, bytes] = {}
    if tbl.is_multi_segment_switch:
        for addr, seg_len in tbl.switch_regions:
            if addr < 0 or addr + seg_len > len(stock_bytes):
                raise IndexError(
                    f"switch segment range [0x{addr:X}, 0x{addr + seg_len:X}) "
                    "out of bounds for stock image"
                )
            edits[addr] = stock_bytes[addr : addr + seg_len]
        return edits
    if tbl.is_multi_address_bitwise:
        width = tbl.element_width
        for addr, mask in tbl.bitwise_address_masks:
            if addr < 0 or addr + width > len(stock_bytes):
                raise IndexError(
                    f"bitwise range [0x{addr:X}, 0x{addr + width:X}) out of bounds for stock image"
                )
            edits[addr] = _pack_masked_from_source(
                working, addr, stock_bytes, addr, width, tbl.endian, mask
            )
        return edits
    byte_len = tbl.byte_length
    for addr in tbl.all_addresses:
        if addr < 0 or addr + byte_len > len(stock_bytes):
            raise IndexError(
                f"table range [0x{addr:X}, 0x{addr + byte_len:X}) out of bounds for stock image"
            )
        if eff_mask is not None:
            edits[addr] = _pack_masked_from_source(
                working, addr, stock_bytes, addr, tbl.element_width, tbl.endian, eff_mask
            )
        else:
            edits[addr] = stock_bytes[addr : addr + byte_len]
    return edits


def _build_revert_cells_edits(
    working: bytearray,
    stock_bytes: bytes,
    tbl: TableDef,
    cell_list: Sequence[tuple[int, int]],
    cell_offset_fn: Callable[[TableDef, int, int, int], int],
) -> dict[int, bytes]:
    eff_mask = _table_effective_bit_mask(tbl)
    if (
        tbl.is_multi_segment_switch
        or tbl.is_switch
        or tbl.is_bitwise
        or tbl.storage_type == "bloblist"
    ):
        return _build_revert_switch_or_whole_edits(working, stock_bytes, tbl, eff_mask)
    edits: dict[int, bytes] = {}
    width = tbl.element_width
    for row, col in cell_list:
        for base_addr in tbl.all_addresses:
            offset = cell_offset_fn(tbl, row, col, base_addr)
            if offset < 0 or offset + width > len(stock_bytes):
                raise IndexError(
                    f"cell range [0x{offset:X}, 0x{offset + width:X}) out of bounds for stock image"
                )
            if eff_mask is not None:
                edits[offset] = _pack_masked_from_source(
                    working, offset, stock_bytes, offset, width, tbl.endian, eff_mask
                )
            else:
                edits[offset] = stock_bytes[offset : offset + width]
    return edits


def _is_multi_segment_or_bitwise_modified(
    working: bytearray, stock_bytes: bytes, tbl: TableDef, max_len: int
) -> bool | None:
    if tbl.is_multi_segment_switch:
        mv_work = memoryview(working)
        mv_stock = memoryview(stock_bytes)
        return any(
            mv_work[addr : addr + seg_len] != mv_stock[addr : addr + seg_len]
            for addr, seg_len in tbl.switch_regions
            if addr >= 0 and addr + seg_len <= max_len
        )
    if tbl.is_multi_address_bitwise:
        width = tbl.element_width
        u_fmt = _UNSIGNED_SPEC[(width, tbl.endian)]
        return any(
            (int(struct.unpack_from(u_fmt, working, addr)[0]) & mask)
            != (int(struct.unpack_from(u_fmt, stock_bytes, addr)[0]) & mask)
            for addr, mask in tbl.bitwise_address_masks
            if addr >= 0 and addr + width <= max_len
        )
    return None


def _compute_modified_cells(
    working: bytearray, stock_bytes: bytes, tbl: TableDef
) -> frozenset[tuple[int, int]]:
    mv_work = memoryview(working)
    mv_stock = memoryview(stock_bytes)
    max_len = min(len(working), len(stock_bytes))
    empty: frozenset[tuple[int, int]] = frozenset()
    single: frozenset[tuple[int, int]] = frozenset({(0, 0)})

    multi_mod = _is_multi_segment_or_bitwise_modified(working, stock_bytes, tbl, max_len)
    if multi_mod is not None:
        return single if multi_mod else empty

    byte_len = tbl.byte_length
    valid_addrs = [addr for addr in tbl.all_addresses if addr >= 0 and addr + byte_len <= max_len]
    if not valid_addrs or all(
        mv_work[addr : addr + byte_len] == mv_stock[addr : addr + byte_len] for addr in valid_addrs
    ):
        return empty

    eff_mask = _table_effective_bit_mask(tbl)
    if tbl.is_switch or tbl.is_bitwise or tbl.storage_type == "bloblist":
        if eff_mask is not None:
            u_fmt = _UNSIGNED_SPEC[(tbl.element_width, tbl.endian)]
            is_diff = any(
                (int(struct.unpack_from(u_fmt, working, addr)[0]) & eff_mask)
                != (int(struct.unpack_from(u_fmt, stock_bytes, addr)[0]) & eff_mask)
                for addr in valid_addrs
            )
            return single if is_diff else empty
        return single

    changed: set[tuple[int, int]] = set()
    total = tbl.rows * tbl.cols
    eq_code = _RAW_EQ_CODE.get(tbl.element_width)
    for addr in valid_addrs:
        if mv_work[addr : addr + byte_len] == mv_stock[addr : addr + byte_len]:
            continue
        if tbl.bit_mask is not None or eq_code is None:
            cur_vals = _unpack_array(
                working, addr, total, tbl.storage_type, tbl.endian, tbl.bit_mask
            )
            stk_vals = _unpack_array(
                stock_bytes, addr, total, tbl.storage_type, tbl.endian, tbl.bit_mask
            )
        else:
            fmt = f">{total}{eq_code}"
            cur_vals = struct.unpack_from(fmt, working, addr)
            stk_vals = struct.unpack_from(fmt, stock_bytes, addr)
        for idx in range(total):
            if cur_vals[idx] != stk_vals[idx]:
                changed.add(tbl.logical_coords(idx))
    return frozenset(changed)


class _RomSessionBase:
    """Core session state, undo/redo history, revert, modified-cell cache, and save/export."""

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
    ) -> None:
        self.definition = definition
        self.base_definition: RomDefinition = (
            base_definition if base_definition is not None else definition
        )
        self.resolution: RomImageResolution | None = resolution
        self._checksum_registry = checksum_registry
        self._resolver_registry = resolver_registry
        self._overlay_registry = overlay_registry
        self.stock_bytes = bytes(image_bytes)
        self._saved_bytes = bytes(image_bytes)
        self.working = bytearray(image_bytes)
        self.source_path = Path(source_path) if source_path is not None else None
        self.compare_bytes: bytes | None = None
        self.compare_path: Path | None = None
        self.compare_session: RomSession | None = None
        self.compare_label: str = ""
        self.warnings: list[str] = list(warnings)
        self._explicit_checksum_registry = checksum_registry is not None
        self.checksum_provider: ChecksumProvider | None = resolve_checksum_provider(
            definition, registry=checksum_registry
        )
        if self.checksum_provider is None:
            self.warnings.append(
                f"No checksum provider registered for {definition.rom_id.xmlid}; "
                "manual-override mode (checksums will not be verified or recalculated "
                "on save/export)."
            )

        self._undo_stack: list[Transaction] = []
        self._redo_stack: list[Transaction] = []
        self._synced_checksum_offsets: set[int] = set()
        self._short_term: dict[str, dict[int, bytes]] = {}
        self._table_index: dict[str, TableDef] = {table.id: table for table in definition.tables}
        self._revision: int = 0
        self._matrix_cache: dict[tuple[str, ImageSource], tuple[tuple[float, ...], ...]] = {}
        self._axis_cache: dict[tuple[str, str, ImageSource], tuple[float | str, ...]] = {}
        self._modified_cells_cache: dict[str, frozenset[tuple[int, int]]] = {}
        self._modified_counts_cache: dict[str, int] | None = None
        self._modified_byte_count_cache: tuple[int, int] | None = None
        self._stock_diff_table_count_cache: tuple[int, int] | None = None
        self._compare_counts_cache: tuple[tuple[object, ...], dict[str, int]] | None = None
        self._active_table_scalings: dict[str, ScalingDef] = {}
        self._active_axis_scalings: dict[tuple[str, str], ScalingDef] = {}
        self._transaction_listeners: list[TransactionListener] = []

        for mismatch in self.check_mirror_parity(source="current"):
            self.warnings.append(f"Mirrored copy mismatch: {mismatch.describe()}")

    @property
    def overlay(self) -> RomDefinitionOverlay | None:
        """Active materialized ``RomDefinitionOverlay`` for this session, if any."""
        return self.resolution.overlay if self.resolution is not None else None

    @property
    def revision(self) -> int:
        """Monotonic counter incremented on every edit, undo, redo, or compare change."""
        return self._revision

    @property
    def is_dirty(self) -> bool:
        """True when working image bytes differ from the last opened or saved snapshot."""
        return bytes(self.working) != self._saved_bytes

    @property
    def has_compare(self) -> bool:
        """True when either a raw compare image or a cross-ROM compare session is attached."""
        return self.compare_bytes is not None or self.compare_session is not None

    @property
    def has_checksum_provider(self) -> bool:
        return self.checksum_provider is not None

    def checksum_provider_info(self) -> tuple[str, str] | None:
        if self.checksum_provider is None:
            return None
        return (self.checksum_provider.provider_id, self.checksum_provider.display_name)

    def checksum_offsets(self) -> frozenset[int]:
        """Return every ROM byte offset occupied by checksum fields or save-synced checksums."""
        offsets: set[int] = set(self._synced_checksum_offsets)
        layout = self.definition.checksum_layout
        if layout is not None:
            for domain in layout.sum16_domains:
                offsets.update(range(domain.field, domain.field + 2))
            for domain in layout.runtime32_domains:
                offsets.update(range(domain.sum_field, domain.sum_field + 4))
                offsets.update(range(domain.xor_field, domain.xor_field + 4))
        for cs in self.definition.xml_checksums:
            width = 2 if "16" in (cs.type or "").lower() else 4
            if cs.sum_loc is not None and cs.sum_loc >= 0:
                offsets.update(range(cs.sum_loc, cs.sum_loc + width))
            if cs.xor_loc is not None and cs.xor_loc >= 0:
                offsets.update(range(cs.xor_loc, cs.xor_loc + width))
        provider_offsets = getattr(self.checksum_provider, "checksum_offsets", None)
        if callable(provider_offsets):
            offsets.update(provider_offsets(self.stock_bytes, self.definition))
        elif self.definition.xml_checksums:
            offsets.update(subaru32_descriptor_offsets(self.definition, len(self.stock_bytes)))
        return frozenset(offsets)

    def add_transaction_listener(self, listener: TransactionListener) -> None:
        """Subscribe to committed, undone, and redone ``Transaction`` events."""
        if listener not in self._transaction_listeners:
            self._transaction_listeners.append(listener)

    def remove_transaction_listener(self, listener: TransactionListener) -> None:
        """Unsubscribe a previously registered ``TransactionListener``."""
        with contextlib.suppress(ValueError):
            self._transaction_listeners.remove(listener)

    def _notify_transaction_listeners(self, tx: Transaction, kind: str) -> None:
        for listener in tuple(self._transaction_listeners):
            listener(tx, kind)

    def _bump_revision(self, *, clear_compare_only: bool = False) -> None:
        self._revision += 1
        self._compare_counts_cache = None
        if clear_compare_only:
            for key in [k for k in self._matrix_cache if k[1] == "compare"]:
                del self._matrix_cache[key]
            for key in [k for k in self._axis_cache if k[2] == "compare"]:
                del self._axis_cache[key]
            return
        self._matrix_cache.clear()
        self._axis_cache.clear()
        self._modified_cells_cache.clear()
        self._modified_counts_cache = None

    def has_short_term_baseline(self, table_id: str) -> bool:
        return table_id in self._short_term

    def table(self, table_id: str) -> TableDef:
        tbl = self._table_index.get(table_id)
        if tbl is None:
            raise KeyError(f"unknown table_id: {table_id!r}")
        return tbl

    def _buffer(self, source: ImageSource) -> bytes | bytearray:
        if source == "current":
            return self.working
        if source == "stock":
            return self.stock_bytes
        if source == "compare":
            if self.compare_bytes is None:
                raise ValueError("no compare image is loaded")
            return self.compare_bytes
        raise ValueError(f"unknown source: {source!r}")

    def _cell_offset(
        self, tbl: TableDef, row: int, col: int, *, base_address: int | None = None
    ) -> int:
        if not (0 <= row < tbl.rows and 0 <= col < tbl.cols):
            raise IndexError(
                f"cell ({row}, {col}) out of bounds for {tbl.name} ({tbl.rows}x{tbl.cols})"
            )
        base = tbl.address if base_address is None else base_address
        return base + tbl.storage_index(row, col) * tbl.element_width

    def check_mirror_parity(
        self,
        *,
        source: ImageSource = "current",
        table_id: str | None = None,
    ) -> list[MirrorMismatch]:
        """Return every synchronized table or axis mirror whose bytes diverge from primary."""
        buf = self._buffer(source)
        tables = (self.table(table_id),) if table_id is not None else self.definition.tables
        return _check_mirror_parity_for_tables(buf, tables)

    def _commit(
        self,
        edits: dict[int, bytes],
        *,
        label: str,
        table_id: str | None = None,
        capture_short_term: bool = True,
    ) -> bool:
        changes = _merge_byte_edits(self.working, edits)
        if not changes:
            return False
        if capture_short_term and table_id is not None and table_id not in self._short_term:
            self.capture_short_term_baseline(table_id)
        for ch in changes:
            self.working[ch.offset : ch.offset + len(ch.after)] = ch.after
        tx = Transaction(label=label, table_id=table_id, changes=changes)
        self._undo_stack.append(tx)
        if len(self._undo_stack) > MAX_UNDO_HISTORY:
            del self._undo_stack[: len(self._undo_stack) - MAX_UNDO_HISTORY]
        self._redo_stack.clear()
        self._bump_revision()
        self._notify_transaction_listeners(tx, "commit")
        return True

    def capture_short_term_baseline(self, table_id: str) -> None:
        """Snapshot current table bytes (primary + mirrors) for Undo Short Term Changes."""
        self._short_term[table_id] = _capture_table_baseline(self.working, self.table(table_id))

    @property
    def can_undo(self) -> bool:
        return bool(self._undo_stack)

    @property
    def can_redo(self) -> bool:
        return bool(self._redo_stack)

    @property
    def undo_depth(self) -> int:
        return len(self._undo_stack)

    @property
    def redo_depth(self) -> int:
        return len(self._redo_stack)

    def undo(self) -> Transaction | None:
        if not self._undo_stack:
            return None
        tx = self._undo_stack.pop()
        for ch in reversed(tx.changes):
            self.working[ch.offset : ch.offset + len(ch.before)] = ch.before
        self._redo_stack.append(tx)
        self._bump_revision()
        self._notify_transaction_listeners(tx, "undo")
        return tx

    def redo(self) -> Transaction | None:
        if not self._redo_stack:
            return None
        tx = self._redo_stack.pop()
        for ch in tx.changes:
            self.working[ch.offset : ch.offset + len(ch.after)] = ch.after
        self._undo_stack.append(tx)
        self._bump_revision()
        self._notify_transaction_listeners(tx, "redo")
        return tx

    def undo_short_term(self, table_id: str) -> bool:
        """Revert table bytes (primary + mirrors) to the per-table short-term baseline."""
        tbl = self.table(table_id)
        baseline = self._short_term.get(table_id)
        if baseline is None:
            return False
        edits = _build_undo_short_term_edits(self.working, tbl, baseline)
        self._append_stale_checksum_revert_if_stock(edits)
        return self._commit(
            edits,
            label=f"Undo short-term changes ({tbl.name})",
            table_id=table_id,
        )

    def _append_stale_checksum_revert_if_stock(self, edits: dict[int, bytes]) -> None:
        _append_stale_checksum_revert(
            self.working, self.stock_bytes, self._synced_checksum_offsets, edits
        )

    def revert_selection(self, table_id: str, cells: Iterable[tuple[int, int]]) -> bool:
        tbl = self.table(table_id)
        cell_list = list(cells)
        if not cell_list:
            return False
        edits = _build_revert_cells_edits(
            self.working,
            self.stock_bytes,
            tbl,
            cell_list,
            lambda t, r, c, addr: self._cell_offset(t, r, c, base_address=addr),
        )
        self._append_stale_checksum_revert_if_stock(edits)
        return self._commit(edits, label="Revert selection to stock", table_id=table_id)

    def revert_table(self, table_id: str) -> bool:
        tbl = self.table(table_id)
        eff_mask = _table_effective_bit_mask(tbl)
        if not tbl.is_multi_segment_switch and eff_mask is not None:
            all_cells = [(r, c) for r in range(tbl.rows) for c in range(tbl.cols)]
            return self.revert_selection(table_id, all_cells)
        edits = _build_revert_switch_or_whole_edits(self.working, self.stock_bytes, tbl, None)
        self._append_stale_checksum_revert_if_stock(edits)
        return self._commit(edits, label=f"Revert {tbl.name} to stock", table_id=table_id)

    def revert_all(self) -> bool:
        edits = {
            pos: bytes([self.stock_bytes[pos]])
            for pos in range(len(self.working))
            if self.working[pos] != self.stock_bytes[pos]
        }
        return self._commit(edits, label="Revert all changes to stock", table_id=None)

    def _modified_cells_cached(self, table_id: str) -> frozenset[tuple[int, int]]:
        cached = self._modified_cells_cache.get(table_id)
        if cached is not None:
            return cached
        res = _compute_modified_cells(self.working, self.stock_bytes, self.table(table_id))
        self._modified_cells_cache[table_id] = res
        return res

    def modified_cells(self, table_id: str) -> set[tuple[int, int]]:
        return set(self._modified_cells_cached(table_id))

    def is_table_modified(self, table_id: str) -> bool:
        return bool(self._modified_cells_cached(table_id))

    def modified_table_counts(self) -> dict[str, int]:
        if self._modified_counts_cache is None:
            counts: dict[str, int] = {}
            for tbl in self.definition.tables:
                n = len(self._modified_cells_cached(tbl.id))
                if n > 0:
                    counts[tbl.id] = n
            self._modified_counts_cache = counts
        return dict(self._modified_counts_cache)

    def total_modified_cells(self) -> int:
        if self._modified_counts_cache is None:
            self.modified_table_counts()
        counts = self._modified_counts_cache
        return sum(counts.values()) if counts is not None else 0

    def modified_byte_count(self) -> int:
        cached = self._modified_byte_count_cache
        if cached is not None and cached[0] == self._revision:
            return cached[1]
        count = _count_differing_bytes(self.working, self.stock_bytes)
        self._modified_byte_count_cache = (self._revision, count)
        return count

    def verify_checksums(self, *, source: ImageSource = "current") -> ChecksumReport | None:
        if self.checksum_provider is not None:
            return self.checksum_provider.verify(self._buffer(source), self.definition)
        if self._explicit_checksum_registry:
            return None
        layout = self.definition.checksum_layout
        if layout is None:
            return None
        return verify_rom_checksums(self._buffer(source), layout)

    def export_bytes(
        self, *, recalculate_checksums: bool = True, verify_mirrors: bool = True
    ) -> bytes:
        if verify_mirrors:
            mismatches = self.check_mirror_parity(source="current")
            if mismatches:
                raise MirrorParityError(mismatches)
        raw = bytes(self.working)
        if recalculate_checksums and self.checksum_provider is not None:
            return self.checksum_provider.recalculate(raw, self.definition)
        if self._explicit_checksum_registry:
            return raw
        layout = self.definition.checksum_layout
        if recalculate_checksums and layout is not None:
            return recalc_rom_checksums(raw, layout)
        return raw

    def mark_saved(self) -> None:
        """Record the current working buffer as saved so ``is_dirty`` resets to ``False``."""
        self._saved_bytes = bytes(self.working)

    def save(
        self,
        *,
        recalculate_checksums: bool = True,
        verify_mirrors: bool = True,
    ) -> Path:
        """Atomically save working image back to ``source_path`` and clear dirty flag."""
        if self.source_path is None:
            raise ValueError("ROM session has no source path; use save_as().")
        return self.save_as(
            self.source_path,
            recalculate_checksums=recalculate_checksums,
            verify_mirrors=verify_mirrors,
        )

    def _sync_checksum_diff_to_working(self, payload: bytes) -> None:
        if payload == bytes(self.working):
            return
        cs_edits = {
            pos: bytes([b])
            for pos, (a, b) in enumerate(zip(self.working, payload, strict=True))
            if a != b
        }
        cs_changes = _merge_byte_edits(self.working, cs_edits)
        for ch in cs_changes:
            self.working[ch.offset : ch.offset + len(ch.after)] = ch.after
            for off in range(ch.offset, ch.offset + len(ch.after)):
                self._synced_checksum_offsets.add(off)
        if not cs_changes:
            return
        if self._undo_stack:
            top = self._undo_stack[-1]
            self._undo_stack[-1] = Transaction(
                label=top.label, table_id=top.table_id, changes=top.changes + cs_changes
            )
        else:
            self._undo_stack.append(
                Transaction(label="Recalculate checksums", table_id=None, changes=cs_changes)
            )
            if len(self._undo_stack) > MAX_UNDO_HISTORY:
                del self._undo_stack[: len(self._undo_stack) - MAX_UNDO_HISTORY]
        self._redo_stack.clear()
        self._bump_revision()

    def save_as(
        self,
        output_path: Path | str,
        *,
        recalculate_checksums: bool = True,
        verify_mirrors: bool = True,
    ) -> Path:
        """Atomically write working image to ``output_path``, bind ``source_path``, and sync."""
        dest, payload = self._write_payload_atomic(
            output_path,
            recalculate_checksums=recalculate_checksums,
            verify_mirrors=verify_mirrors,
        )
        self._sync_checksum_diff_to_working(payload)
        self.source_path = dest.resolve()
        self._saved_bytes = payload
        dashboard_analytics.track_rom_saved(
            def_format=str(getattr(self.definition, "format_id", "") or "unknown"),
            checksum_recalculated=bool(recalculate_checksums and self.has_checksum_provider),
            tables_modified_count=len(self.modified_table_counts()),
        )
        return dest

    def export_file(
        self,
        output_path: Path | str,
        *,
        recalculate_checksums: bool = True,
        verify_mirrors: bool = True,
    ) -> Path:
        dest, _payload = self._write_payload_atomic(
            output_path,
            recalculate_checksums=recalculate_checksums,
            verify_mirrors=verify_mirrors,
        )
        return dest

    def _write_payload_atomic(
        self,
        output_path: Path | str,
        *,
        recalculate_checksums: bool = True,
        verify_mirrors: bool = True,
    ) -> tuple[Path, bytes]:
        payload = self.export_bytes(
            recalculate_checksums=recalculate_checksums,
            verify_mirrors=verify_mirrors,
        )
        target = _write_bytes_atomic(output_path, payload)
        return target, payload
