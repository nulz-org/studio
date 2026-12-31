"""Shared data structures, constants, and formatting helpers for DashboardController."""

from __future__ import annotations

import math
import time
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Any, Literal, Protocol

from nulz import PRODUCT_SLUG, __version__
from nulz import channels as dashboard_channels
from nulz import presentation as dashboard_presentation
from nulz import presets as dashboard_presets
from nulz import settings as dashboard_settings
from nulz import units as dashboard_units
from nulz.inbox import DEFAULT_DRAIN_LIMIT, Notice
from nulz.settings import HeroChoice
from nulz.telemetry import ChannelDef, channel_def_to_spec

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping, Sequence

    from nulz.model import TelemetryModel
    from nulz.plugins.api_runtime import DemoSourceProvider
    from nulz.plugins.host import PluginHost
    from nulz.presentation import Metric, Presentation
    from nulz.replay import Timeline

CONTROL_QUEUE_SIZE = 64
HERO_HISTORY_LIMIT = 180
DEFAULT_REPLAY_BUDGET = 256
DEFAULT_PUMP_BUDGET_NS = 3_000_000
PUMP_STARVATION_STREAK = 3
PUMP_YIELD_MS = 2
PUMP_HIGH_BACKLOG_YIELD_MS = 1


def pump_continuation_delay_ms(
    *,
    consecutive_more_work: int,
    consumed_items: int,
    replay_seeking: bool,
    pending_frames: int | None = None,
    frame_limit: int = 0,
) -> int:
    """Choose the next Qt pump continuation timer delay in milliseconds.

    Keeps ``_pending_seek`` and short bursts at ``0 ms`` while inserting a short
    non-zero yield after sustained consecutive ``more_work`` ticks (or repeated
    zero-progress ticks under lock contention) so Qt paint/input events and
    background transport threads are not starved.
    """
    if replay_seeking:
        return 0
    if consumed_items <= 0:
        return 0 if consecutive_more_work < 2 else PUMP_YIELD_MS
    if consecutive_more_work < PUMP_STARVATION_STREAK:
        return 0
    if pending_frames is not None and frame_limit > 0 and pending_frames >= frame_limit // 2:
        return PUMP_HIGH_BACKLOG_YIELD_MS
    return PUMP_YIELD_MS


PrimarySourceKind = Literal["builtin_demo", "can_decoder", "replay", "none"]


@dataclass(frozen=True, slots=True)
class PrimarySource:
    """Canonical active primary telemetry channel source."""

    kind: PrimarySourceKind
    identity: str = ""


StatusRole = Literal["green", "amber", "red", "muted"]
RecordingPreflight = Literal["ready", "confirm_overwrite", "error"]


class Clock(Protocol):
    def monotonic(self) -> float: ...
    def wall_time(self) -> float: ...
    def strftime(self, fmt: str) -> str: ...


class SystemClock:
    is_system_clock: bool = True

    def monotonic(self) -> float:
        return time.monotonic()

    def wall_time(self) -> float:
        return time.time()

    def strftime(self, fmt: str) -> str:
        return time.strftime(fmt)


@dataclass(frozen=True, slots=True)
class PumpBudget:
    """Bounded per-pump work limits for inbox events, replay items, and wall time."""

    max_events: int = DEFAULT_DRAIN_LIMIT
    max_replay_items: int = DEFAULT_REPLAY_BUDGET
    max_ns: int = DEFAULT_PUMP_BUDGET_NS


@dataclass(frozen=True, slots=True)
class PumpResult:
    """Outcome of one bounded pump_step() turn."""

    new_snapshot: bool
    notices: tuple[Notice, ...]
    more_work: bool
    close_ready: bool
    consumed_events: int
    consumed_replay_items: int


@dataclass(frozen=True, slots=True)
class SeekToken:
    """Fence identifying one pending seek request within a source generation."""

    generation: int
    serial: int


@dataclass
class _PendingSeek:
    token: SeekToken
    timeline: Timeline
    target: float
    anchor_host: float
    warmup_first: int
    warmup_last: int
    obs_index: int
    warmup_index: int
    candidate_model: TelemetryModel
    phase: Literal["observe", "warmup"]


@dataclass(frozen=True)
class StatusBadge:
    label: str
    role: StatusRole


