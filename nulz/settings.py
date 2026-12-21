"""Persistent presentation and workbench settings of the telemetry dashboard.

The file holds operator presentation choices: the color theme, UI refresh rate,
dock widths, recording flags, active workbench layout, and saved session
presets. It never holds CAN connection parameters or anything that changes bus
transport or transmit behavior.
"""

from __future__ import annotations

from dataclasses import dataclass, field
import json
import os
from pathlib import Path
import sys
import tempfile
from typing import Any, Mapping

from nulz import PLUGIN_DIR_NAME, PRODUCT_NAME, PRODUCT_SLUG
from nulz import presets as dashboard_presets
from nulz import units as dashboard_units
from nulz.extensions import (
    DockRegistry,
    WidgetRegistry,
    default_dock_registry,
    default_widget_registry,
)
from nulz.workspace import (
    MAX_PRESETS,
    SessionPreset,
    Workspace,
)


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
HERO_LIMIT = 12
FILE_NAME = "settings.json"
DEFAULT_DOCK_WIDTHS: dict[str, int] = {"channels": 244}
LAST_DIR_KEYS: frozenset[str] = frozenset({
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
})

# CAN connection and bus-control keys that must never be persisted to disk.
FORBIDDEN_PERSISTED_KEYS: frozenset[str] = frozenset({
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
})


@dataclass(frozen=True)
class HeroChoice:
    key: str
    label: str
    group: str
    description: str = ""

    @property
    def caption(self):
        return f"{self.group}: {self.label}"


class HeroSelection:
    """Ordered choice of hero cards out of a catalog, bounded by a limit."""

    def __init__(self, choices, selected, limit):
        self.choices = tuple(choices)
        self.limit = limit
        self._by_key = {choice.key: choice for choice in self.choices}
        self.selected = []
        self.replace(selected)

    def replace(self, keys):
        self.selected = []
        for key in keys:
            self.add(key)

    def choice(self, key):
        return self._by_key[key]

    def available(self):
        return tuple(
            choice.key
            for choice in self.choices
            if choice.key not in self.selected
        )

    @property
    def full(self):
        return len(self.selected) >= self.limit

    def add(self, key):
        if key not in self._by_key or key in self.selected or self.full:
            return False
        self.selected.append(key)
        return True

    def remove(self, key):
        if key not in self.selected:
            return False
        self.selected.remove(key)
        return True

    def move(self, key, offset):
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
    """Last selected adapter/address preferences (never stores TX/ACK/demo flags)."""

    provider_id: str = ""
    interface: str = ""
    channel: str = ""
    channel_label: str = ""
    bitrate: int = 0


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


MAX_DEFINITION_SOURCES = 64


