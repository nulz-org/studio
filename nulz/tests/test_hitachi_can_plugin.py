"""Integration tests for ``HitachiCanFlashPlugin`` inside workbench ``FlashStateMachine``."""

from __future__ import annotations

import hashlib
from pathlib import Path
import pytest

from tools.can_dashboard.flashing.engine import FlashStateMachine
from tools.can_dashboard.flashing.types import (
    FlashPolicy,
    expected_confirmation_token,
)
from tools.can_dashboard.plugins.builtins import create_plugin_host
from tools.can_dashboard.plugins.flashers import (
    HITACHI_CAN_PLUGIN_ID,
    HITACHI_CAN_PROVIDER_ID,
    HitachiCanFlashProvider,
    HitachiCanPluginConfig,
)
from tools.can_dashboard.model import FrameRecord
from tools.can_dashboard.rom.defs import RomDefinition, RomIdDef
from tools.can_dashboard.transport.base import TransportConfig, TransportConnection
from tools.hitachi_flasher import (
    CanFrame as FlasherCanFrame,
    FaultScript,
    HitachiEcuSimulator,
    HitachiFlasherConfig,
    build_synthetic_rom,
    recalc_dual_sum16,
)


class _SimulatorDashboardConnection(TransportConnection):
    """Wraps ``HitachiEcuSimulator`` as a workbench ``TransportConnection`` to test full ISO-TP adapter path."""

    def __init__(self, sim: HitachiEcuSimulator) -> None:
        super().__init__(TransportConfig(provider_id="sim", channel="sim0", listen_only=False))
        self.sim = sim

    def open(self) -> None:
        self._is_open = True

    def close(self) -> None:
        self._is_open = False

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
        self.sim.send(
            FlasherCanFrame(
                arbitration_id=int(can_id),
                data=bytes(data),
                is_extended_id=bool(is_extended_id),
            )
        )

    def recv_frame(self, timeout_s: float = 0.05) -> FrameRecord | None:
        frame = self.sim.recv(timeout_s)
        if frame is None:
            return None
        return FrameRecord(
            timestamp=frame.timestamp_s,
            arbitration_id=frame.arbitration_id,
            data=frame.data,
            is_extended_id=frame.is_extended_id,
        )


def _fast_provider(*, mcu: str = "auto", qualified: bool = True) -> HitachiCanFlashProvider:
    t = [0.0]

    def _clk() -> float:
        t[0] += 0.001
        return t[0]

    cfg = HitachiCanPluginConfig(
        mcu=mcu,
        hardware_qualified=qualified,
        flasher=HitachiFlasherConfig(
            erase_poll_interval_s=0.0,
            verify_poll_interval_s=0.0,
            post_reset_delay_s=0.0,
        ),
    )
    return HitachiCanFlashProvider(config=cfg, clock=_clk, sleep=lambda _s: None)


def test_builtin_plugin_host_registers_hitachi_can_flasher() -> None:
    host = create_plugin_host(include_vq_defaults=True, include_flashers=True)
    assert HITACHI_CAN_PLUGIN_ID in host.loaded_plugin_ids()
    provider = host.flash_providers.get(HITACHI_CAN_PROVIDER_ID)
    assert isinstance(provider, HitachiCanFlashProvider)
    caps = provider.capabilities()
    assert caps.supports_read is True
    assert caps.supports_write is True
    assert caps.supports_block_write is True
    assert caps.supports_recovery is True
    # Bench-qualified on 23710-1ME3B (SH7059); self-verifying write via low-ROM 31 82.
    assert caps.write_hardware_qualified is True
    assert caps.read_only_default is False
    assert caps.self_verifying_write is True


