"""Versioned PluginHost with built-in and external discovery, split core/UI loading, and failure isolation."""

from __future__ import annotations

from dataclasses import dataclass, field
import hashlib
import importlib
import importlib.metadata
import importlib.util
import os
from pathlib import Path
import re
import stat
import sys
import tomllib
from types import ModuleType
from typing import Any, Callable, Iterable, Literal, Mapping, Sequence
import zipfile
import zipimport

from nulz.brand import PLUGIN_ENTRYPOINT_GROUP
from nulz.csv_log import LogFormatProvider, LogFormatRegistry
from nulz.extensions import (
    DockRegistry,
    DockSpec,
    MenuContribution,
    MenuRegistry,
    SettingsSectionRegistry,
    SettingsSectionSpec,
    StatusPillRegistry,
    StatusPillSpec,
    ToolBarItemSpec,
    ToolBarRegistry,
    WidgetRegistry,
    WidgetTypeSpec,
    default_dock_registry,
    default_widget_registry,
)
from nulz.telemetry.dynamic import DynamicWatchProvider, DynamicWatchRegistry
from nulz.plugins.api import (
    PLUGIN_API_VERSION,
    AxisBindingRegistry,
    AxisBindingRule,
    CanFrameDecoderProvider,
    CanFrameDecoderRegistry,
    ChecksumProvider,
    ChecksumRegistry,
    DiagnosticsExtensionProvider,
    DiagnosticsRegistry,
    DynoPresetRegistry,
    EventRuleProvider,
    EventRuleRegistry,
    FlashProvider,
    FlashRegistry,
    LiveTuningProvider,
    LiveTuningRegistry,
    LogParamAliasRegistry,
    McpExtensionProvider,
    McpExtensionRegistry,
    PluginManifest,
    PresetProvider,
    PresetRegistry,
    ProtocolProvider,
    ProtocolRegistry,
    RomFormatProvider,
    RomFormatRegistry,
    TransportProvider,
    TransportRegistry,
    VehicleDynoProfile,
    is_api_compatible,
    parse_api_version,
    validate_plugin_id,
)

PluginState = Literal["loaded", "failed", "incompatible", "disabled"]

CORE_PLUGIN_ID = "core.workbench"

_MAX_MANIFEST_BYTES = 256 * 1024
_MAX_ZIP_MEMBERS = 512
_MAX_ZIP_TOTAL_BYTES = 32 * 1024 * 1024


def _is_plugin_disabled(
    manifest: PluginManifest,
    *,
    disabled_ids: frozenset[str],
    enabled_ids: frozenset[str],
) -> bool:
    """Resolve effective enable/disable state for ``manifest``."""
    pid = manifest.plugin_id
    if pid == CORE_PLUGIN_ID:
        return False
    if pid in disabled_ids:
        return True
    if not manifest.default_enabled:
        return pid not in enabled_ids
    return False


def _record_key(plugin_id: str) -> str:
    return plugin_id.strip().lower()


def _assert_no_symlinks_in_dir(root: Path) -> None:
    if root.is_symlink():
        raise ValueError(f"unsafe symlink plugin directory: {root}")
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        base = Path(dirpath)
        for name in (*dirnames, *filenames):
            entry = base / name
            if entry.is_symlink():
                raise ValueError(
                    f"unsafe symlink entry in plugin directory: {entry.relative_to(root)}"
                )


def _snapshot_and_clear_module_prefix(mod_prefix: str) -> list[tuple[str, Any, bool]]:
    if not mod_prefix:
        return []
    dot_prefix = f"{mod_prefix}."
    saved: list[tuple[str, Any, bool]] = []
    for key in [k for k in sys.modules if k == mod_prefix or k.startswith(dot_prefix)]:
        saved.append((key, sys.modules.pop(key, None), True))
    return saved


def _clear_module_prefix(mod_prefix: str) -> None:
    _snapshot_and_clear_module_prefix(mod_prefix)


def _clear_zip_import_cache(zip_path: Path | str) -> None:
    cache = getattr(zipimport, "_zip_directory_cache", None)
    if not isinstance(cache, dict):
        return
    raw = str(zip_path)
    resolved = str(Path(zip_path).resolve())
    targets = {raw, resolved}
    for key in list(cache.keys()):
        if any(
            key == t or key.startswith(f"{t}/") or key.startswith(f"{t}\\")
            for t in targets
        ):
            cache.pop(key, None)


def _purge_plugin_import_caches(
    mod_prefixes: Iterable[str] = (),
    zip_paths: Iterable[str] = (),
) -> None:
    for prefix in mod_prefixes:
        _clear_module_prefix(prefix)
    for zp in zip_paths:
        _clear_zip_import_cache(zp)
    importlib.invalidate_caches()


@dataclass(frozen=True)
class PluginRecord:
    """Immutable status record tracked by ``PluginHost`` for each discovered plugin."""

    plugin_id: str
    manifest: PluginManifest | None
    state: PluginState
    source: str
    error: str = ""
    ui_loaded: bool = False
    ui_error: str = ""
    owned_capabilities: dict[str, tuple[str, ...]] = field(default_factory=dict)
    source_path: str = ""


class _ScopedOwnership:
    """Tracks capability registrations made by one plugin for deterministic rollback."""

    def __init__(self) -> None:
        self._ops: list[tuple[str, Any, Callable[[], None]]] = []

    def track(self, kind: str, key: Any, undo: Callable[[], None]) -> None:
        self._ops.append((kind, key, undo))

    def rollback(self) -> None:
        while self._ops:
            _kind, _key, undo = self._ops.pop()
            try:
                undo()
            except Exception:
                pass

    def summary(self) -> dict[str, tuple[str, ...]]:
        grouped: dict[str, list[str]] = {}
        for kind, key, _undo in self._ops:
            if kind.startswith("_"):
                continue
            grouped.setdefault(kind, []).append(str(key))
        return {k: tuple(v) for k, v in grouped.items()}


