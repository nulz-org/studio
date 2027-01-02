"""Separated ownership and legacy migration for user vs plugin-bundled ROM definitions."""

from __future__ import annotations

import contextlib
import os
from collections.abc import Iterable, Sequence
from pathlib import Path
from typing import TYPE_CHECKING

from nulz import settings as dashboard_settings
from nulz.rom.def_manager import DefinitionManager, DefinitionSourceEntry, PluginRomDefSource
from nulz.rom.defs import RomDefinitionPack, default_definition_pack_path

if TYPE_CHECKING:
    from nulz.qt_ui.rom.plugin_core import _RomPluginCore


def norm_resolved_path(raw: Path | str) -> tuple[Path | None, str]:
    """Resolve ``raw`` without requiring existence and return ``(path, normcase_key)``."""
    text = str(raw).strip()
    if not text or "\x00" in text:
        return None, ""
    try:
        resolved = Path(text).expanduser().resolve(strict=False)
    except (OSError, ValueError):
        return None, ""
    return resolved, os.path.normcase(str(resolved))


def collect_plugin_dirs(window: object) -> tuple[Path, ...]:
    """Collect deduplicated plugin root directories configured for ``window``."""
    raw_dirs: list[Path | str] = []
    win_dirs = getattr(window, "_plugin_dirs", ())
    if isinstance(win_dirs, Iterable) and not isinstance(win_dirs, (str, bytes)):
        raw_dirs.extend(p for p in win_dirs if isinstance(p, (Path, str)))
    single_dir = getattr(window, "_plugins_dir", None)
    if isinstance(single_dir, (Path, str)):
        raw_dirs.append(single_dir)
    with contextlib.suppress(OSError, ValueError):
        raw_dirs.append(dashboard_settings.default_plugins_dir())

    out: list[Path] = []
    seen: set[str] = set()
    for raw in raw_dirs:
        resolved, key = norm_resolved_path(raw)
        if resolved is None or not key or key in seen:
            continue
        seen.add(key)
        out.append(resolved)
    return tuple(out)


def collect_plugin_rom_def_sources(window: object) -> tuple[PluginRomDefSource, ...]:
    """Return ``PluginRomDefSource`` metadata exposed by ``window.plugin_host``."""
    host = getattr(window, "plugin_host", None)
    meta_fn = getattr(host, "rom_definition_source_metadata", None)
    if not callable(meta_fn):
        return ()
    with contextlib.suppress(Exception):
        raw = meta_fn()
        if isinstance(raw, tuple):
            return tuple(item for item in raw if isinstance(item, PluginRomDefSource))
    return ()


def collect_bundled_plugin_definition_paths(window: object) -> tuple[Path, ...]:
    """Return deduplicated existing plugin-bundled ROM definition paths from ``PluginHost``."""
    host = getattr(window, "plugin_host", None)
    bundled_fn = getattr(host, "bundled_rom_definition_paths", None)
    if not callable(bundled_fn):
        return ()
    out: list[Path] = []
    seen: set[str] = set()
    with contextlib.suppress(Exception):
        raw_paths = bundled_fn()
        if isinstance(raw_paths, Iterable) and not isinstance(raw_paths, (str, bytes)):
            for raw in raw_paths:
                if not isinstance(raw, (Path, os.PathLike, str)):
                    continue
                resolved, key = norm_resolved_path(Path(raw))
                if resolved is None or not key or key in seen or not resolved.exists():
                    continue
                seen.add(key)
                out.append(resolved)
    return tuple(out)


def _path_is_within(path: Path, parent: Path) -> bool:
    try:
        return path != parent and path.is_relative_to(parent)
    except ValueError:
        return False


def is_plugin_owned_definition_path(
    raw_path: Path | str,
    *,
    plugin_sources: Sequence[PluginRomDefSource],
    plugin_dirs: Sequence[Path],
) -> bool:
    """Return True when ``raw_path`` belongs to a plugin-bundled definition or plugin directory."""
    resolved, key = norm_resolved_path(raw_path)
    if resolved is None or not key:
        return False

    for ps in plugin_sources:
        ps_resolved, ps_key = norm_resolved_path(ps.path)
        if ps_resolved is not None:
            if ps_key == key:
                return True
            if (ps_resolved.is_dir() or not ps_resolved.suffix) and _path_is_within(
                resolved, ps_resolved
            ):
                return True
        if ps.plugin_root is not None:
            root_resolved, root_key = norm_resolved_path(ps.plugin_root)
            if root_resolved is not None and (
                root_key == key or _path_is_within(resolved, root_resolved)
            ):
                return True

    return any(_path_is_within(resolved, pdir) for pdir in plugin_dirs)


