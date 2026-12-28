"""Universal MLVLG v2 telemetry recorder and interrupted-file recovery."""

from __future__ import annotations

import contextlib
import json
import math
import os
import tempfile
import time
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import SupportsFloat

from nulz.formats import mlvlg

MAX_GAP_SECONDS = 0.3
SYNC_RECORD_INTERVAL = 500
DEFAULT_FSYNC_INTERVAL_S = 3.0
CHANNELS_SIDECAR_VERSION = 1
_MAX_FIELD_NAME_LEN = mlvlg.MLG_FIELD_NAME_SIZE - 1
_MAX_UNITS_LEN = mlvlg.MLG_FIELD_UNITS_SIZE - 1
_MAX_CATEGORY_LEN = mlvlg.MLG_FIELD_CATEGORY_SIZE - 1


def _sanitize_ascii(text: str, limit: int) -> str:
    cleaned = str(text or "").strip()
    replacements = {
        "\u00b0": "deg",
        "\u2103": "degC",
        "\u2013": "-",
        "\u2014": "-",
        "\u2192": "->",
        "\u2190": "<-",
    }
    for src, dst in replacements.items():
        cleaned = cleaned.replace(src, dst)
    cleaned = cleaned.replace("\x00", "")
    encoded = cleaned.encode("ascii", "replace").decode("ascii")
    return encoded[:limit]


def current_channel_name(key: str, label: str = "") -> str:
    """Return a valid MLVLG v2 ASCII field name for a telemetry channel."""
    base = _sanitize_ascii(label or key, _MAX_FIELD_NAME_LEN)
    if not base:
        base = _sanitize_ascii(key, _MAX_FIELD_NAME_LEN) or "channel"
    return base


@dataclass(frozen=True)
class FieldBinding:
    """Binding between a canonical model channel key and its MLVLG v2 descriptor."""

    key: str
    spec: mlvlg.FieldSpec
    source_kind: str = "model"

    @property
    def name(self) -> str:
        return self.spec.name


@dataclass(frozen=True)
class RecordingSummary:
    """Final counts and output metadata returned by ``TelemetryMlgRecorder.close()``."""

    output: Path
    event_records: int
    bridge_records: int = 0
    marker_records: int = 0
    output_existed: bool = False

    @property
    def records(self) -> int:
        return self.event_records + self.bridge_records


@dataclass(frozen=True)
class RecoverySummary:
    """Summary returned by ``recover_recording()`` after prefix recovery."""

    source: Path
    output: Path
    data_records: int
    marker_records: int
    valid_bytes: int
    discarded_bytes: int
    tail_error: str | None = None


def _unique_field_name(candidate: str, used: set[str]) -> str:
    base = _sanitize_ascii(candidate, _MAX_FIELD_NAME_LEN) or "channel"
    if base.lower() not in used:
        used.add(base.lower())
        return base
    suffix_idx = 2
    while True:
        suffix = f"_{suffix_idx}"
        trimmed = base[: _MAX_FIELD_NAME_LEN - len(suffix)]
        attempt = f"{trimmed}{suffix}"
        if attempt.lower() not in used:
            used.add(attempt.lower())
            return attempt
        suffix_idx += 1


def _clone_spec(spec: mlvlg.FieldSpec, used_names: set[str]) -> mlvlg.FieldSpec:
    return mlvlg.FieldSpec(
        name=_unique_field_name(spec.name, used_names),
        units=_sanitize_ascii(spec.units, _MAX_UNITS_LEN),
        category=_sanitize_ascii(spec.category, _MAX_CATEGORY_LEN),
        field_type=spec.field_type,
        display_style=spec.display_style,
        scale=spec.scale,
        transform=spec.transform,
        digits=max(-128, min(127, int(spec.digits))),
    )


