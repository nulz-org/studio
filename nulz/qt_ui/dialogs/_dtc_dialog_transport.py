"""Target discovery, transport connection, and module scan helpers for DtcManagerDialog."""

from __future__ import annotations

import contextlib
import itertools
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, TypeVar

from nulz import analytics as dashboard_analytics
from nulz.diagnostics import (
    BUILTIN_OBD2_TARGET,
    DiagnosticsProvider,
    DiagnosticTargetSpec,
    DtcDescriptionCatalog,
)
from nulz.protocols.base import DtcEntry, ProtocolError, ProtocolSession
from nulz.qt_ui.dialogs._dtc_dialog_ui import (
    TargetScanSummary,
    _AdapterSnapshot,
    _opt_int,
    _ScanAllPayload,
    _transport_kind_for,
)
from nulz.transport.base import (
    TransportConfig,
    TransportConnection,
    TransportError,
    is_unsupported_protocol_error,
)
from nulz.transport.isotp import IsoTpError

if TYPE_CHECKING:
    import threading
    from collections.abc import Callable, Generator

    from nulz.qt_ui.dialogs.dtc_manager_dialog import DtcManagerDialog
    from nulz.qt_ui.dialogs.ecu_tools_dialog import EcuToolsDialog

    _DiagTransportDialog = DtcManagerDialog | EcuToolsDialog

_T = TypeVar("_T")
_BUS_LEASE_SEQ = itertools.count(1)


def acquire_bus_lease(controller: object, prefix: str) -> str | None:
    """Acquire a uniquely keyed exclusive bus lease on ``controller`` when supported."""
    acquire_fn = getattr(controller, "acquire_bus_exclusive", None)
    if not callable(acquire_fn):
        return None
    owner = f"{prefix}:{next(_BUS_LEASE_SEQ)}"
    acquire_fn(owner)
    return owner


def release_bus_lease(controller: object, owner: str | None) -> None:
    """Release an exclusive bus lease previously returned by ``acquire_bus_lease``."""
    if owner is None or not owner:
        return
    release_fn = getattr(controller, "release_bus_exclusive", None)
    if callable(release_fn):
        with contextlib.suppress(Exception):
            release_fn(owner)


@contextlib.contextmanager
def bus_exclusive_lease(controller: object, prefix: str) -> Generator[None, None, None]:
    """Hold an exclusive bus lease on ``controller`` for the duration of an on-demand bus op."""
    owner = acquire_bus_lease(controller, prefix)
    try:
        yield
    finally:
        release_bus_lease(controller, owner)


def available_targets(dlg: _DiagTransportDialog) -> list[DiagnosticTargetSpec]:
    if dlg._protocol_registry is None:  # noqa: SLF001
        return []
    registered = {
        p.protocol_id.strip().lower()
        for p in dlg._protocol_registry.providers()  # noqa: SLF001
    }
    targets: list[DiagnosticTargetSpec] = []
    seen: set[str] = set()
    if BUILTIN_OBD2_TARGET.protocol_id in registered:
        targets.append(BUILTIN_OBD2_TARGET)
        seen.add(BUILTIN_OBD2_TARGET.target_id.lower())
    if dlg._diagnostics_registry is not None:  # noqa: SLF001
        for tgt in dlg._diagnostics_registry.diagnostic_targets():  # noqa: SLF001
            tid = tgt.target_id.strip().lower()
            if tid in seen or tgt.protocol_id.strip().lower() not in registered:
                continue
            seen.add(tid)
            targets.append(tgt)
    targets.sort(key=lambda t: (int(t.order), t.name.lower(), t.target_id.lower()))
    return targets


def target_bus_mismatch_tag(dlg: _DiagTransportDialog, target: DiagnosticTargetSpec) -> str:
    """Return 'CAN' / 'K-Line' when the selected provider cannot speak target's bus, else ''."""
    if dlg._connection_factory is not None or dlg._transport_registry is None:  # noqa: SLF001
        return ""
    if not dlg._transport_provider:  # noqa: SLF001
        return ""
    try:
        prov = dlg._transport_registry.get(dlg._transport_provider)  # noqa: SLF001
    except KeyError:
        return ""
    hint = (target.transport_hint or "").strip().lower()
    caps = getattr(prov, "capabilities", None)
    if hint == "can" and caps is not None and not (caps.can_frames or caps.isotp_native):
        return "CAN"
    if hint == "kline" and caps is not None and not caps.kline_bytes:
        return "K-Line"
    return ""


