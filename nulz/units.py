"""Toolkit-free Metric / Imperial and per-channel unit conversion layer.

Canonical values stay in their base engineering units inside ``DashboardModel``,
``SeriesStore``, and MLG recordings. Display readouts, plots, sparklines, and
``RomLiveTracker`` axis projections convert losslessly on demand using this
module so switching Metric/Imperial updates all views consistently without
mutating recorded history.
"""

from __future__ import annotations

import math
from collections.abc import Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING, Literal

if TYPE_CHECKING:
    from collections.abc import Sequence

UnitSystem = Literal["metric", "imperial"]
UNIT_SYSTEMS: tuple[UnitSystem, ...] = ("metric", "imperial")
DEFAULT_UNIT_SYSTEM: UnitSystem = "metric"


@dataclass(frozen=True)
class UnitConversion:
    """Affine conversion ``y = x * scale + offset`` from one unit to another."""

    target_unit: str
    scale: float
    offset: float = 0.0
    digits: int | None = None

    def apply(self, value: float) -> float:
        return float(value) * self.scale + self.offset


ATM_KPA = 101.325

# Canonical lowercase unit aliases -> normalized unit key for lookup.
_UNIT_ALIASES: dict[str, str] = {
    "degc": "degc",
    "deg c": "degc",
    "degrees c": "degc",
    "\u00b0c": "degc",
    "\u2103": "degc",
    "c": "degc",
    "celsius": "degc",
    "degf": "degf",
    "deg f": "degf",
    "degrees f": "degf",
    "\u00b0f": "degf",
    "\u2109": "degf",
    "f": "degf",
    "fahrenheit": "degf",
    "km/h": "km/h",
    "kph": "km/h",
    "kmh": "km/h",
    "mph": "mph",
    "kpa": "kpa",
    "kpa abs": "kpa",
    "kpa(abs)": "kpa",
    "kpa (abs)": "kpa",
    "kpa absolute": "kpa",
    "kpag": "kpag",
    "kpa(g)": "kpag",
    "kpa (g)": "kpag",
    "kpa gauge": "kpag",
    "kpa relative": "kpag",
    "kpa relative sea level": "kpag",
    "psi": "psi",
    "psi abs": "psi",
    "psi(abs)": "psi",
    "psi (abs)": "psi",
    "psi absolute": "psi",
    "psia": "psi",
    "psig": "psig",
    "psi(g)": "psig",
    "psi (g)": "psig",
    "psi gauge": "psig",
    "psi relative": "psig",
    "psi relative sea level": "psig",
    "bar": "bar",
    "bar abs": "bar",
    "bar(abs)": "bar",
    "bar (abs)": "bar",
    "bar absolute": "bar",
    "barg": "barg",
    "bar(g)": "barg",
    "bar (g)": "barg",
    "bar gauge": "barg",
    "bar relative": "barg",
    "bar relative sea level": "barg",
    "mbar": "mbar",
    "hpa": "mbar",
    "mmhg": "mmhg",
    "inhg": "inhg",
    "g/s": "g/s",
    "g/sec": "g/s",
    "grams/sec": "g/s",
    "lb/min": "lb/min",
    "lb/m": "lb/min",
    "kg/h": "kg/h",
    "kg/hr": "kg/h",
    "km": "km",
    "mi": "mi",
    "miles": "mi",
    "m": "m",
    "ft": "ft",
    "nm": "nm",
    "n*m": "nm",
    "n-m": "nm",
    "lb-ft": "lb-ft",
    "ft-lb": "lb-ft",
    "ft-lbs": "lb-ft",
    "kw": "kw",
    "hp": "hp",
    "afr": "afr",
    "lambda": "lambda",
    "l/h": "l/h",
    "l/hr": "l/h",
    "gal/h": "gal/h",
    "gph": "gal/h",
    "cc/min": "cc/min",
    "lb/hr": "lb/hr",
}

# Preferred display spell-out for each normalized unit key.
_DISPLAY_LABEL: dict[str, str] = {
    "degc": "degC",
    "degf": "degF",
    "km/h": "km/h",
    "mph": "mph",
    "kpa": "kPa",
    "kpag": "kPa(g)",
    "psi": "psi",
    "psig": "psig",
    "bar": "bar",
    "barg": "bar(g)",
    "mbar": "mbar",
    "mmhg": "mmHg",
    "inhg": "inHg",
    "g/s": "g/s",
    "lb/min": "lb/min",
    "kg/h": "kg/h",
    "km": "km",
    "mi": "mi",
    "m": "m",
    "ft": "ft",
    "nm": "Nm",
    "lb-ft": "lb-ft",
    "kw": "kW",
    "hp": "hp",
    "afr": "AFR",
    "lambda": "lambda",
    "l/h": "L/h",
    "gal/h": "gal/h",
    "cc/min": "cc/min",
    "lb/hr": "lb/hr",
}

