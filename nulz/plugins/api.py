"""Toolkit-free public Plugin API contracts, registries, and API version helpers.

All core workbench extension points live here so built-in and external plugins
can register transports, protocols, ROM formats, checksums, log formats,
diagnostics, presets, event rules, scaled-axis tracker bindings, MCP extensions,
and future flash/live-tuning backends without importing PySide6.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
import ast
from dataclasses import dataclass, field
import math
import operator
import re
from typing import Any, Callable, Mapping, Protocol, Sequence, runtime_checkable

from nulz.csv_log import LogFormatProvider, LogFormatRegistry
from nulz.diagnostics import DiagnosticsProvider, DiagnosticTargetSpec
from nulz.events import EventRecord
from nulz.protocols.base import ProtocolProvider, ProtocolRegistry
from nulz.road_dyno import VehicleDynoProfile
from nulz.rom.checksums import ChecksumProvider, ChecksumRegistry
from nulz.rom.providers import RomFormatProvider, RomFormatRegistry
from nulz.transport.base import TransportProvider, TransportRegistry
from nulz.virtuals import VirtualParam
from nulz.workspace import SessionPreset

PLUGIN_API_VERSION = "1.0"

_API_VERSION_RE = re.compile(r"^(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)$")
_PLUGIN_ID_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")

_SAFE_BINOPS: dict[type[ast.operator], Callable[[float, float], float]] = {
    ast.Add: operator.add,
    ast.Sub: operator.sub,
    ast.Mult: operator.mul,
    ast.Div: operator.truediv,
}
_SAFE_UNARYOPS: dict[type[ast.unaryop], Callable[[float], float]] = {
    ast.UAdd: operator.pos,
    ast.USub: operator.neg,
}


def parse_api_version(raw: str) -> tuple[int, int]:
    """Parse a strict ``major.minor`` Plugin API version string."""
    if not isinstance(raw, str):
        raise ValueError(f"api_version must be a string, got {type(raw).__name__}")
    cleaned = raw.strip()
    match = _API_VERSION_RE.fullmatch(cleaned)
    if match is None:
        raise ValueError(f"invalid Plugin API version: {raw!r}")
    return int(match.group(1)), int(match.group(2))


def is_api_compatible(required: str, host: str = PLUGIN_API_VERSION) -> bool:
    """Return True when ``required`` is compatible with ``host`` API version."""
    req_major, req_minor = parse_api_version(required)
    host_major, host_minor = parse_api_version(host)
    return req_major == host_major and req_minor <= host_minor


def validate_plugin_id(plugin_id: str) -> str:
    """Validate and normalize a canonical lowercase plugin identifier."""
    if not isinstance(plugin_id, str):
        raise ValueError("plugin_id must be a string")
    cleaned = plugin_id.strip().lower()
    if not _PLUGIN_ID_RE.fullmatch(cleaned):
        raise ValueError(
            f"invalid plugin_id {plugin_id!r}; expected lowercase [a-z0-9][a-z0-9._-]{{0,63}}"
        )
    return cleaned


@dataclass(frozen=True)
class PluginManifest:
    """Declarative metadata describing one workbench plugin."""

    plugin_id: str
    name: str
    version: str
    api_version: str = PLUGIN_API_VERSION
    description: str = ""
    author: str = ""
    capabilities: tuple[str, ...] = ()
    builtin: bool = False
    source: str = "builtin"
    default_enabled: bool = True
    requires_restart_on_toggle: bool = False
    homepage: str = ""
    tags: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        norm_id = validate_plugin_id(self.plugin_id)
        object.__setattr__(self, "plugin_id", norm_id)
        if not isinstance(self.name, str) or not self.name.strip():
            raise ValueError(f"plugin {norm_id!r}: name must be a non-empty string")
        if not isinstance(self.version, str) or not self.version.strip():
            raise ValueError(f"plugin {norm_id!r}: version must be a non-empty string")
        parse_api_version(self.api_version)
        object.__setattr__(self, "default_enabled", bool(self.default_enabled))
        object.__setattr__(
            self, "requires_restart_on_toggle", bool(self.requires_restart_on_toggle)
        )
        object.__setattr__(self, "homepage", str(self.homepage or "").strip())
        if isinstance(self.tags, str):
            norm_tags = (self.tags.strip(),) if self.tags.strip() else ()
        else:
            norm_tags = tuple(str(t).strip() for t in self.tags if str(t).strip())
        object.__setattr__(self, "tags", norm_tags)


# ---------------------------------------------------------------------------
# Safe arithmetic expression evaluator for declarative scaled-axis rules
# ---------------------------------------------------------------------------


def evaluate_scale_expression(expr: str, x: float = 1.0) -> float:
    """Safely evaluate a linear/affine arithmetic expression over optional ``x``.

    Supports numeric constants, ``x``, parentheses, unary ``+/-``, and binary
    ``+``, ``-``, ``*``, ``/``. Rejects attribute access, calls, and non-finite
    results.
    """
    if not isinstance(expr, str) or not expr.strip():
        raise ValueError("scale expression must be a non-empty string")
    if len(expr) > 256:
        raise ValueError("scale expression exceeds maximum length (256)")
    x_val = float(x)
    if not math.isfinite(x_val):
        raise ValueError("scale expression input x must be finite")
    try:
        tree = ast.parse(expr.strip(), mode="eval")
    except (SyntaxError, RecursionError) as exc:
        raise ValueError(f"invalid scale expression {expr!r}: {exc}") from exc

    def _eval(node: ast.AST) -> float:
        if isinstance(node, ast.Expression):
            return _eval(node.body)
        if isinstance(node, ast.Constant):
            if isinstance(node.value, bool) or not isinstance(node.value, (int, float)):
                raise ValueError(f"unsupported constant {node.value!r} in scale expression")
            val = float(node.value)
            if not math.isfinite(val):
                raise ValueError("non-finite constant in scale expression")
            return val
        if isinstance(node, ast.Name):
            if node.id == "x":
                return x_val
            raise ValueError(f"unknown identifier {node.id!r} in scale expression")
        if isinstance(node, ast.UnaryOp):
            op = _SAFE_UNARYOPS.get(type(node.op))
            if op is None:
                raise ValueError(f"unsupported unary operator in scale expression {expr!r}")
            return op(_eval(node.operand))
        if isinstance(node, ast.BinOp):
            op = _SAFE_BINOPS.get(type(node.op))
            if op is None:
                raise ValueError(f"unsupported operator in scale expression {expr!r}")
            left = _eval(node.left)
            right = _eval(node.right)
            if isinstance(node.op, ast.Div) and right == 0.0:
                raise ValueError(f"division by zero in scale expression {expr!r}")
            val = op(left, right)
            if not math.isfinite(val):
                raise ValueError(f"non-finite result in scale expression {expr!r}")
            return val
        raise ValueError(
            f"unsupported syntax {type(node).__name__} in scale expression {expr!r}"
        )

    try:
        result = _eval(tree)
    except RecursionError as exc:
        raise ValueError(f"scale expression {expr!r} is too deeply nested") from exc
    if not math.isfinite(result):
        raise ValueError(f"non-finite result in scale expression {expr!r}")
    return result


def _expr_uses_x(expr: str) -> bool:
    """Return True when ``expr`` references the AST identifier ``x``."""
    try:
        tree = ast.parse(expr.strip(), mode="eval")
    except (SyntaxError, RecursionError):
        return False
    return any(isinstance(node, ast.Name) and node.id == "x" for node in ast.walk(tree))


def _expr_is_structurally_linear(expr: str) -> bool:
    """Return True iff ``expr`` is structurally degree <= 1 in ``x`` (no x*x or 1/x)."""
    try:
        tree = ast.parse(expr.strip(), mode="eval")
    except (SyntaxError, RecursionError):
        return False

    def _degree(node: ast.AST) -> int | None:
        if isinstance(node, ast.Expression):
            return _degree(node.body)
        if isinstance(node, ast.Constant):
            return 0
        if isinstance(node, ast.Name):
            return 1 if node.id == "x" else None
        if isinstance(node, ast.UnaryOp):
            return _degree(node.operand)
        if isinstance(node, ast.BinOp):
            d_left = _degree(node.left)
            d_right = _degree(node.right)
            if d_left is None or d_right is None:
                return None
            if isinstance(node.op, (ast.Add, ast.Sub)):
                return max(d_left, d_right)
            if isinstance(node.op, ast.Mult):
                total = d_left + d_right
                return total if total <= 1 else None
            if isinstance(node.op, ast.Div):
                return d_left if d_right == 0 else None
        return None

    deg = _degree(tree)
    return deg is not None and deg <= 1


@dataclass(frozen=True)
class AxisBindingRule:
    """Declarative scaled-axis live-tracker binding rule.

    Replaces hardcoded unit heuristics (such as mass-airflow or load scaling
    rules) with plugin-registered declarative rules evaluated in ascending
    ``priority``.
    """

    rule_id: str
    channel_key: str
    units_all: tuple[str, ...] = ()
    units_any: tuple[str, ...] = ()
    scale_expr: str = "1.0"
    priority: int = 100
    match_fn: Callable[[Any, Any], bool] | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.rule_id, str) or not self.rule_id.strip():
            raise ValueError("AxisBindingRule.rule_id must be a non-empty string")
        if not isinstance(self.channel_key, str) or not self.channel_key.strip():
            raise ValueError("AxisBindingRule.channel_key must be a non-empty string")
        # Validate expression eagerly at registration time.
        evaluate_scale_expression(self.scale_expr, 1.0)

    def matches(self, axis: Any, scaling: Any = None) -> bool:
        if self.match_fn is not None:
            return bool(self.match_fn(axis, scaling))
        base_scaling = getattr(axis, "scaling", None)
        eff = base_scaling if base_scaling is not None else scaling
        units = (getattr(eff, "units", "") or "").lower()
        if not units:
            return False
        if self.units_all and not all(tok.lower() in units for tok in self.units_all):
            return False
        if self.units_any and not any(tok.lower() in units for tok in self.units_any):
            return False
        return bool(self.units_all or self.units_any)

    def scale_factor(self) -> float:
        expr = self.scale_expr.strip()
        if _expr_uses_x(expr):
            if not _expr_is_structurally_linear(expr):
                raise ValueError(
                    f"AxisBindingRule {self.rule_id!r} uses non-linear expression "
                    f"{self.scale_expr!r}; use apply(raw_value) instead of scale_factor()"
                )
            zero_val = evaluate_scale_expression(expr, 0.0)
            if abs(zero_val) > 1e-12:
                raise ValueError(
                    f"AxisBindingRule {self.rule_id!r} uses non-homogeneous affine expression "
                    f"{self.scale_expr!r}; use apply(raw_value) instead of scale_factor()"
                )
            return evaluate_scale_expression(expr, 1.0)
        return evaluate_scale_expression(expr, 1.0)

    def apply(self, raw_value: float) -> float:
        expr = self.scale_expr.strip()
        if _expr_uses_x(expr):
            return evaluate_scale_expression(expr, raw_value)
        return float(raw_value) * self.scale_factor()


class AxisBindingRegistry:
    """Priority-ordered registry of declarative ``AxisBindingRule`` entries."""

    def __init__(self, rules: Sequence[AxisBindingRule] = ()) -> None:
        self._rules: dict[str, AxisBindingRule] = {}
        for rule in rules:
            self.register(rule)

    def register(self, rule: AxisBindingRule, *, replace: bool = True) -> None:
        if rule.rule_id in self._rules and not replace:
            raise ValueError(f"axis binding rule {rule.rule_id!r} already registered")
        self._rules[rule.rule_id] = rule

    def unregister(self, rule_id: str) -> None:
        self._rules.pop(rule_id, None)

    def all(self) -> tuple[AxisBindingRule, ...]:
        return tuple(
            sorted(self._rules.values(), key=lambda r: (r.priority, r.rule_id))
        )

    def resolve_rule(self, axis: Any, scaling: Any = None) -> AxisBindingRule | None:
        for rule in self.all():
            if rule.matches(axis, scaling):
                return rule
        return None

    def resolve(self, axis: Any, scaling: Any = None) -> tuple[str | None, float]:
        rule = self.resolve_rule(axis, scaling)
        if rule is None:
            return None, 1.0
        return rule.channel_key, rule.scale_factor()


# ---------------------------------------------------------------------------
# EventRuleProvider & EventRuleRegistry
# ---------------------------------------------------------------------------


class EventRule(ABC):
    """Stateful deterministic transition detector evaluated on every sample."""

    rule_id: str = ""
    event_kinds: tuple[str, ...] = ()

    @abstractmethod
    def reset(self) -> None:
        """Reset internal transition state for a fresh session or timeline."""

    @abstractmethod
    def observe(self, time_s: float, model: Any) -> tuple[EventRecord, ...]:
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
        self._providers: dict[str, EventRuleProvider] = {}
        self._order: list[str] = []
        for provider in providers:
            self.register(provider)

    def register(self, provider: EventRuleProvider, *, replace: bool = True) -> None:
        pid = provider.provider_id.strip().lower()
        if not pid:
            raise ValueError("EventRuleProvider.provider_id cannot be empty")
        if pid in self._providers and not replace:
            raise ValueError(f"event rule provider {pid!r} already registered")
        if pid not in self._providers:
            self._order.append(pid)
        self._providers[pid] = provider

    def unregister(self, provider_id: str) -> None:
        key = provider_id.strip().lower()
        self._providers.pop(key, None)
        if key in self._order:
            self._order.remove(key)

    def providers(self) -> tuple[EventRuleProvider, ...]:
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


# ---------------------------------------------------------------------------
# PresetProvider & PresetRegistry
# ---------------------------------------------------------------------------


class PresetProvider(ABC):
    """Contributes workspace presets, default virtuals, and channel metadata."""

    provider_id: str = ""
    display_name: str = ""
    default_preset_id: str = ""

    def presets(self) -> tuple[SessionPreset, ...]:
        return ()

    def default_virtuals(self) -> tuple[VirtualParam, ...]:
        return ()

    def channel_descriptions(self) -> Mapping[str, str]:
        return {}

    def channel_aliases(self) -> Mapping[str, str]:
        return {}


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


# ---------------------------------------------------------------------------
# DiagnosticsExtensionProvider & DiagnosticsRegistry
# ---------------------------------------------------------------------------


class DiagnosticsExtensionProvider(ABC):
    """Contributes protocol-specific DTC descriptions, module targets, and diagnostic extensions."""

    provider_id: str = ""
    display_name: str = ""

    def dtc_descriptions(self) -> Mapping[str, str]:
        return {}

    def diagnostic_targets(self) -> Sequence[DiagnosticTargetSpec]:
        return ()

    def create_provider(self, session: Any) -> DiagnosticsProvider | None:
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
        self, provider: DiagnosticsExtensionProvider, *, replace: bool = True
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


# ---------------------------------------------------------------------------
# McpExtensionProvider & McpExtensionRegistry
# ---------------------------------------------------------------------------


class McpExtensionProvider(ABC):
    """Contributes extra MCP tools, read-only proxy servers, and agent prompt fragments."""

    extension_id: str = ""
    display_name: str = ""

    def register_tools(self, registry: Any, bridge: Any) -> None:
        """Optionally register additional tools onto the workbench MCP ``ToolRegistry``."""
        del registry, bridge

    def build_readonly_servers(self, agent_settings: Any) -> Mapping[str, Any]:
        """Return ``{server_name: McpProtocolHandler}`` for optional read-only proxies."""
        del agent_settings
        return {}

    def system_prompt_fragment(self, agent_settings: Any = None) -> str:
        """Return an optional domain-specific fragment appended to the agent system prompt."""
        del agent_settings
        return ""


class McpExtensionRegistry:
    """Ordered registry of ``McpExtensionProvider`` plugins."""

    def __init__(self, providers: Sequence[McpExtensionProvider] = ()) -> None:
        self._providers: dict[str, McpExtensionProvider] = {}
        self._order: list[str] = []
        for provider in providers:
            self.register(provider)

    def register(self, provider: McpExtensionProvider, *, replace: bool = True) -> None:
        eid = provider.extension_id.strip().lower()
        if not eid:
            raise ValueError("McpExtensionProvider.extension_id cannot be empty")
        if eid in self._providers and not replace:
            raise ValueError(f"MCP extension {eid!r} already registered")
        if eid not in self._providers:
            self._order.append(eid)
        self._providers[eid] = provider

    def unregister(self, extension_id: str) -> None:
        key = extension_id.strip().lower()
        self._providers.pop(key, None)
        if key in self._order:
            self._order.remove(key)

    def providers(self) -> tuple[McpExtensionProvider, ...]:
        return tuple(self._providers[eid] for eid in self._order if eid in self._providers)

    def register_all_tools(self, registry: Any, bridge: Any) -> None:
        for provider in self.providers():
            provider.register_tools(registry, bridge)

    def build_readonly_servers(self, agent_settings: Any) -> dict[str, Any]:
        merged: dict[str, Any] = {}
        for provider in self.providers():
            servers = provider.build_readonly_servers(agent_settings) or {}
            for name, handler in servers.items():
                if name and handler is not None:
                    merged[str(name)] = handler
        return merged

    def system_prompt_fragments(self, agent_settings: Any = None) -> tuple[str, ...]:
        out: list[str] = []
        for provider in self.providers():
            frag = (provider.system_prompt_fragment(agent_settings) or "").strip()
            if frag:
                out.append(frag)
        return tuple(out)


# ---------------------------------------------------------------------------
# Future extension interface stubs: FlashProvider & LiveTuningProvider
# ---------------------------------------------------------------------------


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
    - ``read_battery_voltage(connection) -> float | None``
    - ``write_blocks(connection, image, blocks, *, confirmed=False, on_progress=None) -> FlashResult``
    - ``recover_ecu(connection, backup_image, *, confirmed=False, on_progress=None) -> FlashResult``
    - ``verify_rom(connection, image, *, on_progress=None) -> FlashResult`` (optional ``on_progress``)
    """

    provider_id: str
    display_name: str
    supported_ecus: tuple[str, ...]

    def read_rom(self, connection: Any, *, on_progress: Callable[[int, int], None] | None = None) -> bytes:
        ...

    def write_rom(
        self,
        connection: Any,
        image: bytes,
        *,
        confirmed: bool = False,
        on_progress: Callable[[int, int], None] | None = None,
    ) -> FlashResult:
        ...

    def verify_rom(self, connection: Any, image: bytes) -> FlashResult:
        ...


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

    def supports_rom(self, rom_def: Any) -> bool:
        ...

    def create_manager(
        self,
        session: Any,
        controller: Any,
        **kwargs: Any,
    ) -> Any:
        ...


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

    def for_rom(self, rom_def: Any) -> tuple[LiveTuningProvider, ...]:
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
                continue
        return tuple(matched)


