"""Minimal standalone CLI bridge runner built on ``TransportBridgeServer``."""

from __future__ import annotations

import argparse
import contextlib
import importlib.metadata
import json
import os
import signal
import sys
import threading
from pathlib import Path
from typing import TYPE_CHECKING, Any, TextIO, cast

from nulz_studio_sdk._transport_bridge_loopback import (
    LoopbackTransportConnection,
    LoopbackTransportProvider,
)
from nulz_studio_sdk.api import SDK_VERSION
from nulz_studio_sdk.host import PluginHost
from nulz_studio_sdk.transport import (
    TransportConfig,
    TransportConnection,
    TransportError,
    TransportProvider,
    TransportRegistry,
)
from nulz_studio_sdk.transport_bridge import (
    BridgeBusMode,
    BridgeEvent,
    BridgeLogRecord,
    BridgeProgressEvent,
    BridgeStageEvent,
    TransportBridgeServer,
)
from nulz_studio_sdk.transport_bridge_protocol import VALID_BUS_MODES

if TYPE_CHECKING:
    from collections.abc import Generator, Sequence

TRANSPORT_PROVIDER_ENTRY_POINT_GROUP = "nulz.transport_providers"

_PYTHON_CAN_ALIASES: frozenset[str] = frozenset(
    {"pcan", "socketcan", "slcan", "kvaser", "vector", "virtual"}
)
_KLINE_MODES: frozenset[str] = frozenset({"kline", "iso9141", "iso14230", "kwp2000", "ssm"})


def _register_entry_point_providers(registry: TransportRegistry) -> None:
    try:
        eps = importlib.metadata.entry_points(group=TRANSPORT_PROVIDER_ENTRY_POINT_GROUP)
    except Exception:  # noqa: BLE001
        return
    for ep in eps:
        with contextlib.suppress(Exception):
            loaded = ep.load()
            obj = loaded() if callable(loaded) else loaded
            if isinstance(obj, TransportRegistry):
                for prov in obj.providers():
                    registry.register(prov)
            elif isinstance(obj, TransportProvider):
                registry.register(obj)
            elif isinstance(obj, (list, tuple)):
                for item in obj:
                    if isinstance(item, TransportProvider):
                        registry.register(item)


def build_default_cli_registry(
    *,
    base_registry: TransportRegistry | None = None,
    plugin_dirs: Sequence[Path] = (),
    include_entry_points: bool = True,
) -> TransportRegistry:
    """Build a ``TransportRegistry`` from entry points, plugins, and built-in loopback."""
    reg = TransportRegistry()
    if base_registry is not None:
        for prov in base_registry.providers():
            reg.register(prov)
    elif include_entry_points:
        _register_entry_point_providers(reg)

    if plugin_dirs:
        host = PluginHost()
        host.load_core(include_entry_points=False, plugin_dirs=tuple(plugin_dirs))
        for prov in host.transports.providers():
            reg.register(prov)

    if all(p.provider_id != "loopback" for p in reg.providers()):
        reg.register(LoopbackTransportProvider())
    return reg


def _parse_option_value(raw: str) -> Any:  # noqa: ANN401
    lowered = raw.strip().lower()
    if lowered == "true":
        return True
    if lowered == "false":
        return False
    if lowered in {"null", "none"}:
        return None
    try:
        return int(raw.strip(), 0)
    except ValueError:
        pass
    try:
        return float(raw.strip())
    except ValueError:
        return raw


def _parse_options(raw_items: Sequence[str]) -> dict[str, Any]:
    parsed: dict[str, Any] = {}
    for item in raw_items:
        key, sep, val = item.partition("=")
        norm_key = key.strip()
        if not sep or not norm_key:
            raise ValueError(f"invalid --option {item!r}; expected KEY=VALUE")
        parsed[norm_key] = _parse_option_value(val)
    return parsed


def _parse_pad_byte_arg(raw: str | None) -> tuple[bool, int | None]:
    if raw is None:
        return False, None
    cleaned = raw.strip().lower()
    if cleaned in ("none", "null", "off"):
        return True, None
    try:
        val = int(cleaned, 0)
    except ValueError as exc:
        raise ValueError(f"invalid --pad-byte {raw!r}; expected 0..255 or 'none'") from exc
    if not (0 <= val <= 0xFF):
        raise ValueError(f"--pad-byte must be in 0..255, got {val}")
    return True, val