def test_flash_state_machine_read_verify_compare_and_cal_block_write(tmp_path: Path) -> None:
    stock = build_synthetic_rom(rom_size=0x100000, key32=0xCA908466, part_tag=b"1JK08A00000")
    sim = HitachiEcuSimulator(stock, part_number=b"1JK08A00000")
    conn = _SimulatorDashboardConnection(sim)
    conn.open()

    provider = _fast_provider(mcu="SH7058", qualified=True)
    policy = FlashPolicy(
        read_only=False,
        dry_run=False,
        require_checksum=False,  # synthetic ROM has no vq-rom-defs runtime32 layout; dual-SUM16 still enforced by hitachi_flasher
        require_rom_id_match=False,
        require_size_match=True,
        require_readback_backup=True,
        verify_after_write=True,
        backup_dir=tmp_path / "backups",
    )
    fsm = FlashStateMachine()

    # 1. Read + Verify
    read_out = fsm.read_rom(provider, conn)
    assert read_out.ok is True
    assert read_out.rom_bytes == stock

    ver_out = fsm.verify_rom(provider, conn, stock)
    assert ver_out.ok is True

    # 2. Calibration-only block write (EB8 only -> uses fast 34 81!)
    cal_tune = bytearray(stock)
    cal_tune[0x8500:0x8540] = b"\x33\xCC" * 32
    recalc_dual_sum16(cal_tune)
    cal_bytes = bytes(cal_tune)

    cmp_out = fsm.compare_rom(provider, conn, cal_bytes)
    assert cmp_out.ok is True
    assert cmp_out.compare_report is not None
    assert cmp_out.compare_report.differing_blocks == (8,)

    ident = provider.identify_ecu(conn)
    token = expected_confirmation_token(ident.display_id, hashlib.sha256(cal_bytes).hexdigest(), operation="write")
    write_out = fsm.write_rom(
        provider,
        conn,
        cal_bytes,
        policy=policy,
        confirmed=True,
        confirm_token=token,
        mode="block",
    )
    assert write_out.ok is True, write_out.error or write_out.detail
    assert write_out.backup_path is not None
    assert write_out.backup_path.read_bytes() == stock
    assert bytes(sim.flash) == cal_bytes

    # 3. Direct provider safety: refuses low-ROM block 0..7 and unconfirmed writes
    assert provider.write_rom(conn, cal_bytes, confirmed=False).ok is False
    bad_blk = provider.write_blocks(conn, cal_bytes, [0, 8], confirmed=True)
    assert bad_blk.ok is False
    assert "low-ROM" in bad_blk.detail


def test_flash_state_machine_recovers_ecu_stuck_in_low_rom_bootloader(tmp_path: Path) -> None:
    stock = build_synthetic_rom(rom_size=0x100000, key32=0xCA908466, part_tag=b"1JK08A00000")
    sim = HitachiEcuSimulator(stock, part_number=b"1JK08A00000")
    # Simulate an ECU bricked mid-write (erased [0x8200..end], stuck in low-ROM bootloader!)
    sim.flash[0x8200:] = b"\xFF" * (len(sim.flash) - 0x8200)
    sim.power_on_reset()
    assert sim.in_bootloader is True

    conn = _SimulatorDashboardConnection(sim)
    conn.open()
    provider = _fast_provider(mcu="SH7058", qualified=True)
    ident = provider.identify_ecu(conn)
    assert ident.in_bootloader is True
    assert ident.rom_id == ""
    assert ident.ecu_id == ""

    rom_def = RomDefinition(
        rom_id=RomIdDef(
            xmlid="JK08A",
            internal_id_address=0x8300,
            internal_id_string="1JK08A00000",
            ecu_id="23710-JK08A",
            file_size=0x100000,
        ),
        checksum_layout=None,
        tables=(),
    )
    policy = FlashPolicy(
        read_only=False,
        dry_run=False,
        require_checksum=False,
        require_rom_id_match=True,  # must pass recovery even when ECU in low-ROM reports empty rom_id!
        require_size_match=True,
        require_readback_backup=False,
        verify_after_write=True,
        backup_dir=tmp_path / "backups",
    )
    fsm = FlashStateMachine()
    token = expected_confirmation_token(ident.display_id, hashlib.sha256(stock).hexdigest(), operation="recovery")
    rec_out = fsm.recover_ecu(
        provider,
        conn,
        stock,
        rom_definition=rom_def,
        policy=policy,
        confirmed=True,
        confirm_token=token,
    )
    assert rec_out.ok is True, rec_out.error or rec_out.detail
    assert sim.in_bootloader is False
    assert bytes(sim.flash) == stock


def test_default_auto_provider_supports_sh7059_1536k_preflight_and_cal_block_write(tmp_path: Path) -> None:
    """Regression: default builtin provider (mcu='auto') must handle 1.5 MiB SH7059 in FlashStateMachine."""
    stock = build_synthetic_rom(rom_size=0x180000, key32=0x04C9BD9F, part_tag=b"11ME3B00000")
    sim = HitachiEcuSimulator(stock, part_number=b"11ME3B00000")
    conn = _SimulatorDashboardConnection(sim)
    conn.open()

    provider = _fast_provider(mcu="auto", qualified=True)
    cal_tune = bytearray(stock)
    cal_tune[0x8500:0x8540] = b"\x5A\xA5" * 32
    recalc_dual_sum16(cal_tune)
    cal_bytes = bytes(cal_tune)

    policy = FlashPolicy(
        read_only=False,
        dry_run=False,
        require_checksum=False,
        require_rom_id_match=False,
        require_size_match=True,
        require_readback_backup=True,
        verify_after_write=True,
        backup_dir=tmp_path / "backups_7059",
    )
    fsm = FlashStateMachine()
    ident = provider.identify_ecu(conn)
    assert ident.mcu == "SH7059"
    assert ident.rom_size == 0x180000
    token = expected_confirmation_token(ident.display_id, hashlib.sha256(cal_bytes).hexdigest(), operation="write")

    out = fsm.write_rom(
        provider,
        conn,
        cal_bytes,
        policy=policy,
        confirmed=True,
        confirm_token=token,
        mode="block",
    )
    assert out.ok is True, out.error or out.detail
    assert "cal_only" in out.detail
    assert bytes(sim.flash) == cal_bytes

    # Reference cache is cleared after write and never leaks across connections.
    assert provider._matching_reference(conn, len(cal_bytes)) is not None  # set by post-write verify_rom
    other_conn = _SimulatorDashboardConnection(sim)
    assert provider._matching_reference(other_conn, len(cal_bytes)) is None


