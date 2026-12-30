"""Unit tests for ROM session byte-diff caching and controller plugin metadata caching."""

from __future__ import annotations

import struct
import time
from dataclasses import replace as dc_replace
from typing import Any

import pytest

from nulz.controller import DashboardController
from nulz.plugins.api import CanFrameDecoderProvider, PresetProvider
from nulz.plugins.host import PluginHost
from nulz.protocols.base import ProtocolParameter
from nulz.rom.engine import RomSession
from nulz.rom.models import AxisDef, RomDefinition, RomIdDef, TableDef
from nulz.rom.ops import compute_stock_diff_table_count
from nulz.rom.scaling import ScalingDef
from nulz.rom.session_history import _BYTE_DIFF_CHUNK, _count_differing_bytes
from nulz.settings import Settings
from nulz.virtuals import VirtualParam
from nulz.workspace import TabSpec, WidgetSpec, Workspace


def _make_1mb_rom_session() -> tuple[RomSession, TableDef]:
    image = bytearray(1024 * 1024)
    image[0:6] = b"PERF95"
    # Populate 2x2 uint16 table at 0x1000 and 2-point uint16 X axis at 0x2000.
    struct.pack_into(">4H", image, 0x1000, 100, 200, 300, 400)
    struct.pack_into(">2H", image, 0x2000, 1000, 2000)

    sc_main = ScalingDef(name="deg", units="deg", expression="x*0.5", to_raw="x*2")
    sc_alt = ScalingDef(name="raw10", units="raw10", expression="x*1", to_raw="x*1")
    ax_sc_rpm = ScalingDef(name="rpm", units="RPM", expression="x*1", to_raw="x*1")
    ax_sc_krpm = ScalingDef(name="krpm", units="kRPM", expression="x*0.001", to_raw="x*1000")

    x_axis = AxisDef(
        name="Engine Speed",
        kind="rom",
        length=2,
        address=0x2000,
        storage_type="uint16",
        endian="big",
        scaling=ax_sc_rpm,
        static_values=None,
        scalings=(ax_sc_rpm, ax_sc_krpm),
    )
    tbl = TableDef(
        id="ign_main",
        name="Ignition Main",
        category="Ignition",
        description="",
        type="3D",
        address=0x1000,
        storage_type="uint16",
        endian="big",
        size_x=2,
        size_y=2,
        scaling=sc_main,
        scalings=(sc_main, sc_alt),
        x_axis=x_axis,
    )
    rom_def = RomDefinition(
        rom_id=RomIdDef(
            xmlid="PERF95",
            internal_id_address=0,
            internal_id_string="PERF95",
            file_size=len(image),
        ),
        tables=(tbl,),
        checksum_layout=None,
    )
    return RomSession(rom_def, bytes(image)), tbl


def test_count_differing_bytes_exact_across_boundaries_and_byte_values() -> None:
    # Unmodified returns 0.
    stock = bytes(range(256)) * 130  # 33,280 bytes (> 2 * _BYTE_DIFF_CHUNK, non-multiple tail)
    assert len(stock) % _BYTE_DIFF_CHUNK != 0
    work = bytearray(stock)
    assert _count_differing_bytes(work, stock) == 0

    # Mutate boundary indices: start, chunk boundary -1 / 0 / +1, tail end.
    mutated_indices = {
        0,
        1,
        _BYTE_DIFF_CHUNK - 1,
        _BYTE_DIFF_CHUNK,
        _BYTE_DIFF_CHUNK + 1,
        len(stock) - 1,
    }
    for idx in mutated_indices:
        work[idx] ^= 0x01
    assert _count_differing_bytes(work, stock) == len(mutated_indices)

    # Exhaustive byte values (including 0x00, 0x01, 0x7F, 0x80, 0xFE, 0xFF) with zero carry leakage.
    for ref_byte in (0x00, 0x01, 0x7F, 0x80, 0xFE, 0xFF):
        a = bytearray(range(256)) + bytearray([ref_byte, 0xFF, 0x00, 0x80, 0x7F])
        b = bytes([ref_byte] * len(a))
        expected = sum(1 for x, y in zip(a, b, strict=True) if x != y)
        assert _count_differing_bytes(a, b) == expected

    # Length mismatch raises ValueError.
    with pytest.raises(ValueError, match="length mismatch"):
        _count_differing_bytes(bytearray(4), b"\x00" * 5)


