"""Native floating "listening" bubble: real translucent glass, thread-safe.

Rendering
---------
The bubble is drawn with Pillow into an RGBA image and pushed to a Windows
*layered window* through ``UpdateLayeredWindow``. That is what makes it look
like glass rather than a black pebble:

- **Per-pixel alpha.** The desktop genuinely shows through the body, and the
  rounded edge fades over a pixel instead of being cut on a colour key. The
  previous implementation drew Tk canvas polygons on a window keyed with
  ``-transparentcolor``: Tk's canvas has no antialiasing and a colour key is
  1-bit transparency, so every curve came out as a staircase -- the
  "pixelated" bubble. No amount of DPI awareness could fix that, because the
  jagged edges were not a scaling artefact.
- **Nothing is read back from the screen.** The glass is translucent, not
  blurred: a blur would mean capturing the pixels behind the window, i.e.
  giving a dictation app a screen-capture capability, which is not something
  to hand a security review for a decoration. See docs/SECURITY.md.

Threading
---------
Plume's main thread belongs to ``webview.start()``, so this module owns its
*own* Tk root (used purely as a window + event source) running in its own
daemon thread. Every public method may be called from any thread: work is
marshalled onto that thread through a queue, so no Tk object is ever touched
from outside it.

It is deliberately defensive. If tkinter or Pillow is missing, or any call
blows up, the bubble silently becomes a no-op and dictation keeps working --
a decoration must never take the app down.
"""

from __future__ import annotations

import math
import queue
import sys
import threading
import time

from config import debug_log


# --- Windows DPI awareness (must be called BEFORE any Tk window) ------------
def _enable_dpi_awareness() -> None:
    """Tell Windows to render at native DPI instead of bitmap-upscaling."""
    if sys.platform != "win32":
        return
    try:
        import ctypes
        # Per-Monitor DPI Aware v2 (Windows 10 1703+)
        ctypes.windll.shcore.SetProcessDpiAwareness(2)  # type: ignore[attr-defined]
    except Exception:
        try:
            import ctypes
            ctypes.windll.user32.SetProcessDPIAware()  # type: ignore[attr-defined]
        except Exception:
            pass


_enable_dpi_awareness()


# --- Geometry, in logical units at 96 dpi ------------------------------------
BUBBLE_W = 200           # compact pill width
BUBBLE_H = 48            # pill height
RADIUS = 24              # fully rounded ends: r == h/2 reads as a droplet
PAD = 16                 # room around the pill for the drop shadow
MARGIN = 36              # distance from the top/bottom edge of the work area
# Live text: the pill keeps one width and grows *downwards* into a card, line
# by line, then scrolls -- the newest line slides in at the bottom and the
# oldest fades out at the top. Growing sideways (pre-1.3) sent the eye chasing
# the end of an ever-wider strip across the screen.
CARD_W = 340             # width once there is text to show
LABEL_W_MAX = 340        # a long status label may widen the bare pill this far
BODY_PX = 12.5           # body font size
BODY_LINE_H = 18         # line pitch
BODY_MAX_LINES = 3       # visible lines; older ones scroll away
BODY_PAD_X = 18
BODY_TOP = 2             # gap between the header row and the first line
BODY_BOTTOM = 12         # room under the last line
SCROLL_EASE = 0.22

# The voice, made visible: an orb of light on the left (the state), a ribbon
# of light on the right (the signal), and a halo that the pill gives off while
# someone is speaking. All three are computed per pixel with numpy at final
# resolution -- soft light needs no supersampling, and a field is cheaper and
# smoother than stacking blurred Pillow shapes.
ORB_CX = 24.0            # orb centre, from the pill's left edge
ORB_R = 10.5             # resting radius
ORB_R_GAIN = 3.0         # extra radius at full voice
TEXT_X = 46.0            # label starts here, clear of the orb's glow
WAVE_W = 50.0            # ribbon width, right-aligned
WAVE_INSET = 12.0        # ribbon distance from the pill's right edge
WAVE_H = 13.0            # ribbon half-height at full voice
HALO_SPREAD = 5.0        # halo falloff outside the pill

SS = 2                   # supersampling factor for the static glass shell
FRAME_MS = 16            # 60 fps target; each frame is a full re-render + blit
FRAME_MS_SLOW = (25, 33) # steady fallbacks when a frame costs too much
FADE_OUT_S = 0.22
PUMP_MS = 25             # cross-thread command poll
ATTACK = 16.0            # voice energy rises fast (1/s)...
RELEASE = 4.5            # ...and settles slowly, like a breath out
INTRO_S = 0.32           # entrance: the orb blooms open
FADE_IN_S = 0.14


# --- Palette: frosted glass, achromatic, real per-pixel alpha ----------------
# (r, g, b, a). Light frosted glass rather than smoked black: the bubble spends
# its life over documents, mail and browsers, which are overwhelmingly light,
# and a dark pebble sits *on* them instead of belonging to them.
#
# The catch with a white veil is that it vanishes on a white page. What makes
# it readable there is not more opacity -- that would bring the pebble back --
# but the frame around it: a wide soft shadow, a hairline contact edge, and a
# bright inner lip. Those three carry the shape; the fill only frosts.
GLASS_FILL = (252, 252, 254, 116)     # white veil, ~45%
GLASS_TOP = (255, 255, 255, 96)       # lit crown, fades by mid-height
GLASS_BOTTOM = (16, 18, 24, 16)       # faint inner shading at the base
RIM_INNER = (255, 255, 255, 220)      # bright inner lip: the glass thickness
RIM_EDGE = (14, 16, 22, 46)           # hairline contact edge, all the way round
SHADOW = (12, 14, 20, 74)             # wide soft shadow: separates from white
STREAK = (255, 255, 255, 150)         # specular streak across the crown

INK = (18, 20, 26)                    # the one dark tone, for text and marks
TEXT_LIVE = INK + (238,)
TEXT_SPIN = INK + (150,)
TEXT_DONE = INK + (238,)
TEXT_PREVIEW = INK + (205,)

# Aurora: the only colour in the bubble, and it is light, not paint. Four
# hues that blend into each other inside the orb, run along the ribbon and
# tint the halo. Cool to warm, so overlaps read as white-hot rather than mud.
AURA_CYAN = (0.22, 0.81, 1.00)
AURA_BLUE = (0.19, 0.43, 1.00)
AURA_VIOLET = (0.57, 0.35, 1.00)
AURA_PINK = (1.00, 0.38, 0.69)
AURA = (AURA_CYAN, AURA_BLUE, AURA_VIOLET, AURA_PINK)

_STATES = ("listening", "transcribing", "preview", "done")


def _lerp_rgba(a, b, t: float):
    t = max(0.0, min(1.0, t))
    return tuple(int(round(a[i] + (b[i] - a[i]) * t)) for i in range(4))


def _reduced_motion() -> bool:
    """Windows "Show animations" turned off (SPI_GETCLIENTAREAANIMATION)."""
    if sys.platform != "win32":
        return False
    try:
        import ctypes

        on = ctypes.c_int(1)
        ok = ctypes.windll.user32.SystemParametersInfoW(  # type: ignore[attr-defined]
            0x1042, 0, ctypes.byref(on), 0
        )
        return bool(ok) and not on.value
    except Exception:
        return False


# --- Light fields (numpy, premultiplied float RGBA) --------------------------
class _Light:
    """A premultiplied float canvas that only knows how to lay light over itself."""

    def __init__(self, np, h: int, w: int) -> None:
        self.np = np
        self.rgb = np.zeros((h, w, 3), dtype=np.float32)
        self.a = np.zeros((h, w), dtype=np.float32)

    def over(self, colour, alpha) -> None:
        """Source-over. `colour` is (3,) or (h, w, 3) straight RGB in 0..1."""
        np = self.np
        alpha = np.clip(alpha, 0.0, 1.0).astype(np.float32)
        colour = np.asarray(colour, dtype=np.float32)
        keep = 1.0 - alpha
        self.rgb *= keep[..., None]
        self.rgb += colour * alpha[..., None]
        self.a = alpha + self.a * keep

    def image(self):
        """Straight-alpha RGBA PIL image."""
        from PIL import Image

        np = self.np
        a = np.clip(self.a, 0.0, 1.0)
        rgb = self.rgb / np.maximum(a, 1e-4)[..., None]
        out = np.empty(a.shape + (4,), dtype=np.uint8)
        out[..., :3] = np.clip(rgb * 255.0 + 0.5, 0, 255).astype(np.uint8)
        out[..., 3] = (a * 255.0 + 0.5).astype(np.uint8)
        return Image.fromarray(out, "RGBA")


