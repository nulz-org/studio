"""First-run plugin discovery, adapter target formatting, and session/ROM UX helpers."""

from __future__ import annotations

from typing import TYPE_CHECKING

from PySide6.QtWidgets import QMessageBox

if TYPE_CHECKING:
    from nulz.plugins.catalog import CatalogEntry
    from nulz.qt_ui.shell import DashboardMainWindow
    from nulz.rom.engine import RomSession

PLUGIN_CATALOG_ONBOARDING_TOAST_KEY = "plugin_catalog_onboarding"
CONNECTION_SETUP_TOAST_KEY = "connection_setup"

_PROVIDER_SHORT_LABELS: dict[str, str] = {
    "python-can": "python-can",
    "j2534": "J2534",
    "sm2": "SM2",
    "gs_usb": "gs_usb",
    "serial-kline": "K-Line",
}


def is_builtin_plugin_record(rec: object) -> bool:
    """Return True when ``rec`` represents a built-in plugin rather than an external install."""
    manifest = getattr(rec, "manifest", None)
    if manifest is not None and bool(getattr(manifest, "builtin", False)):
        return True
    return str(getattr(rec, "source", "") or "").strip().lower() == "builtin"


def has_external_plugins_installed(window: object) -> bool:
    """Return True when at least one non-builtin plugin is discovered by ``plugin_host``."""
    host = getattr(window, "plugin_host", None)
    statuses_fn = getattr(host, "statuses", None)
    if not callable(statuses_fn):
        return False
    return any(not is_builtin_plugin_record(rec) for rec in statuses_fn())


def available_official_catalog_plugins(
    window: object,
    *,
    capabilities: tuple[str, ...] = (),
) -> tuple[CatalogEntry, ...]:
    """Return uninstalled official catalog entries, optionally filtered by capabilities."""
    loader = getattr(window, "_load_catalog_entries_local_safe", None)
    if not callable(loader):
        return ()
    entries = loader()
    if not entries:
        return ()
    host = getattr(window, "plugin_host", None)
    statuses_fn = getattr(host, "statuses", None)
    installed_ids = {
        str(rec.plugin_id).strip().lower()
        for rec in (statuses_fn() if callable(statuses_fn) else ())
        if getattr(rec, "plugin_id", "")
    }
    wanted = {c.strip().lower() for c in capabilities if c.strip()}
    out: list[CatalogEntry] = []
    for entry in entries:
        pid = str(getattr(entry, "plugin_id", "") or "").strip().lower()
        if not pid or pid in installed_ids:
            continue
        if wanted:
            entry_caps = {str(c).strip().lower() for c in getattr(entry, "capabilities", ())}
            if not (entry_caps & wanted):
                continue
        out.append(entry)
    return tuple(out)


def _persist_catalog_hint_dismissed(window: DashboardMainWindow) -> None:
    if bool(getattr(window.controller.settings, "plugin_catalog_hint_dismissed", False)):
        return
    window.controller.store_settings(plugin_catalog_hint_dismissed=True)
    window.controller.flush_settings()


def maybe_show_first_run_plugin_hint(
    window: DashboardMainWindow,
    *,
    qpa_platform: str | None = None,
) -> bool:
    """Surface official catalog plugins once on fresh desktop launch without external plugins."""
    eff_qpa = (
        window._effective_qpa_platform(qpa_platform)  # noqa: SLF001
        if hasattr(window, "_effective_qpa_platform")
        else qpa_platform
    )
    blocked = (
        getattr(window, "closed", False)
        or bool(getattr(window.plan, "smoke_test", False))
        or getattr(window.plan, "replay", None) is not None
        or bool(getattr(window.controller.settings, "plugin_catalog_hint_dismissed", False))
        or eff_qpa in {"offscreen", "minimal"}
        or has_external_plugins_installed(window)
    )
    if blocked:
        return False
    available = available_official_catalog_plugins(window)
    if not available:
        return False

    if len(available) == 1:
        msg = (
            "An official platform plugin is available in the Plugin Catalog "
            "for native ROM definitions, checksums, and flashing."
        )
    else:
        msg = (
            f"{len(available)} official platform plugins are available in the Plugin Catalog "
            "for native ROM definitions, checksums, and flashing."
        )

    def _open_catalog() -> None:
        _persist_catalog_hint_dismissed(window)
        window.open_plugins_dialog(initial_tab="catalog")

    window.toasts.push(
        msg,
        persistent=True,
        toast_key=PLUGIN_CATALOG_ONBOARDING_TOAST_KEY,
        action_label="Browse Plugins...",
        on_action=_open_catalog,
        on_dismiss=lambda: _persist_catalog_hint_dismissed(window),
    )
    return True


