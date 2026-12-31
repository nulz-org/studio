"""Offscreen PySide6 tests verifying WorkbenchServices DI and neutral UI identifier metadata."""

from __future__ import annotations

import hashlib
import re
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from unittest import mock

import pytest
from PySide6.QtCore import QObject
from PySide6.QtGui import QColor
from PySide6.QtWidgets import QColorDialog, QFileDialog, QFrame, QWidget

from nulz import model
from nulz.plugins import create_plugin_host
from nulz.plugins.dbc_can.plugin import DBC_CAN_PLUGIN_ID, DbcCanPlugin
from nulz.plugins.host_context import UiPluginContext, _ScopedOwnership
from nulz.qt_ui._docks_catalog import _format_catalog_value
from nulz.qt_ui.agent.plugin import install_agent_plugin
from nulz.qt_ui.agent.settings_dialog import AgentSettingsDialog
from nulz.qt_ui.dialogs.colors_dialog import ColorPickerDialog, ColorsDialog
from nulz.qt_ui.dialogs.dtc_manager_dialog import DtcManagerDialog
from nulz.qt_ui.dialogs.ecu_tools_dialog import EcuToolsDialog
from nulz.qt_ui.dialogs.events_dialog import EventsDialog
from nulz.qt_ui.dialogs.export_loop_dialog import ExportLoopDialog
from nulz.qt_ui.dialogs.presets_dialog import PresetsDialog
from nulz.qt_ui.dialogs.protocol_info_dialog import ProtocolInfoDialog
from nulz.qt_ui.dialogs.settings_dialog import SettingsDialog
from nulz.qt_ui.dialogs.update_dialog import UpdateDialog
from nulz.qt_ui.dialogs.virtuals_dialog import VirtualsDialog
from nulz.qt_ui.rom.plugin import install_rom_plugin
from nulz.qt_ui.rom.table_canvas import _RomTableCanvas
from nulz.qt_ui.services import (
    DefaultPluginCatalogService,
    DefaultUpdateService,
    DialogService,
    QtDialogService,
    WorkbenchServices,
    resolve_dialog_service,
)
from nulz.qt_ui.shell import DashboardMainWindow
from nulz.qt_ui.theme import MONO_FONT_FAMILIES
from nulz.qt_ui.ui_ids import UI_ID_PROPERTY, set_ui_id, set_ui_ids
from nulz.qt_ui.widgets.note import NoteWidgetCard
from nulz.qt_ui.widgets.road_dyno import _mono_font
from nulz.rom.tracker import RomLiveTracker
from nulz.updater import (
    InstallSafetyState,
    PlatformTarget,
    ReleaseAsset,
    ReleaseInfo,
    SemVer,
    UpdateCheckResult,
    VerifiedDownload,
)
from nulz.workspace import WidgetSpec
from qt_tests._qt_workbench_helpers import ensure_qt_app, make_plan

_DIRECT_DIALOG_RE = re.compile(
    r"\b(?:QFileDialog|QColorDialog)\."
    r"(?:getOpenFileName|getOpenFileNames|getSaveFileName|getExistingDirectory|getColor)\b"
)
_TEST_LEAK_RE = re.compile(r"\b(?:e2e_id|NULZ_E2E_[A-Z0-9_]*)\b|nulz\.qt_ui\.e2e\b")


