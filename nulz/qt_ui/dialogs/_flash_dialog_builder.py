"""Custom ROM Builder, write-constraint audit, and Image Match helpers for FlashDialog."""

from __future__ import annotations

from dataclasses import dataclass, replace
from typing import TYPE_CHECKING

from nulz_studio_sdk.flashing import FlashWriteConstraints, ProtectedWriteWindow
from PySide6.QtWidgets import QMessageBox

from nulz.flashing.constraints import (
    WriteConstraintEvaluation,
    aggregate_full_write_requirement,
    evaluate_provider_write_constraints,
)
from nulz.qt_ui.dialogs._flash_dialog_ui import (
    canonical_transport_options,
    reset_ecu_session_state,
)
from nulz.qt_ui.rom_builder._dialog_helpers import format_non_redundant_flash_hint
from nulz.rom.defs import RomDefinition
from nulz.rom.overlays import materialize_rom_overlay

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping
    from pathlib import Path

    from nulz_studio_sdk.rom_overlays import RomImageResolution
    from PySide6.QtWidgets import QLabel, QPushButton

    from nulz.flashing import FlashCapabilities, FlashOperation
    from nulz.plugins.api import FlashProvider
    from nulz.qt_ui.dialogs._flash_confirm_dialogs import FlashConfirmDialog
    from nulz.qt_ui.dialogs.flash_dialog import FlashDialog
    from nulz.qt_ui.rom_builder.dialog import RomBuilderDialogOutcome
    from nulz.qt_ui.widgets.pill_badge import PillBadge

_VBAT_WARN_THRESHOLD_V = 11.8

_MATCH_KIND_LABELS: dict[str, str] = {
    "known_stock": "Known Stock",
    "calibration_variant": "Calibration Variant",
    "patched": "Patched ROM",
    "superseded": "Superseded Upgrade",
}


@dataclass(frozen=True)
class PendingEditorOpen:
    """Deferred in-memory ROM open executed cleanly after ``FlashDialog.exec()`` unwinds."""

    rom_bytes: bytes
    suggested_save_path: Path | None = None


@dataclass(frozen=True)
class ConfirmRefreshState:
    """Refreshed confirmation-dialog state recomputed after checksum recalculation."""

    warnings: list[str]
    blockers: list[str]
    write_mode_options: list[tuple[str, str]] | None = None
    write_mode_note: str = ""
    lock_write_mode: bool = False


def _def_matches_expected_xmlid(defn: RomDefinition, expected_xmlid: str) -> bool:
    target = expected_xmlid.strip().upper()
    if not target:
        return True
    return defn.rom_id.xmlid.strip().upper() == target


def _lookup_matching_definition(
    definition_lookup: Callable[[str], RomDefinition | None] | None,
    xmlid: str,
    expected_xmlid: str,
) -> RomDefinition | None:
    key = xmlid.strip()
    if definition_lookup is None or not key:
        return None
    try:
        cand = definition_lookup(key)
    except Exception:  # noqa: BLE001
        return None
    if isinstance(cand, RomDefinition) and _def_matches_expected_xmlid(cand, expected_xmlid):
        return cand
    return None


