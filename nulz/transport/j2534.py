"""SAE J2534-1 (04.04) PassThru TransportProvider (OpenPort 2.0, SM2PRO, Mongoose, etc.).

Supports Windows PassThru registry discovery (``PassThruSupport.04.04`` and
``WOW6432Node\\PassThruSupport.04.04``), raw CAN (``CAN``), hardware ISO-TP
(``ISO15765``), and K-Line (``ISO9141`` / ``ISO14230``), with full dependency
injection for deterministic cross-platform unit testing.
"""

from __future__ import annotations

import ctypes
from dataclasses import dataclass, field
from pathlib import Path
import struct
import sys
import time
from typing import Any, Callable, Mapping

from tools.can_dashboard.model import DEFAULT_BITRATE, FrameRecord
from tools.can_dashboard.transport.base import (
    DiscoveredDevice,
    TransportCapabilities,
    TransportConfig,
    TransportConnection,
    TransportError,
    TransportOptionSpec,
    TransportProvider,
)

# SAE J2534-1 Protocol IDs
J2534_PROTOCOL_J1850VPW = 1
J2534_PROTOCOL_J1850PWM = 2
J2534_PROTOCOL_ISO9141 = 3
J2534_PROTOCOL_ISO14230 = 4
J2534_PROTOCOL_CAN = 5
J2534_PROTOCOL_ISO15765 = 6

J2534_PROTOCOL_NAMES: dict[str, int] = {
    "iso9141": J2534_PROTOCOL_ISO9141,
    "kline": J2534_PROTOCOL_ISO9141,
    "iso14230": J2534_PROTOCOL_ISO14230,
    "kwp2000": J2534_PROTOCOL_ISO14230,
    "can": J2534_PROTOCOL_CAN,
    "iso15765": J2534_PROTOCOL_ISO15765,
}

# Connect / TX / RX Flags
J2534_CAN_29BIT_ID = 0x00000100
J2534_ISO9141_NO_CHECKSUM = 0x00000200
J2534_ISO15765_FRAME_PAD = 0x00000040
J2534_ISO15765_ADDR_TYPE = 0x00000080
J2534_TX_MSG_TYPE = 0x00000001
J2534_START_OF_MESSAGE = 0x00000002
J2534_TX_INDICATION = 0x00000008
J2534_RX_IGNORE_MASK = J2534_TX_MSG_TYPE | J2534_START_OF_MESSAGE | J2534_TX_INDICATION
J2534_KLINE_DEFAULT_BAUDRATE = 10_400

# Filter types
J2534_PASS_FILTER = 0x00000001
J2534_BLOCK_FILTER = 0x00000002
J2534_FLOW_CONTROL_FILTER = 0x00000003

# IOCTL IDs
J2534_IOCTL_GET_CONFIG = 0x01
J2534_IOCTL_SET_CONFIG = 0x02
J2534_IOCTL_READ_VBATT = 0x03
J2534_IOCTL_FIVE_BAUD_INIT = 0x04
J2534_IOCTL_FAST_INIT = 0x05
J2534_IOCTL_CLEAR_TX_BUFFER = 0x07
J2534_IOCTL_CLEAR_RX_BUFFER = 0x08
J2534_IOCTL_CLEAR_MSG_FILTERS = 0x0A

# Config parameter IDs
J2534_CFG_DATA_RATE = 0x01
J2534_CFG_LOOPBACK = 0x03
J2534_CFG_P1_MAX = 0x07
J2534_CFG_P3_MIN = 0x0A
J2534_CFG_P4_MIN = 0x0C

# Return status codes
J2534_STATUS_NOERROR = 0x00
J2534_ERR_NOT_SUPPORTED = 0x01
J2534_ERR_INVALID_CHANNEL_ID = 0x02
J2534_ERR_INVALID_PROTOCOL_ID = 0x03
J2534_ERR_NULL_PARAMETER = 0x04
J2534_ERR_INVALID_IOCTL_VALUE = 0x05
J2534_ERR_INVALID_FLAGS = 0x06
J2534_ERR_FAILED = 0x07
J2534_ERR_DEVICE_NOT_CONNECTED = 0x08
J2534_ERR_TIMEOUT = 0x09
J2534_ERR_INVALID_MSG = 0x0A
J2534_ERR_INVALID_TIME_INTERVAL = 0x0B
J2534_ERR_EXCEEDED_LIMIT = 0x0C
J2534_ERR_INVALID_MSG_ID = 0x0D
J2534_ERR_DEVICE_IN_USE = 0x0E
J2534_ERR_INVALID_IOCTL_ID = 0x0F
J2534_ERR_BUFFER_EMPTY = 0x10
J2534_ERR_BUFFER_FULL = 0x11
J2534_ERR_BUFFER_OVERFLOW = 0x12
J2534_ERR_PIN_INVALID = 0x13
J2534_ERR_CHANNEL_IN_USE = 0x14
J2534_ERR_MSG_PROTOCOL_ID = 0x15
J2534_ERR_INVALID_FILTER_ID = 0x16
J2534_ERR_NO_FLOW_CONTROL = 0x17

