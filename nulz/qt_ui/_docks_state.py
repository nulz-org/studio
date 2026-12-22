"""Base64 JSON serialization and parsing for two-side dock layouts."""

from __future__ import annotations

import base64
import json
from dataclasses import dataclass
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from nulz.extensions import DockRegistry
    from nulz.qt_ui._docks_chrome import DockEntry, SidePane


@dataclass(frozen=True)
class DockLayoutState:
    """Validated dock layout snapshot decoded from persisted settings."""

    sides: dict[str, str]
    order: dict[str, int]
    widths: dict[str, int]
    active: dict[str, str]
    pinned_sides: tuple[str, ...] | None
    legacy_pinned_docks: tuple[str, ...]


def encode_dock_layout_state(
    *,
    pinned_sides: list[str],
    sides: dict[str, str],
    order: dict[str, int],
    widths: dict[str, int],
    active: dict[str, str],
) -> str:
    """Return base64-encoded v3 workbench layout state."""
    payload = {
        "v": 3,
        "pinned_sides": pinned_sides,
        "sides": sides,
        "order": order,
        "widths": widths,
        "active": active,
    }
    return base64.b64encode(json.dumps(payload, separators=(",", ":")).encode("utf-8")).decode(
        "ascii"
    )


def _str_dict(raw: object) -> dict[str, str]:
    if not isinstance(raw, dict):
        return {}
    return {str(k): str(v) for k, v in raw.items() if isinstance(k, str) and isinstance(v, str)}


def _int_dict(raw: object) -> dict[str, int]:
    if not isinstance(raw, dict):
        return {}
    out: dict[str, int] = {}
    for k, v in raw.items():
        if isinstance(k, str) and isinstance(v, (int, float)) and not isinstance(v, bool):
            out[k] = int(v)
    return out


def decode_dock_layout_state(state_b64: str) -> DockLayoutState | None:
    """Decode and validate a base64-encoded v2 or v3 dock layout payload."""
    cleaned = (state_b64 or "").strip()
    if not cleaned:
        return None
    try:
        raw = base64.b64decode(cleaned.encode("ascii"), validate=True)
        if not raw.startswith(b"{"):
            return None
        doc = json.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        return None
    if not isinstance(doc, dict) or not any(
        k in doc for k in ("pinned_sides", "pinned", "sides", "order", "widths", "active")
    ):
        return None

    raw_pinned_sides = doc.get("pinned_sides")
    pinned_sides = (
        tuple(str(s) for s in raw_pinned_sides) if isinstance(raw_pinned_sides, list) else None
    )
    raw_pinned = doc.get("pinned")
    legacy_pinned = tuple(str(did) for did in raw_pinned) if isinstance(raw_pinned, list) else ()

    raw_order = doc.get("order")
    order_map: dict[str, int] = (
        {
            k: v
            for k, v in raw_order.items()
            if isinstance(k, str) and isinstance(v, int) and not isinstance(v, bool)
        }
        if isinstance(raw_order, dict)
        else {}
    )

    return DockLayoutState(
        sides=_str_dict(doc.get("sides")),
        order=order_map,
        widths=_int_dict(doc.get("widths")),
        active=_str_dict(doc.get("active")),
        pinned_sides=pinned_sides,
        legacy_pinned_docks=legacy_pinned,
    )


def apply_dock_layout_state(
    state: DockLayoutState,
    *,
    panes: dict[str, SidePane],
    docks: dict[str, DockEntry],
    widths: dict[str, int],
    registry: DockRegistry,
) -> None:
    """Apply a decoded ``DockLayoutState`` onto panes, dock entries, and widths."""
    if state.pinned_sides is not None:
        pinned_sides = {s for s in state.pinned_sides if s in panes}
    else:
        pinned_sides = {
            state.sides.get(did, docks[did].side)
            for did in state.legacy_pinned_docks
            if did in docks
        }

    for did, w in state.widths.items():
        if did in docks:
            widths[did] = registry.clamp_width(did, w)

    for did, entry in list(docks.items()):
        target_side = state.sides.get(did)
        if target_side in panes and target_side != entry.side:
            panes[entry.side].panel.stack.removeWidget(entry.widget)
            entry.side = target_side
            panes[target_side].panel.stack.addWidget(entry.widget)
        if did in state.order:
            entry.order = state.order[did]

    for side, pane in panes.items():
        pane.pinned = side in pinned_sides
        want_active = state.active.get(side)
        if (
            pane.pinned
            and want_active is not None
            and want_active in docks
            and docks[want_active].side == side
        ):
            pane.active_dock_id = want_active
            pane.width_px = widths.get(want_active, pane.width_px)
        else:
            pane.active_dock_id = None


def reset_dock_entries(
    *,
    panes: dict[str, SidePane],
    docks: dict[str, DockEntry],
    widths: dict[str, int],
    registry: DockRegistry,
) -> None:
    """Reset panes and dock entries back to registry default side, order, and width."""
    for pane in panes.values():
        pane.pinned = False
        pane.active_dock_id = None

    for did, entry in list(docks.items()):
        spec = registry.get(did)
        default_side = spec.side if spec is not None and spec.side in ("left", "right") else "left"
        default_order = int(spec.order) if spec is not None else 100
        default_width = registry.clamp_width(
            did,
            spec.default_width if spec is not None else 280,
        )
        if entry.side != default_side:
            panes[entry.side].panel.stack.removeWidget(entry.widget)
            entry.side = default_side
            panes[default_side].panel.stack.addWidget(entry.widget)
        entry.order = default_order
        widths[did] = default_width
