"""Drawing for the pill: surfaces, icons, voice bars and the live text card.

Everything is drawn once at four times the size, scaled down (so edges are smooth) and cached
as a mask; a frame is then only a few small pastes. All sizes ending in _px and all positions
are physical pixels, everything else is logical pixels that get multiplied by the screen scale.
"""

from __future__ import annotations

import difflib
import math
import re
from dataclasses import dataclass
from functools import lru_cache

from PIL import Image, ImageDraw, ImageFilter, ImageFont

try:
    from bidi.algorithm import get_display as _bidi
except ImportError:  # right-to-left text then renders in logical order
    def _bidi(text: str, base_dir: str | None = None) -> str:
        return text

Colour = tuple[int, int, int]
Box = tuple[int, int, int, int]

SURFACE: Colour = (20, 20, 23)
TEXT: Colour = (245, 245, 247)
MUTED: Colour = (168, 168, 180)
RED: Colour = (239, 83, 80)
GREEN: Colour = (74, 201, 126)
AMBER: Colour = (245, 184, 75)
ASK: Colour = (190, 166, 255)
WHITE: Colour = (255, 255, 255)

_SURFACE_ALPHA = 245
_SS = 4  # supersampling factor for shapes
SHADOW_PAD = 22  # room for the shadow around a surface
_SHADOW_DROP, _SHADOW_BLUR, _SHADOW_ALPHA = 4, 7, 110

IDLE_H, PILL_H = 8, 36
ICON = 16  # side of the box an icon is drawn in
BARS, _BAR_W, _BAR_PITCH, _BAR_MAX = 9, 3, 7, 11  # _BAR_MAX: half height of the tallest bar
BARS_W = (BARS - 1) * _BAR_PITCH + _BAR_W

CARD_W, MAX_LINES = 420, 3
_CARD_RADIUS, _CARD_PAD_X, _CARD_PAD_Y, _LINE_H = 18, 18, 12, 23
_WORD_FADE = 0.12
_MAX_WORDS = 150  # far more than the card shows; keeps matching cheap in a long recording

_RTL = re.compile("[\u0590-\u08ff\ufb1d-\ufdff\ufe70-\ufeff]")


def _font(name: str, size: float) -> ImageFont.FreeTypeFont:
    try:
        # Basic layout: right-to-left text is put in display order by _bidi, not by the font engine.
        return ImageFont.truetype(rf"C:\Windows\Fonts\{name}", max(8, round(size)),
                                  layout_engine=ImageFont.Layout.BASIC)
    except OSError:
        return ImageFont.load_default(max(8, round(size)))


def mix(a: Colour, b: Colour, amount: float) -> Colour:
    return tuple(round(x + (y - x) * amount) for x, y in zip(a, b))


def is_rtl(text: str) -> bool:
    """One direction for a whole paragraph: right to left when most of its letters are."""
    rtl = len(_RTL.findall(text))
    return rtl > sum(c.isalpha() for c in text) - rtl


@lru_cache(65)
def _fade_table(step: int) -> list[int]:
    return [round(v * step / 64) for v in range(256)]


def faded(mask: Image.Image, alpha: float) -> Image.Image:
    """A mask made weaker, in steps too fine to see."""
    step = round(alpha * 64)
    return mask if step >= 64 else mask.point(_fade_table(step))


def stamp(canvas: Image.Image, mask: Image.Image, x: float, y: float, colour: Colour,
          alpha: float = 1.0, clip: Box | None = None) -> None:
    """Paint `colour` through a mask at (x, y), keeping inside the clip box."""
    if alpha <= 0.004:
        return
    x, y = round(x), round(y)
    left, top, right, bottom = clip or (0, 0, canvas.width, canvas.height)
    crop = (max(0, left - x), max(0, top - y), min(mask.width, right - x), min(mask.height, bottom - y))
    if crop[0] >= crop[2] or crop[1] >= crop[3]:
        return
    if crop != (0, 0, mask.width, mask.height):
        mask = mask.crop(crop)
    canvas.paste((*colour, 255), (x + crop[0], y + crop[1]), faded(mask, alpha))


