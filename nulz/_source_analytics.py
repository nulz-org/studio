"""Source lifecycle session snapshot and telemetry helpers for DashboardController."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Literal

from nulz import analytics as dashboard_analytics

if TYPE_CHECKING:
    from nulz._controller_host import _ControllerHost

SourceSessionKind = Literal["can", "demo", "protocol", "replay"]


@dataclass(slots=True)
class SourceSessionState:
    """Immutable-identity snapshot of the active source attempt for accurate telemetry."""

    generation: int
    kind: SourceSessionKind
    transport: str
    protocol: str
    connected: bool = False


def track_source_connect_started(
    *,
    transport: str,
    protocol: str,
    listen_only: bool,
    external_sensors_count: int,
) -> None:
    dashboard_analytics.track(
        "source_connect_started",
        {
            "transport": transport,
            "protocol": protocol,
            "listen_only": bool(listen_only),
            "external_sensors_count": int(external_sensors_count),
        },
    )


def track_source_connected(
    *,
    transport: str,
    protocol: str,
    listen_only: bool,
    channel_count: int,
) -> None:
    dashboard_analytics.track(
        "source_connected",
        {
            "transport": transport,
            "protocol": protocol,
            "listen_only": bool(listen_only),
            "channel_count": int(channel_count),
        },
    )


def track_source_connect_failed(
    *,
    transport: str,
    protocol: str,
    error_kind: str,
) -> None:
    safe_kind = dashboard_analytics.sanitize_error_kind(error_kind, default="source_error")
    dashboard_analytics.track(
        "source_connect_failed",
        {
            "transport": transport,
            "protocol": protocol,
            "error_kind": safe_kind,
        },
    )


def track_source_disconnected(
    *,
    transport: str,
    protocol: str,
    reason: str,
    error_kind: str = "",
) -> None:
    props: dict[str, object] = {
        "transport": transport,
        "protocol": protocol,
        "reason": reason,
    }
    safe_kind = dashboard_analytics.sanitize_error_kind(error_kind)
    if safe_kind:
        props["error_kind"] = safe_kind
    dashboard_analytics.track("source_disconnected", props)


def clear_source_worker_handles(
    ctrl: _ControllerHost,
    *,
    retire: bool = True,
    was_demo: bool | None = None,
) -> None:
    """Clear worker, mailbox, stop_event, and port references after exit or connect failure."""
    if ctrl.active_source_port is not None:
        ctrl.active_source_port.seal_frames()
        ctrl.active_source_port = None
    eff_demo = ctrl.demo_source if was_demo is None else was_demo
    if retire and ctrl.worker is not None:
        ctrl._retire_previous_worker(ctrl.worker, was_demo=eff_demo)  # noqa: SLF001
    ctrl.stop_event = None
    ctrl.worker = None
    ctrl.control_requests = None
    ctrl.control_active = False
    ctrl._manual_source_active = False  # noqa: SLF001
    ctrl.pcan_listen_only = True
    with ctrl._can_rx_lock:  # noqa: SLF001
        ctrl._can_rx_capture_seen.clear()  # noqa: SLF001


def active_source_session(ctrl: _ControllerHost) -> SourceSessionState | None:
    """Return the controller's active ``SourceSessionState`` if it matches current generation."""
    sess = ctrl._source_session  # noqa: SLF001
    if sess is not None and sess.generation == ctrl.generation:
        return sess
    return None


def pop_source_session(ctrl: _ControllerHost) -> SourceSessionState | None:
    """Clear and return the controller's current-generation ``SourceSessionState``."""
    sess = active_source_session(ctrl)
    if sess is not None:
        ctrl._source_session = None  # noqa: SLF001
    return sess


def record_source_connected(ctrl: _ControllerHost) -> None:
    """Mark current-generation source session connected and emit ``source_connected``."""
    sess = active_source_session(ctrl)
    if sess is None or sess.kind == "replay":
        return
    sess.connected = True
    track_source_connected(
        transport=sess.transport,
        protocol=sess.protocol,
        listen_only=bool(ctrl.pcan_listen_only),
        channel_count=len(ctrl.catalog) if ctrl.catalog is not None else 0,
    )


def start_protocol_source_session(
    ctrl: _ControllerHost,
    *,
    transport: str,
    protocol_id: str,
) -> None:
    """Snapshot and track the start of a primary protocol polling session."""
    safe_proto = dashboard_analytics.sanitize_provider_id(protocol_id)
    ctrl._source_session = SourceSessionState(  # noqa: SLF001
        generation=ctrl.generation,
        kind="protocol",
        transport=transport,
        protocol=safe_proto,
    )
    track_source_connect_started(
        transport=transport,
        protocol=safe_proto,
        listen_only=False,
        external_sensors_count=len(ctrl._external_sensors),  # noqa: SLF001
    )


