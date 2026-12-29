"""Read-only MCP tool exposing plugin-registered Service Actions and safety metadata."""

from __future__ import annotations

import math
from typing import TYPE_CHECKING, Any, Literal

from nulz.mcp.errors import ValidationError
from nulz.mcp.protocol import READ_ONLY_ANNOTATIONS, ToolRegistry, ToolSpec
from nulz.service_actions import ServiceActionRegistry, collect_live_channel_values

if TYPE_CHECKING:
    from collections.abc import Mapping

    from nulz_studio_sdk.service_actions import (
        ServiceActionCategory,
        ServiceActionParamSpec,
        ServiceActionPrecondition,
        ServiceActionProvider,
        ServiceActionSpec,
    )

    from nulz.mcp.bridge import WorkbenchBridge

_VALID_CATEGORIES: tuple[Literal["active_test", "work_support", "routine"], ...] = (
    "active_test",
    "work_support",
    "routine",
)


def _json_safe_value(value: object) -> object:
    if value is None or isinstance(value, (bool, int, str)):
        return value
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, (bytes, bytearray)):
        return bytes(value).hex(" ").upper()
    return str(value)


def _finite_float_or_none(value: float | None) -> float | None:
    if value is None:
        return None
    fval = float(value)
    return fval if math.isfinite(fval) else None


def _serialize_param(param: ServiceActionParamSpec) -> dict[str, Any]:
    row: dict[str, Any] = {
        "name": param.name,
        "label": param.label,
        "kind": param.kind,
        "required": bool(param.required),
        "default": _json_safe_value(param.default),
        "unit": param.unit,
        "description": param.description,
    }
    if param.min_value is not None:
        row["min_value"] = _finite_float_or_none(param.min_value)
    if param.max_value is not None:
        row["max_value"] = _finite_float_or_none(param.max_value)
    if param.step is not None:
        row["step"] = _finite_float_or_none(param.step)
    if param.min_length is not None:
        row["min_length"] = int(param.min_length)
    if param.max_length is not None:
        row["max_length"] = int(param.max_length)
    if param.choices:
        row["choices"] = [
            {
                "value": _json_safe_value(choice.value),
                "label": choice.label,
                "description": choice.description,
            }
            for choice in param.choices
        ]
    return row


def _serialize_precondition(
    pre: ServiceActionPrecondition,
    *,
    live_values: Mapping[str, Any] | None,
) -> dict[str, Any]:
    row: dict[str, Any] = {
        "precondition_id": pre.precondition_id,
        "label": pre.label,
        "description": pre.description,
        "blocking": bool(pre.blocking),
        "manual": bool(pre.manual),
        "channel_key": pre.channel_key or None,
        "has_predicate": pre.predicate is not None,
    }
    if pre.min_value is not None:
        row["min_value"] = _finite_float_or_none(pre.min_value)
    if pre.max_value is not None:
        row["max_value"] = _finite_float_or_none(pre.max_value)
    if pre.equals is not None:
        row["equals"] = _json_safe_value(pre.equals)
    if live_values is not None:
        result = pre.evaluate(live_values)
        row["status"] = {
            "passed": bool(result.passed),
            "blocking": bool(result.blocking),
            "detail": result.detail,
            "observed_value": _json_safe_value(result.observed_value),
        }
    return row


def _serialize_action(
    provider: ServiceActionProvider,
    spec: ServiceActionSpec,
    *,
    live_values: Mapping[str, Any] | None,
) -> dict[str, Any]:
    return {
        "action_id": spec.action_id,
        "name": spec.name,
        "category": spec.category,
        "target_id": spec.target_id,
        "provider_id": provider.provider_id,
        "provider_name": provider.display_name or provider.provider_id,
        "description": spec.description,
        "group": spec.group,
        "order": int(spec.order),
        "safety": {
            "requires_confirmation": bool(spec.requires_confirmation),
            "commits_nvm": bool(spec.commits_nvm),
            "safety_warning": spec.safety_warning,
            "exclusive_target": bool(spec.exclusive_target),
            "mutex_group": spec.mutex_group,
            "requires_keepalive": bool(spec.requires_keepalive),
            "keepalive_interval_s": _finite_float_or_none(spec.keepalive_interval_s),
            "supports_update": bool(spec.supports_update),
            "supports_poll": bool(spec.supports_poll),
            "poll_interval_s": _finite_float_or_none(spec.poll_interval_s),
            "timeout_s": _finite_float_or_none(spec.timeout_s),
        },
        "parameters": [_serialize_param(param) for param in spec.parameters],
        "preconditions": [
            _serialize_precondition(pre, live_values=live_values) for pre in spec.preconditions
        ],
    }


