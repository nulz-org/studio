"""Offscreen PySide6 tests verifying the Phase 1 E2E UI contract."""

from __future__ import annotations

import os
import re
from pathlib import Path
from unittest import mock

from PySide6.QtCore import QObject
from PySide6.QtGui import QColor
from PySide6.QtWidgets import QColorDialog, QFileDialog, QWidget

from nulz.qt_ui.agent.plugin import install_agent_plugin
from nulz.qt_ui.dialogs.colors_dialog import ColorsDialog
from nulz.qt_ui.dialogs.dtc_manager_dialog import DtcManagerDialog
from nulz.qt_ui.dialogs.ecu_tools_dialog import EcuToolsDialog
from nulz.qt_ui.dialogs.events_dialog import EventsDialog
from nulz.qt_ui.dialogs.export_loop_dialog import ExportLoopDialog
from nulz.qt_ui.dialogs.presets_dialog import PresetsDialog
from nulz.qt_ui.dialogs.protocol_info_dialog import ProtocolInfoDialog
from nulz.qt_ui.dialogs.settings_dialog import SettingsDialog
from nulz.qt_ui.dialogs.virtuals_dialog import VirtualsDialog
from nulz.qt_ui.e2e import (
    E2E_ID_PROPERTY,
    NON_NATIVE_DIALOGS_ENV,
    get_color,
    get_existing_directory,
    get_open_file_name,
    get_open_file_names,
    get_save_file_name,
    set_e2e_id,
    set_e2e_ids,
    use_non_native_dialogs,
)
from nulz.qt_ui.rom.plugin import install_rom_plugin
from nulz.qt_ui.shell import DashboardMainWindow
from nulz.qt_ui.theme import MONO_FONT_FAMILIES
from nulz.qt_ui.widgets.road_dyno import _mono_font
from qt_tests._qt_workbench_helpers import ensure_qt_app, make_plan

_DIRECT_DIALOG_RE = re.compile(
    r"\b(?:QFileDialog|QColorDialog)\."
    r"(?:getOpenFileName|getOpenFileNames|getSaveFileName|getExistingDirectory|getColor)\b"
)


def _collect_e2e_ids(root: QObject) -> set[str]:
    found: set[str] = set()
    root_id = root.property(E2E_ID_PROPERTY)
    if isinstance(root_id, str) and root_id:
        found.add(root_id)
    for child in root.findChildren(QObject):
        val = child.property(E2E_ID_PROPERTY)
        if isinstance(val, str) and val:
            found.add(val)
    return found


def test_set_e2e_id_preserves_object_name_and_handles_none() -> None:
    ensure_qt_app()
    widget = QWidget()
    widget.setObjectName("OriginalWidgetName")

    set_e2e_id(None, "ignored.id")
    set_e2e_id(widget, "shell.sample")
    assert widget.property(E2E_ID_PROPERTY) == "shell.sample"
    assert widget.objectName() == "OriginalWidgetName"

    child = QWidget(widget)
    child.setObjectName("ChildName")
    set_e2e_ids([(None, "skip"), (child, "shell.sample.child")])
    assert child.property(E2E_ID_PROPERTY) == "shell.sample.child"
    assert child.objectName() == "ChildName"


