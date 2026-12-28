"""Core toolkit-free telemetry, event, and virtual parameter record models."""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from nulz_telemetry.codecs import sanitize_alias
from nulz_telemetry.formulas import MAX_FORMULA_LENGTH

DEFAULT_BITRATE = 500_000
MAX_VIRTUAL_PARAMS = 100

_ID_RE = re.compile(r"^[\w-]{1,80}$")


@dataclass(frozen=True, slots=True)
class FrameRecord:
    """One captured or replayed CAN frame."""

    arbitration_id: int
    data: bytes
    timestamp: float | None = None
    received_monotonic: float | None = None
    is_extended_id: bool = False
    is_remote_frame: bool = False
    is_error_frame: bool = False
    dlc: int | None = None
    recording_started: float | None = None
    recording_elapsed: float | None = None
    is_tx: bool = False


@dataclass(frozen=True, slots=True)
class SnapshotRecord:
    """One decoded telemetry snapshot row (from replay, demo, or protocol poll)."""

    timestamp: float
    values: Mapping[str, Any]
    received_monotonic: float | None = None
    logparam_values: Mapping[str, Any] | None = None
    decoded: bool = False


def marker_key(time_s: float, label: str) -> str:
    """Deterministic key identifying an MLG or sidecar marker for renames."""
    return f"{round(float(time_s), 3):.3f}:{label}"


@dataclass(frozen=True, slots=True)
class EventRecord:
    """One timestamped event or manual marker on a recording timeline."""

    time: float
    kind: str
    label: str
    source: str = "auto"
    original_label: str | None = None

    @property
    def is_manual(self) -> bool:
        return self.kind == "Manual"

    @property
    def rename_key(self) -> str:
        base = self.original_label if self.original_label is not None else self.label
        return marker_key(self.time, base)


@dataclass(frozen=True)
class VirtualParam:
    """User-defined or built-in virtual telemetry channel (fx)."""

    id: str
    name: str
    formula: str
    alias: str = ""
    unit: str = ""
    digits: int = 2
    description: str = ""

    @property
    def effective_alias(self) -> str:
        return sanitize_alias(self.alias or self.name)

    @property
    def key(self) -> str:
        return f"fx:{self.effective_alias}"

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "name": self.name,
            "alias": self.effective_alias,
            "formula": self.formula,
            "unit": self.unit,
            "digits": self.digits,
            "description": self.description,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> VirtualParam:
        if not isinstance(data, Mapping):
            raise ValueError("virtual parameter must be an object")
        raw_id = data.get("id")
        raw_name = data.get("name")
        raw_formula = data.get("formula")
        raw_alias = data.get("alias", "")
        raw_unit = data.get("unit", "")
        raw_digits = data.get("digits", 2)
        raw_desc = data.get("description", "")
        if not isinstance(raw_name, str) or not raw_name.strip() or len(raw_name.strip()) > 64:
            raise ValueError("virtual parameter name must be 1..64 characters")
        name = raw_name.strip()
        if raw_id is None:
            param_id = f"vp-{sanitize_alias(name)}"
        elif isinstance(raw_id, str) and _ID_RE.fullmatch(raw_id):
            param_id = raw_id
        else:
            raise ValueError(f"invalid virtual parameter id {raw_id!r}")
        if not isinstance(raw_formula, str) or len(raw_formula) > MAX_FORMULA_LENGTH:
            raise ValueError("virtual parameter formula must be a string <= 500 chars")
        if not isinstance(raw_alias, str) or len(raw_alias) > 32:
            raise ValueError("virtual parameter alias must be <= 32 characters")
        if not isinstance(raw_unit, str) or len(raw_unit) > 16:
            raise ValueError("virtual parameter unit must be <= 16 characters")
        if type(raw_digits) is not int or not 0 <= raw_digits <= 6:
            raise ValueError("virtual parameter digits must be an integer in 0..6")
        if not isinstance(raw_desc, str) or len(raw_desc) > 256:
            raise ValueError("virtual parameter description must be <= 256 characters")
        alias = sanitize_alias(raw_alias.strip() or name)
        return cls(
            id=param_id,
            name=name,
            formula=raw_formula,
            alias=alias,
            unit=raw_unit.strip(),
            digits=raw_digits,
            description=raw_desc.strip(),
        )


__all__ = [
    "DEFAULT_BITRATE",
    "MAX_VIRTUAL_PARAMS",
    "EventRecord",
    "FrameRecord",
    "SnapshotRecord",
    "VirtualParam",
    "marker_key",
]
