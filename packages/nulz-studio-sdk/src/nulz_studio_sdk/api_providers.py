"""Event rule, workspace preset, diagnostics, and MCP extension plugin contracts."""

from __future__ import annotations

import threading
from abc import ABC, abstractmethod
from collections.abc import Mapping
from typing import TYPE_CHECKING, Any

from nulz_studio_sdk.diagnostics import DiagnosticsProviderProtocol, DiagnosticTargetSpec

if TYPE_CHECKING:
    from collections.abc import Sequence

    from nulz_studio_sdk.records import EventRecord, VirtualParam
    from nulz_studio_sdk.workspace import SessionPreset


class EventRule(ABC):
    """Stateful deterministic transition detector evaluated on every sample."""

    rule_id: str = ""
    event_kinds: tuple[str, ...] = ()

    @abstractmethod
    def reset(self) -> None:
        """Reset internal transition state for a fresh session or timeline."""

    @abstractmethod
    def observe(
        self,
        time_s: float,
        model: Any,  # noqa: ANN401
    ) -> tuple[EventRecord, ...]:
        """Inspect decoded telemetry state at ``time_s`` and return new events."""


class EventRuleProvider(ABC):
    """Factory registering one or more ``EventRule`` detectors."""

    provider_id: str = ""
    display_name: str = ""
    event_kinds: tuple[str, ...] = ()

    @abstractmethod
    def create_rules(self) -> tuple[EventRule, ...]:
        """Return fresh ``EventRule`` instances for one ``EventDetector``."""


class EventRuleRegistry:
    """Ordered registry of ``EventRuleProvider`` plugins."""

    def __init__(self, providers: Sequence[EventRuleProvider] = ()) -> None:
        self._lock = threading.RLock()
        self._providers: dict[str, EventRuleProvider] = {}
        self._order: list[str] = []
        for provider in providers:
            self.register(provider)

    def register(self, provider: EventRuleProvider, *, replace: bool = True) -> None:
        pid = provider.provider_id.strip().lower()
        if not pid:
            raise ValueError("EventRuleProvider.provider_id cannot be empty")
        with self._lock:
            if pid in self._providers and not replace:
                raise ValueError(f"event rule provider {pid!r} already registered")
            if pid not in self._providers:
                self._order.append(pid)
            self._providers[pid] = provider

    def unregister(self, provider_id: str) -> None:
        key = provider_id.strip().lower()
        with self._lock:
            self._providers.pop(key, None)
            if key in self._order:
                self._order.remove(key)

    def providers(self) -> tuple[EventRuleProvider, ...]:
        with self._lock:
            return tuple(self._providers[pid] for pid in self._order if pid in self._providers)

    def create_rules(self) -> tuple[EventRule, ...]:
        rules: list[EventRule] = []
        for provider in self.providers():
            rules.extend(provider.create_rules())
        return tuple(rules)

    def event_kinds(self) -> tuple[str, ...]:
        kinds: list[str] = ["Manual"]
        for provider in self.providers():
            for kind in provider.event_kinds:
                if kind and kind not in kinds:
                    kinds.append(kind)
        return tuple(kinds)


class PresetProvider(ABC):  # noqa: B024
    """Contributes workspace presets, default virtuals, and channel metadata."""

    provider_id: str = ""
    display_name: str = ""
    default_preset_id: str = ""

    def presets(self) -> tuple[SessionPreset, ...]:
        return ()

    def default_virtuals(self) -> tuple[VirtualParam, ...]:
        return ()

    def channel_descriptions(self) -> Mapping[str, str]:
        return dict[str, str]()

    def channel_aliases(self) -> Mapping[str, str]:
        return dict[str, str]()