def _parse_category(raw: object) -> ServiceActionCategory | None:
    if raw is None:
        return None
    if not isinstance(raw, str):
        raise ValidationError(f"category must be one of {list(_VALID_CATEGORIES)}")
    cleaned = raw.strip().lower()
    if not cleaned:
        return None
    if cleaned == "active_test":
        return "active_test"
    if cleaned == "work_support":
        return "work_support"
    if cleaned == "routine":
        return "routine"
    raise ValidationError(f"category must be one of {list(_VALID_CATEGORIES)}")


def _handle_list_service_actions(
    bridge: WorkbenchBridge,
    args: dict[str, Any],
) -> dict[str, Any]:
    raw_target = args.get("target_id")
    if raw_target is not None and not isinstance(raw_target, str):
        raise ValidationError("target_id must be a string")
    target_id = raw_target.strip() if isinstance(raw_target, str) and raw_target.strip() else None

    category = _parse_category(args.get("category"))

    raw_search = args.get("search")
    if raw_search is not None and not isinstance(raw_search, str):
        raise ValidationError("search must be a string")
    search = raw_search.strip().lower() if isinstance(raw_search, str) else ""

    raw_eval = args.get("include_precondition_status", False)
    if not isinstance(raw_eval, bool):
        raise ValidationError("include_precondition_status must be a boolean")
    include_precondition_status = raw_eval

    def _collect() -> dict[str, Any]:
        ctrl = bridge.controller()
        host = getattr(ctrl, "plugin_host", None)
        raw_reg: object = getattr(host, "service_actions", None) if host is not None else None
        svc_reg = raw_reg if isinstance(raw_reg, ServiceActionRegistry) else None
        svc_fn = getattr(bridge, "is_service_action_active", None)
        service_active = bool(svc_fn()) if callable(svc_fn) else False
        if svc_reg is None:
            return {
                "count": 0,
                "service_action_active": service_active,
                "execution_supported": False,
                "providers": [],
                "target_ids": [],
                "categories": [],
                "actions": [],
            }

        live_values = (
            collect_live_channel_values(ctrl.model) if include_precondition_status else None
        )
        providers_out = [
            {
                "provider_id": provider.provider_id,
                "display_name": provider.display_name or provider.provider_id,
            }
            for provider in svc_reg.providers()
        ]
        items: list[dict[str, Any]] = []
        for provider, spec in svc_reg.all_actions(target_id=target_id, category=category):
            if search and not (
                search in spec.action_id.lower()
                or search in spec.name.lower()
                or search in spec.target_id.lower()
                or search in spec.group.lower()
                or search in spec.description.lower()
            ):
                continue
            items.append(_serialize_action(provider, spec, live_values=live_values))
        return {
            "count": len(items),
            "service_action_active": service_active,
            "execution_supported": False,
            "providers": providers_out,
            "target_ids": sorted({str(item["target_id"]) for item in items}),
            "categories": sorted({str(item["category"]) for item in items}),
            "actions": items,
        }

    return bridge.invoke(_collect)


def register_service_action_tools(registry: ToolRegistry, bridge: WorkbenchBridge) -> None:
    """Register read-only Service Action discovery MCP tools (no execution permitted)."""
    registry.register(
        ToolSpec(
            name="list_service_actions",
            description=(
                "Read-only discovery of plugin-registered Service Actions (Active Tests, "
                "Work Support, and Service Routines), including target IDs, typed parameter "
                "schemas, safety metadata, and declarative preconditions. Does not execute "
                "service actions or transmit on the bus."
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "target_id": {
                        "type": "string",
                        "description": "Optional diagnostic target_id filter.",
                    },
                    "category": {
                        "type": "string",
                        "enum": list(_VALID_CATEGORIES),
                        "description": "Optional category filter.",
                    },
                    "search": {
                        "type": "string",
                        "description": (
                            "Optional case-insensitive substring filter over action_id, "
                            "name, target_id, group, and description."
                        ),
                    },
                    "include_precondition_status": {
                        "type": "boolean",
                        "default": False,
                        "description": (
                            "When true, passively evaluate declarative preconditions against "
                            "the current live model snapshot without bus transmission."
                        ),
                    },
                },
                "additionalProperties": False,
            },
            handler=lambda args: _handle_list_service_actions(bridge, args),
            read_only=True,
            annotations=READ_ONLY_ANNOTATIONS,
            activity_label=lambda a: (
                f"list_service_actions({a.get('target_id') or a.get('category') or 'all'})"
            ),
        )
    )


__all__ = ["register_service_action_tools"]
