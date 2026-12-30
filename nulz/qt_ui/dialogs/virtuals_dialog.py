"""Two-pane Virtual Parameters (fx) editor dialog with live formula validation and preview."""

from __future__ import annotations

import uuid
from typing import TYPE_CHECKING, cast

from PySide6.QtCore import QSignalBlocker, Qt
from PySide6.QtWidgets import (
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFormLayout,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QPushButton,
    QSpinBox,
    QTextEdit,
    QVBoxLayout,
    QWidget,
)

from nulz.channels import ChannelCatalog, sanitize_alias
from nulz.qt_ui.theme import MONO_CSS, configure_form_layout
from nulz.qt_ui.ui_ids import set_ui_ids
from nulz.virtuals import (
    MAX_VIRTUAL_PARAMS,
    VirtualEditValidator,
    VirtualEngine,
    VirtualParam,
    evaluate_compiled,
)

if TYPE_CHECKING:
    from nulz.controller import DashboardController

OPERATOR_CHIPS: tuple[tuple[str, str], ...] = (
    ("abs()", "abs()"),
    ("avg(a, b)", "avg(, )"),
    ("min(a, b)", "min(, )"),
    ("max(a, b)", "max(, )"),
    ("clamp()", "clamp(, 0, 100)"),
    ("sqrt()", "sqrt()"),
    ("pow()", "pow(, 2)"),
    ("round()", "round()"),
    ("if(c,a,b)", "if( > 0, , )"),
)


