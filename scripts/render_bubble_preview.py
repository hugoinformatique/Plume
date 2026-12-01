"""Render the floating bubble off-screen, for docs and visual review.

No Tk, no Windows: it drives `GlassRenderer` directly and composites the
frames over a light document and a dark editor, the two places the bubble
actually lives.

    python scripts/render_bubble_preview.py                 # docs/bubble.png
    python scripts/render_bubble_preview.py --gif out.gif   # + an animated loop
    python scripts/render_bubble_preview.py --scale 2 --out shot.png
"""

from __future__ import annotations

import argparse
import math
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from PIL import Image, ImageDraw  # noqa: E402

from floating_bubble import CARD_W, GlassRenderer, _load_font  # noqa: E402

LIGHT, DARK = (255, 255, 255), (30, 31, 36)

# (title, state, label, energy, t, since, body lines)
SCENES = [
    ("À l'écoute, silence", "listening", "À l'écoute…", 0.05, 0.8, 5.0, None),
    ("À l'écoute, voix forte", "listening", "À l'écoute…", 0.85, 2.1, 5.0, None),
    ("Aperçu en direct", "listening", "À l'écoute…", 0.55, 3.4, 5.0,
     ["Je te confirme le rendez-vous de mardi", "à 14 h, on fera le point sur le devis"]),
    ("Transcription", "transcribing", "Transcription…", 0.0, 1.3, 0.6, None),
    ("Collé", "done", "Collé", 0.0, 0.5, 0.42, None),
]


def bubble(renderer: GlassRenderer, scene) -> Image.Image:
    _, state, label, energy, t, since, lines = scene
    if lines:
        renderer.set_size(CARD_W, GlassRenderer.card_height(len(lines)))
    else:
        renderer.set_size(renderer.fit_width(label))
    return renderer.frame(state, label, t, energy, lines=lines, since=since)


def sheet(scale: float) -> Image.Image:
    renderer = GlassRenderer(scale=scale)
    frames = [bubble(renderer, s) for s in SCENES]
    title_font = _load_font(int(13 * scale), bold=True)
    small = _load_font(int(11 * scale), bold=False)
    col_w = max(f.width for f in frames) + int(48 * scale)
    row_gap = int(22 * scale)
    height = int(56 * scale) + sum(f.height + row_gap for f in frames)
    out = Image.new("RGB", (col_w * 2, height))
    for col, (bg, ink, name) in enumerate(((LIGHT, (40, 42, 48), "Sur un document clair"),
                                           (DARK, (210, 212, 218), "Sur un éditeur sombre"))):
        x0 = col * col_w
        out.paste(bg, (x0, 0, x0 + col_w, height))
        draw = ImageDraw.Draw(out)
        draw.text((x0 + int(24 * scale), int(18 * scale)), name, font=title_font, fill=ink)
        y = int(56 * scale)
        for scene, frame in zip(SCENES, frames):
            draw.text((x0 + int(24 * scale), y - int(6 * scale)), scene[0], font=small, fill=ink)
            out.paste(frame, (x0 + int(10 * scale), y + int(6 * scale)), frame)
            y += frame.height + row_gap
    return out


def loop(scale: float, seconds: float = 6.0, fps: int = 25) -> list[Image.Image]:
    """Listening with a synthetic voice, then transcribing, then done."""
    renderer = GlassRenderer(scale=scale)
    renderer.set_size(renderer.fit_width("Transcription…"))
    frames = []
    energy = 0.0
    n = int(seconds * fps)
    for i in range(n):
        t = i / fps
        if t < 3.6:
            state, label, since = "listening", "À l'écoute…", t
            syll = max(0.0, math.sin(t * 7.3)) * max(0.0, math.sin(t * 1.9 + 0.4))
            target = (0.25 + 0.75 * syll) ** 0.6 if 0.4 < t < 3.3 else 0.0
        elif t < 5.0:
            state, label, since, target = "transcribing", "Transcription…", t - 3.6, 0.0
        else:
            state, label, since, target = "done", "Collé", t - 5.0, 0.0
        rate = 16.0 if target > energy else 4.5
        energy += (target - energy) * (1 - math.exp(-rate / fps))
        bub = renderer.frame(state, label, t, energy, since=since, intro=min(1.0, t / 0.32))
        canvas = Image.new("RGBA", (bub.width * 2 + 8, bub.height), LIGHT + (255,))
        canvas.paste(DARK + (255,), (bub.width + 8, 0, canvas.width, bub.height))
        canvas.alpha_composite(bub, (0, 0))
        canvas.alpha_composite(bub, (bub.width + 8, 0))
        frames.append(canvas.convert("RGB"))
    return frames


def main() -> None:
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--out", default=os.path.join(root, "docs", "bubble.png"))
    parser.add_argument("--scale", type=float, default=1.5)
    parser.add_argument("--gif", help="also write an animated loop here")
    args = parser.parse_args()
    sheet(args.scale).save(args.out)
    print(f"wrote {args.out}")
    if args.gif:
        frames = loop(args.scale)
        frames[0].save(args.gif, save_all=True, append_images=frames[1:],
                       duration=40, loop=0, optimize=True)
        print(f"wrote {args.gif} ({len(frames)} frames)")


if __name__ == "__main__":
    main()