def _aurora_at(np, u):
    """Cyclic blend through the aurora hues; `u` in turns (any real)."""
    pal = np.asarray(AURA, dtype=np.float32)
    pos = (np.asarray(u, dtype=np.float32) % 1.0) * len(AURA)
    i = np.floor(pos).astype(np.int32) % len(AURA)
    f = pos - np.floor(pos)
    f = f * f * (3.0 - 2.0 * f)
    return pal[i] * (1.0 - f[..., None]) + pal[(i + 1) % len(AURA)] * f[..., None]


def _seg_dist(np, px, py, ax, ay, bx, by):
    """Distance from points to the segment AB."""
    vx, vy = bx - ax, by - ay
    t = np.clip(((px - ax) * vx + (py - ay) * vy) / max(vx * vx + vy * vy, 1e-6), 0.0, 1.0)
    return np.hypot(px - ax - t * vx, py - ay - t * vy)


def _ease_out_back(x: float) -> float:
    x = max(0.0, min(1.0, x))
    c = 1.4
    return 1.0 + (c + 1.0) * (x - 1.0) ** 3 + c * (x - 1.0) ** 2


def _work_area(fallback_w: int, fallback_h: int) -> tuple[int, int, int, int]:
    """(left, top, right, bottom) of the desktop minus the taskbar, if we can."""
    try:
        import ctypes
        from ctypes import wintypes

        rect = wintypes.RECT()
        ok = ctypes.windll.user32.SystemParametersInfoW(  # type: ignore[attr-defined]
            0x0030, 0, ctypes.byref(rect), 0  # SPI_GETWORKAREA
        )
        if ok and rect.right > rect.left and rect.bottom > rect.top:
            return (int(rect.left), int(rect.top), int(rect.right), int(rect.bottom))
    except Exception:
        pass
    return (0, 0, int(fallback_w), int(fallback_h))


def _virtual_screen(fallback_w: int, fallback_h: int) -> tuple[int, int, int, int]:
    """(left, top, right, bottom) of the whole virtual desktop."""
    try:
        import ctypes

        u = ctypes.windll.user32  # type: ignore[attr-defined]
        SM_XVIRTUALSCREEN, SM_YVIRTUALSCREEN = 76, 77
        SM_CXVIRTUALSCREEN, SM_CYVIRTUALSCREEN = 78, 79
        left, top = u.GetSystemMetrics(SM_XVIRTUALSCREEN), u.GetSystemMetrics(SM_YVIRTUALSCREEN)
        width, height = u.GetSystemMetrics(SM_CXVIRTUALSCREEN), u.GetSystemMetrics(SM_CYVIRTUALSCREEN)
        if width > 0 and height > 0:
            return (int(left), int(top), int(left + width), int(top + height))
    except Exception:
        pass
    return (0, 0, int(fallback_w), int(fallback_h))


def _load_font(px: int, bold: bool = True):
    """Best available UI font at `px` pixels, never raising."""
    from PIL import ImageFont

    names = (
        ["segoeuisb.ttf", "segoeuib.ttf", "segoeui.ttf"] if bold else ["segoeui.ttf"]
    ) + ["arial.ttf", "DejaVuSans-Bold.ttf", "DejaVuSans.ttf"]
    for name in names:
        try:
            return ImageFont.truetype(name, px)
        except Exception:
            continue
    try:
        return ImageFont.load_default(px)
    except Exception:
        return ImageFont.load_default()


