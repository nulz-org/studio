"""Table math, interpolation, extrapolation, smoothing, clipboard, and diff ops."""

from __future__ import annotations

import csv
import io
import math
import re
from dataclasses import dataclass
from typing import TYPE_CHECKING, Literal

from nulz.rom.ops_compare import (
    CompareTableStatus,
    FeatureCompareSummary,
    ParamCompareInfo,
    compare_table_availability,
    compare_table_status,
    compute_compare_counts,
    compute_feature_compare_summary,
    format_delta_value,
    read_compare_axis_values,
    read_param_compare_info,
)
from nulz.rom.ops_view import (
    TableDiffSummary,
    TableViewMode,
    _compute_cross_rom_diff_summary,
    compute_diff_summary,
    compute_stock_diff_table_count,
    compute_view_matrix,
)

if TYPE_CHECKING:
    from collections.abc import Iterable

    from nulz.rom.engine import RomSession
    from nulz.rom.scaling import ScalingDef

Scope = Literal["cell", "row", "table"]

_PCLINK_RE = re.compile(
    r"^\s*(?P<op>[=+\-*/%])?\s*"
    r"(?P<val>[+-]?(?:0[xX][0-9a-fA-F]+|(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?))\s*"
    r"(?P<pct>%)?\s*(?P<scope>[crtCRT])?\s*$"
)


def _parse_numeric_token(token: str, *, scaling: ScalingDef | None = None) -> float:
    tok = token.strip()
    if scaling is not None and (scaling.has_percent_suffix or tok.endswith("%")):
        try:
            return scaling.parse_display_value(tok)
        except OverflowError as exc:
            raise ValueError(f"numeric literal out of range: {token!r}") from exc
    try:
        if tok.startswith(("0x", "0X", "+0x", "+0X", "-0x", "-0X")):
            val = float(int(tok, 16))
        else:
            val = float(tok)
    except OverflowError as exc:
        raise ValueError(f"numeric literal out of range: {token!r}") from exc
    if not math.isfinite(val):
        raise ValueError(f"non-finite numeric literal: {token!r}")
    return val


@dataclass(frozen=True)
class PclinkExpr:
    """Parsed PCLink math expression such as ``+1.5``, ``-5%``, ``*1.02r``, ``=14.7t``."""

    op: str  # "=", "+", "-", "*", "/", "%"
    value: float
    scope: Scope = "cell"
    raw: str = ""

    def evaluate(self, current: float) -> float:
        if self.op == "=":
            return self.value
        if self.op == "+":
            return current + self.value
        if self.op == "-":
            return current - self.value
        if self.op == "*":
            return current * self.value
        if self.op == "/":
            if self.value == 0.0:
                raise ZeroDivisionError("division by zero in math expression")
            return current / self.value
        if self.op == "%":
            return current * (1.0 + self.value / 100.0)
        raise ValueError(f"unsupported operator {self.op!r}")


_SCOPE_MAP: dict[str, Scope] = {"c": "cell", "r": "row", "t": "table"}


def parse_pclink_expr(text: str) -> PclinkExpr:
    """Parse a table math expression (``=+-*/%`` with optional ``c``/``r``/``t`` scope)."""
    match = _PCLINK_RE.match(text)
    if match is None:
        raise ValueError(f"invalid math expression {text!r}; expected [=+-*/%]<number>[%][c|r|t]")
    op = match.group("op")
    raw_val_tok = match.group("val")
    val = _parse_numeric_token(raw_val_tok)
    has_pct = bool(match.group("pct"))
    scope_char = (match.group("scope") or "c").lower()
    scope: Scope = _SCOPE_MAP[scope_char]

    if has_pct:
        if op == "%":
            raise ValueError(f"duplicate '%' operator in {text!r}")
        if op == "-":
            if raw_val_tok.startswith(("-", "+")):
                raise ValueError(f"ambiguous sign with '%' in {text!r}")
            val = -val
        elif op not in ("+", None):
            raise ValueError(f"percent suffix is incompatible with operator {op!r}")
        op = "%"
    elif op is None:
        op = "="
    elif op == "/" and val == 0.0:
        raise ZeroDivisionError("division by zero in math expression")

    return PclinkExpr(op=op, value=val, scope=scope, raw=text.strip())


def _expand_scope(
    session: RomSession,
    table_id: str,
    cells: Iterable[tuple[int, int]],
    scope: Scope,
) -> list[tuple[int, int]]:
    tbl = session.table(table_id)
    selected = sorted(set(cells))
    if scope == "table":
        return [(r, c) for r in range(tbl.rows) for c in range(tbl.cols)]
    if scope == "row":
        rows = sorted({r for r, _c in selected})
        return [(r, c) for r in rows for c in range(tbl.cols)]
    return selected


