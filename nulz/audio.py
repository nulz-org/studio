"""Cross-platform OS system sounds and synthesized fallback audio cues (stdlib-only, non-blocking).

Uses built-in OS sound effects by default (macOS ``/System/Library/Sounds/*.aiff``,
Windows ``%WINDIR%\\Media\\*.wav`` / ``winsound`` aliases, Linux freedesktop sounds)
with optional per-event customization and a soft synthesized PCM WAV fallback.
"""

from __future__ import annotations

import io
import math
import os
import shutil
import struct
import subprocess
import sys
import tempfile
import threading
import wave
from pathlib import Path
from typing import TYPE_CHECKING

from nulz import PRODUCT_SLUG

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

if sys.platform == "win32":
    import winsound
else:
    winsound = None


SAMPLE_RATE = 22050
DEFAULT_VOLUME = 0.32
DEFAULT_SOUND_SCHEME = "system"
SOUND_SCHEMES: tuple[str, ...] = ("system", "synth")

CUE_LABELS: tuple[tuple[str, str], ...] = (
    ("connect", "CAN Connected"),
    ("disconnect", "CAN Disconnected"),
    ("stream_start", "Stream Started"),
    ("stream_stop", "Stream Stopped"),
    ("rec_start", "Recording Started"),
    ("rec_stop", "Recording Stopped"),
    ("marker", "Manual Marker"),
    ("agent_done", "AI Agent Finished"),
    ("agent_wait", "AI Agent Needs Input"),
    ("flash_done", "ECU Flash Finished"),
    ("error", "Error / Alert"),
)

# Each synthesized cue is a sequence of (frequency_hz, duration_ms, pause_after_ms).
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
    "flash_done": ((523.25, 45, 14), (659.25, 45, 14), (783.99, 45, 14), (1046.50, 95, 0)),
    "error": ((293.66, 65, 28), (246.94, 95, 0)),
}

MACOS_SOUNDS_DIR = Path("/System/Library/Sounds")
MACOS_KNOWN_SOUNDS: tuple[str, ...] = (
    "Basso",
    "Blow",
    "Bottle",
    "Frog",
    "Funk",
    "Glass",
    "Hero",
    "Morse",
    "Ping",
    "Pop",
    "Purr",
    "Sosumi",
    "Submarine",
    "Tink",
)
MACOS_DEFAULT_SOUNDS: dict[str, str] = {
    "connect": "Glass",
    "disconnect": "Blow",
    "stream_start": "Pop",
    "stream_stop": "Tink",
    "rec_start": "Ping",
    "rec_stop": "Bottle",
    "marker": "Morse",
    "agent_done": "Hero",
    "agent_wait": "Purr",
    "flash_done": "Hero",
    "error": "Basso",
}

# (Display Name, %WINDIR%\Media filename, winsound alias fallback)
WINDOWS_SYSTEM_SOUNDS: tuple[tuple[str, str, str], ...] = (
    ("Hardware Insert", "Windows Hardware Insert.wav", "SystemAsterisk"),
    ("Hardware Remove", "Windows Hardware Remove.wav", "SystemExclamation"),
    ("Notify Generic", "Windows Notify System Generic.wav", "SystemNotification"),
    ("Notify Calendar", "Windows Notify Calendar.wav", "SystemAsterisk"),
    ("Notify Messaging", "Windows Notify Messaging.wav", "SystemNotification"),
    ("Notify Email", "Windows Notify Email.wav", "SystemExclamation"),
    ("Ding", "Windows Ding.wav", "SystemDefault"),
    ("Chimes", "chimes.wav", "SystemAsterisk"),
    ("Chord", "chord.wav", "SystemDefault"),
    ("Tada", "tada.wav", "SystemNotification"),
    ("Exclamation", "Windows Exclamation.wav", "SystemExclamation"),
    ("Critical Stop", "Windows Critical Stop.wav", "SystemHand"),
)
WINDOWS_SOUND_BY_NAME: dict[str, tuple[str, str]] = {
    name: (filename, alias) for name, filename, alias in WINDOWS_SYSTEM_SOUNDS
}
WINDOWS_DEFAULT_SOUNDS: dict[str, str] = {
    "connect": "Hardware Insert",
    "disconnect": "Hardware Remove",
    "stream_start": "Notify Generic",
    "stream_stop": "Ding",
    "rec_start": "Chimes",
    "rec_stop": "Chord",
    "marker": "Ding",
    "agent_done": "Tada",
    "agent_wait": "Notify Email",
    "flash_done": "Tada",
    "error": "Critical Stop",
}

