"""Offscreen PySide6 tests for ROM overlay metadata, feature-aware compare UI, and gating."""

from __future__ import annotations

import json
import struct
from typing import TYPE_CHECKING, Any

import pytest
from nulz_studio_sdk import (
    LiveTuningTableMeta,
    OverlayTableSpec,
    RomDefinitionOverlay,
    RomFeatureInfo,
    RomImageResolution,
    RomLiveTuningMeta,
)
from PySide6.QtCore import Qt
from PySide6.QtWidgets import QMenu

from nulz import cli
from nulz.qt_ui.rom import install_rom_plugin
from nulz.qt_ui.rom.card_params_compare import resolve_param_compare_info
from nulz.qt_ui.rom.compare_ui import (
    COMPARE_FALLBACK_SYMBOL,
    format_feature_compare_summary,
    format_feature_compare_tooltip,
)
from nulz.qt_ui.rom.dialogs import RomDiffSummaryDialog, RomInfoDialog
from nulz.qt_ui.rom.dialogs_diff import DIFF_TAG_ROLE
from nulz.qt_ui.rom.tree_dock import CMP_TAG_ROLE
from nulz.qt_ui.rom.tree_widgets import _append_compare_copy_action
from nulz.qt_ui.rom.widgets import Rom2DWidgetCard, Rom3DWidgetCard, RomParamsWidgetCard
from nulz.qt_ui.shell import DashboardMainWindow
from nulz.qt_ui.theme import DARK_THEME, theme_tokens
from nulz.rom.live_tuning import LiveSyncState, LiveTuningStatus
from nulz.rom.ops import FeatureCompareSummary
from qt_tests._qt_rom_helpers import ensure_qapp, render_to_image

if TYPE_CHECKING:
    from pathlib import Path

_ROM_SIZE = 512
_MAGIC_ADDR = 0x1E0
_MAGIC_PATCH_A = b"QPA1"
_MAGIC_PATCH_B = b"QPB1"


@pytest.fixture(scope="module")
def qt_app():
    return ensure_qapp(["pytest-qt-rom-overlays"])


def _write_qt_overlay_fixture(tmp_path: Path) -> dict[str, Path]:
    pack_doc = {
        "schema_version": 1,
        "roms": [
            {
                "rom_id": {
                    "xmlid": "QT_SYNTH_A",
                    "internal_id_address": 0,
                    "internal_id_string": "QSYN01",
                    "file_size": _ROM_SIZE,
                    "endian": "big",
                },
                "tables": [
                    {
                        "id": "main_timing",
                        "type": "3D",
                        "name": "Main Timing",
                        "category": "Ignition",
                        "description": "Stock ignition map",
                        "address": 0x0020,
                        "storage_type": "uint8",
                        "endian": "big",
                        "size_x": 2,
                        "size_y": 2,
                        "scaling": {
                            "name": "deg",
                            "units": "deg",
                            "expression": "x",
                            "to_raw": "x",
                            "format": "0",
                        },
                        "x_axis": {
                            "kind": "rom",
                            "name": "Load",
                            "address": 0x0030,
                            "storage_type": "uint8",
                            "endian": "big",
                            "length": 2,
                            "scaling": {
                                "name": "pct",
                                "units": "%",
                                "expression": "x",
                                "to_raw": "x",
                                "format": "0",
                            },
                        },
                        "y_axis": {
                            "kind": "rom",
                            "name": "RPM",
                            "address": 0x0034,
                            "storage_type": "uint16",
                            "endian": "big",
                            "length": 2,
                            "scaling": {
                                "name": "rpm",
                                "units": "RPM",
                                "expression": "x",
                                "to_raw": "x",
                                "format": "0",
                            },
                        },
                    },
                    {
                        "id": "target_curve",
                        "type": "2D",
                        "name": "Target Curve",
                        "category": "Fuel",
                        "description": "Stock 2D curve",
                        "address": 0x0050,
                        "storage_type": "uint8",
                        "endian": "big",
                        "size_x": 3,
                        "size_y": 1,
                        "scaling": {
                            "name": "deg",
                            "units": "deg",
                            "expression": "x",
                            "to_raw": "x",
                            "format": "0",
                        },
                        "x_axis": {
                            "kind": "rom",
                            "name": "RPM",
                            "address": 0x0058,
                            "storage_type": "uint16",
                            "endian": "big",
                            "length": 3,
                            "scaling": {
                                "name": "rpm",
                                "units": "RPM",
                                "expression": "x",
                                "to_raw": "x",
                                "format": "0",
                            },
                        },
                    },
                    {
                        "id": "rev_limit",
                        "type": "1D",
                        "name": "Rev Limit",
                        "category": "Limiters",
                        "description": "Fuel cut RPM",
                        "address": 0x0040,
                        "storage_type": "uint16",
                        "endian": "big",
                        "size_x": 1,
                        "size_y": 1,
                        "scaling": {
                            "name": "rpm",
                            "units": "RPM",
                            "expression": "x",
                            "to_raw": "x",
                            "format": "0",
                        },
                    },
                ],
            }
        ],
    }
    pack_path = tmp_path / "qt_synth.romdef.json"
    pack_path.write_text(json.dumps(pack_doc, indent=2), encoding="utf-8")

    def _base_buf(
        *,
        timing: tuple[int, int, int, int] = (10, 12, 14, 16),
        curve: tuple[int, int, int] = (20, 25, 30),
        rev: int = 7000,
    ) -> bytearray:
        buf = bytearray(b"\xff" * _ROM_SIZE)
        buf[0:6] = b"QSYN01"
        buf[0x20:0x24] = bytes(timing)
        buf[0x30:0x32] = bytes((20, 80))
        struct.pack_into(">2H", buf, 0x34, 2000, 6000)
        struct.pack_into(">H", buf, 0x40, rev)
        buf[0x50:0x53] = bytes(curve)
        struct.pack_into(">3H", buf, 0x58, 1500, 3500, 6000)
        return buf

    stock_a = tmp_path / "stock_a.bin"
    stock_a.write_bytes(bytes(_base_buf()))

    stock_b = tmp_path / "stock_b.bin"
    stock_b.write_bytes(bytes(_base_buf(rev=7200)))

    def _write_patched(
        name: str,
        magic: bytes,
        *,
        timing: tuple[int, int, int, int],
        slot2_timing: tuple[int, int, int, int],
        slot2_curve: tuple[int, int, int],
        slot2_rev: int,
        launch_rpm: int,
    ) -> Path:
        buf = _base_buf(timing=timing)
        buf[_MAGIC_ADDR : _MAGIC_ADDR + 4] = magic
        reloc = magic == _MAGIC_PATCH_B
        s2_t = 0x100 if reloc else 0x090
        s2_c = 0x108 if reloc else 0x098
        s2_r = 0x110 if reloc else 0x0A0
        l_rpm = 0x114 if reloc else 0x0A4
        l_curve = 0x118 if reloc else 0x0A8
        buf[s2_t : s2_t + 4] = bytes(slot2_timing)
        buf[s2_c : s2_c + 3] = bytes(slot2_curve)
        struct.pack_into(">H", buf, s2_r, slot2_rev)
        struct.pack_into(">H", buf, l_rpm, launch_rpm)
        buf[l_curve : l_curve + 3] = bytes((5, 10, 15))
        out = tmp_path / name
        out.write_bytes(bytes(buf))
        return out

    patched_a = _write_patched(
        "patched_a.bin",
        _MAGIC_PATCH_A,
        timing=(12, 12, 14, 16),
        slot2_timing=(14, 12, 14, 16),
        slot2_curve=(22, 25, 30),
        slot2_rev=7400,
        launch_rpm=4400,
    )
    patched_b = _write_patched(
        "patched_b.bin",
        _MAGIC_PATCH_B,
        timing=(12, 12, 14, 16),
        slot2_timing=(14, 12, 14, 19),
        slot2_curve=(22, 25, 30),
        slot2_rev=7400,
        launch_rpm=4800,
    )
    return {
        "pack": pack_path,
        "stock_a": stock_a,
        "stock_b": stock_b,
        "patched_a": patched_a,
        "patched_b": patched_b,
    }


