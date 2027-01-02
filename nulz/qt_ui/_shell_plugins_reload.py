"""Plugin hot-reload helpers for transport fallback reset and plugin-scoped safety guards."""

from __future__ import annotations

import contextlib
from pathlib import Path
from typing import TYPE_CHECKING

from nulz.qt_ui.rom.plugin_def_ownership import (
    collect_plugin_rom_def_sources,
    norm_resolved_path,
)
from nulz.updater import check_plugin_install_safety

if TYPE_CHECKING:
    from nulz.qt_ui.shell import DashboardMainWindow


def _path_matches_source(candidate: Path, ref_path: Path, *, allow_dir: bool) -> bool:
    cand_res, cand_key = norm_resolved_path(candidate)
    ref_res, ref_key = norm_resolved_path(ref_path)
    if cand_res is None or ref_res is None or not cand_key or not ref_key:
        return False
    if cand_key == ref_key:
        return True
    if allow_dir and (ref_res.is_dir() or not ref_res.suffix):
        with contextlib.suppress(ValueError):
            return cand_res.is_relative_to(ref_res)
    return False


def _session_source_paths(session: object) -> tuple[Path, ...]:
    paths: list[Path] = []
    for candidate_def in (
        getattr(session, "definition", None),
        getattr(session, "base_definition", None),
    ):
        raw_src = getattr(candidate_def, "source_path", None)
        if isinstance(raw_src, (Path, str)) and str(raw_src).strip():
            paths.append(Path(raw_src))
    return tuple(paths)


def _sources_match_plugin(
    window: DashboardMainWindow,
    source_paths: tuple[Path, ...],
    pid: str,
    rec_source_path: str,
) -> bool:
    for ps in collect_plugin_rom_def_sources(window):
        if ps.plugin_id.strip().lower() != pid:
            continue
        for src in source_paths:
            if _path_matches_source(src, ps.path, allow_dir=True):
                return True
            if ps.plugin_root is not None and _path_matches_source(
                src, ps.plugin_root, allow_dir=True
            ):
                return True
    if rec_source_path:
        rec_path = Path(rec_source_path)
        return any(_path_matches_source(src, rec_path, allow_dir=True) for src in source_paths)
    return False


def _capabilities_match_plugin(session: object, owned: dict[str, tuple[str, ...]]) -> bool:
    owned_checksums = {str(x).strip().lower() for x in owned.get("checksum", ())}
    cs_provider = getattr(session, "checksum_provider", None)
    cs_pid = str(getattr(cs_provider, "provider_id", "") or "").strip().lower()
    if cs_pid and cs_pid in owned_checksums:
        return True
    owned_formats = {str(x).strip().lower() for x in owned.get("rom_format", ())}
    for candidate_def in (
        getattr(session, "definition", None),
        getattr(session, "base_definition", None),
    ):
        fmt_id = str(getattr(candidate_def, "format_id", "") or "").strip().lower()
        if fmt_id and fmt_id in owned_formats:
            return True
    resolution = getattr(session, "resolution", None)
    if resolution is not None:
        owned_resolvers = {str(x).strip().lower() for x in owned.get("rom_image_resolver", ())}
        res_id = str(getattr(resolution, "resolver_id", "") or "").strip().lower()
        if res_id and res_id in owned_resolvers:
            return True
        owned_overlays = {str(x).strip().lower() for x in owned.get("rom_overlay_provider", ())}
        ov_id = str(getattr(resolution, "overlay_provider_id", "") or "").strip().lower()
        if ov_id and ov_id in owned_overlays:
            return True
    return False


def _session_belongs_to_plugin(
    window: DashboardMainWindow,
    session: object,
    plugin_id: str,
) -> bool:
    pid = plugin_id.strip().lower()
    if not pid:
        return False
    rec = window.plugin_host.status(pid)
    rec_source_path = rec.source_path if rec is not None else ""
    if _sources_match_plugin(window, _session_source_paths(session), pid, rec_source_path):
        return True
    if rec is None:
        return False
    return _capabilities_match_plugin(session, rec.owned_capabilities)


