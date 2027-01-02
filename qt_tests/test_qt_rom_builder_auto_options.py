"""Headless Qt tests for Auto + Slider & SpinBox integer feature options (studio#201)."""

from __future__ import annotations

import hashlib
import os
import time
from typing import TYPE_CHECKING, Any

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from nulz_studio_sdk.rom_builder import (
    MemoryAllocationSpan,
    MemoryWindowSpec,
    ResourceBudgetSummary,
    RomBuilderCapabilities,
    RomBuilderDiagnostic,
    RomBuilderFeatureOptionSpec,
    RomBuilderFeatureSpec,
    RomBuilderInspection,
    RomBuilderPlan,
    RomBuilderRegistry,
    RomBuilderRequest,
    RomBuilderResult,
)
from nulz_studio_sdk.rom_overlays import RomImageResolution
from PySide6.QtCore import QCoreApplication
from PySide6.QtGui import QValidator
from PySide6.QtWidgets import QSpinBox

from nulz.qt_ui.rom_builder import RomBuilderDialog
from nulz.qt_ui.rom_builder._dialog_helpers import (
    extract_budget_overflow_details,
    format_plan_diagnostics,
)
from nulz.qt_ui.rom_builder._feature_options import (
    SLIDER_DEBOUNCE_MS,
    FeatureOptionsPanel,
    _AutoIntRangeEditor,
    _HexSpinBox,
    format_effective_int_value,
    format_hex_int,
    format_kib_hint,
    hex_min_digits,
    snap_int_to_step,
)
from nulz.qt_ui.rom_builder.budget_widget import ResourceBudgetPanel
from nulz.qt_ui.theme import DARK_THEME, DAY_THEME, apply_theme
from qt_tests._qt_workbench_helpers import ensure_qt_app

if TYPE_CHECKING:
    from pathlib import Path

_AUTO_ROM_SIZE = 512


def _make_auto_rom(tag: bytes = b"AUTO") -> bytes:
    buf = bytearray([0xFF] * _AUTO_ROM_SIZE)
    buf[0:6] = b"AUT001"
    buf[0x10 : 0x10 + len(tag)] = tag
    return bytes(buf)


def _pump_ms(ms: int) -> None:
    deadline = time.monotonic() + (ms / 1000.0)
    while time.monotonic() < deadline:
        QCoreApplication.processEvents()
        time.sleep(0.005)
    QCoreApplication.processEvents()


def _lt_pool_option_spec(
    *,
    default: int | None = None,
    min_value: int | None = 256,
    max_value: int | None = 4480,
    step: int | None = 64,
    unit: str = "B",
    auto_label: str = "Auto (Maximum Fit)",
) -> RomBuilderFeatureOptionSpec:
    return RomBuilderFeatureOptionSpec(
        option_id="lt_pool_size",
        label="RAM Pool Size",
        kind="int",
        default=default,
        description="Dynamic live-tuning RAM overlay pool size (64 B increments).",
        unit=unit,
        min_value=min_value,
        max_value=max_value,
        step=step,
        auto_label=auto_label,
    )


