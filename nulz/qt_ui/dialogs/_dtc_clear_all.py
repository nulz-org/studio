"""Multi-module Clear DTC data models, classification helpers, and execution engine."""

from __future__ import annotations

import contextlib
import re
from dataclasses import dataclass
from typing import TYPE_CHECKING, Literal

from nulz import analytics as dashboard_analytics
from nulz.diagnostics import (
    DiagnosticsProvider,
    DiagnosticTargetSpec,
    DtcDescriptionCatalog,
    format_diagnostic_error,
)
from nulz.qt_ui.dialogs._dtc_dialog_transport import (
    bus_exclusive_lease,
    can_share_scan_connection,
    create_target_session,
    open_target_connection,
)
from nulz.qt_ui.dialogs._dtc_dialog_ui import (
    TargetScanSummary,
    _AdapterSnapshot,
    _opt_int,
    _ScanAllPayload,
)

if TYPE_CHECKING:
    import threading
    from collections.abc import Callable, Mapping, Sequence

    from nulz.protocols.base import DtcEntry
    from nulz.qt_ui.dialogs.dtc_manager_dialog import DtcManagerDialog
    from nulz.transport.base import TransportConnection

ModuleClearStatus = Literal["cleared", "skipped", "failed"]

_POWERTRAIN_TOKENS = frozenset(
    {"ecm", "pcm", "dme", "engine", "powertrain", "tcm", "tcu", "transmission"}
)
_TOKEN_SPLIT_RE = re.compile(r"[^a-z0-9]+")
_NON_CLEARABLE_DTC_STATUSES = frozenset({"permanent"})
_ACTIVE_DTC_STATUSES = frozenset({"confirmed", "active", "current"})


@dataclass(frozen=True)
class ModuleClearOutcome:
    """Outcome for one compatible module during a multi-module Clear DTC run."""

    target_id: str
    target_name: str
    status: ModuleClearStatus
    detail: str = ""
    technical_detail: str = ""
    cancelled: bool = False
    error_kind: str = ""


@dataclass(frozen=True)
class ClearAllReport:
    """Aggregated per-module summary returned by multi-module Clear DTC execution."""

    outcomes: tuple[ModuleClearOutcome, ...]
    cancelled: bool = False

    @property
    def cleared(self) -> tuple[ModuleClearOutcome, ...]:
        return tuple(o for o in self.outcomes if o.status == "cleared")

    @property
    def failed(self) -> tuple[ModuleClearOutcome, ...]:
        return tuple(o for o in self.outcomes if o.status == "failed")

    @property
    def skipped(self) -> tuple[ModuleClearOutcome, ...]:
        return tuple(o for o in self.outcomes if o.status == "skipped")

    @property
    def cleared_target_ids(self) -> frozenset[str]:
        return frozenset(
            o.target_id.strip().lower() for o in self.outcomes if o.status == "cleared"
        )

    @property
    def succeeded_fully(self) -> bool:
        return bool(self.cleared) and not self.failed and not self.cancelled


def is_powertrain_target(target: DiagnosticTargetSpec) -> bool:
    """Return True when ``target`` represents an ECM/powertrain controller.

    Uses standard OBD-II / ISO 15765-4 / ISO 14230 addressing and universal module
    role tokens so core code stays vendor-agnostic.
    """
    if (target.protocol_id or "").strip().lower() == "obd2":
        return True
    tx_id = _opt_int(target.protocol_options, "tx_id")
    rx_id = _opt_int(target.protocol_options, "rx_id")
    if tx_id in {0x7E0, 0x7E1, 0x7DF} or rx_id in {0x7E8, 0x7E9}:
        return True
    hint = (target.transport_hint or "").strip().lower()
    if hint == "kline" and _opt_int(target.protocol_options, "target_addr") == 0x10:
        return True
    for text in (target.target_id, target.name):
        tokens = {tok for tok in _TOKEN_SPLIT_RE.split((text or "").lower()) if tok}
        if tokens & _POWERTRAIN_TOKENS:
            return True
    return False


