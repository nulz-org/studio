#!/usr/bin/env python3
"""Create a minimal source package for the Windows PCAN dashboard."""

from __future__ import annotations

import argparse
import os
from pathlib import Path
import sys
import tempfile
import zipfile

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from tools.can_dashboard import PRODUCT_NAME, PRODUCT_SLUG, __version__
from tools.can_dashboard.package_locks import TARGET_BY_NAME, bootstrap_text
from tools.logs import can_telemetry
from tools.version_index import python_version

PYTHON_VERSION = python_version()
LOCK_TARGET = TARGET_BY_NAME["windows"]
SOURCE_BUILDS = ",".join(LOCK_TARGET.sources)

PACKAGE_ROOT = f"{PRODUCT_SLUG}-v{__version__}"
# The modules that the launchers import, the wire schemas and the
# configuration frames they read, and the dashboard documentation. The
# decoder loads the frozen schema of every historical endpoint at start.
ENTRY_POINTS = (
    "tools/can_dashboard/app.py",
    "tools/can_dashboard/windows_launcher.py",
    "tools/logs/trc_to_mlg.py",
)
DATA_FILES = (
    "patches/can-telemetry-schema.json",
    *(
        path.relative_to(ROOT).as_posix()
        for path in can_telemetry.HISTORICAL_SCHEMAS
    ),
    "patches/can-telemetry-configurations.json",
)
DOCUMENTATION = ("tools/can_dashboard/README.md",)
SOURCE_FILES = (
    *DATA_FILES,
    "tools/logs/__init__.py",
    "tools/logs/can_telemetry.py",
    "tools/logs/can_telemetry_schema.py",
    "tools/logs/mlvlg.py",
    "tools/logs/peak_trc_audit.py",
    "tools/logs/trc_to_mlg.py",
    "tools/can_dashboard/__init__.py",
    "tools/can_dashboard/acceleration.py",
    "tools/can_dashboard/app.py",
    "tools/can_dashboard/channels.py",
    "tools/can_dashboard/cli.py",
    "tools/can_dashboard/controller.py",
    "tools/can_dashboard/controller_pages.py",
    "tools/can_dashboard/controller_recording.py",
    "tools/can_dashboard/controller_replay.py",
    "tools/can_dashboard/controller_types.py",
    "tools/can_dashboard/descriptions.py",
    "tools/can_dashboard/events.py",
    "tools/can_dashboard/excerpt.py",
    "tools/can_dashboard/extensions.py",
    "tools/can_dashboard/inbox.py",
    "tools/can_dashboard/live_feed.py",
    "tools/can_dashboard/logfile.py",
    "tools/can_dashboard/model.py",
    "tools/can_dashboard/presentation.py",
    "tools/can_dashboard/presets.py",
    "tools/can_dashboard/qt_ui/__init__.py",
    "tools/can_dashboard/qt_ui/card_base.py",
    "tools/can_dashboard/qt_ui/chrome.py",
    "tools/can_dashboard/qt_ui/dialogs/__init__.py",
    "tools/can_dashboard/qt_ui/dialogs/colors_dialog.py",
    "tools/can_dashboard/qt_ui/dialogs/dynamic_page_dialog.py",
    "tools/can_dashboard/qt_ui/dialogs/events_dialog.py",
    "tools/can_dashboard/qt_ui/dialogs/export_loop_dialog.py",
    "tools/can_dashboard/qt_ui/dialogs/live_feed_dialog.py",
    "tools/can_dashboard/qt_ui/dialogs/presets_dialog.py",
    "tools/can_dashboard/qt_ui/dialogs/protocol_info_dialog.py",
    "tools/can_dashboard/qt_ui/dialogs/settings_dialog.py",
    "tools/can_dashboard/qt_ui/dialogs/virtuals_dialog.py",
    "tools/can_dashboard/qt_ui/dialogs/widget_editor.py",
    "tools/can_dashboard/qt_ui/docks.py",
    "tools/can_dashboard/qt_ui/grid.py",
    "tools/can_dashboard/qt_ui/icons.py",
    "tools/can_dashboard/qt_ui/launch.py",
    "tools/can_dashboard/qt_ui/menubar.py",
    "tools/can_dashboard/qt_ui/replay_bar.py",
    "tools/can_dashboard/qt_ui/rom/__init__.py",
    "tools/can_dashboard/qt_ui/rom/card_2d.py",
    "tools/can_dashboard/qt_ui/rom/card_3d.py",
    "tools/can_dashboard/qt_ui/rom/card_params.py",
    "tools/can_dashboard/qt_ui/rom/dialogs.py",
    "tools/can_dashboard/qt_ui/rom/heatmap.py",
    "tools/can_dashboard/qt_ui/rom/plugin.py",
    "tools/can_dashboard/qt_ui/rom/table_canvas.py",
    "tools/can_dashboard/qt_ui/rom/tree_dock.py",
    "tools/can_dashboard/qt_ui/rom/widgets.py",
    "tools/can_dashboard/qt_ui/shell.py",
    "tools/can_dashboard/qt_ui/tab_bar.py",
    "tools/can_dashboard/qt_ui/theme.py",
    "tools/can_dashboard/qt_ui/widgets/__init__.py",
    "tools/can_dashboard/qt_ui/widgets/bars.py",
    "tools/can_dashboard/qt_ui/widgets/channel_table.py",
    "tools/can_dashboard/qt_ui/widgets/number_scale.py",
    "tools/can_dashboard/qt_ui/widgets/time_plot.py",
    "tools/can_dashboard/qt_ui/widgets/timers.py",
    "tools/can_dashboard/recording.py",
    "tools/can_dashboard/raw_log.py",
    "tools/can_dashboard/replay.py",
    "tools/can_dashboard/rom/__init__.py",
    "tools/can_dashboard/rom/checksums.py",
    "tools/can_dashboard/rom/defs.py",
    "tools/can_dashboard/rom/engine.py",
    "tools/can_dashboard/rom/ops.py",
    "tools/can_dashboard/rom/tracker.py",
    "tools/can_dashboard/runtime.py",
    "tools/can_dashboard/selected_map.py",
    "tools/can_dashboard/settings.py",
    "tools/can_dashboard/sources.py",
    "tools/can_dashboard/stock.py",
    "tools/can_dashboard/virtuals.py",
    "tools/can_dashboard/windows_launcher.py",
    "tools/can_dashboard/workspace.py",
    "tools/can_dashboard/README.md",
)