def dirty_rom_blockers_for_plugin(window: DashboardMainWindow, plugin_id: str) -> list[str]:
    """Return safety blocker messages for dirty open ROM sessions backed by ``plugin_id``."""
    pid = str(plugin_id or "").strip().lower()
    if not pid:
        return []
    rom_plugin = getattr(window, "rom_plugin", None)
    session_manager = getattr(rom_plugin, "session_manager", None)
    dirty_fn = getattr(session_manager, "dirty_sessions", None)
    if not callable(dirty_fn):
        return []
    dirty_entries = tuple(dirty_fn())
    if not dirty_entries:
        return []

    affected_titles: list[str] = []
    for entry in dirty_entries:
        if _session_belongs_to_plugin(window, entry.session, pid):
            title_fn = getattr(entry, "stable_title", None)
            title = str(title_fn()) if callable(title_fn) else str(getattr(entry, "label", pid))
            affected_titles.append(title)
    if not affected_titles:
        return []
    joined = ", ".join(affected_titles)
    return [
        (
            f"unsaved ROM edits in {joined} (definitions provided by plugin {pid!r}); "
            "save or close ROM first"
        )
    ]


def evaluate_plugin_safety_blockers(
    window: DashboardMainWindow,
    *,
    plugin_id: str | None = None,
    action: str = "",
) -> list[str]:
    """Evaluate active session and plugin-scoped dirty-ROM safety blockers."""
    reasons = list(check_plugin_install_safety(window.install_safety_state()))
    if getattr(window.controller, "replay_loading", None) is not None:
        reasons.append("replay file is currently loading")
    norm_action = str(action or "").strip().lower()
    if (
        plugin_id is not None
        and plugin_id.strip()
        and norm_action in {"", "disable", "remove", "update"}
    ):
        reasons.extend(dirty_rom_blockers_for_plugin(window, plugin_id))
    return reasons


def _reset_stale_protocol_target(window: DashboardMainWindow) -> None:
    if getattr(window, "_connect_mode", "can") != "protocol":
        return
    target_id = str(getattr(window, "_connect_target_id", "") or "").strip().lower()
    if not target_id:
        return
    live_targets_fn = getattr(window.controller, "live_polling_targets", None)
    if not callable(live_targets_fn):
        return
    available_ids = {
        str(t.target_id).strip().lower() for t in live_targets_fn() if getattr(t, "target_id", "")
    }
    if target_id not in available_ids:
        window._connect_mode = "can"  # noqa: SLF001
        window._connect_target_id = ""  # noqa: SLF001


def _fallback_transport_provider_id(registry: object) -> str:
    providers_fn = getattr(registry, "providers", None)
    providers = tuple(providers_fn()) if callable(providers_fn) else ()
    if not providers:
        return ""
    get_fn = getattr(registry, "get", None)
    if callable(get_fn):
        with contextlib.suppress(KeyError):
            get_fn("python-can")
            return "python-can"
    return str(getattr(providers[0], "provider_id", "") or "").strip().lower()


def reset_stale_transport_on_plugin_reload(window: DashboardMainWindow) -> None:
    """Reset stale transport provider/interface or protocol target after live plugin reload."""
    registry = window.controller.transport_registry
    current_pid = (window._transport_provider or "").strip().lower()  # noqa: SLF001
    if not current_pid:
        _reset_stale_protocol_target(window)
        return
    transport_changed = False

    provider = None
    with contextlib.suppress(KeyError):
        provider = registry.get(current_pid)

    if provider is None:
        fallback_pid = _fallback_transport_provider_id(registry)
        if (
            window._transport_provider != fallback_pid  # noqa: SLF001
            or window._transport_interface  # noqa: SLF001
            or window._channel  # noqa: SLF001
            or window._transport_options  # noqa: SLF001
        ):
            transport_changed = True
        window._transport_provider = fallback_pid  # noqa: SLF001
        window._transport_interface = ""  # noqa: SLF001
        window._channel = ""  # noqa: SLF001
        window._transport_options = {}  # noqa: SLF001
    else:
        cur_iface = (window._transport_interface or "").strip().lower()  # noqa: SLF001
        supported = tuple(str(s).strip().lower() for s in provider.supported_interfaces() if s)
        removed_iface = bool(cur_iface and supported and cur_iface not in set(supported))
        if not cur_iface or removed_iface:
            window._transport_interface = ""  # noqa: SLF001
            if removed_iface:
                window._channel = ""  # noqa: SLF001
                window._transport_options = {}  # noqa: SLF001
            transport_changed = True

    _reset_stale_protocol_target(window)
    if transport_changed or not window._transport_interface:  # noqa: SLF001
        window._resolve_default_transport_interface()  # noqa: SLF001
        window._sync_controller_adapter_config()  # noqa: SLF001


__all__ = [
    "dirty_rom_blockers_for_plugin",
    "evaluate_plugin_safety_blockers",
    "reset_stale_transport_on_plugin_reload",
]
