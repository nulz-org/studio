"""Toolkit-free ROM checksum, format registry, transaction, and session/table protocols."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol, runtime_checkable

from nulz_studio_sdk.rom_builder import (
    VALID_MEMORY_SPACE_KINDS,
    VALID_ROM_BUILDER_ACTION_KINDS,
    VALID_ROM_BUILDER_CALIBRATION_MODES,
    VALID_ROM_BUILDER_DIAGNOSTIC_SEVERITIES,
    VALID_ROM_BUILDER_ERROR_CODES,
    VALID_ROM_BUILDER_FEATURE_OPTION_KINDS,
    VALID_ROM_BUILDER_INT_DISPLAY_FORMATS,
    ExcludedAddressRange,
    MemoryAllocationSpan,
    MemorySpaceKind,
    MemoryWindowSpec,
    ResourceBudgetSummary,
    RomBuilderActionKind,
    RomBuilderBudgetError,
    RomBuilderCalibrationMode,
    RomBuilderCancelCheck,
    RomBuilderCancelledError,
    RomBuilderCapabilities,
    RomBuilderChecksumError,
    RomBuilderDiagnostic,
    RomBuilderDiagnosticSeverity,
    RomBuilderError,
    RomBuilderErrorCode,
    RomBuilderFeatureFitHint,
    RomBuilderFeatureOptionChoice,
    RomBuilderFeatureOptionKind,
    RomBuilderFeatureOptionSpec,
    RomBuilderFeatureSelectionError,
    RomBuilderFeatureSpec,
    RomBuilderInspection,
    RomBuilderIntDisplayFormat,
    RomBuilderMailboxError,
    RomBuilderPlan,
    RomBuilderProgress,
    RomBuilderProgressCallback,
    RomBuilderProvider,
    RomBuilderRegistry,
    RomBuilderRequest,
    RomBuilderResult,
    RomBuilderRollbackError,
    RomBuilderSourceMismatchError,
    RomBuilderSupersededConfirmationError,
    RomBuilderTargetBaseImageError,
    RomBuilderUnsupportedImageError,
    RomFactoryConfigFlag,
    RomVehicleMetadata,
)
from nulz_studio_sdk.rom_overlays import (
    VALID_ROM_MATCH_KINDS,
    OverlayTableSpec,
    RomDefinitionOverlay,
    RomDefinitionOverlayProvider,
    RomDefinitionOverlayRegistry,
    RomFeatureInfo,
    RomImageResolution,
    RomImageResolver,
    RomImageResolverRegistry,
    RomLiveTuningMeta,
    RomMatchKind,
)
from nulz_studio_sdk.rom_supersession import (
    LiveTuningRomMeta,
    LiveTuningTableMeta,
    PluginRomDefSource,
    RomSupersession,
    find_supersession,
    merge_supersessions,
    rom_ids_compatible,
)


@dataclass(frozen=True)
class ByteChange:
    """One contiguous byte-range change recorded in a transaction."""

    offset: int
    before: bytes
    after: bytes


@dataclass(frozen=True)
class Transaction:
    """One atomic user edit affecting one or more byte ranges."""

    label: str
    table_id: str | None
    changes: tuple[ByteChange, ...]


TransactionListener = Callable[[Transaction, str], None]


@runtime_checkable
class AxisDefProtocol(Protocol):
    """Structural contract for one ROM table axis descriptor."""

    @property
    def kind(self) -> str: ...

    @property
    def name(self) -> str: ...

    @property
    def address(self) -> int | None: ...

    @property
    def storage_type(self) -> str | None: ...

    @property
    def endian(self) -> str: ...

    @property
    def length(self) -> int: ...

    @property
    def mirrors(self) -> tuple[int, ...]: ...

    @property
    def live_tuning(self) -> LiveTuningTableMeta | None: ...

    @property
    def element_width(self) -> int: ...

    @property
    def byte_length(self) -> int: ...

    @property
    def all_addresses(self) -> tuple[int, ...]: ...


@runtime_checkable
class TableDefProtocol(Protocol):
    """Structural contract for one ROM calibration table descriptor."""

    @property
    def id(self) -> str: ...

    @property
    def type(self) -> str: ...

    @property
    def name(self) -> str: ...

    @property
    def category(self) -> str: ...

    @property
    def address(self) -> int: ...

    @property
    def storage_type(self) -> str: ...

    @property
    def endian(self) -> str: ...

    @property
    def size_x(self) -> int: ...

    @property
    def size_y(self) -> int: ...

    @property
    def bit_mask(self) -> int | None: ...

    @property
    def x_axis(self) -> AxisDefProtocol | None: ...

    @property
    def y_axis(self) -> AxisDefProtocol | None: ...

    @property
    def mirrors(self) -> tuple[int, ...]: ...

    @property
    def live_tuning(self) -> LiveTuningTableMeta | None: ...

    @property
    def feature_id(self) -> str | None: ...

    @property
    def compare_base_table_id(self) -> str | None: ...

    @property
    def element_width(self) -> int: ...

    @property
    def byte_length(self) -> int: ...

    @property
    def all_addresses(self) -> tuple[int, ...]: ...

    @property
    def is_multi_segment_switch(self) -> bool: ...

    @property
    def switch_regions(self) -> tuple[tuple[int, int], ...]: ...

    @property
    def is_multi_address_bitwise(self) -> bool: ...

    @property
    def bitwise_regions(self) -> tuple[tuple[int, int], ...]: ...

    @property
    def bitwise_address_masks(self) -> tuple[tuple[int, int], ...]: ...

    @property
    def rows(self) -> int: ...

    @property
    def cols(self) -> int: ...


@runtime_checkable
class RomIdDefProtocol(Protocol):
    """Structural contract for ROM identification metadata (Plugin API 1.0+)."""

    @property
    def xmlid(self) -> str: ...

    @property
    def internal_id_address(self) -> int: ...

    @property
    def internal_id_string(self) -> str: ...

    @property
    def file_size(self) -> int: ...

    @property
    def checksum_module(self) -> str: ...


@runtime_checkable
class RomIdMetadataProtocol(RomIdDefProtocol, Protocol):
    """Extended structural contract for ROM vehicle/trim and factory-option metadata."""

    @property
    def ecu_id(self) -> str: ...

    @property
    def case_id(self) -> str: ...

    @property
    def make(self) -> str: ...

    @property
    def model(self) -> str: ...

    @property
    def submodel(self) -> str: ...

    @property
    def trim(self) -> str: ...

    @property
    def family(self) -> str: ...

    @property
    def market(self) -> str: ...

    @property
    def year(self) -> str: ...

    @property
    def engine(self) -> str: ...

    @property
    def transmission(self) -> str: ...

    @property
    def transmission_gears(self) -> str: ...

    @property
    def drivetrain(self) -> str: ...

    @property
    def cruise(self) -> str: ...

    @property
    def memmodel(self) -> str: ...

    @property
    def factory_options(self) -> Mapping[str, Any]: ...


@runtime_checkable
class RomDefinitionProtocol(Protocol):
    """Structural contract for one loaded ROM definition."""

    @property
    def rom_id(self) -> RomIdDefProtocol: ...

    @property
    def tables(self) -> tuple[TableDefProtocol, ...]: ...

    @property
    def live_tuning(self) -> LiveTuningRomMeta | None: ...

    @property
    def detected_features(self) -> tuple[RomFeatureInfo, ...]: ...

    @property
    def match_kind(self) -> str: ...

    @property
    def code_layout_id(self) -> str: ...

    @property
    def checksum_layout_id(self) -> str: ...

    def table_by_id(self, table_id: str) -> TableDefProtocol | None: ...


@runtime_checkable
class RomSessionProtocol(Protocol):
    """Structural contract for an active ROM editing session consumed by live-tuning plugins."""

    @property
    def definition(self) -> RomDefinitionProtocol: ...

    @property
    def stock_bytes(self) -> bytes: ...

    @property
    def working(self) -> bytearray: ...

    def table(self, table_id: str) -> TableDefProtocol: ...

    def checksum_offsets(self) -> frozenset[int]: ...

    def add_transaction_listener(self, listener: TransactionListener) -> None: ...

    def remove_transaction_listener(self, listener: TransactionListener) -> None: ...


AxisDef = AxisDefProtocol
TableDef = TableDefProtocol
RomIdDef = RomIdDefProtocol
RomDefinition = RomDefinitionProtocol
RomSession = RomSessionProtocol


class ChecksumError(ValueError):
    """Raised when an image or checksum layout fails verification."""


@dataclass(frozen=True)
class ChecksumDomainStatus:
    key: str
    kind: str  # "sum16" | "runtime32_sum" | "runtime32_xor"
    field: int
    stored: int
    calculated: int
    retained: bool = False

    @property
    def valid(self) -> bool:
        return self.retained or self.stored == self.calculated


@dataclass(frozen=True)
class ChecksumReport:
    layout_key: str
    domains: tuple[ChecksumDomainStatus, ...]
    provider_id: str = ""

    @property
    def valid(self) -> bool:
        return all(domain.valid for domain in self.domains)

    @property
    def mismatches(self) -> tuple[ChecksumDomainStatus, ...]:
        return tuple(domain for domain in self.domains if not domain.valid)


@runtime_checkable
class ChecksumProvider(Protocol):
    """Protocol implemented by every pluggable ECU checksum backend."""

    provider_id: str
    display_name: str
    aliases: tuple[str, ...]

    def can_handle(
        self,
        definition: Any,  # noqa: ANN401
    ) -> bool: ...

    def verify(
        self,
        image: bytes | bytearray,
        definition: Any,  # noqa: ANN401
    ) -> ChecksumReport: ...

    def recalculate(
        self,
        image: bytes | bytearray,
        definition: Any,  # noqa: ANN401
    ) -> bytes: ...


class ChecksumRegistry:
    """Ordered registry of pluggable ``ChecksumProvider`` backends."""

    def __init__(self, providers: tuple[ChecksumProvider, ...] = ()) -> None:
        self._providers: list[ChecksumProvider] = list(providers)

    def register(self, provider: ChecksumProvider, *, replace: bool = True) -> None:
        for idx, existing in enumerate(self._providers):
            if existing.provider_id == provider.provider_id:
                if not replace:
                    raise ValueError(
                        f"checksum provider {provider.provider_id!r} already registered"
                    )
                self._providers[idx] = provider
                return
        self._providers.append(provider)

    def unregister(self, provider_id: str) -> None:
        self._providers = [p for p in self._providers if p.provider_id != provider_id]

    def providers(self) -> tuple[ChecksumProvider, ...]:
        return tuple(self._providers)

    def resolve(
        self,
        definition: Any,  # noqa: ANN401
    ) -> ChecksumProvider | None:
        for provider in self._providers:
            if provider.can_handle(definition):
                return provider
        return None


_DEFAULT_CHECKSUM_REGISTRY = ChecksumRegistry()


def default_checksum_registry() -> ChecksumRegistry:
    """Return the singleton checksum registry (empty by default; populated by plugins)."""
    return _DEFAULT_CHECKSUM_REGISTRY


def resolve_checksum_provider(
    definition: Any,  # noqa: ANN401
    *,
    registry: ChecksumRegistry | None = None,
) -> ChecksumProvider | None:
    """Return the first registered ``ChecksumProvider`` handling ``definition``, or ``None``."""
    reg = registry if registry is not None else default_checksum_registry()
    return reg.resolve(definition)


def verify_rom_definition_checksums(
    image: bytes | bytearray,
    definition: Any,  # noqa: ANN401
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
    definition: Any,  # noqa: ANN401
    *,
    registry: ChecksumRegistry | None = None,
) -> bytes:
    """Recalculate checksums using the matching provider, or return ``bytes(image)`` unmodified."""
    provider = resolve_checksum_provider(definition, registry=registry)
    if provider is None:
        return bytes(image)
    return provider.recalculate(image, definition)


@runtime_checkable
class RomFormatProvider(Protocol):
    """Contract implemented by every ROM definition format loader."""

    format_id: str
    display_name: str
    extensions: tuple[str, ...]

    def can_load(self, path: Path) -> bool:
        """Return True if this provider can load ``path``."""
        ...

    def load(self, path: Path) -> Any:  # noqa: ANN401
        """Parse ``path`` into a canonical ``RomDefinitionPack``."""
        ...


class RomFormatRegistry:
    """Ordered registry of ``RomFormatProvider`` implementations."""

    def __init__(self, providers: tuple[RomFormatProvider, ...] = ()) -> None:
        self._providers: list[RomFormatProvider] = list(providers)

    def register(self, provider: RomFormatProvider, *, replace: bool = True) -> None:
        for idx, existing in enumerate(self._providers):
            if existing.format_id == provider.format_id:
                if not replace:
                    raise ValueError(
                        f"ROM format provider {provider.format_id!r} already registered"
                    )
                self._providers[idx] = provider
                return
        self._providers.append(provider)

    def unregister(self, format_id: str) -> None:
        self._providers = [p for p in self._providers if p.format_id != format_id]

    def providers(self) -> tuple[RomFormatProvider, ...]:
        return tuple(self._providers)

    def get(self, format_id: str) -> RomFormatProvider | None:
        for provider in self._providers:
            if provider.format_id == format_id:
                return provider
        return None

    def provider_for(self, path: Path) -> RomFormatProvider | None:
        for provider in self._providers:
            if provider.can_load(path):
                return provider
        return None

    def detect_format(self, path: Path) -> str:
        provider = self.provider_for(path)
        return provider.format_id if provider is not None else ""

    def load(self, path: Path | str) -> Any:  # noqa: ANN401
        source = Path(path)
        if not source.exists():
            raise FileNotFoundError(f"definition pack not found: {source}")
        provider = self.provider_for(source)
        if provider is None:
            raise ValueError(f"no registered ROM definition provider can load {source.name!r}")
        return provider.load(source)


__all__ = [
    "VALID_MEMORY_SPACE_KINDS",
    "VALID_ROM_BUILDER_ACTION_KINDS",
    "VALID_ROM_BUILDER_CALIBRATION_MODES",
    "VALID_ROM_BUILDER_DIAGNOSTIC_SEVERITIES",
    "VALID_ROM_BUILDER_ERROR_CODES",
    "VALID_ROM_BUILDER_FEATURE_OPTION_KINDS",
    "VALID_ROM_BUILDER_INT_DISPLAY_FORMATS",
    "VALID_ROM_MATCH_KINDS",
    "AxisDef",
    "AxisDefProtocol",
    "ByteChange",
    "ChecksumDomainStatus",
    "ChecksumError",
    "ChecksumProvider",
    "ChecksumRegistry",
    "ChecksumReport",
    "ExcludedAddressRange",
    "LiveTuningRomMeta",
    "LiveTuningTableMeta",
    "MemoryAllocationSpan",
    "MemorySpaceKind",
    "MemoryWindowSpec",
    "OverlayTableSpec",
    "PluginRomDefSource",
    "ResourceBudgetSummary",
    "RomBuilderActionKind",
    "RomBuilderBudgetError",
    "RomBuilderCalibrationMode",
    "RomBuilderCancelCheck",
    "RomBuilderCancelledError",
    "RomBuilderCapabilities",
    "RomBuilderChecksumError",
    "RomBuilderDiagnostic",
    "RomBuilderDiagnosticSeverity",
    "RomBuilderError",
    "RomBuilderErrorCode",
    "RomBuilderFeatureFitHint",
    "RomBuilderFeatureOptionChoice",
    "RomBuilderFeatureOptionKind",
    "RomBuilderFeatureOptionSpec",
    "RomBuilderFeatureSelectionError",
    "RomBuilderFeatureSpec",
    "RomBuilderInspection",
    "RomBuilderIntDisplayFormat",
    "RomBuilderMailboxError",
    "RomBuilderPlan",
    "RomBuilderProgress",
    "RomBuilderProgressCallback",
    "RomBuilderProvider",
    "RomBuilderRegistry",
    "RomBuilderRequest",
    "RomBuilderResult",
    "RomBuilderRollbackError",
    "RomBuilderSourceMismatchError",
    "RomBuilderSupersededConfirmationError",
    "RomBuilderTargetBaseImageError",
    "RomBuilderUnsupportedImageError",
    "RomDefinition",
    "RomDefinitionOverlay",
    "RomDefinitionOverlayProvider",
    "RomDefinitionOverlayRegistry",
    "RomDefinitionProtocol",
    "RomFactoryConfigFlag",
    "RomFeatureInfo",
    "RomFormatProvider",
    "RomFormatRegistry",
    "RomIdDef",
    "RomIdDefProtocol",
    "RomIdMetadataProtocol",
    "RomImageResolution",
    "RomImageResolver",
    "RomImageResolverRegistry",
    "RomLiveTuningMeta",
    "RomMatchKind",
    "RomSession",
    "RomSessionProtocol",
    "RomSupersession",
    "RomVehicleMetadata",
    "TableDef",
    "TableDefProtocol",
    "Transaction",
    "TransactionListener",
    "default_checksum_registry",
    "find_supersession",
    "merge_supersessions",
    "recalculate_rom_definition_checksums",
    "resolve_checksum_provider",
    "rom_ids_compatible",
    "verify_rom_definition_checksums",
]
