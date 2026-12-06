"""Animated pictures of the premium slot machine for Discord (plugins/casino.py: /premiumslots).

5 reels × 4 rows of Rust item pictures (the bundled ones in assets/item_images). The reels spin and stop one after
another on the grid the server already decided, then the winning lines are drawn one by one and their symbols
light up. Free games get a second, smaller and faster GIF: one free game after another with a counter and the
running total. Plays once and stays on the result.
"""
from __future__ import annotations

import io
import random
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

from PIL import Image, ImageDraw

from support import casino_games as g
from support.casino_images import ease_out
from support.plinko_image import _font, _mix

ITEMS = Path(__file__).resolve().parent.parent / "assets" / "item_images"
HOLD_MS = 9000
BG_TOP, BG_BOTTOM = (34, 18, 52), (10, 8, 20)
FREE_TOP, FREE_BOTTOM = (12, 46, 52), (6, 14, 20)
FRAME = (120, 70, 190)
CELL_BG, CELL_SCATTER = (24, 22, 40), (58, 30, 70)
GOLD, WIN = (255, 196, 60), (255, 232, 150)
LINE_COLOURS = ((255, 196, 60), (94, 234, 212), (244, 114, 182), (134, 239, 172), (147, 197, 253),
                (253, 186, 116), (196, 181, 253), (252, 165, 165))
FREE_SHOWN = 10                               # free games animated in the GIF (the embed lists them all)
FX = random.Random()                          # only the filler symbols while spinning – never the result


@dataclass(frozen=True)
class Look:
    cell: int
    gap: int
    pad: int
    head: int
    frame_ms: int
    stops: tuple[int, ...]                    # ms: when each reel stops
    line_step: int                            # ms between two winning lines appearing
    fillers: int                              # symbols that spin past on the first reel

    def size(self) -> tuple[int, int]:
        return (self.pad * 2 + g.PREMIUM_REELS * self.cell + (g.PREMIUM_REELS - 1) * self.gap,
                self.pad * 2 + self.head + g.PREMIUM_ROWS * self.cell)

    def centre(self, reel: int, row: int) -> tuple[float, float]:
        return (self.pad + reel * (self.cell + self.gap) + self.cell / 2,
                self.pad + self.head + row * self.cell + self.cell / 2)


BASE = Look(cell=84, gap=8, pad=16, head=40, frame_ms=40, stops=(1100, 1450, 1800, 2150, 2500), line_step=260,
            fillers=12)
FREE = Look(cell=60, gap=6, pad=12, head=36, frame_ms=70, stops=(420, 520, 620, 720, 820), line_step=110,
            fillers=5)


@lru_cache(maxsize=48)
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


