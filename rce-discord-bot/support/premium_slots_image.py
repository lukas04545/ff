"""Animated picture of the premium slot machine for Discord (plugins/casino.py: /premiumslots).

5 reels × 4 rows of Rust item pictures (the bundled ones in assets/item_images). The reels spin and stop one after
another on the grid the server already decided, then the winning lines are drawn one by one and their symbols
light up. Plays once and stays on the result.
"""
from __future__ import annotations

import io
import random
from functools import lru_cache
from pathlib import Path

from PIL import Image, ImageDraw

from support import casino_games as g
from support.casino_images import ease_out
from support.plinko_image import _font, _mix

ITEMS = Path(__file__).resolve().parent.parent / "assets" / "item_images"
CELL, GAP, PAD, HEAD = 84, 8, 16, 40
FRAME_MS, HOLD_MS = 40, 9000
STOPS = (1100, 1450, 1800, 2150, 2500)        # ms: when each reel stops
LINE_STEP = 260                               # ms between two winning lines appearing
BG_TOP, BG_BOTTOM = (34, 18, 52), (10, 8, 20)
FRAME, FRAME_LIGHT = (120, 70, 190), (190, 150, 255)
CELL_BG, CELL_SCATTER = (24, 22, 40), (58, 30, 70)
GOLD, WIN = (255, 196, 60), (255, 232, 150)
LINE_COLOURS = ((255, 196, 60), (94, 234, 212), (244, 114, 182), (134, 239, 172), (147, 197, 253),
                (253, 186, 116), (196, 181, 253), (252, 165, 165))
FX = random.Random()                          # only the filler symbols while spinning – never the result