class _QtSynthResolver:
    resolver_id = "qt.synth.resolver"
    display_name = "Qt Synth Resolver"
    priority = 50

    def resolve_image(
        self,
        image_bytes: bytes,
        *,
        base_definition: Any = None,
        pack: Any = None,
    ) -> RomImageResolution | None:
        del pack
        tag = image_bytes[_MAGIC_ADDR : _MAGIC_ADDR + 4]
        if tag in (_MAGIC_PATCH_A, _MAGIC_PATCH_B):
            return RomImageResolution(
                match_kind="patched",
                code_layout_id="layout_reloc" if tag == _MAGIC_PATCH_B else "layout_std",
                checksum_layout_id="cs_std",
                base_definition=base_definition,
                base_xmlid="QT_SYNTH_A",
            )
        if base_definition is not None:
            return RomImageResolution(
                match_kind="known_stock",
                code_layout_id="layout_stock",
                checksum_layout_id="cs_std",
                base_definition=base_definition,
            )
        return None


class _QtSynthOverlayProvider:
    provider_id = "qt.synth.overlay"
    display_name = "Qt Synth Overlay"
    priority = 50

    def resolve_overlay(
        self,
        image_bytes: bytes,
        base_definition: Any,
    ) -> RomDefinitionOverlay | None:
        del base_definition
        tag = image_bytes[_MAGIC_ADDR : _MAGIC_ADDR + 4]
        if tag not in (_MAGIC_PATCH_A, _MAGIC_PATCH_B):
            return None
        reloc = tag == _MAGIC_PATCH_B
        s2_t = 0x100 if reloc else 0x090
        s2_c = 0x108 if reloc else 0x098
        s2_r = 0x110 if reloc else 0x0A0
        l_rpm = 0x114 if reloc else 0x0A4
        l_curve = 0x118 if reloc else 0x0A8
        return RomDefinitionOverlay(
            detected_features=(
                RomFeatureInfo(
                    id="map_switching",
                    label="Map Switching",
                    source="qt.synth.overlay",
                    details={"slots": 2},
                ),
                RomFeatureInfo(
                    id="launch_control",
                    label="Launch Control",
                    source="qt.synth.overlay",
                ),
            ),
            table_renames={
                "main_timing": "Map 1 - Main Timing",
                "target_curve": "Map 1 - Target Curve",
                "rev_limit": "Map 1 - Rev Limit",
            },
            added_tables=(
                OverlayTableSpec(
                    id="slot2_main_timing",
                    feature_id="map_switching",
                    compare_base_table_id="main_timing",
                    definition={
                        "type": "3D",
                        "name": "Map 2 - Main Timing",
                        "category": "Ignition",
                        "address": s2_t,
                        "storage_type": "uint8",
                        "endian": "big",
                        "size_x": 2,
                        "size_y": 2,
                        "scaling": {
                            "name": "deg",
                            "units": "deg",
                            "expression": "x",
                            "to_raw": "x",
                            "format": "0",
                        },
                        "x_axis": {
                            "kind": "rom",
                            "name": "Load",
                            "address": 0x0030,
                            "storage_type": "uint8",
                            "endian": "big",
                            "length": 2,
                            "scaling": {
                                "name": "pct",
                                "units": "%",
                                "expression": "x",
                                "to_raw": "x",
                                "format": "0",
                            },
                        },
                        "y_axis": {
                            "kind": "rom",
                            "name": "RPM",
                            "address": 0x0034,
                            "storage_type": "uint16",
                            "endian": "big",
                            "length": 2,
                            "scaling": {
                                "name": "rpm",
                                "units": "RPM",
                                "expression": "x",
                                "to_raw": "x",
                                "format": "0",
                            },
                        },
                    },
                ),
                OverlayTableSpec(
                    id="slot2_curve",
                    feature_id="map_switching",
                    compare_base_table_id="target_curve",
                    definition={
                        "type": "2D",
                        "name": "Map 2 - Target Curve",
                        "category": "Fuel",
                        "address": s2_c,
                        "storage_type": "uint8",
                        "endian": "big",
                        "size_x": 3,
                        "size_y": 1,
                        "scaling": {
                            "name": "deg",
                            "units": "deg",
                            "expression": "x",
                            "to_raw": "x",
                            "format": "0",
                        },
                        "x_axis": {
                            "kind": "rom",
                            "name": "RPM",
                            "address": 0x0058,
                            "storage_type": "uint16",
                            "endian": "big",
                            "length": 3,
                            "scaling": {
                                "name": "rpm",
                                "units": "RPM",
                                "expression": "x",
                                "to_raw": "x",
                                "format": "0",
                            },
                        },
                    },
                ),
                OverlayTableSpec(
                    id="slot2_rev_limit",
                    feature_id="map_switching",
                    compare_base_table_id="rev_limit",
                    definition={
                        "type": "1D",
                        "name": "Map 2 - Rev Limit",
                        "category": "Limiters",
                        "address": s2_r,
                        "storage_type": "uint16",
                        "endian": "big",
                        "size_x": 1,
                        "size_y": 1,
                        "scaling": {
                            "name": "rpm",
                            "units": "RPM",
                            "expression": "x",
                            "to_raw": "x",
                            "format": "0",
                        },
                    },
                ),
                OverlayTableSpec(
                    id="launch_rpm",
                    feature_id="launch_control",
                    compare_base_table_id=None,
                    definition={
                        "type": "1D",
                        "name": "Launch Control RPM",
                        "category": "Limiters",
                        "address": l_rpm,
                        "storage_type": "uint16",
                        "endian": "big",
                        "size_x": 1,
                        "size_y": 1,
                        "scaling": {
                            "name": "rpm",
                            "units": "RPM",
                            "expression": "x",
                            "to_raw": "x",
                            "format": "0",
                        },
                    },
                ),
                OverlayTableSpec(
                    id="launch_curve",
                    feature_id="launch_control",
                    compare_base_table_id=None,
                    definition={
                        "type": "2D",
                        "name": "Launch Ramp Curve",
                        "category": "Custom Features",
                        "address": l_curve,
                        "storage_type": "uint8",
                        "endian": "big",
                        "size_x": 3,
                        "size_y": 1,
                        "scaling": {
                            "name": "deg",
                            "units": "deg",
                            "expression": "x",
                            "to_raw": "x",
                            "format": "0",
                        },
                    },
                ),
            ),
            live_tuning=RomLiveTuningMeta(
                protocol="qt-synth-ram",
                allowed_windows=((0xFFFF8000, 0xFFFF9000),),
                protocol_meta={"config_addr": 0x01C0, "pool_base": 0xFFFF8000, "pool_size": 0x1000},
            ),
            table_live_tuning={
                "main_timing": LiveTuningTableMeta(
                    live_tunable=True, mode="ram_pool", protocol_meta={"slot_id": 0}
                ),
                "slot2_main_timing": LiveTuningTableMeta(
                    live_tunable=True, mode="ram_pool", protocol_meta={"slot_id": 1}
                ),
            },
        )


