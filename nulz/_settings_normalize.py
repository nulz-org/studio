"""Settings dataclasses, safety constants, and field-level normalizers."""

from __future__ import annotations

import math
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from nulz import units as dashboard_units
from nulz.extensions import (
    DockRegistry,
    WidgetRegistry,
    default_dock_registry,
)
from nulz.model import is_valid_live_can_bitrate
from nulz.version import is_prerelease_version
from nulz.workspace import (
    MAX_PRESETS,
    SessionPreset,
    Workspace,
)

if TYPE_CHECKING:
    from collections.abc import Iterable

SETTINGS_VERSION = 2
THEMES = ("dark", "day")
THEME_ALIASES = {"light": "day"}
DEFAULT_THEME = "dark"
UI_RATES = (10, 20, 30, 60)
DEFAULT_UI_RATE = 60
DEFAULT_MCP_PORT = 47821
AGENT_ENGINES: tuple[str, ...] = (
    "codex",
    "claude",
    "antigravity",
    "cursor",
    "opencode",
    "kimi",
)
MCP_SCOPES: tuple[str, ...] = ("inherit_harness", "dashboard_only")
CLI_TOOL_POLICIES: tuple[str, ...] = ("allow_all", "read_only", "ask", "mcp_only")
CLI_TOOL_POLICY_ALIASES: dict[str, str] = {"full": "allow_all"}
ROM_EDIT_POLICIES: tuple[str, ...] = ("direct_in_memory", "confirm")
UPDATE_CHANNELS: tuple[str, ...] = ("stable", "prerelease")
DEFAULT_UPDATE_CHANNEL = "stable"
TOOLBAR_BUTTON_STYLES: tuple[str, ...] = ("icon_text", "icon_only")
DEFAULT_TOOLBAR_BUTTON_STYLE = "icon_text"
LOG_LEVELS: tuple[str, ...] = ("debug", "info", "warning", "error")
LOG_LEVEL_ALIASES: dict[str, str] = {"warn": "warning"}
DEFAULT_LOG_LEVEL = "info"
HERO_LIMIT = 12
FILE_NAME = "settings.json"
DEFAULT_DOCK_WIDTHS: dict[str, int] = {"channels": 244}
LAST_DIR_KEYS: frozenset[str] = frozenset(
    {
        "replay",
        "rom",
        "compare_rom",
        "defs",
        "session",
        "export_rom",
        "export_csv",
        "export_loop",
        "logs",
        "plugins",
    }
)

# Top-level bus/transport/override keys rejected in flat settings documents and UI-only MCP tools.
# Structured adapter preferences live under ``connection``; ``vprog`` and ``demo`` are never saved.
FORBIDDEN_PERSISTED_KEYS: frozenset[str] = frozenset(
    {
        "channel",
        "can_id",
        "bitrate",
        "ack",
        "listen_only",
        "demo",
        "auto",
        "autostart",
        "trc",
        "replay",
        "profile",
        "tick_divisor",
        "schema",
        "configurations",
        "transport",
        "provider",
        "provider_id",
        "interface",
        "j2534_dll",
        "serial_port",
        "baudrate",
        "external_sensors",
        "transport_options",
        "can_pins",
        "termination_120_ohm",
        "kline_pins",
        "vprog",
    }
)

MAX_DEFINITION_SOURCES = 64


@dataclass(frozen=True)
class HeroChoice:
    key: str
    label: str
    group: str
    description: str = ""

    @property
    def caption(self) -> str:
        return f"{self.group}: {self.label}"


