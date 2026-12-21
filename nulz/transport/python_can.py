"""python-can multi-interface CAN TransportProvider (PCAN, SocketCAN, slcan, gs_usb, Kvaser, Vector, virtual)."""

from __future__ import annotations

from pathlib import Path
import sys
import time
from typing import Any, Callable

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

SUPPORTED_PYTHON_CAN_INTERFACES: tuple[str, ...] = (
    "pcan",
    "socketcan",
    "slcan",
    "gs_usb",
    "kvaser",
    "vector",
    "virtual",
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

_INTERFACE_DEFAULT_CHANNELS: dict[str, str] = {
    "pcan": "PCAN_USBBUS1",
    "socketcan": "can0",
    "slcan": "COM3" if sys.platform == "win32" else ("/dev/cu.usbmodem0" if sys.platform == "darwin" else "/dev/ttyACM0"),
    "gs_usb": "0",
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
    from can.interfaces.pcan.basic import PCANBasic, PCAN_CHANNEL_NAMES

    normalized = channel.strip().upper()
    try:
        handle = PCAN_CHANNEL_NAMES[normalized]
    except KeyError as error:
        raise ValueError(f"unknown PCAN channel: {channel}") from error
    PCANBasic().Uninitialize(handle)


def ensure_pyusb_libusb_backend() -> bool:
    """Wire bundled ``libusb_package`` into ``pyusb``'s ``libusb1`` backend when installed."""
    from nulz.transport.gs_usb_helpers import ensure_pyusb_libusb_backend as _ensure

    return _ensure()


def patch_gs_usb_macos_start() -> bool:
    """Avoid ``libusb_reset_device()`` in ``gs_usb.GsUsb.start()`` on macOS."""
    from nulz.transport.gs_usb_helpers import patch_gs_usb_macos_start as _patch

    return _patch()


def patch_gs_usb_recv_timeout() -> bool:
    """Prevent sub-millisecond timeouts from rounding to 0 (infinite block) in ``GsUsbBus``."""
    from nulz.transport.gs_usb_helpers import patch_gs_usb_recv_timeout as _patch

    return _patch()


def patch_gs_usb_batch_rx() -> bool:
    """Enable adaptive Bulk IN frame coalescing when advertised by ``gs_usb`` firmware."""
    from nulz.transport.gs_usb_helpers import patch_gs_usb_batch_rx as _patch

    return _patch()


_HARDWARE_LISTEN_ONLY_INTERFACES: frozenset[str] = frozenset(
    {"pcan", "kvaser", "slcan", "vector", "virtual"}
)


def _normalize_channel_for_interface(interface: str, channel: str) -> Any:
    cleaned = channel.strip()
    if interface in ("gs_usb", "kvaser", "vector"):
        try:
            return int(cleaned, 0)
        except ValueError:
            return cleaned
    return cleaned


def format_gs_usb_label(product: str, channel: str) -> str:
    """Format a human-readable gs_usb display name while keeping bus:addr visible."""
    ch = str(channel or "").strip()
    prod = str(product or "").strip()
    if not prod:
        return ch
    if not ch or ch in prod:
        return prod
    return f"{prod} ({ch})"


def resolve_channel_display_name(interface: str, channel: str) -> str:
    """Resolve a friendly display label for ``gs_usb`` channels (e.g. ``canable F072 gs_usb (128:5)``)."""
    ch = str(channel or "").strip()
    if not ch or (interface or "").strip().lower() != "gs_usb":
        return ch
    try:
        ensure_pyusb_libusb_backend()
        from nulz.transport.gs_usb_helpers import find_gs_usb_devices
        import usb.util

        for idx, dev in enumerate(find_gs_usb_devices()):
            try:
                bus_val = getattr(dev, "bus", None)
                addr_val = getattr(dev, "address", None)
                dev_ch = (
                    f"{int(bus_val)}:{int(addr_val)}"
                    if bus_val is not None and addr_val is not None
                    else str(idx)
                )
                if dev_ch != ch and str(idx) != ch:
                    continue
                prod = ""
                prev_timeout = getattr(dev, "default_timeout", None)
                try:
                    if prev_timeout is not None:
                        dev.default_timeout = min(int(prev_timeout), 200)
                    prod = str(getattr(dev, "product", "") or "").strip()
                except Exception:
                    prod = ""
                finally:
                    if prev_timeout is not None:
                        try:
                            dev.default_timeout = prev_timeout
                        except Exception:
                            pass
                if prod:
                    return format_gs_usb_label(prod, ch)
            finally:
                try:
                    usb.util.dispose_resources(dev)
                except Exception:
                    pass
    except Exception:
        pass
    return ch


def _build_python_can_kwargs(config: TransportConfig, can_module: Any) -> dict[str, Any]:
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
    elif iface == "slcan":
        kwargs["bitrate"] = int(config.bitrate)
        kwargs["listen_only"] = bool(config.listen_only)
        tty_baud = config.option("tty_baudrate")
        if tty_baud is not None:
            kwargs["tty_baudrate"] = int(tty_baud)
    elif iface == "gs_usb":
        kwargs["bitrate"] = int(config.bitrate)
        bus_idx = config.option("bus")
        addr_idx = config.option("address")
        if bus_idx is None and addr_idx is None and isinstance(channel, str) and ":" in channel:
            parts = channel.split(":", 1)
            try:
                bus_idx = int(parts[0].strip(), 0)
                addr_idx = int(parts[1].strip(), 0)
            except ValueError:
                bus_idx = None
                addr_idx = None
            else:
                kwargs["channel"] = 0
        if bus_idx is not None:
            kwargs["bus"] = int(bus_idx)
        if addr_idx is not None:
            kwargs["address"] = int(addr_idx)
    elif iface == "kvaser":
        kwargs["bitrate"] = int(config.bitrate)
        # python-can KvaserBus uses driver_mode (False=DRIVER_MODE_SILENT, True=DRIVER_MODE_NORMAL).
        kwargs["driver_mode"] = not bool(config.listen_only)
    elif iface == "vector":
        kwargs["bitrate"] = int(config.bitrate)
        kwargs["listen_only"] = bool(config.listen_only)
        app_name = config.option("app_name")
        if app_name:
            kwargs["app_name"] = str(app_name)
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
        can_module: Any = None,
        reset_pcan_fn: Callable[[str], None] | None = None,
    ) -> None:
        super().__init__(config)
        self._can_module = can_module
        self._reset_pcan_fn = reset_pcan_fn or reset_pcan_channel
        self._bus: Any = None

    @property
    def bus(self) -> Any:
        return self._bus

    def _import_can(self) -> Any:
        if self._can_module is not None:
            return self._can_module
        try:
            import can
        except ImportError as exc:
            raise TransportError("python-can is not installed") from exc
        self._can_module = can
        return can

    def open(self) -> None:
        if self._open:
            return
        can_mod = self._import_can()
        iface = (self.config.interface or "pcan").strip().lower()
        if not self.config.channel.strip():
            raise TransportError(f"{iface} channel is empty")
        did_pcan_reset = False
        try:
            if iface == "pcan" and self.config.reset_channel:
                self._reset_pcan_fn(self.config.channel)
                did_pcan_reset = True
            elif iface == "gs_usb":
                ensure_pyusb_libusb_backend()
                patch_gs_usb_macos_start()
                patch_gs_usb_batch_rx()
                patch_gs_usb_recv_timeout()
            kwargs = _build_python_can_kwargs(self.config, can_mod)
            self._bus = can_mod.Bus(**kwargs)
            self._open = True
        except Exception as exc:
            if did_pcan_reset:
                try:
                    self._reset_pcan_fn(self.config.channel)
                except Exception:
                    pass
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
            except Exception as exc:
                errors.append(f"shutdown failed: {exc}")
            if (self.config.interface or "").strip().lower() == "gs_usb":
                gs_dev = getattr(getattr(bus, "gs_usb", None), "gs_usb", None)
                if gs_dev is not None:
                    try:
                        import usb.util

                        usb.util.dispose_resources(gs_dev)
                    except Exception:
                        pass
        iface = (self.config.interface or "pcan").strip().lower()
        if was_open and iface == "pcan" and self.config.reset_channel:
            try:
                self._reset_pcan_fn(self.config.channel)
            except Exception as exc:
                errors.append(f"channel release failed: {exc}")
        if errors:
            raise TransportError("; ".join(errors))

    @property
    def supports_nonblocking_burst_drain(self) -> bool:
        # gs_usb is a synchronous libusb Bulk IN transport with no OS ring buffer;
        # calling recv(0.0) triggers a 1 ms USB transfer that cancels mid-flight on
        # VirtualHere/USB boundaries and eats live CAN frames.
        return (self.config.interface or "").strip().lower() != "gs_usb"

    def is_transient_error(self, error: Exception) -> bool:
        iface = (self.config.interface or "pcan").strip().lower()
        return iface == "pcan" and is_transient_pcan_error(error)

    def recv_frame(self, timeout_s: float = 0.1) -> FrameRecord | None:
        bus = self._bus
        if bus is None:
            raise TransportError("CAN bus is not open")
        iface = (self.config.interface or "pcan").strip().lower()
        timeout_val = max(0.0, float(timeout_s))
        deadline = time.monotonic() + timeout_val
        skipped = 0
        while True:
            if timeout_val == 0.0:
                rem = 0.0
            else:
                rem = max(0.0, deadline - time.monotonic())
                if iface == "gs_usb":
                    rem = max(0.02, rem)
            msg = bus.recv(timeout=rem)
            if msg is None:
                return None
            # Some backends (notably gs_usb) emit hardware TX echoes with is_rx=False
            # even when receive_own_messages=False.
            if getattr(msg, "is_rx", True) is False:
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
    display_name: str = "python-can (PCAN / SocketCAN / slcan / gs_usb / Kvaser / Vector / virtual)"
    kind = "can"
    capabilities = TransportCapabilities(
        can_frames=True,
        raw_tx=True,
        listen_only=True,
    )

    def __init__(
        self,
        *,
        can_module: Any = None,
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
            import can

            ver = getattr(can, "__version__", "")
            return True, f"python-can {ver}".strip()
        except ImportError:
            return False, "python-can is not installed"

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

        can_mod = self._can_module
        if can_mod is None:
            try:
                import can as can_mod
            except ImportError:
                can_mod = None

        if can_mod is not None and hasattr(can_mod, "detect_available_configs"):
            # Probe safe local backends; skip slow or crash-prone vendor DLLs when absent.
            probe_ifaces = [
                iface for iface in ("pcan", "socketcan", "gs_usb", "kvaser", "vector")
                if not (iface == "socketcan" and sys.platform != "linux")
            ]
            for iface in probe_ifaces:
                if iface == "gs_usb" and self._can_module is None:
                    ensure_pyusb_libusb_backend()
                try:
                    cfgs = can_mod.detect_available_configs(interfaces=[iface])
                except Exception:
                    continue
                for cfg in cfgs or ():
                    raw_ch = cfg.get("channel", "")
                    ch = str(raw_ch).strip()
                    label_suffix = ch
                    if iface == "gs_usb":
                        bus_val = cfg.get("bus")
                        addr_val = cfg.get("address")
                        idx_val = cfg.get("index")
                        try:
                            int(ch, 0)
                        except ValueError:
                            if bus_val is not None and addr_val is not None:
                                ch = f"{int(bus_val)}:{int(addr_val)}"
                                label_suffix = f"{raw_ch} ({ch})" if raw_ch else ch
                            elif idx_val is not None:
                                ch = str(int(idx_val))
                    if ch:
                        _add(iface, ch, f"{iface}: {label_suffix}", details=dict(cfg))

        # Direct pyusb/libusb_package discovery for gs_usb / candleLight adapters
        # (python-can 4.6's detect_available_configs does not always enumerate gs_usb).
        # Skip when a mock can_module is injected so unit tests never touch host USB.
        if self._can_module is None and not any(d.interface == "gs_usb" for d in found):
            try:
                from nulz.transport.gs_usb_helpers import find_gs_usb_devices
                import usb.util

                for idx, dev in enumerate(find_gs_usb_devices()):
                    try:
                        bus_val = getattr(dev, "bus", None)
                        addr_val = getattr(dev, "address", None)
                        prod = ""
                        prev_timeout = getattr(dev, "default_timeout", None)
                        try:
                            if prev_timeout is not None:
                                dev.default_timeout = min(int(prev_timeout), 200)
                            prod = str(getattr(dev, "product", "") or "").strip()
                        except Exception:
                            prod = ""
                        finally:
                            if prev_timeout is not None:
                                try:
                                    dev.default_timeout = prev_timeout
                                except Exception:
                                    pass
                        ch = (
                            f"{int(bus_val)}:{int(addr_val)}"
                            if bus_val is not None and addr_val is not None
                            else str(idx)
                        )
                        label = f"gs_usb: {format_gs_usb_label(prod, ch)}"
                        _add(
                            "gs_usb",
                            ch,
                            label,
                            details={
                                "interface": "gs_usb",
                                "bus": bus_val,
                                "address": addr_val,
                                "index": idx,
                                "product": prod,
                            },
                        )
                    finally:
                        try:
                            usb.util.dispose_resources(dev)
                        except Exception:
                            pass
            except Exception:
                pass

        # Linux sysfs SocketCAN discovery fallback (can*, vcan*, slcan*).
        if sys.platform == "linux":
            net_dir = Path("/sys/class/net")
            if net_dir.is_dir():
                for item in sorted(net_dir.iterdir()):
                    name = item.name
                    if name.startswith(("can", "vcan", "slcan")):
                        _add("socketcan", name, f"socketcan: {name}")

        # Expose virtual loopback bus for offline testing without fabricating absent PCAN channels.
        _add("virtual", "vcan0", "virtual: vcan0 (loopback)")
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
