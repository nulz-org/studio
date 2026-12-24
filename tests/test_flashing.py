"""Unit tests for the ECU flashing subsystem: state machine, simulator, utilities, and UDS."""

from __future__ import annotations

import hashlib
import json
import tempfile
import unittest
from collections import deque
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast

from nulz.flashing import (
    FlashCapabilities,
    FlashEcuIdentity,
    FlashPolicy,
    FlashStateMachine,
    SimulatedFlashProvider,
    compare_rom_images,
    crc16_ccitt_reflected,
    expected_confirmation_token,
    provider_capabilities,
    save_atomic_backup,
    write_atomic_backup,
)
from nulz.flashing.engine import _ids_compatible, _probe_battery_voltage

if TYPE_CHECKING:
    from nulz.flashing.types import FlashProgress
from nulz.model import FrameRecord
from nulz.plugins import (
    UDS_FLASH_PROVIDER_ID,
    FlashResult,
    UdsFlashConfig,
    UdsFlashPlugin,
    UdsFlashProvider,
    create_plugin_host,
    verify_plugin_contract,
)
from nulz.protocols.base import IsoTpRequestClient, ProtocolError
from nulz.rom.checksums import ChecksumDomainStatus, ChecksumReport
from nulz.rom.defs import RomDefinition, RomIdDef
from nulz.transport.base import (
    TransportCapabilities,
    TransportConfig,
    TransportConnection,
)
from nulz.transport.isotp import IsoTpChannel, IsoTpConfig, IsoTpTimeoutError


def _make_rom_image(size: int, *, rom_id: str = "CAL01A", id_offset: int = 0x10) -> bytes:
    buf = bytearray((i * 7 + 3) & 0xFF for i in range(size))
    encoded = rom_id.encode("latin-1")
    buf[id_offset : id_offset + len(encoded)] = encoded
    return bytes(buf)


