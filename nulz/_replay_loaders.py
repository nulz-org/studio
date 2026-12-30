"""Format-specific replay file loaders (TRC, candump, MLG, CSV) and analysis pass."""

from __future__ import annotations

import math
import re
import struct
import warnings
from array import array
from pathlib import Path
from typing import TYPE_CHECKING

from nulz import channels as dashboard_channels
from nulz import csv_log
from nulz._events_timeseries import adaptive_gap_threshold
from nulz._replay_series import ReplaySeries, _ProgressReporter
from nulz._replay_timelines import (
    FLAG_ERROR,
    FLAG_EXTENDED,
    FLAG_REMOTE,
    FLAG_RTR_DLC_SHIFT,
    FLAG_TX,
    CsvTimeline,
    FrameTimeline,
    RecordTimeline,
    Timeline,
    _FrameColumns,
    build_mlg_channel_spec,
    configure_replay_model_speed,
    select_mlg_candidate_catalog,
)
from nulz.events import EventDetector, EventRecord, detect_gaps
from nulz.formats import mlvlg
from nulz.formats import trc as peak_trc_audit
from nulz.model import TelemetryModel
from nulz.recording import load_channels_sidecar

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping, Sequence
    from typing import BinaryIO

    from nulz.plugins.api import EventRuleRegistry

MLG_HEADER = struct.Struct(">6sHIIIHH")
_SLUG_RE = re.compile(r"[^a-z0-9]+")
_NAMESPACED_KEY_RE = re.compile(r"^[a-z][a-z0-9._-]*:[A-Za-z0-9._-]+$")
_VALID_DLC_BYTES: dict[bytes, int] = {str(d).encode("ascii"): d for d in range(9)}
_HEX_BYTE_MAP: dict[bytes, int] = {}
for _v in range(256):
    _hi_u, _lo_u = f"{_v:02X}".encode("ascii"), f"{_v:02x}".encode("ascii")
    _HEX_BYTE_MAP[_hi_u] = _v
    _HEX_BYTE_MAP[_lo_u] = _v
    _HEX_BYTE_MAP[bytes((_hi_u[0], _lo_u[1]))] = _v
    _HEX_BYTE_MAP[bytes((_lo_u[0], _hi_u[1]))] = _v

_CANDUMP_HASH_RE = re.compile(
    r"^\s*(?:\((?P<ts>\d+(?:\.\d+)?)\)\s+)?(?P<iface>\S+)\s+"
    r"(?P<id>[0-9A-Fa-f]{1,8})#(?P<data>[0-9A-Fa-f]*)\s*$"
)
_CANDUMP_SPACED_RE = re.compile(
    r"^\s*(?:\((?P<ts>\d+(?:\.\d+)?)\)\s+)?(?P<iface>\S+)\s+"
    r"(?P<id>[0-9A-Fa-f]{1,8})\s+\[(?P<dlc>\d+)\]"
    r"(?P<data>(?:\s+[0-9A-Fa-f]{2})*)\s*$"
)


def _slugify(text: str) -> str:
    return _SLUG_RE.sub("_", text.strip().lower()).strip("_") or "col"


def _parse_candump_match(
    id_hex: str,
    data_hex: str,
    ts_raw: str | None,
) -> tuple[int, bytes, float | None, bool] | None:
    try:
        can_id = int(id_hex, 16)
        payload = bytes.fromhex(data_hex)
        ts = float(ts_raw) if ts_raw is not None else None
    except ValueError:
        return None
    is_ext = len(id_hex) > 3 or can_id > 0x7FF
    return can_id, payload, ts, is_ext


def parse_candump_line(line: str) -> tuple[int, bytes, float | None, bool] | None:
    """Parse one SocketCAN candump log line into ``(can_id, payload, timestamp, is_extended)``."""
    if not line or line.lstrip().startswith("#"):
        return None
    match = _CANDUMP_HASH_RE.match(line)
    if match is not None:
        data_hex = match.group("data")
        if len(data_hex) % 2 != 0:
            return None
        return _parse_candump_match(match.group("id"), data_hex, match.group("ts"))
    match = _CANDUMP_SPACED_RE.match(line)
    if match is not None:
        return _parse_candump_match(
            match.group("id"), match.group("data").strip(), match.group("ts")
        )
    return None


