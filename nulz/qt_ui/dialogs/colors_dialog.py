"""Channel color management dialogs: ColorsDialog and ColorPickerDialog."""

from __future__ import annotations

from typing import TYPE_CHECKING, cast

from PySide6.QtCore import QRectF, QSize, Qt
from PySide6.QtGui import QColor, QIcon, QPainter, QPen, QPixmap
from PySide6.QtWidgets import (
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QGridLayout,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QPushButton,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from nulz.channels import (
    AUTO_TRACE_PALETTE,
    COLOR_MODES,
    ChannelCatalog,
    assign_workspace_colors,
    normalize_color_spec,
)
from nulz.qt_ui.services import resolve_dialog_service
from nulz.qt_ui.theme import DARK_THEME, ThemeTokens
from nulz.qt_ui.ui_ids import set_ui_ids

if TYPE_CHECKING:
    from collections.abc import Callable

    from nulz.qt_ui.services import DialogService
    from nulz.workspace import Workspace

PALETTE_PRESETS = ("neutral", *AUTO_TRACE_PALETTE)


def _swatch_icon(color: QColor, border: QColor, size: int = 12) -> QIcon:
    """Render a crisp rounded HiDPI swatch icon without CSS border-left corner artifacts."""
    scale = 2
    px = QPixmap(size * scale, size * scale)
    px.fill(Qt.GlobalColor.transparent)
    painter = QPainter(px)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing)
    painter.setBrush(color)
    painter.setPen(QPen(border, 1.2))
    painter.drawRoundedRect(QRectF(1.0, 1.0, size * scale - 2.0, size * scale - 2.0), 4.0, 4.0)
    painter.end()
    px.setDevicePixelRatio(float(scale))
    return QIcon(px)


