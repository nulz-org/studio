"""Toolkit-free Service Action (Active Test / Work Support / Routine Control) SDK contracts."""

from __future__ import annotations

import math
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import TYPE_CHECKING, Any, Literal

from nulz_studio_sdk.protocols import ProtocolError, ProtocolSession

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping, Sequence

ServiceActionCategory = Literal["active_test", "work_support", "routine"]
ServiceActionParamKind = Literal["int", "float", "bool", "enum", "string", "bytes"]
ServiceActionStatus = Literal["idle", "running", "completed", "stopped", "failed", "cancelled"]

_VALID_CATEGORIES: frozenset[str] = frozenset({"active_test", "work_support", "routine"})
_VALID_PARAM_KINDS: frozenset[str] = frozenset({"int", "float", "bool", "enum", "string", "bytes"})
_EMPTY_MAPPING: Mapping[str, Any] = MappingProxyType({})


class ServiceActionError(ProtocolError):
    """Base error raised for service action validation or execution failures."""


class ServiceActionSafetyError(ServiceActionError):
    """Raised when active-TX or safety gates forbid executing a service action."""


class ServiceActionConfirmationError(ServiceActionSafetyError):
    """Raised when an operator-confirmed action is invoked without ``confirmed=True``."""


class ServiceActionConflictError(ServiceActionError):
    """Raised when an action conflicts with an already-active mutually exclusive action."""


class ServiceActionPreconditionError(ServiceActionError):
    """Raised when one or more blocking preconditions fail before starting an action."""

    def __init__(
        self,
        message: str,
        *,
        results: tuple[ServiceActionPreconditionResult, ...] = (),
    ) -> None:
        super().__init__(message)
        self.results = tuple(results)


@dataclass(frozen=True)
class ServiceActionParamChoice:
    """One allowed choice for an ``enum`` service action parameter."""

    value: int | float | str | bool
    label: str
    description: str = ""

    def __post_init__(self) -> None:
        if not isinstance(self.label, str) or not self.label.strip():
            raise ValueError("ServiceActionParamChoice.label must be a non-empty string")


@dataclass(frozen=True)
class ServiceActionParamSpec:
    """Typed parameter definition for a diagnostic service action."""

    name: str
    label: str
    kind: ServiceActionParamKind = "int"
    default: int | float | bool | str | bytes | None = None
    min_value: float | None = None
    max_value: float | None = None
    step: float | None = None
    unit: str = ""
    choices: tuple[ServiceActionParamChoice, ...] = ()
    required: bool = True
    description: str = ""
    min_length: int | None = None
    max_length: int | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.name, str) or not self.name.strip():
            raise ValueError("ServiceActionParamSpec.name must be a non-empty string")
        if not isinstance(self.label, str) or not self.label.strip():
            raise ValueError(f"parameter {self.name!r}: label must be a non-empty string")
        if self.kind not in _VALID_PARAM_KINDS:
            raise ValueError(f"parameter {self.name!r}: unsupported kind {self.kind!r}")
        if (
            self.min_value is not None
            and self.max_value is not None
            and self.min_value > self.max_value
        ):
            raise ValueError(f"parameter {self.name!r}: min_value cannot exceed max_value")
        if (
            self.min_length is not None
            and self.max_length is not None
            and self.min_length > self.max_length
        ):
            raise ValueError(f"parameter {self.name!r}: min_length cannot exceed max_length")
        if self.kind == "enum" and not self.choices:
            raise ValueError(f"parameter {self.name!r}: enum parameter requires choices")

    def _validate_int(self, value: object) -> int:
        if isinstance(value, bool) or not isinstance(value, int):
            raise ServiceActionError(
                f"parameter {self.name!r}: expected int, got {type(value).__name__}"
            )
        if self.min_value is not None and value < self.min_value:
            raise ServiceActionError(
                f"parameter {self.name!r}: {value} is below minimum {self.min_value}"
            )
        if self.max_value is not None and value > self.max_value:
            raise ServiceActionError(
                f"parameter {self.name!r}: {value} exceeds maximum {self.max_value}"
            )
        return value

    def _validate_float(self, value: object) -> float:
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise ServiceActionError(
                f"parameter {self.name!r}: expected float, got {type(value).__name__}"
            )
        num = float(value)
        if not math.isfinite(num):
            raise ServiceActionError(f"parameter {self.name!r}: value must be finite")
        if self.min_value is not None and num < self.min_value:
            raise ServiceActionError(
                f"parameter {self.name!r}: {num} is below minimum {self.min_value}"
            )
        if self.max_value is not None and num > self.max_value:
            raise ServiceActionError(
                f"parameter {self.name!r}: {num} exceeds maximum {self.max_value}"
            )
        return num

    def _validate_enum(self, value: object) -> int | float | str | bool:
        for choice in self.choices:
            if type(choice.value) is type(value) and choice.value == value:
                return choice.value
        allowed = ", ".join(repr(choice.value) for choice in self.choices)
        raise ServiceActionError(
            f"parameter {self.name!r}: value {value!r} not in allowed choices ({allowed})"
        )

    def _validate_sized(self, value: object) -> str | bytes:
        if self.kind == "string":
            if not isinstance(value, str):
                raise ServiceActionError(
                    f"parameter {self.name!r}: expected str, got {type(value).__name__}"
                )
            typed: str | bytes = value
        elif isinstance(value, bytearray):
            typed = bytes(value)
        elif isinstance(value, bytes):
            typed = value
        else:
            raise ServiceActionError(
                f"parameter {self.name!r}: expected bytes, got {type(value).__name__}"
            )
        length = len(typed)
        if self.min_length is not None and length < self.min_length:
            raise ServiceActionError(
                f"parameter {self.name!r}: length {length} is below minimum {self.min_length}"
            )
        if self.max_length is not None and length > self.max_length:
            raise ServiceActionError(
                f"parameter {self.name!r}: length {length} exceeds maximum {self.max_length}"
            )
        return typed

    def validate_value(self, value: object) -> int | float | bool | str | bytes:
        """Validate and normalize ``value`` against this parameter specification."""
        if self.kind == "int":
            return self._validate_int(value)
        if self.kind == "float":
            return self._validate_float(value)
        if self.kind == "bool":
            if not isinstance(value, bool):
                raise ServiceActionError(
                    f"parameter {self.name!r}: expected bool, got {type(value).__name__}"
                )
            return value
        if self.kind == "enum":
            return self._validate_enum(value)
        return self._validate_sized(value)


