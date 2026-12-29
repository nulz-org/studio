"""Vendor-agnostic protocol registry and passive CAN frame decoder state helpers for MCP."""

from __future__ import annotations

import time
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, TypeGuard


def _is_int(value: object) -> TypeGuard[int]:
    return isinstance(value, int) and not isinstance(value, bool)


def _format_can_id_hex(can_id: int | None) -> str | None:
    if can_id is None:
        return None
    return f"0x{can_id:08X}" if can_id > 0x7FF else f"0x{can_id:03X}"


def _format_crc16(raw_crc: object) -> str | None:
    if _is_int(raw_crc):
        return f"0x{raw_crc:04X}"
    if isinstance(raw_crc, str) and raw_crc.strip():
        return raw_crc.strip()
    return None


def _provider_id_string(provider: object) -> str | None:
    if isinstance(provider, str):
        cleaned = provider.strip()
        return cleaned or None
    for attr in ("protocol_id", "provider_id", "id"):
        raw: object = getattr(provider, attr, None)
        if isinstance(raw, str) and raw.strip():
            return raw.strip()
    cls_name = type(provider).__name__
    return cls_name if cls_name and cls_name != "object" else None


def _desc_protocol_id(desc: object) -> str | None:
    if not isinstance(desc, Mapping):
        return None
    for key in ("protocol_id", "provider_id", "id"):
        raw: object = desc.get(key)
        if isinstance(raw, str) and raw.strip():
            return raw.strip()
    return None


def _dedupe_non_empty(items: list[str | None]) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for item in items:
        if item is not None and item not in seen:
            seen.add(item)
            out.append(item)
    return out


def resolve_registered_protocols(ctrl: object) -> list[str]:
    """Return clean string IDs for all registered diagnostic/logging protocol providers."""
    host = getattr(ctrl, "plugin_host", None)
    proto_reg = getattr(host, "protocols", None) if host is not None else None
    if proto_reg is None:
        proto_reg = getattr(ctrl, "protocol_registry", None)
    if proto_reg is None:
        return []

    providers_fn = getattr(proto_reg, "providers", None)
    if callable(providers_fn):
        return _dedupe_non_empty([_provider_id_string(p) for p in providers_fn()])

    describe_fn = getattr(proto_reg, "describe_providers", None)
    if callable(describe_fn):
        return _dedupe_non_empty([_desc_protocol_id(d) for d in describe_fn()])
    return []


def _decoder_base_can_id(provider: object) -> int | None:
    tdef = getattr(provider, "telemetry_def", None)
    if tdef is not None:
        frames = getattr(tdef, "frames", ()) or ()
        uses_base = (
            any(
                getattr(f, "can_id", None) is None and getattr(f, "can_id_offset", None) is not None
                for f in frames
            )
            or getattr(tdef, "control", None) is not None
        )
        candidates = (
            (
                getattr(provider, "base_can_id", None),
                getattr(provider, "can_id", None),
                getattr(tdef, "base_can_id", None),
            )
            if uses_base
            else (getattr(provider, "can_id", None),)
        )
    else:
        candidates = (
            getattr(provider, "base_can_id", None),
            getattr(provider, "can_id", None),
        )
    for raw in candidates:
        if _is_int(raw) and raw >= 0:
            return raw
    return None


def _first_int(*candidates: object) -> int | None:
    for cand in candidates:
        if _is_int(cand):
            return cand
    return None


def _identity_element(identity: object, index: int) -> int | None:
    if isinstance(identity, list) and len(identity) > index and _is_int(identity[index]):
        return int(identity[index])
    return None


def _resolve_received_identity(
    provider: object,
    *,
    decoded_frames: int,
    identity_snapshot: tuple[bool, object] | None,
) -> tuple[object, bool]:
    if decoded_frames <= 0:
        return None, False
    if identity_snapshot is not None:
        verified, snap_rec = identity_snapshot
        rec: object = list(snap_rec) if isinstance(snap_rec, tuple) else snap_rec
        return rec, verified
    rec_raw: object = getattr(provider, "reported_identity", None)
    if rec_raw is None:
        rec_raw = getattr(provider, "received_identity", None)
    rec = list(rec_raw) if isinstance(rec_raw, tuple) else rec_raw
    return rec, bool(getattr(provider, "schema_verified", False))


