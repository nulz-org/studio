"""Built-in ECU flasher plugins (Hitachi SH705x nisprog/npkern and generic J2534/UDS)."""

from tools.can_dashboard.plugins.flashers.nisprog import (
    NISPROG_PLUGIN_ID,
    NISPROG_PROVIDER_ID,
    NisprogConfig,
    NisprogFlashPlugin,
    NisprogFlashProvider,
    SH7058_ROM_SIZE,
    SH7059_ROM_SIZE,
    SH705X_BLOCK_SIZE,
    crc16_ccitt,
    nissan_security_key_27,
)
from tools.can_dashboard.plugins.flashers.uds_flash import (
    UDS_FLASH_PLUGIN_ID,
    UDS_FLASH_PROVIDER_ID,
    UdsFlashConfig,
    UdsFlashPlugin,
    UdsFlashProvider,
)

__all__ = [
    "NISPROG_PLUGIN_ID",
    "NISPROG_PROVIDER_ID",
    "NisprogConfig",
    "NisprogFlashPlugin",
    "NisprogFlashProvider",
    "SH7058_ROM_SIZE",
    "SH7059_ROM_SIZE",
    "SH705X_BLOCK_SIZE",
    "UDS_FLASH_PLUGIN_ID",
    "UDS_FLASH_PROVIDER_ID",
    "UdsFlashConfig",
    "UdsFlashPlugin",
    "UdsFlashProvider",
    "crc16_ccitt",
    "nissan_security_key_27",
]
