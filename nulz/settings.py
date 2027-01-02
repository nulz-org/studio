"""Persistent presentation, workbench, and adapter preference settings.

The file holds operator choices: color theme, UI refresh rate, dock widths,
recording flags, active workbench layout, saved session presets, and structured
adapter preferences under ``connection`` (excluding Vprog and demo flags).
"""

from __future__ import annotations

import contextlib
import ctypes
import json
import os
import sys
import tempfile
from pathlib import Path
from typing import TYPE_CHECKING, Any

from nulz import PLUGIN_DIR_NAME, PRODUCT_NAME, PRODUCT_SLUG
from nulz import presets as dashboard_presets
from nulz import units as dashboard_units
from nulz._settings_normalize import (
    AGENT_ENGINES,
    CLI_TOOL_POLICIES,
    CLI_TOOL_POLICY_ALIASES,
    DEFAULT_DOCK_WIDTHS,
    DEFAULT_LOG_LEVEL,
    DEFAULT_MCP_PORT,
    DEFAULT_THEME,
    DEFAULT_TOOLBAR_BUTTON_STYLE,
    DEFAULT_UI_RATE,
    DEFAULT_UPDATE_CHANNEL,
    FILE_NAME,
    FORBIDDEN_PERSISTED_KEYS,
    HERO_LIMIT,
    LAST_DIR_KEYS,
    LOG_LEVEL_ALIASES,
    LOG_LEVELS,
    MAX_DEFINITION_SOURCES,
    MCP_SCOPES,
    ROM_EDIT_POLICIES,
    SETTINGS_VERSION,
    THEME_ALIASES,
    THEMES,
    TOOLBAR_BUTTON_STYLES,
    UI_RATES,
    UPDATE_CHANNELS,
    AgentSettings,
    ConnectionSettings,
    DefinitionSourceSetting,
    HeroChoice,
    HeroSelection,
    Settings,
    _sanitize_plugin_setting_value,
    default_update_channel,
    normalize_agent,
    normalize_connection,
    normalize_connection_options,
    normalize_definition_sources,
    normalize_disabled_plugins,
    normalize_dock_layout_state,
    normalize_dock_widths,
    normalize_enabled_plugins,
    normalize_hero,
    normalize_last_dirs,
    normalize_log_level,
    normalize_path_str,
    normalize_plugin_dirs,
    normalize_plugin_settings,
    normalize_presets,
    normalize_skipped_version,
    normalize_sound_overrides,
    normalize_sound_scheme,
    normalize_theme,
    normalize_ui_rate,
    normalize_ui_scale,
    normalize_workspace,
)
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

if TYPE_CHECKING:
    from collections.abc import Iterable, Mapping

if sys.platform == "win32":
    import winreg
    from ctypes import wintypes
else:
    winreg = None
    wintypes = None


def _windows_known_documents_dir() -> Path | None:
    if sys.platform != "win32" or wintypes is None:
        return None
    try:

        class _GUID(ctypes.Structure):
            _fields_ = (
                ("Data1", wintypes.DWORD),
                ("Data2", wintypes.WORD),
                ("Data3", wintypes.WORD),
                ("Data4", wintypes.BYTE * 8),
            )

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
        if hr == 0 and p_path.value is not None and p_path.value:
            resolved = Path(p_path.value)
            ctypes.windll.ole32.CoTaskMemFree(p_path)
            return resolved
    except Exception:  # noqa: BLE001
        return None
    return None


def _windows_documents_dir() -> Path | None:
    """Resolve the active Windows Documents folder (including OneDrive redirection)."""
    if sys.platform != "win32":
        return None
    resolved = _windows_known_documents_dir()
    if resolved is not None:
        return resolved
    if winreg is None:
        return None
    try:
        with winreg.OpenKey(
            winreg.HKEY_CURRENT_USER,
            r"Software\Microsoft\Windows\CurrentVersion\Explorer\User Shell Folders",
        ) as key:
            raw_val, _ = winreg.QueryValueEx(key, "Personal")
            if isinstance(raw_val, str) and raw_val.strip():
                return Path(os.path.expandvars(raw_val.strip()))
    except OSError:
        return None
    return None