class PluginContext:
    """Toolkit-free registration context passed to ``WorkbenchPlugin.register_core(ctx)``."""

    def __init__(
        self,
        host: PluginHost,
        plugin_id: str,
        ownership: _ScopedOwnership,
    ) -> None:
        self._host = host
        self.plugin_id = plugin_id
        self.api_version = host.api_version
        self._own = ownership

    def register_transport(self, provider: TransportProvider) -> None:
        pid = provider.provider_id.strip().lower()
        if not pid:
            raise ValueError("TransportProvider.provider_id cannot be empty")
        if any(p.provider_id.strip().lower() == pid for p in self._host.transports.providers()):
            raise ValueError(f"transport provider {pid!r} is already registered")
        self._host.transports.register(provider)
        self._own.track("transport", pid, lambda: self._host.transports.unregister(pid))

    def register_protocol(self, provider: ProtocolProvider) -> None:
        pid = provider.protocol_id.strip().lower()
        if not pid:
            raise ValueError("ProtocolProvider.protocol_id cannot be empty")
        if any(p.protocol_id.strip().lower() == pid for p in self._host.protocols.providers()):
            raise ValueError(f"protocol provider {pid!r} is already registered")
        self._host.protocols.register(provider)
        self._own.track("protocol", pid, lambda: self._host.protocols.unregister(pid))

    def register_rom_format(self, provider: RomFormatProvider) -> None:
        fid = str(getattr(provider, "format_id", "") or "").strip()
        if not fid:
            raise ValueError("RomFormatProvider.format_id cannot be empty")
        self._host.rom_formats.register(provider, replace=False)
        self._own.track(
            "rom_format",
            provider.format_id,
            lambda: self._host.rom_formats.unregister(provider.format_id),
        )

    def register_rom_definition_source(self, path: Path | str) -> None:
        """Register a bundled ROM definition file, directory, or ``.zip`` archive."""
        raw = str(path or "").strip()
        if not raw or "\x00" in raw:
            raise ValueError("ROM definition source path must be a non-empty path without NUL")
        resolved = Path(raw).expanduser().resolve()
        if not resolved.exists():
            raise ValueError(f"ROM definition source does not exist: {resolved}")
        entry_id = self._host._register_rom_definition_source(self.plugin_id, resolved)
        self._own.track(
            "rom_definition_source",
            str(resolved),
            lambda eid=entry_id: self._host._unregister_rom_definition_source(eid),
        )

    def register_checksum(self, provider: ChecksumProvider) -> None:
        pid = str(getattr(provider, "provider_id", "") or "").strip()
        if not pid:
            raise ValueError("ChecksumProvider.provider_id cannot be empty")
        self._host.checksums.register(provider, replace=False)
        self._own.track(
            "checksum",
            provider.provider_id,
            lambda: self._host.checksums.unregister(provider.provider_id),
        )

    def register_log_format(self, provider: LogFormatProvider) -> None:
        fid = provider.format_id.strip().lower()
        if not fid:
            raise ValueError("LogFormatProvider.format_id cannot be empty")
        if any(p.format_id.strip().lower() == fid for p in self._host.log_formats.all()):
            raise ValueError(f"log format provider {fid!r} is already registered")
        self._host.log_formats.register(provider)
        self._own.track("log_format", fid, lambda: self._host.log_formats.unregister(fid))

    def register_diagnostics(self, provider: DiagnosticsExtensionProvider) -> None:
        pid = provider.provider_id.strip().lower()
        self._host.diagnostics.register(provider, replace=False)
        self._own.track("diagnostics", pid, lambda: self._host.diagnostics.unregister(pid))

    def register_preset(self, provider: PresetProvider) -> None:
        pid = provider.provider_id.strip().lower()
        self._host.presets.register(provider, replace=False)
        self._own.track("preset", pid, lambda: self._host.presets.unregister(pid))

    def register_event_rule(self, provider: EventRuleProvider) -> None:
        pid = provider.provider_id.strip().lower()
        self._host.event_rules.register(provider, replace=False)
        self._own.track("event_rule", pid, lambda: self._host.event_rules.unregister(pid))

    def register_axis_binding(self, rule: AxisBindingRule) -> None:
        rid = rule.rule_id
        self._host.axis_bindings.register(rule, replace=False)
        self._own.track("axis_binding", rid, lambda: self._host.axis_bindings.unregister(rid))

    def register_mcp_extension(self, provider: McpExtensionProvider) -> None:
        eid = provider.extension_id.strip().lower()
        self._host.mcp_extensions.register(provider, replace=False)
        self._own.track("mcp_extension", eid, lambda: self._host.mcp_extensions.unregister(eid))

    def register_flash(self, provider: FlashProvider) -> None:
        pid = provider.provider_id.strip().lower()
        self._host.flash_providers.register(provider, replace=False)
        self._own.track("flash", pid, lambda: self._host.flash_providers.unregister(pid))

    def register_live_tuning(self, provider: LiveTuningProvider) -> None:
        pid = provider.provider_id.strip().lower()
        self._host.live_tuning_providers.register(provider, replace=False)
        self._own.track(
            "live_tuning", pid, lambda: self._host.live_tuning_providers.unregister(pid)
        )

    def register_can_decoder(self, provider: CanFrameDecoderProvider) -> None:
        did = str(getattr(provider, "decoder_id", "") or "").strip().lower()
        if not did:
            raise ValueError("CanFrameDecoderProvider.decoder_id cannot be empty")
        self._host.can_decoders.register(provider, replace=False)
        self._own.track(
            "can_decoder", did, lambda d=did: self._host.can_decoders.unregister(d)
        )

    def register_dynamic_watch(self, provider: DynamicWatchProvider) -> None:
        pid = str(getattr(provider, "provider_id", "") or "").strip().lower()
        if not pid:
            raise ValueError("DynamicWatchProvider.provider_id cannot be empty")
        self._host.dynamic_watch.register(provider, replace=False)
        self._own.track(
            "dynamic_watch", pid, lambda p=pid: self._host.dynamic_watch.unregister(p)
        )

    def register_logparam_aliases(self, aliases: Mapping[str, str]) -> None:
        if not isinstance(aliases, Mapping):
            raise TypeError("aliases must be a Mapping[str, str]")
        registered = self._host.logparam_aliases.register_many(aliases, replace=False)
        for alias in registered:
            self._own.track(
                "logparam_alias",
                alias,
                lambda a=alias: self._host.logparam_aliases.unregister(a),
            )

    def register_dyno_preset(
        self, preset_id: str, profile: VehicleDynoProfile
    ) -> None:
        pid = str(preset_id or "").strip().lower()
        self._host.dyno_presets.register(pid, profile, replace=False)
        self._own.track(
            "dyno_preset", pid, lambda p=pid: self._host.dyno_presets.unregister(p)
        )

    def get_plugin_settings(self) -> dict[str, Any]:
        return self._host.get_plugin_settings(self.plugin_id)

    def set_plugin_settings(self, data: Mapping[str, Any]) -> None:
        self._host.set_plugin_settings(self.plugin_id, data)

    def register_widget(self, spec: WidgetTypeSpec) -> None:
        self._host.widgets.register(spec, replace=False)
        self._own.track("widget", spec.type_id, lambda: self._host.widgets.unregister(spec.type_id))

    def register_dock(self, spec: DockSpec) -> None:
        self._host.docks.register(spec, replace=False)
        self._own.track("dock", spec.dock_id, lambda: self._host.docks.unregister(spec.dock_id))

    def register_menu(self, contribution: MenuContribution) -> None:
        mid = contribution.menu_id
        existed_before = any(m.menu_id == mid for m in self._host.menus.menus())
        self._host.menus.register(contribution)
        if not contribution.items and not existed_before:
            self._own.track(
                "menu",
                f"{mid}:__container__",
                lambda m=mid: self._host.menus.unregister_item(m, ""),
            )
            return
        for item in contribution.items:
            iid = item.item_id
            self._own.track(
                "menu",
                f"{mid}:{iid}",
                lambda m=mid, i=iid: self._host.menus.unregister_item(m, i),
            )


