"""Unit tests for Phase 4C flashing subsystem: fail-closed state machine, simulator, nisprog, and UDS."""

from __future__ import annotations

from collections import deque
import hashlib
import json
from pathlib import Path
import struct
import tempfile
import unittest

from tools.can_dashboard.flashing import (
    FlashPolicy,
    FlashStateMachine,
    SimulatedFlashProvider,
    compare_rom_images,
    expected_confirmation_token,
    write_atomic_backup,
)
from tools.can_dashboard.model import FrameRecord
from tools.can_dashboard.plugins import (
    NisprogConfig,
    NisprogFlashPlugin,
    NisprogFlashProvider,
    UdsFlashConfig,
    UdsFlashPlugin,
    UdsFlashProvider,
    create_plugin_host,
    verify_plugin_contract,
)
from tools.can_dashboard.plugins.flashers.nisprog import (
    NPKERN_SID_FLASHERASE,
    NPKERN_SID_FLASHSUM,
    NPKERN_SID_FLASHWRITE,
    crc16_ccitt,
    nissan_security_key_27,
)
from tools.can_dashboard.rom.checksums import ChecksumDomainStatus, ChecksumReport
from tools.can_dashboard.transport.base import (
    TransportCapabilities,
    TransportConfig,
    TransportConnection,
)
from tools.can_dashboard.transport.isotp import IsoTpChannel, IsoTpConfig


class _LoopbackIsoTpConnection(TransportConnection):
    """In-memory CAN ISO-TP TransportConnection backed by an ECU responder callback."""

    def __init__(
        self,
        responder,
        *,
        rx_ids: tuple[int, ...] = (0x7E0, 0x700),
        tx_map: dict[int, int] | None = None,
        battery_voltage: float | None = 12.6,
    ) -> None:
        self._responder = responder
        self._tx_map = tx_map or {0x7E0: 0x7E8, 0x700: 0x708}
        self._battery_voltage = battery_voltage
        self._inbox: deque[FrameRecord] = deque()
        self._rx_channels: dict[int, IsoTpChannel] = {}
        self._pending_ecu_rx: dict[int, deque[tuple[int, bytes, bool]]] = {}
        self._config = TransportConfig(provider_id="mock", interface="mock0", protocol="can")
        self._caps = TransportCapabilities(raw_tx=True)
        for req_id in rx_ids:
            resp_id = self._tx_map[req_id]
            q: deque[tuple[int, bytes, bool]] = deque()
            self._pending_ecu_rx[req_id] = q
            self._rx_channels[req_id] = IsoTpChannel(
                IsoTpConfig(tx_id=resp_id, rx_id=req_id, pad_byte=0x00),
                send_frame=self._ecu_send_frame,
                recv_frame=lambda _t, qq=q: qq.popleft() if qq else None,
            )

    @property
    def config(self) -> TransportConfig:
        return self._config

    @property
    def capabilities(self) -> TransportCapabilities:
        return self._caps

    def read_battery_voltage(self) -> float | None:
        return self._battery_voltage

    def _ecu_send_frame(self, can_id: int, data: bytes, is_ext: bool) -> None:
        self._inbox.append(
            FrameRecord(
                timestamp=0.0,
                arbitration_id=can_id,
                data=bytes(data),
                is_extended_id=is_ext,
            )
        )

    def send_frame(self, arbitration_id: int, data: bytes, *, is_extended_id: bool = False) -> None:
        if arbitration_id not in self._pending_ecu_rx:
            return
        self._pending_ecu_rx[arbitration_id].append((arbitration_id, bytes(data), is_extended_id))
        # Try to reassemble complete ISO-TP PDU on ECU side.
        ch = self._rx_channels[arbitration_id]
        # Peek PCI type: SF (0) completes immediately; FF (1) emits FC; CF completes when len met.
        pci = data[0] >> 4
        if pci == 0:
            pdu = ch.receive(timeout_s=0.05)
            reply = self._responder(arbitration_id, pdu)
            if reply is not None:
                self._send_reply_isotp(self._tx_map[arbitration_id], reply, is_extended_id)
        elif pci == 1:
            # First frame -> send flow control CTS back to host so host sends CFs.
            resp_id = self._tx_map[arbitration_id]
            self._ecu_send_frame(resp_id, bytes((0x30, 0x00, 0x00, 0, 0, 0, 0, 0)), is_extended_id)
            total_len = ((data[0] & 0x0F) << 8) | data[1]
            self._multi_buf = bytearray(data[2:])
            self._multi_expected = total_len
            self._multi_req_id = arbitration_id
            self._pending_ecu_rx[arbitration_id].clear()
        elif pci == 2 and hasattr(self, "_multi_buf"):
            self._pending_ecu_rx[arbitration_id].clear()
            self._multi_buf.extend(data[1:])
            if len(self._multi_buf) >= self._multi_expected:
                pdu = bytes(self._multi_buf[: self._multi_expected])
                req_id = self._multi_req_id
                del self._multi_buf
                reply = self._responder(req_id, pdu)
                if reply is not None:
                    self._send_reply_isotp(self._tx_map[req_id], reply, is_extended_id)
        elif pci == 3:
            # Host Flow Control frame -> drain any queued ECU CFs.
            self._pending_ecu_rx[arbitration_id].clear()
            if hasattr(self, "_pending_tx_cfs"):
                while self._pending_tx_cfs:
                    self._inbox.append(self._pending_tx_cfs.popleft())

    def _send_reply_isotp(self, resp_id: int, pdu: bytes, is_ext: bool) -> None:
        if len(pdu) <= 7:
            frame = bytes((len(pdu),)) + pdu + bytes(7 - len(pdu))
            self._ecu_send_frame(resp_id, frame, is_ext)
            return
        total = len(pdu)
        ff = bytes((0x10 | ((total >> 8) & 0x0F), total & 0xFF)) + pdu[:6]
        self._ecu_send_frame(resp_id, ff, is_ext)
        self._pending_tx_cfs: deque[FrameRecord] = deque()
        sn = 1
        for off in range(6, total, 7):
            chunk = pdu[off : off + 7]
            cf = bytes((0x20 | (sn & 0x0F),)) + chunk + bytes(7 - len(chunk))
            self._pending_tx_cfs.append(
                FrameRecord(timestamp=0.0, arbitration_id=resp_id, data=cf, is_extended_id=is_ext)
            )
            sn = (sn + 1) & 0x0F

    def recv_frame(self, timeout_s: float = 0.05) -> FrameRecord | None:
        if self._inbox:
            return self._inbox.popleft()
        return None

    def open(self) -> None:
        pass

    def close(self) -> None:
        pass


