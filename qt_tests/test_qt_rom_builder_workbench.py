"""Headless Qt workbench integration tests for Custom ROM Builder entry points & guards."""

from __future__ import annotations

import json
import os
import types
from typing import TYPE_CHECKING, Any, cast
from unittest import mock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from nulz_studio_sdk.flashing import FlashCapabilities
from nulz_studio_sdk.rom_builder import RomBuilderRequest
from nulz_studio_sdk.rom_overlays import RomImageResolution
from PySide6.QtWidgets import QDialog, QMessageBox

from nulz.flashing import (
    FlashEcuIdentity,
    FlashSessionOutcome,
    SimulatedFlashProvider,
)
from nulz.flashing.constraints import is_resolution_verified_for_definition
from nulz.qt_ui._shell_plugins_reload import evaluate_plugin_safety_blockers
from nulz.qt_ui._shell_rom_builder import (
    guard_live_tuning_for_rom_builder,
    open_built_rom_in_editor_safe,
    resolve_clean_editor_source_for_builder,
    set_rom_builder_worker_active,
    sync_rom_builder_ui_on_plugins_reloaded,
)
from nulz.qt_ui.dialogs._flash_dialog_builder import reconcile_dialog_rom_target
from nulz.qt_ui.dialogs._flash_dialog_ops import _apply_op_outcome_state
from nulz.qt_ui.dialogs.flash_dialog import FlashDialog
from nulz.qt_ui.rom import install_rom_plugin
from nulz.qt_ui.rom_builder.dialog import RomBuilderDialog, RomBuilderDialogOutcome
from nulz.qt_ui.services import QtDialogService, WorkbenchServices
from nulz.qt_ui.shell import DashboardMainWindow
from nulz.rom import ChecksumDomainStatus, ChecksumReport, load_definition_pack
from nulz.updater import (
    InstallSafetyState,
    check_install_safety,
    check_plugin_install_safety,
)
from qt_tests._qt_rom_builder_helpers import (
    SYNTH_ROM_SIZE,
    TAG_BUILT_MAGIC,
    TAG_STOCK_ROOMY,
    TAG_STOCK_TIGHT,
    TAG_SUPERSEDED,
    SyntheticRomBuilderProvider,
    make_synth_image,
    target_base_image_bytes,
)
from qt_tests._qt_workbench_helpers import ensure_qt_app, make_plan

if TYPE_CHECKING:
    from pathlib import Path


def _build_pack(root: Path) -> Any:
    pack_doc: dict[str, Any] = {
        "schema_version": 1,
        "roms": [
            {
                "rom_id": {
                    "xmlid": "SBLD01",
                    "internal_id_address": 0x0090,
                    "internal_id_string": "SBLD01",
                    "file_size": SYNTH_ROM_SIZE,
                    "endian": "big",
                },
                "tables": [
                    {
                        "id": "main_fuel",
                        "type": "2D",
                        "name": "Main Fuel",
                        "category": "Fuel",
                        "description": "Stock fuel table",
                        "address": 0x0020,
                        "storage_type": "uint8",
                        "endian": "big",
                        "size_x": 4,
                        "size_y": 1,
                        "scaling": {
                            "name": "raw",
                            "units": "raw",
                            "expression": "x",
                            "to_raw": "x",
                            "format": "0",
                        },
                    }
                ],
            },
            {
                "rom_id": {
                    "xmlid": "SBLD02",
                    "internal_id_address": 0x0090,
                    "internal_id_string": "SBLD02",
                    "file_size": SYNTH_ROM_SIZE,
                    "endian": "big",
                },
                "tables": [
                    {
                        "id": "main_fuel",
                        "type": "2D",
                        "name": "Main Fuel V2",
                        "category": "Fuel",
                        "description": "Superseded fuel table",
                        "address": 0x0020,
                        "storage_type": "uint8",
                        "endian": "big",
                        "size_x": 4,
                        "size_y": 1,
                        "scaling": {
                            "name": "raw",
                            "units": "raw",
                            "expression": "x",
                            "to_raw": "x",
                            "format": "0",
                        },
                    }
                ],
            },
        ],
    }
    path = root / "builder_pack.romdef.json"
    path.write_text(json.dumps(pack_doc), encoding="utf-8")
    return load_definition_pack(path)