# Equivalence groups for units outside affine conversion families (e.g. RPM, %, V, crank deg).
# ATDC is intentionally excluded from the deg/BTDC group because its sign is inverted.
_DIMENSIONLESS_EQUIV: dict[str, str] = {
    "rpm": "rpm",
    "1/min": "rpm",
    "rev/min": "rpm",
    "%": "pct",
    "pct": "pct",
    "percent": "pct",
    "v": "volt",
    "volt": "volt",
    "volts": "volt",
    "deg": "deg",
    "deg btdc": "deg",
    "degbtdc": "deg",
    "deg crk": "deg",
    "degcrk": "deg",
    "deg ca": "deg",
    "degca": "deg",
    "\u00b0": "deg",
    "\u00b0btdc": "deg",
    "\u00b0 btdc": "deg",
}

# Metric <-> Imperial default pairing for global unit_system switching.
_IMPERIAL_FOR_METRIC: dict[str, str] = {
    "degc": "degf",
    "km/h": "mph",
    "kpa": "psi",
    "kpag": "psig",
    "bar": "psi",
    "barg": "psig",
    "mbar": "psi",
    "mmhg": "inhg",
    "g/s": "lb/min",
    "kg/h": "lb/min",
    "km": "mi",
    "m": "ft",
    "nm": "lb-ft",
    "kw": "hp",
    "l/h": "gal/h",
    "cc/min": "lb/hr",
}

_METRIC_FOR_IMPERIAL: dict[str, str] = {
    "degf": "degc",
    "mph": "km/h",
    "psi": "kpa",
    "psig": "kpag",
    "inhg": "mmhg",
    "lb/min": "g/s",
    "mi": "km",
    "ft": "m",
    "lb-ft": "nm",
    "hp": "kw",
    "gal/h": "l/h",
    "lb/hr": "cc/min",
}

# Unit family membership mapped to canonical family base unit and affine parameters
# converting to the family base: base = value * to_base_scale + to_base_offset.
_FAMILY_BASE: dict[str, tuple[str, float, float]] = {
    # Temperature (base: degC)
    "degc": ("temp", 1.0, 0.0),
    "degf": ("temp", 5.0 / 9.0, -32.0 * 5.0 / 9.0),
    # Speed (base: km/h)
    "km/h": ("speed", 1.0, 0.0),
    "mph": ("speed", 1.609344, 0.0),
    # Pressure (base: kPa absolute; gauge units include sea-level atmospheric offset ATM_KPA)
    "kpa": ("pressure", 1.0, 0.0),
    "kpag": ("pressure", 1.0, ATM_KPA),
    "bar": ("pressure", 100.0, 0.0),
    "barg": ("pressure", 100.0, ATM_KPA),
    "mbar": ("pressure", 0.1, 0.0),
    "psi": ("pressure", 6.894757293168361, 0.0),
    "psig": ("pressure", 6.894757293168361, ATM_KPA),
    "mmhg": ("pressure", 0.13332236842105263, 0.0),
    "inhg": ("pressure", 3.3863886666666667, 0.0),
    # Mass airflow (base: g/s)
    "g/s": ("airflow", 1.0, 0.0),
    "kg/h": ("airflow", 1000.0 / 3600.0, 0.0),
    "lb/min": ("airflow", 453.59237 / 60.0, 0.0),
    # Distance (base: km)
    "km": ("distance", 1.0, 0.0),
    "mi": ("distance", 1.609344, 0.0),
    "m": ("distance", 0.001, 0.0),
    "ft": ("distance", 0.0003048, 0.0),
    # Torque (base: Nm)
    "nm": ("torque", 1.0, 0.0),
    "lb-ft": ("torque", 1.3558179483314004, 0.0),
    # Power (base: kW)
    "kw": ("power", 1.0, 0.0),
    "hp": ("power", 0.7456998715822702, 0.0),
    # Mixture (base: lambda; stoich gasoline 14.7)
    "lambda": ("mixture", 1.0, 0.0),
    "afr": ("mixture", 1.0 / 14.7, 0.0),
    # Volumetric fuel rate (base: L/h)
    "l/h": ("fuel_rate", 1.0, 0.0),
    "gal/h": ("fuel_rate", 3.785411784, 0.0),
    # Injector flow (base: cc/min, gasoline ~0.72 g/cc -> 1 lb/hr ~= 10.5 cc/min)
    "cc/min": ("inj_flow", 1.0, 0.0),
    "lb/hr": ("inj_flow", 10.5, 0.0),
}

