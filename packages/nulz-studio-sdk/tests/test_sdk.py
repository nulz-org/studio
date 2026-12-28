"""Standalone toolkit-free unit tests for nulz_studio_sdk (zero dependency on nulz)."""

from __future__ import annotations

import builtins
import importlib
import io
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path
from typing import Any
from unittest import mock

import nulz_studio_sdk as sdk
from nulz_studio_sdk import (
    DEFAULT_ENTRY_POINT_GROUP,
    PLUGIN_API_VERSION,
    UDS_DEFAULT_RX_ID,
    UDS_DEFAULT_TX_ID,
    WORKSPACE_VERSION,
    ByteChange,
    ChecksumDomainStatus,
    ChecksumReport,
    FrameRecord,
    IsoTpChannel,
    IsoTpConfig,
    IsoTpError,
    IsoTpTimeoutError,
    McpProtocolHandler,
    McpToolError,
    PluginContext,
    PluginHost,
    PluginManifest,
    RomFormatRegistry,
    TabSpec,
    ToolRegistry,
    ToolSpec,
    Transaction,
    UdsDidSpec,
    UdsProtocol,
    UdsSession,
    ValidationError,
    WidgetSpec,
    Workspace,
    is_api_compatible,
    neutral_default_workspace,
    parse_api_version,
    verify_plugin_contract,
)


def _write_plugin_dir(
    root: Path,
    *,
    plugin_id: str = "acme.sample",
    code: str,
    entrypoint: str = "plugin:create_plugin",
    capabilities: str = '["axis_binding"]',
    extra_files: dict[str, str] | None = None,
) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    (root / "plugin.toml").write_text(
        f"[plugin]\n"
        f'id = "{plugin_id}"\n'
        f'name = "Sample Plugin"\n'
        f'version = "1.0.0"\n'
        f'api_version = "1.0"\n'
        f'entrypoint = "{entrypoint}"\n'
        f"capabilities = {capabilities}\n",
        encoding="utf-8",
    )
    mod_file = entrypoint.split(":", 1)[0].replace(".", "/") + ".py"
    target = root / mod_file
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(code, encoding="utf-8")
    for rel, content in (extra_files or {}).items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
    return root