def reconcile_dialog_rom_target(
    resolved_def: RomDefinition | None,
    resolved_res: RomImageResolution | None,
    explicit_res: RomImageResolution | None,
    *,
    definition_lookup: Callable[[str], RomDefinition | None] | None = None,
) -> tuple[RomDefinition | None, RomImageResolution | None]:
    """Synchronize ``RomDefinition`` and ``RomImageResolution`` when explicit resolution exists."""
    if explicit_res is None:
        return resolved_def, resolved_res
    expected_xmlid = (explicit_res.resolved_xmlid or "").strip()
    base_def: RomDefinition | None = None
    already_materialized = False
    if isinstance(explicit_res.base_definition, RomDefinition) and _def_matches_expected_xmlid(
        explicit_res.base_definition, expected_xmlid
    ):
        base_def = explicit_res.base_definition
    if base_def is None:
        base_def = _lookup_matching_definition(
            definition_lookup, explicit_res.base_xmlid, expected_xmlid
        )
    if (
        base_def is None
        and resolved_res is not None
        and isinstance(resolved_res.base_definition, RomDefinition)
        and _def_matches_expected_xmlid(resolved_res.base_definition, expected_xmlid)
    ):
        base_def = resolved_res.base_definition
    if (
        base_def is None
        and resolved_def is not None
        and _def_matches_expected_xmlid(resolved_def, expected_xmlid)
    ):
        base_def = resolved_def
        already_materialized = True

    matching_res: RomImageResolution | None = (
        resolved_res
        if resolved_res is not None
        and (
            not expected_xmlid
            or not resolved_res.resolved_xmlid.strip()
            or resolved_res.resolved_xmlid.strip().upper() == expected_xmlid.upper()
        )
        else None
    )
    eff_overlay = (
        explicit_res.overlay
        if explicit_res.overlay is not None
        else (matching_res.overlay if matching_res is not None else None)
    )
    eff_code_layout = explicit_res.code_layout_id or (
        matching_res.code_layout_id if matching_res is not None else ""
    )
    eff_cs_layout = explicit_res.checksum_layout_id or (
        matching_res.checksum_layout_id if matching_res is not None else ""
    )
    if base_def is None:
        return None, replace(
            explicit_res,
            base_definition=None,
            code_layout_id=eff_code_layout,
            checksum_layout_id=eff_cs_layout,
            overlay=eff_overlay,
        )

    eff_res = replace(
        explicit_res,
        base_definition=None if already_materialized else base_def,
        base_xmlid=explicit_res.base_xmlid or base_def.rom_id.xmlid,
        code_layout_id=eff_code_layout,
        checksum_layout_id=eff_cs_layout,
        overlay=eff_overlay,
    )
    if already_materialized and explicit_res.overlay is None:
        synced_def = replace(
            base_def,
            match_kind=eff_res.match_kind,
            code_layout_id=eff_res.code_layout_id or base_def.code_layout_id,
            checksum_layout_id=eff_res.checksum_layout_id or base_def.checksum_layout_id,
        )
        return synced_def, eff_res
    try:
        return materialize_rom_overlay(base_def, eff_res), eff_res
    except ValueError:
        clean_res = replace(eff_res, overlay=None)
        if already_materialized:
            synced_def = replace(
                base_def,
                match_kind=clean_res.match_kind,
                code_layout_id=clean_res.code_layout_id or base_def.code_layout_id,
                checksum_layout_id=clean_res.checksum_layout_id or base_def.checksum_layout_id,
            )
            return synced_def, clean_res
        return materialize_rom_overlay(base_def, clean_res), clean_res


class FlashDialogBuilderFields:
    """Typed callback and ROM Builder attributes mixed into ``FlashDialog``."""

    _on_active_rom_changed: Callable[[], None] | None
    _live_bus_conflict_provider: Callable[[], str] | None
    _on_disconnect_live_bus: Callable[[], None] | None
    _on_open_connection_settings: Callable[[], None] | None
    _on_flashing_active_changed: Callable[[bool], None] | None
    _on_rom_read: Callable[[bytes, Path | None], None] | None
    _on_notify: Callable[[str, str, str], None] | None
    _get_dir: Callable[[str], str] | None
    _remember_dir: Callable[[str, str | Path], None] | None
    _has_rom_builders: Callable[[], bool] | None
    _on_open_rom_builder: Callable[..., RomBuilderDialogOutcome | None] | None
    _target_write_constraints: FlashWriteConstraints | None
    _builder_write_constraints: FlashWriteConstraints | None
    _effective_requires_full_write: bool
    _effective_full_write_reason: str
    _last_write_constraints_error: str
    _target_path: Path | None
    _prefer_readback_for_builder: bool
    _pending_open_in_editor: PendingEditorOpen | None
    image_match_label: QLabel
    image_match_constraint_chip: PillBadge
    customize_rom_btn: QPushButton