def default_logs_dir(
    product_name: str = PRODUCT_NAME,
    *,
    platform: str | None = None,
    environ: Mapping[str, str] | None = None,
) -> Path:
    """Return the default per-user directory for automatic telemetry recordings."""
    plat = sys.platform if platform is None else platform
    explicit_env = environ is not None
    env: Mapping[str, str] = os.environ if environ is None else environ
    if plat.startswith("win") and not explicit_env:
        win_docs = _windows_documents_dir()
        if win_docs is not None:
            return win_docs / product_name / "Logs"
    home_raw = (
        env.get("USERPROFILE") or env.get("HOME") if plat.startswith("win") else env.get("HOME")
    )
    home = Path(home_raw) if home_raw is not None and home_raw else Path.home()
    if plat == "darwin" or plat.startswith("win"):
        return home / "Documents" / product_name / "Logs"
    return home / f"{PRODUCT_SLUG}-logs"


def default_path(
    product_name: str,
    product_slug: str,
    *,
    platform: str | None = None,
    environ: Mapping[str, str] | None = None,
) -> Path:
    """Return the per-user settings file of this platform."""
    plat = sys.platform if platform is None else platform
    env: Mapping[str, str] = os.environ if environ is None else environ
    home_val = env.get("HOME")
    home = Path(home_val) if home_val is not None and home_val else Path.home()
    if plat == "darwin":
        return home / "Library/Application Support" / product_name / FILE_NAME
    if plat.startswith("win"):
        base = env.get("APPDATA")
        root = Path(base) if base is not None and base else home / "AppData/Roaming"
        return root / product_name / FILE_NAME
    base = env.get("XDG_CONFIG_HOME")
    root = Path(base) if base is not None and base else home / ".config"
    return root / product_slug / FILE_NAME


def default_plugins_dir(
    product_name: str = PRODUCT_NAME,
    product_slug: str = PRODUCT_SLUG,
    *,
    platform: str | None = None,
    environ: Mapping[str, str] | None = None,
) -> Path:
    """Return the per-user directory for installed external workbench plugins."""
    return (
        default_path(product_name, product_slug, platform=platform, environ=environ).parent
        / PLUGIN_DIR_NAME
    )


def effective_workspace(
    settings: Settings,
    *,
    preset_registry: object = None,
) -> Workspace:
    """Return the saved workspace, or the built-in Demo Preset workspace when unset."""
    del preset_registry
    if settings.workspace is not None:
        return settings.workspace
    return dashboard_presets.default_workspace()


def normalize_catalog_source(raw: object) -> str:
    """Normalize persisted non-replay catalog source identifier.

    Accepts ``""``, ``"builtin_demo"``, ``"none"``, ``"can_decoder"``, or
    ``"can_decoder:<scope>"`` (ASCII lowercase, max 128 chars, no control chars).
    """
    if not isinstance(raw, str):
        return ""
    cleaned = raw.strip().lower()
    if (
        not cleaned
        or len(cleaned) > 128
        or not cleaned.isascii()
        or any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in cleaned)
    ):
        return ""
    if cleaned in {"builtin_demo", "none", "can_decoder"}:
        return cleaned
    if cleaned.startswith("can_decoder:"):
        scope = cleaned.removeprefix("can_decoder:").strip()
        if scope and not any(ch.isspace() for ch in scope):
            return f"can_decoder:{scope}"
    return ""


def normalize_skipped_plugin_releases(raw: object) -> dict[str, str]:
    """Normalize persisted per-plugin skipped release tokens (``{plugin_id: version@tag}``)."""
    from collections.abc import Mapping as AbcMapping  # noqa: PLC0415

    if not isinstance(raw, AbcMapping):
        return {}
    from nulz.plugins.api import validate_plugin_id  # noqa: PLC0415

    out: dict[str, str] = {}
    for raw_pid, raw_token in raw.items():
        if len(out) >= 128 or not isinstance(raw_pid, str) or not isinstance(raw_token, str):
            continue
        try:
            pid = validate_plugin_id(raw_pid)
        except ValueError:
            continue
        token = raw_token.strip()
        if not token or len(token) > 128 or any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in token):
            continue
        out[pid] = token
    return out


