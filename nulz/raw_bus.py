"""Thread-safe raw CAN bus ring buffer and replay trace reader for monitoring."""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass
from pathlib import Path
import threading
import time
from typing import Any, Literal, Sequence

from tools.can_dashboard.model import FrameRecord

DEFAULT_RAW_BUS_CAPACITY = 8192
MAX_WAIT_SECONDS = 15.0
MAX_QUERY_FRAMES = 2000

FrameDirection = Literal["rx", "tx"]


@dataclass(frozen=True, slots=True)
class RawCanFrame:
    """One raw CAN frame captured from the bus or a trace recording."""

    seq: int
    timestamp: float
    received_monotonic: float
    arbitration_id: int
    data: bytes
    dlc: int
    is_extended_id: bool = False
    is_remote_frame: bool = False
    is_error_frame: bool = False
    direction: FrameDirection = "rx"

    def to_dict(self) -> dict[str, Any]:
        width = 8 if self.is_extended_id else 3
        return {
            "seq": self.seq,
            "ts": round(self.timestamp, 6),
            "can_id": self.arbitration_id,
            "can_id_hex": f"0x{self.arbitration_id:0{width}X}",
            "extended": self.is_extended_id,
            "rtr": self.is_remote_frame,
            "error": self.is_error_frame,
            "dir": self.direction,
            "dlc": self.dlc,
            "data_hex": self.data.hex(" ").upper(),
        }


def _matches_filter(
    frame: RawCanFrame,
    *,
    can_ids: frozenset[int] | None,
    id_min: int | None,
    id_max: int | None,
    extended: bool | None,
    direction: FrameDirection | None,
    include_errors: bool,
    since_seq: int | None,
    payload_prefix: bytes | None,
) -> bool:
    if since_seq is not None and frame.seq <= since_seq:
        return False
    if not include_errors and frame.is_error_frame:
        return False
    if extended is not None and frame.is_extended_id != extended:
        return False
    if direction is not None and frame.direction != direction:
        return False
    if can_ids is not None and frame.arbitration_id not in can_ids:
        return False
    if id_min is not None and frame.arbitration_id < id_min:
        return False
    if id_max is not None and frame.arbitration_id > id_max:
        return False
    if payload_prefix is not None and not frame.data.startswith(payload_prefix):
        return False
    return True


def parse_hex_bytes(value: str) -> bytes:
    """Parse a hex byte string (with optional spaces, colons, or 0x prefixes)."""
    cleaned = value.strip()
    if not cleaned:
        return b""
    tokens = cleaned.replace(":", " ").replace("-", " ").replace(",", " ").split()
    if len(tokens) == 1:
        raw = tokens[0]
        if raw.lower().startswith("0x"):
            raw = raw[2:]
        if len(raw) % 2 != 0:
            raise ValueError(f"hex payload must have an even number of digits: {value!r}")
        try:
            return bytes.fromhex(raw)
        except ValueError as error:
            raise ValueError(f"invalid hex payload: {value!r}") from error
    out = bytearray()
    for token in tokens:
        part = token[2:] if token.lower().startswith("0x") else token
        if not 1 <= len(part) <= 2:
            raise ValueError(f"invalid hex byte {token!r} in {value!r}")
        try:
            out.append(int(part, 16))
        except ValueError as error:
            raise ValueError(f"invalid hex byte {token!r} in {value!r}") from error
    return bytes(out)


