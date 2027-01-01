"""ECU flasher dialog launch, live bus teardown, and flashing state gating."""

from __future__ import annotations

import contextlib
import time
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING

from nulz import analytics as dashboard_analytics
from nulz import logfile as dashboard_log
from nulz.qt_ui._shell_modeless import is_update_mutation_active
from nulz.qt_ui._shell_rom_builder import (
    has_rom_builders,
    open_built_rom_in_editor_safe,
    open_rom_builder_from_menu,
    run_rom_builder_dialog,
)
from nulz.rom.overlays import materialize_rom_overlay, resolve_rom_image

if TYPE_CHECKING:
    from pathlib import Path

    from nulz_studio_sdk.flashing import FlashWriteConstraints
    from nulz_studio_sdk.rom_overlays import RomImageResolution

    from nulz.qt_ui.dialogs.flash_dialog import FlashDialog
    from nulz.qt_ui.rom_builder.dialog import RomBuilderDialogOutcome
    from nulz.qt_ui.shell import DashboardMainWindow
    from nulz.rom.engine import RomSession
    from nulz.rom.models import RomDefinition

LOG = dashboard_log.logger()


@dataclass(frozen=True)
class _ActiveRomFlashContext:
    active_bytes: bytes | None = None
    active_original_bytes: bytes | None = None
    active_def: RomDefinition | None = None
    active_resolution: RomImageResolution | None = None
    active_session: RomSession | None = None
    active_label: str = ""
    active_dirty: bool = False
    active_mirror_mismatches: int = 0


