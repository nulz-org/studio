"""Unit tests for prefix-free checksum verification and low-ROM retention in checksum_core."""

from __future__ import annotations

from dataclasses import replace
from hashlib import sha256

import pytest

from nulz.rom import (
    ChecksumLayoutDef,
    RomDefinition,
    RomIdDef,
    RomSession,
    Runtime32DomainDef,
    ScalingDef,
    StockPrefixDef,
    Sum16DomainDef,
    TableDef,
)
from nulz.rom.checksums import (
    DEFAULT_LOW_ROM_PROTECTED_END,
    ChecksumError,
    _is_unrewritable_vector_sum16,
    recalculate_checksums,
    verify_checksums,
)

_ROM_SIZE = 0x10000
_PREFIX_END = DEFAULT_LOW_ROM_PROTECTED_END  # 0x8200
_BOOT_FIELD = 0x5FFE
_VECTOR_FIELD = 0x6EFE
_SUM16_A_FIELD = 0x8200
_SUM16_B_FIELD = 0xC000
_RT_A_XOR = 0x9000
_RT_A_SUM = 0x9004
_RT_B_SUM = 0xC404
_RT_B_XOR = 0xC408
_ID_OFFSET = 0x8204


def _make_low_rom_layout(
    *,
    key: str = "syn_low_rom",
    build_stock_prefix: StockPrefixDef | None = None,
) -> ChecksumLayoutDef:
    return ChecksumLayoutDef(
        key=key,
        rom_size=_ROM_SIZE,
        recalculation_order=(
            "runtime_b",
            "runtime_a",
            "sum16_a",
            "sum16_b",
            "boot_sum16",
            "vector_sum16",
        ),
        sum16_domains=(
            Sum16DomainDef(
                key="boot_sum16",
                field=_BOOT_FIELD,
                start=0x0000,
                end=_BOOT_FIELD,
                exclusions=frozenset(),
            ),
            Sum16DomainDef(
                key="vector_sum16",
                field=_VECTOR_FIELD,
                start=0x6000,
                end=_PREFIX_END,
                exclusions=frozenset({_VECTOR_FIELD}),
            ),
            Sum16DomainDef(
                key="sum16_a",
                field=_SUM16_A_FIELD,
                start=_SUM16_A_FIELD + 2,
                end=_SUM16_B_FIELD,
                exclusions=frozenset(),
            ),
            Sum16DomainDef(
                key="sum16_b",
                field=_SUM16_B_FIELD,
                start=_SUM16_B_FIELD + 2,
                end=_ROM_SIZE,
                exclusions=frozenset(),
            ),
        ),
        runtime32_domains=(
            Runtime32DomainDef(
                key="runtime_a",
                xor_field=_RT_A_XOR,
                sum_field=_RT_A_SUM,
                start=_PREFIX_END,
                end=_ROM_SIZE,
                exclusions=frozenset({_SUM16_A_FIELD, _RT_A_XOR, _RT_A_SUM, _SUM16_B_FIELD}),
            ),
            Runtime32DomainDef(
                key="runtime_b",
                xor_field=_RT_B_XOR,
                sum_field=_RT_B_SUM,
                start=0xC40C,
                end=0xD000,
                exclusions=frozenset(),
            ),
        ),
        build_stock_prefix=build_stock_prefix,
    )


