"""Headless Qt tests for RomBuilderDialog, ResourceBudgetPanel, and FeatureListPanel."""

from __future__ import annotations

import hashlib
import os
import threading
import time
from typing import TYPE_CHECKING, Any
from unittest import mock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from nulz_studio_sdk.rom_builder import (
    MemoryAllocationSpan,
    RomBuilderDiagnostic,
    RomBuilderFeatureOptionSpec,
    RomBuilderFeatureSpec,
    RomBuilderInspection,
    RomBuilderPlan,
    RomBuilderRegistry,
    RomBuilderRequest,
    RomBuilderResult,
)
from PySide6.QtWidgets import QMessageBox

from nulz.qt_ui.rom_builder import RomBuilderDialog
from nulz.qt_ui.rom_builder._budget_bar import is_dynamic_ram_pool_span
from nulz.qt_ui.rom_builder._dialog_helpers import (
    compute_default_save_path,
    has_target_base_plan_error,
    is_superseded_inspection,
    requires_target_base_image,
)
from nulz.qt_ui.rom_builder._feature_options import FeatureOptionsPanel
from nulz.qt_ui.rom_builder.feature_list import FeatureListPanel
from nulz.qt_ui.rom_builder.worker import RomBuilderWorker
from nulz.qt_ui.services import QtDialogService
from nulz.qt_ui.theme import DARK_THEME, DAY_THEME, apply_theme
from nulz.qt_ui.widgets.pill_badge import PillBadge
from qt_tests._qt_rom_builder_helpers import (
    TAG_CAL_VARIANT,
    TAG_LEGACY_PATCH,
    TAG_PATCHED_BH,
    TAG_STOCK_ROOMY,
    TAG_STOCK_TIGHT,
    TAG_SUPERSEDED,
    TAG_UNQUALIFIED,
    SyntheticRomBuilderProvider,
    make_slow_then_fast_plan_gate,
    make_synth_image,
    target_base_image_bytes,
)
from qt_tests._qt_workbench_helpers import ensure_qt_app

if TYPE_CHECKING:
    from pathlib import Path


def _registry_with_provider() -> tuple[RomBuilderRegistry, SyntheticRomBuilderProvider]:
    prov = SyntheticRomBuilderProvider()
    return RomBuilderRegistry((prov,)), prov


def test_stock_build_dependencies_conflicts_options_and_save(tmp_path: Path) -> None:
    app = ensure_qt_app()
    reg, prov = _registry_with_provider()
    src_path = tmp_path / "stock_roomy.bin"
    src_path.write_bytes(make_synth_image(TAG_STOCK_ROOMY))

    dlg = RomBuilderDialog(reg, initial_source_path=src_path, readback_dir=tmp_path)
    try:
        assert dlg.wait_for_idle()
        assert dlg.property("ui_id") == "dialog.rom_builder"
        assert dlg.current_step == 0
        assert dlg.inspection is not None and dlg.inspection.supported
        assert dlg.unsupported_card.isHidden()
        assert dlg.clean_defaults_notice.isHidden()
        assert dlg.superseded_card.isHidden()
        assert dlg.next_btn.isEnabled()
        dlg.next_btn.click()
        assert dlg.current_step == 1

        # Experimental category is ordered at the end of the feature list
        cat_labels = [
            w.text()
            for idx in range(dlg.feature_list._rows_layout.count())
            if (w := dlg.feature_list._rows_layout.itemAt(idx).widget()) is not None
            and isinstance(w, type(dlg.source_summary_label))
        ]
        assert cat_labels and cat_labels[-1] == "Experimental"

        # Selecting map_switch auto-resolves required dependency core_hooks and flags conflict.
        dlg.feature_list.set_feature_selected("map_switch", selected=True)
        assert dlg.wait_for_idle()
        assert set(dlg.feature_list.selected_features()) == {"core_hooks", "map_switch"}
        alt_row = dlg.feature_list.row_for_feature("alt_scheduler")
        assert alt_row is not None
        assert not alt_row.conflict_badge.isHidden()
        assert "Map Switching" in alt_row.conflict_badge.text()
        assert not alt_row.checkbox.isEnabled()
        assert not alt_row.hw_untested_badge.isHidden()

        # Enabling live_tuning reveals FeatureOptionsPanel initialized from default=512
        # and dynamically updates the RAM pool readout when changed to 1024.
        dlg.feature_list.set_feature_selected("live_tuning", selected=True)
        assert dlg.wait_for_idle()
        assert dlg.feature_list.feature_options()["live_tuning"] == {
            "pool_size": 512,
            "safe_boot": True,
        }
        assert not dlg.budget_panel.ram_section.pool_badge.isHidden()
        assert "512 B" in dlg.budget_panel.ram_section.pool_badge.text()

        assert dlg.feature_list.set_option_value("live_tuning", "pool_size", 1024)
        assert dlg.wait_for_idle()
        assert "1 KiB" in dlg.budget_panel.ram_section.pool_badge.text()

        # Clickable "Won't fit" fit-hint pill reveals inline detail on click.
        over_row = dlg.feature_list.row_for_feature("overflow_pack")
        assert over_row is not None
        assert not over_row.fit_hint_btn.isHidden()
        assert over_row.fit_hint_detail.isHidden()
        over_row.fit_hint_btn.click()
        assert not over_row.fit_hint_detail.isHidden()
        assert "12,288 B" in over_row.fit_hint_detail.text()

        # Unified per-window budget renders StackedWindowBar on roomy 1-window layout too.
        assert len(dlg.budget_panel.flash_bars) == 1
        assert len(dlg.budget_panel.ram_bars) == 1
        assert "Reserved checksum footer" in dlg.budget_panel.flash_bars[0].toolTip()

        # Build succeeds, transitions to Step 3, and populates <readback_dir>/<suggested_filename>.
        assert dlg.build_btn.isEnabled()
        assert dlg.start_build()
        assert dlg.wait_for_idle()
        assert dlg.current_step == 2
        assert dlg.build_result is not None
        assert not dlg.result_panel.isHidden()
        expected_out = tmp_path / "SBLD01_custom.bin"
        assert dlg.save_path_edit.text() == str(expected_out)

        # Back button returns to Step 2 cleanly; stepper returns to Step 3 while result is valid
        dlg.back_btn.click()
        assert dlg.current_step == 1
        assert dlg.go_to_step(2)
        assert dlg.current_step == 2

        # Mandatory disk save guard on Use in Flasher: empty path blocks closing.
        dlg.save_path_edit.setText("")
        with mock.patch.object(QMessageBox, "warning") as warn_mock:
            assert not dlg.use_built_rom_in_flasher()
            warn_mock.assert_called_once()
        assert dlg.outcome.action == "cancelled"

        # Valid editable save path writes built .bin atomically before returning use_in_flasher.
        custom_out = tmp_path / "custom_edited_name.bin"
        dlg.save_path_edit.setText(str(custom_out))
        assert dlg.use_built_rom_in_flasher()
        assert dlg.outcome.action == "use_in_flasher"
        assert dlg.outcome.saved_path == custom_out.resolve()
        assert custom_out.read_bytes() == dlg.build_result.rom_bytes
        assert len(prov.build_requests) == 1
    finally:
        dlg.cleanup_signals()
        dlg.close()
        app.processEvents()


