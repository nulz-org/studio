"""Toolkit-free tests for Plugin API v1.1 ServiceActionProvider and ServiceActionRunner."""

from __future__ import annotations

import os
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest
from nulz_studio_sdk import (
    PLUGIN_API_VERSION,
    PluginContext,
    PluginHost,
    PluginManifest,
    ServiceActionConfirmationError,
    ServiceActionConflictError,
    ServiceActionError,
    ServiceActionEvent,
    ServiceActionParamChoice,
    ServiceActionParamSpec,
    ServiceActionPrecondition,
    ServiceActionPreconditionError,
    ServiceActionProvider,
    ServiceActionRegistry,
    ServiceActionResult,
    ServiceActionRunner,
    ServiceActionSafetyError,
    ServiceActionSpec,
    parse_api_version,
    verify_plugin_contract,
)

from nulz._updater_types import InstallSafetyState, check_install_safety
from nulz.mcp.bridge import CanTxApprovalDecision, CanTxConfirmationRequest, CanTxGate
from nulz.protocols.base import ProtocolParameter, ProtocolSample, ProtocolSession
from nulz.service_actions import build_can_tx_gate_adapter
from nulz.transport.base import TransportConfig, TransportConnection

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence


class _DummyConn(TransportConnection):
    def __init__(self, *, listen_only: bool = False) -> None:
        cfg = TransportConfig(
            provider_id="mock",
            interface="virtual",
            channel="vcan0",
            bitrate=500_000,
            listen_only=listen_only,
        )
        super().__init__(cfg)
        self._open = True

    def open(self) -> None:
        self._open = True

    def close(self) -> None:
        self._open = False

    def send_frame(
        self,
        can_id: int,
        data: bytes,
        *,
        is_extended_id: bool = False,
        is_remote_frame: bool = False,
        timeout_s: float = 0.1,
    ) -> None:
        del can_id, data, is_extended_id, is_remote_frame, timeout_s

    def recv_frame(self, timeout_s: float = 0.05) -> None:
        del timeout_s


class _DummySession(ProtocolSession):
    protocol_id = "mock.diag"

    def __init__(self, conn: _DummyConn) -> None:
        super().__init__(conn)
        self._open = True
        self.keepalive_calls = 0

    def open(self) -> None:
        self._open = True

    def close(self) -> None:
        self._open = False

    def available_parameters(self) -> tuple[ProtocolParameter, ...]:
        return ()

    def poll_once(self, *, timeout_s: float = 1.0) -> ProtocolSample:
        del timeout_s
        return ProtocolSample(timestamp=0.0, protocol_id=self.protocol_id, values={})

    def tester_present(self, *, suppress_response: bool = False, timeout_s: float = 0.5) -> None:
        del suppress_response, timeout_s
        self.keepalive_calls += 1


