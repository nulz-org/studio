"""ROM compare, cross-ROM copy, and compare-session prompt helpers for RomWorkbenchPlugin."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path

from PySide6.QtWidgets import QInputDialog, QMessageBox

from nulz.qt_ui.rom.plugin_live import _RomPluginLiveBase
from nulz.rom.manager import (
    CrossRomCopyResult,
    copy_table_from_compare,
    find_matching_table_with_fallback,
)
from nulz.rom.ops import compute_compare_counts


class _RomPluginCompareBase(_RomPluginLiveBase):
    """Compare ROM loading, open-ROM comparison, and table copy flows."""

    def load_compare(self, path: Path | str) -> list[str]:
        if self.session is None:
            raise ValueError("Open a primary ROM (.bin) first.")
        notes = self.session.load_compare(
            path,
            pack=self._current_pack(),
            checksum_registry=self.window.plugin_host.checksums,
            resolver_registry=self.window.plugin_host.rom_image_resolvers,
            overlay_registry=self.window.plugin_host.rom_overlay_providers,
        )
        entry = self.session_manager.active_entry
        if entry is not None:
            entry.compare_session_id = None
        diff_n = len(compute_compare_counts(self.session))
        self._refresh_open_cards()
        self._refresh_chrome()
        cmp_lbl = self.session.compare_label or Path(path).name
        self.window.toasts.push(
            f"Comparing {self.session.definition.rom_id.xmlid} against {cmp_lbl} "
            f"\u00b7 {diff_n} differing table(s)"
        )
        return notes

    def compare_with_open_rom(self, compare_session_id: str) -> None:
        active_sid = self.session_manager.active_session_id
        session = self.session
        if active_sid is None or session is None:
            raise ValueError("Open a primary ROM (.bin) first.")
        self.session_manager.set_compare_session(active_sid, compare_session_id)
        cmp_entry = self.session_manager.entry(compare_session_id)
        diff_n = len(compute_compare_counts(session))
        self._refresh_open_cards()
        self._refresh_chrome()
        self.window.toasts.push(
            f"Comparing {session.definition.rom_id.xmlid} against {cmp_entry.display_title()} "
            f"\u00b7 {diff_n} differing table(s)"
        )

    def _apply_compare_session_choice(self, session_id: str) -> None:
        try:
            self.compare_with_open_rom(session_id)
        except Exception as exc:  # noqa: BLE001
            QMessageBox.warning(self.window, "Compare Error", str(exc))

    def prompt_compare_rom(self) -> None:
        """Smart Compare: auto-compare single other ROM, choose among 2+, or browse .bin."""
        if self.session is None:
            QMessageBox.information(self.window, "Compare ROM", "Open a primary ROM (.bin) first.")
            return
        others = self.session_manager.other_sessions()
        if not others:
            self.prompt_load_compare()
            return
        active_entry = self.session_manager.active_entry
        if len(others) == 1 and (
            active_entry is None or active_entry.compare_session_id != others[0].session_id
        ):
            self._apply_compare_session_choice(others[0].session_id)
            return
        browse_label = "Browse .bin..."
        clear_label = "Clear Compare"
        labels = [f"[{idx + 1}] {e.display_title()}" for idx, e in enumerate(others)]
        label_map = dict(zip(labels, others, strict=True))
        choices = [*labels, browse_label]
        if self.session.has_compare:
            choices.append(clear_label)
        editable = False
        chosen_label, ok = QInputDialog.getItem(
            self.window,
            "Compare ROM",
            "Select an open ROM to compare against, or browse for a .bin file:",
            choices,
            0,
            editable,
        )
        if not ok or not chosen_label:
            return
        if chosen_label == browse_label:
            self.prompt_load_compare()
        elif chosen_label == clear_label:
            self.clear_compare()
        elif chosen_label in label_map:
            self._apply_compare_session_choice(label_map[chosen_label].session_id)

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
        label_map = dict(zip(labels, others, strict=True))
        editable = False
        chosen_label, ok = QInputDialog.getItem(
            self.window,
            "Compare Against Open ROM",
            "Select open ROM to compare against active ROM:",
            labels,
            0,
            editable,
        )
        if not ok or not chosen_label:
            return
        match = label_map.get(chosen_label)
        if match is not None:
            try:
                self.compare_with_open_rom(match.session_id)
            except Exception as exc:  # noqa: BLE001
                QMessageBox.warning(self.window, "Compare Error", str(exc))

    def _on_copy_table_from_open_rom(self, source_session_id: str, target_table_id: str) -> None:
        try:
            self.copy_table_from_open_rom(source_session_id, target_table_id)
        except Exception as exc:  # noqa: BLE001
            QMessageBox.warning(self.window, "Copy Table Failed", str(exc))

    def _on_copy_table_from_compare(self, target_table_id: str) -> None:
        try:
            self.copy_table_from_compare(target_table_id)
        except Exception as exc:  # noqa: BLE001
            QMessageBox.warning(self.window, "Copy Table Failed", str(exc))

    def _push_copy_toast(self, result: CrossRomCopyResult) -> None:
        ax_note = (
            f" + {'/'.join(a.upper() for a in result.axes_copied)} axis"
            if result.axes_copied
            else ""
        )
        base_note = " (Stock base)" if result.via_base_fallback else ""
        warn_note = f" ({result.warnings[0]})" if result.warnings else ""
        self.window.toasts.push(
            f"Copied {result.table_name} ({result.cells_copied} cell(s){ax_note}) "
            f"from {result.source_rom_id}{base_note}{warn_note}"
        )

    def copy_table_from_compare(
        self,
        target_table_id: str,
        *,
        copy_axes: bool = True,
    ) -> CrossRomCopyResult:
        if self.session is None:
            raise ValueError("No active ROM is loaded.")
        result = copy_table_from_compare(self.session, target_table_id, copy_axes=copy_axes)
        self._on_rom_edited()
        self._refresh_open_cards()
        self._push_copy_toast(result)
        return result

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
        matched = find_matching_table_with_fallback(
            dst_tbl,
            src_sess.definition,
            source_base_def=self.session.base_definition,
            target_base_def=src_sess.base_definition,
        )
        if matched is None:
            raise KeyError(
                f"Table {dst_tbl.name!r} not found in source ROM {src_sess.definition.rom_id.xmlid}"
            )
        src_tbl, via_fallback = matched
        result = self.session_manager.copy_table(
            source_session_id,
            active_sid,
            src_tbl.id,
            target_table_id=target_table_id,
            copy_axes=copy_axes,
        )
        if via_fallback:
            result = replace(result, via_base_fallback=True)
        self._on_rom_edited()
        self._refresh_open_cards()
        self._push_copy_toast(result)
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


__all__ = ["_RomPluginCompareBase"]
