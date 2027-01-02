"""Vehicle metadata and decoded factory-config formatting helpers for RomBuilderDialog."""

from __future__ import annotations

import re
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Sequence

    from nulz_studio_sdk.rom_builder import (
        RomBuilderInspection,
        RomFactoryConfigFlag,
        RomVehicleMetadata,
    )

_SEP = " \u00b7 "


def _contains_token(text: str, token: str) -> bool:
    """Return True when ``token`` already appears in ``text`` on alphanumeric token boundaries."""
    cleaned_text = text.strip()
    cleaned_tok = token.strip()
    if not cleaned_text or not cleaned_tok:
        return False
    pattern = rf"(?<![A-Za-z0-9]){re.escape(cleaned_tok)}(?![A-Za-z0-9])"
    return re.search(pattern, cleaned_text, re.IGNORECASE) is not None


def _dedup_parts(parts: Sequence[str]) -> list[str]:
    out: list[str] = []
    seen: set[str] = set()
    for raw in parts:
        cleaned = raw.strip()
        if not cleaned:
            continue
        key = cleaned.lower()
        if key not in seen:
            seen.add(key)
            out.append(cleaned)
    return out


def _flag_value(flags: Sequence[RomFactoryConfigFlag], key: str) -> str:
    target = key.lower()
    for flag in flags:
        if flag.key.lower() == target:
            return flag.value
    return ""


def _build_title_tokens(meta: RomVehicleMetadata) -> list[str]:
    tokens: list[str] = []
    for part in (meta.make, meta.model):
        if part and not _contains_token(" ".join(tokens), part):
            tokens.append(part)
    if (
        meta.submodel
        and (not meta.engine or meta.submodel.lower() != meta.engine.lower())
        and not _contains_token(" ".join(tokens), meta.submodel)
    ):
        tokens.append(meta.submodel)
    if meta.trim and not _contains_token(" ".join(tokens), meta.trim):
        tokens.append(meta.trim)
    return tokens


def format_vehicle_label(
    meta: RomVehicleMetadata | None,
    *,
    calibration_variant: bool = False,
) -> str:
    """Format a concise human-readable Vehicle or Base Family label."""
    if meta is None:
        return ""
    if calibration_variant:
        if meta.family:
            return meta.family
        return " ".join(_build_title_tokens(meta))

    tokens = _build_title_tokens(meta)
    if not tokens and meta.family:
        tokens = [meta.family]
    title = " ".join(tokens)
    qualifiers = _dedup_parts(
        [q for q in (meta.year, meta.market) if q and not _contains_token(title, q)]
    )
    if title and qualifiers:
        return f"{title} ({', '.join(qualifiers)})"
    return title or ", ".join(qualifiers)


def _effective_powertrain_fields(
    meta: RomVehicleMetadata | None,
    factory_config: Sequence[RomFactoryConfigFlag] = (),
) -> tuple[str, str, str]:
    engine = (meta.engine if meta is not None else "") or _flag_value(factory_config, "engine")
    transmission = (meta.transmission if meta is not None else "") or _flag_value(
        factory_config, "transmission"
    )
    drivetrain = (meta.drivetrain if meta is not None else "") or _flag_value(
        factory_config, "drivetrain"
    )
    return engine, transmission, drivetrain


def _powertrain_tokens(
    meta: RomVehicleMetadata | None,
    factory_config: Sequence[RomFactoryConfigFlag] = (),
) -> list[str]:
    return _dedup_parts(_effective_powertrain_fields(meta, factory_config))


def format_powertrain_summary(
    meta: RomVehicleMetadata | None,
    *,
    factory_config: Sequence[RomFactoryConfigFlag] = (),
) -> str:
    """Format ``Engine / Drivetrain`` summary combining vehicle metadata and decoded flags."""
    return _SEP.join(_powertrain_tokens(meta, factory_config))


def format_factory_config_summary(flags: Sequence[RomFactoryConfigFlag]) -> str:
    """Format decoded live factory configuration flags into a single scannable line."""
    return _SEP.join(_dedup_parts([flag.display_text for flag in flags]))


