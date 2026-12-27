"""BitwiseSwitch row widgets, wrapping labels, tooltips, and in-place sync helpers."""

from __future__ import annotations

import textwrap
from typing import TYPE_CHECKING

from PySide6.QtCore import QSignalBlocker, Qt, Signal
from PySide6.QtWidgets import (
    QCheckBox,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping

    from PySide6.QtCore import QObject
    from PySide6.QtGui import QMouseEvent

    from nulz.qt_ui.theme import ThemeTokens
    from nulz.rom.defs import BitDef, ScalingDef, TableDef
    from nulz.rom.engine import RomSession
    from nulz.rom.ops import TableViewMode
    from nulz.rom.ops_compare import ParamCompareInfo


class ClickableBitLabel(QLabel):
    """Word-wrapping bit label that toggles its paired checkbox on left click."""

    clicked = Signal()

    def mouseReleaseEvent(self, event: QMouseEvent) -> None:
        if (
            self.isEnabled()
            and event.button() == Qt.MouseButton.LeftButton
            and self.rect().contains(event.position().toPoint())
        ):
            self.clicked.emit()
            event.accept()
            return
        super().mouseReleaseEvent(event)


def param_help_text(tbl: TableDef, active_sc: ScalingDef | None) -> str:
    """Format multi-line tooltip / popup text for one parameter ``TableDef``."""
    parts = [tbl.name]
    meta = (
        [f"{len(tbl.bitwise_regions)} addresses"]
        if tbl.is_multi_address_bitwise
        else [f"0x{tbl.address:06X}"]
    )
    if tbl.storage_type:
        meta.append(tbl.storage_type)
    if active_sc and active_sc.units:
        meta.append(active_sc.units)
    parts.append(" \u00b7 ".join(meta))
    if tbl.has_mirrors:
        parts.extend(tbl.mirror_summary_lines())
    if tbl.description:
        parts.append(textwrap.fill(tbl.description, width=68))
    return "\n".join(parts)


def resolve_active_bit(tbl: TableDef, bit_name: str | None) -> BitDef | None:
    """Return the matching ``BitDef`` on ``tbl`` for ``bit_name``, or ``None``."""
    if bit_name is None or tbl.bits is None:
        return None
    return next((bit for bit in tbl.bits if bit.name == bit_name), None)


def bit_inspector_text(tbl: TableDef, bit: BitDef) -> str:
    """Format single-line inspector summary for one ``BitDef``."""
    addr = bit.address if bit.address is not None else tbl.address
    parts = [bit.name, f"0x{addr:06X}.{bit.position}"]
    if bit.description:
        parts.append(bit.description)
    return "  \u00b7  ".join(parts)


def bit_help_text(tbl: TableDef, bit: BitDef) -> str:
    """Format multi-line tooltip / popup text for one ``BitDef``."""
    addr = bit.address if bit.address is not None else tbl.address
    parts = [bit.name, f"0x{addr:06X} \u00b7 bit {bit.position}"]
    if bit.description:
        parts.append(textwrap.fill(bit.description, width=68))
    return "\n".join(parts)


def format_bitwise_checkbox_presentation(
    bname: str,
    cmp_info: ParamCompareInfo | None,
    theme: ThemeTokens,
    *,
    matched: bool = False,
    is_modified: bool = False,
) -> tuple[str, str]:
    """Return ``(label_text, label_stylesheet)`` for one BitwiseSwitch bit."""
    is_cmp_diff = False
    label = bname
    if cmp_info is not None and cmp_info.available and bname in cmp_info.differing_bits:
        is_cmp_diff = True
        cmp_val = bool((cmp_info.compare_bits or {}).get(bname, False))
        label = f"{bname}  [Cmp: {'ON' if cmp_val else 'OFF'}]"
    base = "font-size: 11px; border: none; background: transparent;"
    if matched:
        return label, f"{base} color: {theme.cyan}; font-weight: 700;"
    if is_cmp_diff:
        return label, f"{base} color: {theme.cyan}; font-weight: 600;"
    if is_modified:
        return label, f"{base} color: {theme.amber}; font-weight: 600;"
    return label, f"{base} color: {theme.text}; font-weight: 400;"


def build_bitwise_bit_row(  # noqa: PLR0913
    parent: QWidget,
    vbox_row: QVBoxLayout,
    bit: BitDef,
    *,
    label: str,
    style: str,
    checked: bool,
    editable: bool,
    tooltip: str,
    row_filter: QObject,
    on_toggle: Callable[[bool], object],
    on_help: Callable[[QPushButton], object] | None = None,
) -> tuple[QCheckBox, QLabel]:
    """Build one compact checkbox + word-wrapping label (+ optional ``?``) bit row."""
    chk = QCheckBox("", parent)
    chk.setAccessibleName(bit.name)
    chk.setFixedHeight(18)
    chk.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
    chk.setChecked(checked)
    chk.setEnabled(editable)
    if tooltip:
        chk.setToolTip(tooltip)
    chk.installEventFilter(row_filter)
    chk.toggled.connect(on_toggle)

    bit_lbl = ClickableBitLabel(label, parent)
    bit_lbl.setWordWrap(True)
    bit_lbl.setAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignTop)
    bit_lbl.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
    bit_lbl.setCursor(Qt.CursorShape.PointingHandCursor)
    bit_lbl.setStyleSheet(style)
    bit_lbl.setEnabled(editable)
    if tooltip:
        bit_lbl.setToolTip(tooltip)
    bit_lbl.installEventFilter(row_filter)
    bit_lbl.clicked.connect(chk.toggle)

    bit_row = QHBoxLayout()
    bit_row.setContentsMargins(6, 1, 0, 1)
    bit_row.setSpacing(4)
    bit_row.addWidget(chk, 0, Qt.AlignmentFlag.AlignTop)
    bit_row.addWidget(bit_lbl, 1)
    if tooltip and on_help is not None:
        bhelp = QPushButton("?", parent)
        bhelp.setObjectName("HelpBadgeBtn")
        bhelp.setFixedSize(15, 15)
        bhelp.setCursor(Qt.CursorShape.PointingHandCursor)
        bhelp.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        bhelp.setToolTip(tooltip)
        bhelp.clicked.connect(lambda _c=False, btn=bhelp: on_help(btn))
        bit_row.addWidget(bhelp, 0, Qt.AlignmentFlag.AlignTop)
    vbox_row.addLayout(bit_row)
    return chk, bit_lbl