class RawBusMonitor:
    """Bounded thread-safe ring buffer of raw RX/TX/error CAN frames."""

    def __init__(self, *, capacity: int = DEFAULT_RAW_BUS_CAPACITY) -> None:
        if capacity <= 0:
            raise ValueError("capacity must be positive")
        self._capacity = int(capacity)
        self._cond = threading.Condition(threading.Lock())
        self._frames: deque[RawCanFrame] = deque(maxlen=self._capacity)
        self._next_seq = 1
        self._dropped_total = 0
        self._waiters = 0
        self._all_frames_until = 0.0

    @property
    def capacity(self) -> int:
        return self._capacity

    @property
    def wants_all_frames(self) -> bool:
        """True while a consumer actively polls or watches unfiltered raw CAN."""
        return self._waiters > 0 or time.monotonic() < self._all_frames_until

    def touch_consumer(self, ttl_s: float = 60.0) -> None:
        self._all_frames_until = max(self._all_frames_until, time.monotonic() + ttl_s)

    def clear(self) -> None:
        with self._cond:
            self._frames.clear()
            self._dropped_total = 0
            self._cond.notify_all()

    def latest_seq(self) -> int:
        with self._cond:
            return self._next_seq - 1

    def wait_for_frames(
        self,
        *,
        since_seq: int,
        can_ids: Sequence[int] | None = None,
        direction: FrameDirection | None = None,
        limit: int = 256,
        timeout_s: float = 0.05,
    ) -> tuple[list[RawCanFrame], int]:
        """Return new RawCanFrame objects strictly after ``since_seq`` and the latest seq."""
        id_set = frozenset(int(v) for v in can_ids) if can_ids is not None else None
        capped = max(1, int(limit))
        deadline = time.monotonic() + max(0.0, float(timeout_s))
        self.touch_consumer()
        with self._cond:
            self._waiters += 1
            try:
                while True:
                    latest = self._next_seq - 1
                    matched = [
                        frame
                        for frame in self._frames
                        if _matches_filter(
                            frame,
                            can_ids=id_set,
                            id_min=None,
                            id_max=None,
                            extended=None,
                            direction=direction,
                            include_errors=True,
                            since_seq=since_seq,
                            payload_prefix=None,
                        )
                    ]
                    if matched:
                        selected = matched[:capped]
                        return selected, selected[-1].seq
                    remaining = deadline - time.monotonic()
                    if remaining <= 0.0:
                        return [], latest
                    self._cond.wait(timeout=remaining)
            finally:
                self._waiters -= 1

    def record_raw(
        self,
        *,
        arbitration_id: int,
        data: bytes,
        timestamp: float,
        received_monotonic: float | None = None,
        is_extended_id: bool = False,
        is_remote_frame: bool = False,
        is_error_frame: bool = False,
        dlc: int | None = None,
        direction: FrameDirection = "rx",
    ) -> RawCanFrame:
        payload = data if type(data) is bytes else bytes(data)
        mono = time.monotonic() if received_monotonic is None else float(received_monotonic)
        resolved_dlc = len(payload) if dlc is None else int(dlc)
        with self._cond:
            if len(self._frames) >= self._capacity:
                self._dropped_total += 1
            entry = RawCanFrame(
                seq=self._next_seq,
                timestamp=float(timestamp),
                received_monotonic=mono,
                arbitration_id=int(arbitration_id),
                data=payload,
                dlc=resolved_dlc,
                is_extended_id=bool(is_extended_id),
                is_remote_frame=bool(is_remote_frame),
                is_error_frame=bool(is_error_frame),
                direction=direction,
            )
            self._next_seq += 1
            self._frames.append(entry)
            if self._waiters > 0:
                self._cond.notify_all()
            return entry

    def record_frame(
        self,
        frame: FrameRecord,
        *,
        direction: FrameDirection = "rx",
    ) -> RawCanFrame:
        return self.record_raw(
            arbitration_id=frame.arbitration_id,
            data=frame.data,
            timestamp=frame.timestamp,
            received_monotonic=frame.received_monotonic,
            is_extended_id=frame.is_extended_id,
            is_remote_frame=frame.is_remote_frame,
            is_error_frame=frame.is_error_frame,
            dlc=frame.dlc,
            direction=direction,
        )

    def snapshot_frames(
        self,
        *,
        can_ids: Sequence[int] | None = None,
        id_min: int | None = None,
        id_max: int | None = None,
        extended: bool | None = None,
        direction: FrameDirection | None = None,
        include_errors: bool = True,
        since_seq: int | None = None,
        payload_prefix: bytes | None = None,
        limit: int = 256,
    ) -> dict[str, Any]:
        self.touch_consumer()
        capped_limit = max(1, min(MAX_QUERY_FRAMES, int(limit)))
        id_set = frozenset(int(v) for v in can_ids) if can_ids is not None else None
        with self._cond:
            buffered = len(self._frames)
            latest = self._next_seq - 1
            oldest = self._frames[0].seq if self._frames else None
            dropped = self._dropped_total
            matched = [
                frame
                for frame in self._frames
                if _matches_filter(
                    frame,
                    can_ids=id_set,
                    id_min=id_min,
                    id_max=id_max,
                    extended=extended,
                    direction=direction,
                    include_errors=include_errors,
                    since_seq=since_seq,
                    payload_prefix=payload_prefix,
                )
            ]
        truncated = len(matched) > capped_limit
        selected = matched[-capped_limit:] if since_seq is None else matched[:capped_limit]
        return {
            "source": "live",
            "latest_seq": latest,
            "oldest_seq": oldest,
            "buffered_frames": buffered,
            "dropped_total": dropped,
            "matched_count": len(matched),
            "truncated": truncated,
            "frames": [frame.to_dict() for frame in selected],
        }

    def summarize(
        self,
        *,
        can_ids: Sequence[int] | None = None,
        id_min: int | None = None,
        id_max: int | None = None,
        extended: bool | None = None,
        window_s: float | None = None,
    ) -> dict[str, Any]:
        id_set = frozenset(int(v) for v in can_ids) if can_ids is not None else None
        with self._cond:
            frames = list(self._frames)
            latest = self._next_seq - 1
            dropped = self._dropped_total
        if window_s is not None and window_s > 0 and frames:
            cutoff = frames[-1].received_monotonic - float(window_s)
            frames = [f for f in frames if f.received_monotonic >= cutoff]
        return _summarize_raw_frames(
            frames,
            source="live",
            latest_seq=latest,
            dropped_total=dropped,
            can_ids=id_set,
            id_min=id_min,
            id_max=id_max,
            extended=extended,
        )

    def wait_frames(
        self,
        *,
        can_ids: Sequence[int] | None = None,
        id_min: int | None = None,
        id_max: int | None = None,
        extended: bool | None = None,
        direction: FrameDirection | None = None,
        include_errors: bool = True,
        since_seq: int | None = None,
        payload_prefix: bytes | None = None,
        timeout_s: float = 5.0,
        max_frames: int = 16,
    ) -> dict[str, Any]:
        bounded_timeout = max(0.05, min(MAX_WAIT_SECONDS, float(timeout_s)))
        bounded_max = max(1, min(MAX_QUERY_FRAMES, int(max_frames)))
        id_set = frozenset(int(v) for v in can_ids) if can_ids is not None else None
        deadline = time.monotonic() + bounded_timeout

        with self._cond:
            cursor = (self._next_seq - 1) if since_seq is None else int(since_seq)
            collected: list[RawCanFrame] = []
            while True:
                if self._frames:
                    for frame in self._frames:
                        if frame.seq <= cursor:
                            continue
                        if _matches_filter(
                            frame,
                            can_ids=id_set,
                            id_min=id_min,
                            id_max=id_max,
                            extended=extended,
                            direction=direction,
                            include_errors=include_errors,
                            since_seq=cursor,
                            payload_prefix=payload_prefix,
                        ):
                            collected.append(frame)
                            if len(collected) >= bounded_max:
                                break
                    cursor = self._next_seq - 1
                if collected:
                    break
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                self._cond.wait(timeout=remaining)
            latest = self._next_seq - 1

        return {
            "source": "live",
            "latest_seq": latest,
            "timed_out": len(collected) == 0,
            "matched_count": len(collected),
            "frames": [frame.to_dict() for frame in collected],
        }


