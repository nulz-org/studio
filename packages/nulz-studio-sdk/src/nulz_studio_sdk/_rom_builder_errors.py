"""Internal constants, validators, and error hierarchy for ``nulz_studio_sdk.rom_builder``."""

from __future__ import annotations

import math
import re
from collections.abc import Mapping, Sequence
from types import MappingProxyType
from typing import Any, ClassVar, Literal

RomBuilderCalibrationMode = Literal["clean_defaults", "discard_source", "preserve"]
VALID_ROM_BUILDER_CALIBRATION_MODES: frozenset[str] = frozenset(
    {"clean_defaults", "discard_source", "preserve"}
)

RomBuilderActionKind = Literal[
    "build",
    "rebuild",
    "rollback_to_stock",
    "superseded_upgrade",
    "noop",
]
VALID_ROM_BUILDER_ACTION_KINDS: frozenset[str] = frozenset(
    {"build", "rebuild", "rollback_to_stock", "superseded_upgrade", "noop"}
)

RomBuilderFeatureOptionKind = Literal["bool", "int", "float", "choice", "string"]
VALID_ROM_BUILDER_FEATURE_OPTION_KINDS: frozenset[str] = frozenset(
    {"bool", "int", "float", "choice", "string"}
)

RomBuilderIntDisplayFormat = Literal["decimal", "hex"]
VALID_ROM_BUILDER_INT_DISPLAY_FORMATS: frozenset[str] = frozenset({"decimal", "hex"})

RomBuilderDiagnosticSeverity = Literal["info", "warning", "error"]
VALID_ROM_BUILDER_DIAGNOSTIC_SEVERITIES: frozenset[str] = frozenset({"info", "warning", "error"})

MemorySpaceKind = Literal["flash", "ram"]
VALID_MEMORY_SPACE_KINDS: frozenset[str] = frozenset({"flash", "ram"})

RomBuilderErrorCode = Literal[
    "unsupported_image",
    "invalid_feature_selection",
    "budget_exceeded",
    "mailbox_unavailable",
    "rollback_failed",
    "superseded_confirmation_required",
    "invalid_target_base_image",
    "source_mismatch",
    "checksum_failed",
    "cancelled",
    "internal_error",
]
VALID_ROM_BUILDER_ERROR_CODES: frozenset[str] = frozenset(
    {
        "unsupported_image",
        "invalid_feature_selection",
        "budget_exceeded",
        "mailbox_unavailable",
        "rollback_failed",
        "superseded_confirmation_required",
        "invalid_target_base_image",
        "source_mismatch",
        "checksum_failed",
        "cancelled",
        "internal_error",
    }
)

_EMPTY_MAPPING: Mapping[str, Any] = MappingProxyType({})
_SHA256_HEX_RE = re.compile(r"^[0-9a-f]{64}$")