class StandaloneSdkSurfaceTest(unittest.TestCase):
    def test_public_surface_exports_and_version_parity(self) -> None:
        major, minor = parse_api_version(PLUGIN_API_VERSION)
        self.assertEqual(major, 1)
        self.assertGreaterEqual(minor, 0)
        for req_minor in range(minor + 1):
            self.assertTrue(is_api_compatible(f"{major}.{req_minor}", PLUGIN_API_VERSION))
        self.assertFalse(is_api_compatible(f"{major}.{minor + 1}", PLUGIN_API_VERSION))
        self.assertFalse(is_api_compatible(f"{major + 1}.0", PLUGIN_API_VERSION))
        self.assertEqual(DEFAULT_ENTRY_POINT_GROUP, "nulz.plugins")
        major_minor = ".".join(sdk.__version__.split(".", 2)[:2])
        self.assertEqual(major_minor, PLUGIN_API_VERSION)
        for name in sdk.__all__:
            self.assertTrue(hasattr(sdk, name), f"missing export {name!r}")

    def test_plugin_host_entry_point_group_default_and_override(self) -> None:
        default_host = PluginHost()
        self.assertEqual(default_host.entry_point_group, DEFAULT_ENTRY_POINT_GROUP)

        custom_host = PluginHost(entry_point_group="custom.plugins")
        self.assertEqual(custom_host.entry_point_group, "custom.plugins")

        with mock.patch("importlib.metadata.entry_points", return_value=()) as ep_mock:
            custom_host.load_core(include_entry_points=True)
            ep_mock.assert_called_once_with(group="custom.plugins")

        with mock.patch("importlib.metadata.entry_points", return_value=()) as ep_mock:
            custom_host.load_core(include_entry_points=True, entry_point_group="override.group")
            ep_mock.assert_called_once_with(group="override.group")

        with mock.patch("importlib.metadata.entry_points", return_value=()) as ep_mock:
            custom_host.load_core(include_entry_points=True, entry_point_group="")
            ep_mock.assert_not_called()

    def test_mcp_protocol_handler_defaults_and_tool_dispatch(self) -> None:
        registry = ToolRegistry()

        def _echo(args: dict[str, Any]) -> dict[str, Any]:
            if not args.get("msg"):
                raise ValidationError("msg is required")
            return {"echo": args["msg"]}

        registry.register(
            ToolSpec(
                name="demo_echo",
                description="Echo a message",
                input_schema={"type": "object"},
                handler=_echo,
                read_only=True,
            )
        )
        handler = McpProtocolHandler(registry)
        init_resp = handler.handle_payload(
            {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}}
        )
        assert isinstance(init_resp, dict)
        self.assertEqual(init_resp["result"]["serverInfo"]["name"], "nulz-mcp")

        ok_resp = handler.handle_payload(
            {
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {"name": "demo_echo", "arguments": {"msg": "ok"}},
            }
        )
        assert isinstance(ok_resp, dict)
        self.assertFalse(ok_resp["result"].get("isError", False))
        self.assertTrue(issubclass(ValidationError, McpToolError))

    def test_workspace_isotp_uds_and_rom_contracts_standalone(self) -> None:
        ws = neutral_default_workspace()
        self.assertEqual(ws.version, WORKSPACE_VERSION)
        tab = TabSpec(
            id="t1",
            name="Main",
            widgets=(
                WidgetSpec(id="w1", type="table", title="T", ids=("rpm",), x=0, y=0, w=8, h=4),
            ),
        )
        roundtrip = Workspace.from_dict(Workspace(active_tab_id="t1", tabs=(tab,)).to_dict())
        self.assertEqual(roundtrip.active_tab_id, "t1")
        self.assertEqual(roundtrip.tabs[0].widgets[0].id, "w1")

        self.assertEqual(UDS_DEFAULT_TX_ID, 0x7E0)
        self.assertEqual(UDS_DEFAULT_RX_ID, 0x7E8)
        did = UdsDidSpec(key="vbatt", label="Battery", did=0x1234, length=2, scale=0.01)
        self.assertAlmostEqual(did.decode(b"\x05\x00"), 12.8)
        self.assertEqual(UdsProtocol.protocol_id, "uds")
        self.assertTrue(issubclass(IsoTpTimeoutError, IsoTpError))
        self.assertEqual(IsoTpConfig(tx_id=0x7E0, rx_id=0x7E8).tx_id, 0x7E0)
        self.assertIsNotNone(IsoTpChannel)
        self.assertIsNotNone(UdsSession)

        tx = Transaction("edit", "tbl-1", (ByteChange(0x10, b"\x01", b"\x02"),))
        self.assertEqual(tx.changes[0].after, b"\x02")
        report = ChecksumReport(
            layout_key="test",
            domains=(ChecksumDomainStatus("d0", "sum16", 0x10, 0x1234, 0x1234),),
        )
        self.assertTrue(report.valid)
        self.assertEqual(RomFormatRegistry().providers(), ())

        rx_frame = FrameRecord(0x6FE, b"\x01\x02", 1.0, 2.0)
        self.assertFalse(rx_frame.is_tx)
        tx_frame = FrameRecord(0x6FF, b"\xaa\xbb", is_tx=True)
        self.assertTrue(tx_frame.is_tx)
        self.assertNotEqual(tx_frame, FrameRecord(0x6FF, b"\xaa\xbb"))


