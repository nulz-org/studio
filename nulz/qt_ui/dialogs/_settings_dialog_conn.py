"""Connection-tab helpers for SettingsDialog: protocols, bitrates, labels, and provider options."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from PySide6.QtCore import QSignalBlocker
from PySide6.QtWidgets import QCheckBox, QComboBox, QFormLayout, QLineEdit, QWidget

from nulz.model import DEFAULT_BITRATE
from nulz.transport import DiscoveredDevice, format_sm2_channel_label

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

    from nulz.qt_ui.dialogs.settings_dialog import SettingsDialog

CAN_BITRATE_OPTIONS: tuple[tuple[str, int], ...] = (
    ("500 kbit/s (Standard CAN)", 500_000),
    ("250 kbit/s (CAN)", 250_000),
    ("125 kbit/s (CAN)", 125_000),
    ("1000 kbit/s (CAN)", 1_000_000),
)

KLINE_BAUDRATE_OPTIONS: tuple[tuple[str, int], ...] = (
    ("10400 baud (ISO 9141 / KWP2000)", 10_400),
    ("9600 baud (K-Line)", 9_600),
    ("4800 baud (SSM K-Line)", 4_800),
    ("38400 baud (K-Line High)", 38_400),
    ("57600 baud (K-Line High)", 57_600),
)

BITRATE_OPTIONS: tuple[tuple[str, int], ...] = (
    *CAN_BITRATE_OPTIONS,
    *KLINE_BAUDRATE_OPTIONS,
)

PROTOCOL_DISPLAY_LABELS: dict[str, str] = {
    "can": "CAN (Live / Diagnostics / Flash)",
    "iso15765": "ISO 15765 (Force HW ISO-TP)",
    "iso9141": "ISO 9141 (K-Line 5-baud)",
    "iso14230": "ISO 14230 (KWP2000 K-Line)",
    "kline": "K-LINE (Serial K-Line)",
}

_KLINE_INTERFACES: frozenset[str] = frozenset({"iso9141", "iso14230", "kline"})
_CAN_KNOWN_RATES: frozenset[int] = frozenset(v for _, v in CAN_BITRATE_OPTIONS)
_KLINE_KNOWN_RATES: frozenset[int] = frozenset(v for _, v in KLINE_BAUDRATE_OPTIONS)
_CORE_CONN_OPTION_KEYS: frozenset[str] = frozenset({"interface", "channel", "bitrate"})


def format_interface_label(provider_id: str, iface: str) -> str:
    """Return user-facing combo label for a transport interface/protocol."""
    pid = (provider_id or "").strip().lower()
    norm = (iface or "").strip().lower()
    if pid == "python-can":
        return iface
    return PROTOCOL_DISPLAY_LABELS.get(norm, norm.upper() if norm else iface)


def is_kline_mode(provider_id: str, iface: str) -> bool:
    """Return True when ``(provider_id, iface)`` selects a K-Line protocol."""
    return (provider_id or "").strip().lower() == "serial-kline" or (
        iface or ""
    ).strip().lower() in _KLINE_INTERFACES


def _display_label_for_device(dev: DiscoveredDevice) -> str:
    """Return the user-facing combo label for a discovered adapter."""
    pid = (dev.provider_id or "").strip().lower()
    if pid == "gs_usb":
        raw = str(dev.label or "").strip()
        if raw.lower().startswith("gs_usb: "):
            raw = raw[8:].strip()
        if raw:
            return raw
    if pid == "j2534":
        raw = str(dev.label or "").strip()
        if raw.lower().startswith("j2534: "):
            raw = raw[7:].strip()
        if raw:
            return raw
    if pid == "sm2":
        raw = str(dev.label or "").strip()
        if raw.lower().startswith("sm2: "):
            raw = raw[5:].strip()
        if raw:
            return raw
        return format_sm2_channel_label(dev.channel)
    return dev.channel


def make_sm2_channel_device(
    channel: str,
    *,
    interface: str = "can",
    channel_label: str = "",
) -> tuple[str, DiscoveredDevice]:
    """Create a human-readable ``(label, DiscoveredDevice)`` pair for an SM2 channel."""
    ch = str(channel or "0").strip() or "0"
    friendly = channel_label.strip() or format_sm2_channel_label(ch)
    iface = (interface or "can").strip().lower() or "can"
    dev = DiscoveredDevice(
        provider_id="sm2",
        interface=iface,
        channel=ch,
        label=f"sm2: {friendly}",
        protocol_hint=iface,
    )
    return friendly, dev


def init_channel_combo(
    dlg: SettingsDialog,
    *,
    init_prov: str,
    init_iface: str,
    channel: str,
    channel_label: str,
) -> None:
    """Populate initial channel text or discovered-device item in ``channel_combo``."""
    if init_prov == "sm2" and channel:
        friendly_ch, init_dev = make_sm2_channel_device(
            channel,
            interface=init_iface or "can",
            channel_label=channel_label,
        )
        dlg.channel_combo.addItem(friendly_ch, init_dev)
        idx_init = dlg.channel_combo.count() - 1
        dlg.channel_combo.setItemData(idx_init, channel, role=3)
        dlg.channel_combo.setCurrentIndex(idx_init)
        return
    friendly_ch = channel_label.strip() if init_prov in {"gs_usb", "j2534"} else ""
    if channel and friendly_ch and friendly_ch != channel:
        lbl_prefix = "J2534" if init_prov == "j2534" else "gs_usb"
        init_dev = DiscoveredDevice(
            provider_id=init_prov,
            interface=init_iface or "can",
            channel=channel,
            label=f"{lbl_prefix}: {friendly_ch}",
            protocol_hint=init_iface or "can",
        )
        dlg.channel_combo.addItem(friendly_ch, init_dev)
        idx_init = dlg.channel_combo.count() - 1
        dlg.channel_combo.setItemData(idx_init, channel, role=3)
        dlg.channel_combo.setCurrentIndex(idx_init)
        return
    if channel and dlg.channel_combo.findText(channel) < 0:
        dlg.channel_combo.addItem(channel)
    dlg.channel_combo.setCurrentText(channel)


def sync_bitrate_options_ui(
    dlg: SettingsDialog,
    *,
    preferred_bitrate: int | None = None,
) -> None:
    """Populate ``bitrate_combo`` with CAN or K-Line rates matching the active protocol."""
    pid = dlg._selected_provider_id()  # noqa: SLF001
    iface = dlg._selected_interface_id()  # noqa: SLF001
    kline = is_kline_mode(pid, iface)
    options = KLINE_BAUDRATE_OPTIONS if kline else CAN_BITRATE_OPTIONS
    default_rate = 10_400 if kline else DEFAULT_BITRATE

    if preferred_bitrate is not None and preferred_bitrate > 0:
        target_rate = preferred_bitrate
    else:
        try:
            cur_rate: int | None = dlg._parse_bitrate()  # noqa: SLF001
        except ValueError:
            cur_rate = None
        if cur_rate is not None:
            if kline:
                rate_matches_mode = cur_rate not in _CAN_KNOWN_RATES and cur_rate < 125_000
            else:
                rate_matches_mode = cur_rate not in _KLINE_KNOWN_RATES and cur_rate >= 62_500
            target_rate = cur_rate if rate_matches_mode else default_rate
        else:
            target_rate = default_rate

    with QSignalBlocker(dlg.bitrate_combo):
        dlg.bitrate_combo.clear()
        matched_idx = -1
        for idx, (blbl, bval) in enumerate(options):
            dlg.bitrate_combo.addItem(blbl, bval)
            if bval == target_rate:
                matched_idx = idx
        if matched_idx >= 0:
            dlg.bitrate_combo.setCurrentIndex(matched_idx)
        else:
            dlg.bitrate_combo.setCurrentText(str(target_rate))


def _sync_sm2_termination_state(dlg: SettingsDialog) -> None:
    pins_w = dlg._provider_option_widgets.get("can_pins")  # noqa: SLF001
    term_w = dlg._provider_option_widgets.get("termination_120_ohm")  # noqa: SLF001
    if not isinstance(pins_w, QComboBox) or not isinstance(term_w, QCheckBox):
        return
    is_6_14 = str(pins_w.currentData() or pins_w.currentText()).strip() == "6/14"
    if not is_6_14:
        term_w.setChecked(False)
    term_w.setEnabled(is_6_14)


def _insert_provider_option_row(
    dlg: SettingsDialog,
    form: QFormLayout,
    row_idx: int,
    spec: Any,  # noqa: ANN401
    val: Any,  # noqa: ANN401
) -> None:
    parent = dlg._conn_tab  # noqa: SLF001
    if spec.option_type == "choice":
        cb = QComboBox(parent)
        matched = 0
        for idx, (clbl, cval) in enumerate(spec.choices):
            cb.addItem(clbl, cval)
            if cval == val or str(cval) == str(val):
                matched = idx
        cb.setCurrentIndex(matched)
        widget: QWidget = cb
        row_label = f"{spec.label}:"
    elif spec.option_type == "bool":
        chk = QCheckBox(spec.label, parent)
        chk.setChecked(bool(val))
        widget = chk
        row_label = ""
    else:
        le = QLineEdit(str(val if val is not None else ""), parent)
        if spec.placeholder:
            le.setPlaceholderText(spec.placeholder)
        widget = le
        row_label = f"{spec.label}:"
    if spec.description:
        widget.setToolTip(spec.description)
    dlg._provider_option_widgets[spec.key] = widget  # noqa: SLF001
    dlg._provider_option_rows.append(widget)  # noqa: SLF001
    form.insertRow(row_idx, row_label, widget)


def sync_provider_options_ui(
    dlg: SettingsDialog,
    *,
    initial_options: Mapping[str, Any] | None = None,
) -> None:
    """Populate provider-specific option rows inline in the Connection form."""
    form = dlg._conn_form  # noqa: SLF001
    for prev_w in dlg._provider_option_rows:  # noqa: SLF001
        form.removeRow(prev_w)
    dlg._provider_option_rows.clear()  # noqa: SLF001
    dlg._provider_option_widgets.clear()  # noqa: SLF001

    pid = dlg._selected_provider_id()  # noqa: SLF001
    try:
        prov = dlg._transport_registry.get(pid)  # noqa: SLF001
        specs = tuple(s for s in prov.option_specs() if s.key not in _CORE_CONN_OPTION_KEYS)
    except KeyError:
        specs = ()

    if not specs or pid == "serial-kline":
        return

    pos = form.getWidgetPosition(dlg.conn_capability_label)
    anchor_row = int(pos[0]) if isinstance(pos, tuple) and pos else -1
    insert_at = anchor_row + 1 if anchor_row >= 0 else form.rowCount()
    opts = dict(initial_options or {})
    for offset, spec in enumerate(specs):
        _insert_provider_option_row(
            dlg, form, insert_at + offset, spec, opts.get(spec.key, spec.default)
        )

    if pid == "sm2":
        pins_w = dlg._provider_option_widgets.get("can_pins")  # noqa: SLF001
        if isinstance(pins_w, QComboBox):
            pins_w.currentIndexChanged.connect(lambda _idx=0: _sync_sm2_termination_state(dlg))
        _sync_sm2_termination_state(dlg)


def sync_connection_mode_ui(dlg: SettingsDialog) -> None:
    """Update connection form controls (placeholder, passive CAN visibility, mode note)."""
    pid = dlg._selected_provider_id()  # noqa: SLF001
    iface = dlg._selected_interface_id()  # noqa: SLF001
    dlg.browse_dll_btn.setVisible(pid == "j2534")
    le = dlg.channel_combo.lineEdit()
    if le is not None:
        if pid == "j2534":
            le.setPlaceholderText(r"e.g. C:\Program Files (x86)\Scanmatik\smj2534.dll")
        elif pid in {"sm2", "gs_usb"}:
            le.setPlaceholderText("e.g. 0 or 20:5 (USB bus:addr)")
        elif pid == "serial-kline":
            le.setPlaceholderText("e.g. COM4 or /dev/ttyUSB0")
        else:
            le.setPlaceholderText("e.g. PCAN_USBBUS1")
    live_can = False
    hw_listen_only = True
    try:
        prov = dlg._transport_registry.get(pid)  # noqa: SLF001
        live_ifaces = prov.live_can_interfaces()
        live_can = bool(prov.capabilities.can_frames) and (
            pid == "python-can"
            or (bool(live_ifaces) and iface in live_ifaces)
            or (pid in {"j2534", "sm2"} and iface == "iso15765")
        )
        eff_live_iface = "can" if (pid in {"j2534", "sm2"} and iface == "iso15765") else iface
        hw_listen_only = bool(prov.supports_hardware_listen_only(eff_live_iface))
    except KeyError:
        live_can = pid == "python-can"
    dlg.passive_can_check.setVisible(live_can)
    dlg.passive_can_check.setEnabled(live_can)
    if live_can:
        if hw_listen_only:
            dlg.passive_can_check.setText("Passive CAN mode (listen-only \u00b7 no ACK / no TX)")
            dlg.passive_can_check.setToolTip(
                "Open CAN adapter in hardware listen-only mode without sending frames or ACK "
                "bits. Safe for passive bus sniffing; leave unchecked for bench or active "
                "sessions."
            )
        else:
            dlg.passive_can_check.setText(
                "Passive CAN mode (TX disabled \u00b7 adapter still sends ACK)"
            )
            dlg.passive_can_check.setToolTip(
                "Blocks CAN transmit requests in software. This adapter/interface does not "
                "enforce hardware silent mode and may still ACK frames on the bus."
            )
    if not live_can:
        dlg.conn_capability_label.setText(
            "Note: K-Line mode is used by ECU Flasher and K-Line diagnostics "
            "(live CAN telemetry requires a CAN interface)."
        )
        dlg.conn_capability_label.show()
    else:
        dlg.conn_capability_label.hide()


def repopulate_discovered_channels(
    dlg: SettingsDialog,
    pid: str,
    found: list[DiscoveredDevice],
) -> None:
    """Populate the channel combo box with discovered devices while keeping valid user entries."""
    cur_text = dlg.channel_combo.currentText().strip()
    cur_data = dlg._current_channel_item_data()  # noqa: SLF001
    cur_channel = cur_data.channel if isinstance(cur_data, DiscoveredDevice) else cur_text
    stale_pcan = pid != "python-can" and cur_channel.upper().startswith("PCAN_USBBUS")
    preserved_data = cur_data if isinstance(cur_data, DiscoveredDevice) else None
    with QSignalBlocker(dlg.channel_combo):
        dlg.channel_combo.clear()
        for dev in found:
            dlg.channel_combo.addItem(_display_label_for_device(dev), dev)
            idx = dlg.channel_combo.count() - 1
            tip = (
                f"{dev.label}\n{dev.channel}"
                if dev.channel and dev.channel not in dev.label
                else dev.label
            )
            dlg.channel_combo.setItemData(idx, tip, role=3)
        matched_idx = next((i for i, d in enumerate(found) if d.channel == cur_channel), -1)
        if matched_idx >= 0:
            dlg.channel_combo.setCurrentIndex(matched_idx)
        elif found:
            if cur_text and not stale_pcan:
                dlg.channel_combo.addItem(cur_text, preserved_data)
            dlg.channel_combo.setCurrentIndex(0)
        elif cur_text and not stale_pcan:
            dlg.channel_combo.addItem(cur_text, preserved_data)
            dlg.channel_combo.setCurrentText(cur_text)


def build_connection_mode_rows(  # noqa: PLR0913
    dlg: SettingsDialog,
    conn_tab: QWidget,
    form: QFormLayout,
    *,
    ack: bool,
    demo: bool,
    demo_source: str,
    demo_source_options: Sequence[tuple[str, str]],
    auto_connect: bool,
) -> None:
    """Append Passive CAN, DEMO toggle, session-only Demo source selector, and Auto-connect rows."""
    dlg.passive_can_check = QCheckBox(
        "Passive CAN mode (listen-only \u00b7 no ACK / no TX)", conn_tab
    )
    dlg.passive_can_check.setToolTip(
        "Open CAN adapter in hardware listen-only mode without sending frames or ACK bits. "
        "Safe for passive bus sniffing; leave unchecked for bench or active sessions."
    )
    dlg.passive_can_check.setChecked(not bool(ack))
    form.addRow("", dlg.passive_can_check)

    dlg.demo_check = QCheckBox("DEMO \u00b7 synthetic software source", conn_tab)
    dlg.demo_check.setChecked(bool(demo))
    form.addRow("", dlg.demo_check)

    dlg.demo_source_combo = QComboBox(conn_tab)
    dlg.demo_source_combo.setToolTip(
        "Session-only synthetic demo source (never persisted to settings.json)."
    )
    choices = tuple(demo_source_options) or (
        ("auto", "Auto (Universal Semantic Demo)"),
        ("universal", "Universal Semantic Demo"),
    )
    sel_demo = str(demo_source or "auto").strip().lower() or "auto"
    matched_demo_idx = -1
    for idx, (sid, lbl) in enumerate(choices):
        dlg.demo_source_combo.addItem(lbl, sid)
        if sid == sel_demo:
            matched_demo_idx = idx
    if matched_demo_idx < 0:
        matched_demo_idx = dlg.demo_source_combo.count()
        dlg.demo_source_combo.addItem(f"{sel_demo} (unavailable)", sel_demo)
    dlg.demo_source_combo.setCurrentIndex(matched_demo_idx)
    form.addRow("Demo source:", dlg.demo_source_combo)

    dlg.auto_connect_check = QCheckBox("Auto-connect to adapter on startup", conn_tab)
    dlg.auto_connect_check.setChecked(bool(auto_connect))
    form.addRow("", dlg.auto_connect_check)


def collect_provider_options(dlg: SettingsDialog) -> dict[str, Any]:
    """Read current provider-specific option values."""
    out: dict[str, Any] = {}
    for key, widget in dlg._provider_option_widgets.items():  # noqa: SLF001
        if isinstance(widget, QComboBox):
            data = widget.currentData()
            out[key] = data if data is not None else widget.currentText().strip()
        elif isinstance(widget, QCheckBox):
            out[key] = bool(widget.isChecked())
        elif isinstance(widget, QLineEdit):
            text = widget.text().strip()
            if text:
                out[key] = text
    return out