@dataclass(frozen=True)
class HealthCounters:
    tick: object
    groups: int
    mismatch: int
    errors: int
    overrun: object
    tx_abort: object
    flags: str

    def items(self) -> tuple[tuple[str, object], ...]:
        return (
            ("tick", self.tick),
            ("groups", self.groups),
            ("mismatch", self.mismatch),
            ("errors", self.errors),
            ("overrun", self.overrun),
            ("tx_abort", self.tx_abort),
            ("flags", self.flags),
        )


@dataclass(frozen=True)
class RunSummary:
    name: str
    elapsed: float | None
    last: float | None
    best: float | None


@dataclass(frozen=True)
class ViewSnapshot:
    """Immutable view snapshot produced on each paint tick."""

    generated_at: float
    source_active: bool
    source_state: str
    source_detail: str
    status: StatusBadge
    schema_text: str
    rate_text: str
    loss_text: str
    raw_record_text: str | None
    new_group: bool
    completed_groups: int
    health: HealthCounters
    runs: tuple[RunSummary, ...]
    hero_series: tuple[tuple[str, tuple[float, ...]], ...]

    def series_for(self, key: str) -> tuple[float, ...]:
        for name, values in self.hero_series:
            if name == key:
                return values
        return ()


def hero_catalog(layout: Presentation) -> tuple[dict[str, Metric], tuple[HeroChoice, ...]]:
    """Return every metric a hero card can show and the corresponding HeroChoice list."""
    metrics = {metric.key: metric for metric in layout.hero}
    choices = [
        HeroChoice(
            metric.key,
            metric.label.title(),
            "Summary",
            layout.describe(metric.key),
        )
        for metric in layout.hero
    ]
    for _tab, panels in layout.tabs:
        for title, panel_metrics in panels:
            for metric in panel_metrics:
                if metric.key in metrics:
                    continue
                metrics[metric.key] = metric
                choices.append(
                    HeroChoice(
                        metric.key,
                        metric.label,
                        title,
                        layout.describe(metric.key),
                    )
                )
    return metrics, tuple(choices)


def rebuild_controller_presentation(
    controller: Any,  # noqa: ANN401
    extra_descriptions: Mapping[str, str],
    sig: tuple[tuple[str, str], ...] | None = None,
) -> bool:
    """Rebuild ``presentation``, ``hero_catalog``, and ``hero_choices`` when descriptions change."""
    eff_sig = (
        sig
        if sig is not None
        else tuple(sorted((str(k), str(v)) for k, v in extra_descriptions.items()))
    )
    if eff_sig == getattr(controller, "_presentation_descriptions_sig", None):
        return False
    controller._presentation_descriptions_sig = eff_sig  # noqa: SLF001
    presentation = dashboard_presentation.build(extra_descriptions=extra_descriptions)
    controller.presentation = presentation
    controller.hero_catalog, controller.hero_choices = hero_catalog(presentation)
    return True


def schema_status(model: object) -> str:
    """Return concise active stream/decoder status for the status bar."""
    decoders = getattr(model, "can_decoders", None)
    providers = decoders.providers() if hasattr(decoders, "providers") else ()
    if providers:
        names = ", ".join(p.display_name for p in providers[:2])
        if len(providers) > 2:
            names = f"{names} (+{len(providers) - 2})"
        return f"Decoders: {names}"
    return "Protocol: universal"


def format_replay_time(seconds: float) -> str:
    """Minutes and seconds to a tenth, as ``m:ss.s``."""
    minutes, rest = divmod(round(max(0.0, seconds), 1), 60.0)
    return f"{int(minutes)}:{rest:04.1f}"


def format_metric(metric: Metric, value: float | str | None) -> str:
    if value is None:
        return "--"
    if isinstance(value, str):
        return value
    if not math.isfinite(value):
        return "--"
    if metric.hexadecimal:
        width = 4 if value > 0xFF else 2
        return f"0x{int(value):0{width}X}"
    if metric.digits == 0:
        return f"{value:.0f}"
    return f"{value:.{metric.digits}f}"


def default_recording_name(clock: Clock | None = None) -> str:
    active_clock = SystemClock() if clock is None else clock
    timestamp = active_clock.strftime("%Y-%m-%d_%H-%M-%S")
    return f"{timestamp}_{PRODUCT_SLUG}-v{__version__}"


def same_identities(left: tuple[object, ...], right: tuple[object, ...]) -> bool:
    return len(left) == len(right) and all(a is b for a, b in zip(left, right, strict=True))