def _build_image(
    *,
    rom_tag: bytes,
    boot_seed: int,
    stamp_seed: int,
    body_seed: int,
    stored_vector_sum: int | None = 0x7C56,
) -> tuple[bytes, ChecksumLayoutDef]:
    """Build a synthetic 64 KiB ROM with valid boot/app checksums and optional vector mismatch."""
    buf = bytearray(_ROM_SIZE)
    for i in range(_BOOT_FIELD):
        buf[i] = (boot_seed + i * 7) & 0xFF
    for i in range(0x6000, 0x7000):
        buf[i] = (boot_seed + i * 11) & 0xFF
    for i in range(0x7000, _PREFIX_END):
        buf[i] = (stamp_seed + i * 13) & 0xFF
    for i in range(_PREFIX_END, _ROM_SIZE):
        buf[i] = (body_seed + i * 17) & 0xFF
    buf[_ID_OFFSET : _ID_OFFSET + len(rom_tag)] = rom_tag

    base_layout = _make_low_rom_layout()
    closed = bytearray(recalculate_checksums(bytes(buf), base_layout, rewrite_low_rom=True))
    if stored_vector_sum is not None:
        closed[_VECTOR_FIELD : _VECTOR_FIELD + 2] = stored_vector_sum.to_bytes(2, "big")
    image = bytes(closed)
    pinned_layout = replace(
        base_layout,
        build_stock_prefix=StockPrefixDef(
            end=_PREFIX_END,
            sha256=sha256(image[:_PREFIX_END]).hexdigest(),
            retained_sum16="vector_sum16",
        ),
    )
    return image, pinned_layout


def test_exact_code_sibling_verifies_and_recalculates_prefix_free_with_pinned_prefix() -> None:
    stock_a, pinned_layout_a = _build_image(
        rom_tag=b"SYN_A001",
        boot_seed=0x11,
        stamp_seed=0x21,
        body_seed=0x31,
        stored_vector_sum=0x7C56,
    )
    sibling_b, _layout_b = _build_image(
        rom_tag=b"SYN_B002",
        boot_seed=0x11,
        stamp_seed=0x99,
        body_seed=0x45,
        stored_vector_sum=0x7C56,
    )
    assert sibling_b[:_PREFIX_END] != stock_a[:_PREFIX_END]

    # Prefix-free default verifies sibling B against A's pinned layout without error.
    report = verify_checksums(sibling_b, pinned_layout_a)
    assert report.valid is True
    assert report.mismatches == ()
    by_key = {d.key: d for d in report.domains}
    assert by_key["vector_sum16"].retained is True
    assert by_key["vector_sum16"].stored == 0x7C56
    assert by_key["vector_sum16"].stored != by_key["vector_sum16"].calculated
    assert by_key["boot_sum16"].retained is False
    assert by_key["boot_sum16"].stored == by_key["boot_sum16"].calculated

    # Calibration edit recalculates writable domains while keeping [:0x8200] untouched.
    edited = bytearray(sibling_b)
    edited[0x9200] ^= 0x5A
    edited[0xC600] ^= 0x33
    recalculated = recalculate_checksums(edited, pinned_layout_a)
    assert recalculated[:_PREFIX_END] == sibling_b[:_PREFIX_END]
    assert verify_checksums(recalculated, pinned_layout_a).valid is True


def test_calibration_variant_verifies_and_recalculates_with_0x8200_fallback() -> None:
    stock, _pinned = _build_image(
        rom_tag=b"SYN_A001",
        boot_seed=0x15,
        stamp_seed=0x25,
        body_seed=0x35,
        stored_vector_sum=0x7C56,
    )
    prefix_free_layout = _make_low_rom_layout(build_stock_prefix=None)

    variant = bytearray(stock)
    variant[0x7010] ^= 0x5A  # distinct factory stamp inside [0x7000, 0x8200)
    variant[_ID_OFFSET : _ID_OFFSET + 8] = b"SYN_VAR9"
    variant[0x9400] ^= 0x77
    variant[0xC800] ^= 0x22

    recalculated = recalculate_checksums(variant, prefix_free_layout)
    assert recalculated[:_PREFIX_END] == bytes(variant[:_PREFIX_END])
    report = verify_checksums(recalculated, prefix_free_layout)
    assert report.valid is True
    by_key = {d.key: d for d in report.domains}
    assert by_key["vector_sum16"].retained is True
    assert by_key["boot_sum16"].retained is False