def split_user_and_plugin_entries(
    entries: Sequence[DefinitionSourceEntry],
    *,
    plugin_sources: Sequence[PluginRomDefSource],
    plugin_dirs: Sequence[Path],
) -> tuple[tuple[DefinitionSourceEntry, ...], bool]:
    """Separate user-configured entries from plugin-owned paths, deduplicated by resolved path."""
    user_entries: list[DefinitionSourceEntry] = []
    seen: set[str] = set()
    had_plugin = False
    for entry in entries:
        resolved, key = norm_resolved_path(entry.path)
        if resolved is None or not key:
            continue
        if is_plugin_owned_definition_path(
            resolved, plugin_sources=plugin_sources, plugin_dirs=plugin_dirs
        ):
            had_plugin = True
            continue
        if key in seen:
            continue
        seen.add(key)
        user_entries.append(DefinitionSourceEntry(path=entry.path, enabled=bool(entry.enabled)))
    return tuple(user_entries), had_plugin


def migrate_persisted_definition_sources(
    settings: dashboard_settings.Settings,
    *,
    plugin_sources: Sequence[PluginRomDefSource],
    plugin_dirs: Sequence[Path],
) -> tuple[tuple[dashboard_settings.DefinitionSourceSetting, ...], bool, str, bool]:
    """Strip legacy plugin-owned paths from persisted user settings.

    Returns ``(user_sources, configured_flag, clean_last_defs_path, did_migrate)``.
    """
    raw_sources = tuple(settings.definition_sources)
    raw_configured = bool(settings.definition_sources_configured)
    raw_last_defs = str(settings.last_defs_path or "").strip()

    clean_sources: list[dashboard_settings.DefinitionSourceSetting] = []
    seen: set[str] = set()
    stripped_sources = False
    for item in raw_sources:
        resolved, key = norm_resolved_path(item.path)
        if resolved is None or not key:
            stripped_sources = True
            continue
        if is_plugin_owned_definition_path(
            resolved, plugin_sources=plugin_sources, plugin_dirs=plugin_dirs
        ):
            stripped_sources = True
            continue
        if key in seen:
            stripped_sources = True
            continue
        seen.add(key)
        clean_sources.append(
            dashboard_settings.DefinitionSourceSetting(path=item.path, enabled=bool(item.enabled))
        )

    clean_last_defs = raw_last_defs
    stripped_last_defs = False
    if raw_last_defs and is_plugin_owned_definition_path(
        raw_last_defs, plugin_sources=plugin_sources, plugin_dirs=plugin_dirs
    ):
        clean_last_defs = next((src.path for src in clean_sources if src.enabled), "")
        stripped_last_defs = True

    if stripped_sources and not clean_sources:
        next_configured = False
    elif clean_sources:
        next_configured = True
    else:
        next_configured = raw_configured

    did_migrate = stripped_sources or stripped_last_defs or (next_configured != raw_configured)
    return tuple(clean_sources), next_configured, clean_last_defs, did_migrate


def compute_plugin_priority_from_entries(
    entries: Sequence[DefinitionSourceEntry],
    *,
    plugin_sources: Sequence[PluginRomDefSource],
    plugin_dirs: Sequence[Path],
) -> int | None:
    """Return how many user sources precede the first plugin-owned source, or ``None``."""
    user_before = 0
    seen: set[str] = set()
    for entry in entries:
        resolved, key = norm_resolved_path(entry.path)
        if resolved is None or not key:
            continue
        if is_plugin_owned_definition_path(
            resolved, plugin_sources=plugin_sources, plugin_dirs=plugin_dirs
        ):
            return user_before
        if key in seen:
            continue
        seen.add(key)
        user_before += 1
    return None


