"""Toolkit-free parity tests for offline ROM ID, size, and fallback checksum audit (#199)."""

from __future__ import annotations

import hashlib
from dataclasses import replace

import pytest
from nulz_studio_sdk import RomImageResolution

from nulz.flashing import (
    FlashCapabilities,
    FlashEcuIdentity,
    FlashPolicy,
    FlashStateMachine,
    expected_confirmation_token,
)
from nulz.flashing.helpers import (
    audit_image_size,
    audit_rom_definition_image_match,
    audit_writable_image_checksums,
    recalculate_writable_image_checksums,
)
from nulz.rom import (
    ChecksumError,
    ChecksumLayoutDef,
    RomDefinition,
    RomIdDef,
    StockPrefixDef,
    Sum16DomainDef,
    materialize_rom_overlay,
)
from nulz.rom.checksums import ChecksumRegistry, recalculate_checksums
from tests._supersession_helpers import (
    _build_checksummed_rom,
    _LayoutChecksumProvider,
    _SupersessionSimProvider,
)


class _MultiSizeProvider(_SupersessionSimProvider):
    """Simulator supporting multiple ROM sizes and optional provider checksum hook."""

    def __init__(
        self,
        initial_rom: bytes | bytearray,
        *,
        ecu_id: str,
        rom_id: str,
        expected_rom_sizes: tuple[int, ...] = (0x2000, 0x4000),
        protected_prefix_bytes: int = 0x1000,
        recalc_hook: bool = False,
    ) -> None:
        super().__init__(
            initial_rom,
            ecu_id=ecu_id,
            rom_id=rom_id,
            part_prefixes=("PART-",),
            protected_prefix_bytes=protected_prefix_bytes,
        )
        self._expected_rom_sizes = expected_rom_sizes
        self._recalc_hook = recalc_hook
        self.recalc_hook_calls = 0

    def capabilities(self) -> FlashCapabilities:
        base = super().capabilities()
        return replace(base, expected_rom_sizes=self._expected_rom_sizes)

    def recalculate_image_checksums(self, image: bytes | bytearray) -> bytes:
        self.recalc_hook_calls += 1
        if not self._recalc_hook:
            return bytes(image)
        # Touch a writable byte so the second recalculation pass must re-close checksums.
        buf = bytearray(image)
        buf[0x2400] ^= 0x0F
        return bytes(buf)


def _live_policy(*, allow_rom_id_mismatch: bool = False) -> FlashPolicy:
    return FlashPolicy(
        read_only=False,
        dry_run=False,
        allow_rom_id_mismatch=allow_rom_id_mismatch,
        require_checksum=True,
        require_rom_id_match=True,
        require_size_match=True,
        require_readback_backup=False,
        verify_after_write=False,
    )