def test_real_jk08a_rom_with_definition_and_checksums_e2e(tmp_path: Path) -> None:
    """Full FlashDialog-equivalent path: real JK08A ROM, vq-rom-defs.json, require_checksum=True, require_rom_id_match=True."""
    repo_root = Path(__file__).resolve().parents[3]
    jk08a_path = repo_root / "rom-images" / "23710-JK08A" / "1JK08A-20260726-stock.bin"
    defs_path = repo_root / "defs" / "vq-rom-defs.json"
    if not jk08a_path.is_file() or not defs_path.is_file():
        pytest.skip("JK08A stock ROM or vq-rom-defs.json not present")

    from tools.can_dashboard.rom.checksums import recalculate_rom_definition_checksums
    from tools.can_dashboard.rom.defs import load_definition_pack

    stock = jk08a_path.read_bytes()
    pack = load_definition_pack(defs_path)
    rom_def = pack.match_image(stock)
    assert rom_def is not None, "expected vq-rom-defs.json to match stock JK08A"

    # Mutate one calibration byte inside EB8 [0x8200..0x1FFFF] and recalculate all ROM checksums (runtime32 + SUM16).
    tune = bytearray(stock)
    tune[0x8500] ^= 0x01
    tuned_bytes = recalculate_rom_definition_checksums(bytes(tune), rom_def)
    tuned_ba = bytearray(tuned_bytes)
    recalc_dual_sum16(tuned_ba)
    # Re-apply runtime32 checksums in case SUM16 word at 0x8200 falls inside a runtime32 domain.
    tuned_bytes = recalculate_rom_definition_checksums(bytes(tuned_ba), rom_def)

    sim = HitachiEcuSimulator(stock, part_number=b"1JK08A00000")
    conn = _SimulatorDashboardConnection(sim)
    conn.open()
    provider = _fast_provider(mcu="auto", qualified=True)
    ident = provider.identify_ecu(conn)
    assert ident.rom_id == "JK08A"
    assert ident.mcu == "SH7058"

    policy = FlashPolicy(
        read_only=False,
        dry_run=False,
        require_checksum=True,
        require_rom_id_match=True,
        require_size_match=True,
        require_readback_backup=True,
        verify_after_write=True,
        backup_dir=tmp_path / "backups_jk08a",
    )
    progress_events: list[tuple[str, int, int]] = []
    fsm = FlashStateMachine()
    token = expected_confirmation_token(ident.display_id, hashlib.sha256(tuned_bytes).hexdigest(), operation="write")
    out = fsm.write_rom(
        provider,
        conn,
        tuned_bytes,
        rom_definition=rom_def,
        policy=policy,
        confirmed=True,
        confirm_token=token,
        mode="block",
        on_progress=lambda p: progress_events.append((p.state, p.bytes_done, p.bytes_total)),
    )
    assert out.ok is True, out.error or out.detail
    assert bytes(sim.flash) == tuned_bytes
    # Ensure erase polls never emit a synthetic "writing (0/1 bytes)" progress event.
    assert not any(state == "writing" and total <= 1 for state, _done, total in progress_events)


def test_write_blocks_rejects_out_of_range_and_empty_images_before_can_io() -> None:
    stock = build_synthetic_rom(rom_size=0x100000)

    class _NoTouchTransport:
        def request(self, pdu: bytes, *, timeout_s: float = 2.0) -> bytes:
            del timeout_s
            raise AssertionError(f"CAN bus must not be touched, got {pdu.hex()}")

        def flush(self) -> None:
            pass

    auto_provider = _fast_provider(mcu="auto", qualified=True)
    # Negative and past-end block indices must be rejected (never fall through to full write_rom).
    res_neg = auto_provider.write_blocks(_NoTouchTransport(), stock, [-1], confirmed=True)
    assert res_neg.ok is False
    assert "out-of-range" in res_neg.detail

    res_high = auto_provider.write_blocks(_NoTouchTransport(), stock, [256], confirmed=True)
    assert res_high.ok is False
    assert "out-of-range" in res_high.detail

    # Explicit SH7058 mode has 16 hardware erase blocks (0..15).
    sh7058_provider = _fast_provider(mcu="SH7058", qualified=True)
    res_explicit = sh7058_provider.write_blocks(_NoTouchTransport(), stock, [16], confirmed=True)
    assert res_explicit.ok is False
    assert "out-of-range" in res_explicit.detail

    # Empty image is rejected immediately in write_blocks() and verify_rom().
    res_empty_w = auto_provider.write_blocks(_NoTouchTransport(), b"", [8], confirmed=True)
    assert res_empty_w.ok is False
    assert "empty" in res_empty_w.detail

    res_empty_v = auto_provider.verify_rom(_NoTouchTransport(), b"")
    assert res_empty_v.ok is False
    assert "empty" in res_empty_v.detail