class _QtStubLiveManager:
    def __init__(self, session: Any) -> None:
        self.session = session
        self.armed = False

    def status(self) -> LiveTuningStatus:
        return LiveTuningStatus(armed=False)

    def table_state(self, table_id: str) -> LiveSyncState:
        del table_id
        return LiveSyncState.IDLE

    def add_listener(self, cb: Any) -> None:
        del cb

    def remove_listener(self, cb: Any) -> None:
        del cb

    def close(self) -> None:
        pass


class _QtStubLiveProvider:
    provider_id = "qt.synth.live"
    display_name = "Qt Synth Live"
    priority = 10

    def supports_rom(self, rom_def: Any) -> bool:
        return rom_def.live_tuning is not None

    def create_manager(self, session: Any, controller: Any = None, **kwargs: Any) -> Any:
        del controller, kwargs
        return _QtStubLiveManager(session)


def _make_window_with_overlays(tmp_path: Path):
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
    window.plugin_host.rom_image_resolvers.register(_QtSynthResolver())
    window.plugin_host.rom_overlay_providers.register(_QtSynthOverlayProvider())
    window.plugin_host.live_tuning_providers.register(_QtStubLiveProvider())
    plugin = install_rom_plugin(window)
    return window, plugin


def test_qt_rom_info_and_diff_dialogs_for_all_four_compare_combinations(
    qt_app, tmp_path: Path
) -> None:
    del qt_app
    fx = _write_qt_overlay_fixture(tmp_path)
    window, plugin = _make_window_with_overlays(tmp_path)
    try:
        plugin.load_definition_pack(fx["pack"], persist=False, replace_sources=True)

        # 1. Stock ROM Info dialog & Live Tuning hidden on Stock.
        stock_sess = plugin.open_rom(fx["stock_a"], persist=False, interactive=False)
        assert plugin._live_tuning is None
        stock_info = RomInfoDialog(stock_sess, parent=window)
        assert stock_info.match_kind_label.text() == "Known Stock"
        assert "layout_stock" in stock_info.layouts_label.text()
        assert stock_info.detected_features_label.text() == "None"
        # Blank metadata fields render cleanly without "(, )" or "-- ·  (big)" artifacts,
        # and manual-override checksum notice is not duplicated in ROM Identity Warnings.
        from PySide6.QtWidgets import QLabel

        info_texts = [lbl.text() for lbl in stock_info.findChildren(QLabel)]
        assert all("(, )" not in txt for txt in info_texts)
        assert all("-- \u00b7  (" not in txt for txt in info_texts)
        assert all("No checksum provider registered for" not in txt for txt in info_texts)
        stock_info.close()

        # 2. Stock vs Stock fast path -> feature banner hidden.
        plugin.load_compare(fx["stock_b"])
        assert stock_sess.compare_session is None
        dlg_ss = RomDiffSummaryDialog(stock_sess, on_changed=plugin._on_rom_edited, parent=window)
        assert dlg_ss.feature_summary_label.isHidden()
        assert dlg_ss.table.rowCount() == 1
        dlg_ss.close()

        # 3. Stock vs Patched -> feature banner visible, stock pairs cleanly with renamed base.
        plugin.load_compare(fx["patched_a"])
        assert stock_sess.compare_session is not None
        dlg_sp = RomDiffSummaryDialog(stock_sess, on_changed=plugin._on_rom_edited, parent=window)
        assert not dlg_sp.feature_summary_label.isHidden()
        assert dlg_sp.feature_summary_label.text() == (
            "Features: Stock vs Map Switching, Launch Control"
        )
        assert dlg_sp.table.rowCount() == 1
        sp_item = dlg_sp.table.item(0, 0)
        assert sp_item is not None
        assert sp_item.text() == "Main Timing"
        dlg_sp.close()

        # 4. Patched ROM Info dialog -> match_kind, layouts, detected_features, Live Tuning active.
        patched_sess = plugin.open_rom(fx["patched_a"], persist=False, interactive=False)
        assert patched_sess.definition.live_tuning is not None
        assert plugin._live_tuning is not None
        p_info = RomInfoDialog(patched_sess, parent=window)
        assert p_info.match_kind_label.text() == "Patched"
        assert "layout_std" in p_info.layouts_label.text()
        assert "cs_std" in p_info.layouts_label.text()
        assert p_info.detected_features_label.text() == "Map Switching, Launch Control"
        assert "qt.synth.overlay" in p_info.detected_features_label.toolTip()
        p_info.resize(680, 560)
        assert not render_to_image(p_info).isNull()
        p_info.close()

        # 5. Patched vs Stock -> feature banner, vs Stock row + Copy resets, N/A rows disabled.
        plugin.load_compare(fx["stock_a"])
        assert patched_sess.compare_session is not None
        dlg_ps = RomDiffSummaryDialog(patched_sess, on_changed=plugin._on_rom_edited, parent=window)
        assert not dlg_ps.feature_summary_label.isHidden()
        banner = dlg_ps.feature_summary_label.text()
        assert banner == "Features: +Map Switching, +Launch Control (vs Stock)"
        banner_tip = dlg_ps.feature_summary_label.toolTip()
        assert "Fallback tables compared vs Stock base: 3" in banner_tip
        assert "Patch-only tables unavailable in Compare ROM: 2" in banner_tip

        # Default sort orders changed tables above N/A rows (Changed column descending).
        assert dlg_ps.table.horizontalHeader().sortIndicatorSection() == 3
        assert dlg_ps.table.horizontalHeader().sortIndicatorOrder() == Qt.SortOrder.DescendingOrder
        rows_by_tid: dict[str, int] = {}
        for r in range(dlg_ps.table.rowCount()):
            item = dlg_ps.table.item(r, 0)
            assert item is not None
            rows_by_tid[str(item.data(Qt.ItemDataRole.UserRole))] = r

        assert "main_timing" in rows_by_tid
        assert "slot2_main_timing" in rows_by_tid
        assert "slot2_rev_limit" in rows_by_tid
        assert "launch_rpm" in rows_by_tid
        assert "launch_curve" in rows_by_tid
        assert max(
            rows_by_tid["main_timing"],
            rows_by_tid["slot2_main_timing"],
            rows_by_tid["slot2_curve"],
            rows_by_tid["slot2_rev_limit"],
        ) < min(rows_by_tid["launch_rpm"], rows_by_tid["launch_curve"])

        # Fallback row keeps COMPARE_FALLBACK_SYMBOL out of elided item.name via DIFF_TAG_ROLE.
        r_fb = rows_by_tid["slot2_main_timing"]
        fb_name = dlg_ps.table.item(r_fb, 0)
        fb_delta = dlg_ps.table.item(r_fb, 4)
        assert fb_name is not None and fb_delta is not None
        assert fb_name.text() == "Map 2 - Main Timing"
        assert fb_name.data(DIFF_TAG_ROLE) == COMPARE_FALLBACK_SYMBOL
        assert "Stock base" in fb_name.toolTip()
        assert fb_delta.text() == "+4"
        dlg_ps.table.setCurrentCell(r_fb, 0)
        assert dlg_ps.copy_from_compare_btn.isEnabled()

        # Patch-only row displays N/A and disables Copy From Compare with clear tooltip.
        r_na = rows_by_tid["launch_rpm"]
        na_changed = dlg_ps.table.item(r_na, 3)
        na_delta = dlg_ps.table.item(r_na, 4)
        assert na_changed is not None and na_delta is not None
        assert na_changed.text() == "N/A"
        assert na_delta.text() == "--"
        assert "Launch Control" in na_changed.toolTip()
        dlg_ps.table.setCurrentCell(r_na, 0)
        assert not dlg_ps.copy_from_compare_btn.isEnabled()
        assert "Launch Control" in dlg_ps.copy_from_compare_btn.toolTip()

        # Copy From Compare on fallback row resets slot2_main_timing to stock base.
        dlg_ps.table.setCurrentCell(r_fb, 0)
        dlg_ps._copy_selected_from_compare()
        assert patched_sess.read_cell("slot2_main_timing", 0, 0) == pytest.approx(10.0)
        dlg_ps.resize(780, 500)
        assert not render_to_image(dlg_ps).isNull()
        dlg_ps.close()

        # 6. Patched (A) vs Patched (B) relocated -> direct match, banner hidden, no vs Stock tag.
        plugin.load_compare(fx["patched_b"])
        assert patched_sess.compare_session is not None
        dlg_pp = RomDiffSummaryDialog(patched_sess, on_changed=plugin._on_rom_edited, parent=window)
        assert dlg_pp.feature_summary_label.isHidden()
        pp_tids: dict[str, int] = {}
        for r in range(dlg_pp.table.rowCount()):
            it = dlg_pp.table.item(r, 0)
            assert it is not None
            pp_tids[str(it.data(Qt.ItemDataRole.UserRole))] = r
        assert "slot2_main_timing" in pp_tids
        assert "launch_rpm" in pp_tids
        pp_slot2_item = dlg_pp.table.item(pp_tids["slot2_main_timing"], 0)
        pp_launch_changed = dlg_pp.table.item(pp_tids["launch_rpm"], 3)
        assert pp_slot2_item is not None and pp_launch_changed is not None
        assert COMPARE_FALLBACK_SYMBOL not in pp_slot2_item.text()
        assert pp_slot2_item.data(DIFF_TAG_ROLE) is None
        assert pp_launch_changed.text() != "N/A"
        dlg_pp.close()
    finally:
        window.shutdown()


