"""In-process ctypes and out-of-process 32-bit bridge API clients for SAE J2534-1."""

from __future__ import annotations

import contextlib
import ctypes
import os
import struct
import subprocess
import sys
import threading
from pathlib import Path
from typing import TYPE_CHECKING, Any

from nulz.transport.base import TransportError
from nulz.transport.j2534_defs import (
    _J2534_CAN_BATCH_SIZE,
    _RPC_MAX_FRAME_LEN,
    _RPC_OP_CLOSE,
    _RPC_OP_CONNECT,
    _RPC_OP_DISCONNECT,
    _RPC_OP_GET_LAST_ERROR,
    _RPC_OP_IOCTL,
    _RPC_OP_LOAD_DLL,
    _RPC_OP_OPEN,
    _RPC_OP_READ_MSGS,
    _RPC_OP_SHUTDOWN,
    _RPC_OP_START_MSG_FILTER,
    _RPC_OP_STOP_MSG_FILTER,
    _RPC_OP_WRITE_MSGS,
    J2534_BRIDGE_EXE_NAME,
    J2534_ERR_BUFFER_EMPTY,
    J2534_IOCTL_FAST_INIT,
    J2534_IOCTL_FIVE_BAUD_INIT,
    J2534_IOCTL_GET_CONFIG,
    J2534_IOCTL_READ_PROG_VOLTAGE,
    J2534_IOCTL_READ_VBATT,
    J2534_IOCTL_SET_CONFIG,
    J2534_STATUS_NOERROR,
    PASSTHRU_MSG,
    _extract_msg_bytes,
    _process_bitness,
    _resolve_j2534_dll_path,
    read_pe_bitness,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence


class _CtypesJ2534Api:
    """Thin ctypes adapter around a loaded Windows PassThru DLL."""

    def __init__(self, dll_path: str) -> None:
        resolved_path = _resolve_j2534_dll_path(dll_path)
        dll_bits = read_pe_bitness(resolved_path)
        proc_bits = _process_bitness()
        if dll_bits is not None and dll_bits != proc_bits:
            raise TransportError(
                f"J2534 DLL {resolved_path!r} is {dll_bits}-bit, "
                f"incompatible with {proc_bits}-bit Python"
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
            lib: Any = ctypes.WinDLL(resolved_path)  # type: ignore[attr-defined]
        else:
            lib = ctypes.CDLL(resolved_path)
        self._lib = lib
        self._batch_lock = threading.Lock()
        self._batch_buf: Any = None

    def close_api(self) -> None:
        handle = self._dll_dir_handle
        self._dll_dir_handle = None
        if handle is not None:
            with contextlib.suppress(Exception):
                handle.close()

    def PassThruOpen(  # noqa: N802
        self,
        name_ptr: Any,  # noqa: ANN401
        device_id_ptr: Any,  # noqa: ANN401
    ) -> int:
        return int(self._lib.PassThruOpen(name_ptr, device_id_ptr))

    def PassThruClose(self, device_id: int) -> int:  # noqa: N802
        return int(self._lib.PassThruClose(ctypes.c_uint32(device_id)))

    def PassThruConnect(  # noqa: N802
        self,
        device_id: int,
        protocol_id: int,
        flags: int,
        baudrate: int,
        channel_id_ptr: Any,  # noqa: ANN401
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

    def PassThruDisconnect(self, channel_id: int) -> int:  # noqa: N802
        return int(self._lib.PassThruDisconnect(ctypes.c_uint32(channel_id)))

    def PassThruReadMsgs(  # noqa: N802
        self,
        channel_id: int,
        msgs_ptr: Any,  # noqa: ANN401
        num_msgs_ptr: Any,  # noqa: ANN401
        timeout_ms: int,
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

    def PassThruWriteMsgs(  # noqa: N802
        self,
        channel_id: int,
        msgs_ptr: Any,  # noqa: ANN401
        num_msgs_ptr: Any,  # noqa: ANN401
        timeout_ms: int,
    ) -> int:
        return int(
            self._lib.PassThruWriteMsgs(
                ctypes.c_uint32(channel_id),
                msgs_ptr,
                num_msgs_ptr,
                ctypes.c_uint32(timeout_ms),
            )
        )

    def PassThruStartMsgFilter(  # noqa: N802, PLR0913, PLR0917
        self,
        channel_id: int,
        filter_type: int,
        mask_msg_ptr: Any,  # noqa: ANN401
        pattern_msg_ptr: Any,  # noqa: ANN401
        flow_control_msg_ptr: Any,  # noqa: ANN401
        filter_id_ptr: Any,  # noqa: ANN401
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

    def PassThruStopMsgFilter(self, channel_id: int, filter_id: int) -> int:  # noqa: N802
        return int(
            self._lib.PassThruStopMsgFilter(
                ctypes.c_uint32(channel_id),
                ctypes.c_uint32(filter_id),
            )
        )

    def PassThruIoctl(  # noqa: N802
        self,
        channel_id: int,
        ioctl_id: int,
        input_ptr: Any,  # noqa: ANN401
        output_ptr: Any,  # noqa: ANN401
    ) -> int:
        return int(
            self._lib.PassThruIoctl(
                ctypes.c_uint32(channel_id),
                ctypes.c_uint32(ioctl_id),
                input_ptr,
                output_ptr,
            )
        )

    def PassThruGetLastError(self, err_buf: Any) -> int:  # noqa: N802, ANN401
        fn = getattr(self._lib, "PassThruGetLastError", None)
        if fn is None:
            return J2534_STATUS_NOERROR
        return int(fn(err_buf))


def _deref_ctypes(ptr: Any) -> Any:  # noqa: ANN401
    """Unwrap a ctypes ``byref`` argument or ``pointer`` instance."""
    if ptr is None:
        return None
    if hasattr(ptr, "_obj"):
        return ptr._obj  # noqa: SLF001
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


def _bridge_creationflags() -> int:
    if sys.platform == "win32":
        return int(getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000))
    return 0


def _default_find_j2534_bridge_x86() -> Path | None:
    from nulz.transport.j2534 import find_j2534_bridge_x86  # noqa: PLC0415

    return find_j2534_bridge_x86()


class _SubprocessJ2534Api:
    """Out-of-process 32-bit J2534 PassThru client speaking binary RPC over stdio."""

    def __init__(
        self,
        dll_path: str,
        *,
        bridge_command: Sequence[str] | None = None,
        bridge_finder: Callable[[], Path | None] | None = None,
    ) -> None:
        resolved_dll = _resolve_j2534_dll_path(dll_path)
        if bridge_command is None:
            finder = _default_find_j2534_bridge_x86 if bridge_finder is None else bridge_finder
            exe = finder()
            if exe is None:
                raise TransportError(
                    f"J2534 DLL {resolved_dll!r} is 32-bit, and the 32-bit bridge helper "
                    f"({J2534_BRIDGE_EXE_NAME}) was not found"
                )
            cmd = [str(exe)]
        else:
            cmd = [str(part) for part in bridge_command]

        self._lock = threading.Lock()
        try:
            self._proc: subprocess.Popen[bytes] | None = subprocess.Popen(  # noqa: S603
                cmd,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                bufsize=0,
                creationflags=_bridge_creationflags(),
            )
        except OSError as exc:
            raise TransportError(f"failed to start 32-bit J2534 bridge {cmd!r}: {exc}") from exc

        try:
            self._load_dll_via_bridge(resolved_dll)
        except Exception:
            self.close_api()
            raise

    def _load_dll_via_bridge(self, resolved_dll: str) -> None:
        path_bytes = resolved_dll.encode("utf-8")
        st, body = self._rpc(_RPC_OP_LOAD_DLL, struct.pack("<I", len(path_bytes)) + path_bytes)
        if st != 0:
            detail, _ = _decode_rpc_str(body, 0)
            raise TransportError(
                f"failed to load 32-bit J2534 DLL {resolved_dll!r} via bridge: "
                f"{detail or f'status={st}'}"
            )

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

    def _rpc_locked(
        self, proc: subprocess.Popen[bytes], opcode: int, payload: bytes = b""
    ) -> tuple[int, bytes]:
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

    @staticmethod
    def _terminate_proc(proc: subprocess.Popen[bytes]) -> None:
        try:
            proc.wait(timeout=1.0)
        except Exception:  # noqa: BLE001
            try:
                proc.terminate()
                proc.wait(timeout=1.0)
            except Exception:  # noqa: BLE001
                with contextlib.suppress(Exception):
                    proc.kill()

    def close_api(self) -> None:
        acquired = self._lock.acquire(timeout=0.5)
        try:
            proc = self._proc
            self._proc = None
            if proc is None:
                return
            if acquired and proc.poll() is None:
                with contextlib.suppress(Exception):
                    self._rpc_locked(proc, _RPC_OP_SHUTDOWN)
        finally:
            if acquired:
                self._lock.release()
        for stream in (proc.stdin, proc.stdout):
            if stream is not None:
                with contextlib.suppress(Exception):
                    stream.close()
        self._terminate_proc(proc)

    def _require_j2534_status(self, call_name: str, status: int, body: bytes) -> int:
        if status < 0:
            detail, _ = _decode_rpc_str(body, 0)
            raise TransportError(
                f"32-bit J2534 bridge {call_name} error ({status})"
                + (f": {detail}" if detail else "")
            )
        return status

    def PassThruOpen(  # noqa: N802
        self,
        name_ptr: Any,  # noqa: ANN401
        device_id_ptr: Any,  # noqa: ANN401
    ) -> int:
        if name_ptr is None:
            req = b"\x00"
        else:
            raw = (
                bytes(name_ptr)
                if isinstance(name_ptr, (bytes, bytearray))
                else str(name_ptr).encode("utf-8")
            )
            req = b"\x01" + struct.pack("<I", len(raw)) + raw
        st, body = self._rpc(_RPC_OP_OPEN, req)
        st = self._require_j2534_status("PassThruOpen", st, body)
        if len(body) >= 4:
            target = _deref_ctypes(device_id_ptr)
            if target is not None:
                target.value = struct.unpack_from("<I", body, 0)[0]
        return st

    def PassThruClose(self, device_id: int) -> int:  # noqa: N802
        st, body = self._rpc(_RPC_OP_CLOSE, struct.pack("<I", int(device_id)))
        return self._require_j2534_status("PassThruClose", st, body)

    def PassThruConnect(  # noqa: N802
        self,
        device_id: int,
        protocol_id: int,
        flags: int,
        baudrate: int,
        channel_id_ptr: Any,  # noqa: ANN401
    ) -> int:
        req = struct.pack("<4I", int(device_id), int(protocol_id), int(flags), int(baudrate))
        st, body = self._rpc(_RPC_OP_CONNECT, req)
        st = self._require_j2534_status("PassThruConnect", st, body)
        if len(body) >= 4:
            target = _deref_ctypes(channel_id_ptr)
            if target is not None:
                target.value = struct.unpack_from("<I", body, 0)[0]
        return st

    def PassThruDisconnect(self, channel_id: int) -> int:  # noqa: N802
        st, body = self._rpc(_RPC_OP_DISCONNECT, struct.pack("<I", int(channel_id)))
        return self._require_j2534_status("PassThruDisconnect", st, body)

    def PassThruReadMsgs(  # noqa: N802
        self,
        channel_id: int,
        msgs_ptr: Any,  # noqa: ANN401
        num_msgs_ptr: Any,  # noqa: ANN401
        timeout_ms: int,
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

    def PassThruWriteMsgs(  # noqa: N802
        self,
        channel_id: int,
        msgs_ptr: Any,  # noqa: ANN401
        num_msgs_ptr: Any,  # noqa: ANN401
        timeout_ms: int,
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

    def PassThruStartMsgFilter(  # noqa: N802, PLR0913, PLR0917
        self,
        channel_id: int,
        filter_type: int,
        mask_msg_ptr: Any,  # noqa: ANN401
        pattern_msg_ptr: Any,  # noqa: ANN401
        flow_control_msg_ptr: Any,  # noqa: ANN401
        filter_id_ptr: Any,  # noqa: ANN401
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

    def PassThruStopMsgFilter(self, channel_id: int, filter_id: int) -> int:  # noqa: N802
        st, body = self._rpc(
            _RPC_OP_STOP_MSG_FILTER, struct.pack("<2I", int(channel_id), int(filter_id))
        )
        return self._require_j2534_status("PassThruStopMsgFilter", st, body)

    def _ioctl_config(
        self,
        parts: list[bytes],
        iid: int,
        in_obj: Any,  # noqa: ANN401
    ) -> int:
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

    def _ioctl_five_baud_init(
        self,
        parts: list[bytes],
        in_obj: Any,  # noqa: ANN401
        out_obj: Any,  # noqa: ANN401
    ) -> int:
        in_len = int(in_obj.NumOfBytes) if in_obj is not None else 0
        in_bytes = bytes(in_obj.BytePtr[i] for i in range(in_len)) if in_len > 0 else b""
        out_cap = (
            int(out_obj.NumOfBytes) if (out_obj is not None and int(out_obj.NumOfBytes) > 0) else 2
        )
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

    def _ioctl_fast_init(
        self,
        parts: list[bytes],
        in_obj: Any,  # noqa: ANN401
        out_obj: Any,  # noqa: ANN401
    ) -> int:
        if not isinstance(in_obj, PASSTHRU_MSG):
            raise TransportError("FAST_INIT requires a PASSTHRU_MSG input")
        parts.append(_encode_rpc_msg(in_obj))
        st, body = self._rpc(_RPC_OP_IOCTL, b"".join(parts))
        st = self._require_j2534_status("PassThruIoctl", st, body)
        if isinstance(out_obj, PASSTHRU_MSG) and len(body) >= 24:
            rx_msg, _ = _decode_rpc_msg(body, 0)
            _copy_passthru_msg(out_obj, rx_msg)
        return st

    def PassThruIoctl(  # noqa: N802
        self,
        channel_id: int,
        ioctl_id: int,
        input_ptr: Any,  # noqa: ANN401
        output_ptr: Any,  # noqa: ANN401
    ) -> int:
        iid = int(ioctl_id)
        parts = [struct.pack("<2I", int(channel_id), iid)]
        in_obj = _deref_ctypes(input_ptr)
        out_obj = _deref_ctypes(output_ptr)

        if iid in (J2534_IOCTL_GET_CONFIG, J2534_IOCTL_SET_CONFIG):
            return self._ioctl_config(parts, iid, in_obj)
        if iid in (J2534_IOCTL_READ_VBATT, J2534_IOCTL_READ_PROG_VOLTAGE):
            st, body = self._rpc(_RPC_OP_IOCTL, b"".join(parts))
            st = self._require_j2534_status("PassThruIoctl", st, body)
            if out_obj is not None and len(body) >= 4:
                out_obj.value = struct.unpack_from("<I", body, 0)[0]
            return st
        if iid == J2534_IOCTL_FIVE_BAUD_INIT:
            return self._ioctl_five_baud_init(parts, in_obj, out_obj)
        if iid == J2534_IOCTL_FAST_INIT:
            return self._ioctl_fast_init(parts, in_obj, out_obj)

        st, body = self._rpc(_RPC_OP_IOCTL, b"".join(parts))
        return self._require_j2534_status("PassThruIoctl", st, body)

    def PassThruGetLastError(self, err_buf: Any) -> int:  # noqa: N802, ANN401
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


__all__ = [
    "_CtypesJ2534Api",
    "_SubprocessJ2534Api",
]