class VirtualsDialog(QDialog):
    """Two-pane editor for ``fx:`` virtual parameters with live validation and preview."""

    def __init__(
        self,
        *,
        controller: DashboardController,
        base_catalog: ChannelCatalog,
        virtuals: tuple[VirtualParam, ...],
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.setWindowTitle("Virtual Parameters (fx)")
        self.setMinimumSize(760, 500)
        self._controller = controller
        self._base_catalog = base_catalog
        self._params: list[VirtualParam] = list(virtuals)
        self._edit_validator = VirtualEditValidator(base_catalog, virtuals)
        self._preview_engine: VirtualEngine | None = None
        self._preview_engine_key: tuple[tuple[str, str, str], ...] | None = None
        self._current_index: int = -1
        self._loading_form = False
        self.result_virtuals: tuple[VirtualParam, ...] | None = None

        root = QVBoxLayout(self)
        root.setContentsMargins(14, 14, 14, 14)
        root.setSpacing(10)

        body = QHBoxLayout()
        body.setContentsMargins(0, 0, 0, 0)
        body.setSpacing(14)
        body.addWidget(self._build_left_pane())
        body.addWidget(self._build_right_pane(base_catalog), 1)
        root.addLayout(body, 1)

        box = QDialogButtonBox(QDialogButtonBox.StandardButton.Cancel, self)
        self.save_btn = box.addButton("Save && Apply", QDialogButtonBox.ButtonRole.AcceptRole)
        self.save_btn.setDefault(True)
        self.save_btn.clicked.connect(self._on_save)
        box.rejected.connect(self.reject)
        root.addWidget(box)

        for widget in (self.name_edit, self.alias_edit, self.unit_edit, self.desc_edit):
            widget.textChanged.connect(self._on_form_edited)
        self.digits_spin.valueChanged.connect(self._on_form_edited)
        self.formula_edit.textChanged.connect(self._on_form_edited)

        set_ui_ids(
            [
                (self, "dialog.virtuals"),
                (self.list_widget, "dialog.virtuals.list"),
                (self.add_btn, "dialog.virtuals.add_btn"),
                (self.dup_btn, "dialog.virtuals.dup_btn"),
                (self.del_btn, "dialog.virtuals.del_btn"),
                (self.name_edit, "dialog.virtuals.name"),
                (self.alias_edit, "dialog.virtuals.alias"),
                (self.unit_edit, "dialog.virtuals.unit"),
                (self.digits_spin, "dialog.virtuals.digits"),
                (self.desc_edit, "dialog.virtuals.desc"),
                (self.channel_picker, "dialog.virtuals.channel_picker"),
                (self.insert_btn, "dialog.virtuals.insert_btn"),
                (self.formula_edit, "dialog.virtuals.formula"),
                (self.validation_label, "dialog.virtuals.validation"),
                (self.preview_label, "dialog.virtuals.preview"),
                (self.save_btn, "dialog.virtuals.save_btn"),
            ]
        )
        self._rebuild_list(select_row=0 if self._params else -1)

    def _build_left_pane(self) -> QWidget:
        left = QWidget(self)
        left.setFixedWidth(250)
        lbox = QVBoxLayout(left)
        lbox.setContentsMargins(0, 0, 0, 0)
        lbox.setSpacing(8)
        left_hdr = QLabel("Virtual Parameters", left)
        left_hdr.setStyleSheet("font-size: 13px; font-weight: 600;")
        lbox.addWidget(left_hdr)
        self.list_widget = QListWidget(left)
        self.list_widget.currentRowChanged.connect(self._on_select_row)
        lbox.addWidget(self.list_widget, 1)

        lbtns = QHBoxLayout()
        lbtns.setSpacing(6)
        self.add_btn = QPushButton("Add")
        self.add_btn.clicked.connect(self._add_param)
        self.dup_btn = QPushButton("Duplicate")
        self.dup_btn.clicked.connect(self._duplicate_param)
        self.del_btn = QPushButton("Delete")
        self.del_btn.clicked.connect(self._delete_param)
        lbtns.addWidget(self.add_btn)
        lbtns.addWidget(self.dup_btn)
        lbtns.addWidget(self.del_btn)
        lbox.addLayout(lbtns)
        return left

    def _build_right_pane(self, base_catalog: ChannelCatalog) -> QWidget:
        right = QWidget(self)
        rbox = QVBoxLayout(right)
        rbox.setContentsMargins(0, 0, 0, 0)
        rbox.setSpacing(8)

        right_hdr = QLabel("Parameter Details", right)
        right_hdr.setStyleSheet("font-size: 13px; font-weight: 600;")
        rbox.addWidget(right_hdr)

        form = configure_form_layout(QFormLayout(), spacing=8)
        self.name_edit = QLineEdit()
        self.name_edit.setMaxLength(64)
        self.alias_edit = QLineEdit()
        self.alias_edit.setMaxLength(32)
        self.unit_edit = QLineEdit()
        self.unit_edit.setMaxLength(16)
        self.digits_spin = QSpinBox()
        self.digits_spin.setRange(0, 6)
        self.digits_spin.setMaximumWidth(96)
        self.desc_edit = QLineEdit()
        self.desc_edit.setMaxLength(256)
        form.addRow("Name:", self.name_edit)
        form.addRow("Alias (fx:<alias>):", self.alias_edit)
        form.addRow("Unit:", self.unit_edit)
        form.addRow("Digits:", self.digits_spin)
        form.addRow("Description:", self.desc_edit)
        rbox.addLayout(form)

        rbox.addLayout(self._build_channel_insert_row(base_catalog))
        rbox.addLayout(self._build_operator_chips())

        formula_hdr = QLabel("Formula")
        formula_hdr.setStyleSheet("font-weight: 600;")
        rbox.addWidget(formula_hdr)
        fn_hint = QLabel("Functions: abs, min, max, avg, clamp, sqrt, pow, round, if, and, or, not")
        fn_hint.setProperty("role", "muted")
        rbox.addWidget(fn_hint)
        self.formula_edit = QTextEdit()
        self.formula_edit.setTabChangesFocus(True)
        self.formula_edit.setStyleSheet(f"font-family: {MONO_CSS}; font-size: 12px;")
        self.formula_edit.setMaximumHeight(92)
        self.formula_edit.setPlaceholderText("e.g. (mafb1 + mafb2) / 2")
        rbox.addWidget(self.formula_edit)

        self.validation_label = QLabel("")
        self.validation_label.setWordWrap(True)
        rbox.addWidget(self.validation_label)

        self.preview_label = QLabel("")
        self.preview_label.setWordWrap(True)
        self.preview_label.setProperty("role", "muted")
        rbox.addWidget(self.preview_label)
        rbox.addStretch(1)
        return right

    def _build_channel_insert_row(self, base_catalog: ChannelCatalog) -> QHBoxLayout:
        insert_row = QHBoxLayout()
        insert_row.setSpacing(8)
        insert_row.addWidget(QLabel("Insert channel:"))
        self.channel_picker = QComboBox()
        for spec in base_catalog:
            if spec.numeric:
                self.channel_picker.addItem(f"{spec.label} [{spec.alias}]", spec.alias)
        insert_row.addWidget(self.channel_picker, 1)
        self.insert_btn = QPushButton("Insert")
        self.insert_btn.clicked.connect(self._insert_selected_channel)
        insert_row.addWidget(self.insert_btn)
        return insert_row

    def _build_operator_chips(self) -> QGridLayout:
        chips_grid = QGridLayout()
        chips_grid.setContentsMargins(0, 2, 0, 2)
        chips_grid.setHorizontalSpacing(6)
        chips_grid.setVerticalSpacing(6)
        per_row = 5
        for idx, (caption, snippet) in enumerate(OPERATOR_CHIPS):
            chip = QPushButton(caption)
            chip.setObjectName("VirtualChipBtn")
            chip.setFocusPolicy(Qt.FocusPolicy.ClickFocus)
            chip.clicked.connect(lambda _c=False, sn=snippet: self._insert_snippet(sn))
            chips_grid.addWidget(chip, idx // per_row, idx % per_row)
        return chips_grid

    def _sync_limit_buttons(self) -> None:
        can_add = len(self._params) < MAX_VIRTUAL_PARAMS
        self.add_btn.setEnabled(can_add)
        self.dup_btn.setEnabled(can_add)

    def _rebuild_list(self, select_row: int) -> None:
        with QSignalBlocker(self.list_widget):
            self.list_widget.clear()
            for param in self._params:
                self.list_widget.addItem(QListWidgetItem(f"{param.name}  ({param.key})"))
            if 0 <= select_row < len(self._params):
                self.list_widget.setCurrentRow(select_row)
        self._sync_limit_buttons()
        if 0 <= select_row < len(self._params):
            self._load_param(select_row)
        else:
            self._current_index = -1
            self._clear_form()

    def _set_validation_status(self, role: str, text: str) -> None:
        self.validation_label.setProperty("role", role)
        self.validation_label.style().unpolish(self.validation_label)
        self.validation_label.style().polish(self.validation_label)
        self.validation_label.setText(text)

    def _clear_form(self) -> None:
        self._loading_form = True
        self.name_edit.setText("")
        self.alias_edit.setText("")
        self.unit_edit.setText("")
        self.digits_spin.setValue(2)
        self.desc_edit.setText("")
        self.formula_edit.setPlainText("")
        self._set_validation_status("muted", "Click Add to create a virtual parameter.")
        self.preview_label.setText("")
        self._loading_form = False

    def _load_param(self, index: int) -> None:
        self._current_index = index
        param = self._params[index]
        self._loading_form = True
        self.name_edit.setText(param.name)
        self.alias_edit.setText(param.effective_alias)
        self.unit_edit.setText(param.unit)
        self.digits_spin.setValue(param.digits)
        self.desc_edit.setText(param.description)
        self.formula_edit.setPlainText(param.formula)
        self._loading_form = False
        self._validate_and_preview()

    def _on_select_row(self, row: int) -> None:
        if 0 <= row < len(self._params):
            self._load_param(row)
        else:
            self._current_index = -1
            self._clear_form()

    def _on_form_edited(self) -> None:
        if self._loading_form or not (0 <= self._current_index < len(self._params)):
            return
        cur = self._params[self._current_index]
        name = self.name_edit.text().strip() or cur.name
        alias_raw = self.alias_edit.text().strip() or sanitize_alias(name)
        alias = sanitize_alias(alias_raw)
        updated = VirtualParam(
            id=cur.id,
            name=name,
            formula=self.formula_edit.toPlainText().strip(),
            alias=alias,
            unit=self.unit_edit.text().strip(),
            digits=int(self.digits_spin.value()),
            description=self.desc_edit.text().strip(),
        )
        self._params[self._current_index] = updated
        item = cast("QListWidgetItem | None", self.list_widget.item(self._current_index))
        if item is not None:
            item.setText(f"{updated.name}  ({updated.key})")
        self._validate_and_preview()

    def _insert_selected_channel(self) -> None:
        alias = self.channel_picker.currentData()
        if isinstance(alias, str) and alias:
            self._insert_snippet(alias)

    def _insert_snippet(self, snippet: str) -> None:
        cursor = self.formula_edit.textCursor()
        cursor.insertText(snippet)
        self.formula_edit.setFocus()

    def _get_preview_engine(self) -> VirtualEngine:
        key = tuple((param.key, param.name, param.formula) for param in self._params)
        if self._preview_engine is None or self._preview_engine_key != key:
            self._preview_engine = VirtualEngine(self._base_catalog, self._params)
            self._preview_engine_key = key
        return self._preview_engine

    def _validate_and_preview(self) -> bool:
        if not (0 <= self._current_index < len(self._params)):
            return True
        current = self._params[self._current_index]
        evaluation = self._edit_validator.check_index(self._current_index, self._params)
        validation = evaluation.check
        if evaluation.status == "unavailable":
            missing_text = ", ".join(validation.missing_channels)
            self._set_validation_status(
                "warn",
                f"Unavailable in current source · Missing: {missing_text}",
            )
            self.preview_label.setText(
                "Preserved on save; evaluates when all referenced channels are available."
            )
            return True
        if evaluation.status != "valid" or validation.compiled is None:
            self._set_validation_status("error", f"Error: {validation.error}")
            self.preview_label.setText("")
            return False

        deps_text = ", ".join(validation.dependencies) if validation.dependencies else "none"
        self._set_validation_status("ok", f"Valid formula · Dependencies: {deps_text}")

        engine = self._get_preview_engine()
        numeric = self._controller.model.numeric_values()
        # Include other evaluated virtuals for previewing chained formulas.
        for k, v in engine.evaluate_all(numeric.get).items():
            if v is not None:
                numeric[k] = v
        val = evaluate_compiled(validation.compiled, numeric.get)
        unit = f" {current.unit}" if current.unit else ""
        if val is None:
            preview_val = "--"
        else:
            preview_val = f"{val:.0f}" if current.digits == 0 else f"{val:.{current.digits}f}"
        dep_readouts = [
            f"{d}={numeric[d]:.2f}" if d in numeric else f"{d}=--"
            for d in validation.dependencies[:6]
        ]
        self.preview_label.setText(
            f"Live preview: {preview_val}{unit}"
            + (f"   ({', '.join(dep_readouts)})" if dep_readouts else "")
        )
        return True

    def _next_unique_duplicate_name(self, base_name: str) -> str:
        used_names = {param.name.strip() for param in self._params}
        cleaned = base_name.strip() or "Virtual"
        first_suffix = " Copy"
        candidate = f"{cleaned[: 64 - len(first_suffix)].rstrip()}{first_suffix}"
        if candidate not in used_names:
            return candidate
        counter = 2
        while True:
            suffix = f" Copy {counter}"
            candidate = f"{cleaned[: 64 - len(suffix)].rstrip()}{suffix}"
            if candidate not in used_names:
                return candidate
            counter += 1

    def _next_unique_alias(self, base_alias: str) -> str:
        used_keys = {param.key for param in self._params}
        base = sanitize_alias(base_alias)
        counter = 2
        while True:
            suffix = f"_{counter}"
            prefix = base[: 28 - len(suffix)].rstrip("_") or "ch"
            candidate = sanitize_alias(f"{prefix}{suffix}")
            if f"fx:{candidate}" not in used_keys:
                return candidate
            counter += 1

    def _add_param(self) -> None:
        if len(self._params) >= MAX_VIRTUAL_PARAMS:
            return
        used_names = {param.name.strip() for param in self._params}
        used_keys = {param.key for param in self._params}
        idx = len(self._params) + 1
        while True:
            name = f"Virtual {idx}"
            alias = sanitize_alias(f"virtual_{idx}")
            if name not in used_names and f"fx:{alias}" not in used_keys:
                break
            idx += 1
        param = VirtualParam(
            id=f"vp-{uuid.uuid4().hex[:8]}",
            name=name,
            formula="rpm",
            alias=alias,
            unit="",
            digits=2,
            description="",
        )
        self._params.append(param)
        self._rebuild_list(select_row=len(self._params) - 1)

    def _duplicate_param(self) -> None:
        if len(self._params) >= MAX_VIRTUAL_PARAMS or not (
            0 <= self._current_index < len(self._params)
        ):
            return
        src = self._params[self._current_index]
        copy_param = VirtualParam(
            id=f"vp-{uuid.uuid4().hex[:8]}",
            name=self._next_unique_duplicate_name(src.name),
            formula=src.formula,
            alias=self._next_unique_alias(src.effective_alias),
            unit=src.unit,
            digits=src.digits,
            description=src.description,
        )
        self._params.append(copy_param)
        self._rebuild_list(select_row=len(self._params) - 1)

    def _delete_param(self) -> None:
        if not (0 <= self._current_index < len(self._params)):
            return
        self._params.pop(self._current_index)
        next_row = min(self._current_index, len(self._params) - 1)
        self._rebuild_list(select_row=next_row)

    def _on_save(self) -> None:
        blocking_idx = self._edit_validator.first_blocking_index(
            self._params,
            prefer_index=self._current_index
            if 0 <= self._current_index < len(self._params)
            else None,
        )
        if blocking_idx is not None:
            if self.list_widget.currentRow() != blocking_idx:
                self.list_widget.setCurrentRow(blocking_idx)
            else:
                self._validate_and_preview()
            return
        self.result_virtuals = tuple(self._params)
        self.accept()
