"""Validation helpers for macOS arm64 application bundles (Qt plugins, icons, Mach-O)."""

from __future__ import annotations

import re
import subprocess
from pathlib import Path
from typing import TYPE_CHECKING

from nulz import PRODUCT_NAME

if TYPE_CHECKING:
    from collections.abc import Sequence

APP_NAME = PRODUCT_NAME
ALLOWED_QT_PLUGINS = frozenset(
    {
        "platforms/libqcocoa.dylib",
        "platforms/libqoffscreen.dylib",
        "iconengines/libqsvgicon.dylib",
        "imageformats/libqsvg.dylib",
    }
)
SYSTEM_DYLIB_PREFIXES = ("/System/Library/", "/usr/lib/")
_OTOOL_DEP_RE = re.compile(r"^\s+(\S+)\s+\(compatibility version ")
_RPATH_PATH_RE = re.compile(r"^\s+path\s+(\S+)\s+\(offset ")

REQUIRED_ICNS_OSTYPES = (
    b"ic11",
    b"ic12",
    b"ic07",
    b"ic13",
    b"ic08",
    b"ic14",
    b"ic09",
    b"ic10",
)
FORBIDDEN_ICNS_OSTYPES = (b"icp4", b"icp5", b"icp6")
FORBIDDEN_STOCK_ICON_NAMES = frozenset({"icon-windowed.icns", "icon-console.icns"})


def discover_qt_plugins(app_bundle: Path) -> set[str]:
    """Return the plugin-relative paths (e.g. ``platforms/libqcocoa.dylib``) in a bundle."""
    app_bundle = Path(app_bundle).resolve()
    found: set[str] = set()
    for plugins_dir in app_bundle.rglob("Qt/plugins"):
        if not plugins_dir.is_dir() or plugins_dir.is_symlink():
            continue
        for item in plugins_dir.rglob("*"):
            if item.is_file() and not item.is_symlink():
                found.add(item.relative_to(plugins_dir).as_posix())
    return found


def _parse_icns_tags(icon_file: Path) -> set[bytes]:
    raw = icon_file.read_bytes()
    if len(raw) < 16 or not raw.startswith(b"icns"):
        raise RuntimeError(f"invalid ICNS header in bundled icon: {icon_file}")
    found_tags: set[bytes] = set()
    offset = 8
    while offset + 8 <= len(raw):
        tag = raw[offset : offset + 4]
        chunk_len = int.from_bytes(raw[offset + 4 : offset + 8], "big")
        if chunk_len < 8 or offset + chunk_len > len(raw):
            raise RuntimeError(f"corrupt ICNS chunk in bundled icon: {icon_file}")
        found_tags.add(tag)
        offset += chunk_len
    return found_tags


def validate_bundle_icon(app_bundle: Path, info: dict[str, object]) -> None:
    """Require a valid PNG-native custom .icns icon and reject PyInstaller stock fallback icons."""
    resources_dir = Path(app_bundle).resolve() / "Contents/Resources"
    for stock_name in sorted(FORBIDDEN_STOCK_ICON_NAMES):
        if (resources_dir / stock_name).exists():
            raise RuntimeError(f"forbidden stock PyInstaller icon present in bundle: {stock_name}")

    icon_name = info.get("CFBundleIconFile")
    if not isinstance(icon_name, str) or not icon_name.strip():
        raise RuntimeError("Info.plist is missing CFBundleIconFile")
    normalized = icon_name.strip()
    if not normalized.lower().endswith(".icns"):
        normalized = f"{normalized}.icns"
    if normalized.lower() in FORBIDDEN_STOCK_ICON_NAMES:
        raise RuntimeError(f"Info.plist references stock PyInstaller icon: {normalized!r}")
    icon_file = resources_dir / normalized
    if not icon_file.is_file():
        raise RuntimeError(f"missing bundled macOS icon file: {icon_file}")
    found_tags = _parse_icns_tags(icon_file)
    missing_tags = [tag.decode("ascii") for tag in REQUIRED_ICNS_OSTYPES if tag not in found_tags]
    if missing_tags:
        raise RuntimeError(
            f"bundled ICNS is missing required PNG-native OSTypes: {', '.join(missing_tags)}"
        )
    forbidden_tags = [tag.decode("ascii") for tag in FORBIDDEN_ICNS_OSTYPES if tag in found_tags]
    if forbidden_tags:
        raise RuntimeError(f"bundled ICNS contains legacy OSTypes: {', '.join(forbidden_tags)}")