class _MockServiceActionProvider(ServiceActionProvider):
    provider_id = "acme.diag.service_actions"
    display_name = "Acme Mock Service Actions"

    def __init__(self, *, fail_on_start: bool = False, fail_on_stop_id: str = "") -> None:
        self.fail_on_start = fail_on_start
        self.fail_on_stop_id = fail_on_stop_id
        self.started: list[tuple[str, dict[str, Any]]] = []
        self.updated: list[tuple[str, dict[str, Any]]] = []
        self.stopped: list[str] = []
        self.polled: list[str] = []
        self._specs: tuple[ServiceActionSpec, ...] = (
            ServiceActionSpec(
                action_id="acme.fan_duty",
                name="Cooling Fan Override",
                category="active_test",
                target_id="acme.ecm",
                mutex_group="cooling",
                parameters=(
                    ServiceActionParamSpec(
                        name="duty",
                        label="Fan Duty",
                        kind="int",
                        default=50,
                        min_value=0,
                        max_value=100,
                        unit="%",
                    ),
                ),
                preconditions=(
                    ServiceActionPrecondition(
                        precondition_id="ect_ready",
                        label="Coolant Temp >= 60 C",
                        channel_key="ect_c",
                        min_value=60.0,
                        blocking=True,
                    ),
                ),
                requires_confirmation=True,
                requires_keepalive=True,
                keepalive_interval_s=0.03,
                supports_update=True,
                supports_poll=True,
            ),
            ServiceActionSpec(
                action_id="acme.fan_relay",
                name="Cooling Fan Relay",
                category="active_test",
                target_id="acme.ecm",
                mutex_group="cooling",
                parameters=(
                    ServiceActionParamSpec(
                        name="stage",
                        label="Stage",
                        kind="enum",
                        default="low",
                        choices=(
                            ServiceActionParamChoice("low", "Low"),
                            ServiceActionParamChoice("high", "High"),
                        ),
                    ),
                ),
                requires_confirmation=False,
            ),
            ServiceActionSpec(
                action_id="acme.nvm_learn",
                name="Idle Learn Reset",
                category="work_support",
                target_id="acme.ecm",
                exclusive_target=True,
                commits_nvm=True,
                requires_confirmation=True,
                safety_warning="Modifies stored idle adaptation in NVM.",
                parameters=(
                    ServiceActionParamSpec(
                        name="vin",
                        label="VIN",
                        kind="string",
                        default="TEST0000000000001",
                        min_length=17,
                        max_length=17,
                    ),
                ),
            ),
        )

    def actions(self) -> Sequence[ServiceActionSpec]:
        return self._specs

    def start_action(
        self,
        session: ProtocolSession,
        action_id: str,
        params: Mapping[str, Any],
        *,
        confirmed: bool = False,
        timeout_s: float | None = None,
    ) -> ServiceActionResult:
        del session, confirmed, timeout_s
        self.started.append((action_id, dict(params)))
        if self.fail_on_start:
            raise RuntimeError("ECU rejected request")
        if action_id == "acme.nvm_learn":
            return ServiceActionResult(
                action_id=action_id,
                status="completed",
                message="stored",
                values={"vin": params["vin"]},
                completed=True,
            )
        return ServiceActionResult(
            action_id=action_id,
            status="running",
            message="override active",
            values=dict(params),
            completed=False,
        )

    def update_action(
        self,
        session: ProtocolSession,
        action_id: str,
        params: Mapping[str, Any],
        *,
        timeout_s: float | None = None,
    ) -> ServiceActionResult:
        del session, timeout_s
        self.updated.append((action_id, dict(params)))
        return ServiceActionResult(
            action_id=action_id,
            status="running",
            message="updated",
            values=dict(params),
            completed=False,
        )

    def poll_action(
        self,
        session: ProtocolSession,
        action_id: str,
        *,
        timeout_s: float | None = None,
    ) -> ServiceActionResult:
        del session, timeout_s
        self.polled.append(action_id)
        return ServiceActionResult(
            action_id=action_id,
            status="completed",
            message="finished",
            completed=True,
        )

    def stop_action(
        self,
        session: ProtocolSession,
        action_id: str,
        *,
        timeout_s: float | None = None,
    ) -> ServiceActionResult:
        del session, timeout_s
        self.stopped.append(action_id)
        if action_id == self.fail_on_stop_id:
            raise RuntimeError("stop transport hiccup")
        return ServiceActionResult(
            action_id=action_id,
            status="stopped",
            message="control returned",
            completed=True,
        )


def test_runner_gates_listen_only_confirmation_params_and_preconditions() -> None:
    prov = _MockServiceActionProvider()
    reg = ServiceActionRegistry([prov])
    runner = ServiceActionRunner(reg)

    ro_sess = _DummySession(_DummyConn(listen_only=True))
    with pytest.raises(ServiceActionSafetyError, match="listen-only"):
        runner.start(
            ro_sess, "acme.fan_duty", {"duty": 60}, confirmed=True, live_values={"ect_c": 85}
        )
    assert prov.stopped == []

    tx_sess = _DummySession(_DummyConn(listen_only=False))
    with pytest.raises(ServiceActionConfirmationError):
        runner.start(
            tx_sess, "acme.fan_duty", {"duty": 60}, confirmed=False, live_values={"ect_c": 85}
        )
    assert prov.stopped == []

    with pytest.raises(ServiceActionError, match="exceeds maximum"):
        runner.start(
            tx_sess, "acme.fan_duty", {"duty": 150}, confirmed=True, live_values={"ect_c": 85}
        )
    assert prov.stopped == []

    with pytest.raises(ServiceActionPreconditionError) as exc_info:
        runner.start(
            tx_sess, "acme.fan_duty", {"duty": 60}, confirmed=True, live_values={"ect_c": 35}
        )
    assert len(exc_info.value.results) == 1
    assert not exc_info.value.results[0].passed
    assert prov.stopped == []


