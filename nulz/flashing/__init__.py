"""Toolkit-free ECU flashing subsystem: contracts, fail-closed state machine, utilities, and simulator."""

from nulz.flashing.engine import (
    FlashStateMachine,
    compare_rom_images,
    provider_capabilities,
    write_atomic_backup,
)
from nulz.flashing.simulator import SimulatedFlashProvider
from nulz.flashing.types import (
    FlashAbortedError,
    FlashCapabilities,
    FlashCompareReport,
    FlashDiffRegion,
    FlashEcuIdentity,
    FlashOperation,
    FlashPolicy,
    FlashPreflightCheck,
    FlashPreflightReport,
    FlashProgress,
    FlashSafetyError,
    FlashSessionOutcome,
    FlashState,
    FlashWriteMode,
    expected_confirmation_token,
    is_active_flash_state,
    is_point_of_no_return_state,
)
from nulz.flashing.utils import (
    crc16_ccitt_reflected,
    save_atomic_backup,
)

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
    "FlashStateMachine",
    "FlashWriteMode",
    "SimulatedFlashProvider",
    "compare_rom_images",
    "crc16_ccitt_reflected",
    "expected_confirmation_token",
    "is_active_flash_state",
    "is_point_of_no_return_state",
    "provider_capabilities",
    "save_atomic_backup",
    "write_atomic_backup",
]