INSTALL_CMD = rf"""@echo off
setlocal
set "NONINTERACTIVE=0"
if /i "%~1"=="--noninteractive" set "NONINTERACTIVE=1"
cd /d "%~dp0"
where py >nul 2>nul
if errorlevel 1 (
  echo Python launcher was not found. Install 64-bit Python {PYTHON_VERSION} from python.org.
  if "%NONINTERACTIVE%"=="0" pause
  exit /b 1
)
py -{PYTHON_VERSION} -c "import struct, sys; raise SystemExit(0 if struct.calcsize('P') * 8 == 64 else 1)"
if errorlevel 1 (
  echo 64-bit Python {PYTHON_VERSION} is required. Install 64-bit Python {PYTHON_VERSION} from python.org.
  if "%NONINTERACTIVE%"=="0" pause
  exit /b 1
)
py -{PYTHON_VERSION} -m venv .venv
if errorlevel 1 goto :failed
".venv\Scripts\python.exe" -m pip install --disable-pip-version-check --require-hashes --no-deps --only-binary :all: -r bootstrap-requirements.txt
if errorlevel 1 goto :failed
".venv\Scripts\python.exe" -m pip install --disable-pip-version-check --require-hashes --no-deps --no-build-isolation --only-binary :all: --no-binary {SOURCE_BUILDS} -r requirements.txt
if errorlevel 1 goto :failed
".venv\Scripts\python.exe" -m pip check
if errorlevel 1 goto :failed
echo.
echo Installation complete. Run run-dashboard.cmd.
if "%NONINTERACTIVE%"=="0" pause
exit /b 0
:failed
echo.
echo Installation failed.
if "%NONINTERACTIVE%"=="0" pause
exit /b 1
"""

RUN_CMD = rf"""@echo off
setlocal
cd /d "%~dp0"
if not exist ".venv\Scripts\pythonw.exe" (
  echo Run install.cmd first.
  pause
  exit /b 1
)
start "{PRODUCT_NAME}" ".venv\Scripts\pythonw.exe" -m tools.can_dashboard.windows_launcher --channel PCAN_USBBUS1 --bitrate 500000 --can-id 0x6F0 --profile tuning --tick-divisor 1 %*
"""

CONVERT_TRC_CMD = r"""@echo off
setlocal
cd /d "%~dp0"
if not exist ".venv\Scripts\python.exe" (
  echo Run install.cmd first.
  pause
  exit /b 1
)
".venv\Scripts\python.exe" -m tools.logs.trc_to_mlg %*
if errorlevel 1 pause
"""


def _write_member(archive, name, content):
    member = zipfile.ZipInfo(
        f"{PACKAGE_ROOT}/{name}",
        date_time=(1980, 1, 1, 0, 0, 0),
    )
    member.compress_type = zipfile.ZIP_DEFLATED
    member.external_attr = 0o100644 << 16
    archive.writestr(member, content)


def build_package(output, *, force=False):
    output = Path(output)
    if output.exists() and not force:
        raise FileExistsError(f"output already exists: {output}")
    output.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(
        prefix=output.name + ".",
        suffix=".tmp",
        dir=output.parent,
        delete=False,
    ) as temporary:
        temporary_path = Path(temporary.name)
    try:
        with zipfile.ZipFile(
            temporary_path,
            "w",
            compression=zipfile.ZIP_DEFLATED,
            compresslevel=9,
        ) as archive:
            for relative in SOURCE_FILES:
                source = ROOT / relative
                if not source.is_file():
                    raise FileNotFoundError(source)
                _write_member(archive, relative, source.read_bytes())
            lock = (ROOT / LOCK_TARGET.lock).read_text(encoding="utf-8")
            generated = {
                "requirements.txt": lock,
                "bootstrap-requirements.txt": bootstrap_text(LOCK_TARGET, lock),
                "install.cmd": INSTALL_CMD,
                "run-dashboard.cmd": RUN_CMD,
                "convert-trc-to-mlg.cmd": CONVERT_TRC_CMD,
                "VERSION.txt": __version__ + "\n",
            }
            for name, content in generated.items():
                _write_member(archive, name, content.encode("utf-8"))
        os.replace(temporary_path, output)
    except Exception:
        temporary_path.unlink(missing_ok=True)
        raise
    return output


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--version",
        action="version",
        version=f"%(prog)s {__version__}",
    )
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--force", action="store_true")
    args = parser.parse_args(argv)
    output = build_package(args.output, force=args.force)
    print(f"status=PASS output={output} bytes={output.stat().st_size}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
