"""Unit tests for the synthesised sound cues (sounds.py).

No audio device needed: the cues are pure numpy.

    python scripts/test_sounds_unit.py
"""

import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import numpy as np  # noqa: E402

import sounds  # noqa: E402


class TestCues(unittest.TestCase):
    def test_every_cue_is_stereo_float_at_the_requested_rate(self):
        for rate in (44100, 48000, 96000):
            for kind in sounds.CUES:
                x = sounds.cue(kind, rate)
                self.assertEqual(x.dtype, np.float32)
                self.assertEqual(x.ndim, 2)
                self.assertEqual(x.shape[1], 2)
                self.assertLess(len(x) / rate, 1.6, f"{kind} is too long to be a cue")

    def test_level_leaves_headroom(self):
        """Cues sit well under full scale: they accompany work, not interrupt it."""
        for kind in sounds.CUES:
            x = sounds.cue(kind, 48000)
            self.assertLessEqual(float(np.abs(x).max()), 0.33)
            self.assertGreater(float(np.abs(x).max()), 0.1)

    def test_no_click_at_either_end(self):
        for kind in sounds.CUES:
            x = sounds.cue(kind, 48000)
            self.assertLess(float(np.abs(x[:4]).max()), 1e-3, f"{kind} starts with a click")
            self.assertLess(float(np.abs(x[-4:]).max()), 1e-3, f"{kind} ends with a click")

    def test_no_click_inside(self):
        """A layer cut while still ringing is a broadband click; the high band
        must never jump without a note starting there."""
        x = sounds.cue("start", 48000).mean(axis=1)
        n, hop = 1024, 256
        win = np.hanning(n)
        hf = np.array([np.abs(np.fft.rfft(x[i:i + n] * win))[200:].sum()
                       for i in range(0, len(x) - n, hop)])
        late = hf[int(0.3 * 48000 / hop):]
        jumps = late[1:] / (late[:-1] + 1e-9)
        self.assertLess(float(jumps.max()), 1.6)

    def test_spatial_cues_are_really_stereo_and_mono_safe(self):
        for kind in ("start", "stop", "done"):
            x = sounds.cue(kind, 48000).astype(np.float64)
            self.assertLess(np.corrcoef(x[:, 0], x[:, 1])[0, 1], 0.9, f"{kind} is not spatial")
            mono = x.mean(axis=1)
            loss = 20 * np.log10(np.sqrt((mono ** 2).mean()) / np.sqrt((x ** 2).mean()))
            self.assertGreater(loss, -3.5, f"{kind} collapses when summed to mono")

    def test_start_arrives_from_the_left_and_stop_leaves_to_the_right(self):
        start = sounds.cue("start", 48000)[: int(0.1 * 48000)]
        stop = sounds.cue("stop", 48000)[int(0.15 * 48000): int(0.4 * 48000)]
        self.assertGreater(np.abs(start[:, 0]).sum(), np.abs(start[:, 1]).sum())
        self.assertGreater(np.abs(stop[:, 1]).sum(), np.abs(stop[:, 0]).sum())

    def test_cache_and_unknown(self):
        self.assertIs(sounds.cue("done", 48000), sounds.cue("done", 48000))
        with self.assertRaises(ValueError):
            sounds.cue("nope", 48000)


if __name__ == "__main__":
    unittest.main(verbosity=2)
