"""Offscreen Qt smoke tests for docs/assets/demo.gif capture and isolation."""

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


def test_capture_demo_frames_smoke(tmp_path: Path) -> None:
    report = capture_demo_frames(
        CaptureConfig(
            frames_dir=tmp_path / "frames",
            scenes=DEMO_SCENES,
            frames_per_scene_override=1,
        )
    )

    assert len(report.frame_paths) == len(DEMO_SCENES)
    assert [s.name for s in report.scenes] == [s.name for s in DEMO_SCENES]
    assert len(report.frames_sha256) == 64
    for path in report.frame_paths:
        _assert_rich_non_blank_png(path)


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
