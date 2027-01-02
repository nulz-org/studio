"""Toolkit-free CLI parsing, validation, and dispatch for nulz."""

from __future__ import annotations

import argparse
import contextlib
import math
import sys
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Protocol

from nulz import PRODUCT_NAME, PRODUCT_SLUG, __version__
from nulz import analytics as dashboard_analytics
from nulz import logfile as dashboard_log
from nulz import settings as dashboard_settings
from nulz.model import DEFAULT_BITRATE
from nulz.recording import RecoverySummary, recover_recording

if TYPE_CHECKING:
    import logging
    from collections.abc import Callable, Generator, Sequence

DESCRIPTION = (
    "nulz - universal multi-ECU telemetry, ROM calibration, flashing, and AI/MCP workbench."
)
LOG = dashboard_log.logger()

MAX_STANDARD_CAN_ID = 0x7FF


def parse_standard_can_id(value: str) -> int:
    """Parse an 11-bit standard CAN arbitration ID in ``0x001..0x7FF``."""
    try:
        can_id = int(value, 0)
    except (TypeError, ValueError) as error:
        raise ValueError(
            f"standard CAN ID must be in 0x001..0x{MAX_STANDARD_CAN_ID:03X}"
        ) from error
    if not 1 <= can_id <= MAX_STANDARD_CAN_ID:
        raise ValueError(f"standard CAN ID must be in 0x001..0x{MAX_STANDARD_CAN_ID:03X}")
    return can_id


@dataclass(frozen=True)
class DriverCheck:
    """Verify the native PCAN-Basic library without opening a channel or GUI."""


@dataclass(frozen=True)
class McpStdioProxy:
    """Forward MCP JSON-RPC over stdin/stdout to the running local HTTP MCP server."""

    config_dir: Path | None = None


@dataclass(frozen=True)
class RecoverRecording:
    """Recover the validated prefix of an unfinished MLVLG file without a GUI."""

    source: Path
    output: Path
    log_file: Path | None


@dataclass(frozen=True)
class LaunchDashboard:
    """Validated startup parameters for the interactive nulz workbench UI."""

    channel: str
    bitrate: int
    transport: str
    protocol: str
    listen_only: bool
    reset_channel: bool
    demo: bool
    smoke_test: bool
    settings: Path | None
    log_file: Path | None
    no_log_file: bool
    replay: Path | None
    replay_speed: float
    replay_loop: bool
    no_auto_connect: bool
    record: Path | None
    demo_source: str | None = None
    expect_qpa: str | None = None
    plugin_dirs: tuple[Path, ...] = ()
    enabled_plugins: tuple[str, ...] = ()
    disabled_plugins: tuple[str, ...] = ()
    channel_explicit: bool = False
    transport_explicit: bool = False
    bitrate_explicit: bool = False

    def to_namespace(self) -> argparse.Namespace:
        return argparse.Namespace(
            channel=self.channel,
            bitrate=self.bitrate,
            transport=self.transport,
            protocol=self.protocol,
            listen_only=self.listen_only,
            reset_channel=self.reset_channel,
            demo=self.demo,
            demo_source=self.demo_source,
            smoke_test=self.smoke_test,
            settings=self.settings,
            log_file=self.log_file,
            no_log_file=self.no_log_file,
            replay=self.replay,
            replay_speed=self.replay_speed,
            replay_loop=self.replay_loop,
            no_auto_connect=self.no_auto_connect,
            record=self.record,
            recover_recording=None,
            recovery_output=None,
            expect_qpa=self.expect_qpa,
            plugin_dirs=list(self.plugin_dirs),
            enabled_plugins=list(self.enabled_plugins),
            disabled_plugins=list(self.disabled_plugins),
        )


LaunchPlan = DriverCheck | McpStdioProxy | RecoverRecording | LaunchDashboard


class CliServices(Protocol):
    def check_pcan_driver(self) -> None: ...
    def run_mcp_stdio(self, config_dir: Path | None) -> int: ...
    def recover(self, source: Path, output: Path) -> RecoverySummary: ...
    def configure_log(self, path: Path, *, level: str | None = None) -> None: ...
    def write_stdout(self, text: str) -> None: ...


