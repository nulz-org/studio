"""BitwiseSwitch row widgets, wrapping labels, tooltips, and in-place sync helpers."""

from __future__ import annotations

import textwrap
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from PySide6.QtCore import QEvent, QSignalBlocker, QSize, Qt, Signal
from PySide6.QtWidgets import (
    QCheckBox,
    QFrame,
    QHBoxLayout,
    QLabel,
    QMessageBox,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

from nulz.qt_ui.theme import MONO_CSS

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable, Mapping

    from PySide6.QtCore import QObject
    from PySide6.QtGui import QMouseEvent

    from nulz.qt_ui.rom.card_params_rows import _ParamRowRef
    from nulz.qt_ui.theme import ThemeTokens
    from nulz.rom.defs import BitDef, ScalingDef, TableDef
    from nulz.rom.engine import RomSession
    from nulz.rom.ops import TableViewMode
    from nulz.rom.ops_compare import ParamCompareInfo

SEARCH_DEBOUNCE_MS = 140


class ClickableBitLabel(QLabel):
    """Word-wrapping bit label with viewport-accurate height-for-width hints."""

    clicked = Signal()

    def __init__(self, text: str = "", parent: QWidget | None = None) -> None:
        super().__init__(text, parent)
        self._applied_style: str = ""
        self.setWordWrap(True)
        self.setAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignTop)
        sp = QSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)
        sp.setHeightForWidth(True)
        self.setSizePolicy(sp)

    def apply_style(self, style: str) -> None:
        if style == self._applied_style:
            return
        self._applied_style = style
        self.setStyleSheet(style)

    def minimumSizeHint(self) -> QSize:
        return QSize(0, max(14, self.fontMetrics().height()))

    def sizeHint(self) -> QSize:
        return QSize(0, max(14, self.fontMetrics().height()))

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


class ParamsScrollContainer(QWidget):
    """Scroll container whose size hints track the scroll area viewport width."""

    def __init__(self, scroll_area: QScrollArea) -> None:
        super().__init__(scroll_area)
        self._scroll_area = scroll_area
        self._last_hint: tuple[int, int] = (-1, -1)

    def _viewport_width(self) -> int:
        return self._scroll_area.viewport().width()

    def _height_for_viewport(self) -> int | None:
        lay = self.layout()
        vp_w = self._viewport_width()
        if lay is not None and vp_w > 0 and lay.hasHeightForWidth():
            return max(0, lay.heightForWidth(vp_w))
        return None

    def invalidate_height_hint(self) -> None:
        self._last_hint = (-1, -1)
        self.updateGeometry()

    def minimumSizeHint(self) -> QSize:
        h = self._height_for_viewport()
        if h is not None:
            return QSize(0, h)
        sh = super().minimumSizeHint()
        return QSize(0, sh.height())

    def sizeHint(self) -> QSize:
        h = self._height_for_viewport()
        if h is not None:
            return QSize(self._viewport_width(), h)
        return super().sizeHint()

    def event(self, event: QEvent) -> bool:
        handled = super().event(event)
        if event.type() == QEvent.Type.LayoutRequest:
            vp_w = self._viewport_width()
            h = self._height_for_viewport()
            if h is not None and (vp_w, h) != self._last_hint:
                self._last_hint = (vp_w, h)
                self.updateGeometry()
        return handled


@dataclass(frozen=True)
class SectionHeaderEntry:
    """Section header widget metadata retained for in-place parameter filtering."""

    category: str
    header_frame: QFrame
    count_label: QLabel
    table_ids: tuple[str, ...]


@dataclass
class ParamFilterState:
    """Cached widget tree metadata enabling debounced in-place search filtering."""

    applied_query: str = ""
    built_query: str = ""
    built_mod_only: bool = False
    built_cmp_only: bool = False
    has_unbuilt_collapsed: bool = False
    built_row_refs: dict[str, _ParamRowRef] = field(default_factory=dict)
    built_sections: list[SectionHeaderEntry] = field(default_factory=list)
    styled_active_tid: str | None = None

    def reset_built(self) -> None:
        self.built_row_refs = {}
        self.built_sections = []
        self.styled_active_tid = None
        self.built_query = ""
        self.built_mod_only = False
        self.built_cmp_only = False
        self.has_unbuilt_collapsed = False

    def record_built_rows(self, row_refs: Mapping[str, _ParamRowRef]) -> None:
        self.built_row_refs = dict(row_refs)

    def mark_built(
        self, *, query: str, mod_only: bool, cmp_only: bool, has_unbuilt_collapsed: bool
    ) -> None:
        self.applied_query = query
        self.built_query = query
        self.built_mod_only = mod_only
        self.built_cmp_only = cmp_only
        self.has_unbuilt_collapsed = has_unbuilt_collapsed

    def can_filter_in_place(self, query: str, *, mod_only: bool, cmp_only: bool) -> bool:
        if not self.built_row_refs or self.has_unbuilt_collapsed:
            return False
        if mod_only or cmp_only or self.built_mod_only or self.built_cmp_only:
            return False
        return not self.built_query or self.built_query in query