@dataclass(frozen=True)
class ServiceActionPreconditionResult:
    """Outcome of evaluating one live or manual service action precondition."""

    precondition_id: str
    label: str
    passed: bool
    blocking: bool
    detail: str = ""
    observed_value: Any = None


@dataclass(frozen=True)
class ServiceActionPrecondition:
    """Declarative live telemetry or manual precondition checked before running an action."""

    precondition_id: str
    label: str
    description: str = ""
    channel_key: str = ""
    min_value: float | None = None
    max_value: float | None = None
    equals: float | int | bool | str | None = None
    predicate: Callable[[Mapping[str, Any]], bool] | None = None
    blocking: bool = True
    manual: bool = False

    def __post_init__(self) -> None:
        if not isinstance(self.precondition_id, str) or not self.precondition_id.strip():
            raise ValueError("ServiceActionPrecondition.precondition_id must be non-empty")
        if not isinstance(self.label, str) or not self.label.strip():
            raise ValueError("ServiceActionPrecondition.label must be non-empty")
        if self.predicate is None and not self.channel_key.strip():
            object.__setattr__(self, "manual", True)

    def _evaluate_numeric_bounds(self, observed: object) -> tuple[bool, str]:
        if isinstance(observed, bool) or not isinstance(observed, (int, float)):
            return False, f"{self.channel_key}={observed!r} is non-numeric"
        num = float(observed)
        if not math.isfinite(num):
            return False, f"{self.channel_key} is non-finite"
        if self.min_value is not None and num < self.min_value:
            return False, f"{self.channel_key}={num:g} < {self.min_value:g}"
        if self.max_value is not None and num > self.max_value:
            return False, f"{self.channel_key}={num:g} > {self.max_value:g}"
        return True, f"{self.channel_key}={num:g}"

    def _evaluate_channel(self, live_values: Mapping[str, Any]) -> ServiceActionPreconditionResult:
        if self.channel_key not in live_values or live_values[self.channel_key] is None:
            return ServiceActionPreconditionResult(
                precondition_id=self.precondition_id,
                label=self.label,
                passed=False,
                blocking=self.blocking,
                detail=f"channel {self.channel_key!r} unavailable",
            )
        observed = live_values[self.channel_key]
        if self.equals is not None:
            passed = observed == self.equals
            detail = (
                f"{self.channel_key}={observed!r}"
                if passed
                else f"{self.channel_key}={observed!r} (expected {self.equals!r})"
            )
        else:
            passed, detail = self._evaluate_numeric_bounds(observed)
        return ServiceActionPreconditionResult(
            precondition_id=self.precondition_id,
            label=self.label,
            passed=passed,
            blocking=self.blocking,
            detail=detail,
            observed_value=observed,
        )

    def evaluate(self, live_values: Mapping[str, Any]) -> ServiceActionPreconditionResult:
        """Evaluate this precondition against ``live_values``."""
        if self.predicate is not None:
            try:
                passed = bool(self.predicate(live_values))
                detail = "ok" if passed else (self.description or "predicate returned False")
            except Exception as exc:  # noqa: BLE001
                passed = False
                detail = f"check error: {exc}"
            return ServiceActionPreconditionResult(
                precondition_id=self.precondition_id,
                label=self.label,
                passed=passed,
                blocking=self.blocking,
                detail=detail,
            )
        if self.channel_key.strip():
            return self._evaluate_channel(live_values)
        return ServiceActionPreconditionResult(
            precondition_id=self.precondition_id,
            label=self.label,
            passed=True,
            blocking=False,
            detail=self.description or "manual operator check",
        )


