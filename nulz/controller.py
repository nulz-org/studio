"""Toolkit-free controller for CAN dashboard transport, PAGE, and session state."""

from __future__ import annotations

from dataclasses import dataclass, replace
import json
from pathlib import Path
import queue
import threading
import time
from typing import Callable, Protocol

from tools.can_dashboard import cli as dashboard_cli
from tools.can_dashboard import logfile as dashboard_log
from tools.can_dashboard import settings as dashboard_settings
from tools.can_dashboard.inbox import LegacyInbox
from tools.can_dashboard.model import (
    BASE_TICK_SECONDS,
    DEFAULT_BITRATE,
    DEFAULT_CAN_ID,
    DashboardModel,
    FrameClock,
    FrameRecord,
    SnapshotRecord,
)
from tools.can_dashboard.replay import ReplayLoaded, load_replay
from tools.can_dashboard.sources import (
    CALIBRATION_REQUEST,
    CALIBRATION_REQUEST_ID,
    IDENTIFY_ECU,
    ControlRequest,
    ControlStatus,
    EcuIdentity,
    PcanConfiguration,
    SourceStatus,
    run_demo,
    run_pcan,
)
from tools.logs import can_telemetry
from tools.logs import can_telemetry_schema

# The spacing of the frames of one dynamic page configuration: the ECU
# consumes at most one control frame per 10.24 ms tick.
PAGE_FRAME_SPACING = 0.02
# How long after its last frame is due a configuration may take to appear in
# the configuration byte of the dynamic page.
PAGE_ECHO_TIMEOUT = 1.0
CONTROL_QUEUE_SIZE = 32
# The commands of the frame that completes a page configuration.
PAGE_FINAL_COMMANDS = frozenset({"page-commit", "page-default"})

LOG = dashboard_log.logger()


class Clock(Protocol):
    def monotonic(self) -> float: ...
    def wall_time(self) -> float: ...
    def strftime(self, fmt: str) -> str: ...


class SystemClock:
    def monotonic(self) -> float:
        return time.monotonic()

    def wall_time(self) -> float:
        return time.time()

    def strftime(self, fmt: str) -> str:
        return time.strftime(fmt)


@dataclass(frozen=True)
class PageRequest:
    """A queued configuration of the dynamic page and the monotonic time by
    which the page must echo it.

    ``final_index`` places its final frame among the final page frames that
    the connection queues. ``committed`` marks that frame sent, and
    ``echoed`` a snapshot after it whose configuration byte names the
    configuration. ``resent`` marks the dashboard sending it again after an
    ECU restart.
    """

    configuration_id: int
    deadline: float
    final_index: int = 0
    committed: bool = False
    echoed: bool = False
    resent: bool = False


def load_configuration_frames(path):
    """The command frames of the dynamic page configurations, or None when
    the file cannot be read."""
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, UnicodeError, ValueError):
        return None


def offered_configurations(labels, frames):
    """The labels of the configurations that the page menu offers: the
    default and every configuration that the command frames install. A
    historical configuration of the schema has no frames."""
    if frames is None:
        return {}
    installed = {
        row["id"]
        for row in frames.get("configurations", ())
        if isinstance(row, dict) and type(row.get("id")) is int
    }
    return {
        configuration_id: label
        for configuration_id, label in labels.items()
        if configuration_id == 0 or configuration_id in installed
    }


def identified_rom(document, calibration_ids):
    """Match full ECU-reported calibration IDs to one exact frame document."""
    if not isinstance(document, dict):
        return None
    version = document.get("schema_version")
    if version == 2:
        targets = document.get("targets")
        if not isinstance(targets, dict):
            return None
        roms = targets.keys()
    else:
        roms = (document.get("rom"),)
    matches = []
    for rom in roms:
        target = can_telemetry_schema.configuration_target(document, rom)
        if target is None:
            continue
        known = target.get("calibration_ids", [rom] if version == 1 else [])
        if isinstance(known, list) and any(value in known for value in calibration_ids):
            matches.append(rom)
    return matches[0] if len(matches) == 1 else None


