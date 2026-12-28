"""Deterministic offscreen generator for docs/assets/demo.gif.

Renders the 4 flagship nulz studio showcase scenes offscreen with a synthetic
manual clock, isolated plugin host, simulated ECU Live RAM overlays, and
synchronous replay seeks, then encodes a bit-exact 2-pass palette GIF via
``ffmpeg``.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
SDK_SRC = ROOT / "packages" / "nulz-studio-sdk" / "src"
for _entry in (str(SDK_SRC), str(ROOT)):
    if _entry not in sys.path:
        sys.path.insert(0, _entry)

from scripts._demo_gif.encoder import (  # noqa: E402
    DEFAULT_FPS,
    DEFAULT_MAX_COLORS,
    DEFAULT_WIDTH,
    EncodeOptions,
    collect_png_frames,
    encode_demo_gif,
)
from scripts._demo_gif.scenes import (  # noqa: E402
    DEMO_SCENES,
    configure_deterministic_qt_env,
    resolve_scenes,
)

DEFAULT_OUTPUT_GIF = ROOT / "docs" / "assets" / "demo.gif"
DEFAULT_FRAMES_DIR = ROOT / "tmp" / "demo-gif" / "frames"
VERIFY_HASH_SEEDS: tuple[str, str] = ("1", "2")


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--output",
        type=Path,
        default=DEFAULT_OUTPUT_GIF,
        help="Output GIF path (default: docs/assets/demo.gif)",
    )
    parser.add_argument(
        "--frames-dir",
        type=Path,
        default=DEFAULT_FRAMES_DIR,
        help="Directory for captured PNG frames (default: tmp/demo-gif/frames)",
    )
    parser.add_argument(
        "--from-frames",
        type=Path,
        default=None,
        help="Re-encode GIF offline from an existing PNG frames directory (no Qt needed)",
    )
    parser.add_argument(
        "--scenes",
        default=None,
        help=(
            "Comma-separated scene list (default: all 4: "
            + ",".join(scene.name for scene in DEMO_SCENES)
            + ")"
        ),
    )
    parser.add_argument(
        "--frames-per-scene",
        type=int,
        default=None,
        help="Optional override for frame count per scene (useful for quick previews)",
    )
    parser.add_argument(
        "--fps",
        type=int,
        default=DEFAULT_FPS,
        help=f"Playback frame rate of the output GIF (default: {DEFAULT_FPS})",
    )
    parser.add_argument(
        "--width",
        type=int,
        default=DEFAULT_WIDTH,
        help=f"Target width in pixels (default: {DEFAULT_WIDTH})",
    )
    parser.add_argument(
        "--max-colors",
        type=int,
        default=DEFAULT_MAX_COLORS,
        help=f"Palette color budget for ffmpeg palettegen (default: {DEFAULT_MAX_COLORS})",
    )
    parser.add_argument(
        "--manifest",
        type=Path,
        default=None,
        help="Optional JSON file path to write the full build report and frame digests",
    )
    parser.add_argument(
        "--verify-determinism",
        action="store_true",
        help=(
            "Run two isolated subprocess passes with different PYTHONHASHSEED values and "
            "write --output only if all frame and GIF digests match bit-for-bit"
        ),
    )
    return parser


def _write_manifest(manifest_path: Path, report: dict[str, Any]) -> None:
    manifest_path.parent.mkdir(parents=True, exist_ok=True)
    manifest_path.write_text(
        json.dumps(report, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
        newline="\n",
    )


def _atomic_install_file(src: Path, dst: Path) -> None:
    """Copy ``src`` to a sibling temp file and atomically replace ``dst``."""
    dst.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=dst.parent, prefix=f".{dst.name}.", suffix=".tmp")
    os.close(fd)
    tmp_path = Path(tmp_name)
    try:
        shutil.copyfile(src, tmp_path)
        tmp_path.replace(dst)
    except BaseException:
        tmp_path.unlink(missing_ok=True)
        raise


def _replace_frames_dir(src_dir: Path, dst_dir: Path) -> None:
    """Replace ``dst_dir`` with the verified PNG frames from ``src_dir``."""
    if dst_dir.exists():
        shutil.rmtree(dst_dir)
    dst_dir.parent.mkdir(parents=True, exist_ok=True)
    shutil.copytree(src_dir, dst_dir)


def _run_capture_and_encode(
    *,
    frames_dir: Path,
    output_gif: Path,
    scene_names: list[str] | None,
    frames_per_scene: int | None,
    encode_opts: EncodeOptions,
) -> dict[str, Any]:
    configure_deterministic_qt_env()
    from nulz import analytics as dashboard_analytics  # noqa: PLC0415

    dashboard_analytics.configure(distinct_id="demo-gif-capture", enabled=False, smoke_test=True)
    from scripts._demo_gif.capture import (  # noqa: PLC0415
        CaptureConfig,
        capture_demo_frames,
    )

    scenes = resolve_scenes(scene_names)
    capture_report = capture_demo_frames(
        CaptureConfig(
            frames_dir=frames_dir,
            scenes=scenes,
            frames_per_scene_override=frames_per_scene,
        )
    )
    with tempfile.TemporaryDirectory(prefix="nulz-demo-stage-") as stage_dir:
        staged_gif = Path(stage_dir) / "demo.gif"
        gif_info = encode_demo_gif(capture_report.frame_paths, staged_gif, options=encode_opts)
        _atomic_install_file(staged_gif, output_gif)
    gif_info["output_path"] = str(output_gif)
    return {
        "gif": gif_info,
        "frames_dir": str(capture_report.frames_dir),
        "frames_sha256": capture_report.frames_sha256,
        "scenes": [
            {
                "name": item.name,
                "mode": item.mode,
                "start_index": item.start_index,
                "frame_count": item.frame_count,
                "frame_sha256s": list(item.frame_sha256s),
            }
            for item in capture_report.scenes
        ],
    }


def _run_isolated_subprocess_pass(
    *,
    run_dir: Path,
    hash_seed: str,
    args: argparse.Namespace,
) -> tuple[dict[str, Any], Path, Path]:
    frames_dir = run_dir / "frames"
    gif_path = run_dir / "demo.gif"
    manifest_path = run_dir / "manifest.json"
    cmd = [
        sys.executable,
        str(Path(__file__).resolve()),
        "--output",
        str(gif_path),
        "--frames-dir",
        str(frames_dir),
        "--fps",
        str(args.fps),
        "--width",
        str(args.width),
        "--max-colors",
        str(args.max_colors),
        "--manifest",
        str(manifest_path),
    ]
    if args.scenes is not None:
        cmd.extend(["--scenes", str(args.scenes)])
    if args.frames_per_scene is not None:
        cmd.extend(["--frames-per-scene", str(args.frames_per_scene)])

    env = os.environ.copy()
    env["PYTHONHASHSEED"] = hash_seed
    proc = subprocess.run(cmd, env=env, capture_output=True, text=True, check=False)
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout).strip()
        raise SystemExit(
            f"Determinism subprocess pass (PYTHONHASHSEED={hash_seed}) failed "
            f"(exit {proc.returncode}): {detail}"
        )
    report = json.loads(manifest_path.read_text(encoding="utf-8"))
    if not isinstance(report, dict):
        raise SystemExit(f"Unexpected manifest payload from pass {hash_seed}")
    return report, frames_dir, gif_path


def _handle_from_frames(
    parser: argparse.ArgumentParser,
    args: argparse.Namespace,
    encode_opts: EncodeOptions,
) -> dict[str, Any]:
    if args.scenes is not None or args.frames_per_scene is not None:
        parser.error("--scenes and --frames-per-scene cannot be combined with --from-frames")

    frame_paths = collect_png_frames(args.from_frames)
    with tempfile.TemporaryDirectory(prefix="nulz-demo-from-frames-") as stage_dir:
        stage_root = Path(stage_dir)
        first_gif = stage_root / "run1.gif"
        gif_info = encode_demo_gif(frame_paths, first_gif, options=encode_opts)
        report: dict[str, Any] = {"gif": gif_info, "from_frames": str(args.from_frames)}

        if args.verify_determinism:
            second_gif = stage_root / "run2.gif"
            second_info = encode_demo_gif(frame_paths, second_gif, options=encode_opts)
            gif_match = gif_info["sha256"] == second_info["sha256"]
            report["determinism"] = {
                "verified": bool(gif_match),
                "gif_match": gif_match,
            }
            if not gif_match:
                print(json.dumps(report, indent=2, sort_keys=True))
                raise SystemExit("Determinism verification failed for --from-frames encode")

        _atomic_install_file(first_gif, args.output)
        report["gif"]["output_path"] = str(args.output)
    return report


def _handle_verified_capture(args: argparse.Namespace) -> dict[str, Any]:
    with tempfile.TemporaryDirectory(prefix="nulz-demo-verify-") as verify_dir:
        verify_root = Path(verify_dir)
        seed_a, seed_b = VERIFY_HASH_SEEDS
        first, first_frames, first_gif = _run_isolated_subprocess_pass(
            run_dir=verify_root / "run1",
            hash_seed=seed_a,
            args=args,
        )
        second, _second_frames, _second_gif = _run_isolated_subprocess_pass(
            run_dir=verify_root / "run2",
            hash_seed=seed_b,
            args=args,
        )
        frames_match = first["frames_sha256"] == second["frames_sha256"]
        gif_match = first["gif"]["sha256"] == second["gif"]["sha256"]
        first["determinism"] = {
            "verified": bool(frames_match and gif_match),
            "frames_match": frames_match,
            "gif_match": gif_match,
            "hash_seeds": [seed_a, seed_b],
        }
        if not (frames_match and gif_match):
            print(json.dumps(first, indent=2, sort_keys=True))
            raise SystemExit(
                "Determinism verification failed: "
                f"frames_match={frames_match}, gif_match={gif_match}"
            )
        _replace_frames_dir(first_frames, args.frames_dir)
        _atomic_install_file(first_gif, args.output)
        first["frames_dir"] = str(args.frames_dir)
        first["gif"]["output_path"] = str(args.output)
        return first


def main(argv: list[str] | None = None) -> int:
    parser = build_arg_parser()
    args = parser.parse_args(argv)
    encode_opts = EncodeOptions(fps=args.fps, width=args.width, max_colors=args.max_colors)

    if args.from_frames is not None:
        report = _handle_from_frames(parser, args, encode_opts)
    elif args.verify_determinism:
        report = _handle_verified_capture(args)
    else:
        scene_names = args.scenes.split(",") if args.scenes else None
        report = _run_capture_and_encode(
            frames_dir=args.frames_dir,
            output_gif=args.output,
            scene_names=scene_names,
            frames_per_scene=args.frames_per_scene,
            encode_opts=encode_opts,
        )

    if args.manifest is not None:
        _write_manifest(args.manifest, report)
    print(json.dumps(report, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
