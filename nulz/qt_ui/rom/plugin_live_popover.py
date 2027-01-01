"""Live Tuning signal bridge, resource formatting helpers, and status popover widget."""

from __future__ import annotations

import contextlib
import inspect
import time
from collections.abc import Iterable
from typing import TYPE_CHECKING, Protocol

from PySide6.QtCore import QObject, QPoint, Qt, Signal
from PySide6.QtWidgets import (
    QApplication,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLayout,
    QProgressBar,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

from nulz.qt_ui.icons import render_pixmap
from nulz.qt_ui.theme import MONO_CSS, scaled_px
from nulz.rom.codec import Transaction

if TYPE_CHECKING:
    from collections.abc import Callable

    from PySide6.QtGui import QHideEvent

    from nulz.qt_ui.rom.ui_helpers import LiveTuningUiState
    from nulz.qt_ui.shell import DashboardMainWindow
    from nulz.rom.defs import AxisDef, TableDef
    from nulz.rom.engine import RomSession
    from nulz.rom.live_tuning import (
        LiveAllocationItem,
        LiveResourceUsage,
        LiveTuningManagerProtocol,
        LiveTuningStatus,
    )

_FLASH_ONLY_TOAST_KEY = "rom.live.flash_only"
_HARD_ERROR_MARKERS = (
    "refused",
    "unmapped",
    "unknown rom",
    "diverged",
    "rejected",
    "timeout",
    "failed",
    "out of range",
    "denied",
)


def _iter_non_text(raw: object) -> Iterable[object]:
    if isinstance(raw, Iterable) and not isinstance(raw, (str, bytes)):
        return raw
    return ()


def _call_manager_disarm(mgr: LiveTuningManagerProtocol, *, revert: bool) -> LiveTuningStatus:
    use_lock_keep_ram = False
    with contextlib.suppress(TypeError, ValueError):
        sig = inspect.signature(mgr.disarm)
        use_lock_keep_ram = "lock_keep_ram" in sig.parameters
    if use_lock_keep_ram:
        return mgr.disarm(revert=revert, lock_keep_ram=not revert)
    return mgr.disarm(revert=revert)


class _LiveTuningSignalBridge(QObject):
    """Thread-safe Qt signal bridge for Live Tuning lifecycle and status notifications."""

    bus_event = Signal(str)
    status_changed = Signal(object, object)


class _LivePopoverHost(Protocol):
    window: DashboardMainWindow

    def live_tuning_ui_state(self) -> LiveTuningUiState: ...

    def close_live_popover(self) -> None: ...

    def reposition_live_popover(self, popover: _LiveTuningPopover) -> None: ...

    def prompt_disable_live_tuning(
        self, *, parent: QWidget | None = None
    ) -> LiveTuningStatus | None: ...

    def live_verify_readback(self, *, interactive: bool = False) -> bool: ...

    def commit_live_to_rom_flash(self) -> None: ...

    def arm_live_tuning(
        self,
        *,
        session_key: int | None = None,
        expected_fingerprint: int | None = None,
        interactive: bool = False,
    ) -> LiveTuningStatus | None: ...

    def live_reconnect_sync(
        self, *, interactive: bool = False
    ) -> tuple[LiveAllocationItem, ...]: ...

    def live_revert_all(self, *, interactive: bool = False) -> LiveTuningStatus | None: ...

    def live_unmap_item(
        self, item_id: str, *, interactive: bool = False
    ) -> LiveTuningStatus | None: ...


def _is_flash_only_notice(text: str) -> bool:
    """Return True only for benign flash-only notices (never fail-closed refusal/error text)."""
    low = str(text or "").strip().lower()
    if not low or ("flash_only" not in low and "flash-only" not in low):
        return False
    return not any(marker in low for marker in _HARD_ERROR_MARKERS)


def _is_benign_flash_only_status(status: LiveTuningStatus) -> bool:
    """Return True when ``status.last_error`` is a non-fatal flash-only notice."""
    if status.ram_diverged or not status.last_error:
        return False
    return _is_flash_only_notice(status.last_error)


def _format_flash_only_notice(
    table_name: str | None = None,
    *,
    axis_name: str | None = None,
) -> str:
    has_table = table_name is not None and bool(table_name)
    has_axis = axis_name is not None and bool(axis_name)
    if has_table and has_axis:
        return (
            f"{table_name} ({axis_name} axis) is flash-only: edit saved to local ROM buffer only "
            "(not written to ECU RAM; flash ROM to apply)."
        )
    if has_table:
        return (
            f"{table_name} is flash-only: edit saved to local ROM buffer only "
            "(not written to ECU RAM; flash ROM to apply)."
        )
    return (
        "Flash-only edit: saved to local ROM buffer only "
        "(not written to ECU RAM; flash ROM to apply)."
    )


def _ranges_overlap(start_a: int, len_a: int, start_b: int, len_b: int) -> bool:
    return start_a < start_b + len_b and start_b < start_a + len_a


def _is_axis_live_tunable(ax: AxisDef) -> bool:
    return ax.live_tuning is not None and ax.live_tuning.is_live_tunable


def _axis_differs_from_stock(session: RomSession, ax: AxisDef) -> bool:
    if ax.address is None:
        return False
    ax_len = max(1, ax.byte_length)
    buf_len = len(session.working)
    for base in ax.all_addresses:
        end = base + ax_len
        if (
            base >= 0
            and end <= buf_len
            and session.working[base:end] != session.stock_bytes[base:end]
        ):
            return True
    return False


def _tx_touches_axis(tx: Transaction, ax: AxisDef) -> bool:
    if ax.address is None:
        return False
    ax_len = max(1, ax.byte_length)
    return any(
        _ranges_overlap(ch.offset, max(1, len(ch.after)), base, ax_len)
        for ch in tx.changes
        for base in ax.all_addresses
    )


def _table_axes(tbl: TableDef) -> tuple[tuple[str, AxisDef], ...]:
    axes: list[tuple[str, AxisDef]] = []
    if tbl.x_axis is not None:
        axes.append(("x", tbl.x_axis))
    if tbl.y_axis is not None:
        axes.append(("y", tbl.y_axis))
    return tuple(axes)


def _modified_flash_only_targets(session: RomSession | None) -> dict[str, str]:
    """Return ``{notice_key: display_label}`` for all modified flash-only tables and axes."""
    if session is None:
        return {}
    targets: dict[str, str] = {}
    for tbl in session.definition.tables:
        is_live = tbl.live_tuning is not None and tbl.live_tuning.is_live_tunable
        if not is_live:
            if session.is_table_modified(tbl.id) or any(
                _axis_differs_from_stock(session, ax) for _k, ax in _table_axes(tbl)
            ):
                targets[tbl.id] = tbl.name
            continue
        for ax_key, ax in _table_axes(tbl):
            if (
                ax.address is not None
                and not _is_axis_live_tunable(ax)
                and _axis_differs_from_stock(session, ax)
            ):
                targets[f"{tbl.id}:{ax_key}"] = f"{tbl.name} ({ax.name} axis)"
    return targets


def _flash_only_notice_for_transaction(
    session: RomSession,
    tx: object,
) -> tuple[str, str] | None:
    """Return ``(notice_key, message)`` if ``tx`` leaves local-only edits on a flash-only target."""
    if not isinstance(tx, Transaction) or not tx.changes or tx.table_id is None or not tx.table_id:
        return None
    try:
        tbl = session.table(tx.table_id)
    except KeyError:
        return None
    is_live = tbl.live_tuning is not None and tbl.live_tuning.is_live_tunable
    if not is_live:
        if session.is_table_modified(tbl.id) or any(
            _tx_touches_axis(tx, ax) and _axis_differs_from_stock(session, ax)
            for _k, ax in _table_axes(tbl)
        ):
            return (tbl.id, _format_flash_only_notice(tbl.name))
        return None
    for ax_key, ax in _table_axes(tbl):
        if (
            ax.address is not None
            and not _is_axis_live_tunable(ax)
            and _tx_touches_axis(tx, ax)
            and _axis_differs_from_stock(session, ax)
        ):
            return (f"{tbl.id}:{ax_key}", _format_flash_only_notice(tbl.name, axis_name=ax.name))
    return None


def _reposition_popover_to_anchor(anchor_widget: QWidget, popover: QWidget) -> None:
    anchor = anchor_widget.mapToGlobal(anchor_widget.rect().bottomLeft())
    pos = QPoint(anchor.x(), anchor.y() + 4)
    screens = QApplication.screens()
    screen = QApplication.screenAt(anchor) or (screens[0] if screens else None)
    if screen is not None:
        avail = screen.availableGeometry()
        w = popover.sizeHint().width()
        h = popover.sizeHint().height()
        if pos.x() + w > avail.right() - 6:
            pos.setX(max(avail.left() + 6, avail.right() - w - 6))
        if pos.y() + h > avail.bottom() - 6:
            pos.setY(
                max(
                    avail.top() + 6,
                    anchor_widget.mapToGlobal(QPoint(0, 0)).y() - h - 4,
                )
            )
    popover.move(pos)


def _format_name_preview(items: Iterable[str], *, limit: int) -> str:
    seq = tuple(items)
    preview = ", ".join(seq[:limit])
    if len(seq) > limit:
        preview += f", +{len(seq) - limit} more"
    return preview


def _pill_badge_state(st: LiveTuningStatus, *, is_dark: bool) -> tuple[str, str, str]:
    if st.ram_diverged:
        return ("Live \u00b7 Diverged", "#ef4444" if is_dark else "#dc2626", "Diverged")
    if st.armed:
        return (
            f"Live \u00b7 {_pill_resource_badge(st)}",
            "#22c55e" if is_dark else "#16a34a",
            f"Enabled ({_format_resource_summary(st, sep=', ')})",
        )
    if st.locked_keep_ram:
        return (
            "Live \u00b7 RAM active",
            "#f59e0b" if is_dark else "#d97706",
            "RAM active (until ignition off)",
        )
    return ("Live", "#6b7280" if is_dark else "#9ca3af", "Off")


def _live_status_pill_presentation(
    st: LiveTuningStatus,
    *,
    is_dark: bool,
) -> tuple[str, str, str]:
    """Return ``(text, dot_hex, tooltip)`` for the topbar Live Edit status pill."""
    text, dot_col, status_desc = _pill_badge_state(st, is_dark=is_dark)
    tip_lines = [f"Live Edit: {status_desc}"]
    if st.fingerprint_hex:
        tip_lines.append(f"ECU Fingerprint: {st.fingerprint_hex}")
    if st.allocations:
        alloc_names = _format_name_preview(
            (f"{a.item_id} {a.table_name} ({a.length} B)" for a in st.allocations),
            limit=6,
        )
        tip_lines.append(f"Active RAM allocations: {alloc_names}")
    if st.last_error and not _is_benign_flash_only_status(st):
        tip_lines.append(f"Last error: {st.last_error}")
    return text, dot_col, "\n".join(tip_lines)


def _format_resource_summary(status: LiveTuningStatus, *, sep: str = "  \u00b7  ") -> str:
    parts: list[str] = []
    for res in status.resources:
        text = res.format_short()
        if res.total > 0 and res.unit:
            text = f"{text} ({res.pct}%)"
        parts.append(text)
    if parts:
        return sep.join(parts)
    return f"Active: {status.active_allocation_count}"


def _primary_resource_meter(status: LiveTuningStatus) -> LiveResourceUsage | None:
    metered = [r for r in status.resources if r.total > 0]
    if not metered:
        return None
    for res in metered:
        if res.unit:
            return res
    return metered[0]


def _pill_resource_badge(status: LiveTuningStatus) -> str:
    if status.resources:
        first = status.resources[0]
        if first.total > 0:
            return f"{first.used}/{first.total}"
        return str(first.used)
    return str(status.active_allocation_count)


class _LiveTuningPopover(QFrame):
    """Compact popup panel for Live Edit status, resource usage, allocations, and actions."""

    def __init__(
        self,
        plugin: _LivePopoverHost,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(
            parent,
            Qt.WindowType.Popup | Qt.WindowType.FramelessWindowHint,
        )
        self.setObjectName("LiveTuningPopover")
        self._plugin = plugin
        self._item_unmap_buttons: dict[str, QPushButton] = {}
        self.action_buttons: dict[str, QPushButton] = {}
        self.header_label: QLabel | None = None
        self.pool_bar: QProgressBar | None = None
        self.pool_summary_label: QLabel | None = None
        self._rebuild_gen: int = 0
        self._last_hidden_at: float = 0.0
        self.setMinimumWidth(scaled_px(292))
        self.setMaximumWidth(scaled_px(340))
        self._root = QVBoxLayout(self)
        self._root.setContentsMargins(10, 10, 10, 10)
        self._root.setSpacing(8)
        self.rebuild()

    @property
    def last_hidden_at(self) -> float:
        return self._last_hidden_at

    def hideEvent(self, event: QHideEvent) -> None:
        self._last_hidden_at = time.monotonic()
        super().hideEvent(event)

    def _clear_layout(self, layout: QLayout) -> None:
        while layout.count():
            item = layout.takeAt(0)
            if item is None:
                continue
            w = item.widget()
            if w is not None:
                w.hide()
                w.deleteLater()
            else:
                sub_layout = item.layout()
                if sub_layout is not None:
                    self._clear_layout(sub_layout)
                    sub_layout.deleteLater()

    def _add_header_section(self, st: LiveTuningStatus, session: RomSession | None) -> None:
        t = self._plugin.window.theme
        if st.ram_diverged:
            status_text = "Live Edit: Diverged"
            dot_col = "#ef4444" if t.is_dark else "#dc2626"
        elif st.armed:
            status_text = "Live Edit: Enabled"
            dot_col = "#22c55e" if t.is_dark else "#16a34a"
        elif st.locked_keep_ram:
            status_text = "Live Edit: RAM active"
            dot_col = "#f59e0b" if t.is_dark else "#d97706"
        else:
            status_text = "Live Edit: Off"
            dot_col = "#6b7280" if t.is_dark else "#9ca3af"

        hdr_row = QHBoxLayout()
        hdr_row.setContentsMargins(0, 0, 0, 0)
        hdr_row.setSpacing(6)

        dot_lbl = QLabel(self)
        dot_sz = scaled_px(12)
        dot_lbl.setPixmap(render_pixmap("rec", dot_col, dot_sz))
        dot_lbl.setFixedSize(dot_sz, dot_sz)
        hdr_row.addWidget(dot_lbl, 0, Qt.AlignmentFlag.AlignVCenter)

        self.header_label = QLabel(status_text, self)
        self.header_label.setStyleSheet(
            f"color: {t.text}; font-size: {scaled_px(12)}px; font-weight: 700; "
            "border: none; background: transparent;"
        )
        hdr_row.addWidget(self.header_label, 1)

        rom_id_txt = session.definition.rom_id.xmlid if session is not None else ""
        if rom_id_txt:
            rom_lbl = QLabel(rom_id_txt, self)
            rom_lbl.setStyleSheet(
                f"color: {t.muted}; font-family: {MONO_CSS}; font-size: {scaled_px(10)}px; "
                "border: none; background: transparent;"
            )
            if st.fingerprint_hex:
                rom_lbl.setToolTip(f"ECU build fingerprint: {st.fingerprint_hex}")
            hdr_row.addWidget(rom_lbl, 0, Qt.AlignmentFlag.AlignVCenter)
        self._root.addLayout(hdr_row)

    def _add_resource_section(self, ui_state: LiveTuningUiState) -> None:
        if not ui_state.active:
            return
        st = ui_state.status
        t = self._plugin.window.theme
        self.pool_summary_label = QLabel(_format_resource_summary(st), self)
        self.pool_summary_label.setStyleSheet(
            f"color: {t.soft}; font-family: {MONO_CSS}; font-size: {scaled_px(10)}px; "
            "border: none; background: transparent;"
        )
        self._root.addWidget(self.pool_summary_label)

        primary = _primary_resource_meter(st)
        if primary is not None:
            pct = primary.pct
            self.pool_bar = QProgressBar(self)
            self.pool_bar.setTextVisible(False)
            self.pool_bar.setFixedHeight(6)
            self.pool_bar.setRange(0, max(1, primary.total))
            self.pool_bar.setValue(min(max(1, primary.total), max(0, primary.used)))
            bar_col = "#ef4444" if pct >= 95 else ("#f59e0b" if pct >= 80 else "#22c55e")
            self.pool_bar.setStyleSheet(
                f"QProgressBar {{ background-color: {t.bg}; border: 1px solid {t.thin}; "
                "border-radius: 3px; } "
                f"QProgressBar::chunk {{ background-color: {bar_col}; border-radius: 2px; }}"
            )
            self._root.addWidget(self.pool_bar)

    def _build_allocation_row(
        self,
        list_host: QWidget,
        alloc: LiveAllocationItem,
        *,
        can_unmap: bool,
    ) -> QWidget:
        t = self._plugin.window.theme
        row_w = QWidget(list_host)
        row_w.setStyleSheet("background: transparent; border: none;")
        row_l = QHBoxLayout(row_w)
        row_l.setContentsMargins(0, 0, 0, 0)
        row_l.setSpacing(6)

        name_lbl = QLabel(alloc.table_name or alloc.item_id, row_w)
        name_lbl.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        tip_parts = [alloc.table_name or alloc.item_id]
        if alloc.detail:
            tip_parts.append(alloc.detail)
        tip_parts.append(f"ROM 0x{alloc.rom_addr:06X}, {alloc.length} B")
        name_lbl.setToolTip(" | ".join(tip_parts))
        name_lbl.setStyleSheet(
            f"color: {t.text}; font-size: {scaled_px(11)}px; border: none; background: transparent;"
        )
        row_l.addWidget(name_lbl, 1)

        len_lbl = QLabel(f"{alloc.length} B", row_w)
        len_lbl.setStyleSheet(
            f"color: {t.muted}; font-family: {MONO_CSS}; font-size: {scaled_px(10)}px; "
            "border: none; background: transparent;"
        )
        row_l.addWidget(len_lbl, 0)

        unmap_btn = QPushButton("Unmap", row_w)
        unmap_btn.setFixedHeight(scaled_px(21))
        unmap_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        unmap_btn.setStyleSheet(f"font-size: {scaled_px(10)}px; padding: 0px 6px; min-height: 0px;")
        unmap_btn.setEnabled(can_unmap)
        if not can_unmap:
            unmap_btn.setToolTip("Enable Live Edit to unmap individual RAM allocations")
        unmap_btn.clicked.connect(
            lambda _c=False, item_id=alloc.item_id: self._on_unmap_item(item_id)
        )
        self._item_unmap_buttons[alloc.item_id] = unmap_btn
        row_l.addWidget(unmap_btn, 0)
        return row_w

    def _add_allocations_section(
        self, st: LiveTuningStatus, mgr: LiveTuningManagerProtocol | None
    ) -> None:
        if not st.allocations:
            return
        t = self._plugin.window.theme
        sep1 = QFrame(self)
        sep1.setFrameShape(QFrame.Shape.HLine)
        sep1.setStyleSheet(f"color: {t.thin};")
        self._root.addWidget(sep1)

        slots_hdr = QLabel("Active RAM Tables", self)
        slots_hdr.setStyleSheet(
            f"color: {t.muted}; font-size: {scaled_px(10)}px; font-weight: 600; "
            "border: none; background: transparent;"
        )
        self._root.addWidget(slots_hdr)

        list_host = QWidget(self)
        list_host.setStyleSheet("background: transparent; border: none;")
        list_v = QVBoxLayout(list_host)
        list_v.setContentsMargins(0, 0, 0, 0)
        list_v.setSpacing(4)
        can_unmap = mgr is not None and st.armed
        for alloc in st.allocations:
            list_v.addWidget(self._build_allocation_row(list_host, alloc, can_unmap=can_unmap))

        if len(st.allocations) > 4:
            scroll = QScrollArea(self)
            scroll.setWidgetResizable(True)
            scroll.setFrameShape(QFrame.Shape.NoFrame)
            scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
            scroll.setMaximumHeight(scaled_px(136))
            scroll.setWidget(list_host)
            self._root.addWidget(scroll)
        else:
            self._root.addWidget(list_host)

    def _add_action_button(
        self,
        key: str,
        text: str,
        cb: Callable[[], object],
        *,
        enabled: bool = True,
        close_on_click: bool = False,
    ) -> QPushButton:
        btn = QPushButton(text, self)
        btn.setEnabled(enabled)
        btn.setMinimumHeight(scaled_px(26))
        btn.setCursor(Qt.CursorShape.PointingHandCursor)

        def _run() -> None:
            if close_on_click:
                self._plugin.close_live_popover()
                cb()
                return
            gen_before = self._rebuild_gen
            cb()
            with contextlib.suppress(RuntimeError):
                if self.isVisible() and self._rebuild_gen == gen_before:
                    self.rebuild()

        btn.clicked.connect(_run)
        self.action_buttons[key] = btn
        self._root.addWidget(btn)
        return btn

    def _add_actions_section(self, ui_state: LiveTuningUiState) -> None:
        plugin = self._plugin
        st = ui_state.status
        session = ui_state.session
        mgr = ui_state.mgr
        t = plugin.window.theme
        sep2 = QFrame(self)
        sep2.setFrameShape(QFrame.Shape.HLine)
        sep2.setStyleSheet(f"color: {t.thin};")
        self._root.addWidget(sep2)

        if st.armed:
            self._add_action_button(
                "disable",
                "Disable Live Edit...",
                plugin.prompt_disable_live_tuning,
                enabled=True,
                close_on_click=True,
            )
            self._add_action_button(
                "verify",
                "Verify RAM Readback",
                lambda: plugin.live_verify_readback(interactive=True),
                enabled=mgr is not None,
            )
            self._add_action_button(
                "commit",
                "Commit Changes to Flash...",
                plugin.commit_live_to_rom_flash,
                enabled=session is not None,
                close_on_click=True,
            )
            return

        self._add_action_button(
            "enable",
            "Enable Live Edit",
            lambda: plugin.arm_live_tuning(interactive=True),
            enabled=ui_state.available,
        )
        self._add_action_button(
            "reconnect",
            "Reconnect Sync",
            lambda: plugin.live_reconnect_sync(interactive=True),
            enabled=ui_state.available,
        )
        if ui_state.active:
            self._add_action_button(
                "revert",
                "Revert RAM to Flash",
                lambda: plugin.live_revert_all(interactive=True),
                enabled=mgr is not None,
            )
            if session is not None:
                self._add_action_button(
                    "commit",
                    "Commit Changes to Flash...",
                    plugin.commit_live_to_rom_flash,
                    enabled=True,
                    close_on_click=True,
                )

    def rebuild(self) -> None:
        self._rebuild_gen += 1
        self._clear_layout(self._root)
        self._item_unmap_buttons.clear()
        self.action_buttons.clear()
        self.pool_bar = None
        self.pool_summary_label = None

        plugin = self._plugin
        t = plugin.window.theme
        ui_state = plugin.live_tuning_ui_state()
        st = ui_state.status

        self.setStyleSheet(
            f"QFrame#LiveTuningPopover {{ background-color: {t.surface}; "
            f"border: 1px solid {t.line}; border-radius: 6px; }}"
        )

        self._add_header_section(st, ui_state.session)
        self._add_resource_section(ui_state)
        self._add_allocations_section(st, ui_state.mgr)

        if st.last_error and not _is_benign_flash_only_status(st):
            err_col = "#ef4444" if t.is_dark else "#dc2626"
            err_lbl = QLabel(st.last_error, self)
            err_lbl.setWordWrap(True)
            err_lbl.setStyleSheet(
                f"color: {err_col}; font-size: {scaled_px(10)}px; "
                "border: none; background: transparent;"
            )
            self._root.addWidget(err_lbl)

        self._add_actions_section(ui_state)

        self.adjustSize()
        if self.isVisible():
            self._plugin.reposition_live_popover(self)

    def _on_unmap_item(self, item_id: str) -> None:
        gen_before = self._rebuild_gen
        self._plugin.live_unmap_item(item_id, interactive=True)
        if self.isVisible() and self._rebuild_gen == gen_before:
            self.rebuild()
