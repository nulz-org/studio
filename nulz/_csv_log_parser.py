"""CSV log parsing, delimiter detection, and RomRaider/OBD/SSM column mapping."""

from __future__ import annotations

import csv
import math
import re
from array import array
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Protocol

from nulz import recording
from nulz import units as dashboard_units
from nulz._replay_timelines import build_csv_channel_specs
from nulz.protocols.base import ProtocolParameter

if TYPE_CHECKING:
    from collections.abc import Iterator, Sequence

    from nulz import channels as dashboard_channels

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
    "engine speed": (("engine_rpm", "rpm", "obd:rpm"), "P8"),
    "rpm": (("engine_rpm", "rpm", "obd:rpm"), "P8"),
    "engine coolant temperature": (("coolant_temp_c", "coolant", "obd:ect"), "P2"),
    "coolant temperature": (("coolant_temp_c", "coolant", "obd:ect"), "P2"),
    "coolant temp": (("coolant_temp_c", "coolant", "obd:ect"), "P2"),
    "intake air temperature": (("intake_air_temp_c", "iat", "obd:iat"), "P11"),
    "intake air temp": (("intake_air_temp_c", "iat", "obd:iat"), "P11"),
    "vehicle speed": (("vehicle_speed_kmh", "vss", "obd:vss"), "P9"),
    "speed": (("vehicle_speed_kmh", "vss", "obd:vss"), "P9"),
    "mass airflow": (("maf", "maf_gs", "obd:maf"), "P12"),
    "mass air flow": (("maf", "maf_gs", "obd:maf"), "P12"),
    "maf": (("maf", "maf_gs", "obd:maf"), "P12"),
    "ignition total timing": (
        ("ignition_timing_deg", "ignition_timing", "timing_deg", "obd:timing"),
        "P10",
    ),
    "ignition base timing": (
        ("ignition_timing_deg", "ignition_timing", "timing_deg", "obd:timing"),
        "P10",
    ),
    "ignition timing": (
        ("ignition_timing_deg", "ignition_timing", "timing_deg", "obd:timing"),
        "P10",
    ),
    "ignition timing advance": (
        ("ignition_timing_deg", "ignition_timing", "timing_deg", "obd:timing"),
        "P10",
    ),
    "throttle opening angle": (("throttle_pct", "absolute_throttle", "tps", "obd:tps"), "P13"),
    "throttle position": (("throttle_pct", "absolute_throttle", "tps", "obd:tps"), "P13"),
    "accelerator pedal angle": (("accel_pedal_pct", "pedal_pct"), None),
    "engine load": (
        ("engine_load_pct", "calculated_load", "engine_load", "obd:calc_load"),
        "P1",
    ),
    "engine load (calculated)": (
        ("engine_load_pct", "calculated_load", "engine_load", "obd:calc_load"),
        "P1",
    ),
    "engine load (4-byte)": (
        ("engine_load_pct", "calculated_load", "engine_load", "obd:calc_load"),
        "P1",
    ),
    "calculated engine load": (
        ("engine_load_pct", "calculated_load", "engine_load", "obd:calc_load"),
        "P1",
    ),
    "manifold absolute pressure": (("manifold_kpa", "map_kpa", "obd:map"), "P7"),
    "manifold relative pressure": (("boost_kpa", "manifold_rel_pressure"), "P25"),
    "manifold relative sea level pressure": (("boost_kpa", "manifold_rel_pressure"), "P25"),
    "a/f correction #1": (("stft_pct", "stft_b1", "obd:stft_b1"), "P3"),
    "a/f learning #1": (("ltft_pct", "ltft_b1", "obd:ltft_b1"), "P4"),
    "short term fuel trim": (("stft_pct", "stft_b1", "obd:stft_b1"), "P3"),
    "short term fuel trim b1": (("stft_pct", "stft_b1", "obd:stft_b1"), "P3"),
    "long term fuel trim": (("ltft_pct", "ltft_b1", "obd:ltft_b1"), "P4"),
    "long term fuel trim b1": (("ltft_pct", "ltft_b1", "obd:ltft_b1"), "P4"),
    "short term fuel trim b2": (("stft_b2", "obd:stft_b2"), "P5"),
    "long term fuel trim b2": (("ltft_b2", "obd:ltft_b2"), "P6"),
    "a/f sensor #1": (("afr", "afr_b1", "wideband_afr"), "P58"),
    "battery voltage": (("battery_v", "battery_voltage", "obd:control_voltage"), "P17"),
    "knock sum": (("knock_sum", "knock_count"), None),
    "fine learning knock correction": (("flkc", "knock_timing_state"), None),
    "feedback knock correction": (("fbkc", "knock_timing_state"), None),
    "gear": (("gear", "gear_raw"), None),
    "gear (calculated)": (("gear", "gear_raw"), None),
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