def _read_trc_headers(
    path: Path,
    stream: BinaryIO,
) -> tuple[int, int, tuple[int, bytes, bool] | None]:
    line_number = 0
    bytes_read = 0
    pending: tuple[int, bytes, bool] | None = None
    headers: dict[str, str] = {}
    unix_start_seconds: float | None = None
    for raw in stream:
        line_number += 1
        bytes_read += len(raw)
        stripped = raw.rstrip(b"\r\n")
        if not stripped.strip():
            continue
        if not stripped.startswith(b";"):
            pending = (line_number, raw, raw.endswith(b"\n"))
            break
        line = peak_trc_audit._comment_text(stripped)  # noqa: SLF001
        unix_start = peak_trc_audit.UNIX_START_RE.match(line)
        if unix_start:
            try:
                value = float(unix_start.group("value").strip())
            except ValueError:
                value = math.nan
            if not math.isfinite(value) or not 0 <= value <= 0xFFFFFFFF:
                raise peak_trc_audit.TraceError(f"{path}:{line_number}: invalid Unix start seconds")
            if unix_start_seconds is not None and value != unix_start_seconds:
                raise peak_trc_audit.TraceError(
                    f"{path}:{line_number}: conflicting Unix start seconds"
                )
            unix_start_seconds = value
            continue
        header = peak_trc_audit.HEADER_RE.match(line)
        if header:
            headers[header.group("key")] = header.group("value").strip()
    if headers.get("FILEVERSION") != "1.1":
        raise peak_trc_audit.TraceError(
            f"{path}: expected PEAK TRC file version 1.1, got {headers.get('FILEVERSION')!r}"
        )
    return line_number, bytes_read, pending


def _parse_trc_fast_row(raw: bytes) -> tuple[float, int, int, bytes] | None:
    parts = raw.split()
    n_parts = len(parts)
    if n_parts < 5 or parts[0][0] == 59 or parts[2] not in (b"Rx", b"Tx") or parts[0][-1] != 41:
        return None
    dlc = _VALID_DLC_BYTES.get(parts[4])
    if dlc is None or n_parts != 5 + dlc:
        return None
    id_tok = parts[3]
    if len(id_tok) not in (4, 8):
        return None
    hex_byte = _HEX_BYTE_MAP
    try:
        cid = int(id_tok, 16)
        t_s = float(parts[1]) / 1000.0
        if dlc == 8:
            p5, p6, p7, p8, p9, p10, p11, p12 = parts[5:13]
            payload = bytes(
                (
                    hex_byte[p5],
                    hex_byte[p6],
                    hex_byte[p7],
                    hex_byte[p8],
                    hex_byte[p9],
                    hex_byte[p10],
                    hex_byte[p11],
                    hex_byte[p12],
                )
            )
        elif dlc == 0:
            payload = b""
        else:
            payload = bytes(hex_byte[tok] for tok in parts[5:])
    except (KeyError, ValueError):
        return None
    flags = (FLAG_EXTENDED if len(id_tok) == 8 else 0) | (FLAG_TX if parts[2] == b"Tx" else 0)
    return t_s, cid & 0x1FFFFFFF, flags, payload


