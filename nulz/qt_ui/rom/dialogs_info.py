"""ROM identity, mirror parity, and checksum inspection dialog."""

from __future__ import annotations

from typing import TYPE_CHECKING

from PySide6.QtWidgets import (
    QDialog,
    QFormLayout,
    QGroupBox,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QPushButton,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from nulz.qt_ui.rom.dialogs_diff import RomDiffSummaryDialog
from nulz.qt_ui.ui_ids import set_ui_ids
from nulz.rom.checksums import ChecksumError, ChecksumProvider

if TYPE_CHECKING:
    from collections.abc import Callable

    from nulz.rom.engine import RomSession


class RomInfoDialog(QDialog):
    """Display ROM identity metadata, mirror parity status, warnings, and checksum domains."""

    def __init__(
        self,
        session: RomSession,
        parent: QWidget | None = None,
        *,
        on_changed: Callable[[], None] | None = None,
    ) -> None:
        super().__init__(parent)
        self._session = session
        self._on_changed = on_changed
        rid = session.definition.rom_id

        self.setWindowTitle(f"ROM Info & Checksums \u2014 {rid.xmlid}")
        self.resize(660, 540)

        root = QVBoxLayout(self)
        root.addWidget(self._build_meta_box())

        self.mirror_status: QLabel | None = None
        self.mirror_table: QTableWidget | None = None
        self.resync_mirrors_btn: QPushButton | None = None
        if any(t.has_mirrors for t in session.definition.tables):
            root.addWidget(self._build_mirror_box())

        root.addWidget(self._build_checksum_box(), 1)
        root.addLayout(self._build_footer_buttons())

        set_ui_ids(
            (
                (self, "dialog.rom_info"),
                (self.mirror_status, "dialog.rom_info.mirror_status"),
                (self.mirror_table, "dialog.rom_info.mirror_table"),
                (self.resync_mirrors_btn, "dialog.rom_info.resync_mirrors_btn"),
                (self.cs_status, "dialog.rom_info.cs_status"),
                (self.cs_table, "dialog.rom_info.cs_table"),
                (self.verify_btn, "dialog.rom_info.verify_btn"),
            )
        )
        self._populate_mirrors()
        self._populate_checksums(recalculated=False)

    def _build_meta_box(self) -> QGroupBox:
        rid = self._session.definition.rom_id
        meta_box = QGroupBox("ROM Identity", self)
        form = QFormLayout(meta_box)
        form.addRow("ROM ID / ECU ID:", QLabel(f"{rid.xmlid} / {rid.ecu_id or '--'}"))
        form.addRow(
            "Case / MCU:",
            QLabel(f"{rid.case_id or '--'} \u00b7 {rid.memmodel} ({rid.endian})"),
        )
        form.addRow(
            "Vehicle:",
            QLabel(f"{rid.make} {rid.model} {rid.submodel} ({rid.market}, {rid.transmission})"),
        )
        form.addRow(
            "Image:",
            QLabel(
                f"{self._session.source_path or '(in-memory)'} "
                f"\u00b7 {len(self._session.working):,} bytes "
                f"\u00b7 {self._session.modified_byte_count()} modified byte(s)"
            ),
        )
        if self._session.warnings:
            warn_lbl = QLabel("\n".join(self._session.warnings))
            warn_lbl.setWordWrap(True)
            warn_lbl.setProperty("role", "warn")
            form.addRow("Warnings:", warn_lbl)
        return meta_box

    def _build_mirror_box(self) -> QGroupBox:
        mirror_box = QGroupBox("Synchronized Mirrored Tables", self)
        m_layout = QVBoxLayout(mirror_box)
        m_top = QHBoxLayout()
        self.mirror_status = QLabel("", mirror_box)
        m_top.addWidget(self.mirror_status, 1)
        self.resync_mirrors_btn = QPushButton("Resync Diverged Mirrors", mirror_box)
        self.resync_mirrors_btn.clicked.connect(self._resync_mirrors)
        m_top.addWidget(self.resync_mirrors_btn)
        m_layout.addLayout(m_top)

        self.mirror_table = QTableWidget(0, 4, mirror_box)
        self.mirror_table.setHorizontalHeaderLabels(["Table", "Scope", "Addresses", "Status"])
        m_hdr = self.mirror_table.horizontalHeader()
        m_hdr.setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        for col in (1, 2, 3):
            m_hdr.setSectionResizeMode(col, QHeaderView.ResizeMode.ResizeToContents)
        self.mirror_table.verticalHeader().setVisible(False)
        self.mirror_table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self.mirror_table.setMaximumHeight(130)
        m_layout.addWidget(self.mirror_table)
        return mirror_box

    def _build_checksum_box(self) -> QGroupBox:
        cs_box = QGroupBox("Checksum Verification", self)
        cs_layout = QVBoxLayout(cs_box)
        self.cs_status = QLabel("")
        cs_layout.addWidget(self.cs_status)
        self.cs_table = QTableWidget(0, 5, cs_box)
        self.cs_table.setHorizontalHeaderLabels(
            ["Domain", "Field", "Stored", "Calculated", "Status"]
        )
        cs_hdr = self.cs_table.horizontalHeader()
        cs_hdr.setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        for col in range(1, 5):
            cs_hdr.setSectionResizeMode(col, QHeaderView.ResizeMode.ResizeToContents)
        self.cs_table.verticalHeader().setVisible(False)
        self.cs_table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        cs_layout.addWidget(self.cs_table, 1)
        return cs_box

    def _build_footer_buttons(self) -> QHBoxLayout:
        btns = QHBoxLayout()
        verify_export_btn = QPushButton("Verify Export Preview", self)
        self.verify_btn = verify_export_btn
        verify_export_btn.setEnabled(self._session.has_checksum_provider)
        verify_export_btn.clicked.connect(self._verify_export_preview)
        btns.addWidget(verify_export_btn)
        btns.addStretch(1)
        close_btn = QPushButton("Close", self)
        close_btn.clicked.connect(self.accept)
        btns.addWidget(close_btn)
        return btns

    @staticmethod
    def _set_label_role(label: QLabel, role: str) -> None:
        label.setProperty("role", role)
        label.style().unpolish(label)
        label.style().polish(label)

    def _populate_mirrors(self) -> None:
        if self.mirror_table is None or self.mirror_status is None:
            return
        mismatches = self._session.check_mirror_parity(source="current")
        mismatch_by_key = {(m.table_id, m.target, m.mirror_address): m for m in mismatches}
        rows: list[tuple[str, str, str, str]] = []
        for tbl in self._session.definition.tables:
            if not tbl.has_mirrors:
                continue
            if tbl.mirrors:
                addrs = ", ".join(f"0x{a:05X}" for a in tbl.all_addresses)
                bad = [
                    mismatch_by_key[(tbl.id, "table", ma)]
                    for ma in tbl.mirrors
                    if (tbl.id, "table", ma) in mismatch_by_key
                ]
                status = f"DIVERGED ({sum(m.differing_bytes for m in bad)}B)" if bad else "IN SYNC"
                rows.append((tbl.name, f"Table ({tbl.copy_count}x)", addrs, status))
            for axis_key, label, ax in (
                ("x_axis", "X Axis", tbl.x_axis),
                ("y_axis", "Y Axis", tbl.y_axis),
            ):
                if ax is None or not ax.mirrors:
                    continue
                addrs = ", ".join(f"0x{a:05X}" for a in ax.all_addresses)
                bad = [
                    mismatch_by_key[(tbl.id, axis_key, ma)]
                    for ma in ax.mirrors
                    if (tbl.id, axis_key, ma) in mismatch_by_key
                ]
                status = f"DIVERGED ({sum(m.differing_bytes for m in bad)}B)" if bad else "IN SYNC"
                rows.append((tbl.name, f"{label} ({len(ax.all_addresses)}x)", addrs, status))
        self.mirror_table.setRowCount(len(rows))
        for idx, (tname, scope, addrs, status) in enumerate(rows):
            self.mirror_table.setItem(idx, 0, QTableWidgetItem(tname))
            self.mirror_table.setItem(idx, 1, QTableWidgetItem(scope))
            self.mirror_table.setItem(idx, 2, QTableWidgetItem(addrs))
            self.mirror_table.setItem(idx, 3, QTableWidgetItem(status))
        if mismatches:
            self.mirror_status.setText(
                f"WARNING: {len(mismatches)} mirrored region(s) differ from primary."
            )
            self._set_label_role(self.mirror_status, "warn")
        else:
            self.mirror_status.setText(
                f"All {len(rows)} synchronized mirror region(s) match primary."
            )
            self._set_label_role(self.mirror_status, "")
        if self.resync_mirrors_btn is not None:
            self.resync_mirrors_btn.setEnabled(bool(mismatches))

    def _resync_mirrors(self) -> None:
        synced = self._session.resync_mirrors()
        if synced > 0 and self._on_changed is not None:
            self._on_changed()
        self._populate_mirrors()
        self._populate_checksums(recalculated=False)

    def _populate_manual_checksums(self) -> None:
        xml_cs = self._session.definition.xml_checksums
        cs_mod = self._session.definition.rom_id.checksum_module
        self.verify_btn.setEnabled(False)
        self._set_label_role(self.cs_status, "warn")
        if not xml_cs and not cs_mod:
            self.cs_status.setText(
                f"Manual override: no checksum provider registered for "
                f"{self._session.definition.rom_id.xmlid} \u2014 "
                f"read/export allowed without verification."
            )
            self.cs_table.setRowCount(0)
            return
        mod_note = f"module={cs_mod}" if cs_mod else "XML checksum rules"
        self.cs_status.setText(
            f"Manual override (no registered checksum provider for {mod_note}) "
            f"\u00b7 {len(xml_cs)} domain(s) declared \u2014 export allowed without recalculation"
        )
        self.cs_table.setHorizontalHeaderLabels(["Type", "Locations", "Range", "Skip", "Status"])
        self.cs_table.setRowCount(len(xml_cs))
        for i, item in enumerate(xml_cs):
            loc_parts = []
            if item.sum_loc is not None:
                loc_parts.append(f"sum=0x{item.sum_loc:06X}")
            if item.xor_loc is not None:
                loc_parts.append(f"xor=0x{item.xor_loc:06X}")
            range_txt = (
                f"0x{item.start:06X}..0x{item.end:06X}"
                if (item.start is not None and item.end is not None)
                else "--"
            )
            self.cs_table.setItem(i, 0, QTableWidgetItem(item.type or "xml"))
            self.cs_table.setItem(i, 1, QTableWidgetItem(", ".join(loc_parts) or "--"))
            self.cs_table.setItem(i, 2, QTableWidgetItem(range_txt))
            skip_txt = f"skip=0x{item.skip_loc:06X}" if item.skip_loc is not None else "--"
            self.cs_table.setItem(i, 3, QTableWidgetItem(skip_txt))
            self.cs_table.setItem(i, 4, QTableWidgetItem("MANUAL"))

    def _populate_provider_checksums(
        self, provider: ChecksumProvider, *, recalculated: bool
    ) -> None:
        self._set_label_role(self.cs_status, "")
        self.cs_table.setHorizontalHeaderLabels(
            ["Domain", "Field", "Stored", "Calculated", "Status"]
        )
        try:
            if recalculated:
                exported = self._session.export_bytes(
                    recalculate_checksums=True, verify_mirrors=False
                )
                report = provider.verify(exported, self._session.definition)
                mode = "Export preview (recalculated)"
            else:
                report = self._session.verify_checksums()
                mode = "Working buffer (before export recalculation)"
        except ChecksumError as exc:
            mod = self._session.definition.rom_id.checksum_module.strip()
            mod_tag = (
                f"{provider.provider_id} / {mod}"
                if (mod and mod != provider.provider_id)
                else provider.provider_id
            )
            self._set_label_role(self.cs_status, "error")
            self.cs_status.setText(f"Checksum verification error ({mod_tag}): {exc}")
            self.cs_table.setRowCount(0)
            self.verify_btn.setEnabled(False)
            return
        if report is None:
            self.cs_table.setRowCount(0)
            return
        verdict = (
            "VALID"
            if report.valid
            else f"{len(report.mismatches)} domain(s) will be updated on export"
        )
        self.cs_status.setText(
            f"{mode} \u00b7 provider={provider.display_name} "
            f"\u00b7 layout={report.layout_key} \u00b7 {verdict}"
        )
        self.cs_table.setRowCount(len(report.domains))
        for i, dom in enumerate(report.domains):
            self.cs_table.setItem(i, 0, QTableWidgetItem(dom.key))
            self.cs_table.setItem(i, 1, QTableWidgetItem(f"0x{dom.field:06X}"))
            self.cs_table.setItem(i, 2, QTableWidgetItem(f"0x{dom.stored:X}"))
            self.cs_table.setItem(i, 3, QTableWidgetItem(f"0x{dom.calculated:X}"))
            status = "RETAINED" if dom.retained else ("OK" if dom.valid else "PENDING")
            self.cs_table.setItem(i, 4, QTableWidgetItem(status))

    def _populate_checksums(self, *, recalculated: bool) -> None:
        provider = self._session.checksum_provider
        if provider is None:
            self._populate_manual_checksums()
            return
        self._populate_provider_checksums(provider, recalculated=recalculated)

    def _verify_export_preview(self) -> None:
        self._populate_checksums(recalculated=True)


__all__ = ["RomDiffSummaryDialog", "RomInfoDialog"]