class ProgressReporter(Protocol):
    def report(
        self,
        _stage: str,
        _fraction: float,
        _message: str,
        /,
        *,
        force: bool = False,
    ) -> None: ...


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
    times: array[float]
    columns: dict[str, array[float]]
    mappings: tuple[CsvColumnMapping, ...]
    channel_defs: tuple[ProtocolParameter, ...]
    channel_specs: tuple[dashboard_channels.ChannelSpec, ...] = ()
    logparam_to_key: dict[str, str] = field(default_factory=dict)
    skipped_rows: int = 0

    @property
    def row_count(self) -> int:
        return len(self.times)

    @property
    def duration(self) -> float:
        return float(self.times[-1]) if self.times else 0.0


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
    """Split ``'Coolant Temperature (F)'`` into ``('Coolant Temperature', 'degF')``."""
    text = (header or "").strip()
    if not text:
        return "", ""
    split = _split_trailing_parens(text)
    if split is not None:
        base, unit_raw = split
        # Keep parenthetical qualifiers that are not units (e.g. "Engine Load (Calculated)").
        non_unit_qualifiers = (
            "calculated",
            "4-byte",
            "2-byte",
            "1-byte",
            "raw",
            "estimated",
            "direct",
        )
        if unit_raw.lower() in non_unit_qualifiers:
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


def _build_label_index(catalog: dashboard_channels.ChannelCatalog | None) -> dict[str, str]:
    label_index: dict[str, str] = {}
    if catalog is None:
        return label_index
    for spec in catalog:
        if not spec.numeric:
            continue
        clean_lbl = recording.current_channel_name(spec.label).lower()
        if clean_lbl and clean_lbl not in label_index:
            label_index[clean_lbl] = spec.key
        raw_lbl = spec.label.strip().lower()
        if raw_lbl and raw_lbl not in label_index:
            label_index[raw_lbl] = spec.key
    return label_index


def _accept_catalog_key(
    catalog: dashboard_channels.ChannelCatalog,
    cand: str | None,
    src_unit: str,
) -> str | None:
    if cand is None or not cand:
        return None
    c_spec = catalog.get(cand)
    if c_spec is None or not c_spec.numeric:
        return None
    c_unit = c_spec.base_unit or c_spec.unit
    return cand if _units_compatible(src_unit, c_unit) else None


def _match_direct_catalog(
    catalog: dashboard_channels.ChannelCatalog,
    label_index: dict[str, str],
    raw_text: str,
    base_name: str,
    src_unit: str,
) -> tuple[str | None, str | None]:
    matched_key = _accept_catalog_key(catalog, raw_text, src_unit) or _accept_catalog_key(
        catalog, base_name, src_unit
    )
    if matched_key is not None:
        return matched_key, None
    raw_low = raw_text.lower()
    base_low = base_name.strip().lower()
    clean_low = recording.current_channel_name(base_name).lower()
    no_raw_low = raw_text[:-5].strip().lower() if raw_low.endswith("(raw)") else ""
    for lbl_cand in (raw_low, clean_low, base_low, no_raw_low):
        if lbl_cand and lbl_cand in label_index:
            matched_key = _accept_catalog_key(catalog, label_index[lbl_cand], src_unit)
            if matched_key is not None:
                return matched_key, None
    lp_direct = catalog.resolve_logparam(base_name)
    accepted = _accept_catalog_key(catalog, lp_direct, src_unit)
    if accepted is not None:
        return accepted, base_name.strip().upper()
    return None, None