def has_clearable_dtcs(entries: Sequence[DtcEntry]) -> bool:
    """Return True when ``entries`` includes at least one non-permanent DTC."""
    return any(
        (entry.status or "").strip().lower() not in _NON_CLEARABLE_DTC_STATUSES for entry in entries
    )


def format_target_bus_protocol(target: DiagnosticTargetSpec) -> str:
    """Format a compact protocol/bus/address tag for the clear confirmation table."""
    proto = (target.protocol_id or "").strip()
    bus = (target.transport_hint or "").strip().upper()
    tx_id = _opt_int(target.protocol_options, "tx_id")
    rx_id = _opt_int(target.protocol_options, "rx_id")
    target_addr = _opt_int(target.protocol_options, "target_addr")
    addr = ""
    if tx_id >= 0 and rx_id >= 0:
        addr = f"0x{tx_id:X}/0x{rx_id:X}"
    elif target_addr >= 0:
        addr = f"0x{target_addr:02X}"
    bus_addr = " ".join(part for part in (bus, addr) if part)
    return " · ".join(part for part in (proto, bus_addr) if part)


def format_scan_badge(summary: TargetScanSummary | None) -> tuple[str, str | None, str]:
    """Return ``(badge_text, color_hex, tooltip)`` for one module's last scan state."""
    if summary is None:
        return ("Not scanned", None, "Module has not been scanned yet.")
    if not summary.responded:
        return ("No response", None, "Module did not respond during the last scan.")
    if not summary.entries:
        return ("No DTCs", None, "No DTCs reported during the last scan.")

    clearable = [
        e
        for e in summary.entries
        if (e.status or "").strip().lower() not in _NON_CLEARABLE_DTC_STATUSES
    ]
    permanent = [
        e
        for e in summary.entries
        if (e.status or "").strip().lower() in _NON_CLEARABLE_DTC_STATUSES
    ]
    tip_lines = [f"{e.code} ({e.status.upper()})" for e in summary.entries[:12]]
    if len(summary.entries) > 12:
        tip_lines.append(f"... +{len(summary.entries) - 12} more")
    tooltip = "\n".join(tip_lines)

    if clearable:
        has_active = any(
            (e.status or "").strip().lower() in _ACTIVE_DTC_STATUSES for e in clearable
        )
        color = "#ef4444" if has_active else "#d97706"
        label = f"{len(clearable)} DTC(s)"
        if permanent:
            label += f" + {len(permanent)} permanent"
        return (label, color, tooltip)

    return (
        f"{len(permanent)} permanent",
        "#f97316",
        f"{tooltip}\nPermanent DTCs cannot be cleared by scan tools.",
    )


def format_clear_error_detail(exc: Exception, *, target_name: str) -> tuple[str, str]:
    """Return concise ``(detail, technical_detail)`` for a per-module clear failure."""
    user_msg, tech = format_diagnostic_error(exc, action="Clear DTCs", target_name=target_name)
    scoped_prefix = f"Clear DTCs failed ({target_name}): "
    generic_prefix = "Clear DTCs failed: "
    if user_msg.startswith(scoped_prefix):
        detail = user_msg.removeprefix(scoped_prefix)
    elif user_msg.startswith(generic_prefix):
        detail = user_msg.removeprefix(generic_prefix)
    else:
        detail = user_msg
    detail = detail.strip()
    if detail and detail[0].islower():
        detail = detail[0].upper() + detail[1:]
    return detail or "Clear DTCs failed.", tech