# --- Pure rendering (no Tk, no Windows API: unit-testable) -------------------
class GlassRenderer:
    """Draws the bubble into an RGBA image. Stateless between calls."""

    def __init__(self, width: int = BUBBLE_W, height: int = BUBBLE_H,
                 radius: int = RADIUS, pad: int = PAD, scale: float = 1.0) -> None:
        self.scale = max(0.5, float(scale))
        self.width = int(round(width * self.scale))
        self.height = int(round(height * self.scale))
        self.radius = int(round(radius * self.scale))
        self.pad = int(round(pad * self.scale))
        self.canvas_w = self.width + 2 * self.pad
        self.canvas_h = self.height + 2 * self.pad
        self._shell_cache: dict = {}
        self._font_cache: dict = {}

    def set_size(self, logical_width: int, logical_height: int = BUBBLE_H) -> None:
        """Resize in place, keeping the shell and font caches.

        The live preview changes the text every second or so; rebuilding the
        renderer each time threw away the cached shell -- two Gaussian blurs --
        and re-rasterised the font for nothing. The cache is keyed by canvas
        size, so sizes that have already been drawn cost nothing to return to.
        """
        self.width = int(round(logical_width * self.scale))
        self.height = int(round(logical_height * self.scale))
        self.canvas_w = self.width + 2 * self.pad
        self.canvas_h = self.height + 2 * self.pad
        # A card is not a droplet: past one row, fully rounded ends would turn
        # the shape into a lozenge.
        self.radius = int(round(min(RADIUS, 18 if logical_height > BUBBLE_H else RADIUS) * self.scale))

    def fit_width(self, label: str, translate: bool = False) -> int:
        """Logical width of the bare pill for `label`, in 48-px steps so a
        label that changes by a letter does not make the pill twitch."""
        badge = 38 if translate else 0
        needed = TEXT_X + badge + self.text_width(label) + 8 + WAVE_W + WAVE_INSET
        step = 48
        return int(max(BUBBLE_W, min(LABEL_W_MAX, math.ceil(needed / step) * step)))

    @staticmethod
    def card_height(lines: int) -> int:
        """Logical height of the bubble showing `lines` lines of body text."""
        if lines <= 0:
            return BUBBLE_H
        return BUBBLE_H + BODY_TOP + lines * BODY_LINE_H + BODY_BOTTOM - 8

    # -- helpers ----------------------------------------------------------
    def font(self, logical_px: float, bold: bool = True):
        key = (round(logical_px * self.scale), bold)
        if key not in self._font_cache:
            self._font_cache[key] = _load_font(max(6, key[0]), bold)
        return self._font_cache[key]

    def text_width(self, text: str, logical_px: float = 12.5) -> float:
        """Width of `text` in logical units, for pill auto-sizing."""
        from PIL import Image, ImageDraw

        font = self.font(logical_px)
        draw = ImageDraw.Draw(Image.new("RGBA", (1, 1)))
        try:
            box = draw.textbbox((0, 0), text, font=font)
            return (box[2] - box[0]) / self.scale
        except Exception:
            return len(text) * logical_px * 0.55

    def wrap(self, text: str, max_logical: float, logical_px: float = BODY_PX) -> list[str]:
        """Word-wrap `text` to lines no wider than `max_logical`."""
        words = " ".join(str(text or "").split()).split(" ")
        lines: list[str] = []
        line = ""
        for word in words:
            if not word:
                continue
            candidate = f"{line} {word}" if line else word
            if not line or self.text_width(candidate, logical_px) <= max_logical:
                line = candidate
            else:
                lines.append(line)
                line = word
        if line:
            lines.append(line)
        # A single word wider than the card (a URL, say) would overflow it.
        return [self._fit_right(l, self.font(logical_px), max_logical * self.scale) for l in lines]

    def _rounded(self, draw, box, radius, fill, outline=None, width=1) -> None:
        draw.rounded_rectangle(box, radius=radius, fill=fill, outline=outline, width=width)

    def _layer(self, size):
        """A transparent scratch layer + its draw handle.

        Everything semi-transparent has to be drawn on one of these and then
        `alpha_composite`d: ImageDraw *writes* RGBA values, alpha included, so
        drawing a 40-alpha halo straight onto the glass does not glaze it --
        it punches a hole through it, and the desktop shows through the middle
        of the bead. That was the ring-shaped artefact around the indicator.
        """
        from PIL import Image, ImageDraw

        layer = Image.new("RGBA", size, (0, 0, 0, 0))
        return layer, ImageDraw.Draw(layer)

    # -- the static glass shell (cached: it only changes with size) --------
    def shell(self) -> "object":
        """The pill itself -- shadow, frosted body, crown, rim. Supersampled."""
        key = (self.canvas_w, self.canvas_h)
        cached = self._shell_cache.get(key)
        if cached is not None:
            return cached.copy()

        from PIL import Image, ImageDraw, ImageFilter

        s = SS
        w, h = self.canvas_w * s, self.canvas_h * s
        pad, rad = self.pad * s, self.radius * s
        pill = (pad, pad, pad + self.width * s, pad + self.height * s)
        unit = self.scale * s  # one logical pixel, in supersampled pixels

        img = Image.new("RGBA", (w, h), (0, 0, 0, 0))

        # 1. Contact shadow: wide, soft, barely offset. On a white page this is
        #    the only thing separating a white veil from the paper, so it does
        #    more work here than it would under a dark bubble.
        shadow, sdraw = self._layer((w, h))
        offset = int(round(2.5 * unit))
        self._rounded(sdraw, (pill[0], pill[1] + offset, pill[2], pill[3] + offset),
                      rad, SHADOW)
        shadow = shadow.filter(ImageFilter.GaussianBlur(radius=max(1.0, 6.0 * unit)))
        img.alpha_composite(shadow)

        body, bdraw = self._layer((w, h))
        # 2. Frosted body.
        self._rounded(bdraw, pill, rad, GLASS_FILL)

        # 3. Crown: a vertical gradient, clipped to the pill. Bright along the
        #    top third, neutral in the middle, faintly shaded at the base --
        #    the read of a curved surface catching the light from above.
        grad, gdraw = self._layer((w, h))
        top, bottom = pill[1], pill[3]
        span = max(1, bottom - top)
        for y in range(top, bottom):
            t = (y - top) / span
            if t < 0.45:
                colour = _lerp_rgba(GLASS_TOP, (255, 255, 255, 0), (t / 0.45) ** 0.85)
            else:
                colour = _lerp_rgba((255, 255, 255, 0), GLASS_BOTTOM, (t - 0.45) / 0.55)
            gdraw.line((pill[0], y, pill[2], y), fill=colour)
        mask = Image.new("L", (w, h), 0)
        self._rounded(ImageDraw.Draw(mask), pill, rad, 255)
        body.alpha_composite(Image.composite(grad, Image.new("RGBA", (w, h), (0, 0, 0, 0)), mask))

        # 4. Specular streak just under the crown. Drawn as one continuous
        #    capsule and then tapered with a horizontal alpha ramp: stepping
        #    along it with discrete dots produced a visible dotted line at 1x,
        #    which reads as a drawing mistake rather than a reflection.
        streak, stdraw = self._layer((w, h))
        cx = (pill[0] + pill[2]) / 2
        half = (pill[2] - pill[0]) * 0.24
        sy = pill[1] + rad * 0.34
        thick = max(1.0, 0.9 * unit)
        self._rounded(stdraw, (cx - half, sy - thick, cx + half, sy + thick),
                      thick, STREAK)
        taper = Image.new("L", (w, h), 0)
        tdraw = ImageDraw.Draw(taper)
        span_x = max(1, int(2 * half))
        for i in range(span_x):
            t = i / span_x
            x = int(cx - half) + i
            tdraw.line((x, 0, x, h), fill=int(255 * math.sin(math.pi * t) ** 1.5))
        streak.putalpha(Image.composite(streak.getchannel("A"),
                                        Image.new("L", (w, h), 0), taper))
        body.alpha_composite(streak)

        # 5. Rim, in two passes. The outer hairline is what makes the shape
        #    legible on a white page; the inner lip is the thickness of the
        #    glass and only catches light along the top.
        edge, edraw = self._layer((w, h))
        self._rounded(edraw, pill, rad, None, outline=RIM_EDGE,
                      width=max(1, int(round(1.0 * unit))))
        body.alpha_composite(edge)

        inner = int(round(1.1 * unit))
        lip, ldraw = self._layer((w, h))
        self._rounded(ldraw, (pill[0] + inner, pill[1] + inner, pill[2] - inner, pill[3] - inner),
                      max(1, rad - inner), None, outline=RIM_INNER,
                      width=max(1, int(round(1.0 * unit))))
        ramp = Image.new("L", (w, h), 0)
        rdraw = ImageDraw.Draw(ramp)
        for y in range(top, bottom):
            t = (y - top) / span
            rdraw.line((0, y, w, y), fill=int(255 * max(0.0, 1.0 - (t / 0.55) ** 1.5)))
        lip.putalpha(Image.composite(lip.getchannel("A"), Image.new("L", (w, h), 0), ramp))
        body.alpha_composite(lip)

        img.alpha_composite(body)
        # Cached at final size: the shell never changes between frames, so
        # downscaling it once is enough (it used to be resampled every frame).
        img = img.resize((self.canvas_w, self.canvas_h), Image.LANCZOS)
        self._shell_cache[key] = img
        return img.copy()

    # -- one animation frame ----------------------------------------------
    def frame(self, state: str, label: str, t: float, energy: float,
              translate: bool = False, lines: list[str] | None = None,
              scroll: float = 0.0, since: float = 10.0, intro: float = 1.0,
              calm: bool = False) -> "object":
        """Full RGBA frame at final resolution.

        `t` is the animation clock in seconds, `energy` the smoothed voice
        level (0..1), `since` the seconds spent in `state` (drives the closing
        beat), `intro` the entrance progress (0..1), and `calm` the reduced-
        motion setting. `lines` is the wrapped body text, `scroll` how many
        lines have slid off the top.
        """
        import numpy as np
        from PIL import ImageDraw

        energy = max(0.0, min(1.0, float(energy)))
        halo = self._halo(np, state, t, energy, since, intro)
        if halo is not None:
            img = halo
            img.alpha_composite(self.shell())
        else:
            img = self.shell()

        orb, orb_xy = self._orb(np, state, t, energy, since, intro, calm)
        img.alpha_composite(orb, orb_xy)
        wave, wave_xy = self._wave(np, state, t, energy, since, intro, calm)
        img.alpha_composite(wave, wave_xy)

        # Text is drawn at native resolution: FreeType antialiases and hints
        # it properly there, and a resampled glyph turns mushy.
        draw = ImageDraw.Draw(img)
        sc = self.scale
        cy_f = self.pad + BUBBLE_H * sc / 2.0
        text_x = self.pad + TEXT_X * sc
        text_edge = self.pad + self.width - (WAVE_INSET + WAVE_W + 8) * sc

        # Translation badge, inline before the label.
        if translate:
            badge_font = self.font(8.5)
            badge = "FR→EN"
            draw.text((text_x, cy_f), badge, font=badge_font, fill=INK + (120,), anchor="lm")
            try:
                box = draw.textbbox((0, 0), badge, font=badge_font)
                text_x += (box[2] - box[0]) + 7 * sc
            except Exception:
                text_x += 30 * sc

        if label:
            colour = {
                "listening": TEXT_LIVE, "transcribing": TEXT_SPIN,
                "preview": TEXT_PREVIEW, "done": TEXT_DONE,
            }.get(state, TEXT_LIVE)
            font = self.font(12.5)
            draw.text((text_x, cy_f), self._fit(label, font, text_edge - text_x),
                      font=font, fill=colour, anchor="lm")

        if lines:
            self._draw_body(img, lines, scroll)
        return img

    # -- the orb: state ---------------------------------------------------
    def _orb(self, np, state, t, energy, since, intro, calm):
        """A sphere of mixed light. It swells and wobbles with the voice,
        spins a light around its rim while transcribing, and blooms with a
        check when the text has been pasted."""
        sc = self.scale
        cx = self.pad + ORB_CX * sc
        cy = self.pad + BUBBLE_H * sc / 2.0
        motion = 0.3 if calm else 1.0

        bloom = 0.0
        if state == "done":
            # One soft swell, then rest: the confirmation beat.
            x = min(1.0, since / 0.55)
            bloom = math.sin(math.pi * x) * (1.0 - 0.35 * x)
            radius, wobble, spin = ORB_R * (1.0 + 0.18 * bloom), 0.10, 0.5
        elif state == "transcribing":
            radius, wobble, spin = ORB_R * 0.88, 0.14, 2.6
        else:
            gain = 0.7 if state == "preview" else 1.0
            breath = 0.5 + 0.5 * math.sin(t * 1.5)
            radius = ORB_R + 0.45 * breath + ORB_R_GAIN * energy * gain
            wobble, spin = 0.20 + 0.60 * energy * gain, 0.8 + 1.8 * energy
        radius *= 0.55 + 0.45 * _ease_out_back(intro)
        R = radius * sc
        wobble *= motion

        reach = R * (1.0 + 0.2) + (3.0 + 6.0 * energy + 5.0 * bloom) * sc
        x0, y0 = int(math.floor(cx - reach)), int(math.floor(cy - reach))
        x1, y1 = int(math.ceil(cx + reach)), int(math.ceil(cy + reach))
        ys, xs = np.mgrid[y0:y1, x0:x1].astype(np.float32)
        dx, dy = xs + 0.5 - cx, ys + 0.5 - cy
        r = np.hypot(dx, dy)
        th = np.arctan2(dy, dx)

        ts = t * motion
        rd = R * (1.0 + wobble * (0.055 * np.sin(3 * th + 1.9 * ts)
                                  + 0.040 * np.sin(5 * th - 2.6 * ts)
                                  + 0.030 * np.sin(2 * th + 1.1 * ts + 1.0)))
        inside = np.clip(rd - r + 0.5, 0.0, 1.0)

        # Surface normal of the (wobbling) sphere; +z faces the viewer.
        q = np.clip(r / np.maximum(rd, 1e-3), 0.0, 0.999)
        nz = np.sqrt(1.0 - q * q)
        inv = q / np.maximum(r, 1e-3)
        nx, ny = dx * inv, dy * inv

        # Four lobes of coloured light orbiting *inside* the glass, each on
        # its own tilted circle, so they pass in front and behind. Front ones
        # read bigger and brighter: that parallax is what makes it a volume
        # rather than a disc.
        acc = np.zeros(dx.shape + (3,), dtype=np.float32)
        wsum = np.full(dx.shape, 1e-4, dtype=np.float32)
        tilts = (0.35, 1.05, -0.65, 1.45)
        for k, colour in enumerate(AURA):
            a = ts * spin * (1.0 + 0.23 * k) * (1 if k % 2 == 0 else -1) + k * math.pi / 2
            x3 = math.cos(a)
            y3 = math.sin(a) * math.cos(tilts[k])
            z3 = math.sin(a) * math.sin(tilts[k])
            front = 0.5 + 0.5 * z3
            px, py = 0.50 * R * x3, 0.50 * R * y3
            sig2 = 2.0 * ((0.46 + 0.24 * front) * R) ** 2
            w = np.exp(-((dx - px) ** 2 + (dy - py) ** 2) / sig2) * (0.30 + 0.70 * front)
            acc += w[..., None] * np.asarray(colour, dtype=np.float32)
            wsum += w
        hue = acc / wsum[..., None]

        # One key light, up and to the left, in front.
        lx, ly, lz = -0.42, -0.58, 0.70
        ndl = np.clip(nx * lx + ny * ly + nz * lz, 0.0, 1.0)
        col = hue * (0.70 + 0.36 * ndl)[..., None]

        # Emissive core: the light lives inside the glass.
        core = np.exp(-((dx + 0.10 * R) ** 2 + (dy + 0.14 * R) ** 2) / (2 * (0.42 * R) ** 2))
        glow_in = (0.08 + core * (0.22 + 0.16 * energy + 0.3 * bloom))[..., None]
        col = col * (1.0 - glow_in) + glow_in

        # Caustic: the key light focused through the sphere onto its far side.
        caustic = np.exp(-((dx - 0.20 * R) ** 2 + (dy - 0.50 * R) ** 2) / (2 * (0.26 * R) ** 2))
        caustic = (caustic * (0.32 + 0.18 * energy) * inside)[..., None]
        col = col * (1.0 - caustic) + (hue * 0.35 + 0.65) * caustic

        # Fresnel: glancing edges reflect more, which is what reads as glass.
        # The reflection is chromatic, cyan where the light falls, pink below.
        fres = (1.0 - nz) ** 2.4
        if state == "transcribing":
            # A comet of light running round the rim -- the rim only.
            sweep = np.maximum(0.0, np.cos(th - 4.4 * ts)) ** 6
            fres = fres * (0.35 + 1.6 * sweep)
        fringe = np.clip((dy / max(R, 1e-3) + 1.0) / 2.0, 0.0, 1.0)[..., None]
        rim_col = (np.asarray(AURA_CYAN, np.float32) * (1 - fringe)
                   + np.asarray(AURA_PINK, np.float32) * fringe) * 0.75 + 0.25
        fres = np.clip(fres * 0.62, 0.0, 1.0)[..., None]
        col = col * (1.0 - fres) + rim_col * fres

        # Specular: a tight highlight plus a broad sheen (Blinn-Phong), and a
        # faint second reflection low on the right, from the room.
        hx, hy, hz = -0.22, -0.31, 0.92
        ndh = np.clip(nx * hx + ny * hy + nz * hz, 0.0, 1.0)
        spec = 0.85 * ndh ** 70 + 0.10 * ndh ** 10
        ndh2 = np.clip(nx * 0.38 + ny * 0.42 + nz * 0.82, 0.0, 1.0)
        spec = spec + 0.22 * ndh2 ** 90
        spec = np.clip(spec, 0.0, 1.0)[..., None]
        col = np.clip(col * (1.0 - spec) + spec, 0.0, 1.0)

        # Outer bloom, coloured by the lobes nearest the edge.
        out = np.maximum(r - rd, 0.0)
        spread = (2.2 + 4.5 * energy + 4.0 * bloom) * sc
        glow = np.exp(-(out / spread) ** 2) * (0.20 + 0.45 * energy + 0.35 * bloom) * (1.0 - inside)

        light = _Light(np, *dx.shape)
        light.over(hue, glow)
        light.over(col, inside * 0.97)

        if state == "done":
            # The check draws itself, stroke by stroke.
            p = min(1.0, max(0.0, (since - 0.06) / 0.26))
            pts = [(-0.36, 0.02), (-0.10, 0.28), (0.40, -0.26)]
            pts = [(cx + R * a, cy + R * b) for a, b in pts]
            l1 = math.dist(pts[0], pts[1])
            l2 = math.dist(pts[1], pts[2])
            reveal = p * (l1 + l2)
            px, py = xs + 0.5, ys + 0.5
            dist = np.full(dx.shape, 1e3, dtype=np.float32)
            if reveal > 0:
                f = min(1.0, reveal / l1)
                ex = pts[0][0] + (pts[1][0] - pts[0][0]) * f
                ey = pts[0][1] + (pts[1][1] - pts[0][1]) * f
                dist = np.minimum(dist, _seg_dist(np, px, py, pts[0][0], pts[0][1], ex, ey))
            if reveal > l1:
                f = min(1.0, (reveal - l1) / l2)
                ex = pts[1][0] + (pts[2][0] - pts[1][0]) * f
                ey = pts[1][1] + (pts[2][1] - pts[1][1]) * f
                dist = np.minimum(dist, _seg_dist(np, px, py, pts[1][0], pts[1][1], ex, ey))
            half = max(0.9 * sc, 0.11 * R)
            stroke = np.clip(half - dist + 0.5, 0.0, 1.0) * inside
            light.over((1.0, 1.0, 1.0), stroke * 0.96)

        return light.image(), (x0, y0)

    # -- the ribbon: signal -----------------------------------------------
    def _wave(self, np, state, t, energy, since, intro, calm):
        """Lobes of coloured light along a hairline, mirrored about it.
        They swell with the voice; where they overlap the light runs white."""
        sc = self.scale
        right = self.pad + self.width - WAVE_INSET * sc
        w = WAVE_W * sc
        cx = right - w / 2.0
        cy = self.pad + BUBBLE_H * sc / 2.0
        hmax = WAVE_H * sc
        motion = 0.35 if calm else 1.0
        ts = t * motion

        x0, x1 = int(math.floor(right - w)), int(math.ceil(right))
        y0, y1 = int(math.floor(cy - hmax - 4 * sc)), int(math.ceil(cy + hmax + 4 * sc))
        ys, xs = np.mgrid[y0:y1, x0:x1].astype(np.float32)
        u = (xs + 0.5 - cx) / (w / 2.0)
        ady = np.abs(ys + 0.5 - cy)
        env = np.clip(1.0 - u * u, 0.0, 1.0) ** 1.6

        fade = 1.0
        if state == "done":
            fade = math.exp(-since * 3.2)
        fade *= min(1.0, intro * 1.6)

        light = _Light(np, *u.shape)
        # The hairline the voice rises from.
        line = np.clip(0.55 * sc + 0.5 - ady, 0.0, 1.0) * env ** 0.5 * 0.42 * fade
        light.over(_aurora_at(np, u * 0.35 + 0.5 + ts * 0.05), line)

        lobes = []
        for k, colour in enumerate(AURA):
            if state == "transcribing":
                # A pulse of light scanning left to right: working, not hearing.
                c = ((ts * 0.85 + k * 0.10) % 2.8) - 1.4
                amp, sig = 0.30 * (1.0 - 0.15 * k), 0.22
            elif state == "done":
                c = 0.45 * math.sin(ts * 0.7 + k * 1.6)
                amp, sig = (0.10 + 0.25 * energy) * fade, 0.34
            else:
                gain = 0.7 if state == "preview" else 1.0
                # Each lobe has its own home along the ribbon and its own
                # breathing, so a loud voice reads as several crests rather
                # than one lozenge.
                swing = 0.5 + 0.5 * math.sin(ts * (2.1 + 0.53 * k) + k * 1.7)
                home = (-0.45, 0.30, -0.10, 0.52)[k]
                c = home + 0.22 * math.sin(ts * (0.6 + 0.19 * k) + k * 2.1)
                amp = min(1.0, 0.09 + 0.05 * math.sin(ts * 1.2 + k)
                          + 1.2 * energy * gain * (0.35 + 0.65 * swing))
                sig = 0.20 + 0.03 * k
            h = hmax * amp * np.exp(-((u - c) ** 2) / (2 * sig * sig)) * env
            lobes.append((colour, h))

        # Glow first, then the bodies, summed so overlaps brighten.
        acc = np.zeros(u.shape + (3,), dtype=np.float32)
        asum = np.zeros(u.shape, dtype=np.float32)
        for colour, h in lobes:
            body = np.clip((h - ady) / (0.9 * sc) + 0.5, 0.0, 1.0)
            depth = np.clip(1.0 - ady / np.maximum(h, 1e-3), 0.0, 1.0)
            a = body * (0.34 + 0.40 * depth * depth) * fade
            glow = np.exp(-(np.maximum(ady - h, 0.0) / (2.2 * sc)) ** 2) * np.clip(h / (3 * sc), 0, 1) * 0.20 * fade
            a = np.maximum(a, glow)
            acc += a[..., None] * np.asarray(colour, dtype=np.float32)
            asum += a
        rgb = acc / np.maximum(asum, 1e-4)[..., None]
        hot = np.clip(asum - 0.75, 0.0, 1.0)[..., None] * 0.8
        rgb = rgb * (1.0 - hot) + hot
        light.over(rgb, np.clip(asum, 0.0, 0.95))
        return light.image(), (x0, y0)

    # -- the halo: presence -----------------------------------------------
    def _halo_field(self, np):
        """Signed distance to the pill outline, sampled at one logical pixel.

        The halo is soft light, so it is computed on a coarse grid and scaled
        up: at full resolution it cost most of the frame on a high-DPI screen
        (40+ ms at 300 %), for detail nobody can see in a blur.
        """
        lw = max(8, int(math.ceil(self.canvas_w / self.scale)))
        lh = max(8, int(math.ceil(self.canvas_h / self.scale)))
        key = ("sdf", self.canvas_w, self.canvas_h, self.radius, lw, lh)
        cached = self._shell_cache.get(key)
        if cached is not None:
            return cached
        fx, fy = self.canvas_w / lw, self.canvas_h / lh
        ys, xs = np.mgrid[0:lh, 0:lw].astype(np.float32)
        px, py = (xs + 0.5) * fx, (ys + 0.5) * fy
        hx, hy = self.width / 2.0, self.height / 2.0
        cx, cy = self.pad + hx, self.pad + hy
        r = float(self.radius)
        qx = np.abs(px - cx) - (hx - r)
        qy = np.abs(py - cy) - (hy - r)
        d = (np.hypot(np.maximum(qx, 0), np.maximum(qy, 0))
             + np.minimum(np.maximum(qx, qy), 0) - r)
        # Keep the very edge of the window clear: the corners must stay empty
        # even after the coarse grid is scaled up.
        border = np.minimum(np.minimum(px, self.canvas_w - px), np.minimum(py, self.canvas_h - py))
        window = np.clip((border - 1.5 * max(fx, fy)) / (4.0 * self.scale), 0.0, 1.0) ** 2
        u = ((px[0] - self.pad) / max(1.0, float(self.width))).astype(np.float32)
        field = (d.astype(np.float32), window.astype(np.float32), u)
        self._shell_cache[key] = field
        return field

    def _halo(self, np, state, t, energy, since, intro):
        """Light the pill gives off while the voice is coming in."""
        if state in ("listening", "preview"):
            strength = 0.52 * energy ** 0.8 * (0.7 if state == "preview" else 1.0)
        elif state == "transcribing":
            strength = 0.16 + 0.06 * math.sin(t * 3.0)
        elif state == "done":
            strength = 0.55 * math.exp(-since * 2.6)
        else:
            strength = 0.0
        strength *= min(1.0, intro * 1.4)
        if strength < 0.01:
            return None
        from PIL import Image

        d, window, u = self._halo_field(np)
        sc = self.scale
        spread = HALO_SPREAD * sc * (0.75 + 0.7 * energy)
        outside = np.exp(-np.maximum(d, 0.0) / spread)
        inner = 0.55 * np.exp(np.minimum(d, 0.0) / (3.0 * sc))
        alpha = np.where(d > 0, outside, inner) * strength * window
        # Only the alpha needs the 2-D upscale (one channel, no premultiply
        # round-trip); the hue depends on x alone, so it is one row, stretched.
        a8 = Image.fromarray((np.clip(alpha, 0.0, 1.0) * 255.0 + 0.5).astype(np.uint8), "L")
        a8 = a8.resize((self.canvas_w, self.canvas_h), Image.BILINEAR)
        cols = np.interp(np.linspace(0.0, len(u) - 1.0, self.canvas_w),
                         np.arange(len(u), dtype=np.float32), u)
        row = (_aurora_at(np, cols * 0.9 - t * 0.07) * 255.0 + 0.5).astype(np.uint8)
        out = np.empty((self.canvas_h, self.canvas_w, 4), dtype=np.uint8)
        out[..., :3] = row[None, :, :]
        out[..., 3] = np.asarray(a8)
        return Image.fromarray(out, "RGBA")

    def _draw_body(self, img, lines: list[str], scroll: float) -> None:
        """The scrolling text area under the header row.

        Lines are laid out on their own layer, offset by `scroll`, clipped to
        the viewport and faded along the top edge once something has scrolled
        away -- the cue that there is more above.
        """
        from PIL import Image, ImageDraw

        sc = self.scale
        line_h = BODY_LINE_H * sc
        view_w = max(1, int(self.width - 2 * BODY_PAD_X * sc))
        view_h = max(1, int(self.height - (BUBBLE_H + BODY_TOP - 8 + BODY_BOTTOM) * sc))
        x0 = int(self.pad + BODY_PAD_X * sc)
        y0 = int(self.pad + (BUBBLE_H + BODY_TOP - 8) * sc)
        if x0 + view_w > img.width or y0 + view_h > img.height:
            return
        layer = Image.new("RGBA", (view_w, view_h), INK + (0,))
        draw = ImageDraw.Draw(layer)
        font = self.font(BODY_PX, bold=False)
        for i, line in enumerate(lines):
            top = (i - scroll) * line_h
            if top + line_h < 0 or top > view_h:
                continue
            draw.text((0, top + line_h / 2.0), line, font=font, fill=TEXT_PREVIEW, anchor="lm")
        if scroll > 0.01:
            fade = max(1, int(line_h * 0.9))
            mask = Image.new("L", (view_w, view_h), 255)
            mdraw = ImageDraw.Draw(mask)
            for y in range(min(fade, view_h)):
                mdraw.line((0, y, view_w, y), fill=int(255 * (y / fade) ** 1.4))
            alpha = layer.getchannel("A")
            layer.putalpha(Image.composite(alpha, Image.new("L", alpha.size, 0), mask))
        img.alpha_composite(layer, (x0, y0))

    def _fit_right(self, text: str, font, max_px: float) -> str:
        """Ellipsize from the right: for a word that cannot fit a line."""
        from PIL import Image, ImageDraw

        draw = ImageDraw.Draw(Image.new("RGBA", (1, 1)))

        def width(value: str) -> float:
            try:
                box = draw.textbbox((0, 0), value, font=font)
                return box[2] - box[0]
            except Exception:
                return len(value) * 6.0

        if max_px <= 0 or width(text) <= max_px:
            return text
        trimmed = text
        while trimmed and width(trimmed + "…") > max_px:
            trimmed = trimmed[:-1]
        return trimmed + "…" if trimmed else ""

    def _fit(self, text: str, font, max_px: float) -> str:
        """Ellipsize from the *left*: for live text the newest words matter."""
        from PIL import Image, ImageDraw

        draw = ImageDraw.Draw(Image.new("RGBA", (1, 1)))

        def width(value: str) -> float:
            try:
                box = draw.textbbox((0, 0), value, font=font)
                return box[2] - box[0]
            except Exception:
                return len(value) * 6.0

        if max_px <= 0 or width(text) <= max_px:
            return text
        trimmed = text
        while trimmed and width("…" + trimmed) > max_px:
            trimmed = trimmed[1:]
        return "…" + trimmed if trimmed else ""