class _RecordingDialogService:
    """In-memory DialogService double for verifying DI across dialogs and plugins."""

    def __init__(
        self,
        *,
        open_file_result: tuple[str, str] = ("", ""),
        open_files_result: tuple[list[str], str] = ([], ""),
        save_file_result: tuple[str, str] = ("", ""),
        directory_result: str = "",
        color_result: QColor | None = None,
    ) -> None:
        self.open_file_result = open_file_result
        self.open_files_result = open_files_result
        self.save_file_result = save_file_result
        self.directory_result = directory_result
        self.color_result = color_result if color_result is not None else QColor()
        self.calls: list[tuple[str, tuple[Any, ...]]] = []

    def open_file(
        self,
        parent: QWidget | None,
        caption: str,
        start_dir: str = "",
        name_filter: str = "",
    ) -> tuple[str, str]:
        self.calls.append(("open_file", (parent, caption, start_dir, name_filter)))
        return self.open_file_result

    def open_files(
        self,
        parent: QWidget | None,
        caption: str,
        start_dir: str = "",
        name_filter: str = "",
    ) -> tuple[list[str], str]:
        self.calls.append(("open_files", (parent, caption, start_dir, name_filter)))
        return self.open_files_result

    def save_file(
        self,
        parent: QWidget | None,
        caption: str,
        start_dir: str = "",
        name_filter: str = "",
    ) -> tuple[str, str]:
        self.calls.append(("save_file", (parent, caption, start_dir, name_filter)))
        return self.save_file_result

    def select_directory(
        self,
        parent: QWidget | None,
        caption: str,
        start_dir: str = "",
    ) -> str:
        self.calls.append(("select_directory", (parent, caption, start_dir)))
        return self.directory_result

    def pick_color(
        self,
        initial: QColor,
        parent: QWidget | None = None,
        title: str = "",
    ) -> QColor:
        self.calls.append(("pick_color", (initial, parent, title)))
        return self.color_result


def _collect_ui_ids(root: QObject) -> set[str]:
    found: set[str] = set()
    root_id = root.property(UI_ID_PROPERTY)
    if isinstance(root_id, str) and root_id:
        found.add(root_id)
    for child in root.findChildren(QObject):
        val = child.property(UI_ID_PROPERTY)
        if isinstance(val, str) and val:
            found.add(val)
    return found


def test_set_ui_id_preserves_object_name_and_handles_none() -> None:
    ensure_qt_app()
    widget = QWidget()
    widget.setObjectName("OriginalWidgetName")

    set_ui_id(None, "ignored.id")
    set_ui_id(widget, "shell.sample")
    assert widget.property(UI_ID_PROPERTY) == "shell.sample"
    assert widget.objectName() == "OriginalWidgetName"

    child = QWidget(widget)
    child.setObjectName("ChildName")
    set_ui_ids([(None, "skip"), (child, "shell.sample.child")])
    assert child.property(UI_ID_PROPERTY) == "shell.sample.child"
    assert child.objectName() == "ChildName"


def test_qt_dialog_service_native_and_non_native_modes(tmp_path: Path) -> None:
    ensure_qt_app()
    color = QColor("#336699")
    sample_dir = str(tmp_path)
    sample_out = str(tmp_path / "out.bin")

    native_svc = QtDialogService(native=True)
    assert isinstance(native_svc, DialogService)

    with mock.patch.object(QFileDialog, "getOpenFileName", return_value=("a", "f")) as m_open:
        assert native_svc.open_file(None, "Open", sample_dir, "*.bin") == ("a", "f")
        assert m_open.call_args == mock.call(None, "Open", sample_dir, "*.bin")

    with mock.patch.object(QFileDialog, "getOpenFileNames", return_value=(["a"], "f")) as m_opens:
        assert native_svc.open_files(None, "OpenMany", sample_dir, "*.xml") == (["a"], "f")
        assert m_opens.call_args == mock.call(None, "OpenMany", sample_dir, "*.xml")

    with mock.patch.object(QFileDialog, "getSaveFileName", return_value=("s", "f")) as m_save:
        assert native_svc.save_file(None, "Save", sample_out, "*.bin") == ("s", "f")
        assert m_save.call_args == mock.call(None, "Save", sample_out, "*.bin")

    with mock.patch.object(QFileDialog, "getExistingDirectory", return_value="/dir") as m_dir:
        assert native_svc.select_directory(None, "Dir", sample_dir) == "/dir"
        assert m_dir.call_args == mock.call(None, "Dir", sample_dir)

    with mock.patch.object(QColorDialog, "getColor", return_value=color) as m_color:
        assert native_svc.pick_color(color, None, "Pick") == color
        assert m_color.call_args == mock.call(color, None, "Pick")

    non_native_svc = QtDialogService(native=False)

    with mock.patch.object(QFileDialog, "getOpenFileName", return_value=("a", "f")) as m_open:
        non_native_svc.open_file(None, "Open", sample_dir, "*.bin")
        assert m_open.call_args == mock.call(
            None,
            "Open",
            sample_dir,
            "*.bin",
            options=QFileDialog.Option.DontUseNativeDialog,
        )

    with mock.patch.object(QFileDialog, "getOpenFileNames", return_value=(["a"], "f")) as m_opens:
        non_native_svc.open_files(None, "OpenMany", sample_dir, "*.xml")
        assert m_opens.call_args == mock.call(
            None,
            "OpenMany",
            sample_dir,
            "*.xml",
            options=QFileDialog.Option.DontUseNativeDialog,
        )

    with mock.patch.object(QFileDialog, "getSaveFileName", return_value=("s", "f")) as m_save:
        non_native_svc.save_file(None, "Save", sample_out, "*.bin")
        assert m_save.call_args == mock.call(
            None,
            "Save",
            sample_out,
            "*.bin",
            options=QFileDialog.Option.DontUseNativeDialog,
        )

    with mock.patch.object(QFileDialog, "getExistingDirectory", return_value="/dir") as m_dir:
        non_native_svc.select_directory(None, "Dir", sample_dir)
        assert m_dir.call_args == mock.call(
            None,
            "Dir",
            sample_dir,
            options=(QFileDialog.Option.ShowDirsOnly | QFileDialog.Option.DontUseNativeDialog),
        )

    with mock.patch.object(QColorDialog, "getColor", return_value=color) as m_color:
        non_native_svc.pick_color(color, None, "Pick")
        assert m_color.call_args == mock.call(
            color,
            None,
            "Pick",
            options=QColorDialog.ColorDialogOption.DontUseNativeDialog,
        )


