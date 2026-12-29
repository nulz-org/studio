"""Parameter row editors, event filters, styling, and row builders for ``RomParamsWidgetCard``."""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import TYPE_CHECKING, Literal, TypedDict

from PySide6.QtCore import QEvent, QObject, QPoint, QSize, Qt, Signal
from PySide6.QtGui import QFocusEvent, QKeyEvent
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QToolButton,
    QToolTip,
    QVBoxLayout,
    QWidget,
)

from nulz.qt_ui.grid import WidgetCardBase
from nulz.qt_ui.icons import render_icon
from nulz.qt_ui.rom.card_params_bitwise import (
    bit_help_text,
    bit_inspector_text,
    param_help_text,
    populate_bitwise_controls,
    resolve_active_bit,
)
from nulz.qt_ui.rom.card_params_compare import (
    ScalarRowContext,
    apply_cmp_badge,
    apply_switch_combo_state,
    format_inspector_compare_parts,
    resolve_bitwise_display_states,
    resolve_non_scalar_badge,
    resolve_param_compare_info,
    resolve_raw_hex_display,
    resolve_scalar_presentation,
    resolve_switch_display_state,
)
from nulz.qt_ui.rom.table_canvas import live_badge_presentation
from nulz.qt_ui.rom.ui_helpers import is_live_tuning_active, safe_table_live_state
from nulz.qt_ui.theme import MONO_CSS, format_axis_value, scaled_px
from nulz.rom.defs import BitDef, ScalingDef, TableDef

if TYPE_CHECKING:
    from collections.abc import Callable

    from nulz.rom.engine import RomSession
    from nulz.rom.live_tuning import LiveTuningManagerProtocol
    from nulz.rom.ops import TableViewMode
    from nulz.rom.ops_compare import ParamCompareInfo
    from nulz.workspace import WidgetSpec

_RowKind = Literal["bitwise", "switch_seg", "switch_combo", "raw_hex", "scalar"]


class _ParamRowRef(TypedDict, total=False):
    tbl: TableDef
    name_lbl: QLabel
    help_btn: QPushButton
    rev_btn: QToolButton
    live_badge: QLabel
    cmp_badge: QLabel
    modified: bool
    cmp_differs: bool
    kind: _RowKind
    checks: list[tuple[str, QCheckBox]]
    check_labels: dict[str, QLabel]
    buttons: list[tuple[str, bool, QPushButton]]
    combo: QComboBox
    raw_lbl: QLabel
    edit: QLineEdit
    unit_lbl: QLabel
    scaling: ScalingDef


@dataclass(frozen=True)
class _ParamLiveContext:
    session: RomSession
    mgr: LiveTuningManagerProtocol | None
    active: bool
    armed: bool


@dataclass(frozen=True)
class _RowBuildCtx:
    row_widget: QFrame
    session: RomSession
    tbl: TableDef
    row_filter: _ParamRowEventFilter
    row_ref: _ParamRowRef
    focus_idx: int
    is_modified: bool
    cmp_info: ParamCompareInfo | None


class _ScalarParamEdit(QLineEdit):
    """Inline numeric / math-expression editor with Up/Down/PgUp/PgDn stepping and Esc revert."""

    step_requested = Signal(int, bool)
    revert_text_requested = Signal()
    focus_step_requested = Signal(int)
    focused = Signal()

    def focusInEvent(self, event: QFocusEvent) -> None:
        self.focused.emit()
        super().focusInEvent(event)

    def keyPressEvent(self, event: QKeyEvent) -> None:
        key = event.key()
        mods = event.modifiers()
        alt = bool(mods & Qt.KeyboardModifier.AltModifier)
        shift = bool(mods & Qt.KeyboardModifier.ShiftModifier)
        if alt and key in (Qt.Key.Key_Up, Qt.Key.Key_Down):
            self.focus_step_requested.emit(-1 if key == Qt.Key.Key_Up else 1)
            event.accept()
            return
        if key in (Qt.Key.Key_Up, Qt.Key.Key_Down):
            self.step_requested.emit(1 if key == Qt.Key.Key_Up else -1, shift)
            event.accept()
            return
        if key in (Qt.Key.Key_PageUp, Qt.Key.Key_PageDown):
            coarse = True
            self.step_requested.emit(1 if key == Qt.Key.Key_PageUp else -1, coarse)
            event.accept()
            return
        if key == Qt.Key.Key_Escape:
            self.revert_text_requested.emit()
            self.clearFocus()
            event.accept()
            return
        super().keyPressEvent(event)


