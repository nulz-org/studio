"""Offscreen PySide6 tests for ROM Live Edit UI popovers, dialogs, hotkeys, and guards."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING
from unittest import mock

import pytest
from PySide6.QtCore import Qt
from PySide6.QtGui import QKeyEvent
from PySide6.QtWidgets import (
    QFileDialog,
    QInputDialog,
    QLabel,
    QMessageBox,
    QStyleOptionViewItem,
)

from nulz import cli
from nulz.flashing import FlashCapabilities, SimulatedFlashProvider
from nulz.plugins.api import FlashRegistry
from nulz.plugins.flashers import UdsFlashProvider
from nulz.qt_ui.dialogs.flash_dialog import FlashDialog
from nulz.qt_ui.rom import install_rom_plugin
from nulz.qt_ui.rom.dialogs import RomDiffSummaryDialog, TablePropertiesDialog
from nulz.qt_ui.rom.plugin import RomWorkbenchPlugin
from nulz.qt_ui.rom.tree_dock import LIVE_BADGE_ROLE
from nulz.qt_ui.rom.widgets import Rom2DWidgetCard, Rom3DWidgetCard
from nulz.qt_ui.shell import DashboardMainWindow
from nulz.rom.checksums import recalculate_checksums
from nulz.rom.defs import load_definition_pack, parse_definition_pack_document
from nulz.rom.engine import RomSession
from nulz.rom.live_tuning import LiveTuningError, LiveTuningStatus
from qt_tests._rom_live_tuning_helpers import (
    assert_rendered_non_blank,
    ensure_qapp,
    make_window_with_syn_live,
    render_to_image,
)

if TYPE_CHECKING:
    from PySide6.QtWidgets import QAbstractButton


@pytest.fixture(scope="module")
def qt_app():
    return ensure_qapp(["pytest-qt-rom-live-tuning-ui"])


def test_flash_dialog_conflict_banner_and_auto_disarm_on_disconnect_for_flashing(
    qt_app, tmp_path
) -> None:
    window, plugin, _session, _provider, mgr, _rom2 = make_window_with_syn_live(tmp_path)
    try:
        plugin.arm_live_tuning()
        qt_app.processEvents()
        assert mgr.armed

        banner_visible_when_armed: list[bool] = []
        banner_texts: list[str] = []
        banner_hidden_after_disconnect: list[bool] = []

        def _inspect_and_reject(dlg_self: FlashDialog) -> int:
            banner_visible_when_armed.append(not dlg_self._bus_banner.isHidden())
            banner_texts.append(dlg_self.bus_conflict_label.text())
            window._disconnect_live_bus_for_flashing()
            dlg_self._refresh_bus_conflict_banner()
            banner_hidden_after_disconnect.append(dlg_self._bus_banner.isHidden())
            return int(FlashDialog.DialogCode.Rejected)

        with mock.patch.object(FlashDialog, "exec", _inspect_and_reject):
            window.open_flash_dialog()
        qt_app.processEvents()

        assert banner_visible_when_armed == [True]
        assert len(banner_texts) == 1
        assert "active Live Edit session" in banner_texts[0]
        assert not mgr.armed
        assert banner_hidden_after_disconnect == [True]
    finally:
        window.shutdown()
        window.close()
        qt_app.processEvents()


def test_live_tuning_popover_unmap_and_disable_choice_dialog(qt_app, tmp_path) -> None:
    window, plugin, session, _provider, mgr, _rom2 = make_window_with_syn_live(tmp_path)
    try:
        live_2d = session.table("tbl-live-2d")

        # Click Live button while OFF -> compact popover with Enable & Reconnect Sync only
        # (even after offline ROM edits, Commit Changes to Flash stays hidden in Off).
        sc_off = session.active_scaling(live_2d.id)
        orig_off = session.read_cell(live_2d.id, 0, 0)
        assert session.write_table_cells(
            live_2d.id, {(0, 0): orig_off + sc_off.fine_step()}, label="Offline edit"
        )
        qt_app.processEvents()

        plugin._on_live_pill_clicked()
        qt_app.processEvents()
        pop = plugin._live_popover
        assert pop is not None and pop.isVisible()
        assert pop.header_label is not None and pop.header_label.text() == "Live Edit: Off"
        assert pop.pool_summary_label is None
        assert "enable" in pop.action_buttons
        assert pop.action_buttons["enable"].text() == "Enable Live Edit"
        assert "reconnect" in pop.action_buttons
        assert "revert" not in pop.action_buttons
        assert "commit" not in pop.action_buttons
        assert_rendered_non_blank(render_to_image(pop))
        pop.close()
        assert session.revert_table(live_2d.id)
        qt_app.processEvents()

        # Enable Live Edit, edit live_2d -> popover shows pool bar, active slot + Unmap button.
        plugin.arm_live_tuning()
        sc = session.active_scaling(live_2d.id)
        assert session.write_table_cells(
            live_2d.id, {(0, 0): session.read_cell(live_2d.id, 0, 0) + sc.fine_step()}
        )
        qt_app.processEvents()

        plugin._on_live_pill_clicked()
        qt_app.processEvents()
        pop = plugin._live_popover
        assert pop is not None and pop.isVisible()
        assert pop.header_label is not None and pop.header_label.text() == "Live Edit: Enabled"
        assert pop.pool_bar is not None and pop.pool_bar.value() == live_2d.byte_length
        assert pop.pool_summary_label is not None
        assert "Slots: 1/8" in pop.pool_summary_label.text()
        assert "slot:0" in pop._item_unmap_buttons
        assert pop.action_buttons["disable"].text() == "Disable Live Edit..."
        assert "verify" in pop.action_buttons
        assert "commit" in pop.action_buttons
        assert_rendered_non_blank(render_to_image(pop))

        # Click Unmap button inside popover -> unmaps slot:0 and updates topbar & popover.
        pop._item_unmap_buttons["slot:0"].click()
        qt_app.processEvents()
        assert mgr.status.active_allocation_count == 0
        assert plugin.live_status_pill.text() == "Live \u00b7 0/8"
        pop.close()

        # Disable choice dialog: option 1 -> "Keep changes active in RAM (until ignition off)".
        chosen_keep: list[QAbstractButton] = []

        def _pick_keep_ram(box_self: QMessageBox) -> int:
            for btn in box_self.buttons():
                if "Keep changes active in RAM" in btn.text():
                    chosen_keep.append(btn)
                    return 0
            raise AssertionError("Keep RAM choice button missing")

        def _clicked_keep(_self: QMessageBox) -> QAbstractButton | None:
            return chosen_keep[0] if chosen_keep else None

        with (
            mock.patch.object(QMessageBox, "exec", _pick_keep_ram),
            mock.patch.object(QMessageBox, "clickedButton", _clicked_keep),
        ):
            res = plugin.prompt_disable_live_tuning()
        qt_app.processEvents()
        assert res is not None and not res.armed and res.locked_keep_ram
        assert plugin.live_status_pill.text() == "Live \u00b7 RAM active"

        # Popover in RAM active state shows "Live Edit: RAM active", resource summary,
        # "Revert RAM to Flash", and "Commit Changes to Flash...".
        plugin._on_live_pill_clicked()
        qt_app.processEvents()
        pop = plugin._live_popover
        assert pop is not None
        assert pop.header_label is not None and pop.header_label.text() == "Live Edit: RAM active"
        assert pop.pool_summary_label is not None
        assert "revert" in pop.action_buttons
        assert pop.action_buttons["revert"].text() == "Revert RAM to Flash"
        assert "commit" in pop.action_buttons
        pop.close()

        # Popover in Diverged state (even with zero active slots after ECU reset)
        # still shows resource summary, Revert RAM to Flash, and Commit Changes to Flash.
        plugin.arm_live_tuning()
        mgr.ecu_reset_cleared = True
        window.controller.emit_bus_lifecycle("ecu_reset")
        qt_app.processEvents()
        assert not mgr.armed and mgr.status.ram_diverged and mgr.status.allocations == ()
        plugin._on_live_pill_clicked()
        qt_app.processEvents()
        pop = plugin._live_popover
        assert pop is not None
        assert pop.header_label is not None and pop.header_label.text() == "Live Edit: Diverged"
        assert pop.pool_summary_label is not None
        assert "revert" in pop.action_buttons
        assert "commit" in pop.action_buttons
        pop.close()
        mgr.ecu_reset_cleared = False

        # Re-enable and test option 2 -> "Revert ECU back to Flash".
        plugin.arm_live_tuning()
        assert mgr.armed

        chosen_revert: list[QAbstractButton] = []

        def _pick_revert_flash(box_self: QMessageBox) -> int:
            for btn in box_self.buttons():
                if "Revert ECU back to Flash" in btn.text():
                    chosen_revert.append(btn)
                    return 0
            raise AssertionError("Revert to Flash choice button missing")

        def _clicked_revert(_self: QMessageBox) -> QAbstractButton | None:
            return chosen_revert[0] if chosen_revert else None

        with (
            mock.patch.object(QMessageBox, "exec", _pick_revert_flash),
            mock.patch.object(QMessageBox, "clickedButton", _clicked_revert),
        ):
            res2 = plugin.prompt_disable_live_tuning()
        qt_app.processEvents()
        assert res2 is not None and not res2.armed and not res2.locked_keep_ram
        assert plugin.live_status_pill.text() == "Live"
    finally:
        window.shutdown()
        window.close()
        qt_app.processEvents()


def test_flash_dialog_checksum_audit_provider_autoselect_and_view_diff(qt_app, tmp_path) -> None:
    """FlashDialog validates checksums, auto-selects ECU provider, and opens View Diff."""
    rom_size = 0x1000
    pack_doc = {
        "schema_version": 1,
        "roms": [
            {
                "rom_id": {
                    "xmlid": "SYNCS01",
                    "internal_id_address": 0x0010,
                    "internal_id_string": "SYNCS01",
                    "ecu_id": "BENCH-ECU-01",
                    "make": "BenchMotor",
                    "model": "BenchECU",
                    "memmodel": "SH705X",
                    "endian": "big",
                    "file_size": rom_size,
                },
                "checksum_layout": {
                    "key": "bench_sum16",
                    "rom_size": rom_size,
                    "recalculation_order": ["main_sum16"],
                    "sum16": [
                        {
                            "key": "main_sum16",
                            "field": 0x0FFE,
                            "start": 0x0000,
                            "end": 0x1000,
                            "exclusions": [0x0FFE],
                        }
                    ],
                    "runtime32": [],
                },
                "tables": [
                    {
                        "id": "tbl-cs-2d",
                        "type": "2D",
                        "name": "Test Curve",
                        "category": "Fuel",
                        "address": 0x0100,
                        "storage_type": "uint8",
                        "endian": "big",
                        "size_x": 4,
                        "scaling": {
                            "units": "%",
                            "expression": "x",
                            "to_raw": "x",
                            "format": "0",
                        },
                        "x_axis": {
                            "kind": "static",
                            "name": "Index",
                            "static_values": [1, 2, 3, 4],
                        },
                    }
                ],
            }
        ],
    }
    pack_path = tmp_path / "cs_pack.json"
    pack_path.write_text(json.dumps(pack_doc), encoding="utf-8")

    raw = bytearray(rom_size)
    raw[0x0010:0x0017] = b"SYNCS01"
    raw[0x0100:0x0104] = bytes([10, 20, 30, 40])
    loaded_pack = load_definition_pack(pack_path)
    rom_def = loaded_pack.by_id("SYNCS01")
    assert rom_def is not None and rom_def.checksum_layout is not None
    valid_rom = recalculate_checksums(bytes(raw), rom_def.checksum_layout)
    rom_path = tmp_path / "SYNCS01.bin"
    rom_path.write_bytes(valid_rom)

    class _BenchMatchedFlashProvider(SimulatedFlashProvider):
        provider_id = "bench.sh705x.can"
        display_name = "Bench SH705X CAN Flasher"
        supported_ecus = ("SH705X", "BenchMotor")

        def capabilities(self) -> FlashCapabilities:
            return FlashCapabilities(
                supports_read=True,
                supports_verify=True,
                supports_write=True,
                write_hardware_qualified=True,
                supported_transports=("simulated",),
                expected_rom_sizes=(rom_size,),
                ecu_part_prefixes=("BENCH-ECU-",),
            )

    plan = cli.parse_cli(
        [
            "--demo",
            "--no-auto-connect",
            "--no-log-file",
            "--settings",
            str(tmp_path / "settings.json"),
        ]
    )
    assert isinstance(plan, cli.LaunchDashboard)
    window = DashboardMainWindow(plan)
    try:
        # Register generic UDS fallback FIRST, then the ECU-matching provider SECOND.
        window.plugin_host.flash_providers.register(UdsFlashProvider())
        window.plugin_host.flash_providers.register(
            _BenchMatchedFlashProvider(
                valid_rom,
                provider_id="bench.sh705x.can",
                display_name="Bench SH705X CAN Flasher",
            )
        )

        raw_plugin = getattr(window, "rom_plugin", None)
        plugin = (
            raw_plugin if isinstance(raw_plugin, RomWorkbenchPlugin) else install_rom_plugin(window)
        )
        plugin.load_definition_pack(pack_path, persist=False)
        session = plugin.open_rom(rom_path, persist=False, reveal_dock=False, interactive=False)
        qt_app.processEvents()

        # 1. Clean ROM: Checksums OK, ECU provider auto-selected, View Diff disabled.
        inspected: list[dict[str, object]] = []

        def _inspect_clean(dlg_self: FlashDialog) -> int:
            prov = dlg_self.selected_provider()
            inspected.append(
                {
                    "cs_text": dlg_self.check_checksum_badge.text(),
                    "cs_valid": dlg_self._last_checksum_valid,
                    "provider_id": prov.provider_id if prov is not None else "",
                    "diff_enabled": dlg_self.view_diff_btn.isEnabled(),
                }
            )
            return int(FlashDialog.DialogCode.Rejected)

        with mock.patch.object(FlashDialog, "exec", _inspect_clean):
            window.open_flash_dialog()
        assert len(inspected) == 1
        assert inspected[0]["cs_valid"] is True
        assert "no definition" not in str(inspected[0]["cs_text"]).lower()
        assert "OK" in str(inspected[0]["cs_text"])
        assert inspected[0]["provider_id"] == "bench.sh705x.can"
        assert inspected[0]["diff_enabled"] is False

        # 2. Edited ROM: View Diff... enabled and clicking it opens RomDiffSummaryDialog.
        assert session.write_table_cells("tbl-cs-2d", {(0, 0): 25.0})
        diff_opened: list[bool] = []

        def _accept_diff(_self: RomDiffSummaryDialog) -> int:
            diff_opened.append(True)
            return int(RomDiffSummaryDialog.DialogCode.Accepted)

        def _inspect_dirty(dlg_self: FlashDialog) -> int:
            assert dlg_self.view_diff_btn.isEnabled()
            assert "no definition" not in dlg_self.check_checksum_badge.text().lower()
            with mock.patch.object(RomDiffSummaryDialog, "exec", _accept_diff):
                dlg_self.view_diff_btn.click()
            return int(FlashDialog.DialogCode.Rejected)

        with mock.patch.object(FlashDialog, "exec", _inspect_dirty):
            window.open_flash_dialog()
        assert diff_opened == [True]
    finally:
        window.shutdown()
        window.close()
        qt_app.processEvents()


def test_table_editor_hotkey_consistency_across_table_2d_and_3d(qt_app, tmp_path) -> None:
    """Verify -, Shift+-, =, Shift+=, Numpad +/-, Shift+Numpad +/-, and Enter/F2 hotkeys."""
    window, plugin, session, _provider, _mgr, _rom2 = make_window_with_syn_live(tmp_path)
    try:
        tbl_3d = session.table("tbl-live-3d")  # fine=1.0, coarse=2.0
        tbl_2d = session.table("tbl-live-2d")  # fine=0.5, coarse=2.0
        spec_3d = plugin.open_table_widget(tbl_3d.id)
        spec_2d = plugin.open_table_widget(tbl_2d.id)
        assert spec_3d is not None and spec_2d is not None
        qt_app.processEvents()

        card_3d = window.workspace_area.canvas._cards[spec_3d.id]
        card_2d = window.workspace_area.canvas._cards[spec_2d.id]
        assert isinstance(card_3d, Rom3DWidgetCard)
        assert isinstance(card_2d, Rom2DWidgetCard)

        math_calls: list[str] = []
        card_3d.table_canvas.math_requested.disconnect(card_3d.open_math_dialog)
        card_3d.table_canvas.math_requested.connect(math_calls.append)

        canvas = card_3d.table_canvas
        canvas.select_cells([(0, 0)], anchor=(0, 0))
        base = session.read_cell(tbl_3d.id, 0, 0)

        def _send(widget, key, mods=Qt.KeyboardModifier.NoModifier, text=""):
            widget.keyPressEvent(QKeyEvent(QKeyEvent.Type.KeyPress, key, mods, text))

        # Plain '-' -> fine decrement (-1.0)
        _send(canvas, Qt.Key.Key_Minus, Qt.KeyboardModifier.NoModifier, "-")
        assert session.read_cell(tbl_3d.id, 0, 0) == pytest.approx(base - 1.0)

        # Shift+'-' (Key_Minus + Shift) -> coarse decrement (-2.0)
        _send(canvas, Qt.Key.Key_Minus, Qt.KeyboardModifier.ShiftModifier, "_")
        assert session.read_cell(tbl_3d.id, 0, 0) == pytest.approx(base - 3.0)

        # Shift+'-' delivered as Key_Underscore on US keyboard -> coarse decrement (-2.0)
        _send(canvas, Qt.Key.Key_Underscore, Qt.KeyboardModifier.ShiftModifier, "_")
        assert session.read_cell(tbl_3d.id, 0, 0) == pytest.approx(base - 5.0)

        # Plain '=' -> fine increment (+1.0), MUST NOT open math dialog!
        _send(canvas, Qt.Key.Key_Equal, Qt.KeyboardModifier.NoModifier, "=")
        assert session.read_cell(tbl_3d.id, 0, 0) == pytest.approx(base - 4.0)
        assert math_calls == []

        # Shift+'=' (Key_Equal + Shift) -> coarse increment (+2.0)
        _send(canvas, Qt.Key.Key_Equal, Qt.KeyboardModifier.ShiftModifier, "+")
        assert session.read_cell(tbl_3d.id, 0, 0) == pytest.approx(base - 2.0)

        # Shift+'=' delivered as Key_Plus + Shift on US keyboard -> coarse increment (+2.0)
        _send(canvas, Qt.Key.Key_Plus, Qt.KeyboardModifier.ShiftModifier, "+")
        assert session.read_cell(tbl_3d.id, 0, 0) == pytest.approx(base)

        # Numpad '+' -> fine increment (+1.0)
        _send(canvas, Qt.Key.Key_Plus, Qt.KeyboardModifier.KeypadModifier, "+")
        assert session.read_cell(tbl_3d.id, 0, 0) == pytest.approx(base + 1.0)

        # Shift+Numpad '+' -> coarse increment (+2.0)
        _send(
            canvas,
            Qt.Key.Key_Plus,
            Qt.KeyboardModifier.KeypadModifier | Qt.KeyboardModifier.ShiftModifier,
            "+",
        )
        assert session.read_cell(tbl_3d.id, 0, 0) == pytest.approx(base + 3.0)

        # Numpad '-' -> fine decrement (-1.0)
        _send(canvas, Qt.Key.Key_Minus, Qt.KeyboardModifier.KeypadModifier, "-")
        assert session.read_cell(tbl_3d.id, 0, 0) == pytest.approx(base + 2.0)

        # Shift+Numpad '-' -> coarse decrement (-2.0)
        _send(
            canvas,
            Qt.Key.Key_Minus,
            Qt.KeyboardModifier.KeypadModifier | Qt.KeyboardModifier.ShiftModifier,
            "-",
        )
        assert session.read_cell(tbl_3d.id, 0, 0) == pytest.approx(base)

        # Enter / Return / F2 open Set Value / Adjust dialog.
        _send(canvas, Qt.Key.Key_Return)
        _send(canvas, Qt.Key.Key_Enter)
        _send(canvas, Qt.Key.Key_F2)
        assert math_calls == ["", "", ""]

        # Verify consistency on 2D curve canvas and 3D surface canvas as well.
        base_2d = session.read_cell(tbl_2d.id, 0, 0)
        card_2d.curve_canvas.math_requested.disconnect(card_2d.open_math_dialog)
        curve_math: list[str] = []
        card_2d.curve_canvas.math_requested.connect(curve_math.append)
        _send(card_2d.curve_canvas, Qt.Key.Key_Equal, Qt.KeyboardModifier.NoModifier, "=")
        assert session.read_cell(tbl_2d.id, 0, 0) == pytest.approx(base_2d + 0.5)
        assert curve_math == []
        _send(card_2d.curve_canvas, Qt.Key.Key_Underscore, Qt.KeyboardModifier.ShiftModifier, "_")
        assert session.read_cell(tbl_2d.id, 0, 0) == pytest.approx(base_2d - 1.5)
        _send(card_2d.curve_canvas, Qt.Key.Key_F2)
        assert curve_math == [""]

        _send(card_3d.surface_canvas, Qt.Key.Key_Equal, Qt.KeyboardModifier.NoModifier, "=")
        assert session.read_cell(tbl_3d.id, 0, 0) == pytest.approx(base + 1.0)
        _send(card_3d.surface_canvas, Qt.Key.Key_Minus, Qt.KeyboardModifier.ShiftModifier, "_")
        assert session.read_cell(tbl_3d.id, 0, 0) == pytest.approx(base - 1.0)
    finally:
        window.shutdown()
        window.close()
        qt_app.processEvents()


def test_compare_button_defaults_to_open_rom_chooser_or_file_picker(qt_app, tmp_path) -> None:
    """Compare button auto-compares 1 open ROM, offers chooser for 2+, or opens file dialog."""
    window, plugin, session1, _provider, _mgr, rom2_path = make_window_with_syn_live(tmp_path)
    try:
        # 1. With 0 other open ROMs -> opens .bin file dialog.
        with mock.patch.object(QFileDialog, "getOpenFileName", return_value=("", "")) as file_dlg:
            plugin.tree_dock.compare_btn.click()
            qt_app.processEvents()
        assert file_dlg.call_count == 1
        assert not session1.has_compare

        # 2. Open a second ROM -> clicking Compare on ROM1 auto-compares with NO file dialog.
        sid1 = plugin.session_manager.active_session_id
        assert sid1 is not None
        sess2 = plugin.open_rom(rom2_path, persist=False, reveal_dock=False, interactive=False)
        plugin.switch_active_rom(sid1)
        qt_app.processEvents()

        with mock.patch.object(
            QFileDialog,
            "getOpenFileName",
            side_effect=AssertionError("must not open file picker"),
        ):
            plugin.tree_dock.compare_btn.click()
            qt_app.processEvents()
        assert session1.compare_session is sess2

        # 2b. Repeat-click Compare while comparing with the single other open ROM ->
        # opens chooser with open ROM, "Browse .bin...", and "Clear Compare".
        repeat_items: list[list[str]] = []

        def _pick_clear(_parent, _title, _label, items, *_args):
            repeat_items.append(list(items))
            return "Clear Compare", True

        with mock.patch.object(QInputDialog, "getItem", side_effect=_pick_clear):
            plugin.tree_dock.compare_btn.click()
            qt_app.processEvents()
        assert len(repeat_items) == 1
        assert "Browse .bin..." in repeat_items[0]
        assert "Clear Compare" in repeat_items[0]
        assert not session1.has_compare

        # 3. Open a third ROM -> clicking Compare offers quick chooser with "Browse .bin...".
        rom3_path = tmp_path / "SYN02_copy.bin"
        rom3_path.write_bytes(rom2_path.read_bytes())
        sess3 = plugin.open_rom(rom3_path, persist=False, reveal_dock=False, interactive=False)
        plugin.switch_active_rom(sid1)
        plugin.clear_compare()
        qt_app.processEvents()

        captured_items: list[list[str]] = []

        def _pick_second_open(_parent, _title, _label, items, *_args):
            captured_items.append(list(items))
            return items[1], True

        with mock.patch.object(QInputDialog, "getItem", side_effect=_pick_second_open):
            plugin.tree_dock.compare_btn.click()
            qt_app.processEvents()
        assert len(captured_items) == 1
        assert captured_items[0][-1] == "Browse .bin..."
        assert session1.compare_session is sess3

        # Choosing "Browse .bin..." from the 2+ chooser invokes the file picker.
        with (
            mock.patch.object(QInputDialog, "getItem", return_value=("Browse .bin...", True)),
            mock.patch.object(QFileDialog, "getOpenFileName", return_value=("", "")) as browse_dlg,
        ):
            plugin.tree_dock.compare_btn.click()
            qt_app.processEvents()
        assert browse_dlg.call_count == 1
    finally:
        window.shutdown()
        window.close()
        qt_app.processEvents()


def test_live_popover_ram_active_unmap_disabled_autohide_toggle_and_cancel_menu_sync(
    qt_app, tmp_path
) -> None:
    """Verify popover Unmap disabled when RAM active, auto-hide toggle, rebuild, and sync."""
    window, plugin, session, _provider, mgr, _rom2 = make_window_with_syn_live(tmp_path)
    try:
        live_2d = session.table("tbl-live-2d")
        arm_action = window._menu_actions["rom.live.toggle_arm"]

        # 1. Enable Live Edit, edit live_2d to allocate slot 0, then disable keeping RAM active.
        plugin.arm_live_tuning()
        sc = session.active_scaling(live_2d.id)
        assert session.write_table_cells(
            live_2d.id, {(0, 0): session.read_cell(live_2d.id, 0, 0) + sc.fine_step()}
        )
        qt_app.processEvents()
        assert arm_action.isChecked()

        # Simulate clicking checkable menu action (Qt toggles False) and pressing Cancel.
        arm_action.setChecked(False)
        with (
            mock.patch.object(
                QMessageBox, "exec", return_value=int(QMessageBox.StandardButton.Cancel)
            ),
            mock.patch.object(QMessageBox, "clickedButton", return_value=None),
        ):
            res = plugin.prompt_disable_live_tuning()
        qt_app.processEvents()
        assert res is None
        assert mgr.armed
        assert arm_action.isChecked() is True

        # Disable with Keep RAM -> Unmap button in popover MUST be disabled while not armed.
        plugin.disarm_live_tuning(revert=False)
        qt_app.processEvents()
        assert not mgr.armed and mgr.status.locked_keep_ram
        assert arm_action.isChecked() is False

        plugin._on_live_pill_clicked()
        qt_app.processEvents()
        pop = plugin._live_popover
        assert pop is not None and pop.isVisible()
        assert plugin.live_status_pill.iconSize() == window.rec_btn.iconSize()
        pop_texts = [lbl.text() for lbl in pop.findChildren(QLabel)]
        assert session.definition.rom_id.xmlid in pop_texts
        assert not any(txt.startswith("FP ") for txt in pop_texts)
        assert "slot:0" in pop._item_unmap_buttons
        assert not pop._item_unmap_buttons["slot:0"].isEnabled()

        # Simulate Qt Popup auto-hide on pill click: immediate click stays closed.
        pop.hide()
        qt_app.processEvents()
        plugin._on_live_pill_clicked()
        qt_app.processEvents()
        assert plugin._live_popover is None

        # Next click immediately reopens the popover.
        plugin._on_live_pill_clicked()
        qt_app.processEvents()
        assert plugin._live_popover is not None and plugin._live_popover.isVisible()

        # Clicking inline actions keeps popover open and updates status/error in place.
        pop = plugin._live_popover
        assert "enable" in pop.action_buttons

        def _fail_arm(*_a, **_kw):
            mgr._last_error = "CAN bus offline"
            raise LiveTuningError("CAN bus offline")

        with mock.patch.object(mgr, "arm", side_effect=_fail_arm):
            pop.action_buttons["enable"].click()
        qt_app.processEvents()
        assert plugin._live_popover is pop and pop.isVisible()
        assert any("CAN bus offline" in lbl.text() for lbl in pop.findChildren(QLabel))

        # Successful Enable Live Edit from popover keeps it open and transitions header.
        pop.action_buttons["enable"].click()
        qt_app.processEvents()
        assert plugin._live_popover is pop and pop.isVisible()
        assert pop.header_label is not None and "Enabled" in pop.header_label.text()
        assert "verify" in pop.action_buttons and "disable" in pop.action_buttons

        # Verify RAM Readback keeps popover open; Disable Live Edit... closes before prompt.
        pop.action_buttons["verify"].click()
        qt_app.processEvents()
        assert plugin._live_popover is pop and pop.isVisible()

        with (
            mock.patch.object(
                QMessageBox, "exec", return_value=int(QMessageBox.StandardButton.Cancel)
            ),
            mock.patch.object(QMessageBox, "clickedButton", return_value=None),
        ):
            pop.action_buttons["disable"].click()
        qt_app.processEvents()
        assert plugin._live_popover is None
        plugin.disarm_live_tuning(revert=False)
        qt_app.processEvents()

        # Simulate arm failure after checkable menu item toggled True -> restored to False.
        arm_action.setChecked(True)
        with mock.patch.object(mgr, "arm", side_effect=LiveTuningError("bus busy")):
            plugin.arm_live_tuning(interactive=True)
        qt_app.processEvents()
        assert not mgr.armed
        assert arm_action.isChecked() is False

        # Re-arm -> Unmap enabled, single rebuild on unmap, error status suppresses toast.
        plugin.arm_live_tuning()
        qt_app.processEvents()
        plugin._on_live_pill_clicked()
        qt_app.processEvents()
        pop = plugin._live_popover
        assert pop is not None and pop._item_unmap_buttons["slot:0"].isEnabled()

        toasts: list[str] = []
        err_status = LiveTuningStatus(
            armed=True,
            connected=True,
            allocations=mgr.status.allocations,
            resources=mgr.status.resources,
            last_error="slot unmap refused",
        )
        with (
            mock.patch.object(mgr, "unmap_item", return_value=err_status),
            mock.patch.object(
                window.toasts, "push", side_effect=lambda m, *a, **kw: toasts.append(m)
            ),
        ):
            plugin.live_unmap_item("slot:0", interactive=True)
        assert not any("Unmapped ECU RAM allocation" in m for m in toasts)
        assert any("slot unmap refused" in m for m in toasts)

        # Normal unmap emits status -> popover rebuilds once (not twice).
        gen_before = pop._rebuild_gen
        pop._item_unmap_buttons["slot:0"].click()
        qt_app.processEvents()
        assert pop._rebuild_gen == gen_before + 1

        # Armed status carrying a benign flash_only notice surfaces one non-blocking notice toast,
        # and re-applying the same status after dismiss does not spam.
        toasts.clear()
        armed_flash_notice = LiveTuningStatus(
            armed=True,
            connected=True,
            allocations=mgr.status.allocations,
            resources=mgr.status.resources,
            last_error="table is flash_only",
        )
        with mock.patch.object(
            window.toasts, "push", side_effect=lambda m, *a, **kw: toasts.append(m)
        ):
            plugin._apply_live_tuning_status(mgr, armed_flash_notice)
            window.toasts.dismiss("rom.live.flash_only")
            plugin._apply_live_tuning_status(mgr, armed_flash_notice)
        assert len(toasts) == 1
        assert "local rom buffer" in toasts[0].lower()
        assert "not written to ecu ram" in toasts[0].lower()

        # Fail-closed refusal / ram_diverged mentioning flash_only is NEVER treated as benign:
        # it pushes the real error toast, shows Last error in pill tooltip, and renders error UI.
        toasts.clear()
        fail_closed_err = (
            "Refused live edit on flash_only / unmapped region: unknown ROM range (0x00500)."
        )
        diverged_status = LiveTuningStatus(
            armed=False,
            connected=True,
            ram_diverged=True,
            allocations=mgr.status.allocations,
            resources=mgr.status.resources,
            last_error=fail_closed_err,
        )
        with (
            mock.patch.object(
                window.toasts, "push", side_effect=lambda m, *a, **kw: toasts.append(m)
            ),
            mock.patch.object(
                type(mgr), "status", new_callable=mock.PropertyMock, return_value=diverged_status
            ),
        ):
            plugin._close_live_popover()
            plugin._apply_live_tuning_status(mgr, diverged_status)
            qt_app.processEvents()
            assert any("Refused live edit" in m for m in toasts)
            assert f"Last error: {fail_closed_err}" in plugin.live_status_pill.toolTip()
            plugin._on_live_pill_clicked()
            qt_app.processEvents()
            div_pop = plugin._live_popover
            assert div_pop is not None
            assert any(fail_closed_err in lbl.text() for lbl in div_pop.findChildren(QLabel))
            plugin._close_live_popover()

        # Synchronous manager emitting a benign flash_only status inside its session transaction
        # callback (before _on_live_session_transaction) must produce a single named toast.
        toasts.clear()
        window.toasts.clear()
        orig_mgr_on_tx = mgr._on_transaction
        flash_2d = session.table("tbl-flash-2d")
        sc_flash = session.active_scaling(flash_2d.id)

        def _sync_flash_status_on_tx(tx, kind):
            orig_mgr_on_tx(tx, kind)
            if tx.table_id == flash_2d.id:
                mgr._last_error = "table is flash_only"
                mgr._emit()

        orig_push = window.toasts.push
        with (
            mock.patch.object(mgr, "_on_transaction", side_effect=_sync_flash_status_on_tx),
            mock.patch.object(
                window.toasts,
                "push",
                side_effect=lambda m, *a, **kw: (toasts.append(m), orig_push(m, *a, **kw))[1],
            ),
        ):
            # Re-register transaction listener to use the patched wrapper before plugin's hook.
            session.remove_transaction_listener(orig_mgr_on_tx)
            session.remove_transaction_listener(plugin._on_live_session_transaction)
            session.add_transaction_listener(mgr._on_transaction)
            session.add_transaction_listener(plugin._on_live_session_transaction)
            try:
                assert session.write_table_cells(
                    flash_2d.id,
                    {(0, 0): session.read_cell(flash_2d.id, 0, 0) + sc_flash.fine_step()},
                    label="Sync flash-only status edit",
                )
                qt_app.processEvents()
            finally:
                session.remove_transaction_listener(mgr._on_transaction)
                session.remove_transaction_listener(plugin._on_live_session_transaction)
                session.add_transaction_listener(orig_mgr_on_tx)
                session.add_transaction_listener(plugin._on_live_session_transaction)
        assert len(toasts) == 1
        assert flash_2d.name in toasts[0]

        # Flash-only notice in status.last_error does NOT trigger lock-failure toast on disarm.
        toasts.clear()
        flash_notice_status = LiveTuningStatus(
            armed=False,
            locked_keep_ram=False,
            connected=True,
            last_error="table is flash_only",
        )
        with (
            mock.patch.object(mgr, "disarm", return_value=flash_notice_status),
            mock.patch.object(
                window.toasts, "push", side_effect=lambda m, *a, **kw: toasts.append(m)
            ),
        ):
            plugin.disarm_live_tuning(revert=False, interactive=True)
        assert not any("flash_only" in m for m in toasts)
    finally:
        window.shutdown()
        window.close()
        qt_app.processEvents()


def test_multi_segment_table_properties_diff_jump_provider_tokens_and_2d_key_guards(
    qt_app, tmp_path
) -> None:
    """Verify multi-segment TablePropertiesDialog hex, Diff jump_btn, tokens, and 2D guards."""
    # 1. TablePropertiesDialog multi-segment switch + per-segment hex + Diff jump_btn.
    pack_doc = {
        "schema_version": 1,
        "roms": [
            {
                "rom_id": {
                    "xmlid": "SYN_PROP",
                    "internal_id_address": 0x0010,
                    "internal_id_string": "SYN_PROP",
                    "make": "Bench",
                    "model": "STI",
                    "memmodel": "CAN",
                    "file_size": 0x400,
                },
                "tables": [
                    {
                        "id": "sw-multi",
                        "type": "Switch",
                        "name": "Multi-Seg DTC",
                        "category": "Diagnostics",
                        "storage_type": "bloblist",
                        "endian": "big",
                        "size_x": 1,
                        "size_y": 1,
                        "states": [
                            {
                                "name": "Enabled",
                                "segments": [
                                    {"address": 0x0100, "data": "11223344"},
                                    {"address": 0x0240, "data": "AABB"},
                                ],
                            },
                            {
                                "name": "Disabled",
                                "segments": [
                                    {"address": 0x0100, "data": "00000000"},
                                    {"address": 0x0240, "data": "0000"},
                                ],
                            },
                        ],
                    }
                ],
            }
        ],
    }
    rom_def = parse_definition_pack_document(pack_doc).by_id("SYN_PROP")
    assert rom_def is not None
    raw = bytearray(0x400)
    raw[0x0010:0x0018] = b"SYN_PROP"
    raw[0x0100:0x0104] = bytes.fromhex("11223344")
    raw[0x0104:0x0108] = bytes.fromhex("DEADBEEF")
    raw[0x0240:0x0242] = bytes.fromhex("AABB")
    sess = RomSession(rom_def, bytes(raw))

    prop_dlg = TablePropertiesDialog(sess, "sw-multi")
    try:
        assert "0x000100..0x000103 (4B)" in prop_dlg.addresses_label.text()
        assert "0x000240..0x000241 (2B)" in prop_dlg.addresses_label.text()
        assert prop_dlg.region_combo.count() == 2
        assert prop_dlg.region_combo.itemData(0) == "segment:0"
        assert prop_dlg.region_combo.itemData(1) == "segment:1"
        seg0_hex = prop_dlg.hex_view.toPlainText()
        assert "0x000100" in seg0_hex and "11" in seg0_hex and "44" in seg0_hex
        assert "DE" not in seg0_hex and "AD" not in seg0_hex

        prop_dlg.region_combo.setCurrentIndex(1)
        seg1_hex = prop_dlg.hex_view.toPlainText()
        assert "0x000240" in seg1_hex and "AA" in seg1_hex and "BB" in seg1_hex
    finally:
        prop_dlg.close()

    diff_no_jump = RomDiffSummaryDialog(sess, on_jump=None)
    diff_with_jump = RomDiffSummaryDialog(sess, on_jump=lambda _tid: None)
    try:
        assert diff_no_jump.jump_btn.isHidden() is True
        assert diff_with_jump.jump_btn.isHidden() is False
    finally:
        diff_no_jump.close()
        diff_with_jump.close()

    # 2. FlashDialog _best_matching_provider_id token boundaries.
    window, plugin, live_sess, _provider, _mgr, _rom2 = make_window_with_syn_live(tmp_path)
    try:

        class _FalseSubstrProvider(SimulatedFlashProvider):
            provider_id = "generic.scan.diagnostics"
            display_name = "Generic Scan & Diagnostics Program"
            supported_ecus = ("ScanDiagnostics",)

            def capabilities(self) -> FlashCapabilities:
                return FlashCapabilities(
                    supports_read=True,
                    supports_verify=True,
                    supports_write=True,
                    supported_transports=("simulated",),
                    expected_rom_sizes=(),
                )

        class _ExactTokenProvider(SimulatedFlashProvider):
            provider_id = "subaru.can.sti"
            display_name = "Subaru STI CAN Flasher"
            supported_ecus = ("STI", "CAN")

            def capabilities(self) -> FlashCapabilities:
                return FlashCapabilities(
                    supports_read=True,
                    supports_verify=True,
                    supports_write=True,
                    supported_transports=("simulated",),
                    expected_rom_sizes=(),
                )

        # False substring ("scan"/"diagnostics") must NOT score above generic UDS fallback.
        reg_false = FlashRegistry()
        reg_false.register(UdsFlashProvider())
        reg_false.register(
            _FalseSubstrProvider(
                bytes(raw),
                provider_id="generic.scan.diagnostics",
                display_name="Generic Scan & Diagnostics Program",
            )
        )
        dlg_false = FlashDialog(
            reg_false,
            active_rom_bytes=bytes(raw),
            active_rom_definition=rom_def,
            parent=window,
        )
        try:
            assert dlg_false._best_matching_provider_id() == ""
        finally:
            dlg_false.close()

        # Real token-bounded match ("STI", "CAN") selects the matching provider.
        reg = FlashRegistry()
        reg.register(
            _FalseSubstrProvider(
                bytes(raw),
                provider_id="generic.scan.diagnostics",
                display_name="Generic Scan & Diagnostics Program",
            )
        )
        reg.register(
            _ExactTokenProvider(
                bytes(raw),
                provider_id="subaru.can.sti",
                display_name="Subaru STI CAN Flasher",
            )
        )

        dlg = FlashDialog(
            reg,
            active_rom_bytes=bytes(raw),
            active_rom_definition=rom_def,
            parent=window,
        )
        try:
            assert dlg._best_matching_provider_id() == "subaru.can.sti"
        finally:
            dlg.close()

        # 3. _RomTreeItemDelegate.sizeHint reserves badge width only when live tuning is active.
        live_item = plugin.tree_dock._table_items["tbl-live-2d"]
        flash_item = plugin.tree_dock._table_items["tbl-flash-2d"]
        delegate = plugin.tree_dock._tree_delegate
        opt = QStyleOptionViewItem()
        live_idx = plugin.tree_dock.tree.indexFromItem(live_item, 0)
        flash_idx = plugin.tree_dock.tree.indexFromItem(flash_item, 0)
        assert not live_item.data(0, LIVE_BADGE_ROLE)
        assert not flash_item.data(0, LIVE_BADGE_ROLE)
        live_base_w = super(type(delegate), delegate).sizeHint(opt, live_idx).width()
        assert delegate.sizeHint(opt, live_idx).width() == live_base_w

        plugin.arm_live_tuning()
        qt_app.processEvents()
        assert live_item.data(0, LIVE_BADGE_ROLE)
        assert not flash_item.data(0, LIVE_BADGE_ROLE)
        live_base_w = super(type(delegate), delegate).sizeHint(opt, live_idx).width()
        assert delegate.sizeHint(opt, live_idx).width() == live_base_w + delegate._badge_width()
        flash_base_w = super(type(delegate), delegate).sizeHint(opt, flash_idx).width()
        assert delegate.sizeHint(opt, flash_idx).width() == flash_base_w
        plugin.disarm_live_tuning(revert=True)
        qt_app.processEvents()
        assert not live_item.data(0, LIVE_BADGE_ROLE)

        # 4. 2D curve canvas guards Ctrl+Up / Alt+Up and non-current view mode.
        tbl_2d = live_sess.table("tbl-live-2d")
        spec_2d = plugin.open_table_widget(tbl_2d.id)
        assert spec_2d is not None
        qt_app.processEvents()
        card_2d = window.workspace_area.canvas._cards[spec_2d.id]
        assert isinstance(card_2d, Rom2DWidgetCard)
        base_2d = live_sess.read_cell(tbl_2d.id, 0, 0)

        card_2d.curve_canvas.keyPressEvent(
            QKeyEvent(
                QKeyEvent.Type.KeyPress, Qt.Key.Key_Up, Qt.KeyboardModifier.ControlModifier, ""
            )
        )
        card_2d.curve_canvas.keyPressEvent(
            QKeyEvent(QKeyEvent.Type.KeyPress, Qt.Key.Key_Up, Qt.KeyboardModifier.AltModifier, "")
        )
        assert live_sess.read_cell(tbl_2d.id, 0, 0) == pytest.approx(base_2d)

        card_2d.curve_canvas.set_view_mode("compare")
        card_2d.curve_canvas.keyPressEvent(
            QKeyEvent(QKeyEvent.Type.KeyPress, Qt.Key.Key_Up, Qt.KeyboardModifier.NoModifier, "")
        )
        card_2d.curve_canvas.keyPressEvent(
            QKeyEvent(
                QKeyEvent.Type.KeyPress, Qt.Key.Key_Equal, Qt.KeyboardModifier.NoModifier, "="
            )
        )
        assert live_sess.read_cell(tbl_2d.id, 0, 0) == pytest.approx(base_2d)
    finally:
        window.shutdown()
        window.close()
        qt_app.processEvents()


def test_prompt_disable_live_tuning_revert_disarms_via_disarm_api(qt_app, tmp_path) -> None:
    """'Revert ECU back to Flash' must call disarm(revert=True), not revert_all() alone."""
    window, plugin, _session, _provider, mgr, _rom2 = make_window_with_syn_live(tmp_path)
    try:
        plugin.arm_live_tuning()
        assert mgr.armed

        disarm_calls: list[tuple[bool, bool]] = []
        orig_disarm = mgr.disarm
        orig_revert_all = mgr.revert_all

        def _revert_only_no_disarm():
            was_armed = mgr._armed
            st = orig_revert_all()
            mgr._armed = was_armed
            mgr._emit()
            return mgr.status if was_armed else st

        def _spy_disarm(*, revert: bool = False, lock_keep_ram: bool = False, session_key=None):
            disarm_calls.append((bool(revert), bool(lock_keep_ram)))
            orig_disarm(revert=revert, lock_keep_ram=lock_keep_ram, session_key=session_key)
            if revert:
                mgr._armed = False
                mgr._emit()
            return mgr.status

        chosen_revert: list[QAbstractButton] = []

        def _pick_revert(box_self: QMessageBox) -> int:
            for btn in box_self.buttons():
                if "Revert ECU back to Flash" in btn.text():
                    chosen_revert.append(btn)
                    return 0
            raise AssertionError("Revert to Flash choice button missing")

        def _clicked_revert(_self: QMessageBox) -> QAbstractButton | None:
            return chosen_revert[0] if chosen_revert else None

        toasts: list[str] = []
        orig_push = window.toasts.push

        def _record_toast(msg: str, *args, **kwargs):
            toasts.append(str(msg))
            return orig_push(msg, *args, **kwargs)

        with (
            mock.patch.object(mgr, "revert_all", side_effect=_revert_only_no_disarm),
            mock.patch.object(mgr, "disarm", side_effect=_spy_disarm),
            mock.patch.object(window.toasts, "push", side_effect=_record_toast),
            mock.patch.object(QMessageBox, "exec", _pick_revert),
            mock.patch.object(QMessageBox, "clickedButton", _clicked_revert),
        ):
            res = plugin.prompt_disable_live_tuning()
        qt_app.processEvents()

        assert disarm_calls == [(True, False)]
        assert res is not None and not res.armed and not res.locked_keep_ram
        assert not mgr.armed
        assert any("Live Edit disabled and ECU RAM reverted to Flash" in t for t in toasts)

        # Repeated identical transport errors during interactive disarm(revert=True)
        # must still surface a toast rather than being suppressed by _last_live_error_toasted.
        plugin.arm_live_tuning()
        toasts.clear()
        plugin._last_live_error_toasted = "revert bus timeout"
        with (
            mock.patch.object(window.toasts, "push", side_effect=_record_toast),
            mock.patch.object(mgr, "disarm", side_effect=TimeoutError("revert bus timeout")),
        ):
            plugin.disarm_live_tuning(revert=True, interactive=True)
        qt_app.processEvents()
        assert any("revert bus timeout" in t for t in toasts)
    finally:
        window.shutdown()
        window.close()
        qt_app.processEvents()
