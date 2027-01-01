"""Background CAN transport, PCAN, and synthetic demo telemetry sources."""

from __future__ import annotations

import logging
import queue
import threading
import time
from typing import TYPE_CHECKING

from nulz._analytics_errors import classify_source_error
from nulz._sources_calibration import (
    CALIBRATION_FLOW_CONTROL,
    CALIBRATION_PHASE_TIMEOUT,
    CALIBRATION_REQUEST,
    CALIBRATION_REQUEST_ID,
    CALIBRATION_RESPONSE_ID,
    CALIBRATION_TIMEOUT,
    IDENTIFY_ECU,
    UDS_SWVER_REQUEST,
    UDS_VIN_REQUEST,
    CalibrationRead,
    EcuIdentity,
    _decode_uds_ascii,
    _FallbackToNextProbe,
    _FallbackToNextProbeError,
    _read_calibration,
)
from nulz._sources_control import (
    _MAX_CONSECUTIVE_TRANSIENT_ERRORS,
    _TRANSIENT_PCAN_MARKERS,
    PCAN_RECV_BURST,
    ControlMailbox,
    ControlPacing,
    ControlRequest,
    ControlStatus,
    GateHolder,
    PcanConfiguration,
    SourceGate,
    SourceStatus,
    TrySubmit,
    _cancel_queued_on_exit,
    _cancel_remaining,
    _gate_rejects_request,
    _is_transient_pcan_error,
    _send_control_requests,
    _SimpleCanModuleShim,
    _TransportBusShim,
)
from nulz._sources_demo import run_demo
from nulz.model import (
    DEFAULT_BITRATE,
    FrameRecord,
)
from nulz.raw_log import BusRecording
from nulz.transport import TransportRegistry, default_transport_registry
from nulz.transport.base import TransportConfig, TransportConnection, TransportError

if TYPE_CHECKING:
    from collections.abc import Callable

LOG = logging.getLogger(__name__)

# The application owns one active hardware CAN session, including async cleanup.
_PCAN_SESSION = threading.Lock()

__all__ = [
    "CALIBRATION_FLOW_CONTROL",
    "CALIBRATION_PHASE_TIMEOUT",
    "CALIBRATION_REQUEST",
    "CALIBRATION_REQUEST_ID",
    "CALIBRATION_RESPONSE_ID",
    "CALIBRATION_TIMEOUT",
    "DEFAULT_BITRATE",
    "IDENTIFY_ECU",
    "PCAN_RECV_BURST",
    "UDS_SWVER_REQUEST",
    "UDS_VIN_REQUEST",
    "_MAX_CONSECUTIVE_TRANSIENT_ERRORS",
    "_PCAN_SESSION",
    "_TRANSIENT_PCAN_MARKERS",
    "CalibrationRead",
    "ControlMailbox",
    "ControlPacing",
    "ControlRequest",
    "ControlStatus",
    "EcuIdentity",
    "FrameRecord",
    "GateHolder",
    "PcanConfiguration",
    "SourceGate",
    "SourceStatus",
    "TransportError",
    "TrySubmit",
    "_FallbackToNextProbe",
    "_FallbackToNextProbeError",
    "_SimpleCanModuleShim",
    "_TransportBusShim",
    "_cancel_queued_on_exit",
    "_cancel_remaining",
    "_check_pcan_driver",
    "_decode_uds_ascii",
    "_gate_rejects_request",
    "_is_transient_pcan_error",
    "_read_calibration",
    "_reset_pcan_channel",
    "_send_control_requests",
    "queue",
    "run_demo",
    "run_pcan",
    "run_transport",
]


def _reset_pcan_channel(channel: str) -> None:
    """Release a PCAN-Basic channel before opening it again."""
    from can.interfaces.pcan.basic import (  # noqa: PLC0415  # ty: ignore[import-not-found]
        PCAN_CHANNEL_NAMES,
        PCANBasic,
    )

    normalized = channel.strip().upper()
    try:
        handle = PCAN_CHANNEL_NAMES[normalized]
    except KeyError as error:
        raise ValueError(f"unknown PCAN channel: {channel}") from error
    PCANBasic().Uninitialize(handle)


