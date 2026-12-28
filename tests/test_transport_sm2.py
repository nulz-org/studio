"""Offline toolkit-free unit tests for native Scanmatik 2 / 2 Pro (Sm2Transport)."""

from __future__ import annotations

import itertools
import tempfile
import threading
import time
import types
from dataclasses import dataclass
from pathlib import Path
from typing import Any, cast

import nulz_sm2
import pytest

from nulz import package_macos, package_windows, settings, sources
from nulz.diagnostics import BUILTIN_OBD2_TARGET
from nulz.flashing.helpers import _probe_battery_voltage, _probe_live_vbat
from nulz.formats import trc as peak_trc
from nulz.inbox import Inbox, Origin
from nulz.mcp.tools_can import _execute_can_connect, _ValidatedConnectParams
from nulz.mcp.tools_diagnostics_runtime import _build_adapter_info, _build_target_transport_config
from nulz.model import FrameClock
from nulz.plugins.builtins import create_plugin_host
from nulz.plugins.flashers.uds_flash import UdsFlashConfig, UdsFlashProvider
from nulz.protocols.base import IsoTpRequestClient, NegativeResponseError, ProtocolError
from nulz.raw_log import BusRecording
from nulz.transport import (
    Sm2Connection,
    Sm2Transport,
    TransportConfig,
    TransportError,
    TransportRegistry,
    default_transport_registry,
)
from nulz.transport import sm2_defs as sm2_defs_mod
from nulz.transport.isotp import IsoTpError, IsoTpTimeoutError
from nulz.transport.sm2 import parse_sm2_can_pins, parse_sm2_channel, parse_sm2_kline_pins


@dataclass
class _FakeUsbDev:
    bus: int | None
    address: int | None
    idVendor: int = 0x20A2  # noqa: N815
    idProduct: int = 0x0001  # noqa: N815


class _FakeIsoTpChannel:
    def __init__(
        self,
        *,
        bus_idx: int,
        tx_id: int,
        rx_id: int,
        is_extended_id: bool,
        mode: str,
        rx_pdus: list[bytes],
    ) -> None:
        self.bus_idx = bus_idx
        self.tx_id = tx_id
        self.rx_id = rx_id
        self.is_extended_id = is_extended_id
        self.mode = mode
        self.sent_pdus: list[bytes] = []
        self.rx_pdus = rx_pdus
        self.flush_calls = 0
        self.fail_next_send: Exception | None = None
        self.fail_next_recv: Exception | None = None

    def flush(self) -> None:
        self.flush_calls += 1

    def send_pdu(self, pdu: bytes, *, timeout_s: float = 2.0) -> None:
        del timeout_s
        if self.fail_next_send is not None:
            exc = self.fail_next_send
            self.fail_next_send = None
            raise exc
        self.sent_pdus.append(bytes(pdu))

    def recv_pdu(self, *, timeout_s: float = 2.0) -> bytes:
        del timeout_s
        if self.fail_next_recv is not None:
            exc = self.fail_next_recv
            self.fail_next_recv = None
            raise exc
        if not self.rx_pdus:
            raise nulz_sm2.Sm2TimeoutError(f"ISO-TP RX timeout on 0x{self.rx_id:X}")
        return self.rx_pdus.pop(0)

    def request(self, pdu: bytes, *, timeout_s: float = 2.0) -> bytes:
        self.send_pdu(pdu, timeout_s=timeout_s)
        if self.mode == "sync_0b":
            return self.recv_pdu(timeout_s=timeout_s)
        req_sid = pdu[0]
        while True:
            resp = self.recv_pdu(timeout_s=timeout_s)
            if len(resp) >= 3 and resp[0] == 0x7F and resp[1] == req_sid and resp[2] == 0x78:
                continue
            return resp


class _FakeKLineChannel:
    def __init__(self, *, no_checksum: bool = False) -> None:
        self.no_checksum = no_checksum
        self.sent: list[bytes] = []
        self.rx_queue: list[bytes] = []
        self.flush_calls = 0
        self.fast_init_calls: list[bytes] = []
        self.five_baud_calls: list[tuple[int, Any]] = []
        self.fast_init_reply: bytes = b"\x83\xf1\x10\xc1\xe9\x8f"
        self.five_baud_reply = nulz_sm2.FiveBaudResult(kb1=0xE9, kb2=0x8F, detected_baudrate=10_400)

    def flush(self) -> None:
        self.flush_calls += 1
        self.rx_queue.clear()

    def send(self, payload: bytes, *, timeout_s: float = 2.0) -> None:
        del timeout_s
        self.sent.append(bytes(payload))

    def recv(self, *, timeout_s: float = 1.0) -> bytes:
        del timeout_s
        if not self.rx_queue:
            raise nulz_sm2.Sm2TimeoutError("K-Line RX timeout")
        return self.rx_queue.pop(0)

    def fast_init(self, tx_msg: bytes, *, timeout_s: float = 5.0) -> bytes:
        del timeout_s
        self.fast_init_calls.append(bytes(tx_msg))
        return self.fast_init_reply

    def five_baud_init(
        self, target_address: int, *, flags: Any = None, timeout_s: float = 5.0
    ) -> nulz_sm2.FiveBaudResult:
        del timeout_s
        self.five_baud_calls.append((int(target_address), flags))
        return self.five_baud_reply


class _FakeSm2Device:
    def __init__(self) -> None:
        self.configure_can_calls: list[dict[str, Any]] = []
        self.open_isotp_calls: list[dict[str, Any]] = []
        self.configure_kline_calls: list[dict[str, Any]] = []
        self.sent_can: list[tuple[int, list[Any]]] = []
        self.rx_can_batches: list[list[Any]] = []
        self.piggyback_rx: list[Any] = []
        self.isotp_rx_pdus: list[bytes] = []
        self.isotp_channels: list[_FakeIsoTpChannel] = []
        self.kline_channel: _FakeKLineChannel | None = None
        self.vbatt_v: float = 12.64
        self.vprog_v: float = 0.0
        self.vprog_calls: list[tuple[int, int]] = []
        self.disable_vprog_calls: list[int | None] = []
        self.clear_fifo_calls: list[int] = []
        self.disable_can_calls: list[int] = []
        self.termination_calls: list[bool] = []
        self.disable_kline_calls: int = 0
        self.closed: bool = False
        self.close_count: int = 0
        self.fail_on_vbatt: Exception | None = None
        self.fail_on_configure_can: Exception | None = None
        self.fail_on_configure_kline: Exception | None = None
        self.fail_on_vprog: Exception | None = None

    def configure_can(self, **kwargs: Any) -> int:
        self.configure_can_calls.append(dict(kwargs))
        if self.fail_on_configure_can is not None:
            raise self.fail_on_configure_can
        pins = kwargs.get("pins", (6, 14))
        return 0 if pins in ((6, 14), (1, 0)) else 1

    def disable_can(self, bus_idx: int) -> None:
        self.disable_can_calls.append(int(bus_idx))

    def set_can_termination(self, *, enabled: bool) -> None:
        self.termination_calls.append(bool(enabled))

    def recv_can_frames(
        self,
        bus_idx: int,
        *,
        max_frames: int = 256,
        timeout_s: float = 0.2,
    ) -> list[Any]:
        del bus_idx, max_frames, timeout_s
        if self.rx_can_batches:
            return self.rx_can_batches.pop(0)
        return []

    def send_can_frames(
        self,
        bus_idx: int,
        frames: list[Any],
        *,
        timeout_s: float = 1.0,
    ) -> list[Any]:
        del timeout_s
        self.sent_can.append((int(bus_idx), list(frames)))
        rx = list(self.piggyback_rx)
        self.piggyback_rx.clear()
        return rx

    def open_isotp(self, **kwargs: Any) -> _FakeIsoTpChannel:
        self.open_isotp_calls.append(dict(kwargs))
        pins = kwargs.get("pins", (6, 14))
        bus_idx = 0 if pins in ((6, 14), (1, 0)) else 1
        ch = _FakeIsoTpChannel(
            bus_idx=bus_idx,
            tx_id=int(kwargs["tx_id"]),
            rx_id=int(kwargs["rx_id"]),
            is_extended_id=bool(kwargs.get("is_extended_id", False)),
            mode=str(kwargs.get("mode", "j2534_hw_fc")),
            rx_pdus=self.isotp_rx_pdus,
        )
        self.isotp_channels.append(ch)
        return ch

    def configure_kline(self, **kwargs: Any) -> _FakeKLineChannel:
        self.configure_kline_calls.append(dict(kwargs))
        if self.fail_on_configure_kline is not None:
            exc = self.fail_on_configure_kline
            self.fail_on_configure_kline = None
            raise exc
        if self.kline_channel is None:
            self.kline_channel = _FakeKLineChannel(no_checksum=bool(kwargs.get("no_checksum")))
        else:
            self.kline_channel.no_checksum = bool(kwargs.get("no_checksum"))
        return self.kline_channel

    def disable_kline(self) -> None:
        self.disable_kline_calls += 1

    def clear_fifos(self, mask: int) -> None:
        self.clear_fifo_calls.append(int(mask))

    def read_vbatt(self) -> float:
        if self.fail_on_vbatt is not None:
            raise self.fail_on_vbatt
        return self.vbatt_v

    def read_prog_voltage(self) -> float:
        return self.vprog_v

    def set_programming_voltage(self, pin: int, voltage_mv: int) -> None:
        self.vprog_calls.append((int(pin), int(voltage_mv)))
        if self.fail_on_vprog is not None:
            raise self.fail_on_vprog
        self.vprog_v = voltage_mv / 1000.0 if 5000 <= voltage_mv <= 24000 else 0.0

    def disable_programming_voltage(self, pin: int | None = None) -> None:
        self.disable_vprog_calls.append(pin)
        self.vprog_v = 0.0

    def close(self) -> None:
        self.closed = True
        self.close_count += 1


