"""Pluggable ROM checksum verification and recalculation.

Facade re-exporting core checksum helpers, protocol, registry, and Subaru
checksum providers.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from nulz.rom.checksum_core import (
    ChecksumDomainStatus,
    ChecksumError,
    ChecksumProvider,
    ChecksumRegistry,
    ChecksumReport,
    _calc_runtime32,
    _calc_sum16,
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
    SUBARU_32BIT_MAGIC,
    Subaru16BitChecksumProvider,
    Subaru32BitDensoChecksumProvider,
)

if TYPE_CHECKING:
    from nulz.rom.models import RomDefinition

_DEFAULT_CHECKSUM_REGISTRY = ChecksumRegistry()


def default_checksum_registry() -> ChecksumRegistry:
    """Return the singleton checksum registry (empty by default; populated by plugins)."""
    return _DEFAULT_CHECKSUM_REGISTRY


def resolve_checksum_provider(
    definition: RomDefinition,
    *,
    registry: ChecksumRegistry | None = None,
) -> ChecksumProvider | None:
    """Return the first registered ``ChecksumProvider`` handling ``definition``, or ``None``."""
    reg = registry if registry is not None else default_checksum_registry()
    return reg.resolve(definition)


def verify_rom_definition_checksums(
    image: bytes | bytearray,
    definition: RomDefinition,
    *,
    registry: ChecksumRegistry | None = None,
) -> ChecksumReport | None:
    """Verify checksums using the matching pluggable provider, or ``None`` if unregistered."""
    provider = resolve_checksum_provider(definition, registry=registry)
    if provider is None:
        return None
    return provider.verify(image, definition)


def recalculate_rom_definition_checksums(
    image: bytes | bytearray,
    definition: RomDefinition,
    *,
    registry: ChecksumRegistry | None = None,
) -> bytes:
    """Recalculate checksums using the matching provider, or return ``bytes(image)`` unmodified."""
    provider = resolve_checksum_provider(definition, registry=registry)
    if provider is None:
        return bytes(image)
    return provider.recalculate(image, definition)


__all__ = [
    "SUBARU_16BIT_MAGIC",
    "SUBARU_32BIT_MAGIC",
    "ChecksumDomainStatus",
    "ChecksumError",
    "ChecksumProvider",
    "ChecksumRegistry",
    "ChecksumReport",
    "Subaru16BitChecksumProvider",
    "Subaru32BitDensoChecksumProvider",
    "_calc_runtime32",
    "_calc_sum16",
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
    "verify_checksums",
    "verify_rom_definition_checksums",
]
