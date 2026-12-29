"""Telemetry-source page for SettingsDialog: CAN Bus Stream, ECU Diagnostic Polling, and Demo."""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING

from PySide6.QtCore import QSignalBlocker
from PySide6.QtWidgets import (
    QButtonGroup,
    QComboBox,
    QFormLayout,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPushButton,
    QRadioButton,
    QVBoxLayout,
    QWidget,
)

from nulz.diagnostics import BUILTIN_OBD2_TARGET, DiagnosticTargetSpec
from nulz.protocols import LoggerXmlDefinition, RomRaiderLoggerXmlProvider
from nulz.qt_ui.dialogs._settings_dialog_conn import provider_supports_live_can
from nulz.qt_ui.services import resolve_dialog_service
from nulz.qt_ui.theme import configure_form_layout
from nulz.settings import normalize_path_str

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence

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
_LOGGER_XML_HINT = (
    "App-wide RomRaider logger.xml definitions saved in settings.json and autoloaded "
    "on startup for diagnostic polling and offline channel browsing."
)


def init_telemetry_options(  # noqa: PLR0913
    dlg: SettingsDialog,
    *,
    connect_mode: str,
    connect_target_id: str,
    live_polling_targets: Sequence[DiagnosticTargetSpec],
    validate_protocol_target: (
        Callable[[DiagnosticTargetSpec, str, str], tuple[bool, str, str]] | None
    ),
    logger_xml_path: str = "",
    logger_xml_summary: str = "",
    logger_xml_error: str = "",
    logger_xml_start_dir: str = "",
) -> None:
    """Initialize Telemetry source and RomRaider logger.xml state on ``SettingsDialog``."""
    dlg._initial_connect_mode = (  # noqa: SLF001
        "protocol" if str(connect_mode or "").strip().lower() == "protocol" else "can"
    )
    dlg._initial_connect_target_id = str(connect_target_id or "").strip()  # noqa: SLF001
    dlg._live_polling_targets = tuple(live_polling_targets)  # noqa: SLF001
    dlg._validate_protocol_target = validate_protocol_target  # noqa: SLF001
    dlg._initial_logger_xml_path = normalize_path_str(logger_xml_path)  # noqa: SLF001
    dlg._initial_logger_xml_summary = str(logger_xml_summary or "").strip()  # noqa: SLF001
    dlg._initial_logger_xml_error = str(logger_xml_error or "").strip()  # noqa: SLF001
    dlg._logger_xml_start_dir = str(logger_xml_start_dir or "").strip()  # noqa: SLF001
    dlg._logger_xml_touched = False  # noqa: SLF001
    dlg._validated_logger_xml_def = None  # noqa: SLF001


def _set_label_role(lbl: QLabel, role: str) -> None:
    if lbl.property("role") == role:
        return
    lbl.setProperty("role", role)
    style = lbl.style()
    style.unpolish(lbl)
    style.polish(lbl)


def _mark_logger_xml_touched(dlg: SettingsDialog) -> None:
    dlg._logger_xml_touched = True  # noqa: SLF001
    dlg._validated_logger_xml_def = None  # noqa: SLF001


def _resolve_logger_xml_status(dlg: SettingsDialog, raw: str) -> tuple[str, str]:
    initial = dlg._initial_logger_xml_path  # noqa: SLF001
    if not raw:
        if initial and dlg._initial_logger_xml_summary:  # noqa: SLF001
            return "warn", "Loaded logger.xml definitions will be cleared on Apply."
        if initial:
            return "muted", "Configured logger.xml path will be cleared on Apply."
        return (
            "muted",
            "Not configured. Select a RomRaider logger.xml file to load logger parameters.",
        )
    if raw == initial and not dlg._logger_xml_touched:  # noqa: SLF001
        if dlg._initial_logger_xml_error:  # noqa: SLF001
            result = ("error", f"Load error: {dlg._initial_logger_xml_error}")  # noqa: SLF001
        elif dlg._initial_logger_xml_summary:  # noqa: SLF001
            result = ("ok", f"Loaded \u00b7 {dlg._initial_logger_xml_summary}")  # noqa: SLF001
        else:
            p = Path(raw).expanduser()
            result = (
                ("muted", f"Configured: {p.name}")
                if p.is_file()
                else ("error", f"File not found: {p}")
            )
        return result
    p = Path(raw).expanduser()
    return (
        ("muted", f"Selected {p.name} \u00b7 click Apply to load.")
        if p.is_file()
        else ("error", f"File not found: {p}")
    )


def sync_logger_xml_ui(dlg: SettingsDialog) -> None:
    """Refresh logger.xml Clear button enablement and loaded/error/pending status text."""
    edit = getattr(dlg, "logger_xml_path_edit", None)
    status_lbl = getattr(dlg, "logger_xml_status_label", None)
    clear_btn = getattr(dlg, "clear_logger_xml_btn", None)
    if not isinstance(edit, QLineEdit) or not isinstance(status_lbl, QLabel):
        return
    raw = edit.text().strip()
    edit.setToolTip(raw)
    if isinstance(clear_btn, QPushButton):
        clear_btn.setEnabled(bool(raw))
    role, text = _resolve_logger_xml_status(dlg, raw)
    _set_label_role(status_lbl, role)
    status_lbl.setText(text)