def normalize_dynamic_watch_selections(raw: object) -> dict[str, dict[str, Any]]:
    """Normalize persisted UI dialog selections per watch provider (never auto-transmitted)."""
    from collections.abc import Mapping as AbcMapping  # noqa: PLC0415

    if not isinstance(raw, AbcMapping):
        return {}
    out: dict[str, dict[str, Any]] = {}
    for raw_pid, raw_entry in raw.items():
        if len(out) >= 32 or not isinstance(raw_pid, str) or not isinstance(raw_entry, AbcMapping):
            continue
        pid = raw_pid.strip().lower()[:64]
        if not pid or "\x00" in pid:
            continue
        raw_keys = raw_entry.get("signal_keys")
        keys: list[str] = []
        seen: set[str] = set()
        if isinstance(raw_keys, (list, tuple)):
            for item in raw_keys:
                if len(keys) >= 64 or not isinstance(item, str):
                    continue
                cleaned = item.strip()[:128]
                if cleaned and "\x00" not in cleaned and cleaned not in seen:
                    seen.add(cleaned)
                    keys.append(cleaned)
        raw_div = raw_entry.get("divider", 1)
        divider = raw_div if type(raw_div) is int and 1 <= raw_div <= 64 else 1
        out[pid] = {"signal_keys": keys, "divider": divider}
    return out


def normalize_telemetry_id(raw: object) -> str:
    """Normalize persisted anonymous telemetry installation UUID."""
    if isinstance(raw, str):
        cleaned = raw.strip()
        if (
            cleaned
            and len(cleaned) <= 64
            and cleaned.isascii()
            and all(0x20 < ord(ch) < 0x7F for ch in cleaned)
        ):
            return cleaned
    return ""


def normalize_toolbar_button_style(raw: object) -> str:
    """Normalize toolbar button style to 'icon_text' or 'icon_only'."""
    if isinstance(raw, str):
        cleaned = raw.strip().lower()
        if cleaned in TOOLBAR_BUTTON_STYLES:
            return cleaned
    return DEFAULT_TOOLBAR_BUTTON_STYLE


def normalize_update_channel(raw: object, *, default: str | None = None) -> str:
    """Normalize update channel to 'stable' or 'prerelease'."""
    if isinstance(raw, str):
        cleaned = raw.strip().lower()
        if cleaned in UPDATE_CHANNELS:
            return cleaned
    if isinstance(default, str) and default in UPDATE_CHANNELS:
        return default
    return default_update_channel()


def resolve_update_channel_setting(
    raw_channel: object,
    raw_explicit: object,
    *,
    app_version: str | None = None,
) -> tuple[str, bool]:
    """Resolve ``(update_channel, update_channel_explicit)`` for the running build.

    Prerelease builds automatically default to ``"prerelease"`` for both fresh configs
    and legacy configs with auto-written ``"stable"`` (lacking ``update_channel_explicit``),
    while explicit user choices (``update_channel_explicit=True`` or a legacy
    ``"prerelease"`` opt-in) are preserved.
    """
    default_ch = default_update_channel(app_version)
    valid_ch: str | None = None
    if isinstance(raw_channel, str):
        cleaned = raw_channel.strip().lower()
        if cleaned in UPDATE_CHANNELS:
            valid_ch = cleaned

    if raw_explicit is True:
        if valid_ch is not None:
            return valid_ch, True
        return default_ch, False
    if raw_explicit is False:
        return default_ch, False
    if valid_ch == "prerelease":
        return "prerelease", True
    return default_ch, False


def normalize_definition_plugin_priority(raw: object) -> int | None:
    """Normalize persisted plugin ROM-definition insertion rank, or ``None`` for auto."""
    if isinstance(raw, int) and not isinstance(raw, bool):
        return max(0, min(raw, MAX_DEFINITION_SOURCES))
    return None