def test_strict_stock_prefix_opt_in_enforces_sha256_and_declared_retained_domain() -> None:
    stock_a, pinned_layout_a = _build_image(
        rom_tag=b"SYN_A001",
        boot_seed=0x12,
        stamp_seed=0x22,
        body_seed=0x32,
        stored_vector_sum=0x7C56,
    )
    sibling_b, _ = _build_image(
        rom_tag=b"SYN_B002",
        boot_seed=0x12,
        stamp_seed=0x88,
        body_seed=0x44,
        stored_vector_sum=0x7C56,
    )

    # Stock image A passes strict_stock_prefix=True for both verify and recalculate.
    strict_report = verify_checksums(stock_a, pinned_layout_a, strict_stock_prefix=True)
    assert strict_report.valid is True
    edited_a = bytearray(stock_a)
    edited_a[0x9300] ^= 0x42
    fixed_a = recalculate_checksums(edited_a, pinned_layout_a, strict_stock_prefix=True)
    assert fixed_a[:_PREFIX_END] == stock_a[:_PREFIX_END]
    assert verify_checksums(fixed_a, pinned_layout_a, strict_stock_prefix=True).valid is True

    # Sibling B fails closed when strict_stock_prefix=True is explicitly requested.
    with pytest.raises(ChecksumError, match=r"stock prefix below 0x8200 differs"):
        verify_checksums(sibling_b, pinned_layout_a, strict_stock_prefix=True)
    with pytest.raises(ChecksumError, match=r"stock prefix below 0x8200 differs"):
        recalculate_checksums(sibling_b, pinned_layout_a, strict_stock_prefix=True)

    # Non-vector retained_sum16 declared on build_stock_prefix is retained when prefix matches
    # (preserving recalculate <-> verify in default mode), and fails closed if prefix differs.
    custom_img = bytearray(0x2000)
    for i in range(len(custom_img)):
        custom_img[i] = (i * 5 + 3) & 0xFF
    custom_domains = (
        Sum16DomainDef("custom_low", field=0x0FFE, start=0x0000, end=0x0FFE),
        Sum16DomainDef("app_sum16", field=0x1FFE, start=0x1000, end=0x1FFE),
    )
    raw_custom = ChecksumLayoutDef(
        key="custom_prefix",
        rom_size=0x2000,
        recalculation_order=("custom_low", "app_sum16"),
        sum16_domains=custom_domains,
        runtime32_domains=(),
    )
    closed_custom = bytearray(recalculate_checksums(custom_img, raw_custom, rewrite_low_rom=True))
    closed_custom[0x0FFE:0x1000] = b"\xde\xad"  # mismatch inside prefix
    custom_pinned = replace(
        raw_custom,
        build_stock_prefix=StockPrefixDef(
            end=0x1000,
            sha256=sha256(bytes(closed_custom[:0x1000])).hexdigest(),
            retained_sum16="custom_low",
        ),
    )
    rep_prefix_match = verify_checksums(closed_custom, custom_pinned)
    assert rep_prefix_match.valid is True
    assert next(d for d in rep_prefix_match.domains if d.key == "custom_low").retained is True
    edited_custom = bytearray(closed_custom)
    edited_custom[0x1200] ^= 0x55
    recalc_custom = recalculate_checksums(edited_custom, custom_pinned)
    assert recalc_custom[:0x1000] == bytes(closed_custom[:0x1000])
    assert verify_checksums(recalc_custom, custom_pinned).valid is True

    # Raw audit disables retention even when prefix matches.
    rep_raw_custom = verify_checksums(
        closed_custom, custom_pinned, retain_unrewritable_vector=False
    )
    assert rep_raw_custom.valid is False
    assert [d.key for d in rep_raw_custom.mismatches] == ["custom_low"]

    # Mutating a byte inside [:0x1000] drops custom_low retention in prefix-free mode
    # and raises ChecksumError in strict mode.
    mutated_custom = bytearray(closed_custom)
    mutated_custom[0x0100] ^= 0xFF
    rep_mutated = verify_checksums(mutated_custom, custom_pinned)
    assert rep_mutated.valid is False
    assert [d.key for d in rep_mutated.mismatches] == ["custom_low"]
    with pytest.raises(ChecksumError, match=r"custom_low"):
        recalculate_checksums(mutated_custom, custom_pinned)
    with pytest.raises(ChecksumError, match=r"stock prefix below 0x1000 differs"):
        verify_checksums(mutated_custom, custom_pinned, strict_stock_prefix=True)

    rep_strict = verify_checksums(closed_custom, custom_pinned, strict_stock_prefix=True)
    assert rep_strict.valid is True
    assert next(d for d in rep_strict.domains if d.key == "custom_low").retained is True