@dataclass(frozen=True)
class Settings:
    theme: str = DEFAULT_THEME
    hero: tuple[str, ...] = ()
    timer: bool = False
    # Parallel raw bus .trc capture alongside .mlg recording.
    record_trc: bool = False
    # Target UI redraw rate in Hz.
    ui_rate: int = DEFAULT_UI_RATE
    # Global UI scale factor (1.0 = 100%, applied at launch for low-DPI readability).
    ui_scale: float = 1.0
    # Audio cues for connect, disconnect, stream, record, marker, and agent events.
    sound_effects: bool = True
    # Sound pack: "system" (built-in OS sounds) or "synth" (synthesized tones).
    sound_scheme: str = "system"
    # Optional per-cue sound overrides (cue_key -> "off" | "synth" | OS sound name).
    sound_overrides: dict[str, str] = field(default_factory=dict)
    # Persisted side dock widths in pixels by dock_id.
    dock_widths: dict[str, int] = field(
        default_factory=lambda: dict(DEFAULT_DOCK_WIDTHS)
    )
    # Active workbench layout; None means first launch (load built-in preset).
    workspace: Workspace | None = None
    # User-saved session presets.
    presets: tuple[SessionPreset, ...] = ()
    # Active session preset identity for unsaved-change tracking.
    active_preset_id: str = ""
    active_preset_name: str = ""
    # Default directory where .mlg / .trc recordings are written automatically.
    logs_dir: str = ""
    # Last loaded ROM definition pack path (.xml / .json / .zip).
    last_defs_path: str = ""
    # Ordered priority list of ROM definition sources managed by Definition Manager.
    definition_sources: tuple[DefinitionSourceSetting, ...] = ()
    # True once the user explicitly configured (including cleared) definition_sources.
    definition_sources_configured: bool = False
    # Last opened ROM image path (.bin) for automatic reload on launch.
    last_rom_path: str = ""
    # Last visited directory per file-dialog category (replay, rom, defs, session, etc.).
    last_dirs: dict[str, str] = field(default_factory=dict)
    # Optional HUD showing live FPS and frame-time sparkline.
    show_fps_overlay: bool = False
    # Global display unit system ("metric" | "imperial") and per-channel unit overrides.
    unit_system: str = dashboard_units.DEFAULT_UNIT_SYSTEM
    channel_units: dict[str, str] = field(default_factory=dict)
    # Local MCP server and embedded chat-agent configuration (never holds auth tokens).
    agent: AgentSettings = field(default_factory=AgentSettings)
    # Last selected adapter/device address preferences (never stores TX/ACK/demo flags).
    connection: ConnectionSettings = field(default_factory=ConnectionSettings)
    # Automatically connect to the CAN adapter on startup (disabled by default).
    auto_connect: bool = False
    # GitHub Releases auto-update preferences.
    auto_check_updates: bool = True
    update_channel: str = DEFAULT_UPDATE_CHANNEL
    skipped_version: str = ""
    # Plugin Manager preferences (never holds CAN transport or transmit settings).
    disabled_plugins: tuple[str, ...] = ()
    enabled_plugins: tuple[str, ...] = ()
    plugin_dirs: tuple[str, ...] = ()
    plugin_settings: dict[str, dict[str, Any]] = field(default_factory=dict)
    # UI chrome preferences (toolbar button style, dock layout, window & toolbar state).
    toolbar_button_style: str = DEFAULT_TOOLBAR_BUTTON_STYLE
    dock_layout_state: str = ""
    window_state: str = ""
    window_geometry: str = ""
    dock_hover_open: bool = False


def _windows_documents_dir() -> Path | None:
    """Resolve the active Windows Documents folder (including OneDrive redirection)."""
    if sys.platform != "win32":
        return None
    try:
        import ctypes
        from ctypes import wintypes

        class _GUID(ctypes.Structure):
            _fields_ = [
                ("Data1", wintypes.DWORD),
                ("Data2", wintypes.WORD),
                ("Data3", wintypes.WORD),
                ("Data4", wintypes.BYTE * 8),
            ]

        # FOLDERID_Documents = {FDD39AD0-238F-46AF-ADB4-6C85480369C7}
        folder_id = _GUID(
            0xFDD39AD0,
            0x238F,
            0x46AF,
            (wintypes.BYTE * 8)(0xAD, 0xB4, 0x6C, 0x85, 0x48, 0x03, 0x69, 0xC7),
        )
        p_path = ctypes.c_wchar_p()
        hr = ctypes.windll.shell32.SHGetKnownFolderPath(
            ctypes.byref(folder_id), 0, None, ctypes.byref(p_path)
        )
        if hr == 0 and p_path.value:
            resolved = Path(p_path.value)
            ctypes.windll.ole32.CoTaskMemFree(p_path)
            return resolved
    except Exception:
        pass
    try:
        import winreg

        with winreg.OpenKey(
            winreg.HKEY_CURRENT_USER,
            r"Software\Microsoft\Windows\CurrentVersion\Explorer\User Shell Folders",
        ) as key:
            raw_val, _ = winreg.QueryValueEx(key, "Personal")
            if isinstance(raw_val, str) and raw_val.strip():
                return Path(os.path.expandvars(raw_val.strip()))
    except Exception:
        pass
    return None


def normalize_ui_scale(raw: Any) -> float:
    """Clamp UI scale factor to safe readable range [0.85, 2.0]."""
    if isinstance(raw, (int, float)) and not isinstance(raw, bool):
        val = float(raw)
        if 0.85 <= val <= 2.0:
            return round(val, 2)
    return 1.0


def normalize_sound_scheme(raw: Any) -> str:
    """Normalize sound pack scheme to 'system' or 'synth'."""
    if isinstance(raw, str):
        cleaned = raw.strip().lower()
        if cleaned in {"system", "synth"}:
            return cleaned
    return "system"


def normalize_update_channel(raw: Any) -> str:
    """Normalize update channel to 'stable' or 'prerelease'."""
    if isinstance(raw, str):
        cleaned = raw.strip().lower()
        if cleaned in UPDATE_CHANNELS:
            return cleaned
    return DEFAULT_UPDATE_CHANNEL


