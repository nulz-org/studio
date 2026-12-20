"""Unit and integration tests for the Nissan TCM plugin (RE5R05A Bosch MPC555 K-Line)."""

from __future__ import annotations

from collections import deque
from pathlib import Path
import struct
from typing import Mapping

import pytest

from tools.can_dashboard.flashing.engine import FlashStateMachine
from tools.can_dashboard.plugins.builtins import create_plugin_host
from tools.can_dashboard.plugins.nissan_tcm import (
    MPC555_ROM_SIZE,
    NISSAN_TCM_MPC555_PROVIDER_ID,
    NISSAN_TCM_PLUGIN_ID,
    NissanTcmMpc555Config,
    NissanTcmMpc555FlashProvider,
    NissanTcmPlugin,
    crc16_xmodem,
    mpc555_app_sum16,
    verify_mpc555_image_checksums,
)
from tools.can_dashboard.plugins.nissan_tcm.kwp2000 import (
    KWP_INIT_BAUDRATE,
    KWP_SID_ACCESS_TIMING,
    KWP_SID_NEGATIVE_RESPONSE,
    KWP_SID_READ_ECU_ID,
    KWP_SID_READ_MEM_BY_ADDR,
    KWP_SID_START_COMM,
    KWP_SID_START_SESSION,
    KWP_SID_STOP_COMM,
    KWP_SID_TESTER_PRESENT,
    Kwp2000KlineClient,
    decode_kwp2000_frame,
    encode_kwp2000_frame,
)
from tools.can_dashboard.plugins.nissan_tcm.re5r05a_mpc555 import (
    KWP_SESSION_DEFAULT,
    KWP_TCM_TARGET_ADDR,
    KWP_TESTER_SOURCE_ADDR,
    MPC555_BAUD_IDS,
    MPC555_MAX_READ_CHUNK,
    MPC555_RAM_END,
    MPC555_RAM_START,
    _read_memory_chunk,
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
    J2534_CFG_P3_MIN,
    J2534_CFG_P4_MIN,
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


def build_synthetic_mpc555_rom(
    *,
    sw_id: str = " 62368",
    cal_suffix: str = "RX2501",
    cal_tag: str = "DAC14933",
    boot_magic: bytes = b"\x48\x00\x01\x18",
) -> bytes:
    """Build a valid 448 KiB synthetic Bosch MPC555 TCM ROM image with valid CRC-16 descriptors."""
    rom = bytearray(0xFF for _ in range(MPC555_ROM_SIZE))
    rom[0x000000 : 0x000000 + len(boot_magic)] = boot_magic
    for i in range(len(boot_magic), 0x100):
        rom[i] = (i * 13 + 7) & 0xFF
    rom[0x010080:0x010088] = b"CBBB0202"
    struct.pack_into(">IHH", rom, 0x010088, 0x000107C8, 0xFFFF, 0xC0AF)
    for i in range(0x010800, 0x012000):
        rom[i] = (i * 5 + 11) & 0xFF
    rom[0x054E0C:0x054E0E] = b"\x01\x08"
    rom[0x054E6B:0x054E71] = sw_id.encode("ascii")[:6].ljust(6, b" ")
    rom[0x054E71:0x054E77] = cal_suffix.encode("ascii")[:6].ljust(6, b" ")
    for i in range(0x060100, 0x061000):
        rom[i] = (i * 3 + 19) & 0xFF

    descriptors = (
        (0x0107DC, b"COBB0202", 0x0005FF6C),
        (0x05FF6C, b"COBB0202", 0x000107DC),
        (0x060080, cal_tag.encode("ascii")[:8].ljust(8, b" "), 0x0006FFEC),
        (0x06FFEC, cal_tag.encode("ascii")[:8].ljust(8, b" "), 0x00060080),
    )
    for offset, tag, peer in descriptors:
        body = tag + struct.pack(">IH", peer, 0xFFFF)
        crc = crc16_xmodem(body)
        rom[offset : offset + 14] = body
        struct.pack_into(">H", rom, offset + 14, crc)
    return bytes(rom)


class BoschMpc555TcmSimulator:
    """In-memory silicon-faithful Bosch MPC555 K-Line KWP2000 TCM responder for testing."""

    def __init__(
        self,
        rom: bytes | bytearray,
        *,
        ram: bytes | bytearray | None = None,
        allow_baud_switch: bool = True,
        allow_sid23: bool = True,
        fail_read_offsets: Mapping[int, int] | None = None,
        drop_after_offset_at_high_baud: int | None = None,
    ) -> None:
        if len(rom) != MPC555_ROM_SIZE:
            raise ValueError(f"MPC555 simulator requires {MPC555_ROM_SIZE}-byte ROM, got {len(rom)}")
        self.rom = bytes(rom)
        self.ram = bytes(ram) if ram is not None else bytes(MPC555_RAM_END - MPC555_RAM_START)
        self.allow_baud_switch = bool(allow_baud_switch)
        self.allow_sid23 = bool(allow_sid23)
        self.comm_active = False
        self.baudrate = KWP_INIT_BAUDRATE
        self.session = KWP_SESSION_DEFAULT
        self._remaining_failures: dict[int, int] = dict(fail_read_offsets or {})
        self._drop_after_high = drop_after_offset_at_high_baud
        self.request_log: list[bytes] = []

    def handle_payload(self, payload: bytes) -> bytes:
        self.request_log.append(bytes(payload))
        if not payload:
            return bytes((KWP_SID_NEGATIVE_RESPONSE, 0x00, 0x12))
        sid = payload[0]

        if sid == KWP_SID_START_COMM:
            self.comm_active = True
            self.session = KWP_SESSION_DEFAULT
            self.baudrate = KWP_INIT_BAUDRATE
            return bytes((0xC1, 0xEA, 0x8F))

        if not self.comm_active:
            return bytes((KWP_SID_NEGATIVE_RESPONSE, sid, 0x22))

        if sid == KWP_SID_STOP_COMM:
            if self._drop_after_high is not None and self.baudrate != KWP_INIT_BAUDRATE:
                # Simulate lost high-baud link: ECU does not hear StopComm, times out to 10400.
                self.comm_active = False
                self.baudrate = KWP_INIT_BAUDRATE
                return b""
            self.comm_active = False
            self.baudrate = KWP_INIT_BAUDRATE
            return bytes((0xC2,))

        if sid == KWP_SID_TESTER_PRESENT:
            return bytes((0x7E,))

        if sid == KWP_SID_ACCESS_TIMING:
            if len(payload) >= 2 and payload[1] == 0x03:
                return bytes((0xC3, 0x03))
            return bytes((KWP_SID_NEGATIVE_RESPONSE, sid, 0x12))

        if sid == KWP_SID_START_SESSION:
            if len(payload) < 2 or payload[1] not in (0x81, 0x84, 0x85, 0x86, 0x87):
                return bytes((KWP_SID_NEGATIVE_RESPONSE, sid, 0x12))
            sess = payload[1]
            if len(payload) == 2:
                self.session = sess
                return bytes((0x50, sess))
            if len(payload) == 3:
                baud_id = payload[2]
                rev = {v: k for k, v in MPC555_BAUD_IDS.items()}
                if not self.allow_baud_switch or baud_id not in rev:
                    return bytes((KWP_SID_NEGATIVE_RESPONSE, sid, 0x31))
                self.session = sess
                self.baudrate = rev[baud_id]
                return bytes((0x50, sess, baud_id))
            return bytes((KWP_SID_NEGATIVE_RESPONSE, sid, 0x12))

        if sid == KWP_SID_READ_ECU_ID:
            if len(payload) < 2:
                return bytes((KWP_SID_NEGATIVE_RESPONSE, sid, 0x12))
            sub = payload[1]
            if sub == 0x80:
                return bytes((0x5A,)) + self.rom[0x054E0C:0x054E0E]
            if sub == 0x81:
                return bytes((0x5A,)) + self.rom[0x054E6B:0x054E71]
            if sub == 0x84:
                return bytes((0x5A,)) + self.rom[0x054E71:0x054E77]
            return bytes((KWP_SID_NEGATIVE_RESPONSE, sid, 0x12))

        if sid == KWP_SID_READ_MEM_BY_ADDR:
            if not self.allow_sid23:
                return bytes((KWP_SID_NEGATIVE_RESPONSE, sid, 0x11))
            if len(payload) != 5:
                return bytes((KWP_SID_NEGATIVE_RESPONSE, sid, 0x12))
            addr = (payload[1] << 16) | (payload[2] << 8) | payload[3]
            size = payload[4]
            if size == 0 or size > MPC555_MAX_READ_CHUNK:
                return bytes((KWP_SID_NEGATIVE_RESPONSE, sid, 0x31))
            if (
                self._drop_after_high is not None
                and self.baudrate != KWP_INIT_BAUDRATE
                and addr >= self._drop_after_high
            ):
                return b""
            if self._remaining_failures.get(addr, 0) > 0:
                self._remaining_failures[addr] -= 1
                return b""
            if addr < MPC555_ROM_SIZE and (addr + size) <= MPC555_ROM_SIZE:
                return bytes((0x63,)) + self.rom[addr : addr + size]
            if MPC555_RAM_START <= addr < MPC555_RAM_END and (addr + size) <= MPC555_RAM_END:
                off = addr - MPC555_RAM_START
                return bytes((0x63,)) + self.ram[off : off + size]
            return bytes((KWP_SID_NEGATIVE_RESPONSE, sid, 0x31))

        return bytes((KWP_SID_NEGATIVE_RESPONSE, sid, 0x11))


class _FakeJ2534Mpc555Dll:
    """Fake SAE J2534-1 PassThru DLL emulating Scanmatik SM2 Pro on ISO 14230 K-Line."""

    def __init__(
        self,
        sim: BoschMpc555TcmSimulator,
        *,
        vbatt_mv: int = 12_600,
        fast_init_in_rx_queue: bool = False,
        inject_nrc78_once: bool = False,
        inject_tx_echo_and_foreign: bool = False,
    ) -> None:
        self.sim = sim
        self.vbatt_mv = vbatt_mv
        self.fast_init_in_rx_queue = fast_init_in_rx_queue
        self.inject_nrc78_once = inject_nrc78_once
        self.inject_tx_echo_and_foreign = inject_tx_echo_and_foreign
        self.rx_queue: deque[bytes] = deque()
        self.connected_protocol: int | None = None
        self.baudrate: int = KWP_INIT_BAUDRATE
        self.set_config_calls: list[tuple[int, int]] = []
        self.fast_init_count = 0
        self.fast_init_rx_proto_ids: list[int] = []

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

    def _encode_resp_no_cs(self, payload: bytes, *, source: int = KWP_TCM_TARGET_ADDR) -> bytes:
        return encode_kwp2000_frame(
            payload,
            target=KWP_TESTER_SOURCE_ADDR,
            source=source,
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
            self.fast_init_rx_proto_ids.append(int(out_ptr._obj.ProtocolID))
            tx_msg: PASSTHRU_MSG = in_ptr._obj
            tx_raw = bytes(tx_msg.Data[: int(tx_msg.DataSize)])
            req = decode_kwp2000_frame(tx_raw, has_checksum=False)
            resp_payload = self.sim.handle_payload(req.payload)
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
        req = decode_kwp2000_frame(tx_raw, has_checksum=False)
        if self.baudrate != self.sim.baudrate:
            return J2534_STATUS_NOERROR
        if self.inject_tx_echo_and_foreign:
            # Half-duplex TX echo with RxStatus=0 plus an unrelated ECM (0x10) frame.
            self.rx_queue.append(tx_raw)
            self.rx_queue.append(self._encode_resp_no_cs(b"\x7E", source=0x10))
        if self.inject_nrc78_once and req.payload:
            self.inject_nrc78_once = False
            self.rx_queue.append(self._encode_resp_no_cs(bytes((0x7F, req.payload[0], 0x78))))
        resp_payload = self.sim.handle_payload(req.payload)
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
        req = decode_kwp2000_frame(bytes(data), has_checksum=True)
        if self.baudrate == self.sim.baudrate:
            resp_payload = self.sim.handle_payload(req.payload)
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
    sleep_log: list[float] | None = None,
    session_timeout_s: float = 0.0,
) -> NissanTcmMpc555FlashProvider:
    t = [0.0]

    def _clk() -> float:
        t[0] += 0.001
        return t[0]

    def _slp(sec: float) -> None:
        if sleep_log is not None:
            sleep_log.append(float(sec))

    cfg = NissanTcmMpc555Config(
        read_baudrate=read_baudrate,
        rom_size=rom_size,
        idle_before_init_s=0.0,
        post_baud_delay_s=0.0,
        session_timeout_s=session_timeout_s,
        timeout_s=0.2,
    )
    return NissanTcmMpc555FlashProvider(config=cfg, clock=_clk, sleep=_slp)


def test_builtin_host_and_sdk_contract_for_nissan_tcm_plugin() -> None:
    plugin = NissanTcmPlugin()
    report = verify_plugin_contract(plugin)
    assert report.passed, report.issues

    host = create_plugin_host(include_vq_defaults=True, include_flashers=True)
    assert NISSAN_TCM_PLUGIN_ID in host.loaded_plugin_ids()
    prov = host.flash_providers.get(NISSAN_TCM_MPC555_PROVIDER_ID)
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


def test_j2534_iso14230_identify_full_448k_dump_timings_and_tx_echo_filtering(tmp_path: Path) -> None:
    stock = build_synthetic_mpc555_rom()
    sim = BoschMpc555TcmSimulator(stock)
    fake_dll = _FakeJ2534Mpc555Dll(
        sim,
        vbatt_mv=12_650,
        inject_nrc78_once=True,
        inject_tx_echo_and_foreign=True,
    )
    tp = J2534Transport(dll_loader=lambda _path: fake_dll)

    prov = _fast_provider(read_baudrate=57_600)
    cfg = prov.preferred_transport_config("j2534", "smj2534.dll")
    assert cfg is not None
    conn = tp.open(cfg)
    try:
        assert conn.protocol_id == J2534_PROTOCOL_ISO14230
        assert conn.has_hardware_checksum is True

        ident = prov.identify_ecu(conn)
        assert fake_dll.fast_init_rx_proto_ids == [J2534_PROTOCOL_ISO14230]
        assert ident.mcu == "MPC555"
        assert ident.rom_size == MPC555_ROM_SIZE
        assert ident.ecu_id == "62368"
        assert ident.rom_id == "62368_RX2501"
        assert ident.battery_voltage == pytest.approx(12.65, abs=0.01)
        assert ident.extra["app_header"] == "CBBB0202"
        assert ident.extra["cal_header"] == "DAC14933"
        assert ident.extra["boot_readable"] == "yes"
        assert "boot=readable" in ident.extra["summary"]

        fsm = FlashStateMachine()
        out_path = tmp_path / "31000_JK04C_stock.bin"
        read_out = fsm.read_rom(prov, conn, output_path=out_path)
        assert read_out.ok is True
        assert read_out.rom_bytes == stock
        assert out_path.read_bytes() == stock
        # Baud rate switched up, J2534 P3_MIN/P4_MIN tightened, and 10400 restored on stop.
        assert (J2534_CFG_DATA_RATE, 57_600) in fake_dll.set_config_calls
        assert (J2534_CFG_P3_MIN, 10) in fake_dll.set_config_calls
        assert (J2534_CFG_P4_MIN, 2) in fake_dll.set_config_calls
        assert fake_dll.baudrate == KWP_INIT_BAUDRATE
        assert sim.comm_active is False

        ver_out = fsm.verify_rom(prov, conn, stock)
        assert ver_out.ok is True
    finally:
        conn.close()


def test_j2534_unacked_high_baud_drop_waits_p3max_and_resumes_at_10400() -> None:
    stock = build_synthetic_mpc555_rom()
    # Drop all high-baud traffic from offset 124 onward (including StopComm) -> must wait
    # P3max (5.2s) before re-init at 10400 bps and complete the remaining bytes cleanly.
    sim = BoschMpc555TcmSimulator(
        stock,
        drop_after_offset_at_high_baud=124,
        fail_read_offsets={186: 1},
    )
    fake_dll = _FakeJ2534Mpc555Dll(sim, fast_init_in_rx_queue=True)
    tp = J2534Transport(dll_loader=lambda _path: fake_dll)

    sleeps: list[float] = []
    prov = _fast_provider(read_baudrate=57_600, rom_size=512, sleep_log=sleeps, session_timeout_s=5.2)
    cfg = prov.preferred_transport_config("j2534", "smj2534.dll")
    assert cfg is not None
    conn = tp.open(cfg)
    try:
        data = prov.read_rom(conn)
        assert data == stock[:512]
        assert 5.2 in sleeps
        assert fake_dll.baudrate == KWP_INIT_BAUDRATE
    finally:
        conn.close()


def test_identify_reports_diagnostic_summary_when_sid23_unsupported() -> None:
    stock = build_synthetic_mpc555_rom()
    sim = BoschMpc555TcmSimulator(stock, allow_sid23=False)
    fake_dll = _FakeJ2534Mpc555Dll(sim, vbatt_mv=12_300)
    tp = J2534Transport(dll_loader=lambda _path: fake_dll)

    prov = _fast_provider()
    cfg = prov.preferred_transport_config("j2534", "smj2534.dll")
    assert cfg is not None
    conn = tp.open(cfg)
    try:
        ident = prov.identify_ecu(conn)
        assert ident.ecu_id == "62368"
        assert ident.battery_voltage == pytest.approx(12.3, abs=0.01)
        assert ident.extra["boot_readable"].startswith("no (")
        assert "NRC 0x11" in ident.extra["summary"]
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
    client = Kwp2000KlineClient(
        conn,
        target_addr=KWP_TCM_TARGET_ADDR,
        source_addr=KWP_TESTER_SOURCE_ADDR,
        idle_before_init_s=0.0,
        post_baud_delay_s=0.0,
        sleep=lambda _s: None,
    )
    client.start_communication()
    with pytest.raises(ProtocolError, match="NRC 0x31"):
        _read_memory_chunk(client, 0x070000, 16)
    bad_frame = bytearray(
        encode_kwp2000_frame(
            b"\x63\xAA",
            target=KWP_TESTER_SOURCE_ADDR,
            source=KWP_TCM_TARGET_ADDR,
            include_checksum=True,
        )
    )
    bad_frame[-1] ^= 0x01
    with pytest.raises(ProtocolError, match="checksum mismatch"):
        decode_kwp2000_frame(bytes(bad_frame), has_checksum=True)
