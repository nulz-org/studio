"""Pure helper functions for background app + plugin update coordination."""

from __future__ import annotations

import contextlib
import dataclasses
import inspect
from typing import TYPE_CHECKING

from PySide6.QtWidgets import QApplication

from nulz import PRODUCT_NAME
from nulz import logfile as dashboard_log
from nulz.plugins.catalog import (
    CatalogEntry,
    PluginCatalogCancelledError,
    PluginUpdateInfo,
    check_plugin_updates,
    has_installed_external_plugins,
    is_plugin_release_skipped,
)
from nulz.qt_ui.dialogs import SettingsDialog
from nulz.updater import InstallSafetyState

if TYPE_CHECKING:
    import threading
    from collections.abc import Callable, Mapping, Sequence
    from pathlib import Path

    from nulz.plugins.catalog import ReleaseETagCache
    from nulz.qt_ui.shell import DashboardMainWindow

LOG = dashboard_log.logger()


def build_install_safety_state(window: DashboardMainWindow) -> InstallSafetyState:
    """Return active session/dialog safety flags for update and plugin-reload gating."""
    pending = tuple(getattr(window.controller, "_pending_resources", ()))
    pending_recording_io = any(
        getattr(origin, "resource", "") in {"mlg", "trc", "excerpt"} for origin in pending
    )
    bus_rec = getattr(window.controller, "bus_recording", None)
    bus_writer_active = bool(bus_rec.is_active()) if bus_rec is not None else False
    recording = (
        (window.controller.recorder is not None) or bus_writer_active or pending_recording_io
    )
    flashing = bool(window._flashing_active)  # noqa: SLF001
    service_action_active = bool(getattr(window, "_service_action_active", False))
    other_bus_exclusive = bool(
        getattr(window.controller, "bus_exclusive_active", False)
        and not flashing
        and not service_action_active
    )
    rom_plugin = getattr(window, "rom_plugin", None)
    lt_mgr = getattr(rom_plugin, "live_tuning", None) if rom_plugin is not None else None
    rom_builder_active = bool(
        getattr(window, "_active_rom_builder_dialog", None) is not None
        or getattr(window, "_rom_builder_worker_active", False)
        or getattr(window, "_rom_builder_active_workers", ())
    )
    return InstallSafetyState(
        recording=recording,
        flashing=flashing,
        live_connected=_has_active_live_bus(window) or other_bus_exclusive,
        live_tuning_armed=bool(getattr(lt_mgr, "armed", False)),
        service_action_active=service_action_active,
        plugin_settings_dialog_open=_has_open_plugin_settings_dialog(window),
        rom_builder_active=rom_builder_active,
    )


def _call_catalog_loader(
    loader: Callable[..., object],
    *,
    include_prereleases: bool,
) -> tuple[CatalogEntry, ...]:
    accepts_pre = False
    try:
        sig = inspect.signature(loader)
        accepts_pre = "include_prereleases" in sig.parameters or any(
            p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()
        )
    except (TypeError, ValueError):
        accepts_pre = False
    raw = loader(include_prereleases=include_prereleases) if accepts_pre else loader()
    if isinstance(raw, (list, tuple)):
        return tuple(e for e in raw if isinstance(e, CatalogEntry))
    return ()


def _call_catalog_refresher(
    refresher: Callable[..., object],
    *,
    include_prereleases: bool,
    cancel_event: threading.Event,
    etag_cache: ReleaseETagCache | None,
) -> tuple[CatalogEntry, ...]:
    accepts_pre = False
    try:
        sig = inspect.signature(refresher)
        accepts_pre = "include_prereleases" in sig.parameters or any(
            p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()
        )
    except (TypeError, ValueError):
        accepts_pre = False
    if accepts_pre:
        raw = refresher(
            include_prereleases=include_prereleases,
            cancel_event=cancel_event,
            etag_cache=etag_cache,
        )
    else:
        raw = refresher(cancel_event=cancel_event, etag_cache=etag_cache)
    if isinstance(raw, (list, tuple)):
        return tuple(e for e in raw if isinstance(e, CatalogEntry))
    return ()