def test_calibration_variant_clean_defaults_rebuild_and_rollback_to_stock(tmp_path: Path) -> None:
    app = ensure_qt_app()
    reg, _prov = _registry_with_provider()

    # 1. Calibration-variant build
    cal_path = tmp_path / "cal_variant.bin"
    cal_path.write_bytes(make_synth_image(TAG_CAL_VARIANT))
    dlg = RomBuilderDialog(reg, initial_source_path=cal_path)
    try:
        assert dlg.wait_for_idle()
        assert dlg.inspection is not None
        assert dlg.inspection.match_kind == "calibration_variant"
        assert "Calibration Variant" in dlg.source_summary_label.text()
        dlg.feature_list.set_feature_selected("core_hooks", selected=True)
        assert dlg.wait_for_idle()
        assert dlg.start_build()
        assert dlg.wait_for_idle()
        assert dlg.open_built_rom_in_editor()
        assert dlg.outcome.action == "open_in_editor"
        assert dlg.outcome.saved_path is None
        assert dlg.outcome.suggested_save_path is not None
    finally:
        dlg.cleanup_signals()
        dlg.close()

    # 2. Clean-defaults rebuild & rollback-to-stock on patched build-header image
    patched_path = tmp_path / "patched_bh.bin"
    patched_path.write_bytes(make_synth_image(TAG_PATCHED_BH))
    dlg2 = RomBuilderDialog(reg, initial_source_path=patched_path)
    try:
        assert dlg2.wait_for_idle()
        assert dlg2.current_step == 0
        assert not dlg2.clean_defaults_notice.isHidden()
        assert dlg2.go_next_step()
        assert dlg2.current_step == 1
        assert set(dlg2.feature_list.selected_features()) == {"core_hooks", "map_switch"}
        assert dlg2.plan is not None and dlg2.plan.action_kind == "rebuild"

        # Building a clean-defaults rebuild displays Compare ROM notice (without duplicate
        # Full Flash warning on Step 3, since Flasher enforces write mode).
        assert dlg2.start_build()
        assert dlg2.wait_for_idle()
        assert dlg2.current_step == 2
        assert not dlg2.post_build_notices_host.isHidden()
        assert any("Compare ROM" in b.text() for b in dlg2._post_build_banners)
        assert not any("Full Flash Write Required" in b.text() for b in dlg2._post_build_banners)

        # Return to Step 2 and deselect core_hooks -> cascades to map_switch -> rollback_to_stock!
        assert dlg2.go_prev_step()
        assert dlg2.current_step == 1
        dlg2.feature_list.set_feature_selected("core_hooks", selected=False)
        assert dlg2.wait_for_idle()
        assert dlg2.feature_list.selected_features() == ()
        assert dlg2.plan is not None and dlg2.plan.action_kind == "rollback_to_stock"
        assert dlg2.build_btn.text() == "Rollback to Stock"
        assert dlg2.start_build()
        assert dlg2.wait_for_idle()
        assert dlg2.build_result is not None
        assert dlg2.build_result.action_kind == "rollback_to_stock"
        assert dlg2.build_result.effective_features == ()
        assert dlg2.save_built_rom_and_close()
        assert dlg2.outcome.action == "saved"
        assert dlg2.outcome.saved_path is not None
        assert dlg2.outcome.saved_path.is_file()
    finally:
        dlg2.cleanup_signals()
        dlg2.close()
        app.processEvents()


def test_legacy_patch_and_unqualified_layout_fail_closed_cards(tmp_path: Path) -> None:
    app = ensure_qt_app()
    reg, _prov = _registry_with_provider()

    for tag, expected_title_sub, expected_detail_sub in (
        (TAG_LEGACY_PATCH, "Patched ROM Cannot Be Rebuilt", "build header"),
        (TAG_UNQUALIFIED, "unqualified_layout_x", "not qualified"),
    ):
        p = tmp_path / f"{tag.decode()}.bin"
        p.write_bytes(make_synth_image(tag))
        dlg = RomBuilderDialog(reg, initial_source_path=p)
        try:
            assert dlg.wait_for_idle()
            assert dlg.current_step == 0
            assert not dlg.unsupported_card.isHidden()
            assert expected_title_sub in dlg.unsupported_title_label.text()
            assert expected_detail_sub in dlg.unsupported_detail_label.text().lower()
            assert not dlg.next_btn.isEnabled()
            assert not dlg.build_btn.isEnabled()
            assert dlg.clean_defaults_notice.isHidden()
        finally:
            dlg.cleanup_signals()
            dlg.close()
    app.processEvents()


