"""Main PySide6 workbench window: menu bar, icon top bar, docks, grid, replay bar, and footer."""

from __future__ import annotations

import contextlib
import threading
from pathlib import Path
from typing import TYPE_CHECKING, Any

from PySide6.QtCore import Qt, QTimer
from PySide6.QtWidgets import QApplication, QMainWindow, QMenu, QWidget

from nulz import PLUGIN_DIR_NAME
from nulz import presets as dashboard_presets
from nulz import settings as dashboard_settings
from nulz._github_releases import ReleaseETagCache
from nulz.audio import AudioCuePlayer
from nulz.controller import DashboardController, ViewSnapshot
from nulz.plugins import PluginHost, create_plugin_host
from nulz.qt_ui._shell_bus_hooks import UiBusHooks
from nulz.qt_ui._shell_dialogs import _ShellDialogsMixin
from nulz.qt_ui._shell_flash import _ShellFlashMixin
from nulz.qt_ui._shell_layout import _ShellLayoutMixin
from nulz.qt_ui._shell_modeless import close_modeless_tool_dialogs
from nulz.qt_ui._shell_plugins import _ShellPluginsMixin
from nulz.qt_ui._shell_runtime import _ShellRuntimeMixin
from nulz.qt_ui._shell_sessions import (
    _ShellSessionsMixin,
    workspace_content_snapshot,
)
from nulz.qt_ui._shell_updates import (
    PERIODIC_UPDATE_CHECK_INTERVAL_MS,
    UPDATE_TOAST_KEY,
    _BackgroundUpdateBridge,
    _ShellUpdatesMixin,
)
from nulz.qt_ui._shell_workspace import _ShellWorkspaceMixin
from nulz.qt_ui.grid import WidgetFactoryRegistry
from nulz.qt_ui.icons import render_app_icon
from nulz.qt_ui.notifications import DesktopNotifier
from nulz.qt_ui.services import WorkbenchServices
from nulz.qt_ui.theme import ThemeTokens, ensure_fusion_style, theme_tokens
from nulz.qt_ui.ui_ids import set_ui_id
from nulz.qt_ui.widgets import register_telemetry_widgets

if TYPE_CHECKING:
    from collections.abc import Callable

    from PySide6.QtGui import QAction, QCloseEvent, QResizeEvent, QShowEvent
    from PySide6.QtWidgets import QToolBar

    from nulz.cli import LaunchDashboard
    from nulz.extensions import DockRegistry, MenuRegistry, WidgetRegistry
    from nulz.plugins.catalog import PluginUpdateInfo
    from nulz.qt_ui.agent.plugin import AgentWorkbenchPlugin
    from nulz.qt_ui.dialogs import (
        DtcManagerDialog,
        EcuToolsDialog,
        ServiceFunctionsDialog,
        SettingsDialog,
        UpdateDialog,
    )
    from nulz.qt_ui.dialogs.flash_dialog import FlashDialog
    from nulz.qt_ui.dialogs.plugins_dialog import PluginManagerDialog
    from nulz.qt_ui.rom.plugin import RomWorkbenchPlugin
    from nulz.qt_ui.rom_builder.dialog import RomBuilderDialog
    from nulz.qt_ui.services import DialogService, PluginCatalogService, UpdateService
    from nulz.updater import UpdateCheckResult
    from nulz.workspace import WidgetSpec, Workspace

_workspace_content_snapshot = workspace_content_snapshot

__all__ = [
    "PERIODIC_UPDATE_CHECK_INTERVAL_MS",
    "UPDATE_TOAST_KEY",
    "DashboardMainWindow",
    "_BackgroundUpdateBridge",
    "_workspace_content_snapshot",
]


