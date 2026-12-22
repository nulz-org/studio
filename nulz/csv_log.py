"""CSV log format provider: live CSV recording, RomRaider CSV import, and excerpting.

Implements the toolkit-free ``LogFormatProvider`` plugin contract along with
``CsvLogProvider``, ``CsvLogRecorder``, and RomRaider Logger CSV column mapping
onto ``ChannelCatalog`` + ``units`` so native and RomRaider ``.csv`` logs load
into seekable replay, plots, loop excerpts, Road Dyno, and ``RomLiveTracker``
map overlays.
"""

from __future__ import annotations

import contextlib
import csv
import math
import os
import tempfile
import threading
from abc import ABC, abstractmethod
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, Protocol, TextIO

from nulz import units as dashboard_units
from nulz._csv_log_parser import (
    _CSV_UNIT_SYNONYMS,
    _HEADER_UNIT_RE,
    _SLUG_RE,
    _TIME_COLUMN_NAMES,
    MAX_CSV_FILE_BYTES,
    ROMRAIDER_CSV_ALIASES,
    SUPPORTED_CSV_DELIMITERS,
    CsvColumnMapping,
    LogFormatError,
    ParsedCsvLog,
    ProgressReporter,
    _detect_time_column,
    _parse_csv_float,
    _slugify,
    _split_trailing_parens,
    _units_compatible,
    detect_csv_delimiter,
    map_csv_columns_to_catalog,
    normalize_csv_unit,
    parse_csv_header_column,
    parse_csv_log,
)
from nulz.protocols.base import ProtocolParameter

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

    from nulz import channels as dashboard_channels
    from nulz.replay import Timeline


class _NumericModel(Protocol):
    def numeric_values(self) -> Mapping[str, float]: ...


@dataclass(frozen=True)
class CsvRecordingSummary:
    """Summary returned when a ``CsvLogRecorder`` finishes and publishes its file."""

    output: Path
    records: int
    columns: int
    duration_s: float
    delimiter: str
    unit_system: str


def _resolve_recorder_columns(
    projected: dashboard_channels.ChannelCatalog | None,
    channels: Sequence[str] | None,
) -> tuple[list[str], list[tuple[str, str, int, dashboard_units.UnitConversion | None]]]:
    keys: list[str] = []
    if channels is not None and channels:
        keys = [str(k).strip() for k in channels if str(k).strip()]
    elif projected is not None:
        keys = [spec.key for spec in projected if spec.numeric]

    columns: list[tuple[str, str, int, dashboard_units.UnitConversion | None]] = []
    headers = ["time_s"]
    used_headers = {"time_s"}
    for key in keys:
        spec = projected.get(key) if projected is not None else None
        if spec is not None:
            base_u = spec.base_unit or spec.unit
            disp_u = spec.unit
            conv = (
                dashboard_units.conversion_between(base_u, disp_u)
                if (base_u and disp_u and base_u != disp_u)
                else None
            )
            digits = spec.digits
            hdr = f"{spec.label} ({disp_u})" if disp_u else spec.label
        else:
            conv = None
            digits = 3
            hdr = key
        if hdr in used_headers:
            hdr = f"{key} ({spec.unit})" if (spec is not None and spec.unit) else key
        if hdr in used_headers:
            hdr = f"{hdr}_{len(headers)}"
        used_headers.add(hdr)
        headers.append(hdr)
        columns.append((key, hdr, digits, conv))
    return headers, columns