def test_boot_sum16_corruption_is_always_rejected_and_never_silently_rewritten() -> None:
    stock, pinned_layout = _build_image(
        rom_tag=b"SYN_A001",
        boot_seed=0x20,
        stamp_seed=0x30,
        body_seed=0x40,
        stored_vector_sum=0x7C56,
    )
    fallback_layout = replace(pinned_layout, build_stock_prefix=None)
    bad_boot = bytearray(stock)
    bad_boot[0x1200] ^= 0xFF

    for layout in (pinned_layout, fallback_layout):
        report = verify_checksums(bad_boot, layout)
        assert report.valid is False
        assert [d.key for d in report.mismatches] == ["boot_sum16"]
        assert next(d for d in report.domains if d.key == "boot_sum16").retained is False

        with pytest.raises(ChecksumError, match=r"boot_sum16"):
            recalculate_checksums(bad_boot, layout)

    # Even if a layout misconfigures retained_sum16="boot_sum16", corruption is still caught
    # (and boot_sum16 is never marked retained, even with matching prefix SHA-256).
    assert pinned_layout.build_stock_prefix is not None
    misconfigured = replace(
        pinned_layout,
        build_stock_prefix=replace(pinned_layout.build_stock_prefix, retained_sum16="boot_sum16"),
    )
    assert [d.key for d in verify_checksums(bad_boot, misconfigured).mismatches] == ["boot_sum16"]
    with pytest.raises(ChecksumError, match=r"stock prefix below 0x8200 differs"):
        verify_checksums(bad_boot, misconfigured, strict_stock_prefix=True)

    misconfigured_exact = replace(
        pinned_layout,
        build_stock_prefix=StockPrefixDef(
            end=_PREFIX_END,
            sha256=sha256(bytes(bad_boot[:_PREFIX_END])).hexdigest(),
            retained_sum16="boot_sum16",
        ),
    )
    assert [
        d.key
        for d in verify_checksums(
            bad_boot, misconfigured_exact, strict_stock_prefix=True
        ).mismatches
    ] == ["boot_sum16"]


