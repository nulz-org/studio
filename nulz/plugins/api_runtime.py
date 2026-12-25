"""Runtime extension contracts: flashing, live tuning, CAN decoders, aliases, and dyno presets."""

from __future__ import annotations

import logging
import math
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Literal, Protocol, runtime_checkable

from nulz.road_dyno import VehicleDynoProfile

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping, Sequence

    from nulz.model import FrameRecord, SnapshotRecord

_logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class FlashResult:
    """Outcome summary returned by a ``FlashProvider`` operation."""

    ok: bool
    bytes_transferred: int = 0
    sha256: str = ""
    detail: str = ""
    ecu_modified: bool | None = None


@runtime_checkable
class FlashProvider(Protocol):
    """ECU read/verify/write/recovery plugin contract consumed by ``FlashStateMachine``.

    Required methods: ``read_rom``, ``write_rom``, ``verify_rom``.
    Optional extended capabilities/methods recognized by ``FlashStateMachine``:
    - ``capabilities() -> FlashCapabilities`` (or ``capabilities: FlashCapabilities`` attribute)
    - ``identify_ecu(connection) -> FlashEcuIdentity``
    - ``last_ecu_identity: FlashEcuIdentity | None`` (optional non-intrusive identity cached
      during read/verify)
    - ``read_battery_voltage(connection) -> float | None``
    - ``write_rom(connection, image, *, confirmed=False, on_progress=None) -> FlashResult``
    - ``write_blocks(connection, image, blocks, *, confirmed=False, on_progress=None)
      -> FlashResult``
    - ``recover_ecu(connection, backup_image, *, confirmed=False, on_progress=None)
      -> FlashResult``
    - ``verify_rom(connection, image, *, on_progress=None) -> FlashResult``
      (optional ``on_progress``; providers declaring ``protected_prefix_bytes > 0`` compare
      the writable region ``image[protected_prefix_bytes:]`` rather than the unchanged
      protected prefix)
    """

    provider_id: str
    display_name: str
    if TYPE_CHECKING:

        @property
        def supported_ecus(self) -> tuple[str, ...]: ...
    else:
        supported_ecus: tuple[str, ...]

    def read_rom(
        self,
        connection: Any,  # noqa: ANN401
        *,
        on_progress: Callable[[int, int], None] | None = None,
    ) -> bytes: ...

    def write_rom(
        self,
        connection: Any,  # noqa: ANN401
        image: bytes,
        *,
        confirmed: bool = False,
        on_progress: Callable[[int, int], None] | None = None,
    ) -> FlashResult: ...

    def verify_rom(
        self,
        connection: Any,  # noqa: ANN401
        image: bytes,
    ) -> FlashResult: ...


class FlashRegistry:
    """Ordered registry of ``FlashProvider`` plugins."""

    def __init__(self, providers: Sequence[FlashProvider] = ()) -> None:
        self._providers: dict[str, FlashProvider] = {}
        self._order: list[str] = []
        for provider in providers:
            self.register(provider)

    def register(self, provider: FlashProvider, *, replace: bool = True) -> None:
        pid = provider.provider_id.strip().lower()
        if not pid:
            raise ValueError("FlashProvider.provider_id cannot be empty")
        if pid in self._providers and not replace:
            raise ValueError(f"flash provider {pid!r} already registered")
        if pid not in self._providers:
            self._order.append(pid)
        self._providers[pid] = provider

    def unregister(self, provider_id: str) -> None:
        key = provider_id.strip().lower()
        self._providers.pop(key, None)
        if key in self._order:
            self._order.remove(key)

    def get(self, provider_id: str) -> FlashProvider | None:
        return self._providers.get(provider_id.strip().lower())

    def providers(self) -> tuple[FlashProvider, ...]:
        return tuple(self._providers[pid] for pid in self._order if pid in self._providers)


@runtime_checkable
class LiveTuningProvider(Protocol):
    """Plugin contract for real-time RAM calibration / live-tuning backends."""

    provider_id: str
    display_name: str

    def supports_rom(
        self,
        rom_def: Any,  # noqa: ANN401
    ) -> bool: ...

    def create_manager(
        self,
        session: Any,  # noqa: ANN401
        controller: Any,  # noqa: ANN401
        **kwargs: Any,  # noqa: ANN401
    ) -> Any: ...  # noqa: ANN401