class HeroSelection:
    """Ordered choice of hero cards out of a catalog, bounded by a limit."""

    def __init__(
        self,
        choices: Iterable[HeroChoice],
        selected: Iterable[str],
        limit: int,
    ) -> None:
        self.choices = tuple(choices)
        self.limit = limit
        self._by_key = {choice.key: choice for choice in self.choices}
        self.selected: list[str] = []
        self.replace(selected)

    def replace(self, keys: Iterable[str]) -> None:
        self.selected = []
        for key in keys:
            self.add(key)

    def choice(self, key: str) -> HeroChoice:
        return self._by_key[key]

    def available(self) -> tuple[str, ...]:
        return tuple(choice.key for choice in self.choices if choice.key not in self.selected)

    @property
    def full(self) -> bool:
        return len(self.selected) >= self.limit

    def add(self, key: str) -> bool:
        if key not in self._by_key or key in self.selected or self.full:
            return False
        self.selected.append(key)
        return True

    def remove(self, key: str) -> bool:
        if key not in self.selected:
            return False
        self.selected.remove(key)
        return True

    def move(self, key: str, offset: int) -> bool:
        if key not in self.selected:
            return False
        index = self.selected.index(key)
        target = index + offset
        if not 0 <= target < len(self.selected):
            return False
        self.selected.insert(target, self.selected.pop(index))
        return True


@dataclass(frozen=True)
class ConnectionSettings:
    """Persisted adapter connection preferences (never stores Vprog or demo flags)."""

    provider_id: str = ""
    interface: str = ""
    channel: str = ""
    channel_label: str = ""
    bitrate: int = 0
    listen_only: bool = False
    options: dict[str, Any] = field(default_factory=dict)
    connect_mode: str = "can"
    connect_target_id: str = ""


@dataclass(frozen=True)
class AgentSettings:
    """Persistent non-secret MCP server and embedded agent preferences."""

    mcp_auto_start: bool = True
    mcp_port: int = DEFAULT_MCP_PORT
    engine: str = ""
    cli_paths: dict[str, str] = field(default_factory=dict)
    model: str = ""
    effort: str = ""
    fast: bool = False
    model_parameters: dict[str, str] = field(default_factory=dict)
    mcp_scope: str = "inherit_harness"
    cli_tool_policy: str = "read_only"
    rom_edit_policy: str = "direct_in_memory"
    auto_compact: bool = False
    repo_root: str = ""
    desktop_notifications: bool = True
    engine_profiles: dict[str, dict[str, Any]] = field(default_factory=dict)


@dataclass(frozen=True)
class DefinitionSourceSetting:
    """One ordered ROM definition source entry persisted in settings.json."""

    path: str
    enabled: bool = True


def default_update_channel(app_version: str | None = None) -> str:
    """Return the default update channel for ``app_version`` (or the running build)."""
    if app_version is None:
        import nulz  # noqa: PLC0415

        version = nulz.__version__
    else:
        version = app_version
    return "prerelease" if is_prerelease_version(version) else DEFAULT_UPDATE_CHANNEL


@dataclass(frozen=True)
class Settings:
    theme: str = DEFAULT_THEME
    hero: tuple[str, ...] = ()
    timer: bool = False
    record_trc: bool = False
    ui_rate: int = DEFAULT_UI_RATE
    ui_scale: float = 1.0
    sound_effects: bool = True
    sound_scheme: str = "system"
    sound_overrides: dict[str, str] = field(default_factory=dict)
    dock_widths: dict[str, int] = field(default_factory=lambda: dict(DEFAULT_DOCK_WIDTHS))
    workspace: Workspace | None = None
    presets: tuple[SessionPreset, ...] = ()
    active_preset_id: str = ""
    active_preset_name: str = ""
    catalog_source: str = ""
    logs_dir: str = ""
    last_defs_path: str = ""
    logger_xml_path: str = ""
    definition_sources: tuple[DefinitionSourceSetting, ...] = ()
    definition_sources_configured: bool = False
    definition_plugin_priority: int | None = None
    last_rom_path: str = ""
    last_dirs: dict[str, str] = field(default_factory=dict)
    show_fps_overlay: bool = False
    unit_system: str = dashboard_units.DEFAULT_UNIT_SYSTEM
    channel_units: dict[str, str] = field(default_factory=dict)
    agent: AgentSettings = field(default_factory=AgentSettings)
    connection: ConnectionSettings = field(default_factory=ConnectionSettings)
    auto_connect: bool = False
    auto_check_updates: bool = True
    update_channel: str = field(default_factory=default_update_channel)
    update_channel_explicit: bool = False
    skipped_version: str = ""
    skipped_plugin_releases: dict[str, str] = field(default_factory=dict)
    plugin_catalog_hint_dismissed: bool = False
    disabled_plugins: tuple[str, ...] = ()
    enabled_plugins: tuple[str, ...] = ()
    plugin_dirs: tuple[str, ...] = ()
    plugin_settings: dict[str, dict[str, Any]] = field(default_factory=dict)
    dynamic_watch_selections: dict[str, dict[str, Any]] = field(default_factory=dict)
    toolbar_button_style: str = DEFAULT_TOOLBAR_BUTTON_STYLE
    dock_layout_state: str = ""
    window_state: str = ""
    window_geometry: str = ""
    dock_hover_open: bool = False
    log_level: str = DEFAULT_LOG_LEVEL
    telemetry_enabled: bool = True
    telemetry_id: str = ""


