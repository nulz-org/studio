"""SAE J2534-1 (04.04) PassThru TransportProvider (OpenPort 2.0, SM2PRO, Mongoose, etc.).

Supports Windows PassThru registry discovery (``PassThruSupport.04.04`` and
``WOW6432Node\\PassThruSupport.04.04``), raw CAN (``CAN``), hardware ISO-TP
(``ISO15765``), and K-Line (``ISO9141`` / ``ISO14230``), with full dependency
injection for deterministic cross-platform unit testing.
"""

from __future__ import annotations

from collections import deque
import ctypes
from dataclasses import dataclass, field
import os
from pathlib import Path
import struct
import subprocess
import sys
import threading
import time
from typing import Any, Callable, Mapping, Sequence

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
    bitness: int | None = None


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


def _process_bitness() -> int:
    return struct.calcsize("P") * 8


def find_j2534_bridge_x86() -> Path | None:
    """Locate the bundled 32-bit Windows J2534 PassThru bridge executable, if present."""
    env_override = os.environ.get("NULZ_J2534_BRIDGE_X86", "").strip()
    if env_override:
        cand = Path(env_override)
        if cand.is_file():
            return cand
        return None

    candidates: list[Path] = []
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        mp = Path(str(meipass))
        candidates.append(mp / "nulz" / "transport" / J2534_BRIDGE_EXE_NAME)
        candidates.append(mp / J2534_BRIDGE_EXE_NAME)

    try:
        exe_dir = Path(sys.executable).resolve().parent
        candidates.append(exe_dir / J2534_BRIDGE_EXE_NAME)
        candidates.append(exe_dir / "_internal" / "nulz" / "transport" / J2534_BRIDGE_EXE_NAME)
    except OSError:
        pass

    here = Path(__file__).resolve().parent
    candidates.append(here / "j2534_bridge" / J2534_BRIDGE_EXE_NAME)
    candidates.append(here / J2534_BRIDGE_EXE_NAME)

    for cand in candidates:
        if cand.is_file():
            return cand
    return None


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
        if alt and Path(alt).is_file():
            return alt
    return expanded


def read_pe_bitness(dll_path: str) -> int | None:
    """Inspect a Windows PE header and return 32 or 64, or None if unavailable."""
    try:
        path = Path(_resolve_j2534_dll_path(dll_path))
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
    """Enumerate both 64-bit and 32-bit (WOW6432Node) PassThruSupport.04.04 subkeys."""
    if sys.platform != "win32":
        return []
    try:
        import winreg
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
                try:
                    with winreg.OpenKey(root_key, sub_name, 0, access) as sub_key:
                        vals: dict[str, Any] = {}
                        v_idx = 0
                        while True:
                            try:
                                v_name, v_data, _v_type = winreg.EnumValue(sub_key, v_idx)
                            except OSError:
                                break
                            v_idx += 1
                            vals[str(v_name)] = v_data
                        entries.append((root_label, sub_name, vals))
                except OSError:
                    continue
    return entries


def discover_j2534_devices(
    *,
    registry_reader: Callable[[], list[tuple[str, str, Mapping[str, Any]]]] | None = None,
    check_bitness: bool = True,
    allow_bridged_32bit: bool | None = None,
) -> list[J2534DeviceInfo]:
    """Discover installed SAE J2534-1 (04.04) PassThru drivers from the Windows registry."""
    reader = registry_reader or _read_windows_passthru_registry
    proc_bits = _process_bitness()
    if allow_bridged_32bit is None:
        can_bridge_32 = find_j2534_bridge_x86() is not None
    else:
        can_bridge_32 = bool(allow_bridged_32bit)
    devices: list[J2534DeviceInfo] = []
    seen_libs: set[tuple[str, str]] = set()
    for root, sub_name, values in reader():
        info = _parse_registry_entry(sub_name, values, root)
        if info is None:
            continue
        pe_bits = read_pe_bitness(info.function_library)
        eff_bits = pe_bits if pe_bits is not None else info.bitness
        if check_bitness and eff_bits is not None and eff_bits != proc_bits:
            if not (proc_bits == 64 and eff_bits == 32 and can_bridge_32):
                continue
        if eff_bits != info.bitness:
            info = J2534DeviceInfo(
                name=info.name,
                vendor=info.vendor,
                function_library=info.function_library,
                protocols=info.protocols,
                registry_key=info.registry_key,
                bitness=eff_bits,
            )
        dedup_key = (info.name.lower(), info.function_library.lower())
        if dedup_key in seen_libs:
            continue
        seen_libs.add(dedup_key)
        devices.append(info)
    return devices


