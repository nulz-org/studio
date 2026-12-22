"""Live Tuning signal bridge, resource formatting helpers, and status popover widget."""

from __future__ import annotations

import contextlib
import time
from typing import TYPE_CHECKING, Protocol

from PySide6.QtCore import QObject, Qt, Signal
from PySide6.QtWidgets import (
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

if TYPE_CHECKING:
    from collections.abc import Callable

    from PySide6.QtGui import QHideEvent

    from nulz.qt_ui.shell import DashboardMainWindow
    from nulz.rom.engine import RomSession
    from nulz.rom.live_tuning import (
        LiveAllocationItem,
        LiveResourceUsage,
        LiveTuningManagerProtocol,
        LiveTuningStatus,
    )


class _LiveTuningSignalBridge(QObject):
    """Thread-safe Qt signal bridge for Live Tuning lifecycle and status notifications."""

    bus_event = Signal(str)
    status_changed = Signal(object, object)


class _LivePopoverHost(Protocol):
    window: DashboardMainWindow

    @property
    def session(self) -> RomSession | None: ...

    @property
    def live_tuning(self) -> LiveTuningManagerProtocol | None: ...

    def live_status_for(self, mgr: LiveTuningManagerProtocol | None) -> LiveTuningStatus: ...

    def has_live_tuning_provider(self, session: RomSession | None) -> bool: ...

    def close_live_popover(self) -> None: ...

    def reposition_live_popover(self, popover: _LiveTuningPopover) -> None: ...

    def prompt_disable_live_tuning(self) -> LiveTuningStatus | None: ...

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
    low = str(text or "").strip().lower()
    return bool(low and ("flash_only" in low or "flash-only" in low))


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

    def _add_resource_section(self, st: LiveTuningStatus) -> None:
        if not (st.armed or st.locked_keep_ram or st.active_allocation_count > 0):
            return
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

    def _add_actions_section(
        self,
        st: LiveTuningStatus,
        session: RomSession | None,
        mgr: LiveTuningManagerProtocol | None,
        *,
        lt_avail: bool,
    ) -> None:
        plugin = self._plugin
        t = plugin.window.theme
        sep2 = QFrame(self)
        sep2.setFrameShape(QFrame.Shape.HLine)
        sep2.setStyleSheet(f"color: {t.thin};")
        self._root.addWidget(sep2)

        has_edits = bool(
            session is not None
            and (
                session.total_modified_cells() > 0
                or session.modified_byte_count() > 0
                or st.active_allocation_count > 0
                or st.locked_keep_ram
            )
        )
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
            enabled=lt_avail,
        )
        self._add_action_button(
            "reconnect",
            "Reconnect Sync",
            lambda: plugin.live_reconnect_sync(interactive=True),
            enabled=lt_avail,
        )
        if st.locked_keep_ram or st.ram_diverged or st.active_allocation_count > 0:
            self._add_action_button(
                "revert",
                "Revert RAM to Flash",
                lambda: plugin.live_revert_all(interactive=True),
                enabled=mgr is not None,
            )
        if has_edits:
            self._add_action_button(
                "commit",
                "Commit Changes to Flash...",
                plugin.commit_live_to_rom_flash,
                enabled=session is not None,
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
        session = plugin.session
        t = plugin.window.theme
        mgr = (
            plugin.live_tuning
            if (plugin.live_tuning is not None and plugin.live_tuning.session is session)
            else None
        )
        st = plugin.live_status_for(mgr)
        lt_avail = session is not None and (
            mgr is not None or plugin.has_live_tuning_provider(session)
        )

        self.setStyleSheet(
            f"QFrame#LiveTuningPopover {{ background-color: {t.surface}; "
            f"border: 1px solid {t.line}; border-radius: 6px; }}"
        )

        self._add_header_section(st, session)
        self._add_resource_section(st)
        self._add_allocations_section(st, mgr)

        if st.last_error and not _is_flash_only_notice(st.last_error):
            err_col = "#ef4444" if t.is_dark else "#dc2626"
            err_lbl = QLabel(st.last_error, self)
            err_lbl.setWordWrap(True)
            err_lbl.setStyleSheet(
                f"color: {err_col}; font-size: {scaled_px(10)}px; "
                "border: none; background: transparent;"
            )
            self._root.addWidget(err_lbl)

        self._add_actions_section(st, session, mgr, lt_avail=lt_avail)

        self.adjustSize()
        if self.isVisible():
            self._plugin.reposition_live_popover(self)

    def _on_unmap_item(self, item_id: str) -> None:
        gen_before = self._rebuild_gen
        self._plugin.live_unmap_item(item_id, interactive=True)
        if self.isVisible() and self._rebuild_gen == gen_before:
            self.rebuild()
