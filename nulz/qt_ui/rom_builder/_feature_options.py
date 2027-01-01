"""Per-feature option editor panel for Custom ROM Builder."""

from __future__ import annotations

from decimal import Decimal, InvalidOperation
from typing import TYPE_CHECKING

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDoubleSpinBox,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QSpinBox,
    QVBoxLayout,
    QWidget,
)

from nulz.qt_ui.rom_builder._wizard_chrome import checkbox_text_indent, rgba_tint
from nulz.qt_ui.theme import DARK_THEME, ThemeTokens
from nulz.qt_ui.ui_ids import set_ui_id

if TYPE_CHECKING:
    from nulz_studio_sdk.rom_builder import RomBuilderFeatureOptionSpec

OptionScalar = bool | int | float | str

_INT32_MIN = -(2**31)
_INT32_MAX = 2**31 - 1
_FLOAT_DEFAULT_BOUND = 1e12


def _choice_key(val: object) -> tuple[bool, object]:
    return (isinstance(val, bool), val)


def _float_decimals(*values: object, minimum: int = 3, maximum: int = 9) -> int:
    best = minimum
    for val in values:
        if isinstance(val, bool) or not isinstance(val, (int, float)):
            continue
        try:
            dec = Decimal(str(float(val))).normalize()
        except (InvalidOperation, ValueError):
            continue
        exp = dec.as_tuple().exponent
        if isinstance(exp, int) and exp < 0:
            best = max(best, -exp)
    return min(maximum, best)


