"""Toolkit-free public Plugin API contracts, registries, and API version helpers."""

from __future__ import annotations

import ast
import re
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Protocol, runtime_checkable

from nulz_telemetry.codecs import evaluate_scale_expression

from nulz_studio_sdk.api_providers import (
    DiagnosticsExtensionProvider,
    DiagnosticsRegistry,
    EventRule,
    EventRuleProvider,
    EventRuleRegistry,
    McpExtensionProvider,
    McpExtensionRegistry,
    PresetProvider,
    PresetRegistry,
)
from nulz_studio_sdk.api_runtime import (
    CanFrameDecoderProvider,
    CanFrameDecoderRegistry,
    DemoScenarioSpec,
    DemoSourceMode,
    DemoSourceProvider,
    DemoSourceRegistry,
    DynoPresetRegistry,
    FlashProvider,
    FlashRegistry,
    FlashResult,
    LiveTuningProvider,
    LiveTuningRegistry,
    LogParamAliasRegistry,
)
from nulz_studio_sdk.data_pack import (
    DataPackAsset,
    DataPackManifest,
    load_data_pack_manifest,
    normalize_pack_rel_path,
    validate_plugin_data_pack,
)
from nulz_studio_sdk.diagnostics import (
    DiagnosticsProviderProtocol,
    DiagnosticTargetSpec,
    FreezeFrameField,
    FreezeFrameSnapshot,
)
from nulz_studio_sdk.dynamic_watch import (
    CanWatchConnection,
    DynamicWatchProfileOption,
    DynamicWatchTransportMode,
    StudioDynamicWatchProvider,
    canonical_watch_key,
    provider_ecu_profiles,
    provider_protocol_ids,
    provider_transport_mode,
)
from nulz_studio_sdk.dyno import VehicleDynoProfile
from nulz_studio_sdk.flashing import FlashWriteConstraints, ProtectedWriteWindow
from nulz_studio_sdk.log_formats import LogFormatProvider, LogFormatRegistry
from nulz_studio_sdk.protocols import ProtocolProvider, ProtocolRegistry
from nulz_studio_sdk.rom import (
    VALID_MEMORY_SPACE_KINDS,
    VALID_ROM_BUILDER_ACTION_KINDS,
    VALID_ROM_BUILDER_CALIBRATION_MODES,
    VALID_ROM_BUILDER_DIAGNOSTIC_SEVERITIES,
    VALID_ROM_BUILDER_ERROR_CODES,
    VALID_ROM_BUILDER_FEATURE_OPTION_KINDS,
    VALID_ROM_BUILDER_INT_DISPLAY_FORMATS,
    VALID_ROM_MATCH_KINDS,
    ChecksumProvider,
    ChecksumRegistry,
    ExcludedAddressRange,
    MemoryAllocationSpan,
    MemorySpaceKind,
    MemoryWindowSpec,
    OverlayTableSpec,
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
    RomDefinitionOverlay,
    RomDefinitionOverlayProvider,
    RomDefinitionOverlayRegistry,
    RomFactoryConfigFlag,
    RomFeatureInfo,
    RomFormatProvider,
    RomFormatRegistry,
    RomIdMetadataProtocol,
    RomImageResolution,
    RomImageResolver,
    RomImageResolverRegistry,
    RomLiveTuningMeta,
    RomMatchKind,
    RomVehicleMetadata,
)
from nulz_studio_sdk.service_action_runner import ServiceActionRunner
from nulz_studio_sdk.service_actions import (
    ServiceActionCategory,
    ServiceActionConfirmationError,
    ServiceActionConflictError,
    ServiceActionError,
    ServiceActionEvent,
    ServiceActionParamChoice,
    ServiceActionParamKind,
    ServiceActionParamSpec,
    ServiceActionPrecondition,
    ServiceActionPreconditionError,
    ServiceActionPreconditionResult,
    ServiceActionProvider,
    ServiceActionRegistry,
    ServiceActionResult,
    ServiceActionSafetyError,
    ServiceActionSpec,
    ServiceActionStatus,
)
from nulz_studio_sdk.transport import TransportProvider, TransportRegistry

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence

