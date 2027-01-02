"""Definition pack management, ROM open/save/export/close, and cross-ROM comparison."""

from __future__ import annotations

import os
from pathlib import Path
from typing import TYPE_CHECKING

from PySide6.QtWidgets import QMessageBox

from nulz.qt_ui import _shell_onboarding as _onboarding
from nulz.qt_ui.rom.compare_ui import session_allows_compare_view
from nulz.qt_ui.rom.dialogs import DefinitionManagerDialog
from nulz.qt_ui.rom.plugin_compare import _RomPluginCompareBase
from nulz.qt_ui.rom.plugin_core import ROM_DOCK_ID
from nulz.qt_ui.rom.plugin_def_ownership import (
    apply_definition_sources as _apply_definition_sources,
)
from nulz.qt_ui.rom.plugin_def_ownership import (
    collect_bundled_plugin_definition_paths,
    load_effective_sources,
    norm_resolved_path,
)
from nulz.qt_ui.rom.plugin_def_ownership import (
    load_definition_pack_into_plugin as _load_definition_pack_into_plugin,
)
from nulz.qt_ui.rom.plugin_def_ownership import (
    refresh_plugin_definitions as _refresh_plugin_definitions,
)
from nulz.qt_ui.rom.plugin_def_ownership import (
    restore_and_migrate_definition_sources as _restore_and_migrate_definition_sources,
)
from nulz.rom.defs import RomDefinitionPack, default_definition_pack_path
from nulz.rom.manager import RomPathCollisionError

if TYPE_CHECKING:
    from collections.abc import Sequence

    from nulz.rom.codec import MirrorMismatch
    from nulz.rom.def_manager import DefinitionSourceEntry
    from nulz.rom.engine import RomSession
    from nulz.rom.manager import ManagedRomSession


