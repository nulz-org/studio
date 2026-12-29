"""Qt offscreen tests for ROM UI caching, spec update skipping, and search/dock throttling."""

from __future__ import annotations

import struct
import time
from dataclasses import replace as dc_replace
from typing import TYPE_CHECKING, cast

from nulz.channels import ChannelCatalog, ChannelSpec
from nulz.qt_ui._docks_catalog import ChannelCatalogDock
from nulz.qt_ui.rom import install_rom_plugin
from nulz.qt_ui.rom.card_2d import Rom2DWidgetCard
from nulz.qt_ui.rom.card_3d import Rom3DWidgetCard
from nulz.qt_ui.rom.compare_ui import stock_diff_badge_count
from nulz.qt_ui.rom.tree_dock import RomCalibrationTreeDock
from nulz.qt_ui.shell import DashboardMainWindow
from nulz.rom.engine import RomSession
from nulz.rom.models import AxisDef, RomDefinition, RomIdDef, TableDef
from nulz.rom.scaling import ScalingDef
from nulz.workspace import TabSpec, WidgetSpec
from qt_tests._qt_workbench_helpers import ensure_qt_app, make_plan

if TYPE_CHECKING:
    from pathlib import Path

    import pytest

    from nulz.controller import DashboardController


def _wait_until(app, predicate, *, timeout_s: float = 1.0) -> bool:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        app.processEvents()
        if predicate():
            return True
        time.sleep(0.01)
    app.processEvents()
    return bool(predicate())


def _make_rom_session_with_2d_and_3d(
    *, image_size: int = 1024 * 1024
) -> tuple[RomSession, TableDef, TableDef]:
    image = bytearray(image_size)
    image[0:6] = b"QTPF95"
    # 3D table primary @ 0x1000 + mirror @ 0x1100; editable X axis @ 0x2000.
    struct.pack_into(">4H", image, 0x1000, 100, 200, 300, 400)
    struct.pack_into(">4H", image, 0x1100, 100, 200, 300, 400)
    struct.pack_into(">2H", image, 0x2000, 1000, 2000)
    # 2D curve primary @ 0x3000; editable X axis @ 0x3100.
    struct.pack_into(">3H", image, 0x3000, 10, 20, 30)
    struct.pack_into(">3H", image, 0x3100, 500, 1500, 3000)

    sc_deg = ScalingDef(name="deg", units="deg", expression="x*0.5", to_raw="x*2")
    sc_raw = ScalingDef(name="raw10", units="raw10", expression="x*1", to_raw="x*1")
    ax_rpm = ScalingDef(name="rpm", units="RPM", expression="x*1", to_raw="x*1")
    ax_krpm = ScalingDef(name="krpm", units="kRPM", expression="x*0.001", to_raw="x*1000")

    tbl_3d = TableDef(
        id="ign_3d",
        name="Ignition Map 3D",
        category="Ignition",
        description="",
        type="3D",
        address=0x1000,
        mirrors=(0x1100,),
        storage_type="uint16",
        endian="big",
        size_x=2,
        size_y=2,
        scaling=sc_deg,
        scalings=(sc_deg, sc_raw),
        x_axis=AxisDef(
            name="RPM",
            kind="rom",
            length=2,
            address=0x2000,
            storage_type="uint16",
            endian="big",
            scaling=ax_rpm,
            static_values=None,
            scalings=(ax_rpm, ax_krpm),
        ),
    )
    tbl_2d = TableDef(
        id="fuel_2d",
        name="Fuel Curve 2D",
        category="Fuel",
        description="",
        type="2D",
        address=0x3000,
        storage_type="uint16",
        endian="big",
        size_x=3,
        size_y=1,
        scaling=sc_deg,
        scalings=(sc_deg, sc_raw),
        x_axis=AxisDef(
            name="RPM",
            kind="rom",
            length=3,
            address=0x3100,
            storage_type="uint16",
            endian="big",
            scaling=ax_rpm,
            static_values=None,
            scalings=(ax_rpm, ax_krpm),
        ),
    )
    rom_def = RomDefinition(
        rom_id=RomIdDef(
            xmlid="QTPF95",
            internal_id_address=0,
            internal_id_string="QTPF95",
            file_size=len(image),
        ),
        tables=(tbl_3d, tbl_2d),
        checksum_layout=None,
    )
    return RomSession(rom_def, bytes(image)), tbl_3d, tbl_2d