SDK_VERSION = "1.7.0"
PLUGIN_API_VERSION = ".".join(SDK_VERSION.split(".", 2)[:2])

_API_VERSION_RE = re.compile(r"^(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)$")
_PLUGIN_ID_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")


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
    api_version: str = "1.0"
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
            self,
            "requires_restart_on_toggle",
            bool(self.requires_restart_on_toggle),
        )
        object.__setattr__(self, "homepage", str(self.homepage or "").strip())
        if isinstance(self.tags, str):
            norm_tags = (self.tags.strip(),) if self.tags.strip() else ()
        else:
            norm_tags = tuple(str(t).strip() for t in self.tags if str(t).strip())
        object.__setattr__(self, "tags", norm_tags)


def _expr_uses_x(expr: str) -> bool:
    """Return True when ``expr`` references the AST identifier ``x``."""
    try:
        tree = ast.parse(expr.strip(), mode="eval")
    except (SyntaxError, RecursionError):
        return False
    return any(isinstance(node, ast.Name) and node.id == "x" for node in ast.walk(tree))


def _binop_degree(op: ast.operator, d_left: int, d_right: int) -> int | None:
    if isinstance(op, (ast.Add, ast.Sub)):
        return max(d_left, d_right)
    if isinstance(op, ast.Mult):
        total = d_left + d_right
        return total if total <= 1 else None
    if isinstance(op, ast.Div):
        return d_left if d_right == 0 else None
    return None


def _ast_degree(node: ast.AST) -> int | None:
    result: int | None = None
    if isinstance(node, ast.Expression):
        result = _ast_degree(node.body)
    elif isinstance(node, ast.Constant):
        result = 0
    elif isinstance(node, ast.Name):
        result = 1 if node.id == "x" else None
    elif isinstance(node, ast.UnaryOp):
        result = _ast_degree(node.operand)
    elif isinstance(node, ast.BinOp):
        d_left = _ast_degree(node.left)
        d_right = _ast_degree(node.right)
        if d_left is not None and d_right is not None:
            result = _binop_degree(node.op, d_left, d_right)
    return result


def _expr_is_structurally_linear(expr: str) -> bool:
    """Return True iff ``expr`` is structurally degree <= 1 in ``x`` (no x*x or 1/x)."""
    try:
        tree = ast.parse(expr.strip(), mode="eval")
    except (SyntaxError, RecursionError):
        return False
    deg = _ast_degree(tree)
    return deg is not None and deg <= 1


@dataclass(frozen=True)
class AxisBindingRule:
    """Declarative scaled-axis live-tracker binding rule."""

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
        evaluate_scale_expression(self.scale_expr, 1.0)

    def matches(
        self,
        axis: Any,  # noqa: ANN401
        scaling: Any = None,  # noqa: ANN401
    ) -> bool:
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
        return tuple(sorted(self._rules.values(), key=lambda r: (r.priority, r.rule_id)))

    def resolve_rule(
        self,
        axis: Any,  # noqa: ANN401
        scaling: Any = None,  # noqa: ANN401
    ) -> AxisBindingRule | None:
        for rule in self.all():
            if rule.matches(axis, scaling):
                return rule
        return None

    def resolve(
        self,
        axis: Any,  # noqa: ANN401
        scaling: Any = None,  # noqa: ANN401
    ) -> tuple[str | None, float]:
        rule = self.resolve_rule(axis, scaling)
        if rule is None:
            return None, 1.0
        return rule.channel_key, rule.scale_factor()


@runtime_checkable
class WorkbenchPlugin(Protocol):
    """Top-level plugin contract supporting split core (headless) and UI registration."""

    manifest: PluginManifest

    def register_core(
        self,
        ctx: Any,  # noqa: ANN401
    ) -> None:
        """Register toolkit-free capabilities on ``PluginContext``."""
        ...