def test_registry_registers_sm2_and_advertises_capabilities() -> None:
    reg = default_transport_registry()
    prov = reg.get("sm2")
    assert isinstance(prov, Sm2Transport)
    host = create_plugin_host(include_entry_points=False, include_subaru=False)
    assert isinstance(host.transports.get("sm2"), Sm2Transport)
    assert prov.provider_id == "sm2"
    assert prov.capabilities.can_frames is True
    assert prov.capabilities.raw_tx is True
    assert prov.capabilities.listen_only is True
    assert prov.capabilities.isotp_native is True
    assert prov.capabilities.kline_bytes is True
    assert prov.supported_interfaces() == ("can", "iso15765", "iso9141", "iso14230")
    assert prov.live_can_interfaces() == ("can",)
    assert prov.supports_hardware_listen_only("can") is True
    assert prov.supports_hardware_listen_only("iso15765") is False
    spec_keys = [spec.key for spec in prov.option_specs()]
    assert spec_keys == ["can_pins", "termination_120_ohm", "kline_pins"]


def test_option_and_channel_parsers() -> None:
    assert parse_sm2_can_pins(None) == (6, 14)
    assert parse_sm2_can_pins("3/11") == (3, 11)
    assert parse_sm2_can_pins("13/12") == (13, 12)
    assert parse_sm2_can_pins("12/13") == (12, 13)
    assert parse_sm2_can_pins((6, 14)) == (6, 14)
    with pytest.raises(TransportError):
        parse_sm2_can_pins("9/10")
    with pytest.raises(TransportError):
        parse_sm2_can_pins(("6", "bad"))
    with pytest.raises(TransportError):
        parse_sm2_can_pins((True, False))

    assert parse_sm2_kline_pins({}) == (7, 15, False)
    assert parse_sm2_kline_pins({"kline_pins": "7"}) == (7, 0, True)
    assert parse_sm2_kline_pins({"kline_pins": "7/15", "k_line_only": True}) == (7, 0, True)
    assert parse_sm2_kline_pins({"k_pin": 12, "l_pin": 13}) == (12, 13, False)
    with pytest.raises(TransportError):
        parse_sm2_kline_pins({"k_pin": 4})

    assert parse_sm2_channel("") == {"index": 0}
    assert parse_sm2_channel("0") == {"index": 0}
    assert parse_sm2_channel("20:5") == {"bus": 20, "address": 5}
    assert parse_sm2_channel("usb:20:5") == {"bus": 20, "address": 5}
    assert parse_sm2_channel("A12345") == {"serial": "A12345"}
    assert parse_sm2_channel("12345") == {"serial": "12345"}
    with pytest.raises(TransportError):
        parse_sm2_channel("bad:addr")


def test_passive_discovery_and_graceful_unavailable(monkeypatch: pytest.MonkeyPatch) -> None:
    prov = Sm2Transport(
        discover_fn=lambda: [_FakeUsbDev(bus=20, address=5), _FakeUsbDev(bus=None, address=None)]
    )
    found = prov.discover()
    assert len(found) == 2
    assert found[0].provider_id == "sm2"
    assert found[0].interface == "can"
    assert found[0].channel == "20:5"
    assert found[0].label == "sm2: Scanmatik 2 / 2 Pro (USB 20:5)"
    assert found[0].details["bus"] == 20
    assert found[0].details["address"] == 5
    assert found[1].channel == "1"
    assert found[1].label == "sm2: Scanmatik 2 / 2 Pro (#1)"

    monkeypatch.setattr(sm2_defs_mod, "_sm2_cache", None)
    unavail_prov = Sm2Transport()
    ok, detail = unavail_prov.is_available()
    assert ok is False
    assert "nulz-sm2" in detail
    assert unavail_prov.discover() == []
    with pytest.raises(TransportError, match="nulz-sm2 is not installed"):
        unavail_prov.open(TransportConfig(provider_id="sm2", interface="can", channel="0"))


def test_can_tx_rx_filters_listen_only_and_close() -> None:
    opened_args: list[dict[str, Any]] = []
    dev = _FakeSm2Device()
    dev.rx_can_batches.append(
        [
            nulz_sm2.Sm2CanFrame(
                arbitration_id=0x180,
                data=b"\x01\x02\x03\x04\x05\x06\x07\x08",
                timestamp_s=1.25,
                bus_idx=1,
            ),
            nulz_sm2.Sm2CanFrame(
                arbitration_id=0,
                data=bytes([0, int(nulz_sm2.CanStatusEventType.ISOTP_TX_DONE)]),
                is_status_event=True,
                bus_idx=1,
            ),
        ]
    )
    dev.piggyback_rx.append(
        nulz_sm2.Sm2CanFrame(
            arbitration_id=0x284,
            data=b"\xaa\xbb",
            is_extended_id=True,
            timestamp_s=1.5,
            bus_idx=1,
        )
    )

    prov = Sm2Transport(device_factory=lambda kw: (opened_args.append(kw), dev)[1])
    cfg = TransportConfig(
        provider_id="sm2",
        interface="can",
        channel="20:5",
        bitrate=500_000,
        listen_only=False,
        options={
            "can_pins": "3/11",
            "termination_120_ohm": False,
            "fd_data_bitrate": 2_000_000,
            "can_filters": [{"can_id": 0x180, "can_mask": 0x7FF, "extended": False}],
        },
    )
    conn = prov.open(cfg)
    assert conn.is_open is True
    assert opened_args == [{"bus": 20, "address": 5}]
    assert conn.bus_idx == 1
    assert dev.configure_can_calls[0]["pins"] == (3, 11)
    assert dev.configure_can_calls[0]["fd_data_bitrate"] == 2_000_000
    assert len(dev.configure_can_calls[0]["filters"]) == 1

    f1 = conn.recv_frame(timeout_s=0.1)
    assert f1 is not None
    assert f1.arbitration_id == 0x180
    assert f1.data == b"\x01\x02\x03\x04\x05\x06\x07\x08"
    assert conn.recv_frame(timeout_s=0.0) is None

    conn.send_frame(0x7E0, b"\x02\x3e\x00" + b"\x00" * 9, is_extended_id=False)
    assert len(dev.sent_can) == 1
    tx_bus, tx_frames = dev.sent_can[0]
    assert tx_bus == 1
    assert tx_frames[0].is_fd is True
    assert tx_frames[0].bitrate_switch is True

    # Piggybacked RX from send_can_frames is queued cleanly.
    f2 = conn.recv_frame(timeout_s=0.0)
    assert f2 is not None
    assert f2.arbitration_id == 0x284
    assert f2.is_extended_id is True

    with pytest.raises(TransportError, match="remote frames"):
        conn.send_frame(0x100, b"", is_remote_frame=True)

    conn.set_can_filters([{"can_id": 0x7E8, "can_mask": 0x7FF, "extended": False}])
    assert len(dev.configure_can_calls) == 2

    conn.flush()
    assert dev.clear_fifo_calls

    conn.close()
    conn.close()  # Idempotent
    assert conn.is_open is False
    assert dev.close_count == 1

    # Hardware listen-only blocks TX and programming voltage.
    dev_ro = _FakeSm2Device()
    ro_conn = Sm2Connection(
        TransportConfig(
            provider_id="sm2",
            interface="can",
            channel="0",
            listen_only=True,
            options={"termination_120_ohm": True},
        ),
        device_factory=lambda _kw: dev_ro,
    )
    with ro_conn:
        assert dev_ro.configure_can_calls[0]["listen_only"] is True
        assert dev_ro.configure_can_calls[0]["termination_120_ohm"] is True
        with pytest.raises(TransportError, match="listen-only"):
            ro_conn.send_frame(0x7E0, b"\x02\x3e\x00")
        with pytest.raises(TransportError, match="listen-only"):
            ro_conn.set_programming_voltage(12, 12000)
    assert dev_ro.closed is True