def _match_alias_in_catalog(
    catalog: dashboard_channels.ChannelCatalog,
    cand_keys: tuple[str, ...],
    alias_lp: str | None,
    src_unit: str,
) -> tuple[str | None, bool]:
    unit_conflict = False
    for ck in cand_keys:
        c_spec = catalog.get(ck)
        if c_spec is None:
            continue
        if c_spec.numeric and _units_compatible(src_unit, c_spec.base_unit or c_spec.unit):
            return ck, False
        unit_conflict = True
    if alias_lp is not None:
        lp_resolved = catalog.resolve_logparam(alias_lp)
        c_spec = catalog.get(lp_resolved) if lp_resolved is not None else None
        if c_spec is not None:
            if c_spec.numeric and _units_compatible(src_unit, c_spec.base_unit or c_spec.unit):
                return lp_resolved, False
            unit_conflict = True
    return None, unit_conflict


def _match_romraider_alias(
    catalog: dashboard_channels.ChannelCatalog | None,
    base_low: str,
    raw_low: str,
    src_unit: str,
    current: tuple[str | None, str | None],
) -> tuple[str | None, str | None]:
    matched_key, matched_lp = current
    alias = ROMRAIDER_CSV_ALIASES.get(base_low) or ROMRAIDER_CSV_ALIASES.get(raw_low)
    if alias is None:
        return matched_key, matched_lp
    cand_keys, alias_lp = alias
    unit_conflict = False
    if matched_key is None:
        if catalog is not None:
            matched_key, unit_conflict = _match_alias_in_catalog(
                catalog, cand_keys, alias_lp, src_unit
            )
        if matched_key is None and not unit_conflict:
            matched_key = cand_keys[0]
    if (
        matched_key is not None
        and not unit_conflict
        and matched_lp is None
        and alias_lp is not None
    ):
        matched_lp = alias_lp
    return matched_key, matched_lp


def _allocate_synthetic_key(base_name: str, raw_text: str, used_keys: set[str]) -> str:
    slug = _slugify(base_name or raw_text)
    cand = f"csv:{slug}"
    suffix = 2
    while cand in used_keys:
        cand = f"csv:{slug}_{suffix}"
        suffix += 1
    return cand


def _resolve_column_mapping(
    col_idx: int,
    raw_text: str,
    catalog: dashboard_channels.ChannelCatalog | None,
    label_index: dict[str, str],
    used_keys: set[str],
) -> tuple[CsvColumnMapping, ProtocolParameter | None]:
    base_name, src_unit = parse_csv_header_column(raw_text)
    matched_key, matched_lp = (
        _match_direct_catalog(catalog, label_index, raw_text, base_name, src_unit)
        if catalog is not None
        else (None, None)
    )
    matched_key, matched_lp = _match_romraider_alias(
        catalog,
        base_name.strip().lower(),
        raw_text.lower(),
        src_unit,
        (matched_key, matched_lp),
    )

    is_synth = False
    spec = catalog.get(matched_key) if (catalog is not None and matched_key is not None) else None
    if matched_key is None or matched_key in used_keys:
        if matched_key is not None and matched_key in used_keys:
            matched_lp = None
        matched_key = _allocate_synthetic_key(base_name, raw_text, used_keys)
        spec = None
        is_synth = True
    elif spec is None:
        is_synth = True

    used_keys.add(matched_key)

    if spec is not None:
        target_unit = spec.base_unit or spec.unit
        digits = spec.digits
        if matched_lp is None and spec.logparam is not None and spec.logparam:
            matched_lp = spec.logparam
    else:
        target_unit = src_unit
        digits = (
            0 if target_unit and dashboard_units.normalize_unit_key(target_unit) == "rpm" else 2
        )

    conv = (
        dashboard_units.conversion_between(src_unit, target_unit)
        if (src_unit and target_unit)
        else None
    )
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
    synth_def = (
        ProtocolParameter(
            key=matched_key,
            param_id=matched_key.removeprefix("csv:"),
            label=mapping.base_name,
            group="CSV Import",
            unit=target_unit,
            digits=digits,
            numeric=True,
            description=f"Imported CSV column {raw_text!r}",
            logparam=matched_lp,
        )
        if is_synth
        else None
    )
    return mapping, synth_def