def test_tight_layout_unified_budget_fragmentation_and_themes_and_scales(tmp_path: Path) -> None:
    app = ensure_qt_app()
    reg, _prov = _registry_with_provider()
    tight_path = tmp_path / "tight_dual.bin"
    tight_path.write_bytes(make_synth_image(TAG_STOCK_TIGHT))

    dlg = RomBuilderDialog(reg, initial_source_path=tight_path)
    try:
        assert dlg.wait_for_idle()
        # Tight layout renders 2 Flash bars + 2 RAM bars with Unaudited RAM chip
        assert len(dlg.budget_panel.flash_bars) == 2
        assert len(dlg.budget_panel.ram_bars) == 2
        assert "Factory calibration anchor" in dlg.budget_panel.flash_bars[0].toolTip()

        assert not any(
            w.property("ui_id") == "dialog.rom_builder.budget.window.flash_cal_win.cal_chip"
            for w in dlg.findChildren(PillBadge)
        )
        unaudited_chip = next(
            (
                w
                for w in dlg.findChildren(PillBadge)
                if w.property("ui_id")
                == "dialog.rom_builder.budget.window.ram_unaudited.unaudited_chip"
            ),
            None,
        )
        assert unaudited_chip is not None and unaudited_chip.text() == "Unaudited RAM"

        # Advance to Step 2 so features & budgets are visible for rendering checks
        assert dlg.go_next_step()
        assert dlg.current_step == 1

        # Selecting map_switch occupies Lower Cal Window -> Full Flash Write Required banner
        dlg.feature_list.set_feature_selected("map_switch", selected=True)
        assert dlg.wait_for_idle()
        assert not dlg.write_constraints_banner.isHidden()
        assert "Full Flash Write Required" in dlg.write_constraints_banner.text()
        assert "[Full Write]" not in dlg.write_constraints_banner.text()

        # Selecting huge_atomic triggers dedicated Fragmentation Blocked banner & disables build
        dlg.feature_list.set_feature_selected("huge_atomic", selected=True)
        assert dlg.wait_for_idle()
        frag = dlg.budget_panel.flash_section.fragmentation_banner
        assert not frag.isHidden()
        assert "Fragmentation Blocked" in frag.text()
        assert "bra_group_atomic" in frag.text()
        assert "3,072 B" in frag.text()
        assert not dlg.build_btn.isEnabled()

        # Verify rendering in DARK_THEME and DAY_THEME at 1.0x and 1.25x UI scales
        for theme_name, theme_tokens in (("dark", DARK_THEME), ("day", DAY_THEME)):
            for scale in (1.0, 1.25):
                apply_theme(app, theme_name, ui_scale=scale)
                dlg.set_theme(theme_tokens)
                dlg.show()
                app.processEvents()
                pix = dlg.grab()
                assert not pix.isNull()
                assert pix.width() > 400 and pix.height() > 300
    finally:
        apply_theme(app, "dark", ui_scale=1.0)
        dlg.cleanup_signals()
        dlg.close()
        app.processEvents()


def test_monotonic_plan_seq_drops_stale_out_of_order_plan(tmp_path: Path) -> None:
    app = ensure_qt_app()
    reg, prov = _registry_with_provider()
    gate, first_entered, release_first = make_slow_then_fast_plan_gate()
    prov.plan_gate = gate

    src = tmp_path / "roomy_seq.bin"
    src.write_bytes(make_synth_image(TAG_STOCK_ROOMY))
    dlg = RomBuilderDialog(reg, initial_source_path=src)
    try:
        assert dlg.wait_for_idle()
        # Plan 2 (map_switch) blocks inside gate
        dlg.feature_list.set_feature_selected("map_switch", selected=True)
        assert first_entered.wait(timeout=2.0)
        stale_seq = dlg.current_plan_seq

        # Plan 3 (live_tuning added too) runs fast and finishes first
        dlg.feature_list.set_feature_selected("live_tuning", selected=True)
        assert dlg.current_plan_seq > stale_seq
        # Wait until plan 3 arrives while plan 2 is still blocked
        for _ in range(200):
            app.processEvents()
            if dlg.plan is not None and "live_tuning" in dlg.plan.effective_features:
                break
        assert dlg.plan is not None
        assert set(dlg.plan.effective_features) == {"core_hooks", "map_switch", "live_tuning"}

        # Release stale plan 2 -> must be dropped and must NOT overwrite plan 3!
        release_first.set()
        assert dlg.wait_for_idle()
        assert dlg.plan is not None
        assert set(dlg.plan.effective_features) == {"core_hooks", "map_switch", "live_tuning"}
    finally:
        release_first.set()
        dlg.cleanup_signals()
        dlg.close()
        app.processEvents()


def test_superseded_confirmation_and_target_base_picker_interlock(tmp_path: Path) -> None:
    app = ensure_qt_app()
    reg, prov = _registry_with_provider()
    sup_src = tmp_path / "superseded_src.bin"
    sup_src.write_bytes(make_synth_image(TAG_SUPERSEDED))
    bad_base = tmp_path / "wrong_base.bin"
    bad_base.write_bytes(b"\x11" * 512)
    good_base = tmp_path / "good_target_base.bin"
    good_bytes = target_base_image_bytes()
    good_base.write_bytes(good_bytes)

    dlg = RomBuilderDialog(reg, initial_source_path=sup_src)
    try:
        assert dlg.wait_for_idle()
        assert dlg.current_step == 0
        assert not dlg.superseded_card.isHidden()
        assert not dlg.target_base_container.isHidden()
        assert "SBLD01 \u2192 SBLD02" in dlg.superseded_detail_label.text()
        assert "0x0080" in dlg.superseded_detail_label.text()
        assert "discard_source" not in dlg.superseded_detail_label.text()
        assert "clean target stock defaults" in dlg.superseded_detail_label.text().lower()
        assert not dlg.next_btn.isEnabled()
        assert not dlg.build_btn.isEnabled()

        # Wrong target base digest -> blocked with error message
        assert dlg.load_target_base_file(bad_base)
        assert dlg.wait_for_idle()
        assert "mismatch" in dlg.target_base_status_label.text().lower()
        assert not dlg.next_btn.isEnabled()
        assert not dlg.build_btn.isEnabled()

        # Checking confirmation without valid target base -> still blocked
        dlg.superseded_confirm_check.setChecked(True)
        assert dlg.wait_for_idle()
        assert not dlg.next_btn.isEnabled()
        assert not dlg.build_btn.isEnabled()

        # Selecting verified target stock base -> confirmation checked -> Next & Build enabled!
        assert dlg.load_target_base_file(good_base)
        assert dlg.wait_for_idle()
        assert "Verified target base image" in dlg.target_base_status_label.text()
        assert dlg.next_btn.isEnabled()
        assert dlg.build_btn.isEnabled()

        # Unchecking confirmation immediately locks Next & Build again
        dlg.superseded_confirm_check.setChecked(False)
        assert dlg.wait_for_idle()
        assert not dlg.next_btn.isEnabled()
        assert not dlg.build_btn.isEnabled()

        # Re-check -> advance to Step 2 -> build succeeds with discard_source + verified target_base
        dlg.superseded_confirm_check.setChecked(True)
        assert dlg.wait_for_idle()
        assert dlg.go_next_step()
        assert dlg.current_step == 1
        assert dlg.start_build()
        assert dlg.wait_for_idle()
        assert dlg.current_step == 2
        assert dlg.build_result is not None
        assert dlg.build_result.action_kind == "superseded_upgrade"
        assert prov.build_requests[-1].calibration_mode == "discard_source"
        assert prov.build_requests[-1].confirm_superseded is True
        assert prov.build_requests[-1].target_base_image == good_bytes
        # Verify bootloader prefix [0..0x80) preserved from source image
        assert dlg.build_result.rom_bytes[:0x80] == sup_src.read_bytes()[:0x80]
        assert dlg.build_result.sha256 == hashlib.sha256(dlg.build_result.rom_bytes).hexdigest()
    finally:
        dlg.cleanup_signals()
        dlg.close()
        app.processEvents()


