"""Offscreen Qt tests for clean-boot presets, plugin prompts, semantic cards, and MCP apply."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Any

import pytest
from nulz_studio_sdk import (
    PLUGIN_API_VERSION,
    PluginContext,
    PluginManifest,
    PresetProvider,
)
from PySide6.QtWidgets import QDialog, QInputDialog

from nulz import cli, model, presets
from nulz.channels import ChannelCatalog, ChannelSpec
from nulz.controller_types import PrimarySource
from nulz.mcp.protocol import ToolRegistry
from nulz.mcp.tools_write_workspace import register_write_workspace_tools
from nulz.qt_ui.agent.qt_bridge import QtWorkbenchBridge
from nulz.qt_ui.card_base import WidgetRenderContext
from nulz.qt_ui.dialogs.plugins_dialog import PluginManagerDialog
from nulz.qt_ui.dialogs.presets_dialog import PresetsDialog
from nulz.qt_ui.rom import install_rom_plugin
from nulz.qt_ui.shell import DashboardMainWindow
from nulz.qt_ui.widgets.road_dyno import RoadDynoWidgetCard
from nulz.qt_ui.widgets.timers import AccelTimersWidgetCard
from nulz.workspace import SessionPreset, TabSpec, WidgetSpec, Workspace
from qt_tests._qt_workbench_helpers import ensure_qt_app, make_plan

if TYPE_CHECKING:
    from pathlib import Path

_DEMO_PRESET_TAB_NAMES = [
    "Overview",
    "Fuel",
    "Ignition & Knock",
    "Boost & VVT",
    "Transient & Idle",
    "Safety & Pressures",
    "Pull & Dyno",
    "Dynamics",
]


@pytest.fixture(scope="module")
def qt_app():
    return ensure_qt_app()


def _write_synthetic_platform_plugin(
    target_dir: Path,
    *,
    plugin_id: str = "acme.platform",
    name: str = "Acme Platform",
    default_enabled: bool = False,
    default_preset_id: str = "acme-default",
    preset_name: str = "Acme Platform Preset",
    demo_source_id: str = "acme.demo",
    decoder_id: str = "acme.can",
    channel_key: str = "acme_rpm",
) -> Path:
    target_dir.mkdir(parents=True, exist_ok=True)
    enabled_toml = "true" if default_enabled else "false"
    (target_dir / "plugin.toml").write_text(
        "[plugin]\n"
        f'id = "{plugin_id}"\n'
        f'name = "{name}"\n'
        'version = "1.0.0"\n'
        f'api_version = "{PLUGIN_API_VERSION}"\n'
        f"default_enabled = {enabled_toml}\n"
        'entrypoint = "entry:create_plugin"\n'
        'capabilities = ["can_decoder", "preset", "demo_source"]\n',
        encoding="utf-8",
    )
    (target_dir / "entry.py").write_text(
        "from nulz_studio_sdk import (\n"
        "    PLUGIN_API_VERSION,\n"
        "    FrameRecord,\n"
        "    PluginManifest,\n"
        "    PresetProvider,\n"
        "    SessionPreset,\n"
        "    TabSpec,\n"
        "    WidgetSpec,\n"
        "    Workspace,\n"
        ")\n"
        "from nulz.channels import ChannelSpec\n"
        "\n"
        "class _Decoder:\n"
        f"    decoder_id = {decoder_id!r}\n"
        "    display_name = 'Acme CAN Decoder'\n"
        "    priority = 10\n"
        "\n"
        "    def channel_defs(self):\n"
        "        return (\n"
        "            ChannelSpec(\n"
        f"                key={channel_key!r},\n"
        "                label='Acme RPM',\n"
        "                group='Engine',\n"
        "                unit='rpm',\n"
        "                digits=0,\n"
        "                semantics=('engine_speed',),\n"
        "            ),\n"
        "        )\n"
        "\n"
        "    def decode_frame(self, can_id, data, *, is_extended_id=False, timestamp=0.0):\n"
        "        del is_extended_id, timestamp\n"
        "        if can_id == 0x310 and len(data) >= 2:\n"
        f"            return {{{channel_key!r}: float(int.from_bytes(data[:2], 'big'))}}\n"
        "        return None\n"
        "\n"
        "class _Presets(PresetProvider):\n"
        f"    provider_id = {f'{plugin_id}.presets'!r}\n"
        f"    display_name = {f'{name} Presets'!r}\n"
        f"    default_preset_id = {default_preset_id!r}\n"
        "\n"
        "    def presets(self):\n"
        "        ws = Workspace(\n"
        "            version=1,\n"
        "            active_tab_id='tab-acme-main',\n"
        "            tabs=(\n"
        "                TabSpec(\n"
        "                    id='tab-acme-main',\n"
        "                    name='Acme Main',\n"
        "                    widgets=(\n"
        "                        WidgetSpec(\n"
        "                            id='w-acme-rpm',\n"
        "                            type='instrument',\n"
        "                            title='Acme RPM',\n"
        f"                            ids=({channel_key!r},),\n"
        "                            x=0,\n"
        "                            y=0,\n"
        "                            w=6,\n"
        "                            h=4,\n"
        "                        ),\n"
        "                    ),\n"
        "                ),\n"
        "            ),\n"
        "        )\n"
        "        return (\n"
        "            SessionPreset(\n"
        f"                id={default_preset_id!r},\n"
        f"                name={preset_name!r},\n"
        "                workspace=ws,\n"
        "                builtin=True,\n"
        "            ),\n"
        "        )\n"
        "\n"
        "class _Demo:\n"
        f"    source_id = {demo_source_id!r}\n"
        f"    display_name = {f'{name} Demo'!r}\n"
        "    mode = 'frames'\n"
        "    priority = 10\n"
        "    interval_seconds = 0.05\n"
        "\n"
        "    def reset(self, *, scenario=None):\n"
        "        del scenario\n"
        "\n"
        "    def step(self, elapsed_s, dt_s):\n"
        "        del elapsed_s, dt_s\n"
        "        payload = bytes([0x0B, 0xB8, 0, 0, 0, 0, 0, 0])\n"
        "        return (FrameRecord(arbitration_id=0x310, data=payload),)\n"
        "\n"
        "class _Plugin:\n"
        "    manifest = PluginManifest(\n"
        f"        plugin_id={plugin_id!r},\n"
        f"        name={name!r},\n"
        "        version='1.0.0',\n"
        "        api_version=PLUGIN_API_VERSION,\n"
        f"        default_enabled={default_enabled!r},\n"
        "        capabilities=('can_decoder', 'preset', 'demo_source'),\n"
        "    )\n"
        "\n"
        "    def register_core(self, ctx):\n"
        "        ctx.register_can_decoder(_Decoder())\n"
        "        ctx.register_preset(_Presets())\n"
        "        ctx.register_demo_source(_Demo())\n"
        "\n"
        "def create_plugin():\n"
        "    return _Plugin()\n",
        encoding="utf-8",
    )
    return target_dir


class _InlinePresetPlugin:
    manifest = PluginManifest(
        plugin_id="acme.presets_only",
        name="Acme Presets Only",
        version="1.0.0",
        api_version=PLUGIN_API_VERSION,
        capabilities=("preset",),
    )

    def register_core(self, ctx: PluginContext) -> None:
        ws_track = Workspace(
            version=1,
            active_tab_id="tab-track",
            tabs=(TabSpec(id="tab-track", name="Track", widgets=()),),
        )
        ws_reserved = Workspace(
            version=1,
            active_tab_id="tab-res",
            tabs=(TabSpec(id="tab-res", name="Reserved", widgets=()),),
        )

        class _Prov(PresetProvider):
            provider_id = "acme.presets_only.provider"
            display_name = "Acme Presets"
            default_preset_id = "acme-track"

            def presets(self) -> tuple[SessionPreset, ...]:
                return (
                    SessionPreset(
                        id="acme-track", name="Acme Track", workspace=ws_track, builtin=True
                    ),
                    SessionPreset(
                        id="user-acme-reserved",
                        name="Acme Reserved",
                        workspace=ws_reserved,
                        builtin=True,
                    ),
                )

        ctx.register_preset(_Prov())


def test_clean_boot_baseline_and_legacy_cleanup(qt_app, tmp_path):
    """Clean boot activates the 8-tab Demo Preset without ROM injection or legacy restore."""
    win = DashboardMainWindow(make_plan(tmp_path / "settings.json"))
    try:
        assert [t.name for t in win.workspace.tabs] == _DEMO_PRESET_TAB_NAMES
        assert win._active_preset_id == presets.BUILTIN_PRESET_ID
        assert win._active_preset_name == presets.BUILTIN_PRESET_NAME
        assert win.is_workspace_dirty() is False
        assert win.controller.primary_source() == PrimarySource("builtin_demo", "builtin_demo")
        assert "file.restore_default" not in win.menu_actions
        assert "file.restore_default" not in win.persistent_file_actions
        assert not hasattr(win, "restore_default_workspace")
        assert not hasattr(DashboardMainWindow, "restore_default_workspace")
        assert not hasattr(win, "register_default_workspace_hook")
        assert not hasattr(DashboardMainWindow, "register_default_workspace_hook")

        install_rom_plugin(win)
        qt_app.processEvents()
        assert [t.name for t in win.workspace.tabs] == _DEMO_PRESET_TAB_NAMES
        assert all(t.name != "ROM Tuning" for t in win.workspace.tabs)
        assert win.is_workspace_dirty() is False
        assert win._active_preset_id == presets.BUILTIN_PRESET_ID
        assert win._active_preset_name == presets.BUILTIN_PRESET_NAME
        assert "file.restore_default" not in win.menu_actions
        assert "file.restore_default" not in win.persistent_file_actions
    finally:
        win.shutdown()


def test_presets_dialog_visibility_and_collision_protection(qt_app, tmp_path, monkeypatch):
    """PresetsDialog always shows Demo Preset and isolates colliding user preset IDs."""
    win = DashboardMainWindow(make_plan(tmp_path / "settings.json"))
    try:
        # 1) Without plugins: Demo Preset is present as a built-in entry.
        captured_no_plugin: list[tuple[bool, str]] = []

        def _inspect_no_plugin(dlg: PresetsDialog) -> int:
            captured_no_plugin.extend((is_b, p.id) for is_b, p in dlg._all_entries())
            return int(QDialog.DialogCode.Rejected)

        monkeypatch.setattr(PresetsDialog, "exec", _inspect_no_plugin)
        win.open_presets_dialog()
        assert (True, presets.BUILTIN_PRESET_ID) in captured_no_plugin

        # 2) With a plugin PresetProvider and colliding user presets stored in settings.
        win.plugin_host.register_builtin(_InlinePresetPlugin())
        win.plugin_host.load_core(include_entry_points=False)
        win.controller.on_plugins_reloaded()

        spoof_ws = Workspace(
            version=1,
            active_tab_id="tab-spoof",
            tabs=(TabSpec(id="tab-spoof", name="Spoof", widgets=()),),
        )
        custom_ws = Workspace(
            version=1,
            active_tab_id="tab-custom",
            tabs=(TabSpec(id="tab-custom", name="Custom", widgets=()),),
        )
        win.controller.store_settings(
            presets=(
                SessionPreset(id=presets.BUILTIN_PRESET_ID, name="Spoof Demo", workspace=spoof_ws),
                SessionPreset(id="acme-track", name="Spoof Track", workspace=spoof_ws),
                SessionPreset(id="user-custom-session", name="Custom Session", workspace=custom_ws),
            )
        )
        # Colliding settings entries never masquerade as active_user_preset().
        assert win.active_user_preset() is None

        checked: dict[str, Any] = {}

        def _inspect_with_plugin(dlg: PresetsDialog) -> int:
            entries = dlg._all_entries()
            builtin_ids = [p.id for is_b, p in entries if is_b]
            user_ids = [p.id for is_b, p in entries if not is_b]
            checked["builtin_ids"] = builtin_ids
            checked["user_ids"] = user_ids

            # Protected built-in & plugin entries cannot be deleted or renamed.
            for protected_id in (presets.BUILTIN_PRESET_ID, "acme-track"):
                row = next(idx for idx, (_b, p) in enumerate(entries) if p.id == protected_id)
                dlg.list_widget.setCurrentRow(row)
                assert not dlg.delete_btn.isEnabled()
                assert not dlg.rename_btn.isEnabled()
                dlg._delete_selected(confirm=False)
            checked["after_delete_attempt"] = [p.id for _b, p in dlg._all_entries()]

            # Saving a new session whose slug collides with a plugin preset ID is blocked.
            monkeypatch.setattr(
                QInputDialog,
                "getText",
                staticmethod(lambda *_a, **_kw: ("Acme Reserved", True)),
            )
            dlg._save_current()
            checked["save_error_visible"] = not dlg.error_label.isHidden()
            checked["save_error_text"] = dlg.error_label.text()
            checked["user_ids_after_save"] = [p.id for is_b, p in dlg._all_entries() if not is_b]

            # Renaming a user preset to a colliding reserved ID is also blocked.
            user_row = next(
                idx
                for idx, (is_b, p) in enumerate(dlg._all_entries())
                if not is_b and p.id == "user-custom-session"
            )
            dlg.list_widget.setCurrentRow(user_row)
            assert dlg.rename_btn.isEnabled()
            assert dlg.delete_btn.isEnabled()
            dlg._rename_selected()
            checked["rename_error_visible"] = not dlg.error_label.isHidden()
            checked["user_ids_after_rename"] = [p.id for is_b, p in dlg._all_entries() if not is_b]
            return int(QDialog.DialogCode.Rejected)

        monkeypatch.setattr(PresetsDialog, "exec", _inspect_with_plugin)
        win.open_presets_dialog()

        assert presets.BUILTIN_PRESET_ID in checked["builtin_ids"]
        assert "acme-track" in checked["builtin_ids"]
        assert "user-acme-reserved" in checked["builtin_ids"]
        assert checked["user_ids"] == ["user-custom-session"]
        assert presets.BUILTIN_PRESET_ID in checked["after_delete_attempt"]
        assert "acme-track" in checked["after_delete_attempt"]
        assert checked["save_error_visible"] is True
        assert "reserved" in checked["save_error_text"].lower()
        assert checked["user_ids_after_save"] == ["user-custom-session"]
        assert checked["rename_error_visible"] is True
        assert checked["user_ids_after_rename"] == ["user-custom-session"]

        # Applying plugin preset still reports active_user_preset() is None despite collision.
        plugin_preset = win.plugin_host.presets.get_preset("acme-track")
        assert plugin_preset is not None
        win.apply_session_preset(plugin_preset)
        assert win._active_preset_id == "acme-track"
        assert win.active_user_preset() is None
    finally:
        win.shutdown()


def test_reload_plugins_live_does_not_hijack_builtin_demo(qt_app, tmp_path):
    """Enabling a plugin with a DemoSourceProvider via live reload keeps built-in Demo intact."""
    settings_path = tmp_path / "env_no_hijack" / "settings.json"
    _write_synthetic_platform_plugin(settings_path.parent / "plugins" / "acme_platform")

    win = DashboardMainWindow(make_plan(settings_path, demo=True))
    try:
        assert win.demo_enabled is True
        assert win.demo_source_selection == "auto"
        assert win.controller.demo_source is True
        assert win.controller.active_demo_provider is None
        assert win.controller.active_demo_source_id == "universal"
        st_before = win.plugin_host.status("acme.platform")
        assert st_before is not None and st_before.state == "disabled"

        win._reload_plugins_live(disabled_ids=(), enabled_ids=("acme.platform",))
        st_after = win.plugin_host.status("acme.platform")
        assert st_after is not None and st_after.state == "loaded"
        assert "acme.demo" in win.plugin_host.demo_sources
        assert win.controller.active_demo_provider is None
        assert win.controller.active_demo_source_id == "universal"
        assert win.controller.primary_source() == PrimarySource("builtin_demo", "builtin_demo")
        assert win._active_preset_id == presets.BUILTIN_PRESET_ID
    finally:
        win.shutdown()


def test_open_plugins_dialog_one_time_default_preset_prompt_flows(qt_app, tmp_path, monkeypatch):
    """open_plugins_dialog prompts once for newly activated plugin default presets across states."""
    # 1) Decline prompt -> workspace & built-in Demo stay intact; updates do not re-prompt.
    env_decline = tmp_path / "env_decline" / "settings.json"
    _write_synthetic_platform_plugin(env_decline.parent / "plugins" / "acme_platform")
    win1 = DashboardMainWindow(make_plan(env_decline, demo=True))
    try:
        prompts: list[tuple[str, str]] = []

        def _decline_prompt(plugin_name: str, preset: SessionPreset) -> bool:
            prompts.append((plugin_name, preset.id))
            return False

        monkeypatch.setattr(win1, "_prompt_load_plugin_preset", _decline_prompt)

        def _enable_in_dialog(dlg: PluginManagerDialog) -> int:
            assert dlg.set_plugin_enabled("acme.platform", True)
            return int(QDialog.DialogCode.Accepted)

        monkeypatch.setattr(PluginManagerDialog, "exec", _enable_in_dialog)
        win1.open_plugins_dialog(catalog_entries=())

        assert prompts == [("Acme Platform", "acme-default")]
        assert win1._active_preset_id == presets.BUILTIN_PRESET_ID
        assert [t.name for t in win1.workspace.tabs] == _DEMO_PRESET_TAB_NAMES
        assert win1.demo_source_selection == "auto"
        assert win1.controller.resolve_demo_source("auto")[1] == "universal"
        assert win1.controller.active_demo_provider is None
        assert win1.controller.active_demo_source_id == "universal"
        # Stopping and restarting Demo after declining keeps built-in Demo intact.
        win1.controller.stop_source()
        win1._start_demo_checked()
        assert win1.controller.active_demo_provider is None
        assert win1.controller.active_demo_source_id == "universal"

        # Updating an already-loaded plugin (present before and after) does NOT re-prompt.
        def _update_already_loaded(_dlg: PluginManagerDialog) -> int:
            assert win1.plugin_host.unload_plugin("acme.platform")
            win1._reload_plugins_live(disabled_ids=(), enabled_ids=("acme.platform",))
            return int(QDialog.DialogCode.Accepted)

        monkeypatch.setattr(PluginManagerDialog, "exec", _update_already_loaded)
        win1.open_plugins_dialog(catalog_entries=())
        assert prompts == [("Acme Platform", "acme-default")]
    finally:
        win1.shutdown()

    # 2) Accept on clean workspace -> loads plugin preset, updates primary source & active demo.
    env_accept = tmp_path / "env_accept" / "settings.json"
    _write_synthetic_platform_plugin(env_accept.parent / "plugins" / "acme_platform")
    win2 = DashboardMainWindow(make_plan(env_accept, demo=True))
    try:
        prompts2: list[tuple[str, str]] = []

        def _accept_prompt(plugin_name: str, preset: SessionPreset) -> bool:
            prompts2.append((plugin_name, preset.id))
            return True

        monkeypatch.setattr(win2, "_prompt_load_plugin_preset", _accept_prompt)
        monkeypatch.setattr(
            PluginManagerDialog,
            "exec",
            lambda dlg: (
                dlg.set_plugin_enabled("acme.platform", True),
                int(QDialog.DialogCode.Accepted),
            )[1],
        )
        win2.open_plugins_dialog(catalog_entries=())

        assert prompts2 == [("Acme Platform", "acme-default")]
        assert win2._active_preset_id == "acme-default"
        assert win2._active_preset_name == "Acme Platform Preset"
        assert [t.name for t in win2.workspace.tabs] == ["Acme Main"]
        assert win2.is_workspace_dirty() is False
        assert win2.controller.primary_source() == PrimarySource(
            "can_decoder", "plugin:acme.platform"
        )
        assert win2.controller.catalog is not None
        assert "acme_rpm" in win2.controller.catalog
        assert win2.demo_source_selection == "acme.demo"
        assert win2.controller.active_demo_source_id == "acme.demo"
        assert win2.controller.active_demo_provider is not None
    finally:
        win2.shutdown()

    # 3) Dirty workspace + cancelled confirm_unsaved_workspace_changes -> keep workspace intact.
    env_dirty = tmp_path / "env_dirty" / "settings.json"
    _write_synthetic_platform_plugin(env_dirty.parent / "plugins" / "acme_platform")
    win3 = DashboardMainWindow(make_plan(env_dirty, demo=True))
    try:
        win3.duplicate_tab(win3.workspace.tabs[0].id)
        assert win3.is_workspace_dirty() is True
        dirty_tab_count = len(win3.workspace.tabs)
        assert dirty_tab_count == len(_DEMO_PRESET_TAB_NAMES) + 1

        confirm_calls: list[str] = []

        def _cancel_unsaved(action_label: str = "", **_kw: Any) -> bool:
            confirm_calls.append(action_label)
            return False

        monkeypatch.setattr(win3, "_prompt_load_plugin_preset", lambda _name, _preset: True)
        monkeypatch.setattr(win3, "confirm_unsaved_workspace_changes", _cancel_unsaved)
        monkeypatch.setattr(
            PluginManagerDialog,
            "exec",
            lambda dlg: (
                dlg.set_plugin_enabled("acme.platform", True),
                int(QDialog.DialogCode.Accepted),
            )[1],
        )
        win3.open_plugins_dialog(catalog_entries=())

        assert len(confirm_calls) == 1
        assert len(win3.workspace.tabs) == dirty_tab_count
        assert win3._active_preset_id == presets.BUILTIN_PRESET_ID
        assert win3.is_workspace_dirty() is True
        assert win3.controller.active_demo_source_id == "universal"
    finally:
        win3.shutdown()

    # 4) Already-active preset matching plugin default_preset_id does NOT re-prompt.
    env_active = tmp_path / "env_active" / "settings.json"
    _write_synthetic_platform_plugin(env_active.parent / "plugins" / "acme_platform")
    win4 = DashboardMainWindow(make_plan(env_active, demo=True))
    try:
        win4._set_active_session_baseline(
            "acme-default", "Acme Platform Preset", win4.workspace, persist=False
        )
        prompts4: list[tuple[str, str]] = []
        monkeypatch.setattr(
            win4,
            "_prompt_load_plugin_preset",
            lambda name, preset: (prompts4.append((name, preset.id)), True)[1],
        )
        monkeypatch.setattr(
            PluginManagerDialog,
            "exec",
            lambda dlg: (
                dlg.set_plugin_enabled("acme.platform", True),
                int(QDialog.DialogCode.Accepted),
            )[1],
        )
        win4.open_plugins_dialog(catalog_entries=())
        assert prompts4 == []
    finally:
        win4.shutdown()

    # 5) Fresh plugin install via install_from_path() inside open_plugins_dialog() when demo is
    #    stopped: prompts once, applies preset and primary source, and keeps demo stopped.
    env_install = tmp_path / "env_install" / "settings.json"
    install_src = _write_synthetic_platform_plugin(
        tmp_path / "install_src" / "acme_installed",
        plugin_id="acme.installed",
        name="Acme Installed",
        default_enabled=True,
        default_preset_id="acme-installed-default",
        preset_name="Acme Installed Preset",
        demo_source_id="acme.installed.demo",
        decoder_id="acme.installed.can",
        channel_key="acme_inst_rpm",
    )
    win5 = DashboardMainWindow(make_plan(env_install, demo=False))
    try:
        prompts5: list[tuple[str, str]] = []
        monkeypatch.setattr(
            win5,
            "_prompt_load_plugin_preset",
            lambda name, preset: (prompts5.append((name, preset.id)), True)[1],
        )

        def _install_in_dialog(dlg: PluginManagerDialog) -> int:
            ok, msg = dlg.install_from_path(install_src)
            assert ok, msg
            return int(QDialog.DialogCode.Accepted)

        monkeypatch.setattr(PluginManagerDialog, "exec", _install_in_dialog)
        win5.open_plugins_dialog(catalog_entries=())

        assert prompts5 == [("Acme Installed", "acme-installed-default")]
        assert win5._active_preset_id == "acme-installed-default"
        assert win5._active_preset_name == "Acme Installed Preset"
        assert [t.name for t in win5.workspace.tabs] == ["Acme Main"]
        assert win5.is_workspace_dirty() is False
        assert win5.controller.primary_source() == PrimarySource(
            "can_decoder", "plugin:acme.installed"
        )
        assert win5.controller.catalog is not None
        assert "acme_inst_rpm" in win5.controller.catalog
        assert win5.demo_enabled is False
        assert win5.controller.demo_source is False
    finally:
        win5.shutdown()


def test_semantic_first_widget_resolution_accel_timers_and_road_dyno(qt_app, tmp_path):
    """AccelTimersWidgetCard and RoadDynoWidgetCard prioritize semantics and convert mph -> km/h."""
    # 1) AccelTimersWidgetCard reads speed from custom semantic key (not vehicle_speed_kmh).
    win = DashboardMainWindow(make_plan(tmp_path / "settings.json"))
    try:
        sem_vss_kmh = ChannelSpec(
            key="custom_wheel_speed",
            label="Wheel Speed",
            group="Chassis",
            unit="km/h",
            digits=1,
            semantics=("vehicle_speed",),
        )
        cat_kmh = ChannelCatalog((sem_vss_kmh,))
        win.controller.model.reset()
        win.controller.model.set_value("custom_wheel_speed", 92.4)
        assert win.controller.metric_value("vehicle_speed_kmh") is None

        timers_card = AccelTimersWidgetCard(
            WidgetSpec(
                id="w-sem-timers",
                type="timers",
                title="Timers",
                ids=(),
                x=0,
                y=0,
                w=12,
                h=5,
                options={"ranges": [[0, 100]]},
            ),
            parent=win,
        )
        try:
            timers_card.refresh(
                WidgetRenderContext(
                    controller=win.controller,
                    catalog=cat_kmh,
                    theme=win.theme,
                    colors={},
                    replay_active=False,
                )
            )
            assert "92.4 km/h" in timers_card._speed_label.text()

            # Custom mph semantic key also renders with its display unit.
            cat_mph = ChannelCatalog(
                (
                    ChannelSpec(
                        key="dash_mph",
                        label="Dash Speed",
                        group="Chassis",
                        unit="mph",
                        digits=1,
                        semantics=("vehicle_speed",),
                    ),
                )
            )
            win.controller.model.set_value("dash_mph", 60.5)
            timers_card.refresh(
                WidgetRenderContext(
                    controller=win.controller,
                    catalog=cat_mph,
                    theme=win.theme,
                    colors={},
                    replay_active=False,
                )
            )
            assert "60.5 mph" in timers_card._speed_label.text()
        finally:
            timers_card.close()
            timers_card.deleteLater()

        # 2) RoadDynoWidgetCard._channel_candidate_groups() prioritizes semantic channels
        #    ahead of hardcoded fallback names and filters non-percent throttle units.
        mixed_cat = ChannelCatalog(
            (
                ChannelSpec(key="engine_rpm", label="Fallback RPM", group="Engine", unit="rpm"),
                ChannelSpec(
                    key="vehicle_speed_kmh", label="Fallback VSS", group="Chassis", unit="km/h"
                ),
                ChannelSpec(key="throttle_pct", label="Fallback TPS", group="Engine", unit="%"),
                ChannelSpec(
                    key="sem_rpm",
                    label="Semantic RPM",
                    group="Engine",
                    unit="rpm",
                    semantics=("engine_speed",),
                ),
                ChannelSpec(
                    key="sem_vss_mph",
                    label="Semantic Speed MPH",
                    group="Chassis",
                    unit="mph",
                    semantics=("vehicle_speed",),
                ),
                ChannelSpec(
                    key="sem_tps_v",
                    label="Semantic TPS Volts",
                    group="Engine",
                    unit="V",
                    semantics=("throttle_pos",),
                ),
                ChannelSpec(
                    key="sem_tps_pct",
                    label="Semantic TPS Pct",
                    group="Engine",
                    unit="%",
                    semantics=("throttle_pos",),
                ),
            )
        )
        rpm_cands, spd_cands, tps_cands = RoadDynoWidgetCard._channel_candidate_groups(mixed_cat)
        assert rpm_cands[0] == "sem_rpm"
        assert rpm_cands.index("sem_rpm") < rpm_cands.index("engine_rpm")
        assert spd_cands[0] == "sem_vss_mph"
        assert spd_cands.index("sem_vss_mph") < spd_cands.index("vehicle_speed_kmh")
        assert tps_cands[0] == "sem_tps_pct"
        assert tps_cands.index("sem_tps_pct") < tps_cands.index("throttle_pct")
        assert "sem_tps_v" not in tps_cands
    finally:
        win.shutdown()

    # 3) RoadDynoWidgetCard.refresh() converts semantic mph speed to km/h consistently with km/h.
    def _run_pull(speed_unit: str, speed_key: str) -> tuple[float, float, str]:
        run_win = DashboardMainWindow(make_plan(tmp_path / f"dyno_{speed_unit}.json"))
        try:
            cat = ChannelCatalog(
                (
                    ChannelSpec(
                        key="sem_rpm",
                        label="RPM",
                        group="Engine",
                        unit="rpm",
                        digits=0,
                        semantics=("engine_speed",),
                    ),
                    ChannelSpec(
                        key=speed_key,
                        label="Speed",
                        group="Chassis",
                        unit=speed_unit,
                        base_unit=speed_unit,
                        digits=1,
                        semantics=("vehicle_speed",),
                    ),
                    ChannelSpec(
                        key="sem_tps",
                        label="TPS",
                        group="Engine",
                        unit="%",
                        digits=1,
                        semantics=("throttle_pos",),
                    ),
                )
            )
            port = run_win.controller.allocate_source_port()
            run_win.controller.set_source_status("connected", "dyno-test")
            run_win.controller.model.clock = model.FrameClock(0.0)
            for idx in range(61):
                t = idx * 0.1
                rpm_v = 2500.0 + 600.0 * t
                kmh_v = 40.0 + 18.0 * t
                spd_v = kmh_v / 1.609344 if speed_unit == "mph" else kmh_v
                port.post(
                    model.SnapshotRecord(
                        timestamp=t,
                        received_monotonic=t,
                        decoded=True,
                        values={"sem_rpm": rpm_v, speed_key: spd_v, "sem_tps": 99.0},
                    )
                )
                run_win.controller.pump(now=t)

            dyno_card = RoadDynoWidgetCard(
                WidgetSpec(
                    id="w-sem-dyno",
                    type="road_dyno",
                    title="Road Dyno",
                    ids=(),
                    x=0,
                    y=0,
                    w=28,
                    h=11,
                    options={"preset": "generic_coupe"},
                ),
                parent=run_win,
            )
            try:
                dyno_card.refresh(
                    WidgetRenderContext(
                        controller=run_win.controller,
                        catalog=cat,
                        theme=run_win.theme,
                        colors={},
                        replay_active=False,
                    )
                )
                res = dyno_card.last_result
                assert res is not None
                return res.peak_kw, res.peak_torque_nm, res.speed_source
            finally:
                dyno_card.close()
                dyno_card.deleteLater()
        finally:
            run_win.shutdown()

    kw_kmh, tq_kmh, src_kmh = _run_pull("km/h", "sem_vss_kmh")
    kw_mph, tq_mph, src_mph = _run_pull("mph", "sem_vss_mph")
    assert src_kmh == "vss"
    assert src_mph == "vss"
    assert kw_kmh > 20.0
    assert abs(kw_mph - kw_kmh) < 0.05
    assert abs(tq_mph - tq_kmh) < 0.05


def test_qt_bridge_apply_preset_and_mcp_manage_presets_apply(qt_app, tmp_path):
    """QtWorkbenchBridge.apply_preset() and MCP manage_presets(apply) sync workspace and catalog."""
    settings_path = tmp_path / "env_mcp_preset" / "settings.json"
    _write_synthetic_platform_plugin(
        settings_path.parent / "plugins" / "acme_platform",
        default_enabled=True,
    )
    plan = cli.parse_cli(
        [
            "--no-auto-connect",
            "--no-log-file",
            "--settings",
            str(settings_path),
        ]
    )
    assert isinstance(plan, cli.LaunchDashboard)
    win = DashboardMainWindow(plan)
    bridge = QtWorkbenchBridge(win)
    try:
        st = win.plugin_host.status("acme.platform")
        assert st is not None and st.state == "loaded"
        assert win._active_preset_id == presets.BUILTIN_PRESET_ID
        assert win.is_workspace_dirty() is False

        registry = ToolRegistry()
        register_write_workspace_tools(registry, bridge)
        manage_presets_spec = registry.get("manage_presets")
        assert manage_presets_spec is not None

        # Dirty the workspace, then apply the plugin preset through MCP manage_presets(apply).
        win.duplicate_tab(win.workspace.tabs[0].id)
        assert win.is_workspace_dirty() is True

        res_plugin = manage_presets_spec.handler(
            {"action": "apply", "preset_id": "acme-default"},
        )
        assert res_plugin == {
            "action": "apply",
            "preset_id": "acme-default",
            "name": "Acme Platform Preset",
        }
        assert [t.name for t in win._workspace.tabs] == ["Acme Main"]
        assert win._active_preset_id == "acme-default"
        assert win._active_preset_name == "Acme Platform Preset"
        assert win.is_workspace_dirty() is False
        assert win.controller.primary_source() == PrimarySource(
            "can_decoder", "plugin:acme.platform"
        )
        assert win.controller.catalog is not None
        assert "acme_rpm" in win.controller.catalog

        # Dirty again, then apply Demo Preset directly through QtWorkbenchBridge.apply_preset.
        win.duplicate_tab(win.workspace.tabs[0].id)
        assert win.is_workspace_dirty() is True
        demo_preset = next(
            p
            for p in win.controller.builtin_and_plugin_presets()
            if p.id == presets.BUILTIN_PRESET_ID
        )
        bridge.apply_preset(demo_preset)

        assert [t.name for t in win._workspace.tabs] == _DEMO_PRESET_TAB_NAMES
        assert win._active_preset_id == presets.BUILTIN_PRESET_ID
        assert win._active_preset_name == presets.BUILTIN_PRESET_NAME
        assert win.is_workspace_dirty() is False
        assert win.controller.primary_source() == PrimarySource("builtin_demo", "builtin_demo")
        assert win.controller.catalog is not None
        assert "engine_rpm" in win.controller.catalog

        # Also verify MCP manage_presets(apply) for Demo Preset switches back cleanly.
        bridge.apply_preset(
            next(p for p in win.controller.builtin_and_plugin_presets() if p.id == "acme-default")
        )
        assert win._active_preset_id == "acme-default"
        res_demo = manage_presets_spec.handler(
            {"action": "apply", "preset_id": presets.BUILTIN_PRESET_ID},
        )
        assert res_demo == {
            "action": "apply",
            "preset_id": presets.BUILTIN_PRESET_ID,
            "name": presets.BUILTIN_PRESET_NAME,
        }
        assert [t.name for t in win._workspace.tabs] == _DEMO_PRESET_TAB_NAMES
        assert win._active_preset_id == presets.BUILTIN_PRESET_ID
        assert win._active_preset_name == presets.BUILTIN_PRESET_NAME
        assert win.is_workspace_dirty() is False
        assert win.controller.primary_source() == PrimarySource("builtin_demo", "builtin_demo")

        # Switching presets while Demo is running aligns _demo_source and restarts demo stream.
        win._demo = True
        win._start_demo_checked()
        assert win.controller.active_demo_source_id == "universal"
        manage_presets_spec.handler({"action": "apply", "preset_id": "acme-default"})
        assert win.demo_source_selection == "acme.demo"
        assert win.controller.active_demo_source_id == "acme.demo"
        manage_presets_spec.handler({"action": "apply", "preset_id": presets.BUILTIN_PRESET_ID})
        assert win.demo_source_selection == "universal"
        assert win.controller.active_demo_source_id == "universal"

        # MCP manage_presets(action="delete") on active user preset syncs shell active preset/title.
        saved = manage_presets_spec.handler({"action": "save", "name": "Temp MCP Preset"})
        temp_id = saved["preset_id"]
        manage_presets_spec.handler({"action": "apply", "preset_id": temp_id})
        assert win._active_preset_id == temp_id
        assert "Temp MCP Preset" in win.windowTitle()
        manage_presets_spec.handler({"action": "delete", "preset_id": temp_id})
        assert win._active_preset_id == ""
        assert win._active_preset_name == ""
        assert "Temp MCP Preset" not in win.windowTitle()
    finally:
        bridge.close()
        win.shutdown()


def test_idle_plugin_reload_declining_preset_pins_builtin_demo_source(
    qt_app,
    tmp_path: Path,
    monkeypatch,
) -> None:
    """Enabling a plugin while idle and declining its preset keeps built-in Demo on start_demo."""
    del qt_app
    settings_path = tmp_path / "env_idle_pin" / "settings.json"
    _write_synthetic_platform_plugin(
        settings_path.parent / "plugins" / "acme_platform",
        default_enabled=False,
    )

    win = DashboardMainWindow(make_plan(settings_path, demo=False))
    try:
        assert win.controller.active_demo_source_id is None
        assert win.controller.primary_source(include_replay=False).kind == "builtin_demo"
        assert win._demo_source == "auto"

        # Enable plugin live while idle (user declines plugin preset).
        monkeypatch.setattr(win, "_prompt_load_plugin_preset", lambda _name, _preset: False)
        win._reload_plugins_live(disabled_ids=(), enabled_ids=("acme.platform",))

        assert win._demo_source == "auto"
        assert win.controller.demo_source_selection == "auto"
        assert win.controller.resolve_demo_source("auto")[1] == "universal"
        assert win.controller.primary_source(include_replay=False).kind == "builtin_demo"
        win._start_demo_checked()
        assert win.controller.active_demo_provider is None
        assert win.controller.active_demo_source_id == "universal"
    finally:
        win.shutdown()


def test_save_session_as_and_confirm_save_as_reject_protected_preset_ids(
    qt_app,
    tmp_path: Path,
    monkeypatch,
) -> None:
    """_persist_user_preset, save_session_as, and _confirm_save_as block protected plugin IDs."""
    del qt_app
    settings_path = tmp_path / "env_reserved_id" / "settings.json"
    _write_synthetic_platform_plugin(
        settings_path.parent / "plugins" / "acme_reserved",
        plugin_id="acme.reserved",
        name="Acme Reserved",
        default_enabled=True,
        default_preset_id="user-acme-reserved",
        preset_name="Acme Reserved Preset",
    )

    win = DashboardMainWindow(make_plan(settings_path, demo=False))
    try:
        before_presets = win.controller.settings.presets
        before_active_id = win._active_preset_id
        monkeypatch.setattr(
            QInputDialog,
            "getText",
            staticmethod(lambda *_a, **_kw: ("Acme Reserved", True)),
        )
        assert win.save_session_as() is False
        assert win._confirm_save_as("Acme Reserved") is False
        assert win.controller.settings.presets == before_presets
        assert win._active_preset_id == before_active_id
    finally:
        win.shutdown()


def test_accel_timers_card_resolves_secondary_semantic_speed_candidate(
    qt_app,
    tmp_path: Path,
) -> None:
    """AccelTimersWidgetCard iterates all semantic vehicle_speed candidates when first is None."""
    del qt_app
    settings_path = tmp_path / "env_timers_multi" / "settings.json"
    win = DashboardMainWindow(make_plan(settings_path, demo=False))
    try:
        cat = ChannelCatalog(
            (
                ChannelSpec(
                    key="speed_primary_kmh",
                    label="Primary Speed",
                    group="Vehicle",
                    unit="km/h",
                    digits=1,
                    semantics=("vehicle_speed",),
                    semantic_priority=10,
                ),
                ChannelSpec(
                    key="speed_secondary_mph",
                    label="Secondary Speed",
                    group="Vehicle",
                    unit="mph",
                    digits=1,
                    semantics=("vehicle_speed",),
                    semantic_priority=20,
                ),
            )
        )
        win.controller.model.ingest_snapshot(
            model.SnapshotRecord(
                timestamp=1.0,
                received_monotonic=1.0,
                values={"speed_secondary_mph": 60.0},
            )
        )
        card = AccelTimersWidgetCard(
            WidgetSpec(
                id="w-timers-multi",
                type="timers",
                title="Accel Timers",
                ids=(),
                x=0,
                y=0,
                w=12,
                h=5,
                options={"ranges": [{"from": 0.0, "to": 100.0}]},
            )
        )
        ctx = WidgetRenderContext(
            controller=win.controller,
            catalog=cat,
            theme=win.theme,
            colors={},
            replay_active=False,
        )
        card.refresh(ctx)
        speed_text = card._speed_label.text()
        assert "60.0" in speed_text
        assert "mph" in speed_text
    finally:
        win.shutdown()


def test_clean_boot_tab_switch_and_restart_preserves_demo_preset_identity(
    qt_app,
    tmp_path: Path,
    monkeypatch,
) -> None:
    """Clean boot persists demo-preset identity across tab switch, restart, and auto demo."""
    settings_path = tmp_path / "env_clean_restart" / "settings.json"
    _write_synthetic_platform_plugin(
        settings_path.parent / "plugins" / "acme_platform",
        default_enabled=True,
    )

    win1 = DashboardMainWindow(make_plan(settings_path, demo=False))
    try:
        assert win1._active_preset_id == presets.BUILTIN_PRESET_ID
        assert win1._active_preset_name == presets.BUILTIN_PRESET_NAME
        assert win1.controller.settings.active_preset_id == presets.BUILTIN_PRESET_ID
        assert win1.controller.settings.active_preset_name == presets.BUILTIN_PRESET_NAME
        assert presets.BUILTIN_PRESET_NAME in win1.windowTitle()

        target_tab_id = win1.workspace.tabs[3].id
        win1.select_tab(target_tab_id)
        assert win1.controller.flush_settings(timeout=2.0) is True
        saved_doc = json.loads(settings_path.read_text(encoding="utf-8"))
        assert saved_doc["active_preset_id"] == presets.BUILTIN_PRESET_ID
        assert saved_doc["active_preset_name"] == presets.BUILTIN_PRESET_NAME
    finally:
        win1.shutdown()

    # Restart with --demo while a plugin default demo provider is enabled: Demo Preset identity
    # remains active in window title and Sessions dialog, and auto demo still runs universal.
    win2 = DashboardMainWindow(make_plan(settings_path, demo=True))
    try:
        assert win2._active_preset_id == presets.BUILTIN_PRESET_ID
        assert win2._active_preset_name == presets.BUILTIN_PRESET_NAME
        assert presets.BUILTIN_PRESET_NAME in win2.windowTitle()
        assert win2.is_workspace_dirty() is False
        assert win2.workspace.active_tab_id == target_tab_id
        assert win2.controller.active_demo_source_id == "universal"
        assert win2.controller.primary_source() == PrimarySource("builtin_demo", "builtin_demo")
        assert win2.controller.virtual_engine is not None
        for vp in presets.default_virtuals():
            assert win2.controller.virtual_engine.error_for(vp.key) is None

        captured_active: dict[str, str] = {}

        def _inspect_sessions(dlg: PresetsDialog) -> int:
            captured_active["active_id"] = dlg._active_preset_id
            cur = dlg.list_widget.currentItem()
            captured_active["selected_text"] = cur.text() if cur else ""
            return int(QDialog.DialogCode.Rejected)

        monkeypatch.setattr(PresetsDialog, "exec", _inspect_sessions)
        win2.open_presets_dialog()
        assert captured_active["active_id"] == presets.BUILTIN_PRESET_ID
        assert presets.BUILTIN_PRESET_NAME in captured_active["selected_text"]
        qt_app.processEvents()
    finally:
        win2.shutdown()
