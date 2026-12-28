"""Deterministic offscreen Qt frame capture for nulz studio demo GIF."""

from __future__ import annotations

import contextlib
import gc
import hashlib
import shutil
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from PySide6.QtCore import QCoreApplication, QEvent
from PySide6.QtWidgets import QApplication, QTreeWidget

from nulz import cli
from nulz import settings as dashboard_settings
from nulz.controller import DashboardController, PumpBudget
from nulz.model import DemoGenerator, SnapshotRecord
from nulz.plugins import create_plugin_host
from nulz.qt_ui.agent import AGENT_DOCK_ID, AgentWorkbenchPlugin, install_agent_plugin
from nulz.qt_ui.rom import ROM_DOCK_ID, RomWorkbenchPlugin, install_rom_plugin
from nulz.qt_ui.rom.card_3d import Rom3DWidgetCard
from nulz.qt_ui.services import DefaultPluginCatalogService, WorkbenchServices
from nulz.qt_ui.shell import DashboardMainWindow
from nulz.qt_ui.widgets import RoadDynoWidgetCard
from nulz.replay import load_timeline
from scripts._demo_gif.live_tuning import DemoLiveTuningProvider
from scripts._demo_gif.road_log import simulate_organic_road_log
from scripts._demo_gif.roms import DemoRomBundle, build_demo_roms
from scripts._demo_gif.scenes import (
    DEMO_SCENES,
    DemoSceneSpec,
    LiveTuningSceneState,
    ManualClock,
    build_demo_chat_turns,
    build_showcase_workspace,
)

if TYPE_CHECKING:
    from nulz.inbox import ProducerPort

SIDEBAR_WIDTH = 320
WIN_WIDTH = 1728
WIN_HEIGHT = 972
LIVE_TICK_DT_S = 0.02
LIVE_TICKS_PER_FRAME = 8
REPLAY_CLOCK_STEP_S = 0.25


@dataclass(frozen=True, slots=True)
class CaptureConfig:
    """Deterministic offscreen frame capture parameters."""

    frames_dir: Path
    scenes: tuple[DemoSceneSpec, ...] = DEMO_SCENES
    frames_per_scene_override: int | None = None
    width: int = WIN_WIDTH
    height: int = WIN_HEIGHT


@dataclass(frozen=True, slots=True)
class SceneCaptureSummary:
    """Per-scene capture metadata and frame hashes."""

    name: str
    mode: str
    frame_count: int
    start_index: int
    frame_sha256s: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class CaptureReport:
    """Complete deterministic capture report."""

    frames_dir: Path
    frame_paths: tuple[Path, ...]
    scenes: tuple[SceneCaptureSummary, ...]
    frames_sha256: str


@dataclass(frozen=True, slots=True)
class _ReplayFixtures:
    stock_csv: Path
    stage1_csv: Path
    stock_marks: dict[str, float]
    stage1_marks: dict[str, float]


@dataclass(slots=True)
class _SceneRuntime:
    app: QApplication
    win: DashboardMainWindow
    controller: DashboardController
    clock: ManualClock
    rom_plugin: RomWorkbenchPlugin
    agent_plugin: AgentWorkbenchPlugin
    tab_ids: dict[str, str]


def _ensure_qapp() -> QApplication:
    existing = QApplication.instance()
    if isinstance(existing, QApplication):
        return existing
    return QApplication(["nulz-demo-gif"])


def _flush_qt_events(app: QApplication, *, passes: int = 3) -> None:
    for _ in range(passes):
        QCoreApplication.sendPostedEvents(None, 0)
        app.processEvents()


def _disable_background_timers(win: DashboardMainWindow) -> None:
    for attr in (
        "_pump_timer",
        "_paint_timer",
        "_bg_update_timer",
        "_periodic_update_timer",
        "_scroll_refresh_timer",
    ):
        timer = getattr(win, attr, None)
        if timer is not None and hasattr(timer, "stop"):
            timer.stop()


