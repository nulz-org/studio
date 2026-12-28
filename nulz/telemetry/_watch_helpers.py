"""Internal helpers and runtime data types for Layer 3 Dynamic Watch."""

from __future__ import annotations

import inspect
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from nulz_telemetry.dynamic import DynamicWatchPlan, DynamicWatchStatus

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

    from nulz_studio_sdk.dynamic_watch import DynamicWatchTransportMode

    from nulz._controller_host import _ControllerHost


@dataclass(frozen=True)
class _WatchConnConfig:
    listen_only: bool


class ControllerCanWatchConnection:
    """``CanWatchConnection`` adapter submitting paced frames via ``DashboardController``."""

    def __init__(self, controller: _ControllerHost) -> None:
        self._controller = controller

    @property
    def config(self) -> _WatchConnConfig:
        ctrl = self._controller
        listen_only = bool(
            getattr(ctrl, "pcan_listen_only", False) or not getattr(ctrl, "control_active", False)
        )
        return _WatchConnConfig(listen_only=listen_only)

    def _can_transmit(self) -> bool:
        ctrl = self._controller
        if ctrl.bus_exclusive_active or ctrl.player is not None or ctrl.demo_source:
            return False
        return bool(ctrl.control_active and not ctrl.pcan_listen_only)

    def send_frame(
        self,
        arb_id: int,
        payload: bytes,
        *,
        spacing_s: float = 0.0,
        is_extended_id: bool = False,
    ) -> bool:
        if not self._can_transmit():
            return False
        return self._controller.send_can_frame(
            arb_id,
            payload,
            command="dynamic_watch",
            spacing_s=spacing_s,
            is_extended_id=is_extended_id,
        )

    def send_batch(
        self,
        arb_id: int,
        payloads: Sequence[bytes],
        *,
        spacing_s: float = 0.0,
        is_extended_id: bool = False,
    ) -> bool:
        if not self._can_transmit():
            return False
        return self._controller.send_can_batch(
            arb_id,
            payloads,
            spacing_s=spacing_s,
            command="dynamic_watch",
            is_extended_id=is_extended_id,
        )


@dataclass(frozen=True)
class DynamicWatchRuntimeState:
    """Immutable snapshot of the active Layer 3 Dynamic Watch runtime."""

    active: bool = False
    provider_id: str = ""
    provider_name: str = ""
    transport_mode: DynamicWatchTransportMode = "can"
    status: DynamicWatchStatus = field(default_factory=DynamicWatchStatus)
    plan: DynamicWatchPlan | None = None
    signal_count: int = 0
    confirmed: bool = False
    revision: int = 0
    session_id: str | None = None
    ecu_identity: Mapping[str, Any] | None = None
    last_error: str = ""
    mid_recording_notice: str = ""


def _accepts_kwarg(fn: object, name: str) -> bool:
    if not callable(fn):
        return False
    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError):
        return False
    for param in sig.parameters.values():
        if param.kind == inspect.Parameter.VAR_KEYWORD or (
            param.name == name
            and param.kind
            in (inspect.Parameter.POSITIONAL_OR_KEYWORD, inspect.Parameter.KEYWORD_ONLY)
        ):
            return True
    return False


def _extract_rom_identity(rom_session: object | None) -> dict[str, Any]:
    if rom_session is None:
        return {}
    defn = getattr(rom_session, "definition", None)
    rid = getattr(defn, "rom_id", None) if defn is not None else None
    if rid is None:
        return {}
    out: dict[str, Any] = {}
    xmlid = str(getattr(rid, "xmlid", "") or "").strip()
    memmodel = str(getattr(rid, "memmodel", "") or "").strip()
    if xmlid:
        out["rom_id"] = xmlid
    if memmodel:
        out["mcu"] = memmodel
    return out


def _extract_ecu_info_identity(ecu_info: object | None) -> dict[str, Any]:
    if ecu_info is None:
        return {}
    out: dict[str, Any] = {}
    for attr in ("part_number", "ecu_id", "cal_id", "vin"):
        val = str(getattr(ecu_info, attr, "") or "").strip()
        if val:
            out[attr] = val
    if "rom_id" not in out:
        rom_guess = out.get("cal_id") or out.get("ecu_id") or out.get("part_number") or ""
        if rom_guess:
            out["rom_id"] = rom_guess
    return out


__all__ = [
    "ControllerCanWatchConnection",
    "DynamicWatchRuntimeState",
    "_accepts_kwarg",
    "_extract_ecu_info_identity",
    "_extract_rom_identity",
]