__all__ = [
    "PLUGIN_API_VERSION",
    "VALID_MEMORY_SPACE_KINDS",
    "VALID_ROM_BUILDER_ACTION_KINDS",
    "VALID_ROM_BUILDER_CALIBRATION_MODES",
    "VALID_ROM_BUILDER_DIAGNOSTIC_SEVERITIES",
    "VALID_ROM_BUILDER_ERROR_CODES",
    "VALID_ROM_BUILDER_FEATURE_OPTION_KINDS",
    "VALID_ROM_BUILDER_INT_DISPLAY_FORMATS",
    "VALID_ROM_MATCH_KINDS",
    "AxisBindingRegistry",
    "AxisBindingRule",
    "CanFrameDecoderProvider",
    "CanFrameDecoderRegistry",
    "CanWatchConnection",
    "ChecksumProvider",
    "ChecksumRegistry",
    "DataPackAsset",
    "DataPackManifest",
    "DemoScenarioSpec",
    "DemoSourceMode",
    "DemoSourceProvider",
    "DemoSourceRegistry",
    "DiagnosticTargetSpec",
    "DiagnosticsExtensionProvider",
    "DiagnosticsProviderProtocol",
    "DiagnosticsRegistry",
    "DynamicWatchProfileOption",
    "DynamicWatchTransportMode",
    "DynoPresetRegistry",
    "EventRule",
    "EventRuleProvider",
    "EventRuleRegistry",
    "ExcludedAddressRange",
    "FlashProvider",
    "FlashRegistry",
    "FlashResult",
    "FlashWriteConstraints",
    "FreezeFrameField",
    "FreezeFrameSnapshot",
    "LiveTuningProvider",
    "LiveTuningRegistry",
    "LogFormatProvider",
    "LogFormatRegistry",
    "LogParamAliasRegistry",
    "McpExtensionProvider",
    "McpExtensionRegistry",
    "MemoryAllocationSpan",
    "MemorySpaceKind",
    "MemoryWindowSpec",
    "OverlayTableSpec",
    "PluginManifest",
    "PresetProvider",
    "PresetRegistry",
    "ProtectedWriteWindow",
    "ProtocolProvider",
    "ProtocolRegistry",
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
    "RomDefinitionOverlay",
    "RomDefinitionOverlayProvider",
    "RomDefinitionOverlayRegistry",
    "RomFactoryConfigFlag",
    "RomFeatureInfo",
    "RomFormatProvider",
    "RomFormatRegistry",
    "RomIdMetadataProtocol",
    "RomImageResolution",
    "RomImageResolver",
    "RomImageResolverRegistry",
    "RomLiveTuningMeta",
    "RomMatchKind",
    "RomVehicleMetadata",
    "ServiceActionCategory",
    "ServiceActionConfirmationError",
    "ServiceActionConflictError",
    "ServiceActionError",
    "ServiceActionEvent",
    "ServiceActionParamChoice",
    "ServiceActionParamKind",
    "ServiceActionParamSpec",
    "ServiceActionPrecondition",
    "ServiceActionPreconditionError",
    "ServiceActionPreconditionResult",
    "ServiceActionProvider",
    "ServiceActionRegistry",
    "ServiceActionResult",
    "ServiceActionRunner",
    "ServiceActionSafetyError",
    "ServiceActionSpec",
    "ServiceActionStatus",
    "StudioDynamicWatchProvider",
    "TransportProvider",
    "TransportRegistry",
    "VehicleDynoProfile",
    "WorkbenchPlugin",
    "canonical_watch_key",
    "evaluate_scale_expression",
    "is_api_compatible",
    "load_data_pack_manifest",
    "normalize_pack_rel_path",
    "parse_api_version",
    "provider_ecu_profiles",
    "provider_protocol_ids",
    "provider_transport_mode",
    "validate_plugin_data_pack",
    "validate_plugin_id",
]