def format_adapter_target_short(
    provider_id: str,
    interface: str,
    channel_display: str,
    *,
    demo: bool = False,
    demo_name: str = "",
) -> tuple[str, bool]:
    """Return ``(compact_label, is_configured)`` describing the target adapter near Connect."""
    if demo:
        short_demo = demo_name.strip() or "Demo"
        return (f"Demo: {short_demo}" if short_demo.lower() != "demo" else "Demo"), True
    pid = provider_id.strip().lower()
    if not pid:
        return "No adapter", False
    iface = interface.strip().lower()
    ch = channel_display.strip()
    label = (iface or "python-can") if pid == "python-can" else _PROVIDER_SHORT_LABELS.get(pid, pid)
    if ch:
        return f"{label} \u00b7 {ch}", True
    if pid in {"python-can", "j2534", "serial-kline"}:
        return f"{label} \u00b7 not set", False
    return label, True


def format_adapter_footer_summary(  # noqa: PLR0913
    provider_id: str,
    interface: str,
    channel_display: str,
    *,
    bitrate: int = 0,
    demo: bool = False,
    demo_name: str = "",
    is_kline: bool = False,
) -> str:
    """Format the disconnected status-bar adapter summary next to ``Disconnected``."""
    short, configured = format_adapter_target_short(
        provider_id,
        interface,
        channel_display,
        demo=demo,
        demo_name=demo_name,
    )
    if demo or not configured or is_kline or bitrate <= 0:
        return short
    rate_k = f"{bitrate // 1000}k" if bitrate >= 1000 else f"{bitrate}bd"
    return f"{short} \u00b7 {rate_k}"


def format_connect_tooltip(  # noqa: PLR0913
    *,
    connected: bool,
    demo: bool,
    connect_mode: str,
    target_name: str,
    adapter_short: str,
    adapter_configured: bool,
) -> str:
    """Build the Connect button tooltip showing both telemetry mode and active adapter."""
    if connected:
        return "Disconnect (F5)"
    if demo:
        return "Connect: Demo (F5)"
    if not adapter_configured:
        return "Connect: No adapter configured \u2013 click to select adapter (F5)"
    if connect_mode == "protocol":
        mode_lbl = target_name.strip() or "ECU Polling"
    else:
        mode_lbl = "CAN Bus Stream"
    return f"Connect: {mode_lbl} ({adapter_short}) (F5)"


def is_adapter_unconfigured(provider_id: str, channel: str) -> bool:
    """Return True when live connect has no configured provider or required channel/DLL."""
    pid = provider_id.strip().lower()
    if not pid:
        return True
    return pid in {"python-can", "j2534", "serial-kline"} and not channel.strip()


