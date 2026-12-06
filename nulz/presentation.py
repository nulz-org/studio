"""Panels, hero cards, and hover descriptions of the v3 dashboard metrics."""

from __future__ import annotations

from dataclasses import dataclass
from functools import lru_cache

from tools.can_dashboard.descriptions import describe
from tools.logs import can_telemetry


@dataclass(frozen=True)
class Metric:
    key: str
    label: str
    unit: str = ""
    digits: int = 1
    hexadecimal: bool = False


HERO = (
    Metric("rpm", "ENGINE SPEED", "RPM", 0),
    Metric("vehicle_speed_kmh", "VEHICLE SPEED", "km/h", 1),
    "normalized_load",
    "final_timing",
    "maf_total",
    Metric("injection_average_ms", "INJECTION CALC", "ms", 2),
    Metric("coolant", "COOLANT", "degC", 0),
    Metric("app_180_pct", "PEDAL", "%", 1),
    Metric("target_afr", "TARGET AFR", "AFR", 2),
    Metric("gear", "SELECTOR", "", 0),
    Metric("tcm_gear", "GEAR", "", 0),
    Metric("selected_map", "SELECTED MAP", "", 0),
    Metric("zero_to_100_s", "0-100 KM/H", "s", 2),
    Metric("hundred_to_200_s", "100-200 KM/H", "s", 2),
)
OPTIONAL_HERO_KEYS = frozenset({
    "app_180_pct",
    "target_afr",
    "gear",
    "tcm_gear",
    "selected_map",
    "zero_to_100_s",
    "hundred_to_200_s",
})
TABS = (
    ("Primary", (
        "Air and fuel",
        "Ignition, throttle, and CVTC",
        "Injection and knock",
        "Temperatures and context",
    )),
    ("Extended", (
        "Torque and requests",
        "CVTC detail",
        "Trims and supply",
        "Protocol and diagnostics",
        "Vehicle dynamics",
    )),
    ("Watch", (
        "Dynamic Watch",
    )),
)
PANEL_CODE_METRICS = {
    "Air and fuel": (
        (65, Metric("target_afr", "Target AFR", "AFR", 2)),
        (66, Metric("lambda_error_b1_pct", "Lambda error B1", "%", 1)),
        (67, Metric("lambda_error_b2_pct", "Lambda error B2", "%", 1)),
    ),
    "Ignition, throttle, and CVTC": (
        (25, Metric("app_180_pct", "Accelerator pedal 0x180", "%", 1)),
        (35, Metric("throttle_monitor_182", "Throttle monitor 0x182", "cnt", 0)),
    ),
    "Injection and knock": (
        (25, Metric("injection_average_ms", "Injection pulse avg", "ms", 2)),
        (26, Metric("idc_b1_pct", "Injector duty B1", "%", 1)),
        (27, Metric("idc_b2_pct", "Injector duty B2", "%", 1)),
    ),
    "Temperatures and context": (
        (5, Metric("coolant", "Coolant temperature", "degC", 0)),
        (40, Metric("stock_rpm", "Stock CAN RPM", "RPM", 0)),
        (50, Metric("gear", "Selector")),
        (60, Metric("tcm_gear", "Gear", "", 0)),
        (70, Metric("selected_map", "Selected map", "", 0)),
        (100, Metric("ascd_button", "ASCD input")),
        (110, Metric("dashboard_state", "Dashboard state")),
        (115, Metric("mil_on_551", "MIL active", "", 0)),
        (120, Metric("gps_lat", "GPS latitude", "deg", 6)),
        (130, Metric("gps_lon", "GPS longitude", "deg", 6)),
        (140, Metric("gps_status", "GPS source")),
    ),
    "Trims and supply": (
        (15, Metric("total_fuel_trim_b1_pct", "Total fuel trim B1", "%", 1)),
        (16, Metric("total_fuel_trim_b2_pct", "Total fuel trim B2", "%", 1)),
    ),
    "Vehicle dynamics": (
        (10, Metric("lateral_g", "Lateral G", "g*", 3)),
        (20, Metric("longitudinal_g", "Longitudinal G", "g", 3)),
        (30, Metric("yaw_rate_deg_s", "Yaw rate", "deg/s*", 2)),
        (40, Metric("steering_angle_deg", "Steering angle", "deg", 1)),
        (50, Metric("wheel_speed_fl_kmh", "Wheel speed FL", "km/h*", 2)),
        (60, Metric("wheel_speed_fr_kmh", "Wheel speed FR", "km/h*", 2)),
        (70, Metric("wheel_speed_rl_kmh", "Wheel speed RL", "km/h*", 2)),
        (80, Metric("wheel_speed_rr_kmh", "Wheel speed RR", "km/h*", 2)),
        (90, Metric("rear_wheel_slip_pct", "Rear wheel slip", "%", 1)),
        (100, Metric("brake_pressure_raw", "Brake pressure", "raw", 0)),
        (110, Metric("brake_switch", "Brake switch", "", 0)),
        (120, Metric("vdc_status_raw", "VDC status", "raw", 0)),
    ),
    "Dynamic Watch": (
        (10, Metric("watch_status", "Watch session")),
        (20, Metric("watch_echo", "Watch echo")),
        (30, Metric("watch_slots", "Active slots", "", 0)),
        (40, Metric("watch_rate", "Watch divider")),
        (50, Metric("watch_unknown", "Unknown watch frames", "", 0)),
    ),
}
_PANEL_ALIASES = {
    "Throttle sensors and protocol": "Protocol and diagnostics",
    "Learning and knock state": "Protocol and diagnostics",
}


