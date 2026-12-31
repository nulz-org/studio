"""Plugin status records, capability ownership tracking, and core/UI registration contexts."""

from __future__ import annotations

import contextlib
import logging
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

if TYPE_CHECKING:
    from nulz_telemetry.dynamic import DynamicWatchProvider

    from nulz_studio_sdk.api import (
        AxisBindingRule,
        CanFrameDecoderProvider,
        ChecksumProvider,
        DemoSourceProvider,
        DiagnosticsExtensionProvider,
        EventRuleProvider,
        FlashProvider,
        LiveTuningProvider,
        McpExtensionProvider,
        PluginManifest,
        PresetProvider,
        ProtocolProvider,
        RomBuilderProvider,
        RomDefinitionOverlayProvider,
        RomFormatProvider,
        RomImageResolver,
        ServiceActionProvider,
        TransportProvider,
        VehicleDynoProfile,
    )
    from nulz_studio_sdk.data_pack import DataPackManifest
    from nulz_studio_sdk.extensions import (
        DockSpec,
        MenuContribution,
        SettingsSectionSpec,
        StatusPillSpec,
        ToolBarItemSpec,
        WidgetTypeSpec,
    )
    from nulz_studio_sdk.host import PluginHost
    from nulz_studio_sdk.log_formats import LogFormatProvider

_logger = logging.getLogger(__name__)

PluginState = Literal["loaded", "failed", "incompatible", "disabled"]

CORE_PLUGIN_ID = "core.workbench"


