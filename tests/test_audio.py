import io
import unittest
import wave
from unittest import mock

from nulz import audio


class AudioCuePlayerTest(unittest.TestCase):
    def test_all_declared_cues_synthesize_valid_pcm_wav(self):
        player = audio.AudioCuePlayer(enabled=True, scheme="synth")
        for name in audio.CUE_SPECS:
            raw = player.wav_bytes(name)
            self.assertIsNotNone(raw)
            assert raw is not None
            with wave.open(io.BytesIO(raw), "rb") as wf:
                self.assertEqual(wf.getnchannels(), 1)
                self.assertEqual(wf.getsampwidth(), 2)
                self.assertEqual(wf.getframerate(), audio.SAMPLE_RATE)
                self.assertGreater(wf.getnframes(), 0)

    def test_disabled_or_unknown_or_headless_is_noop(self):
        player = audio.AudioCuePlayer(enabled=False)
        self.assertFalse(player.play("connect"))
        player.enabled = True
        self.assertFalse(player.play("nonexistent_cue"))
        with mock.patch.dict("os.environ", {"QT_QPA_PLATFORM": "offscreen"}):
            self.assertFalse(player.play("connect"))

    def test_system_sound_catalog_and_per_cue_overrides(self):
        for plat in ("darwin", "win32", "linux"):
            sounds = audio.available_system_sounds(plat)
            self.assertGreater(len(sounds), 0)
            for cue, _label in audio.CUE_LABELS:
                default_name = audio.default_system_sound(cue, plat)
                self.assertTrue(default_name)

        player = audio.AudioCuePlayer(
            enabled=True,
            scheme="system",
            overrides={"connect": "Glass", "marker": "off", "error": "synth"},
        )
        self.assertEqual(player.resolve_choice("connect"), ("system", "Glass"))
        self.assertEqual(player.resolve_choice("marker"), ("off", ""))
        self.assertEqual(player.resolve_choice("error"), ("synth", "error"))
        self.assertEqual(player.resolve_choice("rec_start")[0], "system")

        player.configure(enabled=True, scheme="synth", overrides={})
        self.assertEqual(player.resolve_choice("connect"), ("synth", "connect"))
        self.assertEqual(
            player.resolve_choice("connect", override_choice="Ping"),
            ("system", "Ping"),
        )

    def test_windows_sound_preferences_and_overrides_settings_roundtrip(self):
        import tempfile
        from pathlib import Path

        from nulz import settings

        overrides = {
            "connect": "Hardware Insert",
            "disconnect": "Notify Messaging",
            "rec_start": "Chimes",
            "marker": "OFF",
            "error": "SYNTH",
            "stream_start": "default",
        }
        with tempfile.TemporaryDirectory() as tmp:
            settings_path = Path(tmp) / "settings.json"
            original = settings.Settings(
                sound_effects=False,
                sound_scheme="synth",
                sound_overrides=overrides,
            )
            settings.save(settings_path, original)
            reloaded = settings.load(settings_path)

        self.assertFalse(reloaded.sound_effects)
        self.assertEqual(reloaded.sound_scheme, "synth")
        self.assertEqual(
            reloaded.sound_overrides,
            {
                "connect": "Hardware Insert",
                "disconnect": "Notify Messaging",
                "rec_start": "Chimes",
                "marker": "off",
                "error": "synth",
            },
        )
        with mock.patch("sys.platform", "win32"):
            player = audio.AudioCuePlayer(
                enabled=True,
                scheme=reloaded.sound_scheme,
                overrides=reloaded.sound_overrides,
            )
            self.assertEqual(player.resolve_choice("connect"), ("system", "Hardware Insert"))
            self.assertEqual(player.resolve_choice("disconnect"), ("system", "Notify Messaging"))
            self.assertEqual(player.resolve_choice("rec_start"), ("system", "Chimes"))
            self.assertEqual(player.resolve_choice("marker"), ("off", ""))
            self.assertEqual(player.resolve_choice("error"), ("synth", "error"))
            self.assertEqual(player.resolve_choice("flash_done"), ("synth", "flash_done"))

    def test_windows_synth_plays_cached_wav_file_without_snd_memory_async(self):
        from pathlib import Path
        from types import SimpleNamespace

        calls: list[tuple[object, int]] = []

        class _FakeWinsound:
            SND_FILENAME = 0x00020000
            SND_ALIAS = 0x00010000
            SND_MEMORY = 0x00000004
            SND_ASYNC = 0x00000001
            SND_NODEFAULT = 0x00000002

            @classmethod
            def PlaySound(cls, sound: object, flags: int) -> None:
                if (flags & cls.SND_MEMORY) and (flags & cls.SND_ASYNC):
                    raise RuntimeError("Cannot play asynchronously from memory")
                calls.append((sound, flags))

        fake_ws = SimpleNamespace(
            SND_FILENAME=_FakeWinsound.SND_FILENAME,
            SND_ALIAS=_FakeWinsound.SND_ALIAS,
            SND_MEMORY=_FakeWinsound.SND_MEMORY,
            SND_ASYNC=_FakeWinsound.SND_ASYNC,
            SND_NODEFAULT=_FakeWinsound.SND_NODEFAULT,
            PlaySound=_FakeWinsound.PlaySound,
        )
        with (
            mock.patch("sys.platform", "win32"),
            mock.patch.object(audio, "winsound", fake_ws),
            mock.patch.dict("os.environ", {"QT_QPA_PLATFORM": ""}),
        ):
            player = audio.AudioCuePlayer(
                enabled=True,
                scheme="synth",
                overrides={"error": "synth"},
            )
            self.assertTrue(player.play("connect"))
            self.assertTrue(player.play("error"))

        self.assertEqual(len(calls), 2)
        expected_flags = (
            _FakeWinsound.SND_FILENAME | _FakeWinsound.SND_ASYNC | _FakeWinsound.SND_NODEFAULT
        )
        for sound_arg, flags in calls:
            self.assertEqual(flags, expected_flags)
            self.assertIsInstance(sound_arg, str)
            wav_path = Path(str(sound_arg))
            self.assertTrue(wav_path.is_file())
            self.assertEqual(wav_path.suffix, ".wav")


if __name__ == "__main__":
    unittest.main()