LINUX_SOUNDS_DIR = Path("/usr/share/sounds/freedesktop/stereo")
LINUX_KNOWN_SOUNDS: tuple[str, ...] = (
    "bell",
    "complete",
    "device-added",
    "device-removed",
    "dialog-error",
    "dialog-information",
    "dialog-warning",
    "message",
    "message-new-instant",
)
LINUX_DEFAULT_SOUNDS: dict[str, str] = {
    "connect": "device-added",
    "disconnect": "device-removed",
    "stream_start": "dialog-information",
    "stream_stop": "bell",
    "rec_start": "message",
    "rec_stop": "complete",
    "marker": "bell",
    "agent_done": "complete",
    "agent_wait": "message-new-instant",
    "flash_done": "complete",
    "error": "dialog-error",
}


def available_system_sounds(platform: str | None = None) -> tuple[str, ...]:
    """Return available built-in OS system sound names for ``platform``."""
    plat = sys.platform if platform is None else platform
    if plat == "darwin":
        if MACOS_SOUNDS_DIR.is_dir():
            found = sorted(
                p.stem
                for p in MACOS_SOUNDS_DIR.iterdir()
                if p.is_file() and p.suffix.lower() in {".aiff", ".aif", ".caf", ".wav"}
            )
            if found:
                return tuple(found)
        return MACOS_KNOWN_SOUNDS
    if plat.startswith("win"):
        return tuple(name for name, _fn, _alias in WINDOWS_SYSTEM_SOUNDS)
    if LINUX_SOUNDS_DIR.is_dir():
        found = sorted(
            p.stem
            for p in LINUX_SOUNDS_DIR.iterdir()
            if p.is_file() and p.suffix.lower() in {".oga", ".ogg", ".wav"}
        )
        if found:
            return tuple(found)
    return LINUX_KNOWN_SOUNDS


def default_system_sound(cue: str, platform: str | None = None) -> str:
    """Return the default built-in OS sound name for ``cue`` on ``platform``."""
    plat = sys.platform if platform is None else platform
    if plat == "darwin":
        return MACOS_DEFAULT_SOUNDS.get(cue, "Glass")
    if plat.startswith("win"):
        return WINDOWS_DEFAULT_SOUNDS.get(cue, "Ding")
    return LINUX_DEFAULT_SOUNDS.get(cue, "bell")


