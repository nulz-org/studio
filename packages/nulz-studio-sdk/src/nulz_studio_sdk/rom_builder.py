"""Toolkit-free, thread-safe Plugin API 1.6 contracts for modular custom ROM building."""

from __future__ import annotations

import logging
import threading
from collections.abc import Callable, Sequence
from typing import TYPE_CHECKING, Any, Protocol, runtime_checkable

from nulz_studio_sdk._rom_builder_budget import (
    ExcludedAddressRange,
    MemoryAllocationSpan,
    MemoryWindowSpec,
    ResourceBudgetSummary,
)
from nulz_studio_sdk._rom_builder_errors import (
    VALID_MEMORY_SPACE_KINDS,
    VALID_ROM_BUILDER_ACTION_KINDS,
    VALID_ROM_BUILDER_CALIBRATION_MODES,
    VALID_ROM_BUILDER_DIAGNOSTIC_SEVERITIES,
    VALID_ROM_BUILDER_ERROR_CODES,
    VALID_ROM_BUILDER_FEATURE_OPTION_KINDS,
    VALID_ROM_BUILDER_INT_DISPLAY_FORMATS,
    MemorySpaceKind,
    RomBuilderActionKind,
    RomBuilderBudgetError,
    RomBuilderCalibrationMode,
    RomBuilderCancelledError,
    RomBuilderChecksumError,
    RomBuilderDiagnosticSeverity,
    RomBuilderError,
    RomBuilderErrorCode,
    RomBuilderFeatureOptionKind,
    RomBuilderFeatureSelectionError,
    RomBuilderIntDisplayFormat,
    RomBuilderMailboxError,
    RomBuilderRollbackError,
    RomBuilderSourceMismatchError,
    RomBuilderSupersededConfirmationError,
    RomBuilderTargetBaseImageError,
    RomBuilderUnsupportedImageError,
)
from nulz_studio_sdk._rom_builder_features import (
    RomBuilderCapabilities,
    RomBuilderDiagnostic,
    RomBuilderFeatureFitHint,
    RomBuilderFeatureOptionChoice,
    RomBuilderFeatureOptionSpec,
    RomBuilderFeatureSpec,
)
from nulz_studio_sdk._rom_builder_meta import (
    RomFactoryConfigFlag,
    RomVehicleMetadata,
)
from nulz_studio_sdk._rom_builder_models import (
    RomBuilderInspection,
    RomBuilderPlan,
    RomBuilderProgress,
    RomBuilderRequest,
    RomBuilderResult,
)

if TYPE_CHECKING:
    from nulz_studio_sdk.rom_overlays import RomImageResolution

_logger = logging.getLogger(__name__)

RomBuilderProgressCallback = Callable[[RomBuilderProgress], None]
RomBuilderCancelCheck = Callable[[], bool]


def _validate_priority(provider: object, pid: str) -> int:
    raw = getattr(provider, "priority", 100)
    if isinstance(raw, bool) or not isinstance(raw, int):
        raise ValueError(f"RomBuilderProvider {pid!r}.priority must be an integer, got {raw!r}")
    return raw


def _assert_matching_provider_id(
    provider: RomBuilderProvider,
    result: RomBuilderInspection | RomBuilderPlan | RomBuilderResult,
    method_name: str,
) -> None:
    expected = str(getattr(provider, "provider_id", "") or "").strip().lower()
    actual = result.provider_id.strip().lower()
    if actual != expected:
        raise ValueError(
            f"RomBuilderProvider {provider.provider_id!r}.{method_name}() returned mismatched "
            f"provider_id {result.provider_id!r}"
        )


@runtime_checkable
class RomBuilderProvider(Protocol):
    """Toolkit-free, thread-safe plugin contract for modular in-app ROM building.

    Implementations may optionally declare an integer ``priority`` attribute
    (default ``100``; lower values run first in ``RomBuilderRegistry``).
    """

    provider_id: str
    display_name: str

    def capabilities(self) -> RomBuilderCapabilities: ...

    def inspect(
        self,
        image: bytes,
        /,
        *,
        resolution: RomImageResolution | None = None,
        base_definition: Any = None,  # noqa: ANN401
    ) -> RomBuilderInspection | None: ...

    def plan(
        self,
        image: bytes,
        request: RomBuilderRequest,
        /,
        *,
        resolution: RomImageResolution | None = None,
        base_definition: Any = None,  # noqa: ANN401
    ) -> RomBuilderPlan: ...

    def build(  # noqa: PLR0913
        self,
        image: bytes,
        request: RomBuilderRequest,
        /,
        *,
        resolution: RomImageResolution | None = None,
        base_definition: Any = None,  # noqa: ANN401
        on_progress: RomBuilderProgressCallback | None = None,
        is_cancelled: RomBuilderCancelCheck | None = None,
    ) -> RomBuilderResult: ...


