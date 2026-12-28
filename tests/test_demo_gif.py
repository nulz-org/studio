"""Toolkit-free unit tests for the deterministic docs/assets/demo.gif pipeline."""

from __future__ import annotations

import json
import os
import shutil
import struct
import zlib
from pathlib import Path
from typing import Any

import pytest

from nulz.controller import DashboardController, PumpBudget
from nulz.model import SnapshotRecord
from nulz.plugins import create_plugin_host
from nulz.rom.defs import load_definition_pack
from nulz.rom.engine import RomSession
from nulz.rom.live_tuning import LiveSyncState, LiveTuningManagerProtocol
from scripts import build_demo_gif
from scripts._demo_gif import (
    DEMO_SCENES,
    DemoLiveTuningManager,
    DemoLiveTuningProvider,
    EncodeOptions,
    ManualClock,
    build_demo_chat_turns,
    build_demo_roms,
    build_showcase_workspace,
    collect_png_frames,
    configure_deterministic_qt_env,
    encode_demo_gif,
    inspect_gif,
    resolve_scenes,
    simulate_organic_road_log,
)


def _write_solid_png(path: Path, width: int, height: int, rgb: tuple[int, int, int]) -> None:
    """Write a minimal valid RGB PNG file using stdlib zlib/struct only."""
    r, g, b = rgb
    row = b"\x00" + bytes((r, g, b)) * width
    raw = row * height

    def _chunk(tag: bytes, payload: bytes) -> bytes:
        crc = zlib.crc32(tag + payload) & 0xFFFFFFFF
        return struct.pack(">I", len(payload)) + tag + payload + struct.pack(">I", crc)

    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    data = (
        b"\x89PNG\r\n\x1a\n"
        + _chunk(b"IHDR", ihdr)
        + _chunk(b"IDAT", zlib.compress(raw, level=6))
        + _chunk(b"IEND", b"")
    )
    path.write_bytes(data)


def test_build_demo_roms_universal_and_deterministic(tmp_path: Path) -> None:
    b1 = build_demo_roms(tmp_path / "run1")
    b2 = build_demo_roms(tmp_path / "run2")

    assert b1.pack_path.read_bytes() == b2.pack_path.read_bytes()
    assert b1.stock_path.read_bytes() == b2.stock_path.read_bytes()
    assert b1.stage1_path.read_bytes() == b2.stage1_path.read_bytes()
    assert b1.stock_path.read_bytes() != b1.stage1_path.read_bytes()

    pack = load_definition_pack(b1.pack_path)
    stock = RomSession.open_image(b1.stock_path, pack)
    stage1 = RomSession.open_image(b1.stage1_path, pack)

    assert stage1.definition.rom_id.xmlid == "ECU01"
    assert stage1.definition.live_tuning is not None

    flags_tbl = stage1.table("tbl-feature-flags")
    assert flags_tbl.is_bitwise
    assert flags_tbl.is_multi_address_bitwise
    assert stock.read_bitwise_state("tbl-feature-flags") == {
        "Launch Control Limiter": False,
        "Flat-Foot Shift Cut": False,
        "Closed-Loop Wideband O2": True,
    }
    assert stage1.read_bitwise_state("tbl-feature-flags") == {
        "Launch Control Limiter": True,
        "Flat-Foot Shift Cut": True,
        "Closed-Loop Wideband O2": True,
    }


def test_simulate_organic_road_log_deterministic(tmp_path: Path) -> None:
    p1 = tmp_path / "a.csv"
    p2 = tmp_path / "b.csv"
    m1 = simulate_organic_road_log(p1, peak_torque_nm=294.0, include_0_200=True)
    m2 = simulate_organic_road_log(p2, peak_torque_nm=294.0, include_0_200=True)

    assert p1.read_bytes() == p2.read_bytes()
    assert m1 == m2
    assert {"wot_start", "knock", "peak_power", "wot_end"} <= set(m1)
    assert m1["wot_start"] < m1["knock"] < m1["peak_power"] < m1["wot_end"]