class UiPluginContext:
    """UI registration context passed to optional ``WorkbenchPlugin.register_ui(ctx)``."""

    def __init__(
        self,
        host: PluginHost,
        plugin_id: str,
        window: Any,
        ownership: _ScopedOwnership,
    ) -> None:
        self._host = host
        self.plugin_id = plugin_id
        self.api_version = host.api_version
        self.window = window
        self._own = ownership

    def register_widget(self, spec: WidgetTypeSpec) -> None:
        self._host.widgets.register(spec, replace=False)
        self._own.track("widget", spec.type_id, lambda: self._host.widgets.unregister(spec.type_id))

    def register_dock(self, spec: DockSpec) -> None:
        self._host.docks.register(spec, replace=False)
        self._own.track("dock", spec.dock_id, lambda: self._host.docks.unregister(spec.dock_id))

    def register_menu(self, contribution: MenuContribution) -> None:
        mid = contribution.menu_id
        existed_before = any(m.menu_id == mid for m in self._host.menus.menus())
        self._host.menus.register(contribution)
        if not contribution.items and not existed_before:
            self._own.track(
                "menu",
                f"{mid}:__container__",
                lambda m=mid: self._host.menus.unregister_item(m, ""),
            )
            return
        for item in contribution.items:
            iid = item.item_id
            self._own.track(
                "menu",
                f"{mid}:{iid}",
                lambda m=mid, i=iid: self._host.menus.unregister_item(m, i),
            )

    def register_toolbar_item(self, spec: ToolBarItemSpec) -> None:
        self._host.toolbar_items.register(spec, replace=False)
        self._own.track(
            "toolbar_item",
            spec.item_id,
            lambda: self._host.toolbar_items.unregister(spec.item_id),
        )

    def register_status_pill(self, spec: StatusPillSpec) -> None:
        self._host.status_pills.register(spec, replace=False)
        self._own.track(
            "status_pill",
            spec.pill_id,
            lambda: self._host.status_pills.unregister(spec.pill_id),
        )

    def register_settings_section(self, spec: SettingsSectionSpec) -> None:
        self._host.settings_sections.register(spec, replace=False)
        self._own.track(
            "settings_section",
            spec.section_id,
            lambda: self._host.settings_sections.unregister(spec.section_id),
        )

    def register_toolbar(
        self,
        toolbar_id: str,
        title: str,
        factory: Callable[[Any], None] | None = None,
    ) -> Any:
        tid = str(toolbar_id or "").strip()
        if not tid:
            raise ValueError("toolbar_id must be a non-empty string")
        if factory is not None and not callable(factory):
            raise TypeError("toolbar factory must be callable or None")
        window = self.window
        ensure_fn = getattr(window, "ensure_plugin_toolbar", None)
        remove_fn = getattr(window, "remove_plugin_toolbar", None)

        def _cleanup(t: str = tid, rem: Any = remove_fn) -> None:
            if callable(rem):
                rem(t)

        self._own.track("toolbar", tid, _cleanup)
        if not callable(ensure_fn):
            return None
        tb = ensure_fn(tid, str(title or tid))
        if factory is not None:
            factory(tb)
        return tb

    def register_status_bar_contributor(
        self, contributor_id: str, fn: Callable[..., Any]
    ) -> None:
        cid = str(contributor_id or "").strip()
        if not cid:
            raise ValueError("contributor_id must be a non-empty string")
        if not callable(fn):
            raise TypeError("status bar contributor must be callable")
        window = self.window
        reg_fn = getattr(window, "register_status_bar_contributor", None)
        unreg_fn = getattr(window, "unregister_status_bar_contributor", None)

        def _cleanup(cb: Callable[..., Any] = fn, unreg: Any = unreg_fn) -> None:
            if callable(unreg):
                unreg(cb)

        self._own.track("status_bar_contributor", cid, _cleanup)
        if callable(reg_fn):
            reg_fn(fn)

    def register_protocol_info_contributor(
        self, contributor_id: str, fn: Callable[..., Any]
    ) -> None:
        cid = str(contributor_id or "").strip()
        if not cid:
            raise ValueError("contributor_id must be a non-empty string")
        if not callable(fn):
            raise TypeError("protocol info contributor must be callable")
        window = self.window
        reg_fn = getattr(window, "register_protocol_info_contributor", None)
        unreg_fn = getattr(window, "unregister_protocol_info_contributor", None)

        def _cleanup(cb: Callable[..., Any] = fn, unreg: Any = unreg_fn) -> None:
            if callable(unreg):
                unreg(cb)

        self._own.track("protocol_info_contributor", cid, _cleanup)
        if callable(reg_fn):
            reg_fn(fn)

    def register_chrome_sync_listener(self, fn: Callable[..., Any]) -> None:
        if not callable(fn):
            raise TypeError("chrome sync listener must be callable")
        window = self.window
        reg_fn = getattr(window, "register_chrome_sync_listener", None)
        unreg_fn = getattr(window, "unregister_chrome_sync_listener", None)

        def _cleanup(cb: Callable[..., Any] = fn, unreg: Any = unreg_fn) -> None:
            if callable(unreg):
                unreg(cb)

        self._own.track("_chrome_sync_listener", id(fn), _cleanup)
        if callable(reg_fn):
            reg_fn(fn)

    def register_theme_listener(self, fn: Callable[..., Any]) -> None:
        if not callable(fn):
            raise TypeError("theme listener must be callable")
        window = self.window
        reg_fn = getattr(window, "register_theme_listener", None)
        unreg_fn = getattr(window, "unregister_theme_listener", None)

        def _cleanup(cb: Callable[..., Any] = fn, unreg: Any = unreg_fn) -> None:
            if callable(unreg):
                unreg(cb)

        self._own.track("_theme_listener", id(fn), _cleanup)
        if callable(reg_fn):
            reg_fn(fn)

    def register_menu_state_listener(self, fn: Callable[..., Any]) -> None:
        if not callable(fn):
            raise TypeError("menu state listener must be callable")
        window = self.window
        reg_fn = getattr(window, "register_menu_state_listener", None)
        unreg_fn = getattr(window, "unregister_menu_state_listener", None)

        def _cleanup(cb: Callable[..., Any] = fn, unreg: Any = unreg_fn) -> None:
            if callable(unreg):
                unreg(cb)

        self._own.track("_menu_state_listener", id(fn), _cleanup)
        if callable(reg_fn):
            reg_fn(fn)

    def get_plugin_settings(self) -> dict[str, Any]:
        return self._host.get_plugin_settings(self.plugin_id)

    def set_plugin_settings(self, data: Mapping[str, Any]) -> None:
        self._host.set_plugin_settings(self.plugin_id, data)

    def add_cleanup(self, callback: Callable[[], None]) -> None:
        """Register an idempotent cleanup callback invoked when the plugin's UI rolls back or unloads."""
        if not callable(callback):
            raise TypeError("cleanup callback must be callable")
        self._own.track("_cleanup", id(callback), callback)


def _materialize_plugin(obj: Any) -> Any:
    """Resolve a module, plugin class, factory callable, or plugin instance into a plugin object."""
    if isinstance(obj, type):
        return obj()
    if hasattr(obj, "manifest") and callable(getattr(obj, "register_core", None)):
        return obj
    create_fn = getattr(obj, "create_plugin", None)
    if callable(create_fn):
        return create_fn()
    plugin_attr = getattr(obj, "PLUGIN", None)
    if plugin_attr is not None:
        return _materialize_plugin(plugin_attr)
    if callable(obj):
        return obj()
    raise TypeError(
        f"plugin entrypoint must provide a WorkbenchPlugin, create_plugin(), or PLUGIN (got {type(obj).__name__})"
    )


