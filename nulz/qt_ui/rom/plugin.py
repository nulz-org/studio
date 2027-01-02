"""Workbench extension plugin attaching the ROM calibration editor via registries."""

from __future__ import annotations

import contextlib
import re
import uuid
from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING

from PySide6.QtCore import QSize, Qt
from PySide6.QtGui import QIcon
from PySide6.QtWidgets import QMessageBox

from nulz import analytics as dashboard_analytics
from nulz import settings as dashboard_settings
from nulz.qt_ui.icons import render_icon
from nulz.qt_ui.rom.dialogs import (
    RomDiffSummaryDialog,
    RomInfoDialog,
    TablePropertiesDialog,
)
from nulz.qt_ui.rom.plugin_core import (
    _win_refresh_top_icons,
    _win_set_workspace,
    _win_sync_menu_states,
    _win_sync_workspace_ui,
)
from nulz.qt_ui.rom.plugin_live_popover import (
    _LiveTuningPopover,
    _LiveTuningSignalBridge,
)
from nulz.qt_ui.rom.plugin_menu import (
    ROM_DOCK_ID,
    ROM_DOCK_SPEC,
    ROM_MENU_ID,
    ROM_WIDGET_SPECS,
)
from nulz.qt_ui.rom.plugin_sessions import _RomPluginSessionsBase
from nulz.qt_ui.rom.widgets import (
    Rom2DWidgetCard,
    Rom3DWidgetCard,
    RomParamsWidgetCard,
)
from nulz.qt_ui.theme import ThemeTokens, scaled_px
from nulz.rom.ops import compute_compare_counts
from nulz.workspace import TabSpec, WidgetSpec, Workspace

if TYPE_CHECKING:
    from nulz.qt_ui.shell import DashboardMainWindow
    from nulz.rom.defs import RomDefinition, TableDef
    from nulz.rom.engine import RomSession


_OVERLAY_MAP_PREFIX_RE = re.compile(r"^Map\s+\d+\s*[-\u2013]\s*(.+)$")


