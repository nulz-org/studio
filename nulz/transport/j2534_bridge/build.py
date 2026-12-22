"""Build helper for the 32-bit Windows SAE J2534 PassThru bridge executable."""

from __future__ import annotations

import argparse
import contextlib
import shutil
import subprocess
import sys
from pathlib import Path

BRIDGE_DIR = Path(__file__).resolve().parent
BRIDGE_SOURCE = BRIDGE_DIR / "j2534_bridge.c"
BRIDGE_EXE_NAME = "nulz-j2534-x86.exe"
DEFAULT_OUTPUT = BRIDGE_DIR / BRIDGE_EXE_NAME

_VSWHERE_CANDIDATES: tuple[Path, ...] = (
    Path(r"C:\Program Files (x86)\Microsoft Visual Studio\Installer\vswhere.exe"),
    Path(r"C:\Program Files\Microsoft Visual Studio\Installer\vswhere.exe"),
)

_VCVARS32_REL_PATHS: tuple[str, ...] = (
    r"VC\Auxiliary\Build\vcvars32.bat",
    r"VC\Auxiliary\Build\vcvarsall.bat",
)


def _find_vswhere() -> Path | None:
    found = shutil.which("vswhere.exe") or shutil.which("vswhere")
    if found is not None and found:
        return Path(found)
    for cand in _VSWHERE_CANDIDATES:
        if cand.is_file():
            return cand
    return None


def _no_window_flags() -> int:
    if sys.platform == "win32":
        return int(getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000))
    return 0


def _vswhere_roots() -> list[Path]:
    vswhere = _find_vswhere()
    if vswhere is None:
        return []
    proc = subprocess.run(  # noqa: S603
        [
            str(vswhere),
            "-latest",
            "-products",
            "*",
            "-requires",
            "Microsoft.VisualStudio.Component.VC.Tools.x86.x64",
            "-property",
            "installationPath",
        ],
        capture_output=True,
        text=True,
        check=False,
        creationflags=_no_window_flags(),
    )
    if proc.returncode != 0:
        return []
    return [Path(raw) for line in proc.stdout.splitlines() if (raw := line.strip())]


def _standard_vs_roots() -> list[Path]:
    roots: list[Path] = []
    for year in ("2022", "2019"):
        for edition in ("Enterprise", "Professional", "Community", "BuildTools"):
            for base in (r"C:\Program Files", r"C:\Program Files (x86)"):
                cand = Path(rf"{base}\Microsoft Visual Studio\{year}\{edition}")
                if cand.is_dir():
                    roots.append(cand)
    return roots


def find_msvc_vcvars32() -> tuple[Path, tuple[str, ...]] | None:
    """Locate Visual Studio's x86 build environment script on Windows."""
    roots = _vswhere_roots() + _standard_vs_roots()
    for root in roots:
        vcvars32 = root / _VCVARS32_REL_PATHS[0]
        if vcvars32.is_file():
            return (vcvars32, ())
        vcvarsall = root / _VCVARS32_REL_PATHS[1]
        if vcvarsall.is_file():
            return (vcvarsall, ("x86",))
    return None


def find_mingw32_gcc() -> Path | None:
    """Locate an i686-w64-mingw32 C compiler if available."""
    for name in ("i686-w64-mingw32-gcc", "i686-w64-mingw32-gcc.exe"):
        found = shutil.which(name)
        if found is not None and found:
            return Path(found)
    return None


def _run_checked(cmd: list[str] | str, *, cwd: Path, shell: bool = False) -> None:
    res = subprocess.run(  # noqa: S603
        cmd,
        cwd=str(cwd),
        shell=shell,
        capture_output=True,
        text=True,
        check=False,
        creationflags=_no_window_flags(),
    )
    if res.returncode != 0:
        detail = (res.stderr or res.stdout or "").strip()
        raise RuntimeError(f"J2534 bridge compilation failed (rc={res.returncode}): {detail}")


