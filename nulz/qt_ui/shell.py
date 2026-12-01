"""Main PySide6 workbench window: menu bar, icon top bar, docks, grid, replay bar, and footer."""

from __future__ import annotations

import copy
from pathlib import Path
from typing import Callable
import uuid

from PySide6.QtCore import QPoint, Qt, QTimer
from PySide6.QtGui import QAction, QKeySequence, QShortcut
from PySide6.QtWidgets import (
    QApplication,
    QFileDialog,
    QFrame,
    QHBoxLayout,
    QInputDialog,
    QLabel,
    QMainWindow,
    QMenu,
    QMessageBox,
    QPushButton,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from tools.can_dashboard import PRODUCT_NAME, __version__
from tools.can_dashboard import presets as dashboard_presets
from tools.can_dashboard import settings as dashboard_settings
from tools.can_dashboard.channels import ChannelCatalog, assign_workspace_colors
from tools.can_dashboard.cli import LaunchDashboard
from tools.can_dashboard.controller import (
    DashboardController,
    PumpBudget,
    ViewSnapshot,
    default_recording_name,
    format_replay_time,
)
from tools.can_dashboard.extensions import (
    DockRegistry,
    MenuContribution,
    MenuRegistry,
    WidgetRegistry,
    default_dock_registry,
    default_widget_registry,
)
from tools.can_dashboard.qt_ui.dialogs import (
    ColorPickerDialog,
    ColorsDialog,
    DynamicPageDialog,
    EventsDialog,
    ExportLoopDialog,
    LiveFeedDialog,
    PresetsDialog,
    ProtocolInfoDialog,
    SettingsDialog,
    VirtualsDialog,
    WidgetEditorDialog,
)
from tools.can_dashboard.qt_ui.docks import ChannelCatalogDock, DockHost
from tools.can_dashboard.qt_ui.grid import (
    WidgetFactoryRegistry,
    WidgetRenderContext,
    WorkspaceArea,
    WorkspaceTabBar,
)
from tools.can_dashboard.qt_ui.icons import render_icon, render_pixmap
from tools.can_dashboard.qt_ui.replay_bar import ReplayTransportBar
from tools.can_dashboard.qt_ui.theme import (
    DARK_THEME,
    MONO_CSS,
    ThemeTokens,
    apply_theme,
    theme_tokens,
)
from tools.can_dashboard.qt_ui.widgets import register_telemetry_widgets
from tools.can_dashboard.workspace import (
    TabSpec,
    WidgetSpec,
    Workspace,
    find_free_rect,
)


class ProtocolFooter(QFrame):
    """Compact 1-row/2-row protocol status bar matching the prototype's protocol-bar."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("ProtocolFooter")
        self._theme: ThemeTokens = DARK_THEME
        self._expanded = False

        outer = QVBoxLayout(self)
        outer.setContentsMargins(10, 3, 10, 3)
        outer.setSpacing(3)

        row1 = QHBoxLayout()
        row1.setContentsMargins(0, 0, 0, 0)
        row1.setSpacing(8)

        self.status_badge = QLabel("\u25cf OFF")
        self.status_badge.setTextFormat(Qt.TextFormat.RichText)
        row1.addWidget(self.status_badge)

        self._sep = QFrame(self)
        self._sep.setFrameShape(QFrame.Shape.VLine)
        self._sep.setFixedSize(1, 13)
        row1.addWidget(self._sep)

        self._health_icon = QLabel(self)
        self._health_icon.setFixedSize(12, 12)
        row1.addWidget(self._health_icon)

        self.meta_label = QLabel("")
        self.meta_label.setTextFormat(Qt.TextFormat.RichText)
        self.meta_label.setStyleSheet(f"font-family: {MONO_CSS}; font-size: 10px;")
        row1.addWidget(self.meta_label, 1)

        self.health_btn = QToolButton(self)
        self.health_btn.setObjectName("HealthToggleBtn")
        self.health_btn.setFixedSize(20, 20)
        self.health_btn.setCheckable(True)
        self.health_btn.setToolTip("Protocol health")
        self.health_btn.toggled.connect(self.set_expanded)
        row1.addWidget(self.health_btn)
        outer.addLayout(row1)

        self.health_row = QLabel("")
        self.health_row.setStyleSheet(
            f"font-family: {MONO_CSS}; font-size: 10px; padding-top: 3px;"
        )
        self.health_row.setVisible(False)
        outer.addWidget(self.health_row)

        self.set_theme(DARK_THEME)

    def set_theme(self, theme: ThemeTokens) -> None:
        self._theme = theme
        self._sep.setStyleSheet(f"background-color: {theme.line}; border: none;")
        self._health_icon.setPixmap(render_pixmap("health", theme.cyan, 12))
        self.health_btn.setIcon(
            render_icon("down", theme.cyan if self._expanded else theme.soft, 11)
        )
        self.health_row.setStyleSheet(
            f"color: {theme.muted}; font-family: {MONO_CSS}; font-size: 10px; "
            f"border-top: 1px solid {theme.thin}; padding-top: 3px;"
        )

    def set_expanded(self, expanded: bool) -> None:
        self._expanded = bool(expanded)
        self.health_row.setVisible(self._expanded)
        self.health_btn.blockSignals(True)
        self.health_btn.setChecked(self._expanded)
        self.health_btn.blockSignals(False)
        self.health_btn.setIcon(
            render_icon("down", self._theme.cyan if self._expanded else self._theme.soft, 11)
        )

    @property
    def expanded(self) -> bool:
        return self._expanded

    def update_from_snapshot(
        self,
        view: ViewSnapshot,
        *,
        record_status: str,
        raw_record_status: str,
        control_status: str,
        feed_status: str,
        source_short: str = "CAN",
        can_id: int = 0x6F0,
        ui_rate: int = 20,
        page_label: str = "DEFAULT",
        profile_id: int | None = None,
        profile_crc: int | None = None,
        in_replay: bool = False,
        demo: bool = False,
    ) -> None:
        t = self._theme
        if in_replay:
            short, tone = "FILE", "amber"
        elif demo and view.source_active:
            short, tone = "DEMO", "amber"
        elif not view.source_active:
            short, tone = "OFF", "red"
        else:
            short, tone = "CAN", view.status.role
        color = t.role_color(tone)
        self.status_badge.setText(
            f'<span style="color:{color};font-family:{MONO_CSS};font-size:10px;font-weight:700;">'
            f'\u25cf {short}</span>'
        )
        sep = f'<span style="color:{t.muted};"> \u00b7 </span>'
        prof_part = (
            f"v2/P{profile_id} <b style='color:{t.soft}'>0x{profile_crc:04X}</b>"
            if profile_id is not None and profile_crc is not None
            else view.schema_text
        )
        rate_short = view.rate_text.replace("Groups: ", "").replace(" | Frames: ", "/").replace(" Hz/", "/")
        health_map = dict(view.health.items())
        err_cnt = health_map.get("errors", health_map.get("err", health_map.get("malformed", 0)))
        ui_text = f"{ui_rate} Hz" if view.source_active else ("paused" if in_replay else "idle")
        html = (
            f'<span style="color:{t.cyan};">{source_short}</span>'
            f'{sep}<span style="color:{t.muted};">500k</span>'
            f'{sep}<span style="color:{t.muted};">{prof_part}</span>'
            f'{sep}<span style="color:{t.muted};">Pg <b style="color:{t.soft};">{page_label}</b></span>'
            f'{sep}<span style="color:{t.muted};"><b style="color:{t.soft};">{rate_short}</b></span>'
            f'{sep}<span style="color:{t.muted};">UI <b style="color:{t.soft};">{ui_text}</b></span>'
            f'{sep}<span style="color:{t.muted};">Err <b style="color:{t.soft};">{err_cnt}</b></span>'
            f'{sep}<span style="color:{t.muted};">ID <b style="color:{t.soft};">0x{can_id:03X}</b></span>'
        )
        self.meta_label.setText(html)
        self.meta_label.setToolTip(
            f"{view.status.label} | {source_short} · 500k · ID 0x{can_id:03X}\n"
            f"{view.schema_text} · {view.rate_text} · {view.loss_text}\n"
            f"Control: {control_status} · Feed: {feed_status}\n"
            f"{record_status} | {raw_record_status}"
        )
        health_parts = [f"{k} {v}" for k, v in view.health.items()]
        health_parts.append(f"ctrl {control_status}")
        health_parts.append(f"feed {feed_status}")
        health_parts.append(f"{record_status}")
        self.health_row.setText("  \u00b7  ".join(health_parts))


class ToastStack(QWidget):
    """Non-blocking transient toast notification stack anchored to bottom-right."""

    def __init__(self, parent: QWidget) -> None:
        super().__init__(parent)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        self._layout = QVBoxLayout(self)
        self._layout.setContentsMargins(0, 0, 0, 0)
        self._layout.setSpacing(6)
        self._layout.addStretch(1)
        self.hide()

    def push(self, message: str, *, duration_ms: int = 3200) -> None:
        frame = QFrame(self)
        frame.setObjectName("ToastItem")
        frame.setMinimumHeight(28)
        box = QHBoxLayout(frame)
        box.setContentsMargins(10, 5, 10, 5)
        lbl = QLabel(message, frame)
        lbl.setWordWrap(True)
        box.addWidget(lbl)
        self._layout.addWidget(frame)
        self.show()
        self.reposition()

        def _remove() -> None:
            frame.hide()
            frame.setParent(None)
            frame.deleteLater()
            if self._layout.count() <= 1:
                self.hide()
            else:
                self.reposition()

        QTimer.singleShot(duration_ms, _remove)

    def reposition(self) -> None:
        parent = self.parentWidget()
        if parent is None:
            return
        width = min(360, max(240, parent.width() // 3))
        self.setFixedWidth(width)
        self._layout.activate()
        hint_h = max(32, self.sizeHint().height())
        self.resize(width, hint_h)
        x = max(12, parent.width() - self.width() - 16)
        y = max(48, parent.height() - self.height() - 36)
        self.move(x, y)
        self.raise_()


class DashboardMainWindow(QMainWindow):
    """Main PySide6 workbench window with full extension registries for widgets, docks, and menus."""

    def __init__(
        self,
        plan: LaunchDashboard,
        *,
        controller: DashboardController | None = None,
        widget_registry: WidgetRegistry | None = None,
        dock_registry: DockRegistry | None = None,
        menu_registry: MenuRegistry | None = None,
        factory_registry: WidgetFactoryRegistry | None = None,
        widget_editor_opener: Callable[[WidgetSpec | None], None] | None = None,
        virtuals_dialog_opener: Callable[[], None] | None = None,
        colors_dialog_opener: Callable[[], None] | None = None,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.plan = plan
        self.closed = False
        self._channel = plan.channel
        self._can_id = plan.can_id
        self._ack = not plan.listen_only
        self._demo = plan.demo
        self._session_started_mono: float | None = None

        self.widget_registry = widget_registry or default_widget_registry()
        self.dock_registry = dock_registry or default_dock_registry()
        self.menu_registry = menu_registry or MenuRegistry()
        self.factory_registry = (
            factory_registry
            if factory_registry is not None
            else register_telemetry_widgets(WidgetFactoryRegistry(self.widget_registry))
        )
        self._widget_editor_opener = widget_editor_opener
        self._virtuals_dialog_opener = virtuals_dialog_opener
        self._colors_dialog_opener = colors_dialog_opener

        self.controller = (
            controller
            if controller is not None
            else DashboardController(
                profile=plan.profile,
                can_id=plan.can_id,
                tick_divisor=plan.tick_divisor,
                schema=plan.schema,
                configurations=plan.configurations,
                bitrate=plan.bitrate,
                reset_channel=plan.reset_channel,
                replay_speed=plan.replay_speed,
                replay_loop=plan.replay_loop,
                publish_udp=plan.publish_udp,
                settings_path=plan.settings,
            )
        )
        self._workspace: Workspace = dashboard_settings.effective_workspace(
            self.controller.settings
        )
        self._theme: ThemeTokens = theme_tokens(self.controller.settings.theme)
        self._menu_actions: dict[str, QAction] = {}
        self._extension_menus: list[QMenu] = []
        self._theme_listeners: list[Callable[[ThemeTokens], None]] = []
        self._shutdown_listeners: list[Callable[[], None]] = []
        self._active_feed_dialog: LiveFeedDialog | None = None

        self.setWindowTitle(f"{PRODUCT_NAME} v{__version__}")
        self.resize(1366, 768)

        self._build_ui()
        self._build_menubar()
        self._install_shortcuts()
        self.apply_theme_name(self.controller.settings.theme)
        self._sync_workspace_ui()

        # Nonblocking inbox/replay pump timer.
        self._pump_timer = QTimer(self)
        self._pump_timer.setInterval(15)
        self._pump_timer.timeout.connect(self._pump_tick)
        self._pump_timer.start()

        # Independent UI paint timer governed by persisted ui_rate (10/20/30/60 Hz).
        self._paint_timer = QTimer(self)
        self._paint_timer.timeout.connect(self._paint_tick)
        self._apply_ui_rate(self.controller.settings.ui_rate)
        self._paint_timer.start()

        self.controller.restart_feed()
        self._start_initial_source()

    @property
    def workspace(self) -> Workspace:
        return self._workspace

    @property
    def theme(self) -> ThemeTokens:
        return self._theme

    def _make_vdivider(self) -> QFrame:
        div = QFrame(self)
        div.setFrameShape(QFrame.Shape.VLine)
        div.setFixedSize(1, 15)
        self._dividers.append(div)
        return div

    def _build_ui(self) -> None:
        self._dividers: list[QFrame] = []
        central = QWidget(self)
        self.setCentralWidget(central)
        main_layout = QVBoxLayout(central)
        main_layout.setContentsMargins(0, 0, 0, 0)
        main_layout.setSpacing(0)

        # Compact 30px prototype top bar.
        self.top_bar = QFrame(self)
        self.top_bar.setObjectName("TopBar")
        self.top_bar.setFixedHeight(30)
        top = QHBoxLayout(self.top_bar)
        top.setContentsMargins(10, 2, 10, 2)
        top.setSpacing(4)

        self.connect_btn = self._icon_button("Connect / Disconnect (F5)", self.toggle_connect)
        self.stream_btn = self._icon_button("Start / Stop Stream (F6)", self.toggle_stream)
        self.rec_btn = self._icon_button("Start / Stop Recording (F9)", self.toggle_record)
        self.mark_btn = self._icon_button("Set Manual Marker (M)", self.mark_now)
        self.replay_btn = self._icon_button("Switch Replay / Live (Alt+R)", self.toggle_replay_mode)
        self.settings_btn = self._icon_button("Settings (Ctrl+,)", self.open_settings_dialog)

        for btn in (
            self.connect_btn,
            self.stream_btn,
            self.rec_btn,
            self.mark_btn,
            self.replay_btn,
            self.settings_btn,
        ):
            top.addWidget(btn)

        top.addSpacing(6)
        top.addWidget(self._make_vdivider())
        top.addSpacing(6)

        self.source_badge = QLabel("\u25cf DISCONNECTED")
        self.source_badge.setTextFormat(Qt.TextFormat.RichText)
        top.addWidget(self.source_badge)

        top.addSpacing(6)
        top.addWidget(self._make_vdivider())
        top.addSpacing(6)

        self.brand_label = QLabel("VQ HR / SH7058")
        self.brand_label.setStyleSheet(f"font-family: {MONO_CSS}; font-size: 11px;")
        top.addWidget(self.brand_label)

        top.addStretch(1)

        self.map_badge = QLabel("MAP --")
        self.map_badge.setTextFormat(Qt.TextFormat.RichText)
        top.addWidget(self.map_badge)

        self.schema_warn_badge = QLabel("SCHEMA MISMATCH")
        self.schema_warn_badge.setTextFormat(Qt.TextFormat.RichText)
        self.schema_warn_badge.hide()
        top.addSpacing(6)
        top.addWidget(self.schema_warn_badge)

        self._top_bar_layout = top
        self._topbar_ext_anchor_index = top.count()

        top.addSpacing(10)
        self.trc_badge = QLabel("TRC")
        self.trc_badge.hide()
        top.addWidget(self.trc_badge)

        self.clock_icon_label = QLabel(self)
        self.clock_icon_label.setFixedSize(13, 13)
        top.addSpacing(4)
        top.addWidget(self.clock_icon_label)

        self.clock_title_label = QLabel("SESSION")
        top.addSpacing(2)
        top.addWidget(self.clock_title_label)

        self.clock_label = QLabel("00:00")
        top.addSpacing(2)
        top.addWidget(self.clock_label)
        main_layout.addWidget(self.top_bar)

        # Replay transport bar (hidden in live mode).
        self.replay_bar = ReplayTransportBar(self)
        self.replay_bar.hide()
        self.replay_bar.play_toggled.connect(self.controller.toggle_play)
        self.replay_bar.loop_toggled.connect(self.controller.toggle_loop)
        self.replay_bar.mark_in_clicked.connect(self.controller.toggle_loop_in)
        self.replay_bar.mark_out_clicked.connect(self.controller.toggle_loop_out)
        self.replay_bar.speed_changed.connect(self._on_replay_speed_changed)
        self.replay_bar.seek_requested.connect(self._on_replay_seek)
        self.replay_bar.events_clicked.connect(self.open_events_dialog)
        self.replay_bar.export_clicked.connect(self.open_export_loop_dialog)
        self.replay_bar.open_file_clicked.connect(self.open_replay_file_dialog)
        main_layout.addWidget(self.replay_bar)

        # Signal-nav tab strip spans full width above the left docks + grid (matches prototype).
        self.tab_bar = WorkspaceTabBar(self)
        self.channels_btn = QPushButton("Channels", self.tab_bar)
        self.channels_btn.setObjectName("DockToolBtn")
        self.channels_btn.setToolTip("Toggle Channel Catalog (Ctrl+K)")
        self.channels_btn.clicked.connect(self.toggle_channel_catalog)
        self.tab_bar.add_tool_button(self.channels_btn)
        main_layout.addWidget(self.tab_bar)

        # Center workspace area + extensible DockHost.
        self.workspace_area = WorkspaceArea(
            self.factory_registry, self, tab_bar=self.tab_bar
        )
        self.workspace_area.load_preset_requested.connect(self.open_presets_dialog)
        self.workspace_area.new_tab_requested.connect(self.new_tab)
        self.tab_bar.tab_selected.connect(self.select_tab)
        self.tab_bar.tab_reordered.connect(self.reorder_tab)
        self.tab_bar.rename_tab_requested.connect(self.rename_tab)
        self.tab_bar.duplicate_tab_requested.connect(self.duplicate_tab)
        self.tab_bar.delete_tab_requested.connect(self.delete_tab)
        self.tab_bar.add_widget_requested.connect(lambda: self.open_widget_editor(None))

        canvas = self.workspace_area.canvas
        canvas.layout_committed.connect(self._on_grid_layout_committed)
        canvas.edit_widget_requested.connect(self.open_widget_editor)
        canvas.duplicate_widget_requested.connect(self.duplicate_widget)
        canvas.remove_widget_requested.connect(self.remove_widget)
        canvas.channel_dropped_on_canvas.connect(self._on_channel_dropped_on_canvas)
        canvas.channel_dropped_on_widget.connect(self._on_channel_dropped_on_widget)
        canvas.widget_options_updated.connect(self._on_widget_options_updated)
        canvas.color_pick_requested.connect(self.open_channel_color_picker)
        canvas.plot_seek_requested.connect(self._on_replay_seek)
        canvas.add_widget_requested.connect(lambda: self.open_widget_editor(None))

        self.dock_host = DockHost(
            self.workspace_area,
            registry=self.dock_registry,
            initial_widths=self.controller.settings.dock_widths,
            parent=self,
        )
        self.dock_host.dock_width_changed.connect(self._on_dock_width_changed)

        self.channel_dock = ChannelCatalogDock(self)
        self.channel_dock.channel_add_requested.connect(self.add_channel_widget)
        self.channel_dock.virtuals_requested.connect(self.open_virtuals_dialog)
        self.channel_dock.dynamic_page_requested.connect(self.open_dynamic_page_dialog)
        self.channel_dock.close_requested.connect(self._hide_channel_catalog)
        self.dock_host.register_dock_widget("channels", self.channel_dock, visible=False)
        main_layout.addWidget(self.dock_host, 1)

        # Protocol footer.
        self.footer = ProtocolFooter(self)
        main_layout.addWidget(self.footer)

        # Toast stack overlay.
        self.toasts = ToastStack(self)

    def _icon_button(self, tooltip: str, slot: Callable[[], None]) -> QToolButton:
        btn = QToolButton(self)
        btn.setObjectName("IconBarBtn")
        btn.setFixedSize(24, 24)
        btn.setToolTip(tooltip)
        btn.clicked.connect(slot)
        return btn

    def _hide_channel_catalog(self) -> None:
        self.dock_host.set_dock_visible("channels", False)
        self._refresh_top_icons()

    def add_tabbar_tool_button(self, widget: QWidget, *, prepend: bool = True) -> None:
        """Mount an extension dock toggle button into the right side of the tab bar."""
        self.tab_bar.add_tool_button(widget, prepend=prepend)

    def _build_menubar(self) -> None:
        mb = self.menuBar()
        mb.clear()
        self._menu_actions.clear()
        self._extension_menus.clear()

        def _act(
            menu: QMenu,
            key: str,
            text: str,
            slot: Callable[[], None],
            *,
            shortcut: str | None = None,
            checkable: bool = False,
        ) -> QAction:
            action = QAction(text, self)
            if shortcut:
                action.setShortcut(QKeySequence(shortcut))
            action.setCheckable(checkable)
            action.triggered.connect(lambda _checked=False: slot())
            menu.addAction(action)
            self._menu_actions[key] = action
            return action

        # File
        file_menu = mb.addMenu("&File")
        _act(file_menu, "file.open", "Open Recording...", self.open_replay_file_dialog, shortcut="Ctrl+O")
        _act(file_menu, "file.export_loop", "Export Loop...", self.open_export_loop_dialog)
        file_menu.addSeparator()
        _act(file_menu, "file.presets", "Session Presets...", self.open_presets_dialog)
        _act(file_menu, "file.restore_default", "Restore Default Preset", self.restore_default_workspace)
        file_menu.addSeparator()
        _act(file_menu, "file.settings", "Settings...", self.open_settings_dialog, shortcut="Ctrl+,")
        file_menu.addSeparator()
        _act(file_menu, "file.quit", "Quit", self.close, shortcut="Ctrl+Q")

        # Connection
        conn_menu = mb.addMenu("&Connection")
        _act(conn_menu, "conn.connect", "Connect / Disconnect", self.toggle_connect, shortcut="F5")
        _act(conn_menu, "conn.stream", "Start / Stop Stream", self.toggle_stream, shortcut="F6")
        conn_menu.addSeparator()
        _act(conn_menu, "conn.ack", "ACK · Active Acknowledgement", self.toggle_ack, checkable=True)
        _act(conn_menu, "conn.demo", "DEMO · Deterministic Source", self.toggle_demo, checkable=True)
        _act(conn_menu, "conn.auto", "AUTO · ECU EEPROM Autostart", self.controller.toggle_autostart, checkable=True)

        # Recording
        rec_menu = mb.addMenu("&Recording")
        _act(rec_menu, "rec.toggle", "Start / Stop Recording", self.toggle_record, shortcut="F9")
        _act(rec_menu, "rec.mark", "Set Manual Marker", self.mark_now)
        _act(rec_menu, "rec.trc", "Pair Raw CAN Trace (TRC)", self.toggle_record_trc, checkable=True)
        rec_menu.addSeparator()
        _act(rec_menu, "rec.replay", "Switch Replay / Live Mode", self.toggle_replay_mode, shortcut="Alt+R")
        _act(rec_menu, "rec.play", "Play / Pause Replay", self.controller.toggle_play)
        _act(rec_menu, "rec.loop", "Loop Region", self.controller.toggle_loop, checkable=True)
        _act(rec_menu, "rec.in", "Set IN Point", self.controller.toggle_loop_in)
        _act(rec_menu, "rec.out", "Set OUT Point", self.controller.toggle_loop_out)
        rec_menu.addSeparator()
        _act(rec_menu, "rec.events", "Recorded Events...", self.open_events_dialog)

        # Channels
        ch_menu = mb.addMenu("C&hannels")
        _act(ch_menu, "ch.catalog", "Channel Catalog", self.toggle_channel_catalog, shortcut="Ctrl+K", checkable=True)
        _act(ch_menu, "ch.virtuals", "Virtual Parameters (fx)...", self.open_virtuals_dialog, shortcut="Alt+V")
        _act(ch_menu, "ch.dynpage", "ECU Dynamic Page...", self.open_dynamic_page_dialog, shortcut="Alt+P")
        ch_menu.addSeparator()
        _act(ch_menu, "ch.colors", "Channel Colors...", self.open_colors_dialog)

        # Extension menu contributions (e.g. future ROM menu from #222).
        for contrib in self.menu_registry.menus():
            self._mount_menu_contribution(contrib)

        # View
        view_menu = mb.addMenu("&View")
        _act(view_menu, "view.add_widget", "Add Widget...", lambda: self.open_widget_editor(None), shortcut="Alt+A")
        _act(view_menu, "view.new_tab", "New Tab...", self.new_tab, shortcut="Alt+T")
        view_menu.addSeparator()
        _act(view_menu, "view.theme", "Toggle Dark / Daylight Theme", self.toggle_theme)
        _act(view_menu, "view.health", "Protocol Health Details", self.toggle_health_footer, checkable=True)

        # Tools
        tools_menu = mb.addMenu("&Tools")
        _act(tools_menu, "tools.feed", "RomRaider Live Feed...", self.open_live_feed_dialog, checkable=True)
        _act(tools_menu, "tools.events", "Recorded Events...", self.open_events_dialog)
        tools_menu.addSeparator()
        _act(tools_menu, "tools.protocol", "Protocol & Schema Info...", self.open_protocol_info_dialog)

    def _mount_menu_contribution(self, contrib: MenuContribution) -> None:
        menu = self.menuBar().addMenu(contrib.title)
        self._extension_menus.append(menu)
        for item in contrib.items:
            if item.separator_before:
                menu.addSeparator()
            action = QAction(item.label, self)
            if item.shortcut:
                action.setShortcut(QKeySequence(item.shortcut))
            action.setCheckable(item.checkable)
            action.setProperty("action_id", item.action_id or item.item_id)
            if item.handler is not None:
                action.triggered.connect(lambda _checked=False, fn=item.handler: fn())
            menu.addAction(action)
            self._menu_actions[item.action_id or item.item_id] = action

    def register_menu_contribution(self, contrib: MenuContribution) -> None:
        """Register and immediately mount an extension menu contribution."""
        self.menu_registry.register(contrib)
        self._build_menubar()

    def _install_shortcuts(self) -> None:
        def _bind(seq: str, fn: Callable[[], None]) -> None:
            sc = QShortcut(QKeySequence(seq), self)
            sc.setContext(Qt.ShortcutContext.WindowShortcut)
            sc.activated.connect(fn)

        _bind("M", self._shortcut_mark)
        _bind("Space", self._shortcut_space)
        _bind("I", self._shortcut_loop_in)
        _bind("O", self._shortcut_loop_out)

    def _focus_in_text_input(self) -> bool:
        focus = QApplication.focusWidget()
        return isinstance(focus, (QInputDialog,)) or (
            focus is not None and focus.inherits("QLineEdit") or (focus is not None and focus.inherits("QTextEdit"))
        )

    def _shortcut_mark(self) -> None:
        if not self._focus_in_text_input():
            self.mark_now()

    def _shortcut_space(self) -> None:
        if not self._focus_in_text_input() and self.controller.player is not None:
            self.controller.toggle_play()

    def _shortcut_loop_in(self) -> None:
        if not self._focus_in_text_input() and self.controller.player is not None:
            self.controller.toggle_loop_in()

    def _shortcut_loop_out(self) -> None:
        if not self._focus_in_text_input() and self.controller.player is not None:
            self.controller.toggle_loop_out()

    def add_topbar_extension_widget(self, widget: QWidget) -> None:
        """Insert an extension status widget into the top bar before the right-hand spacer."""
        self._top_bar_layout.insertWidget(self._topbar_ext_anchor_index, widget)
        self._topbar_ext_anchor_index += 1

    def register_theme_listener(self, callback: Callable[[ThemeTokens], None]) -> None:
        if callback not in self._theme_listeners:
            self._theme_listeners.append(callback)
        callback(self._theme)

    def register_shutdown_listener(self, callback: Callable[[], None]) -> None:
        if callback not in self._shutdown_listeners:
            self._shutdown_listeners.append(callback)

    def rebuild_menubar(self) -> None:
        """Rebuild the menu bar after an extension registers menu contributions."""
        self._build_menubar()

    def add_widget_spec(
        self, spec: WidgetSpec, *, notice: str | None = None
    ) -> WidgetSpec:
        """Add ``spec`` to the active tab (creating one if empty) and return the placed spec."""
        active = self._workspace.active_tab
        if active is None:
            tid = f"tab-{uuid.uuid4().hex[:8]}"
            active = TabSpec(id=tid, name="Tuning", widgets=())
            ws = Workspace(
                version=self._workspace.version,
                tabs=(active,),
                active_tab_id=tid,
                virtuals=self._workspace.virtuals,
                colors=dict(self._workspace.colors),
                color_mode=self._workspace.color_mode,
            )
            self.commit_workspace(ws)
            active = self._workspace.active_tab
            assert active is not None
        placed = spec
        if any(w.rect.overlaps(spec.rect) for w in active.widgets):
            rect = find_free_rect(active.widgets, spec.w, spec.h)
            placed = spec.with_rect(rect)
        self._replace_active_tab_widgets((*active.widgets, placed))
        if notice:
            self.toasts.push(notice)
        return placed

    def focus_widget(self, widget_id: str) -> bool:
        """Switch to the tab containing ``widget_id`` and select it on the grid."""
        for tab in self._workspace.tabs:
            if any(w.id == widget_id for w in tab.widgets):
                if self._workspace.active_tab_id != tab.id:
                    self.select_tab(tab.id)
                self.workspace_area.canvas.select_widget(widget_id)
                return True
        return False

    def apply_theme_name(self, name: str) -> None:
        app = QApplication.instance()
        target = app if app is not None else self
        self._theme = apply_theme(target, name)
        self.channel_dock.set_theme(self._theme)
        self.workspace_area.set_theme(self._theme)
        self.replay_bar.set_theme(self._theme)
        self.footer.set_theme(self._theme)
        self._refresh_top_icons()
        for listener in tuple(self._theme_listeners):
            listener(self._theme)

    def _apply_ui_rate(self, rate_hz: int) -> None:
        interval = max(16, round(1000 / max(1, int(rate_hz))))
        self._paint_timer.setInterval(interval)

    def _set_btn_prop(self, widget: QWidget, prop: str, value: str) -> None:
        if widget.property(prop) != value:
            widget.setProperty(prop, value)
            widget.style().unpolish(widget)
            widget.style().polish(widget)

    def _refresh_top_icons(self) -> None:
        t = self._theme
        connected = self.controller.source_is_active() and self.controller.player is None
        recording = self.controller.recorder is not None
        in_replay = self.controller.player is not None
        streaming = self.controller.stream_command == "stop" and connected
        conn_active = connected and not self._demo

        self.connect_btn.setIcon(
            render_icon("plug" if connected else "plugOff", t.green if conn_active else t.soft, 14)
        )
        self._set_btn_prop(self.connect_btn, "state", "conn" if conn_active else "")

        self.stream_btn.setIcon(
            render_icon("streamStop" if streaming else "streamPlay", t.cyan if streaming else t.soft, 14)
        )
        self._set_btn_prop(self.stream_btn, "state", "stream" if streaming else "")

        self.rec_btn.setIcon(render_icon("rec", t.red if recording else t.soft, 14))
        self._set_btn_prop(self.rec_btn, "state", "rec" if recording else "")

        self.mark_btn.setIcon(render_icon("mark", t.amber if recording else t.muted, 14))

        self.replay_btn.setIcon(render_icon("replay", t.amber if in_replay else t.soft, 14))
        self._set_btn_prop(self.replay_btn, "state", "replay" if in_replay else "")

        self.settings_btn.setIcon(render_icon("gear", t.soft, 14))

        ch_open = self.dock_host.is_dock_visible("channels")
        self.channels_btn.setIcon(render_icon("channels", t.cyan if ch_open else t.soft, 13))
        self._set_btn_prop(self.channels_btn, "active", "true" if ch_open else "false")

        self.clock_icon_label.setPixmap(render_pixmap("clock", t.soft, 13))
        self.brand_label.setStyleSheet(
            f"color: {t.muted}; font-family: {MONO_CSS}; font-size: 11px;"
        )
        self.trc_badge.setStyleSheet(
            f"color: {t.amber}; font-family: {MONO_CSS}; font-size: 11px; font-weight: 700;"
        )
        self.clock_title_label.setStyleSheet(
            f"color: {t.soft}; font-family: {MONO_CSS}; font-size: 11px;"
        )
        self.clock_label.setStyleSheet(
            f"color: {t.text}; font-family: {MONO_CSS}; font-size: 11px; font-weight: 700;"
        )
        for div in self._dividers:
            div.setStyleSheet(f"background-color: {t.line}; border: none;")

    def _start_initial_source(self) -> None:
        if self.plan.replay is not None:
            self.controller.start_replay(self.plan.replay, self._can_id)
        elif self._demo:
            self.controller.start_demo(self._can_id)
        elif not self.plan.no_auto_connect:
            self.controller.start_pcan(self._channel, self._can_id, listen_only=not self._ack)
        if self.plan.record is not None:
            self.controller.start_recording(self.plan.record)

    def _pump_tick(self) -> None:
        if self.closed:
            return
        result = self.controller.pump_step(PumpBudget())
        for notice in result.notices:
            self.toasts.push(notice.detail)
        if result.more_work and not self.closed:
            QTimer.singleShot(0, self._pump_tick)

    def _paint_tick(self) -> None:
        if self.closed:
            return
        now = self.controller.clock.monotonic()
        view = self.controller.snapshot(now)
        self._sync_chrome(view, now)
        self._paint_active_widgets()
        if self._active_feed_dialog is not None and self._active_feed_dialog.isVisible():
            self._active_feed_dialog.refresh()

    def _sync_chrome(self, view: ViewSnapshot, now: float) -> None:
        t = self._theme
        in_replay = self.controller.player is not None
        recording = self.controller.recorder is not None
        connected = view.source_active and not in_replay

        self.connect_btn.setEnabled(not in_replay and not self._demo)
        self.stream_btn.setEnabled(not in_replay and connected and self._ack)
        self.rec_btn.setEnabled(not in_replay)
        self.mark_btn.setEnabled(recording and not in_replay)

        if in_replay:
            src_label, dot_color, text_color = "REPLAY", t.amber, t.amber
        elif self._demo and connected:
            src_label, dot_color, text_color = "DEMO", t.green, t.text
        elif not connected:
            src_label, dot_color, text_color = "DISCONNECTED", t.red, t.red
        elif self._ack:
            src_label, dot_color, text_color = "CONNECTED", t.green, t.text
        else:
            src_label, dot_color, text_color = "LISTEN-ONLY", t.amber, t.text

        self.source_badge.setText(
            f'<span style="color:{dot_color};font-size:11px;">\u25cf</span> '
            f'<span style="color:{text_color};font-family:{MONO_CSS};font-size:11px;font-weight:600;">'
            f'{src_label}</span>'
        )

        sel_map = self.controller.model.selected_map
        map_val = str(sel_map) if sel_map is not None else "--"
        self.map_badge.setText(
            f'<span style="color:{t.muted};font-family:{MONO_CSS};font-size:11px;">MAP</span> '
            f'<b style="color:{t.text};font-family:{MONO_CSS};font-size:11px;">{map_val}</b>'
        )

        mismatch = view.status.label == "SCHEMA MISMATCH"
        self.schema_warn_badge.setVisible(mismatch)
        if mismatch:
            self.schema_warn_badge.setText(
                f'<span style="color:{t.red};font-family:{MONO_CSS};font-size:11px;font-weight:700;">'
                f'SCHEMA MISMATCH</span>'
            )

        show_trc = recording and self.controller.settings.record_trc
        self.trc_badge.setVisible(show_trc)

        if in_replay:
            player = self.controller.player
            sec = max(0, int(player.position))
            self.clock_title_label.setText("SESSION")
            self.clock_label.setText(f"{sec // 60:02d}:{sec % 60:02d}")
            self.replay_bar.show()
            self.replay_bar.sync(
                filename=player.timeline.path.name,
                position=player.position,
                duration=player.duration,
                playing=player.playing,
                loop=player.loop,
                loop_in=player.loop_in,
                loop_out=player.loop_out,
                speed=player.speed,
                events=self.controller.events(),
                note=self.controller.replay_note,
            )
        else:
            self.replay_bar.hide()
            if self._session_started_mono is None:
                self._session_started_mono = now
            sec = max(0, int(now - self._session_started_mono))
            self.clock_title_label.setText("REC TIME" if recording else "SESSION")
            self.clock_label.setText(f"{sec // 60:02d}:{sec % 60:02d}")

        self.channel_dock.set_active_page(self.controller.model.page_configuration_id)
        page_label = self.controller.model.page_configuration_label or "DEFAULT"
        source_short = "Trace" if in_replay else ("Demo" if self._demo else self._channel)
        decoder = getattr(self.controller.model, "decoder", None)
        profile_id = getattr(decoder, "profile_id", None)
        profile_crc = getattr(decoder, "profile_crc16", None)
        self.footer.update_from_snapshot(
            view,
            record_status=self.controller.record_status,
            raw_record_status=self.controller.raw_record_status,
            control_status=self.controller.control_status,
            feed_status=self.controller.feed_status,
            source_short=source_short,
            can_id=self._can_id,
            ui_rate=self.controller.settings.ui_rate,
            page_label=page_label,
            profile_id=profile_id,
            profile_crc=profile_crc,
            in_replay=in_replay,
            demo=self._demo,
        )
        self._refresh_top_icons()
        self._sync_menu_states()

    def _sync_menu_states(self) -> None:
        in_replay = self.controller.player is not None
        recording = self.controller.recorder is not None
        a = self._menu_actions
        if "file.export_loop" in a:
            a["file.export_loop"].setEnabled(in_replay)
        if "conn.ack" in a:
            a["conn.ack"].setChecked(self._ack)
        if "conn.demo" in a:
            a["conn.demo"].setChecked(self._demo)
        if "conn.auto" in a:
            a["conn.auto"].setChecked(bool(self.controller.model.telemetry_autostart_enabled))
        if "rec.mark" in a:
            a["rec.mark"].setEnabled(recording and not in_replay)
        if "rec.trc" in a:
            a["rec.trc"].setChecked(self.controller.settings.record_trc)
        if "rec.play" in a:
            a["rec.play"].setEnabled(in_replay)
        if "rec.loop" in a:
            a["rec.loop"].setEnabled(in_replay)
            a["rec.loop"].setChecked(bool(in_replay and self.controller.player.loop))
        if "rec.in" in a:
            a["rec.in"].setEnabled(in_replay)
        if "rec.out" in a:
            a["rec.out"].setEnabled(in_replay)
        if "ch.catalog" in a:
            a["ch.catalog"].setChecked(self.dock_host.is_dock_visible("channels"))
        if "view.health" in a:
            a["view.health"].setChecked(self.footer.expanded)
        if "tools.feed" in a:
            a["tools.feed"].setChecked(self.controller.feed_settings.enabled)

    def _paint_active_widgets(self) -> None:
        colors = (
            assign_workspace_colors(
                self._workspace.tabs,
                self.controller.catalog,
                color_mode=self._workspace.color_mode,
                overrides=self._workspace.colors,
            ).effective
            if self.controller.catalog is not None
            else {}
        )
        ctx = WidgetRenderContext(
            controller=self.controller,
            catalog=self.controller.catalog,
            theme=self._theme,
            colors=colors,
            active_page_id=self.controller.model.page_configuration_id,
            replay_active=self.controller.player is not None,
        )
        self.workspace_area.canvas.refresh_all(ctx)

    def _sync_workspace_ui(self) -> None:
        self.workspace_area.sync_workspace(self._workspace)
        self.channel_dock.set_catalog(
            self.controller.catalog,
            active_page_id=self.controller.model.page_configuration_id,
        )

    def commit_workspace(self, workspace: Workspace, *, notice: str | None = None) -> None:
        self._workspace = workspace
        self.controller.store_settings(workspace=workspace)
        self._sync_workspace_ui()
        if notice:
            self.toasts.push(notice)

    # --- Source, recording & replay actions ---

    def toggle_connect(self) -> None:
        if self.controller.player is not None or self._demo:
            return
        if self.controller.source_is_active():
            self.controller.stop_source()
        else:
            self.controller.start_pcan(self._channel, self._can_id, listen_only=not self._ack)

    def toggle_stream(self) -> None:
        self.controller.toggle_stream()

    def toggle_ack(self) -> None:
        self._ack = not self._ack
        if self.controller.source_is_active() and not self._demo and self.controller.player is None:
            self.controller.start_pcan(self._channel, self._can_id, listen_only=not self._ack)

    def toggle_demo(self) -> None:
        self._demo = not self._demo
        if self._demo:
            self.controller.start_demo(self._can_id)
        else:
            self.controller.stop_source()

    def toggle_record_trc(self) -> None:
        self.controller.toggle_record_trc()

    def toggle_record(self) -> None:
        if self.controller.player is not None:
            return
        if self.controller.recorder is not None:
            self.controller.stop_recording()
            return
        default_file = f"{default_recording_name(self.controller.clock)}.mlg"
        chosen, _ = QFileDialog.getSaveFileName(
            self,
            "Start MLVLG Recording",
            default_file,
            "MegaLogViewer (*.mlg)",
        )
        if not chosen:
            return
        path = Path(chosen)
        if path.suffix.lower() != ".mlg":
            path = path.with_suffix(".mlg")
        self.controller.start_recording(path, force=True)

    def mark_now(self) -> None:
        marker = self.controller.mark_now()
        if marker is not None:
            self.toasts.push(f"{marker.label} set · {format_replay_time(marker.time)}")

    def toggle_replay_mode(self) -> None:
        if self.controller.player is not None:
            self.controller.stop_source()
            if self._demo:
                self.controller.start_demo(self._can_id)
            return
        self.open_replay_file_dialog()

    def open_replay_file_dialog(self) -> None:
        chosen, _ = QFileDialog.getOpenFileName(
            self,
            "Open Recording for Replay",
            "",
            "Recordings (*.mlg *.trc *.log);;All files (*)",
        )
        if chosen:
            self.controller.start_replay(Path(chosen), self._can_id)

    def _on_replay_speed_changed(self, speed: float) -> None:
        if self.controller.player is not None:
            self.controller.player.set_speed(speed, self.controller.clock.monotonic())

    def _on_replay_seek(self, target: float) -> None:
        self.controller.replay_seek(target)

    # --- Workspace tab & widget actions ---

    def select_tab(self, tab_id: str) -> None:
        if any(tab.id == tab_id for tab in self._workspace.tabs):
            ws = Workspace(
                version=self._workspace.version,
                tabs=self._workspace.tabs,
                active_tab_id=tab_id,
                virtuals=self._workspace.virtuals,
                colors=dict(self._workspace.colors),
                color_mode=self._workspace.color_mode,
            )
            self.commit_workspace(ws)

    def new_tab(self) -> None:
        name, ok = QInputDialog.getText(self, "New Tab", "Tab name:", text=f"Tab {len(self._workspace.tabs) + 1}")
        if not ok or not name.strip():
            return
        tid = f"tab-{uuid.uuid4().hex[:8]}"
        new_t = TabSpec(id=tid, name=name.strip(), widgets=())
        ws = Workspace(
            version=self._workspace.version,
            tabs=(*self._workspace.tabs, new_t),
            active_tab_id=tid,
            virtuals=self._workspace.virtuals,
            colors=dict(self._workspace.colors),
            color_mode=self._workspace.color_mode,
        )
        self.commit_workspace(ws, notice=f"Created tab · {new_t.name}")

    def rename_tab(self, tab_id: str) -> None:
        target = next((t for t in self._workspace.tabs if t.id == tab_id), None)
        if target is None:
            return
        name, ok = QInputDialog.getText(self, "Rename Tab", "Tab name:", text=target.name)
        if not ok or not name.strip():
            return
        tabs = tuple(
            TabSpec(id=t.id, name=name.strip(), widgets=t.widgets) if t.id == tab_id else t
            for t in self._workspace.tabs
        )
        ws = Workspace(
            version=self._workspace.version,
            tabs=tabs,
            active_tab_id=self._workspace.active_tab_id,
            virtuals=self._workspace.virtuals,
            colors=dict(self._workspace.colors),
            color_mode=self._workspace.color_mode,
        )
        self.commit_workspace(ws)

    def duplicate_tab(self, tab_id: str) -> None:
        target = next((t for t in self._workspace.tabs if t.id == tab_id), None)
        if target is None:
            return
        new_tid = f"tab-{uuid.uuid4().hex[:8]}"
        cloned_widgets = tuple(
            WidgetSpec(
                id=f"w-{uuid.uuid4().hex[:8]}",
                type=w.type,
                title=w.title,
                ids=w.ids,
                x=w.x,
                y=w.y,
                w=w.w,
                h=w.h,
                options=copy.deepcopy(w.options),
            )
            for w in target.widgets
        )
        cloned = TabSpec(id=new_tid, name=f"{target.name} Copy", widgets=cloned_widgets)
        ws = Workspace(
            version=self._workspace.version,
            tabs=(*self._workspace.tabs, cloned),
            active_tab_id=new_tid,
            virtuals=self._workspace.virtuals,
            colors=dict(self._workspace.colors),
            color_mode=self._workspace.color_mode,
        )
        self.commit_workspace(ws, notice=f"Duplicated tab · {cloned.name}")

    def delete_tab(self, tab_id: str) -> None:
        remaining = tuple(t for t in self._workspace.tabs if t.id != tab_id)
        next_active = (
            remaining[0].id
            if remaining and self._workspace.active_tab_id == tab_id
            else (self._workspace.active_tab_id if remaining else None)
        )
        ws = Workspace(
            version=self._workspace.version,
            tabs=remaining,
            active_tab_id=next_active,
            virtuals=self._workspace.virtuals,
            colors=dict(self._workspace.colors),
            color_mode=self._workspace.color_mode,
        )
        self.commit_workspace(ws)

    def reorder_tab(self, tab_id: str, target_index: int) -> None:
        tabs = list(self._workspace.tabs)
        cur_idx = next((i for i, t in enumerate(tabs) if t.id == tab_id), -1)
        if cur_idx < 0:
            return
        tab = tabs.pop(cur_idx)
        target_index = max(0, min(len(tabs), target_index))
        tabs.insert(target_index, tab)
        ws = Workspace(
            version=self._workspace.version,
            tabs=tuple(tabs),
            active_tab_id=self._workspace.active_tab_id,
            virtuals=self._workspace.virtuals,
            colors=dict(self._workspace.colors),
            color_mode=self._workspace.color_mode,
        )
        self.commit_workspace(ws)

    def _replace_active_tab_widgets(self, widgets: tuple[WidgetSpec, ...]) -> None:
        active = self._workspace.active_tab
        if active is None:
            return
        tabs = tuple(
            TabSpec(id=t.id, name=t.name, widgets=widgets) if t.id == active.id else t
            for t in self._workspace.tabs
        )
        ws = Workspace(
            version=self._workspace.version,
            tabs=tabs,
            active_tab_id=self._workspace.active_tab_id,
            virtuals=self._workspace.virtuals,
            colors=dict(self._workspace.colors),
            color_mode=self._workspace.color_mode,
        )
        self.commit_workspace(ws)

    def _on_grid_layout_committed(self, widgets: tuple) -> None:
        self._replace_active_tab_widgets(tuple(widgets))

    def _on_widget_options_updated(self, widget_id: str, options: dict) -> None:
        active = self._workspace.active_tab
        if active is None:
            return
        updated = tuple(
            WidgetSpec(
                id=w.id,
                type=w.type,
                title=w.title,
                ids=w.ids,
                x=w.x,
                y=w.y,
                w=w.w,
                h=w.h,
                options=copy.deepcopy(options),
            )
            if w.id == widget_id
            else w
            for w in active.widgets
        )
        self._replace_active_tab_widgets(updated)

    def add_channel_widget(self, channel_key: str, *, col: int | None = None, row: int | None = None) -> None:
        active = self._workspace.active_tab
        if active is None:
            tid = f"tab-{uuid.uuid4().hex[:8]}"
            active = TabSpec(id=tid, name="Tab 1", widgets=())
            self._workspace = Workspace(
                version=self._workspace.version,
                tabs=(active,),
                active_tab_id=tid,
                virtuals=self._workspace.virtuals,
                colors=dict(self._workspace.colors),
                color_mode=self._workspace.color_mode,
            )
        spec = self.controller.catalog.get(channel_key) if self.controller.catalog is not None else None
        title = spec.label if spec is not None else channel_key
        w_spec = self.widget_registry.get("instrument")
        dw = w_spec.default_w if w_spec is not None else 12
        dh = w_spec.default_h if w_spec is not None else 5
        cols = self.workspace_area.canvas.cols
        if col is not None and row is not None:
            x = max(0, min(cols - dw, col))
            y = max(0, row)
        else:
            rect = find_free_rect(active.widgets, dw, dh, max_cols=cols)
            x, y = (rect.x, rect.y) if rect is not None else (0, 0)
        widget = WidgetSpec(
            id=f"w-{uuid.uuid4().hex[:8]}",
            type="instrument",
            title=title,
            ids=(channel_key,),
            x=x,
            y=y,
            w=dw,
            h=dh,
            options={"sparkline": True},
        )
        self._replace_active_tab_widgets((*active.widgets, widget))

    def _on_channel_dropped_on_canvas(self, channel_key: str, col: int, row: int) -> None:
        self.add_channel_widget(channel_key, col=col, row=row)

    def _on_channel_dropped_on_widget(self, widget_id: str, channel_key: str, local_pos: QPoint) -> None:
        active = self._workspace.active_tab
        if active is None:
            return
        updated: list[WidgetSpec] = []
        for w in active.widgets:
            if w.id != widget_id:
                updated.append(w)
                continue
            w_type = self.widget_registry.get(w.type)
            if w_type is not None and w_type.max_channels == 1:
                new_ids = (channel_key,)
                spec = self.controller.catalog.get(channel_key) if self.controller.catalog else None
                new_title = spec.label if spec is not None else channel_key
                updated.append(
                    WidgetSpec(
                        id=w.id,
                        type=w.type,
                        title=new_title,
                        ids=new_ids,
                        x=w.x,
                        y=w.y,
                        w=w.w,
                        h=w.h,
                        options=copy.deepcopy(w.options),
                    )
                )
            else:
                new_ids = w.ids if channel_key in w.ids else (*w.ids, channel_key)
                opts = copy.deepcopy(w.options)
                card = self.workspace_area.canvas.card(widget_id)
                if card is not None and hasattr(card, "handle_channel_drop_options"):
                    opts = card.handle_channel_drop_options(opts, channel_key, local_pos)
                updated.append(
                    WidgetSpec(
                        id=w.id,
                        type=w.type,
                        title=w.title,
                        ids=new_ids,
                        x=w.x,
                        y=w.y,
                        w=w.w,
                        h=w.h,
                        options=opts,
                    )
                )
        self._replace_active_tab_widgets(tuple(updated))

    def duplicate_widget(self, widget_id: str) -> None:
        active = self._workspace.active_tab
        if active is None:
            return
        source = next((w for w in active.widgets if w.id == widget_id), None)
        if source is None:
            return
        rect = find_free_rect(
            active.widgets, source.w, source.h, max_cols=self.workspace_area.canvas.cols
        )
        if rect is None:
            return
        cloned = WidgetSpec(
            id=f"w-{uuid.uuid4().hex[:8]}",
            type=source.type,
            title=source.title,
            ids=source.ids,
            x=rect.x,
            y=rect.y,
            w=source.w,
            h=source.h,
            options=copy.deepcopy(source.options),
        )
        self._replace_active_tab_widgets((*active.widgets, cloned))

    def remove_widget(self, widget_id: str) -> None:
        active = self._workspace.active_tab
        if active is None:
            return
        self._replace_active_tab_widgets(tuple(w for w in active.widgets if w.id != widget_id))

    def restore_default_workspace(self) -> None:
        self.commit_workspace(
            dashboard_presets.default_workspace(),
            notice="Restored VQ HR Standard preset",
        )

    # --- Docks, theme & dialogs ---

    def toggle_channel_catalog(self) -> None:
        self.dock_host.toggle_dock("channels")
        self._refresh_top_icons()
        self._sync_menu_states()

    def _on_dock_width_changed(self, _dock_id: str, _width: int) -> None:
        self.controller.store_settings(dock_widths=self.dock_host.dock_widths())

    def toggle_theme(self) -> None:
        name, _ = self.controller.toggle_theme()
        self.apply_theme_name(name)

    def toggle_health_footer(self) -> None:
        self.footer.set_expanded(not self.footer.expanded)
        self._sync_menu_states()

    def open_settings_dialog(self) -> None:
        dlg = SettingsDialog(
            theme=self.controller.settings.theme,
            ui_rate=self.controller.settings.ui_rate,
            channel=self._channel,
            can_id=self._can_id,
            ack=self._ack,
            demo=self._demo,
            autostart=bool(self.controller.model.telemetry_autostart_enabled),
            record_trc=self.controller.settings.record_trc,
            on_preview_theme=self.apply_theme_name,
            parent=self,
        )
        if dlg.exec() != dlg.DialogCode.Accepted or dlg.result_value is None:
            return
        res = dlg.result_value
        prev_demo = self._demo
        prev_conn = (self._channel, self._can_id, self._ack)
        self._channel = res.channel
        self._can_id = res.can_id
        self._ack = res.ack
        self._demo = res.demo

        # Persist ONLY display / recording preferences (never CAN flags).
        self.controller.store_settings(
            theme=res.theme,
            ui_rate=res.ui_rate,
            record_trc=res.record_trc,
        )
        self.apply_theme_name(res.theme)
        self._apply_ui_rate(res.ui_rate)

        if self._demo != prev_demo:
            if self._demo:
                self.controller.start_demo(self._can_id)
            else:
                self.controller.stop_source()
        elif (
            (self._channel, self._can_id, self._ack) != prev_conn
            and self.controller.source_is_active()
            and not self._demo
            and self.controller.player is None
        ):
            self.controller.start_pcan(self._channel, self._can_id, listen_only=not self._ack)
        if res.autostart != bool(self.controller.model.telemetry_autostart_enabled):
            self.controller.toggle_autostart()
        self.toasts.push(
            f"Settings updated · {res.theme.title()} · {res.channel} (0x{res.can_id:03X}) · {res.ui_rate} Hz"
        )

    def open_dynamic_page_dialog(self) -> None:
        dlg = DynamicPageDialog(self.controller, parent=self)
        dlg.exec()
        self.channel_dock.set_active_page(self.controller.model.page_configuration_id)

    def open_live_feed_dialog(self) -> None:
        dlg = LiveFeedDialog(self.controller, parent=self)
        self._active_feed_dialog = dlg
        dlg.exec()
        self._active_feed_dialog = None

    def open_protocol_info_dialog(self) -> None:
        dlg = ProtocolInfoDialog(
            self.controller,
            channel=self._channel,
            ack=self._ack,
            on_open_settings=self.open_settings_dialog,
            parent=self,
        )
        dlg.exec()

    def open_events_dialog(self) -> None:
        dlg = EventsDialog(
            self.controller,
            on_seek=self._on_replay_seek,
            on_events_changed=lambda: self._paint_tick(),
            parent=self,
        )
        dlg.exec()

    def open_export_loop_dialog(self) -> None:
        if self.controller.player is None:
            return
        dlg = ExportLoopDialog(self.controller, parent=self)
        if dlg.exec() == dlg.DialogCode.Accepted and dlg.exported_path is not None:
            self.toasts.push(f"Exporting loop · {dlg.exported_path.name}")

    def open_presets_dialog(self) -> None:
        dlg = PresetsDialog(
            current_workspace=self._workspace,
            user_presets=self.controller.settings.presets,
            widget_registry=self.widget_registry,
            on_load_workspace=lambda ws, name: self.commit_workspace(ws, notice=f"Loaded preset · {name}"),
            on_presets_changed=lambda presets: self.controller.store_settings(presets=presets),
            parent=self,
        )
        dlg.exec()

    def open_widget_editor(self, widget_id: str | None) -> None:
        active = self._workspace.active_tab
        target = (
            next((w for w in active.widgets if w.id == widget_id), None)
            if active is not None and widget_id is not None
            else None
        )
        if self._widget_editor_opener is not None:
            self._widget_editor_opener(target)
            return
        if self.controller.catalog is None:
            return
        colors = assign_workspace_colors(
            self._workspace.tabs,
            self.controller.catalog,
            color_mode=self._workspace.color_mode,
            overrides=self._workspace.colors,
        ).effective
        dlg = WidgetEditorDialog(
            widget=target,
            catalog=self.controller.catalog,
            widget_registry=self.widget_registry,
            colors=colors,
            theme=self._theme,
            parent=self,
        )
        if dlg.exec() != dlg.DialogCode.Accepted or dlg.result_spec is None:
            return
        spec = dlg.result_spec
        if active is None:
            tid = f"tab-{uuid.uuid4().hex[:8]}"
            active = TabSpec(id=tid, name="Tab 1", widgets=())
            self._workspace = Workspace(
                version=self._workspace.version,
                tabs=(active,),
                active_tab_id=tid,
                virtuals=self._workspace.virtuals,
                colors=dict(self._workspace.colors),
                color_mode=self._workspace.color_mode,
            )
        if target is None:
            rect = find_free_rect(
                active.widgets, spec.w, spec.h, max_cols=self.workspace_area.canvas.cols
            )
            if rect is not None:
                spec = spec.with_rect(rect)
            self._replace_active_tab_widgets((*active.widgets, spec))
        else:
            updated = tuple(spec if w.id == target.id else w for w in active.widgets)
            self._replace_active_tab_widgets(updated)

    def open_virtuals_dialog(self) -> None:
        if self._virtuals_dialog_opener is not None:
            self._virtuals_dialog_opener()
            return
        decoder = getattr(self.controller.model, "decoder", None)
        profile_doc = getattr(decoder, "profile", None)
        if profile_doc is None:
            return
        base_catalog = ChannelCatalog.from_profile(profile_doc)
        dlg = VirtualsDialog(
            controller=self.controller,
            base_catalog=base_catalog,
            virtuals=self._workspace.virtuals,
            parent=self,
        )
        if dlg.exec() != dlg.DialogCode.Accepted or dlg.result_virtuals is None:
            return
        ws = Workspace(
            version=self._workspace.version,
            tabs=self._workspace.tabs,
            active_tab_id=self._workspace.active_tab_id,
            virtuals=dlg.result_virtuals,
            colors=dict(self._workspace.colors),
            color_mode=self._workspace.color_mode,
        )
        self.commit_workspace(ws, notice=f"Updated virtual parameters ({len(dlg.result_virtuals)})")

    def open_colors_dialog(self) -> None:
        if self._colors_dialog_opener is not None:
            self._colors_dialog_opener()
            return
        if self.controller.catalog is None:
            return
        dlg = ColorsDialog(
            workspace=self._workspace,
            catalog=self.controller.catalog,
            theme=self._theme,
            parent=self,
        )
        if dlg.exec() != dlg.DialogCode.Accepted:
            return
        ws = Workspace(
            version=self._workspace.version,
            tabs=self._workspace.tabs,
            active_tab_id=self._workspace.active_tab_id,
            virtuals=self._workspace.virtuals,
            colors=dict(dlg.overrides),
            color_mode=dlg.color_mode,
        )
        self.commit_workspace(ws, notice="Updated channel colors")

    def open_channel_color_picker(self, channel_key: str) -> None:
        if self.controller.catalog is None:
            return
        assignment = assign_workspace_colors(
            self._workspace.tabs,
            self.controller.catalog,
            color_mode=self._workspace.color_mode,
            overrides=self._workspace.colors,
        )
        dlg = ColorPickerDialog(
            channel_label=self.controller.catalog.label_for(channel_key),
            current_override=self._workspace.colors.get(channel_key),
            auto_spec=assignment.auto.get(channel_key, "neutral"),
            theme=self._theme,
            parent=self,
        )
        if dlg.exec() != dlg.DialogCode.Accepted:
            return
        updated_colors = dict(self._workspace.colors)
        if dlg.reset_to_auto:
            updated_colors.pop(channel_key, None)
        elif dlg.chosen_override is not None:
            updated_colors[channel_key] = dlg.chosen_override
        ws = Workspace(
            version=self._workspace.version,
            tabs=self._workspace.tabs,
            active_tab_id=self._workspace.active_tab_id,
            virtuals=self._workspace.virtuals,
            colors=updated_colors,
            color_mode=self._workspace.color_mode,
        )
        self.commit_workspace(ws)

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        self.toasts.reposition()

    def completed_groups(self) -> int:
        return self.controller.completed_groups()

    def shutdown(self) -> None:
        if self.closed:
            return
        self.closed = True
        self._pump_timer.stop()
        self._paint_timer.stop()
        for listener in tuple(self._shutdown_listeners):
            listener()
        self.controller.request_close()
        self.controller.drain_until_idle(timeout=2.0)

    def closeEvent(self, event) -> None:
        self.shutdown()
        super().closeEvent(event)