def test_no_direct_native_file_or_color_dialog_calls_outside_services_module() -> None:
    nulz_root = Path(__file__).resolve().parent.parent / "nulz"
    offenders: list[str] = []
    for py_file in sorted(nulz_root.rglob("*.py")):
        rel_path = py_file.relative_to(nulz_root).as_posix()
        if rel_path == "qt_ui/services.py":
            continue
        text = py_file.read_text(encoding="utf-8")
        if _DIRECT_DIALOG_RE.search(text):
            offenders.append(rel_path)
    assert offenders == []


def test_no_e2e_test_terminology_in_production_modules() -> None:
    nulz_root = Path(__file__).resolve().parent.parent / "nulz"
    offenders: list[str] = []
    for py_file in sorted(nulz_root.rglob("*.py")):
        rel_path = py_file.relative_to(nulz_root).as_posix()
        text = py_file.read_text(encoding="utf-8")
        if _TEST_LEAK_RE.search(text):
            offenders.append(rel_path)
    assert offenders == []


def test_workbench_services_di_for_dialogs_plugins_and_updates(tmp_path: Path) -> None:
    app = ensure_qt_app()
    fake_dialogs = _RecordingDialogService(
        directory_result=str(tmp_path / "recs"),
        color_result=QColor("#11aa22"),
    )
    fake_client = object()

    def _fake_popen(*_args: Any, **_kwargs: Any) -> Any:
        return None

    services = WorkbenchServices(
        dialogs=fake_dialogs,
        plugin_catalog=DefaultPluginCatalogService(),
        updates=DefaultUpdateService(
            client_factory=lambda: cast("Any", fake_client),
            popen_fn=_fake_popen,
        ),
    )

    win = DashboardMainWindow(make_plan(tmp_path / "settings.json", demo=True), services=services)
    try:
        assert win.services is services
        assert resolve_dialog_service(win) is fake_dialogs

        # Invalid services object is rejected explicitly.
        with pytest.raises(TypeError):
            win.configure_services(cast("Any", object()))

        # SettingsDialog receives injected DialogService and routes browse clicks through it.
        settings_dlg = SettingsDialog(
            theme="dark",
            channel="PCAN_USBBUS1",
            ack=False,
            demo=True,
            record_trc=False,
            dialogs=fake_dialogs,
            parent=win,
        )
        try:
            settings_dlg._browse_logs_dir()
            assert settings_dlg.logs_dir_edit.text() == str(tmp_path / "recs")
            assert fake_dialogs.calls[-1][0] == "select_directory"
        finally:
            settings_dlg.close()
            settings_dlg.deleteLater()

        # ColorPickerDialog uses injected DialogService without touching native QColorDialog.
        color_dlg = ColorPickerDialog(
            channel_label="RPM",
            current_override=None,
            auto_spec="cyan",
            dialogs=fake_dialogs,
            parent=win,
        )
        try:
            color_dlg._open_qcolor()
            assert color_dlg.hex_edit.text().lower() == "#11aa22"
            assert fake_dialogs.calls[-1][0] == "pick_color"
        finally:
            color_dlg.close()
            color_dlg.deleteLater()

        # open_update_dialog forwards both client and install_popen_fn from UpdateService.
        captured_update_kwargs: list[dict[str, Any]] = []

        class _FakeUpdateDialog:
            def __init__(self, **kwargs: Any) -> None:
                captured_update_kwargs.append(kwargs)
                self.preferences_modified = False
                self.quit_requested = False
                self.current_result = None
                self.shown = False

            def show(self) -> None:
                self.shown = True

            def raise_(self) -> None:
                pass

            def activateWindow(self) -> None:
                pass

            def deleteLater(self) -> None:
                pass

        with mock.patch("nulz.qt_ui._shell_updates.UpdateDialog", side_effect=_FakeUpdateDialog):
            win.open_update_dialog(auto_check=False)
            fake_upd = win._active_update_dialog
            assert isinstance(fake_upd, _FakeUpdateDialog)
            assert fake_upd.shown is True
            win._active_update_dialog = None
        assert len(captured_update_kwargs) == 1
        assert captured_update_kwargs[0]["client"] is fake_client
        assert captured_update_kwargs[0]["install_popen_fn"] is _fake_popen
        assert "on_install_verified" not in captured_update_kwargs[0]

        # configure_services swaps base services cleanly at runtime.
        alt_dialogs = _RecordingDialogService()
        win.configure_services(win.base_services.with_overrides(dialogs=alt_dialogs))
        assert resolve_dialog_service(win) is alt_dialogs
    finally:
        win.shutdown()
        win.close()
        win.deleteLater()
        app.processEvents()


