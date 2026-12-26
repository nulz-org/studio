"""python-can multi-interface CAN TransportProvider.

Supports PCAN, SocketCAN, slcan, Kvaser, Vector, and virtual backends.
"""

from __future__ import annotations

import contextlib
import sys
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any

from nulz.model import DEFAULT_BITRATE, FrameRecord
from nulz.transport.base import (
    DiscoveredDevice,
    TransportCapabilities,
    TransportConfig,
    TransportConnection,
    TransportError,
    TransportOptionSpec,
    TransportProvider,
)

if TYPE_CHECKING:
    from collections.abc import Callable

SUPPORTED_PYTHON_CAN_INTERFACES: tuple[str, ...] = (
    "pcan",
    "socketcan",
    "slcan",
    "kvaser",
    "vector",
    "virtual",
)

LEGACY_GS_USB_MIGRATION_ERROR = (
    "Interface 'gs_usb' is now provided by native provider 'gs_usb' "
    "(select provider 'gs_usb' with interface 'can')"
)

_TRANSIENT_PCAN_MARKERS: tuple[str, ...] = (
    "QOVERRUN",
    "OVERRUN",
    "BUSLIGHT",
    "BUSHEAVY",
    "BUSPASSIVE",
    "QXMTFULL",
    "XMTFULL",
    "QRCVEMPTY",
    "BUSWARNING",
)

_SLCAN_DEFAULT_CHANNEL = (
    "COM3"
    if sys.platform == "win32"
    else ("/dev/cu.usbmodem0" if sys.platform == "darwin" else "/dev/ttyACM0")
)

_INTERFACE_DEFAULT_CHANNELS: dict[str, str] = {
    "pcan": "PCAN_USBBUS1",
    "socketcan": "can0",
    "slcan": _SLCAN_DEFAULT_CHANNEL,
    "kvaser": "0",
    "vector": "0",
    "virtual": "vcan0",
}


def is_transient_pcan_error(error: Exception) -> bool:
    """Return True for transient PCAN-Basic status errors that should not drop a session."""
    text = str(error).upper()
    return any(marker in text for marker in _TRANSIENT_PCAN_MARKERS)


def reset_pcan_channel(channel: str) -> None:
    """Explicitly uninitialize a PCAN-Basic handle before/after opening (MacCAN safety)."""
    from can.interfaces.pcan.basic import (  # noqa: PLC0415  # ty: ignore[import-not-found]
        PCAN_CHANNEL_NAMES,
        PCANBasic,
    )

    normalized = channel.strip().upper()
    try:
        handle = PCAN_CHANNEL_NAMES[normalized]
    except KeyError as error:
        raise ValueError(f"unknown PCAN channel: {channel}") from error
    PCANBasic().Uninitialize(handle)


_HARDWARE_LISTEN_ONLY_INTERFACES: frozenset[str] = frozenset(
    {"pcan", "kvaser", "slcan", "vector", "virtual"}
)


def _normalize_channel_for_interface(interface: str, channel: str) -> int | str:
    cleaned = channel.strip()
    if interface in ("kvaser", "vector"):
        try:
            return int(cleaned, 0)
        except ValueError:
            return cleaned
    return cleaned


def _apply_slcan_or_vector_kwargs(
    iface: str, config: TransportConfig, kwargs: dict[str, Any]
) -> None:
    kwargs["bitrate"] = int(config.bitrate)
    kwargs["listen_only"] = bool(config.listen_only)
    if iface == "slcan":
        tty_baud = config.option("tty_baudrate")
        if tty_baud is not None:
            kwargs["tty_baudrate"] = int(tty_baud)
    elif iface == "vector":
        app_name = config.option("app_name")
        if app_name:
            kwargs["app_name"] = str(app_name)