@dataclass(frozen=True)
class ServiceActionSpec:
    """Declarative descriptor for one Active Test, Work Support, or Routine Control procedure."""

    action_id: str
    name: str
    category: ServiceActionCategory
    target_id: str
    description: str = ""
    group: str = ""
    mutex_group: str = ""
    exclusive_target: bool = False
    parameters: tuple[ServiceActionParamSpec, ...] = ()
    preconditions: tuple[ServiceActionPrecondition, ...] = ()
    safety_warning: str = ""
    requires_confirmation: bool = True
    commits_nvm: bool = False
    requires_keepalive: bool = False
    keepalive_interval_s: float = 1.5
    supports_update: bool = False
    supports_poll: bool = False
    poll_interval_s: float = 0.5
    timeout_s: float = 5.0
    order: int = 100

    def __post_init__(self) -> None:
        if not isinstance(self.action_id, str) or not self.action_id.strip():
            raise ValueError("ServiceActionSpec.action_id must be a non-empty string")
        if not isinstance(self.name, str) or not self.name.strip():
            raise ValueError(f"service action {self.action_id!r}: name must be non-empty")
        if self.category not in _VALID_CATEGORIES:
            raise ValueError(
                f"service action {self.action_id!r}: unsupported category {self.category!r}"
            )
        if not isinstance(self.target_id, str) or not self.target_id.strip():
            raise ValueError(f"service action {self.action_id!r}: target_id must be non-empty")
        seen_params: set[str] = set()
        for param in self.parameters:
            if param.name in seen_params:
                raise ValueError(
                    f"service action {self.action_id!r}: duplicate parameter {param.name!r}"
                )
            seen_params.add(param.name)
        if self.keepalive_interval_s <= 0:
            raise ValueError(f"service action {self.action_id!r}: keepalive_interval_s must be > 0")
        if self.poll_interval_s <= 0:
            raise ValueError(f"service action {self.action_id!r}: poll_interval_s must be > 0")
        if self.timeout_s <= 0:
            raise ValueError(f"service action {self.action_id!r}: timeout_s must be > 0")

    def validate_params(self, raw_params: Mapping[str, Any] | None) -> dict[str, Any]:
        """Validate ``raw_params`` against ``self.parameters`` and apply defaults."""
        provided = dict(raw_params) if raw_params is not None else {}
        known = {param.name for param in self.parameters}
        unknown = sorted(set(provided) - known)
        if unknown:
            raise ServiceActionError(
                f"service action {self.action_id!r}: unknown parameter(s): {', '.join(unknown)}"
            )
        resolved: dict[str, Any] = {}
        for param in self.parameters:
            if param.name in provided and provided[param.name] is not None:
                resolved[param.name] = param.validate_value(provided[param.name])
            elif param.default is not None:
                resolved[param.name] = param.validate_value(param.default)
            elif param.required:
                raise ServiceActionError(
                    f"service action {self.action_id!r}: missing required parameter {param.name!r}"
                )
        return resolved


@dataclass(frozen=True)
class ServiceActionResult:
    """Structured result returned by start/update/poll/stop of a service action."""

    action_id: str
    status: ServiceActionStatus
    message: str = ""
    values: Mapping[str, Any] = field(default_factory=lambda: _EMPTY_MAPPING)
    raw_hex: str = ""
    completed: bool = True
    warnings: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if not isinstance(self.values, MappingProxyType):
            object.__setattr__(self, "values", MappingProxyType(dict(self.values)))
        object.__setattr__(self, "warnings", tuple(str(w) for w in self.warnings if str(w).strip()))


@dataclass(frozen=True)
class ServiceActionEvent:
    """Lifecycle event emitted by ``ServiceActionRunner``."""

    action_id: str
    target_id: str
    status: ServiceActionStatus
    message: str = ""
    result: ServiceActionResult | None = None
    keepalive_count: int = 0


