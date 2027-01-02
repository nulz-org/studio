"""Headless Qt and helper tests for RomBuilderDialog vehicle metadata and factory-config UI."""

from __future__ import annotations

import hashlib
import os
from typing import TYPE_CHECKING, Any
from unittest import mock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from nulz_studio_sdk.rom_builder import (
    RomBuilderInspection,
    RomBuilderRegistry,
    RomFactoryConfigFlag,
    RomVehicleMetadata,
)
from nulz_studio_sdk.rom_overlays import RomImageResolution
from nulz_studio_sdk.rom_supersession import RomSupersession
from PySide6.QtCore import QRect

from nulz.qt_ui.rom_builder import RomBuilderDialog
from nulz.qt_ui.rom_builder._dialog_helpers import (
    format_compact_source_context,
    format_source_detail_rows,
    format_superseded_detail_rows,
)
from nulz.qt_ui.rom_builder._source_meta import (
    format_superseded_endpoint_summary,
    format_vehicle_label,
)
from nulz.qt_ui.theme import DARK_THEME, DAY_THEME, apply_theme
from nulz.rom.models import RomDefinition, RomIdDef
from qt_tests._qt_rom_builder_helpers import (
    TAG_CAL_VARIANT,
    TAG_PATCHED_BH,
    TAG_STOCK_ROOMY,
    TAG_SUPERSEDED,
    SyntheticRomBuilderProvider,
    make_synth_image,
)
from qt_tests._qt_workbench_helpers import ensure_qt_app

if TYPE_CHECKING:
    from pathlib import Path


def _rich_flags(
    *,
    transmission: str = "AT",
    drivetrain: str = "4WD",
    cruise: str = "Adaptive Cruise",
    knock: str = "Dual-bank Knock",
    obd: str = "OBD-II",
    extra: tuple[RomFactoryConfigFlag, ...] = (),
) -> tuple[RomFactoryConfigFlag, ...]:
    return (
        RomFactoryConfigFlag(
            key="transmission",
            label="Transmission",
            value=transmission,
            summary=transmission,
            address=0x8A7F,
            raw_value=0x14,
        ),
        RomFactoryConfigFlag(
            key="drivetrain",
            label="Drivetrain",
            value=drivetrain,
            summary=drivetrain,
            address=0x8A77,
            raw_value=0x8C,
        ),
        RomFactoryConfigFlag(
            key="stability_control",
            label="Stability Control",
            value="Enabled",
            enabled=True,
            summary="VDC",
            address=0x8A77,
            raw_value=0x8C,
        ),
        RomFactoryConfigFlag(
            key="cruise",
            label="Cruise",
            value=cruise,
            enabled=cruise != "None",
            summary=cruise if cruise != "None" else "Cruise: None",
            address=0x8A62,
            raw_value=0x03,
        ),
        RomFactoryConfigFlag(
            key="knock_sensor",
            label="Knock Sensor",
            value=knock,
            summary=knock,
            address=0x8A7C,
            raw_value=0x08,
        ),
        RomFactoryConfigFlag(
            key="obd",
            label="OBD",
            value=obd,
            summary=obd,
            address=0x8A42,
            raw_value=0x86,
        ),
        *extra,
    )


