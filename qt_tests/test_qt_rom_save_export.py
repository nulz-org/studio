"""Offscreen PySide6 tests for ROM Save As / Export Copy workflows and path collision handling."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

import pytest
from PySide6.QtWidgets import QMessageBox

from nulz import cli
from nulz.qt_ui.rom import install_rom_plugin
from nulz.qt_ui.services import QtDialogService, WorkbenchServices
from nulz.qt_ui.shell import DashboardMainWindow
from nulz.rom import RomPathCollisionError
from qt_tests._qt_rom_helpers import (
    SyntheticLayoutChecksumProvider,
    create_synthetic_rom_and_pack,
    ensure_qapp,
)

if TYPE_CHECKING:
    from pathlib import Path


@pytest.fixture(scope="module")
def qt_app():
    return ensure_qapp(["pytest-qt-rom-save-export"])


@dataclass(frozen=True)
class _StubSaveDialogService(QtDialogService):
    """Dialog service returning queued file paths and recording captions/initial paths."""

    native: bool = False
    responses: list[str] = field(default_factory=list)
    calls: list[tuple[str, str, str]] = field(default_factory=list)

    def save_file(
        self,
        parent: Any,
        caption: str,
        start_dir: str = "",
        name_filter: str = "",
    ) -> tuple[str, str]:
        self.calls.append((caption, start_dir, name_filter))
        chosen = self.responses.pop(0) if self.responses else ""
        return chosen, name_filter


def _make_window(tmp_path: Path, dialogs: QtDialogService) -> DashboardMainWindow:
    settings_path = tmp_path / "settings.json"
    plan = cli.parse_cli(
        [
            "--demo",
            "--no-auto-connect",
            "--no-log-file",
            "--settings",
            str(settings_path),
        ]
    )
    assert isinstance(plan, cli.LaunchDashboard)
    window = DashboardMainWindow(plan, services=WorkbenchServices(dialogs=dialogs))
    window.plugin_host.checksums.register(SyntheticLayoutChecksumProvider())
    return window


def test_tree_dock_save_as_switches_active_session_and_preserves_invariants(
    qt_app, tmp_path: Path
) -> None:
    pack_path, rom_path = create_synthetic_rom_and_pack(tmp_path)
    saved_v2 = tmp_path / "syn01_tune_v2.bin"
    detached_copy = tmp_path / "syn01_detached_copy.bin"

    dialogs = _StubSaveDialogService(responses=[str(saved_v2), str(detached_copy)])
    window = _make_window(tmp_path, dialogs)
    try:
        plugin = install_rom_plugin(window)
        plugin.load_definition_pack(pack_path, persist=True)
        session = plugin.open_rom(rom_path, persist=True, interactive=False)
        assert plugin.tree_dock.export_btn.fullText() == "Save As"
        assert "switch active session" in plugin.tree_dock.export_btn.toolTip().lower()

        tbl = session.definition.table_by_name("Main Cam Target")
        assert tbl is not None
        orig_val = session.read_cell(tbl.id, 0, 0)
        stock_snapshot = bytes(session.stock_bytes)
        session.write_table_cells(tbl.id, {(0, 0): orig_val + 2.5})
        plugin._on_rom_edited()
        assert session.is_dirty
        assert f"{rom_path.name}*" in window.windowTitle()
        assert "*" in plugin.tree_dock.rom_selector.currentText()

        # Clicking the tree dock quick-action button invokes Save ROM As and rebinds in place.
        plugin.tree_dock.export_btn.click()
        qt_app.processEvents()

        assert dialogs.calls[0][0] == "Save ROM As (.bin)"
        assert saved_v2.is_file()
        assert session.source_path == saved_v2.resolve()
        assert not session.is_dirty
        assert plugin.session_manager.active_entry is not None
        assert plugin.session_manager.active_entry.label == saved_v2.name
        assert plugin.tree_dock.rom_selector.currentText() == f"SYN01 \u00b7 {saved_v2.name}"
        assert saved_v2.name in plugin.tree_dock.info_label.text()
        assert str(saved_v2.resolve()) in plugin.tree_dock.info_label.toolTip()
        assert str(saved_v2.resolve()) in plugin.tree_dock.rom_id_badge.toolTip()
        assert saved_v2.name in plugin.status_pill.text()
        assert str(saved_v2.resolve()) in plugin.status_pill.toolTip()
        assert window.windowTitle().startswith(f"{saved_v2.name} \u00b7 ")
        assert window.controller.settings.last_rom_path == str(saved_v2.resolve())
        window.controller.wait_background(2.0)

        # Checksums were recalculated & synced into working; stock_bytes and Undo remain intact.
        report = session.verify_checksums(source="current")
        assert report is not None and report.valid
        assert saved_v2.read_bytes() == bytes(session.working)
        assert session.stock_bytes == stock_snapshot
        assert session.total_modified_cells() == 1
        assert session.can_undo

        # Undo restores both the cell and synced checksums while keeping the rebound path.
        plugin.undo_edit()
        assert session.read_cell(tbl.id, 0, 0) == pytest.approx(orig_val, abs=1e-4)
        assert session.source_path == saved_v2.resolve()
        assert session.is_dirty
        assert session.can_redo
        plugin.redo_edit()
        assert not session.is_dirty

        # Menu "Export Copy (.bin)..." writes a detached copy without rebinding the active session.
        session.write_table_cells(tbl.id, {(0, 1): session.read_cell(tbl.id, 0, 1) + 1.0})
        plugin._on_rom_edited()
        assert session.is_dirty

        window._menu_actions["rom.export"].trigger()
        qt_app.processEvents()

        assert dialogs.calls[1][0] == "Export ROM Copy (.bin)"
        assert detached_copy.is_file()
        assert session.source_path == saved_v2.resolve()
        assert session.is_dirty
        assert plugin.tree_dock.rom_selector.currentText() == f"SYN01 \u00b7 {saved_v2.name} *"
        assert window.controller.settings.last_rom_path == str(saved_v2.resolve())
        assert detached_copy.name not in plugin.status_pill.text()
    finally:
        window.shutdown()

    # Restarting Studio restores the rebound saved_v2.bin as the active ROM.
    restarted = _make_window(tmp_path, _StubSaveDialogService())
    try:
        plugin2 = install_rom_plugin(restarted)
        assert plugin2.session is not None
        assert plugin2.session.source_path == saved_v2.resolve()
        assert plugin2.tree_dock.rom_selector.currentText() == f"SYN01 \u00b7 {saved_v2.name}"
    finally:
        restarted.shutdown()


def test_save_as_path_collision_cancel_replace_compare_cleanup_and_other_dir(
    qt_app, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pack_path, rom_a = create_synthetic_rom_and_pack(tmp_path)
    rom_b = tmp_path / "tune_b.bin"
    rom_c = tmp_path / "tune_c.bin"
    other_dir = tmp_path / "other"
    other_dir.mkdir()
    rom_b_other_dir = other_dir / "tune_b.bin"
    rom_b.write_bytes(rom_a.read_bytes())
    rom_c.write_bytes(rom_a.read_bytes())

    dialogs = _StubSaveDialogService(
        responses=[
            str(rom_b),  # 1) collide with dirty rom_b -> cancel
            str(rom_b),  # 2) collide with dirty rom_b -> accept (Overwrite and Discard Other)
            str(rom_c),  # 3) collide with clean rom_c -> accept (Overwrite and Close Other)
            str(rom_b_other_dir),  # 4) same basename in another directory -> no collision dialog
        ]
    )
    window = _make_window(tmp_path, dialogs)
    try:
        plugin = install_rom_plugin(window)
        plugin.load_definition_pack(pack_path, persist=False)
        sess_a = plugin.open_rom(rom_a, persist=False, interactive=False)
        sess_b = plugin.open_rom(rom_b, persist=False, interactive=False)
        plugin.open_rom(rom_c, persist=False, interactive=False)
        sid_a = plugin.session_manager.sessions[0].session_id
        sid_b = plugin.session_manager.sessions[1].session_id
        sid_c = plugin.session_manager.sessions[2].session_id

        tbl = sess_a.definition.table_by_name("Main Cam Target")
        assert tbl is not None
        base_val = sess_a.read_cell(tbl.id, 0, 0)

        # Make rom_b dirty and link rom_a -> compare(rom_b) in Delta view.
        sess_b.write_table_cells(tbl.id, {(0, 0): base_val + 4.0})
        plugin.switch_active_rom(sid_a)
        plugin.compare_with_open_rom(sid_b)
        plugin.set_compare_view("delta")
        assert plugin._compare_view == "delta"
        assert not plugin.tree_dock.compare_diff_only_btn.isHidden()

        # Edit rom_a (switch back to current briefly so edit mimics real workflow, then delta).
        sess_a.write_table_cells(tbl.id, {(0, 0): base_val + 1.5})
        plugin._on_rom_edited()
        orig_rom_b_disk = rom_b.read_bytes()

        # Intercept QMessageBox.exec to assert warning text and choose scripted buttons.
        dialog_log: list[tuple[str, str, str, list[str]]] = []
        actions_queue: list[str] = [
            "Cancel",
            "Overwrite and Discard Other",
            "Overwrite and Close Other",
        ]

        def _fake_exec(box: QMessageBox) -> int:
            btn_texts = [b.text() for b in box.buttons()]
            dialog_log.append((box.windowTitle(), box.text(), box.informativeText(), btn_texts))
            want = actions_queue.pop(0)
            chosen_btn = next(
                (b for b in box.buttons() if want.lower() in b.text().lower()),
                None,
            )
            assert chosen_btn is not None, f"Button {want!r} not in {btn_texts!r}"
            chosen_btn.click()
            return 0

        monkeypatch.setattr(QMessageBox, "exec", _fake_exec)

        # 1) Save As onto open dirty rom_b -> Cancel leaves everything unchanged.
        assert plugin.prompt_save_rom_as() is None
        assert len(dialog_log) == 1
        assert "already open in another rom session" in dialog_log[0][1].lower()
        assert "unsaved changes" in dialog_log[0][2].lower()
        assert "compare link" in dialog_log[0][2].lower()
        assert rom_b.read_bytes() == orig_rom_b_disk
        assert sess_a.source_path == rom_a.resolve()
        assert plugin.session_manager.has_session(sid_b)
        assert sess_b.is_dirty
        assert sess_a.has_compare
        assert plugin._compare_view == "delta"

        # 2) Save As onto open dirty rom_b -> Overwrite & Discard Other closes rom_b, clears compare
        #    and resets compare view to "current", and rebinds rom_a cleanly to tune_b.bin.
        out_b = plugin.prompt_save_rom_as()
        assert out_b is not None and out_b.resolve() == rom_b.resolve()
        assert not plugin.session_manager.has_session(sid_b)
        assert plugin.session_manager.active_session_id == sid_a
        assert sess_a.source_path == rom_b.resolve()
        assert plugin.session_manager.entry(sid_a).label == "tune_b.bin"
        assert not sess_a.is_dirty
        assert not sess_a.has_compare
        assert plugin._compare_view == "current"
        assert plugin.tree_dock.compare_diff_only_btn.isHidden()
        assert plugin.tree_dock.rom_selector.count() == 2
        assert rom_b.read_bytes() == bytes(sess_a.working)

        # 3) Save As onto open clean rom_c -> Overwrite & Close Other closes rom_c cleanly.
        out_c = plugin.prompt_save_rom_as()
        assert out_c is not None and out_c.resolve() == rom_c.resolve()
        assert len(dialog_log) == 3
        assert "unsaved changes" not in dialog_log[2][2].lower()
        assert not plugin.session_manager.has_session(sid_c)
        assert plugin.tree_dock.rom_selector.count() == 1
        assert plugin.session_manager.entry(sid_a).label == "tune_c.bin"

        # 4) Non-interactive save_rom raises RomPathCollisionError if two open sessions share path.
        dup_sess = plugin.open_rom(rom_c, persist=False, interactive=False, reuse_existing=False)
        assert dup_sess is not sess_a
        with pytest.raises(RomPathCollisionError):
            plugin.save_rom(sid_a, interactive=False)

        # 5) Re-open rom_b and save rom_a to other/tune_b.bin -> same basename, different dir,
        #    so no collision dialog is raised and both sessions stay open.
        plugin.open_rom(rom_b, persist=False, interactive=False)
        plugin.switch_active_rom(sid_a)
        dialog_count_before = len(dialog_log)
        out_other = plugin.prompt_save_rom_as()
        assert out_other is not None and out_other.resolve() == rom_b_other_dir.resolve()
        assert len(dialog_log) == dialog_count_before
        assert plugin.session_manager.entry(sid_a).label == "tune_b.bin (2)"
    finally:
        window.shutdown()


def test_save_as_rechecks_collisions_introduced_during_modal_preflight(
    qt_app, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A session opened during modal preflight checks cannot be silently closed on save."""
    pack_path, rom_a = create_synthetic_rom_and_pack(tmp_path)
    late_target = tmp_path / "late_collision.bin"
    late_target.write_bytes(rom_a.read_bytes())

    dialogs = _StubSaveDialogService(responses=[str(late_target)])
    window = _make_window(tmp_path, dialogs)
    try:
        plugin = install_rom_plugin(window)
        plugin.load_definition_pack(pack_path, persist=False)
        sess_a = plugin.open_rom(rom_a, persist=False, interactive=False)
        tbl = sess_a.definition.table_by_name("Main Cam Target")
        assert tbl is not None
        sess_a.write_table_cells(tbl.id, {(0, 0): sess_a.read_cell(tbl.id, 0, 0) + 3.0})
        orig_late_bytes = late_target.read_bytes()

        # Simulate a concurrent session opening late_target while _preflight_save_checks runs.
        orig_preflight = plugin._preflight_save_checks
        late_sid_holder: list[str] = []

        def _inject_late_session(target, *, interactive: bool, action_verb: str = "Save"):
            ok, need_resync = orig_preflight(
                target, interactive=interactive, action_verb=action_verb
            )
            late_sess = plugin.open_rom(late_target, persist=False, interactive=False)
            assert late_sess is not sess_a
            late_sid_holder.append(plugin.session_manager.active_session_id or "")
            plugin.switch_active_rom(plugin.session_manager.sessions[0].session_id)
            return ok, need_resync

        monkeypatch.setattr(plugin, "_preflight_save_checks", _inject_late_session)

        collision_prompts: list[str] = []

        def _cancel_collision(box: QMessageBox) -> int:
            collision_prompts.append(box.text())
            cancel_btn = next(
                (b for b in box.buttons() if "cancel" in b.text().lower()),
                None,
            )
            assert cancel_btn is not None
            cancel_btn.click()
            return 0

        monkeypatch.setattr(QMessageBox, "exec", _cancel_collision)

        assert plugin.prompt_save_rom_as() is None
        assert len(collision_prompts) == 1
        assert "already open" in collision_prompts[0].lower()
        assert late_sid_holder and plugin.session_manager.has_session(late_sid_holder[0])
        assert late_target.read_bytes() == orig_late_bytes
        assert sess_a.source_path == rom_a.resolve()
    finally:
        window.shutdown()


