"""Offline ROM audit, checksum recalculation, provider matching, and transport helpers."""

from __future__ import annotations

import contextlib
import hashlib
import re
from typing import TYPE_CHECKING

from nulz.flashing import (
    format_advisory_supersession,
    format_unknown_cross_flash_warning,
    provider_capabilities,
    resolve_advisory_supersession,
)
from nulz.flashing.engine import (
    _extract_embedded_rom_id,
    _format_size,
    _ids_compatible,
    _strip_protected_stock_prefix,
)
from nulz.flashing.helpers import audit_writable_image_checksums
from nulz.model import DEFAULT_BITRATE, is_valid_live_can_bitrate
from nulz.qt_ui.dialogs._flash_dialog_builder import (
    evaluate_dialog_write_constraints,
    refresh_image_match_status,
)
from nulz.qt_ui.dialogs._flash_dialog_ui import set_badge
from nulz.qt_ui.theme import MONO_CSS
from nulz.rom.checksums import (
    ChecksumReport,
    recalculate_rom_definition_checksums,
    resolve_checksum_provider,
)
from nulz.rom.checksums import (
    recalculate_checksums as recalc_rom_checksums,
)
from nulz.transport.base import TransportConfig

if TYPE_CHECKING:
    from nulz.flashing import FlashCapabilities
    from nulz.plugins.api import FlashProvider
    from nulz.qt_ui.dialogs.flash_dialog import FlashDialog
    from nulz.rom.defs import RomDefinition


def _check_transport_registration(dlg: FlashDialog, tid: str) -> str:
    reg = dlg._transport_registry  # noqa: SLF001
    if reg is None:
        return "No transport registry configured."
    try:
        tp = reg.get(tid)
    except KeyError:
        tp = None
    if tp is None:
        return f"Transport plugin {tid!r} is not registered -- open Connection Settings."
    if not dlg._channel.strip():  # noqa: SLF001
        return f"No channel or DLL configured for {tid} -- open Connection Settings."
    return ""


def transport_compatibility_error(dlg: FlashDialog, prov: FlashProvider | None = None) -> str:
    eff_prov = prov if prov is not None else dlg.selected_provider()
    if eff_prov is None or dlg._connection_factory is not None:  # noqa: SLF001
        return ""
    caps = provider_capabilities(eff_prov)
    if caps.supported_transports == ("simulated",):
        return ""
    if dlg._transport_registry is None:  # noqa: SLF001
        return "No transport registry configured."
    tid = dlg._transport_provider.strip()  # noqa: SLF001
    if not tid:
        return "No adapter configured -- open Connection Settings."
    allowed = tuple(caps.supported_transports)
    if allowed and tid not in allowed:
        req = ", ".join(allowed)
        return (
            f"Adapter {tid!r} is not supported by this flasher "
            f"(requires: {req}) -- open Connection Settings."
        )
    return _check_transport_registration(dlg, tid)


def _merge_preferred_transport_config(
    pref_cfg: TransportConfig,
    session_opts: dict[str, object],
    active_provider: str,
) -> TransportConfig:
    if not session_opts or pref_cfg.provider_id != active_provider:
        return pref_cfg
    pref_opts = dict(pref_cfg.options)
    merged_opts = {**session_opts, **pref_opts}
    if (
        pref_cfg.provider_id == "sm2"
        and "can_pins" in pref_opts
        and "termination_120_ohm" not in pref_opts
        and str(pref_opts["can_pins"]).strip().replace(" ", "") != "6/14"
        and pref_opts["can_pins"] != (6, 14)
    ):
        merged_opts["termination_120_ohm"] = False
    return TransportConfig(
        provider_id=pref_cfg.provider_id,
        interface=pref_cfg.interface,
        channel=pref_cfg.channel,
        bitrate=pref_cfg.bitrate,
        listen_only=pref_cfg.listen_only,
        reset_channel=pref_cfg.reset_channel,
        protocol=pref_cfg.protocol,
        options=merged_opts,
    )