def handle_unconfigured_connect(
    window: DashboardMainWindow,
    *,
    open_settings: bool = True,
) -> bool:
    """Guide the user to Connection Settings instead of failing blindly against hardware."""
    pid = str(getattr(window, "_transport_provider", "") or "").strip().lower()
    ch = str(getattr(window, "_channel", "") or "").strip()
    if not is_adapter_unconfigured(pid, ch):
        return False
    if not pid:
        msg = "No vehicle adapter configured \u2013 select an adapter in Connection Settings."
    else:
        label = _PROVIDER_SHORT_LABELS.get(pid, pid)
        msg = (
            f"{label} adapter channel/DLL is not selected \u2013 choose one in Connection Settings."
        )

    def _open_conn_settings() -> None:
        window.open_settings_dialog(section="connection")

    if open_settings:
        window.toasts.push(msg, duration_ms=5000, toast_key=CONNECTION_SETUP_TOAST_KEY)
        window.open_settings_dialog(section="connection")
    else:
        window.toasts.push(
            msg,
            persistent=True,
            toast_key=CONNECTION_SETUP_TOAST_KEY,
            action_label="Settings...",
            on_action=_open_conn_settings,
        )
    return True


def has_dirty_rom_session(window: DashboardMainWindow) -> bool:
    """Return True when the active ROM Editor session has unsaved edits."""
    rp = getattr(window, "rom_plugin", None)
    sess = getattr(rp, "session", None) if rp is not None else None
    return bool(sess is not None and getattr(sess, "is_dirty", False))


def push_session_saved_toast(window: DashboardMainWindow, session_name: str) -> None:
    """Push the saved-session toast, clarifying when active ROM edits remain unsaved."""
    if has_dirty_rom_session(window):
        rp = window.rom_plugin

        def _save_active_rom() -> None:
            if rp is not None:
                rp.save_rom(interactive=True)

        window.toasts.push(
            f"Saved workspace session \u00b7 {session_name} (active ROM .bin edits remain unsaved)",
            duration_ms=6500,
            action_label="Save ROM",
            on_action=_save_active_rom if rp is not None else None,
        )
        return
    window.toasts.push(f"Saved session \u00b7 {session_name}")


def _prompt_open_rom_error_choice(
    window: DashboardMainWindow,
    *,
    error_detail: str,
) -> str:
    box = QMessageBox(window)
    box.setIcon(QMessageBox.Icon.Warning)
    box.setWindowTitle("Open ROM Error")
    box.setText(error_detail)
    box.setInformativeText(
        "Official platform plugins are available in the Plugin Catalog with native "
        "ROM definitions, checksum verification, and flashing support.\n\n"
        "Install a plugin from the Catalog, or open Definition Manager to load another pack."
    )
    catalog_btn = box.addButton("Browse Official Plugins...", QMessageBox.ButtonRole.AcceptRole)
    defs_btn = box.addButton("Definition Manager...", QMessageBox.ButtonRole.ActionRole)
    box.addButton(QMessageBox.StandardButton.Close)
    box.setDefaultButton(catalog_btn)
    box.exec()
    clicked = box.clickedButton()
    if clicked is catalog_btn:
        return "catalog"
    return "defs" if clicked is defs_btn else "dismissed"


def prompt_missing_rom_definitions_choice(
    window: DashboardMainWindow,
    *,
    error_detail: str = "",
) -> str:
    """Offer official Plugin Catalog before forcing local RomRaider XML selection.

    Returns ``"catalog"``, ``"local"``, ``"defs"``, ``"dismissed"``, ``"none"``, or ``"cancel"``.
    """
    available = available_official_catalog_plugins(
        window, capabilities=("rom_definition_source", "rom_image_resolver")
    )
    if not available:
        return "local" if not error_detail else "none"
    if error_detail:
        return _prompt_open_rom_error_choice(window, error_detail=error_detail)

    box = QMessageBox(window)
    box.setIcon(QMessageBox.Icon.Information)
    box.setWindowTitle("ROM Definitions Required")
    box.setText("No ROM definitions are loaded yet.")
    box.setInformativeText(
        "Official platform plugins are available in the Plugin Catalog with native "
        "ROM definitions, checksums, and flashing support.\n\n"
        "Install an official plugin from the Catalog, or load a local definition file "
        "(.xml, .json, .zip)."
    )
    catalog_btn = box.addButton("Browse Official Plugins...", QMessageBox.ButtonRole.AcceptRole)
    local_btn = box.addButton("Load Local Definition File...", QMessageBox.ButtonRole.ActionRole)
    box.addButton(QMessageBox.StandardButton.Cancel)
    box.setDefaultButton(catalog_btn)
    box.exec()
    clicked = box.clickedButton()
    if clicked is catalog_btn:
        return "catalog"
    return "local" if clicked is local_btn else "cancel"


