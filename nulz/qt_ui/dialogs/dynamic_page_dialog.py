"""ECU Dynamic Page selection and status dialog."""

from __future__ import annotations

from PySide6.QtCore import QTimer
from PySide6.QtWidgets import (
    QButtonGroup,
    QCheckBox,
    QDialog,
    QGridLayout,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QRadioButton,
    QVBoxLayout,
    QWidget,
)

from tools.can_dashboard.controller import DashboardController, offered_configurations


class DynamicPageDialog(QDialog):
    """Select SH7059 dynamic page configuration and inspect echo / restart-resend status."""

    def __init__(
        self,
        controller: DashboardController,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.controller = controller
        self.setWindowTitle("ECU Dynamic Page")
        self.setMinimumWidth(520)

        root = QVBoxLayout(self)
        root.setSpacing(10)

        diag_box = QGroupBox("Dynamic Page Diagnostics", self)
        grid = QGridLayout(diag_box)
        self._diag_labels: dict[str, QLabel] = {}
        fields = (
            ("page_configuration", "Active page"),
            ("page_group", "Group"),
            ("page_request", "Requested"),
            ("page_echo", "Echo"),
            ("page_resend", "Restart resend"),
            ("page_undecoded", "Undecoded"),
        )
        for col, (key, title) in enumerate(fields):
            hdr = QLabel(title)
            hdr.setProperty("role", "muted")
            val = QLabel("--")
            val.setStyleSheet("font-weight: 600;")
            grid.addWidget(hdr, 0, col)
            grid.addWidget(val, 1, col)
            grid.setColumnStretch(col, 2 if key in ("page_configuration", "page_request") else 1)
            self._diag_labels[key] = val
        root.addWidget(diag_box)

        note = QLabel(
            "SH7059 transmits one dynamic page at a time over CAN. Widgets bound to channels "
            "from an inactive page show N/A with their required page badge."
        )
        note.setWordWrap(True)
        note.setProperty("role", "muted")
        root.addWidget(note)

        self.resend_check = QCheckBox("Resend confirmed dynamic page automatically after ECU restart")
        self.resend_check.setChecked(bool(controller.settings.page_resend))
        self.resend_check.toggled.connect(self._on_resend_toggled)
        root.addWidget(self.resend_check)

        pages_box = QGroupBox("Available Configurations", self)
        pages_layout = QVBoxLayout(pages_box)
        self._group = QButtonGroup(self)
        self._radios: dict[int, QRadioButton] = {}

        frames = controller.matching_page_frames()
        offered = offered_configurations(controller.model.configuration_labels, frames)
        if not offered:
            offered = dict(controller.model.configuration_labels)
        active_id = controller.model.page_configuration_id
        can_send = controller.player is None and frames is not None

        for cfg_id, label in sorted(offered.items()):
            radio = QRadioButton(f"{label} (ID {cfg_id})")
            radio.setChecked(active_id == cfg_id)
            radio.setEnabled(can_send)
            radio.toggled.connect(
                lambda checked, cid=cfg_id: self._on_select_config(cid) if checked else None
            )
            self._group.addButton(radio, cfg_id)
            self._radios[cfg_id] = radio
            pages_layout.addWidget(radio)

            # Preview channels bound to this dynamic page from the catalog.
            if controller.catalog is not None:
                bound = [
                    spec.label
                    for spec in controller.catalog
                    if getattr(spec, "configuration_id", None) == cfg_id
                ]
                if bound:
                    shown = ", ".join(bound[:6])
                    extra = f" (+{len(bound) - 6} more)" if len(bound) > 6 else ""
                    preview = QLabel(f"    {shown}{extra}")
                    preview.setProperty("role", "muted")
                    preview.setWordWrap(True)
                    pages_layout.addWidget(preview)

        self._verify_hint = QLabel("Verify ECU ROM identity over an active ACK connection to switch pages.")
        self._verify_hint.setProperty("role", "muted")
        self._verify_hint.setWordWrap(True)
        self._verify_hint.setVisible(not can_send and controller.player is None)
        pages_layout.addWidget(self._verify_hint)
        root.addWidget(pages_box)

        self.status_label = QLabel(controller.control_status)
        self.status_label.setProperty("role", "muted")
        root.addWidget(self.status_label)

        footer = QHBoxLayout()
        self.verify_btn = QPushButton("Verify ECU ROM")
        self.verify_btn.setEnabled(controller.player is None)
        self.verify_btn.clicked.connect(self._on_verify_rom)
        footer.addWidget(self.verify_btn)
        footer.addStretch(1)
        close_btn = QPushButton("Done")
        close_btn.setProperty("accent", "true")
        close_btn.clicked.connect(self.accept)
        footer.addWidget(close_btn)
        root.addLayout(footer)

        self.refresh()
        self._poll_timer = QTimer(self)
        self._poll_timer.setInterval(200)
        self._poll_timer.timeout.connect(self.refresh)
        self._poll_timer.start()

    def _on_resend_toggled(self, checked: bool) -> None:
        self.controller.set_page_resend(checked)
        self.refresh()

    def _on_verify_rom(self) -> None:
        self.controller.verify_page_identity()
        self.refresh()

    def _on_select_config(self, cfg_id: int) -> None:
        self.controller.send_page_configuration(cfg_id)
        self.refresh()

    def refresh(self) -> None:
        for key, lbl in self._diag_labels.items():
            val = self.controller.page_metric(key)
            text = "--" if val is None else str(val)
            lbl.setText(text)
            lbl.setToolTip(text)
        frames = self.controller.matching_page_frames()
        offered = offered_configurations(self.controller.model.configuration_labels, frames)
        can_send = self.controller.player is None and frames is not None
        active_id = self.controller.model.page_configuration_id
        for cfg_id, radio in self._radios.items():
            radio.setEnabled(can_send and (not offered or cfg_id in offered))
            if active_id == cfg_id and not radio.isChecked():
                was_blocked = radio.blockSignals(True)
                radio.setChecked(True)
                radio.blockSignals(was_blocked)
        self._verify_hint.setVisible(not can_send and self.controller.player is None)
        self.verify_btn.setEnabled(
            self.controller.player is None and not self.controller.page_identity_pending
        )
        self.status_label.setText(self.controller.control_status)
        self.status_label.setToolTip(self.controller.control_status)
