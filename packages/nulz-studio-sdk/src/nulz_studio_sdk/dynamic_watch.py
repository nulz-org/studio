"""Toolkit-free Studio extensions for Layer 2/3 Dynamic Watch providers."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Literal, Protocol, runtime_checkable

from nulz_telemetry.dynamic import DynamicWatchProvider

DynamicWatchTransportMode = Literal["can", "protocol"]


@dataclass(frozen=True)
class DynamicWatchProfileOption:
    """Selectable ECU layout/profile entry advertised by a ``DynamicWatchProvider``."""

    profile_id: str
    display_name: str
    ecu_identity: Mapping[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        pid = str(self.profile_id or "").strip()
        if not pid:
            raise ValueError("DynamicWatchProfileOption.profile_id cannot be empty")
        object.__setattr__(self, "profile_id", pid)
        label = str(self.display_name or pid).strip() or pid
        object.__setattr__(self, "display_name", label)
        if not isinstance(self.ecu_identity, Mapping):
            raise TypeError("DynamicWatchProfileOption.ecu_identity must be a mapping")
        object.__setattr__(self, "ecu_identity", dict(self.ecu_identity))


@runtime_checkable
class CanWatchConnection(Protocol):
    """CAN TX adapter handed to CAN-backed ``DynamicWatchProvider`` instances."""

    @property
    def config(self) -> Any:  # noqa: ANN401
        """Return a config object exposing ``listen_only: bool``."""
        ...

    def send_frame(
        self,
        arb_id: int,
        payload: bytes,
        *,
        spacing_s: float = 0.0,
        is_extended_id: bool = False,
    ) -> bool:
        """Submit one 1..8 byte CAN frame with optional inter-frame pacing."""
        ...

    def send_batch(
        self,
        arb_id: int,
        payloads: Sequence[bytes],
        *,
        spacing_s: float = 0.0,
        is_extended_id: bool = False,
    ) -> bool:
        """Atomically enqueue a paced sequence of CAN frames for one arbitration ID."""
        ...


@runtime_checkable
class StudioDynamicWatchProvider(DynamicWatchProvider, Protocol):
    """Optional Studio-aware extensions on top of ``nulz_telemetry.DynamicWatchProvider``.

    Providers implementing only the Layer 2 ``DynamicWatchProvider`` contract
    remain 100% compatible and default to ``transport_mode = "can"``,
    ``protocol_ids = ()``, and no extra lifecycle hooks.
    """

    transport_mode: DynamicWatchTransportMode
    protocol_ids: tuple[str, ...]

    def list_ecu_profiles(self) -> Sequence[DynamicWatchProfileOption]:
        """Return manually selectable ECU layout profiles for fallback selection."""
        ...

    def read_sample(self, connection: object) -> Mapping[str, Any]:
        """Poll one watch sample over a ``ProtocolSession`` connection."""
        ...

    def on_bus_disconnected(self) -> None:
        """Reset transient confirmed/session state when the vehicle link drops."""
        ...


def canonical_watch_key(raw_key: str) -> str:
    """Ensure a dynamic watch signal key carries the canonical ``watch:`` prefix."""
    cleaned = str(raw_key or "").strip()
    if not cleaned:
        return ""
    return cleaned if cleaned.startswith("watch:") else f"watch:{cleaned}"


def provider_transport_mode(provider: object) -> DynamicWatchTransportMode:
    """Read optional ``transport_mode`` from a watch provider (default ``'can'``)."""
    raw = str(getattr(provider, "transport_mode", "can") or "can").strip().lower()
    return "protocol" if raw == "protocol" else "can"


def provider_protocol_ids(provider: object) -> tuple[str, ...]:
    """Read optional lowercase ``protocol_ids`` tuple from a watch provider."""
    raw: object = getattr(provider, "protocol_ids", ())
    if isinstance(raw, str):
        cleaned = raw.strip().lower()
        return (cleaned,) if cleaned else ()
    if not isinstance(raw, Sequence):
        return ()
    out: list[str] = []
    for item in raw:
        pid = str(item or "").strip().lower()
        if pid and pid not in out:
            out.append(pid)
    return tuple(out)


def _coerce_profile_option(item: object) -> DynamicWatchProfileOption | None:
    if isinstance(item, DynamicWatchProfileOption):
        return item
    if isinstance(item, Mapping):
        pid = str(item.get("profile_id") or item.get("layout") or item.get("id") or "").strip()
        if not pid:
            return None
        name = str(item.get("display_name") or item.get("name") or pid).strip()
        raw_ident = item.get("ecu_identity")
        ident = dict(raw_ident) if isinstance(raw_ident, Mapping) else {"layout": pid}
        return DynamicWatchProfileOption(profile_id=pid, display_name=name, ecu_identity=ident)
    if isinstance(item, (tuple, list)) and len(item) >= 2:
        pid = str(item[0] or "").strip()
        if not pid:
            return None
        name = str(item[1] or pid).strip()
        ident = (
            dict(item[2]) if len(item) >= 3 and isinstance(item[2], Mapping) else {"layout": pid}
        )
        return DynamicWatchProfileOption(profile_id=pid, display_name=name, ecu_identity=ident)
    return None


def provider_ecu_profiles(provider: object) -> tuple[DynamicWatchProfileOption, ...]:
    """Read optional manually selectable ECU profiles from ``provider.list_ecu_profiles()``."""
    fn = getattr(provider, "list_ecu_profiles", None)
    if not callable(fn):
        return ()
    try:
        raw_items = fn()
    except Exception:  # noqa: BLE001
        return ()
    if not isinstance(raw_items, Sequence) or isinstance(raw_items, (str, bytes)):
        return ()
    out: list[DynamicWatchProfileOption] = []
    seen: set[str] = set()
    for item in raw_items:
        opt = _coerce_profile_option(item)
        if opt is None or opt.profile_id in seen:
            continue
        seen.add(opt.profile_id)
        out.append(opt)
    return tuple(out)


__all__ = [
    "CanWatchConnection",
    "DynamicWatchProfileOption",
    "DynamicWatchTransportMode",
    "StudioDynamicWatchProvider",
    "canonical_watch_key",
    "provider_ecu_profiles",
    "provider_protocol_ids",
    "provider_transport_mode",
]
