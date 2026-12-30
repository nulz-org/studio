import unittest

from nulz.channels import AlertRule, ChannelCatalog
from nulz.extensions import (
    DockSpec,
    MenuContribution,
    MenuItemSpec,
    MenuRegistry,
    WidgetTypeSpec,
    default_dock_registry,
    default_widget_registry,
)
from nulz.model import demo_channels
from nulz.workspace import (
    GRID_COLS,
    GRID_MAX_COLS,
    GRID_MAX_ROWS,
    GridRect,
    SessionPreset,
    TabSpec,
    WidgetSpec,
    Workspace,
    compute_move_layout,
    compute_resize_layout,
    compute_swap_layout,
    find_free_rect,
    grid_cols_for,
    group_ids_by_unit,
    resolve_plot_panes,
    sanitize_widget_options,
)


def _w(wid: str, wtype: str, x: int, y: int, w: int, h: int, ids=("rpm",), opts=None) -> WidgetSpec:
    return WidgetSpec(
        id=wid,
        type=wtype,
        title=wid,
        ids=tuple(ids),
        x=x,
        y=y,
        w=w,
        h=h,
        options=dict(opts or {}),
    )


def _assert_layout_valid(test: unittest.TestCase, rects: dict[str, GridRect]):
    items = list(rects.values())
    for rect in items:
        test.assertGreaterEqual(rect.x, 0)
        test.assertGreaterEqual(rect.y, 0)
        test.assertLessEqual(rect.right, GRID_MAX_COLS)
        test.assertLessEqual(rect.bottom, GRID_MAX_ROWS)
    for i in range(len(items)):
        for j in range(i + 1, len(items)):
            test.assertFalse(
                items[i].overlaps(items[j]),
                f"overlap between {items[i]} and {items[j]}",
            )


class ExtensionRegistryTest(unittest.TestCase):
    def test_widget_registry_supports_extension_types(self):
        registry = default_widget_registry()
        self.assertEqual(
            registry.type_ids(),
            {"instrument", "scale", "plot", "table", "bars", "timers", "road_dyno", "note"},
        )
        self.assertEqual(registry.min_width("instrument"), 3)
        self.assertEqual(registry.min_width("plot"), 4)

        custom = WidgetTypeSpec(
            type_id="rom3d",
            label="ROM 3D Map",
            category="calibration",
            default_w=16,
            default_h=12,
            min_w=8,
            min_h=6,
            requires_channels=False,
            supports_alerts=False,
        )
        registry.register(custom)
        self.assertTrue(registry.has("rom3d"))
        self.assertEqual(registry.min_width("rom3d"), 8)
        with self.assertRaises(ValueError):
            registry.register(custom)

        # Workspace validation accepts the registered extension type.
        ws_doc = {
            "version": 1,
            "active": "t1",
            "tabs": [
                {
                    "id": "t1",
                    "name": "Cal",
                    "widgets": [
                        {
                            "id": "m1",
                            "type": "rom3d",
                            "title": "Ignition High Octane",
                            "ids": ["ign_high_oct"],
                            "x": 0,
                            "y": 0,
                            "w": 16,
                            "h": 12,
                            "options": {"mapId": "ign_high_oct"},
                        }
                    ],
                }
            ],
        }
        ws = Workspace.from_dict(ws_doc, registry=registry)
        self.assertEqual(ws.tabs[0].widgets[0].type, "rom3d")
        # Default registry without the extension rejects it cleanly.
        with self.assertRaises(ValueError):
            Workspace.from_dict(ws_doc)

    def test_dock_and_menu_registries_order_and_merge(self):
        docks = default_dock_registry()
        self.assertTrue(docks.has("channels"))
        docks.register(
            DockSpec(
                dock_id="rom_tree",
                title="ROM Tables",
                side="left",
                default_width=264,
                order=5,
            )
        )
        self.assertEqual([d.dock_id for d in docks.all("left")], ["rom_tree", "channels"])
        self.assertEqual(docks.clamp_width("channels", 100), 180)
        self.assertEqual(docks.clamp_width("channels", 999), 580)

        menus = MenuRegistry()
        menus.register(
            MenuContribution(
                menu_id="tools",
                title="Tools",
                order=40,
                items=(MenuItemSpec("virtuals", "Virtual Parameters", order=20),),
            )
        )
        menus.register(
            MenuContribution(
                menu_id="tools",
                title="Tools",
                order=40,
                items=(MenuItemSpec("colors", "Channel Colors", order=10),),
            )
        )
        self.assertEqual(
            [item.item_id for item in menus.items_for("tools")],
            ["colors", "virtuals"],
        )


