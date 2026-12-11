"""CSV log format provider: live CSV recording, RomRaider CSV import, and excerpting.

Implements the toolkit-free ``LogFormatProvider`` plugin contract along with
``CsvLogProvider``, ``CsvLogRecorder``, and RomRaider Logger CSV column mapping
onto ``ChannelCatalog`` + ``units`` so native and RomRaider ``.csv`` logs load
into seekable replay, plots, loop excerpts, Road Dyno, and ``RomLiveTracker``
map overlays.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from array import array
import csv
from dataclasses import dataclass, field
import math
import os
from pathlib import Path
import re
import tempfile
import threading
from typing import Any, Iterable, Mapping, Sequence

from tools.can_dashboard import channels as dashboard_channels
from tools.can_dashboard import recording
from tools.can_dashboard import units as dashboard_units
from tools.can_dashboard.protocols.base import ProtocolParameter


SUPPORTED_CSV_DELIMITERS: tuple[str, ...] = (",", ";", "\t")
MAX_CSV_FILE_BYTES = 256 * 1024 * 1024  # 256 MiB safety cap

_HEADER_UNIT_RE = re.compile(r"^(?P<name>.+?)\s*\((?P<unit>[^()]+)\)\s*$")
_SLUG_RE = re.compile(r"[^a-z0-9]+")

# Time column header patterns (lowercased base name -> scale to seconds).
_TIME_COLUMN_NAMES: dict[str, float] = {
    "time": 1.0,
    "time_s": 1.0,
    "time_sec": 1.0,
    "time_seconds": 1.0,
    "elapsed": 1.0,
    "elapsed_s": 1.0,
    "timestamp": 1.0,
    "time_ms": 0.001,
    "time_msec": 0.001,
    "elapsed_ms": 0.001,
    "timestamp_ms": 0.001,
}

# RomRaider Logger & common OBD/SSM CSV column aliases -> (preferred catalog keys, logparam).
ROMRAIDER_CSV_ALIASES: dict[str, tuple[tuple[str, ...], str | None]] = {
    "engine speed": (("rpm", "stock_rpm", "obd:rpm"), "P8"),
    "rpm": (("rpm", "stock_rpm", "obd:rpm"), "P8"),
    "engine coolant temperature": (("coolant", "coolant_551_c", "obd:ect"), "P2"),
    "coolant temperature": (("coolant", "coolant_551_c", "obd:ect"), "P2"),
    "coolant temp": (("coolant", "coolant_551_c", "obd:ect"), "P2"),
    "intake air temperature": (("iat", "intake_air_temp_c", "obd:iat"), "P11"),
    "intake air temp": (("iat", "intake_air_temp_c", "obd:iat"), "P11"),
    "vehicle speed": (("vehicle_speed_kmh", "vss", "obd:vss"), "P9"),
    "speed": (("vehicle_speed_kmh", "vss", "obd:vss"), "P9"),
    "mass airflow": (("maf", "maf_gs", "obd:maf"), "P12"),
    "mass air flow": (("maf", "maf_gs", "obd:maf"), "P12"),
    "maf": (("maf", "maf_gs", "obd:maf"), "P12"),
    "ignition total timing": (("ignition_timing", "timing_deg", "obd:timing"), "P10"),
    "ignition base timing": (("ignition_timing", "timing_deg", "obd:timing"), "P10"),
    "ignition timing": (("ignition_timing", "timing_deg", "obd:timing"), "P10"),
    "ignition timing advance": (("ignition_timing", "timing_deg", "obd:timing"), "P10"),
    "throttle opening angle": (("absolute_throttle", "tps", "throttle_pct", "obd:tps"), "P13"),
    "throttle position": (("absolute_throttle", "tps", "throttle_pct", "obd:tps"), "P13"),
    "accelerator pedal angle": (("accel_pedal_pct", "pedal_pct"), None),
    "engine load": (("calculated_load", "engine_load", "obd:calc_load"), "P1"),
    "engine load (calculated)": (("calculated_load", "engine_load", "obd:calc_load"), "P1"),
    "engine load (4-byte)": (("calculated_load", "engine_load", "obd:calc_load"), "P1"),
    "calculated engine load": (("calculated_load", "engine_load", "obd:calc_load"), "P1"),
    "manifold absolute pressure": (("map_kpa", "obd:map"), "P7"),
    "manifold relative pressure": (("boost_kpa", "manifold_rel_pressure"), "P25"),
    "manifold relative sea level pressure": (("boost_kpa", "manifold_rel_pressure"), "P25"),
    "a/f correction #1": (("stft_b1", "obd:stft_b1"), "P3"),
    "a/f learning #1": (("ltft_b1", "obd:ltft_b1"), "P4"),
    "short term fuel trim": (("stft_b1", "obd:stft_b1"), "P3"),
    "short term fuel trim b1": (("stft_b1", "obd:stft_b1"), "P3"),
    "long term fuel trim": (("ltft_b1", "obd:ltft_b1"), "P4"),
    "long term fuel trim b1": (("ltft_b1", "obd:ltft_b1"), "P4"),
    "short term fuel trim b2": (("stft_b2", "obd:stft_b2"), "P5"),
    "long term fuel trim b2": (("ltft_b2", "obd:ltft_b2"), "P6"),
    "a/f sensor #1": (("afr_b1", "wideband_afr"), "P58"),
    "battery voltage": (("battery_v", "battery_voltage", "obd:control_voltage"), "P17"),
    "knock sum": (("knock_sum", "knock_count"), None),
    "fine learning knock correction": (("flkc", "knock_timing_state"), None),
    "feedback knock correction": (("fbkc", "knock_timing_state"), None),
    "gear": (("tcm_gear", "gear_raw"), None),
    "gear (calculated)": (("tcm_gear", "gear_raw"), None),
}

# RomRaider shorthand unit spellings -> canonical units.py strings.
_CSV_UNIT_SYNONYMS: dict[str, str] = {
    "c": "degC",
    "deg c": "degC",
    "degc": "degC",
    "\u00b0c": "degC",
    "f": "degF",
    "deg f": "degF",
    "degf": "degF",
    "\u00b0f": "degF",
    "kph": "km/h",
    "km/h": "km/h",
    "kmh": "km/h",
    "mph": "mph",
    "rpm": "RPM",
    "degrees": "deg",
    "deg": "deg",
    "g/s": "g/s",
    "gm/s": "g/s",
    "lb/min": "lb/min",
    "psi": "psi",
    "psi(abs)": "psi",
    "psi relative": "psig",
    "psi relative sea level": "psig",
    "psi(g)": "psig",
    "psig": "psig",
    "kpa": "kPa",
    "kpa(abs)": "kPa",
    "kpa relative": "kPa(g)",
    "kpa(g)": "kPa(g)",
    "bar": "bar",
    "bar(abs)": "bar",
    "bar relative": "bar(g)",
    "bar(g)": "bar(g)",
    "v": "V",
    "volts": "V",
    "ms": "ms",
    "msec": "ms",
    "s": "s",
    "sec": "s",
    "%": "%",
    "afr": "AFR",
    "lambda": "lambda",
    "g/rev": "g/rev",
    "nm": "Nm",
    "lb-ft": "lb-ft",
    "hp": "hp",
    "kw": "kW",
}


class LogFormatError(ValueError):
    """Raised when a log file cannot be parsed or recorded by a LogFormatProvider."""


@dataclass(frozen=True)
class CsvColumnMapping:
    """Resolved mapping from one CSV column index onto a dashboard channel."""

    col_index: int
    raw_header: str
    base_name: str
    source_unit: str
    channel_key: str
    target_unit: str
    logparam: str | None = None
    is_synthetic_csv_channel: bool = False
    digits: int = 2
    scale_conv: dashboard_units.UnitConversion | None = None


@dataclass(frozen=True)
class ParsedCsvLog:
    """Decoded numeric columns and metadata of a native or RomRaider CSV log."""

    path: Path
    delimiter: str
    time_header: str
    times: array
    columns: dict[str, array]
    mappings: tuple[CsvColumnMapping, ...]
    channel_defs: tuple[ProtocolParameter, ...]
    logparam_to_key: dict[str, str] = field(default_factory=dict)
    skipped_rows: int = 0

    @property
    def row_count(self) -> int:
        return len(self.times)

    @property
    def duration(self) -> float:
        return float(self.times[-1]) if self.times else 0.0


@dataclass(frozen=True)
class CsvRecordingSummary:
    """Summary returned when a ``CsvLogRecorder`` finishes and publishes its file."""

    output: Path
    records: int
    columns: int
    duration_s: float
    delimiter: str
    unit_system: str


def _slugify(text: str) -> str:
    slug = _SLUG_RE.sub("_", text.strip().lower()).strip("_")
    return slug or "col"


def normalize_csv_unit(unit_text: str) -> str:
    raw = (unit_text or "").strip()
    if not raw:
        return ""
    low = raw.lower()
    if low in _CSV_UNIT_SYNONYMS:
        return _CSV_UNIT_SYNONYMS[low]
    return dashboard_units.display_unit_label(raw)


def _split_trailing_parens(text: str) -> tuple[str, str] | None:
    """Split a balanced trailing ``(...)`` group, handling nested units like ``bar(g)``."""
    if not text.endswith(")"):
        return None
    depth = 0
    open_idx = -1
    for idx in range(len(text) - 1, -1, -1):
        ch = text[idx]
        if ch == ")":
            depth += 1
        elif ch == "(":
            depth -= 1
            if depth == 0:
                open_idx = idx
                break
    if open_idx <= 0 or depth != 0:
        return None
    base = text[:open_idx].strip()
    unit_raw = text[open_idx + 1 : -1].strip()
    if not base or not unit_raw:
        return None
    return base, unit_raw


def parse_csv_header_column(header: str) -> tuple[str, str]:
    """Split ``'Engine Coolant Temperature (F)'`` into ``('Engine Coolant Temperature', 'degF')``."""
    text = (header or "").strip()
    if not text:
        return "", ""
    split = _split_trailing_parens(text)
    if split is not None:
        base, unit_raw = split
        # Keep parenthetical qualifiers that are not units (e.g. "Engine Load (Calculated)", "Gear (Calculated)").
        if unit_raw.lower() in ("calculated", "4-byte", "2-byte", "1-byte", "raw", "estimated", "direct"):
            return text, ""
        return base, normalize_csv_unit(unit_raw)
    return text, ""


def _detect_time_column(headers: Sequence[str]) -> tuple[int, float] | None:
    for idx, raw in enumerate(headers):
        base, unit = parse_csv_header_column(raw)
        low_full = raw.strip().lower()
        low_base = base.strip().lower()
        unit_low = unit.strip().lower()
        if low_full in _TIME_COLUMN_NAMES:
            return idx, _TIME_COLUMN_NAMES[low_full]
        if low_base in _TIME_COLUMN_NAMES:
            scale = _TIME_COLUMN_NAMES[low_base]
            if unit_low in ("ms", "msec", "millisecond", "milliseconds"):
                scale = 0.001
            elif unit_low in ("s", "sec", "second", "seconds"):
                scale = 1.0
            return idx, scale
        if low_base.startswith("time") and unit_low in ("ms", "msec", "s", "sec"):
            return idx, (0.001 if unit_low in ("ms", "msec") else 1.0)
    return None


def detect_csv_delimiter(sample_line: str, *, next_line: str | None = None) -> str:
    """Detect ``,``, ``;``, or ``\\t`` from the header row (respecting CSV quotes)."""
    best_delim = ","
    best_score: tuple[int, int] = (0, 0)
    for delim in SUPPORTED_CSV_DELIMITERS:
        try:
            hdr_cols = next(csv.reader([sample_line], delimiter=delim), [])
        except csv.Error:
            hdr_cols = []
        n_hdr = len(hdr_cols)
        if n_hdr < 2:
            continue
        match_bonus = 0
        if next_line is not None:
            try:
                data_cols = next(csv.reader([next_line], delimiter=delim), [])
            except csv.Error:
                data_cols = []
            if len(data_cols) == n_hdr:
                match_bonus = 2
            elif len(data_cols) >= 2:
                match_bonus = 1
        score = (match_bonus, n_hdr)
        if score > best_score:
            best_score = score
            best_delim = delim
    return best_delim


def _units_compatible(src_unit: str, target_unit: str) -> bool:
    """Return True if ``src_unit`` can be mapped or converted into ``target_unit``."""
    if not src_unit or not target_unit:
        return True
    s_norm = dashboard_units.normalize_unit_key(src_unit) or src_unit.strip().lower()
    t_norm = dashboard_units.normalize_unit_key(target_unit) or target_unit.strip().lower()
    if s_norm == t_norm:
        return True
    return dashboard_units.conversion_between(src_unit, target_unit) is not None


def _parse_csv_float(cell: str, *, allow_comma_decimal: bool = False) -> float | None:
    try:
        val = float(cell)
    except ValueError:
        if allow_comma_decimal and cell.count(",") == 1 and "." not in cell:
            try:
                val = float(cell.replace(",", "."))
            except ValueError:
                return None
        else:
            return None
    return val if math.isfinite(val) else None


def map_csv_columns_to_catalog(
    headers: Sequence[str],
    *,
    time_col_index: int,
    catalog: dashboard_channels.ChannelCatalog | None = None,
) -> tuple[tuple[CsvColumnMapping, ...], tuple[ProtocolParameter, ...], dict[str, str]]:
    """Map CSV column headers onto ``ChannelCatalog`` keys and synthesize ``csv:*`` specs."""
    label_index: dict[str, str] = {}
    if catalog is not None:
        for spec in catalog:
            if not spec.numeric:
                continue
            clean_lbl = recording.current_channel_name(spec.label).lower()
            if clean_lbl and clean_lbl not in label_index:
                label_index[clean_lbl] = spec.key
            raw_lbl = spec.label.strip().lower()
            if raw_lbl and raw_lbl not in label_index:
                label_index[raw_lbl] = spec.key

    used_keys: set[str] = set()
    mappings: list[CsvColumnMapping] = []
    synth_defs: list[ProtocolParameter] = []
    logparam_to_key: dict[str, str] = {}

    for col_idx, raw_hdr in enumerate(headers):
        if col_idx == time_col_index:
            continue
        raw_text = (raw_hdr or "").strip()
        if not raw_text:
            continue
        base_name, src_unit = parse_csv_header_column(raw_text)
        base_low = base_name.strip().lower()
        clean_low = recording.current_channel_name(base_name).lower()
        raw_low = raw_text.lower()
        # Allow native stock headers exported as "<Label> (raw)" to round-trip to label_index.
        no_raw_low = (
            raw_text[:-5].strip().lower()
            if raw_low.endswith("(raw)")
            else ""
        )

        matched_key: str | None = None
        matched_lp: str | None = None

        if catalog is not None:
            def _accept_catalog_key(cand: str | None) -> str | None:
                if not cand:
                    return None
                c_spec = catalog.get(cand)
                if c_spec is None or not c_spec.numeric:
                    return None
                c_unit = c_spec.base_unit or c_spec.unit
                if not _units_compatible(src_unit, c_unit):
                    return None
                return cand

            # 1. Exact numeric channel key
            matched_key = _accept_catalog_key(raw_text) or _accept_catalog_key(base_name)
            # 2. Label match (including stripping trailing "(raw)" qualifier)
            if matched_key is None:
                for lbl_cand in (raw_low, clean_low, base_low, no_raw_low):
                    if lbl_cand and lbl_cand in label_index:
                        matched_key = _accept_catalog_key(label_index[lbl_cand])
                        if matched_key is not None:
                            break
            # 3. Direct logparam header (e.g. "P8" or "P2")
            if matched_key is None:
                lp_direct = catalog.resolve_logparam(base_name)
                if lp_direct is not None:
                    accepted = _accept_catalog_key(lp_direct)
                    if accepted is not None:
                        matched_key = accepted
                        matched_lp = base_name.strip().upper()

        # 4. Canonical RomRaider alias lookup
        alias = ROMRAIDER_CSV_ALIASES.get(base_low) or ROMRAIDER_CSV_ALIASES.get(raw_low)
        if alias is not None:
            cand_keys, alias_lp = alias
            unit_conflict = False
            if matched_key is None:
                if catalog is not None:
                    for ck in cand_keys:
                        c_spec = catalog.get(ck)
                        if c_spec is None:
                            continue
                        if c_spec.numeric and _units_compatible(
                            src_unit, c_spec.base_unit or c_spec.unit
                        ):
                            matched_key = ck
                            unit_conflict = False
                            break
                        unit_conflict = True
                    if matched_key is None and alias_lp is not None:
                        lp_resolved = catalog.resolve_logparam(alias_lp)
                        if lp_resolved is not None:
                            c_spec = catalog.get(lp_resolved)
                            if c_spec is not None and c_spec.numeric and _units_compatible(
                                src_unit, c_spec.base_unit or c_spec.unit
                            ):
                                matched_key = lp_resolved
                                unit_conflict = False
                            elif c_spec is not None:
                                unit_conflict = True
                if matched_key is None and not unit_conflict:
                    matched_key = cand_keys[0]
            if (
                matched_key is not None
                and not unit_conflict
                and matched_lp is None
                and alias_lp is not None
            ):
                matched_lp = alias_lp

        # Avoid duplicate target keys across two CSV columns.
        is_synth = False
        spec = catalog.get(matched_key) if (catalog is not None and matched_key is not None) else None
        if matched_key is None or matched_key in used_keys:
            if matched_key is not None and matched_key in used_keys:
                matched_lp = None
            slug = _slugify(base_name or raw_text)
            cand = f"csv:{slug}"
            suffix = 2
            while cand in used_keys:
                cand = f"csv:{slug}_{suffix}"
                suffix += 1
            matched_key = cand
            spec = None
            is_synth = True
        elif spec is None:
            # Known alias key (e.g. "rpm" or "vehicle_speed_kmh") when no catalog was provided.
            is_synth = True

        used_keys.add(matched_key)

        if spec is not None:
            target_unit = spec.base_unit or spec.unit
            digits = spec.digits
            if matched_lp is None and spec.logparam:
                matched_lp = spec.logparam
        else:
            target_unit = src_unit
            digits = 2
            if target_unit:
                pref_key = dashboard_units.normalize_unit_key(target_unit)
                if pref_key in ("rpm",):
                    digits = 0

        conv: dashboard_units.UnitConversion | None = None
        if src_unit and target_unit:
            conv = dashboard_units.conversion_between(src_unit, target_unit)

        if matched_lp and matched_lp not in logparam_to_key:
            logparam_to_key[matched_lp] = matched_key

        mapping = CsvColumnMapping(
            col_index=col_idx,
            raw_header=raw_text,
            base_name=base_name or raw_text,
            source_unit=src_unit,
            channel_key=matched_key,
            target_unit=target_unit,
            logparam=matched_lp,
            is_synthetic_csv_channel=is_synth,
            digits=digits,
            scale_conv=conv,
        )
        mappings.append(mapping)

        if is_synth:
            synth_defs.append(
                ProtocolParameter(
                    key=matched_key,
                    param_id=matched_key[4:] if matched_key.startswith("csv:") else matched_key,
                    label=mapping.base_name,
                    group="CSV Import",
                    unit=target_unit,
                    digits=digits,
                    numeric=True,
                    description=f"Imported CSV column {raw_text!r}",
                    logparam=matched_lp,
                )
            )

    return tuple(mappings), tuple(synth_defs), logparam_to_key


def parse_csv_log(
    path: Path | str,
    *,
    catalog: dashboard_channels.ChannelCatalog | None = None,
    delimiter: str | None = None,
    progress=None,
    progress_range: tuple[float, float] = (0.0, 1.0),
) -> ParsedCsvLog:
    """Parse a native dashboard or RomRaider Logger CSV file into compact numeric arrays."""
    file_path = Path(path)
    if not file_path.is_file():
        raise LogFormatError(f"{file_path} is not a file")
    file_size = file_path.stat().st_size
    if file_size <= 0:
        raise LogFormatError(f"{file_path.name} is empty")
    if file_size > MAX_CSV_FILE_BYTES:
        raise LogFormatError(
            f"{file_path.name} exceeds {MAX_CSV_FILE_BYTES // (1024 * 1024)} MiB CSV size limit"
        )

    p_lo, p_hi = progress_range
    p_span = p_hi - p_lo
    if progress is not None:
        progress.report("reading", p_lo, f"Reading CSV {file_path.name}...", force=True)

    # Read header row + first data line (UTF-8-SIG with CP1252 fallback for degree signs).
    text_encoding = "utf-8-sig"
    header_line = ""
    first_data_line: str | None = None
    for enc in ("utf-8-sig", "cp1252"):
        try:
            with file_path.open("r", encoding=enc, newline="") as handle:
                header_line = ""
                first_data_line = None
                for raw_line in handle:
                    stripped = raw_line.strip()
                    if not stripped or stripped.startswith("#"):
                        continue
                    if not header_line:
                        header_line = raw_line
                    else:
                        first_data_line = raw_line
                        break
                # Validate full file decodability under utf-8-sig before committing to it.
                if enc == "utf-8-sig":
                    for _ in handle:
                        pass
            text_encoding = enc
            break
        except UnicodeDecodeError:
            if enc == "cp1252":
                raise LogFormatError(f"{file_path.name} is not valid UTF-8 or CP1252 text")
            continue
    if not header_line:
        raise LogFormatError(f"{file_path.name} contains no CSV header row")

    eff_delim = (
        delimiter
        if delimiter in SUPPORTED_CSV_DELIMITERS
        else detect_csv_delimiter(header_line, next_line=first_data_line)
    )
    allow_comma_decimal = eff_delim in (";", "\t")

    times = array("d")
    columns: dict[str, array] = {}
    skipped_rows = 0
    first_raw_time: float | None = None
    last_time = -math.inf

    with file_path.open("r", encoding=text_encoding, newline="") as handle:
        reader = csv.reader(handle, delimiter=eff_delim)
        headers: list[str] = []
        for row in reader:
            if not row or all(not cell.strip() for cell in row):
                continue
            if row[0].lstrip().startswith("#"):
                continue
            headers = [cell.strip() for cell in row]
            break

        if not headers:
            raise LogFormatError(f"{file_path.name} contains no CSV header row")

        time_info = _detect_time_column(headers)
        if time_info is None:
            raise LogFormatError(
                f"{file_path.name} has no recognizable time column "
                "(expected e.g. 'time_s', 'Time (msec)', or 'Elapsed')"
            )
        time_col_idx, time_scale = time_info
        time_header = headers[time_col_idx]

        mappings, synth_defs, logparam_to_key = map_csv_columns_to_catalog(
            headers,
            time_col_index=time_col_idx,
            catalog=catalog,
        )
        if not mappings:
            raise LogFormatError(f"{file_path.name} has no data columns besides time")

        col_specs: list[tuple[int, array, dashboard_units.UnitConversion | None]] = []
        for m in mappings:
            arr = array("f")
            columns[m.channel_key] = arr
            col_specs.append((m.col_index, arr, m.scale_conv))

        nan = math.nan
        row_num = 0
        for row in reader:
            row_num += 1
            if progress is not None and (row_num & 0x0FFF) == 0:
                frac = p_lo + p_span * min(0.95, row_num / max(1, file_size // 40))
                progress.report("reading", frac, f"Reading CSV ({row_num:,} rows)...")
            if not row or all(not cell.strip() for cell in row):
                continue
            if row[0].lstrip().startswith("#"):
                continue
            if time_col_idx >= len(row):
                skipped_rows += 1
                continue
            t_txt = row[time_col_idx].strip()
            t_raw = _parse_csv_float(t_txt, allow_comma_decimal=allow_comma_decimal)
            if t_raw is None:
                skipped_rows += 1
                continue
            t_sec = t_raw * time_scale
            if first_raw_time is None:
                first_raw_time = t_sec
            t_rel = t_sec - first_raw_time
            if t_rel < 0.0:
                t_rel = 0.0
            if times and t_rel < last_time:
                t_rel = last_time
            else:
                last_time = t_rel
            times.append(t_rel)

            row_len = len(row)
            for col_idx, arr, conv in col_specs:
                if col_idx >= row_len:
                    arr.append(nan)
                    continue
                cell = row[col_idx].strip()
                if not cell:
                    arr.append(nan)
                    continue
                low_c = cell.lower()
                if low_c in ("on", "true", "yes"):
                    val: float | None = 1.0
                elif low_c in ("off", "false", "no"):
                    val = 0.0
                else:
                    val = _parse_csv_float(cell, allow_comma_decimal=allow_comma_decimal)
                if val is None:
                    arr.append(nan)
                    continue
                if conv is not None:
                    val = conv.apply(val)
                arr.append(val)

    if not times:
        raise LogFormatError(f"{file_path.name} contains no valid numeric rows")

    return ParsedCsvLog(
        path=file_path,
        delimiter=eff_delim,
        time_header=time_header,
        times=times,
        columns=columns,
        mappings=mappings,
        channel_defs=synth_defs,
        logparam_to_key=logparam_to_key,
        skipped_rows=skipped_rows,
    )


class CsvLogRecorder:
    """Thread-safe streaming CSV log writer with atomic publish on close."""

    def __init__(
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
                f"unsupported CSV delimiter {delimiter!r}; expected one of {SUPPORTED_CSV_DELIMITERS}"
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

        # Resolve ordered channel specs and display conversions.
        if catalog is not None:
            projected = catalog.with_unit_preferences(self.unit_system, self.channel_units)
        else:
            projected = None

        keys: list[str] = []
        if channels:
            keys = [str(k).strip() for k in channels if str(k).strip()]
        elif projected is not None:
            keys = [spec.key for spec in projected if spec.numeric]

        self._columns: list[tuple[str, str, int, dashboard_units.UnitConversion | None]] = []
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
            self._columns.append((key, hdr, digits, conv))

        self._markers: list[tuple[float, str]] = []
        self.output.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(
            prefix=f".{self.output.name}.",
            suffix=".tmp",
            dir=self.output.parent,
        )
        self._tmp_path = Path(tmp_name)
        self._fh = None
        try:
            self._fh = os.fdopen(fd, "w", encoding="utf-8", newline="")
            self._writer = csv.writer(self._fh, delimiter=self.delimiter, lineterminator="\n")
            self._writer.writerow(headers)
            self._fh.flush()
        except Exception:
            if self._fh is not None:
                try:
                    self._fh.close()
                except OSError:
                    pass
            else:
                try:
                    os.close(fd)
                except OSError:
                    pass
            try:
                self._tmp_path.unlink(missing_ok=True)
            except OSError:
                pass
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
            t_val = max(self._last_elapsed, float(elapsed_s)) if math.isfinite(elapsed_s) else self._last_elapsed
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

    def append(self, model, elapsed: float) -> None:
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

    def close(self) -> CsvRecordingSummary:
        """Flush, fsync, and atomically publish the CSV file (discards 0-row captures)."""
        with self._lock:
            if self._closed:
                return CsvRecordingSummary(
                    output=self.output,
                    records=self._records,
                    columns=len(self._columns),
                    duration_s=self._last_elapsed,
                    delimiter=self.delimiter,
                    unit_system=self.unit_system,
                )
            self._closed = True
            try:
                self._fh.flush()
                os.fsync(self._fh.fileno())
            except Exception as exc:
                self.close_error = exc
                try:
                    self._fh.close()
                except OSError:
                    pass
                try:
                    self._tmp_path.unlink(missing_ok=True)
                except OSError:
                    pass
                raise
            self._fh.close()
            if self._records == 0:
                try:
                    self._tmp_path.unlink(missing_ok=True)
                except OSError:
                    pass
                return CsvRecordingSummary(
                    output=self.output,
                    records=0,
                    columns=len(self._columns),
                    duration_s=0.0,
                    delimiter=self.delimiter,
                    unit_system=self.unit_system,
                )
            if self.force:
                os.replace(self._tmp_path, self.output)
            else:
                try:
                    os.link(self._tmp_path, self.output)
                    self._tmp_path.unlink(missing_ok=True)
                except FileExistsError:
                    # Keep the recorded temporary file on disk rather than destroying user data.
                    raise
                except OSError:
                    # Filesystems without hardlink support (FAT32/exFAT/SMB): fall back safely.
                    if self.output.exists():
                        raise FileExistsError(f"CSV recording already exists: {self.output}")
                    os.replace(self._tmp_path, self.output)
            return CsvRecordingSummary(
                output=self.output,
                records=self._records,
                columns=len(self._columns),
                duration_s=self._last_elapsed,
                delimiter=self.delimiter,
                unit_system=self.unit_system,
            )

    def abort(self) -> Path | None:
        """Discard the unfinished temporary CSV file without publishing."""
        with self._lock:
            if self._closed:
                return None
            self._closed = True
            try:
                self._fh.close()
            except Exception as exc:
                self.close_error = exc
            try:
                self._tmp_path.unlink(missing_ok=True)
            except OSError:
                pass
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
        can_id: int,
        schema_path: Path | None = None,
        catalog: dashboard_channels.ChannelCatalog | None = None,
        progress=None,
    ):
        """Load ``path`` into a seekable ``Timeline``."""


class CsvLogProvider(LogFormatProvider):
    """LogFormatProvider for native dashboard and RomRaider Logger CSV files."""

    format_id = "csv"
    display_name = "CSV Telemetry / RomRaider Logger CSV"
    extensions = (".csv", ".tsv")
    supports_record = True
    supports_replay = True
    supports_excerpt = True

    def create_recorder(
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
        progress=None,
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
        can_id: int,
        schema_path: Path | None = None,
        catalog: dashboard_channels.ChannelCatalog | None = None,
        progress=None,
    ):
        from tools.can_dashboard import replay as dashboard_replay

        return dashboard_replay.load_timeline(
            path,
            can_id,
            schema_path=schema_path,
            catalog=catalog,
            progress=progress,
        )


class _BuiltinReplayProvider(LogFormatProvider):
    """Adapter exposing built-in MLG/TRC/candump formats through ``LogFormatRegistry``."""

    def __init__(
        self,
        *,
        format_id: str,
        display_name: str,
        extensions: tuple[str, ...],
        supports_record: bool,
        supports_replay: bool = True,
        supports_excerpt: bool = True,
    ) -> None:
        self.format_id = format_id
        self.display_name = display_name
        self.extensions = extensions
        self.supports_record = supports_record
        self.supports_replay = supports_replay
        self.supports_excerpt = supports_excerpt

    def load_timeline(
        self,
        path: Path | str,
        *,
        can_id: int,
        schema_path: Path | None = None,
        catalog: dashboard_channels.ChannelCatalog | None = None,
        progress=None,
    ):
        from tools.can_dashboard import replay as dashboard_replay

        return dashboard_replay.load_timeline(
            path,
            can_id,
            schema_path=schema_path,
            catalog=catalog,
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
    reg = LogFormatRegistry()
    reg.register(
        _BuiltinReplayProvider(
            format_id="mlg",
            display_name="MegaLogViewer Binary (.mlg)",
            extensions=(".mlg",),
            supports_record=True,
        )
    )
    reg.register(
        _BuiltinReplayProvider(
            format_id="trc",
            display_name="PEAK CAN Trace 1.1 (.trc)",
            extensions=(".trc",),
            supports_record=True,
        )
    )
    reg.register(CsvLogProvider())
    reg.register(
        _BuiltinReplayProvider(
            format_id="candump",
            display_name="SocketCAN candump (.log)",
            extensions=(".log",),
            supports_record=False,
        )
    )
    return reg