class CsvLogRecorder:
    """Thread-safe streaming CSV log writer with atomic publish on close."""

    def __init__(  # noqa: PLR0913
        self,
        output: Path | str,
        *,
        catalog: dashboard_channels.ChannelCatalog | None = None,
        channels: Sequence[str] | None = None,
        delimiter: str = ",",
        unit_system: str = dashboard_units.DEFAULT_UNIT_SYSTEM,
        channel_units: Mapping[str, str] | None = None,
        force: bool = False,
        flush_every: int = 50,
    ) -> None:
        if delimiter not in SUPPORTED_CSV_DELIMITERS:
            raise ValueError(
                f"unsupported CSV delimiter {delimiter!r}; "
                f"expected one of {SUPPORTED_CSV_DELIMITERS}"
            )
        self.output = Path(output)
        self.delimiter = delimiter
        self.unit_system = dashboard_units.normalize_unit_system(unit_system)
        self.channel_units = dict(channel_units or {})
        self.force = bool(force)
        self._flush_every = max(1, int(flush_every))
        self._lock = threading.RLock()
        self._closed = False
        self._records = 0
        self._last_elapsed = 0.0
        self.close_error: Exception | None = None

        if self.output.exists() and not self.force:
            raise FileExistsError(f"CSV recording already exists: {self.output}")

        projected = (
            catalog.with_unit_preferences(self.unit_system, self.channel_units)
            if catalog is not None
            else None
        )
        headers, self._columns = _resolve_recorder_columns(projected, channels)
        self._markers: list[tuple[float, str]] = []
        self.output.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(
            prefix=f".{self.output.name}.",
            suffix=".tmp",
            dir=self.output.parent,
        )
        self._tmp_path = Path(tmp_name)
        fh: TextIO | None = None
        try:
            fh = os.fdopen(fd, "w", encoding="utf-8", newline="")
            self._fh: TextIO = fh
            self._writer = csv.writer(fh, delimiter=self.delimiter, lineterminator="\n")
            self._writer.writerow(headers)
            fh.flush()
        except Exception:
            if fh is not None:
                with contextlib.suppress(OSError):
                    fh.close()
            else:
                with contextlib.suppress(OSError):
                    os.close(fd)
            with contextlib.suppress(OSError):
                self._tmp_path.unlink(missing_ok=True)
            raise

    @property
    def is_open(self) -> bool:
        return not self._closed

    @property
    def records(self) -> int:
        return self._records

    def write_row(self, elapsed_s: float, values: Mapping[str, float | None]) -> None:
        """Append one decoded telemetry snapshot row in the configured display units."""
        with self._lock:
            if self._closed:
                raise LogFormatError("cannot write to a closed CsvLogRecorder")
            t_val = (
                max(self._last_elapsed, float(elapsed_s))
                if math.isfinite(elapsed_s)
                else self._last_elapsed
            )
            self._last_elapsed = t_val
            row = [f"{t_val:.4f}"]
            for key, _hdr, digits, conv in self._columns:
                raw = values.get(key)
                if raw is None or isinstance(raw, bool) or not math.isfinite(float(raw)):
                    row.append("")
                    continue
                val = float(raw)
                if conv is not None:
                    val = conv.apply(val)
                row.append(f"{val:.0f}" if digits <= 0 else f"{val:.{digits}f}")
            self._writer.writerow(row)
            self._records += 1
            if (self._records % self._flush_every) == 0:
                self._fh.flush()

    def append(self, model: _NumericModel, elapsed: float) -> None:
        """Controller-compatible hook: append one snapshot from ``DashboardModel``."""
        self.write_row(elapsed, model.numeric_values())

    def append_marker(self, label: str, elapsed: float) -> None:
        """Record a manual marker timestamp to be saved in the companion sidecar."""
        with self._lock:
            if self._closed:
                raise LogFormatError("cannot append marker to a closed CsvLogRecorder")
            t_val = max(0.0, float(elapsed)) if math.isfinite(elapsed) else self._last_elapsed
            self._markers.append((t_val, str(label or "").strip() or "Marker"))

    @property
    def markers(self) -> tuple[tuple[float, str], ...]:
        with self._lock:
            return tuple(self._markers)

    def _publish_tmp_file(self) -> None:
        if self.force:
            self._tmp_path.replace(self.output)
            return
        try:
            os.link(self._tmp_path, self.output)
            self._tmp_path.unlink(missing_ok=True)
        except FileExistsError:
            raise
        except OSError as exc:
            # Filesystems without hardlink support (FAT32/exFAT/SMB): fall back safely.
            if self.output.exists():
                raise FileExistsError(f"CSV recording already exists: {self.output}") from exc
            self._tmp_path.replace(self.output)

    def _summary(
        self, *, records: int | None = None, duration_s: float | None = None
    ) -> CsvRecordingSummary:
        return CsvRecordingSummary(
            output=self.output,
            records=self._records if records is None else records,
            columns=len(self._columns),
            duration_s=self._last_elapsed if duration_s is None else duration_s,
            delimiter=self.delimiter,
            unit_system=self.unit_system,
        )

    def close(self) -> CsvRecordingSummary:
        """Flush, fsync, and atomically publish the CSV file (discards 0-row captures)."""
        with self._lock:
            if self._closed:
                return self._summary()
            self._closed = True
            try:
                self._fh.flush()
                os.fsync(self._fh.fileno())
            except Exception as exc:
                self.close_error = exc
                with contextlib.suppress(OSError):
                    self._fh.close()
                with contextlib.suppress(OSError):
                    self._tmp_path.unlink(missing_ok=True)
                raise
            self._fh.close()
            if self._records == 0:
                with contextlib.suppress(OSError):
                    self._tmp_path.unlink(missing_ok=True)
                return self._summary(records=0, duration_s=0.0)
            self._publish_tmp_file()
            return self._summary()

    def abort(self) -> Path | None:
        """Discard the unfinished temporary CSV file without publishing."""
        with self._lock:
            if self._closed:
                return None
            self._closed = True
            try:
                self._fh.close()
            except OSError as exc:
                self.close_error = exc
            with contextlib.suppress(OSError):
                self._tmp_path.unlink(missing_ok=True)
            return None