def test_runner_mutex_keepalive_update_and_context_cleanup() -> None:
    prov = _MockServiceActionProvider()
    reg = ServiceActionRegistry([prov])
    events: list[ServiceActionEvent] = []
    sess = _DummySession(_DummyConn(listen_only=False))

    with ServiceActionRunner(reg, on_event=events.append) as runner:
        res = runner.start(
            sess,
            "acme.fan_duty",
            {"duty": 75},
            confirmed=True,
            live_values={"ect_c": 88.0},
        )
        assert res.status == "running"
        assert runner.active_action_ids() == ("acme.fan_duty",)

        # Wait briefly for keepalive thread to fire at least once.
        deadline = time.monotonic() + 0.5
        while sess.keepalive_calls < 1 and time.monotonic() < deadline:
            time.sleep(0.01)
        assert sess.keepalive_calls >= 1

        # Mutex conflict with same group and exclusive target.
        with pytest.raises(ServiceActionConflictError, match="mutex group"):
            runner.start(sess, "acme.fan_relay", {"stage": "high"}, confirmed=True)
        with pytest.raises(ServiceActionConflictError, match="exclusive"):
            runner.start(sess, "acme.nvm_learn", {}, confirmed=True)

        upd = runner.update("acme.fan_duty", {"duty": 90})
        assert upd.values["duty"] == 90
        assert prov.updated == [("acme.fan_duty", {"duty": 90})]

    # Exiting context manager must stop active test and return control to ECU.
    assert prov.stopped == ["acme.fan_duty"]
    assert not runner.has_active_actions()
    assert any(ev.status == "stopped" for ev in events)


def test_runner_cleans_up_on_start_error_and_disconnect() -> None:
    prov = _MockServiceActionProvider(fail_on_start=True)
    runner = ServiceActionRunner(ServiceActionRegistry([prov]))
    sess = _DummySession(_DummyConn(listen_only=False))

    with pytest.raises(RuntimeError, match="ECU rejected"):
        runner.start(sess, "acme.fan_duty", {"duty": 50}, confirmed=True, live_values={"ect_c": 80})
    assert prov.stopped == ["acme.fan_duty"]

    # Disconnect stops active actions gracefully even when stop_action raises on one.
    prov2 = _MockServiceActionProvider(fail_on_stop_id="acme.fan_duty")
    runner2 = ServiceActionRunner(ServiceActionRegistry([prov2]))
    runner2.start(sess, "acme.fan_duty", {"duty": 40}, confirmed=True, live_values={"ect_c": 80})
    outcomes = runner2.on_transport_disconnect()
    assert len(outcomes) == 1
    assert isinstance(outcomes[0][1], RuntimeError)
    assert not runner2.has_active_actions()


def test_can_tx_gate_adapter_forbids_session_grant_on_confirmed_or_nvm_actions() -> None:
    gate = CanTxGate()
    seen_requests: list[CanTxConfirmationRequest] = []

    def _confirmer(req: CanTxConfirmationRequest) -> CanTxApprovalDecision:
        seen_requests.append(req)
        return CanTxApprovalDecision(decision="approve_once", note="operator ok")

    tx_gate = build_can_tx_gate_adapter(gate, _confirmer, interface="virtual", bitrate=500_000)
    prov = _MockServiceActionProvider()
    runner = ServiceActionRunner(ServiceActionRegistry([prov]), tx_gate=tx_gate)
    sess = _DummySession(_DummyConn(listen_only=False))

    res = runner.start(sess, "acme.nvm_learn", {}, confirmed=True)
    assert res.completed is True
    assert len(seen_requests) == 1
    assert seen_requests[0].allow_session_grant is False

    # Denied gate blocks execution before start_action.
    deny_gate = build_can_tx_gate_adapter(
        gate,
        lambda _r: CanTxApprovalDecision(decision="deny", note="operator cancelled"),
    )
    runner_deny = ServiceActionRunner(ServiceActionRegistry([prov]), tx_gate=deny_gate)
    with pytest.raises(ServiceActionSafetyError, match="operator cancelled"):
        runner_deny.start(sess, "acme.nvm_learn", {}, confirmed=True)


