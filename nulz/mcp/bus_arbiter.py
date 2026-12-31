"""MCP request session context, physical vehicle bus arbiter, and session-scoped CAN TX gate."""

from __future__ import annotations

import contextlib
import threading
import time
import weakref
from contextvars import ContextVar
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Literal, cast

from nulz.mcp.errors import McpToolError

if TYPE_CHECKING:
    from collections.abc import Callable, Generator

    from nulz.mcp.bridge import (
        CanTxApprovalDecision,
        CanTxConfirmationRequest,
        WorkbenchBridge,
    )

DEFAULT_BUS_WAIT_TIMEOUT_S = 15.0

_MCP_SESSION_ID: ContextVar[str | None] = ContextVar("nulz_mcp_session_id", default=None)


@contextlib.contextmanager
def bind_mcp_session_context(session_id: str | None) -> Generator[None, None, None]:
    """Bind the originating embedded agent ``session_id`` for the current MCP call."""
    cleaned = session_id.strip() if isinstance(session_id, str) and session_id.strip() else None
    token = _MCP_SESSION_ID.set(cleaned)
    try:
        yield
    finally:
        _MCP_SESSION_ID.reset(token)


def current_mcp_session_id() -> str | None:
    """Return the embedded agent ``session_id`` bound to the current MCP call, if any."""
    return _MCP_SESSION_ID.get()


@dataclass(frozen=True)
class BusLeaseInfo:
    """Active physical vehicle bus holder metadata for diagnostics and conflict reporting."""

    operation: str
    session_id: str | None
    acquired_at: float


class BusToolArbiter:
    """Re-entrant bounded-wait serializer for physical vehicle bus / adapter MCP tools.

    Non-bus MCP tools (ROM analysis, replay queries, virtual channels, workspace reads)
    bypass this arbiter completely so multiple agent sessions execute concurrently.
    Physical bus / adapter operations serialize cleanly through this arbiter instead of
    racing on hardware handles or interleaving CAN/ISO-TP frames.
    """

    def __init__(self, *, default_timeout_s: float = DEFAULT_BUS_WAIT_TIMEOUT_S) -> None:
        self._cond = threading.Condition(threading.Lock())
        self._default_timeout_s = max(0.05, float(default_timeout_s))
        self._owner_thread: int | None = None
        self._depth: int = 0
        self._holder: BusLeaseInfo | None = None

    @property
    def default_timeout_s(self) -> float:
        return self._default_timeout_s

    def set_default_timeout(self, timeout_s: float) -> None:
        with self._cond:
            self._default_timeout_s = max(0.05, float(timeout_s))

    def active_holder(self) -> BusLeaseInfo | None:
        with self._cond:
            return self._holder

    @contextlib.contextmanager
    def acquire(
        self,
        operation: str,
        *,
        session_id: str | None = None,
        timeout_s: float | None = None,
    ) -> Generator[None, None, None]:
        tid = threading.get_ident()
        eff_session = session_id if session_id is not None else current_mcp_session_id()
        with self._cond:
            if self._owner_thread == tid:
                self._depth += 1
            else:
                wait_limit = (
                    self._default_timeout_s if timeout_s is None else max(0.01, float(timeout_s))
                )
                deadline = time.monotonic() + wait_limit
                while self._owner_thread is not None:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0.0:
                        holder = self._holder
                        holder_op = holder.operation if holder is not None else "another operation"
                        holder_src = (
                            f"session {holder.session_id}"
                            if (
                                holder is not None
                                and holder.session_id is not None
                                and holder.session_id
                            )
                            else "another client"
                        )
                        raise McpToolError(
                            f"Vehicle bus/adapter is busy ({holder_op} in {holder_src}); "
                            "retry once the active bus operation completes."
                        )
                    self._cond.wait(timeout=remaining)
                self._owner_thread = tid
                self._depth = 1
                self._holder = BusLeaseInfo(
                    operation=operation,
                    session_id=eff_session,
                    acquired_at=time.monotonic(),
                )
        try:
            yield
        finally:
            with self._cond:
                self._depth -= 1
                if self._depth <= 0:
                    self._depth = 0
                    self._owner_thread = None
                    self._holder = None
                    self._cond.notify_all()


