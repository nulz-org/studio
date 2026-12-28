"""Telemetry-source page for SettingsDialog: CAN Bus Stream, ECU Diagnostic Polling, and Demo."""

from __future__ import annotations

from typing import TYPE_CHECKING

from PySide6.QtCore import QSignalBlocker
from PySide6.QtWidgets import (
    QButtonGroup,
    QComboBox,
    QFormLayout,
    QLabel,
    QRadioButton,
    QVBoxLayout,
    QWidget,
)

from nulz.diagnostics import BUILTIN_OBD2_TARGET, DiagnosticTargetSpec
from nulz.qt_ui.dialogs._settings_dialog_conn import provider_supports_live_can
from nulz.qt_ui.theme import configure_form_layout

if TYPE_CHECKING:
    from collections.abc import Sequence

    from nulz.qt_ui.dialogs.settings_dialog import SettingsDialog

_CAN_STREAM_HINT = (
    "Reads broadcast CAN frames (DBC or custom CAN telemetry firmware). "
    "High rate, supports passive listen-only."
)
_POLLING_HINT = (
    "Actively queries parameters from an ECU over OBD-II or a vehicle plugin protocol. "
    "Works on stock vehicles without CAN broadcast definitions."
)
_DEMO_HINT = "Offline simulated telemetry for testing layouts and widgets without a vehicle."


def _make_page_header(title: str, parent: QWidget) -> QLabel:
    lbl = QLabel(title, parent)
    lbl.setStyleSheet("font-size: 14px; font-weight: 600; padding-bottom: 2px;")
    return lbl


def _make_indented_hint(text: str, parent: QWidget) -> QLabel:
    lbl = QLabel(text, parent)
    lbl.setProperty("role", "muted")
    lbl.setWordWrap(True)
    lbl.setContentsMargins(22, 0, 0, 2)
    return lbl


def _target_is_compatible_with_adapter(
    dlg: SettingsDialog,
    target: DiagnosticTargetSpec,
    provider_id: str,
    interface: str,
) -> bool:
    validate_fn = dlg._validate_protocol_target  # noqa: SLF001
    if callable(validate_fn):
        ok, _err, _hint = validate_fn(target, provider_id, interface)
        return bool(ok)
    try:
        prov = dlg._transport_registry.get(provider_id)  # noqa: SLF001
    except KeyError:
        return False
    caps = prov.capabilities
    hint = (target.transport_hint or "can").strip().lower()
    if hint == "kline":
        return bool(caps.kline_bytes)
    if hint in ("", "can", "iso15765"):
        return bool(caps.can_frames or caps.isotp_native)
    return bool(caps.can_frames or caps.isotp_native or caps.kline_bytes)


def selected_protocol_target(dlg: SettingsDialog) -> DiagnosticTargetSpec | None:
    combo = getattr(dlg, "protocol_target_combo", None)
    if not isinstance(combo, QComboBox):
        return None
    data = combo.currentData()
    return data if isinstance(data, DiagnosticTargetSpec) else None


def selected_connect_mode(dlg: SettingsDialog) -> tuple[str, str]:
    proto_radio = getattr(dlg, "source_protocol_radio", None)
    if isinstance(proto_radio, QRadioButton) and proto_radio.isChecked():
        tgt = selected_protocol_target(dlg)
        return "protocol", (tgt.target_id if tgt is not None else "")
    return "can", ""


def _set_checked_radio_quiet(dlg: SettingsDialog, target: QRadioButton) -> None:
    if target.isChecked():
        return
    blockers = [
        QSignalBlocker(r)
        for r in (dlg.source_can_radio, dlg.source_protocol_radio, dlg.source_demo_radio)
    ]
    try:
        target.setChecked(True)
    finally:
        del blockers


def _on_telemetry_radio_toggled(dlg: SettingsDialog, mode: str, checked: bool) -> None:  # noqa: FBT001
    if not checked:
        return
    dlg._preferred_telemetry_mode = mode  # noqa: SLF001
    sync_telemetry_source_ui(dlg)


def _on_protocol_target_changed(dlg: SettingsDialog) -> None:
    tgt = selected_protocol_target(dlg)
    if tgt is not None:
        dlg._preferred_connect_target_id = tgt.target_id  # noqa: SLF001
    sync_telemetry_source_ui(dlg)