class DashboardMainWindow(
    _ShellLayoutMixin,
    _ShellPluginsMixin,
    _ShellRuntimeMixin,
    _ShellSessionsMixin,
    _ShellWorkspaceMixin,
    _ShellUpdatesMixin,
    _ShellFlashMixin,
    _ShellDialogsMixin,
    QMainWindow,
):
    """Main PySide6 workbench window with full extension registries for widgets, docks, menus."""

    def __init__(  # noqa: PLR0913
        self,
        plan: LaunchDashboard,
        *,
        controller: DashboardController | None = None,
        plugin_host: PluginHost | None = None,
        widget_registry: WidgetRegistry | None = None,
        dock_registry: DockRegistry | None = None,
        menu_registry: MenuRegistry | None = None,
        factory_registry: WidgetFactoryRegistry | None = None,
        widget_editor_opener: Callable[[WidgetSpec | None], None] | None = None,
        virtuals_dialog_opener: Callable[[], None] | None = None,
        colors_dialog_opener: Callable[[], None] | None = None,
        services: WorkbenchServices | None = None,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        ensure_fusion_style()
        set_ui_id(self, "shell.window")
        self._base_services: WorkbenchServices = (
            services if services is not None else WorkbenchServices()
        )
        self._service_overrides: list[tuple[int, dict[str, Any]]] = []
        self._service_override_seq: int = 0
        self._services: WorkbenchServices = self._base_services
        self.plan = plan
        self.closed = False
        self._bitrate: int = int(plan.bitrate)
        self._ack: bool = not plan.listen_only
        self._demo: bool = bool(plan.demo)
        self._connect_mode: str = "can"
        self._connect_target_id: str = ""
        self._pending_record_path: Path | None = None
        self._diag_polling_menu: QMenu | None = None
        raw_demo_src = getattr(plan, "demo_source", None)
        self._demo_source: str = (
            str(raw_demo_src).strip().lower() or "auto" if raw_demo_src is not None else "auto"
        )
        self._channel_display_labels: dict[tuple[str, str], str] = {}
        self._session_started_mono: float | None = None
        self._record_started_mono: float | None = None
        self.rom_plugin: RomWorkbenchPlugin | None = None
        self.agent_plugin: AgentWorkbenchPlugin | None = None
        self._init_active_dialog_slots()

        self._init_connection_and_controller(
            plan,
            controller=controller,
            plugin_host=plugin_host,
        )
        if hasattr(self.controller, "watch_manager"):
            self.controller.watch_manager.set_ecu_identity_resolver(self._resolve_rom_ecu_identity)
        self._init_registries(
            widget_registry=widget_registry,
            dock_registry=dock_registry,
            menu_registry=menu_registry,
            factory_registry=factory_registry,
            widget_editor_opener=widget_editor_opener,
            virtuals_dialog_opener=virtuals_dialog_opener,
            colors_dialog_opener=colors_dialog_opener,
        )
        self._init_runtime_state(plan)

        self._refresh_window_title()
        with contextlib.suppress(RuntimeError):
            self.setWindowIcon(render_app_icon())
        self.resize(1366, 768)

        self._build_ui()
        self._build_menubar()
        set_ui_id(self.menuBar(), "menu.bar")
        self.plugin_host.load_ui(self)
        self.mount_plugin_ui_contributions()
        self._install_shortcuts()
        self.apply_theme_name(
            self.controller.settings.theme,
            ui_scale=self.controller.settings.ui_scale,
        )
        self._sync_workspace_ui()
        self._start_timers_and_source()

    def _init_active_dialog_slots(self) -> None:
        self._active_flash_dialog: FlashDialog | None = None
        self._active_rom_builder_dialog: RomBuilderDialog | None = None
        self._rom_builder_worker_active: bool = False
        self._rom_builder_active_workers: set[int] = set()
        self._active_settings_dialog: SettingsDialog | None = None
        self._active_dtc_dialog: DtcManagerDialog | None = None
        self._active_ecu_tools_dialog: EcuToolsDialog | None = None
        self._active_service_functions_dialog: ServiceFunctionsDialog | None = None
        self._last_diag_dialog_session_sig: tuple[object, ...] | None = None
        self._last_ecu_identity_sig: tuple[int, int] | None = None
        self._last_dock_catalog_sig: tuple[object, ...] | None = None

    def _rebuild_services(self) -> None:
        eff = self._base_services
        for _token, layer in self._service_overrides:
            eff = eff.with_overrides(**layer)
        self._services = eff
        if hasattr(self, "_bg_update_seq"):
            self._invalidate_background_update_check()
        etag_cache = getattr(self, "_release_etag_cache", None)
        if etag_cache is not None:
            etag_cache.clear()
            self._release_etag_cache = ReleaseETagCache()
        plugin_updates = getattr(self, "_available_plugin_updates", None)
        if isinstance(plugin_updates, dict):
            plugin_updates.clear()
        if hasattr(self, "_plugin_updates_channel"):
            self._plugin_updates_channel = ""

    def configure_services(self, services: WorkbenchServices) -> None:
        """Replace the base injectable UI-layer services bundle used by this window."""
        if not isinstance(services, WorkbenchServices):
            msg = f"services must be a WorkbenchServices instance, got {type(services).__name__}"
            raise TypeError(msg)
        self._base_services = services
        self._rebuild_services()

    def override_services(
        self,
        *,
        dialogs: DialogService | None = None,
        plugin_catalog: PluginCatalogService | None = None,
        updates: UpdateService | None = None,
    ) -> Callable[[], None]:
        """Push a layered service override and return an idempotent undo callback."""
        layer: dict[str, Any] = {}
        if dialogs is not None:
            layer["dialogs"] = dialogs
        if plugin_catalog is not None:
            layer["plugin_catalog"] = plugin_catalog
        if updates is not None:
            layer["updates"] = updates
        if not layer:
            return lambda: None
        self._service_override_seq += 1
        token = self._service_override_seq
        self._service_overrides.append((token, layer))
        self._rebuild_services()
        removed = False

        def _undo() -> None:
            nonlocal removed
            if removed:
                return
            removed = True
            self._service_overrides = [
                entry for entry in self._service_overrides if entry[0] != token
            ]
            self._rebuild_services()

        return _undo

    def _apply_saved_connection_defaults(
        self,
        plan: LaunchDashboard,
        saved_conn: dashboard_settings.ConnectionSettings,
    ) -> None:
        transport_explicit = bool(getattr(plan, "transport_explicit", False))
        channel_explicit = bool(getattr(plan, "channel_explicit", False))
        bitrate_explicit = bool(getattr(plan, "bitrate_explicit", False))
        if not transport_explicit and saved_conn.provider_id:
            self._transport_provider: str = saved_conn.provider_id
        else:
            self._transport_provider = str(getattr(plan, "transport", "") or "").strip().lower()
        self._transport_interface: str = (
            "pcan"
            if self._transport_provider == "python-can"
            else (
                "can"
                if self._transport_provider in {"j2534", "sm2", "gs_usb"}
                else ("kline" if self._transport_provider == "serial-kline" else "")
            )
        )
        self._transport_options: dict[str, Any] = {}
        self._channel: str = (
            plan.channel
            if (channel_explicit or self._transport_provider == "python-can")
            else ("0" if self._transport_provider in {"sm2", "gs_usb"} else "")
        )
        if saved_conn.provider_id and saved_conn.provider_id != self._transport_provider:
            return
        if (
            transport_explicit
            and not saved_conn.provider_id
            and self._transport_provider != "python-can"
        ):
            return
        if saved_conn.interface:
            fixed_ifaces = {
                "sm2": "can",
                "j2534": "can",
                "gs_usb": "can",
                "serial-kline": "kline",
            }
            self._transport_interface = fixed_ifaces.get(
                self._transport_provider, saved_conn.interface
            )
        if not channel_explicit and saved_conn.channel:
            self._channel = saved_conn.channel
            if saved_conn.channel_label and self._transport_provider in {"j2534", "sm2", "gs_usb"}:
                self._set_channel_display_label(
                    self._transport_provider, self._channel, saved_conn.channel_label
                )
        if not bitrate_explicit and saved_conn.bitrate > 0:
            self._bitrate = int(saved_conn.bitrate)
        if saved_conn.options:
            self._transport_options = dict(saved_conn.options)
        if not plan.listen_only:
            self._ack = not bool(saved_conn.listen_only)
        self._restore_saved_connect_mode(saved_conn)

    def _restore_saved_connect_mode(
        self,
        saved_conn: dashboard_settings.ConnectionSettings,
    ) -> None:
        if saved_conn.connect_mode == "protocol":
            self._connect_mode = "protocol"
            self._connect_target_id = saved_conn.connect_target_id
        else:
            self._connect_mode = "can"
            self._connect_target_id = ""

    def _resolve_rom_ecu_identity(self) -> dict[str, Any]:
        rom_sess = self.rom_plugin.session if self.rom_plugin is not None else None
        if rom_sess is None:
            return {}
        rid = rom_sess.definition.rom_id
        out: dict[str, Any] = {}
        xmlid = str(getattr(rid, "xmlid", "") or "").strip()
        memmodel = str(getattr(rid, "memmodel", "") or "").strip()
        if xmlid:
            out["rom_id"] = xmlid
        if memmodel:
            out["mcu"] = memmodel
        return out

    def _resolve_default_transport_interface(self) -> None:
        """Fill a missing transport interface from the active provider in the registry."""
        if self._transport_interface:
            return
        pid = (self._transport_provider or "").strip().lower()
        if not pid:
            return
        try:
            prov = self.controller.transport_registry.get(pid)
        except KeyError:
            return
        live_ifaces = prov.live_can_interfaces()
        if live_ifaces:
            self._transport_interface = str(live_ifaces[0]).strip().lower()
            return
        supported = prov.supported_interfaces()
        if supported:
            self._transport_interface = str(supported[0]).strip().lower()
            return
        default_iface = str(prov.default_config().interface or "").strip().lower()
        if default_iface:
            self._transport_interface = default_iface

    def _sync_controller_adapter_config(self) -> None:
        """Keep controller adapter metadata aligned with UI settings when live CAN is idle."""
        live_can_active = bool(
            self.controller.source_is_active()
            and not self.controller.demo_source
            and self.controller.player is None
        )
        if live_can_active:
            return
        self.controller.transport_provider = self._transport_provider
        self.controller.transport_interface = self._transport_interface
        self.controller.pcan_channel = self._channel
        self.controller.bitrate = int(self._bitrate)
        self.controller.transport_options = dict(self._transport_options)

    def _init_connection_and_controller(
        self,
        plan: LaunchDashboard,
        *,
        controller: DashboardController | None,
        plugin_host: PluginHost | None,
    ) -> None:
        if plan.settings is not None:
            self._plugins_dir = Path(plan.settings).resolve().parent / PLUGIN_DIR_NAME
        else:
            self._plugins_dir = dashboard_settings.default_plugins_dir()
        preloaded_settings = dashboard_settings.load(plan.settings)
        self._apply_saved_connection_defaults(plan, preloaded_settings.connection)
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
        self._plugin_dirs: tuple[Path, ...] = tuple(
            dict.fromkeys(
                Path(p).resolve()
                for p in (
                    self._plugins_dir,
                    *(Path(p) for p in preloaded_settings.plugin_dirs),
                    *(Path(p) for p in getattr(plan, "plugin_dirs", ())),
                )
            )
        )
        if controller is None:
            eff_host = (
                plugin_host
                if plugin_host is not None
                else create_plugin_host(
                    include_entry_points=True,
                    plugin_dirs=self._plugin_dirs,
                    disabled_ids=merged_disabled,
                    enabled_ids=merged_enabled,
                )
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
        self.controller.set_demo_source_selection(self._demo_source)
        self.plugin_host.set_plugin_settings_store(
            self._get_plugin_settings,
            self._set_plugin_settings,
        )
        self._resolve_default_transport_interface()
        self._sync_controller_adapter_config()

    def _init_registries(  # noqa: PLR0913
        self,
        *,
        widget_registry: WidgetRegistry | None,
        dock_registry: DockRegistry | None,
        menu_registry: MenuRegistry | None,
        factory_registry: WidgetFactoryRegistry | None,
        widget_editor_opener: Callable[[WidgetSpec | None], None] | None,
        virtuals_dialog_opener: Callable[[], None] | None,
        colors_dialog_opener: Callable[[], None] | None,
    ) -> None:
        self.widget_registry = (
            widget_registry if widget_registry is not None else self.plugin_host.widgets
        )
        self.dock_registry = dock_registry if dock_registry is not None else self.plugin_host.docks
        self.menu_registry = menu_registry if menu_registry is not None else self.plugin_host.menus
        self.factory_registry = (
            factory_registry
            if factory_registry is not None
            else register_telemetry_widgets(
                WidgetFactoryRegistry(self.widget_registry),
                dialogs_provider=lambda: self.services.dialogs,
            )
        )
        self._widget_editor_opener = widget_editor_opener
        self._virtuals_dialog_opener = virtuals_dialog_opener
        self._colors_dialog_opener = colors_dialog_opener
        self.toolbar_registry = self.plugin_host.toolbar_items
        self.status_pill_registry = self.plugin_host.status_pills
        self.settings_section_registry = self.plugin_host.settings_sections
        self._mounted_plugin_pills: dict[str, QWidget] = {}
        self._mounted_plugin_pill_factories: dict[str, object] = {}
        self._mounted_plugin_toolbar_items: dict[str, QWidget] = {}
        self._mounted_plugin_toolbar_keys: dict[str, tuple[object, str, bool]] = {}
        self._mounted_plugin_docks: dict[str, QWidget] = {}
        self._mounted_plugin_dock_factories: dict[str, object] = {}
        self._mounted_plugin_widget_factories: set[str] = set()
        self._mounted_plugin_widget_factory_refs: dict[str, object] = {}
        self._last_plugin_menu_sig: tuple[object, ...] | None = None
        self._ui_bus_hooks = UiBusHooks(self)

    def _init_runtime_state(self, plan: LaunchDashboard) -> None:
        self._workspace: Workspace = dashboard_settings.effective_workspace(
            self.controller.settings
        )
        self._active_preset_id: str = self.controller.settings.active_preset_id
        self._active_preset_name: str = self.controller.settings.active_preset_name
        if (
            self.controller.settings.workspace is None
            and self._active_preset_id == dashboard_presets.BUILTIN_PRESET_ID
        ):
            self._saved_workspace: Workspace = self._workspace
        else:
            matched_preset = self._find_preset_by_id(self._active_preset_id)
            if matched_preset is not None:
                self._active_preset_name = matched_preset.name
                self._saved_workspace = matched_preset.workspace
            else:
                self._saved_workspace = self._workspace
        self._saved_workspace_snapshot: dict[str, object] = workspace_content_snapshot(
            self._saved_workspace
        )
        self._theme: ThemeTokens = theme_tokens(self.controller.settings.theme)
        self._applied_appearance: tuple[str, float] | None = None
        self._init_menu_and_update_state(plan)

    def _init_menu_and_update_state(self, plan: LaunchDashboard) -> None:
        # Menubar state (shared with nulz.qt_ui.menubar without private-member access).
        self.menu_actions: dict[str, QAction] = {}
        self._menu_actions = self.menu_actions
        self.extension_menus: list[QMenu] = []
        self._extension_menus = self.extension_menus
        self.persistent_file_menu: QMenu | None = None
        self.persistent_file_actions: dict[str, QAction] = {}
        self.persistent_file_ext_actions: list[QAction] = []
        self.last_menu_sync_sig: tuple[object, ...] | None = None
        self.last_rec_exists_cache: tuple[Path | None, bool, float] | None = None

        self._theme_listeners: list[Callable[[ThemeTokens], None]] = []
        self._chrome_sync_listeners: list[Callable[[ViewSnapshot, ThemeTokens], None]] = []
        self._status_bar_contributors: list[
            Callable[[ViewSnapshot, ThemeTokens], list[tuple[str, str]]]
        ] = []
        self._protocol_info_contributors: list[Callable[[], tuple[list[tuple[str, str]], str]]] = []
        self._shutdown_listeners: list[Callable[[], None]] = []
        self._close_guards: list[Callable[[], bool]] = []
        self._menu_state_listeners: list[Callable[[dict[str, QAction]], None]] = []
        self._last_recording_path: Path | None = plan.replay
        self._cached_colors: dict[str, str] = {}
        self._cached_colors_key: tuple[object, ...] | None = None
        self._last_icon_sig: tuple[object, ...] | None = None
        self._last_src_badge_html: str = ""
        self._last_source_connected_ok: bool = False
        self._last_clock_text: tuple[str, str] = ("", "")
        self._last_dock_refresh_mono: float = 0.0
        self.audio = AudioCuePlayer(
            enabled=bool(self.controller.settings.sound_effects),
            scheme=self.controller.settings.sound_scheme,
            overrides=self.controller.settings.sound_overrides,
        )
        self.notifier = DesktopNotifier(self)
        self._last_audio_connected: bool | None = None
        self._release_etag_cache = ReleaseETagCache()
        self._available_update: UpdateCheckResult | None = None
        self._available_plugin_updates: dict[str, PluginUpdateInfo] = {}
        self._plugin_updates_channel: str = ""
        self._notified_update_key: tuple[object, ...] | None = None
        self._bg_update_in_flight: bool = False
        self._bg_update_seq: int = 0
        self._bg_update_cancel: threading.Event | None = None
        self._bg_update_channel: str = ""
        self._active_update_dialog: UpdateDialog | None = None
        self._active_plugins_dialog: PluginManagerDialog | None = None
        self._plugin_apply_in_flight: bool = False
        self._update_quit_approved: bool = False
        self._pending_discard_workspace: bool = False
        self._flashing_active: bool = False
        self._service_action_active: bool = False
        self._update_cancel_event = threading.Event()
        # Unparented QObject so Python refcounting keeps it alive until background thread exits.
        self._update_bridge = _BackgroundUpdateBridge()
        self._update_bridge.update_found.connect(self._on_background_update_found)
        self._update_bridge.check_finished.connect(self._on_background_check_finished)

    def _start_timers_and_source(self) -> None:
        self._consecutive_pump_more_work: int = 0
        self._pump_continue_timer = QTimer(self)
        self._pump_continue_timer.setSingleShot(True)
        self._pump_continue_timer.setTimerType(Qt.TimerType.PreciseTimer)
        self._pump_continue_timer.timeout.connect(self._pump_tick)

        self._pump_timer = QTimer(self)
        self._pump_timer.setInterval(15)
        self._pump_timer.timeout.connect(self._pump_tick)
        self._pump_timer.start()

        self._active_paint_interval_ms = max(
            16, 1000 // max(1, int(self.controller.settings.ui_rate))
        )
        self._last_widget_paint_sig: tuple[object, ...] | None = None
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
            QTimer.singleShot(1200, self, self._maybe_show_first_run_plugin_hint)

    @property
    def services(self) -> WorkbenchServices:
        return self._services

    @property
    def base_services(self) -> WorkbenchServices:
        return self._base_services

    @property
    def workspace(self) -> Workspace:
        return self._workspace

    @property
    def theme(self) -> ThemeTokens:
        return self._theme

    @property
    def channel_name(self) -> str:
        return self._channel

    @property
    def ack_enabled(self) -> bool:
        return self._ack

    @property
    def demo_enabled(self) -> bool:
        return self._demo

    @property
    def demo_source_selection(self) -> str:
        return self._demo_source

    @property
    def flashing_active(self) -> bool:
        return self._flashing_active

    @property
    def bus_exclusive_active(self) -> bool:
        ctrl_excl = bool(getattr(self.controller, "bus_exclusive_active", False))
        return bool(ctrl_excl or self._flashing_active or self._service_action_active)

    @property
    def replay_bar_open(self) -> bool:
        return self._replay_bar_open

    @property
    def last_recording_path(self) -> Path | None:
        return self._last_recording_path

    @property
    def available_update(self) -> UpdateCheckResult | None:
        return self._available_update

    @property
    def available_plugin_updates(self) -> dict[str, PluginUpdateInfo]:
        return dict(self._available_plugin_updates)

    @property
    def release_etag_cache(self) -> ReleaseETagCache:
        return self._release_etag_cache

    @property
    def menu_state_listeners(self) -> tuple[Callable[[dict[str, QAction]], None], ...]:
        return tuple(self._menu_state_listeners)

    @property
    def plugin_toolbars(self) -> dict[str, QToolBar]:
        return self._plugin_toolbars

    def showEvent(self, event: QShowEvent) -> None:
        super().showEvent(event)
        if self.controller.settings.show_fps_overlay:
            self.fps_overlay.show()
            self.fps_overlay.reposition()
            QTimer.singleShot(0, self.fps_overlay.reposition)

    def resizeEvent(self, event: QResizeEvent) -> None:
        super().resizeEvent(event)
        self.toasts.reposition()
        self.fps_overlay.reposition()

    def completed_groups(self) -> int:
        return self.controller.completed_groups()

    def register_can_rx_listener(
        self,
        arb_id: int | None,
        callback: Callable[[int, bytes], None],
        *,
        live_only: bool = True,
    ) -> None:
        self._ui_bus_hooks.register_can_rx_listener(arb_id, callback, live_only=live_only)

    def unregister_can_rx_listener(self, callback: Callable[[int, bytes], None]) -> None:
        self._ui_bus_hooks.unregister_can_rx_listener(callback)

    def register_bus_lifecycle_listener(self, callback: Callable[[str], None]) -> None:
        self._ui_bus_hooks.register_bus_lifecycle_listener(callback)

    def unregister_bus_lifecycle_listener(self, callback: Callable[[str], None]) -> None:
        self._ui_bus_hooks.unregister_bus_lifecycle_listener(callback)

    def shutdown(self) -> None:
        if self.closed:
            return
        self.closed = True
        close_modeless_tool_dialogs(self)
        self._ui_bus_hooks.shutdown()
        app = QApplication.instance()
        if app is not None:
            app.removeEventFilter(self)
        self._pump_timer.stop()
        self._pump_continue_timer.stop()
        self._paint_timer.stop()
        self._bg_update_timer.stop()
        self._periodic_update_timer.stop()
        self._invalidate_background_update_check()
        self._update_cancel_event.set()
        with contextlib.suppress(RuntimeError, TypeError):
            self._update_bridge.update_found.disconnect()
        with contextlib.suppress(RuntimeError, TypeError):
            self._update_bridge.check_finished.disconnect()
        self.save_window_layout()
        app = QApplication.instance()
        if app is not None:
            with contextlib.suppress(RuntimeError, TypeError):
                app.aboutToQuit.disconnect(self.save_window_layout)
        self.notifier.shutdown()
        for listener in tuple(self._shutdown_listeners):
            listener()
        if hasattr(self, "dock_host"):
            self.dock_host.shutdown()
        self.controller.request_close()
        self.controller.drain_until_idle(timeout=2.0)

    def _close_block_reason(self) -> str:
        update_installing = self._active_update_dialog is not None and bool(
            getattr(self._active_update_dialog, "_installing", False)
        )
        checks: tuple[tuple[bool, str], ...] = (
            (self._flashing_active, "Cannot close while ECU flashing is active."),
            (
                self._rom_builder_worker_active or bool(self._rom_builder_active_workers),
                "Cannot close while a Custom ROM build is active.",
            ),
            (
                self._service_action_active,
                "Cannot close while a diagnostic service function is active.",
            ),
            (
                bool(getattr(self.controller, "bus_exclusive_active", False)),
                "Cannot close while a diagnostic bus operation is active.",
            ),
            (self._plugin_apply_in_flight, "Cannot close while a plugin update is being applied."),
            (update_installing, "Cannot close while an application update is being installed."),
        )
        for active, reason in checks:
            if active:
                return reason
        return ""

    def closeEvent(self, event: QCloseEvent) -> None:
        if not self.closed:
            block_reason = self._close_block_reason()
            if block_reason:
                if hasattr(self, "toasts"):
                    self.toasts.push(block_reason)
                event.ignore()
                return
            if self._update_quit_approved:
                self._apply_pending_workspace_discard()
            else:
                for guard in tuple(self._close_guards):
                    if not guard():
                        event.ignore()
                        return
                if self.is_workspace_dirty() and not self.confirm_unsaved_workspace_changes(
                    "close the application",
                    discard_reverts_workspace=True,
                ):
                    event.ignore()
                    return
        self.shutdown()
        super().closeEvent(event)
