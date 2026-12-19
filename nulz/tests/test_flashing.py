"""Unit tests for Phase 4C flashing subsystem: fail-closed state machine, simulator, nisprog, and UDS."""

from __future__ import annotations

from collections import deque
import hashlib
import json
import os
from pathlib import Path
import struct
import tempfile
import threading
import unittest

from tools.can_dashboard.flashing import (
    FlashCapabilities,
    FlashEcuIdentity,
    FlashPolicy,
    FlashStateMachine,
    SimulatedFlashProvider,
    compare_rom_images,
    expected_confirmation_token,
    provider_capabilities,
    write_atomic_backup,
)
from tools.can_dashboard.flashing.engine import _ids_compatible
from tools.can_dashboard.model import FrameRecord
from tools.can_dashboard.plugins import (
    FlashResult,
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
    NPKERN_ROMCRC_CHUNKSIZE,
    NPKERN_ROMCRC_NUMCHUNKS,
    NPKERN_SIDFL_EB,
    NPKERN_SIDFL_UNPROTECT,
    NPKERN_SIDFL_WB,
    NPKERN_SIDFL_WB_DLEN,
    NPKERN_SID_CONF,
    NPKERN_SID_CONF_CKS1,
    NPKERN_SID_FLASH,
    NPKERN_SID_FLREQ,
    NPKERN_SID_RESET,
    NPKERN_SID_STARTCOMM,
    _build_kline_frame,
    boot_crc16_reflected,
    npkern_cks_add8,
    npkern_crc16_baad,
)
from tools.can_dashboard.protocols.base import ProtocolError
from tools.can_dashboard.rom.checksums import ChecksumDomainStatus, ChecksumReport
from tools.can_dashboard.rom.defs import RomDefinition, RomIdDef
from tools.can_dashboard.transport.base import (
    TransportCapabilities,
    TransportConfig,
    TransportConnection,
)
from tools.can_dashboard.transport.isotp import IsoTpChannel, IsoTpConfig


def _make_rom_image(size: int, *, rom_id: str = "JK08A", id_offset: int = 0x10) -> bytes:
    buf = bytearray((i * 7 + 3) & 0xFF for i in range(size))
    encoded = rom_id.encode("latin-1")
    buf[id_offset : id_offset + len(encoded)] = encoded
    return bytes(buf)


def _make_rom_def(size: int, *, rom_id: str = "JK08A", id_offset: int = 0x10) -> RomDefinition:
    return RomDefinition(
        rom_id=RomIdDef(
            xmlid=rom_id,
            internal_id_address=id_offset,
            internal_id_string=rom_id,
            file_size=size,
        ),
        checksum_layout=None,
        tables=(),
    )


class _LoopbackIsoTpConnection(TransportConnection):
    """In-memory CAN ISO-TP TransportConnection backed by an ECU responder callback."""

    def __init__(
        self,
        responder,
        *,
        rx_ids: tuple[int, ...] = (0x7E0, 0x700),
        tx_map: dict[int, int] | None = None,
        battery_voltage: float | None = 12.6,
        voltage_error: Exception | None = None,
    ) -> None:
        super().__init__(TransportConfig(provider_id="mock", interface="mock0", protocol="can"))
        self._responder = responder
        self._tx_map = tx_map or {0x7E0: 0x7E8, 0x700: 0x708}
        self._battery_voltage = battery_voltage
        self._voltage_error = voltage_error
        self._inbox: deque[FrameRecord] = deque()
        self._rx_channels: dict[int, IsoTpChannel] = {}
        self._pending_ecu_rx: dict[int, deque[tuple[int, bytes, bool]]] = {}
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
    def capabilities(self) -> TransportCapabilities:
        return self._caps

    def read_battery_voltage(self) -> float | None:
        if self._voltage_error is not None:
            raise self._voltage_error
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

    def send_frame(self, can_id: int, data: bytes, *, is_extended_id: bool = False) -> None:
        if can_id not in self._pending_ecu_rx:
            return
        self._pending_ecu_rx[can_id].append((can_id, bytes(data), is_extended_id))
        ch = self._rx_channels[can_id]
        pci = data[0] >> 4
        if pci == 0:
            pdu = ch.receive(timeout_s=0.05)
            reply = self._responder(can_id, pdu)
            if reply is not None:
                self._send_reply_isotp(self._tx_map[can_id], reply, is_extended_id)
        elif pci == 1:
            resp_id = self._tx_map[can_id]
            self._ecu_send_frame(resp_id, bytes((0x30, 0x00, 0x00, 0, 0, 0, 0, 0)), is_extended_id)
            total_len = ((data[0] & 0x0F) << 8) | data[1]
            self._multi_buf = bytearray(data[2:])
            self._multi_expected = total_len
            self._multi_req_id = can_id
            self._pending_ecu_rx[can_id].clear()
        elif pci == 2 and hasattr(self, "_multi_buf"):
            self._pending_ecu_rx[can_id].clear()
            self._multi_buf.extend(data[1:])
            if len(self._multi_buf) >= self._multi_expected:
                pdu = bytes(self._multi_buf[: self._multi_expected])
                req_id = self._multi_req_id
                del self._multi_buf
                reply = self._responder(req_id, pdu)
                if reply is not None:
                    self._send_reply_isotp(self._tx_map[req_id], reply, is_extended_id)
        elif pci == 3:
            self._pending_ecu_rx[can_id].clear()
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
        self._open = True

    def close(self) -> None:
        self._open = False


class _LoopbackKlineConnection(TransportConnection):
    """Real ISO 14230 byte-stream K-Line TransportConnection over write_bytes/read_bytes."""

    def __init__(self, responder, *, pending_once_for_sid: int | None = None) -> None:
        super().__init__(TransportConfig(provider_id="serial-kline", channel="/dev/mock", protocol="kline"))
        self._responder = responder
        self._pending_once_for_sid = pending_once_for_sid
        self._pending_sent = False
        self._rx_buf = bytearray()
        self._caps = TransportCapabilities(kline_bytes=True)

    @property
    def capabilities(self) -> TransportCapabilities:
        return self._caps

    def open(self) -> None:
        self._open = True

    def close(self) -> None:
        self._open = False

    def read_battery_voltage(self) -> float | None:
        return 12.5

    def write_bytes(self, data: bytes) -> int:
        # Parse ISO 14230 frame: fmt, tgt, src, [len], payload, cs
        fmt = data[0]
        length = fmt & 0x3F
        idx = 3
        if length == 0:
            length = data[3]
            idx = 4
        payload = bytes(data[idx : idx + length])
        cs = data[idx + length]
        assert cs == (sum(data[: idx + length]) & 0xFF)
        if self._pending_once_for_sid is not None and payload[0] == self._pending_once_for_sid and not self._pending_sent:
            self._pending_sent = True
            self._rx_buf.extend(_build_kline_frame(bytes((0x7F, payload[0], 0x78)), target=0xFC, source=0x10))
        reply = self._responder(payload)
        self._rx_buf.extend(_build_kline_frame(reply, target=0xFC, source=0x10))
        return len(data)

    def read_bytes(self, size: int, *, timeout_s: float = 0.05) -> bytes:
        n = min(size, len(self._rx_buf))
        out = bytes(self._rx_buf[:n])
        del self._rx_buf[:n]
        return out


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