def sync_protocol_targets_ui(
    dlg: SettingsDialog,
    *,
    preferred_target_id: str = "",
) -> list[DiagnosticTargetSpec]:
    """Populate ``protocol_target_combo`` with targets compatible with the selected adapter."""
    combo = getattr(dlg, "protocol_target_combo", None)
    if not isinstance(combo, QComboBox):
        return []
    pid = dlg._selected_provider_id()  # noqa: SLF001
    iface = dlg._selected_interface_id()  # noqa: SLF001
    prev_tgt = selected_protocol_target(dlg)
    pref_tid = str(getattr(dlg, "_preferred_connect_target_id", "") or "").strip().lower()
    wanted = (
        preferred_target_id.strip().lower()
        or pref_tid
        or (prev_tgt.target_id.strip().lower() if prev_tgt is not None else "")
        or dlg._initial_connect_target_id.strip().lower()  # noqa: SLF001
    )
    all_targets: tuple[DiagnosticTargetSpec, ...] = (
        dlg._live_polling_targets or (BUILTIN_OBD2_TARGET,)  # noqa: SLF001
    )
    compat = [t for t in all_targets if _target_is_compatible_with_adapter(dlg, t, pid, iface)]
    with QSignalBlocker(combo):
        combo.clear()
        matched_idx = -1
        for idx, tgt in enumerate(compat):
            combo.addItem(tgt.name, tgt)
            if tgt.target_id.strip().lower() == wanted:
                matched_idx = idx
        if compat:
            combo.setCurrentIndex(max(0, matched_idx))
        else:
            combo.addItem("No compatible ECU targets for this adapter", None)
    return compat


def _apply_preferred_telemetry_radio(
    dlg: SettingsDialog,
    *,
    live_can: bool,
    has_compat: bool,
) -> None:
    pref = str(getattr(dlg, "_preferred_telemetry_mode", "") or "")
    if not pref:
        pref = (
            "demo"
            if dlg.source_demo_radio.isChecked()
            else ("protocol" if dlg.source_protocol_radio.isChecked() else "can")
        )
    if pref == "demo":
        _set_checked_radio_quiet(dlg, dlg.source_demo_radio)
    elif pref == "can":
        if live_can:
            _set_checked_radio_quiet(dlg, dlg.source_can_radio)
        elif has_compat:
            _set_checked_radio_quiet(dlg, dlg.source_protocol_radio)
    elif pref == "protocol":
        if has_compat:
            _set_checked_radio_quiet(dlg, dlg.source_protocol_radio)
        elif live_can:
            _set_checked_radio_quiet(dlg, dlg.source_can_radio)


def sync_telemetry_source_ui(dlg: SettingsDialog) -> None:
    """Sync Telemetry page radios, compatible ECU targets, descriptions, and enablement."""
    if not hasattr(dlg, "source_can_radio"):
        return
    live_can, _hw = provider_supports_live_can(dlg)
    compat = sync_protocol_targets_ui(dlg)
    dlg.source_can_radio.setEnabled(live_can)
    dlg.source_protocol_radio.setEnabled(bool(compat))
    _apply_preferred_telemetry_radio(dlg, live_can=live_can, has_compat=bool(compat))

    is_proto = dlg.source_protocol_radio.isChecked()
    is_demo = dlg.source_demo_radio.isChecked()
    dlg._protocol_target_box.setEnabled(is_proto and bool(compat))  # noqa: SLF001
    dlg.protocol_target_combo.setEnabled(is_proto and bool(compat))
    dlg._demo_source_box.setEnabled(is_demo)  # noqa: SLF001
    dlg.demo_source_combo.setEnabled(is_demo)

    tgt = selected_protocol_target(dlg)
    desc = str(tgt.description or "").strip() if tgt is not None else ""
    if not compat:
        dlg.protocol_target_hint_label.setText(
            "Selected adapter does not support any registered diagnostic polling targets."
        )
    else:
        dlg.protocol_target_hint_label.setText(desc or "Active diagnostic polling over this bus.")

    if not live_can:
        dlg._can_stream_hint_label.setText(  # noqa: SLF001
            f"{_CAN_STREAM_HINT} (Unavailable on selected adapter.)"
        )
    else:
        dlg._can_stream_hint_label.setText(_CAN_STREAM_HINT)  # noqa: SLF001


def _build_polling_subform(dlg: SettingsDialog, parent: QWidget) -> QWidget:
    box = QWidget(parent)
    box.setContentsMargins(22, 2, 0, 6)
    form = configure_form_layout(QFormLayout(box), spacing=6)
    form.setContentsMargins(0, 0, 0, 0)
    dlg.protocol_target_combo = QComboBox(box)
    dlg.protocol_target_combo.currentIndexChanged.connect(
        lambda _i=0: _on_protocol_target_changed(dlg)
    )
    form.addRow("ECU / Protocol:", dlg.protocol_target_combo)
    dlg.protocol_target_hint_label = QLabel("", box)
    dlg.protocol_target_hint_label.setProperty("role", "muted")
    dlg.protocol_target_hint_label.setWordWrap(True)
    form.addRow("", dlg.protocol_target_hint_label)
    return box


