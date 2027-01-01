"""Workbench orchestration for Custom ROM Builder entry points and safety guards."""

from __future__ import annotations

import contextlib
import itertools
from pathlib import Path
from typing import TYPE_CHECKING

from PySide6.QtWidgets import QMessageBox

from nulz.qt_ui._shell_modeless import is_update_mutation_active
from nulz.qt_ui.rom_builder._dialog_helpers import atomic_write_bytes

_WORKER_TOKEN_SEQ = itertools.count(1)

if TYPE_CHECKING:
    from PySide6.QtWidgets import QWidget

    from nulz.qt_ui.rom_builder.dialog import RomBuilderDialogOutcome
    from nulz.qt_ui.shell import DashboardMainWindow


def has_rom_builders(window: DashboardMainWindow) -> bool:
    """Return True when at least one SDK 1.6 ``RomBuilderProvider`` is registered."""
    host = getattr(window, "plugin_host", None)
    reg = getattr(host, "rom_builders", None) if host is not None else None
    providers_fn = getattr(reg, "providers", None)
    return bool(providers_fn()) if callable(providers_fn) else False


def guard_live_tuning_for_rom_builder(
    window: DashboardMainWindow,
    *,
    parent: QWidget | None = None,
) -> bool:
    """Ensure Live Edit is disarmed before entering Custom ROM Builder.

    Invokes ``rom_plugin.prompt_disable_live_tuning()`` whenever Live Edit is armed
    and gates entry strictly on ``not mgr.armed``.
    """
    rom_plugin = getattr(window, "rom_plugin", None)
    if rom_plugin is None:
        return True
    mgr = getattr(rom_plugin, "live_tuning", None)
    if mgr is None or not bool(getattr(mgr, "armed", False)):
        return True
    prompt_fn = getattr(rom_plugin, "prompt_disable_live_tuning", None)
    if callable(prompt_fn):
        if parent is not None:
            prompt_fn(parent=parent)
        else:
            prompt_fn()
    mgr_after = getattr(rom_plugin, "live_tuning", None)
    return not (mgr_after is not None and bool(getattr(mgr_after, "armed", False)))


def resolve_clean_editor_source_for_builder(
    window: DashboardMainWindow,
) -> tuple[Path | None, str]:
    """Return active ROM session's clean on-disk ``.bin`` path, or a dirty-session notice.

    Never reads unsaved ``session.working`` edits.
    """
    rom_plugin = getattr(window, "rom_plugin", None)
    session = getattr(rom_plugin, "session", None) if rom_plugin is not None else None
    if session is None:
        return None, ""
    src = getattr(session, "source_path", None)
    never_saved = bool(getattr(session, "never_saved", False))
    is_dirty = bool(getattr(session, "is_dirty", False))
    if isinstance(src, Path) and not never_saved and not is_dirty and src.is_file():
        return src.resolve(), ""
    if is_dirty or never_saved or src is None:
        notice = (
            "Active ROM Editor session has unsaved changes; Custom ROM Builder always "
            "starts from a clean on-disk .bin image (unsaved editor edits are not included)."
        )
        return (None, notice)
    return None, ""


def set_rom_builder_worker_active(
    window: DashboardMainWindow,
    *,
    worker_token: int,
    active: bool,
) -> None:
    """Track per-dialog active/deferred builder workers on ``window``."""
    workers = getattr(window, "_rom_builder_active_workers", None)
    if not isinstance(workers, set):
        workers = set()
        window._rom_builder_active_workers = workers  # noqa: SLF001
    if active:
        workers.add(worker_token)
    else:
        workers.discard(worker_token)
    window._rom_builder_worker_active = bool(workers)  # noqa: SLF001


def open_built_rom_in_editor_safe(
    window: DashboardMainWindow,
    rom_bytes: bytes,
    *,
    suggested_save_path: Path | None = None,
) -> bool:
    """Open built ROM bytes in ROM Editor; on error offer to save ``rom_bytes`` to disk."""
    rp = getattr(window, "rom_plugin", None)
    if rp is None:
        return False
    try:
        rp.open_rom_bytes(
            rom_bytes,
            suggested_save_path=suggested_save_path,
            never_saved=True,
            reveal_dock=True,
            interactive=True,
        )
    except Exception as exc:  # noqa: BLE001
        ans = QMessageBox.warning(
            window,
            "Open Built ROM Failed",
            f"Built ROM could not be opened in ROM Editor:\n{exc}\n\n"
            "Save the built .bin image to disk so it is not lost?",
            QMessageBox.StandardButton.Save | QMessageBox.StandardButton.Discard,
            QMessageBox.StandardButton.Save,
        )
        if ans == QMessageBox.StandardButton.Save:
            initial = (
                str(suggested_save_path)
                if suggested_save_path is not None
                else (window.dialog_dir("rom") or "custom_rom.bin")
            )
            chosen, _ = window.services.dialogs.save_file(
                window,
                "Save Built ROM Image (.bin)",
                initial,
                "ROM Images (*.bin);;All files (*)",
            )
            if chosen:
                try:
                    saved = atomic_write_bytes(Path(chosen), rom_bytes)
                except OSError as save_exc:
                    QMessageBox.critical(
                        window,
                        "Save Built ROM Failed",
                        f"Failed to save built ROM image:\n{save_exc}",
                    )
                else:
                    window.remember_dialog_dir("rom", saved)
                    window.toasts.push(f"Saved custom ROM: {saved.name}")
        return False
    return True