class DefaultCliServices:
    def check_pcan_driver(self) -> None:
        from nulz.sources import _check_pcan_driver  # noqa: PLC0415

        _check_pcan_driver()

    def run_mcp_stdio(self, config_dir: Path | None) -> int:
        from nulz.mcp.stdio_proxy import run_stdio_proxy  # noqa: PLC0415

        return run_stdio_proxy(config_dir=config_dir)

    def recover(self, source: Path, output: Path) -> RecoverySummary:
        return recover_recording(source, output)

    def configure_log(self, path: Path, *, level: str | None = None) -> None:
        dashboard_log.configure(path, level=level)
        dashboard_log.configure_flasher(path.with_name(dashboard_log.FLASHER_FILE_NAME))

    def write_stdout(self, text: str) -> None:
        sys.stdout.write(f"{text}\n")


def build_parser(
    *,
    platform: str | None = None,
    prog: str | None = None,
    description: str | None = None,
) -> argparse.ArgumentParser:
    resolved_platform = sys.platform if platform is None else platform
    parser = argparse.ArgumentParser(
        prog=prog,
        description=DESCRIPTION if description is None else description,
    )
    parser.add_argument(
        "--version",
        action="version",
        version=f"%(prog)s {__version__}",
    )
    parser.add_argument(
        "--transport",
        default=None,
        help="transport provider ID (e.g. python-can, gs_usb, sm2, j2534, serial-kline)",
    )
    parser.add_argument(
        "--protocol",
        default="",
        help="optional diagnostic protocol ID (e.g. obd2, uds, dbc_can)",
    )
    parser.add_argument("--channel", default=None)
    parser.add_argument("--bitrate", type=int, default=None)
    parser.add_argument(
        "--listen-only",
        action="store_true",
        help="open CAN adapter without transmission or ACK participation",
    )
    parser.add_argument(
        "--reset-channel",
        action=argparse.BooleanOptionalAction,
        default=resolved_platform == "darwin",
        help="release the PCAN-Basic channel before and after use (default on macOS)",
    )
    parser.add_argument(
        "--demo",
        action="store_true",
        help="run with the synthetic telemetry demo source (plugin or universal semantic)",
    )
    parser.add_argument(
        "--demo-source",
        default=None,
        help=(
            "select synthetic demo source ('auto', 'universal', or plugin source_id; "
            "implies --demo, never persisted)"
        ),
    )
    parser.add_argument(
        "--smoke-test",
        action="store_true",
        help=argparse.SUPPRESS,
    )
    parser.add_argument(
        "--expect-qpa",
        default=None,
        help=argparse.SUPPRESS,
    )
    parser.add_argument(
        "--pcan-driver-check",
        action="store_true",
        help=argparse.SUPPRESS,
    )
    parser.add_argument(
        "--settings",
        type=Path,
        help="presentation settings file (default: the per-user file)",
    )
    parser.add_argument(
        "--log-file",
        type=Path,
        help="log file of this run (default: the per-user file beside the settings file)",
    )
    parser.add_argument(
        "--no-log-file",
        action="store_true",
        help="run without a log file",
    )
    parser.add_argument("--replay", type=Path)
    parser.add_argument("--replay-speed", type=float, default=1.0)
    parser.add_argument(
        "--replay-loop",
        action="store_true",
        help="repeat the replay from its start when it ends",
    )
    parser.add_argument(
        "--no-auto-connect",
        action="store_true",
        help="disable automatic adapter connection on startup (overrides Settings)",
    )
    parser.add_argument(
        "--record",
        type=Path,
        help="start MLVLG recording to this new file",
    )
    parser.add_argument(
        "--plugin-dir",
        action="append",
        type=Path,
        default=[],
        help="additional local plugin directory to discover (repeatable)",
    )
    parser.add_argument(
        "--enable-plugin",
        action="append",
        default=[],
        help="enable an optional plugin by plugin_id (repeatable, e.g. --enable-plugin subaru)",
    )
    parser.add_argument(
        "--disable-plugin",
        action="append",
        default=[],
        help="disable a plugin by plugin_id (repeatable, e.g. --disable-plugin dbc_can)",
    )
    parser.add_argument(
        "--recover-recording",
        type=Path,
        help="recover the validated prefix of an unfinished MLVLG recording without opening the UI",
    )
    parser.add_argument(
        "--recovery-output",
        type=Path,
        help="new destination for --recover-recording; the source is retained",
    )
    parser.add_argument(
        "--mcp-stdio",
        action="store_true",
        help="proxy MCP JSON-RPC over stdin/stdout to the running local HTTP MCP server",
    )
    return parser