def _is_redundant_powertrain_flag(
    flag: RomFactoryConfigFlag,
    eff_powertrain: tuple[str, str, str],
) -> bool:
    eff_engine, eff_trans, eff_drive = eff_powertrain
    key_l = flag.key.lower()
    val_l = flag.value.lower()
    if key_l == "engine" and eff_engine:
        return val_l == eff_engine.lower()
    if key_l == "drivetrain" and eff_drive:
        return val_l == eff_drive.lower()
    if key_l == "transmission" and eff_trans:
        trans_l = eff_trans.lower()
        return val_l == trans_l or (len(val_l) >= 2 and trans_l.endswith(val_l))
    return False


def format_superseded_endpoint_summary(
    meta: RomVehicleMetadata | None,
    flags: Sequence[RomFactoryConfigFlag] = (),
) -> str:
    """Format one Superseded Upgrade source or target vehicle/configuration summary."""
    parts: list[str] = []
    veh = format_vehicle_label(meta, calibration_variant=False)
    if veh:
        parts.append(veh)
    eff_powertrain = _effective_powertrain_fields(meta, flags)
    parts.extend(_dedup_parts(eff_powertrain))
    for flag in flags:
        if _is_redundant_powertrain_flag(flag, eff_powertrain):
            continue
        parts.append(flag.display_text)
    return _SEP.join(_dedup_parts(parts))


def format_source_metadata_rows(
    insp: RomBuilderInspection,
) -> tuple[list[tuple[str, str, bool]], str]:
    """Return ``(top_rows, mcu_value)`` for Step 1 ``format_source_detail_rows``."""
    meta = insp.resolved_vehicle()
    is_cal_var = insp.match_kind == "calibration_variant"
    veh_label = "Base Family" if is_cal_var else "Vehicle"
    veh_val = format_vehicle_label(meta, calibration_variant=is_cal_var)
    pwr_val = format_powertrain_summary(meta, factory_config=insp.factory_config)
    cfg_val = format_factory_config_summary(insp.factory_config)
    mcu_val = meta.mcu if meta is not None else ""
    top_rows = [
        row
        for row in (
            (veh_label, veh_val, False),
            ("Engine / Drivetrain", pwr_val, False),
            ("Factory Config", cfg_val, False),
        )
        if row[1]
    ]
    return top_rows, mcu_val


def format_superseded_vehicle_rows(
    insp: RomBuilderInspection,
) -> list[tuple[str, str, bool]]:
    """Return aligned Source / Target vehicle+config summary rows for Superseded Upgrade."""
    rows: list[tuple[str, str, bool]] = []
    src_summary = format_superseded_endpoint_summary(insp.resolved_vehicle(), insp.factory_config)
    tgt_summary = format_superseded_endpoint_summary(
        insp.resolved_target_vehicle(), insp.target_factory_config
    )
    if src_summary:
        rows.append(("Source", src_summary, False))
    if tgt_summary:
        rows.append(("Target", tgt_summary, False))
    return rows


def format_compact_metadata_parts(insp: RomBuilderInspection) -> list[str]:
    """Return compact vehicle/powertrain/MCU context tokens for the Step 2 source bar."""
    meta = insp.resolved_vehicle()
    is_cal_var = insp.match_kind == "calibration_variant"
    veh = format_vehicle_label(meta, calibration_variant=is_cal_var)
    pwr = format_powertrain_summary(meta, factory_config=insp.factory_config)
    mcu = meta.mcu if meta is not None else ""

    parts: list[str] = []
    if veh:
        parts.append(veh)
    if pwr:
        parts.append(pwr)
    if (
        mcu
        and not _contains_token(veh, mcu)
        and not _contains_token(insp.code_layout_id or "", mcu)
    ):
        parts.append(mcu)
    return parts


__all__ = [
    "format_compact_metadata_parts",
    "format_factory_config_summary",
    "format_powertrain_summary",
    "format_source_metadata_rows",
    "format_superseded_endpoint_summary",
    "format_superseded_vehicle_rows",
    "format_vehicle_label",
]
