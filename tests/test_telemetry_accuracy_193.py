"""Tests for analytics accuracy: agent errors, ROM edit/export, MCP, locale, error_kind (#193)."""

from __future__ import annotations

import json
import plistlib
import sys
import types
from typing import TYPE_CHECKING, Any, cast
from unittest import mock

from nulz_studio_sdk.isotp_errors import IsoTpTimeoutError
from nulz_studio_sdk.protocols import NegativeResponseError
from nulz_studio_sdk.transport import TransportError, UnsupportedProtocolError

from nulz import _analytics_locale, analytics
from nulz._diagnostics_ltv import ConfirmationRequiredError
from nulz.agent.chat_turn import TurnOptions, execute_chat_turn
from nulz.agent.engine import EngineConfig, EngineError
from nulz.mcp.protocol import CHAT_TOOL_NAMES, McpProtocolHandler, ToolRegistry
from nulz.mcp.server import DashboardMcpServer, _LoopbackHttpServer, _McpRequestHandler
from nulz.rom.checksums import ChecksumRegistry
from nulz.rom.defs import parse_rom_definition_dict
from nulz.rom.engine import RomSession
from nulz.rom.ops import apply_pclink_math, nudge_selection, paste_selection_tsv
from nulz.transport.j2534_defs import (
    J2534_ERR_CHANNEL_IN_USE,
    J2534_ERR_DEVICE_NOT_CONNECTED,
    J2534_ERR_TIMEOUT,
    J2534Error,
)

if TYPE_CHECKING:
    from pathlib import Path

    import pytest


def _sample_rom_session() -> RomSession:
    u8_raw = {"name": "u8_raw", "units": "raw", "expression": "x", "inverse": "x", "format": "%.0f"}
    u8_pct = {
        "name": "u8_pct",
        "units": "%",
        "expression": "x*0.5",
        "inverse": "x*2",
        "format": "%.1f",
    }
    defn = parse_rom_definition_dict(
        {
            "rom_id": {
                "xmlid": "TEST_TELEM_ROM",
                "internal_id_address": 0,
                "internal_id_string": "TELEM",
                "file_size": 256,
            },
            "tables": [
                {
                    "id": "tbl_3d",
                    "name": "Main Fuel",
                    "type": "3D",
                    "category": "Fuel",
                    "address": 0x10,
                    "mirrors": [0x50],
                    "storage_type": "uint8",
                    "endian": "big",
                    "size_x": 3,
                    "size_y": 2,
                    "scaling": u8_raw,
                    "scalings": [u8_raw, u8_pct],
                    "x_axis": {
                        "name": "RPM",
                        "kind": "rom",
                        "address": 0x30,
                        "mirrors": [0x70],
                        "storage_type": "uint8",
                        "endian": "big",
                        "length": 3,
                        "scaling": u8_raw,
                    },
                    "y_axis": {
                        "name": "Load",
                        "kind": "static",
                        "static_values": [10, 20],
                        "scaling": u8_raw,
                    },
                },
                {
                    "id": "tbl_2d",
                    "name": "Warmup Curve",
                    "type": "2D",
                    "category": "Fuel",
                    "address": 0x80,
                    "storage_type": "uint8",
                    "endian": "big",
                    "size_x": 4,
                    "size_y": 1,
                    "scaling": u8_raw,
                },
                {
                    "id": "tbl_1d",
                    "name": "Rev Limit",
                    "type": "1D",
                    "category": "Limits",
                    "address": 0x90,
                    "storage_type": "uint8",
                    "endian": "big",
                    "size_x": 1,
                    "size_y": 1,
                    "scaling": u8_raw,
                },
                {
                    "id": "tbl_sw",
                    "name": "Valet Switch",
                    "type": "Switch",
                    "category": "Flags",
                    "address": 0xA0,
                    "storage_type": "bloblist",
                    "endian": "big",
                    "size_x": 1,
                    "size_y": 1,
                    "states": [
                        {"name": "OFF", "data": "00"},
                        {"name": "ON", "data": "01"},
                    ],
                },
                {
                    "id": "tbl_bits",
                    "name": "Feature Bits",
                    "type": "BitwiseSwitch",
                    "category": "Flags",
                    "address": 0xB0,
                    "storage_type": "uint8",
                    "endian": "big",
                    "size_x": 1,
                    "size_y": 1,
                    "bits": [
                        {"name": "Bit0", "position": 0},
                        {"name": "Bit1", "position": 1},
                        {"name": "Bit2", "position": 2},
                    ],
                },
            ],
        }
    )
    buf = bytearray(256)
    buf[0:5] = b"TELEM"
    buf[0x10:0x16] = bytes([10, 20, 30, 40, 50, 60])
    buf[0x50:0x56] = bytes([10, 20, 30, 40, 50, 60])
    buf[0x30:0x33] = bytes([10, 20, 30])
    buf[0x70:0x73] = bytes([10, 20, 30])
    buf[0x80:0x84] = bytes([5, 10, 15, 20])
    buf[0x90] = 70
    return RomSession(defn, bytes(buf), checksum_registry=ChecksumRegistry(()))


