"""Connection-tab helpers for SettingsDialog: adapter selection, live CAN bitrates, and options."""

from __future__ import annotations

import sys
from typing import TYPE_CHECKING, Any

from PySide6.QtCore import QSignalBlocker
from PySide6.QtWidgets import QCheckBox, QComboBox, QFormLayout, QLineEdit, QWidget

from nulz.model import (
    DEFAULT_BITRATE,
    LEGACY_KLINE_BAUDRATES,
    MAX_CAN_BITRATE,
    MIN_CAN_BITRATE,
    is_valid_live_can_bitrate,
)
from nulz.transport import DiscoveredDevice, format_sm2_channel_label
from nulz.transport.python_can import _INTERFACE_DEFAULT_CHANNELS

if TYPE_CHECKING:
    from collections.abc import Mapping

    from nulz.qt_ui.dialogs.settings_dialog import SettingsDialog

CAN_BITRATE_OPTIONS: tuple[tuple[str, int], ...] = (
    ("500 kbit/s (Standard CAN)", 500_000),
    ("250 kbit/s (CAN)", 250_000),
    ("125 kbit/s (CAN)", 125_000),
    ("1000 kbit/s (CAN)", 1_000_000),
)

BITRATE_OPTIONS: tuple[tuple[str, int], ...] = CAN_BITRATE_OPTIONS

_CORE_CONN_OPTION_KEYS: frozenset[str] = frozenset({"interface", "channel", "bitrate"})


def resolve_initial_settings_provider(
    provider_id: str,
    registry: object,
    *,
    platform: str | None = None,
) -> str:
    """Resolve the initial provider selected in SettingsDialog when none is configured yet."""
    cleaned = (provider_id or "").strip().lower()
    if cleaned:
        return cleaned
    resolved_platform = sys.platform if platform is None else platform
    get_fn = getattr(registry, "get", None)
    if resolved_platform == "win32" and callable(get_fn):
        for candidate in ("j2534", "sm2", "gs_usb", "python-can"):
            try:
                prov = get_fn(candidate)
            except KeyError:
                continue
            avail_fn = getattr(prov, "is_available", None)
            if not callable(avail_fn):
                return candidate
            avail = avail_fn()
            if isinstance(avail, tuple) and avail and avail[0]:
                return candidate
    return "python-can"


def format_interface_label(provider_id: str, iface: str) -> str:
    """Return user-facing combo label for a live CAN backend."""
    pid = (provider_id or "").strip().lower()
    norm = (iface or "").strip().lower()
    if pid == "python-can":
        return iface
    return norm.upper() if norm else iface


def provider_live_can_interfaces(dlg: SettingsDialog) -> tuple[str, ...]:
    """Return live CAN interface identifiers advertised by the selected provider."""
    pid = dlg._selected_provider_id()  # noqa: SLF001
    try:
        prov = dlg._transport_registry.get(pid)  # noqa: SLF001
        return tuple(prov.live_can_interfaces())
    except KeyError:
        return ("pcan",) if pid == "python-can" else ()


def provider_shows_backend_selector(dlg: SettingsDialog) -> bool:
    """Return True only when the selected provider exposes multiple live CAN backends."""
    pid = dlg._selected_provider_id()  # noqa: SLF001
    return pid == "python-can" or len(provider_live_can_interfaces(dlg)) > 1


def provider_supports_live_can(dlg: SettingsDialog) -> tuple[bool, bool]:
    """Return ``(supports_live_can, supports_hardware_listen_only)`` for the selected provider."""
    pid = dlg._selected_provider_id()  # noqa: SLF001
    iface = dlg._selected_interface_id()  # noqa: SLF001
    live_can = False
    hw_listen_only = True
    try:
        prov = dlg._transport_registry.get(pid)  # noqa: SLF001
        live_ifaces = prov.live_can_interfaces()
        live_can = bool(prov.capabilities.can_frames) and (
            pid == "python-can" or (bool(live_ifaces) and iface in live_ifaces)
        )
        hw_listen_only = bool(prov.supports_hardware_listen_only(iface))
    except KeyError:
        live_can = pid == "python-can"
    return live_can, hw_listen_only


