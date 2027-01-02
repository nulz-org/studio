"""ROM Definition Manager dialog, hex dump formatter, and Table Properties inspector."""

from __future__ import annotations

import os
from pathlib import Path
from typing import TYPE_CHECKING, Literal

from PySide6.QtCore import QSignalBlocker, Qt
from PySide6.QtWidgets import (
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFormLayout,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QPlainTextEdit,
    QPushButton,
    QTableWidget,
    QTableWidgetItem,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from nulz.qt_ui.rom.plugin_def_ownership import (
    collect_plugin_dirs,
    is_plugin_owned_definition_path,
    norm_resolved_path,
)
from nulz.qt_ui.services import resolve_dialog_service
from nulz.qt_ui.theme import MONO_CSS
from nulz.qt_ui.ui_ids import set_ui_ids
from nulz.rom.def_manager import (
    DefinitionManager,
    DefinitionSourceDisplayInfo,
    DefinitionSourceEntry,
    DefinitionSourceStatus,
    PluginRomDefSource,
    resolve_definition_source_display_info,
)
from nulz.rom.defs import RomDefinitionPack, default_definition_pack_path

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable, Sequence

    from nulz.qt_ui.services import DialogService
    from nulz.rom.engine import RomSession
    from nulz.rom.models import TableDef


_FORMAT_LABELS: dict[str, str] = {
    "nulz-json": "nulz JSON",
    "romraider-xml": "RomRaider XML",
    "mixed": "Mixed",
}
_PLUGIN_MANAGED_TOOLTIP = (
    "Managed by plugin. Enable or disable in Plugin Manager; use Move Up/Down to adjust priority."
)


class DefinitionManagerDialog(QDialog):
    """Manage ordered ROM definition files (.xml / .json / .zip / folders) with priority."""

    def __init__(  # noqa: PLR0913
        self,
        manager: DefinitionManager,
        *,
        default_dir_provider: Callable[[], str] | None = None,
        on_remember_dir: Callable[[str], None] | None = None,
        default_packs_provider: Callable[[], Sequence[Path | None]] | None = None,
        source_info_resolver: Callable[[Path | str], DefinitionSourceDisplayInfo] | None = None,
        dialogs: DialogService | None = None,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._working_manager = DefinitionManager(
            manager.entries(),
            registry=manager.registry,
            checksum_registry=manager.checksum_registry,
            prefer_native_with_checksum=manager.prefer_native_with_checksum,
        )
        self._default_dir_provider = default_dir_provider
        self._on_remember_dir = on_remember_dir
        self._default_packs_provider = default_packs_provider
        self._source_info_resolver = source_info_resolver
        self._dialogs = dialogs
        self._updating_table = False
        self._origin_column_user_resized = False
        self._resizing_origin_column = False
        self._plugin_managed_rows: set[int] = set()

        self.setWindowTitle("ROM Definition Manager")
        self.resize(980, 460)

        root = QVBoxLayout(self)
        root.setSpacing(8)

        hint = QLabel(
            "Ordered priority list of ROM definition packs (.xml, .json, .zip, or folders). "
            "Top entries match first; native nulz JSON definitions with checksum support "
            "automatically take precedence over RomRaider XML fallbacks for matching ROMs.",
            self,
        )
        hint.setWordWrap(True)
        hint.setProperty("role", "muted")
        root.addWidget(hint)

        body = QHBoxLayout()
        body.setSpacing(8)
        self.table = self._build_sources_table()
        body.addWidget(self.table, 1)
        body.addLayout(self._build_action_column())
        root.addLayout(body, 1)

        self.summary_label = QLabel("", self)
        self.summary_label.setProperty("role", "muted")
        root.addWidget(self.summary_label)

        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel,
            parent=self,
        )
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        root.addWidget(buttons)

        set_ui_ids(
            (
                (self, "dialog.rom_defs"),
                (self.table, "dialog.rom_defs.table"),
                (self.add_file_btn, "dialog.rom_defs.add_file_btn"),
                (self.add_folder_btn, "dialog.rom_defs.add_folder_btn"),
                (self.add_default_btn, "dialog.rom_defs.add_default_btn"),
                (self.move_up_btn, "dialog.rom_defs.move_up_btn"),
                (self.move_down_btn, "dialog.rom_defs.move_down_btn"),
                (self.remove_btn, "dialog.rom_defs.remove_btn"),
                (self.summary_label, "dialog.rom_defs.summary"),
            )
        )
        self._reload_preview()

    def _build_sources_table(self) -> QTableWidget:
        table = QTableWidget(0, 6, self)
        table.setHorizontalHeaderLabels(
            ["Priority", "Source", "Origin", "Format", "ROMs", "Status"]
        )
        hdr = table.horizontalHeader()
        hdr.setSectionResizeMode(0, QHeaderView.ResizeMode.ResizeToContents)
        hdr.setSectionResizeMode(1, QHeaderView.ResizeMode.Stretch)
        hdr.setSectionResizeMode(2, QHeaderView.ResizeMode.Interactive)
        hdr.setSectionResizeMode(3, QHeaderView.ResizeMode.ResizeToContents)
        hdr.setSectionResizeMode(4, QHeaderView.ResizeMode.ResizeToContents)
        hdr.setSectionResizeMode(5, QHeaderView.ResizeMode.ResizeToContents)
        hdr.sectionResized.connect(self._on_header_section_resized)
        table.verticalHeader().setVisible(False)
        table.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
        table.setSelectionMode(QTableWidget.SelectionMode.SingleSelection)
        table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        table.itemChanged.connect(self._on_item_changed)
        table.currentCellChanged.connect(lambda *_args: self._sync_buttons())
        return table

    def _build_action_column(self) -> QVBoxLayout:
        btn_col = QVBoxLayout()
        btn_col.setSpacing(6)
        self.add_file_btn = QPushButton("Add Files...", self)
        self.add_file_btn.clicked.connect(self._prompt_add_files)
        btn_col.addWidget(self.add_file_btn)
        self.add_folder_btn = QPushButton("Add Folder...", self)
        self.add_folder_btn.clicked.connect(self._prompt_add_folder)
        btn_col.addWidget(self.add_folder_btn)
        self.add_default_btn = QPushButton("Add Default Pack", self)
        self.add_default_btn.clicked.connect(self._add_default_pack)
        btn_col.addWidget(self.add_default_btn)
        btn_col.addSpacing(8)
        self.move_up_btn = QPushButton("Move Up", self)
        self.move_up_btn.clicked.connect(lambda: self.move_selected(-1))
        btn_col.addWidget(self.move_up_btn)
        self.move_down_btn = QPushButton("Move Down", self)
        self.move_down_btn.clicked.connect(lambda: self.move_selected(1))
        btn_col.addWidget(self.move_down_btn)
        self.remove_btn = QPushButton("Remove", self)
        self.remove_btn.clicked.connect(self.remove_selected)
        btn_col.addWidget(self.remove_btn)
        btn_col.addStretch(1)
        return btn_col

    def result_entries(self) -> tuple[DefinitionSourceEntry, ...]:
        return self._working_manager.entries()

    def result_pack(self) -> RomDefinitionPack:
        return self._working_manager.pack()

    def result_statuses(self) -> tuple[DefinitionSourceStatus, ...]:
        return self._working_manager.statuses()

    def add_paths(self, paths: Iterable[Path | str]) -> int:
        added = 0
        for raw in paths:
            p = Path(raw).expanduser().resolve()
            if self._working_manager.add(p, enabled=True):
                added += 1
        if added:
            self._reload_preview(select_row=len(self._working_manager.entries()) - 1)
        return added

    def move_selected(self, delta: int) -> bool:
        row = self.table.currentRow()
        if row < 0 or not self._working_manager.move(row, delta):
            return False
        self._working_manager.set_prefer_native_with_checksum(False)
        self._reload_preview(select_row=row + delta)
        return True

    def remove_selected(self) -> bool:
        row = self.table.currentRow()
        if row < 0 or row in self._plugin_managed_rows:
            return False
        if not self._working_manager.remove(row):
            return False
        next_row = min(row, len(self._working_manager.entries()) - 1)
        self._reload_preview(select_row=next_row if next_row >= 0 else None)
        return True

    def set_row_enabled(self, row: int, enabled: bool) -> bool:  # noqa: FBT001
        if row in self._plugin_managed_rows:
            return False
        if not self._working_manager.set_enabled(row, enabled=enabled):
            return False
        self._reload_preview(select_row=row)
        return True

    def _start_dir(self) -> str:
        if self._default_dir_provider is not None:
            return self._default_dir_provider()
        return ""

    def _prompt_add_files(self) -> None:
        chosen, _ = resolve_dialog_service(self, self._dialogs).open_files(
            self,
            "Add ROM Definition Files",
            self._start_dir(),
            "ROM Definitions (*.xml *.json *.zip);;"
            "RomRaider ECU XML (*.xml);;"
            "Native JSON Packs (*.json *.zip);;"
            "All files (*)",
        )
        if not chosen:
            return
        if self._on_remember_dir is not None:
            self._on_remember_dir(chosen[0])
        self.add_paths(chosen)

    def _prompt_add_folder(self) -> None:
        chosen = resolve_dialog_service(self, self._dialogs).select_directory(
            self,
            "Add ROM Definitions Folder",
            self._start_dir(),
        )
        if not chosen:
            return
        if self._on_remember_dir is not None:
            self._on_remember_dir(chosen)
        self.add_paths([chosen])

    def _default_pack_paths(self) -> list[Path]:
        if self._default_packs_provider is not None:
            try:
                return [Path(p) for p in self._default_packs_provider() if p is not None]
            except (OSError, RuntimeError, ValueError, TypeError):
                return []
        default_pack = default_definition_pack_path()
        return [default_pack] if default_pack is not None else []

    def _add_default_pack(self) -> None:
        defaults = self._default_pack_paths()
        if defaults:
            self.add_paths(defaults)

    def _on_item_changed(self, item: QTableWidgetItem) -> None:
        if self._updating_table or item.column() != 0:
            return
        row = item.row()
        if row in self._plugin_managed_rows:
            return
        enabled = item.checkState() == Qt.CheckState.Checked
        self._working_manager.set_enabled(row, enabled=enabled)
        self._reload_preview(select_row=row)

    @staticmethod
    def _format_source_status(st: DefinitionSourceStatus) -> str:
        if not st.entry.enabled:
            return "Disabled"
        if not st.loaded:
            return f"Error: {st.error}"
        if st.shadowed_rom_count > 0:
            return (
                f"Shadowed ({st.shadowed_rom_count}/{st.rom_count})"
                if (st.rom_count > 0 and st.shadowed_rom_count >= st.rom_count)
                else f"OK ({st.shadowed_rom_count} shadowed)"
            )
        if st.rom_count == 1 and st.rom_ids:
            return f"OK ({st.rom_ids[0]})"
        return "OK (base only)" if st.rom_count == 0 else "OK"

    def _resolve_plugin_sources(self) -> tuple[PluginRomDefSource, ...]:
        parent = self.parent()
        host = getattr(parent, "plugin_host", None) if parent is not None else None
        meta_fn = getattr(host, "rom_definition_source_metadata", None)
        if callable(meta_fn):
            try:
                raw = meta_fn()
                if isinstance(raw, tuple):
                    return tuple(x for x in raw if isinstance(x, PluginRomDefSource))
            except Exception:  # noqa: BLE001
                return ()
        return ()

    def _resolve_source_info(
        self,
        path: str,
        *,
        plugin_sources: tuple[PluginRomDefSource, ...],
    ) -> DefinitionSourceDisplayInfo:
        if self._source_info_resolver is not None:
            return self._source_info_resolver(path)
        return resolve_definition_source_display_info(path, plugin_sources=plugin_sources)

    def _on_header_section_resized(self, logical_index: int, _old: int, _new: int) -> None:
        if logical_index == 2 and not self._resizing_origin_column:
            self._origin_column_user_resized = True

    def _fit_origin_column(self) -> None:
        if self._origin_column_user_resized:
            return
        self._resizing_origin_column = True
        try:
            self.table.resizeColumnToContents(2)
            clamped = max(110, min(self.table.columnWidth(2), 300))
            self.table.setColumnWidth(2, clamped)
        finally:
            self._resizing_origin_column = False

    def _populate_source_row(
        self,
        idx: int,
        st: DefinitionSourceStatus,
        *,
        is_plugin_managed: bool,
        plugin_sources: tuple[PluginRomDefSource, ...],
    ) -> None:
        prio_item = QTableWidgetItem(f"#{idx + 1}")
        flags = Qt.ItemFlag.ItemIsEnabled | Qt.ItemFlag.ItemIsSelectable
        if not is_plugin_managed:
            flags |= Qt.ItemFlag.ItemIsUserCheckable
        else:
            prio_item.setToolTip(_PLUGIN_MANAGED_TOOLTIP)
        prio_item.setFlags(flags)
        prio_item.setCheckState(
            Qt.CheckState.Checked if st.entry.enabled else Qt.CheckState.Unchecked
        )
        self.table.setItem(idx, 0, prio_item)

        info = self._resolve_source_info(st.entry.path, plugin_sources=plugin_sources)
        src_item = QTableWidgetItem(info.display_name)
        src_item.setToolTip(info.resolved_path)
        self.table.setItem(idx, 1, src_item)

        origin_item = QTableWidgetItem(info.origin)
        origin_item.setToolTip(info.resolved_path)
        self.table.setItem(idx, 2, origin_item)

        fmt_label = _FORMAT_LABELS.get(st.format_id, st.format_id or "--")
        self.table.setItem(idx, 3, QTableWidgetItem(fmt_label))
        self.table.setItem(idx, 4, QTableWidgetItem(str(st.rom_count)))

        status_item = QTableWidgetItem(self._format_source_status(st))
        if st.error and st.entry.enabled:
            status_item.setToolTip(st.error)
        elif st.shadowed_rom_count > 0:
            status_item.setToolTip(
                f"{st.shadowed_rom_count} of {st.rom_count} ROM(s) are overridden by a "
                "higher-priority source or a native definition with checksum support."
            )
        elif is_plugin_managed:
            status_item.setToolTip(_PLUGIN_MANAGED_TOOLTIP)
        self.table.setItem(idx, 5, status_item)

    def _reload_preview(self, *, select_row: int | None = None) -> None:
        pack, statuses = self._working_manager.load_all()
        resolved_plugin_sources = self._resolve_plugin_sources()
        plugin_dirs = collect_plugin_dirs(self.parent())
        plugin_sources = () if self._source_info_resolver is not None else resolved_plugin_sources
        self._plugin_managed_rows = set()
        self._updating_table = True
        try:
            self.table.setRowCount(len(statuses))
            for idx, st in enumerate(statuses):
                is_plugin_managed = is_plugin_owned_definition_path(
                    st.entry.path,
                    plugin_sources=resolved_plugin_sources,
                    plugin_dirs=plugin_dirs,
                )
                if is_plugin_managed:
                    self._plugin_managed_rows.add(idx)
                self._populate_source_row(
                    idx,
                    st,
                    is_plugin_managed=is_plugin_managed,
                    plugin_sources=plugin_sources,
                )
        finally:
            self._updating_table = False

        self._fit_origin_column()
        if select_row is not None and 0 <= select_row < self.table.rowCount():
            self.table.selectRow(select_row)

        loaded_n = sum(1 for st in statuses if st.loaded)
        err_n = sum(1 for st in statuses if st.entry.enabled and not st.loaded)
        summary = f"Total: {len(pack.roms)} matchable ROM(s) across {loaded_n} active source(s)"
        if err_n:
            summary += f" \u00b7 {err_n} source error(s)"
        self.summary_label.setText(summary)
        self._sync_buttons()

    def _sync_buttons(self) -> None:
        row = self.table.currentRow()
        count = self.table.rowCount()
        is_plugin_row = row in self._plugin_managed_rows
        self.move_up_btn.setEnabled(row > 0)
        self.move_down_btn.setEnabled(0 <= row < count - 1)
        self.remove_btn.setEnabled(0 <= row < count and not is_plugin_row)
        self.move_up_btn.setToolTip("")
        self.move_down_btn.setToolTip("")
        self.remove_btn.setToolTip(_PLUGIN_MANAGED_TOOLTIP if is_plugin_row else "")
        default_packs = self._default_pack_paths()
        if not default_packs:
            self.add_default_btn.setEnabled(False)
            return

        existing_keys = {
            norm_resolved_path(entry.path)[1] or os.path.normcase(entry.path)
            for entry in self._working_manager.entries()
        }
        has_missing = any(
            (norm_resolved_path(dp)[1] or os.path.normcase(str(dp))) not in existing_keys
            for dp in default_packs
        )
        self.add_default_btn.setEnabled(has_missing)


def format_hex_dump(
    base_addr: int,
    data: bytes,
    *,
    stock: bytes | None = None,
    bytes_per_row: int = 16,
) -> str:
    """Format raw ROM bytes into a classic hex + ASCII dump with optional stock diff markers."""
    if not data:
        return "(empty)"
    lines: list[str] = []
    for off in range(0, len(data), bytes_per_row):
        chunk = data[off : off + bytes_per_row]
        hex_parts: list[str] = []
        changed_here = False
        for i, byte in enumerate(chunk):
            pos = off + i
            if stock is not None and pos < len(stock) and stock[pos] != byte:
                hex_parts.append(f"{byte:02X}*")
                changed_here = True
            else:
                hex_parts.append(f"{byte:02X} ")
        hex_str = " ".join(hex_parts).ljust(bytes_per_row * 4 - 1)
        ascii_str = "".join(chr(b) if 32 <= b < 127 else "." for b in chunk)
        mark = "  <-- modified" if changed_here else ""
        lines.append(f"0x{base_addr + off:06X}  {hex_str}  |{ascii_str}|{mark}")
    return "\n".join(lines)


def _session_buffer_for_source(session: RomSession, source: str) -> bytes | bytearray:
    if source == "stock":
        return session.stock_bytes
    if source == "compare":
        if session.compare_bytes is None:
            raise ValueError("No compare ROM image loaded")
        return session.compare_bytes
    return session.working


class TablePropertiesDialog(QDialog):
    """Table metadata properties and raw ROM hex inspector (#243)."""

    _MAX_RAW_HEX_BYTES = 16384

    def __init__(
        self,
        session: RomSession,
        table_id: str,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._session = session
        self._table_id = table_id
        self._tbl = session.table(table_id)

        self.setWindowTitle(f"Table Properties & Raw Hex \u2014 {self._tbl.name}")
        self.resize(700, 520)

        root = QVBoxLayout(self)
        tabs = QTabWidget(self)
        tabs.addTab(self._build_properties_tab(tabs), "Properties")
        tabs.addTab(self._build_hex_tab(tabs), "Raw Hex")

        root.addWidget(tabs, 1)
        btns = QDialogButtonBox(QDialogButtonBox.StandardButton.Close, self)
        btns.rejected.connect(self.accept)
        btns.accepted.connect(self.accept)
        root.addWidget(btns)

        set_ui_ids(
            (
                (self, "dialog.rom_table_props"),
                (self.region_combo, "dialog.rom_table_props.region"),
                (self.source_combo, "dialog.rom_table_props.source"),
                (self.hex_view, "dialog.rom_table_props.hex_view"),
            )
        )
        self._rebuild_region_combo()
        self._refresh_hex()

    def _build_properties_tab(self, parent: QWidget) -> QWidget:
        tbl = self._tbl
        prop_tab = QWidget(parent)
        prop_layout = QVBoxLayout(prop_tab)
        meta_form = QFormLayout()
        meta_form.addRow("Name:", QLabel(tbl.name))
        meta_form.addRow("Table ID:", QLabel(tbl.id))
        meta_form.addRow("Category:", QLabel(tbl.category))
        meta_form.addRow(
            "Type / User Level:",
            QLabel(f"{tbl.type} \u00b7 Level {tbl.userlevel}"),
        )
        if tbl.feature_id is not None:
            feat = self._session.definition.feature_by_id(tbl.feature_id)
            feat_txt = f"{feat.label} ({tbl.feature_id})" if feat is not None else tbl.feature_id
            meta_form.addRow("Overlay Feature:", QLabel(feat_txt))
        if tbl.compare_base_table_id is not None:
            meta_form.addRow("Compare Base Table:", QLabel(tbl.compare_base_table_id))
        self._add_storage_metadata_rows(meta_form)
        self._add_scaling_and_axis_rows(meta_form)
        if tbl.description:
            desc = QLabel(tbl.description)
            desc.setWordWrap(True)
            meta_form.addRow("Description:", desc)
        prop_layout.addLayout(meta_form)
        prop_layout.addStretch(1)
        return prop_tab

    def _add_storage_metadata_rows(self, meta_form: QFormLayout) -> None:
        tbl = self._tbl
        if tbl.is_multi_segment_switch:
            addrs = ", ".join(
                f"0x{addr:06X}..0x{addr + seg_len - 1:06X} ({seg_len}B)"
                if seg_len > 1
                else f"0x{addr:06X} (1B)"
                for addr, seg_len in tbl.switch_regions
            )
            self.addresses_label = QLabel(addrs)
            self.addresses_label.setWordWrap(True)
            meta_form.addRow("ROM Address(es):", self.addresses_label)
            meta_form.addRow(
                "Storage:",
                QLabel(
                    f"{tbl.storage_type} ({tbl.endian}-endian, "
                    f"{len(tbl.switch_regions)} segments, {tbl.byte_length} bytes total)"
                ),
            )
        elif tbl.is_multi_address_bitwise:
            regions = tbl.bitwise_regions
            addrs = ", ".join(f"0x{addr:06X}" for addr, _seg_len in regions)
            self.addresses_label = QLabel(addrs)
            self.addresses_label.setWordWrap(True)
            meta_form.addRow("ROM Address(es):", self.addresses_label)
            meta_form.addRow(
                "Storage:",
                QLabel(
                    f"{tbl.storage_type} ({tbl.endian}-endian, "
                    f"{len(regions)} addresses, {len(tbl.bits or ())} flags)"
                ),
            )
        else:
            addrs = ", ".join(f"0x{a:06X}" for a in tbl.all_addresses)
            self.addresses_label = QLabel(addrs)
            meta_form.addRow("ROM Address(es):", self.addresses_label)
            mask_txt = f" \u00b7 bit_mask=0x{tbl.bit_mask:X}" if tbl.bit_mask is not None else ""
            meta_form.addRow(
                "Storage:",
                QLabel(
                    f"{tbl.storage_type} ({tbl.endian}-endian, {tbl.element_width}B/elem"
                    f"{mask_txt}) \u00b7 {tbl.rows}x{tbl.cols} ({tbl.byte_length} bytes)"
                ),
            )
        flags = [
            name
            for name, flag in (
                ("swap_xy", tbl.swap_xy),
                ("flip_x", tbl.flip_x),
                ("flip_y", tbl.flip_y),
            )
            if flag
        ]
        meta_form.addRow("Layout Flags:", QLabel(", ".join(flags) if flags else "none"))

    def _add_scaling_and_axis_rows(self, meta_form: QFormLayout) -> None:
        tbl = self._tbl
        if tbl.is_switch or tbl.is_bitwise or tbl.storage_type == "bloblist":
            meta_form.addRow("Encoding:", QLabel(f"{tbl.type} ({tbl.storage_type})"))
        else:
            active_sc = self._session.active_scaling(tbl.id)
            meta_form.addRow(
                "Active Scaling:",
                QLabel(
                    f"{active_sc.units or 'raw'} \u00b7 expr={active_sc.expression!r} \u00b7 "
                    f"to_raw={active_sc.to_raw!r} \u00b7 fmt={active_sc.format!r} \u00b7 "
                    f"{'writable' if active_sc.is_writable else 'read-only'}"
                ),
            )
            if len(tbl.available_scalings) > 1:
                sc_list = ", ".join(
                    f"{s.units or s.name or 'raw'} ({s.expression})" for s in tbl.available_scalings
                )
                meta_form.addRow("Available Scalings:", QLabel(sc_list))
        axes: tuple[tuple[Literal["x", "y"], str, object], ...] = (
            ("x", "X Axis", tbl.x_axis),
            ("y", "Y Axis", tbl.y_axis),
        )
        for ax_key, ax_label, _raw_ax in axes:
            ax = tbl.x_axis if ax_key == "x" else tbl.y_axis
            if ax is None:
                continue
            ax_sc = self._session.active_axis_scaling(tbl.id, ax_key)
            if ax.kind == "rom" and ax.address is not None:
                ax_info = (
                    f"{ax.name} @ 0x{ax.address:06X} ({ax.storage_type} {ax.endian}, "
                    f"len={ax.length}, units={ax_sc.units or 'raw'})"
                )
            else:
                ax_info = f"{ax.name} (static, len={ax.length}, units={ax_sc.units or 'raw'})"
            meta_form.addRow(f"{ax_label}:", QLabel(ax_info))

    def _build_hex_tab(self, parent: QWidget) -> QWidget:
        hex_tab = QWidget(parent)
        hex_layout = QVBoxLayout(hex_tab)
        bar = QHBoxLayout()
        bar.addWidget(QLabel("Region:"))
        self.region_combo = QComboBox(hex_tab)
        self.region_combo.currentIndexChanged.connect(self._refresh_hex)
        bar.addWidget(self.region_combo, 1)

        self.source_combo = QComboBox(hex_tab)
        self.source_combo.addItem("Current (working)", "current")
        self.source_combo.addItem("Original (stock)", "stock")
        if self._session.has_compare:
            cmp_lbl = self._session.compare_label or "Compare ROM"
            self.source_combo.addItem(f"Compare ({cmp_lbl})", "compare")
        self.source_combo.currentIndexChanged.connect(self._on_source_changed)
        bar.addWidget(self.source_combo)
        hex_layout.addLayout(bar)

        self.hex_view = QPlainTextEdit(hex_tab)
        self.hex_view.setReadOnly(True)
        self.hex_view.setLineWrapMode(QPlainTextEdit.LineWrapMode.NoWrap)
        self.hex_view.setStyleSheet(f"font-family: {MONO_CSS}; font-size: 11px;")
        hex_layout.addWidget(self.hex_view, 1)
        return hex_tab

    def _active_hex_table(self) -> tuple[RomSession | None, TableDef | None]:
        source = self.source_combo.currentData() or "current"
        if source == "compare" and self._session.compare_session is not None:
            matched = self._session.find_compare_table(self._tbl.id)
            if matched is None:
                return (self._session.compare_session, None)
            return matched
        return (self._session, self._tbl)

    def _rebuild_region_combo(self) -> None:
        prev_region = self.region_combo.currentData()
        _sess, tbl = self._active_hex_table()
        with QSignalBlocker(self.region_combo):
            self.region_combo.clear()
            if tbl is not None:
                if tbl.is_multi_segment_switch:
                    for idx_seg, (seg_addr, seg_len) in enumerate(tbl.switch_regions):
                        self.region_combo.addItem(
                            f"Segment {idx_seg + 1} @ 0x{seg_addr:06X} ({seg_len}B)",
                            f"segment:{idx_seg}",
                        )
                elif tbl.is_multi_address_bitwise:
                    for idx_seg, (seg_addr, seg_len) in enumerate(tbl.bitwise_regions):
                        self.region_combo.addItem(
                            f"Byte {idx_seg + 1} @ 0x{seg_addr:06X} ({seg_len}B)",
                            f"bitseg:{idx_seg}",
                        )
                else:
                    self.region_combo.addItem(
                        f"Table @ 0x{tbl.address:06X} ({tbl.byte_length}B)", "table"
                    )
                if (
                    tbl.x_axis is not None
                    and tbl.x_axis.kind == "rom"
                    and tbl.x_axis.address is not None
                ):
                    self.region_combo.addItem(
                        f"X Axis @ 0x{tbl.x_axis.address:06X} ({tbl.x_axis.byte_length}B)",
                        "x_axis",
                    )
                if (
                    tbl.y_axis is not None
                    and tbl.y_axis.kind == "rom"
                    and tbl.y_axis.address is not None
                ):
                    self.region_combo.addItem(
                        f"Y Axis @ 0x{tbl.y_axis.address:06X} ({tbl.y_axis.byte_length}B)",
                        "y_axis",
                    )
                idx = self.region_combo.findData(prev_region) if prev_region is not None else -1
                self.region_combo.setCurrentIndex(max(idx, 0))

    def _on_source_changed(self) -> None:
        self._rebuild_region_combo()
        self._refresh_hex()

    @staticmethod
    def _resolve_region_bounds(tbl: TableDef, region: object) -> tuple[int, int]:
        if isinstance(region, str) and region.startswith(("segment:", "bitseg:")):
            prefix, idx_str = region.split(":", 1)
            seg_idx = int(idx_str)
            regions = tbl.switch_regions if prefix == "segment" else tbl.bitwise_regions
            return (
                regions[seg_idx] if 0 <= seg_idx < len(regions) else (tbl.address, tbl.byte_length)
            )
        if region == "x_axis" and tbl.x_axis is not None and tbl.x_axis.address is not None:
            return tbl.x_axis.address, tbl.x_axis.byte_length
        if region == "y_axis" and tbl.y_axis is not None and tbl.y_axis.address is not None:
            return tbl.y_axis.address, tbl.y_axis.byte_length
        default_regions = (
            tbl.switch_regions
            if tbl.is_multi_segment_switch
            else (tbl.bitwise_regions if tbl.is_multi_address_bitwise else ())
        )
        if default_regions:
            return default_regions[0]
        return tbl.address, tbl.byte_length

    def _refresh_hex(self) -> None:
        region = self.region_combo.currentData() or "table"
        source = str(self.source_combo.currentData() or "current")
        sess, tbl = self._active_hex_table()
        if tbl is None:
            rid = sess.definition.rom_id.xmlid if sess is not None else "Compare ROM"
            self.hex_view.setPlainText(
                f"Table {self._tbl.name!r} has no name-matched counterpart in compare ROM {rid}."
            )
            return
        addr, length = self._resolve_region_bounds(tbl, region)
        try:
            if source == "compare" and self._session.compare_session is not None:
                if sess is None:
                    return
                buf: bytes | bytearray = sess.working
            else:
                buf = _session_buffer_for_source(self._session, source)
            if addr < 0 or addr + length > len(buf):
                self.hex_view.setPlainText(
                    f"Range [0x{addr:06X}, 0x{addr + length:06X}) out of bounds "
                    f"for buffer of {len(buf)} bytes."
                )
                return
            truncated = max(0, length - self._MAX_RAW_HEX_BYTES)
            show_len = min(length, self._MAX_RAW_HEX_BYTES)
            data = bytes(buf[addr : addr + show_len])
            stock = (
                bytes(self._session.stock_bytes[addr : addr + show_len])
                if source == "current" and addr + show_len <= len(self._session.stock_bytes)
                else None
            )
            text = format_hex_dump(addr, data, stock=stock)
            if truncated > 0:
                text += (
                    f"\n... truncated {truncated} remaining byte(s) "
                    f"(showing first {show_len} of {length} bytes)"
                )
            self.hex_view.setPlainText(text)
        except (ValueError, IndexError) as exc:
            self.hex_view.setPlainText(f"Unable to read raw bytes: {exc}")
