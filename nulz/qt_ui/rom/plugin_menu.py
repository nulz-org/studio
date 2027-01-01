"""ROM workbench extension specs (widget specs, dock spec, and menu contribution builder)."""

from __future__ import annotations

from typing import TYPE_CHECKING, Protocol

from nulz.extensions import (
    DockSpec,
    MenuContribution,
    MenuItemSpec,
    WidgetTypeSpec,
)
from nulz.rom.card_options import sanitize_rom2d_options, sanitize_rom3d_options

if TYPE_CHECKING:
    from pathlib import Path

    from nulz.rom.live_tuning import LiveAllocationItem, LiveTuningStatus
    from nulz.rom.ops import TableViewMode
    from nulz.rom.tracker import RomLiveTracker
    from nulz.workspace import TabSpec, WidgetSpec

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
        validate_options=sanitize_rom3d_options,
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
        validate_options=sanitize_rom2d_options,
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


class _RomMenuTarget(Protocol):
    tracker: RomLiveTracker

    def toggle_tree_dock(self) -> None: ...
    def open_rom_tuning_tab(self) -> TabSpec | None: ...
    def open_params_widget(
        self,
        *,
        category: str = "",
        focus_table_id: str = "",
        col: int | None = None,
        row: int | None = None,
        force_new: bool = False,
    ) -> WidgetSpec | None: ...
    def prompt_open_rom(self) -> None: ...
    def save_rom(
        self, session_id: str | None = None, *, interactive: bool = True
    ) -> Path | None: ...
    def prompt_save_rom_as(self, session_id: str | None = None) -> Path | None: ...
    def prompt_export_rom(self) -> None: ...
    def close_rom(self, session_id: str | None = None, *, interactive: bool = True) -> bool: ...
    def open_rom_builder(self) -> None: ...
    def prompt_load_compare(self) -> None: ...
    def prompt_compare_open_rom(self) -> None: ...
    def clear_compare(self) -> None: ...
    def open_definition_manager(self) -> None: ...
    def prompt_load_defs(self) -> None: ...
    def open_info_dialog(self) -> None: ...
    def open_diff_dialog(self) -> None: ...
    def set_compare_view(self, mode: TableViewMode) -> None: ...
    def undo_edit(self) -> None: ...
    def redo_edit(self) -> None: ...
    def revert_all(self, *, confirm: bool = False) -> None: ...
    def toggle_live_tuning_arm(self, *, interactive: bool = False) -> LiveTuningStatus | None: ...
    def live_revert_all(self, *, interactive: bool = False) -> LiveTuningStatus | None: ...
    def live_verify_readback(self, *, interactive: bool = False) -> bool: ...
    def live_reconnect_sync(
        self, *, interactive: bool = False
    ) -> tuple[LiveAllocationItem, ...]: ...
    def commit_live_to_rom_flash(self) -> None: ...


