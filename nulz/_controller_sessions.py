"""External sensor attachments, diagnostic protocol sessions, CAN taps, and logger.xml."""

from __future__ import annotations

import threading
from typing import TYPE_CHECKING

from nulz._controller_logger_xml import _ControllerLoggerXmlMixin
from nulz._protocol_live_helpers import (
    ProtocolSessionMeta,
    _cleanup_session_and_connection,
    _pop_session_dynamic_watch_provider,
    _ProtocolSessionSync,
    run_protocol_poll_loop,
    signal_session_detach,
)
from nulz.inbox import Origin, ProducerPort, WorkerExited
from nulz.transport import (
    ExternalChannelDef,
    ExternalSensorConnection,
    ExternalSensorSample,
    TransportConfig,
)
from nulz.transport.external_sensors import (
    make_external_label,
    sanitize_external_key,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence

    from nulz.model import FrameRecord
    from nulz.protocols import (
        ProtocolParameter,
        ProtocolSample,
        ProtocolSession,
    )
    from nulz.transport.base import TransportConnection


class _ControllerSessionsMixin(_ControllerLoggerXmlMixin):
    """Auxiliary external sensor and diagnostic protocol session lifecycle management."""

    def external_sensor_channels(self) -> tuple[ExternalChannelDef, ...]:
        """Return currently registered external sensor channel definitions."""
        return tuple(self._external_channel_defs.values())

    def active_external_sensors(self) -> tuple[str, ...]:
        """Return IDs of currently attached auxiliary external sensors."""
        return tuple(self._external_sensors.keys())

    def _rebuild_external_runtime(self) -> None:
        self.sync_workspace_runtime()
        self.data_epoch += 1

    def _register_external_channel_defs(
        self,
        channels: tuple[ExternalChannelDef, ...] | list[ExternalChannelDef],
        *,
        sensor_id: str | None = None,
    ) -> bool:
        changed = False
        for ch in channels:
            if sensor_id is not None:
                self._external_sensor_keys.setdefault(sensor_id, set()).add(ch.key)
            if self._external_channel_defs.get(ch.key) != ch:
                self._external_channel_defs[ch.key] = ch
                changed = True
        if changed:
            self._rebuild_external_runtime()
        return changed

    def _open_external_connection(
        self,
        config: TransportConfig,
        connection: ExternalSensorConnection | None,
    ) -> ExternalSensorConnection:
        if connection is None:
            conn_obj = self.transport_registry.open(config)
            if not isinstance(conn_obj, ExternalSensorConnection):
                conn_obj.close()
                raise TypeError("attach_external_sensor requires an ExternalSensorConnection")
            return conn_obj
        if not connection.is_open:
            connection.open()
        return connection

    def _spawn_external_poll_thread(
        self,
        sid: str,
        conn: ExternalSensorConnection,
        stop_ev: threading.Event,
        port: ProducerPort,
    ) -> threading.Thread:
        def _poll_loop() -> None:
            try:
                while not stop_ev.is_set():
                    samples = conn.poll_samples(timeout_s=0.05)
                    for sample in samples:
                        port.post(sample)
            except Exception as exc:  # noqa: BLE001
                if not stop_ev.is_set():
                    self.log.warning("external sensor %s failed: %s", sid, exc)
                    try:
                        conn.close()
                    except Exception:
                        self.log.debug("external sensor %s close failed", sid, exc_info=True)
                    port.post(WorkerExited(at=self.clock.monotonic(), detail=str(exc)))

        worker = self.thread_factory(
            target=_poll_loop,
            daemon=True,
            name=f"ext-sensor-{sid}",
        )
        worker.start()
        return worker

    def attach_external_sensor(
        self,
        config: TransportConfig,
        *,
        sensor_id: str | None = None,
        connection: ExternalSensorConnection | None = None,
        start_thread: bool = True,
    ) -> str:
        """Attach an auxiliary wideband/GPS/UDP sensor onto the shared session timeline."""
        if sensor_id is not None:
            sid = sensor_id.strip()
            if not sid:
                raise ValueError("sensor_id cannot be empty")
        else:
            sid = f"ext-{self._external_sensor_seq + 1}"

        if sid in self._external_sensors:
            self.detach_external_sensor(sid)

        conn = self._open_external_connection(config, connection)
        self._external_sensor_seq += 1
        seq = self._external_sensor_seq
        stop_ev = threading.Event()
        worker: threading.Thread | None = None
        port: ProducerPort | None = None
        origin: Origin | None = None
        eff_iface = (conn.config.interface or config.interface or "").strip().lower()
        try:
            self._external_sensor_keys[sid] = set()
            if start_thread and eff_iface != "aem_xseries_can":
                origin = Origin("external", seq, self.generation)
                port = self.inbox.producer(origin)
                self._external_sensor_by_origin[origin] = sid
                worker = self._spawn_external_poll_thread(sid, conn, stop_ev, port)
            self._register_external_channel_defs(conn.channel_defs(), sensor_id=sid)
        except Exception:
            if worker is not None:
                stop_ev.set()
            if origin is not None:
                self._external_sensor_by_origin.pop(origin, None)
            self._external_sensor_keys.pop(sid, None)
            try:
                conn.close()
            except Exception:
                self.log.debug("external sensor cleanup close failed", exc_info=True)
            raise

        self._external_sensors[sid] = (conn, stop_ev, worker, port, origin)
        return sid

    def _rebuild_external_defs_after_detach(
        self,
        removed_keys: set[str],
    ) -> None:
        still_owned_keys: set[str] = set()
        rebuilt_defs: dict[str, ExternalChannelDef] = {}
        for other_sid, (other_conn, _ev, _th, _p, _orig) in self._external_sensors.items():
            for ch in other_conn.channel_defs():
                rebuilt_defs[ch.key] = ch
                still_owned_keys.add(ch.key)
            for k in self._external_sensor_keys.get(other_sid, ()):
                still_owned_keys.add(k)
                if k not in rebuilt_defs and k in self._external_channel_defs:
                    rebuilt_defs[k] = self._external_channel_defs[k]
        stale_keys = removed_keys - still_owned_keys
        if stale_keys:
            self.model.clear_external_values(stale_keys)
        if not self._external_sensors:
            self._external_channel_defs.clear()
            self.model.clear_external_values()
        else:
            self._external_channel_defs = rebuilt_defs

    def detach_external_sensor(self, sensor_id: str) -> bool:
        entry = self._external_sensors.pop(sensor_id, None)
        if entry is None:
            return False
        conn, stop_ev, worker, port, origin = entry
        stop_ev.set()
        if port is not None:
            port.seal_frames()
        if origin is not None:
            self._external_sensor_by_origin.pop(origin, None)
        try:
            conn.close()
        except Exception:
            self.log.debug("external sensor %s close failed", sensor_id, exc_info=True)
        if worker is not None and worker.is_alive() and worker is not threading.current_thread():
            worker.join(timeout=0.5)

        removed_keys = self._external_sensor_keys.pop(sensor_id, set())
        for ch in conn.channel_defs():
            removed_keys.add(ch.key)

        self._rebuild_external_defs_after_detach(removed_keys)
        self._rebuild_external_runtime()
        return True

    def stop_all_external_sensors(self) -> None:
        for sid in list(self._external_sensors.keys()):
            self.detach_external_sensor(sid)

    def protocol_channels(self) -> tuple[ProtocolParameter, ...]:
        """Return currently registered diagnostic protocol channel definitions."""
        return tuple(self._protocol_channel_defs.values())

    def _init_can_protocol_taps_state(self) -> None:
        self._can_protocol_taps = {}
        self._can_tap_frame_counts = {}
        self._can_tap_last_seen_monotonic = {}

    def _reset_can_tap_stats(self) -> None:
        self._can_tap_frame_counts.clear()
        self._can_tap_last_seen_monotonic.clear()

    def active_protocol_sessions(self) -> tuple[str, ...]:
        """Return IDs of currently attached diagnostic protocol polling sessions."""
        return tuple(self._protocol_sessions.keys())

    def active_can_protocol_taps(self) -> tuple[str, ...]:
        """Return IDs of currently registered passive live-CAN protocol taps."""
        return tuple(self._can_protocol_taps.keys())

    def can_protocol_tap_stats(self, tap_id: str) -> tuple[int, float | None]:
        """Return ``(decoded_frame_count, last_seen_monotonic)`` for a CAN protocol tap."""
        tid = str(tap_id).strip()
        return (
            self._can_tap_frame_counts.get(tid, 0),
            self._can_tap_last_seen_monotonic.get(tid),
        )

    def _has_active_initialized_protocol_session(self) -> bool:
        with self._protocol_sessions_lock:
            sessions = tuple(entry[0] for entry in self._protocol_sessions.values())
        for sess in sessions:
            if getattr(sess, "requires_init_discovery", False):
                if getattr(sess, "init_info", None) is not None or bool(sess.channel_defs()):
                    return True
            else:
                return True
        return False

    def _register_protocol_channel_defs(
        self,
        channels: tuple[ProtocolParameter, ...] | list[ProtocolParameter],
        *,
        session_id: str | None = None,
    ) -> bool:
        changed = False
        for ch in channels:
            if session_id is not None:
                self._protocol_keys.setdefault(session_id, set()).add(ch.key)
                if ch.logparam is not None and ch.logparam:
                    self._protocol_logparams.setdefault(session_id, set()).add(ch.logparam)
            if self._protocol_channel_defs.get(ch.key) != ch:
                self._protocol_channel_defs[ch.key] = ch
                changed = True
        if session_id is not None and self._has_active_initialized_protocol_session():
            before = self._protocol_channel_defs
            self._rebuild_protocol_channel_defs()
            if self._protocol_channel_defs != before:
                changed = True
        if changed:
            self._rebuild_external_runtime()
        return changed

    def _rebuild_protocol_channel_defs(self, *, sync_offline_units: bool = True) -> None:
        include_offline = not self._has_active_initialized_protocol_session()
        if include_offline and sync_offline_units:
            self._sync_offline_logger_xml_units_if_needed()
        merged: dict[str, ProtocolParameter] = (
            dict(self._logger_xml_channel_defs) if include_offline else {}
        )
        for tap_defs in self._static_protocol_channel_defs.values():
            merged.update(tap_defs)
        merged.update(self._replay_channel_defs)
        with self._protocol_sessions_lock:
            session_items = tuple(self._protocol_sessions.items())
        for other_sid, (other_sess, _ev, _th, _p, _orig) in session_items:
            for ch in other_sess.channel_defs():
                merged[ch.key] = ch
            for k in self._protocol_keys.get(other_sid, ()):
                if k not in merged and k in self._protocol_channel_defs:
                    merged[k] = self._protocol_channel_defs[k]
        self._protocol_channel_defs = merged

    def _active_protocol_keys_and_logparams(
        self,
        *,
        exclude_tap_id: str | None = None,
    ) -> tuple[set[str], set[str]]:
        still_keys: set[str] = set()
        still_lps: set[str] = set()
        with self._protocol_sessions_lock:
            session_items = tuple(self._protocol_sessions.items())
        for other_sid, (other_sess, _ev, _th, _p, _orig) in session_items:
            for ch in other_sess.channel_defs():
                still_keys.add(ch.key)
                if ch.logparam is not None and ch.logparam:
                    still_lps.add(ch.logparam)
            still_keys.update(self._protocol_keys.get(other_sid, ()))
            still_lps.update(self._protocol_logparams.get(other_sid, ()))
        for other_tid, defs in self._static_protocol_channel_defs.items():
            if other_tid == exclude_tap_id:
                continue
            for ch in defs.values():
                still_keys.add(ch.key)
                if ch.logparam is not None and ch.logparam:
                    still_lps.add(ch.logparam)
            still_keys.update(self._protocol_keys.get(other_tid, ()))
            still_lps.update(self._protocol_logparams.get(other_tid, ()))
        return still_keys, still_lps

    def _clear_stale_protocol_channels(
        self,
        removed_keys: set[str],
        removed_lps: set[str],
        *,
        exclude_tap_id: str | None = None,
        allow_full_clear: bool = True,
    ) -> None:
        still_keys, still_lps = self._active_protocol_keys_and_logparams(
            exclude_tap_id=exclude_tap_id
        )
        stale_keys = removed_keys - still_keys
        stale_lps = removed_lps - still_lps
        replay_active = self.player is not None or bool(self._replay_channel_defs)
        if (
            allow_full_clear
            and not self._protocol_sessions
            and not self._can_protocol_taps
            and not replay_active
        ):
            self.model.clear_protocol_values()
            return
        if stale_keys or stale_lps:
            if replay_active:
                replay_keys = set(self._replay_channel_defs.keys())
                replay_lps = set(self._replay_logparam_aliases.keys()) | {
                    ch.logparam
                    for ch in self._replay_channel_defs.values()
                    if ch.logparam is not None and ch.logparam
                }
                stale_keys -= replay_keys
                stale_lps -= replay_lps
            if stale_keys or stale_lps:
                self.model.clear_protocol_values(stale_keys, logparams=stale_lps)

    def register_can_protocol_tap(
        self,
        tap_id: str,
        decoder_fn: Callable[[FrameRecord, float], ProtocolSample | None],
        channels: Sequence[ProtocolParameter] = (),
    ) -> None:
        """Register a passive live-CAN protocol decoder (e.g. DBC) and persist its channels."""
        tid = str(tap_id).strip()
        if not tid:
            raise ValueError("tap_id cannot be empty")
        if not callable(decoder_fn):
            raise TypeError("decoder_fn must be callable")
        prev_defs = self._static_protocol_channel_defs.get(tid, {})
        prev_keys = set(self._protocol_keys.get(tid, ())) | set(prev_defs.keys())
        prev_lps = set(self._protocol_logparams.get(tid, ())) | {
            ch.logparam for ch in prev_defs.values() if ch.logparam is not None and ch.logparam
        }
        ch_tuple = tuple(channels)
        new_keys = {ch.key for ch in ch_tuple}
        new_lps = {ch.logparam for ch in ch_tuple if ch.logparam is not None and ch.logparam}
        self._can_protocol_taps[tid] = (decoder_fn, ch_tuple)
        self._can_tap_frame_counts.pop(tid, None)
        self._can_tap_last_seen_monotonic.pop(tid, None)
        self._static_protocol_channel_defs[tid] = {ch.key: ch for ch in ch_tuple}
        self._protocol_keys[tid] = new_keys
        self._protocol_logparams[tid] = new_lps

        dropped_keys = prev_keys - new_keys
        dropped_lps = prev_lps - new_lps
        if dropped_keys or dropped_lps:
            self._clear_stale_protocol_channels(
                dropped_keys,
                dropped_lps,
                exclude_tap_id=tid,
                allow_full_clear=False,
            )
            self.data_epoch += 1

        self._rebuild_protocol_channel_defs()
        self._rebuild_external_runtime()

    def unregister_can_protocol_tap(self, tap_id: str) -> bool:
        """Remove a passive live-CAN protocol tap, clearing its catalog channels and live values."""
        tid = str(tap_id).strip()
        existed = (
            tid in self._can_protocol_taps
            or tid in self._static_protocol_channel_defs
            or tid in self._protocol_keys
        )
        self._can_protocol_taps.pop(tid, None)
        self._can_tap_frame_counts.pop(tid, None)
        self._can_tap_last_seen_monotonic.pop(tid, None)
        removed_defs = self._static_protocol_channel_defs.pop(tid, {})
        removed_keys = self._protocol_keys.pop(tid, set())
        removed_lps = self._protocol_logparams.pop(tid, set())
        for ch in removed_defs.values():
            removed_keys.add(ch.key)
            if ch.logparam is not None and ch.logparam:
                removed_lps.add(ch.logparam)
        if not existed:
            return False

        self._clear_stale_protocol_channels(removed_keys, removed_lps)
        self._rebuild_protocol_channel_defs()
        self._rebuild_external_runtime()
        self.data_epoch += 1
        return True

    def _make_protocol_poll_thread(  # noqa: PLR0913
        self,
        sid: str,
        session: ProtocolSession,
        *,
        stop_ev: threading.Event,
        sync: _ProtocolSessionSync,
        owned_conn: TransportConnection | None,
        port: ProducerPort,
        interval: float,
    ) -> threading.Thread:
        def _poll_loop() -> None:
            exit_detail: str | None = None
            try:
                run_protocol_poll_loop(
                    session=session,
                    stop_ev=stop_ev,
                    sync=sync,
                    port=port,
                    interval=interval,
                    clock=self.clock.monotonic,
                    poll_timeout_s=0.35,
                    on_poll_error=lambda exc, attempt, limit: self.log.warning(
                        "protocol session %s transient poll error (%d/%d): %s",
                        sid,
                        attempt,
                        limit,
                        exc,
                    ),
                )
            except Exception as exc:  # noqa: BLE001
                if not stop_ev.is_set():
                    exit_detail = str(exc)
                    self.log.warning("protocol session %s failed: %s", sid, exc)
            finally:
                sync.begin_close(session, wait_for_borrow=True, timeout_s=2.0)
                _cleanup_session_and_connection(session, owned_conn, clear_watch=True)
                port.post(WorkerExited(at=self.clock.monotonic(), detail=exit_detail))

        return self.thread_factory(
            target=_poll_loop,
            daemon=True,
            name=f"proto-{sid}",
        )

    def _cleanup_failed_protocol_attach(
        self,
        sid: str,
        session: ProtocolSession,
        owned_conn: TransportConnection | None,
        stop_ev: threading.Event,
        origin: Origin | None,
    ) -> None:
        with self._protocol_sessions_lock:
            self._protocol_sessions.pop(sid, None)
            self._protocol_session_sync.pop(sid, None)
        self._protocol_owned_connections.pop(sid, None)
        self._protocol_session_meta.pop(sid, None)
        stop_ev.set()
        if origin is not None:
            self._protocol_by_origin.pop(origin, None)
            self._pending_resources.discard(origin)
        self._protocol_keys.pop(sid, None)
        self._protocol_logparams.pop(sid, None)
        self._rebuild_protocol_channel_defs()
        self._rebuild_external_runtime()
        _cleanup_session_and_connection(session, owned_conn, clear_watch=False)

    def _resolve_attach_session_id(self, session_id: str | None) -> str:
        if session_id is None:
            return f"proto-{self._protocol_seq + 1}"
        sid = session_id.strip()
        if not sid:
            raise ValueError("session_id cannot be empty")
        return sid

    def attach_protocol_session(  # noqa: PLR0913
        self,
        session: ProtocolSession,
        *,
        session_id: str | None = None,
        start_thread: bool = True,
        poll_interval_s: float = 0.05,
        owned_connection: TransportConnection | None = None,
        meta: ProtocolSessionMeta | None = None,
    ) -> str:
        """Attach an OBD-II / UDS / plugin protocol polling session onto the live timeline."""
        sid = self._resolve_attach_session_id(session_id)
        with self._protocol_sessions_lock:
            has_existing = sid in self._protocol_sessions
        if has_existing:
            self.detach_protocol_session(sid)
        if not session.is_open:
            session.open()

        self._protocol_seq += 1
        seq = self._protocol_seq
        stop_ev = threading.Event()
        sync = _ProtocolSessionSync()
        worker: threading.Thread | None = None
        port: ProducerPort | None = None
        origin: Origin | None = None
        interval = max(0.005, float(poll_interval_s))
        try:
            self._protocol_keys[sid] = set()
            self._protocol_logparams[sid] = set()
            ch_defs = tuple(session.channel_defs())
            if owned_connection is not None:
                self._protocol_owned_connections[sid] = owned_connection
            if meta is not None:
                if not meta.channel_defs:
                    meta.channel_defs = ch_defs
                self._protocol_session_meta[sid] = meta
            if start_thread:
                origin = Origin("protocol", seq, self.generation)
                port = self.inbox.producer(origin)
                self._protocol_by_origin[origin] = sid
                if isinstance(self.thread_factory, type) and issubclass(
                    self.thread_factory, threading.Thread
                ):
                    self._pending_resources.add(origin)
                worker = self._make_protocol_poll_thread(
                    sid,
                    session,
                    stop_ev=stop_ev,
                    sync=sync,
                    owned_conn=owned_connection,
                    port=port,
                    interval=interval,
                )
            with self._protocol_sessions_lock:
                self._protocol_session_sync[sid] = sync
                self._protocol_sessions[sid] = (session, stop_ev, worker, port, origin)
            self._register_protocol_channel_defs(ch_defs, session_id=sid)
            if worker is not None:
                worker.start()
        except Exception:
            self._cleanup_failed_protocol_attach(sid, session, owned_connection, stop_ev, origin)
            raise

        return sid

    def detach_protocol_session(self, session_id: str) -> bool:
        with self._protocol_sessions_lock:
            present = session_id in self._protocol_sessions
        if not present:
            return False
        if session_id == self._primary_protocol_session_id:
            self.stop_source()
            return True
        return self._detach_protocol_session_internal(session_id)

    def _detach_protocol_session_internal(self, session_id: str) -> bool:
        with self._protocol_sessions_lock:
            entry = self._protocol_sessions.pop(session_id, None)
            sync = self._protocol_session_sync.pop(session_id, None)
        if entry is None:
            return False
        session, stop_ev, worker, port, origin = entry
        owned_conn = self._protocol_owned_connections.pop(session_id, None)
        meta = self._protocol_session_meta.pop(session_id, None)
        if self._primary_protocol_session_id == session_id:
            self._primary_protocol_session_id = None
        stop_ev.set()
        if port is not None:
            port.seal_frames()
        if origin is not None:
            self._protocol_by_origin.pop(origin, None)
        worker_alive = (
            worker is not None and worker.is_alive() and worker is not threading.current_thread()
        )
        # Claim exclusive watch-provider teardown ownership before retiring the worker
        # so the retired thread never races with UI-thread clear(None) or a new connection.
        detached_watch = _pop_session_dynamic_watch_provider(session) if worker_alive else None
        signal_session_detach(sync, session, wait_for_borrow=not worker_alive, timeout_s=2.0)
        if worker_alive:
            self._retire_previous_worker(worker, was_demo=False)
        else:
            _cleanup_session_and_connection(session, owned_conn, clear_watch=True)

        wm = getattr(self, "watch_manager", None)
        if wm is not None:
            wm.on_protocol_session_detached(
                session_id,
                detached_provider=detached_watch,
                provider_cleanup_delegated=not worker_alive or detached_watch is None,
            )

        removed_keys = self._protocol_keys.pop(session_id, set())
        removed_lps = self._protocol_logparams.pop(session_id, set())
        cached_defs = meta.channel_defs if meta is not None else ()
        for ch in cached_defs:
            removed_keys.add(ch.key)
            if ch.logparam is not None and ch.logparam:
                removed_lps.add(ch.logparam)

        self._clear_stale_protocol_channels(removed_keys, removed_lps)
        self._rebuild_protocol_channel_defs()
        self._rebuild_external_runtime()
        self.data_epoch += 1
        return True

    def stop_all_protocol_sessions(self) -> None:
        with self._protocol_sessions_lock:
            sids = list(self._protocol_sessions.keys())
        for sid in sids:
            self.detach_protocol_session(sid)

    def ingest_protocol_sample(  # noqa: PLR0913
        self,
        sample: ProtocolSample,
        *,
        channels: tuple[ProtocolParameter, ...] = (),
        session_id: str | None = None,
        now: float | None = None,
        record: bool = True,
        emit_snapshot: bool = True,
    ) -> bool:
        """Merge one diagnostic protocol sample onto the live model, timeline, and tracker."""
        if self.player is not None or self.replay_loading is not None:
            return False
        ts = self.clock.monotonic() if now is None else float(now)
        if not sample.values and not sample.logparam_values:
            return False
        if channels:
            self._register_protocol_channel_defs(channels, session_id=session_id)
        sample_ts = getattr(sample, "timestamp", None)
        updated = self.model.ingest_protocol_sample(
            sample.values,
            timestamp=sample_ts if isinstance(sample_ts, (int, float)) else ts,
            received_monotonic=ts,
            logparam_values=sample.logparam_values,
            record_snapshot=emit_snapshot,
        )
        if updated and emit_snapshot:
            self._record_live_sample(ts)
            if (
                record
                and self.recorder is not None
                and not self.demo_source
                and (self.has_primary_protocol_session() or self.source_state != "connected")
            ):
                self.record_snapshot(None, ts)
        return updated

    def ingest_external_sample(
        self,
        sample: ExternalSensorSample,
        *,
        channels: tuple[ExternalChannelDef, ...] = (),
        sensor_id: str | None = None,
        now: float | None = None,
    ) -> bool:
        """Merge one external sensor sample onto the live model, timeline, and active recording."""
        ts = self.clock.monotonic() if now is None else float(now)
        normalized_values: dict[str, float] = {}
        for raw_key, raw_val in sample.values.items():
            try:
                ext_key = sanitize_external_key(raw_key)
            except ValueError:
                continue
            normalized_values[ext_key] = raw_val
        if not normalized_values:
            return False
        inferred = list(channels)
        for key in normalized_values:
            if sensor_id is not None:
                self._external_sensor_keys.setdefault(sensor_id, set()).add(key)
            if key not in self._external_channel_defs and all(c.key != key for c in inferred):
                inferred.append(
                    ExternalChannelDef(
                        key=key,
                        label=make_external_label(key),
                        unit="",
                        digits=2,
                        group="External Sensors",
                    )
                )
        if inferred:
            self._register_external_channel_defs(inferred, sensor_id=sensor_id)
        sample_ts = getattr(sample, "timestamp", None)
        updated = self.model.ingest_external_sample(
            normalized_values,
            source_id=getattr(sample, "source_id", "") or (sensor_id or ""),
            timestamp=sample_ts if isinstance(sample_ts, (int, float)) else ts,
            received_monotonic=ts,
        )
        if updated:
            self._record_live_sample(ts)
        return updated