def _decoder_identity_fields(
    provider: object,
    *,
    decoded_frames: int,
    identity_snapshot: tuple[bool, object] | None = None,
) -> tuple[object, object, int | None, int | None, bool]:
    tdef = getattr(provider, "telemetry_def", None)
    wi = getattr(tdef, "wire_identity", None) if tdef is not None else None

    exp_raw = getattr(provider, "expected_identity", None)
    if exp_raw is None and wi is not None:
        wi_ver = getattr(wi, "protocol_version", None)
        wi_crc = getattr(wi, "expected_crc16", None)
        if _is_int(wi_ver) and _is_int(wi_crc):
            exp_raw = (wi_ver, wi_crc)
    exp: object = list(exp_raw) if isinstance(exp_raw, tuple) else exp_raw
    rec, verified = _resolve_received_identity(
        provider,
        decoded_frames=decoded_frames,
        identity_snapshot=identity_snapshot,
    )

    proto_ver = _first_int(
        _identity_element(exp, 0),
        _identity_element(rec, 0),
        getattr(provider, "protocol_version", None),
        getattr(wi, "protocol_version", None) if wi is not None else None,
    )
    crc_int = _first_int(
        _identity_element(exp, 1),
        _identity_element(rec, 1),
        getattr(provider, "schema_crc16", None),
        getattr(wi, "expected_crc16", None) if wi is not None else None,
    )
    return exp, rec, proto_ver, crc_int, verified


def _can_decoder_providers(model: object, ctrl: object | None = None) -> tuple[object, ...]:
    reg = getattr(model, "can_decoders", None)
    if reg is None and ctrl is not None:
        host = getattr(ctrl, "plugin_host", None)
        reg = getattr(host, "can_decoders", None) if host is not None else None
    if reg is None:
        return ()
    providers_fn = getattr(reg, "providers", None)
    if callable(providers_fn):
        return tuple(providers_fn())
    if callable(getattr(reg, "decode_frame", None)):
        return (reg,)
    return ()


def _serialize_can_decoder(
    provider: object,
    *,
    model: object,
    now_mono: float,
) -> dict[str, Any]:
    raw_id = getattr(provider, "decoder_id", None)
    did = raw_id.strip() if isinstance(raw_id, str) and raw_id.strip() else type(provider).__name__
    raw_name = getattr(provider, "display_name", None)
    display_name = raw_name.strip() if isinstance(raw_name, str) and raw_name.strip() else did

    count_fn = getattr(model, "decoder_frame_count", None)
    decoded_frames = int(count_fn(did)) if callable(count_fn) else 0
    last_fn = getattr(model, "decoder_last_seen_monotonic", None)
    last_seen = last_fn(did) if callable(last_fn) else None
    last_seen_age_s = (
        round(max(0.0, now_mono - float(last_seen)), 3)
        if isinstance(last_seen, (int, float)) and not isinstance(last_seen, bool)
        else None
    )

    snap_fn = getattr(model, "decoder_identity_snapshot", None)
    raw_snap: object = snap_fn(did) if callable(snap_fn) else None
    identity_snapshot: tuple[bool, object] | None = (
        (bool(raw_snap[0]), raw_snap[1])
        if isinstance(raw_snap, tuple) and len(raw_snap) == 2
        else None
    )
    exp, rec, proto_ver, crc_int, verified = _decoder_identity_fields(
        provider,
        decoded_frames=decoded_frames,
        identity_snapshot=identity_snapshot,
    )
    can_id = _decoder_base_can_id(provider)

    supported_count: int | None = None
    sup_ids_fn = getattr(provider, "supported_can_ids", None)
    if callable(sup_ids_fn):
        try:
            raw_ids = sup_ids_fn()
            if raw_ids is not None:
                supported_count = len(set(raw_ids))
        except Exception:  # noqa: BLE001
            supported_count = None

    active = decoded_frames > 0
    return {
        "decoder_id": did,
        "display_name": display_name,
        "kind": "can_decoder",
        "active": active,
        "decoded_frames": decoded_frames,
        "last_seen_age_s": last_seen_age_s,
        "can_id": can_id,
        "can_id_hex": _format_can_id_hex(can_id),
        "protocol_version": proto_ver,
        "schema_crc16": _format_crc16(crc_int),
        "schema_verified": verified,
        "expected_identity": exp,
        "received_identity": rec,
        "supported_can_ids_count": supported_count,
    }


