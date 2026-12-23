"""Tests for native ``GsUsbTransport``, ``GsUsbConnection``, and ``candleLight`` HW ISO-TP."""

from __future__ import annotations

import struct
import threading
from unittest import mock

import nulz_gsusb
import pytest

from nulz.flashing import provider_capabilities
from nulz.plugins.builtins import create_plugin_host
from nulz.plugins.flashers.uds_flash import UdsFlashConfig, UdsFlashProvider
from nulz.protocols.base import IsoTpRequestClient, ProtocolError
from nulz.protocols.uds import UdsSession
from nulz.transport import (
    GsUsbConnection,
    GsUsbTransport,
    IsoTpError,
    IsoTpTimeoutError,
    TransportConfig,
    TransportError,
    default_transport_registry,
)
from nulz.transport import gs_usb_defs as gs_usb_defs_mod


class _FakeUsbDisconnectError(Exception):
    errno = 19  # ENODEV


class _FakeCandleLightUsbDevice:
    """In-memory mock of a ``candleLight`` USB handle supporting ``gs_usb`` + HW ISO-TP."""

    def __init__(
        self,
        *,
        isotp_supported: bool = True,
        isotp_features: int = (
            nulz_gsusb.GS_ISOTP_FEAT_HW_FILTER
            | nulz_gsusb.GS_ISOTP_FEAT_NRC78
            | nulz_gsusb.GS_ISOTP_FEAT_EXTENDED
        ),
        max_pdu_size: int = 512,
        usb_mps: int = 32,
        product: str = "canable F072 gs_usb",
    ) -> None:
        self.bus = 128
        self.address = 5
        self.product = product
        self.isotp_supported = isotp_supported
        self.isotp_features = isotp_features
        self.max_pdu_size = max_pdu_size
        self.usb_mps = usb_mps
        self.isotp_active = False
        self.isotp_cfg_log: list[tuple[int, int, int]] = []
        self.ctrl_log: list[int] = []
        self.isotp_cmds: list[tuple[int, int, bytes]] = []
        self.raw_reads: list[bytes] = []
        self.isotp_responses: list[tuple[int, bytes] | Exception] = []
        self.raw_writes: list[bytes] = []
        self._pending_resp: list[bytes | Exception] = []

    def ctrl_transfer(self, bm: int, breq: int, _wval: int, _widx: int, data_or_len, timeout=None):
        del timeout
        self.ctrl_log.append(breq)
        if bm == nulz_gsusb.USB_REQ_VENDOR_IFACE_IN and breq == nulz_gsusb.GS_USB_BREQ_BT_CONST:
            return struct.pack(
                "<10I",
                nulz_gsusb.GS_CAN_MODE_HW_TIMESTAMP | nulz_gsusb.GS_CAN_FEATURE_BATCH_RX,
                48_000_000,
                1,
                16,
                1,
                8,
                4,
                1,
                1024,
                1,
            )
        if bm == nulz_gsusb.USB_REQ_VENDOR_IFACE_IN and breq == nulz_gsusb.GS_USB_BREQ_ISOTP_INFO:
            if not self.isotp_supported:
                raise OSError("USB pipe stall")
            return struct.pack(
                "<4sHHIBBH",
                nulz_gsusb.GS_ISOTP_MAGIC,
                nulz_gsusb.GS_ISOTP_PROTOCOL_VER,
                self.max_pdu_size,
                self.isotp_features,
                1 if self.isotp_active else 0,
                self.usb_mps,
                0,
            )
        if (
            bm == nulz_gsusb.USB_REQ_VENDOR_IFACE_OUT
            and breq == nulz_gsusb.GS_USB_BREQ_ISOTP_CONFIG
        ):
            raw = bytes(data_or_len)
            tx_id, rx_id, flags = struct.unpack_from("<III", raw, 0)
            self.isotp_active = bool(flags & nulz_gsusb.GS_ISOTP_CFG_ENABLE)
            self.isotp_cfg_log.append((tx_id, rx_id, flags))
            return len(raw)
        if bm == nulz_gsusb.USB_REQ_VENDOR_IFACE_OUT and breq == nulz_gsusb.GS_USB_BREQ_MODE:
            raw = bytes(data_or_len)
            mode, _flags = struct.unpack("<II", raw)
            if mode == nulz_gsusb.GS_CAN_MODE_RESET:
                self.isotp_active = False
            return len(raw)
        if isinstance(data_or_len, (bytes, bytearray)):
            return len(data_or_len)
        return bytes(int(data_or_len))

    def write(self, _ep: int, data: bytes, timeout=None) -> int:
        del timeout
        raw = bytes(data)
        if self.isotp_active and raw[:2] == nulz_gsusb.GS_ISOTP_PKT_MAGIC:
            _magic, seq, cmd, tx_len, _to_ms = struct.unpack_from("<2sBBHH", raw, 0)
            payload = raw[8 : 8 + tx_len]
            self.isotp_cmds.append((cmd, seq, payload))
            if cmd in (nulz_gsusb.GS_ISOTP_CMD_SEND_ONLY, nulz_gsusb.GS_ISOTP_CMD_FLUSH):
                self._pending_resp.append(
                    struct.pack("<2sBBHH", nulz_gsusb.GS_ISOTP_PKT_MAGIC, seq, 0, 0, 1)
                )
            else:
                nxt = self.isotp_responses.pop(0) if self.isotp_responses else (1, b"")
                if isinstance(nxt, Exception):
                    self._pending_resp.append(nxt)
                else:
                    status, resp_pdu = nxt
                    hdr = struct.pack(
                        "<2sBBHH",
                        nulz_gsusb.GS_ISOTP_PKT_MAGIC,
                        seq,
                        status,
                        len(resp_pdu),
                        5,
                    )
                    self._pending_resp.append(hdr + resp_pdu)
            return len(raw)
        self.raw_writes.append(raw)
        return len(raw)

    def read(self, _ep: int, _size: int, timeout=None) -> bytes:
        del timeout
        if self.isotp_active and self._pending_resp:
            item = self._pending_resp.pop(0)
            if isinstance(item, Exception):
                raise item
            return item
        if self.raw_reads:
            return self.raw_reads.pop(0)
        exc = OSError("Operation timed out")
        exc.errno = 60
        raise exc

    def set_interface_altsetting(self, _intf: int, _alt: int) -> None:
        pass