def _expand_all_trees(win: DashboardMainWindow) -> None:
    for tree in win.findChildren(QTreeWidget):
        tree.expandAll()


def _find_card_by_id(win: DashboardMainWindow, widget_id: str) -> Rom3DWidgetCard | None:
    for card in win.findChildren(Rom3DWidgetCard):
        if card.spec.id == widget_id:
            return card
    return None


def _render_and_grab(
    app: QApplication,
    win: DashboardMainWindow,
    dest: Path,
    *,
    refresh_channels: bool = False,
) -> str:
    if refresh_channels:
        win.channel_dock.refresh_values(win.controller)
    win._paint_tick()  # noqa: SLF001
    win.toasts.clear()
    _flush_qt_events(app, passes=3)
    pixmap = win.grab()
    if not pixmap.save(str(dest), "PNG"):
        raise RuntimeError(f"Failed to save frame PNG to {dest}")
    return hashlib.sha256(dest.read_bytes()).hexdigest()


def _show_only_dock(
    app: QApplication,
    win: DashboardMainWindow,
    active_dock_id: str,
) -> None:
    for did in (ROM_DOCK_ID, "channels", AGENT_DOCK_ID):
        if did != active_dock_id:
            win.dock_host.set_dock_visible(did, visible=False)
    win.dock_host.set_dock_pinned(active_dock_id, pinned=True)
    win.dock_host.set_dock_width(active_dock_id, SIDEBAR_WIDTH)
    win.dock_host.set_dock_visible(active_dock_id, visible=True)
    win.dock_host.set_dock_width(active_dock_id, SIDEBAR_WIDTH)
    _expand_all_trees(win)
    _flush_qt_events(app, passes=2)


def _setup_3d_surface(
    win: DashboardMainWindow,
    widget_id: str,
    *,
    yaw: float,
    pitch: float,
    zoom: float,
) -> Rom3DWidgetCard | None:
    card = _find_card_by_id(win, widget_id)
    if card is not None:
        if not card.surface_btn.isChecked():
            card.surface_btn.setChecked(True)
        card.surface_canvas.set_projection("persp")
        card.surface_canvas.set_camera(yaw=yaw, pitch=pitch, zoom=zoom)
    return card


def _seed_ai_chat(agent_plugin: AgentWorkbenchPlugin) -> None:
    dock = agent_plugin.chat_dock
    for msg in build_demo_chat_turns():
        dock._append_message(msg)  # noqa: SLF001
    dock.onboarding_card.hide()
    dock.engine_badge_btn.setText("Local CLI · MCP Ready")


def _drain_controller_sync(controller: DashboardController, clock: ManualClock) -> None:
    budget = PumpBudget(max_events=512, max_replay_items=4096, max_ns=0)
    for _ in range(128):
        result = controller.pump_step(budget, now=clock.monotonic())
        if not result.more_work and not controller.replay_seeking:
            break


def _start_deterministic_live_feed(
    win: DashboardMainWindow,
    controller: DashboardController,
    clock: ManualClock,
) -> tuple[ProducerPort, DemoGenerator]:
    port = controller.start_manual_live_source(
        demo=True,
        source_name="Universal Demo",
        detail="universal semantic demo",
    )
    win._demo = True  # noqa: SLF001
    _drain_controller_sync(controller, clock)
    return port, DemoGenerator()


def _advance_live_ticks(  # noqa: PLR0913
    controller: DashboardController,
    clock: ManualClock,
    port: ProducerPort,
    generator: DemoGenerator,
    *,
    tick_count: int,
    elapsed_start: float,
) -> float:
    elapsed = elapsed_start
    for _ in range(tick_count):
        now = clock.advance(LIVE_TICK_DT_S)
        values = generator.sample(elapsed, catalog=controller.catalog)
        port(
            SnapshotRecord(
                timestamp=elapsed,
                values=values,
                received_monotonic=now,
                decoded=True,
            )
        )
        _drain_controller_sync(controller, clock)
        elapsed += LIVE_TICK_DT_S
    return elapsed


