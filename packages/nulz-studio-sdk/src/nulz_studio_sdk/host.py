"""Versioned PluginHost with built-in/external discovery, split core/UI loading, and isolation."""

from __future__ import annotations

import os
from pathlib import Path
from typing import TYPE_CHECKING, Any

from nulz_telemetry.dynamic import DynamicWatchRegistry

from nulz_studio_sdk.api import (
    PLUGIN_API_VERSION,
    AxisBindingRegistry,
    CanFrameDecoderRegistry,
    ChecksumRegistry,
    DemoSourceRegistry,
    DiagnosticsRegistry,
    DynoPresetRegistry,
    EventRuleRegistry,
    FlashRegistry,
    LiveTuningRegistry,
    LogParamAliasRegistry,
    McpExtensionRegistry,
    PluginManifest,
    PresetRegistry,
    ProtocolRegistry,
    RomFormatRegistry,
    ServiceActionRegistry,
    TransportRegistry,
    is_api_compatible,
    load_data_pack_manifest,
    parse_api_version,
)
from nulz_studio_sdk.extensions import (
    DockRegistry,
    MenuRegistry,
    SettingsSectionRegistry,
    StatusPillRegistry,
    ToolBarRegistry,
    WidgetRegistry,
    default_dock_registry,
    default_widget_registry,
)
from nulz_studio_sdk.host_context import (
    CORE_PLUGIN_ID,
    PluginContext,
    PluginRecord,
    PluginState,
    UiPluginContext,
    _ScopedOwnership,
)
from nulz_studio_sdk.host_context import CoreLoadSpec as _CoreLoadSpec
from nulz_studio_sdk.host_context import build_duplicate_record as _build_duplicate_record
from nulz_studio_sdk.host_context import copy_settings_mapping as _copy_settings_mapping
from nulz_studio_sdk.host_context import is_plugin_disabled as _is_plugin_disabled
from nulz_studio_sdk.host_context import record_key as _record_key
from nulz_studio_sdk.host_discovery import (
    collect_bundled_rom_definition_paths,
    collect_bundled_rom_definition_sources,
    discover_plugin_bundled_rom_defs,
    load_dir_plugin,
    load_entry_point_plugins,
    load_plugin_dir_item,
    load_ui_plugins,
    load_zip_plugin,
)
from nulz_studio_sdk.host_loader import (
    _MAX_MANIFEST_BYTES,  # noqa: F401
    _MAX_ZIP_MEMBERS,  # noqa: F401
    _MAX_ZIP_TOTAL_BYTES,  # noqa: F401
    _assert_no_symlinks_in_dir,  # noqa: F401
    _clear_module_prefix,  # noqa: F401
    _clear_zip_import_cache,  # noqa: F401
    _load_entrypoint_from_dir,  # noqa: F401
    _load_entrypoint_from_zip,  # noqa: F401
    _load_py_file,  # noqa: F401
    _materialize_plugin,
    _parse_entrypoint,  # noqa: F401
    _purge_plugin_import_caches,
    _read_zip_manifest_bytes,  # noqa: F401
    _restore_sys_modules,  # noqa: F401
    _snapshot_and_clear_module_prefix,  # noqa: F401
    _unique_mod_name,  # noqa: F401
    _validate_manifest_toml,  # noqa: F401
    _validate_zip_members,  # noqa: F401
)
from nulz_studio_sdk.log_formats import LogFormatRegistry

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable, Mapping, Sequence

    from nulz_studio_sdk.data_pack import DataPackManifest
    from nulz_studio_sdk.rom_supersession import PluginRomDefSource
else:
    from collections.abc import Mapping

DEFAULT_ENTRY_POINT_GROUP = "nulz.plugins"