class _SynthBuiltResolver:
    resolver_id = "qt.builder.resolver"
    display_name = "Qt Builder Resolver"
    priority = 10

    def resolve_image(
        self,
        image: bytes,
        /,
        *,
        base_definition: Any = None,
        pack: Any = None,
    ) -> RomImageResolution | None:
        del base_definition
        if len(image) != SYNTH_ROM_SIZE:
            return None
        if image[0x1E0:0x1E4] != TAG_BUILT_MAGIC:
            return None
        xmlid = "SBLD02" if image[0x10:0x14] == b"STS2" else "SBLD01"
        base_def = pack.by_id(xmlid) if pack is not None else None
        return RomImageResolution(
            match_kind="patched",
            code_layout_id="tight_dual_win",
            checksum_layout_id="cs_synth",
            base_definition=base_def,
            base_xmlid=xmlid,
            resolver_id=self.resolver_id,
        )


class _ConstrainedSimFlashProvider(SimulatedFlashProvider):
    def __init__(self, initial_rom: bytes) -> None:
        super().__init__(
            initial_rom,
            provider_id="sim.builder.flash",
            display_name="Simulated Constrained Flasher",
            ecu_id="SBLD01",
            rom_id="SBLD01",
            block_size=0x100,
            chunk_size=0x100,
            battery_voltage=12.6,
            write_hardware_qualified=True,
        )

    def capabilities(self) -> FlashCapabilities:
        base = super().capabilities()
        return FlashCapabilities(
            supports_read=True,
            supports_verify=True,
            supports_write=True,
            supports_block_write=True,
            supports_recovery=True,
            write_hardware_qualified=True,
            read_only_default=True,
            supported_transports=base.supported_transports,
            expected_rom_sizes=base.expected_rom_sizes,
            block_size=base.block_size,
            cal_region_range=(0x008200, 0x01FFFF),
        )


def _make_workbench(root: Path) -> DashboardMainWindow:
    win = DashboardMainWindow(make_plan(root / "settings.json"))
    install_rom_plugin(win)
    return win


def test_menu_visibility_gating_reload_and_clean_on_disk_source(tmp_path: Path) -> None:
    app = ensure_qt_app()
    pack = _build_pack(tmp_path)
    win = _make_workbench(tmp_path / "env_menu")
    try:
        app.processEvents()
        act = win.menu_actions["rom.builder"]
        assert act.property("ui_id") == "menu.rom.builder"
        # No RomBuilderProvider registered -> hidden
        assert not act.isVisible()

        # Registering provider & syncing reveals entry point
        prov = SyntheticRomBuilderProvider()
        win.plugin_host.rom_builders.register(prov)
        win._sync_menu_states(force=True)
        assert act.isVisible()
        assert act.isEnabled()

        # Unregistering hides it again
        win.plugin_host.rom_builders.unregister(prov.provider_id)
        win._sync_menu_states(force=True)
        assert not act.isVisible()

        # Clean on-disk session vs dirty session source resolution (never reads session.working)
        assert win.rom_plugin is not None
        win.rom_plugin.pack = pack
        rom_file = tmp_path / "clean_stock.bin"
        rom_file.write_bytes(make_synth_image(TAG_STOCK_ROOMY))
        sess = win.rom_plugin.open_rom(
            rom_file, persist=False, reveal_dock=False, interactive=False
        )
        clean_path, notice = resolve_clean_editor_source_for_builder(win)
        assert clean_path == rom_file.resolve()
        assert notice == ""

        # Modify a cell -> dirty session must NOT be passed as source!
        sess.write_table_cells("main_fuel", {(0, 0): 42.0})
        assert sess.is_dirty
        dirty_path, dirty_notice = resolve_clean_editor_source_for_builder(win)
        assert dirty_path is None
        assert "unsaved" in dirty_notice.lower()
        win.rom_plugin.close_rom(interactive=False)
    finally:
        win.shutdown()
        win.close()
        app.processEvents()