def _binding_from_object(
    item: object,
    *,
    source_kind: str,
    used_keys: set[str],
    used_names: set[str],
) -> FieldBinding | None:
    key = str(getattr(item, "key", "") or "").strip()
    if not key or key in used_keys:
        return None
    if hasattr(item, "numeric") and not bool(getattr(item, "numeric", True)):
        return None
    used_keys.add(key)
    unit = _sanitize_ascii(str(getattr(item, "unit", "") or ""), _MAX_UNITS_LEN)
    category = _sanitize_ascii(
        str(getattr(item, "group", "") or getattr(item, "category", "") or "Telemetry"),
        _MAX_CATEGORY_LEN,
    )
    try:
        digits = max(0, min(6, int(getattr(item, "digits", 3))))
    except (TypeError, ValueError):
        digits = 3
    name = _unique_field_name(current_channel_name(key, key), used_names)
    spec = mlvlg.FieldSpec(
        name=name,
        units=unit,
        category=category or "Telemetry",
        field_type=mlvlg.MLG_F32,
        display_style=mlvlg.MLG_FLOAT,
        scale=1.0,
        transform=0.0,
        digits=digits,
    )
    return FieldBinding(key=key, spec=spec, source_kind=source_kind)


def _extract_item_key(item: object) -> str:
    if isinstance(item, FieldBinding):
        return str(item.key).strip()
    if isinstance(item, mlvlg.FieldSpec):
        return str(item.name).strip()
    if isinstance(item, str):
        return item.strip()
    return str(getattr(item, "key", "") or "").strip()


def _coerce_binding(
    item: object,
    *,
    source_kind: str,
    used_keys: set[str],
    used_names: set[str],
    allowed_watch: frozenset[str] | None = None,
) -> FieldBinding | None:
    candidate_key = _extract_item_key(item)
    if (
        allowed_watch is not None
        and candidate_key.startswith("watch:")
        and candidate_key not in allowed_watch
    ):
        return None
    binding: FieldBinding | None = None
    if isinstance(item, FieldBinding):
        key = str(item.key).strip()
        if key and key not in used_keys:
            used_keys.add(key)
            spec = _clone_spec(item.spec, used_names)
            binding = FieldBinding(key=key, spec=spec, source_kind=item.source_kind or source_kind)
    elif isinstance(item, mlvlg.FieldSpec):
        key = str(item.name).strip()
        if key and key not in used_keys:
            used_keys.add(key)
            binding = FieldBinding(
                key=key,
                spec=_clone_spec(item, used_names),
                source_kind=source_kind,
            )
    elif isinstance(item, str):
        key = item.strip()
        if key and key not in used_keys:
            used_keys.add(key)
            spec = mlvlg.FieldSpec(
                name=_unique_field_name(current_channel_name(key), used_names),
                units="",
                category="Telemetry",
                field_type=mlvlg.MLG_F32,
                display_style=mlvlg.MLG_FLOAT,
                scale=1.0,
                transform=0.0,
                digits=3,
            )
            binding = FieldBinding(key=key, spec=spec, source_kind=source_kind)
    else:
        binding = _binding_from_object(
            item,
            source_kind=source_kind,
            used_keys=used_keys,
            used_names=used_names,
        )
    return binding


def build_bindings(
    channels: Iterable[object] = (),
    *,
    external_channels: Iterable[object] = (),
    protocol_channels: Iterable[object] = (),
    active_watch_keys: Iterable[str] | None = None,
) -> tuple[FieldBinding, ...]:
    """Build ordered MLVLG v2 field bindings starting with ``Date`` and ``Elapsed``.

    When ``active_watch_keys`` is provided (including an empty iterable), any
    dynamic ``watch:*`` channel not present in ``active_watch_keys`` is excluded.
    """
    allowed_watch: frozenset[str] | None = (
        None
        if active_watch_keys is None
        else frozenset(str(k).strip() for k in active_watch_keys if str(k).strip())
    )
    used_keys: set[str] = {"__date__", "__elapsed__", "date", "elapsed"}
    used_names: set[str] = {"date", "elapsed"}
    bindings: list[FieldBinding] = [
        FieldBinding(
            key="__date__",
            spec=mlvlg.FieldSpec(
                name="Date",
                units="s",
                category="Time",
                field_type=mlvlg.MLG_U32,
                display_style=mlvlg.MLG_DATE,
                scale=1.0,
                transform=0.0,
                digits=0,
            ),
            source_kind="date",
        ),
        FieldBinding(
            key="__elapsed__",
            spec=mlvlg.FieldSpec(
                name="Elapsed",
                units="s",
                category="Time",
                field_type=mlvlg.MLG_F32,
                display_style=mlvlg.MLG_FLOAT,
                scale=1.0,
                transform=0.0,
                digits=3,
            ),
            source_kind="elapsed",
        ),
    ]

    for item in channels or ():
        binding = _coerce_binding(
            item,
            source_kind="model",
            used_keys=used_keys,
            used_names=used_names,
            allowed_watch=allowed_watch,
        )
        if binding is not None:
            bindings.append(binding)

    for item in external_channels or ():
        binding = _coerce_binding(
            item,
            source_kind="external",
            used_keys=used_keys,
            used_names=used_names,
            allowed_watch=allowed_watch,
        )
        if binding is not None:
            bindings.append(binding)

    for item in protocol_channels or ():
        binding = _coerce_binding(
            item,
            source_kind="protocol",
            used_keys=used_keys,
            used_names=used_names,
            allowed_watch=allowed_watch,
        )
        if binding is not None:
            bindings.append(binding)

    return tuple(bindings)