_ARBITER_LOCK = threading.Lock()
_ARBITERS_BY_OWNER: weakref.WeakKeyDictionary[object, BusToolArbiter] = weakref.WeakKeyDictionary()
_FALLBACK_ARBITER = BusToolArbiter()


def get_bus_arbiter(owner: object) -> BusToolArbiter:
    """Resolve the shared ``BusToolArbiter`` for a bridge or ``DashboardController``."""
    target = owner
    ctrl_fn = getattr(owner, "controller", None)
    if callable(ctrl_fn):
        with contextlib.suppress(Exception):
            resolved = ctrl_fn()
            if resolved is not None:
                target = resolved
    with _ARBITER_LOCK:
        try:
            arbiter = _ARBITERS_BY_OWNER.get(target)
            if arbiter is None:
                arbiter = BusToolArbiter()
                _ARBITERS_BY_OWNER[target] = arbiter
        except TypeError:
            return _FALLBACK_ARBITER
        else:
            return arbiter


@contextlib.contextmanager
def acquire_bus_access(
    owner: object,
    operation: str,
    *,
    session_id: str | None = None,
    timeout_s: float | None = None,
) -> Generator[None, None, None]:
    """Acquire serialized physical bus/adapter access for ``owner``."""
    arbiter = get_bus_arbiter(owner)
    with arbiter.acquire(operation, session_id=session_id, timeout_s=timeout_s):
        yield


