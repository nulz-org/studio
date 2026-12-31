import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from nulz import presets, settings
from nulz.workspace import SessionPreset, TabSpec, WidgetSpec, Workspace

CATALOG = ("rpm", "speed", "load", "gear", "stft_b1")
DEFAULT_HERO = ("rpm", "speed", "load")


def load(path):
    return settings.load(path, catalog=CATALOG, default_hero=DEFAULT_HERO)


class DefaultPathTest(unittest.TestCase):
    def test_macos_uses_application_support(self):
        path = settings.default_path(
            "nulz",
            "nulz",
            platform="darwin",
            environ={"HOME": "/Users/operator"},
        )
        self.assertEqual(
            path,
            Path("/Users/operator/Library/Application Support/nulz/settings.json"),
        )

    def test_windows_uses_the_roaming_profile(self):
        path = settings.default_path(
            "nulz",
            "nulz",
            platform="win32",
            environ={"HOME": "/home/operator", "APPDATA": "/profile/Roaming"},
        )
        self.assertEqual(
            path,
            Path("/profile/Roaming/nulz/settings.json"),
        )

    def test_windows_without_appdata_falls_back_to_the_home_profile(self):
        path = settings.default_path(
            "nulz",
            "nulz",
            platform="win32",
            environ={"HOME": "/home/operator"},
        )
        self.assertEqual(
            path,
            Path("/home/operator/AppData/Roaming/nulz/settings.json"),
        )

    def test_other_platforms_follow_the_xdg_directory(self):
        explicit = settings.default_path(
            "nulz",
            "nulz",
            platform="linux",
            environ={"HOME": "/home/operator", "XDG_CONFIG_HOME": "/cfg"},
        )
        implicit = settings.default_path(
            "nulz",
            "nulz",
            platform="linux",
            environ={"HOME": "/home/operator"},
        )
        self.assertEqual(explicit, Path("/cfg/nulz/settings.json"))
        self.assertEqual(
            implicit,
            Path("/home/operator/.config/nulz/settings.json"),
        )