# ---------------------------------------------------------------------------
# CanFrameDecoderProvider & CanFrameDecoderRegistry
# ---------------------------------------------------------------------------


@runtime_checkable
class CanFrameDecoderProvider(Protocol):
    """Plugin contract for decoding live or replayed CAN frames into channels.

    Required attributes/methods:
    - ``decoder_id: str``
    - ``display_name: str``
    - ``decode_frame(can_id, data, *, is_extended_id=False, timestamp=0.0) -> Mapping[str, Any] | None``

    Optional attributes/methods recognized by workbench consumers:
    - ``priority: int`` (ascending evaluation order; default ``100``)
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
    ) -> Mapping[str, Any] | None:
        ...


class CanFrameDecoderRegistry:
    """Priority-ordered registry of ``CanFrameDecoderProvider`` plugins."""

    def __init__(self, providers: Sequence[CanFrameDecoderProvider] = ()) -> None:
        self._providers: dict[str, CanFrameDecoderProvider] = {}
        self._order: list[str] = []
        for provider in providers:
            self.register(provider)

    def register(
        self, provider: CanFrameDecoderProvider, *, replace: bool = True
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
                can_id, is_extended_id=is_extended_id
            ):
                continue
            decoded = provider.decode_frame(
                can_id,
                data,
                is_extended_id=is_extended_id,
                timestamp=timestamp,
            )
            if decoded:
                merged.update(decoded)
        return merged

    def reset_all(self) -> None:
        """Invoke optional ``reset()`` on every registered CAN frame decoder."""
        for provider in self.providers():
            reset_fn = getattr(provider, "reset", None)
            if callable(reset_fn):
                reset_fn()


# ---------------------------------------------------------------------------
# LogParamAliasRegistry
# ---------------------------------------------------------------------------


class LogParamAliasRegistry:
    """Maps external logger parameter IDs (e.g. RomRaider logparams) to canonical channel keys."""

    def __init__(self, aliases: Mapping[str, str] | None = None) -> None:
        self._aliases: dict[str, str] = {}
        self._ci_index: dict[str, str] = {}
        if aliases:
            self.register_many(aliases)

    def register(
        self, alias: str, channel_key: str, *, replace: bool = True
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
        self, aliases: Mapping[str, str], *, replace: bool = True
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
                raise ValueError(
                    f"channel_key for logparam alias {norm_alias!r} cannot be empty"
                )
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


# ---------------------------------------------------------------------------
# DynoPresetRegistry
# ---------------------------------------------------------------------------


class DynoPresetRegistry:
    """Ordered registry of plugin-contributed Road Dyno vehicle profiles."""

    def __init__(
        self, presets: Mapping[str, VehicleDynoProfile] | None = None
    ) -> None:
        self._presets: dict[str, VehicleDynoProfile] = {}
        self._order: list[str] = []
        if presets:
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


# ---------------------------------------------------------------------------
# WorkbenchPlugin protocol
# ---------------------------------------------------------------------------


@runtime_checkable
class WorkbenchPlugin(Protocol):
    """Top-level plugin contract supporting split core (headless) and UI registration."""

    manifest: PluginManifest

    def register_core(self, ctx: Any) -> None:
        """Register toolkit-free capabilities on ``PluginContext``."""
        ...

    # Optional UI entry point (only invoked when a Qt workbench window is active):
    # def register_ui(self, ctx: UiPluginContext) -> None: ...


__all__ = [
    "AxisBindingRegistry",
    "AxisBindingRule",
    "CanFrameDecoderProvider",
    "CanFrameDecoderRegistry",
    "ChecksumProvider",
    "ChecksumRegistry",
    "DiagnosticsExtensionProvider",
    "DiagnosticsProvider",
    "DiagnosticsRegistry",
    "DiagnosticTargetSpec",
    "DynoPresetRegistry",
    "EventRule",
    "EventRuleProvider",
    "EventRuleRegistry",
    "FlashProvider",
    "FlashRegistry",
    "FlashResult",
    "LiveTuningProvider",
    "LiveTuningRegistry",
    "LogFormatProvider",
    "LogFormatRegistry",
    "LogParamAliasRegistry",
    "McpExtensionProvider",
    "McpExtensionRegistry",
    "PLUGIN_API_VERSION",
    "PluginManifest",
    "PresetProvider",
    "PresetRegistry",
    "ProtocolProvider",
    "ProtocolRegistry",
    "RomFormatProvider",
    "RomFormatRegistry",
    "TransportProvider",
    "TransportRegistry",
    "VehicleDynoProfile",
    "WorkbenchPlugin",
    "evaluate_scale_expression",
    "is_api_compatible",
    "parse_api_version",
    "validate_plugin_id",
]