def target_compatibility_reason(dlg: _DiagTransportDialog, target: DiagnosticTargetSpec) -> str:
    """Return empty string if current adapter can open ``target``, else human-readable reason."""
    reason = ""
    if dlg._connection_factory is not None:  # noqa: SLF001
        return reason
    if dlg._transport_registry is None:  # noqa: SLF001
        reason = "No transport registry configured."
    elif not dlg._transport_provider:  # noqa: SLF001
        reason = "No adapter provider configured (open Connection...)."
    else:
        try:
            dlg._transport_registry.get(dlg._transport_provider)  # noqa: SLF001
        except KeyError:
            return f"Transport provider {dlg._transport_provider!r} is not available."  # noqa: SLF001
        mismatch = target_bus_mismatch_tag(dlg, target)
        if mismatch:
            reason = f"Requires {mismatch} adapter (current: {dlg._transport_provider})."  # noqa: SLF001
        elif not dlg._channel:  # noqa: SLF001
            reason = "No adapter channel configured (open Connection...)."
    return reason


def _provider_capabilities(dlg: DtcManagerDialog) -> object:
    if dlg._transport_registry is None or not dlg._transport_provider:  # noqa: SLF001
        return None
    try:
        prov = dlg._transport_registry.get(dlg._transport_provider)  # noqa: SLF001
    except KeyError:
        return None
    return getattr(prov, "capabilities", None)


def compatible_targets_for_scan(dlg: DtcManagerDialog) -> list[DiagnosticTargetSpec]:
    prov = dlg._transport_provider  # noqa: SLF001
    iface = dlg._transport_interface  # noqa: SLF001
    caps = _provider_capabilities(dlg)
    cur_kind = "" if caps is not None else _transport_kind_for(prov, iface)
    out: list[DiagnosticTargetSpec] = []
    for tgt in available_targets(dlg):
        if target_compatibility_reason(dlg, tgt):
            continue
        hint = (tgt.transport_hint or "").strip().lower()
        if dlg._connection_factory is None and cur_kind and hint and hint != cur_kind:  # noqa: SLF001
            continue
        out.append(tgt)
    # Avoid scanning the same physical 0x7E0/0x7E8 ECM twice when a platform plugin
    # already supplies a native ECM target (OBD-II remains directly selectable in the dropdown).
    has_native_ecm = any(
        t.target_id != BUILTIN_OBD2_TARGET.target_id
        and (t.transport_hint or "").strip().lower() == "can"
        and _opt_int(t.protocol_options, "tx_id") == 0x7E0
        and _opt_int(t.protocol_options, "rx_id") == 0x7E8
        for t in out
    )
    if has_native_ecm:
        out = [t for t in out if t.target_id != BUILTIN_OBD2_TARGET.target_id]
    return out


def _build_target_transport_config(
    target: DiagnosticTargetSpec,
    snap: _AdapterSnapshot,
) -> TransportConfig:
    from nulz.diagnostics import build_target_transport_config  # noqa: PLC0415

    return build_target_transport_config(
        target,
        provider_id=snap.provider_id,
        interface=snap.interface,
        channel=snap.channel,
        bitrate=snap.bitrate,
        reset_channel=snap.reset_channel,
        transport_options=snap.transport_options,
    )


def open_target_connection(
    dlg: _DiagTransportDialog,
    target: DiagnosticTargetSpec,
    adapter: _AdapterSnapshot | None = None,
) -> tuple[TransportConnection, bool]:
    if dlg._connection_factory is not None:  # noqa: SLF001
        conn = dlg._connection_factory(target)  # noqa: SLF001
        opened_here = False
        if not getattr(conn, "is_open", False):
            conn.open()
            opened_here = True
        return conn, opened_here
    if dlg._transport_registry is None:  # noqa: SLF001
        raise ProtocolError("No transport registry configured.")
    snap = adapter if adapter is not None else dlg._adapter_snapshot()  # noqa: SLF001
    prov = dlg._transport_registry.get(snap.provider_id)  # noqa: SLF001
    cfg = _build_target_transport_config(target, snap)
    return prov.open(cfg), True