@lru_cache(maxsize=96)
def _cell_tile(short: str, cell: int, lit: float = 0.0) -> Image.Image:
    """One cell: rounded background + the item; `lit` (0–1) makes it glow gold (a winning symbol)."""
    tile = Image.new("RGBA", (cell, cell), (0, 0, 0, 0))
    d = ImageDraw.Draw(tile)
    base = CELL_SCATTER if short == g.PREMIUM_SCATTER[0] else CELL_BG
    d.rounded_rectangle((0, 0, cell - 1, cell - 1), radius=max(6, cell // 7), fill=_mix(base, (90, 70, 20), lit * 0.6),
                        outline=_mix((48, 42, 74), GOLD, lit), width=2 + round(lit * 2))
    pic = item_picture(short, int(cell * 0.78))
    tile.alpha_composite(pic, ((cell - pic.width) // 2, (cell - pic.height) // 2))
    return tile


def size() -> tuple[int, int]:
    return BASE.size()


def _background(look: Look, top, bottom) -> Image.Image:
    w, h = look.size()
    img = Image.new("RGB", (w, h), bottom)
    d = ImageDraw.Draw(img)
    for y in range(0, h, 4):
        d.rectangle((0, y, w, y + 4), fill=_mix(top, bottom, y / h))
    d.rounded_rectangle((look.pad - 6, look.pad + look.head - 6, w - look.pad + 6, h - look.pad + 6), radius=16,
                        outline=FRAME, width=3)
    return img


def _hits(spin: g.PremiumSpin) -> set[tuple[int, int]]:
    hits = {(reel, g.PREMIUM_LINES[w["line"]][reel]) for w in spin.lines for reel in range(w["count"])}
    if spin.scatter_pays or spin.awarded:
        hits |= {(reel, row) for reel, col in enumerate(spin.grid) for row, c in enumerate(col)
                 if c == g.PREMIUM_SCATTER[0]}
    return hits


def _spin_frames(look: Look, base: Image.Image, spin: g.PremiumSpin, tail_ms: int) -> tuple[list[Image.Image], int]:
    """Frames of one spin on `base` (background with its header). -> (frames, ms until everything is shown)."""
    w, h = look.size()
    strips = []
    for i, column in enumerate(spin.grid):
        fillers = [FX.choice(g.PREMIUM_ALL) for _ in range(look.fillers + (look.fillers // 4 + 1) * i)]
        strips.append(fillers + list(column))             # the last 4 cells are the result, top to bottom
    hits = _hits(spin)
    lines = sorted(spin.lines, key=lambda x: -x["pays"])[:12]
    stop = look.stops[-1]
    done = stop + 150 + look.line_step * len(lines)
    end = done + (tail_ms if hits else tail_ms // 2)
    frames = []
    for now in list(range(0, end, look.frame_ms)) + [end]:
        img = base.copy()
        layer = Image.new("RGBA", (w, h), (0, 0, 0, 0))
        lit = min(1.0, max(0.0, (now - stop - 100) / 250)) if hits else 0.0
        lit = round(lit * 4) / 4                          # few steps: the tiles stay cached
        for reel, strip in enumerate(strips):
            last = len(strip) - g.PREMIUM_ROWS
            f = now / look.stops[reel]
            pos = last * ease_out(f) if f < 1 else last
            if 1 <= f < 1 + 120 / look.stops[reel]:      # a small bounce when the reel stops
                pos = last - 0.10 * (1 - (f - 1) * look.stops[reel] / 120)
            reel_img = Image.new("RGBA", (look.cell, look.cell * g.PREMIUM_ROWS), (0, 0, 0, 0))
            for k in range(int(pos) - 1, int(pos) + g.PREMIUM_ROWS + 1):
                if 0 <= k < len(strip):
                    glow = lit if f >= 1 and (reel, k - last) in hits else 0.0
                    reel_img.alpha_composite(_cell_tile(strip[k], look.cell, glow),
                                             (0, round((k - pos) * look.cell)))
            layer.alpha_composite(reel_img, (look.pad + reel * (look.cell + look.gap), look.pad + look.head))
        img.paste(layer, (0, 0), layer)
        d = ImageDraw.Draw(img)
        for j, win in enumerate(lines):                  # winning lines appear one after another
            if now >= stop + 150 + look.line_step * j:
                points = [look.centre(reel, row) for reel, row in enumerate(g.PREMIUM_LINES[win["line"]])]
                colour = LINE_COLOURS[j % len(LINE_COLOURS)]
                d.line(points, fill=(0, 0, 0), width=max(5, look.cell // 10), joint="curve")
                d.line(points, fill=colour, width=max(3, look.cell // 20), joint="curve")
                r = max(4, look.cell // 14)
                for p in points[:win["count"]]:
                    d.ellipse((p[0] - r, p[1] - r, p[0] + r, p[1] + r), fill=colour, outline=(0, 0, 0))
        frames.append(img)
    return frames, done


def premium_gif(spin: g.PremiumSpin) -> tuple[bytes, float]:
    """The paid spin. -> (GIF, seconds until everything is shown: the last reel stopped, every line drawn)."""
    base = _background(BASE, BG_TOP, BG_BOTTOM)
    w, _ = BASE.size()
    ImageDraw.Draw(base).text((w / 2, BASE.pad + BASE.head / 2 - 4), "PREMIUM SLOTS", anchor="mm", fill=WIN,
                              font=_font(22))
    frames, done = _spin_frames(BASE, base, spin, 500)
    if spin.awarded:                                    # free games won: a banner on the last frame
        last = frames[-1].copy()
        d = ImageDraw.Draw(last, "RGBA")
        _, h = BASE.size()
        d.rounded_rectangle((40, h / 2 - 34, w - 40, h / 2 + 34), radius=14, fill=(10, 8, 20, 225),
                            outline=GOLD, width=3)
        d.text((w / 2, h / 2 - 10), f"{spin.awarded} FREE GAMES", anchor="mm", fill=WIN, font=_font(26))
        d.text((w / 2, h / 2 + 18), f"wins x{g.PREMIUM_FREE_MULTIPLIER}", anchor="mm", fill=(230, 230, 230),
               font=_font(16))
        frames += [last] * 3
        done += 3 * BASE.frame_ms
    return _to_gif(frames, BASE.frame_ms), done / 1000


def free_games_gif(spin: g.PremiumSpin, fmt=lambda m: f"{float(m):g}x") -> tuple[bytes, float]:
    """The free games of a paid spin, one after another (the first FREE_SHOWN). `fmt` writes a win × the bet.
    -> (GIF, seconds it runs)."""
    w, _ = FREE.size()
    frames: list[Image.Image] = []
    total = 0
    played = spin.free[:FREE_SHOWN]
    games = spin.awarded
    so_far = 0
    for n, free in enumerate(played):
        games += free.awarded
        base = _background(FREE, FREE_TOP, FREE_BOTTOM)
        d = ImageDraw.Draw(base)
        d.text((FREE.pad + 2, FREE.pad + FREE.head / 2 - 4), f"FREE GAME {n + 1}/{games}", anchor="lm", fill=WIN,
               font=_font(17))
        d.text((w - FREE.pad - 2, FREE.pad + FREE.head / 2 - 4), f"won {fmt(so_far)}", anchor="rm",
               fill=(200, 240, 230), font=_font(15))
        spin_frames, done = _spin_frames(FREE, base, free, 420)
        so_far += free.multiplier * g.PREMIUM_FREE_MULTIPLIER
        tail = spin_frames[-1].copy()                     # the running total after this game
        td = ImageDraw.Draw(tail)
        td.rectangle((w / 2, FREE.pad, w - FREE.pad, FREE.pad + FREE.head - 8), fill=_mix(FREE_TOP, FREE_BOTTOM, .05))
        td.text((w - FREE.pad - 2, FREE.pad + FREE.head / 2 - 4), f"won {fmt(so_far)}", anchor="rm",
                fill=(255, 232, 150) if free.multiplier else (200, 240, 230), font=_font(15))
        frames += spin_frames + [tail] * 3
        total += (len(spin_frames) + 3) * FREE.frame_ms
    if len(spin.free) > FREE_SHOWN:
        last = frames[-1].copy()
        d = ImageDraw.Draw(last, "RGBA")
        _, h = FREE.size()
        d.rounded_rectangle((24, h - 60, w - 24, h - 20), radius=10, fill=(6, 14, 20, 230), outline=GOLD, width=2)
        d.text((w / 2, h - 40), f"+ {len(spin.free) - FREE_SHOWN} more free games", anchor="mm", fill=WIN,
               font=_font(16))
        frames.append(last)
        total += FREE.frame_ms
    return _to_gif(frames, FREE.frame_ms), total / 1000


def _to_gif(frames: list[Image.Image], frame_ms: int) -> bytes:
    sample = Image.new("RGB", (frames[0].width, frames[0].height * 2))
    sample.paste(frames[len(frames) // 3], (0, 0))
    sample.paste(frames[-1], (0, frames[0].height))
    palette = sample.quantize(colors=200, method=Image.Quantize.MEDIANCUT)
    first, *rest = [f.quantize(palette=palette, dither=Image.Dither.NONE) for f in frames]
    out = io.BytesIO()
    first.save(out, format="GIF", save_all=True, append_images=rest, optimize=False, disposal=1,
               duration=[frame_ms] * (len(frames) - 1) + [HOLD_MS])
    return out.getvalue()