def preview_pclink_math(
    session: RomSession,
    table_id: str,
    cells: Iterable[tuple[int, int]],
    expr_text: str,
) -> dict[tuple[int, int], tuple[float, float]]:
    """Return ``{(r, c): (before, after)}`` without modifying the session."""
    parsed = parse_pclink_expr(expr_text)
    targets = _expand_scope(session, table_id, cells, parsed.scope)
    preview: dict[tuple[int, int], tuple[float, float]] = {}
    for r, c in targets:
        before = session.read_cell(table_id, r, c)
        after = parsed.evaluate(before)
        preview[(r, c)] = (before, after)
    return preview


def apply_pclink_math(
    session: RomSession,
    table_id: str,
    cells: Iterable[tuple[int, int]],
    expr_text: str,
) -> int:
    """Apply a PCLink math expression as one atomic undoable transaction."""
    parsed = parse_pclink_expr(expr_text)
    preview = preview_pclink_math(session, table_id, cells, expr_text)
    if not preview:
        return 0
    updates = {coord: after for coord, (_before, after) in preview.items() if math.isfinite(after)}
    if not updates:
        return 0
    changed = session.write_table_cells(table_id, updates, label=f"Math {parsed.raw}")
    return len(updates) if changed else 0


def fill_selection(
    session: RomSession,
    table_id: str,
    cells: Iterable[tuple[int, int]],
    value: float,
) -> bool:
    updates = {(r, c): float(value) for r, c in set(cells)}
    if not updates:
        return False
    return session.write_table_cells(table_id, updates, label=f"Fill {value:g}")


def nudge_selection(
    session: RomSession,
    table_id: str,
    cells: Iterable[tuple[int, int]],
    *,
    steps: int = 1,
    coarse: bool = False,
) -> bool:
    scaling = session.active_scaling(table_id)
    step = scaling.coarse_step() if coarse else scaling.fine_step()
    delta = step * float(steps)
    updates: dict[tuple[int, int], float] = {}
    for r, c in set(cells):
        cur = session.read_cell(table_id, r, c)
        if math.isfinite(cur):
            nxt = cur + delta
            if math.isfinite(nxt):
                updates[(r, c)] = nxt
    if not updates:
        return False
    return session.write_table_cells(table_id, updates, label=f"Nudge {delta:+g}")


def _numeric_coords(session: RomSession, table_id: str, axis: Literal["x", "y"]) -> list[float]:
    tbl = session.table(table_id)
    expected_len = tbl.cols if axis == "x" else tbl.rows
    raw_vals = session.read_axis_values(table_id, axis)
    if len(raw_vals) != expected_len:
        return [float(i) for i in range(expected_len)]
    try:
        nums = [float(v) for v in raw_vals]
    except (TypeError, ValueError):
        return [float(i) for i in range(expected_len)]
    if len(nums) >= 2 and all(math.isfinite(v) for v in nums) and nums[0] != nums[-1]:
        is_asc = all(nums[i] <= nums[i + 1] for i in range(len(nums) - 1))
        is_desc = all(nums[i] >= nums[i + 1] for i in range(len(nums) - 1))
        if is_asc or is_desc:
            return nums
    return [float(i) for i in range(expected_len)]


def interpolate_horizontal(
    session: RomSession,
    table_id: str,
    cells: Iterable[tuple[int, int]],
) -> bool:
    """Linearly interpolate each selected row between its leftmost and rightmost selected column."""
    by_row: dict[int, list[int]] = {}
    for r, c in cells:
        by_row.setdefault(r, []).append(c)
    x_coords = _numeric_coords(session, table_id, "x")
    updates: dict[tuple[int, int], float] = {}
    for r, cols in by_row.items():
        cols_sorted = sorted(set(cols))
        if len(cols_sorted) < 3:
            continue
        c0, c1 = cols_sorted[0], cols_sorted[-1]
        v0 = session.read_cell(table_id, r, c0)
        v1 = session.read_cell(table_id, r, c1)
        if not (math.isfinite(v0) and math.isfinite(v1)):
            continue
        span = x_coords[c1] - x_coords[c0]
        for c in cols_sorted[1:-1]:
            t = (x_coords[c] - x_coords[c0]) / span if abs(span) > 1e-12 else (c - c0) / (c1 - c0)
            updates[(r, c)] = v0 + t * (v1 - v0)
    if not updates:
        return False
    return session.write_table_cells(table_id, updates, label="Interpolate horizontal")