class WorkspaceSerializationTest(unittest.TestCase):
    def test_json_round_trip_and_empty_workspace(self):
        empty = Workspace(tabs=(), active_tab_id=None)
        self.assertTrue(empty.is_empty)
        self.assertIsNone(empty.active_tab)
        reloaded = Workspace.from_json(empty.to_json())
        self.assertEqual(reloaded, empty)

        tab = TabSpec(
            id="t1",
            name="Main",
            widgets=(
                _w("w1", "instrument", 0, 0, 4, 3, ("rpm",), {"face": "history"}),
                _w(
                    "w2",
                    "bars",
                    4,
                    0,
                    8,
                    6,
                    ("maf_b1", "maf_b2"),
                    {"orientation": "vertical", "scaleMode": "fixed", "min": 0.0, "max": 5.0},
                ),
            ),
        )
        ws = Workspace(active_tab_id="t1", tabs=(tab,), color_mode="all", colors={"rpm": "cyan"})
        self.assertEqual(Workspace.from_json(ws.to_json()), ws)

        preset = SessionPreset(id="p1", name="Mine", workspace=ws, description="Saved")
        self.assertEqual(SessionPreset.from_dict(preset.to_dict()), preset)

    def test_validation_rejects_overlaps_oob_and_bad_active(self):
        bad_overlap = {
            "version": 1,
            "active": "t1",
            "tabs": [
                {
                    "id": "t1",
                    "name": "Overlap",
                    "widgets": [
                        _w("a", "instrument", 0, 0, 4, 3).to_dict(),
                        _w("b", "instrument", 3, 2, 4, 3).to_dict(),
                    ],
                }
            ],
        }
        with self.assertRaises(ValueError):
            Workspace.from_dict(bad_overlap)

        bad_oob = {
            "version": 1,
            "active": "t1",
            "tabs": [
                {
                    "id": "t1",
                    "name": "OOB",
                    "widgets": [_w("a", "plot", 105, 0, 10, 5).to_dict()],
                }
            ],
        }
        with self.assertRaises(ValueError):
            Workspace.from_dict(bad_oob)

        bad_active = {
            "version": 1,
            "active": "missing",
            "tabs": [{"id": "t1", "name": "Tab", "widgets": []}],
        }
        with self.assertRaises(ValueError):
            Workspace.from_dict(bad_active)