def spec_from_decoder_item(
    item: object,
    extra_desc: Mapping[str, str],
    extra_aliases: Mapping[str, str],
) -> dashboard_channels.ChannelSpec | None:
    if isinstance(item, dashboard_channels.ChannelSpec):
        return item
    if isinstance(item, ChannelDef):
        spec = channel_def_to_spec(item, source="telemetry")
        extra_text = extra_desc.get(spec.key)
        if not spec.description and extra_text is not None and extra_text:
            return replace(spec, description=extra_text)
        return spec
    key = str(getattr(item, "key", "") or "").strip()
    if not key:
        return None
    base_u = str(getattr(item, "unit", "") or "")
    extra_units_fn = getattr(item, "extra_units", None)
    extra_u = extra_units_fn() if callable(extra_units_fn) else ()
    lp = getattr(item, "logparam", None)
    raw_sem = getattr(item, "semantics", ()) or ()
    semantics = tuple(str(s).strip() for s in raw_sem if str(s).strip())
    return dashboard_channels.ChannelSpec(
        key=key,
        label=str(getattr(item, "label", key) or key),
        group=str(getattr(item, "group", "Telemetry") or "Telemetry"),
        unit=base_u,
        base_unit=base_u,
        digits=int(getattr(item, "digits", 2)),
        alias=str(getattr(item, "alias", "") or extra_aliases.get(key, "")),
        numeric=bool(getattr(item, "numeric", True)),
        hexadecimal=bool(getattr(item, "hexadecimal", False)),
        description=str(getattr(item, "description", "") or extra_desc.get(key, "")),
        source="telemetry",
        raw_name=str(getattr(item, "param_id", key) or key),
        semantics=semantics,
        semantic_priority=int(getattr(item, "semantic_priority", 100)),
        logparam=str(lp).strip() if lp else None,
        unit_choices=dashboard_units.unit_choices_for(base_u, extra_u),
    )


def serialize_primary_source(source: PrimarySource) -> str:
    """Serialize a non-replay ``PrimarySource`` into ``settings.catalog_source`` format."""
    if source.kind == "builtin_demo":
        return "builtin_demo"
    if source.kind == "none":
        return "none"
    if source.kind == "can_decoder":
        ident = source.identity.strip().lower()
        return f"can_decoder:{ident}" if ident else "can_decoder"
    return ""


def owner_plugin_for_preset_id(plugin_host: PluginHost, preset_id: str) -> str | None:
    provider_id: str | None = None
    for provider in plugin_host.presets.providers():
        if any(p.id == preset_id for p in provider.presets()):
            provider_id = provider.provider_id.strip().lower()
            break
    if provider_id is None or not provider_id:
        return None
    for rec in plugin_host.statuses():
        if rec.state == "loaded" and provider_id in rec.owned_capabilities.get("preset", ()):
            return rec.plugin_id
    return None


def demo_source_id_for_preset_id(plugin_host: PluginHost, preset_id: str) -> str | None:
    """Return the demo source ID paired with ``preset_id`` ('universal', plugin id, or None)."""
    if preset_id == dashboard_presets.BUILTIN_PRESET_ID:
        return "universal"
    owner_pid = owner_plugin_for_preset_id(plugin_host, preset_id)
    if owner_pid is None:
        return None
    rec = plugin_host.status(owner_pid)
    if rec is None or rec.state != "loaded":
        return None
    for raw_sid in rec.owned_capabilities.get("demo_source", ()):
        sid = str(raw_sid).strip().lower()
        if sid and sid in plugin_host.demo_sources:
            return sid
    return None


def demo_provider_result(
    prov: DemoSourceProvider | None,
) -> tuple[DemoSourceProvider | None, str, str]:
    """Normalize a ``DemoSourceProvider`` (or None) into ``(provider, id, display_name)``."""
    if prov is None:
        return None, "universal", "Universal Semantic Demo"
    sid = str(getattr(prov, "source_id", "") or "").strip().lower()
    name = str(getattr(prov, "display_name", sid) or sid).strip()
    return prov, sid, name


def normalize_clean_boot_settings(
    settings: dashboard_settings.Settings,
) -> dashboard_settings.Settings:
    """Populate built-in Demo Preset identity in memory on clean boot."""
    if (
        settings.workspace is None
        and not settings.active_preset_id
        and settings.catalog_source in {"", "builtin_demo"}
    ):
        return replace(
            settings,
            active_preset_id=dashboard_presets.BUILTIN_PRESET_ID,
            active_preset_name=dashboard_presets.BUILTIN_PRESET_NAME,
        )
    return settings