def _run_background_plugin_check(  # noqa: PLR0913
    *,
    plugins_dir: Path,
    catalog_svc: object,
    host_api: str,
    include_pre: bool,
    cancel_ev: threading.Event,
    etag_cache: ReleaseETagCache | None,
    skipped_plugins: dict[str, str],
) -> list[PluginUpdateInfo] | None:
    if cancel_ev.is_set():
        return None
    try:
        if not has_installed_external_plugins(plugins_dir):
            return []
        refresher = getattr(catalog_svc, "refresh_remote_entries", None)
        if callable(refresher):
            entries = _call_catalog_refresher(
                refresher,
                include_prereleases=include_pre,
                cancel_event=cancel_ev,
                etag_cache=etag_cache,
            )
        else:
            loader = getattr(catalog_svc, "load_entries", None)
            entries = (
                _call_catalog_loader(loader, include_prereleases=include_pre)
                if callable(loader)
                else ()
            )
        return check_plugin_updates(
            plugins_dir,
            entries,
            urlopen_fn=getattr(catalog_svc, "urlopen_fn", None),
            include_prereleases=include_pre,
            host_api_version=host_api,
            cancel_event=cancel_ev,
            etag_cache=etag_cache,
            skipped_releases=skipped_plugins,
        )
    except PluginCatalogCancelledError as exc:
        detail = " ".join(str(exc).splitlines()).strip()
        if detail:
            LOG.debug("background plugin update check cancelled: %s", detail)
        else:
            LOG.debug("background plugin update check cancelled")
        return None
    except Exception:
        LOG.debug("background plugin update check failed", exc_info=True)
        return None


def _has_active_live_bus(win: DashboardMainWindow) -> bool:
    pending = tuple(getattr(win.controller, "_pending_resources", ()))
    pending_live_io = any(
        getattr(origin, "resource", "") in {"protocol", "external"} for origin in pending
    )
    worker_name = getattr(getattr(win.controller, "worker", None), "name", "")
    live_can = bool(
        win.controller.source_is_active()
        and win.controller.player is None
        and win.controller.replay_loading is None
        and worker_name != "replay-loader"
        and not win.controller.demo_source
    )
    retiring_live = bool(getattr(win.controller, "active_retiring_live_workers", tuple)())
    live_protocols = bool(win.controller.active_protocol_sessions()) or bool(
        getattr(win.controller, "has_primary_protocol_session", lambda: False)()
    )
    live_sensors = bool(win.controller.active_external_sensors())
    return live_can or retiring_live or live_protocols or live_sensors or pending_live_io


def _has_open_plugin_settings_dialog(win: DashboardMainWindow) -> bool:
    settings_dlg = getattr(win, "_active_settings_dialog", None)
    if settings_dlg is not None:
        with contextlib.suppress(RuntimeError):
            if settings_dlg.isVisible() and bool(
                getattr(settings_dlg, "plugin_section_widgets", None)
            ):
                return True
    app = QApplication.instance()
    if isinstance(app, QApplication):
        for widget in app.topLevelWidgets():
            if not isinstance(widget, SettingsDialog):
                continue
            with contextlib.suppress(RuntimeError):
                if widget.isVisible() and bool(getattr(widget, "plugin_section_widgets", None)):
                    return True
    return False


def _format_unified_update_notice(
    app_ver: str,
    plugin_updates: Sequence[PluginUpdateInfo],
) -> tuple[str, str, str]:
    """Return ``(toast_text, desktop_title, desktop_body)`` for available updates."""
    plugin_count = len(plugin_updates)
    if app_ver and plugin_count > 0:
        noun = "plugin update" if plugin_count == 1 else "plugin updates"
        toast = f"Update v{app_ver} and {plugin_count} {noun} available"
        title = f"{PRODUCT_NAME} v{app_ver} + {plugin_count} {noun} available"
        body = "Click to view changelogs and install updates."
        return toast, title, body
    if app_ver:
        return (
            f"Update v{app_ver} available",
            f"{PRODUCT_NAME} v{app_ver} available",
            "Click to view and install the update.",
        )
    if plugin_count == 1:
        upd = plugin_updates[0]
        label = upd.display_name or upd.plugin_id
        tag_suffix = (
            f" ({upd.release.tag_name})"
            if (
                upd.installed_version == upd.latest_version
                and upd.release is not None
                and upd.release.tag_name
            )
            else ""
        )
        toast = f"Plugin update available: {label} v{upd.latest_version}{tag_suffix}"
        return (
            toast,
            f"Plugin update available: {label}",
            f"v{upd.latest_version}{tag_suffix} is ready in Software Updates.",
        )
    toast = f"{plugin_count} plugin updates available"
    return (
        toast,
        f"{plugin_count} plugin updates available",
        "Click to view changelogs and update installed plugins.",
    )


def _reconcile_plugin_info_skipped(
    info: PluginUpdateInfo,
    skipped_map: Mapping[str, str],
) -> PluginUpdateInfo:
    if info.status != "update_available" or info.release is None:
        return info
    now_skipped = is_plugin_release_skipped(
        info.plugin_id,
        info.release.version,
        info.release.tag_name,
        skipped_map,
        sha256=info.effective_remote_sha256,
    )
    if now_skipped == info.skipped:
        return info
    return dataclasses.replace(info, skipped=now_skipped)


__all__ = [
    "_call_catalog_loader",
    "_call_catalog_refresher",
    "_format_unified_update_notice",
    "_has_active_live_bus",
    "_has_open_plugin_settings_dialog",
    "_reconcile_plugin_info_skipped",
    "_run_background_plugin_check",
]