class _ParamRowEventFilter(QObject):
    """Updates inspector and active row accent on click/focus and handles Alt+Up/Down."""

    def __init__(
        self,
        on_focus: Callable[[], None],
        on_focus_step: Callable[[int], None],
        parent: QObject | None = None,
    ) -> None:
        super().__init__(parent)
        self._on_focus = on_focus
        self._on_focus_step = on_focus_step

    def eventFilter(self, _watched: QObject, event: QEvent) -> bool:
        etype = event.type()
        if etype in (QEvent.Type.FocusIn, QEvent.Type.MouseButtonPress):
            self._on_focus()
        elif (
            etype == QEvent.Type.KeyPress
            and isinstance(event, QKeyEvent)
            and (event.modifiers() & Qt.KeyboardModifier.AltModifier)
            and event.key() in (Qt.Key.Key_Up, Qt.Key.Key_Down)
        ):
            self._on_focus_step(-1 if event.key() == Qt.Key.Key_Up else 1)
            return True
        return False


class _RomParamsCardBase(WidgetCardBase):
    """Row building, inspector, and live-badge foundation for ``RomParamsWidgetCard``."""

    def __init__(  # noqa: PLR0913
        self,
        spec: WidgetSpec,
        *,
        get_session: Callable[[], RomSession | None],
        on_rom_edited: Callable[[], None],
        on_view_mode_changed: Callable[[TableViewMode], None] | None = None,
        get_live_tuning: Callable[[], LiveTuningManagerProtocol | None] | None = None,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(spec, parent)
        self._get_session = get_session
        self._on_rom_edited = on_rom_edited
        self._on_view_mode_changed = on_view_mode_changed
        self._get_live_tuning = get_live_tuning
        self._view_mode: TableViewMode = "current"
        self._category_filter: str = str(spec.options.get("category", "")).strip()
        self._collapsed: set[str] = set()
        self._defaults_collapsed_session: int | None = None
        self._last_session_id: int | None = None
        self._last_revision: int = -1
        self._last_compare_sig: tuple[object, ...] | None = None
        self._param_controls: list[tuple[str, QWidget]] = []
        self._row_frames: dict[str, QFrame] = {}
        self._row_refs: dict[str, _ParamRowRef] = {}
        self._active_tid: str | None = str(spec.options.get("focus_table_id", "")).strip() or None
        self._active_bit_name: str | None = None
        self._pending_focus_tid: str | None = self._active_tid
        self._rebuilding: bool = False

        vbox = QVBoxLayout(self.body)
        vbox.setContentsMargins(0, 0, 0, 0)
        vbox.setSpacing(0)
        vbox.addWidget(self._build_search_bar())

        self._scroll_area = QScrollArea(self.body)
        self._scroll_area.setWidgetResizable(True)
        self._scroll_area.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self._scroll_area.setFrameShape(QFrame.Shape.NoFrame)
        self._container = QWidget(self._scroll_area)
        self._container_layout = QVBoxLayout(self._container)
        self._container_layout.setContentsMargins(0, 0, 0, 0)
        self._container_layout.setSpacing(0)
        self._scroll_area.setWidget(self._container)
        vbox.addWidget(self._scroll_area, 1)

        self.inspector_label = QLabel("", self.body)
        self.inspector_label.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self.inspector_label.setStyleSheet(
            f"padding: 4px 8px; font-family: {MONO_CSS}; font-size: 10px;"
        )
        vbox.addWidget(self.inspector_label)

    def _build_search_bar(self) -> QWidget:
        self._search_wrap = QWidget(self.body)
        self._search_wrap.setObjectName("ParamSearchWrap")
        search_row = QHBoxLayout(self._search_wrap)
        search_row.setContentsMargins(6, 5, 6, 5)
        search_row.setSpacing(4)
        self.search_input = QLineEdit(self._search_wrap)
        self.search_input.setFixedHeight(24)
        self.search_input.setPlaceholderText("Filter params...")
        self.search_input.setClearButtonEnabled(True)
        search_row.addWidget(self.search_input, 1)

        self.mod_only_btn = QPushButton("Mod", self._search_wrap)
        self.mod_only_btn.setCheckable(True)
        self.mod_only_btn.setFixedHeight(24)
        self.mod_only_btn.setToolTip("Show modified parameters only")
        search_row.addWidget(self.mod_only_btn)

        self.cmp_diff_only_btn = QPushButton("Cmp", self._search_wrap)
        self.cmp_diff_only_btn.setCheckable(True)
        self.cmp_diff_only_btn.setFixedHeight(24)
        self.cmp_diff_only_btn.setToolTip("Show parameters differing from Compare ROM only")
        self.cmp_diff_only_btn.hide()
        search_row.addWidget(self.cmp_diff_only_btn)

        self.view_mode_btn = QPushButton("Cur", self._search_wrap)
        self.view_mode_btn.setObjectName("RomTbBtn")
        self.view_mode_btn.setFixedHeight(24)
        search_row.addWidget(self.view_mode_btn)
        return self._search_wrap

    @property
    def view_mode(self) -> TableViewMode:
        return self._view_mode

    def _jump_focus(self, current_idx: int, delta: int) -> None:
        raise NotImplementedError

    def _reset_scalar_text(
        self, table_id: str, edit: QLineEdit, scaling: ScalingDef | None = None
    ) -> None:
        raise NotImplementedError

    def _step_scalar(self, table_id: str, tbl: TableDef, direction: int, *, coarse: bool) -> None:
        raise NotImplementedError

    def _revert_single_param(self, table_id: str) -> None:
        raise NotImplementedError

    def _commit_switch(self, table_id: str, state_name: str | None) -> None:
        raise NotImplementedError

    def _commit_bit(self, table_id: str, bit_name: str, *, enabled: bool) -> None:
        raise NotImplementedError

    def _commit_scalar(
        self, table_id: str, edit: QLineEdit, scaling: ScalingDef | None = None
    ) -> None:
        raise NotImplementedError

    def _param_help_text(self, tbl: TableDef) -> str:
        session = self._get_session()
        active_sc = session.active_scaling(tbl.id) if session is not None else tbl.scaling
        return param_help_text(tbl, active_sc)

    def _inspector_parts_for_table(self, tbl: TableDef) -> list[str]:
        session = self._get_session()
        if tbl.is_1d and tbl.storage_type != "bloblist":
            scaling = (
                session.active_scaling(tbl.id)
                if session is not None
                else (tbl.scaling or ScalingDef())
            )
            step = scaling.fine_step()
            unit_sfx = f" {scaling.units}" if scaling.units else ""
            parts = [f"Step {format_axis_value(step, step)}{unit_sfx}"]
            if session is not None:
                try:
                    stock_val = session.read_cell(tbl.id, 0, 0, source="stock")
                except (ValueError, IndexError):
                    stock_val = None
                if stock_val is not None:
                    parts.append(f"Stock {scaling.format_value(stock_val)}{unit_sfx}")
                if session.has_compare:
                    parts.extend(format_inspector_compare_parts(session, tbl, unit_sfx=unit_sfx))
            if tbl.mirrors:
                parts.append(f"{tbl.copy_count}x synced")
            parts.append("\u2191/\u2193 step \u00b7 math: = + - * / %")
            return parts
        parts = (
            [tbl.name, f"{len(tbl.bits or ())} flags"]
            if tbl.is_multi_address_bitwise
            else [
                tbl.name,
                f"0x{tbl.address:06X}",
                *([tbl.storage_type] if tbl.storage_type else []),
            ]
        )
        if tbl.mirrors:
            parts.append(f"{tbl.copy_count}x synced")
        if session is not None and session.has_compare:
            parts.extend(format_inspector_compare_parts(session, tbl))
        return parts

    def _set_inspector(
        self, tbl: TableDef, *, active_bit: BitDef | None = None, preserve_bit: bool = False
    ) -> None:
        if active_bit is None and preserve_bit and self._active_tid == tbl.id:
            active_bit = resolve_active_bit(tbl, self._active_bit_name)
        self._active_tid = tbl.id
        self._active_bit_name = active_bit.name if active_bit is not None else None
        self._update_active_row_styles()
        if active_bit is not None:
            self.inspector_label.setText(bit_inspector_text(tbl, active_bit))
            self.inspector_label.setToolTip(bit_help_text(tbl, active_bit))
            return
        self.inspector_label.setText("  \u00b7  ".join(self._inspector_parts_for_table(tbl)))
        self.inspector_label.setToolTip(self._param_help_text(tbl))

    def _clear_inspector(self) -> None:
        self._active_tid = None
        self._active_bit_name = None
        self.inspector_label.setText("")
        self.inspector_label.setToolTip("")

    def _update_active_row_styles(self) -> None:
        t = self._theme
        active_bg = "#141820" if t.is_dark else "#edf3fb"
        for tid, frame in self._row_frames.items():
            is_act = tid == self._active_tid
            bg = active_bg if is_act else "transparent"
            border = t.cyan if is_act else "transparent"
            frame.setStyleSheet(
                f"QFrame#ParamRow {{ background-color: {bg}; "
                f"border-left: 2px solid {border}; border-bottom: 1px solid {t.thin}; }}"
            )

    def _show_help_popup(self, btn: QPushButton, tbl: TableDef) -> None:
        self._set_inspector(tbl)
        QToolTip.showText(
            btn.mapToGlobal(QPoint(0, btn.height() + 2)),
            self._param_help_text(tbl),
            btn,
        )

    def _scalar_edit_style(self, *, is_modified: bool, color_override: str | None = None) -> str:
        t = self._theme
        col = color_override if color_override is not None else (t.amber if is_modified else t.text)
        return (
            "QLineEdit { "
            "border: 1px solid transparent; border-radius: 3px; background: transparent; "
            f"color: {col}; "
            f"font-family: {MONO_CSS}; font-size: 12px; font-weight: 700; "
            "padding: 0 4px; min-height: 0px; } "
            f"QLineEdit:hover {{ border-color: {t.line}; }} "
            f"QLineEdit:focus {{ border-color: {t.cyan}; background-color: {t.bg}; }}"
        )

    def _name_lbl_style(self, *, is_modified: bool, is_cmp_diff: bool = False) -> str:
        t = self._theme
        if is_modified:
            col, weight = t.amber, "600"
        elif is_cmp_diff:
            col, weight = t.cyan, "600"
        else:
            col, weight = t.soft, "400"
        return (
            f"color: {col}; font-size: 11px; "
            f"font-weight: {weight}; border: none; background: transparent;"
        )

    def _switch_btn_style(self, *, active: bool, is_on: bool) -> str:
        t = self._theme
        col = t.green if (active and is_on) else (t.text if active else t.muted)
        border = t.green if (active and is_on) else (t.line if active else t.thin)
        return (
            f"color: {col}; border: 1px solid {border}; border-radius: 2px; "
            f"padding: 0 8px; min-height: 0px; font-family: {MONO_CSS}; "
            "font-size: 10px; font-weight: 700;"
        )

    def _live_badge_context(self, session: RomSession) -> _ParamLiveContext:
        mgr = self._get_live_tuning() if self._get_live_tuning is not None else None
        if mgr is None or mgr.session is not session:
            return _ParamLiveContext(session=session, mgr=None, active=False, armed=False)
        active = is_live_tuning_active(mgr, session)
        armed = bool(active and getattr(mgr, "armed", False))
        return _ParamLiveContext(session=session, mgr=mgr, active=active, armed=armed)

    def _apply_live_badge(
        self,
        badge: QLabel,
        tbl: TableDef,
        live_ctx: _ParamLiveContext,
        *,
        is_modified: bool | None = None,
    ) -> None:
        if not live_ctx.active:
            badge.hide()
            return
        lt_state = safe_table_live_state(live_ctx.mgr, live_ctx.session, tbl)
        lbl, accent, tip = live_badge_presentation(
            tbl,
            lt_state,
            self._theme,
            is_modified=(
                live_ctx.session.is_table_modified(tbl.id) if is_modified is None else is_modified
            ),
            live_armed=live_ctx.armed,
        )
        badge.setText(lbl)
        badge.setToolTip(tip)
        badge.setStyleSheet(
            f"color: {accent}; border: 1px solid {accent}; border-radius: 3px; "
            f"background: transparent; padding: 0px 4px; font-family: {MONO_CSS}; "
            f"font-size: {scaled_px(9)}px; font-weight: 700;"
        )
        badge.show()

    def _build_row_name_header(
        self,
        row_widget: QFrame,
        tbl: TableDef,
        live_ctx: _ParamLiveContext,
        *,
        is_modified: bool,
        is_cmp_diff: bool = False,
    ) -> tuple[QWidget, _ParamRowRef]:
        t = self._theme
        rev_btn = QToolButton(row_widget)
        rev_btn.setFixedSize(18, 18)
        rev_btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        rev_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        rev_btn.setIcon(render_icon("revert", t.amber, 12))
        rev_btn.setIconSize(QSize(12, 12))
        rev_btn.setToolTip(f"Revert {tbl.name} to stock")
        rev_btn.setStyleSheet(
            "QToolButton { background: transparent; border: none; padding: 0; "
            "min-height: 0px; border-radius: 2px; } "
            f"QToolButton:hover {{ background-color: {t.raised}; }}"
        )
        rev_btn.clicked.connect(lambda _c=False, tid=tbl.id: self._revert_single_param(tid))
        rev_btn.setVisible(is_modified and self._view_mode == "current")

        name_wrap = QWidget(row_widget)
        name_wrap.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        nrow = QHBoxLayout(name_wrap)
        nrow.setContentsMargins(0, 0, 0, 0)
        nrow.setSpacing(5)
        name_lbl = QLabel(tbl.name, name_wrap)
        name_lbl.setWordWrap(False)
        name_lbl.setSizePolicy(QSizePolicy.Policy.Maximum, QSizePolicy.Policy.Preferred)
        name_lbl.setStyleSheet(
            self._name_lbl_style(is_modified=is_modified, is_cmp_diff=is_cmp_diff)
        )
        name_lbl.setToolTip(self._param_help_text(tbl))
        nrow.addWidget(name_lbl, 0)

        help_btn = QPushButton("?", name_wrap)
        help_btn.setObjectName("HelpBadgeBtn")
        help_btn.setFixedSize(16, 16)
        help_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        help_btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        help_btn.setToolTip(self._param_help_text(tbl))
        help_btn.clicked.connect(lambda _c=False, b=help_btn, tb=tbl: self._show_help_popup(b, tb))
        nrow.addWidget(help_btn, 0, Qt.AlignmentFlag.AlignVCenter)
        nrow.addWidget(rev_btn, 0, Qt.AlignmentFlag.AlignVCenter)

        live_badge = QLabel("", name_wrap)
        live_badge.setObjectName("ParamLiveBadge")
        live_badge.setFixedHeight(16)
        self._apply_live_badge(live_badge, tbl, live_ctx, is_modified=is_modified)
        nrow.addWidget(live_badge, 0, Qt.AlignmentFlag.AlignVCenter)

        cmp_badge = QLabel("", name_wrap)
        cmp_badge.setObjectName("ParamCmpBadge")
        cmp_badge.setFixedHeight(16)
        cmp_badge.hide()
        nrow.addWidget(cmp_badge, 0, Qt.AlignmentFlag.AlignVCenter)
        nrow.addStretch(1)

        row_ref: _ParamRowRef = {
            "tbl": tbl,
            "name_lbl": name_lbl,
            "help_btn": help_btn,
            "rev_btn": rev_btn,
            "live_badge": live_badge,
            "cmp_badge": cmp_badge,
            "modified": is_modified,
            "cmp_differs": is_cmp_diff,
        }
        return name_wrap, row_ref

    def _show_bit_help_popup(self, btn: QPushButton, tbl: TableDef, bit: BitDef) -> None:
        self._set_inspector(tbl, active_bit=bit)
        QToolTip.showText(
            btn.mapToGlobal(QPoint(0, btn.height() + 2)), bit_help_text(tbl, bit), btn
        )

    def _apply_non_scalar_badge(
        self,
        badge: QLabel,
        kind: str,
        cmp_only: ParamCompareInfo | None,
        tbl: TableDef,
    ) -> None:
        apply_cmp_badge(
            badge,
            resolve_non_scalar_badge(
                kind,
                self._view_mode,
                cmp_only,
                self._theme,
                is_patch_only=tbl.feature_id is not None,
            ),
        )

    def _populate_bitwise_row(self, ctx: _RowBuildCtx, name_wrap: QWidget) -> QWidget | None:
        t = self._theme
        vbox_row = QVBoxLayout(ctx.row_widget)
        vbox_row.setContentsMargins(10, 5, 8, 6)
        vbox_row.setSpacing(4)
        top_line = QHBoxLayout()
        top_line.setContentsMargins(0, 0, 0, 0)
        top_line.setSpacing(6)
        top_line.addWidget(name_wrap, 1)
        vbox_row.addLayout(top_line)

        state_map = resolve_bitwise_display_states(
            ctx.session, ctx.tbl.id, self._view_mode, ctx.cmp_info
        )
        try:
            stock_map = ctx.session.read_bitwise_state(ctx.tbl.id, source="stock")
        except (ValueError, IndexError, KeyError):
            stock_map = {}
        cmp_only = ctx.cmp_info if ctx.session.has_compare else None
        self._apply_non_scalar_badge(ctx.row_ref["cmp_badge"], "bitwise", cmp_only, ctx.tbl)
        query = self.search_input.text().strip().lower()
        primary_ctrl, bit_checks, bit_labels = populate_bitwise_controls(
            ctx.row_widget,
            vbox_row,
            ctx.tbl,
            state_map=state_map,
            stock_map=stock_map,
            cmp_only=cmp_only,
            theme=t,
            editable=self._view_mode == "current",
            query=query,
            row_filter=ctx.row_filter,
            on_toggle_bit=lambda b, val, tid=ctx.tbl.id, tb=ctx.tbl: (
                self._set_inspector(tb, active_bit=b),
                self._commit_bit(tid, b.name, enabled=val),
            ),
            on_help_bit=lambda btn, b, tb=ctx.tbl: self._show_bit_help_popup(btn, tb, b),
        )
        ctx.row_ref["kind"] = "bitwise"
        ctx.row_ref["checks"] = bit_checks
        ctx.row_ref["check_labels"] = bit_labels
        return primary_ctrl

    def _populate_switch_seg_control(self, ctx: _RowBuildCtx, hbox: QHBoxLayout) -> QWidget | None:
        disp_name, _unk = resolve_switch_display_state(
            ctx.session, ctx.tbl.id, self._view_mode, ctx.cmp_info
        )
        cmp_only = ctx.cmp_info if ctx.session.has_compare else None
        self._apply_non_scalar_badge(ctx.row_ref["cmp_badge"], "switch_seg", cmp_only, ctx.tbl)
        editable = self._view_mode == "current"
        seg_box = QHBoxLayout()
        seg_box.setSpacing(2)
        seg_btns: list[tuple[str, bool, QPushButton]] = []
        primary_ctrl: QWidget | None = None
        for idx, st in enumerate(ctx.tbl.states or ()):
            active = disp_name is not None and st.name.casefold() == disp_name.casefold()
            low = st.name.lower()
            short_txt = (
                "ON"
                if low in ("enabled", "on")
                else ("OFF" if low in ("disabled", "off") else st.name)
            )
            b = QPushButton(short_txt, ctx.row_widget)
            b.setFixedHeight(21)
            is_on = short_txt == "ON" or (short_txt != "OFF" and idx == 0)
            b.setStyleSheet(self._switch_btn_style(active=active, is_on=is_on))
            b.setEnabled(editable)
            b.installEventFilter(ctx.row_filter)
            b.clicked.connect(
                lambda _c=False, tid=ctx.tbl.id, sname=st.name, tb=ctx.tbl: (
                    self._set_inspector(tb),
                    self._commit_switch(tid, sname),
                )
            )
            if primary_ctrl is None:
                primary_ctrl = b
            seg_btns.append((st.name, is_on, b))
            seg_box.addWidget(b)
        hbox.addLayout(seg_box)
        ctx.row_ref["kind"] = "switch_seg"
        ctx.row_ref["buttons"] = seg_btns
        return primary_ctrl

    def _populate_switch_combo_control(self, ctx: _RowBuildCtx, hbox: QHBoxLayout) -> QWidget:
        combo = QComboBox(ctx.row_widget)
        combo.setFixedHeight(22)
        combo.setMinimumWidth(118)
        combo.setMaximumWidth(165)
        combo.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToContentsOnFirstShow)
        for st in ctx.tbl.states or ():
            combo.addItem(st.name, st.name)
        disp_name, unk_lbl = resolve_switch_display_state(
            ctx.session, ctx.tbl.id, self._view_mode, ctx.cmp_info
        )
        apply_switch_combo_state(
            combo,
            state_name=disp_name,
            unknown_label=unk_lbl,
            enabled=self._view_mode == "current",
        )
        cmp_only = ctx.cmp_info if ctx.session.has_compare else None
        self._apply_non_scalar_badge(ctx.row_ref["cmp_badge"], "switch_combo", cmp_only, ctx.tbl)
        combo.installEventFilter(ctx.row_filter)
        combo.currentIndexChanged.connect(
            lambda _i, tid=ctx.tbl.id, cb=combo, tb=ctx.tbl: (
                self._set_inspector(tb),
                self._commit_switch(tid, cb.currentData()),
            )
        )
        hbox.addWidget(combo)
        ctx.row_ref["kind"] = "switch_combo"
        ctx.row_ref["combo"] = combo
        return combo

    def _populate_scalar_control(self, ctx: _RowBuildCtx, hbox: QHBoxLayout) -> QWidget:
        scaling = ctx.session.active_scaling(ctx.tbl.id)
        try:
            val = ctx.session.read_cell(ctx.tbl.id, 0, 0)
        except (ValueError, IndexError, KeyError):
            val = math.nan
        cur_txt = scaling.format_value(val)
        pres = resolve_scalar_presentation(
            ScalarRowContext(
                cur_txt=cur_txt,
                scaling_writable=scaling.is_writable,
                is_modified=ctx.is_modified,
                has_compare=ctx.session.has_compare,
                view_mode=self._view_mode,
                is_patch_only=ctx.tbl.feature_id is not None,
            ),
            ctx.cmp_info,
            self._theme,
        )
        edit = _ScalarParamEdit(pres.display_text, ctx.row_widget)
        edit.setAlignment(Qt.AlignmentFlag.AlignRight)
        edit.setFixedSize(84, 22)
        edit.setReadOnly(pres.read_only)
        edit.setToolTip(pres.tooltip)
        edit.setStyleSheet(
            self._scalar_edit_style(
                is_modified=ctx.is_modified,
                color_override=pres.value_color,
            )
        )
        apply_cmp_badge(ctx.row_ref["cmp_badge"], pres.badge)
        edit.focused.connect(lambda tb=ctx.tbl: self._set_inspector(tb))
        edit.step_requested.connect(
            lambda direction, coarse, tid=ctx.tbl.id, tb=ctx.tbl: self._step_scalar(
                tid, tb, direction, coarse=coarse
            )
        )
        edit.revert_text_requested.connect(
            lambda tid=ctx.tbl.id, ed=edit: self._reset_scalar_text(tid, ed)
        )
        edit.focus_step_requested.connect(
            lambda delta, idx=ctx.focus_idx: self._jump_focus(idx, delta)
        )
        edit.editingFinished.connect(
            lambda tid=ctx.tbl.id, ed=edit, tb=ctx.tbl: (
                self._set_inspector(tb),
                self._commit_scalar(tid, ed),
            )
        )
        hbox.addWidget(edit)
        unit_lbl = QLabel(scaling.units, ctx.row_widget)
        unit_lbl.setStyleSheet(
            f"color: {self._theme.muted}; font-family: {MONO_CSS}; "
            "font-size: 10px; border: none; background: transparent;"
        )
        unit_lbl.setVisible(bool(scaling.units) and pres.show_units)
        hbox.addWidget(unit_lbl)
        ctx.row_ref["kind"] = "scalar"
        ctx.row_ref["edit"] = edit
        ctx.row_ref["unit_lbl"] = unit_lbl
        ctx.row_ref["scaling"] = scaling
        return edit

    def _add_param_row(
        self, tbl: TableDef, live_ctx: _ParamLiveContext, *, is_modified: bool
    ) -> None:
        session = live_ctx.session
        row_widget = QFrame(self._container)
        row_widget.setObjectName("ParamRow")
        row_widget.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Minimum)
        self._row_frames[tbl.id] = row_widget

        focus_idx = len(self._param_controls)
        row_filter = _ParamRowEventFilter(
            on_focus=lambda tb=tbl: self._set_inspector(tb),
            on_focus_step=lambda delta, idx=focus_idx: self._jump_focus(idx, delta),
            parent=row_widget,
        )
        row_widget.installEventFilter(row_filter)
        cmp_info = resolve_param_compare_info(session, tbl.id, self._view_mode)
        is_cmp_diff = bool(session.has_compare and cmp_info is not None and cmp_info.differs)
        name_wrap, row_ref = self._build_row_name_header(
            row_widget, tbl, live_ctx, is_modified=is_modified, is_cmp_diff=is_cmp_diff
        )
        ctx = _RowBuildCtx(
            row_widget=row_widget,
            session=session,
            tbl=tbl,
            row_filter=row_filter,
            row_ref=row_ref,
            focus_idx=focus_idx,
            is_modified=is_modified,
            cmp_info=cmp_info,
        )

        primary_ctrl: QWidget | None = None
        if tbl.is_bitwise and tbl.bits is not None and len(tbl.bits) > 0:
            primary_ctrl = self._populate_bitwise_row(ctx, name_wrap)
        else:
            row_widget.setMinimumHeight(29)
            hbox = QHBoxLayout(row_widget)
            hbox.setContentsMargins(10, 3, 8, 3)
            hbox.setSpacing(6)
            hbox.addWidget(name_wrap, 1)

            states = tbl.states
            if (
                tbl.is_switch
                and states is not None
                and len(states) == 2
                and all(len(st.name) <= 9 for st in states)
            ):
                primary_ctrl = self._populate_switch_seg_control(ctx, hbox)
            elif tbl.is_switch and states is not None and len(states) > 0:
                primary_ctrl = self._populate_switch_combo_control(ctx, hbox)
            elif tbl.is_switch or tbl.is_bitwise or tbl.storage_type == "bloblist":
                raw_txt = resolve_raw_hex_display(session, tbl.id, self._view_mode, cmp_info)
                raw_lbl = QLabel(raw_txt, row_widget)
                raw_lbl.setStyleSheet(
                    f"color: {self._theme.muted}; font-family: {MONO_CSS}; "
                    "font-size: 10px; border: none; background: transparent;"
                )
                raw_lbl.setToolTip("Read-only raw bytes (no states/bits declared)")
                hbox.addWidget(raw_lbl)
                self._apply_non_scalar_badge(
                    row_ref["cmp_badge"],
                    "raw_hex",
                    cmp_info if session.has_compare else None,
                    tbl,
                )
                row_ref["kind"] = "raw_hex"
                row_ref["raw_lbl"] = raw_lbl
            else:
                primary_ctrl = self._populate_scalar_control(ctx, hbox)

        if primary_ctrl is not None:
            self._param_controls.append((tbl.id, primary_ctrl))
        self._row_refs[tbl.id] = row_ref
        self._container_layout.addWidget(row_widget)