def _pack_gs_frame(can_id: int, payload: bytes, ts_us: int = 100) -> bytes:
    return struct.pack(
        "<IIBBBB8sI",
        nulz_gsusb.GS_USB_NONE_ECHO_ID,
        can_id,
        len(payload),
        0,
        0,
        0,
        payload.ljust(8, b"\x00"),
        ts_us,
    )


def _make_bus_factory(dev: _FakeCandleLightUsbDevice):
    orig_bus = gs_usb_defs_mod.NativeGsUsbBus

    def _bus_factory(*args, **kwargs):
        kwargs["device"] = dev
        kwargs["macos_ep1_recover"] = False
        return orig_bus(*args, **kwargs)

    return _bus_factory


def _open_conn_with_fake_dev(
    dev: _FakeCandleLightUsbDevice, *, listen_only: bool = False, channel: str = "0"
) -> GsUsbConnection:
    prov = GsUsbTransport(bus_factory=_make_bus_factory(dev))
    cfg = TransportConfig(
        provider_id="gs_usb",
        interface="can",
        channel=channel,
        bitrate=500_000,
        listen_only=listen_only,
    )
    return prov.open(cfg)


def test_gs_usb_transport_registration_capabilities_and_discovery() -> None:
    reg = default_transport_registry()
    prov = reg.get("gs_usb")
    assert isinstance(prov, GsUsbTransport)
    assert prov.provider_id == "gs_usb"
    assert prov.capabilities.can_frames is True
    assert prov.capabilities.raw_tx is True
    assert prov.capabilities.listen_only is False
    assert prov.capabilities.isotp_native is True
    assert prov.supported_interfaces() == ("can",)
    assert prov.live_can_interfaces() == ("can",)
    assert prov.supports_hardware_listen_only() is False
    assert prov.default_config().provider_id == "gs_usb"
    assert prov.default_config().interface == "can"
    assert prov.default_config().channel == "0"

    host = create_plugin_host(include_entry_points=False)
    assert isinstance(host.transports.get("gs_usb"), GsUsbTransport)
    uds_flasher = host.flash_providers.get("j2534.uds")
    assert uds_flasher is not None
    assert "gs_usb" in provider_capabilities(uds_flasher).supported_transports

    dev = _FakeCandleLightUsbDevice(product="canable F072 gs_usb")
    custom_prov = GsUsbTransport(discover_fn=lambda: [dev], bus_factory=_make_bus_factory(dev))
    avail, _detail = custom_prov.is_available()
    assert avail is True
    found = custom_prov.discover()
    assert len(found) == 1
    assert found[0].provider_id == "gs_usb"
    assert found[0].interface == "can"
    assert found[0].channel == "128:5"
    assert found[0].label == "gs_usb: canable F072 gs_usb (128:5)"

    # Verify bus:addr channel string is forwarded intact to NativeGsUsbBus.
    seen_kwargs: list[dict[str, object]] = []

    def _recording_bus_factory(*args, **kwargs):
        del args
        seen_kwargs.append(dict(kwargs))
        return _make_bus_factory(dev)(**kwargs)

    conn = GsUsbTransport(bus_factory=_recording_bus_factory).open(
        TransportConfig(provider_id="gs_usb", interface="can", channel="128:5", bitrate=500_000)
    )
    try:
        assert seen_kwargs[0]["channel"] == "128:5"
        assert conn.supports_nonblocking_burst_drain is False
    finally:
        conn.close()