def _append_trc_fallback(
    path: Path,
    columns: _FrameColumns,
    lno: int,
    raw_bytes: bytes,
    *,
    terminated: bool,
) -> peak_trc_audit.IncompleteTail | None:
    stripped_row = raw_bytes.rstrip(b"\r\n")
    if not stripped_row.strip() or stripped_row.startswith(b";"):
        return None
    try:
        rec = peak_trc_audit._parse_record(path, lno, stripped_row)  # noqa: SLF001
    except peak_trc_audit.TraceError as err:
        if not terminated:
            tail = peak_trc_audit.IncompleteTail(
                line_number=lno,
                size=len(stripped_row),
                reason=str(err),
            )
            warnings.warn(
                f"{path}: excluded incomplete last row {lno} ({len(stripped_row)} bytes): {err}",
                peak_trc_audit.IncompleteTailWarning,
                stacklevel=3,
            )
            return tail
        raise
    t_s = rec.offset_ms / 1000.0
    if isinstance(rec, peak_trc_audit.StatusRecord):
        if rec.kind == "Error":
            columns.append(t_s, 0, FLAG_ERROR, b"")
        return None
    if rec.remote:
        flags = (
            (FLAG_EXTENDED if rec.extended else 0)
            | (FLAG_TX if rec.direction == "Tx" else 0)
            | FLAG_REMOTE
            | ((rec.dlc & 0x0F) << FLAG_RTR_DLC_SHIFT)
        )
        columns.append(t_s, rec.can_id, flags, b"")
        return None
    payload = rec.data if type(rec.data) is bytes else bytes(rec.data)
    flags = (FLAG_EXTENDED if rec.extended else 0) | (FLAG_TX if rec.direction == "Tx" else 0)
    columns.append(t_s, rec.can_id, flags, payload)
    return None


def load_trc(
    path: Path | str,
    *,
    progress: _ProgressReporter | None = None,
    progress_range: tuple[float, float] = (0.0, 1.0),
) -> FrameTimeline:
    """Load a PEAK TRC 1.1 trace into a ``FrameTimeline`` without building checkpoints."""
    trc_path = Path(path)
    columns = _FrameColumns()
    file_size = trc_path.stat().st_size
    size_mb = file_size / (1024 * 1024)
    p_lo, p_hi = progress_range
    p_span = p_hi - p_lo
    if progress is not None:
        progress.report("reading", p_lo, f"Reading TRC (0.0 / {size_mb:.1f} MB)...", force=True)

    incomplete_tail: peak_trc_audit.IncompleteTail | None = None
    with trc_path.open("rb", buffering=262144) as stream:
        line_number, bytes_read, pending = _read_trc_headers(trc_path, stream)
        if pending is not None:
            incomplete_tail = _append_trc_fallback(
                trc_path, columns, pending[0], pending[1], terminated=pending[2]
            )
        row_count = 0
        for raw in stream:
            line_number += 1
            bytes_read += len(raw)
            row_count += 1
            if progress is not None and (row_count & 0x3FFF) == 0:
                frac = p_lo + (p_span * bytes_read / file_size if file_size else 0.0)
                progress.report(
                    "reading",
                    frac,
                    f"Reading TRC ({bytes_read / (1024 * 1024):.1f} / {size_mb:.1f} MB)...",
                )
            if not raw or raw[-1] != 10:
                tail = _append_trc_fallback(trc_path, columns, line_number, raw, terminated=False)
                if tail is not None:
                    incomplete_tail = tail
                continue
            fast = _parse_trc_fast_row(raw)
            if fast is not None:
                columns.append(fast[0], fast[1], fast[2], fast[3])
            else:
                tail = _append_trc_fallback(trc_path, columns, line_number, raw, terminated=True)
                if tail is not None:
                    incomplete_tail = tail

    timeline = columns.timeline(trc_path, "TRC")
    timeline.incomplete_tail = incomplete_tail
    return timeline