class LiveTuningRegistry:
    """Ordered registry of ``LiveTuningProvider`` plugins."""

    def __init__(self, providers: Sequence[LiveTuningProvider] = ()) -> None:
        self._providers: dict[str, LiveTuningProvider] = {}
        self._order: list[str] = []
        for provider in providers:
            self.register(provider)

    def register(self, provider: LiveTuningProvider, *, replace: bool = True) -> None:
        pid = provider.provider_id.strip().lower()
        if not pid:
            raise ValueError("LiveTuningProvider.provider_id cannot be empty")
        if pid in self._providers and not replace:
            raise ValueError(f"live tuning provider {pid!r} already registered")
        if pid not in self._providers:
            self._order.append(pid)
        self._providers[pid] = provider

    def unregister(self, provider_id: str) -> None:
        key = provider_id.strip().lower()
        self._providers.pop(key, None)
        if key in self._order:
            self._order.remove(key)

    def get(self, provider_id: str) -> LiveTuningProvider | None:
        return self._providers.get(provider_id.strip().lower())

    def providers(self) -> tuple[LiveTuningProvider, ...]:
        return tuple(self._providers[pid] for pid in self._order if pid in self._providers)

    def for_rom(
        self,
        rom_def: Any,  # noqa: ANN401
    ) -> tuple[LiveTuningProvider, ...]:
        """Return registered providers whose ``supports_rom(rom_def)`` returns True."""
        matched: list[LiveTuningProvider] = []
        for provider in self.providers():
            supports_fn = getattr(provider, "supports_rom", None)
            if not callable(supports_fn):
                continue
            try:
                if supports_fn(rom_def):
                    matched.append(provider)
            except Exception:
                _logger.debug(
                    "LiveTuningProvider %r.supports_rom() raised an exception",
                    getattr(provider, "provider_id", provider),
                    exc_info=True,
                )
        return tuple(matched)


@runtime_checkable
class CanFrameDecoderProvider(Protocol):
    """Plugin contract for decoding live or replayed CAN frames into channels.

    Required attributes/methods:
    - ``decoder_id: str``
    - ``display_name: str``
    - ``decode_frame(can_id, data, *, is_extended_id=False, timestamp=0.0)
      -> Mapping[str, Any] | None``

    Optional attributes/methods recognized by workbench consumers:
    - ``priority: int`` (ascending evaluation order; default ``100``)
    - ``telemetry_def: TelemetryDef | None`` (declarative ``nulz.telemetry.v1`` definition)
    - ``channel_defs() -> Sequence[ChannelSpec | ProtocolParameter]``
    - ``supported_parameters() -> Sequence[ProtocolParameter]``
    - ``supported_can_ids() -> frozenset[int]``
    - ``can_handle_frame(can_id, *, is_extended_id=False) -> bool``
    - ``reset() -> None`` (reset stateful decoder buffers for a new session/replay)
    - ``start_stream(connection, **options) -> Any``
    - ``stop_stream(connection) -> None``
    - ``handle_control(command, payload=None) -> Any``
    """

    decoder_id: str
    display_name: str

    def decode_frame(
        self,
        can_id: int,
        data: bytes,
        *,
        is_extended_id: bool = False,
        timestamp: float = 0.0,
    ) -> Mapping[str, Any] | None: ...