def test_open_rom_bytes_save_as_tree_info_and_confirm_close_copy(tmp_path: Path) -> None:
    app = ensure_qt_app()
    pack = _build_pack(tmp_path)
    win = _make_workbench(tmp_path / "env_bytes")
    try:
        app.processEvents()
        assert win.rom_plugin is not None
        win.rom_plugin.pack = pack
        win.plugin_host.rom_image_resolvers.register(_SynthBuiltResolver())

        built_img = bytearray(make_synth_image(TAG_STOCK_ROOMY))
        built_img[0x1E0:0x1E4] = TAG_BUILT_MAGIC
        sugg_path = tmp_path / "suggested_dir" / "SBLD01_custom.bin"
        sugg_path.parent.mkdir(parents=True, exist_ok=True)

        sess = win.rom_plugin.open_rom_bytes(
            bytes(built_img),
            suggested_save_path=sugg_path,
            never_saved=True,
            reveal_dock=True,
            interactive=False,
        )
        assert sess.never_saved is True
        assert sess.is_dirty is True
        assert sess.source_path is None
        assert sess.suggested_save_path == sugg_path

        # RomCalibrationTreeDock._sync_session_info keeps info_label visible for in-memory sessions
        dock = win.rom_plugin.tree_dock
        assert not dock.info_label.isHidden()
        assert "SBLD01_custom.bin" in dock.info_label.text()

        # prompt_save_rom_as wires suggested_save_path as initial path
        captured_initial: list[str] = []

        class _StubDialogs(QtDialogService):
            def save_file(
                self,
                parent: Any,
                caption: str,
                start_dir: str = "",
                name_filter: str = "",
            ) -> tuple[str, str]:
                del parent, caption
                captured_initial.append(start_dir)
                return ("", name_filter)

        win.configure_services(WorkbenchServices(dialogs=_StubDialogs(native=False)))
        assert win.rom_plugin.prompt_save_rom_as() is None
        assert captured_initial == [str(sugg_path)]

        # confirm_close_dirty_roms displays explicit "Unsaved built ROM image" copy
        captured_texts: list[str] = []

        def _fake_msg_exec(box_self: QMessageBox) -> int:
            captured_texts.append(box_self.text() + "\n" + box_self.informativeText())
            return int(QMessageBox.StandardButton.Cancel)

        with (
            mock.patch.object(QMessageBox, "exec", new=_fake_msg_exec),
            mock.patch.object(
                QMessageBox,
                "clickedButton",
                new=lambda b: b.button(QMessageBox.StandardButton.Cancel),
            ),
        ):
            assert win.rom_plugin.confirm_close_dirty_roms(interactive=True) is False
        assert captured_texts
        assert "Unsaved built ROM image" in captured_texts[0]

        # Close cleanly without prompt
        win.rom_plugin.close_rom(interactive=False)
    finally:
        win.shutdown()
        win.close()
        app.processEvents()


def test_live_edit_guard_and_plugin_reload_safety_lock(tmp_path: Path) -> None:
    app = ensure_qt_app()
    win = _make_workbench(tmp_path / "env_guards")
    try:
        app.processEvents()
        assert win.rom_plugin is not None
        fake_mgr = types.SimpleNamespace(armed=True)
        win.rom_plugin._live_tuning = cast("Any", fake_mgr)

        # Case 1: user cancels disable -> mgr stays armed -> guard returns False
        with mock.patch.object(
            win.rom_plugin, "prompt_disable_live_tuning", return_value=None
        ) as prompt_mock:
            assert guard_live_tuning_for_rom_builder(win) is False
            prompt_mock.assert_called_once()

        # Case 2: prompt disarms live tuning and forwards modal parent when given
        seen_parents: list[Any] = []

        def _disarm(*, parent: Any = None) -> None:
            seen_parents.append(parent)
            fake_mgr.armed = False

        modal_parent = QDialog(win)
        with mock.patch.object(
            win.rom_plugin, "prompt_disable_live_tuning", side_effect=_disarm
        ) as prompt_mock2:
            assert guard_live_tuning_for_rom_builder(win, parent=modal_parent) is True
            prompt_mock2.assert_called_once_with(parent=modal_parent)
        assert seen_parents == [modal_parent]
        modal_parent.close()

        # Per-dialog worker tracking does not clear safety lock while another worker lives
        set_rom_builder_worker_active(win, worker_token=101, active=True)
        set_rom_builder_worker_active(win, worker_token=102, active=True)
        set_rom_builder_worker_active(win, worker_token=102, active=False)
        assert win.install_safety_state().rom_builder_active is True
        set_rom_builder_worker_active(win, worker_token=101, active=False)
        assert win.install_safety_state().rom_builder_active is False

        # Plugin-reload safety lock: rom_builder_active exposed in install_safety_state()
        assert check_install_safety(InstallSafetyState(rom_builder_active=True))
        assert check_plugin_install_safety(InstallSafetyState(rom_builder_active=True))
        assert win.install_safety_state().rom_builder_active is False
        assert not evaluate_plugin_safety_blockers(win)

        win._rom_builder_worker_active = True
        assert win.install_safety_state().rom_builder_active is True
        blockers = evaluate_plugin_safety_blockers(win)
        assert any("Custom ROM Builder" in b for b in blockers)
        win._rom_builder_worker_active = False

        sentinel_dlg = mock.MagicMock()
        win._active_rom_builder_dialog = sentinel_dlg
        assert win.install_safety_state().rom_builder_active is True
        assert any("Custom ROM Builder" in b for b in evaluate_plugin_safety_blockers(win))
        # Singleton guard activates existing dialog rather than spawning a second one
        assert win.open_rom_builder_dialog() is None
        sentinel_dlg.raise_.assert_called_once()
        sentinel_dlg.activateWindow.assert_called_once()
        win._active_rom_builder_dialog = None
    finally:
        win.shutdown()
        win.close()
        app.processEvents()