J2534_ERROR_NAMES: dict[int, str] = {
    J2534_STATUS_NOERROR: "STATUS_NOERROR",
    J2534_ERR_NOT_SUPPORTED: "ERR_NOT_SUPPORTED",
    J2534_ERR_INVALID_CHANNEL_ID: "ERR_INVALID_CHANNEL_ID",
    J2534_ERR_INVALID_PROTOCOL_ID: "ERR_INVALID_PROTOCOL_ID",
    J2534_ERR_NULL_PARAMETER: "ERR_NULL_PARAMETER",
    J2534_ERR_INVALID_IOCTL_VALUE: "ERR_INVALID_IOCTL_VALUE",
    J2534_ERR_INVALID_FLAGS: "ERR_INVALID_FLAGS",
    J2534_ERR_FAILED: "ERR_FAILED",
    J2534_ERR_DEVICE_NOT_CONNECTED: "ERR_DEVICE_NOT_CONNECTED",
    J2534_ERR_TIMEOUT: "ERR_TIMEOUT",
    J2534_ERR_INVALID_MSG: "ERR_INVALID_MSG",
    J2534_ERR_INVALID_TIME_INTERVAL: "ERR_INVALID_TIME_INTERVAL",
    J2534_ERR_EXCEEDED_LIMIT: "ERR_EXCEEDED_LIMIT",
    J2534_ERR_INVALID_MSG_ID: "ERR_INVALID_MSG_ID",
    J2534_ERR_DEVICE_IN_USE: "ERR_DEVICE_IN_USE",
    J2534_ERR_INVALID_IOCTL_ID: "ERR_INVALID_IOCTL_ID",
    J2534_ERR_BUFFER_EMPTY: "ERR_BUFFER_EMPTY",
    J2534_ERR_BUFFER_FULL: "ERR_BUFFER_FULL",
    J2534_ERR_BUFFER_OVERFLOW: "ERR_BUFFER_OVERFLOW",
    J2534_ERR_PIN_INVALID: "ERR_PIN_INVALID",
    J2534_ERR_CHANNEL_IN_USE: "ERR_CHANNEL_IN_USE",
    J2534_ERR_MSG_PROTOCOL_ID: "ERR_MSG_PROTOCOL_ID",
    J2534_ERR_INVALID_FILTER_ID: "ERR_INVALID_FILTER_ID",
    J2534_ERR_NO_FLOW_CONTROL: "ERR_NO_FLOW_CONTROL",
}

PASSTHRU_REGISTRY_ROOTS: tuple[str, ...] = (
    r"SOFTWARE\PassThruSupport.04.04",
    r"SOFTWARE\WOW6432Node\PassThruSupport.04.04",
)


class J2534Error(TransportError):
    """Error raised when a PassThru DLL call returns a non-zero J2534 status."""

    def __init__(self, call_name: str, status: int, detail: str = "") -> None:
        code_name = J2534_ERROR_NAMES.get(status, f"0x{status:02X}")
        msg = f"{call_name} failed: {code_name} ({status})"
        if detail:
            msg = f"{msg} - {detail}"
        super().__init__(msg)
        self.call_name = call_name
        self.status = status
        self.code_name = code_name


# C structures per SAE J2534-1 (04.04) specification
class PASSTHRU_MSG(ctypes.Structure):
    _fields_ = [
        ("ProtocolID", ctypes.c_uint32),
        ("RxStatus", ctypes.c_uint32),
        ("TxFlags", ctypes.c_uint32),
        ("Timestamp", ctypes.c_uint32),
        ("DataSize", ctypes.c_uint32),
        ("ExtraDataIndex", ctypes.c_uint32),
        ("Data", ctypes.c_ubyte * 4128),
    ]


class SCONFIG(ctypes.Structure):
    _fields_ = [
        ("Parameter", ctypes.c_uint32),
        ("Value", ctypes.c_uint32),
    ]


class SCONFIG_LIST(ctypes.Structure):
    _fields_ = [
        ("NumOfParams", ctypes.c_uint32),
        ("ConfigPtr", ctypes.POINTER(SCONFIG)),
    ]


class SBYTE_ARRAY(ctypes.Structure):
    _fields_ = [
        ("NumOfBytes", ctypes.c_uint32),
        ("BytePtr", ctypes.POINTER(ctypes.c_ubyte)),
    ]


@dataclass(frozen=True)
class J2534DeviceInfo:
    """Descriptor for one J2534 PassThru adapter registered on Windows."""

    name: str
    vendor: str
    function_library: str
    protocols: tuple[str, ...] = ()
    registry_key: str = ""


def _parse_registry_entry(
    subkey_name: str, values: Mapping[str, Any], root: str
) -> J2534DeviceInfo | None:
    lib = str(values.get("FunctionLibrary") or "").strip()
    if not lib:
        return None
    name = str(values.get("Name") or subkey_name).strip() or subkey_name
    vendor = str(values.get("Vendor") or "").strip()
    protocols: list[str] = []
    for proto_key, proto_label in (
        ("CAN", "can"),
        ("ISO15765", "iso15765"),
        ("ISO9141", "iso9141"),
        ("ISO14230", "iso14230"),
        ("J1850VPW", "j1850vpw"),
        ("J1850PWM", "j1850pwm"),
    ):
        raw_flag = values.get(proto_key, 0)
        try:
            if int(raw_flag) != 0:
                protocols.append(proto_label)
        except (TypeError, ValueError):
            pass
    return J2534DeviceInfo(
        name=name,
        vendor=vendor,
        function_library=lib,
        protocols=tuple(protocols),
        registry_key=f"{root}\\{subkey_name}",
    )


def _process_bitness() -> int:
    return struct.calcsize("P") * 8


def read_pe_bitness(dll_path: str) -> int | None:
    """Inspect a Windows PE header and return 32 or 64, or None if unavailable."""
    try:
        path = Path(dll_path)
        if not path.is_file():
            return None
        with path.open("rb") as fh:
            dos = fh.read(64)
            if len(dos) < 64 or dos[:2] != b"MZ":
                return None
            pe_offset = struct.unpack_from("<I", dos, 0x3C)[0]
            fh.seek(pe_offset)
            sig_and_hdr = fh.read(6)
            if len(sig_and_hdr) < 6 or sig_and_hdr[:4] != b"PE\x00\x00":
                return None
            machine = struct.unpack_from("<H", sig_and_hdr, 4)[0]
            if machine == 0x014C:  # IMAGE_FILE_MACHINE_I386
                return 32
            if machine in (0x8664, 0xAA64):  # AMD64 / ARM64
                return 64
    except OSError:
        return None
    return None


def _parse_int_option(value: Any, default: int) -> int:
    if value is None:
        return default
    if isinstance(value, str):
        return int(value.strip(), 0)
    return int(value)


def _resolve_j2534_protocol(interface: str | None, protocol: str | None) -> str:
    iface_key = (interface or "").strip().lower()
    proto_raw = (protocol or "").strip().lower()
    if iface_key in ("j2534", "passthru"):
        iface_key = ""
    if proto_raw in ("j2534", "passthru"):
        proto_raw = ""
    if proto_raw in J2534_PROTOCOL_NAMES and proto_raw != "can" and iface_key in ("", "can"):
        return proto_raw
    if iface_key in J2534_PROTOCOL_NAMES:
        return iface_key
    if not iface_key and proto_raw in J2534_PROTOCOL_NAMES:
        return proto_raw
    return iface_key or proto_raw or "can"