def _build_transport_config(
    dlg: FlashDialog,
    prov: FlashProvider,
    tid: str,
    ch: str,
) -> TransportConfig:
    can_bitrate = dlg._bitrate if is_valid_live_can_bitrate(dlg._bitrate) else DEFAULT_BITRATE  # noqa: SLF001
    session_opts = dict(getattr(dlg, "_transport_options", {}) or {})
    pref_fn = getattr(prov, "preferred_transport_config", None)
    pref_cfg = pref_fn(tid, ch) if callable(pref_fn) else None
    if isinstance(pref_cfg, TransportConfig):
        return _merge_preferred_transport_config(pref_cfg, session_opts, dlg._transport_provider)  # noqa: SLF001
    if tid == "serial-kline":
        return TransportConfig(
            provider_id=tid,
            channel=ch,
            interface="kline",
            protocol="kline",
            bitrate=10_400,
            listen_only=False,
        )
    if tid in {"j2534", "sm2"}:
        j_iface = dlg._transport_interface.strip().lower()  # noqa: SLF001
        if j_iface not in {"can", "iso15765"}:
            j_iface = "can"
        return TransportConfig(
            provider_id=tid,
            channel=ch,
            interface=j_iface,
            protocol=j_iface,
            bitrate=can_bitrate,
            listen_only=False,
            options=(
                session_opts if (tid == "sm2" and tid == dlg._transport_provider) else {}  # noqa: SLF001
            ),
        )
    if tid == "gs_usb":
        return TransportConfig(
            provider_id="gs_usb",
            channel=ch,
            interface="can",
            protocol="can",
            bitrate=can_bitrate,
            listen_only=False,
            options=(session_opts if tid == dlg._transport_provider else {}),  # noqa: SLF001
        )
    iface = dlg._transport_interface if tid == dlg._transport_provider else ""  # noqa: SLF001
    if tid == "python-can":
        ch_u = ch.upper()
        if ch_u.startswith("PCAN_"):
            iface = "pcan"
        elif ch.startswith("vcan"):
            iface = (
                "virtual"
                if dlg._transport_interface.lower() == "virtual"  # noqa: SLF001
                else "socketcan"
            )
        elif ch.startswith(("can", "slcan")):
            iface = "socketcan"
    return TransportConfig(
        provider_id=tid,
        channel=ch,
        interface=iface,
        protocol="can",
        bitrate=can_bitrate,
        listen_only=False,
        reset_channel=dlg._reset_channel if tid == "python-can" else False,  # noqa: SLF001
    )


def open_flash_connection(
    dlg: FlashDialog,
    prov: FlashProvider,
    *,
    transport_id: str | None = None,
    channel: str | None = None,
) -> tuple[object, bool]:
    if dlg._connection_factory is not None:  # noqa: SLF001
        return dlg._connection_factory(prov), False  # noqa: SLF001
    caps = provider_capabilities(prov)
    if caps.supported_transports == ("simulated",):
        return None, False
    if dlg._transport_registry is None:  # noqa: SLF001
        raise RuntimeError(f"No transport registry configured for provider {prov.provider_id!r}.")
    tid = (
        dlg._transport_provider.strip()  # noqa: SLF001
        if transport_id is None
        else transport_id.strip()
    )
    if not tid:
        raise RuntimeError(
            f"No adapter configured for provider {prov.provider_id!r} "
            "(configure in Settings -> Connection)."
        )
    if caps.supported_transports and tid not in caps.supported_transports:
        allowed = ", ".join(caps.supported_transports)
        raise RuntimeError(
            f"Adapter {tid!r} is not supported by provider {prov.provider_id!r} "
            f"(requires: {allowed})."
        )
    try:
        tp = dlg._transport_registry.get(tid)  # noqa: SLF001
    except KeyError as exc:
        raise RuntimeError(f"Transport plugin {tid!r} is not registered.") from exc
    if tp is None:
        raise RuntimeError(f"Transport plugin {tid!r} is not registered.")
    ch = dlg._channel.strip() if channel is None else channel.strip()  # noqa: SLF001
    cfg = _build_transport_config(dlg, prov, tid, ch)
    return tp.open(cfg), True


def close_flash_connection(conn: object, *, owns_conn: bool) -> None:
    if conn is not None and owns_conn:
        close_fn = getattr(conn, "close", None)
        if callable(close_fn):
            with contextlib.suppress(Exception):
                close_fn()