def test_rom_id_definition_audit_matches_preflight_for_verified_and_unverified_resolutions() -> (
    None
):
    base_img, base_layout, raw_base_def = _build_checksummed_rom(
        rom_id="ECU_V2", prefix_fill=0x11, body_fill=0x22
    )
    base_def = replace(raw_base_def, code_layout_id="layout_v2", checksum_layout_id="cs_v2")

    var_buf = bytearray(base_img)
    var_buf[0x1100:0x1106] = b"ECU_VA"
    var_buf[0x2200] ^= 0x33
    variant_img = recalculate_checksums(bytes(var_buf), base_layout)

    valid_res = RomImageResolution(
        match_kind="calibration_variant",
        code_layout_id="layout_v2",
        checksum_layout_id="cs_v2",
        base_definition=base_def,
        base_xmlid="ECU_V2",
    )
    var_def = materialize_rom_overlay(base_def, valid_res)

    sim = _MultiSizeProvider(variant_img, ecu_id="PART-ECU_VA", rom_id="PART-ECU_VA")
    fsm = FlashStateMachine(checksum_registry=ChecksumRegistry((_LayoutChecksumProvider(),)))
    sha = hashlib.sha256(variant_img).hexdigest()
    token = expected_confirmation_token("PART-ECU_VA", sha)

    # 1. Missing or mismatched resolution blocks in both offline audit and preflight
    #    even when ECU identity matches the embedded ID and allow_rom_id_mismatch=True.
    bad_resolutions: list[RomImageResolution | None] = [
        None,
        RomImageResolution(
            match_kind="calibration_variant",
            code_layout_id="wrong_layout",
            base_xmlid="ECU_V2",
        ),
        RomImageResolution(
            match_kind="patched",
            code_layout_id="layout_v2",
            base_xmlid="ECU_V2",
        ),
        RomImageResolution(
            match_kind="calibration_variant",
            code_layout_id="layout_v2",
            base_xmlid="OTHER_XML",
        ),
        RomImageResolution(
            match_kind="calibration_variant",
            code_layout_id="layout_v2",
            checksum_layout_id="wrong_cs",
            base_xmlid="ECU_V2",
        ),
        RomImageResolution(match_kind="calibration_variant"),
    ]
    for bad_res in bad_resolutions:
        audit = audit_rom_definition_image_match(variant_img, var_def, bad_res)
        assert audit.def_matches_image is False
        assert audit.resolution_verified is False
        assert audit.blocker_detail
        assert "no matching verified RomImageResolution supplied" in audit.blocker_detail

        pf = fsm.preflight_write(
            sim,
            None,
            variant_img,
            rom_definition=var_def,
            resolution=bad_res,
            policy=_live_policy(allow_rom_id_mismatch=True),
            confirmed=True,
            confirm_token=token,
            write_mode="full",
        )
        assert pf.passed is False
        rom_id_chk = next(c for c in pf.blocking_failures if c.code == "rom_id_match")
        assert rom_id_chk.detail == audit.blocker_detail

    # 2. known_stock definition never bypasses strict match_image even with a resolution.
    stock_res = RomImageResolution(
        match_kind="known_stock",
        code_layout_id="layout_v2",
        base_definition=base_def,
    )
    stock_audit = audit_rom_definition_image_match(variant_img, base_def, stock_res)
    assert stock_audit.blocker_detail
    pf_stock = fsm.preflight_write(
        sim,
        None,
        variant_img,
        rom_definition=base_def,
        resolution=stock_res,
        policy=_live_policy(allow_rom_id_mismatch=True),
        confirmed=True,
        confirm_token=token,
        write_mode="full",
    )
    assert pf_stock.passed is False
    assert "rom_id_match" in {c.code for c in pf_stock.blocking_failures}

    # 3. Verified non-stock resolution with blank embedded ROM ID blocks in both.
    blank_buf = bytearray(variant_img)
    blank_buf[0x1100:0x1106] = b"\x00" * 6
    blank_img = recalculate_checksums(bytes(blank_buf), base_layout)
    blank_audit = audit_rom_definition_image_match(blank_img, var_def, valid_res)
    assert blank_audit.resolution_verified is True
    assert blank_audit.image_rom_id == ""
    assert "no readable embedded ROM ID" in blank_audit.blocker_detail
    pf_blank = fsm.preflight_write(
        sim,
        None,
        blank_img,
        rom_definition=var_def,
        resolution=valid_res,
        policy=_live_policy(allow_rom_id_mismatch=True),
        confirmed=True,
        confirm_token=expected_confirmation_token(
            "PART-ECU_VA", hashlib.sha256(blank_img).hexdigest()
        ),
        write_mode="full",
    )
    assert pf_blank.passed is False
    blank_chk = next(c for c in pf_blank.blocking_failures if c.code == "rom_id_match")
    assert blank_chk.detail == blank_audit.blocker_detail

    # 4. Verified non-stock resolution with readable embedded ID passes both.
    ok_audit = audit_rom_definition_image_match(variant_img, var_def, valid_res)
    assert ok_audit.blocker_detail == ""
    assert ok_audit.resolution_verified is True
    assert ok_audit.image_rom_id == "ECU_VA"
    pf_ok = fsm.preflight_write(
        sim,
        None,
        variant_img,
        rom_definition=var_def,
        resolution=valid_res,
        policy=_live_policy(),
        confirmed=True,
        confirm_token=token,
        write_mode="block",
    )
    assert pf_ok.passed is True