def _check_pcan_driver() -> None:
    """Load the PCAN-Basic library without changing channel state."""
    from can.interfaces.pcan.basic import (  # noqa: PLC0415  # ty: ignore[import-not-found]
        PCANBasic,
    )

    PCANBasic()


def _acquire_session_lock(
    stop_event: threading.Event,
    emit: Callable[[object], object],
    control_requests: object,
    *,
    cancel_detail: str,
    wait_detail: str,
) -> bool:
    if stop_event.is_set():
        _cancel_queued_on_exit(control_requests, emit, cancel_detail)
        emit(SourceStatus("stopped", cancel_detail, at=time.monotonic()))
        return False
    if not _PCAN_SESSION.acquire(blocking=False):
        emit(SourceStatus("connecting", wait_detail, at=time.monotonic()))
        while not stop_event.is_set():
            if _PCAN_SESSION.acquire(timeout=0.1):
                break
        else:
            _cancel_queued_on_exit(control_requests, emit, cancel_detail)
            emit(SourceStatus("stopped", cancel_detail, at=time.monotonic()))
            return False
    if stop_event.is_set():
        _PCAN_SESSION.release()
        _cancel_queued_on_exit(control_requests, emit, cancel_detail)
        emit(SourceStatus("stopped", cancel_detail, at=time.monotonic()))
        return False
    return True


def run_pcan(  # noqa: PLR0913, PLR0917
    config: object,
    stop_event: threading.Event,
    emit: Callable[[object], object],
    control_requests: object = None,
    capture: object = None,
    gate_holder: GateHolder | None = None,
    *,
    registry: TransportRegistry | None = None,
) -> None:
    """Serialize CAN adapter open, receive, and complete cleanup across reconnects."""
    if not _acquire_session_lock(
        stop_event,
        emit,
        control_requests,
        cancel_detail="CAN connection cancelled",
        wait_detail="waiting for previous CAN source to close",
    ):
        return
    try:
        prov_id = getattr(config, "provider_id", "python-can")
        iface = getattr(config, "interface", "pcan")
        if prov_id == "python-can" and iface == "pcan":
            _run_pcan(config, stop_event, emit, control_requests, capture, gate_holder)
        else:
            _run_transport(
                config,
                stop_event,
                emit,
                control_requests,
                capture,
                gate_holder,
                registry=registry,
            )
    finally:
        _PCAN_SESSION.release()


def run_transport(  # noqa: PLR0913, PLR0917
    config: object,
    stop_event: threading.Event,
    emit: Callable[[object], object],
    control_requests: object = None,
    capture: object = None,
    gate_holder: GateHolder | None = None,
    *,
    registry: TransportRegistry | None = None,
) -> None:
    """Run any CAN-capable TransportProvider under the serialized session lock."""
    if not _acquire_session_lock(
        stop_event,
        emit,
        control_requests,
        cancel_detail="Transport connection cancelled",
        wait_detail="waiting for previous transport to close",
    ):
        return
    try:
        _run_transport(
            config,
            stop_event,
            emit,
            control_requests,
            capture,
            gate_holder,
            registry=registry,
        )
    finally:
        _PCAN_SESSION.release()


class _TransientCounter:
    """Track consecutive transient CAN errors before escalating to a fatal error."""

    __slots__ = ("count",)

    def __init__(self) -> None:
        self.count = 0

    def reset(self) -> None:
        self.count = 0

    def allow_retry(self) -> bool:
        self.count += 1
        return self.count < _MAX_CONSECUTIVE_TRANSIENT_ERRORS