def populate_empty_params_state(
    container: QWidget, layout: QVBoxLayout, scroll_area: QScrollArea
) -> None:
    """Populate the empty-session placeholder inside the parameters scroll container."""
    lbl = QLabel("Open a ROM (.bin) to inspect parameters", container)
    lbl.setProperty("role", "muted")
    lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
    lbl.setStyleSheet("padding: 14px;")
    layout.addWidget(lbl)
    layout.addStretch(1)
    scroll_area.setWidget(container)


def confirm_and_revert_params(parent: QWidget, session: RomSession, param_ids: list[str]) -> bool:
    """Confirm with the user and revert the given parameter tables to stock."""
    if not param_ids:
        return False
    ans = QMessageBox.question(
        parent,
        "Revert Parameters",
        f"Revert {len(param_ids)} modified parameter(s) to stock?",
        QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
        QMessageBox.StandardButton.No,
    )
    if ans != QMessageBox.StandardButton.Yes:
        return False
    changed = False
    for tid in param_ids:
        if session.revert_table(tid):
            changed = True
    return changed


def create_params_container(
    scroll_area: QScrollArea, theme: ThemeTokens
) -> tuple[ParamsScrollContainer, QVBoxLayout]:
    """Create a fresh ``ParamsScrollContainer`` and zero-margin vertical layout."""
    container = ParamsScrollContainer(scroll_area)
    container.setStyleSheet(
        "QFrame#ParamRow { background-color: transparent; "
        f"border-left: 2px solid transparent; border-bottom: 1px solid {theme.thin}; }}"
    )
    layout = QVBoxLayout(container)
    layout.setContentsMargins(0, 0, 0, 0)
    layout.setSpacing(0)
    return container, layout


def _apply_label_style(label_widget: QLabel, style: str) -> None:
    if isinstance(label_widget, ClickableBitLabel):
        label_widget.apply_style(style)
    elif label_widget.styleSheet() != style:
        label_widget.setStyleSheet(style)


def block_row_signals(row_refs: Iterable[_ParamRowRef]) -> None:
    """Block editor signals across row refs before hiding/detaching an old container."""
    for ref in row_refs:
        ed = ref.get("edit")
        if ed is not None:
            ed.blockSignals(True)  # noqa: FBT003
            if ed.hasFocus():
                ed.clearFocus()
        combo = ref.get("combo")
        if combo is not None:
            combo.blockSignals(True)  # noqa: FBT003
        for _bname, chk in ref.get("checks", ()):
            chk.blockSignals(True)  # noqa: FBT003


def build_section_header(  # noqa: PLR0913
    container: QWidget,
    category: str,
    theme: ThemeTokens,
    *,
    is_collapsed: bool,
    table_ids: tuple[str, ...],
    on_toggle: Callable[[str], object],
) -> SectionHeaderEntry:
    """Build one collapsible category header bar for ``RomParamsWidgetCard``."""
    sec_wrap = QFrame(container)
    sec_wrap.setObjectName("ParamSecHeader")
    sec_wrap.setFixedHeight(24)
    sec_wrap.setStyleSheet(
        f"QFrame#ParamSecHeader {{ background-color: {theme.panel_head}; "
        f"border-top: 1px solid {theme.thin}; border-bottom: 1px solid {theme.thin}; }}"
    )
    sh = QHBoxLayout(sec_wrap)
    sh.setContentsMargins(8, 0, 8, 0)
    sh.setSpacing(4)
    caret = "\u25b8" if is_collapsed else "\u25be"
    sec_btn = QPushButton(f"{caret}  {category}", sec_wrap)
    sec_btn.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
    sec_btn.setStyleSheet(
        f"text-align: left; border: none; background: transparent; padding: 0; "
        f"color: {theme.text}; font-size: 11px; font-weight: 700;"
    )
    sec_btn.clicked.connect(lambda _c=False, cat=category: on_toggle(cat))
    sh.addWidget(sec_btn, 1)
    cnt_lbl = QLabel(str(len(table_ids)), sec_wrap)
    cnt_lbl.setStyleSheet(
        f"color: {theme.muted}; font-family: {MONO_CSS}; font-size: 10px; border: none;"
    )
    sh.addWidget(cnt_lbl)
    return SectionHeaderEntry(category, sec_wrap, cnt_lbl, table_ids)