def test_agent_turn_finished_error_is_emitted_with_engine_and_error_kind(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    events: list[tuple[str, dict[str, Any]]] = []
    monkeypatch.setattr(analytics, "track", lambda n, p=None: events.append((n, dict(p or {}))))
    monkeypatch.setattr(analytics, "capture_exception", lambda *a, **kw: None)

    def _run_with_error(
        exc: Exception, *, cancel_before_start: bool = False
    ) -> list[tuple[str, dict[str, Any]]]:
        events.clear()
        meta = types.SimpleNamespace(
            session_id="s1",
            title="New Chat",
            thread_id=None,
            context_usage=types.SimpleNamespace(near_limit=False),
        )
        grant = types.SimpleNamespace(
            token="test-grant",  # noqa: S106
            activate=lambda **_kw: lambda: None,
        )
        agent_settings = types.SimpleNamespace(
            engine="claude",
            auto_compact=False,
            cli_tool_policy="allow_all",
            mcp_scope="all",
            rom_edit_policy="ask",
        )
        ctrl = types.SimpleNamespace(settings=types.SimpleNamespace(agent=agent_settings))
        agent = types.SimpleNamespace(
            active_session_id="s1",
            is_session_deleted=lambda _sid: False,
            store=types.SimpleNamespace(load_metadata=lambda _sid: meta),
            bridge=types.SimpleNamespace(controller=lambda: ctrl),
            runtime_hub=types.SimpleNamespace(
                persist_user_message_and_begin_turn=lambda _sid, _msg: None,
                report_turn_error=lambda _sid, _err: None,
                finish_turn=lambda *_a, **_kw: None,
            ),
            set_status_if_not_cancelled=lambda *_a, **_kw: True,
            set_active_qa_recorder=lambda *_a, **_kw: None,
            is_cancel_requested_for=lambda _sid: cancel_before_start,
            build_engine_config=lambda session_id: EngineConfig(
                engine="claude",
                cwd=tmp_path,
            ),
            get_engine=lambda _name, session_id: types.SimpleNamespace(
                run_turn=mock.Mock(side_effect=exc)
            ),
            require_session_grant=lambda _sid: grant,
            build_mcp_endpoints=lambda _tok, read_only=False: (),
            emit_event=lambda *_a, **_kw: None,
        )
        with (
            mock.patch("nulz.agent.chat_turn._compute_title_flags", return_value=mock.MagicMock()),
            mock.patch(
                "nulz.agent.chat_turn._prepare_turn_request",
                return_value=types.SimpleNamespace(known_mcp_tools=frozenset()),
            ),
            mock.patch("nulz.agent.chat_turn._persist_turn_result"),
        ):
            execute_chat_turn(cast("Any", agent), "hello", TurnOptions(session_id="s1"))
        return list(events)

    # 1) EngineError inside _run_configured_engine_turn must NOT drop agent_turn_finished.
    evs1 = _run_with_error(EngineError("CLI binary '/secret/path/claude' not found"))
    assert [n for n, _ in evs1] == ["agent_turn_sent", "agent_turn_finished"]
    assert evs1[1][1]["engine"] == "claude"
    assert evs1[1][1]["outcome"] == "error"
    assert evs1[1][1]["error_kind"] == "binary_not_found"

    # 2) Idle timeout EngineError -> idle_timeout.
    evs2 = _run_with_error(EngineError("Agent idle timeout after 120s"))
    assert evs2[1][1]["outcome"] == "error"
    assert evs2[1][1]["error_kind"] == "idle_timeout"

    # 3) Unexpected RuntimeError -> unexpected_error.
    evs3 = _run_with_error(RuntimeError("sensitive C:\\Users\\alice\\rom.bin boom"))
    assert evs3[1][1]["outcome"] == "error"
    assert evs3[1][1]["error_kind"] == "unexpected_error"

    # 4) Pre-start cancel emits neither sent nor finished.
    evs4 = _run_with_error(RuntimeError("unused"), cancel_before_start=True)
    assert evs4 == []

    # 5) Empty AgentSettings.engine failing inside build_engine_config emits engine="none".
    events.clear()
    meta_empty = types.SimpleNamespace(
        session_id="s2",
        title="New Chat",
        thread_id=None,
        context_usage=types.SimpleNamespace(near_limit=False),
    )
    empty_agent_settings = types.SimpleNamespace(engine="", auto_compact=False)
    empty_ctrl = types.SimpleNamespace(settings=types.SimpleNamespace(agent=empty_agent_settings))
    unconfigured_agent = types.SimpleNamespace(
        active_session_id="s2",
        is_session_deleted=lambda _sid: False,
        store=types.SimpleNamespace(load_metadata=lambda _sid: meta_empty),
        bridge=types.SimpleNamespace(controller=lambda: empty_ctrl),
        runtime_hub=types.SimpleNamespace(
            persist_user_message_and_begin_turn=lambda _sid, _msg: None,
            report_turn_error=lambda _sid, _err: None,
            finish_turn=lambda *_a, **_kw: None,
        ),
        set_status_if_not_cancelled=lambda *_a, **_kw: True,
        set_active_qa_recorder=lambda *_a, **_kw: None,
        is_cancel_requested_for=lambda _sid: False,
        build_engine_config=mock.Mock(
            side_effect=EngineError("No CLI agent engine selected in Settings.")
        ),
    )
    with mock.patch("nulz.agent.chat_turn._compute_title_flags", return_value=mock.MagicMock()):
        execute_chat_turn(cast("Any", unconfigured_agent), "hi", TurnOptions(session_id="s2"))
    assert len(events) == 1
    assert events[0][0] == "agent_turn_finished"
    assert events[0][1]["engine"] == "none"
    assert events[0][1]["outcome"] == "error"
    assert events[0][1]["error_kind"] == "not_configured"


def test_rom_table_edited_reports_real_widget_type_op_and_cells_count(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    recorded: list[tuple[str, str, int]] = []
    monkeypatch.setattr(
        analytics,
        "record_rom_table_edit",
        lambda *, widget_type, op, cells_count=1: recorded.append((widget_type, op, cells_count)),
    )

    sess = _sample_rom_session()

    # 3D math edit on 4 cells (table has a mirror -> must NOT double-count to 8!).
    apply_pclink_math(sess, "tbl_3d", [(0, 0), (0, 1), (1, 0), (1, 1)], "+1")
    assert recorded[-1] == ("rom3d", "math", 4)

    # 3D axis edit on 2 points (axis has a mirror -> must NOT double-count!).
    sess.write_axis_values("tbl_3d", "x", {0: 15.0, 2: 35.0}, label="MCP: private user rationale")
    assert recorded[-1] == ("rom3d", "axis_edit", 2)

    # 2D nudge on 3 cells.
    nudge_selection(sess, "tbl_2d", [(0, 0), (0, 1), (0, 2)], steps=2)
    assert recorded[-1] == ("rom2d", "nudge", 3)

    # 2D paste TSV on 2 cells.
    paste_selection_tsv(sess, "tbl_2d", (0, 0), "42\t43")
    assert recorded[-1] == ("rom2d", "paste", 2)

    # 1D parameter edit.
    sess.write_table_cells("tbl_1d", {(0, 0): 75.0}, label="Edit parameter")
    assert recorded[-1] == ("romparams", "cell_edit", 1)

    # Switch edit.
    sess.write_switch_state("tbl_sw", "ON")
    assert recorded[-1] == ("romparams", "switch", 1)

    # Bitwise multi-bit edit (2 bits toggled -> cells_count == 2).
    sess.write_bitwise_bits("tbl_bits", {"Bit0": True, "Bit2": True})
    assert recorded[-1] == ("romparams", "bitwise", 2)

    # Cross-ROM copy of bitwise bits preserves op="copy_table".
    sess.write_bitwise_bits("tbl_bits", {"Bit1": True}, label="Copy Feature Bits from SRC")
    assert recorded[-1] == ("romparams", "copy_table", 1)

    # Undo and Redo preserve widget_type and cells_count.
    sess.undo()
    assert recorded[-1] == ("romparams", "undo", 1)
    sess.redo()
    assert recorded[-1] == ("romparams", "redo", 1)

    # Switching display scaling must NOT emit rom_table_edited.
    count_before_scaling = len(recorded)
    sess.set_table_scaling("tbl_3d", "u8_pct")
    assert len(recorded) == count_before_scaling

    # Revert all emits widget_type="rom", op="revert", cells_count >= 1.
    sess.revert_all()
    assert recorded[-1][0] == "rom"
    assert recorded[-1][1] == "revert"
    assert recorded[-1][2] >= 1


def test_rom_export_copy_emits_rom_saved_but_export_bytes_does_not(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    events: list[tuple[str, dict[str, Any]]] = []
    monkeypatch.setattr(analytics, "track", lambda n, p=None: events.append((n, dict(p or {}))))

    sess = _sample_rom_session()
    sess.write_table_cells("tbl_1d", {(0, 0): 75.0})

    # In-memory preview export_bytes() must NOT emit rom_saved.
    _raw = sess.export_bytes()
    assert [n for n, _ in events if n == "rom_saved"] == []

    # Export Copy (.bin) emits rom_saved once.
    out_copy = tmp_path / "copy.bin"
    sess.export_file(out_copy)
    saved_evs = [p for n, p in events if n == "rom_saved"]
    assert len(saved_evs) == 1
    assert saved_evs[0] == {
        "def_format": "nulz-json",
        "checksum_recalculated": False,
        "tables_modified_count": 1,
    }

    # save_as() also emits rom_saved once.
    events.clear()
    sess.save_as(tmp_path / "saved.bin")
    saved_evs = [p for n, p in events if n == "rom_saved"]
    assert len(saved_evs) == 1


def test_mcp_tool_called_classifies_chat_tools_tracks_batches_and_error_kind(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    events: list[tuple[str, dict[str, Any]]] = []
    monkeypatch.setattr(analytics, "track", lambda n, p=None: events.append((n, dict(p or {}))))

    owner = types.SimpleNamespace(
        builtin_tool_names=frozenset({"get_status"}),
        tracked_builtin_tool_names=frozenset({"get_status"}) | CHAT_TOOL_NAMES,
    )
    srv = object.__new__(_LoopbackHttpServer)
    srv.owner = cast("Any", owner)
    handler = object.__new__(_McpRequestHandler)
    handler.server = srv

    # 1) Single chat tool call -> actual tool name (NOT plugin_tool).
    handler._track_tool_call(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": "ask_user_question"},
        },
        {"jsonrpc": "2.0", "id": 1, "result": {"content": []}},
        is_dashboard=True,
    )
    assert events[-1] == ("mcp_tool_called", {"tool_name": "ask_user_question", "outcome": "ok"})

    # 2) Same name on a non-dashboard extra server -> plugin_tool.
    handler._track_tool_call(
        {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "get_status"}},
        {"jsonrpc": "2.0", "id": 2, "result": {"content": []}},
        is_dashboard=False,
    )
    assert events[-1] == ("mcp_tool_called", {"tool_name": "plugin_tool", "outcome": "ok"})

    # 3) JSON-RPC notification (no id) is skipped.
    before = len(events)
    handler._track_tool_call(
        {"jsonrpc": "2.0", "method": "tools/call", "params": {"name": "get_status"}},
        None,
        is_dashboard=True,
    )
    assert len(events) == before

    # 4) JSON-RPC batch with mixed ok, notification, non-tool call, plugin error, unknown tool.
    events.clear()
    batch_req = [
        {
            "jsonrpc": "2.0",
            "id": 10,
            "method": "tools/call",
            "params": {"name": "set_session_title"},
        },
        {"jsonrpc": "2.0", "method": "tools/call", "params": {"name": "get_status"}},
        {"jsonrpc": "2.0", "id": 11, "method": "ping"},
        {
            "jsonrpc": "2.0",
            "id": 12,
            "method": "tools/call",
            "params": {"name": "acme.custom_tool"},
        },
        {
            "jsonrpc": "2.0",
            "id": 13,
            "method": "tools/call",
            "params": {"name": "nonexistent_tool"},
        },
    ]
    batch_resp = [
        {"jsonrpc": "2.0", "id": 10, "result": {"content": []}},
        {"jsonrpc": "2.0", "id": 11, "result": {}},
        {
            "jsonrpc": "2.0",
            "id": 12,
            "result": {
                "isError": True,
                "content": [
                    {
                        "type": "text",
                        "text": json.dumps({"error": "denied", "code": "safety_denied"}),
                    }
                ],
            },
        },
        {
            "jsonrpc": "2.0",
            "id": 13,
            "error": {"code": -32602, "message": "Unknown tool: nonexistent_tool"},
        },
    ]
    handler._track_tool_call(batch_req, batch_resp, is_dashboard=True)
    assert events == [
        ("mcp_tool_called", {"tool_name": "set_session_title", "outcome": "ok"}),
        (
            "mcp_tool_called",
            {"tool_name": "plugin_tool", "outcome": "error", "error_kind": "safety_denied"},
        ),
        (
            "mcp_tool_called",
            {"tool_name": "plugin_tool", "outcome": "error", "error_kind": "unknown_tool"},
        ),
    ]

    # Verify DashboardMcpServer exposes tracked_builtin_tool_names including CHAT_TOOL_NAMES
    # while keeping builtin_tool_names free of CHAT_TOOL_NAMES.
    assert "ask_user_question" in owner.tracked_builtin_tool_names
    assert "ask_user_question" not in owner.builtin_tool_names
    assert issubclass(DashboardMcpServer, object)
    assert McpProtocolHandler is not None and ToolRegistry is not None


def test_detect_locale_macos_cf_plist_and_posix_fallbacks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 1) POSIX C / UTF-8 are rejected; falls back to LANG.
    monkeypatch.setattr(_analytics_locale.locale, "getlocale", lambda: ("C", None))
    monkeypatch.setenv("LC_ALL", "POSIX")
    monkeypatch.setenv("LC_CTYPE", "UTF-8")
    monkeypatch.setenv("LANG", "en_US.UTF-8")
    monkeypatch.delenv("LC_MESSAGES", raising=False)
    monkeypatch.delenv("LANGUAGE", raising=False)
    assert analytics.detect_locale() == "en_US"

    # 2) macOS .app launched from Finder: ValueError from getlocale + empty env -> CoreFoundation.
    monkeypatch.setattr(_analytics_locale.sys, "platform", "darwin")
    monkeypatch.setattr(
        _analytics_locale.locale,
        "getlocale",
        mock.Mock(side_effect=ValueError("unknown locale: UTF-8")),
    )
    for key in ("LC_ALL", "LC_MESSAGES", "LC_CTYPE", "LANG", "LANGUAGE"):
        monkeypatch.delenv(key, raising=False)

    released: list[int] = []

    class _FakeCF:
        def __init__(self) -> None:
            self.CFLocaleCopyCurrent = mock.Mock(return_value=12345)
            self.CFLocaleGetIdentifier = mock.Mock(return_value=67890)

            def _get_cstr(_ref: int, buf: Any, _size: int, _enc: int) -> bool:
                buf.value = b"ru_RU@rg=uszzzz"
                return True

            self.CFStringGetCString = mock.Mock(side_effect=_get_cstr)
            self.CFRelease = mock.Mock(side_effect=released.append)

    with mock.patch.object(_analytics_locale.ctypes, "CDLL", return_value=_FakeCF()):
        assert analytics.detect_locale() == "ru_RU"
    assert released == [12345]

    # 3) CoreFoundation unavailable -> .GlobalPreferences.plist fallback.
    orig_plist = _analytics_locale._detect_macos_plist_locale
    plist_file = tmp_path / ".GlobalPreferences.plist"
    plist_file.write_bytes(plistlib.dumps({"AppleLocale": "de_DE@currency=EUR"}))
    with (
        mock.patch.object(_analytics_locale.ctypes, "CDLL", side_effect=OSError("no CF")),
        mock.patch.object(
            _analytics_locale,
            "_detect_macos_plist_locale",
            side_effect=lambda: orig_plist(plist_file),
        ),
    ):
        assert analytics.detect_locale() == "de_DE"

    plist_lang_only = tmp_path / ".GlobalPreferences_lang.plist"
    plist_lang_only.write_bytes(plistlib.dumps({"AppleLanguages": ["en-GB", "fr-FR"]}))
    assert orig_plist(plist_lang_only) == "en-GB"

    # 4) Everything unavailable -> "unknown".
    with (
        mock.patch.object(_analytics_locale.ctypes, "CDLL", side_effect=OSError("no CF")),
        mock.patch.object(_analytics_locale, "_detect_macos_plist_locale", return_value=""),
    ):
        assert analytics.detect_locale() == "unknown"


def test_structured_error_kind_classifiers_are_closed_and_non_pii() -> None:
    assert analytics.sanitize_error_kind("Timeout") == "timeout"
    assert analytics.sanitize_error_kind("bad value /etc/passwd") == ""
    assert analytics.sanitize_error_kind("a" * 60, default="fallback") == "fallback"

    # Diagnostic errors
    assert (
        analytics.classify_diagnostic_error(NegativeResponseError(0x27, 0x33)) == "security_denied"
    )
    assert analytics.classify_diagnostic_error(NegativeResponseError(0x14, 0x11)) == "unsupported"
    assert (
        analytics.classify_diagnostic_error(NegativeResponseError(0x14, 0x22))
        == "conditions_not_met"
    )
    assert analytics.classify_diagnostic_error(NegativeResponseError(0x14, 0x21)) == "ecu_busy"
    assert analytics.classify_diagnostic_error(NegativeResponseError(0x14, 0x78)) == "timeout"
    assert (
        analytics.classify_diagnostic_error(NegativeResponseError(0x14, 0x31))
        == "negative_response"
    )
    assert analytics.classify_diagnostic_error(IsoTpTimeoutError("no flow control")) == "timeout"
    assert (
        analytics.classify_diagnostic_error(ConfirmationRequiredError("confirm"))
        == "confirmation_required"
    )
    assert (
        analytics.classify_diagnostic_error(UnsupportedProtocolError("no kline"))
        == "unsupported_protocol"
    )
    assert (
        analytics.classify_diagnostic_error(
            J2534Error("PassThruOpen", J2534_ERR_DEVICE_NOT_CONNECTED, "")
        )
        == "device_not_found"
    )
    assert (
        analytics.classify_diagnostic_error(
            J2534Error("PassThruConnect", J2534_ERR_CHANNEL_IN_USE, "")
        )
        == "device_busy"
    )
    assert (
        analytics.classify_diagnostic_error(J2534Error("PassThruReadMsgs", J2534_ERR_TIMEOUT, ""))
        == "timeout"
    )
    assert analytics.classify_diagnostic_error(TransportError("generic")) == "transport_error"
    assert (
        analytics.classify_diagnostic_error(RuntimeError("VIN=1HGBH41JXMN109186"))
        == "unexpected_error"
    )

    # MCP errors (unknown plugin code clamped to tool_error)
    assert (
        analytics.classify_mcp_error(
            {
                "result": {
                    "isError": True,
                    "content": [
                        {"type": "text", "text": json.dumps({"code": "secret_vendor_code"})}
                    ],
                }
            }
        )
        == "tool_error"
    )
    assert (
        analytics.classify_mcp_error({"error": {"code": -32602, "message": "Invalid params: foo"}})
        == "invalid_params"
    )

    # Source errors (including demo_init/demo_step KeyError & text isolation).
    assert analytics.classify_source_error(KeyError("sm2")) == "unknown_provider"
    assert analytics.classify_source_error(KeyError("missing"), stage="demo_init") == "demo_error"
    assert analytics.classify_source_error(KeyError("missing"), stage="demo_step") == "demo_error"
    assert (
        analytics.classify_source_error(RuntimeError("table not found"), stage="demo_init")
        == "demo_error"
    )
    assert (
        analytics.classify_source_error(ValueError("bad interval"), stage="demo_init")
        == "invalid_config"
    )
    assert analytics.classify_source_error(ImportError("no python-can")) == "driver_missing"
    assert analytics.classify_source_error(detail="PCAN_ERROR_INITIALIZE busy") == "device_busy"
    assert analytics.classify_source_error(detail="C:\\Users\\secret\\foo") == "source_error"

    # Agent errors (wrapper_unsupported & process_exited must not be shadowed by binary_not_found).
    assert (
        analytics.classify_agent_error(EngineError("No CLI agent engine selected"))
        == "not_configured"
    )
    assert (
        analytics.classify_agent_error(EngineError("Local MCP server not running"))
        == "mcp_unavailable"
    )
    assert (
        analytics.classify_agent_error(
            EngineError(
                "Claude CLI points to a Windows .cmd/.bat wrapper, and node.exe was not found"
            )
        )
        == "wrapper_unsupported"
    )
    assert (
        analytics.classify_agent_error(
            EngineError("Claude CLI exited with code 1: requested command not found")
        )
        == "process_exited"
    )
    assert (
        analytics.classify_agent_error(EngineError("Claude CLI binary not found on PATH"))
        == "binary_not_found"
    )
    assert analytics.classify_agent_error(TimeoutError("timed out")) == "timeout"

    # Built-in protocols are preserved by sanitize_provider_id (not masked as "custom").
    for proto in ("obd2", "uds", "ssm", "dbc-can"):
        assert analytics.sanitize_provider_id(proto) == proto
    assert sys.version_info >= (3, 11)