class DashboardController:
    """Headless owner of dashboard transport, control/PAGE, and settings state."""

    def __init__(
        self,
        *,
        profile: str = "tuning",
        can_id: int = DEFAULT_CAN_ID,
        tick_divisor: int = 1,
        schema: Path | None = can_telemetry.DEFAULT_SCHEMA,
        configurations: Path | None = can_telemetry.DEFAULT_CONFIGURATION_FRAMES,
        configuration_frames=None,
        bitrate: int = DEFAULT_BITRATE,
        reset_channel: bool = False,
        settings: dashboard_settings.Settings | None = None,
        settings_path: Path | None = None,
        inbox: LegacyInbox | None = None,
        model: DashboardModel | None = None,
        clock: Clock | None = None,
        log=None,
        thread_factory=threading.Thread,
        on_source_status: Callable[[str, str], None] | None = None,
        on_control_status: Callable[[str], None] | None = None,
        on_stream_command: Callable[[str], None] | None = None,
        on_autostart_reset: Callable[[], None] | None = None,
    ) -> None:
        self.profile = profile
        self.tick_divisor = tick_divisor
        self.schema = schema
        self.bitrate = bitrate
        self.reset_channel = reset_channel
        self.clock: Clock = SystemClock() if clock is None else clock
        self.log = LOG if log is None else log
        self.thread_factory = thread_factory
        self._on_source_status = on_source_status
        self._on_control_status = on_control_status
        self._on_stream_command = on_stream_command
        self._on_autostart_reset = on_autostart_reset

        self.inbox = LegacyInbox() if inbox is None else inbox
        self.model = (
            DashboardModel(profile, can_id, tick_divisor, schema)
            if model is None
            else model
        )
        if configuration_frames is not None:
            self.configuration_frames = configuration_frames
        elif configurations is not None:
            self.configuration_frames = load_configuration_frames(configurations)
        else:
            self.configuration_frames = None

        self.settings_path = settings_path
        self.settings = (
            dashboard_settings.Settings() if settings is None else settings
        )

        self.stop_event: threading.Event | None = None
        self.worker = None
        self.control_requests: queue.Queue | None = None
        self.control_active = False
        self.source_state = "stopped"
        self.source_detail = "not connected"
        self.control_status = "Control: idle"
        self.stream_command = "start"
        self.autostart_desired = False
        self.demo_source = False

        self.page_request: PageRequest | None = None
        self.page_echo_reported: str | None = None
        self.page_memory: int | None = None
        self.page_memory_rom: str | None = None
        self.page_run: int | None = None
        self.page_echoed: int | None = None
        self.page_restart = False
        self.page_rom: str | None = None
        self.page_identity_pending = False
        self.page_identity_valid: threading.Event | None = None
        self.page_resend_pending = False
        self.page_finals_queued = 0
        self.page_finals_done = 0

    def store_settings(self, **changes) -> OSError | None:
        """Adopt changed settings and write them when a file is configured."""
        self.settings = dashboard_settings.Settings(**{
            "theme": self.settings.theme,
            "hero": self.settings.hero,
            "feed": self.settings.feed,
            "timer": self.settings.timer,
            "page_resend": self.settings.page_resend,
            "record_trc": self.settings.record_trc,
            **changes,
        })
        if self.settings_path is None:
            return None
        try:
            dashboard_settings.save(self.settings_path, self.settings)
        except OSError as error:
            return error
        return None

    def set_source_status(self, state: str, detail: str) -> None:
        if (state, detail) != (self.source_state, self.source_detail):
            log_fn = self.log.error if state == "error" else self.log.info
            log_fn("source %s: %s", state, detail)
        self.source_state = state
        self.source_detail = detail
        if self._on_source_status is not None:
            self._on_source_status(state, detail)

    def set_control_status(self, text: str) -> None:
        self.control_status = text
        if self._on_control_status is not None:
            self._on_control_status(text)

    def set_stream_command(self, command: str) -> None:
        self.stream_command = command
        if self._on_stream_command is not None:
            self._on_stream_command(command)

    def new_model(self, can_id: int) -> None:
        self.model = DashboardModel(
            self.profile,
            can_id,
            self.tick_divisor,
            self.schema,
        )
        self.inbox.reset_drops()
        self.page_request = None
        self.page_echo_reported = None
        self.page_finals_queued = 0
        self.page_finals_done = 0
        self.page_memory = None
        self.page_memory_rom = None
        self.page_run = None
        self.page_echoed = None
        self.page_restart = False

    def source_is_active(self, *, has_player: bool = False) -> bool:
        return has_player or (
            self.worker is not None and self.worker.is_alive()
        )

    def _parse_can_id(self, value: str | int) -> int | None:
        if isinstance(value, int) and not isinstance(value, bool):
            if 1 <= value <= 0x7FE:
                return value
            self.set_source_status("error", "data CAN ID must be in 0x001..0x7FE")
            return None
        try:
            return dashboard_cli.parse_standard_can_id(str(value))
        except ValueError as error:
            self.set_source_status("error", str(error))
            return None

    def stop_source(
        self,
        *,
        on_stop_recording: Callable[[], None] | None = None,
        on_clear_player: Callable[[], None] | None = None,
    ) -> None:
        if on_stop_recording is not None:
            on_stop_recording()
        if on_clear_player is not None:
            on_clear_player()
        self.inbox.advance_generation()
        self.clear_page_identity()
        self.demo_source = False
        if self.stop_event is not None:
            self.stop_event.set()
        if self.worker is not None and self.worker.is_alive():
            self.worker.join(timeout=0.3)
        self.inbox.discard_pending()
        self.stop_event = None
        self.worker = None
        self.control_requests = None
        self.control_active = False
        self.set_stream_command("start")
        self.autostart_desired = False
        if self._on_autostart_reset is not None:
            self._on_autostart_reset()
        if self.source_state not in {"stopped", "error"}:
            self.set_source_status("stopped", "source stopped")

    def start_pcan(
        self,
        channel: str,
        can_id_value: str | int,
        *,
        listen_only: bool,
        capture=None,
        on_stop_recording: Callable[[], None] | None = None,
        on_clear_player: Callable[[], None] | None = None,
        on_new_model: Callable[[int], None] | None = None,
    ) -> bool:
        self.stop_source(
            on_stop_recording=on_stop_recording,
            on_clear_player=on_clear_player,
        )
        can_id = self._parse_can_id(can_id_value)
        if can_id is None:
            return False
        stripped = channel.strip()
        if not stripped:
            self.set_source_status("error", "PCAN channel is empty")
            return False
        if on_new_model is not None:
            on_new_model(can_id)
        else:
            self.new_model(can_id)
        config = PcanConfiguration(
            channel=stripped,
            bitrate=self.bitrate,
            can_id=can_id,
            listen_only=listen_only,
            reset_channel=self.reset_channel,
        )
        self.stop_event = threading.Event()
        self.control_requests = queue.Queue(maxsize=CONTROL_QUEUE_SIZE)
        self.control_active = not config.listen_only
        self.worker = self.thread_factory(
            target=run_pcan,
            args=(
                config,
                self.stop_event,
                self.inbox.emitter(),
                self.control_requests,
                capture,
            ),
            daemon=True,
            name="pcan-reader",
        )
        self.set_source_status("connecting", f"opening {stripped}")
        self.worker.start()
        return True

    def start_demo(
        self,
        can_id_value: str | int,
        *,
        capture=None,
        on_stop_recording: Callable[[], None] | None = None,
        on_clear_player: Callable[[], None] | None = None,
        on_new_model: Callable[[int], None] | None = None,
    ) -> bool:
        self.stop_source(
            on_stop_recording=on_stop_recording,
            on_clear_player=on_clear_player,
        )
        can_id = self._parse_can_id(can_id_value)
        if can_id is None:
            return False
        if on_new_model is not None:
            on_new_model(can_id)
        else:
            self.new_model(can_id)
        self.demo_source = True
        self.stop_event = threading.Event()
        self.control_requests = queue.Queue(maxsize=CONTROL_QUEUE_SIZE)
        self.control_active = True
        self.worker = self.thread_factory(
            target=run_demo,
            args=(
                can_id,
                self.stop_event,
                self.inbox.emitter(),
                self.profile,
                self.schema,
                capture,
                self.control_requests,
            ),
            daemon=True,
            name="telemetry-demo",
        )
        self.worker.start()
        return True

    def start_replay(
        self,
        path: Path,
        can_id_value: str | int,
        *,
        on_stop_recording: Callable[[], None] | None = None,
        on_clear_player: Callable[[], None] | None = None,
        on_new_model: Callable[[int], None] | None = None,
    ) -> bool:
        self.stop_source(
            on_stop_recording=on_stop_recording,
            on_clear_player=on_clear_player,
        )
        can_id = self._parse_can_id(can_id_value)
        if can_id is None:
            return False
        if on_new_model is not None:
            on_new_model(can_id)
        else:
            self.new_model(can_id)
        replay_path = Path(path)
        self.stop_event = threading.Event()
        self.worker = self.thread_factory(
            target=load_replay,
            args=(
                replay_path,
                can_id,
                self.profile,
                self.schema,
                self.inbox.emitter(),
            ),
            daemon=True,
            name="replay-loader",
        )
        self.set_source_status("connecting", f"loading {replay_path.name}")
        self.worker.start()
        return True

    def control_ready(self) -> bool:
        """Report whether an active PCAN connection or the demo source
        takes control frames."""
        if (
            self.control_requests is None
            or self.worker is None
            or not self.worker.is_alive()
        ):
            self.set_control_status(
                "Control error: connect PCAN or start DEMO first"
            )
            return False
        if not self.control_active:
            self.set_control_status(
                "Control error: reconnect with ACK enabled"
            )
            return False
        return True

    def toggle_stream(self) -> bool:
        return self.send_stream_command(self.stream_command)

    def toggle_autostart(self) -> bool:
        enabled = self.model.telemetry_autostart_enabled
        if enabled is None:
            enabled = self.autostart_desired
        command = "autostart_off" if enabled else "autostart_on"
        self.autostart_desired = not enabled
        return self.send_stream_command(command)

    def autostart_face(self) -> tuple[str, bool]:
        enabled = self.model.telemetry_autostart_enabled
        saved = self.model.telemetry_autostart_saved
        if enabled is None or saved is None:
            return "AUTO", False
        if enabled:
            return ("AUTO ON" if saved else "AUTO..."), True
        return ("AUTO OFF" if saved else "AUTO..."), False

    def send_stream_command(self, command: str) -> bool:
        if not self.control_ready():
            return False
        try:
            can_id, payload = can_telemetry_schema.control_frame(
                self.model.decoder.schema,
                self.model.can_id,
                command,
            )
            self.control_requests.put_nowait(
                ControlRequest(command, can_id, payload)
            )
        except queue.Full:
            self.set_control_status("Control error: command queue is full")
            return False
        except ValueError as error:
            self.set_control_status(f"Control error: {error}")
            return False
        self.set_control_status(f"Control: {command.upper()} queued")
        return True

    def set_page_resend(self, enabled: bool) -> OSError | None:
        error = self.store_settings(page_resend=bool(enabled))
        state = "on" if enabled else "off"
        self.set_control_status(f"Control: restart resend {state}")
        return error

    def current_page_profile(self, now: float | None = None) -> bool:
        decoder = self.model.decoder
        last = self.model.last_snapshot_monotonic
        timeout = max(1.0, 3 * self.model.tick_divisor * BASE_TICK_SECONDS)
        current = self.clock.monotonic() if now is None else now
        return (
            last is not None
            and current - last <= timeout
            and decoder.schema_verified
            and decoder.reported_identity == decoder.expected_identity
        )

    def matching_page_frames(self, now: float | None = None):
        if self.demo_source:
            rom = "JK08A"
        elif (
            self.page_identity_valid is not None
            and self.page_identity_valid.is_set()
            and self.current_page_profile(now)
        ):
            rom = self.page_rom
        else:
            return None
        frames = can_telemetry_schema.configuration_target(
            self.configuration_frames, rom
        )
        if frames is not None and frames.get("profile") == self.model.decoder.profile["name"]:
            return frames
        return None

    def clear_page_identity(self) -> None:
        if self.page_identity_valid is not None:
            self.page_identity_valid.clear()
        self.page_identity_valid = None
        self.page_rom = None
        self.page_identity_pending = False
        self.page_resend_pending = False

    def verify_page_identity(self, now: float | None = None) -> bool:
        if not self.control_ready() or self.page_identity_pending:
            return False
        if self.page_run is None or not self.current_page_profile(now):
            self.set_control_status(
                "Control error: start the current telemetry profile before verifying ECU ROM"
            )
            return False
        try:
            self.control_requests.put_nowait(
                ControlRequest(
                    IDENTIFY_ECU,
                    CALIBRATION_REQUEST_ID,
                    CALIBRATION_REQUEST,
                    identity_run=self.page_run,
                )
            )
        except queue.Full:
            self.set_control_status("Control error: command queue is full")
            return False
        self.clear_page_identity()
        self.page_identity_pending = True
        self.set_control_status("Control: reading ECU calibration identity")
        return True

    def note_ecu_identity(
        self,
        identity: EcuIdentity,
        now: float | None = None,
    ) -> None:
        if not self.page_identity_pending or identity.run != self.page_run:
            return
        self.page_identity_pending = False
        resend, self.page_resend_pending = self.page_resend_pending, False
        if not self.current_page_profile(now):
            self.set_control_status(
                "Control error: current telemetry identity was lost"
            )
            return
        rom = identified_rom(self.configuration_frames, identity.calibration_ids)
        if rom is None:
            detail = ", ".join(identity.calibration_ids)
            self.set_control_status(
                f"Control error: no page configurations match ECU calibration {detail}"
                if detail
                else "Control error: ECU calibration identity unavailable"
            )
            return
        self.page_rom = rom
        self.page_identity_valid = threading.Event()
        self.page_identity_valid.set()
        self.set_control_status(f"Control: ECU ROM {rom} verified")
        if resend and self.page_memory_rom == rom and self.settings.page_resend:
            self.send_page_configuration(self.page_memory, resent=True, now=now)

    def send_page_configuration(
        self,
        configuration_id: int,
        *,
        resent: bool = False,
        now: float | None = None,
    ) -> bool:
        """Queue the frames that install one configuration of the dynamic
        page; the configuration byte of the page confirms it."""
        if not self.control_ready():
            return False
        try:
            if self.configuration_frames is None:
                raise ValueError("the configuration frames are not loaded")
            document = self.matching_page_frames(now)
            if document is None:
                raise ValueError("no page configurations match a verified ECU ROM")
            can_id, frames = can_telemetry_schema.configuration_commands(
                document,
                self.model.decoder.profile,
                self.model.can_id,
                configuration_id,
            )
        except ValueError as error:
            self.set_control_status(f"Control error: {error}")
            return False
        free = self.control_requests.maxsize - self.control_requests.qsize()
        if free < len(frames):
            self.set_control_status("Control error: command queue is full")
            return False
        if configuration_id == 0:
            self.page_memory = None
            self.page_memory_rom = None
        for command, payload in frames:
            self.control_requests.put_nowait(
                ControlRequest(
                    command,
                    can_id,
                    payload,
                    PAGE_FRAME_SPACING,
                    identity_valid=self.page_identity_valid,
                )
            )
        self.page_finals_queued += 1
        current = self.clock.monotonic() if now is None else now
        self.page_request = PageRequest(
            configuration_id,
            current + len(frames) * PAGE_FRAME_SPACING + PAGE_ECHO_TIMEOUT,
            self.page_finals_queued,
            resent=resent,
        )
        self.page_echo_reported = None
        label = self.model.configuration_labels[configuration_id]
        if resent:
            self.set_control_status(
                "Control: an ECU restart reset the page to Default;"
                f" page configuration {label} resent"
            )
        else:
            self.set_control_status(f"Control: page configuration {label} queued")
        return True

    def page_echo(self, now: float) -> str | None:
        request = self.page_request
        if request is None:
            return None
        if request.echoed:
            return "confirmed"
        return "not echoed" if now > request.deadline else "waiting"

    def note_page_frame(self, command: str, sent: bool) -> None:
        if command not in PAGE_FINAL_COMMANDS:
            return
        self.page_finals_done += 1
        request = self.page_request
        if (
            sent
            and request is not None
            and request.final_index == self.page_finals_done
        ):
            self.page_request = replace(request, committed=True)

    def note_page_snapshot(self) -> None:
        request = self.page_request
        if (
            request is not None
            and request.committed
            and not request.echoed
            and self.model.page_configuration_id == request.configuration_id
        ):
            self.page_request = replace(request, echoed=True)
            if request.configuration_id:
                self.page_memory = request.configuration_id
                self.page_memory_rom = self.page_rom

    def note_page_restart(
        self,
        snapshot: SnapshotRecord,
        now: float | None = None,
    ) -> None:
        run, self.page_run = self.page_run, snapshot.run
        if run is not None and snapshot.run != run:
            self.clear_page_identity()
            self.page_request = None
            self.page_restart = True
        echoed = self.model.page_configuration_id
        if echoed is None:
            return
        restarted, self.page_restart = self.page_restart, False
        previous, self.page_echoed = self.page_echoed, echoed
        if echoed != 0 or self.page_memory is None:
            return
        label = self.model.configuration_labels[self.page_memory]
        if not restarted:
            if previous:
                self.set_control_status(
                    "Control error: the ECU reset the page to Default"
                    f" without a restart; {label} is not resent"
                )
            return
        if not self.settings.page_resend:
            self.set_control_status(
                "Control: an ECU restart reset the page to Default;"
                " restart resend is off"
            )
            return
        if self.demo_source:
            self.send_page_configuration(self.page_memory, resent=True, now=now)
        elif self.page_memory_rom is not None:
            self.page_resend_pending = self.verify_page_identity(now=now)

    def report_page_echo(self, now: float) -> None:
        state = self.page_echo(now)
        if state in (None, "waiting") or state == self.page_echo_reported:
            return
        self.page_echo_reported = state
        label = self.model.configuration_labels[
            self.page_request.configuration_id
        ]
        if self.page_request.resent:
            label = f"{label} (resent)"
        if state == "confirmed":
            self.set_control_status(f"Control: page configuration {label} echoed")
        else:
            self.set_control_status(
                f"Control error: page configuration {label} not echoed"
            )

    def page_metric(self, key: str, now: float | None = None):
        model = self.model
        if key == "page_configuration":
            return model.page_configuration_label
        if key == "page_group":
            if model.page_configuration_id is None:
                return None
            return model.page_configuration >> 7
        if key == "page_request":
            if self.page_request is None:
                return None
            label = model.configuration_labels[
                self.page_request.configuration_id
            ]
            if self.page_request.resent:
                return f"{label}, resent after restart"
            return label
        if key == "page_resend":
            if not self.settings.page_resend:
                return "off"
            if self.page_memory is None:
                return "on"
            return f"on: {model.configuration_labels[self.page_memory]}"
        if key == "page_echo":
            current = self.clock.monotonic() if now is None else now
            return self.page_echo(current)
        return model.decoder.unknown_configurations

    def pump(
        self,
        *,
        on_stop_recording: Callable[[], None] | None = None,
        on_open_replay: Callable[[object], None] | None = None,
        on_record_snapshot: Callable[[FrameRecord, float], None] | None = None,
        on_advance_replay: Callable[[float], bool] | None = None,
        on_publish_feed: Callable[[DashboardModel], None] | None = None,
        now: float | None = None,
    ) -> bool:
        current = self.clock.monotonic() if now is None else now
        new_snapshot = False

        def handle_event(event):
            nonlocal new_snapshot
            if isinstance(event, SourceStatus):
                self.set_source_status(event.state, event.detail)
                if event.state == "connected":
                    # Live frames carry source time from the moment the
                    # source opened; the bus silence before the first frame
                    # tells a controller start from a running stream.
                    self.model.clock = FrameClock(current)
                if event.state in {"stopped", "error"}:
                    self.clear_page_identity()
                    if on_stop_recording is not None:
                        on_stop_recording()
            elif isinstance(event, EcuIdentity):
                self.note_ecu_identity(event, now=current)
            elif isinstance(event, ControlStatus):
                sent = event.state == "sent"
                prefix = "Control" if sent else "Control error"
                self.set_control_status(f"{prefix}: {event.detail}")
                (self.log.info if sent else self.log.error)(
                    "control %s: %s",
                    event.command,
                    event.detail,
                )
                if sent and event.command in {"start", "stop"}:
                    self.set_stream_command(
                        "stop" if event.command == "start" else "start"
                    )
                self.note_page_frame(event.command, sent)
            elif isinstance(event, ReplayLoaded):
                if on_open_replay is not None:
                    on_open_replay(event.timeline)
            elif isinstance(event, FrameRecord):
                snapshot = self.model.process_frame(event)
                if (
                    self.page_identity_valid is not None
                    and not self.current_page_profile(now=current)
                ):
                    self.clear_page_identity()
                if snapshot is not None:
                    new_snapshot = True
                    self.note_page_restart(snapshot, now=current)
                    self.note_page_snapshot()
                    if on_record_snapshot is not None:
                        on_record_snapshot(event, current)

        self.inbox.drain(handle_event)
        if on_advance_replay is not None:
            new_snapshot = on_advance_replay(current) or new_snapshot
        if new_snapshot and on_publish_feed is not None:
            on_publish_feed(self.model)
        return new_snapshot