def _summarize_raw_frames(
    frames: Sequence[RawCanFrame],
    *,
    source: str,
    latest_seq: int,
    dropped_total: int,
    can_ids: frozenset[int] | None,
    id_min: int | None,
    id_max: int | None,
    extended: bool | None,
) -> dict[str, Any]:
    groups: dict[tuple[int, bool], dict[str, Any]] = {}
    error_frames = 0
    for frame in frames:
        if frame.is_error_frame:
            error_frames += 1
            continue
        if extended is not None and frame.is_extended_id != extended:
            continue
        if can_ids is not None and frame.arbitration_id not in can_ids:
            continue
        if id_min is not None and frame.arbitration_id < id_min:
            continue
        if id_max is not None and frame.arbitration_id > id_max:
            continue
        key = (frame.arbitration_id, frame.is_extended_id)
        entry = groups.get(key)
        if entry is None:
            groups[key] = {
                "can_id": frame.arbitration_id,
                "extended": frame.is_extended_id,
                "count": 1,
                "rx_count": 1 if frame.direction == "rx" else 0,
                "tx_count": 1 if frame.direction == "tx" else 0,
                "first_ts": frame.timestamp,
                "last_ts": frame.timestamp,
                "first_data": frame.data,
                "last_data": frame.data,
                "last_dlc": frame.dlc,
                "changed_mask": 0,
            }
        else:
            entry["count"] += 1
            if frame.direction == "rx":
                entry["rx_count"] += 1
            else:
                entry["tx_count"] += 1
            entry["last_ts"] = frame.timestamp
            entry["last_dlc"] = frame.dlc
            prev = entry["last_data"]
            cur = frame.data
            mask = entry["changed_mask"]
            for idx in range(max(len(prev), len(cur))):
                a = prev[idx] if idx < len(prev) else None
                b = cur[idx] if idx < len(cur) else None
                if a != b:
                    mask |= 1 << idx
            entry["changed_mask"] = mask
            entry["last_data"] = cur

    rows: list[dict[str, Any]] = []
    for (arb_id, is_ext), entry in sorted(groups.items()):
        span = entry["last_ts"] - entry["first_ts"]
        rate_hz = (
            round((entry["count"] - 1) / span, 2)
            if entry["count"] > 1 and span > 1e-6
            else None
        )
        width = 8 if is_ext else 3
        changed_indices = [
            idx for idx in range(8) if entry["changed_mask"] & (1 << idx)
        ]
        rows.append({
            "can_id": arb_id,
            "can_id_hex": f"0x{arb_id:0{width}X}",
            "extended": is_ext,
            "count": entry["count"],
            "rx_count": entry["rx_count"],
            "tx_count": entry["tx_count"],
            "rate_hz": rate_hz,
            "first_ts": round(entry["first_ts"], 6),
            "last_ts": round(entry["last_ts"], 6),
            "last_dlc": entry["last_dlc"],
            "last_data_hex": entry["last_data"].hex(" ").upper(),
            "changed_bytes_mask": f"0x{entry['changed_mask']:02X}",
            "changed_byte_indices": changed_indices,
        })

    return {
        "source": source,
        "latest_seq": latest_seq,
        "dropped_total": dropped_total,
        "total_frames_scanned": len(frames),
        "error_frames": error_frames,
        "distinct_ids": len(rows),
        "ids": rows,
    }