def normalize(  # noqa: PLR0913
    document: object,
    *,
    catalog: Iterable[str] | None = None,
    default_hero: Iterable[str] = (),
    limit: int = HERO_LIMIT,
    registry: WidgetRegistry | None = None,
    dock_registry: DockRegistry | None = None,
    app_version: str | None = None,
) -> Settings:
    """Build settings from a decoded JSON document of any shape."""
    doc: dict[str, Any] = document if isinstance(document, dict) else {}
    theme = normalize_theme(doc.get("theme"))
    raw_hero = doc.get("hero")
    hero_input: Iterable[object] = raw_hero if isinstance(raw_hero, list) else default_hero
    reg = registry or default_widget_registry()
    parsed_def_sources = normalize_definition_sources(doc.get("definition_sources"))
    update_channel, update_channel_explicit = resolve_update_channel_setting(
        doc.get("update_channel"),
        doc.get("update_channel_explicit"),
        app_version=app_version,
    )
    return Settings(
        theme=theme,
        hero=normalize_hero(hero_input, catalog, limit=limit),
        timer=doc.get("timer") is True,
        record_trc=doc.get("record_trc") is True,
        ui_rate=normalize_ui_rate(doc.get("ui_rate")),
        ui_scale=normalize_ui_scale(doc.get("ui_scale")),
        sound_effects=doc.get("sound_effects") is not False,
        sound_scheme=normalize_sound_scheme(doc.get("sound_scheme")),
        sound_overrides=normalize_sound_overrides(doc.get("sound_overrides")),
        dock_widths=normalize_dock_widths(doc.get("dock_widths"), dock_registry=dock_registry),
        workspace=normalize_workspace(doc.get("workspace"), registry=reg),
        presets=normalize_presets(doc.get("presets"), registry=reg),
        active_preset_id=normalize_path_str(doc.get("active_preset_id"))[:120],
        active_preset_name=normalize_path_str(doc.get("active_preset_name"))[:120],
        catalog_source=normalize_catalog_source(doc.get("catalog_source")),
        logs_dir=normalize_path_str(doc.get("logs_dir")),
        last_defs_path=normalize_path_str(doc.get("last_defs_path")),
        logger_xml_path=normalize_path_str(doc.get("logger_xml_path")),
        definition_sources=parsed_def_sources,
        definition_sources_configured=(
            doc.get("definition_sources_configured") is True or bool(parsed_def_sources)
        ),
        definition_plugin_priority=normalize_definition_plugin_priority(
            doc.get("definition_plugin_priority")
        ),
        last_rom_path=normalize_path_str(doc.get("last_rom_path")),
        last_dirs=normalize_last_dirs(doc.get("last_dirs")),
        show_fps_overlay=doc.get("show_fps_overlay") is True,
        unit_system=dashboard_units.normalize_unit_system(doc.get("unit_system")),
        channel_units=dashboard_units.sanitize_channel_units(doc.get("channel_units")),
        agent=normalize_agent(doc.get("agent")),
        connection=normalize_connection(doc.get("connection")),
        auto_connect=doc.get("auto_connect") is True,
        auto_check_updates=doc.get("auto_check_updates") is not False,
        update_channel=update_channel,
        update_channel_explicit=update_channel_explicit,
        skipped_version=normalize_skipped_version(doc.get("skipped_version")),
        skipped_plugin_releases=normalize_skipped_plugin_releases(
            doc.get("skipped_plugin_releases")
        ),
        plugin_catalog_hint_dismissed=doc.get("plugin_catalog_hint_dismissed") is True,
        disabled_plugins=normalize_disabled_plugins(doc.get("disabled_plugins")),
        enabled_plugins=normalize_enabled_plugins(doc.get("enabled_plugins")),
        plugin_dirs=normalize_plugin_dirs(doc.get("plugin_dirs")),
        plugin_settings=normalize_plugin_settings(doc.get("plugin_settings")),
        dynamic_watch_selections=normalize_dynamic_watch_selections(
            doc.get("dynamic_watch_selections")
        ),
        toolbar_button_style=normalize_toolbar_button_style(doc.get("toolbar_button_style")),
        dock_layout_state=normalize_dock_layout_state(doc.get("dock_layout_state")),
        window_state=normalize_dock_layout_state(doc.get("window_state")),
        window_geometry=normalize_dock_layout_state(doc.get("window_geometry")),
        dock_hover_open=doc.get("dock_hover_open") is True,
        log_level=normalize_log_level(doc.get("log_level")),
        telemetry_enabled=doc.get("telemetry_enabled") is not False,
        telemetry_id=normalize_telemetry_id(doc.get("telemetry_id")),
    )


