"""Workbench extension plugin attaching the ROM calibration editor via registries."""

from __future__ import annotations

import inspect
import math
import os
from pathlib import Path
import time
from typing import TYPE_CHECKING, Any, Callable, Mapping, Sequence
import uuid

from PySide6.QtCore import QObject, QPoint, QSize, Qt, Signal
from PySide6.QtWidgets import (
    QApplication,
    QFileDialog,
    QFrame,
    QHBoxLayout,
    QInputDialog,
    QLabel,
    QMenu,
    QMessageBox,
    QProgressBar,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from nulz import settings as dashboard_settings
from nulz.extensions import (
    DockSpec,
    MenuContribution,
    MenuItemSpec,
    WidgetTypeSpec,
)
from nulz.qt_ui.icons import render_icon, render_pixmap
from nulz.qt_ui.rom.dialogs import (
    DefinitionManagerDialog,
    RomDiffSummaryDialog,
    RomInfoDialog,
    TablePropertiesDialog,
)
from nulz.qt_ui.rom.tree_dock import (
    ROM_TABLE_MIME_TYPE,
    RomCalibrationTreeDock,
)
from nulz.qt_ui.rom.widgets import (
    Rom2DWidgetCard,
    Rom3DWidgetCard,
    RomParamsWidgetCard,
)
if TYPE_CHECKING:
    from nulz.qt_ui.shell import DashboardMainWindow
from nulz.qt_ui.theme import MONO_CSS, ThemeTokens, scaled_px
from nulz.rom.def_manager import (
    DefinitionManager,
    DefinitionSourceEntry,
)
from nulz.rom.defs import (
    RomDefinitionPack,
    default_definition_pack_path,
    load_definition_pack,
)
from nulz.rom.engine import RomSession
from nulz.rom.live_tuning import (
    LiveAllocationItem,
    LiveResourceUsage,
    LiveTuningError,
    LiveTuningManagerProtocol,
    LiveTuningStatus,
)
from nulz.rom.manager import (
    CrossRomCopyResult,
    RomSessionManager,
    find_matching_table,
)
from nulz.rom.ops import TableViewMode
from nulz.rom.tracker import RomLiveTracker
from nulz.workspace import TabSpec, WidgetSpec, Workspace

ROM_DOCK_ID = "rom_tree"
ROM_MENU_ID = "rom"

ROM_WIDGET_SPECS: tuple[WidgetTypeSpec, ...] = (
    WidgetTypeSpec(
        type_id="rom3d",
        label="ROM 3D Map",
        category="calibration",
        default_w=14,
        default_h=10,
        min_w=8,
        min_h=6,
        max_channels=0,
        requires_channels=False,
        supports_alerts=False,
        compact=False,
    ),
    WidgetTypeSpec(
        type_id="rom2d",
        label="ROM 2D Map",
        category="calibration",
        default_w=12,
        default_h=7,
        min_w=6,
        min_h=5,
        max_channels=0,
        requires_channels=False,
        supports_alerts=False,
        compact=False,
    ),
    WidgetTypeSpec(
        type_id="romparams",
        label="ROM Parameters",
        category="calibration",
        default_w=10,
        default_h=9,
        min_w=6,
        min_h=5,
        max_channels=0,
        requires_channels=False,
        supports_alerts=False,
        compact=False,
    ),
)

ROM_DOCK_SPEC = DockSpec(
    dock_id=ROM_DOCK_ID,
    title="ROM Calibration",
    side="left",
    default_width=264,
    min_width=190,
    max_width=580,
    shortcut="Alt+M",
    order=10,
)


class _LiveTuningSignalBridge(QObject):
    """Thread-safe Qt signal bridge for Live Tuning lifecycle and status notifications."""

    bus_event = Signal(str)
    status_changed = Signal(object, object)


def _is_flash_only_notice(text: str) -> bool:
    low = str(text or "").strip().lower()
    return bool(low and ("flash_only" in low or "flash-only" in low))


def _format_resource_summary(
    status: LiveTuningStatus, *, sep: str = "  \u00b7  "
) -> str:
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
    """Compact popup panel for Live Edit status, resource usage, active allocations, and actions."""

    def __init__(
        self,
        plugin: RomWorkbenchPlugin,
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

    def hideEvent(self, event) -> None:
        self._last_hidden_at = time.monotonic()
        super().hideEvent(event)

    def _clear_layout(self, layout) -> None:
        while layout.count():
            item = layout.takeAt(0)
            if item is None:
                continue
            w = item.widget()
            if w is not None:
                w.hide()
                w.deleteLater()
            elif item.layout() is not None:
                sub_layout = item.layout()
                self._clear_layout(sub_layout)
                sub_layout.deleteLater()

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
            plugin._live_tuning
            if (plugin._live_tuning is not None and plugin._live_tuning.session is session)
            else None
        )
        st = plugin._live_status(mgr)
        lt_avail = (
            session is not None
            and (mgr is not None or plugin._find_live_tuning_provider(session) is not None)
        )

        self.setStyleSheet(
            f"QFrame#LiveTuningPopover {{ background-color: {t.surface}; "
            f"border: 1px solid {t.line}; border-radius: 6px; }}"
        )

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

        # 1. Header row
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

        # 2. Resource usage section when enabled, RAM active, or allocations are present.
        if st.armed or st.locked_keep_ram or st.active_allocation_count > 0:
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
                    f"border-radius: 3px; }} "
                    f"QProgressBar::chunk {{ background-color: {bar_col}; border-radius: 2px; }}"
                )
                self._root.addWidget(self.pool_bar)

        # 3. Active mapped tables list with per-item Unmap button.
        if st.allocations:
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
            for alloc in st.allocations:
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
                unmap_btn.setStyleSheet(
                    f"font-size: {scaled_px(10)}px; padding: 0px 6px; min-height: 0px;"
                )
                unmap_btn.setEnabled(mgr is not None and st.armed)
                if not st.armed:
                    unmap_btn.setToolTip(
                        "Enable Live Edit to unmap individual RAM allocations"
                    )
                unmap_btn.clicked.connect(
                    lambda _c=False, item_id=alloc.item_id: self._on_unmap_item(item_id)
                )
                self._item_unmap_buttons[alloc.item_id] = unmap_btn
                row_l.addWidget(unmap_btn, 0)
                list_v.addWidget(row_w)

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

        # 4. Real error notice (excluding calm flash_only notices)
        if st.last_error and not _is_flash_only_notice(st.last_error):
            err_col = "#ef4444" if t.is_dark else "#dc2626"
            err_lbl = QLabel(st.last_error, self)
            err_lbl.setWordWrap(True)
            err_lbl.setStyleSheet(
                f"color: {err_col}; font-size: {scaled_px(10)}px; "
                "border: none; background: transparent;"
            )
            self._root.addWidget(err_lbl)

        # 5. Action buttons
        sep2 = QFrame(self)
        sep2.setFrameShape(QFrame.Shape.HLine)
        sep2.setStyleSheet(f"color: {t.thin};")
        self._root.addWidget(sep2)

        def _add_action(
            key: str,
            text: str,
            cb: Callable[[], Any],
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
                    self._plugin._close_live_popover()
                    cb()
                    return
                gen_before = self._rebuild_gen
                cb()
                try:
                    if self.isVisible() and self._rebuild_gen == gen_before:
                        self.rebuild()
                except RuntimeError:
                    pass

            btn.clicked.connect(_run)
            self.action_buttons[key] = btn
            self._root.addWidget(btn)
            return btn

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
            _add_action(
                "disable",
                "Disable Live Edit...",
                plugin.prompt_disable_live_tuning,
                enabled=True,
                close_on_click=True,
            )
            _add_action(
                "verify",
                "Verify RAM Readback",
                lambda: plugin.live_verify_readback(interactive=True),
                enabled=mgr is not None,
            )
            _add_action(
                "commit",
                "Commit Changes to Flash...",
                plugin.commit_live_to_rom_flash,
                enabled=session is not None,
                close_on_click=True,
            )
        else:
            _add_action(
                "enable",
                "Enable Live Edit",
                lambda: plugin.arm_live_tuning(interactive=True),
                enabled=lt_avail,
            )
            _add_action(
                "reconnect",
                "Reconnect Sync",
                lambda: plugin.live_reconnect_sync(interactive=True),
                enabled=lt_avail,
            )
            if st.locked_keep_ram or st.ram_diverged or st.active_allocation_count > 0:
                _add_action(
                    "revert",
                    "Revert RAM to Flash",
                    lambda: plugin.live_revert_all(interactive=True),
                    enabled=mgr is not None,
                )
            if has_edits:
                _add_action(
                    "commit",
                    "Commit Changes to Flash...",
                    plugin.commit_live_to_rom_flash,
                    enabled=session is not None,
                    close_on_click=True,
                )

        self.adjustSize()
        if self.isVisible():
            self._plugin._reposition_live_popover(self)

    def _on_unmap_item(self, item_id: str) -> None:
        gen_before = self._rebuild_gen
        self._plugin.live_unmap_item(item_id, interactive=True)
        if self.isVisible() and self._rebuild_gen == gen_before:
            self.rebuild()


class RomWorkbenchPlugin:
    """Self-contained ROM calibration plugin registered solely through workbench extensions."""

    def __init__(self, window: DashboardMainWindow) -> None:
        self.window = window
        self.def_manager = DefinitionManager(registry=window.plugin_host.rom_formats)
        self.pack: RomDefinitionPack | None = None
        self.session_manager = RomSessionManager(
            checksum_registry=window.plugin_host.checksums
        )
        self._compare_view: TableViewMode = "current"
        self.tracker = RomLiveTracker(axis_bindings=window.plugin_host.axis_bindings)
        self.tracker.attach_controller(window.controller)
        self._live_tuning: LiveTuningManagerProtocol | None = None
        self._live_tuning_listener: Callable[[LiveTuningStatus], None] | None = None
        self._live_tuning_tx_session: RomSession | None = None
        self._live_popover: _LiveTuningPopover | None = None
        self._last_live_error_toasted: str = ""
        self._last_telemetry_ctx: dict[str, Any] | None = None
        self._lt_bridge = _LiveTuningSignalBridge(window)
        self._lt_bridge.bus_event.connect(self._handle_bus_lifecycle_event)
        self._lt_bridge.status_changed.connect(self._apply_live_tuning_status)
        if hasattr(window.controller, "add_bus_lifecycle_listener"):
            window.controller.add_bus_lifecycle_listener(self._on_bus_lifecycle_event)
        if hasattr(window.controller, "add_snapshot_listener"):
            window.controller.add_snapshot_listener(self._on_telemetry_snapshot)

        # Register calibration widget specs and Qt factories.
        for spec in ROM_WIDGET_SPECS:
            window.widget_registry.register(spec, replace=True)
        window.factory_registry.register("rom3d", self._make_rom3d_card)
        window.factory_registry.register("rom2d", self._make_rom2d_card)
        window.factory_registry.register("romparams", self._make_romparams_card)

        # Register ROM Calibration Tree side dock.
        window.dock_registry.register(ROM_DOCK_SPEC, replace=True)
        self.tree_dock = RomCalibrationTreeDock(window)
        self.tree_dock.set_live_tuning_getter(lambda: self._live_tuning)
        self.tree_dock.table_open_requested.connect(self.open_table_widget)
        self.tree_dock.table_revert_requested.connect(self._revert_single_table)
        self.tree_dock.table_properties_requested.connect(self.open_table_properties)
        self.tree_dock.table_copy_from_requested.connect(self._on_copy_table_from_open_rom)
        self.tree_dock.session_selected.connect(self.switch_active_rom)
        self.tree_dock.session_close_requested.connect(self._on_close_rom_requested)
        self.tree_dock.load_defs_requested.connect(self.open_definition_manager)
        self.tree_dock.open_rom_requested.connect(self.prompt_open_rom)
        self.tree_dock.compare_rom_requested.connect(self.prompt_compare_rom)
        self.tree_dock.export_rom_requested.connect(self.prompt_export_rom)
        self.tree_dock.open_params_requested.connect(self.open_params_widget)
        self.tree_dock.diff_requested.connect(self.open_diff_dialog)
        self.tree_dock.info_requested.connect(self.open_info_dialog)
        self.tree_dock.close_requested.connect(self._hide_tree_dock)
        window.dock_host.register_dock_widget(ROM_DOCK_ID, self.tree_dock, visible=False)

        # Register grid drag-and-drop handler for ROM tables.
        window.workspace_area.canvas.register_drop_handler(
            ROM_TABLE_MIME_TYPE, self._on_table_dropped
        )

        # Add uniform native raised QToolButton for ROM status in the Extensions toolbar.
        self.status_pill = QToolButton(window)
        self.status_pill.setObjectName("RomPillBtn")
        self.status_pill.setAutoRaise(False)
        self.status_pill.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.status_pill.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextOnly)
        self.status_pill.setText("ROM: None")
        self.status_pill.setToolTip("ROM session status (click for ROM Info or Open ROM)")
        self.status_pill.clicked.connect(self._on_pill_clicked)
        window.add_topbar_extension_widget(self.status_pill)

        # Live Edit topbar button matching standard toolbar controls (visible when ROM supports Live Tuning).
        self.live_status_pill = QToolButton(window)
        self.live_status_pill.setObjectName("RomLivePillBtn")
        self.live_status_pill.setAutoRaise(False)
        self.live_status_pill.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.live_status_pill.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextBesideIcon)
        self.live_status_pill.setIconSize(QSize(scaled_px(14), scaled_px(14)))
        self.live_status_pill.setText("Live")
        self.live_status_pill.setToolTip("ECU Live Edit status")
        self.live_status_pill.clicked.connect(self._on_live_pill_clicked)
        self.live_status_pill.hide()
        window.add_topbar_extension_widget(self.live_status_pill)

        # Keep rom_toggle_btn off the tab strip now that PySide6-QtAds provides the side Auto-Hide tab.
        self.rom_toggle_btn = QPushButton("ROM", window.tab_bar)
        self.rom_toggle_btn.setObjectName("DockToolBtn")
        self.rom_toggle_btn.setIconSize(QSize(14, 14))
        self.rom_toggle_btn.setFixedHeight(24)
        self.rom_toggle_btn.setToolTip("ROM Calibration Tree (Alt+M)")
        self.rom_toggle_btn.clicked.connect(self.toggle_tree_dock)
        self.rom_toggle_btn.hide()

        # Register top-level ROM menu contribution and dynamic state sync.
        window.menu_registry.register(self._build_menu_contribution())
        window.register_menu_state_listener(self._sync_rom_menu_states)
        window.rebuild_menubar()

        # Subscribe to theme changes, default workspace composition, close guard, and shutdown cleanup.
        window.register_theme_listener(self._on_theme_changed)
        window.register_default_workspace_hook(self._append_rom_tuning_tab)
        window.register_close_guard(self.confirm_close_dirty_roms)
        window.register_shutdown_listener(self._on_shutdown)

        # Re-hydrate saved workspace with calibration widget specs if present,
        # or append the starter ROM Tuning tab to a fresh default workspace.
        self._init_starter_workspace()

        # Auto-load persisted Definition Manager sources first, falling back to
        # last_defs_path, NULZ_ROM_DEFS_PATH, and loaded plugins' bundled ROM
        # definitions unless the user explicitly cleared all sources.
        self._using_autoloaded_defs = False
        saved_sources = window.controller.settings.definition_sources
        sources_configured = bool(
            getattr(window.controller.settings, "definition_sources_configured", False)
        )
        if saved_sources:
            try:
                self.apply_definition_sources(
                    [
                        DefinitionSourceEntry(path=s.path, enabled=s.enabled)
                        for s in saved_sources
                    ],
                    persist=False,
                )
            except Exception:
                pass
        elif not sources_configured:
            self._autoload_default_definitions()
        # Auto-load the last opened ROM image on startup when definitions are ready.
        smoke = bool(getattr(window.plan, "smoke_test", False))
        saved_rom = window.controller.settings.last_rom_path.strip()
        if not smoke and self.pack is not None and saved_rom and "\x00" not in saved_rom:
            try:
                saved_rom_p = Path(saved_rom).expanduser()
                if saved_rom_p.is_file():
                    self.open_rom(
                        saved_rom_p,
                        persist=False,
                        reveal_dock=False,
                        interactive=False,
                    )
            except Exception:
                pass
        self._refresh_chrome()

    def _build_menu_contribution(self) -> MenuContribution:
        return MenuContribution(
            menu_id=ROM_MENU_ID,
            title="&ROM",
            order=50,
            items=(
                MenuItemSpec(
                    item_id="rom.tree",
                    label="ROM Calibration Tree",
                    shortcut="Alt+M",
                    checkable=True,
                    order=10,
                    handler=self.toggle_tree_dock,
                ),
                MenuItemSpec(
                    item_id="rom.tuning_tab",
                    label="Open ROM Tuning Tab",
                    order=12,
                    handler=self.open_rom_tuning_tab,
                ),
                MenuItemSpec(
                    item_id="rom.params",
                    label="Open Parameters Panel",
                    order=15,
                    handler=self.open_params_widget,
                ),
                MenuItemSpec(
                    item_id="rom.open",
                    label="Open ROM (.bin)...",
                    shortcut="Ctrl+Shift+O",
                    separator_before=True,
                    order=20,
                    handler=self.prompt_open_rom,
                ),
                MenuItemSpec(
                    item_id="rom.save",
                    label="Save ROM (.bin)",
                    order=22,
                    handler=lambda: self.save_rom(interactive=True),
                ),
                MenuItemSpec(
                    item_id="rom.save_as",
                    label="Save ROM As (.bin)...",
                    shortcut="Ctrl+Shift+S",
                    order=24,
                    handler=self.prompt_save_rom_as,
                ),
                MenuItemSpec(
                    item_id="rom.export",
                    label="Export Copy (.bin)...",
                    order=25,
                    handler=self.prompt_export_rom,
                ),
                MenuItemSpec(
                    item_id="rom.close",
                    label="Close Active ROM",
                    order=27,
                    handler=lambda: self.close_rom(interactive=True),
                ),
                MenuItemSpec(
                    item_id="rom.compare",
                    label="Load Compare ROM (.bin)...",
                    separator_before=True,
                    order=30,
                    handler=self.prompt_load_compare,
                ),
                MenuItemSpec(
                    item_id="rom.compare_open",
                    label="Compare Against Open ROM...",
                    order=32,
                    handler=self.prompt_compare_open_rom,
                ),
                MenuItemSpec(
                    item_id="rom.clear_compare",
                    label="Clear Compare ROM",
                    order=35,
                    handler=self.clear_compare,
                ),
                MenuItemSpec(
                    item_id="rom.def_manager",
                    label="Definition Manager...",
                    order=38,
                    handler=self.open_definition_manager,
                ),
                MenuItemSpec(
                    item_id="rom.load_defs",
                    label="Load Definition Pack (.xml / .json / .zip)...",
                    order=40,
                    handler=self.prompt_load_defs,
                ),
                MenuItemSpec(
                    item_id="rom.info",
                    label="ROM Info & Checksums...",
                    separator_before=True,
                    order=50,
                    handler=self.open_info_dialog,
                ),
                MenuItemSpec(
                    item_id="rom.diff",
                    label="ROM Diff Summary...",
                    order=55,
                    handler=self.open_diff_dialog,
                ),
                MenuItemSpec(
                    item_id="rom.view.current",
                    label="Compare View: Current",
                    separator_before=True,
                    checkable=True,
                    order=60,
                    handler=lambda: self.set_compare_view("current"),
                ),
                MenuItemSpec(
                    item_id="rom.view.compare",
                    label="Compare View: Compare ROM",
                    checkable=True,
                    order=62,
                    handler=lambda: self.set_compare_view("compare"),
                ),
                MenuItemSpec(
                    item_id="rom.view.delta",
                    label="Compare View: Delta",
                    checkable=True,
                    order=64,
                    handler=lambda: self.set_compare_view("delta"),
                ),
                MenuItemSpec(
                    item_id="rom.view.pct_diff",
                    label="Compare View: % Diff",
                    checkable=True,
                    order=66,
                    handler=lambda: self.set_compare_view("pct_diff"),
                ),
                MenuItemSpec(
                    item_id="rom.undo",
                    label="Undo ROM Edit",
                    separator_before=True,
                    order=70,
                    handler=self.undo_edit,
                ),
                MenuItemSpec(
                    item_id="rom.redo",
                    label="Redo ROM Edit",
                    order=75,
                    handler=self.redo_edit,
                ),
                MenuItemSpec(
                    item_id="rom.revert_all",
                    label="Revert All ROM Changes to Stock",
                    order=80,
                    handler=lambda: self.revert_all(confirm=True),
                ),
                MenuItemSpec(
                    item_id="rom.live.toggle_arm",
                    label="Enable Live Edit",
                    separator_before=True,
                    checkable=True,
                    order=82,
                    handler=lambda: self.toggle_live_tuning_arm(interactive=True),
                ),
                MenuItemSpec(
                    item_id="rom.live.revert_all",
                    label="Revert RAM to Flash",
                    order=83,
                    handler=lambda: self.live_revert_all(interactive=True),
                ),
                MenuItemSpec(
                    item_id="rom.live.verify",
                    label="Verify RAM Readback",
                    order=84,
                    handler=lambda: self.live_verify_readback(interactive=True),
                ),
                MenuItemSpec(
                    item_id="rom.live.reconnect",
                    label="Reconnect Sync",
                    order=85,
                    handler=lambda: self.live_reconnect_sync(interactive=True),
                ),
                MenuItemSpec(
                    item_id="rom.live.commit_flash",
                    label="Commit Changes to Flash...",
                    order=86,
                    handler=self.commit_live_to_rom_flash,
                ),
                MenuItemSpec(
                    item_id="rom.reset_trails",
                    label="Reset All Snake Trails",
                    separator_before=True,
                    order=90,
                    handler=lambda: self.tracker.reset(scope="trail"),
                ),
                MenuItemSpec(
                    item_id="rom.reset_hits",
                    label="Reset All Hit Counts",
                    order=95,
                    handler=lambda: self.tracker.reset(scope="hits"),
                ),
            ),
        )

    @property
    def session(self) -> RomSession | None:
        return self.session_manager.active_session

    @session.setter
    def session(self, value: RomSession | None) -> None:
        if value is None:
            while self.session_manager.active_session_id is not None:
                self.session_manager.close_session(self.session_manager.active_session_id)
        else:
            found = False
            for entry in self.session_manager.sessions:
                if entry.session is value:
                    self.session_manager.set_active(entry.session_id)
                    found = True
                    break
            if not found:
                self.session_manager.open_session(value, activate=True)
        active = self.session
        if active is None or not active.has_compare:
            self.set_compare_view("current")
        self.tracker.set_session(active)
        self._sync_live_tuning_for_active_session()
        self.tree_dock.set_open_sessions(
            self.session_manager.sessions, self.session_manager.active_session_id
        )
        self.tree_dock.set_session(active)
        if active is not None:
            self._autobind_rom_placeholders()
        self._refresh_open_cards()
        self._refresh_chrome(tree_mode="rebuild")
        self.window.update_ecu_identity_label()

    @property
    def live_tuning(self) -> LiveTuningManagerProtocol | None:
        return self._live_tuning

    def set_live_tuning_manager(
        self, manager: LiveTuningManagerProtocol | None
    ) -> None:
        """Bind an explicit live-tuning manager (for tests or custom providers)."""
        if manager is self._live_tuning:
            self._refresh_live_tuning_ui()
            return
        self._teardown_live_tuning()
        if manager is not None:
            self._live_tuning = manager
            self._sync_telemetry_context(manager)
            self._attach_live_tuning_listener(manager)
        self._refresh_live_tuning_ui()

    def _is_live_telemetry_active(self) -> bool:
        controller = self.window.controller
        return getattr(controller, "player", None) is None

    def _collect_telemetry_context(
        self,
        semantics: frozenset[str],
        *,
        snapshot_values: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        if not semantics or not self._is_live_telemetry_active():
            return {}
        controller = self.window.controller
        model = getattr(controller, "model", None)
        if model is None and snapshot_values is None:
            return {}
        catalog = getattr(controller, "catalog", None)
        val_fn = getattr(model, "value", None) if model is not None else None
        raw_map = getattr(model, "raw", None) if model is not None else None
        out: dict[str, Any] = {}
        for tag in sorted(semantics):
            keys_to_try: list[str] = []
            if catalog is not None and hasattr(catalog, "by_semantic"):
                for spec in catalog.by_semantic(tag):
                    if spec.key not in keys_to_try:
                        keys_to_try.append(spec.key)
            if tag not in keys_to_try:
                keys_to_try.append(tag)
            for key in keys_to_try:
                val: Any = None
                if snapshot_values is not None and key in snapshot_values:
                    val = snapshot_values.get(key)
                if val is None and callable(val_fn):
                    try:
                        val = val_fn(key)
                    except Exception:
                        val = None
                if val is None and isinstance(raw_map, dict):
                    val = raw_map.get(key)
                if val is None and model is not None:
                    attr_val = getattr(model, key, None)
                    if isinstance(attr_val, (int, float, str, bool)):
                        val = attr_val
                if val is None:
                    continue
                if isinstance(val, bool):
                    out[tag] = bool(val)
                    break
                if isinstance(val, float) and not math.isfinite(val):
                    continue
                out[tag] = val
                break
        return out

    def _clear_telemetry_context(self, mgr: LiveTuningManagerProtocol) -> None:
        prev = self._last_telemetry_ctx
        self._last_telemetry_ctx = None
        if prev is None or all(v is None for v in prev.values()):
            return
        req_fn = getattr(mgr, "required_telemetry_semantics", None)
        if not callable(req_fn):
            return
        semantics = sorted(str(s) for s in (req_fn() or ()) if str(s))
        if not semantics:
            return
        mgr.on_telemetry_context({tag: None for tag in semantics})

    def _sync_telemetry_context(
        self,
        mgr: LiveTuningManagerProtocol,
        *,
        snapshot_values: Mapping[str, Any] | None = None,
        force: bool = True,
    ) -> None:
        if not self._is_live_telemetry_active():
            return
        req_fn = getattr(mgr, "required_telemetry_semantics", None)
        if not callable(req_fn):
            return
        semantics = frozenset(str(s) for s in (req_fn() or ()) if str(s))
        if not semantics:
            return
        found = self._collect_telemetry_context(
            semantics, snapshot_values=snapshot_values
        )
        prev = self._last_telemetry_ctx
        sorted_tags = sorted(semantics)
        if not found:
            if prev is None or all(v is None for v in prev.values()):
                return
            eff: dict[str, Any] = {tag: None for tag in sorted_tags}
        else:
            eff = {tag: found.get(tag) for tag in sorted_tags}
        if not force and prev == eff:
            return
        self._last_telemetry_ctx = dict(eff)
        mgr.on_telemetry_context(eff)

    def _on_telemetry_snapshot(
        self, values: dict[str, float], _timestamp: float, _is_seek: bool
    ) -> None:
        if getattr(self.window, "closed", False):
            return
        if not self._is_live_telemetry_active():
            return
        mgr = self._live_tuning
        if mgr is None:
            return
        self._sync_telemetry_context(mgr, snapshot_values=values, force=False)

    def _on_live_session_transaction(self, _tx: Any, _kind: str) -> None:
        self._last_live_error_toasted = ""
        if not getattr(self.window, "closed", False) and self._live_tuning is not None:
            self._refresh_live_tuning_ui()

    def _attach_live_tuning_listener(self, mgr: LiveTuningManagerProtocol) -> None:
        def _on_status(
            status: LiveTuningStatus, _mgr: LiveTuningManagerProtocol = mgr
        ) -> None:
            self._on_live_tuning_state_changed(_mgr, status)

        self._live_tuning_listener = _on_status
        if hasattr(mgr, "add_listener"):
            mgr.add_listener(_on_status)
        elif hasattr(mgr, "add_state_listener"):
            mgr.add_state_listener(_on_status)
        self._live_tuning_tx_session = mgr.session
        if hasattr(mgr.session, "add_transaction_listener"):
            mgr.session.add_transaction_listener(self._on_live_session_transaction)

    @staticmethod
    def _live_status(mgr: LiveTuningManagerProtocol | None) -> LiveTuningStatus:
        if mgr is None:
            return LiveTuningStatus()
        raw = getattr(mgr, "status", None)
        if callable(raw):
            res = raw()
            return res if isinstance(res, LiveTuningStatus) else LiveTuningStatus()
        if isinstance(raw, LiveTuningStatus):
            return raw
        return LiveTuningStatus()

    @classmethod
    def _live_error_text(cls, mgr: LiveTuningManagerProtocol | None) -> str:
        if mgr is None:
            return ""
        direct = getattr(mgr, "last_error", "")
        if direct:
            return str(direct)
        try:
            return str(cls._live_status(mgr).last_error or "")
        except Exception:
            return ""

    @staticmethod
    def _call_manager_disarm(
        mgr: LiveTuningManagerProtocol, *, revert: bool
    ) -> LiveTuningStatus:
        kwargs: dict[str, Any] = {"revert": revert}
        try:
            sig = inspect.signature(mgr.disarm)
            if "lock_keep_ram" in sig.parameters:
                kwargs["lock_keep_ram"] = not revert
        except (TypeError, ValueError):
            pass
        return mgr.disarm(**kwargs)

    def _push_live_error_toast(
        self, error_text: str, *, prefix: str = "Live Edit"
    ) -> None:
        text = str(error_text).strip()
        if not text:
            return
        if text == self._last_live_error_toasted:
            return
        self._last_live_error_toasted = text
        self.window.toasts.push(f"{prefix}: {text}")

    def _find_live_tuning_provider(self, session: RomSession | None) -> Any | None:
        if session is None:
            return None
        registry = getattr(self.window.plugin_host, "live_tuning_providers", None)
        if registry is None:
            return None
        for_rom = getattr(registry, "for_rom", None)
        if callable(for_rom):
            matches = tuple(for_rom(session.definition))
            return matches[0] if matches else None
        if session.definition.live_tuning is None:
            return None
        for provider in registry.providers():
            supports = getattr(provider, "supports_rom", None)
            if callable(supports) and supports(session.definition):
                return provider
        return None

    def _close_live_popover(self) -> None:
        pop = self._live_popover
        self._live_popover = None
        if pop is not None:
            try:
                pop.close()
                pop.deleteLater()
            except RuntimeError:
                pass

    def _teardown_live_tuning(self) -> None:
        self._close_live_popover()
        mgr = self._live_tuning
        listener = self._live_tuning_listener
        tx_session = self._live_tuning_tx_session
        self._live_tuning = None
        self._live_tuning_listener = None
        self._live_tuning_tx_session = None
        self._last_live_error_toasted = ""
        self._last_telemetry_ctx = None
        if tx_session is not None and hasattr(tx_session, "remove_transaction_listener"):
            tx_session.remove_transaction_listener(self._on_live_session_transaction)
        if mgr is not None:
            if listener is not None:
                if hasattr(mgr, "remove_listener"):
                    mgr.remove_listener(listener)
                elif hasattr(mgr, "remove_state_listener"):
                    mgr.remove_state_listener(listener)
            if mgr.armed:
                try:
                    self._call_manager_disarm(mgr, revert=False)
                except Exception:
                    pass
            if hasattr(mgr, "close"):
                try:
                    mgr.close()
                except Exception:
                    pass

    def _ensure_live_tuning_manager(self) -> LiveTuningManagerProtocol | None:
        active = self.session
        if active is None:
            return None
        if self._live_tuning is not None and self._live_tuning.session is active:
            return self._live_tuning
        if self._live_tuning is not None:
            self._teardown_live_tuning()
        provider = self._find_live_tuning_provider(active)
        if provider is None:
            return None
        create_mgr = getattr(provider, "create_manager", None)
        if not callable(create_mgr):
            return None
        mgr = create_mgr(active, self.window.controller)
        if mgr is None:
            return None
        try:
            self._sync_telemetry_context(mgr)
            self._attach_live_tuning_listener(mgr)
        except Exception:
            if hasattr(mgr, "close"):
                try:
                    mgr.close()
                except Exception:
                    pass
            raise
        self._live_tuning = mgr
        return mgr

    def _sync_live_tuning_for_active_session(self) -> None:
        active = self.session
        if self._live_tuning is not None and self._live_tuning.session is active:
            self._update_live_status_pill()
            return
        self._teardown_live_tuning()
        if active is not None:
            self._ensure_live_tuning_manager()
        self._update_live_status_pill()

    def _on_bus_lifecycle_event(self, event_name: str) -> None:
        try:
            self._lt_bridge.bus_event.emit(str(event_name))
        except RuntimeError:
            pass

    def _handle_bus_lifecycle_event(self, event_name: str) -> None:
        if getattr(self.window, "closed", False):
            return
        mgr = self._live_tuning
        if mgr is None:
            return
        if event_name == "disconnected":
            self._clear_telemetry_context(mgr)
            mgr.on_bus_disconnect()
        elif event_name == "ecu_reset":
            self._clear_telemetry_context(mgr)
            mgr.on_ecu_reset()
        elif event_name in ("telemetry_context_changed", "map_slot_changed"):
            self._sync_telemetry_context(mgr)

    def _on_live_tuning_state_changed(
        self, mgr: LiveTuningManagerProtocol, status: LiveTuningStatus
    ) -> None:
        try:
            self._lt_bridge.status_changed.emit(mgr, status)
        except RuntimeError:
            pass

    def _apply_live_tuning_status(
        self, mgr: LiveTuningManagerProtocol | None, status: LiveTuningStatus
    ) -> None:
        if getattr(self.window, "closed", False):
            return
        if mgr is None or mgr is not self._live_tuning:
            return
        if status.last_error and not _is_flash_only_notice(status.last_error):
            self._push_live_error_toast(status.last_error)
        else:
            self._last_live_error_toasted = ""
        self._refresh_live_tuning_ui()
        if self._live_popover is not None:
            try:
                if self._live_popover.isVisible():
                    self._live_popover.rebuild()
                else:
                    self._close_live_popover()
            except RuntimeError:
                self._live_popover = None

    def _refresh_live_tuning_ui(self) -> None:
        self._update_live_status_pill()
        self._refresh_open_cards_live_state()
        self.tree_dock.refresh_live_state()
        self.window._sync_menu_states(force=True)

    def _refresh_open_cards_live_state(self) -> None:
        for card in self.window.workspace_area.canvas.all_cards():
            if isinstance(card, (Rom3DWidgetCard, Rom2DWidgetCard, RomParamsWidgetCard)):
                card.refresh_live_state()

    def arm_live_tuning(
        self,
        *,
        session_key: int | None = None,
        expected_fingerprint: int | None = None,
        interactive: bool = False,
    ) -> LiveTuningStatus | None:
        mgr = self._ensure_live_tuning_manager()
        if mgr is None:
            msg = "Live Edit is unavailable for the active ROM."
            self.window._sync_menu_states(force=True)
            if interactive:
                self.window.toasts.push(f"Live Edit: {msg}")
                return None
            raise LiveTuningError(msg)
        self._sync_telemetry_context(mgr)
        self._last_live_error_toasted = ""
        arm_kwargs: dict[str, Any] = {}
        if session_key is not None:
            arm_kwargs["session_key"] = session_key
        if expected_fingerprint is not None:
            arm_kwargs["expected_fingerprint"] = expected_fingerprint
        try:
            status = mgr.arm(**arm_kwargs)
        except Exception as exc:
            self.window._sync_menu_states(force=True)
            if interactive:
                err_text = str(exc) or self._live_error_text(mgr)
                self._push_live_error_toast(err_text, prefix="Live Edit enable failed")
                return self._live_status(mgr)
            raise
        self.window.toasts.push(
            f"Live Edit enabled ({_format_resource_summary(status, sep=', ')})"
        )
        return status

    def disarm_live_tuning(
        self,
        *,
        revert: bool = False,
        interactive: bool = False,
    ) -> LiveTuningStatus | None:
        mgr = self._live_tuning
        if mgr is None:
            self.window._sync_menu_states(force=True)
            return None
        prev_error = self._live_error_text(mgr)
        if prev_error == self._last_live_error_toasted and "LOCK_KEEP_RAM" in prev_error:
            self._last_live_error_toasted = ""
        try:
            status = self._call_manager_disarm(mgr, revert=revert)
        except Exception as exc:
            self.window._sync_menu_states(force=True)
            if interactive:
                err_text = str(exc) or self._live_error_text(mgr)
                self._push_live_error_toast(err_text, prefix="Live Edit disable failed")
                return self._live_status(mgr)
            raise
        if (
            status.last_error
            and not _is_flash_only_notice(status.last_error)
            and not status.locked_keep_ram
        ):
            self._push_live_error_toast(status.last_error)
            return status
        if revert:
            self.window.toasts.push("Live Edit disabled and ECU RAM reverted to Flash")
        elif status.locked_keep_ram:
            self.window.toasts.push("Live Edit disabled (changes active in ECU RAM)")
        else:
            self.window.toasts.push("Live Edit disabled")
        return status

    def enable_live_tuning(
        self,
        *,
        session_key: int | None = None,
        expected_fingerprint: int | None = None,
        interactive: bool = False,
    ) -> LiveTuningStatus | None:
        """Alias for ``arm_live_tuning`` using Enable/Disable terminology."""
        return self.arm_live_tuning(
            session_key=session_key,
            expected_fingerprint=expected_fingerprint,
            interactive=interactive,
        )

    def disable_live_tuning(
        self,
        *,
        revert: bool = False,
        interactive: bool = False,
    ) -> LiveTuningStatus | None:
        """Alias for ``disarm_live_tuning`` using Enable/Disable terminology."""
        return self.disarm_live_tuning(revert=revert, interactive=interactive)

    def prompt_disable_live_tuning(self) -> LiveTuningStatus | None:
        """Ask the user whether to keep live RAM overlays active or revert back to Flash."""
        mgr = self._live_tuning
        if mgr is None or not mgr.armed:
            self.window._sync_menu_states(force=True)
            return None
        box = QMessageBox(self.window)
        box.setIcon(QMessageBox.Icon.Question)
        box.setWindowTitle("Disable Live Edit")
        box.setText("Disable Live Edit?")
        box.setInformativeText(
            "Choose what to do with changes currently active in ECU RAM:"
        )
        keep_btn = box.addButton(
            "Keep changes active in RAM (until ignition off)",
            QMessageBox.ButtonRole.AcceptRole,
        )
        revert_btn = box.addButton(
            "Revert ECU back to Flash",
            QMessageBox.ButtonRole.DestructiveRole,
        )
        box.addButton(QMessageBox.StandardButton.Cancel)
        box.setDefaultButton(keep_btn)
        box.exec()
        clicked = box.clickedButton()
        if clicked is keep_btn:
            return self.disarm_live_tuning(revert=False, interactive=True)
        if clicked is revert_btn:
            return self.live_revert_all(interactive=True)
        self.window._sync_menu_states(force=True)
        return None

    def toggle_live_tuning_arm(
        self, *, interactive: bool = False
    ) -> LiveTuningStatus | None:
        mgr = self._live_tuning
        if mgr is not None and mgr.armed:
            if interactive:
                return self.prompt_disable_live_tuning()
            return self.disarm_live_tuning(revert=False, interactive=False)
        return self.arm_live_tuning(interactive=interactive)

    def live_unmap_item(
        self, item_id: str, *, interactive: bool = False
    ) -> LiveTuningStatus | None:
        mgr = self._live_tuning
        if mgr is None:
            if interactive:
                self.window.toasts.push("Live Edit is unavailable for the active ROM.")
                return None
            raise LiveTuningError("Live Edit is unavailable for the active ROM.")
        self._last_live_error_toasted = ""
        try:
            status = mgr.unmap_item(str(item_id))
        except Exception as exc:
            if interactive:
                err_text = str(exc) or self._live_error_text(mgr)
                self._push_live_error_toast(err_text, prefix="Unmap RAM allocation failed")
                return self._live_status(mgr)
            raise
        self._refresh_live_tuning_ui()
        if status.last_error and not _is_flash_only_notice(status.last_error):
            if interactive:
                self._push_live_error_toast(
                    status.last_error, prefix="Unmap RAM allocation failed"
                )
            return status
        self.window.toasts.push(f"Unmapped ECU RAM allocation {item_id}")
        return status

    def live_revert_all(self, *, interactive: bool = False) -> LiveTuningStatus | None:
        mgr = self._ensure_live_tuning_manager()
        if mgr is None:
            if interactive:
                self.window.toasts.push("Live Edit is unavailable for the active ROM.")
                return None
            raise LiveTuningError("Live Edit is unavailable for the active ROM.")
        self._last_live_error_toasted = ""
        try:
            status = mgr.revert_all()
        except Exception as exc:
            self.window._sync_menu_states(force=True)
            if interactive:
                err_text = str(exc) or self._live_error_text(mgr)
                self._push_live_error_toast(err_text, prefix="ECU RAM revert failed")
                return self._live_status(mgr)
            raise
        self.window.toasts.push("Reverted all live edits in ECU RAM")
        return status

    def live_verify_readback(self, *, interactive: bool = False) -> bool:
        mgr = self._ensure_live_tuning_manager()
        if mgr is None:
            if interactive:
                self.window.toasts.push("Live Edit is unavailable for the active ROM.")
                return False
            raise LiveTuningError("Live Edit is unavailable for the active ROM.")
        self._last_live_error_toasted = ""
        try:
            raw_res = mgr.readback_verify_all()
        except Exception as exc:
            if interactive:
                err_text = str(exc) or self._live_error_text(mgr)
                self._push_live_error_toast(
                    err_text, prefix="ECU RAM readback verify failed"
                )
                return False
            raise
        if isinstance(raw_res, tuple) and len(raw_res) == 2:
            ok = bool(raw_res[0])
            verify_errors = [str(e).strip() for e in (raw_res[1] or ()) if str(e).strip()]
        else:
            ok = bool(raw_res)
            verify_errors = []
        if ok:
            self.window.toasts.push("ECU RAM readback verified OK")
        elif interactive:
            err_text = "; ".join(verify_errors) if verify_errors else self._live_error_text(mgr)
            if err_text:
                self._push_live_error_toast(err_text)
        return ok

    def live_reconnect_sync(
        self, *, interactive: bool = False
    ) -> tuple[LiveAllocationItem, ...]:
        mgr = self._ensure_live_tuning_manager()
        if mgr is None:
            if interactive:
                self.window.toasts.push("Live Edit is unavailable for the active ROM.")
                return ()
            raise LiveTuningError("Live Edit is unavailable for the active ROM.")
        self._last_live_error_toasted = ""
        self._sync_telemetry_context(mgr, force=True)
        try:
            raw_res = mgr.reconnect_sync()
        except Exception as exc:
            if interactive:
                err_text = str(exc) or self._live_error_text(mgr)
                self._push_live_error_toast(err_text, prefix="RAM allocation discovery failed")
                return ()
            raise
        if isinstance(raw_res, LiveTuningStatus):
            st = raw_res
            allocs = tuple(st.allocations)
        else:
            allocs = tuple(raw_res)
            st = self._live_status(mgr)
        self.window.toasts.push(
            f"Discovered {len(allocs)} active ECU RAM allocation(s) ({_format_resource_summary(st, sep=', ')})"
        )
        return allocs

    def commit_live_to_rom_flash(self) -> None:
        if self.session is None:
            return
        if self._live_tuning is not None and self._live_tuning.armed:
            status = self.disarm_live_tuning(revert=False, interactive=True)
            if (
                status is not None
                and status.last_error
                and not _is_flash_only_notice(status.last_error)
                and not status.locked_keep_ram
            ):
                self.window.toasts.push(
                    f"Warning: ECU RAM lock failed before flashing ({status.last_error}); "
                    "verify bus connection before writing ROM."
                )
        self.window.open_flash_dialog()

    def _reposition_live_popover(self, popover: _LiveTuningPopover) -> None:
        anchor = self.live_status_pill.mapToGlobal(
            self.live_status_pill.rect().bottomLeft()
        )
        pos = QPoint(anchor.x(), anchor.y() + 4)
        screen = QApplication.screenAt(anchor) or QApplication.primaryScreen()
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
                        self.live_status_pill.mapToGlobal(QPoint(0, 0)).y() - h - 4,
                    )
                )
        popover.move(pos)

    def _on_live_pill_clicked(self) -> None:
        if self.session is None:
            return
        if self._live_popover is not None:
            try:
                was_visible = self._live_popover.isVisible()
                hidden_at = self._live_popover._last_hidden_at
                recently_hidden = hidden_at > 0.0 and (time.monotonic() - hidden_at) < 0.2
            except RuntimeError:
                was_visible = False
                recently_hidden = False
            self._close_live_popover()
            if was_visible or recently_hidden:
                return
        popover = _LiveTuningPopover(self, self.window)
        self._live_popover = popover
        self._reposition_live_popover(popover)
        popover.show()

    def _update_live_status_pill(self) -> None:
        session = self.session
        mgr = (
            self._live_tuning
            if (self._live_tuning is not None and self._live_tuning.session is session)
            else None
        )
        rom_meta = session.definition.live_tuning if session is not None else None
        if session is None or (rom_meta is None and mgr is None):
            self._close_live_popover()
            self.window.set_topbar_widget_visible(self.live_status_pill, False)
            return

        t = self.window.theme
        st = self._live_status(mgr)
        if st.ram_diverged:
            text = "Live \u00b7 Diverged"
            dot_col = "#ef4444" if t.is_dark else "#dc2626"
            status_desc = "Diverged"
        elif st.armed:
            text = f"Live \u00b7 {_pill_resource_badge(st)}"
            dot_col = "#22c55e" if t.is_dark else "#16a34a"
            status_desc = f"Enabled ({_format_resource_summary(st, sep=', ')})"
        elif st.locked_keep_ram:
            text = "Live \u00b7 RAM active"
            dot_col = "#f59e0b" if t.is_dark else "#d97706"
            status_desc = "RAM active (until ignition off)"
        else:
            text = "Live"
            dot_col = "#6b7280" if t.is_dark else "#9ca3af"
            status_desc = "Off"

        ico_s = scaled_px(14)
        self.live_status_pill.setIconSize(QSize(ico_s, ico_s))
        self.live_status_pill.setIcon(render_icon("rec", dot_col, ico_s))
        self.live_status_pill.setText(text)
        self.live_status_pill.setStyleSheet("")
        self.live_status_pill.updateGeometry()
        tip_lines = [f"Live Edit: {status_desc}"]
        if st.fingerprint_hex:
            tip_lines.append(f"ECU Fingerprint: {st.fingerprint_hex}")
        if st.allocations:
            alloc_names = ", ".join(
                f"{a.item_id} {a.table_name} ({a.length} B)" for a in st.allocations[:6]
            )
            if len(st.allocations) > 6:
                alloc_names += f", +{len(st.allocations) - 6} more"
            tip_lines.append(f"Active RAM allocations: {alloc_names}")
        if st.last_error and not _is_flash_only_notice(st.last_error):
            tip_lines.append(f"Last error: {st.last_error}")
        self.live_status_pill.setToolTip("\n".join(tip_lines))
        self.window.set_topbar_widget_visible(self.live_status_pill, True)

    @staticmethod
    def _dirty_summary_text(session: RomSession) -> str:
        mod_cells = session.total_modified_cells()
        if mod_cells > 0:
            return f"{mod_cells} modified cell(s)"
        mod_bytes = session.modified_byte_count()
        if mod_bytes > 0:
            return f"{mod_bytes} modified byte(s)"
        return "unsaved byte edits"

    def _sync_rom_menu_states(self, actions: dict) -> None:
        has_rom = self.session is not None
        has_cmp = has_rom and self.session.has_compare
        has_other_roms = len(self.session_manager.other_sessions()) > 0
        mod_n = self.session.total_modified_cells() if self.session is not None else 0
        mod_bytes = self.session.modified_byte_count() if self.session is not None else 0
        rom_open = self.window.dock_host.is_dock_visible(ROM_DOCK_ID)

        if "rom.tree" in actions:
            actions["rom.tree"].setChecked(rom_open)
        for key in (
            "rom.save",
            "rom.save_as",
            "rom.export",
            "rom.close",
            "rom.compare",
            "rom.info",
            "rom.diff",
            "rom.params",
            "rom.reset_trails",
            "rom.reset_hits",
        ):
            if key in actions:
                actions[key].setEnabled(has_rom)
        if "rom.compare_open" in actions:
            actions["rom.compare_open"].setEnabled(has_rom and has_other_roms)
        if "rom.clear_compare" in actions:
            actions["rom.clear_compare"].setEnabled(has_cmp)
        if "rom.diff" in actions:
            actions["rom.diff"].setText(
                f"ROM Diff Summary ({mod_n})..." if mod_n > 0 else "ROM Diff Summary..."
            )
        for mode in ("current", "compare", "delta", "pct_diff"):
            key = f"rom.view.{mode}"
            if key in actions:
                actions[key].setChecked(self._compare_view == mode)
                actions[key].setEnabled(has_rom and (mode == "current" or has_cmp or mod_n > 0))
        if "rom.undo" in actions:
            actions["rom.undo"].setEnabled(bool(self.session and self.session.can_undo))
        if "rom.redo" in actions:
            actions["rom.redo"].setEnabled(bool(self.session and self.session.can_redo))
        if "rom.revert_all" in actions:
            actions["rom.revert_all"].setEnabled(mod_n > 0 or mod_bytes > 0)

        lt_mgr = (
            self._live_tuning
            if (self._live_tuning is not None and self._live_tuning.session is self.session)
            else None
        )
        lt_status = self._live_status(lt_mgr)
        lt_avail = lt_mgr is not None or self._find_live_tuning_provider(self.session) is not None
        if "rom.live.toggle_arm" in actions:
            actions["rom.live.toggle_arm"].setEnabled(lt_avail)
            actions["rom.live.toggle_arm"].setChecked(lt_status.armed)
            actions["rom.live.toggle_arm"].setText(
                "Disable Live Edit..." if lt_status.armed else "Enable Live Edit"
            )
        if "rom.live.revert_all" in actions:
            actions["rom.live.revert_all"].setEnabled(
                lt_mgr is not None
                and (
                    lt_status.armed
                    or lt_status.locked_keep_ram
                    or lt_status.ram_diverged
                    or lt_status.active_allocation_count > 0
                    or lt_status.connected
                )
            )
        if "rom.live.verify" in actions:
            actions["rom.live.verify"].setEnabled(
                lt_mgr is not None
                and (lt_status.connected or lt_status.armed or lt_status.locked_keep_ram)
            )
        if "rom.live.reconnect" in actions:
            actions["rom.live.reconnect"].setEnabled(lt_avail)
        if "rom.live.commit_flash" in actions:
            actions["rom.live.commit_flash"].setEnabled(has_rom)

    def set_compare_view(self, mode: TableViewMode) -> None:
        self._compare_view = mode
        for card in self.window.workspace_area.canvas.all_cards():
            if isinstance(card, (Rom3DWidgetCard, Rom2DWidgetCard)):
                card.set_view_mode(mode)
        self.window._sync_menu_states()

    def _make_rom3d_card(self, spec: WidgetSpec, parent) -> Rom3DWidgetCard:
        card = Rom3DWidgetCard(
            spec,
            get_session=lambda: self.session,
            get_tracker=lambda: self.tracker,
            get_catalog=lambda: self.window.controller.catalog,
            on_rom_edited=self._on_rom_edited,
            get_live_tuning=lambda: self._live_tuning,
            parent=parent,
        )
        card.set_view_mode(self._compare_view)
        return card

    def _make_rom2d_card(self, spec: WidgetSpec, parent) -> Rom2DWidgetCard:
        card = Rom2DWidgetCard(
            spec,
            get_session=lambda: self.session,
            get_tracker=lambda: self.tracker,
            get_catalog=lambda: self.window.controller.catalog,
            on_rom_edited=self._on_rom_edited,
            get_live_tuning=lambda: self._live_tuning,
            parent=parent,
        )
        card.set_view_mode(self._compare_view)
        return card

    def _make_romparams_card(self, spec: WidgetSpec, parent) -> RomParamsWidgetCard:
        return RomParamsWidgetCard(
            spec,
            get_session=lambda: self.session,
            on_rom_edited=self._on_rom_edited,
            get_live_tuning=lambda: self._live_tuning,
            parent=parent,
        )

    def _on_shutdown(self) -> None:
        if hasattr(self.window.controller, "remove_bus_lifecycle_listener"):
            self.window.controller.remove_bus_lifecycle_listener(
                self._on_bus_lifecycle_event
            )
        if hasattr(self.window.controller, "remove_snapshot_listener"):
            self.window.controller.remove_snapshot_listener(
                self._on_telemetry_snapshot
            )
        for sig, slot in (
            (self._lt_bridge.bus_event, self._handle_bus_lifecycle_event),
            (self._lt_bridge.status_changed, self._apply_live_tuning_status),
        ):
            try:
                sig.disconnect(slot)
            except (RuntimeError, TypeError):
                pass
        self._teardown_live_tuning()
        if self.session is not None and self.session.source_path is not None:
            resolved = str(self.session.source_path.resolve())
            if self.window.controller.settings.last_rom_path != resolved:
                self.window.controller.store_settings(last_rom_path=resolved)
                self.window.controller.flush_settings()
        self.tracker.detach_controller()

    def _format_pack_summary(self) -> str:
        if self.pack is None or not self.pack.roms:
            return "No definitions loaded"
        statuses = self.def_manager.statuses()
        loaded_n = sum(1 for st in statuses if st.loaded)
        if loaded_n > 1:
            return f"Defs loaded: {len(self.pack.roms)} ROMs ({loaded_n} sources)"
        src_name = self.pack.source_path.name if self.pack.source_path is not None else "pack"
        return f"Defs loaded: {len(self.pack.roms)} ROMs ({src_name})"

    def _default_definition_candidates(self) -> list[Path]:
        """Return deduplicated default + plugin-bundled ROM definition paths."""
        candidates: list[Path] = []
        seen: set[str] = set()

        def _append(path: Path | None) -> None:
            if path is None:
                return
            try:
                resolved = path.expanduser().resolve()
                if not resolved.exists():
                    return
                key = os.path.normcase(str(resolved))
            except (OSError, ValueError):
                return
            if key not in seen:
                seen.add(key)
                candidates.append(resolved)

        _append(default_definition_pack_path())
        host = getattr(self.window, "plugin_host", None)
        bundled_fn = getattr(host, "bundled_rom_definition_paths", None)
        if callable(bundled_fn):
            try:
                for p in bundled_fn():
                    _append(p)
            except Exception:
                pass
        return candidates

    def _autoload_default_definitions(self) -> None:
        """Auto-load unpersisted default / plugin-bundled ROM definitions."""
        candidates: list[Path] = []
        seen: set[str] = set()

        def _append(path: Path | None) -> None:
            if path is None:
                return
            try:
                resolved = path.expanduser().resolve()
                if not resolved.exists():
                    return
                key = os.path.normcase(str(resolved))
            except (OSError, ValueError):
                return
            if key not in seen:
                seen.add(key)
                candidates.append(resolved)

        saved_defs = self.window.controller.settings.last_defs_path.strip()
        if saved_defs and "\x00" not in saved_defs:
            try:
                _append(Path(saved_defs))
            except (OSError, ValueError):
                pass
        for cand in self._default_definition_candidates():
            _append(cand)

        if not candidates:
            self.def_manager.replace_entries(())
            self.pack = None
            self._using_autoloaded_defs = True
            self.tree_dock.set_pack_summary(self._format_pack_summary())
            self._refresh_chrome()
            self.window.update_ecu_identity_label()
            return

        entries = [
            DefinitionSourceEntry(path=str(cand), enabled=True) for cand in candidates
        ]
        probe = DefinitionManager(entries, registry=self.def_manager.registry)
        pack, statuses = probe.load_all()
        loaded_entries = [st.entry for st in statuses if st.loaded]
        if len(loaded_entries) == len(entries):
            self.def_manager = probe
            self.pack = pack if pack.roms else None
            self._using_autoloaded_defs = True
            self.tree_dock.set_pack_summary(self._format_pack_summary())
            self._refresh_chrome()
            self.window.update_ecu_identity_label()
        elif loaded_entries:
            self.apply_definition_sources(loaded_entries, persist=False)
            self._using_autoloaded_defs = True
        else:
            self.def_manager.replace_entries(())
            self.pack = None
            self._using_autoloaded_defs = True
            self.tree_dock.set_pack_summary(self._format_pack_summary())
            self._refresh_chrome()
            self.window.update_ecu_identity_label()

    def refresh_plugin_definitions(self) -> None:
        """Re-sync auto-loaded plugin definitions after live plugin install/toggle."""
        saved_sources = self.window.controller.settings.definition_sources
        sources_configured = bool(
            getattr(
                self.window.controller.settings, "definition_sources_configured", False
            )
        )
        if saved_sources or sources_configured:
            return
        if self.pack is not None and not self._using_autoloaded_defs:
            return
        self._autoload_default_definitions()

    def on_plugins_reloaded(self) -> None:
        """Re-bind Live Tuning manager after live plugin load/unload/toggle."""
        self._teardown_live_tuning()
        self._sync_live_tuning_for_active_session()
        self._refresh_live_tuning_ui()

    def apply_definition_sources(
        self,
        entries: Sequence[DefinitionSourceEntry],
        *,
        persist: bool = True,
    ) -> RomDefinitionPack:
        self.def_manager.replace_entries(entries)
        pack, _statuses = self.def_manager.load_all()
        self.pack = pack if pack.roms else None
        if persist:
            self._using_autoloaded_defs = False
            settings_sources = tuple(
                dashboard_settings.DefinitionSourceSetting(
                    path=e.path, enabled=e.enabled
                )
                for e in self.def_manager.entries()
            )
            primary_path = str(pack.source_path) if pack.source_path is not None else ""
            self.window.controller.store_settings(
                definition_sources=settings_sources,
                definition_sources_configured=True,
                last_defs_path=primary_path,
            )
            self.window.controller.flush_settings()
        self.tree_dock.set_pack_summary(self._format_pack_summary())
        self._refresh_chrome()
        self.window.update_ecu_identity_label()
        return pack

    def load_definition_pack(
        self,
        path: Path | str,
        *,
        persist: bool = True,
        replace_sources: bool = True,
    ) -> RomDefinitionPack:
        resolved = Path(path).expanduser().resolve()
        if not resolved.exists():
            raise FileNotFoundError(f"definition pack not found: {resolved}")
        if replace_sources:
            new_entries: list[DefinitionSourceEntry] = [
                DefinitionSourceEntry(path=str(resolved), enabled=True)
            ]
        else:
            new_entries = [DefinitionSourceEntry(path=str(resolved), enabled=True)]
            for entry in self.def_manager.entries():
                try:
                    same = Path(entry.path).expanduser().resolve() == resolved
                except OSError:
                    same = entry.path == str(resolved)
                if not same:
                    new_entries.append(entry)

        probe = DefinitionManager(new_entries, registry=self.def_manager.registry)
        pack, statuses = probe.load_all()
        if not statuses or not statuses[0].loaded:
            err = statuses[0].error if statuses else f"failed to load {resolved.name}"
            raise ValueError(err)

        self.def_manager = probe
        self.pack = pack if pack.roms else None
        self._using_autoloaded_defs = False
        if persist:
            settings_sources = tuple(
                dashboard_settings.DefinitionSourceSetting(
                    path=e.path, enabled=e.enabled
                )
                for e in self.def_manager.entries()
            )
            self.window.controller.store_settings(
                last_defs_path=str(resolved),
                definition_sources=settings_sources,
                definition_sources_configured=True,
            )
            self.window.controller.flush_settings()
        self.tree_dock.set_pack_summary(self._format_pack_summary())
        self._refresh_chrome()
        self.window.update_ecu_identity_label()
        return pack

    def open_definition_manager(self) -> None:
        dlg = DefinitionManagerDialog(
            self.def_manager,
            default_dir_provider=lambda: self.window.dialog_dir("defs"),
            on_remember_dir=lambda p: self.window.remember_dialog_dir("defs", p),
            default_packs_provider=self._default_definition_candidates,
            parent=self.window,
        )
        if dlg.exec() == DefinitionManagerDialog.DialogCode.Accepted:
            pack = self.apply_definition_sources(dlg.result_entries(), persist=True)
            self.window.toasts.push(
                f"Definition Manager: {len(pack.roms)} ROM definition(s) active"
            )

    def open_rom(
        self,
        path: Path | str,
        *,
        persist: bool = True,
        reveal_dock: bool = True,
        interactive: bool = True,
        reuse_existing: bool = False,
    ) -> RomSession:
        if self.pack is None:
            raise ValueError(
                "Load a ROM definition pack (.xml, .json, or .zip) via Definition Manager first."
            )
        resolved = Path(path).expanduser().resolve()
        prev_active_id = self.session_manager.active_session_id
        sid, sess = self.session_manager.open_image(
            resolved, self.pack, activate=True, reuse_existing=reuse_existing
        )
        reused_same_active = reuse_existing and sid == prev_active_id
        can_keep_view = reused_same_active and (
            sess.has_compare or sess.total_modified_cells() > 0
        )
        if not can_keep_view:
            self.set_compare_view("current")
        if persist:
            self.window.controller.store_settings(last_rom_path=str(resolved))
            self.window.controller.flush_settings()
        if not reused_same_active:
            self.tracker.set_session(sess)
            self._sync_live_tuning_for_active_session()
        self.tree_dock.set_open_sessions(
            self.session_manager.sessions, self.session_manager.active_session_id
        )
        if not reused_same_active:
            self.tree_dock.set_session(sess)
            self._autobind_rom_placeholders()
        self._refresh_open_cards()
        self._refresh_chrome(tree_mode="badges" if reused_same_active else "rebuild")
        self.window.update_ecu_identity_label()
        if reveal_dock:
            self.window.dock_host.set_dock_visible(ROM_DOCK_ID, True)
        cs_note = ""
        if not sess.has_checksum_provider:
            cs_note = " \u00b7 no checksum module (manual override)"
        self.window.toasts.push(
            f"Loaded ROM {sess.definition.rom_id.xmlid} \u00b7 "
            f"{len(sess.definition.tables)} tables{cs_note}"
        )
        mismatches = sess.check_mirror_parity(source="current")
        if mismatches:
            self.window.toasts.push(
                f"Warning: {len(mismatches)} mirrored copy mismatch(es) in "
                f"{sess.definition.rom_id.xmlid}"
            )
            if interactive and reveal_dock:
                summary = "\n".join(f"- {item.describe()}" for item in mismatches[:6])
                if len(mismatches) > 6:
                    summary += f"\n... and {len(mismatches) - 6} more"
                box = QMessageBox(self.window)
                box.setIcon(QMessageBox.Icon.Warning)
                box.setWindowTitle("Mirrored Table Parity Warning")
                box.setText(
                    f"Loaded ROM {sess.definition.rom_id.xmlid} has "
                    f"{len(mismatches)} diverged mirrored copy region(s)."
                )
                box.setInformativeText(
                    "Mismatched primary and validation copies can trigger ECU "
                    "torque-monitor limp mode.\n\n" + summary
                )
                resync_btn = box.addButton("Resync Mirrors Now", QMessageBox.ButtonRole.AcceptRole)
                inspect_btn = box.addButton("Inspect in ROM Info...", QMessageBox.ButtonRole.ActionRole)
                box.addButton("Keep As Loaded", QMessageBox.ButtonRole.RejectRole)
                box.exec()
                clicked = box.clickedButton()
                if clicked is resync_btn:
                    synced = sess.resync_mirrors()
                    if synced:
                        self._on_rom_edited()
                        self.window.toasts.push(
                            f"Resynced {synced} mirrored region(s) from primary"
                        )
                elif clicked is inspect_btn:
                    self.open_info_dialog()
        return sess

    def switch_active_rom(self, session_id: str) -> RomSession:
        sess = self.session_manager.set_active(session_id)
        if not sess.has_compare:
            self.set_compare_view("current")
        self.tracker.set_session(sess)
        self._sync_live_tuning_for_active_session()
        self.tree_dock.set_open_sessions(
            self.session_manager.sessions, self.session_manager.active_session_id
        )
        self.tree_dock.set_session(sess)
        self._autobind_rom_placeholders()
        self._refresh_open_cards()
        self._refresh_chrome(tree_mode="rebuild")
        self.window.update_ecu_identity_label()
        return sess

    def _on_close_rom_requested(self, session_id: str) -> None:
        self.close_rom(session_id, interactive=True)

    def close_rom(
        self, session_id: str | None = None, *, interactive: bool = True
    ) -> bool:
        sid = session_id or self.session_manager.active_session_id
        if sid is None:
            return True
        entry = self.session_manager.entry(sid)
        if entry.is_dirty and interactive:
            change_txt = self._dirty_summary_text(entry.session)
            box = QMessageBox(self.window)
            box.setIcon(QMessageBox.Icon.Warning)
            box.setWindowTitle("Unsaved ROM Changes")
            box.setText(
                f"ROM {entry.display_title()} has unsaved changes ({change_txt})."
            )
            box.setInformativeText("Do you want to save your changes before closing this ROM?")
            save_btn = box.addButton(QMessageBox.StandardButton.Save)
            discard_btn = box.addButton(QMessageBox.StandardButton.Discard)
            cancel_btn = box.addButton(QMessageBox.StandardButton.Cancel)
            box.setDefaultButton(save_btn)
            box.exec()
            clicked = box.clickedButton()
            if clicked is save_btn:
                if self.save_rom(sid, interactive=True) is None:
                    return False
            elif clicked is not discard_btn or clicked is cancel_btn:
                return False
        prev_active = self.session
        prev_had_compare = bool(prev_active is not None and prev_active.has_compare)
        self.session_manager.close_session(sid)
        active = self.session
        active_changed = active is not prev_active
        lost_compare = (
            not active_changed
            and prev_had_compare
            and not (active is not None and active.has_compare)
        )
        if active is None or active_changed or lost_compare:
            if active is None or not active.has_compare:
                self.set_compare_view("current")
        if active_changed:
            self.tracker.set_session(active)
            self._sync_live_tuning_for_active_session()
        self.tree_dock.set_open_sessions(
            self.session_manager.sessions, self.session_manager.active_session_id
        )
        if active_changed:
            self.tree_dock.set_session(active)
            if active is not None:
                self._autobind_rom_placeholders()
        self._refresh_open_cards()
        self._refresh_chrome(tree_mode="rebuild" if active_changed else "badges")
        self.window.update_ecu_identity_label()
        return True

    def confirm_close_dirty_roms(self, *, interactive: bool = True) -> bool:
        """Close guard prompting Save / Discard / Cancel when any open ROM has unsaved edits."""
        dirty = self.session_manager.dirty_sessions()
        if not dirty or not interactive:
            return True
        lines = [
            f"- {entry.display_title()} ({self._dirty_summary_text(entry.session)})"
            for entry in dirty
        ]
        box = QMessageBox(self.window)
        box.setIcon(QMessageBox.Icon.Warning)
        box.setWindowTitle("Unsaved ROM Changes")
        box.setText(
            f"{len(dirty)} open ROM image(s) have unsaved changes."
            if len(dirty) > 1
            else f"ROM {dirty[0].display_title()} has unsaved changes."
        )
        box.setInformativeText(
            "Save changes before closing?\n\n" + "\n".join(lines)
        )
        save_btn = box.addButton(QMessageBox.StandardButton.Save)
        discard_btn = box.addButton(QMessageBox.StandardButton.Discard)
        cancel_btn = box.addButton(QMessageBox.StandardButton.Cancel)
        box.setDefaultButton(save_btn)
        box.exec()
        clicked = box.clickedButton()
        if clicked is save_btn:
            for entry in dirty:
                if self.save_rom(entry.session_id, interactive=True) is None:
                    return False
            return True
        if clicked is discard_btn:
            return True
        if clicked is cancel_btn:
            return False
        return False

    def load_compare(self, path: Path | str) -> list[str]:
        if self.session is None:
            raise ValueError("Open a primary ROM (.bin) first.")
        notes = self.session.load_compare(path)
        entry = self.session_manager.active_entry
        if entry is not None:
            entry.compare_session_id = None
        self._refresh_open_cards()
        self._refresh_chrome()
        return notes

    def compare_with_open_rom(self, compare_session_id: str) -> None:
        active_sid = self.session_manager.active_session_id
        if active_sid is None:
            raise ValueError("Open a primary ROM (.bin) first.")
        self.session_manager.set_compare_session(active_sid, compare_session_id)
        cmp_entry = self.session_manager.entry(compare_session_id)
        self._refresh_open_cards()
        self._refresh_chrome()
        self.window.toasts.push(
            f"Comparing {self.session.definition.rom_id.xmlid} against {cmp_entry.display_title()}"
        )

    def prompt_compare_rom(self) -> None:
        """Smart Compare action: auto-compare single other open ROM, choose among 2+, or browse .bin."""
        if self.session is None:
            QMessageBox.information(self.window, "Compare ROM", "Open a primary ROM (.bin) first.")
            return
        others = self.session_manager.other_sessions()
        if not others:
            self.prompt_load_compare()
            return
        active_entry = self.session_manager.active_entry
        already_comparing_only_other = (
            len(others) == 1
            and active_entry is not None
            and active_entry.compare_session_id == others[0].session_id
        )
        if len(others) == 1 and not already_comparing_only_other:
            try:
                self.compare_with_open_rom(others[0].session_id)
            except Exception as exc:
                QMessageBox.warning(self.window, "Compare Error", str(exc))
            return
        browse_label = "Browse .bin..."
        clear_label = "Clear Compare"
        labels = [f"[{idx + 1}] {e.display_title()}" for idx, e in enumerate(others)]
        label_map = dict(zip(labels, others))
        choices = [*labels, browse_label]
        if self.session.has_compare:
            choices.append(clear_label)
        chosen_label, ok = QInputDialog.getItem(
            self.window,
            "Compare ROM",
            "Select an open ROM to compare against, or browse for a .bin file:",
            choices,
            0,
            False,
        )
        if not ok or not chosen_label:
            return
        if chosen_label == browse_label:
            self.prompt_load_compare()
            return
        if chosen_label == clear_label:
            self.clear_compare()
            return
        match = label_map.get(chosen_label)
        if match is not None:
            try:
                self.compare_with_open_rom(match.session_id)
            except Exception as exc:
                QMessageBox.warning(self.window, "Compare Error", str(exc))

    def prompt_compare_open_rom(self) -> None:
        if self.session is None:
            QMessageBox.information(self.window, "Compare ROM", "Open a primary ROM (.bin) first.")
            return
        others = self.session_manager.other_sessions()
        if not others:
            QMessageBox.information(
                self.window,
                "Compare Against Open ROM",
                "Open a second ROM image first to compare two open ROMs side by side.",
            )
            return
        labels = [f"[{idx + 1}] {e.display_title()}" for idx, e in enumerate(others)]
        label_map = dict(zip(labels, others))
        chosen_label, ok = QInputDialog.getItem(
            self.window,
            "Compare Against Open ROM",
            "Select open ROM to compare against active ROM:",
            labels,
            0,
            False,
        )
        if not ok or not chosen_label:
            return
        match = label_map.get(chosen_label)
        if match is not None:
            try:
                self.compare_with_open_rom(match.session_id)
            except Exception as exc:
                QMessageBox.warning(self.window, "Compare Error", str(exc))

    def _on_copy_table_from_open_rom(self, source_session_id: str, target_table_id: str) -> None:
        try:
            self.copy_table_from_open_rom(source_session_id, target_table_id)
        except Exception as exc:
            QMessageBox.warning(self.window, "Copy Table Failed", str(exc))

    def copy_table_from_open_rom(
        self,
        source_session_id: str,
        target_table_id: str,
        *,
        copy_axes: bool = True,
    ) -> CrossRomCopyResult:
        active_sid = self.session_manager.active_session_id
        if active_sid is None or self.session is None:
            raise ValueError("No active ROM is loaded.")
        src_sess = self.session_manager.get(source_session_id)
        dst_tbl = self.session.table(target_table_id)
        src_tbl = find_matching_table(dst_tbl, src_sess.definition)
        if src_tbl is None:
            raise KeyError(
                f"Table {dst_tbl.name!r} not found in source ROM {src_sess.definition.rom_id.xmlid}"
            )
        result = self.session_manager.copy_table(
            source_session_id,
            active_sid,
            src_tbl.id,
            target_table_id=target_table_id,
            copy_axes=copy_axes,
        )
        self._on_rom_edited()
        self._refresh_open_cards()
        ax_note = (
            f" + {'/'.join(a.upper() for a in result.axes_copied)} axis"
            if result.axes_copied
            else ""
        )
        warn_note = f" ({result.warnings[0]})" if result.warnings else ""
        self.window.toasts.push(
            f"Copied {result.table_name} ({result.cells_copied} cell(s){ax_note}) "
            f"from {result.source_rom_id}{warn_note}"
        )
        return result

    def clear_compare(self) -> None:
        if self.session is not None:
            entry = self.session_manager.active_entry
            if entry is not None:
                entry.compare_session_id = None
            self.session.clear_compare()
            self.set_compare_view("current")
            self._refresh_open_cards()
            self._refresh_chrome()

    def _preflight_save_checks(
        self, target: RomSession, *, interactive: bool, action_verb: str = "Save"
    ) -> tuple[bool, bool]:
        """Collect all save/export confirmations without mutating ``target`` on cancel.

        Returns ``(proceed, need_mirror_resync)``.
        """
        if not interactive:
            return True, False
        need_resync = False
        mismatches = target.check_mirror_parity(source="current")
        if mismatches:
            summary = "\n".join(f"- {item.describe()}" for item in mismatches[:6])
            if len(mismatches) > 6:
                summary += f"\n... and {len(mismatches) - 6} more"
            box = QMessageBox(self.window)
            box.setIcon(QMessageBox.Icon.Warning)
            box.setWindowTitle("Mirrored Table Parity Check")
            box.setText(
                f"Cannot {action_verb.lower()} while {len(mismatches)} mirrored copy region(s) "
                "differ from primary."
            )
            box.setInformativeText(summary)
            resync_btn = box.addButton(
                f"Resync Mirrors & {action_verb}", QMessageBox.ButtonRole.AcceptRole
            )
            box.addButton(QMessageBox.StandardButton.Cancel)
            box.exec()
            if box.clickedButton() is not resync_btn:
                return False, False
            need_resync = True
        if not target.has_checksum_provider:
            cs_box = QMessageBox(self.window)
            cs_box.setIcon(QMessageBox.Icon.Warning)
            cs_box.setWindowTitle("Checksum Recalculation Unavailable (Manual Override)")
            cs_box.setText(
                f"ROM definition {target.definition.rom_id.xmlid} has no registered checksum module."
            )
            cs_box.setInformativeText(
                "The saved .bin image will be written with unmodified checksums. "
                "Recalculate checksums with a compatible flasher before flashing."
            )
            proceed_btn = cs_box.addButton(
                f"{action_verb} Without Checksum Recalculation",
                QMessageBox.ButtonRole.AcceptRole,
            )
            cs_box.addButton(QMessageBox.StandardButton.Cancel)
            cs_box.exec()
            if cs_box.clickedButton() is not proceed_btn:
                return False, False
        return True, need_resync

    def save_rom(
        self, session_id: str | None = None, *, interactive: bool = True
    ) -> Path | None:
        sid = session_id or self.session_manager.active_session_id
        if sid is None:
            return None
        entry = self.session_manager.entry(sid)
        target = entry.session
        if target.source_path is None:
            if interactive:
                return self.prompt_save_rom_as(session_id=sid)
            raise ValueError("ROM session has no source_path; use save_as() or export_rom().")
        ok, need_resync = self._preflight_save_checks(
            target, interactive=interactive, action_verb="Save"
        )
        if not ok:
            return None
        if need_resync and target.resync_mirrors():
            self._on_rom_edited()
        try:
            out = target.save(recalculate_checksums=True)
        except Exception as exc:
            if interactive:
                QMessageBox.critical(self.window, "Save ROM Failed", str(exc))
                return None
            raise
        self._refresh_chrome(tree_mode="badges")
        if target.has_checksum_provider:
            self.window.toasts.push(f"Saved verified ROM \u00b7 {out.name}")
        else:
            self.window.toasts.push(
                f"Saved ROM (checksums not recalculated) \u00b7 {out.name}"
            )
        return out

    def prompt_save_rom_as(self, session_id: str | None = None) -> Path | None:
        sid = session_id or self.session_manager.active_session_id
        if sid is None:
            return None
        entry = self.session_manager.entry(sid)
        target = entry.session
        default_name = (
            target.source_path.name
            if target.source_path is not None
            else f"{target.definition.rom_id.xmlid}-modified.bin"
        )
        start_dir = (
            str(target.source_path.parent)
            if target.source_path is not None
            else (self.window.dialog_dir("export_rom") or self.window.dialog_dir("rom"))
        )
        initial = str(Path(start_dir) / default_name) if start_dir else default_name
        chosen, _ = QFileDialog.getSaveFileName(
            self.window,
            "Save ROM As (.bin)",
            initial,
            "ROM Images (*.bin)",
        )
        if not chosen:
            return None
        ok, need_resync = self._preflight_save_checks(
            target, interactive=True, action_verb="Save"
        )
        if not ok:
            return None
        if need_resync and target.resync_mirrors():
            self._on_rom_edited()
        self.window.remember_dialog_dir("export_rom", chosen)
        try:
            out = target.save_as(chosen, recalculate_checksums=True)
        except Exception as exc:
            QMessageBox.critical(self.window, "Save ROM As Failed", str(exc))
            return None
        self.session_manager.rename_session(sid, out.name)
        if sid == self.session_manager.active_session_id:
            self.window.controller.store_settings(last_rom_path=str(out.resolve()))
            self.window.controller.flush_settings()
        self._refresh_chrome(tree_mode="badges")
        if target.has_checksum_provider:
            self.window.toasts.push(f"Saved verified ROM \u00b7 {out.name}")
        else:
            self.window.toasts.push(
                f"Saved ROM (checksums not recalculated) \u00b7 {out.name}"
            )
        return out

    def export_rom(self, path: Path | str) -> Path:
        if self.session is None:
            raise ValueError("No ROM is currently loaded.")
        has_cs = self.session.has_checksum_provider
        out = self.session.export_file(path, recalculate_checksums=True)
        if has_cs:
            self.window.toasts.push(f"Exported verified ROM \u00b7 {out.name}")
        else:
            self.window.toasts.push(
                f"Exported ROM (checksums not recalculated) \u00b7 {out.name}"
            )
        return out

    def prompt_load_defs(self) -> None:
        chosen, _ = QFileDialog.getOpenFileName(
            self.window,
            "Load ROM Definition Pack",
            self.window.dialog_dir("defs"),
            "ROM Definitions (*.xml *.json *.zip);;RomRaider ECU XML (*.xml);;Native JSON Packs (*.json *.zip);;All files (*)",
        )
        if not chosen:
            return
        self.window.remember_dialog_dir("defs", chosen)
        try:
            resolved = Path(chosen).expanduser().resolve()
            pack = self.load_definition_pack(
                resolved, persist=True, replace_sources=False
            )
            st0 = self.def_manager.statuses()[0]
            self.window.toasts.push(
                f"Loaded {st0.rom_count} ROM(s) from {resolved.name} ({len(pack.roms)} total)"
            )
        except Exception as exc:
            QMessageBox.warning(self.window, "Definition Pack Error", str(exc))

    def prompt_open_rom(self) -> None:
        if self.pack is None:
            self.prompt_load_defs()
            if self.pack is None:
                return
        chosen, _ = QFileDialog.getOpenFileName(
            self.window,
            "Open ECU ROM Image",
            self.window.dialog_dir("rom"),
            "ROM Images (*.bin);;All files (*)",
        )
        if not chosen:
            return
        self.window.remember_dialog_dir("rom", chosen)
        try:
            self.open_rom(chosen)
        except Exception as exc:
            QMessageBox.warning(self.window, "Open ROM Error", str(exc))

    def prompt_load_compare(self) -> None:
        if self.session is None:
            QMessageBox.information(self.window, "Compare ROM", "Open a primary ROM (.bin) first.")
            return
        chosen, _ = QFileDialog.getOpenFileName(
            self.window,
            "Open Compare ROM Image",
            self.window.dialog_dir("compare_rom") or self.window.dialog_dir("rom"),
            "ROM Images (*.bin);;All files (*)",
        )
        if not chosen:
            return
        self.window.remember_dialog_dir("compare_rom", chosen)
        try:
            notes = self.load_compare(chosen)
            if notes:
                QMessageBox.warning(self.window, "Compare Warning", "\n".join(notes))
        except Exception as exc:
            QMessageBox.warning(self.window, "Compare Error", str(exc))

    def prompt_export_rom(self) -> None:
        if self.session is None:
            return
        default_name = (
            f"{self.session.definition.rom_id.xmlid}-modified.bin"
        )
        start_dir = self.window.dialog_dir("export_rom") or self.window.dialog_dir("rom")
        initial = str(Path(start_dir) / default_name) if start_dir else default_name
        chosen, _ = QFileDialog.getSaveFileName(
            self.window,
            "Export Modified ROM (.bin)",
            initial,
            "ROM Images (*.bin)",
        )
        if not chosen:
            return
        ok, need_resync = self._preflight_save_checks(
            self.session, interactive=True, action_verb="Export"
        )
        if not ok:
            return
        if need_resync and self.session.resync_mirrors():
            self._on_rom_edited()
        self.window.remember_dialog_dir("export_rom", chosen)
        try:
            self.export_rom(chosen)
        except Exception as exc:
            QMessageBox.critical(self.window, "Export ROM Failed", str(exc))

    def _hide_tree_dock(self) -> None:
        self.window.dock_host.set_dock_visible(ROM_DOCK_ID, False)
        self._refresh_chrome(tree_mode="none")

    def toggle_tree_dock(self) -> None:
        visible = self.window.dock_host.is_dock_visible(ROM_DOCK_ID)
        self.window.dock_host.set_dock_visible(ROM_DOCK_ID, not visible)
        self._refresh_chrome(tree_mode="none")
        self.window._refresh_top_icons()

    def _resolve_default_tables(
        self, session: RomSession | None
    ) -> dict[str, object | None]:
        if session is None:
            return {"ign_main": None, "fuel_main": None, "idle_2d": None}
        tables = session.definition.tables
        t3d_list = [t for t in tables if t.is_3d]
        t2d_list = [t for t in tables if t.is_2d]

        ign_tbl = next(
            (t for t in t3d_list if "ignition" in t.name.lower() and "high" in t.name.lower()),
            None,
        )
        if ign_tbl is None:
            ign_tbl = next((t for t in t3d_list if "ignition" in t.name.lower()), None)
        if ign_tbl is None and t3d_list:
            ign_tbl = t3d_list[0]

        fuel_tbl = next(
            (
                t
                for t in t3d_list
                if t is not ign_tbl and ("afr" in t.name.lower() or "fuel" in t.name.lower())
            ),
            None,
        )
        if fuel_tbl is None:
            fuel_tbl = next((t for t in t3d_list if t is not ign_tbl), None)

        idle_tbl = next((t for t in t2d_list if "idle" in t.name.lower()), None)
        if idle_tbl is None and t2d_list:
            idle_tbl = t2d_list[0]
        return {"ign_main": ign_tbl, "fuel_main": fuel_tbl, "idle_2d": idle_tbl}

    def _build_rom_tuning_tab(self, session: RomSession | None) -> TabSpec:
        resolved = self._resolve_default_tables(session)
        ign_tbl = resolved["ign_main"]
        fuel_tbl = resolved["fuel_main"]
        idle_tbl = resolved["idle_2d"]

        widgets: list[WidgetSpec] = [
            WidgetSpec(id="rt-rpm", type="scale", title="ENGINE SPEED", ids=("rpm",), x=0, y=0, w=4, h=3, options={"face": "scale"}),
            WidgetSpec(id="rt-load", type="instrument", title="CALCULATED LOAD", ids=("calculated_load",), x=4, y=0, w=4, h=3, options={"face": "history"}),
            WidgetSpec(id="rt-bfs", type="instrument", title="BFS", ids=("bfs",), x=8, y=0, w=4, h=3, options={"face": "history"}),
            WidgetSpec(id="rt-ign", type="instrument", title="TIMING COMMAND", ids=("final_timing",), x=12, y=0, w=4, h=3, options={"face": "history"}),
            WidgetSpec(id="rt-knock", type="instrument", title="KNOCK RETARD", ids=("knock_timing_state",), x=16, y=0, w=4, h=3, options={"face": "history", "alerts": [{"channel": "knock_timing_state", "op": "<", "value": "0"}]}),
            WidgetSpec(id="rt-ect", type="instrument", title="COOLANT", ids=("coolant",), x=20, y=0, w=4, h=3, options={"face": "history"}),
            WidgetSpec(id="rt-maf", type="instrument", title="MAF BANK 1", ids=("maf_b1",), x=24, y=0, w=4, h=3, options={"face": "history"}),
        ]
        if ign_tbl is not None:
            self.tracker.watch_table(ign_tbl.id)
        widgets.append(
            WidgetSpec(
                id="rt-3d-main",
                type="rom3d",
                title=ign_tbl.name if ign_tbl is not None else "High-Octane Ignition Map (3D)",
                ids=(),
                x=0,
                y=3,
                w=18,
                h=13,
                options={"table_id": ign_tbl.id if ign_tbl is not None else "", "role": "ign_main"},
            )
        )
        widgets.append(
            WidgetSpec(
                id="rt-params",
                type="romparams",
                title="ROM Parameters",
                ids=(),
                x=18,
                y=3,
                w=10,
                h=13,
                options={},
            )
        )
        if fuel_tbl is not None:
            self.tracker.watch_table(fuel_tbl.id)
        widgets.append(
            WidgetSpec(
                id="rt-3d-sec",
                type="rom3d",
                title=fuel_tbl.name if fuel_tbl is not None else "Target AFR / Fuel Map (3D)",
                ids=(),
                x=0,
                y=16,
                w=14,
                h=10,
                options={"table_id": fuel_tbl.id if fuel_tbl is not None else "", "role": "fuel_main"},
            )
        )
        if idle_tbl is not None:
            self.tracker.watch_table(idle_tbl.id)
        widgets.append(
            WidgetSpec(
                id="rt-2d",
                type="rom2d",
                title=idle_tbl.name if idle_tbl is not None else "Idle Target (2D)",
                ids=(),
                x=14,
                y=16,
                w=14,
                h=5,
                options={"table_id": idle_tbl.id if idle_tbl is not None else "", "role": "idle_2d"},
            )
        )
        widgets.append(
            WidgetSpec(
                id="rt-trace",
                type="plot",
                title="Live Tuning Trace",
                ids=("rpm", "bfs", "apc_command", "knock_timing_state"),
                x=14,
                y=21,
                w=14,
                h=5,
                options={"panes": [["rpm", "bfs"], ["apc_command", "knock_timing_state"]]},
            )
        )
        return TabSpec(id="tab-rom-tuning", name="ROM Tuning", widgets=tuple(widgets))

    def _append_rom_tuning_tab(self, ws: Workspace) -> Workspace:
        if any(tab.name == "ROM Tuning" for tab in ws.tabs):
            return ws
        tab = self._build_rom_tuning_tab(self.session)
        return Workspace(
            version=ws.version,
            tabs=(*ws.tabs, tab),
            active_tab_id=ws.active_tab_id,
            virtuals=ws.virtuals,
            colors=dict(ws.colors),
            color_mode=ws.color_mode,
        )

    def _init_starter_workspace(self) -> None:
        from dataclasses import replace

        settings_path = getattr(self.window.controller, "settings_path", None)
        if settings_path is not None and Path(settings_path).is_file():
            reloaded = dashboard_settings.load(
                Path(settings_path),
                registry=self.window.widget_registry,
                dock_registry=self.window.dock_registry,
            )
            cur = self.window.controller.settings
            updates: dict[str, Any] = {}
            if reloaded.presets and reloaded.presets != cur.presets:
                updates["presets"] = reloaded.presets
            if reloaded.workspace is not None and (
                cur.workspace is None or reloaded.workspace != cur.workspace
            ):
                updates["workspace"] = reloaded.workspace
                self.window._workspace = reloaded.workspace
            if updates:
                self.window.controller.settings = replace(cur, **updates)
                self.window._sync_workspace_ui()
                self.window.refresh_session_baseline_from_settings()
                if "workspace" in updates:
                    return
        if self.window.controller.settings.workspace is None:
            ws = self._append_rom_tuning_tab(self.window.workspace)
            if ws != self.window.workspace:
                self.window._workspace = ws
                self.window._sync_workspace_ui()
                self.window.reset_clean_session_baseline(ws)
                return
        # Always sync once after registering ROM widget factories so any saved ROM cards
        # rendered as PlaceholderWidgetCard during DashboardMainWindow.__init__ are upgraded.
        self.window._sync_workspace_ui()

    def _autobind_rom_placeholders(self) -> None:
        if self.session is None:
            return
        resolved = self._resolve_default_tables(self.session)
        valid_ids = {t.id for t in self.session.definition.tables}
        ws = self.window.workspace
        changed = False
        new_tabs: list[TabSpec] = []
        for tab in ws.tabs:
            new_widgets: list[WidgetSpec] = []
            for w in tab.widgets:
                if w.type in ("rom3d", "rom2d"):
                    cur_tid = str(w.options.get("table_id", ""))
                    role = str(w.options.get("role", ""))
                    if (not cur_tid or cur_tid not in valid_ids) and role in resolved:
                        target_tbl = resolved[role]
                        if target_tbl is not None:
                            new_opts = dict(w.options)
                            new_opts["table_id"] = target_tbl.id
                            self.tracker.watch_table(target_tbl.id)
                            w = WidgetSpec(
                                id=w.id,
                                type=w.type,
                                title=target_tbl.name,
                                ids=w.ids,
                                x=w.x,
                                y=w.y,
                                w=w.w,
                                h=w.h,
                                options=new_opts,
                            )
                            changed = True
                        elif cur_tid:
                            new_opts = dict(w.options)
                            new_opts["table_id"] = ""
                            w = WidgetSpec(
                                id=w.id,
                                type=w.type,
                                title="ROM Table",
                                ids=w.ids,
                                x=w.x,
                                y=w.y,
                                w=w.w,
                                h=w.h,
                                options=new_opts,
                            )
                            changed = True
                    elif cur_tid in valid_ids:
                        self.tracker.watch_table(cur_tid)
                new_widgets.append(w)
            new_tabs.append(TabSpec(id=tab.id, name=tab.name, widgets=tuple(new_widgets)))
        if changed:
            next_ws = Workspace(
                version=ws.version,
                tabs=tuple(new_tabs),
                active_tab_id=ws.active_tab_id,
                virtuals=ws.virtuals,
                colors=dict(ws.colors),
                color_mode=ws.color_mode,
            )
            self.window.commit_workspace(next_ws, preserve_clean_state=True)

    def _revert_single_table(self, table_id: str) -> None:
        if self.session is None:
            return
        try:
            tbl = self.session.table(table_id)
        except KeyError:
            return
        if self.session.revert_table(table_id):
            self._on_rom_edited()
            self.window.toasts.push(f"Reverted {tbl.name} to stock")

    def open_rom_tuning_tab(self) -> TabSpec | None:
        """Create or focus the prototype-aligned ROM Tuning workspace tab."""
        for tab in self.window.workspace.tabs:
            if tab.name == "ROM Tuning":
                self.window.select_tab(tab.id)
                return tab

        if self.session is None:
            self.prompt_open_rom()

        tab = self._build_rom_tuning_tab(self.session)
        ws = self.window.workspace
        next_ws = Workspace(
            version=ws.version,
            tabs=(*ws.tabs, tab),
            active_tab_id=tab.id,
            virtuals=ws.virtuals,
            colors=dict(ws.colors),
            color_mode=ws.color_mode,
        )
        self.window.commit_workspace(next_ws, notice="Opened ROM Tuning workspace")
        return tab

    def open_table_widget(
        self,
        table_id: str,
        *,
        col: int | None = None,
        row: int | None = None,
        force_new: bool = False,
    ) -> WidgetSpec | None:
        if self.session is None:
            return None
        tbl = self.session.table(table_id)
        if tbl.is_param:
            return self.open_params_widget(
                category=tbl.category,
                focus_table_id=tbl.id,
                col=col,
                row=row,
                force_new=force_new,
            )

        # Only focus an existing widget on the CURRENT active tab (never jump tabs on drop/dbl-click).
        active = self.window.workspace.active_tab
        if not force_new and active is not None:
            for w in active.widgets:
                if w.type in ("rom3d", "rom2d") and w.options.get("table_id") == table_id:
                    self.window.focus_widget(w.id)
                    return w

        w_type = "rom3d" if tbl.is_3d else "rom2d"
        type_spec = self.window.widget_registry.require(w_type)
        spec = WidgetSpec(
            id=f"w-{uuid.uuid4().hex[:8]}",
            type=w_type,
            title=tbl.name,
            ids=(),
            x=0 if col is None else max(0, col),
            y=0 if row is None else max(0, row),
            w=type_spec.default_w,
            h=type_spec.default_h,
            options={"table_id": table_id},
        )
        self.tracker.watch_table(table_id)
        return self.window.add_widget_spec(spec, notice=f"Opened {tbl.name}")

    def open_params_widget(
        self,
        *,
        category: str = "",
        focus_table_id: str = "",
        col: int | None = None,
        row: int | None = None,
        force_new: bool = False,
    ) -> WidgetSpec | None:
        cat = category.strip()
        active = self.window.workspace.active_tab
        if not force_new and active is not None:
            for w in active.widgets:
                if w.type == "romparams" and str(w.options.get("category", "")).strip() == cat:
                    self.window.focus_widget(w.id)
                    if focus_table_id:
                        card = self.window.workspace_area.canvas.card(w.id)
                        if card is not None and hasattr(card, "focus_parameter"):
                            card.focus_parameter(focus_table_id)
                    return w
        type_spec = self.window.widget_registry.require("romparams")
        title = cat if cat else "ROM Parameters"
        opts: dict = {}
        if cat:
            opts["category"] = cat
        if focus_table_id:
            opts["focus_table_id"] = focus_table_id
        spec = WidgetSpec(
            id=f"w-{uuid.uuid4().hex[:8]}",
            type="romparams",
            title=title,
            ids=(),
            x=0 if col is None else max(0, col),
            y=0 if row is None else max(0, row),
            w=type_spec.default_w,
            h=type_spec.default_h,
            options=opts,
        )
        return self.window.add_widget_spec(spec, notice=f"Opened {title}")

    def _on_table_dropped(self, payload: bytes, col: int, row: int) -> None:
        table_id = payload.decode("utf-8", "ignore").strip()
        if table_id:
            try:
                self.open_table_widget(table_id, col=col, row=row, force_new=True)
            except KeyError:
                pass

    def undo_edit(self) -> None:
        if self.session is not None and self.session.undo() is not None:
            self._on_rom_edited()

    def redo_edit(self) -> None:
        if self.session is not None and self.session.redo() is not None:
            self._on_rom_edited()

    def revert_all(self, *, confirm: bool = False) -> None:
        if self.session is None:
            return
        mod_n = self.session.total_modified_cells()
        mod_bytes = self.session.modified_byte_count()
        if mod_n == 0 and mod_bytes == 0:
            return
        if confirm:
            desc = (
                f"{mod_n} modified cell(s)"
                if mod_n > 0
                else f"{mod_bytes} modified byte(s)"
            )
            ans = QMessageBox.question(
                self.window,
                "Revert All ROM Changes",
                f"Revert all {desc} across the ROM to stock?",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No,
            )
            if ans != QMessageBox.StandardButton.Yes:
                return
        if self.session.revert_all():
            self._on_rom_edited()
            self.window.toasts.push("Reverted all ROM changes to stock")

    def open_diff_dialog(self) -> None:
        if self.session is None:
            return
        dlg = RomDiffSummaryDialog(
            self.session,
            on_jump=self.open_table_widget,
            on_changed=self._on_rom_edited,
            parent=self.window,
        )
        dlg.exec()

    def open_info_dialog(self) -> None:
        if self.session is None:
            self.prompt_open_rom()
            return
        dlg = RomInfoDialog(
            self.session, parent=self.window, on_changed=self._on_rom_edited
        )
        dlg.exec()

    def open_table_properties(self, table_id: str) -> None:
        if self.session is None:
            return
        try:
            self.session.table(table_id)
        except KeyError:
            return
        dlg = TablePropertiesDialog(self.session, table_id, parent=self.window)
        dlg.exec()

    def _refresh_open_cards(self) -> None:
        for card in self.window.workspace_area.canvas.all_cards():
            if isinstance(card, Rom3DWidgetCard):
                card._last_meta_sig = None
                card._last_static_sig = None
                card._last_render_sig = None
                card.table_canvas._invalidate_static()
                card.table_canvas._clamp_selection()
                card._update_meta()
                card._sync_table_canvas_size()
                card.table_canvas.update()
                card.surface_canvas.update()
            elif isinstance(card, Rom2DWidgetCard):
                card._last_meta_sig = None
                card._last_static_sig = None
                card._last_render_sig = None
                card.table_canvas._invalidate_static()
                card.table_canvas._clamp_selection()
                card._update_meta()
                card._sync_table_canvas_geometry()
                card.curve_canvas.update()
                card.table_canvas.update()
            elif isinstance(card, RomParamsWidgetCard):
                card.rebuild_list()

    def _on_pill_clicked(self) -> None:
        if self.session is None:
            self.prompt_open_rom()
        else:
            self.open_info_dialog()

    def _on_rom_edited(self) -> None:
        self._refresh_chrome(tree_mode="badges")

    def _on_theme_changed(self, theme: ThemeTokens) -> None:
        self.tree_dock.set_theme(theme)
        self._refresh_chrome(tree_mode="rebuild")

    def _refresh_chrome(self, *, tree_mode: str = "rebuild") -> None:
        self.tree_dock.set_open_sessions(
            self.session_manager.sessions, self.session_manager.active_session_id
        )
        if tree_mode == "rebuild":
            self.tree_dock.rebuild_tree()
        elif tree_mode == "badges":
            self.tree_dock.refresh_modified_state()
        t = self.window.theme
        rom_open = self.window.dock_host.is_dock_visible(ROM_DOCK_ID)
        ico_s = scaled_px(14)
        max_pill_w = scaled_px(320)
        self.status_pill.setMaximumWidth(max_pill_w)
        self.status_pill.setIconSize(QSize(ico_s, ico_s))
        self.rom_toggle_btn.setFixedHeight(scaled_px(24))
        self.rom_toggle_btn.setIconSize(QSize(ico_s, ico_s))
        rom_icon = render_icon("chip", t.text if rom_open else t.soft, ico_s)
        self.rom_toggle_btn.setIcon(rom_icon)
        self.window.dock_host.set_dock_icon(ROM_DOCK_ID, rom_icon)
        self.rom_toggle_btn.setProperty("active", "true" if rom_open else "false")
        self.rom_toggle_btn.style().unpolish(self.rom_toggle_btn)
        self.rom_toggle_btn.style().polish(self.rom_toggle_btn)

        if self.session is None:
            self.rom_toggle_btn.setText("ROM")
            self.window.dock_host.set_dock_title(ROM_DOCK_ID, "ROM")
            self.status_pill.setText("ROM: None")
            self.status_pill.setToolTip("No ROM image loaded (click to open ROM)")
            self.status_pill.setStyleSheet("")
            self._update_live_status_pill()
            self.window._sync_menu_states(force=True)
            return
        rid = self.session.definition.rom_id.xmlid
        fname = self.session.source_path.name if self.session.source_path is not None else ""
        short_fname = (fname[:22] + "...") if len(fname) > 25 else fname
        mod_n = self.session.total_modified_cells()
        mod_bytes = self.session.modified_byte_count()
        has_mods = mod_n > 0 or mod_bytes > 0
        open_n = len(self.session_manager)
        dock_label = f"ROM *{mod_n}" if mod_n > 0 else ("ROM *" if mod_bytes > 0 else "ROM")
        self.rom_toggle_btn.setText(dock_label)
        self.window.dock_host.set_dock_title(ROM_DOCK_ID, dock_label)
        prefix_parts = [f"ROM {rid}"]
        if open_n > 1:
            prefix_parts.append(f"[{open_n}]")
        suffix_parts: list[str] = []
        if mod_n > 0:
            suffix_parts.append(f"*{mod_n}")
        elif mod_bytes > 0:
            suffix_parts.append(f"*{mod_bytes}B")
        if self.session.has_compare:
            suffix_parts.append("CMP")
        if self.session.warnings:
            suffix_parts.append("WARN")
        fm = self.status_pill.fontMetrics()
        max_text_w = max(scaled_px(120), max_pill_w - scaled_px(26))
        sep = " \u00b7 "
        if short_fname:
            fixed_parts = [*prefix_parts, *suffix_parts]
            fixed_w = fm.horizontalAdvance(sep.join(fixed_parts) + sep)
            avail_fname_w = max_text_w - fixed_w
            if avail_fname_w >= scaled_px(48):
                elided_fname = fm.elidedText(
                    fname, Qt.TextElideMode.ElideMiddle, avail_fname_w
                )
                pill_text = sep.join([*prefix_parts, elided_fname, *suffix_parts])
            else:
                pill_text = fm.elidedText(
                    sep.join(fixed_parts), Qt.TextElideMode.ElideRight, max_text_w
                )
        else:
            pill_text = fm.elidedText(
                sep.join([*prefix_parts, *suffix_parts]),
                Qt.TextElideMode.ElideRight,
                max_text_w,
            )
        self.status_pill.setText(pill_text)
        self.status_pill.updateGeometry()
        tip_lines = [f"ROM: {rid}"]
        if open_n > 1:
            tip_lines.append(f"Open ROMs: {open_n}")
        if self.session.source_path is not None:
            tip_lines.append(f"File: {self.session.source_path}")
        if mod_n > 0:
            tip_lines.append(f"Modified cells: {mod_n}")
        elif mod_bytes > 0:
            tip_lines.append(f"Modified bytes: {mod_bytes}")
        if self.session.has_compare:
            cmp_lbl = self.session.compare_label or (
                str(self.session.compare_path) if self.session.compare_path is not None else "Compare ROM"
            )
            tip_lines.append(f"Compare: {cmp_lbl}")
        self.status_pill.setToolTip("\n".join(tip_lines))
        self.status_pill.setStyleSheet("")
        self._update_live_status_pill()
        self.window._sync_menu_states(force=True)


def install_rom_plugin(window: DashboardMainWindow) -> RomWorkbenchPlugin:
    """Attach the ROM calibration editor plugin to ``window`` via extension registries."""
    plugin = RomWorkbenchPlugin(window)
    window.rom_plugin = plugin  # type: ignore[attr-defined]
    return plugin