def _apply_demo_live_ram_edits(
    rom_plugin: RomWorkbenchPlugin,
    state: LiveTuningSceneState,
) -> None:
    """Configure per-scene Live Tuning RAM overlay state deterministically."""
    if state == "off":
        return
    session = rom_plugin.session
    if session is None:
        return
    rom_plugin.arm_live_tuning(interactive=False)
    ign_updates = {(row, 8): session.read_cell("tbl-ign-main", row, 8) - 0.5 for row in (7, 8)}
    session.write_table_cells(
        "tbl-ign-main",
        ign_updates,
        label="Live RAM knock trim (-0.5 deg)",
    )
    fuel_updates = {
        (row, col): round(session.read_cell("tbl-fuel-main", row, col) - 0.02, 3)
        for row in (6, 7, 8)
        for col in (7, 8)
    }
    session.write_table_cells(
        "tbl-fuel-main",
        fuel_updates,
        label="Live RAM WOT lambda enrichment (-0.02 lambda)",
    )
    rom_plugin.set_compare_view("current")
    if state == "disarmed_keep_ram":
        rom_plugin.disarm_live_tuning(revert=False, interactive=False)
    rom_plugin._refresh_live_tuning_ui()  # noqa: SLF001


def _open_replay_sync(
    controller: DashboardController,
    clock: ManualClock,
    csv_path: Path,
) -> None:
    timeline = load_timeline(
        csv_path,
        catalog=controller.base_catalog(),
        can_decoders=controller.plugin_host.can_decoders,
        rule_registry=controller.plugin_host.event_rules,
    )
    controller.open_replay(timeline)
    _drain_controller_sync(controller, clock)


def _seek_replay_sync(
    win: DashboardMainWindow,
    controller: DashboardController,
    clock: ManualClock,
    target_s: float,
) -> None:
    controller.replay_seek(target_s, keep_recording=True)
    _drain_controller_sync(controller, clock)
    if controller.player is not None:
        controller.player.play(clock.monotonic())
    win._sync_replay_bar(loading_replay=None, now=clock.monotonic())  # noqa: SLF001


def _scene_frame_count(scene: DemoSceneSpec, override: int | None) -> int:
    return max(1, int(override)) if override is not None else scene.frames


def _build_isolated_window(
    scene_work_dir: Path,
    *,
    width: int,
    height: int,
) -> tuple[
    DashboardMainWindow,
    DashboardController,
    ManualClock,
    RomWorkbenchPlugin,
    AgentWorkbenchPlugin,
]:
    scene_work_dir.mkdir(parents=True, exist_ok=True)
    settings_path = scene_work_dir / "settings.json"
    plan = cli.parse_cli(
        [
            "--no-auto-connect",
            "--no-log-file",
            "--settings",
            str(settings_path),
        ]
    )
    if not isinstance(plan, cli.LaunchDashboard):
        raise RuntimeError(f"Expected LaunchDashboard plan, got {type(plan).__name__}")

    clock = ManualClock()
    plugin_host = create_plugin_host(include_entry_points=False, plugin_dirs=())
    plugin_host.live_tuning_providers.register(DemoLiveTuningProvider())

    settings_obj = dashboard_settings.Settings(
        theme="dark",
        ui_scale=1.0,
        auto_connect=False,
        telemetry_enabled=False,
        auto_check_updates=False,
        show_fps_overlay=False,
        definition_sources_configured=True,
        agent=dashboard_settings.AgentSettings(
            mcp_auto_start=False,
            mcp_port=0,
        ),
    )
    controller = DashboardController(
        bitrate=plan.bitrate,
        reset_channel=False,
        settings=settings_obj,
        settings_path=settings_path,
        clock=clock,
        plugin_host=plugin_host,
    )
    services = WorkbenchServices(
        plugin_catalog=DefaultPluginCatalogService(catalog_entries=()),
    )
    win = DashboardMainWindow(
        plan,
        controller=controller,
        plugin_host=plugin_host,
        services=services,
    )
    _disable_background_timers(win)

    rom_plugin = (
        win.rom_plugin
        if isinstance(win.rom_plugin, RomWorkbenchPlugin)
        else install_rom_plugin(win)
    )
    agent_plugin = (
        win.agent_plugin
        if isinstance(win.agent_plugin, AgentWorkbenchPlugin)
        else install_agent_plugin(
            win,
            config_dir=scene_work_dir / "mcp_cfg",
            auto_start=False,
            write_runtime_file=False,
        )
    )
    win.plugin_host.load_ui(win)
    win.mount_plugin_ui_contributions()
    _disable_background_timers(win)
    win.resize(width, height)
    win.show()
    return win, controller, clock, rom_plugin, agent_plugin