def read_log_level(path: str | Path | None) -> str:
    """Read only the persisted ``log_level`` from ``path`` without decoding full settings."""
    if path is None:
        return DEFAULT_LOG_LEVEL
    try:
        document = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return DEFAULT_LOG_LEVEL
    if not isinstance(document, dict):
        return DEFAULT_LOG_LEVEL
    return normalize_log_level(document.get("log_level"))


def load(  # noqa: PLR0913
    path: str | Path | None,
    *,
    catalog: Iterable[str] | None = None,
    default_hero: Iterable[str] = (),
    limit: int = HERO_LIMIT,
    registry: WidgetRegistry | None = None,
    dock_registry: DockRegistry | None = None,
    app_version: str | None = None,
) -> Settings:
    """Read the settings file; a missing or damaged file gives the defaults."""
    document: object = None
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
        app_version=app_version,
    )


def to_document(settings: Settings) -> dict[str, Any]:
    """Serialize Settings to a v2 JSON dictionary (never writing Vprog or demo flags)."""
    norm_update_channel = normalize_update_channel(settings.update_channel)
    explicit_update_channel = bool(
        settings.update_channel_explicit or norm_update_channel != default_update_channel()
    )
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
        "workspace": settings.workspace.to_dict() if settings.workspace is not None else None,
        "presets": [preset.to_dict() for preset in settings.presets],
        "active_preset_id": normalize_path_str(settings.active_preset_id)[:120],
        "active_preset_name": normalize_path_str(settings.active_preset_name)[:120],
        "catalog_source": normalize_catalog_source(settings.catalog_source),
        "logs_dir": normalize_path_str(settings.logs_dir),
        "last_defs_path": normalize_path_str(settings.last_defs_path),
        "logger_xml_path": normalize_path_str(settings.logger_xml_path),
        "definition_sources": [
            {"path": item.path, "enabled": bool(item.enabled)}
            for item in normalize_definition_sources(settings.definition_sources)
        ],
        "definition_sources_configured": bool(
            settings.definition_sources_configured or settings.definition_sources
        ),
        "definition_plugin_priority": normalize_definition_plugin_priority(
            settings.definition_plugin_priority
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
                if k in AGENT_ENGINES
            },
        },
        "connection": {
            "provider_id": settings.connection.provider_id,
            "interface": settings.connection.interface,
            "channel": settings.connection.channel,
            "channel_label": settings.connection.channel_label,
            "bitrate": int(settings.connection.bitrate),
            "listen_only": bool(settings.connection.listen_only),
            "options": normalize_connection_options(settings.connection.options),
            "connect_mode": (
                settings.connection.connect_mode
                if settings.connection.connect_mode in {"can", "protocol"}
                else "can"
            ),
            "connect_target_id": (
                settings.connection.connect_target_id
                if settings.connection.connect_mode == "protocol"
                else ""
            ),
        },
        "auto_connect": bool(settings.auto_connect),
        "auto_check_updates": bool(settings.auto_check_updates),
        "update_channel": norm_update_channel,
        "update_channel_explicit": explicit_update_channel,
        "skipped_version": normalize_skipped_version(settings.skipped_version),
        "skipped_plugin_releases": normalize_skipped_plugin_releases(
            settings.skipped_plugin_releases
        ),
        "plugin_catalog_hint_dismissed": bool(settings.plugin_catalog_hint_dismissed),
        "disabled_plugins": list(normalize_disabled_plugins(settings.disabled_plugins)),
        "enabled_plugins": list(normalize_enabled_plugins(settings.enabled_plugins)),
        "plugin_dirs": list(normalize_plugin_dirs(settings.plugin_dirs)),
        "plugin_settings": normalize_plugin_settings(settings.plugin_settings),
        "dynamic_watch_selections": normalize_dynamic_watch_selections(
            settings.dynamic_watch_selections
        ),
        "toolbar_button_style": normalize_toolbar_button_style(settings.toolbar_button_style),
        "dock_layout_state": normalize_dock_layout_state(settings.dock_layout_state),
        "window_state": normalize_dock_layout_state(settings.window_state),
        "window_geometry": normalize_dock_layout_state(settings.window_geometry),
        "dock_hover_open": bool(settings.dock_hover_open),
        "log_level": normalize_log_level(settings.log_level),
        "telemetry_enabled": bool(settings.telemetry_enabled),
        "telemetry_id": normalize_telemetry_id(settings.telemetry_id),
    }