def test_build_worker_cooperative_cancellation_and_close_safety(tmp_path: Path) -> None:
    app = ensure_qt_app()
    reg, prov = _registry_with_provider()
    started = threading.Event()
    saw_cancel = threading.Event()

    def _gate(is_cancelled) -> None:
        started.set()
        for _ in range(400):
            if is_cancelled is not None and is_cancelled():
                saw_cancel.set()
                return
            threading.Event().wait(0.005)

    prov.build_gate = _gate
    src = tmp_path / "cancel_src.bin"
    src.write_bytes(make_synth_image(TAG_STOCK_ROOMY))
    active_events: list[bool] = []
    dlg = RomBuilderDialog(
        reg,
        initial_source_path=src,
        on_build_active_changed=active_events.append,
    )
    try:
        assert dlg.wait_for_idle()
        dlg.feature_list.set_feature_selected("core_hooks", selected=True)
        assert dlg.wait_for_idle()
        assert dlg.start_build()
        assert started.wait(timeout=2.0)
        assert dlg.is_building
        assert not dlg.progress_row_widget.isHidden()

        dlg.cancel_active_build()
        assert saw_cancel.wait(timeout=2.0)
        assert dlg.wait_for_idle()
        assert not dlg.is_building
        assert dlg.build_result is None
        assert "cancelled" in dlg.diagnostics_label.text().lower()
        assert active_events[0] is True
        assert active_events[-1] is False
        assert len(active_events) >= 2
    finally:
        dlg.cleanup_signals()
        dlg.close()
        app.processEvents()


def test_overflow_banner_and_close_mid_build_deferred_cleanup(tmp_path: Path) -> None:
    app = ensure_qt_app()
    reg, prov = _registry_with_provider()
    src = tmp_path / "tight_overflow.bin"
    src.write_bytes(make_synth_image(TAG_STOCK_TIGHT))

    # 1. Selecting overflow_pack displays dedicated overflow banner and disables build
    dlg = RomBuilderDialog(reg, initial_source_path=src)
    try:
        assert dlg.wait_for_idle()
        dlg.feature_list.set_feature_selected("overflow_pack", selected=True)
        assert dlg.wait_for_idle()
        over_banner = dlg.budget_panel.flash_section.overflow_banner
        assert not over_banner.isHidden()
        assert "12,288 B" in over_banner.text()
        assert not dlg.build_btn.isEnabled()
    finally:
        dlg.cleanup_signals()
        dlg.close()

    # 2. Closing dialog mid-build triggers cooperative cancel + deferred worker cleanup safely
    started = threading.Event()
    release = threading.Event()

    def _hold_build(is_cancelled) -> None:
        started.set()
        release.wait(timeout=2.0)
        if is_cancelled is not None and is_cancelled():
            return

    prov.build_gate = _hold_build
    dlg2 = RomBuilderDialog(reg, initial_source_path=src)
    try:
        assert dlg2.wait_for_idle()
        dlg2.feature_list.set_feature_selected("core_hooks", selected=True)
        assert dlg2.wait_for_idle()
        assert dlg2.start_build()
        assert started.wait(timeout=2.0)
        # Close dialog while worker thread is still executing -> defers signal deletion cleanly
        dlg2.close()
        assert dlg2.has_deferred_worker_cleanup is True
        release.set()
        assert dlg2.wait_for_idle(timeout_s=3.0)
        app.processEvents()
        assert dlg2.has_deferred_worker_cleanup is False
    finally:
        release.set()
        dlg2.cleanup_signals()
        dlg2.close()
        app.processEvents()