def _prepare_workspace(
    app: QApplication,
    win: DashboardMainWindow,
    rom_plugin: RomWorkbenchPlugin,
    agent_plugin: AgentWorkbenchPlugin,
    roms: DemoRomBundle,
) -> dict[str, str]:
    rom_plugin.load_definition_pack(roms.pack_path, persist=False)
    rom_plugin.open_rom(
        roms.stock_path,
        persist=False,
        reveal_dock=False,
        interactive=False,
    )
    stock_sid = rom_plugin.session_manager.active_session_id
    rom_plugin.open_rom(
        roms.stage1_path,
        persist=False,
        reveal_dock=False,
        interactive=False,
    )
    if stock_sid is not None:
        rom_plugin.compare_with_open_rom(stock_sid)

    ws, tab_ids = build_showcase_workspace(win.workspace.version)
    for table_id in ("tbl-ign-main", "tbl-fuel-main", "tbl-cam-intake", "tbl-dbw-2d"):
        rom_plugin.tracker.watch_table(table_id)
    win.commit_workspace(ws, preserve_clean_state=True)
    _seed_ai_chat(agent_plugin)

    for did in (ROM_DOCK_ID, "channels", AGENT_DOCK_ID):
        win.dock_host.set_dock_pinned(did, pinned=True)
        win.dock_host.set_dock_width(did, SIDEBAR_WIDTH)
        win.dock_host.set_dock_visible(did, visible=False)
    _flush_qt_events(app, passes=3)
    return tab_ids


def _capture_live_scene(
    rt: _SceneRuntime,
    scene: DemoSceneSpec,
    *,
    out_frames: Path,
    start_idx: int,
    n_frames: int,
) -> tuple[list[Path], list[str]]:
    port, generator = _start_deterministic_live_feed(rt.win, rt.controller, rt.clock)
    elapsed = _advance_live_ticks(
        rt.controller,
        rt.clock,
        port,
        generator,
        tick_count=scene.live_warmup_ticks,
        elapsed_start=scene.live_start_elapsed_s,
    )
    _apply_demo_live_ram_edits(rt.rom_plugin, scene.live_tuning_state)

    _show_only_dock(rt.app, rt.win, scene.dock_id)
    rt.win.select_tab(rt.tab_ids[scene.tab_key])
    _flush_qt_events(rt.app, passes=3)
    surface_card = (
        _setup_3d_surface(
            rt.win,
            scene.surface_widget_id,
            yaw=scene.yaw_start,
            pitch=scene.pitch,
            zoom=scene.zoom,
        )
        if scene.surface_widget_id is not None
        else None
    )
    _expand_all_trees(rt.win)
    _flush_qt_events(rt.app, passes=2)

    paths: list[Path] = []
    hashes: list[str] = []
    for i in range(n_frames):
        frac = i / max(1, n_frames - 1)
        elapsed = _advance_live_ticks(
            rt.controller,
            rt.clock,
            port,
            generator,
            tick_count=LIVE_TICKS_PER_FRAME,
            elapsed_start=elapsed,
        )
        if surface_card is not None:
            surface_card.surface_canvas.set_camera(
                yaw=scene.yaw_start + (scene.yaw_end - scene.yaw_start) * frac
            )
        frame_path = out_frames / f"frame_{start_idx + i:04d}.png"
        digest = _render_and_grab(rt.app, rt.win, frame_path)
        paths.append(frame_path)
        hashes.append(digest)
    return paths, hashes


