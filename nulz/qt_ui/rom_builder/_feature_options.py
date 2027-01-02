"""Per-feature option editor panel for Custom ROM Builder."""

from __future__ import annotations

import math
from decimal import Decimal, InvalidOperation
from typing import TYPE_CHECKING

from PySide6.QtCore import QSignalBlocker, Qt, Signal
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDoubleSpinBox,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPushButton,
    QSizePolicy,
    QSpinBox,
    QVBoxLayout,
    QWidget,
)

from nulz.qt_ui.rom_builder._auto_int_option import (
    SLIDER_DEBOUNCE_MS,
    OptionScalar,
    _AutoIntRangeEditor,
    _HexSpinBox,
    format_effective_int_value,
    format_hex_int,
    format_kib_hint,
    hex_min_digits,
    snap_int_to_step,
)
from nulz.qt_ui.rom_builder._budget_bar import is_dynamic_ram_pool_span
from nulz.qt_ui.rom_builder._wizard_chrome import (
    ElidedContextLabel,
    PillBadge,
    checkbox_text_indent,
    rgba_tint,
)
from nulz.qt_ui.theme import DARK_THEME, ThemeTokens
from nulz.qt_ui.ui_ids import set_ui_id

if TYPE_CHECKING:
    from nulz_studio_sdk.rom_builder import RomBuilderFeatureOptionSpec, RomBuilderPlan
    from PySide6.QtGui import QMouseEvent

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


class _ClickableElidedLabel(ElidedContextLabel):
    """Single-line elided label that emits ``clicked`` on left-button release."""

    clicked = Signal()

    def __init__(self, text: str = "", parent: QWidget | None = None) -> None:
        super().__init__(text, parent)
        self.setCursor(Qt.CursorShape.PointingHandCursor)

    def mouseReleaseEvent(self, event: QMouseEvent) -> None:
        if event.button() == Qt.MouseButton.LeftButton and self.rect().contains(event.pos()):
            self.clicked.emit()
        super().mouseReleaseEvent(event)