@lru_cache(maxsize=32)
def item_picture(short: str, size: int) -> Image.Image:
    """The item's bundled picture, fitted into size × size (transparent background)."""
    try:
        img = Image.open(ITEMS / f"{short.replace(' ', '_')}.webp").convert("RGBA")
    except OSError:
        img = Image.new("RGBA", (size, size), (0, 0, 0, 0))
        ImageDraw.Draw(img).text((size / 2, size / 2), short[:10], anchor="mm", fill=(230, 230, 230),
                                 font=_font(max(10, size // 6)))
        return img
    img.thumbnail((size, size), Image.LANCZOS)
    out = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    out.paste(img, ((size - img.width) // 2, (size - img.height) // 2), img)
    return out


def _cell_tile(short: str, lit: float = 0.0) -> Image.Image:
    """One cell: rounded background + the item; `lit` (0–1) makes it glow gold (a winning symbol)."""
    tile = Image.new("RGBA", (CELL, CELL), (0, 0, 0, 0))
    d = ImageDraw.Draw(tile)
    base = CELL_SCATTER if short == g.PREMIUM_SCATTER[0] else CELL_BG
    d.rounded_rectangle((0, 0, CELL - 1, CELL - 1), radius=12, fill=_mix(base, (90, 70, 20), lit * 0.6),
                        outline=_mix((48, 42, 74), GOLD, lit), width=2 + round(lit * 2))
    pic = item_picture(short, int(CELL * 0.78))
    tile.alpha_composite(pic, ((CELL - pic.width) // 2, (CELL - pic.height) // 2))
    return tile


def size() -> tuple[int, int]:
    return PAD * 2 + g.PREMIUM_REELS * CELL + (g.PREMIUM_REELS - 1) * GAP, PAD * 2 + HEAD + g.PREMIUM_ROWS * CELL


def _centre(reel: int, row: int) -> tuple[float, float]:
    return PAD + reel * (CELL + GAP) + CELL / 2, PAD + HEAD + row * CELL + CELL / 2


def _background() -> Image.Image:
    w, h = size()
    img = Image.new("RGB", (w, h), BG_BOTTOM)
    d = ImageDraw.Draw(img)
    for y in range(0, h, 4):
        d.rectangle((0, y, w, y + 4), fill=_mix(BG_TOP, BG_BOTTOM, y / h))
    d.rounded_rectangle((PAD - 6, PAD + HEAD - 6, w - PAD + 6, h - PAD + 6), radius=16, outline=FRAME, width=3)
    d.text((w / 2, PAD + HEAD / 2 - 4), "PREMIUM SLOTS", anchor="mm", fill=WIN, font=_font(22))
    return img


def premium_gif(grid: list[list[str]], lines: list[dict], scatter_win: bool = False) -> tuple[bytes, float]:
    """-> (GIF, seconds until everything is shown: the last reel stopped and every winning line drawn).
    `scatter_win`: the Supply Signals pay – they light up too."""
    w, h = size()
    base = _background()
    strips = []
    for i, column in enumerate(grid):
        fillers = [FX.choice(g.PREMIUM_ALL) for _ in range(12 + 3 * i)]
        strips.append(fillers + list(column))             # the last 4 cells are the result, top to bottom
    hits = {(reel, g.PREMIUM_LINES[win["line"]][reel]) for win in lines for reel in range(win["count"])}
    if scatter_win:
        hits |= {(reel, row) for reel, col in enumerate(grid) for row, c in enumerate(col)
                 if c == g.PREMIUM_SCATTER[0]}
    shown_lines = lines[:12]
    done = STOPS[-1] + 200 + LINE_STEP * len(shown_lines)
    end = done + (500 if hits else 300)
    frames = []
    for now in list(range(0, end, FRAME_MS)) + [end]:
        img = base.copy()
        layer = Image.new("RGBA", (w, h), (0, 0, 0, 0))
        lit = min(1.0, max(0.0, (now - STOPS[-1] - 150) / 300)) if hits else 0.0
        for reel, strip in enumerate(strips):
            last = len(strip) - g.PREMIUM_ROWS
            f = now / STOPS[reel]
            pos = last * ease_out(f) if f < 1 else last
            if 1 <= f < 1 + 140 / STOPS[reel]:            # a small bounce when the reel stops
                pos = last - 0.10 * (1 - (f - 1) * STOPS[reel] / 140)
            x = PAD + reel * (CELL + GAP)
            reel_img = Image.new("RGBA", (CELL, CELL * g.PREMIUM_ROWS), (0, 0, 0, 0))
            for k in range(int(pos) - 1, int(pos) + g.PREMIUM_ROWS + 1):
                if 0 <= k < len(strip):
                    row = k - last
                    glow = lit if f >= 1 and (reel, row) in hits else 0.0
                    reel_img.alpha_composite(_cell_tile(strip[k], glow), (0, round((k - pos) * CELL)))
            layer.alpha_composite(reel_img, (x, PAD + HEAD))
        img.paste(layer, (0, 0), layer)
        d = ImageDraw.Draw(img)
        for j, win in enumerate(shown_lines):            # winning lines appear one after another
            if now >= STOPS[-1] + 200 + LINE_STEP * j:
                points = [_centre(reel, row) for reel, row in enumerate(g.PREMIUM_LINES[win["line"]])]
                colour = LINE_COLOURS[j % len(LINE_COLOURS)]
                d.line(points, fill=(0, 0, 0), width=8, joint="curve")
                d.line(points, fill=colour, width=4, joint="curve")
                for p in points[:win["count"]]:
                    d.ellipse((p[0] - 6, p[1] - 6, p[0] + 6, p[1] + 6), fill=colour, outline=(0, 0, 0))
        frames.append(img)
    return _to_gif(frames), done / 1000


def _to_gif(frames: list[Image.Image]) -> bytes:
    sample = Image.new("RGB", (frames[0].width, frames[0].height * 2))
    sample.paste(frames[len(frames) // 3], (0, 0))
    sample.paste(frames[-1], (0, frames[0].height))
    palette = sample.quantize(colors=200, method=Image.Quantize.MEDIANCUT)
    first, *rest = [f.quantize(palette=palette, dither=Image.Dither.NONE) for f in frames]
    out = io.BytesIO()
    first.save(out, format="GIF", save_all=True, append_images=rest, optimize=False, disposal=1,
               duration=[FRAME_MS] * (len(frames) - 1) + [HOLD_MS])
    return out.getvalue()