def _require_non_empty_str(value: object, field_name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{field_name} must be a non-empty string")
    return value.strip()


def _validate_str(value: object, field_name: str) -> str:
    if not isinstance(value, str):
        raise ValueError(f"{field_name} must be a string, got {value!r}")
    return value.strip()


def _validate_optional_str(value: object, field_name: str) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError(f"{field_name} must be a string or None, got {value!r}")
    cleaned = value.strip()
    return cleaned or None


def _validate_bool(value: object, field_name: str) -> bool:
    if not isinstance(value, bool):
        raise ValueError(f"{field_name} must be a bool, got {value!r}")
    return value


def _validate_non_negative_int(value: object, field_name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"{field_name} must be an integer, got {value!r}")
    if value < 0:
        raise ValueError(f"{field_name} must be non-negative, got {value!r}")
    return value


def _validate_finite_number(value: object, field_name: str) -> int | float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{field_name} must be a number, got {value!r}")
    if not math.isfinite(float(value)):
        raise ValueError(f"{field_name} must be finite, got {value!r}")
    return value


def _validate_sha256_optional(value: object, field_name: str) -> str:
    if not isinstance(value, str):
        raise ValueError(f"{field_name} must be a string, got {value!r}")
    cleaned = value.strip().lower()
    if not cleaned:
        return ""
    if _SHA256_HEX_RE.fullmatch(cleaned) is None:
        raise ValueError(f"{field_name} must be a 64-character hex SHA-256 digest, got {value!r}")
    return cleaned


def _validate_unique_str_tuple(raw: object, field_name: str) -> tuple[str, ...]:
    if isinstance(raw, (str, bytes)) or not isinstance(raw, Sequence):
        raise TypeError(f"{field_name} must be a sequence of strings, got {type(raw).__name__}")
    out: list[str] = []
    seen: set[str] = set()
    for idx, item in enumerate(raw):
        cleaned = _require_non_empty_str(item, f"{field_name}[{idx}]")
        if cleaned not in seen:
            seen.add(cleaned)
            out.append(cleaned)
    return tuple(out)


def _freeze_value(value: Any) -> Any:  # noqa: ANN401
    if isinstance(value, Mapping):
        return MappingProxyType({str(k): _freeze_value(v) for k, v in value.items()})
    if isinstance(value, (list, tuple)):
        return tuple(_freeze_value(item) for item in value)
    if isinstance(value, (set, frozenset)):
        return frozenset(_freeze_value(item) for item in value)
    if isinstance(value, bytearray):
        return bytes(value)
    return value


def _freeze_mapping(raw: object, field_name: str) -> Mapping[str, Any]:
    if raw is None:
        return _EMPTY_MAPPING
    if not isinstance(raw, Mapping):
        raise TypeError(f"{field_name} must be a mapping, got {type(raw).__name__}")
    if not raw:
        return _EMPTY_MAPPING
    frozen: dict[str, Any] = {}
    for key, val in raw.items():
        if not isinstance(key, str) or not key.strip():
            raise ValueError(f"{field_name} keys must be non-empty strings, got {key!r}")
        frozen[key.strip()] = _freeze_value(val)
    return MappingProxyType(frozen)


class RomBuilderError(RuntimeError):
    """Structured error raised when ROM inspection, planning, or building fails."""

    default_code: ClassVar[RomBuilderErrorCode] = "internal_error"

    def __init__(
        self,
        message: str,
        *,
        code: RomBuilderErrorCode | None = None,
        details: Mapping[str, Any] | None = None,
    ) -> None:
        resolved_code: RomBuilderErrorCode = self.default_code if code is None else code
        if not isinstance(resolved_code, str) or resolved_code not in VALID_ROM_BUILDER_ERROR_CODES:
            raise ValueError(
                f"invalid RomBuilderError code {resolved_code!r}; "
                f"expected one of {sorted(VALID_ROM_BUILDER_ERROR_CODES)}"
            )
        if type(self) is not RomBuilderError and code is not None and code != self.default_code:
            raise ValueError(
                f"{type(self).__name__} requires code {self.default_code!r}, got {code!r}"
            )
        cleaned_message = _require_non_empty_str(message, "RomBuilderError.message")
        frozen_details = _freeze_mapping(details, "RomBuilderError.details")
        super().__init__(cleaned_message)
        self.code: RomBuilderErrorCode = resolved_code
        self.details: Mapping[str, Any] = frozen_details


class RomBuilderUnsupportedImageError(RomBuilderError):
    """Raised when an input ROM image or layout is not supported by the builder."""

    default_code: ClassVar[RomBuilderErrorCode] = "unsupported_image"


class RomBuilderFeatureSelectionError(RomBuilderError):
    """Raised when requested features or options are unknown, unavailable, or conflicting."""

    default_code: ClassVar[RomBuilderErrorCode] = "invalid_feature_selection"


class RomBuilderBudgetError(RomBuilderError):
    """Raised when the selected feature set exceeds Flash/RAM capacity or fragments memory."""

    default_code: ClassVar[RomBuilderErrorCode] = "budget_exceeded"


class RomBuilderMailboxError(RomBuilderError):
    """Raised when required hardware communication mailboxes cannot be allocated."""

    default_code: ClassVar[RomBuilderErrorCode] = "mailbox_unavailable"


class RomBuilderRollbackError(RomBuilderError):
    """Raised when fail-closed in-memory rollback of a patched ROM image cannot be verified."""

    default_code: ClassVar[RomBuilderErrorCode] = "rollback_failed"


class RomBuilderSupersededConfirmationError(RomBuilderError):
    """Raised when a superseded ROM upgrade is requested without explicit confirmation."""

    default_code: ClassVar[RomBuilderErrorCode] = "superseded_confirmation_required"


class RomBuilderTargetBaseImageError(RomBuilderError):
    """Raised when a required target base stock image is missing or fails verification."""

    default_code: ClassVar[RomBuilderErrorCode] = "invalid_target_base_image"


class RomBuilderSourceMismatchError(RomBuilderError):
    """Raised when the input ROM image SHA-256 does not match ``expected_source_sha256``."""

    default_code: ClassVar[RomBuilderErrorCode] = "source_mismatch"


class RomBuilderChecksumError(RomBuilderError):
    """Raised when post-build checksum recalculation or verification fails."""

    default_code: ClassVar[RomBuilderErrorCode] = "checksum_failed"


class RomBuilderCancelledError(RomBuilderError):
    """Raised when a ROM build is cooperatively cancelled via ``is_cancelled()``."""

    default_code: ClassVar[RomBuilderErrorCode] = "cancelled"

    def __init__(
        self,
        message: str = "ROM build cancelled",
        *,
        code: RomBuilderErrorCode | None = None,
        details: Mapping[str, Any] | None = None,
    ) -> None:
        super().__init__(message, code=code, details=details)


__all__ = [
    "VALID_MEMORY_SPACE_KINDS",
    "VALID_ROM_BUILDER_ACTION_KINDS",
    "VALID_ROM_BUILDER_CALIBRATION_MODES",
    "VALID_ROM_BUILDER_DIAGNOSTIC_SEVERITIES",
    "VALID_ROM_BUILDER_ERROR_CODES",
    "VALID_ROM_BUILDER_FEATURE_OPTION_KINDS",
    "VALID_ROM_BUILDER_INT_DISPLAY_FORMATS",
    "MemorySpaceKind",
    "RomBuilderActionKind",
    "RomBuilderBudgetError",
    "RomBuilderCalibrationMode",
    "RomBuilderCancelledError",
    "RomBuilderChecksumError",
    "RomBuilderDiagnosticSeverity",
    "RomBuilderError",
    "RomBuilderErrorCode",
    "RomBuilderFeatureOptionKind",
    "RomBuilderFeatureSelectionError",
    "RomBuilderIntDisplayFormat",
    "RomBuilderMailboxError",
    "RomBuilderRollbackError",
    "RomBuilderSourceMismatchError",
    "RomBuilderSupersededConfirmationError",
    "RomBuilderTargetBaseImageError",
    "RomBuilderUnsupportedImageError",
]
