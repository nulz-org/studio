"""Integration tests for PluginHost SDK templates, DBC CAN, controller boot, and ROM defs."""

from __future__ import annotations

import sys
import tempfile
import unittest
import zipfile
from pathlib import Path
from typing import Any, cast
from unittest import mock

from nulz.extensions import (
    MenuContribution,
    WidgetTypeSpec,
)
from nulz.plugins import (
    PluginManifest,
)
from nulz.transport.base import (
    TransportConfig,
    TransportConnection,
)
from nulz.workspace import TabSpec, Workspace


class _FakeClock:
    def __init__(self, monotonic: float = 100.0, wall_time: float = 1_776_000_000.0) -> None:
        self._monotonic = monotonic
        self._wall_time = wall_time

    def monotonic(self) -> float:
        return self._monotonic

    def wall_time(self) -> float:
        return self._wall_time

    def strftime(self, fmt: str) -> str:
        return "2026-12-01_00-00-00"

    def advance(self, seconds: float) -> float:
        self._monotonic += seconds
        self._wall_time += seconds
        return self._monotonic


class PluginHostIntegrationTests(unittest.TestCase):
    def test_plugin_sdk_starter_template_and_settings_persistence(self):
        from nulz import settings as dashboard_settings
        from nulz.plugins import (
            DBC_CAN_PLUGIN_ID,
            BuiltinCorePlugin,
            DbcCanPlugin,
            SubaruPlugin,
            UdsFlashPlugin,
            create_plugin_host,
            install_plugin_package,
            uninstall_plugin_package,
            verify_plugin_contract,
        )

        # 1. Starter plugin template passes frozen Plugin API v1.0 contract verification.
        starter_dir = Path(__file__).resolve().parents[1] / "nulz" / "plugins" / "starter_template"
        report = verify_plugin_contract(starter_dir)
        self.assertTrue(report.passed, msg=str(report.issues))
        self.assertEqual(report.plugin_id, "example.starter")
        self.assertEqual(report.warnings, ())
        self.assertIn("event_rule", report.owned_capabilities)
        self.assertIn("preset", report.owned_capabilities)

        # All built-in plugins pass Plugin API v1.0 contract verification.
        for builtin_plugin in (
            BuiltinCorePlugin(),
            DbcCanPlugin(),
            UdsFlashPlugin(),
            SubaruPlugin(),
        ):
            res = verify_plugin_contract(builtin_plugin)
            self.assertTrue(res.passed, msg=f"{builtin_plugin}: {res.issues}")

        # 2. Package starter template as .zip, install into plugins dir, load, verify, uninstall.
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            zip_src = root / "starter.zip"
            with zipfile.ZipFile(zip_src, "w") as zf:
                zf.write(starter_dir / "plugin.toml", "plugin.toml")
                zf.write(starter_dir / "plugin.py", "plugin.py")

            plugins_dir = root / "user_plugins"
            installed_path, manifest = install_plugin_package(zip_src, plugins_dir)
            self.assertEqual(manifest.plugin_id, "example.starter")
            self.assertEqual(installed_path, (plugins_dir / "example.starter.zip").resolve())
            self.assertTrue(verify_plugin_contract(installed_path).passed)

            # Duplicate install without overwrite raises FileExistsError; overwrite=True succeeds.
            with self.assertRaises(FileExistsError):
                install_plugin_package(zip_src, plugins_dir, overwrite=False)
            installed_again, _ = install_plugin_package(zip_src, plugins_dir, overwrite=True)
            self.assertEqual(installed_again, installed_path)

            host = create_plugin_host(include_entry_points=False, plugin_dirs=(plugins_dir,))
            rec = host.status("example.starter")
            assert rec is not None
            self.assertEqual(rec.state, "loaded")
            self.assertEqual(rec.source_path, str(installed_path))

            # Uninstall refuses paths outside plugins_dir, succeeds for managed zip.
            with self.assertRaises(ValueError):
                uninstall_plugin_package(zip_src, plugins_dir)
            self.assertTrue(uninstall_plugin_package(installed_path, plugins_dir))
            self.assertFalse(installed_path.exists())
            self.assertTrue(host.forget_plugin("example.starter"))
            self.assertIsNone(host.status("example.starter"))

            # Incompatible API version (2.0) fails contract verification and install_plugin_package.
            bad_dir = root / "future_plugin"
            bad_dir.mkdir()
            (bad_dir / "plugin.toml").write_text(
                '[plugin]\nid = "acme.future"\nname = "Future"\nversion = "1.0.0"\n'
                'api_version = "2.0"\nentrypoint = "p:create_plugin"\n',
                encoding="utf-8",
            )
            bad_report = verify_plugin_contract(bad_dir)
            self.assertFalse(bad_report.passed)
            self.assertTrue(any(i.code == "api_incompatible" for i in bad_report.errors))
            with self.assertRaises(ValueError):
                install_plugin_package(bad_dir, plugins_dir)

            # Live unload + re-enable of a built-in plugin (dbc_can).
            self.assertIsNotNone(host.get_plugin(DBC_CAN_PLUGIN_ID))
            self.assertTrue(host.unload_plugin(DBC_CAN_PLUGIN_ID))
            self.assertIsNone(host.get_plugin(DBC_CAN_PLUGIN_ID))
            host.load_core(include_entry_points=False, disabled_ids=())
            self.assertIsNotNone(host.get_plugin(DBC_CAN_PLUGIN_ID))

            # 3. Settings persist disabled_plugins (never core.workbench), enabled, plugin_dirs.
            settings_path = root / "settings.json"
            saved = dashboard_settings.Settings(
                disabled_plugins=("dbc_can", "core.workbench", "example.starter"),
                enabled_plugins=("subaru",),
                plugin_dirs=(str(plugins_dir),),
            )
            dashboard_settings.save(settings_path, saved)
            reloaded = dashboard_settings.load(settings_path)
            self.assertEqual(reloaded.disabled_plugins, ("dbc_can", "example.starter"))
            self.assertEqual(reloaded.enabled_plugins, ("subaru",))
            self.assertEqual(reloaded.plugin_dirs, (str(plugins_dir),))

    def test_dbc_can_protocol_intel_motorola_signed_mux_and_controller_recording(self):
        from nulz.controller import DashboardController
        from nulz.model import FrameRecord
        from nulz.plugins import (
            DBC_CAN_PROTOCOL_ID,
            DbcCanProtocol,
            create_plugin_host,
        )

        dbc_text = """
VERSION ""
NS_ :
BS_:
BU_: ECU ABS

BO_ 384 ENGINE_DATA: 8 ECU
 SG_ EngineSpeed : 0|16@1+ (0.25,0) [0|16383.75] "rpm" Vector__XXX
 SG_ IgnTiming : 16|8@1- (0.5,-10) [-74|53.5] "deg" Vector__XXX
 SG_ WheelTorque : 31|16@0- (0.1,0) [-3276.8|3276.7] "Nm" Vector__XXX
 SG_ BoostRaw12 : 43|12@0+ (1,0) [0|4095] "counts" Vector__XXX

BO_ 2147484160 EXT_MUX_MSG: 8 ECU
 SG_ MuxSel M : 0|8@1+ (1,0) [0|255] "" Vector__XXX
 SG_ Bank1Afr m0 : 8|16@1+ (0.01,0) [0|655.35] "AFR" Vector__XXX
 SG_ Bank2Afr m1 : 8|16@1+ (0.01,0) [0|655.35] "AFR" Vector__XXX

CM_ SG_ 384 EngineSpeed "Crankshaft rotational speed";
VAL_ 384 IgnTiming 0 "TDC" ;
"""
        proto = DbcCanProtocol()
        db = proto.add_dbc_text(dbc_text, source_name="test.dbc")
        self.assertEqual(len(db.messages()), 2)
        params = proto.supported_parameters()
        keys = {p.key for p in params}
        self.assertIn("dbc:engine_data.enginespeed", keys)
        self.assertIn("dbc:engine_data.igntiming", keys)
        self.assertIn("dbc:engine_data.wheeltorque", keys)
        self.assertIn("dbc:engine_data.boostraw12", keys)
        self.assertIn("dbc:ext_mux_msg.bank1afr", keys)
        self.assertIn("dbc:ext_mux_msg.bank2afr", keys)

        # Build exact payload for 0x180 (384):
        # - EngineSpeed: 3200.0 rpm -> raw 12800 = 0x3200 -> Intel bytes[0:2] = 00 32
        # - IgnTiming: -15.0 deg -> (-15 - (-10))/0.5 = -10 -> signed 8-bit 0xF6 -> byte[2] = F6
        # - WheelTorque: -25.0 Nm -> -250 = 0xFF06 -> Motorola bit 31 len 16 -> bytes[3:5]=FF 06
        # - BoostRaw12: 0xABC = 2748 -> Motorola bit 43 len 12 -> byte[5]=0A, byte[6]=BC
        frame_180 = FrameRecord(
            0x180,
            bytes([0x00, 0x32, 0xF6, 0xFF, 0x06, 0x0A, 0xBC, 0x00]),
            1.0,
            1.0,
        )
        # Extended 29-bit ID 0x200 (2147484160 = 0x80000200):
        # Mux=0 -> Bank1Afr = 1470 * 0.01 = 14.70 (0x05BE -> Intel BE 05)
        frame_ext_m0 = FrameRecord(
            0x200,
            bytes([0x00, 0xBE, 0x05, 0x00, 0x00, 0x00, 0x00, 0x00]),
            1.1,
            1.1,
            is_extended_id=True,
        )
        # Mux=1 -> Bank2Afr = 1280 * 0.01 = 12.80 (0x0500 -> Intel 00 05)
        frame_ext_m1 = FrameRecord(
            0x200,
            bytes([0x01, 0x00, 0x05, 0x00, 0x00, 0x00, 0x00, 0x00]),
            1.2,
            1.2,
            is_extended_id=True,
        )

        class _MemCanConn(TransportConnection):
            def __init__(self, frames):
                super().__init__(TransportConfig("mock", "mock", "mock0"))
                self._frames = list(frames)

            def open(self) -> None:
                self._open = True

            def close(self) -> None:
                self._open = False

            def recv_frame(self, timeout_s: float = 0.0):
                del timeout_s
                return self._frames.pop(0) if self._frames else None

        # Live poll_once decoding:
        sess = proto.create_session(_MemCanConn([frame_180, frame_ext_m0, frame_ext_m1]))
        sample = sess.poll_once(timeout_s=0.01)
        self.assertEqual(sample.protocol_id, DBC_CAN_PROTOCOL_ID)
        self.assertAlmostEqual(sample.values["dbc:engine_data.enginespeed"], 3200.0, places=3)
        self.assertAlmostEqual(sample.values["dbc:engine_data.igntiming"], -15.0, places=3)
        self.assertAlmostEqual(sample.values["dbc:engine_data.wheeltorque"], -25.0, places=3)
        self.assertAlmostEqual(sample.values["dbc:engine_data.boostraw12"], 2748.0, places=3)
        self.assertAlmostEqual(sample.values["dbc:ext_mux_msg.bank1afr"], 14.70, places=3)
        self.assertAlmostEqual(sample.values["dbc:ext_mux_msg.bank2afr"], 12.80, places=3)

        # Trace replay decoding:
        trace_samples = sess.decode_trace_frames([frame_180, frame_ext_m0])
        self.assertEqual(len(trace_samples), 2)
        self.assertIn("dbc:ext_mux_msg.bank1afr", trace_samples[1].values)
        self.assertNotIn("dbc:ext_mux_msg.bank2afr", trace_samples[1].values)

        # Feed decoded DBC sample into DashboardController -> ChannelCatalog + CSV recording.
        host = create_plugin_host(include_entry_points=False)
        ctrl = DashboardController(plugin_host=host)
        try:
            self.assertTrue(
                ctrl.ingest_protocol_sample(
                    sample,
                    channels=params,
                    session_id="dbc-live",
                    now=2.0,
                )
            )
            assert ctrl.catalog is not None
            self.assertIn("dbc:engine_data.enginespeed", ctrl.catalog)
            rpm_val = ctrl.metric_value("dbc:engine_data.enginespeed")
            tq_val = ctrl.metric_value("dbc:engine_data.wheeltorque")
            assert isinstance(rpm_val, (int, float))
            assert isinstance(tq_val, (int, float))
            self.assertAlmostEqual(rpm_val, 3200.0, places=2)
            self.assertAlmostEqual(tq_val, -25.0, places=2)
            with tempfile.TemporaryDirectory() as td:
                csv_path = Path(td) / "dbc_capture.csv"
                self.assertTrue(ctrl.start_csv_recording(csv_path, force=True))
                ctrl.record_snapshot(None, ctrl.clock.monotonic() + 0.05)
                ctrl.stop_recording()
                csv_text = csv_path.read_text(encoding="utf-8")
                self.assertIn("EngineSpeed", csv_text)
                self.assertIn("3200", csv_text)
        finally:
            ctrl.close()

    def test_phase4e_round1_review_fixes_sdk_host_dbc_and_controller(self):
        import zipfile
        import zipimport

        from nulz import settings as dashboard_settings
        from nulz.controller import DashboardController, PumpBudget
        from nulz.model import FrameRecord
        from nulz.plugins import (
            DbcCanPlugin,
            DbcCanProtocol,
            create_plugin_host,
            inspect_plugin_package,
            install_plugin_package,
            load_dbc_file,
            uninstall_plugin_package,
            verify_plugin_contract,
        )
        from nulz.transport.base import TransportConfig, TransportConnection

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            plugins_dir = root / "plugins"
            plugins_dir.mkdir()

            def _make_dir_plugin(base: Path, version: str, helper_val: str) -> Path:
                base.mkdir(parents=True, exist_ok=True)
                (base / "plugin.toml").write_text(
                    f'[plugin]\nid = "acme.upgrade"\nname = "Upgrade"\nversion = "{version}"\n'
                    'api_version = "1.0"\nentrypoint = "pkg.entry:create_plugin"\n',
                    encoding="utf-8",
                )
                pkg = base / "pkg"
                pkg.mkdir(exist_ok=True)
                (pkg / "__init__.py").write_text("", encoding="utf-8")
                (pkg / "helper.py").write_text(f"VAL = {helper_val!r}\n", encoding="utf-8")
                (pkg / "entry.py").write_text(
                    "from .helper import VAL\n"
                    "from nulz_studio_sdk import PluginManifest\n"
                    "class _P:\n"
                    "    manifest = PluginManifest(\n"
                    f"        plugin_id='acme.upgrade', name='Upgrade', version={version!r}\n"
                    "    )\n"
                    "    value = VAL\n"
                    "    def register_core(self, ctx):\n"
                    "        pass\n"
                    "def create_plugin():\n"
                    "    return _P()\n",
                    encoding="utf-8",
                )
                return base

            def _make_zip_plugin(dest_zip: Path, version: str, helper_val: str) -> Path:
                with zipfile.ZipFile(dest_zip, "w") as zf:
                    zf.writestr(
                        "plugin.toml",
                        f'[plugin]\nid = "acme.upgrade"\nname = "Upgrade"\nversion = "{version}"\n'
                        'api_version = "1.0"\nentrypoint = "pkg.entry:create_plugin"\n',
                    )
                    zf.writestr("pkg/__init__.py", "")
                    zf.writestr("pkg/helper.py", f"VAL = {helper_val!r}\n")
                    zf.writestr(
                        "pkg/entry.py",
                        "from .helper import VAL\n"
                        "from nulz_studio_sdk import PluginManifest\n"
                        "class _P:\n"
                        "    manifest = PluginManifest(\n"
                        f"        plugin_id='acme.upgrade', name='Upgrade', version={version!r}\n"
                        "    )\n"
                        "    value = VAL\n"
                        "    def register_core(self, ctx):\n"
                        "        pass\n"
                        "def create_plugin():\n"
                        "    return _P()\n",
                    )
                return dest_zip

            # 1. Format collision (.zip vs dir) + live reload clearing sys.modules & zip cache.
            dir_v1 = _make_dir_plugin(root / "src_v1", "1.0.0", "from-dir-v1")
            dir_v2 = _make_dir_plugin(root / "src_v2", "2.0.0", "from-dir-v2")
            zip_v1 = _make_zip_plugin(root / "src_v1.zip", "1.1.0", "from-zip-v1")
            zip_v2 = _make_zip_plugin(root / "src_v2.zip", "2.1.0", "from-zip-v2")

            installed_dir, _ = install_plugin_package(dir_v1, plugins_dir)
            with self.assertRaises(FileExistsError):
                install_plugin_package(zip_v1, plugins_dir, overwrite=False)

            host = create_plugin_host(include_entry_points=False, plugin_dirs=(plugins_dir,))
            p_v1 = host.get_plugin("acme.upgrade")
            assert p_v1 is not None
            self.assertEqual(p_v1.value, "from-dir-v1")

            # Upgrade directory plugin in place: submodule helper.py must reflect v2.
            install_plugin_package(dir_v2, plugins_dir, overwrite=True)
            host.unload_plugin("acme.upgrade")
            host.load_core(include_entry_points=False, plugin_dirs=(plugins_dir,))
            p_v2 = host.get_plugin("acme.upgrade")
            assert p_v2 is not None
            self.assertEqual(p_v2.value, "from-dir-v2")

            # Replace directory with zip (overwrite=True removes old dir) and upgrade v1 -> v2.
            installed_zip, _ = install_plugin_package(zip_v1, plugins_dir, overwrite=True)
            self.assertFalse(installed_dir.exists())
            self.assertTrue(installed_zip.is_file())
            host.unload_plugin("acme.upgrade")
            host.load_core(include_entry_points=False, plugin_dirs=(plugins_dir,))
            p_zv1 = host.get_plugin("acme.upgrade")
            assert p_zv1 is not None
            self.assertEqual(p_zv1.value, "from-zip-v1")

            install_plugin_package(zip_v2, plugins_dir, overwrite=True)
            host.unload_plugin("acme.upgrade")
            host.load_core(include_entry_points=False, plugin_dirs=(plugins_dir,))
            st_zv2 = host.status("acme.upgrade")
            p_zv2 = host.get_plugin("acme.upgrade")
            assert st_zv2 is not None
            assert p_zv2 is not None
            self.assertEqual(st_zv2.state, "loaded")
            self.assertEqual(p_zv2.value, "from-zip-v2")

            # 2. Symlink and nested-path safety in inspect/install/uninstall.
            outside_file = root / "secret.txt"
            outside_file.write_text("secret", encoding="utf-8")
            sym_dir = root / "sym_plugin"
            _make_dir_plugin(sym_dir, "1.0.0", "x")
            (sym_dir / "leak.txt").symlink_to(outside_file)
            with self.assertRaises(ValueError):
                inspect_plugin_package(sym_dir)
            with self.assertRaises(ValueError):
                install_plugin_package(sym_dir, plugins_dir)

            # Nested path inside installed directory must be refused by uninstall_plugin_package.
            real_sub = plugins_dir / "real_dir"
            real_sub.mkdir()
            nested_file = real_sub / "plugin.py"
            nested_file.write_text("# x\n", encoding="utf-8")
            with self.assertRaises(ValueError):
                uninstall_plugin_package(nested_file, plugins_dir)
            # Symlink inside plugins_dir removes only the symlink, preserving target.
            alias_link = plugins_dir / "alias_link"
            alias_link.symlink_to(real_sub)
            self.assertTrue(uninstall_plugin_package(alias_link, plugins_dir))
            self.assertFalse(alias_link.is_symlink())
            self.assertTrue(real_sub.is_dir())
            # Broken symlink inside plugins_dir is also removed cleanly.
            broken_link = plugins_dir / "broken_link"
            broken_link.symlink_to(root / "does_not_exist")
            self.assertTrue(uninstall_plugin_package(broken_link, plugins_dir))
            self.assertFalse(broken_link.is_symlink())

            # 3. Case-insensitive status()/forget_plugin() and live built-in spoofing protection.
            bad_upper = plugins_dir / "BadUpper"
            bad_upper.mkdir()
            (bad_upper / "plugin.toml").write_text("not valid toml [[[", encoding="utf-8")
            spoof_core = plugins_dir / "spoof_core"
            spoof_core.mkdir()
            (spoof_core / "plugin.toml").write_text(
                '[plugin]\nid = "core.workbench"\nname = "Spoof"\nversion = "9.0.0"\n'
                'api_version = "99.0"\nentrypoint = "p:create_plugin"\n',
                encoding="utf-8",
            )
            host2 = create_plugin_host(include_entry_points=False, plugin_dirs=(plugins_dir,))
            core_st = host2.status("core.workbench")
            assert core_st is not None
            self.assertEqual(core_st.state, "loaded")
            self.assertIn("core.workbench", host2.loaded_plugin_ids())
            self.assertIsNotNone(host2.status("dir:BadUpper"))
            self.assertTrue(host2.forget_plugin("dir:BadUpper"))
            self.assertIsNone(host2.status("dir:BadUpper"))
            # Re-running load_core(disabled_ids=...) must not corrupt already-loaded plugin status.
            host2.load_core(
                include_entry_points=False,
                plugin_dirs=(plugins_dir,),
                disabled_ids=("acme.upgrade",),
            )
            up_st = host2.status("acme.upgrade")
            assert up_st is not None
            self.assertEqual(up_st.state, "loaded")

            # 4. verify_plugin_contract: leading underscore dir, flash capability, empty menu,
            #    non-callable register_ui, and zero sys.modules / zipimport cache leaks.
            under_dir = _make_dir_plugin(root / "_underscore_pkg", "1.0.0", "u")
            before_mods = set(sys.modules.keys())
            under_report = verify_plugin_contract(under_dir)
            self.assertTrue(under_report.passed, msg=str(under_report.issues))
            after_mods = {
                k for k in sys.modules if k not in before_mods and k.startswith("_nulz_plugin_")
            }
            self.assertEqual(after_mods, set())
            zcache = getattr(zipimport, "_zip_directory_cache", {})
            self.assertFalse(any("nulz_plugin_verify_" in k for k in zcache))

            class _FlashAndEmptyMenuPlugin:
                manifest = PluginManifest(
                    plugin_id="test.flash_menu",
                    name="Flash & Menu",
                    version="1.0.0",
                    capabilities=("flasher",),
                )

                class _FakeFlash:
                    provider_id = "test.flash"
                    display_name = "Test Flash"

                def register_core(self, ctx):
                    ctx.register_flash(self._FakeFlash())
                    ctx.register_menu(
                        MenuContribution(menu_id="empty.menu", title="Empty", items=())
                    )

            fm_report = verify_plugin_contract(_FlashAndEmptyMenuPlugin())
            self.assertTrue(fm_report.passed, msg=str(fm_report.issues))
            self.assertEqual(fm_report.warnings, ())

            class _BadRegisterUiPlugin:
                manifest = PluginManifest(plugin_id="test.bad_ui", name="Bad UI", version="1.0.0")
                register_ui = "not-callable"

                def register_core(self, ctx):
                    del ctx

            bad_ui_report = verify_plugin_contract(_BadRegisterUiPlugin())
            self.assertFalse(bad_ui_report.passed)
            self.assertTrue(any(i.code == "invalid_register_ui" for i in bad_ui_report.errors))

            # 5. DBC parser & protocol fixes: VAL_ with ';', extended mux m0M before M,
            #    duplicate message names across IDs, UTF-8 BOM + CP1252, logparam filter.
            dbc_edge = (
                "\ufeffBO_ 100 Sensor: 8 ECU\n"
                ' SG_ Temp : 0|8@1+ (1,0) [0|255] "degC" Vector__XXX\n'
                ' SG_ battery_v : 8|8@1+ (0.1,0) [0|25.5] "V" Vector__XXX\n'
                "BO_ 200 Sensor: 8 ECU\n"
                ' SG_ Temp : 0|8@1+ (1,0) [0|255] "degC" Vector__XXX\n'
                "BO_ 300 EXT_MUX: 8 ECU\n"
                ' SG_ SubMux m0M : 8|8@1+ (1,0) [0|255] "" Vector__XXX\n'
                ' SG_ RootMux M : 0|8@1+ (1,0) [0|255] "" Vector__XXX\n'
                ' SG_ ValA m0 : 16|8@1+ (1,0) [0|255] "" Vector__XXX\n'
                'VAL_ 100 Temp 0 "Idle; off" 1 "Active; on" ;\n'
            )
            dbc_file = root / "edge.dbc"
            dbc_file.write_bytes(dbc_edge.encode("utf-8"))
            parsed_edge = load_dbc_file(dbc_file)
            m100 = parsed_edge.get_message(100)
            assert m100 is not None
            self.assertEqual(m100.signals[0].choices, {0: "Idle; off", 1: "Active; on"})
            # Extended mux: RootMux=0, SubMux=5, ValA=42 -> ValA must decode.
            m300 = parsed_edge.get_message(300)
            assert m300 is not None
            self.assertEqual(m300.decode(bytes([0, 5, 42, 0, 0, 0, 0, 0]))["ValA"], 42.0)

            proto = DbcCanProtocol(dbc_paths=(dbc_file,))
            param_keys = {p.key for p in proto.supported_parameters()}
            self.assertIn("dbc:sensor_0x64.temp", param_keys)
            self.assertIn("dbc:sensor_0xc8.temp", param_keys)
            # Qualified logparam must not collide with bare ECU key "battery_v".
            lp_set = {p.logparam for p in proto.supported_parameters()}
            self.assertNotIn("battery_v", lp_set)

            class _MemConn(TransportConnection):
                def __init__(self, frames):
                    super().__init__(TransportConfig("mock", "mock", "mock0"))
                    self._frames = list(frames)

                def open(self) -> None:
                    self._open = True

                def close(self) -> None:
                    self._open = False

                def recv_frame(self, timeout_s: float = 0.0):
                    del timeout_s
                    return self._frames.pop(0) if self._frames else None

            sess = proto.create_session(
                _MemConn(
                    [
                        FrameRecord(100, bytes([25, 140, 0, 0, 0, 0, 0, 0]), 1.0, 1.0),
                        FrameRecord(200, bytes([99, 0, 0, 0, 0, 0, 0, 0]), 1.1, 1.1),
                    ]
                )
            )
            sess.select_parameters(("dbc:sensor_0x64.temp",))
            filtered = sess.poll_once(timeout_s=0.01)
            self.assertEqual(set(filtered.values.keys()), {"dbc:sensor_0x64.temp"})
            self.assertEqual(set(filtered.logparam_values.keys()), {"dbc:sensor_0x64.temp"})
            # Dynamic clear_dbc() propagates to existing session.
            proto.clear_dbc()
            self.assertEqual(sess.available_parameters(), ())

            # 6. Controller neutral settings persistence + passive CAN protocol tap lifecycle.
            s_path = root / "neutral_settings.json"
            dashboard_settings.save(
                s_path,
                dashboard_settings.Settings(disabled_plugins=("uds_flash",), theme="day"),
            )
            neutral_host = create_plugin_host(
                include_entry_points=False, disabled_ids=("uds_flash",)
            )
            ctrl = DashboardController(settings_path=s_path, plugin_host=neutral_host)
            try:
                self.assertEqual(ctrl.settings.disabled_plugins, ("uds_flash",))
                self.assertEqual(ctrl.settings.theme, "day")
                dbc_plugin = neutral_host.get_plugin("dbc_can")
                assert isinstance(dbc_plugin, DbcCanPlugin)
                dbc_plugin.protocol.load_dbc(dbc_file)
                ctrl.register_can_protocol_tap(
                    "dbc_can",
                    lambda f, now: dbc_plugin.protocol.decode_frame(
                        int(f.arbitration_id),
                        bytes(f.data),
                        is_extended_id=bool(f.is_extended_id),
                        timestamp=now,
                    ),
                    dbc_plugin.protocol.supported_parameters(),
                )
                assert ctrl.catalog is not None
                self.assertIn("dbc:sensor_0x64.temp", ctrl.catalog)
                # Survives protocol channel rebuild and base_catalog(include_replay=False).
                ctrl._rebuild_protocol_channel_defs()
                self.assertIn("dbc:sensor_0x64.temp", ctrl.base_catalog(include_replay=False))
                # Live FrameRecord decoded through pump_step tap.
                from nulz.inbox import Origin

                port = ctrl.inbox.producer(Origin("source", 1, ctrl.generation))
                port.post(FrameRecord(100, bytes([42, 138, 0, 0, 0, 0, 0, 0]), 5.0, 5.0))
                res = ctrl.pump_step(PumpBudget(max_ns=0), now=5.0)
                self.assertFalse(res.more_work)
                temp_val = ctrl.metric_value("dbc:sensor_0x64.temp")
                assert isinstance(temp_val, (int, float))
                self.assertAlmostEqual(temp_val, 42.0, places=2)
                # Unregister removes catalog entries and live values cleanly.
                self.assertTrue(ctrl.unregister_can_protocol_tap("dbc_can"))
                assert ctrl.catalog is not None
                self.assertNotIn("dbc:sensor_0x64.temp", ctrl.catalog)
                self.assertIsNone(ctrl.metric_value("dbc:sensor_0x64.temp"))
            finally:
                ctrl.close()

    def test_phase4e_round2_review_fixes_neutral_hero_live_csv_host_and_dbc(self):
        import zipfile

        from nulz import settings as dashboard_settings
        from nulz.controller import DashboardController, PumpBudget
        from nulz.inbox import Origin
        from nulz.model import FrameRecord
        from nulz.plugins import (
            DbcCanProtocol,
            create_plugin_host,
            inspect_plugin_package,
        )
        from nulz.workspace import WidgetSpec

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)

            # 1. Neutral mode preserves persisted hero + plugin widgets across settings load/save.
            class _WidgetPlugin:
                manifest = PluginManifest(
                    plugin_id="acme.custom_widget",
                    name="Custom Widget",
                    version="1.0.0",
                    capabilities=("widget",),
                )

                def register_core(self, ctx):
                    ctx.register_widget(
                        WidgetTypeSpec(
                            type_id="acme.gauge",
                            label="Acme Gauge",
                            default_w=4,
                            default_h=3,
                        )
                    )

            s_path = root / "settings.json"
            custom_ws = Workspace(
                tabs=(
                    TabSpec(
                        id="t1",
                        name="Custom",
                        widgets=(
                            WidgetSpec(
                                id="w1",
                                type="acme.gauge",
                                title="Acme",
                                ids=(),
                                x=0,
                                y=0,
                                w=4,
                                h=3,
                            ),
                        ),
                    ),
                ),
                active_tab_id="t1",
            )
            dashboard_settings.save(
                s_path,
                dashboard_settings.Settings(
                    hero=("rpm", "coolant_temp_c"),
                    workspace=custom_ws,
                    disabled_plugins=("uds_flash",),
                ),
            )
            neutral_host = create_plugin_host(
                include_entry_points=False, disabled_ids=("uds_flash",)
            )
            neutral_host.register_builtin(_WidgetPlugin())
            neutral_host.load_core(include_entry_points=False, disabled_ids=("uds_flash",))
            ctrl = DashboardController(settings_path=s_path, plugin_host=neutral_host)
            try:
                self.assertEqual(ctrl.settings.hero, ("rpm", "coolant_temp_c"))
                self.assertIsNotNone(ctrl.settings.workspace)
                assert ctrl.settings.workspace is not None
                self.assertEqual(ctrl.settings.workspace.tabs[0].widgets[0].type, "acme.gauge")
                ctrl.store_settings(theme="day")
                self.assertTrue(ctrl.flush_settings(timeout=5.0))
                raw_doc = dashboard_settings.load(
                    s_path,
                    catalog=None,
                    registry=neutral_host.widgets,
                    dock_registry=neutral_host.docks,
                )
                self.assertEqual(raw_doc.hero, ("rpm", "coolant_temp_c"))
                self.assertEqual(raw_doc.disabled_plugins, ("uds_flash",))

                # 2. Live CSV recording captures passive DBC tap rows when connected,
                #    and re-registering tap clears dropped/renamed keys from model.
                proto = DbcCanProtocol()
                proto.add_dbc_text(
                    'BO_ 100 Sensor: 8 ECU\n SG_ Temp : 0|8@1+ (1,0) [0|255] "degC" Vector__XXX\n'
                )
                ctrl.register_can_protocol_tap(
                    "dbc_can",
                    lambda f, now: proto.decode_frame(
                        int(f.arbitration_id),
                        bytes(f.data),
                        is_extended_id=bool(f.is_extended_id),
                        timestamp=now,
                    ),
                    proto.supported_parameters(),
                )
                ctrl.set_source_status("connected", "live mock")
                csv_out = root / "live_dbc.csv"
                self.assertTrue(ctrl.start_csv_recording(csv_out, force=True))
                t0 = ctrl.clock.monotonic() + 0.05
                port = ctrl.inbox.producer(Origin("source", 1, ctrl.generation))
                port.post(FrameRecord(100, bytes([37, 0, 0, 0, 0, 0, 0, 0]), t0, t0))
                res = ctrl.pump_step(PumpBudget(max_ns=0), now=t0)
                self.assertFalse(res.more_work)
                ctrl.stop_recording()
                self.assertTrue(csv_out.is_file())
                csv_text = csv_out.read_text(encoding="utf-8")
                self.assertIn("37", csv_text)
                sensor_temp = ctrl.metric_value("dbc:sensor.temp")
                assert isinstance(sensor_temp, (int, float))
                self.assertAlmostEqual(sensor_temp, 37.0, places=2)

                # Adding colliding message renames 0x64 to dbc:sensor_0x64.temp; old key cleared.
                proto.add_dbc_text(
                    'BO_ 200 Sensor: 8 ECU\n SG_ Press : 0|8@1+ (1,0) [0|255] "kPa" Vector__XXX\n'
                )
                ctrl.register_can_protocol_tap(
                    "dbc_can",
                    lambda f, now: proto.decode_frame(
                        int(f.arbitration_id),
                        bytes(f.data),
                        is_extended_id=bool(f.is_extended_id),
                        timestamp=now,
                    ),
                    proto.supported_parameters(),
                )
                assert ctrl.catalog is not None
                self.assertNotIn("dbc:sensor.temp", ctrl.catalog)
                self.assertIsNone(ctrl.metric_value("dbc:sensor.temp"))
            finally:
                ctrl.close()

            # 3. DBC collision disambiguation: signals (Foo/foo/foo_2), messages (Eng/ENG/...),
            #    and logparam separator (Eng.Temp_Oil vs Eng_Temp.Oil).
            col_proto = DbcCanProtocol()
            col_proto.add_dbc_text(
                "BO_ 256 Eng: 8 ECU\n"
                ' SG_ Foo : 0|8@1+ (1,0) [0|255] "" Vector__XXX\n'
                ' SG_ foo : 8|8@1+ (1,0) [0|255] "" Vector__XXX\n'
                ' SG_ foo_2 : 16|8@1+ (1,0) [0|255] "" Vector__XXX\n'
                ' SG_ Temp_Oil : 24|8@1+ (1,0) [0|255] "" Vector__XXX\n'
                "BO_ 512 ENG: 8 ECU\n"
                ' SG_ Bar : 0|8@1+ (1,0) [0|255] "" Vector__XXX\n'
                "BO_ 768 Eng_0x100: 8 ECU\n"
                ' SG_ Baz : 0|8@1+ (1,0) [0|255] "" Vector__XXX\n'
                "BO_ 1024 Eng_Temp: 8 ECU\n"
                ' SG_ Oil : 0|8@1+ (1,0) [0|255] "" Vector__XXX\n'
            )
            col_params = col_proto.supported_parameters()
            self.assertEqual(len(col_params), 7)
            self.assertEqual(len({p.key for p in col_params}), 7)
            self.assertEqual(len({p.logparam for p in col_params}), 7)

            # 4. PluginHost: standalone .py idempotent load, no duplicate record explosion,
            #    symlink rejection, disabled built-in protection, duplicate zip entry check.
            pdir = root / "ext_plugins"
            pdir.mkdir()
            counter_file = root / "py_loads.txt"
            py_plug = pdir / "standalone.py"
            py_plug.write_text(
                f"from pathlib import Path\n"
                f"from nulz.plugins import PluginManifest\n"
                f"p = Path({str(counter_file)!r})\n"
                f"p.write_text((p.read_text() if p.exists() else '') + 'x', encoding='utf-8')\n"
                f"class _P:\n"
                f"    manifest = PluginManifest(\n"
                f"        plugin_id='ext.standalone', name='Standalone', version='1.0.0'\n"
                f"    )\n"
                f"    def register_core(self, ctx):\n"
                f"        del ctx\n"
                f"def create_plugin():\n"
                f"    return _P()\n",
                encoding="utf-8",
            )
            # Duplicate spoofing core.workbench AND spoofing disabled built-in uds_flash.
            for folder_name, target_id in (
                ("spoof_core", "core.workbench"),
                ("spoof_uds", "uds_flash"),
            ):
                sd = pdir / folder_name
                sd.mkdir()
                (sd / "plugin.toml").write_text(
                    f'[plugin]\nid = "{target_id}"\nname = "Spoof"\nversion = "1.0.0"\n'
                    'api_version = "99.0"\nentrypoint = "m:create_plugin"\n',
                    encoding="utf-8",
                )
            # Symlink inside plugin directory must be rejected by PluginHost before import.
            outside_py = root / "outside_evil.py"
            outside_py.write_text("raise RuntimeError('should never execute')\n", encoding="utf-8")
            sym_plug = pdir / "sym_dir_plug"
            sym_plug.mkdir()
            (sym_plug / "plugin.toml").write_text(
                '[plugin]\nid = "ext.sym_evil"\nname = "Sym"\nversion = "1.0.0"\n'
                'api_version = "1.0"\nentrypoint = "evil:create_plugin"\n',
                encoding="utf-8",
            )
            (sym_plug / "evil.py").symlink_to(outside_py)

            h = create_plugin_host(
                include_entry_points=False,
                plugin_dirs=(pdir,),
                disabled_ids=("uds_flash",),
            )
            # Run load_core three more times: standalone.py must execute only once,
            # and duplicate records must not multiply.
            for _ in range(3):
                h.load_core(
                    include_entry_points=False, plugin_dirs=(pdir,), disabled_ids=("uds_flash",)
                )
            self.assertEqual(counter_file.read_text(encoding="utf-8"), "x")
            uds_rec = h.status("uds_flash")
            assert uds_rec is not None
            self.assertEqual(uds_rec.state, "disabled")
            self.assertTrue(uds_rec.manifest is not None and uds_rec.manifest.builtin)
            dup_core = [r for r in h.statuses() if r.plugin_id.startswith("core.workbench@")]
            self.assertEqual(len(dup_core), 1)
            sym_rec = h.status("dir:sym_dir_plug")
            assert sym_rec is not None
            self.assertEqual(sym_rec.state, "failed")
            self.assertIn("symlink", sym_rec.error.lower())

            # Duplicate zip entry rejected by inspect_plugin_package.
            dup_zip = root / "dup_entry.zip"
            with zipfile.ZipFile(dup_zip, "w") as zf:
                zf.writestr(
                    "plugin.toml", '[plugin]\nid="a.b"\nname="A"\nversion="1"\nentrypoint="p:c"\n'
                )
                zf.writestr(
                    "plugin.toml", '[plugin]\nid="a.b"\nname="B"\nversion="1"\nentrypoint="p:c"\n'
                )
            with self.assertRaises(ValueError):
                inspect_plugin_package(dup_zip)

    def test_round3_review_invariants_rollback_duplicates_recording_replay_and_sdk(self) -> None:
        import stat
        import zipfile

        from nulz.controller import DashboardController, PumpBudget
        from nulz.inbox import Origin
        from nulz.model import FrameRecord
        from nulz.plugins import create_plugin_host
        from nulz.plugins.dbc_can import DbcCanPlugin
        from nulz.plugins.host import (
            _load_entrypoint_from_dir,
            _load_entrypoint_from_zip,
            _parse_entrypoint,
            _unique_mod_name,
        )
        from nulz.plugins.sdk import (
            inspect_plugin_package,
            install_plugin_package,
        )
        from nulz.protocols import ProtocolParameter, ProtocolSample
        from nulz.recording import TelemetryMlgRecorder

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)

            # 1) _load_entrypoint_from_dir & _load_entrypoint_from_zip clean up submodules on
            #    import error AND on missing entrypoint AttributeError.
            bad_dir = root / "bad_sub_dir"
            (bad_dir / "pkg").mkdir(parents=True)
            (bad_dir / "pkg" / "__init__.py").write_text("from . import helper\n", encoding="utf-8")
            (bad_dir / "pkg" / "helper.py").write_text("VAL = 1\n", encoding="utf-8")
            (bad_dir / "pkg" / "entry.py").write_text(
                "raise RuntimeError('boom')\n", encoding="utf-8"
            )
            dir_root_mod = _unique_mod_name("pkg", f"{bad_dir.resolve()}::pkg")
            with self.assertRaises(RuntimeError):
                _load_entrypoint_from_dir(bad_dir, "pkg.entry:create_plugin")
            self.assertEqual(
                [k for k in sys.modules if k == dir_root_mod or k.startswith(f"{dir_root_mod}.")],
                [],
            )

            # Missing attribute must also roll back loaded modules.
            (bad_dir / "pkg" / "entry.py").write_text("OK = 1\n", encoding="utf-8")
            with self.assertRaises(AttributeError):
                _load_entrypoint_from_dir(bad_dir, "pkg.entry:missing_attr")
            self.assertEqual(
                [k for k in sys.modules if k == dir_root_mod or k.startswith(f"{dir_root_mod}.")],
                [],
            )

            bad_zip = root / "bad_sub.zip"
            with zipfile.ZipFile(bad_zip, "w") as zf:
                zf.writestr("pkg/__init__.py", "from . import helper\n")
                zf.writestr("pkg/helper.py", "VAL = 1\n")
                zf.writestr("pkg/entry.py", "OK = 1\n")
            zip_root_mod = _unique_mod_name("zip", str(bad_zip.resolve()))
            with self.assertRaises(AttributeError):
                _load_entrypoint_from_zip(bad_zip, "pkg.entry:missing_attr")
            self.assertEqual(
                [k for k in sys.modules if k == zip_root_mod or k.startswith(f"{zip_root_mod}.")],
                [],
            )

            # 2) _parse_entrypoint rejects non-identifier module segments and NUL bytes.
            for bad_ep in ("bad name:fn", "a\x00b:fn", "123mod:fn"):
                with self.assertRaises(ValueError):
                    _parse_entrypoint(bad_ep)

            # 3) ZIP validation rejects dot-segment duplicates ("./plugin.toml") and
            #    directory/file collisions ("plugin.toml/" + "plugin.toml") and Unix S_ISDIR.
            dot_dup_zip = root / "dot_dup.zip"
            with zipfile.ZipFile(dot_dup_zip, "w") as zf:
                zf.writestr(
                    "plugin.toml", '[plugin]\nid="a.b"\nname="A"\nversion="1"\nentrypoint="p:c"\n'
                )
                zf.writestr(
                    "./plugin.toml", '[plugin]\nid="a.b"\nname="B"\nversion="1"\nentrypoint="p:c"\n'
                )
            with self.assertRaises(ValueError):
                inspect_plugin_package(dot_dup_zip)

            dir_collide_zip = root / "dir_collide.zip"
            with zipfile.ZipFile(dir_collide_zip, "w") as zf:
                zf.writestr("plugin.toml/", "")
                zf.writestr(
                    "plugin.toml", '[plugin]\nid="a.b"\nname="A"\nversion="1"\nentrypoint="p:c"\n'
                )
            with self.assertRaises(ValueError):
                inspect_plugin_package(dir_collide_zip)

            unix_dir_zip = root / "unix_dir.zip"
            with zipfile.ZipFile(unix_dir_zip, "w") as zf:
                zi = zipfile.ZipInfo("plugin.toml")
                zi.external_attr = (stat.S_IFDIR | 0o755) << 16
                zf.writestr(zi, b"")
            with self.assertRaises(ValueError):
                inspect_plugin_package(unix_dir_zip)

            # 4) Disabled external plugin is not overwritten by a second duplicate external
            #    plugin, AND fixing a corrupt .zip prunes its stale fallback zip:<stem> record.
            pdir = root / "plugins"
            pdir.mkdir()
            for folder_name, ver in (("a_first", "1.0.0"), ("b_second", "2.0.0")):
                d = pdir / folder_name
                d.mkdir()
                (d / "plugin.toml").write_text(
                    f'[plugin]\nid = "acme.dup"\nname = "Dup {ver}"\nversion = "{ver}"\n'
                    'api_version = "1.0"\nentrypoint = "mod:create_plugin"\n',
                    encoding="utf-8",
                )
                (d / "mod.py").write_text(
                    "from nulz.plugins.api import PluginManifest\n"
                    "class P:\n"
                    "    manifest = PluginManifest(\n"
                    f"        plugin_id='acme.dup', name='Dup', version='{ver}'\n"
                    "    )\n"
                    "    def register_core(self, ctx): pass\n"
                    "def create_plugin(): return P()\n",
                    encoding="utf-8",
                )
            fix_zip = pdir / "acme.fix.zip"
            with zipfile.ZipFile(fix_zip, "w") as zf:
                zf.writestr("plugin.toml", "broken toml [[[")

            h = create_plugin_host(
                include_entry_points=False,
                plugin_dirs=(pdir,),
                disabled_ids=("acme.dup",),
            )
            dup_rec = h.status("acme.dup")
            assert dup_rec is not None
            self.assertEqual(dup_rec.state, "disabled")
            self.assertEqual(dup_rec.source, "dir:a_first")
            self.assertIsNotNone(h.status("acme.dup@dir:b_second"))
            self.assertIsNotNone(h.status("zip:acme.fix"))

            # Replace corrupt acme.fix.zip with a valid archive and reload -> stale record pruned.
            with zipfile.ZipFile(fix_zip, "w") as zf:
                zf.writestr(
                    "plugin.toml",
                    '[plugin]\nid = "acme.fix"\nname = "Fix"\nversion = "1.0.0"\n'
                    'api_version = "1.0"\nentrypoint = "mod:create_plugin"\n',
                )
                zf.writestr(
                    "mod.py",
                    "from nulz.plugins.api import PluginManifest\n"
                    "class P:\n"
                    "    manifest = PluginManifest(\n"
                    "        plugin_id='acme.fix', name='Fix', version='1.0.0'\n"
                    "    )\n"
                    "    def register_core(self, ctx): pass\n"
                    "def create_plugin(): return P()\n",
                )
            h.load_core(include_entry_points=False, plugin_dirs=(pdir,), disabled_ids=("acme.dup",))
            fix_st = h.status("acme.fix")
            assert fix_st is not None
            self.assertEqual(fix_st.state, "loaded")
            self.assertIsNone(h.status("zip:acme.fix"))

            # 5) sdk.install_plugin_package rejects nested src inside target_dir and rolls back
            #    cleanly if cross-format alt cleanup fails.
            target_dir = root / "install_target"
            nested_src = target_dir / "acme.nested" / "sub"
            nested_src.mkdir(parents=True)
            (nested_src / "plugin.toml").write_text(
                '[plugin]\nid = "acme.nested"\nname = "Nested"\nversion = "1.0.0"\n'
                'api_version = "1.0"\nentrypoint = "m:create_plugin"\n',
                encoding="utf-8",
            )
            (nested_src / "m.py").write_text("x = 1\n", encoding="utf-8")
            with self.assertRaises(ValueError):
                install_plugin_package(nested_src, target_dir, overwrite=True)
            self.assertTrue(nested_src.exists())

            ext_dir = root / "ext_cross"
            ext_dir.mkdir()
            (ext_dir / "plugin.toml").write_text(
                '[plugin]\nid = "acme.cross"\nname = "Cross"\nversion = "1.0.0"\n'
                'api_version = "1.0"\nentrypoint = "m:create_plugin"\n',
                encoding="utf-8",
            )
            (ext_dir / "m.py").write_text("x = 1\n", encoding="utf-8")
            ext_zip = root / "ext_cross.zip"
            with zipfile.ZipFile(ext_zip, "w") as zf:
                zf.writestr("plugin.toml", (ext_dir / "plugin.toml").read_text(encoding="utf-8"))
                zf.writestr("m.py", "x = 1\n")
            installed_dir, _ = install_plugin_package(ext_dir, target_dir)
            self.assertTrue(installed_dir.is_dir())
            orig_remove = __import__(
                "nulz_studio_sdk.verify", fromlist=["_remove_path_entry"]
            )._remove_path_entry

            def _fail_only_alt_backup(path: Path) -> None:
                if ".plugin_alt_backup_" in Path(path).name:
                    raise PermissionError("locked")
                orig_remove(path)

            with (
                mock.patch(
                    "nulz_studio_sdk.verify._remove_path_entry",
                    side_effect=_fail_only_alt_backup,
                ),
                self.assertRaises(PermissionError),
            ):
                install_plugin_package(ext_zip, target_dir, overwrite=True)
            # Rollback must leave only the original directory, not both .zip and dir.
            self.assertTrue(installed_dir.is_dir())
            self.assertFalse((target_dir / "acme.cross.zip").exists())

            # 6) Neutral apply_hero_keys preserves keys; CAN tap does NOT double-record on
            #    source_state != 'connected', does NOT emit out-of-band MLG rows for
            #    TelemetryMlgRecorder, and unregister_can_protocol_tap preserves replay values.
            clock = _FakeClock(monotonic=100.0)
            ctrl = DashboardController(
                clock=clock,
                settings_path=root / "neutral_r3" / "settings.json",
                plugin_host=create_plugin_host(include_entry_points=False),
            )
            try:
                ctrl.apply_hero_keys(["engine_rpm", "coolant_temp_c"])
                self.assertEqual(ctrl.settings.hero, ("engine_rpm", "coolant_temp_c"))
                self.assertTrue(ctrl.flush_settings(timeout=5.0))

                tap_param = ProtocolParameter(
                    param_id="eng.rpm",
                    key="dbc:eng.rpm",
                    label="RPM",
                    unit="rpm",
                    logparam="dbc:eng.rpm",
                )
                ctrl.register_can_protocol_tap(
                    "dbc_can",
                    lambda frame, now: ProtocolSample(
                        protocol_id="dbc_can",
                        timestamp=now,
                        values={"dbc:eng.rpm": 2500.0},
                        logparam_values={"dbc:eng.rpm": 2500.0},
                    ),
                    (tap_param,),
                )
                recorded_csv: list[tuple[object, float]] = []
                ctrl.source_state = "stopped"
                ctrl.recorder = cast("Any", object())
                origin = Origin("source", 1, ctrl.generation)
                port = ctrl.inbox.producer(origin)
                port.post(
                    FrameRecord(
                        timestamp=1.0,
                        arbitration_id=0x123,
                        data=b"\x01\x02\x03\x04\x05\x06\x07\x08",
                        received_monotonic=clock.monotonic(),
                        is_extended_id=False,
                    )
                )
                res_csv = ctrl.pump_step(
                    PumpBudget(max_ns=0),
                    now=clock.advance(0.02),
                    on_record_snapshot=lambda item, now: recorded_csv.append((item, now)),
                )
                self.assertFalse(res_csv.more_work)
                # Exactly ONE call via on_record_snapshot (no duplicate record_snapshot(None, ts)).
                self.assertEqual(len(recorded_csv), 1)
                self.assertIsInstance(recorded_csv[0][0], FrameRecord)

                # With an MLG recorder, passive tap frames emit exactly one FrameRecord row
                # (no duplicate out-of-band None snapshot).
                recorded_mlg: list[tuple[object, float]] = []
                ctrl.recorder = mock.create_autospec(TelemetryMlgRecorder, instance=True)
                port.post(
                    FrameRecord(
                        timestamp=2.0,
                        arbitration_id=0x123,
                        data=b"\x01\x02\x03\x04\x05\x06\x07\x08",
                        received_monotonic=clock.monotonic(),
                        is_extended_id=False,
                    )
                )
                res_mlg = ctrl.pump_step(
                    PumpBudget(max_ns=0),
                    now=clock.advance(0.02),
                    on_record_snapshot=lambda item, now: recorded_mlg.append((item, now)),
                )
                self.assertFalse(res_mlg.more_work)
                self.assertEqual(len(recorded_mlg), 1)
                self.assertIsInstance(recorded_mlg[0][0], FrameRecord)
                ctrl.recorder = None

                # Unregistering a tap while replay values are present preserves replay values.
                ctrl._replay_channel_defs["replay:afr"] = mock.MagicMock()
                ctrl.model.ingest_protocol_sample(
                    {"replay:afr": 14.7}, timestamp=3.0, received_monotonic=3.0
                )
                ctrl.unregister_can_protocol_tap("dbc_can")
                self.assertAlmostEqual(ctrl.model.protocol_values["replay:afr"], 14.7)
                self.assertNotIn("dbc:eng.rpm", ctrl.model.protocol_values)

                # 7) DbcCanPlugin._attach_live_tap unregisters stale tap on signal-less DBC.
                import types

                dbc_pl = DbcCanPlugin()
                fake_win = types.SimpleNamespace(controller=ctrl)
                dbc_pl.protocol.add_dbc_text(
                    'BO_ 256 MSG1: 8 ECU\n SG_ Sig1 : 0|8@1+ (1,0) [0|255] "" Vector__XXX\n'
                )
                dbc_pl._attach_live_tap(fake_win)
                assert ctrl.catalog is not None
                self.assertIn("dbc:msg1.sig1", ctrl.catalog)
                dbc_pl.protocol.clear_dbc()
                dbc_pl.protocol.add_dbc_text("BO_ 256 EMPTY_MSG: 8 ECU\n")
                dbc_pl._attach_live_tap(fake_win)
                assert ctrl.catalog is not None
                self.assertNotIn("dbc:msg1.sig1", ctrl.catalog)
            finally:
                ctrl.close(timeout=5.0)

    def test_plugin_bundled_rom_definition_discovery_and_explicit_registration(self):
        import json

        from nulz.controller import DashboardController
        from nulz.mcp.bridge import HeadlessWorkbenchBridge
        from nulz.plugins import create_plugin_host, verify_plugin_contract

        def _minimal_romdef_doc(xmlid: str, marker: str) -> dict[str, Any]:
            return {
                "schema_version": 1,
                "roms": [
                    {
                        "rom_id": {
                            "xmlid": xmlid,
                            "internal_id_address": 0,
                            "internal_id_string": marker,
                            "ecu_id": xmlid,
                            "file_size": 64,
                        },
                        "tables": [],
                    }
                ],
            }

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            plugins_dir = root / "plugins"
            plugins_dir.mkdir()

            # 1) Directory plugin with data/pack.toml pointing to custom split dir.
            dir_pl = plugins_dir / "acme_pack"
            (dir_pl / "data" / "custom-defs").mkdir(parents=True)
            (dir_pl / "plugin.toml").write_text(
                '[plugin]\nid = "acme.pack"\nname = "Acme Pack"\nversion = "1.0.0"\n'
                'api_version = "1.0"\nentrypoint = "entry:create_plugin"\n',
                encoding="utf-8",
            )
            (dir_pl / "entry.py").write_text(
                "from nulz_studio_sdk import PluginManifest\n"
                "class _P:\n"
                "    manifest = PluginManifest(\n"
                "        plugin_id='acme.pack', name='Acme Pack', version='1.0.0'\n"
                "    )\n"
                "    def register_core(self, ctx):\n"
                "        pass\n"
                "def create_plugin():\n"
                "    return _P()\n",
                encoding="utf-8",
            )
            (dir_pl / "data" / "pack.toml").write_text(
                '[pack]\nid = "acme.pack"\nrom_defs = "custom-defs"\n',
                encoding="utf-8",
            )
            (dir_pl / "data" / "custom-defs" / "syn1.romdef.json").write_text(
                json.dumps(_minimal_romdef_doc("SYN1", "SYN1_MARK")),
                encoding="utf-8",
            )

            # 2) Malicious pack.toml path traversal is ignored safely.
            outside_defs = root / "outside-defs"
            outside_defs.mkdir()
            (outside_defs / "esc.romdef.json").write_text(
                json.dumps(_minimal_romdef_doc("ESC1", "ESC1_MARK")),
                encoding="utf-8",
            )
            bad_pl = plugins_dir / "acme_escape"
            (bad_pl / "data").mkdir(parents=True)
            (bad_pl / "plugin.toml").write_text(
                '[plugin]\nid = "acme.escape"\nname = "Acme Escape"\nversion = "1.0.0"\n'
                'api_version = "1.0"\nentrypoint = "entry:create_plugin"\n',
                encoding="utf-8",
            )
            (bad_pl / "entry.py").write_text(
                "from nulz_studio_sdk import PluginManifest\n"
                "class _P:\n"
                "    manifest = PluginManifest(\n"
                "        plugin_id='acme.escape', name='Acme Escape', version='1.0.0'\n"
                "    )\n"
                "    def register_core(self, ctx):\n"
                "        pass\n"
                "def create_plugin():\n"
                "    return _P()\n",
                encoding="utf-8",
            )
            (bad_pl / "data" / "pack.toml").write_text(
                '[pack]\nid = "acme.escape"\nrom_defs = "../../../outside-defs"\n',
                encoding="utf-8",
            )

            # 3) ZIP plugin with split *.romdef.json under data/rom-defs/.
            zip_pl = plugins_dir / "acme_zip.zip"
            with zipfile.ZipFile(zip_pl, "w") as zf:
                zf.writestr(
                    "plugin.toml",
                    '[plugin]\nid = "acme.zip"\nname = "Acme Zip"\nversion = "1.0.0"\n'
                    'api_version = "1.0"\nentrypoint = "entry:create_plugin"\n',
                )
                zf.writestr(
                    "entry.py",
                    "from nulz_studio_sdk import PluginManifest\n"
                    "class _P:\n"
                    "    manifest = PluginManifest(\n"
                    "        plugin_id='acme.zip', name='Acme Zip', version='1.0.0'\n"
                    "    )\n"
                    "    def register_core(self, ctx):\n"
                    "        pass\n"
                    "def create_plugin():\n"
                    "    return _P()\n",
                )
                zf.writestr(
                    "data/rom-defs/syn2.romdef.json",
                    json.dumps(_minimal_romdef_doc("SYN2", "SYN2_MARK")),
                )

            # 4) Explicit register_rom_definition_source plugin (overrides & rolls back on unload).
            exp_pl = plugins_dir / "acme_explicit"
            (exp_pl / "extra").mkdir(parents=True)
            (exp_pl / "data" / "rom-defs").mkdir(parents=True)
            (exp_pl / "extra" / "syn3.romdef.json").write_text(
                json.dumps(_minimal_romdef_doc("SYN3", "SYN3_MARK")),
                encoding="utf-8",
            )
            (exp_pl / "data" / "rom-defs" / "ignored.romdef.json").write_text(
                json.dumps(_minimal_romdef_doc("IGN0", "IGN0_MARK")),
                encoding="utf-8",
            )
            (exp_pl / "plugin.toml").write_text(
                '[plugin]\nid = "acme.explicit"\nname = "Acme Explicit"\nversion = "1.0.0"\n'
                'api_version = "1.0"\nentrypoint = "entry:create_plugin"\n'
                'capabilities = ["rom_definition_source"]\n',
                encoding="utf-8",
            )
            (exp_pl / "entry.py").write_text(
                "from pathlib import Path\n"
                "from nulz_studio_sdk import PluginManifest\n"
                "class _P:\n"
                "    manifest = PluginManifest(\n"
                "        plugin_id='acme.explicit',\n"
                "        name='Acme Explicit',\n"
                "        version='1.0.0',\n"
                "        capabilities=('rom_definition_source',),\n"
                "    )\n"
                "    def register_core(self, ctx):\n"
                "        ctx.register_rom_definition_source(\n"
                "            Path(__file__).resolve().parent / 'extra'\n"
                "        )\n"
                "def create_plugin():\n"
                "    return _P()\n",
                encoding="utf-8",
            )

            report = verify_plugin_contract(exp_pl)
            self.assertTrue(report.passed, f"contract issues: {report.issues}")

            host = create_plugin_host(include_entry_points=False, plugin_dirs=(plugins_dir,))
            bundled = host.bundled_rom_definition_paths()
            self.assertIn((dir_pl / "data" / "custom-defs").resolve(), bundled)
            self.assertIn(zip_pl.resolve(), bundled)
            self.assertIn((exp_pl / "extra").resolve(), bundled)
            self.assertNotIn(outside_defs.resolve(), bundled)
            self.assertNotIn((exp_pl / "data" / "rom-defs").resolve(), bundled)

            # Metadata collection matches bundled_rom_definition_paths: explicit overrides default.
            from nulz.rom.def_manager import resolve_definition_source_display_info

            meta_sources = host.rom_definition_source_metadata()
            exp_meta_paths = [s.path for s in meta_sources if s.plugin_id == "acme.explicit"]
            self.assertEqual(exp_meta_paths, [(exp_pl / "extra").resolve()])
            exp_info = resolve_definition_source_display_info(
                exp_pl / "extra", plugin_sources=meta_sources
            )
            self.assertEqual(exp_info.display_name, "Acme Explicit ROM Definitions")
            self.assertEqual(exp_info.origin, "Plugin: Acme Explicit v1.0.0")

            # HeadlessMcpBridge auto-discovers bundled defs from plugin_host without defs_path.
            rom_bin = root / "syn2.bin"
            raw = bytearray(64)
            raw[0 : len(b"SYN2_MARK")] = b"SYN2_MARK"
            rom_bin.write_bytes(bytes(raw))
            ctrl = DashboardController(plugin_host=host)
            try:
                bridge = HeadlessWorkbenchBridge(ctrl)
                sess = bridge.open_rom(rom_bin)
                self.assertEqual(sess.definition.rom_id.xmlid, "SYN2")
            finally:
                ctrl.close(timeout=2.0)

            # Unloading plugin removes its bundled definition path cleanly.
            self.assertTrue(host.unload_plugin("acme.explicit"))
            self.assertNotIn((exp_pl / "extra").resolve(), host.bundled_rom_definition_paths())


if __name__ == "__main__":
    unittest.main()
