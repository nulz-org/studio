"""Toolkit-free unit tests for Windows onboarding defaults, settings, and def shadowing."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING

from nulz import cli
from nulz import settings as dashboard_settings
from nulz.rom.checksums import ChecksumRegistry, ChecksumReport
from nulz.rom.def_manager import DefinitionManager, DefinitionSourceEntry
from nulz.rom.engine import RomSession
from nulz.rom.models import RomDefinition, RomIdDef

if TYPE_CHECKING:
    from pathlib import Path


def test_cli_windows_default_adapter_does_not_default_to_pcan() -> None:
    win_plan = cli.parse_cli(["--no-log-file"], platform="win32")
    assert isinstance(win_plan, cli.LaunchDashboard)
    assert win_plan.transport == ""
    assert win_plan.channel == ""
    assert win_plan.transport_explicit is False
    assert win_plan.channel_explicit is False

    win_explicit_pcan = cli.parse_cli(
        ["--no-log-file", "--transport", "python-can"], platform="win32"
    )
    assert isinstance(win_explicit_pcan, cli.LaunchDashboard)
    assert win_explicit_pcan.transport == "python-can"
    assert win_explicit_pcan.channel == "PCAN_USBBUS1"
    assert win_explicit_pcan.transport_explicit is True

    win_explicit_j2534 = cli.parse_cli(["--no-log-file", "--transport", "j2534"], platform="win32")
    assert isinstance(win_explicit_j2534, cli.LaunchDashboard)
    assert win_explicit_j2534.transport == "j2534"
    assert win_explicit_j2534.channel == ""

    win_explicit_channel = cli.parse_cli(
        ["--no-log-file", "--channel", "PCAN_USBBUS1"], platform="win32"
    )
    assert isinstance(win_explicit_channel, cli.LaunchDashboard)
    assert win_explicit_channel.transport == "python-can"
    assert win_explicit_channel.channel == "PCAN_USBBUS1"
    assert win_explicit_channel.transport_explicit is False
    assert win_explicit_channel.channel_explicit is True

    for unix_platform in ("darwin", "linux"):
        unix_plan = cli.parse_cli(["--no-log-file"], platform=unix_platform)
        assert isinstance(unix_plan, cli.LaunchDashboard)
        assert unix_plan.transport == "python-can"
        assert unix_plan.channel == "PCAN_USBBUS1"


def test_settings_round_trip_definition_plugin_priority_and_catalog_hint(tmp_path: Path) -> None:
    settings_path = tmp_path / "settings.json"
    out = dashboard_settings.Settings(
        definition_plugin_priority=0,
        plugin_catalog_hint_dismissed=True,
    )
    dashboard_settings.save(settings_path, out)
    loaded = dashboard_settings.load(settings_path)
    assert loaded.definition_plugin_priority == 0
    assert loaded.plugin_catalog_hint_dismissed is True

    # Invalid / boolean / out-of-range values normalize safely.
    normalized_bool = dashboard_settings.normalize({"definition_plugin_priority": True})
    assert normalized_bool.definition_plugin_priority is None
    normalized_neg = dashboard_settings.normalize({"definition_plugin_priority": -5})
    assert normalized_neg.definition_plugin_priority == 0
    normalized_high = dashboard_settings.normalize({"definition_plugin_priority": 9999})
    assert normalized_high.definition_plugin_priority == dashboard_settings.MAX_DEFINITION_SOURCES


def test_definition_manager_reports_shadowed_rom_counts_and_native_cs_precedence(
    tmp_path: Path,
) -> None:
    native_with_cs = tmp_path / "native_with_cs.json"
    native_with_cs.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "roms": [
                    {
                        "rom_id": {
                            "xmlid": "SHARED1",
                            "internal_id_address": 0,
                            "internal_id_string": "SHRD",
                            "file_size": 64,
                        },
                        "checksum_layout": {
                            "key": "syn-cs",
                            "rom_size": 64,
                            "recalculation_order": ["main_sum16"],
                            "sum16_domains": [
                                {"key": "main_sum16", "field": 62, "start": 0, "end": 62}
                            ],
                            "runtime32_domains": [],
                        },
                        "tables": [],
                    },
                    {
                        "rom_id": {
                            "xmlid": "NATIVE_RENAMED",
                            "internal_id_address": 0,
                            "internal_id_string": "RNMD",
                            "file_size": 64,
                        },
                        "checksum_layout": {
                            "key": "syn-cs-2",
                            "rom_size": 64,
                            "recalculation_order": ["main_sum16"],
                            "sum16_domains": [
                                {"key": "main_sum16", "field": 62, "start": 0, "end": 62}
                            ],
                            "runtime32_domains": [],
                        },
                        "tables": [],
                    },
                ],
            }
        ),
        encoding="utf-8",
    )
    native_no_cs = tmp_path / "native_no_cs.json"
    native_no_cs.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "roms": [
                    {
                        "rom_id": {
                            "xmlid": "SHARED1",
                            "internal_id_address": 0,
                            "internal_id_string": "SHRD",
                            "file_size": 64,
                        },
                        "tables": [],
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    fallback_xml = tmp_path / "fallback.xml"
    fallback_xml.write_text(
        """<roms>
          <rom>
            <romid>
              <xmlid>SHARED1</xmlid>
              <internalidaddress>0000</internalidaddress>
              <internalidstring>SHRD</internalidstring>
              <filesize>64</filesize>
              <endian>big</endian>
            </romid>
          </rom>
          <rom>
            <romid>
              <xmlid>XML_RENAMED</xmlid>
              <internalidaddress>0000</internalidaddress>
              <internalidstring>RNMD</internalidstring>
              <filesize>64</filesize>
              <endian>big</endian>
            </romid>
          </rom>
          <rom>
            <romid>
              <xmlid>XMLONLY</xmlid>
              <internalidaddress>0000</internalidaddress>
              <internalidstring>XMLO</internalidstring>
              <filesize>64</filesize>
              <endian>big</endian>
            </romid>
          </rom>
        </roms>""",
        encoding="utf-8",
    )

    # 1) Even when fallback XML is listed first, native nulz-json with checksums wins for both
    # same-xmlid (SHARED1) and different-xmlid same-binary-identity (RNMD) ROMs.
    mgr_xml_first = DefinitionManager(
        [
            DefinitionSourceEntry(str(fallback_xml), enabled=True),
            DefinitionSourceEntry(str(native_with_cs), enabled=True),
        ]
    )
    pack, statuses = mgr_xml_first.load_all()
    assert len(statuses) == 2
    assert statuses[0].loaded is True
    assert statuses[0].rom_count == 3
    assert statuses[0].shadowed_rom_count == 2
    assert statuses[1].loaded is True
    assert statuses[1].shadowed_rom_count == 0
    shared = pack.by_id("SHARED1")
    assert shared is not None
    assert shared.format_id == "nulz-json"
    assert pack.by_id("XMLONLY") is not None
    rnmd_img = bytearray(64)
    rnmd_img[0:4] = b"RNMD"
    matched_rnmd = mgr_xml_first.match_image(rnmd_img)
    assert matched_rnmd is not None
    assert matched_rnmd.rom_id.xmlid == "NATIVE_RENAMED"
    assert matched_rnmd.format_id == "nulz-json"
    assert pack.by_id("XML_RENAMED") is not None

    # 2) Without checksum support on the native pack, strict source priority order applies.
    mgr_no_cs = DefinitionManager(
        [
            DefinitionSourceEntry(str(fallback_xml), enabled=True),
            DefinitionSourceEntry(str(native_no_cs), enabled=True),
        ]
    )
    pack_no_cs, statuses_no_cs = mgr_no_cs.load_all()
    shared_no_cs = pack_no_cs.by_id("SHARED1")
    assert shared_no_cs is not None
    assert shared_no_cs.format_id == "romraider-xml"
    assert statuses_no_cs[0].shadowed_rom_count == 0
    assert statuses_no_cs[1].shadowed_rom_count == 1

    # 3) An XML checksum provider must NOT block native nulz-json promotion in auto mode,
    # while explicit manual order (prefer_native_with_checksum=False) honors XML first.
    class _XmlCsProvider:
        provider_id = "test.xml.cs"
        display_name = "Test XML Checksum"
        aliases: tuple[str, ...] = ()

        def can_handle(self, definition: RomDefinition) -> bool:
            return definition.format_id == "romraider-xml"

        def verify(self, image: bytes | bytearray, definition: RomDefinition) -> ChecksumReport:
            del image, definition
            return ChecksumReport(layout_key="test-xml", domains=())

        def recalculate(self, image: bytes | bytearray, definition: RomDefinition) -> bytes:
            del definition
            return bytes(image)

    xml_cs_reg = ChecksumRegistry((_XmlCsProvider(),))
    mgr_auto_xml_cs = DefinitionManager(
        [
            DefinitionSourceEntry(str(fallback_xml), enabled=True),
            DefinitionSourceEntry(str(native_with_cs), enabled=True),
        ],
        checksum_registry=xml_cs_reg,
    )
    pack_auto, statuses_auto = mgr_auto_xml_cs.load_all()
    shared_auto = pack_auto.by_id("SHARED1")
    assert shared_auto is not None
    assert shared_auto.format_id == "nulz-json"
    assert statuses_auto[0].shadowed_rom_count == 2
    assert statuses_auto[0].shadowed_rom_count <= statuses_auto[0].rom_count

    mgr_manual = DefinitionManager(
        [
            DefinitionSourceEntry(str(fallback_xml), enabled=True),
            DefinitionSourceEntry(str(native_with_cs), enabled=True),
        ],
        checksum_registry=xml_cs_reg,
        prefer_native_with_checksum=False,
    )
    pack_manual, _statuses_manual = mgr_manual.load_all()
    shared_manual = pack_manual.by_id("SHARED1")
    assert shared_manual is not None
    assert shared_manual.format_id == "romraider-xml"

    # 4) Reverse order (native first, fallback XML second) counts id_key shadowing cleanly.
    mgr_rev = DefinitionManager(
        [
            DefinitionSourceEntry(str(native_with_cs), enabled=True),
            DefinitionSourceEntry(str(fallback_xml), enabled=True),
        ]
    )
    _pack_rev, statuses_rev = mgr_rev.load_all()
    assert statuses_rev[0].shadowed_rom_count == 0
    assert statuses_rev[1].shadowed_rom_count == 2


def test_manual_override_warning_clarifies_save_vs_flash() -> None:
    defn = RomDefinition(
        rom_id=RomIdDef(
            xmlid="WARNROM",
            internal_id_address=0,
            internal_id_string="WARN",
            file_size=64,
        ),
        checksum_layout=None,
        tables=(),
        format_id="romraider-xml",
    )
    sess = RomSession(defn, bytes(64), checksum_registry=ChecksumRegistry(()))
    assert any("manual-override" in w.lower() for w in sess.warnings)
    assert any("ecu flashing remains blocked" in w.lower() for w in sess.warnings)
