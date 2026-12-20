"""Unit and integration tests for Nissan RE5R05A Bosch MPC555 TCM K-Line flasher plugin."""

from __future__ import annotations

from collections import deque
import ctypes
from pathlib import Path
import struct

import pytest

from tools.can_dashboard.flashing.engine import FlashStateMachine
from tools.can_dashboard.plugins.builtins import create_plugin_host
from tools.can_dashboard.plugins.flashers.nissan_tcm import (
    KWP_INIT_BAUDRATE,
    KWP_TCM_TARGET_ADDR,
    KWP_TESTER_SOURCE_ADDR,
    MPC555_ROM_SIZE,
    NISSAN_TCM_PLUGIN_ID,
    NISSAN_TCM_PROVIDER_ID,
    BoschMpc555TcmSimulator,
    NissanTcmFlashPlugin,
    NissanTcmMpc555Client,
    NissanTcmMpc555Config,
    NissanTcmMpc555FlashProvider,
    build_synthetic_mpc555_rom,
    crc16_xmodem,
    decode_kwp2000_frame,
    encode_kwp2000_frame,
    mpc555_app_sum16,
    verify_mpc555_image_checksums,
)
from tools.can_dashboard.plugins.sdk import verify_plugin_contract
from tools.can_dashboard.protocols.base import ProtocolError
from tools.can_dashboard.transport.base import (
    TransportCapabilities,
    TransportConfig,
    TransportConnection,
)
from tools.can_dashboard.transport.j2534 import (
    J2534_CFG_DATA_RATE,
    J2534_ERR_BUFFER_EMPTY,
    J2534_IOCTL_CLEAR_RX_BUFFER,
    J2534_IOCTL_CLEAR_TX_BUFFER,
    J2534_IOCTL_FAST_INIT,
    J2534_IOCTL_READ_VBATT,
    J2534_IOCTL_SET_CONFIG,
    J2534_PROTOCOL_ISO14230,
    J2534_STATUS_NOERROR,
    J2534Transport,
    PASSTHRU_MSG,
    SCONFIG_LIST,
)