def _validate_manifest_toml(raw: dict[str, Any], *, source: str) -> tuple[PluginManifest, str]:
    table = raw.get("plugin")
    if not isinstance(table, dict):
        raise ValueError("plugin.toml must contain a [plugin] table")
    plugin_id = validate_plugin_id(str(table.get("id") or ""))
    name = str(table.get("name") or "").strip()
    version = str(table.get("version") or "").strip()
    api_version = str(table.get("api_version") or PLUGIN_API_VERSION).strip()
    entrypoint = str(table.get("entrypoint") or "").strip()
    if not entrypoint:
        raise ValueError(f"plugin {plugin_id!r}: plugin.toml requires [plugin].entrypoint")
    _parse_entrypoint(entrypoint)
    caps_raw = table.get("capabilities", ())
    caps = tuple(str(c).strip() for c in caps_raw) if isinstance(caps_raw, list) else ()
    default_enabled_raw = table.get("default_enabled", True)
    if not isinstance(default_enabled_raw, bool):
        raise ValueError(f"plugin {plugin_id!r}: default_enabled must be a boolean")
    restart_raw = table.get("requires_restart_on_toggle", False)
    if not isinstance(restart_raw, bool):
        raise ValueError(
            f"plugin {plugin_id!r}: requires_restart_on_toggle must be a boolean"
        )
    tags_raw = table.get("tags", ())
    tags = tuple(str(t).strip() for t in tags_raw if str(t).strip()) if isinstance(tags_raw, list) else ()
    manifest = PluginManifest(
        plugin_id=plugin_id,
        name=name,
        version=version,
        api_version=api_version,
        description=str(table.get("description") or "").strip(),
        author=str(table.get("author") or "").strip(),
        capabilities=caps,
        builtin=False,
        source=source,
        default_enabled=default_enabled_raw,
        requires_restart_on_toggle=restart_raw,
        homepage=str(table.get("homepage") or "").strip(),
        tags=tags,
    )
    return manifest, entrypoint


def _validate_zip_members(archive: zipfile.ZipFile) -> None:
    infos = archive.infolist()
    if len(infos) > _MAX_ZIP_MEMBERS:
        raise ValueError(
            f"plugin archive contains too many entries ({len(infos)} > {_MAX_ZIP_MEMBERS})"
        )
    total_size = 0
    seen_files: set[str] = set()
    seen_dirs: set[str] = set()
    for info in infos:
        name = info.filename
        if "\x00" in name:
            raise ValueError(f"unsafe zip member name containing NUL: {name!r}")
        mode = info.external_attr >> 16
        if stat.S_ISLNK(mode):
            raise ValueError(f"unsafe symlink entry in plugin archive: {name!r}")
        norm = name.replace("\\", "/")
        if norm.startswith("/") or (len(norm) >= 2 and norm[1] == ":"):
            raise ValueError(f"unsafe absolute path in plugin archive: {name!r}")
        raw_parts = [p for p in norm.split("/") if p]
        if any(p == ".." for p in raw_parts):
            raise ValueError(f"unsafe path traversal in plugin archive: {name!r}")
        parts = [p for p in raw_parts if p != "."]
        is_dir = info.is_dir() or stat.S_ISDIR(mode)
        canonical = "/".join(parts)
        if canonical:
            if is_dir:
                if canonical in seen_files:
                    raise ValueError(f"conflicting directory/file member in plugin archive: {name!r}")
                seen_dirs.add(canonical)
            else:
                if canonical in seen_files or canonical in seen_dirs:
                    raise ValueError(f"duplicate member in plugin archive: {name!r}")
                seen_files.add(canonical)
        if info.file_size < 0:
            raise ValueError(f"invalid negative size for zip member {name!r}")
        total_size += info.file_size
        if total_size > _MAX_ZIP_TOTAL_BYTES:
            raise ValueError(
                f"plugin archive exceeds maximum uncompressed size ({_MAX_ZIP_TOTAL_BYTES} bytes)"
            )


def _read_zip_manifest_bytes(archive: zipfile.ZipFile) -> bytes:
    """Read top-level ``plugin.toml`` with a hard byte cap independent of ZIP headers."""
    if "plugin.toml/" in archive.namelist():
        raise ValueError("plugin.toml in zip archive must be a file, not a directory")
    if "plugin.toml" not in archive.namelist():
        raise ValueError("plugin zip archive is missing top-level plugin.toml")
    info = archive.getinfo("plugin.toml")
    if info.is_dir() or stat.S_ISDIR(info.external_attr >> 16):
        raise ValueError("plugin.toml in zip archive must be a file, not a directory")
    if info.file_size > _MAX_MANIFEST_BYTES:
        raise ValueError("plugin.toml exceeds maximum manifest size")
    chunks: list[bytes] = []
    total = 0
    with archive.open(info, "r") as fh:
        while True:
            chunk = fh.read(min(16384, _MAX_MANIFEST_BYTES + 1 - total))
            if not chunk:
                break
            total += len(chunk)
            if total > _MAX_MANIFEST_BYTES:
                raise ValueError("plugin.toml exceeds maximum manifest size")
            chunks.append(chunk)
    return b"".join(chunks)


def _unique_mod_name(prefix: str, key: str) -> str:
    safe_prefix = re.sub(r"[^A-Za-z0-9_]", "_", prefix).strip("_")[:32] or "mod"
    digest = hashlib.sha256(key.encode("utf-8")).hexdigest()[:12]
    return f"_nulz_plugin_{safe_prefix}_{digest}"


def _load_py_file(path: Path) -> Any:
    mod_name = _unique_mod_name(path.stem, str(path.resolve()))
    saved = _snapshot_and_clear_module_prefix(mod_name)
    try:
        spec = importlib.util.spec_from_file_location(mod_name, str(path))
        if spec is None or spec.loader is None:
            raise ImportError(f"cannot load Python module from {path}")
        module = importlib.util.module_from_spec(spec)
        if not any(k == mod_name for k, _, _ in saved):
            saved.append((mod_name, None, False))
        sys.modules[mod_name] = module
        spec.loader.exec_module(module)
    except BaseException:
        _clear_module_prefix(mod_name)
        _restore_sys_modules(saved)
        raise
    return module


def _parse_entrypoint(entrypoint: str) -> tuple[str, list[str], list[str]]:
    mod_part, sep, attr_part = entrypoint.partition(":")
    mod_part = mod_part.strip()
    attr_part = attr_part.strip()
    if not mod_part:
        raise ValueError(f"invalid plugin entrypoint {entrypoint!r}")
    rel_parts = mod_part.split(".")
    if any(not p.isidentifier() for p in rel_parts):
        raise ValueError(f"unsafe module path in plugin entrypoint {entrypoint!r}")
    attr_parts: list[str] = []
    if sep:
        if not attr_part:
            raise ValueError(f"invalid plugin entrypoint {entrypoint!r}: empty attribute")
        attr_parts = attr_part.split(".")
        if any(not part.isidentifier() for part in attr_parts):
            raise ValueError(
                f"invalid attribute path {attr_part!r} in plugin entrypoint {entrypoint!r}"
            )
    return mod_part, rel_parts, attr_parts


def _restore_sys_modules(saved: list[tuple[str, Any, bool]]) -> None:
    for key, prev_mod, existed in reversed(saved):
        if existed:
            sys.modules[key] = prev_mod
        else:
            sys.modules.pop(key, None)


