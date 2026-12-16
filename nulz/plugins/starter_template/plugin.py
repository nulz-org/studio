"""Minimal starter plugin implementing Workbench Plugin API v1.0."""

from __future__ import annotations

import math
from typing import Any

from tools.can_dashboard.events import EventRecord
from tools.can_dashboard.extensions import StatusPillSpec
from tools.can_dashboard.plugins.api import (
    PLUGIN_API_VERSION,
    EventRule,
    EventRuleProvider,
    PluginManifest,
    PresetProvider,
)
from tools.can_dashboard.plugins.host import PluginContext, UiPluginContext
from tools.can_dashboard.workspace import SessionPreset, neutral_default_workspace


class _HighRpmEventRule(EventRule):
    """Sample event rule flagging RPM crossings above a configurable threshold."""

    rule_id = "example.starter.high_rpm"
    event_kinds = ("High RPM",)

    def __init__(self, threshold_rpm: float = 6500.0) -> None:
        self._threshold = float(threshold_rpm)
        self._active = False

    def reset(self) -> None:
        self._active = False

    def observe(self, time_s: float, model: Any) -> tuple[EventRecord, ...]:
        rpm = model.value("rpm")
        if not isinstance(rpm, (int, float)) or isinstance(rpm, bool) or not math.isfinite(rpm):
            return ()
        above = float(rpm) >= self._threshold
        if above != self._active:
            self._active = above
            if above:
                return (
                    EventRecord(
                        time=time_s,
                        kind="High RPM",
                        label=f"RPM >= {int(self._threshold)}",
                        source="auto",
                    ),
                )
        return ()


class StarterEventRuleProvider(EventRuleProvider):
    provider_id = "example.starter.events"
    display_name = "Starter High-RPM Rule"
    event_kinds = ("High RPM",)

    def create_rules(self) -> tuple[EventRule, ...]:
        return (_HighRpmEventRule(),)


class StarterPresetProvider(PresetProvider):
    provider_id = "example.starter.presets"
    display_name = "Starter Workspace Preset"
    default_preset_id = None

    def presets(self) -> tuple[SessionPreset, ...]:
        return (
            SessionPreset(
                id="example-starter-overview",
                name="Starter Overview",
                description="Clean starter layout contributed by example.starter.",
                workspace=neutral_default_workspace(),
            ),
        )


class StarterPlugin:
    """Reference starter plugin built strictly on the public Plugin API v1.0."""

    manifest = PluginManifest(
        plugin_id="example.starter",
        name="Starter Example Plugin",
        version="1.0.0",
        api_version=PLUGIN_API_VERSION,
        description=(
            "Minimal reference plugin demonstrating Plugin API v1.0 "
            "event rules, presets, and UI cleanup."
        ),
        author="Workbench SDK",
        capabilities=("event_rule", "preset", "status_pill"),
        builtin=False,
        source="starter_template",
    )

    def register_core(self, ctx: PluginContext) -> None:
        ctx.register_event_rule(StarterEventRuleProvider())
        ctx.register_preset(StarterPresetProvider())

    def register_ui(self, ctx: UiPluginContext) -> None:
        from PySide6.QtWidgets import QLabel

        pill_ref: dict[str, Any] = {"widget": None}

        def _cleanup() -> None:
            pill_ref["widget"] = None

        ctx.add_cleanup(_cleanup)

        def _make_pill(parent: Any) -> QLabel:
            lbl = QLabel("STARTER", parent)
            lbl.setToolTip("Contributed by example.starter plugin")
            pill_ref["widget"] = lbl
            return lbl

        ctx.register_status_pill(
            StatusPillSpec(
                pill_id="example.starter.pill",
                label="STARTER",
                tooltip="Starter plugin status indicator",
                order=90,
                factory=_make_pill,
            )
        )


def create_plugin() -> StarterPlugin:
    """Plugin entrypoint referenced by ``plugin.toml``."""
    return StarterPlugin()