class _MetadataRomBuilderProvider(SyntheticRomBuilderProvider):
    """Synthetic provider emitting structured vehicle metadata and decoded factory flags."""

    provider_id = "synth.meta_rom_builder"
    display_name = "Synthetic Metadata ROM Builder"

    def __init__(self, *, fallback_only: bool = False) -> None:
        super().__init__()
        self.fallback_only = fallback_only

    def _inspect_fallback_only(
        self, tag: bytes, image_len: int, base: RomBuilderInspection
    ) -> RomBuilderInspection:
        if tag == TAG_STOCK_ROOMY:
            rid = RomIdDef(
                xmlid="SBLD01",
                internal_id_address=0,
                internal_id_string="SBLD01",
                file_size=image_len,
                make="Acme",
                model="Sedan 350",
                submodel="Sport",
                market="JDM",
                year="2008",
                transmission="5AT",
                memmodel="MCU58",
            )
            return RomBuilderInspection(
                provider_id=self.provider_id,
                supported=True,
                resolution=RomImageResolution(
                    match_kind="known_stock",
                    code_layout_id=base.code_layout_id,
                    checksum_layout_id=base.checksum_layout_id,
                    base_definition=RomDefinition(rid, None, ()),
                    base_xmlid="SBLD01",
                ),
                source_sha256=base.source_sha256,
                image_size=base.image_size,
                rom_id=base.rom_id,
                code_layout_id=base.code_layout_id,
                checksum_layout_id=base.checksum_layout_id,
                features=base.features,
                flash_windows=base.flash_windows,
                ram_windows=base.ram_windows,
            )
        if tag == TAG_CAL_VARIANT:
            donor_rid = RomIdDef(
                xmlid="SBLD01",
                internal_id_address=0,
                internal_id_string="SBLD01",
                file_size=image_len,
                make="Acme",
                model="Donor Touring",
                submodel="3.7L",
                market="JDM",
                year="2010",
                transmission="7AT",
                drivetrain="4WD",
                memmodel="MCU59",
            )
            return RomBuilderInspection(
                provider_id=self.provider_id,
                supported=True,
                resolution=RomImageResolution(
                    match_kind="calibration_variant",
                    code_layout_id=base.code_layout_id,
                    checksum_layout_id=base.checksum_layout_id,
                    base_definition=RomDefinition(donor_rid, None, ()),
                    base_xmlid="SBLD01",
                ),
                source_sha256=base.source_sha256,
                image_size=base.image_size,
                rom_id=base.rom_id,
                code_layout_id=base.code_layout_id,
                checksum_layout_id=base.checksum_layout_id,
                features=base.features,
                flash_windows=base.flash_windows,
                ram_windows=base.ram_windows,
            )
        return base

    def inspect(
        self,
        image: bytes,
        /,
        *,
        resolution: RomImageResolution | None = None,
        base_definition: Any = None,
    ) -> RomBuilderInspection | None:
        base = super().inspect(image, resolution=resolution, base_definition=base_definition)
        if base is None or not base.supported:
            return base
        tag = image[0x10:0x14]
        if self.fallback_only:
            return self._inspect_fallback_only(tag, len(image), base)

        if tag in (TAG_STOCK_ROOMY, TAG_PATCHED_BH):
            vehicle = RomVehicleMetadata(
                make="Acme",
                model="Sedan 370GT",
                trim="Touring",
                year="2009-2011",
                market="JDM",
                engine="3.7L DOHC V6",
                transmission="7AT",
                drivetrain="4WD",
                mcu="MCU59",
            )
            flags = _rich_flags(
                extra=(
                    RomFactoryConfigFlag(
                        key="speed_limiter",
                        label="Speed Limiter",
                        value="Enabled",
                        enabled=True,
                        summary="ASL",
                    ),
                )
            )
            return RomBuilderInspection(
                provider_id=self.provider_id,
                supported=True,
                resolution=base.resolution,
                source_sha256=base.source_sha256,
                image_size=base.image_size,
                rom_id=base.rom_id,
                code_layout_id=base.code_layout_id,
                checksum_layout_id=base.checksum_layout_id,
                features=base.features,
                flash_windows=base.flash_windows,
                ram_windows=base.ram_windows,
                can_rebuild_in_place=base.can_rebuild_in_place,
                patch_format=base.patch_format,
                installed_patch_pack_version=base.installed_patch_pack_version,
                available_patch_pack_version=base.available_patch_pack_version,
                vehicle=vehicle,
                factory_config=flags,
            )

        if tag == TAG_CAL_VARIANT:
            donor_rid = RomIdDef(
                xmlid="SBLD01",
                internal_id_address=0,
                internal_id_string="SBLD01",
                file_size=len(image),
                make="Acme",
                model="Donor Sedan",
                market="JDM",
                year="2010",
                transmission="7AT",
                drivetrain="4WD",
                memmodel="MCU59",
            )
            return RomBuilderInspection(
                provider_id=self.provider_id,
                supported=True,
                resolution=RomImageResolution(
                    match_kind="calibration_variant",
                    code_layout_id=base.code_layout_id,
                    checksum_layout_id=base.checksum_layout_id,
                    base_definition=RomDefinition(donor_rid, None, ()),
                    base_xmlid="SBLD01",
                ),
                source_sha256=base.source_sha256,
                image_size=base.image_size,
                rom_id=base.rom_id,
                code_layout_id=base.code_layout_id,
                checksum_layout_id=base.checksum_layout_id,
                features=base.features,
                flash_windows=base.flash_windows,
                ram_windows=base.ram_windows,
                vehicle=RomVehicleMetadata(
                    family="Acme V6 Coupe / Sedan Platform",
                    engine="3.7L DOHC V6",
                ),
                factory_config=_rich_flags(
                    transmission="6MT",
                    drivetrain="2WD",
                    cruise="Standard Cruise",
                    extra=(
                        RomFactoryConfigFlag(
                            key="rev_match",
                            label="Rev-Match",
                            value="Enabled",
                            enabled=True,
                            summary="Rev-Match",
                        ),
                    ),
                ),
            )

        if tag == TAG_SUPERSEDED:
            src_vehicle = RomVehicleMetadata(
                make="Acme",
                model="Sedan 250GT",
                year="2007",
                market="JDM",
                engine="2.5L DOHC V6",
                transmission="5AT",
                drivetrain="2WD",
                mcu="MCU58",
            )
            tgt_vehicle = RomVehicleMetadata(
                make="Acme",
                model="Sedan 250GT",
                year="2008-2009",
                market="JDM",
                engine="2.5L DOHC V6",
                transmission="5AT",
                drivetrain="2WD",
                mcu="MCU58",
            )
            src_flags = _rich_flags(
                transmission="AT",
                drivetrain="2WD",
                cruise="Standard Cruise",
                knock="Single-bank Knock",
                obd="EOBD",
            )
            tgt_flags = _rich_flags(
                transmission="AT",
                drivetrain="2WD",
                cruise="Standard Cruise",
                knock="Single-bank Knock",
                obd="EOBD",
            )
            return RomBuilderInspection(
                provider_id=self.provider_id,
                supported=True,
                resolution=base.resolution,
                source_sha256=base.source_sha256,
                image_size=base.image_size,
                rom_id=base.rom_id,
                code_layout_id=base.code_layout_id,
                checksum_layout_id=base.checksum_layout_id,
                features=base.features,
                flash_windows=base.flash_windows,
                ram_windows=base.ram_windows,
                supersession=base.supersession,
                requires_target_base_image=base.requires_target_base_image,
                details=base.details,
                vehicle=src_vehicle,
                factory_config=src_flags,
                target_vehicle=tgt_vehicle,
                target_factory_config=tgt_flags,
            )

        return base