def test_gs_usb_candlelight_hw_isotp_probe_lazy_arm_raw_can_handoff_and_reconfigure() -> None:
    dev = _FakeCandleLightUsbDevice(isotp_supported=True, max_pdu_size=512)
    dev.raw_reads.append(_pack_gs_frame(0x180, b"\x00\x00\x00\x00\x00\x00\x00\x00"))
    conn = _open_conn_with_fake_dev(dev)
    try:
        # 1. Open probes info without arming HW ISO-TP; raw CAN recv_frame works first.
        assert conn.hardware_isotp_max_pdu_size == 512
        assert conn.prefers_atomic_isotp_request is True
        assert conn.handles_nrc78_in_atomic_request is True
        assert dev.isotp_active is False
        assert dev.isotp_cfg_log == []

        raw_f = conn.recv_frame(timeout_s=0.05)
        assert raw_f is not None
        assert raw_f.arbitration_id == 0x180

        # 2. IsoTpRequestClient auto-enables HW ISO-TP, exposes max_pdu_size,
        #    and uses atomic CMD_REQUEST.
        client = IsoTpRequestClient(conn, tx_id=0x7E0, rx_id=0x7E8)
        assert client.use_hardware_isotp is True
        assert client.hardware_isotp_max_pdu_size == 512

        dev.isotp_responses.extend(
            [
                (nulz_gsusb.GS_ISOTP_OK, b"\x50\xc0"),
                (nulz_gsusb.GS_ISOTP_OK, b"\x61\x10" + b"\xaa" * 20),
            ]
        )
        assert client.request(b"\x10\xc0", timeout_s=1.0) == b"\x50\xc0"
        assert client.request(b"\x21\x10", timeout_s=1.0) == b"\x61\x10" + b"\xaa" * 20
        assert dev.isotp_active is True
        # Armed once and reused for identical (tx_id, rx_id).
        assert len(dev.isotp_cfg_log) == 1
        assert dev.isotp_cfg_log[0][:2] == (0x7E0, 0x7E8)
        assert [c[0] for c in dev.isotp_cmds] == [
            nulz_gsusb.GS_ISOTP_CMD_REQUEST,
            nulz_gsusb.GS_ISOTP_CMD_REQUEST,
        ]

        # 3. handle_nrc78=False bypasses firmware NRC-0x78 loop via send_only + recv_only,
        #    and explicit conn.flush() sends GS_ISOTP_CMD_FLUSH while armed.
        dev.isotp_responses.append((nulz_gsusb.GS_ISOTP_OK, b"\x7f\x22\x78"))
        raw_pending = client.request(b"\x22\xf1\x90", timeout_s=1.0, handle_nrc78=False)
        assert raw_pending == b"\x7f\x22\x78"
        assert [c[0] for c in dev.isotp_cmds[-2:]] == [
            nulz_gsusb.GS_ISOTP_CMD_SEND_ONLY,
            nulz_gsusb.GS_ISOTP_CMD_RECV_ONLY,
        ]
        conn.flush()
        assert dev.isotp_cmds[-1][0] == nulz_gsusb.GS_ISOTP_CMD_FLUSH

        # 4. Switching CAN ID pair (e.g., DTC scan across modules) cleanly disarms and re-arms.
        tcm_client = IsoTpRequestClient(conn, tx_id=0x7E1, rx_id=0x7E9)
        dev.isotp_responses.append((nulz_gsusb.GS_ISOTP_OK, b"\x59\x02\x00"))
        assert tcm_client.request(b"\x19\x02\xff", timeout_s=1.0) == b"\x59\x02\x00"
        assert [
            (tx, rx, bool(fl & nulz_gsusb.GS_ISOTP_CFG_ENABLE)) for tx, rx, fl in dev.isotp_cfg_log
        ] == [
            (0x7E0, 0x7E8, True),
            (0x7E0, 0x7E8, False),
            (0x7E1, 0x7E9, True),
        ]

        # 5. Calling recv_frame() or send_frame() disarms HW ISO-TP cleanly and resumes raw CAN.
        dev.raw_reads.append(_pack_gs_frame(0x6F0, b"\x01\x02\x03\x04"))
        resumed = conn.recv_frame(timeout_s=0.05)
        assert resumed is not None
        assert resumed.arbitration_id == 0x6F0
        assert dev.isotp_active is False

        conn.send_frame(0x6FF, b"\xaa\xbb")
        assert len(dev.raw_writes) == 1
    finally:
        conn.close()
    assert dev.isotp_active is False