def interpolate_vertical(
    session: RomSession,
    table_id: str,
    cells: Iterable[tuple[int, int]],
) -> bool:
    """Linearly interpolate each selected column between its top and bottom selected row."""
    by_col: dict[int, list[int]] = {}
    for r, c in cells:
        by_col.setdefault(c, []).append(r)
    y_coords = _numeric_coords(session, table_id, "y")
    updates: dict[tuple[int, int], float] = {}
    for c, rows in by_col.items():
        rows_sorted = sorted(set(rows))
        if len(rows_sorted) < 3:
            continue
        r0, r1 = rows_sorted[0], rows_sorted[-1]
        v0 = session.read_cell(table_id, r0, c)
        v1 = session.read_cell(table_id, r1, c)
        if not (math.isfinite(v0) and math.isfinite(v1)):
            continue
        span = y_coords[r1] - y_coords[r0]
        for r in rows_sorted[1:-1]:
            t = (y_coords[r] - y_coords[r0]) / span if abs(span) > 1e-12 else (r - r0) / (r1 - r0)
            updates[(r, c)] = v0 + t * (v1 - v0)
    if not updates:
        return False
    return session.write_table_cells(table_id, updates, label="Interpolate vertical")


def interpolate_2d(
    session: RomSession,
    table_id: str,
    cells: Iterable[tuple[int, int]],
) -> bool:
    """Bilinearly interpolate a rectangular selection from its 4 corners."""
    cell_set = set(cells)
    if not cell_set:
        return False
    rows = sorted({r for r, _c in cell_set})
    cols = sorted({c for _r, c in cell_set})
    if len(rows) < 2 and len(cols) < 2:
        return False
    if len(rows) == 1:
        return interpolate_horizontal(session, table_id, cell_set)
    if len(cols) == 1:
        return interpolate_vertical(session, table_id, cell_set)

    r0, r1 = rows[0], rows[-1]
    c0, c1 = cols[0], cols[-1]
    v00 = session.read_cell(table_id, r0, c0)
    v01 = session.read_cell(table_id, r0, c1)
    v10 = session.read_cell(table_id, r1, c0)
    v11 = session.read_cell(table_id, r1, c1)
    if not all(math.isfinite(v) for v in (v00, v01, v10, v11)):
        return False
    x_coords = _numeric_coords(session, table_id, "x")
    y_coords = _numeric_coords(session, table_id, "y")
    x_span = x_coords[c1] - x_coords[c0]
    y_span = y_coords[r1] - y_coords[r0]

    updates: dict[tuple[int, int], float] = {}
    for r, c in cell_set:
        if (r, c) in ((r0, c0), (r0, c1), (r1, c0), (r1, c1)):
            continue
        tx = (x_coords[c] - x_coords[c0]) / x_span if abs(x_span) > 1e-12 else (c - c0) / (c1 - c0)
        ty = (y_coords[r] - y_coords[r0]) / y_span if abs(y_span) > 1e-12 else (r - r0) / (r1 - r0)
        top = v00 + tx * (v01 - v00)
        bot = v10 + tx * (v11 - v10)
        updates[(r, c)] = top + ty * (bot - top)
    return bool(updates) and session.write_table_cells(table_id, updates, label="Interpolate 2D")


def extrapolate_horizontal(
    session: RomSession,
    table_id: str,
    cells: Iterable[tuple[int, int]],
) -> bool:
    """Linearly extrapolate along each selected row from its first two columns."""
    by_row: dict[int, list[int]] = {}
    for r, c in cells:
        by_row.setdefault(r, []).append(c)
    x_coords = _numeric_coords(session, table_id, "x")
    updates: dict[tuple[int, int], float] = {}
    for r, cols in by_row.items():
        cols_sorted = sorted(set(cols))
        if len(cols_sorted) < 3:
            continue
        c0, c1 = cols_sorted[0], cols_sorted[1]
        v0 = session.read_cell(table_id, r, c0)
        v1 = session.read_cell(table_id, r, c1)
        if not (math.isfinite(v0) and math.isfinite(v1)):
            continue
        dx = x_coords[c1] - x_coords[c0]
        slope = (v1 - v0) / dx if abs(dx) > 1e-12 else (v1 - v0) / (c1 - c0)
        for c in cols_sorted[2:]:
            step = (x_coords[c] - x_coords[c0]) if abs(dx) > 1e-12 else float(c - c0)
            updates[(r, c)] = v0 + slope * step
    if not updates:
        return False
    return session.write_table_cells(table_id, updates, label="Extrapolate horizontal")