def _validate_iface_bus_mode_compat(
    resolved_iface: str,
    bus_mode: BridgeBusMode | None,
) -> None:
    if bus_mode == "kline" and resolved_iface not in _KLINE_MODES:
        raise ValueError(f"interface {resolved_iface!r} conflicts with --bus-mode 'kline'")
    if bus_mode == "raw_can" and (resolved_iface == "iso15765" or resolved_iface in _KLINE_MODES):
        raise ValueError(f"interface {resolved_iface!r} conflicts with --bus-mode 'raw_can'")
    if bus_mode == "hw_isotp" and resolved_iface in _KLINE_MODES:
        raise ValueError(f"interface {resolved_iface!r} conflicts with --bus-mode 'hw_isotp'")


def _choose_interface_and_protocol(
    provider: TransportProvider,
    base_cfg: TransportConfig,
    *,
    explicit_interface: str | None,
    default_iface: str,
    bus_mode: BridgeBusMode | None,
) -> tuple[str, str]:
    supported = provider.supported_interfaces()
    if explicit_interface is not None and explicit_interface.strip():
        resolved_iface = explicit_interface.strip().lower()
    elif default_iface:
        resolved_iface = default_iface
    elif bus_mode == "hw_isotp" and "iso15765" in supported:
        resolved_iface = "iso15765"
    elif bus_mode == "kline":
        if "iso14230" in supported:
            resolved_iface = "iso14230"
        elif "kline" in supported:
            resolved_iface = "kline"
        else:
            resolved_iface = base_cfg.interface
    else:
        resolved_iface = base_cfg.interface

    _validate_iface_bus_mode_compat(resolved_iface, bus_mode)

    if bus_mode == "hw_isotp":
        resolved_proto = "iso15765" if resolved_iface == "iso15765" else "can"
    elif bus_mode == "kline" or resolved_iface in _KLINE_MODES:
        resolved_proto = resolved_iface
    else:
        resolved_proto = "iso15765" if resolved_iface == "iso15765" else "can"
    return resolved_iface, resolved_proto


def _resolve_adapter_config(
    args: argparse.Namespace,
    *,
    bus_mode: BridgeBusMode | None,
    options: dict[str, Any],
    registry: TransportRegistry,
) -> TransportConfig:
    key = str(args.adapter).strip().lower()
    if key in _PYTHON_CAN_ALIASES:
        provider_id, default_iface = "python-can", key
    elif key == "kline":
        provider_id, default_iface = "serial-kline", "kline"
    else:
        provider_id, default_iface = key, ""

    provider = registry.get(provider_id)
    base_cfg = provider.default_config()
    resolved_iface, resolved_proto = _choose_interface_and_protocol(
        provider,
        base_cfg,
        explicit_interface=args.interface,
        default_iface=default_iface,
        bus_mode=bus_mode,
    )
    resolved_channel = base_cfg.channel if args.channel is None else str(args.channel)
    resolved_bitrate = base_cfg.bitrate if args.bitrate is None else int(args.bitrate)
    if resolved_bitrate <= 0:
        raise ValueError(f"--bitrate must be > 0, got {resolved_bitrate}")

    return TransportConfig(
        provider_id=provider.provider_id,
        interface=resolved_iface,
        channel=resolved_channel,
        bitrate=resolved_bitrate,
        listen_only=False,
        protocol=resolved_proto,
        options=dict(options),
    )