def test_dashboard_plugin_propagates_ecu_battery_voltage_into_preflight() -> None:
    """identify_ecu() must surface CAN 22 11 03 VBAT so FlashStateMachine enforces min_battery_voltage on PCAN."""
    stock = build_synthetic_rom(rom_size=0x100000)
    sim_low = HitachiEcuSimulator(stock, battery_voltage_v=11.20)
    conn = _SimulatorDashboardConnection(sim_low)
    conn.open()
    provider = _fast_provider(mcu="auto", qualified=True)

    ident = provider.identify_ecu(conn)
    assert ident.battery_voltage == pytest.approx(11.20, abs=0.08)

    fsm = FlashStateMachine()
    policy = FlashPolicy(
        read_only=False,
        dry_run=True,
        require_checksum=False,
        require_rom_id_match=False,
        min_battery_voltage=11.8,
    )
    out = fsm.write_rom(provider, conn, stock, policy=policy, confirmed=True)
    assert out.ok is False
    assert out.preflight is not None
    assert any(c.code == "battery_voltage" and not c.passed for c in out.preflight.checks)


def test_preflight_ignores_immutable_low_rom_checksum_mismatch_but_blocks_writable() -> None:
    """Post-reflash 0x8080..0x80FF flag change alters vector_sum16 (<0x8200) but must not block valid writable checksums."""
    from tools.can_dashboard.rom.checksums import ChecksumDomainStatus, ChecksumReport

    stock = build_synthetic_rom(rom_size=0x180000, key32=0x04C9BD9F, part_tag=b"11ME3B00000")
    sim = HitachiEcuSimulator(stock, part_number=b"11ME3B00000", battery_voltage_v=12.4)
    conn = _SimulatorDashboardConnection(sim)
    conn.open()
    provider = _fast_provider(mcu="auto", qualified=True)
    assert provider.capabilities().protected_prefix_bytes == 0x8200

    fsm = FlashStateMachine()
    policy = FlashPolicy(
        read_only=False,
        dry_run=True,
        require_checksum=True,
        require_rom_id_match=False,
        min_battery_voltage=11.8,
    )

    # 1) Mismatch only in immutable low-ROM (<0x8200, e.g. vector_sum16 at 0x6EFE) -> PASS.
    def _low_rom_only_mismatch(_img: bytes) -> ChecksumReport:
        return ChecksumReport(
            layout_key="sh7059_1me3b",
            domains=(
                ChecksumDomainStatus("vector_sum16", "sum16", 0x6EFE, 0x27F4, 0x6C74),
                ChecksumDomainStatus("sum16_a", "sum16", 0x8200, 0x1234, 0x1234),
                ChecksumDomainStatus("runtime_a", "runtime32", 0x96F4, 0xAAAAAAAA, 0xAAAAAAAA),
            ),
        )

    rep_ok = fsm.preflight_write(
        provider,
        conn,
        stock,
        policy=policy,
        checksum_verifier=_low_rom_only_mismatch,
    )
    cs_ok = next(c for c in rep_ok.checks if c.code == "checksum_valid")
    assert cs_ok.passed is True
    assert "ignored immutable low-ROM < 0x8200" in cs_ok.detail
    assert "vector_sum16" in cs_ok.detail

    # 2) Mismatch in writable domain (>=0x8200, e.g. sum16_a at 0x8200) -> strictly BLOCK.
    def _writable_mismatch(_img: bytes) -> ChecksumReport:
        return ChecksumReport(
            layout_key="sh7059_1me3b",
            domains=(
                ChecksumDomainStatus("vector_sum16", "sum16", 0x6EFE, 0x27F4, 0x6C74),
                ChecksumDomainStatus("sum16_a", "sum16", 0x8200, 0x1234, 0x9999),
            ),
        )

    rep_bad = fsm.preflight_write(
        provider,
        conn,
        stock,
        policy=policy,
        checksum_verifier=_writable_mismatch,
    )
    cs_bad = next(c for c in rep_bad.checks if c.code == "checksum_valid")
    assert cs_bad.passed is False
    assert "sum16_a" in cs_bad.detail
    assert "vector_sum16" not in cs_bad.detail

    # 3) Real 1ME3B stock ROM + vq-rom-defs.json with 0x8080..0x80FF zeroed (post-reflash state).
    repo_root = Path(__file__).resolve().parents[3]
    rom_1me3b = repo_root / "rom-images" / "23710-1ME3B" / "11ME3B-20260825-stock.bin"
    defs_path = repo_root / "defs" / "vq-rom-defs.json"
    if rom_1me3b.is_file() and defs_path.is_file():
        from tools.can_dashboard.rom.defs import load_definition_pack

        raw = bytearray(rom_1me3b.read_bytes())
        raw[0x8080:0x8100] = b"\x00" * 0x80
        post_reflash = bytes(raw)
        pack = load_definition_pack(defs_path)
        rom_def = pack.match_image(post_reflash)
        assert rom_def is not None
        rep_real = fsm.preflight_write(
            provider,
            conn,
            post_reflash,
            rom_definition=rom_def,
            policy=policy,
        )
        cs_real = next(c for c in rep_real.checks if c.code == "checksum_valid")
        assert cs_real.passed is True, cs_real.detail
        assert "vector_sum16" in cs_real.detail

        # Corrupting a writable byte breaks runtime/sum16 >= 0x8200 and blocks preflight.
        bad_raw = bytearray(post_reflash)
        bad_raw[0x9000] ^= 0xFF
        rep_real_bad = fsm.preflight_write(
            provider,
            conn,
            bytes(bad_raw),
            rom_definition=rom_def,
            policy=policy,
        )
        cs_real_bad = next(c for c in rep_real_bad.checks if c.code == "checksum_valid")
        assert cs_real_bad.passed is False