def test_export_copy_menu_action_emits_rom_saved(
    qt_app, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """ROM -> Export Copy (.bin) must emit ``rom_saved`` analytics."""
    from nulz import analytics as dashboard_analytics

    pack_path, rom_a = create_synthetic_rom_and_pack(tmp_path)
    export_target = tmp_path / "exported_copy.bin"
    dialogs = _StubSaveDialogService(responses=[str(export_target)])
    window = _make_window(tmp_path, dialogs)
    events: list[tuple[str, dict[str, object]]] = []
    try:
        plugin = install_rom_plugin(window)
        plugin.load_definition_pack(pack_path, persist=False)
        sess = plugin.open_rom(rom_a, persist=False, interactive=False)
        tbl = sess.definition.table_by_name("Main Cam Target")
        assert tbl is not None
        sess.write_table_cells(tbl.id, {(0, 0): sess.read_cell(tbl.id, 0, 0) + 1.0})

        monkeypatch.setattr(
            dashboard_analytics,
            "track",
            lambda name, props=None: events.append((name, dict(props or {}))),
        )
        plugin.prompt_export_rom()
        assert export_target.is_file()
        saved_evs = [p for n, p in events if n == "rom_saved"]
        assert len(saved_evs) == 1
        assert saved_evs[0]["tables_modified_count"] == 1
    finally:
        window.shutdown()