def _serialize_can_tap(
    tid: str,
    *,
    stats_fn: object,
    now_mono: float,
) -> dict[str, Any]:
    decoded_frames = 0
    last_seen: float | None = None
    if callable(stats_fn):
        raw_stats: object = stats_fn(tid)
        if isinstance(raw_stats, tuple) and len(raw_stats) == 2:
            raw_count, raw_last = raw_stats
            if _is_int(raw_count):
                decoded_frames = raw_count
            if isinstance(raw_last, (int, float)) and not isinstance(raw_last, bool):
                last_seen = float(raw_last)
    last_seen_age_s = round(max(0.0, now_mono - last_seen), 3) if last_seen is not None else None
    return {
        "decoder_id": tid,
        "display_name": tid,
        "kind": "can_tap",
        "active": decoded_frames > 0,
        "decoded_frames": decoded_frames,
        "last_seen_age_s": last_seen_age_s,
        "can_id": None,
        "can_id_hex": None,
        "protocol_version": None,
        "schema_crc16": None,
        "schema_verified": False,
        "expected_identity": None,
        "received_identity": None,
        "supported_can_ids_count": None,
    }


def _collect_passive_decoders(
    model: object,
    *,
    ctrl: object | None,
    now_mono: float,
) -> tuple[list[dict[str, Any]], list[str]]:
    entries: list[dict[str, Any]] = []
    active_ids: list[str] = []
    seen_active: set[str] = set()

    for provider in _can_decoder_providers(model, ctrl):
        entry = _serialize_can_decoder(provider, model=model, now_mono=now_mono)
        entries.append(entry)
        did = str(entry["decoder_id"])
        if entry["active"] and did not in seen_active:
            seen_active.add(did)
            active_ids.append(did)

    taps_fn = getattr(ctrl, "active_can_protocol_taps", None) if ctrl is not None else None
    stats_fn = getattr(ctrl, "can_protocol_tap_stats", None) if ctrl is not None else None
    if callable(taps_fn):
        for raw_tid in taps_fn():
            tid = str(raw_tid).strip()
            if not tid:
                continue
            entry = _serialize_can_tap(tid, stats_fn=stats_fn, now_mono=now_mono)
            entries.append(entry)
            if entry["active"] and tid not in seen_active:
                seen_active.add(tid)
                active_ids.append(tid)

    return entries, active_ids


def _select_primary_active_decoder(
    entries: list[dict[str, Any]],
) -> dict[str, Any] | None:
    active_entries = [entry for entry in entries if entry["active"]]
    if not active_entries:
        return None

    def _rank(item: tuple[int, dict[str, Any]]) -> tuple[int, int, int, int, int, int]:
        idx, entry = item
        return (
            1 if entry["schema_verified"] else 0,
            1 if entry["received_identity"] is not None else 0,
            1 if entry["expected_identity"] is not None else 0,
            1 if (entry["protocol_version"] is not None or entry["can_id"] is not None) else 0,
            1 if entry["decoded_frames"] > 0 else 0,
            -idx,
        )

    return max(enumerate(active_entries), key=_rank)[1]


@dataclass(frozen=True)
class ResolvedProtocolState:
    """Resolved model + active passive CAN decoder protocol/schema state."""

    neutral_model: bool
    schema_verified: bool
    protocol_version: int | None
    schema_crc16: str | None
    can_id: int | None
    can_id_hex: str | None
    expected_identity: object
    received_identity: object
    active_can_decoders: list[str]
    passive_can_decoders: list[dict[str, Any]]


def decoder_identities(model: object) -> tuple[object, object]:
    """Return ``(expected_identity, received_identity)`` for legacy or active passive decoders."""
    legacy_decoder = getattr(model, "decoder", None)
    if legacy_decoder is not None:
        exp = getattr(legacy_decoder, "expected_identity", None)
        rec = getattr(legacy_decoder, "reported_identity", None)
        return (
            list(exp) if isinstance(exp, tuple) else exp,
            list(rec) if isinstance(rec, tuple) else rec,
        )
    entries, _active_ids = _collect_passive_decoders(model, ctrl=None, now_mono=time.monotonic())
    primary = _select_primary_active_decoder(entries)
    if primary is not None:
        exp = primary["expected_identity"]
        rec = primary["received_identity"]
        return (
            exp if exp is not None else getattr(model, "expected_identity", None),
            rec if rec is not None else getattr(model, "received_identity", None),
        )
    return (
        getattr(model, "expected_identity", None),
        getattr(model, "received_identity", None),
    )


