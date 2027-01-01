"""Live Tuning lifecycle, telemetry context, ECU RAM actions, and status pill for ROM plugin."""

from __future__ import annotations

import contextlib
import math
import time
from typing import TYPE_CHECKING, cast

from PySide6.QtCore import QSize, QTimer
from PySide6.QtWidgets import QMessageBox, QWidget

from nulz import analytics as dashboard_analytics
from nulz.qt_ui.icons import render_icon
from nulz.qt_ui.rom.plugin_core import _RomPluginCore, _win_sync_menu_states
from nulz.qt_ui.rom.plugin_live_popover import (
    _FLASH_ONLY_TOAST_KEY,
    _call_manager_disarm,
    _flash_only_notice_for_transaction,
    _format_flash_only_notice,
    _format_resource_summary,
    _is_benign_flash_only_status,
    _iter_non_text,
    _live_status_pill_presentation,
    _LiveTuningPopover,
    _modified_flash_only_targets,
    _reposition_popover_to_anchor,
)
from nulz.qt_ui.rom.ui_helpers import (
    safe_live_error_text,
    safe_live_status,
)
from nulz.qt_ui.rom.widgets import (
    Rom2DWidgetCard,
    Rom3DWidgetCard,
    RomParamsWidgetCard,
)
from nulz.qt_ui.theme import scaled_px
from nulz.rom.live_tuning import (
    LiveTuningError,
    LiveTuningManagerProtocol,
    LiveTuningStatus,
    find_live_tuning_provider,
)

if TYPE_CHECKING:
    from collections.abc import Mapping

    from nulz.rom.engine import RomSession
    from nulz.rom.live_tuning import LiveAllocationItem