class ColorPickerDialog(QDialog):
    """Pick a palette preset token, custom hex color, or reset to Auto for one channel."""

    def __init__(  # noqa: PLR0913
        self,
        *,
        channel_label: str,
        current_override: str | None,
        auto_spec: str,
        value_preview: str = "",
        on_open_all_colors: Callable[[], None] | None = None,
        theme: ThemeTokens = DARK_THEME,
        dialogs: DialogService | None = None,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._dialogs = dialogs
        self.setWindowTitle(f"Channel Color - {channel_label}")
        self.setMinimumWidth(360)
        self._theme = theme
        self._on_open_all_colors = on_open_all_colors
        self.chosen_override: str | None = current_override
        self.reset_to_auto: bool = False

        root = QVBoxLayout(self)
        root.setSpacing(10)

        preview_sfx = f"  ·  Live: {value_preview}" if value_preview else ""
        info = QLabel(f"Channel: {channel_label}{preview_sfx}  (Auto: {auto_spec})")
        info.setProperty("role", "muted")
        root.addWidget(info)

        root.addLayout(self._build_preset_grid(current_override))
        root.addLayout(self._build_hex_row(current_override))

        self.error_label = QLabel("")
        self.error_label.setProperty("role", "error")
        root.addWidget(self.error_label)

        box = QDialogButtonBox(QDialogButtonBox.StandardButton.Cancel, self)
        reset_btn = box.addButton("Reset to Auto", QDialogButtonBox.ButtonRole.ResetRole)
        reset_btn.clicked.connect(self._reset_auto)
        if on_open_all_colors is not None:
            all_btn = box.addButton("All channel colors...", QDialogButtonBox.ButtonRole.ActionRole)
            all_btn.clicked.connect(self._open_all)
        box.rejected.connect(self.reject)
        root.addWidget(box)
        set_ui_ids(
            [
                (self, "dialog.color_picker"),
                (self.hex_edit, "dialog.color_picker.hex"),
            ]
        )

    def _build_preset_grid(self, current_override: str | None) -> QGridLayout:
        grid = QGridLayout()
        grid.setSpacing(6)
        swatch_border = QColor(self._theme.line)
        for idx, token in enumerate(PALETTE_PRESETS):
            btn = QPushButton(f"  {token.title()}")
            qcol = self._theme.trace_color(token)
            btn.setIcon(_swatch_icon(qcol, swatch_border, 12))
            btn.setIconSize(QSize(12, 12))
            is_cur = (current_override or "").strip().lower() == token
            border_col = self._theme.cyan if is_cur else self._theme.line
            btn.setStyleSheet(
                f"text-align: left; padding: 4px 10px; border: 1px solid {border_col};"
            )
            btn.clicked.connect(lambda _checked=False, tok=token: self._select_token(tok))
            grid.addWidget(btn, idx // 2, idx % 2)
        return grid

    def _build_hex_row(self, current_override: str | None) -> QHBoxLayout:
        hex_row = QHBoxLayout()
        hex_row.addWidget(QLabel("Custom Hex"))
        initial_hex = current_override if (current_override or "").startswith("#") else ""
        self.hex_edit = QLineEdit(initial_hex)
        self.hex_edit.setPlaceholderText("#429aff")
        hex_row.addWidget(self.hex_edit, 1)
        pick_btn = QPushButton("Pick...")
        pick_btn.clicked.connect(self._open_qcolor)
        hex_row.addWidget(pick_btn)
        apply_hex_btn = QPushButton("Use Hex")
        apply_hex_btn.clicked.connect(self._apply_hex)
        hex_row.addWidget(apply_hex_btn)
        return hex_row

    def _open_all(self) -> None:
        self.reject()
        if self._on_open_all_colors is not None:
            self._on_open_all_colors()

    def _select_token(self, token: str) -> None:
        self.chosen_override = token
        self.reset_to_auto = False
        self.accept()

    def _open_qcolor(self) -> None:
        initial = self._theme.trace_color(self.chosen_override or "blue")
        color = resolve_dialog_service(self, self._dialogs).pick_color(
            initial, self, "Pick Channel Color"
        )
        if color.isValid():
            self.hex_edit.setText(color.name())

    def _apply_hex(self) -> None:
        normalized = normalize_color_spec(self.hex_edit.text().strip())
        if normalized is None:
            self.error_label.setText("Enter a valid hex color (#RRGGBB) or palette token.")
            return
        self.chosen_override = normalized
        self.reset_to_auto = False
        self.accept()

    def _reset_auto(self) -> None:
        self.chosen_override = None
        self.reset_to_auto = True
        self.accept()


class ColorsDialog(QDialog):
    """Configure workspace auto-assignment mode and per-channel manual color overrides."""

    def __init__(
        self,
        *,
        workspace: Workspace,
        catalog: ChannelCatalog,
        theme: ThemeTokens = DARK_THEME,
        dialogs: DialogService | None = None,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._dialogs = dialogs
        self.setWindowTitle("Channel Colors")
        self.setMinimumSize(580, 440)
        self._workspace = workspace
        self._catalog = catalog
        self._theme = theme
        self.color_mode: str = workspace.color_mode
        self.overrides: dict[str, str] = dict(workspace.colors)
        self._visible_keys: list[str] = []

        root = QVBoxLayout(self)
        root.setSpacing(8)
        root.addLayout(self._build_top_bar())
        root.addWidget(self._build_table(), 1)
        root.addLayout(self._build_actions_row())
        root.addWidget(self._build_dialog_buttons())

        set_ui_ids(
            [
                (self, "dialog.colors"),
                (self.mode_combo, "dialog.colors.mode"),
                (self.scope_combo, "dialog.colors.scope"),
                (self.search_edit, "dialog.colors.search"),
                (self.table, "dialog.colors.table"),
            ]
        )
        self._rebuild_table()

    def _build_top_bar(self) -> QHBoxLayout:
        top = QHBoxLayout()
        top.addWidget(QLabel("Auto-assignment"))
        self.mode_combo = QComboBox()
        mode_labels = {
            "significant": "Significant + Plots",
            "plots": "Plots & Instruments Only",
            "all": "All Channels",
        }
        for mode in COLOR_MODES:
            self.mode_combo.addItem(mode_labels.get(mode, mode), mode)
        idx = self.mode_combo.findData(self.color_mode)
        if idx >= 0:
            self.mode_combo.setCurrentIndex(idx)
        self.mode_combo.currentIndexChanged.connect(self._on_mode_changed)
        top.addWidget(self.mode_combo)

        top.addWidget(QLabel("Scope"))
        self.scope_combo = QComboBox()
        self.scope_combo.addItem("Active Tab", "tab")
        self.scope_combo.addItem("All Channels", "all")
        self.scope_combo.addItem("Custom Overrides", "custom")
        self.scope_combo.currentIndexChanged.connect(self._rebuild_table)
        top.addWidget(self.scope_combo)

        self.search_edit = QLineEdit()
        self.search_edit.setPlaceholderText("Filter...")
        self.search_edit.textChanged.connect(self._rebuild_table)
        top.addWidget(self.search_edit, 1)
        return top

    def _build_table(self) -> QTableWidget:
        self.table = QTableWidget(0, 4, self)
        self.table.setHorizontalHeaderLabels(["Channel", "Group", "Color", "Source"])
        hdr = self.table.horizontalHeader()
        hdr.setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        hdr.setSectionResizeMode(1, QHeaderView.ResizeMode.ResizeToContents)
        hdr.setSectionResizeMode(2, QHeaderView.ResizeMode.ResizeToContents)
        hdr.setSectionResizeMode(3, QHeaderView.ResizeMode.ResizeToContents)
        self.table.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
        self.table.setSelectionMode(QTableWidget.SelectionMode.SingleSelection)
        self.table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self.table.verticalHeader().setVisible(False)
        self.table.itemDoubleClicked.connect(lambda _item: self._edit_selected())
        return self.table

    def _build_actions_row(self) -> QHBoxLayout:
        actions_row = QHBoxLayout()
        edit_btn = QPushButton("Edit Color...")
        edit_btn.clicked.connect(self._edit_selected)
        actions_row.addWidget(edit_btn)

        reset_one_btn = QPushButton("Reset Selected")
        reset_one_btn.clicked.connect(self._reset_selected)
        actions_row.addWidget(reset_one_btn)

        reset_all_btn = QPushButton("Reset All Overrides")
        reset_all_btn.clicked.connect(self._reset_all)
        actions_row.addWidget(reset_all_btn)
        actions_row.addStretch(1)
        return actions_row

    def _build_dialog_buttons(self) -> QDialogButtonBox:
        box = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Cancel | QDialogButtonBox.StandardButton.Ok,
            self,
        )
        apply_btn = cast("QPushButton | None", box.button(QDialogButtonBox.StandardButton.Ok))
        if apply_btn is not None:
            apply_btn.setText("Apply")
            apply_btn.setDefault(True)
            apply_btn.clicked.connect(self.accept)
        box.rejected.connect(self.reject)
        return box

    def _on_mode_changed(self) -> None:
        self.color_mode = str(self.mode_combo.currentData())
        self._rebuild_table()

    def _active_tab_keys(self) -> set[str]:
        active = self._workspace.active_tab
        if active is None:
            return set()
        return {k for w in active.widgets for k in w.ids}

    def _rebuild_table(self) -> None:
        assignment = assign_workspace_colors(
            self._workspace.tabs,
            self._catalog,
            color_mode=self.color_mode,
            overrides=self.overrides,
        )
        scope = str(self.scope_combo.currentData())
        tab_keys = self._active_tab_keys()
        needle = self.search_edit.text().strip().lower()

        rows: list[str] = []
        for spec in self._catalog:
            if scope == "tab" and spec.key not in tab_keys:
                continue
            if scope == "custom" and spec.key not in self.overrides:
                continue
            if needle and needle not in spec.label.lower() and needle not in spec.key.lower():
                continue
            rows.append(spec.key)
        self._visible_keys = rows
        self.table.setRowCount(len(rows))
        for r_idx, key in enumerate(rows):
            spec = self._catalog.require(key)
            eff = assignment.effective.get(key, "neutral")
            qcol = self._theme.trace_color(eff)
            self.table.setItem(r_idx, 0, QTableWidgetItem(spec.label))
            self.table.setItem(r_idx, 1, QTableWidgetItem(spec.group))
            color_item = QTableWidgetItem(f"■ {eff}")
            color_item.setForeground(qcol)
            self.table.setItem(r_idx, 2, color_item)
            self.table.setItem(
                r_idx,
                3,
                QTableWidgetItem("Custom" if key in self.overrides else "Auto"),
            )

    def _selected_key(self) -> str | None:
        row = self.table.currentRow()
        if 0 <= row < len(self._visible_keys):
            return self._visible_keys[row]
        return None

    def _edit_selected(self) -> None:
        key = self._selected_key()
        if key is None:
            return
        assignment = assign_workspace_colors(
            self._workspace.tabs,
            self._catalog,
            color_mode=self.color_mode,
            overrides=self.overrides,
        )
        dlg = ColorPickerDialog(
            channel_label=self._catalog.label_for(key),
            current_override=self.overrides.get(key),
            auto_spec=assignment.auto.get(key, "neutral"),
            theme=self._theme,
            dialogs=self._dialogs,
            parent=self,
        )
        if dlg.exec() != dlg.DialogCode.Accepted:
            return
        if dlg.reset_to_auto:
            self.overrides.pop(key, None)
        elif dlg.chosen_override is not None:
            self.overrides[key] = dlg.chosen_override
        self._rebuild_table()

    def _reset_selected(self) -> None:
        key = self._selected_key()
        if key is not None and key in self.overrides:
            self.overrides.pop(key, None)
            self._rebuild_table()

    def _reset_all(self) -> None:
        self.overrides.clear()
        self._rebuild_table()