class _ReceiveHelper:
    """Shared frame capture, batching, and control-queue interruption helper."""

    def __init__(
        self,
        *,
        emit: Callable[[object], object],
        capture: object,
        control_requests: object,
        pacing: ControlPacing,
        stop_event: threading.Event,
    ) -> None:
        self.emit = emit
        self.capture = capture
        self.control_requests = control_requests
        self.pacing = pacing
        self.stop_event = stop_event
        capture_owner = getattr(capture, "__self__", None)
        self.direct_bus_recording = (
            capture_owner
            if isinstance(capture_owner, BusRecording)
            and getattr(capture, "__func__", None) is BusRecording.capture
            else None
        )
        self.capture_accepts_stamp = bool(getattr(capture, "accepts_stamp", False))
        post_frames = getattr(emit, "post_frames", None)
        self.post_frames: Callable[[list[FrameRecord]], object] | None = (
            post_frames if callable(post_frames) else None
        )
        tx_obs = getattr(capture, "record_tx", None)
        self.tx_observer: Callable[[ControlRequest, float], object] | None = (
            tx_obs if callable(tx_obs) else None
        )
        self.is_mailbox = isinstance(control_requests, ControlMailbox)
        self.batch: list[FrameRecord] = []

    def notify_calibration_tx(self, can_id: int, payload: bytes, sent_at: float) -> None:
        if self.tx_observer is not None:
            try:
                self.tx_observer(ControlRequest(IDENTIFY_ECU, can_id, payload), sent_at)
            except Exception:
                LOG.debug("calibration tx_observer callback failed", exc_info=True)

    def process_frame(self, frame: FrameRecord, bus: object, can_module: object) -> None:
        if self.direct_bus_recording is not None:
            if self.direct_bus_recording.clock is not None:
                frame = self.direct_bus_recording.capture(frame, stamp=True)
        elif callable(self.capture):
            captured = (
                self.capture(frame, stamp=True)
                if self.capture_accepts_stamp
                else self.capture(frame)
            )
            if isinstance(captured, FrameRecord):
                frame = captured
        if self.pacing.calibration_read is not None:
            self.flush_batch()
            _read_calibration(
                bus,
                can_module,
                frame,
                self.emit,
                self.pacing,
                on_tx=self.notify_calibration_tx,
            )
        if self.post_frames is not None:
            self.batch.append(frame)
        else:
            self.emit(frame)

    def flush_batch(self) -> None:
        if self.batch and self.post_frames is not None:
            self.post_frames(self.batch)
            self.batch.clear()

    def should_yield_burst(self, burst_count: int) -> bool:
        if burst_count >= PCAN_RECV_BURST or self.stop_event.is_set():
            return True
        if self.pacing.pending is not None:
            return True
        if self.is_mailbox and isinstance(self.control_requests, ControlMailbox):
            return self.control_requests.has_pending()
        empty_fn = getattr(self.control_requests, "empty", None)
        return callable(empty_fn) and not empty_fn()

    def cancel_pending_on_close(self, detail: str) -> None:
        if self.pacing.pending is not None:
            self.emit(
                ControlStatus(
                    "cancelled",
                    detail,
                    self.pacing.pending.command,
                    request_id=self.pacing.pending.request_id,
                    frame_index=self.pacing.pending.frame_index,
                )
            )
            self.pacing.pending = None
        _cancel_queued_on_exit(self.control_requests, self.emit, detail)