def can_recalculate_checksums(dlg: FlashDialog) -> bool:
    if not dlg._target_image:  # noqa: SLF001
        return False
    if dlg._last_checksum_source == "missing":  # noqa: SLF001
        return False
    rom_def = dlg._rom_definition  # noqa: SLF001
    if rom_def is not None:
        return (
            resolve_checksum_provider(rom_def, registry=dlg._checksum_registry) is not None  # noqa: SLF001
            or rom_def.checksum_layout is not None
        )
    prov = dlg.selected_provider()
    return prov is not None and callable(getattr(prov, "recalculate_image_checksums", None))


def _recalc_bytes(
    dlg: FlashDialog,
    rom_def: RomDefinition | None,
    prov: FlashProvider | None,
    *,
    prot_end: int,
) -> bytes | None:
    prov_recalc = getattr(prov, "recalculate_image_checksums", None) if prov is not None else None
    eff_def = _strip_protected_stock_prefix(rom_def, prot_end)
    cs_provider = (
        resolve_checksum_provider(eff_def, registry=dlg._checksum_registry)  # noqa: SLF001
        if eff_def is not None
        else None
    )
    img = dlg._target_image  # noqa: SLF001
    if cs_provider is not None and eff_def is not None:
        updated = recalculate_rom_definition_checksums(
            img,
            eff_def,
            registry=dlg._checksum_registry,  # noqa: SLF001
        )
        if callable(prov_recalc):
            with contextlib.suppress(Exception):
                raw_up = prov_recalc(updated)
                if isinstance(raw_up, (bytes, bytearray)):
                    updated = recalculate_rom_definition_checksums(
                        bytes(raw_up),
                        eff_def,
                        registry=dlg._checksum_registry,  # noqa: SLF001
                    )
        return bytes(updated)
    if rom_def is not None and rom_def.checksum_layout is not None:
        updated = recalc_rom_checksums(img, rom_def.checksum_layout)
        if callable(prov_recalc):
            with contextlib.suppress(Exception):
                raw_up = prov_recalc(updated)
                if isinstance(raw_up, (bytes, bytearray)):
                    updated = recalc_rom_checksums(bytes(raw_up), rom_def.checksum_layout)
        return bytes(updated)
    if rom_def is not None:
        return None
    if callable(prov_recalc):
        raw_up = prov_recalc(img)
        if isinstance(raw_up, (bytes, bytearray)):
            return bytes(raw_up)
    return None


def recalculate_target_checksums(dlg: FlashDialog) -> tuple[bool, str, str]:
    """Recalculate checksums on the in-memory target image and refresh audit state."""
    if not can_recalculate_checksums(dlg):
        return False, dlg._last_checksum_text, ""  # noqa: SLF001
    prov = dlg.selected_provider()
    caps = provider_capabilities(prov) if prov is not None else None
    raw_prot = max(0, int(caps.protected_prefix_bytes)) if caps is not None else 0
    prot_end = raw_prot if 0 < raw_prot <= len(dlg._target_image) else 0  # noqa: SLF001
    orig_prefix = dlg._target_image[:prot_end] if prot_end > 0 else b""  # noqa: SLF001
    try:
        updated = _recalc_bytes(dlg, dlg._rom_definition, prov, prot_end=prot_end)  # noqa: SLF001
    except Exception as exc:  # noqa: BLE001
        dlg._append_log(f"Checksum recalculation failed: {exc}")  # noqa: SLF001
        return False, f"Error: {exc}", ""
    if updated is None:
        return False, dlg._last_checksum_text, ""  # noqa: SLF001
    if prot_end > 0:
        updated = orig_prefix + updated[prot_end:]
    dlg._target_image = bytes(updated)  # noqa: SLF001
    sha8 = hashlib.sha256(dlg._target_image).hexdigest()[:8].upper()  # noqa: SLF001
    dlg._refresh_target_display()  # noqa: SLF001
    dlg._run_local_image_audit()  # noqa: SLF001
    dlg._append_log(  # noqa: SLF001
        f"Checksums recalculated in memory (SHA-256: {sha8}; file on disk unchanged)."
    )
    return dlg._last_checksum_valid, dlg._last_checksum_text, sha8  # noqa: SLF001