def test_size_audit_enforces_rom_definition_file_size_in_parity_with_preflight() -> None:
    img_4k, _layout, base_def = _build_checksummed_rom(
        rom_id="ECU_4K", prefix_fill=0x11, body_fill=0x22, size=0x4000
    )
    wrong_size_def = replace(
        base_def,
        rom_id=replace(base_def.rom_id, file_size=0x2000),
    )
    wildcard_size_def = replace(
        base_def,
        rom_id=replace(base_def.rom_id, file_size=0),
    )
    sim = _MultiSizeProvider(
        img_4k,
        ecu_id="ECU_4K",
        rom_id="ECU_4K",
        expected_rom_sizes=(0x2000, 0x4000),
    )
    caps = sim.capabilities()
    ident = FlashEcuIdentity(ecu_id="ECU_4K", rom_id="ECU_4K", rom_size=0x4000)

    # Image matches both ECU rom_size (16 KB) and provider expected_rom_sizes (8 KB / 16 KB),
    # but mismatches rom_definition.rom_id.file_size (8 KB).
    bad_audit = audit_image_size(
        len(img_4k), ecu_identity=ident, caps=caps, rom_definition=wrong_size_def
    )
    assert bad_audit.ok is False
    assert "8192" in bad_audit.preflight_detail
    assert "ECU_4K" in bad_audit.ui_detail
    assert "8 KB" in bad_audit.ui_detail

    fsm = FlashStateMachine(checksum_registry=ChecksumRegistry((_LayoutChecksumProvider(),)))
    sha = hashlib.sha256(img_4k).hexdigest()
    for op in ("write", "recovery"):
        pf = fsm.preflight_write(
            sim,
            None,
            img_4k,
            rom_definition=wrong_size_def,
            policy=FlashPolicy(
                read_only=False,
                dry_run=False,
                require_checksum=False,
                require_rom_id_match=False,
                require_size_match=True,
                require_readback_backup=False,
                verify_after_write=False,
            ),
            confirmed=True,
            confirm_token=expected_confirmation_token("ECU_4K", sha, operation=op),
            operation=op,
        )
        assert pf.passed is False
        assert "image_size_match" in {c.code for c in pf.blocking_failures}

    # Wildcard definition (file_size == 0) and exact file_size match pass both.
    for ok_def in (wildcard_size_def, base_def):
        ok_audit = audit_image_size(
            len(img_4k), ecu_identity=ident, caps=caps, rom_definition=ok_def
        )
        assert ok_audit.ok is True
        assert ok_audit.ui_detail == ""
        pf_ok = fsm.preflight_write(
            sim,
            None,
            img_4k,
            rom_definition=ok_def,
            policy=FlashPolicy(
                read_only=False,
                dry_run=False,
                require_checksum=False,
                require_rom_id_match=False,
                require_size_match=True,
                require_readback_backup=False,
                verify_after_write=False,
            ),
            confirmed=True,
            confirm_token=expected_confirmation_token("ECU_4K", sha),
        )
        assert pf_ok.passed is True


