"""Deterministic 2-pass palette GIF encoder and pure-Python GIF89a inspector."""

from __future__ import annotations

import hashlib
import shutil
import struct
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from collections.abc import Sequence

DEFAULT_FPS = 6
DEFAULT_WIDTH = 1200
DEFAULT_MAX_COLORS = 224


@dataclass(frozen=True, slots=True)
class EncodeOptions:
    """Deterministic GIF encoding parameters."""

    fps: int = DEFAULT_FPS
    width: int = DEFAULT_WIDTH
    max_colors: int = DEFAULT_MAX_COLORS
    ffmpeg_bin: str | None = None


@dataclass(frozen=True, slots=True)
class GifMetadata:
    """Parsed structural summary and digest of an encoded GIF file."""

    width: int
    height: int
    frames: int
    duration_seconds: float
    size_bytes: int
    sha256: str


def _skip_subblocks(data: bytes, pos: int) -> int:
    n = len(data)
    while pos < n:
        block_size = data[pos]
        pos += 1
        if block_size == 0:
            return pos
        pos += block_size
    return n


def _skip_extension(raw: bytes, pos: int) -> tuple[int, int | None]:
    n = len(raw)
    if pos >= n:
        return n, None
    label = raw[pos]
    pos += 1
    if label == 0xF9 and pos + 5 <= n and raw[pos] == 4:
        delay_cs = struct.unpack_from("<H", raw, pos + 2)[0]
        return pos + 6, delay_cs
    return _skip_subblocks(raw, pos), None


def _skip_image_descriptor(raw: bytes, pos: int) -> tuple[int, bool]:
    n = len(raw)
    if pos + 9 > n:
        return n, False
    img_packed = raw[pos + 8]
    pos += 9
    if img_packed & 0x80:
        lct_entries = 1 << ((img_packed & 0x07) + 1)
        pos += 3 * lct_entries
    pos += 1  # LZW minimum code size
    return _skip_subblocks(raw, pos), True


def inspect_gif(gif_path: Path) -> GifMetadata:
    """Parse GIF87a/GIF89a dimensions, frame count, duration, size, and SHA-256."""
    raw = gif_path.read_bytes()
    if len(raw) < 13 or raw[:6] not in {b"GIF87a", b"GIF89a"}:
        raise ValueError(f"Not a valid GIF file: {gif_path}")

    width, height, packed = struct.unpack_from("<HHB", raw, 6)
    pos = 13 + (3 * (1 << ((packed & 0x07) + 1)) if packed & 0x80 else 0)

    frames = 0
    total_cs = 0
    pending_delay_cs = 0
    n = len(raw)
    while pos < n:
        marker = raw[pos]
        pos += 1
        if marker == 0x3B:
            break
        if marker == 0x21:
            pos, delay = _skip_extension(raw, pos)
            if delay is not None:
                pending_delay_cs = delay
        elif marker == 0x2C:
            pos, parsed = _skip_image_descriptor(raw, pos)
            if not parsed:
                break
            frames += 1
            total_cs += pending_delay_cs
            pending_delay_cs = 0
        else:
            break

    return GifMetadata(
        width=width,
        height=height,
        frames=frames,
        duration_seconds=round(total_cs / 100.0, 2),
        size_bytes=len(raw),
        sha256=hashlib.sha256(raw).hexdigest(),
    )


def collect_png_frames(frames_dir: Path) -> list[Path]:
    """Return deterministically sorted PNG frames inside ``frames_dir``."""
    if not frames_dir.is_dir():
        raise FileNotFoundError(f"Frames directory does not exist: {frames_dir}")
    paths = sorted(p for p in frames_dir.rglob("*.png") if p.is_file())
    if not paths:
        raise ValueError(f"No PNG frames found under {frames_dir}")
    return paths


def encode_demo_gif(
    frame_paths: Sequence[Path],
    out_path: Path,
    *,
    options: EncodeOptions | None = None,
) -> dict[str, Any]:
    """Encode ordered PNG frames into a bit-exact 2-pass palette GIF via ``ffmpeg``."""
    opts = options if options is not None else EncodeOptions()
    if not frame_paths:
        raise ValueError("Cannot encode GIF from an empty frame list")
    if not 1 <= opts.fps <= 50:
        raise ValueError(f"fps must be in 1..50, got {opts.fps}")
    if opts.width < 64:
        raise ValueError(f"width must be >= 64, got {opts.width}")
    if not 2 <= opts.max_colors <= 256:
        raise ValueError(f"max_colors must be in 2..256, got {opts.max_colors}")

    resolved_ffmpeg = opts.ffmpeg_bin or shutil.which("ffmpeg")
    if resolved_ffmpeg is None or not resolved_ffmpeg:
        raise RuntimeError(
            "ffmpeg is required to encode docs/assets/demo.gif deterministically "
            "(install via Homebrew: brew install ffmpeg)"
        )

    out_path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="nulz-demo-gif-") as tmp_str:
        tmp_dir = Path(tmp_str)
        for idx, src in enumerate(frame_paths):
            dst = tmp_dir / f"frame_{idx:05d}.png"
            try:
                dst.symlink_to(src.resolve())
            except OSError:
                shutil.copyfile(src, dst)

        palette_path = tmp_dir / "palette.png"
        pattern = str(tmp_dir / "frame_%05d.png")
        scale_filter = f"scale={opts.width}:-1:flags=lanczos+accurate_rnd+full_chroma_int+bitexact"

        cmd_pal = [
            resolved_ffmpeg,
            "-y",
            "-v",
            "error",
            "-threads",
            "1",
            "-framerate",
            str(opts.fps),
            "-i",
            pattern,
            "-filter_threads",
            "1",
            "-filter_complex_threads",
            "1",
            "-vf",
            f"{scale_filter},palettegen=max_colors={opts.max_colors}:stats_mode=diff",
            "-fflags",
            "+bitexact",
            "-flags:v",
            "+bitexact",
            str(palette_path),
        ]
        res_pal = subprocess.run(cmd_pal, capture_output=True, text=True, check=False)
        if res_pal.returncode != 0:
            raise RuntimeError(f"ffmpeg palettegen failed: {res_pal.stderr.strip()}")

        cmd_gif = [
            resolved_ffmpeg,
            "-y",
            "-v",
            "error",
            "-threads",
            "1",
            "-framerate",
            str(opts.fps),
            "-i",
            pattern,
            "-i",
            str(palette_path),
            "-filter_threads",
            "1",
            "-filter_complex_threads",
            "1",
            "-lavfi",
            (
                f"[0:v]{scale_filter}[scaled];"
                "[scaled][1:v]paletteuse=dither=bayer:bayer_scale=3:diff_mode=rectangle"
            ),
            "-fflags",
            "+bitexact",
            "-flags:v",
            "+bitexact",
            "-loop",
            "0",
            str(out_path),
        ]
        res_gif = subprocess.run(cmd_gif, capture_output=True, text=True, check=False)
        if res_gif.returncode != 0:
            raise RuntimeError(f"ffmpeg paletteuse failed: {res_gif.stderr.strip()}")

    meta = inspect_gif(out_path)
    return {
        "output_path": str(out_path),
        "encoder": "ffmpeg",
        "width": meta.width,
        "height": meta.height,
        "frames": meta.frames,
        "fps": opts.fps,
        "max_colors": opts.max_colors,
        "duration_seconds": meta.duration_seconds,
        "size_bytes": meta.size_bytes,
        "sha256": meta.sha256,
    }