def _build_python_can_kwargs(
    config: TransportConfig,
    can_module: Any,  # noqa: ANN401
) -> dict[str, Any]:
    iface = (config.interface or "pcan").strip().lower()
    channel = _normalize_channel_for_interface(iface, config.channel)
    kwargs: dict[str, Any] = {
        "interface": iface,
        "channel": channel,
        "receive_own_messages": False,
        "ignore_config": True,
    }
    if iface == "pcan":
        bus_state = getattr(can_module, "BusState", None)
        if bus_state is not None:
            kwargs["state"] = bus_state.PASSIVE if config.listen_only else bus_state.ACTIVE
        kwargs["bitrate"] = int(config.bitrate)
        kwargs["can_filters"] = None
    elif iface == "socketcan":
        # SocketCAN bitrate and listen-only are configured at the OS netlink level (ip link).
        kwargs["can_filters"] = None
    elif iface in ("slcan", "vector"):
        _apply_slcan_or_vector_kwargs(iface, config, kwargs)
    elif iface == "kvaser":
        kwargs["bitrate"] = int(config.bitrate)
        # python-can KvaserBus uses driver_mode (False=DRIVER_MODE_SILENT, True=DRIVER_MODE_NORMAL).
        kwargs["driver_mode"] = not bool(config.listen_only)
    elif iface == "virtual":
        kwargs["preserve_timestamps"] = False
    else:
        kwargs["bitrate"] = int(config.bitrate)
    return kwargs


class PythonCanConnection(TransportConnection):
    """Active python-can Bus wrapper exposing TransportConnection CAN primitives."""

    def __init__(
        self,
        config: TransportConfig,
        *,
        can_module: Any = None,  # noqa: ANN401
        reset_pcan_fn: Callable[[str], None] | None = None,
    ) -> None:
        super().__init__(config)
        self._can_module = can_module
        self._reset_pcan_fn = reset_pcan_fn or reset_pcan_channel
        self._bus: Any = None
        self._skip_non_rx_echoes: bool = (
            self.config.interface or "pcan"
        ).strip().lower() != "socketcan"

    @property
    def bus(self) -> Any:  # noqa: ANN401
        return self._bus

    def _import_can(self) -> Any:  # noqa: ANN401
        if self._can_module is not None:
            return self._can_module
        try:
            import can  # noqa: PLC0415  # ty: ignore[import-not-found]
        except ImportError as exc:
            raise TransportError("python-can is not installed") from exc
        self._can_module = can
        return can

    def open(self) -> None:
        if self._open:
            return
        iface = (self.config.interface or "pcan").strip().lower()
        if iface == "gs_usb":
            raise TransportError(LEGACY_GS_USB_MIGRATION_ERROR)
        if not self.config.channel.strip():
            raise TransportError(f"{iface} channel is empty")

        can_mod = self._import_can()
        did_pcan_reset = False
        try:
            if iface == "pcan" and self.config.reset_channel:
                self._reset_pcan_fn(self.config.channel)
                did_pcan_reset = True
            kwargs = _build_python_can_kwargs(self.config, can_mod)
            self._bus = can_mod.Bus(**kwargs)
            self._open = True
        except Exception as exc:
            if did_pcan_reset:
                with contextlib.suppress(Exception):
                    self._reset_pcan_fn(self.config.channel)
            raise TransportError(f"{iface} initialization failed: {exc}") from exc

    def close(self) -> None:
        bus = self._bus
        self._bus = None
        was_open = self._open
        self._open = False
        errors: list[str] = []
        if bus is not None:
            try:
                bus.shutdown()
            except Exception as exc:  # noqa: BLE001
                errors.append(f"shutdown failed: {exc}")
        iface = (self.config.interface or "pcan").strip().lower()
        if was_open and iface == "pcan" and self.config.reset_channel:
            try:
                self._reset_pcan_fn(self.config.channel)
            except Exception as exc:  # noqa: BLE001
                errors.append(f"channel release failed: {exc}")
        if errors:
            raise TransportError("; ".join(errors))

    def is_transient_error(self, error: Exception) -> bool:
        iface = (self.config.interface or "pcan").strip().lower()
        return iface == "pcan" and is_transient_pcan_error(error)

    def recv_frame(self, timeout_s: float = 0.1) -> FrameRecord | None:
        bus = self._bus
        if bus is None:
            raise TransportError("CAN bus is not open")
        timeout_val = max(0.0, float(timeout_s))
        deadline = time.monotonic() + timeout_val
        skipped = 0
        while True:
            rem = 0.0 if timeout_val == 0.0 else max(0.0, deadline - time.monotonic())
            msg = bus.recv(timeout=rem)
            if msg is None:
                return None
            # Non-SocketCAN backends may emit hardware TX echoes with is_rx=False
            # even when receive_own_messages=False. SocketCAN already drops this
            # socket's own TX frames in the kernel (CAN_RAW_RECV_OWN_MSGS=0) and
            # sets MSG_DONTROUTE (is_rx=False) on every frame generated by other
            # local processes, including all vcan traffic.
            if self._skip_non_rx_echoes and getattr(msg, "is_rx", True) is False:
                skipped += 1
                if timeout_val > 0.0:
                    if time.monotonic() >= deadline:
                        return None
                elif skipped >= 64:
                    return None
                continue
            raw_data = msg.data
            data = raw_data if type(raw_data) is bytes else bytes(raw_data)
            return FrameRecord(
                arbitration_id=int(msg.arbitration_id),
                data=data,
                timestamp=float(getattr(msg, "timestamp", 0.0) or 0.0),
                received_monotonic=time.monotonic(),
                is_extended_id=bool(getattr(msg, "is_extended_id", False)),
                is_remote_frame=bool(getattr(msg, "is_remote_frame", False)),
                is_error_frame=bool(getattr(msg, "is_error_frame", False)),
                dlc=getattr(msg, "dlc", len(data)),
            )

    def send_frame(
        self,
        can_id: int,
        data: bytes,
        *,
        is_extended_id: bool = False,
        is_remote_frame: bool = False,
        timeout_s: float = 0.1,
    ) -> None:
        bus = self._bus
        if bus is None:
            raise TransportError("CAN bus is not open")
        if self.config.listen_only:
            raise TransportError("cannot transmit in listen-only mode")
        can_mod = self._import_can()
        msg = can_mod.Message(
            arbitration_id=int(can_id),
            data=bytes(data),
            is_extended_id=bool(is_extended_id),
            is_remote_frame=bool(is_remote_frame),
        )
        bus.send(msg, timeout=timeout_s)