def test_modified_byte_count_cached_by_revision_and_fast_on_1mb_rom(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from nulz.rom import session_history

    session, tbl = _make_1mb_rom_session()
    scan_calls = 0
    orig_count = session_history._count_differing_bytes

    def _counting_scan(working: bytearray, stock_bytes: bytes) -> int:
        nonlocal scan_calls
        scan_calls += 1
        return orig_count(working, stock_bytes)

    monkeypatch.setattr(session_history, "_count_differing_bytes", _counting_scan)

    # Unmodified 1 MiB ROM: fast equality path + revision cache.
    t0 = time.perf_counter()
    assert session.modified_byte_count() == 0
    first_clean_ms = (time.perf_counter() - t0) * 1000.0
    assert scan_calls == 1
    assert first_clean_ms < 20.0

    t1 = time.perf_counter()
    for _ in range(100):
        assert session.modified_byte_count() == 0
    repeated_clean_ms = (time.perf_counter() - t1) * 1000.0 / 100.0
    assert scan_calls == 1
    assert repeated_clean_ms < 1.0

    # Cell edit increments revision and recomputes once, then caches.
    assert session.write_table_cells(tbl.id, {(0, 0): 123.5})
    expected_bytes = sum(
        1 for a, b in zip(session.working, session.stock_bytes, strict=True) if a != b
    )
    assert expected_bytes > 0
    assert session.modified_byte_count() == expected_bytes
    assert scan_calls == 2

    t2 = time.perf_counter()
    for _ in range(100):
        assert session.modified_byte_count() == expected_bytes
    repeated_dirty_ms = (time.perf_counter() - t2) * 1000.0 / 100.0
    assert scan_calls == 2
    assert repeated_dirty_ms < 1.0

    # Direct self._revision increments in set_table_scaling() and set_axis_scaling() invalidate key.
    prev_rev = session.revision
    session.set_table_scaling(tbl.id, "raw10")
    assert session.revision == prev_rev + 1
    assert session.modified_byte_count() == expected_bytes
    assert scan_calls == 3

    session.set_axis_scaling(tbl.id, "x", "krpm")
    assert session.revision == prev_rev + 2
    assert session.modified_byte_count() == expected_bytes
    assert scan_calls == 4

    # Undo restores stock bytes and caches 0 at the new revision.
    assert session.undo() is not None
    assert session.modified_byte_count() == 0
    assert scan_calls == 5
    assert session.modified_byte_count() == 0
    assert scan_calls == 5

    # Core compute_stock_diff_table_count() caches axis-only diffs keyed by session.revision.
    assert compute_stock_diff_table_count(session) == 0
    assert session.write_axis_values(tbl.id, "x", {0: 1250.0})
    assert session.total_modified_cells() == 0
    assert compute_stock_diff_table_count(session) == 1
    assert session._stock_diff_table_count_cache == (session.revision, 1)
    assert session.undo() is not None
    assert compute_stock_diff_table_count(session) == 0


class _CountingPresetProvider(PresetProvider):
    def __init__(self, provider_id: str = "test.preset", desc: str = "Preset RPM desc") -> None:
        self.provider_id = provider_id
        self.display_name = provider_id
        self._desc = desc
        self.desc_calls = 0
        self.alias_calls = 0

    def presets(self):
        return ()

    def channel_descriptions(self) -> dict[str, str]:
        self.desc_calls += 1
        return {"engine_rpm": self._desc}

    def channel_aliases(self) -> dict[str, str]:
        self.alias_calls += 1
        return {"test_can_ch": "can_alias_1"}


class _CountingCanDecoder(CanFrameDecoderProvider):
    def __init__(
        self,
        decoder_id: str = "test.can_dec",
        channel_key: str = "test_can_ch",
        label: str = "Test CAN Channel",
    ) -> None:
        self.decoder_id = decoder_id
        self.display_name = decoder_id
        self._channel_key = channel_key
        self._label = label
        self.defs_calls = 0

    def channel_defs(self) -> tuple[ProtocolParameter, ...]:
        self.defs_calls += 1
        return (
            ProtocolParameter(
                key=self._channel_key,
                param_id=self._channel_key,
                label=self._label,
                group="Telemetry",
                unit="kPa",
                digits=1,
                numeric=True,
            ),
        )

    def decode_frame(
        self,
        can_id: int,
        data: bytes,
        *,
        is_extended_id: bool = False,
        timestamp: float = 0.0,
    ) -> dict[str, Any] | None:
        del can_id, data, is_extended_id, timestamp
        return None


def test_sync_workspace_runtime_caches_plugin_metadata_and_tracks_dynamic_changes() -> None:
    host = PluginHost()
    preset = _CountingPresetProvider()
    decoder = _CountingCanDecoder()
    host.presets.register(preset)
    host.can_decoders.register(decoder)

    ctrl = DashboardController(
        plugin_host=host,
        settings=Settings(catalog_source="can_decoder"),
    )
    try:
        # Initial __init__ populated metadata once (not 2-3x per sync).
        init_desc_calls = preset.desc_calls
        init_alias_calls = preset.alias_calls
        init_defs_calls = decoder.defs_calls
        assert init_defs_calls == 1
        assert ctrl.catalog is not None
        spec = ctrl.catalog.get("test_can_ch")
        assert spec is not None
        assert spec.alias == "can_alias_1"

        # Repeated sync_workspace_runtime() / workspace layout commits reuse cached plugin metadata.
        ws_tab_change = Workspace(
            tabs=(
                TabSpec(
                    id="tab-1",
                    name="ROM",
                    widgets=(
                        WidgetSpec(
                            id="w-rom",
                            type="rom3d",
                            title="Map A",
                            ids=(),
                            x=0,
                            y=0,
                            w=14,
                            h=12,
                            options={"table_id": "t1"},
                        ),
                    ),
                ),
            )
        )
        for _ in range(5):
            ctrl.store_settings(workspace=ws_tab_change)
            ctrl.sync_workspace_runtime()

        assert preset.desc_calls == init_desc_calls
        assert preset.alias_calls == init_alias_calls
        assert decoder.defs_calls == init_defs_calls

        # Virtual parameter edits rebuild catalog/virtual_engine without re-querying plugins.
        ws_with_fx = dc_replace(
            ws_tab_change,
            virtuals=(
                VirtualParam(
                    id="vp-double",
                    name="Double CAN",
                    alias="double_can",
                    formula="[test_can_ch] * 2",
                    unit="kPa",
                ),
            ),
        )
        ctrl.store_settings(workspace=ws_with_fx)
        assert ctrl.catalog is not None
        assert ctrl.catalog.get("fx:double_can") is not None
        assert preset.desc_calls == init_desc_calls
        assert preset.alias_calls == init_alias_calls
        assert decoder.defs_calls == init_defs_calls

        # Unit system and channel unit overrides still update catalog without re-querying plugins.
        ctrl.set_unit_system("imperial")
        assert ctrl.catalog is not None
        assert ctrl.catalog.unit_for("test_can_ch") == "psi"
        ctrl.set_channel_unit("test_can_ch", "kPa")
        assert ctrl.catalog.unit_for("test_can_ch") == "kPa"
        assert preset.desc_calls == init_desc_calls
        assert preset.alias_calls == init_alias_calls
        assert decoder.defs_calls == init_defs_calls

        # Adding a timers widget range registers via ensure_timer_ranges() without plugin rebuild.
        ws_with_timer = dc_replace(
            ws_with_fx,
            tabs=(
                TabSpec(
                    id="tab-1",
                    name="Perf",
                    widgets=(
                        WidgetSpec(
                            id="w-timer",
                            type="timers",
                            title="Timers",
                            ids=(),
                            x=0,
                            y=0,
                            w=10,
                            h=8,
                            options={"ranges": [{"from": 60, "to": 120}]},
                        ),
                    ),
                ),
            ),
        )
        ctrl.store_settings(workspace=ws_with_timer)
        assert (60.0, 120.0) in ctrl._timer_ranges
        assert preset.desc_calls == init_desc_calls
        assert preset.alias_calls == init_alias_calls
        assert decoder.defs_calls == init_defs_calls

        # Registering/unregistering a decoder invalidates plugin metadata cache automatically.
        decoder_b = _CountingCanDecoder("test.can_dec_b", "test_can_ch_b", "Test CAN B")
        host.can_decoders.register(decoder_b)
        ctrl.sync_workspace_runtime()
        assert ctrl.catalog is not None
        assert ctrl.catalog.get("test_can_ch_b") is not None
        assert decoder_b.defs_calls == 1

        host.can_decoders.unregister("test.can_dec_b")
        ctrl.sync_workspace_runtime()
        assert ctrl.catalog.get("test_can_ch_b") is None

        # Registering a logparam alias updates catalog resolution immediately.
        host.logparam_aliases.register("P995", "test_can_ch")
        ctrl.sync_workspace_runtime()
        assert ctrl.catalog.resolve_logparam("P995") == "test_can_ch"

        # Explicit plugin reload forces metadata refresh even if provider objects stay the same.
        before_reload_defs = decoder.defs_calls
        ctrl.on_plugins_reloaded()
        assert decoder.defs_calls == before_reload_defs + 1

        # Changing plugin_settings refreshes metadata even if provider instances stay identical.
        before_settings_defs = decoder.defs_calls
        ctrl.store_settings(plugin_settings={"test.plugin": {"pack": "v2"}})
        assert decoder.defs_calls == before_settings_defs + 1

        # In-place telemetry_def replacement on a decoder invalidates cached metadata by identity.
        from nulz.telemetry import TelemetryDef, load_telemetry_def

        def _make_tdef(ch_key: str, ch_label: str) -> TelemetryDef:
            return load_telemetry_def(
                {
                    "schema": "nulz.telemetry.v1",
                    "id": f"test.{ch_key}",
                    "display_name": ch_label,
                    "transport": "can",
                    "byte_order": "big",
                    "base_can_id": "0x6F0",
                    "frames": [
                        {
                            "id": "ecu_0",
                            "group": "ecu_stream",
                            "can_id_offset": 0,
                            "dlc_exact": 8,
                            "signals": [
                                {
                                    "key": ch_key,
                                    "offset": 0,
                                    "width": 1,
                                    "codec": {"kind": "linear", "factor": 1.0},
                                    "channel": {
                                        "label": ch_label,
                                        "unit": "V",
                                        "group": "Telemetry",
                                        "digits": 1,
                                    },
                                }
                            ],
                        }
                    ],
                }
            )

        tdef_v1 = _make_tdef("pack_ch_v1", "Pack V1")
        tdef_v2 = _make_tdef("pack_ch_v2", "Pack V2")

        class _MutableTelemetryDefDecoder(CanFrameDecoderProvider):
            decoder_id = "test.mutable_tdef"
            display_name = "Mutable TelemetryDef Decoder"

            def __init__(self, tdef: TelemetryDef) -> None:
                self.telemetry_def = tdef

            def decode_frame(
                self,
                can_id: int,
                data: bytes,
                *,
                is_extended_id: bool = False,
                timestamp: float = 0.0,
            ) -> dict[str, Any] | None:
                del can_id, data, is_extended_id, timestamp
                return None

        mut_dec = _MutableTelemetryDefDecoder(tdef_v1)
        host.can_decoders.register(mut_dec)
        ctrl.sync_workspace_runtime()
        assert ctrl.catalog is not None
        assert ctrl.catalog.get("pack_ch_v1") is not None
        assert ctrl.catalog.get("pack_ch_v2") is None

        mut_dec.telemetry_def = tdef_v2
        ctrl.sync_workspace_runtime()
        assert ctrl.catalog.get("pack_ch_v1") is None
        assert ctrl.catalog.get("pack_ch_v2") is not None

        # Pre-unload hook clears the plugin metadata cache.
        assert ctrl._plugin_channel_meta_cache is not None
        ctrl._on_plugin_unloading("test.plugin")
        assert ctrl._plugin_channel_meta_cache is None
    finally:
        ctrl.close()