def test_review_loop_regressions_inflight_reset_plan_error_and_transitive_conflicts(
    tmp_path: Path,
) -> None:
    app = ensure_qt_app()
    reg, prov = _registry_with_provider()

    # 1. Switching source ROM to unsupported during an in-flight plan resets _plan_inflight
    gate, first_entered, release_first = make_slow_then_fast_plan_gate()
    prov.plan_gate = gate
    roomy_path = tmp_path / "roomy.bin"
    roomy_path.write_bytes(make_synth_image(TAG_STOCK_ROOMY))
    legacy_path = tmp_path / "legacy.bin"
    legacy_path.write_bytes(make_synth_image(TAG_LEGACY_PATCH))

    dlg = RomBuilderDialog(reg, initial_source_path=roomy_path)
    try:
        assert dlg.wait_for_idle()
        dlg.feature_list.set_feature_selected("map_switch", selected=True)
        assert first_entered.wait(timeout=2.0)
        # Switch to unsupported ROM while plan 2 is still blocked
        assert dlg.load_source_file(legacy_path)
        release_first.set()
        assert dlg.wait_for_idle()
        assert not dlg.is_busy
        assert not dlg.unsupported_card.isHidden()
    finally:
        release_first.set()
        dlg.cleanup_signals()
        dlg.close()

    # 2. Superseded target base does not claim "Verified" before plan finishes, and plan()
    #    error clears stale budgets/hints and marks target base status as error.
    prov.plan_gate = None
    sup_src = tmp_path / "sup_err.bin"
    sup_src.write_bytes(make_synth_image(TAG_SUPERSEDED))
    good_base = tmp_path / "good_base.bin"
    good_base.write_bytes(target_base_image_bytes())
    dlg2 = RomBuilderDialog(reg, initial_source_path=sup_src)
    try:
        assert dlg2.wait_for_idle()
        fail_next = {"on": True}

        def _fail_once(_req) -> None:
            if fail_next["on"]:
                fail_next["on"] = False
                raise RuntimeError("synthetic plan failure")

        prov.plan_gate = _fail_once
        assert dlg2.load_target_base_file(good_base)
        assert "Verifying" in dlg2.target_base_status_label.text()
        assert dlg2.wait_for_idle()
        assert "failed" in dlg2.target_base_status_label.text().lower()
        assert "synthetic plan failure" in dlg2.diagnostics_label.text()
        assert not dlg2.build_btn.isEnabled()
    finally:
        prov.plan_gate = None
        dlg2.cleanup_signals()
        dlg2.close()

    # 3. FeatureListPanel detects transitive conflicts & displays dynamic plan_auto_deps
    from nulz_studio_sdk.rom_builder import RomBuilderFeatureSpec, RomBuilderPlan

    from nulz.qt_ui.rom_builder.feature_list import FeatureListPanel

    panel = FeatureListPanel()
    try:
        specs = (
            RomBuilderFeatureSpec(feature_id="base_a", label="Base A", conflicts_with=("base_b",)),
            RomBuilderFeatureSpec(feature_id="base_b", label="Base B", conflicts_with=("base_a",)),
            RomBuilderFeatureSpec(feature_id="leaf_a", label="Leaf A", requires=("base_a",)),
            RomBuilderFeatureSpec(feature_id="dyn_dep", label="Dynamic Dep"),
        )
        panel.set_features(specs)
        panel.set_feature_selected("base_b", selected=True)
        # leaf_a transitively requires base_a which conflicts with selected base_b!
        leaf_row = panel.row_for_feature("leaf_a")
        assert leaf_row is not None
        assert not leaf_row.conflict_badge.isHidden()
        assert not leaf_row.checkbox.isEnabled()

        # Dynamic plan.auto_enabled_dependencies not in static requires shows checked & disabled
        dyn_plan = RomBuilderPlan(
            provider_id="p",
            valid=True,
            effective_features=("base_b", "dyn_dep"),
            auto_enabled_dependencies=("dyn_dep",),
        )
        panel.apply_plan(dyn_plan)
        dyn_row = panel.row_for_feature("dyn_dep")
        assert dyn_row is not None
        assert dyn_row.checkbox.isChecked()
        assert not dyn_row.checkbox.isEnabled()
        assert not dyn_row.dep_badge.isHidden()
    finally:
        panel.close()
        app.processEvents()


def test_platform_agnostic_helpers_filenames_and_transfer_capability(tmp_path: Path) -> None:
    app = ensure_qt_app()
    from nulz_studio_sdk.rom_builder import RomBuilderCapabilities, RomBuilderResult

    from nulz.qt_ui.rom_builder._dialog_helpers import (
        compute_default_save_path,
        format_non_redundant_flash_hint,
    )

    assert format_non_redundant_flash_hint("Full Write") == ""
    assert format_non_redundant_flash_hint("Full Flash") == ""
    assert format_non_redundant_flash_hint("Full Write Only") == ""
    assert format_non_redundant_flash_hint("Boot Mode") == "Boot Mode"

    src_custom = tmp_path / "SBLD01_custom.bin"
    src_custom.write_bytes(make_synth_image(TAG_PATCHED_BH))
    prov = SyntheticRomBuilderProvider()
    insp = prov.inspect(src_custom.read_bytes())
    assert insp is not None
    raw_res = RomBuilderResult(
        provider_id=prov.provider_id,
        rom_bytes=b"\x01" * 512,
        action_kind="rebuild",
        effective_features=("core_hooks",),
        suggested_filename="",
    )
    out = compute_default_save_path(
        raw_res,
        inspection=insp,
        readback_dir=None,
        source_path=src_custom,
        get_dir=None,
    )
    assert "_rebuild" not in out.name
    assert out.resolve() != src_custom.resolve()
    assert out.name.startswith("SBLD01_custom_")

    # Provider declaring supports_patch_settings_transfer=True suppresses clean-defaults warning
    class _TransferCapableProvider(SyntheticRomBuilderProvider):
        def capabilities(self) -> RomBuilderCapabilities:
            return RomBuilderCapabilities(
                supports_plan=True,
                supports_build=True,
                supports_rebuild=True,
                supports_rollback_to_stock=True,
                supports_superseded_upgrade=True,
                supports_feature_options=True,
                supports_patch_settings_transfer=True,
                supported_match_kinds=(
                    "known_stock",
                    "calibration_variant",
                    "patched",
                    "superseded",
                ),
            )

    t_reg = RomBuilderRegistry((_TransferCapableProvider(),))
    dlg = RomBuilderDialog(t_reg, initial_source_path=src_custom)
    try:
        assert dlg.wait_for_idle()
        assert dlg.clean_defaults_notice.isHidden()
    finally:
        dlg.cleanup_signals()
        dlg.close()
        app.processEvents()