# --- Windows layered-window blitting ----------------------------------------
def premultiplied_bgra(image) -> bytes:
    """`image` as premultiplied BGRA bytes, the layout UpdateLayeredWindow takes.

    Pillow packs it in C ("BGRa"), about 7x faster than the numpy path at
    300 % scale; numpy stays as the fallback for a Pillow without that mode.
    """
    if image.mode != "RGBA":
        image = image.convert("RGBA")
    try:
        return image.tobytes("raw", "BGRa")
    except Exception:
        import numpy as np

        arr = np.asarray(image, dtype=np.uint8)
        a = arr[:, :, 3].astype(np.uint16)
        rgb = ((arr[:, :, :3].astype(np.uint16) * a[:, :, None] + 127) // 255).astype(np.uint8)
        return np.dstack((rgb[:, :, ::-1], arr[:, :, 3])).tobytes()


def _timer_resolution(on: bool) -> None:
    """Ask Windows for 1 ms timers while the bubble animates.

    The default tick is 15.6 ms, so a 16 ms Tk timer lands on 15.6 or 31.2 ms
    at random: that alternation is the judder, not the render. Released as
    soon as the bubble hides -- a fine timer costs battery.
    """
    if sys.platform != "win32":
        return
    try:
        import ctypes

        winmm = ctypes.windll.winmm  # type: ignore[attr-defined]
        (winmm.timeBeginPeriod if on else winmm.timeEndPeriod)(1)
    except Exception:
        pass
class _LayeredWindow:
    """Pushes an RGBA image onto an HWND with per-pixel alpha."""

    def __init__(self, hwnd: int) -> None:
        import ctypes
        from ctypes import wintypes

        self.hwnd = hwnd
        self._ctypes = ctypes
        self._wintypes = wintypes
        self.user32 = ctypes.windll.user32          # type: ignore[attr-defined]
        self.gdi32 = ctypes.windll.gdi32            # type: ignore[attr-defined]
        self._dib = None
        self._dib_size = (0, 0)
        self._bits = None
        self._memdc = None

        GWL_EXSTYLE = -20
        WS_EX_LAYERED = 0x00080000
        get_l = getattr(self.user32, "GetWindowLongPtrW", self.user32.GetWindowLongW)
        set_l = getattr(self.user32, "SetWindowLongPtrW", self.user32.SetWindowLongW)
        get_l.argtypes = [wintypes.HWND, ctypes.c_int]
        get_l.restype = ctypes.c_void_p
        set_l.argtypes = [wintypes.HWND, ctypes.c_int, ctypes.c_void_p]
        set_l.restype = ctypes.c_void_p
        style = get_l(wintypes.HWND(hwnd), GWL_EXSTYLE) or 0
        set_l(wintypes.HWND(hwnd), GWL_EXSTYLE, ctypes.c_void_p(int(style) | WS_EX_LAYERED))

    def _ensure_dib(self, width: int, height: int):
        ctypes = self._ctypes
        if self._dib is not None and self._dib_size == (width, height):
            return
        self._release_dib()

        class BITMAPINFOHEADER(ctypes.Structure):
            _fields_ = [
                ("biSize", ctypes.c_uint32), ("biWidth", ctypes.c_int32),
                ("biHeight", ctypes.c_int32), ("biPlanes", ctypes.c_uint16),
                ("biBitCount", ctypes.c_uint16), ("biCompression", ctypes.c_uint32),
                ("biSizeImage", ctypes.c_uint32), ("biXPelsPerMeter", ctypes.c_int32),
                ("biYPelsPerMeter", ctypes.c_int32), ("biClrUsed", ctypes.c_uint32),
                ("biClrImportant", ctypes.c_uint32),
            ]

        header = BITMAPINFOHEADER()
        header.biSize = ctypes.sizeof(BITMAPINFOHEADER)
        header.biWidth = width
        # Negative height = top-down DIB, matching Pillow's row order. With a
        # positive height the bubble comes out mirrored vertically.
        header.biHeight = -height
        header.biPlanes = 1
        header.biBitCount = 32
        header.biCompression = 0  # BI_RGB

        bits = ctypes.c_void_p()
        screen_dc = self.user32.GetDC(None)
        try:
            self._memdc = self.gdi32.CreateCompatibleDC(screen_dc)
            self._dib = self.gdi32.CreateDIBSection(
                screen_dc, ctypes.byref(header), 0, ctypes.byref(bits), None, 0
            )
        finally:
            self.user32.ReleaseDC(None, screen_dc)
        if not self._dib:
            raise RuntimeError("CreateDIBSection failed")
        self.gdi32.SelectObject(self._memdc, self._dib)
        self._bits = bits
        self._dib_size = (width, height)

    def _release_dib(self) -> None:
        try:
            if self._dib:
                self.gdi32.DeleteObject(self._dib)
            if self._memdc:
                self.gdi32.DeleteDC(self._memdc)
        except Exception:
            pass
        self._dib = None
        self._memdc = None
        self._bits = None
        self._dib_size = (0, 0)

    def blit(self, image, x: int, y: int, alpha: float = 1.0) -> None:
        """Show `image` (RGBA) at screen position (x, y)."""
        ctypes = self._ctypes
        wintypes = self._wintypes
        width, height = image.size
        self._ensure_dib(width, height)

        # UpdateLayeredWindow wants premultiplied BGRA. Skipping the
        # premultiplication is what produces the classic milky halo around
        # translucent edges.
        data = premultiplied_bgra(image)
        ctypes.memmove(self._bits, data, len(data))

        class POINT(ctypes.Structure):
            _fields_ = [("x", ctypes.c_long), ("y", ctypes.c_long)]

        class SIZE(ctypes.Structure):
            _fields_ = [("cx", ctypes.c_long), ("cy", ctypes.c_long)]

        class BLENDFUNCTION(ctypes.Structure):
            _fields_ = [("BlendOp", ctypes.c_byte), ("BlendFlags", ctypes.c_byte),
                        ("SourceConstantAlpha", ctypes.c_byte), ("AlphaFormat", ctypes.c_byte)]

        blend = BLENDFUNCTION(0, 0, max(0, min(255, int(round(alpha * 255)))), 1)  # AC_SRC_ALPHA
        src = POINT(0, 0)
        dst = POINT(int(x), int(y))
        size = SIZE(width, height)

        screen_dc = self.user32.GetDC(None)
        try:
            ok = self.user32.UpdateLayeredWindow(
                wintypes.HWND(self.hwnd), screen_dc, ctypes.byref(dst), ctypes.byref(size),
                self._memdc, ctypes.byref(src), 0, ctypes.byref(blend), 2,  # ULW_ALPHA
            )
            if not ok:
                raise ctypes.WinError(ctypes.get_last_error())
        finally:
            self.user32.ReleaseDC(None, screen_dc)

    def close(self) -> None:
        self._release_dib()


def _window_handle(win) -> int:
    """Top-level HWND of a Tk window."""
    import ctypes
    from ctypes import wintypes

    user32 = ctypes.windll.user32  # type: ignore[attr-defined]
    user32.GetAncestor.argtypes = [wintypes.HWND, ctypes.c_uint]
    user32.GetAncestor.restype = wintypes.HWND
    raw = win.winfo_id()
    return int(user32.GetAncestor(wintypes.HWND(raw), 2) or raw)  # GA_ROOT


def _no_activate(hwnd: int) -> None:
    """Ask Windows never to activate this window (the paste must land elsewhere)."""
    try:
        import ctypes
        from ctypes import wintypes

        user32 = ctypes.windll.user32  # type: ignore[attr-defined]
        GWL_EXSTYLE = -20
        WS_EX_NOACTIVATE = 0x08000000
        WS_EX_TOOLWINDOW = 0x00000080
        get_l = getattr(user32, "GetWindowLongPtrW", user32.GetWindowLongW)
        set_l = getattr(user32, "SetWindowLongPtrW", user32.SetWindowLongW)
        get_l.argtypes = [wintypes.HWND, ctypes.c_int]
        get_l.restype = ctypes.c_void_p
        set_l.argtypes = [wintypes.HWND, ctypes.c_int, ctypes.c_void_p]
        set_l.restype = ctypes.c_void_p
        style = get_l(wintypes.HWND(hwnd), GWL_EXSTYLE) or 0
        set_l(wintypes.HWND(hwnd), GWL_EXSTYLE,
              ctypes.c_void_p(int(style) | WS_EX_NOACTIVATE | WS_EX_TOOLWINDOW))
    except Exception as exc:  # noqa: BLE001
        debug_log(f"bubble: could not set WS_EX_NOACTIVATE: {type(exc).__name__}: {exc}")


class FloatingBubble:
    """A translucent glass pill showing dictation state.

    Public methods are thread-safe and never raise.
    """

    def __init__(self, position: str = "bottom", pos: tuple[int, int] | None = None,
                 on_move=None) -> None:
        self.position = position if position in ("top", "bottom") else "bottom"
        self.pos = tuple(pos) if pos else None
        self.on_move = on_move

        # Cross-thread plumbing.
        self._q: queue.Queue = queue.Queue()
        self._lock = threading.RLock()
        self._ready = threading.Event()
        self._thread: threading.Thread | None = None
        self._dead = False
        self._stopping = False

        # Tk-thread-only state.
        self._tk = None
        self._root = None
        self._win = None
        self._layered: _LayeredWindow | None = None
        self._renderer: GlassRenderer | None = None
        self._scale = 1.0

        self._state = "hidden"
        self._label = ""
        self._translate = False
        self._visible = False
        # Animation clock (seconds), the smoothed voice energy, and when the
        # current state and the current showing began (monotonic seconds).
        self._t = 0.0
        self._energy = 0.0
        self._last_tick: float | None = None
        self._state_at = 0.0
        self._shown_at = 0.0
        self._fading = False
        self._fade_at = 0.0
        self._calm = False
        self._cost: float | None = None   # smoothed render time, seconds
        self._dt = 0.0                    # seconds since the previous frame
        self._hires = False               # 1 ms timer resolution held
        self._anim_id = None
        self._hide_id = None
        self._alpha = 1.0
        self._xy = (0, 0)
        self._pill_w = BUBBLE_W
        self._pill_h = BUBBLE_H
        # Body text under the header row, wrapped, and how far it has scrolled.
        self._body = ""
        self._lines: list[str] = []
        self._scroll = 0.0
        self._scroll_target = 0.0
        self._drag: tuple[int, int] | None = None
        self._drag_moved = False

        # Written from any thread, read from the Tk thread (atomic float store).
        self._level = 0.0

    # --- thread plumbing -----------------------------------------------------
    def _ensure_thread(self) -> bool:
        with self._lock:
            if self._dead:
                return False
            if self._thread is not None:
                return self._ready.is_set() and not self._dead
            try:
                import tkinter  # noqa: F401
                from PIL import Image  # noqa: F401
                import numpy  # noqa: F401
            except Exception as exc:
                self._dead = True
                debug_log(f"bubble: tkinter/Pillow/numpy unavailable ({exc!r}); bubble disabled")
                return False
            self._thread = threading.Thread(
                target=self._tk_main, name="plume-bubble", daemon=True
            )
            self._thread.start()
        self._ready.wait(5.0)
        if not self._ready.is_set():
            debug_log("bubble: Tk root not ready after 5s, skipping this one")
            return False
        return not self._dead

    def _post(self, fn) -> None:
        """Queue ``fn`` for execution on the Tk thread. Never raises."""
        try:
            if not self._ensure_thread():
                return
            self._q.put(fn)
        except Exception as exc:  # pragma: no cover - defensive
            debug_log(f"bubble: post failed ({exc!r})")

    def _tk_main(self) -> None:
        try:
            import tkinter as tk

            root = tk.Tk()
            root.withdraw()
            self._tk = tk
            self._root = root
            try:
                self._scale = max(1.0, float(root.winfo_fpixels("1i")) / 96.0)
            except Exception:
                self._scale = 1.0
            self._renderer = GlassRenderer(scale=self._scale)
        except Exception as exc:
            with self._lock:
                self._dead = True
            debug_log(f"bubble: Tk root creation failed ({exc!r})")
            self._ready.set()
            return

        self._ready.set()
        try:
            root.after(PUMP_MS, self._pump)
            root.mainloop()
        except Exception as exc:  # pragma: no cover - defensive
            debug_log(f"bubble: Tk main loop ended ({exc!r})")
        finally:
            with self._lock:
                self._dead = True

    def _pump(self) -> None:
        """Drain queued commands. Runs on the Tk thread only."""
        while True:
            try:
                fn = self._q.get_nowait()
            except queue.Empty:
                break
            try:
                fn()
            except Exception as exc:
                debug_log(f"bubble: command failed ({exc!r})")
        if self._stopping:
            return
        try:
            self._root.after(PUMP_MS, self._pump)
        except Exception:
            pass

    # --- public API ----------------------------------------------------------
    def show(self, state: str = "listening", text: str = "À l'écoute…") -> None:
        self._post(lambda: self._do_show(state, text))

    def set_state(self, state: str, text: str = "") -> None:
        self._post(lambda: self._do_set_state(state, text))

    def set_text(self, text: str) -> None:
        """Set the body text -- the live transcript, under the status row."""
        self._post(lambda: self._do_set_body(text))

    def set_translate(self, on: bool) -> None:
        self._post(lambda: self._do_set_translate(bool(on)))

    def set_level(self, level: float) -> None:
        try:
            self._level = max(0.0, min(1.0, float(level)))
        except Exception:
            self._level = 0.0

    def flash_done(self, text: str = "Collé", ms: int = 950, body: str | None = None) -> None:
        """Closing beat: `text` on the status row, `body` (the final
        transcript) in the text area, then fade out after `ms`."""
        self._post(lambda: self._do_flash_done(text, ms, body))

    def hide(self) -> None:
        self._post(self._do_hide)

    def shutdown(self) -> None:
        with self._lock:
            if self._dead or self._thread is None:
                self._dead = True
                return
        self._post(self._do_shutdown)
        thread = self._thread
        if thread is not None:
            thread.join(2.0)
        with self._lock:
            self._dead = True

    # --- Tk thread: construction --------------------------------------------
    def _ensure_win(self) -> bool:
        if self._win is not None:
            return True
        tk = self._tk
        win = tk.Toplevel(self._root)
        self._win = win
        win.overrideredirect(True)
        try:
            win.attributes("-topmost", True)
        except Exception:
            pass
        # No -alpha and no -transparentcolor: both go through
        # SetLayeredWindowAttributes, which is mutually exclusive with the
        # UpdateLayeredWindow path used for per-pixel alpha.
        win.geometry(f"{self._renderer.canvas_w}x{self._renderer.canvas_h}+0+0")
        win.update_idletasks()

        try:
            hwnd = _window_handle(win)
            _no_activate(hwnd)
            self._layered = _LayeredWindow(hwnd)
        except Exception as exc:
            debug_log(f"bubble: layered window unavailable ({exc!r}); bubble disabled")
            self._dead = True
            return False

        win.bind("<Button-1>", self._on_press)
        win.bind("<B1-Motion>", self._on_drag)
        win.bind("<ButtonRelease-1>", self._on_release)
        return True

    # --- Tk thread: placement ------------------------------------------------
    def _relayout(self) -> None:
        """Size the bubble for the current label and body text.

        Width: the compact pill, or the card width once there is body text.
        Height: one header row plus up to BODY_MAX_LINES lines; beyond that the
        text scrolls instead of growing. Neither dimension shrinks while the
        bubble is up -- the live preview rewrites its text every second, and a
        shape that re-fits itself each time jitters in the corner of the eye.
        """
        renderer = self._renderer
        if renderer is None:
            return
        if self._body:
            width = CARD_W
        else:
            width = renderer.fit_width(self._label, self._translate)
        self._lines = renderer.wrap(self._body, width - 2 * BODY_PAD_X) if self._body else []
        visible = min(len(self._lines), BODY_MAX_LINES)
        height = GlassRenderer.card_height(visible)

        target = float(max(0, len(self._lines) - visible))
        if target < self._scroll:
            # Text got shorter (the preview window moved on): no reverse
            # animation, just show the end.
            self._scroll = target
        self._scroll_target = target

        if self._visible:
            width = max(width, self._pill_w)
            height = max(height, self._pill_h)
        if (width, height) == (self._pill_w, self._pill_h):
            return
        self._pill_w, self._pill_h = width, height
        renderer.set_size(width, height)
        if self._win is not None:
            try:
                self._win.geometry(f"{renderer.canvas_w}x{renderer.canvas_h}")
            except Exception:
                pass

    def _place(self) -> None:
        renderer = self._renderer
        sw = int(self._root.winfo_screenwidth())
        sh = int(self._root.winfo_screenheight())
        left, top, right, bottom = _work_area(sw, sh)
        cw, ch = renderer.canvas_w, renderer.canvas_h

        if self.pos is not None:
            # Stored position is the compact pill's top-left; the canvas is
            # padded. In the lower half of the screen the card grows upwards,
            # so it keeps its bottom edge and never runs off the screen.
            x = int(self.pos[0]) - renderer.pad
            y = int(self.pos[1]) - renderer.pad
            if int(self.pos[1]) > (top + bottom) // 2:
                y -= renderer.height - int(round(BUBBLE_H * self._scale))
        else:
            x = left + (right - left - cw) // 2
            margin = int(MARGIN * self._scale)
            y = top + margin if self.position == "top" else bottom - ch - margin

        vleft, vtop, vright, vbottom = _virtual_screen(sw, sh)
        x = max(vleft, min(x, vright - cw))
        y = max(vtop, min(y, vbottom - ch))
        self._xy = (x, y)

    # --- Tk thread: commands -------------------------------------------------
    def _do_show(self, state: str, text: str) -> None:
        if not self._ensure_win():
            return
        self._cancel_hide()
        self._calm = _reduced_motion()
        self._fading = False
        # The pill fades in while the orb blooms open (unless motion is off).
        self._alpha = 1.0 if self._calm else 0.0
        self._shown_at = time.monotonic() - (INTRO_S if self._calm else 0.0)
        self._last_tick = None
        # A new dictation starts from the compact pill, with no text.
        self._visible = False
        self._body, self._scroll, self._scroll_target = "", 0.0, 0.0
        self._do_set_state(state, text)
        self._relayout()
        self._place()
        try:
            self._win.deiconify()
            self._win.lift()
            self._win.attributes("-topmost", True)
        except Exception as exc:
            debug_log(f"bubble: show failed ({exc!r})")
        self._visible = True
        if self._anim_id is None:
            self._tick()

    def _do_set_state(self, state: str, text: str) -> None:
        if state not in _STATES:
            state = "listening"
        if state != self._state:
            self._state_at = time.monotonic()
        self._state = state
        if text:
            self._do_set_text(text)

    def _do_set_text(self, text: str) -> None:
        text = str(text or "")
        if text == self._label:
            return
        self._label = text
        self._relayout()
        if self._visible:
            self._place()

    def _do_set_body(self, text: str) -> None:
        text = " ".join(str(text or "").split())
        if text == self._body:
            return
        self._body = text
        self._relayout()
        if self._visible:
            self._place()

    def _do_set_translate(self, on: bool) -> None:
        self._translate = on

    def _do_flash_done(self, text: str, ms: int, body: str | None = None) -> None:
        if self._win is None:
            self._do_show("done", text or "Collé")
        else:
            self._cancel_hide()
            self._do_set_state("done", text or "Collé")
            if not self._visible:
                self._place()
                self._alpha = 1.0
                self._fading = False
                self._shown_at = time.monotonic() - INTRO_S
                self._last_tick = None
                try:
                    self._win.deiconify()
                    self._win.lift()
                except Exception:
                    pass
                self._visible = True
                if self._anim_id is None:
                    self._tick()
        if body is not None:
            self._do_set_body(body)
        try:
            self._hide_id = self._root.after(max(0, int(ms)), self._fade_out)
        except Exception:
            self._do_hide()

    def _do_hide(self) -> None:
        self._cancel_hide()
        self._visible = False
        self._fading = False
        if self._hires:
            _timer_resolution(False)
            self._hires = False
        self._state = "hidden"
        self._energy = 0.0
        self._label = ""
        self._body, self._lines = "", []
        self._scroll = self._scroll_target = 0.0
        if self._anim_id is not None:
            try:
                self._root.after_cancel(self._anim_id)
            except Exception:
                pass
            self._anim_id = None
        if self._win is not None:
            try:
                self._win.withdraw()
            except Exception:
                pass

    def _do_shutdown(self) -> None:
        self._stopping = True
        self._do_hide()
        if self._layered is not None:
            try:
                self._layered.close()
            except Exception:
                pass
            self._layered = None
        for obj in (self._win, self._root):
            try:
                if obj is not None:
                    obj.destroy()
            except Exception:
                pass
        self._win = None
        try:
            self._root.quit()
        except Exception:
            pass

    def _cancel_hide(self) -> None:
        if self._hide_id is not None:
            try:
                self._root.after_cancel(self._hide_id)
            except Exception:
                pass
            self._hide_id = None

    # --- Tk thread: drag -----------------------------------------------------
    def _on_press(self, event) -> None:
        try:
            self._drag = (event.x, event.y)
            self._drag_moved = False
        except Exception:
            self._drag = None

    def _on_drag(self, event) -> None:
        if self._drag is None or self._win is None:
            return
        try:
            self._xy = (event.x_root - self._drag[0], event.y_root - self._drag[1])
            self._drag_moved = True
            self._render()
        except Exception:
            pass

    def _on_release(self, event) -> None:
        moved = self._drag_moved
        self._drag = None
        self._drag_moved = False
        if not moved or self._renderer is None:
            return
        # Report the *pill* corner, not the padded canvas corner, so a stored
        # position means the same thing whatever the shadow padding is.
        x = int(self._xy[0]) + self._renderer.pad
        y = int(self._xy[1]) + self._renderer.pad
        self.pos = (x, y)
        if self.on_move is not None:
            try:
                self.on_move(x, y)
            except Exception as exc:
                debug_log(f"bubble: on_move callback failed ({exc!r})")

    # --- Tk thread: animation ------------------------------------------------
    def _advance(self, now: float) -> None:
        """Move the clock and ease the voice energy toward the live level.

        Frame-rate independent: Tk timers drift, and a busy machine should
        slow the frame rate, not the animation.
        """
        dt = 0.0 if self._last_tick is None else max(0.0, min(0.1, now - self._last_tick))
        self._last_tick = now
        self._dt = dt
        self._t += dt
        target = self._level ** 0.7 if self._state in ("listening", "preview") else 0.0
        rate = ATTACK if target > self._energy else RELEASE
        self._energy += (target - self._energy) * (1.0 - math.exp(-dt * rate))
        if self._fading:
            self._alpha = max(0.0, 1.0 - (now - self._fade_at) / FADE_OUT_S)
        elif self._alpha < 1.0:
            self._alpha = min(1.0, self._alpha + dt / FADE_IN_S)

    def _frame_delay(self, cost: float) -> int:
        """Milliseconds until the next frame, so frames start on a steady beat.

        The render time is subtracted from the period; if frames keep costing
        too much, the period steps down to a slower *steady* rate rather than
        alternating between fast and late frames, which reads as stutter.
        """
        self._cost = cost if self._cost is None else self._cost * 0.85 + cost * 0.15
        period = FRAME_MS
        if self._cost > 0.013:
            period = FRAME_MS_SLOW[0]
        if self._cost > 0.021:
            period = FRAME_MS_SLOW[1]
        return max(1, int(round(period - cost * 1000.0)))

    def _render(self) -> None:
        if self._layered is None or self._renderer is None:
            return
        now = time.monotonic()
        image = self._renderer.frame(
            self._state, self._label, self._t, self._energy,
            self._translate, self._lines, self._scroll,
            since=now - self._state_at,
            intro=min(1.0, (now - self._shown_at) / INTRO_S),
            calm=self._calm,
        )
        self._layered.blit(image, self._xy[0], self._xy[1], self._alpha)

    def _tick(self) -> None:
        self._anim_id = None
        if not self._visible:
            return
        if not self._hires:
            _timer_resolution(True)
            self._hires = True

        started = time.perf_counter()
        try:
            self._advance(time.monotonic())
            if self._fading and self._alpha <= 0.02:
                self._do_hide()
                return
            gap = self._scroll_target - self._scroll
            # SCROLL_EASE is the share covered per 25 ms; scale it to the
            # real time since the last frame so the slide keeps its speed.
            step = 1.0 - (1.0 - SCROLL_EASE) ** (self._dt / 0.025)
            self._scroll = (self._scroll_target if abs(gap) < 0.01
                            else self._scroll + gap * step)
            self._render()
        except Exception as exc:
            debug_log(f"bubble: animation stopped ({exc!r})")
            return

        try:
            delay = self._frame_delay(time.perf_counter() - started)
            self._anim_id = self._root.after(delay, self._tick)
        except Exception:
            self._anim_id = None

    def _fade_out(self) -> None:
        """Start the exit fade; the animation loop carries it to the end."""
        self._hide_id = None
        if self._win is None or not self._visible:
            self._do_hide()
            return
        self._fading = True
        self._fade_at = time.monotonic()
        if self._anim_id is None:
            self._tick()
