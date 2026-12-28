"""Offscreen Qt smoke and pixel-determinism tests for docs/assets/demo.gif capture."""

from __future__ import annotations

from typing import TYPE_CHECKING

from PySide6.QtCore import Qt
from PySide6.QtGui import QImage

from scripts._demo_gif.capture import (
    WIN_HEIGHT,
    WIN_WIDTH,
    CaptureConfig,
    _build_isolated_window,
    _cleanup_window,
    _ensure_qapp,
    capture_demo_frames,
)
from scripts._demo_gif.scenes import DEMO_SCENES

if TYPE_CHECKING:
    from pathlib import Path


def _assert_rich_non_blank_png(path: Path) -> None:
    img = QImage(str(path))
    assert not img.isNull(), f"Failed to load captured PNG: {path}"
    assert img.width() == WIN_WIDTH
    assert img.height() == WIN_HEIGHT

    step_x = max(1, img.width() // 48)
    step_y = max(1, img.height() // 32)
    colors: set[int] = set()
    for y in range(0, img.height(), step_y):
        for x in range(0, img.width(), step_x):
            argb = img.pixel(x, y)
            if (argb >> 24) & 0xFF:
                colors.add(argb)
    assert len(colors) >= 12, f"Captured frame {path.name} has too few colors ({len(colors)})"


def test_capture_demo_frames_all_scenes_isolated_and_deterministic(tmp_path: Path) -> None:
    frames_per_scene = 2
    r1 = capture_demo_frames(
        CaptureConfig(
            frames_dir=tmp_path / "run1",
            scenes=DEMO_SCENES,
            frames_per_scene_override=frames_per_scene,
        )
    )
    r2 = capture_demo_frames(
        CaptureConfig(
            frames_dir=tmp_path / "run2",
            scenes=DEMO_SCENES,
            frames_per_scene_override=frames_per_scene,
        )
    )

    assert len(r1.frame_paths) == len(DEMO_SCENES) * frames_per_scene
    assert [s.name for s in r1.scenes] == [s.name for s in DEMO_SCENES]
    for path in r1.frame_paths:
        _assert_rich_non_blank_png(path)

    assert r1.frames_sha256 == r2.frames_sha256
    assert [s.frame_sha256s for s in r1.scenes] == [s.frame_sha256s for s in r2.scenes]

    full_hashes = {s.name: s.frame_sha256s for s in r1.scenes}
    for scene in DEMO_SCENES:
        single = capture_demo_frames(
            CaptureConfig(
                frames_dir=tmp_path / f"single_{scene.name}",
                scenes=(scene,),
                frames_per_scene_override=frames_per_scene,
            )
        )
        assert len(single.scenes) == 1
        assert single.scenes[0].frame_sha256s == full_hashes[scene.name]


def test_isolated_window_disables_mcp_defs_autoload_and_toast_clear(tmp_path: Path) -> None:
    app = _ensure_qapp()
    win, controller, _clock, _rom_plugin, agent_plugin = _build_isolated_window(
        tmp_path,
        width=WIN_WIDTH,
        height=WIN_HEIGHT,
    )
    try:
        assert controller.settings.definition_sources_configured is True
        assert controller.settings.agent.mcp_auto_start is False
        assert controller.settings.agent.mcp_port == 0
        assert not agent_plugin.server.running
        assert not (tmp_path / "mcp-runtime.json").exists()
        assert not (tmp_path / "mcp_cfg" / "mcp-runtime.json").exists()

        win.toasts.push("Keyed demo toast", toast_key="demo-key")
        win.toasts.push("Transient demo toast")
        assert win.toasts.has_toast("demo-key")
        assert win.toasts.isVisible()

        win.toasts.clear()
        assert not win.toasts.has_toast("demo-key")
        assert not win.toasts.isVisible()
        assert win.toasts._entries == []
        assert win.toasts._interactive_count == 0
        assert win.toasts.testAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
    finally:
        _cleanup_window(app, win)