class _FakeJ2534Mpc555Dll:
    """Fake SAE J2534-1 PassThru DLL emulating Scanmatik SM2 Pro on ISO 14230 K-Line."""

    def __init__(
        self,
        sim: BoschMpc555TcmSimulator,
        *,
        vbatt_mv: int = 12_600,
        fast_init_in_rx_queue: bool = False,
        inject_nrc78_once: bool = False,
    ) -> None:
        self.sim = sim
        self.vbatt_mv = vbatt_mv
        self.fast_init_in_rx_queue = fast_init_in_rx_queue
        self.inject_nrc78_once = inject_nrc78_once
        self.rx_queue: deque[bytes] = deque()
        self.connected_protocol: int | None = None
        self.baudrate: int = KWP_INIT_BAUDRATE
        self.set_config_calls: list[tuple[int, int]] = []
        self.fast_init_count = 0

    def PassThruOpen(self, _name_ptr, dev_id_ptr) -> int:
        dev_id_ptr._obj.value = 1
        return J2534_STATUS_NOERROR

    def PassThruClose(self, _dev_id: int) -> int:
        return J2534_STATUS_NOERROR

    def PassThruConnect(self, _dev_id: int, proto: int, _flags: int, baud: int, ch_id_ptr) -> int:
        self.connected_protocol = int(proto)
        self.baudrate = int(baud)
        ch_id_ptr._obj.value = 11
        return J2534_STATUS_NOERROR

    def PassThruDisconnect(self, _ch_id: int) -> int:
        return J2534_STATUS_NOERROR

    def PassThruStartMsgFilter(self, _ch_id, _ftype, _mask, _pat, _fc, fid_ptr) -> int:
        fid_ptr._obj.value = 1
        return J2534_STATUS_NOERROR

    def PassThruStopMsgFilter(self, _ch_id: int, _fid: int) -> int:
        return J2534_STATUS_NOERROR

    def PassThruGetLastError(self, _buf) -> int:
        return J2534_STATUS_NOERROR

    def _encode_resp_no_cs(self, payload: bytes) -> bytes:
        return encode_kwp2000_frame(
            payload,
            target=KWP_TESTER_SOURCE_ADDR,
            source=KWP_TCM_TARGET_ADDR,
            include_checksum=False,
        )

    def PassThruIoctl(self, _ch_or_dev: int, ioctl_id: int, in_ptr, out_ptr) -> int:
        if ioctl_id == J2534_IOCTL_READ_VBATT:
            out_ptr._obj.value = self.vbatt_mv
            return J2534_STATUS_NOERROR
        if ioctl_id in (J2534_IOCTL_CLEAR_RX_BUFFER, J2534_IOCTL_CLEAR_TX_BUFFER):
            if ioctl_id == J2534_IOCTL_CLEAR_RX_BUFFER:
                self.rx_queue.clear()
            return J2534_STATUS_NOERROR
        if ioctl_id == J2534_IOCTL_SET_CONFIG:
            cfg_list: SCONFIG_LIST = in_ptr._obj
            for i in range(int(cfg_list.NumOfParams)):
                item = cfg_list.ConfigPtr[i]
                param, val = int(item.Parameter), int(item.Value)
                self.set_config_calls.append((param, val))
                if param == J2534_CFG_DATA_RATE:
                    self.baudrate = val
            return J2534_STATUS_NOERROR
        if ioctl_id == J2534_IOCTL_FAST_INIT:
            self.fast_init_count += 1
            tx_msg: PASSTHRU_MSG = in_ptr._obj
            tx_raw = bytes(tx_msg.Data[: int(tx_msg.DataSize)])
            req_payload = decode_kwp2000_frame(tx_raw, has_checksum=False)
            resp_payload = self.sim.handle_payload(req_payload)
            resp_raw = self._encode_resp_no_cs(resp_payload)
            if self.fast_init_in_rx_queue:
                self.rx_queue.append(resp_raw)
                out_ptr._obj.DataSize = 0
            else:
                rx_msg: PASSTHRU_MSG = out_ptr._obj
                rx_msg.ProtocolID = J2534_PROTOCOL_ISO14230
                rx_msg.DataSize = len(resp_raw)
                for idx, b in enumerate(resp_raw):
                    rx_msg.Data[idx] = b
            return J2534_STATUS_NOERROR
        return J2534_STATUS_NOERROR

    def PassThruWriteMsgs(self, _ch_id: int, msgs_ptr, _num_ptr, _timeout_ms: int) -> int:
        tx_msg: PASSTHRU_MSG = msgs_ptr._obj
        tx_raw = bytes(tx_msg.Data[: int(tx_msg.DataSize)])
        req_payload = decode_kwp2000_frame(tx_raw, has_checksum=False)
        if self.baudrate != self.sim.baudrate:
            return J2534_STATUS_NOERROR
        if self.inject_nrc78_once and req_payload:
            self.inject_nrc78_once = False
            self.rx_queue.append(self._encode_resp_no_cs(bytes((0x7F, req_payload[0], 0x78))))
        resp_payload = self.sim.handle_payload(req_payload)
        if resp_payload:
            self.rx_queue.append(self._encode_resp_no_cs(resp_payload))
        return J2534_STATUS_NOERROR

    def PassThruReadMsgs(self, _ch_id: int, msgs_ptr, num_ptr, _timeout_ms: int) -> int:
        if not self.rx_queue:
            num_ptr._obj.value = 0
            return J2534_ERR_BUFFER_EMPTY
        raw = self.rx_queue.popleft()
        rx_msg: PASSTHRU_MSG = msgs_ptr._obj
        rx_msg.ProtocolID = J2534_PROTOCOL_ISO14230
        rx_msg.RxStatus = 0
        rx_msg.DataSize = len(raw)
        for idx, b in enumerate(raw):
            rx_msg.Data[idx] = b
        num_ptr._obj.value = 1
        return J2534_STATUS_NOERROR


class _RawSerialKlineSimConnection(TransportConnection):
    """Raw byte-stream K-Line connection (like FTDI KKL) backed by BoschMpc555TcmSimulator."""

    def __init__(self, sim: BoschMpc555TcmSimulator) -> None:
        super().__init__(
            TransportConfig(
                provider_id="serial-kline",
                interface="kline",
                channel="COM4",
                bitrate=KWP_INIT_BAUDRATE,
                protocol="kline",
            )
        )
        self.sim = sim
        self.baudrate = KWP_INIT_BAUDRATE
        self._rx = bytearray()

    @property
    def capabilities(self) -> TransportCapabilities:
        return TransportCapabilities(kline_bytes=True)

    def open(self) -> None:
        self._open = True

    def close(self) -> None:
        self._open = False

    def flush(self) -> None:
        self._rx.clear()

    def set_baudrate(self, baudrate: int) -> None:
        self.baudrate = int(baudrate)

    def fast_init(self, request: bytes | None = None) -> bytes | None:
        if request is not None:
            self.write_bytes(request, strip_echo=True)
        return None

    def write_bytes(self, data: bytes, *, strip_echo: bool = True) -> int:
        del strip_echo
        req_payload = decode_kwp2000_frame(bytes(data), has_checksum=True)
        if self.baudrate == self.sim.baudrate:
            resp_payload = self.sim.handle_payload(req_payload)
            if resp_payload:
                self._rx.extend(
                    encode_kwp2000_frame(
                        resp_payload,
                        target=KWP_TESTER_SOURCE_ADDR,
                        source=KWP_TCM_TARGET_ADDR,
                        include_checksum=True,
                    )
                )
        return len(data)

    def read_bytes(self, size: int, timeout_s: float = 0.2) -> bytes:
        del timeout_s
        out = bytes(self._rx[:size])
        del self._rx[: len(out)]
        return out