def _open_transport_connection(
    config: object,
    registry: TransportRegistry | None,
    emit: Callable[[object], object],
    control_requests: object,
) -> tuple[TransportConnection, str, str, bool] | None:
    reg = registry if registry is not None else default_transport_registry()
    prov_id = str(getattr(config, "provider_id", "python-can") or "python-can")
    iface = str(getattr(config, "interface", "pcan") or "pcan")
    proto = str(getattr(config, "protocol", "") or iface)
    try:
        prov = reg.get(prov_id)
    except KeyError as error:
        msg = f"{prov_id}/{iface} initialization failed: {error}"
        _cancel_queued_on_exit(control_requests, emit, msg)
        emit(SourceStatus("error", msg, at=time.monotonic(), error_kind="unknown_provider"))
        return None
    live_ifaces = prov.live_can_interfaces()
    iface_low = iface.strip().lower()
    proto_low = proto.strip().lower()
    if not prov.capabilities.can_frames or not live_ifaces:
        msg = f"{prov_id}/{iface} does not support live raw CAN streaming"
        _cancel_queued_on_exit(control_requests, emit, msg)
        emit(SourceStatus("error", msg, at=time.monotonic(), error_kind="unsupported_protocol"))
        return None
    if prov.provider_id != "python-can" and (
        iface_low not in live_ifaces
        or (proto_low not in ("", "can") and proto_low not in live_ifaces)
    ):
        msg = (
            f"{prov_id}/{iface} (protocol={proto_low or iface_low}) "
            "does not support live raw CAN streaming"
        )
        _cancel_queued_on_exit(control_requests, emit, msg)
        emit(SourceStatus("error", msg, at=time.monotonic(), error_kind="unsupported_protocol"))
        return None

    tcfg = TransportConfig(
        provider_id=prov_id,
        interface=iface,
        channel=str(getattr(config, "channel", "")),
        bitrate=int(getattr(config, "bitrate", DEFAULT_BITRATE)),
        listen_only=bool(getattr(config, "listen_only", False)),
        reset_channel=bool(getattr(config, "reset_channel", False)),
        protocol=proto,
        options=dict(getattr(config, "options", {}) or {}),
    )
    try:
        conn = reg.open(tcfg)
    except Exception as error:  # noqa: BLE001
        msg = f"{prov_id}/{iface} initialization failed: {error}"
        _cancel_queued_on_exit(control_requests, emit, msg)
        err_kind = classify_source_error(error, detail=msg)
        emit(SourceStatus("error", msg, at=time.monotonic(), error_kind=err_kind))
        return None
    return conn, prov_id, iface, bool(prov.supports_hardware_listen_only(iface))


def _drain_transport_burst(
    conn: TransportConnection,
    first_frame: FrameRecord,
    helper: _ReceiveHelper,
    *,
    transient: _TransientCounter,
    label: str,
) -> tuple[str | None, Exception | None]:
    bus_shim = _TransportBusShim(conn)
    frame: FrameRecord | None = first_frame
    burst_count = 0
    terminal_error: str | None = None
    terminal_exc: Exception | None = None
    supports_burst = bool(getattr(conn, "supports_nonblocking_burst_drain", True))
    while frame is not None:
        helper.process_frame(frame, bus_shim, _SimpleCanModuleShim)
        burst_count += 1
        if helper.should_yield_burst(burst_count) or not supports_burst:
            break
        try:
            frame = conn.recv_frame(timeout_s=0.0)
            transient.reset()
        except Exception as error:  # noqa: BLE001
            if conn.is_transient_error(error) and transient.allow_retry():
                break
            terminal_error = f"{label} receive failed: {error}"
            terminal_exc = error
            break
    helper.flush_batch()
    return terminal_error, terminal_exc


def _transport_recv_loop(
    conn: TransportConnection,
    config: object,
    helper: _ReceiveHelper,
    *,
    gate_holder: GateHolder | None,
    label: str,
) -> tuple[str | None, Exception | None]:
    transient = _TransientCounter()
    bus_shim = _TransportBusShim(conn)
    supports_burst = bool(getattr(conn, "supports_nonblocking_burst_drain", True))
    while not helper.stop_event.is_set():
        _send_control_requests(
            bus_shim,
            _SimpleCanModuleShim,
            config,
            helper.control_requests,
            helper.emit,
            helper.pacing,
            gate_holder=gate_holder,
            tx_observer=helper.tx_observer,
        )
        wait_s = helper.pacing.wait(0.1)
        if wait_s <= 0.0 and not supports_burst:
            continue
        try:
            frame = conn.recv_frame(timeout_s=wait_s)
            transient.reset()
        except Exception as error:  # noqa: BLE001
            if conn.is_transient_error(error) and transient.allow_retry():
                continue
            return f"{label} receive failed: {error}", error
        if frame is None:
            if helper.pacing.calibration_read is not None:
                _read_calibration(
                    bus_shim,
                    _SimpleCanModuleShim,
                    None,
                    helper.emit,
                    helper.pacing,
                    on_tx=helper.notify_calibration_tx,
                )
            continue
        terminal_error, terminal_exc = _drain_transport_burst(
            conn, frame, helper, transient=transient, label=label
        )
        if terminal_error is not None:
            return terminal_error, terminal_exc
    return None, None


