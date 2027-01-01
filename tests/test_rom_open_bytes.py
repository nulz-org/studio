"""Unit tests for in-memory RomSession.from_bytes() and RomSessionManager.open_bytes()."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Any

import pytest
from nulz_studio_sdk import (
    LiveTuningTableMeta,
    OverlayTableSpec,
    RomDefinitionOverlay,
    RomDefinitionOverlayRegistry,
    RomFeatureInfo,
    RomImageResolution,
    RomImageResolverRegistry,
    RomLiveTuningMeta,
)

from nulz.rom import (
    RomDefinition,
    RomDefinitionPack,
    RomSession,
    RomSessionManager,
    definitions_effectively_equal,
    load_definition_pack,
)
from nulz.rom.checksums import ChecksumRegistry
from nulz.rom.codec import MAX_ROM_IMAGE_BYTES
from tests._supersession_helpers import _build_checksummed_rom, _LayoutChecksumProvider

if TYPE_CHECKING:
    from pathlib import Path

_ROM_SIZE = 512
_PATCH_MARKER_ADDR = 0x1E0
_PATCH_MARKER = b"PAT1"


def _write_stock_pack(tmp_path: Path) -> RomDefinitionPack:
    pack_doc: dict[str, Any] = {
        "schema_version": 1,
        "roms": [
            {
                "rom_id": {
                    "xmlid": "SYNTH_BASE",
                    "internal_id_address": 0,
                    "internal_id_string": "SYNB01",
                    "file_size": _ROM_SIZE,
                    "endian": "big",
                },
                "tables": [
                    {
                        "id": "main_timing",
                        "type": "3D",
                        "name": "Main Timing",
                        "category": "Ignition",
                        "description": "Stock ignition map",
                        "address": 0x0020,
                        "storage_type": "uint8",
                        "endian": "big",
                        "size_x": 2,
                        "size_y": 2,
                        "scaling": {
                            "name": "deg",
                            "units": "deg",
                            "expression": "x",
                            "to_raw": "x",
                            "format": "0",
                        },
                    }
                ],
            }
        ],
    }
    pack_path = tmp_path / "pack.romdef.json"
    pack_path.write_text(json.dumps(pack_doc), encoding="utf-8")
    return load_definition_pack(pack_path)


def _make_rom_bytes(*, internal_id: bytes = b"SYNB01", patched: bool = False) -> bytes:
    buf = bytearray(_ROM_SIZE)
    buf[0 : len(internal_id)] = internal_id
    buf[0x20:0x24] = bytes([10, 12, 14, 16])
    if patched:
        buf[_PATCH_MARKER_ADDR : _PATCH_MARKER_ADDR + 4] = _PATCH_MARKER
        buf[0x120:0x124] = bytes([20, 22, 24, 26])
    return bytes(buf)


def _patch_overlay() -> RomDefinitionOverlay:
    added = OverlayTableSpec.from_dict(
        {
            "id": "alt_timing",
            "type": "3D",
            "name": "Alt Timing Map",
            "category": "Custom Features",
            "description": "Relocated alternate ignition map",
            "address": 0x0120,
            "storage_type": "uint8",
            "endian": "big",
            "size_x": 2,
            "size_y": 2,
            "scaling": {
                "name": "deg",
                "units": "deg",
                "expression": "x",
                "to_raw": "x",
                "format": "0",
            },
        },
        feature_id="map_switch",
        compare_base_table_id="main_timing",
    )
    return RomDefinitionOverlay(
        detected_features=(
            RomFeatureInfo(id="map_switch", label="Map Switching", source="synth-test"),
        ),
        table_renames={"main_timing": "Main Timing (Map 1)"},
        added_tables=(added,),
        live_tuning=RomLiveTuningMeta(
            protocol="synth-lt",
            allowed_windows=((0x0020, 0x0180),),
            capabilities=frozenset({"ram_write"}),
        ),
        table_live_tuning={
            "alt_timing": LiveTuningTableMeta(live_tunable=True, mode="ram_direct"),
        },
    )


class _SynthResolver:
    resolver_id = "synth.resolver"
    display_name = "Synth Resolver"
    priority = 50

    def __init__(self, *, direct_base_def: RomDefinition | None = None) -> None:
        self._direct_base_def = direct_base_def

    def resolve_image(
        self,
        image: bytes,
        /,
        *,
        base_definition: Any = None,
        pack: Any = None,
    ) -> RomImageResolution | None:
        if len(image) != _ROM_SIZE:
            return None
        is_patched = image[_PATCH_MARKER_ADDR : _PATCH_MARKER_ADDR + 4] == _PATCH_MARKER
        is_variant = image[:6] == b"SYNV02"
        if not is_patched and not is_variant:
            return None
        target_base = self._direct_base_def or base_definition
        if target_base is None and pack is not None:
            target_base = pack.by_id("SYNTH_BASE")
        return RomImageResolution(
            match_kind="patched" if is_patched else "calibration_variant",
            code_layout_id="layout_synth_a",
            checksum_layout_id="cs_synth_a",
            base_definition=target_base,
            base_xmlid="SYNTH_BASE",
            resolver_id=self.resolver_id,
        )


class _SynthOverlayProvider:
    provider_id = "synth.overlay"
    display_name = "Synth Overlay"
    priority = 50

    def resolve_overlay(self, image: bytes, base_definition: Any, /) -> RomDefinitionOverlay | None:
        del base_definition
        if image[_PATCH_MARKER_ADDR : _PATCH_MARKER_ADDR + 4] == _PATCH_MARKER:
            return _patch_overlay()
        return None


def test_rom_session_never_saved_defaults_and_dirty_semantics(tmp_path: Path) -> None:
    pack = _write_stock_pack(tmp_path)
    base_def = pack.by_id("SYNTH_BASE")
    assert base_def is not None
    raw = _make_rom_bytes()

    # Existing default constructor behavior is preserved.
    default_sess = RomSession(base_def, raw)
    assert default_sess.never_saved is False
    assert default_sess.suggested_save_path is None
    assert default_sess.is_dirty is False
    assert default_sess._saved_bytes == raw

    # In-memory never_saved session stays dirty without mutating _saved_bytes or stock_bytes.
    suggested = tmp_path / "built_rom.bin"
    mem_sess = RomSession(
        base_def,
        raw,
        never_saved=True,
        suggested_save_path=suggested,
    )
    assert mem_sess.never_saved is True
    assert mem_sess.is_dirty is True
    assert mem_sess.source_path is None
    assert mem_sess.suggested_save_path == suggested
    assert mem_sess._saved_bytes == raw
    assert mem_sess.stock_bytes == raw
    assert mem_sess.modified_byte_count() == 0
    assert mem_sess.modified_table_counts() == {}

    # Editing and undoing back to initial bytes keeps is_dirty=True while never_saved=True.
    assert mem_sess.write_table_cells("main_timing", {(0, 0): 42.0})
    assert mem_sess.modified_byte_count() == 1
    assert mem_sess.undo() is not None
    assert bytes(mem_sess.working) == mem_sess._saved_bytes
    assert mem_sess.never_saved is True
    assert mem_sess.is_dirty is True

    # save() requires a bound source_path; export_file() does not clear never_saved.
    with pytest.raises(ValueError, match="no source path"):
        mem_sess.save()

    exported = tmp_path / "exported_copy.bin"
    mem_sess.export_file(exported)
    assert exported.read_bytes() == raw
    assert mem_sess.never_saved is True
    assert mem_sess.is_dirty is True
    assert mem_sess.source_path is None

    # save_as() binds source_path and clears never_saved / is_dirty.
    saved = mem_sess.save_as(suggested)
    assert saved.resolve() == suggested.resolve()
    assert mem_sess.source_path == suggested.resolve()
    assert mem_sess.never_saved is False
    assert mem_sess.is_dirty is False
    assert mem_sess._saved_bytes == raw

    # After saving, subsequent edits toggle is_dirty normally without restoring never_saved.
    assert mem_sess.write_table_cells("main_timing", {(0, 0): 55.0})
    assert mem_sess.never_saved is False
    assert mem_sess.is_dirty is True
    assert mem_sess.undo() is not None
    assert mem_sess.is_dirty is False


def test_rom_session_mark_saved_and_blank_suggested_path(tmp_path: Path) -> None:
    pack = _write_stock_pack(tmp_path)
    base_def = pack.by_id("SYNTH_BASE")
    assert base_def is not None
    raw = _make_rom_bytes()

    sess = RomSession(base_def, raw, never_saved=True, suggested_save_path="   ")
    assert sess.suggested_save_path is None
    assert sess.never_saved is True
    assert sess.is_dirty is True

    sess.mark_saved()
    assert sess.never_saved is False
    assert sess.is_dirty is False


def test_open_bytes_produces_identical_materialized_overlay_to_disk_open(tmp_path: Path) -> None:
    pack = _write_stock_pack(tmp_path)
    patched = _make_rom_bytes(patched=True)
    disk_path = tmp_path / "patched_disk.bin"
    disk_path.write_bytes(patched)
    suggested_path = tmp_path / "custom_build" / "SYNTH_BASE_custom.bin"

    resolvers = RomImageResolverRegistry((_SynthResolver(),))
    overlays = RomDefinitionOverlayRegistry((_SynthOverlayProvider(),))
    mgr = RomSessionManager(resolver_registry=resolvers, overlay_registry=overlays)

    disk_sid, disk_sess = mgr.open_image(disk_path, pack)
    mem_sid, mem_sess = mgr.open_bytes(patched, pack, suggested_save_path=suggested_path)

    assert disk_sid != mem_sid
    assert definitions_effectively_equal(mem_sess.definition, disk_sess.definition)
    assert mem_sess.base_definition == disk_sess.base_definition
    assert mem_sess.resolution == disk_sess.resolution
    assert mem_sess.overlay == disk_sess.overlay
    assert mem_sess.definition.match_kind == "patched"
    assert mem_sess.definition.code_layout_id == "layout_synth_a"
    assert mem_sess.definition.checksum_layout_id == "cs_synth_a"
    assert mem_sess.definition.table_by_id("alt_timing") is not None
    assert mem_sess.table("main_timing").name == "Main Timing (Map 1)"
    assert mem_sess.read_table_matrix("alt_timing") == disk_sess.read_table_matrix("alt_timing")

    # Disk session starts clean; in-memory open_bytes session starts never_saved + dirty.
    assert disk_sess.never_saved is False
    assert disk_sess.is_dirty is False
    assert mem_sess.never_saved is True
    assert mem_sess.is_dirty is True
    assert mem_sess.source_path is None
    assert mem_sess.suggested_save_path == suggested_path
    assert mgr.entry(mem_sid).label == "SYNTH_BASE_custom.bin"
    assert mgr.entry(mem_sid).display_title().endswith(" *")
    assert [e.session_id for e in mgr.dirty_sessions()] == [mem_sid]

    # Unsaved in-memory session does not falsely collide with on-disk path lookup.
    assert mgr.find_by_path(disk_path) is mgr.entry(disk_sid)
    assert mgr.find_path_conflicts(suggested_path) == ()

    # Saving via manager.save_session_as clears never_saved and dirty state.
    suggested_path.parent.mkdir(parents=True, exist_ok=True)
    save_res = mgr.save_session_as(mem_sid, suggested_path)
    assert save_res.path.resolve() == suggested_path.resolve()
    assert mem_sess.never_saved is False
    assert mem_sess.is_dirty is False
    assert mgr.dirty_sessions() == ()


def test_open_bytes_checksum_recalculation_and_rebind_preserve_in_memory_state(
    tmp_path: Path,
) -> None:
    img, _layout, rom_def = _build_checksummed_rom(
        rom_id="ECU_MEM", prefix_fill=0x11, body_fill=0x22
    )
    pack = RomDefinitionPack(schema_version=1, source_path=None, roms=(rom_def,))
    cs_registry = ChecksumRegistry((_LayoutChecksumProvider(),))
    mgr = RomSessionManager(checksum_registry=cs_registry)

    suggested = tmp_path / "ECU_MEM_built.bin"
    sid, sess = mgr.open_bytes(img, pack, suggested_save_path=suggested)
    assert sess.has_checksum_provider is True
    assert sess.never_saved is True
    assert sess.is_dirty is True

    # Hot rebinding preserves never_saved, is_dirty, and suggested_save_path.
    assert mgr.rebind_definitions(pack, checksum_registry=cs_registry) == 1
    assert sess.never_saved is True
    assert sess.is_dirty is True
    assert sess.suggested_save_path == suggested

    # Saving recalculates checksums, clears never_saved, and passes verification.
    out_path = tmp_path / "ECU_MEM_saved.bin"
    mgr.save_session_as(sid, out_path)
    assert sess.never_saved is False
    assert sess.is_dirty is False
    rep = sess.verify_checksums()
    assert rep is not None
    assert rep.valid is True


def test_from_bytes_and_open_bytes_edge_cases(tmp_path: Path) -> None:
    pack = _write_stock_pack(tmp_path)
    base_def = pack.by_id("SYNTH_BASE")
    assert base_def is not None

    # Oversized payload is rejected.
    with pytest.raises(ValueError, match="exceeds size limit"):
        RomSession.from_bytes(b"\x00" * (MAX_ROM_IMAGE_BYTES + 1), pack)

    # Unknown payload raises descriptive error including suggested filename or default label.
    with pytest.raises(ValueError, match="unknown_build.bin"):
        RomSession.from_bytes(
            b"\x00" * _ROM_SIZE,
            pack,
            suggested_save_path=tmp_path / "unknown_build.bin",
        )
    with pytest.raises(ValueError, match="in-memory ROM image"):
        RomSession.from_bytes(b"\x00" * _ROM_SIZE, None)

    # Explicit definition mismatch records ID mismatch warning just like open_image().
    variant_bytes = _make_rom_bytes(internal_id=b"SYNV02")
    sess_warn = RomSession.from_bytes(variant_bytes, pack, definition=base_def)
    assert any("ROM ID mismatch" in w for w in sess_warn.warnings)
    assert sess_warn.never_saved is True

    # Resolver returning base_definition directly works even when pack is None.
    resolvers = RomImageResolverRegistry((_SynthResolver(direct_base_def=base_def),))
    overlays = RomDefinitionOverlayRegistry((_SynthOverlayProvider(),))
    mgr = RomSessionManager(resolver_registry=resolvers, overlay_registry=overlays)
    sid1, sess1 = mgr.open_bytes(_make_rom_bytes(patched=True), None)
    sid2, sess2 = mgr.open_bytes(_make_rom_bytes(patched=True), None, label="Custom Build")
    assert sess1.definition.match_kind == "patched"
    assert mgr.entry(sid1).label == "SYNTH_BASE"
    assert mgr.entry(sid2).label == "Custom Build"
    assert sess2.never_saved is True
