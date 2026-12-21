"""Main PySide6 workbench window: menu bar, icon top bar, docks, grid, replay bar, and footer."""

from __future__ import annotations

import base64
import copy
import html
import json
from pathlib import Path
import shutil
import sys
import threading
import time
from typing import Any, Callable, Mapping
import uuid

from PySide6.QtCore import QByteArray, QEvent, QObject, QPoint, QSize, Qt, QTimer, Signal
from PySide6.QtGui import QAction, QKeySequence, QShortcut
from PySide6.QtWidgets import (
    QApplication,
    QDialog,
    QFileDialog,
    QFrame,
    QHBoxLayout,
    QInputDialog,
    QLabel,
    QMainWindow,
    QMenu,
    QMessageBox,
    QPushButton,
    QSizePolicy,
    QToolBar,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from nulz import PLUGIN_DIR_NAME, PRODUCT_NAME, __version__
from nulz import presets as dashboard_presets
from nulz import settings as dashboard_settings
from nulz.audio import AudioCuePlayer
from nulz.channels import ChannelCatalog, assign_workspace_colors
from nulz.cli import LaunchDashboard
from nulz.controller import (
    DashboardController,
    PumpBudget,
    ViewSnapshot,
    default_recording_name,
    format_replay_time,
)
from nulz.extensions import (
    DockRegistry,
    MenuContribution,
    MenuRegistry,
    WidgetRegistry,
    default_dock_registry,
    default_widget_registry,
)
from nulz.qt_ui.chrome import FpsOverlay, ProtocolFooter, ToastStack
from nulz.qt_ui.dialogs import (
    ColorPickerDialog,
    ColorsDialog,
    DtcManagerDialog,
    EcuToolsDialog,
    EventsDialog,
    ExportLoopDialog,
    PresetsDialog,
    ProtocolInfoDialog,
    SettingsDialog,
    UpdateDialog,
    VirtualsDialog,
    WidgetEditorDialog,
)
from nulz.qt_ui.docks import ChannelCatalogDock, DockHost
from nulz.qt_ui.card_base import (
    QUICK_CLOSE_WIDGET_TYPES,
    WidgetCardBase,
)
from nulz.qt_ui.grid import (
    WidgetFactoryRegistry,
    WidgetRenderContext,
    WorkspaceArea,
    WorkspaceTabBar,
)
from nulz.qt_ui.icons import render_app_icon, render_icon, render_pixmap
from nulz.qt_ui.menubar import (
    build_menubar as _build_window_menubar,
    mount_menu_contribution as _mount_window_menu_contribution,
    sync_menu_states as _sync_window_menu_states,
)
from nulz.qt_ui.notifications import DesktopNotifier
from nulz.qt_ui.replay_bar import ReplayTransportBar
from nulz.qt_ui.theme import (
    DARK_THEME,
    MONO_CSS,
    ThemeTokens,
    apply_theme,
    current_ui_scale,
    ensure_fusion_style,
    scaled_px,
    theme_tokens,
)
from nulz.qt_ui.widgets import register_telemetry_widgets
from nulz.updater import (
    InstallSafetyState,
    UpdateCheckResult,
    UpdateClient,
    check_install_safety,
    should_run_background_check,
    versions_equal,
)
from nulz.workspace import (
    SessionPreset,
    TabSpec,
    WidgetSpec,
    Workspace,
    find_free_rect,
)


def _workspace_content_snapshot(workspace: Workspace) -> dict[str, object]:
    """Return a canonical content dict of ``workspace`` ignoring active tab selection."""
    doc = workspace.to_dict()
    doc.pop("active", None)
    doc.pop("active_tab_id", None)
    return doc


PERIODIC_UPDATE_CHECK_INTERVAL_MS = 30 * 60 * 1000
UPDATE_TOAST_KEY = "app.update"


class _BackgroundUpdateBridge(QObject):
    update_found = Signal(object)
    check_finished = Signal(object)


class DashboardMainWindow(QMainWindow):
    """Main PySide6 workbench window with full extension registries for widgets, docks, and menus."""

    def __init__(
        self,
        plan: LaunchDashboard,
        *,
        controller: DashboardController | None = None,
        plugin_host=None,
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
        ensure_fusion_style()
        self.plan = plan
        self.closed = False
        self._bitrate: int = int(plan.bitrate)
        self._ack = not plan.listen_only
        self._demo = plan.demo
        self._channel_display_labels: dict[tuple[str, str], str] = {}
        self._session_started_mono: float | None = None
        self._record_started_mono: float | None = None

        if plan.settings is not None:
            self._plugins_dir = Path(plan.settings).resolve().parent / PLUGIN_DIR_NAME
        else:
            self._plugins_dir = dashboard_settings.default_plugins_dir()
        preloaded_settings = dashboard_settings.load(plan.settings)
        saved_conn = preloaded_settings.connection
        transport_explicit = bool(getattr(plan, "transport_explicit", False))
        channel_explicit = bool(getattr(plan, "channel_explicit", False))
        bitrate_explicit = bool(getattr(plan, "bitrate_explicit", False))
        if not transport_explicit and saved_conn.provider_id:
            self._transport_provider: str = saved_conn.provider_id
        else:
            self._transport_provider = getattr(plan, "transport", "python-can") or "python-can"
        self._transport_interface: str = (
            "can"
            if self._transport_provider == "j2534"
            else ("kline" if self._transport_provider == "serial-kline" else "pcan")
        )
        self._channel: str = (
            plan.channel
            if (channel_explicit or self._transport_provider == "python-can")
            else ""
        )
        same_saved_provider = (
            not saved_conn.provider_id or saved_conn.provider_id == self._transport_provider
        )
        if same_saved_provider:
            if saved_conn.interface:
                self._transport_interface = saved_conn.interface
            if not channel_explicit and saved_conn.channel:
                self._channel = saved_conn.channel
                if saved_conn.channel_label:
                    if self._transport_provider == "j2534":
                        self._set_channel_display_label(
                            self._transport_provider, self._channel, saved_conn.channel_label
                        )
                    self._set_channel_display_label(
                        self._transport_interface, self._channel, saved_conn.channel_label
                    )
            if not bitrate_explicit and saved_conn.bitrate > 0:
                self._bitrate = int(saved_conn.bitrate)
        merged_disabled = tuple(
            dict.fromkeys(
                pid
                for pid in (
                    *preloaded_settings.disabled_plugins,
                    *(
                        str(x).strip().lower()
                        for x in getattr(plan, "disabled_plugins", ())
                        if str(x).strip()
                    ),
                )
                if pid != "core.workbench"
            )
        )
        merged_enabled = tuple(
            dict.fromkeys(
                pid
                for pid in (
                    *getattr(preloaded_settings, "enabled_plugins", ()),
                    *(
                        str(x).strip().lower()
                        for x in getattr(plan, "enabled_plugins", ())
                        if str(x).strip()
                    ),
                )
                if pid and pid not in merged_disabled
            )
        )
        self._enabled_plugins_cache: tuple[str, ...] = merged_enabled
        self._plugin_settings_fallback: dict[str, dict[str, Any]] = {}
        merged_plugin_dirs = tuple(
            dict.fromkeys(
                Path(p).resolve()
                for p in (
                    self._plugins_dir,
                    *(Path(p) for p in preloaded_settings.plugin_dirs),
                    *(Path(p) for p in getattr(plan, "plugin_dirs", ())),
                )
            )
        )
        self._plugin_dirs: tuple[Path, ...] = merged_plugin_dirs

        if controller is None:
            eff_host = plugin_host
            if eff_host is None:
                from nulz.plugins import create_plugin_host

                eff_host = create_plugin_host(
                    include_entry_points=True,
                    plugin_dirs=merged_plugin_dirs,
                    disabled_ids=merged_disabled,
                    enabled_ids=merged_enabled,
                )
            self.controller = DashboardController(
                bitrate=self._bitrate,
                reset_channel=plan.reset_channel,
                replay_speed=plan.replay_speed,
                replay_loop=plan.replay_loop,
                settings_path=plan.settings,
                plugin_host=eff_host,
            )
        else:
            self.controller = controller
        self.plugin_host = self.controller.plugin_host
        self.plugin_host.set_plugin_settings_store(
            self._get_plugin_settings,
            self._set_plugin_settings,
        )
        self.widget_registry = (
            widget_registry if widget_registry is not None else self.plugin_host.widgets
        )
        self.dock_registry = (
            dock_registry if dock_registry is not None else self.plugin_host.docks
        )
        self.menu_registry = (
            menu_registry if menu_registry is not None else self.plugin_host.menus
        )
        self.factory_registry = (
            factory_registry
            if factory_registry is not None
            else register_telemetry_widgets(WidgetFactoryRegistry(self.widget_registry))
        )
        self._widget_editor_opener = widget_editor_opener
        self._virtuals_dialog_opener = virtuals_dialog_opener
        self._colors_dialog_opener = colors_dialog_opener
        self.toolbar_registry = self.plugin_host.toolbar_items
        self.status_pill_registry = self.plugin_host.status_pills
        self.settings_section_registry = self.plugin_host.settings_sections
        self._mounted_plugin_pills: dict[str, QWidget] = {}
        self._mounted_plugin_pill_factories: dict[str, Any] = {}
        self._mounted_plugin_toolbar_items: dict[str, QWidget] = {}
        self._mounted_plugin_toolbar_keys: dict[str, tuple[Any, str, bool]] = {}
        self._mounted_plugin_docks: dict[str, QWidget] = {}
        self._mounted_plugin_dock_factories: dict[str, Any] = {}
        self._mounted_plugin_widget_factories: set[str] = set()
        self._mounted_plugin_widget_factory_refs: dict[str, Any] = {}
        self._last_plugin_menu_sig: tuple | None = None
        self._workspace: Workspace = dashboard_settings.effective_workspace(
            self.controller.settings,
            preset_registry=self.plugin_host.presets,
        )
        self._active_preset_id: str = self.controller.settings.active_preset_id
        self._active_preset_name: str = self.controller.settings.active_preset_name
        matched_preset = self._find_preset_by_id(self._active_preset_id)
        if matched_preset is not None:
            self._active_preset_name = matched_preset.name
            self._saved_workspace: Workspace = matched_preset.workspace
        else:
            self._saved_workspace = self._workspace
        self._saved_workspace_snapshot: dict[str, object] = _workspace_content_snapshot(
            self._saved_workspace
        )
        self._theme: ThemeTokens = theme_tokens(self.controller.settings.theme)
        self._applied_appearance: tuple[str, float] | None = None
        self._menu_actions: dict[str, QAction] = {}
        self._extension_menus: list[QMenu] = []
        self._theme_listeners: list[Callable[[ThemeTokens], None]] = []
        self._chrome_sync_listeners: list[Callable[[ViewSnapshot, ThemeTokens], None]] = []
        self._status_bar_contributors: list[
            Callable[[ViewSnapshot, ThemeTokens], list[tuple[str, str]]]
        ] = []
        self._protocol_info_contributors: list[
            Callable[[], tuple[list[tuple[str, str]], str]]
        ] = []
        self._shutdown_listeners: list[Callable[[], None]] = []
        self._close_guards: list[Callable[[], bool]] = []
        self._menu_state_listeners: list[Callable[[dict[str, QAction]], None]] = []
        self._default_workspace_hooks: list[Callable[[Workspace], Workspace]] = []
        self._last_recording_path: Path | None = plan.replay
        self._cached_colors: dict[str, str] = {}
        self._cached_colors_key: tuple | None = None
        self._last_icon_sig: tuple | None = None
        self._last_src_badge_html: str = ""
        self._last_clock_text: tuple[str, str] = ("", "")
        self._last_dock_refresh_mono: float = 0.0
        self.audio = AudioCuePlayer(
            enabled=bool(self.controller.settings.sound_effects),
            scheme=self.controller.settings.sound_scheme,
            overrides=self.controller.settings.sound_overrides,
        )
        self.notifier = DesktopNotifier(self)
        self._last_audio_connected: bool | None = None
        self._last_audio_streaming: bool | None = None
        self._available_update: UpdateCheckResult | None = None
        self._notified_update_key: tuple[str, str] | None = None
        self._bg_update_in_flight: bool = False
        self._active_update_dialog: UpdateDialog | None = None
        self._update_quit_approved: bool = False
        self._pending_discard_workspace: bool = False
        self._flashing_active: bool = False
        self._update_cancel_event = threading.Event()
        # Unparented QObject so Python refcounting keeps it alive until background thread exits.
        self._update_bridge = _BackgroundUpdateBridge()
        self._update_bridge.update_found.connect(self._on_background_update_found)
        self._update_bridge.check_finished.connect(self._on_background_check_finished)
        self._update_client_factory: Callable[[], UpdateClient] = UpdateClient

        self._refresh_window_title()
        try:
            self.setWindowIcon(render_app_icon())
        except Exception:
            pass
        self.resize(1366, 768)

        self._build_ui()
        self._build_menubar()
        self.plugin_host.load_ui(self)
        self.mount_plugin_ui_contributions()
        self._install_shortcuts()
        self.apply_theme_name(
            self.controller.settings.theme,
            ui_scale=self.controller.settings.ui_scale,
        )
        self._sync_workspace_ui()

        # Nonblocking inbox/replay pump timer (throttled automatically when idle).
        self._pump_timer = QTimer(self)
        self._pump_timer.setInterval(15)
        self._pump_timer.timeout.connect(self._pump_tick)
        self._pump_timer.start()

        # Adaptive UI paint timer: full ui_rate when streaming/playing, 4 Hz when idle.
        self._active_paint_interval_ms = max(
            16, 1000 // max(1, int(self.controller.settings.ui_rate))
        )
        self._last_widget_paint_sig: tuple | None = None
        self._paint_timer = QTimer(self)
        self._paint_timer.timeout.connect(self._paint_tick)
        self._paint_timer.setInterval(self._active_paint_interval_ms)
        self._paint_timer.start()

        self._start_initial_source()

        self._bg_update_timer = QTimer(self)
        self._bg_update_timer.setSingleShot(True)
        self._bg_update_timer.setInterval(2500)
        self._bg_update_timer.timeout.connect(self._maybe_start_background_update_check)

        self._periodic_update_timer = QTimer(self)
        self._periodic_update_timer.setSingleShot(False)
        self._periodic_update_timer.setInterval(PERIODIC_UPDATE_CHECK_INTERVAL_MS)
        self._periodic_update_timer.timeout.connect(self._maybe_start_background_update_check)

        if not self.plan.smoke_test:
            self._bg_update_timer.start()
            self._periodic_update_timer.start()

    @property
    def workspace(self) -> Workspace:
        return self._workspace

    @property
    def theme(self) -> ThemeTokens:
        return self._theme

    def _set_channel_display_label(self, interface: str, channel: str, label: str) -> None:
        iface = (interface or "").strip().lower()
        ch = (channel or "").strip()
        lbl = (label or "").strip()
        if iface and ch and lbl:
            self._channel_display_labels[(iface, ch)] = lbl

    def _cached_channel_display_label(self) -> str:
        ch = (self._channel or "").strip()
        if not ch:
            return ""
        pid = (self._transport_provider or "").strip().lower()
        iface = (self._transport_interface or "").strip().lower()
        if pid == "j2534":
            return (
                self._channel_display_labels.get((pid, ch))
                or self._channel_display_labels.get((iface, ch))
                or ""
            )
        if iface == "gs_usb":
            return self._channel_display_labels.get((iface, ch)) or ""
        return ""

    def _format_channel_display(self) -> str:
        ch = (self._channel or "").strip()
        if not ch:
            return ch
        pid = (self._transport_provider or "").strip().lower()
        iface = (self._transport_interface or "").strip().lower()
        if pid == "j2534":
            cached = self._cached_channel_display_label()
            if cached:
                return cached
            if ch.lower().endswith(".dll"):
                return ch.replace("\\", "/").rsplit("/", 1)[-1]
            return ch
        if iface != "gs_usb":
            return ch
        key = (iface, ch)
        cached = self._channel_display_labels.get(key)
        if cached is not None:
            return cached
        if self._demo or self.plan.smoke_test:
            return ch
        from nulz.transport.python_can import resolve_channel_display_name

        resolved = resolve_channel_display_name(iface, ch)
        self._channel_display_labels[key] = resolved
        return resolved

    def _make_vdivider(self) -> QFrame:
        div = QFrame(self)
        div.setFrameShape(QFrame.Shape.VLine)
        div.setFixedSize(1, 15)
        self._dividers.append(div)
        return div

    def _init_shared_actions(self) -> None:
        """Create window-owned QActions shared between QMenuBar and the main QToolBar."""
        def _mk(
            text: str,
            icon_text: str,
            tooltip: str,
            slot: Callable[[], None],
            *,
            shortcut: str | None = None,
            checkable: bool = False,
        ) -> QAction:
            act = QAction(text, self)
            act.setIconText(icon_text)
            act.setToolTip(tooltip)
            act.setCheckable(checkable)
            if shortcut:
                act.setShortcut(QKeySequence(shortcut))
            act.triggered.connect(lambda _checked=False: slot())
            return act

        self.act_connect = _mk(
            "Connect",
            "Connect",
            "Connect / Disconnect (F5)",
            self.toggle_connect,
            shortcut="F5",
        )
        self.act_record = _mk(
            "Start Recording",
            "Record",
            "Start / Stop Recording (F9)",
            self.toggle_record,
            shortcut="F9",
        )
        self.act_mark = _mk(
            "Set Manual Marker (M)",
            "Mark",
            "Set Manual Marker (M)",
            self.mark_now,
        )
        self.act_replay = _mk(
            "Toggle Replay Bar",
            "Replay",
            "Show / Hide Replay Bar (Alt+R)",
            self.toggle_replay_mode,
            shortcut="Alt+R",
            checkable=True,
        )
        self.act_flasher = _mk(
            "ECU Flasher...",
            "Flasher",
            "ECU Flasher (Read / Write)...",
            self.open_flash_dialog,
        )
        self.act_settings = _mk(
            "Settings...",
            "Settings",
            "Settings (Ctrl+,)",
            self.open_settings_dialog,
        )

    def _build_ui(self) -> None:
        self._dividers: list[QFrame] = []
        self._topbar_widget_actions: dict[QWidget, QAction] = {}
        self._topbar_widget_owners: dict[QWidget, QToolBar] = {}
        self._plugin_toolbars: dict[str, QToolBar] = {}
        self._replay_bar_open: bool = False
        self._init_shared_actions()

        # Native core QToolBar backed by shared QActions rendered as raised Fusion QToolButtons.
        self.top_bar = QToolBar("Main Toolbar", self)
        self.top_bar.setObjectName("MainToolBar")
        self.top_bar.setMovable(True)
        self.top_bar.setFloatable(True)
        self.top_bar.setIconSize(QSize(14, 14))
        self.top_bar.setContentsMargins(0, 0, 0, 0)
        self.addToolBar(Qt.ToolBarArea.TopToolBarArea, self.top_bar)

        self.connect_btn = self.add_toolbar_action_button(self.top_bar, self.act_connect)
        self.rec_btn = self.add_toolbar_action_button(self.top_bar, self.act_record)
        self.mark_btn = self.add_toolbar_action_button(self.top_bar, self.act_mark)
        self.replay_btn = self.add_toolbar_action_button(self.top_bar, self.act_replay)
        self.top_bar.addSeparator()
        self.flasher_btn = self.add_toolbar_action_button(self.top_bar, self.act_flasher)
        self.settings_btn = self.add_toolbar_action_button(self.top_bar, self.act_settings)

        # Off-toolbar labels kept updated for status queries; live state lives in QStatusBar.
        self.source_badge = QLabel("\u25cf DISCONNECTED", self)
        self.source_badge.setTextFormat(Qt.TextFormat.RichText)
        self.source_badge.hide()

        self.schema_warn_badge = QLabel("SCHEMA MISMATCH", self)
        self.schema_warn_badge.setTextFormat(Qt.TextFormat.RichText)
        self.schema_warn_badge.hide()

        # Recording timer and TRC indicator mounted inside QStatusBar (ProtocolFooter) while recording is active.
        self._clock_group = QWidget(self)
        clock_lay = QHBoxLayout(self._clock_group)
        clock_lay.setContentsMargins(4, 0, 4, 0)
        clock_lay.setSpacing(4)
        self.clock_icon_label = QLabel(self._clock_group)
        self.clock_icon_label.setFixedSize(10, 10)
        clock_lay.addWidget(self.clock_icon_label)
        self.clock_title_label = QLabel("REC", self._clock_group)
        clock_lay.addWidget(self.clock_title_label)
        self.clock_label = QLabel("00:00", self._clock_group)
        clock_lay.addWidget(self.clock_label)
        self.trc_badge = QLabel("TRC", self._clock_group)
        self.trc_badge.hide()
        clock_lay.addWidget(self.trc_badge)
        self._clock_group.hide()

        # Secondary movable toolbar on the same top row for extension status controls.
        self.ext_bar = QToolBar("Extensions", self)
        self.ext_bar.setObjectName("ExtensionsToolBar")
        self.ext_bar.setProperty("plugin_toolbar", "true")
        self.ext_bar.setMovable(True)
        self.ext_bar.setFloatable(True)
        self.ext_bar.setIconSize(QSize(14, 14))
        self.ext_bar.setContentsMargins(0, 0, 0, 0)
        self.addToolBar(Qt.ToolBarArea.TopToolBarArea, self.ext_bar)

        # Off-toolbar ROM model/MCU metadata label (kept hidden; ROM pill and ROM Info cover this).
        self.brand_label = QLabel("", self)
        self.brand_label.hide()
        self._topbar_ext_anchor_action = None
        self.ext_bar.hide()

        self._apply_toolbar_button_style(self.controller.settings.toolbar_button_style)

        # Native bottom QToolBar for Replay transport (toggled by the Replay button or file open).
        self.replay_bar = ReplayTransportBar(self)
        self.addToolBar(Qt.ToolBarArea.BottomToolBarArea, self.replay_bar)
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
        self.replay_bar.cancel_load_clicked.connect(self.controller.cancel_replay_load)

        central = QWidget(self)
        self.setCentralWidget(central)
        main_layout = QVBoxLayout(central)
        main_layout.setContentsMargins(0, 0, 0, 0)
        main_layout.setSpacing(0)

        # Central container inside PySide6-QtAds: workspace tab bar directly above the grid canvas.
        workspace_host = QWidget(self)
        ws_layout = QVBoxLayout(workspace_host)
        ws_layout.setContentsMargins(0, 0, 0, 0)
        ws_layout.setSpacing(0)

        self.tab_bar = WorkspaceTabBar(workspace_host)
        # Keep channels_btn off the tab strip now that PySide6-QtAds provides the side Auto-Hide tab.
        self.channels_btn = QPushButton("Channels", self.tab_bar)
        self.channels_btn.setObjectName("DockToolBtn")
        self.channels_btn.setIconSize(QSize(14, 14))
        self.channels_btn.setFixedHeight(24)
        self.channels_btn.setToolTip("Toggle Channel Catalog (Ctrl+K)")
        self.channels_btn.clicked.connect(self.toggle_channel_catalog)
        self.channels_btn.hide()
        ws_layout.addWidget(self.tab_bar)

        # Center workspace area + extensible PySide6-QtAds DockHost.
        self.workspace_area = WorkspaceArea(
            self.factory_registry, workspace_host, tab_bar=self.tab_bar
        )
        ws_layout.addWidget(self.workspace_area, 1)
        self.workspace_area.load_preset_requested.connect(self.open_presets_dialog)
        self.workspace_area.new_tab_requested.connect(self.new_tab)
        self.workspace_area.add_widget_requested.connect(lambda: self.open_widget_editor(None))
        self.tab_bar.tab_selected.connect(self.select_tab)
        self.tab_bar.tab_reordered.connect(self.reorder_tab)
        self.tab_bar.rename_tab_requested.connect(self.rename_tab)
        self.tab_bar.duplicate_tab_requested.connect(self.duplicate_tab)
        self.tab_bar.delete_tab_requested.connect(lambda tid: self.delete_tab(tid, confirm=True))
        self.tab_bar.add_widget_requested.connect(lambda: self.open_widget_editor(None))

        canvas = self.workspace_area.canvas
        canvas.layout_committed.connect(self._on_grid_layout_committed)
        canvas.widgets_swapped.connect(
            lambda a, b: self.toasts.push(f'Swapped "{a}" and "{b}"')
        )
        canvas.edit_widget_requested.connect(self.open_widget_editor)
        canvas.duplicate_widget_requested.connect(self.duplicate_widget)
        canvas.remove_widget_requested.connect(lambda wid: self.remove_widget(wid, confirm=True))
        canvas.quick_close_widget_requested.connect(
            lambda wid: self.remove_widget(wid, confirm=False)
        )
        canvas.collapse_widget_requested.connect(self.toggle_widget_collapsed)
        canvas.channel_dropped_on_canvas.connect(self._on_channel_dropped_on_canvas)
        canvas.channel_dropped_on_widget.connect(self._on_channel_dropped_on_widget)
        canvas.widget_options_updated.connect(self._on_widget_options_updated)
        canvas.widget_type_change_requested.connect(self._on_widget_type_change_requested)
        canvas.color_pick_requested.connect(self.open_channel_color_picker)
        canvas.plot_seek_requested.connect(self._on_replay_seek)
        canvas.add_widget_requested.connect(lambda: self.open_widget_editor(None))
        canvas.viewport_scrolled.connect(self._schedule_scroll_refresh)
        self._scroll_refresh_timer = QTimer(self)
        self._scroll_refresh_timer.setSingleShot(True)
        self._scroll_refresh_timer.timeout.connect(self._flush_scroll_refresh)
        self._last_scroll_refresh_mono: float = 0.0

        self.dock_host = DockHost(
            workspace_host,
            registry=self.dock_registry,
            initial_widths=self.controller.settings.dock_widths,
            hover_open=bool(self.controller.settings.dock_hover_open),
            parent=self,
        )
        self.dock_host.dock_width_changed.connect(self._on_dock_width_changed)
        self.dock_host.dock_visibility_changed.connect(self._on_dock_visibility_changed)

        self.channel_dock = ChannelCatalogDock(self)
        self.channel_dock.channel_add_requested.connect(self.add_channel_widget)
        self.channel_dock.virtuals_requested.connect(self.open_virtuals_dialog)
        self.channel_dock.close_requested.connect(self._hide_channel_catalog)
        self.dock_host.register_dock_widget("channels", self.channel_dock, visible=False)
        main_layout.addWidget(self.dock_host, 1)

        # Native QStatusBar protocol footer.
        self.footer = ProtocolFooter(self)
        self.footer.info_requested.connect(self.open_protocol_info_dialog)
        self.footer.add_recording_widget(self._clock_group)
        self.setStatusBar(self.footer)

        # Toast stack overlay.
        self.toasts = ToastStack(self)

        # Optional live FPS + frametime sparkline HUD docked in the QStatusBar footer so it
        # never clutters the tab strip and never overlaps QScrollArea.
        self.fps_overlay = FpsOverlay(self.footer, inline=True)
        self.footer.add_fps_widget(self.fps_overlay)
        if self.controller.settings.show_fps_overlay:
            self.fps_overlay.show()
        else:
            self.fps_overlay.hide()
        self.workspace_area.installEventFilter(self)
        app = QApplication.instance()
        if app is not None:
            app.aboutToQuit.connect(self.save_window_layout)

    def _icon_button(self, tooltip: str, slot: Callable[[], None]) -> QToolButton:
        btn = QToolButton(self)
        btn.setObjectName("IconBarBtn")
        btn.setFixedSize(24, 24)
        btn.setIconSize(QSize(14, 14))
        btn.setToolTip(tooltip)
        btn.clicked.connect(slot)
        return btn

    def _on_dock_visibility_changed(self, _dock_id: str, _visible: bool) -> None:
        if not self.closed:
            self._refresh_top_icons()
            self._sync_menu_states(force=True)

    def toggle_dock_hover_open(self) -> None:
        """Toggle Visual Studio style Auto-Hide open-on-hover and persist it."""
        new_val = not bool(self.controller.settings.dock_hover_open)
        self.dock_host.set_hover_open(new_val)
        self.controller.store_settings(dock_hover_open=new_val)
        self._sync_menu_states(force=True)

    def reset_dock_layout(self) -> None:
        """Reset side panels, toolbars, and window state to their default positions."""
        self.dock_host.reset_layout()
        self.controller.store_settings(
            dock_layout_state="",
            window_state="",
            window_geometry="",
        )
        self.addToolBar(Qt.ToolBarArea.TopToolBarArea, self.top_bar)
        self.top_bar.show()
        self.addToolBar(Qt.ToolBarArea.TopToolBarArea, self.ext_bar)
        self._sync_ext_toolbar_visibility()
        for tb in self._plugin_toolbars.values():
            self.addToolBar(Qt.ToolBarArea.TopToolBarArea, tb)
            tb.show()
        self.addToolBar(Qt.ToolBarArea.BottomToolBarArea, self.replay_bar)
        self._refresh_top_icons(force=True)
        self._sync_menu_states(force=True)
        self.toasts.push("Reset panel and toolbar layout to defaults")

    def save_window_layout(self) -> None:
        """Persist window geometry, QToolBar positions, and PySide6-QtAds dock layout."""
        if getattr(self.plan, "smoke_test", False):
            return
        updates: dict[str, str] = {}
        if hasattr(self, "dock_host"):
            try:
                layout_blob = self.dock_host.save_layout_state()
                if layout_blob and layout_blob != self.controller.settings.dock_layout_state:
                    updates["dock_layout_state"] = layout_blob
            except Exception:
                pass
        try:
            state_raw = bytes(self.saveState())
            state_b64 = base64.b64encode(state_raw).decode("ascii") if state_raw else ""
            if state_b64 and state_b64 != self.controller.settings.window_state:
                updates["window_state"] = state_b64
        except Exception:
            pass
        try:
            geom_raw = bytes(self.saveGeometry())
            geom_b64 = base64.b64encode(geom_raw).decode("ascii") if geom_raw else ""
            if geom_b64 and geom_b64 != self.controller.settings.window_geometry:
                updates["window_geometry"] = geom_b64
        except Exception:
            pass
        if updates:
            try:
                self.controller.store_settings(**updates)
                self.controller.flush_settings()
            except Exception:
                pass

    def restore_saved_dock_layout(self) -> None:
        """Restore persisted window geometry, QToolBar state, and PySide6-QtAds layout."""
        geom_b64 = (self.controller.settings.window_geometry or "").strip()
        if geom_b64:
            try:
                self.restoreGeometry(QByteArray(base64.b64decode(geom_b64.encode("ascii"))))
            except Exception:
                pass
        state_b64 = (self.controller.settings.window_state or "").strip()
        if state_b64:
            try:
                self.restoreState(QByteArray(base64.b64decode(state_b64.encode("ascii"))))
            except Exception:
                pass
            if self.controller.player is None and not self._replay_bar_open:
                self.replay_bar.hide()
            self._sync_ext_toolbar_visibility()
        saved = self.controller.settings.dock_layout_state
        if saved:
            self.dock_host.restore_layout_state(saved)
        self._refresh_top_icons(force=True)
        self._sync_menu_states(force=True)

    def _hide_channel_catalog(self) -> None:
        self.dock_host.set_dock_visible("channels", False)
        self._refresh_top_icons()

    def add_tabbar_tool_button(self, widget: QWidget, *, prepend: bool = True) -> None:
        """Mount an extension dock toggle button into the right side of the tab bar."""
        self.tab_bar.add_tool_button(widget, prepend=prepend)

    def _current_menu_sig(self) -> tuple:
        return tuple(
            (
                c.menu_id,
                c.title,
                c.order,
                c.parent_menu,
                tuple(
                    (
                        i.item_id,
                        i.action_id,
                        i.label,
                        i.shortcut,
                        i.checkable,
                        i.order,
                        i.separator_before,
                        id(i.handler) if i.handler is not None else 0,
                    )
                    for i in c.items
                ),
            )
            for c in self.menu_registry.menus()
        )

    def _build_menubar(self) -> None:
        _build_window_menubar(self)
        self._last_plugin_menu_sig = self._current_menu_sig()
        if hasattr(self, "footer") and hasattr(self, "dock_host"):
            self._sync_menu_states(force=True)

    def _mount_menu_contribution(self, contrib: MenuContribution) -> None:
        _mount_window_menu_contribution(self, contrib)

    def register_menu_contribution(self, contrib: MenuContribution) -> None:
        """Register and immediately mount an extension menu contribution."""
        self.menu_registry.register(contrib)
        self._build_menubar()

    def register_menu_state_listener(
        self, callback: Callable[[dict[str, QAction]], None]
    ) -> None:
        if callback not in self._menu_state_listeners:
            self._menu_state_listeners.append(callback)

    def unregister_menu_state_listener(
        self, callback: Callable[[dict[str, QAction]], None]
    ) -> None:
        if callback in self._menu_state_listeners:
            self._menu_state_listeners.remove(callback)

    def _install_shortcuts(self) -> None:
        def _bind(seq: str, fn: Callable[[], None]) -> None:
            sc = QShortcut(QKeySequence(seq), self)
            sc.setContext(Qt.ShortcutContext.WindowShortcut)
            sc.activated.connect(fn)

        _bind("M", self._shortcut_mark)
        _bind("Space", self._shortcut_space)
        _bind("I", self._shortcut_loop_in)
        _bind("O", self._shortcut_loop_out)
        _bind("Ctrl+Z", self._shortcut_rom_undo)
        _bind("Ctrl+Y", self._shortcut_rom_redo)
        _bind("Ctrl+Shift+Z", self._shortcut_rom_redo)
        _bind("Ctrl+W", self._shortcut_close_rom_widget)

        self._app_click_filter_installed: bool = False
        self.workspace_area.canvas.selection_changed.connect(self._on_canvas_selection_changed)

    def _on_canvas_selection_changed(self, selected_id: object) -> None:
        app = QApplication.instance()
        if app is None or self.closed:
            return
        want = selected_id is not None
        if want and not self._app_click_filter_installed:
            app.installEventFilter(self)
            self._app_click_filter_installed = True
        elif not want and self._app_click_filter_installed:
            app.removeEventFilter(self)
            self._app_click_filter_installed = False

    def eventFilter(self, obj, event) -> bool:
        ev_type = event.type()
        if obj is self.workspace_area:
            if ev_type in (QEvent.Type.Resize, QEvent.Type.Show):
                if self.fps_overlay.isVisible():
                    self.fps_overlay.reposition()
            return False
        if (
            ev_type == QEvent.Type.MouseButtonPress
            and not self.closed
            and isinstance(obj, QWidget)
            and self.workspace_area.canvas.selected_widget_id is not None
        ):
            # Only act on clicks inside this main window (ignore dialogs/menus).
            if obj.window() is self:
                cursor: QWidget | None = obj
                inside_card = False
                while cursor is not None and cursor is not self:
                    if isinstance(cursor, WidgetCardBase):
                        inside_card = True
                        break
                    cursor = cursor.parentWidget()
                if not inside_card:
                    self.workspace_area.canvas.select_widget(None)
        return super().eventFilter(obj, event)

    def _shortcut_close_rom_widget(self) -> None:
        if self._focus_in_text_input():
            return
        sel_id = self.workspace_area.canvas.selected_widget_id
        if not sel_id:
            return
        active = self._workspace.active_tab
        if active is None:
            return
        target = next((w for w in active.widgets if w.id == sel_id), None)
        if target is not None and target.type in QUICK_CLOSE_WIDGET_TYPES:
            self.remove_widget(sel_id, confirm=False)

    def _focus_in_text_input(self) -> bool:
        focus = QApplication.focusWidget()
        return isinstance(focus, (QInputDialog,)) or (
            focus is not None and focus.inherits("QLineEdit") or (focus is not None and focus.inherits("QTextEdit"))
        )

    def _shortcut_rom_undo(self) -> None:
        if self._focus_in_text_input():
            return
        plugin = getattr(self, "rom_plugin", None)
        if plugin is not None:
            plugin.undo_edit()

    def _shortcut_rom_redo(self) -> None:
        if self._focus_in_text_input():
            return
        plugin = getattr(self, "rom_plugin", None)
        if plugin is not None:
            plugin.redo_edit()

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

    def add_toolbar_action_button(
        self, toolbar: QToolBar, action: QAction
    ) -> QToolButton | None:
        """Mount ``action`` inside ``toolbar`` as a native raised QToolButton."""
        if action not in toolbar.actions():
            toolbar.addAction(action)
        btn = toolbar.widgetForAction(action)
        if isinstance(btn, QToolButton):
            btn.setAutoRaise(False)
            btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)
            return btn
        return None

    def ensure_plugin_toolbar(self, toolbar_id: str, title: str) -> QToolBar:
        """Create or return a movable plugin-owned QToolBar on the same top row."""
        existing = self._plugin_toolbars.get(toolbar_id)
        if existing is not None:
            return existing
        tb = QToolBar(title, self)
        tb.setObjectName(f"PluginToolBar_{toolbar_id}")
        tb.setProperty("plugin_toolbar", "true")
        tb.setMovable(True)
        tb.setFloatable(True)
        ico_s = scaled_px(14)
        tb.setIconSize(QSize(ico_s, ico_s))
        tb.setContentsMargins(0, 0, 0, 0)
        tb.setToolButtonStyle(self.top_bar.toolButtonStyle())
        self.addToolBar(Qt.ToolBarArea.TopToolBarArea, tb)
        self._plugin_toolbars[toolbar_id] = tb
        return tb

    def remove_plugin_toolbar(self, toolbar_id: str) -> None:
        """Remove and delete a plugin-owned QToolBar cleanly."""
        tb = self._plugin_toolbars.pop(toolbar_id, None)
        if tb is None:
            return
        for widget, owner in list(self._topbar_widget_owners.items()):
            if owner is tb:
                self._unmount_topbar_widget(widget)
        self.removeToolBar(tb)
        tb.hide()
        tb.setParent(None)
        tb.deleteLater()

    def _sync_ext_toolbar_visibility(self) -> None:
        """Hide ExtensionsToolBar when all of its widgets are hidden, show when any is visible."""
        if not hasattr(self, "ext_bar"):
            return
        has_visible = any(
            act.isVisible()
            for widget, act in self._topbar_widget_actions.items()
            if self._topbar_widget_owners.get(widget) is self.ext_bar
        )
        if self.ext_bar.isVisible() != has_visible:
            self.ext_bar.setVisible(has_visible)

    def _register_topbar_widget(
        self,
        widget: QWidget,
        *,
        toolbar: QToolBar | None = None,
        before: QAction | None = None,
        visible: bool | None = None,
    ) -> QAction:
        bar = self.top_bar if toolbar is None else toolbar
        want_visible = (not widget.isHidden()) if visible is None else bool(visible)
        act = (
            bar.insertWidget(before, widget)
            if before is not None
            else bar.addWidget(widget)
        )
        if isinstance(widget, QToolButton):
            widget.setAutoRaise(False)
            widget.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self._topbar_widget_actions[widget] = act
        self._topbar_widget_owners[widget] = bar
        act.setVisible(want_visible)
        if bar is getattr(self, "ext_bar", None):
            self._sync_ext_toolbar_visibility()
        return act

    def set_topbar_widget_visible(self, widget: QWidget, visible: bool) -> None:
        """Explicitly show or hide a toolbar-mounted widget via its owning QAction."""
        want = bool(visible)
        act = self._topbar_widget_actions.get(widget)
        if act is not None:
            changed = act.isVisible() != want
            act.setVisible(want)
            widget.setVisible(want)
            if changed:
                owner = self._topbar_widget_owners.get(widget)
                if owner is getattr(self, "ext_bar", None):
                    self._sync_ext_toolbar_visibility()
                if owner is not None:
                    owner.updateGeometry()
        else:
            widget.setVisible(want)

    def add_topbar_extension_widget(
        self, widget: QWidget, *, toolbar_id: str | None = None
    ) -> None:
        """Insert an extension status widget into its plugin QToolBar or the Extensions toolbar."""
        if toolbar_id and toolbar_id in self._plugin_toolbars:
            self._register_topbar_widget(widget, toolbar=self._plugin_toolbars[toolbar_id])
            return
        self._register_topbar_widget(
            widget, toolbar=self.ext_bar, before=self._topbar_ext_anchor_action
        )

    def _unmount_topbar_widget(self, widget: QWidget) -> None:
        act = self._topbar_widget_actions.pop(widget, None)
        owner = self._topbar_widget_owners.pop(widget, self.top_bar)
        if act is not None:
            owner.removeAction(act)
        widget.hide()
        widget.setParent(None)
        widget.deleteLater()
        if owner is self.ext_bar:
            self._sync_ext_toolbar_visibility()

    def _all_top_toolbars(self) -> tuple[QToolBar, ...]:
        return (self.top_bar, *self._plugin_toolbars.values(), self.ext_bar)

    def _apply_toolbar_button_style(self, style_name: str) -> None:
        norm = dashboard_settings.normalize_toolbar_button_style(style_name)
        qt_style = (
            Qt.ToolButtonStyle.ToolButtonIconOnly
            if norm == "icon_only"
            else Qt.ToolButtonStyle.ToolButtonTextBesideIcon
        )
        for tb in self._all_top_toolbars():
            tb.setToolButtonStyle(qt_style)

    def set_toolbar_button_style(self, style_name: str) -> None:
        """Switch main QToolBar button display mode and persist it."""
        norm = dashboard_settings.normalize_toolbar_button_style(style_name)
        self._apply_toolbar_button_style(norm)
        self.controller.store_settings(toolbar_button_style=norm)
        self._sync_menu_states(force=True)

    def mount_plugin_ui_contributions(self) -> None:
        """Sync status pills, toolbar items, widgets, docks, and menus from ``self.plugin_host``."""
        active_pills = {pill.pill_id: pill for pill in self.status_pill_registry.all()}
        for stale_id in list(self._mounted_plugin_pills):
            active_pill = active_pills.get(stale_id)
            if (
                active_pill is None
                or active_pill.factory is not self._mounted_plugin_pill_factories.get(stale_id)
            ):
                widget = self._mounted_plugin_pills.pop(stale_id)
                self._mounted_plugin_pill_factories.pop(stale_id, None)
                self._unmount_topbar_widget(widget)
        for pill in self.status_pill_registry.all():
            if pill.pill_id in self._mounted_plugin_pills or not callable(pill.factory):
                continue
            try:
                widget = pill.factory(self)
            except Exception:
                continue
            if isinstance(widget, QWidget):
                prefix = pill.pill_id.split(".", 1)[0] if "." in pill.pill_id else ""
                tb_id = prefix if prefix in self._plugin_toolbars else None
                self.add_topbar_extension_widget(widget, toolbar_id=tb_id)
                self._mounted_plugin_pills[pill.pill_id] = widget
                self._mounted_plugin_pill_factories[pill.pill_id] = pill.factory

        active_tb = {item.item_id: item for item in self.toolbar_registry.all()}
        for stale_id in list(self._mounted_plugin_toolbar_items):
            active_item = active_tb.get(stale_id)
            cur_key = (
                (active_item.factory, active_item.location, active_item.prepend)
                if active_item is not None
                else None
            )
            if active_item is None or cur_key != self._mounted_plugin_toolbar_keys.get(stale_id):
                widget = self._mounted_plugin_toolbar_items.pop(stale_id)
                self._mounted_plugin_toolbar_keys.pop(stale_id, None)
                if widget in self._topbar_widget_actions:
                    self._unmount_topbar_widget(widget)
                else:
                    self.tab_bar.remove_tool_button(widget)
        for item in self.toolbar_registry.all():
            if item.item_id in self._mounted_plugin_toolbar_items or not callable(item.factory):
                continue
            try:
                widget = item.factory(self)
            except Exception:
                continue
            if isinstance(widget, QWidget):
                if item.location == "topbar":
                    self.add_topbar_extension_widget(widget)
                else:
                    self.add_tabbar_tool_button(widget, prepend=item.prepend)
                self._mounted_plugin_toolbar_items[item.item_id] = widget
                self._mounted_plugin_toolbar_keys[item.item_id] = (
                    item.factory,
                    item.location,
                    item.prepend,
                )

        active_widgets = {wspec.type_id: wspec for wspec in self.widget_registry.all()}
        for stale_tid in list(self._mounted_plugin_widget_factories):
            active_wspec = active_widgets.get(stale_tid)
            if (
                active_wspec is None
                or active_wspec.factory
                is not self._mounted_plugin_widget_factory_refs.get(stale_tid)
            ):
                self._mounted_plugin_widget_factories.discard(stale_tid)
                self._mounted_plugin_widget_factory_refs.pop(stale_tid, None)
                self.factory_registry.unregister(stale_tid)
        for wspec in self.widget_registry.all():
            if callable(wspec.factory) and not self.factory_registry.has(wspec.type_id):
                self.factory_registry.register(wspec.type_id, wspec.factory)
                self._mounted_plugin_widget_factories.add(wspec.type_id)
                self._mounted_plugin_widget_factory_refs[wspec.type_id] = wspec.factory

        active_docks = {dspec.dock_id: dspec for dspec in self.dock_registry.all()}
        for stale_did in list(self._mounted_plugin_docks):
            active_dspec = active_docks.get(stale_did)
            if (
                active_dspec is None
                or active_dspec.factory is not self._mounted_plugin_dock_factories.get(stale_did)
            ):
                self._mounted_plugin_docks.pop(stale_did, None)
                self._mounted_plugin_dock_factories.pop(stale_did, None)
                self.dock_host.unregister_dock_widget(stale_did)
        for dspec in self.dock_registry.all():
            if not callable(dspec.factory):
                continue
            if self.dock_host.dock_widget(dspec.dock_id) is not None:
                continue
            try:
                dock_widget = dspec.factory(self)
            except Exception:
                continue
            if isinstance(dock_widget, QWidget):
                self.dock_host.register_dock_widget(dspec.dock_id, dock_widget, visible=False)
                self._mounted_plugin_docks[dspec.dock_id] = dock_widget
                self._mounted_plugin_dock_factories[dspec.dock_id] = dspec.factory

        menu_changed = False
        if self.menu_registry is not self.plugin_host.menus:
            for contrib in self.plugin_host.menus.menus():
                existing = {m.item_id for m in self.menu_registry.items_for(contrib.menu_id)}
                fresh_items = tuple(i for i in contrib.items if i.item_id not in existing)
                if fresh_items:
                    self.menu_registry.register(
                        MenuContribution(
                            menu_id=contrib.menu_id,
                            title=contrib.title,
                            items=fresh_items,
                            order=contrib.order,
                            parent_menu=contrib.parent_menu,
                        )
                    )
                    menu_changed = True
        menu_sig = self._current_menu_sig()
        if menu_changed or menu_sig != self._last_plugin_menu_sig:
            self._build_menubar()

    def register_theme_listener(self, callback: Callable[[ThemeTokens], None]) -> None:
        if callback not in self._theme_listeners:
            self._theme_listeners.append(callback)
        callback(self._theme)

    def unregister_theme_listener(self, callback: Callable[[ThemeTokens], None]) -> None:
        if callback in self._theme_listeners:
            self._theme_listeners.remove(callback)

    def register_chrome_sync_listener(
        self, callback: Callable[[ViewSnapshot, ThemeTokens], None]
    ) -> None:
        if callback not in self._chrome_sync_listeners:
            self._chrome_sync_listeners.append(callback)

    def unregister_chrome_sync_listener(
        self, callback: Callable[[ViewSnapshot, ThemeTokens], None]
    ) -> None:
        if callback in self._chrome_sync_listeners:
            self._chrome_sync_listeners.remove(callback)

    def register_status_bar_contributor(
        self, callback: Callable[[ViewSnapshot, ThemeTokens], list[tuple[str, str]]]
    ) -> None:
        if callback not in self._status_bar_contributors:
            self._status_bar_contributors.append(callback)

    def unregister_status_bar_contributor(
        self, callback: Callable[[ViewSnapshot, ThemeTokens], list[tuple[str, str]]]
    ) -> None:
        if callback in self._status_bar_contributors:
            self._status_bar_contributors.remove(callback)

    def register_protocol_info_contributor(
        self, callback: Callable[[], tuple[list[tuple[str, str]], str]]
    ) -> None:
        if callback not in self._protocol_info_contributors:
            self._protocol_info_contributors.append(callback)

    def unregister_protocol_info_contributor(
        self, callback: Callable[[], tuple[list[tuple[str, str]], str]]
    ) -> None:
        if callback in self._protocol_info_contributors:
            self._protocol_info_contributors.remove(callback)

    def _get_plugin_settings(self, plugin_id: str) -> dict[str, Any]:
        store = getattr(self.controller.settings, "plugin_settings", None)
        if isinstance(store, Mapping):
            raw = store.get(plugin_id)
            if isinstance(raw, Mapping):
                return dict(raw)
        fallback = self._plugin_settings_fallback.get(plugin_id)
        return dict(fallback) if isinstance(fallback, Mapping) else {}

    def _set_plugin_settings(self, plugin_id: str, data: Mapping[str, Any]) -> None:
        copied = dict(data)
        self._plugin_settings_fallback[str(plugin_id)] = copied
        if hasattr(self.controller.settings, "plugin_settings"):
            cur_store = getattr(self.controller.settings, "plugin_settings", None)
            updated = (
                {str(k): dict(v) for k, v in cur_store.items() if isinstance(v, Mapping)}
                if isinstance(cur_store, Mapping)
                else {}
            )
            updated[str(plugin_id)] = copied
            self.controller.store_settings(plugin_settings=updated)

    def register_shutdown_listener(self, callback: Callable[[], None]) -> None:
        if callback not in self._shutdown_listeners:
            self._shutdown_listeners.append(callback)

    def register_close_guard(self, guard: Callable[[], bool]) -> None:
        """Register a callback invoked on window close; return False to cancel close."""
        if guard not in self._close_guards:
            self._close_guards.append(guard)

    def play_cue(self, cue: str) -> None:
        """Play a short non-blocking UI audio cue if sound effects are enabled."""
        self.audio.play(cue)

    def notify_desktop(
        self,
        title: str,
        body: str,
        *,
        enabled: bool = True,
        only_when_inactive: bool = True,
        is_surface_visible: bool = True,
        on_click: Callable[[], None] | None = None,
    ) -> bool:
        """Deliver a desktop notification when the window is unfocused or the chat dock is hidden."""
        return self.notifier.notify(
            title,
            body,
            enabled=enabled,
            only_when_inactive=only_when_inactive,
            is_surface_visible=is_surface_visible,
            on_click=on_click,
        )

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
                self.workspace_area.canvas.select_widget(widget_id, scroll_into_view=True)
                return True
        return False

    def apply_theme_name(
        self,
        name: str,
        *,
        ui_scale: float | None = None,
        force: bool = False,
    ) -> None:
        norm_name = dashboard_settings.normalize_theme(name)
        norm_scale = (
            dashboard_settings.normalize_ui_scale(ui_scale)
            if ui_scale is not None
            else current_ui_scale()
        )
        if not force and self._applied_appearance == (norm_name, norm_scale):
            return
        self._applied_appearance = (norm_name, norm_scale)

        preserve_geom = (
            self.isVisible() and not self.isMaximized() and not self.isFullScreen()
        )
        prev_geom = self.geometry() if preserve_geom else None

        app = QApplication.instance()
        target = app if app is not None else self
        self._theme = apply_theme(target, norm_name, ui_scale=norm_scale)
        self._apply_chrome_scale()
        self.channel_dock.set_theme(self._theme)
        self.dock_host.set_theme(self._theme)
        self.workspace_area.set_theme(self._theme)
        self.replay_bar.set_theme(self._theme)
        self.footer.set_theme(self._theme)
        self.fps_overlay.set_theme(self._theme)
        self._last_src_badge_html = ""
        self._last_widget_paint_sig = None
        self._refresh_top_icons(force=True)
        for listener in tuple(self._theme_listeners):
            listener(self._theme)
        for bar in (*self._all_top_toolbars(), self.tab_bar, self.footer, self.replay_bar):
            bar.style().unpolish(bar)
            bar.style().polish(bar)
            bar.updateGeometry()
            bar.update()
        # Re-apply tab bar button sizes after QSS polish so NewTabBtn min-width/min-height:0 never shrinks it.
        self.tab_bar.set_theme(self._theme)
        self.toasts.reposition()
        # Immediately refresh active chrome & widgets so idle/paused screens never keep stale styling.
        if hasattr(self, "_paint_timer"):
            now = self.controller.clock.monotonic()
            self._sync_chrome(self.controller.snapshot(now), now)
            self._paint_active_widgets()
        if prev_geom is not None:
            if self.geometry() != prev_geom:
                self.setGeometry(prev_geom)
            QTimer.singleShot(
                0,
                lambda g=prev_geom: (
                    self.setGeometry(g)
                    if (
                        not self.closed
                        and self.isVisible()
                        and not self.isMaximized()
                        and not self.isFullScreen()
                        and self.geometry() != g
                    )
                    else None
                ),
            )
        cw = self.centralWidget()
        if cw is not None:
            cw.update()

    def _apply_chrome_scale(self) -> None:
        """Resize toolbar icon metrics and badge bounds cleanly to match the live UI scale."""
        self.brand_label.setMaximumWidth(scaled_px(180))
        ico_s = scaled_px(14)
        for tb in self._all_top_toolbars():
            tb.setIconSize(QSize(ico_s, ico_s))
        self.channels_btn.setFixedHeight(scaled_px(24))
        self.channels_btn.setIconSize(QSize(scaled_px(14), scaled_px(14)))
        clk_s = scaled_px(13)
        self.clock_icon_label.setFixedSize(clk_s, clk_s)
        for div in self._dividers:
            div.setFixedSize(1, scaled_px(15))

    def _apply_ui_rate(self, rate_hz: int) -> None:
        self._active_paint_interval_ms = max(16, 1000 // max(1, int(rate_hz)))
        if self._paint_timer.interval() < 200:
            self._paint_timer.setInterval(self._active_paint_interval_ms)

    def _set_btn_prop(self, widget: QWidget, prop: str, value: str) -> None:
        if widget.property(prop) != value:
            widget.setProperty(prop, value)
            widget.style().unpolish(widget)
            widget.style().polish(widget)

    def _refresh_top_icons(self, *, force: bool = False) -> None:
        t = self._theme
        connected = self.controller.source_is_active() and self.controller.player is None
        recording = self.controller.recorder is not None
        in_replay = self.controller.player is not None
        replay_open = bool(in_replay or self._replay_bar_open or self.controller.replay_loading is not None)
        conn_active = connected
        ch_open = self.dock_host.is_dock_visible("channels")
        sig = (t.name, connected, recording, in_replay, replay_open, conn_active, ch_open)
        if not force and sig == self._last_icon_sig:
            return
        self._last_icon_sig = sig

        fs = scaled_px(11)
        ico_s = scaled_px(14)
        self.act_connect.setIcon(
            render_icon("plug" if connected else "plugOff", t.green if conn_active else t.soft, ico_s)
        )
        self.act_connect.setIconText("Disconnect" if connected else "Connect")

        self.act_record.setIcon(render_icon("rec", t.red if recording else t.soft, ico_s))
        self.act_record.setIconText("Stop Rec" if recording else "Record")

        self.act_mark.setIcon(render_icon("mark", t.soft, ico_s))

        self.act_replay.setIcon(render_icon("replay", t.amber if in_replay else t.soft, ico_s))
        self.act_replay.setIconText("Live" if in_replay else "Replay")
        self.act_replay.blockSignals(True)
        self.act_replay.setChecked(replay_open)
        self.act_replay.blockSignals(False)

        self.act_flasher.setIcon(render_icon("chip", t.soft, ico_s))
        self.act_settings.setIcon(render_icon("gear", t.soft, ico_s))

        ch_icon = render_icon("channels", t.text if ch_open else t.soft, scaled_px(14))
        self.channels_btn.setIcon(ch_icon)
        self.dock_host.set_dock_icon("channels", ch_icon)
        self._set_btn_prop(self.channels_btn, "active", "true" if ch_open else "false")

        self.clock_icon_label.setPixmap(render_pixmap("rec", t.red, scaled_px(10)))
        self.brand_label.setStyleSheet(
            f"color: {t.muted}; font-family: {MONO_CSS}; font-size: {fs}px;"
        )
        clk_fs = scaled_px(10)
        self.trc_badge.setStyleSheet(
            f"color: {t.amber}; font-family: {MONO_CSS}; font-size: {clk_fs}px; font-weight: 700;"
        )
        self.clock_title_label.setStyleSheet(
            f"color: {t.soft}; font-family: {MONO_CSS}; font-size: {clk_fs}px; font-weight: 600;"
        )
        self.clock_label.setStyleSheet(
            f"color: {t.text}; font-family: {MONO_CSS}; font-size: {clk_fs}px; font-weight: 700;"
        )
        for div in self._dividers:
            div.setStyleSheet(f"background-color: {t.line}; border: none;")

    def _start_demo_checked(self) -> bool:
        if self.controller.start_demo():
            return True
        self._demo = False
        self.toasts.push(self.controller.source_detail or "Demo source unavailable")
        return False

    def _start_initial_source(self) -> None:
        if self.plan.replay is not None:
            self.controller.start_replay(self.plan.replay)
        elif self._demo:
            self._start_demo_checked()
        elif not self.plan.no_auto_connect and self.controller.settings.auto_connect:
            self._start_live_transport()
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
        t0 = time.perf_counter()
        now = self.controller.clock.monotonic()
        view = self.controller.snapshot(now)
        self._sync_chrome(view, now)

        in_replay = self.controller.player is not None
        loading_replay = self.controller.replay_loading is not None
        replay_playing = bool(in_replay and self.controller.player.playing)
        want_fast = (view.source_active and not in_replay and not loading_replay) or replay_playing
        app = QApplication.instance()
        bg_window = (
            app is not None
            and app.platformName() != "offscreen"
            and app.applicationState() != Qt.ApplicationState.ApplicationActive
        )
        if self.isMinimized() or not self.isVisible():
            target_paint_ms = 250
        elif want_fast:
            target_paint_ms = max(self._active_paint_interval_ms, 100) if bg_window else self._active_paint_interval_ms
        elif loading_replay:
            target_paint_ms = 50
        else:
            target_paint_ms = 250
        target_pump_ms = 15 if want_fast else (25 if loading_replay else 80)
        paint_timer_type = (
            Qt.TimerType.PreciseTimer
            if (want_fast and not bg_window and target_paint_ms <= 20)
            else Qt.TimerType.CoarseTimer
        )
        pump_timer_type = (
            Qt.TimerType.PreciseTimer
            if (want_fast and not bg_window)
            else Qt.TimerType.CoarseTimer
        )
        if self._paint_timer.timerType() != paint_timer_type:
            self._paint_timer.setTimerType(paint_timer_type)
        if self._paint_timer.interval() != target_paint_ms:
            self._paint_timer.setInterval(target_paint_ms)
        if self._pump_timer.timerType() != pump_timer_type:
            self._pump_timer.setTimerType(pump_timer_type)
        if self._pump_timer.interval() != target_pump_ms:
            self._pump_timer.setInterval(target_pump_ms)

        if self.isMinimized():
            return

        rom_plugin = getattr(self, "rom_plugin", None)
        rom_session = getattr(rom_plugin, "session", None)
        cmp_session = getattr(rom_session, "compare_session", None) if rom_session is not None else None
        paint_sig = (
            view.completed_groups,
            self.controller.data_epoch,
            getattr(self.controller.history, "version", 0),
            getattr(self.controller.model, "watch_active_generation", 0),
            self.controller.player.position if in_replay else None,
            self.controller.player.region() if in_replay else None,
            self._workspace.active_tab_id,
            self._theme.name,
            round(current_ui_scale(), 2),
            self.controller.settings.unit_system,
            tuple(sorted(self.controller.settings.channel_units.items())),
            id(self.controller.catalog),
            id(self._workspace),
            id(rom_session) if rom_session is not None else 0,
            rom_session.revision if rom_session is not None else -1,
            id(cmp_session) if cmp_session is not None else 0,
            cmp_session.revision if cmp_session is not None else -1,
            id(rom_session.compare_bytes) if (rom_session is not None and rom_session.compare_bytes is not None) else 0,
            getattr(rom_plugin, "_compare_view", ""),
        )
        if want_fast or paint_sig != self._last_widget_paint_sig:
            self._last_widget_paint_sig = paint_sig
            self._paint_active_widgets()
        work_ms = (time.perf_counter() - t0) * 1000.0
        if self.fps_overlay.isVisible():
            self.fps_overlay.record_frame(work_ms, now, idle=not want_fast)

    def update_ecu_identity_label(self) -> None:
        """Display the active engine/MCU identity beside ROM when known; hide when unknown."""
        rom_plugin = getattr(self, "rom_plugin", None)
        session = getattr(rom_plugin, "session", None)
        sig = (id(session) if session is not None else 0,)
        if sig == getattr(self, "_last_ecu_identity_sig", None):
            return
        self._last_ecu_identity_sig = sig

        label = ""
        tip = ""
        if session is not None:
            rid = session.definition.rom_id
            engine = (rid.submodel or rid.model or rid.xmlid).strip()
            mcu = (rid.memmodel or "").strip()
            label = f"{engine} / {mcu}" if (engine and mcu) else (engine or mcu)
            parts = [p for p in (rid.make, rid.model, rid.submodel, rid.memmodel, rid.xmlid) if p]
            tip = " \u00b7 ".join(parts)
        if label:
            if self.brand_label.text() != label:
                self.brand_label.setText(label)
                self.brand_label.setToolTip(tip)
        else:
            if self.brand_label.text():
                self.brand_label.setText("")
                self.brand_label.setToolTip("")

    def _sync_topbar_button_states(
        self,
        *,
        in_replay: bool | None = None,
        loading_replay: Any = None,
        recording: bool | None = None,
        connected: bool | None = None,
    ) -> None:
        eff_in_replay = (self.controller.player is not None) if in_replay is None else bool(in_replay)
        eff_loading = self.controller.replay_loading if loading_replay is None else loading_replay
        eff_recording = (self.controller.recorder is not None) if recording is None else bool(recording)
        eff_connected = (
            bool(self.controller.source_is_active() and not eff_in_replay and eff_loading is None)
            if connected is None
            else bool(connected)
        )
        flashing = bool(self._flashing_active)
        self.act_connect.setEnabled(not eff_in_replay and not flashing)
        self.act_record.setEnabled(not eff_in_replay and not flashing and (eff_recording or eff_connected))
        self.act_mark.setEnabled(eff_recording and not eff_in_replay and not flashing)
        self.act_replay.setEnabled(not flashing)
        self.act_flasher.setEnabled(not flashing)
        self.act_settings.setEnabled(not flashing)

    def _sync_chrome(self, view: ViewSnapshot, now: float) -> None:
        t = self._theme
        in_replay = self.controller.player is not None
        loading_replay = self.controller.replay_loading
        recording = self.controller.recorder is not None
        connected = view.source_active and not in_replay and loading_replay is None

        self._sync_topbar_button_states(
            in_replay=in_replay,
            loading_replay=loading_replay,
            recording=recording,
            connected=connected,
        )
        self.update_ecu_identity_label()

        streaming = connected and getattr(self.controller, "stream_command", "") == "stop"
        if self._last_audio_connected is not None and connected != self._last_audio_connected:
            self.audio.play("connect" if connected else "disconnect")
        elif (
            self._last_audio_streaming is not None
            and connected
            and self._last_audio_connected
            and streaming != self._last_audio_streaming
        ):
            self.audio.play("stream_start" if streaming else "stream_stop")
        self._last_audio_connected = connected
        self._last_audio_streaming = streaming

        if loading_replay is not None:
            src_label, dot_color, text_color = "LOADING", t.amber, t.amber
        elif in_replay:
            src_label, dot_color, text_color = "REPLAY", t.amber, t.amber
        elif self._demo and connected:
            src_label, dot_color, text_color = "DEMO", t.green, t.text
        elif not connected:
            src_label, dot_color, text_color = "DISCONNECTED", t.red, t.text
        elif self._ack:
            src_label, dot_color, text_color = "CONNECTED", t.green, t.text
        else:
            src_label, dot_color, text_color = "LISTEN-ONLY", t.amber, t.text

        badge_fs = scaled_px(11)
        src_html = (
            f'<span style="color:{dot_color};font-size:{badge_fs}px;">\u25cf</span> '
            f'<span style="color:{text_color};font-family:{MONO_CSS};font-size:{badge_fs}px;font-weight:600;">'
            f'{src_label}</span>'
        )
        if src_html != self._last_src_badge_html:
            self._last_src_badge_html = src_html
            self.source_badge.setText(src_html)

        for listener in tuple(self._chrome_sync_listeners):
            listener(view, t)

        mismatch = view.status.label == "SCHEMA MISMATCH"
        self.schema_warn_badge.setVisible(mismatch)
        if mismatch:
            self.schema_warn_badge.setText(
                f'<span style="color:{t.red};font-family:{MONO_CSS};font-size:11px;font-weight:700;">'
                f'SCHEMA MISMATCH</span>'
            )

        show_trc = recording and self.controller._live_trc_path is not None
        self.trc_badge.setVisible(show_trc)

        if loading_replay is not None:
            self.replay_bar.show()
            self.replay_bar.sync_loading(loading_replay, now)
        elif in_replay:
            self._replay_bar_open = True
            player = self.controller.player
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
        elif self._replay_bar_open:
            self.replay_bar.show()
            self.replay_bar.sync_empty()
        else:
            self.replay_bar.hide()

        # Recording timer is shown only while an active recording is running.
        if recording and not in_replay:
            if self._record_started_mono is None:
                self._record_started_mono = now
            sec = max(0, int(now - self._record_started_mono))
            clock_pair = ("REC", f"{sec // 60:02d}:{sec % 60:02d}")
            if not self._clock_group.isVisible():
                self._clock_group.show()
            if clock_pair != self._last_clock_text:
                self._last_clock_text = clock_pair
                self.clock_title_label.setText(clock_pair[0])
                self.clock_label.setText(clock_pair[1])
        else:
            self._record_started_mono = None
            if self._clock_group.isVisible():
                self._clock_group.hide()
            self._last_clock_text = ("", "")

        if self.dock_host.is_dock_visible("channels") and (
            now - self._last_dock_refresh_mono >= 0.25
        ):
            self._last_dock_refresh_mono = now
            self.channel_dock.refresh_values(self.controller)
        source_short = (
            "Trace"
            if in_replay
            else ("Demo" if self._demo else self._format_channel_display())
        )
        plugin_segments: list[tuple[str, str]] = []
        for contributor in tuple(self._status_bar_contributors):
            try:
                segs = contributor(view, t)
                if segs:
                    plugin_segments.extend(segs)
            except Exception:
                continue
        self.footer.update_from_snapshot(
            view,
            record_status=self.controller.record_status,
            raw_record_status=self.controller.raw_record_status,
            control_status=self.controller.control_status,
            source_short=source_short,
            bitrate=self._bitrate,
            in_replay=in_replay,
            demo=self._demo,
            plugin_segments=plugin_segments,
        )
        self._refresh_top_icons()
        self._sync_menu_states()

    def _sync_menu_states(self, *, force: bool = False) -> None:
        _sync_window_menu_states(self, force=force)

    def _effective_colors(self) -> dict[str, str]:
        cat = self.controller.catalog
        key = (id(self._workspace), id(cat))
        if key != self._cached_colors_key:
            self._cached_colors = (
                assign_workspace_colors(
                    self._workspace.tabs,
                    cat,
                    color_mode=self._workspace.color_mode,
                    overrides=self._workspace.colors,
                ).effective
                if cat is not None
                else {}
            )
            self._cached_colors_key = key
        return self._cached_colors

    def _schedule_scroll_refresh(self) -> None:
        if self.closed or self._scroll_refresh_timer.isActive():
            return
        elapsed_ms = (time.monotonic() - self._last_scroll_refresh_mono) * 1000.0
        delay_ms = 0 if elapsed_ms >= 16.0 else max(1, int(16.0 - elapsed_ms))
        self._scroll_refresh_timer.start(delay_ms)

    def _flush_scroll_refresh(self) -> None:
        if self.closed or self.isMinimized():
            return
        self._last_scroll_refresh_mono = time.monotonic()
        self._last_widget_paint_sig = None
        self._paint_active_widgets()

    def _paint_active_widgets(self) -> None:
        ctx = WidgetRenderContext(
            controller=self.controller,
            catalog=self.controller.catalog,
            theme=self._theme,
            colors=self._effective_colors(),
            replay_active=self.controller.player is not None,
        )
        self.workspace_area.canvas.refresh_all(ctx)

    def _sync_workspace_ui(self) -> None:
        self._cached_colors_key = None
        self.workspace_area.sync_workspace(self._workspace)
        cat = self.controller.catalog
        cat_sig = (
            id(cat) if cat is not None else 0,
            self.controller.settings.unit_system,
            tuple(sorted(self.controller.settings.channel_units.items())),
        )
        if cat_sig != getattr(self, "_last_dock_catalog_sig", None):
            self._last_dock_catalog_sig = cat_sig
            self.channel_dock.set_catalog(cat)

    def _find_preset_by_id(self, preset_id: str) -> SessionPreset | None:
        if not preset_id:
            return None
        for preset in self.controller.settings.presets:
            if preset.id == preset_id:
                return preset
        for preset in self.plugin_host.presets.all_presets():
            if preset.id == preset_id:
                return preset
        return None

    def refresh_session_baseline_from_settings(self) -> None:
        """Re-sync saved session baseline after extension plugins hydrate additional widget types."""
        matched_preset = self._find_preset_by_id(self._active_preset_id)
        if matched_preset is not None:
            self._active_preset_name = matched_preset.name
            self._saved_workspace = matched_preset.workspace
        else:
            self._saved_workspace = self._workspace
        self._saved_workspace_snapshot = _workspace_content_snapshot(self._saved_workspace)
        self._refresh_window_title()

    def reset_clean_session_baseline(self, workspace: Workspace) -> None:
        """Mark ``workspace`` as the clean starting baseline without persisting to disk."""
        self._saved_workspace = workspace
        self._saved_workspace_snapshot = _workspace_content_snapshot(workspace)
        self._refresh_window_title()

    def active_user_preset(self) -> SessionPreset | None:
        """Return the active user-saved SessionPreset if one is currently loaded."""
        if not self._active_preset_id:
            return None
        for preset in self.controller.settings.presets:
            if preset.id == self._active_preset_id:
                return preset
        return None

    def is_workspace_dirty(self) -> bool:
        """Return True when tabs, widgets, virtuals, or colors differ from the saved session baseline."""
        return _workspace_content_snapshot(self._workspace) != self._saved_workspace_snapshot

    def _refresh_window_title(self) -> None:
        base = f"{PRODUCT_NAME} v{__version__}"
        if self._active_preset_name:
            base = f"{base} \u00b7 {self._active_preset_name}"
        if self.is_workspace_dirty():
            base = f"{base} *"
        self.setWindowTitle(base)

    def _set_active_session_baseline(
        self,
        preset_id: str,
        preset_name: str,
        workspace: Workspace,
        *,
        persist: bool = True,
    ) -> None:
        self._active_preset_id = preset_id
        self._active_preset_name = preset_name
        self._saved_workspace = workspace
        self._saved_workspace_snapshot = _workspace_content_snapshot(workspace)
        if persist:
            self.controller.store_settings(
                active_preset_id=preset_id,
                active_preset_name=preset_name,
            )
        self._refresh_window_title()

    def _persist_user_preset(
        self,
        name: str,
        workspace: Workspace,
        *,
        preset_id: str | None = None,
    ) -> SessionPreset:
        cleaned = name.strip()
        slug = "".join(ch if ch.isalnum() else "-" for ch in cleaned.lower()).strip("-") or "preset"
        pid = preset_id or f"user-{slug}"
        new_preset = SessionPreset(id=pid, name=cleaned, workspace=workspace)
        updated = [
            p for p in self.controller.settings.presets if p.id != pid and p.name != cleaned
        ]
        updated.append(new_preset)
        self.controller.store_settings(
            presets=tuple(updated),
            workspace=workspace,
            active_preset_id=pid,
            active_preset_name=cleaned,
        )
        self._set_active_session_baseline(pid, cleaned, workspace, persist=False)
        return new_preset

    def save_current_session(self) -> bool:
        """Save current workspace into the active user session, or prompt for a new name."""
        cur = self.active_user_preset()
        if cur is not None:
            self._persist_user_preset(cur.name, self._workspace, preset_id=cur.id)
            self.toasts.push(f"Saved session \u00b7 {cur.name}")
            return True
        return self.save_session_as()

    def save_session_as(self, *, suggested_name: str = "") -> bool:
        """Prompt for a name and save the current workspace as a user session preset."""
        default_name = (
            suggested_name.strip()
            or (f"{self._active_preset_name} (copy)" if self._active_preset_name else "My Session")
        )
        name, ok = QInputDialog.getText(
            self,
            "Save Session As",
            "Session name:",
            text=default_name,
        )
        cleaned = name.strip()
        if not ok or not cleaned:
            return False
        preset = self._persist_user_preset(cleaned, self._workspace)
        self.toasts.push(f"Saved session \u00b7 {preset.name}")
        return True

    def confirm_unsaved_workspace_changes(
        self,
        action_label: str = "leave this session",
        *,
        discard_reverts_workspace: bool = False,
        choice_override: str | None = None,
        new_name_override: str | None = None,
    ) -> bool:
        """Prompt to save to current session, save as new, discard, or cancel when workspace is dirty."""
        if not self.is_workspace_dirty():
            return True

        cur = self.active_user_preset()
        choice = choice_override
        if choice is None:
            box = QMessageBox(self)
            box.setIcon(QMessageBox.Icon.Question)
            box.setWindowTitle("Unsaved Session Changes")
            save_btn = None
            if cur is not None:
                box.setText(
                    f'Session "{cur.name}" has unsaved changes to tabs, widgets, or virtual channels.'
                )
                box.setInformativeText(f"Save your changes before you {action_label}?")
                save_btn = box.addButton(
                    f'Save to "{cur.name}"', QMessageBox.ButtonRole.AcceptRole
                )
                save_as_btn = box.addButton("Save as New...", QMessageBox.ButtonRole.ActionRole)
                discard_btn = box.addButton(
                    "Discard Changes", QMessageBox.ButtonRole.DestructiveRole
                )
                cancel_btn = box.addButton("Cancel", QMessageBox.ButtonRole.RejectRole)
                box.setDefaultButton(save_btn)
            else:
                label = self._active_preset_name or "Current workspace"
                box.setText(
                    f'"{label}" has unsaved changes to tabs, widgets, or virtual channels.'
                )
                box.setInformativeText(f"Save as a new session before you {action_label}?")
                save_as_btn = box.addButton("Save as New...", QMessageBox.ButtonRole.AcceptRole)
                discard_btn = box.addButton(
                    "Discard Changes", QMessageBox.ButtonRole.DestructiveRole
                )
                cancel_btn = box.addButton("Cancel", QMessageBox.ButtonRole.RejectRole)
                box.setDefaultButton(save_as_btn)
            box.exec()
            clicked = box.clickedButton()
            if save_btn is not None and clicked is save_btn:
                choice = "save"
            elif clicked is save_as_btn:
                choice = "save_as"
            elif clicked is discard_btn:
                choice = "discard"
            else:
                choice = "cancel"

        if choice == "save":
            return self.save_current_session()
        if choice == "save_as":
            if new_name_override is not None:
                cleaned = new_name_override.strip()
                if not cleaned:
                    return False
                preset = self._persist_user_preset(cleaned, self._workspace)
                self.toasts.push(f"Saved session \u00b7 {preset.name}")
                return True
            return self.save_session_as()
        if choice == "discard":
            if discard_reverts_workspace and self._saved_workspace is not None:
                self._workspace = self._saved_workspace
                self.controller.store_settings(workspace=self._saved_workspace)
                self.controller.flush_settings(timeout=1.5)
                self._refresh_window_title()
            return True
        return False

    def _apply_loaded_session_preset(self, preset: SessionPreset) -> None:
        self.commit_workspace(preset.workspace, notice=f"Loaded session \u00b7 {preset.name}")
        self._set_active_session_baseline(preset.id, preset.name, preset.workspace)

    def commit_workspace(
        self,
        workspace: Workspace,
        *,
        notice: str | None = None,
        preserve_clean_state: bool = False,
    ) -> None:
        was_clean = preserve_clean_state and not self.is_workspace_dirty()
        self._workspace = workspace
        self.controller.store_settings(workspace=workspace)
        if was_clean:
            self._saved_workspace = workspace
            self._saved_workspace_snapshot = _workspace_content_snapshot(workspace)
        self._sync_workspace_ui()
        self._refresh_window_title()
        if notice:
            self.toasts.push(notice)

    # --- Source, recording & replay actions ---

    def dialog_dir(self, kind: str) -> str:
        """Return the remembered starting directory for file dialogs of ``kind``."""
        saved = self.controller.settings.last_dirs.get(kind, "")
        if saved and Path(saved).exists():
            return saved
        if kind in ("replay", "logs", "export_loop"):
            logs = self.resolved_logs_dir()
            if logs.exists():
                return str(logs)
        return ""

    def remember_dialog_dir(self, kind: str, path: str | Path) -> None:
        """Persist the parent directory of ``path`` under dialog category ``kind``."""
        p = Path(path)
        folder = p if p.is_dir() else p.parent
        folder_str = str(folder)
        if not folder_str:
            return
        updated = dict(self.controller.settings.last_dirs)
        if updated.get(kind) == folder_str:
            return
        updated[kind] = folder_str
        self.controller.store_settings(last_dirs=updated)

    def resolved_logs_dir(self) -> Path:
        raw = self.controller.settings.logs_dir.strip()
        if raw:
            return Path(raw).expanduser()
        return dashboard_settings.default_logs_dir(PRODUCT_NAME)

    def _start_live_transport(self) -> None:
        self.controller.start_pcan(
            self._channel,
            listen_only=not self._ack,
            provider_id=self._transport_provider,
            interface=self._transport_interface,
            bitrate=self._bitrate,
        )

    def toggle_connect(self) -> None:
        if self._flashing_active or self.controller.player is not None:
            return
        if self._demo:
            if self.controller.source_is_active():
                self.controller.stop_source()
            else:
                self._start_demo_checked()
            return
        if self.controller.source_is_active():
            self.controller.stop_source()
        else:
            self._start_live_transport()

    def toggle_ack(self) -> None:
        if self._flashing_active:
            return
        self._ack = not self._ack
        if self.controller.source_is_active() and not self._demo and self.controller.player is None:
            self._start_live_transport()

    def toggle_demo(self) -> None:
        if self._flashing_active:
            return
        self._demo = not self._demo
        if self._demo:
            self._start_demo_checked()
        else:
            self.controller.stop_source()

    def toggle_record_trc(self) -> None:
        if self._flashing_active:
            return
        self.controller.toggle_record_trc()

    def toggle_record(self) -> None:
        if self._flashing_active or self.controller.player is not None:
            return
        if self.controller.recorder is not None:
            self.controller.stop_recording()
            self.audio.play("rec_stop")
            return
        logs_dir = self.resolved_logs_dir()
        try:
            logs_dir.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            QMessageBox.warning(self, "Recording Folder Error", f"Cannot create logs folder:\n{exc}")
            return
        path = logs_dir / f"{default_recording_name(self.controller.clock)}.mlg"
        if not self.controller.start_recording(path, force=True):
            self.toasts.push(self.controller.record_status or "Recording could not start")
            return
        self._last_recording_path = path
        self.audio.play("rec_start")
        self.toasts.push(f"Recording started \u00b7 {path.name}")

    def save_recording_as(self) -> None:
        """Save a copy of the active replay file or the last recorded log to a chosen destination."""
        src: Path | None = None
        if self.controller.player is not None:
            src = self.controller.player.timeline.path
        elif self._last_recording_path is not None and self._last_recording_path.exists():
            src = self._last_recording_path
        if src is None or not src.exists():
            self.toasts.push("No recording available to save")
            return
        start_dir = self.dialog_dir("logs")
        initial = str(Path(start_dir) / src.name) if start_dir else src.name
        chosen, _ = QFileDialog.getSaveFileName(
            self,
            "Save Recording As",
            initial,
            "Recordings (*.mlg *.trc *.csv *.tsv);;All files (*)",
        )
        if not chosen:
            return
        dst = Path(chosen)
        if not dst.suffix:
            dst = dst.with_suffix(src.suffix or ".mlg")
        self.remember_dialog_dir("logs", dst)
        try:
            if src.resolve() != dst.resolve():
                shutil.copy2(src, dst)
        except OSError as exc:
            QMessageBox.warning(self, "Save Recording Failed", str(exc))
            return
        self._last_recording_path = dst
        self.toasts.push(f"Saved recording \u00b7 {dst.name}")

    def mark_now(self) -> None:
        if self._flashing_active:
            return
        marker = self.controller.mark_now()
        if marker is not None:
            self.audio.play("marker")
            self.toasts.push(f"{marker.label} set · {format_replay_time(marker.time)}")
            self._flash_mark_button()

    def _flash_mark_button(self) -> None:
        t = self._theme
        self.act_mark.setIcon(render_icon("mark", t.cyan, scaled_px(16)))
        if self.mark_btn is not None:
            self._set_btn_prop(self.mark_btn, "active", "true")

        def _clear() -> None:
            if not self.closed:
                if self.mark_btn is not None:
                    self._set_btn_prop(self.mark_btn, "active", "false")
                self._last_icon_sig = None
                self._refresh_top_icons()

        QTimer.singleShot(350, _clear)

    def toggle_replay_mode(self) -> None:
        if self._flashing_active:
            return
        if self.controller.replay_loading is not None:
            self.controller.cancel_replay_load()
            self._replay_bar_open = False
            self.replay_bar.hide()
            self._refresh_top_icons()
            self._sync_menu_states(force=True)
            return
        if self.controller.player is not None:
            self.controller.stop_source()
            self._replay_bar_open = False
            self.replay_bar.hide()
            if self._demo:
                self._start_demo_checked()
            self._refresh_top_icons()
            self._sync_menu_states(force=True)
            return
        self._replay_bar_open = not self._replay_bar_open
        if self._replay_bar_open:
            self.replay_bar.sync_empty()
            self.replay_bar.show()
        else:
            self.replay_bar.hide()
        self._refresh_top_icons()
        self._sync_menu_states(force=True)

    def start_csv_recording_dialog(self) -> None:
        if self._flashing_active:
            return
        if self.controller.player is not None:
            self.toasts.push("Stop replay before starting CSV recording")
            return
        if self.controller.recorder is not None:
            self.toasts.push("Recording already active; stop it before starting CSV")
            return
        logs_dir = self.resolved_logs_dir()
        try:
            logs_dir.mkdir(parents=True, exist_ok=True)
        except OSError:
            pass
        start_dir = self.dialog_dir("logs") or str(logs_dir)
        initial = str(Path(start_dir) / f"{default_recording_name(self.controller.clock)}.csv")
        chosen, selected_filter = QFileDialog.getSaveFileName(
            self,
            "Record CSV Log",
            initial,
            "CSV Logs (*.csv);;TSV Logs (*.tsv);;All files (*)",
        )
        if not chosen:
            return
        path = Path(chosen)
        filt_low = (selected_filter or "").lower()
        wants_tsv = "tsv" in filt_low
        wants_csv = "csv" in filt_low
        suffix_low = path.suffix.lower()
        if wants_tsv and suffix_low == ".csv":
            path = path.with_suffix(".tsv")
        elif wants_csv and suffix_low == ".tsv":
            path = path.with_suffix(".csv")
        elif suffix_low not in (".csv", ".tsv"):
            default_ext = ".tsv" if wants_tsv else ".csv"
            path = path.with_name(f"{path.name}{default_ext}")
        self.remember_dialog_dir("logs", path)
        if self.controller.start_recording(path, force=True):
            self._last_recording_path = path
            self.audio.play("rec_start")
            self.toasts.push(f"CSV recording started \u00b7 {path.name}")
        else:
            self.toasts.push(self.controller.record_status or f"CSV recording failed \u00b7 {path.name}")

    def open_replay_file_dialog(self) -> None:
        if self._flashing_active:
            return
        chosen, _ = QFileDialog.getOpenFileName(
            self,
            "Open Recording for Replay",
            self.dialog_dir("replay"),
            "Recordings (*.mlg *.trc *.csv *.tsv *.log);;All files (*)",
        )
        if chosen:
            path = Path(chosen)
            self.remember_dialog_dir("replay", path)
            self._last_recording_path = path
            self.controller.start_replay(path)

    def open_last_recording(self) -> None:
        if self._flashing_active:
            return
        if self._last_recording_path is not None and self._last_recording_path.exists():
            self.controller.start_replay(self._last_recording_path)

    def export_session_json(self) -> None:
        start_dir = self.dialog_dir("session")
        initial = str(Path(start_dir) / "nulz-session.json") if start_dir else "nulz-session.json"
        chosen, _ = QFileDialog.getSaveFileName(
            self,
            "Export Session Layout",
            initial,
            "Session JSON (*.json)",
        )
        if not chosen:
            return
        path = Path(chosen)
        if path.suffix.lower() != ".json":
            path = path.with_suffix(".json")
        self.remember_dialog_dir("session", path)
        payload = json.dumps(self._workspace.to_dict(), indent=2) + "\n"
        path.write_text(payload, encoding="utf-8")
        self.toasts.push(f"Exported session \u00b7 {path.name}")

    def import_session_json(self, *, confirm: bool = True) -> None:
        chosen, _ = QFileDialog.getOpenFileName(
            self,
            "Import Session Layout",
            self.dialog_dir("session"),
            "Session JSON (*.json);;All files (*)",
        )
        if not chosen:
            return
        self.remember_dialog_dir("session", chosen)
        try:
            data = json.loads(Path(chosen).read_text(encoding="utf-8"))
            ws = Workspace.from_dict(data, registry=self.widget_registry)
        except Exception as exc:
            QMessageBox.warning(self, "Import Session Failed", str(exc))
            return
        if confirm and self._workspace.tabs:
            if self.is_workspace_dirty():
                if not self.confirm_unsaved_workspace_changes(f'import "{Path(chosen).name}"'):
                    return
            else:
                ans = QMessageBox.question(
                    self,
                    "Import Session",
                    f'Replace the current workspace with "{Path(chosen).name}"?',
                    QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                    QMessageBox.StandardButton.No,
                )
                if ans != QMessageBox.StandardButton.Yes:
                    return
        self.commit_workspace(ws, notice=f"Imported session \u00b7 {Path(chosen).name}")
        self._set_active_session_baseline("", Path(chosen).stem, ws)

    def _on_replay_speed_changed(self, speed: float) -> None:
        if self.controller.player is not None:
            self.controller.player.set_speed(speed, self.controller.clock.monotonic())

    def _on_replay_seek(self, target: float) -> None:
        self.controller.replay_seek(target)

    # --- Workspace tab & widget actions ---

    def select_tab(self, tab_id: str) -> None:
        if tab_id == self._workspace.active_tab_id:
            return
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

    def delete_tab(self, tab_id: str, *, confirm: bool = False) -> None:
        target = next((t for t in self._workspace.tabs if t.id == tab_id), None)
        if target is None:
            return
        if confirm and target.widgets:
            ans = QMessageBox.question(
                self,
                "Delete Tab",
                f"Delete tab \"{target.name}\" and its {len(target.widgets)} widget(s)?",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No,
            )
            if ans != QMessageBox.StandardButton.Yes:
                return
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

    def toggle_widget_collapsed(self, widget_id: str) -> None:
        """Toggle a widget between collapsed header-only (h=1) and its restored height."""
        from nulz.workspace import compute_resize_layout

        active = self._workspace.active_tab
        if active is None:
            return
        target = next((w for w in active.widgets if w.id == widget_id), None)
        if target is None:
            return
        currently_collapsed = bool(target.options.get("collapsed", False))
        opts = copy.deepcopy(target.options)
        if not currently_collapsed:
            opts["expanded_h"] = max(2, int(target.h))
            opts["collapsed"] = True
            target_h = 1
        else:
            target_h = max(2, int(opts.get("expanded_h", 6)))
            opts["collapsed"] = False

        probe = WidgetSpec(
            id=target.id,
            type=target.type,
            title=target.title,
            ids=target.ids,
            x=target.x,
            y=target.y,
            w=target.w,
            h=target.h,
            options=opts,
        )
        initial_rects = {w.id: w.rect for w in active.widgets}
        widgets_with_probe = tuple(
            probe if w.id == widget_id else w for w in active.widgets
        )
        new_rects = compute_resize_layout(
            probe,
            target.w,
            target_h,
            initial_rects,
            widgets_with_probe,
        )
        if new_rects is None:
            return
        updated = tuple(
            WidgetSpec(
                id=w.id,
                type=w.type,
                title=w.title,
                ids=w.ids,
                x=new_rects[w.id].x,
                y=new_rects[w.id].y,
                w=new_rects[w.id].w,
                h=new_rects[w.id].h,
                options=copy.deepcopy(opts if w.id == widget_id else w.options),
            )
            for w in active.widgets
        )
        self._replace_active_tab_widgets(updated)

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

    def _on_widget_type_change_requested(self, widget_id: str, new_type: str) -> None:
        active = self._workspace.active_tab
        if active is None or not self.widget_registry.has(new_type):
            return
        updated: list[WidgetSpec] = []
        for w in active.widgets:
            if w.id != widget_id:
                updated.append(w)
                continue
            opts = copy.deepcopy(w.options)
            if new_type == "scale":
                opts["face"] = "scale"
            elif new_type == "instrument":
                opts["face"] = "history"
            updated.append(
                WidgetSpec(
                    id=w.id,
                    type=new_type,
                    title=w.title,
                    ids=w.ids,
                    x=w.x,
                    y=w.y,
                    w=w.w,
                    h=w.h,
                    options=opts,
                )
            )
        self._replace_active_tab_widgets(tuple(updated))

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
            if w_type is not None and (
                not w_type.requires_channels or w_type.max_channels == 0
            ):
                return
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

    def remove_widget(self, widget_id: str, *, confirm: bool = False) -> None:
        active = self._workspace.active_tab
        if active is None:
            return
        target = next((w for w in active.widgets if w.id == widget_id), None)
        if target is None:
            return
        if confirm:
            ans = QMessageBox.question(
                self,
                "Remove Widget",
                f'Remove widget "{target.title}" from tab "{active.name}"?',
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No,
            )
            if ans != QMessageBox.StandardButton.Yes:
                return
        self._replace_active_tab_widgets(tuple(w for w in active.widgets if w.id != widget_id))

    def register_default_workspace_hook(
        self, hook: Callable[[Workspace], Workspace]
    ) -> None:
        self._default_workspace_hooks.append(hook)

    def build_default_workspace(self) -> Workspace:
        default_preset = self.plugin_host.presets.default_preset()
        if default_preset is not None:
            ws = default_preset.workspace
        else:
            from nulz.workspace import neutral_default_workspace

            ws = neutral_default_workspace()
        for hook in self._default_workspace_hooks:
            ws = hook(ws)
        return ws

    def restore_default_workspace(self, *, confirm: bool = False) -> None:
        default_preset = self.plugin_host.presets.default_preset()
        default_id = default_preset.id if default_preset is not None else ""
        default_name = default_preset.name if default_preset is not None else "Default"
        if confirm:
            if self.is_workspace_dirty():
                if not self.confirm_unsaved_workspace_changes("restore the default session"):
                    return
            else:
                ans = QMessageBox.question(
                    self,
                    "Restore Default Session",
                    f"Replace the current workspace tabs, widgets, colors, and virtual parameters with the default {default_name} session?",
                    QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                    QMessageBox.StandardButton.No,
                )
                if ans != QMessageBox.StandardButton.Yes:
                    return
        default_ws = self.build_default_workspace()
        self.commit_workspace(
            default_ws,
            notice=f"Restored {default_name} session",
        )
        self._set_active_session_baseline(default_id, default_name, default_ws)

    # --- Docks, theme & dialogs ---

    def toggle_channel_catalog(self) -> None:
        self.dock_host.toggle_dock("channels")
        self._refresh_top_icons()
        self._sync_menu_states()

    def _on_dock_width_changed(self, _dock_id: str, _width: int) -> None:
        self.controller.store_settings(dock_widths=self.dock_host.dock_widths())

    def set_unit_system(self, unit_system: str) -> None:
        """Switch global display unit system ('metric' | 'imperial') across catalog and widgets."""
        self.controller.set_unit_system(unit_system)
        self._sync_workspace_ui()
        self._last_widget_paint_sig = None
        self._paint_active_widgets()
        self._sync_menu_states(force=True)
        label = "Imperial" if self.controller.settings.unit_system == "imperial" else "Metric"
        self.toasts.push(f"Display units \u00b7 {label}")

    def toggle_theme(self) -> None:
        name, _ = self.controller.toggle_theme()
        self.apply_theme_name(name)

    def toggle_health_footer(self) -> None:
        self.footer.set_expanded(not self.footer.expanded)
        self._sync_menu_states()

    def toggle_fps_overlay(self) -> None:
        enabled = not bool(self.controller.settings.show_fps_overlay)
        self.controller.store_settings(show_fps_overlay=enabled)
        self.fps_overlay.setVisible(enabled)
        if enabled:
            self.fps_overlay.reposition()
        self._sync_menu_states(force=True)

    def open_about_dialog(self) -> None:
        """Show the native About dialog with version and runtime details."""
        import PySide6

        py_ver = f"{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}"
        qt_ver = getattr(PySide6, "__version__", "")
        loaded_plugins = [
            html.escape(f"{rec.manifest.name} v{rec.manifest.version}")
            for rec in self.plugin_host.statuses()
            if rec.state == "loaded" and rec.manifest is not None
        ]
        plugins_html = (
            f"<p style='color:{self._theme.muted};'>Plugins: {', '.join(loaded_plugins)}</p>"
            if loaded_plugins
            else ""
        )
        QMessageBox.about(
            self,
            f"About {PRODUCT_NAME}",
            f"<h3>{PRODUCT_NAME}</h3>"
            f"<p>Version <b>v{__version__}</b></p>"
            "<p>Real-time CAN bus telemetry, replay analysis, and offline ECU ROM calibration workbench.</p>"
            f"{plugins_html}"
            f"<p style='color:{self._theme.muted};'>Python {py_ver} \u00b7 PySide6 {qt_ver}</p>",
        )

    def install_safety_state(self) -> InstallSafetyState:
        """Return active recording/flashing/live-session flags for update safety gating."""
        pending = tuple(getattr(self.controller, "_pending_resources", ()))
        pending_recording_io = any(
            getattr(origin, "resource", "") in {"mlg", "trc", "excerpt"}
            for origin in pending
        )
        pending_live_io = any(
            getattr(origin, "resource", "") in {"protocol", "external"}
            for origin in pending
        )
        bus_rec = getattr(self.controller, "bus_recording", None)
        bus_writer_active = bool(bus_rec.is_active()) if bus_rec is not None else False
        recording = (self.controller.recorder is not None) or bus_writer_active or pending_recording_io
        flashing = bool(self._flashing_active)
        worker_name = getattr(getattr(self.controller, "worker", None), "name", "")
        live_can = bool(
            self.controller.source_is_active()
            and self.controller.player is None
            and self.controller.replay_loading is None
            and worker_name != "replay-loader"
            and not self.controller.demo_source
        )
        retiring_live = bool(
            getattr(self.controller, "active_retiring_live_workers", lambda: ())()
        )
        live_protocols = bool(self.controller.active_protocol_sessions())
        live_sensors = bool(self.controller.active_external_sensors())
        return InstallSafetyState(
            recording=recording,
            flashing=flashing,
            live_connected=live_can or retiring_live or live_protocols or live_sensors or pending_live_io,
        )

    def _effective_qpa_platform(self, override: str | None = None) -> str | None:
        if override is not None:
            return override
        app = QApplication.instance()
        if app is not None:
            name = (app.platformName() or "").strip()
            if name:
                return name
        return None

    def _maybe_start_background_update_check(
        self,
        *,
        qpa_platform: str | None = None,
    ) -> bool:
        """Run a non-blocking startup or periodic update check when allowed."""
        if self.closed or self._active_update_dialog is not None or self._bg_update_in_flight:
            return False
        s = self.controller.settings
        if not should_run_background_check(
            auto_check_updates=bool(s.auto_check_updates),
            smoke_test=bool(self.plan.smoke_test),
            safety=self.install_safety_state(),
            qpa_platform=self._effective_qpa_platform(qpa_platform),
        ):
            return False
        self._bg_update_in_flight = True
        channel = s.update_channel
        skipped = s.skipped_version
        cancel_ev = self._update_cancel_event
        client_factory = self._update_client_factory
        bridge = self._update_bridge

        def _worker() -> None:
            result: UpdateCheckResult | None = None
            try:
                client = client_factory()
                result = client.check_for_updates(
                    channel=channel,
                    skipped_version=skipped,
                    cancel_event=cancel_ev,
                )
            except Exception:
                result = None
            finally:
                if not cancel_ev.is_set():
                    try:
                        bridge.check_finished.emit(result)
                    except RuntimeError:
                        pass
            if result is not None and not cancel_ev.is_set() and result.should_notify:
                try:
                    bridge.update_found.emit(result)
                except RuntimeError:
                    pass

        try:
            threading.Thread(
                target=_worker,
                name="nulz-bg-update-check",
                daemon=True,
            ).start()
        except Exception:
            self._bg_update_in_flight = False
            return False
        return True

    def _on_background_check_finished(self, result: object) -> None:
        self._bg_update_in_flight = False
        if self.closed or self._active_update_dialog is not None or not isinstance(result, UpdateCheckResult):
            return
        s = self.controller.settings
        if result.channel != s.update_channel:
            return
        if not result.update_available or result.latest is None:
            if self._available_update is not None or self.toasts.has_toast(UPDATE_TOAST_KEY):
                self._available_update = None
                self._notified_update_key = None
                self.toasts.dismiss(UPDATE_TOAST_KEY)
                self._sync_menu_states(force=True)

    def _reconcile_available_update(self) -> None:
        if self._available_update is None:
            self.toasts.dismiss(UPDATE_TOAST_KEY)
            self._notified_update_key = None
            return
        latest = self._available_update.latest
        s = self.controller.settings
        if (
            latest is None
            or not self._available_update.should_notify
            or self._available_update.channel != s.update_channel
            or (s.skipped_version and versions_equal(latest.version, s.skipped_version))
        ):
            self._available_update = None
            self._notified_update_key = None
            self.toasts.dismiss(UPDATE_TOAST_KEY)

    def _on_update_notification_clicked(self) -> None:
        if self.closed:
            return
        if self._active_update_dialog is not None:
            self.open_update_dialog(auto_check=None)
            return
        app = QApplication.instance()
        if app is not None and app.activeModalWidget() is not None:
            return
        self.open_update_dialog(auto_check=None)

    def _on_background_update_found(self, result: object) -> None:
        if self.closed or self._active_update_dialog is not None or not isinstance(result, UpdateCheckResult):
            return
        s = self.controller.settings
        if not s.auto_check_updates:
            return
        if not result.should_notify or result.latest is None:
            return
        if result.channel != s.update_channel:
            return
        if s.skipped_version and versions_equal(result.latest.version, s.skipped_version):
            return
        if check_install_safety(self.install_safety_state()):
            return
        self._available_update = result
        self._sync_menu_states(force=True)
        ver = result.latest.version
        notify_key = (result.channel, ver)
        if self._notified_update_key == notify_key:
            return
        self._notified_update_key = notify_key
        self.toasts.push(
            f"Update v{ver} available",
            persistent=True,
            toast_key=UPDATE_TOAST_KEY,
            action_label="Update",
            on_action=self._on_update_notification_clicked,
            dismiss_on_action=False,
        )
        self.notifier.notify(
            f"{PRODUCT_NAME} v{ver} available",
            "Click to view and install the update.",
            enabled=bool(self.controller.settings.agent.desktop_notifications),
            only_when_inactive=True,
            is_surface_visible=True,
            on_click=self._on_update_notification_clicked,
        )

    def _save_update_preferences(
        self,
        auto_check_updates: bool,
        update_channel: str,
        skipped_version: str,
    ) -> None:
        self.controller.store_settings(
            auto_check_updates=bool(auto_check_updates),
            update_channel=dashboard_settings.normalize_update_channel(update_channel),
            skipped_version=dashboard_settings.normalize_skipped_version(skipped_version),
        )
        self._reconcile_available_update()
        self._sync_menu_states(force=True)

    def confirm_close_for_update(self) -> bool:
        """Run window close-guards and unsaved-work prompts BEFORE spawning an update installer.

        Defers workspace discard and quit-guard bypass until the update hand-off succeeds so
        a failed installer launch never destroys unsaved work or weakens close guards.
        """
        self._pending_discard_workspace = False
        if self.closed or self._flashing_active:
            return False
        for guard in tuple(self._close_guards):
            if not guard():
                return False
        if self.is_workspace_dirty():
            if not self.confirm_unsaved_workspace_changes(
                "install the update and close the application",
                discard_reverts_workspace=False,
            ):
                return False
            if self.is_workspace_dirty():
                self._pending_discard_workspace = True
        return True

    def _apply_pending_workspace_discard(self) -> None:
        if not self._pending_discard_workspace:
            return
        self._pending_discard_workspace = False
        if self.closed or self._saved_workspace is None:
            return
        self._workspace = self._saved_workspace
        self.controller.store_settings(workspace=self._saved_workspace)
        self.controller.flush_settings(timeout=1.5)
        self._refresh_window_title()

    def _quit_for_update(self) -> None:
        app = QApplication.instance()
        if self.closed:
            if app is not None:
                app.quit()
            return
        if app is not None:
            for widget in list(app.topLevelWidgets()):
                if widget is self or not isinstance(widget, QDialog) or not widget.isVisible():
                    continue
                if isinstance(widget, SettingsDialog):
                    widget._committed = True
                try:
                    widget.reject()
                except RuntimeError:
                    pass
        self._apply_pending_workspace_discard()
        self._update_quit_approved = True
        self.close()
        if self.closed:
            if app is not None:
                app.quit()
        else:
            self._update_quit_approved = False

    def open_update_dialog(
        self,
        *,
        auto_check: bool | None = None,
        client: UpdateClient | None = None,
        initial_preferences: tuple[bool, str, str] | None = None,
        parent: QWidget | None = None,
    ) -> tuple[bool, bool]:
        """Open the operator-confirmed GitHub Releases update dialog.

        Returns ``(preferences_modified, quit_requested)``.
        """
        if self._active_update_dialog is not None:
            try:
                self._active_update_dialog.raise_()
                self._active_update_dialog.activateWindow()
            except RuntimeError:
                self._active_update_dialog = None
            else:
                return (False, False)

        s = self.controller.settings
        if initial_preferences is not None:
            auto_upd, channel, skipped = initial_preferences
        else:
            auto_upd = bool(s.auto_check_updates)
            channel = s.update_channel
            skipped = s.skipped_version

        initial: UpdateCheckResult | None = None
        if (
            self._available_update is not None
            and self._available_update.latest is not None
            and self._available_update.channel == channel
            and not (skipped and versions_equal(self._available_update.latest.version, skipped))
            and auto_check is not True
        ):
            initial = self._available_update
        should_start_check = (initial is None) if auto_check is None else bool(auto_check)

        dlg = UpdateDialog(
            auto_check_updates=bool(auto_upd),
            update_channel=channel,
            skipped_version=skipped,
            initial_result=initial,
            auto_start_check=should_start_check,
            client=client if client is not None else self._update_client_factory(),
            safety_provider=self.install_safety_state,
            on_save_preferences=self._save_update_preferences,
            on_confirm_quit=self.confirm_close_for_update,
            on_request_quit=None,
            parent=self if parent is None else parent,
        )
        self.toasts.dismiss(UPDATE_TOAST_KEY)
        self._active_update_dialog = dlg
        prefs_modified = False
        quit_requested = False
        try:
            dlg.exec()
            prefs_modified = bool(dlg.preferences_modified)
            quit_requested = bool(dlg.quit_requested)
            if not self.closed and not quit_requested:
                res = dlg.current_result
                if (
                    res is not None
                    and res.should_notify
                    and res.latest is not None
                    and res.channel == self.controller.settings.update_channel
                    and not versions_equal(res.latest.version, self.controller.settings.skipped_version)
                ):
                    self._available_update = res
                    self._notified_update_key = (res.channel, res.latest.version)
                elif (
                    res is not None
                    and res.channel == self.controller.settings.update_channel
                    and (not res.update_available or res.latest is None)
                ):
                    self._available_update = None
                    self._notified_update_key = None
                self._sync_menu_states(force=True)
        finally:
            self._active_update_dialog = None
            dlg.deleteLater()
            if not quit_requested:
                self._pending_discard_workspace = False
                self._update_quit_approved = False

        if quit_requested and not self.closed:
            self._apply_pending_workspace_discard()
            self._update_quit_approved = True
            QTimer.singleShot(0, self._quit_for_update)
        return (prefs_modified, quit_requested)

    def open_settings_dialog(
        self,
        *,
        section: str | int | None = None,
        parent: QWidget | None = None,
    ) -> bool:
        if self._flashing_active:
            return False
        prev_ui_scale = self.controller.settings.ui_scale
        dlg_ref: list[SettingsDialog] = []

        def _check_updates_from_settings() -> None:
            cur_prefs = dlg_ref[0].current_update_preferences() if dlg_ref else None
            prefs_modified, quit_req = self.open_update_dialog(
                auto_check=True,
                initial_preferences=cur_prefs,
                parent=dlg_ref[0] if dlg_ref else self,
            )
            if quit_req and dlg_ref:
                dlg_ref[0]._committed = True
                dlg_ref[0].reject()
                return
            if prefs_modified and dlg_ref:
                s = self.controller.settings
                dlg_ref[0].sync_update_preferences(
                    auto_check_updates=bool(s.auto_check_updates),
                    update_channel=s.update_channel,
                    skipped_version=s.skipped_version,
                )

        dlg = SettingsDialog(
            theme=self.controller.settings.theme,
            logs_dir=self.controller.settings.logs_dir,
            show_fps_overlay=self.controller.settings.show_fps_overlay,
            channel=self._channel,
            channel_label=self._cached_channel_display_label(),
            ack=self._ack,
            demo=self._demo,
            record_trc=self.controller.settings.record_trc,
            provider_id=self._transport_provider,
            interface=self._transport_interface,
            bitrate=self._bitrate,
            auto_connect=bool(self.controller.settings.auto_connect),
            transport_registry=self.controller.transport_registry,
            ui_rate=self.controller.settings.ui_rate,
            ui_scale=prev_ui_scale,
            unit_system=self.controller.settings.unit_system,
            sound_effects=self.controller.settings.sound_effects,
            sound_scheme=self.controller.settings.sound_scheme,
            sound_overrides=dict(self.controller.settings.sound_overrides),
            audio_player=self.audio,
            auto_check_updates=bool(self.controller.settings.auto_check_updates),
            update_channel=self.controller.settings.update_channel,
            skipped_version=self.controller.settings.skipped_version,
            toolbar_button_style=self.controller.settings.toolbar_button_style,
            dock_hover_open=bool(self.controller.settings.dock_hover_open),
            on_check_updates=_check_updates_from_settings,
            on_preview_appearance=lambda th, sc: self.apply_theme_name(th, ui_scale=sc),
            plugin_sections=self.settings_section_registry.all(),
            initial_section=section,
            parent=parent or self,
        )
        prev_demo = self._demo
        prev_conn = (
            self._transport_provider,
            self._transport_interface,
            self._channel,
            self._bitrate,
            self._ack,
        )
        dlg_ref.append(dlg)
        if dlg.exec() != dlg.DialogCode.Accepted or dlg.result_value is None or self.closed:
            return False
        res = dlg.result_value
        self._transport_provider = res.provider_id
        self._transport_interface = res.interface
        self._channel = res.channel
        if res.channel_label:
            if res.provider_id == "j2534":
                self._set_channel_display_label(res.provider_id, res.channel, res.channel_label)
            self._set_channel_display_label(res.interface, res.channel, res.channel_label)
        self._bitrate = res.bitrate
        self._ack = res.ack
        self._demo = res.demo

        if self._active_flash_dialog is not None:
            try:
                self._active_flash_dialog.sync_connection_settings(
                    provider_id=self._transport_provider,
                    interface=self._transport_interface,
                    channel=self._channel,
                    bitrate=self._bitrate,
                    channel_label=self._cached_channel_display_label(),
                )
            except RuntimeError:
                self._active_flash_dialog = None

        # Persist display/recording preferences and last adapter address (never TX/ACK/demo flags).
        self.controller.store_settings(
            theme=res.theme,
            logs_dir=res.logs_dir,
            show_fps_overlay=res.show_fps_overlay,
            record_trc=res.record_trc,
            ui_rate=res.ui_rate,
            ui_scale=res.ui_scale,
            unit_system=res.unit_system,
            sound_effects=res.sound_effects,
            sound_scheme=res.sound_scheme,
            sound_overrides=dict(res.sound_overrides),
            auto_connect=res.auto_connect,
            auto_check_updates=res.auto_check_updates,
            update_channel=res.update_channel,
            skipped_version=res.skipped_version,
            toolbar_button_style=res.toolbar_button_style,
            dock_hover_open=res.dock_hover_open,
            connection=dashboard_settings.ConnectionSettings(
                provider_id=res.provider_id,
                interface=res.interface,
                channel=res.channel,
                channel_label=res.channel_label,
                bitrate=res.bitrate,
            ),
        )
        self._apply_toolbar_button_style(res.toolbar_button_style)
        self.dock_host.set_hover_open(res.dock_hover_open)
        self._reconcile_available_update()
        self.controller.sync_workspace_runtime()
        self._sync_workspace_ui()
        self._last_widget_paint_sig = None
        self.audio.configure(
            enabled=bool(res.sound_effects),
            scheme=res.sound_scheme,
            overrides=res.sound_overrides,
        )
        self._apply_ui_rate(res.ui_rate)
        self.apply_theme_name(res.theme, ui_scale=res.ui_scale)
        self.fps_overlay.setVisible(res.show_fps_overlay)
        if res.show_fps_overlay:
            self.fps_overlay.reposition()

        if self._demo != prev_demo:
            if self._demo:
                self._start_demo_checked()
            else:
                self.controller.stop_source()
        elif (
            (
                self._transport_provider,
                self._transport_interface,
                self._channel,
                self._bitrate,
                self._ack,
            ) != prev_conn
            and self.controller.source_is_active()
            and not self._demo
            and self.controller.player is None
        ):
            ok_live, _err_live, _np, _ni = self.controller.validate_live_can_transport(
                self._transport_provider,
                self._transport_interface,
            )
            if ok_live:
                self._start_live_transport()
            else:
                self.controller.stop_source()
        self.toasts.push(
            f"Settings updated \u00b7 {res.theme.title()} {int(round(res.ui_scale * 100))}% \u00b7 {self._format_channel_display()}"
        )
        return True

    def open_dtc_manager_dialog(self) -> None:
        if self._flashing_active:
            return
        rom_plugin = getattr(self, "rom_plugin", None)
        rom_session = getattr(rom_plugin, "session", None)
        dlg_ref: list[DtcManagerDialog] = []

        def _open_conn_settings() -> bool:
            changed = self.open_settings_dialog(
                section="connection",
                parent=dlg_ref[0] if dlg_ref else self,
            )
            if changed and dlg_ref:
                dlg_ref[0].sync_connection_settings(
                    provider_id=self._transport_provider,
                    interface=self._transport_interface,
                    channel=self._channel,
                    bitrate=self._bitrate,
                    channel_label=self._cached_channel_display_label(),
                )
            return changed

        dlg = DtcManagerDialog(
            self.controller,
            rom_session=rom_session,
            transport_registry=self.plugin_host.transports,
            protocol_registry=self.plugin_host.protocols,
            diagnostics_registry=self.plugin_host.diagnostics,
            default_transport_provider=self._transport_provider,
            default_interface=self._transport_interface,
            default_channel=self._channel,
            default_channel_label=self._cached_channel_display_label(),
            default_bitrate=self._bitrate,
            default_reset_channel=bool(getattr(self.controller, "reset_channel", False)),
            live_bus_conflict_provider=self._flash_bus_conflict_reason,
            on_disconnect_live_bus=self._disconnect_live_bus_for_flashing,
            on_open_connection_settings=_open_conn_settings,
            parent=self,
        )
        dlg_ref.append(dlg)
        try:
            dlg.exec()
        finally:
            dlg.deleteLater()

    def open_ecu_tools_dialog(self) -> None:
        if self._flashing_active:
            return
        dlg = EcuToolsDialog(self.controller, parent=self)
        try:
            dlg.exec()
        finally:
            dlg.deleteLater()

    def open_protocol_info_dialog(self) -> None:
        if self._flashing_active:
            return
        dlg = ProtocolInfoDialog(
            self.controller,
            channel=self._format_channel_display() or self._channel,
            ack=self._ack,
            bitrate=self._bitrate,
            on_open_settings=lambda: self.open_settings_dialog(section="connection"),
            plugin_contributors=tuple(self._protocol_info_contributors),
            parent=self,
        )
        dlg.exec()

    def _store_plugin_toggle_state(
        self,
        disabled_ids: tuple[str, ...],
        enabled_ids: tuple[str, ...] | None = None,
    ) -> None:
        norm_disabled = tuple(dict.fromkeys(str(x).strip().lower() for x in disabled_ids if str(x).strip()))
        changes: dict[str, Any] = {"disabled_plugins": norm_disabled}
        if enabled_ids is not None:
            norm_enabled = tuple(
                dict.fromkeys(
                    str(x).strip().lower()
                    for x in enabled_ids
                    if str(x).strip() and str(x).strip().lower() not in norm_disabled
                )
            )
            self._enabled_plugins_cache = norm_enabled
            if hasattr(self.controller.settings, "enabled_plugins"):
                changes["enabled_plugins"] = norm_enabled
        self.controller.store_settings(**changes)

    def _plugin_update_safety_check(self) -> list[str]:
        safety = self.install_safety_state()
        reasons: list[str] = []
        if safety.flashing:
            reasons.append("ECU flashing is in progress")
        if safety.recording:
            reasons.append("telemetry recording is active")
        if safety.live_connected:
            reasons.append("live CAN/diagnostic connection is active")
        return reasons

    def _reload_plugins_live(
        self,
        disabled_ids: tuple[str, ...],
        enabled_ids: tuple[str, ...] | None = None,
    ) -> None:
        cli_disabled = tuple(
            str(x).strip().lower()
            for x in getattr(self.plan, "disabled_plugins", ())
            if str(x).strip()
        )
        effective_disabled = tuple(dict.fromkeys((*disabled_ids, *cli_disabled)))
        base_enabled = (
            enabled_ids
            if enabled_ids is not None
            else getattr(self.controller.settings, "enabled_plugins", self._enabled_plugins_cache)
        )
        effective_enabled = tuple(
            dict.fromkeys(
                str(x).strip().lower()
                for x in base_enabled
                if str(x).strip() and str(x).strip().lower() not in effective_disabled
            )
        )
        self._enabled_plugins_cache = effective_enabled
        self.plugin_host.load_core(
            include_entry_points=True,
            plugin_dirs=self._plugin_dirs,
            disabled_ids=effective_disabled,
            enabled_ids=effective_enabled,
        )
        self.plugin_host.load_ui(self)
        self.mount_plugin_ui_contributions()
        rom_plugin = getattr(self, "rom_plugin", None)
        refresh_defs = getattr(rom_plugin, "refresh_plugin_definitions", None)
        if callable(refresh_defs):
            refresh_defs()
        self.controller.sync_workspace_runtime()
        on_reloaded = getattr(rom_plugin, "on_plugins_reloaded", None)
        if callable(on_reloaded):
            on_reloaded()
        self._sync_workspace_ui()

    def _set_flashing_active(self, active: bool) -> None:
        new_val = bool(active)
        if self._flashing_active == new_val:
            return
        self._flashing_active = new_val
        if new_val:
            agent_plugin = getattr(self, "agent_plugin", None)
            bridge = getattr(agent_plugin, "bridge", None)
            if bridge is not None:
                try:
                    bridge.can_tx_gate().revoke_session_grants()
                except Exception:
                    pass
        # Immediately update top-bar controls without waiting for the 250 ms paint tick.
        self._sync_topbar_button_states()
        self._sync_menu_states(force=True)

    def _flash_bus_conflict_reason(self) -> str:
        safety = self.install_safety_state()
        reasons: list[str] = []
        if safety.live_connected:
            reasons.append("active live CAN/diagnostic connection")
        if safety.recording:
            reasons.append("active telemetry recording")
        rom_plugin = getattr(self, "rom_plugin", None)
        lt = getattr(rom_plugin, "live_tuning", None)
        if lt is not None and getattr(lt, "armed", False):
            reasons.append("active Live Edit session")
        return ", ".join(reasons)

    def _disconnect_live_bus_for_flashing(self) -> None:
        rom_plugin = getattr(self, "rom_plugin", None)
        lt = getattr(rom_plugin, "live_tuning", None)
        if lt is not None and getattr(lt, "armed", False):
            try:
                rom_plugin.disarm_live_tuning(revert=False, interactive=False)
            except Exception:
                pass
        worker = getattr(self.controller, "worker", None)
        self.controller.stop_all_protocol_sessions()
        self.controller.stop_all_external_sensors()
        bus_rec = getattr(self.controller, "bus_recording", None)
        if bus_rec is not None and bus_rec.is_active():
            try:
                bus_rec.stop()
            except Exception:
                pass
        if self.controller.source_is_active() or self.controller.recorder is not None:
            self.controller.stop_source()
        deadline = time.monotonic() + 2.0
        workers_to_join: list[Any] = []
        if worker is not None:
            workers_to_join.append(worker)
        for rw in getattr(self.controller, "active_retiring_live_workers", lambda: ())():
            if rw not in workers_to_join:
                workers_to_join.append(rw)
        for th in workers_to_join:
            if getattr(th, "is_alive", lambda: False)():
                rem = max(0.05, deadline - time.monotonic())
                try:
                    th.join(timeout=rem)
                except Exception:
                    pass
        if bus_rec is not None:
            writers: list[Any] = []
            cur_w = getattr(bus_rec, "writer", None)
            if cur_w is not None:
                writers.append(cur_w)
            writers.extend(tuple(getattr(bus_rec, "retiring", ())))
            for w in writers:
                done_ev = getattr(w, "done", None)
                if done_ev is not None and not done_ev.is_set():
                    rem = max(0.05, deadline - time.monotonic())
                    try:
                        done_ev.wait(timeout=rem)
                    except Exception:
                        pass
        try:
            self.controller.drain_until_idle(timeout=max(0.1, deadline - time.monotonic()))
        except Exception:
            pass
        self._sync_menu_states(force=True)
        still_alive = [
            th for th in workers_to_join if getattr(th, "is_alive", lambda: False)()
        ]
        if still_alive:
            raise RuntimeError(
                "live CAN/telemetry worker thread did not stop within timeout; adapter may still be busy"
            )
        if bus_rec is not None and bus_rec.is_active():
            raise RuntimeError("raw CAN TRC recording writer is still flushing to disk")

    def open_flash_dialog(self) -> None:
        existing = getattr(self, "_active_flash_dialog", None)
        if existing is not None:
            try:
                existing.raise_()
                existing.activateWindow()
            except RuntimeError:
                self._active_flash_dialog = None
            else:
                return
        if self._flashing_active:
            return

        from nulz.qt_ui.dialogs.flash_dialog import FlashDialog

        rom_plugin = getattr(self, "rom_plugin", None)
        rom_session = getattr(rom_plugin, "session", None)
        active_bytes: bytes | None = None
        active_original_bytes: bytes | None = None
        active_def = None
        active_label = ""
        active_dirty = False
        active_mirror_mismatches = 0
        if rom_session is not None:
            active_bytes = bytes(rom_session.working)
            orig = getattr(rom_session, "stock_bytes", None)
            if orig is None:
                orig = getattr(rom_session, "original", None)
            if orig is not None:
                active_original_bytes = bytes(orig)
            active_def = rom_session.definition
            active_dirty = bool(rom_session.is_dirty)
            active_mirror_mismatches = len(rom_session.check_mirror_parity(source="current"))
            dirty_suffix = " (unsaved edits)" if active_dirty else ""
            active_label = f"{rom_session.definition.rom_id.xmlid} (active editor ROM{dirty_suffix})"

        def _resolve_rom_def(data: bytes):
            rp = getattr(self, "rom_plugin", None)
            pack = getattr(rp, "pack", None)
            if pack is not None:
                return pack.match_image(data)
            return None

        def _on_rom_read(_data: bytes, saved_path: Path | None) -> None:
            if saved_path is None:
                raise RuntimeError("no readback file path available to open")
            rp = getattr(self, "rom_plugin", None)
            if rp is None or getattr(rp, "pack", None) is None:
                raise RuntimeError("ROM Editor plugin or definition pack is not loaded")
            rp.open_rom(
                saved_path,
                persist=False,
                reveal_dock=True,
                interactive=False,
                reuse_existing=False,
            )

        rom_pack = getattr(rom_plugin, "pack", None)
        flash_dlg_ref: list[FlashDialog] = []
        dlg = FlashDialog(
            self.plugin_host.flash_providers,
            checksum_registry=self.plugin_host.checksums,
            transport_registry=self.plugin_host.transports,
            default_transport_provider=self._transport_provider,
            default_channel=self._channel,
            default_channel_label=self._cached_channel_display_label(),
            default_interface=self._transport_interface,
            default_bitrate=self._bitrate,
            default_reset_channel=bool(getattr(self.controller, "reset_channel", False)),
            active_rom_bytes=active_bytes,
            active_rom_original_bytes=active_original_bytes,
            active_rom_definition=active_def,
            active_rom_session=rom_session,
            active_rom_label=active_label,
            active_rom_dirty=active_dirty,
            active_rom_mirror_mismatches=active_mirror_mismatches,
            on_active_rom_changed=getattr(rom_plugin, "_on_rom_edited", None),
            rom_definition_resolver=_resolve_rom_def,
            supersessions=rom_pack.supersessions if rom_pack is not None else None,
            live_bus_conflict_provider=self._flash_bus_conflict_reason,
            on_disconnect_live_bus=self._disconnect_live_bus_for_flashing,
            on_open_connection_settings=lambda: self.open_settings_dialog(
                section="connection",
                parent=flash_dlg_ref[0] if flash_dlg_ref else self,
            ),
            on_flashing_active_changed=self._set_flashing_active,
            on_rom_read=_on_rom_read,
            get_dir=self.dialog_dir,
            remember_dir=self.remember_dialog_dir,
            parent=self,
        )
        flash_dlg_ref.append(dlg)
        self._active_flash_dialog = dlg
        try:
            dlg.exec()
        finally:
            self._active_flash_dialog = None
            dlg.cleanup_signals()
            if not dlg.has_deferred_worker_cleanup:
                self._set_flashing_active(False)
            dlg.deleteLater()

    def open_plugins_dialog(self) -> None:
        if self._flashing_active:
            return
        from nulz.qt_ui.dialogs.plugins_dialog import PluginManagerDialog

        dlg = PluginManagerDialog(
            self.plugin_host,
            plugins_dir=self._plugins_dir,
            plugin_dirs=self._plugin_dirs,
            disabled_plugins=self.controller.settings.disabled_plugins,
            enabled_plugins=getattr(
                self.controller.settings, "enabled_plugins", self._enabled_plugins_cache
            ),
            cli_disabled_plugins=getattr(self.plan, "disabled_plugins", ()),
            on_disabled_changed=lambda ids: self._store_plugin_toggle_state(ids),
            on_toggle_state_changed=self._store_plugin_toggle_state,
            on_reload_plugins=self._reload_plugins_live,
            safety_check=self._plugin_update_safety_check,
            include_prereleases=(
                getattr(self.controller.settings, "update_channel", "stable")
                == "prerelease"
            ),
            get_dir=self.dialog_dir,
            remember_dir=self.remember_dialog_dir,
            parent=self,
        )
        try:
            dlg.exec()
        finally:
            dlg.deleteLater()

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
        dlg = ExportLoopDialog(
            self.controller,
            default_dir=self.dialog_dir("export_loop"),
            parent=self,
        )
        if dlg.exec() == dlg.DialogCode.Accepted and dlg.exported_path is not None:
            self.remember_dialog_dir("export_loop", dlg.exported_path)
            self.toasts.push(f"Exporting loop \u00b7 {dlg.exported_path.name}")

    def open_presets_dialog(self) -> None:
        def _load_imported(ws: Workspace, name: str) -> None:
            self.commit_workspace(ws, notice=f"Loaded session · {name}")
            self._set_active_session_baseline("", Path(name).stem, ws)

        def _on_renamed(old_id: str, renamed: SessionPreset) -> None:
            if self._active_preset_id == old_id:
                self._active_preset_id = renamed.id
                self._active_preset_name = renamed.name
                self.controller.store_settings(
                    active_preset_id=renamed.id,
                    active_preset_name=renamed.name,
                )
                self._refresh_window_title()

        def _on_deleted(deleted: SessionPreset) -> None:
            if self._active_preset_id == deleted.id:
                self._active_preset_id = ""
                self._active_preset_name = ""
                self.controller.store_settings(
                    active_preset_id="",
                    active_preset_name="",
                )
                self._refresh_window_title()

        dlg = PresetsDialog(
            current_workspace=self._workspace,
            user_presets=self.controller.settings.presets,
            widget_registry=self.widget_registry,
            on_load_workspace=_load_imported,
            on_load_preset=self._apply_loaded_session_preset,
            builtin_presets=self.plugin_host.presets.all_presets(),
            on_presets_changed=lambda presets: self.controller.store_settings(presets=presets),
            active_preset_id=self._active_preset_id,
            active_preset_name=self._active_preset_name,
            is_dirty=self.is_workspace_dirty(),
            on_confirm_switch=lambda target: self.confirm_unsaved_workspace_changes(
                f'switch to "{target}"'
            ),
            on_preset_saved=lambda preset: self._set_active_session_baseline(
                preset.id, preset.name, preset.workspace
            ),
            on_preset_renamed=_on_renamed,
            on_preset_deleted=_on_deleted,
            get_dir=self.dialog_dir,
            remember_dir=self.remember_dialog_dir,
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
        rom_tables: list[tuple[str, str, str]] = []
        rom_plugin = getattr(self, "rom_plugin", None)
        rom_session = getattr(rom_plugin, "session", None)
        if rom_session is not None:
            for tbl in rom_session.definition.tables:
                if tbl.is_3d:
                    rom_tables.append((tbl.id, tbl.name, "3D"))
                elif tbl.is_2d:
                    rom_tables.append((tbl.id, tbl.name, "2D"))

        def _pick_inline_color(ch_key: str) -> str | None:
            self.open_channel_color_picker(ch_key)
            if self.controller.catalog is None:
                return None
            return assign_workspace_colors(
                self._workspace.tabs,
                self.controller.catalog,
                color_mode=self._workspace.color_mode,
                overrides=self._workspace.colors,
            ).effective.get(ch_key)

        dlg = WidgetEditorDialog(
            widget=target,
            catalog=self.controller.catalog,
            widget_registry=self.widget_registry,
            colors=colors,
            theme=self._theme,
            rom_tables=rom_tables,
            on_pick_color=_pick_inline_color,
            parent=self,
        )
        if dlg.exec() != dlg.DialogCode.Accepted:
            return
        if target is not None and dlg.action_taken == "duplicate":
            self.duplicate_widget(target.id)
            return
        if target is not None and dlg.action_taken == "remove":
            self.remove_widget(target.id, confirm=True)
            return
        if dlg.result_spec is None:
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
        base_catalog = self.controller.base_catalog()
        if base_catalog is None:
            return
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
        spec = self.controller.catalog.get(channel_key)
        raw_val = self.controller.metric_value(channel_key)
        preview = ""
        if raw_val is not None:
            if isinstance(raw_val, (int, float)):
                digits = spec.digits if spec is not None else 2
                txt = f"{raw_val:.0f}" if digits <= 0 else f"{raw_val:.{digits}f}"
            else:
                txt = str(raw_val)
            unit = f" {spec.unit}" if (spec is not None and spec.unit) else ""
            preview = f"{txt}{unit}"
        dlg = ColorPickerDialog(
            channel_label=self.controller.catalog.label_for(channel_key),
            current_override=self._workspace.colors.get(channel_key),
            auto_spec=assignment.auto.get(channel_key, "neutral"),
            value_preview=preview,
            on_open_all_colors=self.open_colors_dialog,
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

    def showEvent(self, event) -> None:
        super().showEvent(event)
        if self.controller.settings.show_fps_overlay:
            self.fps_overlay.show()
            self.fps_overlay.reposition()
            QTimer.singleShot(0, self.fps_overlay.reposition)

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        self.toasts.reposition()
        self.fps_overlay.reposition()

    def completed_groups(self) -> int:
        return self.controller.completed_groups()

    def shutdown(self) -> None:
        if self.closed:
            return
        self.closed = True
        app = QApplication.instance()
        if app is not None:
            app.removeEventFilter(self)
        self._pump_timer.stop()
        self._paint_timer.stop()
        self._bg_update_timer.stop()
        self._periodic_update_timer.stop()
        self._bg_update_in_flight = False
        self._update_cancel_event.set()
        try:
            self._update_bridge.update_found.disconnect()
        except (RuntimeError, TypeError):
            pass
        try:
            self._update_bridge.check_finished.disconnect()
        except (RuntimeError, TypeError):
            pass
        self.save_window_layout()
        app = QApplication.instance()
        if app is not None:
            try:
                app.aboutToQuit.disconnect(self.save_window_layout)
            except (RuntimeError, TypeError):
                pass
        self.notifier.shutdown()
        for listener in tuple(self._shutdown_listeners):
            listener()
        if hasattr(self, "dock_host"):
            self.dock_host.shutdown()
        self.controller.request_close()
        self.controller.drain_until_idle(timeout=2.0)

    def closeEvent(self, event) -> None:
        if not self.closed:
            if self._flashing_active:
                if hasattr(self, "toasts"):
                    self.toasts.push("Cannot close while ECU flashing is active.")
                event.ignore()
                return
            if self._update_quit_approved:
                self._apply_pending_workspace_discard()
            else:
                for guard in tuple(self._close_guards):
                    if not guard():
                        event.ignore()
                        return
                if self.is_workspace_dirty():
                    if not self.confirm_unsaved_workspace_changes(
                        "close the application",
                        discard_reverts_workspace=True,
                    ):
                        event.ignore()
                        return
        self.shutdown()
        super().closeEvent(event)