def mark_protocol_source_connected(
    ctrl: _ControllerHost,
    *,
    protocol_id: str,
) -> None:
    """Mark the active primary protocol session connected and emit ``source_connected``."""
    safe_proto = dashboard_analytics.sanitize_provider_id(protocol_id)
    sess = active_source_session(ctrl)
    if sess is not None and sess.kind == "protocol":
        sess.protocol = safe_proto
        sess.connected = True
        transport = sess.transport
    else:
        transport = ctrl.transport_provider
        ctrl._source_session = SourceSessionState(  # noqa: SLF001
            generation=ctrl.generation,
            kind="protocol",
            transport=transport,
            protocol=safe_proto,
            connected=True,
        )
    track_source_connected(
        transport=transport,
        protocol=safe_proto,
        listen_only=False,
        channel_count=len(ctrl.catalog) if ctrl.catalog is not None else 0,
    )


def record_source_terminal_status(
    ctrl: _ControllerHost,
    *,
    state: str,
    detail: str,
    error_kind: str = "",
) -> bool:
    """Emit lifecycle analytics for a terminal ``SourceStatus``; return True if replay."""
    sess = active_source_session(ctrl)
    is_replay = (sess is not None and sess.kind == "replay") or (
        ctrl.replay_loading is not None and ctrl.player is None
    )
    if is_replay:
        if sess is not None:
            sess.connected = False
        return True
    sess = pop_source_session(ctrl)
    if sess is None:
        return False
    if state == "error":
        resolved_kind = dashboard_analytics.classify_source_error(
            detail=detail, explicit_kind=error_kind
        )
        if sess.connected:
            track_source_disconnected(
                transport=sess.transport,
                protocol=sess.protocol,
                reason="error",
                error_kind=resolved_kind,
            )
        else:
            track_source_connect_failed(
                transport=sess.transport,
                protocol=sess.protocol,
                error_kind=resolved_kind,
            )
    elif state == "stopped" and sess.connected:
        track_source_disconnected(
            transport=sess.transport,
            protocol=sess.protocol,
            reason="closed",
        )
    return False


def record_worker_exit_analytics(
    ctrl: _ControllerHost,
    *,
    detail: str,
    error_kind: str = "",
) -> bool:
    """Handle unexpected ``WorkerExited`` lifecycle analytics; return True if replay."""
    sess = active_source_session(ctrl)
    if sess is not None and sess.kind == "replay":
        if ctrl.player is None:
            ctrl._source_session = None  # noqa: SLF001
            ctrl.replay_loading = None
        return True
    if sess is None:
        return ctrl.player is not None or ctrl.replay_loading is not None
    ctrl._source_session = None  # noqa: SLF001
    if sess.connected:
        if detail or error_kind:
            resolved_kind = dashboard_analytics.classify_source_error(
                detail=detail, explicit_kind=error_kind
            )
            track_source_disconnected(
                transport=sess.transport,
                protocol=sess.protocol,
                reason="error",
                error_kind=resolved_kind,
            )
        else:
            track_source_disconnected(
                transport=sess.transport,
                protocol=sess.protocol,
                reason="closed",
            )
    elif detail or error_kind:
        resolved_kind = dashboard_analytics.classify_source_error(
            detail=detail, explicit_kind=error_kind
        )
        track_source_connect_failed(
            transport=sess.transport,
            protocol=sess.protocol,
            error_kind=resolved_kind,
        )
    return False


def record_protocol_exit_analytics(
    ctrl: _ControllerHost,
    *,
    detail: str,
    error_kind: str = "",
    during_connect: bool,
) -> None:
    """Emit ``source_connect_failed`` or ``source_disconnected`` on primary protocol exit."""
    sess = pop_source_session(ctrl)
    if sess is None or sess.kind != "protocol":
        return
    if during_connect or not sess.connected:
        if detail or error_kind:
            resolved_kind = dashboard_analytics.classify_source_error(
                detail=detail, explicit_kind=error_kind
            )
            track_source_connect_failed(
                transport=sess.transport,
                protocol=sess.protocol,
                error_kind=resolved_kind,
            )
        return
    if detail or error_kind:
        resolved_kind = dashboard_analytics.classify_source_error(
            detail=detail, explicit_kind=error_kind
        )
        track_source_disconnected(
            transport=sess.transport,
            protocol=sess.protocol,
            reason="error",
            error_kind=resolved_kind,
        )
    else:
        track_source_disconnected(
            transport=sess.transport,
            protocol=sess.protocol,
            reason="closed",
        )


__all__ = [
    "SourceSessionKind",
    "SourceSessionState",
    "active_source_session",
    "clear_source_worker_handles",
    "mark_protocol_source_connected",
    "pop_source_session",
    "record_protocol_exit_analytics",
    "record_source_connected",
    "record_source_terminal_status",
    "record_worker_exit_analytics",
    "start_protocol_source_session",
    "track_source_connect_failed",
    "track_source_connect_started",
    "track_source_connected",
    "track_source_disconnected",
]