def build_bridge_cli_parser(prog: str | None = None) -> argparse.ArgumentParser:
    """Create the argument parser for the standalone transport bridge CLI runner."""
    parser = argparse.ArgumentParser(
        prog=prog or "nulz-transport-bridge",
        description=(
            "Run an external flashing or diagnostic tool over stdio Transport Bridge v1 "
            "using a host hardware adapter."
        ),
        usage="%(prog)s [bridge options] -- <command> [args ...]",
    )
    parser.add_argument(
        "--version",
        action="version",
        version=f"%(prog)s {SDK_VERSION} (bridge v1)",
    )
    parser.add_argument(
        "--adapter",
        "--transport",
        dest="adapter",
        default="loopback",
        help="adapter alias or provider ID (pcan, sm2, j2534, gs_usb, kline, loopback)",
    )
    parser.add_argument(
        "--interface",
        default=None,
        help="optional transport interface/protocol override (e.g. pcan, can, iso15765, iso14230)",
    )
    parser.add_argument(
        "--channel",
        default=None,
        help="adapter channel, serial port, or J2534 DLL path",
    )
    parser.add_argument(
        "--bitrate",
        type=int,
        default=None,
        help="CAN bitrate or K-Line baud rate",
    )
    parser.add_argument(
        "--bus-mode",
        choices=("auto", *VALID_BUS_MODES),
        default="auto",
        help="explicit bridge bus mode (default: auto)",
    )
    parser.add_argument(
        "--pad-byte",
        default=None,
        help="ISO-TP pad byte 0..255 (decimal or 0x.. hex) or 'none' to disable padding",
    )
    parser.add_argument(
        "--option",
        action="append",
        default=[],
        metavar="KEY=VALUE",
        help="extra TransportConfig option (repeatable)",
    )
    parser.add_argument(
        "--plugin-dir",
        action="append",
        type=Path,
        default=[],
        help="additional local plugin directory providing TransportProvider plugins",
    )
    parser.add_argument(
        "--json-events",
        action="store_true",
        help="emit parsed child events as JSON lines to stdout",
    )
    parser.add_argument(
        "--list-adapters",
        action="store_true",
        help="list available transport providers and exit",
    )
    parser.add_argument(
        "--quiet",
        action="store_true",
        help="suppress non-error progress and log output on stderr",
    )
    return parser


def _split_bridge_and_child_argv(argv: Sequence[str]) -> tuple[list[str], list[str]]:
    items = list(argv)
    if "--" in items:
        idx = items.index("--")
        return items[:idx], items[idx + 1 :]
    return items, []


def _format_human_event(event: BridgeEvent) -> str:
    if isinstance(event, BridgeStageEvent):
        ponr = " [POINT OF NO RETURN]" if event.point_of_no_return else ""
        suffix = f": {event.message}" if event.message else ""
        return f"[stage] {event.stage}{ponr}{suffix}"
    if isinstance(event, BridgeProgressEvent):
        pct = f" ({(100.0 * event.done / event.total):.1f}%)" if event.total > 0 else ""
        return f"[progress] {event.done}/{event.total} {event.unit}{pct}"
    status = "ok" if event.ok else "failed"
    return f"[result] {status} ecu_modified={event.ecu_modified}"


def _format_human_log(record: BridgeLogRecord) -> str:
    fields = (
        f" {json.dumps(dict(record.fields), separators=(',', ':'), allow_nan=False)}"
        if record.fields
        else ""
    )
    return f"[{record.level}] {record.msg}{fields}"


def _sigint_worker_loop(
    read_fd: int,
    server: TransportBridgeServer,
    err_stream: TextIO,
    err_lock: threading.Lock,
) -> None:
    while True:
        try:
            data = os.read(read_fd, 64)
        except OSError:
            break
        if not data:
            break
        accepted = server.request_cancel()
        notice = (
            "bridge: cancel requested; waiting for child to exit\n"
            if accepted
            else "bridge: point of no return reached; cancel suppressed to protect ECU\n"
        )
        with err_lock, contextlib.suppress(OSError, ValueError):
            err_stream.write(notice)
            err_stream.flush()


@contextlib.contextmanager
def _bridge_sigint_scope(
    server: TransportBridgeServer,
    err_stream: TextIO,
    err_lock: threading.Lock,
    *,
    enabled: bool,
) -> Generator[None]:
    if not enabled or threading.current_thread() is not threading.main_thread():
        yield
        return

    read_fd, write_fd = os.pipe()
    if sys.platform != "win32":
        os.set_blocking(write_fd, False)
    worker = threading.Thread(
        target=_sigint_worker_loop,
        args=(read_fd, server, err_stream, err_lock),
        name="nulz-bridge-sigint",
        daemon=True,
    )
    worker.start()

    def _handle_sigint(_signum: int, _frame: object) -> None:
        with contextlib.suppress(OSError):
            os.write(write_fd, b"\x01")

    prev_sigint: Any = None
    installed = False
    with contextlib.suppress(ValueError, OSError):
        prev_sigint = signal.getsignal(signal.SIGINT)
        signal.signal(signal.SIGINT, _handle_sigint)
        installed = True
    try:
        yield
    finally:
        if installed:
            with contextlib.suppress(ValueError, OSError):
                signal.signal(signal.SIGINT, prev_sigint)
        with contextlib.suppress(OSError):
            os.close(write_fd)
        worker.join(timeout=2.0)
        with contextlib.suppress(OSError):
            os.close(read_fd)


