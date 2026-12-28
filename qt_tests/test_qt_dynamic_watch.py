"""Offscreen PySide6 tests for PR 2 (#86): DynamicWatchDialog, dock tree, pill, and reload."""

from __future__ import annotations

import tempfile
import threading
import time
import unittest
from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING, Any

from nulz_telemetry import (
    ChannelDef,
    DynamicBinding,
    DynamicSignalCatalog,
    DynamicSignalDef,
    DynamicWatchCapabilities,
    DynamicWatchPlan,
    DynamicWatchPreset,
    DynamicWatchStatus,
    LinearCodec,
    pack_dynamic_groups,
)
from PySide6.QtCore import Qt
from PySide6.QtWidgets import QApplication

from nulz.controller import DashboardController
from nulz.diagnostics import DiagnosticTargetSpec
from nulz.plugins import create_plugin_host
from nulz.plugins.api import (
    DiagnosticsExtensionProvider,
    DynamicWatchProfileOption,
    ProtocolProvider,
)
from nulz.protocols.base import (
    ProtocolCapabilities,
    ProtocolParameter,
    ProtocolSample,
    ProtocolSession,
)
from nulz.qt_ui.dialogs.dynamic_watch_dialog import DynamicWatchDialog
from nulz.qt_ui.dialogs.protocol_info_dialog import ProtocolInfoDialog
from nulz.qt_ui.shell import DashboardMainWindow
from nulz.sources import ControlMailbox
from nulz.transport.base import (
    TransportCapabilities,
    TransportConfig,
    TransportConnection,
    TransportProvider,
)
from qt_tests._qt_workbench_helpers import ensure_qt_app, make_plan

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence


def _isolated_host():
    return create_plugin_host(include_entry_points=False, plugin_dirs=())


def _qt_watch_catalog() -> DynamicSignalCatalog:
    return DynamicSignalCatalog(
        catalog_id="qt_ecu.sample",
        ecu_families=("qt_ecu",),
        rom_ids=("QTROM1",),
        signals=(
            DynamicSignalDef(
                channel=ChannelDef(
                    key="watch:qt_rpm", label="QT RAM RPM", group="Engine", unit="rpm", digits=0
                ),
                binding=DynamicBinding(kind="ram", address=0xFFFF8100, width=2),
                codec=LinearCodec(factor=12.5, offset=0.0),
                read_safety="safe",
            ),
            DynamicSignalDef(
                channel=ChannelDef(
                    key="watch:qt_load", label="QT RAM Load", group="Engine", unit="g/rev", digits=2
                ),
                binding=DynamicBinding(kind="ram", address=0xFFFF8104, width=2),
                codec=LinearCodec(factor=0.01, offset=0.0),
                read_safety="candidate",
            ),
            DynamicSignalDef(
                channel=ChannelDef(
                    key="watch:qt_restricted",
                    label="QT Restricted Reg",
                    group="Debug",
                    unit="",
                    digits=0,
                ),
                binding=DynamicBinding(kind="ram", address=0xFFFF8108, width=2),
                codec=LinearCodec(factor=1.0, offset=0.0),
                read_safety="restricted",
            ),
        ),
        presets=(
            DynamicWatchPreset(
                preset_id="starter",
                name="Starter Pair",
                signal_keys=("watch:qt_rpm", "watch:qt_load"),
                default_divider=2,
            ),
        ),
    )