class RomWorkbenchPlugin(_RomPluginSessionsBase):
    """Self-contained ROM calibration plugin registered solely through workbench extensions."""

    def _hide_tree_dock(self) -> None:
        self.window.dock_host.set_dock_visible(ROM_DOCK_ID, visible=False)
        self._refresh_chrome(tree_mode="none")

    def toggle_tree_dock(self) -> None:
        visible = self.window.dock_host.is_dock_visible(ROM_DOCK_ID)
        self.window.dock_host.set_dock_visible(ROM_DOCK_ID, visible=not visible)
        self._refresh_chrome(tree_mode="none")
        _win_refresh_top_icons(self.window)

    def _resolve_default_tables(self, session: RomSession | None) -> dict[str, TableDef | None]:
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
            WidgetSpec(
                id="rt-rpm",
                type="scale",
                title="ENGINE SPEED",
                ids=("rpm",),
                x=0,
                y=0,
                w=4,
                h=3,
                options={"face": "scale"},
            ),
            WidgetSpec(
                id="rt-load",
                type="instrument",
                title="CALCULATED LOAD",
                ids=("calculated_load",),
                x=4,
                y=0,
                w=4,
                h=3,
                options={"face": "history"},
            ),
            WidgetSpec(
                id="rt-bfs",
                type="instrument",
                title="BFS",
                ids=("bfs",),
                x=8,
                y=0,
                w=4,
                h=3,
                options={"face": "history"},
            ),
            WidgetSpec(
                id="rt-ign",
                type="instrument",
                title="TIMING COMMAND",
                ids=("final_timing",),
                x=12,
                y=0,
                w=4,
                h=3,
                options={"face": "history"},
            ),
            WidgetSpec(
                id="rt-knock",
                type="instrument",
                title="KNOCK RETARD",
                ids=("knock_timing_state",),
                x=16,
                y=0,
                w=4,
                h=3,
                options={
                    "face": "history",
                    "alerts": [{"channel": "knock_timing_state", "op": "<", "value": "0"}],
                },
            ),
            WidgetSpec(
                id="rt-ect",
                type="instrument",
                title="COOLANT",
                ids=("coolant",),
                x=20,
                y=0,
                w=4,
                h=3,
                options={"face": "history"},
            ),
            WidgetSpec(
                id="rt-maf",
                type="instrument",
                title="MAF BANK 1",
                ids=("maf_b1",),
                x=24,
                y=0,
                w=4,
                h=3,
                options={"face": "history"},
            ),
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
                options={
                    "table_id": fuel_tbl.id if fuel_tbl is not None else "",
                    "role": "fuel_main",
                },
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
                options={
                    "table_id": idle_tbl.id if idle_tbl is not None else "",
                    "role": "idle_2d",
                },
            )
        )
        widgets.append(
            WidgetSpec(
                id="rt-trace",
                type="plot",
                title="Tuning Trace",
                ids=("rpm", "bfs", "apc_command", "knock_timing_state"),
                x=14,
                y=21,
                w=14,
                h=5,
                options={"panes": [["rpm", "bfs"], ["apc_command", "knock_timing_state"]]},
            )
        )
        return TabSpec(id="tab-rom-tuning", name="ROM Tuning", widgets=tuple(widgets))

    def _init_starter_workspace(self) -> None:
        settings_path = getattr(self.window.controller, "settings_path", None)
        if settings_path is not None and Path(settings_path).is_file():
            reloaded = dashboard_settings.load(
                Path(settings_path),
                registry=self.window.widget_registry,
                dock_registry=self.window.dock_registry,
            )
            cur = self.window.controller.settings
            updated_presets = (
                reloaded.presets if reloaded.presets and reloaded.presets != cur.presets else None
            )
            updated_ws = (
                reloaded.workspace
                if reloaded.workspace is not None
                and (cur.workspace is None or reloaded.workspace != cur.workspace)
                else None
            )
            if updated_presets is not None or updated_ws is not None:
                next_settings = cur
                if updated_presets is not None:
                    next_settings = replace(next_settings, presets=updated_presets)
                if updated_ws is not None:
                    next_settings = replace(next_settings, workspace=updated_ws)
                    _win_set_workspace(self.window, updated_ws)
                self.window.controller.settings = next_settings
                _win_sync_workspace_ui(self.window)
                self.window.refresh_session_baseline_from_settings()
                if updated_ws is not None:
                    return
        # Always sync once after registering ROM widget factories so any saved ROM cards
        # rendered as PlaceholderWidgetCard during DashboardMainWindow.__init__ are upgraded.
        _win_sync_workspace_ui(self.window)

    def _should_sync_auto_table_title(
        self,
        title: str,
        cur_tbl: TableDef,
        prev_session: RomSession | None,
        prev_definition: RomDefinition | None = None,
    ) -> bool:
        clean = title.strip()
        if not clean or clean == cur_tbl.name:
            return False
        if prev_definition is not None:
            prev_def_tbl = prev_definition.table_by_id(cur_tbl.id)
            if prev_def_tbl is not None and clean == prev_def_tbl.name:
                return True
        if prev_session is not None:
            prev_tbl = prev_session.definition.table_by_id(cur_tbl.id)
            if prev_tbl is not None and clean == prev_tbl.name:
                return True
        if self.session is not None:
            base_tbl = self.session.base_definition.table_by_id(cur_tbl.id)
            if base_tbl is not None and clean == base_tbl.name:
                return True
        for entry in self.session_manager.sessions:
            other_tbl = entry.session.definition.table_by_id(cur_tbl.id)
            if other_tbl is not None and clean == other_tbl.name:
                return True
        m = _OVERLAY_MAP_PREFIX_RE.fullmatch(clean)
        return bool(m is not None and m.group(1).strip() == cur_tbl.name)

    def _rebind_widget_placeholder(
        self,
        w: WidgetSpec,
        resolved: dict[str, TableDef | None],
        valid_ids: set[str],
        *,
        prev_session: RomSession | None = None,
        prev_definition: RomDefinition | None = None,
    ) -> tuple[WidgetSpec, bool]:
        if w.type == "romparams":
            cat = str(w.options.get("category", "")).strip()
            clean = (w.title or "").strip()
            m = _OVERLAY_MAP_PREFIX_RE.fullmatch(clean) if cat else None
            if m is not None and m.group(1).strip() == cat and clean != cat:
                return replace(w, title=cat), True
            return w, False
        if w.type not in ("rom3d", "rom2d"):
            return w, False
        cur_tid = str(w.options.get("table_id", ""))
        role = str(w.options.get("role", ""))
        updated: WidgetSpec | None = None
        if (not cur_tid or cur_tid not in valid_ids) and role in resolved:
            target_tbl = resolved[role]
            if target_tbl is not None:
                self.tracker.watch_table(target_tbl.id)
                updated = replace(
                    w, title=target_tbl.name, options={**w.options, "table_id": target_tbl.id}
                )
            elif cur_tid:
                updated = replace(w, title="ROM Table", options={**w.options, "table_id": ""})
        elif cur_tid in valid_ids:
            self.tracker.watch_table(cur_tid)
            if self.session is not None:
                cur_tbl = self.session.table(cur_tid)
                if self._should_sync_auto_table_title(
                    w.title, cur_tbl, prev_session, prev_definition=prev_definition
                ):
                    updated = replace(w, title=cur_tbl.name)
        return (updated, True) if updated is not None else (w, False)

    def _autobind_rom_placeholders(
        self,
        *,
        prev_session: RomSession | None = None,
        prev_definition: RomDefinition | None = None,
    ) -> None:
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
                updated_w, w_changed = self._rebind_widget_placeholder(
                    w,
                    resolved,
                    valid_ids,
                    prev_session=prev_session,
                    prev_definition=prev_definition,
                )
                if w_changed:
                    changed = True
                new_widgets.append(updated_w)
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
            self.window.commit_workspace(next_ws, preserve_clean_state=True, paint=False)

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

        # Only focus an existing widget on the CURRENT active tab.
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
        dashboard_analytics.track(
            "rom_table_opened",
            {
                "widget_type": w_type,
                "has_compare": bool(self.session.has_compare),
                "has_mirror_group": bool(getattr(tbl, "mirror_group", "")),
            },
        )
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
                        if isinstance(card, RomParamsWidgetCard):
                            card.focus_parameter(focus_table_id)
                    return w
        type_spec = self.window.widget_registry.require("romparams")
        title = cat or "ROM Parameters"
        opts: dict[str, object] = {}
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
            with contextlib.suppress(KeyError):
                self.open_table_widget(table_id, col=col, row=row, force_new=True)

    def undo_edit(self) -> None:
        if self._compare_view != "current":
            self.window.toasts.push("Switch to Current view to edit cells")
            return
        if self.session is not None and self.session.undo() is not None:
            self._on_rom_edited()

    def redo_edit(self) -> None:
        if self._compare_view != "current":
            self.window.toasts.push("Switch to Current view to edit cells")
            return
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
            desc = f"{mod_n} modified cell(s)" if mod_n > 0 else f"{mod_bytes} modified byte(s)"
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
        dashboard_analytics.track(
            "rom_diff_viewed",
            {"diff_tables_count": len(self.session.modified_table_counts())},
        )

        def _jump(tid: str) -> None:
            self.open_table_widget(tid)

        dlg = RomDiffSummaryDialog(
            self.session,
            on_jump=_jump,
            on_changed=self._on_rom_edited,
            on_copy_from_compare=self.copy_table_from_compare,
            parent=self.window,
        )
        dlg.exec()

    def open_info_dialog(self) -> None:
        if self.session is None:
            self.prompt_open_rom()
            return
        dlg = RomInfoDialog(self.session, parent=self.window, on_changed=self._on_rom_edited)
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
        mode = self._compare_view
        for card in self.window.workspace_area.canvas.all_cards():
            if isinstance(card, (Rom3DWidgetCard, Rom2DWidgetCard, RomParamsWidgetCard)):
                card.refresh_from_session(view_mode=mode)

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

    def _build_status_pill_tooltip(self, session: RomSession) -> list[str]:
        rid = session.definition.rom_id.xmlid
        open_n = len(self.session_manager)
        mod_n = session.total_modified_cells()
        mod_bytes = session.modified_byte_count()
        tip_lines = [f"ROM: {rid}"]
        if open_n > 1:
            tip_lines.append(f"Open ROMs: {open_n}")
        if session.source_path is not None:
            tip_lines.append(f"File: {session.source_path}")
        if mod_n > 0:
            tip_lines.append(f"Modified cells: {mod_n}")
        elif mod_bytes > 0:
            tip_lines.append(f"Modified bytes: {mod_bytes}")
        if session.has_compare:
            cmp_lbl = session.compare_label or (
                str(session.compare_path) if session.compare_path is not None else "Compare ROM"
            )
            cmp_n = len(compute_compare_counts(session))
            tip_lines.append(f"Compare: {cmp_lbl} ({cmp_n} differing table(s))")
        if session.warnings:
            tip_lines.append("Warnings:")
            tip_lines.extend(f"  - {warning}" for warning in session.warnings[:5])
            if len(session.warnings) > 5:
                tip_lines.append(f"  ... and {len(session.warnings) - 5} more")
            tip_lines.append("Click to inspect ROM Info & Checksum details.")
        return tip_lines

    def _format_status_pill_text(
        self, session: RomSession, max_pill_w: int
    ) -> tuple[str, list[str]]:
        rid = session.definition.rom_id.xmlid
        fname = (
            session.source_path.name
            if session.source_path is not None
            else (
                session.suggested_save_path.name if session.suggested_save_path is not None else ""
            )
        )
        short_fname = (fname[:22] + "...") if len(fname) > 25 else fname
        mod_n = session.total_modified_cells()
        mod_bytes = session.modified_byte_count()
        open_n = len(self.session_manager)

        prefix_parts = [f"ROM {rid}"]
        if open_n > 1:
            prefix_parts.append(f"[{open_n}]")
        suffix_parts: list[str] = []
        if mod_n > 0:
            suffix_parts.append(f"*{mod_n}")
        elif mod_bytes > 0:
            suffix_parts.append(f"*{mod_bytes}B")
        elif session.never_saved:
            suffix_parts.append("*unsaved")
        if session.has_compare:
            suffix_parts.append("CMP")

        fm = self.status_pill.fontMetrics()
        icon_pad = scaled_px(20) if session.warnings else 0
        max_text_w = max(scaled_px(120), max_pill_w - scaled_px(26) - icon_pad)
        sep = " \u00b7 "
        fixed_parts = [*prefix_parts, *suffix_parts]
        if short_fname:
            fixed_w = fm.horizontalAdvance(sep.join(fixed_parts) + sep)
            avail_fname_w = max_text_w - fixed_w
            if avail_fname_w >= scaled_px(48):
                elided_fname = fm.elidedText(fname, Qt.TextElideMode.ElideMiddle, avail_fname_w)
                pill_text = sep.join([*prefix_parts, elided_fname, *suffix_parts])
            else:
                pill_text = fm.elidedText(
                    sep.join(fixed_parts), Qt.TextElideMode.ElideRight, max_text_w
                )
        else:
            pill_text = fm.elidedText(
                sep.join(fixed_parts),
                Qt.TextElideMode.ElideRight,
                max_text_w,
            )
        return pill_text, self._build_status_pill_tooltip(session)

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
            self.status_pill.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextOnly)
            self.status_pill.setIcon(QIcon())
            self.status_pill.setText("ROM: None")
            self.status_pill.setToolTip("No ROM image loaded (click to open ROM)")
            self.status_pill.setStyleSheet("")
            self._update_live_status_pill()
            self.window.refresh_window_title()
            _win_sync_menu_states(self.window, force=True)
            return

        mod_n = self.session.total_modified_cells()
        mod_bytes = self.session.modified_byte_count()
        dock_label = (
            f"ROM *{mod_n}"
            if mod_n > 0
            else ("ROM *" if (mod_bytes > 0 or self.session.never_saved) else "ROM")
        )
        self.rom_toggle_btn.setText(dock_label)
        self.window.dock_host.set_dock_title(ROM_DOCK_ID, dock_label)
        pill_text, tip_lines = self._format_status_pill_text(self.session, max_pill_w)
        has_warnings = bool(self.session.warnings)
        self.status_pill.setToolButtonStyle(
            Qt.ToolButtonStyle.ToolButtonTextBesideIcon
            if has_warnings
            else Qt.ToolButtonStyle.ToolButtonTextOnly
        )
        self.status_pill.setIcon(render_icon("warn", t.amber, ico_s) if has_warnings else QIcon())
        self.status_pill.setText(pill_text)
        self.status_pill.updateGeometry()
        self.status_pill.setToolTip("\n".join(tip_lines))
        self.status_pill.setStyleSheet("")
        self._update_live_status_pill()
        self.window.refresh_window_title()
        _win_sync_menu_states(self.window, force=True)


_WINDOW_ROM_PLUGIN_ATTR = "rom_plugin"


def install_rom_plugin(window: DashboardMainWindow) -> RomWorkbenchPlugin:
    """Attach the ROM calibration editor plugin to ``window`` via extension registries."""
    plugin = RomWorkbenchPlugin(window)
    setattr(window, _WINDOW_ROM_PLUGIN_ATTR, plugin)
    window.refresh_window_title()
    return plugin


__all__ = [
    "ROM_DOCK_ID",
    "ROM_DOCK_SPEC",
    "ROM_MENU_ID",
    "ROM_WIDGET_SPECS",
    "RomWorkbenchPlugin",
    "_LiveTuningPopover",
    "_LiveTuningSignalBridge",
    "install_rom_plugin",
]