def _resolve_bus_recording(capture: object) -> BusRecording | None:
    if isinstance(capture, BusRecording):
        return capture
    owner = getattr(capture, "__self__", None)
    if isinstance(owner, BusRecording):
        return owner
    nested = getattr(capture, "bus_recording", None)
    return nested if isinstance(nested, BusRecording) else None


def _run_transport(  # noqa: PLR0913, PLR0917
    config: object,
    stop_event: threading.Event,
    emit: Callable[[object], object],
    control_requests: object,
    capture: object = None,
    gate_holder: GateHolder | None = None,
    *,
    registry: TransportRegistry | None = None,
) -> None:
    """Read/write CAN frames through any registered CAN ``TransportProvider``."""
    opened = _open_transport_connection(config, registry, emit, control_requests)
    if opened is None:
        return
    conn, prov_id, iface, hw_listen_only = opened
    label = f"{prov_id}/{iface}"
    channel = getattr(config, "channel", "")
    bitrate = getattr(config, "bitrate", DEFAULT_BITRATE)
    if getattr(config, "listen_only", False):
        mode = "listen-only" if hw_listen_only else "tx-disabled (adapter ACKs)"
    else:
        mode = "active/ACK"
    terminal_error: str | None = None
    terminal_exc: Exception | None = None
    bus_recording = _resolve_bus_recording(capture)
    ts_owner: object | None = None
    ts_clock = getattr(conn, "monotonic_clock", None)
    active_clock = ts_clock if callable(ts_clock) else None
    if bus_recording is not None and not stop_event.is_set():
        ts_source = getattr(conn, "timestamp_source", None)
        ts_owner = object()
        bus_recording.set_timestamp_source(
            str(ts_source) if ts_source else None,
            owner=ts_owner,
            monotonic_clock=active_clock,
        )
    helper = _ReceiveHelper(
        emit=emit,
        capture=capture,
        control_requests=control_requests,
        pacing=ControlPacing(clock=active_clock if active_clock is not None else time.monotonic),
        stop_event=stop_event,
    )
    try:
        emit(
            SourceStatus(
                "connected",
                f"{prov_id}:{iface}:{channel}, {bitrate} bit/s, {mode}",
                at=time.monotonic(),
            )
        )
        terminal_error, terminal_exc = _transport_recv_loop(
            conn, config, helper, gate_holder=gate_holder, label=label
        )
    finally:
        if bus_recording is not None and ts_owner is not None:
            bus_recording.clear_timestamp_source(owner=ts_owner)
        helper.cancel_pending_on_close(f"{label} channel closed")
        try:
            conn.close()
        except Exception as error:  # noqa: BLE001
            detail = f"close failed: {error}"
            terminal_error = f"{terminal_error}; {detail}" if terminal_error is not None else detail
            if terminal_exc is None:
                terminal_exc = error
        if terminal_error is not None:
            err_kind = classify_source_error(terminal_exc, detail=terminal_error)
            emit(SourceStatus("error", terminal_error, at=time.monotonic(), error_kind=err_kind))
        else:
            emit(SourceStatus("stopped", f"{label} channel closed", at=time.monotonic()))