def _fast_provider(
    *,
    read_baudrate: int = KWP_INIT_BAUDRATE,
    rom_size: int = MPC555_ROM_SIZE,
) -> NissanTcmMpc555FlashProvider:
    t = [0.0]

    def _clk() -> float:
        t[0] += 0.001
        return t[0]

    cfg = NissanTcmMpc555Config(
        read_baudrate=read_baudrate,
        rom_size=rom_size,
        idle_before_init_s=0.0,
        post_baud_delay_s=0.0,
        timeout_s=0.2,
    )
    return NissanTcmMpc555FlashProvider(config=cfg, clock=_clk, sleep=lambda _s: None)


def test_builtin_host_and_sdk_contract_for_nissan_tcm_plugin() -> None:
    plugin = NissanTcmFlashPlugin()
    report = verify_plugin_contract(plugin)
    assert report.passed, report.issues

    host = create_plugin_host(include_vq_defaults=True, include_flashers=True)
    assert NISSAN_TCM_PLUGIN_ID in host.loaded_plugin_ids()
    prov = host.flash_providers.get(NISSAN_TCM_PROVIDER_ID)
    assert isinstance(prov, NissanTcmMpc555FlashProvider)

    caps = prov.capabilities()
    assert caps.supports_read is True
    assert caps.supports_verify is True
    assert caps.supports_write is False
    assert caps.supports_block_write is False
    assert caps.supports_recovery is False
    assert caps.read_only_default is True
    assert caps.expected_rom_sizes == (MPC555_ROM_SIZE,)
    assert caps.protected_prefix_bytes == 0x10000
    assert caps.supported_transports == ("j2534", "serial-kline")

    j2534_cfg = prov.preferred_transport_config("j2534", r"C:\Program Files\Scanmatik\smj2534.dll")
    assert j2534_cfg is not None
    assert j2534_cfg.interface == "iso14230"
    assert j2534_cfg.protocol == "iso14230"
    assert j2534_cfg.bitrate == 10_400


def test_silicon_exact_crc16_xmodem_and_mpc555_block_descriptors() -> None:
    # Exact vectors from unpacked 3102062368.dat (31000-JK04D, Bosch MPC555):
    assert crc16_xmodem(b"COBB0202" + struct.pack(">IH", 0x0005FF6C, 0xFFFF)) == 0x79EF
    assert crc16_xmodem(b"DAC14933" + struct.pack(">IH", 0x0006FFEC, 0xFFFF)) == 0x41D7
    assert crc16_xmodem(b"DAC14933" + struct.pack(">IH", 0x00060080, 0xFFFF)) == 0xE47E

    rom = build_synthetic_mpc555_rom()
    rep = verify_mpc555_image_checksums(rom)
    assert rep.valid is True
    assert len(rep.domains) == 4
    assert mpc555_app_sum16(rom) == (sum(rom[0x10000:0x70000]) & 0xFFFF)

    corrupted = bytearray(rom)
    corrupted[0x060080] ^= 0xFF
    bad_rep = verify_mpc555_image_checksums(bytes(corrupted))
    assert bad_rep.valid is False
    assert [d.key for d in bad_rep.mismatches] == ["cal_start"]


