"""SAE J2534-1 (04.04) constants, ctypes structures, PE inspection, and registry helpers."""

from __future__ import annotations

import ctypes
import os
import struct
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

from nulz.transport.base import TransportError

if TYPE_CHECKING:
    from collections.abc import Mapping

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
J2534_IOCTL_CLEAR_PERIODIC_MSGS = 0x09
J2534_IOCTL_CLEAR_MSG_FILTERS = 0x0A
J2534_IOCTL_CLEAR_FUNCT_MSG_LOOKUP_TABLE = 0x0B
J2534_IOCTL_READ_PROG_VOLTAGE = 0x0E

# Out-of-process 32-bit bridge binary RPC opcodes (matches j2534_bridge.c)
J2534_BRIDGE_EXE_NAME = "nulz-j2534-x86.exe"
_RPC_MAX_FRAME_LEN = 64 * 1024
# Matches MAX_BATCH_MSGS in j2534_bridge.c so batched reads stay wire-compatible
# with both current and rc.1 compiled 32-bit bridge binaries.
_J2534_CAN_BATCH_SIZE = 8
_RPC_OP_PING = 0x00
_RPC_OP_LOAD_DLL = 0x01
_RPC_OP_OPEN = 0x02
_RPC_OP_CLOSE = 0x03
_RPC_OP_CONNECT = 0x04
_RPC_OP_DISCONNECT = 0x05
_RPC_OP_READ_MSGS = 0x06
_RPC_OP_WRITE_MSGS = 0x07
_RPC_OP_START_MSG_FILTER = 0x08
_RPC_OP_STOP_MSG_FILTER = 0x09
_RPC_OP_IOCTL = 0x0A
_RPC_OP_GET_LAST_ERROR = 0x0B
_RPC_OP_SHUTDOWN = 0x0F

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

    @property
    def is_unsupported_protocol(self) -> bool:
        return self.call_name == "PassThruConnect" and self.status in (
            J2534_ERR_NOT_SUPPORTED,
            J2534_ERR_INVALID_PROTOCOL_ID,
        )


# C structures per SAE J2534-1 (04.04) specification
class PASSTHRU_MSG(ctypes.Structure):  # noqa: N801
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


class SCONFIG_LIST(ctypes.Structure):  # noqa: N801
    _fields_ = [
        ("NumOfParams", ctypes.c_uint32),
        ("ConfigPtr", ctypes.POINTER(SCONFIG)),
    ]


class SBYTE_ARRAY(ctypes.Structure):  # noqa: N801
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
    bitness: int | None = None


def _process_bitness() -> int:
    return struct.calcsize("P") * 8


def _wow64_syswow64_candidate(path: str) -> str | None:
    lower = path.lower()
    for sep in ("\\", "/"):
        marker = f"{sep}system32{sep}"
        pos = lower.find(marker)
        if pos >= 0:
            return f"{path[:pos]}{sep}SysWOW64{sep}{path[pos + len(marker) :]}"
    return None


def _resolve_j2534_dll_path(dll_path: str) -> str:
    """Normalize a J2534 DLL path (Windows env vars, separators, WOW64 System32 -> SysWOW64)."""
    raw = str(dll_path or "").strip()
    if not raw:
        return ""
    expanded = os.path.expandvars(raw)
    if sys.platform == "win32":
        expanded = os.path.normpath(expanded)
    if Path(expanded).is_file():
        return expanded
    if _process_bitness() == 64:
        alt = _wow64_syswow64_candidate(expanded)
        if alt is not None and alt and Path(alt).is_file():
            return alt
    return expanded


def read_pe_bitness(dll_path: str) -> int | None:
    """Inspect a Windows PE header and return 32 or 64, or None if unavailable."""
    result: int | None = None
    try:
        path = Path(_resolve_j2534_dll_path(dll_path))
        if path.is_file():
            with path.open("rb") as fh:
                dos = fh.read(64)
                if len(dos) >= 64 and dos[:2] == b"MZ":
                    pe_offset = struct.unpack_from("<I", dos, 0x3C)[0]
                    fh.seek(pe_offset)
                    sig_and_hdr = fh.read(6)
                    if len(sig_and_hdr) >= 6 and sig_and_hdr[:4] == b"PE\x00\x00":
                        machine = struct.unpack_from("<H", sig_and_hdr, 4)[0]
                        if machine == 0x014C:  # IMAGE_FILE_MACHINE_I386
                            result = 32
                        elif machine in (0x8664, 0xAA64):  # AMD64 / ARM64
                            result = 64
    except OSError:
        return None
    return result


def _parse_int_option(value: Any, default: int) -> int:  # noqa: ANN401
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
    inferred_bits = 32 if "wow6432node" in root.lower() else None
    resolved_lib = _resolve_j2534_dll_path(lib)
    return J2534DeviceInfo(
        name=name,
        vendor=vendor,
        function_library=resolved_lib,
        protocols=tuple(protocols),
        registry_key=f"{root}\\{subkey_name}",
        bitness=inferred_bits,
    )


def _read_registry_subkey_values(
    winreg_mod: Any,  # noqa: ANN401
    root_key: Any,  # noqa: ANN401
    sub_name: str,
    access: int,
) -> dict[str, Any] | None:
    try:
        with winreg_mod.OpenKey(root_key, sub_name, 0, access) as sub_key:
            vals: dict[str, Any] = {}
            v_idx = 0
            while True:
                try:
                    v_name, v_data, _v_type = winreg_mod.EnumValue(sub_key, v_idx)
                except OSError:
                    break
                v_idx += 1
                vals[str(v_name)] = v_data
            return vals
    except OSError:
        return None