def resolve_system_sound_path(sound_name: str, platform: str | None = None) -> Path | None:
    """Resolve an OS sound name to an on-disk audio file when present."""
    plat = sys.platform if platform is None else platform
    clean = (sound_name or "").strip()
    if not clean:
        return None
    if plat.startswith("win"):
        entry = WINDOWS_SOUND_BY_NAME.get(clean)
        if entry is None:
            return None
        windir = Path(os.environ.get("WINDIR", r"C:\Windows"))
        cand = windir / "Media" / entry[0]
        return cand if cand.is_file() else None
    sounds_dir, exts = (
        (MACOS_SOUNDS_DIR, (".aiff", ".aif", ".caf", ".wav"))
        if plat == "darwin"
        else (LINUX_SOUNDS_DIR, (".oga", ".ogg", ".wav"))
    )
    for ext in exts:
        cand = sounds_dir / f"{clean}{ext}"
        if cand.is_file():
            return cand
    return None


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
            sig = 0.85 * math.sin(two_pi * freq_hz * t) + 0.15 * math.sin(
                two_pi * 2.0 * freq_hz * t
            )
            val = round(amp * env * sig)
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
    """Non-blocking player supporting OS system sounds, per-cue overrides, and synthesized cues."""

    def __init__(
        self,
        *,
        enabled: bool = True,
        scheme: str = DEFAULT_SOUND_SCHEME,
        overrides: Mapping[str, str] | None = None,
        volume: float = DEFAULT_VOLUME,
    ) -> None:
        self.enabled = bool(enabled)
        self.scheme = scheme if scheme in SOUND_SCHEMES else DEFAULT_SOUND_SCHEME
        self.overrides: dict[str, str] = {
            k: str(v).strip()
            for k, v in (overrides or {}).items()
            if k in CUE_SPECS and isinstance(v, str) and v.strip()
        }
        self.volume = float(volume)
        self._lock = threading.Lock()
        self._wav_cache: dict[str, bytes] = {}
        self._file_cache: dict[str, Path] = {}
        self._unix_player: str | None = self._detect_unix_player()

    def configure(
        self,
        *,
        enabled: bool,
        scheme: str = DEFAULT_SOUND_SCHEME,
        overrides: Mapping[str, str] | None = None,
    ) -> None:
        self.enabled = bool(enabled)
        self.scheme = scheme if scheme in SOUND_SCHEMES else DEFAULT_SOUND_SCHEME
        self.overrides = {
            k: str(v).strip()
            for k, v in (overrides or {}).items()
            if k in CUE_SPECS and isinstance(v, str) and v.strip()
        }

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

    def resolve_choice(self, cue: str, *, override_choice: str | None = None) -> tuple[str, str]:
        """Resolve effective ``(mode, value)`` for ``cue``: off, synth, or system sound."""
        choice = (
            override_choice.strip()
            if isinstance(override_choice, str) and override_choice.strip()
            else self.overrides.get(cue, "")
        )
        low = choice.lower()
        if low == "off":
            return ("off", "")
        if low == "synth":
            return ("synth", cue)
        if not choice or low == "default":
            if self.scheme == "synth":
                return ("synth", cue)
            return ("system", default_system_sound(cue))
        return ("system", choice)

    def play(
        self,
        cue: str,
        *,
        override_choice: str | None = None,
        ignore_enabled: bool = False,
    ) -> bool:
        """Play a named cue asynchronously. Returns True if playback was dispatched."""
        if (not self.enabled and not ignore_enabled) or _is_headless():
            return False
        if cue not in CUE_SPECS:
            return False
        mode, value = self.resolve_choice(cue, override_choice=override_choice)
        if mode == "off":
            return False
        if mode == "system" and self._play_system_sound(value):
            return True
        if sys.platform == "win32":
            return self._play_windows_synth(cue)
        return self._play_unix_file(self._wav_file(cue))

    def _play_system_sound(self, sound_name: str) -> bool:
        if sys.platform == "win32":
            return self._play_windows_system(sound_name)
        path = resolve_system_sound_path(sound_name)
        if path is None:
            return False
        return self._play_unix_file(path, volume=0.75)

    def _play_windows_system(self, sound_name: str) -> bool:
        if sys.platform != "win32" or winsound is None:
            return False
        path = resolve_system_sound_path(sound_name)
        if path is not None:
            try:
                winsound.PlaySound(
                    str(path),
                    winsound.SND_FILENAME | winsound.SND_ASYNC | winsound.SND_NODEFAULT,
                )
            except (OSError, RuntimeError):
                pass
            else:
                return True
        entry = WINDOWS_SOUND_BY_NAME.get(sound_name)
        alias = entry[1] if entry is not None else "SystemDefault"
        try:
            winsound.PlaySound(
                alias,
                winsound.SND_ALIAS | winsound.SND_ASYNC | winsound.SND_NODEFAULT,
            )
        except (OSError, RuntimeError):
            return False
        else:
            return True

    def _play_windows_synth(self, cue: str) -> bool:
        if sys.platform != "win32" or winsound is None:
            return False
        path = self._wav_file(cue)
        if path is None or not path.is_file():
            return False
        try:
            winsound.PlaySound(
                str(path),
                winsound.SND_FILENAME | winsound.SND_ASYNC | winsound.SND_NODEFAULT,
            )
        except (OSError, RuntimeError):
            return False
        else:
            return True

    def _play_unix_file(self, path: Path | None, *, volume: float | None = None) -> bool:
        player = self._unix_player
        if player is None or not player or path is None or not path.is_file():
            return False
        cmd = [player]
        if sys.platform == "darwin" and volume is not None and Path(player).name == "afplay":
            cmd.extend(["-v", f"{max(0.05, min(1.0, float(volume))):.2f}"])
        cmd.append(str(path))
        try:
            subprocess.Popen(  # noqa: S603
                cmd,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                close_fds=True,
            )
        except OSError:
            return False
        else:
            return True