def validate_qt_plugins(app_bundle: Path) -> None:
    """Require the bundle to carry the exact allowed Qt plugin set."""
    found = discover_qt_plugins(app_bundle)
    if found != ALLOWED_QT_PLUGINS:
        unexpected = sorted(found - ALLOWED_QT_PLUGINS)
        missing = sorted(ALLOWED_QT_PLUGINS - found)
        raise RuntimeError(
            f"Qt plugins differ from allowlist: missing={missing} unexpected={unexpected}"
        )


def parse_otool_dependencies(output: str) -> list[str]:
    """Parse shared library install names from ``otool -L`` output."""
    deps: list[str] = []
    for line in output.splitlines()[1:]:
        match = _OTOOL_DEP_RE.match(line)
        if match is not None:
            deps.append(match.group(1))
    return deps


def parse_otool_rpaths(output: str) -> list[str]:
    """Parse ``LC_RPATH`` entries from ``otool -l`` output."""
    rpaths: list[str] = []
    in_rpath = False
    for line in output.splitlines():
        stripped = line.strip()
        if stripped.startswith("cmd "):
            in_rpath = stripped == "cmd LC_RPATH"
            continue
        if in_rpath:
            match = _RPATH_PATH_RE.match(line)
            if match is not None:
                rpaths.append(match.group(1))
                in_rpath = False
    return rpaths


def _expand_macho_path(raw: str, *, executable_dir: Path, loader_dir: Path) -> Path | None:
    if raw.startswith("@executable_path/"):
        return (executable_dir / raw[len("@executable_path/") :]).resolve()
    if raw == "@executable_path":
        return executable_dir.resolve()
    if raw.startswith("@loader_path/"):
        return (loader_dir / raw[len("@loader_path/") :]).resolve()
    if raw == "@loader_path":
        return loader_dir.resolve()
    return None


def _is_within_bundle(path: Path, bundle_root: Path) -> bool:
    try:
        path.relative_to(bundle_root)
    except ValueError:
        return False
    else:
        return True


def _resolve_rpaths(
    binary_name: str,
    all_rpaths: Sequence[str],
    bundle_root: Path,
    *,
    executable_dir: Path,
    loader_dir: Path,
) -> tuple[list[Path], list[str]]:
    resolved_rpaths: list[Path] = []
    problems: list[str] = []
    for raw_rpath in all_rpaths:
        expanded = _expand_macho_path(
            raw_rpath, executable_dir=executable_dir, loader_dir=loader_dir
        )
        if expanded is None:
            problems.append(f"{binary_name}: non-relocatable LC_RPATH {raw_rpath!r}")
        elif not _is_within_bundle(expanded, bundle_root):
            problems.append(f"{binary_name}: LC_RPATH escapes bundle: {raw_rpath!r}")
        else:
            resolved_rpaths.append(expanded)
    return resolved_rpaths, problems