def format_clear_all_status(report: ClearAllReport) -> tuple[str, str]:
    """Format concise status-bar text and detailed failure tooltip for ``report``."""
    n_cleared = len(report.cleared)
    n_failed = len(report.failed)
    n_skipped = len(report.skipped)
    n_cancelled = sum(1 for o in report.outcomes if o.cancelled)
    n_selected = n_cleared + n_failed + n_cancelled

    if report.cancelled:
        parts = [f"{n_cleared} cleared"]
        if n_failed:
            parts.append(f"{n_failed} failed")
        if n_skipped:
            parts.append(f"{n_skipped} skipped")
        status = f"Clear cancelled · {' · '.join(parts)}."
    elif n_failed == 0 and n_cleared > 0:
        skip_note = f" ({n_skipped} skipped)" if n_skipped else ""
        status = f"Cleared DTCs on {n_cleared}/{n_selected} selected module(s){skip_note}."
    elif n_cleared == 0 and n_failed > 0:
        skip_note = f" ({n_skipped} skipped)" if n_skipped else ""
        status = f"Clear DTCs failed on all {n_failed} selected module(s){skip_note}."
    elif n_cleared > 0 and n_failed > 0:
        parts = [f"Cleared {n_cleared}/{n_selected} selected module(s)", f"{n_failed} failed"]
        if n_skipped:
            parts.append(f"{n_skipped} skipped")
        status = f"{' · '.join(parts)}."
    else:
        status = "No modules were cleared."

    fail_lines = [f"{o.target_name}: {o.technical_detail or o.detail}" for o in report.failed]
    return status, "\n".join(fail_lines)


def scan_all_analytics_props(payload: _ScanAllPayload) -> dict[str, object]:
    """Build sanitized aggregate analytics payload for a multi-module Scan All run."""
    if payload.cancelled:
        return {
            "scope": "all",
            "dtcs_found_count": len(payload.rows),
            "outcome": "cancelled",
        }
    if payload.responded_count <= 0:
        return {
            "scope": "all",
            "dtcs_found_count": 0,
            "outcome": "failed",
            "error_kind": dashboard_analytics.sanitize_error_kind(
                payload.error_kind, default="no_response"
            ),
        }
    return {
        "scope": "all",
        "dtcs_found_count": len(payload.rows),
        "outcome": "ok",
    }


def clear_all_analytics_props(report: ClearAllReport) -> dict[str, object]:
    """Build sanitized aggregate analytics payload for a multi-module Clear DTC run."""
    if report.cancelled:
        outcome = "cancelled"
    elif report.succeeded_fully:
        outcome = "ok"
    elif report.cleared and report.failed:
        outcome = "partial"
    else:
        outcome = "failed"
    props: dict[str, object] = {
        "scope": "all",
        "outcome": outcome,
        "cleared_count": len(report.cleared),
        "failed_count": len(report.failed),
        "skipped_count": len(report.skipped),
    }
    if outcome in {"failed", "partial"}:
        kinds = {
            safe
            for o in report.failed
            if (safe := dashboard_analytics.sanitize_error_kind(o.error_kind))
        }
        if len(kinds) == 1:
            props["error_kind"] = next(iter(kinds))
        elif len(kinds) > 1:
            props["error_kind"] = "mixed"
    return props


def _clear_one_target(
    dlg: DtcManagerDialog,
    tgt: DiagnosticTargetSpec,
    adapter: _AdapterSnapshot,
    catalog: DtcDescriptionCatalog,
    shared_conn: TransportConnection | None,
) -> tuple[ModuleClearOutcome, bool]:
    conn = shared_conn
    owns = False
    if conn is None:
        try:
            conn, owns = open_target_connection(dlg, tgt, adapter)
        except Exception as exc:  # noqa: BLE001
            detail, tech = format_clear_error_detail(exc, target_name=tgt.name)
            return (
                ModuleClearOutcome(
                    target_id=tgt.target_id,
                    target_name=tgt.name,
                    status="failed",
                    detail=detail,
                    technical_detail=tech,
                    error_kind=dashboard_analytics.classify_diagnostic_error(exc),
                ),
                False,
            )
    try:
        sess = create_target_session(dlg, tgt, conn)
        with sess:
            dprov = DiagnosticsProvider.for_session(
                sess,
                catalog=catalog,
                target_id=tgt.target_id,
                diagnostics_registry=dlg._diagnostics_registry,  # noqa: SLF001
            )
            cleared = bool(dprov.clear_dtcs(confirmed=True))
        if cleared:
            return (
                ModuleClearOutcome(
                    target_id=tgt.target_id,
                    target_name=tgt.name,
                    status="cleared",
                    detail="DTCs cleared.",
                ),
                False,
            )
        return (
            ModuleClearOutcome(
                target_id=tgt.target_id,
                target_name=tgt.name,
                status="failed",
                detail="Module declined clear request.",
                technical_detail="clear_dtcs() returned False",
                error_kind="declined",
            ),
            False,
        )
    except Exception as exc:  # noqa: BLE001
        detail, tech = format_clear_error_detail(exc, target_name=tgt.name)
        conn_broken = shared_conn is not None and not getattr(shared_conn, "is_open", True)
        return (
            ModuleClearOutcome(
                target_id=tgt.target_id,
                target_name=tgt.name,
                status="failed",
                detail=detail,
                technical_detail=tech,
                error_kind=dashboard_analytics.classify_diagnostic_error(exc),
            ),
            conn_broken,
        )
    finally:
        if owns:
            with contextlib.suppress(Exception):
                conn.close()