def test_helper_formatting_for_stock_variant_fallback_and_superseded() -> None:
    sha = hashlib.sha256(b"demo").hexdigest()
    prov = _MetadataRomBuilderProvider()

    # 1. Known stock with rich metadata and decoded live flags
    stock_insp = prov.inspect(make_synth_image(TAG_STOCK_ROOMY))
    assert stock_insp is not None
    rows = format_source_detail_rows(
        stock_insp, source_bytes_len=512, source_sha256=sha, provider=prov
    )
    row_map = {k: (v, mono) for k, v, mono in rows}
    assert row_map["Vehicle"] == ("Acme Sedan 370GT Touring (2009-2011, JDM)", False)
    assert row_map["Engine / Drivetrain"] == ("3.7L DOHC V6 \u00b7 7AT \u00b7 4WD", False)
    expected_cfg = (
        "AT \u00b7 4WD \u00b7 VDC \u00b7 Adaptive Cruise \u00b7 "
        "Dual-bank Knock \u00b7 OBD-II \u00b7 ASL"
    )
    assert row_map["Factory Config"] == (expected_cfg, False)
    assert row_map["MCU"] == ("MCU59", True)
    keys = [k for k, _, _ in rows]
    assert keys.index("ROM ID") < keys.index("Vehicle") < keys.index("Engine / Drivetrain")
    assert keys.index("Factory Config") < keys.index("Image Match") < keys.index("MCU")

    compact = format_compact_source_context(stock_insp, source_label="stock.bin")
    assert "Acme Sedan 370GT Touring (2009-2011, JDM)" in compact
    assert "3.7L DOHC V6 \u00b7 7AT \u00b7 4WD" in compact
    assert "MCU59" in compact

    # 2. Calibration variant renders Base Family + live decoded transmission/drivetrain, not donor
    cv_insp = prov.inspect(make_synth_image(TAG_CAL_VARIANT))
    assert cv_insp is not None
    cv_rows = {
        k: v
        for k, v, _ in format_source_detail_rows(
            cv_insp, source_bytes_len=512, source_sha256=sha, provider=prov
        )
    }
    assert "Vehicle" not in cv_rows
    assert cv_rows["Base Family"] == "Acme V6 Coupe / Sedan Platform"
    assert cv_rows["Engine / Drivetrain"] == "3.7L DOHC V6 \u00b7 6MT \u00b7 2WD"
    assert "Rev-Match" in cv_rows["Factory Config"]
    assert cv_rows["MCU"] == "MCU59"
    assert "Donor Sedan" not in cv_rows["Base Family"]
    assert "7AT" not in cv_rows["Engine / Drivetrain"]
    assert "4WD" not in cv_rows["Engine / Drivetrain"]

    # 3. Superseded Upgrade includes non-redundant Source & Target summaries and flags mismatches
    sup_insp = prov.inspect(make_synth_image(TAG_SUPERSEDED))
    assert sup_insp is not None
    sup_rows = {k: v for k, v, _ in format_superseded_detail_rows(sup_insp)}
    assert "Acme Sedan 250GT (2007, JDM)" in sup_rows["Source"]
    assert "2.5L DOHC V6 \u00b7 5AT \u00b7 2WD" in sup_rows["Source"]
    assert "2WD \u00b7 2WD" not in sup_rows["Source"]
    assert "5AT \u00b7 AT" not in sup_rows["Source"]
    assert "Single-bank Knock" in sup_rows["Source"]
    assert "Acme Sedan 250GT (2008-2009, JDM)" in sup_rows["Target"]
    assert "EOBD" in sup_rows["Target"]

    # Transmission mismatch between static metadata and live decoded bytes is NOT suppressed.
    mismatch_sup = RomBuilderInspection(
        provider_id=prov.provider_id,
        supported=True,
        rom_id="SBLD01",
        supersession=RomSupersession(source="SBLD01", target="SBLD02"),
        vehicle=RomVehicleMetadata(
            make="Acme", model="Coupe", transmission="6MT", drivetrain="2WD"
        ),
        factory_config=(RomFactoryConfigFlag("transmission", "Transmission", "AT", summary="AT"),),
    )
    mm_rows = {k: v for k, v, _ in format_superseded_detail_rows(mismatch_sup)}
    assert "6MT" in mm_rows["Source"]
    assert "AT" in mm_rows["Source"]

    # 4. Token-boundary matching preserves short trims/markets inside other words.
    assert (
        format_vehicle_label(
            RomVehicleMetadata(make="Acme", model="Sedan 370", trim="S", market="USDM")
        )
        == "Acme Sedan 370 S (USDM)"
    )
    assert (
        format_vehicle_label(
            RomVehicleMetadata(make="Apex", model="Mustang", trim="SE", market="US")
        )
        == "Apex Mustang SE (US)"
    )

    # 5. Superseded endpoint summary with flags-only does not duplicate powertrain flags.
    flags_only = format_superseded_endpoint_summary(
        None,
        (
            RomFactoryConfigFlag("transmission", "Transmission", "6MT"),
            RomFactoryConfigFlag("drivetrain", "Drivetrain", "2WD"),
            RomFactoryConfigFlag("cruise", "Cruise", "Standard"),
        ),
    )
    assert flags_only == "6MT \u00b7 2WD \u00b7 Cruise: Standard"