def load_candump(
    path: Path | str,
    *,
    progress: _ProgressReporter | None = None,
    progress_range: tuple[float, float] = (0.0, 1.0),
) -> FrameTimeline:
    """Load a SocketCAN candump file into a ``FrameTimeline`` without building checkpoints."""
    can_path = Path(path)
    columns = _FrameColumns()
    first: float | None = None
    last = 0.0
    file_size = can_path.stat().st_size
    size_mb = file_size / (1024 * 1024)
    p_lo, p_hi = progress_range
    p_span = p_hi - p_lo
    if progress is not None:
        progress.report("reading", p_lo, f"Reading candump (0.0 / {size_mb:.1f} MB)...", force=True)
    bytes_read = 0
    with can_path.open("r", encoding="utf-8", buffering=262144) as source:
        for idx, line in enumerate(source):
            bytes_read += len(line)
            if progress is not None and (idx & 0x3FFF) == 0:
                frac = p_lo + (p_span * bytes_read / file_size if file_size else 0.0)
                progress.report(
                    "reading",
                    frac,
                    f"Reading candump ({bytes_read / (1024 * 1024):.1f} / {size_mb:.1f} MB)...",
                )
            parsed = parse_candump_line(line)
            if parsed is None:
                continue
            frame_id, payload, timestamp, is_ext = parsed
            if timestamp is not None:
                if first is None:
                    first = timestamp
                last = max(last, timestamp - first)
            columns.append(last, frame_id, FLAG_EXTENDED if is_ext else 0, payload)
    return columns.timeline(can_path, "candump")


def _resolve_mlg_columns(
    fields: tuple[mlvlg.FieldSpec, ...],
    eff_catalog: dashboard_channels.ChannelCatalog,
    *,
    channel_map: Mapping[str, str] | None = None,
) -> tuple[
    int | None,
    dict[str, array[float]],
    list[tuple[int, Callable[[float], None], bool, float, float]],
    list[object],
    list[dashboard_channels.ChannelSpec],
]:
    elapsed_position: int | None = None
    seen_date = False
    columns: dict[str, array[float]] = {}
    kept_appends: list[tuple[int, Callable[[float], None], bool, float, float]] = []
    extra_channel_defs: list[object] = []
    channel_specs: list[dashboard_channels.ChannelSpec] = []
    used_keys: set[str] = set()

    for idx, fld in enumerate(fields):
        raw_name = (fld.name or "").strip()
        low = raw_name.lower()
        if low in ("elapsed", "time", "time_s", "timestamp") and elapsed_position is None:
            elapsed_position = idx
            continue
        if low == "date" and not seen_date:
            seen_date = True
            continue
        if not raw_name:
            continue

        key = _resolve_single_mlg_field(
            raw_name, fld, eff_catalog, used_keys, extra_channel_defs, channel_map=channel_map
        )
        used_keys.add(key)
        mapped_lbl = channel_map.get(raw_name, "").strip() if channel_map is not None else ""
        channel_specs.append(build_mlg_channel_spec(key, mapped_lbl or raw_name, fld, eff_catalog))
        col = columns.setdefault(key, array("f"))
        scale = float(getattr(fld, "scale", 1.0))
        transform = float(getattr(fld, "transform", 0.0))
        needs_scale = (math.isfinite(scale) and scale != 1.0) or (
            math.isfinite(transform) and transform != 0.0
        )
        kept_appends.append((idx, col.append, needs_scale, scale, transform))

    return elapsed_position, columns, kept_appends, extra_channel_defs, channel_specs


def _dedupe_mlg_key(base_cand: str, used_keys: set[str]) -> str:
    key = base_cand
    suffix = 2
    while key in used_keys:
        key = f"{base_cand}_{suffix}"
        suffix += 1
    return key


def _append_mlg_extra_channel(
    key: str,
    label: str,
    fld: mlvlg.FieldSpec,
    eff_catalog: dashboard_channels.ChannelCatalog,
    extra_channel_defs: list[object],
) -> None:
    if key in eff_catalog:
        return
    extra_channel_defs.append(
        csv_log.ProtocolParameter(
            key=key,
            param_id=key,
            label=label,
            group=fld.category or "MLG Channels",
            unit=fld.units or "",
            digits=max(0, int(fld.digits)),
            numeric=True,
            description=f"MLG recorded channel {label!r}",
        )
    )