def test_plugin_host_and_verify_contract_api_compat() -> None:
    major, minor = parse_api_version(PLUGIN_API_VERSION)
    future_api = f"{major}.{minor + 1}"

    class _V10Plugin:
        manifest = PluginManifest(
            plugin_id="acme.v10.compat",
            name="Acme V10 Plugin",
            version="1.0.0",
            api_version="1.0",
            capabilities=(),
        )

        def register_core(self, ctx: PluginContext) -> None:
            del ctx

    class _V11Plugin:
        manifest = PluginManifest(
            plugin_id="acme.v11.services",
            name="Acme V11 Services",
            version="1.1.0",
            api_version=PLUGIN_API_VERSION,
            capabilities=("service_action",),
        )

        def register_core(self, ctx: PluginContext) -> None:
            ctx.register_service_action(_MockServiceActionProvider())

    class _FuturePlugin:
        manifest = PluginManifest(
            plugin_id="acme.future.compat",
            name="Acme Future Compat",
            version=f"{future_api}.0",
            api_version=future_api,
            capabilities=(),
        )

        def register_core(self, ctx: PluginContext) -> None:
            del ctx

    rep10 = verify_plugin_contract(_V10Plugin())
    assert rep10.passed, rep10.issues
    rep11 = verify_plugin_contract(_V11Plugin())
    assert rep11.passed, rep11.issues
    assert "service_action" in rep11.owned_capabilities
    rep_future = verify_plugin_contract(_FuturePlugin())
    assert not rep_future.passed
    assert any(issue.code == "api_incompatible" for issue in rep_future.issues)

    # Install safety state blocks updates while service action is active.
    reasons = check_install_safety(InstallSafetyState(service_action_active=True))
    assert any("service function" in r.lower() for r in reasons)

    # PluginHost register + unload cleans up service_actions without leak.
    host = PluginHost()
    host.register_builtin(_V11Plugin())
    host.load_core(include_entry_points=False)
    assert len(host.service_actions.providers()) == 1
    assert host.unload_plugin("acme.v11.services") is True
    assert len(host.service_actions.providers()) == 0
    assert threading.active_count() >= 1


def test_runner_toctou_cancel_inflight_stop_event_and_update_serialization() -> None:
    started_gate = threading.Event()
    release_start = threading.Event()
    stop_called = threading.Event()

    class _SlowStartProvider(_MockServiceActionProvider):
        def start_action(
            self,
            session: ProtocolSession,
            action_id: str,
            params: Mapping[str, Any],
            *,
            confirmed: bool = False,
            timeout_s: float | None = None,
        ) -> ServiceActionResult:
            started_gate.set()
            release_start.wait(timeout=2.0)
            return super().start_action(
                session, action_id, params, confirmed=confirmed, timeout_s=timeout_s
            )

        def stop_action(
            self,
            session: ProtocolSession,
            action_id: str,
            *,
            timeout_s: float | None = None,
        ) -> ServiceActionResult:
            stop_called.set()
            return super().stop_action(session, action_id, timeout_s=timeout_s)

    prov = _SlowStartProvider()
    events: list[ServiceActionEvent] = []
    runner = ServiceActionRunner(ServiceActionRegistry([prov]), on_event=events.append)
    sess = _DummySession(_DummyConn(listen_only=False))
    errors: list[Exception] = []

    def _run() -> None:
        try:
            runner.start(
                sess, "acme.fan_duty", {"duty": 50}, confirmed=True, live_values={"ect_c": 85}
            )
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)

    th = threading.Thread(target=_run)
    th.start()
    assert started_gate.wait(timeout=2.0)

    # Concurrent exclusive start on same target must be rejected while first start is in-flight.
    with pytest.raises(ServiceActionConflictError):
        runner.start(sess, "acme.nvm_learn", {}, confirmed=True)

    # Disconnect while start_action() is still running cancels commit and calls stop_action().
    runner.on_transport_disconnect()
    release_start.set()
    th.join(timeout=2.0)

    assert len(errors) == 1
    assert isinstance(errors[0], ServiceActionError)
    assert stop_called.is_set()
    assert not runner.has_active_actions()
    assert any(ev.status == "cancelled" for ev in events)

    # Stop failure still emits a terminal event (cancelled on disconnect:*, failed otherwise).
    fail_events: list[ServiceActionEvent] = []
    prov_fail = _MockServiceActionProvider(fail_on_stop_id="acme.fan_duty")
    runner_fail = ServiceActionRunner(
        ServiceActionRegistry([prov_fail]), on_event=fail_events.append
    )
    runner_fail.start(
        sess, "acme.fan_duty", {"duty": 40}, confirmed=True, live_values={"ect_c": 85}
    )
    with pytest.raises(RuntimeError, match="stop transport hiccup"):
        runner_fail.stop("acme.fan_duty", reason="disconnect:bus_lost")
    assert any(
        ev.status == "cancelled" and "stop transport hiccup" in ev.message for ev in fail_events
    )