def _check_single_dep(
    binary_name: str,
    dep: str,
    bundle_root: Path,
    resolved_rpaths: Sequence[Path],
    search_dirs: tuple[Path, Path],
) -> str | None:
    if dep.startswith(SYSTEM_DYLIB_PREFIXES):
        return None
    executable_dir, loader_dir = search_dirs
    if dep.startswith(("@executable_path/", "@loader_path/")):
        target = _expand_macho_path(dep, executable_dir=executable_dir, loader_dir=loader_dir)
        if target is None or not target.exists():
            return f"{binary_name}: missing bundled dependency {dep!r}"
        return (
            None
            if _is_within_bundle(target, bundle_root)
            else f"{binary_name}: dependency escapes bundle {dep!r}"
        )
    if dep.startswith("@rpath/"):
        rel = dep[len("@rpath/") :]
        matched = any(
            (candidate := (rpath_dir / rel).resolve()).exists()
            and _is_within_bundle(candidate, bundle_root)
            for rpath_dir in resolved_rpaths
        )
        return None if matched else f"{binary_name}: unresolved @rpath dependency {dep!r}"
    return f"{binary_name}: non-system absolute dependency {dep!r}"


def check_macho_dependencies(  # noqa: PLR0913
    binary: Path,
    *,
    app_bundle: Path,
    executable_dir: Path,
    dependencies: list[str],
    rpaths: list[str],
    inherited_rpaths: list[str] | None = None,
) -> list[str]:
    """Check that every Mach-O dependency resolves to system libs or inside the bundle."""
    bundle_root = app_bundle.resolve()
    loader_dir = binary.resolve().parent
    all_rpaths = [*rpaths, *(inherited_rpaths or ())]
    resolved_rpaths, problems = _resolve_rpaths(
        binary.name,
        all_rpaths,
        bundle_root,
        executable_dir=executable_dir,
        loader_dir=loader_dir,
    )
    for dep in dependencies:
        issue = _check_single_dep(
            binary.name,
            dep,
            bundle_root,
            resolved_rpaths,
            (executable_dir, loader_dir),
        )
        if issue is not None:
            problems.append(issue)
    return problems


def _is_macho_file(path: Path) -> bool:
    if path.is_symlink() or not path.is_file():
        return False
    try:
        with path.open("rb") as handle:
            magic = handle.read(4)
    except OSError:
        return False
    return magic in (
        b"\xcf\xfa\xed\xfe",  # MH_MAGIC_64
        b"\xfe\xed\xfa\xcf",  # MH_CIGAM_64
        b"\xca\xfe\xba\xbe",  # FAT_MAGIC
        b"\xbe\xba\xfe\xca",  # FAT_CIGAM
    )


def validate_macho_closure(app_bundle: Path) -> None:
    """Verify Mach-O dependency and LC_RPATH closure for the executable and Qt plugins."""
    app_bundle = Path(app_bundle).resolve()
    executable = app_bundle / "Contents/MacOS" / APP_NAME
    executable_dir = executable.parent.resolve()
    targets: list[Path] = []
    if _is_macho_file(executable):
        targets.append(executable)
    for plugins_dir in app_bundle.rglob("Qt/plugins"):
        if plugins_dir.is_dir() and not plugins_dir.is_symlink():
            targets.extend(
                item for item in sorted(plugins_dir.rglob("*.dylib")) if _is_macho_file(item)
            )
    if not targets:
        return

    exec_rpaths: list[str] = []
    if executable in targets:
        exec_l = subprocess.check_output(  # noqa: S603
            ("otool", "-l", str(executable)),  # noqa: S607
            text=True,
        )
        exec_rpaths = parse_otool_rpaths(exec_l)

    problems: list[str] = []
    for binary in targets:
        deps = parse_otool_dependencies(
            subprocess.check_output(  # noqa: S603
                ("otool", "-L", str(binary)),  # noqa: S607
                text=True,
            )
        )
        rpaths = (
            exec_rpaths
            if binary == executable
            else parse_otool_rpaths(
                subprocess.check_output(  # noqa: S603
                    ("otool", "-l", str(binary)),  # noqa: S607
                    text=True,
                )
            )
        )
        problems.extend(
            check_macho_dependencies(
                binary,
                app_bundle=app_bundle,
                executable_dir=executable_dir,
                dependencies=deps,
                rpaths=rpaths,
                inherited_rpaths=exec_rpaths if binary != executable else None,
            )
        )
    if problems:
        raise RuntimeError("Mach-O closure failed: " + "; ".join(problems[:10]))