def normalize_toolbar_button_style(raw: Any) -> str:
    """Normalize toolbar button style to 'icon_text' or 'icon_only'."""
    if isinstance(raw, str):
        cleaned = raw.strip().lower()
        if cleaned in TOOLBAR_BUTTON_STYLES:
            return cleaned
    return DEFAULT_TOOLBAR_BUTTON_STYLE


def normalize_dock_layout_state(raw: Any) -> str:
    """Normalize base64-encoded dock layout state blob."""
    if isinstance(raw, str):
        cleaned = raw.strip()
        if len(cleaned) <= 131072 and cleaned.isascii():
            return cleaned
    return ""


def normalize_skipped_version(raw: Any) -> str:
    """Normalize a skipped release SemVer string, or return '' when absent/invalid."""
    if not isinstance(raw, str):
        return ""
    cleaned = raw.strip()
    if not cleaned or len(cleaned) > 64:
        return ""
    from nulz.updater import parse_semver

    try:
        return parse_semver(cleaned).canonical
    except ValueError:
        return ""


def normalize_sound_overrides(raw: Any) -> dict[str, str]:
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
            if cleaned_v.lower() != "default":
                out[k.strip()] = cleaned_v
    return out


def default_logs_dir(
    product_name: str = PRODUCT_NAME,
    *,
    platform: str | None = None,
    environ: Mapping[str, str] | None = None,
) -> Path:
    """Return the default per-user directory for automatic telemetry recordings."""
    platform = sys.platform if platform is None else platform
    explicit_env = environ is not None
    environ = os.environ if environ is None else environ
    if platform.startswith("win") and not explicit_env:
        win_docs = _windows_documents_dir()
        if win_docs is not None:
            return win_docs / product_name / "Logs"
    home_raw = (
        environ.get("USERPROFILE") or environ.get("HOME")
        if platform.startswith("win")
        else environ.get("HOME")
    )
    home = Path(home_raw) if home_raw else Path.home()
    if platform == "darwin" or platform.startswith("win"):
        return home / "Documents" / product_name / "Logs"
    return home / f"{PRODUCT_SLUG}-logs"


def normalize_path_str(raw: Any) -> str:
    if isinstance(raw, str):
        cleaned = raw.strip()
        if cleaned and "\x00" not in cleaned and len(cleaned) <= 1024:
            return cleaned
    return ""


def normalize_definition_sources(raw: Any) -> tuple[DefinitionSourceSetting, ...]:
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


def normalize_last_dirs(raw: Any) -> dict[str, str]:
    if not isinstance(raw, Mapping):
        return {}
    result: dict[str, str] = {}
    for key, value in raw.items():
        if (
            isinstance(key, str)
            and key in LAST_DIR_KEYS
            and key not in FORBIDDEN_PERSISTED_KEYS
        ):
            cleaned = normalize_path_str(value)
            if cleaned:
                result[key] = cleaned
    return result


def default_path(product_name, product_slug, *, platform=None, environ=None):
    """Return the per-user settings file of this platform."""
    platform = sys.platform if platform is None else platform
    environ = os.environ if environ is None else environ
    home = Path(environ.get("HOME") or Path.home())
    if platform == "darwin":
        return home / "Library/Application Support" / product_name / FILE_NAME
    if platform.startswith("win"):
        base = environ.get("APPDATA")
        root = Path(base) if base else home / "AppData/Roaming"
        return root / product_name / FILE_NAME
    base = environ.get("XDG_CONFIG_HOME")
    root = Path(base) if base else home / ".config"
    return root / product_slug / FILE_NAME


def default_plugins_dir(
    product_name: str = PRODUCT_NAME,
    product_slug: str = PRODUCT_SLUG,
    *,
    platform: str | None = None,
    environ: Mapping[str, str] | None = None,
) -> Path:
    """Return the per-user directory for installed external workbench plugins."""
    return default_path(
        product_name, product_slug, platform=platform, environ=environ
    ).parent / PLUGIN_DIR_NAME


def normalize_disabled_plugins(raw: Any) -> tuple[str, ...]:
    """Normalize persisted disabled plugin IDs (never allowing core.workbench)."""
    if not isinstance(raw, (list, tuple, set)):
        return ()
    from nulz.plugins.api import validate_plugin_id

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