def test_demo_live_tuning_manager_lifecycle(tmp_path: Path) -> None:
    bundle = build_demo_roms(tmp_path)
    pack = load_definition_pack(bundle.pack_path)
    session = RomSession.open_image(bundle.stage1_path, pack)

    provider = DemoLiveTuningProvider()
    assert provider.supports_rom(session.definition)
    mgr = provider.create_manager(session, controller=object())
    assert isinstance(mgr, DemoLiveTuningManager)
    assert isinstance(mgr, LiveTuningManagerProtocol)

    status = mgr.arm()
    assert status.armed is True
    assert mgr.armed is True

    session.write_table_cells("tbl-fuel-main", {(6, 7): 0.82, (7, 8): 0.82}, label="Live edit")
    tbl = session.table("tbl-fuel-main")
    assert mgr.table_state(tbl) == LiveSyncState.SYNCED
    assert len(mgr.status.allocations) == 1
    assert mgr.readback_verify_all() == (True, [])

    kept = mgr.disarm(revert=False, lock_keep_ram=True)
    assert kept.armed is False
    assert kept.locked_keep_ram is True

    reverted = mgr.revert_all()
    assert reverted.allocations == ()
    assert mgr.table_state(tbl) == LiveSyncState.IDLE
    mgr.close()


def test_scenes_clock_workspace_and_cli_parsing() -> None:
    assert resolve_scenes(None) == DEMO_SCENES
    subset = resolve_scenes(["performance-dyno", "rom-calibration", "performance-dyno"])
    assert [s.name for s in subset] == ["performance-dyno", "rom-calibration"]
    with pytest.raises(ValueError, match="Unknown scene"):
        resolve_scenes(["nonexistent-scene"])

    clock = ManualClock(monotonic_start=500.0, wall_start=1_700_000_000.0)
    assert clock.monotonic() == 500.0
    assert clock.advance(0.25) == 500.25
    assert clock.wall_time() == 1_700_000_000.25
    assert clock.strftime("%Y") == "2023"

    ws, tab_ids = build_showcase_workspace(1)
    assert len(ws.tabs) == 4
    assert set(tab_ids) == {"rom", "telemetry", "dyno", "ai_fuel"}
    assert len(build_demo_chat_turns()) == 4

    args = build_demo_gif.build_arg_parser().parse_args(
        ["--scenes", "rom-calibration", "--fps", "8", "--verify-determinism"]
    )
    assert args.scenes == "rom-calibration"
    assert args.fps == 8
    assert args.verify_determinism is True