def normalize_ui_scale(raw: object) -> float:
    """Clamp UI scale factor to safe readable range [0.85, 2.0]."""
    if isinstance(raw, (int, float)) and not isinstance(raw, bool):
        val = float(raw)
        if 0.85 <= val <= 2.0:
            return round(val, 2)
    return 1.0


def normalize_sound_scheme(raw: object) -> str:
    """Normalize sound pack scheme to 'system' or 'synth'."""
    if isinstance(raw, str):
        cleaned = raw.strip().lower()
        if cleaned in {"system", "synth"}:
            return cleaned
    return "system"


def normalize_log_level(raw: object) -> str:
    """Normalize application log level to one of ('debug', 'info', 'warning', 'error')."""
    if isinstance(raw, str):
        cleaned = raw.strip().lower()
        mapped = LOG_LEVEL_ALIASES.get(cleaned, cleaned)
        if mapped in LOG_LEVELS:
            return mapped
    return DEFAULT_LOG_LEVEL


def normalize_dock_layout_state(raw: object) -> str:
    """Normalize base64-encoded dock layout state blob."""
    if isinstance(raw, str):
        cleaned = raw.strip()
        if len(cleaned) <= 131072 and cleaned.isascii():
            return cleaned
    return ""


def normalize_skipped_version(raw: object) -> str:
    """Normalize a skipped release SemVer string, or return '' when absent/invalid."""
    if not isinstance(raw, str):
        return ""
    cleaned = raw.strip()
    if not cleaned or len(cleaned) > 64:
        return ""
    from nulz.updater import parse_semver  # noqa: PLC0415

    try:
        return parse_semver(cleaned).canonical
    except ValueError:
        return ""


def normalize_sound_overrides(raw: object) -> dict[str, str]:
    """Normalize per-cue sound override map."""
    if not isinstance(raw, Mapping):
        return {}
    out: dict[str, str] = {}
    for k, v in raw.items():
        if (
            isinstance(k, str)
            and k.strip()
            and len(k) <= 40
            and isinstance(v, str)
            and v.strip()
            and len(v) <= 80
        ):
            cleaned_v = v.strip()
            low_v = cleaned_v.lower()
            if low_v != "default":
                out[k.strip()] = low_v if low_v in {"off", "synth"} else cleaned_v
    return out


def normalize_path_str(raw: object) -> str:
    if isinstance(raw, str):
        cleaned = raw.strip()
        if cleaned and "\x00" not in cleaned and len(cleaned) <= 1024:
            return cleaned
    return ""