def test_stock_diff_badge_count_cached_by_revision(monkeypatch: pytest.MonkeyPatch) -> None:
    from nulz.rom import ops_view

    session, tbl_3d, _tbl_2d = _make_rom_session_with_2d_and_3d()
    diff_calls = 0
    orig_diff = ops_view.compute_diff_summary

    def _counting_diff(sess: RomSession, *, against="stock"):
        nonlocal diff_calls
        diff_calls += 1
        return orig_diff(sess, against=against)

    monkeypatch.setattr(ops_view, "compute_diff_summary", _counting_diff)

    # Unmodified 1 MiB ROM takes fast working == stock_bytes path and caches (rev, 0).
    assert stock_diff_badge_count(session, 0) == 0
    assert diff_calls == 0
    assert stock_diff_badge_count(session, 0) == 0
    assert diff_calls == 0

    # Axis-only edit leaves total_modified_cells() == 0, computes diff once per revision.
    assert session.write_axis_values(tbl_3d.id, "x", {0: 1250.0})
    assert session.total_modified_cells() == 0
    assert stock_diff_badge_count(session, 0) == 1
    assert diff_calls == 1

    t0 = time.perf_counter()
    for _ in range(100):
        assert stock_diff_badge_count(session, 0) == 1
    repeated_ms = (time.perf_counter() - t0) * 1000.0 / 100.0
    assert diff_calls == 1
    assert repeated_ms < 1.0

    # Direct revision bump in set_axis_scaling() invalidates the cached revision key.
    session.set_axis_scaling(tbl_3d.id, "x", "krpm")
    assert stock_diff_badge_count(session, 0) == 1
    assert diff_calls == 2
    assert stock_diff_badge_count(session, 0) == 1
    assert diff_calls == 2

    # Undo back to stock uses fast equality path and caches 0 cleanly.
    assert session.undo() is not None
    assert stock_diff_badge_count(session, 0) == 0
    assert diff_calls == 2


