"""Contract test-vector verification for Transport Bridge Wire Protocol v1."""

from __future__ import annotations

import contextlib
import io
import json
import unittest
from collections import deque
from typing import TYPE_CHECKING, Any

from nulz_studio_sdk import (
    TRANSPORT_BRIDGE_VERSION,
    BridgeCapabilities,
    BridgeProtocolError,
    BridgeResultEvent,
    BridgeRpcReply,
    BridgeRpcRequest,
    FrameRecord,
    TransportBridgeServer,
    TransportConfig,
    TransportConnection,
    load_transport_bridge_v1_vectors,
)
from nulz_studio_sdk.isotp import segment_payload
from nulz_studio_sdk.transport_bridge import (
    VALID_BRIDGE_OPS,
    BridgeStageEvent,
    classify_bridge_outcome,
    decode_b64,
    encode_hello,
    encode_json_line,
    parse_child_stdout_message,
    parse_hello_message,
    parse_stderr_line,
)

if TYPE_CHECKING:
    from collections.abc import Generator


class _VectorMockCanConnection(TransportConnection):
    """Programmable raw CAN connection executing ISO-TP software framing for vector tests."""

    def __init__(
        self,
        *,
        isotp_responses: list[bytes] | None = None,
        can_frames: list[FrameRecord] | None = None,
        vbatt: float | None = None,
        rx_id: int = 0x7E8,
        extended_id: bool = False,
        pad_byte: int | None = 0,
    ) -> None:
        super().__init__(
            TransportConfig(
                provider_id="vector-mock",
                interface="can",
                channel="mock0",
                protocol="can",
                options={"pad_byte": pad_byte, "pad_frame": pad_byte is not None},
            )
        )
        self._open = True
        self._isotp_responses = deque(isotp_responses or ())
        self._can_frames = deque(can_frames or ())
        self._vbatt = vbatt
        self._rx_id = rx_id
        self._extended_id = extended_id
        self._pad_byte = pad_byte
        self.sent_frames: list[tuple[int, bytes, bool, bool]] = []
        self.flush_calls = 0

    def open(self) -> None:
        self._open = True

    def close(self) -> None:
        self._open = False

    def flush(self) -> None:
        self.flush_calls += 1

    def send_frame(
        self,
        can_id: int,
        data: bytes,
        *,
        is_extended_id: bool = False,
        is_remote_frame: bool = False,
        timeout_s: float = 0.1,
    ) -> None:
        del timeout_s
        self.sent_frames.append((can_id, bytes(data), is_extended_id, is_remote_frame))
        if self._isotp_responses:
            while self._isotp_responses:
                resp = self._isotp_responses.popleft()
                for seg in segment_payload(resp, pad_byte=self._pad_byte):
                    self._can_frames.append(
                        FrameRecord(
                            arbitration_id=self._rx_id,
                            data=seg,
                            timestamp=1.0,
                            is_extended_id=self._extended_id,
                        )
                    )

    def recv_frame(self, timeout_s: float = 0.1) -> FrameRecord | None:
        del timeout_s
        return self._can_frames.popleft() if self._can_frames else None

    def read_battery_voltage(self) -> float | None:
        return self._vbatt


class _VectorMockHwIsotpConnection(TransportConnection):
    """Programmable hardware ISO-TP connection (strictly no raw CAN or K-Line)."""

    def __init__(
        self,
        *,
        isotp_responses: list[bytes] | None = None,
        vbatt: float | None = None,
        pad_byte: int | None = 0,
    ) -> None:
        super().__init__(
            TransportConfig(
                provider_id="vector-mock",
                interface="iso15765",
                channel="mock0",
                protocol="iso15765",
                options={"pad_byte": pad_byte, "pad_frame": pad_byte is not None},
            )
        )
        self._open = True
        self._isotp_responses = deque(isotp_responses or ())
        self._vbatt = vbatt
        self.sent_isotp: list[tuple[int, bytes, bool]] = []
        self.bulk_enters = 0
        self.bulk_exits = 0
        self.vprog_calls: list[tuple[str, int | None, int | None]] = []

    @property
    def hardware_isotp_max_pdu_size(self) -> int:
        return 4095

    def open(self) -> None:
        self._open = True

    def close(self) -> None:
        self._open = False

    def send_isotp(
        self,
        tx_id: int,
        payload: bytes,
        *,
        is_extended_id: bool = False,
        timeout_s: float = 1.0,
    ) -> None:
        del timeout_s
        self.sent_isotp.append((tx_id, bytes(payload), is_extended_id))

    def recv_isotp(self, rx_id: int, *, timeout_s: float = 1.0) -> bytes | None:
        del rx_id, timeout_s
        return self._isotp_responses.popleft() if self._isotp_responses else None

    @contextlib.contextmanager
    def bulk_isotp_session(self) -> Generator[None]:
        self.bulk_enters += 1
        try:
            yield
        finally:
            self.bulk_exits += 1

    def read_battery_voltage(self) -> float | None:
        return self._vbatt

    def set_programming_voltage(self, pin: int, voltage_mv: int) -> None:
        self.vprog_calls.append(("set", pin, voltage_mv))

    def disable_programming_voltage(self, pin: int | None = None) -> None:
        self.vprog_calls.append(("disable", pin, None))