class CanFrameDecoderRegistry:
    """Priority-ordered registry of ``CanFrameDecoderProvider`` plugins."""

    def __init__(self, providers: Sequence[CanFrameDecoderProvider] = ()) -> None:
        self._providers: dict[str, CanFrameDecoderProvider] = {}
        self._order: list[str] = []
        for provider in providers:
            self.register(provider)

    def register(
        self,
        provider: CanFrameDecoderProvider,
        *,
        replace: bool = True,
    ) -> None:
        did = str(getattr(provider, "decoder_id", "") or "").strip().lower()
        if not did:
            raise ValueError("CanFrameDecoderProvider.decoder_id cannot be empty")
        if did in self._providers and not replace:
            raise ValueError(f"CAN frame decoder {did!r} already registered")
        if did not in self._providers:
            self._order.append(did)
        self._providers[did] = provider

    def unregister(self, decoder_id: str) -> None:
        key = decoder_id.strip().lower()
        self._providers.pop(key, None)
        if key in self._order:
            self._order.remove(key)

    def get(self, decoder_id: str) -> CanFrameDecoderProvider | None:
        return self._providers.get(decoder_id.strip().lower())

    def providers(self) -> tuple[CanFrameDecoderProvider, ...]:
        indexed = [
            (int(getattr(self._providers[did], "priority", 100)), idx, self._providers[did])
            for idx, did in enumerate(self._order)
            if did in self._providers
        ]
        indexed.sort(key=lambda item: (item[0], item[1]))
        return tuple(item[2] for item in indexed)

    def decode_frame(
        self,
        can_id: int,
        data: bytes,
        *,
        is_extended_id: bool = False,
        timestamp: float = 0.0,
    ) -> dict[str, Any]:
        """Decode one CAN frame across all registered decoders and merge channel values."""
        merged: dict[str, Any] = {}
        for provider in self.providers():
            can_handle = getattr(provider, "can_handle_frame", None)
            if callable(can_handle) and not can_handle(
                can_id,
                is_extended_id=is_extended_id,
            ):
                continue
            decoded = provider.decode_frame(
                can_id,
                data,
                is_extended_id=is_extended_id,
                timestamp=timestamp,
            )
            if decoded is not None and decoded:
                merged.update(decoded)
        return merged

    def reset_all(self) -> None:
        """Invoke optional ``reset()`` on every registered CAN frame decoder."""
        for provider in self.providers():
            reset_fn = getattr(provider, "reset", None)
            if callable(reset_fn):
                reset_fn()


class LogParamAliasRegistry:
    """Maps external logger parameter IDs (e.g. RomRaider logparams) to canonical channel keys."""

    def __init__(self, aliases: Mapping[str, str] | None = None) -> None:
        self._aliases: dict[str, str] = {}
        self._ci_index: dict[str, str] = {}
        if aliases is not None:
            self.register_many(aliases)

    def register(
        self,
        alias: str,
        channel_key: str,
        *,
        replace: bool = True,
    ) -> None:
        norm_alias = str(alias or "").strip()
        norm_key = str(channel_key or "").strip()
        if not norm_alias:
            raise ValueError("logparam alias cannot be empty")
        if not norm_key:
            raise ValueError(f"channel_key for logparam alias {norm_alias!r} cannot be empty")
        ci = norm_alias.lower()
        existing_alias = self._ci_index.get(ci)
        if existing_alias is not None and not replace:
            raise ValueError(f"logparam alias {norm_alias!r} already registered")
        if existing_alias is not None and existing_alias != norm_alias:
            self._aliases.pop(existing_alias, None)
        self._aliases[norm_alias] = norm_key
        self._ci_index[ci] = norm_alias

    def register_many(
        self,
        aliases: Mapping[str, str],
        *,
        replace: bool = True,
    ) -> tuple[str, ...]:
        """Atomically register a mapping of ``{alias: channel_key}`` entries."""
        validated: list[tuple[str, str, str]] = []
        seen_ci: set[str] = set()
        for raw_alias, raw_key in aliases.items():
            norm_alias = str(raw_alias or "").strip()
            norm_key = str(raw_key or "").strip()
            if not norm_alias:
                raise ValueError("logparam alias cannot be empty")
            if not norm_key:
                raise ValueError(f"channel_key for logparam alias {norm_alias!r} cannot be empty")
            ci = norm_alias.lower()
            if ci in seen_ci:
                raise ValueError(f"duplicate logparam alias {norm_alias!r} in batch")
            if not replace and ci in self._ci_index:
                raise ValueError(f"logparam alias {norm_alias!r} already registered")
            seen_ci.add(ci)
            validated.append((norm_alias, norm_key, ci))
        for norm_alias, norm_key, ci in validated:
            existing_alias = self._ci_index.get(ci)
            if existing_alias is not None and existing_alias != norm_alias:
                self._aliases.pop(existing_alias, None)
            self._aliases[norm_alias] = norm_key
            self._ci_index[ci] = norm_alias
        return tuple(item[0] for item in validated)

    def unregister(self, alias: str) -> None:
        ci = str(alias or "").strip().lower()
        existing = self._ci_index.pop(ci, None)
        if existing is not None:
            self._aliases.pop(existing, None)

    def resolve(self, alias: str, default: str | None = None) -> str | None:
        ci = str(alias or "").strip().lower()
        existing = self._ci_index.get(ci)
        if existing is None:
            return default
        return self._aliases.get(existing, default)

    def aliases_for(self, channel_key: str) -> tuple[str, ...]:
        target = str(channel_key or "").strip()
        return tuple(k for k, v in self._aliases.items() if v == target)

    def all(self) -> dict[str, str]:
        return dict(self._aliases)

    def __len__(self) -> int:
        return len(self._aliases)

    def __contains__(self, alias: object) -> bool:
        if not isinstance(alias, str):
            return False
        return alias.strip().lower() in self._ci_index