def _read_windows_passthru_registry() -> list[tuple[str, str, dict[str, Any]]]:
    """Enumerate PassThruSupport.04.04 subkeys matching the current Python architecture."""
    if sys.platform != "win32":
        return []
    try:
        import winreg
    except ImportError:
        return []
    # Only query the registry view matching the current process bitness so 32-bit
    # WOW6432Node DLLs are not offered to a 64-bit Python process (where WinDLL fails).
    roots = (PASSTHRU_REGISTRY_ROOTS[0],)
    entries: list[tuple[str, str, dict[str, Any]]] = []
    for root in roots:
        try:
            root_key = winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, root)
        except OSError:
            continue
        with root_key:
            idx = 0
            while True:
                try:
                    sub_name = winreg.EnumKey(root_key, idx)
                except OSError:
                    break
                idx += 1
                try:
                    with winreg.OpenKey(root_key, sub_name) as sub_key:
                        vals: dict[str, Any] = {}
                        v_idx = 0
                        while True:
                            try:
                                v_name, v_data, _v_type = winreg.EnumValue(sub_key, v_idx)
                            except OSError:
                                break
                            v_idx += 1
                            vals[str(v_name)] = v_data
                        entries.append((root, sub_name, vals))
                except OSError:
                    continue
    return entries


def discover_j2534_devices(
    *,
    registry_reader: Callable[[], list[tuple[str, str, Mapping[str, Any]]]] | None = None,
    check_bitness: bool = True,
) -> list[J2534DeviceInfo]:
    """Discover installed SAE J2534-1 (04.04) PassThru drivers from the Windows registry."""
    reader = registry_reader or _read_windows_passthru_registry
    proc_bits = _process_bitness()
    devices: list[J2534DeviceInfo] = []
    seen_libs: set[tuple[str, str]] = set()
    for root, sub_name, values in reader():
        info = _parse_registry_entry(sub_name, values, root)
        if info is None:
            continue
        if check_bitness:
            dll_bits = read_pe_bitness(info.function_library)
            if dll_bits is not None and dll_bits != proc_bits:
                continue
        dedup_key = (info.name.lower(), info.function_library.lower())
        if dedup_key in seen_libs:
            continue
        seen_libs.add(dedup_key)
        devices.append(info)
    return devices


class _CtypesJ2534Api:
    """Thin ctypes adapter around a loaded Windows PassThru DLL."""

    def __init__(self, dll_path: str) -> None:
        dll_bits = read_pe_bitness(dll_path)
        proc_bits = _process_bitness()
        if dll_bits is not None and dll_bits != proc_bits:
            raise TransportError(
                f"J2534 DLL {dll_path!r} is {dll_bits}-bit, incompatible with {proc_bits}-bit Python"
            )
        if sys.platform == "win32":
            lib = ctypes.WinDLL(dll_path)  # type: ignore[attr-defined]
        else:
            lib = ctypes.CDLL(dll_path)
        self._lib = lib

    def PassThruOpen(self, name_ptr: Any, device_id_ptr: Any) -> int:
        return int(self._lib.PassThruOpen(name_ptr, device_id_ptr))

    def PassThruClose(self, device_id: int) -> int:
        return int(self._lib.PassThruClose(ctypes.c_uint32(device_id)))

    def PassThruConnect(
        self,
        device_id: int,
        protocol_id: int,
        flags: int,
        baudrate: int,
        channel_id_ptr: Any,
    ) -> int:
        return int(
            self._lib.PassThruConnect(
                ctypes.c_uint32(device_id),
                ctypes.c_uint32(protocol_id),
                ctypes.c_uint32(flags),
                ctypes.c_uint32(baudrate),
                channel_id_ptr,
            )
        )

    def PassThruDisconnect(self, channel_id: int) -> int:
        return int(self._lib.PassThruDisconnect(ctypes.c_uint32(channel_id)))

    def PassThruReadMsgs(
        self, channel_id: int, msgs_ptr: Any, num_msgs_ptr: Any, timeout_ms: int
    ) -> int:
        return int(
            self._lib.PassThruReadMsgs(
                ctypes.c_uint32(channel_id),
                msgs_ptr,
                num_msgs_ptr,
                ctypes.c_uint32(timeout_ms),
            )
        )

    def PassThruWriteMsgs(
        self, channel_id: int, msgs_ptr: Any, num_msgs_ptr: Any, timeout_ms: int
    ) -> int:
        return int(
            self._lib.PassThruWriteMsgs(
                ctypes.c_uint32(channel_id),
                msgs_ptr,
                num_msgs_ptr,
                ctypes.c_uint32(timeout_ms),
            )
        )

    def PassThruStartMsgFilter(
        self,
        channel_id: int,
        filter_type: int,
        mask_msg_ptr: Any,
        pattern_msg_ptr: Any,
        flow_control_msg_ptr: Any,
        filter_id_ptr: Any,
    ) -> int:
        return int(
            self._lib.PassThruStartMsgFilter(
                ctypes.c_uint32(channel_id),
                ctypes.c_uint32(filter_type),
                mask_msg_ptr,
                pattern_msg_ptr,
                flow_control_msg_ptr,
                filter_id_ptr,
            )
        )

    def PassThruStopMsgFilter(self, channel_id: int, filter_id: int) -> int:
        return int(
            self._lib.PassThruStopMsgFilter(
                ctypes.c_uint32(channel_id),
                ctypes.c_uint32(filter_id),
            )
        )

    def PassThruIoctl(
        self, channel_id: int, ioctl_id: int, input_ptr: Any, output_ptr: Any
    ) -> int:
        return int(
            self._lib.PassThruIoctl(
                ctypes.c_uint32(channel_id),
                ctypes.c_uint32(ioctl_id),
                input_ptr,
                output_ptr,
            )
        )

    def PassThruGetLastError(self, err_buf: Any) -> int:
        fn = getattr(self._lib, "PassThruGetLastError", None)
        if fn is None:
            return J2534_STATUS_NOERROR
        return int(fn(err_buf))