class NormalizeTest(unittest.TestCase):
    def test_hero_keys_keep_their_order_once_each(self):
        self.assertEqual(
            settings.normalize_hero(
                ["gear", "rpm", "gear", "unknown", 7, "load"],
                CATALOG,
            ),
            ("gear", "rpm", "load"),
        )

    def test_hero_keys_stop_at_the_limit(self):
        self.assertEqual(
            settings.normalize_hero(CATALOG, CATALOG, limit=2),
            ("rpm", "speed"),
        )

    def test_documents_of_any_shape_give_the_defaults(self):
        for document in (None, [], "dark", 4, {"theme": 1, "hero": "rpm"}):
            with self.subTest(document=document):
                self.assertEqual(
                    settings.normalize(
                        document,
                        catalog=CATALOG,
                        default_hero=DEFAULT_HERO,
                    ),
                    settings.Settings("dark", DEFAULT_HERO),
                )

    def test_an_empty_hero_list_is_a_choice_and_stays_empty(self):
        self.assertEqual(
            settings.normalize(
                {"theme": "day", "hero": []},
                catalog=CATALOG,
                default_hero=DEFAULT_HERO,
            ),
            settings.Settings("day", ()),
        )

    def test_legacy_v1_light_theme_migrates_to_day(self):
        result = settings.normalize(
            {"version": 1, "theme": "light", "hero": ["rpm"]},
            catalog=CATALOG,
            default_hero=DEFAULT_HERO,
        )
        self.assertEqual(result.theme, "day")
        self.assertEqual(result.hero, ("rpm",))
        self.assertIsNone(result.workspace)

    def test_an_unknown_theme_falls_back_to_dark(self):
        result = settings.normalize(
            {"theme": "sepia", "hero": ["load"]},
            catalog=CATALOG,
            default_hero=DEFAULT_HERO,
        )
        self.assertEqual(result, settings.Settings("dark", ("load",)))

    def test_the_timer_bar_is_hidden_unless_stored_as_shown(self):
        self.assertFalse(settings.Settings().timer)
        for stored, shown in (
            (True, True),
            (False, False),
            ("yes", False),
            (1, False),
            (None, False),
        ):
            with self.subTest(stored=stored):
                result = settings.normalize(
                    {"timer": stored},
                    catalog=CATALOG,
                    default_hero=DEFAULT_HERO,
                )
                self.assertIs(result.timer, shown)

    def test_legacy_page_resend_key_is_ignored(self):
        result = settings.normalize(
            {"page_resend": False},
            catalog=CATALOG,
            default_hero=DEFAULT_HERO,
        )
        self.assertFalse(hasattr(result, "page_resend"))

    def test_raw_trc_recording_is_off_unless_stored_as_on(self):
        self.assertFalse(settings.Settings().record_trc)
        for stored, enabled in (
            (True, True),
            (False, False),
            ("yes", False),
            (1, False),
            (None, False),
        ):
            with self.subTest(stored=stored):
                result = settings.normalize(
                    {"record_trc": stored},
                    catalog=CATALOG,
                    default_hero=DEFAULT_HERO,
                )
                self.assertIs(result.record_trc, enabled)

    def test_ui_rate_accepts_allowed_values_and_rejects_others(self):
        for rate in settings.UI_RATES:
            result = settings.normalize({"ui_rate": rate})
            self.assertEqual(result.ui_rate, rate)
        for bad in (0, 15, 120, True, "60", None):
            result = settings.normalize({"ui_rate": bad})
            self.assertEqual(result.ui_rate, settings.DEFAULT_UI_RATE)

    def test_dock_widths_clamp_to_valid_bounds(self):
        result = settings.normalize(
            {"dock_widths": {"channels": 900, "rom_tree": 50, "bad": "200", "ack": 300}}
        )
        self.assertEqual(result.dock_widths["channels"], 580)
        self.assertEqual(result.dock_widths["rom_tree"], 180)
        self.assertNotIn("bad", result.dock_widths)
        self.assertNotIn("ack", result.dock_widths)

    def test_legacy_feed_key_in_settings_file_is_ignored(self):
        parsed = settings.normalize(
            {
                "version": 2,
                "theme": "day",
                "feed": {"enabled": True, "host": "127.0.0.1", "port": 47809},
            }
        )
        self.assertEqual(parsed.theme, "day")
        doc = settings.to_document(parsed)
        self.assertNotIn("feed", doc)

    def test_can_bus_and_connection_flags_are_never_persisted(self):
        injected = {
            "version": 2,
            "theme": "day",
            "channel": "PCAN_USBBUS2",
            "can_id": "0x6F0",
            "bitrate": 500000,
            "ack": True,
            "listen_only": False,
            "demo": True,
            "auto": True,
            "trc": "capture.trc",
        }
        parsed = settings.normalize(injected)
        doc = settings.to_document(parsed)
        self.assertEqual(doc["theme"], "day")
        for forbidden in settings.FORBIDDEN_PERSISTED_KEYS:
            self.assertNotIn(forbidden, doc)

    def test_connection_preferences_round_trip_without_vprog_or_demo(self):
        parsed = settings.normalize(
            {
                "version": 2,
                "connection": {
                    "provider_id": "sm2",
                    "interface": "can",
                    "channel": "128:3",
                    "channel_label": "Scanmatik 2 / 2 Pro (USB 128:3)",
                    "bitrate": 500000,
                    "listen_only": True,
                    "options": {
                        "can_pins": "3/11",
                        "termination_120_ohm": False,
                        "kline_pins": "7",
                        "vprog": 16000,
                        "prog_voltage": 16000,
                        "programming_voltage_mv": 16000,
                        "demo": True,
                    },
                    "ack": True,
                    "demo": True,
                },
            }
        )
        self.assertEqual(parsed.connection.provider_id, "sm2")
        self.assertEqual(parsed.connection.interface, "can")
        self.assertEqual(parsed.connection.channel, "128:3")
        self.assertEqual(parsed.connection.channel_label, "Scanmatik 2 / 2 Pro (USB 128:3)")
        self.assertEqual(parsed.connection.bitrate, 500000)
        self.assertTrue(parsed.connection.listen_only)
        self.assertEqual(
            parsed.connection.options,
            {"can_pins": "3/11", "termination_120_ohm": False, "kline_pins": "7"},
        )
        doc = settings.to_document(parsed)
        self.assertEqual(
            doc["connection"],
            {
                "provider_id": "sm2",
                "interface": "can",
                "channel": "128:3",
                "channel_label": "Scanmatik 2 / 2 Pro (USB 128:3)",
                "bitrate": 500000,
                "listen_only": True,
                "options": {
                    "can_pins": "3/11",
                    "termination_120_ohm": False,
                    "kline_pins": "7",
                },
                "connect_mode": "can",
                "connect_target_id": "",
            },
        )
        self.assertNotIn("ack", doc["connection"])
        self.assertNotIn("demo", doc["connection"])
        self.assertNotIn("vprog", doc["connection"]["options"])
        self.assertNotIn("programming_voltage_mv", doc["connection"]["options"])

    def test_connection_migrates_legacy_kline_and_isotp_protocols(self):
        from nulz.model import format_bitrate_label, is_valid_live_can_bitrate

        # Shared CAN bitrate predicate & non-truncating label formatter.
        self.assertTrue(is_valid_live_can_bitrate(33_333))
        self.assertTrue(is_valid_live_can_bitrate(83_333))
        self.assertFalse(is_valid_live_can_bitrate(10_400))
        self.assertFalse(is_valid_live_can_bitrate(38_400))
        self.assertFalse(is_valid_live_can_bitrate(57_600))
        self.assertEqual(format_bitrate_label(500_000), "500 kbit/s")
        self.assertEqual(format_bitrate_label(33_333), "33.333 kbit/s")
        self.assertEqual(format_bitrate_label(33_333, can_unit="kbps"), "33.333 kbps")
        self.assertEqual(format_bitrate_label(10_400), "10400 baud")

        # CAN providers drop stale K-Line baud rates and J2534/SM2 K-Line protocols migrate to CAN.
        for pid, legacy_iface, legacy_br in (
            ("j2534", "iso14230", 10400),
            ("j2534", "iso9141", 4800),
            ("j2534", "can", 57600),
            ("j2534", "", 10400),
            ("sm2", "iso14230", 57600),
            ("sm2", "iso9141", 10400),
            ("sm2", "can", 10400),
            ("gs_usb", "can", 10400),
            ("gs_usb", "can", 57600),
            ("python-can", "pcan", 4800),
            ("python-can", "socketcan", 38400),
            ("", "pcan", 10400),
        ):
            parsed = settings.normalize(
                {
                    "version": 2,
                    "connection": {
                        "provider_id": pid,
                        "interface": legacy_iface,
                        "channel": "fake",
                        "bitrate": legacy_br,
                    },
                }
            )
            self.assertEqual(parsed.connection.provider_id, pid)
            expected_iface = "can" if pid in {"j2534", "sm2"} and legacy_iface else legacy_iface
            self.assertEqual(parsed.connection.interface, expected_iface)
            self.assertEqual(parsed.connection.bitrate, 0)

        # Valid low-speed CAN bitrate (e.g. 33333 SW-CAN) is preserved across CAN providers.
        for pid, iface in (("gs_usb", "can"), ("python-can", "pcan"), ("sm2", "can")):
            parsed_sw = settings.normalize(
                {
                    "version": 2,
                    "connection": {
                        "provider_id": pid,
                        "interface": iface,
                        "channel": "fake",
                        "bitrate": 33333,
                    },
                }
            )
            self.assertEqual(parsed_sw.connection.bitrate, 33333)

        # J2534/SM2 iso15765 migrates to CAN while preserving valid CAN bitrates.
        for pid in ("j2534", "sm2"):
            parsed = settings.normalize(
                {
                    "version": 2,
                    "connection": {
                        "provider_id": pid,
                        "interface": "iso15765",
                        "channel": "fake",
                        "bitrate": 250000,
                    },
                }
            )
            self.assertEqual(parsed.connection.interface, "can")
            self.assertEqual(parsed.connection.bitrate, 250000)

        # Serial K-Line sub-protocols normalize to canonical "kline" and preserve K-Line baud.
        for legacy_sk_iface in ("iso9141", "iso14230", "ssm", "kwp2000"):
            parsed_sk = settings.normalize(
                {
                    "version": 2,
                    "connection": {
                        "provider_id": "serial-kline",
                        "interface": legacy_sk_iface,
                        "channel": "/dev/ttyUSB0",
                        "bitrate": 4800,
                    },
                }
            )
            self.assertEqual(parsed_sk.connection.interface, "kline")
            self.assertEqual(parsed_sk.connection.bitrate, 4800)

    def test_effective_workspace_uses_builtin_preset_only_when_none(self):
        default_ws = settings.effective_workspace(settings.Settings())
        self.assertEqual(len(default_ws.tabs), len(presets.default_workspace().tabs))
        empty_ws = Workspace(tabs=(), active_tab_id=None)
        self.assertEqual(
            settings.effective_workspace(settings.Settings(workspace=empty_ws)),
            empty_ws,
        )


class FileTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.directory = Path(directory.name)

    def test_a_missing_file_gives_the_defaults(self):
        self.assertEqual(
            load(self.directory / "absent.json"),
            settings.Settings("dark", DEFAULT_HERO),
        )

    def test_no_path_gives_the_defaults(self):
        self.assertEqual(load(None), settings.Settings("dark", DEFAULT_HERO))

    def test_a_damaged_file_gives_the_defaults(self):
        path = self.directory / "settings.json"
        path.write_text("{ not json", encoding="utf-8")
        self.assertEqual(load(path), settings.Settings("dark", DEFAULT_HERO))

    def test_saved_v2_settings_round_trip_workspace_and_presets(self):
        path = self.directory / "nested" / "settings.json"
        custom_ws = Workspace(
            active_tab_id="tab-1",
            tabs=(
                TabSpec(
                    id="tab-1",
                    name="Track",
                    widgets=(
                        WidgetSpec(
                            id="w-1",
                            type="instrument",
                            title="Engine speed",
                            ids=("rpm",),
                            x=0,
                            y=0,
                            w=4,
                            h=3,
                            options={"face": "history"},
                        ),
                    ),
                ),
            ),
            color_mode="plots",
            colors={"rpm": "#50d934"},
            virtuals=presets.default_virtuals()[:1],
        )
        saved_preset = SessionPreset(
            id="preset-track",
            name="Track Day",
            workspace=custom_ws,
            description="Minimal track setup",
        )
        chosen = settings.Settings(
            theme="day",
            hero=("gear", "rpm"),
            timer=True,
            record_trc=True,
            ui_rate=60,
            dock_widths={"channels": 310},
            workspace=custom_ws,
            presets=(saved_preset,),
        )

        self.assertEqual(settings.save(path, chosen), path)
        self.assertEqual(load(path), chosen)

        document = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual(document["version"], settings.SETTINGS_VERSION)
        self.assertEqual(document["theme"], "day")
        self.assertEqual(document["ui_rate"], 60)
        self.assertEqual(document["dock_widths"], {"channels": 310})
        self.assertEqual(document["workspace"]["active"], "tab-1")
        self.assertEqual(len(document["presets"]), 1)
        for forbidden in settings.FORBIDDEN_PERSISTED_KEYS:
            self.assertNotIn(forbidden, document)

    def test_saving_empty_workspace_persists_empty_not_none(self):
        path = self.directory / "settings.json"
        empty = Workspace(tabs=(), active_tab_id=None)
        chosen = settings.Settings(workspace=empty)
        settings.save(path, chosen)
        reloaded = settings.load(path)
        self.assertIsNotNone(reloaded.workspace)
        assert reloaded.workspace is not None
        self.assertTrue(reloaded.workspace.is_empty)

    def test_corrupt_workspace_inside_valid_settings_falls_back_cleanly(self):
        path = self.directory / "settings.json"
        path.write_text(
            json.dumps(
                {
                    "version": 2,
                    "theme": "day",
                    "ui_rate": 30,
                    "workspace": {"version": 999, "tabs": "broken"},
                }
            ),
            encoding="utf-8",
        )
        loaded = settings.load(path)
        self.assertEqual(loaded.theme, "day")
        self.assertEqual(loaded.ui_rate, 30)
        self.assertIsNone(loaded.workspace)

    def test_saving_leaves_no_temporary_file(self):
        path = self.directory / "settings.json"
        settings.save(path, settings.Settings("dark", ("rpm",)))
        settings.save(path, settings.Settings("day", ()))
        self.assertEqual(
            sorted(item.name for item in self.directory.iterdir()),
            ["settings.json"],
        )

    def test_a_failed_write_keeps_the_previous_file(self):
        path = self.directory / "settings.json"
        previous = settings.Settings("day", ("rpm",))
        settings.save(path, previous)

        with (
            mock.patch.object(
                settings.os,
                "replace",
                side_effect=OSError("disk full"),
            ),
            self.assertRaises(OSError),
        ):
            settings.save(path, settings.Settings("dark", ("gear",)))

        self.assertEqual(load(path), previous)
        self.assertEqual(
            sorted(item.name for item in self.directory.iterdir()),
            ["settings.json"],
        )

    def test_ui_scale_sound_effects_and_agent_profiles_round_trip(self):
        path = self.directory / "settings.json"
        saved = settings.Settings(
            ui_scale=1.25,
            sound_effects=False,
            agent=settings.AgentSettings(
                engine="codex",
                model="gpt-5.4",
                effort="high",
                desktop_notifications=False,
                engine_profiles={
                    "codex": {
                        "model": "gpt-5.4",
                        "effort": "high",
                        "fast": True,
                        "model_parameters": {},
                    },
                    "claude": {
                        "model": "claude-sonnet-4-6",
                        "effort": "medium",
                        "fast": False,
                        "model_parameters": {},
                    },
                },
            ),
        )
        settings.save(path, saved)
        loaded = settings.load(path)
        self.assertAlmostEqual(loaded.ui_scale, 1.25)
        self.assertFalse(loaded.sound_effects)
        self.assertFalse(loaded.agent.desktop_notifications)
        self.assertEqual(loaded.agent.engine_profiles["claude"]["model"], "claude-sonnet-4-6")
        self.assertEqual(loaded.agent.engine_profiles["codex"]["fast"], True)
        # Out-of-range or invalid ui_scale falls back safely to 1.0.
        self.assertEqual(settings.normalize_ui_scale("bad"), 1.0)
        self.assertEqual(settings.normalize_ui_scale(0.5), 1.0)
        self.assertEqual(settings.normalize_ui_scale(2.5), 1.0)

    def test_update_preferences_round_trip_and_normalize_invalid_values(self):
        path = self.directory / "settings.json"
        saved = settings.Settings(
            auto_check_updates=False,
            update_channel="prerelease",
            skipped_version="v15.2.0-rc.1",
        )
        settings.save(path, saved)
        loaded = settings.load(path)
        self.assertFalse(loaded.auto_check_updates)
        self.assertEqual(loaded.update_channel, "prerelease")
        self.assertEqual(loaded.skipped_version, "15.2.0-rc.1")

        # Invalid values fall back safely to the active build's default channel.
        bad = settings.normalize(
            {
                "auto_check_updates": "yes",
                "update_channel": "nightly",
                "skipped_version": "not-a-semver",
            }
        )
        self.assertTrue(bad.auto_check_updates)
        self.assertEqual(bad.update_channel, settings.default_update_channel())
        self.assertFalse(bad.update_channel_explicit)
        self.assertEqual(bad.skipped_version, "")

    def test_prerelease_update_channel_policy_fresh_legacy_and_explicit_override(self):
        path = self.directory / "settings.json"

        # 1. Fresh configs follow build type (SemVer -rc.N and PEP 440 prereleases -> prerelease).
        for pre_ver in ("1.0.0-rc.1", "1.0.0-rc.27+dev.5", "1.0.0rc2", "1.2.0a1", "1.2.0.dev3"):
            with self.subTest(fresh_pre=pre_ver):
                fresh = settings.normalize({}, app_version=pre_ver)
                self.assertEqual(fresh.update_channel, "prerelease")
                self.assertFalse(fresh.update_channel_explicit)

        for stable_ver in ("1.0.0", "1.0.0+dev.5", "0.0.0", "1.0.0.post1"):
            with self.subTest(fresh_stable=stable_ver):
                fresh = settings.normalize({}, app_version=stable_ver)
                self.assertEqual(fresh.update_channel, "stable")
                self.assertFalse(fresh.update_channel_explicit)

        # 2. Legacy config with auto-written "stable" (no explicit flag) switches cleanly
        #    to "prerelease" on prerelease builds and stays "stable" on stable builds.
        path.write_text(json.dumps({"version": 2, "update_channel": "stable"}), encoding="utf-8")
        pre_from_legacy = settings.load(path, app_version="1.0.0-rc.28")
        self.assertEqual(pre_from_legacy.update_channel, "prerelease")
        self.assertFalse(pre_from_legacy.update_channel_explicit)
        stable_from_legacy = settings.load(path, app_version="1.0.0")
        self.assertEqual(stable_from_legacy.update_channel, "stable")
        self.assertFalse(stable_from_legacy.update_channel_explicit)

        # 3. Legacy config with manually opted-in "prerelease" preserves prerelease even on stable.
        path.write_text(
            json.dumps({"version": 2, "update_channel": "prerelease"}), encoding="utf-8"
        )
        legacy_opt_in = settings.load(path, app_version="1.0.0")
        self.assertEqual(legacy_opt_in.update_channel, "prerelease")
        self.assertTrue(legacy_opt_in.update_channel_explicit)

        # 4. Explicit user switch to "stable" on a prerelease build is persisted and respected.
        with mock.patch("nulz.__version__", "1.0.0-rc.28"):
            default_pre = settings.Settings()
            self.assertEqual(default_pre.update_channel, "prerelease")
            self.assertFalse(default_pre.update_channel_explicit)
            settings.save(path, default_pre)
            raw_auto = json.loads(path.read_text(encoding="utf-8"))
            self.assertEqual(raw_auto["update_channel"], "prerelease")
            self.assertIs(raw_auto["update_channel_explicit"], False)
            # Auto-written prerelease returns cleanly to stable upon upgrading to a stable build.
            upgraded = settings.load(path, app_version="1.0.0")
            self.assertEqual(upgraded.update_channel, "stable")
            self.assertFalse(upgraded.update_channel_explicit)

            opted_stable = settings.Settings(update_channel="stable", update_channel_explicit=True)
            settings.save(path, opted_stable)
            raw_explicit = json.loads(path.read_text(encoding="utf-8"))
            self.assertEqual(raw_explicit["update_channel"], "stable")
            self.assertIs(raw_explicit["update_channel_explicit"], True)
            reloaded_pre = settings.load(path, app_version="1.0.0-rc.29")
            self.assertEqual(reloaded_pre.update_channel, "stable")
            self.assertTrue(reloaded_pre.update_channel_explicit)

        # 5. Invalid channel with explicit=True fails closed to the build default.
        corrupt = settings.normalize(
            {"update_channel": "nightly", "update_channel_explicit": True},
            app_version="1.0.0-rc.28",
        )
        self.assertEqual(corrupt.update_channel, "prerelease")
        self.assertFalse(corrupt.update_channel_explicit)

    def test_auto_connect_defaults_false_and_round_trips(self):
        path = self.directory / "settings.json"
        self.assertFalse(settings.Settings().auto_connect)
        self.assertFalse(settings.normalize(None).auto_connect)
        self.assertFalse(settings.normalize({}).auto_connect)

        settings.save(path, settings.Settings(auto_connect=True))
        loaded = settings.load(path)
        self.assertTrue(loaded.auto_connect)
        document = json.loads(path.read_text(encoding="utf-8"))
        self.assertIs(document["auto_connect"], True)
        for forbidden in settings.FORBIDDEN_PERSISTED_KEYS:
            self.assertNotIn(forbidden, document)

        for raw in ("yes", "true", 1, 0, None, []):
            with self.subTest(raw=raw):
                self.assertFalse(settings.normalize({"auto_connect": raw}).auto_connect)

    def test_neutral_hero_and_unregistered_plugin_widgets_survive_settings_round_trip(self):
        path = self.directory / "settings.json"
        self.assertEqual(
            settings.normalize_hero(["rpm", "gear", "rpm", "ack", "speed"], None),
            ("rpm", "gear", "speed"),
        )
        custom_ws = Workspace(
            active_tab_id="tab-1",
            tabs=(
                TabSpec(
                    id="tab-1",
                    name="Custom",
                    widgets=(
                        WidgetSpec(
                            id="w-ui",
                            type="ext.ui_only_card",
                            title="UI Plugin Card",
                            ids=("rpm",),
                            x=0,
                            y=0,
                            w=6,
                            h=4,
                        ),
                    ),
                ),
            ),
        )
        preset = SessionPreset(id="p-ext", name="Plugin Preset", workspace=custom_ws)
        saved = settings.Settings(
            hero=("rpm", "coolant_temp_c"),
            workspace=custom_ws,
            presets=(preset,),
        )
        settings.save(path, saved)
        # Loading without catalog or plugin widget registry preserves hero, workspace, and presets.
        loaded = settings.load(path)
        self.assertEqual(loaded.hero, ("rpm", "coolant_temp_c"))
        self.assertIsNotNone(loaded.workspace)
        assert loaded.workspace is not None
        self.assertEqual(loaded.workspace.tabs[0].widgets[0].type, "ext.ui_only_card")
        self.assertEqual(len(loaded.presets), 1)
        self.assertEqual(loaded.presets[0].workspace.tabs[0].widgets[0].type, "ext.ui_only_card")

    def test_enabled_plugins_and_plugin_settings_round_trip_and_strip_forbidden_keys(self):
        path = self.directory / "settings.json"
        dbc_path = str(self.directory / "bus.dbc")
        saved = settings.Settings(
            enabled_plugins=("oem.subaru", "ext.dbc_can"),
            disabled_plugins=("ext.unused",),
            plugin_settings={
                "oem.subaru": {"polling_mode": "fast", "sample_rate": 20},
                "ext.dbc_can": {"dbc_files": [dbc_path]},
            },
        )
        settings.save(path, saved)
        loaded = settings.load(path)
        self.assertEqual(loaded.enabled_plugins, ("oem.subaru", "ext.dbc_can"))
        self.assertEqual(loaded.disabled_plugins, ("ext.unused",))
        self.assertEqual(
            loaded.plugin_settings["oem.subaru"],
            {"polling_mode": "fast", "sample_rate": 20},
        )
        self.assertEqual(
            loaded.plugin_settings["ext.dbc_can"],
            {"dbc_files": [dbc_path]},
        )

        # Normalization drops core.workbench and forbidden CAN transport keys inside
        # plugin_settings.
        normalized = settings.normalize(
            {
                "enabled_plugins": ["core.workbench", "oem.subaru", "oem.subaru", "bad id!"],
                "plugin_settings": {
                    "oem.subaru": {
                        "channel": "PCAN_USBBUS1",
                        "bitrate": 500000,
                        "ok_flag": True,
                        "nested": {"ack": True, "safe": "yes"},
                    }
                },
            }
        )
        self.assertEqual(normalized.enabled_plugins, ("oem.subaru",))
        self.assertEqual(
            normalized.plugin_settings["oem.subaru"],
            {"ok_flag": True, "nested": {"safe": "yes"}},
        )

    def test_log_level_normalization_round_trip_and_fast_reader(self):
        self.assertEqual(settings.Settings().log_level, "info")
        self.assertEqual(settings.normalize_log_level("DEBUG"), "debug")
        self.assertEqual(settings.normalize_log_level(" warn "), "warning")
        self.assertEqual(settings.normalize_log_level("Error"), "error")
        self.assertEqual(settings.normalize_log_level("trace"), "info")
        self.assertEqual(settings.normalize_log_level(123), "info")

        path = self.directory / "settings.json"
        self.assertEqual(settings.read_log_level(path), "info")
        for level in ("debug", "info", "warning", "error"):
            settings.save(path, settings.Settings(log_level=level))
            self.assertEqual(settings.read_log_level(path), level)
            loaded = settings.load(path)
            self.assertEqual(loaded.log_level, level)
            self.assertEqual(settings.to_document(loaded)["log_level"], level)

        path.write_text("{broken json", encoding="utf-8")
        self.assertEqual(settings.read_log_level(path), "info")
        path.write_text("[]", encoding="utf-8")
        self.assertEqual(settings.read_log_level(path), "info")

    def test_logger_xml_path_normalization_and_round_trip(self):
        self.assertEqual(settings.Settings().logger_xml_path, "")
        path = self.directory / "settings.json"
        xml_path = str(self.directory / "defs" / "logger_METRIC_EN.xml")
        settings.save(path, settings.Settings(logger_xml_path=f"  {xml_path}  "))
        loaded = settings.load(path)
        self.assertEqual(loaded.logger_xml_path, xml_path)
        self.assertEqual(settings.to_document(loaded)["logger_xml_path"], xml_path)

        # Invalid path values (non-string, NUL byte, oversized) normalize cleanly to "".
        for bad in (123, None, "bad\x00path.xml", "x" * 2000):
            with self.subTest(bad=bad):
                norm = settings.normalize({"logger_xml_path": bad})
                self.assertEqual(norm.logger_xml_path, "")


if __name__ == "__main__":
    unittest.main()