def test_gs_usb_candlelight_hw_isotp_error_translation() -> None:
    dev = _FakeCandleLightUsbDevice(isotp_supported=True, max_pdu_size=512)
    conn = _open_conn_with_fake_dev(dev)
    client = IsoTpRequestClient(conn, tx_id=0x7E0, rx_id=0x7E8)
    try:
        # 1. Hardware timeout -> IsoTpTimeoutError (wrapped as ProtocolError.__cause__).
        dev.isotp_responses.append((nulz_gsusb.GS_ISOTP_ERR_TIMEOUT, b""))
        with pytest.raises(ProtocolError) as exc_to:
            client.request(b"\x10\xc0", timeout_s=0.2)
        assert isinstance(exc_to.value.__cause__, IsoTpTimeoutError)

        # recv_isotp returns None on timeout per TransportConnection contract.
        dev.isotp_responses.append((nulz_gsusb.GS_ISOTP_ERR_TIMEOUT, b""))
        assert conn.recv_isotp(0x7E8, timeout_s=0.2) is None

        # 2. Framing/sequence error -> retryable IsoTpError (NOT fatal TransportError).
        dev.isotp_responses.append((nulz_gsusb.GS_ISOTP_ERR_SEQ, b""))
        with pytest.raises(ProtocolError) as exc_seq:
            client.request(b"\x21\x10", timeout_s=0.2)
        assert isinstance(exc_seq.value.__cause__, IsoTpError)
        assert not isinstance(exc_seq.value.__cause__, IsoTpTimeoutError)

        # 3. USB disconnect -> fatal TransportError.
        dev.isotp_responses.append(_FakeUsbDisconnectError("No such device"))
        with pytest.raises(ProtocolError) as exc_disc:
            client.request(b"\x21\x10", timeout_s=0.2)
        assert isinstance(exc_disc.value.__cause__, TransportError)
    finally:
        conn.close()