def test_override_services_layered_out_of_order_stacked_and_base_update(tmp_path: Path) -> None:
    app = ensure_qt_app()
    base_dialogs = _RecordingDialogService()
    base_catalog = DefaultPluginCatalogService()
    base_updates = DefaultUpdateService()
    base = WorkbenchServices(
        dialogs=base_dialogs,
        plugin_catalog=base_catalog,
        updates=base_updates,
    )
    win = DashboardMainWindow(make_plan(tmp_path / "settings.json", demo=True), services=base)
    try:
        # Empty override returns an idempotent no-op callable.
        noop = win.override_services()
        assert win.services is base
        noop()
        assert win.services is base

        # 1) Out-of-order undo across distinct fields.
        dlg_a = _RecordingDialogService()
        cat_b = DefaultPluginCatalogService(catalog_entries=cast("Any", ()))
        upd_b = DefaultUpdateService()
        undo_a = win.override_services(dialogs=dlg_a)
        undo_b = win.override_services(plugin_catalog=cat_b, updates=upd_b)
        assert win.services.dialogs is dlg_a
        assert win.services.plugin_catalog is cat_b
        assert win.services.updates is upd_b

        undo_a()
        assert win.services.dialogs is base_dialogs
        assert win.services.plugin_catalog is cat_b
        assert win.services.updates is upd_b

        undo_b()
        assert win.services.dialogs is base_dialogs
        assert win.services.plugin_catalog is base_catalog
        assert win.services.updates is base_updates

        # 2) Stacked overrides on the same field and idempotent undo.
        dlg_c = _RecordingDialogService()
        undo_a2 = win.override_services(dialogs=dlg_a)
        undo_c = win.override_services(dialogs=dlg_c)
        assert win.services.dialogs is dlg_c

        undo_c()
        assert win.services.dialogs is dlg_a

        undo_a2()
        assert win.services.dialogs is base_dialogs

        # Calling undo_a2 twice must be a no-op.
        undo_a2()
        assert win.services.dialogs is base_dialogs

        # 3) services and base_services are read-only properties.
        dlg_new_base = _RecordingDialogService()
        cat_new_base = DefaultPluginCatalogService(catalog_entries=cast("Any", ()))
        upd_new_base = DefaultUpdateService()
        new_base = WorkbenchServices(
            dialogs=dlg_new_base,
            plugin_catalog=cat_new_base,
            updates=upd_new_base,
        )
        with pytest.raises(AttributeError):
            cast("Any", win).services = new_base
        with pytest.raises(AttributeError):
            cast("Any", win).base_services = new_base

        # 4) configure_services replaces base while keeping active override layers unbaked.
        undo_layer = win.override_services(dialogs=dlg_a)
        assert win.services.dialogs is dlg_a
        assert win.base_services.dialogs is base_dialogs

        win.configure_services(win.base_services.with_overrides(plugin_catalog=cat_b))
        assert win.services.dialogs is dlg_a
        assert win.services.plugin_catalog is cat_b
        assert win.base_services.dialogs is base_dialogs
        assert win.base_services.plugin_catalog is cat_b

        undo_layer()
        assert win.services.dialogs is base_dialogs
        assert win.services.plugin_catalog is cat_b

        undo_layer2 = win.override_services(dialogs=dlg_a)
        win.configure_services(new_base)
        assert win.services.dialogs is dlg_a
        assert win.services.plugin_catalog is cat_new_base
        assert win.services.updates is upd_new_base

        undo_layer2()
        assert win.services.dialogs is dlg_new_base
        assert win.services.plugin_catalog is cat_new_base
        assert win.services.updates is upd_new_base
    finally:
        win.shutdown()
        win.close()
        win.deleteLater()
        app.processEvents()