def test_vector_sum16_predicate_raw_audit_and_writable_vector_domain() -> None:
    stock, pinned_layout = _build_image(
        rom_tag=b"SYN_A001",
        boot_seed=0x21,
        stamp_seed=0x31,
        body_seed=0x41,
        stored_vector_sum=0x7C56,
    )
    fallback_layout = replace(pinned_layout, build_stock_prefix=None)
    boot_domain = next(d for d in pinned_layout.sum16_domains if d.key == "boot_sum16")
    vec_domain = next(d for d in pinned_layout.sum16_domains if d.key == "vector_sum16")
    app_domain = next(d for d in pinned_layout.sum16_domains if d.key == "sum16_a")

    assert _is_unrewritable_vector_sum16(vec_domain, pinned_layout) is True
    assert _is_unrewritable_vector_sum16(vec_domain, fallback_layout) is True
    assert _is_unrewritable_vector_sum16(boot_domain, pinned_layout) is False
    assert _is_unrewritable_vector_sum16(boot_domain, fallback_layout) is False
    assert _is_unrewritable_vector_sum16(app_domain, pinned_layout) is False

    # Explicit prefix end=0 does not silently fall back to 0x8200.
    zero_prefix_layout = replace(
        pinned_layout,
        build_stock_prefix=StockPrefixDef(
            end=0,
            sha256=sha256(b"").hexdigest(),
            retained_sum16="",
        ),
    )
    assert _is_unrewritable_vector_sum16(vec_domain, zero_prefix_layout) is False

    # Custom prefix end=0x1000 retains vector_sum16 stored inside [0, 0x1000).
    small_vec = Sum16DomainDef("vector_sum16", field=0x0EFE, start=0x0800, end=0x1000)
    small_layout = ChecksumLayoutDef(
        key="small_vec",
        rom_size=0x4000,
        recalculation_order=("vector_sum16", "app"),
        sum16_domains=(
            small_vec,
            Sum16DomainDef("app", field=0x3FFE, start=0x1000, end=0x3FFE),
        ),
        runtime32_domains=(),
        build_stock_prefix=StockPrefixDef(
            end=0x1000,
            sha256=sha256(bytes(0x1000)).hexdigest(),
            retained_sum16="vector_sum16",
        ),
    )
    assert _is_unrewritable_vector_sum16(small_vec, small_layout) is True

    # Raw mathematical audit disables vector_sum16 retention.
    raw_report = verify_checksums(stock, fallback_layout, retain_unrewritable_vector=False)
    assert raw_report.valid is False
    assert [d.key for d in raw_report.mismatches] == ["vector_sum16"]
    assert next(d for d in raw_report.domains if d.key == "vector_sum16").retained is False

    # A writable vector_sum16 at field >= prefix_end is not retained and gets rewritten.
    writable_vec = Sum16DomainDef(
        key="vector_sum16",
        field=_PREFIX_END,
        start=_PREFIX_END + 2,
        end=_ROM_SIZE,
    )
    writable_layout = ChecksumLayoutDef(
        key="writable_vec",
        rom_size=_ROM_SIZE,
        recalculation_order=("boot_sum16", "vector_sum16"),
        sum16_domains=(boot_domain, writable_vec),
        runtime32_domains=(),
    )
    assert _is_unrewritable_vector_sum16(writable_vec, writable_layout) is False
    buf = bytearray(stock)
    buf[_PREFIX_END : _PREFIX_END + 2] = b"\x00\x00"
    assert verify_checksums(buf, writable_layout).valid is False
    fixed = recalculate_checksums(buf, writable_layout)
    assert fixed[:_PREFIX_END] == stock[:_PREFIX_END]
    assert verify_checksums(fixed, writable_layout, retain_unrewritable_vector=False).valid is True