def _audit_size(dlg: FlashDialog, img: bytes, caps: FlashCapabilities | None) -> None:
    ident = dlg._last_identity  # noqa: SLF001
    size_str = _format_size(len(img))
    if ident is not None and ident.rom_size > 0 and len(img) != ident.rom_size:
        dlg._last_size_ok = False  # noqa: SLF001
        dlg._last_size_blocker = (  # noqa: SLF001
            f"ROM size mismatch: image is {size_str}, ECU requires {_format_size(ident.rom_size)}."
        )
    elif caps is not None and caps.expected_rom_sizes and len(img) not in caps.expected_rom_sizes:
        expected_str = " / ".join(_format_size(s) for s in caps.expected_rom_sizes)
        dlg._last_size_ok = False  # noqa: SLF001
        dlg._last_size_blocker = (  # noqa: SLF001
            f"ROM size {size_str} is not supported by this flasher ({expected_str})."
        )
    if dlg._last_size_ok:  # noqa: SLF001
        set_badge(dlg.check_size_badge, f"Size: {size_str}", "normal")
    else:
        set_badge(
            dlg.check_size_badge,
            f"Size mismatch ({size_str})",
            "bad",
            dlg._last_size_blocker,  # noqa: SLF001
        )


def _rom_id_compatible_with_ecu(
    ecu_tag: str,
    rom_def: RomDefinition,
    embedded: str,
    *,
    def_matches_image: bool,
    part_prefixes: tuple[str, ...],
) -> bool:
    if not ecu_tag:
        return False
    if not def_matches_image:
        return bool(embedded) and _ids_compatible(ecu_tag, embedded, part_prefixes=part_prefixes)
    return (
        _ids_compatible(ecu_tag, rom_def.rom_id.xmlid, part_prefixes=part_prefixes)
        or (bool(embedded) and _ids_compatible(ecu_tag, embedded, part_prefixes=part_prefixes))
        or (
            bool(rom_def.rom_id.ecu_id)
            and _ids_compatible(ecu_tag, rom_def.rom_id.ecu_id, part_prefixes=part_prefixes)
        )
    )


def _audit_rom_id(
    dlg: FlashDialog,
    img: bytes,
    caps: FlashCapabilities | None,
) -> None:
    rom_def = dlg._rom_definition  # noqa: SLF001
    ident = dlg._last_identity  # noqa: SLF001
    if rom_def is None or ident is None or ident.in_bootloader:
        dlg.check_id_badge.setVisible(False)
        dlg.supersession_detail_label.setVisible(False)
        return
    xmlid = rom_def.rom_id.xmlid
    def_matches_image = bool(img and rom_def.match_image(img))
    embedded = _extract_embedded_rom_id(img, rom_def) if img else ""
    target_id = xmlid if def_matches_image else (embedded or xmlid)
    ecu_tag = (ident.rom_id or ident.ecu_id).strip()
    part_prefixes = caps.ecu_part_prefixes if caps is not None else ()
    if _rom_id_compatible_with_ecu(
        ecu_tag,
        rom_def,
        embedded,
        def_matches_image=def_matches_image,
        part_prefixes=part_prefixes,
    ):
        dlg.check_id_badge.setVisible(False)
        dlg.supersession_detail_label.setVisible(False)
        return

    dlg._last_rom_id_mismatch = True  # noqa: SLF001
    dlg._last_ecu_rom_id = ecu_tag  # noqa: SLF001
    dlg._last_target_rom_id = target_id  # noqa: SLF001
    matched_sup = (
        resolve_advisory_supersession(
            dlg._supersessions,  # noqa: SLF001
            ecu_tag,
            image_rom_id=embedded,
            rom_definition=rom_def if def_matches_image else None,
            part_prefixes=part_prefixes,
        )
        if ecu_tag
        else None
    )
    dlg._detected_supersession = matched_sup  # noqa: SLF001
    if not ecu_tag:
        warn = (
            f"ECU did not report a ROM/ECU identifier (target image: {target_id}). "
            "Verify hardware compatibility; full flash write is required."
        )
        dlg._supersession_detail = ""  # noqa: SLF001
        dlg._last_rom_id_warning = warn  # noqa: SLF001
        dlg.supersession_detail_label.setText(
            f"Cross-flash: <unknown ECU> -> {target_id} "
            "(ECU did not report a ROM ID; full write required)."
        )
        dlg.supersession_detail_label.setStyleSheet(
            f"font-family: {MONO_CSS}; font-size: 11px; color: #FBBF24;"
        )
        dlg.supersession_detail_label.setVisible(True)
        badge_tip = warn
        badge_ecu = "unknown"
    elif matched_sup is not None:
        detail = format_advisory_supersession(matched_sup)
        dlg._supersession_detail = detail  # noqa: SLF001
        dlg._last_rom_id_warning = ""  # noqa: SLF001
        dlg.supersession_detail_label.setText(detail)
        dlg.supersession_detail_label.setStyleSheet(f"font-family: {MONO_CSS}; font-size: 11px;")
        dlg.supersession_detail_label.setVisible(True)
        badge_tip = detail
        badge_ecu = ecu_tag
    else:
        warn = format_unknown_cross_flash_warning(ecu_tag, target_id)
        dlg._supersession_detail = ""  # noqa: SLF001
        dlg._last_rom_id_warning = warn  # noqa: SLF001
        dlg.supersession_detail_label.setText(
            f"Cross-flash: {ecu_tag} -> {target_id} "
            "(not listed in compatibility catalog; full write required)."
        )
        dlg.supersession_detail_label.setStyleSheet(
            f"font-family: {MONO_CSS}; font-size: 11px; color: #FBBF24;"
        )
        dlg.supersession_detail_label.setVisible(True)
        badge_tip = warn
        badge_ecu = ecu_tag
    set_badge(
        dlg.check_id_badge,
        f"ROM ID: {target_id} (ECU: {badge_ecu})",
        "warn",
        badge_tip,
    )
    dlg.check_id_badge.setVisible(True)