class Painter:
    """The cached building blocks, at one screen scale."""

    def __init__(self, scale: float) -> None:
        self.s = scale
        self.pad = round(SHADOW_PAD * scale)
        self.label_font = _font("seguisb.ttf", 13 * scale)
        self.text_font = _font("segoeui.ttf", 15.5 * scale)
        self._base = lru_cache(160)(self._draw_base)
        self.label = lru_cache(64)(self._draw_label)
        self.word = lru_cache(512)(lambda text: self._draw_text(text, self.text_font))
        self.card = lru_cache(4)(self._draw_card)
        self.word_width = lru_cache(512)(self.text_font.getlength)
        self.icon = lru_cache(64)(self._draw_icon)
        self.blob = lru_cache(512)(self._draw_blob)

    def warm_up(self) -> None:
        """Draw every surface the pill grows through, so not even the first opening drops a frame."""
        for height in range(round(IDLE_H * self.s), round(PILL_H * self.s) + 1):
            self.pill(round(IDLE_H * self.s), height)
        self.card(round(PILL_H * self.s))

    # --- surfaces ---

    def _draw_base(self, core: int, height: int, radius: int, edge: int) -> Image.Image:
        """A small rounded surface with its shadow, later stretched to any size."""
        pad, s = self.pad, self.s
        out = Image.new("RGBA", (core + 2 * pad, height + 2 * pad), (0, 0, 0, 0))
        shadow = Image.new("L", out.size, 0)
        drop = round(_SHADOW_DROP * s)
        ImageDraw.Draw(shadow).rounded_rectangle((pad, pad + drop, pad + core - 1, pad + height + drop - 1),
                                                 radius=radius, fill=_SHADOW_ALPHA)
        out.putalpha(shadow.filter(ImageFilter.GaussianBlur(_SHADOW_BLUR * s)))
        big = Image.new("RGBA", (core * _SS, height * _SS), (*SURFACE, 0))
        draw = ImageDraw.Draw(big)
        box = (0, 0, big.width - 1, big.height - 1)
        draw.rounded_rectangle(box, radius=radius * _SS, fill=(*SURFACE, _SURFACE_ALPHA))
        lit = mix(SURFACE, WHITE, edge / 255)  # opaque, so no light line bleeds in from a bright background
        draw.rounded_rectangle(box, radius=radius * _SS, outline=(*lit, 255), width=max(1, round(s * _SS)))
        out.alpha_composite(big.reduce(_SS), (pad, pad))
        return out

    def pill(self, width_px: int, height_px: int) -> Image.Image:
        """The pill with its shadow. The edge gets brighter as it shrinks, so the idle pill shows on dark."""
        grown = min(1.0, max(0.0, (height_px / self.s - IDLE_H) / (PILL_H - IDLE_H)))
        return self._stretch(width_px, height_px, height_px // 2, round(89 - 58 * grown), tall=False)

    def _draw_card(self, height_px: int) -> Image.Image:
        return self._stretch(round(CARD_W * self.s), height_px, round(_CARD_RADIUS * self.s), 31, tall=True)

    def _stretch(self, width: int, height: int, radius: int, edge: int, tall: bool) -> Image.Image:
        """A surface of any size, from the cached one: the corners are copied, the middle is repeated."""
        reach = round(3 * _SHADOW_BLUR * self.s)  # past this distance the shadow of a corner is flat
        core = 2 * (radius + reach) + 1
        base = self._base(core, core if tall else height, radius, edge)
        out = _stretch_axis(base, width + 2 * self.pad, 0)
        return _stretch_axis(out, height + 2 * self.pad, 1) if tall else out

    # --- masks ---

    def _draw_blob(self, width: float, height: float) -> Image.Image:
        """A shape with fully round ends, `width` x `height` pixels, centred in a whole-pixel box."""
        w, h = math.ceil(width), math.ceil(height)
        big = Image.new("L", (w * _SS, h * _SS), 0)
        dx, dy = (w - width) * _SS / 2, (h - height) * _SS / 2
        ImageDraw.Draw(big).rounded_rectangle((dx, dy, w * _SS - 1 - dx, h * _SS - 1 - dy),
                                              radius=min(width, height) * _SS / 2, fill=255)
        return big.reduce(_SS)

    def _draw_text(self, text: str, font: ImageFont.FreeTypeFont, rtl: bool | None = None) -> Image.Image:
        if _RTL.search(text):
            text = _bidi(text, base_dir="R" if (is_rtl(text) if rtl is None else rtl) else "L")
        ascent, descent = font.getmetrics()
        mask = Image.new("L", (math.ceil(font.getlength(text)) + 2, ascent + descent), 0)
        ImageDraw.Draw(mask).text((0, 0), text, font=font, fill=255)
        return mask

    def line(self, text: str, rtl: bool) -> Image.Image:
        """A whole line with right-to-left words in it, in display order."""
        return self._draw_text(text, self.text_font, rtl)

    def _draw_label(self, text: str, max_width: float = 1e6) -> Image.Image:
        """Text in the pill, shortened with an ellipsis when wider than max_width logical pixels."""
        return self._draw_text(shorten(text, self.label_font, max_width * self.s), self.label_font)

    def _draw_icon(self, name: str, progress: float = 1.0) -> Image.Image:
        """An icon in a 16 px box. `progress` draws the tick stroke part of the way."""
        side = round(ICON * self.s)
        big = Image.new("L", (side * _SS, side * _SS), 0)
        draw = ImageDraw.Draw(big)
        k = big.width / ICON
        line = lambda points, width=1.75, fill=255: _stroke(draw, [(x * k, y * k) for x, y in points], width * k, fill)
        box = lambda *v: tuple(x * k for x in v)  # noqa: E731
        if name in ("mic", "mute"):
            draw.rounded_rectangle(box(5.4, 1, 10.6, 9.6), radius=2.6 * k, fill=255)
            draw.arc(box(2.7, 2.6, 13.3, 12.6), 8, 172, fill=255, width=round(1.5 * k))
            line([(8, 12.4), (8, 14.8)], 1.5)
            if name == "mute":
                line([(1.7, 0.6), (15.3, 14.2)], 1.9, 0)  # a gap beside the slash keeps it readable
                line([(1.6, 2), (14, 14.4)], 1.6)
        elif name == "rec":
            draw.ellipse(box(3, 3, 13, 13), fill=255)
        elif name == "stop":
            draw.rounded_rectangle(box(3, 3, 13, 13), radius=2.5 * k, fill=255)
        elif name == "x":
            line([(4, 4), (12, 12)])
            line([(4, 12), (12, 4)])
        elif name == "tick":
            line(_part([(2.4, 8.4), (6.4, 12.4), (13.6, 4.2)], progress), 2.1)
        elif name == "copied":
            draw.rounded_rectangle(box(5.4, 1, 15, 10.6), radius=2.6 * k, outline=255, width=round(1.6 * k))
            draw.rounded_rectangle(box(0.2, 4.6, 11.4, 15.8), radius=3 * k, fill=0)
            draw.rounded_rectangle(box(1, 5.4, 10.6, 15), radius=2.6 * k, fill=255)
        elif name == "offline":
            draw.ellipse(box(3, 3, 13, 13), outline=255, width=round(2 * k))
        elif name in ("error", "info"):
            draw.ellipse(box(0.4, 0.4, 15.6, 15.6), fill=255)
            flip = (lambda y: y) if name == "error" else (lambda y: 16 - y)
            line([(8, flip(4.6)), (8, flip(8.8))], 1.9, 0)
            line([(8, flip(11.6)), (8, flip(11.6))], 2.1, 0)
        return big.reduce(_SS)

    # --- moving parts ---

    def bars(self, canvas: Image.Image, x: float, cy: float, heights: list[float], colour: Colour,
             alpha: float, clip: Box) -> None:
        """The voice bars; heights are 0..1 and a bar at 0 is a dot. Whole-pixel widths keep them even."""
        width, pitch = max(2, round(_BAR_W * self.s)), round(_BAR_PITCH * self.s)
        x += (BARS_W * self.s - ((BARS - 1) * pitch + width)) / 2
        for i, height in enumerate(heights):
            # Steps of half a pixel are too small to see and keep the cache small.
            tall = round(2 * max(width, (_BAR_W + height * (2 * _BAR_MAX - _BAR_W)) * self.s)) / 2
            mask = self.blob(width, tall)
            stamp(canvas, mask, x + i * pitch, cy - mask.height / 2, colour, alpha, clip)

    def dots(self, canvas: Image.Image, x: float, cy: float, phase: float, colour: Colour,
             alpha: float, clip: Box) -> None:
        """Three dots that light up one after the other."""
        size = round(5 * self.s)
        for i in range(3):
            glow = max(0.0, math.sin(phase - i * 0.75)) ** 2
            stamp(canvas, self.blob(size, size), x + i * 9 * self.s, cy - size / 2, colour,
                  alpha * (0.36 + 0.64 * glow), clip)


def _stretch_axis(base: Image.Image, size: int, axis: int) -> Image.Image:
    """Make `base` longer or shorter along an axis by repeating or dropping its middle."""
    box = lambda a, b: (a, 0, b, base.height) if axis == 0 else (0, a, base.width, b)  # noqa: E731
    length = base.size[axis]
    if size == length:
        return base.copy()
    cap = min(length, size) // 2
    out = Image.new("RGBA", (size, base.height) if axis == 0 else (base.width, size))
    out.paste(base.crop(box(0, cap)), box(0, cap))
    end = size - cap if size > length else cap
    out.paste(base.crop(box(length - (size - end), length)), box(end, size))
    if end > cap:
        middle = base.crop(box(cap, cap + 1))
        out.paste(middle.resize((end - cap, base.height) if axis == 0 else (base.width, end - cap)), box(cap, end))
    return out


def _stroke(draw: ImageDraw.ImageDraw, points: list[tuple[float, float]], width: float, fill: int) -> None:
    """A line with round ends and joints."""
    draw.line(points, fill=fill, width=round(width))
    r = width / 2
    for x, y in points:
        draw.ellipse((x - r, y - r, x + r, y + r), fill=fill)


def _part(points: list[tuple[float, float]], progress: float) -> list[tuple[float, float]]:
    """The first part of a path, by length."""
    left = progress * sum(math.dist(a, b) for a, b in zip(points, points[1:]))
    out = [points[0]]
    for a, b in zip(points, points[1:]):
        step = math.dist(a, b)
        share = min(1.0, left / step)
        out.append((a[0] + (b[0] - a[0]) * share, a[1] + (b[1] - a[1]) * share))
        left -= step
        if left <= 0:
            break
    return out


def shorten(text: str, font: ImageFont.FreeTypeFont, width_px: float) -> str:
    if font.getlength(text) <= width_px:
        return text
    while text and font.getlength(text + "…") > width_px:
        text = text[:-1]
    return text.rstrip() + "…"


# --- the live text card --------------------------------------------------------

@dataclass
class _Word:
    text: str
    born: float  # when it appeared, for the fade-in


def _same(word: str) -> str:
    """What makes two words the same: capitals and punctuation often change between previews."""
    return word.casefold().strip(".,!?;:…\"'") or word


def _row(lines: list[list[_Word]], index: int) -> int:
    """The line that the word with this number is in."""
    for row, line in enumerate(lines):
        index -= len(line)
        if index < 0:
            break
    return row


class Card:
    """The live text: fixed width, last three lines. Words stay where they were first shown.

    Every update brings the whole text again, often with a corrected word or without its start.
    Line breaks are therefore remembered by the word they come before, instead of wrapping anew.
    """

    def __init__(self, painter: Painter) -> None:
        self._p = painter
        self._width = (CARD_W - 2 * _CARD_PAD_X) * painter.s
        self._space = painter.text_font.getlength(" ")
        self.lines: list[list[_Word]] = []
        self.rtl = False
        self._cache: tuple[int, int, Image.Image] | None = None
        self._fading_until = 0.0
        self._source = ""

    def clear(self) -> None:
        self.lines, self._cache, self._fading_until, self._source = [], None, 0.0, ""

    def set_text(self, text: str, now: float) -> int:
        """Take over the new text. Returns by how many rows the words that were already there have moved,
        which happens when the start of a long text drops away."""
        if text == self._source:
            return 0
        self._source = text
        texts = text.split()[-_MAX_WORDS:]
        old = [word for line in self.lines for word in line]
        starts, at = set(), 0  # old words that begin a line
        for line in self.lines:
            starts.add(at)
            at += len(line)
        words = [_Word(shorten(t, self._p.text_font, self._width), now) for t in texts]
        breaks, last = set(), None
        matcher = difflib.SequenceMatcher(None, [_same(w.text) for w in old], [_same(w.text) for w in words],
                                          autojunk=False)
        for tag, a, a_end, b, b_end in matcher.get_opcodes():
            if tag == "equal" or (tag == "replace" and a_end - a == b_end - b):
                for i, j in zip(range(a, a_end), range(b, b_end)):
                    if tag == "equal":
                        words[j].born = old[i].born
                        last = i, j
                    if i in starts:
                        breaks.add(j)
            elif a in starts:  # whatever comes instead of the start of a line begins that line
                breaks.add(b)
        self.rtl = is_rtl(text)
        moved = -_row(self.lines, last[0]) if last else 0
        self.lines = self._wrap(words, breaks)
        moved += _row(self.lines, last[1]) if last else 0
        self._cache = None
        self._fading_until = max((w.born for w in words), default=0.0) + _WORD_FADE
        return moved

    def _wrap(self, words: list[_Word], breaks: set[int]) -> list[list[_Word]]:
        lines: list[list[_Word]] = []
        used = 0.0
        for i, word in enumerate(words):
            width = self._p.word_width(word.text)
            overflow = bool(lines) and used + self._space + width > self._width
            if overflow and i not in breaks:
                breaks = set()  # the text got longer here, so what follows has to flow on
            if not lines or overflow or i in breaks:
                lines.append([word])
                used = width
            else:
                lines[-1].append(word)
                used += self._space + width
        return lines

    def fading(self, now: float) -> bool:
        return now < self._fading_until

    def height_px(self, lines: float) -> int:
        return round((2 * _CARD_PAD_Y + min(MAX_LINES, max(1.0, lines)) * _LINE_H) * self._p.s)

    def render(self, lines: float, now: float, motion: bool = True) -> Image.Image:
        """The card while showing `lines` lines (a fraction while it grows or scrolls), with its shadow."""
        height, at = self.height_px(lines), round(lines * 100)
        fading = motion and self.fading(now)
        if not fading and self._cache and self._cache[:2] == (height, at):
            return self._cache[2]
        p, s = self._p, self._p.s
        image = p.card(height).copy()
        scroll = max(0.0, lines - MAX_LINES)
        left, right = p.pad + _CARD_PAD_X * s, p.pad + (CARD_W - _CARD_PAD_X) * s
        clip = (0, p.pad + round((_CARD_PAD_Y - 3) * s), image.width, p.pad + height - round((_CARD_PAD_Y - 5) * s))
        for i, line in enumerate(self.lines):
            row = i - scroll
            if not -1 < row < MAX_LINES:
                continue
            y = p.pad + (_CARD_PAD_Y + row * _LINE_H) * s
            # The top line is dimmed when there is more text above it.
            colour = mix(TEXT, MUTED, min(1.0, scroll) * min(1.0, max(0.0, 1 - row)))
            text = " ".join(word.text for word in line)
            if self.rtl or _RTL.search(text):  # display order mixes the words, so draw the line as one
                mask = p.line(text, self.rtl)
                stamp(image, mask, right - mask.width if self.rtl else left, y, colour, clip=clip)
                continue
            x = left
            for word in line:
                alpha = min(1.0, max(0.15, (now - word.born) / _WORD_FADE)) if fading else 1.0
                stamp(image, p.word(word.text), x, y, colour, alpha, clip)
                x += p.word_width(word.text) + self._space
        self._cache = None if fading else (height, at, image)
        return image