def _append_unique_existing(
    candidates: Iterable[Path | str | None],
    seen: set[str],
) -> list[DefinitionSourceEntry]:
    out: list[DefinitionSourceEntry] = []
    for candidate in candidates:
        if candidate is None:
            continue
        resolved, key = norm_resolved_path(candidate)
        if resolved is None or not key or key in seen or not resolved.exists():
            continue
        seen.add(key)
        out.append(DefinitionSourceEntry(path=str(resolved), enabled=True))
    return out


def build_effective_definition_entries(  # noqa: PLR0913
    user_entries: Sequence[DefinitionSourceEntry],
    *,
    include_plugin_bundled: bool,
    bundled_paths: Sequence[Path],
    default_env_path: Path | None,
    last_defs_path: str = "",
    plugin_sources: Sequence[PluginRomDefSource] = (),
    plugin_dirs: Sequence[Path] = (),
    plugin_priority: int | None = None,
) -> list[DefinitionSourceEntry]:
    """Combine user-configured sources with dynamic plugin-bundled packs in priority order.

    When ``plugin_priority`` is ``None``, dynamic plugin-bundled packs follow user sources
    (and ``DefinitionManager.load_all()`` resolves native checksum-capable definitions ahead
    of RomRaider XML fallbacks). When ``plugin_priority`` is an explicit non-negative integer
    saved from Definition Manager, dynamic plugin packs are inserted at that slot.
    """
    user_out: list[DefinitionSourceEntry] = []
    seen: set[str] = set()

    for entry in user_entries:
        resolved, key = norm_resolved_path(entry.path)
        if resolved is None or not key or key in seen:
            continue
        seen.add(key)
        user_out.append(DefinitionSourceEntry(path=entry.path, enabled=bool(entry.enabled)))

    if not include_plugin_bundled:
        return user_out

    if (
        not user_out
        and last_defs_path.strip()
        and not is_plugin_owned_definition_path(
            last_defs_path, plugin_sources=plugin_sources, plugin_dirs=plugin_dirs
        )
    ):
        resolved_last, key_last = norm_resolved_path(last_defs_path)
        if (
            resolved_last is not None
            and key_last
            and key_last not in seen
            and resolved_last.exists()
        ):
            seen.add(key_last)
            user_out.append(DefinitionSourceEntry(path=str(resolved_last), enabled=True))

    plugin_out = _append_unique_existing(bundled_paths, seen)
    env_out = _append_unique_existing((default_env_path,), seen)
    if not plugin_out:
        return [*user_out, *env_out]

    insert_at = (
        len(user_out)
        if plugin_priority is None
        else max(0, min(int(plugin_priority), len(user_out)))
    )
    return [*user_out[:insert_at], *plugin_out, *user_out[insert_at:], *env_out]


def load_effective_sources(
    plugin: _RomPluginCore,
    user_entries: Sequence[DefinitionSourceEntry],
    *,
    include_plugin_bundled: bool,
    last_defs_path: str = "",
    plugin_priority: int | None = None,
) -> RomDefinitionPack:
    """Load effective user + dynamic plugin ROM definitions into ``plugin.def_manager``."""
    plugin_sources = collect_plugin_rom_def_sources(plugin.window)
    plugin_dirs = collect_plugin_dirs(plugin.window)
    entries = build_effective_definition_entries(
        user_entries,
        include_plugin_bundled=include_plugin_bundled,
        bundled_paths=collect_bundled_plugin_definition_paths(plugin.window),
        default_env_path=default_definition_pack_path(),
        last_defs_path=last_defs_path,
        plugin_sources=plugin_sources,
        plugin_dirs=plugin_dirs,
        plugin_priority=plugin_priority,
    )
    if not entries:
        plugin.def_manager.replace_entries(())
        plugin.pack = None
        return plugin.def_manager.pack()
    cs_reg = plugin.def_manager.checksum_registry
    prefer_native = plugin_priority is None
    probe = DefinitionManager(
        entries,
        registry=plugin.def_manager.registry,
        checksum_registry=cs_reg,
        prefer_native_with_checksum=prefer_native,
    )
    pack, statuses = probe.load_all()
    if not user_entries:
        loaded_entries = [st.entry for st in statuses if st.loaded]
        if len(loaded_entries) != len(entries):
            probe = DefinitionManager(
                loaded_entries,
                registry=plugin.def_manager.registry,
                checksum_registry=cs_reg,
                prefer_native_with_checksum=prefer_native,
            )
            pack, _statuses = probe.load_all()
    plugin.def_manager = probe
    plugin.pack = pack if pack.roms else None
    return pack