def extrapolate_vertical(
    session: RomSession,
    table_id: str,
    cells: Iterable[tuple[int, int]],
) -> bool:
    """Linearly extrapolate along each selected column from its first two rows."""
    by_col: dict[int, list[int]] = {}
    for r, c in cells:
        by_col.setdefault(c, []).append(r)
    y_coords = _numeric_coords(session, table_id, "y")
    updates: dict[tuple[int, int], float] = {}
    for c, rows in by_col.items():
        rows_sorted = sorted(set(rows))
        if len(rows_sorted) < 3:
            continue
        r0, r1 = rows_sorted[0], rows_sorted[1]
        v0 = session.read_cell(table_id, r0, c)
        v1 = session.read_cell(table_id, r1, c)
        if not (math.isfinite(v0) and math.isfinite(v1)):
            continue
        dy = y_coords[r1] - y_coords[r0]
        slope = (v1 - v0) / dy if abs(dy) > 1e-12 else (v1 - v0) / (r1 - r0)
        for r in rows_sorted[2:]:
            step = (y_coords[r] - y_coords[r0]) if abs(dy) > 1e-12 else float(r - r0)
            updates[(r, c)] = v0 + slope * step
    if not updates:
        return False
    return session.write_table_cells(table_id, updates, label="Extrapolate vertical")


def smooth_selection(
    session: RomSession,
    table_id: str,
    cells: Iterable[tuple[int, int]],
) -> bool:
    """Apply a 3x3 Gaussian-like weighted kernel [[1,2,1],[2,4,2],[1,2,1]] to selected cells."""
    cell_set = set(cells)
    if not cell_set:
        return False
    tbl = session.table(table_id)
    matrix = session.read_table_matrix(table_id)
    kernel = (
        (-1, -1, 1.0),
        (-1, 0, 2.0),
        (-1, 1, 1.0),
        (0, -1, 2.0),
        (0, 0, 4.0),
        (0, 1, 2.0),
        (1, -1, 1.0),
        (1, 0, 2.0),
        (1, 1, 1.0),
    )
    updates: dict[tuple[int, int], float] = {}
    for r, c in cell_set:
        if not math.isfinite(matrix[r][c]):
            continue
        w_sum = 0.0
        v_sum = 0.0
        for dr, dc, weight in kernel:
            nr, nc = r + dr, c + dc
            if 0 <= nr < tbl.rows and 0 <= nc < tbl.cols:
                nb_val = matrix[nr][nc]
                if math.isfinite(nb_val):
                    v_sum += nb_val * weight
                    w_sum += weight
        if w_sum > 0:
            updates[(r, c)] = v_sum / w_sum
    if not updates:
        return False
    return session.write_table_cells(table_id, updates, label="Smooth 3x3")


def interpolate_axis(
    session: RomSession,
    table_id: str,
    axis: Literal["x", "y"],
    indices: Iterable[int],
) -> bool:
    """Linearly interpolate ROM axis breakpoints between the first and last index."""
    raw_indices = list(indices)
    for item in raw_indices:
        if isinstance(item, bool) or not isinstance(item, int):
            raise TypeError(f"axis index must be an integer, got {item!r}")
    idx_sorted = sorted(set(raw_indices))
    if len(idx_sorted) < 3:
        return False
    values = session.read_axis_values(table_id, axis)
    i0, i1 = idx_sorted[0], idx_sorted[-1]
    if i0 < 0 or i1 >= len(values):
        raise IndexError(f"axis indices [{i0}..{i1}] out of range 0..{len(values) - 1}")
    v0 = float(values[i0])
    v1 = float(values[i1])
    if not (math.isfinite(v0) and math.isfinite(v1)):
        return False
    updates: dict[int, float] = {}
    for idx in idx_sorted[1:-1]:
        t = (idx - i0) / (i1 - i0)
        val = v0 + t * (v1 - v0)
        if math.isfinite(val):
            updates[idx] = val
    if not updates:
        return False
    return session.write_axis_values(
        table_id, axis, updates, label=f"Interpolate {axis.upper()} axis"
    )


def copy_selection_tsv(
    session: RomSession,
    table_id: str,
    cells: Iterable[tuple[int, int]],
    *,
    mode: TableViewMode = "current",
) -> str:
    """Format the bounding rectangle of ``cells`` as tab-separated engineering values."""
    cell_set = set(cells)
    if not cell_set:
        return ""
    scaling = session.active_scaling(table_id)
    rows = sorted({r for r, _c in cell_set})
    cols = sorted({c for _r, c in cell_set})
    r0, r1 = rows[0], rows[-1]
    c0, c1 = cols[0], cols[-1]
    if mode == "current":
        lines = [
            "\t".join(
                scaling.format_value(session.read_cell(table_id, r, c)) for c in range(c0, c1 + 1)
            )
            for r in range(r0, r1 + 1)
        ]
        return "\n".join(lines)
    mat = compute_view_matrix(session, table_id, mode)
    lines = []
    for r in range(r0, r1 + 1):
        row_tokens: list[str] = []
        for c in range(c0, c1 + 1):
            val = mat[r][c] if (r < len(mat) and c < len(mat[r])) else None
            if mode in ("delta", "pct_diff"):
                row_tokens.append(format_delta_value(val, scaling, mode=mode))
            else:
                row_tokens.append(scaling.format_value(val))
        lines.append("\t".join(row_tokens))
    return "\n".join(lines)