class _QtCanWatchProvider:
    provider_id = "qt.can_watch"
    display_name = "QT CAN Watch"
    transport_mode = "can"

    def __init__(self, *, require_manual_profile: bool = False) -> None:
        self._require_manual_profile = require_manual_profile
        self._catalog = _qt_watch_catalog()
        self.plan_calls = 0
        self._active_plan: DynamicWatchPlan | None = None

    def list_ecu_profiles(self) -> tuple[DynamicWatchProfileOption, ...]:
        return (
            DynamicWatchProfileOption(
                profile_id="qtrom1",
                display_name="QT Manual Profile",
                ecu_identity={"rom_id": "QTROM1"},
            ),
        )

    def capabilities(self) -> DynamicWatchCapabilities:
        return DynamicWatchCapabilities(
            supported_binding_kinds=frozenset({"ram"}),
            max_groups=4,
            max_bytes_per_group=7,
            allowed_widths=(1, 2, 4),
            allowed_dividers=(1, 2, 4),
            base_rate_hz=97.6,
            address_range=(0xFFFF0000, 0xFFFFBFFF),
        )

    def catalog_for(
        self, ecu_identity: Mapping[str, Any] | None = None
    ) -> DynamicSignalCatalog | None:
        if self._require_manual_profile and (
            ecu_identity is None or ecu_identity.get("rom_id") != "QTROM1"
        ):
            return None
        return self._catalog

    def plan(self, signals: Sequence[DynamicSignalDef], *, divider: int = 1) -> DynamicWatchPlan:
        self.plan_calls += 1
        return pack_dynamic_groups(signals, self.capabilities(), divider=divider, generation=1)

    def apply(self, connection: object, plan: DynamicWatchPlan) -> DynamicWatchStatus:
        send_batch = getattr(connection, "send_batch", None)
        assert callable(send_batch)
        if not send_batch(0x6FF, (b"\x11\x01\x00\x00\x00\x00\x00\x00",), spacing_s=0.025):
            raise RuntimeError("CAN TX rejected")
        self._active_plan = plan
        return self.status()

    def clear(self, connection: object) -> DynamicWatchStatus:
        del connection
        self._active_plan = None
        return self.status()

    def status(self) -> DynamicWatchStatus:
        if self._active_plan is None:
            return DynamicWatchStatus(active=False)
        return DynamicWatchStatus(
            active=True,
            confirmed=True,
            generation=1,
            group_count=len(self._active_plan.groups),
            signal_keys=self._active_plan.signal_keys,
            effective_hz=self._active_plan.estimated_rate_hz,
        )


class _QtProtoWatchProvider:
    provider_id = "qt.proto_watch"
    display_name = "QT Protocol Watch"
    transport_mode = "protocol"
    protocol_ids = ("qt_proto",)

    def __init__(self) -> None:
        self._catalog = _qt_watch_catalog()
        self._active_plan: DynamicWatchPlan | None = None

    def capabilities(self) -> DynamicWatchCapabilities:
        return DynamicWatchCapabilities(
            supported_binding_kinds=frozenset({"ram"}),
            max_groups=1,
            max_bytes_per_group=62,
            allowed_widths=(1, 2, 4),
            allowed_dividers=(1,),
            address_range=(0xFFFF0000, 0xFFFFBFFF),
        )

    def catalog_for(
        self, ecu_identity: Mapping[str, Any] | None = None
    ) -> DynamicSignalCatalog | None:
        del ecu_identity
        return self._catalog

    def plan(self, signals: Sequence[DynamicSignalDef], *, divider: int = 1) -> DynamicWatchPlan:
        return pack_dynamic_groups(signals, self.capabilities(), divider=divider, generation=1)

    def apply(self, connection: object, plan: DynamicWatchPlan) -> DynamicWatchStatus:
        del connection
        self._active_plan = plan
        return self.status()

    def clear(self, connection: object) -> DynamicWatchStatus:
        del connection
        self._active_plan = None
        return self.status()

    def status(self) -> DynamicWatchStatus:
        if self._active_plan is None:
            return DynamicWatchStatus(active=False)
        return DynamicWatchStatus(
            active=True,
            confirmed=True,
            generation=1,
            group_count=1,
            signal_keys=self._active_plan.signal_keys,
        )


class _FakeConn(TransportConnection):
    def __init__(self, cfg: TransportConfig) -> None:
        super().__init__(cfg)
        self._open = False

    def open(self) -> None:
        self._open = True

    def close(self) -> None:
        self._open = False

    @property
    def is_open(self) -> bool:
        return self._open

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