def run_rom_builder_dialog(  # noqa: PLR0913
    window: DashboardMainWindow,
    *,
    initial_source_path: Path | None = None,
    initial_source_bytes: bytes | None = None,
    initial_source_label: str = "",
    dirty_source_notice: str = "",
    readback_dir: Path | None = None,
    launched_from_flasher: bool = False,
    allow_use_in_flasher: bool | None = None,
    parent: QWidget | None = None,
) -> RomBuilderDialogOutcome | None:
    """Launch modal ``RomBuilderDialog`` with singleton, Live Edit, and update guards."""
    existing = getattr(window, "_active_rom_builder_dialog", None)
    if existing is not None:
        try:
            existing.raise_()
            existing.activateWindow()
        except RuntimeError:
            window._active_rom_builder_dialog = None  # noqa: SLF001
        else:
            return None
    if not has_rom_builders(window):
        return None
    if is_update_mutation_active(window):
        window.toasts.push("Cannot open Custom ROM Builder while an update is being applied.")
        return None
    if not guard_live_tuning_for_rom_builder(window, parent=parent):
        return None

    from nulz.qt_ui.rom_builder.dialog import RomBuilderDialog  # noqa: PLC0415

    eff_allow_flash = (
        bool(launched_from_flasher or window.plugin_host.flash_providers.providers())
        if allow_use_in_flasher is None
        else bool(allow_use_in_flasher)
    )
    worker_token = next(_WORKER_TOKEN_SEQ)

    def _on_worker_active(active: bool) -> None:  # noqa: FBT001
        set_rom_builder_worker_active(window, worker_token=worker_token, active=active)

    dlg = RomBuilderDialog(
        window.plugin_host.rom_builders,
        rom_image_resolver=window._resolve_flash_rom_image,  # noqa: SLF001
        initial_source_path=initial_source_path,
        initial_source_bytes=initial_source_bytes,
        initial_source_label=initial_source_label,
        dirty_source_notice=dirty_source_notice,
        readback_dir=readback_dir,
        launched_from_flasher=launched_from_flasher,
        allow_use_in_flasher=eff_allow_flash,
        on_build_active_changed=_on_worker_active,
        get_dir=window.dialog_dir,
        remember_dir=window.remember_dialog_dir,
        dialogs=window.services.dialogs,
        theme=window._theme,  # noqa: SLF001
        parent=parent if parent is not None else window,
    )
    window._active_rom_builder_dialog = dlg  # noqa: SLF001
    try:
        dlg.exec()
        return dlg.outcome
    finally:
        window._active_rom_builder_dialog = None  # noqa: SLF001
        dlg.cleanup_signals()
        if not dlg.has_deferred_worker_cleanup:
            set_rom_builder_worker_active(window, worker_token=worker_token, active=False)
        dlg.deleteLater()


def open_rom_builder_from_menu(window: DashboardMainWindow) -> RomBuilderDialogOutcome | None:
    """Entry point 1: ``&ROM -> Custom ROM Builder...``."""
    clean_path, dirty_notice = resolve_clean_editor_source_for_builder(window)
    outcome = run_rom_builder_dialog(
        window,
        initial_source_path=clean_path,
        dirty_source_notice=dirty_notice,
        launched_from_flasher=False,
        parent=window,
    )
    if outcome is None or outcome.action == "cancelled" or outcome.result is None:
        return outcome

    if outcome.action == "saved" and outcome.saved_path is not None:
        window.toasts.push(f"Saved custom ROM: {outcome.saved_path.name}")
        return outcome

    if outcome.action == "open_in_editor":
        open_built_rom_in_editor_safe(
            window,
            outcome.result.rom_bytes,
            suggested_save_path=outcome.suggested_save_path,
        )
        return outcome

    if outcome.action == "use_in_flasher" and outcome.saved_path is not None:
        window.open_flash_dialog(
            override_target_bytes=outcome.result.rom_bytes,
            override_target_path=outcome.saved_path,
            override_target_resolution=outcome.result.resolution,
            override_target_write_constraints=outcome.result.write_constraints,
            override_target_label=str(outcome.saved_path),
        )
    return outcome


def sync_rom_builder_ui_on_plugins_reloaded(window: DashboardMainWindow) -> None:
    """Sync Custom ROM Builder entry-point visibility across open dialogs on plugin reload."""
    flash_dlg = getattr(window, "_active_flash_dialog", None)
    if flash_dlg is not None:
        refresh_fn = getattr(flash_dlg, "refresh_rom_builder_availability", None)
        if callable(refresh_fn):
            with contextlib.suppress(RuntimeError):
                refresh_fn()
