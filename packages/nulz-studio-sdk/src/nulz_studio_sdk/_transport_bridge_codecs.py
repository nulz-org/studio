"""Line framing, stdout/stderr parsers, outcome classifier, and vector loader for bridge v1."""

from __future__ import annotations

import importlib.resources
import json
import math
from collections.abc import Mapping, Sequence
from typing import Any, NoReturn, cast

from nulz_studio_sdk.transport_bridge_protocol import (
    DEFAULT_MAX_LINE_BYTES,
    VALID_EVENT_NAMES,
    BridgeEvent,
    BridgeLogRecord,
    BridgeOutcomeKind,
    BridgeProgressEvent,
    BridgeProtocolError,
    BridgeRawStderrLine,
    BridgeResultEvent,
    BridgeRpcRequest,
    BridgeStageEvent,
    BridgeStderrEntry,
)

_EXIT_CODE_OUTCOMES: dict[int, BridgeOutcomeKind] = {
    2: "invalid_args",
    3: "preflight_failed",
    4: "transport_error",
    5: "ecu_rejected",
    6: "verification_failed",
    130: "cancelled",
}


def _parse_event_dict(raw: Mapping[str, Any]) -> BridgeEvent:
    event_name = raw.get("event")
    if event_name == "stage":
        if "point_of_no_return" not in raw:
            raise BridgeProtocolError("stage event requires 'point_of_no_return'")
        msg = raw.get("message", "")
        known = {"type", "event", "stage", "point_of_no_return", "message"}
        extra = {k: v for k, v in raw.items() if k not in known}
        return BridgeStageEvent(
            stage=cast("str", raw.get("stage")),
            point_of_no_return=cast("bool", raw.get("point_of_no_return")),
            message=cast("str", "" if msg is None else msg),
            extra=extra,
        )
    if event_name == "progress":
        unit = raw.get("unit", "bytes")
        msg = raw.get("message", "")
        known = {"type", "event", "done", "total", "unit", "message"}
        extra = {k: v for k, v in raw.items() if k not in known}
        return BridgeProgressEvent(
            done=cast("int", raw.get("done")),
            total=cast("int", raw.get("total")),
            unit=cast("str", unit),
            message=cast("str", "" if msg is None else msg),
            extra=extra,
        )
    if event_name == "result":
        if "ecu_modified" not in raw:
            raise BridgeProtocolError("result event requires 'ecu_modified' (bool or null)")
        summary = raw.get("summary")
        if summary is not None and not isinstance(summary, Mapping):
            raise BridgeProtocolError("result.summary must be a JSON object")
        err_code = raw.get("error_code", "")
        err_msg = raw.get("error", "")
        return BridgeResultEvent(
            ok=cast("bool", raw.get("ok")),
            ecu_modified=cast("bool | None", raw.get("ecu_modified")),
            summary={} if summary is None else summary,
            error_code=cast("str", "" if err_code is None else err_code),
            error=cast("str", "" if err_msg is None else err_msg),
        )
    raise BridgeProtocolError(
        f"unknown event kind {event_name!r}; expected one of {VALID_EVENT_NAMES!r}"
    )


def _reject_json_constant(token: str) -> NoReturn:
    raise ValueError(f"non-standard JSON constant {token!r} is forbidden by RFC 8259")


def _decode_json_object_line(
    line: str | bytes,
    *,
    max_line_bytes: int,
) -> dict[str, Any]:
    if isinstance(line, bytes):
        raw_bytes = line.rstrip(b"\r\n")
        if len(raw_bytes) > max_line_bytes:
            raise BridgeProtocolError(
                f"stdout line length {len(raw_bytes)} exceeds max_line_bytes {max_line_bytes}"
            )
        try:
            text = raw_bytes.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise BridgeProtocolError(f"stdout line is not valid UTF-8: {exc}") from exc
    else:
        text = line.rstrip("\r\n")
        raw_len = len(text.encode("utf-8"))
        if raw_len > max_line_bytes:
            raise BridgeProtocolError(
                f"stdout line length {raw_len} exceeds max_line_bytes {max_line_bytes}"
            )
    if not text.strip():
        raise BridgeProtocolError("empty line on stdout JSON-lines plane")
    try:
        parsed = json.loads(text, parse_constant=_reject_json_constant)
    except (json.JSONDecodeError, ValueError) as exc:
        raise BridgeProtocolError(f"malformed JSON on stdout: {exc}") from exc
    if not isinstance(parsed, dict):
        raise BridgeProtocolError(
            f"stdout message must be a JSON object, got {type(parsed).__name__}"
        )
    return parsed