def test_gs_usb_stock_firmware_listen_only_and_no_nrc78_feature_bit() -> None:
    # 1. Stock firmware (STALL on GS_USB_BREQ_ISOTP_INFO) stays on software ISO-TP.
    stock_dev = _FakeCandleLightUsbDevice(isotp_supported=False)
    stock_conn = _open_conn_with_fake_dev(stock_dev)
    try:
        assert stock_conn.hardware_isotp_max_pdu_size is None
        assert stock_conn.prefers_atomic_isotp_request is False
        client = IsoTpRequestClient(stock_conn, tx_id=0x7E0, rx_id=0x7E8)
        assert client.use_hardware_isotp is False
        with pytest.raises(NotImplementedError):
            stock_conn.send_isotp(0x7E0, b"\x3e\x00")
        with pytest.raises(NotImplementedError):
            stock_conn.recv_isotp(0x7E8)
    finally:
        stock_conn.close()

    # 2. listen_only=True never probes or arms HW ISO-TP even on patched firmware.
    lo_dev = _FakeCandleLightUsbDevice(isotp_supported=True)
    lo_conn = _open_conn_with_fake_dev(lo_dev, listen_only=True)
    try:
        assert nulz_gsusb.GS_USB_BREQ_ISOTP_INFO not in lo_dev.ctrl_log
        assert lo_conn.hardware_isotp_max_pdu_size is None
        assert lo_conn.prefers_atomic_isotp_request is False
        with pytest.raises(TransportError, match="listen-only"):
            lo_conn.request_isotp(0x7E0, 0x7E8, b"\x3e\x00")
    finally:
        lo_conn.close()

    # 3. Patched firmware lacking GS_ISOTP_FEAT_NRC78 uses send_isotp + recv_isotp so
    #    IsoTpRequestClient loops over NRC 0x78 in host Python.
    no_nrc_dev = _FakeCandleLightUsbDevice(
        isotp_supported=True,
        isotp_features=nulz_gsusb.GS_ISOTP_FEAT_HW_FILTER,
    )
    no_nrc_conn = _open_conn_with_fake_dev(no_nrc_dev)
    try:
        assert no_nrc_conn.hardware_isotp_max_pdu_size == 512
        assert no_nrc_conn.prefers_atomic_isotp_request is False
        client_no_nrc = IsoTpRequestClient(no_nrc_conn, tx_id=0x7E0, rx_id=0x7E8)
        assert client_no_nrc.use_hardware_isotp is True
        no_nrc_dev.isotp_responses.extend(
            [
                (nulz_gsusb.GS_ISOTP_OK, b"\x7f\x31\x78"),
                (nulz_gsusb.GS_ISOTP_OK, b"\x71\x81\x00"),
            ]
        )
        assert client_no_nrc.request(b"\x31\x81", timeout_s=1.0) == b"\x71\x81\x00"
        assert [c[0] for c in no_nrc_dev.isotp_cmds] == [
            nulz_gsusb.GS_ISOTP_CMD_SEND_ONLY,
            nulz_gsusb.GS_ISOTP_CMD_RECV_ONLY,
            nulz_gsusb.GS_ISOTP_CMD_RECV_ONLY,
        ]
    finally:
        no_nrc_conn.close()


