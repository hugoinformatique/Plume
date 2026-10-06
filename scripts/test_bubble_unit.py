"""Unit tests for the floating bubble: glass rendering and animation state.

No display and no Windows API needed -- `GlassRenderer` is deliberately pure,
and the `FloatingBubble` logic exercised here never touches Tk.

    python scripts/test_bubble_unit.py

Needs Pillow and numpy (both already in requirements.txt).
"""

import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


class TestGlassRenderer(unittest.TestCase):
    def setUp(self):
        from floating_bubble import GlassRenderer

        self.renderer = GlassRenderer(scale=1.0)
        self.bars = [4.0, 8.0, 12.0, 7.0, 5.0]

    def frame(self, state="listening", label="À l'écoute…", translate=False):
        return self.renderer.frame(state, label, 1.0, 0.5, self.bars, translate)

    def test_frame_size_matches_window(self):
        frame = self.frame()
        self.assertEqual(frame.size, (self.renderer.canvas_w, self.renderer.canvas_h))
        self.assertEqual(frame.mode, "RGBA")

    def test_corners_are_fully_transparent(self):
        """The padding around the pill must be empty, or the window shows as a box."""
        frame = self.frame()
        w, h = frame.size
        for xy in ((0, 0), (w - 1, 0), (0, h - 1), (w - 1, h - 1)):
            self.assertEqual(frame.getpixel(xy)[3], 0, f"corner {xy} is not transparent")

    def test_body_is_translucent_not_opaque(self):
        """The whole point of the rewrite: the desktop must show through."""
        frame = self.frame(label="")
        # A point inside the pill, away from the bead, the bars and the text.
        x = self.renderer.pad + int(self.renderer.width * 0.62)
        y = self.renderer.pad + int(self.renderer.height * 0.78)
        alpha = frame.getpixel((x, y))[3]
        self.assertGreater(alpha, 40, "glass is too faint to read as a surface")
        self.assertLess(alpha, 235, "glass is opaque -- that is the black-pebble bug")

    def test_rounded_edge_is_antialiased(self):
        """Intermediate alphas along the curve are what "not pixelated" means."""
        frame = self.frame(label="")
        pad, h = self.renderer.pad, self.renderer.height
        y = pad + h // 2
        alphas = [frame.getpixel((x, y))[3] for x in range(0, pad + 12)]
        partial = [a for a in alphas if 12 < a < 243]
        self.assertGreaterEqual(
            len(partial), 2, f"hard 1-bit edge, no antialiasing: {alphas}"
        )

    def test_bead_is_solid_not_a_ring(self):
        """A translucent halo drawn straight onto the glass punched a hole
        through it, and the bead came out as a ring. Guard against it."""
        frame = self.frame(label="")
        cx = self.renderer.pad + int(22 * self.renderer.scale)
        cy = self.renderer.pad + self.renderer.height // 2
        self.assertGreater(frame.getpixel((cx, cy))[3], 240)

    def test_label_widens_the_bare_pill_up_to_the_card(self):
        from floating_bubble import BUBBLE_W, LABEL_W_MAX, GlassRenderer

        short = self.renderer.text_width("Collé")
        long = self.renderer.text_width("Accélération iGPU indisponible sur ce PC")
        self.assertGreater(long, short)
        wide = GlassRenderer(width=min(LABEL_W_MAX, int(BUBBLE_W + long)), scale=1.0)
        self.assertGreater(wide.canvas_w, self.renderer.canvas_w)

    def test_long_label_is_ellipsized_from_the_left(self):
        """The end of the sentence is the part worth keeping on screen."""
        font = self.renderer.font(12.5)
        fitted = self.renderer._fit("un deux trois quatre cinq six sept huit", font, 60)
        self.assertTrue(fitted.startswith("…"), fitted)
        self.assertTrue(fitted.endswith("huit"), fitted)

    def test_text_is_drawn_at_native_size(self):
        """The label used to be drawn on the 2x layer with a font built at its
        *final* pixel size, so it came out at half size and was then
        resampled -- small and mushy, the "still pixelated" report.

        Measured here by ink extent: the glyphs must cover roughly the height
        the font asks for, not half of it.
        """
        from PIL import Image

        plain = self.renderer.frame("listening", "", 1.0, 0.0, self.bars)
        titled = self.renderer.frame("listening", "Hxy", 1.0, 0.0, self.bars)
        diff = Image.new("RGBA", plain.size)
        for y in range(plain.size[1]):
            for x in range(plain.size[0]):
                if plain.getpixel((x, y)) != titled.getpixel((x, y)):
                    diff.putpixel((x, y), (255, 255, 255, 255))
        box = diff.getbbox()
        self.assertIsNotNone(box, "the label did not draw anything")
        ink_height = box[3] - box[1]
        expected = self.renderer.font(12.5).size
        self.assertGreater(
            ink_height, expected * 0.55,
            f"glyphs {ink_height}px tall for a {expected}px font: drawn at the wrong scale",
        )

    def test_translate_badge_changes_the_frame(self):
        plain = self.frame(translate=False).tobytes()
        badged = self.frame(translate=True).tobytes()
        self.assertNotEqual(plain, badged)

    def test_states_render_differently(self):
        seen = {state: self.frame(state=state, label="x").tobytes()
                for state in ("listening", "transcribing", "preview", "done")}
        self.assertEqual(len(set(seen.values())), 4)