class _AutoPoolRomBuilderProvider:
    """Deterministic builder whose Auto RAM pool size tracks remaining free RAM dynamically."""

    provider_id = "synth.auto_pool_builder"
    display_name = "Synthetic Auto Pool Builder"
    priority = 10

    def __init__(
        self,
        *,
        ram_total: int = 4608,
        lt_fixed_ram: int = 128,
        telemetry_ram: int = 768,
        emit_effective_options: bool = True,
    ) -> None:
        self._ram_total = ram_total
        self._lt_fixed_ram = lt_fixed_ram
        self._telemetry_ram = telemetry_ram
        self._emit_effective_options = emit_effective_options
        self.plan_requests: list[RomBuilderRequest] = []
        self.build_requests: list[RomBuilderRequest] = []

    def capabilities(self) -> RomBuilderCapabilities:
        return RomBuilderCapabilities(
            supports_plan=True,
            supports_build=True,
            supports_feature_options=True,
            supported_match_kinds=("known_stock",),
        )

    def _windows(self) -> tuple[tuple[MemoryWindowSpec, ...], tuple[MemoryWindowSpec, ...]]:
        flash_wins = (
            MemoryWindowSpec(
                window_id="flash_main",
                start=0x080000,
                end=0x0A0000,
                label="Primary Flash",
                space="flash",
                audited=True,
            ),
        )
        ram_wins = (
            MemoryWindowSpec(
                window_id="ram_main",
                start=0xFFFF8000,
                end=0xFFFF8000 + self._ram_total,
                label="Primary RAM",
                space="ram",
                audited=True,
            ),
        )
        return flash_wins, ram_wins

    def inspect(
        self,
        image: bytes,
        /,
        *,
        resolution: RomImageResolution | None = None,
        base_definition: Any = None,
    ) -> RomBuilderInspection | None:
        del resolution, base_definition
        if len(image) != _AUTO_ROM_SIZE:
            return None
        f_wins, r_wins = self._windows()
        max_pool = ((self._ram_total - self._lt_fixed_ram) // 64) * 64
        features = (
            RomBuilderFeatureSpec(
                feature_id="can_telemetry",
                label="CAN Telemetry",
                category="Telemetry",
                description="High-rate CAN telemetry stream.",
                estimated_flash_bytes=2048,
                estimated_ram_bytes=self._telemetry_ram,
                options=(
                    RomBuilderFeatureOptionSpec(
                        option_id="base_can_id",
                        label="Base CAN ID",
                        kind="int",
                        default=0x6F0,
                        min_value=0x001,
                        max_value=0x6F0,
                        step=1,
                        display_format="hex",
                        advanced=True,
                        description=(
                            "11-bit base CAN ID (default 0x6F0; change only if avoiding "
                            "CAN ID conflicts)."
                        ),
                    ),
                ),
            ),
            RomBuilderFeatureSpec(
                feature_id="live_tuning",
                label="Live Tuning",
                category="Tuning",
                description="Dynamic RAM overlay for real-time calibration edits.",
                estimated_flash_bytes=4096,
                estimated_ram_bytes=self._lt_fixed_ram,
                options=(_lt_pool_option_spec(max_value=max_pool),),
            ),
        )
        return RomBuilderInspection(
            provider_id=self.provider_id,
            supported=True,
            resolution=RomImageResolution(
                match_kind="known_stock",
                code_layout_id="synth_auto_layout",
                checksum_layout_id="cs_synth",
                base_xmlid="AUT001",
            ),
            source_sha256=hashlib.sha256(image).hexdigest(),
            image_size=len(image),
            rom_id="AUT001",
            code_layout_id="synth_auto_layout",
            checksum_layout_id="cs_synth",
            features=features,
            flash_windows=f_wins,
            ram_windows=r_wins,
        )

    def plan(
        self,
        image: bytes,
        request: RomBuilderRequest,
        /,
        *,
        resolution: RomImageResolution | None = None,
        base_definition: Any = None,
    ) -> RomBuilderPlan:
        self.plan_requests.append(request)
        insp = self.inspect(image, resolution=resolution, base_definition=base_definition)
        assert insp is not None
        f_wins, r_wins = insp.flash_windows, insp.ram_windows
        eff = request.selected_features
        f_allocs: list[MemoryAllocationSpan] = []
        r_allocs: list[MemoryAllocationSpan] = []
        f_cur = f_wins[0].start
        r_cur = r_wins[0].start

        if "can_telemetry" in eff:
            f_allocs.append(
                MemoryAllocationSpan(
                    window_id="flash_main",
                    start=f_cur,
                    end=f_cur + 2048,
                    feature_id="can_telemetry",
                    label="CAN Telemetry",
                )
            )
            f_cur += 2048
            r_allocs.append(
                MemoryAllocationSpan(
                    window_id="ram_main",
                    start=r_cur,
                    end=r_cur + self._telemetry_ram,
                    feature_id="can_telemetry",
                    label="Telemetry RAM",
                    kind="data",
                )
            )
            r_cur += self._telemetry_ram

        diags: list[RomBuilderDiagnostic] = []
        eff_opts: dict[str, dict[str, Any]] = {}
        ram_fits = True
        ram_overflow = 0

        if "live_tuning" in eff:
            f_allocs.append(
                MemoryAllocationSpan(
                    window_id="flash_main",
                    start=f_cur,
                    end=f_cur + 4096,
                    feature_id="live_tuning",
                    label="Live Tuning",
                )
            )
            r_allocs.append(
                MemoryAllocationSpan(
                    window_id="ram_main",
                    start=r_cur,
                    end=r_cur + self._lt_fixed_ram,
                    feature_id="live_tuning",
                    label="LT State",
                    kind="data",
                )
            )
            r_cur += self._lt_fixed_ram

            remaining_ram = r_wins[0].end - r_cur
            lt_opts = request.feature_options.get("live_tuning") or {}
            requested_pool = lt_opts.get("lt_pool_size")
            if requested_pool is None or requested_pool == 0:
                resolved_pool = (remaining_ram // 64) * 64
            else:
                resolved_pool = int(requested_pool)

            if resolved_pool > remaining_ram:
                ram_fits = False
                ram_overflow = resolved_pool - remaining_ram
                diags.append(
                    RomBuilderDiagnostic(
                        code="budget_exceeded",
                        message=(
                            f"RAM pool ({resolved_pool:,} B) exceeds remaining RAM "
                            f"({remaining_ram:,} B)."
                        ),
                        severity="error",
                        feature_id="live_tuning",
                    )
                )
            elif resolved_pool > 0:
                r_allocs.append(
                    MemoryAllocationSpan(
                        window_id="ram_main",
                        start=r_cur,
                        end=r_cur + resolved_pool,
                        feature_id="live_tuning",
                        label="Live RAM Pool",
                        kind="pool",
                    )
                )
                if self._emit_effective_options:
                    eff_opts["live_tuning"] = {"lt_pool_size": resolved_pool}

        flash_budget = ResourceBudgetSummary(
            space="flash",
            windows=f_wins,
            allocations=tuple(f_allocs),
            fits=True,
        )
        ram_budget = ResourceBudgetSummary(
            space="ram",
            windows=r_wins,
            allocations=tuple(r_allocs),
            used_bytes=sum(a.size for a in r_allocs) + ram_overflow,
            fits=ram_fits,
            overflow_bytes=ram_overflow,
        )
        return RomBuilderPlan(
            provider_id=self.provider_id,
            valid=ram_fits and not diags,
            action_kind="build" if eff else "noop",
            effective_features=eff,
            added_features=eff,
            flash_budget=flash_budget,
            ram_budget=ram_budget,
            diagnostics=tuple(diags),
            effective_feature_options=eff_opts,
        )

    def build(
        self,
        image: bytes,
        request: RomBuilderRequest,
        /,
        *,
        resolution: RomImageResolution | None = None,
        base_definition: Any = None,
        on_progress: Any = None,
        is_cancelled: Any = None,
    ) -> RomBuilderResult:
        del resolution, base_definition, on_progress, is_cancelled
        self.build_requests.append(request)
        return RomBuilderResult(
            provider_id=self.provider_id,
            rom_bytes=bytes(image),
            effective_features=request.selected_features,
        )


def test_step_snapping_and_formatting_helpers() -> None:
    # Nearest-step snapping on 64 B grid [256..4096].
    assert snap_int_to_step(256, minimum=256, maximum=4096, step=64) == 256
    assert snap_int_to_step(287, minimum=256, maximum=4096, step=64) == 256
    assert snap_int_to_step(288, minimum=256, maximum=4096, step=64) == 320
    assert snap_int_to_step(990, minimum=256, maximum=4096, step=64) == 960
    assert snap_int_to_step(1000, minimum=256, maximum=4096, step=64) == 1024
    assert snap_int_to_step(100, minimum=256, maximum=4096, step=64) == 256
    assert snap_int_to_step(9999, minimum=256, maximum=4096, step=64) == 4096
    # Unaligned maximum caps to highest grid multiple <= maximum.
    assert snap_int_to_step(290, minimum=256, maximum=300, step=64) == 256
    # Zero span, step=1, and explicit origin=0 for unbounded ranges.
    assert snap_int_to_step(500, minimum=256, maximum=256, step=64) == 256
    assert snap_int_to_step(123, minimum=100, maximum=200, step=1) == 123
    assert snap_int_to_step(500, minimum=-(2**31), maximum=2**31 - 1, step=10, origin=0) == 500
    assert snap_int_to_step(-504, minimum=-(2**31), maximum=2**31 - 1, step=10, origin=0) == -500
    assert snap_int_to_step(-506, minimum=-(2**31), maximum=2**31 - 1, step=10, origin=0) == -510

    # KiB hint formatting.
    assert format_kib_hint(256) == "0.25 KiB"
    assert format_kib_hint(512) == "0.5 KiB"
    assert format_kib_hint(1024) == "1 KiB"
    assert format_kib_hint(3712) == "3.6 KiB"
    assert format_kib_hint(24192) == "23.6 KiB"

    # Effective value readout formatting.
    assert format_effective_int_value(None, unit="B") == "--"
    assert format_effective_int_value(512, unit="B") == "512 B"
    assert format_effective_int_value(3712, unit="B") == "3,712 B (3.6 KiB)"
    assert format_effective_int_value(24192, unit="B") == "24,192 B (23.6 KiB)"
    assert format_effective_int_value(4096, unit="B") == "4,096 B (4 KiB)"
    assert format_effective_int_value(1250, unit="ms") == "1,250 ms"
    assert format_effective_int_value(42, unit="") == "42"


def test_feature_options_panel_auto_toggle_sync_snapping_and_debounce() -> None:
    ensure_qt_app()
    panel = FeatureOptionsPanel(
        "live_tuning",
        (
            _lt_pool_option_spec(max_value=24192),
            RomBuilderFeatureOptionSpec(
                option_id="base_can_id",
                label="Base CAN ID",
                kind="int",
                default=0x6F0,
                min_value=0x001,
                max_value=0x6F0,
                step=1,
            ),
        ),
    )
    events: list[dict[str, Any]] = []
    panel.options_changed.connect(lambda: events.append(panel.values()))

    # Plain int option without auto_label stays a regular QSpinBox (API 1.6 compatibility).
    assert isinstance(panel._widgets["base_can_id"], QSpinBox)

    # Auto int option renders _AutoIntRangeEditor with Auto checked by default.
    editor = panel._widgets["lt_pool_size"]
    assert isinstance(editor, _AutoIntRangeEditor)
    assert editor.slider is not None
    assert editor.kib_hint_label is not None
    assert editor.auto_checkbox.text() == "Auto (Maximum Fit)"
    assert editor.auto_checkbox.isChecked() is True
    assert not editor.slider.isEnabled()
    assert not editor.spinbox.isEnabled()
    assert editor.effective_badge.text() == "--"
    assert panel.values() == {"base_can_id": 0x6F0}

    # Applying plan updates live effective readout and mirrors disabled slider/spinbox without emit.
    plan_24k = RomBuilderPlan(
        provider_id="synth.test",
        valid=True,
        effective_features=("live_tuning",),
        effective_feature_options={"live_tuning": {"lt_pool_size": 24192}},
    )
    panel.apply_plan(plan_24k)
    assert "24,192 B" in editor.effective_badge.text()
    assert "23.6 KiB" in editor.effective_badge.text()
    assert editor.spinbox.value() == 24192
    assert editor.slider.value() == (24192 - 256) // 64
    assert editor.kib_hint_label.text() == "23.6 KiB"
    assert events == []

    # Unchecking Auto unlocks slider/spinbox at current mirrored value and emits immediately.
    editor.auto_checkbox.setChecked(False)
    assert editor.slider.isEnabled()
    assert editor.spinbox.isEnabled()
    assert len(events) == 1
    assert events[-1]["lt_pool_size"] == 24192

    # Rapid slider drags update spinbox/KiB immediately but debounce options_changed.
    events.clear()
    editor.slider.setValue((1024 - 256) // 64)
    editor.slider.setValue((2048 - 256) // 64)
    editor.slider.setValue((3712 - 256) // 64)
    assert editor.spinbox.value() == 3712
    assert editor.kib_hint_label.text() == "3.6 KiB"
    assert panel.has_pending_changes() is True
    assert events == []

    _pump_ms(SLIDER_DEBOUNCE_MS + 80)
    assert panel.has_pending_changes() is False
    assert len(events) == 1
    assert events[0]["lt_pool_size"] == 3712

    # Slider release flushes pending debounced value immediately.
    events.clear()
    editor.slider.setValue((2048 - 256) // 64)
    assert events == []
    editor.slider.sliderReleased.emit()
    assert panel.has_pending_changes() is False
    assert len(events) == 1
    assert events[0]["lt_pool_size"] == 2048

    # Dragging away and back to the same value before debounce expires cancels pending and emits 0.
    events.clear()
    pending_transitions: list[bool] = []
    panel.pending_changed.connect(pending_transitions.append)
    editor.slider.setValue((3072 - 256) // 64)
    editor.slider.setValue((3584 - 256) // 64)
    assert pending_transitions == [True]
    editor.slider.setValue((2048 - 256) // 64)
    assert pending_transitions == [True, False]
    assert panel.has_pending_changes() is False
    _pump_ms(SLIDER_DEBOUNCE_MS + 60)
    assert events == []

    # Unaligned spinbox edit cancels any active slider debounce timer and keeps committed value.
    events.clear()
    editor.slider.setValue((3072 - 256) // 64)
    assert panel.has_pending_changes() is True
    editor.spinbox.setValue(990)
    assert panel.has_pending_changes() is False
    _pump_ms(SLIDER_DEBOUNCE_MS + 60)
    assert events == []
    assert (
        panel.values()["lt_pool_size"] == 3072
    )  # Uncommitted 990 not leaked before editingFinished
    editor.spinbox.editingFinished.emit()
    assert editor.spinbox.value() == 960
    assert editor.slider.value() == (960 - 256) // 64
    assert len(events) == 1
    assert events[0]["lt_pool_size"] == 960

    # Typing an unaligned value in spinbox snaps to nearest 64 B multiple on editingFinished.
    events.clear()
    editor.spinbox.lineEdit().setText("1000")
    editor.spinbox.editingFinished.emit()
    assert editor.spinbox.value() == 1024
    assert editor.slider.value() == (1024 - 256) // 64
    assert editor.kib_hint_label.text() == "1 KiB"
    assert len(events) == 1
    assert events[0]["lt_pool_size"] == 1024

    # Typing 990 snaps down to 960 (30 B vs 34 B) and does not leak 960 before editingFinished.
    events.clear()
    editor.spinbox.setValue(990)
    assert events == []
    assert panel.values()["lt_pool_size"] == 1024
    editor.spinbox.editingFinished.emit()
    assert editor.spinbox.value() == 960
    assert editor.slider.value() == (960 - 256) // 64
    assert len(events) == 1
    assert events[0]["lt_pool_size"] == 960

    # Stepping spinbox from an unaligned value snaps cleanly onto the 64 B grid.
    events.clear()
    editor.spinbox.lineEdit().setText("1000")
    editor.spinbox.stepUp()
    assert editor.spinbox.value() == 1024
    assert editor.slider.value() == (1024 - 256) // 64
    assert len(events) == 1
    assert events[0]["lt_pool_size"] == 1024

    # In manual mode, apply_plan updates readout without overwriting manual slider/spinbox.
    plan_manual = RomBuilderPlan(
        provider_id="synth.test",
        valid=True,
        effective_features=("live_tuning",),
        effective_feature_options={"live_tuning": {"lt_pool_size": 3712}},
    )
    panel.apply_plan(plan_manual)
    assert "3,712 B" in editor.effective_badge.text()
    assert editor.spinbox.value() == 1024

    # Checking Auto cancels any pending slider debounce and omits option key from values().
    events.clear()
    editor.slider.setValue((4096 - 256) // 64)
    assert panel.has_pending_changes() is True
    editor.auto_checkbox.setChecked(True)
    assert panel.has_pending_changes() is False
    assert len(events) == 1
    assert "lt_pool_size" not in events[0]
    _pump_ms(SLIDER_DEBOUNCE_MS + 60)
    assert len(events) == 1  # Cancelled timer did not fire after switching to Auto.

    # Programmatic set_value switches cleanly between manual int and Auto (None).
    events.clear()
    assert panel.set_value("lt_pool_size", 2048) is True
    assert editor.is_auto() is False
    assert editor.spinbox.value() == 2048
    assert panel.values()["lt_pool_size"] == 2048
    assert len(events) == 1

    assert panel.set_value("lt_pool_size", None) is True
    assert editor.is_auto() is True
    assert "lt_pool_size" not in panel.values()
    assert len(events) == 2

    # Bool rejected for int options.
    assert panel.set_value("lt_pool_size", True) is False
    assert panel.set_value("base_can_id", True) is False


def test_feature_options_panel_edge_cases_and_ram_budget_fallback() -> None:
    ensure_qt_app()
    # Zero-span bounded option, unbounded auto int option, and int32-overflowing tick span.
    panel = FeatureOptionsPanel(
        "live_tuning",
        (
            _lt_pool_option_spec(min_value=256, max_value=256, step=64),
            RomBuilderFeatureOptionSpec(
                option_id="unbounded_auto",
                label="Unbounded Auto",
                kind="int",
                default=None,
                step=10,
                unit="ms",
                auto_label="Auto",
            ),
            RomBuilderFeatureOptionSpec(
                option_id="wide_span",
                label="Wide Span",
                kind="int",
                default=None,
                min_value=-10,
                max_value=2**31 - 1,
                step=1,
                auto_label="Auto",
            ),
        ),
    )
    zero_ed = panel._widgets["lt_pool_size"]
    unb_ed = panel._widgets["unbounded_auto"]
    wide_ed = panel._widgets["wide_span"]
    assert isinstance(zero_ed, _AutoIntRangeEditor)
    assert isinstance(unb_ed, _AutoIntRangeEditor)
    assert isinstance(wide_ed, _AutoIntRangeEditor)
    assert zero_ed.slider is not None
    assert unb_ed.slider is None
    assert unb_ed.kib_hint_label is None
    assert wide_ed.slider is None  # Tick span > INT32_MAX degrades cleanly to spinbox only.
    assert unb_ed.is_auto() is True
    assert panel.values() == {}

    # Unbounded option aligns on origin=0 when switched to manual (no INT32_MIN modulo drift).
    assert panel.set_value("unbounded_auto", 500) is True
    assert panel.values() == {"unbounded_auto": 500}

    # Unchecking Auto on zero-span keeps slider disabled cleanly while spinbox enables.
    zero_ed.auto_checkbox.setChecked(False)
    assert zero_ed.spinbox.isEnabled() is True
    assert zero_ed.slider.isEnabled() is False
    assert panel.values()["lt_pool_size"] == 256

    # Fallback resolution from plan.ram_budget dynamic pool span when effective_feature_options
    # is omitted (API 1.6 provider compatibility).
    zero_ed.auto_checkbox.setChecked(True)
    ram_win = MemoryWindowSpec(
        window_id="ram_main",
        start=0xFFFF8000,
        end=0xFFFF9200,
        label="Primary RAM",
        space="ram",
        audited=True,
    )
    fallback_plan = RomBuilderPlan(
        provider_id="legacy.api16",
        valid=True,
        effective_features=("live_tuning",),
        ram_budget=ResourceBudgetSummary(
            space="ram",
            windows=(ram_win,),
            allocations=(
                MemoryAllocationSpan(
                    window_id="ram_main",
                    start=0xFFFF8000,
                    end=0xFFFF8E80,
                    feature_id="live_tuning",
                    label="Live RAM Pool",
                    kind="pool",
                ),
            ),
            fits=True,
        ),
    )
    panel.apply_plan(fallback_plan)
    assert "3,712 B" in zero_ed.effective_badge.text()

    panel.apply_plan(None)
    assert zero_ed.effective_badge.text() == "--"


def test_rom_builder_dialog_live_effective_pool_updates_and_debounced_plan(tmp_path: Path) -> None:
    app = ensure_qt_app()
    prov = _AutoPoolRomBuilderProvider(ram_total=4608, lt_fixed_ram=128, telemetry_ram=768)
    reg = RomBuilderRegistry((prov,))
    rom_path = tmp_path / "auto_pool.bin"
    rom_path.write_bytes(_make_auto_rom())

    dlg = RomBuilderDialog(reg, initial_source_path=rom_path, readback_dir=tmp_path)
    try:
        assert dlg.wait_for_idle()
        assert dlg.go_next_step()
        assert dlg.current_step == 1

        # Select live_tuning alone: Auto resolves to 4,480 B (4608 - 128).
        dlg.feature_list.set_feature_selected("live_tuning", selected=True)
        assert dlg.wait_for_idle()

        lt_row = dlg.feature_list.row_for_feature("live_tuning")
        assert lt_row is not None and lt_row.options_panel is not None
        editor = lt_row.options_panel._widgets["lt_pool_size"]
        assert isinstance(editor, _AutoIntRangeEditor)
        assert editor.slider is not None
        assert editor.is_auto() is True
        assert "live_tuning" not in dlg.feature_list.feature_options()
        assert "4,480 B" in editor.effective_badge.text()
        assert editor.spinbox.value() == 4480
        assert "4.4 KiB" in dlg.budget_panel.ram_section.pool_badge.text()

        # Toggle can_telemetry ON (consumes 768 B RAM) -> Auto readout drops to 3,712 B!
        dlg.feature_list.set_feature_selected("can_telemetry", selected=True)
        assert dlg.wait_for_idle()
        assert "3,712 B" in editor.effective_badge.text()
        assert "3.6 KiB" in editor.effective_badge.text()
        assert editor.spinbox.value() == 3712
        assert "3,712 B" in dlg.budget_panel.ram_section.pool_badge.text()

        # Toggle can_telemetry OFF -> Auto readout expands back to 4,480 B!
        dlg.feature_list.set_feature_selected("can_telemetry", selected=False)
        assert dlg.wait_for_idle()
        assert "4,480 B" in editor.effective_badge.text()
        assert editor.spinbox.value() == 4480

        # Uncheck Auto -> manual controls unlock at 4,480 B and plan receives explicit 4480.
        editor.auto_checkbox.setChecked(False)
        assert dlg.wait_for_idle()
        assert prov.plan_requests[-1].feature_options["live_tuning"]["lt_pool_size"] == 4480

        # Rapid slider drag disables Build while pending and debounces into one plan() call.
        before_plans = len(prov.plan_requests)
        editor.slider.setValue((1024 - 256) // 64)
        editor.slider.setValue((1536 - 256) // 64)
        editor.slider.setValue((2048 - 256) // 64)
        app.processEvents()
        assert len(prov.plan_requests) == before_plans
        assert dlg.is_busy is True
        assert dlg.build_btn.isEnabled() is False
        assert dlg.wait_for_idle()
        assert len(prov.plan_requests) == before_plans + 1
        assert prov.plan_requests[-1].feature_options["live_tuning"]["lt_pool_size"] == 2048
        assert dlg.build_btn.isEnabled() is True
        assert "2 KiB" in dlg.budget_panel.ram_section.pool_badge.text()

        # Toggling another feature during debounce syncs _last_emitted so returning to 2048 replans.
        editor.slider.setValue((4480 - 256) // 64)
        assert dlg.feature_list.has_pending_option_changes() is True
        dlg.feature_list.set_feature_selected("can_telemetry", selected=True)
        assert dlg.wait_for_idle()
        assert dlg.plan is not None and dlg.plan.valid is False  # 4480 overflows with can_telemetry
        # Single contextual red overflow banner inside RAM Budget card; no duplicate red bottom box.
        ram_ovf = dlg.budget_panel.ram_section.overflow_banner
        assert not ram_ovf.isHidden()
        assert "768 B" in ram_ovf.text()
        assert "4,480 B" in ram_ovf.text()
        assert dlg.diagnostics_label.isHidden() is True
        editor.slider.setValue((2048 - 256) // 64)
        assert dlg.wait_for_idle()
        assert dlg.plan is not None and dlg.plan.valid is True
        assert dlg.build_btn.isEnabled() is True
        assert prov.plan_requests[-1].feature_options["live_tuning"]["lt_pool_size"] == 2048

        # Toggling the feature itself off/on during debounce also resets emitted state cleanly.
        editor.slider.setValue((4480 - 256) // 64)
        dlg.feature_list.set_feature_selected("live_tuning", selected=False)
        assert dlg.wait_for_idle()
        dlg.feature_list.set_feature_selected("live_tuning", selected=True)
        assert dlg.wait_for_idle()
        assert dlg.plan is not None and dlg.plan.valid is False
        editor.slider.setValue((2048 - 256) // 64)
        assert dlg.wait_for_idle()
        assert dlg.plan is not None and dlg.plan.valid is True
        assert dlg.build_btn.isEnabled() is True

        # Uncommitted unaligned QSpinBox value cannot leak into build() without re-planning.
        editor.spinbox.setValue(4400)
        assert dlg.feature_list.feature_options()["live_tuning"]["lt_pool_size"] == 2048
        assert dlg.start_build() is False
        assert len(prov.build_requests) == 0
        assert dlg.wait_for_idle()
        assert editor.spinbox.value() == 4416
        assert dlg.plan is not None and dlg.plan.valid is False
        editor.set_option_value(2048)
        assert dlg.wait_for_idle()
        assert dlg.plan is not None and dlg.plan.valid is True

        # Toggling can_telemetry OFF/ON while Auto is unchecked keeps manual 2,048 B pinned.
        dlg.feature_list.set_feature_selected("can_telemetry", selected=False)
        assert dlg.wait_for_idle()
        dlg.feature_list.set_feature_selected("can_telemetry", selected=True)
        assert dlg.wait_for_idle()
        assert editor.spinbox.value() == 2048
        assert prov.plan_requests[-1].feature_options["live_tuning"]["lt_pool_size"] == 2048

        # Render across Dark/Day themes and 1.0x/1.25x scales without errors.
        for theme_name, tokens in (("dark", DARK_THEME), ("day", DAY_THEME)):
            for scale in (1.0, 1.25):
                apply_theme(app, theme_name, ui_scale=scale)
                dlg.set_theme(tokens)
                dlg.show()
                app.processEvents()
                pix = dlg.grab()
                assert not pix.isNull() and pix.width() > 400 and pix.height() > 300

        # Closing dialog while a slider debounce timer is active cancels it safely.
        editor.slider.setValue((2560 - 256) // 64)
        assert dlg.feature_list.has_pending_option_changes() is True
    finally:
        apply_theme(app, "dark", ui_scale=1.0)
        dlg.cleanup_signals()
        assert dlg.feature_list.has_pending_option_changes() is False
        dlg.close()
        app.processEvents()


def test_hex_spinbox_formatting_validation_and_advanced_disclosure() -> None:
    ensure_qt_app()

    assert hex_min_digits(0x6F0) == 3
    assert hex_min_digits(0xFF) == 2
    assert hex_min_digits(None) == 0
    assert format_hex_int(0x6F0, min_digits=3) == "0x6F0"
    assert format_hex_int(0x001, min_digits=3) == "0x001"
    assert format_hex_int(0x2A) == "0x2A"
    assert format_effective_int_value(0x6F0, unit="", display_format="hex", hex_digits=3) == "0x6F0"

    panel = FeatureOptionsPanel(
        "can_telemetry",
        (
            RomBuilderFeatureOptionSpec(
                option_id="base_can_id",
                label="Base CAN ID",
                kind="int",
                default=0x6F0,
                min_value=0x600,
                max_value=0x6F0,
                step=1,
                display_format="hex",
                advanced=True,
                description="11-bit base CAN ID.",
            ),
        ),
    )
    sb = panel._widgets["base_can_id"]
    assert isinstance(sb, _HexSpinBox)
    assert isinstance(sb, QSpinBox)
    assert sb.value() == 0x6F0
    assert sb.text() == "0x6F0"
    assert panel.values() == {"base_can_id": 0x6F0}

    # Hex validation accepts uppercase/lowercase with or without 0x, intermediate prefixes,
    # and rejects non-hex or above-max input.
    assert sb.validate("0x6A0", 5)[0] == QValidator.State.Acceptable
    assert sb.validate("6a0", 3)[0] == QValidator.State.Acceptable
    assert sb.validate("0x", 2)[0] == QValidator.State.Intermediate
    assert sb.validate("6", 1)[0] == QValidator.State.Intermediate
    assert sb.validate("0x700", 5)[0] == QValidator.State.Invalid
    assert sb.validate("0x6G0", 5)[0] == QValidator.State.Invalid
    assert sb.valueFromText("6a0") == 0x6A0
    assert sb.valueFromText("0x6A0") == 0x6A0

    # Advanced disclosure starts collapsed with live value summary and Default pill.
    assert panel.is_advanced_expanded() is False
    assert panel._advanced_body is not None and panel._advanced_body.isHidden() is True
    assert panel._advanced_summary is not None
    assert "0x6F0" in panel._advanced_summary.text()
    assert panel._advanced_badge is not None and panel._advanced_badge.text() == "Default"
    assert panel._advanced_reset_btn is not None and panel._advanced_reset_btn.isHidden() is True

    # Expanding reveals editor and optional subtitle.
    panel.set_advanced_expanded(expanded=True)
    assert panel.is_advanced_expanded() is True
    assert panel._advanced_body.isHidden() is False
    assert "Optional" in panel._advanced_summary.text()

    # Modifying value switches badge to Custom and shows Reset button.
    changes = 0

    def _on_change() -> None:
        nonlocal changes
        changes += 1

    panel.options_changed.connect(_on_change)
    sb.stepBy(-1)
    assert sb.value() == 0x6EF
    assert sb.text() == "0x6EF"
    assert panel._advanced_badge.text() == "Custom"
    assert panel._advanced_reset_btn.isHidden() is False
    assert changes == 1

    # Collapsing while modified keeps custom value visible in summary.
    panel.set_advanced_expanded(expanded=False)
    assert "0x6EF" in panel._advanced_summary.text()
    assert panel._advanced_badge.text() == "Custom"
    assert panel._advanced_reset_btn.isHidden() is True

    # Reset restores default 0x6F0 cleanly with a single signal.
    panel.set_advanced_expanded(expanded=True)
    assert panel.reset_advanced_options() is True
    assert sb.value() == 0x6F0
    assert sb.text() == "0x6F0"
    assert panel._advanced_badge.text() == "Default"
    assert panel._advanced_reset_btn.isHidden() is True
    assert changes == 2

    # Mixed primary + multiple advanced options renders primary visible and collapses advanced.
    mixed = FeatureOptionsPanel(
        "live_tuning",
        (
            _lt_pool_option_spec(max_value=4096),
            RomBuilderFeatureOptionSpec(
                option_id="base_can_id",
                label="Base CAN ID",
                kind="int",
                default=0x6F0,
                min_value=0x001,
                max_value=0x6F0,
                display_format="hex",
                advanced=True,
            ),
            RomBuilderFeatureOptionSpec(
                option_id="debug_trace",
                label="Debug Trace",
                kind="bool",
                default=False,
                advanced=True,
            ),
        ),
    )
    assert mixed._advanced_divider is not None
    assert mixed._advanced_badge is not None and mixed._advanced_badge.text() == "Defaults"
    assert mixed._advanced_summary is not None
    assert "2 optional" in mixed._advanced_summary.text()
    assert mixed.set_value("debug_trace", True) is True
    assert mixed._advanced_badge.text() == "1 custom"
    mixed.apply_theme(DAY_THEME)
    mixed.apply_theme(DARK_THEME)


def test_budget_overflow_and_fragmentation_banner_deduplication() -> None:
    ensure_qt_app()

    ram_win = MemoryWindowSpec(
        window_id="ram_main",
        start=0xFFFF8000,
        end=0xFFFF9200,
        label="Primary RAM",
        space="ram",
        audited=True,
    )
    flash_win = MemoryWindowSpec(
        window_id="flash_main",
        start=0x080000,
        end=0x082000,
        label="Primary Flash",
        space="flash",
        audited=True,
    )

    # 1. RAM overflow with budget_exceeded diagnostic: detail merges into overflow_banner,
    #    bottom diagnostics_label suppresses the redundant budget_exceeded error.
    ovf_plan = RomBuilderPlan(
        provider_id="synth.builder",
        valid=False,
        effective_features=("live_tuning",),
        ram_budget=ResourceBudgetSummary(
            space="ram",
            windows=(ram_win,),
            allocations=(),
            total_bytes=4608,
            used_bytes=5376,
            fits=False,
            overflow_bytes=768,
        ),
        diagnostics=(
            RomBuilderDiagnostic(
                code="budget_exceeded",
                severity="error",
                feature_id="live_tuning",
                message="RAM pool (4,480 B) exceeds remaining RAM (3,712 B).",
            ),
        ),
    )
    assert format_plan_diagnostics(ovf_plan) == ("", "muted")
    f_det, r_det = extract_budget_overflow_details(ovf_plan)
    assert f_det == ""
    assert "4,480 B" in r_det

    panel = ResourceBudgetPanel()
    panel.set_budgets(
        ovf_plan.flash_budget,
        ovf_plan.ram_budget,
        flash_overflow_detail=f_det,
        ram_overflow_detail=r_det,
    )
    assert not panel.ram_section.overflow_banner.isHidden()
    assert "768 B" in panel.ram_section.overflow_banner.text()
    assert "4,480 B" in panel.ram_section.overflow_banner.text()
    assert panel.ram_section.notes_label.isHidden() is True

    # 2. Overflow with budget.notes already populated embeds notes into overflow_banner once
    #    and does not duplicate notes_label below the bar.
    notes_budget = ResourceBudgetSummary(
        space="ram",
        windows=(ram_win,),
        allocations=(),
        total_bytes=4608,
        used_bytes=5376,
        fits=False,
        overflow_bytes=768,
        notes="Allocation failed in ram: needed 5,376 B.",
    )
    panel.set_budgets(None, notes_budget)
    assert "Allocation failed in ram" in panel.ram_section.overflow_banner.text()
    assert panel.ram_section.notes_label.isHidden() is True

    # 3. Fragmentation blocked suppresses redundant budget_exceeded in bottom diagnostics
    #    while keeping unrelated errors visible.
    frag_plan = RomBuilderPlan(
        provider_id="synth.builder",
        valid=False,
        effective_features=("heavy",),
        flash_budget=ResourceBudgetSummary(
            space="flash",
            windows=(flash_win,),
            allocations=(),
            fits=False,
            fragmentation_blocked=True,
            largest_free_gap_bytes=3072,
            unplaced_unit_label="heavy_blob",
            unplaced_unit_bytes=3584,
        ),
        diagnostics=(
            RomBuilderDiagnostic(
                code="budget_exceeded",
                severity="error",
                message="Needs 3,584 B contiguous Flash; largest free gap is 3,072 B.",
            ),
            RomBuilderDiagnostic(
                code="invalid_feature_selection",
                severity="error",
                message="Feature conflict detected.",
            ),
        ),
    )
    diag_txt, diag_sev = format_plan_diagnostics(frag_plan)
    assert diag_txt == "Feature conflict detected."
    assert diag_sev == "error"

    # 4. Fail-safe: budget_exceeded without a failing budget section stays visible in diagnostics.
    no_budget_plan = RomBuilderPlan(
        provider_id="synth.builder",
        valid=False,
        diagnostics=(
            RomBuilderDiagnostic(
                code="budget_exceeded",
                severity="error",
                message="Not enough space.",
            ),
        ),
    )
    assert format_plan_diagnostics(no_budget_plan) == ("Not enough space.", "error")