def map_csv_columns_to_catalog(
    headers: Sequence[str],
    *,
    time_col_index: int,
    catalog: dashboard_channels.ChannelCatalog | None = None,
) -> tuple[tuple[CsvColumnMapping, ...], tuple[ProtocolParameter, ...], dict[str, str]]:
    """Map CSV column headers onto ``ChannelCatalog`` keys and synthesize ``csv:*`` specs."""
    label_index = _build_label_index(catalog)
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
        mapping, synth_def = _resolve_column_mapping(
            col_idx, raw_text, catalog, label_index, used_keys
        )
        mappings.append(mapping)
        if synth_def is not None:
            synth_defs.append(synth_def)
        if (
            mapping.logparam is not None
            and mapping.logparam
            and mapping.logparam not in logparam_to_key
        ):
            logparam_to_key[mapping.logparam] = mapping.channel_key

    return tuple(mappings), tuple(synth_defs), logparam_to_key


def _sample_lines_with_encoding(file_path: Path, enc: str) -> tuple[str, str | None]:
    header_line = ""
    first_data_line: str | None = None
    with file_path.open("r", encoding=enc, newline="") as handle:
        for raw_line in handle:
            stripped = raw_line.strip()
            if not stripped or stripped.startswith("#"):
                continue
            if not header_line:
                header_line = raw_line
            else:
                first_data_line = raw_line
                break
        if enc == "utf-8-sig":
            for _ in handle:
                pass
    return header_line, first_data_line


def _detect_encoding_and_sample(file_path: Path) -> tuple[str, str, str | None]:
    for enc in ("utf-8-sig", "cp1252"):
        try:
            header_line, first_data_line = _sample_lines_with_encoding(file_path, enc)
        except UnicodeDecodeError as exc:
            if enc == "cp1252":
                raise LogFormatError(f"{file_path.name} is not valid UTF-8 or CP1252 text") from exc
            continue
        if not header_line:
            raise LogFormatError(f"{file_path.name} contains no CSV header row")
        return enc, header_line, first_data_line
    raise LogFormatError(f"{file_path.name} contains no CSV header row")


def _parse_cell_value(cell: str, *, allow_comma_decimal: bool) -> float | None:
    low_c = cell.lower()
    if low_c in ("on", "true", "yes"):
        return 1.0
    if low_c in ("off", "false", "no"):
        return 0.0
    return _parse_csv_float(cell, allow_comma_decimal=allow_comma_decimal)


def _read_csv_headers(reader: Iterator[list[str]], filename: str) -> list[str]:
    for row in reader:
        if not row or all(not cell.strip() for cell in row):
            continue
        if row[0].lstrip().startswith("#"):
            continue
        return [cell.strip() for cell in row]
    raise LogFormatError(f"{filename} contains no CSV header row")


@dataclass(frozen=True)
class _RowReadContext:
    time_col_idx: int
    time_scale: float
    allow_comma_decimal: bool
    progress: ProgressReporter | None
    p_lo: float
    p_span: float
    file_size: int