def _apply_checksum_report_badges(
    dlg: FlashDialog,
    cs_report: ChecksumReport,
    *,
    prot_end: int,
    from_fallback: bool,
) -> None:
    writable_bad = [d for d in cs_report.mismatches if d.field >= prot_end]
    ignored_low = [d for d in cs_report.mismatches if d.field < prot_end]
    writable_total = sum(1 for d in cs_report.domains if d.field >= prot_end)
    if writable_total <= 0:
        dlg._last_checksum_valid = False  # noqa: SLF001
        dlg._last_checksum_text = "Checksums: 0 writable domains"  # noqa: SLF001
        set_badge(dlg.check_checksum_badge, dlg._last_checksum_text, "bad")  # noqa: SLF001
        return
    if not writable_bad:
        dlg._last_checksum_valid = True  # noqa: SLF001
        if from_fallback:
            dlg._last_checksum_text = (  # noqa: SLF001
                "Checksums: dual-SUM16 OK (load ROM defs for runtime32)"
            )
            tip = (
                f"{cs_report.layout_key}: {writable_total} bootloader domain(s) valid; "
                "load a ROM definition pack to verify runtime32 checksums as well."
            )
            set_badge(dlg.check_checksum_badge, dlg._last_checksum_text, "warn", tip)  # noqa: SLF001
        else:
            dlg._last_checksum_text = (  # noqa: SLF001
                f"Checksums: OK ({writable_total}/{writable_total})"
            )
            tip = f"{cs_report.layout_key}: {writable_total} writable domain(s) valid" + (
                f"; ignored immutable low-ROM < 0x{prot_end:X}: "
                + ", ".join(f"{d.key}={d.stored:#x}/{d.calculated:#x}" for d in ignored_low)
                if ignored_low
                else ""
            )
            set_badge(dlg.check_checksum_badge, dlg._last_checksum_text, "normal", tip)  # noqa: SLF001
        return
    dlg._last_checksum_valid = False  # noqa: SLF001
    bad_keys = ", ".join(d.key for d in writable_bad)
    dlg._last_checksum_text = f"Checksums: invalid ({bad_keys})"  # noqa: SLF001
    tip = "Writable checksum mismatch: " + ", ".join(
        f"{d.key}={d.stored:#x}/{d.calculated:#x}" for d in writable_bad
    )
    set_badge(dlg.check_checksum_badge, dlg._last_checksum_text, "bad", tip)  # noqa: SLF001


