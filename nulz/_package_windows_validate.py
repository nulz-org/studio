"""Validation helpers for Windows x64 bundles, PE icon resources, and Qt plugins."""

from __future__ import annotations

import struct
from pathlib import Path

from nulz.transport.j2534 import J2534_BRIDGE_EXE_NAME, read_pe_bitness

ALLOWED_QT_PLUGINS = frozenset(
    {
        "platforms/qwindows.dll",
        "platforms/qoffscreen.dll",
        "styles/qmodernwindowsstyle.dll",
        "iconengines/qsvgicon.dll",
        "imageformats/qsvg.dll",
    }
)
REQUIRED_QT_PLUGINS = frozenset(
    {
        "platforms/qwindows.dll",
        "platforms/qoffscreen.dll",
        "iconengines/qsvgicon.dll",
        "imageformats/qsvg.dll",
    }
)

RT_ICON = 3
RT_GROUP_ICON = 14


def _qt_plugin_roots(app_dir: Path) -> list[Path]:
    internal = app_dir / "_internal"
    return [
        candidate
        for candidate in (
            internal / "PySide6/plugins",
            internal / "PySide6/Qt/plugins",
            app_dir / "PySide6/plugins",
            app_dir / "PySide6/Qt/plugins",
        )
        if candidate.is_dir()
    ]


def validate_qt_plugins(app_dir: Path) -> None:
    """Require only allowlisted Qt plugins and zero Qt translations."""
    app_dir = Path(app_dir).resolve()
    roots = _qt_plugin_roots(app_dir)
    if not roots:
        raise RuntimeError(f"no Qt plugins directory found inside {app_dir}")
    found: set[str] = set()
    disallowed: list[str] = []
    for root in roots:
        for item in sorted(root.rglob("*")):
            if not item.is_file():
                continue
            rel = item.relative_to(root).as_posix()
            if rel in ALLOWED_QT_PLUGINS:
                found.add(rel)
            else:
                disallowed.append(rel)
    if disallowed:
        raise RuntimeError("disallowed Qt plugins in Windows bundle: " + ", ".join(disallowed))
    missing = sorted(REQUIRED_QT_PLUGINS - found)
    if missing:
        raise RuntimeError("missing required Qt plugins in Windows bundle: " + ", ".join(missing))
    for trans in (
        app_dir / "_internal/PySide6/translations",
        app_dir / "_internal/PySide6/Qt/translations",
    ):
        if trans.is_dir() and any(trans.rglob("*")):
            raise RuntimeError(f"unexpected Qt translations directory: {trans}")


def _pe_header_layout(raw: bytes) -> tuple[int, int, int, int] | None:
    if len(raw) < 0x40 or raw[:2] != b"MZ":
        return None
    pe_offset = struct.unpack_from("<I", raw, 0x3C)[0]
    if pe_offset + 24 > len(raw) or raw[pe_offset : pe_offset + 4] != b"PE\x00\x00":
        return None
    num_sections = struct.unpack_from("<H", raw, pe_offset + 6)[0]
    opt_header_size = struct.unpack_from("<H", raw, pe_offset + 20)[0]
    opt_offset = pe_offset + 24
    if opt_offset + opt_header_size > len(raw) or opt_header_size < 112:
        return None
    magic = struct.unpack_from("<H", raw, opt_offset)[0]
    if magic not in (0x20B, 0x10B):
        return None
    data_dir_offset = opt_offset + (112 if magic == 0x20B else 96)
    return num_sections, opt_offset, opt_header_size, data_dir_offset


def _pe_resource_table_offset(raw: bytes) -> int | None:
    layout = _pe_header_layout(raw)
    if layout is None:
        return None
    num_sections, opt_offset, opt_header_size, data_dir_offset = layout
    rsrc_dir_entry = data_dir_offset + 2 * 8
    if rsrc_dir_entry + 8 > len(raw):
        return None
    rsrc_rva, rsrc_size = struct.unpack_from("<II", raw, rsrc_dir_entry)
    if rsrc_rva == 0 or rsrc_size < 16:
        return None
    sections_offset = opt_offset + opt_header_size
    for idx in range(num_sections):
        sec_off = sections_offset + idx * 40
        if sec_off + 40 > len(raw):
            break
        vsize, vaddr, raw_size, raw_ptr = struct.unpack_from("<IIII", raw, sec_off + 8)
        if vaddr <= rsrc_rva < vaddr + max(vsize, raw_size):
            return int(raw_ptr + (rsrc_rva - vaddr))
    return None


