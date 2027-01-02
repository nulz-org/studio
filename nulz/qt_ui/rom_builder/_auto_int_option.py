"""Auto checkbox with live effective-value readout and stepped slider/spinbox editor."""

from __future__ import annotations

from typing import TYPE_CHECKING

from PySide6.QtCore import QSignalBlocker, Qt, QTimer, Signal
from PySide6.QtGui import QValidator
from PySide6.QtWidgets import (
    QCheckBox,
    QHBoxLayout,
    QLabel,
    QSizePolicy,
    QSlider,
    QSpinBox,
    QVBoxLayout,
    QWidget,
)

from nulz.qt_ui.rom_builder._wizard_chrome import PillBadge, rgba_tint
from nulz.qt_ui.theme import DARK_THEME, ThemeTokens, scaled_px
from nulz.qt_ui.ui_ids import set_ui_id

if TYPE_CHECKING:
    from nulz_studio_sdk.rom_builder import RomBuilderFeatureOptionSpec

OptionScalar = bool | int | float | str

_INT32_MIN = -(2**31)
_INT32_MAX = 2**31 - 1
SLIDER_DEBOUNCE_MS = 100
_HEX_CHARS = frozenset("0123456789abcdefABCDEF")


def hex_min_digits(max_value: int | None) -> int:
    """Return minimum uppercase hex digit width derived from ``max_value``."""
    if max_value is None or max_value < 0:
        return 0
    return min(8, max(1, len(f"{int(max_value):X}")))


def format_hex_int(value: int, *, min_digits: int = 0) -> str:
    """Format a non-negative integer as uppercase hexadecimal with ``0x`` prefix."""
    val = max(0, int(value))
    if min_digits > 0:
        return f"0x{val:0{min_digits}X}"
    return f"0x{val:X}"


def _strip_spinbox_affixes(sb: QSpinBox, text: str) -> str:
    s = text.strip()
    suffix = sb.suffix()
    if suffix and s.endswith(suffix):
        s = s[: -len(suffix)].strip()
    elif suffix.strip() and s.endswith(suffix.strip()):
        s = s[: -len(suffix.strip())].strip()
    prefix = sb.prefix()
    if prefix and s.startswith(prefix):
        s = s[len(prefix) :].strip()
    return s


def _hex_value_from_text(sb: QSpinBox, text: str) -> int:
    raw = _strip_spinbox_affixes(sb, text)
    if raw.lower().startswith("0x"):
        raw = raw[2:]
    if not raw:
        return sb.value()
    try:
        parsed = int(raw, 16)
    except ValueError:
        return sb.value()
    return max(sb.minimum(), min(sb.maximum(), parsed))


def _hex_validate_input(
    sb: QSpinBox, input_text: str, pos: int, *, min_digits: int
) -> tuple[QValidator.State, str, int]:
    raw = _strip_spinbox_affixes(sb, input_text)
    digits = raw[2:] if raw.lower().startswith("0x") else raw
    state = QValidator.State.Intermediate
    if raw not in {"", "0", "0x", "0X"} and digits:
        max_len = max(min_digits, len(f"{max(0, sb.maximum()):X}"))
        if any(ch not in _HEX_CHARS for ch in digits) or len(digits) > max_len:
            state = QValidator.State.Invalid
        else:
            parsed = int(digits, 16)
            if parsed > sb.maximum():
                state = QValidator.State.Invalid
            elif parsed >= sb.minimum():
                state = QValidator.State.Acceptable
    return (state, input_text, pos)