def test_hardware_isotp_nrc78_filter_switch_and_uds_integration() -> None:
    dev = _FakeSm2Device()
    dev.isotp_rx_pdus = [
        b"\x7f\x22\x78",  # NRC 0x78 ResponsePending
        b"\x62\xf1\x89SW_SM2_100",
        b"\x62\xf1\x87PART_SM2",
    ]
    prov = Sm2Transport(device_factory=lambda _kw: dev)

    # ISO15765 refuses listen-only (fail-closed).
    with pytest.raises(TransportError, match="listen-only"):
        prov.open(
            TransportConfig(provider_id="sm2", interface="iso15765", channel="0", listen_only=True)
        )

    conn = prov.open(
        TransportConfig(
            provider_id="sm2",
            interface="iso15765",
            channel="0",
            bitrate=500_000,
            options={"can_pins": "6/14", "termination_120_ohm": True},
        )
    )
    assert dev.open_isotp_calls[0]["mode"] == "j2534_hw_fc"
    assert dev.open_isotp_calls[0]["termination_120_ohm"] is True

    # Direct request_isotp handles NRC 0x78 transparently via Sm2IsoTpChannel.request().
    resp = conn.request_isotp(0x7E0, 0x7E8, b"\x22\xf1\x89")
    assert resp == b"\x62\xf1\x89SW_SM2_100"

    # IsoTpRequestClient uses native hardware ISO-TP automatically for protocol="iso15765".
    # First request flushes stale RX once; consecutive clean requests skip redundant USB flushes,
    # while errors/timeouts re-arm flush() before the next request and max_pending is enforced.
    client = IsoTpRequestClient(conn, tx_id=0x7E1, rx_id=0x7E9, max_pending=1)
    assert client.use_hardware_isotp is True
    assert conn.prefers_atomic_isotp_request is False
    reply = client.request(b"\x22\xf1\x87")
    assert reply == b"\x62\xf1\x87PART_SM2"
    assert dev.open_isotp_calls[-1]["tx_id"] == 0x7E1
    assert dev.open_isotp_calls[-1]["rx_id"] == 0x7E9
    # Initial flush ran before filter switch; consecutive clean request skips redundant flush.
    assert dev.isotp_channels[-1].flush_calls == 0
    dev.isotp_rx_pdus.append(b"\x62\xf1\x90VIN_SM2")
    assert client.request(b"\x22\xf1\x90") == b"\x62\xf1\x90VIN_SM2"
    assert dev.isotp_channels[-1].flush_calls == 0

    # Timeout marks RX dirty so the next request flushes stale replies before transmitting.
    with pytest.raises(ProtocolError):
        client.request(b"\x22\xf1\x87", timeout_s=0.05)
    dev.isotp_rx_pdus.append(b"\x62\xf1\x87AFTER_FLUSH")
    assert client.request(b"\x22\xf1\x87") == b"\x62\xf1\x87AFTER_FLUSH"
    assert dev.isotp_channels[-1].flush_calls == 1

    # max_pending limit is enforced cleanly via NegativeResponseError (not bypassed).
    dev.isotp_rx_pdus.extend([b"\x7f\x31\x78", b"\x7f\x31\x78"])
    with pytest.raises(NegativeResponseError) as nrc_exc:
        client.request(b"\x31\x01\xff\x00")
    assert nrc_exc.value.nrc == 0x78

    # recv_frame is not supported in ISO15765 mode (standard NotImplementedError contract).
    with pytest.raises(NotImplementedError):
        conn.recv_frame(timeout_s=0.05)

    # Opt-in sync_0b mode uses atomic request_isotp(), keeps runtime mode across filter switches,
    # and fails closed on NRC 0x78 instead of returning 7F <sid> 78 as a normal response.
    sync_dev = _FakeSm2Device()
    sync_dev.isotp_rx_pdus.extend([b"\x62\xf1\x87SYNC_OK", b"\x7f\x31\x78"])
    sync_conn = Sm2Connection(
        TransportConfig(
            provider_id="sm2",
            interface="iso15765",
            channel="0",
            options={"isotp_mode": "sync_0b"},
        ),
        device_factory=lambda _kw: sync_dev,
    )
    sync_conn.open()
    assert sync_conn.isotp_mode == "sync_0b"
    assert sync_conn.prefers_atomic_isotp_request is True
    assert sync_dev.open_isotp_calls[-1]["mode"] == "sync_0b"
    assert sync_dev.open_isotp_calls[-1]["n_bs_ms"] == 5000
    assert sync_dev.open_isotp_calls[-1]["n_cr_ms"] == 5000
    sync_client = IsoTpRequestClient(sync_conn, tx_id=0x7E0, rx_id=0x7E8)
    assert sync_client.request(b"\x22\xf1\x87") == b"\x62\xf1\x87SYNC_OK"
    assert sync_dev.isotp_channels[-1].flush_calls == 0
    with pytest.raises(NegativeResponseError) as sync_nrc:
        sync_client.request(b"\x31\x01\xff\x00")
    assert sync_nrc.value.nrc == 0x78

    sync_conn.set_isotp_mode("j2534_hw_fc")
    assert sync_conn.isotp_mode == "j2534_hw_fc"
    assert sync_conn.prefers_atomic_isotp_request is False
    assert sync_dev.open_isotp_calls[-1]["mode"] == "j2534_hw_fc"
    # Switching TX/RX pair preserves runtime mode rather than reverting to config option.
    sync_conn.ensure_isotp_flow_control_filter(0x7E1, 0x7E9)
    assert sync_conn.isotp_mode == "j2534_hw_fc"
    assert sync_dev.open_isotp_calls[-1]["mode"] == "j2534_hw_fc"
    sync_conn.close()

    # recv_isotp returns None on timeout (TransportConnection contract parity with J2534),
    # while request_isotp raises IsoTpTimeoutError.
    assert conn.recv_isotp(0x7E9, timeout_s=0.05) is None
    with pytest.raises(IsoTpTimeoutError):
        conn.request_isotp(0x7E1, 0x7E9, b"\x22\xf1\x87", timeout_s=0.05)

    # UdsFlashProvider supports "sm2" and reads VBATT from Sm2Connection.
    uds = UdsFlashProvider(UdsFlashConfig(tx_id=0x7E0, rx_id=0x7E8))
    assert "sm2" in uds.capabilities().supported_transports
    assert uds.read_battery_voltage(conn) == pytest.approx(12.64)

    conn.close()
    assert dev.closed is True


