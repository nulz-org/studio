"""UI construction and formatting helpers for DynamicWatchDialog."""

from __future__ import annotations

from typing import TYPE_CHECKING

from PySide6.QtCore import Qt
from PySide6.QtGui import QColor, QFont
from PySide6.QtWidgets import (
    QComboBox,
    QDialogButtonBox,
    QFrame,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QPushButton,
    QTableWidget,
    QVBoxLayout,
)

from nulz.qt_ui.ui_ids import set_ui_ids

if TYPE_CHECKING:
    from nulz.qt_ui.dialogs.dynamic_watch_dialog import DynamicWatchDialog
    from nulz.telemetry.dynamic import (
        DynamicSignalDef,
        DynamicWatchCapabilities,
        DynamicWatchPlan,
        ReadSafety,
    )


def format_watch_binding(sig: DynamicSignalDef) -> str:
    """Format a signal's addressing descriptor for table display."""
    b = sig.binding
    kind = b.kind.upper()
    if b.kind == "ram":
        base = f"RAM 0x{b.address:08X}"
    elif b.kind in {"did", "lid", "pid"}:
        base = f"{kind} 0x{b.address:04X}" if b.address > 0xFF else f"{kind} 0x{b.address:02X}"
    else:
        base = f"{kind} {b.address}"
    if b.bit_offset is not None and b.bit_length is not None:
        return f"{base} [{b.bit_offset}:{b.bit_length}b]"
    return base


def safety_badge_display(
    safety: ReadSafety,
    *,
    is_dark: bool,
) -> tuple[str, QColor | None, bool]:
    """Return ``(label, text_color, bold)`` for a signal's ``read_safety`` tier."""
    if safety == "restricted":
        return ("Restricted", QColor("#e05a5a" if is_dark else "#b91c1c"), True)
    if safety == "candidate":
        return ("Candidate", QColor("#e8a838" if is_dark else "#a16207"), False)
    return ("Safe", QColor("#5bc489" if is_dark else "#15803d"), False)


def format_budget_summary(
    plan: DynamicWatchPlan | None,
    caps: DynamicWatchCapabilities | None,
    *,
    selected_count: int,
    error_text: str = "",
) -> str:
    """Format a compact live byte/group/rate budget readout."""
    if error_text:
        return f"Budget error: {error_text}"
    if caps is None:
        return "No watch provider selected."
    cap_bytes = caps.max_groups * caps.max_bytes_per_group
    if plan is None or selected_count == 0:
        return f"0 signals selected · 0 / {cap_bytes} B · 0 / {caps.max_groups} groups"
    rate_part = f" · ~{plan.estimated_rate_hz:.1f} Hz" if plan.estimated_rate_hz is not None else ""
    return (
        f"{selected_count} signal(s) · {plan.bytes_used} / {plan.bytes_capacity} B · "
        f"{len(plan.groups)} / {caps.max_groups} group(s){rate_part}"
    )


def _build_header_and_banner(dlg: DynamicWatchDialog, root: QVBoxLayout) -> None:
    top_row = QHBoxLayout()
    top_row.setSpacing(8)
    top_row.addWidget(QLabel("Provider:", dlg))
    dlg.provider_combo = QComboBox(dlg)
    dlg.provider_combo.setMinimumWidth(240)
    top_row.addWidget(dlg.provider_combo, 2)

    top_row.addWidget(QLabel("ECU Layout:", dlg))
    dlg.profile_combo = QComboBox(dlg)
    dlg.profile_combo.setMinimumWidth(160)
    top_row.addWidget(dlg.profile_combo, 1)
    root.addLayout(top_row)

    dlg.banner_frame = QFrame(dlg)
    dlg.banner_frame.setFrameShape(QFrame.Shape.StyledPanel)
    banner_lay = QHBoxLayout(dlg.banner_frame)
    banner_lay.setContentsMargins(10, 6, 10, 6)
    banner_lay.setSpacing(8)
    dlg.banner_label = QLabel("", dlg.banner_frame)
    dlg.banner_label.setWordWrap(True)
    banner_lay.addWidget(dlg.banner_label, 1)
    dlg.cta_btn = QPushButton("", dlg.banner_frame)
    dlg.cta_btn.hide()
    banner_lay.addWidget(dlg.cta_btn)
    dlg.banner_frame.hide()
    root.addWidget(dlg.banner_frame)