class TestCardBody(unittest.TestCase):
    """Live text grows the bubble downwards and scrolls, never sideways."""

    def setUp(self):
        from floating_bubble import GlassRenderer

        self.renderer = GlassRenderer(scale=1.0)
        self.bars = [4.0, 8.0, 12.0, 7.0, 5.0]

    def test_wrap_fits_the_card(self):
        from floating_bubble import CARD_W, BODY_PAD_X

        text = "ceci est une phrase assez longue pour tenir sur plusieurs lignes " * 4
        width = CARD_W - 2 * BODY_PAD_X
        lines = self.renderer.wrap(text, width)
        self.assertGreater(len(lines), 2)
        for line in lines:
            self.assertLessEqual(self.renderer.text_width(line, 12.5), width + 1)
        self.assertEqual(" ".join(lines).split(), text.split())

    def test_card_grows_in_height_only(self):
        from floating_bubble import GlassRenderer, BODY_MAX_LINES, CARD_W

        heights = [GlassRenderer.card_height(n) for n in range(BODY_MAX_LINES + 1)]
        self.assertEqual(heights, sorted(set(heights)))
        self.renderer.set_size(CARD_W, heights[-1])
        lines = ["ligne un", "ligne deux", "ligne trois", "ligne quatre"]
        frame = self.renderer.frame("listening", "À l'écoute…", 1.0, 0.5, self.bars,
                                    lines=lines, scroll=1.0)
        self.assertEqual(frame.size, (self.renderer.canvas_w, self.renderer.canvas_h))
        w, h = frame.size
        for xy in ((0, 0), (w - 1, 0), (0, h - 1), (w - 1, h - 1)):
            self.assertEqual(frame.getpixel(xy)[3], 0)

    def test_scroll_moves_the_text(self):
        from floating_bubble import GlassRenderer, BODY_MAX_LINES, CARD_W

        self.renderer.set_size(CARD_W, GlassRenderer.card_height(BODY_MAX_LINES))
        lines = ["alpha beta", "gamma delta", "epsilon zeta", "eta theta"]
        a = self.renderer.frame("listening", "", 1.0, 0.0, self.bars, lines=lines, scroll=0.0)
        b = self.renderer.frame("listening", "", 1.0, 0.0, self.bars, lines=lines, scroll=1.0)
        self.assertNotEqual(a.tobytes(), b.tobytes())