def _resolve_mapped_mlg_field(
    mapped: str,
    fld: mlvlg.FieldSpec,
    eff_catalog: dashboard_channels.ChannelCatalog,
    used_keys: set[str],
    extra_channel_defs: list[object],
) -> str:
    resolved_mapped = eff_catalog.resolve_key(mapped, prefer_exact=True)
    if resolved_mapped is not None and resolved_mapped not in used_keys:
        return resolved_mapped
    key = _dedupe_mlg_key(mapped, used_keys)
    _append_mlg_extra_channel(key, mapped, fld, eff_catalog, extra_channel_defs)
    return key


def _resolve_single_mlg_field(  # noqa: PLR0913
    raw_name: str,
    fld: mlvlg.FieldSpec,
    eff_catalog: dashboard_channels.ChannelCatalog,
    used_keys: set[str],
    extra_channel_defs: list[object],
    *,
    channel_map: Mapping[str, str] | None = None,
) -> str:
    if channel_map is not None and raw_name in channel_map:
        mapped = channel_map[raw_name].strip()
        if mapped:
            return _resolve_mapped_mlg_field(
                mapped, fld, eff_catalog, used_keys, extra_channel_defs
            )
    resolved = eff_catalog.resolve_key(raw_name, prefer_exact=True)
    if resolved is not None and resolved not in used_keys:
        return resolved
    ns_cand = raw_name.strip()
    if _NAMESPACED_KEY_RE.fullmatch(ns_cand):
        resolved_ns = eff_catalog.resolve_key(ns_cand, prefer_exact=True)
        if resolved_ns is not None and resolved_ns not in used_keys:
            return resolved_ns
        key = (
            ns_cand
            if ns_cand in eff_catalog and ns_cand not in used_keys
            else _dedupe_mlg_key(ns_cand, used_keys)
        )
        _append_mlg_extra_channel(key, raw_name, fld, eff_catalog, extra_channel_defs)
        return key
    slug = _slugify(raw_name)
    if slug in eff_catalog and slug not in used_keys:
        return slug
    cat_low = (fld.category or "").strip().lower()
    base_cand = f"ext:{slug}" if "external" in cat_low else slug
    key = _dedupe_mlg_key(base_cand, used_keys)
    _append_mlg_extra_channel(key, raw_name, fld, eff_catalog, extra_channel_defs)
    return key


class _MlgStreamState:
    __slots__ = (
        "cumulative_tick_s",
        "data_records",
        "elapsed_position",
        "last_data_elapsed",
        "last_data_ticks",
        "mlg_markers",
        "pending_early_markers",
        "times",
    )

    def __init__(self, elapsed_position: int | None) -> None:
        self.elapsed_position = elapsed_position
        self.times: array[float] = array("d")
        self.mlg_markers: list[EventRecord] = []
        self.pending_early_markers: list[tuple[int, str]] = []
        self.last_data_elapsed: float | None = None
        self.last_data_ticks: int | None = None
        self.cumulative_tick_s: float = 0.0
        self.data_records: int = 0

    @staticmethod
    def _make_marker(time_s: float, message: str) -> EventRecord:
        label = message or "Marker"
        return EventRecord(
            time=time_s, kind="Manual", label=label, source="mlg", original_label=label
        )

    def handle_marker(self, marker_ticks: int, message: str) -> None:
        if self.last_data_elapsed is None or self.last_data_ticks is None:
            self.pending_early_markers.append((marker_ticks, message))
            return
        delta_ticks = (marker_ticks - self.last_data_ticks) & 0xFFFF
        marker_time = self.last_data_elapsed + delta_ticks / mlvlg.TIMESTAMP_TICKS_PER_SECOND
        self.mlg_markers.append(self._make_marker(marker_time, message))

    def record_data_time(self, data_ticks: int, values: tuple[object, ...]) -> float:
        self.data_records += 1
        if self.elapsed_position is not None:
            raw_elapsed = values[self.elapsed_position]
            t_val = float(raw_elapsed) if isinstance(raw_elapsed, (int, float)) else math.nan
            if not math.isfinite(t_val) or t_val < 0.0:
                t_val = self.last_data_elapsed if self.last_data_elapsed is not None else 0.0
        else:
            if self.last_data_ticks is not None:
                delta_ticks = (data_ticks - self.last_data_ticks) & 0xFFFF
                self.cumulative_tick_s += delta_ticks / mlvlg.TIMESTAMP_TICKS_PER_SECOND
            t_val = self.cumulative_tick_s

        if self.last_data_elapsed is not None and t_val < self.last_data_elapsed:
            t_val = self.last_data_elapsed

        if self.pending_early_markers:
            for marker_ticks, message in self.pending_early_markers:
                marker_time = min(t_val, marker_ticks / mlvlg.TIMESTAMP_TICKS_PER_SECOND)
                self.mlg_markers.append(self._make_marker(marker_time, message))
            self.pending_early_markers.clear()

        if self.mlg_markers and self.mlg_markers[-1].time > t_val:
            clamped_t = self.last_data_elapsed if self.last_data_elapsed is not None else t_val
            prev = self.mlg_markers[-1]
            self.mlg_markers[-1] = EventRecord(
                time=clamped_t,
                kind=prev.kind,
                label=prev.label,
                source=prev.source,
                original_label=prev.original_label,
            )

        self.last_data_elapsed = t_val
        self.last_data_ticks = data_ticks
        if self.times and t_val < self.times[-1]:
            t_val = self.times[-1]
        self.times.append(t_val)
        return t_val