def _message_to_frame(message: object, now: float) -> FrameRecord:
    raw_data = getattr(message, "data", b"")
    data = raw_data if type(raw_data) is bytes else bytes(raw_data)
    return FrameRecord(
        arbitration_id=int(getattr(message, "arbitration_id", 0)),
        data=data,
        timestamp=getattr(message, "timestamp", None),
        received_monotonic=now,
        is_extended_id=bool(getattr(message, "is_extended_id", False)),
        is_remote_frame=bool(getattr(message, "is_remote_frame", False)),
        is_error_frame=bool(getattr(message, "is_error_frame", False)),
        dlc=getattr(message, "dlc", None),
    )


def _drain_pcan_burst(
    bus: object,
    can_module: object,
    first_message: object,
    *,
    helper: _ReceiveHelper,
    transient: _TransientCounter,
) -> tuple[str | None, Exception | None]:
    recv_bus = getattr(bus, "recv", None)
    message: object | None = first_message
    burst_count = 0
    terminal_error: str | None = None
    terminal_exc: Exception | None = None
    monotonic = time.monotonic
    while message is not None:
        frame = _message_to_frame(message, monotonic())
        helper.process_frame(frame, bus, can_module)
        burst_count += 1
        if helper.should_yield_burst(burst_count) or not callable(recv_bus):
            break
        try:
            message = recv_bus(timeout=0.0)
            transient.reset()
        except Exception as error:  # noqa: BLE001
            if _is_transient_pcan_error(error) and transient.allow_retry():
                break
            terminal_error = f"PCAN receive failed: {error}"
            terminal_exc = error
            break
    helper.flush_batch()
    return terminal_error, terminal_exc


def _open_pcan_bus(
    config: object,
    emit: Callable[[object], object],
    control_requests: object,
) -> tuple[object, object] | None:
    try:
        import can  # noqa: PLC0415  # ty: ignore[import-not-found]
    except ImportError:
        _cancel_queued_on_exit(control_requests, emit, "python-can is not installed")
        emit(
            SourceStatus(
                "error",
                "python-can is not installed",
                at=time.monotonic(),
                error_kind="driver_missing",
            )
        )
        return None

    listen_only = bool(getattr(config, "listen_only", False))
    reset_channel = bool(getattr(config, "reset_channel", False))
    channel = str(getattr(config, "channel", "PCAN_USBBUS1"))
    bitrate = int(getattr(config, "bitrate", DEFAULT_BITRATE))
    state = can.BusState.PASSIVE if listen_only else can.BusState.ACTIVE
    try:
        if reset_channel:
            _reset_pcan_channel(channel)
        bus = can.Bus(
            interface="pcan",
            channel=channel,
            bitrate=bitrate,
            state=state,
            can_filters=None,
            receive_own_messages=False,
            ignore_config=True,
        )
    except Exception as error:  # noqa: BLE001
        if reset_channel:
            try:
                _reset_pcan_channel(channel)
            except Exception:
                LOG.debug("PCAN channel reset during open cleanup failed", exc_info=True)
        msg = f"PCAN initialization failed: {error}"
        _cancel_queued_on_exit(control_requests, emit, msg)
        err_kind = classify_source_error(error, detail=msg)
        emit(SourceStatus("error", msg, at=time.monotonic(), error_kind=err_kind))
        return None
    return can, bus


def _close_pcan_bus(
    bus: object,
    config: object,
    terminal_error: str | None,
    terminal_exc: Exception | None = None,
) -> tuple[str | None, Exception | None]:
    cleanup_errors: list[str] = []
    cleanup_exc: Exception | None = terminal_exc
    shutdown_fn = getattr(bus, "shutdown", None)
    if callable(shutdown_fn):
        try:
            shutdown_fn()
        except Exception as error:  # noqa: BLE001
            cleanup_errors.append(f"shutdown failed: {error}")
            cleanup_exc = cleanup_exc or error
    if bool(getattr(config, "reset_channel", False)):
        try:
            _reset_pcan_channel(str(getattr(config, "channel", "")))
        except Exception as error:  # noqa: BLE001
            cleanup_errors.append(f"channel release failed: {error}")
            cleanup_exc = cleanup_exc or error
    if cleanup_errors:
        detail = "; ".join(cleanup_errors)
        merged = f"{terminal_error}; {detail}" if terminal_error is not None else detail
        return merged, cleanup_exc
    return terminal_error, cleanup_exc