class _FakeTransportProvider(TransportProvider):
    provider_id = "mock-can"
    display_name = "Mock CAN"
    capabilities = TransportCapabilities(can_frames=True, isotp_native=True)

    def supported_interfaces(self) -> tuple[str, ...]:
        return ("can",)

    def live_can_interfaces(self) -> tuple[str, ...]:
        return ("can",)

    def open(self, config: TransportConfig) -> TransportConnection:
        c = _FakeConn(config)
        c.open()
        return c


class _QtMockProtoSession(ProtocolSession):
    protocol_id = "qt_proto"

    def available_parameters(self) -> tuple[ProtocolParameter, ...]:
        return (
            ProtocolParameter(
                key="qt:rpm", param_id="rpm", label="RPM", unit="rpm", group="Engine", digits=0
            ),
        )

    def poll_once(self, *, timeout_s: float = 0.5) -> ProtocolSample:
        del timeout_s
        return ProtocolSample(
            protocol_id=self.protocol_id, timestamp=time.monotonic(), values={"qt:rpm": 850.0}
        )


class _QtMockProtoProvider(ProtocolProvider):
    protocol_id = "qt_proto"
    display_name = "QT Proto"
    capabilities = ProtocolCapabilities(live_polling=True)

    def create_session(self, connection: TransportConnection, **options: Any) -> ProtocolSession:
        del options
        return _QtMockProtoSession(connection)


class _QtMockDiagProvider(DiagnosticsExtensionProvider):
    provider_id = "qt.diag"

    def __init__(self, targets: Sequence[DiagnosticTargetSpec]) -> None:
        self._targets = tuple(targets)

    def diagnostic_targets(self) -> Sequence[DiagnosticTargetSpec]:
        return self._targets


class QtDynamicWatchTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.app = ensure_qt_app()

    def _wait_qt(self, pred: Any, timeout: float = 2.0) -> bool:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            self.app.processEvents()
            if pred():
                return True
            time.sleep(0.01)
        self.app.processEvents()
        return bool(pred())

    def test_dynamic_watch_dialog_manual_profile_preset_restricted_cta_and_persistence(
        self,
    ) -> None:
        host = _isolated_host()
        can_prov = _QtCanWatchProvider(require_manual_profile=True)
        proto_prov = _QtProtoWatchProvider()
        tgt = DiagnosticTargetSpec(
            target_id="qt.proto.ecu",
            name="QT Proto ECU",
            protocol_id="qt_proto",
            transport_hint="can",
            supports_live_polling=True,
        )
        host.transports.register(_FakeTransportProvider())
        host.protocols.register(_QtMockProtoProvider())
        host.diagnostics.register(_QtMockDiagProvider((tgt,)))
        host.dynamic_watch.register(can_prov)
        host.dynamic_watch.register(proto_prov)

        with tempfile.TemporaryDirectory() as td:
            ctrl = DashboardController(settings_path=Path(td) / "s.json", plugin_host=host)
            stop_ev = threading.Event()
            worker = threading.Thread(target=lambda: stop_ev.wait(5.0), daemon=True)
            worker.start()
            try:
                ctrl.worker = worker
                ctrl.control_requests = ControlMailbox(capacity=64)
                ctrl.source_state = "connected"
                ctrl.control_active = True
                ctrl.pcan_listen_only = False

                confirm_calls: list[str] = []
                allow_restricted = [False]
                cta_clicked: list[str] = []

                dlg = DynamicWatchDialog(
                    ctrl,
                    on_connect_protocol_target=lambda t: (
                        cta_clicked.append(t.target_id),
                        False,
                    )[1],
                    confirm_fn=lambda title, _msg: (
                        confirm_calls.append(title),
                        allow_restricted[0],
                    )[1],
                )
                try:
                    # 1. Auto-selected CAN provider; unknown layout banner visible until manual.
                    self.assertIs(dlg.current_provider(), can_prov)
                    self.assertFalse(dlg.banner_frame.isHidden())
                    self.assertIn("unknown ecu layout", dlg.banner_label.text().lower())
                    self.assertEqual(dlg.table.rowCount(), 0)

                    # Pick manual profile -> catalog loads, banner hides.
                    dlg.profile_combo.setCurrentIndex(1)
                    self.assertTrue(dlg.banner_frame.isHidden())
                    self.assertEqual(dlg.table.rowCount(), 3)

                    # 2. Apply preset computes pure budget preview without calling provider.plan()!
                    dlg.apply_preset_btn.click()
                    self.assertEqual(can_prov.plan_calls, 0)
                    self.assertIn("2 signal(s)", dlg.budget_label.text())
                    self.assertEqual(dlg.current_divider(), 2)
                    self.assertTrue(dlg.apply_btn.isEnabled())

                    # 3. Check restricted signal: cancelled confirmation blocks Apply.
                    restr_row = next(
                        r
                        for r in range(dlg.table.rowCount())
                        if (cell := dlg.table.item(r, 0)) is not None
                        and cell.data(Qt.ItemDataRole.UserRole) == "watch:qt_restricted"
                    )
                    safety_cell = dlg.table.item(restr_row, 4)
                    chk_cell = dlg.table.item(restr_row, 0)
                    assert safety_cell is not None and chk_cell is not None
                    self.assertEqual(safety_cell.text(), "Restricted")
                    chk_cell.setCheckState(Qt.CheckState.Checked)
                    dlg.apply_btn.click()
                    self.assertEqual(len(confirm_calls), 1)
                    self.assertFalse(ctrl.watch_manager.snapshot().active)

                    # Approve restricted signal -> background worker applies watch & persists keys.
                    allow_restricted[0] = True
                    dlg.apply_btn.click()
                    self.assertTrue(self._wait_qt(lambda: not dlg._worker_busy))
                    self.assertTrue(ctrl.watch_manager.snapshot().active)
                    self.assertEqual(ctrl.watch_manager.snapshot().signal_count, 3)
                    self.assertIn("qt.can_watch", ctrl.settings.dynamic_watch_selections)

                    # 4. Clear Watch in background clears active watch.
                    dlg.clear_watch_btn.click()
                    self.assertTrue(self._wait_qt(lambda: not dlg._worker_busy))
                    self.assertFalse(ctrl.watch_manager.snapshot().active)

                    # 5. Switch to protocol provider without active session -> CTA shown.
                    proto_idx = next(
                        i
                        for i in range(dlg.provider_combo.count())
                        if dlg.provider_combo.itemData(i) is proto_prov
                    )
                    dlg.provider_combo.setCurrentIndex(proto_idx)
                    self.assertFalse(dlg.cta_btn.isHidden())
                    self.assertIn("QT Proto ECU", dlg.cta_btn.text())
                    dlg.cta_btn.click()
                    self.assertEqual(cta_clicked, ["qt.proto.ecu"])
                finally:
                    dlg.close()

                # 6. Reopening restores saved selection without auto-transmitting.
                can_prov._require_manual_profile = False
                can_prov.plan_calls = 0
                dlg2 = DynamicWatchDialog(ctrl)
                try:
                    self.assertEqual(len(dlg2.selected_signals()), 3)
                    self.assertEqual(dlg2.current_divider(), 2)
                    self.assertEqual(can_prov.plan_calls, 0)
                    self.assertFalse(ctrl.watch_manager.snapshot().active)
                finally:
                    dlg2.close()
            finally:
                stop_ev.set()
                worker.join(timeout=1.0)
                ctrl.close(timeout=2.0)

    def test_shell_watch_pill_dock_group_preservation_protocol_info_and_reload(self) -> None:
        host = _isolated_host()
        can_prov = _QtCanWatchProvider()
        host.dynamic_watch.register(can_prov)

        with tempfile.TemporaryDirectory() as td:
            plan = make_plan(Path(td) / "settings.json")
            ctrl = DashboardController(settings_path=plan.settings, plugin_host=host)
            win = DashboardMainWindow(plan, controller=ctrl, plugin_host=host)
            stop_ev = threading.Event()
            worker = threading.Thread(target=lambda: stop_ev.wait(5.0), daemon=True)
            worker.start()
            try:
                # 1. Dynamic Watch button visible in Channels dock & Tools menu enabled.
                win._sync_menu_states(force=True)
                self.assertFalse(win.channel_dock.dynamic_watch_btn.isHidden())
                self.assertTrue(win.menu_actions["tools.dynamic_watch"].isEnabled())
                self.assertTrue(win.watch_pill_btn.isHidden())

                # 2. Collapse "Engine" in ChannelCatalogDock and verify rebuild preserves it.
                win.channel_dock.set_catalog(ctrl.catalog)
                eng_item = next(
                    item
                    for i in range(win.channel_dock.tree.topLevelItemCount())
                    if (item := win.channel_dock.tree.topLevelItem(i)) is not None
                    and item.text(0).startswith("Engine ")
                )
                eng_item.setExpanded(False)

                # Apply CAN watch -> "Dynamic Watch" auto-expands, "Engine" stays collapsed,
                # pill shows "Watch: 2 ch" and stays TextBesideIcon under icon_only toolbar mode.
                ctrl.worker = worker
                ctrl.control_requests = ControlMailbox(capacity=64)
                ctrl.source_state = "connected"
                ctrl.control_active = True
                ctrl.pcan_listen_only = False
                cat = ctrl.watch_manager.catalog_for(can_prov.provider_id)
                assert cat is not None
                ctrl.watch_manager.apply(can_prov.provider_id, cat.signals[:2], divider=2)
                win._on_dynamic_watch_changed()

                self.assertFalse(win.watch_pill_btn.isHidden())
                self.assertEqual(win.watch_pill_btn.text(), "Watch: 2 ch")
                win.set_toolbar_button_style("icon_only")
                self.assertEqual(
                    win.watch_pill_btn.toolButtonStyle(),
                    Qt.ToolButtonStyle.ToolButtonTextBesideIcon,
                )

                top_items: dict[str, bool] = {}
                for i in range(win.channel_dock.tree.topLevelItemCount()):
                    item = win.channel_dock.tree.topLevelItem(i)
                    if item is not None:
                        top_items[item.text(0).split(" (", 1)[0]] = item.isExpanded()
                self.assertTrue(top_items.get("Dynamic Watch", False))
                self.assertFalse(top_items.get("Engine", True))

                # 3. ProtocolInfoDialog includes Dynamic Watch row.
                pinfo = ProtocolInfoDialog(ctrl, channel="mock0", ack=True, bitrate=500_000)
                try:
                    rows: dict[str, str] = {}
                    for r in range(pinfo.table.rowCount()):
                        c0 = pinfo.table.item(r, 0)
                        c1 = pinfo.table.item(r, 1)
                        if c0 is not None and c1 is not None:
                            rows[c0.text()] = c1.text()
                    self.assertIn("Dynamic Watch", rows)
                    self.assertIn("2 ch", rows["Dynamic Watch"])
                finally:
                    pinfo.close()

                # 4. Unregistering provider + live reload hides dock button & pill, disables menu.
                host.dynamic_watch.unregister(can_prov.provider_id)
                ctrl.on_plugins_reloaded()
                win._on_dynamic_watch_changed()
                self.assertTrue(win.watch_pill_btn.isHidden())
                self.assertTrue(win.channel_dock.dynamic_watch_btn.isHidden())
                self.assertFalse(win.menu_actions["tools.dynamic_watch"].isEnabled())
            finally:
                stop_ev.set()
                worker.join(timeout=1.0)
                win.close()
                ctrl.close(timeout=2.0)

    def test_manual_profile_restores_selection_active_profile_clear_warn_and_force_close(
        self,
    ) -> None:
        host = _isolated_host()
        clear_warn = [False]
        apply_entered = threading.Event()
        release_apply = threading.Event()

        class _ManualCanWatch(_QtCanWatchProvider):
            block_apply = False

            def apply(self, connection: object, plan: DynamicWatchPlan) -> DynamicWatchStatus:
                if self.block_apply:
                    apply_entered.set()
                    release_apply.wait(timeout=3.0)
                return super().apply(connection, plan)

            def clear(self, connection: object) -> DynamicWatchStatus:
                st = super().clear(connection)
                if clear_warn[0]:
                    return DynamicWatchStatus(active=False, last_error="bus timeout")
                return st

        can_prov = _ManualCanWatch(require_manual_profile=True)
        host.dynamic_watch.register(can_prov)

        with tempfile.TemporaryDirectory() as td:
            ctrl = DashboardController(settings_path=Path(td) / "settings.json", plugin_host=host)
            stop_ev = threading.Event()
            worker = threading.Thread(target=lambda: stop_ev.wait(5.0), daemon=True)
            worker.start()
            try:
                ctrl.worker = worker
                ctrl.control_requests = ControlMailbox(capacity=64)
                ctrl.source_state = "connected"
                ctrl.control_active = True
                ctrl.pcan_listen_only = False
                ctrl.settings = replace(
                    ctrl.settings,
                    dynamic_watch_selections={
                        "qt.can_watch": {
                            "signal_keys": ["watch:qt_rpm", "watch:qt_load"],
                            "divider": 2,
                        }
                    },
                )

                # 1. Selecting a manual profile after empty auto-detect restores saved selection.
                dlg = DynamicWatchDialog(ctrl)
                try:
                    self.assertEqual(len(dlg.selected_signals()), 0)
                    dlg.profile_combo.setCurrentIndex(1)
                    self.assertEqual(
                        {s.key for s in dlg.selected_signals()},
                        {"watch:qt_rpm", "watch:qt_load"},
                    )
                    self.assertEqual(dlg.current_divider(), 2)

                    # Apply with manual profile.
                    dlg.apply_btn.click()
                    self.assertTrue(self._wait_qt(lambda: not dlg._worker_busy))
                    self.assertTrue(ctrl.watch_manager.snapshot().active)
                finally:
                    dlg.close()

                # 2. Reopening auto-selects active manual profile and shows clear warning text.
                dlg2 = DynamicWatchDialog(ctrl)
                try:
                    self.assertEqual(dlg2.profile_combo.currentIndex(), 1)
                    self.assertEqual(len(dlg2.selected_signals()), 2)
                    clear_warn[0] = True
                    dlg2.clear_watch_btn.click()
                    self.assertTrue(self._wait_qt(lambda: not dlg2._worker_busy))
                    self.assertIn("bus timeout", dlg2.status_label.text())
                finally:
                    dlg2.close()

                # 3. Force-close + deleteLater during background apply never raises RuntimeError.
                can_prov.block_apply = True
                dlg3 = DynamicWatchDialog(ctrl)
                dlg3.profile_combo.setCurrentIndex(1)
                dlg3.apply_btn.click()
                self.assertTrue(apply_entered.wait(timeout=2.0))
                dlg3._close_after_worker = True
                dlg3.close()
                dlg3.deleteLater()
                QApplication.processEvents()
                bg_thread = dlg3._worker_thread
                release_apply.set()
                if bg_thread is not None:
                    bg_thread.join(timeout=2.0)
                QApplication.processEvents()
            finally:
                stop_ev.set()
                worker.join(timeout=1.0)
                ctrl.close(timeout=2.0)


if __name__ == "__main__":
    unittest.main()