class _CtypesJ2534Api:
    """Thin ctypes adapter around a loaded Windows PassThru DLL."""

    def __init__(self, dll_path: str) -> None:
        resolved_path = _resolve_j2534_dll_path(dll_path)
        dll_bits = read_pe_bitness(resolved_path)
        proc_bits = _process_bitness()
        if dll_bits is not None and dll_bits != proc_bits:
            raise TransportError(
                f"J2534 DLL {resolved_path!r} is {dll_bits}-bit, incompatible with {proc_bits}-bit Python"
            )
        self._dll_dir_handle: Any = None
        if sys.platform == "win32":
            dll_dir = Path(resolved_path).resolve().parent
            add_dll_dir = getattr(os, "add_dll_directory", None)
            if callable(add_dll_dir) and dll_dir.is_dir():
                try:
                    self._dll_dir_handle = add_dll_dir(str(dll_dir))
                except OSError:
                    self._dll_dir_handle = None
            lib = ctypes.WinDLL(resolved_path)  # type: ignore[attr-defined]
        else:
            lib = ctypes.CDLL(resolved_path)
        self._lib = lib
        self._batch_lock = threading.Lock()
        self._batch_buf: Any = None

    def close_api(self) -> None:
        handle = self._dll_dir_handle
        self._dll_dir_handle = None
        if handle is not None:
            try:
                handle.close()
            except Exception:
                pass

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

    def read_msgs_batch(
        self, channel_id: int, max_msgs: int, timeout_ms: int
    ) -> tuple[int, list[tuple[int, int, bytes]]]:
        """Read up to ``max_msgs`` messages into a reused ctypes buffer."""
        n = max(1, min(int(max_msgs), _J2534_CAN_BATCH_SIZE))
        with self._batch_lock:
            buf = self._batch_buf
            if buf is None:
                buf = (PASSTHRU_MSG * _J2534_CAN_BATCH_SIZE)()
                self._batch_buf = buf
            for idx in range(n):
                buf[idx].DataSize = 0
                buf[idx].RxStatus = 0
            num = ctypes.c_uint32(n)
            status = int(
                self._lib.PassThruReadMsgs(
                    ctypes.c_uint32(channel_id),
                    buf,
                    ctypes.byref(num),
                    ctypes.c_uint32(timeout_ms),
                )
            )
            if status == J2534_ERR_BUFFER_EMPTY:
                return status, []
            count = min(int(num.value), n)
            items = [
                (int(buf[idx].RxStatus), int(buf[idx].Timestamp), _extract_msg_bytes(buf[idx]))
                for idx in range(count)
                if int(buf[idx].DataSize) > 0
            ]
        return status, items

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


def _deref_ctypes(ptr: Any) -> Any:
    """Unwrap a ctypes ``byref`` argument or ``pointer`` instance."""
    if ptr is None:
        return None
    if hasattr(ptr, "_obj"):
        return ptr._obj
    if hasattr(ptr, "contents"):
        return ptr.contents
    return ptr


def _encode_rpc_msg(msg: PASSTHRU_MSG) -> bytes:
    size = min(int(msg.DataSize), 4128)
    hdr = struct.pack(
        "<6I",
        int(msg.ProtocolID),
        int(msg.RxStatus),
        int(msg.TxFlags),
        int(msg.Timestamp),
        int(msg.ExtraDataIndex),
        size,
    )
    return hdr + bytes(msg.Data[:size])


def _decode_rpc_msg(buf: bytes, offset: int) -> tuple[PASSTHRU_MSG, int]:
    if offset + 24 > len(buf):
        raise TransportError("J2534 bridge returned truncated PASSTHRU_MSG header")
    proto, rx_st, tx_fl, ts, extra_idx, size = struct.unpack_from("<6I", buf, offset)
    offset += 24
    if size > 4128 or offset + size > len(buf):
        raise TransportError("J2534 bridge returned truncated PASSTHRU_MSG payload")
    msg = PASSTHRU_MSG()
    msg.ProtocolID = proto
    msg.RxStatus = rx_st
    msg.TxFlags = tx_fl
    msg.Timestamp = ts
    msg.ExtraDataIndex = extra_idx
    msg.DataSize = size
    if size:
        ctypes.memmove(msg.Data, buf[offset : offset + size], size)
    return msg, offset + size