@dataclass
class _ClearAllProgress:
    total_selected: int
    index: int = 0
    cancelled: bool = False


def _mark_cancelled(
    targets: Sequence[DiagnosticTargetSpec],
    outcomes_by_id: dict[str, ModuleClearOutcome],
    progress: _ClearAllProgress,
) -> None:
    progress.cancelled = True
    for rem in targets:
        key = rem.target_id.strip().lower()
        if key not in outcomes_by_id:
            outcomes_by_id[key] = ModuleClearOutcome(
                target_id=rem.target_id,
                target_name=rem.name,
                status="skipped",
                detail="Cancelled before clearing.",
                cancelled=True,
            )


def _fail_targets_with_error(
    targets: Sequence[DiagnosticTargetSpec],
    exc: Exception,
    outcomes_by_id: dict[str, ModuleClearOutcome],
    progress: _ClearAllProgress,
) -> None:
    err_kind = dashboard_analytics.classify_diagnostic_error(exc)
    for tgt in targets:
        detail, tech = format_clear_error_detail(exc, target_name=tgt.name)
        outcomes_by_id[tgt.target_id.strip().lower()] = ModuleClearOutcome(
            target_id=tgt.target_id,
            target_name=tgt.name,
            status="failed",
            detail=detail,
            technical_detail=tech,
            error_kind=err_kind,
        )
        progress.index += 1


def _fail_targets_bus_lost(
    targets: Sequence[DiagnosticTargetSpec],
    lost_tech: str,
    outcomes_by_id: dict[str, ModuleClearOutcome],
    progress: _ClearAllProgress,
) -> None:
    for rem in targets:
        outcomes_by_id[rem.target_id.strip().lower()] = ModuleClearOutcome(
            target_id=rem.target_id,
            target_name=rem.name,
            status="failed",
            detail="Shared bus connection lost.",
            technical_detail=lost_tech,
            error_kind="device_disconnected",
        )
        progress.index += 1


def _clear_target_group(  # noqa: PLR0913
    dlg: DtcManagerDialog,
    group: list[DiagnosticTargetSpec],
    *,
    adapter: _AdapterSnapshot,
    catalog: DtcDescriptionCatalog,
    outcomes_by_id: dict[str, ModuleClearOutcome],
    progress: _ClearAllProgress,
    cancel_event: threading.Event | None,
    on_progress: Callable[[str], None] | None,
) -> None:
    if cancel_event is not None and cancel_event.is_set():
        _mark_cancelled(group, outcomes_by_id, progress)
        return

    shared_conn: TransportConnection | None = None
    shared_owns = False
    try:
        if can_share_scan_connection(dlg, group, adapter):
            try:
                shared_conn, shared_owns = open_target_connection(dlg, group[0], adapter)
            except Exception as exc:  # noqa: BLE001
                _fail_targets_with_error(group, exc, outcomes_by_id, progress)
                return

        for idx, tgt in enumerate(group):
            if cancel_event is not None and cancel_event.is_set():
                _mark_cancelled(group[idx:], outcomes_by_id, progress)
                return
            progress.index += 1
            if on_progress is not None:
                on_progress(f"Clearing {progress.index}/{progress.total_selected}: {tgt.name}...")
            outcome, conn_broken = _clear_one_target(dlg, tgt, adapter, catalog, shared_conn)
            outcomes_by_id[tgt.target_id.strip().lower()] = outcome
            if conn_broken:
                lost_tech = outcome.technical_detail or outcome.detail
                _fail_targets_bus_lost(group[idx + 1 :], lost_tech, outcomes_by_id, progress)
                return
    finally:
        if shared_owns and shared_conn is not None:
            with contextlib.suppress(Exception):
                shared_conn.close()