def can_share_scan_connection(
    dlg: DtcManagerDialog,
    targets: list[DiagnosticTargetSpec],
    adapter: _AdapterSnapshot | None = None,
) -> bool:
    """Share one open connection across raw-CAN targets only (never J2534 ISO15765 or K-Line)."""
    if dlg._connection_factory is not None or not targets:  # noqa: SLF001
        return False
    hints = {(t.transport_hint or "").strip().lower() for t in targets}
    if hints != {"can"}:
        return False
    snap = adapter if adapter is not None else dlg._adapter_snapshot()  # noqa: SLF001
    # J2534 hardware ISO15765 accumulates per-(tx,rx) FLOW_CONTROL_FILTER slots on the channel
    # without releasing them; opening per target avoids ERR_EXCEEDED_LIMIT on PassThru DLLs.
    return not (snap.provider_id in {"j2534", "sm2"} and snap.interface == "iso15765")


def create_target_session(
    dlg: _DiagTransportDialog,
    target: DiagnosticTargetSpec,
    conn: TransportConnection,
) -> ProtocolSession:
    if dlg._protocol_registry is None:  # noqa: SLF001
        raise ProtocolError("No protocol registry configured.")
    proto_prov = dlg._protocol_registry.get(target.protocol_id)  # noqa: SLF001
    return proto_prov.create_session(conn, **dict(target.protocol_options or {}))


def run_on_target(
    dlg: DtcManagerDialog,
    tgt: DiagnosticTargetSpec,
    adapter: _AdapterSnapshot,
    catalog: DtcDescriptionCatalog,
    fn: Callable[[DiagnosticsProvider], _T],
) -> _T:
    with bus_exclusive_lease(dlg.controller, "dtc_manager"):
        conn, owns = open_target_connection(dlg, tgt, adapter)
        try:
            sess = create_target_session(dlg, tgt, conn)
            with sess:
                dprov = DiagnosticsProvider.for_session(
                    sess,
                    catalog=catalog,
                    target_id=tgt.target_id,
                    diagnostics_registry=dlg._diagnostics_registry,  # noqa: SLF001
                )
                return fn(dprov)
        finally:
            if owns:
                with contextlib.suppress(Exception):
                    conn.close()


def run_read_single_target(  # noqa: PLR0913
    dlg: DtcManagerDialog,
    tgt: DiagnosticTargetSpec,
    adapter: _AdapterSnapshot,
    catalog: DtcDescriptionCatalog,
    *,
    include_pending: bool,
    include_permanent: bool,
) -> tuple[list[tuple[str, str, DtcEntry]], str]:
    entries = run_on_target(
        dlg,
        tgt,
        adapter,
        catalog,
        lambda dprov: dprov.read_dtcs(
            include_pending=include_pending,
            include_permanent=include_permanent,
        ),
    )
    rows = [(tgt.name, tgt.protocol_id, e) for e in entries]
    msg = (
        f"Read {len(entries)} DTC(s) from {tgt.name}."
        if entries
        else f"No DTCs stored in {tgt.name}."
    )
    return rows, msg


def _format_scan_summary(
    *,
    rows: list[tuple[str, str, DtcEntry]],
    responded: int,
    total_targets: int,
    no_response_count: int,
    cancelled: bool,
) -> str:
    nr_note = f" ({no_response_count} no response)" if no_response_count else ""
    prefix = "Scan cancelled · " if cancelled else ""
    if rows:
        return (
            f"{prefix}Scanned {responded}/{total_targets} module(s){nr_note} · "
            f"found {len(rows)} DTC(s)."
        )
    if responded > 0:
        return f"{prefix}Scanned {responded}/{total_targets} module(s){nr_note} · no DTCs stored."
    if cancelled:
        return f"Scan cancelled ({responded}/{total_targets} module(s) checked)."
    return f"No modules responded ({total_targets} scanned). Check ignition and adapter connection."