def _empty_checksum_report(_img: bytes) -> ChecksumReport:
    return ChecksumReport(layout_key="empty-layout", domains=())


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
        self.assertFalse(same.diff_regions_truncated)

        diff = compare_rom_images(stock, tuned, block_size=0x1000)
        self.assertFalse(diff.identical)
        self.assertEqual(diff.differing_bytes, 17)
        self.assertEqual(diff.differing_blocks, (0, 2))
        self.assertEqual(len(diff.diff_regions), 2)

        # Invalid block_size raises ValueError instead of silent clamping.
        with self.assertRaises(ValueError):
            compare_rom_images(stock, tuned, block_size=0)

        # Mismatched lengths with active trailing diff coalesce into one contiguous region.
        a = b"\x00\x00\xAA\xAA"
        b = b"\x00\x00\xBB\xBB\xCC\xCC"
        tail_cmp = compare_rom_images(a, b, block_size=0x100)
        self.assertEqual(len(tail_cmp.diff_regions), 1)
        self.assertEqual(tail_cmp.diff_regions[0].offset, 2)
        self.assertEqual(tail_cmp.diff_regions[0].length, 4)

        with tempfile.TemporaryDirectory() as tmp:
            # Dotfile rom_id sanitization ("..") must never create hidden dotfiles.
            bpath, mpath = write_atomic_backup(
                stock,
                Path(tmp),
                ecu_id="..",
                rom_id="..",
                provider_id="sim.flash",
            )
            self.assertFalse(bpath.name.startswith("."))
            self.assertEqual(bpath.read_bytes(), bytes(stock))
            meta = json.loads(mpath.read_text(encoding="utf-8"))
            self.assertEqual(meta["sha256"], hashlib.sha256(stock).hexdigest())
            self.assertEqual(meta["size_bytes"], len(stock))

            # Second write never overwrites existing stock backup.
            bpath2, _mpath2 = write_atomic_backup(
                stock,
                Path(tmp),
                ecu_id="..",
                rom_id="..",
                provider_id="sim.flash",
            )
            self.assertNotEqual(bpath, bpath2)
            self.assertTrue(bpath.exists())
            self.assertTrue(bpath2.exists())

    def test_ids_compatible_strict_matching(self) -> None:
        self.assertTrue(_ids_compatible("JK08A", "JK08A"))
        self.assertTrue(_ids_compatible("23710-JK08A", "JK08A"))
        self.assertTrue(_ids_compatible("JK08A", "23710JK08A"))
        self.assertFalse(_ids_compatible("", "JK08A"))
        self.assertFalse(_ids_compatible("1", "SW-UDS-1"))
        self.assertFalse(_ids_compatible("A", "23710JK08A"))
        self.assertFalse(_ids_compatible("JK78C", "JK08A"))

    def test_fail_closed_preflight_gates_block_unsafe_writes(self) -> None:
        stock = _make_rom_image(0x1000, rom_id="JK08A")
        rom_def = _make_rom_def(0x1000, rom_id="JK08A")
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
                rom_definition=rom_def,
                policy=p_ro,
                confirmed=True,
                confirm_token=good_token,
                checksum_verifier=_valid_checksum_report,
            )
            self.assertFalse(out_ro.ok)
            codes = {c.code for c in out_ro.preflight.blocking_failures}
            self.assertIn("read_only_mode", codes)
            self.assertIn("hardware_qualification", codes)
            # Preflight must NOT have created backup_dir as a side effect.
            self.assertFalse(bdir.exists())
            self.assertEqual(sim.write_calls, 0)
            self.assertEqual(sim.rom_bytes, stock)

            # 2) Missing RomDefinition fails closed on rom_id_match AND checksum_valid.
            sim.write_hardware_qualified = True
            p_live = FlashPolicy(read_only=False, dry_run=False, backup_dir=bdir)
            out_no_def = fsm.write_rom(
                sim,
                None,
                tuned_bytes,
                policy=p_live,
                confirmed=True,
                confirm_token=good_token,
                checksum_verifier=_valid_checksum_report,
            )
            self.assertFalse(out_no_def.ok)
            self.assertIn("rom_id_match", {c.code for c in out_no_def.preflight.blocking_failures})

            # 3) Corrupted/blank embedded ROM ID bytes in target image fail closed (no silent xmlid fallback).
            bad_id_img = bytearray(tuned_bytes)
            bad_id_img[0x10:0x15] = b"\x00\x00\x00\x00\x00"
            out_bad_id = fsm.write_rom(
                sim,
                None,
                bytes(bad_id_img),
                rom_definition=rom_def,
                policy=p_live,
                confirmed=True,
                confirm_token=expected_confirmation_token("JK08A", hashlib.sha256(bytes(bad_id_img)).hexdigest()),
                checksum_verifier=_valid_checksum_report,
            )
            self.assertFalse(out_bad_id.ok)
            self.assertIn("rom_id_match", {c.code for c in out_bad_id.preflight.blocking_failures})

            # 4) Missing checksum verifier / 0-domain ChecksumReport / invalid checksum fail closed.
            out_no_cs = fsm.write_rom(
                sim,
                None,
                tuned_bytes,
                rom_definition=rom_def,
                policy=p_live,
                confirmed=True,
                confirm_token=good_token,
            )
            self.assertFalse(out_no_cs.ok)
            self.assertIn("checksum_valid", {c.code for c in out_no_cs.preflight.blocking_failures})

            out_zero_cs = fsm.write_rom(
                sim,
                None,
                tuned_bytes,
                rom_definition=rom_def,
                policy=p_live,
                confirmed=True,
                confirm_token=good_token,
                checksum_verifier=_empty_checksum_report,
            )
            self.assertFalse(out_zero_cs.ok)
            self.assertIn("checksum_valid", {c.code for c in out_zero_cs.preflight.blocking_failures})

            out_bad_cs = fsm.write_rom(
                sim,
                None,
                tuned_bytes,
                rom_definition=rom_def,
                policy=p_live,
                confirmed=True,
                confirm_token=good_token,
                checksum_verifier=_invalid_checksum_report,
            )
            self.assertFalse(out_bad_cs.ok)
            self.assertIn("checksum_valid", {c.code for c in out_bad_cs.preflight.blocking_failures})

            # 5) Wrong confirmation token fails closed.
            out_bad_tok = fsm.write_rom(
                sim,
                None,
                tuned_bytes,
                rom_definition=rom_def,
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

            # 6) Low battery voltage fails closed AND stale caller ecu_identity cannot bypass live voltage check!
            sim.battery_voltage = 11.1
            stale_ident = FlashEcuIdentity(ecu_id="JK08A", rom_id="JK08A", rom_size=0x1000, battery_voltage=13.0)
            out_low_v = fsm.write_rom(
                sim,
                None,
                tuned_bytes,
                rom_definition=rom_def,
                policy=p_live,
                confirmed=True,
                confirm_token=good_token,
                checksum_verifier=_valid_checksum_report,
                ecu_identity=stale_ident,
            )
            self.assertFalse(out_low_v.ok)
            self.assertIn("battery_voltage", {c.code for c in out_low_v.preflight.blocking_failures})
            sim.battery_voltage = 12.6

            # 7) Wrong image size fails closed.
            out_size = fsm.write_rom(
                sim,
                None,
                tuned_bytes[:1024],
                rom_definition=rom_def,
                policy=p_live,
                confirmed=True,
                confirm_token=expected_confirmation_token(
                    "JK08A", hashlib.sha256(tuned_bytes[:1024]).hexdigest()
                ),
                checksum_verifier=_valid_checksum_report,
            )
            self.assertFalse(out_size.ok)
            self.assertIn("image_size_match", {c.code for c in out_size.preflight.blocking_failures})

            # 8) Missing backup_dir fails closed when automatic backup is required.
            p_nobkp = FlashPolicy(read_only=False, dry_run=False, backup_dir=None)
            out_nobkp = fsm.write_rom(
                sim,
                None,
                tuned_bytes,
                rom_definition=rom_def,
                policy=p_nobkp,
                confirmed=True,
                confirm_token=good_token,
                checksum_verifier=_valid_checksum_report,
            )
            self.assertFalse(out_nobkp.ok)
            self.assertIn("backup_dir_ready", {c.code for c in out_nobkp.preflight.blocking_failures})

            # 9) Provider without supports_verify or supports_read fails closed when policy requires them.
            class _NoVerifyReadProv:
                provider_id = "bare.prov"
                display_name = "Bare"
                supported_ecus = ("JK08A",)
                capabilities = FlashCapabilities(
                    supports_read=False,
                    supports_verify=False,
                    supports_write=True,
                    write_hardware_qualified=True,
                    expected_rom_sizes=(0x1000,),
                    block_size=0x400,
                )

                def identify_ecu(self, _conn):
                    return FlashEcuIdentity(ecu_id="JK08A", rom_id="JK08A", rom_size=0x1000, battery_voltage=12.6)

                def read_rom(self, _conn, *, on_progress=None):
                    raise NotImplementedError

                def write_rom(self, _conn, _img, *, confirmed=False, on_progress=None):
                    return FlashResult(ok=True)

                def verify_rom(self, _conn, _img):
                    raise NotImplementedError

            self.assertFalse(provider_capabilities(_NoVerifyReadProv()).supports_verify)
            pf_novr = fsm.preflight_write(
                _NoVerifyReadProv(),
                None,
                tuned_bytes,
                rom_definition=rom_def,
                policy=p_live,
                confirmed=True,
                confirm_token=good_token,
                checksum_verifier=_valid_checksum_report,
            )
            self.assertFalse(pf_novr.passed)
            novr_codes = {c.code for c in pf_novr.blocking_failures}
            self.assertIn("readback_capable", novr_codes)
            self.assertIn("verify_capable", novr_codes)
            self.assertEqual(sim.write_calls, 0)

    def test_simulated_read_verify_compare_dry_run_block_write_abort_and_recovery(self) -> None:
        stock = _make_rom_image(0x1000, rom_id="JK08A")
        rom_def = _make_rom_def(0x1000, rom_id="JK08A")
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

            # 2) Dry-run simulation plans block 1 without modifying ECU flash OR writing disk backups.
            dry_out = fsm.write_rom(
                sim,
                None,
                tuned_bytes,
                rom_definition=rom_def,
                policy=FlashPolicy(read_only=True, dry_run=True, backup_dir=bdir),
                checksum_verifier=_valid_checksum_report,
            )
            self.assertTrue(dry_out.ok, dry_out.error)
            self.assertTrue(dry_out.dry_run)
            self.assertEqual(dry_out.blocks_written, (1,))
            self.assertIsNone(dry_out.backup_path)
            self.assertFalse(bdir.exists())
            self.assertEqual(sim.write_calls, 0)
            self.assertEqual(sim.rom_bytes, stock)

            # 3) Write-abort during backup stage aborts cleanly before erase; concurrent preflight blocked.
            busy_check: list[bool] = []

            def _abort_on_backup(prog) -> None:
                if prog.state == "backup" and prog.bytes_done > 0:
                    pf_busy = fsm.preflight_write(sim, None, tuned_bytes, rom_definition=rom_def)
                    busy_check.append("operation_busy" in {c.code for c in pf_busy.blocking_failures})
                    fsm.abort()

            live_policy = FlashPolicy(read_only=False, dry_run=False, backup_dir=bdir)
            write_token = expected_confirmation_token("JK08A", tuned_sha, operation="write")
            abort_out = fsm.write_rom(
                sim,
                None,
                tuned_bytes,
                rom_definition=rom_def,
                policy=live_policy,
                confirmed=True,
                confirm_token=write_token,
                checksum_verifier=_valid_checksum_report,
                on_progress=_abort_on_backup,
            )
            self.assertFalse(abort_out.ok)
            self.assertEqual(abort_out.state, "aborted")
            self.assertFalse(abort_out.ecu_corrupted_possible)
            self.assertTrue(busy_check and busy_check[0])
            self.assertFalse(fsm.is_active)
            self.assertEqual(sim.write_calls, 0)

            # 4) Abort requested AFTER entering point-of-no-return (writing) does NOT raise mid-write!
            def _abort_after_ponr(prog) -> None:
                if prog.state == "writing":
                    fsm.abort()

            ok_out = fsm.write_rom(
                sim,
                None,
                tuned_bytes,
                rom_definition=rom_def,
                policy=live_policy,
                confirmed=True,
                confirm_token=write_token,
                mode="block",
                checksum_verifier=_valid_checksum_report,
                on_progress=_abort_after_ponr,
            )
            self.assertTrue(ok_out.ok, ok_out.error)
            self.assertEqual(ok_out.blocks_written, (1,))
            self.assertEqual(sim.last_written_blocks, (1,))
            self.assertEqual(sim.rom_bytes, tuned_bytes)
            assert ok_out.backup_path is not None
            self.assertEqual(ok_out.backup_path.read_bytes(), stock)

            # 5) Fault during write corrupts ECU and sets ecu_corrupted_possible=True; Recovery restores stock.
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
                rom_definition=rom_def,
                policy=live_policy,
                confirmed=True,
                confirm_token=tuned2_token,
                checksum_verifier=_valid_checksum_report,
            )
            self.assertFalse(fault_out.ok)
            self.assertTrue(fault_out.ecu_corrupted_possible)
            self.assertTrue(sim.corrupted)
            assert fault_out.backup_path is not None

            sim.fail_write_after_blocks = None
            backup_bytes = ok_out.backup_path.read_bytes()
            rec_token = expected_confirmation_token("JK08A", stock_sha, operation="recovery")
            rec_out = fsm.recover_ecu(
                sim,
                None,
                backup_bytes,
                rom_definition=rom_def,
                policy=live_policy,
                confirmed=True,
                confirm_token=rec_token,
                checksum_verifier=_valid_checksum_report,
            )
            self.assertTrue(rec_out.ok, rec_out.error)
            self.assertFalse(sim.corrupted)
            self.assertEqual(sim.rom_bytes, stock)
            self.assertEqual(active_transitions[-1], ("complete", False))

    def test_nisprog_plugin_real_npkern_protocol_and_kline(self) -> None:
        # 1) Verified CRC & checksum primitives
        self.assertEqual(boot_crc16_reflected(b"123456789"), 0x6F91)
        self.assertEqual(npkern_cks_add8(b"\xFF\x01"), 0x01)  # 0x100 -> carry wrap -> 0x01
        self.assertNotEqual(npkern_crc16_baad(b"123456789"), 0)

        # 2) Plugin contract + explicit host registration + real hyphenated transport IDs
        report = verify_plugin_contract(NisprogFlashPlugin())
        self.assertTrue(report.passed, [i.message for i in report.issues])
        host = create_plugin_host(include_vq_defaults=False)
        self.assertIsNone(host.flash_providers.get("nisprog.sh705x"))
        nis_default = NisprogFlashProvider()
        self.assertEqual(
            provider_capabilities(nis_default).supported_transports,
            ("j2534", "python-can", "serial-kline"),
        )
        self.assertEqual(provider_capabilities(nis_default).expected_rom_sizes, (0x100000,))

        # 3) Mocked SH7058 ECU speaking real Nissan NCS 0x23 (6-byte, no ALFID) + real npkern iso_cmds.h
        rom_size = 0x800  # 2 KiB = 2 x 1 KiB blocks (1024 B aligned for SID_CONF_CKS1)
        block_size = 0x400
        rom = bytearray(_make_rom_image(rom_size, rom_id="JK08A"))
        rom_def = _make_rom_def(rom_size, rom_id="JK08A")
        tuned = bytearray(rom)
        tuned[0x400:0x440] = b"\xCC" * 0x40  # block 1 only
        tuned_bytes = bytes(tuned)
        seed_bytes = b"\x12\x34\x56\x78"
        seed_key_fn = lambda s: bytes(b ^ 0xA5 for b in s)
        state = {
            "unlocked": False,
            "kernel_started": False,
            "fl_ready": False,
            "unprotected": False,
            "erased": set(),
            "reset": False,
            "reject_session": False,
        }

        def _ecu_responder(req_id: int, pdu: bytes) -> bytes:
            sid = pdu[0]
            if req_id == 0x7E0:
                if sid == 0x10:
                    if state["reject_session"]:
                        return bytes((0x7F, 0x10, 0x22))
                    return bytes((0x50, pdu[1]))
                if sid == 0x3E:
                    return bytes((0x7E, pdu[1] if len(pdu) > 1 else 0x01))
                if sid == 0x21 and len(pdu) >= 2 and pdu[1] == 0x10:
                    return bytes((0x61, 0x10)) + b"JK08A"
                if sid == 0x23:
                    # Nissan NCS 6-byte format: <0x23> <addr:4B> <len:2B>
                    addr, nbytes = struct.unpack(">IH", pdu[1:7])
                    return bytes((0x63,)) + bytes(rom[addr : addr + nbytes])
                if sid == 0x27 and pdu[1] == 0x01:
                    return bytes((0x67, 0x01)) + seed_bytes
                if sid == 0x27 and pdu[1] == 0x02:
                    if pdu[2:] == seed_key_fn(seed_bytes):
                        state["unlocked"] = True
                        return bytes((0x67, 0x02))
                    return bytes((0x7F, 0x27, 0x35))
            if req_id == 0x700 and state["unlocked"]:
                if sid == NPKERN_SID_STARTCOMM:
                    state["kernel_started"] = True
                    return bytes((0xC1, 0x67, 0x8F))
                if not state["kernel_started"]:
                    return bytes((0x7F, sid, 0x22))
                if sid == NPKERN_SID_FLREQ:
                    state["fl_ready"] = True
                    return bytes((0x74,))
                if sid == NPKERN_SID_FLASH and state["fl_ready"]:
                    sub = pdu[1]
                    if sub == NPKERN_SIDFL_UNPROTECT and len(pdu) == 3 and pdu[2] == 0xAA:
                        state["unprotected"] = True
                        return bytes((0xFC,))
                    if sub == NPKERN_SIDFL_EB and len(pdu) == 3 and state["unprotected"]:
                        blk = pdu[2]
                        state["erased"].add(blk)
                        rom[blk * block_size : (blk + 1) * block_size] = b"\xFF" * block_size
                        return bytes((0xFC,))
                    if sub == NPKERN_SIDFL_WB and len(pdu) == NPKERN_SIDFL_WB_DLEN + 6 and state["unprotected"]:
                        body = pdu[2 : 2 + 3 + NPKERN_SIDFL_WB_DLEN]
                        if npkern_cks_add8(body) != pdu[-1]:
                            return bytes((0x7F, sid, 0x99))
                        addr = (body[0] << 16) | (body[1] << 8) | body[2]
                        rom[addr : addr + NPKERN_SIDFL_WB_DLEN] = body[3:]
                        return bytes((0xFC,))
                    return bytes((0x7F, sid, 0x12))
                if sid == NPKERN_SID_CONF and len(pdu) == 12 and pdu[1] == NPKERN_SID_CONF_CKS1:
                    chunkno, c0, c1, c2, c3 = struct.unpack(">HHHHH", pdu[2:12])
                    for i, want in enumerate((c0, c1, c2, c3)):
                        start = (chunkno + i) * NPKERN_ROMCRC_CHUNKSIZE
                        got = npkern_crc16_baad(rom[start : start + NPKERN_ROMCRC_CHUNKSIZE])
                        if got != want:
                            return bytes((0x7F, sid, 0x99))
                    return bytes((0xFE,))
                if sid == NPKERN_SID_RESET:
                    state["reset"] = True
                    return bytes((0x51,))
            return bytes((0x7F, sid, 0x11))

        conn = _LoopbackIsoTpConnection(_ecu_responder, battery_voltage=12.7)
        ro_prov = NisprogFlashProvider(
            NisprogConfig(rom_size=rom_size, block_size=block_size, read_chunk_size=0x40, hardware_qualified=False)
        )
        fsm = FlashStateMachine()
        with tempfile.TemporaryDirectory() as tmp:
            bdir = Path(tmp) / "bkp"
            # 0x10 negative response must NOT be silently ignored!
            state["reject_session"] = True
            fail_sess = fsm.read_rom(ro_prov, conn)
            self.assertFalse(fail_sess.ok)
            state["reject_session"] = False

            dump = fsm.read_rom(ro_prov, conn)
            self.assertTrue(dump.ok, dump.error)
            self.assertEqual(dump.rom_bytes, bytes(rom))

            # Missing kernel_tx_id/kernel_rx_id fails closed even when hardware_qualified=True!
            no_kid_prov = NisprogFlashProvider(
                NisprogConfig(
                    rom_size=rom_size,
                    block_size=block_size,
                    seed_key_fn=seed_key_fn,
                    hardware_qualified=True,
                )
            )
            res_nokid = no_kid_prov.write_blocks(conn, tuned_bytes, (1,), confirmed=True)
            self.assertFalse(res_nokid.ok)
            self.assertIn("kernel_tx_id", res_nokid.detail)

            # Missing seed_key_fn fails closed on 0x27 unlock (no fake POSIX LCG fallback).
            no_sk_prov = NisprogFlashProvider(
                NisprogConfig(
                    rom_size=rom_size,
                    block_size=block_size,
                    kernel_tx_id=0x700,
                    kernel_rx_id=0x708,
                    hardware_qualified=True,
                )
            )
            with self.assertRaises(ProtocolError):
                no_sk_prov.write_blocks(conn, tuned_bytes, (1,), confirmed=True)

            # Full bench-qualified real npkern flow via FlashStateMachine!
            tok = expected_confirmation_token("JK08A", hashlib.sha256(tuned_bytes).hexdigest())
            rw_prov = NisprogFlashProvider(
                NisprogConfig(
                    rom_size=rom_size,
                    block_size=block_size,
                    read_chunk_size=0x40,
                    kernel_tx_id=0x700,
                    kernel_rx_id=0x708,
                    seed_key_fn=seed_key_fn,
                    hardware_qualified=True,
                )
            )
            written = fsm.write_rom(
                rw_prov,
                conn,
                tuned_bytes,
                rom_definition=rom_def,
                policy=FlashPolicy(read_only=False, dry_run=False, backup_dir=bdir),
                confirmed=True,
                confirm_token=tok,
                mode="block",
                checksum_verifier=_valid_checksum_report,
            )
            self.assertTrue(written.ok, written.error)
            self.assertEqual(written.blocks_written, (1,))
            self.assertEqual(state["erased"], {1})
            self.assertTrue(state["reset"])
            self.assertEqual(bytes(rom), tuned_bytes)

            # Real ISO 14230 K-Line transport over write_bytes/read_bytes (with NRC 0x78 handling!).
            kconn = _LoopbackKlineConnection(
                lambda pdu: _ecu_responder(0x7E0, pdu),
                pending_once_for_sid=0x23,
            )
            kline_prov = NisprogFlashProvider(
                NisprogConfig(
                    rom_size=rom_size,
                    block_size=block_size,
                    read_chunk_size=0x40,
                    transport_mode="kline",
                    hardware_qualified=False,
                )
            )
            kdump = fsm.read_rom(kline_prov, kconn)
            self.assertTrue(kdump.ok, kdump.error)
            self.assertEqual(kdump.rom_bytes, tuned_bytes)

    def test_uds_flasher_plugin_bsc_wrap_alfid_and_strict_checks(self) -> None:
        report = verify_plugin_contract(UdsFlashPlugin())
        self.assertTrue(report.passed, [i.message for i in report.issues])
        self.assertEqual(
            provider_capabilities(UdsFlashProvider()).supported_transports,
            ("j2534", "python-can"),
        )

        # Size chosen so 4-byte chunks produce 260 consecutive 0x36 transfers, exercising 0xFE->0xFF->0x00->0x01!
        rom_size = 0x820  # 2080 B; block 0 = 1040 B (260 x 4 B chunks)
        block_size = 0x410
        rom = bytearray(_make_rom_image(rom_size, rom_id="SW-UDS-1"))
        rom_def = _make_rom_def(rom_size, rom_id="SW-UDS-1")
        tuned = bytearray(rom)
        tuned[0x040:0x060] = b"\x77" * 0x20
        tuned_bytes = bytes(tuned)
        seed = b"\xAA\xBB\xCC\xDD"
        key_fn = lambda s: bytes(b ^ 0x5A for b in s)
        st: dict[str, object] = {
            "unlocked": False,
            "dl_addr": 0,
            "dl_off": 0,
            "expected_bsc": 1,
            "seen_bscs": [],
            "erased": [],
            "reset": False,
            "check_mem_status": 0x00,
            "reject_session": False,
            "dead_dids": False,
        }

        def _uds_ecu(_req_id: int, pdu: bytes) -> bytes:
            sid = pdu[0]
            if sid == 0x10:
                if st["reject_session"]:
                    return bytes((0x7F, 0x10, 0x22))
                return bytes((0x50, pdu[1]))
            if sid == 0x22:
                if st["dead_dids"]:
                    return bytes((0x7F, 0x22, 0x31))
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
                # Supports dynamic read_alfid (test uses 0x24: 4B addr + 2B len)
                alfid = pdu[1]
                alen = alfid & 0x0F
                slen = (alfid >> 4) & 0x0F
                addr = int.from_bytes(pdu[2 : 2 + alen], "big")
                nbytes = int.from_bytes(pdu[2 + alen : 2 + alen + slen], "big")
                return bytes((0x63,)) + bytes(rom[addr : addr + nbytes])
            if sid == 0x31 and pdu[1] == 0x01 and pdu[2:4] == b"\xFF\x00":
                # Matches address_len_format=0x23 (3B addr + 2B len)
                addr = int.from_bytes(pdu[4:7], "big")
                length = int.from_bytes(pdu[7:9], "big")
                st["erased"].append((addr, length))  # type: ignore[union-attr]
                rom[addr : addr + length] = b"\xFF" * length
                return bytes((0x71, 0x01, 0xFF, 0x00))
            if sid == 0x31 and pdu[1] == 0x01 and pdu[2:4] == b"\x02\x02":
                return bytes((0x71, 0x01, 0x02, 0x02, int(st["check_mem_status"])))
            if sid == 0x34 and st["unlocked"]:
                alfid = pdu[2]
                alen = alfid & 0x0F
                addr = int.from_bytes(pdu[3 : 3 + alen], "big")
                st["dl_addr"] = addr
                st["dl_off"] = 0
                st["expected_bsc"] = 1
                # maxNumberOfBlockLength = 6 (4 payload + 2 header) -> 260 packets for 1040 B!
                return bytes((0x74, 0x10, 0x06))
            if sid == 0x36 and st["unlocked"]:
                bsc = pdu[1]
                if bsc != st["expected_bsc"]:
                    return bytes((0x7F, 0x36, 0x73))  # wrongBlockSequenceCounter
                st["seen_bscs"].append(bsc)  # type: ignore[union-attr]
                st["expected_bsc"] = (bsc + 1) & 0xFF
                chunk = pdu[2:]
                pos = int(st["dl_addr"]) + int(st["dl_off"])
                rom[pos : pos + len(chunk)] = chunk
                st["dl_off"] = int(st["dl_off"]) + len(chunk)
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
                rom_size=rom_size,
                block_size=block_size,
                read_chunk_size=0x104,  # > 255 bytes, requires read_alfid=0x24
                read_alfid=0x24,
                address_len_format=0x23,
                transfer_chunk_size=0x40,
                seed_key_fn=key_fn,
                check_memory_routine_id=0x0202,
                hardware_qualified=True,
            )
        )
        fsm = FlashStateMachine()
        with tempfile.TemporaryDirectory() as tmp:
            bdir = Path(tmp) / "bkp"

            # Dead DIDs must raise ProtocolError instead of passing identify_ecu!
            st["dead_dids"] = True
            with self.assertRaises(ProtocolError):
                prov.identify_ecu(conn)
            st["dead_dids"] = False

            # Rejected 0x10 session must fail!
            st["reject_session"] = True
            with self.assertRaises(ProtocolError):
                prov.read_rom(conn)
            st["reject_session"] = False

            ident = prov.identify_ecu(conn)
            self.assertEqual(ident.rom_id, "SW-UDS-1")
            self.assertEqual(ident.extra.get("vin"), "JN1CV6AR000000001")

            # CheckMemory positive SID with non-zero status byte must fail!
            st["check_mem_status"] = 0x01
            bad_cm = prov.write_blocks(conn, tuned_bytes, (0,), confirmed=True)
            self.assertFalse(bad_cm.ok)
            self.assertIn("CheckMemory", bad_cm.detail)
            # Reset ECU ROM back to original before full FSM run
            rom[:] = _make_rom_image(rom_size, rom_id="SW-UDS-1")
            st["seen_bscs"].clear()  # type: ignore[union-attr]
            st["erased"].clear()  # type: ignore[union-attr]
            st["check_mem_status"] = 0x00

            tok = expected_confirmation_token("SW-UDS-1", hashlib.sha256(tuned_bytes).hexdigest())
            out = fsm.write_rom(
                prov,
                conn,
                tuned_bytes,
                rom_definition=rom_def,
                policy=FlashPolicy(read_only=False, dry_run=False, backup_dir=bdir),
                confirmed=True,
                confirm_token=tok,
                mode="block",
                checksum_verifier=_valid_checksum_report,
            )
            self.assertTrue(out.ok, out.error)
            self.assertEqual(out.blocks_written, (0,))
            self.assertEqual(st["erased"], [(0, block_size)])
            self.assertTrue(st["reset"])
            self.assertEqual(bytes(rom), tuned_bytes)
            # Verify exact ISO 14229-1 BSC sequence wrap 0xFE -> 0xFF -> 0x00 -> 0x01!
            seen = list(st["seen_bscs"])  # type: ignore[arg-type]
            self.assertEqual(len(seen), 260)
            self.assertEqual(seen[253:258], [0xFE, 0xFF, 0x00, 0x01, 0x02])

    def test_round2_sh705x_erase_geometry_jdm_2110_and_strict_protocol_guards(self) -> None:
        from tools.can_dashboard.plugins.flashers import (
            SH7058_ERASE_BLOCKS,
            SH7058_ROM_SIZE,
            SH7059_ERASE_BLOCKS,
            SH7059_ROM_SIZE,
        )
        from tools.can_dashboard.protocols.base import IsoTpRequestClient

        # 1) SH7058 / SH7059 exact non-uniform hardware erase blocks (16 blocks EB0..EB15).
        self.assertEqual(len(SH7058_ERASE_BLOCKS), 16)
        self.assertEqual(len(SH7059_ERASE_BLOCKS), 16)
        self.assertEqual(SH7058_ERASE_BLOCKS[-1][1], SH7058_ROM_SIZE)
        self.assertEqual(SH7059_ERASE_BLOCKS[-1][1], SH7059_ROM_SIZE)
        self.assertEqual(SH7058_ERASE_BLOCKS[8], (0x008000, 0x020000))  # 96 KiB calibration block

        # Modifying 0x10000 in 1 MiB SH7058 ROM maps to EB8 (0x8000..0x20000), NEVER bootloader EB1!
        base_1m = bytearray(SH7058_ROM_SIZE)
        mod_1m = bytearray(base_1m)
        mod_1m[0x10000] = 0x42
        cmp_1m = compare_rom_images(base_1m, mod_1m, erase_blocks=SH7058_ERASE_BLOCKS)
        self.assertEqual(cmp_1m.differing_blocks, (8,))
        self.assertEqual(cmp_1m.diff_regions[0].block_index, 8)

        # Default NisprogFlashProvider exposes SH7058_ERASE_BLOCKS in capabilities().
        nis_1m = NisprogFlashProvider(NisprogConfig(mcu="SH7058", rom_size=SH7058_ROM_SIZE))
        self.assertEqual(nis_1m.capabilities().erase_blocks, SH7058_ERASE_BLOCKS)

        # 2) Real JDM 23710-JK08A 0x21 0x10 reply ("1JK08A00000") matches vq-rom-defs RomIdDef(ecu_id="1JK08A").
        rom_size = 0x800
        jdm_rom = bytearray(_make_rom_image(rom_size, rom_id="JK08A"))
        jdm_def = RomDefinition(
            rom_id=RomIdDef(
                xmlid="JK08A",
                ecu_id="1JK08A",
                internal_id_address=0x10,
                internal_id_string="JK08A",
                file_size=rom_size,
            ),
            checksum_layout=None,
            tables=(),
        )
        jdm_conn = _LoopbackIsoTpConnection(
            lambda _rid, pdu: (
                bytes((0x50, pdu[1]))
                if pdu[0] == 0x10
                else (bytes((0x61, 0x10)) + b"1JK08A00000")
                if pdu[0] == 0x21
                else bytes((0x7F, pdu[0], 0x11))
            ),
            battery_voltage=12.6,
        )
        nis_jdm = NisprogFlashProvider(NisprogConfig(rom_size=rom_size, block_size=0x400, hardware_qualified=True))
        ident = nis_jdm.identify_ecu(jdm_conn)
        self.assertEqual(ident.rom_id, "1JK08A")
        self.assertEqual(ident.extra.get("raw_21_10"), "1JK08A00000")
        fsm = FlashStateMachine()
        pf_jdm = fsm.preflight_write(
            nis_jdm,
            jdm_conn,
            bytes(jdm_rom),
            rom_definition=jdm_def,
            policy=FlashPolicy(read_only=True, dry_run=True),
            checksum_verifier=_valid_checksum_report,
        )
        self.assertTrue(pf_jdm.passed, [c.detail for c in pf_jdm.blocking_failures])

        # 3) IsoTpRequestClient battery voltage unwrapping + NaN/bool voltage blocking live writes!
        wrapped = IsoTpRequestClient(jdm_conn, tx_id=0x7E0, rx_id=0x7E8)
        self.assertAlmostEqual(nis_jdm.read_battery_voltage(wrapped) or 0.0, 12.6)
        self.assertAlmostEqual(UdsFlashProvider().read_battery_voltage(wrapped) or 0.0, 12.6)

        jdm_conn._battery_voltage = float("nan")
        pf_nan = fsm.preflight_write(
            nis_jdm,
            jdm_conn,
            bytes(jdm_rom),
            rom_definition=jdm_def,
            policy=FlashPolicy(read_only=False, dry_run=False, backup_dir=Path(tempfile.gettempdir())),
            confirmed=True,
            confirm_token=expected_confirmation_token("1JK08A", hashlib.sha256(bytes(jdm_rom)).hexdigest()),
            checksum_verifier=_valid_checksum_report,
        )
        self.assertFalse(pf_nan.passed)
        self.assertIn("battery_voltage", {c.code for c in pf_nan.blocking_failures})
        jdm_conn._battery_voltage = 12.6

        # 4) NisprogConfig invalid transport_mode rejected; "auto" detects K-Line TransportConnection!
        with self.assertRaises(ValueError):
            NisprogConfig(transport_mode="isotp")
        kconn = _LoopbackKlineConnection(
            lambda pdu: bytes((0x50, pdu[1])) if pdu[0] == 0x10 else bytes((0x61, 0x10)) + b"1JK08A00000"
        )
        nis_auto = NisprogFlashProvider(NisprogConfig(rom_size=rom_size, block_size=0x400))
        self.assertEqual(nis_auto.identify_ecu(kconn).protocol, "nisprog-kline")

        # 5) UdsFlashProvider._client rejects mismatched IsoTpRequestClient CAN IDs;
        #    EraseMemory non-zero status and 0x11 HardReset 0x7F both fail; out-of-range blocks rejected.
        wrong_client = IsoTpRequestClient(jdm_conn, tx_id=0x7E1, rx_id=0x7E9)
        uds_prov = UdsFlashProvider(
            UdsFlashConfig(
                tx_id=0x7E0,
                rx_id=0x7E8,
                rom_size=0x400,
                block_size=0x200,
                hardware_qualified=True,
            )
        )
        # Re-wraps underlying TransportConnection to target 0x7E0/0x7E8 instead of sending to 0x7E1!
        rebound = uds_prov._client(wrong_client)
        self.assertEqual((rebound.tx_id, rebound.rx_id), (0x7E0, 0x7E8))
        # Out-of-range block index rejected before touching bus.
        oob = uds_prov.write_blocks(jdm_conn, b"\x00" * 0x400, (99,), confirmed=True)
        self.assertFalse(oob.ok)
        self.assertIn("out-of-range", oob.detail)

        # EraseMemory returning non-zero status byte 0x01 fails!
        bad_erase_conn = _LoopbackIsoTpConnection(
            lambda _rid, pdu: (
                bytes((0x50, pdu[1]))
                if pdu[0] == 0x10
                else bytes((0x71, 0x01, 0xFF, 0x00, 0x01))
                if pdu[0] == 0x31
                else bytes((0x7F, pdu[0], 0x11))
            ),
            rx_ids=(0x7E0,),
            tx_map={0x7E0: 0x7E8},
        )
        with self.assertRaises(ProtocolError):
            uds_prov.write_blocks(bad_erase_conn, b"\x00" * 0x400, (0,), confirmed=True)

        # 0x11 HardReset returning 0x7F 0x11 0x22 returns ok=False!
        bad_reset_conn = _LoopbackIsoTpConnection(
            lambda _rid, pdu: (
                bytes((0x50, pdu[1]))
                if pdu[0] == 0x10
                else bytes((0x71, 0x01, 0xFF, 0x00, 0x00))
                if pdu[0] == 0x31
                else bytes((0x74, 0x20, 0x01, 0x02))
                if pdu[0] == 0x34
                else bytes((0x76, pdu[1]))
                if pdu[0] == 0x36
                else bytes((0x77,))
                if pdu[0] == 0x37
                else bytes((0x7F, 0x11, 0x22))
                if pdu[0] == 0x11
                else bytes((0x7F, pdu[0], 0x11))
            ),
            rx_ids=(0x7E0,),
            tx_map={0x7E0: 0x7E8},
        )
        res_rst = uds_prov.write_blocks(bad_reset_conn, b"\x00" * 0x400, (0,), confirmed=True)
        self.assertFalse(res_rst.ok)
        self.assertIn("HardReset", res_rst.detail)

    def test_round3_safety_protocol_and_mcp_lockout_hardening(self) -> None:
        from tools.can_dashboard.controller import DashboardController
        from tools.can_dashboard.mcp.bridge import HeadlessWorkbenchBridge
        from tools.can_dashboard.mcp.errors import McpToolError
        from tools.can_dashboard.mcp.protocol import ToolRegistry
        from tools.can_dashboard.mcp.tools_can import register_can_tools
        from tools.can_dashboard.mcp.tools_write import register_write_tools
        from tools.can_dashboard.plugins.flashers.nisprog import (
            SH7058_ERASE_BLOCKS,
            SH7058_ROM_SIZE,
            SH7059_ERASE_BLOCKS,
            SH7059_ROM_SIZE,
            _recv_kline_frame,
        )
        from tools.can_dashboard.protocols.base import IsoTpRequestClient
        from tools.can_dashboard.transport.isotp import IsoTpTimeoutError

        # 1) SH7058*/SH7059* MCU variants resolve exact hardware erase blocks; invalid configs rejected.
        self.assertEqual(NisprogConfig(mcu="SH7058S").resolved_erase_blocks(), SH7058_ERASE_BLOCKS)
        self.assertEqual(NisprogConfig(mcu="SH705828N").resolved_erase_blocks(), SH7058_ERASE_BLOCKS)
        self.assertEqual(
            NisprogConfig(mcu="SH705927N", rom_size=SH7059_ROM_SIZE).resolved_erase_blocks(),
            SH7059_ERASE_BLOCKS,
        )
        with self.assertRaises(ValueError):
            NisprogConfig(diag_tx_id=0x7E0, diag_rx_id=0x7E0)
        with self.assertRaises(ValueError):
            NisprogConfig(rom_size=0x400, erase_blocks=((0x100, 0x400),))
        with self.assertRaises(ValueError):
            NisprogConfig(rom_size=0x400, erase_blocks=((0x0, 0x100), (0x200, 0x400)))
        with self.assertRaises(ValueError):
            UdsFlashConfig(tx_id=0x7E0, rx_id=0x7E0)
        with self.assertRaises(ValueError):
            UdsFlashConfig(tx_id=0x800, rx_id=0x7E8, is_extended_id=False)

        # blk >= 256 rejected before touching bus (never wraps to EB0!)
        nis_256 = NisprogFlashProvider(
            NisprogConfig(
                mcu="GENERIC",
                rom_size=0x100 * 300,
                block_size=0x100,
                kernel_tx_id=0x700,
                kernel_rx_id=0x708,
                hardware_qualified=True,
            )
        )
        bad_blk_res = nis_256.write_blocks(object(), b"\xAA" * (0x100 * 300), (256,), confirmed=True)
        self.assertFalse(bad_blk_res.ok)
        self.assertIn("255", bad_blk_res.detail)

        # 2) FlashStateMachine._op_lock never leaks on invalid image or invalid mode.
        stock = _make_rom_image(0x400)
        sim = SimulatedFlashProvider(stock, block_size=0x200)
        fsm = FlashStateMachine()
        bad_img_out = fsm.write_rom(sim, None, None)  # type: ignore[arg-type]
        self.assertFalse(bad_img_out.ok)
        bad_rec_out = fsm.recover_ecu(sim, None, None)  # type: ignore[arg-type]
        self.assertFalse(bad_rec_out.ok)
        bad_mode_out = fsm.write_rom(sim, None, stock, mode="BLOCK")  # type: ignore[arg-type]
        self.assertFalse(bad_mode_out.ok)
        self.assertIn("invalid flash write mode", bad_mode_out.error)
        self.assertTrue(fsm.read_rom(sim, None).ok)

        # 3) UDS pre-erase validation: transfer_chunk_size <= 0 and block-1 ALFID overflow fail BEFORE 0x31.
        erased_calls: list[bytes] = []

        def _track_erase(_rid: int, pdu: bytes) -> bytes:
            if pdu[0] == 0x10:
                return bytes((0x50, pdu[1]))
            if pdu[0] == 0x31:
                erased_calls.append(pdu)
                return bytes((0x71, 0x01, 0xFF, 0x00, 0x00))
            return bytes((0x7F, pdu[0], 0x11))

        conn_track = _LoopbackIsoTpConnection(_track_erase, rx_ids=(0x7E0,), tx_map={0x7E0: 0x7E8})
        uds_zero_chunk = UdsFlashProvider(
            UdsFlashConfig(rom_size=0x200, block_size=0x100, transfer_chunk_size=0, hardware_qualified=True)
        )
        res_zc = uds_zero_chunk.write_blocks(conn_track, b"\x00" * 0x200, (0,), confirmed=True)
        self.assertFalse(res_zc.ok)
        self.assertEqual(erased_calls, [])

        uds_alfid_ovf = UdsFlashProvider(
            UdsFlashConfig(
                rom_size=0x200,
                block_size=0x100,
                address_len_format=0x21,  # 1-byte address overflows on block 1 (0x100)
                hardware_qualified=True,
            )
        )
        res_ovf = uds_alfid_ovf.write_blocks(conn_track, b"\x00" * 0x200, (0, 1), confirmed=True)
        self.assertFalse(res_ovf.ok)
        self.assertEqual(erased_calls, [])

        # Silent ECU reset after 0x11 0x01 (IsoTpRequestClient wraps IsoTpTimeoutError in ProtocolError).
        def _silent_reset(_rid: int, pdu: bytes) -> bytes:
            if pdu[0] == 0x10:
                return bytes((0x50, pdu[1]))
            if pdu[0] == 0x31:
                return bytes((0x71, 0x01, 0xFF, 0x00, 0x00))
            if pdu[0] == 0x34:
                return bytes((0x74, 0x20, 0x01, 0x02))
            if pdu[0] == 0x36:
                return bytes((0x76, pdu[1]))
            if pdu[0] == 0x37:
                return bytes((0x77,))
            if pdu[0] == 0x11:
                raise IsoTpTimeoutError("ECU rebooted immediately without 0x51")
            return bytes((0x7F, pdu[0], 0x11))

        conn_silent = _LoopbackIsoTpConnection(_silent_reset, rx_ids=(0x7E0,), tx_map={0x7E0: 0x7E8})
        uds_ok = UdsFlashProvider(
            UdsFlashConfig(rom_size=0x200, block_size=0x200, hardware_qualified=True)
        )
        res_silent = uds_ok.write_blocks(conn_silent, b"\x11" * 0x200, (0,), confirmed=True)
        self.assertTrue(res_silent.ok, res_silent.detail)

        # Empty 0x27 seed fails closed in both UDS and nisprog.
        empty_seed_conn = _LoopbackIsoTpConnection(
            lambda _rid, pdu: bytes((0x50, pdu[1])) if pdu[0] == 0x10 else bytes((0x67, pdu[1])),
            rx_ids=(0x7E0,),
            tx_map={0x7E0: 0x7E8},
        )
        uds_seed = UdsFlashProvider(UdsFlashConfig(rom_size=0x100, seed_key_fn=lambda s: s))
        with self.assertRaises(ProtocolError):
            uds_seed.read_rom(empty_seed_conn)
        nis_seed = NisprogFlashProvider(NisprogConfig(rom_size=0x100, seed_key_fn=lambda s: s))
        with self.assertRaises(ProtocolError):
            nis_seed._security_unlock(empty_seed_conn)

        # 4) Engine hardening: gapped erase_blocks fails preflight; compare_rom_images detects gap tail;
        #    _probe_battery_voltage unwraps IsoTpRequestClient; non-bool checksum verifier fails closed;
        #    empty string backup_dir fails closed.
        class _GappedProvider:
            provider_id = "mock.gapped"
            display_name = "Gapped"
            supported_ecus = ("JK08A",)

            def capabilities(self) -> FlashCapabilities:
                return FlashCapabilities(
                    supports_read=True,
                    supports_verify=True,
                    supports_write=True,
                    supports_block_write=True,
                    write_hardware_qualified=True,
                    erase_blocks=((0x000, 0x100), (0x200, 0x400)),
                    block_size=0x100,
                )

            def identify_ecu(self, _conn):
                return FlashEcuIdentity(ecu_id="JK08A", rom_id="JK08A", rom_size=0x400)

        rom_def = _make_rom_def(0x400)
        pf_gap = fsm.preflight_write(
            _GappedProvider(),
            None,
            stock,
            rom_definition=rom_def,
            policy=FlashPolicy(read_only=False, dry_run=True),
            checksum_verifier=lambda _b: "CHECKSUM FAILED!",  # type: ignore[arg-type]
        )
        self.assertFalse(pf_gap.passed)
        fail_codes = {c.code for c in pf_gap.blocking_failures}
        self.assertIn("block_size_valid", fail_codes)
        self.assertIn("checksum_valid", fail_codes)

        # Tail gap detection in compare_rom_images
        cmp_gap = compare_rom_images(
            b"\x00" * 0x100,
            b"\x00" * 0x108,
            erase_blocks=((0x000, 0x100), (0x200, 0x400)),
        )
        self.assertFalse(cmp_gap.identical)
        self.assertEqual(cmp_gap.differing_blocks, (2,))

        # _probe_battery_voltage unwraps IsoTpRequestClient for providers without read_battery_voltage
        class _NoVbattProvider:
            provider_id = "mock.novbatt"
            display_name = "NoVbatt"
            supported_ecus = ("JK08A",)

            def capabilities(self) -> FlashCapabilities:
                return FlashCapabilities(
                    supports_read=True,
                    supports_verify=True,
                    supports_write=True,
                    write_hardware_qualified=True,
                    block_size=0x200,
                )

            def identify_ecu(self, _conn):
                return FlashEcuIdentity(ecu_id="JK08A", rom_id="JK08A", rom_size=0x400)

        low_v_conn = _LoopbackIsoTpConnection(
            lambda _rid, pdu: b"\x7F\x00\x11",
            rx_ids=(0x7E0,),
            tx_map={0x7E0: 0x7E8},
            battery_voltage=9.5,
        )
        wrapped_low_v = IsoTpRequestClient(low_v_conn, tx_id=0x7E0, rx_id=0x7E8)
        pf_low_v = fsm.preflight_write(
            _NoVbattProvider(),
            wrapped_low_v,
            stock,
            rom_definition=rom_def,
            policy=FlashPolicy(read_only=False, dry_run=False, backup_dir=""),
            confirmed=True,
            confirm_token=expected_confirmation_token("JK08A", hashlib.sha256(stock).hexdigest()),
            checksum_verifier=lambda _b: True,
        )
        self.assertFalse(pf_low_v.passed)
        self.assertIn("battery_voltage", {c.code for c in pf_low_v.blocking_failures})
        self.assertIn("backup_dir_ready", {c.code for c in pf_low_v.blocking_failures})

        # Boolean battery voltage reading rejected as probe error in both plugins
        low_v_conn._battery_voltage = True  # type: ignore[assignment]
        with self.assertRaises(TypeError):
            NisprogFlashProvider().read_battery_voltage(wrapped_low_v)
        with self.assertRaises(TypeError):
            UdsFlashProvider().read_battery_voltage(wrapped_low_v)

        # 5) K-Line frame validation (CARB 0x40 and zero-length 0x00 0x00 0x00) + flush + ext-id check
        class _RawBytesConn(TransportConnection):
            def __init__(self, rx_bytes: bytes) -> None:
                super().__init__(TransportConfig(provider_id="serial-kline", protocol="iso14230"))
                self._buf = bytearray(rx_bytes)
                self.flushed = 0

            def open(self) -> None:
                self._open = True

            def close(self) -> None:
                self._open = False

            def flush(self) -> None:
                self.flushed += 1

            def read_bytes(self, nbytes: int, timeout_s: float = 0.1) -> bytes:
                out = bytes(self._buf[:nbytes])
                del self._buf[:nbytes]
                return out

            def write_bytes(self, data: bytes) -> int:
                return len(data)

        with self.assertRaises(ProtocolError):
            _recv_kline_frame(_RawBytesConn(b"\x41\x00\x41"), timeout_s=0.1, clock=lambda: 0.0)
        with self.assertRaises(ProtocolError):
            _recv_kline_frame(_RawBytesConn(b"\x00\x00\x00"), timeout_s=0.1, clock=lambda: 0.0)
        ext_client = IsoTpRequestClient(low_v_conn, tx_id=0x7E0, rx_id=0x7E8, is_extended_id=True)
        rebuilt_nis = NisprogFlashProvider()._client(ext_client)
        self.assertFalse(rebuilt_nis.is_extended_id)

        # 6) MCP tools block CAN/source/recording mutations while flashing is active.
        ctrl = DashboardController()
        bridge = HeadlessWorkbenchBridge(ctrl)
        bridge.set_flashing_active(True)
        reg = ToolRegistry()
        register_can_tools(reg, bridge)
        register_write_tools(reg, bridge)
        def _call_tool(name: str, args: dict) -> dict:
            spec = reg.get(name)
            assert spec is not None
            return spec.handler(args)

        with self.assertRaises(McpToolError):
            _call_tool("discover_can_adapters", {})
        with self.assertRaises(McpToolError):
            _call_tool("control_can_connection", {"action": "connect", "listen_only": True})
        with self.assertRaises(McpToolError):
            _call_tool("control_can_connection", {"action": "disconnect"})
        with self.assertRaises(McpToolError):
            _call_tool("control_recording", {"action": "start"})
        # Read-only recording status remains allowed.
        status_res = _call_tool("control_recording", {"action": "status"})
        self.assertIn("recording", status_res)
        with tempfile.TemporaryDirectory() as td:
            dummy_log = Path(td) / "sample.mlg"
            dummy_log.write_bytes(b"MLVLG")
            with self.assertRaises(McpToolError):
                _call_tool("control_replay", {"action": "open", "path": str(dummy_log)})
        bridge.close()

        # 7) Round-4 hardening: read_rom/write_blocks validate before bus access,
        #    _probe_battery_voltage preserves TypeError and avoids double calls,
        #    nisprog "auto" checks cfg.interface.
        from tools.can_dashboard.flashing.engine import _probe_battery_voltage

        bus_frames: list[bytes] = []
        spy_conn = _LoopbackIsoTpConnection(
            lambda _rid, pdu: (bus_frames.append(pdu), bytes((0x50, pdu[1])))[1],
            rx_ids=(0x7E0,),
            tx_map={0x7E0: 0x7E8},
        )
        with self.assertRaises(ProtocolError):
            UdsFlashProvider(UdsFlashConfig(rom_size=0, read_chunk_size=0)).read_rom(spy_conn)
        with self.assertRaises(ProtocolError):
            NisprogFlashProvider(NisprogConfig(rom_size=0x100, read_chunk_size=0)).read_rom(spy_conn)
        with self.assertRaises(ProtocolError):
            NisprogFlashProvider(
                NisprogConfig(rom_size=0x200, read_use_alfid=True, read_alfid=0x11)
            ).read_rom(spy_conn)
        self.assertEqual(bus_frames, [])

        # kern_client routing validated before 0x10 0x85 / 0x27 / kernel_upload_fn
        uploaded = []
        orphan_client = IsoTpRequestClient(spy_conn, tx_id=0x7E0, rx_id=0x7E8)
        orphan_client.connection = None  # type: ignore[assignment]
        nis_kern = NisprogFlashProvider(
            NisprogConfig(
                mcu="GENERIC",
                rom_size=0x400,
                block_size=0x400,
                kernel_tx_id=0x700,
                kernel_rx_id=0x708,
                kernel_upload_fn=lambda _c: uploaded.append(True),
                hardware_qualified=True,
            )
        )
        with self.assertRaises(ProtocolError):
            nis_kern.write_blocks(orphan_client, b"\xAA" * 0x400, (0,), confirmed=True)
        self.assertEqual(bus_frames, [])
        self.assertEqual(uploaded, [])

        # _probe_battery_voltage calls connection once and preserves provider TypeError message.
        probe_calls: list[str] = []

        class _TypeErrProv:
            def read_battery_voltage(self, _conn):
                probe_calls.append("prov")
                raise TypeError("invalid boolean battery voltage reading: True")

        class _TypeErrConn:
            def read_battery_voltage(self):
                probe_calls.append("conn")
                raise TypeError("bad adapter reading")

        v_out, err_out = _probe_battery_voltage(_TypeErrProv(), object(), None)
        self.assertIsNone(v_out)
        self.assertIn("invalid boolean battery voltage", err_out)
        self.assertEqual(probe_calls, ["prov"])
        probe_calls.clear()
        v_out2, err_out2 = _probe_battery_voltage(object(), _TypeErrConn(), None)
        self.assertIsNone(v_out2)
        self.assertEqual(err_out2, "bad adapter reading")
        self.assertEqual(probe_calls, ["conn"])

        # "auto" transport mode detects K-Line when cfg.interface is iso14230 (even if protocol=="can").
        class _J2534KlineConn(TransportConnection):
            def __init__(self) -> None:
                super().__init__(TransportConfig(provider_id="j2534", interface="iso14230", protocol="can"))

            def open(self) -> None:
                self._open = True

            def close(self) -> None:
                self._open = False

        self.assertEqual(NisprogFlashProvider()._effective_transport_mode(_J2534KlineConn()), "kline")


if __name__ == "__main__":
    unittest.main()