def populate_bitwise_controls(  # noqa: PLR0913
    parent: QWidget,
    vbox_row: QVBoxLayout,
    tbl: TableDef,
    *,
    state_map: Mapping[str, bool],
    stock_map: Mapping[str, bool],
    cmp_only: ParamCompareInfo | None,
    theme: ThemeTokens,
    editable: bool,
    query: str,
    row_filter: QObject,
    on_toggle_bit: Callable[[BitDef, bool], object],
    on_help_bit: Callable[[QPushButton, BitDef], object],
) -> tuple[QWidget | None, list[tuple[str, QCheckBox]], dict[str, QLabel]]:
    """Populate checkbox + wrapped label controls for one BitwiseSwitch row."""
    filter_bits = bool(
        query and query not in tbl.name.lower() and query not in tbl.category.lower()
    )
    primary_ctrl: QWidget | None = None
    bit_checks: list[tuple[str, QCheckBox]] = []
    bit_labels: dict[str, QLabel] = {}
    for bit in tbl.bits or ():
        if filter_bits and not bit.matches_query(query):
            continue
        cur_val = state_map.get(bit.name, False)
        bit_mod = (bit.name in stock_map) and (cur_val != stock_map[bit.name])
        label, style = format_bitwise_checkbox_presentation(
            bit.name,
            cmp_only,
            theme,
            matched=bool(query and bit.matches_query(query)),
            is_modified=bit_mod,
        )
        chk, bit_lbl = build_bitwise_bit_row(
            parent,
            vbox_row,
            bit,
            label=label,
            style=style,
            checked=cur_val,
            editable=editable,
            tooltip=bit_help_text(tbl, bit) if bit.description else "",
            row_filter=row_filter,
            on_toggle=lambda val, b=bit: on_toggle_bit(b, val),
            on_help=lambda btn, b=bit: on_help_bit(btn, b),
        )
        primary_ctrl = primary_ctrl or chk
        bit_checks.append((bit.name, chk))
        bit_labels[bit.name] = bit_lbl
    return primary_ctrl, bit_checks, bit_labels


def sync_bitwise_checkboxes(  # noqa: PLR0913
    checks: list[tuple[str, QCheckBox]],
    state_map: dict[str, bool],
    cmp_only: ParamCompareInfo | None,
    theme: ThemeTokens,
    *,
    editable: bool,
    query: str = "",
    check_labels: Mapping[str, QLabel] | None = None,
    stock_map: Mapping[str, bool] | None = None,
    bits: tuple[BitDef, ...] = (),
) -> None:
    """Update BitwiseSwitch checkbox checked states, compare labels, styles, and enablement."""
    norm_q = query.strip().lower()
    bit_by_name = {b.name: b for b in bits}
    for bname, chk in checks:
        want = state_map.get(bname, False)
        if chk.isChecked() != want:
            with QSignalBlocker(chk):
                chk.setChecked(want)
        bit_def = bit_by_name.get(bname)
        matched = bool(
            norm_q
            and (bit_def.matches_query(norm_q) if bit_def is not None else norm_q in bname.lower())
        )
        bit_mod = bool(stock_map is not None and bname in stock_map and want != stock_map[bname])
        label, style = format_bitwise_checkbox_presentation(
            bname, cmp_only, theme, matched=matched, is_modified=bit_mod
        )
        chk.setEnabled(editable)
        bit_lbl = check_labels.get(bname) if check_labels is not None else None
        if bit_lbl is not None:
            if bit_lbl.text() != label:
                bit_lbl.setText(label)
            bit_lbl.setStyleSheet(style)
            bit_lbl.setEnabled(editable)
        else:
            if chk.text() != label:
                chk.setText(label)
            chk.setStyleSheet(style)


def sync_bitwise_row(  # noqa: PLR0913
    session: RomSession,
    tid: str,
    *,
    checks: list[tuple[str, QCheckBox]],
    check_labels: Mapping[str, QLabel] | None,
    tbl: TableDef,
    view_mode: TableViewMode,
    cmp_info: ParamCompareInfo | None,
    theme: ThemeTokens,
    display_states: dict[str, bool],
    query: str = "",
) -> None:
    """Sync one BitwiseSwitch row in place using current, stock, and compare states."""
    cmp_only = cmp_info if session.has_compare else None
    try:
        stock_map = session.read_bitwise_state(tid, source="stock")
    except (ValueError, IndexError, KeyError):
        stock_map = {}
    sync_bitwise_checkboxes(
        checks,
        display_states,
        cmp_only,
        theme,
        editable=view_mode == "current",
        query=query,
        check_labels=check_labels,
        stock_map=stock_map,
        bits=tbl.bits or (),
    )


__all__ = [
    "ClickableBitLabel",
    "bit_help_text",
    "bit_inspector_text",
    "build_bitwise_bit_row",
    "format_bitwise_checkbox_presentation",
    "param_help_text",
    "populate_bitwise_controls",
    "resolve_active_bit",
    "sync_bitwise_checkboxes",
    "sync_bitwise_row",
]