class RomBuilderRegistry:
    """Thread-safe, priority-ordered registry of ``RomBuilderProvider`` plugins.

    During ``inspect()`` / ``inspect_with_provider()``, providers are evaluated in
    ascending ``(priority, registration_order)`` order. The first provider returning a
    ``RomBuilderInspection`` with ``supported=True`` wins immediately; if none returns
    ``supported=True``, the highest-priority ``supported=False`` diagnostic inspection is
    returned as a fallback (or ``None`` if every provider returned ``None``).
    """

    def __init__(self, providers: Sequence[RomBuilderProvider] = ()) -> None:
        self._lock = threading.RLock()
        self._providers: dict[str, RomBuilderProvider] = {}
        self._order: list[str] = []
        self._sorted_cache: tuple[RomBuilderProvider, ...] = ()
        for provider in providers:
            self.register(provider)

    @staticmethod
    def _build_sorted_cache(
        providers: dict[str, RomBuilderProvider],
        order: list[str],
    ) -> tuple[RomBuilderProvider, ...]:
        indexed = [
            (_validate_priority(providers[pid], pid), idx, providers[pid])
            for idx, pid in enumerate(order)
            if pid in providers
        ]
        indexed.sort(key=lambda item: (item[0], item[1]))
        return tuple(item[2] for item in indexed)

    def register(self, provider: RomBuilderProvider, *, replace: bool = True) -> None:
        pid = str(getattr(provider, "provider_id", "") or "").strip().lower()
        if not pid:
            raise ValueError("RomBuilderProvider.provider_id cannot be empty")
        for method_name in ("capabilities", "inspect", "plan", "build"):
            if not callable(getattr(provider, method_name, None)):
                raise TypeError(
                    f"RomBuilderProvider {pid!r} must define a callable {method_name}()"
                )
        with self._lock:
            if pid in self._providers and not replace:
                raise ValueError(f"ROM builder provider {pid!r} already registered")
            next_map = dict(self._providers)
            next_order = list(self._order)
            if pid not in next_map:
                next_order.append(pid)
            next_map[pid] = provider
            next_cache = self._build_sorted_cache(next_map, next_order)
            self._providers = next_map
            self._order = next_order
            self._sorted_cache = next_cache

    def unregister(self, provider_id: str) -> None:
        key = str(provider_id or "").strip().lower()
        with self._lock:
            if key not in self._providers and key not in self._order:
                return
            next_map = dict(self._providers)
            next_map.pop(key, None)
            next_order = [pid for pid in self._order if pid != key]
            next_cache = self._build_sorted_cache(next_map, next_order)
            self._providers = next_map
            self._order = next_order
            self._sorted_cache = next_cache

    def get(self, provider_id: str) -> RomBuilderProvider | None:
        key = str(provider_id or "").strip().lower()
        with self._lock:
            return self._providers.get(key)

    def providers(self) -> tuple[RomBuilderProvider, ...]:
        with self._lock:
            return self._sorted_cache

    def _require_provider(self, provider_id: str) -> RomBuilderProvider:
        provider = self.get(provider_id)
        if provider is None:
            raise RomBuilderUnsupportedImageError(
                f"ROM builder provider {provider_id!r} is not registered"
            )
        return provider

    def _inspect_single_provider(
        self,
        provider_id: str,
        image: bytes,
        *,
        resolution: RomImageResolution | None = None,
        base_definition: Any = None,  # noqa: ANN401
    ) -> tuple[RomBuilderProvider, RomBuilderInspection] | None:
        provider = self.get(provider_id)
        if provider is None:
            return None
        result = provider.inspect(image, resolution=resolution, base_definition=base_definition)
        if result is None:
            return None
        if not isinstance(result, RomBuilderInspection):
            raise TypeError(
                f"RomBuilderProvider {provider.provider_id!r}.inspect() must return "
                f"RomBuilderInspection or None, got {type(result).__name__}"
            )
        _assert_matching_provider_id(provider, result, "inspect")
        return (provider, result)

    def inspect_with_provider(
        self,
        image: bytes,
        *,
        resolution: RomImageResolution | None = None,
        base_definition: Any = None,  # noqa: ANN401
        provider_id: str | None = None,
    ) -> tuple[RomBuilderProvider, RomBuilderInspection] | None:
        """Inspect ``image`` and return ``(provider, inspection)`` with diagnostic fallback."""
        if provider_id is not None:
            return self._inspect_single_provider(
                provider_id,
                image,
                resolution=resolution,
                base_definition=base_definition,
            )

        fallback: tuple[RomBuilderProvider, RomBuilderInspection] | None = None
        for provider in self.providers():
            try:
                result = provider.inspect(
                    image, resolution=resolution, base_definition=base_definition
                )
            except Exception:
                _logger.debug(
                    "RomBuilderProvider %r.inspect() raised an exception",
                    getattr(provider, "provider_id", provider),
                    exc_info=True,
                )
                continue
            if result is None:
                continue
            if not isinstance(result, RomBuilderInspection):
                raise TypeError(
                    f"RomBuilderProvider {provider.provider_id!r}.inspect() must return "
                    f"RomBuilderInspection or None, got {type(result).__name__}"
                )
            _assert_matching_provider_id(provider, result, "inspect")
            if result.supported:
                return (provider, result)
            if fallback is None:
                fallback = (provider, result)
        return fallback

    def inspect(
        self,
        image: bytes,
        *,
        resolution: RomImageResolution | None = None,
        base_definition: Any = None,  # noqa: ANN401
        provider_id: str | None = None,
    ) -> RomBuilderInspection | None:
        """Return the winning inspection or highest-priority ``supported=False`` fallback."""
        matched = self.inspect_with_provider(
            image,
            resolution=resolution,
            base_definition=base_definition,
            provider_id=provider_id,
        )
        return matched[1] if matched is not None else None

    def plan(
        self,
        provider_id: str,
        image: bytes,
        request: RomBuilderRequest,
        *,
        resolution: RomImageResolution | None = None,
        base_definition: Any = None,  # noqa: ANN401
    ) -> RomBuilderPlan:
        """Dispatch ``plan()`` to ``provider_id`` and validate the returned ``RomBuilderPlan``."""
        if not isinstance(request, RomBuilderRequest):
            raise TypeError(f"request must be RomBuilderRequest, got {type(request).__name__}")
        provider = self._require_provider(provider_id)
        result = provider.plan(
            image,
            request,
            resolution=resolution,
            base_definition=base_definition,
        )
        if not isinstance(result, RomBuilderPlan):
            raise TypeError(
                f"RomBuilderProvider {provider.provider_id!r}.plan() must return "
                f"RomBuilderPlan, got {type(result).__name__}"
            )
        _assert_matching_provider_id(provider, result, "plan")
        return result

    def build(  # noqa: PLR0913
        self,
        provider_id: str,
        image: bytes,
        request: RomBuilderRequest,
        *,
        resolution: RomImageResolution | None = None,
        base_definition: Any = None,  # noqa: ANN401
        on_progress: RomBuilderProgressCallback | None = None,
        is_cancelled: RomBuilderCancelCheck | None = None,
    ) -> RomBuilderResult:
        """Dispatch ``build()`` to ``provider_id`` and validate the returned result."""
        if not isinstance(request, RomBuilderRequest):
            raise TypeError(f"request must be RomBuilderRequest, got {type(request).__name__}")
        provider = self._require_provider(provider_id)
        result = provider.build(
            image,
            request,
            resolution=resolution,
            base_definition=base_definition,
            on_progress=on_progress,
            is_cancelled=is_cancelled,
        )
        if not isinstance(result, RomBuilderResult):
            raise TypeError(
                f"RomBuilderProvider {provider.provider_id!r}.build() must return "
                f"RomBuilderResult, got {type(result).__name__}"
            )
        _assert_matching_provider_id(provider, result, "build")
        return result


__all__ = [
    "VALID_MEMORY_SPACE_KINDS",
    "VALID_ROM_BUILDER_ACTION_KINDS",
    "VALID_ROM_BUILDER_CALIBRATION_MODES",
    "VALID_ROM_BUILDER_DIAGNOSTIC_SEVERITIES",
    "VALID_ROM_BUILDER_ERROR_CODES",
    "VALID_ROM_BUILDER_FEATURE_OPTION_KINDS",
    "VALID_ROM_BUILDER_INT_DISPLAY_FORMATS",
    "ExcludedAddressRange",
    "MemoryAllocationSpan",
    "MemorySpaceKind",
    "MemoryWindowSpec",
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
    "RomFactoryConfigFlag",
    "RomVehicleMetadata",
]