def _build_demo_subform(
    dlg: SettingsDialog,
    parent: QWidget,
    *,
    demo_source: str,
    demo_source_options: Sequence[tuple[str, str]],
) -> QWidget:
    box = QWidget(parent)
    box.setContentsMargins(22, 2, 0, 4)
    form = configure_form_layout(QFormLayout(box), spacing=6)
    form.setContentsMargins(0, 0, 0, 0)
    dlg.demo_source_combo = QComboBox(box)
    dlg.demo_source_combo.setToolTip(
        "Session-only synthetic demo source (never persisted to settings.json)."
    )
    choices = tuple(demo_source_options) or (
        ("auto", "Auto (Universal Semantic Demo)"),
        ("universal", "Universal Semantic Demo"),
    )
    sel_demo = str(demo_source or "auto").strip().lower() or "auto"
    matched_idx = -1
    for idx, (sid, lbl) in enumerate(choices):
        dlg.demo_source_combo.addItem(lbl, sid)
        if sid == sel_demo:
            matched_idx = idx
    if matched_idx < 0:
        matched_idx = dlg.demo_source_combo.count()
        dlg.demo_source_combo.addItem(f"{sel_demo} (unavailable)", sel_demo)
    dlg.demo_source_combo.setCurrentIndex(matched_idx)
    form.addRow("Demo source:", dlg.demo_source_combo)
    return box


def build_telemetry_page(
    dlg: SettingsDialog,
    *,
    connect_mode: str,
    demo: bool,
    demo_source: str,
    demo_source_options: Sequence[tuple[str, str]],
) -> QWidget:
    """Build the dedicated Settings -> Telemetry source selection page."""
    page = QWidget(dlg.pages_stack)
    outer = QVBoxLayout(page)
    outer.setContentsMargins(6, 4, 6, 4)
    outer.setSpacing(10)
    outer.addWidget(_make_page_header("Telemetry Source", page))
    intro = QLabel(
        "Choose where live dashboard data comes from when you press Connect. "
        "Adapter hardware settings stay in Connection.",
        page,
    )
    intro.setProperty("role", "muted")
    intro.setWordWrap(True)
    outer.addWidget(intro)

    group = QButtonGroup(page)
    dlg._telemetry_source_group = group  # noqa: SLF001

    dlg.source_can_radio = QRadioButton("CAN Bus Stream", page)
    dlg._can_stream_hint_label = _make_indented_hint(_CAN_STREAM_HINT, page)  # noqa: SLF001
    group.addButton(dlg.source_can_radio)
    outer.addWidget(dlg.source_can_radio)
    outer.addWidget(dlg._can_stream_hint_label)  # noqa: SLF001

    dlg.source_protocol_radio = QRadioButton("ECU Diagnostic Polling", page)
    polling_hint = _make_indented_hint(_POLLING_HINT, page)
    group.addButton(dlg.source_protocol_radio)
    outer.addWidget(dlg.source_protocol_radio)
    outer.addWidget(polling_hint)
    dlg._protocol_target_box = _build_polling_subform(dlg, page)  # noqa: SLF001
    outer.addWidget(dlg._protocol_target_box)  # noqa: SLF001

    dlg.source_demo_radio = QRadioButton("Demo (Synthetic)", page)
    dlg.demo_check = dlg.source_demo_radio
    demo_hint = _make_indented_hint(_DEMO_HINT, page)
    group.addButton(dlg.source_demo_radio)
    outer.addWidget(dlg.source_demo_radio)
    outer.addWidget(demo_hint)
    dlg._demo_source_box = _build_demo_subform(  # noqa: SLF001
        dlg,
        page,
        demo_source=demo_source,
        demo_source_options=demo_source_options,
    )
    outer.addWidget(dlg._demo_source_box)  # noqa: SLF001

    norm_mode = str(connect_mode or "can").strip().lower()
    dlg._preferred_connect_target_id = str(dlg._initial_connect_target_id or "")  # noqa: SLF001
    if demo:
        dlg._preferred_telemetry_mode = "demo"  # noqa: SLF001
        dlg.source_demo_radio.setChecked(True)
    elif norm_mode == "protocol":
        dlg._preferred_telemetry_mode = "protocol"  # noqa: SLF001
        dlg.source_protocol_radio.setChecked(True)
    else:
        dlg._preferred_telemetry_mode = "can"  # noqa: SLF001
        dlg.source_can_radio.setChecked(True)

    dlg.source_can_radio.toggled.connect(
        lambda checked=False: _on_telemetry_radio_toggled(dlg, "can", checked)
    )
    dlg.source_protocol_radio.toggled.connect(
        lambda checked=False: _on_telemetry_radio_toggled(dlg, "protocol", checked)
    )
    dlg.source_demo_radio.toggled.connect(
        lambda checked=False: _on_telemetry_radio_toggled(dlg, "demo", checked)
    )

    outer.addStretch(1)
    return page