def test_supplied_reference_image_enables_fast_cal_only_write_without_readback() -> None:
    """When reference_image is provided and require_readback_backup=False, block mode diffs in memory and writes 34 81 directly."""
    stock = build_synthetic_rom(rom_size=0x180000, key32=0x04C9BD9F, part_tag=b"11ME3B00000")
    cal_tune = bytearray(stock)
    cal_tune[0x8500:0x8540] = b"\x77\x88" * 32
    recalc_dual_sum16(cal_tune)
    cal_bytes = bytes(cal_tune)

    sim = HitachiEcuSimulator(stock, part_number=b"11ME3B00000", battery_voltage_v=12.4)
    conn = _SimulatorDashboardConnection(sim)
    conn.open()
    provider = _fast_provider(mcu="auto", qualified=True)

    read_calls = {"n": 0}
    orig_read = provider.read_rom

    def _counting_read(*args, **kwargs):
        read_calls["n"] += 1
        return orig_read(*args, **kwargs)

    provider.read_rom = _counting_read  # type: ignore[method-assign]

    ident = provider.identify_ecu(conn)
    token = expected_confirmation_token(
        ident.display_id, hashlib.sha256(cal_bytes).hexdigest(), operation="write"
    )
    policy = FlashPolicy(
        read_only=False,
        dry_run=False,
        require_checksum=False,
        require_rom_id_match=False,
        require_size_match=True,
        require_readback_backup=False,
        verify_after_write=False,
    )
    fsm = FlashStateMachine()
    out = fsm.write_rom(
        provider,
        conn,
        cal_bytes,
        policy=policy,
        confirmed=True,
        confirm_token=token,
        mode="block",
        reference_image=stock,
    )
    assert out.ok is True, out.error or out.detail
    assert "cal_only" in out.detail
    assert read_calls["n"] == 0, "should not run full ECU readback when reference_image is supplied"
    assert bytes(sim.flash) == cal_bytes


def test_verify_rom_ignores_immutable_low_rom_and_detects_writable_mismatch() -> None:
    """verify_rom() must pass when only immutable low-ROM (<0x8200) differs and fail on >=0x8200 mismatch."""
    stock = build_synthetic_rom(rom_size=0x180000, key32=0x04C9BD9F, part_tag=b"11ME3B00000")
    sim = HitachiEcuSimulator(stock, part_number=b"11ME3B00000")
    conn = _SimulatorDashboardConnection(sim)
    conn.open()
    provider = _fast_provider(mcu="auto", qualified=True)

    # 1) Difference solely in low-ROM (<0x8200, e.g. post-reflash 0x8080 flag) -> PASS.
    low_diff = bytearray(stock)
    low_diff[0x8080:0x8100] = b"\x00" * 0x80
    res_ok = provider.verify_rom(conn, bytes(low_diff))
    assert res_ok.ok is True, res_ok.detail
    assert "0x8200" in res_ok.detail

    # 2) Difference in writable area (>=0x8200) -> FAIL.
    writable_diff = bytearray(stock)
    writable_diff[0x8500] ^= 0xFF
    res_bad = provider.verify_rom(conn, bytes(writable_diff))
    assert res_bad.ok is False
    assert "mismatch" in res_bad.detail.lower()


