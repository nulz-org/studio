"""Toolkit-free data types and fail-closed policy contracts for ECU flashing."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Literal

from nulz.rom.defs import RomSupersession

if TYPE_CHECKING:
    from pathlib import Path

    from nulz.rom.checksums import ChecksumReport

FlashOperation = Literal["read", "verify", "compare", "write", "recovery"]
FlashState = Literal[
    "idle",
    "preflight",
    "reading",
    "backup",
    "erasing",
    "writing",
    "verifying",
    "recovering",
    "complete",
    "aborted",
    "error",
]
FlashWriteMode = Literal["block", "full"]

_ACTIVE_STATES: frozenset[str] = frozenset(
    {"preflight", "reading", "backup", "erasing", "writing", "verifying", "recovering"}
)
_POINT_OF_NO_RETURN_STATES: frozenset[str] = frozenset({"erasing", "writing", "recovering"})
_TOKEN_ID_RE = re.compile(r"[^A-Za-z0-9_-]+")


class FlashSafetyError(RuntimeError):
    """Raised when a fail-closed flashing safety gate rejects an operation."""


class FlashAbortedError(RuntimeError):
    """Raised when the operator cancels an in-flight flashing operation."""


@dataclass(frozen=True)
class FlashCapabilities:
    """Declared capabilities and safety metadata of a ``FlashProvider``."""

    supports_read: bool = True
    supports_verify: bool = True
    supports_write: bool = False
    supports_block_write: bool = False
    supports_recovery: bool = False
    write_hardware_qualified: bool = False
    read_only_default: bool = True
    supported_transports: tuple[str, ...] = ()
    expected_rom_sizes: tuple[int, ...] = ()
    block_size: int = 0x10000
    erase_blocks: tuple[tuple[int, int], ...] = ()
    protected_prefix_bytes: int = 0
    self_verifying_write: bool = False
    supports_eeprom: bool = False
    eeprom_size: int = 0
    eeprom_description: str = ""
    supports_reboot: bool = False
    cal_region_range: tuple[int, int] | None = None
    ecu_part_prefixes: tuple[str, ...] = ()
    protected_region_label: str = ""
    notes: str = ""


@dataclass(frozen=True)
class FlashEcuIdentity:
    """Identity and runtime telemetry probed from an ECU before flashing."""

    ecu_id: str = ""
    rom_id: str = ""
    mcu: str = ""
    rom_size: int = 0
    protocol: str = ""
    battery_voltage: float | None = None
    in_bootloader: bool = False
    extra: dict[str, str] = field(default_factory=dict)

    @property
    def display_id(self) -> str:
        return self.rom_id or self.ecu_id or "ECU"


@dataclass(frozen=True)
class FlashDiffRegion:
    """One contiguous differing byte run between ECU memory and target image."""

    offset: int
    length: int
    block_index: int


@dataclass(frozen=True)
class FlashCompareReport:
    """Byte-level and erase-block comparison between ECU contents and a ROM image."""

    ecu_sha256: str
    image_sha256: str
    ecu_size: int
    image_size: int
    identical: bool
    differing_bytes: int
    diff_regions: tuple[FlashDiffRegion, ...] = ()
    differing_blocks: tuple[int, ...] = ()
    block_size: int = 0x10000
    diff_regions_truncated: bool = False


@dataclass(frozen=True)
class FlashPreflightCheck:
    """Outcome of one mandatory or advisory flashing preflight check."""

    code: str
    passed: bool
    blocking: bool
    detail: str


@dataclass(frozen=True)
class FlashPreflightReport:
    """Aggregated fail-closed preflight report evaluated prior to any erase/write."""

    passed: bool
    operation: FlashOperation
    checks: tuple[FlashPreflightCheck, ...]
    ecu_identity: FlashEcuIdentity | None = None
    checksum_report: ChecksumReport | None = None
    battery_voltage: float | None = None
    image_size: int = 0
    image_sha256: str = ""
    image_rom_id: str = ""
    expected_token: str = ""
    supersession: RomSupersession | None = None
    rom_id_mismatch: bool = False

    @property
    def blocking_failures(self) -> tuple[FlashPreflightCheck, ...]:
        return tuple(c for c in self.checks if c.blocking and not c.passed)

    @property
    def warnings(self) -> tuple[FlashPreflightCheck, ...]:
        return tuple(c for c in self.checks if (not c.blocking) and (not c.passed))


@dataclass(frozen=True)
class FlashProgress:
    """Progress snapshot emitted by ``FlashStateMachine`` during an operation."""

    state: FlashState
    bytes_done: int = 0
    bytes_total: int = 0
    block_index: int | None = None
    block_total: int | None = None
    message: str = ""
    battery_voltage: float | None = None
    ecu_identity: FlashEcuIdentity | None = None

    @property
    def fraction(self) -> float:
        if self.bytes_total <= 0:
            return 0.0
        return max(0.0, min(1.0, float(self.bytes_done) / float(self.bytes_total)))


@dataclass(frozen=True)
class FlashPolicy:
    """Fail-closed flashing policy enforced by ``FlashStateMachine``.

    Defaults are strictly safe: read-only, dry-run simulation, mandatory checksum
    verification, ROM size & ID match (cross-flashing blocked unless
    ``allow_rom_id_mismatch=True``), battery voltage bounds, automatic atomic
    readback backup, and post-write verification.
    """

    read_only: bool = True
    dry_run: bool = True
    allow_unqualified_write: bool = False
    allow_rom_id_mismatch: bool = False
    expected_ecu_rom_id: str = ""
    require_checksum: bool = True
    require_rom_id_match: bool = True
    require_size_match: bool = True
    require_readback_backup: bool = True
    verify_after_write: bool = True
    require_confirmation_token: bool = True
    min_battery_voltage: float = 11.8
    max_battery_voltage: float = 15.5
    backup_dir: Path | None = None


@dataclass(frozen=True)
class FlashSessionOutcome:
    """Structured result returned by every ``FlashStateMachine`` operation."""

    ok: bool
    operation: FlashOperation
    state: FlashState
    dry_run: bool = False
    bytes_transferred: int = 0
    sha256: str = ""
    rom_bytes: bytes | None = None
    backup_path: Path | None = None
    compare_report: FlashCompareReport | None = None
    preflight: FlashPreflightReport | None = None
    ecu_identity: FlashEcuIdentity | None = None
    blocks_written: tuple[int, ...] = ()
    ecu_corrupted_possible: bool = False
    detail: str = ""
    error: str = ""


def _extract_supersession_pair(pair_obj: object) -> tuple[str, str]:
    if isinstance(pair_obj, RomSupersession):
        return pair_obj.source, pair_obj.target
    if isinstance(pair_obj, tuple) and len(pair_obj) == 2:
        if not isinstance(pair_obj[0], str) or not isinstance(pair_obj[1], str):
            raise ValueError(f"supersession_pair tuple elements must be strings, got {pair_obj!r}")
        return pair_obj[0], pair_obj[1]
    if isinstance(pair_obj, str) and "->" in pair_obj:
        src, dst = pair_obj.split("->", 1)
        return src, dst
    raise ValueError(
        f"invalid supersession_pair {pair_obj!r}; expected RomSupersession, "
        "(source, target) tuple, or 'SOURCE->TARGET' string"
    )


def expected_confirmation_token(
    ecu_id: str,
    image_sha256: str,
    *,
    operation: FlashOperation = "write",
    supersession_pair: tuple[str, str] | str | RomSupersession | None = None,
) -> str:
    """Build the explicit operator confirmation token for a write or recovery."""
    prefix = "RECOVER" if operation == "recovery" else "FLASH"
    sha8 = (image_sha256 or "").strip().upper()[:8] or "00000000"
    if supersession_pair is not None:
        raw_src, raw_dst = _extract_supersession_pair(supersession_pair)
        src_clean = _TOKEN_ID_RE.sub("", raw_src.strip().upper())[:16]
        dst_clean = _TOKEN_ID_RE.sub("", raw_dst.strip().upper())[:16]
        if not src_clean or not dst_clean:
            raise ValueError(
                f"supersession_pair {supersession_pair!r} must contain non-empty "
                "source and target tokens"
            )
        return f"{prefix}-{src_clean}->{dst_clean}-{sha8}"
    cleaned = _TOKEN_ID_RE.sub("", (ecu_id or "").strip().upper())[:16] or "ECU"
    return f"{prefix}-{cleaned}-{sha8}"


def is_active_flash_state(state: FlashState) -> bool:
    """Return True when ``state`` represents an in-flight flashing operation."""
    return state in _ACTIVE_STATES


def is_point_of_no_return_state(state: FlashState) -> bool:
    """Return True when flash erase/write is underway and aborting risks corrupting the ECU."""
    return state in _POINT_OF_NO_RETURN_STATES


__all__ = [
    "FlashAbortedError",
    "FlashCapabilities",
    "FlashCompareReport",
    "FlashDiffRegion",
    "FlashEcuIdentity",
    "FlashOperation",
    "FlashPolicy",
    "FlashPreflightCheck",
    "FlashPreflightReport",
    "FlashProgress",
    "FlashSafetyError",
    "FlashSessionOutcome",
    "FlashState",
    "FlashWriteMode",
    "expected_confirmation_token",
    "is_active_flash_state",
    "is_point_of_no_return_state",
]