class VerifyPluginContractBoundariesTest(unittest.TestCase):
    def test_valid_plugin_with_lazy_qt_import_passes(self) -> None:
        code = (
            "from nulz_studio_sdk import AxisBindingRule, PluginContext, PluginManifest\n"
            "class _P:\n"
            "    manifest = PluginManifest(\n"
            "        plugin_id='acme.good', name='Good', version='1.0.0',\n"
            "        capabilities=('axis_binding', 'status_pill'),\n"
            "    )\n"
            "    def register_core(self, ctx: PluginContext) -> None:\n"
            "        rule = AxisBindingRule('acme.r1', 'rpm', units_all=('rpm',))\n"
            "        ctx.register_axis_binding(rule)\n"
            "    def register_ui(self, ctx) -> None:\n"
            "        from PySide6.QtWidgets import QLabel\n"
            "        del ctx, QLabel\n"
            "def create_plugin(): return _P()\n"
        )
        with tempfile.TemporaryDirectory() as td:
            pdir = _write_plugin_dir(
                Path(td) / "good",
                plugin_id="acme.good",
                code=code,
                capabilities='["axis_binding", "status_pill"]',
            )
            report = verify_plugin_contract(pdir)
            self.assertTrue(report.passed, msg=str(report.issues))
            self.assertEqual(report.errors, ())
            self.assertIn("axis_binding", report.owned_capabilities)

            zip_path = Path(td) / "good.zip"
            with zipfile.ZipFile(zip_path, "w") as zf:
                zf.write(pdir / "plugin.toml", "plugin.toml")
                zf.write(pdir / "plugin.py", "plugin.py")
            zip_report = verify_plugin_contract(zip_path)
            self.assertTrue(zip_report.passed, msg=str(zip_report.issues))

    def test_rejects_forbidden_nulz_core_import_in_any_module(self) -> None:
        main_code = (
            "from nulz_studio_sdk import PluginManifest\n"
            "class _P:\n"
            "    manifest = PluginManifest(\n"
            "        plugin_id='acme.bad_nulz', name='Bad', version='1.0.0'\n"
            "    )\n"
            "    def register_core(self, ctx): pass\n"
            "def create_plugin(): return _P()\n"
        )
        helper_code = (
            "from typing import TYPE_CHECKING\n"
            "if TYPE_CHECKING:\n"
            "    from nulz.rom.engine import RomSession\n"
        )
        with tempfile.TemporaryDirectory() as td:
            pdir = _write_plugin_dir(
                Path(td) / "bad_nulz",
                plugin_id="acme.bad_nulz",
                code=main_code,
                capabilities="[]",
                extra_files={"helper.py": helper_code},
            )
            report = verify_plugin_contract(pdir)
            self.assertFalse(report.passed)
            self.assertTrue(
                any(i.code == "forbidden_nulz_import" for i in report.errors),
                msg=str(report.issues),
            )

    def test_rejects_top_level_qt_import_on_entrypoint(self) -> None:
        code = (
            "from PySide6.QtWidgets import QLabel\n"
            "from nulz_studio_sdk import PluginManifest\n"
            "class _P:\n"
            "    manifest = PluginManifest(\n"
            "        plugin_id='acme.bad_qt', name='BadQt', version='1.0.0'\n"
            "    )\n"
            "    def register_core(self, ctx): pass\n"
            "def create_plugin(): return _P()\n"
        )
        with tempfile.TemporaryDirectory() as td:
            pdir = _write_plugin_dir(
                Path(td) / "bad_qt",
                plugin_id="acme.bad_qt",
                code=code,
                capabilities="[]",
            )
            report = verify_plugin_contract(pdir)
            self.assertFalse(report.passed)
            self.assertTrue(
                any(i.code == "top_level_qt_import" for i in report.errors),
                msg=str(report.issues),
            )

    def test_rejects_runtime_qt_import_during_register_core(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            fake_site = Path(td) / "fake_site"
            fake_qt = fake_site / "PySide6"
            fake_qt.mkdir(parents=True)
            (fake_qt / "__init__.py").write_text("", encoding="utf-8")

            class _RuntimeQtPlugin:
                manifest = PluginManifest(
                    plugin_id="acme.runtime_qt",
                    name="RuntimeQt",
                    version="1.0.0",
                )

                def register_core(self, ctx: PluginContext) -> None:
                    del ctx
                    importlib.import_module("PySide6")

            had_qt = "PySide6" in sys.modules
            prev_mod = sys.modules.pop("PySide6", None)
            sys.path.insert(0, str(fake_site))
            try:
                report = verify_plugin_contract(_RuntimeQtPlugin())
                self.assertFalse(report.passed)
                self.assertTrue(
                    any(i.code == "runtime_qt_import" for i in report.errors),
                    msg=str(report.issues),
                )
                # Even when PySide6 is ALREADY present in sys.modules (e.g. desktop Qt process),
                # runtime import tracing must still catch Qt imports executed inside register_core.
                importlib.import_module("PySide6")
                self.assertIn("PySide6", sys.modules)
                report_preloaded = verify_plugin_contract(_RuntimeQtPlugin())
                self.assertFalse(report_preloaded.passed)
                self.assertTrue(
                    any(i.code == "runtime_qt_import" for i in report_preloaded.errors),
                    msg=str(report_preloaded.issues),
                )
            finally:
                sys.path.remove(str(fake_site))
                sys.modules.pop("PySide6", None)
                if had_qt and prev_mod is not None:
                    sys.modules["PySide6"] = prev_mod

    def test_rejects_nulz_qt_ui_by_default_and_honors_opt_in(self) -> None:
        code = (
            "from nulz_studio_sdk import PluginManifest\n"
            "class _P:\n"
            "    manifest = PluginManifest(\n"
            "        plugin_id='acme.ui_hook', name='UiHook', version='1.0.0'\n"
            "    )\n"
            "    def register_core(self, ctx): pass\n"
            "    def register_ui(self, ctx):\n"
            "        from nulz.qt_ui.services import QtDialogService\n"
            "        del ctx, QtDialogService\n"
            "def create_plugin(): return _P()\n"
        )
        with tempfile.TemporaryDirectory() as td:
            pdir = _write_plugin_dir(
                Path(td) / "ui_hook",
                plugin_id="acme.ui_hook",
                code=code,
                capabilities="[]",
            )
            default_report = verify_plugin_contract(pdir)
            self.assertFalse(default_report.passed)
            self.assertTrue(
                any(i.code == "forbidden_nulz_import" for i in default_report.errors),
                msg=str(default_report.issues),
            )
            opt_in_report = verify_plugin_contract(pdir, allow_internal_ui_imports=True)
            self.assertTrue(opt_in_report.passed, msg=str(opt_in_report.issues))

    def test_rejects_dynamic_nulz_import_inside_register_core(self) -> None:
        code = (
            "import importlib\n"
            "from nulz_studio_sdk import PluginManifest\n"
            "class _P:\n"
            "    manifest = PluginManifest(plugin_id='acme.dyn', name='Dyn', version='1.0.0')\n"
            "    def register_core(self, ctx):\n"
            "        del ctx\n"
            "        try:\n"
            "            importlib.import_module('nulz' + '.brand')\n"
            "        except ModuleNotFoundError:\n"
            "            pass\n"
            "def create_plugin(): return _P()\n"
        )
        with tempfile.TemporaryDirectory() as td:
            pdir = _write_plugin_dir(
                Path(td) / "dyn_nulz",
                plugin_id="acme.dyn",
                code=code,
                capabilities="[]",
            )
            report = verify_plugin_contract(pdir)
            self.assertFalse(report.passed)
            self.assertTrue(
                any(i.code == "forbidden_nulz_import" for i in report.errors),
                msg=str(report.issues),
            )

    def test_audit_core_imports_in_flight_wrapper_survives_teardown(self) -> None:
        from nulz_studio_sdk._verify_ast import audit_core_imports

        with audit_core_imports(check_nulz=True):
            saved_builtin_import = builtins.__import__
            saved_import_module = importlib.import_module
        mod_a = saved_builtin_import("json")
        mod_b = saved_import_module("json")
        self.assertEqual(mod_a.__name__, "json")
        self.assertIs(mod_a, mod_b)

    def test_verify_ignores_other_thread_qt_and_preserves_unrelated_plugin_modules(self) -> None:
        fake_qt_name = "PySide6._fake_lazy_gui_test"
        other_plugin_name = "_nulz_plugin_unrelated_active_deadbeef"
        code = (
            "import sys, threading\n"
            "from types import ModuleType\n"
            "from nulz_studio_sdk import PluginManifest\n"
            "class _P:\n"
            "    manifest = PluginManifest(\n"
            "        plugin_id='acme.concurrent', name='C', version='1.0.0'\n"
            "    )\n"
            "    def register_core(self, ctx):\n"
            "        del ctx\n"
            "        def _other_thread():\n"
            f"            sys.modules[{fake_qt_name!r}] = ModuleType({fake_qt_name!r})\n"
            f"            other = ModuleType({other_plugin_name!r})\n"
            "            other.__file__ = '/unrelated/plugins/other/plugin.py'\n"
            f"            sys.modules[{other_plugin_name!r}] = other\n"
            "        t = threading.Thread(target=_other_thread)\n"
            "        t.start()\n"
            "        t.join()\n"
            "def create_plugin(): return _P()\n"
        )
        try:
            with tempfile.TemporaryDirectory() as td:
                pdir = _write_plugin_dir(
                    Path(td) / "concurrent",
                    plugin_id="acme.concurrent",
                    code=code,
                    capabilities="[]",
                )
                pre_plugin_mods = {k for k in sys.modules if k.startswith("_nulz_plugin_")}
                report = verify_plugin_contract(pdir)
                self.assertTrue(report.passed, msg=str(report.issues))
                self.assertIn(other_plugin_name, sys.modules)
                leaked = {
                    k
                    for k in sys.modules
                    if k.startswith("_nulz_plugin_")
                    and k not in pre_plugin_mods
                    and k != other_plugin_name
                }
                self.assertEqual(leaked, set())

                # Also verify zip plugin cleans up its staged namespace root and leaf modules
                # without touching unrelated _nulz_plugin_* entries.
                zip_path = Path(td) / "concurrent.zip"
                with zipfile.ZipFile(zip_path, "w") as zf:
                    zf.write(pdir / "plugin.toml", "plugin.toml")
                    zf.write(pdir / "plugin.py", "plugin.py")
                zip_report = verify_plugin_contract(zip_path)
                self.assertTrue(zip_report.passed, msg=str(zip_report.issues))
                self.assertIn(other_plugin_name, sys.modules)
                leaked_zip = {
                    k
                    for k in sys.modules
                    if k.startswith("_nulz_plugin_")
                    and k not in pre_plugin_mods
                    and k != other_plugin_name
                }
                self.assertEqual(leaked_zip, set())
        finally:
            sys.modules.pop(fake_qt_name, None)
            sys.modules.pop(other_plugin_name, None)

    def test_zip_ast_scan_fails_closed_when_python_sources_exceed_limit(self) -> None:
        from nulz_studio_sdk import _verify_ast

        plugin_code = (
            "from nulz_studio_sdk import PluginManifest\n"
            "class _P:\n"
            "    manifest = PluginManifest(plugin_id='acme.bigzip', name='Big', version='1.0.0')\n"
            "    def register_core(self, ctx): pass\n"
            "def create_plugin(): return _P()\n"
        )
        with tempfile.TemporaryDirectory() as td:
            pdir = _write_plugin_dir(
                Path(td) / "bigzip",
                plugin_id="acme.bigzip",
                code=plugin_code,
                capabilities="[]",
                extra_files={
                    "a_pad.py": "# " + ("x" * 180) + "\n",
                    "z_evil.py": "import nulz.core\n",
                },
            )
            zip_path = Path(td) / "bigzip.zip"
            with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
                for name in ("plugin.toml", "plugin.py", "a_pad.py", "z_evil.py"):
                    zf.write(pdir / name, name)

            with mock.patch.object(_verify_ast, "_MAX_ZIP_TOTAL_BYTES", 100):
                with self.assertRaises(ValueError):
                    _verify_ast.scan_plugin_path_imports(zip_path)
                report = verify_plugin_contract(zip_path)
                self.assertFalse(report.passed)
                self.assertTrue(
                    any(i.code == "invalid_package" for i in report.errors),
                    msg=str(report.issues),
                )

            # Even if ZIP header file_size is spoofed smaller than the actual stream,
            # chunked reading must fail closed as soon as actual bytes exceed the budget
            # without draining the rest of the stream.
            class _CountingBytesIO(io.BytesIO):
                def __init__(self, data: bytes) -> None:
                    super().__init__(data)
                    self.read_total = 0

                def read(self, size: int | None = -1) -> bytes:
                    chunk = super().read(size)
                    self.read_total += len(chunk)
                    return chunk

            spoofed_info = zipfile.ZipInfo("a_pad.py")
            spoofed_info.file_size = 10
            stream = _CountingBytesIO(b"x" * 10000)
            fake_archive = mock.MagicMock(spec=zipfile.ZipFile)
            fake_archive.open.return_value = stream

            with (
                mock.patch.object(_verify_ast, "_MAX_ZIP_TOTAL_BYTES", 100),
                self.assertRaises(ValueError),
            ):
                _verify_ast._read_zip_member_bounded(fake_archive, spoofed_info, 100)
            self.assertEqual(stream.read_total, 101)

    def test_ui_scoped_bus_and_audio_hooks(self) -> None:
        from nulz_studio_sdk import PluginHost

        # UiPluginContext scoped CAN RX, bus lifecycle, and audio cue hooks + atomic rollback.
        win_rx_log: list[tuple[Any, ...]] = []
        win_lc_log: list[tuple[Any, ...]] = []
        pump_rx_log: list[tuple[Any, ...]] = []
        raw_rx_log: list[tuple[Any, ...]] = []
        raw_lc_log: list[tuple[Any, ...]] = []
        cues: list[str] = []

        class _FakeCtrl:
            def add_can_rx_listener(
                self, arb_id: int | None, cb: Any, *, live_only: bool = False
            ) -> None:
                raw_rx_log.append(("add", arb_id, cb, live_only))

            def remove_can_rx_listener(self, cb: Any) -> None:
                raw_rx_log.append(("remove", cb))

            def add_pump_can_rx_listener(
                self, arb_id: int | None, cb: Any, *, live_only: bool = True
            ) -> None:
                pump_rx_log.append(("add", arb_id, cb, live_only))

            def remove_pump_can_rx_listener(self, cb: Any) -> None:
                pump_rx_log.append(("remove", cb))

            def add_bus_lifecycle_listener(self, cb: Any) -> None:
                raw_lc_log.append(("add", cb))

            def remove_bus_lifecycle_listener(self, cb: Any) -> None:
                raw_lc_log.append(("remove", cb))

        class _BridgeWin:
            def __init__(self) -> None:
                self.controller = _FakeCtrl()

            def register_can_rx_listener(
                self, arb_id: int | None, cb: Any, *, live_only: bool = True
            ) -> None:
                win_rx_log.append(("add", arb_id, cb, live_only))

            def unregister_can_rx_listener(self, cb: Any) -> None:
                win_rx_log.append(("remove", cb))

            def register_bus_lifecycle_listener(self, cb: Any) -> None:
                win_lc_log.append(("add", cb))

            def unregister_bus_lifecycle_listener(self, cb: Any) -> None:
                win_lc_log.append(("remove", cb))

            def play_audio_cue(self, cue_id: str) -> None:
                cues.append(cue_id)

        class _HeadlessWin:
            def __init__(self) -> None:
                self.controller = _FakeCtrl()

            def play_audio_cue(self, cue_id: str) -> None:
                cues.append(cue_id)

        def _on_rx(_arb: int, _data: bytes) -> None:
            pass

        def _on_lc(_ev: str) -> None:
            pass

        test_case = self

        class _UiHookPlugin:
            manifest = PluginManifest(
                plugin_id="acme.ui_hooks",
                name="Acme UI Hooks",
                version="1.0.0",
                api_version=PLUGIN_API_VERSION,
                capabilities=(),
            )

            def register_core(self, ctx: PluginContext) -> None:
                del ctx

            def register_ui(self, ctx: Any) -> None:
                ctx.register_can_rx_listener(0x6F8, _on_rx)
                ctx.register_bus_lifecycle_listener(_on_lc)
                ctx.play_audio_cue("stream_start")
                with test_case.assertRaises(TypeError):
                    ctx.register_can_rx_listener(True, _on_rx)

        # 1. Window bridge path (standard Qt shell).
        host = PluginHost()
        host.register_builtin(_UiHookPlugin())
        host.load_core(include_entry_points=False, plugin_dirs=())
        host.load_ui(_BridgeWin())

        self.assertEqual(win_rx_log, [("add", 0x6F8, _on_rx, True)])
        self.assertEqual(win_lc_log, [("add", _on_lc)])
        self.assertEqual(raw_rx_log, [])
        self.assertEqual(raw_lc_log, [])
        self.assertEqual(cues, ["stream_start"])

        host.unload_plugin("acme.ui_hooks")
        self.assertEqual(win_rx_log[-1], ("remove", _on_rx))
        self.assertEqual(win_lc_log[-1], ("remove", _on_lc))

        # 2. Fallback path without window bridge: CAN RX falls back strictly to
        #    controller pump-thread dispatch, and bus lifecycle never attaches
        #    unmarshaled to controller.add_bus_lifecycle_listener.
        host2 = PluginHost()
        host2.register_builtin(_UiHookPlugin())
        host2.load_core(include_entry_points=False, plugin_dirs=())
        host2.load_ui(_HeadlessWin())

        self.assertEqual(pump_rx_log, [("add", 0x6F8, _on_rx, True)])
        self.assertEqual(raw_rx_log, [])
        self.assertEqual(raw_lc_log, [])

        host2.unload_plugin("acme.ui_hooks")
        self.assertEqual(pump_rx_log[-1], ("remove", _on_rx))
        self.assertEqual(raw_lc_log, [])

    def test_can_frame_decoder_registry_caches_sorted_providers_without_per_frame_sort(
        self,
    ) -> None:
        class _PriorityTrackingDecoder:
            def __init__(self, decoder_id: str, priority: int, tag: str) -> None:
                self.decoder_id = decoder_id
                self.display_name = decoder_id
                self._priority = priority
                self._tag = tag
                self.priority_reads = 0

            @property
            def priority(self) -> int:
                self.priority_reads += 1
                return self._priority

            def decode_frame(
                self,
                can_id: int,
                data: bytes,
                *,
                is_extended_id: bool = False,
                timestamp: float = 0.0,
            ) -> dict[str, float] | None:
                del data, is_extended_id, timestamp
                if can_id == 0x200:
                    return {self._tag: 1.0, "winner": float(self._priority)}
                return None

        reg = sdk.CanFrameDecoderRegistry()
        low = _PriorityTrackingDecoder("dec.low", 50, "low")
        high = _PriorityTrackingDecoder("dec.high", 10, "high")
        reg.register(low)
        reg.register(high)

        cached_tuple = reg.providers()
        self.assertEqual([p.decoder_id for p in cached_tuple], ["dec.high", "dec.low"])
        self.assertIs(reg.providers(), cached_tuple)

        reads_before = (low.priority_reads, high.priority_reads)
        for _ in range(500):
            decoded = reg.decode_frame(0x200, b"\x00" * 8)
            self.assertEqual(decoded, {"high": 1.0, "low": 1.0, "winner": 50.0})
        # decode_frame() never re-reads priorities or resorts per frame.
        self.assertEqual((low.priority_reads, high.priority_reads), reads_before)

        # Replacing or unregistering refreshes the cached sorted tuple immediately.
        higher = _PriorityTrackingDecoder("dec.low", 5, "low_promoted")
        reg.register(higher, replace=True)
        updated_tuple = reg.providers()
        self.assertIsNot(updated_tuple, cached_tuple)
        self.assertEqual([p.decoder_id for p in updated_tuple], ["dec.low", "dec.high"])
        self.assertEqual(
            reg.decode_frame(0x200, b"\x00" * 8),
            {"low_promoted": 1.0, "high": 1.0, "winner": 10.0},
        )

        reg.unregister("dec.low")
        self.assertEqual([p.decoder_id for p in reg.providers()], ["dec.high"])
        self.assertEqual(reg.decode_frame(0x200, b"\x00" * 8), {"high": 1.0, "winner": 10.0})

    def test_can_frame_decoder_registry_register_is_atomic_on_invalid_priority(self) -> None:
        class _Decoder:
            def __init__(self, decoder_id: str, priority: Any) -> None:
                self.decoder_id = decoder_id
                self.display_name = decoder_id
                self.priority = priority

            def decode_frame(
                self,
                can_id: int,
                data: bytes,
                *,
                is_extended_id: bool = False,
                timestamp: float = 0.0,
            ) -> dict[str, float] | None:
                del can_id, data, is_extended_id, timestamp
                return {self.decoder_id: 1.0}

        reg = sdk.CanFrameDecoderRegistry()
        ok = _Decoder("dec.ok", 20)
        reg.register(ok, replace=False)

        # Invalid priority on new registration raises without poisoning _providers/_order/cache.
        with self.assertRaises(ValueError):
            reg.register(_Decoder("dec.bad", "not-an-int"), replace=False)
        self.assertIsNone(reg.get("dec.bad"))
        self.assertEqual(reg.providers(), (ok,))

        # Subsequent registrations (other decoders and the failed id with valid priority) work.
        good2 = _Decoder("dec.good2", 10)
        reg.register(good2, replace=False)
        self.assertEqual([p.decoder_id for p in reg.providers()], ["dec.good2", "dec.ok"])
        fixed = _Decoder("dec.bad", 30)
        reg.register(fixed, replace=False)
        self.assertEqual(
            [p.decoder_id for p in reg.providers()], ["dec.good2", "dec.ok", "dec.bad"]
        )

        # Invalid priority with replace=True leaves the prior valid provider intact.
        with self.assertRaises(TypeError):
            reg.register(_Decoder("dec.ok", None), replace=True)
        self.assertIs(reg.get("dec.ok"), ok)
        self.assertEqual(reg.providers(), (good2, ok, fixed))


if __name__ == "__main__":
    unittest.main()