def test_provider_dual_sum16_fallback_and_single_identify_write_without_token() -> None:
    """Hitachi provider validates/recalculates dual-SUM16 without RomDefinition and supports tokenless confirmed write."""
    stock = build_synthetic_rom(rom_size=0x180000, key32=0x04C9BD9F, part_tag=b"11ME3B00000")
    cal_bad = bytearray(stock)
    cal_bad[0x8500] ^= 0x55
    sim = HitachiEcuSimulator(stock, part_number=b"11ME3B00000", battery_voltage_v=12.4)
    conn = _SimulatorDashboardConnection(sim)
    conn.open()
    provider = _fast_provider(mcu="auto", qualified=True)

    id_calls = {"n": 0}
    orig_id = provider.identify_ecu

    def _counting_id(c):
        id_calls["n"] += 1
        return orig_id(c)

    provider.identify_ecu = _counting_id  # type: ignore[method-assign]

    policy = FlashPolicy(
        read_only=False,
        dry_run=False,
        require_checksum=True,
        require_rom_id_match=False,
        require_size_match=True,
        require_readback_backup=False,
        verify_after_write=False,
        require_confirmation_token=False,
    )
    fsm = FlashStateMachine()

    # 1) Unconfirmed write is still blocked even when require_confirmation_token=False.
    unconf = fsm.write_rom(provider, conn, stock, policy=policy, confirmed=False)
    assert unconf.ok is False

    # 2) Broken dual-SUM16 without RomDefinition is blocked by provider fallback verifier.
    bad_out = fsm.write_rom(
        provider, conn, bytes(cal_bad), policy=policy, confirmed=True, mode="block", reference_image=stock
    )
    assert bad_out.ok is False
    assert bad_out.preflight is not None
    assert any(c.code == "checksum_valid" and not c.passed for c in bad_out.preflight.checks)

    # 3) Recalculate via provider helper -> passes preflight & writes with exactly ONE identify_ecu call!
    cal_fixed = provider.recalculate_image_checksums(bytes(cal_bad))
    id_calls["n"] = 0
    read_states: list[str] = []
    ok_read = fsm.read_rom(provider, conn, on_progress=lambda p: read_states.append(p.state))
    assert ok_read.ok is True
    assert "reading" in read_states
    assert "backup" not in read_states

    id_calls["n"] = 0
    ok_out = fsm.write_rom(
        provider, conn, cal_fixed, policy=policy, confirmed=True, mode="block", reference_image=stock
    )
    assert ok_out.ok is True, ok_out.error or ok_out.detail
    assert id_calls["n"] == 1
    assert bytes(sim.flash) == cal_fixed