def restore_and_migrate_definition_sources(plugin: _RomPluginCore) -> None:
    """Migrate legacy plugin paths out of persisted settings and restore active ROM definitions."""
    settings = plugin.window.controller.settings
    plugin_sources = collect_plugin_rom_def_sources(plugin.window)
    plugin_dirs = collect_plugin_dirs(plugin.window)
    user_sources, configured, clean_last_defs, did_migrate = migrate_persisted_definition_sources(
        settings,
        plugin_sources=plugin_sources,
        plugin_dirs=plugin_dirs,
    )
    plugin_priority = (
        None
        if (did_migrate and not user_sources)
        else getattr(settings, "definition_plugin_priority", None)
    )
    if did_migrate:
        plugin.window.controller.store_settings(
            definition_sources=user_sources,
            definition_sources_configured=configured,
            definition_plugin_priority=plugin_priority,
            last_defs_path=clean_last_defs,
        )
        plugin.window.controller.flush_settings()
    if not user_sources and configured:
        plugin._include_plugin_bundled_defs = False  # noqa: SLF001
        plugin._using_autoloaded_defs = False  # noqa: SLF001
        plugin._ephemeral_replace_only = False  # noqa: SLF001
        plugin.def_manager.replace_entries(())
        plugin.pack = None
        plugin.tree_dock.set_pack_summary(plugin._format_pack_summary())  # noqa: SLF001
        plugin._refresh_chrome()  # noqa: SLF001
        plugin.window.update_ecu_identity_label()
        return
    plugin._include_plugin_bundled_defs = True  # noqa: SLF001
    plugin._using_autoloaded_defs = not bool(user_sources)  # noqa: SLF001
    plugin._ephemeral_replace_only = False  # noqa: SLF001
    user_entries = [DefinitionSourceEntry(path=s.path, enabled=s.enabled) for s in user_sources]
    with contextlib.suppress(Exception):
        load_effective_sources(
            plugin,
            user_entries,
            include_plugin_bundled=True,
            last_defs_path=clean_last_defs,
            plugin_priority=plugin_priority,
        )
    plugin.tree_dock.set_pack_summary(plugin._format_pack_summary())  # noqa: SLF001
    plugin._refresh_chrome()  # noqa: SLF001
    plugin.window.update_ecu_identity_label()


def refresh_plugin_definitions(plugin: _RomPluginCore) -> None:
    """Re-sync dynamic plugin-bundled ROM definitions alongside persisted user sources."""
    if plugin._ephemeral_replace_only:  # noqa: SLF001
        return
    settings = plugin.window.controller.settings
    saved_sources = settings.definition_sources
    sources_configured = bool(getattr(settings, "definition_sources_configured", False))
    if not saved_sources and sources_configured:
        return
    plugin_sources = collect_plugin_rom_def_sources(plugin.window)
    plugin_dirs = collect_plugin_dirs(plugin.window)
    user_entries, _had_plugin = split_user_and_plugin_entries(
        [DefinitionSourceEntry(path=s.path, enabled=s.enabled) for s in saved_sources],
        plugin_sources=plugin_sources,
        plugin_dirs=plugin_dirs,
    )
    plugin._include_plugin_bundled_defs = True  # noqa: SLF001
    plugin._using_autoloaded_defs = not bool(user_entries)  # noqa: SLF001
    load_effective_sources(
        plugin,
        user_entries,
        include_plugin_bundled=True,
        last_defs_path=settings.last_defs_path,
        plugin_priority=getattr(settings, "definition_plugin_priority", None),
    )
    plugin.tree_dock.set_pack_summary(plugin._format_pack_summary())  # noqa: SLF001
    plugin._refresh_chrome()  # noqa: SLF001
    plugin.window.update_ecu_identity_label()