def _make_passthru_msg(
    protocol_id: int,
    data: bytes,
    *,
    tx_flags: int = 0,
    rx_status: int = 0,
) -> PASSTHRU_MSG:
    if len(data) > 4128:
        raise TransportError(f"J2534 message length {len(data)} exceeds 4128 bytes")
    msg = PASSTHRU_MSG()
    msg.ProtocolID = int(protocol_id)
    msg.RxStatus = int(rx_status)
    msg.TxFlags = int(tx_flags)
    msg.DataSize = len(data)
    msg.ExtraDataIndex = 0
    for idx, b in enumerate(data):
        msg.Data[idx] = b
    return msg


def _extract_msg_bytes(msg: PASSTHRU_MSG) -> bytes:
    size = min(int(msg.DataSize), 4128)
    return bytes(msg.Data[:size])


class J2534Connection(TransportConnection):
    """Active SAE J2534-1 PassThru connection supporting CAN, ISO15765, and ISO9141/K-Line."""

    def __init__(
        self,
        config: TransportConfig,
        *,
        dll_loader: Callable[[str], Any] | None = None,
    ) -> None:
        super().__init__(config)
        self._dll_loader = dll_loader or _CtypesJ2534Api
        self._api: Any = None
        self._device_id: int | None = None
        self._channel_id: int | None = None
        self._protocol_id: int = J2534_PROTOCOL_CAN
        self._filter_ids: list[int] = []
        self._isotp_fc_pairs: set[tuple[int, int, bool]] = set()
        self._kline_rx_buf = bytearray()

    @property
    def protocol_id(self) -> int:
        return self._protocol_id

    @property
    def device_id(self) -> int | None:
        return self._device_id

    @property
    def channel_id(self) -> int | None:
        return self._channel_id

    @property
    def has_hardware_checksum(self) -> bool:
        """Return True when J2534 DLL appends/validates ISO 9141/14230 checksums automatically."""
        if self._protocol_id not in (J2534_PROTOCOL_ISO9141, J2534_PROTOCOL_ISO14230):
            return False
        return not bool(self.config.option("no_checksum", False))

    def _last_error_text(self) -> str:
        if self._api is None or not hasattr(self._api, "PassThruGetLastError"):
            return ""
        try:
            buf = ctypes.create_string_buffer(80)
            if self._api.PassThruGetLastError(buf) == J2534_STATUS_NOERROR:
                return buf.value.decode("latin1", errors="replace").strip()
        except Exception:
            pass
        return ""

    def _check(self, call_name: str, status: int) -> None:
        if status != J2534_STATUS_NOERROR:
            raise J2534Error(call_name, status, self._last_error_text())

    def open(self) -> None:
        if self._open:
            return
        dll_path = str(self.config.option("dll_path") or self.config.channel).strip()
        if not dll_path:
            raise TransportError("J2534 DLL path (channel) is empty")

        proto_key = _resolve_j2534_protocol(self.config.interface, self.config.protocol)
        if proto_key not in J2534_PROTOCOL_NAMES:
            raise TransportError(f"unsupported J2534 protocol: {proto_key!r}")
        self._protocol_id = J2534_PROTOCOL_NAMES[proto_key]
        if self._protocol_id == J2534_PROTOCOL_ISO15765 and self.config.listen_only:
            raise TransportError(
                "J2534 ISO15765 cannot open in listen-only mode (hardware installs TX Flow Control filter)"
            )

        try:
            self._api = self._dll_loader(dll_path)
        except TransportError:
            raise
        except Exception as exc:
            raise TransportError(f"failed to load J2534 DLL {dll_path!r}: {exc}") from exc

        dev_id = ctypes.c_uint32(0)
        ch_id = ctypes.c_uint32(0)
        connect_flags = _parse_int_option(self.config.option("connect_flags", 0), 0)
        if self.config.option("extended_id", False):
            connect_flags |= J2534_CAN_29BIT_ID
        if self._protocol_id in (J2534_PROTOCOL_ISO9141, J2534_PROTOCOL_ISO14230) and self.config.option(
            "no_checksum", False
        ):
            connect_flags |= J2534_ISO9141_NO_CHECKSUM

        raw_baud = int(self.config.bitrate or 0)
        if self._protocol_id in (J2534_PROTOCOL_ISO9141, J2534_PROTOCOL_ISO14230):
            baudrate = (
                J2534_KLINE_DEFAULT_BAUDRATE
                if raw_baud <= 0 or raw_baud == DEFAULT_BITRATE
                else raw_baud
            )
        else:
            baudrate = raw_baud if raw_baud > 0 else DEFAULT_BITRATE
        try:
            self._check("PassThruOpen", self._api.PassThruOpen(None, ctypes.byref(dev_id)))
            self._device_id = int(dev_id.value)
            self._check(
                "PassThruConnect",
                self._api.PassThruConnect(
                    self._device_id,
                    self._protocol_id,
                    connect_flags,
                    baudrate,
                    ctypes.byref(ch_id),
                ),
            )
            self._channel_id = int(ch_id.value)
            self._install_default_filters()
            self._open = True
        except Exception:
            self.close()
            raise

    def _install_default_filters(self) -> None:
        api = self._api
        ch_id = self._channel_id
        if api is None or ch_id is None:
            raise TransportError("J2534 channel is not open")
        if self._protocol_id == J2534_PROTOCOL_CAN:
            tx_flags = J2534_CAN_29BIT_ID if self.config.option("extended_id", False) else 0
            mask = _make_passthru_msg(J2534_PROTOCOL_CAN, b"\x00\x00\x00\x00", tx_flags=tx_flags)
            pattern = _make_passthru_msg(J2534_PROTOCOL_CAN, b"\x00\x00\x00\x00", tx_flags=tx_flags)
            fid = ctypes.c_uint32(0)
            self._check(
                "PassThruStartMsgFilter",
                api.PassThruStartMsgFilter(
                    ch_id,
                    J2534_PASS_FILTER,
                    ctypes.byref(mask),
                    ctypes.byref(pattern),
                    None,
                    ctypes.byref(fid),
                ),
            )
            self._filter_ids.append(int(fid.value))
        elif self._protocol_id == J2534_PROTOCOL_ISO15765:
            tx_id = _parse_int_option(self.config.option("isotp_tx_id", 0x7E0), 0x7E0)
            rx_id = _parse_int_option(self.config.option("isotp_rx_id", 0x7E8), 0x7E8)
            is_ext = bool(self.config.option("extended_id", False))
            self.add_isotp_flow_control_filter(tx_id, rx_id, is_extended_id=is_ext)
        elif self._protocol_id in (J2534_PROTOCOL_ISO9141, J2534_PROTOCOL_ISO14230):
            mask = _make_passthru_msg(self._protocol_id, b"\x00")
            pattern = _make_passthru_msg(self._protocol_id, b"\x00")
            fid = ctypes.c_uint32(0)
            self._check(
                "PassThruStartMsgFilter",
                api.PassThruStartMsgFilter(
                    ch_id,
                    J2534_PASS_FILTER,
                    ctypes.byref(mask),
                    ctypes.byref(pattern),
                    None,
                    ctypes.byref(fid),
                ),
            )
            self._filter_ids.append(int(fid.value))

    def add_isotp_flow_control_filter(
        self,
        tx_id: int,
        rx_id: int,
        *,
        is_extended_id: bool = False,
    ) -> int:
        """Install a J2534 FLOW_CONTROL_FILTER for hardware ISO 15765-2 framing."""
        if self.config.listen_only:
            raise TransportError(
                "cannot install ISO-TP flow-control filter in listen-only mode"
            )
        api = self._api
        ch_id = self._channel_id
        if api is None or ch_id is None:
            raise TransportError("J2534 channel is not open")
        flags = J2534_ISO15765_FRAME_PAD | (J2534_CAN_29BIT_ID if is_extended_id else 0)
        mask_bytes = b"\xFF\xFF\xFF\xFF"
        pattern_bytes = struct.pack(">I", int(rx_id))
        fc_bytes = struct.pack(">I", int(tx_id))
        mask = _make_passthru_msg(J2534_PROTOCOL_ISO15765, mask_bytes, tx_flags=flags)
        pattern = _make_passthru_msg(J2534_PROTOCOL_ISO15765, pattern_bytes, tx_flags=flags)
        fc = _make_passthru_msg(J2534_PROTOCOL_ISO15765, fc_bytes, tx_flags=flags)
        fid = ctypes.c_uint32(0)
        self._check(
            "PassThruStartMsgFilter",
            api.PassThruStartMsgFilter(
                ch_id,
                J2534_FLOW_CONTROL_FILTER,
                ctypes.byref(mask),
                ctypes.byref(pattern),
                ctypes.byref(fc),
                ctypes.byref(fid),
            ),
        )
        filter_id = int(fid.value)
        self._filter_ids.append(filter_id)
        self._isotp_fc_pairs.add((int(tx_id), int(rx_id), bool(is_extended_id)))
        return filter_id

    def ensure_isotp_flow_control_filter(
        self,
        tx_id: int,
        rx_id: int,
        *,
        is_extended_id: bool = False,
    ) -> int | None:
        """Install an ISO-TP FLOW_CONTROL_FILTER if not already active on this channel."""
        key = (int(tx_id), int(rx_id), bool(is_extended_id))
        if key in self._isotp_fc_pairs:
            return None
        return self.add_isotp_flow_control_filter(
            key[0],
            key[1],
            is_extended_id=key[2],
        )

    def flush(self) -> None:
        """Clear local K-Line buffer and hardware J2534 RX/TX queues."""
        self._kline_rx_buf.clear()
        api = self._api
        ch_id = self._channel_id
        if api is None or ch_id is None:
            return
        for ioctl_id in (J2534_IOCTL_CLEAR_RX_BUFFER, J2534_IOCTL_CLEAR_TX_BUFFER):
            try:
                api.PassThruIoctl(ch_id, ioctl_id, None, None)
            except Exception:
                pass

    def read_battery_voltage(self) -> float:
        """Query J2534 pin-16 battery voltage in Volts via READ_VBATT IOCTL."""
        api = self._api
        dev_id = self._device_id
        if api is None or dev_id is None:
            raise TransportError("J2534 device is not open")
        mv = ctypes.c_uint32(0)
        self._check(
            "PassThruIoctl(READ_VBATT)",
            api.PassThruIoctl(dev_id, J2534_IOCTL_READ_VBATT, None, ctypes.byref(mv)),
        )
        return mv.value / 1000.0

    def close(self) -> None:
        api = self._api
        ch_id = self._channel_id
        dev_id = self._device_id
        self._channel_id = None
        self._device_id = None
        self._filter_ids.clear()
        self._isotp_fc_pairs.clear()
        self._kline_rx_buf.clear()
        self._open = False
        if api is None:
            return
        try:
            if ch_id is not None:
                try:
                    api.PassThruDisconnect(ch_id)
                except Exception:
                    pass
        finally:
            if dev_id is not None:
                try:
                    api.PassThruClose(dev_id)
                except Exception:
                    pass
            self._api = None

    def recv_frame(self, timeout_s: float = 0.1) -> FrameRecord | None:
        api = self._api
        ch_id = self._channel_id
        if api is None or ch_id is None:
            raise TransportError("J2534 channel is not open")
        if self._protocol_id != J2534_PROTOCOL_CAN:
            raise TransportError("recv_frame requires J2534 CAN protocol")
        timeout_val = max(0.0, float(timeout_s))
        deadline = time.monotonic() + timeout_val
        skipped = 0
        while True:
            rem_ms = (
                0
                if timeout_val == 0.0
                else max(1, int(round((deadline - time.monotonic()) * 1000.0)))
            )
            msg = PASSTHRU_MSG()
            num = ctypes.c_uint32(1)
            status = api.PassThruReadMsgs(
                ch_id, ctypes.byref(msg), ctypes.byref(num), rem_ms
            )
            if status == J2534_ERR_TIMEOUT:
                return None
            if status != J2534_ERR_BUFFER_EMPTY:
                self._check("PassThruReadMsgs", status)
            if status == J2534_ERR_BUFFER_EMPTY or num.value == 0:
                if timeout_val == 0.0:
                    return None
                rem_after = deadline - time.monotonic()
                if rem_after <= 0.0:
                    return None
                time.sleep(min(0.005, rem_after))
                continue
            if msg.RxStatus & J2534_RX_IGNORE_MASK:
                skipped += 1
                if timeout_val > 0.0:
                    if time.monotonic() >= deadline:
                        return None
                elif skipped >= 64:
                    return None
                continue
            raw = _extract_msg_bytes(msg)
            if len(raw) < 4:
                skipped += 1
                if timeout_val > 0.0:
                    if time.monotonic() >= deadline:
                        return None
                elif skipped >= 64:
                    return None
                continue
            arb_id = struct.unpack(">I", raw[:4])[0]
            payload = raw[4:]
            is_ext = bool(msg.RxStatus & J2534_CAN_29BIT_ID) or arb_id > 0x7FF
            return FrameRecord(
                arbitration_id=arb_id,
                data=payload,
                timestamp=msg.Timestamp / 1_000_000.0,
                received_monotonic=time.monotonic(),
                is_extended_id=is_ext,
                is_remote_frame=False,
                is_error_frame=False,
                dlc=len(payload),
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
        api = self._api
        ch_id = self._channel_id
        if api is None or ch_id is None:
            raise TransportError("J2534 channel is not open")
        if self.config.listen_only:
            raise TransportError("cannot transmit in listen-only mode")
        if self._protocol_id != J2534_PROTOCOL_CAN:
            raise TransportError("send_frame requires J2534 CAN protocol")
        if is_remote_frame:
            raise TransportError("J2534 CAN does not support remote frames")
        tx_flags = J2534_CAN_29BIT_ID if is_extended_id else 0
        raw = struct.pack(">I", int(can_id)) + bytes(data)
        msg = _make_passthru_msg(J2534_PROTOCOL_CAN, raw, tx_flags=tx_flags)
        num = ctypes.c_uint32(1)
        timeout_ms = max(1, int(round(float(timeout_s) * 1000.0)))
        self._check(
            "PassThruWriteMsgs",
            api.PassThruWriteMsgs(
                ch_id, ctypes.byref(msg), ctypes.byref(num), timeout_ms
            ),
        )

    def send_isotp(
        self,
        tx_id: int,
        payload: bytes,
        *,
        is_extended_id: bool = False,
        timeout_s: float = 1.0,
    ) -> None:
        api = self._api
        ch_id = self._channel_id
        if api is None or ch_id is None:
            raise TransportError("J2534 channel is not open")
        if self.config.listen_only:
            raise TransportError("cannot transmit in listen-only mode")
        if self._protocol_id != J2534_PROTOCOL_ISO15765:
            raise TransportError("send_isotp requires J2534 ISO15765 protocol")
        tx_flags = J2534_ISO15765_FRAME_PAD | (J2534_CAN_29BIT_ID if is_extended_id else 0)
        raw = struct.pack(">I", int(tx_id)) + bytes(payload)
        msg = _make_passthru_msg(J2534_PROTOCOL_ISO15765, raw, tx_flags=tx_flags)
        num = ctypes.c_uint32(1)
        timeout_ms = max(1, int(round(float(timeout_s) * 1000.0)))
        self._check(
            "PassThruWriteMsgs(ISO15765)",
            api.PassThruWriteMsgs(
                ch_id, ctypes.byref(msg), ctypes.byref(num), timeout_ms
            ),
        )

    def recv_isotp(
        self,
        rx_id: int,
        *,
        timeout_s: float = 1.0,
    ) -> bytes | None:
        api = self._api
        ch_id = self._channel_id
        if api is None or ch_id is None:
            raise TransportError("J2534 channel is not open")
        if self._protocol_id != J2534_PROTOCOL_ISO15765:
            raise TransportError("recv_isotp requires J2534 ISO15765 protocol")
        deadline = time.monotonic() + max(0.001, float(timeout_s))
        while True:
            rem = deadline - time.monotonic()
            if rem <= 0.0:
                return None
            rem_ms = max(1, int(round(rem * 1000.0)))
            msg = PASSTHRU_MSG()
            num = ctypes.c_uint32(1)
            status = api.PassThruReadMsgs(
                ch_id, ctypes.byref(msg), ctypes.byref(num), rem_ms
            )
            if status == J2534_ERR_TIMEOUT:
                return None
            if status != J2534_ERR_BUFFER_EMPTY:
                self._check("PassThruReadMsgs(ISO15765)", status)
            if status == J2534_ERR_BUFFER_EMPTY or num.value == 0:
                rem_after = deadline - time.monotonic()
                if rem_after <= 0.0:
                    return None
                time.sleep(min(0.005, rem_after))
                continue
            # Ignore TX echoes, TX indications, and First-Frame / START_OF_MESSAGE indications.
            if msg.RxStatus & J2534_RX_IGNORE_MASK:
                continue
            raw = _extract_msg_bytes(msg)
            if len(raw) <= 4:
                continue
            arb_id = struct.unpack(">I", raw[:4])[0]
            if arb_id == int(rx_id):
                return raw[4:]

    def write_bytes(self, data: bytes, *, strip_echo: bool = True) -> int:
        del strip_echo
        api = self._api
        ch_id = self._channel_id
        if api is None or ch_id is None:
            raise TransportError("J2534 channel is not open")
        if self.config.listen_only:
            raise TransportError("cannot transmit in listen-only mode")
        if self._protocol_id not in (J2534_PROTOCOL_ISO9141, J2534_PROTOCOL_ISO14230):
            raise TransportError("write_bytes requires J2534 ISO9141 or ISO14230 protocol")
        raw = bytes(data)
        msg = _make_passthru_msg(self._protocol_id, raw)
        num = ctypes.c_uint32(1)
        self._check(
            "PassThruWriteMsgs(K-Line)",
            api.PassThruWriteMsgs(
                ch_id, ctypes.byref(msg), ctypes.byref(num), 1000
            ),
        )
        return len(raw)

    def read_bytes(self, size: int, timeout_s: float = 0.2) -> bytes:
        api = self._api
        ch_id = self._channel_id
        if api is None or ch_id is None:
            raise TransportError("J2534 channel is not open")
        if self._protocol_id not in (J2534_PROTOCOL_ISO9141, J2534_PROTOCOL_ISO14230):
            raise TransportError("read_bytes requires J2534 ISO9141 or ISO14230 protocol")
        want = max(0, int(size))
        if want == 0:
            return b""
        deadline = time.monotonic() + max(0.001, float(timeout_s))
        while len(self._kline_rx_buf) < want:
            rem = deadline - time.monotonic()
            if rem <= 0.0:
                break
            rem_ms = max(1, int(round(rem * 1000.0)))
            msg = PASSTHRU_MSG()
            num = ctypes.c_uint32(1)
            status = api.PassThruReadMsgs(
                ch_id, ctypes.byref(msg), ctypes.byref(num), rem_ms
            )
            if status == J2534_ERR_TIMEOUT:
                break
            if status != J2534_ERR_BUFFER_EMPTY:
                self._check("PassThruReadMsgs(K-Line)", status)
            if status == J2534_ERR_BUFFER_EMPTY or num.value == 0:
                rem_after = deadline - time.monotonic()
                if rem_after <= 0.0:
                    break
                time.sleep(min(0.005, rem_after))
                continue
            if msg.RxStatus & J2534_RX_IGNORE_MASK:
                continue
            chunk = _extract_msg_bytes(msg)
            if chunk:
                self._kline_rx_buf.extend(chunk)
        out = bytes(self._kline_rx_buf[:want])
        del self._kline_rx_buf[: len(out)]
        return out

    def read_kline_message(self, timeout_s: float = 0.5) -> bytes | None:
        """Read one complete ISO 9141 / ISO 14230 PassThru message, preserving frame boundaries."""
        api = self._api
        ch_id = self._channel_id
        if api is None or ch_id is None:
            raise TransportError("J2534 channel is not open")
        if self._protocol_id not in (J2534_PROTOCOL_ISO9141, J2534_PROTOCOL_ISO14230):
            raise TransportError(
                "read_kline_message requires J2534 ISO9141 or ISO14230 protocol"
            )
        if self._kline_rx_buf:
            buffered = bytes(self._kline_rx_buf)
            self._kline_rx_buf.clear()
            return buffered
        deadline = time.monotonic() + max(0.001, float(timeout_s))
        while True:
            rem = deadline - time.monotonic()
            if rem <= 0.0:
                return None
            rem_ms = max(1, int(round(rem * 1000.0)))
            msg = PASSTHRU_MSG()
            num = ctypes.c_uint32(1)
            status = api.PassThruReadMsgs(
                ch_id, ctypes.byref(msg), ctypes.byref(num), rem_ms
            )
            if status == J2534_ERR_TIMEOUT:
                return None
            if status != J2534_ERR_BUFFER_EMPTY:
                self._check("PassThruReadMsgs(K-Line)", status)
            if status == J2534_ERR_BUFFER_EMPTY or num.value == 0:
                rem_after = deadline - time.monotonic()
                if rem_after <= 0.0:
                    return None
                time.sleep(min(0.005, rem_after))
                continue
            if msg.RxStatus & J2534_RX_IGNORE_MASK:
                continue
            chunk = _extract_msg_bytes(msg)
            if chunk:
                return chunk

    def set_kline_timings(
        self,
        *,
        p1_max: int | None = None,
        p3_min: int | None = None,
        p4_min: int | None = None,
        loopback: int | None = None,
    ) -> None:
        """Configure optional ISO 9141 / ISO 14230 timing and loopback parameters via SET_CONFIG."""
        api = self._api
        ch_id = self._channel_id
        if api is None or ch_id is None:
            raise TransportError("J2534 channel is not open")
        items: list[tuple[int, int]] = []
        if p1_max is not None:
            items.append((J2534_CFG_P1_MAX, int(p1_max)))
        if p3_min is not None:
            items.append((J2534_CFG_P3_MIN, int(p3_min)))
        if p4_min is not None:
            items.append((J2534_CFG_P4_MIN, int(p4_min)))
        if loopback is not None:
            items.append((J2534_CFG_LOOPBACK, int(loopback)))
        if not items:
            return
        arr = (SCONFIG * len(items))(*(SCONFIG(Parameter=p, Value=v) for p, v in items))
        cfg_list = SCONFIG_LIST(NumOfParams=len(items), ConfigPtr=arr)
        self._check(
            "PassThruIoctl(SET_CONFIG)",
            api.PassThruIoctl(
                ch_id, J2534_IOCTL_SET_CONFIG, ctypes.byref(cfg_list), None
            ),
        )

    def set_baudrate(self, baudrate: int) -> None:
        api = self._api
        ch_id = self._channel_id
        if api is None or ch_id is None:
            raise TransportError("J2534 channel is not open")
        cfg = SCONFIG(Parameter=J2534_CFG_DATA_RATE, Value=int(baudrate))
        cfg_list = SCONFIG_LIST(NumOfParams=1, ConfigPtr=ctypes.pointer(cfg))
        self._check(
            "PassThruIoctl(SET_CONFIG)",
            api.PassThruIoctl(
                ch_id, J2534_IOCTL_SET_CONFIG, ctypes.byref(cfg_list), None
            ),
        )

    def five_baud_init(self, address: int) -> bytes:
        api = self._api
        ch_id = self._channel_id
        if api is None or ch_id is None:
            raise TransportError("J2534 channel is not open")
        if self.config.listen_only:
            raise TransportError("cannot transmit in listen-only mode")
        if self._protocol_id not in (J2534_PROTOCOL_ISO9141, J2534_PROTOCOL_ISO14230):
            raise TransportError("five_baud_init requires J2534 ISO9141 or ISO14230 protocol")
        in_buf = (ctypes.c_ubyte * 1)(int(address) & 0xFF)
        out_buf = (ctypes.c_ubyte * 2)(0, 0)
        in_arr = SBYTE_ARRAY(NumOfBytes=1, BytePtr=in_buf)
        out_arr = SBYTE_ARRAY(NumOfBytes=2, BytePtr=out_buf)
        self._check(
            "PassThruIoctl(FIVE_BAUD_INIT)",
            api.PassThruIoctl(
                ch_id,
                J2534_IOCTL_FIVE_BAUD_INIT,
                ctypes.byref(in_arr),
                ctypes.byref(out_arr),
            ),
        )
        return bytes(out_buf[: min(2, int(out_arr.NumOfBytes))])

    def fast_init(self, request: bytes | None = None) -> bytes | None:
        api = self._api
        ch_id = self._channel_id
        if api is None or ch_id is None:
            raise TransportError("J2534 channel is not open")
        if self.config.listen_only:
            raise TransportError("cannot transmit in listen-only mode")
        if self._protocol_id not in (J2534_PROTOCOL_ISO9141, J2534_PROTOCOL_ISO14230):
            raise TransportError("fast_init requires J2534 ISO9141 or ISO14230 protocol")
        payload = b"\x81\x10\xF1\x81" if request is None else bytes(request)
        tx = _make_passthru_msg(self._protocol_id, payload)
        rx = PASSTHRU_MSG()
        rx.ProtocolID = int(self._protocol_id)
        self._check(
            "PassThruIoctl(FAST_INIT)",
            api.PassThruIoctl(
                ch_id, J2534_IOCTL_FAST_INIT, ctypes.byref(tx), ctypes.byref(rx)
            ),
        )
        return _extract_msg_bytes(rx) if rx.DataSize > 0 else b""


class J2534Transport(TransportProvider):
    """SAE J2534-1 (04.04) PassThru TransportProvider."""

    provider_id: str = "j2534"
    display_name: str = "J2534 PassThru (OpenPort 2.0 / SM2PRO / Mongoose)"
    kind = "can"
    capabilities = TransportCapabilities(
        can_frames=True,
        raw_tx=True,
        listen_only=False,
        isotp_native=True,
        kline_bytes=True,
    )

    def __init__(
        self,
        *,
        registry_reader: Callable[[], list[tuple[str, str, Mapping[str, Any]]]] | None = None,
        dll_loader: Callable[[str], Any] | None = None,
    ) -> None:
        self._registry_reader = registry_reader
        self._dll_loader = dll_loader

    def supported_interfaces(self) -> tuple[str, ...]:
        return ("can", "iso15765", "iso9141", "iso14230")

    def live_can_interfaces(self) -> tuple[str, ...]:
        return ("can",)

    def default_config(self) -> TransportConfig:
        return TransportConfig(
            provider_id=self.provider_id,
            interface="can",
            channel="",
            bitrate=DEFAULT_BITRATE,
            listen_only=False,
            protocol="can",
        )

    def option_specs(self) -> tuple[TransportOptionSpec, ...]:
        return (
            TransportOptionSpec(
                key="interface",
                label="Protocol",
                option_type="choice",
                default="can",
                choices=(
                    ("CAN (Raw + Shared ISO-TP)", "can"),
                    ("ISO15765 (Hardware ISO-TP)", "iso15765"),
                    ("ISO9141 (K-Line / SSM)", "iso9141"),
                    ("ISO14230 (KWP2000)", "iso14230"),
                ),
                description="J2534 PassThru protocol channel",
            ),
            TransportOptionSpec(
                key="channel",
                label="PassThru DLL",
                option_type="text",
                default="",
                placeholder=r"C:\Windows\SysWOW64\op20pt32.dll",
                description="Path to the vendor PassThru 04.04 DLL",
            ),
            TransportOptionSpec(
                key="bitrate",
                label="Bitrate / Baud",
                option_type="choice",
                default=DEFAULT_BITRATE,
                choices=(
                    ("500 kbit/s (CAN)", 500_000),
                    ("250 kbit/s (CAN)", 250_000),
                    ("10400 baud (ISO9141/KWP)", 10_400),
                    ("4800 baud (SSM K-Line)", 4_800),
                ),
                description="Bus bit rate or K-Line baud rate",
            ),
        )

    def is_available(self) -> tuple[bool, str]:
        if self._dll_loader is not None or self._registry_reader is not None:
            return True, "J2534 PassThru (custom backend)"
        if sys.platform != "win32":
            return False, "J2534 PassThru DLLs require Windows (win32)"
        return True, f"Windows J2534 PassThru ({_process_bitness()}-bit)"

    def discover(self) -> list[DiscoveredDevice]:
        devices = discover_j2534_devices(registry_reader=self._registry_reader)
        out: list[DiscoveredDevice] = []
        for dev in devices:
            hint = "can" if "can" in dev.protocols else (dev.protocols[0] if dev.protocols else "can")
            vendor_suffix = f" ({dev.vendor})" if dev.vendor else ""
            out.append(
                DiscoveredDevice(
                    provider_id=self.provider_id,
                    interface=hint,
                    channel=dev.function_library,
                    label=f"J2534: {dev.name}{vendor_suffix}",
                    protocol_hint=hint,
                    details={
                        "name": dev.name,
                        "vendor": dev.vendor,
                        "function_library": dev.function_library,
                        "protocols": list(dev.protocols),
                        "registry_key": dev.registry_key,
                    },
                )
            )
        return out

    def open(self, config: TransportConfig) -> J2534Connection:
        proto = _resolve_j2534_protocol(config.interface, config.protocol)
        is_kline = proto in ("iso9141", "kline", "iso14230", "kwp2000")
        raw_baud = int(config.bitrate or 0)
        if is_kline:
            baud = J2534_KLINE_DEFAULT_BAUDRATE if raw_baud <= 0 or raw_baud == DEFAULT_BITRATE else raw_baud
        else:
            baud = raw_baud if raw_baud > 0 else DEFAULT_BITRATE
        normalized = TransportConfig(
            provider_id=self.provider_id,
            interface=proto,
            channel=config.channel.strip(),
            bitrate=baud,
            listen_only=bool(config.listen_only),
            reset_channel=False,
            protocol=proto,
            options=dict(config.options),
        )
        conn = J2534Connection(normalized, dll_loader=self._dll_loader)
        conn.open()
        return conn
