import io
import unittest
from unittest import mock
import wave

from tools.can_dashboard import audio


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


if __name__ == "__main__":
    unittest.main()