def test_collect_live_channel_values_on_real_telemetry_model_and_isotp_config() -> None:
    from nulz.diagnostics import DiagnosticTargetSpec, build_target_transport_config
    from nulz.model import TelemetryModel
    from nulz.service_actions import collect_live_channel_values

    model = TelemetryModel()
    model.set_value("rpm", 2400.0)
    model.set_value("coolant", 88.5)
    model.set_protocol_value("vehicle_speed_kmh", 0.0)
    model.set_value("gear_label", "N")
    snap = collect_live_channel_values(model)
    assert snap["rpm"] == pytest.approx(2400.0)
    assert snap["engine_rpm"] == pytest.approx(2400.0)
    assert snap["coolant"] == pytest.approx(88.5)
    assert snap["coolant_temp_c"] == pytest.approx(88.5)
    assert snap["vehicle_speed_kmh"] == pytest.approx(0.0)
    assert snap["gear_label"] == "N"

    tgt = DiagnosticTargetSpec(
        target_id="acme.tcm",
        name="Acme TCM",
        protocol_id="uds",
        transport_hint="can",
        protocol_options={"tx_id": 0x7E1, "rx_id": 0x7E9},
    )
    cfg = build_target_transport_config(
        tgt,
        provider_id="j2534",
        interface="iso15765",
        channel="0",
        bitrate=500_000,
    )
    assert cfg.protocol == "iso15765"
    assert cfg.options["isotp_tx_id"] == 0x7E1
    assert cfg.options["isotp_rx_id"] == 0x7E9


def test_runner_per_session_lock_slots_cancel_and_catalog_api_v10_defaults() -> None:
    from nulz.controller import DashboardController
    from nulz.mcp.bridge import (
        CanTxConfirmationRequest,
        HeadlessWorkbenchBridge,
        bus_exclusive_block_reason,
    )
    from nulz.plugins.catalog_models import (
        CatalogEntry,
        PluginInstallMeta,
        PluginReleaseInfo,
        _parse_catalog_payload,
    )

    # 1. Catalog models default plugin api_version to "1.0" (not host "1.1").
    assert CatalogEntry(plugin_id="acme.p", name="Acme").api_version == "1.0"
    assert PluginInstallMeta(plugin_id="acme.p", version="1.0.0").api_version == "1.0"
    assert (
        PluginInstallMeta.from_dict({"plugin_id": "acme.p", "version": "1.0.0"}).api_version
        == "1.0"
    )
    assert (
        PluginReleaseInfo(
            plugin_id="acme.p",
            github_repo="acme/p",
            tag_name="v1.0.0",
            version="1.0.0",
            asset_name="p.zip",
            asset_url="https://example.invalid/p.zip",
            asset_size=1,
            checksums_name="SHA256SUMS.txt",
            checksums_url="https://example.invalid/SHA256SUMS.txt",
        ).api_version
        == "1.0"
    )
    parsed = _parse_catalog_payload(
        {
            "schema_version": "1.0",
            "plugins": [{"plugin_id": "acme.p", "name": "Acme"}],
        }
    )
    assert parsed[0].api_version == "1.0"

    # 2. Bridge exclusivity guard blocks CAN TX when service action is active and revokes grants.
    ctrl = DashboardController()
    bridge = HeadlessWorkbenchBridge(ctrl)
    assert bus_exclusive_block_reason(bridge) is None
    bridge.set_service_action_active(True)
    assert bus_exclusive_block_reason(bridge) == "Blocked while a service function is active."
    req = CanTxConfirmationRequest(
        kind="send_frames",
        action="test",
        rationale="test",
        interface="can0",
        bitrate=500_000,
        ack_mode=True,
    )
    assert bridge.confirm_can_tx(req).decision == "deny"
    bridge.set_service_action_active(False)
    assert bus_exclusive_block_reason(bridge) is None
    bridge.close()

    # 3. Per-session lock works on __slots__ sessions and serializes keepalive/poll.
    from types import SimpleNamespace

    class _SlotsSession:
        __slots__ = ("connection", "is_open", "protocol_id")

        def __init__(self) -> None:
            self.connection = SimpleNamespace(
                is_open=True, config=SimpleNamespace(listen_only=False)
            )
            self.is_open = True
            self.protocol_id = "mock"

    in_io = 0
    max_concurrent = 0
    io_guard = threading.Lock()
    ka_tick = threading.Event()

    class _ConcurrentProvider(ServiceActionProvider):
        provider_id = "acme.concurrent"
        display_name = "Concurrent"

        def actions(self) -> tuple[ServiceActionSpec, ...]:
            return (
                ServiceActionSpec(
                    action_id="acme.rt",
                    name="Routine",
                    category="routine",
                    target_id="acme.ecm",
                    requires_confirmation=False,
                    requires_keepalive=True,
                    keepalive_interval_s=0.05,
                    supports_poll=True,
                ),
            )

        def _track(self, delay_s: float = 0.01) -> None:
            nonlocal in_io, max_concurrent
            with io_guard:
                in_io += 1
                max_concurrent = max(max_concurrent, in_io)
            try:
                time.sleep(delay_s)
            finally:
                with io_guard:
                    in_io -= 1

        def start_action(
            self,
            session: ProtocolSession,
            action_id: str,
            params: Mapping[str, Any],
            *,
            confirmed: bool = False,
            timeout_s: float | None = None,
        ) -> ServiceActionResult:
            del session, params, confirmed, timeout_s
            self._track()
            return ServiceActionResult(action_id=action_id, status="running", completed=False)

        def keepalive(
            self,
            session: ProtocolSession,
            action_id: str,
            *,
            timeout_s: float | None = None,
        ) -> None:
            del session, action_id, timeout_s
            self._track(0.02)
            ka_tick.set()

        def poll_action(
            self,
            session: ProtocolSession,
            action_id: str,
            *,
            timeout_s: float | None = None,
        ) -> ServiceActionResult:
            del session, timeout_s
            self._track(0.02)
            return ServiceActionResult(action_id=action_id, status="completed", completed=True)

        def stop_action(
            self,
            session: ProtocolSession,
            action_id: str,
            *,
            timeout_s: float | None = None,
        ) -> ServiceActionResult:
            del session, timeout_s
            self._track()
            return ServiceActionResult(action_id=action_id, status="stopped", completed=True)

    slots_sess: Any = _SlotsSession()
    runner = ServiceActionRunner(ServiceActionRegistry([_ConcurrentProvider()]))
    runner.start(slots_sess, "acme.rt")
    assert "acme.ecm" in runner.in_flight_target_ids()
    assert ka_tick.wait(1.0)
    res = runner.poll("acme.rt")
    assert res.completed is True
    assert max_concurrent == 1
    assert runner.in_flight_target_ids() == frozenset()
    runner.cancel_pending_starts()