def _dedupe_selected_targets(
    selected_targets: Sequence[DiagnosticTargetSpec],
) -> list[DiagnosticTargetSpec]:
    selected_list: list[DiagnosticTargetSpec] = []
    seen_sel: set[str] = set()
    for tgt in selected_targets:
        key = tgt.target_id.strip().lower()
        if key not in seen_sel and tgt.supports_clear:
            seen_sel.add(key)
            selected_list.append(tgt)
    return selected_list


def _assemble_clear_report(
    source_targets: Sequence[DiagnosticTargetSpec],
    selected_list: Sequence[DiagnosticTargetSpec],
    outcomes_by_id: Mapping[str, ModuleClearOutcome],
    *,
    cancelled: bool,
) -> ClearAllReport:
    ordered_universe: list[DiagnosticTargetSpec] = []
    seen_all: set[str] = set()
    for tgt in (*source_targets, *selected_list):
        key = tgt.target_id.strip().lower()
        if key not in seen_all:
            seen_all.add(key)
            ordered_universe.append(tgt)

    ordered_outcomes: list[ModuleClearOutcome] = []
    for tgt in ordered_universe:
        key = tgt.target_id.strip().lower()
        existing = outcomes_by_id.get(key)
        if existing is not None:
            ordered_outcomes.append(existing)
            continue
        detail = (
            "Clearing DTCs not supported by module." if not tgt.supports_clear else "Not selected."
        )
        ordered_outcomes.append(
            ModuleClearOutcome(
                target_id=tgt.target_id,
                target_name=tgt.name,
                status="skipped",
                detail=detail,
            )
        )
    return ClearAllReport(outcomes=tuple(ordered_outcomes), cancelled=cancelled)


def run_clear_all_targets(  # noqa: PLR0913
    dlg: DtcManagerDialog,
    selected_targets: Sequence[DiagnosticTargetSpec],
    adapter: _AdapterSnapshot,
    catalog: DtcDescriptionCatalog,
    *,
    all_targets: Sequence[DiagnosticTargetSpec] | None = None,
    cancel_event: threading.Event | None = None,
    on_progress: Callable[[str], None] | None = None,
) -> ClearAllReport:
    """Clear DTCs sequentially across ``selected_targets`` with shared bus reuse and cancel."""
    selected_list = _dedupe_selected_targets(selected_targets)
    can_targets = [t for t in selected_list if (t.transport_hint or "").strip().lower() == "can"]
    other_targets = [t for t in selected_list if (t.transport_hint or "").strip().lower() != "can"]
    groups = [g for g in (can_targets, other_targets) if g]

    outcomes_by_id: dict[str, ModuleClearOutcome] = {}
    progress = _ClearAllProgress(total_selected=len(selected_list))

    with bus_exclusive_lease(dlg.controller, "dtc_manager"):
        for grp_idx, group in enumerate(groups):
            if cancel_event is not None and cancel_event.is_set():
                for rem_group in groups[grp_idx:]:
                    _mark_cancelled(rem_group, outcomes_by_id, progress)
                break
            _clear_target_group(
                dlg,
                group,
                adapter=adapter,
                catalog=catalog,
                outcomes_by_id=outcomes_by_id,
                progress=progress,
                cancel_event=cancel_event,
                on_progress=on_progress,
            )
            if progress.cancelled:
                for rem_group in groups[grp_idx + 1 :]:
                    _mark_cancelled(rem_group, outcomes_by_id, progress)
                break

    source_targets = all_targets if all_targets is not None else selected_targets
    return _assemble_clear_report(
        source_targets,
        selected_list,
        outcomes_by_id,
        cancelled=progress.cancelled,
    )