def test_fallback_checksum_layout_recalc_respects_protected_prefix_and_explicit_prefix() -> None:
    v2_img, _v2_layout, _v2_def = _build_checksummed_rom(
        rom_id="ECU_V2", prefix_fill=0x11, body_fill=0x22
    )
    v9_img, v9_layout, v9_def = _build_checksummed_rom(
        rom_id="ECU_V9", prefix_fill=0x77, body_fill=0x33
    )
    assert v9_layout.build_stock_prefix is not None
    assert v9_layout.build_stock_prefix.end == 0x1000

    # Cross-flashed / pre-spliced image:
    # - protected prefix [:0x1000] differs from v9 stock prefix AND has a stale sum16_boot @ 0x0FFE
    # - writable region [0x1000:] has an edit invalidating sum16_cal and runtime32_main
    pre_spliced = bytearray(v2_img[:0x1000] + v9_img[0x1000:])
    pre_spliced[0x0FFE] ^= 0xFF
    pre_spliced[0x2000] ^= 0x5A
    orig_prefix = bytes(pre_spliced[:0x1000])

    # Sanity check: default recalculate_checksums (protected_prefix_end=0) still enforces all
    # non-retained domains so RomSession.export_bytes remains strict.
    with pytest.raises(ChecksumError, match="sum16_boot"):
        recalculate_checksums(bytes(pre_spliced), v9_layout)

    empty_reg = ChecksumRegistry(())
    sim_plain = _MultiSizeProvider(v2_img, ecu_id="ECU_V9", rom_id="ECU_V9", recalc_hook=False)

    # 1. Fallback checksum_layout branch (no ChecksumProvider registered) preserves orig_prefix,
    #    recalculates writable domains, ignores immutable low-ROM mismatches < prot_end, and
    #    passes audit + preflight.
    updated = recalculate_writable_image_checksums(
        bytes(pre_spliced),
        rom_definition=v9_def,
        checksum_registry=empty_reg,
        provider=sim_plain,
        prot_end=0x1000,
    )
    assert updated is not None
    assert updated[:0x1000] == orig_prefix
    audit = audit_writable_image_checksums(
        updated,
        rom_definition=v9_def,
        checksum_verifier=None,
        checksum_registry=empty_reg,
        provider=sim_plain,
        prot_end=0x1000,
    )
    assert audit.ok is True
    assert audit.source == "definition"

    fsm = FlashStateMachine(checksum_registry=empty_reg)
    pf = fsm.preflight_write(
        sim_plain,
        None,
        updated,
        rom_definition=v9_def,
        policy=_live_policy(),
        confirmed=True,
        confirm_token=expected_confirmation_token("ECU_V9", hashlib.sha256(updated).hexdigest()),
    )
    assert pf.passed is True

    # 2. Fallback branch with provider recalculate_image_checksums hook also preserves orig_prefix
    #    and passes protected_prefix_end on the second pass.
    sim_hook = _MultiSizeProvider(v2_img, ecu_id="ECU_V9", rom_id="ECU_V9", recalc_hook=True)
    updated_hook = recalculate_writable_image_checksums(
        bytes(pre_spliced),
        rom_definition=v9_def,
        checksum_registry=empty_reg,
        provider=sim_hook,
        prot_end=0x1000,
    )
    assert updated_hook is not None
    assert sim_hook.recalc_hook_calls == 1
    assert updated_hook[:0x1000] == orig_prefix
    assert (
        audit_writable_image_checksums(
            updated_hook,
            rom_definition=v9_def,
            checksum_verifier=None,
            checksum_registry=empty_reg,
            provider=sim_hook,
            prot_end=0x1000,
        ).ok
        is True
    )

    # 3. When build_stock_prefix.end exceeds prot_end, domain at 0x0FFE is writable (>= 0x0800)
    #    yet protected by layout prefix (< 0x1000) -> fails closed symmetrically with audit.
    with pytest.raises(ChecksumError, match="sum16_boot"):
        recalculate_writable_image_checksums(
            bytes(pre_spliced),
            rom_definition=v9_def,
            checksum_registry=empty_reg,
            provider=sim_plain,
            prot_end=0x0800,
        )

    # 4. Definition with neither ChecksumProvider nor checksum_layout returns None (never falls
    #    through to provider recalculate_image_checksums).
    no_cs_def = RomDefinition(
        rom_id=RomIdDef(
            xmlid="NO_CS",
            internal_id_address=0x1100,
            internal_id_string="ECU_V9",
            file_size=len(v9_img),
        ),
        checksum_layout=None,
        tables=(),
    )
    sim_hook.recalc_hook_calls = 0
    assert (
        recalculate_writable_image_checksums(
            bytes(pre_spliced),
            rom_definition=no_cs_def,
            checksum_registry=empty_reg,
            provider=sim_hook,
            prot_end=0x1000,
        )
        is None
    )
    assert sim_hook.recalc_hook_calls == 0


