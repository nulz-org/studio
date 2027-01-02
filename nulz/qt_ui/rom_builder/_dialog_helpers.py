"""Formatting, file I/O, and state-rendering helpers for RomBuilderDialog."""

from __future__ import annotations

import contextlib
import os
import tempfile
from pathlib import Path
from typing import TYPE_CHECKING

from nulz_studio_sdk.rom_builder import RomBuilderRequest
from PySide6.QtWidgets import QMessageBox

from nulz.qt_ui.rom_builder._source_meta import (
    format_compact_metadata_parts,
    format_source_metadata_rows,
    format_superseded_vehicle_rows,
)

if TYPE_CHECKING:
    from collections.abc import Callable

    from nulz_studio_sdk.rom_builder import (
        RomBuilderCalibrationMode,
        RomBuilderInspection,
        RomBuilderPlan,
        RomBuilderProvider,
        RomBuilderResult,
    )
    from PySide6.QtWidgets import QLabel, QPushButton, QWidget

    from nulz.qt_ui.rom_builder._wizard_chrome import CalloutSeverity
    from nulz.qt_ui.rom_builder.dialog import RomBuilderDialog

MATCH_KIND_LABELS: dict[str, str] = {
    "known_stock": "Known Stock",
    "calibration_variant": "Calibration Variant",
    "patched": "Patched ROM",
    "superseded": "Superseded Upgrade",
}

ACTION_BUTTON_LABELS: dict[str, str] = {
    "build": "Build Custom ROM",
    "rebuild": "Rebuild Custom ROM",
    "rollback_to_stock": "Rollback to Stock",
    "superseded_upgrade": "Build Upgrade ROM",
    "noop": "Build Custom ROM",
}

_REDUNDANT_FULL_WRITE_HINTS: frozenset[str] = frozenset(
    {
        "full",
        "fullwrite",
        "fullflash",
        "fullwriteonly",
        "fullflashwrite",
        "fullflashonly",
        "fullromwrite",
    }
)


def format_non_redundant_flash_hint(hint: str) -> str:
    """Return ``hint`` only when it adds information beyond 'Full Write' / 'Full Flash'."""
    cleaned = hint.strip()
    if not cleaned:
        return ""
    norm = "".join(ch for ch in cleaned.lower() if ch.isalnum())
    if norm in _REDUNDANT_FULL_WRITE_HINTS:
        return ""
    return cleaned