def test_detached_note_card_and_rom_canvas_follow_service_overrides(tmp_path: Path) -> None:
    app = ensure_qt_app()
    base_dialogs = _RecordingDialogService(open_files_result=([], ""), save_file_result=("", ""))
    override_dialogs = _RecordingDialogService(
        open_files_result=([], ""),
        save_file_result=("", ""),
    )
    win = DashboardMainWindow(
        make_plan(tmp_path / "settings.json", demo=True),
        services=WorkbenchServices(dialogs=base_dialogs),
    )
    note_spec = WidgetSpec(
        id="note-detached-1",
        type="note",
        title="Detached Note",
        ids=(),
        x=0,
        y=0,
        w=4,
        h=3,
    )
    note_card = win.factory_registry.create(note_spec, parent=None)
    stub_table = SimpleNamespace(id="tbl_1", name="Test Table")
    stub_session = SimpleNamespace(table=lambda _tid: stub_table)
    canvas = _RomTableCanvas(
        get_session=lambda: cast("Any", stub_session),
        get_tracker=RomLiveTracker,
        table_id="tbl_1",
        parent=None,
        get_dialogs=lambda: win.services.dialogs,
    )
    try:
        assert isinstance(note_card, NoteWidgetCard)
        assert note_card.parent() is None
        assert canvas.parent() is None

        note_card._prompt_insert_image()
        canvas._export_csv()
        assert [c[0] for c in base_dialogs.calls] == ["open_files", "save_file"]
        assert override_dialogs.calls == []

        undo = win.override_services(dialogs=override_dialogs)
        try:
            note_card._prompt_insert_image()
            canvas._export_csv()
            assert [c[0] for c in base_dialogs.calls] == ["open_files", "save_file"]
            assert [c[0] for c in override_dialogs.calls] == ["open_files", "save_file"]
        finally:
            undo()

        note_card._prompt_insert_image()
        canvas._export_csv()
        assert [c[0] for c in base_dialogs.calls] == [
            "open_files",
            "save_file",
            "open_files",
            "save_file",
        ]
        assert [c[0] for c in override_dialogs.calls] == ["open_files", "save_file"]
    finally:
        note_card.close()
        note_card.deleteLater()
        canvas.close()
        canvas.deleteLater()
        win.shutdown()
        win.close()
        win.deleteLater()
        app.processEvents()