def test_recalculate_rewrite_low_rom_and_immutability_guarantees() -> None:
    stock, pinned_layout = _build_image(
        rom_tag=b"SYN_A001",
        boot_seed=0x22,
        stamp_seed=0x32,
        body_seed=0x42,
        stored_vector_sum=0x7C56,
    )
    fallback_layout = replace(pinned_layout, build_stock_prefix=None)

    # rewrite_low_rom=True closes both boot_sum16 and vector_sum16 mathematically.
    changed = bytearray(stock)
    changed[0x1000] ^= 0x55
    changed[0x6500] ^= 0xAA
    changed[0x9500] ^= 0x11
    fixed = recalculate_checksums(changed, fallback_layout, rewrite_low_rom=True)
    assert verify_checksums(fixed, fallback_layout, retain_unrewritable_vector=False).valid is True
    assert fixed[_BOOT_FIELD : _BOOT_FIELD + 2] != changed[_BOOT_FIELD : _BOOT_FIELD + 2]
    assert fixed[_VECTOR_FIELD : _VECTOR_FIELD + 2] != changed[_VECTOR_FIELD : _VECTOR_FIELD + 2]

    # Combining strict_stock_prefix=True and rewrite_low_rom=True fails closed if prefix mutates.
    with pytest.raises(ChecksumError, match=r"stock prefix below 0x8200 differs"):
        recalculate_checksums(
            stock,
            pinned_layout,
            strict_stock_prefix=True,
            rewrite_low_rom=True,
        )

    # Low-ROM runtime32 fields below prefix_end are never written when rewrite_low_rom=False.
    low_rt_layout = ChecksumLayoutDef(
        key="low_rt_protected",
        rom_size=0x4000,
        recalculation_order=("low_rt", "app_sum16"),
        sum16_domains=(Sum16DomainDef("app_sum16", field=0x3FFE, start=0x1000, end=0x3FFE),),
        runtime32_domains=(
            Runtime32DomainDef(
                key="low_rt",
                xor_field=0x0FF8,
                sum_field=0x0FFC,
                start=0x0000,
                end=0x1000,
                exclusions=frozenset({0x0FF8, 0x0FFC}),
            ),
        ),
        build_stock_prefix=StockPrefixDef(
            end=0x1000,
            sha256=sha256(bytes(0x1000)).hexdigest(),
            retained_sum16="",
        ),
    )
    low_rt_img = bytearray(0x4000)
    low_rt_img[0x0100] = 0xAA
    low_rt_img = bytearray(recalculate_checksums(low_rt_img, low_rt_layout, rewrite_low_rom=True))
    low_rt_img[0x2000] ^= 0x55
    recalc_rt = recalculate_checksums(low_rt_img, low_rt_layout)
    assert recalc_rt[:0x1000] == bytes(low_rt_img[:0x1000])
    assert verify_checksums(recalc_rt, low_rt_layout).valid is True


def test_unrelated_large_layout_without_stock_prefix_remains_unrestricted() -> None:
    # A generic >0x8200 layout without build_stock_prefix or low-ROM boot/vector domains
    # still recalculates fields below 0x8200 normally.
    generic_layout = ChecksumLayoutDef(
        key="generic_large",
        rom_size=0x10000,
        recalculation_order=("header_sum16", "body_sum16"),
        sum16_domains=(
            Sum16DomainDef(
                "header_sum16",
                field=0x0100,
                start=0x0000,
                end=0x1000,
                exclusions=frozenset({0x0100}),
            ),
            Sum16DomainDef(
                "body_sum16",
                field=0xFFFE,
                start=0x1000,
                end=0x10000,
                exclusions=frozenset({0xFFFE}),
            ),
        ),
        runtime32_domains=(),
        build_stock_prefix=None,
    )
    buf = bytearray(0x10000)
    buf[0x0200] = 0x5A
    buf[0x9000] = 0xA5
    closed = recalculate_checksums(buf, generic_layout)
    assert verify_checksums(closed, generic_layout).valid is True
    assert closed[0x0100:0x0102] != b"\x00\x00"


def test_rom_session_saves_exact_code_sibling_via_checksum_core_fallback() -> None:
    stock_a, pinned_layout_a = _build_image(
        rom_tag=b"SYN_A001",
        boot_seed=0x2A,
        stamp_seed=0x3A,
        body_seed=0x4A,
        stored_vector_sum=0x7C56,
    )
    sibling_b, _ = _build_image(
        rom_tag=b"SYN_A001",
        boot_seed=0x2A,
        stamp_seed=0x7F,
        body_seed=0x4A,
        stored_vector_sum=0x7C56,
    )
    assert sibling_b[:_PREFIX_END] != stock_a[:_PREFIX_END]

    tbl = TableDef(
        id="0x9100:Scalar",
        type="1D",
        name="Scalar",
        category="General",
        description="",
        address=0x9100,
        storage_type="uint16",
        endian="big",
        size_x=1,
        size_y=1,
        scaling=ScalingDef(),
    )
    rom_def = RomDefinition(
        rom_id=RomIdDef(
            xmlid="SYN_A001",
            internal_id_address=_ID_OFFSET,
            internal_id_string="SYN_A001",
            file_size=_ROM_SIZE,
        ),
        checksum_layout=pinned_layout_a,
        tables=(tbl,),
    )
    session = RomSession(rom_def, sibling_b)
    initial_report = session.verify_checksums()
    assert initial_report is not None
    assert initial_report.valid is True

    session.write_table_cells(tbl.id, {(0, 0): 1234.0})
    exported = session.export_bytes(recalculate_checksums=True)
    assert exported[:_PREFIX_END] == sibling_b[:_PREFIX_END]
    post_report = verify_checksums(exported, pinned_layout_a)
    assert post_report.valid is True