def test_non_native_dialog_wrappers_respect_env_flag(tmp_path: Path) -> None:
    ensure_qt_app()
    color = QColor("#336699")
    sample_dir = str(tmp_path)
    sample_out = str(tmp_path / "out.bin")

    with mock.patch.dict(os.environ, {}, clear=False):
        os.environ.pop(NON_NATIVE_DIALOGS_ENV, None)
        assert not use_non_native_dialogs()

        with mock.patch.object(QFileDialog, "getOpenFileName", return_value=("a", "f")) as m_open:
            assert get_open_file_name(None, "Open", sample_dir, "*.bin") == ("a", "f")
            assert m_open.call_args == mock.call(None, "Open", sample_dir, "*.bin")

        with mock.patch.object(
            QFileDialog, "getOpenFileNames", return_value=(["a"], "f")
        ) as m_opens:
            assert get_open_file_names(None, "OpenMany", sample_dir, "*.xml") == (["a"], "f")
            assert m_opens.call_args == mock.call(None, "OpenMany", sample_dir, "*.xml")

        with mock.patch.object(QFileDialog, "getSaveFileName", return_value=("s", "f")) as m_save:
            assert get_save_file_name(None, "Save", sample_out, "*.bin") == ("s", "f")
            assert m_save.call_args == mock.call(None, "Save", sample_out, "*.bin")

        with mock.patch.object(QFileDialog, "getExistingDirectory", return_value="/dir") as m_dir:
            assert get_existing_directory(None, "Dir", sample_dir) == "/dir"
            assert m_dir.call_args == mock.call(None, "Dir", sample_dir)

        with mock.patch.object(QColorDialog, "getColor", return_value=color) as m_color:
            assert get_color(color, None, "Pick") == color
            assert m_color.call_args == mock.call(color, None, "Pick")

    with mock.patch.dict(os.environ, {NON_NATIVE_DIALOGS_ENV: "1"}, clear=False):
        assert use_non_native_dialogs()

        with mock.patch.object(QFileDialog, "getOpenFileName", return_value=("a", "f")) as m_open:
            get_open_file_name(None, "Open", sample_dir, "*.bin")
            assert m_open.call_args == mock.call(
                None,
                "Open",
                sample_dir,
                "*.bin",
                options=QFileDialog.Option.DontUseNativeDialog,
            )

        with mock.patch.object(
            QFileDialog, "getOpenFileNames", return_value=(["a"], "f")
        ) as m_opens:
            get_open_file_names(None, "OpenMany", sample_dir, "*.xml")
            assert m_opens.call_args == mock.call(
                None,
                "OpenMany",
                sample_dir,
                "*.xml",
                options=QFileDialog.Option.DontUseNativeDialog,
            )

        with mock.patch.object(QFileDialog, "getSaveFileName", return_value=("s", "f")) as m_save:
            get_save_file_name(None, "Save", sample_out, "*.bin")
            assert m_save.call_args == mock.call(
                None,
                "Save",
                sample_out,
                "*.bin",
                options=QFileDialog.Option.DontUseNativeDialog,
            )

        with mock.patch.object(QFileDialog, "getExistingDirectory", return_value="/dir") as m_dir:
            get_existing_directory(None, "Dir", sample_dir)
            assert m_dir.call_args == mock.call(
                None,
                "Dir",
                sample_dir,
                options=(QFileDialog.Option.ShowDirsOnly | QFileDialog.Option.DontUseNativeDialog),
            )

        with mock.patch.object(QColorDialog, "getColor", return_value=color) as m_color:
            get_color(color, None, "Pick")
            assert m_color.call_args == mock.call(
                color,
                None,
                "Pick",
                options=QColorDialog.ColorDialogOption.DontUseNativeDialog,
            )


def test_no_direct_native_file_or_color_dialog_calls_outside_e2e_module() -> None:
    qt_ui_root = Path(__file__).resolve().parent.parent / "nulz" / "qt_ui"
    offenders: list[str] = []
    for py_file in sorted(qt_ui_root.rglob("*.py")):
        if py_file.name == "e2e.py":
            continue
        text = py_file.read_text(encoding="utf-8")
        if _DIRECT_DIALOG_RE.search(text):
            offenders.append(str(py_file.relative_to(qt_ui_root)))
    assert offenders == []


def test_road_dyno_mono_font_uses_platform_mono_family() -> None:
    ensure_qt_app()
    font = _mono_font(12, bold=True)
    assert font.family() == MONO_FONT_FAMILIES[0]
    assert font.bold()