def _append_row_cells(
    row: list[str],
    col_specs: list[tuple[int, array[float], dashboard_units.UnitConversion | None]],
    *,
    allow_comma_decimal: bool,
) -> None:
    row_len = len(row)
    nan = math.nan
    for col_idx, arr, conv in col_specs:
        cell = row[col_idx].strip() if col_idx < row_len else ""
        val = _parse_cell_value(cell, allow_comma_decimal=allow_comma_decimal) if cell else None
        if val is None:
            arr.append(nan)
        else:
            arr.append(conv.apply(val) if conv is not None else val)


def _populate_csv_rows(
    reader: Iterator[list[str]],
    col_specs: list[tuple[int, array[float], dashboard_units.UnitConversion | None]],
    ctx: _RowReadContext,
) -> tuple[array[float], int]:
    times: array[float] = array("d")
    skipped_rows = 0
    first_raw_time: float | None = None
    last_time = -math.inf
    for row_num, row in enumerate(reader, start=1):
        if ctx.progress is not None and (row_num & 0x0FFF) == 0:
            frac = ctx.p_lo + ctx.p_span * min(0.95, row_num / max(1, ctx.file_size // 40))
            ctx.progress.report("reading", frac, f"Reading CSV ({row_num:,} rows)...")
        if not row or all(not cell.strip() for cell in row) or row[0].lstrip().startswith("#"):
            continue
        if ctx.time_col_idx >= len(row):
            skipped_rows += 1
            continue
        t_raw = _parse_csv_float(
            row[ctx.time_col_idx].strip(),
            allow_comma_decimal=ctx.allow_comma_decimal,
        )
        if t_raw is None:
            skipped_rows += 1
            continue
        t_sec = t_raw * ctx.time_scale
        if first_raw_time is None:
            first_raw_time = t_sec
        t_rel = max(t_sec - first_raw_time, 0.0)
        if times and t_rel < last_time:
            t_rel = last_time
        else:
            last_time = t_rel
        times.append(t_rel)
        _append_row_cells(row, col_specs, allow_comma_decimal=ctx.allow_comma_decimal)
    return times, skipped_rows


def parse_csv_log(
    path: Path | str,
    *,
    catalog: dashboard_channels.ChannelCatalog | None = None,
    delimiter: str | None = None,
    progress: ProgressReporter | None = None,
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
    if progress is not None:
        progress.report("reading", p_lo, f"Reading CSV {file_path.name}...", force=True)

    text_encoding, header_line, first_data_line = _detect_encoding_and_sample(file_path)
    eff_delim = (
        delimiter
        if delimiter is not None and delimiter in SUPPORTED_CSV_DELIMITERS
        else detect_csv_delimiter(header_line, next_line=first_data_line)
    )
    allow_comma_decimal = eff_delim in (";", "\t")

    columns: dict[str, array[float]] = {}
    with file_path.open("r", encoding=text_encoding, newline="") as handle:
        reader = csv.reader(handle, delimiter=eff_delim)
        headers = _read_csv_headers(reader, file_path.name)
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

        col_specs: list[tuple[int, array[float], dashboard_units.UnitConversion | None]] = []
        for m in mappings:
            arr: array[float] = array("f")
            columns[m.channel_key] = arr
            col_specs.append((m.col_index, arr, m.scale_conv))

        read_ctx = _RowReadContext(
            time_col_idx=time_col_idx,
            time_scale=time_scale,
            allow_comma_decimal=allow_comma_decimal,
            progress=progress,
            p_lo=p_lo,
            p_span=p_hi - p_lo,
            file_size=file_size,
        )
        times, skipped_rows = _populate_csv_rows(reader, col_specs, read_ctx)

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
        channel_specs=build_csv_channel_specs(mappings, catalog=catalog),
        logparam_to_key=logparam_to_key,
        skipped_rows=skipped_rows,
    )