def _coerce_finite_float(raw: object) -> float:
    if raw is None or isinstance(raw, bool):
        return math.nan
    if isinstance(raw, (int, float)):
        numeric = float(raw)
    elif isinstance(raw, (str, SupportsFloat)):
        try:
            numeric = float(raw)
        except (TypeError, ValueError):
            return math.nan
    else:
        return math.nan
    return numeric if math.isfinite(numeric) else math.nan


def capture_row_values(
    bindings: Sequence[FieldBinding],
    start_epoch: float,
    model: object,
    elapsed: float,
) -> tuple[int | float, ...]:
    """Capture one MLVLG data row from ``model`` according to ``bindings``."""
    elapsed_f = max(0.0, float(elapsed))
    epoch_u32 = max(0, min(0xFFFFFFFF, int(float(start_epoch) + elapsed_f)))
    if isinstance(model, Mapping):
        getter: Callable[[str], object] = model.get
    else:
        val_fn = getattr(model, "value", None)
        if callable(val_fn):
            getter = val_fn
        else:
            raw_values = getattr(model, "values", None)
            getter = raw_values.get if isinstance(raw_values, Mapping) else lambda _k: None
    row: list[int | float] = []
    for binding in bindings:
        if binding.source_kind == "date":
            row.append(epoch_u32)
        elif binding.source_kind == "elapsed":
            row.append(elapsed_f)
        elif binding.spec.field_type == mlvlg.MLG_F32:
            row.append(_coerce_finite_float(getter(binding.key)))
        else:
            val = _coerce_finite_float(getter(binding.key))
            row.append(round(val) if math.isfinite(val) else 0)
    return tuple(row)