class _VectorMockKlineConnection(TransportConnection):
    """Programmable K-Line connection (strictly no CAN or ISO-TP)."""

    def __init__(
        self,
        *,
        kline_rx: bytes = b"",
        fast_init_resp: bytes | None = None,
        five_baud_resp: bytes = b"\xe9\x8f",
        vbatt: float | None = None,
    ) -> None:
        super().__init__(
            TransportConfig(
                provider_id="vector-mock",
                interface="kline",
                channel="/dev/mock0",
                protocol="kline",
            )
        )
        self._open = True
        self._rx = bytearray(kline_rx)
        self._fast_init_resp = fast_init_resp
        self._five_baud_resp = five_baud_resp
        self._vbatt = vbatt
        self.baudrate = 4800
        self.vprog_calls: list[tuple[str, int | None, int | None]] = []

    def open(self) -> None:
        self._open = True

    def close(self) -> None:
        self._open = False

    def write_bytes(self, data: bytes, *, strip_echo: bool = True) -> int:
        del strip_echo
        return len(data)

    def read_bytes(self, size: int, timeout_s: float = 0.2) -> bytes:
        del timeout_s
        out = bytes(self._rx[:size])
        del self._rx[: len(out)]
        return out

    def set_baudrate(self, baudrate: int) -> None:
        self.baudrate = baudrate

    def fast_init(self, request: bytes | None = None) -> bytes | None:
        del request
        return self._fast_init_resp

    def five_baud_init(self, address: int) -> bytes:
        del address
        return self._five_baud_resp

    def read_battery_voltage(self) -> float | None:
        return self._vbatt

    def set_programming_voltage(self, pin: int, voltage_mv: int) -> None:
        self.vprog_calls.append(("set", pin, voltage_mv))

    def disable_programming_voltage(self, pin: int | None = None) -> None:
        self.vprog_calls.append(("disable", pin, None))


class _FakeClock:
    """Deterministic monotonic clock so timeout vectors execute without wall-clock sleep."""

    def __init__(self) -> None:
        self.t = 0.0

    def now(self) -> float:
        self.t += 0.06
        return self.t

    def sleep(self, dt: float) -> None:
        self.t += dt


def _build_vector_server(vector: dict[str, Any]) -> tuple[TransportBridgeServer, Any]:
    bus_mode = vector["bus_mode"]
    caps = vector.get("capabilities", {})
    behavior = vector.get("mock_behavior", {})
    req_params = vector["request"].get("params", {})
    clk = _FakeClock()

    if bus_mode == "raw_can":
        isotp_resps = [
            decode_b64(item, field_name="isotp_responses_b64")
            for item in behavior.get("isotp_responses_b64", ())
        ]
        can_frames = [
            FrameRecord(
                arbitration_id=item["can_id"],
                data=decode_b64(item["data_b64"], field_name="data_b64"),
                timestamp=item["timestamp"],
                is_extended_id=item["extended_id"],
                is_remote_frame=item["remote_frame"],
            )
            for item in behavior.get("can_frames", ())
        ]
        conn: TransportConnection = _VectorMockCanConnection(
            isotp_responses=isotp_resps,
            can_frames=can_frames,
            vbatt=behavior.get("vbatt"),
            rx_id=req_params.get("rx_id", 0x7E8) if isinstance(req_params, dict) else 0x7E8,
            extended_id=(
                bool(req_params.get("extended_id", False))
                if isinstance(req_params, dict)
                else False
            ),
            pad_byte=caps.get("pad_byte", 0),
        )
    elif bus_mode == "hw_isotp":
        isotp_resps = [
            decode_b64(item, field_name="isotp_responses_b64")
            for item in behavior.get("isotp_responses_b64", ())
        ]
        conn = _VectorMockHwIsotpConnection(
            isotp_responses=isotp_resps,
            vbatt=behavior.get("vbatt"),
            pad_byte=caps.get("pad_byte", 0),
        )
    else:
        fast_raw = behavior.get("fast_init_resp_b64")
        conn = _VectorMockKlineConnection(
            kline_rx=decode_b64(behavior.get("kline_rx_b64", ""), field_name="kline_rx_b64"),
            fast_init_resp=(
                None if fast_raw is None else decode_b64(fast_raw, field_name="fast_init_resp_b64")
            ),
            five_baud_resp=decode_b64(
                behavior.get("five_baud_resp_b64", "6Y8="),
                field_name="five_baud_resp_b64",
            ),
            vbatt=behavior.get("vbatt"),
        )

    server = TransportBridgeServer(
        conn,
        bus_mode=bus_mode,
        pad_byte=caps.get("pad_byte", None if bus_mode == "kline" else 0),
        vbatt=caps.get("vbatt", False),
        prog_voltage=caps.get("prog_voltage", False),
        clock=clk.now,
        sleep=clk.sleep,
    )
    return server, conn


class TransportBridgeContractVectorsTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.vectors = load_transport_bridge_v1_vectors()

    def test_vector_document_schema_and_op_coverage(self) -> None:
        self.assertEqual(self.vectors["schema_version"], 1)
        self.assertEqual(self.vectors["bridge_version"], TRANSPORT_BRIDGE_VERSION)
        covered_ops = {entry["request"]["op"] for entry in self.vectors["rpc_vectors"]}
        self.assertEqual(covered_ops, set(VALID_BRIDGE_OPS))

    def test_hello_vectors(self) -> None:
        for entry in self.vectors["hello_vectors"]:
            with self.subTest(name=entry["name"]):
                if entry["valid"]:
                    caps = parse_hello_message(entry["message"])
                    self.assertIsInstance(caps, BridgeCapabilities)
                    self.assertEqual(encode_hello(caps), entry["message"])
                else:
                    with self.assertRaises(BridgeProtocolError):
                        parse_hello_message(entry["message"])

    def test_rpc_vectors(self) -> None:
        for entry in self.vectors["rpc_vectors"]:
            with self.subTest(name=entry["name"]):
                server, _conn = _build_vector_server(entry)
                req_line = encode_json_line(entry["request"])
                parsed = parse_child_stdout_message(req_line)
                self.assertIsInstance(parsed, BridgeRpcRequest)
                assert isinstance(parsed, BridgeRpcRequest)
                reply = server.dispatch_rpc(parsed)
                wire = reply.to_wire_dict()
                expected = entry["expected_reply"]
                self.assertEqual(wire["type"], "reply")
                self.assertEqual(wire["id"], expected["id"])
                self.assertEqual(wire["ok"], expected["ok"])
                if expected["ok"]:
                    self.assertEqual(wire, expected)
                else:
                    self.assertEqual(wire["error_code"], expected["error_code"])
                    self.assertIsInstance(wire["error"], str)
                    self.assertTrue(wire["error"])
                # Verify round-trip parsing of emitted reply.
                self.assertEqual(BridgeRpcReply.from_wire_dict(wire), reply)
                server.rollback()

    def test_mode_isolation_vectors(self) -> None:
        for entry in self.vectors["mode_isolation_vectors"]:
            with self.subTest(name=entry["name"]):
                server, _conn = _build_vector_server(entry)
                req = BridgeRpcRequest.from_wire_dict(entry["request"])
                reply = server.dispatch_rpc(req)
                self.assertFalse(reply.ok)
                self.assertEqual(reply.error_code, entry["expected_error_code"])

    def test_invalid_rpc_vectors_preserve_single_reply_for_id(self) -> None:
        for entry in self.vectors["invalid_rpc_vectors"]:
            with self.subTest(name=entry["name"]):
                server, _conn = _build_vector_server(entry)
                child_stdin = io.BytesIO()
                child_stdout = io.BytesIO(encode_json_line(entry["request"]))
                session = server.serve_streams(child_stdin, child_stdout)
                self.assertEqual(session.protocol_errors, ())
                self.assertEqual(session.rpc_count, 1)
                lines = [
                    json.loads(line.decode("utf-8")) for line in child_stdin.getvalue().splitlines()
                ]
                self.assertEqual(len(lines), 2)
                self.assertEqual(lines[0]["type"], "hello")
                self.assertEqual(lines[1]["type"], "reply")
                self.assertEqual(lines[1]["id"], entry["request"]["id"])
                self.assertFalse(lines[1]["ok"])
                self.assertEqual(lines[1]["error_code"], entry["expected_error_code"])

    def test_invalid_stdout_lines_record_protocol_error(self) -> None:
        for entry in self.vectors["invalid_stdout_lines"]:
            with self.subTest(name=entry["name"]):
                with self.assertRaises(BridgeProtocolError):
                    parse_child_stdout_message(entry["line"])
                conn = _VectorMockCanConnection()
                server = TransportBridgeServer(conn, bus_mode="raw_can")
                child_stdin = io.BytesIO()
                child_stdout = io.BytesIO((entry["line"] + "\n").encode("utf-8"))
                session = server.serve_streams(child_stdin, child_stdout)
                self.assertEqual(session.outcome_kind, "protocol_error")
                self.assertFalse(session.ok)
                self.assertEqual(len(session.protocol_errors), 1)

    def test_event_vectors(self) -> None:
        for entry in self.vectors["event_vectors"]:
            with self.subTest(name=entry["name"]):
                raw_line = encode_json_line(entry["message"])
                if entry["valid"]:
                    parsed = parse_child_stdout_message(raw_line)
                    self.assertNotIsInstance(parsed, BridgeRpcRequest)
                    assert not isinstance(parsed, BridgeRpcRequest)
                    self.assertEqual(parsed.to_wire_dict(), entry["message"])
                else:
                    with self.assertRaises(BridgeProtocolError):
                        parse_child_stdout_message(raw_line)

    def _run_cancel_ponr_vector(self, entry: dict[str, Any]) -> None:
        conn = _VectorMockCanConnection()
        accepted_holder: list[bool] = []
        stages_seen = 0
        total_stages = len(entry["stages"])
        server_ref: list[TransportBridgeServer] = []

        def _on_event(ev: object) -> None:
            nonlocal stages_seen
            if isinstance(ev, BridgeStageEvent):
                stages_seen += 1
                if stages_seen == total_stages and entry["request_cancel"]:
                    accepted_holder.append(server_ref[0].request_cancel())

        server = TransportBridgeServer(conn, bus_mode="raw_can", on_event=_on_event)
        server_ref.append(server)
        stdout_buf = io.BytesIO(
            b"".join(
                encode_json_line({"type": "event", "event": "stage", **st})
                for st in entry["stages"]
            )
        )
        stdin_buf = io.BytesIO()
        session = server.serve_streams(stdin_buf, stdout_buf)
        self.assertEqual(accepted_holder, [entry["expected_cancel_accepted"]])
        self.assertEqual(session.cancel_sent, entry["expected_cancel_sent"])
        self.assertEqual(session.point_of_no_return, entry["expected_ponr"])
        wire_msgs = [json.loads(line.decode("utf-8")) for line in stdin_buf.getvalue().splitlines()]
        cancel_msgs = [m for m in wire_msgs if m.get("type") == "cancel"]
        self.assertEqual(len(cancel_msgs), 1 if entry["expected_cancel_sent"] else 0)

    def test_cancel_and_ponr_vectors(self) -> None:
        for entry in self.vectors["cancel_ponr_vectors"]:
            with self.subTest(name=entry["name"]):
                self._run_cancel_ponr_vector(entry)

    def test_stderr_and_outcome_vectors(self) -> None:
        for entry in self.vectors["stderr_and_outcome_vectors"]:
            with self.subTest(name=entry["name"]):
                conn = _VectorMockCanConnection()
                server = TransportBridgeServer(conn, bus_mode="raw_can")
                stderr_raw = "".join(f"{line}\n" for line in entry["stderr_lines"]).encode("utf-8")
                stdout_raw = b""
                result_spec = entry["result"]
                if result_spec is not None:
                    stdout_raw = encode_json_line(
                        {
                            "type": "event",
                            "event": "result",
                            "ok": result_spec["ok"],
                            "ecu_modified": result_spec["ecu_modified"],
                            "summary": {},
                        }
                    )
                session = server.serve_streams(
                    io.BytesIO(),
                    io.BytesIO(stdout_raw),
                    io.BytesIO(stderr_raw),
                    returncode=entry["returncode"],
                )
                self.assertEqual(len(session.stderr_logs), entry["expected_structured_count"])
                self.assertEqual(len(session.stderr_raw_lines), entry["expected_raw_count"])
                self.assertEqual(session.outcome_kind, entry["expected_outcome_kind"])
                expected_mod = None if result_spec is None else result_spec["ecu_modified"]
                self.assertEqual(session.ecu_modified, expected_mod)

                # Direct helper parity check.
                direct_entries = [parse_stderr_line(line) for line in entry["stderr_lines"]]
                self.assertEqual(len(direct_entries), len(entry["stderr_lines"]))
                direct_result = (
                    None
                    if result_spec is None
                    else BridgeResultEvent(
                        ok=result_spec["ok"], ecu_modified=result_spec["ecu_modified"]
                    )
                )
                self.assertEqual(
                    classify_bridge_outcome(
                        returncode=entry["returncode"],
                        result=direct_result,
                        protocol_errors=(),
                    ),
                    entry["expected_outcome_kind"],
                )


if __name__ == "__main__":
    unittest.main()
