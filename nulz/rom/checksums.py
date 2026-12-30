"""Pluggable ROM checksum verification and recalculation.

Facade re-exporting core checksum helpers, protocol, registry, and Subaru
checksum providers.
"""

from __future__ import annotations

from nulz_studio_sdk.rom import (
    ChecksumDomainStatus,
    ChecksumError,
    ChecksumProvider,
    ChecksumRegistry,
    ChecksumReport,
    default_checksum_registry,
    recalculate_rom_definition_checksums,
    resolve_checksum_provider,
    verify_rom_definition_checksums,
)

from nulz.rom.checksum_core import (
    DEFAULT_LOW_ROM_PROTECTED_END,
    _calc_runtime32,
    _calc_sum16,
    _is_unrewritable_vector_sum16,
    _normalize_xml_end,
    _order_and_validate_domains,
    _parse_opt_hex_int,
    _read_u,
    _validate_image,
    _words,
    _write_u,
    _xml_extra_map,
    recalculate_checksums,
    verify_checksums,
)
from nulz.rom.checksum_subaru import (
    SUBARU_16BIT_MAGIC,
    SUBARU_32BIT_ENTRY_BYTES,
    SUBARU_32BIT_FILE_SIZES,
    SUBARU_32BIT_MAGIC,
    SUBARU_32BIT_TYPES,
    Subaru16BitChecksumProvider,
    Subaru32BitDensoChecksumProvider,
    subaru32_descriptor_offsets,
)

__all__ = [
    "DEFAULT_LOW_ROM_PROTECTED_END",
    "SUBARU_16BIT_MAGIC",
    "SUBARU_32BIT_ENTRY_BYTES",
    "SUBARU_32BIT_FILE_SIZES",
    "SUBARU_32BIT_MAGIC",
    "SUBARU_32BIT_TYPES",
    "ChecksumDomainStatus",
    "ChecksumError",
    "ChecksumProvider",
    "ChecksumRegistry",
    "ChecksumReport",
    "Subaru16BitChecksumProvider",
    "Subaru32BitDensoChecksumProvider",
    "_calc_runtime32",
    "_calc_sum16",
    "_is_unrewritable_vector_sum16",
    "_normalize_xml_end",
    "_order_and_validate_domains",
    "_parse_opt_hex_int",
    "_read_u",
    "_validate_image",
    "_words",
    "_write_u",
    "_xml_extra_map",
    "default_checksum_registry",
    "recalculate_checksums",
    "recalculate_rom_definition_checksums",
    "resolve_checksum_provider",
    "subaru32_descriptor_offsets",
    "verify_checksums",
    "verify_rom_definition_checksums",
]
