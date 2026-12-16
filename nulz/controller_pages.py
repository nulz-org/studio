"""CAN v3 unified control frames and Dynamic Watch transaction mixin."""

from __future__ import annotations

from dataclasses import replace
from typing import Callable, Sequence

from tools.can_dashboard.controller_types import (
    WATCH_ECHO_TIMEOUT,
    WATCH_FINAL_COMMANDS,
    WATCH_FRAME_SPACING,
    WatchPhase,
    WatchTx,
)
from tools.can_dashboard.model import BASE_TICK_SECONDS, CMD_ERROR_LABELS
from tools.can_dashboard.sources import ControlMailbox, ControlRequest
from tools.logs import can_telemetry, can_telemetry_schema
from tools.logs.can_telemetry import WatchSession
from tools.logs.can_telemetry_schema import WatchSlotSpec


def _catalog_entry_to_slot(entry: dict) -> WatchSlotSpec:
    address = entry["address"]
    if isinstance(address, str):
        address = int(address, 0)
    return WatchSlotSpec(
        name=str(entry["name"]),
        address=int(address),
        width=int(entry["width"]),
        signed=bool(entry.get("signed", False)),
        scale=str(entry.get("scale", "raw count")),
        label=str(entry.get("label") or entry["name"]),
        unit=str(entry.get("unit", "")),
        digits=int(entry.get("digits", 0)),
        group=str(entry.get("group", "Watch")),
        description=str(entry.get("description", "")),
    )