def test_configure_deterministic_qt_env_forces_offscreen(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("QT_QPA_PLATFORM", "cocoa")
    monkeypatch.setenv("QT_SCALE_FACTOR", "2")
    monkeypatch.setenv("TZ", "America/New_York")
    configure_deterministic_qt_env()
    assert os.environ["QT_QPA_PLATFORM"] == "offscreen"
    assert os.environ["QT_SCALE_FACTOR"] == "1"
    assert os.environ["QT_AUTO_SCREEN_SCALE_FACTOR"] == "0"
    assert os.environ["QT_ENABLE_HIGHDPI_SCALING"] == "0"
    assert os.environ["TZ"] == "UTC"
    assert os.environ["LC_ALL"] == "C.UTF-8"


def test_manual_live_source_activates_without_thread() -> None:
    clock = ManualClock()
    plugin_host = create_plugin_host(include_entry_points=False, plugin_dirs=())
    controller = DashboardController(clock=clock, plugin_host=plugin_host)
    try:
        assert not controller.source_is_active()
        port = controller.start_manual_live_source(
            demo=True,
            source_name="Universal Demo",
            detail="deterministic test",
        )
        assert controller.source_is_active()
        assert controller.worker is None

        now = clock.advance(0.02)
        port(
            SnapshotRecord(
                timestamp=1.0,
                values={"engine_rpm": 4200.0},
                received_monotonic=now,
                decoded=True,
            )
        )
        controller.pump_step(PumpBudget(max_events=64, max_ns=0), now=now)
        assert controller.metric_value("engine_rpm") == 4200.0

        controller.stop_source()
        assert not controller.source_is_active()
    finally:
        controller.close()


def test_verify_determinism_preserves_existing_output_on_mismatch(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    existing_gif = tmp_path / "demo.gif"
    existing_gif.write_bytes(b"original-sentinel-gif")

    def _fake_pass(
        *,
        run_dir: Path,
        hash_seed: str,
        args: Any,
    ) -> tuple[dict[str, Any], Path, Path]:
        del args
        frames = run_dir / "frames"
        frames.mkdir(parents=True, exist_ok=True)
        gif_path = run_dir / "demo.gif"
        gif_path.write_bytes(f"gif-{hash_seed}".encode())
        return (
            {
                "frames_sha256": f"frames-{hash_seed}",
                "gif": {"sha256": f"gif-{hash_seed}", "output_path": str(gif_path)},
                "scenes": [],
            },
            frames,
            gif_path,
        )

    monkeypatch.setattr(build_demo_gif, "_run_isolated_subprocess_pass", _fake_pass)
    with pytest.raises(SystemExit, match="Determinism verification failed"):
        build_demo_gif.main(
            [
                "--output",
                str(existing_gif),
                "--frames-dir",
                str(tmp_path / "frames"),
                "--verify-determinism",
            ]
        )
    assert existing_gif.read_bytes() == b"original-sentinel-gif"


@pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg not available in PATH")
def test_encode_demo_gif_bit_exact_and_from_frames_cli(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    frames_dir = tmp_path / "frames"
    frames_dir.mkdir()
    colors = ((24, 30, 42), (38, 92, 168), (190, 72, 54))
    for idx, rgb in enumerate(colors):
        _write_solid_png(frames_dir / f"frame_{idx:04d}.png", 160, 90, rgb)

    frame_paths = collect_png_frames(frames_dir)
    assert len(frame_paths) == 3

    opts = EncodeOptions(fps=6, width=160, max_colors=64)
    gif1 = tmp_path / "out1.gif"
    gif2 = tmp_path / "out2.gif"
    info1 = encode_demo_gif(frame_paths, gif1, options=opts)
    info2 = encode_demo_gif(frame_paths, gif2, options=opts)

    assert info1["sha256"] == info2["sha256"]
    assert gif1.read_bytes() == gif2.read_bytes()

    # Verify Windows-compatible copyfile fallback when symlink_to raises OSError.
    def _deny_symlink(_self: Path, _target: Path, target_is_directory: bool = False) -> None:
        del target_is_directory
        raise OSError("symlink privilege unavailable")

    monkeypatch.setattr(Path, "symlink_to", _deny_symlink)
    gif_copy = tmp_path / "out_copy.gif"
    info_copy = encode_demo_gif(frame_paths, gif_copy, options=opts)
    assert info_copy["sha256"] == info1["sha256"]
    assert gif_copy.read_bytes() == gif1.read_bytes()

    meta = inspect_gif(gif1)
    assert meta.width == 160
    assert meta.height == 90
    assert meta.frames == 3
    assert meta.duration_seconds > 0.0
    assert meta.sha256 == info1["sha256"]

    with pytest.raises(SystemExit) as exc_scenes:
        build_demo_gif.main(["--from-frames", str(frames_dir), "--scenes", "rom-calibration"])
    assert exc_scenes.value.code == 2

    with pytest.raises(SystemExit) as exc_count:
        build_demo_gif.main(["--from-frames", str(frames_dir), "--frames-per-scene", "2"])
    assert exc_count.value.code == 2

    cli_gif = tmp_path / "cli.gif"
    manifest = tmp_path / "manifest.json"
    rc = build_demo_gif.main(
        [
            "--from-frames",
            str(frames_dir),
            "--output",
            str(cli_gif),
            "--width",
            "160",
            "--max-colors",
            "64",
            "--verify-determinism",
            "--manifest",
            str(manifest),
        ]
    )
    assert rc == 0
    assert cli_gif.read_bytes() == gif1.read_bytes()
    doc = json.loads(manifest.read_text(encoding="utf-8"))
    assert doc["gif"]["sha256"] == info1["sha256"]
    assert doc["gif"]["output_path"] == str(cli_gif)
    assert doc["determinism"] == {"verified": True, "gif_match": True}