class CanTxGate:
    """Thread-safe session grant store and fail-closed bus TX confirmation gate.

    Grants for unnamed/external CAN callers live in ``_session_tx_ids`` / ``_grant_scope``
    (preserving legacy direct inspection), named embedded agent CAN sessions keep isolated
    per-session scopes in ``_session_grants``, and non-CAN bus types (such as ``kline`` or
    future ``lin``) keep isolated per-(bus_type, session) scopes in ``_bus_grants`` so
    approvals cannot leak across chat sessions or across different physical bus protocols.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._session_tx_ids: set[int] = set()
        self._grant_scope: tuple[str, int, int | None] | None = None
        self._session_grants: dict[str, tuple[tuple[str, int, int | None], set[int]]] = {}
        self._bus_grants: dict[tuple[str, str], tuple[tuple[str, int, int | None], set[int]]] = {}
        self._global_revocation_epoch: int = 0
        self._session_epochs: dict[str, int] = {}
        self._bus_global_epochs: dict[str, int] = {}
        self._bus_session_epochs: dict[tuple[str, str], int] = {}

    @staticmethod
    def _norm_bus_type(bus_type: str | None) -> str:
        return (bus_type or "can").strip().lower() or "can"

    def granted_tx_ids(
        self,
        *,
        session_id: str | None = None,
        bus_type: str = "can",
    ) -> tuple[int, ...]:
        norm_bus = self._norm_bus_type(bus_type)
        with self._lock:
            if norm_bus == "can":
                if session_id is not None and session_id:
                    entry = self._session_grants.get(session_id)
                    return tuple(sorted(entry[1])) if entry is not None else ()
                union_ids: set[int] = set(self._session_tx_ids)
                for _scope, ids in self._session_grants.values():
                    union_ids.update(ids)
                return tuple(sorted(union_ids))
            if session_id is not None and session_id:
                entry = self._bus_grants.get((norm_bus, session_id))
                return tuple(sorted(entry[1])) if entry is not None else ()
            bus_union: set[int] = set()
            for (bt, _sid), (_scope, ids) in self._bus_grants.items():
                if bt == norm_bus:
                    bus_union.update(ids)
            return tuple(sorted(bus_union))

    def granted_bus_targets(
        self,
        *,
        session_id: str | None = None,
    ) -> dict[str, tuple[int, ...]]:
        """Return granted TX IDs / target addresses grouped by ``bus_type``."""
        with self._lock:
            out: dict[str, set[int]] = {}
            if session_id is not None and session_id:
                can_entry = self._session_grants.get(session_id)
                if can_entry is not None and can_entry[1]:
                    out["can"] = set(can_entry[1])
                for (bt, sid), (_scope, ids) in self._bus_grants.items():
                    if sid == session_id and ids:
                        out.setdefault(bt, set()).update(ids)
            else:
                can_ids = set(self._session_tx_ids)
                for _scope, ids in self._session_grants.values():
                    can_ids.update(ids)
                if can_ids:
                    out["can"] = can_ids
                for (bt, _sid), (_scope, ids) in self._bus_grants.items():
                    if ids:
                        out.setdefault(bt, set()).update(ids)
            return {bt: tuple(sorted(ids)) for bt, ids in sorted(out.items()) if ids}

    def total_grant_count(self, *, session_id: str | None = None) -> int:
        return sum(len(ids) for ids in self.granted_bus_targets(session_id=session_id).values())

    def _revoke_non_can_for_bus_unlocked(
        self,
        *,
        norm_bus: str,
        session_id: str | None,
    ) -> list[int]:
        revoked: set[int] = set()
        if session_id is not None and session_id:
            key = (norm_bus, session_id)
            self._bus_session_epochs[key] = self._bus_session_epochs.get(key, 0) + 1
            entry = self._bus_grants.pop(key, None)
            if entry is not None:
                revoked.update(entry[1])
            return sorted(revoked)
        self._bus_global_epochs[norm_bus] = self._bus_global_epochs.get(norm_bus, 0) + 1
        for key in [k for k in self._bus_grants if k[0] == norm_bus]:
            entry = self._bus_grants.pop(key, None)
            if entry is not None:
                revoked.update(entry[1])
        for key in [k for k in self._bus_session_epochs if k[0] == norm_bus]:
            self._bus_session_epochs.pop(key, None)
        return sorted(revoked)

    def _revoke_non_can_unlocked(
        self,
        *,
        norm_bus: str | None,
        session_id: str | None,
    ) -> list[int]:
        if norm_bus is not None:
            return self._revoke_non_can_for_bus_unlocked(norm_bus=norm_bus, session_id=session_id)
        revoked: set[int] = set()
        if session_id is not None and session_id:
            for key in [k for k in self._bus_grants if k[1] == session_id]:
                self._bus_session_epochs[key] = self._bus_session_epochs.get(key, 0) + 1
                entry = self._bus_grants.pop(key, None)
                if entry is not None:
                    revoked.update(entry[1])
            return sorted(revoked)
        for _scope, ids in self._bus_grants.values():
            revoked.update(ids)
        self._bus_grants.clear()
        self._bus_global_epochs.clear()
        self._bus_session_epochs.clear()
        return sorted(revoked)

    def revoke_session_grants(
        self,
        *,
        session_id: str | None = None,
        bus_type: str | None = None,
    ) -> list[int]:
        norm_bus = self._norm_bus_type(bus_type) if bus_type is not None else None
        has_sid = session_id is not None and bool(session_id)
        with self._lock:
            if norm_bus is not None and norm_bus != "can":
                return self._revoke_non_can_unlocked(norm_bus=norm_bus, session_id=session_id)
            if has_sid:
                sid_str = str(session_id)
                self._session_epochs[sid_str] = self._session_epochs.get(sid_str, 0) + 1
                entry = self._session_grants.pop(sid_str, None)
                can_revoked = sorted(entry[1]) if entry is not None else []
                if norm_bus is None:
                    self._revoke_non_can_unlocked(norm_bus=None, session_id=sid_str)
                return can_revoked
            if norm_bus == "can":
                self._bus_global_epochs["can"] = self._bus_global_epochs.get("can", 0) + 1
                for sid_str in list(self._session_grants):
                    self._session_epochs[sid_str] = self._session_epochs.get(sid_str, 0) + 1
                revoked: set[int] = set(self._session_tx_ids)
                for _scope, ids in self._session_grants.values():
                    revoked.update(ids)
                self._session_tx_ids.clear()
                self._grant_scope = None
                self._session_grants.clear()
                return sorted(revoked)
            self._global_revocation_epoch += 1
            self._session_epochs.clear()
            revoked_all_can: set[int] = set(self._session_tx_ids)
            for _scope, ids in self._session_grants.values():
                revoked_all_can.update(ids)
            self._session_tx_ids.clear()
            self._grant_scope = None
            self._session_grants.clear()
            self._revoke_non_can_unlocked(norm_bus=None, session_id=None)
            return sorted(revoked_all_can)

    @staticmethod
    def _scope_for(request: CanTxConfirmationRequest) -> tuple[str, int, int | None]:
        return (
            str(request.interface or ""),
            int(request.bitrate or 0),
            request.source_generation,
        )

    def _has_grant_unlocked(  # noqa: PLR0913
        self,
        *,
        bus_type: str,
        session_id: str | None,
        req_scope: tuple[str, int, int | None],
        tx_ids: tuple[int, ...],
        is_send_frames: bool,
        can_auto: bool,
    ) -> bool:
        if bus_type != "can":
            key = (bus_type, session_id or "")
            entry = self._bus_grants.get(key)
            if is_send_frames and entry is not None and entry[0] != req_scope:
                self._bus_grants.pop(key, None)
                entry = None
            return bool(
                can_auto
                and entry is not None
                and entry[0] == req_scope
                and all(cid in entry[1] for cid in tx_ids)
            )
        if session_id is None or not session_id:
            if is_send_frames and self._grant_scope is not None and self._grant_scope != req_scope:
                self._session_tx_ids.clear()
                self._grant_scope = None
            return bool(
                can_auto
                and self._grant_scope == req_scope
                and all(cid in self._session_tx_ids for cid in tx_ids)
            )
        entry = self._session_grants.get(session_id)
        if is_send_frames and entry is not None and entry[0] != req_scope:
            self._session_grants.pop(session_id, None)
            entry = None
        return bool(
            can_auto
            and entry is not None
            and entry[0] == req_scope
            and all(cid in entry[1] for cid in tx_ids)
        )

    def _store_grant_unlocked(
        self,
        *,
        bus_type: str,
        session_id: str | None,
        req_scope: tuple[str, int, int | None],
        tx_ids: tuple[int, ...],
    ) -> None:
        if bus_type != "can":
            key = (bus_type, session_id or "")
            entry = self._bus_grants.get(key)
            if entry is None or entry[0] != req_scope:
                self._bus_grants[key] = (req_scope, set(tx_ids))
            else:
                entry[1].update(tx_ids)
            return
        if session_id is None or not session_id:
            if self._grant_scope != req_scope:
                self._session_tx_ids.clear()
                self._grant_scope = req_scope
            self._session_tx_ids.update(tx_ids)
            return
        entry = self._session_grants.get(session_id)
        if entry is None or entry[0] != req_scope:
            self._session_grants[session_id] = (req_scope, set(tx_ids))
        else:
            entry[1].update(tx_ids)

    def _snapshot_epochs_unlocked(
        self, norm_bus: str, eff_sid: str | None
    ) -> tuple[int, int, int, int]:
        sid_key = eff_sid or ""
        return (
            self._global_revocation_epoch,
            self._session_epochs.get(sid_key, 0) if sid_key else 0,
            self._bus_global_epochs.get(norm_bus, 0),
            self._bus_session_epochs.get((norm_bus, sid_key), 0),
        )

    def evaluate(
        self,
        request: CanTxConfirmationRequest,
        confirmer: Callable[[CanTxConfirmationRequest], CanTxApprovalDecision] | None,
        *,
        session_id: str | None = None,
    ) -> tuple[bool, str, bool]:
        """Return ``(approved, detail, used_session_grant)``.

        Fail-closed when ``confirmer`` is missing or returns ``deny``.
        Session TX ID / target grants are strictly scoped to
        ``(bus_type, session_id, interface, bitrate, source_generation)``.
        """
        eff_sid = session_id if session_id is not None else current_mcp_session_id()
        norm_bus = self._norm_bus_type(getattr(request, "bus_type", "can"))
        bus_label = request.bus_label() if hasattr(request, "bus_label") else "CAN"
        is_can = norm_bus == "can"
        req_scope = self._scope_for(request)
        is_send_frames = request.kind == "send_frames"
        can_auto = (
            is_send_frames
            and request.allow_session_grant
            and not request.dangerous_sids
            and bool(request.tx_ids)
        )
        with self._lock:
            if self._has_grant_unlocked(
                bus_type=norm_bus,
                session_id=eff_sid,
                req_scope=req_scope,
                tx_ids=request.tx_ids,
                is_send_frames=is_send_frames,
                can_auto=can_auto,
            ):
                detail = (
                    "approved via active session TX ID grant"
                    if is_can
                    else "approved via active session target grant"
                )
                return True, detail, True
            epochs_before = self._snapshot_epochs_unlocked(norm_bus, eff_sid)

        if confirmer is None:
            return (
                False,
                f"{bus_label} transmit denied: no interactive operator confirmer is available.",
                False,
            )

        decision = confirmer(request)
        if decision.decision == "approve_once":
            return True, decision.note or "approved once by operator", False
        if decision.decision == "approve_session_ids":
            if can_auto:
                granted = False
                with self._lock:
                    if self._snapshot_epochs_unlocked(norm_bus, eff_sid) == epochs_before:
                        self._store_grant_unlocked(
                            bus_type=norm_bus,
                            session_id=eff_sid,
                            req_scope=req_scope,
                            tx_ids=request.tx_ids,
                        )
                        granted = True
                if granted:
                    default_detail = (
                        "approved and granted TX IDs for this session"
                        if is_can
                        else "approved and granted target(s) for this session"
                    )
                else:
                    default_detail = "approved once (session grant revoked during confirmation)"
                return True, decision.note or default_detail, False
            return True, decision.note or "approved once (session grant disallowed)", False
        return False, decision.note or f"{bus_label} transmit denied by operator", False


def _parse_can_id_field(raw: object) -> int:
    if isinstance(raw, int) and not isinstance(raw, bool):
        return raw
    text = str(raw or "").strip()
    if not text:
        return 0
    return int(text, 16) if text.lower().startswith("0x") else int(text, 0)


def can_tx_request_from_dict(data: dict[str, Any]) -> CanTxConfirmationRequest:
    """Reconstruct a ``CanTxConfirmationRequest`` from its serialized dictionary payload."""
    from nulz.mcp.bridge import CanTxConfirmationRequest, CanTxFrameSpec  # noqa: PLC0415

    frames: list[CanTxFrameSpec] = []
    for raw_frame in data.get("frames") or ():
        if not isinstance(raw_frame, dict):
            continue
        cid_raw = raw_frame.get("can_id_int", raw_frame.get("can_id", 0))
        data_hex = str(raw_frame.get("data_hex") or "").strip()
        payload_bytes = bytes.fromhex(data_hex) if data_hex else b""
        frames.append(
            CanTxFrameSpec(
                can_id=_parse_can_id_field(cid_raw),
                data=payload_bytes,
                is_extended_id=bool(raw_frame.get("is_extended_id", False)),
                is_remote_frame=bool(raw_frame.get("is_remote_frame", False)),
                delay_ms=float(raw_frame.get("delay_ms", 0.0) or 0.0),
                target_label=str(raw_frame.get("target_label") or ""),
                meta_label=str(raw_frame.get("meta_label") or ""),
            )
        )
    tx_ids = tuple(_parse_can_id_field(raw_id) for raw_id in (data.get("tx_ids") or ()))
    dangerous = [
        (
            _parse_can_id_field(raw_d.get("can_id", 0)),
            _parse_can_id_field(raw_d.get("sid", 0)),
            str(raw_d.get("service") or ""),
        )
        for raw_d in (data.get("dangerous_sids") or ())
        if isinstance(raw_d, dict)
    ]
    raw_kind = str(data.get("kind") or "send_frames")
    kind: Literal["send_frames", "control_connection"] = (
        "control_connection" if raw_kind == "control_connection" else "send_frames"
    )
    raw_gen = data.get("source_generation")
    source_gen = (
        int(raw_gen) if isinstance(raw_gen, int) and not isinstance(raw_gen, bool) else None
    )
    raw_details = data.get("bus_details") or ()
    bus_details = tuple(
        (str(pair[0]), str(pair[1]))
        for pair in raw_details
        if isinstance(pair, (list, tuple)) and len(pair) == 2
    )
    return CanTxConfirmationRequest(
        kind=kind,
        action=str(data.get("action") or ""),
        rationale=str(data.get("rationale") or ""),
        interface=str(data.get("interface") or ""),
        bitrate=int(data.get("bitrate", 0) or 0),
        ack_mode=bool(data.get("ack_mode", True)),
        frames=tuple(frames),
        tx_ids=tx_ids,
        dangerous_sids=tuple(dangerous),
        allow_session_grant=bool(data.get("allow_session_grant", True)),
        source_generation=source_gen,
        bus_type=str(data.get("bus_type") or "can"),
        protocol=str(data.get("protocol") or ""),
        bus_details=bus_details,
    )


def format_bus_details_summary(request: CanTxConfirmationRequest) -> str:
    """Render a compact non-redundant link summary line for non-CAN confirmation UI."""
    if request.is_can or not request.bus_details:
        return ""
    detail_map = {k: v for k, v in request.bus_details if k and v}
    parts: list[str] = []
    proto = detail_map.get("Protocol", "")
    if proto:
        parts.append(proto.upper())
    tgt = detail_map.get("Target", "")
    src = detail_map.get("Source", "")
    if tgt.startswith("0x") and src.startswith("0x"):
        parts.append(f"{src} -> {tgt}")
    else:
        if tgt:
            parts.append(f"Target: {tgt}")
        if src:
            parts.append(f"Source: {src}")
    framing = detail_map.get("Framing", "")
    if framing and (not proto or framing.lower() != proto.lower()):
        parts.append(f"Framing: {framing}")
    init_val = detail_map.get("Init", "")
    if init_val:
        parts.append(f"Init: {init_val}")
    return " · ".join(parts)


def evaluate_can_tx(
    bridge: WorkbenchBridge,
    request: CanTxConfirmationRequest,
) -> tuple[bool, str, bool]:
    """Evaluate a CAN TX request through ``CanTxGate`` with session-aware confirmer routing."""
    session_id = current_mcp_session_id()
    gate = bridge.can_tx_gate()

    def _confirmer(req: CanTxConfirmationRequest) -> CanTxApprovalDecision:
        if session_id is not None:
            session_fn = getattr(bridge, "confirm_can_tx_for_session", None)
            if callable(session_fn):
                decision = session_fn(session_id, req)
                if decision is not None:
                    return cast("CanTxApprovalDecision", decision)
        return bridge.invoke(lambda: bridge.confirm_can_tx(req), timeout_s=300.0)

    return gate.evaluate(request, confirmer=_confirmer, session_id=session_id)


__all__ = [
    "DEFAULT_BUS_WAIT_TIMEOUT_S",
    "BusLeaseInfo",
    "BusToolArbiter",
    "CanTxGate",
    "acquire_bus_access",
    "bind_mcp_session_context",
    "can_tx_request_from_dict",
    "current_mcp_session_id",
    "evaluate_can_tx",
    "format_bus_details_summary",
    "get_bus_arbiter",
]