def _capture_replay_scene(  # noqa: PLR0913
    rt: _SceneRuntime,
    scene: DemoSceneSpec,
    fixtures: _ReplayFixtures,
    *,
    out_frames: Path,
    start_idx: int,
    n_frames: int,
) -> tuple[list[Path], list[str]]:
    _apply_demo_live_ram_edits(rt.rom_plugin, scene.live_tuning_state)
    if scene.pin_dyno_baseline:
        _show_only_dock(rt.app, rt.win, "channels")
        rt.win.select_tab(rt.tab_ids["dyno"])
        _open_replay_sync(rt.controller, rt.clock, fixtures.stock_csv)
        rt.clock.advance(REPLAY_CLOCK_STEP_S)
        _seek_replay_sync(rt.win, rt.controller, rt.clock, fixtures.stock_marks["wot_end"])
        rt.win._paint_tick()  # noqa: SLF001
        _flush_qt_events(rt.app, passes=3)
        for dyno_card in rt.win.findChildren(RoadDynoWidgetCard):
            dyno_card.pin_baseline()

    _open_replay_sync(rt.controller, rt.clock, fixtures.stage1_csv)
    player = rt.controller.player
    if player is None:
        raise RuntimeError("Replay player failed to initialize")
    total_dur = player.timeline.duration
    marks = fixtures.stage1_marks
    with contextlib.suppress(Exception):
        player.timeline.add_marker(marks["wot_start"], "3rd Gear WOT Start")
        if "knock" in marks:
            player.timeline.add_marker(marks["knock"], "Knock -1.8° @ 5580 RPM")
        if "peak_power" in marks:
            player.timeline.add_marker(marks["peak_power"], "Peak Power @ 6700 RPM")

    _show_only_dock(rt.app, rt.win, scene.dock_id)
    rt.win.select_tab(rt.tab_ids[scene.tab_key])
    _expand_all_trees(rt.win)
    _flush_qt_events(rt.app, passes=3)

    t_start = marks["wot_start"] + scene.replay_start_offset_s
    t_end = marks["wot_end"] + scene.replay_end_offset_s
    paths: list[Path] = []
    hashes: list[str] = []
    for i in range(n_frames):
        frac = i / max(1, n_frames - 1)
        t_pos = min(total_dur - 0.05, max(0.0, t_start + (t_end - t_start) * frac))
        rt.clock.advance(REPLAY_CLOCK_STEP_S)
        _seek_replay_sync(rt.win, rt.controller, rt.clock, t_pos)
        frame_path = out_frames / f"frame_{start_idx + i:04d}.png"
        digest = _render_and_grab(rt.app, rt.win, frame_path, refresh_channels=True)
        paths.append(frame_path)
        hashes.append(digest)
    return paths, hashes


def _cleanup_window(app: QApplication, win: DashboardMainWindow) -> None:
    with contextlib.suppress(Exception):
        win.toasts.clear()
    with contextlib.suppress(Exception):
        win.shutdown()
    with contextlib.suppress(Exception):
        win.close()
    # Drain zero-delay QTimer callbacks (e.g., ReplayTransportBar.hideEvent) before C++ deletion.
    with contextlib.suppress(RuntimeError):
        _flush_qt_events(app, passes=2)
    with contextlib.suppress(Exception):
        win.deleteLater()
    gc.collect()
    with contextlib.suppress(RuntimeError):
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        _flush_qt_events(app, passes=2)