class PresetRegistry:
    """Ordered registry of ``PresetProvider`` plugins."""

    def __init__(self, providers: Sequence[PresetProvider] = ()) -> None:
        self._providers: dict[str, PresetProvider] = {}
        self._order: list[str] = []
        for provider in providers:
            self.register(provider)

    def register(self, provider: PresetProvider, *, replace: bool = True) -> None:
        pid = provider.provider_id.strip().lower()
        if not pid:
            raise ValueError("PresetProvider.provider_id cannot be empty")
        if pid in self._providers and not replace:
            raise ValueError(f"preset provider {pid!r} already registered")
        if pid not in self._providers:
            self._order.append(pid)
        self._providers[pid] = provider

    def unregister(self, provider_id: str) -> None:
        key = provider_id.strip().lower()
        self._providers.pop(key, None)
        if key in self._order:
            self._order.remove(key)

    def providers(self) -> tuple[PresetProvider, ...]:
        return tuple(self._providers[pid] for pid in self._order if pid in self._providers)

    def all_presets(self) -> tuple[SessionPreset, ...]:
        seen: set[str] = set()
        out: list[SessionPreset] = []
        for provider in self.providers():
            for preset in provider.presets():
                if preset.id not in seen:
                    seen.add(preset.id)
                    out.append(preset)
        return tuple(out)

    def get_preset(self, preset_id: str) -> SessionPreset | None:
        for preset in self.all_presets():
            if preset.id == preset_id:
                return preset
        return None

    def default_preset(self) -> SessionPreset | None:
        for provider in self.providers():
            if provider.default_preset_id:
                found = self.get_preset(provider.default_preset_id)
                if found is not None:
                    return found
        all_items = self.all_presets()
        return all_items[0] if all_items else None

    def default_virtuals(self) -> tuple[VirtualParam, ...]:
        seen: set[str] = set()
        out: list[VirtualParam] = []
        for provider in self.providers():
            for vp in provider.default_virtuals():
                if vp.id not in seen:
                    seen.add(vp.id)
                    out.append(vp)
        return tuple(out)

    def channel_descriptions(self) -> dict[str, str]:
        merged: dict[str, str] = {}
        for provider in self.providers():
            merged.update(provider.channel_descriptions())
        return merged

    def channel_aliases(self) -> dict[str, str]:
        merged: dict[str, str] = {}
        for provider in self.providers():
            merged.update(provider.channel_aliases())
        return merged


class DiagnosticsExtensionProvider(ABC):  # noqa: B024
    """Contributes protocol-specific DTC descriptions, module targets, and diagnostic extensions."""

    provider_id: str = ""
    display_name: str = ""

    def dtc_descriptions(self) -> Mapping[str, str]:
        return dict[str, str]()

    def dtc_descriptions_for_target(self, target_id: str) -> Mapping[str, str]:
        """Return optional target-scoped DTC descriptions overriding flat lookups."""
        del target_id
        return dict[str, str]()

    def diagnostic_targets(self) -> Sequence[DiagnosticTargetSpec]:
        return ()

    def create_provider(
        self,
        session: Any,  # noqa: ANN401
    ) -> DiagnosticsProviderProtocol | None:
        del session
        return None


class DiagnosticsRegistry:
    """Registry of ``DiagnosticsExtensionProvider`` plugins."""

    def __init__(self, providers: Sequence[DiagnosticsExtensionProvider] = ()) -> None:
        self._providers: dict[str, DiagnosticsExtensionProvider] = {}
        self._order: list[str] = []
        for provider in providers:
            self.register(provider)

    def register(
        self,
        provider: DiagnosticsExtensionProvider,
        *,
        replace: bool = True,
    ) -> None:
        pid = provider.provider_id.strip().lower()
        if not pid:
            raise ValueError("DiagnosticsExtensionProvider.provider_id cannot be empty")
        if pid in self._providers and not replace:
            raise ValueError(f"diagnostics provider {pid!r} already registered")
        if pid not in self._providers:
            self._order.append(pid)
        self._providers[pid] = provider

    def unregister(self, provider_id: str) -> None:
        key = provider_id.strip().lower()
        self._providers.pop(key, None)
        if key in self._order:
            self._order.remove(key)

    def providers(self) -> tuple[DiagnosticsExtensionProvider, ...]:
        return tuple(self._providers[pid] for pid in self._order if pid in self._providers)

    def merged_dtc_descriptions(self) -> dict[str, str]:
        merged: dict[str, str] = {}
        for provider in self.providers():
            for code, text in provider.dtc_descriptions().items():
                if code and text:
                    merged[str(code).strip().upper()] = str(text).strip()
        return merged

    def merged_dtc_descriptions_for_target(self, target_id: str) -> dict[str, str]:
        """Merge target-scoped DTC descriptions for ``target_id`` across registered providers."""
        tid = str(target_id or "").strip()
        if not tid:
            return {}
        merged: dict[str, str] = {}
        tid_lower = tid.lower()
        for provider in self.providers():
            fn = getattr(provider, "dtc_descriptions_for_target", None)
            if not callable(fn):
                continue
            mapping = fn(tid)
            if (not mapping) and tid != tid_lower:
                mapping = fn(tid_lower)
            if isinstance(mapping, Mapping):
                for code, text in mapping.items():
                    if code and text:
                        merged[str(code).strip().upper()] = str(text).strip()
        return merged

    def all_target_dtc_descriptions(self) -> dict[str, dict[str, str]]:
        """Return merged target-scoped DTC tables for every registered diagnostic target."""
        out: dict[str, dict[str, str]] = {}
        for target in self.diagnostic_targets():
            tid = target.target_id.strip()
            if not tid:
                continue
            scoped = self.merged_dtc_descriptions_for_target(tid)
            if scoped:
                out[tid.lower()] = scoped
        return out

    def create_provider(
        self,
        session: Any,  # noqa: ANN401
    ) -> DiagnosticsProviderProtocol | None:
        """Return the first plugin-provided ``DiagnosticsProviderProtocol`` matching ``session``."""
        for provider in self.providers():
            created = provider.create_provider(session)
            if created is not None:
                return created
        return None

    def diagnostic_targets(self) -> tuple[DiagnosticTargetSpec, ...]:
        """Return ordered unique diagnostic targets contributed by plugins."""
        by_id: dict[str, DiagnosticTargetSpec] = {}
        for provider in self.providers():
            targets_fn = getattr(provider, "diagnostic_targets", None)
            if not callable(targets_fn):
                continue
            for target in targets_fn() or ():
                if not isinstance(target, DiagnosticTargetSpec):
                    continue
                tid = target.target_id.strip().lower()
                if not tid or not target.protocol_id.strip():
                    continue
                by_id[tid] = target
        return tuple(
            sorted(
                by_id.values(),
                key=lambda t: (int(t.order), t.name.lower(), t.target_id.lower()),
            )
        )