def normalize_definition_sources(raw: object) -> tuple[DefinitionSourceSetting, ...]:
    """Decode ordered XML/JSON/ZIP definition source list, deduplicating paths."""
    if not isinstance(raw, (list, tuple)):
        return ()
    result: list[DefinitionSourceSetting] = []
    seen: set[str] = set()
    for item in raw:
        if len(result) >= MAX_DEFINITION_SOURCES:
            break
        if isinstance(item, DefinitionSourceSetting):
            cleaned = normalize_path_str(item.path)
            enabled = bool(item.enabled)
        elif isinstance(item, str):
            cleaned = normalize_path_str(item)
            enabled = True
        elif isinstance(item, Mapping):
            cleaned = normalize_path_str(item.get("path"))
            enabled = item.get("enabled") is not False
        else:
            continue
        if not cleaned or cleaned in seen:
            continue
        seen.add(cleaned)
        result.append(DefinitionSourceSetting(path=cleaned, enabled=enabled))
    return tuple(result)


def normalize_last_dirs(raw: object) -> dict[str, str]:
    if not isinstance(raw, Mapping):
        return {}
    result: dict[str, str] = {}
    for key, value in raw.items():
        if isinstance(key, str) and key in LAST_DIR_KEYS and key not in FORBIDDEN_PERSISTED_KEYS:
            cleaned = normalize_path_str(value)
            if cleaned:
                result[key] = cleaned
    return result


def _normalize_plugin_id_list(raw: object) -> tuple[str, ...]:
    if not isinstance(raw, (list, tuple, set)):
        return ()
    from nulz.plugins.api import validate_plugin_id  # noqa: PLC0415

    out: list[str] = []
    seen: set[str] = set()
    for item in raw:
        if len(out) >= 128 or not isinstance(item, str):
            continue
        try:
            pid = validate_plugin_id(item)
        except ValueError:
            continue
        if pid == "core.workbench" or pid in seen:
            continue
        seen.add(pid)
        out.append(pid)
    return tuple(out)


def normalize_disabled_plugins(raw: object) -> tuple[str, ...]:
    """Normalize persisted disabled plugin IDs (never allowing core.workbench)."""
    return _normalize_plugin_id_list(raw)


def normalize_enabled_plugins(raw: object) -> tuple[str, ...]:
    """Normalize persisted explicitly-enabled plugin IDs."""
    return _normalize_plugin_id_list(raw)


def _sanitize_plugin_setting_value(value: object, *, depth: int = 0) -> object:
    if depth > 6 or value is None or isinstance(value, (bool, int)):
        return None if depth > 6 else value
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, str):
        return value.replace("\x00", "")[:4096]
    if isinstance(value, (list, tuple)):
        return [_sanitize_plugin_setting_value(item, depth=depth + 1) for item in list(value)[:256]]
    if isinstance(value, Mapping):
        nested: dict[str, object] = {}
        for k, v in value.items():
            if not isinstance(k, str):
                continue
            key = k.strip()
            if key and len(key) <= 120 and key.lower() not in FORBIDDEN_PERSISTED_KEYS:
                nested[key] = _sanitize_plugin_setting_value(v, depth=depth + 1)
        return nested
    return None


def normalize_plugin_settings(raw: object) -> dict[str, dict[str, Any]]:
    """Normalize persisted per-plugin settings, stripping forbidden transport keys."""
    if not isinstance(raw, Mapping):
        return {}
    from nulz.plugins.api import validate_plugin_id  # noqa: PLC0415

    out: dict[str, dict[str, Any]] = {}
    for raw_pid, raw_data in raw.items():
        if len(out) >= 128 or not isinstance(raw_pid, str) or not isinstance(raw_data, Mapping):
            continue
        try:
            pid = validate_plugin_id(raw_pid)
        except ValueError:
            continue
        cleaned_map: dict[str, Any] = {}
        for k, v in raw_data.items():
            if not isinstance(k, str):
                continue
            key = k.strip()
            if not key or len(key) > 120 or key.lower() in FORBIDDEN_PERSISTED_KEYS:
                continue
            cleaned_map[key] = _sanitize_plugin_setting_value(v, depth=1)
        out[pid] = cleaned_map
    return out