def preset_owner_cache_sig(plugin_host: PluginHost) -> tuple[object, ...]:
    """Return an invalidation signature covering preset providers and plugin demo ownership."""
    return (
        plugin_host,
        tuple(id(prov) for prov in plugin_host.presets.providers()),
        tuple(
            (
                rec.plugin_id,
                rec.state,
                tuple(rec.owned_capabilities.get("preset", ())),
                tuple(rec.owned_capabilities.get("demo_source", ())),
            )
            for rec in plugin_host.statuses()
        ),
    )


def build_preset_owner_map(plugin_host: PluginHost) -> dict[str, str]:
    """Map every plugin-provided preset ID to its loaded owning plugin ID."""
    owner_by_provider: dict[str, str] = {}
    for rec in plugin_host.statuses():
        if rec.state != "loaded":
            continue
        for raw_pid in rec.owned_capabilities.get("preset", ()):
            norm_pid = str(raw_pid).strip().lower()
            if norm_pid and norm_pid not in owner_by_provider:
                owner_by_provider[norm_pid] = rec.plugin_id
    owners: dict[str, str] = {}
    for provider in plugin_host.presets.providers():
        prov_id = str(getattr(provider, "provider_id", "") or "").strip().lower()
        owner_pid = owner_by_provider.get(prov_id)
        if owner_pid is None or not owner_pid:
            continue
        for preset in provider.presets():
            if preset.id and preset.id not in owners:
                owners[preset.id] = owner_pid
    return owners


def cached_preset_owner_map(
    plugin_host: PluginHost,
    cached: tuple[tuple[object, ...], dict[str, str]] | None,
) -> tuple[tuple[object, ...], dict[str, str]]:
    """Return an up-to-date ``(sig, preset_id -> owner_plugin_id)`` cache entry."""
    sig = preset_owner_cache_sig(plugin_host)
    if cached is not None and cached[0] == sig:
        return cached
    return sig, build_preset_owner_map(plugin_host)


def _demo_source_for_plugin_id(
    plugin_host: PluginHost,
    plugin_id: str,
) -> DemoSourceProvider | None:
    if not plugin_id:
        return None
    rec = plugin_host.status(plugin_id)
    if rec is None or rec.state != "loaded":
        return None
    for raw_sid in rec.owned_capabilities.get("demo_source", ()):
        sid = str(raw_sid).strip().lower()
        prov = plugin_host.demo_sources.get(sid) if sid else None
        if prov is not None:
            return prov
    return None


def _demo_source_for_decoder_id(
    plugin_host: PluginHost,
    decoder_id: str,
) -> DemoSourceProvider | None:
    target = decoder_id.strip().lower()
    if not target:
        return None
    for prov in plugin_host.demo_sources.providers():
        raw_did = getattr(prov, "decoder_id", None)
        if isinstance(raw_did, str) and raw_did.strip().lower() == target:
            return prov
    for rec in plugin_host.statuses():
        if rec.state != "loaded":
            continue
        owned_dids = {
            d.strip().lower() for d in rec.owned_capabilities.get("can_decoder", ()) if d.strip()
        }
        if target in owned_dids:
            return _demo_source_for_plugin_id(plugin_host, rec.plugin_id)
    return None


def resolve_auto_demo_source(
    plugin_host: PluginHost,
    settings: dashboard_settings.Settings,
    primary: PrimarySource,
    *,
    preset_owners: Mapping[str, str] | None = None,
) -> tuple[DemoSourceProvider | None, str, str]:
    """Resolve ``demo_source="auto"`` respecting built-in Demo Preset and active primary source."""
    active_pid = str(getattr(settings, "active_preset_id", "") or "").strip()
    if active_pid == dashboard_presets.BUILTIN_PRESET_ID:
        return demo_provider_result(None)
    if active_pid:
        owner_pid = (
            preset_owners.get(active_pid)
            if preset_owners is not None
            else owner_plugin_for_preset_id(plugin_host, active_pid)
        )
        if owner_pid is not None:
            return demo_provider_result(_demo_source_for_plugin_id(plugin_host, owner_pid))

    if primary.kind != "can_decoder":
        return demo_provider_result(None)
    ident = primary.identity.strip().lower()
    if ident.startswith("plugin:"):
        return demo_provider_result(
            _demo_source_for_plugin_id(plugin_host, ident.removeprefix("plugin:").strip())
        )
    if ident.startswith("decoder:"):
        return demo_provider_result(
            _demo_source_for_decoder_id(plugin_host, ident.removeprefix("decoder:").strip())
        )
    return demo_provider_result(plugin_host.demo_sources.default_provider())