class _MlgBlockDecoder:
    def __init__(
        self,
        mlg_path: Path,
        record_length: int,
        fields: tuple[mlvlg.FieldSpec, ...],
        kept_appends: list[tuple[int, Callable[[float], None], bool, float, float]],
        state: _MlgStreamState,
    ) -> None:
        self.mlg_path = mlg_path
        self.record_length = record_length
        self.kept_appends = kept_appends
        self.state = state
        record = struct.Struct(
            ">" + "".join(mlvlg.FIELD_STRUCTS[fld.field_type][1:] for fld in fields)
        )
        self.unpack_from = record.unpack_from
        self.u16_unpack_from = struct.Struct(">H").unpack_from

    def decode_data_block(self, data: bytes, mv: memoryview, offset: int) -> int:
        data_block_size = 4 + self.record_length + 1
        if offset + data_block_size > len(data):
            raise mlvlg.MlvlgError(f"{self.mlg_path}: truncated MLVLG data block")
        payload_start = offset + 4
        payload_end = payload_start + self.record_length
        if (sum(mv[payload_start:payload_end]) & 0xFF) != data[payload_end]:
            raise mlvlg.MlvlgError(
                f"{self.mlg_path}: CRC mismatch at data record {self.state.data_records}"
            )
        data_ticks = int(self.u16_unpack_from(data, offset + 2)[0])
        values = self.unpack_from(data, payload_start)
        self.state.record_data_time(data_ticks, values)
        for position, append_fn, needs_scale, scale, transform in self.kept_appends:
            raw_v = values[position]
            if (
                isinstance(raw_v, (int, float))
                and not isinstance(raw_v, bool)
                and math.isfinite(raw_v)
            ):
                num = float(raw_v)
                append_fn((num + transform) * scale if needs_scale else num)
            else:
                append_fn(math.nan)
        return offset + data_block_size

    def decode_all(
        self,
        data: bytes,
        data_begin: int,
        *,
        progress: _ProgressReporter | None = None,
        progress_range: tuple[float, float] = (0.0, 1.0),
    ) -> None:
        total_bytes = len(data)
        size_mb = total_bytes / (1024 * 1024)
        p_lo, p_hi = progress_range
        p_span = p_hi - p_lo
        mv = memoryview(data)
        offset = data_begin
        block_counter = 0
        marker_block_size = 4 + mlvlg.MLG_MARKER_MESSAGE_SIZE

        while offset < total_bytes:
            if progress is not None and (block_counter & 0x1FFF) == 0:
                frac = p_lo + (p_span * offset / total_bytes if total_bytes else 0.0)
                progress.report(
                    "reading",
                    frac,
                    f"Reading MLG ({offset / (1024 * 1024):.1f} / {size_mb:.1f} MB)...",
                )
            if offset + 4 > total_bytes:
                raise mlvlg.MlvlgError(f"{self.mlg_path}: truncated MLVLG block header")
            block_type = data[offset]
            if data[offset + 1] != (block_counter & 0xFF):
                raise mlvlg.MlvlgError(
                    f"{self.mlg_path}: invalid block counter at block {block_counter}"
                )
            block_counter += 1
            if block_type == 1:
                if offset + marker_block_size > total_bytes:
                    raise mlvlg.MlvlgError(f"{self.mlg_path}: truncated MLVLG marker block")
                _cnt, marker_ticks, message = mlvlg.decode_marker_block(
                    data[offset : offset + marker_block_size]
                )
                offset += marker_block_size
                self.state.handle_marker(marker_ticks, message)
                continue
            if block_type != 0:
                raise mlvlg.MlvlgError(
                    f"{self.mlg_path}: unsupported MLVLG block type {block_type}"
                )
            offset = self.decode_data_block(data, mv, offset)


