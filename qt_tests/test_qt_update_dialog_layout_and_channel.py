"""Offscreen PySide6 tests for UpdateDialog sizing, geometry clamping, and prerelease channel."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

from PySide6.QtCore import QPoint, QRect, QSize
from PySide6.QtGui import QGuiApplication
from PySide6.QtWidgets import QWidget

from nulz import GITHUB_REPO, PRODUCT_SLUG, settings
from nulz.plugins.catalog import PluginReleaseInfo, PluginUpdateInfo
from nulz.qt_ui.dialogs._update_dialog_ui import (
    UPDATE_DIALOG_DEFAULT_WIDTH,
    UPDATE_DIALOG_EXPANDED_HEIGHT,
    UPDATE_DIALOG_MIN_WIDTH,
    _rect_center,
    compute_clamped_dialog_geometry,
)
from nulz.qt_ui.dialogs.settings_dialog import SettingsDialog
from nulz.qt_ui.dialogs.update_dialog import UpdateDialog
from nulz.qt_ui.shell import DashboardMainWindow
from nulz.updater import (
    InstallSafetyState,
    PlatformTarget,
    ReleaseAsset,
    ReleaseInfo,
    SemVer,
    UpdateCheckResult,
    UpdateClient,
)
from qt_tests._qt_workbench_helpers import ensure_qt_app, make_plan


class _FakeScreen:
    """Minimal QScreen stub for deterministic single- and multi-monitor tests."""

    def __init__(self, geom: QRect, avail: QRect | None = None) -> None:
        self._geom = QRect(geom)
        self._avail = QRect(geom if avail is None else avail)

    def geometry(self) -> QRect:
        return QRect(self._geom)

    def availableGeometry(self) -> QRect:
        return QRect(self._avail)


def _patch_screens(screens: list[_FakeScreen], *, primary_index: int = 0) -> Any:
    def _screen_at(pt: QPoint) -> _FakeScreen | None:
        for scr in screens:
            if scr.geometry().contains(pt):
                return scr
        return None

    primary = screens[primary_index]
    return (
        mock.patch.object(QGuiApplication, "screens", return_value=screens),
        mock.patch.object(QGuiApplication, "primaryScreen", return_value=primary),
        mock.patch.object(QGuiApplication, "screenAt", side_effect=_screen_at),
    )


def _sample_app_result(*, channel: str = "prerelease") -> UpdateCheckResult:
    win_target = PlatformTarget("windows", "x64", True, "Windows (x64)")
    asset_name = f"{PRODUCT_SLUG}-v1.0.0-rc.28-windows-x64-setup.exe"
    rel = ReleaseInfo(
        tag_name="v1.0.0-rc.28",
        version="1.0.0-rc.28",
        semver=SemVer(1, 0, 0, ("rc", "28")),
        name="v1.0.0-rc.28",
        body="## Highlights\n- Wider update dialog\n- Prerelease default channel",
        html_url=f"https://github.com/{GITHUB_REPO}/releases/tag/v1.0.0-rc.28",
        prerelease=(channel == "prerelease"),
        published_at="2026-12-31T00:00:00Z",
        platform_asset=ReleaseAsset(
            name=asset_name,
            download_url=f"https://github.com/{GITHUB_REPO}/releases/download/v1.0.0-rc.28/{asset_name}",
            size=40 * 1024 * 1024,
        ),
        checksums_asset=ReleaseAsset(
            name="SHA256SUMS.txt",
            download_url=f"https://github.com/{GITHUB_REPO}/releases/download/v1.0.0-rc.28/SHA256SUMS.txt",
            size=256,
        ),
    )
    return UpdateCheckResult(
        current_version="1.0.0-rc.27",
        channel=channel,
        repo=GITHUB_REPO,
        platform_target=win_target,
        is_packaged=True,
        latest=rel,
        update_available=True,
        skipped=False,
        changelog_markdown=(
            "## v1.0.0-rc.28\n- Improved update dialog geometry\n- Prerelease auto-select"
        ),
    )


def _sample_plugin_updates() -> dict[str, PluginUpdateInfo]:
    def _make(pid: str, name: str, cur: str, new: str) -> PluginUpdateInfo:
        base = f"https://github.com/acme-org/{pid}/releases/download/v{new}"
        return PluginUpdateInfo(
            plugin_id=pid,
            installed_version=cur,
            latest_version=new,
            status="update_available",
            github_repo=f"acme-org/{pid}",
            display_name=name,
            release=PluginReleaseInfo(
                plugin_id=pid,
                github_repo=f"acme-org/{pid}",
                tag_name=f"v{new}",
                version=new,
                asset_name=f"{pid}-{new}.zip",
                asset_url=f"{base}/{pid}-{new}.zip",
                asset_size=2048,
                checksums_name="SHA256SUMS.txt",
                checksums_url=f"{base}/SHA256SUMS.txt",
                notes=f"### {name} v{new}\n- Performance improvements",
            ),
            changelog_markdown=f"### {name} v{new}\n- Performance improvements",
        )

    return {
        "acme.calpack": _make("acme.calpack", "Calibration Pack Pro", "1.13.0", "1.14.0"),
        "acme.logger": _make("acme.logger", "High-Speed Logger", "2.0.1", "2.1.0"),
    }


class QtUpdateDialogLayoutAndChannelTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.app = ensure_qt_app()

    def test_compute_clamped_dialog_geometry_single_multi_and_small_screens(self) -> None:
        # 1. Centered with frame decorations on a standard 1920x1080 screen.
        avail = QRect(0, 25, 1920, 1055)
        pos, size = compute_clamped_dialog_geometry(
            desired_size=QSize(720, 568),
            anchor_center=QPoint(960, 552),
            available_geometry=avail,
            frame_margins=(0, 28, 0, 0),
        )
        self.assertEqual(size, QSize(720, 568))
        frame = QRect(pos, QSize(size.width(), size.height() + 28))
        self.assertTrue(avail.contains(frame))
        self.assertEqual(_rect_center(frame), QPoint(960, 552))

        # 2. Negative-coordinate left monitor clamping near top-left edge.
        left_avail = QRect(-1920, 25, 1920, 1055)
        pos_l, size_l = compute_clamped_dialog_geometry(
            desired_size=QSize(720, 568),
            anchor_center=QPoint(-1850, 60),
            available_geometry=left_avail,
        )
        frame_l = QRect(pos_l, size_l)
        self.assertTrue(left_avail.contains(frame_l))
        self.assertEqual(frame_l.topLeft(), QPoint(-1920, 25))

        # 3. Right monitor clamping near bottom-right corner.
        right_avail = QRect(1920, 120, 1440, 900)
        pos_r, size_r = compute_clamped_dialog_geometry(
            desired_size=QSize(720, 568),
            anchor_center=QPoint(3350, 1010),
            available_geometry=right_avail,
        )
        frame_r = QRect(pos_r, size_r)
        self.assertTrue(right_avail.contains(frame_r))
        self.assertEqual(frame_r.right(), right_avail.right())
        self.assertEqual(frame_r.bottom(), right_avail.bottom())

        # 4. Small screen shrinks client size so decorated frame stays inside availableGeometry.
        small_avail = QRect(0, 0, 640, 480)
        pos_s, size_s = compute_clamped_dialog_geometry(
            desired_size=QSize(720, 568),
            anchor_center=QPoint(320, 240),
            available_geometry=small_avail,
            frame_margins=(0, 28, 0, 0),
        )
        self.assertEqual(size_s, QSize(640, 452))
        self.assertEqual(pos_s, QPoint(0, 0))
        self.assertTrue(
            small_avail.contains(QRect(pos_s, QSize(size_s.width(), size_s.height() + 28)))
        )

        # 5. Repeated re-centering from _rect_center has zero 1-px drift for +/- coords & parity.
        for rect in (
            QRect(101, 50, 720, 568),
            QRect(100, 51, 721, 569),
            QRect(-1819, -500, 720, 568),
            QRect(-1820, -501, 721, 569),
        ):
            wide_avail = QRect(-3000, -1000, 6000, 3000)
            p2, s2 = compute_clamped_dialog_geometry(
                desired_size=rect.size(),
                anchor_center=_rect_center(rect),
                available_geometry=wide_avail,
            )
            self.assertEqual(QRect(p2, s2), rect)

    def test_update_dialog_opens_wide_centered_and_stable_across_results_and_download(
        self,
    ) -> None:
        avail = QRect(0, 25, 1920, 1055)
        fake_scr = _FakeScreen(QRect(0, 0, 1920, 1080), avail)
        p1, p2, p3 = _patch_screens([fake_scr])
        parent = QWidget()
        parent.setGeometry(400, 190, 1120, 720)
        parent_center = _rect_center(parent.frameGeometry())

        safety_box = [InstallSafetyState()]
        client = UpdateClient(
            repo=GITHUB_REPO,
            current_version="1.0.0-rc.27",
            platform_target=PlatformTarget("windows", "x64", True, "Windows (x64)"),
            is_packaged=True,
        )

        with p1, p2, p3:
            dlg = UpdateDialog(
                auto_check_updates=True,
                update_channel="prerelease",
                auto_start_check=False,
                client=client,
                safety_provider=lambda: safety_box[0],
                parent=parent,
            )
            try:
                dlg.show()
                self.app.processEvents()
                # Compact initial state is already wide (700-740 px) and centered on parent.
                self.assertGreaterEqual(dlg.width(), UPDATE_DIALOG_MIN_WIDTH)
                self.assertLessEqual(dlg.width(), 740)
                self.assertEqual(dlg.width(), UPDATE_DIALOG_DEFAULT_WIDTH)
                self.assertTrue(avail.contains(dlg.frameGeometry()))
                init_center = _rect_center(dlg.frameGeometry())
                self.assertLessEqual(abs(init_center.x() - parent_center.x()), 1)
                self.assertLessEqual(abs(init_center.y() - parent_center.y()), 1)

                # Receiving app + plugin check results expands cleanly without drifting off-center.
                dlg._plugin_updates = _sample_plugin_updates()
                dlg._plugin_updates_channel = "prerelease"
                dlg._render_result(_sample_app_result(channel="prerelease"))
                self.app.processEvents()
                self.assertGreaterEqual(dlg.width(), 700)
                self.assertLessEqual(dlg.width(), 740)
                self.assertGreaterEqual(dlg.height(), 560)
                self.assertLessEqual(dlg.height(), 580)
                self.assertEqual(dlg.height(), UPDATE_DIALOG_EXPANDED_HEIGHT)
                self.assertGreaterEqual(dlg.updates_section.height(), 100)
                self.assertGreaterEqual(dlg.notes_browser.height(), 120)
                self.assertTrue(avail.contains(dlg.frameGeometry()))
                expanded_center = _rect_center(dlg.frameGeometry())
                self.assertLessEqual(abs(expanded_center.x() - parent_center.x()), 1)
                self.assertLessEqual(abs(expanded_center.y() - parent_center.y()), 1)
                pos_before_dl = dlg.pos()
                size_before_dl = dlg.size()

                # Starting download shows progress bar/detail without shifting center or bounds.
                with mock.patch("nulz.qt_ui.dialogs._update_dialog_app.threading.Thread"):
                    dlg.start_download(auto_install=True)
                self.app.processEvents()
                self.assertFalse(dlg.progress_bar.isHidden())
                self.assertFalse(dlg.progress_detail.isHidden())
                self.assertTrue(avail.contains(dlg.frameGeometry()))
                dl_center = _rect_center(dlg.frameGeometry())
                self.assertLessEqual(abs(dl_center.x() - parent_center.x()), 1)
                self.assertLessEqual(abs(dl_center.y() - parent_center.y()), 1)
                self.assertEqual(dlg.pos(), pos_before_dl)
                self.assertEqual(dlg.size(), size_before_dl)

                # Showing safety banner also keeps centering and bounds stable.
                safety_box[0] = InstallSafetyState(recording=True, live_connected=True)
                dlg._sync_ui_state()
                self.app.processEvents()
                self.assertFalse(dlg.safety_banner.isHidden())
                self.assertTrue(avail.contains(dlg.frameGeometry()))
                banner_center = _rect_center(dlg.frameGeometry())
                self.assertLessEqual(abs(banner_center.x() - parent_center.x()), 1)
                self.assertLessEqual(abs(banner_center.y() - parent_center.y()), 1)
            finally:
                dlg._downloading = False
                dlg.reject()
                dlg.deleteLater()
                parent.deleteLater()

    def test_update_dialog_clamps_multi_monitor_small_screen_and_minimized_parent(self) -> None:
        left_avail = QRect(-1920, 25, 1920, 1055)
        primary_avail = QRect(0, 25, 1920, 1055)
        right_avail = QRect(1920, 120, 1440, 900)
        screens = [
            _FakeScreen(QRect(-1920, 0, 1920, 1080), left_avail),
            _FakeScreen(QRect(0, 0, 1920, 1080), primary_avail),
            _FakeScreen(QRect(1920, 120, 1440, 900), right_avail),
        ]
        p1, p2, p3 = _patch_screens(screens, primary_index=1)
        client = UpdateClient(
            repo=GITHUB_REPO,
            current_version="1.0.0-rc.27",
            platform_target=PlatformTarget("windows", "x64", True, "Windows (x64)"),
            is_packaged=True,
        )

        # 1. Parent near top-left of negative-coordinate left monitor -> clamped inside left screen.
        parent_left = QWidget()
        parent_left.setGeometry(-1900, 30, 480, 380)
        with p1, p2, p3:
            dlg_left = UpdateDialog(
                initial_result=_sample_app_result(),
                initial_plugin_updates=_sample_plugin_updates(),
                auto_start_check=False,
                client=client,
                parent=parent_left,
            )
            try:
                dlg_left.show()
                self.app.processEvents()
                self.assertTrue(left_avail.contains(dlg_left.frameGeometry()))
                self.assertGreaterEqual(dlg_left.frameGeometry().left(), left_avail.left())
                self.assertGreaterEqual(dlg_left.frameGeometry().top(), left_avail.top())
            finally:
                dlg_left.reject()
                dlg_left.deleteLater()
                parent_left.deleteLater()

        # 2. Parent near bottom-right of offset right monitor -> stays strictly inside right screen.
        parent_right = QWidget()
        parent_right.setGeometry(2980, 680, 420, 360)
        p1b, p2b, p3b = _patch_screens(screens, primary_index=1)
        with p1b, p2b, p3b:
            dlg_right = UpdateDialog(
                initial_result=_sample_app_result(),
                initial_plugin_updates=_sample_plugin_updates(),
                auto_start_check=False,
                client=client,
                parent=parent_right,
            )
            try:
                dlg_right.show()
                self.app.processEvents()
                self.assertTrue(right_avail.contains(dlg_right.frameGeometry()))
                with mock.patch("nulz.qt_ui.dialogs._update_dialog_app.threading.Thread"):
                    dlg_right.start_download(auto_install=True)
                self.app.processEvents()
                self.assertTrue(right_avail.contains(dlg_right.frameGeometry()))
            finally:
                dlg_right._downloading = False
                dlg_right.reject()
                dlg_right.deleteLater()
                parent_right.deleteLater()

        # 3. Small screen (640x480) shrinks dialog so frame stays strictly inside bounds.
        small_avail = QRect(0, 0, 640, 480)
        sp1, sp2, sp3 = _patch_screens([_FakeScreen(small_avail, small_avail)])
        with sp1, sp2, sp3:
            dlg_small = UpdateDialog(
                initial_result=_sample_app_result(),
                initial_plugin_updates=_sample_plugin_updates(),
                auto_start_check=False,
                client=client,
            )
            try:
                dlg_small.show()
                self.app.processEvents()
                self.assertTrue(small_avail.contains(dlg_small.frameGeometry()))
                self.assertLessEqual(dlg_small.width(), 640)
                self.assertLessEqual(dlg_small.height(), 480)
            finally:
                dlg_small.reject()
                dlg_small.deleteLater()

        # 4. Minimized parent (e.g. Windows -32000,-32000) falls back to active screen center.
        parent_min = QWidget()
        parent_min.setGeometry(-32000, -32000, 1000, 700)
        mp1, mp2, mp3 = _patch_screens(screens, primary_index=1)
        with mp1, mp2, mp3, mock.patch.object(parent_min, "isMinimized", return_value=True):
            dlg_min = UpdateDialog(
                initial_result=_sample_app_result(),
                auto_start_check=False,
                client=client,
                parent=parent_min,
            )
            try:
                dlg_min.show()
                self.app.processEvents()
                self.assertTrue(primary_avail.contains(dlg_min.frameGeometry()))
                self.assertEqual(_rect_center(dlg_min.frameGeometry()), _rect_center(primary_avail))
            finally:
                dlg_min.reject()
                dlg_min.deleteLater()
                parent_min.deleteLater()

    def test_update_dialog_preserves_manual_drag_and_clamps_on_growth(self) -> None:
        avail = QRect(0, 25, 1920, 1055)
        p1, p2, p3 = _patch_screens([_FakeScreen(QRect(0, 0, 1920, 1080), avail)])
        parent = QWidget()
        parent.setGeometry(400, 200, 1120, 700)
        client = UpdateClient(
            repo=GITHUB_REPO,
            current_version="1.0.0-rc.27",
            platform_target=PlatformTarget("windows", "x64", True, "Windows (x64)"),
            is_packaged=True,
        )

        with p1, p2, p3:
            dlg = UpdateDialog(
                auto_start_check=False,
                client=client,
                parent=parent,
            )
            try:
                dlg.show()
                self.app.processEvents()
                # Simulate operator dragging the dialog near the bottom-left corner.
                dlg.move(80, 820)
                self.app.processEvents()
                self.assertTrue(dlg._geom.user_moved)

                # Results expand height -> keeps user's X area (not snapping back to parent X),
                # while clamping bottom edge inside availableGeometry.
                dlg._render_result(_sample_app_result())
                self.app.processEvents()
                self.assertTrue(avail.contains(dlg.frameGeometry()))
                self.assertLess(dlg.frameGeometry().left(), 200)
                self.assertLessEqual(dlg.frameGeometry().bottom(), avail.bottom())
            finally:
                dlg.reject()
                dlg.deleteLater()
                parent.deleteLater()

    def test_update_dialog_compact_hidpi_margins_no_overflow_and_post_show_settle(self) -> None:
        client = UpdateClient(
            repo=GITHUB_REPO,
            current_version="1.0.0-rc.27",
            platform_target=PlatformTarget("windows", "x64", True, "Windows (x64)"),
            is_packaged=True,
        )
        cases = (
            (QRect(0, 0, 640, 480), (0, 0, 0, 0), 1.0),
            (QRect(0, 0, 640, 480), (8, 32, 8, 8), 1.0),
            (QRect(0, 0, 910, 470), (8, 32, 8, 8), 1.25),
            (QRect(0, 0, 1024, 536), (8, 32, 8, 8), 1.5),
        )
        for avail, margins, font_scale in cases:
            with self.subTest(avail=avail, margins=margins, font_scale=font_scale):
                p1, p2, p3 = _patch_screens([_FakeScreen(avail, avail)])
                with (
                    p1,
                    p2,
                    p3,
                    mock.patch(
                        "nulz.qt_ui.dialogs._update_dialog_geometry.dialog_frame_margins",
                        return_value=margins,
                    ),
                ):
                    dlg = UpdateDialog(
                        initial_result=_sample_app_result(),
                        initial_plugin_updates=_sample_plugin_updates(),
                        auto_start_check=False,
                        client=client,
                        safety_provider=lambda: InstallSafetyState(
                            recording=True, live_connected=True
                        ),
                    )
                    try:
                        if font_scale > 1.0:
                            f = dlg.font()
                            f.setPointSizeF(max(9.0, f.pointSizeF()) * font_scale)
                            dlg.setFont(f)
                        dlg.show()
                        self.app.processEvents()
                        with mock.patch("nulz.qt_ui.dialogs._update_dialog_app.threading.Thread"):
                            dlg.start_download(auto_install=True)
                        self.app.processEvents()
                        frame_w = dlg.width() + margins[0] + margins[2]
                        frame_h = dlg.height() + margins[1] + margins[3]
                        frame_rect = QRect(dlg.pos(), QSize(frame_w, frame_h))
                        self.assertTrue(
                            avail.contains(frame_rect),
                            msg=f"frame {frame_rect} overflowed avail {avail}",
                        )
                        self.assertGreater(dlg.updates_section.height(), 0)
                        self.assertGreater(dlg.notes_browser.height(), 0)
                    finally:
                        dlg._downloading = False
                        dlg.reject()
                        dlg.deleteLater()

        # Post-show settle pass re-applies bounds once real WM decorations appear.
        avail = QRect(0, 0, 800, 600)
        p1, p2, p3 = _patch_screens([_FakeScreen(avail, avail)])
        margin_seq = iter([(0, 0, 0, 0), (0, 0, 0, 0), (8, 36, 8, 8), (8, 36, 8, 8)])
        with (
            p1,
            p2,
            p3,
            mock.patch(
                "nulz.qt_ui.dialogs._update_dialog_geometry.dialog_frame_margins",
                side_effect=lambda _d: next(margin_seq, (8, 36, 8, 8)),
            ),
        ):
            dlg_settle = UpdateDialog(
                initial_result=_sample_app_result(),
                auto_start_check=False,
                client=client,
            )
            try:
                dlg_settle.show()
                self.app.processEvents()
                self.assertFalse(dlg_settle._geom.settling)
                self.assertFalse(dlg_settle._geom.user_moved)
                self.assertFalse(dlg_settle._geom.user_resized)
                frame = QRect(
                    dlg_settle.pos(),
                    QSize(dlg_settle.width() + 16, dlg_settle.height() + 44),
                )
                self.assertTrue(avail.contains(frame))
            finally:
                dlg_settle.reject()
                dlg_settle.deleteLater()

    def test_update_dialog_drag_outer_second_monitor_user_height_and_no_intermediate_overflow(
        self,
    ) -> None:
        left_avail = QRect(0, 0, 1920, 1080)
        right_avail = QRect(1920, 180, 1440, 900)
        screens = [
            _FakeScreen(left_avail, left_avail),
            _FakeScreen(right_avail, right_avail),
        ]
        p1, p2, p3 = _patch_screens(screens, primary_index=0)
        parent = QWidget()
        parent.setGeometry(200, 150, 1100, 720)
        client = UpdateClient(
            repo=GITHUB_REPO,
            current_version="1.0.0-rc.27",
            platform_target=PlatformTarget("windows", "x64", True, "Windows (x64)"),
            is_packaged=True,
        )

        with p1, p2, p3:
            # 1. Dragged past outer edge of right monitor (center offscreen -> screenAt=None):
            #    must clamp on the right monitor instead of teleporting back to parent's left one.
            dlg_drag = UpdateDialog(auto_start_check=False, client=client, parent=parent)
            try:
                dlg_drag.show()
                self.app.processEvents()
                dlg_drag.move(3050, 300)
                self.app.processEvents()
                self.assertTrue(dlg_drag._geom.user_moved)

                dlg_drag._render_result(_sample_app_result())
                self.app.processEvents()
                self.assertTrue(right_avail.contains(dlg_drag.frameGeometry()))
                self.assertFalse(left_avail.contains(dlg_drag.frameGeometry()))
            finally:
                dlg_drag.reject()
                dlg_drag.deleteLater()

            # 2. User-resized expanded height persists across expanded -> compact -> expanded,
            #    and _render_result() never emits intermediate resizeEvents or overflows bottom.
            dlg_flow = UpdateDialog(auto_start_check=False, client=client, parent=parent)
            try:
                dlg_flow.show()
                self.app.processEvents()
                # Move near bottom edge on primary monitor and record every geometry during render.
                dlg_flow.move(500, 900)
                self.app.processEvents()
                self.assertFalse(dlg_flow._geom.user_resized)

                observed_bottoms: list[int] = []
                orig_resize_event = dlg_flow.resizeEvent

                def _spy_resize(ev: Any) -> None:
                    orig_resize_event(ev)
                    observed_bottoms.append(dlg_flow.frameGeometry().bottom())

                with mock.patch.object(dlg_flow, "resizeEvent", side_effect=_spy_resize):
                    dlg_flow._render_result(_sample_app_result())
                    self.app.processEvents()
                self.assertFalse(dlg_flow._geom.user_resized)
                self.assertTrue(left_avail.contains(dlg_flow.frameGeometry()))
                for bottom in observed_bottoms:
                    self.assertLessEqual(bottom, left_avail.bottom())

                # User manually resizes expanded dialog to 820x700 -> survives Check Again cycle.
                dlg_flow.resize(820, 700)
                self.app.processEvents()
                self.assertTrue(dlg_flow._geom.user_resized)
                self.assertEqual(dlg_flow._geom.user_expanded_height, 700)

                with mock.patch("nulz.qt_ui.dialogs.update_dialog.threading.Thread"):
                    dlg_flow.start_check()
                self.app.processEvents()
                self.assertLess(dlg_flow.height(), 400)

                dlg_flow._render_result(_sample_app_result())
                self.app.processEvents()
                self.assertEqual(dlg_flow.width(), 820)
                self.assertEqual(dlg_flow.height(), 700)
                self.assertTrue(left_avail.contains(dlg_flow.frameGeometry()))
            finally:
                dlg_flow.reject()
                dlg_flow.deleteLater()
                parent.deleteLater()

    def test_prerelease_channel_auto_selected_and_manual_stable_override_persists_in_ui(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)

            # 1. Fresh config on a prerelease build defaults to "prerelease" (explicit=False).
            fresh_path = root / "fresh-settings.json"
            with mock.patch("nulz.__version__", "1.0.0-rc.28"):
                win = DashboardMainWindow(make_plan(fresh_path))
                try:
                    self.app.processEvents()
                    self.assertEqual(win.controller.settings.update_channel, "prerelease")
                    self.assertFalse(win.controller.settings.update_channel_explicit)

                    # Default UpdateDialog & SettingsDialog reflect "prerelease".
                    dlg_default = UpdateDialog(auto_start_check=False, parent=win)
                    try:
                        self.assertEqual(dlg_default.channel_combo.currentData(), "prerelease")
                    finally:
                        dlg_default.reject()
                        dlg_default.deleteLater()

                    sdlg = SettingsDialog(
                        theme="dark",
                        channel="PCAN_USBBUS1",
                        ack=True,
                        demo=True,
                        record_trc=False,
                        update_channel=win.controller.settings.update_channel,
                        parent=win,
                    )
                    try:
                        self.assertEqual(sdlg.update_channel_combo.currentData(), "prerelease")
                    finally:
                        sdlg.deleteLater()
                finally:
                    win.shutdown()
                    win.deleteLater()
                    self.app.processEvents()

            # 2. Legacy config with auto-written "stable" (no explicit flag) upgrades cleanly to
            #    "prerelease" on an RC build; unrelated preference edits keep explicit=False;
            #    manual switch to "stable" persists explicit=True and survives reload.
            legacy_path = root / "legacy-settings.json"
            legacy_path.write_text(
                json.dumps({"version": 2, "update_channel": "stable"}),
                encoding="utf-8",
            )
            with mock.patch("nulz.__version__", "1.0.0-rc.28"):
                win2 = DashboardMainWindow(make_plan(legacy_path))
                try:
                    self.app.processEvents()
                    self.assertEqual(win2.controller.settings.update_channel, "prerelease")
                    self.assertFalse(win2.controller.settings.update_channel_explicit)

                    # Toggling auto_check_updates without changing channel keeps explicit=False.
                    win2._save_update_preferences(False, "prerelease", "")
                    self.assertEqual(win2.controller.settings.update_channel, "prerelease")
                    self.assertFalse(win2.controller.settings.update_channel_explicit)

                    # Saving an unrelated SettingsDialog change also keeps explicit=False.
                    sdlg_unrelated = SettingsDialog(
                        theme="dark",
                        channel="PCAN_USBBUS1",
                        ack=True,
                        demo=True,
                        record_trc=False,
                        update_channel=win2.controller.settings.update_channel,
                        parent=win2,
                    )
                    try:
                        sdlg_unrelated.fps_check.setChecked(True)
                        sdlg_unrelated._on_apply()
                        assert sdlg_unrelated.result_value is not None
                        win2._apply_settings_result(
                            sdlg_unrelated.result_value,
                            prev_demo=True,
                            prev_conn=win2._current_connection_snapshot(),
                        )
                        self.assertEqual(win2.controller.settings.update_channel, "prerelease")
                        self.assertFalse(win2.controller.settings.update_channel_explicit)
                    finally:
                        sdlg_unrelated.deleteLater()

                    # Manual channel change inside UpdateDialog persists explicit "stable".
                    dlg_switch = UpdateDialog(
                        auto_check_updates=False,
                        update_channel=win2.controller.settings.update_channel,
                        auto_start_check=False,
                        on_save_preferences=win2._save_update_preferences,
                        parent=win2,
                    )
                    try:
                        with mock.patch.object(dlg_switch, "start_check"):
                            stable_idx = dlg_switch.channel_combo.findData("stable")
                            dlg_switch.channel_combo.setCurrentIndex(stable_idx)
                        self.assertEqual(win2.controller.settings.update_channel, "stable")
                        self.assertTrue(win2.controller.settings.update_channel_explicit)
                    finally:
                        dlg_switch.reject()
                        dlg_switch.deleteLater()

                    win2.controller.flush_settings(timeout=2.0)
                finally:
                    win2.shutdown()
                    win2.deleteLater()
                    self.app.processEvents()

                # Reloading on a prerelease build respects the explicit "stable" selection.
                reloaded = settings.load(legacy_path)
                self.assertEqual(reloaded.update_channel, "stable")
                self.assertTrue(reloaded.update_channel_explicit)

                win3 = DashboardMainWindow(make_plan(legacy_path))
                try:
                    self.app.processEvents()
                    self.assertEqual(win3.controller.settings.update_channel, "stable")
                    self.assertTrue(win3.controller.settings.update_channel_explicit)

                    # Changing an unrelated setting in SettingsDialog preserves explicit "stable".
                    sdlg2 = SettingsDialog(
                        theme="dark",
                        channel="PCAN_USBBUS1",
                        ack=True,
                        demo=True,
                        record_trc=False,
                        update_channel=win3.controller.settings.update_channel,
                        parent=win3,
                    )
                    try:
                        self.assertEqual(sdlg2.update_channel_combo.currentData(), "stable")
                        sdlg2.fps_check.setChecked(True)
                        sdlg2._on_apply()
                        assert sdlg2.result_value is not None
                        win3._apply_settings_result(
                            sdlg2.result_value,
                            prev_demo=True,
                            prev_conn=win3._current_connection_snapshot(),
                        )
                        self.assertEqual(win3.controller.settings.update_channel, "stable")
                        self.assertTrue(win3.controller.settings.update_channel_explicit)
                    finally:
                        sdlg2.deleteLater()
                finally:
                    win3.shutdown()
                    win3.deleteLater()
                    self.app.processEvents()

            # 3. Stable build defaults cleanly to "stable" on fresh or non-explicit prerelease file.
            stable_path = root / "stable-settings.json"
            stable_path.write_text(
                json.dumps(
                    {
                        "version": 2,
                        "update_channel": "prerelease",
                        "update_channel_explicit": False,
                    }
                ),
                encoding="utf-8",
            )
            with mock.patch("nulz.__version__", "1.0.0"):
                win_stable = DashboardMainWindow(make_plan(stable_path))
                try:
                    self.app.processEvents()
                    self.assertEqual(win_stable.controller.settings.update_channel, "stable")
                    self.assertFalse(win_stable.controller.settings.update_channel_explicit)
                finally:
                    win_stable.shutdown()
                    win_stable.deleteLater()
                    self.app.processEvents()


if __name__ == "__main__":
    unittest.main()