def _build_replay_fixtures(tmp: Path) -> _ReplayFixtures:
    stock_csv = tmp / "2026-04-12_ecu01_stock_pull.csv"
    stage1_csv = tmp / "2026-04-12_ecu01_stage1_wot_pull.csv"
    stock_marks = simulate_organic_road_log(stock_csv, peak_torque_nm=262.0, include_0_200=False)
    stage1_marks = simulate_organic_road_log(stage1_csv, peak_torque_nm=294.0, include_0_200=True)
    return _ReplayFixtures(
        stock_csv=stock_csv,
        stage1_csv=stage1_csv,
        stock_marks=stock_marks,
        stage1_marks=stage1_marks,
    )


def _capture_isolated_scene(  # noqa: PLR0913
    app: QApplication,
    scene: DemoSceneSpec,
    *,
    work_root: Path,
    roms: DemoRomBundle,
    replay_fixtures: _ReplayFixtures | None,
    out_frames: Path,
    start_idx: int,
    n_frames: int,
    width: int,
    height: int,
) -> tuple[list[Path], list[str]]:
    win, controller, clock, rom_plugin, agent_plugin = _build_isolated_window(
        work_root / f"scene_{scene.name}",
        width=width,
        height=height,
    )
    try:
        tab_ids = _prepare_workspace(app, win, rom_plugin, agent_plugin, roms)
        rt = _SceneRuntime(
            app=app,
            win=win,
            controller=controller,
            clock=clock,
            rom_plugin=rom_plugin,
            agent_plugin=agent_plugin,
            tab_ids=tab_ids,
        )
        if scene.mode == "live":
            return _capture_live_scene(
                rt,
                scene,
                out_frames=out_frames,
                start_idx=start_idx,
                n_frames=n_frames,
            )
        if replay_fixtures is None:
            raise RuntimeError("Replay fixtures were not initialized")
        return _capture_replay_scene(
            rt,
            scene,
            replay_fixtures,
            out_frames=out_frames,
            start_idx=start_idx,
            n_frames=n_frames,
        )
    finally:
        _cleanup_window(app, win)


def capture_demo_frames(config: CaptureConfig) -> CaptureReport:
    """Render deterministic offscreen PNG frames with strict per-scene state isolation."""
    app = _ensure_qapp()

    out_frames = config.frames_dir
    if out_frames.exists():
        shutil.rmtree(out_frames)
    out_frames.mkdir(parents=True, exist_ok=True)

    ordered_paths: list[Path] = []
    scene_summaries: list[SceneCaptureSummary] = []

    with tempfile.TemporaryDirectory(prefix="nulz-demo-work-") as tmp_str:
        tmp = Path(tmp_str)
        roms = build_demo_roms(tmp / "roms")
        needs_replay = any(scene.mode == "replay" for scene in config.scenes)
        replay_fixtures = _build_replay_fixtures(tmp / "logs") if needs_replay else None

        cursor = 0
        for scene in config.scenes:
            n_frames = _scene_frame_count(scene, config.frames_per_scene_override)
            paths, hashes = _capture_isolated_scene(
                app,
                scene,
                work_root=tmp,
                roms=roms,
                replay_fixtures=replay_fixtures,
                out_frames=out_frames,
                start_idx=cursor,
                n_frames=n_frames,
                width=config.width,
                height=config.height,
            )
            ordered_paths.extend(paths)
            scene_summaries.append(
                SceneCaptureSummary(
                    name=scene.name,
                    mode=scene.mode,
                    frame_count=len(hashes),
                    start_index=cursor,
                    frame_sha256s=tuple(hashes),
                )
            )
            cursor += n_frames

    agg = hashlib.sha256()
    for summary in scene_summaries:
        for frame_hash in summary.frame_sha256s:
            agg.update(frame_hash.encode("ascii"))
    return CaptureReport(
        frames_dir=out_frames,
        frame_paths=tuple(ordered_paths),
        scenes=tuple(scene_summaries),
        frames_sha256=agg.hexdigest(),
    )
