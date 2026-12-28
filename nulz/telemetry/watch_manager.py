"""Layer 3 universal Dynamic Watch orchestration for CAN and protocol-backed providers."""

from __future__ import annotations

import contextlib
import threading
from dataclasses import replace
from typing import TYPE_CHECKING, Any, cast

from nulz_studio_sdk.dynamic_watch import (
    DynamicWatchProfileOption,
    canonical_watch_key,
    provider_ecu_profiles,
    provider_protocol_ids,
    provider_transport_mode,
)
from nulz_telemetry.dynamic import (
    DynamicSignalCatalog,
    DynamicSignalDef,
    DynamicWatchCapabilities,
    DynamicWatchPlan,
    DynamicWatchProvider,
    DynamicWatchStatus,
    pack_dynamic_groups,
)

from nulz._protocol_live_helpers import _pop_session_dynamic_watch_provider
from nulz.telemetry import channel_def_to_spec
from nulz.telemetry._watch_helpers import (
    ControllerCanWatchConnection,
    DynamicWatchRuntimeState,
    _accepts_kwarg,
    _extract_ecu_info_identity,
    _extract_rom_identity,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping, Sequence

    from nulz._controller_host import _ControllerHost
    from nulz.channels import ChannelSpec
    from nulz.diagnostics import DiagnosticTargetSpec
    from nulz.protocols import ProtocolSession


class DynamicWatchManager:
    """Orchestrates CAN-backed and protocol-backed ``DynamicWatchProvider`` lifecycles."""

    def __init__(self, controller: _ControllerHost) -> None:
        self._controller = controller
        self._lock = threading.RLock()
        self._op_lock = threading.Lock()
        self._active_provider_id: str = ""
        self._active_provider: DynamicWatchProvider | None = None
        self._active_plan: DynamicWatchPlan | None = None
        self._active_session_id: str | None = None
        self._active_ecu_identity: dict[str, Any] | None = None
        self._last_error: str = ""
        self._mid_recording_notice: str = ""
        self._revision: int = 0
        self._last_provider_rev: int = 0
        self._lifecycle_epoch: int = 0
        self._watch_purge_rev: int = 0
        self._last_purged_rev: int = 0
        self._ecu_identity_resolver: Callable[[], Mapping[str, Any]] | None = None

    def set_ecu_identity_resolver(
        self,
        resolver: Callable[[], Mapping[str, Any]] | None,
    ) -> None:
        """Attach an optional external identity resolver (e.g. active ROM session metadata)."""
        with self._lock:
            self._ecu_identity_resolver = resolver

    def providers(self) -> tuple[DynamicWatchProvider, ...]:
        reg = getattr(self._controller.plugin_host, "dynamic_watch", None)
        if reg is None:
            return ()
        return tuple(reg.providers())

    def has_providers(self) -> bool:
        return bool(self.providers())

    def get_provider(self, provider_id: str) -> DynamicWatchProvider | None:
        reg = getattr(self._controller.plugin_host, "dynamic_watch", None)
        if reg is None:
            return None
        return reg.get(provider_id)

    def list_profiles(self, provider_id: str) -> tuple[DynamicWatchProfileOption, ...]:
        prov = self.get_provider(provider_id)
        return provider_ecu_profiles(prov) if prov is not None else ()

    @property
    def revision(self) -> int:
        with self._lock:
            prov = self._active_provider
            if prov is not None:
                raw_rev = getattr(prov, "revision", None)
                if isinstance(raw_rev, int) and raw_rev != self._last_provider_rev:
                    self._last_provider_rev = raw_rev
                    self._revision += 1
            return self._revision

    def _merge_resolver_identity(self, merged: dict[str, Any], rom_session: object | None) -> None:
        if rom_session is not None:
            merged.update(_extract_rom_identity(rom_session))
            return
        with self._lock:
            resolver = self._ecu_identity_resolver
        if not callable(resolver):
            return
        with contextlib.suppress(Exception):
            raw_rom = resolver()
            for k, v in raw_rom.items():
                if str(k).strip() and v:
                    merged[str(k)] = v

    def resolve_ecu_identity(
        self,
        *,
        manual_identity: Mapping[str, Any] | None = None,
        rom_session: object | None = None,
    ) -> dict[str, Any]:
        """Resolve ECU identity: manual override -> active ProtocolSession EcuInfo -> ROM."""
        if manual_identity is not None and manual_identity:
            cleaned = {str(k): v for k, v in manual_identity.items() if str(k).strip() and v}
            if cleaned:
                return cleaned
        merged: dict[str, Any] = {}
        self._merge_resolver_identity(merged, rom_session)
        meta = self._controller.primary_protocol_meta()
        if meta is not None and meta.ecu_info is not None:
            merged.update(_extract_ecu_info_identity(meta.ecu_info))
            return merged
        for sid in self._controller.active_protocol_sessions():
            smeta = self._controller.protocol_session_meta(sid)
            if smeta is not None and smeta.ecu_info is not None:
                merged.update(_extract_ecu_info_identity(smeta.ecu_info))
                break
        return merged

    def active_protocol_session_for(
        self,
        provider: DynamicWatchProvider,
    ) -> tuple[str, ProtocolSession] | None:
        """Return ``(session_id, session)`` matching ``provider.protocol_ids`` if active."""
        wanted = set(provider_protocol_ids(provider))
        ctrl = self._controller
        with ctrl._protocol_sessions_lock:  # noqa: SLF001
            items = tuple(ctrl._protocol_sessions.items())  # noqa: SLF001
        primary_sid = ctrl._primary_protocol_session_id  # noqa: SLF001
        ordered = sorted(items, key=lambda pair: (0 if pair[0] == primary_sid else 1, pair[0]))
        for sid, entry in ordered:
            sess = entry[0]
            if not getattr(sess, "is_open", False):
                continue
            pid = str(getattr(sess, "protocol_id", "") or "").strip().lower()
            if not wanted or pid in wanted:
                return sid, sess
        return None

    def matching_live_target_for(
        self,
        provider: DynamicWatchProvider,
    ) -> DiagnosticTargetSpec | None:
        """Return the best ``DiagnosticTargetSpec`` to launch for a protocol watch provider."""
        if provider_transport_mode(provider) != "protocol":
            return None
        wanted = set(provider_protocol_ids(provider))
        for tgt in self._controller.live_polling_targets():
            pid = tgt.protocol_id.strip().lower()
            if not wanted or pid in wanted:
                return tgt
        return None

    def capabilities_for(
        self,
        provider_id: str,
        *,
        ecu_identity: Mapping[str, Any] | None = None,
    ) -> DynamicWatchCapabilities:
        prov = self.get_provider(provider_id)
        if prov is None:
            raise KeyError(f"Unknown dynamic watch provider: {provider_id!r}")
        caps_fn: Any = prov.capabilities
        eff_ident = self.resolve_ecu_identity(manual_identity=ecu_identity)
        if eff_ident and _accepts_kwarg(caps_fn, "ecu_identity"):
            return cast("DynamicWatchCapabilities", caps_fn(ecu_identity=eff_ident))
        return prov.capabilities()

    def catalog_for(
        self,
        provider_id: str,
        *,
        ecu_identity: Mapping[str, Any] | None = None,
        rom_session: object | None = None,
    ) -> DynamicSignalCatalog | None:
        prov = self.get_provider(provider_id)
        if prov is None:
            return None
        eff_ident = self.resolve_ecu_identity(
            manual_identity=ecu_identity,
            rom_session=rom_session,
        )
        return prov.catalog_for(eff_ident or None)

    def preview_plan(
        self,
        provider_id: str,
        signals: Sequence[DynamicSignalDef],
        *,
        divider: int = 1,
        ecu_identity: Mapping[str, Any] | None = None,
    ) -> DynamicWatchPlan:
        """Compute a pure group-packing budget preview without mutating provider state."""
        caps = self.capabilities_for(provider_id, ecu_identity=ecu_identity)
        return pack_dynamic_groups(signals, caps, divider=divider, generation=1)

    def active_channel_specs(self) -> tuple[ChannelSpec, ...]:
        """Project ONLY the active watch plan's signals into ``ChannelSpec`` entries."""
        with self._lock:
            plan = self._active_plan
        if plan is None:
            return ()
        specs: list[ChannelSpec] = []
        seen: set[str] = set()
        for group in plan.groups:
            for sig in group:
                key = canonical_watch_key(sig.channel.key)
                if not key or key in seen:
                    continue
                seen.add(key)
                base_spec = channel_def_to_spec(sig.channel, source="telemetry", raw_name=key)
                specs.append(replace(base_spec, key=key, group="Dynamic Watch", raw_name=key))
        return tuple(specs)

    def _validate_apply_preconditions(
        self,
        signals: Sequence[DynamicSignalDef],
        *,
        confirmed_restricted: bool,
    ) -> None:
        ctrl = self._controller
        if ctrl.bus_exclusive_active:
            raise RuntimeError(
                "Cannot apply Dynamic Watch while an exclusive bus operation is active."
            )
        if ctrl.player is not None:
            raise RuntimeError("Cannot apply Dynamic Watch while viewing a replay file.")
        if ctrl.demo_source:
            raise RuntimeError("Cannot apply Dynamic Watch in Demo mode.")
        if not signals:
            raise ValueError("Select at least one signal before applying Dynamic Watch.")
        if not confirmed_restricted and any(sig.read_safety == "restricted" for sig in signals):
            raise RuntimeError(
                "Explicit operator confirmation is required for restricted watch signals."
            )

    def _build_provider_plan(
        self,
        provider: DynamicWatchProvider,
        signals: Sequence[DynamicSignalDef],
        *,
        divider: int,
        ecu_identity: Mapping[str, Any] | None,
    ) -> DynamicWatchPlan:
        plan_fn: Any = provider.plan
        if ecu_identity is not None and _accepts_kwarg(plan_fn, "ecu_identity"):
            return cast(
                "DynamicWatchPlan",
                plan_fn(signals, divider=divider, ecu_identity=ecu_identity),
            )
        return provider.plan(signals, divider=divider)

    def _apply_can_provider(
        self,
        provider: DynamicWatchProvider,
        plan: DynamicWatchPlan,
    ) -> DynamicWatchStatus:
        ctrl = self._controller
        if not ctrl.has_live_can_source() or ctrl.source_state != "connected":
            raise RuntimeError("Connect to a live CAN bus before applying CAN Dynamic Watch.")
        if ctrl.pcan_listen_only or not ctrl.control_active:
            raise RuntimeError(
                "Active TX (ACK) mode is required to apply CAN Dynamic Watch (disable Listen-Only)."
            )
        conn = ControllerCanWatchConnection(ctrl)
        return provider.apply(conn, plan)

    def _apply_protocol_provider(
        self,
        provider: DynamicWatchProvider,
        plan: DynamicWatchPlan,
    ) -> tuple[DynamicWatchStatus, str]:
        match = self.active_protocol_session_for(provider)
        if match is None:
            pids = ", ".join(provider_protocol_ids(provider)) or "diagnostic"
            raise RuntimeError(
                f"Start a live {pids} protocol polling session before applying this watch."
            )
        sid, session = match
        cfg = getattr(getattr(session, "connection", None), "config", None)
        if getattr(cfg, "listen_only", False):
            raise RuntimeError("Cannot apply Dynamic Watch on a listen-only protocol session.")
        with self._controller.borrow_protocol_session(sid, mutating=False) as borrowed:
            status = provider.apply(borrowed, plan)
            if status.active:
                borrowed.set_dynamic_watch_provider(provider)
        return status, sid

    def _rollback_interrupted_apply(
        self,
        provider: DynamicWatchProvider,
        session_id: str | None,
    ) -> None:
        if session_id is not None:
            ctrl = self._controller
            with ctrl._protocol_sessions_lock:  # noqa: SLF001
                entry = ctrl._protocol_sessions.get(session_id)  # noqa: SLF001
            if entry is not None:
                sess = entry[0]
                state_lock = getattr(sess, "_state_lock", None)
                if state_lock is not None:
                    with state_lock:
                        if getattr(sess, "_dynamic_watch_provider", None) is provider:
                            sess._dynamic_watch_provider = None  # noqa: SLF001
                elif getattr(sess, "_dynamic_watch_provider", None) is provider:
                    sess.set_dynamic_watch_provider(None)
        with contextlib.suppress(Exception):
            provider.clear(None)
        hook = getattr(provider, "on_bus_disconnected", None)
        if callable(hook):
            with contextlib.suppress(Exception):
                hook()

    def _commit_applied_plan(  # noqa: PLR0913
        self,
        *,
        prov: DynamicWatchProvider,
        plan: DynamicWatchPlan,
        status: DynamicWatchStatus,
        session_id: str | None,
        eff_ident: dict[str, Any],
        start_epoch: int,
    ) -> None:
        if not status.active:
            err = status.last_error or "Dynamic Watch provider did not activate the watch plan."
            with self._lock:
                self._last_error = err
                self._revision += 1
            raise RuntimeError(err)

        notice = (
            "Recording is active: new Dynamic Watch channels will be logged "
            "starting with the next recording."
            if self._controller.recorder is not None
            else ""
        )
        with self._lock:
            interrupted = self._lifecycle_epoch != start_epoch
            if not interrupted:
                self._active_provider_id = prov.provider_id.strip().lower()
                self._active_provider = prov
                self._active_plan = plan
                self._active_session_id = session_id
                self._active_ecu_identity = dict(eff_ident) if eff_ident else None
                self._last_error = status.last_error
                self._mid_recording_notice = notice
                self._last_provider_rev = int(getattr(prov, "revision", 0) or 0)
                self._revision += 1
        if interrupted:
            self._rollback_interrupted_apply(prov, session_id)
            raise RuntimeError(
                "Dynamic Watch apply was interrupted by a disconnect or plugin reload."
            )

    def apply(  # noqa: PLR0913
        self,
        provider_id: str,
        signals: Sequence[DynamicSignalDef],
        *,
        divider: int = 1,
        ecu_identity: Mapping[str, Any] | None = None,
        confirmed_restricted: bool = False,
        sync_runtime: bool = True,
    ) -> DynamicWatchStatus:
        """Validate, pack, and apply a watch plan to the active CAN or protocol connection."""
        with self._op_lock:
            with self._lock:
                start_epoch = self._lifecycle_epoch
            self._validate_apply_preconditions(
                signals,
                confirmed_restricted=confirmed_restricted,
            )
            prov = self.get_provider(provider_id)
            if prov is None:
                raise KeyError(f"Unknown dynamic watch provider: {provider_id!r}")
            eff_ident = self.resolve_ecu_identity(manual_identity=ecu_identity)
            plan = self._build_provider_plan(
                prov,
                signals,
                divider=divider,
                ecu_identity=eff_ident or None,
            )

            with self._lock:
                prev_pid = self._active_provider_id
            if prev_pid and prev_pid != prov.provider_id.strip().lower():
                self._clear_locked(notify_bus=True, sync_runtime=False)
                with self._lock:
                    start_epoch = self._lifecycle_epoch

            mode = provider_transport_mode(prov)
            session_id: str | None = None
            try:
                if mode == "protocol":
                    status, session_id = self._apply_protocol_provider(prov, plan)
                else:
                    status = self._apply_can_provider(prov, plan)
            except Exception as exc:
                with self._lock:
                    self._last_error = str(exc)
                    self._revision += 1
                raise

            self._commit_applied_plan(
                prov=prov,
                plan=plan,
                status=status,
                session_id=session_id,
                eff_ident=eff_ident,
                start_epoch=start_epoch,
            )
            if sync_runtime:
                self._controller.sync_workspace_runtime()
            return status

    def drain_pending_model_purge(self) -> bool:
        """Purge stale ``watch:*`` values from ``TelemetryModel`` on the controller/UI thread."""
        with self._lock:
            target_rev = self._watch_purge_rev
            if target_rev == self._last_purged_rev:
                return False
            self._last_purged_rev = target_rev
        if self._controller.player is None:
            self._controller.model.clear_watch_values()
        return True

    def _invalidate_active_state(
        self,
        *,
        only_session_id: str | None = None,
        only_provider_ids: frozenset[str] | None = None,
        bump_epoch_even_if_inactive: bool = False,
    ) -> tuple[DynamicWatchProvider | None, str | None]:
        """Atomically detach matching active state under ``_lock`` without blocking on I/O."""
        with self._lock:
            matches = (only_session_id is None or self._active_session_id == only_session_id) and (
                only_provider_ids is None or self._active_provider_id in only_provider_ids
            )
            if not matches:
                if bump_epoch_even_if_inactive:
                    self._lifecycle_epoch += 1
                return None, None
            prov = self._active_provider
            sid = self._active_session_id
            self._lifecycle_epoch += 1
            self._active_provider_id = ""
            self._active_provider = None
            self._active_plan = None
            self._active_session_id = None
            self._active_ecu_identity = None
            self._mid_recording_notice = ""
            self._last_provider_rev = 0
            self._watch_purge_rev += 1
            self._revision += 1
            return prov, sid

    def _clear_locked(
        self,
        *,
        notify_bus: bool,
        sync_runtime: bool,
    ) -> DynamicWatchStatus:
        prov, sid = self._invalidate_active_state()
        ctrl = self._controller
        status = DynamicWatchStatus(active=False)
        if prov is not None:
            mode = provider_transport_mode(prov)
            can_tx = (
                notify_bus
                and not ctrl.bus_exclusive_active
                and ctrl.player is None
                and not ctrl.demo_source
            )
            if mode == "protocol":
                status = self._clear_protocol_provider(prov, sid, notify_bus=can_tx)
            elif can_tx and ctrl.has_live_can_source() and ctrl.control_active:
                conn = ControllerCanWatchConnection(ctrl)
                try:
                    status = prov.clear(conn)
                except Exception as exc:  # noqa: BLE001
                    with contextlib.suppress(Exception):
                        prov.clear(None)
                    status = DynamicWatchStatus(active=False, last_error=str(exc))
            else:
                with contextlib.suppress(Exception):
                    status = prov.clear(None)

        with self._lock:
            self._last_error = status.last_error
            self._revision += 1
        if sync_runtime:
            self.drain_pending_model_purge()
            ctrl.sync_workspace_runtime()
        return status

    def _clear_protocol_provider(
        self,
        prov: DynamicWatchProvider,
        sid: str | None,
        *,
        notify_bus: bool,
    ) -> DynamicWatchStatus:
        ctrl = self._controller
        err_msg = ""
        if sid is not None and notify_bus:
            try:
                with ctrl.borrow_protocol_session(sid, mutating=False) as borrowed:
                    borrowed.set_dynamic_watch_provider(None)
                    return prov.clear(borrowed)
            except Exception as exc:  # noqa: BLE001
                err_msg = str(exc)
        if sid is not None:
            with ctrl._protocol_sessions_lock:  # noqa: SLF001
                entry = ctrl._protocol_sessions.get(sid)  # noqa: SLF001
            if entry is not None:
                entry[0].set_dynamic_watch_provider(None)
        fallback = DynamicWatchStatus(active=False)
        with contextlib.suppress(Exception):
            fallback = prov.clear(None)
        if err_msg and not fallback.last_error:
            return replace(fallback, active=False, last_error=err_msg)
        return fallback

    def clear(
        self,
        *,
        notify_bus: bool = True,
        sync_runtime: bool = True,
    ) -> DynamicWatchStatus:
        """Clear the active Dynamic Watch plan and purge stale ``watch:*`` model values."""
        with self._op_lock:
            return self._clear_locked(notify_bus=notify_bus, sync_runtime=sync_runtime)

    def _notify_all_providers_disconnected(
        self,
        extra_provider: DynamicWatchProvider | None = None,
    ) -> None:
        seen: set[int] = set()
        for prov in (*self.providers(), *((extra_provider,) if extra_provider is not None else ())):
            if id(prov) in seen:
                continue
            seen.add(id(prov))
            hook = getattr(prov, "on_bus_disconnected", None)
            if callable(hook):
                with contextlib.suppress(Exception):
                    hook()

    def _detach_session_provider(
        self,
        session_id: str | None,
        *,
        only_provider_ids: frozenset[str] | None = None,
    ) -> None:
        ctrl = self._controller
        with ctrl._protocol_sessions_lock:  # noqa: SLF001
            if session_id is not None:
                entry = ctrl._protocol_sessions.get(session_id)  # noqa: SLF001
                sessions = (entry[0],) if entry is not None else ()
            else:
                sessions = tuple(e[0] for e in ctrl._protocol_sessions.values())  # noqa: SLF001
        for sess in sessions:
            if only_provider_ids is None:
                with contextlib.suppress(Exception):
                    _pop_session_dynamic_watch_provider(sess)
                continue
            state_lock = getattr(sess, "_state_lock", None)
            if state_lock is not None:
                with state_lock:
                    cur = getattr(sess, "_dynamic_watch_provider", None)
                    pid = str(getattr(cur, "provider_id", "") or "").strip().lower()
                    if cur is not None and pid in only_provider_ids:
                        sess._dynamic_watch_provider = None  # noqa: SLF001
            else:
                cur = getattr(sess, "_dynamic_watch_provider", None)
                pid = str(getattr(cur, "provider_id", "") or "").strip().lower()
                if cur is not None and pid in only_provider_ids:
                    sess.set_dynamic_watch_provider(None)

    def on_bus_lifecycle(self, event: str) -> None:
        """Handle ``disconnected`` / ``ecu_reset`` transitions without blocking the UI thread."""
        if event not in {"disconnected", "ecu_reset"}:
            return
        prov, sid = self._invalidate_active_state(bump_epoch_even_if_inactive=True)
        if sid is not None:
            self._detach_session_provider(sid)
        if prov is not None and provider_transport_mode(prov) != "protocol":
            with contextlib.suppress(Exception):
                prov.clear(None)
        self._notify_all_providers_disconnected(extra_provider=prov)

    def on_protocol_session_detached(
        self,
        session_id: str,
        *,
        detached_provider: DynamicWatchProvider | None = None,
        provider_cleanup_delegated: bool = False,
    ) -> None:
        """Invalidate watch state when any (primary or auxiliary) protocol session detaches."""
        prov, _sid = self._invalidate_active_state(
            only_session_id=session_id,
            bump_epoch_even_if_inactive=True,
        )
        target = prov if prov is not None else detached_provider
        if target is not None and not provider_cleanup_delegated:
            with contextlib.suppress(Exception):
                target.clear(None)
            hook = getattr(target, "on_bus_disconnected", None)
            if callable(hook):
                with contextlib.suppress(Exception):
                    hook()

    def on_protocol_session_mutated(
        self,
        session_id: str,
        *,
        notified_provider: object | None = None,
    ) -> None:
        """Invalidate an active protocol watch after mutating diagnostic I/O (clear/reset)."""
        prov, _sid = self._invalidate_active_state(only_session_id=session_id)
        if prov is None or prov is notified_provider:
            return
        hook = getattr(prov, "on_bus_disconnected", None)
        if callable(hook):
            with contextlib.suppress(Exception):
                hook()

    def on_plugin_unloading(self, plugin_id: str) -> None:
        """Detach watch hooks owned by ``plugin_id`` BEFORE its modules/capabilities roll back."""
        host = self._controller.plugin_host
        rec = host.status(plugin_id)
        raw_ids = rec.owned_capabilities.get("dynamic_watch", ()) if rec is not None else ()
        owned_ids = frozenset(str(x).strip().lower() for x in raw_ids if str(x).strip())
        if not owned_ids:
            return
        self._detach_session_provider(None, only_provider_ids=owned_ids)
        prov, _sid = self._invalidate_active_state(
            only_provider_ids=owned_ids,
            bump_epoch_even_if_inactive=True,
        )
        if prov is not None:
            with contextlib.suppress(Exception):
                prov.clear(None)
            hook = getattr(prov, "on_bus_disconnected", None)
            if callable(hook):
                with contextlib.suppress(Exception):
                    hook()

    def on_plugins_reloaded(self) -> None:
        """Drop stale provider references and detach watch hooks during plugin live reload."""
        self._detach_session_provider(None)
        prov, _sid = self._invalidate_active_state(bump_epoch_even_if_inactive=True)
        if prov is not None:
            with contextlib.suppress(Exception):
                prov.clear(None)
        self.drain_pending_model_purge()

    def snapshot(self) -> DynamicWatchRuntimeState:
        """Return a thread-safe snapshot of current Dynamic Watch runtime state."""
        rev = self.revision
        with self._lock:
            prov = self._active_provider
            pid = self._active_provider_id
            plan = self._active_plan
            sid = self._active_session_id
            ecu_ident = (
                dict(self._active_ecu_identity) if self._active_ecu_identity is not None else None
            )
            last_err = self._last_error
            notice = self._mid_recording_notice
        if prov is None or plan is None:
            return DynamicWatchRuntimeState(
                active=False,
                revision=rev,
                last_error=last_err,
            )
        try:
            st = prov.status()
        except Exception as exc:  # noqa: BLE001
            st = DynamicWatchStatus(active=False, last_error=str(exc))
        if not st.active:
            return DynamicWatchRuntimeState(
                active=False,
                provider_id=pid,
                provider_name=str(getattr(prov, "display_name", pid) or pid),
                transport_mode=provider_transport_mode(prov),
                status=st,
                revision=rev,
                session_id=sid,
                ecu_identity=ecu_ident,
                last_error=st.last_error or last_err,
            )
        return DynamicWatchRuntimeState(
            active=True,
            provider_id=pid,
            provider_name=str(getattr(prov, "display_name", pid) or pid),
            transport_mode=provider_transport_mode(prov),
            status=st,
            plan=plan,
            signal_count=len(plan.signal_keys),
            confirmed=bool(st.confirmed),
            revision=rev,
            session_id=sid,
            ecu_identity=ecu_ident,
            last_error=st.last_error or last_err,
            mid_recording_notice=notice,
        )

    def to_mcp_dict(self) -> dict[str, Any]:
        """Serialize a read-only summary for MCP ``get_dashboard_state`` / ``get_protocol_info``."""
        snap = self.snapshot()
        registered = [
            {
                "provider_id": str(getattr(p, "provider_id", "")),
                "display_name": str(getattr(p, "display_name", "")),
                "transport_mode": provider_transport_mode(p),
                "protocol_ids": list(provider_protocol_ids(p)),
            }
            for p in self.providers()
        ]
        st = snap.status
        return {
            "active": snap.active,
            "confirmed": snap.confirmed,
            "provider_id": snap.provider_id or None,
            "provider_name": snap.provider_name or None,
            "transport_mode": snap.transport_mode if snap.active else None,
            "session_id": snap.session_id,
            "signal_count": snap.signal_count,
            "signal_keys": [canonical_watch_key(k) for k in st.signal_keys],
            "group_count": int(st.group_count),
            "generation": int(st.generation),
            "effective_hz": st.effective_hz,
            "unknown_frames": int(st.unknown_frames),
            "last_error": snap.last_error or None,
            "revision": snap.revision,
            "registered_providers": registered,
        }


__all__ = [
    "ControllerCanWatchConnection",
    "DynamicWatchManager",
    "DynamicWatchRuntimeState",
]