def test_grid_canvas_skips_unchanged_update_spec_and_rom_cards_update_title(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app = ensure_qt_app()
    session, tbl_3d, tbl_2d = _make_rom_session_with_2d_and_3d(image_size=65536)
    win = DashboardMainWindow(make_plan(tmp_path / "settings.json", demo=False))
    try:
        plugin = install_rom_plugin(win)
        plugin.session = session
        app.processEvents()

        spec_3d = plugin.open_table_widget(tbl_3d.id, force_new=True)
        assert spec_3d is not None
        app.processEvents()
        canvas = win.workspace_area.canvas
        card_3d = canvas.card(spec_3d.id)
        assert isinstance(card_3d, Rom3DWidgetCard)

        calls_3d = {"update_spec": 0, "static_meta": 0, "canvases": 0}
        orig_update_spec_3d = card_3d.update_spec
        orig_static_meta_3d = card_3d._refresh_static_meta
        orig_canvases_3d = card_3d._update_canvases

        def _spy_update_spec_3d(spec: WidgetSpec) -> None:
            calls_3d["update_spec"] += 1
            orig_update_spec_3d(spec)

        def _spy_static_meta_3d(*args, **kwargs) -> None:
            calls_3d["static_meta"] += 1
            orig_static_meta_3d(*args, **kwargs)

        def _spy_canvases_3d() -> None:
            calls_3d["canvases"] += 1
            orig_canvases_3d()

        monkeypatch.setattr(card_3d, "update_spec", _spy_update_spec_3d)
        monkeypatch.setattr(card_3d, "_refresh_static_meta", _spy_static_meta_3d)
        monkeypatch.setattr(card_3d, "_update_canvases", _spy_canvases_3d)

        # Opening a sibling 2D card must skip update_spec() on unchanged sibling 3D card.
        spec_2d = plugin.open_table_widget(tbl_2d.id, force_new=True)
        assert spec_2d is not None
        app.processEvents()
        assert calls_3d == {"update_spec": 0, "static_meta": 0, "canvases": 0}

        # Focusing an already-open table also triggers zero update_spec() calls on sibling cards.
        card_2d = canvas.card(spec_2d.id)
        assert isinstance(card_2d, Rom2DWidgetCard)
        calls_2d = {"update_spec": 0, "static_meta": 0, "canvases": 0}
        orig_update_spec_2d = card_2d.update_spec
        orig_static_meta_2d = card_2d._refresh_static_meta
        orig_canvases_2d = card_2d._update_canvases

        def _spy_update_spec_2d(spec: WidgetSpec) -> None:
            calls_2d["update_spec"] += 1
            orig_update_spec_2d(spec)

        def _spy_static_meta_2d(*args, **kwargs) -> None:
            calls_2d["static_meta"] += 1
            orig_static_meta_2d(*args, **kwargs)

        def _spy_canvases_2d() -> None:
            calls_2d["canvases"] += 1
            orig_canvases_2d()

        monkeypatch.setattr(card_2d, "update_spec", _spy_update_spec_2d)
        monkeypatch.setattr(card_2d, "_refresh_static_meta", _spy_static_meta_2d)
        monkeypatch.setattr(card_2d, "_update_canvases", _spy_canvases_2d)

        plugin.open_table_widget(tbl_3d.id)
        app.processEvents()
        assert calls_3d == {"update_spec": 0, "static_meta": 0, "canvases": 0}
        assert calls_2d == {"update_spec": 0, "static_meta": 0, "canvases": 0}

        # Geometry-only spec updates do not invalidate metadata or repaint canvases.
        card_3d.update_spec(dc_replace(card_3d.spec, x=card_3d.spec.x + 1))
        card_2d.update_spec(dc_replace(card_2d.spec, y=card_2d.spec.y + 1))
        assert calls_3d["static_meta"] == 0
        assert calls_3d["canvases"] == 0
        assert calls_2d["static_meta"] == 0
        assert calls_2d["canvases"] == 0

        # Changing spec.title updates card metadata and title cleanly on both 3D and 2D cards.
        card_3d.update_spec(dc_replace(card_3d.spec, title="Custom Spark"))
        assert card_3d._title_label.text() == "Custom Spark"
        assert card_3d._title_label.toolTip() == "Custom Spark"
        assert calls_3d["static_meta"] == 1
        assert calls_3d["canvases"] == 0

        card_2d.update_spec(dc_replace(card_2d.spec, title="Custom Fuel"))
        assert card_2d._title_label.text() == "Custom Fuel"
        assert card_2d._title_label.toolTip() == "Custom Fuel"
        assert calls_2d["static_meta"] == 1
        assert calls_2d["canvases"] == 0

        # Clearing spec.title falls back to tbl.name and survives subsequent geometry-only updates.
        card_3d.update_spec(dc_replace(card_3d.spec, title=""))
        assert card_3d._title_label.text() == tbl_3d.name
        assert calls_3d["static_meta"] == 2
        card_3d.update_spec(dc_replace(card_3d.spec, x=card_3d.spec.x + 1))
        assert card_3d._title_label.text() == tbl_3d.name
        assert calls_3d["static_meta"] == 2

        # Changing options (fit_to_card) triggers metadata + canvas update.
        card_3d.update_spec(
            dc_replace(card_3d.spec, options={**card_3d.spec.options, "fit_to_card": True})
        )
        assert card_3d._fit_to_card is True
        assert calls_3d["canvases"] == 1

        # Reusing a card from _cached_cards across tab switches invokes update_spec().
        ws = win.workspace
        other_tab = TabSpec(id="tab-empty-95", name="Other", widgets=())
        ws_other = dc_replace(ws, tabs=(*ws.tabs, other_tab), active_tab_id=other_tab.id)
        win.commit_workspace(ws_other)
        app.processEvents()
        assert spec_3d.id in canvas._cached_cards

        before_reuse = calls_3d["update_spec"]
        ws_back = dc_replace(ws_other, active_tab_id=ws.active_tab_id)
        win.commit_workspace(ws_back)
        app.processEvents()
        assert calls_3d["update_spec"] == before_reuse + 1
    finally:
        win.shutdown()
        win.deleteLater()
        app.processEvents()


def test_rom_tree_dock_debounces_search_and_cancels_pending_timer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app = ensure_qt_app()
    session, tbl_3d, tbl_2d = _make_rom_session_with_2d_and_3d(image_size=65536)
    dock = RomCalibrationTreeDock()
    try:
        dock.set_session(session)
        assert tbl_3d.id in dock._table_items
        assert tbl_2d.id in dock._table_items

        rebuilds = 0
        orig_rebuild = dock.rebuild_tree

        def _counting_rebuild() -> None:
            nonlocal rebuilds
            rebuilds += 1
            orig_rebuild()

        monkeypatch.setattr(dock, "rebuild_tree", _counting_rebuild)
        dock._search_timer.timeout.disconnect()
        dock._search_timer.timeout.connect(_counting_rebuild)

        # Rapid typing coalesces into a single debounced rebuild.
        dock.search_input.setText("i")
        dock.search_input.setText("ig")
        dock.search_input.setText("ignition")
        assert dock._search_timer.isActive()
        assert rebuilds == 0

        assert _wait_until(app, lambda: rebuilds == 1, timeout_s=1.0)
        assert not dock._search_timer.isActive()
        assert tbl_3d.id in dock._table_items
        assert tbl_2d.id not in dock._table_items

        # Programmatic rebuild_tree() cancels a pending debounce timer without double firing.
        dock.search_input.setText("fuel")
        assert dock._search_timer.isActive()
        dock.rebuild_tree()
        assert not dock._search_timer.isActive()
        assert rebuilds == 2
        assert tbl_2d.id in dock._table_items
        assert tbl_3d.id not in dock._table_items

        time.sleep(0.2)
        app.processEvents()
        assert rebuilds == 2

        # set_session() also cancels any pending search timer.
        dock.search_input.setText("ignition")
        assert dock._search_timer.isActive()
        dock.set_session(session)
        assert not dock._search_timer.isActive()
        assert rebuilds == 3
        time.sleep(0.2)
        app.processEvents()
        assert rebuilds == 3
    finally:
        dock.deleteLater()
        app.processEvents()


def test_channel_catalog_dock_debounces_search_and_skips_collapsed_groups(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app = ensure_qt_app()
    cat = ChannelCatalog(
        (
            ChannelSpec(key="engine_rpm", label="Engine RPM", group="Engine", unit="rpm", digits=0),
            ChannelSpec(
                key="coolant_temp_c",
                label="Coolant Temp",
                group="Engine",
                unit="degC",
                digits=1,
            ),
            ChannelSpec(
                key="trans_temp_c",
                label="Trans Temp",
                group="Transmission",
                unit="degC",
                digits=1,
            ),
            ChannelSpec(
                key="trans_gear",
                label="Current Gear",
                group="Transmission",
                unit="",
                digits=0,
            ),
        )
    )

    class _StubController:
        def __init__(self, catalog: ChannelCatalog) -> None:
            self.catalog = catalog
            self.polled: list[str] = []
            self.values: dict[str, float] = {
                "engine_rpm": 2400.0,
                "coolant_temp_c": 88.5,
                "trans_temp_c": 74.0,
                "trans_gear": 3.0,
            }

        def metric_value(self, key: str) -> object:
            self.polled.append(key)
            return self.values.get(key)

    dock = ChannelCatalogDock()
    try:
        dock.set_catalog(cat)
        ctrl = _StubController(cat)

        # Find Engine (expanded by default) and Transmission (collapsed by default).
        groups = {}
        for idx in range(dock.tree.topLevelItemCount()):
            top = dock.tree.topLevelItem(idx)
            assert top is not None
            title = top.text(0).split(" (", 1)[0]
            groups[title] = top
        assert groups["Engine"].isExpanded()
        assert not groups["Transmission"].isExpanded()

        # refresh_values() polls expanded Engine items and skips collapsed Transmission items.
        ctrl_ref = cast("DashboardController", ctrl)
        dock.refresh_values(ctrl_ref)
        assert set(ctrl.polled) == {"engine_rpm", "coolant_temp_c"}
        assert dock._channel_items["engine_rpm"][0].text(1) == "2400 rpm"
        assert dock._channel_items["trans_temp_c"][0].text(1) == ""
        assert dock._channel_items["trans_gear"][0].text(1) == ""

        # Expanding Transmission refreshes its rows immediately via itemExpanded.
        ctrl.polled.clear()
        groups["Transmission"].setExpanded(True)
        app.processEvents()
        assert set(ctrl.polled) == {"trans_temp_c", "trans_gear"}
        assert dock._channel_items["trans_temp_c"][0].text(1) == "74.0 degC"
        assert dock._channel_items["trans_gear"][0].text(1) == "3"

        # Collapsing Transmission again skips it on subsequent periodic polls.
        groups["Transmission"].setExpanded(False)
        ctrl.polled.clear()
        ctrl.values["trans_temp_c"] = 81.0
        dock.refresh_values(ctrl_ref)
        assert set(ctrl.polled) == {"engine_rpm", "coolant_temp_c"}
        assert dock._channel_items["trans_temp_c"][0].text(1) == "74.0 degC"

        # Search input is debounced and cancelled on direct set_catalog().
        rebuilds = 0
        orig_rebuild = dock._rebuild_tree

        def _counting_rebuild(*, refresh_expanded: bool = True) -> None:
            nonlocal rebuilds
            rebuilds += 1
            orig_rebuild(refresh_expanded=refresh_expanded)

        monkeypatch.setattr(dock, "_rebuild_tree", _counting_rebuild)
        dock._search_timer.timeout.disconnect()
        dock._search_timer.timeout.connect(_counting_rebuild)

        dock.search_input.setText("t")
        dock.search_input.setText("tr")
        dock.search_input.setText("trans")
        assert dock._search_timer.isActive()
        assert rebuilds == 0
        assert _wait_until(app, lambda: rebuilds == 1, timeout_s=1.0)
        assert not dock._search_timer.isActive()
        assert "trans_temp_c" in dock._channel_items
        assert "engine_rpm" not in dock._channel_items
        # Expanded search results retain live values immediately after debounced rebuild.
        assert dock._channel_items["trans_temp_c"][0].text(1) == "81.0 degC"

        dock.search_input.setText("rpm")
        assert dock._search_timer.isActive()
        dock.set_catalog(cat)
        assert not dock._search_timer.isActive()
        assert rebuilds == 2
        assert "engine_rpm" in dock._channel_items
        assert "trans_temp_c" not in dock._channel_items
        assert dock._channel_items["engine_rpm"][0].text(1) == "2400 rpm"

        time.sleep(0.2)
        app.processEvents()
        assert rebuilds == 2

        # Clearing search restores expanded rows with populated live values (not blank '').
        dock.search_input.setText("")
        dock._rebuild_tree()
        assert dock._channel_items["engine_rpm"][0].text(1) == "2400 rpm"

        # Non-virtual group named "Virtual (fx)" does not collide with virtual channels on expand.
        cat_fx = ChannelCatalog(
            (
                ChannelSpec(
                    key="fx:calc",
                    label="Calc FX",
                    group="Virtual (fx)",
                    unit="",
                    digits=1,
                    is_virtual=True,
                ),
                ChannelSpec(
                    key="custom_fx",
                    label="Custom Raw FX",
                    group="Virtual (fx)",
                    unit="",
                    digits=1,
                ),
                ChannelSpec(
                    key="engine_rpm",
                    label="Engine RPM",
                    group="Engine",
                    unit="rpm",
                    digits=0,
                ),
            )
        )
        ctrl.catalog = cat_fx
        ctrl.values["fx:calc"] = 12.5
        ctrl.values["custom_fx"] = 99.0
        dock.refresh_values(ctrl_ref)
        fx_parents = [
            parent
            for parent, _rows in dock._group_rows
            if parent.text(0).startswith("Virtual (fx) ")
        ]
        assert len(fx_parents) == 2
        for p in fx_parents:
            p.setExpanded(False)
        ctrl.values["fx:calc"] = 15.0
        ctrl.values["custom_fx"] = 42.0
        ctrl.polled.clear()
        fx_parents[0].setExpanded(True)
        app.processEvents()
        assert ctrl.polled == ["fx:calc"]
        assert dock._channel_items["fx:calc"][0].text(1) == "15.0"
        assert dock._channel_items["custom_fx"][0].text(1) == "99.0"

        # Expanding an item when controller.catalog is newer defers refresh safely (no C++ crash).
        cat_next = ChannelCatalog(
            (
                ChannelSpec(
                    key="engine_rpm",
                    label="Engine RPM",
                    group="Engine",
                    unit="rpm",
                    digits=0,
                ),
                ChannelSpec(
                    key="boost_kpa",
                    label="Boost",
                    group="Airflow",
                    unit="kPa",
                    digits=1,
                ),
            )
        )
        ctrl.catalog = cat_next
        ctrl.values["boost_kpa"] = 185.5
        dock.tree.expandItem(fx_parents[1])
        assert dock._deferred_refresh_timer.isActive()
        assert _wait_until(app, lambda: dock._catalog is cat_next, timeout_s=1.0)
        assert dock._channel_items["boost_kpa"][0].text(1) == "185.5 kPa"
    finally:
        dock.deleteLater()
        app.processEvents()