def infer_primary_source_for_plugin_preset_id(
    plugin_host: PluginHost,
    preset_id: str,
) -> PrimarySource | None:
    if plugin_host.presets.get_preset(preset_id) is None:
        return None
    owner_pid = owner_plugin_for_preset_id(plugin_host, preset_id)
    if owner_pid is not None:
        rec = plugin_host.status(owner_pid)
        if rec is not None and bool(rec.owned_capabilities.get("can_decoder")):
            return PrimarySource("can_decoder", f"plugin:{owner_pid}")
        if rec is not None and bool(rec.owned_capabilities.get("protocol")):
            return PrimarySource("none", "")
        return None
    if plugin_host.can_decoders.providers():
        return PrimarySource("can_decoder", "")
    return None


@dataclass(frozen=True)
class ReplayCatalogInputs:
    """Inputs for building isolated per-source replay candidate catalogs."""

    descriptions: Mapping[str, str]
    aliases: Mapping[str, str]
    logparams: Mapping[str, str]
    demo_specs: Sequence[dashboard_channels.ChannelSpec]
    collect_decoder_specs: Callable[[Sequence[object]], tuple[dashboard_channels.ChannelSpec, ...]]
    external_channels: Sequence[object] = ()


def _decoder_provider_groups(plugin_host: PluginHost) -> list[list[object]]:
    by_decoder_id: dict[str, list[object]] = {}
    for provider in plugin_host.can_decoders.providers():
        did = str(getattr(provider, "decoder_id", "") or "").strip().lower()
        by_decoder_id.setdefault(did, []).append(provider)

    groups: list[list[object]] = []
    claimed_dids: set[str] = set()
    loaded_plugins = sorted(
        (rec for rec in plugin_host.statuses() if rec.state == "loaded"),
        key=lambda rec: rec.plugin_id,
    )
    for rec in loaded_plugins:
        owned_dids = sorted(
            {d.strip().lower() for d in rec.owned_capabilities.get("can_decoder", ()) if d.strip()}
        )
        if not owned_dids:
            continue
        group_provs: list[object] = []
        for did in owned_dids:
            claimed_dids.add(did)
            group_provs.extend(by_decoder_id.get(did, ()))
        if group_provs:
            groups.append(group_provs)

    groups.extend(by_decoder_id[did] for did in sorted(by_decoder_id) if did not in claimed_dids)
    return groups


def build_replay_candidate_catalogs(
    plugin_host: PluginHost,
    inputs: ReplayCatalogInputs,
) -> tuple[dashboard_channels.ChannelCatalog, ...]:
    """Build isolated, deterministic per-source candidate catalogs for replay loading."""

    def _make_catalog(
        specs: Sequence[dashboard_channels.ChannelSpec],
    ) -> dashboard_channels.ChannelCatalog:
        cat = dashboard_channels.ChannelCatalog(
            specs,
            extra_aliases=inputs.aliases,
            extra_logparams=inputs.logparams,
        )
        if inputs.external_channels:
            cat = cat.with_external_channels(inputs.external_channels)
        return cat

    candidates: list[dashboard_channels.ChannelCatalog] = []
    for group_provs in _decoder_provider_groups(plugin_host):
        specs = inputs.collect_decoder_specs(group_provs)
        if specs:
            candidates.append(_make_catalog(specs))
    candidates.append(_make_catalog(inputs.demo_specs))
    return tuple(candidates)


def _parse_persisted_primary_source(raw: str) -> PrimarySource | None:
    if raw == "builtin_demo":
        return PrimarySource("builtin_demo", "builtin_demo")
    if raw == "none":
        return PrimarySource("none", "")
    if raw == "can_decoder":
        return PrimarySource("can_decoder", "")
    if raw.startswith("can_decoder:"):
        return PrimarySource("can_decoder", raw.removeprefix("can_decoder:"))
    return None


