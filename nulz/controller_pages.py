"""CAN control frames, ECU calibration verification, and dynamic page state machine mixin."""

from __future__ import annotations

from dataclasses import replace
import threading
from typing import Callable

from tools.can_dashboard.controller_types import (
    PAGE_ECHO_TIMEOUT,
    PAGE_FINAL_COMMANDS,
    PAGE_FRAME_SPACING,
    PagePhase,
    PageTx,
    identified_rom,
)
from tools.can_dashboard.model import SnapshotRecord
from tools.can_dashboard.sources import (
    CALIBRATION_REQUEST,
    CALIBRATION_REQUEST_ID,
    IDENTIFY_ECU,
    ControlMailbox,
    ControlRequest,
    EcuIdentity,
)
from tools.logs import can_telemetry_schema


class _ControllerPageControlMixin:
    """Stream control, ECU ROM verification, and dynamic page configuration methods."""

    def control_ready(self) -> bool:
        """Report whether an active PCAN connection or the demo source takes control frames."""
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

    def _submit_control_batch(
        self,
        batch: tuple[ControlRequest, ...],
        *,
        before_publish: Callable[[], None] | None = None,
    ) -> str:
        requests = self.control_requests
        if requests is None:
            return "closed"
        if isinstance(requests, ControlMailbox):
            return requests.try_submit_batch(batch, before_publish=before_publish)
        free = requests.maxsize - requests.qsize()
        if free < len(batch):
            return "full"
        if before_publish is not None:
            before_publish()
        for item in batch:
            requests.put_nowait(item)
        return "accepted"

    def toggle_stream(self) -> bool:
        return self.send_stream_command(self.stream_command)

    def toggle_autostart(self) -> bool:
        enabled = self.model.telemetry_autostart_enabled
        unknown = enabled is None
        if unknown:
            enabled = self.autostart_desired
        command = "autostart_off" if enabled else "autostart_on"
        queued = self.send_stream_command(command)
        if queued and unknown:
            self.autostart_desired = not enabled
        return queued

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
        except ValueError as error:
            self.set_control_status(f"Control error: {error}")
            return False
        req_id = self._allocate_request_id()
        result = self._submit_control_batch(
            (ControlRequest(command, can_id, payload, request_id=req_id),)
        )
        if result == "full":
            self.set_control_status("Control error: command queue is full")
            return False
        if result != "accepted":
            self.set_control_status("Control error: command queue is busy")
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
        timeout = self._page_freshness_timeout()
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
        self.page_lease_id = None
        self.page_rom = None
        self.page_identity_pending = False
        self.page_identity_request_id = None
        self.page_resend_pending = False
        self._publish_source_gate()

    def verify_page_identity(self, now: float | None = None) -> bool:
        if not self.control_ready() or self.page_identity_pending:
            return False
        if self.page_request is not None and self.page_request.active:
            self.set_control_status(
                "Control error: wait for the active page request to finish"
            )
            return False
        if self.page_run is None or not self.current_page_profile(now):
            self.set_control_status(
                "Control error: start the current telemetry profile before verifying ECU ROM"
            )
            return False
        req_id = self._allocate_request_id()
        result = self._submit_control_batch(
            (
                ControlRequest(
                    IDENTIFY_ECU,
                    CALIBRATION_REQUEST_ID,
                    CALIBRATION_REQUEST,
                    identity_run=self.page_run,
                    request_id=req_id,
                ),
            )
        )
        if result == "full":
            self.set_control_status("Control error: command queue is full")
            return False
        if result != "accepted":
            self.set_control_status("Control error: command queue is busy")
            return False
        self.clear_page_identity()
        self.page_identity_pending = True
        self.page_identity_request_id = req_id
        self.set_control_status("Control: reading ECU calibration identity")
        return True

    def note_ecu_identity(
        self,
        identity: EcuIdentity,
        now: float | None = None,
    ) -> None:
        if not self.page_identity_pending or identity.run != self.page_run:
            return
        if (
            identity.request_id is not None
            and self.page_identity_request_id is not None
            and identity.request_id != self.page_identity_request_id
        ):
            return
        self.page_identity_pending = False
        self.page_identity_request_id = None
        resend, self.page_resend_pending = self.page_resend_pending, False
        if not self.current_page_profile(now):
            self.set_control_status(
                "Control error: current telemetry identity was lost"
            )
            return
        rom = identified_rom(self.configuration_frames, identity.calibration_ids)
        if rom is None:
            detail = ", ".join(identity.calibration_ids)
            if detail:
                status_text = f"Control error: no page configurations match ECU calibration {detail}"
            elif identity.reason:
                status_text = f"Control error: ECU calibration identity unavailable ({identity.reason})"
            else:
                status_text = "Control error: ECU calibration identity unavailable"
            self.set_control_status(status_text)
            return
        self.page_rom = rom
        self.page_identity_valid = threading.Event()
        self.page_identity_valid.set()
        self._next_lease_id += 1
        self.page_lease_id = self._next_lease_id
        self._publish_source_gate()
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
        """Queue the frames that install one configuration of the dynamic page."""
        if not self.control_ready():
            return False
        if self.page_request is not None and self.page_request.active:
            self.set_control_status(
                "Control error: a page configuration request is already in progress"
            )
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
        req_id = self._allocate_request_id()
        lease_id = None if self.demo_source else self.page_lease_id
        batch = tuple(
            ControlRequest(
                command,
                can_id,
                payload,
                PAGE_FRAME_SPACING,
                identity_run=self.page_run,
                identity_valid=self.page_identity_valid,
                request_id=req_id,
                frame_index=index,
                lease_id=lease_id,
                final=(index == len(frames) - 1),
            )
            for index, (command, payload) in enumerate(frames)
        )
        result = self._submit_control_batch(
            batch,
            before_publish=lambda: self._publish_source_gate(page_tx_id=req_id),
        )
        if result == "full":
            self.set_control_status("Control error: command queue is full")
            return False
        if result != "accepted":
            self.set_control_status("Control error: command queue is busy")
            return False
        if configuration_id == 0:
            self.page_memory = None
            self.page_memory_rom = None
        current = self.clock.monotonic() if now is None else now
        self.page_request = PageTx(
            request_id=req_id,
            generation=self.generation,
            producer_run=self.page_run,
            lease_id=lease_id,
            configuration_id=configuration_id,
            resent=resent,
            admitted_at=current,
            dispatch_by=current + len(frames) * PAGE_FRAME_SPACING + PAGE_ECHO_TIMEOUT,
            phase="queued",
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

    def evaluate_page_timeouts(self, watermark: float) -> None:
        request = self.page_request
        if request is None or not request.active:
            return
        if request.phase == "queued" and watermark > request.dispatch_by:
            self.page_request = replace(request, phase="not_echoed")
            self._publish_source_gate()
        elif (
            request.phase == "wait_echo"
            and request.echo_by is not None
            and watermark > request.echo_by
        ):
            self.page_request = replace(request, phase="not_echoed")
            self._publish_source_gate()

    def page_echo(self, now: float) -> str | None:
        request = self.page_request
        if request is None:
            return None
        if request.phase == "confirmed":
            return "confirmed"
        if request.phase in {"not_echoed", "failed", "cancelled"}:
            return "not echoed"
        reference = now if self._last_watermark is None else self._last_watermark
        return "not echoed" if reference > request.deadline else "waiting"

    def note_page_frame(
        self,
        command: str,
        sent: bool,
        *,
        request_id: int | None = None,
        sequence: int | None = None,
        sent_at: float | None = None,
        accepted_at: float | None = None,
        state: str | None = None,
    ) -> None:
        request = self.page_request
        if request is None or not request.active:
            return
        if request_id is not None and request_id != request.request_id:
            return
        if request_id is None and command not in PAGE_FINAL_COMMANDS and not command.startswith("page-"):
            return
        if not sent:
            next_phase: PagePhase = "cancelled" if state == "cancelled" else "failed"
            self.page_request = replace(request, phase=next_phase)
            self._publish_source_gate()
            return
        if command not in PAGE_FINAL_COMMANDS:
            return
        anchor = (
            sent_at
            if sent_at is not None
            else (accepted_at if accepted_at is not None else self.clock.monotonic())
        )
        self.page_request = replace(
            request,
            phase="wait_echo",
            committed_sequence=sequence,
            echo_by=anchor + PAGE_ECHO_TIMEOUT,
        )

    def note_page_snapshot(
        self,
        snapshot=None,
        *,
        sequence: int | None = None,
        accepted_at: float | None = None,
    ) -> None:
        request = self.page_request
        if request is None or request.phase != "wait_echo":
            return
        if (
            sequence is not None
            and request.committed_sequence is not None
            and sequence <= request.committed_sequence
        ):
            return
        if (
            accepted_at is not None
            and request.echo_by is not None
            and accepted_at > request.echo_by
        ):
            return
        if snapshot is not None:
            if not getattr(snapshot, "schema_verified", False):
                return
            if request.producer_run is not None and snapshot.run != request.producer_run:
                return
            selector = snapshot.fields.get(self.model.configuration_field)
            if selector is None or (selector & 0x7F) != request.configuration_id:
                return
        elif self.model.page_configuration_id != request.configuration_id:
            return
        self.page_request = replace(request, phase="confirmed")
        if request.configuration_id:
            self.page_memory = request.configuration_id
            self.page_memory_rom = self.page_rom
        self._publish_source_gate()

    def note_page_restart(
        self,
        snapshot: SnapshotRecord,
        now: float | None = None,
    ) -> None:
        run, self.page_run = self.page_run, snapshot.run
        if run is not None and snapshot.run != run:
            self.page_request = None
            self.clear_page_identity()
            self.page_restart = True
        else:
            self._publish_source_gate()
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