def normalize_enabled_plugins(raw: Any) -> tuple[str, ...]:
    """Normalize persisted explicitly-enabled plugin IDs."""
    if not isinstance(raw, (list, tuple, set)):
        return ()
    from nulz.plugins.api import validate_plugin_id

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


def _sanitize_plugin_setting_value(value: Any, *, depth: int = 0) -> Any:
    if depth > 6:
        return None
    if value is None or isinstance(value, (bool, int)):
        return value
    if isinstance(value, float):
        return value if value == value and abs(value) != float("inf") else None
    if isinstance(value, str):
        cleaned = value.replace("\x00", "")
        return cleaned[:4096]
    if isinstance(value, (list, tuple)):
        return [
            _sanitize_plugin_setting_value(item, depth=depth + 1)
            for item in list(value)[:256]
        ]
    if isinstance(value, Mapping):
        nested: dict[str, Any] = {}
        for k, v in value.items():
            if not isinstance(k, str):
                continue
            key = k.strip()
            if not key or len(key) > 120 or key.lower() in FORBIDDEN_PERSISTED_KEYS:
                continue
            nested[key] = _sanitize_plugin_setting_value(v, depth=depth + 1)
        return nested
    return None


def normalize_plugin_settings(raw: Any) -> dict[str, dict[str, Any]]:
    """Normalize persisted per-plugin settings, stripping forbidden transport keys."""
    if not isinstance(raw, Mapping):
        return {}
    from nulz.plugins.api import validate_plugin_id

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


def normalize_plugin_dirs(raw: Any) -> tuple[str, ...]:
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


def effective_workspace(settings: Settings, *, preset_registry=None) -> Workspace:
    """Return the saved workspace, plugin default preset, or built-in Starter Telemetry workspace."""
    if settings.workspace is not None:
        return settings.workspace
    if preset_registry is not None:
        default = preset_registry.default_preset()
        if default is not None:
            return default.workspace
    return dashboard_presets.default_workspace()


def normalize_theme(raw: Any) -> str:
    """Normalize a stored theme name, migrating legacy v1 'light' to 'day'."""
    if isinstance(raw, str):
        mapped = THEME_ALIASES.get(raw, raw)
        if mapped in THEMES:
            return mapped
    return DEFAULT_THEME


def normalize_ui_rate(raw: Any) -> int:
    """Normalize UI refresh rate against the allowed set {10, 20, 30, 60}."""
    if type(raw) is int and raw in UI_RATES:
        return raw
    return DEFAULT_UI_RATE


def normalize_dock_widths(
    raw: Any,
    *,
    dock_registry: DockRegistry | None = None,
) -> dict[str, int]:
    """Build clamped dock widths from a decoded JSON value of any shape."""
    reg = dock_registry or default_dock_registry()
    widths: dict[str, int] = {
        spec.dock_id: spec.default_width for spec in reg.all()
    }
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


def normalize_hero(keys, catalog, *, limit=HERO_LIMIT):
    """Keep known metric keys once each, in order, up to the row limit.

    When ``catalog`` is ``None`` (e.g. neutral mode with no ECU telemetry schema
    loaded), preserve valid persisted key names intact so saving unrelated
    settings does not wipe the user's hero selection.
    """
    known = None if catalog is None else set(catalog)
    result = []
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


def normalize_connection(document: Any) -> ConnectionSettings:
    """Build ConnectionSettings from a decoded JSON value (ignoring any TX/ACK/demo flags)."""
    if not isinstance(document, Mapping):
        return ConnectionSettings()
    raw_pid = document.get("provider_id")
    provider_id = (
        raw_pid.strip().lower()[:64]
        if isinstance(raw_pid, str) and "\x00" not in raw_pid
        else ""
    )
    raw_iface = document.get("interface")
    interface = (
        raw_iface.strip().lower()[:64]
        if isinstance(raw_iface, str) and "\x00" not in raw_iface
        else ""
    )
    channel = normalize_path_str(document.get("channel"))[:512]
    raw_label = document.get("channel_label")
    channel_label = (
        raw_label.strip()[:256]
        if isinstance(raw_label, str) and "\x00" not in raw_label
        else ""
    )
    raw_br = document.get("bitrate")
    bitrate = (
        raw_br
        if type(raw_br) is int and 1_200 <= raw_br <= 8_000_000
        else 0
    )
    return ConnectionSettings(
        provider_id=provider_id,
        interface=interface,
        channel=channel,
        channel_label=channel_label,
        bitrate=bitrate,
    )