def test_kline_init_io_baud_timings_and_checksum() -> None:
    dev = _FakeSm2Device()
    prov = Sm2Transport(device_factory=lambda _kw: dev)
    conn = prov.open(
        TransportConfig(
            provider_id="sm2",
            interface="iso14230",
            channel="0",
            bitrate=500_000,  # Normalized to 10400 default for K-Line
            options={"kline_pins": "7"},
        )
    )
    assert dev.configure_kline_calls[0]["baudrate"] == 10_400
    assert dev.configure_kline_calls[0]["k_pin"] == 7
    assert dev.configure_kline_calls[0]["l_pin"] == 0
    assert dev.configure_kline_calls[0]["k_line_only"] is True
    assert conn.has_hardware_checksum is True

    fast_reply = conn.fast_init(b"\x81\x10\xf1\x81")
    assert fast_reply == b"\x83\xf1\x10\xc1\xe9\x8f"

    kw = conn.five_baud_init(0x33)
    assert kw == b"\xe9\x8f"
    assert dev.kline_channel is not None
    assert dev.kline_channel.five_baud_calls[0] == (0x33, nulz_sm2.FiveBaudFlags.NONE)

    assert conn.write_bytes(b"\x81\x10\xf1\x3e") == 4
    dev.kline_channel.rx_queue.append(b"\x81\xf1\x10\x7e")
    assert conn.read_bytes(2, timeout_s=0.1) == b"\x81\xf1"
    assert conn.read_bytes(4, timeout_s=0.02) == b"\x10\x7e"

    dev.kline_channel.rx_queue.append(b"\x82\xf1\x10\x61\x01")
    assert conn.read_kline_message(timeout_s=0.1) == b"\x82\xf1\x10\x61\x01"
    assert conn.read_kline_message(timeout_s=0.02) is None

    conn.set_baudrate(57_600)
    assert dev.configure_kline_calls[-1]["baudrate"] == 57_600
    # J2534 0.5 ms ticks: p1_max=40 (20 ms), p3_min=10 (5 ms), p4_min=2 (1 ms).
    conn.set_kline_timings(p1_max=40, p3_min=10, p4_min=2, loopback=0)
    assert dev.configure_kline_calls[-1]["p1_max_ms"] == 20
    assert dev.configure_kline_calls[-1]["p3_min_ms"] == 5
    assert dev.configure_kline_calls[-1]["p4_min_ms"] == 1
    assert dev.configure_kline_calls[-1]["allow_p3_less_than_p1"] is True
    before_noop = len(dev.configure_kline_calls)
    conn.set_kline_timings(loopback=0)
    assert len(dev.configure_kline_calls) == before_noop
    conn.close()
    assert dev.closed is True


def test_vbatt_vprog_error_translation_and_fail_closed_cleanup() -> None:
    dev = _FakeSm2Device()
    conn = Sm2Connection(
        TransportConfig(provider_id="sm2", interface="can", channel="0"),
        device_factory=lambda _kw: dev,
    )
    conn.open()

    # VBATT readout + FlashEngine helpers integration.
    assert conn.supports_non_intrusive_vbatt is True
    assert conn.read_battery_voltage() == pytest.approx(12.64)
    v, err = _probe_battery_voltage(types.SimpleNamespace(), conn, None)
    assert v == pytest.approx(12.64)
    assert err == ""
    live_ts: list[float] = []
    stale_prov = types.SimpleNamespace(last_battery_voltage=11.11)
    assert _probe_live_vbat(stale_prov, conn, last_hw_probe=live_ts) == pytest.approx(12.64)
    # Within the hardware-probe throttle window, do not fall back to stale provider cache.
    assert _probe_live_vbat(stale_prov, conn, last_hw_probe=live_ts) is None

    # Vprog control and automatic fail-closed disable on close().
    conn.set_programming_voltage(12, 16_000)
    assert dev.vprog_calls == [(12, 16_000)]
    assert conn.read_prog_voltage() == pytest.approx(16.0)

    # Error translation from Sm2DisconnectedError / Sm2Error -> TransportError.
    dev.fail_on_vbatt = nulz_sm2.Sm2DisconnectedError("USB unplugged")
    with pytest.raises(TransportError, match="USB unplugged"):
        conn.read_battery_voltage()

    conn.close()
    assert dev.disable_vprog_calls == [None]
    assert dev.closed is True

    # Partial open failure still closes device cleanly.
    bad_dev = _FakeSm2Device()
    bad_dev.fail_on_configure_can = nulz_sm2.Sm2StatusError(0x06, "config failed")
    bad_conn = Sm2Connection(
        TransportConfig(provider_id="sm2", interface="can", channel="0"),
        device_factory=lambda _kw: bad_dev,
    )
    with pytest.raises(TransportError, match="config failed"):
        bad_conn.open()
    assert bad_conn.is_open is False
    assert bad_dev.closed is True


def test_forbidden_persisted_keys_and_packaging_hiddenimports() -> None:
    for key in ("can_pins", "termination_120_ohm", "kline_pins", "transport_options", "vprog"):
        assert key in settings.FORBIDDEN_PERSISTED_KEYS

    mac_spec = package_macos.render_spec()
    win_spec = package_windows.render_spec()
    assert '"nulz_sm2"' in mac_spec
    assert 'collect_submodules("nulz_sm2")' in mac_spec
    assert '"nulz_sm2"' in win_spec
    assert 'collect_submodules("nulz_sm2")' in win_spec


def test_sm2_fail_closed_invariants_status_polling_and_mcp_options() -> None:
    dev = _FakeSm2Device()
    prov = Sm2Transport(device_factory=lambda _kw: dev)

    # 120-ohm termination is rejected fail-closed on non-6/14 CAN pins.
    with pytest.raises(TransportError, match="pins 6/14"):
        prov.open(
            TransportConfig(
                provider_id="sm2",
                interface="can",
                channel="0",
                options={"can_pins": "3/11", "termination_120_ohm": True},
            )
        )
    assert dev.configure_can_calls == []

    # K-Line ignores CAN termination_120_ohm in session options without failing.
    k_dev = _FakeSm2Device()
    k_conn = Sm2Connection(
        TransportConfig(
            provider_id="sm2",
            interface="iso14230",
            channel="0",
            options={"can_pins": "3/11", "termination_120_ohm": True, "kline_pins": "7"},
        ),
        device_factory=lambda _kw: k_dev,
    )
    k_conn.open()
    k_conn.close()
    assert k_dev.closed is True

    # Status-event-only batch does not terminate recv_frame() early before timeout;
    # Classic CAN rejects >8-byte payload instead of silently setting is_fd=True.
    can_dev = _FakeSm2Device()
    can_dev.rx_can_batches.extend(
        [
            [
                nulz_sm2.Sm2CanFrame(
                    arbitration_id=0,
                    data=bytes([0, int(nulz_sm2.CanStatusEventType.ISOTP_TX_DONE)]),
                    is_status_event=True,
                )
            ],
            [nulz_sm2.Sm2CanFrame(arbitration_id=0x181, data=b"\xde\xad\xbe\xef")],
        ]
    )
    can_conn = Sm2Connection(
        TransportConfig(provider_id="sm2", interface="can", channel="0"),
        device_factory=lambda _kw: can_dev,
    )
    can_conn.open()
    rec = can_conn.recv_frame(timeout_s=0.1)
    assert rec is not None
    assert rec.arbitration_id == 0x181
    with pytest.raises(TransportError, match="exceeds 8 bytes"):
        can_conn.send_frame(0x7E0, b"\x00" * 12)

    # Single USB/bus timeout is transient; disconnect is terminal.
    t_exc = TransportError("timeout")
    t_exc.__cause__ = nulz_sm2.Sm2TimeoutError("bulk timeout")
    d_exc = TransportError("unplugged")
    d_exc.__cause__ = nulz_sm2.Sm2DisconnectedError("device lost")
    assert can_conn.is_transient_error(t_exc) is True
    assert can_conn.is_transient_error(d_exc) is False

    # Vprog failure still marks _vprog_used so close() issues fail-closed disable.
    can_dev.fail_on_vprog = nulz_sm2.Sm2TimeoutError("ack timeout")
    with pytest.raises(TransportError, match="ack timeout"):
        can_conn.set_programming_voltage(12, 16_000)
    can_conn.close()
    assert can_dev.disable_vprog_calls == [None]

    # MCP diagnostic runtime propagates session-only transport_options from controller.
    fake_ctrl = types.SimpleNamespace(
        transport_provider="sm2",
        transport_interface="can",
        pcan_channel="20:5",
        bitrate=500_000,
        pcan_reset_channel=False,
        generation=1,
        transport_options={"can_pins": "3/11", "termination_120_ohm": False},
    )
    info = _build_adapter_info(fake_ctrl)
    tcfg = _build_target_transport_config(BUILTIN_OBD2_TARGET, info)
    assert tcfg.provider_id == "sm2"
    assert tcfg.options["can_pins"] == "3/11"
    assert tcfg.options["termination_120_ohm"] is False