def test_fallback_checksum_recalc_preserves_explicit_prefix_writable_prefix_and_64k_low_rom() -> (
    None
):
    empty_reg = ChecksumRegistry(())

    # 1. Explicit build_stock_prefix.end (0x1000) on 64 KiB ROM with writable vector_sum16 @ 0x2000:
    #    recalc must keep explicit prefix.end (not fall back to 0x8200) and fix vector_sum16.
    rom_64k = 0x10000
    boot_low = Sum16DomainDef("boot_sum16", field=0x0FFE, start=0x0000, end=0x0FFE)
    writable_vec = Sum16DomainDef("vector_sum16", field=0x2000, start=0x2002, end=rom_64k)
    raw_64k = bytearray(rom_64k)
    raw_64k[0x0100] = 0x11
    raw_64k[0x2200] = 0x22
    explicit_layout = ChecksumLayoutDef(
        key="explicit_prefix_1000",
        rom_size=rom_64k,
        recalculation_order=("boot_sum16", "vector_sum16"),
        sum16_domains=(boot_low, writable_vec),
        runtime32_domains=(),
        build_stock_prefix=StockPrefixDef(
            end=0x1000,
            sha256=hashlib.sha256(bytes(raw_64k[:0x1000])).hexdigest(),
            retained_sum16="",
        ),
    )
    closed_explicit = bytearray(
        recalculate_checksums(raw_64k, explicit_layout, rewrite_low_rom=True)
    )
    closed_explicit[0x2000] ^= 0xFF
    explicit_def = RomDefinition(
        rom_id=RomIdDef(
            xmlid="SYN_EXP1",
            internal_id_address=0x2100,
            internal_id_string="SYN_EXP1",
            file_size=rom_64k,
        ),
        checksum_layout=explicit_layout,
        tables=(),
    )
    assert (
        audit_writable_image_checksums(
            bytes(closed_explicit),
            rom_definition=explicit_def,
            checksum_verifier=None,
            checksum_registry=empty_reg,
            provider=None,
            prot_end=0x1000,
        ).ok
        is False
    )
    fixed_explicit = recalculate_writable_image_checksums(
        bytes(closed_explicit),
        rom_definition=explicit_def,
        checksum_registry=empty_reg,
        provider=None,
        prot_end=0x1000,
    )
    assert fixed_explicit is not None
    assert fixed_explicit != bytes(closed_explicit)
    assert fixed_explicit[:0x1000] == bytes(closed_explicit[:0x1000])
    assert (
        audit_writable_image_checksums(
            fixed_explicit,
            rom_definition=explicit_def,
            checksum_verifier=None,
            checksum_registry=empty_reg,
            provider=None,
            prot_end=0x1000,
        ).ok
        is True
    )

    # 2. Writable domains covering prefix (start=0x0000) with stale sum16_boot @ 0x0FFE:
    #    recalc must NOT rewrite 0x0FFE before computing sum16_cal/runtime32_main, so the
    #    resulting writable checksums match the preserved orig_prefix.
    cov_img, _cov_layout, cov_def = _build_checksummed_rom(
        rom_id="ECU_COV",
        prefix_fill=0x22,
        body_fill=0x44,
        writable_covers_prefix=True,
    )
    cov_buf = bytearray(cov_img)
    cov_buf[0x0FFE] ^= 0xAA
    cov_buf[0x2200] ^= 0x55
    cov_prefix = bytes(cov_buf[:0x1000])
    fixed_cov = recalculate_writable_image_checksums(
        bytes(cov_buf),
        rom_definition=cov_def,
        checksum_registry=empty_reg,
        provider=None,
        prot_end=0x1000,
    )
    assert fixed_cov is not None
    assert fixed_cov[:0x1000] == cov_prefix
    assert (
        audit_writable_image_checksums(
            fixed_cov,
            rom_definition=cov_def,
            checksum_verifier=None,
            checksum_registry=empty_reg,
            provider=None,
            prot_end=0x1000,
        ).ok
        is True
    )

    # 3. 64 KiB ROM with invalid low-ROM boot_sum16 @ 0x5FFE and stale sum16_cal @ 0xA000
    #    (prot_end=0x8200): audit ignores boot_sum16 and recalc fixes sum16_cal cleanly.
    boot_64k = Sum16DomainDef("boot_sum16", field=0x5FFE, start=0x0000, end=0x5FFE)
    cal_64k = Sum16DomainDef("sum16_cal", field=0xA000, start=0x8200, end=0xA000)
    layout_64k = ChecksumLayoutDef(
        key="low_rom_64k",
        rom_size=rom_64k,
        recalculation_order=("boot_sum16", "sum16_cal"),
        sum16_domains=(boot_64k, cal_64k),
        runtime32_domains=(),
        build_stock_prefix=None,
    )
    buf_64k = bytearray(rom_64k)
    buf_64k[0x5FFE] = 0xFF
    buf_64k[0x9000] = 0x33
    def_64k = RomDefinition(
        rom_id=RomIdDef(
            xmlid="SYN_64K",
            internal_id_address=0x8204,
            internal_id_string="SYN_64K",
            file_size=rom_64k,
        ),
        checksum_layout=layout_64k,
        tables=(),
    )
    fixed_64k = recalculate_writable_image_checksums(
        bytes(buf_64k),
        rom_definition=def_64k,
        checksum_registry=empty_reg,
        provider=None,
        prot_end=0x8200,
    )
    assert fixed_64k is not None
    assert fixed_64k[:0x8200] == bytes(buf_64k[:0x8200])
    assert (
        audit_writable_image_checksums(
            fixed_64k,
            rom_definition=def_64k,
            checksum_verifier=None,
            checksum_registry=empty_reg,
            provider=None,
            prot_end=0x8200,
        ).ok
        is True
    )

    # 4. Layout with 0 writable domains >= prot_end fails closed symmetrically with audit.
    with pytest.raises(ChecksumError, match="0 writable checksum domains"):
        recalculate_checksums(bytes(buf_64k), layout_64k, protected_prefix_end=0xB000)