def normalize_plugin_dirs(raw: object) -> tuple[str, ...]:
    """Normalize persisted extra plugin discovery directories."""
    if not isinstance(raw, (list, tuple)):
        return ()
    out: list[str] = []
    seen: set[str] = set()
    for item in raw:
        if len(out) >= 32:
            break
        cleaned = normalize_path_str(item)
        if not cleaned or cleaned in seen:
            continue
        seen.add(cleaned)
        out.append(cleaned)
    return tuple(out)


def normalize_theme(raw: object) -> str:
    """Normalize a stored theme name, migrating legacy v1 'light' to 'day'."""
    if isinstance(raw, str):
        mapped = THEME_ALIASES.get(raw, raw)
        if mapped in THEMES:
            return mapped
    return DEFAULT_THEME


def normalize_ui_rate(raw: object) -> int:
    """Normalize UI refresh rate against the allowed set {10, 20, 30, 60}."""
    if type(raw) is int and raw in UI_RATES:
        return raw
    return DEFAULT_UI_RATE


def normalize_dock_widths(
    raw: object,
    *,
    dock_registry: DockRegistry | None = None,
) -> dict[str, int]:
    """Build clamped dock widths from a decoded JSON value of any shape."""
    reg = dock_registry or default_dock_registry()
    widths: dict[str, int] = {spec.dock_id: spec.default_width for spec in reg.all()}
    if not widths:
        widths = dict(DEFAULT_DOCK_WIDTHS)
    if not isinstance(raw, Mapping):
        return widths
    for key, value in raw.items():
        if (
            not isinstance(key, str)
            or not key.strip()
            or len(key) > 40
            or key in FORBIDDEN_PERSISTED_KEYS
            or type(value) is not int
        ):
            continue
        widths[key] = reg.clamp_width(key, value)
    return widths


def normalize_hero(
    keys: Iterable[object],
    catalog: Iterable[str] | None,
    *,
    limit: int = HERO_LIMIT,
) -> tuple[str, ...]:
    """Keep known metric keys once each, in order, up to the row limit.

    When ``catalog`` is ``None`` (e.g. neutral mode with no ECU telemetry schema
    loaded), preserve valid persisted key names intact so saving unrelated
    settings does not wipe the user's hero selection.
    """
    known = None if catalog is None else set(catalog)
    result: list[str] = []
    for key in keys:
        if not isinstance(key, str):
            continue
        cleaned = key.strip()
        if not cleaned or cleaned in FORBIDDEN_PERSISTED_KEYS or cleaned in result:
            continue
        if known is not None and cleaned not in known:
            continue
        result.append(cleaned)
        if len(result) == limit:
            break
    return tuple(result)


_FORBIDDEN_CONNECTION_OPTION_SUBSTRINGS: tuple[str, ...] = (
    "vprog",
    "prog_voltage",
    "programming_voltage",
)


def _sanitize_connection_option_value(raw_val: object) -> Any:  # noqa: ANN401
    if isinstance(raw_val, (bool, int)) or (isinstance(raw_val, float) and math.isfinite(raw_val)):
        return raw_val
    if isinstance(raw_val, str) and "\x00" not in raw_val:
        cleaned = raw_val.strip()[:128]
        return cleaned or None
    return None


def normalize_connection_options(raw: object) -> dict[str, Any]:
    """Sanitize persisted per-provider adapter options (always stripping Vprog keys)."""
    if not isinstance(raw, Mapping):
        return {}
    out: dict[str, Any] = {}
    for raw_key, raw_val in raw.items():
        if not isinstance(raw_key, str):
            continue
        key = raw_key.strip()[:64]
        low = key.lower()
        if (
            not key
            or "\x00" in key
            or low == "demo"
            or any(tok in low for tok in _FORBIDDEN_CONNECTION_OPTION_SUBSTRINGS)
        ):
            continue
        val = _sanitize_connection_option_value(raw_val)
        if val is not None:
            out[key] = val
        if len(out) >= 16:
            break
    return out


