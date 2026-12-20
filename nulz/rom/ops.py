"""Table math, interpolation, extrapolation, smoothing, clipboard, and diff ops."""

from __future__ import annotations

import csv
from dataclasses import dataclass
import io
import math
import re
from typing import Iterable, Literal

from nulz.rom.defs import ScalingDef
from nulz.rom.engine import RomSession, match_compatible_scaling

Scope = Literal["cell", "row", "table"]
TableViewMode = Literal["current", "compare", "delta", "pct_diff"]

_PCLINK_RE = re.compile(
    r"^\s*(?P<op>[=+\-*/%])?\s*(?P<val>[+-]?(?:0[xX][0-9a-fA-F]+|(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?))\s*(?P<pct>%)?\s*(?P<scope>[crtCRT])?\s*$"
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


def parse_pclink_expr(text: str) -> PclinkExpr:
    """Parse a table math expression (``=+-*/%`` with optional ``c``/``r``/``t`` scope).

    Examples:
    - ``14.7`` or ``=14.7`` -> set selected cells to 14.7
    - ``+1.5`` / ``-0.5`` -> add/subtract 1.5 / 0.5
    - ``*1.05`` / ``/1.05`` -> multiply/divide by 1.05
    - ``%5`` / ``%-3`` / ``+5%`` / ``-3%`` -> scale by +5% / -3%
    - trailing ``c`` (cells), ``r`` (selected rows), ``t`` (entire table)
    """
    match = _PCLINK_RE.match(text)
    if match is None:
        raise ValueError(
            f"invalid math expression {text!r}; "
            "expected [=+-*/%]<number>[%][c|r|t]"
        )
    op = match.group("op")
    raw_val_tok = match.group("val")
    val = _parse_numeric_token(raw_val_tok)
    has_pct = bool(match.group("pct"))
    scope_char = (match.group("scope") or "c").lower()
    scope: Scope = {"c": "cell", "r": "row", "t": "table"}[scope_char]

    if has_pct:
        if op == "%":
            raise ValueError(f"duplicate '%' operator in {text!r}")
        if op == "-":
            if raw_val_tok.startswith(("-", "+")):
                raise ValueError(f"ambiguous sign with '%' in {text!r}")
            val = -val
        elif op in ("+", None):
            pass
        else:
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
    updates = {
        coord: after
        for coord, (_before, after) in preview.items()
        if math.isfinite(after)
    }
    if not updates:
        return 0
    changed = session.write_table_cells(
        table_id, updates, label=f"Math {parsed.raw}"
    )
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
    return session.write_table_cells(
        table_id, updates, label=f"Fill {value:g}"
    )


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
    return session.write_table_cells(
        table_id, updates, label=f"Nudge {delta:+g}"
    )


def _numeric_coords(
    session: RomSession, table_id: str, axis: Literal["x", "y"]
) -> list[float]:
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
        # Verify monotonic non-degenerate span.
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
            t = (
                (x_coords[c] - x_coords[c0]) / span
                if abs(span) > 1e-12
                else (c - c0) / (c1 - c0)
            )
            updates[(r, c)] = v0 + t * (v1 - v0)
    if not updates:
        return False
    return session.write_table_cells(
        table_id, updates, label="Interpolate horizontal"
    )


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
            t = (
                (y_coords[r] - y_coords[r0]) / span
                if abs(span) > 1e-12
                else (r - r0) / (r1 - r0)
            )
            updates[(r, c)] = v0 + t * (v1 - v0)
    if not updates:
        return False
    return session.write_table_cells(
        table_id, updates, label="Interpolate vertical"
    )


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
        tx = (
            (x_coords[c] - x_coords[c0]) / x_span
            if abs(x_span) > 1e-12
            else (c - c0) / (c1 - c0)
        )
        ty = (
            (y_coords[r] - y_coords[r0]) / y_span
            if abs(y_span) > 1e-12
            else (r - r0) / (r1 - r0)
        )
        top = v00 + tx * (v01 - v00)
        bot = v10 + tx * (v11 - v10)
        updates[(r, c)] = top + ty * (bot - top)
    if not updates:
        return False
    return session.write_table_cells(
        table_id, updates, label="Interpolate 2D"
    )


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
    return session.write_table_cells(
        table_id, updates, label="Extrapolate horizontal"
    )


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
    return session.write_table_cells(
        table_id, updates, label="Extrapolate vertical"
    )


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
        (-1, -1, 1.0), (-1, 0, 2.0), (-1, 1, 1.0),
        (0, -1, 2.0),  (0, 0, 4.0),  (0, 1, 2.0),
        (1, -1, 1.0),  (1, 0, 2.0),  (1, 1, 1.0),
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
        raise IndexError(
            f"axis indices [{i0}..{i1}] out of range 0..{len(values) - 1}"
        )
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
    lines: list[str] = []
    for r in range(r0, r1 + 1):
        row_items = [
            scaling.format_value(session.read_cell(table_id, r, c))
            for c in range(c0, c1 + 1)
        ]
        lines.append("\t".join(row_items))
    return "\n".join(lines)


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
        if "\t" in line:
            tokens = line.split("\t")
        elif "," in line:
            tokens = line.split(",")
        else:
            tokens = line.strip().split()
        for dc, token in enumerate(tokens):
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
    y_vals = session.read_axis_values(table_id, "y") if tbl.is_3d else [tbl.name]
    matrix = session.read_table_matrix(table_id)

    buf = io.StringIO()
    writer = csv.writer(buf)
    corner = f"{tbl.y_axis.name if tbl.y_axis else 'Row'} \\ {tbl.x_axis.name if tbl.x_axis else 'Col'}"
    header = [corner] + [
        (x_scaling.format_value(v) if (x_scaling and isinstance(v, (int, float))) else str(v))
        for v in x_vals
    ]
    writer.writerow(header)
    for r, row_vals in enumerate(matrix):
        y_label = (
            y_scaling.format_value(y_vals[r])
            if (y_scaling and isinstance(y_vals[r], (int, float)))
            else str(y_vals[r])
        )
        writer.writerow([y_label] + [scaling.format_value(v) for v in row_vals])
    return buf.getvalue()


def compute_view_matrix(
    session: RomSession,
    table_id: str,
    mode: TableViewMode,
    *,
    compare_fallback_stock: bool = True,
) -> list[list[float | None]]:
    """Return cell values for ``current``, ``compare``, ``delta``, or ``pct_diff`` view."""
    tbl = session.table(table_id)
    if tbl.is_switch or tbl.is_bitwise or tbl.storage_type == "bloblist":
        return [[None for _ in range(tbl.cols)] for _ in range(tbl.rows)]
    current = session.read_table_matrix(table_id, source="current")
    if mode == "current":
        return [[val for val in row] for row in current]
    baseline: list[list[float | None]] | None = None
    if session.compare_session is not None:
        matched = session.find_compare_table(table_id)
        if matched is None:
            return [[None for _ in row] for row in current]
        other_sess, other_tbl = matched
        if other_tbl.is_switch or other_tbl.is_bitwise or other_tbl.storage_type == "bloblist":
            return [[None for _ in row] for row in current]
        target_sc = session.active_scaling(table_id)
        other_sc = match_compatible_scaling(
            other_tbl.available_scalings,
            other_sess.active_scaling(other_tbl.id),
            target_sc,
        )
        if other_sc is None:
            return [[None for _ in row] for row in current]
        try:
            other_mat = other_sess.read_table_matrix(
                other_tbl.id, source="current", scaling=other_sc
            )
        except (IndexError, ValueError):
            return [[None for _ in row] for row in current]
        baseline = []
        for r, cur_row in enumerate(current):
            brow: list[float | None] = []
            for c in range(len(cur_row)):
                if r < len(other_mat) and c < len(other_mat[r]):
                    val = other_mat[r][c]
                    brow.append(val if math.isfinite(val) else None)
                else:
                    brow.append(None)
            baseline.append(brow)
    elif session.compare_bytes is not None:
        try:
            raw_base = session.read_table_matrix(table_id, source="compare")
            baseline = [[v for v in row] for row in raw_base]
        except (IndexError, ValueError):
            return [[None for _ in row] for row in current]
    elif compare_fallback_stock:
        raw_base = session.read_table_matrix(table_id, source="stock")
        baseline = [[v for v in row] for row in raw_base]
    else:
        return [[None for _ in row] for row in current]

    if mode == "compare":
        return [[val for val in row] for row in baseline]
    out: list[list[float | None]] = []
    for cur_row, base_row in zip(current, baseline):
        row_out: list[float | None] = []
        for cur_v, base_v in zip(cur_row, base_row):
            if base_v is None or not (math.isfinite(cur_v) and math.isfinite(base_v)):
                row_out.append(None)
                continue
            if mode == "delta":
                delta = cur_v - base_v
                row_out.append(delta if math.isfinite(delta) else None)
            elif mode == "pct_diff":
                delta = cur_v - base_v
                if abs(base_v) < 1e-12:
                    row_out.append(0.0 if abs(delta) < 1e-12 else None)
                else:
                    pct = (delta / abs(base_v)) * 100.0
                    row_out.append(pct if math.isfinite(pct) else None)
            else:
                raise ValueError(f"unsupported view mode: {mode!r}")
        out.append(row_out)
    return out


@dataclass(frozen=True)
class TableDiffSummary:
    table_id: str
    name: str
    category: str
    type: str
    changed_cells: int
    total_cells: int
    min_delta: float | None
    max_delta: float | None
    mean_delta: float | None


def _compute_cross_rom_diff_summary(session: RomSession) -> list[TableDiffSummary]:
    """Compare every table in ``session`` against its name-matched counterpart in ``compare_session``."""
    summaries: list[TableDiffSummary] = []
    for tbl in session.definition.tables:
        matched = session.find_compare_table(tbl.id)
        if matched is None:
            continue
        other_sess, other_tbl = matched
        if tbl.is_switch and other_tbl.is_switch:
            try:
                cur_name, cur_raw = session.read_switch_state(tbl.id)
                oth_name, oth_raw = other_sess.read_switch_state(other_tbl.id)
            except (IndexError, ValueError):
                continue
            if cur_name is not None and oth_name is not None:
                differs = cur_name.casefold() != oth_name.casefold()
            elif (cur_name is None) != (oth_name is None):
                differs = True
            else:
                differs = cur_raw != oth_raw
            if differs:
                summaries.append(
                    TableDiffSummary(
                        table_id=tbl.id,
                        name=tbl.name,
                        category=tbl.category,
                        type=tbl.type,
                        changed_cells=1,
                        total_cells=1,
                        min_delta=None,
                        max_delta=None,
                        mean_delta=None,
                    )
                )
            continue
        if tbl.is_bitwise and other_tbl.is_bitwise:
            try:
                cur_bits = session.read_bitwise_state(tbl.id)
                oth_bits = other_sess.read_bitwise_state(other_tbl.id)
            except (IndexError, ValueError):
                continue
            cur_cf = {k.casefold(): v for k, v in cur_bits.items()}
            oth_cf = {k.casefold(): v for k, v in oth_bits.items()}
            common_keys = set(cur_cf) & set(oth_cf)
            changed_n = sum(1 for k in common_keys if cur_cf[k] != oth_cf[k])
            if changed_n:
                summaries.append(
                    TableDiffSummary(
                        table_id=tbl.id,
                        name=tbl.name,
                        category=tbl.category,
                        type=tbl.type,
                        changed_cells=changed_n,
                        total_cells=max(1, len(common_keys)),
                        min_delta=None,
                        max_delta=None,
                        mean_delta=None,
                    )
                )
            continue
        if (
            not tbl.is_switch
            and not tbl.is_bitwise
            and not other_tbl.is_switch
            and not other_tbl.is_bitwise
            and tbl.storage_type == "bloblist"
            and other_tbl.storage_type == "bloblist"
        ):
            try:
                cur_raw = session.read_table_raw_bytes(tbl.id, source="current")
                oth_raw = other_sess.read_table_raw_bytes(other_tbl.id, source="current")
            except (IndexError, ValueError):
                continue
            if cur_raw != oth_raw:
                summaries.append(
                    TableDiffSummary(
                        table_id=tbl.id,
                        name=tbl.name,
                        category=tbl.category,
                        type=tbl.type,
                        changed_cells=1,
                        total_cells=1,
                        min_delta=None,
                        max_delta=None,
                        mean_delta=None,
                    )
                )
            continue
        if (
            tbl.is_switch
            or tbl.is_bitwise
            or tbl.storage_type == "bloblist"
            or other_tbl.is_switch
            or other_tbl.is_bitwise
            or other_tbl.storage_type == "bloblist"
        ):
            continue
        target_sc = session.active_scaling(tbl.id)
        other_sc = match_compatible_scaling(
            other_tbl.available_scalings,
            other_sess.active_scaling(other_tbl.id),
            target_sc,
        )
        if other_sc is None:
            continue
        try:
            cur_mat = session.read_table_matrix(tbl.id, source="current")
            oth_mat = other_sess.read_table_matrix(
                other_tbl.id, source="current", scaling=other_sc
            )
        except (IndexError, ValueError):
            continue
        rows = min(len(cur_mat), len(oth_mat))
        cols = min(len(cur_mat[0]) if cur_mat else 0, len(oth_mat[0]) if oth_mat else 0)
        deltas: list[float] = []
        changed_n = 0
        for r in range(rows):
            for c in range(cols):
                cv = cur_mat[r][c]
                ov = oth_mat[r][c]
                c_fin = math.isfinite(cv)
                o_fin = math.isfinite(ov)
                if not (c_fin and o_fin):
                    if c_fin != o_fin or (not (math.isnan(cv) and math.isnan(ov)) and cv != ov):
                        changed_n += 1
                    continue
                d = cv - ov
                if abs(d) > 1e-9:
                    changed_n += 1
                    deltas.append(d)
        # Account for non-overlapping cells symmetrically when table dimensions differ.
        total_cur = tbl.rows * tbl.cols
        total_oth = other_tbl.rows * other_tbl.cols
        overlap = rows * cols
        shape_extra = (total_cur - overlap) + (total_oth - overlap)
        union_cells = total_cur + total_oth - overlap
        if shape_extra > 0:
            changed_n += shape_extra
        if changed_n:
            summaries.append(
                TableDiffSummary(
                    table_id=tbl.id,
                    name=tbl.name,
                    category=tbl.category,
                    type=tbl.type,
                    changed_cells=changed_n,
                    total_cells=max(1, union_cells),
                    min_delta=min(deltas) if deltas else None,
                    max_delta=max(deltas) if deltas else None,
                    mean_delta=(sum(deltas) / len(deltas)) if deltas else None,
                )
            )
    return summaries


def compute_diff_summary(
    session: RomSession,
    *,
    against: Literal["stock", "compare"] = "stock",
) -> list[TableDiffSummary]:
    """Summarize every table whose current values differ from ``stock`` or ``compare``."""
    if against == "compare":
        if session.compare_session is not None:
            return _compute_cross_rom_diff_summary(session)
        if session.compare_bytes is None:
            return []
    base_buf = session.stock_bytes if against == "stock" else session.compare_bytes
    assert base_buf is not None
    cur_len = len(session.working)
    base_len = len(base_buf)
    summaries: list[TableDiffSummary] = []
    from nulz.rom.engine import (
        _UNSIGNED_SPEC,
        _table_effective_bit_mask,
        _unpack_scalar,
    )
    import struct as _struct

    for tbl in session.definition.tables:
        if tbl.is_multi_segment_switch:
            valid_regions = [
                (addr, seg_len)
                for addr, seg_len in tbl.switch_regions
                if 0 <= addr and addr + seg_len <= cur_len and addr + seg_len <= base_len
            ]
            if valid_regions and any(
                session.working[addr : addr + seg_len] != base_buf[addr : addr + seg_len]
                for addr, seg_len in valid_regions
            ):
                summaries.append(
                    TableDiffSummary(
                        table_id=tbl.id,
                        name=tbl.name,
                        category=tbl.category,
                        type=tbl.type,
                        changed_cells=1,
                        total_cells=1,
                        min_delta=None,
                        max_delta=None,
                        mean_delta=None,
                    )
                )
            continue
        byte_len = tbl.byte_length
        valid_addrs = [
            addr
            for addr in tbl.all_addresses
            if 0 <= addr and addr + byte_len <= cur_len and addr + byte_len <= base_len
        ]
        if not valid_addrs:
            continue
        eff_mask = _table_effective_bit_mask(tbl)
        if tbl.is_switch or tbl.is_bitwise or tbl.storage_type == "bloblist":
            if eff_mask is not None:
                u_fmt = _UNSIGNED_SPEC[(tbl.element_width, tbl.endian)]
                differs_any = any(
                    (int(_struct.unpack_from(u_fmt, session.working, addr)[0]) & eff_mask)
                    != (int(_struct.unpack_from(u_fmt, base_buf, addr)[0]) & eff_mask)
                    for addr in valid_addrs
                )
            else:
                differs_any = any(
                    session.working[addr : addr + byte_len]
                    != base_buf[addr : addr + byte_len]
                    for addr in valid_addrs
                )
            if differs_any:
                summaries.append(
                    TableDiffSummary(
                        table_id=tbl.id,
                        name=tbl.name,
                        category=tbl.category,
                        type=tbl.type,
                        changed_cells=1,
                        total_cells=1,
                        min_delta=None,
                        max_delta=None,
                        mean_delta=None,
                    )
                )
            continue

        if all(
            session.working[addr : addr + byte_len]
            == base_buf[addr : addr + byte_len]
            for addr in valid_addrs
        ):
            continue

        scaling = session.active_scaling(tbl.id)
        deltas: list[float] = []
        changed_coords: set[tuple[int, int]] = set()
        total = tbl.rows * tbl.cols
        width = tbl.element_width
        for r in range(tbl.rows):
            for c in range(tbl.cols):
                idx = tbl.storage_index(r, c)
                diff_addr: int | None = None
                for addr in valid_addrs:
                    off = addr + idx * width
                    if tbl.bit_mask is not None:
                        if _unpack_scalar(
                            session.working, off, tbl.storage_type, tbl.endian, tbl.bit_mask
                        ) != _unpack_scalar(
                            base_buf, off, tbl.storage_type, tbl.endian, tbl.bit_mask
                        ):
                            diff_addr = addr
                            break
                    else:
                        if session.working[off : off + width] != base_buf[off : off + width]:
                            diff_addr = addr
                            break
                if diff_addr is not None:
                    changed_coords.add((r, c))
                    off = diff_addr + idx * width
                    try:
                        cur_raw = _unpack_scalar(
                            session.working, off, tbl.storage_type, tbl.endian, tbl.bit_mask
                        )
                        base_raw = _unpack_scalar(
                            base_buf, off, tbl.storage_type, tbl.endian, tbl.bit_mask
                        )
                        d = scaling.raw_to_eng(cur_raw) - scaling.raw_to_eng(base_raw)
                        if math.isfinite(d):
                            deltas.append(d)
                    except (ZeroDivisionError, ValueError, OverflowError, IndexError):
                        pass
        if changed_coords:
            summaries.append(
                TableDiffSummary(
                    table_id=tbl.id,
                    name=tbl.name,
                    category=tbl.category,
                    type=tbl.type,
                    changed_cells=len(changed_coords),
                    total_cells=total,
                    min_delta=min(deltas) if deltas else None,
                    max_delta=max(deltas) if deltas else None,
                    mean_delta=(sum(deltas) / len(deltas)) if deltas else None,
                )
            )
    return summaries
