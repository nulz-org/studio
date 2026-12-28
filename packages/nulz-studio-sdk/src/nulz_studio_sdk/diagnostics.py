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
    supports_live_polling: bool = False
    description: str = ""
    order: int = 100


@dataclass(frozen=True)
class FreezeFrameField:
    """One parameter captured in an ECU freeze-frame snapshot."""

    name: str
    value: float | str
    unit: str = ""


@dataclass(frozen=True)
class FreezeFrameSnapshot:
    """Freeze-frame snapshot returned by ``DiagnosticsProvider.read_freeze_frame``."""

    protocol_id: str
    dtc_code: str | None = None
    fields: tuple[FreezeFrameField, ...] = ()
    raw_hex: str = ""
    note: str = ""


@runtime_checkable
class DiagnosticsProviderProtocol(Protocol):
    """Protocol implemented by session-bound diagnostic providers.

    Providers may also implement an optional method::

        def read_freeze_frame(
            self,
            *,
            dtc_entry: DtcEntry | None = None,
            frame_number: int | None = None,
            timeout_s: float = 1.0,
        ) -> FreezeFrameSnapshot: ...

    When present and returning a ``FreezeFrameSnapshot``, ``DiagnosticsProvider``
    delegates freeze-frame reads to it. It is intentionally omitted from this
    ``@runtime_checkable`` protocol so providers without freeze-frame support
    remain structurally compatible.
    """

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
    "FreezeFrameField",
    "FreezeFrameSnapshot",
]
