"""Toolkit-free ROM card display option schemas and 2D/3D X-axis classification."""

from __future__ import annotations

import copy
import math
from typing import TYPE_CHECKING, Any, Literal

from nulz_studio_sdk.workspace import GRID_MAX_ROWS, MIN_LOAD_WIDGET_H
from nulz_telemetry.codecs import parse_numeric

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping, Sequence

    from nulz.rom.engine import RomSession
    from nulz.rom.models import AxisDef, TableDef

Rom2DDisplayMode = Literal["curve", "table"]
Rom3DDisplayMode = Literal["table", "surface"]
Rom3DCellOverlayMode = Literal["hits", "avg", "off"]

ROM2D_DISPLAY_MODES: tuple[Rom2DDisplayMode, ...] = ("curve", "table")
ROM3D_DISPLAY_MODES: tuple[Rom3DDisplayMode, ...] = ("table", "surface")
ROM3D_CELL_OVERLAY_MODES: tuple[Rom3DCellOverlayMode, ...] = ("hits", "avg", "off")


def _is_non_numeric_axis_label(value: object) -> bool:
    if isinstance(value, bool):
        return True
    if isinstance(value, (int, float)):
        return False
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return True
        try:
            return not math.isfinite(float(text))
        except ValueError:
            return True
    return True


def is_discrete_axis(axis: AxisDef | None) -> bool:
    """Return True when ``axis`` is a static axis with discrete non-numeric string labels."""
    if axis is None or axis.kind != "static" or axis.static_values is None:
        return False
    return any(_is_non_numeric_axis_label(val) for val in axis.static_values)


def is_discrete_x_axis(table: TableDef | None) -> bool:
    """Return True when ``table`` has a discrete string-labeled X axis."""
    return table is not None and is_discrete_axis(table.x_axis)


def x_axis_metadata(session: RomSession, table: TableDef) -> dict[str, Any]:
    """Return X-axis classification metadata for ``list_rom_tables`` entries."""
    axis = table.x_axis
    if axis is None:
        return {
            "x_axis_kind": None,
            "x_axis_unit": "",
            "x_axis_discrete": False,
        }
    return {
        "x_axis_kind": axis.kind,
        "x_axis_unit": session.active_axis_scaling(table.id, "x").units,
        "x_axis_discrete": is_discrete_axis(axis),
    }


def normalize_rom2d_display_mode(value: object) -> Rom2DDisplayMode | None:
    """Parse a valid 2D ROM display mode (``'curve'`` or ``'table'``), or None."""
    if not isinstance(value, str):
        return None
    norm = value.strip().lower()
    if norm == "curve":
        return "curve"
    if norm == "table":
        return "table"
    return None


def normalize_rom3d_display_mode(value: object) -> Rom3DDisplayMode | None:
    """Parse a valid 3D ROM display mode (``'table'`` or ``'surface'``), or None."""
    if not isinstance(value, str):
        return None
    norm = value.strip().lower()
    if norm == "table":
        return "table"
    if norm == "surface":
        return "surface"
    return None


def normalize_rom3d_cell_overlay(value: object) -> Rom3DCellOverlayMode | None:
    """Parse a valid 3D ROM cell overlay mode (``'hits'``, ``'avg'``, or ``'off'``), or None."""
    if not isinstance(value, str):
        return None
    norm = value.strip().lower()
    if norm == "hits":
        return "hits"
    if norm == "avg":
        return "avg"
    if norm == "off":
        return "off"
    return None


def _sanitize_common_card_options(opts: dict[str, Any]) -> None:
    if "collapsed" in opts:
        opts["collapsed"] = bool(opts["collapsed"])
    if "expanded_h" in opts:
        raw_eh = parse_numeric(opts.get("expanded_h"))
        if raw_eh is not None and raw_eh >= MIN_LOAD_WIDGET_H:
            opts["expanded_h"] = max(MIN_LOAD_WIDGET_H, min(GRID_MAX_ROWS, round(raw_eh)))
        else:
            opts.pop("expanded_h", None)
    if "table_id" in opts:
        opts["table_id"] = "" if opts["table_id"] is None else str(opts["table_id"])


