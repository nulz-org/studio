"""Catalog, workspace runtime, settings, presets, and display-unit helpers for controller."""

from __future__ import annotations

import math
from collections import deque
from collections.abc import Mapping
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Any

from nulz import channels as dashboard_channels
from nulz import presets as dashboard_presets
from nulz import road_dyno as dashboard_dyno
from nulz import settings as dashboard_settings
from nulz import units as dashboard_units
from nulz import virtuals as dashboard_virtuals
from nulz import workspace as dashboard_workspace
from nulz._controller_host import _ControllerHost
from nulz.acceleration import DEFAULT_RANGES
from nulz.controller_types import HERO_HISTORY_LIMIT, RUN_METRICS
from nulz.events import EVENT_KINDS, EventDetector
from nulz.inbox import Origin
from nulz.model import _finite
from nulz.recording import FieldBinding, build_bindings
from nulz.runtime import AsyncSettingsWriter
from nulz.telemetry import (
    ChannelDef,
    channel_def_to_spec,
    telemetry_def_channel_specs,
)

if TYPE_CHECKING:
    from collections.abc import Iterable, Sequence

    from nulz.protocols import ProtocolParameter
    from nulz.transport import ExternalChannelDef


@dataclass(frozen=True)
class _PluginChannelMeta:
    """Cached plugin channel descriptions, aliases, and CAN decoder specs."""

    descriptions: dict[str, str]
    aliases: dict[str, str]
    decoder_channels: tuple[dashboard_channels.ChannelSpec, ...]
    descriptions_sig: tuple[tuple[str, str], ...]
    aliases_sig: tuple[tuple[str, str], ...]


def _same_identities(left: tuple[object, ...], right: tuple[object, ...]) -> bool:
    return len(left) == len(right) and all(a is b for a, b in zip(left, right, strict=True))


