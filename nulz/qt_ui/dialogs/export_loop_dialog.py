"""Export Replay Loop dialog supporting CSV (with fx), MLG, and TRC formats."""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING

from PySide6.QtWidgets import (
    QDialog,
    QDialogButtonBox,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPushButton,
    QRadioButton,
    QVBoxLayout,
    QWidget,
)

from nulz import excerpt as replay_excerpt
from nulz.controller import DashboardController, format_replay_time
from nulz.qt_ui.services import resolve_dialog_service
from nulz.qt_ui.ui_ids import set_ui_ids

if TYPE_CHECKING:
    from nulz.qt_ui.services import DialogService


class ExportLoopDialog(QDialog):
    """Choose output format (CSV / MLG / TRC) and destination for the active replay loop."""

    def __init__(
        self,
        controller: DashboardController,
        *,
        default_dir: str = "",
        dialogs: DialogService | None = None,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._dialogs = dialogs
        self.controller = controller
        self._default_dir = default_dir.strip()
        self.setWindowTitle("Export Loop")
        self.setMinimumWidth(480)
        self.exported_path: Path | None = None

        player = controller.player
        start, stop = player.region() if player is not None else (0.0, 0.0)
        self._start = start
        self._stop = stop
        self._source_path = player.timeline.path if player is not None else Path("loop.mlg")
        self._source_kind = player.timeline.kind if player is not None else "MLG"

        root = QVBoxLayout(self)
        root.setSpacing(10)

        span = max(0.0, stop - start)
        range_lbl = QLabel(
            f"IN {format_replay_time(start)}  -  OUT {format_replay_time(stop)}  ({span:.1f} s)"
        )
        range_lbl.setStyleSheet("font-weight: 600;")
        root.addWidget(range_lbl)
        root.addWidget(self._build_format_box())
        root.addLayout(self._build_dest_row())

        self.error_label = QLabel("")
        self.error_label.setProperty("role", "error")
        self.error_label.hide()
        root.addWidget(self.error_label)

        box = QDialogButtonBox(QDialogButtonBox.StandardButton.Cancel, self)
        self.export_btn = box.addButton("Export", QDialogButtonBox.ButtonRole.AcceptRole)
        self.export_btn.setDefault(True)
        self.export_btn.clicked.connect(self._export)
        box.rejected.connect(self.reject)
        root.addWidget(box)

        self._update_default_path()
        set_ui_ids(
            [
                (self, "dialog.export_loop"),
                (self.csv_radio, "dialog.export_loop.csv_radio"),
                (self.mlg_radio, "dialog.export_loop.mlg_radio"),
                (self.trc_radio, "dialog.export_loop.trc_radio"),
                (self.path_edit, "dialog.export_loop.path"),
                (self.browse_btn, "dialog.export_loop.browse_btn"),
                (self.error_label, "dialog.export_loop.error"),
                (self.export_btn, "dialog.export_loop.export_btn"),
            ]
        )

    def _build_format_box(self) -> QGroupBox:
        fmt_box = QGroupBox("Output Format", self)
        fmt_layout = QVBoxLayout(fmt_box)
        self.csv_radio = QRadioButton(
            "CSV (.csv) - Decoded signals + active virtual (fx) parameters"
        )
        mlg_ok = self._source_kind == "MLG"
        trc_ok = self._source_kind == "TRC"
        self.mlg_radio = QRadioButton(
            "MLG (.mlg) - Binary MegaLogViewer recording with in-range markers"
            if mlg_ok
            else (
                f"MLG (.mlg) - Unavailable for {self._source_kind} source (requires .mlg recording)"
            )
        )
        self.trc_radio = QRadioButton(
            "TRC (.trc) - Raw PCAN-View CAN frames + sidecar markers"
            if trc_ok
            else (
                f"TRC (.trc) - Unavailable for {self._source_kind} source "
                "(requires raw .trc recording)"
            )
        )
        self.mlg_radio.setEnabled(mlg_ok)
        self.trc_radio.setEnabled(trc_ok)
        if not mlg_ok:
            self.mlg_radio.setToolTip(
                "MLG export preserves binary MLG blocks and is only available "
                "when replaying an .mlg recording."
            )
        if not trc_ok:
            self.trc_radio.setToolTip(
                "TRC export requires raw CAN frames, which are not stored inside "
                "decoded .mlg recordings."
            )
        self.csv_radio.setChecked(True)
        for radio in (self.csv_radio, self.mlg_radio, self.trc_radio):
            radio.toggled.connect(self._update_default_path)
            fmt_layout.addWidget(radio)
        return fmt_box

    def _build_dest_row(self) -> QHBoxLayout:
        dest_row = QHBoxLayout()
        self.path_edit = QLineEdit()
        dest_row.addWidget(self.path_edit, 1)
        self.browse_btn = QPushButton("Browse...")
        self.browse_btn.clicked.connect(self._browse)
        dest_row.addWidget(self.browse_btn)
        return dest_row

    def selected_suffix(self) -> str:
        if self.mlg_radio.isChecked():
            return ".mlg"
        if self.trc_radio.isChecked():
            return ".trc"
        return ".csv"

    def _update_default_path(self) -> None:
        suffix = self.selected_suffix()
        name = Path(
            replay_excerpt.default_name(self._source_path, self._start, self._stop)
        ).with_suffix(suffix)
        base_dir = (
            Path(self._default_dir)
            if self._default_dir and Path(self._default_dir).exists()
            else self._source_path.parent
        )
        self.path_edit.setText(str(base_dir / name.name))

    def _browse(self) -> None:
        suffix = self.selected_suffix()
        filters = {
            ".csv": "CSV files (*.csv)",
            ".mlg": "MegaLogViewer (*.mlg)",
            ".trc": "PEAK TRC (*.trc)",
        }[suffix]
        chosen, _ = resolve_dialog_service(self, self._dialogs).save_file(
            self,
            "Export Loop",
            self.path_edit.text(),
            filters,
        )
        if chosen:
            path = Path(chosen)
            if path.suffix.lower() != suffix:
                path = path.with_suffix(suffix)
            self.path_edit.setText(str(path))

    def _export(self) -> None:
        text = self.path_edit.text().strip()
        if not text:
            self.error_label.setText("Choose a destination file path.")
            self.error_label.show()
            return
        target = Path(text)
        if not self.controller.save_loop(target, force=True):
            self.error_label.setText("Replay is not ready to export.")
            self.error_label.show()
            return
        self.error_label.hide()
        self.exported_path = target
        self.accept()