def _validate_exclusive_modes(
    parser: argparse.ArgumentParser,
    args: argparse.Namespace,
) -> McpStdioProxy | None:
    has_session_flags = (
        args.record is not None
        or args.replay is not None
        or args.demo
        or args.demo_source is not None
        or args.pcan_driver_check
        or args.smoke_test
    )
    if args.mcp_stdio:
        if (
            args.recover_recording is not None
            or args.recovery_output is not None
            or has_session_flags
        ):
            parser.error(
                "--mcp-stdio cannot be combined with live, replay, recovery, or diagnostic modes"
            )
        config_dir = args.settings.parent if args.settings is not None else None
        return McpStdioProxy(config_dir=config_dir)
    if (args.recover_recording is None) != (args.recovery_output is None):
        parser.error("--recover-recording and --recovery-output are required together")
    if args.recover_recording is not None and has_session_flags:
        parser.error("recording recovery cannot be combined with live, replay or diagnostic modes")
    return None


def _resolve_paths(
    args: argparse.Namespace,
) -> tuple[bool, bool, Path | None, Path | None, bool]:
    demo = bool(args.demo or args.demo_source is not None)
    no_auto_connect = bool(args.no_auto_connect)
    settings: Path | None = args.settings if isinstance(args.settings, Path) else None
    no_log_file = bool(args.no_log_file)
    if args.smoke_test:
        demo = True
        no_auto_connect = True
        settings = None
        no_log_file = True
    elif settings is None:
        settings = Path(dashboard_settings.default_path(PRODUCT_NAME, PRODUCT_SLUG))

    if no_log_file:
        log_file: Path | None = None
    elif isinstance(args.log_file, Path):
        log_file = args.log_file
    else:
        log_file = (
            settings.with_name(dashboard_log.FILE_NAME)
            if settings is not None
            else dashboard_log.default_path(PRODUCT_NAME, PRODUCT_SLUG)
        )
    return demo, no_auto_connect, settings, log_file, no_log_file


def default_transport_for_platform(platform: str | None = None) -> tuple[str, str]:
    """Return the default ``(transport, channel)`` pair for ``platform``.

    Windows starts with no blind hardware adapter selected so fresh installs do not
    immediately fail against ``PCAN_USBBUS1`` when no PCAN device is attached.
    """
    resolved = sys.platform if platform is None else platform
    if resolved == "win32":
        return "", ""
    return "python-can", "PCAN_USBBUS1"


def parse_cli(
    argv: Sequence[str] | None = None,
    *,
    platform: str | None = None,
    prog: str | None = None,
    description: str | None = None,
) -> LaunchPlan:
    parser = build_parser(
        platform=platform,
        prog=prog,
        description=description,
    )
    args = parser.parse_args(argv)
    mcp_plan = _validate_exclusive_modes(parser, args)
    if mcp_plan is not None:
        return mcp_plan

    bitrate = DEFAULT_BITRATE if args.bitrate is None else args.bitrate
    if bitrate <= 0:
        raise SystemExit("bitrate must be positive")
    if not math.isfinite(args.replay_speed) or args.replay_speed <= 0:
        raise SystemExit("replay speed must be positive")
    if args.pcan_driver_check:
        return DriverCheck()

    demo, no_auto_connect, settings, log_file, no_log_file = _resolve_paths(args)
    if args.recover_recording is not None:
        return RecoverRecording(
            source=args.recover_recording,
            output=args.recovery_output,
            log_file=log_file,
        )

    channel_explicit = args.channel is not None
    transport_explicit = args.transport is not None
    bitrate_explicit = args.bitrate is not None
    default_transport, default_channel = default_transport_for_platform(platform)
    if transport_explicit:
        resolved_transport = str(args.transport).strip().lower()
    elif channel_explicit and not default_transport:
        resolved_transport = "python-can"
    else:
        resolved_transport = default_transport
    if channel_explicit:
        resolved_channel = str(args.channel)
    elif transport_explicit:
        resolved_channel = "PCAN_USBBUS1" if resolved_transport == "python-can" else ""
    else:
        resolved_channel = default_channel
    raw_demo_source = getattr(args, "demo_source", None)
    demo_source = (
        str(raw_demo_source).strip().lower() or None if raw_demo_source is not None else None
    )
    return LaunchDashboard(
        channel=resolved_channel,
        bitrate=bitrate,
        transport=resolved_transport,
        protocol=str(args.protocol or "").strip().lower(),
        listen_only=args.listen_only,
        reset_channel=args.reset_channel,
        demo=demo,
        demo_source=demo_source,
        smoke_test=args.smoke_test,
        settings=settings,
        log_file=log_file,
        no_log_file=no_log_file,
        replay=args.replay,
        replay_speed=args.replay_speed,
        replay_loop=args.replay_loop,
        no_auto_connect=no_auto_connect,
        record=args.record,
        expect_qpa=args.expect_qpa,
        plugin_dirs=tuple(args.plugin_dir or ()),
        enabled_plugins=tuple(
            str(pid).strip().lower() for pid in (args.enable_plugin or ()) if str(pid).strip()
        ),
        disabled_plugins=tuple(
            str(pid).strip().lower() for pid in (args.disable_plugin or ()) if str(pid).strip()
        ),
        channel_explicit=channel_explicit,
        transport_explicit=transport_explicit,
        bitrate_explicit=bitrate_explicit,
    )