def _missing_checksum_badge_info(dlg: FlashDialog) -> tuple[str, str, str]:
    """Return neutral ``(badge_text, tooltip_text, short_blocker)`` for missing checksums."""
    defn = dlg._rom_definition  # noqa: SLF001
    if defn is not None and defn.format_id == "romraider-xml":
        tip = (
            "RomRaider XML definition has no native checksum layout. "
            "Install a platform plugin (Tools -> Plugins -> Catalog) or use a native "
            "definition pack in ROM -> Definition Manager."
        )
        blocker = (
            "Checksums unsupported for this RomRaider XML definition \u2013 "
            "install a platform plugin or use a native definition."
        )
        return ("Checksums: unsupported", tip, blocker)
    if defn is not None:
        tip = (
            f"ROM definition '{defn.rom_id.xmlid}' has no registered checksum provider. "
            "Install or enable the matching platform plugin in Tools -> Plugins."
        )
        blocker = (
            "Checksums unsupported for this ROM definition \u2013 "
            "install or enable a platform plugin with checksum support."
        )
        return ("Checksums: unsupported", tip, blocker)
    tip = (
        "No ROM definition matched this image. Install a platform plugin "
        "(Tools -> Plugins -> Catalog) or load a native definition pack in "
        "ROM -> Definition Manager."
    )
    blocker = (
        "No ROM definition matched \u2013 load a native definition pack or install "
        "a platform plugin before flashing."
    )
    return ("Checksums: no ROM definition", tip, blocker)


def run_local_image_audit(dlg: FlashDialog) -> None:
    """Offline check of target ROM: size (hard), checksums (hard), ROM ID (advisory)."""
    prov = dlg.selected_provider()
    caps = provider_capabilities(prov) if prov is not None else None
    img = dlg._target_image  # noqa: SLF001

    dlg._last_size_ok = True  # noqa: SLF001
    dlg._last_size_blocker = ""  # noqa: SLF001
    dlg._last_rom_id_warning = ""  # noqa: SLF001
    dlg._last_rom_id_mismatch = False  # noqa: SLF001
    dlg._last_ecu_rom_id = ""  # noqa: SLF001
    dlg._last_target_rom_id = ""  # noqa: SLF001
    dlg._detected_supersession = None  # noqa: SLF001
    dlg._supersession_detail = ""  # noqa: SLF001
    dlg._last_checksum_valid = True  # noqa: SLF001
    dlg._last_checksum_source = ""  # noqa: SLF001
    dlg._last_checksum_text = "Checksums: --"  # noqa: SLF001
    dlg._last_checksum_blocker = ""  # noqa: SLF001

    if not img:
        evaluate_dialog_write_constraints(dlg, img, prov, caps)
        refresh_image_match_status(dlg)
        set_badge(dlg.check_size_badge, "Size: --", "normal")
        set_badge(dlg.check_checksum_badge, "Checksums: --", "normal")
        dlg.check_id_badge.setVisible(False)
        dlg.supersession_detail_label.setVisible(False)
        dlg.fix_checksums_btn.setVisible(False)
        return

    _audit_size(dlg, img, caps)
    _audit_rom_id(dlg, img, caps)
    evaluate_dialog_write_constraints(dlg, img, prov, caps)
    refresh_image_match_status(dlg)

    prot_end = max(0, int(caps.protected_prefix_bytes) if caps is not None else 0)
    audit = audit_writable_image_checksums(
        img,
        rom_definition=dlg._rom_definition,  # noqa: SLF001
        checksum_verifier=dlg._checksum_verifier,  # noqa: SLF001
        checksum_registry=dlg._checksum_registry,  # noqa: SLF001
        provider=prov,
        prot_end=prot_end,
    )
    dlg._last_checksum_source = audit.source  # noqa: SLF001

    if audit.source == "error":
        dlg._last_checksum_valid = False  # noqa: SLF001
        dlg._last_checksum_text = f"Checksums: error ({audit.detail})"  # noqa: SLF001
        set_badge(dlg.check_checksum_badge, "Checksums: error", "bad", audit.detail)
    elif audit.report is not None:
        _apply_checksum_report_badges(
            dlg,
            audit.report,
            prot_end=prot_end,
            from_fallback=(audit.source == "provider_fallback"),
        )
    elif audit.source == "verifier":
        dlg._last_checksum_valid = audit.ok  # noqa: SLF001
        dlg._last_checksum_text = "Checksums: OK" if audit.ok else "Checksums: invalid"  # noqa: SLF001
        set_badge(
            dlg.check_checksum_badge,
            dlg._last_checksum_text,  # noqa: SLF001
            "normal" if audit.ok else "bad",
        )
    else:
        dlg._last_checksum_valid = False  # noqa: SLF001
        badge_txt, tip_txt, blocker_txt = _missing_checksum_badge_info(dlg)
        dlg._last_checksum_text = badge_txt  # noqa: SLF001
        dlg._last_checksum_blocker = blocker_txt  # noqa: SLF001
        set_badge(dlg.check_checksum_badge, badge_txt, "bad", tip_txt)

    dlg.fix_checksums_btn.setVisible(
        (not dlg._last_checksum_valid) and can_recalculate_checksums(dlg)  # noqa: SLF001
    )