def build_rom_menu_contribution(target: _RomMenuTarget) -> MenuContribution:
    """Build the top-level ``&ROM`` menu contribution bound to ``target``."""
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
                handler=target.toggle_tree_dock,
            ),
            MenuItemSpec(
                item_id="rom.tuning_tab",
                label="Open ROM Tuning Tab",
                order=12,
                handler=target.open_rom_tuning_tab,
            ),
            MenuItemSpec(
                item_id="rom.params",
                label="Open Parameters Panel",
                order=15,
                handler=target.open_params_widget,
            ),
            MenuItemSpec(
                item_id="rom.open",
                label="Open ROM (.bin)...",
                shortcut="Ctrl+Shift+O",
                separator_before=True,
                order=20,
                handler=target.prompt_open_rom,
            ),
            MenuItemSpec(
                item_id="rom.save",
                label="Save ROM (.bin)",
                order=22,
                handler=lambda: target.save_rom(interactive=True),
            ),
            MenuItemSpec(
                item_id="rom.save_as",
                label="Save ROM As (.bin)...",
                shortcut="Ctrl+Shift+S",
                order=24,
                handler=target.prompt_save_rom_as,
            ),
            MenuItemSpec(
                item_id="rom.export",
                label="Export Copy (.bin)...",
                order=25,
                handler=target.prompt_export_rom,
            ),
            MenuItemSpec(
                item_id="rom.close",
                label="Close Active ROM",
                order=27,
                handler=lambda: target.close_rom(interactive=True),
            ),
            MenuItemSpec(
                item_id="rom.builder",
                label="Custom ROM Builder...",
                separator_before=True,
                order=28,
                handler=target.open_rom_builder,
            ),
            MenuItemSpec(
                item_id="rom.compare",
                label="Load Compare ROM (.bin)...",
                separator_before=True,
                order=30,
                handler=target.prompt_load_compare,
            ),
            MenuItemSpec(
                item_id="rom.compare_open",
                label="Compare Against Open ROM...",
                order=32,
                handler=target.prompt_compare_open_rom,
            ),
            MenuItemSpec(
                item_id="rom.clear_compare",
                label="Clear Compare ROM",
                order=35,
                handler=target.clear_compare,
            ),
            MenuItemSpec(
                item_id="rom.def_manager",
                label="Definition Manager...",
                order=38,
                handler=target.open_definition_manager,
            ),
            MenuItemSpec(
                item_id="rom.load_defs",
                label="Load Definition Pack (.xml / .json / .zip)...",
                order=40,
                handler=target.prompt_load_defs,
            ),
            MenuItemSpec(
                item_id="rom.info",
                label="ROM Info & Checksums...",
                separator_before=True,
                order=50,
                handler=target.open_info_dialog,
            ),
            MenuItemSpec(
                item_id="rom.diff",
                label="ROM Diff Summary...",
                order=55,
                handler=target.open_diff_dialog,
            ),
            MenuItemSpec(
                item_id="rom.view.current",
                label="Compare View: Current",
                separator_before=True,
                checkable=True,
                order=60,
                handler=lambda: target.set_compare_view("current"),
            ),
            MenuItemSpec(
                item_id="rom.view.compare",
                label="Compare View: Compare ROM",
                checkable=True,
                order=62,
                handler=lambda: target.set_compare_view("compare"),
            ),
            MenuItemSpec(
                item_id="rom.view.delta",
                label="Compare View: Delta",
                checkable=True,
                order=64,
                handler=lambda: target.set_compare_view("delta"),
            ),
            MenuItemSpec(
                item_id="rom.view.pct_diff",
                label="Compare View: % Diff",
                checkable=True,
                order=66,
                handler=lambda: target.set_compare_view("pct_diff"),
            ),
            MenuItemSpec(
                item_id="rom.undo",
                label="Undo ROM Edit",
                separator_before=True,
                order=70,
                handler=target.undo_edit,
            ),
            MenuItemSpec(
                item_id="rom.redo",
                label="Redo ROM Edit",
                order=75,
                handler=target.redo_edit,
            ),
            MenuItemSpec(
                item_id="rom.revert_all",
                label="Revert All ROM Changes to Stock",
                order=80,
                handler=lambda: target.revert_all(confirm=True),
            ),
            MenuItemSpec(
                item_id="rom.live.toggle_arm",
                label="Enable Live Edit",
                separator_before=True,
                checkable=True,
                order=82,
                handler=lambda: target.toggle_live_tuning_arm(interactive=True),
            ),
            MenuItemSpec(
                item_id="rom.live.revert_all",
                label="Revert RAM to Flash",
                order=83,
                handler=lambda: target.live_revert_all(interactive=True),
            ),
            MenuItemSpec(
                item_id="rom.live.verify",
                label="Verify RAM Readback",
                order=84,
                handler=lambda: target.live_verify_readback(interactive=True),
            ),
            MenuItemSpec(
                item_id="rom.live.reconnect",
                label="Reconnect Sync",
                order=85,
                handler=lambda: target.live_reconnect_sync(interactive=True),
            ),
            MenuItemSpec(
                item_id="rom.live.commit_flash",
                label="Commit Changes to Flash...",
                order=86,
                handler=target.commit_live_to_rom_flash,
            ),
            MenuItemSpec(
                item_id="rom.reset_trails",
                label="Reset All Snake Trails",
                separator_before=True,
                order=90,
                handler=lambda: target.tracker.reset(scope="trail"),
            ),
            MenuItemSpec(
                item_id="rom.reset_hits",
                label="Reset All Hit Counts",
                order=95,
                handler=lambda: target.tracker.reset(scope="hits"),
            ),
        ),
    )