def snap_int_to_step(
    value: int,
    *,
    minimum: int,
    maximum: int,
    step: int,
    origin: int | None = None,
) -> int:
    """Clamp ``value`` to ``[minimum, maximum]`` and snap to the nearest ``step`` grid point."""
    lo = int(minimum)
    hi = max(lo, int(maximum))
    clamped = max(lo, min(hi, int(value)))
    st = max(1, int(step))
    if st <= 1:
        return clamped
    base = lo if origin is None else int(origin)
    min_grid = lo + ((base - lo) % st)
    max_grid = hi - ((hi - base) % st)
    if min_grid > max_grid:
        return clamped
    snapped = base + ((clamped - base + st // 2) // st) * st
    return max(min_grid, min(max_grid, snapped))


def format_kib_hint(byte_count: int) -> str:
    """Return a compact KiB hint string for a byte count (e.g. ``'0.5 KiB'``, ``'3.6 KiB'``)."""
    n = max(0, int(byte_count))
    if n % 1024 == 0:
        return f"{n // 1024} KiB"
    kib = n / 1024.0
    if n < 1024:
        txt = f"{kib:.2f}".rstrip("0").rstrip(".")
        return f"{txt} KiB"
    return f"{kib:.1f} KiB"


def format_effective_int_value(
    value: int | None,
    *,
    unit: str,
    display_format: str = "decimal",
    hex_digits: int = 0,
) -> str:
    """Format a live effective integer readout (e.g. ``'3,712 B (3.6 KiB)'`` or ``'0x6F0'``)."""
    if value is None:
        return "--"
    u = unit.strip()
    if display_format == "hex":
        txt = format_hex_int(value, min_digits=hex_digits)
        return f"{txt} {u}" if u else txt
    if u.lower() == "b":
        if value >= 1024:
            return f"{value:,} B ({format_kib_hint(value)})"
        return f"{value:,} B"
    if u:
        return f"{value:,} {u}"
    return f"{value:,}"


def _slider_stylesheet(theme: ThemeTokens) -> str:
    groove_h = max(4, (scaled_px(4) // 2) * 2)
    border_w = 2
    handle_inner = max(10, (scaled_px(10) // 2) * 2)
    handle_outer = handle_inner + 2 * border_w
    radius = groove_h // 2
    handle_r = handle_outer // 2
    margin_v = -((handle_outer - groove_h) // 2)
    track_bg = theme.line if theme.is_dark else theme.thin
    sub_bg = theme.cyan
    sub_dis = rgba_tint(theme.muted, 0.45 if theme.is_dark else 0.40)
    handle_bg = theme.text if theme.is_dark else "#ffffff"
    handle_dis_bg = theme.raised if theme.is_dark else theme.panel_head
    return (
        "QSlider::groove:horizontal {"
        f" height: {groove_h}px; background: {track_bg}; border-radius: {radius}px; }}"
        "QSlider::sub-page:horizontal {"
        f" background: {sub_bg}; border-radius: {radius}px; }}"
        "QSlider::sub-page:horizontal:disabled {"
        f" background: {sub_dis}; border-radius: {radius}px; }}"
        "QSlider::handle:horizontal {"
        f" width: {handle_inner}px; height: {handle_inner}px; margin: {margin_v}px 0px;"
        f" background: {handle_bg}; border: {border_w}px solid {sub_bg};"
        f" border-radius: {handle_r}px; }}"
        "QSlider::handle:horizontal:hover {"
        f" background: {sub_bg}; border-color: {sub_bg}; }}"
        "QSlider::handle:horizontal:disabled {"
        f" background: {handle_dis_bg}; border: {border_w}px solid {theme.line};"
        f" border-radius: {handle_r}px; }}"
    )


class _HexSpinBox(QSpinBox):
    """QSpinBox displaying and parsing non-negative uppercase hex integers (e.g. ``0x6F0``)."""

    def __init__(self, *, hex_digits: int = 0, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._hex_digits = max(0, int(hex_digits))
        self.setProperty("role", "mono")
        self.setKeyboardTracking(False)

    def textFromValue(self, val: int) -> str:
        return format_hex_int(val, min_digits=self._hex_digits)

    def valueFromText(self, text: str) -> int:
        return _hex_value_from_text(self, text)

    def validate(self, input_text: str, pos: int) -> tuple[QValidator.State, str, int]:
        return _hex_validate_input(self, input_text, pos, min_digits=self._hex_digits)


class _StepSpinBox(QSpinBox):
    """QSpinBox whose arrow stepping aligns onto the ``origin + k * step`` grid."""

    def __init__(
        self,
        *,
        step: int,
        origin: int = 0,
        hex_digits: int | None = None,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._grid_step = max(1, int(step))
        self._grid_origin = int(origin)
        self._hex_digits = None if hex_digits is None else max(0, int(hex_digits))
        if self._hex_digits is not None:
            self.setProperty("role", "mono")

    def textFromValue(self, val: int) -> str:
        if self._hex_digits is not None:
            return format_hex_int(val, min_digits=self._hex_digits)
        return super().textFromValue(val)

    def valueFromText(self, text: str) -> int:
        if self._hex_digits is not None:
            return _hex_value_from_text(self, text)
        return super().valueFromText(text)

    def validate(self, input_text: str, pos: int) -> tuple[QValidator.State, str, int]:
        if self._hex_digits is not None:
            return _hex_validate_input(self, input_text, pos, min_digits=self._hex_digits)
        return super().validate(input_text, pos)

    def stepBy(self, steps: int) -> None:
        if self._grid_step <= 1 or steps == 0:
            super().stepBy(steps)
            return
        self.interpretText()
        lo = self.minimum()
        hi = self.maximum()
        base = self._grid_origin
        st = self._grid_step
        min_grid = lo + ((base - lo) % st)
        max_grid = hi - ((hi - base) % st)
        if min_grid > max_grid:
            super().stepBy(steps)
            return
        cur = self.value()
        rem = (cur - base) % st
        if rem == 0:
            target = cur + steps * st
        elif steps > 0:
            target = cur + (st - rem) + (steps - 1) * st
        else:
            target = cur - rem + (steps + 1) * st
        self.setValue(max(min_grid, min(max_grid, target)))


class _AutoIntRangeEditor(QWidget):
    """Auto checkbox with live effective-value readout plus synchronized slider and spinbox."""

    value_changed = Signal()
    pending_changed = Signal(bool)

    def __init__(
        self,
        feature_id: str,
        opt: RomBuilderFeatureOptionSpec,
        *,
        theme: ThemeTokens = DARK_THEME,
        debounce_ms: int = SLIDER_DEBOUNCE_MS,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._opt = opt
        self._theme = theme
        self._is_hex = opt.display_format == "hex"
        self._hex_digits = (
            hex_min_digits(int(opt.max_value) if opt.max_value is not None else None)
            if self._is_hex
            else 0
        )
        self._is_byte_unit = (not self._is_hex) and opt.unit.strip().lower() == "b"
        default_lo = 0 if self._is_hex else _INT32_MIN
        self._lo = (
            max(default_lo, min(_INT32_MAX, int(opt.min_value)))
            if opt.min_value is not None
            else default_lo
        )
        self._hi = (
            max(default_lo, min(_INT32_MAX, int(opt.max_value)))
            if opt.max_value is not None
            else _INT32_MAX
        )
        self._hi = max(self._hi, self._lo)
        self._step = max(1, int(opt.step)) if opt.step is not None else 1
        self._grid_origin = self._lo if opt.min_value is not None else 0
        tick_span = (
            (self._hi - self._lo) // self._step
            if opt.min_value is not None and opt.max_value is not None
            else -1
        )
        self._has_slider = 0 <= tick_span <= _INT32_MAX
        self._max_tick = tick_span if self._has_slider else 0
        self._effective_value: int | None = None
        self._pending_emit = False

        self._debounce_timer = QTimer(self)
        self._debounce_timer.setSingleShot(True)
        self._debounce_timer.setInterval(max(1, int(debounce_ms)))
        self._debounce_timer.timeout.connect(self._flush_debounced_change)

        initial_auto = opt.default is None
        initial_val = (
            self._snap(int(opt.default))
            if isinstance(opt.default, int) and not isinstance(opt.default, bool)
            else self._snap(self._lo if opt.min_value is not None else 0)
        )
        self._committed_value = initial_val

        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(5)
        self._build_auto_row(root, feature_id, opt, initial_auto=initial_auto)
        self._build_manual_row(root, feature_id, opt, initial_val=initial_val)

        self._sync_manual_enabled()
        self._refresh_kib_hint(initial_val)
        self._refresh_effective_badge()
        self._last_emitted: tuple[bool, int | None] | None = self._current_state()
        self.apply_theme(theme)

    def _build_auto_row(
        self,
        root: QVBoxLayout,
        feature_id: str,
        opt: RomBuilderFeatureOptionSpec,
        *,
        initial_auto: bool,
    ) -> None:
        header_row = QHBoxLayout()
        header_row.setContentsMargins(0, 0, 0, 0)
        header_row.setSpacing(8)

        header_label = QLabel(f"{opt.label}:", self)
        header_label.setProperty("role", "muted")
        header_label.setAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
        if opt.description:
            header_label.setToolTip(opt.description)
        header_row.addWidget(header_label)
        header_row.addStretch(1)

        self.effective_badge = PillBadge("--", variant="neutral", theme=self._theme, parent=self)
        self.effective_badge.setToolTip(
            "Live resolved effective value from the current build plan."
        )
        set_ui_id(
            self.effective_badge,
            f"dialog.rom_builder.option.{feature_id}.{opt.option_id}.effective",
        )
        header_row.addWidget(self.effective_badge)
        root.addLayout(header_row)

        self.auto_checkbox = QCheckBox(opt.auto_label or "Auto", self)
        self.auto_checkbox.setChecked(initial_auto)
        set_ui_id(
            self.auto_checkbox,
            f"dialog.rom_builder.option.{feature_id}.{opt.option_id}.auto",
        )
        self.auto_checkbox.toggled.connect(self._on_auto_toggled)
        root.addWidget(self.auto_checkbox)

    def _build_manual_row(
        self,
        root: QVBoxLayout,
        feature_id: str,
        opt: RomBuilderFeatureOptionSpec,
        *,
        initial_val: int,
    ) -> None:
        manual_row = QHBoxLayout()
        manual_row.setContentsMargins(0, 0, 0, 0)
        manual_row.setSpacing(8)

        self.slider: QSlider | None = None
        if self._has_slider:
            slider = QSlider(Qt.Orientation.Horizontal, self)
            slider.setRange(0, self._max_tick)
            slider.setSingleStep(1)
            kib_ticks = 1024 // self._step if 1024 % self._step == 0 else 0
            if self._is_byte_unit and kib_ticks > 0 and self._max_tick >= kib_ticks:
                page_step = kib_ticks
            else:
                page_step = max(1, min(16, self._max_tick // 4 or 1))
            slider.setPageStep(page_step)
            slider.setValue((initial_val - self._lo) // self._step)
            slider.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
            set_ui_id(slider, f"dialog.rom_builder.option.{feature_id}.{opt.option_id}.slider")
            slider.valueChanged.connect(self._on_slider_value_changed)
            slider.sliderReleased.connect(self._on_slider_released)
            self.slider = slider
            manual_row.addWidget(slider, 1)

        self.spinbox = _StepSpinBox(
            step=self._step,
            origin=self._grid_origin,
            hex_digits=self._hex_digits if self._is_hex else None,
            parent=self,
        )
        self.spinbox.setRange(self._lo, self._hi)
        self.spinbox.setSingleStep(self._step)
        self.spinbox.setKeyboardTracking(False)
        if opt.unit:
            self.spinbox.setSuffix(f" {opt.unit}")
        self.spinbox.setValue(initial_val)
        if self.slider is not None:
            self.spinbox.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        set_ui_id(self.spinbox, f"dialog.rom_builder.option.{feature_id}.{opt.option_id}.spinbox")
        self.spinbox.valueChanged.connect(self._on_spinbox_value_changed)
        self.spinbox.editingFinished.connect(self._on_spinbox_editing_finished)
        manual_row.addWidget(self.spinbox, 0 if self.slider is not None else 1)

        self.kib_hint_label: QLabel | None = None
        if self._is_byte_unit:
            hint = QLabel("", self)
            hint.setProperty("role", "muted")
            hint.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
            set_ui_id(hint, f"dialog.rom_builder.option.{feature_id}.{opt.option_id}.kib_hint")
            self.kib_hint_label = hint
            manual_row.addWidget(hint)
        root.addLayout(manual_row)

    def _snap(self, value: int) -> int:
        return snap_int_to_step(
            value,
            minimum=self._lo,
            maximum=self._hi,
            step=self._step,
            origin=self._grid_origin,
        )

    def is_auto(self) -> bool:
        return bool(self.auto_checkbox.isChecked())

    def committed_value(self) -> int:
        return self._committed_value

    def effective_value(self) -> int | None:
        return self._effective_value

    def _current_state(self) -> tuple[bool, int | None]:
        return (True, None) if self.is_auto() else (False, self._committed_value)

    def _set_pending(self, *, pending: bool) -> None:
        if pending != self._pending_emit:
            self._pending_emit = pending
            self.pending_changed.emit(pending)

    def _emit_if_changed(self) -> None:
        state = self._current_state()
        if state != self._last_emitted:
            self._last_emitted = state
            self.value_changed.emit()

    def _sync_manual_enabled(self) -> None:
        manual_on = not self.is_auto()
        self.spinbox.setEnabled(manual_on)
        if self.slider is not None:
            self.slider.setEnabled(manual_on and self._max_tick > 0)
        if self.kib_hint_label is not None:
            self.kib_hint_label.setEnabled(manual_on)

    def _refresh_kib_hint(self, byte_count: int) -> None:
        if self.kib_hint_label is not None:
            self.kib_hint_label.setText(format_kib_hint(byte_count))

    def _refresh_effective_badge(self) -> None:
        txt = format_effective_int_value(
            self._effective_value,
            unit=self._opt.unit,
            display_format=self._opt.display_format,
            hex_digits=self._hex_digits,
        )
        self.effective_badge.setText(txt)
        variant = "accent" if (self.is_auto() and self._effective_value is not None) else "neutral"
        self.effective_badge.set_variant(variant)

    def _on_auto_toggled(self, _checked: bool) -> None:  # noqa: FBT001
        self.cancel_pending()
        self._sync_manual_enabled()
        self._refresh_effective_badge()
        self._emit_if_changed()

    def _on_slider_value_changed(self, tick: int) -> None:
        val = self._lo + int(tick) * self._step
        self._committed_value = val
        with QSignalBlocker(self.spinbox):
            self.spinbox.setValue(val)
        self._refresh_kib_hint(val)
        if not self.is_auto():
            if self._current_state() == self._last_emitted:
                self.cancel_pending()
            else:
                self._set_pending(pending=True)
                self._debounce_timer.start()

    def _on_slider_released(self) -> None:
        if self._pending_emit:
            self._flush_debounced_change()

    def _flush_debounced_change(self) -> None:
        self._debounce_timer.stop()
        self._set_pending(pending=False)
        if not self.is_auto():
            self._emit_if_changed()

    def _on_spinbox_value_changed(self, raw_val: int) -> None:
        snapped = self._snap(raw_val)
        if self.slider is not None:
            with QSignalBlocker(self.slider):
                self.slider.setValue((snapped - self._lo) // self._step)
        self._refresh_kib_hint(raw_val)
        if self.is_auto():
            return
        self.cancel_pending()
        if raw_val == snapped:
            self._committed_value = snapped
            self._emit_if_changed()

    def _on_spinbox_editing_finished(self) -> None:
        if self.is_auto():
            return
        with QSignalBlocker(self.spinbox):
            self.spinbox.interpretText()
        raw_val = int(self.spinbox.value())
        snapped = self._snap(raw_val)
        if snapped != raw_val:
            with QSignalBlocker(self.spinbox):
                self.spinbox.setValue(snapped)
        if self.slider is not None:
            with QSignalBlocker(self.slider):
                self.slider.setValue((snapped - self._lo) // self._step)
        self._refresh_kib_hint(snapped)
        self._committed_value = snapped
        self.cancel_pending()
        self._emit_if_changed()

    def set_effective_value(self, value: int | None) -> None:
        self._effective_value = (
            int(value) if isinstance(value, int) and not isinstance(value, bool) else None
        )
        self._refresh_effective_badge()
        if self.is_auto() and self._effective_value is not None:
            mirrored = self._snap(self._effective_value)
            self._committed_value = mirrored
            with QSignalBlocker(self.spinbox):
                self.spinbox.setValue(mirrored)
            if self.slider is not None:
                with QSignalBlocker(self.slider):
                    self.slider.setValue((mirrored - self._lo) // self._step)
            self._refresh_kib_hint(mirrored)

    def set_option_value(self, value: OptionScalar | None) -> bool:
        self.cancel_pending()
        if value is None:
            with QSignalBlocker(self.auto_checkbox):
                self.auto_checkbox.setChecked(True)
            self._sync_manual_enabled()
            self._refresh_effective_badge()
            self._emit_if_changed()
            return True
        if isinstance(value, bool) or not isinstance(value, int):
            return False
        snapped = self._snap(value)
        self._committed_value = snapped
        with QSignalBlocker(self.auto_checkbox):
            self.auto_checkbox.setChecked(False)
        with QSignalBlocker(self.spinbox):
            self.spinbox.setValue(snapped)
        if self.slider is not None:
            with QSignalBlocker(self.slider):
                self.slider.setValue((snapped - self._lo) // self._step)
        self._refresh_kib_hint(snapped)
        self._sync_manual_enabled()
        self._refresh_effective_badge()
        self._emit_if_changed()
        return True

    def has_pending_change(self) -> bool:
        return self._pending_emit or self._debounce_timer.isActive()

    def flush_pending(self) -> None:
        if self.has_pending_change():
            self._flush_debounced_change()
        if not self.is_auto():
            self._on_spinbox_editing_finished()

    def sync_emitted_state(self) -> None:
        """Align ``_last_emitted`` with the currently dispatched request state."""
        self.cancel_pending()
        self._last_emitted = self._current_state()

    def cancel_pending(self, *, reset_emitted: bool = False) -> None:
        self._debounce_timer.stop()
        self._set_pending(pending=False)
        if reset_emitted:
            self._last_emitted = None

    def apply_theme(self, theme: ThemeTokens) -> None:
        self._theme = theme
        self.effective_badge.set_theme(theme)
        if self.slider is not None:
            self.slider.setStyleSheet(_slider_stylesheet(theme))
            handle_outer = max(10, (scaled_px(10) // 2) * 2) + 4
            self.slider.setMinimumHeight(handle_outer + scaled_px(6))
        if self.kib_hint_label is not None:
            fm = self.kib_hint_label.fontMetrics()
            samples = (
                format_kib_hint(self._hi),
                f"{self._hi / 1024.0:.1f} KiB",
                "0.25 KiB",
            )
            min_w = max(fm.horizontalAdvance(sample) for sample in samples) + scaled_px(4)
            self.kib_hint_label.setMinimumWidth(min_w)


__all__ = [
    "SLIDER_DEBOUNCE_MS",
    "OptionScalar",
    "_AutoIntRangeEditor",
    "_HexSpinBox",
    "format_effective_int_value",
    "format_hex_int",
    "format_kib_hint",
    "hex_min_digits",
    "snap_int_to_step",
]