@dataclass(frozen=True)
class Presentation:
    tabs: tuple
    hero: tuple
    descriptions: dict

    @property
    def default_hero(self):
        return tuple(
            metric.key
            for metric in self.hero
            if metric.key not in OPTIONAL_HERO_KEYS
        )

    def describe(self, key):
        return self.descriptions.get(key) or describe(key)


def field_metric(field, label):
    dashboard = field["dashboard"]
    return Metric(
        can_telemetry.engineering_key(field["name"]),
        label,
        can_telemetry.display_unit(field),
        dashboard["digits"],
        dashboard.get("hexadecimal", False),
    )


def build(schema=None):
    """Build dashboard presentation from a v3 wire schema."""
    if schema is None:
        schema = can_telemetry.load_schema(can_telemetry.DEFAULT_SCHEMA)
    fields = {}
    rows = {
        title: list(PANEL_CODE_METRICS.get(title, ()))
        for _tab, titles in TABS
        for title in titles
    }
    descriptions = {}
    for field in can_telemetry.schema_fields(schema):
        dashboard = field.get("dashboard")
        if dashboard is None:
            continue
        key = can_telemetry.engineering_key(field["name"])
        fields[key] = field
        if "description" in dashboard:
            descriptions[key] = dashboard["description"]
        panel = dashboard.get("panel")
        if panel is None:
            continue
        panel = _PANEL_ALIASES.get(panel, panel)
        if panel not in rows:
            raise ValueError(f"{field['name']}: no tab shows panel {panel!r}")
        label = dashboard.get("panel_label", dashboard["label"])
        order = dashboard["order"]
        used_orders = {o for o, _m in rows[panel]}
        while order in used_orders:
            order += 1
        rows[panel].append((order, field_metric(field, label)))
    tabs = tuple(
        (
            tab,
            tuple(
                (
                    title,
                    tuple(
                        metric
                        for _order, metric in sorted(
                            rows[title], key=lambda row: row[0]
                        )
                    ),
                )
                for title in titles
            ),
        )
        for tab, titles in TABS
    )
    hero = tuple(
        item
        if isinstance(item, Metric)
        else field_metric(
            fields[item], fields[item]["dashboard"]["label"].upper()
        )
        for item in HERO
        if isinstance(item, Metric) or item in fields
    )
    return Presentation(tabs, hero, descriptions)


@lru_cache(maxsize=None)
def default():
    return build(can_telemetry.load_schema(can_telemetry.DEFAULT_SCHEMA))