def test_dbc_can_plugin_open_file_uses_injected_dialog_service(tmp_path: Path) -> None:
    ensure_qt_app()
    fake_dialogs = _RecordingDialogService(open_file_result=("", ""))

    class _FakeWindow(QWidget):
        def __init__(self) -> None:
            super().__init__()
            self.services = WorkbenchServices(dialogs=fake_dialogs)

        def dialog_dir(self, _kind: str) -> str:
            return str(tmp_path)

    window = _FakeWindow()
    host = create_plugin_host(
        include_dbc=False,
        include_flashers=False,
        include_subaru=False,
        include_entry_points=False,
    )
    ownership = _ScopedOwnership()
    ctx = UiPluginContext(host, DBC_CAN_PLUGIN_ID, window, ownership)
    assert ctx.dialogs is fake_dialogs

    plugin = DbcCanPlugin()
    plugin.register_ui(ctx)
    items = [
        item
        for contrib in host.menus.menus()
        for item in contrib.items
        if item.item_id == "dbc.load_file"
    ]
    assert len(items) == 1

    try:
        handler = items[0].handler
        assert handler is not None
        handler()
        assert fake_dialogs.calls == [
            (
                "open_file",
                (
                    window,
                    "Load CAN DBC File",
                    str(tmp_path),
                    "CAN DBC Files (*.dbc);;All files (*)",
                ),
            )
        ]
    finally:
        ownership.rollback()
        window.close()
        window.deleteLater()


def test_road_dyno_mono_font_uses_platform_mono_family() -> None:
    ensure_qt_app()
    font = _mono_font(12, bold=True)
    assert font.family() == MONO_FONT_FAMILIES[0]
    assert font.bold()