def test_j2534_iso14230_identify_full_448k_dump_and_verify(tmp_path: Path) -> None:
    stock = build_synthetic_mpc555_rom()
    sim = BoschMpc555TcmSimulator(stock)
    fake_dll = _FakeJ2534Mpc555Dll(sim, vbatt_mv=12_650, inject_nrc78_once=True)
    tp = J2534Transport(dll_loader=lambda _path: fake_dll)

    prov = _fast_provider(read_baudrate=57_600)
    cfg = prov.preferred_transport_config("j2534", "smj2534.dll")
    assert cfg is not None
    conn = tp.open(cfg)
    try:
        assert conn.protocol_id == J2534_PROTOCOL_ISO14230
        assert conn.has_hardware_checksum is True

        ident = prov.identify_ecu(conn)
        assert ident.mcu == "MPC555"
        assert ident.rom_size == MPC555_ROM_SIZE
        assert ident.ecu_id == "62368"
        assert ident.rom_id == "62368_RX2501"
        assert ident.battery_voltage == pytest.approx(12.65, abs=0.01)
        assert ident.extra["app_header"] == "CBBB0202"
        assert ident.extra["cal_header"] == "DAC14933"
        assert ident.extra["boot_readable"] == "yes"
        assert ident.extra["boot_head"].startswith("48000118")

        fsm = FlashStateMachine()
        out_path = tmp_path / "31000_JK04C_stock.bin"
        read_out = fsm.read_rom(prov, conn, output_path=out_path)
        assert read_out.ok is True
        assert read_out.rom_bytes == stock
        assert out_path.read_bytes() == stock
        # Baud rate switched up to 57600 during dump and restored to 10400 on stop.
        assert (J2534_CFG_DATA_RATE, 57_600) in fake_dll.set_config_calls
        assert fake_dll.baudrate == KWP_INIT_BAUDRATE
        assert sim.comm_active is False

        ver_out = fsm.verify_rom(prov, conn, stock)
        assert ver_out.ok is True
    finally:
        conn.close()


def test_j2534_fast_init_rx_queue_baud_fallback_and_retry() -> None:
    stock = build_synthetic_mpc555_rom()
    # Reject baud switch and drop one read frame at offset 0x00003E -> must fall back & retry cleanly.
    sim = BoschMpc555TcmSimulator(
        stock,
        allow_baud_switch=False,
        fail_read_offsets={62: 1},
    )
    fake_dll = _FakeJ2534Mpc555Dll(sim, fast_init_in_rx_queue=True)
    tp = J2534Transport(dll_loader=lambda _path: fake_dll)

    prov = _fast_provider(read_baudrate=38_400, rom_size=512)
    cfg = prov.preferred_transport_config("j2534", "smj2534.dll")
    assert cfg is not None
    conn = tp.open(cfg)
    try:
        data = prov.read_rom(conn)
        assert data == stock[:512]
        assert fake_dll.baudrate == KWP_INIT_BAUDRATE
    finally:
        conn.close()


def test_serial_kline_raw_stream_read_and_abort() -> None:
    stock = build_synthetic_mpc555_rom()
    sim = BoschMpc555TcmSimulator(stock)
    conn = _RawSerialKlineSimConnection(sim)
    conn.open()

    prov = _fast_provider(read_baudrate=38_400, rom_size=1024)
    data = prov.read_rom(conn)
    assert data == stock[:1024]
    assert conn.baudrate == KWP_INIT_BAUDRATE

    # Abort via FlashStateMachine mid-read must return aborted state cleanly.
    fsm = FlashStateMachine()

    def _abort_on_second(prog) -> None:
        if prog.bytes_done >= 62:
            fsm.abort()

    out = fsm.read_rom(prov, conn, on_progress=_abort_on_second)
    assert out.ok is False
    assert out.state == "aborted"
    assert sim.comm_active is False


def test_sid23_bounds_and_kwp_checksum_validation() -> None:
    stock = build_synthetic_mpc555_rom()
    sim = BoschMpc555TcmSimulator(stock)
    conn = _RawSerialKlineSimConnection(sim)
    conn.open()
    client = NissanTcmMpc555Client(
        conn,
        NissanTcmMpc555Config(idle_before_init_s=0.0, post_baud_delay_s=0.0),
        sleep=lambda _s: None,
    )
    client.start_communication()
    # Reading beyond 448 KiB flash returns NRC 0x31
    with pytest.raises(ProtocolError, match="NRC 0x31"):
        client.read_memory(0x070000, 16)
    # Corrupted checksum rejected
    bad_frame = bytearray(encode_kwp2000_frame(b"\x63\xAA", include_checksum=True))
    bad_frame[-1] ^= 0x01
    with pytest.raises(ProtocolError, match="checksum mismatch"):
        decode_kwp2000_frame(bytes(bad_frame), has_checksum=True)