def _now_monotonic(ctrl: object) -> float:
    clock = getattr(ctrl, "clock", None)
    mono_fn = getattr(clock, "monotonic", None) if clock is not None else None
    if callable(mono_fn):
        return float(mono_fn())
    return time.monotonic()


def _resolve_model_can_id(model: object) -> int | None:
    raw = getattr(model, "can_id", None)
    return raw if _is_int(raw) else None


def resolve_protocol_state(ctrl: object) -> ResolvedProtocolState:
    """Resolve unified schema/identity/stream state across legacy and passive CAN decoders."""
    model = getattr(ctrl, "model", None)
    if model is None:
        return ResolvedProtocolState(
            neutral_model=True,
            schema_verified=False,
            protocol_version=None,
            schema_crc16=None,
            can_id=None,
            can_id_hex=None,
            expected_identity=None,
            received_identity=None,
            active_can_decoders=[],
            passive_can_decoders=[],
        )

    entries, active_ids = _collect_passive_decoders(
        model,
        ctrl=ctrl,
        now_mono=_now_monotonic(ctrl),
    )
    legacy_decoder = getattr(model, "decoder", None)
    if legacy_decoder is not None:
        exp, rec = decoder_identities(model)
        raw_ver = (
            exp[0]
            if isinstance(exp, list) and len(exp) >= 1 and _is_int(exp[0])
            else getattr(model, "protocol_version", None)
        )
        proto_ver = int(raw_ver) if _is_int(raw_ver) else None
        raw_crc = (
            exp[1]
            if isinstance(exp, list) and len(exp) >= 2 and _is_int(exp[1])
            else getattr(model, "schema_crc16", None)
        )
        can_id = _resolve_model_can_id(model)
        return ResolvedProtocolState(
            neutral_model=False,
            schema_verified=bool(getattr(model, "schema_verified", False)),
            protocol_version=proto_ver,
            schema_crc16=_format_crc16(raw_crc),
            can_id=can_id,
            can_id_hex=_format_can_id_hex(can_id),
            expected_identity=exp,
            received_identity=rec,
            active_can_decoders=active_ids,
            passive_can_decoders=entries,
        )

    primary = _select_primary_active_decoder(entries)
    model_can_id = _resolve_model_can_id(model)
    model_ver = getattr(model, "protocol_version", None)
    model_ver_int = int(model_ver) if _is_int(model_ver) else None
    model_crc = _format_crc16(getattr(model, "schema_crc16", None))

    if primary is not None:
        eff_can_id = primary["can_id"] if primary["can_id"] is not None else model_can_id
        eff_ver = (
            primary["protocol_version"]
            if primary["protocol_version"] is not None
            else model_ver_int
        )
        eff_crc = primary["schema_crc16"] if primary["schema_crc16"] is not None else model_crc
        exp = primary["expected_identity"]
        rec = primary["received_identity"]
        return ResolvedProtocolState(
            neutral_model=False,
            schema_verified=bool(
                primary["schema_verified"] or getattr(model, "schema_verified", False)
            ),
            protocol_version=eff_ver,
            schema_crc16=eff_crc,
            can_id=eff_can_id,
            can_id_hex=_format_can_id_hex(eff_can_id),
            expected_identity=exp if exp is not None else getattr(model, "expected_identity", None),
            received_identity=rec if rec is not None else getattr(model, "received_identity", None),
            active_can_decoders=active_ids,
            passive_can_decoders=entries,
        )

    return ResolvedProtocolState(
        neutral_model=True,
        schema_verified=bool(getattr(model, "schema_verified", False)),
        protocol_version=model_ver_int,
        schema_crc16=model_crc,
        can_id=model_can_id,
        can_id_hex=_format_can_id_hex(model_can_id),
        expected_identity=getattr(model, "expected_identity", None),
        received_identity=getattr(model, "received_identity", None),
        active_can_decoders=active_ids,
        passive_can_decoders=entries,
    )