def _copy_passthru_msg(dst: PASSTHRU_MSG, src: PASSTHRU_MSG) -> None:
    dst.ProtocolID = src.ProtocolID
    dst.RxStatus = src.RxStatus
    dst.TxFlags = src.TxFlags
    dst.Timestamp = src.Timestamp
    dst.ExtraDataIndex = src.ExtraDataIndex
    size = min(int(src.DataSize), 4128)
    dst.DataSize = size
    ctypes.memmove(dst.Data, src.Data, size)


def _decode_rpc_str(buf: bytes, offset: int) -> tuple[str, int]:
    if offset + 4 > len(buf):
        return "", offset
    (slen,) = struct.unpack_from("<I", buf, offset)
    offset += 4
    raw = buf[offset : offset + slen]
    return raw.decode("utf-8", errors="replace"), offset + len(raw)


class _SubprocessJ2534Api:
    """Out-of-process 32-bit J2534 PassThru client speaking binary RPC over stdio."""

    def __init__(
        self,
        dll_path: str,
        *,
        bridge_command: Sequence[str] | None = None,
    ) -> None:
        resolved_dll = _resolve_j2534_dll_path(dll_path)
        if bridge_command is None:
            exe = find_j2534_bridge_x86()
            if exe is None:
                raise TransportError(
                    f"J2534 DLL {resolved_dll!r} is 32-bit, and the 32-bit bridge helper "
                    f"({J2534_BRIDGE_EXE_NAME}) was not found"
                )
            cmd = [str(exe)]
        else:
            cmd = [str(part) for part in bridge_command]

        popen_kwargs: dict[str, Any] = {
            "stdin": subprocess.PIPE,
            "stdout": subprocess.PIPE,
            "stderr": subprocess.DEVNULL,
            "bufsize": 0,
        }
        if sys.platform == "win32":
            popen_kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)

        self._lock = threading.Lock()
        try:
            self._proc: subprocess.Popen[bytes] | None = subprocess.Popen(cmd, **popen_kwargs)
        except OSError as exc:
            raise TransportError(f"failed to start 32-bit J2534 bridge {cmd!r}: {exc}") from exc

        try:
            path_bytes = resolved_dll.encode("utf-8")
            st, body = self._rpc(_RPC_OP_LOAD_DLL, struct.pack("<I", len(path_bytes)) + path_bytes)
            if st != 0:
                detail, _ = _decode_rpc_str(body, 0)
                raise TransportError(
                    f"failed to load 32-bit J2534 DLL {resolved_dll!r} via bridge: {detail or f'status={st}'}"
                )
        except Exception:
            self.close_api()
            raise

    def _read_exact(self, proc: subprocess.Popen[bytes], n: int) -> bytes:
        if proc.stdout is None:
            raise TransportError("32-bit J2534 bridge process is closed")
        buf = bytearray()
        while len(buf) < n:
            chunk = proc.stdout.read(n - len(buf))
            if not chunk:
                rc = proc.poll()
                suffix = f" (exit code {rc})" if rc is not None else ""
                raise TransportError(f"32-bit J2534 bridge terminated unexpectedly{suffix}")
            buf.extend(chunk)
        return bytes(buf)

    def _rpc_locked(self, proc: subprocess.Popen[bytes], opcode: int, payload: bytes = b"") -> tuple[int, bytes]:
        if proc.stdin is None or proc.stdout is None:
            raise TransportError("32-bit J2534 bridge process is closed")
        req = bytes((opcode & 0xFF,)) + payload
        if len(req) > _RPC_MAX_FRAME_LEN:
            raise TransportError(f"J2534 bridge request exceeds {_RPC_MAX_FRAME_LEN} bytes")
        try:
            proc.stdin.write(struct.pack("<I", len(req)) + req)
            proc.stdin.flush()
        except OSError as exc:
            raise TransportError(f"32-bit J2534 bridge write failed: {exc}") from exc
        (resp_len,) = struct.unpack("<I", self._read_exact(proc, 4))
        if resp_len < 4 or resp_len > _RPC_MAX_FRAME_LEN:
            raise TransportError(f"invalid J2534 bridge response length: {resp_len}")
        resp = self._read_exact(proc, resp_len)
        (status,) = struct.unpack_from("<i", resp, 0)
        return int(status), resp[4:]

    def _rpc(self, opcode: int, payload: bytes = b"") -> tuple[int, bytes]:
        with self._lock:
            proc = self._proc
            if proc is None:
                raise TransportError("32-bit J2534 bridge process is closed")
            return self._rpc_locked(proc, opcode, payload)

    def close_api(self) -> None:
        acquired = self._lock.acquire(timeout=0.5)
        try:
            proc = self._proc
            self._proc = None
            if proc is None:
                return
            if acquired and proc.poll() is None:
                try:
                    self._rpc_locked(proc, _RPC_OP_SHUTDOWN)
                except Exception:
                    pass
        finally:
            if acquired:
                self._lock.release()
        for stream in (proc.stdin, proc.stdout):
            if stream is not None:
                try:
                    stream.close()
                except Exception:
                    pass
        try:
            proc.wait(timeout=1.0)
        except Exception:
            try:
                proc.terminate()
                proc.wait(timeout=1.0)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass

    def _require_j2534_status(self, call_name: str, status: int, body: bytes) -> int:
        if status < 0:
            detail, _ = _decode_rpc_str(body, 0)
            raise TransportError(
                f"32-bit J2534 bridge {call_name} error ({status})"
                + (f": {detail}" if detail else "")
            )
        return status

    def PassThruOpen(self, name_ptr: Any, device_id_ptr: Any) -> int:
        if name_ptr is None:
            req = b"\x00"
        else:
            raw = bytes(name_ptr) if isinstance(name_ptr, (bytes, bytearray)) else str(name_ptr).encode("utf-8")
            req = b"\x01" + struct.pack("<I", len(raw)) + raw
        st, body = self._rpc(_RPC_OP_OPEN, req)
        st = self._require_j2534_status("PassThruOpen", st, body)
        if len(body) >= 4:
            target = _deref_ctypes(device_id_ptr)
            if target is not None:
                target.value = struct.unpack_from("<I", body, 0)[0]
        return st

    def PassThruClose(self, device_id: int) -> int:
        st, body = self._rpc(_RPC_OP_CLOSE, struct.pack("<I", int(device_id)))
        return self._require_j2534_status("PassThruClose", st, body)

    def PassThruConnect(
        self,
        device_id: int,
        protocol_id: int,
        flags: int,
        baudrate: int,
        channel_id_ptr: Any,
    ) -> int:
        req = struct.pack("<4I", int(device_id), int(protocol_id), int(flags), int(baudrate))
        st, body = self._rpc(_RPC_OP_CONNECT, req)
        st = self._require_j2534_status("PassThruConnect", st, body)
        if len(body) >= 4:
            target = _deref_ctypes(channel_id_ptr)
            if target is not None:
                target.value = struct.unpack_from("<I", body, 0)[0]
        return st

    def PassThruDisconnect(self, channel_id: int) -> int:
        st, body = self._rpc(_RPC_OP_DISCONNECT, struct.pack("<I", int(channel_id)))
        return self._require_j2534_status("PassThruDisconnect", st, body)

    def PassThruReadMsgs(
        self, channel_id: int, msgs_ptr: Any, num_msgs_ptr: Any, timeout_ms: int
    ) -> int:
        num_obj = _deref_ctypes(num_msgs_ptr)
        max_msgs = int(num_obj.value) if num_obj is not None else 1
        req = struct.pack("<3I", int(channel_id), max_msgs, int(timeout_ms))
        st, body = self._rpc(_RPC_OP_READ_MSGS, req)
        st = self._require_j2534_status("PassThruReadMsgs", st, body)
        if len(body) < 4:
            if num_obj is not None:
                num_obj.value = 0
            return st
        (count,) = struct.unpack_from("<I", body, 0)
        offset = 4
        dst = _deref_ctypes(msgs_ptr)
        written = 0
        for idx in range(min(count, max_msgs)):
            msg, offset = _decode_rpc_msg(body, offset)
            if isinstance(dst, PASSTHRU_MSG):
                if idx == 0:
                    _copy_passthru_msg(dst, msg)
                    written = 1
            elif dst is not None:
                _copy_passthru_msg(dst[idx], msg)
                written += 1
        if num_obj is not None:
            num_obj.value = written
        return st

    def read_msgs_batch(
        self, channel_id: int, max_msgs: int, timeout_ms: int
    ) -> tuple[int, list[tuple[int, int, bytes]]]:
        """Read up to ``max_msgs`` messages in one RPC without PASSTHRU_MSG allocations."""
        n = max(1, min(int(max_msgs), _J2534_CAN_BATCH_SIZE))
        req = struct.pack("<3I", int(channel_id), n, int(timeout_ms))
        st, body = self._rpc(_RPC_OP_READ_MSGS, req)
        st = self._require_j2534_status("PassThruReadMsgs", st, body)
        if st == J2534_ERR_BUFFER_EMPTY or len(body) < 4:
            return st, []
        (count,) = struct.unpack_from("<I", body, 0)
        offset = 4
        items: list[tuple[int, int, bytes]] = []
        limit = min(int(count), n)
        for _ in range(limit):
            if offset + 24 > len(body):
                raise TransportError("J2534 bridge returned truncated PASSTHRU_MSG header")
            _proto, rx_st, _tx_fl, ts, _extra_idx, size = struct.unpack_from("<6I", body, offset)
            offset += 24
            if size > 4128 or offset + size > len(body):
                raise TransportError("J2534 bridge returned truncated PASSTHRU_MSG payload")
            raw = body[offset : offset + size]
            offset += size
            items.append((int(rx_st), int(ts), raw))
        return st, items

    def PassThruWriteMsgs(
        self, channel_id: int, msgs_ptr: Any, num_msgs_ptr: Any, timeout_ms: int
    ) -> int:
        num_obj = _deref_ctypes(num_msgs_ptr)
        count = int(num_obj.value) if num_obj is not None else 1
        src = _deref_ctypes(msgs_ptr)
        parts = [struct.pack("<3I", int(channel_id), int(timeout_ms), count)]
        for idx in range(count):
            item = src if isinstance(src, PASSTHRU_MSG) else src[idx]
            parts.append(_encode_rpc_msg(item))
        st, body = self._rpc(_RPC_OP_WRITE_MSGS, b"".join(parts))
        st = self._require_j2534_status("PassThruWriteMsgs", st, body)
        if len(body) >= 4 and num_obj is not None:
            num_obj.value = struct.unpack_from("<I", body, 0)[0]
        return st

    def PassThruStartMsgFilter(
        self,
        channel_id: int,
        filter_type: int,
        mask_msg_ptr: Any,
        pattern_msg_ptr: Any,
        flow_control_msg_ptr: Any,
        filter_id_ptr: Any,
    ) -> int:
        parts = [struct.pack("<2I", int(channel_id), int(filter_type))]
        for ptr in (mask_msg_ptr, pattern_msg_ptr, flow_control_msg_ptr):
            obj = _deref_ctypes(ptr)
            if obj is None:
                parts.append(b"\x00")
            else:
                parts.append(b"\x01" + _encode_rpc_msg(obj))
        st, body = self._rpc(_RPC_OP_START_MSG_FILTER, b"".join(parts))
        st = self._require_j2534_status("PassThruStartMsgFilter", st, body)
        if len(body) >= 4:
            fid_obj = _deref_ctypes(filter_id_ptr)
            if fid_obj is not None:
                fid_obj.value = struct.unpack_from("<I", body, 0)[0]
        return st

    def PassThruStopMsgFilter(self, channel_id: int, filter_id: int) -> int:
        st, body = self._rpc(
            _RPC_OP_STOP_MSG_FILTER, struct.pack("<2I", int(channel_id), int(filter_id))
        )
        return self._require_j2534_status("PassThruStopMsgFilter", st, body)

    def PassThruIoctl(
        self, channel_id: int, ioctl_id: int, input_ptr: Any, output_ptr: Any
    ) -> int:
        iid = int(ioctl_id)
        parts = [struct.pack("<2I", int(channel_id), iid)]
        in_obj = _deref_ctypes(input_ptr)
        out_obj = _deref_ctypes(output_ptr)

        if iid in (J2534_IOCTL_GET_CONFIG, J2534_IOCTL_SET_CONFIG):
            n = int(in_obj.NumOfParams) if in_obj is not None else 0
            parts.append(struct.pack("<I", n))
            for idx in range(n):
                item = in_obj.ConfigPtr[idx]
                parts.append(struct.pack("<2I", int(item.Parameter), int(item.Value)))
            st, body = self._rpc(_RPC_OP_IOCTL, b"".join(parts))
            st = self._require_j2534_status("PassThruIoctl", st, body)
            if iid == J2534_IOCTL_GET_CONFIG and in_obj is not None and len(body) >= 4:
                (out_n,) = struct.unpack_from("<I", body, 0)
                offset = 4
                for idx in range(min(n, out_n)):
                    if offset + 8 > len(body):
                        break
                    param, val = struct.unpack_from("<2I", body, offset)
                    offset += 8
                    in_obj.ConfigPtr[idx].Parameter = param
                    in_obj.ConfigPtr[idx].Value = val
            return st

        if iid in (J2534_IOCTL_READ_VBATT, J2534_IOCTL_READ_PROG_VOLTAGE):
            st, body = self._rpc(_RPC_OP_IOCTL, b"".join(parts))
            st = self._require_j2534_status("PassThruIoctl", st, body)
            if out_obj is not None and len(body) >= 4:
                out_obj.value = struct.unpack_from("<I", body, 0)[0]
            return st

        if iid == J2534_IOCTL_FIVE_BAUD_INIT:
            in_len = int(in_obj.NumOfBytes) if in_obj is not None else 0
            in_bytes = bytes(in_obj.BytePtr[i] for i in range(in_len)) if in_len > 0 else b""
            out_cap = int(out_obj.NumOfBytes) if (out_obj is not None and int(out_obj.NumOfBytes) > 0) else 2
            parts.append(struct.pack("<I", in_len) + in_bytes + struct.pack("<I", out_cap))
            st, body = self._rpc(_RPC_OP_IOCTL, b"".join(parts))
            st = self._require_j2534_status("PassThruIoctl", st, body)
            if out_obj is not None and len(body) >= 4:
                (out_len,) = struct.unpack_from("<I", body, 0)
                raw = body[4 : 4 + out_len]
                cap = int(out_obj.NumOfBytes) if int(out_obj.NumOfBytes) > 0 else len(raw)
                copied = min(len(raw), cap)
                for i in range(copied):
                    out_obj.BytePtr[i] = raw[i]
                out_obj.NumOfBytes = copied
            return st

        if iid == J2534_IOCTL_FAST_INIT:
            if not isinstance(in_obj, PASSTHRU_MSG):
                raise TransportError("FAST_INIT requires a PASSTHRU_MSG input")
            parts.append(_encode_rpc_msg(in_obj))
            st, body = self._rpc(_RPC_OP_IOCTL, b"".join(parts))
            st = self._require_j2534_status("PassThruIoctl", st, body)
            if isinstance(out_obj, PASSTHRU_MSG) and len(body) >= 24:
                rx_msg, _ = _decode_rpc_msg(body, 0)
                _copy_passthru_msg(out_obj, rx_msg)
            return st

        st, body = self._rpc(_RPC_OP_IOCTL, b"".join(parts))
        return self._require_j2534_status("PassThruIoctl", st, body)

    def PassThruGetLastError(self, err_buf: Any) -> int:
        st, body = self._rpc(_RPC_OP_GET_LAST_ERROR)
        st = self._require_j2534_status("PassThruGetLastError", st, body)
        text, _ = _decode_rpc_str(body, 0)
        if err_buf is not None:
            encoded = text.encode("latin1", errors="replace")
            max_len = max(0, ctypes.sizeof(err_buf) - 1)
            encoded = encoded[:max_len]
            ctypes.memset(err_buf, 0, ctypes.sizeof(err_buf))
            ctypes.memmove(err_buf, encoded, len(encoded))
        return st