def browse_logger_xml(dlg: SettingsDialog) -> None:
    """Open a file picker for RomRaider ``logger.xml`` and stage the path for Apply."""
    cur = dlg.logger_xml_path_edit.text().strip()
    start = ""
    if cur:
        parent_dir = Path(cur).expanduser().parent
        if parent_dir.is_dir():
            start = str(parent_dir)
    if not start:
        start = dlg._logger_xml_start_dir  # noqa: SLF001
    chosen, _flt = resolve_dialog_service(dlg, dlg._dialogs).open_file(  # noqa: SLF001
        dlg,
        "Select RomRaider logger.xml",
        start,
        "RomRaider Logger XML (*.xml);;All Files (*)",
    )
    if not chosen:
        return
    dlg._logger_xml_touched = True  # noqa: SLF001
    dlg._validated_logger_xml_def = None  # noqa: SLF001
    resolved_text = str(Path(chosen).expanduser())
    dlg.logger_xml_path_edit.setText(resolved_text)
    dlg.logger_xml_path_edit.setCursorPosition(len(resolved_text))
    sync_logger_xml_ui(dlg)


def clear_logger_xml_field(dlg: SettingsDialog) -> None:
    """Clear the staged RomRaider ``logger.xml`` path (committed on Apply)."""
    dlg._logger_xml_touched = True  # noqa: SLF001
    dlg._validated_logger_xml_def = None  # noqa: SLF001
    dlg.logger_xml_path_edit.setText("")
    sync_logger_xml_ui(dlg)


def validate_logger_xml_input(
    dlg: SettingsDialog,
) -> tuple[str | None, LoggerXmlDefinition | None, str]:
    """Validate staged ``logger.xml`` path when changed/touched; unchanged paths never block."""
    raw = normalize_path_str(dlg.logger_xml_path_edit.text())
    changed = raw != dlg._initial_logger_xml_path  # noqa: SLF001
    needs_reload = changed or (dlg._logger_xml_touched and bool(raw))  # noqa: SLF001
    if not needs_reload:
        return raw, None, ""
    if not raw:
        return "", None, ""
    path = Path(raw).expanduser()
    if not path.is_file():
        return None, None, f"RomRaider logger.xml file not found: {path}"
    try:
        defn = RomRaiderLoggerXmlProvider().load_file(path)
    except (OSError, ValueError) as exc:
        return None, None, f"Invalid RomRaider logger.xml ({path.name}): {exc}"
    return str(path), defn, ""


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


def _build_logger_xml_section(dlg: SettingsDialog, parent: QWidget, outer: QVBoxLayout) -> None:
    sep = QFrame(parent)
    sep.setFrameShape(QFrame.Shape.HLine)
    sep.setFrameShadow(QFrame.Shadow.Sunken)
    outer.addWidget(sep)

    hdr = QLabel("Logger Definitions", parent)
    hdr.setStyleSheet("font-size: 13px; font-weight: 600; padding-top: 2px;")
    outer.addWidget(hdr)

    hint = QLabel(_LOGGER_XML_HINT, parent)
    hint.setProperty("role", "muted")
    hint.setWordWrap(True)
    outer.addWidget(hint)

    form = configure_form_layout(QFormLayout(), spacing=6)
    row = QHBoxLayout()
    row.setContentsMargins(0, 0, 0, 0)
    row.setSpacing(6)
    dlg.logger_xml_path_edit = QLineEdit(dlg._initial_logger_xml_path, parent)  # noqa: SLF001
    dlg.logger_xml_path_edit.setPlaceholderText("No logger.xml selected (optional)")
    dlg.logger_xml_path_edit.setCursorPosition(len(dlg._initial_logger_xml_path))  # noqa: SLF001
    dlg.logger_xml_path_edit.textEdited.connect(lambda _t="": _mark_logger_xml_touched(dlg))
    dlg.logger_xml_path_edit.textChanged.connect(lambda _t="": sync_logger_xml_ui(dlg))
    row.addWidget(dlg.logger_xml_path_edit, 1)

    dlg.browse_logger_xml_btn = QPushButton("Browse...", parent)
    dlg.browse_logger_xml_btn.setToolTip("Select a RomRaider logger.xml definition file")
    dlg.browse_logger_xml_btn.clicked.connect(lambda _c=False: browse_logger_xml(dlg))
    row.addWidget(dlg.browse_logger_xml_btn)

    dlg.clear_logger_xml_btn = QPushButton("Clear", parent)
    dlg.clear_logger_xml_btn.setToolTip("Clear the configured RomRaider logger.xml definition")
    dlg.clear_logger_xml_btn.clicked.connect(lambda _c=False: clear_logger_xml_field(dlg))
    row.addWidget(dlg.clear_logger_xml_btn)
    form.addRow("RomRaider logger.xml:", row)

    dlg.logger_xml_status_label = QLabel("", parent)
    dlg.logger_xml_status_label.setProperty("role", "muted")
    dlg.logger_xml_status_label.setWordWrap(True)
    form.addRow("", dlg.logger_xml_status_label)
    outer.addLayout(form)
    sync_logger_xml_ui(dlg)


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
    outer.setSpacing(8)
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

    _build_logger_xml_section(dlg, page, outer)
    outer.addStretch(1)
    return page