def test_builder_selector_single_and_multi_provider(tmp_path: Path) -> None:
    app = ensure_qt_app()
    src = tmp_path / "roomy_multi.bin"
    src.write_bytes(make_synth_image(TAG_STOCK_ROOMY))

    prov_a = SyntheticRomBuilderProvider()
    prov_a.priority = 50
    reg_single = RomBuilderRegistry((prov_a,))
    dlg_single = RomBuilderDialog(reg_single)
    try:
        assert not dlg_single.builder_combo.isHidden()
        assert dlg_single.builder_combo.count() == 1
        assert dlg_single.builder_combo.currentText() == prov_a.display_name
        assert dlg_single.selected_builder_provider_id() == prov_a.provider_id
    finally:
        dlg_single.cleanup_signals()
        dlg_single.close()

    class _OtherEcuProvider(SyntheticRomBuilderProvider):
        provider_id = "synth.other_ecu_builder"
        display_name = "Other ECU ROM Builder"
        priority = 10

        def inspect(self, image, *, resolution=None, base_definition=None):
            return None

    prov_b = _OtherEcuProvider()
    reg_multi = RomBuilderRegistry((prov_a, prov_b))
    dlg_multi = RomBuilderDialog(reg_multi, initial_source_path=src)
    try:
        assert dlg_multi.builder_combo.count() == 3
        assert "Auto" in dlg_multi.builder_combo.itemText(0)
        assert dlg_multi.selected_builder_provider_id() is None
        assert dlg_multi.wait_for_idle()
        assert dlg_multi.inspection is not None
        assert dlg_multi.inspection.supported
        assert prov_a.display_name in dlg_multi.source_details_table.text()

        # Switching explicitly to non-matching builder re-inspects and fails closed with hint
        assert dlg_multi.select_builder_provider(prov_b.provider_id)
        assert dlg_multi.wait_for_idle()
        assert not dlg_multi.unsupported_card.isHidden()
        assert "Auto" in dlg_multi.unsupported_detail_label.text()

        # Switching back to Auto recovers match via prov_a
        assert dlg_multi.select_builder_provider(None)
        assert dlg_multi.wait_for_idle()
        assert dlg_multi.unsupported_card.isHidden()
        assert dlg_multi.inspection is not None
        assert dlg_multi.inspection.supported
    finally:
        dlg_multi.cleanup_signals()
        dlg_multi.close()
        app.processEvents()


def test_dynamic_step_height_and_screen_clamping(tmp_path: Path) -> None:
    from unittest import mock

    from PySide6.QtCore import QRect

    app = ensure_qt_app()
    reg, _prov = _registry_with_provider()
    roomy = tmp_path / "dyn_roomy.bin"
    roomy.write_bytes(make_synth_image(TAG_STOCK_ROOMY))
    sup = tmp_path / "dyn_sup.bin"
    sup.write_bytes(make_synth_image(TAG_SUPERSEDED))

    desktop_rect = QRect(0, 0, 1920, 1080)
    with mock.patch(
        "nulz.qt_ui.rom_builder._dialog_geometry.resolve_dialog_available_geometry",
        return_value=desktop_rect,
    ):
        dlg = RomBuilderDialog(reg)
        try:
            dlg.show()
            app.processEvents()
            h_empty = dlg.height()
            assert 420 <= h_empty <= 470

            assert dlg.load_source_file(roomy)
            assert dlg.wait_for_idle()
            app.processEvents()
            h_stock = dlg.height()
            assert h_empty <= h_stock < 620

            assert dlg.go_next_step()
            app.processEvents()
            h_features = dlg.height()
            assert h_features >= 700
            assert h_features > h_stock

            dlg.feature_list.set_feature_selected("core_hooks", selected=True)
            assert dlg.wait_for_idle()
            assert dlg.start_build()
            assert dlg.wait_for_idle()
            app.processEvents()
            h_output = dlg.height()
            assert 420 <= h_output < h_features
        finally:
            dlg.cleanup_signals()
            dlg.close()

        dlg_sup = RomBuilderDialog(reg, initial_source_path=sup)
        try:
            dlg_sup.show()
            assert dlg_sup.wait_for_idle()
            app.processEvents()
            assert dlg_sup.height() > h_stock
        finally:
            dlg_sup.cleanup_signals()
            dlg_sup.close()

    # Tiny screen clamps Step 2 strictly within availableGeometry
    tiny_rect = QRect(0, 0, 800, 600)
    with mock.patch(
        "nulz.qt_ui.rom_builder._dialog_geometry.resolve_dialog_available_geometry",
        return_value=tiny_rect,
    ):
        dlg_tiny = RomBuilderDialog(reg, initial_source_path=roomy)
        try:
            dlg_tiny.show()
            assert dlg_tiny.wait_for_idle()
            assert dlg_tiny.go_next_step()
            app.processEvents()
            assert dlg_tiny.width() <= 800
            assert dlg_tiny.height() <= 600
        finally:
            dlg_tiny.cleanup_signals()
            dlg_tiny.close()
            app.processEvents()


def test_worker_active_sync_and_retry_cancel_event_safety(tmp_path: Path) -> None:
    app = ensure_qt_app()
    prov = SyntheticRomBuilderProvider()
    plan_entered = threading.Event()
    release_plan = threading.Event()

    def _hold_plan(_req: RomBuilderRequest) -> None:
        plan_entered.set()
        release_plan.wait(timeout=3.0)

    prov.plan_gate = _hold_plan
    reg = RomBuilderRegistry()
    reg.register(prov)
    roomy = tmp_path / "roomy_sync.bin"
    roomy.write_bytes(make_synth_image(TAG_STOCK_ROOMY))

    active_events: list[bool] = []
    dlg = RomBuilderDialog(
        reg,
        initial_source_path=roomy,
        on_build_active_changed=active_events.append,
    )
    try:
        deadline = time.monotonic() + 3.0
        while not plan_entered.is_set() and time.monotonic() < deadline:
            app.processEvents()
            time.sleep(0.005)
        assert plan_entered.is_set()
        app.processEvents()
        # While plan thread is running, active state must remain True (never dropped to False).
        assert dlg._worker.has_running_workers is True
        assert active_events and active_events[-1] is True

        release_plan.set()
        assert dlg.wait_for_idle()
        app.processEvents()
        assert dlg._worker.has_running_workers is False
        assert active_events[-1] is False
    finally:
        release_plan.set()
        dlg.cleanup_signals()
        dlg.close()
        app.processEvents()

    # _end_op with a stale cancel_ev must not clobber a newer build's _building / cancel_event.
    worker = RomBuilderWorker()
    try:
        started1, _seq1, ev1 = worker._try_begin_op("build")
        started2, _seq2, ev2 = worker._try_begin_op("build")
        assert started1 and started2 and ev1 is not None and ev2 is not None and ev1 is not ev2
        worker._end_op(worker.signals, cancel_ev=ev1)
        assert worker.is_building is True
        assert worker._build_cancel_event is ev2
        worker._end_op(worker.signals, cancel_ev=ev2)
        assert worker.is_building is False
        assert worker._build_cancel_event is None
        worker._release_thread(worker.signals)
        worker._release_thread(worker.signals)
    finally:
        worker.cleanup()
        app.processEvents()