def _clean_conn_str(raw: object, limit: int, *, lower: bool = False) -> str:
    if not isinstance(raw, str) or "\x00" in raw:
        return ""
    cleaned = raw.strip()
    return (cleaned.lower() if lower else cleaned)[:limit]


def normalize_connection(document: object) -> ConnectionSettings:
    """Build ConnectionSettings from a decoded JSON value (never persisting Vprog or demo)."""
    if not isinstance(document, Mapping):
        return ConnectionSettings()
    provider_id = _clean_conn_str(document.get("provider_id"), 64, lower=True)
    interface = _clean_conn_str(document.get("interface"), 64, lower=True)
    # Migrate legacy pre-native gs_usb configs (python-can/gs_usb -> gs_usb/can).
    if provider_id in {"", "python-can"} and interface == "gs_usb":
        provider_id, interface = "gs_usb", "can"
    channel = normalize_path_str(document.get("channel"))[:512]
    channel_label = _clean_conn_str(document.get("channel_label"), 256)
    raw_br = document.get("bitrate")
    bitrate = raw_br if type(raw_br) is int and 1_200 <= raw_br <= 8_000_000 else 0
    # Decouple global adapter settings from target-specific K-Line/ISO-TP protocols.
    legacy_can_ifaces = {"iso15765", "iso9141", "iso14230", "kline", "kwp2000", "ssm"}
    if provider_id in {"j2534", "sm2"} and interface in legacy_can_ifaces:
        interface = "can"
    elif provider_id == "serial-kline" and interface in {"ssm", "iso9141", "iso14230", "kwp2000"}:
        interface = "kline"
    if (
        provider_id in {"", "python-can", "gs_usb", "j2534", "sm2"}
        and bitrate > 0
        and not is_valid_live_can_bitrate(bitrate)
    ):
        bitrate = 0
    listen_only = document.get("listen_only") is True
    options = normalize_connection_options(document.get("options"))
    raw_mode = _clean_conn_str(document.get("connect_mode"), 16, lower=True)
    connect_mode = raw_mode if raw_mode in {"can", "protocol"} else "can"
    connect_target_id = (
        _clean_conn_str(document.get("connect_target_id"), 128)
        if connect_mode == "protocol"
        else ""
    )
    return ConnectionSettings(
        provider_id=provider_id,
        interface=interface,
        channel=channel,
        channel_label=channel_label,
        bitrate=bitrate,
        listen_only=listen_only,
        options=options,
        connect_mode=connect_mode,
        connect_target_id=connect_target_id,
    )


def _normalize_model_params(raw_params: object) -> dict[str, str]:
    params: dict[str, str] = {}
    if not isinstance(raw_params, Mapping):
        return params
    for key, val in raw_params.items():
        if (
            isinstance(key, str)
            and key.strip()
            and len(key) <= 80
            and isinstance(val, str)
            and val.strip()
            and len(val) <= 120
        ):
            params[key.strip()] = val.strip()
    return params


def _normalize_cli_paths(raw_paths: object) -> dict[str, str]:
    cli_paths: dict[str, str] = {}
    if not isinstance(raw_paths, Mapping):
        return cli_paths
    for key, val in raw_paths.items():
        if isinstance(key, str) and key in AGENT_ENGINES:
            cleaned = normalize_path_str(val)
            if cleaned:
                cli_paths[key] = cleaned
    return cli_paths