def _spec_from_decoder_item(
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


class _ControllerCatalogMixin(_ControllerHost):
    """Settings persistence, workspace/catalog projection, and metric display helpers."""

    def _bind_plugin_settings_store(self) -> None:
        def _get(plugin_id: str) -> dict[str, Any]:
            current = self.settings.plugin_settings.get(plugin_id, {})
            return dict(current)

        def _set(plugin_id: str, data: Mapping[str, Any]) -> None:
            merged = dict(self.settings.plugin_settings)
            merged[plugin_id] = dict(data)
            cleaned = dashboard_settings.normalize_plugin_settings(merged)
            self.store_settings(plugin_settings=cleaned)

        self.plugin_host.set_plugin_settings_store(_get, _set)

    def _plugin_channel_descriptions(self) -> dict[str, str]:
        out: dict[str, str] = {}
        for provider in self.plugin_host.presets.providers():
            try:
                out.update(provider.channel_descriptions())
            except Exception:
                self.log.debug("plugin channel_descriptions() failed", exc_info=True)
        return out

    def _plugin_channel_aliases(self) -> dict[str, str]:
        out: dict[str, str] = {}
        for provider in self.plugin_host.presets.providers():
            try:
                out.update(provider.channel_aliases())
            except Exception:
                self.log.debug("plugin channel_aliases() failed", exc_info=True)
        return out

    def dyno_presets(self) -> dict[str, dashboard_dyno.VehicleDynoProfile]:
        """Return merged built-in generic and plugin-registered Road Dyno presets."""
        merged = dict(dashboard_dyno.VEHICLE_DYNO_PRESETS)
        merged.update(self.plugin_host.dyno_presets.all())
        return merged

    def all_presets(self) -> tuple[dashboard_workspace.SessionPreset, ...]:
        """Return built-in, plugin-registered, and user-saved session presets."""
        seen: set[str] = set()
        out: list[dashboard_workspace.SessionPreset] = []
        for preset in (
            *dashboard_presets.builtin_presets(),
            *self.plugin_host.presets.all_presets(),
            *self.settings.presets,
        ):
            if preset.id in seen:
                continue
            seen.add(preset.id)
            out.append(preset)
        return tuple(out)

    def event_kinds(self) -> tuple[str, ...]:
        """Return core event kinds plus any custom kinds registered by plugins."""
        kinds = list(EVENT_KINDS)
        for kind in self.plugin_host.event_rules.event_kinds():
            if kind and kind not in kinds:
                kinds.append(kind)
        return tuple(kinds)

    def _ensure_settings_writer(self) -> AsyncSettingsWriter:
        if self._settings_writer is None:
            self._next_instance_id += 1
            origin = Origin("settings", self._next_instance_id)
            port = self.inbox.producer(origin)
            self._pending_resources.add(origin)
            self._settings_writer = AsyncSettingsWriter(port, clock=self.clock.monotonic)
        return self._settings_writer

    def store_settings(self, **changes: Any) -> OSError | None:  # noqa: ANN401
        """Adopt changed settings and persist asynchronously when a file is configured."""
        prev_unit_sys = getattr(self.settings, "unit_system", dashboard_units.DEFAULT_UNIT_SYSTEM)
        prev_ch_units = dict(getattr(self.settings, "channel_units", {}) or {})
        self.settings = replace(self.settings, **changes)
        new_unit_sys = getattr(self.settings, "unit_system", dashboard_units.DEFAULT_UNIT_SYSTEM)
        unit_sys_changed = new_unit_sys != prev_unit_sys
        units_changed = (
            unit_sys_changed
            or dict(getattr(self.settings, "channel_units", {}) or {}) != prev_ch_units
        )
        if unit_sys_changed:
            self._refresh_logger_xml_units()
        if units_changed:
            self.hero_history.clear()
            self.data_epoch += 1
        if "workspace" in changes or "plugin_settings" in changes or units_changed:
            self.sync_workspace_runtime(refresh_plugin_metadata=("plugin_settings" in changes))
        if self.settings_path is None:
            return None
        self._ensure_settings_writer().submit(self.settings_path, self.settings)
        return None

    def flush_settings(self, timeout: float = 2.0) -> bool:
        """Wait for any queued settings.json write to finish on disk."""
        writer = self._settings_writer
        if writer is None:
            return True
        return writer.wait_idle(timeout=timeout)

    def _collect_decoder_specs(
        self,
        decoder: object,
        extra_desc: Mapping[str, str],
        extra_aliases: Mapping[str, str],
    ) -> list[dashboard_channels.ChannelSpec]:
        did = getattr(decoder, "decoder_id", type(decoder).__name__)
        tdef = getattr(decoder, "telemetry_def", None)
        if tdef is not None and hasattr(tdef, "all_channel_defs"):
            try:
                decoder_specs = telemetry_def_channel_specs(tdef, source="telemetry")
            except Exception:
                self.log.exception("failed to project TelemetryDef channels from decoder %s", did)
                return []
            return [
                replace(spec, description=extra_text)
                if not spec.description
                and (extra_text := extra_desc.get(spec.key)) is not None
                and extra_text
                else spec
                for spec in decoder_specs
            ]

        raw_items: tuple[object, ...] = ()
        for attr_name in ("channel_defs", "supported_parameters"):
            hook = getattr(decoder, attr_name, None)
            if callable(hook):
                try:
                    raw_items = tuple(hook() or ())
                except Exception:
                    self.log.exception("failed to query %s() from decoder %s", attr_name, did)
                    raw_items = ()
                break
        result: list[dashboard_channels.ChannelSpec] = []
        for item in raw_items:
            spec = _spec_from_decoder_item(item, extra_desc, extra_aliases)
            if spec is not None and spec.key:
                result.append(spec)
        return result

    def _can_decoder_channels(
        self,
        *,
        extra_desc: Mapping[str, str] | None = None,
        extra_aliases: Mapping[str, str] | None = None,
    ) -> tuple[dashboard_channels.ChannelSpec, ...]:
        """Collect ``ChannelSpec`` descriptors from registered CAN frame decoders."""
        desc = self._plugin_channel_descriptions() if extra_desc is None else extra_desc
        aliases = self._plugin_channel_aliases() if extra_aliases is None else extra_aliases
        specs: list[dashboard_channels.ChannelSpec] = []
        seen: set[str] = set()
        for decoder in self.plugin_host.can_decoders.providers():
            for spec in self._collect_decoder_specs(decoder, desc, aliases):
                if spec.key not in seen:
                    seen.add(spec.key)
                    specs.append(spec)
        return tuple(specs)

    def _on_plugin_unloading(self, plugin_id: str) -> None:
        self.watch_manager.on_plugin_unloading(plugin_id)
        self._plugin_channel_meta_cache = None

    def _plugin_channel_metadata(self, *, force_refresh: bool = False) -> _PluginChannelMeta:
        preset_providers = self.plugin_host.presets.providers()
        decoders = self.plugin_host.can_decoders.providers()
        telemetry_defs = tuple(getattr(d, "telemetry_def", None) for d in decoders)
        cached = getattr(self, "_plugin_channel_meta_cache", None)
        if (
            not force_refresh
            and isinstance(cached, tuple)
            and len(cached) == 5
            and cached[0] is self.plugin_host
            and _same_identities(cached[1], preset_providers)
            and _same_identities(cached[2], decoders)
            and _same_identities(cached[3], telemetry_defs)
            and isinstance(cached[4], _PluginChannelMeta)
        ):
            return cached[4]
        extra_desc = self._plugin_channel_descriptions()
        extra_aliases = self._plugin_channel_aliases()
        decoder_channels = self._can_decoder_channels(
            extra_desc=extra_desc,
            extra_aliases=extra_aliases,
        )
        meta = _PluginChannelMeta(
            descriptions=extra_desc,
            aliases=extra_aliases,
            decoder_channels=decoder_channels,
            descriptions_sig=tuple(sorted(extra_desc.items())),
            aliases_sig=tuple(sorted(extra_aliases.items())),
        )
        self._plugin_channel_meta_cache = (
            self.plugin_host,
            preset_providers,
            decoders,
            telemetry_defs,
            meta,
        )
        return meta

    def _filtered_protocol_channels(
        self,
        *,
        include_replay: bool,
        include_live_sessions: bool,
    ) -> tuple[ProtocolParameter, ...]:
        if include_replay and include_live_sessions:
            return tuple(self._protocol_channel_defs.values())
        include_offline = not (
            include_live_sessions and self._has_active_initialized_protocol_session()
        )
        merged: dict[str, ProtocolParameter] = (
            dict(self._logger_xml_channel_defs) if include_offline else {}
        )
        for tap_defs in self._static_protocol_channel_defs.values():
            merged.update(tap_defs)
        if include_replay:
            merged.update(self._replay_channel_defs)
        if include_live_sessions:
            with self._protocol_sessions_lock:
                session_items = tuple(self._protocol_sessions.items())
            for other_sid, (other_sess, _ev, _th, _p, _orig) in session_items:
                for ch in other_sess.channel_defs():
                    merged[ch.key] = ch
                for k in self._protocol_keys.get(other_sid, ()):
                    if k not in merged and k in self._protocol_channel_defs:
                        merged[k] = self._protocol_channel_defs[k]
        return tuple(merged.values())

    def base_catalog(
        self,
        *,
        include_replay: bool = True,
        include_live_sessions: bool = True,
    ) -> dashboard_channels.ChannelCatalog:
        """Build the non-virtual base catalog of core, plugin, external, and protocol channels."""
        plugin_meta = self._plugin_channel_metadata()
        plugin_lps = self.plugin_host.logparam_aliases.all()
        base_cat = dashboard_channels.ChannelCatalog.default(
            extra_descriptions=plugin_meta.descriptions,
            extra_aliases=plugin_meta.aliases,
            extra_logparams=plugin_lps,
        )
        if plugin_meta.decoder_channels:
            base_cat = base_cat.with_channels(plugin_meta.decoder_channels)
        watch_channels = (
            self.watch_manager.active_channel_specs()
            if include_live_sessions and hasattr(self, "watch_manager")
            else ()
        )
        if watch_channels:
            base_cat = base_cat.with_channels(watch_channels)
        ext_channels = tuple(self._external_channel_defs.values())
        proto_channels = self._filtered_protocol_channels(
            include_replay=include_replay,
            include_live_sessions=include_live_sessions,
        )
        if ext_channels:
            base_cat = base_cat.with_external_channels(ext_channels)
        if proto_channels:
            base_cat = base_cat.with_protocol_channels(proto_channels)
        if plugin_lps:
            base_cat = base_cat.with_logparam_aliases(plugin_lps)
        if include_replay and self._replay_logparam_aliases:
            base_cat = base_cat.with_logparam_aliases(self._replay_logparam_aliases)
        return base_cat

    def _active_watch_keys(self) -> frozenset[str]:
        """Return currently subscribed or live-decoded ``watch:*`` channel keys."""
        if hasattr(self, "watch_manager"):
            self.watch_manager.drain_pending_model_purge()
            active_specs = self.watch_manager.active_channel_specs()
            if active_specs:
                return frozenset(spec.key for spec in active_specs if spec.key.startswith("watch:"))
        active: set[str] = set()
        if self.player is not None:
            active.update(k for k in self._replay_channel_defs if k.startswith("watch:"))
        model = self.model
        for attr in ("values", "raw", "protocol_values"):
            mapping = getattr(model, attr, None)
            if isinstance(mapping, Mapping):
                for key, val in mapping.items():
                    if isinstance(key, str) and key.startswith("watch:") and _finite(val):
                        active.add(key)
        return frozenset(active)

    def _recording_bindings(
        self,
    ) -> tuple[
        tuple[ExternalChannelDef, ...],
        tuple[ProtocolParameter, ...],
        tuple[FieldBinding, ...],
    ]:
        ext_channels = tuple(self._external_channel_defs.values())
        proto_channels = tuple(self._protocol_channel_defs.values())
        base_cat = self.base_catalog()
        bindings = build_bindings(
            tuple(base_cat),
            external_channels=ext_channels,
            protocol_channels=proto_channels,
            active_watch_keys=self._active_watch_keys(),
        )
        return ext_channels, proto_channels, bindings

    def _csv_recording_channels(
        self,
        base_cat: dashboard_channels.ChannelCatalog,
    ) -> tuple[str, ...]:
        active_watch = self._active_watch_keys()
        return tuple(
            spec.key
            for spec in base_cat
            if spec.numeric and (not spec.key.startswith("watch:") or spec.key in active_watch)
        )

    def sync_workspace_runtime(self, *, refresh_plugin_metadata: bool = False) -> None:
        """Rebuild channel catalog, virtual engine, and custom timer ranges from settings."""
        if hasattr(self, "watch_manager"):
            self.watch_manager.drain_pending_model_purge()
        workspace = dashboard_settings.effective_workspace(
            self.settings,
            preset_registry=self.plugin_host.presets,
        )
        virtuals = workspace.virtuals
        plugin_meta = self._plugin_channel_metadata(force_refresh=refresh_plugin_metadata)
        watch_rev = self.watch_manager.revision if hasattr(self, "watch_manager") else 0
        self._last_watch_runtime_rev = watch_rev
        watch_channels = (
            self.watch_manager.active_channel_specs() if hasattr(self, "watch_manager") else ()
        )
        ext_channels = tuple(self._external_channel_defs.values())
        proto_channels = tuple(self._protocol_channel_defs.values())
        unit_system = dashboard_units.normalize_unit_system(
            getattr(self.settings, "unit_system", dashboard_units.DEFAULT_UNIT_SYSTEM)
        )
        channel_units = dict(getattr(self.settings, "channel_units", {}) or {})
        catalog_sig = (
            virtuals,
            plugin_meta.decoder_channels,
            watch_channels,
            ext_channels,
            proto_channels,
            dict(self._replay_logparam_aliases),
            self.plugin_host.logparam_aliases.all(),
            plugin_meta.descriptions_sig,
            plugin_meta.aliases_sig,
            unit_system,
            channel_units,
        )
        if catalog_sig != getattr(self, "_workspace_catalog_sig", None):
            self._workspace_catalog_sig = catalog_sig
            base_cat = self.base_catalog()
            self.virtual_engine = dashboard_virtuals.VirtualEngine(base_cat, virtuals)
            self.catalog = self.virtual_engine.catalog.with_unit_preferences(
                unit_system=unit_system,
                channel_units=channel_units,
            )
            self._mlg_bindings = build_bindings(
                tuple(base_cat),
                external_channels=ext_channels,
                protocol_channels=proto_channels,
                active_watch_keys=self._active_watch_keys(),
            )
        rules_sig = tuple(self.plugin_host.event_rules.providers())
        if rules_sig != getattr(self, "_event_rules_sig", None):
            self._event_rules_sig = rules_sig
            self._live_event_detector = EventDetector(rule_registry=self.plugin_host.event_rules)
        ranges: list[tuple[float, float]] = list(DEFAULT_RANGES)
        for tab in workspace.tabs:
            for widget in tab.widgets:
                if widget.type == "timers":
                    for tr in dashboard_workspace.sanitize_timer_ranges(
                        widget.options.get("ranges")
                    ):
                        pair = (float(tr.from_kph), float(tr.to_kph))
                        if pair not in ranges:
                            ranges.append(pair)
        self.ensure_timer_ranges(ranges)

    def ensure_timer_ranges(self, ranges: Iterable[tuple[float, float]]) -> bool:
        """Ensure every ``(from_kph, to_kph)`` acceleration range is tracked."""
        current = list(self._timer_ranges)
        changed = False
        for start_kph, end_kph in ranges:
            pair = (float(start_kph), float(end_kph))
            if pair not in current:
                current.append(pair)
                changed = True
        if changed:
            self._timer_ranges = tuple(current)
        drive = getattr(self.model, "drive", None)
        accel = getattr(drive, "acceleration", None)
        model_added = (
            bool(accel.ensure_ranges(self._timer_ranges))
            if accel is not None and hasattr(accel, "ensure_ranges")
            else False
        )
        replay_added = False
        if self.player is not None:
            replay_added = self.player.timeline.ensure_timer_ranges(self._timer_ranges)
        return changed or model_added or replay_added

    def apply_hero_keys(self, keys: Sequence[str]) -> OSError | None:
        normalized = dashboard_settings.normalize_hero(keys, self.hero_catalog)
        error = self.store_settings(hero=normalized)
        self.hero_history = {
            key: self.hero_history.get(key, deque(maxlen=HERO_HISTORY_LIMIT)) for key in normalized
        }
        return error

    def toggle_theme(self) -> tuple[str, OSError | None]:
        name = "day" if self.settings.theme == "dark" else "dark"
        error = self.store_settings(theme=name)
        return name, error

    def set_unit_system(self, unit_system: str) -> OSError | None:
        """Switch global display unit system ('metric' | 'imperial') and refresh catalog."""
        norm = dashboard_units.normalize_unit_system(unit_system)
        if norm == self.settings.unit_system:
            return None
        return self.store_settings(unit_system=norm)

    def set_channel_unit(self, key: str, unit: str | None) -> OSError | None:
        """Override display unit for one channel (or clear when unit is None/empty)."""
        cleaned_key = str(key or "").strip()
        if not cleaned_key:
            return None
        updated = dict(self.settings.channel_units)
        cleaned_unit = str(unit or "").strip()
        if not cleaned_unit:
            if cleaned_key not in updated:
                return None
            del updated[cleaned_key]
        else:
            disp = dashboard_units.display_unit_label(cleaned_unit)
            if updated.get(cleaned_key) == disp:
                return None
            updated[cleaned_key] = disp
        return self.store_settings(channel_units=updated)

    def toggle_timer(self) -> OSError | None:
        return self.store_settings(timer=not self.settings.timer)

    def toggle_record_trc(self) -> tuple[bool, OSError | None]:
        enabled = not self.settings.record_trc
        error = self.store_settings(record_trc=enabled)
        writer = self.bus_recording.writer
        if writer is None or (writer.done.is_set() and writer.error is None):
            self._set_raw_record_status("TRC: idle" if enabled else "TRC: off")
        return enabled, error

    def metric_value(
        self,
        key: str,
        now: float | None = None,
        *,
        convert_units: bool = True,
    ) -> object:
        del now
        if key.startswith("fx:") and self.virtual_engine is not None:
            val: object = (
                self._current_numeric_values().get(key)
                if self.virtual_engine.compiled_for(key) is not None
                else None
            )
        elif key in RUN_METRICS:
            run = self.model.drive.acceleration.run(RUN_METRICS[key])
            val = None if run.last is None else run.last.seconds
        else:
            val = self.model.value(key)
        if (
            convert_units
            and isinstance(val, (int, float))
            and not isinstance(val, bool)
            and math.isfinite(val)
        ):
            conv = self._display_unit_conversion(key)
            if conv is not None:
                return conv.apply(float(val))
        return val

    def convert_display_value(self, key: str, base_value: float) -> float:
        """Convert a canonical base-unit scalar to active display units."""
        fval = float(base_value)
        if not math.isfinite(fval):
            return fval
        conv = self._display_unit_conversion(key)
        return conv.apply(fval) if conv is not None else fval

    def describe_metric(self, key: str) -> str:
        """Return human-readable channel description from presentation or catalog."""
        text = self.presentation.describe(key)
        if text:
            return text
        spec = self.catalog.get(key) if self.catalog is not None else None
        return spec.description if spec is not None and spec.description else ""
