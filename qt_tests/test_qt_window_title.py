"""Offscreen PySide6 tests for main window title formatting across ROM and session states."""

from __future__ import annotations

from nulz import PRODUCT_NAME, __version__, cli
from nulz.qt_ui.launch import _configure_app_identity
from nulz.qt_ui.rom import install_rom_plugin
from nulz.qt_ui.shell import DashboardMainWindow
from nulz.workspace import TabSpec, Workspace
from qt_tests._qt_rom_helpers import create_synthetic_rom_and_pack
from qt_tests._qt_workbench_helpers import ensure_qt_app


def test_window_title_shows_open_rom_compare_dirty_and_avoids_windows_suffix(tmp_path):
    """Window title places open/compare ROMs first, tracks dirty states, and avoids Windows dup."""
    qt_app = ensure_qt_app()
    prev_name = qt_app.applicationName()
    prev_disp = qt_app.applicationDisplayName()
    try:
        _configure_app_identity(qt_app, platform="win32")
        assert qt_app.applicationName() == PRODUCT_NAME
        assert qt_app.applicationDisplayName() == ""
        _configure_app_identity(qt_app, platform="darwin")
        assert qt_app.applicationDisplayName() == PRODUCT_NAME
    finally:
        qt_app.setApplicationName(prev_name)
        qt_app.setApplicationDisplayName(prev_disp)

    pack_path, rom_path = create_synthetic_rom_and_pack(tmp_path)
    cmp_path = tmp_path / "stock_ref.bin"
    cmp_path.write_bytes(rom_path.read_bytes())

    settings_path = tmp_path / "settings.json"
    plan = cli.parse_cli(
        ["--demo", "--no-auto-connect", "--no-log-file", "--settings", str(settings_path)]
    )
    assert isinstance(plan, cli.LaunchDashboard)
    window = DashboardMainWindow(plan)
    try:
        plugin = install_rom_plugin(window)
        plugin.load_definition_pack(pack_path, persist=False)
        app_tag = f"{PRODUCT_NAME} v{__version__}"

        # 1) Clean boot activates built-in Demo Preset; modifying marks "Demo Preset*".
        assert window._active_preset_id == "demo-preset"
        assert window._active_preset_name == "Demo Preset"
        assert window.is_workspace_dirty() is False
        assert window.windowTitle() == f"Demo Preset \u00b7 {app_tag}"
        assert not window.windowTitle().endswith(f"- {PRODUCT_NAME}")

        orig_ws = window.workspace
        tmp_tab = TabSpec(id="tab-dirty-demo", name="Dirty Demo", widgets=())
        window.commit_workspace(
            Workspace(
                version=orig_ws.version,
                tabs=(*orig_ws.tabs, tmp_tab),
                active_tab_id=tmp_tab.id,
                virtuals=orig_ws.virtuals,
                colors=dict(orig_ws.colors),
                color_mode=orig_ws.color_mode,
            )
        )
        assert window.is_workspace_dirty() is True
        assert window.windowTitle() == f"Demo Preset* \u00b7 {app_tag}"
        window.commit_workspace(orig_ws)
        assert window.is_workspace_dirty() is False
        assert window.windowTitle() == f"Demo Preset \u00b7 {app_tag}"

        # 2) Named session without ROM.
        window._set_active_session_baseline("user-track", "Track Day", window.workspace)
        assert window.windowTitle() == f"Track Day \u00b7 {app_tag}"

        # 3) Open single ROM -> filename appears first.
        sess = plugin.open_rom(rom_path, persist=False, interactive=False)
        assert window.windowTitle() == f"{rom_path.name} \u00b7 Track Day \u00b7 {app_tag}"

        # 4) Modify ROM -> ROM dirty marker appears immediately; save clears it.
        tbl_3d = next(t for t in sess.definition.tables if t.is_3d)
        orig_val = sess.read_table_matrix(tbl_3d.id)[0][0]
        sess.write_table_cells(tbl_3d.id, {(0, 0): orig_val + 1.0})
        plugin._on_rom_edited()
        assert window.windowTitle() == f"{rom_path.name}* \u00b7 Track Day \u00b7 {app_tag}"

        plugin.save_rom(interactive=False)
        assert window.windowTitle() == f"{rom_path.name} \u00b7 Track Day \u00b7 {app_tag}"

        # 5) Load compare ROM -> "(vs <compare_name>)" appears next to active ROM; clear removes it.
        plugin.load_compare(cmp_path)
        assert (
            window.windowTitle()
            == f"{rom_path.name} (vs {cmp_path.name}) \u00b7 Track Day \u00b7 {app_tag}"
        )
        plugin.clear_compare()
        assert window.windowTitle() == f"{rom_path.name} \u00b7 Track Day \u00b7 {app_tag}"

        # 6) Compare against second open ROM also uses filename, and dirty workspace marks session.
        other_sess = plugin.open_rom(cmp_path, persist=False, interactive=False)
        assert other_sess is not sess
        assert window.windowTitle() == f"{cmp_path.name} \u00b7 Track Day \u00b7 {app_tag}"
        first_sid = plugin.session_manager.sessions[0].session_id
        second_sid = plugin.session_manager.sessions[1].session_id
        plugin.switch_active_rom(first_sid)
        plugin.compare_with_open_rom(second_sid)
        assert (
            window.windowTitle()
            == f"{rom_path.name} (vs {cmp_path.name}) \u00b7 Track Day \u00b7 {app_tag}"
        )

        # Mark both ROM and workspace dirty simultaneously.
        sess.write_table_cells(tbl_3d.id, {(0, 0): orig_val + 2.0})
        plugin._on_rom_edited()
        extra_tab = TabSpec(id="tab-extra", name="Extra Tab", widgets=())
        ws = window.workspace
        window.commit_workspace(
            Workspace(
                version=ws.version,
                tabs=(*ws.tabs, extra_tab),
                active_tab_id=extra_tab.id,
                virtuals=ws.virtuals,
                colors=dict(ws.colors),
                color_mode=ws.color_mode,
            )
        )
        assert (
            window.windowTitle()
            == f"{rom_path.name}* (vs {cmp_path.name}) \u00b7 Track Day* \u00b7 {app_tag}"
        )

        # 7) Close all ROMs -> reverts cleanly to session + app title.
        assert plugin.close_rom(first_sid, interactive=False)
        assert window.windowTitle() == f"{cmp_path.name} \u00b7 Track Day* \u00b7 {app_tag}"
        assert plugin.close_rom(second_sid, interactive=False)
        assert window.windowTitle() == f"Track Day* \u00b7 {app_tag}"
    finally:
        window.shutdown()