def apply_definition_sources(
    plugin: _RomPluginCore,
    entries: Sequence[DefinitionSourceEntry],
    *,
    persist: bool = True,
) -> RomDefinitionPack:
    """Apply definition sources, persisting only user-configured paths, and rebind sessions."""
    if persist:
        plugin._ephemeral_replace_only = False  # noqa: SLF001
        plugin_sources = collect_plugin_rom_def_sources(plugin.window)
        plugin_dirs = collect_plugin_dirs(plugin.window)
        user_entries, had_plugin_entries = split_user_and_plugin_entries(
            entries,
            plugin_sources=plugin_sources,
            plugin_dirs=plugin_dirs,
        )
        explicit_plugin_priority = (
            compute_plugin_priority_from_entries(
                entries,
                plugin_sources=plugin_sources,
                plugin_dirs=plugin_dirs,
            )
            if had_plugin_entries
            else None
        )
        if not entries:
            plugin._include_plugin_bundled_defs = False  # noqa: SLF001
            plugin._using_autoloaded_defs = False  # noqa: SLF001
            plugin.def_manager.replace_entries(())
            pack, _statuses = plugin.def_manager.load_all()
            plugin.pack = None
            plugin.window.controller.store_settings(
                definition_sources=(),
                definition_sources_configured=True,
                definition_plugin_priority=None,
                last_defs_path="",
            )
        elif not user_entries and had_plugin_entries:
            plugin._include_plugin_bundled_defs = True  # noqa: SLF001
            plugin._using_autoloaded_defs = True  # noqa: SLF001
            pack = load_effective_sources(
                plugin, (), include_plugin_bundled=True, plugin_priority=None
            )
            plugin.window.controller.store_settings(
                definition_sources=(),
                definition_sources_configured=False,
                definition_plugin_priority=None,
                last_defs_path="",
            )
        else:
            plugin._include_plugin_bundled_defs = True  # noqa: SLF001
            plugin._using_autoloaded_defs = False  # noqa: SLF001
            pack = load_effective_sources(
                plugin,
                user_entries,
                include_plugin_bundled=True,
                plugin_priority=explicit_plugin_priority,
            )
            settings_sources = tuple(
                dashboard_settings.DefinitionSourceSetting(path=e.path, enabled=e.enabled)
                for e in user_entries
            )
            primary_path = next((e.path for e in user_entries if e.enabled), "")
            plugin.window.controller.store_settings(
                definition_sources=settings_sources,
                definition_sources_configured=True,
                definition_plugin_priority=explicit_plugin_priority,
                last_defs_path=primary_path,
            )
        plugin.window.controller.flush_settings()
    else:
        plugin.def_manager.replace_entries(entries)
        pack, _statuses = plugin.def_manager.load_all()
        plugin.pack = pack if pack.roms else None
    plugin._rebind_open_sessions()  # noqa: SLF001
    return pack


def _build_load_pack_entries(  # noqa: PLR0913
    plugin: _RomPluginCore,
    resolved: Path,
    *,
    is_plugin_path: bool,
    persist: bool,
    replace_sources: bool,
    plugin_sources: Sequence[PluginRomDefSource],
    plugin_dirs: Sequence[Path],
    plugin_priority: int | None = None,
) -> list[DefinitionSourceEntry]:
    _, resolved_key = norm_resolved_path(resolved)
    if not persist:
        if replace_sources:
            return [DefinitionSourceEntry(path=str(resolved), enabled=True)]
        entries = [DefinitionSourceEntry(path=str(resolved), enabled=True)]
        for entry in plugin.def_manager.entries():
            _, entry_key = norm_resolved_path(entry.path)
            if entry_key != resolved_key:
                entries.append(entry)
        return entries

    user_entries: list[DefinitionSourceEntry] = []
    if not is_plugin_path:
        user_entries.append(DefinitionSourceEntry(path=str(resolved), enabled=True))
    if not replace_sources:
        existing_users, _had_plugin = split_user_and_plugin_entries(
            plugin.def_manager.entries(),
            plugin_sources=plugin_sources,
            plugin_dirs=plugin_dirs,
        )
        user_entries.extend(
            entry for entry in existing_users if norm_resolved_path(entry.path)[1] != resolved_key
        )

    eff_priority = 0 if is_plugin_path else (None if replace_sources else plugin_priority)
    entries = build_effective_definition_entries(
        user_entries,
        include_plugin_bundled=True,
        bundled_paths=collect_bundled_plugin_definition_paths(plugin.window),
        default_env_path=default_definition_pack_path(),
        plugin_sources=plugin_sources,
        plugin_dirs=plugin_dirs,
        plugin_priority=eff_priority,
    )
    if is_plugin_path and all(norm_resolved_path(e.path)[1] != resolved_key for e in entries):
        entries.insert(0, DefinitionSourceEntry(path=str(resolved), enabled=True))
    return entries


