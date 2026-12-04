"""Lightweight cross-platform synthesized audio cues (stdlib-only, non-blocking).

Generates soft enveloped PCM WAV tones in memory so the dashboard can play
short audible cues for connection, recording, streaming, marker, and agent
events without depending on QtMultimedia or external audio packages.
"""

from __future__ import annotations

from collections.abc import Sequence
import io
import math
import os
from pathlib import Path
import shutil
import struct
import subprocess
import sys
import tempfile
import threading
import wave

from tools.can_dashboard import PRODUCT_SLUG


SAMPLE_RATE = 22050
DEFAULT_VOLUME = 0.32

# Each cue is a sequence of (frequency_hz, duration_ms, pause_after_ms).
CUE_SPECS: dict[str, tuple[tuple[float, int, int], ...]] = {
    "connect": ((523.25, 55, 18), (659.25, 80, 0)),
    "disconnect": ((523.25, 65, 20), (349.23, 105, 0)),
    "rec_start": ((659.25, 50, 18), (880.00, 75, 0)),
    "rec_stop": ((880.00, 50, 18), (587.33, 85, 0)),
    "stream_start": ((783.99, 65, 0),),
    "stream_stop": ((440.00, 75, 0),),
    "marker": ((1046.50, 48, 0),),
    "agent_done": ((587.33, 45, 14), (783.99, 45, 14), (1046.50, 80, 0)),
    "agent_wait": ((659.25, 55, 22), (783.99, 75, 0)),
    "error": ((293.66, 65, 28), (246.94, 95, 0)),
}


def synthesize_wav(
    notes: Sequence[tuple[float, int, int]],
    *,
    sample_rate: int = SAMPLE_RATE,
    volume: float = DEFAULT_VOLUME,
) -> bytes:
    """Synthesize a 16-bit mono PCM WAV buffer with smooth attack/release envelopes."""
    amp = max(0.0, min(1.0, float(volume))) * 32767.0
    samples: list[int] = []
    two_pi = 2.0 * math.pi
    for freq_hz, dur_ms, pause_ms in notes:
        n_frames = max(1, int(sample_rate * dur_ms / 1000.0))
        attack = max(1, min(n_frames // 4, int(sample_rate * 0.008)))
        release = max(1, min(n_frames // 2, int(sample_rate * 0.022)))
        for i in range(n_frames):
            if i < attack:
                env = i / attack
            elif i >= n_frames - release:
                env = (n_frames - i) / release
            else:
                env = 1.0
            t = i / sample_rate
            # Fundamental + subtle second harmonic for pleasant chime clarity.
            sig = 0.85 * math.sin(two_pi * freq_hz * t) + 0.15 * math.sin(two_pi * 2.0 * freq_hz * t)
            val = int(round(amp * env * sig))
            samples.append(max(-32768, min(32767, val)))
        if pause_ms > 0:
            samples.extend([0] * int(sample_rate * pause_ms / 1000.0))

    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(struct.pack(f"<{len(samples)}h", *samples))
    return buf.getvalue()


def _is_headless() -> bool:
    qpa = os.environ.get("QT_QPA_PLATFORM", "").strip().lower()
    return qpa in {"offscreen", "minimal", "vnc"}


class AudioCuePlayer:
    """Non-blocking, lazy-cached player for dashboard audio feedback cues."""

    def __init__(self, *, enabled: bool = True, volume: float = DEFAULT_VOLUME) -> None:
        self.enabled = bool(enabled)
        self.volume = float(volume)
        self._lock = threading.Lock()
        self._wav_cache: dict[str, bytes] = {}
        self._file_cache: dict[str, Path] = {}
        self._unix_player: str | None = self._detect_unix_player()

    @staticmethod
    def _detect_unix_player() -> str | None:
        if sys.platform == "win32":
            return None
        if sys.platform == "darwin":
            return shutil.which("afplay")
        return shutil.which("paplay") or shutil.which("aplay")

    def wav_bytes(self, cue: str) -> bytes | None:
        spec = CUE_SPECS.get(cue)
        if spec is None:
            return None
        with self._lock:
            cached = self._wav_cache.get(cue)
            if cached is None:
                cached = synthesize_wav(spec, volume=self.volume)
                self._wav_cache[cue] = cached
            return cached

    def _wav_file(self, cue: str) -> Path | None:
        raw = self.wav_bytes(cue)
        if raw is None:
            return None
        with self._lock:
            path = self._file_cache.get(cue)
            if path is not None and path.is_file():
                return path
            cache_dir = Path(tempfile.gettempdir()) / f"{PRODUCT_SLUG}-audio"
            try:
                cache_dir.mkdir(parents=True, exist_ok=True)
                path = cache_dir / f"{cue}.wav"
                if not path.is_file() or path.stat().st_size != len(raw):
                    path.write_bytes(raw)
            except OSError:
                return None
            self._file_cache[cue] = path
            return path

    def play(self, cue: str) -> bool:
        """Play a named cue asynchronously. Returns True if playback was dispatched."""
        if not self.enabled or _is_headless():
            return False
        if cue not in CUE_SPECS:
            return False
        if sys.platform == "win32":
            return self._play_windows(cue)
        return self._play_unix(cue)

    def _play_windows(self, cue: str) -> bool:
        raw = self.wav_bytes(cue)
        if raw is None:
            return False
        try:
            import winsound

            winsound.PlaySound(
                raw,
                winsound.SND_MEMORY | winsound.SND_ASYNC | winsound.SND_NODEFAULT,
            )
            return True
        except Exception:
            return False

    def _play_unix(self, cue: str) -> bool:
        player = self._unix_player
        if not player:
            return False
        path = self._wav_file(cue)
        if path is None:
            return False
        try:
            subprocess.Popen(
                [player, str(path)],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                close_fds=True,
            )
            return True
        except OSError:
            return False