def normalize_agent(document: Any) -> AgentSettings:
    """Build non-secret AgentSettings from a decoded JSON value of any shape."""
    defaults = AgentSettings()
    if not isinstance(document, Mapping):
        return defaults
    port = document.get("mcp_port")
    if type(port) is not int or not 0 <= port <= 0xFFFF:
        port = defaults.mcp_port
    engine = document.get("engine")
    if not isinstance(engine, str) or engine not in AGENT_ENGINES:
        engine = ""
    cli_paths: dict[str, str] = {}
    raw_paths = document.get("cli_paths")
    if isinstance(raw_paths, Mapping):
        for key, val in raw_paths.items():
            if isinstance(key, str) and key in AGENT_ENGINES:
                cleaned = normalize_path_str(val)
                if cleaned:
                    cli_paths[key] = cleaned
    model = document.get("model")
    model = model.strip()[:200] if isinstance(model, str) else ""
    effort = document.get("effort")
    effort = effort.strip()[:80] if isinstance(effort, str) else ""
    model_parameters: dict[str, str] = {}
    raw_params = document.get("model_parameters")
    if isinstance(raw_params, Mapping):
        for key, val in raw_params.items():
            if (
                isinstance(key, str)
                and key.strip()
                and len(key) <= 80
                and isinstance(val, str)
                and val.strip()
                and len(val) <= 120
            ):
                model_parameters[key.strip()] = val.strip()
    mcp_scope = document.get("mcp_scope")
    if not isinstance(mcp_scope, str) or mcp_scope not in MCP_SCOPES:
        mcp_scope = defaults.mcp_scope
    cli_tool_policy = document.get("cli_tool_policy")
    if isinstance(cli_tool_policy, str):
        cli_tool_policy = CLI_TOOL_POLICY_ALIASES.get(cli_tool_policy, cli_tool_policy)
    if not isinstance(cli_tool_policy, str) or cli_tool_policy not in CLI_TOOL_POLICIES:
        cli_tool_policy = defaults.cli_tool_policy
    rom_edit_policy = document.get("rom_edit_policy")
    if not isinstance(rom_edit_policy, str) or rom_edit_policy not in ROM_EDIT_POLICIES:
        rom_edit_policy = defaults.rom_edit_policy
    engine_profiles: dict[str, dict[str, Any]] = {}
    raw_profiles = document.get("engine_profiles")
    if isinstance(raw_profiles, Mapping):
        for p_eng, p_val in raw_profiles.items():
            if not isinstance(p_eng, str) or p_eng not in AGENT_ENGINES or not isinstance(p_val, Mapping):
                continue
            p_model = p_val.get("model")
            p_model = p_model.strip()[:200] if isinstance(p_model, str) else ""
            p_effort = p_val.get("effort")
            p_effort = p_effort.strip()[:80] if isinstance(p_effort, str) else ""
            p_fast = p_val.get("fast") is True
            p_params: dict[str, str] = {}
            raw_p_params = p_val.get("model_parameters")
            if isinstance(raw_p_params, Mapping):
                for pk, pv in raw_p_params.items():
                    if (
                        isinstance(pk, str)
                        and pk.strip()
                        and len(pk) <= 80
                        and isinstance(pv, str)
                        and pv.strip()
                        and len(pv) <= 120
                    ):
                        p_params[pk.strip()] = pv.strip()
            engine_profiles[p_eng] = {
                "model": p_model,
                "effort": p_effort,
                "fast": p_fast,
                "model_parameters": p_params,
            }
    return AgentSettings(
        mcp_auto_start=document.get("mcp_auto_start") is not False,
        mcp_port=port,
        engine=engine,
        cli_paths=cli_paths,
        model=model,
        effort=effort,
        fast=document.get("fast") is True,
        model_parameters=model_parameters,
        mcp_scope=mcp_scope,
        cli_tool_policy=cli_tool_policy,
        rom_edit_policy=rom_edit_policy,
        auto_compact=document.get("auto_compact") is True,
        repo_root=normalize_path_str(document.get("repo_root")),
        desktop_notifications=document.get("desktop_notifications") is not False,
        engine_profiles=engine_profiles,
    )