def test_main_window_and_core_dialogs_expose_e2e_ids(tmp_path: Path) -> None:
    app = ensure_qt_app()
    settings_path = tmp_path / "settings.json"
    win = DashboardMainWindow(make_plan(settings_path, demo=True))
    try:
        install_rom_plugin(win)
        install_agent_plugin(win)
        app.processEvents()

        ids = _collect_e2e_ids(win)
        required_shell_ids = {
            "shell.window",
            "menu.bar",
            "shell.toolbar.main",
            "shell.toolbar.ext",
            "shell.btn.connect",
            "shell.btn.record",
            "shell.btn.mark",
            "shell.btn.replay",
            "shell.btn.flasher",
            "shell.btn.settings",
            "shell.btn.channels",
            "status.bar",
            "status.badge",
            "status.meta",
            "status.health_toggle",
            "status.fps_overlay",
            "toast.stack",
            "replay.bar",
            "replay.play",
            "replay.scrubber",
            "dock.host",
            "dock.body",
            "dock.splitter",
            "dock.rail.left",
            "dock.rail.right",
            "dock.panel.left",
            "dock.panel.right",
            "dock.channels",
            "dock.channels.search",
            "dock.channels.tree",
            "dock.rom_tree",
            "dock.agent_chat",
            "workspace.area",
            "workspace.scroll",
            "workspace.canvas",
            "tabs.bar",
            "tabs.qtabbar",
            "tabs.new_btn",
            "menu.file.open",
            "menu.tools.plugins",
            "menu.ch.catalog",
            "menu.panel.channels",
            "menu.panel.rom_tree",
            "menu.panel.agent_chat",
            "rom.pill.status",
            "rom.btn.toggle",
            "agent.pill.mcp",
            "agent.btn.toggle",
        }
        missing = sorted(required_shell_ids - ids)
        assert missing == []

        # Default demo workspace contains at least one widget card with header and resize handles.
        assert any(eid.startswith("card.") and eid.endswith(".header") for eid in ids), (
            "Expected at least one card.<id>.header e2e_id"
        )
        assert any(eid.startswith("card.") and eid.endswith(".resize.br") for eid in ids), (
            "Expected at least one card.<id>.resize.br e2e_id"
        )

        # Toast item e2e_id is attached dynamically when shown.
        win.toasts.push("E2E contract check", action_label="Retry", on_action=lambda: None)
        app.processEvents()
        toast_ids = _collect_e2e_ids(win.toasts)
        assert "toast.item" in toast_ids
        assert "toast.action" in toast_ids
        assert "toast.close" in toast_ids

        # Spot-check core dialogs construct cleanly with expected root + control e2e_ids.
        catalog = win.controller.catalog
        assert catalog is not None
        dialogs_and_expected = [
            (
                SettingsDialog(
                    theme="dark",
                    channel="PCAN_USBBUS1",
                    ack=False,
                    demo=True,
                    record_trc=False,
                    parent=win,
                ),
                {"dialog.settings", "dialog.settings.nav", "dialog.settings.apply_btn"},
            ),
            (
                DtcManagerDialog(win.controller, parent=win),
                {"dialog.dtc", "dialog.dtc.read_btn", "dialog.dtc.table"},
            ),
            (
                EcuToolsDialog(win.controller, parent=win),
                {"dialog.ecu_tools", "dialog.ecu_tools.info_btn"},
            ),
            (
                ProtocolInfoDialog(
                    win.controller,
                    channel="demo",
                    ack=False,
                    hardware_listen_only=False,
                    bitrate=500000,
                    parent=win,
                ),
                {"dialog.protocol_info", "dialog.protocol_info.table"},
            ),
            (
                EventsDialog(
                    win.controller,
                    on_seek=lambda _ts: None,
                    on_events_changed=lambda: None,
                    parent=win,
                ),
                {"dialog.events", "dialog.events.table"},
            ),
            (
                ExportLoopDialog(
                    win.controller,
                    default_dir=str(tmp_path),
                    parent=win,
                ),
                {"dialog.export_loop", "dialog.export_loop.path", "dialog.export_loop.export_btn"},
            ),
            (
                PresetsDialog(
                    current_workspace=win._workspace,
                    user_presets=win.controller.settings.presets,
                    widget_registry=win.widget_registry,
                    on_load_workspace=lambda _ws, _name: None,
                    on_presets_changed=lambda _presets: None,
                    parent=win,
                ),
                {"dialog.presets", "dialog.presets.list", "dialog.presets.load_btn"},
            ),
            (
                VirtualsDialog(
                    controller=win.controller,
                    base_catalog=win.controller.base_catalog(),
                    virtuals=win._workspace.virtuals,
                    parent=win,
                ),
                {"dialog.virtuals", "dialog.virtuals.formula", "dialog.virtuals.save_btn"},
            ),
            (
                ColorsDialog(
                    workspace=win._workspace,
                    catalog=catalog,
                    parent=win,
                ),
                {"dialog.colors", "dialog.colors.table"},
            ),
        ]
        for dlg, expected_ids in dialogs_and_expected:
            try:
                dlg_ids = _collect_e2e_ids(dlg)
                assert expected_ids <= dlg_ids, (
                    f"{type(dlg).__name__} missing e2e_ids: {sorted(expected_ids - dlg_ids)}"
                )
            finally:
                dlg.close()
                dlg.deleteLater()
    finally:
        win.shutdown()
        win.close()
        win.deleteLater()
        app.processEvents()