def test_sm2_29bit_isotp_shared_device_cleanup_and_mcp_connect_sync() -> None:
    # 29-bit ISO-TP IDs infer is_extended_id=True automatically even when extended_id is omitted.
    ext_dev = _FakeSm2Device()
    ext_conn = Sm2Connection(
        TransportConfig(
            provider_id="sm2",
            interface="iso15765",
            channel="0",
            options={"isotp_tx_id": 0x18DA10F1, "isotp_rx_id": 0x18DAF110},
        ),
        device_factory=lambda _kw: ext_dev,
    )
    ext_conn.open()
    assert ext_dev.open_isotp_calls[0]["is_extended_id"] is True
    ext_conn.ensure_isotp_flow_control_filter(0x18DA11F1, 0x18DAF111)
    assert ext_dev.open_isotp_calls[-1]["is_extended_id"] is True
    ext_conn.close()

    # Injected (non-owned) device disables 120-ohm termination and CAN on close,
    # and skips disable_can when open() fails before channel configuration.
    shared_dev = _FakeSm2Device()
    shared_conn = Sm2Connection(
        TransportConfig(
            provider_id="sm2",
            interface="can",
            channel="0",
            options={"can_pins": "6/14", "termination_120_ohm": True},
        ),
        device=shared_dev,
    )
    shared_conn.open()
    shared_conn.close()
    assert shared_dev.closed is False
    assert shared_dev.termination_calls == [False]
    assert shared_dev.disable_can_calls == [0]

    shared_dev.fail_on_configure_can = nulz_sm2.Sm2StatusError(0x06, "bad config")
    failed_shared = Sm2Connection(
        TransportConfig(provider_id="sm2", interface="can", channel="0"),
        device=shared_dev,
    )
    with pytest.raises(TransportError, match="bad config"):
        failed_shared.open()
    assert shared_dev.disable_can_calls == [0]

    # MCP _execute_can_connect preserves options on same-provider connect and reconnect,
    # drops them when switching providers, and syncs transport_options to the bridge.
    start_calls: list[dict[str, Any]] = []
    sync_calls: list[dict[str, Any]] = []

    class _FakeBridge:
        def __init__(self, ctrl: Any) -> None:
            self._ctrl = ctrl

        def is_flashing_active(self) -> bool:
            return False

        def controller(self) -> Any:
            return self._ctrl

        def sync_source_mode(self, **kwargs: Any) -> None:
            sync_calls.append(dict(kwargs))

    class _FakeCtrl:
        def __init__(self) -> None:
            self.transport_provider = "sm2"
            self.transport_options: dict[str, object] = {
                "can_pins": "3/11",
                "termination_120_ohm": False,
            }
            self.bitrate = 500_000
            self.source_state = "connecting"
            self.source_detail = "ok"

        def stop_source(self) -> None:
            return None

        def start_pcan(self, channel: str, **kwargs: Any) -> bool:
            start_calls.append({"channel": channel, **kwargs})
            return True

    bridge = _FakeBridge(_FakeCtrl())
    connect_same_params = _ValidatedConnectParams(
        action="connect",
        is_reconnect=False,
        provider_id="sm2",
        interface="can",
        channel="20:5",
        listen_only=True,
        hw_listen_only=True,
        can_id=None,
        eff_bitrate=500_000,
        bitrate_val=500_000,
    )
    _execute_can_connect(cast("Any", bridge), connect_same_params, [])
    assert start_calls[-1]["transport_options"] == {
        "can_pins": "3/11",
        "termination_120_ohm": False,
    }
    assert sync_calls[-1]["transport_options"] == {
        "can_pins": "3/11",
        "termination_120_ohm": False,
    }

    same_params = _ValidatedConnectParams(
        action="reconnect",
        is_reconnect=True,
        provider_id="sm2",
        interface="can",
        channel="20:5",
        listen_only=True,
        hw_listen_only=True,
        can_id=None,
        eff_bitrate=500_000,
        bitrate_val=500_000,
    )
    _execute_can_connect(cast("Any", bridge), same_params, [])
    assert start_calls[-1]["transport_options"] == {
        "can_pins": "3/11",
        "termination_120_ohm": False,
    }
    assert sync_calls[-1]["transport_options"] == {
        "can_pins": "3/11",
        "termination_120_ohm": False,
    }

    switch_params = _ValidatedConnectParams(
        action="connect",
        is_reconnect=False,
        provider_id="python-can",
        interface="pcan",
        channel="PCAN_USBBUS1",
        listen_only=True,
        hw_listen_only=True,
        can_id=None,
        eff_bitrate=500_000,
        bitrate_val=500_000,
    )
    _execute_can_connect(cast("Any", bridge), switch_params, [])
    assert start_calls[-1]["transport_options"] == {}
    assert sync_calls[-1]["transport_options"] == {}


