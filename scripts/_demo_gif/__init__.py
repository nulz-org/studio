"""Deterministic offscreen demo GIF generator package for nulz studio."""

from __future__ import annotations

from scripts._demo_gif.encoder import (
    DEFAULT_FPS,
    DEFAULT_MAX_COLORS,
    DEFAULT_WIDTH,
    EncodeOptions,
    GifMetadata,
    collect_png_frames,
    encode_demo_gif,
    inspect_gif,
)
from scripts._demo_gif.live_tuning import DemoLiveTuningManager, DemoLiveTuningProvider
from scripts._demo_gif.road_log import simulate_organic_road_log
from scripts._demo_gif.roms import DemoRomBundle, build_demo_roms
from scripts._demo_gif.scenes import (
    DEMO_SCENES,
    SCENE_BY_NAME,
    DemoSceneSpec,
    LiveTuningSceneState,
    ManualClock,
    build_demo_chat_turns,
    build_showcase_workspace,
    configure_deterministic_qt_env,
    resolve_scenes,
)

__all__ = [
    "DEFAULT_FPS",
    "DEFAULT_MAX_COLORS",
    "DEFAULT_WIDTH",
    "DEMO_SCENES",
    "SCENE_BY_NAME",
    "DemoLiveTuningManager",
    "DemoLiveTuningProvider",
    "DemoRomBundle",
    "DemoSceneSpec",
    "EncodeOptions",
    "GifMetadata",
    "LiveTuningSceneState",
    "ManualClock",
    "build_demo_chat_turns",
    "build_demo_roms",
    "build_showcase_workspace",
    "collect_png_frames",
    "configure_deterministic_qt_env",
    "encode_demo_gif",
    "inspect_gif",
    "resolve_scenes",
    "simulate_organic_road_log",
]