def load_raw_frames_from_replay(
    timeline,
    *,
    t_start: float | None = None,
    t_end: float | None = None,
) -> list[RawCanFrame]:
    """Extract raw CAN frames from a loaded FrameTimeline or its backing TRC file."""
    path: Path | None = getattr(timeline, "path", None)
    kind: str = getattr(timeline, "kind", "")
    # For PEAK TRC files on disk, read all bus IDs (including non-telemetry IDs).
    if kind == "trc" and path is not None and path.is_file():
        from tools.can_dashboard.formats import trc as peak_trc_audit

        out: list[RawCanFrame] = []
        seq = 1
        first_ts: float | None = None
        for rec in peak_trc_audit.iter_records(path):
            ts_abs = rec.offset_ms / 1000.0
            if first_ts is None:
                first_ts = ts_abs
            rel_ts = ts_abs - first_ts
            if t_start is not None and rel_ts < t_start:
                continue
            if t_end is not None and rel_ts > t_end:
                break
            if isinstance(rec, peak_trc_audit.StatusRecord):
                out.append(
                    RawCanFrame(
                        seq=seq,
                        timestamp=rel_ts,
                        received_monotonic=rel_ts,
                        arbitration_id=rec.code,
                        data=rec.data,
                        dlc=len(rec.data),
                        is_extended_id=False,
                        is_remote_frame=False,
                        is_error_frame=True,
                        direction="rx",
                    )
                )
            else:
                direction: FrameDirection = (
                    "tx" if rec.direction.lower() == "tx" else "rx"
                )
                out.append(
                    RawCanFrame(
                        seq=seq,
                        timestamp=rel_ts,
                        received_monotonic=rel_ts,
                        arbitration_id=rec.can_id,
                        data=rec.data,
                        dlc=rec.dlc,
                        is_extended_id=bool(rec.is_extended),
                        is_remote_frame=bool(rec.remote),
                        is_error_frame=False,
                        direction=direction,
                    )
                )
            seq += 1
        return out

    # Fallback: read frames directly from a FrameTimeline in memory.
    ids = getattr(timeline, "ids", None)
    payloads = getattr(timeline, "payloads", None)
    flags = getattr(timeline, "flags", None)
    times = getattr(timeline, "times", None)
    if ids is None or payloads is None or times is None:
        return []
    out = []
    for idx in range(len(times)):
        ts = float(times[idx])
        if t_start is not None and ts < t_start:
            continue
        if t_end is not None and ts > t_end:
            break
        arb_id = int(ids[idx])
        payload = payloads[idx]
        is_err = bool(flags[idx] & 0x01) if flags is not None else False
        out.append(
            RawCanFrame(
                seq=idx + 1,
                timestamp=ts,
                received_monotonic=ts,
                arbitration_id=arb_id,
                data=payload,
                dlc=len(payload),
                is_extended_id=arb_id > 0x7FF,
                is_remote_frame=False,
                is_error_frame=is_err,
                direction="rx",
            )
        )
    return out