class PythonCanTransport(TransportProvider):
    """Multi-interface CAN TransportProvider backed by ``python-can``."""

    provider_id: str = "python-can"
    display_name: str = "python-can (PCAN / SocketCAN / slcan / Kvaser / Vector / virtual)"
    kind = "can"
    capabilities = TransportCapabilities(
        can_frames=True,
        raw_tx=True,
        listen_only=True,
    )

    def __init__(
        self,
        *,
        can_module: Any = None,  # noqa: ANN401
        reset_pcan_fn: Callable[[str], None] | None = None,
    ) -> None:
        self._can_module = can_module
        self._reset_pcan_fn = reset_pcan_fn

    def supported_interfaces(self) -> tuple[str, ...]:
        return SUPPORTED_PYTHON_CAN_INTERFACES

    def supports_hardware_listen_only(self, interface: str | None = None) -> bool:
        iface = (interface or "pcan").strip().lower()
        return iface in _HARDWARE_LISTEN_ONLY_INTERFACES

    def option_specs(self) -> tuple[TransportOptionSpec, ...]:
        return (
            TransportOptionSpec(
                key="interface",
                label="Backend",
                option_type="choice",
                default="pcan",
                choices=tuple((name, name) for name in SUPPORTED_PYTHON_CAN_INTERFACES),
                description="python-can hardware backend driver",
            ),
            TransportOptionSpec(
                key="channel",
                label="Channel",
                option_type="text",
                default="PCAN_USBBUS1",
                placeholder="PCAN_USBBUS1 / can0 / COM3 / vcan0",
                description="Hardware channel identifier",
            ),
            TransportOptionSpec(
                key="bitrate",
                label="Bitrate",
                option_type="choice",
                default=DEFAULT_BITRATE,
                choices=(
                    ("500 kbit/s (Standard)", 500_000),
                    ("250 kbit/s", 250_000),
                    ("125 kbit/s", 125_000),
                    ("1000 kbit/s", 1_000_000),
                ),
                description="CAN bus bit rate",
            ),
        )

    def is_available(self) -> tuple[bool, str]:
        if self._can_module is not None:
            return True, "python-can (injected)"
        try:
            import can  # noqa: PLC0415  # ty: ignore[import-not-found]

            ver = getattr(can, "__version__", "")
            return True, f"python-can {ver}".strip()
        except ImportError:
            return False, "python-can is not installed"

    def _discover_python_can_configs(
        self, add_fn: Callable[[str, str, str, dict[str, Any] | None], None]
    ) -> None:
        can_mod = self._can_module
        if can_mod is None:
            try:
                import can as can_mod  # noqa: PLC0415  # ty: ignore[import-not-found]
            except ImportError:
                can_mod = None
        if can_mod is None or not hasattr(can_mod, "detect_available_configs"):
            return
        # Probe safe local backends; skip slow or crash-prone vendor DLLs when absent.
        probe_ifaces = [
            iface
            for iface in ("pcan", "socketcan", "kvaser", "vector")
            if not (iface == "socketcan" and sys.platform != "linux")
        ]
        for iface in probe_ifaces:
            cfgs: Any = None
            with contextlib.suppress(Exception):
                cfgs = can_mod.detect_available_configs(interfaces=[iface])
            for cfg in cfgs or ():
                ch = str(cfg.get("channel", "")).strip()
                if ch:
                    add_fn(iface, ch, f"{iface}: {ch}", dict(cfg))

    def discover(self) -> list[DiscoveredDevice]:
        found: list[DiscoveredDevice] = []
        seen: set[tuple[str, str]] = set()

        def _add(iface: str, ch: str, label: str, details: dict[str, Any] | None = None) -> None:
            key = (iface.lower(), ch)
            if key in seen:
                return
            seen.add(key)
            found.append(
                DiscoveredDevice(
                    provider_id=self.provider_id,
                    interface=iface.lower(),
                    channel=ch,
                    label=label,
                    protocol_hint="can",
                    details=dict(details or {}),
                )
            )

        self._discover_python_can_configs(_add)

        if sys.platform == "linux":
            net_dir = Path("/sys/class/net")
            if net_dir.is_dir():
                for item in sorted(net_dir.iterdir()):
                    if item.name.startswith(("can", "vcan", "slcan")):
                        _add("socketcan", item.name, f"socketcan: {item.name}", None)

        # Expose virtual loopback bus for offline testing without fabricating absent PCAN channels.
        _add("virtual", "vcan0", "virtual: vcan0 (loopback)", None)
        return found

    def open(self, config: TransportConfig) -> PythonCanConnection:
        iface = (config.interface or "pcan").strip().lower()
        ch = config.channel.strip() or _INTERFACE_DEFAULT_CHANNELS.get(iface, "PCAN_USBBUS1")
        normalized = TransportConfig(
            provider_id=self.provider_id,
            interface=iface,
            channel=ch,
            bitrate=int(config.bitrate or DEFAULT_BITRATE),
            listen_only=bool(config.listen_only),
            reset_channel=bool(config.reset_channel),
            protocol=config.protocol or "can",
            options=dict(config.options),
        )
        conn = PythonCanConnection(
            normalized,
            can_module=self._can_module,
            reset_pcan_fn=self._reset_pcan_fn,
        )
        conn.open()
        return conn
