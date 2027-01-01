"""Live ProtocolSession lifecycle, transport serialization, and cooperative borrowing."""

from __future__ import annotations

import contextlib
import math
import threading
from typing import TYPE_CHECKING, Any, cast

from nulz import _source_analytics as source_analytics
from nulz import units as dashboard_units
from nulz._analytics_errors import classify_source_error
from nulz._controller_host import _ControllerHost
from nulz._protocol_live_helpers import (
    ConnectionMode,
    ProtocolSessionMeta,
    _acquire_protocol_session_lock,
    _cleanup_session_and_connection,
    _pop_session_dynamic_watch_provider,
    _ProtocolSessionSync,
    _provider_supports_target,
    _validate_transport_capabilities,
    prepare_primary_session_params,
    resolve_protocol_sample_for_ingest,
    run_protocol_poll_loop,
)
from nulz.diagnostics import (
    BUILTIN_OBD2_TARGET,
    DiagnosticTargetSpec,
    build_target_transport_config,
)
from nulz.inbox import (
    Envelope,
    Origin,
    ProducerPort,
    ProtocolNotice,
    ProtocolTargetReady,
    WorkerExited,
)
from nulz.model import FrameClock
from nulz.protocols import EcuInfo, ProtocolError, ProtocolSample, ProtocolSession
from nulz.sources import _PCAN_SESSION

if TYPE_CHECKING:
    from collections.abc import Callable, Generator

    from nulz.transport.base import TransportConfig, TransportConnection

_DEFAULT_PROTOCOL_STALE_S = 2.5
_MAX_POLL_TIMEOUT_S = 0.35
_CYCLE_EWMA_ALPHA = 0.2
_GAP_THRESHOLD_STEP_S = 0.25
_GAP_THRESHOLD_DOWN_HYSTERESIS_S = 0.5

__all__ = [
    "ConnectionMode",
    "ProtocolSessionMeta",
    "_ControllerProtocolLiveMixin",
    "_ProtocolSessionSync",
    "_cleanup_session_and_connection",
]