def query_replay_raw_bus(
    timeline,
    *,
    mode: Literal["frames", "summary"] = "frames",
    can_ids: Sequence[int] | None = None,
    id_min: int | None = None,
    id_max: int | None = None,
    extended: bool | None = None,
    direction: FrameDirection | None = None,
    include_errors: bool = True,
    since_seq: int | None = None,
    payload_prefix: bytes | None = None,
    t_start: float | None = None,
    t_end: float | None = None,
    limit: int = 256,
) -> dict[str, Any]:
    """Query raw CAN frames or per-ID summary from a loaded replay timeline."""
    frames = load_raw_frames_from_replay(timeline, t_start=t_start, t_end=t_end)
    id_set = frozenset(int(v) for v in can_ids) if can_ids is not None else None
    if mode == "summary":
        return _summarize_raw_frames(
            frames,
            source="replay",
            latest_seq=len(frames),
            dropped_total=0,
            can_ids=id_set,
            id_min=id_min,
            id_max=id_max,
            extended=extended,
        )
    capped_limit = max(1, min(MAX_QUERY_FRAMES, int(limit)))
    matched = [
        frame
        for frame in frames
        if _matches_filter(
            frame,
            can_ids=id_set,
            id_min=id_min,
            id_max=id_max,
            extended=extended,
            direction=direction,
            include_errors=include_errors,
            since_seq=since_seq,
            payload_prefix=payload_prefix,
        )
    ]
    truncated = len(matched) > capped_limit
    selected = matched[:capped_limit]
    return {
        "source": "replay",
        "latest_seq": len(frames),
        "oldest_seq": 1 if frames else None,
        "buffered_frames": len(frames),
        "dropped_total": 0,
        "matched_count": len(matched),
        "truncated": truncated,
        "frames": [frame.to_dict() for frame in selected],
    }