class LogFormatProvider(ABC):
    """Plugin interface for registering log recording/replay/excerpt formats."""

    format_id: str = ""
    display_name: str = ""
    extensions: tuple[str, ...] = ()
    supports_record: bool = False
    supports_replay: bool = False
    supports_excerpt: bool = False

    def matches_path(self, path: Path | str) -> bool:
        suffix = Path(path).suffix.lower()
        return suffix in self.extensions

    @abstractmethod
    def load_timeline(
        self,
        path: Path | str,
        *,
        catalog: dashboard_channels.ChannelCatalog | None = None,
        can_decoders: Any = None,  # noqa: ANN401
        rule_registry: Any = None,  # noqa: ANN401
        progress: Any = None,  # noqa: ANN401
    ) -> Timeline:
        """Load ``path`` into a seekable ``Timeline``."""


class CsvLogProvider(LogFormatProvider):
    """LogFormatProvider for native dashboard and RomRaider Logger CSV files."""

    format_id = "csv"
    display_name = "CSV Telemetry / RomRaider Logger CSV"
    extensions = (".csv", ".tsv")
    supports_record = True
    supports_replay = True
    supports_excerpt = True

    def create_recorder(  # noqa: PLR0913
        self,
        output: Path | str,
        *,
        catalog: dashboard_channels.ChannelCatalog | None = None,
        channels: Sequence[str] | None = None,
        delimiter: str = ",",
        unit_system: str = dashboard_units.DEFAULT_UNIT_SYSTEM,
        channel_units: Mapping[str, str] | None = None,
        force: bool = False,
    ) -> CsvLogRecorder:
        return CsvLogRecorder(
            output,
            catalog=catalog,
            channels=channels,
            delimiter=delimiter,
            unit_system=unit_system,
            channel_units=channel_units,
            force=force,
        )

    def parse(
        self,
        path: Path | str,
        *,
        catalog: dashboard_channels.ChannelCatalog | None = None,
        delimiter: str | None = None,
        progress: ProgressReporter | None = None,
        progress_range: tuple[float, float] = (0.0, 1.0),
    ) -> ParsedCsvLog:
        return parse_csv_log(
            path,
            catalog=catalog,
            delimiter=delimiter,
            progress=progress,
            progress_range=progress_range,
        )

    def load_timeline(
        self,
        path: Path | str,
        *,
        catalog: dashboard_channels.ChannelCatalog | None = None,
        can_decoders: Any = None,  # noqa: ANN401
        rule_registry: Any = None,  # noqa: ANN401
        progress: Any = None,  # noqa: ANN401
    ) -> Timeline:
        from nulz import replay as dashboard_replay  # noqa: PLC0415

        return dashboard_replay.load_timeline(
            path,
            catalog=catalog,
            can_decoders=can_decoders,
            rule_registry=rule_registry,
            progress=progress,
        )


class LogFormatRegistry:
    """Registry of ``LogFormatProvider`` plugins keyed by format_id and suffix."""

    def __init__(self) -> None:
        self._providers: dict[str, LogFormatProvider] = {}

    def register(self, provider: LogFormatProvider) -> None:
        fid = provider.format_id.strip().lower()
        if not fid:
            raise ValueError("LogFormatProvider.format_id cannot be empty")
        self._providers[fid] = provider

    def unregister(self, format_id: str) -> None:
        self._providers.pop(format_id.strip().lower(), None)

    def get(self, format_id: str) -> LogFormatProvider:
        key = format_id.strip().lower()
        if key not in self._providers:
            raise KeyError(f"unknown log format provider {format_id!r}")
        return self._providers[key]

    def for_path(self, path: Path | str) -> LogFormatProvider | None:
        p = Path(path)
        for prov in self._providers.values():
            if prov.matches_path(p):
                return prov
        return None

    def all(self) -> tuple[LogFormatProvider, ...]:
        return tuple(self._providers.values())

    def replay_extensions(self) -> tuple[str, ...]:
        exts: list[str] = []
        for prov in self._providers.values():
            if prov.supports_replay:
                for ext in prov.extensions:
                    if ext not in exts:
                        exts.append(ext)
        return tuple(exts)


def default_log_format_registry() -> LogFormatRegistry:
    from nulz.formats.providers import builtin_log_format_providers  # noqa: PLC0415

    reg = LogFormatRegistry()
    for provider in builtin_log_format_providers():
        reg.register(provider)
    return reg


__all__ = [
    "MAX_CSV_FILE_BYTES",
    "ROMRAIDER_CSV_ALIASES",
    "SUPPORTED_CSV_DELIMITERS",
    "_CSV_UNIT_SYNONYMS",
    "_HEADER_UNIT_RE",
    "_SLUG_RE",
    "_TIME_COLUMN_NAMES",
    "CsvColumnMapping",
    "CsvLogProvider",
    "CsvLogRecorder",
    "CsvRecordingSummary",
    "LogFormatError",
    "LogFormatProvider",
    "LogFormatRegistry",
    "ParsedCsvLog",
    "ProgressReporter",
    "ProtocolParameter",
    "_detect_time_column",
    "_parse_csv_float",
    "_slugify",
    "_split_trailing_parens",
    "_units_compatible",
    "default_log_format_registry",
    "detect_csv_delimiter",
    "map_csv_columns_to_catalog",
    "normalize_csv_unit",
    "parse_csv_header_column",
    "parse_csv_log",
]