def test_runner_stop_all_waits_for_peer_stopping_expected_epoch_and_update_tx_gate() -> None:
    gate_decisions: list[tuple[bool, str]] = [(True, ""), (False, "escalation blocked")]
    stop_entered = threading.Event()
    release_stop = threading.Event()

    class _GateAndSlowStopProvider(ServiceActionProvider):
        provider_id = "acme.gate"
        display_name = "Gate"

        def actions(self) -> tuple[ServiceActionSpec, ...]:
            return (
                ServiceActionSpec(
                    action_id="acme.ws",
                    name="Work Support",
                    category="work_support",
                    target_id="acme.ecm",
                    requires_confirmation=False,
                    supports_update=True,
                ),
            )

        def start_action(
            self,
            session: ProtocolSession,
            action_id: str,
            params: Mapping[str, Any],
            *,
            confirmed: bool = False,
            timeout_s: float | None = None,
        ) -> ServiceActionResult:
            del session, params, confirmed, timeout_s
            return ServiceActionResult(action_id=action_id, status="running", completed=False)

        def update_action(
            self,
            session: ProtocolSession,
            action_id: str,
            params: Mapping[str, Any],
            *,
            timeout_s: float | None = None,
        ) -> ServiceActionResult:
            del session, params, timeout_s
            return ServiceActionResult(action_id=action_id, status="running", completed=False)

        def stop_action(
            self,
            session: ProtocolSession,
            action_id: str,
            *,
            timeout_s: float | None = None,
        ) -> ServiceActionResult:
            del session, timeout_s
            stop_entered.set()
            release_stop.wait(2.0)
            return ServiceActionResult(action_id=action_id, status="stopped", completed=True)

    sess = _DummySession(_DummyConn(listen_only=False))
    runner = ServiceActionRunner(
        ServiceActionRegistry([_GateAndSlowStopProvider()]),
        tx_gate=lambda _s, _p: gate_decisions.pop(0),
    )
    stale_epoch = runner.cancel_epoch
    runner.cancel_pending_starts()
    with pytest.raises(ServiceActionError, match="cancelled before execution"):
        runner.start(sess, "acme.ws", expected_cancel_epoch=stale_epoch)
    assert len(gate_decisions) == 1  # start validated gate, then rejected on stale epoch
    gate_decisions.insert(0, (True, ""))

    runner.start(sess, "acme.ws", expected_cancel_epoch=runner.cancel_epoch)
    with pytest.raises(ServiceActionSafetyError, match="escalation blocked"):
        runner.update("acme.ws", {})

    peer = threading.Thread(target=runner.stop, args=("acme.ws",), daemon=True)
    peer.start()
    assert stop_entered.wait(1.0)
    threading.Timer(0.05, release_stop.set).start()
    runner.stop_all(timeout_s=2.0)
    peer.join(timeout=1.0)
    assert runner.has_active_actions() is False