def update_active_row_styles(
    row_frames: Mapping[str, QFrame],
    filter_state: ParamFilterState,
    active_tid: str | None,
    theme: ThemeTokens,
) -> None:
    """Update active row border/background on only the changed row frames."""
    prev_tid = filter_state.styled_active_tid
    if prev_tid == active_tid and (prev_tid is None or prev_tid in row_frames):
        return
    if prev_tid is not None and prev_tid != active_tid:
        prev_frame = row_frames.get(prev_tid)
        if prev_frame is not None:
            prev_frame.setStyleSheet("")
    if active_tid is not None:
        cur_frame = row_frames.get(active_tid)
        if cur_frame is not None:
            active_bg = "#141820" if theme.is_dark else "#edf3fb"
            cur_frame.setStyleSheet(
                f"QFrame#ParamRow {{ background-color: {active_bg}; "
                f"border-left: 2px solid {theme.cyan}; border-bottom: 1px solid {theme.thin}; }}"
            )
    filter_state.styled_active_tid = active_tid


def collect_grouped_params(  # noqa: PLR0913
    session: RomSession,
    *,
    matches_category: Callable[[str], bool],
    query: str,
    mod_only: bool,
    mod_counts: Mapping[str, int],
    cmp_counts: Mapping[str, int] | None,
) -> dict[str, list[TableDef]]:
    """Group matching parameter tables by category in definition order."""
    grouped: dict[str, list[TableDef]] = {}
    for tbl in session.definition.tables:
        if not tbl.is_param or not matches_category(tbl.category):
            continue
        if mod_only and mod_counts.get(tbl.id, 0) == 0:
            continue
        if cmp_counts is not None and cmp_counts.get(tbl.id, 0) == 0:
            continue
        if query and not tbl.matches_query(query):
            continue
        grouped.setdefault(tbl.category, []).append(tbl)
    return grouped


def resolve_sync_targets(
    built_refs: Mapping[str, _ParamRowRef],
    only_table_id: str | None,
    byte_ranges_fn: Callable[[TableDef], list[tuple[int, int]]],
) -> list[tuple[str, _ParamRowRef]]:
    """Return built row refs affected by editing ``only_table_id`` (or all built refs)."""
    if only_table_id is None or only_table_id not in built_refs:
        return list(built_refs.items())
    edited = byte_ranges_fn(built_refs[only_table_id]["tbl"])
    return [
        (tid, ref)
        for tid, ref in built_refs.items()
        if tid == only_table_id
        or any(os < ee and es < oe for os, oe in byte_ranges_fn(ref["tbl"]) for es, ee in edited)
    ]


