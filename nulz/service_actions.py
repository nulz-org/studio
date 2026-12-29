"""Toolkit-free host service-action helpers bridging ``ServiceActionRunner`` and ``CanTxGate``."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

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

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping

    from nulz.mcp.bridge import CanTxApprovalDecision, CanTxConfirmationRequest, CanTxGate


def _collect_duck_typed_values(model: Any) -> dict[str, Any]:  # noqa: ANN401
    all_keys_fn = getattr(model, "all_keys", None)
    latest_fn = getattr(model, "latest", None)
    if not (callable(all_keys_fn) and callable(latest_fn)):
        return {}
    keys = all_keys_fn()
    if not isinstance(keys, (list, tuple, set, frozenset)):
        return {}
    return {
        key: val
        for key in keys
        if isinstance(key, str) and key and (val := latest_fn(key)) is not None
    }


def collect_live_channel_values(model: Any) -> dict[str, Any]:  # noqa: ANN401
    """Collect a snapshot of latest channel values from a ``TelemetryModel``."""
    if model is None:
        return {}
    out: dict[str, Any] = {}
    for layer_name in ("logparam_values", "raw", "external_values", "protocol_values", "values"):
        layer = getattr(model, layer_name, None)
        if isinstance(layer, dict):
            out.update(
                {
                    key: val
                    for key, val in layer.items()
                    if isinstance(key, str) and key and val is not None
                }
            )
    numeric_fn = getattr(model, "numeric_values", None)
    if callable(numeric_fn):
        nums = numeric_fn()
        if isinstance(nums, dict):
            out.update(nums)
    else:
        out.update(_collect_duck_typed_values(model))

    from nulz.model import _VALUE_ALIASES  # noqa: PLC0415

    for alias_key, target_key in _VALUE_ALIASES.items():
        if alias_key not in out and target_key in out:
            out[alias_key] = out[target_key]
    return out


def build_can_tx_gate_adapter(
    gate: CanTxGate,
    confirmer: Callable[[CanTxConfirmationRequest], CanTxApprovalDecision] | None,
    *,
    interface: str = "",
    bitrate: int = 500_000,
    source_generation: int | None = None,
) -> Callable[[ServiceActionSpec, Mapping[str, Any]], tuple[bool, str]]:
    """Adapt ``CanTxGate`` into the ``tx_gate`` callback expected by ``ServiceActionRunner``."""
    from nulz.mcp.bridge import CanTxConfirmationRequest  # noqa: PLC0415

    def _check(spec: ServiceActionSpec, params: Mapping[str, Any]) -> tuple[bool, str]:
        param_desc = ", ".join(f"{k}={v!r}" for k, v in sorted(params.items()))
        rationale = f"{spec.name} on {spec.target_id}"
        if param_desc:
            rationale = f"{rationale} ({param_desc})"
        if spec.safety_warning:
            rationale = f"{rationale} - {spec.safety_warning}"
        req = CanTxConfirmationRequest(
            kind="control_connection",
            action=f"service_action:{spec.action_id}",
            rationale=rationale,
            interface=interface or "diagnostic",
            bitrate=int(bitrate),
            ack_mode=True,
            allow_session_grant=not (spec.commits_nvm or spec.requires_confirmation),
            source_generation=source_generation,
        )
        approved, detail, _used_grant = gate.evaluate(req, confirmer)
        return approved, detail

    return _check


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
    "ServiceActionRunner",
    "ServiceActionSafetyError",
    "ServiceActionSpec",
    "ServiceActionStatus",
    "build_can_tx_gate_adapter",
    "collect_live_channel_values",
]
