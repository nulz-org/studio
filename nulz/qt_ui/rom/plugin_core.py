"""Core ROM plugin constants, workbench registration, menu definitions, and card factories."""

from __future__ import annotations

import contextlib
from pathlib import Path
from typing import TYPE_CHECKING

from PySide6.QtCore import QSize, Qt
from PySide6.QtWidgets import QMenu, QPushButton, QToolButton, QWidget

from nulz.qt_ui.rom.compare_ui import session_allows_compare_view, stock_diff_badge_count
from nulz.qt_ui.rom.plugin_live_popover import (
    _LiveTuningPopover,
    _LiveTuningSignalBridge,
)
from nulz.qt_ui.rom.plugin_menu import (
    ROM_DOCK_ID,
    ROM_DOCK_SPEC,
    ROM_WIDGET_SPECS,
    build_rom_menu_contribution,
)
from nulz.qt_ui.rom.tree_dock import (
    ROM_TABLE_MIME_TYPE,
    RomCalibrationTreeDock,
)
from nulz.qt_ui.rom.ui_helpers import LiveTuningUiState, is_live_tuning_status_active
from nulz.qt_ui.rom.widgets import (
    Rom2DWidgetCard,
    Rom3DWidgetCard,
    RomParamsWidgetCard,
)
from nulz.qt_ui.theme import ThemeTokens, scaled_px
from nulz.qt_ui.ui_ids import set_ui_id
from nulz.rom.def_manager import (
    DefinitionManager,
    DefinitionSourceEntry,
    resolve_definition_source_display_info,
)
from nulz.rom.manager import RomSessionManager
from nulz.rom.ops import compute_compare_counts
from nulz.rom.tracker import RomLiveTracker

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence

    from nulz_studio_sdk.rom import RomSessionProtocol
    from PySide6.QtGui import QAction

    from nulz.extensions import MenuContribution
    from nulz.qt_ui.shell import DashboardMainWindow
    from nulz.rom.def_manager import DefinitionSourceDisplayInfo
    from nulz.rom.defs import RomDefinition, RomDefinitionPack
    from nulz.rom.engine import RomSession
    from nulz.rom.live_tuning import (
        LiveAllocationItem,
        LiveTuningManagerProtocol,
        LiveTuningStatus,
    )
    from nulz.rom.ops import TableViewMode
    from nulz.workspace import TabSpec, WidgetSpec, Workspace


def _set_menu_separator_visible(action: QAction, *, visible: bool) -> None:
    parent = action.parent()
    if not isinstance(parent, QMenu):
        return
    menu_actions = parent.actions()
    try:
        idx = menu_actions.index(action)
    except ValueError:
        return
    if idx > 0 and menu_actions[idx - 1].isSeparator():
        menu_actions[idx - 1].setVisible(visible)


def _win_sync_menu_states(window: DashboardMainWindow, *, force: bool = False) -> None:
    window._sync_menu_states(force=force)  # noqa: SLF001


def _win_sync_workspace_ui(window: DashboardMainWindow) -> None:
    window._sync_workspace_ui()  # noqa: SLF001


def _win_refresh_top_icons(window: DashboardMainWindow) -> None:
    window._refresh_top_icons()  # noqa: SLF001


def _win_set_workspace(window: DashboardMainWindow, ws: Workspace) -> None:
    window._workspace = ws  # noqa: SLF001