def test_feature_list_plan_auto_deps_options_and_transitive_conflicts() -> None:
    ensure_qt_app()
    specs = (
        RomBuilderFeatureSpec(
            feature_id="dep_base",
            label="Dep Base",
            options=(
                RomBuilderFeatureOptionSpec(
                    option_id="scale",
                    label="Scale",
                    kind="float",
                    default=0.0005,
                    step=0.0001,
                ),
            ),
        ),
        RomBuilderFeatureSpec(
            feature_id="feat_a",
            label="Feature A",
            requires=("dep_base",),
            default_selected=True,
        ),
        RomBuilderFeatureSpec(
            feature_id="feat_c",
            label="Feature C",
            conflicts_with=("dep_base",),
            default_selected=True,
        ),
        RomBuilderFeatureSpec(
            feature_id="plan_dep",
            label="Plan Auto Dep",
            options=(
                RomBuilderFeatureOptionSpec(
                    option_id="mode",
                    label="Mode",
                    kind="int",
                    default=5_000_000,
                ),
            ),
        ),
        RomBuilderFeatureSpec(
            feature_id="conflicts_plan_dep",
            label="Conflicts Plan Dep",
            conflicts_with=("plan_dep",),
        ),
    )
    panel = FeatureListPanel()
    panel.set_features(specs, preselect_installed=False, supports_options=True)
    # Transitive conflict during set_features: feat_a requires dep_base -> feat_c is skipped.
    assert "feat_a" in panel.selected_features()
    assert "dep_base" in panel.selected_features()
    assert "feat_c" not in panel.selected_features()

    # Plan auto-enabled dependency exposes options and blocks conflicting features.
    plan = RomBuilderPlan(
        provider_id="synth.test",
        valid=True,
        effective_features=("feat_a", "dep_base", "plan_dep"),
        auto_enabled_dependencies=("plan_dep",),
    )
    panel.apply_plan(plan)
    assert "plan_dep" not in panel.selected_features()
    assert panel.set_option_value("plan_dep", "mode", 6_500_000) is True
    opts = panel.feature_options()
    assert opts["plan_dep"]["mode"] == 6_500_000
    assert abs(float(opts["dep_base"]["scale"]) - 0.0005) < 1e-9

    conflict_row = panel.row_for_feature("conflicts_plan_dep")
    assert conflict_row is not None
    assert not conflict_row.checkbox.isEnabled()
    assert not conflict_row.conflict_badge.isHidden()

    # Numeric editor handles int32 range and sub-0.001 float precision without clipping/rounding.
    opt_panel = FeatureOptionsPanel(
        "num_test",
        (
            RomBuilderFeatureOptionSpec(
                option_id="big_int", label="Big Int", kind="int", default=5_000_000
            ),
            RomBuilderFeatureOptionSpec(
                option_id="tiny_float",
                label="Tiny Float",
                kind="float",
                default=0.0005,
                step=0.0001,
            ),
        ),
    )
    vals = opt_panel.values()
    assert vals["big_int"] == 5_000_000
    assert abs(float(vals["tiny_float"]) - 0.0005) < 1e-9