def _make_cli_callbacks(
    *,
    json_events: bool,
    quiet: bool,
    out_stream: TextIO,
    err_stream: TextIO,
    err_lock: threading.Lock,
) -> tuple[Any, Any, Any]:
    def _on_event(ev: BridgeEvent) -> None:
        if json_events:
            out_stream.write(
                json.dumps(ev.to_wire_dict(), separators=(",", ":"), allow_nan=False) + "\n"
            )
            out_stream.flush()
        elif not quiet:
            with err_lock:
                err_stream.write(_format_human_event(ev) + "\n")
                err_stream.flush()

    def _on_log(rec: BridgeLogRecord) -> None:
        if not quiet or rec.level in ("error", "critical", "warning"):
            with err_lock:
                err_stream.write(_format_human_log(rec) + "\n")
                err_stream.flush()

    def _on_raw_stderr(line: str) -> None:
        with err_lock:
            err_stream.write(line + "\n")
            err_stream.flush()

    return _on_event, _on_log, _on_raw_stderr


def _execute_bridge_session(  # noqa: PLR0913
    args: argparse.Namespace,
    child_cmd: list[str],
    *,
    active_conn: TransportConnection,
    bus_mode: BridgeBusMode | None,
    pad_byte_opt: tuple[bool, int | None],
    out_stream: TextIO,
    err_stream: TextIO,
    install_signal_handlers: bool,
) -> int:
    err_lock = threading.Lock()
    on_event, on_log, on_raw_stderr = _make_cli_callbacks(
        json_events=bool(args.json_events),
        quiet=bool(args.quiet),
        out_stream=out_stream,
        err_stream=err_stream,
        err_lock=err_lock,
    )
    server_kwargs: dict[str, Any] = {
        "bus_mode": bus_mode,
        "on_event": on_event,
        "on_log": on_log,
        "on_raw_stderr": on_raw_stderr,
    }
    if pad_byte_opt[0]:
        server_kwargs["pad_byte"] = pad_byte_opt[1]
    try:
        server = TransportBridgeServer(active_conn, **server_kwargs)
    except ValueError as exc:
        with err_lock:
            err_stream.write(f"error: {exc}\n")
            err_stream.flush()
        return 2

    try:
        with _bridge_sigint_scope(server, err_stream, err_lock, enabled=install_signal_handlers):
            session = server.run_subprocess(child_cmd)
    except OSError as exc:
        with err_lock:
            err_stream.write(f"error: failed to launch child command {child_cmd[0]!r}: {exc}\n")
            err_stream.flush()
        return 1

    if session.protocol_errors:
        with err_lock:
            err_stream.writelines(
                f"bridge protocol error: {proto_err}\n" for proto_err in session.protocol_errors
            )
            err_stream.flush()
        return 1 if session.returncode == 0 else session.returncode
    if session.returncode < 0:
        return 128 + abs(session.returncode)
    if session.returncode == 0 and not session.ok:
        detail = ""
        if session.result is not None:
            parts = [p for p in (session.result.error_code, session.result.error) if p]
            detail = ": ".join(parts)
        with err_lock:
            suffix = f" ({detail})" if detail else ""
            err_stream.write(f"bridge error: child exited 0 with result.ok=false{suffix}\n")
            err_stream.flush()
        return 1
    return session.returncode