def _read_windows_passthru_registry() -> list[tuple[str, str, dict[str, Any]]]:
    """Enumerate both 64-bit and 32-bit (WOW6432Node) PassThruSupport.04.04 subkeys."""
    if sys.platform != "win32":
        return []
    try:
        import winreg  # noqa: PLC0415
    except ImportError:
        return []
    views: list[tuple[str, int]] = []
    if _process_bitness() == 64:
        views.append((PASSTHRU_REGISTRY_ROOTS[0], winreg.KEY_READ | winreg.KEY_WOW64_64KEY))
        views.append((PASSTHRU_REGISTRY_ROOTS[1], winreg.KEY_READ | winreg.KEY_WOW64_32KEY))
    else:
        views.append((PASSTHRU_REGISTRY_ROOTS[1], winreg.KEY_READ | winreg.KEY_WOW64_32KEY))
    entries: list[tuple[str, str, dict[str, Any]]] = []
    for root_label, access in views:
        try:
            root_key = winreg.OpenKey(
                winreg.HKEY_LOCAL_MACHINE, PASSTHRU_REGISTRY_ROOTS[0], 0, access
            )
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
                vals = _read_registry_subkey_values(winreg, root_key, sub_name, access)
                if vals is not None:
                    entries.append((root_label, sub_name, vals))
    return entries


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
    if data:
        ctypes.memmove(msg.Data, data, len(data))
    return msg


def _extract_msg_bytes(msg: PASSTHRU_MSG) -> bytes:
    size = min(int(msg.DataSize), 4128)
    return bytes(msg.Data[:size])


__all__ = [
    "J2534_BLOCK_FILTER",
    "J2534_BRIDGE_EXE_NAME",
    "J2534_CAN_29BIT_ID",
    "J2534_CFG_DATA_RATE",
    "J2534_CFG_LOOPBACK",
    "J2534_CFG_P1_MAX",
    "J2534_CFG_P3_MIN",
    "J2534_CFG_P4_MIN",
    "J2534_ERROR_NAMES",
    "J2534_ERR_BUFFER_EMPTY",
    "J2534_ERR_BUFFER_FULL",
    "J2534_ERR_BUFFER_OVERFLOW",
    "J2534_ERR_CHANNEL_IN_USE",
    "J2534_ERR_DEVICE_IN_USE",
    "J2534_ERR_DEVICE_NOT_CONNECTED",
    "J2534_ERR_EXCEEDED_LIMIT",
    "J2534_ERR_FAILED",
    "J2534_ERR_INVALID_CHANNEL_ID",
    "J2534_ERR_INVALID_FILTER_ID",
    "J2534_ERR_INVALID_FLAGS",
    "J2534_ERR_INVALID_IOCTL_ID",
    "J2534_ERR_INVALID_IOCTL_VALUE",
    "J2534_ERR_INVALID_MSG",
    "J2534_ERR_INVALID_MSG_ID",
    "J2534_ERR_INVALID_PROTOCOL_ID",
    "J2534_ERR_INVALID_TIME_INTERVAL",
    "J2534_ERR_MSG_PROTOCOL_ID",
    "J2534_ERR_NOT_SUPPORTED",
    "J2534_ERR_NO_FLOW_CONTROL",
    "J2534_ERR_NULL_PARAMETER",
    "J2534_ERR_PIN_INVALID",
    "J2534_ERR_TIMEOUT",
    "J2534_FLOW_CONTROL_FILTER",
    "J2534_IOCTL_CLEAR_FUNCT_MSG_LOOKUP_TABLE",
    "J2534_IOCTL_CLEAR_MSG_FILTERS",
    "J2534_IOCTL_CLEAR_PERIODIC_MSGS",
    "J2534_IOCTL_CLEAR_RX_BUFFER",
    "J2534_IOCTL_CLEAR_TX_BUFFER",
    "J2534_IOCTL_FAST_INIT",
    "J2534_IOCTL_FIVE_BAUD_INIT",
    "J2534_IOCTL_GET_CONFIG",
    "J2534_IOCTL_READ_PROG_VOLTAGE",
    "J2534_IOCTL_READ_VBATT",
    "J2534_IOCTL_SET_CONFIG",
    "J2534_ISO9141_NO_CHECKSUM",
    "J2534_ISO15765_ADDR_TYPE",
    "J2534_ISO15765_FRAME_PAD",
    "J2534_KLINE_DEFAULT_BAUDRATE",
    "J2534_PASS_FILTER",
    "J2534_PROTOCOL_CAN",
    "J2534_PROTOCOL_ISO9141",
    "J2534_PROTOCOL_ISO14230",
    "J2534_PROTOCOL_ISO15765",
    "J2534_PROTOCOL_J1850PWM",
    "J2534_PROTOCOL_J1850VPW",
    "J2534_PROTOCOL_NAMES",
    "J2534_RX_IGNORE_MASK",
    "J2534_START_OF_MESSAGE",
    "J2534_STATUS_NOERROR",
    "J2534_TX_INDICATION",
    "J2534_TX_MSG_TYPE",
    "PASSTHRU_MSG",
    "PASSTHRU_REGISTRY_ROOTS",
    "SBYTE_ARRAY",
    "SCONFIG",
    "SCONFIG_LIST",
    "J2534DeviceInfo",
    "J2534Error",
    "read_pe_bitness",
]
