"""On-the-fly Dynamic Watch configurator and diagnostics dialog (v3)."""

from __future__ import annotations

from PySide6.QtCore import Qt, QTimer
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDialog,
    QGridLayout,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QPushButton,
    QSplitter,
    QVBoxLayout,
    QWidget,
)

from tools.can_dashboard.controller import DashboardController
from tools.can_dashboard.controller_pages import _catalog_entry_to_slot
from tools.can_dashboard.model import BASE_TICK_SECONDS
from tools.logs import can_telemetry_schema
from tools.logs.can_telemetry_schema import WatchSlotSpec


class DynamicPageDialog(QDialog):
    """Configure on-the-fly ECU Dynamic Watch RAM slots (up to 4 x 7 bytes on 0x6F9)."""

    def __init__(
        self,
        controller: DashboardController,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.controller = controller
        self.setWindowTitle("ECU Dynamic Watch")
        self.setMinimumSize(780, 560)

        self._selected: list[WatchSlotSpec] = []
        session = controller.model.watch_session
        if session is not None:
            for group in session.groups:
                self._selected.extend(group)

        root = QVBoxLayout(self)
        root.setSpacing(8)

        # Live status strip
        diag_box = QGroupBox("Dynamic Watch Diagnostics (0x6F9)", self)
        grid = QGridLayout(diag_box)
        self._diag_labels: dict[str, QLabel] = {}
        fields = (
            ("watch_status", "ECU Watch"),
            ("watch_echo", "Command Echo"),
            ("watch_slots", "Active Slots"),
            ("watch_rate", "Per-Group Hz"),
            ("cmd_status", "ECU Cmd Status"),
            ("watch_unknown", "Unknown Frames"),
        )
        for col, (key, title) in enumerate(fields):
            hdr = QLabel(title)
            hdr.setProperty("role", "muted")
            val = QLabel("--")
            val.setStyleSheet("font-weight: 600;")
            grid.addWidget(hdr, 0, col)
            grid.addWidget(val, 1, col)
            self._diag_labels[key] = val
        root.addWidget(diag_box)

        # Presets + rate divider bar
        top_bar = QHBoxLayout()
        top_bar.addWidget(QLabel("Preset:"))
        self.preset_combo = QComboBox(self)
        self.preset_combo.addItem("-- Select preset --", "")
        for preset in controller.watch_catalog_presets():
            pid = str(preset.get("id", ""))
            label = str(preset.get("label") or pid)
            params = preset.get("slots", ())
            self.preset_combo.addItem(f"{label} ({len(params)} slots)", pid)
        top_bar.addWidget(self.preset_combo, 1)

        load_preset_btn = QPushButton("Load Preset")
        load_preset_btn.clicked.connect(self._on_load_preset)
        top_bar.addWidget(load_preset_btn)

        top_bar.addSpacing(12)
        top_bar.addWidget(QLabel("Rate Divider:"))
        self.divider_combo = QComboBox(self)
        for div in can_telemetry_schema.WATCH_ALLOWED_DIVIDERS:
            hz = 1.0 / (BASE_TICK_SECONDS * div)
            self.divider_combo.addItem(f"/{div} ({hz:.1f} Hz frame)", div)
        current_div = session.divider if session is not None else 1
        div_idx = self.divider_combo.findData(current_div)
        if div_idx >= 0:
            self.divider_combo.setCurrentIndex(div_idx)
        self.divider_combo.currentIndexChanged.connect(self._update_packing_summary)
        top_bar.addWidget(self.divider_combo)
        root.addLayout(top_bar)

        # Main split: Catalog browser (left) | Selected slots + Ad-hoc RAM (right)
        splitter = QSplitter(Qt.Orientation.Horizontal, self)

        left = QWidget(self)
        left_layout = QVBoxLayout(left)
        left_layout.setContentsMargins(0, 0, 0, 0)
        filter_row = QHBoxLayout()
        self.search_edit = QLineEdit(self)
        self.search_edit.setPlaceholderText("Search 500+ RAM parameters or 0xFFFFxxxx...")
        self.search_edit.setClearButtonEnabled(True)
        self.search_edit.textChanged.connect(self._rebuild_catalog_list)
        filter_row.addWidget(self.search_edit, 2)

        self.group_combo = QComboBox(self)
        self.group_combo.addItem("All groups", "")
        groups = sorted(
            {str(p.get("group", "Watch")) for p in controller.watch_catalog_parameters()}
        )
        for grp in groups:
            self.group_combo.addItem(grp, grp)
        self.group_combo.currentIndexChanged.connect(self._rebuild_catalog_list)
        filter_row.addWidget(self.group_combo, 1)
        left_layout.addLayout(filter_row)

        self.catalog_list = QListWidget(self)
        self.catalog_list.itemDoubleClicked.connect(self._on_add_catalog_item)
        left_layout.addWidget(self.catalog_list, 1)

        add_btn = QPushButton("Add Selected Parameter ->")
        add_btn.clicked.connect(self._on_add_current_catalog)
        left_layout.addWidget(add_btn)
        splitter.addWidget(left)

        right = QWidget(self)
        right_layout = QVBoxLayout(right)
        right_layout.setContentsMargins(0, 0, 0, 0)

        right_layout.addWidget(QLabel("Selected Watch Slots (max 4 groups x 7 bytes = 28 B):"))
        self.selected_list = QListWidget(self)
        self.selected_list.itemDoubleClicked.connect(self._on_remove_selected_item)
        right_layout.addWidget(self.selected_list, 1)

        sel_btns = QHBoxLayout()
        remove_btn = QPushButton("Remove Selected")
        remove_btn.clicked.connect(self._on_remove_current_selected)
        sel_btns.addWidget(remove_btn)
        clear_sel_btn = QPushButton("Clear List")
        clear_sel_btn.clicked.connect(self._on_clear_selected_list)
        sel_btns.addWidget(clear_sel_btn)
        right_layout.addLayout(sel_btns)

        # Ad-hoc raw RAM adder
        raw_box = QGroupBox("Ad-hoc Raw RAM Address", self)
        raw_grid = QGridLayout(raw_box)
        self.raw_name_edit = QLineEdit(self)
        self.raw_name_edit.setPlaceholderText("e.g. ram_probe_1")
        self.raw_addr_edit = QLineEdit(self)
        self.raw_addr_edit.setPlaceholderText("0xFFFF1234")
        self.raw_width_combo = QComboBox(self)
        for width in can_telemetry_schema.WATCH_ALLOWED_WIDTHS:
            self.raw_width_combo.addItem(f"{width} B", width)
        self.raw_width_combo.setCurrentIndex(1)
        self.raw_signed_check = QCheckBox("Signed", self)
        raw_add_btn = QPushButton("Add RAM")
        raw_add_btn.clicked.connect(self._on_add_raw_slot)
        raw_grid.addWidget(QLabel("Name"), 0, 0)
        raw_grid.addWidget(self.raw_name_edit, 0, 1)
        raw_grid.addWidget(QLabel("Addr"), 0, 2)
        raw_grid.addWidget(self.raw_addr_edit, 0, 3)
        raw_grid.addWidget(self.raw_width_combo, 1, 0)
        raw_grid.addWidget(self.raw_signed_check, 1, 1)
        raw_grid.addWidget(raw_add_btn, 1, 2, 1, 2)
        right_layout.addWidget(raw_box)

        self.packing_label = QLabel("")
        self.packing_label.setWordWrap(True)
        self.packing_label.setProperty("role", "muted")
        right_layout.addWidget(self.packing_label)

        splitter.addWidget(right)
        splitter.setStretchFactor(0, 3)
        splitter.setStretchFactor(1, 2)
        root.addWidget(splitter, 1)

        self.status_label = QLabel(controller.control_status)
        self.status_label.setProperty("role", "muted")
        root.addWidget(self.status_label)

        footer = QHBoxLayout()
        self.clear_ecu_btn = QPushButton("Clear ECU Watch (OFF)")
        self.clear_ecu_btn.clicked.connect(self._on_clear_ecu_watch)
        footer.addWidget(self.clear_ecu_btn)
        footer.addStretch(1)
        self.apply_btn = QPushButton("Apply Watch to ECU")
        self.apply_btn.setProperty("accent", "true")
        self.apply_btn.clicked.connect(self._on_apply_watch)
        footer.addWidget(self.apply_btn)
        close_btn = QPushButton("Close")
        close_btn.clicked.connect(self.accept)
        footer.addWidget(close_btn)
        root.addLayout(footer)

        self._rebuild_catalog_list()
        self._rebuild_selected_list()
        self.refresh()
        self._poll_timer = QTimer(self)
        self._poll_timer.setInterval(200)
        self._poll_timer.timeout.connect(self.refresh)
        self._poll_timer.start()

    def _rebuild_catalog_list(self) -> None:
        query = self.search_edit.text().strip().lower()
        group_filter = self.group_combo.currentData() or ""
        self.catalog_list.clear()
        for entry in self.controller.watch_catalog_parameters():
            grp = str(entry.get("group", "Watch"))
            if group_filter and grp != group_filter:
                continue
            name = str(entry.get("name", ""))
            label = str(entry.get("label") or name)
            addr_text = str(entry.get("address", ""))
            haystack = f"{name} {label} {addr_text} {grp}".lower()
            if query and query not in haystack:
                continue
            width = int(entry.get("width", 1))
            signed = "s" if entry.get("signed") else "u"
            item = QListWidgetItem(
                f"{label}  [{addr_text} · {signed}{width * 8}]  ({grp})"
            )
            item.setData(Qt.ItemDataRole.UserRole, entry)
            item.setToolTip(f"{name}\n{entry.get('scale', '')}\n{entry.get('description', '')}")
            self.catalog_list.addItem(item)

    def _rebuild_selected_list(self) -> None:
        self.selected_list.clear()
        for slot in self._selected:
            signed = "s" if slot.signed else "u"
            item = QListWidgetItem(
                f"{slot.label or slot.name}  [0x{slot.address:08X} · {signed}{slot.width * 8}]"
            )
            item.setData(Qt.ItemDataRole.UserRole, slot.name)
            self.selected_list.addItem(item)
        self._update_packing_summary()

    def _update_packing_summary(self) -> None:
        if not self._selected:
            self.packing_label.setText("No slots selected. Apply is disabled; use Clear ECU Watch to turn OFF.")
            self.apply_btn.setEnabled(False)
            return
        divider = int(self.divider_combo.currentData() or 1)
        try:
            groups = can_telemetry_schema.pack_watch_slots(self._selected)
        except ValueError as error:
            self.packing_label.setText(f"Packing error: {error}")
            self.apply_btn.setEnabled(False)
            return
        total_bytes = sum(slot.width for grp in groups for slot in grp)
        per_group_hz = 1.0 / (BASE_TICK_SECONDS * divider * len(groups))
        self.packing_label.setText(
            f"Packed: {len(self._selected)} slot(s), {total_bytes}/28 B across "
            f"{len(groups)}/4 group(s) -> {per_group_hz:.1f} Hz per slot."
        )
        self.apply_btn.setEnabled(self.controller.player is None)

    def _add_slot(self, slot: WatchSlotSpec) -> None:
        if any(existing.name == slot.name for existing in self._selected):
            return
        self._selected.append(slot)
        self._rebuild_selected_list()

    def _on_add_catalog_item(self, item: QListWidgetItem) -> None:
        entry = item.data(Qt.ItemDataRole.UserRole)
        if isinstance(entry, dict):
            self._add_slot(_catalog_entry_to_slot(entry))

    def _on_add_current_catalog(self) -> None:
        item = self.catalog_list.currentItem()
        if item is not None:
            self._on_add_catalog_item(item)

    def _on_remove_selected_item(self, item: QListWidgetItem) -> None:
        name = item.data(Qt.ItemDataRole.UserRole)
        self._selected = [slot for slot in self._selected if slot.name != name]
        self._rebuild_selected_list()

    def _on_remove_current_selected(self) -> None:
        item = self.selected_list.currentItem()
        if item is not None:
            self._on_remove_selected_item(item)

    def _on_clear_selected_list(self) -> None:
        self._selected.clear()
        self._rebuild_selected_list()

    def _on_load_preset(self) -> None:
        preset_id = self.preset_combo.currentData()
        if not preset_id:
            return
        try:
            slots, divider = self.controller.resolve_watch_preset(str(preset_id))
        except ValueError as error:
            self.status_label.setText(f"Preset error: {error}")
            return
        self._selected = list(slots)
        div_idx = self.divider_combo.findData(divider)
        if div_idx >= 0:
            self.divider_combo.setCurrentIndex(div_idx)
        self._rebuild_selected_list()

    def _on_add_raw_slot(self) -> None:
        raw_name = self.raw_name_edit.text().strip()
        raw_addr = self.raw_addr_edit.text().strip()
        width = int(self.raw_width_combo.currentData() or 2)
        signed = self.raw_signed_check.isChecked()
        try:
            address = int(raw_addr, 0)
        except ValueError:
            self.status_label.setText(f"Invalid hex RAM address: {raw_addr!r}")
            return
        name = raw_name or f"ram_{address & 0xFFFF:04x}"
        slot = WatchSlotSpec(
            name=name,
            address=address,
            width=width,
            signed=signed,
            scale="raw count",
            label=name,
            group="Ad-hoc RAM",
        )
        self._add_slot(slot)

    def _on_apply_watch(self) -> None:
        divider = int(self.divider_combo.currentData() or 1)
        self.controller.send_watch_slots(self._selected, divider=divider)
        self.refresh()

    def _on_clear_ecu_watch(self) -> None:
        self.controller.clear_watch()
        self._selected.clear()
        self._rebuild_selected_list()
        self.refresh()

    def refresh(self) -> None:
        for key, lbl in self._diag_labels.items():
            if key == "cmd_status":
                val = self.controller.model.value("cmd_status")
            else:
                val = self.controller.watch_metric(key)
            if isinstance(val, float):
                text = f"{val:.1f} Hz" if key == "watch_rate" else f"{val:.1f}"
            else:
                text = "--" if val is None else str(val)
            lbl.setText(text)
            lbl.setToolTip(text)
        can_send = self.controller.player is None
        self.clear_ecu_btn.setEnabled(can_send)
        self._update_packing_summary()
        self.status_label.setText(self.controller.control_status)
        self.status_label.setToolTip(self.controller.control_status)


DynamicWatchDialog = DynamicPageDialog