def evaluate_smoke_result(*, unhandled_failed: bool, completed_groups: int) -> int:
    if unhandled_failed:
        raise SystemExit("workbench smoke test reported an unhandled exception")
    if completed_groups == 0:
        raise SystemExit("workbench smoke test received no complete snapshots")
    return 0


def format_recovery_message(recovered: RecoverySummary) -> str:
    detail = (
        f"{recovered.discarded_bytes} damaged trailing bytes excluded"
        if recovered.tail_error is not None
        else "capture completeness is unknown"
    )
    return (
        f"Recovered prefix: {recovered.data_records} valid records to {recovered.output}; "
        f"{detail}; source retained at {recovered.source}"
    )


@contextlib.contextmanager
def _cli_analytics_session(log_file: Path | None = None) -> Generator[None, None, None]:
    configured = False
    if dashboard_analytics.get_client() is None:
        s = dashboard_settings.load(None)
        if s.telemetry_enabled:
            spool_path = (
                dashboard_log.log_directory(PRODUCT_NAME, PRODUCT_SLUG, log_file=log_file)
                / dashboard_analytics.SPOOL_FILE_NAME
            )
            dashboard_analytics.configure(
                distinct_id=s.telemetry_id or str(uuid.uuid4()),
                enabled=True,
                theme=s.theme,
                unit_system=s.unit_system,
                spool_path=spool_path,
            )
            configured = True
    try:
        yield
    finally:
        if configured:
            dashboard_analytics.shutdown()


def run_plan(
    plan: LaunchPlan,
    *,
    launch: Callable[[LaunchDashboard], int],
    services: CliServices | None = None,
    log: logging.Logger | None = None,
) -> int:
    active_services = DefaultCliServices() if services is None else services
    active_log = LOG if log is None else log
    if isinstance(plan, DriverCheck):
        try:
            active_services.check_pcan_driver()
        except Exception as error:
            detail = str(error).strip()
            message = (
                f"PCAN-Basic driver check failed: {detail}"
                if detail
                else f"PCAN-Basic driver check failed: {type(error).__name__}"
            )
            raise SystemExit(message) from error
        return 0
    if isinstance(plan, McpStdioProxy):
        with _cli_analytics_session():
            dashboard_analytics.track("mcp_server_started", {"transport": "stdio"})
            try:
                return active_services.run_mcp_stdio(plan.config_dir)
            except RuntimeError as error:
                raise SystemExit(str(error)) from error
    if plan.log_file is not None:
        if isinstance(plan, LaunchDashboard) and plan.settings is not None:
            active_services.configure_log(
                plan.log_file,
                level=dashboard_settings.read_log_level(plan.settings),
            )
        else:
            active_services.configure_log(plan.log_file)
    if isinstance(plan, RecoverRecording):
        with _cli_analytics_session(plan.log_file):
            try:
                recovered = active_services.recover(plan.source, plan.output)
            except (OSError, ValueError) as error:
                dashboard_analytics.track("recording_recovered", {"outcome": "failed"})
                active_log.error(
                    "recovery failed; source retained at %s: %s",
                    plan.source,
                    error,
                )
                raise SystemExit(str(error)) from error
            dashboard_analytics.track("recording_recovered", {"outcome": "ok"})
            message = format_recovery_message(recovered)
            active_log.warning(message)
            active_services.write_stdout(message)
            return 0
    return launch(plan)


def _default_launch(plan: LaunchDashboard) -> int:
    from nulz.qt_ui.launch import launch_qt  # noqa: PLC0415

    return launch_qt(plan)


def main(  # noqa: PLR0913
    argv: Sequence[str] | None = None,
    *,
    launch: Callable[[LaunchDashboard], int] | None = None,
    platform: str | None = None,
    prog: str | None = None,
    description: str | None = None,
    services: CliServices | None = None,
    log: logging.Logger | None = None,
) -> int:
    plan = parse_cli(
        argv,
        platform=platform,
        prog=prog,
        description=description,
    )
    return run_plan(
        plan,
        launch=_default_launch if launch is None else launch,
        services=services,
        log=log,
    )


if __name__ == "__main__":
    raise SystemExit(main())