_SCAN_IO_ERRORS = (ProtocolError, TransportError, IsoTpError, TimeoutError, OSError)


@dataclass
class _ScanAllState:
    total_targets: int = 0
    multi_bus: bool = False
    rows: list[tuple[str, str, DtcEntry]] = field(default_factory=list)
    row_target_ids: list[str] = field(default_factory=list)
    summaries: dict[str, TargetScanSummary] = field(default_factory=dict)
    responded: int = 0
    no_response_count: int = 0
    cancelled: bool = False
    opened_any: bool = False
    first_open_error: Exception | None = None
    first_io_error_kind: str = ""
    progress_index: int = 0


def _record_scan_io_error(
    state: _ScanAllState | None, exc: Exception, *, as_open_error: bool = False
) -> None:
    if state is None:
        return
    if as_open_error and state.first_open_error is None:
        state.first_open_error = exc
    if not state.first_io_error_kind:
        state.first_io_error_kind = dashboard_analytics.classify_diagnostic_error(exc)


def _query_one_scan_target(  # noqa: PLR0913
    dlg: DtcManagerDialog,
    tgt: DiagnosticTargetSpec,
    adapter: _AdapterSnapshot,
    catalog: DtcDescriptionCatalog,
    shared_conn: TransportConnection | None,
    *,
    include_pending: bool,
    include_permanent: bool,
    state: _ScanAllState | None = None,
) -> tuple[list[tuple[str, str, DtcEntry]] | None, bool]:
    conn = shared_conn
    owns = False
    multi_bus = bool(state.multi_bus) if state is not None else False
    if conn is None:
        try:
            conn, owns = open_target_connection(dlg, tgt, adapter)
        except _SCAN_IO_ERRORS as exc:
            if multi_bus and is_unsupported_protocol_error(exc):
                _record_scan_io_error(state, exc, as_open_error=True)
                return None, False
            raise
        if state is not None:
            state.opened_any = True
    try:
        sess = create_target_session(dlg, tgt, conn)
        with sess:
            dprov = DiagnosticsProvider.for_session(
                sess,
                catalog=catalog,
                target_id=tgt.target_id,
                diagnostics_registry=dlg._diagnostics_registry,  # noqa: SLF001
            )
            entries = dprov.read_dtcs(
                include_pending=include_pending,
                include_permanent=include_permanent,
                timeout_s=0.8,
            )
        return [(tgt.name, tgt.protocol_id, entry) for entry in entries], True
    except _SCAN_IO_ERRORS as exc:
        if shared_conn is not None and not getattr(shared_conn, "is_open", True):
            raise
        _record_scan_io_error(state, exc)
        return None, False
    finally:
        if owns:
            with contextlib.suppress(Exception):
                conn.close()


def _record_group_no_response(
    group: list[DiagnosticTargetSpec],
    state: _ScanAllState,
    exc: Exception,
) -> None:
    if state.first_open_error is None:
        state.first_open_error = exc
    if not state.first_io_error_kind:
        state.first_io_error_kind = dashboard_analytics.classify_diagnostic_error(exc)
    for tgt in group:
        state.summaries[tgt.target_id.strip().lower()] = TargetScanSummary(
            target_id=tgt.target_id,
            responded=False,
        )
    state.no_response_count += len(group)
    state.progress_index += len(group)