def _normalize_engine_profiles(raw_profiles: object) -> dict[str, dict[str, Any]]:
    engine_profiles: dict[str, dict[str, Any]] = {}
    if not isinstance(raw_profiles, Mapping):
        return engine_profiles
    for p_eng, p_val in raw_profiles.items():
        if (
            not isinstance(p_eng, str)
            or p_eng not in AGENT_ENGINES
            or not isinstance(p_val, Mapping)
        ):
            continue
        p_model = p_val.get("model")
        p_effort = p_val.get("effort")
        engine_profiles[p_eng] = {
            "model": p_model.strip()[:200] if isinstance(p_model, str) else "",
            "effort": p_effort.strip()[:80] if isinstance(p_effort, str) else "",
            "fast": p_val.get("fast") is True,
            "model_parameters": _normalize_model_params(p_val.get("model_parameters")),
        }
    return engine_profiles


def _choice_or_default(raw: object, allowed: tuple[str, ...] | frozenset[str], default: str) -> str:
    return raw if isinstance(raw, str) and raw in allowed else default


def normalize_agent(document: object) -> AgentSettings:
    """Build non-secret AgentSettings from a decoded JSON value of any shape."""
    defaults = AgentSettings()
    if not isinstance(document, Mapping):
        return defaults
    port = document.get("mcp_port")
    if type(port) is not int or not 0 <= port <= 0xFFFF:
        port = defaults.mcp_port
    engine_str = _choice_or_default(document.get("engine"), AGENT_ENGINES, "")
    model, effort = document.get("model"), document.get("effort")
    scope_str = _choice_or_default(document.get("mcp_scope"), MCP_SCOPES, defaults.mcp_scope)
    raw_policy = document.get("cli_tool_policy")
    if isinstance(raw_policy, str):
        raw_policy = CLI_TOOL_POLICY_ALIASES.get(raw_policy, raw_policy)
    policy_str = _choice_or_default(raw_policy, CLI_TOOL_POLICIES, defaults.cli_tool_policy)
    rom_policy_str = _choice_or_default(
        document.get("rom_edit_policy"), ROM_EDIT_POLICIES, defaults.rom_edit_policy
    )
    return AgentSettings(
        mcp_auto_start=document.get("mcp_auto_start") is not False,
        mcp_port=port,
        engine=engine_str,
        cli_paths=_normalize_cli_paths(document.get("cli_paths")),
        model=model.strip()[:200] if isinstance(model, str) else "",
        effort=effort.strip()[:80] if isinstance(effort, str) else "",
        fast=document.get("fast") is True,
        model_parameters=_normalize_model_params(document.get("model_parameters")),
        mcp_scope=scope_str,
        cli_tool_policy=policy_str,
        rom_edit_policy=rom_policy_str,
        auto_compact=document.get("auto_compact") is True,
        repo_root=normalize_path_str(document.get("repo_root")),
        desktop_notifications=document.get("desktop_notifications") is not False,
        engine_profiles=_normalize_engine_profiles(document.get("engine_profiles")),
    )


def normalize_workspace(
    document: object,
    *,
    registry: WidgetRegistry | None = None,
    allow_unknown_types: bool = True,
) -> Workspace | None:
    """Decode a stored workspace or return None when absent or invalid."""
    if document is None or not isinstance(document, Mapping):
        return None
    try:
        return Workspace.from_dict(
            document,
            registry=registry,
            allow_unknown_types=allow_unknown_types,
        )
    except ValueError:
        return None


def normalize_presets(
    document: object,
    *,
    registry: WidgetRegistry | None = None,
    allow_unknown_types: bool = True,
) -> tuple[SessionPreset, ...]:
    """Decode user presets, skipping invalid entries and duplicate IDs."""
    if not isinstance(document, list):
        return ()
    result: list[SessionPreset] = []
    seen_ids: set[str] = set()
    for item in document:
        if len(result) >= MAX_PRESETS:
            break
        try:
            preset = SessionPreset.from_dict(
                item,
                registry=registry,
                allow_unknown_types=allow_unknown_types,
            )
        except ValueError:
            continue
        if preset.id in seen_ids:
            continue
        seen_ids.add(preset.id)
        result.append(preset)
    return tuple(result)