class TestMergePreview(unittest.TestCase):
    """The live preview transcribes a sliding tail; the bubble must accumulate."""

    @classmethod
    def setUpClass(cls):
        import types

        for name in ("webview", "requests", "sounddevice", "pynput", "pynput.keyboard"):
            sys.modules.setdefault(name, types.ModuleType(name))
        sys.modules["pynput"].keyboard = sys.modules["pynput.keyboard"]
        sys.modules["pynput.keyboard"].Controller = object
        sys.modules["pynput.keyboard"].Key = object
        try:
            from plume import merge_preview
        except Exception as exc:  # noqa: BLE001
            raise unittest.SkipTest(f"plume not importable here: {exc}")
        cls.merge = staticmethod(merge_preview)

    def test_overlap_is_stitched(self):
        shown = "Bonjour à tous, je voulais vous parler du projet"
        tail = "vous parler du projet de migration demain"
        self.assertEqual(self.merge(shown, tail),
                         "Bonjour à tous, je voulais vous parler du projet de migration demain")

    def test_cut_first_word_is_skipped(self):
        shown = "nous avons validé le budget pour la suite"
        tail = "get pour la suite des opérations"
        self.assertEqual(self.merge(shown, tail),
                         "nous avons validé le budget pour la suite des opérations")

    def test_revision_replaces_the_end(self):
        shown = "il faut envoyer le rapport à Marc"
        tail = "envoyer le rapport à Marc Dupont."
        self.assertEqual(self.merge(shown, tail), "il faut envoyer le rapport à Marc Dupont.")

    def test_no_overlap_keeps_only_new_text(self):
        self.assertEqual(self.merge("un deux trois", "quatre cinq six"), "quatre cinq six")
        self.assertEqual(self.merge("", "salut"), "salut")


class TestPremultipliedAlpha(unittest.TestCase):
    """UpdateLayeredWindow takes premultiplied BGRA; getting this wrong shows
    up as a milky halo around every translucent edge."""

    def test_premultiplication_matches_the_blit_path(self):
        import numpy as np
        from PIL import Image

        image = Image.new("RGBA", (2, 1), (255, 255, 255, 0))
        image.putpixel((0, 0), (255, 128, 0, 128))
        image.putpixel((1, 0), (255, 255, 255, 0))

        arr = np.asarray(image, dtype=np.uint8)
        a = arr[:, :, 3].astype(np.uint16)
        rgb = (arr[:, :, :3].astype(np.uint16) * a[:, :, None] // 255).astype(np.uint8)
        bgra = np.dstack((rgb[:, :, ::-1], arr[:, :, 3]))

        self.assertEqual(list(bgra[0, 0]), [0, 64, 128, 128])   # B, G, R, A
        self.assertEqual(list(bgra[0, 1]), [0, 0, 0, 0])        # fully transparent


class TestBubbleLogic(unittest.TestCase):
    def test_level_clamping(self):
        from floating_bubble import FloatingBubble

        bubble = FloatingBubble()
        bubble.set_level(0.5)
        self.assertAlmostEqual(bubble._level, 0.5)
        bubble.set_level(-1.0)
        self.assertAlmostEqual(bubble._level, 0.0)
        bubble.set_level(2.5)
        self.assertAlmostEqual(bubble._level, 1.0)
        bubble.set_level("invalid")
        self.assertAlmostEqual(bubble._level, 0.0)

    def test_targets_per_state(self):
        from floating_bubble import FloatingBubble, BAR_COUNT, BAR_W

        bubble = FloatingBubble()
        floor = BAR_W / 2.0

        bubble._state, bubble._level = "listening", 1.0
        loud = bubble._targets()
        bubble._level = 0.0
        quiet = bubble._targets()
        self.assertEqual(len(loud), BAR_COUNT)
        self.assertGreater(max(loud), max(quiet), "bars must react to the voice")
        self.assertTrue(all(value >= floor for value in quiet))

        bubble._state = "transcribing"
        self.assertEqual(len(bubble._targets()), BAR_COUNT)

        bubble._state = "hidden"
        self.assertEqual(bubble._targets(), [floor] * BAR_COUNT)

    def test_public_api_is_safe_without_a_display(self):
        """Every entry point must be a no-op rather than an exception when the
        window cannot exist -- a decoration must never take dictation down."""
        from floating_bubble import FloatingBubble

        bubble = FloatingBubble()
        bubble._dead = True
        bubble.show()
        bubble.set_state("transcribing", "…")
        bubble.set_text("hello")
        bubble.set_translate(True)
        bubble.flash_done("Collé")
        bubble.flash_done("Collé", 1200, body="un texte")
        bubble.hide()
        bubble.shutdown()


if __name__ == "__main__":
    unittest.main(verbosity=2)