def test_fallback_prefix_clamps_below_other_low_domains_and_flash_keeps_explicit_prefix() -> None:
    from nulz.flashing.helpers import _verify_writable_image_checksums
    from nulz.rom.checksums import ChecksumRegistry

    # 1. Large layout (>= 0x8200) with boot_sum16 @ 0x0FFE and writable sum16_cal @ 0x4000:
    # stripping build_stock_prefix=None must not freeze sum16_cal @ 0x4000 behind 0x8200.
    boot = Sum16DomainDef("boot_sum16", field=0x0FFE, start=0x0000, end=0x0FFE)
    cal = Sum16DomainDef("sum16_cal", field=0x4000, start=0x1000, end=0x4000)
    base_layout = ChecksumLayoutDef(
        key="clamped_fallback",
        rom_size=_ROM_SIZE,
        recalculation_order=("boot_sum16", "sum16_cal"),
        sum16_domains=(boot, cal),
        runtime32_domains=(),
        build_stock_prefix=None,
    )
    raw = bytearray(_ROM_SIZE)
    raw[0x0100] = 0x11
    raw[0x2000] = 0x22
    closed = bytearray(recalculate_checksums(raw, base_layout, rewrite_low_rom=True))
    closed[0x2000] ^= 0xFF
    recalc_stripped = recalculate_checksums(closed, base_layout)
    assert recalc_stripped[:0x1000] == bytes(closed[:0x1000])
    assert verify_checksums(recalc_stripped, base_layout).valid is True

    # 2. Flash verification fallback to checksum_core preserves explicit build_stock_prefix.end
    # so a writable vector_sum16 above prefix.end (e.g. 0x2000 > 0x1000) is strictly verified.
    writable_vec = Sum16DomainDef("vector_sum16", field=0x2000, start=0x2002, end=_ROM_SIZE)
    explicit_layout = ChecksumLayoutDef(
        key="explicit_prefix_1000",
        rom_size=_ROM_SIZE,
        recalculation_order=("boot_sum16", "vector_sum16"),
        sum16_domains=(boot, writable_vec),
        runtime32_domains=(),
        build_stock_prefix=StockPrefixDef(
            end=0x1000,
            sha256=sha256(bytes(closed[:0x1000])).hexdigest(),
            retained_sum16="",
        ),
    )
    img_explicit = bytearray(recalculate_checksums(closed, explicit_layout, rewrite_low_rom=True))
    img_explicit[0x2000:0x2002] = bytes([img_explicit[0x2000] ^ 0xFF, img_explicit[0x2001]])
    rom_def = RomDefinition(
        rom_id=RomIdDef(
            xmlid="SYN_EXP1",
            internal_id_address=0x2100,
            internal_id_string="SYN_EXP1",
            file_size=_ROM_SIZE,
        ),
        checksum_layout=explicit_layout,
        tables=(),
    )
    ok, report, detail = _verify_writable_image_checksums(
        bytes(img_explicit),
        rom_definition=rom_def,
        checksum_verifier=None,
        checksum_registry=ChecksumRegistry(()),
        provider=None,
        prot_end=0x1000,
    )
    assert ok is False
    assert report is not None
    assert "vector_sum16" in detail