def _run_fresh_import_snippet(code: str) -> subprocess.CompletedProcess[str]:
    repo_root = Path(__file__).resolve().parents[1]
    env = dict(os.environ)
    existing_pythonpath = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = (
        f"{repo_root}{os.pathsep}{existing_pythonpath}" if existing_pythonpath else str(repo_root)
    )
    return subprocess.run(
        [sys.executable, "-c", code],
        cwd=repo_root,
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )


@pytest.mark.parametrize(
    ("first_module", "second_module", "expect_mcp_absent_after_first"),
    [
        ("nulz.service_actions", "nulz.mcp", True),
        ("nulz.mcp", "nulz.service_actions", False),
        ("nulz.service_actions", "nulz.mcp.bridge", True),
        ("nulz.mcp.bridge", "nulz.service_actions", False),
        ("nulz.mcp.tools_service_actions", "nulz.service_actions", False),
    ],
)
def test_fresh_subprocess_import_order_service_actions_and_mcp(
    first_module: str,
    second_module: str,
    expect_mcp_absent_after_first: bool,
) -> None:
    lines = [
        "import importlib, sys",
        f"m1 = importlib.import_module({first_module!r})",
    ]
    if expect_mcp_absent_after_first:
        lines.append(
            f"assert 'nulz.mcp' not in sys.modules, {first_module!r} + ' eagerly imported nulz.mcp'"
        )
    lines.extend(
        [
            f"m2 = importlib.import_module({second_module!r})",
            "import nulz.mcp, nulz.service_actions",
            "assert callable(nulz.service_actions.collect_live_channel_values)",
            "assert callable(nulz.service_actions.build_can_tx_gate_adapter)",
            "assert hasattr(nulz.mcp, 'DashboardMcpServer')",
            "assert m1 is not None and m2 is not None",
        ]
    )
    result = _run_fresh_import_snippet("\n".join(lines))
    assert result.returncode == 0, (
        f"Fresh import failed for {first_module} -> {second_module}:\n"
        f"stdout:\n{result.stdout}\nstderr:\n{result.stderr}"
    )


def test_fresh_subprocess_build_can_tx_gate_adapter_lazily_imports_bridge() -> None:
    code = """
import sys
from nulz.service_actions import ServiceActionSpec, build_can_tx_gate_adapter

assert "nulz.mcp" not in sys.modules
seen = []

class _FakeGate:
    def evaluate(self, req, confirmer):
        seen.append((req, confirmer))
        return True, "approved", False

adapter = build_can_tx_gate_adapter(_FakeGate(), None, interface="virtual", bitrate=500_000)
spec = ServiceActionSpec(
    action_id="acme.check",
    name="Check",
    category="routine",
    target_id="acme.ecm",
    requires_confirmation=True,
)
approved, detail = adapter(spec, {"mode": 1})
assert approved is True
assert detail == "approved"
assert len(seen) == 1
from nulz.mcp.bridge import CanTxConfirmationRequest
assert isinstance(seen[0][0], CanTxConfirmationRequest)
assert seen[0][0].action == "service_action:acme.check"
assert seen[0][0].allow_session_grant is False
"""
    result = _run_fresh_import_snippet(code)
    assert result.returncode == 0, f"stdout:\n{result.stdout}\nstderr:\n{result.stderr}"