def test_flash_dialog_builder_handoff_constraints_confirm_and_modal_unwind(tmp_path: Path) -> None:
    app = ensure_qt_app()
    pack = _build_pack(tmp_path)
    win = _make_workbench(tmp_path / "env_flash")
    try:
        app.processEvents()
        assert win.rom_plugin is not None
        win.rom_plugin.pack = pack
        win.plugin_host.rom_image_resolvers.register(_SynthBuiltResolver())

        tight_readback = make_synth_image(TAG_STOCK_TIGHT)
        sim_flash = _ConstrainedSimFlashProvider(tight_readback)
        win.plugin_host.flash_providers.register(sim_flash, replace=True)

        prov = SyntheticRomBuilderProvider()
        win.plugin_host.rom_builders.register(prov)

        # Build a FlashDialog wired with rom_builder hooks
        readback_path = tmp_path / "readback_ecu.bin"
        readback_path.write_bytes(tight_readback)

        # 1. Readback -> Customize ROM -> Use in Flasher preserves _ecu_baseline_bytes,
        #    persists _target_resolution and _target_write_constraints, locks FlashConfirmDialog.
        built_path = tmp_path / "SBLD01_build.bin"
        tight_req = RomBuilderRequest(selected_features=("core_hooks", "map_switch"))
        tight_plan = prov.plan(tight_readback, tight_req)
        tight_res = prov.build(tight_readback, tight_req)
        built_path.write_bytes(tight_res.rom_bytes)
        assert tight_plan.write_constraints.requires_full_write is True

        captured_builder_kwargs: list[dict[str, Any]] = []

        def _fake_open_builder_use(**kwargs: Any) -> RomBuilderDialogOutcome:
            captured_builder_kwargs.append(kwargs)
            return RomBuilderDialogOutcome(
                action="use_in_flasher",
                result=tight_res,
                saved_path=built_path,
                suggested_save_path=built_path,
            )

        has_builders = True
        dlg = FlashDialog(
            win.plugin_host.flash_providers,
            checksum_registry=win.plugin_host.checksums,
            transport_registry=win.plugin_host.transports,
            rom_definition_resolver=win._resolve_flash_rom_definition,
            rom_definition_by_id=pack.by_id,
            rom_image_resolver=win._resolve_flash_rom_image,
            has_rom_builders=lambda: has_builders,
            on_open_rom_builder=_fake_open_builder_use,
            parent=win,
        )
        try:
            dlg.set_checksum_verifier(
                lambda _img: ChecksumReport(
                    layout_key="cs_synth",
                    domains=(ChecksumDomainStatus("main", "sum16", 0, 1, 1),),
                )
            )
            assert dlg.select_provider("sim.builder.flash")
            assert dlg.customize_rom_btn.property("ui_id") == "dialog.flash.btn.builder"
            assert not dlg.customize_rom_btn.isHidden()

            # Simulate plugin reload removing all rom builders -> button hides cleanly
            has_builders = False
            win._active_flash_dialog = dlg
            sync_rom_builder_ui_on_plugins_reloaded(win)
            assert dlg.customize_rom_btn.isHidden()
            has_builders = True
            sync_rom_builder_ui_on_plugins_reloaded(win)
            win._active_flash_dialog = None
            assert not dlg.customize_rom_btn.isHidden()

            # Simulate stale editor _reference_image + readback baseline
            dlg._reference_image = b"\x00" * SYNTH_ROM_SIZE
            dlg._last_read_bytes = tight_readback
            dlg._last_read_path = readback_path
            dlg._ecu_baseline_bytes = tight_readback

            dlg._on_customize_rom_clicked()
            assert len(captured_builder_kwargs) == 1
            assert captured_builder_kwargs[0]["readback_dir"] == tmp_path
            assert dlg._ecu_baseline_bytes == tight_readback
            assert dlg._reference_image is None
            assert dlg._target_resolution is not None
            assert dlg._target_resolution.match_kind == "patched"
            assert dlg._rom_definition is not None
            assert dlg._rom_definition.match_kind == "patched"
            assert dlg._target_write_constraints is not None
            assert dlg._target_write_constraints.requires_full_write is True
            assert "Patched ROM" in dlg.image_match_label.text()
            assert not dlg.image_match_constraint_chip.isHidden()
            assert dlg.image_match_constraint_chip.text() == "Full Write Only"

            # start_write(mode="block") fails closed when full write is required
            assert (
                dlg.start_write(confirmed=True, mode="block", reference_image=tight_readback)
                is False
            )
            assert "WRITE blocked" in dlg._last_start_error

            # FlashConfirmDialog locks mode_combo to Full flash with full_write_reason
            confirm = dlg.build_confirm_dialog("write")
            try:
                assert confirm.mode_combo is not None
                assert confirm.mode_combo.count() == 1
                assert confirm.selected_write_choice() == "full"
                assert not confirm.mode_combo.isEnabled()
                assert confirm.write_mode_note_label is not None
                assert "Lower Cal Window" in confirm.write_mode_note_label.text()
            finally:
                confirm.close()
                confirm.deleteLater()

            # Superseded ROM also locks mode_combo and displays superseded details in confirm dialog
            sup_img = make_synth_image(TAG_SUPERSEDED)
            sup_res = prov.build(
                sup_img,
                RomBuilderRequest(
                    selected_features=(),
                    calibration_mode="discard_source",
                    confirm_superseded=True,
                    target_base_image=target_base_image_bytes(),
                ),
            )
            dlg.set_target_image(
                sup_res.rom_bytes,
                rom_definition=None,
                rom_resolution=sup_res.resolution,
                write_constraints=sup_res.write_constraints,
                label="superseded_upgrade.bin",
            )
            assert dlg._rom_definition is not None
            assert dlg._rom_definition.rom_id.xmlid == "SBLD02"
            assert dlg._rom_definition.match_kind == "superseded"
            assert is_resolution_verified_for_definition(
                sup_res.rom_bytes, dlg._rom_definition, dlg._target_resolution
            )
            # Without Identify ECU, superseded cross-flash is blocked fail-closed.
            sup_confirm = dlg.build_confirm_dialog("write")
            try:
                assert sup_confirm.mode_combo is not None
                assert not sup_confirm.mode_combo.isEnabled()
                assert sup_confirm.selected_write_choice() == "full"
                assert sup_confirm.cross_flash_label is not None
                assert "Superseded" in sup_confirm.cross_flash_label.text()
                assert "TCM" in sup_confirm.cross_flash_label.text()
                assert not sup_confirm.confirm_btn.isEnabled()
                assert "Identify ECU" in sup_confirm.blockers_label.text()
            finally:
                sup_confirm.close()
                sup_confirm.deleteLater()

            # After Identify ECU reports SBLD01, superseded cross-flash confirm unblocks.
            dlg._refresh_ecu_status_badges(
                FlashEcuIdentity(
                    ecu_id="SBLD01", rom_id="SBLD01", rom_size=SYNTH_ROM_SIZE, battery_voltage=12.6
                ),
                12.6,
            )
            dlg._run_local_image_audit()
            sup_confirm_id = dlg.build_confirm_dialog("write")
            try:
                assert sup_confirm_id.confirm_btn.isEnabled()
                assert sup_confirm_id.cross_flash_label is not None
                assert "SBLD01" in sup_confirm_id.cross_flash_label.text()
                assert "SBLD02" in sup_confirm_id.cross_flash_label.text()
            finally:
                sup_confirm_id.close()
                sup_confirm_id.deleteLater()
        finally:
            dlg.cleanup_signals()
            dlg.close()

        # 2. FlashDialog -> Customize ROM -> Open in ROM Editor cleanly unwinds FlashDialog.exec()
        #    BEFORE calling rom_plugin.open_rom_bytes().
        flash_active_when_open_bytes_called: list[bool] = []
        orig_open_bytes = win.rom_plugin.open_rom_bytes

        def _spy_open_bytes(*args: Any, **kwargs: Any) -> Any:
            flash_active_when_open_bytes_called.append(win._active_flash_dialog is not None)
            return orig_open_bytes(*args, **kwargs)

        def _fake_builder_exec_open_editor(builder_self: RomBuilderDialog) -> int:
            builder_self._outcome = RomBuilderDialogOutcome(
                action="open_in_editor",
                result=tight_res,
                saved_path=None,
                suggested_save_path=tmp_path / "unwound_custom.bin",
            )
            return int(QDialog.DialogCode.Accepted)

        def _fake_flash_exec(flash_self: FlashDialog) -> int:
            flash_self._on_customize_rom_clicked()
            return int(QDialog.DialogCode.Accepted)

        with (
            mock.patch.object(win.rom_plugin, "open_rom_bytes", side_effect=_spy_open_bytes),
            mock.patch.object(RomBuilderDialog, "exec", new=_fake_builder_exec_open_editor),
            mock.patch.object(FlashDialog, "exec", new=_fake_flash_exec),
        ):
            win.open_flash_dialog()

        assert flash_active_when_open_bytes_called == [False]
        assert win._active_flash_dialog is None
        assert win.rom_plugin.session is not None
        assert win.rom_plugin.session.never_saved is True
        assert win.rom_plugin.session.suggested_save_path == tmp_path / "unwound_custom.bin"
        win.rom_plugin.close_rom(interactive=False)

        # 3. open_built_rom_in_editor_safe handles open_rom_bytes failure by offering disk save
        fallback_out = tmp_path / "rescued_built.bin"

        class _RescueDialogs(QtDialogService):
            def save_file(
                self,
                parent: Any,
                caption: str,
                start_dir: str = "",
                name_filter: str = "",
            ) -> tuple[str, str]:
                del parent, caption, start_dir
                return (str(fallback_out), name_filter)

        win.configure_services(WorkbenchServices(dialogs=_RescueDialogs(native=False)))
        with (
            mock.patch.object(
                win.rom_plugin, "open_rom_bytes", side_effect=ValueError("no matching definition")
            ),
            mock.patch.object(QMessageBox, "warning", return_value=QMessageBox.StandardButton.Save),
        ):
            assert (
                open_built_rom_in_editor_safe(
                    win, tight_res.rom_bytes, suggested_save_path=fallback_out
                )
                is False
            )
        assert fallback_out.read_bytes() == tight_res.rom_bytes
    finally:
        win.shutdown()
        win.close()
        app.processEvents()