def _has_whole_token(haystack: str, tok_str: str) -> bool:
    t_low = tok_str.strip().lower()
    return len(t_low) >= 3 and (
        re.search(rf"(?<![a-z0-9]){re.escape(t_low)}(?![a-z0-9])", haystack) is not None
    )


def _score_provider_for_def(
    rom_def: RomDefinition,
    haystack: str,
    caps: FlashCapabilities,
    img_len: int,
) -> int:
    score = 0
    rid = rom_def.rom_id
    id_candidates = [
        s.strip().upper() for s in (rid.ecu_id, rid.xmlid, rid.case_id) if s and s.strip()
    ]
    if caps.ecu_part_prefixes and any(
        cand.startswith(pref.strip().upper())
        for cand in id_candidates
        for pref in caps.ecu_part_prefixes
        if pref and pref.strip()
    ):
        score += 40
    for tok in (rid.memmodel, rid.flash_method, rid.checksum_module):
        if _has_whole_token(haystack, tok):
            score += 30
    for tok in (rid.make, rid.model):
        if _has_whole_token(haystack, tok):
            score += 20
    for tok in (rid.ecu_id, rid.xmlid):
        if _has_whole_token(haystack, tok):
            score += 10
    eff_size = img_len if img_len > 0 else rid.file_size
    if eff_size > 0 and caps.expected_rom_sizes and eff_size in caps.expected_rom_sizes:
        score += 15
    return score


def _score_provider(
    prov: FlashProvider,
    rom_def: RomDefinition | None,
    img_len: int,
) -> int:
    caps = provider_capabilities(prov)
    pid_low = prov.provider_id.strip().lower()
    haystack = " ".join(
        (
            pid_low,
            prov.display_name.lower(),
            *(str(e).lower() for e in (prov.supported_ecus or ())),
        )
    )
    if rom_def is not None:
        score = _score_provider_for_def(rom_def, haystack, caps, img_len)
    elif img_len > 0 and caps.expected_rom_sizes and img_len in caps.expected_rom_sizes:
        score = 15
    else:
        score = 0

    if score > 0:
        if caps.write_hardware_qualified:
            score += 5
        if pid_low != "j2534.uds":
            score += 2
    return score


def best_matching_provider_id(dlg: FlashDialog) -> str:
    """Return the highest-scoring registered FlashProvider for the active ROM, if any."""
    providers = dlg._registry.providers()  # noqa: SLF001
    if len(providers) <= 1:
        return providers[0].provider_id if providers else ""
    rom_def = dlg._rom_definition  # noqa: SLF001
    img_len = len(dlg._target_image)  # noqa: SLF001
    if rom_def is None and img_len <= 0:
        return ""
    scored = [
        (_score_provider(prov, rom_def, img_len), idx, prov.provider_id)
        for idx, prov in enumerate(providers)
    ]
    first_score = scored[0][0]
    best_score, _best_idx, best_pid = max(scored, key=lambda item: (item[0], -item[1]))
    return best_pid if best_score > first_score else ""