def compare_rom_title_name(sess: RomSession) -> str:
    """Format the Compare ROM basename/xmlid used in the main window title bar."""
    if sess.compare_path is not None:
        return sess.compare_path.name
    cmp_sess = sess.compare_session
    if cmp_sess is not None:
        return (
            cmp_sess.source_path.name
            if cmp_sess.source_path is not None
            else cmp_sess.definition.rom_id.xmlid
        )
    return (sess.compare_label or "").strip()


def format_missing_defs_pack_summary(window: DashboardMainWindow) -> str:
    """Return the ROM Tree empty-definitions summary hinting at official plugins when available."""
    avail = available_official_catalog_plugins(
        window, capabilities=("rom_definition_source", "rom_image_resolver")
    )
    if avail:
        return (
            "No definitions loaded \u00b7 install an official plugin in "
            "Tools -> Plugins -> Catalog or load a local pack"
        )
    return "No definitions loaded"


def confirm_manual_override_save(
    window: DashboardMainWindow,
    target: RomSession,
    *,
    action_verb: str = "Save",
) -> bool:
    """Confirm saving/exporting a ROM without a registered checksum module (manual override)."""
    cs_box = QMessageBox(window)
    cs_box.setIcon(QMessageBox.Icon.Warning)
    cs_box.setWindowTitle("Checksum Recalculation Unavailable (Manual Override)")
    cs_box.setText(
        f"ROM definition {target.definition.rom_id.xmlid} has no registered checksum module."
    )
    if target.definition.format_id == "romraider-xml":
        cs_info = (
            "Saving this .bin is safe for offline editing and backup; existing checksum "
            "bytes will be kept unchanged.\n\n"
            "This ROM uses a RomRaider XML definition without native checksum support. "
            "To enable automatic checksum verification and ECU flashing, install the "
            "official platform plugin (Tools -> Plugins -> Catalog) or use a native "
            "definition pack in ROM -> Definition Manager."
        )
    else:
        cs_info = (
            "Saving this .bin is safe for offline editing and backup; existing checksum "
            "bytes will be kept unchanged.\n\n"
            "ECU flashing remains blocked until checksums are verified by a registered "
            "platform plugin or recalculated with a compatible external flasher."
        )
    cs_box.setInformativeText(cs_info)
    proceed_btn = cs_box.addButton(
        f"{action_verb} Without Checksum Recalculation",
        QMessageBox.ButtonRole.AcceptRole,
    )
    cs_box.addButton(QMessageBox.StandardButton.Cancel)
    cs_box.exec()
    return cs_box.clickedButton() is proceed_btn


__all__ = [
    "CONNECTION_SETUP_TOAST_KEY",
    "PLUGIN_CATALOG_ONBOARDING_TOAST_KEY",
    "available_official_catalog_plugins",
    "compare_rom_title_name",
    "confirm_manual_override_save",
    "format_adapter_footer_summary",
    "format_adapter_target_short",
    "format_connect_tooltip",
    "format_missing_defs_pack_summary",
    "handle_unconfigured_connect",
    "has_dirty_rom_session",
    "has_external_plugins_installed",
    "is_adapter_unconfigured",
    "is_builtin_plugin_record",
    "maybe_show_first_run_plugin_hint",
    "prompt_missing_rom_definitions_choice",
    "push_session_saved_toast",
]
