"""Definition pack management, ROM open/save/export/close, and cross-ROM comparison."""

from __future__ import annotations

import contextlib
import os
from collections.abc import Iterable
from pathlib import Path
from typing import TYPE_CHECKING

from PySide6.QtWidgets import QMessageBox

from nulz import settings as dashboard_settings
from nulz.qt_ui.rom.compare_ui import session_allows_compare_view
from nulz.qt_ui.rom.dialogs import DefinitionManagerDialog
from nulz.qt_ui.rom.plugin_compare import _RomPluginCompareBase
from nulz.qt_ui.rom.plugin_core import ROM_DOCK_ID
from nulz.rom.def_manager import DefinitionManager, DefinitionSourceEntry
from nulz.rom.defs import RomDefinitionPack, default_definition_pack_path
from nulz.rom.manager import RomPathCollisionError

if TYPE_CHECKING:
    from collections.abc import Sequence

    from nulz.rom.codec import MirrorMismatch
    from nulz.rom.engine import RomSession
    from nulz.rom.manager import ManagedRomSession


class _RomPluginSessionsBase(_RomPluginCompareBase):
    """Definition sources, multi-ROM session lifecycle, compare, and save/export flows."""

    def _format_pack_summary(self) -> str:
        if self.pack is None or not self.pack.roms:
            return "No definitions loaded"
        loaded_n = sum(1 for st in self.def_manager.statuses() if st.loaded)
        if loaded_n > 1:
            return f"Defs loaded: {len(self.pack.roms)} ROMs ({loaded_n} sources)"
        src_name = "pack"
        if self.pack.source_path is not None:
            src_name = self._resolve_definition_source_info(self.pack.source_path).display_name
        return f"Defs loaded: {len(self.pack.roms)} ROMs ({src_name})"

    @staticmethod
    def _append_existing_path(candidates: list[Path], seen: set[str], path: Path | None) -> None:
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

    def _default_definition_candidates(self) -> list[Path]:
        """Return deduplicated default + plugin-bundled ROM definition paths."""
        candidates: list[Path] = []
        seen: set[str] = set()
        self._append_existing_path(candidates, seen, default_definition_pack_path())
        host = getattr(self.window, "plugin_host", None)
        bundled_fn = getattr(host, "bundled_rom_definition_paths", None)
        if callable(bundled_fn):
            with contextlib.suppress(Exception):
                raw_paths = bundled_fn()
                if isinstance(raw_paths, Iterable) and not isinstance(raw_paths, (str, bytes)):
                    for p in raw_paths:
                        if isinstance(p, (Path, os.PathLike, str)):
                            self._append_existing_path(candidates, seen, Path(p))
        return candidates

    def _clear_autoloaded_definitions(self) -> None:
        self.def_manager.replace_entries(())
        self.pack = None
        self._using_autoloaded_defs = True
        self.tree_dock.set_pack_summary(self._format_pack_summary())
        self._refresh_chrome()
        self.window.update_ecu_identity_label()

    def _autoload_default_definitions(self) -> None:
        """Auto-load unpersisted default / plugin-bundled ROM definitions."""
        candidates: list[Path] = []
        seen: set[str] = set()
        saved_defs = self.window.controller.settings.last_defs_path.strip()
        if saved_defs and "\x00" not in saved_defs:
            with contextlib.suppress(OSError, ValueError):
                self._append_existing_path(candidates, seen, Path(saved_defs))
        for cand in self._default_definition_candidates():
            self._append_existing_path(candidates, seen, cand)

        if not candidates:
            self._clear_autoloaded_definitions()
            return

        entries = [DefinitionSourceEntry(path=str(cand), enabled=True) for cand in candidates]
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
            self._clear_autoloaded_definitions()

    def refresh_plugin_definitions(self) -> None:
        """Re-sync auto-loaded plugin definitions after live plugin install/toggle."""
        saved_sources = self.window.controller.settings.definition_sources
        sources_configured = bool(
            getattr(self.window.controller.settings, "definition_sources_configured", False)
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
                dashboard_settings.DefinitionSourceSetting(path=e.path, enabled=e.enabled)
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
                dashboard_settings.DefinitionSourceSetting(path=e.path, enabled=e.enabled)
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
            source_info_resolver=self._resolve_definition_source_info,
            dialogs=self.window.services.dialogs,
            parent=self.window,
        )
        if dlg.exec() == DefinitionManagerDialog.DialogCode.Accepted:
            pack = self.apply_definition_sources(dlg.result_entries(), persist=True)
            self.window.toasts.push(
                f"Definition Manager: {len(pack.roms)} ROM definition(s) active"
            )

    def _prompt_mirror_parity_warning(
        self, sess: RomSession, mismatches: list[MirrorMismatch]
    ) -> None:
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
                self.window.toasts.push(f"Resynced {synced} mirrored region(s) from primary")
        elif clicked is inspect_btn:
            self.open_info_dialog()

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
        can_keep_view = reused_same_active and session_allows_compare_view(sess)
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
            self.window.dock_host.set_dock_visible(ROM_DOCK_ID, visible=True)
        cs_note = (
            "" if sess.has_checksum_provider else " \u00b7 no checksum module (manual override)"
        )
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
                self._prompt_mirror_parity_warning(sess, mismatches)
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

    def _confirm_close_single_dirty(self, sid: str) -> bool:
        entry = self.session_manager.entry(sid)
        change_txt = self._dirty_summary_text(entry.session)
        box = QMessageBox(self.window)
        box.setIcon(QMessageBox.Icon.Warning)
        box.setWindowTitle("Unsaved ROM Changes")
        box.setText(f"ROM {entry.display_title()} has unsaved changes ({change_txt}).")
        box.setInformativeText("Do you want to save your changes before closing this ROM?")
        save_btn = box.addButton(QMessageBox.StandardButton.Save)
        discard_btn = box.addButton(QMessageBox.StandardButton.Discard)
        cancel_btn = box.addButton(QMessageBox.StandardButton.Cancel)
        box.setDefaultButton(save_btn)
        box.exec()
        clicked = box.clickedButton()
        if clicked is save_btn:
            return self.save_rom(sid, interactive=True) is not None
        return clicked is discard_btn and clicked is not cancel_btn

    def close_rom(self, session_id: str | None = None, *, interactive: bool = True) -> bool:
        sid = session_id or self.session_manager.active_session_id
        if sid is None:
            return True
        entry = self.session_manager.entry(sid)
        if entry.is_dirty and interactive and not self._confirm_close_single_dirty(sid):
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
        if (active is None or active_changed or lost_compare) and (
            active is None or not active.has_compare
        ):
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
        box.setInformativeText("Save changes before closing?\n\n" + "\n".join(lines))
        save_btn = box.addButton(QMessageBox.StandardButton.Save)
        discard_btn = box.addButton(QMessageBox.StandardButton.Discard)
        cancel_btn = box.addButton(QMessageBox.StandardButton.Cancel)
        box.setDefaultButton(save_btn)
        box.exec()
        clicked = box.clickedButton()
        if clicked is save_btn:
            return all(
                self.save_rom(entry.session_id, interactive=True) is not None
                for entry in dirty
                if self.session_manager.has_session(entry.session_id)
            )
        return clicked is discard_btn and clicked is not cancel_btn

    def _preflight_save_checks(
        self, target: RomSession, *, interactive: bool, action_verb: str = "Save"
    ) -> tuple[bool, bool]:
        """Collect all save/export confirmations without mutating ``target`` on cancel."""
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
                f"ROM definition {target.definition.rom_id.xmlid} "
                "has no registered checksum module."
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

    def _confirm_save_path_collision(
        self,
        target_path: Path | str,
        conflicts: Sequence[ManagedRomSession],
    ) -> bool:
        if not conflicts:
            return True
        dest_name = Path(target_path).name or str(target_path)
        dirty_conflicts = [entry for entry in conflicts if entry.is_dirty]
        active_entry = self.session_manager.active_entry
        conflict_ids = {entry.session_id for entry in conflicts}
        clears_compare = bool(
            active_entry is not None and active_entry.compare_session_id in conflict_ids
        )
        box = QMessageBox(self.window)
        box.setIcon(QMessageBox.Icon.Warning)
        box.setWindowTitle("Target ROM Already Open")
        if len(conflicts) == 1:
            box.setText(
                f"File {dest_name} is already open in another ROM session "
                f"({conflicts[0].display_title()})."
            )
        else:
            box.setText(
                f"File {dest_name} is already open in {len(conflicts)} other ROM session(s)."
            )
        info_lines: list[str] = []
        if dirty_conflicts:
            dirty_list = "\n".join(
                f"- {entry.display_title()} ({self._dirty_summary_text(entry.session)})"
                for entry in dirty_conflicts
            )
            info_lines.append(
                "Overwriting this file will close the conflicting open session(s) and discard "
                "their unsaved changes, then bind the saved session to this file:\n\n" + dirty_list
            )
        else:
            info_lines.append(
                "Overwriting this file will close the conflicting open session(s) and "
                "bind the saved session to this file."
            )
        if clears_compare:
            info_lines.append("The active Compare link to the closed session will also be cleared.")
        box.setInformativeText("\n\n".join(info_lines))
        replace_label = (
            "Overwrite and Discard Other" if dirty_conflicts else "Overwrite and Close Other"
        )
        replace_role = (
            QMessageBox.ButtonRole.DestructiveRole
            if dirty_conflicts
            else QMessageBox.ButtonRole.AcceptRole
        )
        replace_btn = box.addButton(replace_label, replace_role)
        cancel_btn = box.addButton(QMessageBox.StandardButton.Cancel)
        box.setDefaultButton(cancel_btn)
        box.exec()
        return box.clickedButton() is replace_btn

    def _sync_ui_after_save(
        self,
        sid: str,
        target: RomSession,
        out: Path,
        *,
        prev_active: RomSession | None,
        prev_had_compare: bool,
    ) -> None:
        active = self.session
        active_changed = active is not prev_active
        lost_compare = (
            not active_changed
            and prev_had_compare
            and not (active is not None and active.has_compare)
        )
        if (active is None or active_changed or lost_compare) and (
            active is None or not active.has_compare
        ):
            self.set_compare_view("current")
        if active_changed:
            self.tracker.set_session(active)
            self._sync_live_tuning_for_active_session()
            self.tree_dock.set_session(active)
            if active is not None:
                self._autobind_rom_placeholders()
        if sid == self.session_manager.active_session_id:
            self.window.controller.store_settings(last_rom_path=str(out.resolve()))
            self.window.controller.flush_settings()
        self._refresh_open_cards()
        self._refresh_chrome(tree_mode="rebuild" if (active_changed or lost_compare) else "badges")
        self.window.update_ecu_identity_label()
        if target.has_checksum_provider:
            self.window.toasts.push(f"Saved verified ROM \u00b7 {out.name}")
        else:
            self.window.toasts.push(f"Saved ROM (checksums not recalculated) \u00b7 {out.name}")

    def _resolve_save_collisions(
        self,
        sid: str,
        target_path: Path,
        *,
        interactive: bool,
        approved_ids: frozenset[str] = frozenset(),
    ) -> frozenset[str] | None:
        conflicts = self.session_manager.find_path_conflicts(target_path, exclude_session_id=sid)
        unapproved = tuple(c for c in conflicts if c.session_id not in approved_ids)
        if not unapproved:
            return approved_ids
        if not interactive:
            raise RomPathCollisionError(target_path.resolve(), unapproved)
        if not self._confirm_save_path_collision(target_path, unapproved):
            return None
        return approved_ids | {c.session_id for c in unapproved}

    def _save_session_to_path(
        self,
        sid: str,
        target_path: Path | str,
        *,
        interactive: bool,
        error_title: str,
        remember_export_dir: bool = False,
    ) -> Path | None:
        normalized_path = Path(target_path).expanduser()
        entry = self.session_manager.entry(sid)
        target = entry.session
        approved_ids = self._resolve_save_collisions(sid, normalized_path, interactive=interactive)
        if approved_ids is None:
            return None

        ok, need_resync = self._preflight_save_checks(
            target, interactive=interactive, action_verb="Save"
        )
        if not ok:
            return None
        approved_ids = self._resolve_save_collisions(
            sid, normalized_path, interactive=interactive, approved_ids=approved_ids
        )
        if approved_ids is None:
            return None
        if need_resync and target.resync_mirrors():
            self._on_rom_edited()
        if remember_export_dir:
            self.window.remember_dialog_dir("export_rom", str(normalized_path))

        prev_active = self.session
        prev_had_compare = bool(prev_active is not None and prev_active.has_compare)
        try:
            result = self.session_manager.save_session_as(
                sid,
                normalized_path,
                recalculate_checksums=True,
                on_collision=approved_ids or "error",
            )
        except Exception as exc:
            if interactive:
                QMessageBox.critical(self.window, error_title, str(exc))
                return None
            raise

        self._sync_ui_after_save(
            sid,
            target,
            result.path,
            prev_active=prev_active,
            prev_had_compare=prev_had_compare,
        )
        return result.path

    def save_rom(self, session_id: str | None = None, *, interactive: bool = True) -> Path | None:
        sid = session_id or self.session_manager.active_session_id
        if sid is None:
            return None
        entry = self.session_manager.entry(sid)
        target = entry.session
        if target.source_path is None:
            if interactive:
                return self.prompt_save_rom_as(session_id=sid)
            raise ValueError("ROM session has no source_path; use save_as() or export_rom().")
        return self._save_session_to_path(
            sid,
            target.source_path,
            interactive=interactive,
            error_title="Save ROM Failed",
        )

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
        chosen, _ = self.window.services.dialogs.save_file(
            self.window,
            "Save ROM As (.bin)",
            initial,
            "ROM Images (*.bin)",
        )
        if not chosen:
            return None
        return self._save_session_to_path(
            sid,
            chosen,
            interactive=True,
            error_title="Save ROM As Failed",
            remember_export_dir=True,
        )

    def export_rom(self, path: Path | str) -> Path:
        if self.session is None:
            raise ValueError("No ROM is currently loaded.")
        has_cs = self.session.has_checksum_provider
        out = self.session.export_file(path, recalculate_checksums=True)
        if has_cs:
            self.window.toasts.push(f"Exported verified ROM \u00b7 {out.name}")
        else:
            self.window.toasts.push(f"Exported ROM (checksums not recalculated) \u00b7 {out.name}")
        return out

    def prompt_load_defs(self) -> None:
        chosen, _ = self.window.services.dialogs.open_file(
            self.window,
            "Load ROM Definition Pack",
            self.window.dialog_dir("defs"),
            "ROM Definitions (*.xml *.json *.zip);;"
            "RomRaider ECU XML (*.xml);;"
            "Native JSON Packs (*.json *.zip);;"
            "All files (*)",
        )
        if not chosen:
            return
        self.window.remember_dialog_dir("defs", chosen)
        try:
            resolved = Path(chosen).expanduser().resolve()
            pack = self.load_definition_pack(resolved, persist=True, replace_sources=False)
            st0 = self.def_manager.statuses()[0]
            self.window.toasts.push(
                f"Loaded {st0.rom_count} ROM(s) from {resolved.name} ({len(pack.roms)} total)"
            )
        except Exception as exc:  # noqa: BLE001
            QMessageBox.warning(self.window, "Definition Pack Error", str(exc))

    def prompt_open_rom(self) -> None:
        if self._current_pack() is None:
            self.prompt_load_defs()
            if self._current_pack() is None:
                return
        chosen, _ = self.window.services.dialogs.open_file(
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
        except Exception as exc:  # noqa: BLE001
            QMessageBox.warning(self.window, "Open ROM Error", str(exc))

    def prompt_load_compare(self) -> None:
        if self.session is None:
            QMessageBox.information(self.window, "Compare ROM", "Open a primary ROM (.bin) first.")
            return
        chosen, _ = self.window.services.dialogs.open_file(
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
        except Exception as exc:  # noqa: BLE001
            QMessageBox.warning(self.window, "Compare Error", str(exc))

    def prompt_export_rom(self) -> None:
        if self.session is None:
            return
        default_name = f"{self.session.definition.rom_id.xmlid}-modified.bin"
        start_dir = self.window.dialog_dir("export_rom") or self.window.dialog_dir("rom")
        initial = str(Path(start_dir) / default_name) if start_dir else default_name
        chosen, _ = self.window.services.dialogs.save_file(
            self.window,
            "Export ROM Copy (.bin)",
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
        except Exception as exc:  # noqa: BLE001
            QMessageBox.critical(self.window, "Export ROM Failed", str(exc))
