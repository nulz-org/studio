"""Service Functions dialog (Active Tests, Work Support, and Routine Control)."""

from __future__ import annotations

import contextlib
import threading
from typing import TYPE_CHECKING, Any

from nulz_studio_sdk.service_action_runner import (
    ServiceActionRunner,
    _session_is_listen_only,
    _session_is_open,
)
from nulz_studio_sdk.service_actions import (
    ServiceActionError,
    ServiceActionEvent,
    ServiceActionPreconditionError,
    ServiceActionPreconditionResult,
    ServiceActionRegistry,
    ServiceActionResult,
    ServiceActionSpec,
)
from PySide6.QtCore import QSignalBlocker, QTimer
from PySide6.QtWidgets import QDialog, QMessageBox, QWidget

from nulz.diagnostics import (
    DiagnosticTargetSpec,
    build_target_transport_config,
    format_diagnostic_error,
)
from nulz.model import DEFAULT_BITRATE
from nulz.protocols.base import ProtocolError, ProtocolSession
from nulz.qt_ui.dialogs._dialog_ids import attach_service_functions_ui_ids
from nulz.qt_ui.dialogs._service_functions_ui import (
    AdapterSettings,
    ServiceStatusContext,
    ServiceStatusController,
    _ServiceActionSignals,
    build_service_functions_ui,
    build_start_confirmation_text,
    build_update_confirmation_text,
    ensure_service_bus_available,
    find_active_controller_session,
    format_adapter_label,
    populate_action_list_widget,
    populate_preconditions_table,
    populate_target_combo,
    populate_values_table,
    refresh_action_list_badges,
    render_selected_action_detail,
    wire_service_functions_signals,
)
from nulz.service_actions import collect_live_channel_values

if TYPE_CHECKING:
    from collections.abc import Callable, Generator, Mapping

    from nulz_studio_sdk.api_providers import DiagnosticsRegistry
    from PySide6.QtGui import QCloseEvent
    from PySide6.QtWidgets import (
        QComboBox,
        QFormLayout,
        QLabel,
        QLineEdit,
        QListWidget,
        QPushButton,
        QScrollArea,
        QTableWidget,
    )

    from nulz.controller import DashboardController
    from nulz.protocols.base import ProtocolRegistry
    from nulz.transport.base import TransportConnection, TransportRegistry

_TERMINAL_STATUSES = frozenset({"completed", "stopped", "failed", "cancelled"})