def test_dialog_renders_known_stock_patched_calibration_variant_and_superseded(
    tmp_path: Path,
) -> None:
    app = ensure_qt_app()
    prov = _MetadataRomBuilderProvider()
    reg = RomBuilderRegistry((prov,))

    # 1. Known stock & Patched ROM Step 1 + Step 2 compact context
    for tag, expect_patched in ((TAG_STOCK_ROOMY, False), (TAG_PATCHED_BH, True)):
        p = tmp_path / f"{tag.decode()}.bin"
        p.write_bytes(make_synth_image(tag))
        dlg = RomBuilderDialog(reg, initial_source_path=p)
        try:
            assert dlg.wait_for_idle()
            details = dlg.source_details_table.text()
            assert "Vehicle: Acme Sedan 370GT Touring (2009-2011, JDM)" in details
            assert "Engine / Drivetrain: 3.7L DOHC V6 \u00b7 7AT \u00b7 4WD" in details
            assert "Factory Config: AT \u00b7 4WD \u00b7 VDC \u00b7 Adaptive Cruise" in details
            assert "MCU: MCU59" in details
            assert dlg.clean_defaults_notice.isHidden() is (not expect_patched)

            assert dlg.go_next_step()
            for _ in range(3):
                app.processEvents()
            ctx = dlg.source_context_label.text()
            assert "Acme Sedan 370GT Touring" in ctx
            assert "MCU59" in ctx
            assert dlg.source_context_label.toolTip() == ctx
            assert dlg.source_context_bar.height() <= 38
        finally:
            dlg.cleanup_signals()
            dlg.close()

    # 2. Calibration Variant Step 1 renders Base Family + live decoded flags
    cal_path = tmp_path / "cal_var_meta.bin"
    cal_path.write_bytes(make_synth_image(TAG_CAL_VARIANT))
    dlg_cv = RomBuilderDialog(reg, initial_source_path=cal_path)
    try:
        assert dlg_cv.wait_for_idle()
        details = dlg_cv.source_details_table.text()
        assert "Base Family: Acme V6 Coupe / Sedan Platform" in details
        assert "Vehicle:" not in details
        assert "Engine / Drivetrain: 3.7L DOHC V6 \u00b7 6MT \u00b7 2WD" in details
        assert "Factory Config: 6MT \u00b7 2WD \u00b7 VDC \u00b7 Standard Cruise" in details
        assert "Rev-Match" in details
        assert "MCU: MCU59" in details
    finally:
        dlg_cv.cleanup_signals()
        dlg_cv.close()

    # 3. Superseded Upgrade settles cleanly on desktop without ~200px bottom bloat
    sup_path = tmp_path / "sup_meta.bin"
    sup_path.write_bytes(make_synth_image(TAG_SUPERSEDED))
    desktop_rect = QRect(0, 0, 1920, 1080)
    with mock.patch(
        "nulz.qt_ui.rom_builder._dialog_geometry.resolve_dialog_available_geometry",
        return_value=desktop_rect,
    ):
        dlg_sup_desk = RomBuilderDialog(reg, initial_source_path=sup_path)
        try:
            dlg_sup_desk.show()
            assert dlg_sup_desk.wait_for_idle()
            for _ in range(4):
                app.processEvents()
            assert 650 <= dlg_sup_desk.height() <= 860
        finally:
            dlg_sup_desk.cleanup_signals()
            dlg_sup_desk.close()

    # 4. Superseded Upgrade renders Source and Target summaries + clamps cleanly on 800x600
    tiny_rect = QRect(0, 0, 800, 600)
    with mock.patch(
        "nulz.qt_ui.rom_builder._dialog_geometry.resolve_dialog_available_geometry",
        return_value=tiny_rect,
    ):
        dlg_sup = RomBuilderDialog(reg, initial_source_path=sup_path)
        try:
            dlg_sup.show()
            assert dlg_sup.wait_for_idle()
            app.processEvents()
            src_txt = dlg_sup.source_details_table.text()
            sup_txt = dlg_sup.superseded_detail_label.text()
            assert "Vehicle: Acme Sedan 250GT (2007, JDM)" in src_txt
            assert "Factory Config: AT \u00b7 2WD \u00b7 VDC" in src_txt
            assert "MCU: MCU58" in src_txt
            assert "Source: Acme Sedan 250GT (2007, JDM)" in sup_txt
            assert "Target: Acme Sedan 250GT (2008-2009, JDM)" in sup_txt
            assert dlg_sup.width() <= 800
            assert dlg_sup.height() <= 600

            for theme_name, tokens in (("dark", DARK_THEME), ("day", DAY_THEME)):
                apply_theme(app, theme_name, ui_scale=1.25)
                dlg_sup.set_theme(tokens)
                app.processEvents()
                pix = dlg_sup.grab()
                assert not pix.isNull()
                assert pix.width() > 300 and pix.height() > 200
        finally:
            apply_theme(app, "dark", ui_scale=1.0)
            dlg_sup.cleanup_signals()
            dlg_sup.close()
    app.processEvents()