def atomic_write_bytes(dest: Path, data: bytes) -> Path:
    """Atomically write ``data`` into ``dest`` inside its parent directory."""
    resolved = dest.expanduser().resolve()
    parent = resolved.parent
    if not parent.is_dir():
        raise OSError(f"Output directory does not exist: {parent}")
    fd, tmp_name = tempfile.mkstemp(prefix=".nulz-rom-build-", suffix=".tmp", dir=str(parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        tmp_path.replace(resolved)
    except Exception:
        with contextlib.suppress(OSError):
            tmp_path.unlink()
        raise
    return resolved


def validate_target_base_hash(
    inspection: RomBuilderInspection | None,
    target_base_sha256: str,
) -> str:
    """Return mismatch error text if ``inspection`` pins expected target base hashes."""
    if inspection is None:
        return ""
    expected_hashes = expected_target_base_hashes(inspection)
    if expected_hashes and target_base_sha256 not in expected_hashes:
        return (
            f"Target base SHA-256 mismatch: got {target_base_sha256[:12].upper()}, "
            f"expected {expected_hashes[0][:12].upper()}."
        )
    return ""


def expected_target_base_hashes(inspection: RomBuilderInspection) -> tuple[str, ...]:
    """Return optional expected SHA-256 digests supplied in ``inspection.details``."""
    raw: object = inspection.details.get("expected_target_base_sha256")
    if isinstance(raw, str):
        cleaned = raw.strip().lower()
        return (cleaned,) if cleaned else ()
    if isinstance(raw, (tuple, list, set, frozenset)):
        out: list[str] = []
        for item in raw:
            cleaned = str(item).strip().lower()
            if cleaned:
                out.append(cleaned)
        return tuple(out)
    return ()


def format_size_kb(size: int) -> str:
    if size >= 1024 and size % 1024 == 0:
        return f"{size // 1024} KiB"
    return f"{size:,} B"


def set_label_role(label: QLabel, role: str) -> None:
    label.setProperty("role", role)
    style = label.style()
    style.unpolish(label)
    style.polish(label)


def set_button_accent(btn: QPushButton, *, accent: bool) -> None:
    btn.setProperty("accent", "true" if accent else "false")
    style = btn.style()
    style.unpolish(btn)
    style.polish(btn)


def unsupported_card_title(insp: RomBuilderInspection) -> str:
    if insp.match_kind == "patched":
        return "Patched ROM Cannot Be Rebuilt"
    if insp.code_layout_id:
        return f"Unsupported ROM Layout ({insp.code_layout_id})"
    return "Unsupported ROM Image"


def format_unsupported_detail(reason: str, diagnostics: tuple[object, ...]) -> str:
    lines = [reason]
    for diag in diagnostics:
        msg = str(getattr(diag, "message", "")).strip()
        if msg and msg not in lines:
            lines.append(msg)
    return "\n".join(lines)


def format_plan_write_constraints(plan: RomBuilderPlan) -> str:
    wc = plan.write_constraints
    if not wc.requires_full_write:
        return ""
    hint = format_non_redundant_flash_hint(wc.flash_command_hint)
    hint_part = f" ({hint})" if hint else ""
    reason = wc.full_write_reason or "Calibration-only write is blocked for this build."
    return f"Full Flash Write Required{hint_part}: {reason}"


def _plan_budget_failure_spaces(plan: RomBuilderPlan) -> tuple[bool, bool]:
    flash_failed = plan.flash_budget is not None and not plan.flash_budget.fits
    ram_failed = plan.ram_budget is not None and not plan.ram_budget.fits
    return flash_failed, ram_failed


def extract_budget_overflow_details(plan: RomBuilderPlan) -> tuple[str, str]:
    """Extract ``(flash_detail, ram_detail)`` from ``budget_exceeded`` error diagnostics."""
    flash_failed, ram_failed = _plan_budget_failure_spaces(plan)
    if not (flash_failed or ram_failed):
        return ("", "")
    flash_lines: list[str] = []
    ram_lines: list[str] = []
    flash_is_frag = bool(plan.flash_budget is not None and plan.flash_budget.fragmentation_blocked)
    ram_is_frag = bool(plan.ram_budget is not None and plan.ram_budget.fragmentation_blocked)
    for diag in plan.diagnostics:
        if diag.severity != "error" or diag.code.strip().lower() != "budget_exceeded":
            continue
        msg = diag.message.strip()
        if not msg:
            continue
        if flash_failed and not ram_failed:
            flash_lines.append(msg)
        elif ram_failed and not flash_failed:
            ram_lines.append(msg)
        else:
            low = msg.lower()
            if "ram" in low and "flash" not in low:
                ram_lines.append(msg)
            elif "flash" in low and "ram" not in low:
                flash_lines.append(msg)
            elif flash_is_frag and not ram_is_frag:
                ram_lines.append(msg)
            else:
                flash_lines.append(msg)
    return ("\n".join(flash_lines), "\n".join(ram_lines))


def format_plan_diagnostics(plan: RomBuilderPlan) -> tuple[str, CalloutSeverity]:
    if not plan.diagnostics:
        return ("", "muted")
    flash_failed, ram_failed = _plan_budget_failure_spaces(plan)
    has_budget_banner = flash_failed or ram_failed
    kept = [
        d
        for d in plan.diagnostics
        if d.message.strip()
        and not (
            has_budget_banner
            and d.severity == "error"
            and d.code.strip().lower() == "budget_exceeded"
        )
    ]
    if not kept:
        return ("", "muted")
    lines = [d.message.strip() for d in kept]
    has_err = any(d.severity == "error" for d in kept)
    has_warn = any(d.severity == "warning" for d in kept)
    sev: CalloutSeverity = "error" if has_err else ("warn" if has_warn else "info")
    return ("\n".join(lines), sev)


def format_build_error_message(builder_err_obj: object, err_msg: str) -> str:
    code = getattr(builder_err_obj, "code", "")
    prefix = f"Build failed ({code}): " if code else "Build failed: "
    return f"{prefix}{err_msg or 'Unknown builder error.'}"


def format_progress_message(
    stage: str, message: str, step_index: int | None, step_total: int | None
) -> str:
    msg = message or stage
    if step_index is not None and step_total is not None:
        return f"{msg} ({step_index}/{step_total})"
    return msg


def _source_capability_detail_rows(insp: RomBuilderInspection) -> list[tuple[str, str, bool]]:
    if not insp.supported:
        return []
    rows: list[tuple[str, str, bool]] = []
    win_parts: list[str] = []
    if insp.flash_windows:
        n_f = len(insp.flash_windows)
        win_parts.append(f"{n_f} Flash window" + ("s" if n_f != 1 else ""))
    if insp.ram_windows:
        n_r = len(insp.ram_windows)
        win_parts.append(f"{n_r} RAM window" + ("s" if n_r != 1 else ""))
    if win_parts:
        rows.append(("Memory Windows", " \u00b7 ".join(win_parts), False))
    if insp.features:
        n_feat = len(insp.features)
        inst_n = len(insp.installed_features)
        feat_txt = f"{n_feat} available ({inst_n} installed)" if inst_n else f"{n_feat} available"
        rows.append(("Features", feat_txt, False))
    return rows


def format_source_detail_rows(
    insp: RomBuilderInspection,
    *,
    source_bytes_len: int,
    source_sha256: str,
    provider: RomBuilderProvider | None,
) -> list[tuple[str, str, bool]]:
    """Return structured ``(label, value, is_mono)`` metadata rows for Step 1."""
    size_n = insp.image_size or source_bytes_len
    size_val = (
        f"{format_size_kb(size_n)} ({size_n:,} B)" if size_n >= 1024 else format_size_kb(size_n)
    )
    match_lbl = MATCH_KIND_LABELS.get(insp.match_kind or "", insp.match_kind or "")
    patch_fmt = insp.patch_format
    if patch_fmt and insp.installed_patch_pack_version:
        patch_fmt = f"{patch_fmt} (v{insp.installed_patch_pack_version})"

    top_meta_rows, mcu_val = format_source_metadata_rows(insp)
    candidates: list[tuple[str, str, bool]] = [
        ("ROM ID", insp.rom_id, True),
        *top_meta_rows,
        ("Image Match", match_lbl, False),
        ("MCU", mcu_val, True),
        ("Code Layout", insp.code_layout_id, True),
        ("Checksum Layout", insp.checksum_layout_id, True),
        ("Image Size", size_val, True),
        ("SHA-256", (insp.source_sha256 or source_sha256).upper(), True),
        ("Patch Format", patch_fmt, True),
    ]
    rows = [row for row in candidates if row[1]]
    rows.extend(_source_capability_detail_rows(insp))
    if provider is not None:
        rows.append(("Builder Plugin", provider.display_name, False))
    return rows


def format_source_summary(
    insp: RomBuilderInspection,
    *,
    source_bytes_len: int,
    source_sha256: str,
    provider: RomBuilderProvider | None,
) -> str:
    del source_bytes_len, source_sha256, provider
    mk = MATCH_KIND_LABELS.get(insp.match_kind or "", insp.match_kind or "")
    if insp.supported:
        if insp.rom_id and mk:
            return f"Ready \u00b7 {insp.rom_id} ({mk})"
        return f"Ready \u00b7 {mk or insp.rom_id or 'Supported ROM'}"
    return f"Unsupported \u00b7 {insp.rom_id or mk or 'ROM image'}"


def format_compact_source_context(
    insp: RomBuilderInspection | None,
    *,
    source_label: str,
) -> str:
    if insp is None:
        return source_label or "No ROM selected"
    parts: list[str] = []
    if insp.rom_id:
        parts.append(insp.rom_id)
    parts.extend(format_compact_metadata_parts(insp))
    if insp.match_kind:
        parts.append(MATCH_KIND_LABELS.get(insp.match_kind, insp.match_kind))
    if insp.code_layout_id:
        parts.append(insp.code_layout_id)
    if insp.supersession is not None:
        parts.append(f"Upgrade \u2192 {insp.supersession.target}")
    return " \u00b7 ".join(parts) if parts else source_label


_TARGET_BASE_ERROR_CODE = "invalid_target_base_image"


def _is_target_base_error_diag(diag: object) -> bool:
    return str(getattr(diag, "code", "")).strip().lower() == _TARGET_BASE_ERROR_CODE


def requires_target_base_image(
    insp: RomBuilderInspection,
    plan: RomBuilderPlan | None,
) -> bool:
    return bool(
        insp.requires_target_base_image or (plan is not None and plan.requires_target_base_image)
    )


def is_superseded_inspection(
    insp: RomBuilderInspection,
    plan: RomBuilderPlan | None,
) -> bool:
    return bool(
        insp.supersession is not None
        or insp.match_kind == "superseded"
        or (
            plan is not None
            and (plan.action_kind == "superseded_upgrade" or plan.requires_superseded_confirmation)
        )
    )


def format_superseded_detail_rows(
    insp: RomBuilderInspection,
) -> list[tuple[str, str, bool]]:
    """Return aligned ``(label, value, is_mono)`` rows for the Superseded Upgrade card."""
    rows: list[tuple[str, str, bool]] = []
    sup = insp.supersession
    requires_full = True
    if sup is not None:
        requires_full = bool(sup.requires_full_write)
        rows.append(("Upgrade Path", f"{sup.source} \u2192 {sup.target} ({sup.kind})", True))
        rows.extend(format_superseded_vehicle_rows(insp))
        if sup.splice_offset > 0:
            rows.append(
                (
                    "Bootloader",
                    f"Preserved from source [0x0000..0x{sup.splice_offset:04X})",
                    True,
                )
            )
        else:
            rows.append(("Bootloader", "Preserved from source image", False))
        if sup.trim_scope:
            rows.append(("Trim Scope", sup.trim_scope, False))
        if sup.tcm_pairing_note:
            rows.append(("TCM / Pairing", sup.tcm_pairing_note, False))
        if sup.notes:
            rows.append(("Notes", sup.notes, False))
    else:
        rows.extend(format_superseded_vehicle_rows(insp))
        rows.append(("Bootloader", "Preserved from source image", False))
    rows.append(
        (
            "Calibration Policy",
            "Clean target stock defaults (source calibrations discarded)",
            False,
        )
    )
    if requires_full:
        rows.append(("Flash Mode", "Full Flash write required", False))
    return rows


def format_superseded_detail(insp: RomBuilderInspection) -> str:
    return "\n".join(f"{k}: {v}" for k, v, _is_mono in format_superseded_detail_rows(insp))


def format_superseded_confirm_text(insp: RomBuilderInspection) -> str:
    sup = insp.supersession
    requires_full = True if sup is None else bool(sup.requires_full_write)
    suffix = ", Full Flash write required" if requires_full else ""
    return (
        "I confirm this superseded ROM upgrade "
        f"(source calibrations discarded, source bootloader preserved{suffix})."
    )


def has_target_base_plan_error(plan: RomBuilderPlan | None) -> bool:
    if plan is None:
        return False
    return bool(
        plan.requires_target_base_image or any(_is_target_base_error_diag(d) for d in plan.errors)
    )


def format_target_base_status(
    *,
    target_base_bytes: bytes | None,
    target_base_sha256: str,
    target_base_hash_error: str,
    plan: RomBuilderPlan | None,
    plan_error: str = "",
) -> tuple[str, str]:
    if target_base_bytes is None:
        return ("Required: choose a verified local target stock .bin image.", "warn")
    if target_base_hash_error:
        return (target_base_hash_error, "error")
    if plan_error:
        return (f"Target base verification failed: {plan_error}", "error")
    size_sha = (
        f"{format_size_kb(len(target_base_bytes))}, SHA-256: {target_base_sha256[:8].upper()}"
    )
    if plan is None:
        return (f"Verifying target base image ({size_sha})...", "muted")
    tb_errors = [d.message for d in plan.errors if _is_target_base_error_diag(d)]
    if tb_errors or plan.requires_target_base_image:
        return (
            tb_errors[0] if tb_errors else "Target base image did not pass verification.",
            "error",
        )
    return (f"Verified target base image ({size_sha}).", "ok")


def format_step2_source_prereq_hint(
    dlg: RomBuilderDialog,
    insp: RomBuilderInspection | None,
    plan: RomBuilderPlan,
) -> str:
    hints: list[str] = []
    need_base = (
        requires_target_base_image(insp, plan)
        if insp is not None
        else bool(plan.requires_target_base_image)
    )
    if need_base and (
        dlg._target_base_bytes is None  # noqa: SLF001
        or bool(dlg._target_base_hash_error)  # noqa: SLF001
        or has_target_base_plan_error(plan)
    ):
        hints.append("Return to Step 1 (Source ROM) to select a verified target base .bin image.")
    need_sup = (
        is_superseded_inspection(insp, plan)
        if insp is not None
        else bool(plan.requires_superseded_confirmation)
    )
    if need_sup and (
        plan.requires_superseded_confirmation or not dlg.superseded_confirm_check.isChecked()
    ):
        hints.append("Return to Step 1 (Source ROM) to confirm the superseded ROM upgrade.")
    return "\n".join(hints)


def format_plan_summary(
    plan: RomBuilderPlan,
    feature_labels: dict[str, str],
    inspection: RomBuilderInspection | None = None,
) -> str:
    n_eff = len(plan.effective_features)
    feat_word = "feature" if n_eff == 1 else "features"
    dep_suffix = ""
    if plan.auto_enabled_dependencies:
        dep_names = ", ".join(
            feature_labels.get(fid, fid) for fid in plan.auto_enabled_dependencies
        )
        dep_suffix = f" ({dep_names} auto-required)"

    if plan.action_kind == "rollback_to_stock":
        n_rem = len(plan.removed_features)
        rem_word = "feature" if n_rem == 1 else "features"
        return f"Rollback to stock: removing {n_rem} installed {rem_word}."
    if plan.action_kind == "superseded_upgrade":
        sup = inspection.supersession if inspection is not None else None
        path = f" ({sup.source} \u2192 {sup.target})" if sup is not None else ""
        if n_eff == 0:
            return f"Superseded stock upgrade{path} \u00b7 no custom features selected."
        return f"Superseded upgrade{path} \u00b7 {n_eff} {feat_word} selected{dep_suffix}."
    if plan.action_kind == "rebuild":
        parts: list[str] = []
        if plan.kept_features:
            parts.append(f"{len(plan.kept_features)} kept")
        if plan.added_features:
            parts.append(f"+{len(plan.added_features)} added")
        if plan.removed_features:
            parts.append(f"-{len(plan.removed_features)} removed")
        detail = ", ".join(parts) if parts else f"{n_eff} {feat_word}"
        return f"Rebuild: {detail}{dep_suffix}."
    if n_eff == 0:
        return "No features selected yet."
    return f"Selected: {n_eff} {feat_word} to install{dep_suffix}."


def build_result_headline(result: RomBuilderResult) -> str:
    if result.action_kind == "rollback_to_stock":
        return "Stock Rollback Image Ready"
    if result.action_kind == "superseded_upgrade":
        return "Superseded Upgrade Image Ready"
    return "Custom ROM Built Successfully"


def format_build_result_summary(result: RomBuilderResult) -> str:
    parts = [
        format_size_kb(len(result.rom_bytes)),
        f"SHA-256: {result.sha256[:8].upper()}",
    ]
    if result.checksum_report is not None:
        cs_ok = "Checksums: OK" if result.checksum_report.valid else "Checksums: INVALID"
        parts.append(cs_ok)
    if result.effective_features:
        n = len(result.effective_features)
        parts.append(f"{n} feature" if n == 1 else f"{n} features")
    elif result.action_kind == "rollback_to_stock":
        parts.append("Stock rollback")
    return " \u00b7 ".join(parts)


def build_post_build_notices(
    result: RomBuilderResult,
    *,
    clean_defaults_rebuild: bool,
) -> list[tuple[CalloutSeverity, str, str]]:
    """Return ``(severity, title, body)`` notices displayed at the bottom of Step 3."""
    notices: list[tuple[CalloutSeverity, str, str]] = []
    if clean_defaults_rebuild:
        notices.append(
            (
                "info",
                "Clean-Defaults Rebuild",
                (
                    "Patch tables and feature options were initialized to clean defaults. "
                    "Open in ROM Editor and use Compare ROM to transfer tuned values "
                    "from a backup."
                ),
            )
        )
    for diag in result.diagnostics:
        msg = diag.message.strip()
        if msg:
            sev: CalloutSeverity = "warn" if diag.severity == "warning" else "info"
            notices.append((sev, "", msg))
    return notices


def resolve_browse_start_dir(
    *candidate_paths: Path | None,
    get_dir: Callable[[str], str] | None = None,
) -> str:
    for p in candidate_paths:
        if p is not None:
            return str(p if p.is_dir() else p.parent)
    return get_dir("rom") if get_dir is not None else ""


def compute_default_save_path(
    result: RomBuilderResult,
    *,
    inspection: RomBuilderInspection | None,
    readback_dir: Path | None,
    source_path: Path | None,
    get_dir: Callable[[str], str] | None,
) -> Path:
    if readback_dir is not None:
        base_dir = readback_dir
    elif source_path is not None:
        base_dir = source_path.parent
    elif get_dir is not None and get_dir("rom"):
        base_dir = Path(get_dir("rom"))
    else:
        base_dir = Path.cwd()

    filename = result.suggested_filename.strip()
    if not filename:
        rom_tag = (
            (result.resolution.resolved_xmlid if result.resolution is not None else "")
            or (
                inspection.supersession.target
                if inspection is not None and inspection.supersession is not None
                else ""
            )
            or (inspection.rom_id if inspection is not None else "")
            or "rom"
        )
        if result.action_kind == "rollback_to_stock":
            filename = f"{rom_tag}_stock.bin"
        elif result.action_kind == "superseded_upgrade":
            suffix = "custom" if result.effective_features else "upgrade"
            filename = f"{rom_tag}_{suffix}.bin"
        else:
            filename = f"{rom_tag}_custom.bin"

    candidate = base_dir / filename
    if source_path is not None and candidate.resolve() == source_path.resolve():
        short_sha = (result.sha256 or "")[:6].lower()
        stem = Path(filename).stem
        ext = Path(filename).suffix or ".bin"
        filename = f"{stem}_{short_sha}{ext}" if short_sha else f"{stem}_new{ext}"
    return base_dir / filename


def read_rom_file_interactive(
    parent: QWidget,
    path: Path | str,
    *,
    max_bytes: int,
    error_title: str,
    error_prefix: str,
) -> tuple[Path, bytes] | None:
    from nulz.rom.engine import safe_read_file_bytes  # noqa: PLC0415

    resolved = Path(path).expanduser().resolve()
    try:
        data = safe_read_file_bytes(resolved, max_bytes=max_bytes)
    except (OSError, ValueError) as exc:
        QMessageBox.warning(parent, error_title, f"{error_prefix} {resolved}:\n{exc}")
        return None
    return resolved, data


def can_advance_source_step(dlg: RomBuilderDialog) -> bool:
    if (
        dlg._inspect_inflight  # noqa: SLF001
        or dlg._build_inflight  # noqa: SLF001
        or dlg._provider is None  # noqa: SLF001
        or dlg._inspection is None  # noqa: SLF001
        or not dlg._inspection.supported  # noqa: SLF001
        or bool(dlg._target_base_hash_error)  # noqa: SLF001
    ):
        return False
    is_sup = is_superseded_inspection(dlg._inspection, dlg._plan)  # noqa: SLF001
    need_base = requires_target_base_image(dlg._inspection, dlg._plan)  # noqa: SLF001
    if is_sup and (dlg._plan_inflight or not dlg.superseded_confirm_check.isChecked()):  # noqa: SLF001
        return False
    return not (
        need_base
        and (
            dlg._plan_inflight  # noqa: SLF001
            or dlg._target_base_bytes is None  # noqa: SLF001
            or dlg._plan is None  # noqa: SLF001
            or has_target_base_plan_error(dlg._plan)  # noqa: SLF001
        )
    )


def build_rom_builder_request(dlg: RomBuilderDialog) -> RomBuilderRequest:
    """Build a ``RomBuilderRequest`` snapshot from the current dialog state."""
    insp = dlg._inspection  # noqa: SLF001
    cal_mode: RomBuilderCalibrationMode = (
        "discard_source"
        if (insp is not None and is_superseded_inspection(insp, dlg._plan))  # noqa: SLF001
        else "clean_defaults"
    )
    expected_sha = (insp.source_sha256 if insp is not None else "") or dlg._source_sha256  # noqa: SLF001
    return RomBuilderRequest(
        selected_features=dlg.feature_list.selected_features(),
        feature_options=dlg.feature_list.feature_options(),
        calibration_mode=cal_mode,
        confirm_superseded=bool(dlg.superseded_confirm_check.isChecked()),
        expected_source_sha256=expected_sha,
        target_base_image=(
            None if dlg._target_base_hash_error else dlg._target_base_bytes  # noqa: SLF001
        ),
    )


def can_start_rom_build(dlg: RomBuilderDialog) -> bool:
    if (
        dlg._inspect_inflight  # noqa: SLF001
        or dlg._plan_inflight  # noqa: SLF001
        or dlg._build_inflight  # noqa: SLF001
        or dlg.feature_list.has_pending_option_changes()
        or dlg._provider is None  # noqa: SLF001
        or dlg._inspection is None  # noqa: SLF001
        or not dlg._inspection.supported  # noqa: SLF001
        or dlg._plan is None  # noqa: SLF001
        or not dlg._plan.valid  # noqa: SLF001
        or bool(dlg._target_base_hash_error)  # noqa: SLF001
    ):
        return False
    is_sup = is_superseded_inspection(dlg._inspection, dlg._plan)  # noqa: SLF001
    need_base = requires_target_base_image(dlg._inspection, dlg._plan)  # noqa: SLF001
    if is_sup and not dlg.superseded_confirm_check.isChecked():
        return False
    return not (
        need_base and (dlg._target_base_bytes is None or has_target_base_plan_error(dlg._plan))  # noqa: SLF001
    )


def save_result_bytes_interactive(  # noqa: PLR0913
    parent: QWidget,
    result: RomBuilderResult,
    *,
    raw_path: str,
    source_path: Path | None,
    remember_dir: Callable[[str, str | Path], None] | None,
    confirmed_overwrite_path: Path | None = None,
) -> Path | None:
    cleaned = raw_path.strip()
    if not cleaned:
        QMessageBox.warning(
            parent,
            "Save Path Required",
            "Specify an output .bin file path before saving.",
        )
        return None
    dest = Path(cleaned).expanduser()
    if dest.is_dir():
        QMessageBox.warning(
            parent,
            "Invalid Save Path",
            f"Output path points to a directory, not a .bin file:\n{dest}",
        )
        return None
    resolved_dest = dest.resolve()
    if source_path is not None and resolved_dest == source_path.resolve():
        ans = QMessageBox.question(
            parent,
            "Overwrite Source ROM?",
            f"Output path matches your clean source ROM:\n{resolved_dest}\n\n"
            "Overwrite the source ROM file?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if ans != QMessageBox.StandardButton.Yes:
            return None
    elif resolved_dest.exists() and (
        confirmed_overwrite_path is None or resolved_dest != confirmed_overwrite_path
    ):
        ans = QMessageBox.question(
            parent,
            "Overwrite Existing File?",
            f"Output file already exists:\n{resolved_dest}\n\nOverwrite the existing file?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if ans != QMessageBox.StandardButton.Yes:
            return None
    try:
        saved = atomic_write_bytes(dest, result.rom_bytes)
    except OSError as exc:
        QMessageBox.warning(
            parent,
            "Save Failed",
            f"Failed to save built ROM image to {dest}:\n{exc}",
        )
        return None
    if remember_dir is not None:
        remember_dir("rom", saved)
    return saved