def sync_dialog_connection_settings(  # noqa: PLR0913
    dlg: FlashDialog,
    *,
    provider_id: str,
    interface: str,
    channel: str,
    bitrate: int | None = None,
    channel_label: str = "",
    transport_options: Mapping[str, object] | None = None,
) -> None:
    prev_conn = (
        dlg._transport_provider.lower(),  # noqa: SLF001
        dlg._transport_interface.lower(),  # noqa: SLF001
        dlg._channel,  # noqa: SLF001
        canonical_transport_options(dlg._transport_options),  # noqa: SLF001
    )
    dlg._transport_provider = provider_id.strip()  # noqa: SLF001
    dlg._transport_interface = interface.strip()  # noqa: SLF001
    dlg._channel = channel.strip()  # noqa: SLF001
    if bitrate is not None and int(bitrate) > 0:
        dlg._bitrate = int(bitrate)  # noqa: SLF001
    dlg._channel_label = channel_label.strip() if dlg._channel else ""  # noqa: SLF001
    if transport_options is not None:
        dlg._transport_options = dict(transport_options)  # noqa: SLF001
    new_conn = (
        dlg._transport_provider.lower(),  # noqa: SLF001
        dlg._transport_interface.lower(),  # noqa: SLF001
        dlg._channel,  # noqa: SLF001
        canonical_transport_options(dlg._transport_options),  # noqa: SLF001
    )
    if new_conn != prev_conn:
        reset_ecu_session_state(dlg)
    dlg._refresh_bus_conflict_banner()  # noqa: SLF001
    dlg._refresh_connection_summary()  # noqa: SLF001
    dlg._run_local_image_audit()  # noqa: SLF001
    dlg._sync_controls()  # noqa: SLF001


def on_flash_kline_baud_changed(dlg: FlashDialog) -> None:
    prov = dlg.selected_provider()
    set_fn = getattr(prov, "set_read_baudrate", None) if prov is not None else None
    val = dlg.kline_baud_combo.currentData()
    if callable(set_fn) and val is not None:
        try:
            set_fn(int(val))
        except Exception as exc:  # noqa: BLE001
            dlg._append_log(f"Failed to set K-Line read baud: {exc}")  # noqa: SLF001
    dlg._refresh_connection_summary()  # noqa: SLF001


def on_flash_disconnect_bus_clicked(dlg: FlashDialog) -> None:
    if dlg._on_disconnect_live_bus is not None:  # noqa: SLF001
        try:
            dlg._on_disconnect_live_bus()  # noqa: SLF001
        except Exception as exc:  # noqa: BLE001
            dlg._append_log(f"Failed to disconnect live telemetry: {exc}")  # noqa: SLF001
    dlg._refresh_bus_conflict_banner()  # noqa: SLF001
    dlg._sync_controls()  # noqa: SLF001


def select_dialog_provider(dlg: FlashDialog, provider_id: str) -> bool:
    target = provider_id.strip().lower()
    for idx in range(dlg.provider_combo.count()):
        if str(dlg.provider_combo.itemData(idx) or "").strip().lower() == target:
            prev_idx = dlg.provider_combo.currentIndex()
            dlg.provider_combo.setCurrentIndex(idx)
            if prev_idx == idx or dlg.provider_combo.signalsBlocked():
                dlg._on_provider_changed()  # noqa: SLF001
            return True
    return False


def init_flash_callbacks(  # noqa: PLR0913
    dlg: FlashDialog,
    *,
    on_active_rom_changed: Callable[[], None] | None,
    live_bus_conflict_provider: Callable[[], str] | None,
    on_disconnect_live_bus: Callable[[], None] | None,
    on_open_connection_settings: Callable[[], None] | None,
    on_flashing_active_changed: Callable[[bool], None] | None,
    on_rom_read: Callable[[bytes, Path | None], None] | None,
    on_notify: Callable[[str, str, str], None] | None,
    get_dir: Callable[[str], str] | None,
    remember_dir: Callable[[str, str | Path], None] | None,
    has_rom_builders: Callable[[], bool] | None,
    on_open_rom_builder: Callable[..., RomBuilderDialogOutcome | None] | None,
) -> None:
    dlg._on_active_rom_changed = on_active_rom_changed  # noqa: SLF001
    dlg._live_bus_conflict_provider = live_bus_conflict_provider  # noqa: SLF001
    dlg._on_disconnect_live_bus = on_disconnect_live_bus  # noqa: SLF001
    dlg._on_open_connection_settings = on_open_connection_settings  # noqa: SLF001
    dlg._on_flashing_active_changed = on_flashing_active_changed  # noqa: SLF001
    dlg._on_rom_read = on_rom_read  # noqa: SLF001
    dlg._on_notify = on_notify  # noqa: SLF001
    dlg._get_dir = get_dir  # noqa: SLF001
    dlg._remember_dir = remember_dir  # noqa: SLF001
    dlg._has_rom_builders = has_rom_builders  # noqa: SLF001
    dlg._on_open_rom_builder = on_open_rom_builder  # noqa: SLF001