def is_plugin_disabled(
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


def record_key(plugin_id: str) -> str:
    return plugin_id.strip().lower()


def copy_settings_mapping(value: object) -> dict[str, Any]:
    return dict(value) if isinstance(value, Mapping) else {}


def build_duplicate_record(
    records: Mapping[str, PluginRecord],
    pid: str,
    *,
    manifest: PluginManifest | None,
    source: str,
    source_path: str,
) -> PluginRecord:
    """Build a deterministic failure record when a duplicate plugin_id is discovered."""
    base_key = f"{pid}@{source}"
    dup_key = base_key
    base_norm = record_key(base_key)
    existing_same = None
    for rec_key, existing_rec in records.items():
        if (
            (rec_key == base_norm or rec_key.startswith(f"{base_norm}#"))
            and existing_rec.source == source
            and existing_rec.source_path == source_path
        ):
            existing_same = existing_rec.plugin_id
            break
    if existing_same is not None:
        dup_key = existing_same
    elif record_key(dup_key) in records:
        suffix = 2
        while record_key(f"{base_key}#{suffix}") in records:
            suffix += 1
        dup_key = f"{base_key}#{suffix}"
    existing_rec = records.get(pid)
    existing_src = existing_rec.source if existing_rec is not None else "unknown"
    return PluginRecord(
        plugin_id=dup_key,
        manifest=manifest,
        state="failed",
        source=source,
        error=f"duplicate plugin_id {pid!r} already registered from {existing_src}",
        source_path=source_path,
    )


@dataclass(frozen=True)
class CoreLoadSpec:
    source: str
    fallback_id: str
    pre_manifest: PluginManifest | None = None
    disabled_ids: frozenset[str] = frozenset()
    enabled_ids: frozenset[str] = frozenset()
    allow_same_source_idempotent: bool = True
    origin: str | None = None
    source_path: str = ""
    mod_prefix: str = ""
    zip_path: str = ""
    is_builtin: bool = False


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

    def track(
        self,
        kind: str,
        key: Any,  # noqa: ANN401
        undo: Callable[[], None],
    ) -> None:
        self._ops.append((kind, key, undo))

    def rollback(self) -> None:
        while self._ops:
            kind, key, undo = self._ops.pop()
            try:
                undo()
            except Exception:
                _logger.debug("Ignoring rollback error for %s/%r", kind, key, exc_info=True)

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
        *,
        source_path: str = "",
    ) -> None:
        self._host = host
        self.plugin_id = plugin_id
        self.api_version = host.api_version
        self._own = ownership
        self.source_path = str(source_path or "")

    def data_pack(self) -> DataPackManifest | None:
        """Load this plugin's ``data/pack.toml`` manifest (with ``[pack.assets]``), if present."""
        if not self.source_path:
            return None
        from nulz_studio_sdk.data_pack import load_data_pack_manifest  # noqa: PLC0415

        return load_data_pack_manifest(self.source_path, strict_assets=True)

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
        entry_id = self._host.register_rom_definition_source(self.plugin_id, resolved)
        self._own.track(
            "rom_definition_source",
            str(resolved),
            lambda eid=entry_id: self._host.unregister_rom_definition_source(eid),
        )

    def register_rom_image_resolver(self, resolver: RomImageResolver) -> None:
        """Register a dynamic ROM image resolver (fingerprint/layout matching and overlays)."""
        rid = str(getattr(resolver, "resolver_id", "") or "").strip().lower()
        if not rid:
            raise ValueError("RomImageResolver.resolver_id cannot be empty")
        self._host.rom_image_resolvers.register(resolver, replace=False)
        self._own.track(
            "rom_image_resolver",
            rid,
            lambda r=rid: self._host.rom_image_resolvers.unregister(r),
        )

    def register_rom_overlay_provider(self, provider: RomDefinitionOverlayProvider) -> None:
        """Register a ROM definition overlay provider for image-detected patch features."""
        pid = str(getattr(provider, "provider_id", "") or "").strip().lower()
        if not pid:
            raise ValueError("RomDefinitionOverlayProvider.provider_id cannot be empty")
        self._host.rom_overlay_providers.register(provider, replace=False)
        self._own.track(
            "rom_overlay_provider",
            pid,
            lambda p=pid: self._host.rom_overlay_providers.unregister(p),
        )

    def register_rom_builder(self, provider: RomBuilderProvider) -> None:
        """Register a toolkit-free, thread-safe custom ROM builder provider."""
        pid = str(getattr(provider, "provider_id", "") or "").strip().lower()
        if not pid:
            raise ValueError("RomBuilderProvider.provider_id cannot be empty")
        self._host.rom_builders.register(provider, replace=False)
        self._own.track(
            "rom_builder",
            pid,
            lambda p=pid: self._host.rom_builders.unregister(p),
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

    def register_service_action(self, provider: ServiceActionProvider) -> None:
        pid = provider.provider_id.strip().lower()
        self._host.service_actions.register(provider, replace=False)
        self._own.track(
            "service_action",
            pid,
            lambda p=pid: self._host.service_actions.unregister(p),
        )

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
        self._own.track("can_decoder", did, lambda d=did: self._host.can_decoders.unregister(d))

    def register_demo_source(self, provider: DemoSourceProvider) -> None:
        sid = str(getattr(provider, "source_id", "") or "").strip().lower()
        if not sid:
            raise ValueError("DemoSourceProvider.source_id cannot be empty")
        self._host.demo_sources.register(provider, replace=False)
        self._own.track("demo_source", sid, lambda s=sid: self._host.demo_sources.unregister(s))

    def register_dynamic_watch(self, provider: DynamicWatchProvider) -> None:
        pid = str(getattr(provider, "provider_id", "") or "").strip().lower()
        if not pid:
            raise ValueError("DynamicWatchProvider.provider_id cannot be empty")
        self._host.dynamic_watch.register(provider, replace=False)
        self._own.track("dynamic_watch", pid, lambda p=pid: self._host.dynamic_watch.unregister(p))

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
        self,
        preset_id: str,
        profile: VehicleDynoProfile,
    ) -> None:
        pid = str(preset_id or "").strip().lower()
        self._host.dyno_presets.register(pid, profile, replace=False)
        self._own.track("dyno_preset", pid, lambda p=pid: self._host.dyno_presets.unregister(p))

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
        window: Any,  # noqa: ANN401
        ownership: _ScopedOwnership,
    ) -> None:
        self._host = host
        self.plugin_id = plugin_id
        self.api_version = host.api_version
        self.window = window
        self._own = ownership

    @property
    def controller(self) -> Any:  # noqa: ANN401
        """Return the active workbench controller exposed by the window, if available."""
        return getattr(self.window, "controller", None)

    @property
    def dialogs(self) -> Any:  # noqa: ANN401
        """Return the active DialogService exposed by the workbench window, if available."""
        services = getattr(self.window, "services", None)
        return getattr(services, "dialogs", None)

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
    ) -> Any:  # noqa: ANN401
        tid = str(toolbar_id or "").strip()
        if not tid:
            raise ValueError("toolbar_id must be a non-empty string")
        if factory is not None and not callable(factory):
            raise TypeError("toolbar factory must be callable or None")
        window = self.window
        ensure_fn = getattr(window, "ensure_plugin_toolbar", None)
        remove_fn = getattr(window, "remove_plugin_toolbar", None)

        def _cleanup(t: str = tid, rem: object = remove_fn) -> None:
            if callable(rem):
                rem(t)

        self._own.track("toolbar", tid, _cleanup)
        if not callable(ensure_fn):
            return None
        tb = ensure_fn(tid, str(title or tid))
        if factory is not None:
            factory(tb)
        return tb

    def _register_window_callback(
        self,
        *,
        kind: str,
        key: object,
        reg_attr: str,
        unreg_attr: str,
        fn: Callable[..., Any],
    ) -> None:
        window = self.window
        reg_fn = getattr(window, reg_attr, None)
        unreg_fn = getattr(window, unreg_attr, None)

        def _cleanup(cb: Callable[..., Any] = fn, unreg: object = unreg_fn) -> None:
            if callable(unreg):
                unreg(cb)

        self._own.track(kind, key, _cleanup)
        if callable(reg_fn):
            reg_fn(fn)

    def register_status_bar_contributor(
        self,
        contributor_id: str,
        fn: Callable[..., Any],
    ) -> None:
        cid = str(contributor_id or "").strip()
        if not cid:
            raise ValueError("contributor_id must be a non-empty string")
        if not callable(fn):
            raise TypeError("status bar contributor must be callable")
        self._register_window_callback(
            kind="status_bar_contributor",
            key=cid,
            reg_attr="register_status_bar_contributor",
            unreg_attr="unregister_status_bar_contributor",
            fn=fn,
        )

    def register_protocol_info_contributor(
        self,
        contributor_id: str,
        fn: Callable[..., Any],
    ) -> None:
        cid = str(contributor_id or "").strip()
        if not cid:
            raise ValueError("contributor_id must be a non-empty string")
        if not callable(fn):
            raise TypeError("protocol info contributor must be callable")
        self._register_window_callback(
            kind="protocol_info_contributor",
            key=cid,
            reg_attr="register_protocol_info_contributor",
            unreg_attr="unregister_protocol_info_contributor",
            fn=fn,
        )

    def register_chrome_sync_listener(self, fn: Callable[..., Any]) -> None:
        if not callable(fn):
            raise TypeError("chrome sync listener must be callable")
        self._register_window_callback(
            kind="_chrome_sync_listener",
            key=id(fn),
            reg_attr="register_chrome_sync_listener",
            unreg_attr="unregister_chrome_sync_listener",
            fn=fn,
        )

    def register_theme_listener(self, fn: Callable[..., Any]) -> None:
        if not callable(fn):
            raise TypeError("theme listener must be callable")
        self._register_window_callback(
            kind="_theme_listener",
            key=id(fn),
            reg_attr="register_theme_listener",
            unreg_attr="unregister_theme_listener",
            fn=fn,
        )

    def register_menu_state_listener(self, fn: Callable[..., Any]) -> None:
        if not callable(fn):
            raise TypeError("menu state listener must be callable")
        self._register_window_callback(
            kind="_menu_state_listener",
            key=id(fn),
            reg_attr="register_menu_state_listener",
            unreg_attr="unregister_menu_state_listener",
            fn=fn,
        )

    def register_can_rx_listener(
        self,
        arb_id: int | None,
        fn: Callable[[int, bytes], None],
        *,
        live_only: bool = True,
    ) -> None:
        """Subscribe to incoming CAN frames on the GUI thread with automatic cleanup on unload.

        When ``live_only`` is True (default), synthetic Demo and Replay frames are ignored.
        """
        if arb_id is not None and (isinstance(arb_id, bool) or not isinstance(arb_id, int)):
            raise TypeError(f"arb_id must be int or None, got {type(arb_id).__name__}")
        if not callable(fn):
            raise TypeError("CAN RX listener must be callable")
        win_reg = getattr(self.window, "register_can_rx_listener", None)
        win_unreg = getattr(self.window, "unregister_can_rx_listener", None)
        if callable(win_reg):

            def _win_cleanup(
                cb: Callable[[int, bytes], None] = fn, rem: object = win_unreg
            ) -> None:
                if callable(rem):
                    rem(cb)

            self._own.track("_can_rx_listener", (arb_id, id(fn)), _win_cleanup)
            win_reg(arb_id, fn, live_only=bool(live_only))
            return

        ctrl = self.controller
        add_fn = getattr(ctrl, "add_pump_can_rx_listener", None)
        rem_fn = getattr(ctrl, "remove_pump_can_rx_listener", None)

        def _cleanup(cb: Callable[[int, bytes], None] = fn, rem: object = rem_fn) -> None:
            if callable(rem):
                rem(cb)

        self._own.track("_can_rx_listener", (arb_id, id(fn)), _cleanup)
        if callable(add_fn):
            add_fn(arb_id, fn, live_only=bool(live_only))

    def register_bus_lifecycle_listener(self, fn: Callable[[str], None]) -> None:
        """Subscribe to bus lifecycle events on the GUI thread with automatic cleanup on unload."""
        if not callable(fn):
            raise TypeError("bus lifecycle listener must be callable")
        self._register_window_callback(
            kind="_bus_lifecycle_listener",
            key=id(fn),
            reg_attr="register_bus_lifecycle_listener",
            unreg_attr="unregister_bus_lifecycle_listener",
            fn=fn,
        )

    def play_audio_cue(self, cue_id: str) -> None:
        """Play a standard workbench audio cue (for example ``stream_start`` / ``stream_stop``)."""
        play_fn = getattr(self.window, "play_audio_cue", None)
        if callable(play_fn):
            play_fn(str(cue_id or "").strip())

    def register_shutdown_listener(self, fn: Callable[[], None]) -> None:
        if not callable(fn):
            raise TypeError("shutdown listener must be callable")
        self._register_window_callback(
            kind="_shutdown_listener",
            key=id(fn),
            reg_attr="register_shutdown_listener",
            unreg_attr="unregister_shutdown_listener",
            fn=fn,
        )

    def override_services(
        self,
        *,
        dialogs: Any = None,  # noqa: ANN401
        plugin_catalog: Any = None,  # noqa: ANN401
        updates: Any = None,  # noqa: ANN401
    ) -> Callable[[], None]:
        """Push a scoped WorkbenchServices override rolled back automatically on unload."""
        window = self.window
        override_fn = getattr(window, "override_services", None)
        if not callable(override_fn):
            return lambda: None
        undo = override_fn(
            dialogs=dialogs,
            plugin_catalog=plugin_catalog,
            updates=updates,
        )
        undone = False

        def _safe_undo() -> None:
            nonlocal undone
            if undone:
                return
            undone = True
            if getattr(window, "closed", False):
                return
            if callable(undo):
                with contextlib.suppress(RuntimeError):
                    undo()

        self._own.track("_service_override", id(_safe_undo), _safe_undo)
        return _safe_undo

    def get_plugin_settings(self) -> dict[str, Any]:
        return self._host.get_plugin_settings(self.plugin_id)

    def set_plugin_settings(self, data: Mapping[str, Any]) -> None:
        self._host.set_plugin_settings(self.plugin_id, data)

    def add_cleanup(self, callback: Callable[[], None]) -> None:
        """Register an idempotent cleanup callback invoked when UI rolls back or unloads."""
        if not callable(callback):
            raise TypeError("cleanup callback must be callable")
        self._own.track("_cleanup", id(callback), callback)


__all__ = [
    "CORE_PLUGIN_ID",
    "CoreLoadSpec",
    "PluginContext",
    "PluginRecord",
    "PluginState",
    "UiPluginContext",
    "_ScopedOwnership",
    "build_duplicate_record",
    "copy_settings_mapping",
    "is_plugin_disabled",
    "record_key",
]