def pe_has_icon_resource(path: Path) -> bool:
    """Return True if a Windows PE executable contains an RT_GROUP_ICON resource entry."""
    raw = Path(path).read_bytes()
    rsrc_file_offset = _pe_resource_table_offset(raw)
    if rsrc_file_offset is None or rsrc_file_offset + 16 > len(raw):
        return False
    num_named, num_id = struct.unpack_from("<HH", raw, rsrc_file_offset + 12)
    entries_start = rsrc_file_offset + 16 + num_named * 8
    found_ids: set[int] = set()
    for idx in range(num_id):
        entry_off = entries_start + idx * 8
        if entry_off + 8 > len(raw):
            break
        found_ids.add(struct.unpack_from("<I", raw, entry_off)[0])
    return RT_GROUP_ICON in found_ids and RT_ICON in found_ids


def _is_full_pe_image(path: Path) -> bool:
    raw = Path(path).read_bytes()
    if len(raw) < 0x40 or raw[:2] != b"MZ":
        return False
    pe_offset = struct.unpack_from("<I", raw, 0x3C)[0]
    return pe_offset + 4 <= len(raw) and raw[pe_offset : pe_offset + 4] == b"PE\x00\x00"


def validate_ico_file(path: Path) -> None:
    """Require a valid multi-size PNG ICO file."""
    if not path.is_file():
        raise RuntimeError(f"failed to generate Windows application icon: {path}")
    raw = path.read_bytes()
    if len(raw) < 22:
        raise RuntimeError(f"Windows application icon is too small: {path}")
    reserved, icon_type, count = struct.unpack_from("<HHH", raw, 0)
    if reserved != 0 or icon_type != 1 or count < 6:
        raise RuntimeError(
            f"invalid Windows ICO header in {path} "
            f"(reserved={reserved}, type={icon_type}, count={count})"
        )


def _validate_bundled_version_file(internal: Path, expected_version: str | None) -> None:
    version_file = internal / "nulz/_version.txt"
    if not version_file.is_file():
        raise RuntimeError(f"missing bundled version file: {version_file}")
    if expected_version is not None:
        baked = version_file.read_text(encoding="utf-8-sig").strip()
        if baked != expected_version:
            raise RuntimeError(
                f"bundled version file mismatch: expected {expected_version!r}, got {baked!r}"
            )


def validate_bundle_contents(
    app_dir: Path,
    *,
    app_exe_name: str,
    data_files: tuple[tuple[Path, str], ...],
    expected_version: str | None = None,
) -> Path:
    """Validate executable, bundled data schemas, icon resources, and Qt plugin allowlist."""
    app_dir = Path(app_dir).resolve()
    executable = app_dir / app_exe_name
    if not executable.is_file():
        raise RuntimeError(f"PyInstaller did not produce {executable}")
    if _is_full_pe_image(executable) and not pe_has_icon_resource(executable):
        raise RuntimeError(f"Windows executable is missing embedded icon resources: {executable}")
    internal = app_dir / "_internal"
    for source, destination in data_files:
        expected = internal / destination / source.name
        if not expected.is_file():
            raise RuntimeError(f"missing bundled data file: {expected}")
    _validate_bundled_version_file(internal, expected_version)
    bundled_libusb = internal / "libusb_package/libusb-1.0.dll"
    if not bundled_libusb.is_file():
        raise RuntimeError(f"missing bundled libusb library: {bundled_libusb}")
    bundled_bridge = internal / "nulz/transport" / J2534_BRIDGE_EXE_NAME
    if not bundled_bridge.is_file():
        raise RuntimeError(f"missing bundled 32-bit J2534 bridge: {bundled_bridge}")
    bridge_bits = read_pe_bitness(str(bundled_bridge))
    if bridge_bits != 32:
        raise RuntimeError(
            f"bundled J2534 bridge {bundled_bridge} must be 32-bit PE, got {bridge_bits}-bit"
        )
    validate_qt_plugins(app_dir)
    return executable