class _ControllerProtocolLiveMixin(_ControllerHost):
    """First-class live ProtocolSession launcher, bus-exclusive lease, and cooperative borrow."""

    def _init_protocol_live_state(self) -> None:
        self._bus_exclusive_lock = threading.Lock()
        self._bus_exclusive_owners: set[str] = set()
        self._protocol_sessions_lock = threading.Lock()
        self._protocol_owned_connections: dict[str, TransportConnection] = {}
        self._protocol_session_meta: dict[str, ProtocolSessionMeta] = {}
        self._protocol_session_sync: dict[str, _ProtocolSessionSync] = {}
        self._primary_protocol_session_id: str | None = None
        self._primary_protocol_connecting_gen: int | None = None
        self._primary_protocol_connect_worker: threading.Thread | None = None
        self._primary_protocol_connect_stop: threading.Event | None = None
        self._primary_protocol_connect_origin: Origin | None = None
        self._primary_protocol_target_id: str = ""
        self._primary_protocol_target_name: str = ""
        self._primary_protocol_protocol_id: str = ""
        self._primary_protocol_transport_hint: str = ""
        self._last_protocol_target_id: str = ""
        self._protocol_watch_mutated_callbacks: list[Callable[[str], None]] = []

    def acquire_bus_exclusive(self, owner: str) -> bool:
        """Acquire a refcounted exclusive bus lease (flasher, service actions, etc.)."""
        key = str(owner or "").strip()
        if not key:
            raise ValueError("bus_exclusive owner cannot be empty")
        with self._bus_exclusive_lock:
            was_active = bool(self._bus_exclusive_owners)
            self._bus_exclusive_owners.add(key)
            acquired_first = not was_active
        self.close_external_bus_sessions(wait_timeout_s=0.0)
        return acquired_first

    def release_bus_exclusive(self, owner: str) -> bool:
        """Release a previously acquired exclusive bus lease."""
        key = str(owner or "").strip()
        with self._bus_exclusive_lock:
            was_active = bool(self._bus_exclusive_owners)
            self._bus_exclusive_owners.discard(key)
            return was_active and not self._bus_exclusive_owners

    @property
    def bus_exclusive_active(self) -> bool:
        with self._bus_exclusive_lock:
            return bool(self._bus_exclusive_owners)

    def add_protocol_watch_mutated_listener(self, cb: Callable[[str], None]) -> None:
        if cb not in self._protocol_watch_mutated_callbacks:
            self._protocol_watch_mutated_callbacks.append(cb)

    def remove_protocol_watch_mutated_listener(self, cb: Callable[[str], None]) -> None:
        with contextlib.suppress(ValueError):
            self._protocol_watch_mutated_callbacks.remove(cb)

    def has_live_can_source(self) -> bool:
        worker_name = getattr(self.worker, "name", "")
        return bool(
            self.player is None
            and not self.demo_source
            and self.worker is not None
            and self.worker.is_alive()
            and worker_name != "replay-loader"
        )

    def is_primary_protocol_connecting(self) -> bool:
        worker = self._primary_protocol_connect_worker
        return bool(
            self._primary_protocol_connecting_gen is not None
            and worker is not None
            and worker.is_alive()
        )

    def has_primary_protocol_session(self) -> bool:
        sid = self._primary_protocol_session_id
        if sid is not None:
            with self._protocol_sessions_lock:
                if sid in self._protocol_sessions:
                    return True
        return self.is_primary_protocol_connecting()

    def connection_mode(self) -> ConnectionMode:
        if self.player is not None or self.replay_loading is not None:
            return "replay"
        if self.demo_source and (
            (self.worker is not None and self.worker.is_alive())
            or self.source_state in {"connected", "connecting"}
        ):
            return "demo"
        if self.has_primary_protocol_session():
            return "protocol"
        if self.has_live_can_source() or (
            self.source_state in {"connected", "connecting"} and not self.demo_source
        ):
            return "live"
        return "idle"

    def effective_record_trc(self) -> bool:
        """Return True when paired raw CAN .trc capture applies to the current mode."""
        return bool(
            self.settings.record_trc
            and not self.has_primary_protocol_session()
            and not self.demo_source
            and self.player is None
        )

    def protocol_session_meta(self, session_id: str) -> ProtocolSessionMeta | None:
        return self._protocol_session_meta.get(session_id)

    def primary_protocol_meta(self) -> ProtocolSessionMeta | None:
        sid = self._primary_protocol_session_id
        return self._protocol_session_meta.get(sid) if sid is not None else None

    def primary_protocol_session(self) -> ProtocolSession | None:
        sid = self._primary_protocol_session_id
        if sid is None:
            return None
        with self._protocol_sessions_lock:
            entry = self._protocol_sessions.get(sid)
        return entry[0] if entry is not None else None

    def protocol_session_id_for(self, session: ProtocolSession | None) -> str | None:
        if session is None:
            return None
        with self._protocol_sessions_lock:
            items = tuple(self._protocol_sessions.items())
        for sid, entry in items:
            if entry[0] is session:
                return sid
        return None

    def live_polling_targets(self) -> tuple[DiagnosticTargetSpec, ...]:
        """Return all registered ``DiagnosticTargetSpec`` items enabled for live polling."""
        targets: list[DiagnosticTargetSpec] = []
        seen: set[str] = set()
        candidates: list[DiagnosticTargetSpec] = [BUILTIN_OBD2_TARGET]
        diag_reg = getattr(self.plugin_host, "diagnostics", None)
        if diag_reg is not None:
            for prov in diag_reg.providers():
                targets_fn = getattr(prov, "diagnostic_targets", None)
                if callable(targets_fn):
                    with contextlib.suppress(Exception):
                        candidates.extend(targets_fn())
        for spec in candidates:
            if not getattr(spec, "supports_live_polling", False):
                continue
            tid = spec.target_id.strip().lower()
            if not tid or tid in seen:
                continue
            try:
                proto_prov = self.protocol_registry.get(spec.protocol_id)
            except KeyError:
                continue
            if not proto_prov.capabilities.live_polling:
                continue
            seen.add(tid)
            targets.append(spec)
        targets.sort(key=lambda t: (int(t.order), t.name.lower(), t.target_id.lower()))
        return tuple(targets)

    def compatible_live_polling_targets(
        self,
        provider_id: str | None = None,
        interface: str | None = None,
    ) -> tuple[DiagnosticTargetSpec, ...]:
        prov = self.transport_provider if provider_id is None else provider_id
        iface = self.transport_interface if interface is None else interface
        out: list[DiagnosticTargetSpec] = []
        for target in self.live_polling_targets():
            ok, _err, _proto_hint = self.validate_protocol_target_transport(target, prov, iface)
            if ok:
                out.append(target)
        return tuple(out)

    def validate_protocol_target_transport(
        self,
        target: DiagnosticTargetSpec,
        provider_id: str,
        interface: str,
    ) -> tuple[bool, str, str]:
        try:
            proto_prov = self.protocol_registry.get(target.protocol_id)
        except KeyError:
            return False, f"Protocol {target.protocol_id!r} is not registered.", ""
        norm_prov = (provider_id or "").strip().lower()
        norm_iface = (interface or "").strip().lower()
        if not proto_prov.capabilities.live_polling:
            return False, f"Protocol {target.protocol_id!r} does not support live polling.", ""
        if not norm_prov:
            return False, "No transport provider configured.", ""
        try:
            transport_prov = self.transport_registry.get(norm_prov)
        except KeyError:
            return False, f"Transport provider {provider_id!r} is not registered.", ""
        ok, err, proto_hint = _validate_transport_capabilities(
            target, transport_prov.capabilities, norm_prov, norm_iface
        )
        if ok and not _provider_supports_target(proto_prov, target.transport_hint):
            return (
                False,
                f"Protocol {target.protocol_id!r} is incompatible with {norm_prov}/{norm_iface}.",
                "",
            )
        return ok, err, proto_hint

    def is_protocol_session_borrowed(self, session_id: str | None) -> bool:
        if session_id is None or not session_id:
            return False
        with self._protocol_sessions_lock:
            sync = self._protocol_session_sync.get(session_id)
        return sync.is_borrowed() if sync is not None else False

    def _record_protocol_cycle_duration(self, session_id: str, cycle_dt: float) -> None:
        meta = self._protocol_session_meta.get(session_id)
        if meta is None:
            return
        dt = max(0.0, float(cycle_dt))
        meta.last_cycle_s = dt
        if meta.smoothed_cycle_s <= 0.0:
            meta.smoothed_cycle_s = dt
        else:
            meta.smoothed_cycle_s = (
                _CYCLE_EWMA_ALPHA * dt + (1.0 - _CYCLE_EWMA_ALPHA) * meta.smoothed_cycle_s
            )

    def protocol_stale_threshold_s(self) -> float:
        meta = self.primary_protocol_meta()
        if meta is None:
            return _DEFAULT_PROTOCOL_STALE_S
        cycle_est = meta.smoothed_cycle_s if meta.smoothed_cycle_s > 0.0 else meta.last_cycle_s
        return max(
            _DEFAULT_PROTOCOL_STALE_S,
            float(meta.poll_interval_s) * 5.0,
            float(cycle_est) * 2.5,
        )

    def protocol_gap_threshold_s(self) -> float:
        meta = self.primary_protocol_meta()
        if meta is None:
            return 0.5
        cycle_est = meta.smoothed_cycle_s if meta.smoothed_cycle_s > 0.0 else meta.last_cycle_s
        raw = max(
            0.5,
            float(meta.poll_interval_s) * 3.0,
            float(cycle_est) * 2.5,
        )
        return max(0.5, math.ceil(raw / _GAP_THRESHOLD_STEP_S) * _GAP_THRESHOLD_STEP_S)

    @contextlib.contextmanager
    def borrow_protocol_session(
        self,
        session_id: str,
        *,
        mutating: bool = False,
        request_stop: bool = True,
        timeout_s: float = 2.0,
    ) -> Generator[ProtocolSession]:
        """Exclusively pause a ``ProtocolSession`` poll loop for diagnostic I/O."""
        with self._protocol_sessions_lock:
            entry = self._protocol_sessions.get(session_id)
            sync = self._protocol_session_sync.get(session_id)
        if entry is None:
            raise ProtocolError(f"Protocol session {session_id!r} is no longer active")
        session = entry[0]
        if sync is not None:
            sync.acquire_borrow(session, session_id, request_stop=request_stop, timeout_s=timeout_s)
        try:
            yield session
        finally:
            detached_watch: Any | None = None
            if mutating:
                detached_watch = _pop_session_dynamic_watch_provider(session)
            if sync is not None:
                sync.release_borrow()
            if mutating:
                self._notify_protocol_session_mutated(
                    session_id,
                    detached_watch=detached_watch,
                )

    def _notify_protocol_session_mutated(
        self,
        session_id: str,
        *,
        detached_watch: object | None = None,
    ) -> None:
        on_disc = getattr(detached_watch, "on_bus_disconnected", None)
        if callable(on_disc):
            with contextlib.suppress(Exception):
                on_disc()
        wm = getattr(self, "watch_manager", None)
        if wm is not None:
            with contextlib.suppress(Exception):
                wm.on_protocol_session_mutated(session_id, notified_provider=detached_watch)
        for cb in tuple(self._protocol_watch_mutated_callbacks):
            with contextlib.suppress(Exception):
                cb(session_id)

    def _clear_connect_state(self) -> None:
        self._primary_protocol_connecting_gen = None
        self._primary_protocol_connect_worker = None
        self._primary_protocol_connect_stop = None
        self._primary_protocol_connect_origin = None

    def _stop_primary_protocol_session(self) -> bool:
        was_primary = False
        if self._primary_protocol_connect_stop is not None:
            was_primary = True
            self._primary_protocol_connect_stop.set()
            worker = self._primary_protocol_connect_worker
            if worker is not None and worker.is_alive():
                self._retire_previous_worker(worker, was_demo=False)
            self._clear_connect_state()
        sid = self._primary_protocol_session_id
        if sid is not None:
            was_primary = True
            self._primary_protocol_session_id = None
            self._detach_protocol_session_internal(sid)
        self._clear_primary_protocol_metadata()
        self.history.set_gap_threshold(0.5)
        return was_primary

    def _clear_primary_protocol_metadata(self) -> None:
        self._primary_protocol_target_id = ""
        self._primary_protocol_target_name = ""
        self._primary_protocol_protocol_id = ""
        self._primary_protocol_transport_hint = ""

    def _prepare_primary_session_params(
        self,
        session: ProtocolSession,
        stop_ev: threading.Event,
    ) -> EcuInfo | None:
        return prepare_primary_session_params(session, stop_ev, log=self.log)

    def _run_primary_protocol_worker(  # noqa: PLR0913
        self,
        *,
        sid: str,
        gen: int,
        target: DiagnosticTargetSpec,
        transport_cfg: TransportConfig,
        session_opts: dict[str, Any],
        stop_ev: threading.Event,
        sync: _ProtocolSessionSync,
        port: ProducerPort,
        interval: float,
        uses_controller_logger_def: bool = True,
    ) -> None:
        lock_held = False
        conn: TransportConnection | None = None
        session: ProtocolSession | None = None
        exit_detail: str | None = None
        exit_error_kind = ""
        stage = "transport_open"
        try:
            if not _acquire_protocol_session_lock(stop_ev):
                return
            lock_held = True
            conn = self.transport_registry.open(transport_cfg)
            if stop_ev.is_set():
                return
            stage = "session_open"
            session = self.protocol_registry.create_session(
                target.protocol_id, conn, **session_opts
            )
            session.open()
            if stop_ev.is_set():
                return
            stage = "ecu_init"
            ecu_info = self._prepare_primary_session_params(session, stop_ev)
            if stop_ev.is_set():
                return
            channel_defs = tuple(session.channel_defs())
            port.post(
                ProtocolTargetReady(
                    generation=gen,
                    session_id=sid,
                    target_id=target.target_id,
                    display_name=target.name,
                    protocol_id=target.protocol_id,
                    transport_hint=target.transport_hint,
                    connection=conn,
                    session=session,
                    stop_event=stop_ev,
                    worker=threading.current_thread(),
                    port=port,
                    ecu_info=ecu_info,
                    poll_interval_s=interval,
                    sync=sync,
                    channel_defs=channel_defs,
                    uses_controller_logger_def=uses_controller_logger_def,
                )
            )
            stage = "poll"
            run_protocol_poll_loop(
                session=session,
                stop_ev=stop_ev,
                sync=sync,
                port=port,
                interval=interval,
                clock=self.clock.monotonic,
                poll_timeout_s=_MAX_POLL_TIMEOUT_S,
                on_cycle_measured=lambda dt: self._record_protocol_cycle_duration(sid, dt),
                on_poll_error=lambda exc, attempt, limit: self.log.warning(
                    "primary protocol session %s transient poll error (%d/%d): %s",
                    sid,
                    attempt,
                    limit,
                    exc,
                ),
            )
        except Exception as exc:  # noqa: BLE001
            if not stop_ev.is_set():
                exit_detail = str(exc) or type(exc).__name__
                exit_error_kind = classify_source_error(exc, detail=exit_detail, stage=stage)
                self.log.warning("primary protocol session %s failed: %s", sid, exc)
        finally:
            sync.begin_close(session, wait_for_borrow=True, timeout_s=2.0)
            _cleanup_session_and_connection(session, conn, clear_watch=True)
            if lock_held:
                _PCAN_SESSION.release()
            port.post(WorkerExited(self.clock.monotonic(), exit_detail, exit_error_kind))

    def _validate_start_protocol_target(
        self,
        target: DiagnosticTargetSpec,
        *,
        channel: str,
        provider_id: str,
        interface: str,
    ) -> tuple[bool, str, str, str]:
        if self.bus_exclusive_active:
            err = "Cannot start diagnostic polling while an exclusive bus operation is active."
            self._emit_notice(kind="protocol", severity="warning", detail=err)
            return False, "", "", ""
        norm_prov = (provider_id or "python-can").strip().lower()
        norm_iface = (interface or "pcan").strip().lower()
        ok_t, err_t, _proto_hint = self.validate_protocol_target_transport(
            target, norm_prov, norm_iface
        )
        if not ok_t:
            if self.source_is_active():
                self._emit_notice(kind="protocol", severity="error", detail=err_t)
            else:
                self.set_source_status("error", err_t)
            return False, "", "", ""
        stripped_ch = channel.strip()
        if not stripped_ch:
            self.set_source_status("error", f"{norm_prov}/{norm_iface} channel is empty")
            return False, "", "", ""
        if not self._check_external_bus_conflict_for_start(
            norm_prov, stripped_ch, notice_kind="protocol"
        ):
            return False, "", "", ""
        return True, norm_prov, norm_iface, stripped_ch

    def start_protocol_target(  # noqa: PLR0913
        self,
        target: DiagnosticTargetSpec,
        *,
        channel: str,
        provider_id: str = "python-can",
        interface: str = "pcan",
        bitrate: int | None = None,
        reset_channel: bool | None = None,
        transport_options: dict[str, object] | None = None,
        poll_interval_s: float = 0.05,
        on_stop_recording: Callable[[], None] | None = None,
        on_clear_player: Callable[[], None] | None = None,
        on_new_model: Callable[[], None] | None = None,
    ) -> bool:
        """Start a first-class live ``ProtocolSession`` for ``target`` asynchronously."""
        ok, norm_prov, norm_iface, stripped_ch = self._validate_start_protocol_target(
            target, channel=channel, provider_id=provider_id, interface=interface
        )
        if not ok:
            return False

        self.stop_source(on_stop_recording=on_stop_recording, on_clear_player=on_clear_player)
        if bitrate is not None and int(bitrate) > 0:
            self.bitrate = int(bitrate)
        if on_new_model is not None:
            on_new_model()
        else:
            self.new_model()

        self.transport_provider = norm_prov
        self.transport_interface = norm_iface
        self.pcan_channel = stripped_ch
        self.pcan_listen_only = False
        self.transport_options = dict(transport_options) if transport_options is not None else {}
        if reset_channel is not None:
            self.reset_channel = bool(reset_channel)

        self._protocol_seq += 1
        seq = self._protocol_seq
        sid = f"proto-{seq}"
        gen = self.generation
        origin = Origin("protocol", seq, gen)
        port = self.inbox.producer(origin)
        stop_ev = threading.Event()
        sync = _ProtocolSessionSync()
        interval = max(0.01, float(poll_interval_s))

        transport_cfg = build_target_transport_config(
            target,
            provider_id=norm_prov,
            interface=norm_iface,
            channel=stripped_ch,
            bitrate=self.bitrate,
            reset_channel=self.reset_channel,
            transport_options=self.transport_options,
        )
        session_opts: dict[str, Any] = dict(target.protocol_options or {})
        uses_controller_logger_def = "logger_def" not in session_opts
        if target.protocol_id.strip().lower() == "ssm":
            if uses_controller_logger_def and self._logger_xml_def is not None:
                session_opts["logger_def"] = self._logger_xml_def
            if "unit_system" not in session_opts:
                session_opts["unit_system"] = dashboard_units.normalize_unit_system(
                    getattr(self.settings, "unit_system", dashboard_units.DEFAULT_UNIT_SYSTEM)
                )

        self._primary_protocol_connecting_gen = gen
        self._primary_protocol_connect_stop = stop_ev
        self._primary_protocol_connect_origin = origin
        self._primary_protocol_target_id = target.target_id
        self._primary_protocol_target_name = target.name
        self._primary_protocol_protocol_id = target.protocol_id
        self._primary_protocol_transport_hint = target.transport_hint
        self._last_protocol_target_id = target.target_id

        if isinstance(self.thread_factory, type) and issubclass(
            self.thread_factory, threading.Thread
        ):
            self._pending_resources.add(origin)

        worker = self.thread_factory(
            target=self._run_primary_protocol_worker,
            kwargs={
                "sid": sid,
                "gen": gen,
                "target": target,
                "transport_cfg": transport_cfg,
                "session_opts": session_opts,
                "stop_ev": stop_ev,
                "sync": sync,
                "port": port,
                "interval": interval,
                "uses_controller_logger_def": uses_controller_logger_def,
            },
            daemon=True,
            name=f"proto-live-{sid}",
        )
        self._primary_protocol_connect_worker = worker
        self.set_source_status("connecting", f"Connecting to {target.name}...")
        source_analytics.start_protocol_source_session(
            self, transport=norm_prov, protocol_id=target.protocol_id
        )
        worker.start()
        return True

    def _handle_protocol_target_ready(
        self,
        envelope: Envelope,
        event: ProtocolTargetReady,
    ) -> bool:
        if event.generation != self.generation:
            return False
        sid = event.session_id
        session = cast("ProtocolSession", event.session)
        conn = cast("TransportConnection", event.connection)
        sync = cast("_ProtocolSessionSync", event.sync)
        ecu_info = cast("EcuInfo | None", event.ecu_info)

        self._clear_connect_state()
        ch_defs = self._reconcile_ready_session_logger_def(
            session,
            tuple(event.channel_defs),
            uses_controller_logger_def=event.uses_controller_logger_def,
        )
        self._protocol_keys[sid] = set()
        self._protocol_logparams[sid] = set()
        self._protocol_by_origin[envelope.origin] = sid
        self._protocol_owned_connections[sid] = conn
        self._protocol_session_meta[sid] = ProtocolSessionMeta(
            session_id=sid,
            target_id=event.target_id,
            display_name=event.display_name,
            protocol_id=event.protocol_id,
            transport_hint=event.transport_hint,
            is_primary=True,
            ecu_info=ecu_info,
            poll_interval_s=event.poll_interval_s,
            channel_defs=ch_defs,
            uses_controller_logger_def=event.uses_controller_logger_def,
        )
        with self._protocol_sessions_lock:
            self._protocol_session_sync[sid] = sync
            self._protocol_sessions[sid] = (
                session,
                event.stop_event,
                event.worker,
                event.port,
                envelope.origin,
            )
        self._primary_protocol_session_id = sid
        self.set_primary_source("none", "", persist=True)
        self._register_protocol_channel_defs(ch_defs, session_id=sid)
        self.model.clock = FrameClock(envelope.accepted_at)
        self.history.set_gap_threshold(self.protocol_gap_threshold_s())
        if self._disconnect_emitted_gen == self.generation:
            self._disconnect_emitted_gen = -1
        self.set_source_status("connected", f"{event.display_name} ({event.protocol_id})")
        source_analytics.mark_protocol_source_connected(self, protocol_id=event.protocol_id)
        return False

    def _finalize_primary_protocol_exit(
        self, envelope: Envelope, event: WorkerExited, *, during_connect: bool = False
    ) -> None:
        detail = str(event.detail or "").strip()
        source_analytics.record_protocol_exit_analytics(
            self, detail=detail, error_kind=event.error_kind, during_connect=during_connect
        )
        self.stop_recording()
        self._clear_primary_protocol_metadata()
        prev_gen = self.generation
        self.generation += 1
        self.history.set_gap_threshold(0.5)
        if detail:
            self.set_source_status("error", detail)
            self._emit_notice(
                origin_sequence=envelope.sequence,
                origin=envelope.origin,
                kind="protocol",
                severity="error",
                detail=f"Protocol polling failed: {detail}",
            )
        elif self.source_state not in {"stopped", "error"}:
            self.set_source_status("stopped", "protocol session stopped")
        if self._disconnect_emitted_gen != prev_gen:
            self._disconnect_emitted_gen = prev_gen
            self.emit_bus_lifecycle("disconnected")
        for cb in tuple(self._source_stop_callbacks):
            with contextlib.suppress(Exception):
                cb()

    def _handle_protocol_worker_exited(self, envelope: Envelope, event: WorkerExited) -> bool:
        self._pending_resources.discard(envelope.origin)
        if (
            self._primary_protocol_connect_origin is not None
            and envelope.origin == self._primary_protocol_connect_origin
            and envelope.origin.generation == self.generation
        ):
            self._clear_connect_state()
            self._finalize_primary_protocol_exit(envelope, event, during_connect=True)
            return False
        sid = self._protocol_by_origin.get(envelope.origin)
        if sid is None:
            return False
        was_primary = sid == self._primary_protocol_session_id
        self._detach_protocol_session_internal(sid)
        if was_primary:
            self._finalize_primary_protocol_exit(envelope, event)
        elif detail := str(event.detail or "").strip():
            self._emit_notice(
                origin_sequence=envelope.sequence,
                origin=envelope.origin,
                kind="protocol",
                severity="warning",
                detail=f"Protocol session {sid} stopped: {detail}",
            )
        return False

    def _handle_protocol_sample_envelope(self, envelope: Envelope, event: ProtocolSample) -> bool:
        sid = self._protocol_by_origin.get(envelope.origin)
        if sid is None:
            return False
        with self._protocol_sessions_lock:
            entry = self._protocol_sessions.get(sid)
        resolved_event, extra_defs = resolve_protocol_sample_for_ingest(
            entry[0] if entry is not None else None,
            event,
            known_keys=self._protocol_keys.get(sid, set()),
            known_logparams=self._protocol_logparams.get(sid, set()),
        )
        if resolved_event is None:
            return False
        event = resolved_event
        if sid == self._primary_protocol_session_id:
            target_thr = self.protocol_gap_threshold_s()
            cur_thr = self.history.gap_threshold
            if target_thr > cur_thr or (cur_thr - target_thr) >= _GAP_THRESHOLD_DOWN_HYSTERESIS_S:
                self.history.set_gap_threshold(target_thr)
        return self.ingest_protocol_sample(
            event,
            channels=extra_defs,
            session_id=sid,
            now=envelope.accepted_at,
        )

    def _handle_protocol_notice_envelope(
        self,
        envelope: Envelope,
        event: ProtocolNotice,
    ) -> bool:
        if self._protocol_by_origin.get(envelope.origin) is None:
            return False
        detail = str(event.detail or "").strip()
        if detail:
            self._emit_notice(
                origin_sequence=envelope.sequence,
                origin=envelope.origin,
                kind="protocol",
                severity=event.severity,
                detail=detail,
            )
        return False

    def _handle_protocol_live_envelope(self, envelope: Envelope) -> bool:
        event = envelope.event
        if isinstance(event, ProtocolTargetReady):
            return self._handle_protocol_target_ready(envelope, event)
        if isinstance(event, WorkerExited):
            return self._handle_protocol_worker_exited(envelope, event)
        if isinstance(event, ProtocolSample):
            return self._handle_protocol_sample_envelope(envelope, event)
        if isinstance(event, ProtocolNotice):
            return self._handle_protocol_notice_envelope(envelope, event)
        return False