class _ShellFlashMixin:
    """ECU flashing lock state, live CAN bus teardown, and FlashDialog launcher."""

    def _revoke_bridge_can_tx_grants(self: DashboardMainWindow, context: str) -> None:
        if self.agent_plugin is None:
            return
        bridge = getattr(self.agent_plugin, "bridge", None)
        if bridge is not None:
            try:
                bridge.can_tx_gate().revoke_session_grants()
            except Exception:
                LOG.debug("failed to revoke CAN TX grants on %s", context, exc_info=True)

    def _set_flashing_active(self: DashboardMainWindow, active: bool) -> None:  # noqa: FBT001
        new_val = bool(active)
        if self._flashing_active == new_val:
            return
        self._flashing_active = new_val
        if new_val:
            self.controller.acquire_bus_exclusive("flash")
            self._revoke_bridge_can_tx_grants("flash start")
        else:
            self.controller.release_bus_exclusive("flash")
        if not self.closed:
            self._sync_topbar_button_states()
            self._sync_menu_states(force=True)

    def _set_service_action_active(self: DashboardMainWindow, active: bool) -> None:  # noqa: FBT001
        new_val = bool(active)
        if self._service_action_active == new_val:
            return
        self._service_action_active = new_val
        if new_val:
            self.controller.acquire_bus_exclusive("service_action")
            self._revoke_bridge_can_tx_grants("service action start")
        else:
            self.controller.release_bus_exclusive("service_action")
        if not self.closed:
            self._sync_topbar_button_states()
            self._sync_menu_states(force=True)

    def _flash_bus_conflict_reason(self: DashboardMainWindow) -> str:
        safety = self.install_safety_state()
        other_bus_excl = bool(
            getattr(self.controller, "bus_exclusive_active", False)
            and not safety.flashing
            and not safety.service_action_active
        )
        reasons: list[str] = []
        if safety.flashing:
            reasons.append("active ECU flashing")
        if self._has_active_live_bus():
            reasons.append("active live CAN/diagnostic connection")
        if safety.recording:
            reasons.append("active telemetry recording")
        if safety.service_action_active:
            reasons.append("active service function")
        elif other_bus_excl:
            reasons.append("active diagnostic bus operation")
        lt = getattr(self.rom_plugin, "live_tuning", None) if self.rom_plugin is not None else None
        if lt is not None and getattr(lt, "armed", False):
            reasons.append("active Live Edit session")
        ext_labels_fn = getattr(self.controller, "active_external_bus_labels", None)
        if callable(ext_labels_fn):
            reasons.extend(ext_labels_fn())
        return ", ".join(reasons)

    def _join_workers_before_flash(
        self: DashboardMainWindow,
        workers_to_join: list[object],
        deadline: float,
    ) -> None:
        for th in workers_to_join:
            is_alive = getattr(th, "is_alive", None)
            join_fn = getattr(th, "join", None)
            if callable(is_alive) and callable(join_fn) and is_alive():
                rem = max(0.05, deadline - time.monotonic())
                with contextlib.suppress(RuntimeError):
                    join_fn(timeout=rem)

    def _wait_bus_writers_before_flash(
        self: DashboardMainWindow, bus_rec: object, deadline: float
    ) -> None:
        writers: list[object] = []
        cur_w = getattr(bus_rec, "writer", None)
        if cur_w is not None:
            writers.append(cur_w)
        writers.extend(tuple(getattr(bus_rec, "retiring", ())))
        for w in writers:
            done_ev = getattr(w, "done", None)
            if done_ev is not None and not done_ev.is_set():
                rem = max(0.05, deadline - time.monotonic())
                with contextlib.suppress(RuntimeError):
                    done_ev.wait(timeout=rem)

    def _stop_live_activities_for_flashing(self: DashboardMainWindow) -> tuple[object, object]:
        rom_plugin = self.rom_plugin
        lt = getattr(rom_plugin, "live_tuning", None) if rom_plugin is not None else None
        if rom_plugin is not None and lt is not None and getattr(lt, "armed", False):
            try:
                rom_plugin.disarm_live_tuning(revert=False, interactive=False)
            except Exception:
                LOG.debug("failed to disarm live tuning before flash", exc_info=True)
        worker = getattr(self.controller, "worker", None)
        bus_rec = getattr(self.controller, "bus_recording", None)
        if bus_rec is not None and bus_rec.is_active():
            try:
                bus_rec.stop()
            except Exception:
                LOG.debug("failed to stop bus recording before flash", exc_info=True)
        if self.controller.source_is_active() or self.controller.recorder is not None:
            self.controller.stop_source()
        self.controller.stop_all_protocol_sessions()
        self.controller.stop_all_external_sensors()
        close_ext = getattr(self.controller, "close_external_bus_sessions", None)
        if callable(close_ext):
            close_ext(wait_timeout_s=0.0)
        return worker, bus_rec

    def _disconnect_live_bus_for_flashing(self: DashboardMainWindow) -> None:
        proto_connect_worker = getattr(self.controller, "_primary_protocol_connect_worker", None)
        worker, bus_rec = self._stop_live_activities_for_flashing()
        deadline = time.monotonic() + 2.5
        workers_to_join: list[object] = []
        for candidate in (worker, proto_connect_worker):
            if candidate is not None and candidate not in workers_to_join:
                workers_to_join.append(candidate)
        for rw in getattr(self.controller, "active_retiring_live_workers", tuple)():
            if rw not in workers_to_join:
                workers_to_join.append(rw)
        self._join_workers_before_flash(workers_to_join, deadline)
        if bus_rec is not None:
            self._wait_bus_writers_before_flash(bus_rec, deadline)
        close_ext = getattr(self.controller, "close_external_bus_sessions", None)
        if callable(close_ext) and not close_ext(
            wait_timeout_s=max(0.1, deadline - time.monotonic())
        ):
            raise RuntimeError(
                "active raw bus (K-Line) I/O did not stop within timeout; adapter may still be busy"
            )
        try:
            self.controller.drain_until_idle(timeout=max(0.1, deadline - time.monotonic()))
        except Exception:
            LOG.debug("drain_until_idle before flash raised", exc_info=True)
        self._sync_menu_states(force=True)
        still_alive = [th for th in workers_to_join if getattr(th, "is_alive", lambda: False)()]
        if still_alive:
            raise RuntimeError(
                "live CAN/telemetry worker thread did not stop within timeout; "
                "adapter may still be busy"
            )
        if bus_rec is not None and getattr(bus_rec, "is_active", lambda: False)():
            raise RuntimeError("raw CAN TRC recording writer is still flushing to disk")

    def _collect_active_rom_flash_context(
        self: DashboardMainWindow,
    ) -> _ActiveRomFlashContext:
        rom_session = self.rom_plugin.session if self.rom_plugin is not None else None
        if rom_session is None:
            return _ActiveRomFlashContext()
        orig = getattr(rom_session, "stock_bytes", None)
        if orig is None:
            orig = getattr(rom_session, "original", None)
        active_dirty = bool(rom_session.is_dirty)
        dirty_suffix = " (unsaved edits)" if active_dirty else ""
        return _ActiveRomFlashContext(
            active_bytes=bytes(rom_session.working),
            active_original_bytes=bytes(orig) if orig is not None else None,
            active_def=rom_session.definition,
            active_resolution=rom_session.resolution,
            active_session=rom_session,
            active_label=f"{rom_session.definition.rom_id.xmlid} (active editor ROM{dirty_suffix})",
            active_dirty=active_dirty,
            active_mirror_mismatches=len(rom_session.check_mirror_parity(source="current")),
        )

    def _resolve_flash_rom_image(
        self: DashboardMainWindow, data: bytes
    ) -> tuple[RomDefinition | None, RomImageResolution | None]:
        if not data:
            return None, None
        rp = self.rom_plugin
        pack = rp.pack if rp is not None else None
        host = getattr(self, "plugin_host", None)
        resolver_registry = getattr(host, "rom_image_resolvers", None) if host is not None else None
        overlay_registry = (
            getattr(host, "rom_overlay_providers", None) if host is not None else None
        )
        if pack is None and resolver_registry is None and overlay_registry is None:
            return None, None
        base_def, resolution = resolve_rom_image(
            bytes(data),
            pack,
            resolver_registry=resolver_registry,
            overlay_registry=overlay_registry,
        )
        if base_def is None:
            return None, None
        try:
            return materialize_rom_overlay(base_def, resolution), resolution
        except ValueError:
            LOG.debug("ROM overlay materialization failed in flasher lookup", exc_info=True)
            if resolution is None:
                return base_def, None
            clean_res = replace(resolution, overlay=None)
            return materialize_rom_overlay(base_def, clean_res), clean_res

    def _resolve_flash_rom_definition(
        self: DashboardMainWindow, data: bytes
    ) -> RomDefinition | None:
        defn, _resolution = self._resolve_flash_rom_image(data)
        return defn

    def _open_flash_readback_rom(
        self: DashboardMainWindow, _data: bytes, saved_path: Path | None
    ) -> None:
        if saved_path is None:
            raise RuntimeError("no readback file path available to open")
        rp = self.rom_plugin
        if rp is None or rp.pack is None:
            raise RuntimeError("ROM Editor plugin or definition pack is not loaded")
        rp.open_rom(
            saved_path,
            persist=False,
            reveal_dock=True,
            interactive=False,
            reuse_existing=False,
        )

    def _reveal_active_flash_dialog(self: DashboardMainWindow) -> None:
        active = self._active_flash_dialog
        if active is None:
            return
        with contextlib.suppress(RuntimeError):
            active.raise_()
            active.activateWindow()

    def _notify_flash_dialog(self: DashboardMainWindow, title: str, body: str, cue: str) -> None:
        active = self._active_flash_dialog
        dlg_focused = False
        if active is not None:
            with contextlib.suppress(RuntimeError):
                dlg_focused = bool(active.isActiveWindow())
        if not dlg_focused:
            self.notify_desktop(
                title,
                body,
                enabled=bool(self.controller.settings.agent.desktop_notifications),
                only_when_inactive=True,
                is_surface_visible=True,
                on_click=self._reveal_active_flash_dialog,
            )
        self.play_cue(cue)

    def open_rom_builder_dialog(
        self: DashboardMainWindow,
    ) -> RomBuilderDialogOutcome | None:
        """Open the modal Custom ROM Builder dialog from the ``&ROM`` workbench menu."""
        return open_rom_builder_from_menu(self)

    def open_flash_dialog(
        self: DashboardMainWindow,
        *,
        override_target_bytes: bytes | None = None,
        override_target_path: Path | None = None,
        override_target_resolution: RomImageResolution | None = None,
        override_target_write_constraints: FlashWriteConstraints | None = None,
        override_target_label: str = "",
    ) -> None:
        existing = self._active_flash_dialog
        if existing is not None:
            try:
                existing.raise_()
                existing.activateWindow()
            except RuntimeError:
                self._active_flash_dialog = None
            else:
                return
        if self.bus_exclusive_active:
            return
        if is_update_mutation_active(self):
            self.toasts.push("Cannot open ECU Flasher while an update is being applied.")
            return
        dashboard_analytics.track("flash_dialog_opened", {})

        from nulz.qt_ui.dialogs.flash_dialog import FlashDialog  # noqa: PLC0415

        rom_plugin = self.rom_plugin
        rom_ctx = (
            _ActiveRomFlashContext(
                active_bytes=bytes(override_target_bytes),
                active_resolution=override_target_resolution,
                active_label=override_target_label,
            )
            if override_target_bytes is not None
            else self._collect_active_rom_flash_context()
        )
        rom_pack = rom_plugin.pack if rom_plugin is not None else None
        flash_dlg_ref: list[FlashDialog] = []

        def _open_conn_settings() -> None:
            self.open_settings_dialog(
                section="connection",
                parent=flash_dlg_ref[0] if flash_dlg_ref else self,
            )

        def _open_rom_builder_from_flash(
            *,
            initial_source_path: Path | None = None,
            initial_source_bytes: bytes | None = None,
            initial_source_label: str = "",
            dirty_source_notice: str = "",
            readback_dir: Path | None = None,
        ) -> RomBuilderDialogOutcome | None:
            return run_rom_builder_dialog(
                self,
                initial_source_path=initial_source_path,
                initial_source_bytes=initial_source_bytes,
                initial_source_label=initial_source_label,
                dirty_source_notice=dirty_source_notice,
                readback_dir=readback_dir,
                launched_from_flasher=True,
                parent=flash_dlg_ref[0] if flash_dlg_ref else self,
            )

        dlg = FlashDialog(
            self.plugin_host.flash_providers,
            checksum_registry=self.plugin_host.checksums,
            transport_registry=self.plugin_host.transports,
            default_transport_provider=self._transport_provider,
            default_channel=self._channel,
            default_channel_label=self._cached_channel_display_label(),
            default_interface=self._transport_interface,
            default_bitrate=self._bitrate,
            default_transport_options=dict(self._transport_options),
            default_reset_channel=bool(getattr(self.controller, "reset_channel", False)),
            active_rom_bytes=rom_ctx.active_bytes,
            active_rom_original_bytes=rom_ctx.active_original_bytes,
            active_rom_definition=rom_ctx.active_def,
            active_rom_resolution=rom_ctx.active_resolution,
            active_rom_write_constraints=override_target_write_constraints,
            active_rom_path=override_target_path,
            active_rom_session=rom_ctx.active_session,
            active_rom_label=rom_ctx.active_label,
            active_rom_dirty=rom_ctx.active_dirty,
            active_rom_mirror_mismatches=rom_ctx.active_mirror_mismatches,
            on_active_rom_changed=getattr(rom_plugin, "_on_rom_edited", None),
            rom_definition_resolver=self._resolve_flash_rom_definition,
            rom_definition_by_id=rom_pack.by_id if rom_pack is not None else None,
            rom_image_resolver=self._resolve_flash_rom_image,
            supersessions=rom_pack.supersessions if rom_pack is not None else None,
            live_bus_conflict_provider=self._flash_bus_conflict_reason,
            on_disconnect_live_bus=self._disconnect_live_bus_for_flashing,
            on_open_connection_settings=_open_conn_settings,
            on_flashing_active_changed=self._set_flashing_active,
            on_rom_read=self._open_flash_readback_rom,
            on_notify=self._notify_flash_dialog,
            get_dir=self.dialog_dir,
            remember_dir=self.remember_dialog_dir,
            has_rom_builders=lambda: has_rom_builders(self),
            on_open_rom_builder=_open_rom_builder_from_flash,
            dialogs=self.services.dialogs,
            parent=self,
        )
        flash_dlg_ref.append(dlg)
        self._active_flash_dialog = dlg
        pending_editor_open = None
        try:
            dlg.exec()
            pending_editor_open = dlg.take_pending_open_in_editor()
        finally:
            self._active_flash_dialog = None
            dlg.cleanup_signals()
            if not dlg.has_deferred_worker_cleanup:
                self._set_flashing_active(active=False)
            dlg.deleteLater()

        if pending_editor_open is not None and rom_plugin is not None:
            open_built_rom_in_editor_safe(
                self,
                pending_editor_open.rom_bytes,
                suggested_save_path=pending_editor_open.suggested_save_path,
            )