_FAMILY_CHOICES: dict[str, tuple[str, ...]] = {
    "temp": ("degC", "degF"),
    "speed": ("km/h", "mph"),
    "pressure": ("kPa", "psi", "bar", "inHg", "psig", "kPa(g)", "bar(g)"),
    "airflow": ("g/s", "lb/min", "kg/h"),
    "distance": ("km", "mi", "m", "ft"),
    "torque": ("Nm", "lb-ft"),
    "power": ("kW", "hp"),
    "mixture": ("AFR", "lambda"),
    "fuel_rate": ("L/h", "gal/h"),
    "inj_flow": ("cc/min", "lb/hr"),
}

_PREFERRED_DIGITS: dict[str, int] = {
    "degc": 1,
    "degf": 1,
    "km/h": 1,
    "mph": 1,
    "kpa": 1,
    "kpag": 1,
    "psi": 2,
    "psig": 2,
    "bar": 3,
    "barg": 3,
    "mbar": 0,
    "inhg": 2,
    "mmhg": 1,
    "g/s": 2,
    "lb/min": 2,
    "kg/h": 1,
    "km": 2,
    "mi": 2,
    "m": 1,
    "ft": 1,
    "nm": 1,
    "lb-ft": 1,
    "kw": 1,
    "hp": 1,
    "afr": 2,
    "lambda": 3,
    "l/h": 2,
    "gal/h": 2,
    "cc/min": 0,
    "lb/hr": 2,
}


def normalize_unit_system(value: object) -> UnitSystem:
    text = str(value or DEFAULT_UNIT_SYSTEM).strip().lower()
    if text in ("imperial", "us", "standard"):
        return "imperial"
    return "metric"


def normalize_unit_key(unit: str | None) -> str:
    """Normalize a display unit string (e.g. ``'°C'``, ``'KPH'``) to a lookup key."""
    raw = " ".join(str(unit or "").strip().lower().split())
    if not raw:
        return ""
    return _UNIT_ALIASES.get(raw, "")


def display_unit_label(unit: str | None) -> str:
    """Return canonical display spelling for a unit, or the original trimmed string."""
    raw = str(unit or "").strip()
    if not raw:
        return ""
    key = normalize_unit_key(raw)
    if key and key in _DISPLAY_LABEL:
        return _DISPLAY_LABEL[key]
    return raw


# Non-affine fuel-economy units (reciprocal relationship, excluded from _FAMILY_BASE
# but classified for Metric/Imperial conversion selection in logger definitions).
_NON_AFFINE_METRIC_UNITS: frozenset[str] = frozenset({"l/100km", "km/l"})
_NON_AFFINE_IMPERIAL_UNITS: frozenset[str] = frozenset(
    {"mpg", "mpg (us)", "mpg (uk)", "mpg (imperial)"}
)


def is_imperial_unit(unit: str | None) -> bool:
    key = normalize_unit_key(unit)
    if key in _METRIC_FOR_IMPERIAL:
        return True
    raw = " ".join(str(unit or "").strip().lower().split())
    return raw in _NON_AFFINE_IMPERIAL_UNITS


def is_metric_unit(unit: str | None) -> bool:
    key = normalize_unit_key(unit)
    if key in _IMPERIAL_FOR_METRIC:
        return True
    raw = " ".join(str(unit or "").strip().lower().split())
    return raw in _NON_AFFINE_METRIC_UNITS


def unit_choices_for(base_unit: str | None, extra_units: Sequence[str] = ()) -> tuple[str, ...]:
    """Return selectable display units compatible with ``base_unit``."""
    out: list[str] = []
    seen_keys: set[str] = set()
    raw_base = str(base_unit or "").strip()
    base_key = normalize_unit_key(raw_base)
    if raw_base:
        out.append(raw_base)
        seen_keys.add(base_key or raw_base.lower())
    if base_key and base_key in _FAMILY_BASE:
        family = _FAMILY_BASE[base_key][0]
        for cand in _FAMILY_CHOICES.get(family, ()):
            ck = normalize_unit_key(cand) or cand.lower()
            if ck not in seen_keys:
                out.append(cand)
                seen_keys.add(ck)
    for extra in extra_units:
        text = str(extra or "").strip()
        if not text:
            continue
        ek = normalize_unit_key(text) or text.lower()
        if ek not in seen_keys:
            out.append(text)
            seen_keys.add(ek)
    return tuple(out)