def test_qt_cards_tree_and_context_menu_fallback_and_unavailable_states(
    qt_app, tmp_path: Path
) -> None:
    fx = _write_qt_overlay_fixture(tmp_path)
    window, plugin = _make_window_with_overlays(tmp_path)
    try:
        plugin.load_definition_pack(fx["pack"], persist=False, replace_sources=True)
        sess = plugin.open_rom(fx["patched_a"], persist=False, interactive=False)
        plugin.load_compare(fx["stock_a"])

        # Tree context menu labels fallback copy and disables patch-only copy.
        menu_fb = QMenu(window)
        _append_compare_copy_action(menu_fb, sess, sess.table("slot2_main_timing"), lambda _t: None)
        assert len(menu_fb.actions()) == 1
        assert "vs Stock" in menu_fb.actions()[0].text()
        assert menu_fb.actions()[0].isEnabled()

        menu_na = QMenu(window)
        _append_compare_copy_action(menu_na, sess, sess.table("launch_rpm"), lambda _t: None)
        assert len(menu_na.actions()) == 1
        assert "N/A" in menu_na.actions()[0].text()
        assert not menu_na.actions()[0].isEnabled()

        # Tree dock puts compare badges in right-aligned CMP_TAG_ROLE (not concatenated onto name).
        tree_s2 = plugin.tree_dock._table_items["slot2_main_timing"]
        tree_na = plugin.tree_dock._table_items["launch_rpm"]
        assert tree_s2.text(0) == "Map 2 - Main Timing"
        assert tree_s2.data(0, CMP_TAG_ROLE) == (f"\u03941 {COMPARE_FALLBACK_SYMBOL}", "fallback")
        assert tree_na.text(0) == "Launch Control RPM"
        assert tree_na.data(0, CMP_TAG_ROLE) == ("N/A", "na")
        plugin.tree_dock.tree.expandAll()
        plugin.tree_dock.resize(280, 420)
        assert not render_to_image(plugin.tree_dock).isNull()

        s3 = plugin.open_table_widget("slot2_main_timing", force_new=True)
        s2_fb = plugin.open_table_widget("slot2_curve", force_new=True)
        s2_na = plugin.open_table_widget("launch_curve", force_new=True)
        sp = plugin.open_params_widget(force_new=True)
        assert s3 and s2_fb and s2_na and sp
        qt_app.processEvents()

        card3d = window.workspace_area.canvas._cards[s3.id]
        card2d_fb = window.workspace_area.canvas._cards[s2_fb.id]
        card2d_na = window.workspace_area.canvas._cards[s2_na.id]
        params_card = window.workspace_area.canvas._cards[sp.id]
        assert isinstance(card3d, Rom3DWidgetCard)
        assert isinstance(card2d_fb, Rom2DWidgetCard)
        assert isinstance(card2d_na, Rom2DWidgetCard)
        assert isinstance(params_card, RomParamsWidgetCard)

        # Initial Current mode immediately renders vs Stock base and visible N/A badges.
        init_launch_badge = params_card._row_refs["launch_rpm"]["cmp_badge"]
        assert init_launch_badge.text() == "N/A"
        assert not init_launch_badge.isHidden()

        # Delta mode across 3D, 2D (fallback & patch-only N/A), and Params cards.
        plugin.set_compare_view("delta")
        assert card3d.cmp_pill.text() == "DELTA"
        assert "Stock base" in card3d.cmp_pill.toolTip()
        assert "Main Timing" in card3d.cmp_pill.toolTip()
        assert COMPARE_FALLBACK_SYMBOL in card3d._cap_left.text()
        assert card2d_fb.cmp_pill.text() == "DELTA"
        assert "Stock base" in card2d_fb.cmp_pill.toolTip()
        assert card2d_na.cmp_pill.text() == "DELTA \u00b7 N/A"
        assert "Launch Control" in card2d_na.cmp_pill.toolTip()

        card3d.resize(540, 360)
        card2d_fb.resize(520, 300)
        card2d_na.resize(520, 300)
        params_card.resize(520, 340)
        assert not render_to_image(card3d).isNull()
        assert not render_to_image(card2d_fb).isNull()
        assert not render_to_image(card2d_na).isNull()
        assert not render_to_image(params_card).isNull()

        card3d.set_theme(theme_tokens("light"))
        assert not render_to_image(card3d).isNull()
        card3d.set_theme(DARK_THEME)

        # Narrow-width rendering across 3D (table & surface), 2D, and elided compare pill.
        card3d.resize(360, 280)
        assert not render_to_image(card3d).isNull()
        card3d._apply_surface_view_state(is_surface=True, focus=False)
        qt_app.processEvents()
        assert not render_to_image(card3d).isNull()
        card3d._apply_surface_view_state(is_surface=False, focus=False)
        card2d_fb.resize(340, 240)
        assert not render_to_image(card2d_fb).isNull()

        # Feature compare summary compacts >3 features while tooltip preserves every feature.
        many_feats = tuple(
            RomFeatureInfo(id=f"feat_{i}", label=f"Feature {i}", source="synth") for i in range(6)
        )
        many_sum = FeatureCompareSummary(
            primary_features=many_feats,
            compare_features=(),
            shared_ids=(),
            only_in_primary=many_feats,
            only_in_compare=(),
            fallback_tables_count=4,
            unavailable_tables=(),
        )
        compact_txt = format_feature_compare_summary(many_sum)
        full_tip = format_feature_compare_tooltip(many_sum)
        assert "(+3)" in compact_txt
        assert "Feature 5" not in compact_txt
        assert "Feature 5" in full_tip

        # Params card displays compact fallback symbol on slot2_rev_limit and N/A on launch_rpm.
        slot2_badge = params_card._row_refs["slot2_rev_limit"]["cmp_badge"]
        launch_badge = params_card._row_refs["launch_rpm"]["cmp_badge"]
        assert COMPARE_FALLBACK_SYMBOL in slot2_badge.text()
        assert "vs Stock" not in slot2_badge.text()
        assert "N/A" in launch_badge.text()

        plugin.set_compare_view("current")
        slot2_badge_cur = params_card._row_refs["slot2_rev_limit"]["cmp_badge"]
        launch_badge_cur = params_card._row_refs["launch_rpm"]["cmp_badge"]
        assert COMPARE_FALLBACK_SYMBOL in slot2_badge_cur.text()
        assert "vs Stock" not in slot2_badge_cur.text()
        assert launch_badge_cur.text() == "N/A"
        assert not render_to_image(params_card).isNull()
    finally:
        window.shutdown()