def _scan_target_group(  # noqa: PLR0913
    dlg: DtcManagerDialog,
    group: list[DiagnosticTargetSpec],
    adapter: _AdapterSnapshot,
    catalog: DtcDescriptionCatalog,
    state: _ScanAllState,
    *,
    include_pending: bool,
    include_permanent: bool,
    cancel_event: threading.Event | None,
    on_progress: Callable[[str], None] | None,
) -> None:
    shared_conn: TransportConnection | None = None
    shared_owns = False
    try:
        if can_share_scan_connection(dlg, group, adapter):
            try:
                shared_conn, shared_owns = open_target_connection(dlg, group[0], adapter)
            except _SCAN_IO_ERRORS as exc:
                if state.multi_bus and is_unsupported_protocol_error(exc):
                    _record_group_no_response(group, state, exc)
                    return
                raise
            state.opened_any = True
        for tgt in group:
            if cancel_event is not None and cancel_event.is_set():
                state.cancelled = True
                return
            state.progress_index += 1
            if on_progress is not None:
                on_progress(f"Scanning {state.progress_index}/{state.total_targets}: {tgt.name}...")
            tgt_rows, ok = _query_one_scan_target(
                dlg,
                tgt,
                adapter,
                catalog,
                shared_conn,
                include_pending=include_pending,
                include_permanent=include_permanent,
                state=state,
            )
            tid_key = tgt.target_id.strip().lower()
            if ok and tgt_rows is not None:
                state.responded += 1
                state.rows.extend(tgt_rows)
                state.row_target_ids.extend([tid_key] * len(tgt_rows))
                state.summaries[tid_key] = TargetScanSummary(
                    target_id=tgt.target_id,
                    responded=True,
                    entries=tuple(entry for _mod, _pid, entry in tgt_rows),
                )
            else:
                state.no_response_count += 1
                state.summaries[tid_key] = TargetScanSummary(
                    target_id=tgt.target_id,
                    responded=False,
                )
    finally:
        if shared_owns and shared_conn is not None:
            with contextlib.suppress(Exception):
                shared_conn.close()


def run_scan_all_targets_detailed(  # noqa: PLR0913
    dlg: DtcManagerDialog,
    targets: list[DiagnosticTargetSpec],
    adapter: _AdapterSnapshot,
    catalog: DtcDescriptionCatalog,
    *,
    include_pending: bool,
    include_permanent: bool,
    cancel_event: threading.Event | None = None,
    on_progress: Callable[[str], None] | None = None,
) -> _ScanAllPayload:
    can_targets = [t for t in targets if (t.transport_hint or "").strip().lower() == "can"]
    other_targets = [t for t in targets if (t.transport_hint or "").strip().lower() != "can"]
    groups = [g for g in (can_targets, other_targets) if g]
    state = _ScanAllState(total_targets=len(targets), multi_bus=len(groups) > 1)

    with bus_exclusive_lease(dlg.controller, "dtc_manager"):
        for group in groups:
            _scan_target_group(
                dlg,
                group,
                adapter,
                catalog,
                state,
                include_pending=include_pending,
                include_permanent=include_permanent,
                cancel_event=cancel_event,
                on_progress=on_progress,
            )
            if state.cancelled:
                break

    if not state.cancelled and not state.opened_any and state.first_open_error is not None:
        raise state.first_open_error

    msg = _format_scan_summary(
        rows=state.rows,
        responded=state.responded,
        total_targets=len(targets),
        no_response_count=state.no_response_count,
        cancelled=state.cancelled,
    )
    err_kind = (
        ""
        if state.responded > 0 or state.cancelled
        else (state.first_io_error_kind or "no_response")
    )
    return _ScanAllPayload(
        rows=state.rows,
        row_target_ids=state.row_target_ids,
        summaries=state.summaries,
        status=msg,
        responded_count=state.responded,
        cancelled=state.cancelled,
        error_kind=err_kind,
    )


def run_scan_all_targets(  # noqa: PLR0913
    dlg: DtcManagerDialog,
    targets: list[DiagnosticTargetSpec],
    adapter: _AdapterSnapshot,
    catalog: DtcDescriptionCatalog,
    *,
    include_pending: bool,
    include_permanent: bool,
    cancel_event: threading.Event | None = None,
    on_progress: Callable[[str], None] | None = None,
) -> tuple[list[tuple[str, str, DtcEntry]], str]:
    payload = run_scan_all_targets_detailed(
        dlg,
        targets,
        adapter,
        catalog,
        include_pending=include_pending,
        include_permanent=include_permanent,
        cancel_event=cancel_event,
        on_progress=on_progress,
    )
    return payload.rows, payload.status