def _load_entrypoint_from_dir(plugin_dir: Path, entrypoint: str) -> Any:
    mod_part, rel_parts, attr_parts = _parse_entrypoint(entrypoint)
    root_mod = _unique_mod_name(rel_parts[0], f"{plugin_dir.resolve()}::{rel_parts[0]}")
    saved_mods = _snapshot_and_clear_module_prefix(root_mod)
    module: Any = None
    try:
        for idx in range(len(rel_parts)):
            cur_parts = rel_parts[: idx + 1]
            is_last = idx == len(rel_parts) - 1
            mod_name = ".".join([root_mod, *rel_parts[1 : idx + 1]])
            parent_pkg = (
                ".".join([root_mod, *rel_parts[1:idx]]) if idx > 0 else ""
            )
            if not is_last:
                pkg_dir = plugin_dir.joinpath(*cur_parts)
                init_py = pkg_dir / "__init__.py"
                if init_py.is_file():
                    spec = importlib.util.spec_from_file_location(
                        mod_name, str(init_py), submodule_search_locations=[str(pkg_dir)]
                    )
                    if spec is None or spec.loader is None:
                        raise ImportError(f"cannot load plugin package from {init_py}")
                    pkg_mod = importlib.util.module_from_spec(spec)
                    pkg_mod.__package__ = mod_name
                    sys.modules[mod_name] = pkg_mod
                    spec.loader.exec_module(pkg_mod)
                elif pkg_dir.is_dir():
                    ns_mod = ModuleType(mod_name)
                    ns_mod.__path__ = [str(pkg_dir)]  # type: ignore[attr-defined]
                    ns_mod.__package__ = mod_name
                    sys.modules[mod_name] = ns_mod
                else:
                    raise FileNotFoundError(
                        f"entrypoint package {'.'.join(cur_parts)!r} not found under {plugin_dir}"
                    )
                continue

            file_cand = plugin_dir.joinpath(*cur_parts).with_suffix(".py")
            pkg_cand = plugin_dir.joinpath(*cur_parts, "__init__.py")
            if file_cand.is_file():
                target = file_cand
                sub_locations = None
                pkg_val = parent_pkg
            elif pkg_cand.is_file():
                target = pkg_cand
                sub_locations = [str(target.parent)]
                pkg_val = mod_name
            else:
                raise FileNotFoundError(
                    f"entrypoint module {mod_part!r} not found under {plugin_dir}"
                )
            spec = importlib.util.spec_from_file_location(
                mod_name, str(target), submodule_search_locations=sub_locations
            )
            if spec is None or spec.loader is None:
                raise ImportError(f"cannot load plugin entrypoint from {target}")
            module = importlib.util.module_from_spec(spec)
            module.__package__ = pkg_val
            sys.modules[mod_name] = module
            spec.loader.exec_module(module)
        if attr_parts:
            obj: Any = module
            for attr in attr_parts:
                obj = getattr(obj, attr)
            return obj
        return module
    except BaseException:
        _clear_module_prefix(root_mod)
        _restore_sys_modules(saved_mods)
        raise


def _load_entrypoint_from_zip(zip_path: Path, entrypoint: str) -> Any:
    mod_part, rel_parts, attr_parts = _parse_entrypoint(entrypoint)
    resolved_zip = zip_path.resolve()
    root_mod = _unique_mod_name("zip", str(resolved_zip))
    saved_mods = _snapshot_and_clear_module_prefix(root_mod)
    _clear_zip_import_cache(resolved_zip)
    module: Any = None
    try:
        ns_root = ModuleType(root_mod)
        ns_root.__path__ = [str(resolved_zip)]  # type: ignore[attr-defined]
        ns_root.__package__ = root_mod
        sys.modules[root_mod] = ns_root
        for idx, part in enumerate(rel_parts):
            prefix = "/".join(rel_parts[:idx])
            imp_path = f"{resolved_zip}/{prefix}" if prefix else str(resolved_zip)
            importer = zipimport.zipimporter(imp_path)
            spec = importer.find_spec(part)
            if spec is None or spec.loader is None:
                raise ImportError(
                    f"entrypoint module {mod_part!r} not found in {zip_path.name}"
                )
            mod_name = ".".join([root_mod, *rel_parts[: idx + 1]])
            spec.name = mod_name
            module = importlib.util.module_from_spec(spec)
            is_pkg = spec.submodule_search_locations is not None
            module.__package__ = (
                mod_name
                if is_pkg
                else (".".join([root_mod, *rel_parts[:idx]]) if idx > 0 else root_mod)
            )
            sys.modules[mod_name] = module
            spec.loader.exec_module(module)
        if attr_parts:
            obj: Any = module
            for attr in attr_parts:
                obj = getattr(obj, attr)
            return obj
        return module
    except BaseException:
        _clear_module_prefix(root_mod)
        _restore_sys_modules(saved_mods)
        raise