def test_gs_usb_deferred_open_extended_id_inference_and_raw_flush() -> None:
    dev = _FakeCandleLightUsbDevice(isotp_supported=True, max_pdu_size=512)
    cfg = TransportConfig(
        provider_id="gs_usb",
        interface="can",
        channel="0",
        bitrate=500_000,
    )
    conn = GsUsbConnection(cfg, bus_factory=_make_bus_factory(dev))
    # 1. ProtocolSession constructed before conn.open() still activates HW ISO-TP once opened.
    sess = UdsSession(conn, tx_id=0x7E0, rx_id=0x7E8)
    assert sess._client.use_hardware_isotp is False

    dev.isotp_responses.append((nulz_gsusb.GS_ISOTP_OK, b"\x62\xf1\x90TESTVIN"))
    with sess:
        assert sess._client.use_hardware_isotp is True
        assert sess.read_data_by_identifier([0xF190]) == b"\xf1\x90TESTVIN"
        assert [c[0] for c in dev.isotp_cmds] == [nulz_gsusb.GS_ISOTP_CMD_REQUEST]

        # 2. 29-bit CAN IDs automatically infer GS_ISOTP_CFG_EXTENDED_ID without truncation.
        dev.isotp_responses.append((nulz_gsusb.GS_ISOTP_OK, b"\x50\x03"))
        assert conn.request_isotp(0x18DA11F1, 0x18DAF111, b"\x10\x03") == b"\x50\x03"
        ext_tx, ext_rx, ext_flags = dev.isotp_cfg_log[-1]
        assert (ext_tx, ext_rx) == (0x18DA11F1, 0x18DAF111)
        assert bool(ext_flags & nulz_gsusb.GS_ISOTP_CFG_EXTENDED_ID) is True

        # 3. Raw CAN flush() clears buffered batch RX frames without USB I/O.
        batched = _pack_gs_frame(0x180, b"\x11" * 8) + _pack_gs_frame(0x180, b"\x22" * 8)
        dev.raw_reads.append(batched)
        first = conn.recv_frame(timeout_s=0.05)
        assert first is not None
        assert first.data == b"\x11" * 8
        assert dev.isotp_active is False
        conn.flush()
        assert conn.recv_frame(timeout_s=0.05) is None


def test_uds_flash_provider_clamps_chunks_to_hardware_isotp_max_pdu_size() -> None:
    dev = _FakeCandleLightUsbDevice(isotp_supported=True, max_pdu_size=512)
    written_mem = bytearray()
    tx_pdu_lens: list[int] = []
    read_req_lens: list[int] = []
    orig_write = dev.write

    def _uds_responder(_ep: int, data: bytes, timeout=None) -> int:
        raw = bytes(data)
        if dev.isotp_active and raw[:2] == nulz_gsusb.GS_ISOTP_PKT_MAGIC:
            _magic, _seq, cmd, tx_len, _to_ms = struct.unpack_from("<2sBBHH", raw, 0)
            pdu = raw[8 : 8 + tx_len]
            if cmd == nulz_gsusb.GS_ISOTP_CMD_REQUEST:
                assert len(pdu) <= dev.max_pdu_size
                sid = pdu[0]
                if sid == 0x10:
                    dev.isotp_responses.append((nulz_gsusb.GS_ISOTP_OK, bytes((0x50, pdu[1]))))
                elif sid == 0x34:
                    # ECU advertises 2048-byte maxNumberOfBlockLength (> adapter 512 B cap).
                    dev.isotp_responses.append(
                        (nulz_gsusb.GS_ISOTP_OK, bytes((0x74, 0x20, 0x08, 0x00)))
                    )
                elif sid == 0x36:
                    tx_pdu_lens.append(len(pdu))
                    written_mem.extend(pdu[2:])
                    dev.isotp_responses.append((nulz_gsusb.GS_ISOTP_OK, bytes((0x76, pdu[1]))))
                elif sid == 0x37:
                    dev.isotp_responses.append((nulz_gsusb.GS_ISOTP_OK, b"\x77"))
                elif sid == 0x23:
                    addr = int.from_bytes(pdu[2:6], "big")
                    size = int.from_bytes(pdu[6:8], "big")
                    read_req_lens.append(size)
                    chunk = bytes(written_mem[addr : addr + size])
                    assert 1 + len(chunk) <= dev.max_pdu_size
                    dev.isotp_responses.append((nulz_gsusb.GS_ISOTP_OK, b"\x63" + chunk))
        return orig_write(_ep, data, timeout=timeout)

    conn = _open_conn_with_fake_dev(dev)
    image = bytes(i & 0xFF for i in range(1024))
    prov = UdsFlashProvider(
        UdsFlashConfig(
            rom_size=len(image),
            block_size=len(image),
            read_chunk_size=1024,
            transfer_chunk_size=1024,
            read_alfid=0x24,
            erase_routine_id=None,
            check_memory_routine_id=None,
            reset_after_write=False,
            hardware_qualified=True,
        )
    )
    try:
        with mock.patch.object(dev, "write", side_effect=_uds_responder):
            res = prov.write_rom(conn, image, confirmed=True)
            assert res.ok is True
            assert bytes(written_mem) == image
            assert tx_pdu_lens == [512, 512, 6]

            readback = prov.read_rom(conn)
            assert readback == image
            assert read_req_lens == [511, 511, 2]
    finally:
        conn.close()