def test_flash_reconcile_fail_closed_browse_priority_and_confirm_refresh(tmp_path: Path) -> None:
    app = ensure_qt_app()
    pack = _build_pack(tmp_path)
    win = _make_workbench(tmp_path / "env_flash_edge")
    try:
        app.processEvents()
        assert win.rom_plugin is not None
        win.rom_plugin.pack = pack
        prov = SyntheticRomBuilderProvider()
        win.plugin_host.rom_builders.register(prov)

        # 1. reconcile_dialog_rom_target never pairs SBLD01 with an SBLD02 resolution.
        sbld01 = pack.by_id("SBLD01")
        assert sbld01 is not None
        explicit_sbld02 = RomImageResolution(
            match_kind="superseded",
            code_layout_id="roomy_single_win",
            checksum_layout_id="cs_synth",
            base_xmlid="SBLD02",
        )
        mismatched_def, eff_res = reconcile_dialog_rom_target(
            sbld01, None, explicit_sbld02, definition_lookup=None
        )
        assert mismatched_def is None
        assert eff_res is not None and eff_res.base_xmlid == "SBLD02"
        matched_def, _eff2 = reconcile_dialog_rom_target(
            sbld01, None, explicit_sbld02, definition_lookup=pack.by_id
        )
        assert matched_def is not None and matched_def.rom_id.xmlid == "SBLD02"

        # 2. Browse .bin after Read ROM overrides readback source for Customize ROM
        #    while preserving _last_read_bytes and _ecu_baseline_bytes.
        readback_bytes = make_synth_image(TAG_STOCK_ROOMY)
        browsed_path = tmp_path / "browsed_tight.bin"
        browsed_bytes = make_synth_image(TAG_STOCK_TIGHT)
        browsed_path.write_bytes(browsed_bytes)

        sim_flash = _ConstrainedSimFlashProvider(readback_bytes)
        win.plugin_host.flash_providers.register(sim_flash, replace=True)
        captured_kwargs: list[dict[str, Any]] = []

        def _capture_builder(**kwargs: Any) -> None:
            captured_kwargs.append(kwargs)

        dlg = FlashDialog(
            win.plugin_host.flash_providers,
            checksum_registry=win.plugin_host.checksums,
            transport_registry=win.plugin_host.transports,
            rom_definition_resolver=win._resolve_flash_rom_definition,
            rom_definition_by_id=pack.by_id,
            rom_image_resolver=win._resolve_flash_rom_image,
            has_rom_builders=lambda: True,
            on_open_rom_builder=_capture_builder,
            parent=win,
        )
        try:
            assert dlg.select_provider("sim.builder.flash")
            read_path = tmp_path / "ecu_readback.bin"
            read_path.write_bytes(readback_bytes)
            _apply_op_outcome_state(
                dlg,
                FlashSessionOutcome(
                    ok=True,
                    operation="read",
                    state="complete",
                    rom_bytes=readback_bytes,
                    backup_path=read_path,
                ),
            )
            dlg._on_customize_rom_clicked()
            assert captured_kwargs[-1]["initial_source_path"] == read_path
            assert captured_kwargs[-1]["initial_source_bytes"] == readback_bytes

            dlg.set_target_image(
                browsed_bytes,
                rom_definition=None,
                target_path=browsed_path,
                label=str(browsed_path),
            )
            assert dlg._last_read_bytes == readback_bytes
            assert dlg._ecu_baseline_bytes == readback_bytes
            dlg._on_customize_rom_clicked()
            assert captured_kwargs[-1]["initial_source_path"] == browsed_path
            assert captured_kwargs[-1]["initial_source_bytes"] is None

            # 3. FlashConfirmDialog refreshes blockers & write_mode after Recalculate Checksums,
            #    and on_write_clicked refuses silent block_ref -> full escalation or error bypass.
            cs_valid = {"ok": False}
            dlg.set_checksum_verifier(
                lambda _img: ChecksumReport(
                    layout_key="cs_synth",
                    domains=(
                        ChecksumDomainStatus("main", "sum16", 0, 1, 1 if cs_valid["ok"] else 2),
                    ),
                )
            )
            dlg._run_local_image_audit()
            assert dlg._last_checksum_valid is False

            confirm = dlg.build_confirm_dialog("write")
            try:
                assert not confirm.confirm_btn.isEnabled()

                def _fake_recalc() -> tuple[bool, str, str]:
                    cs_valid["ok"] = True
                    dlg._last_checksum_valid = True
                    dlg._last_checksum_text = "Checksums: OK (1/1)"
                    dlg._last_write_constraints_error = "Write constraints audit failed."
                    dlg._effective_requires_full_write = True
                    dlg._effective_full_write_reason = "Recalculated image requires Full Flash."
                    return True, dlg._last_checksum_text, "DEADBEEF"

                confirm._on_recalculate = _fake_recalc
                confirm._on_recalc_clicked()
                assert not confirm.confirm_btn.isEnabled()
                assert "Write constraints audit failed." in confirm.blockers_label.text()
                assert confirm.mode_combo is not None
                assert not confirm.mode_combo.isEnabled()
                assert confirm.selected_write_choice() == "full"
            finally:
                confirm.close()
                confirm.deleteLater()

            # Stale block_ref confirmation must not silently escalate to full write.
            dlg._last_write_constraints_error = ""
            dlg._effective_requires_full_write = True
            dlg._effective_full_write_reason = "Cal window blocked."
            fake_confirm = mock.MagicMock()
            fake_confirm.exec.return_value = QDialog.DialogCode.Accepted
            fake_confirm.selected_write_choice.return_value = "block_ref"
            with (
                mock.patch.object(dlg, "build_confirm_dialog", return_value=fake_confirm),
                mock.patch.object(dlg, "start_write") as start_write_mock,
                mock.patch.object(QMessageBox, "warning") as warn_mock,
            ):
                dlg._on_write_clicked()
                start_write_mock.assert_not_called()
                warn_mock.assert_called_once()
        finally:
            dlg.cleanup_signals()
            dlg.close()
    finally:
        win.shutdown()
        win.close()
        app.processEvents()