class PluginHost:
    """Versioned plugin host orchestrating built-in and external workbench plugins.

    Strict invariants:
    - Toolkit-free: ``load_core()`` never imports PySide6 or invokes ``register_ui()``.
    - 1-plugin -> N-capabilities ownership tracked per plugin for clean rollback.
    - Failure isolation: a broken or API-incompatible plugin never breaks core boot
      or other plugins; partial registrations are rolled back atomically.
    """

    def __init__(  # noqa: PLR0913
        self,
        *,
        api_version: str = PLUGIN_API_VERSION,
        entry_point_group: str = DEFAULT_ENTRY_POINT_GROUP,
        transports: TransportRegistry | None = None,
        protocols: ProtocolRegistry | None = None,
        rom_formats: RomFormatRegistry | None = None,
        checksums: ChecksumRegistry | None = None,
        log_formats: LogFormatRegistry | None = None,
        diagnostics: DiagnosticsRegistry | None = None,
        service_actions: ServiceActionRegistry | None = None,
        presets: PresetRegistry | None = None,
        event_rules: EventRuleRegistry | None = None,
        axis_bindings: AxisBindingRegistry | None = None,
        mcp_extensions: McpExtensionRegistry | None = None,
        flash_providers: FlashRegistry | None = None,
        live_tuning_providers: LiveTuningRegistry | None = None,
        can_decoders: CanFrameDecoderRegistry | None = None,
        demo_sources: DemoSourceRegistry | None = None,
        dynamic_watch: DynamicWatchRegistry | None = None,
        logparam_aliases: LogParamAliasRegistry | None = None,
        dyno_presets: DynoPresetRegistry | None = None,
        widgets: WidgetRegistry | None = None,
        docks: DockRegistry | None = None,
        menus: MenuRegistry | None = None,
        toolbar_items: ToolBarRegistry | None = None,
        status_pills: StatusPillRegistry | None = None,
        settings_sections: SettingsSectionRegistry | None = None,
        plugin_settings_getter: Callable[[str], Mapping[str, Any]] | None = None,
        plugin_settings_setter: Callable[[str, Mapping[str, Any]], None] | None = None,
    ) -> None:
        parse_api_version(api_version)
        self.api_version = api_version
        self.entry_point_group = entry_point_group

        self.transports = transports if transports is not None else TransportRegistry()
        self.protocols = protocols if protocols is not None else ProtocolRegistry()
        self.rom_formats = rom_formats if rom_formats is not None else RomFormatRegistry()
        self.checksums = checksums if checksums is not None else ChecksumRegistry()
        self.log_formats = log_formats if log_formats is not None else LogFormatRegistry()
        self.diagnostics = diagnostics if diagnostics is not None else DiagnosticsRegistry()
        self.service_actions = (
            service_actions if service_actions is not None else ServiceActionRegistry()
        )
        self.presets = presets if presets is not None else PresetRegistry()
        self.event_rules = event_rules if event_rules is not None else EventRuleRegistry()
        self.axis_bindings = axis_bindings if axis_bindings is not None else AxisBindingRegistry()
        self.mcp_extensions = (
            mcp_extensions if mcp_extensions is not None else McpExtensionRegistry()
        )
        self.flash_providers = flash_providers if flash_providers is not None else FlashRegistry()
        self.live_tuning_providers = (
            live_tuning_providers if live_tuning_providers is not None else LiveTuningRegistry()
        )
        self.can_decoders = can_decoders if can_decoders is not None else CanFrameDecoderRegistry()
        self.demo_sources = demo_sources if demo_sources is not None else DemoSourceRegistry()
        self.dynamic_watch = dynamic_watch if dynamic_watch is not None else DynamicWatchRegistry()
        self.logparam_aliases = (
            logparam_aliases if logparam_aliases is not None else LogParamAliasRegistry()
        )
        self.dyno_presets = dyno_presets if dyno_presets is not None else DynoPresetRegistry()
        self.widgets = widgets if widgets is not None else default_widget_registry()
        self.docks = docks if docks is not None else default_dock_registry()
        self.menus = menus if menus is not None else MenuRegistry()
        self.toolbar_items = toolbar_items if toolbar_items is not None else ToolBarRegistry()
        self.status_pills = status_pills if status_pills is not None else StatusPillRegistry()
        self.settings_sections = (
            settings_sections if settings_sections is not None else SettingsSectionRegistry()
        )

        self._plugin_settings: dict[str, dict[str, Any]] = {}
        self._plugin_settings_getter = plugin_settings_getter
        self._plugin_settings_setter = plugin_settings_setter

        self._builtins: list[tuple[Any, str]] = []
        self._processed_builtins: set[int] = set()
        self._builtin_slot_by_id: dict[str, int] = {}
        self._builtin_manifest_cache: dict[int, PluginManifest] = {}
        self._records: dict[str, PluginRecord] = {}
        self._record_order: list[str] = []
        self._loaded_instances: dict[str, Any] = {}
        self._loaded_origins: dict[str, str] = {}
        self._loaded_mod_prefixes: dict[str, set[str]] = {}
        self._loaded_zip_paths: dict[str, set[str]] = {}
        self._core_ownership: dict[str, _ScopedOwnership] = {}
        self._ui_ownership: dict[str, _ScopedOwnership] = {}
        self._rom_definition_sources: list[tuple[int, str, Path]] = []
        self._rom_def_source_seq: int = 0

    def set_plugin_settings_store(
        self,
        getter: Callable[[str], Mapping[str, Any]] | None,
        setter: Callable[[str, Mapping[str, Any]], None] | None,
    ) -> None:
        """Wire an external persistent per-plugin settings store (e.g. workbench Settings)."""
        self._plugin_settings_getter = getter
        self._plugin_settings_setter = setter

    def get_plugin_settings(self, plugin_id: str) -> dict[str, Any]:
        """Return a shallow copy of persisted settings for ``plugin_id``."""
        pid = _record_key(plugin_id)
        if not pid:
            raise ValueError("plugin_id cannot be empty")
        if callable(self._plugin_settings_getter):
            return _copy_settings_mapping(self._plugin_settings_getter(pid))
        return dict(self._plugin_settings.get(pid, {}))

    def set_plugin_settings(self, plugin_id: str, data: Mapping[str, Any]) -> None:
        """Persist settings mapping for ``plugin_id``."""
        pid = _record_key(plugin_id)
        if not pid:
            raise ValueError("plugin_id cannot be empty")
        if not isinstance(data, Mapping):
            raise TypeError(f"plugin settings must be a Mapping, got {type(data).__name__}")
        copied = dict(data)
        if callable(self._plugin_settings_setter):
            self._plugin_settings_setter(pid, copied)
        else:
            self._plugin_settings[pid] = copied

    def register_builtin(
        self,
        plugin_or_factory: Any,  # noqa: ANN401
        *,
        source: str = "builtin",
    ) -> None:
        """Queue a built-in plugin instance or factory to be loaded on ``load_core()``."""
        self._builtins.append((plugin_or_factory, source))

    def _prune_stale_records_for_source_path(self, keep_key: str, source_path: str) -> None:
        if not source_path:
            return
        for rec_key in list(self._record_order):
            if rec_key == keep_key or rec_key in self._loaded_instances:
                continue
            existing = self._records.get(rec_key)
            if existing is not None and existing.source_path == source_path:
                self._records.pop(rec_key, None)
                if rec_key in self._record_order:
                    self._record_order.remove(rec_key)

    def _record_status(self, record: PluginRecord) -> None:
        key = _record_key(record.plugin_id)
        if record.source_path:
            self._prune_stale_records_for_source_path(key, record.source_path)
        if key not in self._records:
            self._record_order.append(key)
        self._records[key] = record

    def record_status(self, record: PluginRecord) -> PluginRecord:
        self._record_status(record)
        return record

    def is_builtin_plugin(self, plugin_id: str) -> bool:
        return _record_key(plugin_id) in self._builtin_slot_by_id

    def _is_reserved_by_builtin(self, plugin_id: str, *, is_builtin: bool) -> bool:
        return (not is_builtin) and (_record_key(plugin_id) in self._builtin_slot_by_id)

    def _is_slot_occupied(
        self,
        plugin_id: str,
        *,
        source: str,
        source_path: str,
        is_builtin: bool,
    ) -> bool:
        key = _record_key(plugin_id)
        if key in self._loaded_instances or self._is_reserved_by_builtin(
            key, is_builtin=is_builtin
        ):
            return True
        if is_builtin:
            return False
        existing = self._records.get(key)
        if existing is None or existing.state not in ("disabled", "loaded", "incompatible"):
            return False
        if existing.source_path:
            return existing.source_path != source_path and Path(existing.source_path).exists()
        return existing.source != source

    def _purge_unowned_caches(self, mod_prefix: str, zip_path: str) -> None:
        owned_mods: set[str] = set()
        for prefixes in self._loaded_mod_prefixes.values():
            owned_mods.update(prefixes)
        owned_zips: set[str] = set()
        for zps in self._loaded_zip_paths.values():
            owned_zips.update(zps)
        _purge_plugin_import_caches(
            (mod_prefix,) if (mod_prefix and mod_prefix not in owned_mods) else (),
            (zip_path,) if (zip_path and zip_path not in owned_zips) else (),
        )

    def _duplicate_record(
        self,
        pid: str,
        *,
        manifest: PluginManifest | None,
        source: str,
        source_path: str,
    ) -> PluginRecord:
        rec = _build_duplicate_record(
            self._records, pid, manifest=manifest, source=source, source_path=source_path
        )
        self._record_status(rec)
        return rec

    def _check_manifest_gate(
        self,
        manifest: PluginManifest,
        spec: _CoreLoadSpec,
        eff_origin: str,
        *,
        purge_on_reject: bool,
    ) -> PluginRecord | None:
        pid = manifest.plugin_id
        if self._is_slot_occupied(
            pid, source=spec.source, source_path=spec.source_path, is_builtin=spec.is_builtin
        ):
            existing = self._records.get(pid)
            if (
                spec.allow_same_source_idempotent
                and existing is not None
                and pid in self._loaded_instances
                and self._loaded_origins.get(pid) == eff_origin
            ):
                return existing
            if purge_on_reject:
                self._purge_unowned_caches(spec.mod_prefix, spec.zip_path)
            return self._duplicate_record(
                pid, manifest=manifest, source=spec.source, source_path=spec.source_path
            )
        if _is_plugin_disabled(
            manifest, disabled_ids=spec.disabled_ids, enabled_ids=spec.enabled_ids
        ):
            if purge_on_reject:
                self._purge_unowned_caches(spec.mod_prefix, spec.zip_path)
            return self.record_status(
                PluginRecord(
                    plugin_id=pid,
                    manifest=manifest,
                    state="disabled",
                    source=spec.source,
                    source_path=spec.source_path,
                )
            )
        if not is_api_compatible(manifest.api_version, self.api_version):
            if purge_on_reject:
                self._purge_unowned_caches(spec.mod_prefix, spec.zip_path)
            return self.record_status(
                PluginRecord(
                    plugin_id=pid,
                    manifest=manifest,
                    state="incompatible",
                    source=spec.source,
                    error=(
                        f"plugin requires API {manifest.api_version}, "
                        f"host supports {self.api_version}"
                    ),
                    source_path=spec.source_path,
                )
            )
        return None

    def _load_and_validate_instance(
        self,
        loader: Callable[[], Any],
        pre_manifest: PluginManifest | None,
    ) -> tuple[Any, PluginManifest]:
        raw_obj = loader()
        plugin = _materialize_plugin(raw_obj)
        manifest = getattr(plugin, "manifest", None)
        if not isinstance(manifest, PluginManifest):
            raise TypeError("plugin.manifest must be a PluginManifest instance")
        if pre_manifest is not None and manifest.plugin_id != pre_manifest.plugin_id:
            raise ValueError(
                f"plugin.toml id {pre_manifest.plugin_id!r} does not match "
                f"plugin.manifest.plugin_id {manifest.plugin_id!r}"
            )
        return plugin, manifest

    def _find_existing_origin_record(self, eff_origin: str) -> PluginRecord | None:
        for loaded_pid, loaded_origin in self._loaded_origins.items():
            if loaded_origin == eff_origin and loaded_pid in self._loaded_instances:
                existing = self._records.get(loaded_pid)
                if existing is not None:
                    return existing
        return None

    def record_manifest_error(
        self,
        fail_id: str,
        *,
        source: str,
        source_path: str,
        error: str,
    ) -> PluginRecord:
        return self._record_manifest_load_error(
            fail_id,
            _CoreLoadSpec(source=source, fallback_id=fail_id, source_path=source_path),
            error,
        )

    def _record_manifest_load_error(
        self,
        fail_id: str,
        spec: _CoreLoadSpec,
        error: str,
    ) -> PluginRecord:
        fail_key = _record_key(fail_id)
        if self._is_slot_occupied(
            fail_key, source=spec.source, source_path=spec.source_path, is_builtin=spec.is_builtin
        ):
            return self._duplicate_record(
                fail_key,
                manifest=spec.pre_manifest,
                source=spec.source,
                source_path=spec.source_path,
            )
        return self.record_status(
            PluginRecord(
                plugin_id=fail_id,
                manifest=spec.pre_manifest,
                state="failed",
                source=spec.source,
                error=error,
                source_path=spec.source_path,
            )
        )

    def load_core_entry(  # noqa: PLR0913
        self,
        loader: Callable[[], Any],
        *,
        source: str,
        fallback_id: str,
        pre_manifest: PluginManifest | None = None,
        disabled_ids: frozenset[str] = frozenset(),
        enabled_ids: frozenset[str] = frozenset(),
        allow_same_source_idempotent: bool = True,
        origin: str | None = None,
        source_path: str = "",
        mod_prefix: str = "",
        zip_path: str = "",
        is_builtin: bool = False,
    ) -> PluginRecord:
        return self._load_one_core(
            loader,
            _CoreLoadSpec(
                source=source,
                fallback_id=fallback_id,
                pre_manifest=pre_manifest,
                disabled_ids=disabled_ids,
                enabled_ids=enabled_ids,
                allow_same_source_idempotent=allow_same_source_idempotent,
                origin=origin,
                source_path=source_path,
                mod_prefix=mod_prefix,
                zip_path=zip_path,
                is_builtin=is_builtin,
            ),
        )

    def _load_one_core(
        self,
        loader: Callable[[], Any],
        spec: _CoreLoadSpec,
    ) -> PluginRecord:
        eff_origin = spec.origin if spec.origin is not None else spec.source
        if spec.allow_same_source_idempotent:
            existing = self._find_existing_origin_record(eff_origin)
            if existing is not None:
                return existing

        if spec.pre_manifest is not None:
            gated = self._check_manifest_gate(
                spec.pre_manifest, spec, eff_origin, purge_on_reject=False
            )
            if gated is not None:
                return gated

        try:
            plugin, manifest = self._load_and_validate_instance(loader, spec.pre_manifest)
        except Exception as exc:  # noqa: BLE001
            self._purge_unowned_caches(spec.mod_prefix, spec.zip_path)
            fail_id = spec.pre_manifest.plugin_id if spec.pre_manifest else spec.fallback_id
            return self._record_manifest_load_error(fail_id, spec, str(exc))

        gated = self._check_manifest_gate(manifest, spec, eff_origin, purge_on_reject=True)
        if gated is not None:
            return gated

        pid = manifest.plugin_id
        ownership = _ScopedOwnership()
        ctx = PluginContext(self, pid, ownership, source_path=spec.source_path)
        try:
            plugin.register_core(ctx)
        except Exception as exc:  # noqa: BLE001
            ownership.rollback()
            self._purge_unowned_caches(spec.mod_prefix, spec.zip_path)
            return self.record_status(
                PluginRecord(
                    plugin_id=pid,
                    manifest=manifest,
                    state="failed",
                    source=spec.source,
                    error=str(exc),
                    source_path=spec.source_path,
                )
            )

        self._loaded_instances[pid] = plugin
        self._loaded_origins[pid] = eff_origin
        self._core_ownership[pid] = ownership
        if spec.mod_prefix:
            self._loaded_mod_prefixes.setdefault(pid, set()).add(spec.mod_prefix)
        if spec.zip_path:
            self._loaded_zip_paths.setdefault(pid, set()).add(spec.zip_path)
        return self.record_status(
            PluginRecord(
                plugin_id=pid,
                manifest=manifest,
                state="loaded",
                source=spec.source,
                owned_capabilities=ownership.summary(),
                source_path=spec.source_path,
            )
        )

    def _load_builtins(
        self,
        disabled: frozenset[str],
        enabled: frozenset[str],
    ) -> list[PluginRecord]:
        results: list[PluginRecord] = []
        for idx, (entry, source) in enumerate(self._builtins):
            if idx in self._processed_builtins:
                continue
            cached_manifest = self._builtin_manifest_cache.get(idx)
            if cached_manifest is None:
                direct_manifest = getattr(entry, "manifest", None)
                if isinstance(direct_manifest, PluginManifest):
                    cached_manifest = direct_manifest
            rec = self._load_one_core(
                lambda e=entry: e,
                _CoreLoadSpec(
                    source=source,
                    fallback_id=f"builtin-{idx}",
                    pre_manifest=cached_manifest,
                    disabled_ids=disabled,
                    enabled_ids=enabled,
                    allow_same_source_idempotent=False,
                    is_builtin=True,
                ),
            )
            if rec.state != "disabled":
                self._processed_builtins.add(idx)
            if rec.manifest is not None:
                self._builtin_manifest_cache[idx] = rec.manifest
            self._builtin_slot_by_id[_record_key(rec.plugin_id)] = idx
            results.append(rec)
        return results

    def load_core(
        self,
        *,
        include_entry_points: bool = True,
        plugin_dirs: Sequence[Path | str] = (),
        disabled_ids: Iterable[str] = (),
        enabled_ids: Iterable[str] = (),
        entry_point_group: str | None = None,
    ) -> tuple[PluginRecord, ...]:
        """Discover and load built-in and external core plugins (strictly toolkit-free)."""
        disabled = frozenset(str(pid).strip().lower() for pid in disabled_ids if str(pid).strip())
        enabled = frozenset(str(pid).strip().lower() for pid in enabled_ids if str(pid).strip())
        results = self._load_builtins(disabled, enabled)
        effective_group = self.entry_point_group if entry_point_group is None else entry_point_group
        if include_entry_points and effective_group:
            results.extend(load_entry_point_plugins(self, effective_group, disabled, enabled))
        for raw_dir in plugin_dirs:
            root = Path(raw_dir)
            if not root.is_dir():
                continue
            for item in sorted(root.iterdir(), key=lambda p: p.name.lower()):
                rec = load_plugin_dir_item(self, item, disabled, enabled)
                if rec is not None:
                    results.append(rec)
        return tuple(results)

    def _load_dir_plugin(
        self,
        plugin_dir: Path,
        *,
        disabled: frozenset[str],
        enabled: frozenset[str] = frozenset(),
    ) -> PluginRecord:
        return load_dir_plugin(self, plugin_dir, disabled=disabled, enabled=enabled)

    def _load_zip_plugin(
        self,
        zip_path: Path,
        *,
        disabled: frozenset[str],
        enabled: frozenset[str] = frozenset(),
    ) -> PluginRecord:
        return load_zip_plugin(self, zip_path, disabled=disabled, enabled=enabled)

    def iter_ui_load_candidates(self) -> list[tuple[str, Any, PluginRecord]]:
        candidates: list[tuple[str, Any, PluginRecord]] = []
        for pid in list(self._record_order):
            plugin = self._loaded_instances.get(pid)
            rec = self._records.get(pid)
            if (
                plugin is not None
                and rec is not None
                and rec.state == "loaded"
                and not rec.ui_loaded
            ):
                candidates.append((pid, plugin, rec))
        return candidates

    def finalize_ui_load(
        self,
        pid: str,
        rec: PluginRecord,
        ui_own: _ScopedOwnership,
        merged_caps: dict[str, tuple[str, ...]],
    ) -> PluginRecord:
        self._ui_ownership[pid] = ui_own
        return self.record_status(
            PluginRecord(
                plugin_id=rec.plugin_id,
                manifest=rec.manifest,
                state=rec.state,
                source=rec.source,
                error=rec.error,
                ui_loaded=True,
                ui_error="",
                owned_capabilities=merged_caps,
                source_path=rec.source_path,
            )
        )

    def load_ui(
        self,
        window: Any,  # noqa: ANN401
    ) -> tuple[PluginRecord, ...]:
        """Invoke optional ``register_ui(ctx)`` on every core-loaded plugin with isolation."""
        return load_ui_plugins(self, window)

    def unload_plugin(self, plugin_id: str) -> bool:
        """Unregister all UI and core capabilities owned by ``plugin_id``."""
        pid = plugin_id.strip().lower()
        if pid not in self._loaded_instances:
            return False
        ui_own = self._ui_ownership.pop(pid, None)
        if ui_own is not None:
            ui_own.rollback()
        core_own = self._core_ownership.pop(pid, None)
        if core_own is not None:
            core_own.rollback()
        self._loaded_instances.pop(pid, None)
        self._loaded_origins.pop(pid, None)
        _purge_plugin_import_caches(
            self._loaded_mod_prefixes.pop(pid, ()),
            self._loaded_zip_paths.pop(pid, ()),
        )
        slot_idx = self._builtin_slot_by_id.get(pid)
        if slot_idx is not None:
            self._processed_builtins.discard(slot_idx)
        rec = self._records.get(pid)
        if rec is not None:
            self._record_status(
                PluginRecord(
                    plugin_id=rec.plugin_id,
                    manifest=rec.manifest,
                    state="disabled",
                    source=rec.source,
                    owned_capabilities={},
                    source_path=rec.source_path,
                )
            )
        return True

    def forget_plugin(self, plugin_id: str) -> bool:
        """Unload (if active) and remove status tracking for an uninstalled external plugin."""
        pid = _record_key(plugin_id)
        if pid in self._builtin_slot_by_id:
            return False
        self.unload_plugin(pid)
        _purge_plugin_import_caches(
            self._loaded_mod_prefixes.pop(pid, ()),
            self._loaded_zip_paths.pop(pid, ()),
        )
        existed = pid in self._records
        self._records.pop(pid, None)
        if pid in self._record_order:
            self._record_order.remove(pid)
        return existed

    def statuses(self) -> tuple[PluginRecord, ...]:
        return tuple(self._records[k] for k in self._record_order if k in self._records)

    def status(self, plugin_id: str) -> PluginRecord | None:
        return self._records.get(_record_key(plugin_id))

    def loaded_plugin_ids(self) -> tuple[str, ...]:
        return tuple(
            pid
            for pid in self._record_order
            if pid in self._loaded_instances
            and self._records.get(pid) is not None
            and self._records[pid].state == "loaded"
        )

    def get_plugin(self, plugin_id: str) -> Any | None:  # noqa: ANN401
        return self._loaded_instances.get(plugin_id.strip().lower())

    def register_rom_definition_source(self, plugin_id: str, path: Path) -> int:
        pid = _record_key(plugin_id)
        norm = os.path.normcase(str(path))
        for _eid, existing_pid, existing_path in self._rom_definition_sources:
            if existing_pid == pid and os.path.normcase(str(existing_path)) == norm:
                raise ValueError(
                    f"ROM definition source {str(path)!r} is already registered by {pid!r}"
                )
        self._rom_def_source_seq += 1
        eid = self._rom_def_source_seq
        self._rom_definition_sources.append((eid, pid, path))
        return eid

    def unregister_rom_definition_source(self, entry_id: int) -> None:
        self._rom_definition_sources = [
            item for item in self._rom_definition_sources if item[0] != entry_id
        ]

    def rom_definition_source_count(self) -> int:
        return len(self._rom_definition_sources)

    def _register_rom_definition_source(self, plugin_id: str, path: Path) -> int:
        return self.register_rom_definition_source(plugin_id, path)

    def _unregister_rom_definition_source(self, entry_id: int) -> None:
        self.unregister_rom_definition_source(entry_id)

    def _discover_plugin_bundled_rom_defs(self, source_path: Path) -> tuple[Path, ...]:
        return discover_plugin_bundled_rom_defs(source_path, self.rom_formats)

    def bundled_rom_definition_paths(self) -> tuple[Path, ...]:
        """Return ordered, deduplicated ROM definition paths bundled by loaded plugins."""
        return collect_bundled_rom_definition_paths(
            self._record_order,
            self._records,
            set(self._loaded_instances),
            self._rom_definition_sources,
            self.rom_formats,
        )

    def get_plugin_data_pack(self, plugin_id: str) -> DataPackManifest | None:
        """Load the validated ``data/pack.toml`` manifest for a discovered plugin, if present."""
        rec = self._records.get(_record_key(plugin_id))
        if rec is None or not rec.source_path:
            return None
        return load_data_pack_manifest(rec.source_path, strict_assets=True)

    def rom_definition_source_metadata(self) -> tuple[PluginRomDefSource, ...]:
        """Return plugin ownership metadata for bundled and registered ROM definitions."""
        return collect_bundled_rom_definition_sources(
            self._record_order,
            self._records,
            set(self._loaded_instances),
            self._rom_definition_sources,
            self.rom_formats,
        )


__all__ = [
    "CORE_PLUGIN_ID",
    "DEFAULT_ENTRY_POINT_GROUP",
    "PluginContext",
    "PluginHost",
    "PluginRecord",
    "PluginState",
    "UiPluginContext",
]
