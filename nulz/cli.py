"""Toolkit-free CLI parsing, validation, and dispatch for the CAN dashboard."""

from __future__ import annotations

import argparse
from dataclasses import dataclass
import math
from pathlib import Path
import sys
from typing import Callable, Protocol, Sequence

from tools.can_dashboard import PRODUCT_NAME, PRODUCT_SLUG, __version__
from tools.can_dashboard import logfile as dashboard_log
from tools.can_dashboard import settings as dashboard_settings
from tools.can_dashboard.model import DEFAULT_BITRATE, DEFAULT_CAN_ID
from tools.can_dashboard.recording import RecoverySummary, recover_recording
from tools.logs import can_telemetry, can_telemetry_schema

DESCRIPTION = "Cross-platform live dashboard for VQ custom CAN telemetry."
LOG = dashboard_log.logger()


def parse_standard_can_id(value: str) -> int:
    try:
        can_id = int(value, 0)
    except (TypeError, ValueError) as error:
        raise ValueError(
            f"base CAN ID must be in 0x001..0x{can_telemetry_schema.MAX_BASE_CAN_ID:03X}"
        ) from error
    if not 1 <= can_id <= can_telemetry_schema.MAX_BASE_CAN_ID:
        raise ValueError(
            f"base CAN ID must be in 0x001..0x{can_telemetry_schema.MAX_BASE_CAN_ID:03X}"
        )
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
    """Validated startup parameters for the interactive dashboard UI."""

    channel: str
    bitrate: int
    can_id: int
    schema: Path
    watch_catalog: Path
    tick_divisor: int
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
    expect_qpa: str | None = None
    plugin_dirs: tuple[Path, ...] = ()
    disabled_plugins: tuple[str, ...] = ()
    vq_data_pack: Path | None = None

    def to_namespace(self) -> argparse.Namespace:
        return argparse.Namespace(
            channel=self.channel,
            bitrate=self.bitrate,
            can_id=self.can_id,
            schema=self.schema,
            watch_catalog=self.watch_catalog,
            tick_divisor=self.tick_divisor,
            listen_only=self.listen_only,
            reset_channel=self.reset_channel,
            demo=self.demo,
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
            disabled_plugins=list(self.disabled_plugins),
            vq_data_pack=self.vq_data_pack,
        )


LaunchPlan = DriverCheck | McpStdioProxy | RecoverRecording | LaunchDashboard


class CliServices(Protocol):
    def check_pcan_driver(self) -> None: ...
    def run_mcp_stdio(self, config_dir: Path | None) -> int: ...
    def recover(self, source: Path, output: Path) -> RecoverySummary: ...
    def configure_log(self, path: Path) -> None: ...
    def write_stdout(self, text: str) -> None: ...