class TelemetryMlgRecorder:
    """Atomic, gap-bridged MLVLG v2 recorder backed by ``nulz.formats.mlvlg``."""

    def __init__(  # noqa: PLR0913
        self,
        output: Path | str,
        start_epoch: float | None = None,
        *,
        force: bool = False,
        channels: Iterable[object] = (),
        external_channels: Iterable[object] = (),
        protocol_channels: Iterable[object] = (),
        active_watch_keys: Iterable[str] | None = None,
        bindings: Sequence[FieldBinding] | None = None,
        sync_interval: int = SYNC_RECORD_INTERVAL,
        fsync_interval_s: float | None = DEFAULT_FSYNC_INTERVAL_S,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.output = Path(output)
        self.start_epoch = time.time() if start_epoch is None else float(start_epoch)
        self.force = bool(force)
        self.sync_interval = max(1, int(sync_interval))
        self.fsync_interval_s: float | None = (
            None if fsync_interval_s is None else max(0.0, float(fsync_interval_s))
        )
        self._clock = clock
        self.bindings: tuple[FieldBinding, ...] = (
            tuple(bindings)
            if bindings is not None
            else build_bindings(
                channels,
                external_channels=external_channels,
                protocol_channels=protocol_channels,
                active_watch_keys=active_watch_keys,
            )
        )
        self.fields: tuple[mlvlg.FieldSpec, ...] = tuple(b.spec for b in self.bindings)
        self.event_records: int = 0
        self.bridge_records: int = 0
        self.marker_records: int = 0
        self.close_error: Exception | None = None
        self._closed: bool = False
        self._last_elapsed: float | None = None
        self._last_values: tuple[int | float, ...] | None = None
        self._since_sync: int = 0
        self._last_fsync_at: float = float(self._clock())

        if self.output.exists() and not self.force:
            raise FileExistsError(f"recording output already exists: {self.output}")
        self.output.parent.mkdir(parents=True, exist_ok=True)
        self.temp_path = self.output.with_name(f".{self.output.name}.{os.getpid()}.{id(self)}.part")
        self._stream = self.temp_path.open("wb")
        try:
            start_ts = max(0, min(0xFFFFFFFF, int(self.start_epoch)))
            self._writer = mlvlg.StreamWriter(self._stream, self.fields, start_ts)
            self._writer.flush()
            with contextlib.suppress(OSError):
                save_channels_sidecar(self.temp_path, self.bindings)
        except Exception:
            self._stream.close()
            self._unlink_quiet(self.temp_path)
            _remove_channels_sidecar_if_regular(self.temp_path)
            raise

    @staticmethod
    def _unlink_quiet(path: Path) -> None:
        with contextlib.suppress(OSError):
            path.unlink(missing_ok=True)

    def _sync_stream(self) -> None:
        self._writer.flush()
        with contextlib.suppress(OSError):
            os.fsync(self._stream.fileno())
        self._since_sync = 0
        self._last_fsync_at = float(self._clock())

    def _after_record_written(self) -> None:
        self._since_sync += 1
        need_flush = self._since_sync >= self.sync_interval
        need_fsync = False
        now: float | None = None
        if self.fsync_interval_s is not None:
            if self.fsync_interval_s <= 0.0:
                need_fsync = need_flush
            else:
                now = float(self._clock())
                if (now - self._last_fsync_at) >= self.fsync_interval_s:
                    need_fsync = True
        if need_flush or need_fsync:
            self._writer.flush()
            self._since_sync = 0
        if need_fsync:
            with contextlib.suppress(OSError):
                os.fsync(self._stream.fileno())
            self._last_fsync_at = float(self._clock()) if now is None else now

    def _maybe_bridge_gap(self, elapsed: float) -> None:
        if self._last_elapsed is None or self._last_values is None:
            return
        gap = elapsed - self._last_elapsed
        if gap <= MAX_GAP_SECONDS:
            return
        cursor = self._last_elapsed + MAX_GAP_SECONDS
        while cursor < elapsed:
            bridged = list(self._last_values)
            for idx, binding in enumerate(self.bindings):
                if binding.source_kind == "date":
                    bridged[idx] = max(0, min(0xFFFFFFFF, int(self.start_epoch + cursor)))
                elif binding.source_kind == "elapsed":
                    bridged[idx] = cursor
            self._writer.write(bridged, cursor)
            self.bridge_records += 1
            self._after_record_written()
            cursor += MAX_GAP_SECONDS

    def append_values(
        self,
        values: Sequence[int | float],
        elapsed: float,
    ) -> None:
        """Write one pre-captured row tuple at ``elapsed`` seconds."""
        if self._closed:
            raise ValueError("recorder is already closed")
        elapsed_f = max(0.0, float(elapsed))
        if self._last_elapsed is not None and elapsed_f < self._last_elapsed:
            elapsed_f = self._last_elapsed
        self._maybe_bridge_gap(elapsed_f)
        row_tuple = tuple(values)
        self._writer.write(row_tuple, elapsed_f)
        self.event_records += 1
        self._last_elapsed = elapsed_f
        self._last_values = row_tuple
        self._after_record_written()

    def append(self, model: object, elapsed: float) -> None:
        """Capture a row from ``model`` and append it at ``elapsed`` seconds."""
        row = capture_row_values(self.bindings, self.start_epoch, model, elapsed)
        self.append_values(row, elapsed)

    def append_marker(self, message: str, elapsed: float) -> None:
        """Write one MLVLG v2 type-1 marker block at ``elapsed`` seconds."""
        if self._closed:
            raise ValueError("recorder is already closed")
        elapsed_f = max(0.0, float(elapsed))
        if self._last_elapsed is not None and elapsed_f < self._last_elapsed:
            elapsed_f = self._last_elapsed
        self._writer.write_marker(str(message), elapsed_f)
        self.marker_records += 1
        self._last_elapsed = elapsed_f
        self._after_record_written()

    def close(self) -> RecordingSummary:
        """Finalize, validate, and atomically publish the MLG recording."""
        if self._closed:
            return RecordingSummary(
                output=self.output,
                event_records=self.event_records,
                bridge_records=self.bridge_records,
                marker_records=self.marker_records,
                output_existed=self.output.exists(),
            )
        self._closed = True
        try:
            self._sync_stream()
        finally:
            self._stream.close()

        if self.event_records == 0 and self.marker_records == 0:
            self._unlink_quiet(self.temp_path)
            _remove_channels_sidecar_if_regular(self.temp_path)
            return RecordingSummary(
                output=self.output,
                event_records=0,
                bridge_records=0,
                marker_records=0,
                output_existed=self.output.exists(),
            )

        mlvlg.validate_mlg(self.temp_path, require_data=self.event_records > 0)
        existed = self.output.exists()
        if existed and not self.force:
            raise FileExistsError(f"recording output already exists: {self.output}")
        self.temp_path.replace(self.output)
        with contextlib.suppress(OSError):
            save_channels_sidecar(self.output, self.bindings)
        _remove_channels_sidecar_if_regular(self.temp_path)
        return RecordingSummary(
            output=self.output,
            event_records=self.event_records,
            bridge_records=self.bridge_records,
            marker_records=self.marker_records,
            output_existed=existed,
        )

    def abort(self) -> Path | None:
        """Abort recording safely; retain the partial ``.part`` file if data was written."""
        if not self._closed:
            self._closed = True
            try:
                self._writer.flush()
            except Exception as error:  # noqa: BLE001
                self.close_error = error
            try:
                self._stream.close()
            except Exception as error:  # noqa: BLE001
                if self.close_error is None:
                    self.close_error = error
        if self.event_records > 0 and self.temp_path.exists():
            with contextlib.suppress(OSError):
                save_channels_sidecar(self.temp_path, self.bindings)
            return self.temp_path
        self._unlink_quiet(self.temp_path)
        _remove_channels_sidecar_if_regular(self.temp_path)
        return None


def channels_sidecar_path(path: Path | str) -> Path:
    """Return the companion ``<stem>.channels.json`` path for an MLG recording."""
    return Path(path).with_suffix(".channels.json")


def build_channel_name_map(bindings: Sequence[FieldBinding]) -> dict[str, str]:
    """Return ``{mlg_field_name: canonical_key}`` for fields truncated or deduplicated in MLVLG."""
    return {
        b.spec.name: b.key
        for b in bindings
        if b.source_kind not in ("date", "elapsed") and b.spec.name != b.key
    }


def _remove_channels_sidecar_if_regular(path: Path | str) -> None:
    sidecar = channels_sidecar_path(path)
    if not sidecar.is_symlink():
        with contextlib.suppress(OSError):
            sidecar.unlink(missing_ok=True)


def _write_channels_sidecar_map(
    sidecar: Path,
    name_map: Mapping[str, str],
) -> Path:
    sidecar.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "version": CHANNELS_SIDECAR_VERSION,
        "channels": dict(name_map),
    }
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{sidecar.name}.",
        suffix=".tmp",
        dir=sidecar.parent,
    )
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            json.dump(payload, fh, indent=2, sort_keys=True)
            fh.write("\n")
            fh.flush()
            with contextlib.suppress(OSError):
                os.fsync(fh.fileno())
        tmp_path.replace(sidecar)
    except BaseException:
        with contextlib.suppress(OSError):
            tmp_path.unlink(missing_ok=True)
        raise
    return sidecar