def conversion_between(from_unit: str | None, to_unit: str | None) -> UnitConversion | None:
    """Return an affine ``UnitConversion`` between compatible units, or ``None``."""
    src_key = normalize_unit_key(from_unit)
    dst_key = normalize_unit_key(to_unit)
    if not src_key or not dst_key:
        return None
    if src_key == dst_key:
        return UnitConversion(target_unit=display_unit_label(to_unit), scale=1.0, offset=0.0)
    src_info = _FAMILY_BASE.get(src_key)
    dst_info = _FAMILY_BASE.get(dst_key)
    if src_info is None or dst_info is None or src_info[0] != dst_info[0]:
        return None
    _, s_scale, s_off = src_info
    _, d_scale, d_off = dst_info
    # Convert via family base: y = x * (s_scale / d_scale) + (s_off - d_off) / d_scale.
    scale = s_scale / d_scale
    offset = (s_off - d_off) / d_scale
    return UnitConversion(
        target_unit=display_unit_label(to_unit),
        scale=scale,
        offset=offset,
        digits=_PREFERRED_DIGITS.get(dst_key),
    )


def convert_value(
    value: float,
    from_unit: str | None,
    to_unit: str | None,
) -> float:
    """Convert ``value`` from ``from_unit`` to ``to_unit``, or return it unchanged."""
    fval = float(value)
    if not math.isfinite(fval):
        return fval
    conv = conversion_between(from_unit, to_unit)
    if conv is None:
        return fval
    return conv.apply(fval)


def unit_projection_affine(
    from_unit: str | None,
    to_unit: str | None,
) -> tuple[float, float] | None:
    """Return affine ``(scale, offset)`` mapping ``from_unit`` to ``to_unit``, or None.

    Accepts exact matches, affine conversions from ``conversion_between()``,
    and dimensionless unit synonyms in ``_DIMENSIONLESS_EQUIV``; returns
    ``(1.0, 0.0)`` when ``to_unit`` is empty.
    """
    src_raw = " ".join(str(from_unit or "").strip().lower().split())
    dst_raw = " ".join(str(to_unit or "").strip().lower().split())
    if not dst_raw or src_raw == dst_raw:
        return 1.0, 0.0
    conv = conversion_between(from_unit, to_unit)
    if conv is not None:
        return conv.scale, conv.offset
    src_eq = _DIMENSIONLESS_EQUIV.get(src_raw)
    dst_eq = _DIMENSIONLESS_EQUIV.get(dst_raw)
    if src_eq is not None and src_eq == dst_eq:
        return 1.0, 0.0
    return None


def _system_conversion(
    raw_base: str,
    base_key: str,
    unit_system: UnitSystem,
) -> tuple[str, UnitConversion | None]:
    norm_sys = normalize_unit_system(unit_system)
    target_key = (
        _IMPERIAL_FOR_METRIC.get(base_key)
        if norm_sys == "imperial"
        else _METRIC_FOR_IMPERIAL.get(base_key)
    )
    if target_key is not None and target_key:
        conv = conversion_between(raw_base, target_key)
        if conv is not None:
            return conv.target_unit, conv
    return raw_base, None


def resolve_display_unit(
    base_unit: str | None,
    *,
    unit_system: UnitSystem = DEFAULT_UNIT_SYSTEM,
    override_unit: str | None = None,
) -> tuple[str, UnitConversion | None]:
    """Resolve effective display unit and conversion for a channel."""
    raw_base = str(base_unit or "").strip()
    if not raw_base:
        return "", None
    if override_unit is not None:
        ov_clean = str(override_unit).strip()
        if ov_clean:
            conv = conversion_between(raw_base, ov_clean)
            if conv is not None:
                return conv.target_unit, conv
    base_key = normalize_unit_key(raw_base)
    if not base_key:
        return raw_base, None
    return _system_conversion(raw_base, base_key, unit_system)


def sanitize_channel_units(raw: object) -> dict[str, str]:
    """Validate persisted per-channel unit overrides."""
    if not isinstance(raw, Mapping):
        return {}
    out: dict[str, str] = {}
    for k, v in raw.items():
        key = str(k or "").strip()
        unit = str(v or "").strip()
        if key and unit and len(key) <= 96 and len(unit) <= 32:
            out[key] = display_unit_label(unit)
    return out