def test_qt_session_switch_compare_view_params_identity_and_layout_polish(
    qt_app, tmp_path: Path
) -> None:
    from dataclasses import replace as dc_replace

    from PySide6.QtWidgets import QLabel

    fx = _write_qt_overlay_fixture(tmp_path)
    window, plugin = _make_window_with_overlays(tmp_path)
    try:
        window.resize(1280, 800)
        window.show()
        plugin.load_definition_pack(fx["pack"], persist=False, replace_sources=True)

        # Open Patched ROM + Compare Stock + open patch-only Params card & Map 1/Map 2 cards.
        patched_sess = plugin.open_rom(fx["patched_a"], persist=False, interactive=False)
        patched_sid = plugin.session_manager.active_session_id
        assert patched_sid is not None
        plugin.load_compare(fx["stock_a"])

        s3_main = plugin.open_table_widget("main_timing", force_new=True)
        s3_custom = plugin.open_table_widget("main_timing", force_new=True)
        s3_slot2 = plugin.open_table_widget("slot2_main_timing", force_new=True)
        s2_main = plugin.open_table_widget("target_curve", force_new=True)
        sp_all = plugin.open_params_widget(force_new=True)
        sp_patch = plugin.open_params_widget(category="Custom Features", force_new=True)
        assert s3_main and s3_custom and s3_slot2 and s2_main and sp_all and sp_patch
        qt_app.processEvents()

        # Customize one card's title to verify custom titles are preserved across switches.
        ws = window.workspace
        new_tabs = tuple(
            dc_replace(
                tab,
                widgets=tuple(
                    dc_replace(w, title="Custom Ignition Title") if w.id == s3_custom.id else w
                    for w in tab.widgets
                ),
            )
            for tab in ws.tabs
        )
        window.commit_workspace(dc_replace(ws, tabs=new_tabs), preserve_clean_state=True)
        qt_app.processEvents()

        card3d_main = window.workspace_area.canvas._cards[s3_main.id]
        card3d_custom = window.workspace_area.canvas._cards[s3_custom.id]
        card3d_slot2 = window.workspace_area.canvas._cards[s3_slot2.id]
        card2d_main = window.workspace_area.canvas._cards[s2_main.id]
        params_all = window.workspace_area.canvas._cards[sp_all.id]
        params_patch = window.workspace_area.canvas._cards[sp_patch.id]
        assert isinstance(card3d_main, Rom3DWidgetCard)
        assert isinstance(card3d_custom, Rom3DWidgetCard)
        assert isinstance(card3d_slot2, Rom3DWidgetCard)
        assert isinstance(card2d_main, Rom2DWidgetCard)
        assert isinstance(params_all, RomParamsWidgetCard)
        assert isinstance(params_patch, RomParamsWidgetCard)

        assert card3d_main._title_label.text() == "Map 1 - Main Timing"
        assert card2d_main._title_label.text() == "Map 1 - Target Curve"
        assert card3d_custom._title_label.text() == "Custom Ignition Title"

        # Enter Delta compare view while patch-only params are active and focused.
        params_all.focus_parameter("launch_rpm")
        plugin.set_compare_view("delta")
        qt_app.processEvents()
        assert plugin._compare_view == "delta"

        # P3 layout assertions before switching away from Patched + Compare:
        # 1) Tree dock 3-line info_label matches QLabel.heightForWidth without vertical clipping.
        dock = plugin.tree_dock
        dock.info_label.setText(
            "patched_long_rom_file_v2.bin\n"
            "Compare: QT_SYNTH_A \u00b7 stock_baseline_rom_file_v1.bin (4 diff)"
        )
        dock.resize(260, 440)
        for _ in range(4):
            qt_app.processEvents()
        expected_info_h = QLabel.heightForWidth(dock.info_label, dock.info_label.width())
        assert dock.info_label.height() >= expected_info_h
        assert dock.info_label.height() >= 3 * dock.info_label.fontMetrics().height()

        # 2) 3D card _cap_left pins COMPARE_FALLBACK_SYMBOL, handles <=0 avail width, and keeps
        #    visible width even when _cap_right has a very long X-axis name.
        assert card3d_slot2._cap_left._elided_display_text(0) == ""
        assert card3d_slot2._cap_left._elided_display_text(-12) == ""
        card3d_slot2.resize(340, 270)
        card3d_slot2._cap_left.set_pinned_suffix(f" {COMPARE_FALLBACK_SYMBOL}")
        card3d_slot2._cap_left.setText(
            "Map 2 - Very Long Overlay Ignition Timing Compensation (deg) "
            f"{COMPARE_FALLBACK_SYMBOL}"
        )
        card3d_slot2._cap_right.setText("Engine Load / Mass Airflow Corrected (g/rev)")
        for _ in range(4):
            qt_app.processEvents()
        assert card3d_slot2._cap_left.geometry().right() < card3d_slot2._cap_right.geometry().left()
        assert card3d_slot2._cap_left.width() >= 120
        drawn_cap = card3d_slot2._cap_left._elided_display_text(
            card3d_slot2._cap_left.contentsRect().width()
        )
        assert drawn_cap.endswith(f" {COMPARE_FALLBACK_SYMBOL}")

        # 3) RomParamsWidgetCard keeps · vs Stock pill untruncated and matches QLabel wrapping
        #    across narrow and wide widths without sticky minimumHeight bloat.
        params_all.focus_parameter("slot2_rev_limit")
        for width in (380, 400, 560):
            params_all.resize(width, 320)
            for _ in range(4):
                qt_app.processEvents()
            s2_badge = params_all._row_refs["slot2_rev_limit"]["cmp_badge"]
            assert s2_badge.width() >= s2_badge.sizeHint().width()
            insp = params_all.inspector_label
            expected_insp_h = QLabel.heightForWidth(insp, insp.width())
            assert insp.height() >= expected_insp_h
            assert insp.height() <= expected_insp_h + 6

        # 4) RomDiffSummaryDialog delegate degrades cleanly when column 0 is narrower than pill.
        dlg_narrow = RomDiffSummaryDialog(
            patched_sess, on_changed=plugin._on_rom_edited, parent=window
        )
        dlg_narrow.resize(520, 340)
        dlg_narrow.table.setColumnWidth(0, 48)
        for _ in range(4):
            qt_app.processEvents()
        assert not render_to_image(dlg_narrow).isNull()
        dlg_narrow.close()

        # P1 entry point 1: open_rom() from Patched (Delta view + patch-only params) -> Stock ROM.
        stock_sess = plugin.open_rom(fx["stock_a"], persist=False, interactive=False)
        stock_sid = plugin.session_manager.active_session_id
        assert stock_sid is not None
        qt_app.processEvents()

        assert plugin.session is stock_sess
        assert plugin._compare_view == "current"
        assert plugin.tracker.session is stock_sess
        assert plugin._live_tuning is None
        assert plugin.tree_dock._session is stock_sess
        assert "CMP" not in plugin.status_pill.text()
        assert params_all.view_mode == "current"
        assert params_patch.view_mode == "current"
        assert "launch_rpm" not in params_all._row_refs

        # Patch-only category card shows "Table not in loaded ROM" placeholder on stock ROM.
        patch_placeholders = [lbl.text() for lbl in params_patch._container.findChildren(QLabel)]
        assert "Table not in loaded ROM" in patch_placeholders

        # Auto-generated "Map 1 - " titles cleared on stock ROM while custom title preserved.
        assert card3d_main._title_label.text() == "Main Timing"
        assert card2d_main._title_label.text() == "Target Curve"
        assert card3d_custom._title_label.text() == "Custom Ignition Title"

        # Switching back to Patched ROM restores "Map 1 - " auto titles.
        plugin.switch_active_rom(patched_sid)
        qt_app.processEvents()
        assert card3d_main._title_label.text() == "Map 1 - Main Timing"
        assert card3d_custom._title_label.text() == "Custom Ignition Title"

        # P1 entry point 2: switch_active_rom() from Patched (Compare view) -> edited Stock ROM
        # (without Compare ROM attached) resets _compare_view to "current" in a single UI pass.
        stock_sess.write_table_cells("main_timing", {(0, 0): 11.0})
        assert stock_sess.total_modified_cells() > 0
        assert not stock_sess.has_compare
        plugin.set_compare_view("compare")
        params_all.focus_parameter("launch_rpm")
        qt_app.processEvents()

        tree_rebuilds = 0
        params_rebuilds: list[str] = []
        orig_tree_rebuild = plugin.tree_dock.rebuild_tree
        orig_params_rebuild = params_all.rebuild_list

        def _counted_tree_rebuild() -> None:
            nonlocal tree_rebuilds
            tree_rebuilds += 1
            orig_tree_rebuild()

        def _counted_params_rebuild() -> None:
            params_rebuilds.append(params_all.view_mode)
            orig_params_rebuild()

        plugin.tree_dock.rebuild_tree = _counted_tree_rebuild  # type: ignore[method-assign]
        params_all.rebuild_list = _counted_params_rebuild  # type: ignore[method-assign]
        try:
            plugin.switch_active_rom(stock_sid)
            qt_app.processEvents()
        finally:
            plugin.tree_dock.rebuild_tree = orig_tree_rebuild  # type: ignore[method-assign]
            params_all.rebuild_list = orig_params_rebuild  # type: ignore[method-assign]
            stock_sess.revert_all()

        assert plugin.session is stock_sess
        assert plugin._compare_view == "current"
        assert params_all.view_mode == "current"
        assert tree_rebuilds == 1
        assert params_rebuilds == ["current"]

        # P1 entry point 3: session.setter from Patched (Delta view) -> Stock ROM succeeds cleanly.
        plugin.session = patched_sess
        plugin.set_compare_view("delta")
        params_all.focus_parameter("launch_rpm")
        qt_app.processEvents()
        plugin.session = stock_sess
        qt_app.processEvents()
        assert plugin.session is stock_sess
        assert plugin._compare_view == "current"
        assert params_all.view_mode == "current"

        # P1 entry point 4: close_rom() on Patched (Delta view) falling back to Stock succeeds.
        plugin.switch_active_rom(patched_sid)
        plugin.set_compare_view("delta")
        params_all.focus_parameter("launch_rpm")
        qt_app.processEvents()
        assert plugin.close_rom(patched_sid, interactive=False) is True
        qt_app.processEvents()
        assert plugin.session is stock_sess
        assert plugin._compare_view == "current"
        assert params_all.view_mode == "current"

        # Direct RomParamsWidgetCard guard: definition replacement triggers rebuild, no KeyError;
        # resolve_param_compare_info() handles unknown table_id cleanly when compare is attached.
        plugin.load_compare(fx["patched_a"])
        missing_info = resolve_param_compare_info(stock_sess, "launch_rpm", "delta")
        assert missing_info is not None
        assert missing_info.available is False
        assert missing_info.differs is False

        orig_def = stock_sess.definition
        stock_sess.definition = dc_replace(orig_def, tables=orig_def.tables)
        assert not params_all._matches_built_session(stock_sess)
        params_all.set_view_mode("delta")
        assert params_all._matches_built_session(stock_sess)
        params_all.sync_values_in_place()
        assert params_all._matches_built_session(stock_sess)
        stock_sess.definition = orig_def
    finally:
        window.shutdown()