class GridSolverTest(unittest.TestCase):
    def test_find_free_rect_and_grid_cols(self):
        widgets = (_w("a", "instrument", 0, 0, 14, 3), _w("b", "instrument", 14, 0, 14, 3))
        self.assertEqual(grid_cols_for(widgets), GRID_COLS)
        rect = find_free_rect(widgets, 4, 3)
        self.assertEqual(rect, GridRect(0, 3, 4, 3))
        # Explicit start in horizontal overscroll (> 28 cols) is honored up to 112.
        wide = find_free_rect(widgets, 8, 3, start=(30, 0))
        self.assertEqual(wide, GridRect(30, 0, 8, 3))
        self.assertEqual(grid_cols_for((*widgets, _w("c", "plot", 30, 0, 8, 3))), 38)

    def test_resize_push_right_into_overscroll_and_bounds_refusal(self):
        w1 = _w("a", "plot", 0, 0, 14, 6)
        w2 = _w("b", "table", 14, 0, 14, 6)
        widgets = (w1, w2)
        initial = {w.id: w.rect for w in widgets}

        # Growing w1 pushes w2 past 28 into horizontal overscroll.
        resized = compute_resize_layout(w1, 20, 6, initial, widgets)
        self.assertIsNotNone(resized)
        assert resized is not None
        _assert_layout_valid(self, resized)
        self.assertEqual(resized["a"], GridRect(0, 0, 20, 6))
        self.assertEqual(resized["b"], GridRect(20, 0, 14, 6))

        # Pushing beyond MAX_COLS (112) fails cleanly.
        at_edge = (_w("a", "plot", 0, 0, 60, 6), _w("b", "table", 60, 0, 52, 6))
        edge_init = {w.id: w.rect for w in at_edge}
        self.assertIsNone(compute_resize_layout(at_edge[0], 65, 6, edge_init, at_edge))

    def test_resize_shrink_snaps_right_and_bottom_neighbors_back(self):
        # Horizontal shrink pulls adjacent right neighbor left; bottom widget wider than
        # the shrunk width stays blocked by the shifted right neighbor.
        w1 = _w("a", "plot", 0, 0, 14, 8)
        w_right = _w("b", "table", 14, 0, 10, 8)
        w_below = _w("c", "bars", 0, 8, 10, 6)
        widgets = (w1, w_right, w_below)
        initial = {w.id: w.rect for w in widgets}

        shrunk = compute_resize_layout(w1, 10, 5, initial, widgets)
        self.assertIsNotNone(shrunk)
        assert shrunk is not None
        _assert_layout_valid(self, shrunk)
        self.assertEqual(shrunk["a"], GridRect(0, 0, 10, 5))
        self.assertEqual(shrunk["b"], GridRect(10, 0, 10, 8))
        self.assertEqual(shrunk["c"], GridRect(0, 5, 10, 6))

        # When the lower widget spans columns 0..14, b at x=10 blocks pull-up.
        w_wide_below = _w("c", "bars", 0, 8, 14, 6)
        widgets2 = (w1, w_right, w_wide_below)
        init2 = {w.id: w.rect for w in widgets2}
        shrunk2 = compute_resize_layout(w1, 10, 5, init2, widgets2)
        self.assertIsNotNone(shrunk2)
        assert shrunk2 is not None
        _assert_layout_valid(self, shrunk2)
        self.assertEqual(shrunk2["b"], GridRect(10, 0, 10, 8))
        self.assertEqual(shrunk2["c"], GridRect(0, 8, 14, 6))

    def test_resize_enforces_min_dimensions_and_pushes_down(self):
        w1 = _w("a", "instrument", 0, 0, 4, 3)
        w2 = _w("b", "table", 0, 3, 10, 6)
        widgets = (w1, w2)
        initial = {w.id: w.rect for w in widgets}

        # Compact widget clamps width to 3, height to 3.
        tiny = compute_resize_layout(w1, 1, 1, initial, widgets)
        assert tiny is not None
        self.assertEqual(tiny["a"], GridRect(0, 0, 3, 3))

        # Vertical growth pushes lower neighbor downward.
        tall = compute_resize_layout(w1, 4, 7, initial, widgets)
        assert tall is not None
        _assert_layout_valid(self, tall)
        self.assertEqual(tall["a"], GridRect(0, 0, 4, 7))
        self.assertEqual(tall["b"], GridRect(0, 7, 10, 6))

    def test_swap_all_four_cases(self):
        # 1. Touching horizontally, different widths.
        a = _w("a", "plot", 0, 3, 18, 9)
        b = _w("b", "table", 18, 3, 10, 9)
        init = {a.id: a.rect, b.id: b.rect}
        res = compute_swap_layout(a, b, init, (a, b))
        assert res is not None
        _assert_layout_valid(self, res)
        self.assertEqual(res["b"], GridRect(0, 3, 10, 9))
        self.assertEqual(res["a"], GridRect(10, 3, 18, 9))

        # 2. Touching vertically, different heights.
        top = _w("top", "table", 0, 0, 10, 9)
        bot = _w("bot", "bars", 0, 9, 10, 6)
        init2 = {top.id: top.rect, bot.id: bot.rect}
        res2 = compute_swap_layout(top, bot, init2, (top, bot))
        assert res2 is not None
        _assert_layout_valid(self, res2)
        self.assertEqual(res2["bot"], GridRect(0, 0, 10, 6))
        self.assertEqual(res2["top"], GridRect(0, 6, 10, 9))

        # 3. Identical dimensions, non-adjacent.
        i1 = _w("i1", "instrument", 0, 0, 4, 3)
        i2 = _w("i2", "instrument", 16, 0, 4, 3)
        init3 = {i1.id: i1.rect, i2.id: i2.rect}
        res3 = compute_swap_layout(i1, i2, init3, (i1, i2))
        assert res3 is not None
        _assert_layout_valid(self, res3)
        self.assertEqual(res3["i1"], GridRect(16, 0, 4, 3))
        self.assertEqual(res3["i2"], GridRect(0, 0, 4, 3))

        # 4. General swap of different sizes with third widget pushed down.
        big = _w("big", "plot", 0, 0, 16, 8)
        small = _w("small", "instrument", 20, 0, 4, 3)
        under = _w("under", "table", 16, 3, 12, 6)
        widgets4 = (big, small, under)
        init4 = {w.id: w.rect for w in widgets4}
        res4 = compute_swap_layout(big, small, init4, widgets4)
        self.assertIsNotNone(res4)
        assert res4 is not None
        _assert_layout_valid(self, res4)

    def test_move_pushes_down_and_clamps_to_bounds(self):
        a = _w("a", "instrument", 0, 0, 4, 3)
        b = _w("b", "table", 4, 0, 10, 6)
        init = {a.id: a.rect, b.id: b.rect}
        moved = compute_move_layout(a, 6, 0, init, (a, b))
        self.assertIsNotNone(moved)
        assert moved is not None
        _assert_layout_valid(self, moved)
        self.assertEqual(moved["a"], GridRect(6, 0, 4, 3))
        self.assertEqual(moved["b"], GridRect(4, 3, 10, 6))

    def test_plot_pane_resolution_groups_by_unit_and_preserves_custom_panes(self):
        catalog = ChannelCatalog(demo_channels())
        grouped = group_ids_by_unit(("coolant_temp_c", "engine_rpm", "intake_air_temp_c"), catalog)
        self.assertEqual(
            grouped,
            [["coolant_temp_c", "intake_air_temp_c"], ["engine_rpm"]],
        )

        plot = _w(
            "p1",
            "plot",
            0,
            0,
            14,
            8,
            ids=("coolant_temp_c", "intake_air_temp_c", "engine_rpm", "battery_v"),
            opts={"panes": [["coolant_temp_c"], ["engine_rpm"]]},
        )
        panes = resolve_plot_panes(plot, catalog)
        # intake_air_temp_c shares unit 'degC' with coolant_temp_c; battery_v ('V') adds a pane.
        self.assertEqual(
            panes,
            [["coolant_temp_c", "intake_air_temp_c"], ["engine_rpm"], ["battery_v"]],
        )

    def test_alert_range_rules_and_alert_mode_workspace_round_trip(self):
        legacy_widget = _w(
            "w-legacy",
            "instrument",
            0,
            0,
            4,
            3,
            ("afr",),
            {
                "face": "history",
                "alerts": [{"channel": "afr", "op": ">", "value": "15.5"}],
            },
        )
        self.assertEqual(legacy_widget.alert_mode, "any")

        range_widget = _w(
            "w-range",
            "plot",
            4,
            0,
            12,
            8,
            ("afr", "engine_rpm"),
            {
                "alerts": [
                    {"channel": "afr", "op": "between", "value": "15.5", "value_max": "30"},
                    {"channel": "engine_rpm", "op": "outside", "value": "600", "value_max": "6500"},
                ],
                "alert_mode": "all",
            },
        )
        ws = Workspace(
            active_tab_id="t1",
            tabs=(TabSpec(id="t1", name="Alerts", widgets=(legacy_widget, range_widget)),),
        )
        reloaded = Workspace.from_json(ws.to_json())
        self.assertEqual(reloaded, ws)

        reloaded_legacy = reloaded.tabs[0].widgets[0]
        reloaded_range = reloaded.tabs[0].widgets[1]
        self.assertEqual(reloaded_legacy.alert_mode, "any")
        self.assertEqual(reloaded_range.alert_mode, "all")
        self.assertEqual(
            reloaded_range.alerts,
            (
                AlertRule("afr", "between", "15.5", "30"),
                AlertRule("engine_rpm", "outside", "600", "6500"),
            ),
        )

        # Invalid alert_mode and inverted ranges sanitize cleanly on load.
        raw_doc = ws.to_dict()
        raw_doc["tabs"][0]["widgets"][1]["options"]["alert_mode"] = "bogus"
        raw_doc["tabs"][0]["widgets"][1]["options"]["alerts"].append(
            {"channel": "afr", "op": "between", "value": "30", "value_max": "15.5"}
        )
        sanitized = Workspace.from_dict(raw_doc)
        w_san = sanitized.tabs[0].widgets[1]
        self.assertEqual(w_san.alert_mode, "any")
        self.assertEqual(len(w_san.alerts), 2)

    def test_instrument_and_scale_face_sanitization(self):
        self.assertEqual(
            sanitize_widget_options("instrument", {"face": "plain", "sparkline": False}),
            {"face": "plain", "sparkline": False},
        )
        self.assertEqual(
            sanitize_widget_options("instrument", {"face": "history"})["face"], "history"
        )
        self.assertEqual(sanitize_widget_options("instrument", {})["face"], "history")
        self.assertEqual(
            sanitize_widget_options("instrument", {"face": "bogus"})["face"], "history"
        )
        self.assertEqual(
            sanitize_widget_options("instrument", {"face": "scale"})["face"], "history"
        )

        self.assertEqual(sanitize_widget_options("scale", {})["face"], "scale")
        self.assertEqual(sanitize_widget_options("scale", {"face": "scale"})["face"], "scale")
        self.assertEqual(sanitize_widget_options("scale", {"face": "plain"})["face"], "scale")
        self.assertEqual(sanitize_widget_options("scale", {"face": "history"})["face"], "scale")
        self.assertEqual(sanitize_widget_options("scale", {"face": "bogus"})["face"], "scale")

        ws_doc = {
            "version": 1,
            "active": "t-plain",
            "tabs": [
                {
                    "id": "t-plain",
                    "name": "Plain",
                    "widgets": [
                        _w(
                            "w-plain",
                            "instrument",
                            0,
                            0,
                            6,
                            4,
                            ("engine_rpm",),
                            {"face": "plain", "sparkline": False},
                        ).to_dict(),
                        _w(
                            "w-bad",
                            "instrument",
                            6,
                            0,
                            6,
                            4,
                            ("throttle_pct",),
                            {"face": "unknown"},
                        ).to_dict(),
                    ],
                }
            ],
            "colorMode": "significant",
            "colors": {},
            "virtuals": [],
        }
        loaded = Workspace.from_dict(ws_doc)
        reloaded = Workspace.from_json(loaded.to_json())
        by_id = {w.id: w for w in reloaded.tabs[0].widgets}
        self.assertEqual(by_id["w-plain"].options["face"], "plain")
        self.assertFalse(by_id["w-plain"].options["sparkline"])
        self.assertEqual(by_id["w-bad"].options["face"], "history")


if __name__ == "__main__":
    unittest.main()