def apply_in_place_param_filter(  # noqa: PLR0913
    session: RomSession,
    *,
    query: str,
    view_mode: TableViewMode,
    theme: ThemeTokens,
    container: QWidget,
    container_layout: QVBoxLayout,
    row_frames: Mapping[str, QFrame],
    filter_state: ParamFilterState,
    resolve_compare: Callable[[RomSession, str, TableViewMode], ParamCompareInfo | None],
    resolve_bitwise_states: Callable[
        [RomSession, str, TableViewMode, ParamCompareInfo | None], dict[str, bool]
    ],
) -> tuple[dict[str, _ParamRowRef], TableDef | None]:
    """Filter already-built row frames and BitwiseSwitch bit rows in place without rebuilding."""
    visible_refs: dict[str, _ParamRowRef] = {}
    first_tbl: TableDef | None = None
    container.setUpdatesEnabled(False)
    container_layout.setEnabled(False)
    try:
        for tid, ref in filter_state.built_row_refs.items():
            tbl = ref["tbl"]
            show_row = not query or tbl.matches_query(query)
            frame = row_frames.get(tid)
            if frame is not None and frame.isHidden() == show_row:
                frame.setVisible(show_row)
            if not show_row:
                continue
            if first_tbl is None:
                first_tbl = tbl
            all_checks = ref.get("checks")
            all_labels = ref.get("check_labels")
            if ref.get("kind") == "bitwise" and all_checks is not None and all_labels is not None:
                cmp_info = resolve_compare(session, tid, view_mode)
                cmp_only = cmp_info if session.has_compare else None
                state_map = resolve_bitwise_states(session, tid, view_mode, cmp_info)
                try:
                    stock_map = session.read_bitwise_state(tid, source="stock")
                except (ValueError, IndexError, KeyError):
                    stock_map = {}
                vis_checks, vis_labels = filter_bitwise_row_in_place(
                    tbl,
                    all_checks=all_checks,
                    all_labels=all_labels,
                    state_map=state_map,
                    stock_map=stock_map,
                    cmp_only=cmp_only,
                    theme=theme,
                    query=query,
                )
                vis_ref = ref.copy()
                vis_ref["checks"] = vis_checks
                vis_ref["check_labels"] = vis_labels
                visible_refs[tid] = vis_ref
            else:
                visible_refs[tid] = ref
        for sec in filter_state.built_sections:
            vis_cnt = sum(1 for tid in sec.table_ids if tid in visible_refs)
            show_sec = vis_cnt > 0
            if sec.header_frame.isHidden() == show_sec:
                sec.header_frame.setVisible(show_sec)
            if show_sec and sec.count_label.text() != str(vis_cnt):
                sec.count_label.setText(str(vis_cnt))
    finally:
        container_layout.setEnabled(True)
        container_layout.activate()
        container.setUpdatesEnabled(True)
    return visible_refs, first_tbl


def resolve_visible_control(
    tid: str,
    default_ctrl: QWidget,
    visible_refs: Mapping[str, _ParamRowRef],
) -> QWidget | None:
    """Return the visible focusable control for ``tid``, or ``None`` when hidden/empty."""
    ref = visible_refs.get(tid)
    if ref is None:
        return None
    if ref.get("kind") == "bitwise":
        checks = ref.get("checks", ())
        return checks[0][1] if checks else None
    return default_ctrl


def resolve_next_visible_control(
    param_controls: list[tuple[str, QWidget]],
    visible_refs: Mapping[str, _ParamRowRef],
    current_idx: int,
    delta: int,
) -> QWidget | None:
    """Return the next visible control in ``param_controls`` stepping from ``current_idx``."""
    if not param_controls or delta == 0:
        return None
    step = 1 if delta > 0 else -1
    for idx in range(current_idx + step, len(param_controls) if step > 0 else -1, step):
        tid, default_ctrl = param_controls[idx]
        ctrl = resolve_visible_control(tid, default_ctrl, visible_refs)
        if ctrl is not None:
            return ctrl
    if 0 <= current_idx < len(param_controls):
        tid, default_ctrl = param_controls[current_idx]
        return resolve_visible_control(tid, default_ctrl, visible_refs)
    return None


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
    row_wrap = QWidget(parent)
    row_sp = QSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)
    row_sp.setHeightForWidth(True)
    row_wrap.setSizePolicy(row_sp)

    chk = QCheckBox("", row_wrap)
    chk.setAccessibleName(bit.name)
    chk.setFixedHeight(18)
    chk.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
    chk.setChecked(checked)
    chk.setEnabled(editable)
    if tooltip:
        chk.setToolTip(tooltip)
    chk.installEventFilter(row_filter)
    chk.toggled.connect(on_toggle)

    bit_lbl = ClickableBitLabel(label, row_wrap)
    bit_lbl.setCursor(Qt.CursorShape.PointingHandCursor)
    bit_lbl.apply_style(style)
    bit_lbl.setEnabled(editable)
    if tooltip:
        bit_lbl.setToolTip(tooltip)
    bit_lbl.installEventFilter(row_filter)
    bit_lbl.clicked.connect(chk.toggle)

    bit_row = QHBoxLayout(row_wrap)
    bit_row.setContentsMargins(6, 1, 0, 1)
    bit_row.setSpacing(4)
    bit_row.addWidget(chk, 0, Qt.AlignmentFlag.AlignTop)
    bit_row.addWidget(bit_lbl, 1)
    if tooltip and on_help is not None:
        bhelp = QPushButton("?", row_wrap)
        bhelp.setObjectName("HelpBadgeBtn")
        bhelp.setFixedSize(15, 15)
        bhelp.setCursor(Qt.CursorShape.PointingHandCursor)
        bhelp.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        bhelp.setToolTip(tooltip)
        bhelp.clicked.connect(lambda _c=False, btn=bhelp: on_help(btn))
        bit_row.addWidget(bhelp, 0, Qt.AlignmentFlag.AlignTop)
    vbox_row.addWidget(row_wrap)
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
    parent_sp = QSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)
    parent_sp.setHeightForWidth(True)
    parent.setSizePolicy(parent_sp)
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