def _parse_cli_session_options(
    args: argparse.Namespace,
) -> tuple[dict[str, Any], tuple[bool, int | None], BridgeBusMode | None]:
    options = _parse_options(args.option or ())
    has_pad_byte, pad_byte_val = _parse_pad_byte_arg(args.pad_byte)
    bus_mode: BridgeBusMode | None = (
        None if args.bus_mode == "auto" else cast("BridgeBusMode", args.bus_mode)
    )
    if bus_mode == "kline" and has_pad_byte and pad_byte_val is not None:
        raise ValueError("--pad-byte cannot be set when --bus-mode is 'kline'")
    if has_pad_byte and bus_mode != "kline":
        options["pad_frame"] = pad_byte_val is not None
        options["pad_byte"] = pad_byte_val
    return options, (has_pad_byte, pad_byte_val), bus_mode


def _open_cli_connection(
    args: argparse.Namespace,
    *,
    bus_mode: BridgeBusMode | None,
    options: dict[str, Any],
    registry: TransportRegistry,
    err_stream: TextIO,
) -> tuple[TransportConnection | None, int]:
    try:
        cfg = _resolve_adapter_config(
            args,
            bus_mode=bus_mode,
            options=options,
            registry=registry,
        )
    except ValueError as exc:
        err_stream.write(f"error: {exc}\n")
        err_stream.flush()
        return None, 2
    except KeyError as exc:
        err_stream.write(f"error: failed to open adapter {args.adapter!r}: {exc}\n")
        err_stream.flush()
        return None, 1
    try:
        return registry.open(cfg), 0
    except (KeyError, ValueError, TransportError) as exc:
        err_stream.write(f"error: failed to open adapter {args.adapter!r}: {exc}\n")
        err_stream.flush()
        return None, 1


def run_bridge_cli(  # noqa: PLR0913
    argv: Sequence[str] | None = None,
    *,
    registry: TransportRegistry | None = None,
    connection: TransportConnection | None = None,
    stdout: TextIO | None = None,
    stderr: TextIO | None = None,
    prog: str | None = None,
    install_signal_handlers: bool = True,
) -> int:
    """Execute the standalone CLI bridge runner and return a process exit code."""
    out_stream = sys.stdout if stdout is None else stdout
    err_stream = sys.stderr if stderr is None else stderr
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    bridge_argv, child_cmd = _split_bridge_and_child_argv(raw_argv)

    parser = build_bridge_cli_parser(prog=prog)
    try:
        with contextlib.redirect_stdout(out_stream), contextlib.redirect_stderr(err_stream):
            args = parser.parse_args(bridge_argv)
    except SystemExit as exc:
        return int(exc.code) if isinstance(exc.code, int) else 2

    effective_registry = build_default_cli_registry(
        base_registry=registry,
        plugin_dirs=tuple(args.plugin_dir or ()),
    )

    if args.list_adapters:
        out_stream.write(json.dumps(effective_registry.describe_providers(), indent=2) + "\n")
        out_stream.flush()
        return 0

    if not child_cmd:
        err_stream.write(
            "error: missing child command after '--' "
            "(example: --adapter loopback -- python3 flasher.pyz read)\n"
        )
        err_stream.flush()
        return 2

    try:
        options, pad_byte_opt, bus_mode = _parse_cli_session_options(args)
    except ValueError as exc:
        err_stream.write(f"error: {exc}\n")
        err_stream.flush()
        return 2

    owns_connection = connection is None
    active_conn = connection
    if active_conn is None:
        active_conn, err_code = _open_cli_connection(
            args,
            bus_mode=bus_mode,
            options=options,
            registry=effective_registry,
            err_stream=err_stream,
        )
        if active_conn is None:
            return err_code

    try:
        return _execute_bridge_session(
            args,
            child_cmd,
            active_conn=active_conn,
            bus_mode=bus_mode,
            pad_byte_opt=pad_byte_opt,
            out_stream=out_stream,
            err_stream=err_stream,
            install_signal_handlers=install_signal_handlers,
        )
    finally:
        if owns_connection:
            with contextlib.suppress(Exception):
                active_conn.close()


def main(argv: Sequence[str] | None = None) -> int:
    """Console entrypoint for ``nulz-transport-bridge``."""
    return run_bridge_cli(argv)


if __name__ == "__main__":
    raise SystemExit(main())


__all__ = [
    "TRANSPORT_PROVIDER_ENTRY_POINT_GROUP",
    "LoopbackTransportConnection",
    "LoopbackTransportProvider",
    "build_bridge_cli_parser",
    "build_default_cli_registry",
    "main",
    "run_bridge_cli",
]