class PluginHost:
    """Versioned plugin host orchestrating built-in and external workbench plugins.

    Strict invariants:
    - Toolkit-free: ``load_core()`` never imports PySide6 or invokes ``register_ui()``.
    - 1-plugin -> N-capabilities ownership tracked per plugin for clean rollback.
    - Failure isolation: a broken or API-incompatible plugin never breaks core boot
      or other plugins; partial registrations are rolled back atomically.
    """

    def __init__(
        self,
        *,
        api_version: str = PLUGIN_API_VERSION,
        transports: TransportRegistry | None = None,
        protocols: ProtocolRegistry | None = None,
        rom_formats: RomFormatRegistry | None = None,
        checksums: ChecksumRegistry | None = None,
        log_formats: LogFormatRegistry | None = None,
        diagnostics: DiagnosticsRegistry | None = None,
        presets: PresetRegistry | None = None,
        event_rules: EventRuleRegistry | None = None,
        axis_bindings: AxisBindingRegistry | None = None,
        mcp_extensions: McpExtensionRegistry | None = None,
        flash_providers: FlashRegistry | None = None,
        live_tuning_providers: LiveTuningRegistry | None = None,
        can_decoders: CanFrameDecoderRegistry | None = None,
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

        self.transports = transports if transports is not None else TransportRegistry()
        self.protocols = protocols if protocols is not None else ProtocolRegistry()
        self.rom_formats = rom_formats if rom_formats is not None else RomFormatRegistry()
        self.checksums = checksums if checksums is not None else ChecksumRegistry()
        self.log_formats = log_formats if log_formats is not None else LogFormatRegistry()
        self.diagnostics = diagnostics if diagnostics is not None else DiagnosticsRegistry()
        self.presets = presets if presets is not None else PresetRegistry()
        self.event_rules = event_rules if event_rules is not None else EventRuleRegistry()
        self.axis_bindings = (
            axis_bindings if axis_bindings is not None else AxisBindingRegistry()
        )
        self.mcp_extensions = (
            mcp_extensions if mcp_extensions is not None else McpExtensionRegistry()
        )
        self.flash_providers = (
            flash_providers if flash_providers is not None else FlashRegistry()
        )
        self.live_tuning_providers = (
            live_tuning_providers
            if live_tuning_providers is not None
            else LiveTuningRegistry()
        )
        self.can_decoders = (
            can_decoders if can_decoders is not None else CanFrameDecoderRegistry()
        )
        self.dynamic_watch = (
            dynamic_watch if dynamic_watch is not None else DynamicWatchRegistry()
        )
        self.logparam_aliases = (
            logparam_aliases
            if logparam_aliases is not None
            else LogParamAliasRegistry()
        )
        self.dyno_presets = (
            dyno_presets if dyno_presets is not None else DynoPresetRegistry()
        )
        self.widgets = widgets if widgets is not None else default_widget_registry()
        self.docks = docks if docks is not None else default_dock_registry()
        self.menus = menus if menus is not None else MenuRegistry()
        self.toolbar_items = (
            toolbar_items if toolbar_items is not None else ToolBarRegistry()
        )
        self.status_pills = (
            status_pills if status_pills is not None else StatusPillRegistry()
        )
        self.settings_sections = (
            settings_sections
            if settings_sections is not None
            else SettingsSectionRegistry()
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
            raw = self._plugin_settings_getter(pid)
            return dict(raw) if isinstance(raw, Mapping) else {}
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

    def register_builtin(self, plugin_or_factory: Any, *, source: str = "builtin") -> None:
        """Queue a built-in plugin instance or factory to be loaded on ``load_core()``."""
        self._builtins.append((plugin_or_factory, source))

    def _prune_stale_records_for_source_path(
        self, keep_key: str, source_path: str
    ) -> None:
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
        if key in self._loaded_instances:
            return True
        if self._is_reserved_by_builtin(key, is_builtin=is_builtin):
            return True
        if is_builtin:
            return False
        existing = self._records.get(key)
        if existing is None or existing.state not in ("disabled", "loaded", "incompatible"):
            return False
        if existing.source_path:
            if existing.source_path == source_path:
                return False
            # If the previous file was removed (e.g. cross-format upgrade), allow replacement.
            return Path(existing.source_path).exists()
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
        base_key = f"{pid}@{source}"
        dup_key = base_key
        base_norm = _record_key(base_key)
        existing_same = None
        for rec_key, existing_rec in self._records.items():
            if (
                (rec_key == base_norm or rec_key.startswith(f"{base_norm}#"))
                and existing_rec.source == source
                and existing_rec.source_path == source_path
            ):
                existing_same = existing_rec.plugin_id
                break
        if existing_same is not None:
            dup_key = existing_same
        elif _record_key(dup_key) in self._records:
            suffix = 2
            while _record_key(f"{base_key}#{suffix}") in self._records:
                suffix += 1
            dup_key = f"{base_key}#{suffix}"
        existing_rec = self._records.get(pid)
        existing_src = existing_rec.source if existing_rec is not None else "unknown"
        rec = PluginRecord(
            plugin_id=dup_key,
            manifest=manifest,
            state="failed",
            source=source,
            error=f"duplicate plugin_id {pid!r} already registered from {existing_src}",
            source_path=source_path,
        )
        self._record_status(rec)
        return rec

    def _load_one_core(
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
        eff_origin = origin if origin is not None else source

        if allow_same_source_idempotent:
            for loaded_pid, loaded_origin in self._loaded_origins.items():
                if loaded_origin == eff_origin and loaded_pid in self._loaded_instances:
                    existing = self._records.get(loaded_pid)
                    if existing is not None:
                        return existing

        if pre_manifest is not None:
            pid = pre_manifest.plugin_id
            if self._is_slot_occupied(
                pid, source=source, source_path=source_path, is_builtin=is_builtin
            ):
                existing = self._records.get(pid)
                if (
                    allow_same_source_idempotent
                    and existing is not None
                    and pid in self._loaded_instances
                    and self._loaded_origins.get(pid) == eff_origin
                ):
                    return existing
                return self._duplicate_record(
                    pid,
                    manifest=pre_manifest,
                    source=source,
                    source_path=source_path,
                )
            if _is_plugin_disabled(
                pre_manifest, disabled_ids=disabled_ids, enabled_ids=enabled_ids
            ):
                rec = PluginRecord(
                    plugin_id=pid,
                    manifest=pre_manifest,
                    state="disabled",
                    source=source,
                    source_path=source_path,
                )
                self._record_status(rec)
                return rec
            if not is_api_compatible(pre_manifest.api_version, self.api_version):
                rec = PluginRecord(
                    plugin_id=pid,
                    manifest=pre_manifest,
                    state="incompatible",
                    source=source,
                    error=(
                        f"plugin requires API {pre_manifest.api_version}, "
                        f"host supports {self.api_version}"
                    ),
                    source_path=source_path,
                )
                self._record_status(rec)
                return rec

        try:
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
        except Exception as exc:
            self._purge_unowned_caches(mod_prefix, zip_path)
            fail_id = pre_manifest.plugin_id if pre_manifest else fallback_id
            fail_key = _record_key(fail_id)
            if self._is_slot_occupied(
                fail_key, source=source, source_path=source_path, is_builtin=is_builtin
            ):
                return self._duplicate_record(
                    fail_key,
                    manifest=pre_manifest,
                    source=source,
                    source_path=source_path,
                )
            rec = PluginRecord(
                plugin_id=fail_id,
                manifest=pre_manifest,
                state="failed",
                source=source,
                error=str(exc),
                source_path=source_path,
            )
            self._record_status(rec)
            return rec

        pid = manifest.plugin_id
        if self._is_slot_occupied(
            pid, source=source, source_path=source_path, is_builtin=is_builtin
        ):
            existing = self._records.get(pid)
            if (
                allow_same_source_idempotent
                and existing is not None
                and pid in self._loaded_instances
                and self._loaded_origins.get(pid) == eff_origin
            ):
                return existing
            self._purge_unowned_caches(mod_prefix, zip_path)
            return self._duplicate_record(
                pid,
                manifest=manifest,
                source=source,
                source_path=source_path,
            )

        if _is_plugin_disabled(
            manifest, disabled_ids=disabled_ids, enabled_ids=enabled_ids
        ):
            self._purge_unowned_caches(mod_prefix, zip_path)
            rec = PluginRecord(
                plugin_id=pid,
                manifest=manifest,
                state="disabled",
                source=source,
                source_path=source_path,
            )
            self._record_status(rec)
            return rec

        if not is_api_compatible(manifest.api_version, self.api_version):
            self._purge_unowned_caches(mod_prefix, zip_path)
            rec = PluginRecord(
                plugin_id=pid,
                manifest=manifest,
                state="incompatible",
                source=source,
                error=(
                    f"plugin requires API {manifest.api_version}, "
                    f"host supports {self.api_version}"
                ),
                source_path=source_path,
            )
            self._record_status(rec)
            return rec

        ownership = _ScopedOwnership()
        ctx = PluginContext(self, pid, ownership)
        try:
            plugin.register_core(ctx)
        except Exception as exc:
            ownership.rollback()
            self._purge_unowned_caches(mod_prefix, zip_path)
            rec = PluginRecord(
                plugin_id=pid,
                manifest=manifest,
                state="failed",
                source=source,
                error=str(exc),
                source_path=source_path,
            )
            self._record_status(rec)
            return rec

        self._loaded_instances[pid] = plugin
        self._loaded_origins[pid] = eff_origin
        self._core_ownership[pid] = ownership
        if mod_prefix:
            self._loaded_mod_prefixes.setdefault(pid, set()).add(mod_prefix)
        if zip_path:
            self._loaded_zip_paths.setdefault(pid, set()).add(zip_path)
        rec = PluginRecord(
            plugin_id=pid,
            manifest=manifest,
            state="loaded",
            source=source,
            owned_capabilities=ownership.summary(),
            source_path=source_path,
        )
        self._record_status(rec)
        return rec

    def load_core(
        self,
        *,
        include_entry_points: bool = True,
        plugin_dirs: Sequence[Path | str] = (),
        disabled_ids: Iterable[str] = (),
        enabled_ids: Iterable[str] = (),
        entry_point_group: str = PLUGIN_ENTRYPOINT_GROUP,
    ) -> tuple[PluginRecord, ...]:
        """Discover and load built-in and external core plugins (strictly toolkit-free)."""
        disabled = frozenset(
            str(pid).strip().lower() for pid in disabled_ids if str(pid).strip()
        )
        enabled = frozenset(
            str(pid).strip().lower() for pid in enabled_ids if str(pid).strip()
        )
        results: list[PluginRecord] = []

        # 1. Bundled built-in plugins (each loaded slot runs once; disabled slots remain re-enableable).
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
                source=source,
                fallback_id=f"builtin-{idx}",
                pre_manifest=cached_manifest,
                disabled_ids=disabled,
                enabled_ids=enabled,
                allow_same_source_idempotent=False,
                is_builtin=True,
            )
            if rec.state != "disabled":
                self._processed_builtins.add(idx)
            if rec.manifest is not None:
                self._builtin_manifest_cache[idx] = rec.manifest
            self._builtin_slot_by_id[_record_key(rec.plugin_id)] = idx
            results.append(rec)

        # 2. Installed Python package entry points (importlib.metadata).
        if include_entry_points and entry_point_group:
            try:
                eps = importlib.metadata.entry_points(group=entry_point_group)
            except Exception:
                eps = ()
            for ep in sorted(eps, key=lambda item: (item.name, item.value)):
                source = f"entrypoint:{ep.name}"
                results.append(
                    self._load_one_core(
                        ep.load,
                        source=source,
                        fallback_id=f"ep:{ep.name}",
                        disabled_ids=disabled,
                        enabled_ids=enabled,
                        origin=f"entrypoint:{ep.name}:{ep.value}",
                    )
                )

        # 3. Local plugins/ directories (.py modules, package dirs, and .zip packs).
        for raw_dir in plugin_dirs:
            root = Path(raw_dir)
            if not root.is_dir():
                continue
            for item in sorted(root.iterdir(), key=lambda p: p.name.lower()):
                if item.name.startswith((".", "_")):
                    continue
                if item.is_symlink():
                    rec = PluginRecord(
                        plugin_id=f"link:{item.name}",
                        manifest=None,
                        state="failed",
                        source=f"link:{item.name}",
                        error=f"unsafe symlink entry in plugin directory: {item.name}",
                        source_path=str(item),
                    )
                    self._record_status(rec)
                    results.append(rec)
                    continue
                if item.is_file() and item.suffix.lower() == ".py":
                    resolved_str = str(item.resolve())
                    py_mod = _unique_mod_name(item.stem, resolved_str)
                    results.append(
                        self._load_one_core(
                            lambda p=item: _load_py_file(p),
                            source=f"file:{item.name}",
                            fallback_id=f"file:{item.stem}",
                            disabled_ids=disabled,
                            enabled_ids=enabled,
                            origin=f"file:{resolved_str}",
                            source_path=resolved_str,
                            mod_prefix=py_mod,
                        )
                    )
                elif item.is_dir():
                    results.append(
                        self._load_dir_plugin(item, disabled=disabled, enabled=enabled)
                    )
                elif item.is_file() and item.suffix.lower() == ".zip":
                    results.append(
                        self._load_zip_plugin(item, disabled=disabled, enabled=enabled)
                    )

        return tuple(results)

    def _load_dir_plugin(
        self,
        plugin_dir: Path,
        *,
        disabled: frozenset[str],
        enabled: frozenset[str] = frozenset(),
    ) -> PluginRecord:
        source = f"dir:{plugin_dir.name}"
        resolved_dir = str(plugin_dir.resolve())
        try:
            _assert_no_symlinks_in_dir(plugin_dir)
        except Exception as exc:
            rec = PluginRecord(
                plugin_id=f"dir:{plugin_dir.name}",
                manifest=None,
                state="failed",
                source=source,
                error=str(exc),
                source_path=resolved_dir,
            )
            self._record_status(rec)
            return rec
        manifest_path = plugin_dir / "plugin.toml"
        if manifest_path.is_file():
            fail_id = f"dir:{plugin_dir.name}"
            try:
                if manifest_path.stat().st_size > _MAX_MANIFEST_BYTES:
                    raise ValueError("plugin.toml exceeds maximum manifest size")
                with manifest_path.open("rb") as fh:
                    raw_bytes = fh.read(_MAX_MANIFEST_BYTES + 1)
                if len(raw_bytes) > _MAX_MANIFEST_BYTES:
                    raise ValueError("plugin.toml exceeds maximum manifest size")
                raw = tomllib.loads(raw_bytes.decode("utf-8"))
                raw_table = raw.get("plugin") if isinstance(raw, dict) else None
                if isinstance(raw_table, dict) and raw_table.get("id"):
                    try:
                        fail_id = validate_plugin_id(str(raw_table.get("id")))
                    except ValueError:
                        pass
                manifest, entrypoint = _validate_manifest_toml(raw, source=source)
            except Exception as exc:
                fail_key = _record_key(fail_id)
                if self._is_slot_occupied(
                    fail_key, source=source, source_path=resolved_dir, is_builtin=False
                ):
                    return self._duplicate_record(
                        fail_key,
                        manifest=None,
                        source=source,
                        source_path=resolved_dir,
                    )
                rec = PluginRecord(
                    plugin_id=fail_id,
                    manifest=None,
                    state="failed",
                    source=source,
                    error=str(exc),
                    source_path=resolved_dir,
                )
                self._record_status(rec)
                return rec
            _, ep_rel_parts, _ = _parse_entrypoint(entrypoint)
            dir_mod_prefix = _unique_mod_name(
                ep_rel_parts[0], f"{resolved_dir}::{ep_rel_parts[0]}"
            )
            return self._load_one_core(
                lambda d=plugin_dir, ep=entrypoint: _load_entrypoint_from_dir(d, ep),
                source=source,
                fallback_id=manifest.plugin_id,
                pre_manifest=manifest,
                disabled_ids=disabled,
                enabled_ids=enabled,
                origin=f"dir:{resolved_dir}",
                source_path=resolved_dir,
                mod_prefix=dir_mod_prefix,
            )

        init_py = plugin_dir / "__init__.py"
        if init_py.is_file():
            pkg_mod_name = _unique_mod_name(plugin_dir.name, str(init_py.resolve()))

            def _load_pkg_init(
                d: Path = plugin_dir,
                target: Path = init_py,
                mod_name: str = pkg_mod_name,
            ) -> Any:
                saved = _snapshot_and_clear_module_prefix(mod_name)
                try:
                    spec = importlib.util.spec_from_file_location(
                        mod_name, str(target), submodule_search_locations=[str(d)]
                    )
                    if spec is None or spec.loader is None:
                        raise ImportError(f"cannot load plugin package from {target}")
                    module = importlib.util.module_from_spec(spec)
                    if not any(k == mod_name for k, _, _ in saved):
                        saved.append((mod_name, None, False))
                    sys.modules[mod_name] = module
                    spec.loader.exec_module(module)
                except BaseException:
                    _clear_module_prefix(mod_name)
                    _restore_sys_modules(saved)
                    raise
                return module

            return self._load_one_core(
                _load_pkg_init,
                source=source,
                fallback_id=f"dir:{plugin_dir.name}",
                disabled_ids=disabled,
                enabled_ids=enabled,
                origin=f"dir:{resolved_dir}",
                source_path=resolved_dir,
                mod_prefix=pkg_mod_name,
            )
        rec = PluginRecord(
            plugin_id=f"dir:{plugin_dir.name}",
            manifest=None,
            state="failed",
            source=source,
            error="plugin directory has neither plugin.toml nor __init__.py",
            source_path=resolved_dir,
        )
        self._record_status(rec)
        return rec

    def _load_zip_plugin(
        self,
        zip_path: Path,
        *,
        disabled: frozenset[str],
        enabled: frozenset[str] = frozenset(),
    ) -> PluginRecord:
        source = f"zip:{zip_path.name}"
        resolved_zip = str(zip_path.resolve())
        fail_id = f"zip:{zip_path.stem}"
        try:
            with zipfile.ZipFile(zip_path, "r") as archive:
                _validate_zip_members(archive)
                raw = tomllib.loads(_read_zip_manifest_bytes(archive).decode("utf-8"))
                raw_table = raw.get("plugin") if isinstance(raw, dict) else None
                if isinstance(raw_table, dict) and raw_table.get("id"):
                    try:
                        fail_id = validate_plugin_id(str(raw_table.get("id")))
                    except ValueError:
                        pass
                manifest, entrypoint = _validate_manifest_toml(raw, source=source)
        except Exception as exc:
            fail_key = _record_key(fail_id)
            if self._is_slot_occupied(
                fail_key, source=source, source_path=resolved_zip, is_builtin=False
            ):
                return self._duplicate_record(
                    fail_key,
                    manifest=None,
                    source=source,
                    source_path=resolved_zip,
                )
            rec = PluginRecord(
                plugin_id=fail_id,
                manifest=None,
                state="failed",
                source=source,
                error=str(exc),
                source_path=resolved_zip,
            )
            self._record_status(rec)
            return rec

        zip_mod_prefix = _unique_mod_name("zip", resolved_zip)
        return self._load_one_core(
            lambda zp=zip_path, ep=entrypoint: _load_entrypoint_from_zip(zp, ep),
            source=source,
            fallback_id=manifest.plugin_id,
            pre_manifest=manifest,
            disabled_ids=disabled,
            enabled_ids=enabled,
            origin=f"zip:{resolved_zip}",
            source_path=resolved_zip,
            mod_prefix=zip_mod_prefix,
            zip_path=resolved_zip,
        )

    def load_ui(self, window: Any) -> tuple[PluginRecord, ...]:
        """Invoke optional ``register_ui(ctx)`` on every core-loaded plugin with failure isolation."""
        updated: list[PluginRecord] = []
        for pid in list(self._record_order):
            plugin = self._loaded_instances.get(pid)
            rec = self._records.get(pid)
            if plugin is None or rec is None or rec.state != "loaded":
                continue
            if rec.ui_loaded:
                continue
            register_ui = getattr(plugin, "register_ui", None)
            if not callable(register_ui):
                continue
            ui_own = _ScopedOwnership()
            ui_ctx = UiPluginContext(self, pid, window, ui_own)
            try:
                register_ui(ui_ctx)
            except Exception as exc:
                ui_own.rollback()
                new_rec = PluginRecord(
                    plugin_id=rec.plugin_id,
                    manifest=rec.manifest,
                    state=rec.state,
                    source=rec.source,
                    error=rec.error,
                    ui_loaded=False,
                    ui_error=str(exc),
                    owned_capabilities=rec.owned_capabilities,
                    source_path=rec.source_path,
                )
                self._record_status(new_rec)
                updated.append(new_rec)
                continue

            self._ui_ownership[pid] = ui_own
            merged_caps = dict(rec.owned_capabilities)
            for kind, keys in ui_own.summary().items():
                prev = list(merged_caps.get(kind, ()))
                for k in keys:
                    if k not in prev:
                        prev.append(k)
                merged_caps[kind] = tuple(prev)
            new_rec = PluginRecord(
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
            self._record_status(new_rec)
            updated.append(new_rec)
        return tuple(updated)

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

    def get_plugin(self, plugin_id: str) -> Any | None:
        return self._loaded_instances.get(plugin_id.strip().lower())

    def _register_rom_definition_source(self, plugin_id: str, path: Path) -> int:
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

    def _unregister_rom_definition_source(self, entry_id: int) -> None:
        self._rom_definition_sources = [
            item for item in self._rom_definition_sources if item[0] != entry_id
        ]

    def _safe_plugin_rel_path(self, root_resolved: Path, base: Path, raw_rel: str) -> Path | None:
        rel = raw_rel.strip().replace("\\", "/")
        if not rel or "\x00" in rel or rel.startswith("/"):
            return None
        if len(rel) >= 2 and rel[1] == ":":
            return None
        parts = [seg for seg in rel.split("/") if seg and seg != "."]
        if not parts or any(seg == ".." for seg in parts):
            return None
        cur = base
        for seg in parts:
            cur = cur / seg
            if cur.is_symlink():
                return None
        try:
            resolved = cur.resolve()
        except OSError:
            return None
        if not resolved.is_relative_to(root_resolved) or not resolved.exists():
            return None
        return resolved

    def _discover_plugin_bundled_rom_defs(self, source_path: Path) -> tuple[Path, ...]:
        """Discover bundled ROM definition packs inside a loaded plugin directory or ``.zip``."""
        try:
            if source_path.is_symlink() or not source_path.exists():
                return ()
            if source_path.is_file():
                if (
                    source_path.suffix.lower() == ".zip"
                    and self.rom_formats.provider_for(source_path) is not None
                ):
                    return (source_path.resolve(),)
                return ()
            if not source_path.is_dir():
                return ()
            root_resolved = source_path.resolve()
        except OSError:
            return ()

        # 1. Explicit data/pack.toml [pack].rom_defs declaration (relative within plugin dir).
        pack_toml = root_resolved / "data" / "pack.toml"
        try:
            if (
                pack_toml.is_file()
                and not pack_toml.is_symlink()
                and not (root_resolved / "data").is_symlink()
                and pack_toml.stat().st_size <= _MAX_MANIFEST_BYTES
            ):
                raw_doc = tomllib.loads(pack_toml.read_text(encoding="utf-8"))
                pack_tbl = raw_doc.get("pack", raw_doc) if isinstance(raw_doc, dict) else {}
                rom_defs_raw = pack_tbl.get("rom_defs") if isinstance(pack_tbl, dict) else None
                if isinstance(rom_defs_raw, str) and rom_defs_raw.strip():
                    cand = self._safe_plugin_rel_path(
                        root_resolved, pack_toml.parent, rom_defs_raw
                    )
                    if cand is not None and self.rom_formats.provider_for(cand) is not None:
                        return (cand,)
        except Exception:
            pass

        # 2. Conventional bundled directories / pack files within the plugin directory.
        for rel in ("data/rom-defs", "data/rom-defs.json", "rom-defs", "rom-defs.json"):
            cand = self._safe_plugin_rel_path(root_resolved, root_resolved, rel)
            if cand is not None and self.rom_formats.provider_for(cand) is not None:
                return (cand,)
        return ()

    def bundled_rom_definition_paths(self) -> tuple[Path, ...]:
        """Return ordered, deduplicated ROM definition paths bundled by loaded plugins."""
        explicit_by_plugin: dict[str, list[Path]] = {}
        for _eid, pid, path in self._rom_definition_sources:
            explicit_by_plugin.setdefault(pid, []).append(path)

        found: list[Path] = []
        seen: set[str] = set()

        def _append(path: Path) -> None:
            try:
                resolved = path.expanduser().resolve()
                if not resolved.exists() or self.rom_formats.provider_for(resolved) is None:
                    return
                key = os.path.normcase(str(resolved))
            except OSError:
                return
            if key not in seen:
                seen.add(key)
                found.append(resolved)

        for pid in self._record_order:
            rec = self._records.get(pid)
            if rec is None or rec.state != "loaded" or pid not in self._loaded_instances:
                continue
            if pid in explicit_by_plugin:
                for path in explicit_by_plugin[pid]:
                    _append(path)
            elif rec.source_path:
                for path in self._discover_plugin_bundled_rom_defs(Path(rec.source_path)):
                    _append(path)
        return tuple(found)


__all__ = [
    "CORE_PLUGIN_ID",
    "PluginContext",
    "PluginHost",
    "PluginRecord",
    "PluginState",
    "UiPluginContext",
]