def _split_paste_row(line: str) -> list[str]:
    if "\t" in line:
        return line.split("\t")
    if "," in line:
        return line.split(",")
    return line.strip().split()


def paste_selection_tsv(
    session: RomSession,
    table_id: str,
    anchor: tuple[int, int],
    tsv_text: str,
) -> int:
    """Paste tab/comma/whitespace-separated numeric values starting at ``anchor``."""
    tbl = session.table(table_id)
    scaling = session.active_scaling(table_id)
    base_r, base_c = anchor
    raw_lines = tsv_text.splitlines()
    while raw_lines and not raw_lines[0].strip():
        raw_lines.pop(0)
    while raw_lines and not raw_lines[-1].strip():
        raw_lines.pop()
    updates: dict[tuple[int, int], float] = {}
    for dr, line in enumerate(raw_lines):
        if not line.strip():
            continue
        for dc, token in enumerate(_split_paste_row(line)):
            tok = token.strip()
            if not tok or tok == "--":
                continue
            r, c = base_r + dr, base_c + dc
            if 0 <= r < tbl.rows and 0 <= c < tbl.cols:
                updates[(r, c)] = _parse_numeric_token(tok, scaling=scaling)
    if not updates:
        return 0
    changed = session.write_table_cells(table_id, updates, label="Paste TSV")
    return len(updates) if changed else 0


def export_table_csv(session: RomSession, table_id: str) -> str:
    """Export a 3D/2D/1D table with its axis headers as RFC-4180 CSV."""
    tbl = session.table(table_id)
    scaling = session.active_scaling(table_id)
    x_scaling = session.active_axis_scaling(table_id, "x") if tbl.x_axis else None
    y_scaling = session.active_axis_scaling(table_id, "y") if tbl.y_axis else None
    x_vals = session.read_axis_values(table_id, "x")
    y_vals: list[float | str] = session.read_axis_values(table_id, "y") if tbl.is_3d else [tbl.name]
    matrix = session.read_table_matrix(table_id)

    buf = io.StringIO()
    writer = csv.writer(buf)
    y_name = tbl.y_axis.name if tbl.y_axis else "Row"
    x_name = tbl.x_axis.name if tbl.x_axis else "Col"
    corner = f"{y_name} \\ {x_name}"
    header = [
        corner,
        *[
            x_scaling.format_value(v)
            if (x_scaling is not None and isinstance(v, (int, float)))
            else str(v)
            for v in x_vals
        ],
    ]
    writer.writerow(header)
    for r, row_vals in enumerate(matrix):
        y_val = y_vals[r]
        y_label = (
            y_scaling.format_value(y_val)
            if (y_scaling is not None and isinstance(y_val, (int, float)))
            else str(y_val)
        )
        writer.writerow([y_label, *[scaling.format_value(v) for v in row_vals]])
    return buf.getvalue()


__all__ = [
    "CompareTableStatus",
    "FeatureCompareSummary",
    "ParamCompareInfo",
    "PclinkExpr",
    "Scope",
    "TableDiffSummary",
    "TableViewMode",
    "_compute_cross_rom_diff_summary",
    "_expand_scope",
    "_numeric_coords",
    "_parse_numeric_token",
    "apply_pclink_math",
    "compare_table_availability",
    "compare_table_status",
    "compute_compare_counts",
    "compute_diff_summary",
    "compute_feature_compare_summary",
    "compute_stock_diff_table_count",
    "compute_view_matrix",
    "copy_selection_tsv",
    "export_table_csv",
    "extrapolate_horizontal",
    "extrapolate_vertical",
    "fill_selection",
    "format_delta_value",
    "interpolate_2d",
    "interpolate_axis",
    "interpolate_horizontal",
    "interpolate_vertical",
    "nudge_selection",
    "parse_pclink_expr",
    "paste_selection_tsv",
    "preview_pclink_math",
    "read_compare_axis_values",
    "read_param_compare_info",
    "smooth_selection",
]