def test_sm2_protocol_error_nrc78_dirty_kline_rollback_and_filter_flush() -> None:
    # 1. Sm2ProtocolError translates to retryable IsoTpError in ISO-TP mode,
    #    while Sm2DisconnectedError stays a fatal TransportError.
    dev = _FakeSm2Device()
    conn = Sm2Connection(
        TransportConfig(provider_id="sm2", interface="iso15765", channel="0"),
        device_factory=lambda _kw: dev,
    )
    conn.open()
    dev.isotp_channels[-1].fail_next_recv = nulz_sm2.Sm2ProtocolError("ISO-TP sequence mismatch")
    with pytest.raises(IsoTpError, match="sequence mismatch"):
        conn.recv_isotp(0x7E8, timeout_s=0.5)
    dev.isotp_channels[-1].fail_next_recv = nulz_sm2.Sm2DisconnectedError("USB unplugged")
    with pytest.raises(TransportError, match="USB unplugged"):
        conn.recv_isotp(0x7E8, timeout_s=0.5)

    # 2. IsoTpRequestClient keeps _hw_rx_dirty=True after NRC 0x78 with handle_nrc78=False
    #    and after non-default functional tx_id (0x7DF), flushing before the next request.
    client = IsoTpRequestClient(conn, tx_id=0x7E0, rx_id=0x7E8)
    dev.isotp_rx_pdus.extend([b"\x7f\x22\x78", b"\x62\xf1\x90OK", b"\x41\x00\x01"])
    r_pending = client.request(b"\x22\xf1\x90", timeout_s=0.5, handle_nrc78=False)
    assert r_pending == b"\x7f\x22\x78"
    ch0 = dev.isotp_channels[-1]
    assert ch0.flush_calls == 1
    r_next = client.request(b"\x22\xf1\x90", timeout_s=0.5)
    assert r_next == b"\x62\xf1\x90OK"
    assert ch0.flush_calls == 2

    # Functional tx_id != client.tx_id leaves _hw_rx_dirty=True for the next request.
    dev.isotp_rx_pdus.extend([b"\x41\x0c\x12\x34"])
    r_func = client.request(b"\x01\x00", tx_id=0x7DF, timeout_s=0.5)
    assert r_func == b"\x41\x00\x01"
    ch_func = dev.isotp_channels[-1]
    flushes_before = ch_func.flush_calls
    client.request(b"\x01\x0c", timeout_s=0.5)
    assert ch_func.flush_calls == flushes_before + 1

    # 3. set_isotp_mode flushes the newly opened channel on mode switch.
    conn.set_isotp_mode("sync_0b")
    assert dev.isotp_channels[-1].flush_calls == 1
    conn.close()

    # 4. set_can_filters clears stale queued RX frames.
    can_dev = _FakeSm2Device()
    can_conn = Sm2Connection(
        TransportConfig(provider_id="sm2", interface="can", channel="0"),
        device_factory=lambda _kw: can_dev,
    )
    can_conn.open()
    can_dev.piggyback_rx.append(
        nulz_sm2.Sm2CanFrame(arbitration_id=0x111, data=b"\x01\x02", timestamp_s=1.0)
    )
    can_conn.send_frame(0x200, b"\xaa")
    can_conn.set_can_filters([{"can_id": 0x7E8, "can_mask": 0x7FF, "extended": False}])
    assert can_conn.recv_frame(timeout_s=0.0) is None
    can_conn.close()

    # 5. K-Line set_baudrate/set_kline_timings roll back state on configure_kline error,
    #    and parse_sm2_kline_pins handles l_pin=0 and l_pin override cleanly.
    assert parse_sm2_kline_pins({"l_pin": 0}) == (7, 0, True)
    assert parse_sm2_kline_pins({"kline_pins": "7", "l_pin": 15}) == (7, 15, False)
    kl_dev = _FakeSm2Device()
    kl_conn = Sm2Connection(
        TransportConfig(provider_id="sm2", interface="iso14230", channel="0"),
        device_factory=lambda _kw: kl_dev,
    )
    kl_conn.open()
    kl_dev.fail_on_configure_kline = nulz_sm2.Sm2InvalidParameterError("bad baud")
    with pytest.raises(TransportError, match="bad baud"):
        kl_conn.set_baudrate(500_000)
    kl_dev.fail_on_configure_kline = nulz_sm2.Sm2InvalidParameterError("bad timing")
    with pytest.raises(TransportError, match="bad timing"):
        kl_conn.set_kline_timings(p4_min=5000)
    # Subsequent valid call succeeds with the original intact baudrate and timings.
    kl_conn.set_kline_timings(p3_min=10)
    last_kl = kl_dev.configure_kline_calls[-1]
    assert last_kl["baudrate"] == 10_400
    assert last_kl["p1_max_ms"] == 20
    assert last_kl["p3_min_ms"] == 5
    assert last_kl["p4_min_ms"] == 5
    kl_conn.close()


def test_sm2_bulk_isotp_session_and_max_pdu_size() -> None:
    # 1. CAN0 ISO15765 advertises max PDU 4095, switches to sync_0b inside bulk_transfer_session(),
    #    restores j2534_hw_fc on exit, and marks IsoTpRequestClient RX dirty for the next request.
    dev = _FakeSm2Device()
    conn = Sm2Connection(
        TransportConfig(provider_id="sm2", interface="iso15765", channel="0"),
        device_factory=lambda _kw: dev,
    )
    conn.open()
    client = IsoTpRequestClient(conn, tx_id=0x7E0, rx_id=0x7E8)
    assert conn.hardware_isotp_max_pdu_size == 4095
    assert client.hardware_isotp_max_pdu_size == 4095

    with client.bulk_transfer_session():
        assert conn.isotp_mode == "sync_0b"
        assert conn.prefers_atomic_isotp_request is True
        dev.isotp_rx_pdus.append(b"\xe8\x00\xde\xad")
        assert client.request(b"\xa8\x00\x00\x00\x00\x02", timeout_s=0.5) == b"\xe8\x00\xde\xad"

    assert conn.isotp_mode == "j2534_hw_fc"
    assert conn.prefers_atomic_isotp_request is False
    ch_restored = dev.isotp_channels[-1]
    flushes_after_restore = ch_restored.flush_calls
    dev.isotp_rx_pdus.append(b"\x62\xf1\x90OK")
    assert client.request(b"\x22\xf1\x90", timeout_s=0.5) == b"\x62\xf1\x90OK"
    assert ch_restored.flush_calls == flushes_after_restore + 1
    conn.close()

    # 2. Non-CAN0 ISO15765 (e.g. bus_idx=1 on pins 3/11) stays on j2534_hw_fc cleanly.
    dev_alt = _FakeSm2Device()
    conn_alt = Sm2Connection(
        TransportConfig(
            provider_id="sm2",
            interface="iso15765",
            channel="0",
            options={"can_pins": "3/11"},
        ),
        device_factory=lambda _kw: dev_alt,
    )
    conn_alt.open()
    conn_alt._bus_idx = 1
    client_alt = IsoTpRequestClient(conn_alt, tx_id=0x7E0, rx_id=0x7E8)
    opened_before = len(dev_alt.open_isotp_calls)
    with client_alt.bulk_transfer_session():
        assert conn_alt.isotp_mode == "j2534_hw_fc"
    assert len(dev_alt.open_isotp_calls) == opened_before
    conn_alt.close()

    # 3. Raw CAN mode does not advertise hardware_isotp_max_pdu_size.
    can_conn = Sm2Connection(
        TransportConfig(provider_id="sm2", interface="can", channel="0"),
        device_factory=lambda _kw: _FakeSm2Device(),
    )
    can_conn.open()
    assert can_conn.hardware_isotp_max_pdu_size is None
    can_client = IsoTpRequestClient(can_conn, tx_id=0x7E0, rx_id=0x7E8)
    assert can_client.hardware_isotp_max_pdu_size is None
    can_conn.close()


class _FakeCanStream:
    def __init__(self, bus_idx: int) -> None:
        self.bus_idx = bus_idx
        self.batches: list[list[Any] | Exception] = []
        self.sent_batches: list[list[Any]] = []
        self.flush_calls = 0
        self.closed = False

    def recv_batch(self, *, max_frames: int = 256, timeout_s: float = 0.1) -> list[Any]:
        del max_frames, timeout_s
        if not self.batches:
            return []
        item = self.batches.pop(0)
        if isinstance(item, Exception):
            raise item
        return item

    def send(self, frames: list[Any], *, timeout_s: float = 1.0) -> None:
        del timeout_s
        self.sent_batches.append(list(frames))

    def flush(self) -> None:
        self.flush_calls += 1
        self.batches.clear()

    def stats(self) -> dict[str, int]:
        return {"sent": len(self.sent_batches)}

    def close(self) -> None:
        self.closed = True


class _StreamingFakeSm2Device(_FakeSm2Device):
    def __init__(self) -> None:
        super().__init__()
        self.streams: list[_FakeCanStream] = []
        self.close_order: list[str] = []

    def open_can_stream(self, bus_idx: int) -> _FakeCanStream:
        stream = _FakeCanStream(bus_idx)
        orig_close = stream.close

        def _tracked_close() -> None:
            self.close_order.append(f"stream:{len(self.streams)}")
            orig_close()

        stream.close = _tracked_close  # type: ignore[method-assign]
        self.streams.append(stream)
        return stream

    def close(self) -> None:
        self.close_order.append("device")
        super().close()