def save_channels_sidecar(
    path: Path | str,
    bindings: Sequence[FieldBinding],
) -> Path | None:
    """Atomically save ``<stem>.channels.json`` when any MLVLG field name differs from its key."""
    name_map = build_channel_name_map(bindings)
    if not name_map:
        _remove_channels_sidecar_if_regular(path)
        return None
    return _write_channels_sidecar_map(channels_sidecar_path(path), name_map)


def load_channels_sidecar(path: Path | str) -> dict[str, str]:
    """Load optional ``<stem>.channels.json`` mapping ``mlg_field_name -> canonical_key``."""
    sidecar = channels_sidecar_path(path)
    if sidecar.is_symlink() or not sidecar.is_file():
        return {}
    try:
        raw = json.loads(sidecar.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, ValueError):
        return {}
    if not isinstance(raw, Mapping):
        return {}
    raw_map = raw.get("channels")
    if not isinstance(raw_map, Mapping):
        return {}
    return {
        str(k).strip(): str(v).strip()
        for k, v in raw_map.items()
        if isinstance(k, str) and isinstance(v, str) and k.strip() and v.strip()
    }


def sync_channels_sidecar(
    source: Path | str,
    destination: Path | str,
) -> Path | None:
    """Copy ``<stem>.channels.json`` from ``source`` to ``destination`` or remove stale sidecar."""
    src_path = Path(source)
    dst_path = Path(destination)
    if src_path.resolve() == dst_path.resolve():
        sidecar = channels_sidecar_path(dst_path)
        return sidecar if load_channels_sidecar(dst_path) else None
    src_map = load_channels_sidecar(src_path)
    if src_map:
        return _write_channels_sidecar_map(channels_sidecar_path(dst_path), src_map)
    _remove_channels_sidecar_if_regular(dst_path)
    return None