def _dedup_windows(
    *groups: tuple[ProtectedWriteWindow, ...],
) -> tuple[ProtectedWriteWindow, ...]:
    seen: set[tuple[int, int, str, str]] = set()
    out: list[ProtectedWriteWindow] = []
    for grp in groups:
        for win in grp:
            key = (win.start, win.end, win.label, win.reason)
            if key not in seen:
                seen.add(key)
                out.append(win)
    return tuple(out)


def evaluate_dialog_write_constraints(
    dlg: FlashDialog,
    img: bytes,
    prov: FlashProvider | None,
    caps: FlashCapabilities | None,
) -> None:
    """Evaluate and persist merged builder + provider ``FlashWriteConstraints`` on ``dlg``."""
    if not img:
        dlg._target_write_constraints = None  # noqa: SLF001
        dlg._effective_requires_full_write = False  # noqa: SLF001
        dlg._effective_full_write_reason = ""  # noqa: SLF001
        dlg._last_write_constraints_error = ""  # noqa: SLF001
        return

    builder_wc = dlg._builder_write_constraints  # noqa: SLF001
    prov_eval = (
        evaluate_provider_write_constraints(
            prov,
            img,
            caps=caps,
            reference_image=dlg._best_reference_for_target(),  # noqa: SLF001
            resolution=dlg._target_resolution,  # noqa: SLF001
            rom_definition=dlg._rom_definition,  # noqa: SLF001
        )
        if prov is not None and caps is not None
        else WriteConstraintEvaluation()
    )
    prov_wc = prov_eval.constraints
    windows = _dedup_windows(
        builder_wc.cal_only_blocked_windows if builder_wc is not None else (),
        prov_wc.cal_only_blocked_windows if prov_wc is not None else (),
    )
    cmd_hint = (prov_wc.flash_command_hint if prov_wc is not None else "") or (
        builder_wc.flash_command_hint if builder_wc is not None else ""
    )
    builder_req_full = bool(builder_wc is not None and builder_wc.requires_full_write)
    cal_range = caps.cal_region_range if caps is not None else None
    merged_base = FlashWriteConstraints(
        requires_full_write=bool(prov_eval.requires_full_write or builder_req_full),
        full_write_reason="",
        cal_only_blocked_windows=windows,
        flash_command_hint=cmd_hint,
    )
    cal_blocked = bool(cal_range is not None and merged_base.blocks_cal_region(cal_range))
    req_full = bool(merged_base.requires_full_write or cal_blocked)

    reason = (
        prov_eval.reason
        or (builder_wc.full_write_reason if builder_wc is not None else "")
        or (prov_wc.full_write_reason if prov_wc is not None else "")
    )
    if req_full and not reason and cal_blocked:
        reason = (
            "Occupied custom patch window overlaps the calibration region; "
            "calibration-only write is blocked and full flash write is required."
        )

    merged_wc: FlashWriteConstraints | None = None
    if req_full or windows or cmd_hint or builder_wc is not None or prov_wc is not None:
        merged_wc = FlashWriteConstraints(
            requires_full_write=req_full,
            full_write_reason=reason,
            cal_only_blocked_windows=windows,
            flash_command_hint=cmd_hint,
        )
    merged_eval = WriteConstraintEvaluation(
        constraints=merged_wc,
        requires_full_write=req_full,
        reason=reason,
        error=prov_eval.error,
    )
    eff_full, eff_reason = aggregate_full_write_requirement(
        rom_id_mismatch=bool(dlg._last_rom_id_mismatch),  # noqa: SLF001
        rom_definition=dlg._rom_definition,  # noqa: SLF001
        resolution=dlg._target_resolution,  # noqa: SLF001
        advisory_supersession=dlg._detected_supersession,  # noqa: SLF001
        constraint_eval=merged_eval,
    )
    dlg._target_write_constraints = merged_wc  # noqa: SLF001
    dlg._effective_requires_full_write = eff_full  # noqa: SLF001
    dlg._effective_full_write_reason = eff_reason or reason  # noqa: SLF001
    dlg._last_write_constraints_error = prov_eval.error  # noqa: SLF001