def save(path: str | Path, settings: Settings) -> Path:
    """Replace the settings file atomically."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    document = to_document(settings)
    handle, temporary_name = tempfile.mkstemp(
        prefix=target.name + ".",
        suffix=".tmp",
        dir=target.parent,
    )
    temporary = Path(temporary_name)
    try:
        with os.fdopen(handle, "w", encoding="utf-8") as stream:
            json.dump(document, stream, indent=2)
            stream.write("\n")
        temporary.replace(target)
    except BaseException:
        with contextlib.suppress(OSError):
            temporary.unlink()
        raise
    return target


__all__ = [
    "AGENT_ENGINES",
    "CLI_TOOL_POLICIES",
    "CLI_TOOL_POLICY_ALIASES",
    "DEFAULT_DOCK_WIDTHS",
    "DEFAULT_LOG_LEVEL",
    "DEFAULT_MCP_PORT",
    "DEFAULT_THEME",
    "DEFAULT_TOOLBAR_BUTTON_STYLE",
    "DEFAULT_UI_RATE",
    "DEFAULT_UPDATE_CHANNEL",
    "FILE_NAME",
    "FORBIDDEN_PERSISTED_KEYS",
    "HERO_LIMIT",
    "LAST_DIR_KEYS",
    "LOG_LEVELS",
    "LOG_LEVEL_ALIASES",
    "MAX_DEFINITION_SOURCES",
    "MAX_PRESETS",
    "MCP_SCOPES",
    "ROM_EDIT_POLICIES",
    "SETTINGS_VERSION",
    "THEMES",
    "THEME_ALIASES",
    "TOOLBAR_BUTTON_STYLES",
    "UI_RATES",
    "UPDATE_CHANNELS",
    "AgentSettings",
    "ConnectionSettings",
    "DefinitionSourceSetting",
    "HeroChoice",
    "HeroSelection",
    "SessionPreset",
    "Settings",
    "Workspace",
    "_sanitize_plugin_setting_value",
    "_windows_documents_dir",
    "default_dock_registry",
    "default_logs_dir",
    "default_path",
    "default_plugins_dir",
    "default_update_channel",
    "default_widget_registry",
    "effective_workspace",
    "load",
    "normalize",
    "normalize_agent",
    "normalize_catalog_source",
    "normalize_connection",
    "normalize_definition_sources",
    "normalize_disabled_plugins",
    "normalize_dock_layout_state",
    "normalize_dock_widths",
    "normalize_enabled_plugins",
    "normalize_hero",
    "normalize_last_dirs",
    "normalize_log_level",
    "normalize_path_str",
    "normalize_plugin_dirs",
    "normalize_plugin_settings",
    "normalize_presets",
    "normalize_skipped_plugin_releases",
    "normalize_skipped_version",
    "normalize_sound_overrides",
    "normalize_sound_scheme",
    "normalize_telemetry_id",
    "normalize_theme",
    "normalize_toolbar_button_style",
    "normalize_ui_rate",
    "normalize_ui_scale",
    "normalize_update_channel",
    "normalize_workspace",
    "read_log_level",
    "resolve_update_channel_setting",
    "save",
    "to_document",
]