def _default_j2534_api_loader(dll_path: str) -> Any:
    """Load a PassThru DLL in-process when bitness matches, or via 32-bit bridge on Win64."""
    resolved = _resolve_j2534_dll_path(dll_path)
    dll_bits = read_pe_bitness(resolved)
    proc_bits = _process_bitness()
    if dll_bits == 32 and proc_bits == 64:
        return _SubprocessJ2534Api(resolved)
    return _CtypesJ2534Api(resolved)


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


class J2534Connection(TransportConnection):
    """Active SAE J2534-1 PassThru connection supporting CAN, ISO15765, and ISO9141/K-Line."""

    def __init__(
        self,
        config: TransportConfig,
        *,
        dll_loader: Callable[[str], Any] | None = None,
    ) -> None:
        super().__init__(config)
        self._dll_loader = dll_loader or _default_j2534_api_loader
        self._api: Any = None
        self._device_id: int | None = None
        self._channel_id: int | None = None
        self._protocol_id: int = J2534_PROTOCOL_CAN
        self._filter_ids: list[int] = []
        self._isotp_fc_pairs: set[tuple[int, int, bool]] = set()
        self._can_rx_queue: deque[FrameRecord] = deque()
        self._rx_overflow_count: int = 0
        self._kline_rx_buf = bytearray()

    @property
    def rx_overflow_count(self) -> int:
        return self._rx_overflow_count

    def is_transient_error(self, error: Exception) -> bool:
        """Treat J2534 RX/TX queue overflow, empty, timeout, and full statuses as recoverable."""
        return isinstance(error, J2534Error) and error.status in (
            J2534_ERR_BUFFER_OVERFLOW,
            J2534_ERR_BUFFER_EMPTY,
            J2534_ERR_TIMEOUT,
            J2534_ERR_BUFFER_FULL,
        )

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
        """Clear local RX buffers and hardware J2534 RX/TX queues."""
        self._can_rx_queue.clear()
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
        self._can_rx_queue.clear()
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
            close_api = getattr(api, "close_api", None)
            if callable(close_api):
                try:
                    close_api()
                except Exception:
                    pass
            self._api = None

    def _enqueue_can_items(
        self,
        items: Sequence[tuple[int, int, bytes]],
    ) -> int:
        """Decode raw J2534 CAN tuples into ``_can_rx_queue``; return skipped count."""
        skipped = 0
        now_mono = time.monotonic()
        for rx_status, ts_us, raw in items:
            if (rx_status & J2534_RX_IGNORE_MASK) or len(raw) < 4:
                skipped += 1
                continue
            arb_id = struct.unpack(">I", raw[:4])[0]
            payload = raw[4:]
            is_ext = bool(rx_status & J2534_CAN_29BIT_ID) or arb_id > 0x7FF
            self._can_rx_queue.append(
                FrameRecord(
                    arbitration_id=arb_id,
                    data=payload,
                    timestamp=ts_us / 1_000_000.0,
                    received_monotonic=now_mono,
                    is_extended_id=is_ext,
                    is_remote_frame=False,
                    is_error_frame=False,
                    dlc=len(payload),
                )
            )
        return skipped

    def _validate_read_status(self, call_name: str, status: int) -> None:
        """Handle SAE J2534-1 PassThruReadMsgs statuses; overflow is non-fatal."""
        if status == J2534_ERR_BUFFER_OVERFLOW:
            self._rx_overflow_count += 1
            return
        if status in (J2534_STATUS_NOERROR, J2534_ERR_BUFFER_EMPTY, J2534_ERR_TIMEOUT):
            return
        self._check(call_name, status)

    def recv_frame(self, timeout_s: float = 0.1) -> FrameRecord | None:
        api = self._api
        ch_id = self._channel_id
        if api is None or ch_id is None:
            raise TransportError("J2534 channel is not open")
        if self._protocol_id != J2534_PROTOCOL_CAN:
            raise TransportError("recv_frame requires J2534 CAN protocol")
        if self._can_rx_queue:
            return self._can_rx_queue.popleft()
        timeout_val = max(0.0, float(timeout_s))
        deadline = time.monotonic() + timeout_val
        skipped = 0
        read_batch = getattr(api, "read_msgs_batch", None)
        if callable(read_batch):
            tried_nonblocking = False
            while True:
                if timeout_val == 0.0 or not tried_nonblocking:
                    tried_nonblocking = True
                    status, batch = read_batch(ch_id, _J2534_CAN_BATCH_SIZE, 0)
                    self._validate_read_status("PassThruReadMsgs", status)
                    if batch:
                        skipped += self._enqueue_can_items(batch)
                        if self._can_rx_queue:
                            return self._can_rx_queue.popleft()
                        if timeout_val > 0.0:
                            if time.monotonic() >= deadline:
                                return None
                            tried_nonblocking = False
                        elif skipped >= 64:
                            return None
                        continue
                    if timeout_val == 0.0:
                        return None
                rem = deadline - time.monotonic()
                if rem <= 0.0:
                    return None
                rem_ms = max(1, int(round(rem * 1000.0)))
                status, batch = read_batch(ch_id, 1, rem_ms)
                self._validate_read_status("PassThruReadMsgs", status)
                if batch:
                    skipped += self._enqueue_can_items(batch)
                    if self._can_rx_queue:
                        return self._can_rx_queue.popleft()
                    if time.monotonic() >= deadline:
                        return None
                    tried_nonblocking = False
                    continue
                if status == J2534_ERR_TIMEOUT:
                    return None
                rem_after = deadline - time.monotonic()
                if rem_after <= 0.0:
                    return None
                time.sleep(min(0.005, rem_after))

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
            self._validate_read_status("PassThruReadMsgs", status)
            if status == J2534_ERR_BUFFER_EMPTY or num.value == 0:
                if status == J2534_ERR_TIMEOUT or timeout_val == 0.0:
                    return None
                rem_after = deadline - time.monotonic()
                if rem_after <= 0.0:
                    return None
                time.sleep(min(0.005, rem_after))
                continue
            skipped += self._enqueue_can_items(
                ((int(msg.RxStatus), int(msg.Timestamp), _extract_msg_bytes(msg)),)
            )
            if self._can_rx_queue:
                return self._can_rx_queue.popleft()
            if timeout_val > 0.0:
                if time.monotonic() >= deadline:
                    return None
            elif skipped >= 64:
                return None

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
            self._validate_read_status("PassThruReadMsgs(ISO15765)", status)
            if status == J2534_ERR_BUFFER_EMPTY or num.value == 0:
                if status == J2534_ERR_TIMEOUT:
                    return None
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
            self._validate_read_status("PassThruReadMsgs(K-Line)", status)
            if status == J2534_ERR_BUFFER_EMPTY or num.value == 0:
                if status == J2534_ERR_TIMEOUT:
                    break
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
            self._validate_read_status("PassThruReadMsgs(K-Line)", status)
            if status == J2534_ERR_BUFFER_EMPTY or num.value == 0:
                if status == J2534_ERR_TIMEOUT:
                    return None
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
        allow_bridged_32bit: bool | None = None,
    ) -> None:
        self._registry_reader = registry_reader
        self._dll_loader = dll_loader
        self._allow_bridged_32bit = allow_bridged_32bit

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
        proc_bits = _process_bitness()
        if proc_bits == 64 and find_j2534_bridge_x86() is not None:
            return True, "Windows J2534 PassThru (64-bit + 32-bit bridge)"
        return True, f"Windows J2534 PassThru ({proc_bits}-bit)"

    def discover(self) -> list[DiscoveredDevice]:
        devices = discover_j2534_devices(
            registry_reader=self._registry_reader,
            allow_bridged_32bit=self._allow_bridged_32bit,
        )
        proc_bits = _process_bitness()
        out: list[DiscoveredDevice] = []
        for dev in devices:
            hint = "can" if "can" in dev.protocols else (dev.protocols[0] if dev.protocols else "can")
            vendor_suffix = f" ({dev.vendor})" if dev.vendor else ""
            bits_suffix = f" [{dev.bitness}-bit]" if dev.bitness in (32, 64) else ""
            out.append(
                DiscoveredDevice(
                    provider_id=self.provider_id,
                    interface=hint,
                    channel=dev.function_library,
                    label=f"J2534: {dev.name}{vendor_suffix}{bits_suffix}",
                    protocol_hint=hint,
                    details={
                        "name": dev.name,
                        "vendor": dev.vendor,
                        "function_library": dev.function_library,
                        "protocols": list(dev.protocols),
                        "registry_key": dev.registry_key,
                        "bitness": dev.bitness,
                        "bridged_32bit": bool(dev.bitness == 32 and proc_bits == 64),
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