class _ControllerPageControlMixin:
    """Unified v3 stream control (0x6FF) and on-the-fly Dynamic Watch manager."""

    def control_ready(self) -> bool:
        """Report whether an active PCAN connection or the demo source accepts control frames."""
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
        if not self.control_ready() or getattr(self.model, "decoder", None) is None:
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

    def _allocate_watch_generation(self) -> int:
        current = int(getattr(self, "_watch_generation_counter", 0))
        active = self.model.watch_active_generation or 0
        nxt = (current % can_telemetry_schema.WATCH_MAX_GENERATION) + 1
        if nxt == active:
            nxt = (nxt % can_telemetry_schema.WATCH_MAX_GENERATION) + 1
        self._watch_generation_counter = nxt
        return nxt

    def _apply_watch_session(self, session: WatchSession | None) -> None:
        self.model.set_watch_session(session)
        self.sync_workspace_runtime()
        if self.schema is not None:
            from tools.can_dashboard.recording import build_bindings

            self._mlg_bindings = build_bindings(
                self.schema,
                watch_session=session,
            )

    def watch_catalog_parameters(self) -> tuple[dict, ...]:
        doc = getattr(self, "watch_catalog", None)
        if not isinstance(doc, dict):
            return ()
        return tuple(doc.get("parameters", ()))

    def watch_catalog_presets(self) -> tuple[dict, ...]:
        doc = getattr(self, "watch_catalog", None)
        if not isinstance(doc, dict):
            return ()
        return tuple(doc.get("presets", ()))

    def resolve_watch_preset(self, preset_id: str) -> tuple[tuple[WatchSlotSpec, ...], int]:
        """Resolve one preset ID from ``watch_catalog`` to ``(slots, default_divider)``."""
        doc = getattr(self, "watch_catalog", None)
        if not isinstance(doc, dict):
            raise ValueError("Dynamic Watch catalog is not loaded")
        presets = doc.get("presets", ())
        preset = next(
            (row for row in presets if row.get("id") == preset_id or row.get("name") == preset_id),
            None,
        )
        if preset is None:
            raise ValueError(f"unknown Dynamic Watch preset {preset_id!r}")
        params_by_name = {
            row["name"]: row
            for row in doc.get("parameters", ())
            if isinstance(row, dict) and "name" in row
        }
        slots: list[WatchSlotSpec] = []
        missing: list[str] = []
        for name in preset.get("slots", ()):
            entry = params_by_name.get(name)
            if entry is None:
                missing.append(str(name))
            else:
                slots.append(_catalog_entry_to_slot(entry))
        if missing:
            raise ValueError(
                f"preset {preset_id!r} references unknown watch parameters: {', '.join(missing)}"
            )
        divider = int(preset.get("divider", 1))
        return tuple(slots), divider

    def send_watch_preset(
        self,
        preset_id: str,
        *,
        divider: int | None = None,
        now: float | None = None,
    ) -> bool:
        try:
            slots, default_divider = self.resolve_watch_preset(preset_id)
        except ValueError as error:
            self.set_control_status(f"Control error: {error}")
            return False
        effective_divider = default_divider if divider is None else int(divider)
        return self.send_watch_slots(slots, divider=effective_divider, now=now)

    def send_watch_slots(
        self,
        slots: Sequence[WatchSlotSpec],
        *,
        divider: int = 1,
        now: float | None = None,
    ) -> bool:
        """Pack, install, and commit a Dynamic Watch layout on the fly via 0x6FF."""
        if not self.control_ready() or getattr(self.model, "decoder", None) is None:
            return False
        if self.watch_request is not None and self.watch_request.active:
            self.set_control_status(
                "Control error: a Dynamic Watch update is already in progress"
            )
            return False
        try:
            groups = can_telemetry_schema.pack_watch_slots(slots)
            watch_gen = self._allocate_watch_generation()
            can_id, frames = can_telemetry_schema.watch_commands(
                self.model.can_id,
                watch_gen,
                groups,
                divider=divider,
            )
        except ValueError as error:
            self.set_control_status(f"Control error: {error}")
            return False
        req_id = self._allocate_request_id()
        batch = tuple(
            ControlRequest(
                command,
                can_id,
                payload,
                WATCH_FRAME_SPACING,
                request_id=req_id,
                frame_index=index,
                final=(index == len(frames) - 1),
            )
            for index, (command, payload) in enumerate(frames)
        )
        result = self._submit_control_batch(batch)
        if result == "full":
            self.set_control_status("Control error: command queue is full")
            return False
        if result != "accepted":
            self.set_control_status("Control error: command queue is busy")
            return False
        session = WatchSession(
            generation=watch_gen,
            divider=divider,
            groups=groups,
        )
        self._apply_watch_session(session)
        current = self.clock.monotonic() if now is None else now
        self.watch_request = WatchTx(
            request_id=req_id,
            generation=self.generation,
            watch_generation=watch_gen,
            watch_session=session,
            admitted_at=current,
            dispatch_by=current + len(frames) * WATCH_FRAME_SPACING + WATCH_ECHO_TIMEOUT,
            phase="queued",
        )
        self.watch_echo_reported = None
        slot_count = sum(len(g) for g in groups)
        self.set_control_status(
            f"Control: Dynamic Watch gen {watch_gen} queued "
            f"({slot_count} slot{'s' if slot_count != 1 else ''}, "
            f"{len(groups)} group{'s' if len(groups) != 1 else ''})"
        )
        return True

    def clear_watch(self, *, now: float | None = None) -> bool:
        """Stop the active Dynamic Watch stream on the ECU via WATCH_CLEAR (0x6FF)."""
        if not self.control_ready() or getattr(self.model, "decoder", None) is None:
            return False
        if self.watch_request is not None and self.watch_request.active:
            self.set_control_status(
                "Control error: a Dynamic Watch update is already in progress"
            )
            return False
        try:
            can_id, payload = can_telemetry_schema.control_frame(
                self.model.decoder.schema,
                self.model.can_id,
                "watch_clear",
            )
        except ValueError as error:
            self.set_control_status(f"Control error: {error}")
            return False
        req_id = self._allocate_request_id()
        result = self._submit_control_batch(
            (
                ControlRequest(
                    "watch_clear",
                    can_id,
                    payload,
                    WATCH_FRAME_SPACING,
                    request_id=req_id,
                    frame_index=0,
                    final=True,
                ),
            )
        )
        if result == "full":
            self.set_control_status("Control error: command queue is full")
            return False
        if result != "accepted":
            self.set_control_status("Control error: command queue is busy")
            return False
        self._apply_watch_session(None)
        current = self.clock.monotonic() if now is None else now
        self.watch_request = WatchTx(
            request_id=req_id,
            generation=self.generation,
            watch_generation=0,
            watch_session=None,
            admitted_at=current,
            dispatch_by=current + WATCH_FRAME_SPACING + WATCH_ECHO_TIMEOUT,
            phase="queued",
        )
        self.watch_echo_reported = None
        self.set_control_status("Control: WATCH_CLEAR queued")
        return True

    def evaluate_watch_timeouts(self, watermark: float) -> None:
        request = self.watch_request
        if request is None or not request.active:
            return
        if request.phase == "queued" and watermark > request.dispatch_by:
            self.watch_request = replace(request, phase="not_echoed")
        elif (
            request.phase == "wait_echo"
            and request.echo_by is not None
            and watermark > request.echo_by
        ):
            self.watch_request = replace(request, phase="not_echoed")

    def watch_echo(self, now: float) -> str | None:
        request = self.watch_request
        if request is None:
            return None
        if request.phase == "confirmed":
            return "confirmed"
        if request.phase == "rejected":
            code = request.error_code
            label = CMD_ERROR_LABELS.get(code, f"err {code}") if code is not None else "rejected"
            return f"rejected ({label})"
        if request.phase in {"not_echoed", "failed", "cancelled"}:
            return "not echoed"
        reference = now if self._last_watermark is None else self._last_watermark
        return "not echoed" if reference > request.deadline else "waiting"

    def note_watch_frame(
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
        request = self.watch_request
        if request is None or not request.active:
            return
        if request_id is not None and request_id != request.request_id:
            return
        if request_id is None and command not in WATCH_FINAL_COMMANDS and not command.startswith("watch_"):
            return
        if not sent:
            next_phase: WatchPhase = "cancelled" if state == "cancelled" else "failed"
            self.watch_request = replace(request, phase=next_phase)
            return
        if command not in WATCH_FINAL_COMMANDS:
            return
        anchor = (
            sent_at
            if sent_at is not None
            else (accepted_at if accepted_at is not None else self.clock.monotonic())
        )
        self.watch_request = replace(
            request,
            phase="wait_echo",
            committed_sequence=sequence,
            echo_by=anchor + WATCH_ECHO_TIMEOUT,
        )

    def note_watch_snapshot(
        self,
        snapshot=None,
        *,
        sequence: int | None = None,
        accepted_at: float | None = None,
    ) -> None:
        request = self.watch_request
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
        if not self.model.schema_verified:
            return
        active_gen = self.model.watch_active_generation
        if active_gen is None:
            return
        if active_gen == request.watch_generation:
            self.watch_request = replace(request, phase="confirmed")
            return
        err = self.model.cmd_last_error
        if err is not None and err != 0:
            self.watch_request = replace(request, phase="rejected", error_code=err)

    def report_watch_echo(self, now: float) -> None:
        state = self.watch_echo(now)
        if state in (None, "waiting") or state == self.watch_echo_reported:
            return
        self.watch_echo_reported = state
        req = self.watch_request
        if req is None:
            return
        label = (
            "OFF"
            if req.watch_generation == 0
            else f"gen {req.watch_generation}"
        )
        if state == "confirmed":
            self.set_control_status(f"Control: Dynamic Watch {label} active")
        else:
            self.set_control_status(f"Control error: Dynamic Watch {label} {state}")

    def watch_metric(self, key: str, now: float | None = None):
        model = self.model
        session = model.watch_session
        if key == "watch_status":
            gen = model.watch_active_generation
            if gen is None:
                return None
            if gen == 0:
                return "OFF"
            return f"gen {gen} ({model.watch_active_groups} grp)"
        if key == "watch_echo":
            current = self.clock.monotonic() if now is None else now
            return self.watch_echo(current)
        if key == "watch_slots":
            if session is None:
                return 0
            return sum(len(group) for group in session.groups)
        if key == "watch_rate":
            if session is None or not session.groups:
                return 0.0
            base_hz = 1.0 / (BASE_TICK_SECONDS * max(1, session.divider))
            return base_hz / len(session.groups)
        return model.decoder.unknown_watch_frames