class DynoPresetRegistry:
    """Ordered registry of plugin-contributed Road Dyno vehicle profiles."""

    def __init__(
        self,
        presets: Mapping[str, VehicleDynoProfile] | None = None,
    ) -> None:
        self._presets: dict[str, VehicleDynoProfile] = {}
        self._order: list[str] = []
        if presets is not None:
            for preset_id, profile in presets.items():
                self.register(preset_id, profile)

    def register(
        self,
        preset_id: str,
        profile: VehicleDynoProfile,
        *,
        replace: bool = True,
    ) -> None:
        pid = str(preset_id or "").strip().lower()
        if not pid:
            raise ValueError("dyno preset_id cannot be empty")
        if not isinstance(profile, VehicleDynoProfile):
            raise TypeError(
                f"dyno preset {pid!r} must be a VehicleDynoProfile, got {type(profile).__name__}"
            )
        if pid in self._presets and not replace:
            raise ValueError(f"dyno preset {pid!r} already registered")
        if pid not in self._presets:
            self._order.append(pid)
        self._presets[pid] = profile.validated()

    def unregister(self, preset_id: str) -> None:
        pid = str(preset_id or "").strip().lower()
        self._presets.pop(pid, None)
        if pid in self._order:
            self._order.remove(pid)

    def get(self, preset_id: str) -> VehicleDynoProfile | None:
        return self._presets.get(str(preset_id or "").strip().lower())

    def all(self) -> dict[str, VehicleDynoProfile]:
        return {pid: self._presets[pid] for pid in self._order if pid in self._presets}

    def preset_ids(self) -> tuple[str, ...]:
        return tuple(pid for pid in self._order if pid in self._presets)

    def __len__(self) -> int:
        return len(self._presets)

    def __contains__(self, preset_id: object) -> bool:
        if not isinstance(preset_id, str):
            return False
        return preset_id.strip().lower() in self._presets


DemoSourceMode = Literal["frames", "snapshots"]
_RESERVED_DEMO_SOURCE_IDS: frozenset[str] = frozenset({"auto", "universal"})


@dataclass(frozen=True)
class DemoScenarioSpec:
    """Declarative description of one selectable scenario offered by a ``DemoSourceProvider``."""

    scenario_id: str
    label: str
    description: str = ""
    duration_seconds: float | None = None

    def __post_init__(self) -> None:
        sid = str(self.scenario_id or "").strip()
        if not sid:
            raise ValueError("DemoScenarioSpec.scenario_id must be a non-empty string")
        lbl = str(self.label or "").strip()
        if not lbl:
            raise ValueError(f"DemoScenarioSpec({sid!r}): label must be a non-empty string")
        object.__setattr__(self, "scenario_id", sid)
        object.__setattr__(self, "label", lbl)
        object.__setattr__(self, "description", str(self.description or "").strip())
        if self.duration_seconds is not None:
            dur = float(self.duration_seconds)
            if not math.isfinite(dur) or dur <= 0.0:
                raise ValueError(
                    f"DemoScenarioSpec({sid!r}): duration_seconds must be finite and > 0"
                )
            object.__setattr__(self, "duration_seconds", dur)