def test_dashboard_hitachi_provider_borrows_gs_usb_hw_isotp_and_disarms() -> None:
    import struct
    from dataclasses import dataclass

    from tools.hitachi_flasher.candlelight_isotp import (
        GS_ISOTP_CFG_ENABLE,
        GS_ISOTP_FEAT_EXTENDED,
        GS_ISOTP_FEAT_HW_FILTER,
        GS_ISOTP_FEAT_NRC78,
        GS_ISOTP_FEAT_STMIN_US,
        GS_ISOTP_MAGIC,
        GS_ISOTP_OK,
        GS_ISOTP_PKT_MAGIC,
        GS_ISOTP_PROTOCOL_VER,
        GS_USB_BREQ_ISOTP_CONFIG,
        GS_USB_BREQ_ISOTP_INFO,
        GS_USB_BREQ_ISOTP_RESET,
        GS_USB_BREQ_MODE,
    )
    from tools.hitachi_flasher.isotp import IsoTpTransport

    class _LocalFakeCandleLightUsb:
        def __init__(self, pdu_handler) -> None:
            self._pdu_handler = pdu_handler
            self.ctrl_log: list[tuple[int, int, int, bytes]] = []
            self.isotp_enabled = False
            self._reads: list[bytes] = []

        def ctrl_transfer(self, bm, breq, wv=0, wi=0, data=None, timeout=None) -> bytes:
            if bm & 0x80:
                self.ctrl_log.append((bm, breq, wv, b""))
                if breq == GS_USB_BREQ_ISOTP_INFO:
                    feats = (
                        GS_ISOTP_FEAT_HW_FILTER
                        | GS_ISOTP_FEAT_NRC78
                        | GS_ISOTP_FEAT_EXTENDED
                        | GS_ISOTP_FEAT_STMIN_US
                    )
                    return struct.pack(
                        "<4sHHIBBH",
                        GS_ISOTP_MAGIC,
                        GS_ISOTP_PROTOCOL_VER,
                        512,
                        feats,
                        1 if self.isotp_enabled else 0,
                        32,
                        0,
                    )
                raise OSError(f"unexpected IN ctrl 0x{breq:02X}")
            payload = bytes(data or b"")
            self.ctrl_log.append((bm, breq, wv, payload))
            if breq == GS_USB_BREQ_ISOTP_CONFIG:
                self.isotp_enabled = bool(struct.unpack("<IIIBBBBHHHH", payload)[2] & GS_ISOTP_CFG_ENABLE)
            elif breq in (GS_USB_BREQ_MODE, GS_USB_BREQ_ISOTP_RESET):
                if breq == GS_USB_BREQ_MODE:
                    self.isotp_enabled = False
            return b""

        def write(self, _ep, data: bytes, timeout=None) -> int:
            _magic, seq, cmd, tx_len, timeout_ms = struct.unpack_from("<2sBBHH", data, 0)
            status, resp, elapsed = self._pdu_handler(cmd, data[8 : 8 + tx_len], timeout_ms, seq)
            self._reads.append(struct.pack("<2sBBHH", GS_ISOTP_PKT_MAGIC, seq, status, len(resp), elapsed) + resp)
            return len(data)

        def read(self, _ep, _size: int, timeout=None) -> bytes:
            return self._reads.pop(0)

    stock_rom = build_synthetic_rom(rom_size=0x100000)
    sim = HitachiEcuSimulator(stock_rom)
    tick = [0.0]

    def _sim_clock() -> float:
        tick[0] += 0.001
        return tick[0]

    ecu_isotp = IsoTpTransport(sim, clock=_sim_clock, sleep=lambda _s: None)
    usb_dev = _LocalFakeCandleLightUsb(
        pdu_handler=lambda cmd, pdu, t, _s: (GS_ISOTP_OK, ecu_isotp.request(pdu, timeout_s=t / 1000.0), 10)
    )

    class _FakeGsWrapper:
        gs_usb = usb_dev

    class _FakeGsUsbBus:
        gs_usb = _FakeGsWrapper()
        channel = 0

    class _FakePythonCanConn:
        bus = _FakeGsUsbBus()

    provider = HitachiCanFlashProvider(clock=_sim_clock, sleep=lambda _s: None)
    ident = provider.identify_ecu(_FakePythonCanConn())
    assert ident.rom_size == 0x100000
    assert ident.in_bootloader is False
    cfg_calls = [p for _, b, _, p in usb_dev.ctrl_log if b == GS_USB_BREQ_ISOTP_CONFIG]
    assert len(cfg_calls) == 2
    assert bool(struct.unpack("<IIIBBBBHHHH", cfg_calls[0])[2] & GS_ISOTP_CFG_ENABLE) is True
    assert bool(struct.unpack("<IIIBBBBHHHH", cfg_calls[1])[2] & GS_ISOTP_CFG_ENABLE) is False
    assert usb_dev.isotp_enabled is False

    # listen_only=True must refuse borrowing raw USB handle; IsoTpRequestClient custom IDs propagate.
    @dataclass
    class _Cfg:
        listen_only: bool

    class _ListenOnlyConn:
        bus = _FakeGsUsbBus()
        config = _Cfg(listen_only=True)

    assert provider._try_borrow_candlelight_isotp(_ListenOnlyConn()) is None

    class _ActiveConn:
        bus = _FakeGsUsbBus()
        config = _Cfg(listen_only=False)

    class _FakeIsoTpClient:
        connection = _ActiveConn()
        tx_id = 0x18DA10F1
        rx_id = 0x18DAF110
        is_extended_id = True

    borrowed = provider._try_borrow_candlelight_isotp(_FakeIsoTpClient())
    assert borrowed is not None
    hw, _ = borrowed
    assert hw.tx_id == 0x18DA10F1
    assert hw.rx_id == 0x18DAF110
    assert hw.is_extended_id is True
    hw.close()


