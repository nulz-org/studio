"""Pure-stdlib Windows PE bitness inspection and J2534 bridge filename constants."""

from __future__ import annotations

import os
import struct
import sys
from pathlib import Path

J2534_BRIDGE_EXE_NAME = "nulz-j2534-x86.exe"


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


__all__ = [
    "J2534_BRIDGE_EXE_NAME",
    "_process_bitness",
    "_resolve_j2534_dll_path",
    "_wow64_syswow64_candidate",
    "read_pe_bitness",
]