@runtime_checkable
class DemoSourceProvider(Protocol):
    """Plugin contract for synthetic demo telemetry generators (RX-only).

    Required attributes/methods:
    - ``source_id: str`` (unique lowercase identifier, not ``"auto"`` or ``"universal"``)
    - ``display_name: str`` (human-readable name shown in UI/CLI/MCP)
    - ``mode: DemoSourceMode`` (``"frames"`` emits ``FrameRecord`` batches through the full
      ``TelemetryModel.ingest_frame() -> CanFrameDecoderProvider`` pipeline;
      ``"snapshots"`` emits ``SnapshotRecord`` or channel-value mappings)
    - ``reset(scenario=None) -> None``
    - ``step(elapsed_s, dt_s) -> Sequence[FrameRecord] | SnapshotRecord | Mapping[str, Any] | None``

    Optional attributes/methods recognized by workbench consumers:
    - ``priority: int`` (ascending selection order in Auto mode; default ``100``)
    - ``interval_seconds: float`` (preferred tick spacing in seconds; default ``0.02``)
    - ``description: str`` (short human summary)
    - ``default_scenario: str | None``
    - ``scenarios() -> Sequence[DemoScenarioSpec]``
    """

    source_id: str
    display_name: str
    if TYPE_CHECKING:

        @property
        def mode(self) -> DemoSourceMode: ...
    else:
        mode: DemoSourceMode

    def reset(self, *, scenario: str | None = None) -> None: ...

    def step(
        self,
        elapsed_s: float,
        dt_s: float,
    ) -> Sequence[FrameRecord] | SnapshotRecord | Mapping[str, Any] | None: ...


class DemoSourceRegistry:
    """Priority-ordered registry of ``DemoSourceProvider`` plugins."""

    def __init__(self, providers: Sequence[DemoSourceProvider] = ()) -> None:
        self._providers: dict[str, DemoSourceProvider] = {}
        self._order: list[str] = []
        for provider in providers:
            self.register(provider)

    def register(
        self,
        provider: DemoSourceProvider,
        *,
        replace: bool = True,
    ) -> None:
        sid = str(getattr(provider, "source_id", "") or "").strip().lower()
        if not sid:
            raise ValueError("DemoSourceProvider.source_id cannot be empty")
        if sid in _RESERVED_DEMO_SOURCE_IDS:
            raise ValueError(f"DemoSourceProvider.source_id {sid!r} is reserved")
        mode = str(getattr(provider, "mode", "") or "").strip().lower()
        if mode not in ("frames", "snapshots"):
            raise ValueError(
                f"DemoSourceProvider {sid!r} has invalid mode {mode!r}; "
                "expected 'frames' or 'snapshots'"
            )
        if not callable(getattr(provider, "step", None)):
            raise TypeError(f"DemoSourceProvider {sid!r} must define a callable step()")
        reset_fn = getattr(provider, "reset", None)
        if reset_fn is not None and not callable(reset_fn):
            raise TypeError(f"DemoSourceProvider {sid!r}.reset must be callable when defined")
        if sid in self._providers and not replace:
            raise ValueError(f"demo source provider {sid!r} already registered")
        if sid not in self._providers:
            self._order.append(sid)
        self._providers[sid] = provider

    def unregister(self, source_id: str) -> None:
        key = str(source_id or "").strip().lower()
        self._providers.pop(key, None)
        if key in self._order:
            self._order.remove(key)

    def get(self, source_id: str) -> DemoSourceProvider | None:
        return self._providers.get(str(source_id or "").strip().lower())

    def providers(self) -> tuple[DemoSourceProvider, ...]:
        indexed = [
            (int(getattr(self._providers[sid], "priority", 100)), idx, self._providers[sid])
            for idx, sid in enumerate(self._order)
            if sid in self._providers
        ]
        indexed.sort(key=lambda item: (item[0], item[1]))
        return tuple(item[2] for item in indexed)

    def default_provider(self) -> DemoSourceProvider | None:
        items = self.providers()
        return items[0] if items else None

    def __len__(self) -> int:
        return len(self._providers)

    def __contains__(self, source_id: object) -> bool:
        if not isinstance(source_id, str):
            return False
        return source_id.strip().lower() in self._providers


__all__ = [
    "CanFrameDecoderProvider",
    "CanFrameDecoderRegistry",
    "DemoScenarioSpec",
    "DemoSourceMode",
    "DemoSourceProvider",
    "DemoSourceRegistry",
    "DynoPresetRegistry",
    "FlashProvider",
    "FlashRegistry",
    "FlashResult",
    "LiveTuningProvider",
    "LiveTuningRegistry",
    "LogParamAliasRegistry",
]