class FeatureOptionsPanel(QFrame):
    """Per-feature option editor initialized from ``RomBuilderFeatureOptionSpec.default``."""

    options_changed = Signal()
    pending_changed = Signal(bool)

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
        self._auto_editors: dict[str, _AutoIntRangeEditor] = {}
        self._was_pending = False
        self._auto_byte_option_ids: frozenset[str] = frozenset(
            o.option_id
            for o in options
            if o.kind == "int" and o.supports_auto and o.unit.strip().lower() == "b"
        )
        self._choice_values: dict[str, list[OptionScalar]] = {}
        self._advanced_specs: tuple[RomBuilderFeatureOptionSpec, ...] = tuple(
            o for o in options if o.advanced
        )
        self._advanced_toggle: QPushButton | None = None
        self._advanced_summary: _ClickableElidedLabel | None = None
        self._advanced_reset_btn: QPushButton | None = None
        self._advanced_badge: PillBadge | None = None
        self._advanced_divider: QFrame | None = None
        self._advanced_body: QWidget | None = None
        self.setObjectName(f"RomBuilderFeatureOptions_{feature_id}")
        self.setFrameShape(QFrame.Shape.NoFrame)
        set_ui_id(self, f"dialog.rom_builder.options.{feature_id}")

        primary_opts = [o for o in options if not o.advanced]
        root = QVBoxLayout(self)
        if primary_opts:
            root.setContentsMargins(10, 8, 10, 8)
            root.setSpacing(10)
        else:
            root.setContentsMargins(10, 6, 10, 6)
            root.setSpacing(6)

        for opt in primary_opts:
            root.addWidget(self._register_option_block(opt))

        if self._advanced_specs:
            self._build_advanced_section(root, has_primary=bool(primary_opts))

        self.options_changed.connect(self._refresh_advanced_header)
        self._refresh_advanced_header()
        self.apply_theme(theme)

    def _register_option_block(self, opt: RomBuilderFeatureOptionSpec) -> QWidget:
        widget = self._create_editor(opt)
        set_ui_id(widget, f"dialog.rom_builder.option.{self._feature_id}.{opt.option_id}")
        if opt.description:
            widget.setToolTip(opt.description)
        self._widgets[opt.option_id] = widget
        return self._build_option_block(opt, widget)

    def _build_advanced_header(self) -> QHBoxLayout:
        hdr = QHBoxLayout()
        hdr.setContentsMargins(0, 0, 0, 0)
        hdr.setSpacing(6)

        toggle = QPushButton("\u25b8 Advanced", self)
        toggle.setObjectName(f"RomBuilderAdvToggle_{self._feature_id}")
        toggle.setCheckable(True)
        toggle.setChecked(False)
        toggle.setFlat(True)
        toggle.setAutoDefault(False)
        toggle.setDefault(False)
        toggle.setCursor(Qt.CursorShape.PointingHandCursor)
        toggle.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        toggle.setToolTip(
            "Optional advanced settings \u2013 defaults work for most setups. Click to edit."
        )
        set_ui_id(toggle, f"dialog.rom_builder.options.{self._feature_id}.advanced_toggle")
        toggle.toggled.connect(self._on_advanced_toggled)
        self._advanced_toggle = toggle
        hdr.addWidget(toggle)

        summary = _ClickableElidedLabel("", self)
        summary.setProperty("role", "muted")
        summary.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        summary.setToolTip(toggle.toolTip())
        summary.clicked.connect(toggle.toggle)
        self._advanced_summary = summary
        hdr.addWidget(summary, 1)

        reset_btn = QPushButton("Reset", self)
        reset_btn.setObjectName(f"RomBuilderAdvReset_{self._feature_id}")
        reset_btn.setFlat(True)
        reset_btn.setAutoDefault(False)
        reset_btn.setDefault(False)
        reset_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        reset_btn.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        reset_btn.setToolTip("Reset advanced options to their defaults.")
        reset_btn.setVisible(False)
        set_ui_id(reset_btn, f"dialog.rom_builder.options.{self._feature_id}.advanced_reset")
        reset_btn.clicked.connect(self.reset_advanced_options)
        self._advanced_reset_btn = reset_btn
        hdr.addWidget(reset_btn)

        badge = PillBadge("Default", variant="neutral", theme=self._theme, parent=self)
        set_ui_id(badge, f"dialog.rom_builder.options.{self._feature_id}.advanced_badge")
        self._advanced_badge = badge
        hdr.addWidget(badge)
        return hdr

    def _build_advanced_section(self, root: QVBoxLayout, *, has_primary: bool) -> None:
        if has_primary:
            div = QFrame(self)
            div.setFrameShape(QFrame.Shape.HLine)
            div.setFixedHeight(1)
            self._advanced_divider = div
            root.addWidget(div)

        root.addLayout(self._build_advanced_header())

        body = QWidget(self)
        body_lay = QVBoxLayout(body)
        body_lay.setContentsMargins(0, 4, 0, 2)
        body_lay.setSpacing(10)
        for opt in self._advanced_specs:
            body_lay.addWidget(self._register_option_block(opt))
        body.setVisible(False)
        self._advanced_body = body
        root.addWidget(body)

    def _on_advanced_toggled(self, expanded: bool) -> None:  # noqa: FBT001
        if self._advanced_body is not None:
            self._advanced_body.setVisible(expanded)
        self._refresh_advanced_header()

    def is_advanced_expanded(self) -> bool:
        return bool(self._advanced_toggle is not None and self._advanced_toggle.isChecked())

    def set_advanced_expanded(self, *, expanded: bool) -> None:
        if self._advanced_toggle is not None:
            self._advanced_toggle.setChecked(bool(expanded))

    def _is_option_at_default(self, opt: RomBuilderFeatureOptionSpec) -> bool:
        w = self._widgets.get(opt.option_id)
        at_default = True
        if opt.kind == "bool" and isinstance(w, QCheckBox):
            at_default = bool(w.isChecked()) == bool(opt.default)
        elif opt.kind == "int" and isinstance(w, _AutoIntRangeEditor):
            at_default = w.is_auto()
        elif opt.kind == "int" and isinstance(w, QSpinBox):
            at_default = opt.default is None or int(w.value()) == int(opt.default)
        elif opt.kind == "float" and isinstance(w, QDoubleSpinBox):
            at_default = opt.default is None or math.isclose(
                float(w.value()), float(opt.default), rel_tol=1e-9, abs_tol=1e-9
            )
        elif opt.kind == "choice" and isinstance(w, QComboBox):
            if opt.default is not None:
                vals = self._choice_values.get(opt.option_id, [])
                idx = w.currentIndex()
                at_default = 0 <= idx < len(vals) and _choice_key(vals[idx]) == _choice_key(
                    opt.default
                )
        elif isinstance(w, QLineEdit):
            expected = str(opt.default) if opt.default is not None else ""
            at_default = w.text() == expected
        return at_default

    @staticmethod
    def _format_int_summary_value(opt: RomBuilderFeatureOptionSpec, w: QWidget) -> str:
        digits = (
            hex_min_digits(int(opt.max_value) if opt.max_value is not None else None)
            if opt.display_format == "hex"
            else 0
        )
        if isinstance(w, _AutoIntRangeEditor):
            if w.is_auto():
                eff = w.effective_value()
                if eff is None:
                    return "Auto"
                return format_effective_int_value(
                    eff, unit=opt.unit, display_format=opt.display_format, hex_digits=digits
                )
            return format_effective_int_value(
                w.committed_value(),
                unit=opt.unit,
                display_format=opt.display_format,
                hex_digits=digits,
            )
        if isinstance(w, QSpinBox):
            if opt.display_format == "hex":
                txt = format_hex_int(int(w.value()), min_digits=digits)
                return f"{txt} {opt.unit}" if opt.unit else txt
            return f"{int(w.value()):,} {opt.unit}" if opt.unit else str(int(w.value()))
        return ""

    def _format_option_summary_value(self, opt: RomBuilderFeatureOptionSpec) -> str:
        w = self._widgets.get(opt.option_id)
        summary = ""
        if opt.kind == "bool" and isinstance(w, QCheckBox):
            summary = "On" if w.isChecked() else "Off"
        elif opt.kind == "int" and w is not None:
            summary = self._format_int_summary_value(opt, w)
        elif opt.kind == "float" and isinstance(w, QDoubleSpinBox):
            summary = w.text().strip()
        elif opt.kind == "choice" and isinstance(w, QComboBox):
            summary = w.currentText().strip()
        elif isinstance(w, QLineEdit):
            summary = w.text().strip() or "(empty)"
        return summary

    def _refresh_advanced_header(self) -> None:
        if (
            not self._advanced_specs
            or self._advanced_toggle is None
            or self._advanced_summary is None
            or self._advanced_badge is None
        ):
            return
        expanded = self._advanced_toggle.isChecked()
        self._advanced_toggle.setText("\u25be Advanced" if expanded else "\u25b8 Advanced")
        modified_count = sum(
            1 for opt in self._advanced_specs if not self._is_option_at_default(opt)
        )
        if expanded:
            self._advanced_summary.setText("\u00b7 Optional")
        elif len(self._advanced_specs) == 1:
            opt = self._advanced_specs[0]
            val_txt = self._format_option_summary_value(opt)
            self._advanced_summary.setText(f"\u00b7 {opt.label}: {val_txt}")
        else:
            self._advanced_summary.setText(f"\u00b7 {len(self._advanced_specs)} optional settings")

        if modified_count == 0:
            default_lbl = "Default" if len(self._advanced_specs) == 1 else "Defaults"
            self._advanced_badge.setText(default_lbl)
            self._advanced_badge.set_variant("neutral")
        else:
            self._advanced_badge.setText(
                "Custom" if len(self._advanced_specs) == 1 else f"{modified_count} custom"
            )
            self._advanced_badge.set_variant("accent")

        if self._advanced_reset_btn is not None:
            self._advanced_reset_btn.setVisible(expanded and modified_count > 0)

    def reset_advanced_options(self) -> bool:
        """Restore all ``advanced=True`` options to their declared defaults."""
        if not self._advanced_specs:
            return False
        before = self.values()
        with QSignalBlocker(self):
            for opt in self._advanced_specs:
                if opt.supports_auto:
                    self.set_value(opt.option_id, None)
                elif opt.default is not None:
                    self.set_value(opt.option_id, opt.default)
                elif opt.kind == "bool":
                    default_bool: OptionScalar = False
                    self.set_value(opt.option_id, default_bool)
                elif opt.kind == "string":
                    self.set_value(opt.option_id, "")
        self._refresh_advanced_header()
        changed = self.values() != before
        if changed:
            self.options_changed.emit()
        return changed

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

        if isinstance(widget, _AutoIntRangeEditor):
            lay.addWidget(widget)
            if opt.description:
                desc = QLabel(opt.description, block)
                desc.setProperty("role", "muted")
                desc.setWordWrap(True)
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
        if self._advanced_divider is not None:
            self._advanced_divider.setStyleSheet(f"background-color: {theme.thin}; border: none;")
        if self._advanced_toggle is not None:
            self._advanced_toggle.setStyleSheet(
                f"QPushButton#RomBuilderAdvToggle_{self._feature_id} {{"
                f" background: transparent; border: none; padding: 1px 2px;"
                f" color: {theme.muted}; font-weight: 600; text-align: left; }}"
                f"QPushButton#RomBuilderAdvToggle_{self._feature_id}:hover {{"
                f" color: {theme.text}; }}"
            )
        if self._advanced_reset_btn is not None:
            self._advanced_reset_btn.setStyleSheet(
                f"QPushButton#RomBuilderAdvReset_{self._feature_id} {{"
                f" background: transparent; border: none; padding: 1px 4px;"
                f" color: {theme.cyan}; font-weight: 600; }}"
                f"QPushButton#RomBuilderAdvReset_{self._feature_id}:hover {{"
                f" color: {theme.text}; }}"
            )
        if self._advanced_badge is not None:
            self._advanced_badge.set_theme(theme)
        for editor in self._auto_editors.values():
            editor.apply_theme(theme)

    def apply_plan(self, plan: RomBuilderPlan | None) -> None:
        """Update live effective-value readouts on Auto-capable options from ``plan``."""
        if not self._auto_editors:
            return
        ram_pool_total: int | None = None
        if (
            plan is not None
            and len(self._auto_byte_option_ids) == 1
            and self._feature_id in plan.effective_features
            and plan.ram_budget is not None
        ):
            pool_spans = [
                span
                for span in plan.ram_budget.allocations
                if span.feature_id == self._feature_id and is_dynamic_ram_pool_span(span, "ram")
            ]
            if pool_spans:
                ram_pool_total = sum(span.size for span in pool_spans)

        for opt_id, editor in self._auto_editors.items():
            resolved: int | None = None
            if plan is not None:
                raw_val = plan.effective_option_value(self._feature_id, opt_id)
                if isinstance(raw_val, int) and not isinstance(raw_val, bool):
                    resolved = raw_val
                elif opt_id in self._auto_byte_option_ids and ram_pool_total is not None:
                    resolved = ram_pool_total
            editor.set_effective_value(resolved)
        self._refresh_advanced_header()

    def _on_editor_pending_changed(self, _pending: bool) -> None:  # noqa: FBT001
        now = self.has_pending_changes()
        if now != self._was_pending:
            self._was_pending = now
            self.pending_changed.emit(now)

    def has_pending_changes(self) -> bool:
        return any(editor.has_pending_change() for editor in self._auto_editors.values())

    def flush_pending_changes(self) -> None:
        for editor in self._auto_editors.values():
            editor.flush_pending()

    def sync_emitted_states(self) -> None:
        for editor in self._auto_editors.values():
            editor.sync_emitted_state()

    def cancel_pending_changes(self, *, reset_emitted: bool = False) -> None:
        for editor in self._auto_editors.values():
            editor.cancel_pending(reset_emitted=reset_emitted)

    def _create_numeric_editor(self, opt: RomBuilderFeatureOptionSpec) -> QWidget:
        if opt.kind == "int":
            if opt.supports_auto:
                editor = _AutoIntRangeEditor(self._feature_id, opt, theme=self._theme, parent=self)
                editor.value_changed.connect(self.options_changed.emit)
                editor.pending_changed.connect(self._on_editor_pending_changed)
                self._auto_editors[opt.option_id] = editor
                return editor
            is_hex = opt.display_format == "hex"
            sb: QSpinBox = (
                _HexSpinBox(
                    hex_digits=hex_min_digits(
                        int(opt.max_value) if opt.max_value is not None else None
                    ),
                    parent=self,
                )
                if is_hex
                else QSpinBox(self)
            )
            default_lo = 0 if is_hex else _INT32_MIN
            lo = (
                max(default_lo, min(_INT32_MAX, int(opt.min_value)))
                if opt.min_value is not None
                else default_lo
            )
            hi = (
                max(default_lo, min(_INT32_MAX, int(opt.max_value)))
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
            elif opt.kind == "int" and isinstance(w, _AutoIntRangeEditor):
                if not w.is_auto():
                    out[opt_id] = w.committed_value()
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

    @staticmethod
    def _set_numeric_value(
        opt: RomBuilderFeatureOptionSpec,
        w: QWidget,
        value: OptionScalar,
    ) -> bool:
        if isinstance(value, bool):
            return False
        if opt.kind == "int" and isinstance(w, QSpinBox):
            w.setValue(int(value))
            return True
        if opt.kind == "float" and isinstance(w, QDoubleSpinBox):
            w.setDecimals(_float_decimals(value, minimum=w.decimals()))
            w.setValue(float(value))
            return True
        return False

    def set_value(self, option_id: str, value: OptionScalar | None) -> bool:
        opt = self._specs.get(option_id)
        w = self._widgets.get(option_id)
        if opt is None or w is None:
            return False
        if opt.kind == "int" and isinstance(w, _AutoIntRangeEditor):
            ok = w.set_option_value(value)
            if ok:
                self._refresh_advanced_header()
            return ok
        if value is None:
            return False
        updated = False
        if opt.kind == "bool" and isinstance(w, QCheckBox):
            w.setChecked(bool(value))
            updated = True
        elif opt.kind in {"int", "float"}:
            updated = self._set_numeric_value(opt, w, value)
        elif opt.kind == "choice" and isinstance(w, QComboBox):
            updated = self._set_choice_value(option_id, w, value)
        elif isinstance(w, QLineEdit):
            w.setText(str(value))
            updated = True
        if updated:
            self._refresh_advanced_header()
        return updated


__all__ = [
    "SLIDER_DEBOUNCE_MS",
    "FeatureOptionsPanel",
    "OptionScalar",
    "_AutoIntRangeEditor",
    "_HexSpinBox",
    "format_effective_int_value",
    "format_hex_int",
    "format_kib_hint",
    "hex_min_digits",
    "snap_int_to_step",
]