class ServiceFunctionsDialog(QDialog):
    """Interactive runner for plugin-contributed Active Tests, Work Support, and Routines."""

    adapter_label: QLabel
    connection_btn: QPushButton
    target_combo: QComboBox
    category_combo: QComboBox
    search_edit: QLineEdit
    action_list: QListWidget
    title_label: QLabel
    desc_label: QLabel
    warning_banner: QLabel
    preconditions_label: QLabel
    preconditions_table: QTableWidget
    params_scroll: QScrollArea
    params_layout: QFormLayout
    check_btn: QPushButton
    start_btn: QPushButton
    update_btn: QPushButton
    poll_btn: QPushButton
    stop_btn: QPushButton
    stop_all_btn: QPushButton
    values_table: QTableWidget
    status_label: QLabel
    close_btn: QPushButton

    def __init__(  # noqa: PLR0913
        self,
        controller: DashboardController,
        *,
        service_action_registry: ServiceActionRegistry | None = None,
        transport_registry: TransportRegistry | None = None,
        protocol_registry: ProtocolRegistry | None = None,
        diagnostics_registry: DiagnosticsRegistry | None = None,
        default_transport_provider: str = "",
        default_interface: str = "",
        default_channel: str = "",
        default_channel_label: str = "",
        default_transport_options: Mapping[str, Any] | None = None,
        default_bitrate: int = DEFAULT_BITRATE,
        default_reset_channel: bool = False,
        connection_factory: Callable[[DiagnosticTargetSpec], TransportConnection] | None = None,
        confirm_fn: Callable[[str, str], bool] | None = None,
        live_bus_conflict_provider: Callable[[], str] | None = None,
        on_disconnect_live_bus: Callable[[], object] | None = None,
        on_open_connection_settings: Callable[[], bool] | None = None,
        on_active_changed: Callable[[bool], None] | None = None,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.setWindowTitle("Service Functions (Active Tests & Work Support)")
        self.resize(1040, 660)

        self.controller = controller
        self._registry = (
            service_action_registry
            if service_action_registry is not None
            else ServiceActionRegistry()
        )
        self._transport_registry = transport_registry
        self._protocol_registry = protocol_registry
        self._diagnostics_registry = diagnostics_registry
        self._transport_provider = str(default_transport_provider or "").strip().lower()
        self._transport_interface = str(default_interface or "").strip().lower()
        self._channel = str(default_channel or "").strip()
        self._channel_label = str(default_channel_label or "").strip()
        self._transport_options: dict[str, Any] = dict(default_transport_options or {})
        self._bitrate = int(default_bitrate or DEFAULT_BITRATE)
        self._reset_channel = bool(default_reset_channel)
        self._connection_factory = connection_factory
        self._confirm_fn = confirm_fn
        self._live_bus_conflict_provider = live_bus_conflict_provider
        self._on_disconnect_live_bus = on_disconnect_live_bus
        self._on_open_connection_settings = on_open_connection_settings
        self._on_active_changed = on_active_changed

        self._signals = _ServiceActionSignals()
        self._signals.op_finished.connect(self._on_op_finished)
        self._signals.op_failed.connect(self._on_op_failed)
        self._signals.preconditions_ready.connect(self._on_preconditions_ready)
        self._signals.runner_event.connect(self._on_runner_event_ui)

        self.runner = ServiceActionRunner(
            self._registry,
            on_event=self._signals.runner_event.emit,
        )
        self._init_runtime_state()
        build_service_functions_ui(self)
        self._status = ServiceStatusController(self.status_label)
        attach_service_functions_ui_ids(self)
        wire_service_functions_signals(self)
        self._refresh_adapter_label()
        self._populate_targets()
        self._populate_action_list()
        self._sync_controls()

    def _init_runtime_state(self) -> None:
        self._session_lock = threading.Lock()
        self._owned_sessions: dict[str, tuple[ProtocolSession, TransportConnection]] = {}
        self._session_leases: dict[str, int] = {}
        self._param_getters: dict[str, Callable[[], Any]] = {}
        self._visible_specs: list[ServiceActionSpec] = []
        self._selected_spec: ServiceActionSpec | None = None
        self._rendered_action_id: str | None = None
        self._rendered_spec: ServiceActionSpec | None = None
        self._last_results: dict[str, ServiceActionResult] = {}
        self._poll_paused_actions: set[str] = set()
        self._busy = False
        self._background_op_action_id: str | None = None
        self._close_pending = False
        self._closed = False
        self._last_active_flag = False
        self._poll_timer = QTimer(self)
        self._poll_timer.setSingleShot(True)
        self._poll_timer.timeout.connect(self._on_poll_timer_tick)

    def _snapshot_adapter_settings(self) -> AdapterSettings:
        return AdapterSettings(
            provider_id=self._transport_provider,
            interface=self._transport_interface,
            channel=self._channel,
            bitrate=self._bitrate,
            reset_channel=self._reset_channel,
            transport_options=dict(self._transport_options),
        )

    def sync_connection_settings(  # noqa: PLR0913
        self,
        *,
        provider_id: str,
        interface: str,
        channel: str,
        bitrate: int,
        channel_label: str = "",
        transport_options: Mapping[str, Any] | None = None,
    ) -> None:
        self._transport_provider = str(provider_id or "").strip().lower()
        self._transport_interface = str(interface or "").strip().lower()
        self._channel = str(channel or "").strip()
        self._channel_label = str(channel_label or "").strip()
        self._bitrate = int(bitrate or DEFAULT_BITRATE)
        self._transport_options = dict(transport_options or {})
        self._refresh_adapter_label()
        self._sync_controls()

    def _on_open_connection(self) -> None:
        if callable(self._on_open_connection_settings):
            self._on_open_connection_settings()

    def _set_status(self, text: str, *, tooltip: str = "") -> None:
        self._status.set_status(text, tooltip=tooltip)

    def _status_context(self, *, background_op: bool = False) -> ServiceStatusContext:
        selected_id = self._selected_spec.action_id if self._selected_spec is not None else None
        return ServiceStatusContext(
            selected_action_id=selected_id,
            busy=self._busy,
            close_pending=self._close_pending,
            background_op=background_op,
        )

    def _refresh_adapter_label(self) -> None:
        self.adapter_label.setText(
            format_adapter_label(
                has_custom_factory=self._connection_factory is not None,
                provider_id=self._transport_provider,
                interface=self._transport_interface,
                channel=self._channel,
                channel_label=self._channel_label,
            )
        )

    def _all_targets_by_id(self) -> dict[str, DiagnosticTargetSpec]:
        if self._diagnostics_registry is None:
            return {}
        return {
            t.target_id.strip().lower(): t for t in self._diagnostics_registry.diagnostic_targets()
        }

    def _populate_targets(self) -> None:
        specs = [spec for _prov, spec in self._registry.all_actions()]
        populate_target_combo(self.target_combo, specs, self._all_targets_by_id())

    def refresh_actions(self) -> None:
        if self._closed or self._busy or self.runner.has_active_actions():
            return
        self._rendered_spec = None
        self._populate_targets()
        self._populate_action_list()

    def _refresh_action_badges(self) -> None:
        refresh_action_list_badges(
            self.action_list, self._visible_specs, set(self.runner.active_action_ids())
        )

    def _populate_action_list(self) -> None:
        selected_id = self._selected_spec.action_id if self._selected_spec is not None else None
        target_id = self.target_combo.currentData()
        category = self.category_combo.currentData()
        query = self.search_edit.text().strip().lower()
        specs = [
            spec
            for _prov, spec in self._registry.all_actions(target_id=target_id, category=category)
        ]
        self._visible_specs = populate_action_list_widget(
            self.action_list, specs, set(self.runner.active_action_ids()), query
        )

        if not self._visible_specs:
            self._selected_spec = None
            self._rendered_action_id = None
            self._rendered_spec = None
            self._render_selected_spec()
            self._sync_controls()
            return
        restore_idx = 0
        if selected_id is not None:
            for idx, spec in enumerate(self._visible_specs):
                if spec.action_id == selected_id:
                    restore_idx = idx
                    break
        with QSignalBlocker(self.action_list):
            self.action_list.setCurrentRow(restore_idx)
        self._on_action_selected(restore_idx)

    def _on_action_selected(self, row: int) -> None:
        new_spec = self._visible_specs[row] if 0 <= row < len(self._visible_specs) else None
        new_id = new_spec.action_id if new_spec is not None else None
        self._selected_spec = new_spec
        if new_id != self._rendered_action_id or new_spec != self._rendered_spec:
            if new_id is not None and new_id != self._rendered_action_id:
                self._poll_paused_actions.discard(new_id)
            self._rendered_action_id = new_id
            self._rendered_spec = new_spec
            self._render_selected_spec()
        self._sync_controls()

    def _render_selected_spec(self) -> None:
        live_vals = collect_live_channel_values(getattr(self.controller, "model", None))
        spec = self._selected_spec
        last_res = self._last_results.get(spec.action_id) if spec is not None else None
        render_selected_action_detail(
            self, spec, live_vals, self._param_getters, last_result=last_res
        )

    def _collect_params(self) -> dict[str, Any]:
        return {name: getter() for name, getter in self._param_getters.items()}

    def _confirm(self, title: str, message: str) -> bool:
        if self._confirm_fn is not None:
            return bool(self._confirm_fn(title, message))
        res = QMessageBox.warning(
            self,
            title,
            message,
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.Cancel,
            QMessageBox.StandardButton.Cancel,
        )
        return res == QMessageBox.StandardButton.Yes

    def _ensure_bus_available(self) -> bool:
        return ensure_service_bus_available(self)

    def _open_target_connection(
        self,
        tgt: DiagnosticTargetSpec,
        adapter: AdapterSettings,
    ) -> TransportConnection:
        if self._connection_factory is not None:
            return self._connection_factory(tgt)
        if self._transport_registry is None or not adapter.provider_id:
            raise ProtocolError("No transport adapter configured (open Connection...)")
        prov = self._transport_registry.get(adapter.provider_id)
        cfg = build_target_transport_config(
            tgt,
            provider_id=adapter.provider_id,
            interface=adapter.interface,
            channel=adapter.channel,
            bitrate=adapter.bitrate,
            reset_channel=adapter.reset_channel,
            transport_options=adapter.transport_options,
        )
        conn = prov.open(cfg)
        if not getattr(conn, "is_open", False):
            conn.open()
        return conn

    def _resolve_or_open_session(
        self,
        target_id: str,
        adapter: AdapterSettings,
    ) -> ProtocolSession:
        tid_key = target_id.strip().lower()
        existing_ctrl = find_active_controller_session(self.controller, tid_key)
        if isinstance(existing_ctrl, ProtocolSession):
            return existing_ctrl

        stale: tuple[ProtocolSession, TransportConnection] | None = None
        with self._session_lock:
            existing = self._owned_sessions.get(tid_key)
            if existing is not None:
                if _session_is_open(existing[0]) and not _session_is_listen_only(existing[0]):
                    return existing[0]
                stale = self._owned_sessions.pop(tid_key, None)
        if stale is not None:
            for obj in stale:
                with contextlib.suppress(Exception):
                    obj.close()

        tgt = self._all_targets_by_id().get(tid_key)
        if tgt is None:
            raise ProtocolError(f"No diagnostic target definition registered for {target_id!r}")
        if self._protocol_registry is None:
            raise ProtocolError("No protocol registry configured")

        conn = self._open_target_connection(tgt, adapter)
        try:
            proto_prov = self._protocol_registry.get(tgt.protocol_id)
            sess = proto_prov.create_session(conn, **dict(tgt.protocol_options or {}))
            if not getattr(sess, "is_open", False):
                sess.open()
        except Exception:
            with contextlib.suppress(Exception):
                conn.close()
            raise

        with self._session_lock:
            self._owned_sessions[tid_key] = (sess, conn)
        return sess

    @contextlib.contextmanager
    def _lease_target_session(self, target_id: str) -> Generator[None]:
        tid_key = target_id.strip().lower()
        with self._session_lock:
            self._session_leases[tid_key] = self._session_leases.get(tid_key, 0) + 1
        try:
            yield
        finally:
            with self._session_lock:
                rem = self._session_leases.get(tid_key, 1) - 1
                if rem <= 0:
                    self._session_leases.pop(tid_key, None)
                else:
                    self._session_leases[tid_key] = rem

    def _close_unused_owned_sessions(self) -> None:
        in_flight = self.runner.in_flight_target_ids()
        with self._session_lock:
            stale = [
                k
                for k in self._owned_sessions
                if k not in in_flight and self._session_leases.get(k, 0) <= 0
            ]
            to_close = [self._owned_sessions.pop(k) for k in stale]
        for sess, conn in to_close:
            for obj in (sess, conn):
                with contextlib.suppress(Exception):
                    obj.close()

    def _notify_active_changed(self) -> None:
        active = (not self._closed) and (self._busy or self.runner.has_active_actions())
        if active != self._last_active_flag:
            self._last_active_flag = active
            if self._on_active_changed is not None:
                self._on_active_changed(active)

    def _sync_poll_timer(self) -> None:
        if self._closed or self._close_pending or self._busy:
            self._poll_timer.stop()
            return
        spec = self._selected_spec
        active_ids = set(self.runner.active_action_ids())
        if (
            spec is not None
            and spec.supports_poll
            and spec.action_id in active_ids
            and spec.action_id not in self._poll_paused_actions
        ):
            interval_ms = max(200, int(spec.poll_interval_s * 1000))
            if not self._poll_timer.isActive() or self._poll_timer.interval() != interval_ms:
                self._poll_timer.start(interval_ms)
        else:
            self._poll_timer.stop()

    def _sync_controls(self) -> None:
        spec = self._selected_spec
        active_ids = set(self.runner.active_action_ids())
        is_selected_active = spec is not None and spec.action_id in active_ids
        idle = not self._busy and not self._close_pending
        self.connection_btn.setEnabled(idle and not active_ids)
        self.target_combo.setEnabled(idle)
        self.category_combo.setEnabled(idle)
        self.search_edit.setEnabled(idle)
        self.action_list.setEnabled(idle)
        self.check_btn.setEnabled(spec is not None and idle)
        self.start_btn.setEnabled(spec is not None and idle and not is_selected_active)
        self.update_btn.setEnabled(
            spec is not None and spec.supports_update and is_selected_active and idle
        )
        self.poll_btn.setEnabled(
            spec is not None and spec.supports_poll and is_selected_active and idle
        )
        self.stop_btn.setEnabled(is_selected_active and idle)
        self.stop_all_btn.setEnabled(bool(active_ids) and idle)
        self._sync_poll_timer()
        self._notify_active_changed()

    def _run_worker(
        self,
        op_name: str,
        fn: Callable[[], object],
        *,
        background_action_id: str | None = None,
    ) -> None:
        self._background_op_action_id = background_action_id
        self._busy = True
        self._sync_controls()

        def _worker() -> None:
            try:
                res = fn()
                self._signals.op_finished.emit(op_name, res)
            except Exception as exc:  # noqa: BLE001
                u_msg, tech = format_diagnostic_error(exc, action=op_name)
                if isinstance(exc, ServiceActionPreconditionError):
                    self._signals.preconditions_ready.emit(op_name, exc.results)
                self._signals.op_failed.emit(op_name, u_msg, tech)

        threading.Thread(target=_worker, name=f"svc-fn-{op_name}", daemon=True).start()

    def _on_poll_timer_tick(self) -> None:
        if self._closed or self._busy or self._close_pending:
            return
        spec = self._selected_spec
        if (
            spec is not None
            and spec.supports_poll
            and spec.action_id in set(self.runner.active_action_ids())
            and spec.action_id not in self._poll_paused_actions
        ):
            self.on_poll_action(from_timer=True)

    def on_check_preconditions(self) -> None:
        spec = self._selected_spec
        if spec is None or self._busy or self._closed:
            return
        live_vals = collect_live_channel_values(getattr(self.controller, "model", None))
        if not self._ensure_bus_available():
            return
        adapter = self._snapshot_adapter_settings()

        def _work() -> tuple[ServiceActionPreconditionResult, ...]:
            try:
                with self._lease_target_session(spec.target_id):
                    sess = self._resolve_or_open_session(spec.target_id, adapter)
                    return self.runner.check_preconditions(
                        sess, spec.action_id, live_values=live_vals
                    )
            finally:
                self._close_unused_owned_sessions()

        self._set_status(f"Checking preconditions for {spec.name}...")
        self._run_worker("check_preconditions", _work)

    def _is_closing(self) -> bool:
        return self._closed or self._close_pending

    def on_start_action(self) -> None:
        spec = self._selected_spec
        if spec is None or self._busy or self._is_closing():
            return
        try:
            params = spec.validate_params(self._collect_params())
        except (ValueError, ServiceActionError) as exc:
            self._set_status(f"Invalid parameter: {exc}")
            return

        confirmed = False
        if spec.requires_confirmation or spec.commits_nvm:
            if not self._confirm(f"Confirm {spec.name}", build_start_confirmation_text(spec)):
                return
            confirmed = True
        if self._is_closing():
            return

        live_vals = collect_live_channel_values(getattr(self.controller, "model", None))
        if not self._ensure_bus_available() or self._is_closing():
            return
        self._poll_paused_actions.discard(spec.action_id)
        adapter = self._snapshot_adapter_settings()
        start_epoch = self.runner.cancel_epoch

        def _work() -> ServiceActionResult:
            try:
                if self._is_closing() or self.runner.cancel_epoch != start_epoch:
                    raise ServiceActionError(
                        f"Service action {spec.action_id!r} cancelled before execution"
                    )
                with self._lease_target_session(spec.target_id):
                    sess = self._resolve_or_open_session(spec.target_id, adapter)
                    if self._is_closing() or self.runner.cancel_epoch != start_epoch:
                        raise ServiceActionError(
                            f"Service action {spec.action_id!r} cancelled before execution"
                        )
                    return self.runner.start(
                        sess,
                        spec.action_id,
                        params,
                        confirmed=confirmed,
                        live_values=live_vals,
                        expected_cancel_epoch=start_epoch,
                    )
            finally:
                self._close_unused_owned_sessions()

        self._set_status(f"Running {spec.name}...")
        self._run_worker("start", _work)

    def on_update_action(self) -> None:
        spec = self._selected_spec
        if spec is None or self._busy or self._is_closing():
            return
        try:
            params = spec.validate_params(self._collect_params())
        except (ValueError, ServiceActionError) as exc:
            self._set_status(f"Invalid parameter: {exc}")
            return
        if spec.commits_nvm:
            if not self._confirm(
                f"Confirm Update: {spec.name}", build_update_confirmation_text(spec)
            ):
                return
            if self._is_closing():
                return
        self._poll_paused_actions.discard(spec.action_id)

        def _work() -> ServiceActionResult:
            try:
                with self._lease_target_session(spec.target_id):
                    return self.runner.update(spec.action_id, params)
            finally:
                self._close_unused_owned_sessions()

        self._set_status(f"Updating {spec.name}...")
        self._run_worker("update", _work)

    def on_poll_action(self, *, from_timer: bool = False) -> None:
        spec = self._selected_spec
        if spec is None or self._busy or self._closed or not spec.supports_poll:
            return
        if not from_timer:
            self._poll_paused_actions.discard(spec.action_id)
            self._set_status(f"Polling {spec.name}...")

        def _work() -> ServiceActionResult:
            try:
                with self._lease_target_session(spec.target_id):
                    return self.runner.poll(spec.action_id)
            finally:
                self._close_unused_owned_sessions()

        bg_id = spec.action_id if from_timer else None
        self._run_worker("poll", _work, background_action_id=bg_id)

    def on_stop_action(self) -> None:
        spec = self._selected_spec
        if spec is None or self._busy or self._closed:
            return

        def _work() -> ServiceActionResult:
            try:
                with self._lease_target_session(spec.target_id):
                    return self.runner.stop(spec.action_id, reason="operator")
            finally:
                self._close_unused_owned_sessions()

        self._set_status(f"Stopping {spec.name}...")
        self._run_worker("stop", _work)

    def on_stop_all(self) -> None:
        if self._busy or self._closed:
            return

        def _work() -> object:
            try:
                return self.runner.stop_all(reason="operator_stop_all")
            finally:
                self._close_unused_owned_sessions()

        self._set_status("Stopping all active service functions...")
        self._run_worker("stop_all", _work)

    def _on_preconditions_ready(self, _op: str, results: object) -> None:
        if not self._closed and isinstance(results, tuple):
            populate_preconditions_table(
                self.preconditions_table, results, label=self.preconditions_label
            )

    def _finish_pending_close_if_ready(self) -> None:
        if not self._close_pending or self._closed or self._busy:
            return
        if self.runner.active_action_ids():
            self.on_stop_all()
            return
        if self.runner.has_active_actions():
            return
        self._close_pending = False
        self._teardown_on_close()
        super().reject()

    def _record_result(self, res: ServiceActionResult) -> None:
        self._last_results[res.action_id] = res
        if self._selected_spec is not None and self._selected_spec.action_id == res.action_id:
            populate_values_table(self.values_table, res)

    def _on_runner_event_ui(self, event: object) -> None:
        if self._closed or not isinstance(event, ServiceActionEvent):
            return
        self._status.apply_runner_event(
            event,
            self._status_context(background_op=self._background_op_action_id == event.action_id),
        )
        if event.result is not None:
            self._record_result(event.result)
        if event.status in _TERMINAL_STATUSES:
            self._poll_paused_actions.discard(event.action_id)
            self._refresh_action_badges()
            self._sync_controls()
            if not self._busy:
                with self._session_lock:
                    has_owned = bool(self._owned_sessions)
                if has_owned:
                    threading.Thread(
                        target=self._close_unused_owned_sessions,
                        name="svc-fn-session-cleanup",
                        daemon=True,
                    ).start()
                self._finish_pending_close_if_ready()
        else:
            self._notify_active_changed()

    def _on_op_finished(self, op_name: str, payload: object) -> None:
        if self._closed:
            return
        bg_action_id = self._background_op_action_id
        self._background_op_action_id = None
        self._busy = False
        if op_name == "check_preconditions" and isinstance(payload, tuple):
            populate_preconditions_table(
                self.preconditions_table, payload, label=self.preconditions_label
            )
            self._status.apply_preconditions_status(payload)
        elif isinstance(payload, ServiceActionResult):
            self._record_result(payload)
            ctx = self._status_context(background_op=bg_action_id == payload.action_id)
            self._status.apply_op_result(op_name, payload, ctx)
        else:
            self._set_status(f"{op_name} completed")
        self._refresh_action_badges()
        self._sync_controls()
        self._finish_pending_close_if_ready()

    def _on_op_failed(self, op_name: str, user_msg: str, tech_detail: str) -> None:
        if self._closed:
            return
        self._background_op_action_id = None
        self._busy = False
        if op_name == "poll" and self._selected_spec is not None:
            self._poll_paused_actions.add(self._selected_spec.action_id)
        self._set_status(user_msg, tooltip=tech_detail)
        self._refresh_action_badges()
        self._sync_controls()
        self._finish_pending_close_if_ready()

    def _teardown_on_close(self) -> None:
        if self._closed:
            return
        self._closed = True
        self._background_op_action_id = None
        self._poll_timer.stop()
        for sig, slot in (
            (self._signals.op_finished, self._on_op_finished),
            (self._signals.op_failed, self._on_op_failed),
            (self._signals.preconditions_ready, self._on_preconditions_ready),
            (self._signals.runner_event, self._on_runner_event_ui),
        ):
            with contextlib.suppress(RuntimeError, TypeError):
                sig.disconnect(slot)
        self._close_unused_owned_sessions()
        self._notify_active_changed()

    def _request_safe_close(self) -> bool:
        if self._closed:
            return True
        if self.runner.has_active_actions() or self._busy:
            self._close_pending = True
            self._poll_timer.stop()
            self.runner.cancel_pending_starts()
            self._set_status("Returning ECU control before closing...")
            self._sync_controls()
            if not self._busy:
                self.on_stop_all()
            return False
        self._teardown_on_close()
        return True

    def reject(self) -> None:
        if not self._request_safe_close():
            return
        super().reject()

    def closeEvent(self, event: QCloseEvent) -> None:
        if not self._request_safe_close():
            event.ignore()
            return
        super().closeEvent(event)
