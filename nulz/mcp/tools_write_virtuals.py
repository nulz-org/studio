"""Mutating MCP tools for virtual (fx) channel validation and management."""

from __future__ import annotations

from dataclasses import replace
from typing import TYPE_CHECKING, Any

from nulz.mcp.errors import McpToolError, ValidationError
from nulz.mcp.protocol import ToolRegistry, ToolSpec
from nulz.virtuals import MAX_VIRTUAL_PARAMS, VirtualParam

if TYPE_CHECKING:
    from nulz.mcp.bridge import WorkbenchBridge


def _handle_validate_virtual_formula(
    bridge: WorkbenchBridge, args: dict[str, Any]
) -> dict[str, Any]:
    formula = str(args.get("formula", "")).strip()
    if not formula:
        raise ValidationError("formula is required.")
    alias = str(args.get("alias", "")).strip()

    def _run() -> dict[str, Any]:
        ctrl = bridge.controller()
        engine = ctrl.virtual_engine
        if engine is None:
            raise McpToolError("Channel catalog / virtual engine is not initialized.")
        self_key = f"fx:{alias}" if alias else None
        val = engine.validate_candidate(formula, self_key=self_key)
        return {
            "ok": bool(val.ok),
            "dependencies": list(val.dependencies),
            "error": val.error or None,
        }

    return bridge.invoke(_run)


def _build_virtual_payload(
    action: str, args: dict[str, Any], existing: list[VirtualParam]
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "id": args.get("id"),
        "name": args.get("name"),
        "alias": args.get("alias", ""),
        "formula": args.get("formula"),
        "unit": args.get("unit", ""),
        "digits": int(args.get("digits", 2)),
        "description": args.get("description", ""),
    }
    if action != "update":
        return payload
    target_id = str(args.get("id", "")).strip()
    target_key = str(args.get("key", "")).strip()
    prev = next(
        (
            vp
            for vp in existing
            if (target_id and vp.id == target_id) or (target_key and vp.key == target_key)
        ),
        None,
    )
    if prev is None:
        raise McpToolError("Virtual parameter to update was not found.")
    payload["id"] = prev.id
    if payload["name"] is None:
        payload["name"] = prev.name
    if payload["formula"] is None:
        payload["formula"] = prev.formula
    if "alias" not in args:
        payload["alias"] = prev.alias
    if "unit" not in args:
        payload["unit"] = prev.unit
    if "digits" not in args:
        payload["digits"] = prev.digits
    if "description" not in args:
        payload["description"] = prev.description
    return payload


def _delete_virtual(
    bridge: WorkbenchBridge, existing: list[VirtualParam], args: dict[str, Any]
) -> dict[str, Any]:
    target_id = str(args.get("id", "")).strip()
    target_key = str(args.get("key", "")).strip()
    target_alias = str(args.get("alias", "")).strip()
    kept = [
        vp
        for vp in existing
        if not (
            (target_id and vp.id == target_id)
            or (target_key and vp.key == target_key)
            or (target_alias and vp.effective_alias == target_alias)
        )
    ]
    if len(kept) == len(existing):
        raise McpToolError("Virtual parameter not found.")
    bridge.commit_workspace(
        replace(bridge.workspace(), virtuals=tuple(kept)),
        notice="Removed virtual parameter",
    )
    return {"action": "delete", "remaining": len(kept)}


def _handle_manage_virtual(bridge: WorkbenchBridge, args: dict[str, Any]) -> dict[str, Any]:
    action = str(args.get("action", "")).strip()
    if action not in {"create", "update", "delete"}:
        raise ValidationError("action must be 'create', 'update', or 'delete'.")

    def _run() -> dict[str, Any]:
        ctrl = bridge.controller()
        ws = bridge.workspace()
        engine = ctrl.virtual_engine
        if engine is None:
            raise McpToolError("Virtual engine is not initialized.")
        existing = list(ws.virtuals)
        if action == "delete":
            return _delete_virtual(bridge, existing, args)

        if action == "create" and len(existing) >= MAX_VIRTUAL_PARAMS:
            raise ValidationError(f"Maximum of {MAX_VIRTUAL_PARAMS} virtual parameters reached.")
        payload = _build_virtual_payload(action, args, existing)
        try:
            vp = VirtualParam.from_dict(payload)
        except ValueError as error:
            raise ValidationError(str(error)) from error

        validation = engine.validate_candidate(vp.formula, self_key=vp.key)
        if not validation.ok:
            raise ValidationError(f"Invalid virtual formula: {validation.error}")

        if action == "create":
            if any(item.key == vp.key or item.id == vp.id for item in existing):
                raise ValidationError(
                    f"Virtual parameter with key {vp.key!r} or id {vp.id!r} already exists."
                )
            next_virtuals = (*existing, vp)
        else:
            next_virtuals = tuple(vp if item.id == vp.id else item for item in existing)

        bridge.commit_workspace(
            replace(ws, virtuals=next_virtuals),
            notice=f"{'Created' if action == 'create' else 'Updated'} virtual {vp.key}",
        )
        return {
            "action": action,
            "virtual": vp.to_dict(),
            "key": vp.key,
            "dependencies": list(validation.dependencies),
        }

    return bridge.invoke(_run)


def register_write_virtual_tools(registry: ToolRegistry, bridge: WorkbenchBridge) -> None:
    """Register virtual parameter validation and CRUD MCP tools."""
    registry.register(
        ToolSpec(
            name="validate_virtual_formula",
            description=(
                "Validate a virtual (fx) channel formula against the active channel catalog "
                "without modifying the workspace."
            ),
            input_schema={
                "type": "object",
                "required": ["formula"],
                "properties": {
                    "formula": {"type": "string"},
                    "alias": {"type": "string"},
                },
            },
            handler=lambda args: _handle_validate_virtual_formula(bridge, args),
            read_only=True,
        )
    )

    registry.register(
        ToolSpec(
            name="manage_virtual",
            description=(
                "Create, update, or delete a virtual (fx) parameter in the active workspace."
            ),
            input_schema={
                "type": "object",
                "required": ["action"],
                "properties": {
                    "action": {"type": "string", "enum": ["create", "update", "delete"]},
                    "id": {"type": "string"},
                    "key": {"type": "string"},
                    "name": {"type": "string"},
                    "alias": {"type": "string"},
                    "formula": {"type": "string"},
                    "unit": {"type": "string"},
                    "digits": {"type": "integer"},
                    "description": {"type": "string"},
                },
            },
            handler=lambda args: _handle_manage_virtual(bridge, args),
            read_only=False,
        )
    )