def test_main_window_and_core_dialogs_expose_ui_ids(tmp_path: Path) -> None:
    """Verify shell/dialog ``ui_id`` coverage and scoped role-ID conventions.

    Multi-instance UI elements intentionally use role-based ``ui_id`` values
    scoped by container hierarchy:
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

        ids = _collect_ui_ids(win)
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

        card_ids = {
            uid.removesuffix(".header")
            for uid in ids
            if uid.startswith("card.") and uid.endswith(".header")
        }
        assert card_ids, "Expected at least one card.<spec.id>.header ui_id"
        assert card_ids <= ids, (
            f"Expected card.<spec.id> container ui_id for {sorted(card_ids - ids)}"
        )
        assert any(f"{cid}.resize.br" in ids for cid in card_ids), (
            "Expected at least one card.<spec.id>.resize.br ui_id"
        )

        win.toasts.push(
            "UI contract check",
            action_label="Retry",
            on_action=lambda: None,
            toast_key="ui.sample",
        )
        app.processEvents()
        toast_ids = _collect_ui_ids(win.toasts)
        assert "toast.item" in toast_ids
        assert "toast.action" in toast_ids
        assert "toast.close" in toast_ids
        toast_frames = [
            frame
            for frame in win.toasts.findChildren(QFrame)
            if frame.property(UI_ID_PROPERTY) == "toast.item"
        ]
        assert any(frame.property("toast_key") == "ui.sample" for frame in toast_frames)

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
                dlg_ids = _collect_ui_ids(dlg)
                assert expected_ids <= dlg_ids, (
                    f"{type(dlg).__name__} missing ui_ids: {sorted(expected_ids - dlg_ids)}"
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
        group_item = item.parent()
        assert group_item is not None
        group_item.setExpanded(True)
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


def test_update_dialog_install_popen_fn_enforces_checksum_and_safety(tmp_path: Path) -> None:
    app = ensure_qt_app()
    if sys.platform == "darwin":
        suffix = ".dmg"
    elif sys.platform == "win32":
        suffix = ".exe"
    else:
        suffix = ".AppImage"
    payload = b"verified-update-payload"
    asset_path = tmp_path / f"nulz-v2.0.0-test{suffix}"
    asset_path.write_bytes(payload)
    digest = hashlib.sha256(payload).hexdigest()

    asset = ReleaseAsset(
        name=asset_path.name,
        download_url=f"https://github.com/nulz-org/studio/releases/download/v2.0.0/{asset_path.name}",
        size=len(payload),
    )
    checksums = ReleaseAsset(
        name="SHA256SUMS.txt",
        download_url="https://github.com/nulz-org/studio/releases/download/v2.0.0/SHA256SUMS.txt",
        size=80,
    )
    release = ReleaseInfo(
        tag_name="v2.0.0",
        name="v2.0.0",
        version="2.0.0",
        semver=SemVer(2, 0, 0),
        prerelease=False,
        published_at="2026-01-01T00:00:00Z",
        html_url="https://github.com/nulz-org/studio/releases/tag/v2.0.0",
        body="",
        platform_asset=asset,
        checksums_asset=checksums,
        all_assets=(asset, checksums),
    )
    download = VerifiedDownload(
        release=release,
        asset=asset,
        path=asset_path,
        sha256=digest,
        size=len(payload),
    )
    target = PlatformTarget(os_name="test", arch="x64", supported=True, label="Test x64")
    initial_result = UpdateCheckResult(
        current_version="1.0.0",
        channel="stable",
        repo="nulz-org/studio",
        platform_target=target,
        is_packaged=False,
        latest=release,
        update_available=True,
        skipped=False,
    )
    stub_client = SimpleNamespace(
        current_version="1.0.0",
        platform_target=target,
        is_packaged=False,
    )
    safety_box = [InstallSafetyState(recording=True)]
    popen_calls: list[tuple[list[str], dict[str, Any]]] = []

    def _recorded_popen(cmd: list[str], **kwargs: Any) -> Any:
        popen_calls.append((cmd, kwargs))
        return None

    dlg = UpdateDialog(
        initial_result=initial_result,
        auto_start_check=False,
        client=cast("Any", stub_client),
        safety_provider=lambda: safety_box[0],
        install_popen_fn=_recorded_popen,
    )
    try:
        # Safety blocker prevents launch without invoking popen_fn.
        dlg._on_download_finished(dlg._op_seq, download)
        assert dlg.verified_download is download
        assert not dlg.action_btn.isEnabled()
        dlg._launch_verified_download()
        assert popen_calls == []

        # Valid file and clear safety gates execute popen_fn.
        safety_box[0] = InstallSafetyState()
        dlg._sync_ui_state()
        assert dlg.action_btn.isEnabled()
        dlg._launch_verified_download()
        assert len(popen_calls) == 1
        assert popen_calls[0][0]
        assert str(asset_path.resolve().parent) in " ".join(popen_calls[0][0]) or str(
            asset_path
        ) in " ".join(popen_calls[0][0])

        # Tampering after verification triggers ChecksumError handling and skips popen_fn.
        asset_path.write_bytes(b"tampered-payload")
        dlg._launch_verified_download()
        assert len(popen_calls) == 1
        assert dlg.verified_download is None
        assert "Update failed:" in dlg.progress_detail.text()
    finally:
        dlg.close()
        dlg.deleteLater()
        app.processEvents()


def test_open_plugins_dialog_handles_failing_catalog_gracefully(tmp_path: Path) -> None:
    app = ensure_qt_app()

    def _stub_urlopen(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("should not be called")

    class _FailingCatalogService:
        urlopen_fn = staticmethod(_stub_urlopen)

        def load_entries(self) -> tuple[Any, ...]:
            raise RuntimeError("catalog offline")

    win = DashboardMainWindow(
        make_plan(tmp_path / "settings.json", demo=True),
        services=WorkbenchServices(plugin_catalog=_FailingCatalogService()),
    )
    try:
        captured: list[dict[str, Any]] = []

        class _FakePluginDialog:
            def __init__(self, *_args: Any, **kwargs: Any) -> None:
                captured.append(kwargs)

            def exec(self) -> int:
                return 0

            def deleteLater(self) -> None:
                pass

        with mock.patch(
            "nulz.qt_ui.dialogs.plugins_dialog.PluginManagerDialog",
            side_effect=_FakePluginDialog,
        ):
            win.open_plugins_dialog()

        assert len(captured) == 1
        assert captured[0]["catalog_entries"] == ()
        assert captured[0]["urlopen_fn"] is _stub_urlopen
        assert captured[0]["dialogs"] is win.services.dialogs
    finally:
        win.shutdown()
        win.close()
        win.deleteLater()
        app.processEvents()


def test_agent_chat_dock_and_settings_dialog_follow_service_overrides(tmp_path: Path) -> None:
    app = ensure_qt_app()
    base_dialogs = _RecordingDialogService(open_file_result=("", ""), save_file_result=("", ""))
    override_dialogs = _RecordingDialogService(
        open_file_result=("", ""),
        save_file_result=("", ""),
    )
    settings_dialogs = _RecordingDialogService(
        open_file_result=("", ""),
        directory_result=str(tmp_path / "repo"),
    )
    win = DashboardMainWindow(
        make_plan(tmp_path / "settings.json", demo=True),
        services=WorkbenchServices(dialogs=base_dialogs),
    )
    try:
        plugin = install_agent_plugin(
            win,
            config_dir=tmp_path / "agent",
            auto_start=False,
            write_runtime_file=False,
        )
        dock = plugin.chat_dock

        dock.prompt_attach_file()
        dock._export_session()
        dock._import_session()
        assert [c[0] for c in base_dialogs.calls] == ["open_file", "save_file", "open_file"]
        assert override_dialogs.calls == []

        undo = win.override_services(dialogs=override_dialogs)
        try:
            dock.prompt_attach_file()
            dock._export_session()
            dock._import_session()
            assert [c[0] for c in base_dialogs.calls] == ["open_file", "save_file", "open_file"]
            assert [c[0] for c in override_dialogs.calls] == [
                "open_file",
                "save_file",
                "open_file",
            ]
        finally:
            undo()

        dock.prompt_attach_file()
        dock._export_session()
        dock._import_session()
        assert [c[0] for c in base_dialogs.calls] == [
            "open_file",
            "save_file",
            "open_file",
            "open_file",
            "save_file",
            "open_file",
        ]

        dlg = AgentSettingsDialog(
            win.controller.settings.agent,
            dialogs=settings_dialogs,
            parent=win,
        )
        try:
            dlg._browse_repo_root()
            assert dlg.repo_root_edit.text() == str(tmp_path / "repo")
            dlg._browse_binary()
            assert [c[0] for c in settings_dialogs.calls] == ["select_directory", "open_file"]
        finally:
            dlg.close()
            dlg.deleteLater()

        captured_agent_kwargs: list[dict[str, Any]] = []

        class _FakeAgentSettingsDialog:
            class DialogCode:
                Accepted = 1

            def __init__(self, *_args: Any, **kwargs: Any) -> None:
                captured_agent_kwargs.append(kwargs)

            def exec(self) -> int:
                return 0

        with mock.patch(
            "nulz.qt_ui.agent.plugin.AgentSettingsDialog",
            side_effect=_FakeAgentSettingsDialog,
        ):
            plugin.open_agent_settings_dialog()
        assert len(captured_agent_kwargs) == 1
        assert captured_agent_kwargs[0]["dialogs"] is win.services.dialogs
    finally:
        win.shutdown()
        win.close()
        win.deleteLater()
        app.processEvents()


def test_shutdown_listener_unregister_and_plugin_context_rollback(tmp_path: Path) -> None:
    app = ensure_qt_app()
    base_dialogs = _RecordingDialogService()
    plugin_dialogs = _RecordingDialogService()
    win = DashboardMainWindow(
        make_plan(tmp_path / "settings.json", demo=True),
        services=WorkbenchServices(dialogs=base_dialogs),
    )
    calls: list[str] = []

    def _cb_removed() -> None:
        calls.append("removed")

    def _cb_kept() -> None:
        calls.append("kept")

    def _cb_plugin() -> None:
        calls.append("plugin")

    try:
        win.register_shutdown_listener(_cb_removed)
        win.register_shutdown_listener(_cb_kept)
        win.unregister_shutdown_listener(_cb_removed)
        win.unregister_shutdown_listener(_cb_removed)

        host = create_plugin_host(
            include_dbc=False,
            include_flashers=False,
            include_subaru=False,
            include_entry_points=False,
        )
        ownership = _ScopedOwnership()
        ctx = UiPluginContext(host, "acme.rollback_test", win, ownership)
        ctx.register_shutdown_listener(_cb_plugin)
        undo_override = ctx.override_services(dialogs=plugin_dialogs)
        assert callable(undo_override)
        assert win.services.dialogs is plugin_dialogs

        ownership.rollback()
        assert win.services.dialogs is base_dialogs

        win.shutdown()
        assert calls == ["kept"]
    finally:
        if not win.closed:
            win.shutdown()
        win.close()
        win.deleteLater()
        app.processEvents()
