import io
import unittest
from unittest import mock
import wave

from tools.can_dashboard import audio


class AudioCuePlayerTest(unittest.TestCase):
    def test_all_declared_cues_synthesize_valid_pcm_wav(self):
        player = audio.AudioCuePlayer(enabled=True)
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


if __name__ == "__main__":
    unittest.main()
