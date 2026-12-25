"""Toolkit-free diagnostic target specifications and provider protocol."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Protocol, runtime_checkable

if TYPE_CHECKING:
    from collections.abc import Mapping

    from nulz_studio_sdk.protocols import DtcEntry


@dataclass(frozen=True)
class DiagnosticTargetSpec:
    """One addressable vehicle control module / diagnostic target for the generic DTC Manager."""

    target_id: str
    name: str
    protocol_id: str
    transport_hint: str = "can"  # "can" | "kline" | ""
    protocol_options: Mapping[str, Any] = field(default_factory=dict)
    supports_clear: bool = True
    supports_freeze_frame: bool = False
    description: str = ""
    order: int = 100


@runtime_checkable
class DiagnosticsProviderProtocol(Protocol):
    """Protocol implemented by session-bound diagnostic providers."""

    @property
    def protocol_id(self) -> str: ...

    def read_dtcs(
        self,
        *,
        include_pending: bool = True,
        include_permanent: bool = False,
        timeout_s: float = 1.0,
    ) -> list[DtcEntry]: ...

    def clear_dtcs(
        self,
        *,
        confirmed: bool = False,
        timeout_s: float = 2.0,
    ) -> bool: ...


__all__ = [
    "DiagnosticTargetSpec",
    "DiagnosticsProviderProtocol",
]