class McpExtensionProvider(ABC):  # noqa: B024
    """Contributes extra MCP tools, read-only proxy servers, and agent prompt fragments."""

    extension_id: str = ""
    display_name: str = ""

    def register_tools(
        self,
        registry: Any,  # noqa: ANN401
        bridge: Any,  # noqa: ANN401
    ) -> None:
        """Optionally register additional tools onto the workbench MCP ``ToolRegistry``."""
        del registry, bridge

    def build_readonly_servers(
        self,
        agent_settings: Any,  # noqa: ANN401
    ) -> Mapping[str, Any]:
        """Return ``{server_name: McpProtocolHandler}`` for optional read-only proxies."""
        del agent_settings
        return {}

    def system_prompt_fragment(
        self,
        agent_settings: Any = None,  # noqa: ANN401
    ) -> str:
        """Return an optional domain-specific fragment appended to the agent system prompt."""
        del agent_settings
        return ""


class McpExtensionRegistry:
    """Ordered registry of ``McpExtensionProvider`` plugins."""

    def __init__(self, providers: Sequence[McpExtensionProvider] = ()) -> None:
        self._lock = threading.RLock()
        self._providers: dict[str, McpExtensionProvider] = {}
        self._order: list[str] = []
        for provider in providers:
            self.register(provider)

    def register(self, provider: McpExtensionProvider, *, replace: bool = True) -> None:
        eid = provider.extension_id.strip().lower()
        if not eid:
            raise ValueError("McpExtensionProvider.extension_id cannot be empty")
        with self._lock:
            if eid in self._providers and not replace:
                raise ValueError(f"MCP extension {eid!r} already registered")
            if eid not in self._providers:
                self._order.append(eid)
            self._providers[eid] = provider

    def unregister(self, extension_id: str) -> None:
        key = extension_id.strip().lower()
        with self._lock:
            self._providers.pop(key, None)
            if key in self._order:
                self._order.remove(key)

    def providers(self) -> tuple[McpExtensionProvider, ...]:
        with self._lock:
            return tuple(self._providers[eid] for eid in self._order if eid in self._providers)

    def register_all_tools(
        self,
        registry: Any,  # noqa: ANN401
        bridge: Any,  # noqa: ANN401
    ) -> None:
        for provider in self.providers():
            provider.register_tools(registry, bridge)

    def build_readonly_servers(
        self,
        agent_settings: Any,  # noqa: ANN401
    ) -> dict[str, Any]:
        merged: dict[str, Any] = {}
        for provider in self.providers():
            servers = provider.build_readonly_servers(agent_settings) or {}
            for name, handler in servers.items():
                if name and handler is not None:
                    merged[str(name)] = handler
        return merged

    def system_prompt_fragments(
        self,
        agent_settings: Any = None,  # noqa: ANN401
    ) -> tuple[str, ...]:
        out: list[str] = []
        for provider in self.providers():
            frag = (provider.system_prompt_fragment(agent_settings) or "").strip()
            if frag:
                out.append(frag)
        return tuple(out)


__all__ = [
    "DiagnosticsExtensionProvider",
    "DiagnosticsRegistry",
    "EventRule",
    "EventRuleProvider",
    "EventRuleRegistry",
    "McpExtensionProvider",
    "McpExtensionRegistry",
    "PresetProvider",
    "PresetRegistry",
]