def _pcan_recv_loop(
    bus: object,
    can_module: object,
    config: object,
    helper: _ReceiveHelper,
    *,
    gate_holder: GateHolder | None,
) -> tuple[str | None, Exception | None]:
    transient = _TransientCounter()
    recv_bus = getattr(bus, "recv", None)
    while not helper.stop_event.is_set():
        _send_control_requests(
            bus,
            can_module,
            config,
            helper.control_requests,
            helper.emit,
            helper.pacing,
            gate_holder=gate_holder,
            tx_observer=helper.tx_observer,
        )
        if not callable(recv_bus):
            return "PCAN bus does not provide recv()", None
        try:
            message = recv_bus(timeout=helper.pacing.wait(0.1))
            transient.reset()
        except Exception as error:  # noqa: BLE001
            if _is_transient_pcan_error(error) and transient.allow_retry():
                continue
            return f"PCAN receive failed: {error}", error
        if message is None:
            if helper.pacing.calibration_read is not None:
                _read_calibration(
                    bus,
                    can_module,
                    None,
                    helper.emit,
                    helper.pacing,
                    on_tx=helper.notify_calibration_tx,
                )
            continue
        terminal_error, terminal_exc = _drain_pcan_burst(
            bus, can_module, message, helper=helper, transient=transient
        )
        if terminal_error is not None:
            return terminal_error, terminal_exc
    return None, None


def _run_pcan(  # noqa: PLR0913, PLR0917
    config: object,
    stop_event: threading.Event,
    emit: Callable[[object], object],
    control_requests: object,
    capture: object = None,
    gate_holder: GateHolder | None = None,
) -> None:
    """Read CAN frames through python-can's PCAN-Basic backend."""
    opened = _open_pcan_bus(config, emit, control_requests)
    if opened is None:
        return
    can_module, bus = opened
    channel = getattr(config, "channel", "PCAN_USBBUS1")
    bitrate = getattr(config, "bitrate", DEFAULT_BITRATE)
    mode = "listen-only" if getattr(config, "listen_only", False) else "active/ACK"
    terminal_error: str | None = None
    terminal_exc: Exception | None = None
    bus_recording = _resolve_bus_recording(capture)
    ts_owner: object | None = None
    if bus_recording is not None and not stop_event.is_set():
        ts_owner = object()
        bus_recording.set_timestamp_source(None, owner=ts_owner)
    helper = _ReceiveHelper(
        emit=emit,
        capture=capture,
        control_requests=control_requests,
        pacing=ControlPacing(),
        stop_event=stop_event,
    )
    try:
        emit(SourceStatus("connected", f"{channel}, {bitrate} bit/s, {mode}", at=time.monotonic()))
        terminal_error, terminal_exc = _pcan_recv_loop(
            bus, can_module, config, helper, gate_holder=gate_holder
        )
    finally:
        if bus_recording is not None and ts_owner is not None:
            bus_recording.clear_timestamp_source(owner=ts_owner)
        helper.cancel_pending_on_close("PCAN channel closed")
        terminal_error, terminal_exc = _close_pcan_bus(bus, config, terminal_error, terminal_exc)
        if terminal_error is not None:
            err_kind = classify_source_error(terminal_exc, detail=terminal_error)
            emit(SourceStatus("error", terminal_error, at=time.monotonic(), error_kind=err_kind))
        else:
            emit(SourceStatus("stopped", "PCAN channel closed", at=time.monotonic()))