def test_target_base_non_superseded_step2_hint_exact_code_and_ram_pool(tmp_path: Path) -> None:
    app = ensure_qt_app()

    # Non-pool RAM label containing substring "pool" must not trigger dynamic RAM pool rendering.
    spool_span = MemoryAllocationSpan(
        window_id="ram_main",
        start=0xFFFF8000,
        end=0xFFFF8040,
        feature_id="boost",
        label="Spool Control",
        kind="state",
    )
    real_pool = MemoryAllocationSpan(
        window_id="ram_main",
        start=0xFFFF8040,
        end=0xFFFF8240,
        feature_id="live",
        label="Live Tuning",
        kind="ram_pool",
    )
    assert is_dynamic_ram_pool_span(spool_span, "ram") is False
    assert is_dynamic_ram_pool_span(real_pool, "ram") is True

    # Unrelated codes containing "base"/"target" must not be treated as target-base errors.
    unrelated_plan = RomBuilderPlan(
        provider_id="synth.test",
        valid=False,
        diagnostics=(
            RomBuilderDiagnostic(
                code="invalid_database_version",
                message="Unsupported metadata database version.",
                severity="error",
            ),
        ),
    )
    assert has_target_base_plan_error(unrelated_plan) is False
    exact_tb_plan = RomBuilderPlan(
        provider_id="synth.test",
        valid=False,
        diagnostics=(
            RomBuilderDiagnostic(
                code="invalid_target_base_image",
                message="Bad base image.",
                severity="error",
            ),
        ),
    )
    assert has_target_base_plan_error(exact_tb_plan) is True

    # Non-superseded image with requires_target_base_image stays clean_defaults
    # and a plan requiring target base on Step 2 hints to return to Step 1.
    class _PlanBaseProvider(SyntheticRomBuilderProvider):
        provider_id = "synth.plan_base"
        display_name = "Plan Target Base Provider"

        def __init__(self) -> None:
            super().__init__()
            self.require_base_on_feature = True

        def inspect(
            self,
            image: bytes,
            /,
            *,
            resolution: Any = None,
            base_definition: Any = None,
        ) -> RomBuilderInspection | None:
            insp = super().inspect(image, resolution=resolution, base_definition=base_definition)
            if insp is None:
                return None
            return RomBuilderInspection(
                provider_id=self.provider_id,
                supported=insp.supported,
                resolution=insp.resolution,
                source_sha256=insp.source_sha256,
                image_size=insp.image_size,
                rom_id=insp.rom_id,
                code_layout_id=insp.code_layout_id,
                checksum_layout_id=insp.checksum_layout_id,
                features=insp.features,
                flash_windows=insp.flash_windows,
                ram_windows=insp.ram_windows,
                requires_target_base_image=False,
            )

        def plan(
            self,
            image: bytes,
            request: RomBuilderRequest,
            /,
            *,
            resolution: Any = None,
            base_definition: Any = None,
        ) -> RomBuilderPlan:
            base_plan = super().plan(
                image, request, resolution=resolution, base_definition=base_definition
            )
            if (
                self.require_base_on_feature
                and "map_switch" in request.selected_features
                and request.target_base_image is None
            ):
                return RomBuilderPlan(
                    provider_id=self.provider_id,
                    valid=False,
                    action_kind=base_plan.action_kind,
                    effective_features=base_plan.effective_features,
                    added_features=base_plan.added_features,
                    removed_features=base_plan.removed_features,
                    kept_features=base_plan.kept_features,
                    auto_enabled_dependencies=base_plan.auto_enabled_dependencies,
                    flash_budget=base_plan.flash_budget,
                    ram_budget=base_plan.ram_budget,
                    write_constraints=base_plan.write_constraints,
                    calibration_mode=request.calibration_mode,
                    requires_target_base_image=True,
                    diagnostics=(
                        RomBuilderDiagnostic(
                            code="target_base_required",
                            message="Feature requires a verified base image.",
                            severity="warning",
                        ),
                    ),
                )
            return base_plan

    prov = _PlanBaseProvider()
    reg = RomBuilderRegistry()
    reg.register(prov)
    roomy = tmp_path / "roomy_plan_base.bin"
    roomy.write_bytes(make_synth_image(TAG_STOCK_ROOMY))

    dlg = RomBuilderDialog(reg, initial_source_path=roomy)
    try:
        assert dlg.wait_for_idle()
        assert dlg.go_next_step()
        assert dlg.current_step == 1
        dlg.feature_list.set_feature_selected("map_switch", selected=True)
        assert dlg.wait_for_idle()
        assert dlg.inspection is not None and dlg.plan is not None
        assert is_superseded_inspection(dlg.inspection, dlg.plan) is False
        assert requires_target_base_image(dlg.inspection, dlg.plan) is True
        assert prov.plan_requests[-1].calibration_mode == "clean_defaults"
        assert not dlg.build_btn.isEnabled()
        assert not dlg.diagnostics_label.isHidden()
        assert "Step 1" in dlg.diagnostics_label.body_label.text()
        assert dlg.go_prev_step()
        assert not dlg.superseded_card.isHidden()
        assert not dlg.target_base_container.isHidden()
        assert dlg.superseded_confirm_check.isHidden()
        assert not dlg.next_btn.isEnabled()
    finally:
        dlg.cleanup_signals()
        dlg.close()
        app.processEvents()


def test_save_path_dedup_and_existing_file_overwrite_guard(tmp_path: Path) -> None:
    app = ensure_qt_app()
    prov = SyntheticRomBuilderProvider()
    reg = RomBuilderRegistry()
    reg.register(prov)
    # Source filename deliberately matches result.suggested_filename ("SBLD01_custom.bin").
    src_same_name = tmp_path / "SBLD01_custom.bin"
    src_same_name.write_bytes(make_synth_image(TAG_STOCK_ROOMY))
    built_res = RomBuilderResult(
        provider_id=prov.provider_id,
        rom_bytes=make_synth_image(TAG_STOCK_ROOMY, fill=0xBB),
        action_kind="build",
        effective_features=("core_hooks",),
        suggested_filename="SBLD01_custom.bin",
    )
    dedup_path = compute_default_save_path(
        built_res,
        inspection=None,
        readback_dir=None,
        source_path=src_same_name,
        get_dir=None,
    )
    assert dedup_path.resolve() != src_same_name.resolve()
    assert dedup_path.name.startswith("SBLD01_custom_")

    existing_out = tmp_path / "already_exists.bin"
    existing_out.write_bytes(b"ORIG")

    class _BrowseExistingDialogs(QtDialogService):
        def save_file(
            self,
            parent: Any,
            caption: str,
            start_dir: str = "",
            name_filter: str = "",
        ) -> tuple[str, str]:
            del parent, caption, start_dir
            return (str(existing_out), name_filter)

    dlg = RomBuilderDialog(
        reg,
        initial_source_path=src_same_name,
        dialogs=_BrowseExistingDialogs(native=False),
    )
    try:
        assert dlg.wait_for_idle()
        assert dlg.go_next_step()
        dlg.feature_list.set_feature_selected("core_hooks", selected=True)
        assert dlg.wait_for_idle()
        assert dlg.start_build()
        assert dlg.wait_for_idle()
        assert dlg.build_result is not None

        # Existing file entered without Browse prompts overwrite confirmation; No cancels save.
        dlg.save_path_edit.setText(str(existing_out))
        with mock.patch.object(
            QMessageBox, "question", return_value=QMessageBox.StandardButton.No
        ) as q_mock:
            assert dlg.save_built_rom_and_close() is False
            q_mock.assert_called_once()
        assert existing_out.read_bytes() == b"ORIG"

        # Path explicitly confirmed via browse_save_path() does not double-prompt overwrite.
        dlg.browse_save_path()
        with mock.patch.object(QMessageBox, "question") as q_mock2:
            assert dlg.save_built_rom_and_close() is True
            q_mock2.assert_not_called()
        assert existing_out.read_bytes() == dlg.build_result.rom_bytes
    finally:
        dlg.cleanup_signals()
        dlg.close()
        app.processEvents()