def refresh_image_match_status(dlg: FlashDialog) -> None:
    """Update the ``Image Match`` status row and Full Write Only chip in ``FlashDialog``."""
    if not dlg._target_image:  # noqa: SLF001
        dlg.image_match_label.setText("Image Match: --")
        dlg.image_match_label.setToolTip("")
        dlg.image_match_constraint_chip.setVisible(False)
        return

    res = dlg._target_resolution  # noqa: SLF001
    defn = dlg._rom_definition  # noqa: SLF001
    match_kind = (
        res.match_kind if res is not None else (defn.match_kind if defn is not None else "")
    )
    layout_id = (
        res.code_layout_id
        if res is not None and res.code_layout_id
        else (defn.code_layout_id if defn is not None else "")
    )
    cs_id = (
        res.checksum_layout_id
        if res is not None and res.checksum_layout_id
        else (defn.checksum_layout_id if defn is not None else "")
    )
    features = (
        res.overlay.detected_features
        if res is not None and res.overlay is not None
        else (defn.detected_features if defn is not None else ())
    )

    parts: list[str] = []
    if match_kind:
        parts.append(_MATCH_KIND_LABELS.get(match_kind, match_kind))
    elif defn is not None:
        parts.append("Known Stock")
    else:
        parts.append("Unrecognized")
    if layout_id:
        parts.append(f"Layout: {layout_id}")
    if cs_id:
        parts.append(f"CS: {cs_id}")
    if features:
        feat_names = ", ".join(f.label for f in features[:3])
        extra = f" +{len(features) - 3}" if len(features) > 3 else ""
        parts.append(f"Features ({len(features)}): {feat_names}{extra}")

    dlg.image_match_label.setText("Image Match: " + " \u00b7 ".join(parts))
    dlg.image_match_label.setToolTip(dlg.image_match_label.text())

    wc = dlg._target_write_constraints  # noqa: SLF001
    if dlg._effective_requires_full_write:  # noqa: SLF001
        hint = format_non_redundant_flash_hint(wc.flash_command_hint if wc is not None else "")
        chip_txt = f"Full Write Only \u00b7 {hint}" if hint else "Full Write Only"
        dlg.image_match_constraint_chip.setText(chip_txt)
        dlg.image_match_constraint_chip.setToolTip(
            dlg._effective_full_write_reason  # noqa: SLF001
            or "Calibration-only write is blocked for this ROM image."
        )
        dlg.image_match_constraint_chip.setVisible(True)
    else:
        dlg.image_match_constraint_chip.setVisible(False)


def _resolve_clean_builder_source_from_flash(
    dlg: FlashDialog,
) -> tuple[Path | None, bytes | None, str, Path | None, str]:
    """Return ``(source_path, source_bytes, label, readback_dir, dirty_notice)``."""
    prefer_readback = bool(getattr(dlg, "_prefer_readback_for_builder", False))
    if dlg._last_read_bytes is not None and (  # noqa: SLF001
        prefer_readback or not dlg._target_image or dlg._target_dirty  # noqa: SLF001
    ):
        rp = dlg._last_read_path  # noqa: SLF001
        return (
            rp,
            bytes(dlg._last_read_bytes),  # noqa: SLF001
            str(rp) if rp is not None else "ECU Readback",
            rp.parent if rp is not None else None,
            "",
        )
    if dlg._target_image and not dlg._target_dirty:  # noqa: SLF001
        tpath = dlg._target_path  # noqa: SLF001
        if tpath is not None and tpath.is_file():
            return (tpath, None, str(tpath), tpath.parent, "")
        sess = dlg._active_rom_session  # noqa: SLF001
        if (
            sess is not None
            and sess.source_path is not None
            and not sess.never_saved
            and not sess.is_dirty
            and sess.source_path.is_file()
        ):
            resolved = sess.source_path.resolve()
            return (resolved, None, str(resolved), resolved.parent, "")
        return (None, bytes(dlg._target_image), dlg._target_label, None, "")  # noqa: SLF001
    if dlg._target_dirty:  # noqa: SLF001
        notice = (
            "Active ROM image has unsaved edits; Custom ROM Builder never reads unsaved "
            "editor edits. Read the ECU or select a clean on-disk .bin image."
        )
        return (None, None, "", None, notice)
    return (None, None, "", None, "")