def _apply_bit_presentation(
    chk: QCheckBox,
    bit_lbl: QLabel | None,
    label: str,
    style: str,
    *,
    editable: bool | None = None,
) -> None:
    if editable is not None:
        chk.setEnabled(editable)
    if bit_lbl is not None:
        if bit_lbl.text() != label:
            bit_lbl.setText(label)
        _apply_label_style(bit_lbl, style)
        if editable is not None:
            bit_lbl.setEnabled(editable)
        return
    if chk.text() != label:
        chk.setText(label)
    if chk.styleSheet() != style:
        chk.setStyleSheet(style)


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
        bit_lbl = check_labels.get(bname) if check_labels is not None else None
        _apply_bit_presentation(chk, bit_lbl, label, style, editable=editable)


def filter_bitwise_row_in_place(  # noqa: PLR0913
    tbl: TableDef,
    *,
    all_checks: list[tuple[str, QCheckBox]],
    all_labels: Mapping[str, QLabel],
    state_map: Mapping[str, bool],
    stock_map: Mapping[str, bool],
    cmp_only: ParamCompareInfo | None,
    theme: ThemeTokens,
    query: str,
) -> tuple[list[tuple[str, QCheckBox]], dict[str, QLabel]]:
    """Show/hide existing BitwiseSwitch bit rows in place and refresh highlight styles."""
    norm_q = query.strip().lower()
    filter_bits = bool(
        norm_q and norm_q not in tbl.name.lower() and norm_q not in tbl.category.lower()
    )
    bit_by_name = {bit.name: bit for bit in tbl.bits or ()}
    visible_checks: list[tuple[str, QCheckBox]] = []
    visible_labels: dict[str, QLabel] = {}
    for bname, chk in all_checks:
        bit_def = bit_by_name.get(bname)
        matched = bool(
            norm_q
            and (bit_def.matches_query(norm_q) if bit_def is not None else norm_q in bname.lower())
        )
        show_bit = (not filter_bits) or matched
        bit_lbl = all_labels.get(bname)
        row_wrap = bit_lbl.parentWidget() if bit_lbl is not None else chk.parentWidget()
        if row_wrap is not None and row_wrap.isHidden() == show_bit:
            row_wrap.setVisible(show_bit)
        if not show_bit:
            continue
        cur_val = state_map.get(bname, False)
        bit_mod = (bname in stock_map) and (cur_val != stock_map[bname])
        label, style = format_bitwise_checkbox_presentation(
            bname, cmp_only, theme, matched=matched, is_modified=bit_mod
        )
        _apply_bit_presentation(chk, bit_lbl, label, style)
        if bit_lbl is not None:
            visible_labels[bname] = bit_lbl
        visible_checks.append((bname, chk))
    return visible_checks, visible_labels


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
    "SEARCH_DEBOUNCE_MS",
    "ClickableBitLabel",
    "ParamFilterState",
    "ParamsScrollContainer",
    "SectionHeaderEntry",
    "apply_in_place_param_filter",
    "bit_help_text",
    "bit_inspector_text",
    "block_row_signals",
    "build_bitwise_bit_row",
    "build_section_header",
    "collect_grouped_params",
    "confirm_and_revert_params",
    "create_params_container",
    "filter_bitwise_row_in_place",
    "format_bitwise_checkbox_presentation",
    "param_help_text",
    "populate_bitwise_controls",
    "populate_empty_params_state",
    "resolve_active_bit",
    "resolve_next_visible_control",
    "resolve_sync_targets",
    "resolve_visible_control",
    "sync_bitwise_checkboxes",
    "sync_bitwise_row",
    "update_active_row_styles",
]