def load_mlg(
    path: Path | str,
    *,
    catalog: dashboard_channels.ChannelCatalog | None = None,
    candidate_catalogs: Sequence[dashboard_channels.ChannelCatalog] | None = None,
    progress: _ProgressReporter | None = None,
    progress_range: tuple[float, float] = (0.0, 1.0),
) -> RecordTimeline:
    """Load an MLVLG v2 file into a ``RecordTimeline`` without building checkpoints."""
    mlg_path = Path(path)
    if progress is not None:
        progress.report("reading", progress_range[0], f"Reading {mlg_path.name}...", force=True)
    data = mlg_path.read_bytes()
    data_begin, record_length, fields = mlvlg.parse_header_and_fields(mlg_path, data)
    channel_map = load_channels_sidecar(mlg_path)
    if catalog is None and candidate_catalogs is not None and candidate_catalogs:
        catalog = select_mlg_candidate_catalog(fields, candidate_catalogs, channel_map=channel_map)
    eff_catalog = catalog if catalog is not None else dashboard_channels.ChannelCatalog.default()
    elapsed_pos, columns, kept_appends, extra_defs, channel_specs = _resolve_mlg_columns(
        fields, eff_catalog, channel_map=channel_map
    )
    state = _MlgStreamState(elapsed_pos)
    decoder = _MlgBlockDecoder(mlg_path, record_length, fields, kept_appends, state)
    decoder.decode_all(data, data_begin, progress=progress, progress_range=progress_range)
    if state.data_records == 0:
        raise mlvlg.MlvlgError(f"{mlg_path}: MLVLG contains no data records")
    timeline = RecordTimeline(
        mlg_path,
        state.times,
        columns,
        channel_defs=extra_defs,
        channel_specs=channel_specs,
    )
    timeline.mlg_markers = tuple(state.mlg_markers)
    return timeline


def load_csv(
    path: Path | str,
    *,
    catalog: dashboard_channels.ChannelCatalog | None = None,
    candidate_catalogs: Sequence[dashboard_channels.ChannelCatalog] | None = None,
    progress: _ProgressReporter | None = None,
    progress_range: tuple[float, float] = (0.0, 1.0),
) -> CsvTimeline:
    """Load a CSV or TSV telemetry log into a ``CsvTimeline`` without building checkpoints."""
    if catalog is None and candidate_catalogs is not None and candidate_catalogs:
        catalog = csv_log.select_csv_candidate_catalog(path, candidate_catalogs)
    eff_catalog = catalog if catalog is not None else dashboard_channels.ChannelCatalog.default()
    parsed = csv_log.parse_csv_log(
        path,
        catalog=eff_catalog,
        progress=progress,
        progress_range=progress_range,
    )
    return CsvTimeline(
        parsed.path,
        parsed.times,
        parsed.columns,
        channel_defs=parsed.channel_defs,
        channel_specs=parsed.channel_specs,
        logparam_to_key=parsed.logparam_to_key,
        mappings=parsed.mappings,
        delimiter=parsed.delimiter,
    )