def resolve_initial_primary_source(
    settings: dashboard_settings.Settings,
    plugin_host: PluginHost,
) -> PrimarySource:
    """Resolve initial non-replay ``PrimarySource`` without persisting to disk."""
    raw = dashboard_settings.normalize_catalog_source(getattr(settings, "catalog_source", ""))
    parsed = _parse_persisted_primary_source(raw)
    if parsed is not None:
        return parsed
    active_pid = str(getattr(settings, "active_preset_id", "") or "").strip()
    if (
        settings.workspace is not None
        and active_pid
        and (active_pid != dashboard_presets.BUILTIN_PRESET_ID)
    ):
        inferred = infer_primary_source_for_plugin_preset_id(plugin_host, active_pid)
        if inferred is not None:
            return inferred
    return PrimarySource("builtin_demo", "builtin_demo")


def can_decoder_scope_for_demo_provider(
    plugin_host: PluginHost,
    provider: DemoSourceProvider,
    resolved_id: str,
) -> str:
    sid = str(resolved_id or getattr(provider, "source_id", "") or "").strip().lower()
    if sid:
        for rec in plugin_host.statuses():
            if rec.state == "loaded" and sid in rec.owned_capabilities.get("demo_source", ()):
                return f"plugin:{rec.plugin_id}"
    raw_did = getattr(provider, "decoder_id", None)
    if isinstance(raw_did, str) and raw_did.strip():
        return f"decoder:{raw_did.strip().lower()}"
    return ""


def scoped_can_decoders(plugin_host: PluginHost, identity: str) -> tuple[object, ...]:
    providers = plugin_host.can_decoders.providers()
    if not providers:
        return ()
    ident = str(identity or "").strip().lower()
    if not ident:
        return providers
    if ident.startswith("plugin:"):
        plugin_id = ident.removeprefix("plugin:").strip()
        rec = plugin_host.status(plugin_id)
        if rec is None or rec.state != "loaded":
            return ()
        owned = {
            d.strip().lower() for d in rec.owned_capabilities.get("can_decoder", ()) if d.strip()
        }
        return tuple(
            p for p in providers if str(getattr(p, "decoder_id", "") or "").strip().lower() in owned
        )
    if ident.startswith("decoder:"):
        target_did = ident.removeprefix("decoder:").strip()
        return tuple(
            p
            for p in providers
            if str(getattr(p, "decoder_id", "") or "").strip().lower() == target_did
        )
    return providers


def replay_frame_decoders(
    plugin_host: PluginHost,
    matched: tuple[str, ...] | None,
    live_active: tuple[str, ...],
) -> tuple[object, ...]:
    providers = plugin_host.can_decoders.providers()
    if not providers:
        return ()
    if bool(matched) or bool(live_active):
        allowed = set(matched or ()) | set(live_active)
        return tuple(
            p
            for p in providers
            if str(getattr(p, "decoder_id", "") or "").strip().lower() in allowed
        )
    return providers if matched is None else ()


def resolve_catalog_speed_candidates(
    catalog: dashboard_channels.ChannelCatalog | None,
) -> tuple[tuple[str, float], ...]:
    """Return priority-ordered ``(key, kmh_factor)`` speed candidates from ``catalog``."""
    if catalog is None:
        return ()
    semantic_matches: list[tuple[int, int, dashboard_channels.ChannelSpec]] = []
    for idx, spec in enumerate(catalog):
        if any(str(tag).strip().lower() == "vehicle_speed" for tag in spec.semantics):
            semantic_matches.append((int(spec.semantic_priority), idx, spec))
    ordered: list[dashboard_channels.ChannelSpec] = []
    if semantic_matches:
        semantic_matches.sort(key=lambda item: (item[0], item[1]))
        ordered.extend(spec for _prio, _idx, spec in semantic_matches)
    for fallback_key in ("vehicle_speed_kmh", "speed_kmh"):
        fb = catalog.get(fallback_key)
        if fb is not None:
            ordered.append(fb)
    candidates: list[tuple[str, float]] = []
    seen: set[str] = set()
    for spec in ordered:
        if spec.key in seen:
            continue
        seen.add(spec.key)
        base_u = dashboard_units.normalize_unit_key(spec.base_unit or spec.unit)
        candidates.append((spec.key, 1.609344 if base_u == "mph" else 1.0))
    return tuple(candidates)


def resolve_catalog_speed_channel(
    catalog: dashboard_channels.ChannelCatalog | None,
) -> tuple[str | None, str]:
    candidates = resolve_catalog_speed_candidates(catalog)
    if not candidates:
        return None, "km/h"
    key, factor = candidates[0]
    return key, ("mph" if factor > 1.0 else "km/h")