def test_sm2_can_stream_lifecycle_filters_flush_and_tx_rx() -> None:
    dev = _StreamingFakeSm2Device()
    conn = Sm2Connection(
        TransportConfig(provider_id="sm2", interface="can", channel="0"),
        device_factory=lambda _kw: dev,
    )
    conn.open()
    assert conn.has_hardware_timestamps is False
    assert "host_monotonic_interpolated" in conn.timestamp_source
    assert len(dev.streams) == 1
    stream1 = dev.streams[0]
    assert conn.can_stream_stats == {"sent": 0}

    stream1.batches.append(
        [
            types.SimpleNamespace(
                arbitration_id=0x180,
                data=b"\x01\x02\x03\x04",
                timestamp_s=1700000000.001,
                monotonic_s=100.001,
                is_extended_id=False,
                is_status_event=False,
            ),
            types.SimpleNamespace(
                arbitration_id=0x181,
                data=b"\x05\x06\x07\x08",
                timestamp_s=1700000000.002,
                monotonic_s=100.002,
                is_extended_id=False,
                is_status_event=False,
            ),
        ]
    )
    f1 = conn.recv_frame(timeout_s=0.1)
    f2 = conn.recv_frame(timeout_s=0.0)
    assert f1 is not None
    assert f2 is not None
    assert (f1.arbitration_id, f1.received_monotonic) == (0x180, pytest.approx(100.001))
    assert (f2.arbitration_id, f2.received_monotonic) == (0x181, pytest.approx(100.002))
    assert conn.recv_frame(timeout_s=0.0) is None

    conn.send_frame(0x7E0, b"\x02\x3e\x00")
    assert len(stream1.sent_batches) == 1
    assert stream1.sent_batches[0][0].arbitration_id == 0x7E0
    assert conn.can_stream_stats == {"sent": 1}

    conn.flush()
    assert stream1.flush_calls == 1

    # Reconfiguring filters stops the old stream and starts a fresh stream.
    conn.set_can_filters([{"can_id": 0x180, "can_mask": 0x7FF, "extended": False}])
    assert stream1.closed is True
    assert len(dev.streams) == 2
    stream2 = dev.streams[1]
    assert stream2.closed is False

    # Closing connection shuts down stream BEFORE closing underlying device.
    conn.close()
    assert stream2.closed is True
    assert dev.close_order[-2:] == ["stream:2", "device"]


def test_sm2_batch_timestamp_pacing_and_frame_clock_monotonicity() -> None:
    dev = _FakeSm2Device()
    conn = Sm2Connection(
        TransportConfig(provider_id="sm2", interface="can", channel="0", bitrate=500_000),
        device_factory=lambda _kw: dev,
    )
    conn.open()

    # Legacy batch with 20 frames sharing one quantized wall timestamp and no monotonic_s.
    base_ts = 1_700_000_000.010
    dev.rx_can_batches.append(
        [
            nulz_sm2.Sm2CanFrame(arbitration_id=0x180, data=bytes([i]) * 8, timestamp_s=base_ts)
            for i in range(20)
        ]
    )
    records = []
    for _ in range(20):
        rec = conn.recv_frame(timeout_s=0.05)
        assert rec is not None
        records.append(rec)

    monos = [float(r.received_monotonic or 0.0) for r in records]
    ts_vals = [float(r.timestamp or 0.0) for r in records]
    assert len(set(monos)) == 20
    assert len(set(ts_vals)) == 20
    assert all(b > a for a, b in itertools.pairwise(monos))
    assert all(b > a for a, b in itertools.pairwise(ts_vals))
    assert ts_vals[-1] == pytest.approx(base_ts)

    clock = FrameClock(started=monos[0] - 0.001)
    elapsed_vals = [clock.elapsed(rec) for rec in records]
    assert all(val is not None for val in elapsed_vals)
    numeric = [float(val) for val in elapsed_vals if val is not None]
    assert len(set(numeric)) == 20
    assert all(b > a for a, b in itertools.pairwise(numeric))
    conn.close()


def test_sm2_errno5_usb_io_error_classification_and_recovery_guidance() -> None:
    class _FakeRecoveredIoError(Exception):
        recovered = True

    _FakeRecoveredIoError.__name__ = "Sm2UsbIoError"

    class _FakeUnrecoveredIoError(Exception):
        recovered = False

    _FakeUnrecoveredIoError.__name__ = "Sm2UsbIoError"

    conn = Sm2Connection(
        TransportConfig(provider_id="sm2", interface="can", channel="0"),
        device_factory=lambda _kw: _FakeSm2Device(),
    )

    rec_wrapped = TransportError("recovered pipe")
    rec_wrapped.__cause__ = _FakeRecoveredIoError("SM2 USB bulk OUT failed: [Errno 5]")
    assert conn.is_transient_error(rec_wrapped) is True

    unrec_wrapped = TransportError("unrecovered pipe")
    unrec_wrapped.__cause__ = _FakeUnrecoveredIoError("SM2 USB bulk OUT failed: [Errno 5]")
    assert conn.is_transient_error(unrec_wrapped) is False

    raw_errno5 = nulz_sm2.Sm2Error("SM2 USB bulk OUT failed: [Errno 5] Input/Output Error")
    translated = sm2_defs_mod._translate_sm2_error(raw_errno5)
    assert isinstance(translated, TransportError)
    assert "USB cable" in str(translated)
    assert "reconnect" in str(translated)
    assert conn.is_transient_error(translated) is False


def test_sm2_run_transport_trc_metadata_concurrent_tx_and_recovered_io_error() -> None:
    class _FakeRecoveredIoError(Exception):
        recovered = True

    _FakeRecoveredIoError.__name__ = "Sm2UsbIoError"

    dev = _StreamingFakeSm2Device()
    prov = Sm2Transport(device_factory=lambda _kw: dev)
    reg = TransportRegistry()
    reg.register(prov)

    stop_event = threading.Event()
    inbox = Inbox(frame_limit=1000)
    port = inbox.producer(Origin("source", 1, generation=1))
    mailbox = sources.ControlMailbox(capacity=16)
    mailbox.put_nowait(
        sources.ControlRequest(command="live_tuning", can_id=0x7E0, payload=b"\x23" + b"\x00" * 7)
    )

    start_mono = time.monotonic() - 0.05
    with tempfile.TemporaryDirectory() as tmpdir:
        trc_path = Path(tmpdir) / "sm2_capture.trc"
        recording = BusRecording()

        orig_open = dev.open_can_stream

        def _seeded_open(bus_idx: int) -> _FakeCanStream:
            stream = orig_open(bus_idx)
            base_m = time.monotonic()
            stream.batches.extend(
                [
                    [
                        types.SimpleNamespace(
                            arbitration_id=0x180,
                            data=bytes([i]) * 8,
                            timestamp_s=1_700_000_000.0 + i * 0.0004,
                            monotonic_s=base_m + i * 0.0004,
                            is_extended_id=False,
                            is_status_event=False,
                        )
                        for i in range(10)
                    ],
                    _FakeRecoveredIoError("transient Errno 5 recovered"),
                    [
                        types.SimpleNamespace(
                            arbitration_id=0x181,
                            data=bytes([10 + i]) * 8,
                            timestamp_s=1_700_000_000.0 + (10 + i) * 0.0004,
                            monotonic_s=base_m + (10 + i) * 0.0004,
                            is_extended_id=False,
                            is_status_event=False,
                        )
                        for i in range(10)
                    ],
                ]
            )
            orig_recv = stream.recv_batch

            def _recv_then_stop(*, max_frames: int = 256, timeout_s: float = 0.1) -> list[Any]:
                if recording.clock is None:
                    recording.start(trc_path, 1_700_000_000.0, start_mono)
                if not stream.batches:
                    stop_event.set()
                    return []
                return orig_recv(max_frames=max_frames, timeout_s=timeout_s)

            stream.recv_batch = _recv_then_stop  # type: ignore[method-assign]
            return stream

        dev.open_can_stream = _seeded_open  # type: ignore[method-assign]
        cfg = sources.PcanConfiguration(
            channel="0",
            bitrate=500_000,
            listen_only=False,
            provider_id="sm2",
            interface="can",
            protocol="can",
        )
        sources.run_transport(
            cfg,
            stop_event,
            cast("Any", port),
            control_requests=mailbox,
            capture=recording.capture,
            registry=reg,
        )
        recording.stop()
        assert recording.writer is not None
        assert recording.writer.done.wait(timeout=5.0)
        assert recording.writer.error is None
        assert recording._timestamp_source is None

        raw_text = trc_path.read_text(encoding="ascii")
        assert "; Timestamp source: host_monotonic_interpolated" in raw_text
        trace = peak_trc.load_trace(trc_path)
        assert len(trace.frames) == 20
        offsets = [f.offset_ms for f in trace.frames]
        assert len(set(offsets)) == 20
        assert all(b > a for a, b in itertools.pairwise(offsets))
        assert len(dev.streams[0].sent_batches) == 1
        assert dev.streams[0].sent_batches[0][0].arbitration_id == 0x7E0