def load_definition_pack_into_plugin(
    plugin: _RomPluginCore,
    path: Path | str,
    *,
    persist: bool = True,
    replace_sources: bool = True,
) -> RomDefinitionPack:
    """Load one definition pack path into ``plugin`` while keeping plugin paths dynamic."""
    resolved = Path(path).expanduser().resolve()
    if not resolved.exists():
        raise FileNotFoundError(f"definition pack not found: {resolved}")
    plugin_sources = collect_plugin_rom_def_sources(plugin.window)
    plugin_dirs = collect_plugin_dirs(plugin.window)
    is_plugin_path = is_plugin_owned_definition_path(
        resolved, plugin_sources=plugin_sources, plugin_dirs=plugin_dirs
    )
    saved_priority = getattr(plugin.window.controller.settings, "definition_plugin_priority", None)
    new_entries = _build_load_pack_entries(
        plugin,
        resolved,
        is_plugin_path=is_plugin_path,
        persist=persist,
        replace_sources=replace_sources,
        plugin_sources=plugin_sources,
        plugin_dirs=plugin_dirs,
        plugin_priority=saved_priority,
    )

    eff_priority = 0 if is_plugin_path else (None if replace_sources else saved_priority)
    probe = DefinitionManager(
        new_entries,
        registry=plugin.def_manager.registry,
        checksum_registry=plugin.def_manager.checksum_registry,
        prefer_native_with_checksum=(eff_priority is None),
    )
    pack, statuses = probe.load_all()
    _, resolved_key = norm_resolved_path(resolved)
    target_st = next(
        (st for st in statuses if norm_resolved_path(st.entry.path)[1] == resolved_key),
        None,
    )
    if target_st is None or not target_st.loaded:
        err = target_st.error if target_st is not None else f"failed to load {resolved.name}"
        raise ValueError(err)

    plugin.def_manager = probe
    plugin.pack = pack if pack.roms else None
    if persist:
        plugin._ephemeral_replace_only = False  # noqa: SLF001
        plugin._include_plugin_bundled_defs = True  # noqa: SLF001
        persisted_users, _had_plugin = split_user_and_plugin_entries(
            plugin.def_manager.entries(),
            plugin_sources=plugin_sources,
            plugin_dirs=plugin_dirs,
        )
        plugin._using_autoloaded_defs = not bool(persisted_users)  # noqa: SLF001
        settings_sources = tuple(
            dashboard_settings.DefinitionSourceSetting(path=e.path, enabled=e.enabled)
            for e in persisted_users
        )
        primary_path = (
            str(resolved)
            if not is_plugin_path
            else next((e.path for e in persisted_users if e.enabled), "")
        )
        next_priority = (
            0
            if (is_plugin_path and persisted_users)
            else (None if (replace_sources or not persisted_users) else saved_priority)
        )
        plugin.window.controller.store_settings(
            last_defs_path=primary_path,
            definition_sources=settings_sources,
            definition_sources_configured=bool(persisted_users),
            definition_plugin_priority=next_priority,
        )
        plugin.window.controller.flush_settings()
    elif replace_sources:
        plugin._ephemeral_replace_only = True  # noqa: SLF001
        plugin._using_autoloaded_defs = False  # noqa: SLF001
    plugin._rebind_open_sessions()  # noqa: SLF001
    return pack


__all__ = [
    "apply_definition_sources",
    "build_effective_definition_entries",
    "collect_bundled_plugin_definition_paths",
    "collect_plugin_dirs",
    "collect_plugin_rom_def_sources",
    "compute_plugin_priority_from_entries",
    "is_plugin_owned_definition_path",
    "load_definition_pack_into_plugin",
    "load_effective_sources",
    "migrate_persisted_definition_sources",
    "norm_resolved_path",
    "refresh_plugin_definitions",
    "restore_and_migrate_definition_sources",
    "split_user_and_plugin_entries",
]