def _valid_checksum_report(_img: bytes) -> ChecksumReport:
    return ChecksumReport(
        layout_key="test-layout",
        domains=(ChecksumDomainStatus("main", "sum16", 0x10, 0x1234, 0x1234),),
    )


def _invalid_checksum_report(_img: bytes) -> ChecksumReport:
    return ChecksumReport(
        layout_key="test-layout",
        domains=(ChecksumDomainStatus("main", "sum16", 0x10, 0x1234, 0x9999),),
    )


class FlashingSubsystemTests(unittest.TestCase):
    def test_compare_rom_images_and_atomic_backup(self) -> None:
        stock = bytearray(b"\x11" * 0x4000)
        tuned = bytearray(stock)
        tuned[0x100:0x110] = b"\x22" * 0x10
        tuned[0x2100] = 0x99

        same = compare_rom_images(stock, stock, block_size=0x1000)
        self.assertTrue(same.identical)
        self.assertEqual(same.differing_bytes, 0)
        self.assertEqual(same.differing_blocks, ())

        diff = compare_rom_images(stock, tuned, block_size=0x1000)
        self.assertFalse(diff.identical)
        self.assertEqual(diff.differing_bytes, 17)
        self.assertEqual(diff.differing_blocks, (0, 2))
        self.assertEqual(len(diff.diff_regions), 2)

        with tempfile.TemporaryDirectory() as tmp:
            bpath, mpath = write_atomic_backup(
                stock,
                Path(tmp),
                ecu_id="JK08A",
                rom_id="JK08A",
                provider_id="sim.flash",
            )
            self.assertEqual(bpath.read_bytes(), bytes(stock))
            meta = json.loads(mpath.read_text(encoding="utf-8"))
            self.assertEqual(meta["sha256"], hashlib.sha256(stock).hexdigest())
            self.assertEqual(meta["size_bytes"], len(stock))

    def test_fail_closed_preflight_gates_block_unsafe_writes(self) -> None:
        stock = bytes(range(256)) * 16  # 4 KiB
        tuned = bytearray(stock)
        tuned[0x410] ^= 0xFF
        tuned_bytes = bytes(tuned)
        tuned_sha = hashlib.sha256(tuned_bytes).hexdigest()
        good_token = expected_confirmation_token("JK08A", tuned_sha, operation="write")

        sim = SimulatedFlashProvider(
            stock,
            ecu_id="JK08A",
            rom_id="JK08A",
            block_size=0x400,
            chunk_size=0x200,
            battery_voltage=12.6,
            write_hardware_qualified=False,
        )
        fsm = FlashStateMachine()

        with tempfile.TemporaryDirectory() as tmp:
            bdir = Path(tmp) / "backups"

            # 1) Default policy is read-only + dry-run; real write with read_only=True is blocked.
            p_ro = FlashPolicy(read_only=True, dry_run=False, backup_dir=bdir)
            out_ro = fsm.write_rom(
                sim,
                None,
                tuned_bytes,
                policy=p_ro,
                confirmed=True,
                confirm_token=good_token,
                checksum_verifier=_valid_checksum_report,
            )
            self.assertFalse(out_ro.ok)
            codes = {c.code for c in out_ro.preflight.blocking_failures}
            self.assertIn("read_only_mode", codes)
            self.assertIn("hardware_qualification", codes)
            self.assertEqual(sim.write_calls, 0)
            self.assertEqual(sim.rom_bytes, stock)

            # 2) Missing checksum verifier/definition fails closed.
            sim.write_hardware_qualified = True
            p_live = FlashPolicy(read_only=False, dry_run=False, backup_dir=bdir)
            out_no_cs = fsm.write_rom(
                sim,
                None,
                tuned_bytes,
                policy=p_live,
                confirmed=True,
                confirm_token=good_token,
            )
            self.assertFalse(out_no_cs.ok)
            self.assertIn("checksum_valid", {c.code for c in out_no_cs.preflight.blocking_failures})

            # 3) Invalid checksum fails closed.
            out_bad_cs = fsm.write_rom(
                sim,
                None,
                tuned_bytes,
                policy=p_live,
                confirmed=True,
                confirm_token=good_token,
                checksum_verifier=_invalid_checksum_report,
            )
            self.assertFalse(out_bad_cs.ok)
            self.assertIn("checksum_valid", {c.code for c in out_bad_cs.preflight.blocking_failures})

            # 4) Wrong confirmation token fails closed.
            out_bad_tok = fsm.write_rom(
                sim,
                None,
                tuned_bytes,
                policy=p_live,
                confirmed=True,
                confirm_token="FLASH-WRONG",
                checksum_verifier=_valid_checksum_report,
            )
            self.assertFalse(out_bad_tok.ok)
            self.assertIn(
                "operator_confirmation",
                {c.code for c in out_bad_tok.preflight.blocking_failures},
            )

            # 5) Low battery voltage fails closed.
            sim.battery_voltage = 11.1
            out_low_v = fsm.write_rom(
                sim,
                None,
                tuned_bytes,
                policy=p_live,
                confirmed=True,
                confirm_token=good_token,
                checksum_verifier=_valid_checksum_report,
            )
            self.assertFalse(out_low_v.ok)
            self.assertIn("battery_voltage", {c.code for c in out_low_v.preflight.blocking_failures})
            sim.battery_voltage = 12.6

            # 6) Wrong image size fails closed.
            out_size = fsm.write_rom(
                sim,
                None,
                tuned_bytes[:1024],
                policy=p_live,
                confirmed=True,
                confirm_token=expected_confirmation_token(
                    "JK08A", hashlib.sha256(tuned_bytes[:1024]).hexdigest()
                ),
                checksum_verifier=_valid_checksum_report,
            )
            self.assertFalse(out_size.ok)
            self.assertIn("image_size_match", {c.code for c in out_size.preflight.blocking_failures})

            # 7) Missing backup_dir fails closed when automatic backup is required.
            p_nobkp = FlashPolicy(read_only=False, dry_run=False, backup_dir=None)
            out_nobkp = fsm.write_rom(
                sim,
                None,
                tuned_bytes,
                policy=p_nobkp,
                confirmed=True,
                confirm_token=good_token,
                checksum_verifier=_valid_checksum_report,
            )
            self.assertFalse(out_nobkp.ok)
            self.assertIn("backup_dir_ready", {c.code for c in out_nobkp.preflight.blocking_failures})
            self.assertEqual(sim.write_calls, 0)

    def test_simulated_read_verify_compare_dry_run_block_write_abort_and_recovery(self) -> None:
        stock = bytes(range(256)) * 16  # 4 KiB = 4 blocks x 1 KiB
        tuned = bytearray(stock)
        tuned[0x400:0x420] = b"\xAA" * 0x20  # block 1 only
        tuned_bytes = bytes(tuned)
        tuned_sha = hashlib.sha256(tuned_bytes).hexdigest()
        stock_sha = hashlib.sha256(stock).hexdigest()

        sim = SimulatedFlashProvider(
            stock,
            ecu_id="JK08A",
            rom_id="JK08A",
            block_size=0x400,
            chunk_size=0x200,
            battery_voltage=12.8,
            write_hardware_qualified=True,
        )
        active_transitions: list[tuple[str, bool]] = []
        fsm = FlashStateMachine(
            on_state_change=lambda st, active: active_transitions.append((st, active))
        )

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            dump_path = root / "dump.bin"
            bdir = root / "backups"

            # 1) Read ROM + Verify + Compare
            read_out = fsm.read_rom(sim, None, output_path=dump_path)
            self.assertTrue(read_out.ok)
            self.assertEqual(dump_path.read_bytes(), stock)
            self.assertEqual(read_out.sha256, stock_sha)

            ver_ok = fsm.verify_rom(sim, None, stock)
            self.assertTrue(ver_ok.ok)
            ver_bad = fsm.verify_rom(sim, None, tuned_bytes)
            self.assertFalse(ver_bad.ok)

            cmp_out = fsm.compare_rom(sim, None, tuned_bytes)
            self.assertTrue(cmp_out.ok)
            assert cmp_out.compare_report is not None
            self.assertEqual(cmp_out.compare_report.differing_blocks, (1,))
            self.assertEqual(cmp_out.compare_report.differing_bytes, 32)

            # 2) Dry-run simulation plans block 1 without modifying ECU flash.
            dry_out = fsm.write_rom(
                sim,
                None,
                tuned_bytes,
                policy=FlashPolicy(read_only=True, dry_run=True, backup_dir=bdir),
                checksum_verifier=_valid_checksum_report,
            )
            self.assertTrue(dry_out.ok)
            self.assertTrue(dry_out.dry_run)
            self.assertEqual(dry_out.blocks_written, (1,))
            self.assertEqual(sim.write_calls, 0)
            self.assertEqual(sim.rom_bytes, stock)

            # 3) Write-abort during backup stage aborts cleanly before any erase/write.
            def _abort_on_backup(prog) -> None:
                if prog.state == "backup" and prog.bytes_done > 0:
                    fsm.abort()

            live_policy = FlashPolicy(read_only=False, dry_run=False, backup_dir=bdir)
            write_token = expected_confirmation_token("JK08A", tuned_sha, operation="write")
            abort_out = fsm.write_rom(
                sim,
                None,
                tuned_bytes,
                policy=live_policy,
                confirmed=True,
                confirm_token=write_token,
                checksum_verifier=_valid_checksum_report,
                on_progress=_abort_on_backup,
            )
            self.assertFalse(abort_out.ok)
            self.assertEqual(abort_out.state, "aborted")
            self.assertFalse(fsm.is_active)
            self.assertEqual(sim.write_calls, 0)

            # 4) Real block write creates automatic readback backup, writes only block 1, verifies.
            ok_out = fsm.write_rom(
                sim,
                None,
                tuned_bytes,
                policy=live_policy,
                confirmed=True,
                confirm_token=write_token,
                mode="block",
                checksum_verifier=_valid_checksum_report,
            )
            self.assertTrue(ok_out.ok)
            self.assertEqual(ok_out.blocks_written, (1,))
            self.assertEqual(sim.last_written_blocks, (1,))
            self.assertEqual(sim.rom_bytes, tuned_bytes)
            assert ok_out.backup_path is not None
            self.assertEqual(ok_out.backup_path.read_bytes(), stock)

            # 5) Fault during write corrupts ECU; Recovery restores exact stock image from backup.
            tuned2 = bytearray(tuned_bytes)
            tuned2[0x800:0x810] = b"\x55" * 0x10
            tuned2_bytes = bytes(tuned2)
            tuned2_token = expected_confirmation_token(
                "JK08A", hashlib.sha256(tuned2_bytes).hexdigest(), operation="write"
            )
            sim.fail_write_after_blocks = 0
            fault_out = fsm.write_rom(
                sim,
                None,
                tuned2_bytes,
                policy=live_policy,
                confirmed=True,
                confirm_token=tuned2_token,
                checksum_verifier=_valid_checksum_report,
            )
            self.assertFalse(fault_out.ok)
            self.assertTrue(sim.corrupted)
            assert fault_out.backup_path is not None

            sim.fail_write_after_blocks = None
            backup_bytes = ok_out.backup_path.read_bytes()
            rec_token = expected_confirmation_token("JK08A", stock_sha, operation="recovery")
            rec_out = fsm.recover_ecu(
                sim,
                None,
                backup_bytes,
                policy=live_policy,
                confirmed=True,
                confirm_token=rec_token,
                checksum_verifier=_valid_checksum_report,
            )
            self.assertTrue(rec_out.ok)
            self.assertFalse(sim.corrupted)
            self.assertEqual(sim.rom_bytes, stock)
            self.assertEqual(active_transitions[-1], ("complete", False))

    def test_nisprog_plugin_read_only_dump_and_gated_rw_flow(self) -> None:
        # 1) Plugin contract + built-in host registration
        report = verify_plugin_contract(NisprogFlashPlugin())
        self.assertTrue(report.passed, [i.message for i in report.issues])
        host = create_plugin_host(include_vq_defaults=False)
        self.assertIsNotNone(host.flash_providers.get("nisprog.sh705x"))
        self.assertIsNotNone(host.flash_providers.get("j2534.uds"))

        # 2) Mocked SH7058 CAN ECU (4 KiB scaled ROM for fast test)
        rom = bytearray(bytes((i * 7) & 0xFF for i in range(0x400)))
        tuned = bytearray(rom)
        tuned[0x200:0x220] = b"\xCC" * 0x20
        tuned_bytes = bytes(tuned)
        seed_bytes = b"\x12\x34\x56\x78"
        expected_key = nissan_security_key_27(seed_bytes)
        kernel_bin = b"\xDE\xAD\xBE\xEF" * 8
        state = {"unlocked": False, "kernel_loaded": False, "erased": set(), "kernel_buf": bytearray()}

        def _ecu_responder(req_id: int, pdu: bytes) -> bytes:
            sid = pdu[0]
            if sid == 0x10:
                return bytes((0x50, pdu[1]))
            if sid == 0x3E:
                return bytes((0x7E, 0x00))
            if sid == 0x21 and pdu[1] == 0x10:
                return bytes((0x61, 0x10)) + b"JK08A"
            if sid == 0x23:
                addr, nbytes = struct.unpack(">IB", pdu[2:7])
                return bytes((0x63,)) + bytes(rom[addr : addr + nbytes])
            if sid == 0x27 and pdu[1] == 0x01:
                return bytes((0x67, 0x01)) + seed_bytes
            if sid == 0x27 and pdu[1] == 0x02:
                if pdu[2:] == expected_key:
                    state["unlocked"] = True
                    return bytes((0x67, 0x02))
                return bytes((0x7F, 0x27, 0x35))
            if sid == 0x34 and state["unlocked"]:
                state["kernel_buf"].clear()
                return bytes((0x74, 0x10, 0x80))
            if sid == 0x36 and state["unlocked"]:
                state["kernel_buf"].extend(pdu[2:])
                return bytes((0x76, pdu[1]))
            if sid == 0x37 and state["unlocked"]:
                state["kernel_loaded"] = bytes(state["kernel_buf"]) == kernel_bin
                return bytes((0x77,))
            if req_id == 0x700 and state["kernel_loaded"]:
                if sid == NPKERN_SID_FLASHERASE:
                    blk = pdu[1]
                    state["erased"].add(blk)
                    rom[blk * 0x200 : (blk + 1) * 0x200] = b"\xFF" * 0x200
                    return bytes((NPKERN_SID_FLASHERASE + 0x40, blk))
                if sid == NPKERN_SID_FLASHWRITE:
                    off, length, crc = struct.unpack(">IHH", pdu[1:9])
                    chunk = pdu[9 : 9 + length]
                    if crc16_ccitt(chunk) != crc:
                        return bytes((0x7F, sid, 0x72))
                    rom[off : off + length] = chunk
                    return bytes((NPKERN_SID_FLASHWRITE + 0x40,))
                if sid == NPKERN_SID_FLASHSUM:
                    start, length = struct.unpack(">II", pdu[1:9])
                    return bytes((NPKERN_SID_FLASHSUM + 0x40,)) + struct.pack(
                        ">H", crc16_ccitt(rom[start : start + length])
                    )
            return bytes((0x7F, sid, 0x11))

        conn = _LoopbackIsoTpConnection(_ecu_responder, battery_voltage=12.7)
        # Default nisprog provider is NOT hardware_qualified -> read works, live write blocked!
        ro_prov = NisprogFlashProvider(
            NisprogConfig(rom_size=0x400, block_size=0x200, read_chunk_size=0x40, hardware_qualified=False)
        )
        fsm = FlashStateMachine()
        with tempfile.TemporaryDirectory() as tmp:
            bdir = Path(tmp) / "bkp"
            dump = fsm.read_rom(ro_prov, conn)
            self.assertTrue(dump.ok)
            self.assertEqual(dump.rom_bytes, bytes(rom))

            tok = expected_confirmation_token("JK08A", hashlib.sha256(tuned_bytes).hexdigest())
            blocked = fsm.write_rom(
                ro_prov,
                conn,
                tuned_bytes,
                policy=FlashPolicy(read_only=False, dry_run=False, backup_dir=bdir),
                confirmed=True,
                confirm_token=tok,
                checksum_verifier=_valid_checksum_report,
            )
            self.assertFalse(blocked.ok)
            self.assertIn("hardware_qualification", {c.code for c in blocked.preflight.blocking_failures})

            # Bench-qualified RW executes full npkern block write via FlashStateMachine!
            rw_prov = NisprogFlashProvider(
                NisprogConfig(
                    rom_size=0x400,
                    block_size=0x200,
                    read_chunk_size=0x40,
                    write_chunk_size=0x40,
                    kernel_image=kernel_bin,
                    hardware_qualified=True,
                )
            )
            written = fsm.write_rom(
                rw_prov,
                conn,
                tuned_bytes,
                policy=FlashPolicy(read_only=False, dry_run=False, backup_dir=bdir),
                confirmed=True,
                confirm_token=tok,
                mode="block",
                checksum_verifier=_valid_checksum_report,
            )
            self.assertTrue(written.ok, written.error)
            self.assertEqual(written.blocks_written, (1,))
            self.assertEqual(state["erased"], {1})
            self.assertEqual(bytes(rom), tuned_bytes)

            # K-Line transport mode read-only dump (ISO 14230 / SCI1 exchange hook).
            class _MockKlineConn:
                def read_battery_voltage(self) -> float:
                    return 12.5

                def kline_exchange(self, payload: bytes, *, timeout_s: float = 2.0) -> bytes:
                    return _ecu_responder(0x7E0, payload)

            kline_prov = NisprogFlashProvider(
                NisprogConfig(
                    rom_size=0x400,
                    block_size=0x200,
                    read_chunk_size=0x40,
                    transport_mode="kline",
                    hardware_qualified=False,
                )
            )
            kdump = fsm.read_rom(kline_prov, _MockKlineConn())
            self.assertTrue(kdump.ok, kdump.error)
            self.assertEqual(kdump.rom_bytes, tuned_bytes)

    def test_uds_flasher_plugin_read_verify_and_write(self) -> None:
        report = verify_plugin_contract(UdsFlashPlugin())
        self.assertTrue(report.passed, [i.message for i in report.issues])

        rom = bytearray(b"\x33" * 0x400)
        tuned = bytearray(rom)
        tuned[0x000:0x020] = b"\x77" * 0x20
        tuned_bytes = bytes(tuned)
        seed = b"\xAA\xBB\xCC\xDD"
        key_fn = lambda s: bytes(b ^ 0x5A for b in s)
        st = {"unlocked": False, "dl_addr": 0, "dl_off": 0, "erased": [], "reset": False}

        def _uds_ecu(_req_id: int, pdu: bytes) -> bytes:
            sid = pdu[0]
            if sid == 0x10:
                return bytes((0x50, pdu[1]))
            if sid == 0x22:
                did = (pdu[1] << 8) | pdu[2]
                if did == 0xF189:
                    return bytes((0x62, 0xF1, 0x89)) + b"SW-UDS-1"
                if did == 0xF187:
                    return bytes((0x62, 0xF1, 0x87)) + b"PART-01"
                if did == 0xF190:
                    return bytes((0x62, 0xF1, 0x90)) + b"JN1CV6AR000000001"
            if sid == 0x27 and pdu[1] == 0x01:
                return bytes((0x67, 0x01)) + seed
            if sid == 0x27 and pdu[1] == 0x02:
                if pdu[2:] == key_fn(seed):
                    st["unlocked"] = True
                    return bytes((0x67, 0x02))
                return bytes((0x7F, 0x27, 0x35))
            if sid == 0x23:
                addr, nbytes = struct.unpack(">IB", pdu[2:7])
                return bytes((0x63,)) + bytes(rom[addr : addr + nbytes])
            if sid == 0x31 and pdu[1] == 0x01 and pdu[2:4] == b"\xFF\x00":
                addr, length = struct.unpack(">II", pdu[4:12])
                st["erased"].append((addr, length))
                rom[addr : addr + length] = b"\xFF" * length
                return bytes((0x71, 0x01, 0xFF, 0x00))
            if sid == 0x34 and st["unlocked"]:
                addr, _length = struct.unpack(">II", pdu[3:11])
                st["dl_addr"] = addr
                st["dl_off"] = 0
                # maxNumberOfBlockLength = 0x42 (64 payload + 2 header)
                return bytes((0x74, 0x20, 0x00, 0x42))
            if sid == 0x36 and st["unlocked"]:
                bsc = pdu[1]
                chunk = pdu[2:]
                pos = st["dl_addr"] + st["dl_off"]
                rom[pos : pos + len(chunk)] = chunk
                st["dl_off"] += len(chunk)
                return bytes((0x76, bsc))
            if sid == 0x37 and st["unlocked"]:
                return bytes((0x77,))
            if sid == 0x11:
                st["reset"] = True
                return bytes((0x51, pdu[1]))
            return bytes((0x7F, sid, 0x11))

        conn = _LoopbackIsoTpConnection(_uds_ecu, rx_ids=(0x7E0,), tx_map={0x7E0: 0x7E8})
        prov = UdsFlashProvider(
            UdsFlashConfig(
                rom_size=0x400,
                block_size=0x200,
                read_chunk_size=0x40,
                transfer_chunk_size=0x80,
                seed_key_fn=key_fn,
                hardware_qualified=True,
            )
        )
        fsm = FlashStateMachine()
        with tempfile.TemporaryDirectory() as tmp:
            bdir = Path(tmp) / "bkp"
            ident = prov.identify_ecu(conn)
            self.assertEqual(ident.rom_id, "SW-UDS-1")
            self.assertEqual(ident.extra.get("vin"), "JN1CV6AR000000001")
            self.assertAlmostEqual(ident.battery_voltage or 0.0, 12.6)

            tok = expected_confirmation_token("SW-UDS-1", hashlib.sha256(tuned_bytes).hexdigest())
            out = fsm.write_rom(
                prov,
                conn,
                tuned_bytes,
                policy=FlashPolicy(read_only=False, dry_run=False, backup_dir=bdir),
                confirmed=True,
                confirm_token=tok,
                mode="block",
                checksum_verifier=_valid_checksum_report,
            )
            self.assertTrue(out.ok, out.error)
            self.assertEqual(out.blocks_written, (0,))
            self.assertEqual(st["erased"], [(0, 0x200)])
            self.assertTrue(st["reset"])
            self.assertEqual(bytes(rom), tuned_bytes)


if __name__ == "__main__":
    unittest.main()