def test_gs_usb_hung_ep0_propagates_to_bus_and_skips_release_on_close() -> None:
    gate = threading.Event()
    try:
        # 1. Hung GS_USB_BREQ_ISOTP_INFO during open() raises TransportError, leaves
        #    connection closed, and never calls release_fn() while EP0 thread is blocked.
        released_open: list[bool] = []

        class _HungProbeDev(_FakeCandleLightUsbDevice):
            def ctrl_transfer(
                self, bm: int, breq: int, _wval: int, _widx: int, data_or_len, timeout=None
            ):
                if (
                    bm == nulz_gsusb.USB_REQ_VENDOR_IFACE_IN
                    and breq == nulz_gsusb.GS_USB_BREQ_ISOTP_INFO
                ):
                    gate.wait(timeout=2.0)
                return super().ctrl_transfer(bm, breq, _wval, _widx, data_or_len, timeout=timeout)

        dev_open = _HungProbeDev(isotp_supported=True)

        def _open_bus_factory(*args, **kwargs):
            kwargs["device"] = dev_open
            kwargs["macos_ep1_recover"] = False
            kwargs["ep0_hard_timeout_s"] = 0.08
            kwargs["release_fn"] = lambda: released_open.append(True)
            return gs_usb_defs_mod.NativeGsUsbBus(*args, **kwargs)

        cfg = TransportConfig(provider_id="gs_usb", interface="can", channel="0", bitrate=500_000)
        conn_open = GsUsbConnection(cfg, bus_factory=_open_bus_factory)
        with pytest.raises(TransportError):
            conn_open.open()
        assert conn_open.is_open is False
        assert conn_open.bus is None
        assert released_open == []

        # 2. Hung GS_USB_BREQ_ISOTP_CONFIG during arm marks bus._ep0_hung so close()
        #    skips release_fn() (preventing concurrent libusb_close UAF on macOS).
        released_arm: list[bool] = []

        class _HungArmDev(_FakeCandleLightUsbDevice):
            def ctrl_transfer(
                self, bm: int, breq: int, _wval: int, _widx: int, data_or_len, timeout=None
            ):
                if (
                    bm == nulz_gsusb.USB_REQ_VENDOR_IFACE_OUT
                    and breq == nulz_gsusb.GS_USB_BREQ_ISOTP_CONFIG
                ):
                    gate.wait(timeout=2.0)
                return super().ctrl_transfer(bm, breq, _wval, _widx, data_or_len, timeout=timeout)

        dev_arm = _HungArmDev(isotp_supported=True)

        def _arm_bus_factory(*args, **kwargs):
            kwargs["device"] = dev_arm
            kwargs["macos_ep1_recover"] = False
            kwargs["ep0_hard_timeout_s"] = 0.08
            kwargs["release_fn"] = lambda: released_arm.append(True)
            return gs_usb_defs_mod.NativeGsUsbBus(*args, **kwargs)

        conn_arm = GsUsbConnection(cfg, bus_factory=_arm_bus_factory)
        conn_arm.open()
        with pytest.raises(TransportError):
            conn_arm.request_isotp(0x7E0, 0x7E8, b"\x3e\x00")
        conn_arm.close()
        assert released_arm == []
    finally:
        gate.set()