def sanitize_rom2d_options(raw_options: Mapping[str, object]) -> dict[str, Any]:
    """Normalize persisted ``rom2d`` options without injecting unset keys."""
    opts: dict[str, Any] = copy.deepcopy(dict(raw_options))
    _sanitize_common_card_options(opts)
    if "display_mode" in opts:
        mode = normalize_rom2d_display_mode(opts["display_mode"])
        if mode is None:
            opts.pop("display_mode", None)
        else:
            opts["display_mode"] = mode
    for key in ("fit_to_card", "crosshair"):
        if key in opts:
            opts[key] = bool(opts[key])
    return opts


def sanitize_rom3d_options(raw_options: Mapping[str, object]) -> dict[str, Any]:
    """Normalize persisted ``rom3d`` options without injecting unset keys."""
    opts: dict[str, Any] = copy.deepcopy(dict(raw_options))
    _sanitize_common_card_options(opts)
    if "display_mode" in opts:
        mode = normalize_rom3d_display_mode(opts["display_mode"])
        if mode is None:
            opts.pop("display_mode", None)
        else:
            opts["display_mode"] = mode
    if "cell_overlay" in opts:
        overlay = normalize_rom3d_cell_overlay(opts["cell_overlay"])
        if overlay is None:
            opts.pop("cell_overlay", None)
        else:
            opts["cell_overlay"] = overlay
    for key in ("fit_to_card", "heatmap", "crosshair", "trail"):
        if key in opts:
            opts[key] = bool(opts[key])
    return opts


def _require_bool_option(opts: dict[str, Any], key: str, widget_type: str) -> None:
    if key in opts and not isinstance(opts[key], bool):
        raise ValueError(f"{widget_type} option {key!r} must be a boolean, got {opts[key]!r}.")


def _validate_nullable_enum_option(
    opts: dict[str, Any],
    key: str,
    widget_type: str,
    normalizer: Callable[[object], str | None],
    valid_values: Sequence[str],
) -> None:
    if key not in opts:
        return
    raw = opts[key]
    if raw is None:
        opts.pop(key, None)
        return
    normalized = normalizer(raw)
    if normalized is None:
        raise ValueError(
            f"{widget_type} option {key!r} must be one of {list(valid_values)}, got {raw!r}."
        )
    opts[key] = normalized


def validate_rom_card_options(widget_type: str, opts: dict[str, Any]) -> dict[str, Any]:
    """Strictly validate MCP-supplied options for ``rom2d`` and ``rom3d`` widgets.

    Does not inject defaults for omitted keys; explicit ``None`` clears nullable
    mode keys (``display_mode`` / ``cell_overlay``) back to their default behavior.
    """
    if widget_type == "rom2d":
        _validate_nullable_enum_option(
            opts, "display_mode", "rom2d", normalize_rom2d_display_mode, ROM2D_DISPLAY_MODES
        )
        for key in ("fit_to_card", "crosshair"):
            _require_bool_option(opts, key, "rom2d")
        return opts

    if widget_type == "rom3d":
        _validate_nullable_enum_option(
            opts, "display_mode", "rom3d", normalize_rom3d_display_mode, ROM3D_DISPLAY_MODES
        )
        _validate_nullable_enum_option(
            opts, "cell_overlay", "rom3d", normalize_rom3d_cell_overlay, ROM3D_CELL_OVERLAY_MODES
        )
        for key in ("fit_to_card", "heatmap", "crosshair", "trail"):
            _require_bool_option(opts, key, "rom3d")
        return opts

    return opts


__all__ = [
    "ROM2D_DISPLAY_MODES",
    "ROM3D_CELL_OVERLAY_MODES",
    "ROM3D_DISPLAY_MODES",
    "Rom2DDisplayMode",
    "Rom3DCellOverlayMode",
    "Rom3DDisplayMode",
    "is_discrete_axis",
    "is_discrete_x_axis",
    "normalize_rom2d_display_mode",
    "normalize_rom3d_cell_overlay",
    "normalize_rom3d_display_mode",
    "sanitize_rom2d_options",
    "sanitize_rom3d_options",
    "validate_rom_card_options",
    "x_axis_metadata",
]