def _build_filter_row(dlg: DynamicWatchDialog, root: QVBoxLayout) -> None:
    ctrl_row = QHBoxLayout()
    ctrl_row.setSpacing(8)
    dlg.search_edit = QLineEdit(dlg)
    dlg.search_edit.setPlaceholderText("Filter signals by name, key, group, or address...")
    dlg.search_edit.setClearButtonEnabled(True)
    ctrl_row.addWidget(dlg.search_edit, 2)

    ctrl_row.addWidget(QLabel("Preset:", dlg))
    dlg.preset_combo = QComboBox(dlg)
    dlg.preset_combo.setMinimumWidth(150)
    ctrl_row.addWidget(dlg.preset_combo, 1)
    dlg.apply_preset_btn = QPushButton("Apply Preset", dlg)
    ctrl_row.addWidget(dlg.apply_preset_btn)

    dlg.divider_label = QLabel("Divider:", dlg)
    ctrl_row.addWidget(dlg.divider_label)
    dlg.divider_combo = QComboBox(dlg)
    dlg.divider_combo.setMinimumWidth(72)
    ctrl_row.addWidget(dlg.divider_combo)

    dlg.clear_selection_btn = QPushButton("Uncheck All", dlg)
    ctrl_row.addWidget(dlg.clear_selection_btn)
    root.addLayout(ctrl_row)


def _build_table_and_footer(dlg: DynamicWatchDialog, root: QVBoxLayout) -> None:
    dlg.table = QTableWidget(0, 5, dlg)
    dlg.table.setHorizontalHeaderLabels(["Signal", "Unit", "Binding", "Width", "Safety"])
    dlg.table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
    dlg.table.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
    dlg.table.verticalHeader().setVisible(False)
    hdr = dlg.table.horizontalHeader()
    hdr.setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
    hdr.setSectionResizeMode(1, QHeaderView.ResizeMode.ResizeToContents)
    hdr.setSectionResizeMode(2, QHeaderView.ResizeMode.ResizeToContents)
    hdr.setSectionResizeMode(3, QHeaderView.ResizeMode.ResizeToContents)
    hdr.setSectionResizeMode(4, QHeaderView.ResizeMode.ResizeToContents)
    root.addWidget(dlg.table, 1)

    dlg.budget_label = QLabel("", dlg)
    bold_font = QFont(dlg.budget_label.font())
    bold_font.setWeight(QFont.Weight.DemiBold)
    dlg.budget_label.setFont(bold_font)
    root.addWidget(dlg.budget_label)

    dlg.status_label = QLabel("", dlg)
    dlg.status_label.setWordWrap(True)
    dlg.status_label.setProperty("role", "muted")
    root.addWidget(dlg.status_label)

    btns = QDialogButtonBox(dlg)
    dlg.apply_btn = btns.addButton("Apply Watch", QDialogButtonBox.ButtonRole.AcceptRole)
    dlg.apply_btn.setProperty("accent", "true")
    dlg.clear_watch_btn = btns.addButton("Clear Watch", QDialogButtonBox.ButtonRole.ResetRole)
    dlg.close_btn = btns.addButton(QDialogButtonBox.StandardButton.Close)
    root.addWidget(btns)


def build_dynamic_watch_ui(dlg: DynamicWatchDialog) -> None:
    """Build widgets and layouts for ``DynamicWatchDialog``."""
    root = QVBoxLayout(dlg)
    root.setSpacing(8)
    _build_header_and_banner(dlg, root)
    _build_filter_row(dlg, root)
    _build_table_and_footer(dlg, root)

    set_ui_ids(
        (
            (dlg, "dialog.dynamic_watch"),
            (dlg.provider_combo, "dialog.dynamic_watch.provider"),
            (dlg.profile_combo, "dialog.dynamic_watch.profile"),
            (dlg.banner_frame, "dialog.dynamic_watch.banner"),
            (dlg.cta_btn, "dialog.dynamic_watch.cta_btn"),
            (dlg.search_edit, "dialog.dynamic_watch.search"),
            (dlg.preset_combo, "dialog.dynamic_watch.preset"),
            (dlg.apply_preset_btn, "dialog.dynamic_watch.apply_preset"),
            (dlg.divider_combo, "dialog.dynamic_watch.divider"),
            (dlg.table, "dialog.dynamic_watch.table"),
            (dlg.budget_label, "dialog.dynamic_watch.budget"),
            (dlg.status_label, "dialog.dynamic_watch.status"),
            (dlg.apply_btn, "dialog.dynamic_watch.apply"),
            (dlg.clear_watch_btn, "dialog.dynamic_watch.clear"),
        )
    )


def apply_safety_cell_style(
    item: object,
    safety: ReadSafety,
    *,
    is_dark: bool,
) -> None:
    """Set label, color, and weight on a ``QTableWidgetItem`` for ``read_safety``."""
    from PySide6.QtWidgets import QTableWidgetItem  # noqa: PLC0415

    if not isinstance(item, QTableWidgetItem):
        return
    label, color, bold = safety_badge_display(safety, is_dark=is_dark)
    item.setText(label)
    item.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
    if color is not None:
        item.setForeground(color)
    if bold:
        font = QFont(item.font())
        font.setBold(True)
        item.setFont(font)


__all__ = [
    "apply_safety_cell_style",
    "build_dynamic_watch_ui",
    "format_budget_summary",
    "format_watch_binding",
    "safety_badge_display",
]