class _RomPluginLiveBase(_RomPluginCore):
    """Live Tuning manager binding, telemetry context sync, actions, and popover UI."""

    @property
    def live_tuning(self) -> LiveTuningManagerProtocol | None:
        return self._live_tuning

    def set_live_tuning_manager(self, manager: LiveTuningManagerProtocol | None) -> None:
        """Bind an explicit live-tuning manager (for tests or custom providers)."""
        if manager is self._live_tuning:
            self._sync_live_snapshot_subscription()
            self._refresh_live_tuning_ui()
            return
        self._teardown_live_tuning()
        if manager is not None:
            self._live_tuning = manager
            self._sync_telemetry_context(manager)
            self._attach_live_tuning_listener(manager)
            self._sync_live_snapshot_subscription()
        self._refresh_live_tuning_ui()

    @staticmethod
    def _manager_required_semantics(mgr: LiveTuningManagerProtocol | None) -> frozenset[str]:
        if mgr is None:
            return frozenset()
        req_fn = getattr(mgr, "required_telemetry_semantics", None)
        if not callable(req_fn):
            return frozenset()
        return frozenset(str(s) for s in _iter_non_text(req_fn()) if str(s))

    def _sync_live_snapshot_subscription(self) -> None:
        controller = getattr(self.window, "controller", None)
        if controller is None:
            self._live_snapshot_subscribed = False
            return
        want = bool(
            not getattr(self.window, "closed", False)
            and self._live_tuning is not None
            and self._manager_required_semantics(self._live_tuning)
        )
        if want and not self._live_snapshot_subscribed:
            if hasattr(controller, "add_snapshot_listener"):
                controller.add_snapshot_listener(self._on_telemetry_snapshot)
                self._live_snapshot_subscribed = True
        elif not want and self._live_snapshot_subscribed:
            if hasattr(controller, "remove_snapshot_listener"):
                controller.remove_snapshot_listener(self._on_telemetry_snapshot)
            self._live_snapshot_subscribed = False

    def _is_live_telemetry_active(self) -> bool:
        return getattr(self.window.controller, "player", None) is None

    def _lookup_telemetry_key_value(
        self, key: str, snapshot_values: Mapping[str, object] | None
    ) -> object:
        if snapshot_values is not None and key in snapshot_values:
            val = snapshot_values.get(key)
            if val is not None:
                return val
        model = getattr(self.window.controller, "model", None)
        if model is None:
            return None
        val_fn = getattr(model, "value", None)
        if callable(val_fn):
            try:
                val = val_fn(key)
                if val is not None:
                    return val
            except (KeyError, ValueError, RuntimeError, TypeError):
                pass
        raw_map = getattr(model, "raw", None)
        if isinstance(raw_map, dict) and key in raw_map:
            return raw_map.get(key)
        attr_val = getattr(model, key, None)
        return attr_val if isinstance(attr_val, (int, float, str, bool)) else None

    def _resolve_telemetry_tag_value(
        self,
        tag: str,
        snapshot_values: Mapping[str, object] | None,
    ) -> object:
        catalog = getattr(self.window.controller, "catalog", None)
        keys_to_try: list[str] = []
        if catalog is not None and hasattr(catalog, "by_semantic"):
            for spec in catalog.by_semantic(tag):
                if spec.key not in keys_to_try:
                    keys_to_try.append(spec.key)
        if tag not in keys_to_try:
            keys_to_try.append(tag)

        for key in keys_to_try:
            val = self._lookup_telemetry_key_value(key, snapshot_values)
            if val is None:
                continue
            if isinstance(val, bool):
                return bool(val)
            if isinstance(val, float) and not math.isfinite(val):
                continue
            return val
        return None

    def _collect_telemetry_context(
        self,
        semantics: frozenset[str],
        *,
        snapshot_values: Mapping[str, object] | None = None,
    ) -> dict[str, object]:
        if not semantics or not self._is_live_telemetry_active():
            return {}
        model = getattr(self.window.controller, "model", None)
        if model is None and snapshot_values is None:
            return {}
        out: dict[str, object] = {}
        for tag in sorted(semantics):
            val = self._resolve_telemetry_tag_value(tag, snapshot_values)
            if val is not None:
                out[tag] = val
        return out

    def _clear_telemetry_context(self, mgr: LiveTuningManagerProtocol) -> None:
        prev = self._last_telemetry_ctx
        self._last_telemetry_ctx = None
        if prev is None or all(v is None for v in prev.values()):
            return
        semantics = sorted(self._manager_required_semantics(mgr))
        if not semantics:
            return
        mgr.on_telemetry_context(dict.fromkeys(semantics))

    def _sync_telemetry_context(
        self,
        mgr: LiveTuningManagerProtocol,
        *,
        snapshot_values: Mapping[str, object] | None = None,
        force: bool = True,
    ) -> None:
        if not self._is_live_telemetry_active():
            return
        semantics = self._manager_required_semantics(mgr)
        if not semantics:
            return
        found = self._collect_telemetry_context(semantics, snapshot_values=snapshot_values)
        prev = self._last_telemetry_ctx
        sorted_tags = sorted(semantics)
        if not found and (prev is None or all(v is None for v in prev.values())):
            return
        eff: dict[str, object] = {tag: found.get(tag) for tag in sorted_tags}
        if not force and prev == eff:
            return
        self._last_telemetry_ctx = dict(eff)
        mgr.on_telemetry_context(eff)

    def _on_telemetry_snapshot(
        self,
        values: dict[str, float],
        _timestamp: float,
        _is_seek: bool,  # noqa: FBT001
    ) -> None:
        if getattr(self.window, "closed", False) or not self._is_live_telemetry_active():
            return
        mgr = self._live_tuning
        if mgr is None:
            return
        self._sync_telemetry_context(mgr, snapshot_values=values, force=False)

    def _on_live_session_transaction(self, tx: object, _kind: str) -> None:
        self._last_live_error_toasted = ""
        self._last_flash_only_status_error = ""
        if getattr(self.window, "closed", False) or self._live_tuning is None:
            return
        mgr = self._live_tuning
        session = self.session
        if session is not None and mgr.session is session:
            self._last_tx_revision_seen = session.revision
        if mgr.armed and session is not None and mgr.session is session:
            notice = _flash_only_notice_for_transaction(session, tx)
            if notice is not None:
                notice_key, message = notice
                if self._pending_flash_only_status_error:
                    self._last_flash_only_status_error = self._pending_flash_only_status_error
                    self._pending_flash_only_status_error = ""
                self._push_flash_only_notice(message, notice_key=notice_key)
            elif self._last_flash_only_notice_key:
                active_targets = _modified_flash_only_targets(session)
                if self._last_flash_only_notice_key not in active_targets:
                    self._last_flash_only_notice_key = ""
                    self.window.toasts.dismiss(_FLASH_ONLY_TOAST_KEY)
        self._refresh_live_tuning_ui()

    def _attach_live_tuning_listener(self, mgr: LiveTuningManagerProtocol) -> None:
        def _on_status(status: LiveTuningStatus, _mgr: LiveTuningManagerProtocol = mgr) -> None:
            self._on_live_tuning_state_changed(_mgr, status)

        self._live_tuning_listener = _on_status
        add_listener = getattr(mgr, "add_listener", None)
        add_state_listener = getattr(mgr, "add_state_listener", None)
        if callable(add_listener):
            add_listener(_on_status)
        elif callable(add_state_listener):
            add_state_listener(_on_status)
        self._live_tuning_tx_session = mgr.session
        self._last_tx_revision_seen = int(getattr(mgr.session, "revision", -1))
        if hasattr(mgr.session, "add_transaction_listener"):
            mgr.session.add_transaction_listener(self._on_live_session_transaction)

    @staticmethod
    def _live_status(mgr: LiveTuningManagerProtocol | None) -> LiveTuningStatus:
        return safe_live_status(mgr)

    def live_status_for(self, mgr: LiveTuningManagerProtocol | None) -> LiveTuningStatus:
        return self._live_status(mgr)

    @classmethod
    def _live_error_text(cls, mgr: LiveTuningManagerProtocol | None) -> str:
        return safe_live_error_text(mgr)

    def _reset_live_toast_state(self, *, dismiss_flash_only: bool = False) -> None:
        self._last_live_error_toasted = ""
        self._last_flash_only_notice_key = ""
        self._last_flash_only_status_error = ""
        self._pending_flash_only_status_error = ""
        if dismiss_flash_only:
            self.window.toasts.dismiss(_FLASH_ONLY_TOAST_KEY)

    def _push_live_error_toast(self, error_text: str, *, prefix: str = "Live Edit") -> None:
        text = str(error_text).strip()
        if not text or text == self._last_live_error_toasted:
            return
        self._last_live_error_toasted = text
        self.window.toasts.push(f"{prefix}: {text}")

    def _push_flash_only_notice(self, message: str, *, notice_key: str) -> None:
        if (
            notice_key
            and notice_key == self._last_flash_only_notice_key
            and self.window.toasts.has_toast(_FLASH_ONLY_TOAST_KEY)
        ):
            return
        self._last_flash_only_notice_key = notice_key
        self.window.toasts.push(
            message,
            duration_ms=5000,
            toast_key=_FLASH_ONLY_TOAST_KEY,
        )

    def _flush_pending_flash_only_status(self) -> None:
        pending = self._pending_flash_only_status_error
        self._pending_flash_only_status_error = ""
        if not pending or getattr(self.window, "closed", False):
            return
        mgr = self._live_tuning
        if mgr is None or not mgr.armed or pending == self._last_flash_only_status_error:
            return
        self._last_flash_only_status_error = pending
        if not self.window.toasts.has_toast(_FLASH_ONLY_TOAST_KEY):
            self._push_flash_only_notice(_format_flash_only_notice(), notice_key="__status__")

    def _find_live_tuning_provider(self, session: RomSession | None) -> object | None:
        return find_live_tuning_provider(self.window.plugin_host, session)

    def has_live_tuning_provider(self, session: RomSession | None) -> bool:
        return self._find_live_tuning_provider(session) is not None

    def _close_live_popover(self) -> None:
        pop = self._live_popover
        self._live_popover = None
        if pop is not None:
            with contextlib.suppress(RuntimeError):
                pop.close()
                pop.deleteLater()

    def close_live_popover(self) -> None:
        self._close_live_popover()

    def _teardown_live_tuning(self) -> None:
        self._close_live_popover()
        mgr = self._live_tuning
        listener = self._live_tuning_listener
        tx_session = self._live_tuning_tx_session
        self._live_tuning = None
        self._live_tuning_listener = None
        self._live_tuning_tx_session = None
        self._reset_live_toast_state(dismiss_flash_only=True)
        self._last_tx_revision_seen = -1
        self._last_telemetry_ctx = None
        self._sync_live_snapshot_subscription()
        if tx_session is not None and hasattr(tx_session, "remove_transaction_listener"):
            tx_session.remove_transaction_listener(self._on_live_session_transaction)
        if mgr is not None:
            if listener is not None:
                rm_listener = getattr(mgr, "remove_listener", None)
                rm_state_listener = getattr(mgr, "remove_state_listener", None)
                if callable(rm_listener):
                    rm_listener(listener)
                elif callable(rm_state_listener):
                    rm_state_listener(listener)
            if mgr.armed:
                with contextlib.suppress(Exception):
                    _call_manager_disarm(mgr, revert=False)
            close_fn = getattr(mgr, "close", None)
            if callable(close_fn):
                with contextlib.suppress(Exception):
                    close_fn()

    def _ensure_live_tuning_manager(self) -> LiveTuningManagerProtocol | None:
        active = self.session
        if active is None:
            return None
        if self._live_tuning is not None and self._live_tuning.session is active:
            return self._live_tuning
        if self._live_tuning is not None:
            self._teardown_live_tuning()
        provider = self._find_live_tuning_provider(active)
        if provider is None:
            return None
        create_mgr = getattr(provider, "create_manager", None)
        if not callable(create_mgr):
            return None
        raw_mgr = create_mgr(active, self.window.controller)
        if raw_mgr is None:
            return None
        mgr = cast("LiveTuningManagerProtocol", raw_mgr)
        try:
            self._sync_telemetry_context(mgr)
            self._attach_live_tuning_listener(mgr)
        except Exception:
            close_fn = getattr(mgr, "close", None)
            if callable(close_fn):
                with contextlib.suppress(Exception):
                    close_fn()
            raise
        self._live_tuning = mgr
        self._sync_live_snapshot_subscription()
        return mgr

    def _sync_live_tuning_for_active_session(self) -> None:
        active = self.session
        if self._live_tuning is not None and self._live_tuning.session is active:
            self._sync_live_snapshot_subscription()
            self._update_live_status_pill()
            return
        self._teardown_live_tuning()
        if active is not None:
            self._ensure_live_tuning_manager()
        self._update_live_status_pill()

    def _on_bus_lifecycle_event(self, event_name: str) -> None:
        with contextlib.suppress(RuntimeError):
            self._lt_bridge.bus_event.emit(str(event_name))

    def _handle_bus_lifecycle_event(self, event_name: str) -> None:
        if getattr(self.window, "closed", False):
            return
        mgr = self._live_tuning
        if mgr is None:
            return
        if event_name == "disconnected":
            self._clear_telemetry_context(mgr)
            mgr.on_bus_disconnect()
        elif event_name == "ecu_reset":
            self._clear_telemetry_context(mgr)
            mgr.on_ecu_reset()
        elif event_name in ("telemetry_context_changed", "map_slot_changed"):
            self._sync_telemetry_context(mgr)

    def _on_live_tuning_state_changed(
        self, mgr: LiveTuningManagerProtocol, status: LiveTuningStatus
    ) -> None:
        with contextlib.suppress(RuntimeError):
            self._lt_bridge.status_changed.emit(mgr, status)

    def _handle_live_status_error(
        self, mgr: LiveTuningManagerProtocol, status: LiveTuningStatus
    ) -> None:
        if not status.last_error:
            self._last_live_error_toasted = ""
            self._last_flash_only_status_error = ""
            self._pending_flash_only_status_error = ""
            return
        if not _is_benign_flash_only_status(status):
            self._last_flash_only_status_error = ""
            self._pending_flash_only_status_error = ""
            self._push_live_error_toast(status.last_error)
            return
        self._last_live_error_toasted = ""
        text = str(status.last_error).strip()
        if not status.armed or text == self._last_flash_only_status_error:
            return
        cur_rev = (
            self.session.revision
            if (self.session is not None and mgr.session is self.session)
            else -1
        )
        if cur_rev != self._last_tx_revision_seen:
            self._pending_flash_only_status_error = text
            QTimer.singleShot(0, self.window, self._flush_pending_flash_only_status)
            return
        self._last_flash_only_status_error = text
        if not self.window.toasts.has_toast(_FLASH_ONLY_TOAST_KEY):
            self._push_flash_only_notice(_format_flash_only_notice(), notice_key="__status__")

    def _apply_live_tuning_status(
        self, mgr: LiveTuningManagerProtocol | None, status: LiveTuningStatus
    ) -> None:
        if getattr(self.window, "closed", False) or mgr is None or mgr is not self._live_tuning:
            return
        self._handle_live_status_error(mgr, status)
        self._sync_live_snapshot_subscription()
        self._refresh_live_tuning_ui()
        if self._live_popover is not None:
            try:
                if self._live_popover.isVisible():
                    self._live_popover.rebuild()
                else:
                    self._close_live_popover()
            except RuntimeError:
                self._live_popover = None

    def _refresh_live_tuning_ui(self) -> None:
        self._update_live_status_pill()
        self._refresh_open_cards_live_state()
        self.tree_dock.refresh_live_state()
        _win_sync_menu_states(self.window, force=True)

    def _refresh_open_cards_live_state(self) -> None:
        for card in self.window.workspace_area.canvas.all_cards():
            if isinstance(card, (Rom3DWidgetCard, Rom2DWidgetCard, RomParamsWidgetCard)):
                card.refresh_live_state()

    def arm_live_tuning(
        self,
        *,
        session_key: int | None = None,
        expected_fingerprint: int | None = None,
        interactive: bool = False,
    ) -> LiveTuningStatus | None:
        mgr = self._ensure_live_tuning_manager()
        if mgr is None:
            msg = "Live Edit is unavailable for the active ROM."
            _win_sync_menu_states(self.window, force=True)
            if interactive:
                self.window.toasts.push(f"Live Edit: {msg}")
                return None
            raise LiveTuningError(msg)
        self._sync_telemetry_context(mgr)
        self._reset_live_toast_state()
        arm_kwargs: dict[str, int] = {}
        if session_key is not None:
            arm_kwargs["session_key"] = session_key
        if expected_fingerprint is not None:
            arm_kwargs["expected_fingerprint"] = expected_fingerprint
        try:
            status = mgr.arm(**arm_kwargs)
        except Exception as exc:
            _win_sync_menu_states(self.window, force=True)
            if interactive:
                err_text = str(exc) or self._live_error_text(mgr)
                self._push_live_error_toast(err_text, prefix="Live Edit enable failed")
                return self._live_status(mgr)
            raise
        self._refresh_live_tuning_ui()
        self.window.toasts.push(f"Live Edit enabled ({_format_resource_summary(status, sep=', ')})")
        return status

    def disarm_live_tuning(
        self,
        *,
        revert: bool = False,
        interactive: bool = False,
    ) -> LiveTuningStatus | None:
        mgr = self._live_tuning
        if mgr is None:
            _win_sync_menu_states(self.window, force=True)
            return None
        self._reset_live_toast_state(dismiss_flash_only=True)
        try:
            status = _call_manager_disarm(mgr, revert=revert)
        except Exception as exc:
            _win_sync_menu_states(self.window, force=True)
            if interactive:
                err_text = str(exc) or self._live_error_text(mgr)
                self._push_live_error_toast(err_text, prefix="Live Edit disable failed")
                return self._live_status(mgr)
            raise
        self._refresh_live_tuning_ui()
        if (
            status.last_error
            and not _is_benign_flash_only_status(status)
            and not status.locked_keep_ram
        ):
            self._push_live_error_toast(status.last_error)
            return status
        if revert:
            self.window.toasts.push("Live Edit disabled and ECU RAM reverted to Flash")
        elif status.locked_keep_ram:
            self.window.toasts.push("Live Edit disabled (changes active in ECU RAM)")
        else:
            self.window.toasts.push("Live Edit disabled")
        return status

    def enable_live_tuning(
        self,
        *,
        session_key: int | None = None,
        expected_fingerprint: int | None = None,
        interactive: bool = False,
    ) -> LiveTuningStatus | None:
        """Alias for ``arm_live_tuning`` using Enable/Disable terminology."""
        return self.arm_live_tuning(
            session_key=session_key,
            expected_fingerprint=expected_fingerprint,
            interactive=interactive,
        )

    def disable_live_tuning(
        self,
        *,
        revert: bool = False,
        interactive: bool = False,
    ) -> LiveTuningStatus | None:
        """Alias for ``disarm_live_tuning`` using Enable/Disable terminology."""
        return self.disarm_live_tuning(revert=revert, interactive=interactive)

    def prompt_disable_live_tuning(
        self, *, parent: QWidget | None = None
    ) -> LiveTuningStatus | None:
        """Ask the user whether to keep live RAM overlays active or revert back to Flash."""
        mgr = self._live_tuning
        if mgr is None or not mgr.armed:
            _win_sync_menu_states(self.window, force=True)
            return None
        box = QMessageBox(parent if parent is not None else self.window)
        box.setIcon(QMessageBox.Icon.Question)
        box.setWindowTitle("Disable Live Edit")
        box.setText("Disable Live Edit?")
        box.setInformativeText("Choose what to do with changes currently active in ECU RAM:")
        keep_btn = box.addButton(
            "Keep changes active in RAM (until ignition off)",
            QMessageBox.ButtonRole.AcceptRole,
        )
        revert_btn = box.addButton(
            "Revert ECU back to Flash",
            QMessageBox.ButtonRole.DestructiveRole,
        )
        box.addButton(QMessageBox.StandardButton.Cancel)
        box.setDefaultButton(keep_btn)
        box.exec()
        clicked = box.clickedButton()
        if clicked is keep_btn:
            return self.disarm_live_tuning(revert=False, interactive=True)
        if clicked is revert_btn:
            return self.disarm_live_tuning(revert=True, interactive=True)
        _win_sync_menu_states(self.window, force=True)
        return None

    def toggle_live_tuning_arm(self, *, interactive: bool = False) -> LiveTuningStatus | None:
        mgr = self._live_tuning
        if mgr is not None and mgr.armed:
            if interactive:
                return self.prompt_disable_live_tuning()
            return self.disarm_live_tuning(revert=False, interactive=False)
        return self.arm_live_tuning(interactive=interactive)

    def live_unmap_item(
        self, item_id: str, *, interactive: bool = False
    ) -> LiveTuningStatus | None:
        mgr = self._live_tuning
        if mgr is None:
            if interactive:
                self.window.toasts.push("Live Edit is unavailable for the active ROM.")
                return None
            raise LiveTuningError("Live Edit is unavailable for the active ROM.")
        self._last_live_error_toasted = ""
        try:
            status = mgr.unmap_item(str(item_id))
        except Exception as exc:
            if interactive:
                err_text = str(exc) or self._live_error_text(mgr)
                self._push_live_error_toast(err_text, prefix="Unmap RAM allocation failed")
                return self._live_status(mgr)
            raise
        self._refresh_live_tuning_ui()
        if status.last_error and not _is_benign_flash_only_status(status):
            if interactive:
                self._push_live_error_toast(status.last_error, prefix="Unmap RAM allocation failed")
            return status
        self.window.toasts.push(f"Unmapped ECU RAM allocation {item_id}")
        return status

    def live_revert_all(self, *, interactive: bool = False) -> LiveTuningStatus | None:
        mgr = self._ensure_live_tuning_manager()
        if mgr is None:
            if interactive:
                self.window.toasts.push("Live Edit is unavailable for the active ROM.")
                return None
            raise LiveTuningError("Live Edit is unavailable for the active ROM.")
        self._last_live_error_toasted = ""
        try:
            status = mgr.revert_all()
        except Exception as exc:
            _win_sync_menu_states(self.window, force=True)
            if interactive:
                err_text = str(exc) or self._live_error_text(mgr)
                self._push_live_error_toast(err_text, prefix="ECU RAM revert failed")
                return self._live_status(mgr)
            raise
        self._refresh_live_tuning_ui()
        self.window.toasts.push("Reverted all live edits in ECU RAM")
        dashboard_analytics.track(
            "live_tuning_action",
            {"action": "revert_ram", "outcome": "ok"},
        )
        return status

    def live_verify_readback(self, *, interactive: bool = False) -> bool:
        mgr = self._ensure_live_tuning_manager()
        if mgr is None:
            if interactive:
                self.window.toasts.push("Live Edit is unavailable for the active ROM.")
                return False
            raise LiveTuningError("Live Edit is unavailable for the active ROM.")
        self._last_live_error_toasted = ""
        try:
            raw_res = cast("object", mgr.readback_verify_all())
        except Exception as exc:
            if interactive:
                err_text = str(exc) or self._live_error_text(mgr)
                self._push_live_error_toast(err_text, prefix="ECU RAM readback verify failed")
                return False
            raise
        if isinstance(raw_res, tuple) and len(raw_res) == 2:
            ok = bool(raw_res[0])
            verify_errors = [str(e).strip() for e in _iter_non_text(raw_res[1]) if str(e).strip()]
        else:
            ok = bool(raw_res)
            verify_errors = []
        if ok:
            self.window.toasts.push("ECU RAM readback verified OK")
        elif interactive:
            err_text = "; ".join(verify_errors) if verify_errors else self._live_error_text(mgr)
            if err_text:
                self._push_live_error_toast(err_text)
        dashboard_analytics.track(
            "live_tuning_action",
            {"action": "verify_readback", "outcome": "ok" if ok else "failed"},
        )
        return ok

    def live_reconnect_sync(self, *, interactive: bool = False) -> tuple[LiveAllocationItem, ...]:
        mgr = self._ensure_live_tuning_manager()
        if mgr is None:
            if interactive:
                self.window.toasts.push("Live Edit is unavailable for the active ROM.")
                return ()
            raise LiveTuningError("Live Edit is unavailable for the active ROM.")
        self._last_live_error_toasted = ""
        self._sync_telemetry_context(mgr, force=True)
        try:
            raw_res = cast("object", mgr.reconnect_sync())
        except Exception as exc:
            if interactive:
                err_text = str(exc) or self._live_error_text(mgr)
                self._push_live_error_toast(err_text, prefix="RAM allocation discovery failed")
                return ()
            raise
        if isinstance(raw_res, LiveTuningStatus):
            st = raw_res
            allocs = tuple(st.allocations)
        else:
            allocs = cast("tuple[LiveAllocationItem, ...]", tuple(_iter_non_text(raw_res)))
            st = self._live_status(mgr)
        self._refresh_live_tuning_ui()
        self.window.toasts.push(
            f"Discovered {len(allocs)} active ECU RAM allocation(s) "
            f"({_format_resource_summary(st, sep=', ')})"
        )
        return allocs

    def commit_live_to_rom_flash(self) -> None:
        if self.session is None:
            return
        if self._live_tuning is not None and self._live_tuning.armed:
            status = self.disarm_live_tuning(revert=False, interactive=True)
            if (
                status is not None
                and status.last_error
                and not _is_benign_flash_only_status(status)
                and not status.locked_keep_ram
            ):
                self.window.toasts.push(
                    f"Warning: ECU RAM lock failed before flashing ({status.last_error}); "
                    "verify bus connection before writing ROM."
                )
        self.window.open_flash_dialog()

    def _reposition_live_popover(self, popover: _LiveTuningPopover) -> None:
        _reposition_popover_to_anchor(self.live_status_pill, popover)

    def reposition_live_popover(self, popover: _LiveTuningPopover) -> None:
        self._reposition_live_popover(popover)

    def _on_live_pill_clicked(self) -> None:
        if self.session is None:
            return
        if self._live_popover is not None:
            try:
                was_visible = self._live_popover.isVisible()
                hidden_at = self._live_popover.last_hidden_at
                recently_hidden = hidden_at > 0.0 and (time.monotonic() - hidden_at) < 0.2
            except RuntimeError:
                was_visible = False
                recently_hidden = False
            self._close_live_popover()
            if was_visible or recently_hidden:
                return
        popover = _LiveTuningPopover(self, self.window)
        self._live_popover = popover
        self._reposition_live_popover(popover)
        popover.show()

    def _update_live_status_pill(self) -> None:
        ui = self.live_tuning_ui_state()
        if not ui.available:
            self._close_live_popover()
            self.window.set_topbar_widget_visible(self.live_status_pill, visible=False)
            return

        text, dot_col, tooltip = _live_status_pill_presentation(
            ui.status,
            is_dark=self.window.theme.is_dark,
        )
        ico_s = scaled_px(14)
        self.live_status_pill.setIconSize(QSize(ico_s, ico_s))
        self.live_status_pill.setIcon(render_icon("rec", dot_col, ico_s))
        self.live_status_pill.setText(text)
        self.live_status_pill.setStyleSheet("")
        self.live_status_pill.updateGeometry()
        self.live_status_pill.setToolTip(tooltip)
        self.window.set_topbar_widget_visible(self.live_status_pill, visible=True)