def parse_child_stdout_message(
    line: str | bytes,
    *,
    max_line_bytes: int = DEFAULT_MAX_LINE_BYTES,
) -> BridgeRpcRequest | BridgeEvent:
    """Parse and validate one Child -> Host NDJSON line from ``stdout``."""
    obj = _decode_json_object_line(line, max_line_bytes=max_line_bytes)
    msg_type = obj.get("type")
    if msg_type == "rpc":
        return BridgeRpcRequest.from_wire_dict(obj)
    if msg_type == "event":
        return _parse_event_dict(obj)
    raise BridgeProtocolError(
        f"unexpected stdout message type {msg_type!r}; expected 'rpc' or 'event'"
    )


def parse_stderr_line(line: str | bytes) -> BridgeStderrEntry:
    """Classify one ``stderr`` line as a structured ``BridgeLogRecord`` or raw text."""
    text = (
        line.decode("utf-8", errors="replace").rstrip("\r\n")
        if isinstance(line, bytes)
        else line.rstrip("\r\n")
    )
    stripped = text.strip()
    if stripped.startswith("{") and stripped.endswith("}"):
        try:
            parsed = json.loads(stripped, parse_constant=_reject_json_constant)
        except (json.JSONDecodeError, ValueError):
            parsed = None
        if isinstance(parsed, dict):
            level = parsed.get("level")
            msg = parsed.get("msg")
            ts = parsed.get("ts")
            fields_raw = parsed.get("fields")
            ts_ok = ts is None or (
                not isinstance(ts, bool)
                and isinstance(ts, (int, float))
                and math.isfinite(float(ts))
            )
            fields_ok = fields_raw is None or isinstance(fields_raw, dict)
            if (
                isinstance(level, str)
                and level.strip()
                and isinstance(msg, str)
                and ts_ok
                and fields_ok
            ):
                return BridgeLogRecord(
                    ts=None if ts is None else float(ts),
                    level=level,
                    msg=msg,
                    fields={} if fields_raw is None else fields_raw,
                )
    return BridgeRawStderrLine(text=text)


def classify_bridge_outcome(
    *,
    returncode: int,
    result: BridgeResultEvent | None,
    protocol_errors: Sequence[str] = (),
    cancel_sent: bool = False,
) -> BridgeOutcomeKind:
    """Classify overall session outcome from exit code, ``result`` event, and framing errors.

    Non-JSON ``stderr`` lines (such as plain-text ``argparse`` errors on exit code 2 or
    Python warnings on exit code 0) are preserved as raw diagnostics and do not turn
    documented exit codes into crashes.
    """
    outcome: BridgeOutcomeKind
    if protocol_errors:
        outcome = "protocol_error"
    elif returncode == 0:
        outcome = "failed" if (result is not None and not result.ok) else "ok"
    elif returncode < 0:
        outcome = "crash"
    elif returncode in _EXIT_CODE_OUTCOMES:
        outcome = _EXIT_CODE_OUTCOMES[returncode]
    elif cancel_sent and result is not None and not result.ok and result.error_code == "cancelled":
        outcome = "cancelled"
    else:
        outcome = "crash" if result is None else "failed"
    return outcome


def load_transport_bridge_v1_vectors() -> dict[str, Any]:
    """Load the canonical JSON contract test vectors for transport bridge wire protocol v1."""
    resource = importlib.resources.files("nulz_studio_sdk.contracts").joinpath(
        "transport_bridge_v1_vectors.json"
    )
    return cast("dict[str, Any]", json.loads(resource.read_text(encoding="utf-8")))


__all__ = [
    "classify_bridge_outcome",
    "load_transport_bridge_v1_vectors",
    "parse_child_stdout_message",
    "parse_stderr_line",
]