def on_customize_rom_clicked(dlg: FlashDialog) -> None:
    """Launch Custom ROM Builder from FlashDialog and handle Flasher/Editor handoffs."""
    if dlg.is_operation_active or dlg._on_open_rom_builder is None:  # noqa: SLF001
        return
    src_path, src_bytes, src_label, readback_dir, dirty_notice = (
        _resolve_clean_builder_source_from_flash(dlg)
    )
    outcome = dlg._on_open_rom_builder(  # noqa: SLF001
        initial_source_path=src_path,
        initial_source_bytes=src_bytes,
        initial_source_label=src_label,
        dirty_source_notice=dirty_notice,
        readback_dir=readback_dir,
    )
    if outcome is None or outcome.action == "cancelled" or outcome.result is None:
        return

    res = outcome.result
    if outcome.action == "saved" and outcome.saved_path is not None:
        dlg._append_log(f"Saved custom ROM image: {outcome.saved_path}")  # noqa: SLF001
        return

    if outcome.action == "use_in_flasher" and outcome.saved_path is not None:
        # Preserve _ecu_baseline_bytes from readback (do not clobber ECU baseline).
        if dlg._ecu_baseline_bytes is None and dlg._last_read_bytes is not None:  # noqa: SLF001
            dlg._ecu_baseline_bytes = bytes(dlg._last_read_bytes)  # noqa: SLF001
        dlg.set_target_image(
            res.rom_bytes,
            rom_definition=None,
            rom_resolution=res.resolution,
            write_constraints=res.write_constraints,
            target_path=outcome.saved_path,
            reference_image=None,
            active_rom_session=None,
            label=str(outcome.saved_path),
            dirty=False,
            mirror_mismatches=0,
        )
        dlg._append_log(  # noqa: SLF001
            f"Loaded custom built ROM ({outcome.saved_path.name}, "
            f"SHA-256: {res.sha256[:8].upper()})"
        )
        return

    if outcome.action == "open_in_editor":
        dlg._pending_open_in_editor = PendingEditorOpen(  # noqa: SLF001
            rom_bytes=bytes(res.rom_bytes),
            suggested_save_path=outcome.suggested_save_path,
        )
        dlg.accept()


def build_confirm_constraint_lock(
    dlg: FlashDialog,
    *,
    full_label: str,
) -> tuple[list[tuple[str, str]], str, bool] | None:
    """Return locked Full Flash options when mismatch, supersession, or constraints apply."""
    wc = dlg._target_write_constraints  # noqa: SLF001
    clean_hint = format_non_redundant_flash_hint(wc.flash_command_hint if wc is not None else "")
    hint = f" ({clean_hint})" if clean_hint else ""
    if dlg._last_rom_id_mismatch:  # noqa: SLF001
        cf_note = (
            "ECU ROM ID differs from target image; calibration-only write is "
            "disallowed and full flash write is required."
            if dlg._last_ecu_rom_id  # noqa: SLF001
            else (
                "ECU did not report a ROM ID; calibration-only write is "
                "disallowed and full flash write is required."
            )
        )
        if dlg._effective_full_write_reason and dlg._effective_full_write_reason not in cf_note:  # noqa: SLF001
            cf_note = f"{cf_note} {dlg._effective_full_write_reason}"  # noqa: SLF001
        return ([(full_label, "full")], f"{cf_note}{hint}", True)

    is_superseded = (
        dlg._rom_definition is not None and dlg._rom_definition.match_kind == "superseded"  # noqa: SLF001
    ) or (
        dlg._target_resolution is not None and dlg._target_resolution.match_kind == "superseded"  # noqa: SLF001
    )
    if is_superseded:
        reason = (
            dlg._effective_full_write_reason  # noqa: SLF001
            or "Superseded ROM image requires full flash write; calibration-only write is "
            "disallowed."
        ).replace(".;", ";")
        if "Superseded" not in reason and "superseded" not in reason:
            reason = f"Superseded ROM upgrade: {reason}"
        return ([(full_label, "full")], f"{reason}{hint}", True)

    if dlg._effective_requires_full_write:  # noqa: SLF001
        reason = (
            dlg._effective_full_write_reason  # noqa: SLF001
            or "Full flash write is required by image write constraints; "
            "calibration-only write is disallowed."
        )
        return ([(full_label, "full")], f"{reason}{hint}", True)
    return None