class ServiceActionProvider(ABC):
    """Plugin contract exposing Active Tests, Work Support, and Routine Control actions."""

    provider_id: str = ""
    display_name: str = ""

    @abstractmethod
    def actions(self) -> Sequence[ServiceActionSpec]:
        """Return all declarative service action descriptors offered by this provider."""

    def actions_for_target(self, target_id: str) -> tuple[ServiceActionSpec, ...]:
        """Return service actions applicable to ``target_id``."""
        want = target_id.strip().lower()
        return tuple(spec for spec in self.actions() if spec.target_id.strip().lower() == want)

    def check_preconditions(
        self,
        session: ProtocolSession,
        action_id: str,
        *,
        live_values: Mapping[str, Any] = _EMPTY_MAPPING,
    ) -> tuple[ServiceActionPreconditionResult, ...]:
        """Evaluate declarative preconditions for ``action_id`` against ``live_values``."""
        del session
        spec = next((a for a in self.actions() if a.action_id == action_id), None)
        if spec is None:
            raise ServiceActionError(f"unknown service action: {action_id!r}")
        return tuple(pre.evaluate(live_values) for pre in spec.preconditions)

    @abstractmethod
    def start_action(
        self,
        session: ProtocolSession,
        action_id: str,
        params: Mapping[str, Any],
        *,
        confirmed: bool = False,
        timeout_s: float | None = None,
    ) -> ServiceActionResult:
        """Start or execute one service action on an active TX ``ProtocolSession``."""

    def update_action(
        self,
        session: ProtocolSession,
        action_id: str,
        params: Mapping[str, Any],
        *,
        timeout_s: float | None = None,
    ) -> ServiceActionResult:
        """Optionally update parameters of an already-running Active Test."""
        del session, params, timeout_s
        raise ServiceActionError(f"service action {action_id!r} does not support live updates")

    def poll_action(
        self,
        session: ProtocolSession,
        action_id: str,
        *,
        timeout_s: float | None = None,
    ) -> ServiceActionResult:
        """Optionally poll status/progress of a running routine or work-support action."""
        del session, timeout_s
        raise ServiceActionError(f"service action {action_id!r} does not support status polling")

    @abstractmethod
    def stop_action(
        self,
        session: ProtocolSession,
        action_id: str,
        *,
        timeout_s: float | None = None,
    ) -> ServiceActionResult:
        """Stop an active test / routine and return control to the ECU."""

    def keepalive(
        self,
        session: ProtocolSession,
        action_id: str,
        *,
        timeout_s: float = 0.5,
    ) -> None:
        """Send periodic TesterPresent keepalive while ``action_id`` remains active."""
        del action_id
        tester_present = getattr(session, "tester_present", None)
        if callable(tester_present):
            tester_present(suppress_response=False, timeout_s=timeout_s)


class ServiceActionRegistry:
    """Ordered registry of ``ServiceActionProvider`` plugins."""

    def __init__(self, providers: Sequence[ServiceActionProvider] = ()) -> None:
        self._providers: dict[str, ServiceActionProvider] = {}
        self._order: list[str] = []
        for provider in providers:
            self.register(provider)

    def register(self, provider: ServiceActionProvider, *, replace: bool = True) -> None:
        pid = provider.provider_id.strip().lower()
        if not pid:
            raise ValueError("ServiceActionProvider.provider_id cannot be empty")
        if pid in self._providers and not replace:
            raise ValueError(f"service action provider {pid!r} already registered")
        if pid not in self._providers:
            self._order.append(pid)
        self._providers[pid] = provider

    def unregister(self, provider_id: str) -> None:
        key = provider_id.strip().lower()
        self._providers.pop(key, None)
        if key in self._order:
            self._order.remove(key)

    def get(self, provider_id: str) -> ServiceActionProvider | None:
        return self._providers.get(provider_id.strip().lower())

    def providers(self) -> tuple[ServiceActionProvider, ...]:
        return tuple(self._providers[pid] for pid in self._order if pid in self._providers)

    def all_actions(
        self,
        *,
        target_id: str | None = None,
        category: ServiceActionCategory | None = None,
    ) -> tuple[tuple[ServiceActionProvider, ServiceActionSpec], ...]:
        want_target = (
            target_id.strip().lower() if target_id is not None and target_id.strip() else None
        )
        out: list[tuple[ServiceActionProvider, ServiceActionSpec]] = []
        seen_ids: set[str] = set()
        for provider in self.providers():
            items = (
                provider.actions_for_target(want_target)
                if want_target is not None
                else provider.actions()
            )
            for spec in items:
                if category is not None and spec.category != category:
                    continue
                if spec.action_id in seen_ids:
                    continue
                seen_ids.add(spec.action_id)
                out.append((provider, spec))
        out.sort(key=lambda pair: (pair[1].order, pair[1].category, pair[1].name.lower()))
        return tuple(out)

    def resolve_action(
        self,
        action_id: str,
    ) -> tuple[ServiceActionProvider, ServiceActionSpec] | None:
        want = action_id.strip()
        for provider in self.providers():
            for spec in provider.actions():
                if spec.action_id == want:
                    return provider, spec
        return None


__all__ = [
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
    "ServiceActionSafetyError",
    "ServiceActionSpec",
    "ServiceActionStatus",
]