def set_form_row_visible(form: QFormLayout, field: QWidget, visible: bool) -> None:  # noqa: FBT001
    """Show or hide a QFormLayout row (both label and field widget)."""
    if hasattr(form, "setRowVisible"):
        form.setRowVisible(field, visible)
    else:
        field.setVisible(visible)
        lbl = form.labelForField(field)
        if lbl is not None:
            lbl.setVisible(visible)


def populate_interfaces_for_provider(
    dlg: SettingsDialog,
    *,
    preferred_interface: str = "",
) -> None:
    """Populate ``interface_combo`` with live CAN backends (or canonical non-CAN interface)."""
    pid = dlg._selected_provider_id()  # noqa: SLF001
    pref = preferred_interface.strip().lower()
    prev_id = pref or dlg._selected_interface_id()  # noqa: SLF001
    live_ifaces = provider_live_can_interfaces(dlg)
    if live_ifaces:
        ifaces = live_ifaces
    elif pid == "serial-kline":
        ifaces = ("kline",)
    else:
        try:
            supported = dlg._transport_registry.get(pid).supported_interfaces()  # noqa: SLF001
        except KeyError:
            supported = ()
        ifaces = (supported[0],) if supported else ()
    with QSignalBlocker(dlg.interface_combo):
        dlg.interface_combo.setEditable(pid == "python-can")
        dlg.interface_combo.clear()
        for name in ifaces:
            dlg.interface_combo.addItem(format_interface_label(pid, name), name)
        matched_idx = dlg.interface_combo.findData(prev_id) if prev_id else -1
        if matched_idx >= 0:
            dlg.interface_combo.setCurrentIndex(matched_idx)
        elif pref and pid == "python-can":
            # Preserve custom python-can backend names (e.g. ixxat, canalystii) across reopen,
            # without carrying another provider's interface across provider switches.
            dlg.interface_combo.addItem(pref, pref)
            dlg.interface_combo.setCurrentText(pref)
        elif ifaces:
            dlg.interface_combo.setCurrentIndex(0)


def parse_can_bitrate(dlg: SettingsDialog) -> int:
    """Parse and validate the live CAN bitrate from ``bitrate_combo``."""
    idx = dlg.bitrate_combo.currentIndex()
    if idx >= 0 and dlg.bitrate_combo.currentText() == dlg.bitrate_combo.itemText(idx):
        data = dlg.bitrate_combo.itemData(idx)
        if isinstance(data, int) and data > 0:
            return data
    raw = dlg.bitrate_combo.currentText().strip()
    try:
        val = int(raw, 0)
    except ValueError as exc:
        raise ValueError(f"Invalid CAN bitrate: {raw!r}") from exc
    if val in LEGACY_KLINE_BAUDRATES:
        raise ValueError(
            f"K-Line baud rate {val} is not a live CAN bitrate "
            "(ECU Flasher and diagnostics set K-Line baud automatically per target)"
        )
    if not is_valid_live_can_bitrate(val):
        raise ValueError(
            f"CAN bitrate out of range ({MIN_CAN_BITRATE}..{MAX_CAN_BITRATE} bit/s): {val}"
        )
    return val