def test_sm2_legacy_can_shuttle_preserves_bus_pause_and_status_updates_poll_mono() -> None:
    class _LegacyShuttleDevice(_FakeSm2Device):
        def __init__(self) -> None:
            super().__init__()
            self.shuttle_replies: list[list[Any]] = []
            self.shuttle_calls = 0

        def can_shuttle(
            self,
            bus_idx: int,
            tx_frames: tuple[Any, ...] = (),
            *,
            max_rx_frames: int = 256,
            timeout_s: float = 1.0,
        ) -> tuple[Any, list[Any]]:
            del bus_idx, tx_frames, max_rx_frames, timeout_s
            self.shuttle_calls += 1
            return None, (self.shuttle_replies.pop(0) if self.shuttle_replies else [])

    # 1. Legacy nulz-sm2 0.1.2 path uses can_shuttle directly, keeping real bus silence intact.
    dev = _LegacyShuttleDevice()
    conn = Sm2Connection(
        TransportConfig(provider_id="sm2", interface="can", channel="0", bitrate=500_000),
        device_factory=lambda _kw: dev,
    )
    conn.open()
    dev.shuttle_replies.append([nulz_sm2.Sm2CanFrame(0x180, b"\x01" * 8, timestamp_s=1000.0)])
    first = conn.recv_frame(timeout_s=0.05)
    assert first is not None
    assert first.received_monotonic is not None

    # Status-only reply and empty legacy send_frame both advance _last_batch_mono.
    time.sleep(0.025)
    dev.shuttle_replies.append([nulz_sm2.Sm2CanFrame(0x7E0, b"\x00\x01", is_status_event=True)])
    assert conn.recv_frame(timeout_s=0.0) is None
    assert conn._last_batch_mono is not None
    assert conn._last_batch_mono > first.received_monotonic

    prev_poll = conn._last_batch_mono
    time.sleep(0.015)
    conn.send_frame(0x7E0, b"\x02\x3e\x00")
    assert conn._last_batch_mono is not None
    assert conn._last_batch_mono > prev_poll

    # Burst arriving right after an empty poll must NOT stretch across the 40 ms pause.
    dev.shuttle_replies.extend(
        [
            [],
            [
                nulz_sm2.Sm2CanFrame(0x180, b"\x02" * 8, timestamp_s=1000.05),
                nulz_sm2.Sm2CanFrame(0x180, b"\x03" * 8, timestamp_s=1000.05),
            ],
        ]
    )
    f2 = conn.recv_frame(timeout_s=0.05)
    f3 = conn.recv_frame(timeout_s=0.0)
    assert f2 is not None and f3 is not None
    assert f2.received_monotonic is not None and f3.received_monotonic is not None
    assert (f2.received_monotonic - first.received_monotonic) >= 0.03
    assert 0.0 < (f3.received_monotonic - f2.received_monotonic) < 0.015
    conn.close()

    # 2. Fallback mock without can_shuttle bounds burst spread when recv_can_frames(timeout_s>0).
    plain_dev = _FakeSm2Device()
    plain_conn = Sm2Connection(
        TransportConfig(provider_id="sm2", interface="can", channel="0", bitrate=500_000),
        device_factory=lambda _kw: plain_dev,
    )
    plain_conn.open()
    plain_dev.rx_can_batches.append([nulz_sm2.Sm2CanFrame(0x180, b"\x01" * 8, timestamp_s=1000.0)])
    p1 = plain_conn.recv_frame(timeout_s=0.05)
    assert p1 is not None and p1.received_monotonic is not None
    time.sleep(0.035)
    plain_dev.rx_can_batches.append(
        [
            nulz_sm2.Sm2CanFrame(0x180, b"\x02" * 8, timestamp_s=1000.035),
            nulz_sm2.Sm2CanFrame(0x180, b"\x03" * 8, timestamp_s=1000.035),
        ]
    )
    p2 = plain_conn.recv_frame(timeout_s=0.05)
    p3 = plain_conn.recv_frame(timeout_s=0.0)
    assert p2 is not None and p3 is not None
    assert p2.received_monotonic is not None and p3.received_monotonic is not None
    assert 0.0 < (p3.received_monotonic - p2.received_monotonic) < 0.002
    plain_conn.close()


def test_sm2_stream_error_recovery_clamp_and_shared_open_rollback() -> None:
    # 1. Recovered Sm2UsbIoError keeps its own message without contradictory reconnect hint.
    class _FakeRecoveredIoError(Exception):
        recovered = True

    _FakeRecoveredIoError.__name__ = "Sm2UsbIoError"
    rec_exc = _FakeRecoveredIoError(
        "SM2 USB bulk OUT failed: [Errno 5] Input/Output Error "
        "(USB pipe recovered; command was not automatically retried)"
    )
    assert "reconnect" not in sm2_defs_mod._format_sm2_error_detail(rec_exc).lower()

    # 2. Clamping monotonic_s forward shifts timestamp_s by the same delta.
    pairs, _, _ = sm2_defs_mod._pace_batch_timestamps(
        [types.SimpleNamespace(timestamp_s=1000.000, monotonic_s=50.000)],
        prev_poll_mono=None,
        last_emitted_mono=50.010,
        now_mono=50.010,
        bitrate=500_000,
    )
    assert pairs == [(pytest.approx(1000.010), pytest.approx(50.010))]

    # 3. Shared-device open rolls back 120-ohm termination and CAN if open_can_stream fails.
    shared_dev = _StreamingFakeSm2Device()

    def _boom_stream(bus_idx: int) -> Any:
        del bus_idx
        raise nulz_sm2.Sm2InvalidParameterError("stream busy")

    shared_dev.open_can_stream = _boom_stream  # type: ignore[method-assign]
    shared_conn = Sm2Connection(
        TransportConfig(
            provider_id="sm2",
            interface="can",
            channel="0",
            options={"termination_120_ohm": True},
        ),
        device=shared_dev,
    )
    with pytest.raises(TransportError, match="stream busy"):
        shared_conn.open()
    assert shared_dev.termination_calls == [False]
    assert shared_dev.disable_can_calls == [0]

    # 4. set_can_filters restarts stream on non-terminal error, not on disconnect.
    dev = _StreamingFakeSm2Device()
    conn = Sm2Connection(
        TransportConfig(provider_id="sm2", interface="can", channel="0"),
        device_factory=lambda _kw: dev,
    )
    conn.open()
    assert len(dev.streams) == 1

    dev.fail_on_configure_can = nulz_sm2.Sm2InvalidParameterError("too many filters")
    with pytest.raises(TransportError, match="too many filters"):
        conn.set_can_filters([{"can_id": 0x180, "can_mask": 0x7FF, "extended": False}])
    assert len(dev.streams) == 2
    assert conn._can_stream is dev.streams[1]
    assert dev.streams[1].closed is False

    dev.fail_on_configure_can = nulz_sm2.Sm2DisconnectedError("unplugged")
    with pytest.raises(TransportError, match="unplugged"):
        conn.set_can_filters([{"can_id": 0x180, "can_mask": 0x7FF, "extended": False}])
    assert len(dev.streams) == 2
    assert conn._can_stream is None
    conn.close()