class _RomPluginCore:
    """Core state, registry wiring, menu contribution, and widget factories."""

    def __init__(self, window: DashboardMainWindow) -> None:
        self.window = window
        self.def_manager = DefinitionManager(
            registry=window.plugin_host.rom_formats,
            checksum_registry=window.plugin_host.checksums,
        )
        self.pack: RomDefinitionPack | None = None
        self.session_manager = RomSessionManager(
            checksum_registry=window.plugin_host.checksums,
            resolver_registry=window.plugin_host.rom_image_resolvers,
            overlay_registry=window.plugin_host.rom_overlay_providers,
        )
        self._compare_view: TableViewMode = "current"
        self.tracker = RomLiveTracker(axis_bindings=window.plugin_host.axis_bindings)
        self.tracker.attach_controller(window.controller)
        self._live_tuning: LiveTuningManagerProtocol | None = None
        self._live_tuning_listener: Callable[[LiveTuningStatus], None] | None = None
        self._live_tuning_tx_session: RomSessionProtocol | None = None
        self._live_snapshot_subscribed: bool = False
        self._live_popover: _LiveTuningPopover | None = None
        self._last_live_error_toasted: str = ""
        self._last_flash_only_notice_key: str = ""
        self._last_flash_only_status_error: str = ""
        self._pending_flash_only_status_error: str = ""
        self._last_tx_revision_seen: int = -1
        self._last_telemetry_ctx: dict[str, object] | None = None
        self._using_autoloaded_defs: bool = False
        self._include_plugin_bundled_defs: bool = True
        self._ephemeral_replace_only: bool = False

        self._lt_bridge = _LiveTuningSignalBridge(window)
        self._lt_bridge.bus_event.connect(self._handle_bus_lifecycle_event)
        self._lt_bridge.status_changed.connect(self._apply_live_tuning_status)
        if hasattr(window.controller, "add_bus_lifecycle_listener"):
            window.controller.add_bus_lifecycle_listener(self._on_bus_lifecycle_event)

        self._register_workbench_extensions()
        self._init_starter_workspace()
        self._restore_startup_state()
        self._refresh_chrome()

    def _register_workbench_extensions(self) -> None:
        window = self.window
        for spec in ROM_WIDGET_SPECS:
            window.widget_registry.register(spec, replace=True)
        window.factory_registry.register("rom3d", self._make_rom3d_card)
        window.factory_registry.register("rom2d", self._make_rom2d_card)
        window.factory_registry.register("romparams", self._make_romparams_card)

        window.dock_registry.register(ROM_DOCK_SPEC, replace=True)
        self.tree_dock = RomCalibrationTreeDock(window)
        self.tree_dock.set_live_tuning_getter(lambda: self._live_tuning)
        self.tree_dock.table_open_requested.connect(self.open_table_widget)
        self.tree_dock.table_revert_requested.connect(self._revert_single_table)
        self.tree_dock.table_properties_requested.connect(self.open_table_properties)
        self.tree_dock.table_copy_from_requested.connect(self._on_copy_table_from_open_rom)
        self.tree_dock.table_copy_from_compare_requested.connect(self._on_copy_table_from_compare)
        self.tree_dock.session_selected.connect(self.switch_active_rom)
        self.tree_dock.session_close_requested.connect(self._on_close_rom_requested)
        self.tree_dock.load_defs_requested.connect(self.open_definition_manager)
        self.tree_dock.open_rom_requested.connect(self.prompt_open_rom)
        self.tree_dock.save_rom_requested.connect(lambda: self.save_rom(interactive=True))
        self.tree_dock.compare_rom_requested.connect(self.prompt_compare_rom)
        self.tree_dock.export_rom_requested.connect(self.prompt_save_rom_as)
        self.tree_dock.open_params_requested.connect(self.open_params_widget)
        self.tree_dock.diff_requested.connect(self.open_diff_dialog)
        self.tree_dock.info_requested.connect(self.open_info_dialog)
        self.tree_dock.close_requested.connect(self._hide_tree_dock)
        window.dock_host.register_dock_widget(ROM_DOCK_ID, self.tree_dock, visible=False)

        window.workspace_area.canvas.register_drop_handler(
            ROM_TABLE_MIME_TYPE, self._on_table_dropped
        )
        self._init_topbar_controls()

        window.menu_registry.register(self._build_menu_contribution())
        window.register_menu_state_listener(self._sync_rom_menu_states)
        window.rebuild_menubar()

        window.register_theme_listener(self._on_theme_changed)
        window.register_close_guard(self.confirm_close_dirty_roms)
        window.register_shutdown_listener(self._on_shutdown)

    def _init_topbar_controls(self) -> None:
        window = self.window
        self.status_pill = QToolButton(window)
        self.status_pill.setObjectName("RomPillBtn")
        set_ui_id(self.status_pill, "rom.pill.status")
        self.status_pill.setAutoRaise(False)
        self.status_pill.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.status_pill.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextOnly)
        self.status_pill.setText("ROM: None")
        self.status_pill.setToolTip("ROM session status (click for ROM Info or Open ROM)")
        self.status_pill.clicked.connect(self._on_pill_clicked)
        window.add_topbar_extension_widget(self.status_pill)

        self.live_status_pill = QToolButton(window)
        self.live_status_pill.setObjectName("RomLivePillBtn")
        set_ui_id(self.live_status_pill, "rom.pill.live")
        self.live_status_pill.setAutoRaise(False)
        self.live_status_pill.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.live_status_pill.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextBesideIcon)
        self.live_status_pill.setIconSize(QSize(scaled_px(14), scaled_px(14)))
        self.live_status_pill.setText("Live")
        self.live_status_pill.setToolTip("ECU Live Edit status")
        self.live_status_pill.clicked.connect(self._on_live_pill_clicked)
        self.live_status_pill.hide()
        window.add_topbar_extension_widget(self.live_status_pill)

        self.rom_toggle_btn = QPushButton("ROM", window.tab_bar)
        self.rom_toggle_btn.setObjectName("DockToolBtn")
        set_ui_id(self.rom_toggle_btn, "rom.btn.toggle")
        self.rom_toggle_btn.setIconSize(QSize(14, 14))
        self.rom_toggle_btn.setFixedHeight(24)
        self.rom_toggle_btn.setToolTip("ROM Calibration Tree (Alt+M)")
        self.rom_toggle_btn.clicked.connect(self.toggle_tree_dock)
        self.rom_toggle_btn.hide()

    def _current_pack(self) -> RomDefinitionPack | None:
        return self.pack

    def _restore_startup_state(self) -> None:
        window = self.window
        self._restore_and_migrate_definition_sources()
        smoke = bool(getattr(window.plan, "smoke_test", False))
        saved_rom = window.controller.settings.last_rom_path.strip()
        if not smoke and self._current_pack() is not None and saved_rom and "\x00" not in saved_rom:
            with contextlib.suppress(Exception):
                saved_rom_p = Path(saved_rom).expanduser()
                if saved_rom_p.is_file():
                    self.open_rom(
                        saved_rom_p,
                        persist=False,
                        reveal_dock=False,
                        interactive=False,
                    )

    def open_rom_builder(self) -> None:
        self.window.open_rom_builder_dialog()

    def _build_menu_contribution(self) -> MenuContribution:
        return build_rom_menu_contribution(self)

    @property
    def session(self) -> RomSession | None:
        return self.session_manager.active_session

    @session.setter
    def session(self, value: RomSession | None) -> None:
        prev_active = self.session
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
        self._sync_active_session_ui(
            active_changed=True,
            prev_session=prev_active,
            tree_mode="rebuild",
        )

    def _stage_open_cards_view_mode(self) -> None:
        mode = self._compare_view
        for card in self.window.workspace_area.canvas.all_cards():
            if isinstance(card, (Rom3DWidgetCard, Rom2DWidgetCard, RomParamsWidgetCard)):
                card.stage_view_mode(mode)

    def _sync_active_session_ui(
        self,
        *,
        active_changed: bool,
        prev_session: RomSession | None = None,
        force_current_view: bool = False,
        tree_mode: str | None = None,
    ) -> None:
        """Synchronize compare view, tracker, Live Tuning, dock, cards, and chrome in one pass."""
        active = self.session
        allow_view = (
            (active.has_compare if active_changed else session_allows_compare_view(active))
            if active is not None
            else False
        )
        if force_current_view or not allow_view:
            self._compare_view = "current"
        if active_changed:
            self.tracker.set_session(active)
            self._sync_live_tuning_for_active_session()
        self.tree_dock.set_open_sessions(
            self.session_manager.sessions, self.session_manager.active_session_id
        )
        if active_changed:
            self.tree_dock.set_session(active)
            self._stage_open_cards_view_mode()
            if active is not None:
                self._autobind_rom_placeholders(prev_session=prev_session)
        self._refresh_open_cards()
        eff_tree_mode = "none" if active_changed else (tree_mode or "badges")
        self._refresh_chrome(tree_mode=eff_tree_mode)
        self.window.update_ecu_identity_label()

    @staticmethod
    def _dirty_summary_text(session: RomSession) -> str:
        mod_cells = session.total_modified_cells()
        mod_bytes = session.modified_byte_count()
        if session.never_saved:
            if mod_cells > 0:
                return f"Unsaved built ROM image, {mod_cells} modified cell(s)"
            if mod_bytes > 0:
                return f"Unsaved built ROM image, {mod_bytes} modified byte(s)"
            return "Unsaved built ROM image"
        if mod_cells > 0:
            return f"{mod_cells} modified cell(s)"
        if mod_bytes > 0:
            return f"{mod_bytes} modified byte(s)"
        return "unsaved byte edits"

    def live_tuning_ui_state(self) -> LiveTuningUiState:
        session = self.session
        rom_supports_lt = session is not None and session.definition.live_tuning is not None
        mgr = (
            self._live_tuning
            if (
                rom_supports_lt
                and self._live_tuning is not None
                and self._live_tuning.session is session
            )
            else None
        )
        status = self.live_status_for(mgr)
        available = rom_supports_lt and (mgr is not None or self.has_live_tuning_provider(session))
        active = mgr is not None and (
            bool(getattr(mgr, "armed", False)) or is_live_tuning_status_active(status)
        )
        return LiveTuningUiState(
            session=session,
            mgr=mgr,
            status=status,
            available=available,
            active=active,
        )

    def _sync_live_menu_states(self, actions: dict[str, QAction], *, has_rom: bool) -> None:
        ui = self.live_tuning_ui_state()
        lt_status = ui.status
        lt_avail = ui.available
        lt_active = ui.active
        if "rom.live.toggle_arm" in actions:
            toggle_act = actions["rom.live.toggle_arm"]
            _set_menu_separator_visible(toggle_act, visible=lt_avail)
            toggle_act.setVisible(lt_avail)
            toggle_act.setEnabled(lt_avail)
            toggle_act.setChecked(lt_status.armed)
            toggle_act.setText("Disable Live Edit..." if lt_status.armed else "Enable Live Edit")
        if "rom.live.revert_all" in actions:
            act = actions["rom.live.revert_all"]
            act.setVisible(lt_active)
            act.setEnabled(lt_active)
        if "rom.live.verify" in actions:
            act = actions["rom.live.verify"]
            act.setVisible(lt_active)
            act.setEnabled(
                lt_active and (lt_status.connected or lt_status.armed or lt_status.locked_keep_ram)
            )
        if "rom.live.reconnect" in actions:
            act = actions["rom.live.reconnect"]
            act.setVisible(lt_avail)
            act.setEnabled(lt_avail)
        if "rom.live.commit_flash" in actions:
            act = actions["rom.live.commit_flash"]
            act.setVisible(lt_active)
            act.setEnabled(lt_active and has_rom)

    def _sync_rom_menu_states(self, actions: dict[str, QAction]) -> None:
        session = self.session
        has_rom = session is not None
        has_cmp = session is not None and session.has_compare
        has_other_roms = len(self.session_manager.other_sessions()) > 0
        mod_n = session.total_modified_cells() if session is not None else 0
        mod_bytes = session.modified_byte_count() if session is not None else 0
        cmp_n = len(compute_compare_counts(session)) if (session is not None and has_cmp) else 0

        if "rom.tree" in actions:
            actions["rom.tree"].setChecked(self.window.dock_host.is_dock_visible(ROM_DOCK_ID))
        enable_map: dict[str, bool] = {
            "rom.save": has_rom,
            "rom.save_as": has_rom,
            "rom.export": has_rom,
            "rom.close": has_rom,
            "rom.compare": has_rom,
            "rom.info": has_rom,
            "rom.diff": has_rom,
            "rom.params": has_rom,
            "rom.reset_trails": has_rom,
            "rom.reset_hits": has_rom,
            "rom.compare_open": has_rom and has_other_roms,
            "rom.clear_compare": has_cmp,
            "rom.undo": bool(session and session.can_undo and self._compare_view == "current"),
            "rom.redo": bool(session and session.can_redo and self._compare_view == "current"),
            "rom.revert_all": mod_n > 0 or mod_bytes > 0,
        }
        for key, enabled in enable_map.items():
            if key in actions:
                actions[key].setEnabled(enabled)
        if "rom.diff" in actions:
            if has_cmp:
                actions["rom.diff"].setText(f"ROM Diff Summary ({cmp_n})...")
            else:
                stock_n = stock_diff_badge_count(session, mod_n)
                actions["rom.diff"].setText(
                    f"ROM Diff Summary ({stock_n})..." if stock_n > 0 else "ROM Diff Summary..."
                )
        allow_cmp = session_allows_compare_view(session)
        for mode in ("current", "compare", "delta", "pct_diff"):
            key = f"rom.view.{mode}"
            if key in actions:
                actions[key].setChecked(self._compare_view == mode)
                actions[key].setEnabled(has_rom and (mode == "current" or allow_cmp))
        if "rom.builder" in actions:
            host = getattr(self.window, "plugin_host", None)
            reg = getattr(host, "rom_builders", None) if host is not None else None
            has_builders = bool(reg.providers()) if reg is not None else False
            builder_act = actions["rom.builder"]
            _set_menu_separator_visible(builder_act, visible=has_builders)
            builder_act.setVisible(has_builders)
            builder_act.setEnabled(has_builders and not self.window.bus_exclusive_active)
        self._sync_live_menu_states(actions, has_rom=has_rom)

    def set_compare_view(self, mode: TableViewMode) -> None:
        self._compare_view = mode
        for card in self.window.workspace_area.canvas.all_cards():
            if isinstance(card, (Rom3DWidgetCard, Rom2DWidgetCard, RomParamsWidgetCard)):
                card.set_view_mode(mode)
        _win_sync_menu_states(self.window)

    def _make_rom3d_card(self, spec: WidgetSpec, parent: QWidget | None) -> Rom3DWidgetCard:
        card = Rom3DWidgetCard(
            spec,
            get_session=lambda: self.session,
            get_tracker=lambda: self.tracker,
            get_catalog=lambda: self.window.controller.catalog,
            on_rom_edited=self._on_rom_edited,
            on_view_mode_changed=self.set_compare_view,
            get_live_tuning=lambda: self._live_tuning,
            get_dialogs=lambda: self.window.services.dialogs,
            parent=parent,
        )
        card.set_view_mode(self._compare_view)
        return card

    def _make_rom2d_card(self, spec: WidgetSpec, parent: QWidget | None) -> Rom2DWidgetCard:
        card = Rom2DWidgetCard(
            spec,
            get_session=lambda: self.session,
            get_tracker=lambda: self.tracker,
            get_catalog=lambda: self.window.controller.catalog,
            on_rom_edited=self._on_rom_edited,
            on_view_mode_changed=self.set_compare_view,
            get_live_tuning=lambda: self._live_tuning,
            get_dialogs=lambda: self.window.services.dialogs,
            parent=parent,
        )
        card.set_view_mode(self._compare_view)
        return card

    def _make_romparams_card(self, spec: WidgetSpec, parent: QWidget | None) -> RomParamsWidgetCard:
        card = RomParamsWidgetCard(
            spec,
            get_session=lambda: self.session,
            on_rom_edited=self._on_rom_edited,
            on_view_mode_changed=self.set_compare_view,
            get_live_tuning=lambda: self._live_tuning,
            parent=parent,
        )
        card.set_view_mode(self._compare_view)
        return card

    def _on_shutdown(self) -> None:
        if hasattr(self.window.controller, "remove_bus_lifecycle_listener"):
            self.window.controller.remove_bus_lifecycle_listener(self._on_bus_lifecycle_event)
        if self._live_snapshot_subscribed and hasattr(
            self.window.controller, "remove_snapshot_listener"
        ):
            self.window.controller.remove_snapshot_listener(self._on_telemetry_snapshot)
            self._live_snapshot_subscribed = False
        for sig, slot in (
            (self._lt_bridge.bus_event, self._handle_bus_lifecycle_event),
            (self._lt_bridge.status_changed, self._apply_live_tuning_status),
        ):
            with contextlib.suppress(RuntimeError, TypeError):
                sig.disconnect(slot)
        self._teardown_live_tuning()
        if self.session is not None and self.session.source_path is not None:
            resolved = str(self.session.source_path.resolve())
            if self.window.controller.settings.last_rom_path != resolved:
                self.window.controller.store_settings(last_rom_path=resolved)
                self.window.controller.flush_settings()
        self.tracker.detach_controller()

    # Subclass hook declarations (implemented in plugin_live, plugin_sessions, and plugin).
    def live_status_for(self, mgr: LiveTuningManagerProtocol | None) -> LiveTuningStatus:
        raise NotImplementedError

    def has_live_tuning_provider(self, session: RomSession | None) -> bool:
        raise NotImplementedError

    def _teardown_live_tuning(self) -> None:
        raise NotImplementedError

    def _sync_live_tuning_for_active_session(self) -> None:
        raise NotImplementedError

    def _on_bus_lifecycle_event(self, event_name: str) -> None:
        raise NotImplementedError

    def _handle_bus_lifecycle_event(self, event_name: str) -> None:
        raise NotImplementedError

    def _on_telemetry_snapshot(
        self,
        values: dict[str, float],
        _timestamp: float,
        _is_seek: bool,  # noqa: FBT001
    ) -> None:
        raise NotImplementedError

    def _apply_live_tuning_status(
        self, mgr: LiveTuningManagerProtocol | None, status: LiveTuningStatus
    ) -> None:
        raise NotImplementedError

    def _on_live_pill_clicked(self) -> None:
        raise NotImplementedError

    def toggle_live_tuning_arm(self, *, interactive: bool = False) -> LiveTuningStatus | None:
        raise NotImplementedError

    def live_revert_all(self, *, interactive: bool = False) -> LiveTuningStatus | None:
        raise NotImplementedError

    def live_verify_readback(self, *, interactive: bool = False) -> bool:
        raise NotImplementedError

    def live_reconnect_sync(self, *, interactive: bool = False) -> tuple[LiveAllocationItem, ...]:
        raise NotImplementedError

    def commit_live_to_rom_flash(self) -> None:
        raise NotImplementedError

    def _format_pack_summary(self) -> str:
        raise NotImplementedError

    def _restore_and_migrate_definition_sources(self) -> None:
        raise NotImplementedError

    def _rebind_open_sessions(self) -> None:
        raise NotImplementedError

    def _autoload_default_definitions(self) -> None:
        raise NotImplementedError

    def apply_definition_sources(
        self, entries: Sequence[DefinitionSourceEntry], *, persist: bool = True
    ) -> RomDefinitionPack:
        raise NotImplementedError

    def open_definition_manager(self) -> None:
        raise NotImplementedError

    def open_rom(
        self,
        path: Path | str,
        *,
        persist: bool = True,
        reveal_dock: bool = True,
        interactive: bool = True,
        reuse_existing: bool = False,
    ) -> RomSession:
        raise NotImplementedError

    def switch_active_rom(self, session_id: str) -> RomSession:
        raise NotImplementedError

    def _on_close_rom_requested(self, session_id: str) -> None:
        raise NotImplementedError

    def close_rom(self, session_id: str | None = None, *, interactive: bool = True) -> bool:
        raise NotImplementedError

    def confirm_close_dirty_roms(self, *, interactive: bool = True) -> bool:
        raise NotImplementedError

    def prompt_compare_rom(self) -> None:
        raise NotImplementedError

    def prompt_compare_open_rom(self) -> None:
        raise NotImplementedError

    def _on_copy_table_from_open_rom(self, source_session_id: str, target_table_id: str) -> None:
        raise NotImplementedError

    def _on_copy_table_from_compare(self, target_table_id: str) -> None:
        raise NotImplementedError

    def clear_compare(self) -> None:
        raise NotImplementedError

    def save_rom(self, session_id: str | None = None, *, interactive: bool = True) -> Path | None:
        raise NotImplementedError

    def prompt_save_rom_as(self, session_id: str | None = None) -> Path | None:
        raise NotImplementedError

    def prompt_load_defs(self) -> None:
        raise NotImplementedError

    def prompt_open_rom(self) -> None:
        raise NotImplementedError

    def prompt_load_compare(self) -> None:
        raise NotImplementedError

    def prompt_export_rom(self) -> None:
        raise NotImplementedError

    def _hide_tree_dock(self) -> None:
        raise NotImplementedError

    def toggle_tree_dock(self) -> None:
        raise NotImplementedError

    def _init_starter_workspace(self) -> None:
        raise NotImplementedError

    def _autobind_rom_placeholders(
        self,
        *,
        prev_session: RomSession | None = None,
        prev_definition: RomDefinition | None = None,
    ) -> None:
        raise NotImplementedError

    def _revert_single_table(self, table_id: str) -> None:
        raise NotImplementedError

    def open_rom_tuning_tab(self) -> TabSpec | None:
        raise NotImplementedError

    def open_table_widget(
        self,
        table_id: str,
        *,
        col: int | None = None,
        row: int | None = None,
        force_new: bool = False,
    ) -> WidgetSpec | None:
        raise NotImplementedError

    def open_params_widget(
        self,
        *,
        category: str = "",
        focus_table_id: str = "",
        col: int | None = None,
        row: int | None = None,
        force_new: bool = False,
    ) -> WidgetSpec | None:
        raise NotImplementedError

    def _on_table_dropped(self, payload: bytes, col: int, row: int) -> None:
        raise NotImplementedError

    def undo_edit(self) -> None:
        raise NotImplementedError

    def redo_edit(self) -> None:
        raise NotImplementedError

    def revert_all(self, *, confirm: bool = False) -> None:
        raise NotImplementedError

    def open_diff_dialog(self) -> None:
        raise NotImplementedError

    def open_info_dialog(self) -> None:
        raise NotImplementedError

    def open_table_properties(self, table_id: str) -> None:
        raise NotImplementedError

    def _refresh_open_cards(self) -> None:
        raise NotImplementedError

    def _on_pill_clicked(self) -> None:
        raise NotImplementedError

    def _on_rom_edited(self) -> None:
        raise NotImplementedError

    def _on_theme_changed(self, theme: ThemeTokens) -> None:
        raise NotImplementedError

    def _resolve_definition_source_info(self, path: Path | str) -> DefinitionSourceDisplayInfo:
        host = getattr(self.window, "plugin_host", None)
        meta_fn = getattr(host, "rom_definition_source_metadata", None)
        return resolve_definition_source_display_info(
            path,
            plugin_sources=meta_fn() if callable(meta_fn) else (),
        )

    def _refresh_chrome(self, *, tree_mode: str = "rebuild") -> None:
        raise NotImplementedError
