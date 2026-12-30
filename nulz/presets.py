"""Built-in 8-tab Demo Preset workspace and derived virtual parameters for nulz."""

from __future__ import annotations

from typing import TYPE_CHECKING

from nulz._presets_demo_tabs import build_demo_tabs
from nulz.virtuals import VirtualParam
from nulz.workspace import WORKSPACE_VERSION, SessionPreset, Workspace

if TYPE_CHECKING:
    from collections.abc import Collection

BUILTIN_PRESET_ID = "demo-preset"
BUILTIN_PRESET_NAME = "Demo Preset"
BUILTIN_PRESET_DESCRIPTION = (
    "Built-in 8-tab telemetry showcase covering Overview, Fuel, Ignition & Knock, "
    "Boost & VVT, Transient & Idle, Safety & Pressures, Pull & Dyno, and Dynamics."
)


def default_virtuals() -> tuple[VirtualParam, ...]:
    """Return stateless built-in derived virtual (fx) parameters for the Demo Preset."""
    return (
        VirtualParam(
            id="vp-total-trim",
            name="Total Fuel Trim",
            alias="total_trim_pct",
            formula="stft_pct + ltft_pct",
            unit="%",
            digits=2,
            description="Combined short-term and long-term fuel trim correction (%).",
        ),
        VirtualParam(
            id="vp-lambda-eq",
            name="Lambda",
            alias="lambda_eq",
            formula="afr / 14.7",
            unit="lambda",
            digits=3,
            description="Equivalence ratio (lambda) derived from gasoline AFR.",
        ),
        VirtualParam(
            id="vp-lambda-error",
            name="Lambda Error",
            alias="lambda_error_pct",
            formula="((afr - target_afr) / target_afr) * 100",
            unit="%",
            digits=2,
            description="Percentage fueling error relative to commanded target AFR.",
        ),
        VirtualParam(
            id="vp-afr-error",
            name="AFR Error",
            alias="afr_error",
            formula="afr - target_afr",
            unit="AFR",
            digits=2,
            description="Measured AFR minus commanded target AFR.",
        ),
        VirtualParam(
            id="vp-boost-kpa",
            name="Manifold Gauge",
            alias="manifold_gauge_kpa",
            formula="manifold_kpa - baro_kpa",
            unit="kPa",
            digits=1,
            description="Manifold pressure relative to ambient barometric pressure (kPa).",
        ),
        VirtualParam(
            id="vp-boost-error",
            name="Boost Error",
            alias="boost_error_kpa",
            formula="(manifold_kpa - baro_kpa) - target_boost_kpa",
            unit="kPa",
            digits=1,
            description="Measured manifold gauge pressure minus commanded target boost (kPa).",
        ),
        VirtualParam(
            id="vp-diff-fuel-press",
            name="Diff Fuel Pressure",
            alias="diff_fuel_pressure_kpa",
            formula="fuel_pressure_kpa - manifold_kpa",
            unit="kPa",
            digits=1,
            description="Differential fuel pressure across injectors (fuel rail minus MAP, kPa).",
        ),
        VirtualParam(
            id="vp-rear-slip",
            name="Rear Wheel Slip",
            alias="rear_slip_pct",
            formula=(
                "if((wheel_speed_fl_kmh + wheel_speed_fr_kmh) > 10, "
                "(((wheel_speed_rl_kmh + wheel_speed_rr_kmh) - "
                "(wheel_speed_fl_kmh + wheel_speed_fr_kmh)) / "
                "(wheel_speed_fl_kmh + wheel_speed_fr_kmh)) * 100, 0)"
            ),
            unit="%",
            digits=2,
            description="Rear axle longitudinal wheel speed slip relative to front axle (%).",
        ),
    )


def default_workspace() -> Workspace:
    """Return the built-in 8-tab Demo Preset workspace."""
    tabs = build_demo_tabs()
    return Workspace(
        version=WORKSPACE_VERSION,
        active_tab_id=tabs[0].id,
        tabs=tabs,
        color_mode="significant",
        colors={},
        virtuals=default_virtuals(),
    )


def builtin_presets() -> tuple[SessionPreset, ...]:
    """Return the read-only catalog of built-in session presets."""
    return (
        SessionPreset(
            id=BUILTIN_PRESET_ID,
            name=BUILTIN_PRESET_NAME,
            workspace=default_workspace(),
            description=BUILTIN_PRESET_DESCRIPTION,
            builtin=True,
        ),
    )


def user_preset_id_for_name(name: str) -> str:
    """Return the canonical ``user-<slug>`` identifier for a user-saved session name."""
    slug = "".join(ch if ch.isalnum() else "-" for ch in name.strip().lower()).strip("-")
    return f"user-{slug or 'session'}"


def validate_user_preset_id(
    name: str,
    protected_ids: Collection[str],
    *,
    preset_id: str | None = None,
) -> tuple[str | None, str]:
    """Return ``(preset_id, '')`` when valid, or ``(None, error_message)`` on reserved collision."""
    pid = preset_id or user_preset_id_for_name(name)
    if pid in protected_ids:
        return None, f'Session ID "{pid}" is reserved by a built-in or plugin preset.'
    return pid, ""


__all__ = [
    "BUILTIN_PRESET_DESCRIPTION",
    "BUILTIN_PRESET_ID",
    "BUILTIN_PRESET_NAME",
    "builtin_presets",
    "default_virtuals",
    "default_workspace",
    "user_preset_id_for_name",
    "validate_user_preset_id",
]
