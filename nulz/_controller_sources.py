"""Live CAN source lifecycle, RX/lifecycle listeners, and raw CAN TX helpers."""

from __future__ import annotations

import contextlib
import functools
import queue
import threading
import time
import weakref
from typing import TYPE_CHECKING

from nulz import _source_analytics as source_analytics
from nulz._controller_host import _ControllerHost
from nulz.controller_types import CONTROL_QUEUE_SIZE
from nulz.model import FrameRecord
from nulz.sources import (
    ControlMailbox,
    ControlRequest,
    GateHolder,
    PcanConfiguration,
    SourceGate,
    SourceStatus,
    TrySubmit,
    run_pcan,
    run_transport,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence

    from nulz.inbox import NoticeKind, ProducerPort
    from nulz.model import PendingCanSnapshot, SnapshotRecord
    from nulz.transport import TransportConfig


_EXTERNAL_BUS_HOOKS_LOCK = threading.Lock()
_EXTERNAL_BUS_HOOKS_BY_CTRL: weakref.WeakKeyDictionary[
    object,
    dict[
        object,
        tuple[
            Callable[[str, str], str | None],
            Callable[[], Sequence[str]],
            Callable[[float], bool],
        ],
    ],
] = weakref.WeakKeyDictionary()


class _SourceCapture:
    """Capture callback bridging hardware CAN RX/TX to bus recording, raw monitor, and listeners."""

    accepts_stamp = True

    def __init__(self, controller: _ControllerHost, generation: int) -> None:
        self._controller = controller
        self._generation = generation
        self.bus_recording = controller.bus_recording
        self.raw_bus_monitor = controller.raw_bus_monitor

    def __call__(self, frame: FrameRecord, *, stamp: bool = True) -> FrameRecord:
        if self._generation != self._controller.generation:
            return frame
        if stamp or self.raw_bus_monitor.wants_all_frames:
            self.raw_bus_monitor.record_frame(frame, direction="rx")
        stamped = self.bus_recording.capture(frame, stamp=stamp)
        self._controller._dispatch_can_rx(stamped, from_capture=True)  # noqa: SLF001
        return stamped

    def record_tx(self, request: ControlRequest, sent_at: float) -> None:
        if self._generation != self._controller.generation:
            return
        payload = request.payload if type(request.payload) is bytes else bytes(request.payload)
        is_ext = bool(request.is_extended_id)
        is_rtr = bool(request.is_remote_frame)
        self.raw_bus_monitor.record_raw(
            arbitration_id=request.can_id,
            data=payload,
            timestamp=sent_at,
            received_monotonic=sent_at,
            is_extended_id=is_ext,
            is_remote_frame=is_rtr,
            direction="tx",
        )
        if self.bus_recording.clock is not None:
            self.bus_recording.capture(
                FrameRecord(
                    arbitration_id=request.can_id,
                    data=payload,
                    timestamp=None,
                    received_monotonic=sent_at,
                    is_extended_id=is_ext,
                    is_remote_frame=is_rtr,
                    dlc=len(payload),
                    is_tx=True,
                ),
                stamp=False,
            )


class _ControllerSourcesMixin(_ControllerHost):
    """Live CAN transport startup, raw CAN TX, RX subscriptions, and bus lifecycle."""

    def _allocate_request_id(self) -> int:
        with self._request_id_lock:
            self._next_request_id += 1
            return self._next_request_id

    def _publish_source_gate(self, *, stop_requested: bool = False) -> None:
        self.source_gate.update(
            SourceGate(generation=self.generation, stop_requested=stop_requested)
        )

    def _submit_control_batch(
        self,
        batch: tuple[ControlRequest, ...],
        *,
        before_publish: Callable[[], None] | None = None,
    ) -> TrySubmit:
        requests = self.control_requests
        if requests is None:
            return "closed"
        if isinstance(requests, ControlMailbox):
            return requests.try_submit_batch(batch, before_publish=before_publish)
        try:
            if before_publish is not None:
                before_publish()
            for item in batch:
                requests.put_nowait(item)
        except queue.Full:
            return "full"
        else:
            return "accepted"

    def source_capture(self) -> _SourceCapture:
        return _SourceCapture(self, self.generation)

    def start_manual_live_source(
        self,
        *,
        demo: bool = True,
        source_name: str = "Universal Demo",
        detail: str = "manual live source",
    ) -> ProducerPort:
        """Activate a threadless synchronous live source fed via the returned ProducerPort."""
        self.stop_source()
        self.new_model()
        self.demo_source = bool(demo)
        self.active_demo_source_name = source_name if demo else ""
        self._manual_source_active = True
        port = self.allocate_source_port()
        port(SourceStatus("connected", detail, at=self.clock.monotonic()))
        return port

    def _retire_previous_worker(
        self,
        prev_worker: threading.Thread | None,
        *,
        was_demo: bool,
    ) -> None:
        if (
            prev_worker is not None
            and getattr(prev_worker, "is_alive", lambda: False)()
            and getattr(prev_worker, "name", "") != "replay-loader"
            and not was_demo
        ):
            self._retiring_workers = [
                w for w in self._retiring_workers if getattr(w, "is_alive", lambda: False)()
            ]
            if prev_worker not in self._retiring_workers:
                self._retiring_workers.append(prev_worker)

    def active_retiring_live_workers(self) -> tuple[threading.Thread, ...]:
        """Return previously stopped live transport workers whose threads have not exited yet."""
        alive = [w for w in self._retiring_workers if getattr(w, "is_alive", lambda: False)()]
        self._retiring_workers = alive
        return tuple(alive)

    def add_source_stop_listener(self, callback: Callable[[], None]) -> None:
        if callback not in self._source_stop_callbacks:
            self._source_stop_callbacks.append(callback)

    def remove_source_stop_listener(self, callback: Callable[[], None]) -> None:
        with contextlib.suppress(ValueError):
            self._source_stop_callbacks.remove(callback)

    def _external_bus_hooks_map(
        self,
    ) -> dict[
        object,
        tuple[
            Callable[[str, str], str | None],
            Callable[[], Sequence[str]],
            Callable[[float], bool],
        ],
    ]:
        hooks = _EXTERNAL_BUS_HOOKS_BY_CTRL.get(self)
        if hooks is None:
            hooks = {}
            _EXTERNAL_BUS_HOOKS_BY_CTRL[self] = hooks
        return hooks

    def register_external_bus_hooks(
        self,
        owner_key: object,
        *,
        conflict_reason: Callable[[str, str], str | None],
        active_labels: Callable[[], Sequence[str]],
        close_and_wait: Callable[[float], bool],
    ) -> None:
        """Register lightweight non-CAN raw bus lifecycle hooks without importing ``nulz.mcp``."""
        with _EXTERNAL_BUS_HOOKS_LOCK:
            self._external_bus_hooks_map()[owner_key] = (
                conflict_reason,
                active_labels,
                close_and_wait,
            )

    def unregister_external_bus_hooks(self, owner_key: object) -> None:
        with _EXTERNAL_BUS_HOOKS_LOCK:
            hooks = _EXTERNAL_BUS_HOOKS_BY_CTRL.get(self)
            if hooks is not None:
                hooks.pop(owner_key, None)

    def external_bus_conflict_reason(self, provider_id: str, channel: str) -> str | None:
        with _EXTERNAL_BUS_HOOKS_LOCK:
            hooks = _EXTERNAL_BUS_HOOKS_BY_CTRL.get(self)
            entries = tuple(hooks.values()) if hooks is not None else ()
        for conflict_fn, _labels_fn, _close_fn in entries:
            with contextlib.suppress(Exception):
                reason = conflict_fn(provider_id, channel)
                if reason is not None and reason:
                    return reason
        return None

    def active_external_bus_labels(self) -> list[str]:
        with _EXTERNAL_BUS_HOOKS_LOCK:
            hooks = _EXTERNAL_BUS_HOOKS_BY_CTRL.get(self)
            entries = tuple(hooks.values()) if hooks is not None else ()
        labels: list[str] = []
        for _conflict_fn, labels_fn, _close_fn in entries:
            with contextlib.suppress(Exception):
                labels.extend(str(lbl) for lbl in labels_fn() if lbl)
        return labels

    def close_external_bus_sessions(self, *, wait_timeout_s: float = 0.0) -> bool:
        """Close non-CAN raw bus sessions; optionally wait up to ``wait_timeout_s`` for I/O."""
        with _EXTERNAL_BUS_HOOKS_LOCK:
            hooks = _EXTERNAL_BUS_HOOKS_BY_CTRL.get(self)
            entries = tuple(hooks.values()) if hooks is not None else ()
        all_drained = True
        deadline = time.monotonic() + max(0.0, float(wait_timeout_s))
        for _conflict_fn, _labels_fn, close_fn in entries:
            rem = max(0.0, deadline - time.monotonic()) if wait_timeout_s > 0.0 else 0.0
            try:
                if not close_fn(rem):
                    all_drained = False
            except Exception:
                self.log.debug("external bus close hook failed", exc_info=True)
        return all_drained

    def _check_external_bus_conflict_for_start(
        self,
        provider_id: str,
        channel: str,
        *,
        notice_kind: NoticeKind,
    ) -> bool:
        conflict = self.external_bus_conflict_reason(provider_id, channel)
        if conflict is None:
            return True
        if self.source_is_active():
            self._emit_notice(kind=notice_kind, severity="error", detail=conflict)
        else:
            self.set_source_status("error", conflict)
        return False

    def add_can_rx_listener(
        self,
        arb_id: int | None,
        cb: Callable[[int, bytes], None],
        *,
        live_only: bool = False,
    ) -> None:
        """Subscribe to incoming CAN frames matching ``arb_id`` (or all frames when ``None``).

        When ``live_only`` is True, frames produced by Demo or Replay sources are ignored.
        """
        target_id = None if arb_id is None else int(arb_id)
        eff_live_only = bool(live_only)
        with self._can_rx_lock:
            for idx, (existing_id, existing_cb, _existing_live) in enumerate(
                self._can_rx_listeners
            ):
                if existing_id == target_id and existing_cb == cb:
                    self._can_rx_listeners[idx] = (target_id, cb, eff_live_only)
                    return
            self._can_rx_listeners.append((target_id, cb, eff_live_only))

    def remove_can_rx_listener(self, cb: Callable[[int, bytes], None]) -> None:
        """Unsubscribe a previously registered CAN RX callback."""
        with self._can_rx_lock:
            self._can_rx_listeners = [entry for entry in self._can_rx_listeners if entry[1] != cb]

    def add_pump_can_rx_listener(
        self,
        arb_id: int | None,
        cb: Callable[[int, bytes], None],
        *,
        live_only: bool = True,
    ) -> None:
        """Subscribe to CAN frames delivered strictly on the pump (GUI) thread."""
        target_id = None if arb_id is None else int(arb_id)
        eff_live_only = bool(live_only)
        with self._can_rx_lock:
            for idx, (existing_id, existing_cb, _existing_live) in enumerate(
                self._pump_can_rx_listeners
            ):
                if existing_id == target_id and existing_cb == cb:
                    self._pump_can_rx_listeners[idx] = (target_id, cb, eff_live_only)
                    return
            self._pump_can_rx_listeners.append((target_id, cb, eff_live_only))

    def remove_pump_can_rx_listener(self, cb: Callable[[int, bytes], None]) -> None:
        """Unsubscribe a previously registered pump-thread CAN RX callback."""
        with self._can_rx_lock:
            self._pump_can_rx_listeners = [
                entry for entry in self._pump_can_rx_listeners if entry[1] != cb
            ]

    def _dispatch_pump_can_rx(self, frame: FrameRecord) -> None:
        if frame.is_remote_frame or frame.is_error_frame or not self._pump_can_rx_listeners:
            return
        arb_id = frame.arbitration_id
        is_live_bus = not self.demo_source and self.player is None
        with self._can_rx_lock:
            matching = tuple(
                cb
                for target_id, cb, live_only in self._pump_can_rx_listeners
                if (target_id is None or target_id == arb_id) and (is_live_bus or not live_only)
            )
        if not matching:
            return
        payload = frame.data if type(frame.data) is bytes else bytes(frame.data)
        for cb in matching:
            try:
                cb(arb_id, payload)
            except Exception:
                self.log.exception("Pump CAN RX listener failed for 0x%X", arb_id)

    def _dispatch_can_rx(self, frame: FrameRecord, *, from_capture: bool) -> None:
        if frame.is_remote_frame or frame.is_error_frame:
            return
        if not self._can_rx_listeners:
            if not from_capture and self._can_rx_capture_seen:
                with self._can_rx_lock:
                    if self._can_rx_capture_seen.get(id(frame)) is frame:
                        del self._can_rx_capture_seen[id(frame)]
            return
        arb_id = frame.arbitration_id
        is_live_bus = not self.demo_source and self.player is None
        with self._can_rx_lock:
            if not from_capture and self._can_rx_capture_seen.get(id(frame)) is frame:
                del self._can_rx_capture_seen[id(frame)]
                return
            matching = tuple(
                cb
                for target_id, cb, live_only in self._can_rx_listeners
                if (target_id is None or target_id == arb_id) and (is_live_bus or not live_only)
            )
            if not matching:
                return
            if from_capture:
                self._can_rx_capture_seen[id(frame)] = frame
        payload = frame.data if type(frame.data) is bytes else bytes(frame.data)
        for cb in matching:
            try:
                cb(arb_id, payload)
            except Exception:
                self.log.exception("CAN RX listener failed for 0x%X", arb_id)

    @staticmethod
    def _validate_can_tx_id(arb_id: int, *, is_extended_id: bool) -> int:
        if isinstance(arb_id, bool) or not isinstance(arb_id, int):
            raise TypeError(f"arb_id must be an int, got {type(arb_id).__name__}")
        max_id = 0x1FFFFFFF if is_extended_id else 0x7FF
        if not (0 <= arb_id <= max_id):
            raise ValueError(f"CAN arbitration ID 0x{arb_id:X} out of range 0..0x{max_id:X}")
        return int(arb_id)

    def _can_tx_ready(self) -> bool:
        if self.bus_exclusive_active or self.player is not None or self.demo_source:
            return False
        if self.control_requests is None or not self.control_active:
            return False
        return not (self.worker is not None and not self.worker.is_alive())

    def send_can_frame(
        self,
        arb_id: int,
        payload: bytes,
        *,
        command: str = "live_tuning",
        spacing_s: float = 0.0,
        is_extended_id: bool = False,
    ) -> bool:
        """Submit a single 1..8 byte CAN frame onto an active ACK connection."""
        raw = bytes(payload)
        if not (1 <= len(raw) <= 8):
            raise ValueError(f"CAN frame payload must be 1..8 bytes, got {len(raw)}")
        can_id = self._validate_can_tx_id(arb_id, is_extended_id=is_extended_id)
        if not self._can_tx_ready():
            return False
        req_id = self._allocate_request_id()
        req = ControlRequest(
            command=str(command or "live_tuning"),
            can_id=can_id,
            payload=raw,
            spacing=max(0.0, float(spacing_s)),
            request_id=req_id,
            frame_index=0,
            final=True,
            is_extended_id=bool(is_extended_id),
        )
        for attempt in range(5):
            result = self._submit_control_batch((req,))
            if result == "accepted":
                return True
            if result != "busy" or attempt == 4:
                return False
            time.sleep(0.001)
        return False

    def send_can_batch(
        self,
        arb_id: int,
        payloads: Sequence[bytes],
        *,
        spacing_s: float = 0.0,
        command: str = "dynamic_watch",
        is_extended_id: bool = False,
    ) -> bool:
        """Atomically enqueue a paced sequence of 1..8 byte CAN frames on an active ACK bus."""
        can_id = self._validate_can_tx_id(arb_id, is_extended_id=is_extended_id)
        frames = tuple(bytes(p) for p in payloads)
        if not frames:
            return False
        if len(frames) > CONTROL_QUEUE_SIZE:
            raise ValueError(
                f"CAN batch size {len(frames)} exceeds mailbox capacity {CONTROL_QUEUE_SIZE}"
            )
        for idx, raw in enumerate(frames):
            if not (1 <= len(raw) <= 8):
                raise ValueError(
                    f"CAN batch frame {idx} payload must be 1..8 bytes, got {len(raw)}"
                )
        if not self._can_tx_ready():
            return False
        eff_spacing = max(0.0, float(spacing_s))
        cmd = str(command or "dynamic_watch")
        req_id = self._allocate_request_id()
        last_idx = len(frames) - 1
        batch = tuple(
            ControlRequest(
                command=cmd,
                can_id=can_id,
                payload=raw,
                spacing=eff_spacing,
                request_id=req_id,
                frame_index=idx,
                final=(idx == last_idx),
                is_extended_id=bool(is_extended_id),
            )
            for idx, raw in enumerate(frames)
        )
        for attempt in range(5):
            result = self._submit_control_batch(batch)
            if result == "accepted":
                return True
            if result != "busy" or attempt == 4:
                return False
            time.sleep(0.001)
        return False

    def add_bus_lifecycle_listener(self, cb: Callable[[str], None]) -> None:
        """Subscribe to bus lifecycle events ('disconnected', 'ecu_reset', etc.)."""
        with self._bus_lifecycle_lock:
            if cb not in self._bus_lifecycle_listeners:
                self._bus_lifecycle_listeners.append(cb)

    def remove_bus_lifecycle_listener(self, cb: Callable[[str], None]) -> None:
        """Unsubscribe a previously registered bus lifecycle callback."""
        with self._bus_lifecycle_lock, contextlib.suppress(ValueError):
            self._bus_lifecycle_listeners.remove(cb)

    def emit_bus_lifecycle(self, event: str) -> None:
        """Emit a bus lifecycle event to built-in managers and registered listeners."""
        wm = getattr(self, "watch_manager", None)
        if wm is not None:
            try:
                wm.on_bus_lifecycle(event)
            except Exception:
                self.log.exception("watch_manager bus lifecycle failed for %s", event)
        with self._bus_lifecycle_lock:
            listeners = tuple(self._bus_lifecycle_listeners)
        for cb in listeners:
            try:
                cb(event)
            except Exception:
                self.log.exception("bus lifecycle listener failed for %s", event)

    def validate_live_can_transport(
        self,
        provider_id: str = "python-can",
        interface: str = "pcan",
        protocol: str = "",
    ) -> tuple[bool, str, str, str]:
        """Validate that (provider_id, interface, protocol) supports live raw CAN streaming."""
        norm_provider = (provider_id or "python-can").strip().lower() or "python-can"
        try:
            prov = self.transport_registry.get(norm_provider)
        except KeyError:
            return False, f"Unknown transport provider: {provider_id!r}", norm_provider, ""
        live_ifaces = prov.live_can_interfaces()
        default_iface = (
            live_ifaces[0] if live_ifaces else ("pcan" if norm_provider == "python-can" else "can")
        )
        norm_iface = (interface or default_iface).strip().lower() or default_iface
        norm_proto = (protocol or "").strip().lower()
        if norm_provider == "python-can" and norm_iface == "gs_usb":
            from nulz.transport.python_can import LEGACY_GS_USB_MIGRATION_ERROR  # noqa: PLC0415

            return False, LEGACY_GS_USB_MIGRATION_ERROR, norm_provider, norm_iface
        if not prov.capabilities.can_frames or not live_ifaces:
            return (
                False,
                f"Transport provider {norm_provider!r} does not support live CAN streaming",
                norm_provider,
                norm_iface,
            )
        if norm_provider != "python-can" and norm_iface not in live_ifaces:
            allowed = ", ".join(live_ifaces)
            msg = (
                f"Interface {norm_iface!r} on provider {norm_provider!r} does not support "
                f"live CAN streaming (supported: {allowed})"
            )
            return False, msg, norm_provider, norm_iface
        if (
            norm_provider != "python-can"
            and norm_proto not in ("", "can")
            and norm_proto not in live_ifaces
        ):
            allowed = ", ".join(live_ifaces)
            msg = (
                f"Protocol {norm_proto!r} on provider {norm_provider!r} does not support "
                f"live CAN streaming (supported: {allowed})"
            )
            return False, msg, norm_provider, norm_iface
        return True, "", norm_provider, norm_iface

    def start_pcan(  # noqa: PLR0913
        self,
        channel: str,
        *,
        listen_only: bool = False,
        provider_id: str = "python-can",
        interface: str = "pcan",
        bitrate: int | None = None,
        reset_channel: bool | None = None,
        protocol: str = "",
        transport_options: dict[str, object] | None = None,
        capture: object = None,
        on_stop_recording: Callable[[], None] | None = None,
        on_clear_player: Callable[[], None] | None = None,
        on_new_model: Callable[[], None] | None = None,
    ) -> bool:
        if self.bus_exclusive_active:
            err = "Cannot start live CAN stream while an exclusive bus operation is active."
            self._emit_notice(kind="source", severity="warning", detail=err)
            return False
        ok_transport, err_transport, norm_provider, norm_iface = self.validate_live_can_transport(
            provider_id, interface, protocol=protocol
        )
        if not ok_transport:
            if self.source_is_active():
                self.log.error("rejected transport switch: %s", err_transport)
                self._emit_notice(kind="source", severity="error", detail=err_transport)
            else:
                self.set_source_status("error", err_transport)
            return False
        stripped = channel.strip()
        if stripped and not self._check_external_bus_conflict_for_start(
            norm_provider, stripped, notice_kind="source"
        ):
            return False
        self.stop_source(on_stop_recording=on_stop_recording, on_clear_player=on_clear_player)
        if not stripped:
            label = (
                "PCAN"
                if norm_provider == "python-can" and norm_iface == "pcan"
                else f"{norm_provider}/{norm_iface}"
            )
            self.set_source_status("error", f"{label} channel is empty")
            return False
        if bitrate is not None and int(bitrate) > 0:
            self.bitrate = int(bitrate)
        if on_new_model is not None:
            on_new_model()
        else:
            self.new_model()
        eff_reset = self.reset_channel if reset_channel is None else bool(reset_channel)
        config = PcanConfiguration(
            channel=stripped,
            bitrate=self.bitrate,
            listen_only=listen_only,
            reset_channel=eff_reset,
            provider_id=norm_provider,
            interface=norm_iface,
            protocol=(protocol or norm_iface).strip().lower(),
            options=dict(transport_options or {}),
        )
        self.stop_event = threading.Event()
        self.control_requests = ControlMailbox(capacity=CONTROL_QUEUE_SIZE)
        self.control_active = not config.listen_only
        self.transport_provider = norm_provider
        self.transport_interface = norm_iface
        self.transport_options = dict(config.options)
        self.pcan_channel = config.channel
        self.pcan_listen_only = config.listen_only
        self.source_gate = GateHolder(SourceGate(generation=self.generation))
        port = self.allocate_source_port()
        use_legacy_pcan = norm_provider == "python-can" and norm_iface == "pcan"
        target_fn: Callable[..., object] = (
            run_pcan
            if use_legacy_pcan
            else functools.partial(run_transport, registry=self.transport_registry)
        )
        worker_args = (
            config,
            self.stop_event,
            port,
            self.control_requests,
            self.source_capture() if capture is None else capture,
            self.source_gate,
        )
        self.worker = self._spawn_source_worker(
            target=target_fn,
            args=worker_args,
            port=port,
            name="pcan-reader" if use_legacy_pcan else f"{norm_provider}-reader",
        )
        self.set_source_status("connecting", f"opening {stripped}")
        self._source_session = source_analytics.SourceSessionState(
            generation=self.generation,
            kind="can",
            transport=norm_provider,
            protocol=config.protocol,
        )
        source_analytics.track_source_connect_started(
            transport=norm_provider,
            protocol=config.protocol,
            listen_only=bool(config.listen_only),
            external_sensors_count=len(self._external_sensors),
        )
        self.worker.start()
        return True

    def start_transport(
        self,
        config: TransportConfig,
        *,
        capture: object = None,
        on_stop_recording: Callable[[], None] | None = None,
        on_clear_player: Callable[[], None] | None = None,
        on_new_model: Callable[[], None] | None = None,
    ) -> bool:
        """Start any CAN-capable TransportProvider using a session-only TransportConfig."""
        return self.start_pcan(
            config.channel,
            listen_only=config.listen_only,
            provider_id=config.provider_id,
            interface=config.interface,
            bitrate=config.bitrate if int(config.bitrate or 0) > 0 else None,
            reset_channel=config.reset_channel,
            protocol=config.protocol,
            transport_options=config.options,
            capture=capture,
            on_stop_recording=on_stop_recording,
            on_clear_player=on_clear_player,
            on_new_model=on_new_model,
        )

    def _raw_can_tx_block_reason(self) -> str | None:
        if self.player is not None:
            return "CAN transmit is unavailable while replay is active"
        if self.demo_source:
            return "raw CAN transmit requires an active/ACK CAN connection (not demo)"
        if self.control_requests is None or self.worker is None or not self.worker.is_alive():
            return "CAN transmit requires an active CAN connection"
        if not self.control_active:
            return "CAN transmit requires an active/ACK connection (currently listen-only)"
        return None

    def submit_raw_can_frames(
        self,
        frames: list[tuple[int, bytes, bool, bool, float]],
    ) -> tuple[bool, str, int | None]:
        """Queue validated raw CAN TX frames onto an active/ACK CAN connection."""
        if not frames:
            return False, "no frames to transmit", None
        block_reason = self._raw_can_tx_block_reason()
        if block_reason is not None:
            return False, block_reason, None
        req_id = self._allocate_request_id()
        batch = tuple(
            ControlRequest(
                command="raw_tx",
                can_id=int(can_id),
                payload=bytes(payload),
                spacing=max(0.0, float(spacing)),
                request_id=req_id,
                frame_index=idx,
                final=(idx == len(frames) - 1),
                is_extended_id=bool(is_ext),
                is_remote_frame=bool(is_rtr),
            )
            for idx, (can_id, payload, is_ext, is_rtr, spacing) in enumerate(frames)
        )
        result = self._submit_control_batch(batch)
        if result == "full":
            return False, "CAN transmit queue is full", None
        if result != "accepted":
            return False, f"CAN transmit queue rejected batch ({result})", None
        return True, f"queued {len(batch)} raw CAN frame(s)", req_id

    def _clamp_live_snapshot_mono(self, now: float) -> float:
        live_now = float(now)
        if self._last_live_snapshot_mono is not None and live_now < self._last_live_snapshot_mono:
            return self._last_live_snapshot_mono
        self._last_live_snapshot_mono = live_now
        return live_now

    def _feed_frame_to_protocol_taps(self, event: FrameRecord, frame_now: float) -> bool:
        tap_updated = False
        for tid, (tap_fn, _tap_channels) in tuple(self._can_protocol_taps.items()):
            try:
                tap_sample = tap_fn(event, frame_now)
            except Exception as exc:  # noqa: BLE001
                self.log.warning("CAN protocol tap %s error: %s", tid, exc)
                continue
            if tap_sample is not None and self.ingest_protocol_sample(
                tap_sample,
                channels=(),
                session_id=tid,
                now=frame_now,
                record=False,
                emit_snapshot=False,
            ):
                self._can_tap_frame_counts[tid] = self._can_tap_frame_counts.get(tid, 0) + 1
                self._can_tap_last_seen_monotonic[tid] = frame_now
                tap_updated = True
        return tap_updated

    def _emit_coalesced_can_snapshot(
        self,
        pending: PendingCanSnapshot,
        record_snapshot_fn: Callable[[FrameRecord | SnapshotRecord | None, float], None],
    ) -> None:
        live_now = self._clamp_live_snapshot_mono(pending.frame_now)
        record_arrival = getattr(self.model, "record_snapshot_arrival", None)
        if callable(record_arrival):
            record_arrival(live_now, pending.sample_ts)
        self._record_live_sample(live_now)
        if pending.decoded or self.recorder is not None:
            record_snapshot_fn(pending.frame, pending.frame_now)

    def _flush_due_can_snapshot(
        self,
        now: float,
        record_snapshot_fn: Callable[[FrameRecord | SnapshotRecord | None, float], None],
    ) -> bool:
        due = self._can_coalescer.flush_if_due(now=now)
        if due is None:
            return False
        self._emit_coalesced_can_snapshot(due, record_snapshot_fn)
        return True

    def _flush_pending_can_snapshot_for_stop(self) -> None:
        pending = self._can_coalescer.flush_for_stop()
        if pending is not None:
            self._emit_coalesced_can_snapshot(pending, self.record_snapshot)