def test_dialog_fallback_rom_id_rendering_without_rich_plugin_metadata(tmp_path: Path) -> None:
    app = ensure_qt_app()
    prov = _MetadataRomBuilderProvider(fallback_only=True)
    reg = RomBuilderRegistry((prov,))

    # Known stock fallback from base_definition.rom_id
    stock_path = tmp_path / "fallback_stock.bin"
    stock_path.write_bytes(make_synth_image(TAG_STOCK_ROOMY))
    dlg = RomBuilderDialog(reg, initial_source_path=stock_path)
    try:
        assert dlg.wait_for_idle()
        details = dlg.source_details_table.text()
        assert "Vehicle: Acme Sedan 350 Sport (2008, JDM)" in details
        assert "Engine / Drivetrain: 5AT" in details
        assert "MCU: MCU58" in details
        assert "Factory Config:" not in details
    finally:
        dlg.cleanup_signals()
        dlg.close()

    # Calibration variant fallback from donor base_definition.rom_id never leaks donor model/trim
    cal_path = tmp_path / "fallback_cal.bin"
    cal_path.write_bytes(make_synth_image(TAG_CAL_VARIANT))
    dlg2 = RomBuilderDialog(reg, initial_source_path=cal_path)
    try:
        assert dlg2.wait_for_idle()
        details = dlg2.source_details_table.text()
        assert "Base Family:" not in details
        assert "Donor Touring" not in details
        assert "Vehicle:" not in details
        assert "MCU: MCU59" in details
        assert "Factory Config:" not in details
        assert "7AT" not in details
        assert "4WD" not in details
    finally:
        dlg2.cleanup_signals()
        dlg2.close()
    app.processEvents()