def recover_recording(
    source: Path | str,
    output: Path | str,
    *,
    force: bool = False,
) -> RecoverySummary:
    """Recover the valid MLVLG v2 prefix from an interrupted recording."""
    src_path = Path(source)
    dst_path = Path(output)
    if not src_path.exists():
        raise FileNotFoundError(f"recording source not found: {src_path}")
    if src_path.resolve() == dst_path.resolve():
        raise ValueError("recovery output must be distinct from the source file")
    if dst_path.exists() and not force:
        raise FileExistsError(f"recovery output already exists: {dst_path}")

    prefix = mlvlg.scan_mlg_prefix(src_path, require_data=True)
    total_size = src_path.stat().st_size
    discarded = max(0, total_size - prefix.valid_bytes)

    dst_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = dst_path.with_name(f".{dst_path.name}.{os.getpid()}.recover.tmp")
    try:
        remaining = prefix.valid_bytes
        with src_path.open("rb") as src_fh, tmp_path.open("wb") as dst_fh:
            while remaining > 0:
                chunk = src_fh.read(min(65536, remaining))
                if not chunk:
                    break
                dst_fh.write(chunk)
                remaining -= len(chunk)
            dst_fh.flush()
            with contextlib.suppress(OSError):
                os.fsync(dst_fh.fileno())
        validated = mlvlg.validate_mlg(tmp_path, require_data=True)
        tmp_path.replace(dst_path)
    except Exception:
        with contextlib.suppress(OSError):
            tmp_path.unlink(missing_ok=True)
        raise

    with contextlib.suppress(OSError):
        sync_channels_sidecar(src_path, dst_path)

    return RecoverySummary(
        source=src_path,
        output=dst_path,
        data_records=validated.data_records,
        marker_records=validated.marker_records,
        valid_bytes=prefix.valid_bytes,
        discarded_bytes=discarded,
        tail_error=prefix.tail_error,
    )


__all__ = [
    "CHANNELS_SIDECAR_VERSION",
    "DEFAULT_FSYNC_INTERVAL_S",
    "MAX_GAP_SECONDS",
    "SYNC_RECORD_INTERVAL",
    "FieldBinding",
    "RecordingSummary",
    "RecoverySummary",
    "TelemetryMlgRecorder",
    "build_bindings",
    "build_channel_name_map",
    "capture_row_values",
    "channels_sidecar_path",
    "current_channel_name",
    "load_channels_sidecar",
    "recover_recording",
    "save_channels_sidecar",
    "sync_channels_sidecar",
]