def _build_with_msvc(src: Path, out: Path, tmp_out: Path) -> bool:
    vc = find_msvc_vcvars32()
    if vc is None:
        return False
    vcvars_path, vcvars_args = vc
    obj_path = out.with_name(f".{out.stem}.obj")
    bat_path = out.with_name(f".{out.stem}.build.cmd")
    vcvars_call = f'call "{vcvars_path}"'
    if vcvars_args:
        vcvars_call += " " + " ".join(vcvars_args)
    bat_path.write_text(
        "\r\n".join(
            (
                "@echo off",
                f"{vcvars_call} || exit /b 1",
                (
                    "cl.exe /nologo /O2 /W4 /WX /MT /D_CRT_SECURE_NO_WARNINGS "
                    f'/Fo:"{obj_path}" /Fe:"{tmp_out}" "{src}" kernel32.lib'
                ),
            )
        )
        + "\r\n",
        encoding="utf-8",
    )
    try:
        _run_checked(["cmd.exe", "/d", "/c", str(bat_path)], cwd=out.parent)
    finally:
        for artifact in (obj_path, bat_path):
            if artifact.exists():
                with contextlib.suppress(OSError):
                    artifact.unlink()
    return True


def _build_with_mingw(src: Path, out: Path, tmp_out: Path) -> bool:
    gcc = find_mingw32_gcc()
    if gcc is None:
        return False
    _run_checked(
        [
            str(gcc),
            "-O2",
            "-Wall",
            "-Wextra",
            "-Werror",
            "-std=c99",
            "-static",
            "-o",
            str(tmp_out),
            str(src),
            "-lkernel32",
        ],
        cwd=out.parent,
    )
    return True


def _verify_bridge_binary(tmp_out: Path) -> None:
    from nulz.transport.j2534 import read_pe_bitness  # noqa: PLC0415

    if not tmp_out.is_file():
        raise RuntimeError(f"Compiler did not produce {tmp_out}")
    bits = read_pe_bitness(str(tmp_out))
    if bits != 32:
        tmp_out.unlink(missing_ok=True)
        raise RuntimeError(f"Expected 32-bit PE executable for J2534 bridge, got {bits}-bit")

    if sys.platform == "win32":
        ping = subprocess.run(  # noqa: S603
            [str(tmp_out), "--ping"],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
            creationflags=_no_window_flags(),
        )
        if ping.returncode != 0 or "32-bit" not in (ping.stdout or ""):
            tmp_out.unlink(missing_ok=True)
            raise RuntimeError(
                f"J2534 bridge --ping failed (rc={ping.returncode}): "
                f"{ping.stdout!r} {ping.stderr!r}"
            )


def build_bridge_x86(
    output: Path = DEFAULT_OUTPUT,
    *,
    source: Path = BRIDGE_SOURCE,
    compiler: str = "auto",
) -> Path:
    """Compile ``j2534_bridge.c`` into a 32-bit Windows PE executable and verify it."""
    src = Path(source).resolve()
    if not src.is_file():
        raise FileNotFoundError(f"J2534 bridge source not found: {src}")
    out = Path(output).resolve()
    out.parent.mkdir(parents=True, exist_ok=True)
    tmp_out = out.with_name(f".{out.name}.tmp.exe")
    if tmp_out.exists():
        tmp_out.unlink()

    mode = (compiler or "auto").strip().lower()
    built = False

    if mode in ("auto", "msvc") and sys.platform == "win32":
        built = _build_with_msvc(src, out, tmp_out)
        if not built and mode == "msvc":
            raise RuntimeError("MSVC x86 toolchain (vcvars32.bat / vcvarsall.bat) was not found")

    if not built and mode in ("auto", "mingw"):
        built = _build_with_mingw(src, out, tmp_out)
        if not built and mode == "mingw":
            raise RuntimeError("i686-w64-mingw32-gcc was not found in PATH")

    if not built:
        raise RuntimeError(
            "No 32-bit Windows C compiler found "
            "(install MSVC x86 Build Tools or i686-w64-mingw32-gcc)"
        )

    _verify_bridge_binary(tmp_out)
    tmp_out.replace(out)
    return out


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--output",
        type=Path,
        default=DEFAULT_OUTPUT,
        help="Destination path for nulz-j2534-x86.exe",
    )
    parser.add_argument(
        "--compiler",
        choices=("auto", "msvc", "mingw"),
        default="auto",
        help="Preferred 32-bit Windows C compiler",
    )
    args = parser.parse_args(argv)
    out = build_bridge_x86(args.output, compiler=args.compiler)
    sys.stdout.write(f"status=PASS output={out} bytes={out.stat().st_size}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