def resolve_connection_bitrate(dlg: SettingsDialog) -> int:
    """Return validated live CAN bitrate, preserving explicit K-Line baud on unchanged non-CAN."""
    live_can, _hw = provider_supports_live_can(dlg)
    if not live_can:
        pid = dlg._selected_provider_id()  # noqa: SLF001
        init_pid = getattr(dlg, "_initial_provider", "")
        init_br = getattr(dlg, "_initial_bitrate", 0)
        if (
            pid == init_pid
            and isinstance(init_br, int)
            and init_br > 0
            and not is_valid_live_can_bitrate(init_br)
        ):
            return init_br
        return DEFAULT_BITRATE
    return parse_can_bitrate(dlg)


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
    eff_iface = (
        "can"
        if init_prov in {"sm2", "j2534", "gs_usb"}
        else ("kline" if init_prov == "serial-kline" else (init_iface or "can"))
    )
    if init_prov == "sm2" and channel:
        friendly_ch, init_dev = make_sm2_channel_device(
            channel,
            interface=eff_iface,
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
            interface=eff_iface,
            channel=channel,
            label=f"{lbl_prefix}: {friendly_ch}",
            protocol_hint=eff_iface,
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
    """Populate ``bitrate_combo`` strictly with valid live CAN bitrates."""
    if preferred_bitrate is not None and preferred_bitrate > 0:
        target_rate = (
            preferred_bitrate if is_valid_live_can_bitrate(preferred_bitrate) else DEFAULT_BITRATE
        )
    else:
        try:
            cur_rate: int | None = dlg._parse_bitrate()  # noqa: SLF001
        except ValueError:
            cur_rate = None
        target_rate = (
            cur_rate
            if (cur_rate is not None and is_valid_live_can_bitrate(cur_rate))
            else DEFAULT_BITRATE
        )

    with QSignalBlocker(dlg.bitrate_combo):
        dlg.bitrate_combo.clear()
        matched_idx = -1
        for idx, (blbl, bval) in enumerate(CAN_BITRATE_OPTIONS):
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

    pos = form.getWidgetPosition(dlg.scan_status_label)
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


def _sync_passive_can_copy(dlg: SettingsDialog, *, hw_listen_only: bool) -> None:
    if hw_listen_only:
        dlg.passive_can_check.setText("Passive CAN mode (listen-only \u00b7 no ACK / no TX)")
        dlg.passive_can_check.setToolTip(
            "Open CAN adapter in hardware listen-only mode without sending frames or ACK "
            "bits. Safe for passive bus sniffing; leave unchecked for bench or active "
            "sessions."
        )
        return
    dlg.passive_can_check.setText("Passive CAN mode (TX disabled \u00b7 adapter still sends ACK)")
    dlg.passive_can_check.setToolTip(
        "Blocks CAN transmit requests in software. This adapter/interface does not "
        "enforce hardware silent mode and may still ACK frames on the bus."
    )


def sync_connection_mode_ui(dlg: SettingsDialog) -> None:
    """Update adapter placeholders, backend visibility, live CAN options, and Telemetry page."""
    pid = dlg._selected_provider_id()  # noqa: SLF001
    form = dlg._conn_form  # noqa: SLF001
    dlg.browse_dll_btn.setVisible(pid == "j2534")
    le = dlg.channel_combo.lineEdit()
    if le is not None:
        placeholders = {
            "j2534": r"e.g. C:\Program Files (x86)\Scanmatik\smj2534.dll",
            "sm2": "e.g. 0 or 20:5 (USB bus:addr)",
            "gs_usb": "e.g. 0 or 20:5 (USB bus:addr)",
            "serial-kline": "e.g. COM4 or /dev/ttyUSB0",
        }
        le.setPlaceholderText(placeholders.get(pid, "e.g. PCAN_USBBUS1"))

    set_form_row_visible(form, dlg.interface_combo, provider_shows_backend_selector(dlg))

    live_can, hw_listen_only = provider_supports_live_can(dlg)
    set_form_row_visible(form, dlg.bitrate_combo, live_can)
    dlg.bitrate_combo.setEnabled(live_can)
    set_form_row_visible(form, dlg.passive_can_check, live_can)
    dlg.passive_can_check.setEnabled(live_can)
    if live_can:
        _sync_passive_can_copy(dlg, hw_listen_only=hw_listen_only)

    from nulz.qt_ui.dialogs._settings_dialog_telemetry import (  # noqa: PLC0415
        sync_telemetry_source_ui,
    )

    sync_telemetry_source_ui(dlg)


def _is_placeholder_channel(pid: str, cur_channel: str) -> bool:
    ch = cur_channel.strip()
    if not ch:
        return True
    if pid != "python-can" and ch.upper().startswith("PCAN_USBBUS"):
        return True
    return pid in {"gs_usb", "sm2"} and ch == "0"


def repopulate_discovered_channels(
    dlg: SettingsDialog,
    pid: str,
    found: list[DiscoveredDevice],
    *,
    auto_select: bool = True,
) -> None:
    """Populate the channel combo box with discovered devices while keeping valid user entries."""
    cur_text = dlg.channel_combo.currentText().strip()
    cur_data = dlg._current_channel_item_data()  # noqa: SLF001
    cur_channel = cur_data.channel if isinstance(cur_data, DiscoveredDevice) else cur_text
    stale_pcan = pid != "python-can" and cur_channel.upper().startswith("PCAN_USBBUS")
    is_placeholder = _is_placeholder_channel(pid, cur_channel)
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
            if cur_text and not is_placeholder:
                dlg.channel_combo.addItem(cur_text, preserved_data)
            if auto_select:
                dlg.channel_combo.setCurrentIndex(0)
            else:
                dlg.channel_combo.setCurrentIndex(-1)
                dlg.channel_combo.setCurrentText("" if is_placeholder else cur_text)
        elif cur_text and not stale_pcan:
            dlg.channel_combo.addItem(cur_text, preserved_data)
            dlg.channel_combo.setCurrentText(cur_text)


def build_connection_mode_rows(
    dlg: SettingsDialog,
    conn_tab: QWidget,
    form: QFormLayout,
    *,
    ack: bool,
    auto_connect: bool,
) -> None:
    """Append CAN bus parameters and startup auto-connect rows to Connection page."""
    dlg.bitrate_combo = QComboBox(conn_tab)
    dlg.bitrate_combo.setEditable(True)
    form.addRow("CAN bitrate:", dlg.bitrate_combo)

    dlg.passive_can_check = QCheckBox(
        "Passive CAN mode (listen-only \u00b7 no ACK / no TX)", conn_tab
    )
    dlg.passive_can_check.setToolTip(
        "Open CAN adapter in hardware listen-only mode without sending frames or ACK bits. "
        "Safe for passive bus sniffing; leave unchecked for bench or active sessions."
    )
    dlg.passive_can_check.setChecked(not bool(ack))
    form.addRow("", dlg.passive_can_check)

    dlg.auto_connect_check = QCheckBox("Auto-connect to adapter on startup", conn_tab)
    dlg.auto_connect_check.setChecked(bool(auto_connect))
    form.addRow("", dlg.auto_connect_check)


def handle_interface_changed(dlg: SettingsDialog) -> None:
    """Sync mode UI and update default python-can channel when interface changes."""
    sync_connection_mode_ui(dlg)
    pid = dlg._selected_provider_id()  # noqa: SLF001
    iface = dlg._selected_interface_id()  # noqa: SLF001
    if pid != "python-can":
        return
    default_ch = _INTERFACE_DEFAULT_CHANNELS.get(iface)
    if default_ch is None or not default_ch:
        return
    cur = dlg.channel_combo.currentText().strip()
    cur_data = dlg._current_channel_item_data()  # noqa: SLF001
    stale_discovered = (
        isinstance(cur_data, DiscoveredDevice)
        and bool(cur_data.interface)
        and cur_data.interface.strip().lower() != iface
    )
    known_defaults = {
        "PCAN_USBBUS1",
        "PCAN_USBBUS2",
        "PCAN_USBBUS3",
        "PCAN_USBBUS4",
        *set(_INTERFACE_DEFAULT_CHANNELS.values()),
    }
    if not cur or cur in known_defaults or stale_discovered:
        with QSignalBlocker(dlg.channel_combo):
            dlg.channel_combo.setCurrentIndex(-1)
            dlg.channel_combo.setCurrentText(default_ch)


def handle_provider_changed(dlg: SettingsDialog) -> None:
    """Reset channel list, sync interfaces/options/mode UI, and auto-scan on provider switch."""
    pid = dlg._selected_provider_id()  # noqa: SLF001
    dlg._discovered_devices = []  # noqa: SLF001
    populate_interfaces_for_provider(dlg)
    with QSignalBlocker(dlg.channel_combo):
        dlg.channel_combo.clear()
        if pid == "sm2":
            friendly, sm2_dev = make_sm2_channel_device(
                "0",
                interface=dlg._selected_interface_id(),  # noqa: SLF001
            )
            dlg.channel_combo.addItem(friendly, sm2_dev)
            dlg.channel_combo.setItemData(0, "0", role=3)
            dlg.channel_combo.setCurrentIndex(0)
        elif pid == "gs_usb":
            dlg.channel_combo.setCurrentText("0")
        else:
            dlg.channel_combo.setCurrentText("")
    sync_bitrate_options_ui(dlg)
    dlg.scan_status_label.hide()
    sync_connection_mode_ui(dlg)
    sync_provider_options_ui(dlg)
    dlg._auto_scan_selected_provider()  # noqa: SLF001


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