def _make_rom_def(
    size: int,
    *,
    rom_id: str = "CAL01A",
    ecu_id: str = "",
    id_offset: int = 0x10,
) -> RomDefinition:
    return RomDefinition(
        rom_id=RomIdDef(
            xmlid=rom_id,
            ecu_id=ecu_id,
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

    def send_frame(
        self,
        can_id: int,
        data: bytes,
        *,
        is_extended_id: bool = False,
        is_remote_frame: bool = False,
        timeout_s: float = 0.1,
    ) -> None:
        del is_remote_frame, timeout_s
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
    def test_crc16_ccitt_reflected_and_save_atomic_backup(self) -> None:
        # Standard reflected CRC-16-CCITT check on ASCII "123456789" (poly 0x8408, init 0xFFFF).
        self.assertEqual(crc16_ccitt_reflected(b"123456789"), 0x6F91)
        self.assertEqual(crc16_ccitt_reflected(b""), 0xFFFF)
        # Incremental chaining using init=prev_crc matches single-pass calculation.
        part1 = crc16_ccitt_reflected(b"1234")
        part2 = crc16_ccitt_reflected(b"56789", init=part1)
        self.assertEqual(part2, 0x6F91)

        with tempfile.TemporaryDirectory() as tmp:
            dst = Path(tmp) / "nested" / "backup.bin"
            payload = b"\xde\xad\xbe\xef" * 16
            saved = save_atomic_backup(payload, dst, overwrite=False)
            self.assertEqual(saved, dst)
            self.assertEqual(dst.read_bytes(), payload)

            # overwrite=False refuses to clobber existing backup file.
            with self.assertRaises(FileExistsError):
                save_atomic_backup(b"\x00" * 16, dst, overwrite=False)
            self.assertEqual(dst.read_bytes(), payload)

            # overwrite=True atomically replaces file and verifies SHA-256.
            new_payload = b"\xca\xfe\xba\xbe" * 8
            save_atomic_backup(new_payload, dst, overwrite=True)
            self.assertEqual(dst.read_bytes(), new_payload)

    def test_compare_rom_images_and_write_atomic_backup(self) -> None:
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
        a = b"\x00\x00\xaa\xaa"
        b = b"\x00\x00\xbb\xbb\xcc\xcc"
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

    def test_capability_driven_ecu_part_prefixes_eeprom_reboot_and_cal_region(self) -> None:
        # Strict matching without part_prefixes rejects prefixed forms.
        self.assertTrue(_ids_compatible("CAL01A", "CAL01A"))
        self.assertFalse(_ids_compatible("ECU10-CAL01A", "CAL01A"))
        self.assertFalse(_ids_compatible("", "CAL01A"))
        self.assertFalse(_ids_compatible("1", "SW-UDS-1"))
        self.assertFalse(_ids_compatible("CAL99B", "CAL01A"))

        # With declared ecu_part_prefixes, exact prefix match succeeds while unrelated ones fail.
        prefixes = ("ECU10", "OEM99")
        self.assertTrue(_ids_compatible("ECU10-CAL01A", "CAL01A", part_prefixes=prefixes))
        self.assertTrue(_ids_compatible("CAL01A", "ECU10CAL01A", part_prefixes=prefixes))
        self.assertTrue(_ids_compatible("OEM99-CAL01A", "CAL01A", part_prefixes=prefixes))
        self.assertFalse(_ids_compatible("OTHER-CAL01A", "CAL01A", part_prefixes=prefixes))
        self.assertFalse(_ids_compatible("ECU10-A", "A", part_prefixes=prefixes))

        # provider_capabilities() auto-detects supports_eeprom and supports_reboot if undeclared,
        # and preserves explicit capability-driven metadata (cal_region_range, ecu_part_prefixes).
        class _ImplicitCapProvider:
            provider_id = "test.implicit"
            display_name = "Implicit"
            supported_ecus = ("CAL01A",)

            def read_rom(self, _conn, *, on_progress=None):
                return b""

            def read_eeprom(self, _conn):
                return b"\x00" * 512

            def reboot_ecu(self, _conn):
                return True

        implicit_caps = provider_capabilities(_ImplicitCapProvider())
        self.assertTrue(implicit_caps.supports_eeprom)
        self.assertTrue(implicit_caps.supports_reboot)

        class _ExplicitCapProvider:
            provider_id = "test.explicit"
            display_name = "Explicit"
            supported_ecus = ("CAL01A",)

            def capabilities(self) -> FlashCapabilities:
                return FlashCapabilities(
                    supports_read=True,
                    supports_verify=True,
                    supports_write=True,
                    supports_block_write=True,
                    write_hardware_qualified=True,
                    expected_rom_sizes=(0x1000,),
                    block_size=0x400,
                    supports_eeprom=True,
                    eeprom_size=512,
                    eeprom_description="512-byte serial EEPROM",
                    supports_reboot=True,
                    cal_region_range=(0x0400, 0x0C00),
                    ecu_part_prefixes=("ECU10",),
                    protected_region_label="Bootloader (0x0000..0x03FF)",
                )

            def identify_ecu(self, _conn):
                return FlashEcuIdentity(
                    ecu_id="ECU10-CAL01A",
                    rom_id="ECU10-CAL01A",
                    rom_size=0x1000,
                    battery_voltage=12.6,
                )

            def read_rom(self, connection, *, on_progress=None):
                del connection, on_progress
                return _make_rom_image(0x1000, rom_id="CAL01A")

            def verify_rom(self, connection, image):
                del connection, image
                return FlashResult(ok=True)

            def write_rom(self, connection, image, *, confirmed=False, on_progress=None):
                del connection, image, on_progress
                return FlashResult(ok=confirmed)

        exp_prov = _ExplicitCapProvider()
        caps = provider_capabilities(exp_prov)
        self.assertTrue(caps.supports_eeprom)
        self.assertEqual(caps.eeprom_size, 512)
        self.assertTrue(caps.supports_reboot)
        self.assertEqual(caps.cal_region_range, (0x0400, 0x0C00))
        self.assertEqual(caps.ecu_part_prefixes, ("ECU10",))

        # Preflight honors ecu_part_prefixes when comparing ECU "ECU10-CAL01A" vs ROM "CAL01A".
        fsm = FlashStateMachine()
        img = _make_rom_image(0x1000, rom_id="CAL01A")
        rom_def = _make_rom_def(0x1000, rom_id="CAL01A")
        pf = fsm.preflight_write(
            exp_prov,
            None,
            img,
            rom_definition=rom_def,
            policy=FlashPolicy(read_only=True, dry_run=True),
            checksum_verifier=_valid_checksum_report,
        )
        self.assertTrue(pf.passed, [c.detail for c in pf.blocking_failures])

    def test_fail_closed_preflight_gates_block_unsafe_writes(self) -> None:
        stock = _make_rom_image(0x1000, rom_id="CAL01A")
        rom_def = _make_rom_def(0x1000, rom_id="CAL01A")
        tuned = bytearray(stock)
        tuned[0x410] ^= 0xFF
        tuned_bytes = bytes(tuned)
        tuned_sha = hashlib.sha256(tuned_bytes).hexdigest()
        good_token = expected_confirmation_token("CAL01A", tuned_sha, operation="write")

        sim = SimulatedFlashProvider(
            stock,
            ecu_id="CAL01A",
            rom_id="CAL01A",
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
            assert out_ro.preflight is not None
            codes = {c.code for c in out_ro.preflight.blocking_failures}
            self.assertIn("read_only_mode", codes)
            self.assertIn("hardware_qualification", codes)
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
            assert out_no_def.preflight is not None
            self.assertIn("rom_id_match", {c.code for c in out_no_def.preflight.blocking_failures})

            # 3) Corrupted/blank embedded ROM ID bytes in target image fail closed.
            bad_id_img = bytearray(tuned_bytes)
            bad_id_img[0x10:0x16] = b"\x00" * 6
            out_bad_id = fsm.write_rom(
                sim,
                None,
                bytes(bad_id_img),
                rom_definition=rom_def,
                policy=p_live,
                confirmed=True,
                confirm_token=expected_confirmation_token(
                    "CAL01A", hashlib.sha256(bytes(bad_id_img)).hexdigest()
                ),
                checksum_verifier=_valid_checksum_report,
            )
            self.assertFalse(out_bad_id.ok)
            assert out_bad_id.preflight is not None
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
            assert out_no_cs.preflight is not None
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
            assert out_zero_cs.preflight is not None
            self.assertIn(
                "checksum_valid", {c.code for c in out_zero_cs.preflight.blocking_failures}
            )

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
            assert out_bad_cs.preflight is not None
            self.assertIn(
                "checksum_valid", {c.code for c in out_bad_cs.preflight.blocking_failures}
            )

            # 5) Wrong confirmation token fails closed.
            wrong_tok = "FLASH-WRONG"
            out_bad_tok = fsm.write_rom(
                sim,
                None,
                tuned_bytes,
                rom_definition=rom_def,
                policy=p_live,
                confirmed=True,
                confirm_token=wrong_tok,
                checksum_verifier=_valid_checksum_report,
            )
            self.assertFalse(out_bad_tok.ok)
            assert out_bad_tok.preflight is not None
            self.assertIn(
                "operator_confirmation",
                {c.code for c in out_bad_tok.preflight.blocking_failures},
            )

            # 6) Low battery voltage fails closed; stale caller ecu_identity cannot bypass probe!
            sim.battery_voltage = 11.1
            stale_ident = FlashEcuIdentity(
                ecu_id="CAL01A", rom_id="CAL01A", rom_size=0x1000, battery_voltage=13.0
            )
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
            assert out_low_v.preflight is not None
            self.assertIn(
                "battery_voltage", {c.code for c in out_low_v.preflight.blocking_failures}
            )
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
                    "CAL01A", hashlib.sha256(tuned_bytes[:1024]).hexdigest()
                ),
                checksum_verifier=_valid_checksum_report,
            )
            self.assertFalse(out_size.ok)
            assert out_size.preflight is not None
            self.assertIn(
                "image_size_match", {c.code for c in out_size.preflight.blocking_failures}
            )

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
            assert out_nobkp.preflight is not None
            self.assertIn(
                "backup_dir_ready", {c.code for c in out_nobkp.preflight.blocking_failures}
            )

            # 9) Provider lacking supports_verify/supports_read fails closed when required.
            class _NoVerifyReadProv:
                provider_id = "bare.prov"
                display_name = "Bare"
                supported_ecus = ("CAL01A",)
                capabilities = FlashCapabilities(
                    supports_read=False,
                    supports_verify=False,
                    supports_write=True,
                    write_hardware_qualified=True,
                    expected_rom_sizes=(0x1000,),
                    block_size=0x400,
                )

                def identify_ecu(self, connection):
                    del connection
                    return FlashEcuIdentity(
                        ecu_id="CAL01A", rom_id="CAL01A", rom_size=0x1000, battery_voltage=12.6
                    )

                def read_rom(self, connection, *, on_progress=None):
                    del connection, on_progress
                    raise NotImplementedError

                def write_rom(self, connection, image, *, confirmed=False, on_progress=None):
                    del connection, image, confirmed, on_progress
                    return FlashResult(ok=True)

                def verify_rom(self, connection, image):
                    del connection, image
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
        stock = _make_rom_image(0x1000, rom_id="CAL01A")
        rom_def = _make_rom_def(0x1000, rom_id="CAL01A")
        tuned = bytearray(stock)
        tuned[0x400:0x420] = b"\xaa" * 0x20  # block 1 only
        tuned_bytes = bytes(tuned)
        tuned_sha = hashlib.sha256(tuned_bytes).hexdigest()
        stock_sha = hashlib.sha256(stock).hexdigest()

        sim = SimulatedFlashProvider(
            stock,
            ecu_id="CAL01A",
            rom_id="CAL01A",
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

            # 2) Dry-run plans block 1 without modifying ECU flash or writing disk backups.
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

            # 3) Write-abort during backup aborts cleanly before erase; preflight is blocked.
            busy_check: list[bool] = []

            def _abort_on_backup(prog) -> None:
                if prog.state == "backup" and prog.bytes_done > 0:
                    pf_busy = fsm.preflight_write(sim, None, tuned_bytes, rom_definition=rom_def)
                    busy_check.append(
                        "operation_busy" in {c.code for c in pf_busy.blocking_failures}
                    )
                    fsm.abort()

            live_policy = FlashPolicy(read_only=False, dry_run=False, backup_dir=bdir)
            write_token = expected_confirmation_token("CAL01A", tuned_sha, operation="write")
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

            # 4) Abort requested after point-of-no-return (writing) does NOT raise mid-write.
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

            # 5) Fault during write corrupts ECU (ecu_corrupted_possible=True); recovery restores.
            tuned2 = bytearray(tuned_bytes)
            tuned2[0x800:0x810] = b"\x55" * 0x10
            tuned2_bytes = bytes(tuned2)
            tuned2_token = expected_confirmation_token(
                "CAL01A", hashlib.sha256(tuned2_bytes).hexdigest(), operation="write"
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
            rec_token = expected_confirmation_token("CAL01A", stock_sha, operation="recovery")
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

    def test_uds_flasher_plugin_bsc_wrap_alfid_and_strict_checks(self) -> None:
        report = verify_plugin_contract(UdsFlashPlugin())
        self.assertTrue(report.passed, [i.message for i in report.issues])
        host = create_plugin_host(include_entry_points=False)
        self.assertIsNotNone(host.flash_providers.get(UDS_FLASH_PROVIDER_ID))
        self.assertEqual(
            provider_capabilities(UdsFlashProvider()).supported_transports,
            ("j2534", "sm2", "gs_usb", "python-can"),
        )

        # Size chosen so 4-byte chunks produce 260 0x36 transfers (0xFE->0xFF->0x00->0x01).
        rom_size = 0x820  # 2080 B; block 0 = 1040 B (260 x 4 B chunks)
        block_size = 0x410
        rom = bytearray(_make_rom_image(rom_size, rom_id="SW-UDS-1"))
        rom_def = _make_rom_def(rom_size, rom_id="SW-UDS-1")
        tuned = bytearray(rom)
        tuned[0x040:0x060] = b"\x77" * 0x20
        tuned_bytes = bytes(tuned)
        seed = b"\xaa\xbb\xcc\xdd"

        def key_fn(s: bytes) -> bytes:
            return bytes(b ^ 0x5A for b in s)

        st: dict[str, Any] = {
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
            resp = bytes((0x7F, sid, 0x11))
            if sid == 0x10:
                resp = bytes((0x7F, 0x10, 0x22)) if st["reject_session"] else bytes((0x50, pdu[1]))
            elif sid == 0x22:
                if st["dead_dids"]:
                    resp = bytes((0x7F, 0x22, 0x31))
                else:
                    did = (pdu[1] << 8) | pdu[2]
                    if did == 0xF189:
                        resp = bytes((0x62, 0xF1, 0x89)) + b"SW-UDS-1"
                    elif did == 0xF187:
                        resp = bytes((0x62, 0xF1, 0x87)) + b"PART-01"
                    elif did == 0xF190:
                        resp = bytes((0x62, 0xF1, 0x90)) + b"JN1CV6AR000000001"
            elif sid == 0x27 and pdu[1] == 0x01:
                resp = bytes((0x67, 0x01)) + seed
            elif sid == 0x27 and pdu[1] == 0x02:
                if pdu[2:] == key_fn(seed):
                    st["unlocked"] = True
                    resp = bytes((0x67, 0x02))
                else:
                    resp = bytes((0x7F, 0x27, 0x35))
            elif sid == 0x23:
                alfid = pdu[1]
                alen = alfid & 0x0F
                slen = (alfid >> 4) & 0x0F
                addr = int.from_bytes(pdu[2 : 2 + alen], "big")
                nbytes = int.from_bytes(pdu[2 + alen : 2 + alen + slen], "big")
                resp = bytes((0x63,)) + bytes(rom[addr : addr + nbytes])
            elif sid == 0x31 and pdu[1] == 0x01 and pdu[2:4] == b"\xff\x00":
                addr = int.from_bytes(pdu[4:7], "big")
                length = int.from_bytes(pdu[7:9], "big")
                st["erased"].append((addr, length))
                rom[addr : addr + length] = b"\xff" * length
                resp = bytes((0x71, 0x01, 0xFF, 0x00))
            elif sid == 0x31 and pdu[1] == 0x01 and pdu[2:4] == b"\x02\x02":
                resp = bytes((0x71, 0x01, 0x02, 0x02, int(st["check_mem_status"])))
            elif sid == 0x34 and st["unlocked"]:
                alfid = pdu[2]
                alen = alfid & 0x0F
                addr = int.from_bytes(pdu[3 : 3 + alen], "big")
                st["dl_addr"] = addr
                st["dl_off"] = 0
                st["expected_bsc"] = 1
                # maxNumberOfBlockLength = 6 (4 payload + 2 header) -> 260 packets for 1040 B!
                resp = bytes((0x74, 0x10, 0x06))
            elif sid == 0x36 and st["unlocked"]:
                bsc = pdu[1]
                if bsc != st["expected_bsc"]:
                    resp = bytes((0x7F, 0x36, 0x73))
                else:
                    st["seen_bscs"].append(bsc)
                    st["expected_bsc"] = (bsc + 1) & 0xFF
                    chunk = pdu[2:]
                    pos = int(st["dl_addr"]) + int(st["dl_off"])
                    rom[pos : pos + len(chunk)] = chunk
                    st["dl_off"] = int(st["dl_off"]) + len(chunk)
                    resp = bytes((0x76, bsc))
            elif sid == 0x37 and st["unlocked"]:
                resp = bytes((0x77,))
            elif sid == 0x11:
                st["reset"] = True
                resp = bytes((0x51, pdu[1]))
            return resp

        conn = _LoopbackIsoTpConnection(_uds_ecu, rx_ids=(0x7E0,), tx_map={0x7E0: 0x7E8})
        prov = UdsFlashProvider(
            UdsFlashConfig(
                rom_size=rom_size,
                block_size=block_size,
                read_chunk_size=0x104,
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

            st["dead_dids"] = True
            with self.assertRaises(ProtocolError):
                prov.identify_ecu(conn)
            st["dead_dids"] = False

            st["reject_session"] = True
            with self.assertRaises(ProtocolError):
                prov.read_rom(conn)
            st["reject_session"] = False

            ident = prov.identify_ecu(conn)
            self.assertEqual(ident.rom_id, "SW-UDS-1")
            self.assertEqual(ident.extra.get("vin"), "JN1CV6AR000000001")

            st["check_mem_status"] = 0x01
            bad_cm = prov.write_blocks(conn, tuned_bytes, (0,), confirmed=True)
            self.assertFalse(bad_cm.ok)
            self.assertIn("CheckMemory", bad_cm.detail)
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
            seen = list(st["seen_bscs"])  # type: ignore[arg-type]
            self.assertEqual(len(seen), 260)
            self.assertEqual(seen[253:258], [0xFE, 0xFF, 0x00, 0x01, 0x02])

    def test_uds_guards_gapped_erase_geometry_battery_probe_and_mcp_lockout(self) -> None:
        from nulz.controller import DashboardController
        from nulz.mcp.bridge import HeadlessWorkbenchBridge
        from nulz.mcp.errors import McpToolError
        from nulz.mcp.protocol import ToolRegistry
        from nulz.mcp.tools_can import register_can_tools
        from nulz.mcp.tools_write import register_write_tools

        # 1) Non-uniform erase block geometry mapping in compare_rom_images.
        non_uniform_blocks = (
            (0x0000, 0x1000),
            (0x1000, 0x2000),
            (0x2000, 0x8000),
            (0x8000, 0x10000),
        )
        base_img = bytearray(0x10000)
        mod_img = bytearray(base_img)
        mod_img[0x9000] = 0x42
        cmp_nu = compare_rom_images(base_img, mod_img, erase_blocks=non_uniform_blocks)
        self.assertEqual(cmp_nu.differing_blocks, (3,))
        self.assertEqual(cmp_nu.diff_regions[0].block_index, 3)

        # 2) UdsFlashConfig validation + client rebinding + out-of-range block guard.
        with self.assertRaises(ValueError):
            UdsFlashConfig(tx_id=0x7E0, rx_id=0x7E0)
        with self.assertRaises(ValueError):
            UdsFlashConfig(tx_id=0x800, rx_id=0x7E8, is_extended_id=False)

        dummy_conn = _LoopbackIsoTpConnection(
            lambda _rid, pdu: bytes((0x7F, pdu[0], 0x11)),
            rx_ids=(0x7E0,),
            tx_map={0x7E0: 0x7E8},
            battery_voltage=12.6,
        )
        wrapped = IsoTpRequestClient(dummy_conn, tx_id=0x7E1, rx_id=0x7E9)
        self.assertAlmostEqual(UdsFlashProvider().read_battery_voltage(wrapped) or 0.0, 12.6)
        uds_prov = UdsFlashProvider(
            UdsFlashConfig(
                tx_id=0x7E0, rx_id=0x7E8, rom_size=0x400, block_size=0x200, hardware_qualified=True
            )
        )
        rebound = uds_prov._client(wrapped)
        self.assertEqual((rebound.tx_id, rebound.rx_id), (0x7E0, 0x7E8))
        oob = uds_prov.write_blocks(dummy_conn, b"\x00" * 0x400, (99,), confirmed=True)
        self.assertFalse(oob.ok)
        self.assertIn("out-of-range", oob.detail)

        # EraseMemory non-zero status fails; 0x11 HardReset 0x7F fails; silent reset succeeds.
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

        conn_silent = _LoopbackIsoTpConnection(
            _silent_reset, rx_ids=(0x7E0,), tx_map={0x7E0: 0x7E8}
        )
        uds_ok = UdsFlashProvider(
            UdsFlashConfig(rom_size=0x200, block_size=0x200, hardware_qualified=True)
        )
        self.assertTrue(uds_ok.write_blocks(conn_silent, b"\x11" * 0x200, (0,), confirmed=True).ok)

        # Pre-erase validation (chunk size <= 0, ALFID overflow, empty seed, zero rom_size).
        erased_calls: list[bytes] = []
        conn_track = _LoopbackIsoTpConnection(
            lambda _rid, pdu: (
                bytes((0x50, pdu[1]))
                if pdu[0] == 0x10
                else (erased_calls.append(pdu), bytes((0x71, 0x01, 0xFF, 0x00, 0x00)))[1]
                if pdu[0] == 0x31
                else bytes((0x7F, pdu[0], 0x11))
            ),
            rx_ids=(0x7E0,),
            tx_map={0x7E0: 0x7E8},
        )
        self.assertFalse(
            UdsFlashProvider(
                UdsFlashConfig(
                    rom_size=0x200, block_size=0x100, transfer_chunk_size=0, hardware_qualified=True
                )
            )
            .write_blocks(conn_track, b"\x00" * 0x200, (0,), confirmed=True)
            .ok
        )
        self.assertFalse(
            UdsFlashProvider(
                UdsFlashConfig(
                    rom_size=0x200,
                    block_size=0x100,
                    address_len_format=0x21,
                    hardware_qualified=True,
                )
            )
            .write_blocks(conn_track, b"\x00" * 0x200, (0, 1), confirmed=True)
            .ok
        )
        self.assertEqual(erased_calls, [])

        empty_seed_conn = _LoopbackIsoTpConnection(
            lambda _rid, pdu: bytes((0x50, pdu[1])) if pdu[0] == 0x10 else bytes((0x67, pdu[1])),
            rx_ids=(0x7E0,),
            tx_map={0x7E0: 0x7E8},
        )
        with self.assertRaises(ProtocolError):
            UdsFlashProvider(UdsFlashConfig(rom_size=0x100, seed_key_fn=lambda s: s)).read_rom(
                empty_seed_conn
            )
        with self.assertRaises(ProtocolError):
            UdsFlashProvider(UdsFlashConfig(rom_size=0, read_chunk_size=0)).read_rom(conn_track)

        # 3) _op_lock never leaks on invalid inputs; gapped erase_blocks & bad checksum fail closed.
        stock = _make_rom_image(0x400)
        sim = SimulatedFlashProvider(stock, block_size=0x200)
        fsm = FlashStateMachine()
        self.assertFalse(fsm.write_rom(sim, None, cast("Any", None)).ok)
        self.assertFalse(fsm.recover_ecu(sim, None, cast("Any", None)).ok)
        bad_mode_out = fsm.write_rom(sim, None, stock, mode=cast("Any", "BLOCK"))
        self.assertFalse(bad_mode_out.ok)
        self.assertIn("invalid flash write mode", bad_mode_out.error)
        self.assertTrue(fsm.read_rom(sim, None).ok)

        class _GappedProvider:
            provider_id = "mock.gapped"
            display_name = "Gapped"
            supported_ecus = ("CAL01A",)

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

            def identify_ecu(self, connection):
                del connection
                return FlashEcuIdentity(ecu_id="CAL01A", rom_id="CAL01A", rom_size=0x400)

            def read_rom(self, connection, *, on_progress=None):
                del connection, on_progress
                return stock

            def write_rom(self, connection, image, *, confirmed=False, on_progress=None):
                del connection, image, on_progress
                return FlashResult(ok=confirmed)

            def verify_rom(self, connection, image):
                del connection, image
                return FlashResult(ok=True)

        rom_def = _make_rom_def(0x400)
        pf_gap = fsm.preflight_write(
            _GappedProvider(),
            None,
            stock,
            rom_definition=rom_def,
            policy=FlashPolicy(read_only=False, dry_run=True),
            checksum_verifier=cast("Any", lambda _b: "CHECKSUM FAILED!"),
        )
        self.assertFalse(pf_gap.passed)
        fail_codes = {c.code for c in pf_gap.blocking_failures}
        self.assertIn("block_size_valid", fail_codes)
        self.assertIn("checksum_valid", fail_codes)

        cmp_gap = compare_rom_images(
            b"\x00" * 0x100,
            b"\x00" * 0x108,
            erase_blocks=((0x000, 0x100), (0x200, 0x400)),
        )
        self.assertFalse(cmp_gap.identical)
        self.assertEqual(cmp_gap.differing_blocks, (2,))

        # _probe_battery_voltage unwraps IsoTpRequestClient and rejects boolean voltage.
        low_v_conn = _LoopbackIsoTpConnection(
            lambda _rid, pdu: b"\x7f\x00\x11",
            rx_ids=(0x7E0,),
            tx_map={0x7E0: 0x7E8},
            battery_voltage=9.5,
        )
        wrapped_low_v = IsoTpRequestClient(low_v_conn, tx_id=0x7E0, rx_id=0x7E8)
        v_probe, v_err = _probe_battery_voltage(object(), wrapped_low_v, None)
        self.assertAlmostEqual(v_probe or 0.0, 9.5)
        self.assertEqual(v_err, "")

        low_v_conn._battery_voltage = True  # type: ignore[assignment]
        with self.assertRaises(TypeError):
            UdsFlashProvider().read_battery_voltage(wrapped_low_v)

        probe_calls: list[str] = []

        class _TypeErrProv:
            def read_battery_voltage(self, _conn):
                probe_calls.append("prov")
                raise TypeError("invalid boolean battery voltage reading: True")

        v_out, err_out = _probe_battery_voltage(_TypeErrProv(), object(), None)
        self.assertIsNone(v_out)
        self.assertIn("invalid boolean battery voltage", err_out)
        self.assertEqual(probe_calls, ["prov"])

        # 4) MCP tools block CAN/source/recording/replay mutations while flashing is active.
        ctrl = DashboardController()
        bridge = HeadlessWorkbenchBridge(ctrl)
        bridge.set_flashing_active(True)
        reg = ToolRegistry()
        register_can_tools(reg, bridge)
        register_write_tools(reg, bridge)

        def _call_tool(name: str, args: dict[str, Any]) -> dict[str, Any]:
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
        status_res = _call_tool("control_recording", {"action": "status"})
        self.assertIn("recording", status_res)
        with tempfile.TemporaryDirectory() as td:
            dummy_log = Path(td) / "sample.mlg"
            dummy_log.write_bytes(b"MLVLG")
            with self.assertRaises(McpToolError):
                _call_tool("control_replay", {"action": "open", "path": str(dummy_log)})
        bridge.close()

    def test_write_rom_emits_block_progress_and_live_vbat(self) -> None:
        orig = bytearray(b"\xaa" * 0x10000)
        mod = bytearray(orig)
        mod[0x4000:0x8000] = b"\xbb" * 0x4000
        mod[0x8000:0xC000] = b"\xcc" * 0x4000
        prov = SimulatedFlashProvider(
            orig,
            block_size=0x4000,
            chunk_size=0x1000,
            battery_voltage=12.40,
            write_hardware_qualified=True,
        )
        cast("Any", prov).last_battery_voltage = 12.15
        sm = FlashStateMachine()
        events: list[FlashProgress] = []
        with tempfile.TemporaryDirectory() as td:
            policy = FlashPolicy(
                read_only=False,
                dry_run=False,
                require_checksum=False,
                require_rom_id_match=False,
                verify_after_write=False,
                backup_dir=Path(td),
                min_battery_voltage=11.0,
            )
            token = expected_confirmation_token(
                prov.ecu_id, hashlib.sha256(mod).hexdigest(), operation="write"
            )
            out = sm.write_rom(
                prov,
                None,
                bytes(mod),
                policy=policy,
                confirmed=True,
                confirm_token=token,
                mode="block",
                on_progress=events.append,
            )
        self.assertTrue(out.ok, out.error)
        writing = [e for e in events if e.state == "writing"]
        self.assertTrue(writing)
        self.assertTrue(all(e.block_index is not None and e.block_total == 2 for e in writing))
        self.assertEqual(writing[-1].block_index, 2)
        self.assertTrue(any(e.battery_voltage == 12.15 for e in writing))
        complete = [e for e in events if e.state == "complete"]
        self.assertTrue(complete and complete[-1].battery_voltage == 12.15)

    def test_format_progress_size_and_compare_progress_fields(self) -> None:
        from nulz.flashing.engine import _format_progress_size, _format_size

        self.assertEqual(_format_progress_size(0), "0 B")
        self.assertEqual(_format_progress_size(496), "496 B")
        self.assertEqual(_format_progress_size(4096), "4 KB")
        self.assertEqual(_format_progress_size(61504), "60.1 KB")
        self.assertEqual(_format_progress_size(97792), "95.5 KB")
        self.assertEqual(_format_progress_size(1048576), "1.0 MB")
        self.assertEqual(_format_progress_size(1310720), "1.25 MB")
        self.assertEqual(_format_progress_size(1572864), "1.5 MB")
        # Exact size formatter keeps raw bytes for non-KiB-aligned values (e.g. size-mismatch).
        self.assertEqual(_format_size(61504), "61504 B")

        rom = bytes(range(256)) * 256  # 64 KiB
        prov = SimulatedFlashProvider(
            rom,
            ecu_id="SIM02",
            rom_id="CAL02A",
            block_size=0x1000,
            chunk_size=496,
            battery_voltage=11.44,
        )
        cast("Any", prov).last_battery_voltage = 11.44
        sm = FlashStateMachine()

        cmp_events: list[FlashProgress] = []
        cmp_out = sm.compare_rom(prov, None, rom, on_progress=cmp_events.append)
        self.assertTrue(cmp_out.ok, cmp_out.error)
        verifying = [e for e in cmp_events if e.state == "verifying"]
        self.assertTrue(verifying)
        self.assertTrue(all(e.block_index is not None and e.block_total == 16 for e in verifying))
        self.assertEqual(verifying[-1].block_index, 16)
        self.assertTrue(any(e.battery_voltage == 11.44 for e in verifying))
        self.assertTrue(any("KB / 64 KB" in e.message for e in verifying))
        self.assertFalse(any("61504 B" in e.message for e in verifying))
        cmp_complete = [e for e in cmp_events if e.state == "complete"]
        self.assertTrue(
            cmp_complete
            and cmp_complete[-1].block_index == 16
            and cmp_complete[-1].block_total == 16
            and cmp_complete[-1].battery_voltage == 11.44
        )

    def test_read_rom_probes_j2534_live_vbat_with_rate_limiting(self) -> None:
        from types import SimpleNamespace

        rom = bytes(range(256)) * 64  # 16 KiB
        prov = SimulatedFlashProvider(
            rom,
            ecu_id="SIMJ2",
            rom_id="CALJ2A",
            block_size=0x1000,
            chunk_size=0x0400,  # 16 chunks -> many rapid progress callbacks
            battery_voltage=12.0,
        )

        class _FakeJ2534Conn:
            def __init__(self, voltage: float | Exception) -> None:
                self.config = SimpleNamespace(provider_id="j2534")
                self._voltage = voltage
                self.calls = 0

            def read_battery_voltage(self) -> float:
                self.calls += 1
                if isinstance(self._voltage, Exception):
                    raise self._voltage
                return self._voltage

        conn = _FakeJ2534Conn(12.35)
        sm = FlashStateMachine()
        events: list[FlashProgress] = []
        out = sm.read_rom(prov, conn, on_progress=events.append)
        self.assertTrue(out.ok, out.error)
        self.assertEqual(out.rom_bytes, rom)
        reading = [e for e in events if e.state == "reading"]
        self.assertTrue(reading)
        self.assertEqual(reading[0].battery_voltage, 12.35)
        complete = [e for e in events if e.state == "complete"]
        self.assertTrue(complete and complete[-1].battery_voltage == 12.35)
        # First reading progress callback + final completion probe (throttled across rapid chunks).
        self.assertGreaterEqual(conn.calls, 2)
        self.assertLess(conn.calls, len(reading))

        # A transient READ_VBATT failure must never abort ROM read.
        failing_conn = _FakeJ2534Conn(RuntimeError("READ_VBATT unsupported"))
        out_err = sm.read_rom(prov, failing_conn)
        self.assertTrue(out_err.ok, out_err.error)
        self.assertEqual(out_err.rom_bytes, rom)

    def test_read_verify_compare_use_nonintrusive_provider_identity_without_extra_probe(
        self,
    ) -> None:
        rom = bytes(range(256)) * 32  # 8 KiB
        identify_calls: list[str] = []
        active_at_verify_entry: list[bool] = []
        sm = FlashStateMachine()

        class _SpySim(SimulatedFlashProvider):
            def identify_ecu(self, connection: object = None) -> FlashEcuIdentity:
                identify_calls.append("identify")
                return super().identify_ecu(connection)

            def verify_rom(
                self,
                connection: object,
                image: bytes,
                *,
                on_progress: object = None,
            ) -> FlashResult:
                active_at_verify_entry.append(sm.is_active)
                return super().verify_rom(connection, image, on_progress=cast("Any", on_progress))

        prov = _SpySim(
            rom,
            ecu_id="SIMID1",
            rom_id="CAL99Z",
            block_size=0x1000,
            chunk_size=0x0800,
            battery_voltage=12.4,
        )
        for op_name, fn in (
            ("read", lambda cb: sm.read_rom(prov, None, on_progress=cb)),
            ("verify", lambda cb: sm.verify_rom(prov, None, rom, on_progress=cb)),
            ("compare", lambda cb: sm.compare_rom(prov, None, rom, on_progress=cb)),
        ):
            evts: list[FlashProgress] = []
            out = fn(evts.append)
            self.assertTrue(out.ok, f"{op_name}: {out.error}")
            self.assertIsNotNone(out.ecu_identity)
            assert out.ecu_identity is not None
            self.assertEqual(out.ecu_identity.rom_id, "CAL99Z")
            self.assertTrue(any(e.ecu_identity is not None for e in evts))
        # No intrusive identify_ecu() on read/verify/compare; verify enters active state first.
        self.assertEqual(identify_calls, [])
        self.assertEqual(active_at_verify_entry, [True])

        # Error after provider captured identity preserves it; pre-existing prior_id does not leak.
        class _FailMidRead(_SpySim):
            def read_rom(self, connection: object, *, on_progress: object = None) -> bytes:
                del connection, on_progress
                self.last_ecu_identity = self._build_identity()
                raise RuntimeError("mid-read bus drop")

        mid_fail = _FailMidRead(rom, rom_id="MID99", block_size=0x1000, chunk_size=0x0800)
        mid_out = sm.read_rom(mid_fail, None)
        self.assertFalse(mid_out.ok)
        self.assertIsNotNone(mid_out.ecu_identity)
        assert mid_out.ecu_identity is not None
        self.assertEqual(mid_out.ecu_identity.rom_id, "MID99")

        class _StaleNoUpdate(_SpySim):
            fail_read = True

            def read_rom(self, connection: object, *, on_progress: object = None) -> bytes:
                del connection
                if callable(on_progress):
                    on_progress(len(rom) // 2, len(rom))
                if self.fail_read:
                    raise RuntimeError("KOEO blocked")
                return rom

            def verify_rom(
                self, connection: object, image: bytes, *, on_progress: object = None
            ) -> FlashResult:
                del connection, image
                if callable(on_progress):
                    on_progress(len(rom) // 2, len(rom))
                return FlashResult(ok=False, detail="mismatch without identify")

        stale_prov = _StaleNoUpdate(rom, rom_id="OLD01", block_size=0x1000, chunk_size=0x0800)
        stale_prov.identify_ecu()
        stale_evts: list[FlashProgress] = []
        stale_out = sm.read_rom(stale_prov, None, on_progress=stale_evts.append)
        self.assertFalse(stale_out.ok)
        self.assertIsNone(stale_out.ecu_identity)
        self.assertTrue(all(e.ecu_identity is None for e in stale_evts))
        ver_evts: list[FlashProgress] = []
        ver_out = sm.verify_rom(stale_prov, None, rom, on_progress=ver_evts.append)
        self.assertFalse(ver_out.ok)
        self.assertIsNone(ver_out.ecu_identity)
        self.assertTrue(all(e.ecu_identity is None for e in ver_evts))
        stale_prov.fail_read = False
        ok_read = sm.read_rom(stale_prov, None)
        self.assertTrue(ok_read.ok)
        self.assertIsNone(ok_read.ecu_identity)
        ok_cmp = sm.compare_rom(stale_prov, None, rom)
        self.assertTrue(ok_cmp.ok)
        self.assertIsNone(ok_cmp.ecu_identity)


if __name__ == "__main__":
    unittest.main()