class _RomPluginSessionsBase(_RomPluginCompareBase):
    """Definition sources, multi-ROM session lifecycle, compare, and save/export flows."""

    def _format_pack_summary(self) -> str:
        if self.pack is None or not self.pack.roms:
            return _onboarding.format_missing_defs_pack_summary(self.window)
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
        for path in collect_bundled_plugin_definition_paths(self.window):
            self._append_existing_path(candidates, seen, path)
        return candidates

    def _clear_autoloaded_definitions(self) -> None:
        self.def_manager.replace_entries(())
        self.pack = None
        self._using_autoloaded_defs = True
        self.tree_dock.set_pack_summary(self._format_pack_summary())
        self._refresh_chrome()
        self.window.update_ecu_identity_label()

    def _restore_and_migrate_definition_sources(self) -> None:
        _restore_and_migrate_definition_sources(self)

    def _autoload_default_definitions(self) -> None:
        """Auto-load unpersisted default / plugin-bundled ROM definitions."""
        self._include_plugin_bundled_defs = True
        self._using_autoloaded_defs = True
        self._ephemeral_replace_only = False
        load_effective_sources(
            self,
            (),
            include_plugin_bundled=True,
            last_defs_path=self.window.controller.settings.last_defs_path,
        )
        self.tree_dock.set_pack_summary(self._format_pack_summary())
        self._refresh_chrome()
        self.window.update_ecu_identity_label()

    def refresh_plugin_definitions(self) -> None:
        """Re-sync dynamic plugin-bundled ROM definitions alongside persisted user sources."""
        _refresh_plugin_definitions(self)

    def _rebind_open_sessions(self) -> None:
        """Rebind open ROM sessions, invalidate tracker caches, and refresh ROM UI."""
        active = self.session
        prev_def = active.definition if active is not None else None
        if self.session_manager.sessions:
            self.session_manager.rebind_definitions(self.pack)
        self.tracker.invalidate_bindings()
        self._teardown_live_tuning()
        self._sync_live_tuning_for_active_session()
        self._refresh_live_tuning_ui()
        active = self.session
        if active is not None:
            if not session_allows_compare_view(active):
                self._compare_view = "current"
            self.tree_dock.set_open_sessions(
                self.session_manager.sessions,
                self.session_manager.active_session_id,
            )
            self.tree_dock.set_session(active)
            self._stage_open_cards_view_mode()
            self._autobind_rom_placeholders(prev_session=active, prev_definition=prev_def)
            self._refresh_open_cards()
        self.tree_dock.set_pack_summary(self._format_pack_summary())
        self._refresh_chrome(tree_mode="none" if active is not None else "badges")
        self.window.update_ecu_identity_label()

    def on_plugins_reloaded(self) -> None:
        """Rebind open ROM sessions, tracker bindings, and Live Tuning after plugin reload."""
        self._rebind_open_sessions()

    def apply_definition_sources(
        self,
        entries: Sequence[DefinitionSourceEntry],
        *,
        persist: bool = True,
    ) -> RomDefinitionPack:
        return _apply_definition_sources(self, entries, persist=persist)

    def load_definition_pack(
        self,
        path: Path | str,
        *,
        persist: bool = True,
        replace_sources: bool = True,
    ) -> RomDefinitionPack:
        return _load_definition_pack_into_plugin(
            self, path, persist=persist, replace_sources=replace_sources
        )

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
        prev_active = self.session
        sid, sess = self.session_manager.open_image(
            resolved, self.pack, activate=True, reuse_existing=reuse_existing
        )
        reused_same_active = reuse_existing and sid == prev_active_id
        if persist:
            self.window.controller.store_settings(last_rom_path=str(resolved))
            self.window.controller.flush_settings()
        self._sync_active_session_ui(
            active_changed=not reused_same_active,
            prev_session=None if reused_same_active else prev_active,
            tree_mode="badges" if reused_same_active else "rebuild",
        )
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

    def open_rom_bytes(  # noqa: PLR0913
        self,
        image_bytes: bytes | bytearray,
        *,
        label: str | None = None,
        suggested_save_path: Path | str | None = None,
        never_saved: bool = True,
        reveal_dock: bool = True,
        interactive: bool = True,
    ) -> RomSession:
        prev_active = self.session
        _sid, sess = self.session_manager.open_bytes(
            bytes(image_bytes),
            self.pack,
            label=label,
            suggested_save_path=suggested_save_path,
            never_saved=never_saved,
            activate=True,
        )
        self._sync_active_session_ui(
            active_changed=True,
            prev_session=prev_active,
            tree_mode="rebuild",
        )
        if reveal_dock:
            self.window.dock_host.set_dock_visible(ROM_DOCK_ID, visible=True)
        cs_note = (
            "" if sess.has_checksum_provider else " \u00b7 no checksum module (manual override)"
        )
        self.window.toasts.push(
            f"Opened built ROM {sess.definition.rom_id.xmlid} \u00b7 "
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
        prev_active = self.session
        sess = self.session_manager.set_active(session_id)
        self._sync_active_session_ui(
            active_changed=True,
            prev_session=prev_active,
            tree_mode="rebuild",
        )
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
        self._sync_active_session_ui(
            active_changed=active_changed,
            prev_session=prev_active if active_changed else None,
            force_current_view=lost_compare,
            tree_mode="rebuild" if active_changed else "badges",
        )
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
        if len(dirty) > 1:
            box.setText(f"{len(dirty)} open ROM image(s) have unsaved changes.")
        elif dirty[0].session.never_saved:
            box.setText(f"Unsaved built ROM image: {dirty[0].display_title()}.")
        else:
            box.setText(f"ROM {dirty[0].display_title()} has unsaved changes.")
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
        if not target.has_checksum_provider and not _onboarding.confirm_manual_override_save(
            self.window, target, action_verb=action_verb
        ):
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
        if sid == self.session_manager.active_session_id:
            self.window.controller.store_settings(last_rom_path=str(out.resolve()))
            self.window.controller.flush_settings()
        self._sync_active_session_ui(
            active_changed=active_changed,
            prev_session=prev_active if active_changed else None,
            force_current_view=lost_compare,
            tree_mode="rebuild" if (active_changed or lost_compare) else "badges",
        )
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

    def _default_save_location(self, target: RomSession) -> tuple[str, str]:
        fallback_dir = self.window.dialog_dir("export_rom") or self.window.dialog_dir("rom")
        if target.source_path is not None:
            return target.source_path.name, str(target.source_path.parent)
        sugg = target.suggested_save_path
        if sugg is not None:
            parent_str = str(sugg.parent)
            start_dir = parent_str if parent_str not in {"", "."} else fallback_dir
            return sugg.name, start_dir
        return f"{target.definition.rom_id.xmlid}-modified.bin", fallback_dir

    def prompt_save_rom_as(self, session_id: str | None = None) -> Path | None:
        sid = session_id or self.session_manager.active_session_id
        if sid is None:
            return None
        entry = self.session_manager.entry(sid)
        target = entry.session
        default_name, start_dir = self._default_save_location(target)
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
            statuses = self.def_manager.statuses()
            _, resolved_key = norm_resolved_path(resolved)
            st0 = next(
                (st for st in statuses if norm_resolved_path(st.entry.path)[1] == resolved_key),
                statuses[0],
            )
            self.window.toasts.push(
                f"Loaded {st0.rom_count} ROM(s) from {resolved.name} ({len(pack.roms)} total)"
            )
        except Exception as exc:  # noqa: BLE001
            QMessageBox.warning(self.window, "Definition Pack Error", str(exc))

    def _retry_open_rom_after_action(self, chosen: str, action: str) -> None:
        prev_pack = self._current_pack()
        if action == "catalog":
            self.window.open_plugins_dialog(initial_tab="catalog")
        else:
            self.open_definition_manager()
        if self._current_pack() is not prev_pack and self._current_pack() is not None:
            try:
                self.open_rom(chosen)
            except Exception as retry_exc:  # noqa: BLE001
                QMessageBox.warning(self.window, "Open ROM Error", str(retry_exc))

    def prompt_open_rom(self) -> None:
        if self._current_pack() is None:
            choice = _onboarding.prompt_missing_rom_definitions_choice(self.window)
            if choice == "catalog":
                self.window.open_plugins_dialog(initial_tab="catalog")
            elif choice == "local":
                self.prompt_load_defs()
            else:
                return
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
        except OSError as exc:
            QMessageBox.warning(self.window, "Open ROM Error", str(exc))
        except Exception as exc:  # noqa: BLE001
            choice = _onboarding.prompt_missing_rom_definitions_choice(
                self.window, error_detail=str(exc)
            )
            if choice in {"catalog", "defs"}:
                self._retry_open_rom_after_action(chosen, choice)
            elif choice == "none":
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
        default_name, start_dir = self._default_save_location(self.session)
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