def test_dashboard_hitachi_provider_eeprom_ram_kernel_read_and_write(tmp_path: Path) -> None:
    """HitachiCanFlashProvider.read_eeprom() and write_eeprom() run full 10 FA RAM-kernel lifecycle."""
    from tools.hitachi_flasher.simulator import HitachiEepHandoffBus

    stock = build_synthetic_rom(rom_size=0x180000, key32=0x04C9BD9F, part_tag=b"11ME3B00000")
    orig_eep = bytes((i * 23 + 11) & 0xFF for i in range(4096))
    clone_eep = bytearray(orig_eep)
    clone_eep[0x0300:0x0320] = b"JN1BV36A08M654321" + bytes(15)

    sim = HitachiEcuSimulator(stock, eeprom_bytes=orig_eep, part_number=b"11ME3B00000")
    bridge = HitachiEepHandoffBus(sim)

    class _BridgeDashboardConnection(TransportConnection):
        def __init__(self) -> None:
            super().__init__(TransportConfig(provider_id="sim", channel="sim0", listen_only=False))

        def open(self) -> None:
            self._is_open = True

        def close(self) -> None:
            self._is_open = False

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
            bridge.send(
                FlasherCanFrame(
                    arbitration_id=int(can_id),
                    data=bytes(data),
                    is_extended_id=bool(is_extended_id),
                )
            )

        def recv_frame(self, timeout_s: float = 0.05) -> FrameRecord | None:
            frame = bridge.recv(timeout_s)
            if frame is None:
                return None
            return FrameRecord(
                timestamp=frame.timestamp_s,
                arbitration_id=frame.arbitration_id,
                data=frame.data,
                is_extended_id=frame.is_extended_id,
            )

    conn = _BridgeDashboardConnection()
    conn.open()
    provider = _fast_provider(mcu="auto", qualified=True)

    # 1. Fail-closed checks before touching CAN
    assert provider.write_eeprom(conn, bytes(clone_eep), confirmed=False).ok is False
    assert provider.write_eeprom(conn, b"\x00" * 100, confirmed=True).ok is False
    existing_bkp = tmp_path / "exists.bin"
    existing_bkp.write_bytes(b"keep")
    assert provider.write_eeprom(conn, bytes(clone_eep), confirmed=True, backup_path=existing_bkp).ok is False

    # 2. RAM-kernel read_eeprom (default) & native 0x23 fallback (use_ram_kernel=False)
    assert provider.read_eeprom(conn) == orig_eep
    assert provider.read_eeprom(conn, use_ram_kernel=False) == orig_eep

    # 3. Write-gated EEPROM write with mandatory pre-write backup & stage progress
    stages: list[str] = []
    bkp_path = tmp_path / "ecu_bkp.bin"
    res = provider.write_eeprom(
        conn,
        bytes(clone_eep),
        confirmed=True,
        backup_path=bkp_path,
        only_changed_pages=True,
        on_stage=stages.append,
    )
    assert res.ok is True, res.detail
    assert res.bytes_transferred == 32
    assert "1 page(s) written" in res.detail
    assert bkp_path.read_bytes() == orig_eep
    assert bytes(sim.eeprom) == bytes(clone_eep)
    assert "backup" in stages and "writing" in stages
    # Default auto_reboot=False keeps RAM-kernel active until explicit reboot_ecu().
    assert bridge.kernel_bus is not None
    rb = provider.reboot_ecu(conn)
    assert rb.ok is True, rb.detail
    assert "WDT 0xA7" in rb.detail
    assert "into application" in rb.detail
    assert bridge.kernel_bus is None


def test_hitachi_block_write_identical_cal_blocks_and_pre_erase_not_corrupted() -> None:
    """Identical Hitachi block-mode write targets cal blocks (never 0..7), and pre-erase errors stay safe."""
    stock = build_synthetic_rom(rom_size=0x180000, key32=0x04C9BD9F, part_tag=b"11ME3B00000")
    sim = HitachiEcuSimulator(stock, part_number=b"11ME3B00000")
    conn = _SimulatorDashboardConnection(sim)
    conn.open()
    provider = _fast_provider(mcu="auto", qualified=True)
    sm = FlashStateMachine()

    # 1. Read ROM reports block_index / block_total on progress callbacks.
    read_blocks: list[tuple[int | None, int | None]] = []
    read_out = sm.read_rom(
        provider,
        conn,
        on_progress=lambda p: read_blocks.append((p.block_index, p.block_total)),
    )
    assert read_out.ok is True
    assert any(bi is not None and bt is not None and bt > 0 for bi, bt in read_blocks)

    # 2. Block-mode write with byte-identical reference selects cal blocks [8..31], never protected [0..7].
    policy = FlashPolicy(
        read_only=False,
        dry_run=False,
        allow_unqualified_write=False,
        require_checksum=False,
        require_rom_id_match=False,
        require_size_match=True,
        require_readback_backup=False,
        verify_after_write=False,
        require_confirmation_token=False,
    )
    out = sm.write_rom(
        provider,
        conn,
        stock,
        policy=policy,
        confirmed=True,
        mode="block",
        reference_image=stock,
    )
    assert out.ok is True, out.error
    assert out.blocks_written and all(b >= 8 for b in out.blocks_written)

    # 3. Pre-erase rejection sets ecu_corrupted_possible=False (no false CRITICAL alarm).
    bad_conn_sim = HitachiEcuSimulator(stock, part_number=b"11ME3B00000", battery_voltage_v=10.2)
    bad_conn = _SimulatorDashboardConnection(bad_conn_sim)
    bad_conn.open()
    low_v_out = sm.write_rom(
        provider,
        bad_conn,
        stock,
        policy=FlashPolicy(
            read_only=False,
            dry_run=False,
            allow_unqualified_write=False,
            require_checksum=False,
            require_rom_id_match=False,
            require_size_match=True,
            require_readback_backup=False,
            verify_after_write=False,
            require_confirmation_token=False,
            min_battery_voltage=10.0,  # let provider's own 11.0 V check reject pre-erase
        ),
        confirmed=True,
        mode="full",
    )
    assert low_v_out.ok is False
    assert low_v_out.ecu_corrupted_possible is False
    assert low_v_out.blocks_written == ()