class DefaultCliServices:
    def check_pcan_driver(self) -> None:
        from tools.can_dashboard.sources import _check_pcan_driver

        _check_pcan_driver()

    def run_mcp_stdio(self, config_dir: Path | None) -> int:
        from tools.can_dashboard.mcp.stdio_proxy import run_stdio_proxy

        return run_stdio_proxy(config_dir=config_dir)

    def recover(self, source: Path, output: Path) -> RecoverySummary:
        return recover_recording(source, output)

    def configure_log(self, path: Path) -> None:
        dashboard_log.configure(path)
        dashboard_log.configure_flasher(
            path.with_name(dashboard_log.FLASHER_FILE_NAME)
        )

    def write_stdout(self, text: str) -> None:
        print(text)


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
    parser.add_argument("--channel", default="PCAN_USBBUS1")
    parser.add_argument("--bitrate", type=int, default=DEFAULT_BITRATE)
    parser.add_argument(
        "--can-id",
        type=lambda value: int(value, 0),
        default=DEFAULT_CAN_ID,
    )
    parser.add_argument(
        "--schema",
        type=Path,
        default=can_telemetry.DEFAULT_SCHEMA,
        help="ROM-neutral telemetry wire-schema JSON",
    )
    parser.add_argument(
        "--watch-catalog",
        type=Path,
        default=can_telemetry.DEFAULT_WATCH_CATALOG,
        help="Dynamic Watch RAM parameter catalog JSON",
    )
    parser.add_argument("--tick-divisor", type=int, default=1)
    parser.add_argument(
        "--listen-only",
        action="store_true",
        help="open PCAN without transmission or ACK participation",
    )
    parser.add_argument(
        "--reset-channel",
        action=argparse.BooleanOptionalAction,
        default=resolved_platform == "darwin",
        help="release the PCAN-Basic channel before and after use (default on macOS)",
    )
    parser.add_argument("--demo", action="store_true")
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
        help="log file of this run (default: the per-user file beside the "
        "settings file)",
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
        "--disable-plugin",
        action="append",
        default=[],
        help="disable a plugin by plugin_id (repeatable, e.g. --disable-plugin vq_hr)",
    )
    parser.add_argument(
        "--vq-data-pack",
        type=Path,
        default=None,
        help="optional VQ HR data-pack directory or pack.toml manifest",
    )
    parser.add_argument(
        "--recover-recording",
        type=Path,
        help="recover the validated prefix of an unfinished MLVLG recording without opening the dashboard",
    )
    parser.add_argument(
        "--recovery-output",
        type=Path,
        help="new destination for --recover-recording; the source is retained",
    )
    parser.add_argument(
        "--mcp-stdio",
        action="store_true",
        help="proxy MCP JSON-RPC over stdin/stdout to the running dashboard HTTP MCP server",
    )
    return parser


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
    if args.mcp_stdio:
        if (
            args.recover_recording is not None
            or args.recovery_output is not None
            or args.record is not None
            or args.replay is not None
            or args.demo
            or args.pcan_driver_check
            or args.smoke_test
        ):
            parser.error("--mcp-stdio cannot be combined with live, replay, recovery, or diagnostic modes")
        config_dir = args.settings.parent if args.settings is not None else None
        return McpStdioProxy(config_dir=config_dir)
    if (args.recover_recording is None) != (args.recovery_output is None):
        parser.error("--recover-recording and --recovery-output are required together")
    if args.recover_recording is not None and (
        args.record is not None
        or args.replay is not None
        or args.demo
        or args.pcan_driver_check
        or args.smoke_test
    ):
        parser.error("recording recovery cannot be combined with live, replay or diagnostic modes")
    if args.bitrate <= 0:
        raise SystemExit("bitrate must be positive")
    if not 1 <= args.can_id <= can_telemetry_schema.MAX_BASE_CAN_ID:
        raise SystemExit(
            f"base CAN ID must be in 0x001..0x{can_telemetry_schema.MAX_BASE_CAN_ID:03X}"
        )
    if not 1 <= args.tick_divisor <= 0xFF:
        raise SystemExit("tick divisor must be in 1..255")
    if not math.isfinite(args.replay_speed) or args.replay_speed <= 0:
        raise SystemExit("replay speed must be positive")
    if args.pcan_driver_check:
        return DriverCheck()

    demo = args.demo
    no_auto_connect = args.no_auto_connect
    settings = args.settings
    no_log_file = args.no_log_file
    if args.smoke_test:
        demo = True
        no_auto_connect = True
        settings = None
        no_log_file = True
    elif settings is None:
        settings = dashboard_settings.default_path(
            PRODUCT_NAME,
            PRODUCT_SLUG,
        )

    if no_log_file:
        log_file = None
    elif args.log_file is None:
        log_file = dashboard_log.default_path(
            PRODUCT_NAME,
            PRODUCT_SLUG,
        )
    else:
        log_file = args.log_file

    if args.recover_recording is not None:
        return RecoverRecording(
            source=args.recover_recording,
            output=args.recovery_output,
            log_file=log_file,
        )

    return LaunchDashboard(
        channel=args.channel,
        bitrate=args.bitrate,
        can_id=args.can_id,
        schema=args.schema,
        watch_catalog=args.watch_catalog,
        tick_divisor=args.tick_divisor,
        listen_only=args.listen_only,
        reset_channel=args.reset_channel,
        demo=demo,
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
        disabled_plugins=tuple(
            str(pid).strip().lower() for pid in (args.disable_plugin or ()) if str(pid).strip()
        ),
        vq_data_pack=args.vq_data_pack,
    )


def evaluate_smoke_result(*, unhandled_failed: bool, completed_groups: int) -> int:
    if unhandled_failed:
        raise SystemExit("dashboard smoke test reported an unhandled exception")
    if completed_groups == 0:
        raise SystemExit("dashboard smoke test received no complete groups")
    return 0


def format_recovery_message(recovered: RecoverySummary) -> str:
    detail = (
        f"{recovered.excluded_bytes} damaged trailing bytes excluded"
        if recovered.tail_error is not None
        else "capture completeness is unknown"
    )
    return (
        f"Recovered prefix: {recovered.validation.data_records} valid records to {recovered.output}; "
        f"{detail}; source retained at {recovered.source}"
    )


def run_plan(
    plan: LaunchPlan,
    *,
    launch: Callable[[LaunchDashboard], int],
    services: CliServices | None = None,
    log=None,
) -> int:
    active_services = DefaultCliServices() if services is None else services
    active_log = LOG if log is None else log
    if isinstance(plan, DriverCheck):
        active_services.check_pcan_driver()
        return 0
    if isinstance(plan, McpStdioProxy):
        try:
            return active_services.run_mcp_stdio(plan.config_dir)
        except RuntimeError as error:
            raise SystemExit(str(error)) from error
    if plan.log_file is not None:
        active_services.configure_log(plan.log_file)
    if isinstance(plan, RecoverRecording):
        try:
            recovered = active_services.recover(plan.source, plan.output)
        except (OSError, ValueError) as error:
            active_log.error(
                "recovery failed; source retained at %s: %s",
                plan.source,
                error,
            )
            raise SystemExit(str(error)) from error
        message = format_recovery_message(recovered)
        active_log.warning(message)
        active_services.write_stdout(message)
        return 0
    return launch(plan)


def _default_launch(plan: LaunchDashboard) -> int:
    from tools.can_dashboard.qt_ui.launch import launch_qt

    return launch_qt(plan)


def main(
    argv: Sequence[str] | None = None,
    *,
    launch: Callable[[LaunchDashboard], int] | None = None,
    platform: str | None = None,
    prog: str | None = None,
    description: str | None = None,
    services: CliServices | None = None,
    log=None,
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
