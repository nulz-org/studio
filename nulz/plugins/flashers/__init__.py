"""Built-in ECU flasher plugins (Hitachi Native CAN, nisprog/npkern, and generic J2534/UDS)."""

from tools.can_dashboard.plugins.flashers.hitachi_can import (
    HITACHI_CAN_PLUGIN_ID,
    HITACHI_CAN_PROVIDER_ID,
    HitachiCanFlashPlugin,
    HitachiCanFlashProvider,
    HitachiCanPluginConfig,
)
from tools.can_dashboard.plugins.flashers.sh705x_geometry import (
    SH7058_ERASE_BLOCKS,
    SH7058_ROM_SIZE,
    SH7059_ERASE_BLOCKS,
    SH7059_ROM_SIZE,
    SH705X_BLOCK_SIZE,
)
from tools.can_dashboard.plugins.flashers.nisprog import (
    NISPROG_PLUGIN_ID,
    NISPROG_PROVIDER_ID,
    NisprogConfig,
    NisprogFlashPlugin,
    NisprogFlashProvider,
    boot_crc16_reflected,
    npkern_cks_add8,
    npkern_crc16_baad,
)
from tools.can_dashboard.plugins.flashers.uds_flash import (
    UDS_FLASH_PLUGIN_ID,
    UDS_FLASH_PROVIDER_ID,
    UdsFlashConfig,
    UdsFlashPlugin,
    UdsFlashProvider,
)

__all__ = [
    "HITACHI_CAN_PLUGIN_ID",
    "HITACHI_CAN_PROVIDER_ID",
    "HitachiCanFlashPlugin",
    "HitachiCanFlashProvider",
    "HitachiCanPluginConfig",
    "NISPROG_PLUGIN_ID",
    "NISPROG_PROVIDER_ID",
    "NisprogConfig",
    "NisprogFlashPlugin",
    "NisprogFlashProvider",
    "SH7058_ERASE_BLOCKS",
    "SH7058_ROM_SIZE",
    "SH7059_ERASE_BLOCKS",
    "SH7059_ROM_SIZE",
    "SH705X_BLOCK_SIZE",
    "UDS_FLASH_PLUGIN_ID",
    "UDS_FLASH_PROVIDER_ID",
    "UdsFlashConfig",
    "UdsFlashPlugin",
    "UdsFlashProvider",
    "boot_crc16_reflected",
    "npkern_cks_add8",
    "npkern_crc16_baad",
]
