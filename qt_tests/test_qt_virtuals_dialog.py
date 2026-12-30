"""Offscreen PySide6 regression tests for VirtualsDialog edit-aware validation and save."""

from __future__ import annotations

import tempfile
import unittest
from dataclasses import replace
from pathlib import Path

from nulz import presets
from nulz import replay as dashboard_replay
from nulz.channels import ChannelCatalog, ChannelSpec
from nulz.qt_ui.dialogs import VirtualsDialog
from nulz.qt_ui.shell import DashboardMainWindow
from nulz.virtuals import MAX_VIRTUAL_PARAMS, VirtualParam
from nulz.workspace import Workspace
from qt_tests._qt_workbench_helpers import ensure_qt_app, make_plan


def _write_minimal_replay_csv(path: Path) -> Path:
    """Write a CSV replay lacking Demo-only channels (target_afr, baro_kpa, wheel_speed_*)."""
    lines = [
        "time_s,engine_rpm,vehicle_speed_kmh,afr,stft_pct,ltft_pct,manifold_kpa",
        "0.0,1500,30.0,14.7,1.0,0.5,65.0",
        "0.5,2500,55.0,14.2,1.5,0.5,85.0",
        "1.0,3500,80.0,13.4,2.0,0.5,110.0",
    ]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


def _subset_catalog() -> ChannelCatalog:
    return ChannelCatalog(
        (
            ChannelSpec("engine_rpm", "Engine RPM", "Engine", "rpm", 0),
            ChannelSpec("vehicle_speed_kmh", "Vehicle Speed", "Chassis", "km/h", 1),
            ChannelSpec("afr", "AFR", "Fuel", "AFR", 2),
            ChannelSpec("stft_pct", "Short-Term Fuel Trim", "Fuel", "%", 2),
            ChannelSpec("ltft_pct", "Long-Term Fuel Trim", "Fuel", "%", 2),
            ChannelSpec("manifold_kpa", "Manifold Pressure", "Engine", "kPa", 1),
        )
    )


class QtVirtualsDialogRegressionTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.app = ensure_qt_app()

    def test_save_new_and_chained_virtuals_on_replay_catalog_with_demo_virtuals(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            csv_path = _write_minimal_replay_csv(root / "replay.csv")
            win = DashboardMainWindow(make_plan(root / "settings.json", demo=False))
            try:
                timeline = dashboard_replay.load_timeline(
                    csv_path,
                    catalog=win.controller.base_catalog(include_replay=False),
                )
                win.controller.open_replay(timeline)
                base_catalog = win.controller.base_catalog()
                self.assertNotIn("target_afr", base_catalog)
                self.assertNotIn("baro_kpa", base_catalog)
                self.assertEqual(len(win.workspace.virtuals), len(presets.default_virtuals()))

                vdlg = VirtualsDialog(
                    controller=win.controller,
                    base_catalog=base_catalog,
                    virtuals=win.workspace.virtuals,
                    parent=win,
                )
                try:
                    # Untouched pre-existing Demo virtual missing target_afr shows warn, not error.
                    lambda_err_idx = next(
                        i for i, vp in enumerate(vdlg._params) if vp.id == "vp-lambda-error"
                    )
                    vdlg.list_widget.setCurrentRow(lambda_err_idx)
                    self.assertEqual(vdlg.validation_label.property("role"), "warn")
                    self.assertIn("Unavailable in current source", vdlg.validation_label.text())
                    self.assertIn("target_afr", vdlg.validation_label.text())
                    self.assertIn("Preserved on save", vdlg.preview_label.text())

                    # Add a new virtual with invalid syntax -> blocks save and stays open.
                    vdlg._add_param()
                    vdlg.name_edit.setText("Power Index")
                    vdlg.alias_edit.setText("pwr_idx")
                    vdlg.unit_edit.setText("idx")
                    vdlg.formula_edit.setPlainText("missing_channel + (")
                    self.assertEqual(vdlg.validation_label.property("role"), "error")
                    self.assertTrue(vdlg.validation_label.text().startswith("Error:"))
                    vdlg._on_save()
                    self.assertIsNone(vdlg.result_virtuals)

                    # Replace with valid formula referencing replay channels -> saves cleanly.
                    vdlg.formula_edit.setPlainText("abs(rpm - vss * 10)")
                    self.assertEqual(vdlg.validation_label.property("role"), "ok")
                    self.assertTrue(vdlg.validation_label.text().startswith("Valid formula"))
                    vdlg._on_save()
                    self.assertIsNotNone(vdlg.result_virtuals)
                    assert vdlg.result_virtuals is not None
                    self.assertEqual(len(vdlg.result_virtuals), len(presets.default_virtuals()) + 1)
                    self.assertTrue(any(vp.key == "fx:pwr_idx" for vp in vdlg.result_virtuals))
                finally:
                    vdlg.close()
                    vdlg.deleteLater()

                # Chained virtuals, cycle detection, and delete-all save on the same replay.
                chain_dlg = VirtualsDialog(
                    controller=win.controller,
                    base_catalog=base_catalog,
                    virtuals=win.workspace.virtuals,
                    parent=win,
                )
                try:
                    chain_dlg._add_param()
                    chain_dlg.name_edit.setText("Chain A")
                    chain_dlg.alias_edit.setText("chain_a")
                    chain_dlg.formula_edit.setPlainText("rpm / 1000")
                    chain_a_idx = chain_dlg._current_index

                    chain_dlg._add_param()
                    chain_dlg.name_edit.setText("Chain B")
                    chain_dlg.alias_edit.setText("chain_b")
                    chain_dlg.formula_edit.setPlainText("chain_a * 2")
                    self.assertEqual(chain_dlg.validation_label.property("role"), "ok")

                    chain_dlg.list_widget.setCurrentRow(chain_a_idx)
                    chain_dlg.formula_edit.setPlainText("chain_b + 1")
                    self.assertEqual(chain_dlg.validation_label.property("role"), "error")
                    self.assertIn("circular", chain_dlg.validation_label.text().lower())
                    chain_dlg._on_save()
                    self.assertIsNone(chain_dlg.result_virtuals)

                    chain_dlg.formula_edit.setPlainText("rpm / 1000")
                    self.assertEqual(chain_dlg.validation_label.property("role"), "ok")
                    chain_dlg._on_save()
                    self.assertIsNotNone(chain_dlg.result_virtuals)
                    assert chain_dlg.result_virtuals is not None
                    self.assertEqual(
                        len(chain_dlg.result_virtuals), len(presets.default_virtuals()) + 2
                    )
                finally:
                    chain_dlg.close()
                    chain_dlg.deleteLater()

                # Deleting all virtuals resets validation role to muted and saves empty tuple.
                clear_dlg = VirtualsDialog(
                    controller=win.controller,
                    base_catalog=base_catalog,
                    virtuals=win.workspace.virtuals,
                    parent=win,
                )
                try:
                    while clear_dlg._params:
                        clear_dlg._delete_param()
                    self.assertEqual(clear_dlg.validation_label.property("role"), "muted")
                    clear_dlg._on_save()
                    self.assertEqual(clear_dlg.result_virtuals, ())
                finally:
                    clear_dlg.close()
                    clear_dlg.deleteLater()
            finally:
                win.shutdown()
                win.deleteLater()
                self.app.processEvents()

    def test_edited_duplicated_corrupt_and_broken_dependent_virtuals_still_block_save(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            win = DashboardMainWindow(make_plan(Path(td) / "settings.json", demo=False))
            try:
                base_catalog = _subset_catalog()

                # Editing formula of an unavailable pre-existing virtual blocks save.
                vdlg = VirtualsDialog(
                    controller=win.controller,
                    base_catalog=base_catalog,
                    virtuals=presets.default_virtuals(),
                    parent=win,
                )
                try:
                    lambda_err_idx = next(
                        i for i, vp in enumerate(vdlg._params) if vp.id == "vp-lambda-error"
                    )
                    vdlg.list_widget.setCurrentRow(lambda_err_idx)
                    self.assertEqual(vdlg.validation_label.property("role"), "warn")

                    vdlg.formula_edit.setPlainText("afr - target_afr + 1")
                    self.assertEqual(vdlg.validation_label.property("role"), "error")
                    self.assertTrue(vdlg.validation_label.text().startswith("Error:"))

                    # Even when another valid row is selected, Save jumps back and blocks.
                    vdlg.list_widget.setCurrentRow(0)
                    self.assertEqual(vdlg.validation_label.property("role"), "ok")
                    vdlg._on_save()
                    self.assertIsNone(vdlg.result_virtuals)
                    self.assertEqual(vdlg._current_index, lambda_err_idx)
                    self.assertEqual(vdlg.validation_label.property("role"), "error")
                finally:
                    vdlg.close()
                    vdlg.deleteLater()

                # Duplicating an unavailable pre-existing virtual blocks save.
                dup_dlg = VirtualsDialog(
                    controller=win.controller,
                    base_catalog=base_catalog,
                    virtuals=presets.default_virtuals(),
                    parent=win,
                )
                try:
                    lambda_err_idx = next(
                        i for i, vp in enumerate(dup_dlg._params) if vp.id == "vp-lambda-error"
                    )
                    dup_dlg.list_widget.setCurrentRow(lambda_err_idx)
                    dup_dlg._duplicate_param()
                    self.assertEqual(dup_dlg.validation_label.property("role"), "error")
                    dup_dlg._on_save()
                    self.assertIsNone(dup_dlg.result_virtuals)
                finally:
                    dup_dlg.close()
                    dup_dlg.deleteLater()

                # Untouched pre-existing syntax error still blocks save.
                corrupt_dlg = VirtualsDialog(
                    controller=win.controller,
                    base_catalog=base_catalog,
                    virtuals=(
                        VirtualParam("vp-ok", "RPM k", "rpm / 1000", alias="rpm_k"),
                        VirtualParam("vp-bad", "Corrupt", "rpm + (", alias="corrupt"),
                    ),
                    parent=win,
                )
                try:
                    corrupt_dlg._on_save()
                    self.assertIsNone(corrupt_dlg.result_virtuals)
                    self.assertEqual(corrupt_dlg._current_index, 1)
                    self.assertEqual(corrupt_dlg.validation_label.property("role"), "error")
                finally:
                    corrupt_dlg.close()
                    corrupt_dlg.deleteLater()

                # Deleting a virtual referenced by an untouched dependent blocks save.
                dep_dlg = VirtualsDialog(
                    controller=win.controller,
                    base_catalog=base_catalog,
                    virtuals=(
                        VirtualParam("vp-a", "A", "rpm / 1000", alias="a"),
                        VirtualParam("vp-b", "B", "a * 2", alias="b"),
                    ),
                    parent=win,
                )
                try:
                    dep_dlg.list_widget.setCurrentRow(0)
                    dep_dlg._delete_param()
                    self.assertEqual(dep_dlg.validation_label.property("role"), "error")
                    dep_dlg._on_save()
                    self.assertIsNone(dep_dlg.result_virtuals)
                    self.assertEqual(dep_dlg._current_index, 0)
                finally:
                    dep_dlg.close()
                    dep_dlg.deleteLater()
            finally:
                win.shutdown()
                win.deleteLater()
                self.app.processEvents()

    def test_duplicate_key_name_limits_long_alias_duplication_and_workspace_roundtrip(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            win = DashboardMainWindow(make_plan(Path(td) / "settings.json", demo=False))
            try:
                base_catalog = _subset_catalog()
                long_name = "L" * 64
                long_alias = "a" * 28
                initial = (
                    VirtualParam("vp-long", long_name, "rpm / 1000", alias=long_alias),
                    VirtualParam("vp-miss", "Unavailable", "target_afr + 1", alias="unavail"),
                )
                dlg = VirtualsDialog(
                    controller=win.controller,
                    base_catalog=base_catalog,
                    virtuals=initial,
                    parent=win,
                )
                try:
                    self.assertEqual(dlg.name_edit.maxLength(), 64)
                    self.assertEqual(dlg.unit_edit.maxLength(), 16)
                    self.assertEqual(dlg.desc_edit.maxLength(), 256)

                    # Repeated duplication on max-length name/alias generates unique keys/names.
                    dlg.list_widget.setCurrentRow(0)
                    dlg._duplicate_param()
                    dlg.list_widget.setCurrentRow(0)
                    dlg._duplicate_param()
                    self.assertEqual(len(dlg._params), 4)
                    self.assertEqual(len({p.key for p in dlg._params}), 4)
                    self.assertEqual(len({p.name for p in dlg._params}), 4)

                    # Manual alias collision blocks save and stays focused on the edited row.
                    dlg.list_widget.setCurrentRow(3)
                    dlg.alias_edit.setText(long_alias)
                    self.assertEqual(dlg.validation_label.property("role"), "error")
                    self.assertIn("Duplicate virtual key", dlg.validation_label.text())
                    dlg._on_save()
                    self.assertIsNone(dlg.result_virtuals)
                    self.assertEqual(dlg._current_index, 3)

                    # Restore unique alias, then collide name -> blocks save.
                    dlg.alias_edit.setText("unique_copy_alias")
                    dlg.name_edit.setText(long_name)
                    self.assertEqual(dlg.validation_label.property("role"), "error")
                    self.assertIn("Duplicate virtual parameter name", dlg.validation_label.text())
                    dlg._on_save()
                    self.assertIsNone(dlg.result_virtuals)

                    # Fix name -> saves and round-trips through Workspace.from_dict(ws.to_dict()).
                    dlg.name_edit.setText("Unique Copy Name")
                    self.assertEqual(dlg.validation_label.property("role"), "ok")
                    dlg._on_save()
                    self.assertIsNotNone(dlg.result_virtuals)
                    assert dlg.result_virtuals is not None
                    updated_ws = replace(win.workspace, virtuals=dlg.result_virtuals)
                    reloaded_ws = Workspace.from_dict(updated_ws.to_dict())
                    self.assertEqual(reloaded_ws.virtuals, dlg.result_virtuals)
                finally:
                    dlg.close()
                    dlg.deleteLater()

                # Reaching MAX_VIRTUAL_PARAMS disables Add/Duplicate buttons cleanly.
                full_set = tuple(
                    VirtualParam(f"vp-{i}", f"Virtual {i}", "rpm", alias=f"v_{i}")
                    for i in range(MAX_VIRTUAL_PARAMS)
                )
                cap_dlg = VirtualsDialog(
                    controller=win.controller,
                    base_catalog=base_catalog,
                    virtuals=full_set,
                    parent=win,
                )
                try:
                    self.assertFalse(cap_dlg.add_btn.isEnabled())
                    self.assertFalse(cap_dlg.dup_btn.isEnabled())
                    cap_dlg._add_param()
                    self.assertEqual(len(cap_dlg._params), MAX_VIRTUAL_PARAMS)
                    cap_dlg._delete_param()
                    self.assertTrue(cap_dlg.add_btn.isEnabled())
                    self.assertTrue(cap_dlg.dup_btn.isEnabled())
                finally:
                    cap_dlg.close()
                    cap_dlg.deleteLater()
            finally:
                win.shutdown()
                win.deleteLater()
                self.app.processEvents()


if __name__ == "__main__":
    unittest.main()
