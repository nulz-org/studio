"""Toolkit-free ECU flashing subsystem (Phase 4C): contracts, fail-closed state machine, and simulator."""

from tools.can_dashboard.flashing.engine import (
    FlashStateMachine,
    compare_rom_images,
    provider_capabilities,
    write_atomic_backup,
)
from tools.can_dashboard.flashing.simulator import SimulatedFlashProvider
from tools.can_dashboard.flashing.types import (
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
    "expected_confirmation_token",
    "is_active_flash_state",
    "is_point_of_no_return_state",
    "provider_capabilities",
    "write_atomic_backup",
]
