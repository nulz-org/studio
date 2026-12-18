"""Workbench extension plugin attaching the ROM calibration editor via registries."""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING, Sequence
import uuid

from PySide6.QtCore import QSize, Qt
from PySide6.QtWidgets import QFileDialog, QInputDialog, QMessageBox, QPushButton, QToolButton

from tools.can_dashboard import settings as dashboard_settings
from tools.can_dashboard.extensions import (
    DockSpec,
    MenuContribution,
    MenuItemSpec,
    WidgetTypeSpec,
)
from tools.can_dashboard.qt_ui.icons import render_icon
from tools.can_dashboard.qt_ui.rom.dialogs import (
    DefinitionManagerDialog,
    RomDiffSummaryDialog,
    RomInfoDialog,
    TablePropertiesDialog,
)
from tools.can_dashboard.qt_ui.rom.tree_dock import (
    ROM_TABLE_MIME_TYPE,
    RomCalibrationTreeDock,
)
from tools.can_dashboard.qt_ui.rom.widgets import (
    Rom2DWidgetCard,
    Rom3DWidgetCard,
    RomParamsWidgetCard,
)
if TYPE_CHECKING:
    from tools.can_dashboard.qt_ui.shell import DashboardMainWindow
from tools.can_dashboard.qt_ui.theme import ThemeTokens, scaled_px
from tools.can_dashboard.rom.def_manager import (
    DefinitionManager,
    DefinitionSourceEntry,
)
from tools.can_dashboard.rom.defs import (
    RomDefinitionPack,
    default_definition_pack_path,
    load_definition_pack,
)
from tools.can_dashboard.rom.engine import RomSession
from tools.can_dashboard.rom.manager import (
    CrossRomCopyResult,
    RomSessionManager,
    find_matching_table,
)
from tools.can_dashboard.rom.ops import TableViewMode
from tools.can_dashboard.rom.tracker import RomLiveTracker
from tools.can_dashboard.workspace import TabSpec, WidgetSpec, Workspace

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

        # Register calibration widget specs and Qt factories.
        for spec in ROM_WIDGET_SPECS:
            window.widget_registry.register(spec, replace=True)
        window.factory_registry.register("rom3d", self._make_rom3d_card)
        window.factory_registry.register("rom2d", self._make_rom2d_card)
        window.factory_registry.register("romparams", self._make_romparams_card)

        # Register ROM Calibration Tree side dock.
        window.dock_registry.register(ROM_DOCK_SPEC, replace=True)
        self.tree_dock = RomCalibrationTreeDock(window)
        self.tree_dock.table_open_requested.connect(self.open_table_widget)
        self.tree_dock.table_revert_requested.connect(self._revert_single_table)
        self.tree_dock.table_properties_requested.connect(self.open_table_properties)
        self.tree_dock.table_copy_from_requested.connect(self._on_copy_table_from_open_rom)
        self.tree_dock.session_selected.connect(self.switch_active_rom)
        self.tree_dock.session_close_requested.connect(self._on_close_rom_requested)
        self.tree_dock.load_defs_requested.connect(self.open_definition_manager)
        self.tree_dock.open_rom_requested.connect(self.prompt_open_rom)
        self.tree_dock.compare_rom_requested.connect(self.prompt_load_compare)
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
        # last_defs_path and finally the repository default JSON pack unless the
        # user explicitly cleared all sources in Definition Manager.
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
            saved_defs = window.controller.settings.last_defs_path.strip()
            candidates: list[Path] = []
            if saved_defs and "\x00" not in saved_defs:
                try:
                    saved_defs_p = Path(saved_defs).expanduser()
                    if saved_defs_p.exists():
                        candidates.append(saved_defs_p)
                except (OSError, ValueError):
                    pass
            default_pack = default_definition_pack_path()
            if default_pack is not None and default_pack not in candidates:
                candidates.append(default_pack)
            for candidate_defs in candidates:
                try:
                    self.load_definition_pack(candidate_defs, persist=False)
                    break
                except Exception:
                    continue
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
        self.tree_dock.set_open_sessions(
            self.session_manager.sessions, self.session_manager.active_session_id
        )
        self.tree_dock.set_session(active)
        if active is not None:
            self._autobind_rom_placeholders()
        self._refresh_open_cards()
        self._refresh_chrome(tree_mode="rebuild")
        self.window.update_ecu_identity_label()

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
            parent=parent,
        )
        card.set_view_mode(self._compare_view)
        return card

    def _make_romparams_card(self, spec: WidgetSpec, parent) -> RomParamsWidgetCard:
        return RomParamsWidgetCard(
            spec,
            get_session=lambda: self.session,
            on_rom_edited=self._on_rom_edited,
            parent=parent,
        )

    def _on_shutdown(self) -> None:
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
            "Open SH7058/SH7059 ROM Image",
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
        self.status_pill.setMaximumWidth(scaled_px(260))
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
        parts = [f"ROM {rid}"]
        if open_n > 1:
            parts.append(f"[{open_n}]")
        if short_fname:
            parts.append(short_fname)
        if mod_n > 0:
            parts.append(f"*{mod_n}")
        elif mod_bytes > 0:
            parts.append(f"*{mod_bytes}B")
        if self.session.has_compare:
            parts.append("CMP")
        if self.session.warnings:
            parts.append("WARN")
        self.status_pill.setText(" · ".join(parts))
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
        self.window._sync_menu_states(force=True)


def install_rom_plugin(window: DashboardMainWindow) -> RomWorkbenchPlugin:
    """Attach the ROM calibration editor plugin to ``window`` via extension registries."""
    plugin = RomWorkbenchPlugin(window)
    window.rom_plugin = plugin  # type: ignore[attr-defined]
    return plugin