class FeatureOptionsPanel(QFrame):
    """Per-feature option editor initialized from ``RomBuilderFeatureOptionSpec.default``."""

    options_changed = Signal()

    def __init__(
        self,
        feature_id: str,
        options: tuple[RomBuilderFeatureOptionSpec, ...],
        *,
        theme: ThemeTokens = DARK_THEME,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._feature_id = feature_id
        self._theme = theme
        self._specs: dict[str, RomBuilderFeatureOptionSpec] = {o.option_id: o for o in options}
        self._widgets: dict[str, QWidget] = {}
        self._choice_values: dict[str, list[OptionScalar]] = {}
        self.setObjectName(f"RomBuilderFeatureOptions_{feature_id}")
        self.setFrameShape(QFrame.Shape.NoFrame)
        set_ui_id(self, f"dialog.rom_builder.options.{feature_id}")

        root = QVBoxLayout(self)
        root.setContentsMargins(10, 8, 10, 8)
        root.setSpacing(10)

        for opt in options:
            widget = self._create_editor(opt)
            set_ui_id(widget, f"dialog.rom_builder.option.{feature_id}.{opt.option_id}")
            if opt.description:
                widget.setToolTip(opt.description)
            self._widgets[opt.option_id] = widget
            root.addWidget(self._build_option_block(opt, widget))

        self.apply_theme(theme)

    def _build_option_block(self, opt: RomBuilderFeatureOptionSpec, widget: QWidget) -> QWidget:
        block = QWidget(self)
        lay = QVBoxLayout(block)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(3)

        if opt.kind == "bool" and isinstance(widget, QCheckBox):
            widget.setText(opt.label)
            lay.addWidget(widget)
            if opt.description:
                desc = QLabel(opt.description, block)
                desc.setProperty("role", "muted")
                desc.setWordWrap(True)
                desc.setContentsMargins(checkbox_text_indent(widget), 0, 0, 0)
                lay.addWidget(desc)
            return block

        top = QHBoxLayout()
        top.setContentsMargins(0, 0, 0, 0)
        top.setSpacing(10)
        row_label = QLabel(f"{opt.label}:", block)
        row_label.setProperty("role", "muted")
        row_label.setAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
        if opt.description:
            row_label.setToolTip(opt.description)
        top.addWidget(row_label)
        top.addWidget(widget, 1)
        lay.addLayout(top)
        if opt.description:
            desc = QLabel(opt.description, block)
            desc.setProperty("role", "muted")
            desc.setWordWrap(True)
            lay.addWidget(desc)
        return block

    def apply_theme(self, theme: ThemeTokens) -> None:
        self._theme = theme
        bg = rgba_tint(theme.text, 0.035 if theme.is_dark else 0.03)
        self.setStyleSheet(
            f"QFrame#RomBuilderFeatureOptions_{self._feature_id} {{"
            f" background-color: {bg}; border: 1px solid {theme.thin}; border-radius: 4px; }}"
        )

    def _create_numeric_editor(self, opt: RomBuilderFeatureOptionSpec) -> QWidget:
        if opt.kind == "int":
            sb = QSpinBox(self)
            lo = (
                max(_INT32_MIN, min(_INT32_MAX, int(opt.min_value)))
                if opt.min_value is not None
                else _INT32_MIN
            )
            hi = (
                max(_INT32_MIN, min(_INT32_MAX, int(opt.max_value)))
                if opt.max_value is not None
                else _INT32_MAX
            )
            hi = max(hi, lo)
            sb.setRange(lo, hi)
            if opt.step is not None:
                sb.setSingleStep(max(1, int(opt.step)))
            if opt.unit:
                sb.setSuffix(f" {opt.unit}")
            if isinstance(opt.default, int) and not isinstance(opt.default, bool):
                sb.setValue(max(lo, min(hi, opt.default)))
            sb.valueChanged.connect(lambda _v: self.options_changed.emit())
            return sb
        dsb = QDoubleSpinBox(self)
        default_f = (
            float(opt.default)
            if isinstance(opt.default, (int, float)) and not isinstance(opt.default, bool)
            else None
        )
        lo_f = (
            float(opt.min_value)
            if opt.min_value is not None
            else min(-_FLOAT_DEFAULT_BOUND, default_f if default_f is not None else 0.0)
        )
        hi_f = (
            float(opt.max_value)
            if opt.max_value is not None
            else max(_FLOAT_DEFAULT_BOUND, default_f if default_f is not None else 0.0)
        )
        hi_f = max(hi_f, lo_f)
        dsb.setDecimals(_float_decimals(opt.default, opt.step, opt.min_value, opt.max_value))
        dsb.setRange(lo_f, hi_f)
        if opt.step is not None:
            dsb.setSingleStep(float(opt.step))
        if opt.unit:
            dsb.setSuffix(f" {opt.unit}")
        if default_f is not None:
            dsb.setValue(default_f)
        dsb.valueChanged.connect(lambda _v: self.options_changed.emit())
        return dsb

    def _create_choice_editor(self, opt: RomBuilderFeatureOptionSpec) -> QComboBox:
        combo = QComboBox(self)
        vals: list[OptionScalar] = []
        default_idx = 0
        for idx, choice in enumerate(opt.choices):
            combo.addItem(choice.label, idx)
            if choice.description:
                combo.setItemData(idx, choice.description, Qt.ItemDataRole.ToolTipRole)
            vals.append(choice.value)
            if opt.default is not None and _choice_key(choice.value) == _choice_key(opt.default):
                default_idx = idx
        self._choice_values[opt.option_id] = vals
        if vals:
            combo.setCurrentIndex(default_idx)
        combo.currentIndexChanged.connect(lambda _idx: self.options_changed.emit())
        return combo

    def _create_editor(self, opt: RomBuilderFeatureOptionSpec) -> QWidget:
        if opt.kind == "bool":
            cb = QCheckBox(self)
            cb.setChecked(bool(opt.default))
            cb.toggled.connect(lambda _v: self.options_changed.emit())
            return cb
        if opt.kind in {"int", "float"}:
            return self._create_numeric_editor(opt)
        if opt.kind == "choice":
            return self._create_choice_editor(opt)
        edit = QLineEdit(self)
        edit.setText(str(opt.default) if opt.default is not None else "")
        edit.textChanged.connect(lambda _t: self.options_changed.emit())
        return edit

    def values(self) -> dict[str, OptionScalar]:
        out: dict[str, OptionScalar] = {}
        for opt_id, opt in self._specs.items():
            w = self._widgets[opt_id]
            if opt.kind == "bool" and isinstance(w, QCheckBox):
                out[opt_id] = bool(w.isChecked())
            elif opt.kind == "int" and isinstance(w, QSpinBox):
                out[opt_id] = int(w.value())
            elif opt.kind == "float" and isinstance(w, QDoubleSpinBox):
                out[opt_id] = float(w.value())
            elif opt.kind == "choice" and isinstance(w, QComboBox):
                vals = self._choice_values.get(opt_id, [])
                idx = w.currentIndex()
                if 0 <= idx < len(vals):
                    out[opt_id] = vals[idx]
            elif isinstance(w, QLineEdit):
                out[opt_id] = w.text()
        return out

    def _set_choice_value(self, option_id: str, combo: QComboBox, value: object) -> bool:
        vals = self._choice_values.get(option_id, [])
        target_key = _choice_key(value)
        for idx, candidate in enumerate(vals):
            if _choice_key(candidate) == target_key:
                combo.setCurrentIndex(idx)
                return True
        return False

    def set_value(self, option_id: str, value: OptionScalar) -> bool:
        opt = self._specs.get(option_id)
        w = self._widgets.get(option_id)
        if opt is None or w is None:
            return False
        updated = False
        if opt.kind == "bool" and isinstance(w, QCheckBox):
            w.setChecked(bool(value))
            updated = True
        elif opt.kind == "int" and isinstance(w, QSpinBox):
            w.setValue(int(value))
            updated = True
        elif opt.kind == "float" and isinstance(w, QDoubleSpinBox):
            w.setDecimals(_float_decimals(value, minimum=w.decimals()))
            w.setValue(float(value))
            updated = True
        elif opt.kind == "choice" and isinstance(w, QComboBox):
            updated = self._set_choice_value(option_id, w, value)
        elif isinstance(w, QLineEdit):
            w.setText(str(value))
            updated = True
        return updated


__all__ = ["FeatureOptionsPanel", "OptionScalar"]
