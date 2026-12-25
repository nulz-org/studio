"""Offscreen PySide6 tests verifying the Phase 1 E2E UI contract."""

from __future__ import annotations

import os
import re
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast
from unittest import mock

from PySide6.QtCore import QObject
from PySide6.QtGui import QColor
from PySide6.QtWidgets import QColorDialog, QFileDialog, QFrame, QWidget

from nulz import model
from nulz.plugins.dbc_can.plugin import DbcCanPlugin
from nulz.qt_ui._docks_catalog import _format_catalog_value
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

if TYPE_CHECKING:
    from nulz.plugins.host_context import UiPluginContext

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
    nulz_root = Path(__file__).resolve().parent.parent / "nulz"
    offenders: list[str] = []
    for py_file in sorted(nulz_root.rglob("*.py")):
        rel_path = py_file.relative_to(nulz_root).as_posix()
        if rel_path == "qt_ui/e2e.py":
            continue
        text = py_file.read_text(encoding="utf-8")
        if _DIRECT_DIALOG_RE.search(text):
            offenders.append(rel_path)
    assert offenders == []


def test_dbc_can_plugin_open_file_uses_e2e_dialog_wrapper(tmp_path: Path) -> None:
    ensure_qt_app()

    class _FakeWindow(QWidget):
        def dialog_dir(self, _kind: str) -> str:
            return str(tmp_path)

    window = _FakeWindow()
    menus: list[Any] = []

    class _FakeUiContext:
        def __init__(self, win: QWidget) -> None:
            self.window = win
            self.cleanups: list[Any] = []

        def add_cleanup(self, fn: Any) -> None:
            self.cleanups.append(fn)

        def register_menu(self, contribution: Any) -> None:
            menus.append(contribution)

    plugin = DbcCanPlugin()
    plugin.register_ui(cast("UiPluginContext", _FakeUiContext(window)))
    items = [item for contrib in menus for item in contrib.items if item.item_id == "dbc.load_file"]
    assert len(items) == 1

    try:
        with (
            mock.patch.dict(os.environ, {NON_NATIVE_DIALOGS_ENV: "1"}, clear=False),
            mock.patch(
                "nulz.qt_ui.e2e.get_open_file_name",
                wraps=get_open_file_name,
            ) as m_wrapper,
            mock.patch.object(
                QFileDialog,
                "getOpenFileName",
                return_value=("", ""),
            ) as m_open,
        ):
            items[0].handler()
            assert m_wrapper.call_args == mock.call(
                window,
                "Load CAN DBC File",
                str(tmp_path),
                "CAN DBC Files (*.dbc);;All files (*)",
            )
            assert m_open.call_args == mock.call(
                window,
                "Load CAN DBC File",
                str(tmp_path),
                "CAN DBC Files (*.dbc);;All files (*)",
                options=QFileDialog.Option.DontUseNativeDialog,
            )
    finally:
        window.close()
        window.deleteLater()


def test_road_dyno_mono_font_uses_platform_mono_family() -> None:
    ensure_qt_app()
    font = _mono_font(12, bold=True)
    assert font.family() == MONO_FONT_FAMILIES[0]
    assert font.bold()


def test_main_window_and_core_dialogs_expose_e2e_ids(tmp_path: Path) -> None:
    """Verify shell/dialog ``e2e_id`` coverage and scoped role-ID conventions.

    Multi-instance UI elements intentionally use role-based ``e2e_id`` values
    that callers scope with container ``within`` locators:
    - ROM cards expose ``rom2d.*``, ``rom3d.*``, and ``romparams.*`` controls
      inside a ``card.<spec.id>`` container.
    - Toasts expose ``toast.item``, ``toast.action``, and ``toast.close`` with
      the ``toast_key`` dynamic property identifying keyed notifications.
    """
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

        # Default demo cards expose card.<spec.id> containers, headers, and resize handles.
        card_ids = {
            eid.removesuffix(".header")
            for eid in ids
            if eid.startswith("card.") and eid.endswith(".header")
        }
        assert card_ids, "Expected at least one card.<spec.id>.header e2e_id"
        assert card_ids <= ids, (
            f"Expected card.<spec.id> container e2e_id for {sorted(card_ids - ids)}"
        )
        assert any(f"{cid}.resize.br" in ids for cid in card_ids), (
            "Expected at least one card.<spec.id>.resize.br e2e_id"
        )

        # Keyed toast frames expose role-based e2e_id values alongside the toast_key property.
        win.toasts.push(
            "E2E contract check",
            action_label="Retry",
            on_action=lambda: None,
            toast_key="e2e.sample",
        )
        app.processEvents()
        toast_ids = _collect_e2e_ids(win.toasts)
        assert "toast.item" in toast_ids
        assert "toast.action" in toast_ids
        assert "toast.close" in toast_ids
        toast_frames = [
            frame
            for frame in win.toasts.findChildren(QFrame)
            if frame.property(E2E_ID_PROPERTY) == "toast.item"
        ]
        assert any(frame.property("toast_key") == "e2e.sample" for frame in toast_frames)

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


def test_showing_channels_dock_refreshes_values_immediately(tmp_path: Path) -> None:
    app = ensure_qt_app()
    settings_path = tmp_path / "settings.json"
    win = DashboardMainWindow(make_plan(settings_path, demo=False))
    try:
        win._pump_timer.stop()
        win._paint_timer.stop()
        assert not win._paint_timer.isActive()
        assert not win.dock_host.is_dock_visible("channels")
        assert win.controller.catalog is not None
        assert "coolant_temp_c" in win.channel_dock._channel_items
        item, spec = win.channel_dock._channel_items["coolant_temp_c"]
        assert item.text(1) == ""
        assert win._last_dock_refresh_mono == 0.0

        win.controller.model.ingest_snapshot(
            model.SnapshotRecord(timestamp=1.0, values={"coolant_temp_c": 90.0}),
            now=1.0,
        )
        assert item.text(1) == ""

        expected_90 = _format_catalog_value(90.0, spec)
        assert expected_90.startswith("90")
        before_first = win.controller.clock.monotonic()
        win.dock_host.set_dock_visible("channels", True)
        after_first = win.controller.clock.monotonic()

        assert win.dock_host.is_dock_visible("channels")
        assert item.text(1) == expected_90
        assert before_first <= win._last_dock_refresh_mono <= after_first

        first_mono = win._last_dock_refresh_mono
        win.dock_host.set_dock_visible("channels", False)
        assert win._last_dock_refresh_mono == first_mono

        win.controller.model.ingest_snapshot(
            model.SnapshotRecord(timestamp=2.0, values={"coolant_temp_c": 95.0}),
            now=2.0,
        )
        assert item.text(1) == expected_90

        expected_95 = _format_catalog_value(95.0, spec)
        assert expected_95.startswith("95")
        before_second = win.controller.clock.monotonic()
        win.dock_host.set_dock_visible("channels", True)
        after_second = win.controller.clock.monotonic()

        assert item.text(1) == expected_95
        assert before_second <= win._last_dock_refresh_mono <= after_second
        assert win._last_dock_refresh_mono >= first_mono
    finally:
        win.shutdown()
        win.close()
        win.deleteLater()
        app.processEvents()