def build_confirm_cross_flash_detail(dlg: FlashDialog) -> tuple[str, bool]:
    """Return ``(detail_text, known_supersession)`` for FlashConfirmDialog."""
    if dlg._last_rom_id_mismatch:  # noqa: SLF001
        ecu_tag = dlg._last_ecu_rom_id  # noqa: SLF001
        target_tag = dlg._last_target_rom_id  # noqa: SLF001
        if not ecu_tag:
            return (
                f"unknown ECU -> {target_tag} (ECU did not report a ROM/ECU identifier)",
                False,
            )
        if dlg._detected_supersession is not None:  # noqa: SLF001
            return (f"{ecu_tag} -> {target_tag}\n{dlg._supersession_detail}", True)  # noqa: SLF001
        return (f"{ecu_tag} -> {target_tag} (not listed in compatibility catalog)", False)

    res = dlg._target_resolution  # noqa: SLF001
    defn = dlg._rom_definition  # noqa: SLF001
    is_sup = (res is not None and res.match_kind == "superseded") or (
        defn is not None and defn.match_kind == "superseded"
    )
    if not is_sup:
        return ("", False)

    lines: list[str] = []
    if dlg._detected_supersession is not None:  # noqa: SLF001
        sup = dlg._detected_supersession  # noqa: SLF001
        lines.append(f"Superseded ROM upgrade: {sup.source} -> {sup.target} ({sup.kind})")
        if sup.tcm_pairing_note:
            lines.append(f"TCM / Pairing: {sup.tcm_pairing_note}")
        if sup.notes:
            lines.append(sup.notes)
        return ("\n".join(lines), True)

    target_xmlid = (
        res.resolved_xmlid
        if res is not None and res.resolved_xmlid
        else (defn.rom_id.xmlid if defn is not None else "target ROM")
    )
    lines.append(f"Superseded ROM upgrade -> {target_xmlid} (Full flash write required).")
    if res is not None:
        raw_tcm = res.details.get("tcm_pairing_note")
        if isinstance(raw_tcm, str) and raw_tcm.strip():
            lines.append(f"TCM / Pairing: {raw_tcm.strip()}")
    return ("\n".join(lines), True)


def _format_checksum_blocker(dlg: FlashDialog) -> str:
    cs_source = getattr(dlg, "_last_checksum_source", "")
    cs_blocker = str(getattr(dlg, "_last_checksum_blocker", "") or "").strip()
    if cs_source == "missing" and cs_blocker:
        return cs_blocker
    if cs_source == "error":
        return (
            f"{dlg._last_checksum_text}. "  # noqa: SLF001
            "Resolve the checksum verification error before flashing."
        )
    return f"{dlg._last_checksum_text}. Recalculate checksums before flashing."  # noqa: SLF001


def _collect_confirm_warnings(dlg: FlashDialog, operation: FlashOperation) -> list[str]:
    warnings: list[str] = []
    if dlg._last_rom_id_warning and operation == "write":  # noqa: SLF001
        warnings.append(dlg._last_rom_id_warning)  # noqa: SLF001
    if dlg._last_voltage is not None and dlg._last_voltage < _VBAT_WARN_THRESHOLD_V:  # noqa: SLF001
        warnings.append(
            f"Battery voltage is {dlg._last_voltage:.2f} V (below {_VBAT_WARN_THRESHOLD_V:.1f} V). "  # noqa: SLF001
            "Ensure a stable power supply."
        )
    if dlg._target_dirty and operation == "write":  # noqa: SLF001
        warnings.append("Flashing in-memory ROM edits directly (file on disk is unchanged).")
    if dlg._target_mirror_mismatches > 0 and operation == "write":  # noqa: SLF001
        warnings.append(
            f"Target ROM has {dlg._target_mirror_mismatches} mirrored map mismatch(es)."  # noqa: SLF001
        )
    return warnings