class _AnalysisSeriesBuilder:
    __slots__ = ("col_items", "columns", "series_times")

    def __init__(self) -> None:
        self.series_times: array[float] = array("d")
        self.columns: dict[str, array[float]] = {}
        self.col_items: list[tuple[str, Callable[[float], None]]] = []

    def record_row(self, sample_time: float, numeric: dict[str, float]) -> None:
        sample_index = len(self.series_times)
        self.series_times.append(sample_time)
        nan = math.nan
        num_get = numeric.get
        matched = 0
        for key, col_append in self.col_items:
            val = num_get(key)
            if val is None:
                col_append(nan)
            else:
                col_append(val)
                matched += 1
        if matched < len(numeric):
            for key, val in numeric.items():
                if key not in self.columns:
                    col: array[float] = array("f", [nan] * sample_index)
                    col.append(val)
                    self.columns[key] = col
                    self.col_items.append((key, col.append))


def build_analysis(
    timeline: Timeline,
    *,
    can_decoders: object = None,
    rule_registry: EventRuleRegistry | None = None,
    progress: _ProgressReporter | None = None,
    progress_range: tuple[float, float] = (0.0, 1.0),
) -> tuple[tuple[EventRecord, ...], ReplaySeries]:
    """Single linear pass producing deterministic plugin auto-events and ``ReplaySeries``."""
    replay_model = TelemetryModel(
        can_decoders=can_decoders,
        acceleration_ranges=timeline.timer_ranges,
    )
    configure_replay_model_speed(replay_model, timeline, can_decoders)
    detector = EventDetector(rule_registry=rule_registry)
    auto_events: list[EventRecord] = []
    builder = _AnalysisSeriesBuilder()
    times = timeline.times
    total = len(times)
    p_lo, p_hi = progress_range
    p_span = p_hi - p_lo
    if progress is not None:
        progress.report("analyzing", p_lo, f"Analyzing 0 / {total:,}...", force=True)

    is_record = isinstance(timeline, (RecordTimeline, CsvTimeline))
    is_frame = isinstance(timeline, FrameTimeline)
    progress_mask = 0x07FF if is_record else 0x1FFF
    unit_label = "records" if is_record else "frames"

    for index in range(total):
        if progress is not None and (index & progress_mask) == 0:
            frac = p_lo + (p_span * index / total if total else 0.0)
            progress.report("analyzing", frac, f"Analyzing {index:,} / {total:,} {unit_label}...")
        t = times[index]
        if is_record:
            assert isinstance(timeline, (RecordTimeline, CsvTimeline))  # noqa: S101
            ingested = replay_model.ingest_snapshot(timeline.item(index, t), now=t)
        elif is_frame:
            assert isinstance(timeline, FrameTimeline)  # noqa: S101
            ingested = replay_model.ingest_frame(timeline.item(index, t), now=t)
        else:
            ingested = False
        if ingested:
            ev = detector.observe(t, replay_model)
            if ev:
                auto_events.extend(ev)
            builder.record_row(t, replay_model.numeric_values())

    if is_frame and can_decoders is not None:
        assert isinstance(timeline, FrameTimeline)  # noqa: S101
        timeline.matched_decoder_ids = replay_model.active_decoder_ids()

    gaps = detect_gaps(
        builder.series_times,
        threshold=adaptive_gap_threshold(builder.series_times),
    )
    return tuple(auto_events), ReplaySeries(builder.series_times, builder.columns, gaps)


_load_trc = load_trc
_load_candump = load_candump
_load_mlg = load_mlg
_load_csv = load_csv