def normalize_workspace(
    document: Any,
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
    document: Any,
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


def normalize(
    document,
    *,
    catalog=None,
    default_hero=(),
    limit=HERO_LIMIT,
    registry: WidgetRegistry | None = None,
    dock_registry: DockRegistry | None = None,
):
    """Build settings from a decoded JSON document of any shape."""
    if not isinstance(document, dict):
        document = {}
    theme = normalize_theme(document.get("theme"))
    hero = document.get("hero")
    if not isinstance(hero, list):
        hero = default_hero
    reg = registry or default_widget_registry()
    return Settings(
        theme=theme,
        hero=normalize_hero(hero, catalog, limit=limit),
        timer=document.get("timer") is True,
        record_trc=document.get("record_trc") is True,
        ui_rate=normalize_ui_rate(document.get("ui_rate")),
        ui_scale=normalize_ui_scale(document.get("ui_scale")),
        sound_effects=document.get("sound_effects") is not False,
        sound_scheme=normalize_sound_scheme(document.get("sound_scheme")),
        sound_overrides=normalize_sound_overrides(document.get("sound_overrides")),
        dock_widths=normalize_dock_widths(
            document.get("dock_widths"), dock_registry=dock_registry
        ),
        workspace=normalize_workspace(document.get("workspace"), registry=reg),
        presets=normalize_presets(document.get("presets"), registry=reg),
        active_preset_id=normalize_path_str(document.get("active_preset_id"))[:120],
        active_preset_name=normalize_path_str(document.get("active_preset_name"))[:120],
        logs_dir=normalize_path_str(document.get("logs_dir")),
        last_defs_path=normalize_path_str(document.get("last_defs_path")),
        definition_sources=(
            parsed_def_sources := normalize_definition_sources(
                document.get("definition_sources")
            )
        ),
        definition_sources_configured=(
            document.get("definition_sources_configured") is True
            or bool(parsed_def_sources)
        ),
        last_rom_path=normalize_path_str(document.get("last_rom_path")),
        last_dirs=normalize_last_dirs(document.get("last_dirs")),
        show_fps_overlay=document.get("show_fps_overlay") is True,
        unit_system=dashboard_units.normalize_unit_system(document.get("unit_system")),
        channel_units=dashboard_units.sanitize_channel_units(document.get("channel_units")),
        agent=normalize_agent(document.get("agent")),
        connection=normalize_connection(document.get("connection")),
        auto_connect=document.get("auto_connect") is True,
        auto_check_updates=document.get("auto_check_updates") is not False,
        update_channel=normalize_update_channel(document.get("update_channel")),
        skipped_version=normalize_skipped_version(document.get("skipped_version")),
        disabled_plugins=normalize_disabled_plugins(document.get("disabled_plugins")),
        enabled_plugins=normalize_enabled_plugins(document.get("enabled_plugins")),
        plugin_dirs=normalize_plugin_dirs(document.get("plugin_dirs")),
        plugin_settings=normalize_plugin_settings(document.get("plugin_settings")),
        toolbar_button_style=normalize_toolbar_button_style(
            document.get("toolbar_button_style")
        ),
        dock_layout_state=normalize_dock_layout_state(
            document.get("dock_layout_state")
        ),
        window_state=normalize_dock_layout_state(document.get("window_state")),
        window_geometry=normalize_dock_layout_state(document.get("window_geometry")),
        dock_hover_open=document.get("dock_hover_open") is True,
    )


def load(
    path,
    *,
    catalog=None,
    default_hero=(),
    limit=HERO_LIMIT,
    registry: WidgetRegistry | None = None,
    dock_registry: DockRegistry | None = None,
):
    """Read the settings file; a missing or damaged file gives the defaults."""
    document = None
    if path is not None:
        try:
            document = json.loads(Path(path).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            document = None
    return normalize(
        document,
        catalog=catalog,
        default_hero=default_hero,
        limit=limit,
        registry=registry,
        dock_registry=dock_registry,
    )


def to_document(settings: Settings) -> dict[str, Any]:
    """Serialize Settings to a v2 JSON dictionary without any CAN parameters."""
    return {
        "version": SETTINGS_VERSION,
        "theme": normalize_theme(settings.theme),
        "hero": list(settings.hero),
        "timer": settings.timer,
        "record_trc": settings.record_trc,
        "ui_rate": normalize_ui_rate(settings.ui_rate),
        "ui_scale": normalize_ui_scale(settings.ui_scale),
        "sound_effects": bool(settings.sound_effects),
        "sound_scheme": normalize_sound_scheme(settings.sound_scheme),
        "sound_overrides": normalize_sound_overrides(settings.sound_overrides),
        "dock_widths": dict(settings.dock_widths),
        "workspace": (
            settings.workspace.to_dict()
            if settings.workspace is not None
            else None
        ),
        "presets": [preset.to_dict() for preset in settings.presets],
        "active_preset_id": normalize_path_str(settings.active_preset_id)[:120],
        "active_preset_name": normalize_path_str(settings.active_preset_name)[:120],
        "logs_dir": normalize_path_str(settings.logs_dir),
        "last_defs_path": normalize_path_str(settings.last_defs_path),
        "definition_sources": [
            {"path": item.path, "enabled": bool(item.enabled)}
            for item in normalize_definition_sources(settings.definition_sources)
        ],
        "definition_sources_configured": bool(
            settings.definition_sources_configured or settings.definition_sources
        ),
        "last_rom_path": normalize_path_str(settings.last_rom_path),
        "last_dirs": normalize_last_dirs(settings.last_dirs),
        "show_fps_overlay": bool(settings.show_fps_overlay),
        "unit_system": dashboard_units.normalize_unit_system(settings.unit_system),
        "channel_units": dashboard_units.sanitize_channel_units(settings.channel_units),
        "agent": {
            "mcp_auto_start": bool(settings.agent.mcp_auto_start),
            "mcp_port": int(settings.agent.mcp_port),
            "engine": settings.agent.engine,
            "cli_paths": dict(settings.agent.cli_paths),
            "model": settings.agent.model,
            "effort": settings.agent.effort,
            "fast": bool(settings.agent.fast),
            "model_parameters": dict(settings.agent.model_parameters),
            "mcp_scope": settings.agent.mcp_scope,
            "cli_tool_policy": settings.agent.cli_tool_policy,
            "rom_edit_policy": settings.agent.rom_edit_policy,
            "auto_compact": bool(settings.agent.auto_compact),
            "repo_root": normalize_path_str(settings.agent.repo_root),
            "desktop_notifications": bool(settings.agent.desktop_notifications),
            "engine_profiles": {
                k: {
                    "model": str(v.get("model", "")),
                    "effort": str(v.get("effort", "")),
                    "fast": bool(v.get("fast", False)),
                    "model_parameters": dict(v.get("model_parameters") or {}),
                }
                for k, v in settings.agent.engine_profiles.items()
                if k in AGENT_ENGINES and isinstance(v, Mapping)
            },
        },
        "connection": {
            "provider_id": settings.connection.provider_id,
            "interface": settings.connection.interface,
            "channel": settings.connection.channel,
            "channel_label": settings.connection.channel_label,
            "bitrate": int(settings.connection.bitrate),
        },
        "auto_connect": bool(settings.auto_connect),
        "auto_check_updates": bool(settings.auto_check_updates),
        "update_channel": normalize_update_channel(settings.update_channel),
        "skipped_version": normalize_skipped_version(settings.skipped_version),
        "disabled_plugins": list(normalize_disabled_plugins(settings.disabled_plugins)),
        "enabled_plugins": list(normalize_enabled_plugins(settings.enabled_plugins)),
        "plugin_dirs": list(normalize_plugin_dirs(settings.plugin_dirs)),
        "plugin_settings": normalize_plugin_settings(settings.plugin_settings),
        "toolbar_button_style": normalize_toolbar_button_style(
            settings.toolbar_button_style
        ),
        "dock_layout_state": normalize_dock_layout_state(settings.dock_layout_state),
        "window_state": normalize_dock_layout_state(settings.window_state),
        "window_geometry": normalize_dock_layout_state(settings.window_geometry),
        "dock_hover_open": bool(settings.dock_hover_open),
    }


def save(path, settings):
    """Replace the settings file atomically."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    document = to_document(settings)
    handle, temporary = tempfile.mkstemp(
        prefix=path.name + ".",
        suffix=".tmp",
        dir=path.parent,
    )
    try:
        with os.fdopen(handle, "w", encoding="utf-8") as stream:
            json.dump(document, stream, indent=2)
            stream.write("\n")
        os.replace(temporary, path)
    except BaseException:
        try:
            os.unlink(temporary)
        except OSError:
            pass
        raise
    return path