def collect_confirm_warnings_and_blockers(
    dlg: FlashDialog,
    operation: FlashOperation,
) -> tuple[list[str], list[str]]:
    """Collect current confirmation warnings and hard blockers for ``operation``."""
    blockers: list[str] = []
    ident = dlg._last_identity  # noqa: SLF001
    if operation == "write" and ident is not None and ident.in_bootloader:
        blockers.append("ECU is in bootloader mode; use Recover ECU instead of normal write.")
    if not dlg._last_size_ok and dlg._last_size_blocker:  # noqa: SLF001
        blockers.append(dlg._last_size_blocker)  # noqa: SLF001
    if not dlg._last_checksum_valid:  # noqa: SLF001
        blockers.append(_format_checksum_blocker(dlg))
    if operation == "write" and dlg._last_rom_id_blocker:  # noqa: SLF001
        blockers.append(dlg._last_rom_id_blocker)  # noqa: SLF001
    if operation == "write" and dlg._last_write_constraints_error:  # noqa: SLF001
        blockers.append(dlg._last_write_constraints_error)  # noqa: SLF001
    is_superseded = (
        dlg._target_resolution is not None and dlg._target_resolution.match_kind == "superseded"  # noqa: SLF001
    ) or (
        dlg._rom_definition is not None and dlg._rom_definition.match_kind == "superseded"  # noqa: SLF001
    )
    if operation == "write" and is_superseded and ident is None:
        blockers.append(
            "Superseded ROM upgrade requires running Identify ECU first to verify the "
            "installed ECU ROM ID before cross-flashing."
        )
    return _collect_confirm_warnings(dlg, operation), blockers


def apply_confirm_refresh_state(
    confirm_dlg: FlashConfirmDialog,
    state: ConfirmRefreshState,
) -> None:
    """Update warnings, blockers, and write-mode controls in an open ``FlashConfirmDialog``."""
    if state.warnings:
        confirm_dlg.warnings_label.setText("\n".join(f"Warning: {w}" for w in state.warnings))
        confirm_dlg.warnings_label.setVisible(True)
    else:
        confirm_dlg.warnings_label.clear()
        confirm_dlg.warnings_label.setVisible(False)

    combo = confirm_dlg.mode_combo
    opts = state.write_mode_options
    if combo is not None and opts is not None and len(opts) > 0:
        prev_data = combo.currentData()
        combo.clear()
        for title, data in opts:
            combo.addItem(title, data)
        if not state.lock_write_mode and prev_data is not None:
            for idx in range(combo.count()):
                if combo.itemData(idx) == prev_data:
                    combo.setCurrentIndex(idx)
                    break
        combo.setEnabled(not state.lock_write_mode)
        combo.setToolTip(state.write_mode_note if state.lock_write_mode else "")

    note_lbl = confirm_dlg.write_mode_note_label
    if note_lbl is not None:
        note_lbl.setText(state.write_mode_note)
        note_lbl.setProperty("role", "warn" if state.lock_write_mode else "muted")
        style = note_lbl.style()
        style.unpolish(note_lbl)
        style.polish(note_lbl)
        note_lbl.setVisible(bool(state.write_mode_note))

    confirm_dlg._refresh_blocker_state(state.blockers)  # noqa: SLF001


def execute_confirmed_write(dlg: FlashDialog, confirm_dlg: FlashConfirmDialog) -> None:
    """Validate post-confirmation write constraints and start the confirmed write mode."""
    block_err = dlg._last_write_constraints_error or dlg._last_rom_id_blocker  # noqa: SLF001
    if block_err:
        dlg._append_log(f"Write blocked: {block_err}")  # noqa: SLF001
        QMessageBox.warning(dlg, "Write Blocked", block_err)
        return
    is_cross_flash = bool(dlg._last_rom_id_mismatch)  # noqa: SLF001
    choice = confirm_dlg.selected_write_choice()
    if choice == "block_ref" and (is_cross_flash or dlg._effective_requires_full_write):  # noqa: SLF001
        reason = (
            dlg._effective_full_write_reason  # noqa: SLF001
            or "Full flash write is required; calibration-only write is disallowed."
        )
        dlg._append_log(f"Write aborted: {reason} Re-confirm full flash write.")  # noqa: SLF001
        QMessageBox.warning(
            dlg,
            "Full Flash Re-Confirmation Required",
            f"{reason}\n\nRe-open the confirmation dialog and confirm Full flash explicitly.",
        )
        return
    if choice == "block_ref":
        dlg.start_write(
            confirmed=True,
            mode="block",
            reference_image=dlg._best_reference_for_target(),  # noqa: SLF001
            allow_rom_id_mismatch=False,
        )
    else:
        dlg.start_write(
            confirmed=True,
            mode="full",
            reference_image=None,
            allow_rom_id_mismatch=is_cross_flash,
            expected_ecu_rom_id=dlg._last_ecu_rom_id if is_cross_flash else "",  # noqa: SLF001
        )
