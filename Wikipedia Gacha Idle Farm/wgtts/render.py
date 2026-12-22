"""Card face / back / logo rendering and sprite-sheet assembly for WikiGacha -> TTS.

Original layout (not a copy of wikigacha.com's artwork); only the data (rarity
tier colours, category colours, card text and stats) comes from WikiGacha.

Everything is drawn at 2x (SS) and downscaled with LANCZOS for crisp text.
Per-rarity static parts (frame, panels, badge, stars, flair) are cached, so a
face costs roughly: art crop + a handful of text draws + one downscale.
"""
from __future__ import annotations

import colorsys
import functools
import glob
import math
import os
import random
import re
import subprocess
import unicodedata
from pathlib import Path
from typing import TYPE_CHECKING, Iterable

from PIL import Image, ImageDraw, ImageFilter, ImageFont, features

from wgtts import platform_paths

if TYPE_CHECKING:  # render.py only needs attribute access on CardView
    from wgtts.cards import CardView

CELL_W, CELL_H = 409, 585
SHEET_COLS, SHEET_ROWS = 10, 7
SHEET_W, SHEET_H = CELL_W * SHEET_COLS, CELL_H * SHEET_ROWS
RENDER_VERSION = "wgface-1.1"

SS = 2                         # supersampling factor
W, H = CELL_W * SS, CELL_H * SS


def s(v: float) -> int:
    """1x layout units -> internal (supersampled) pixels."""
    return int(round(v * SS))


# --------------------------------------------------------------------------- data
RARITIES = ["C", "UC", "R", "SR", "SSR", "UR", "LR"]
RARITY_NAME = {"C": "Common", "UC": "Uncommon", "R": "Rare", "SR": "Super Rare",
               "SSR": "Super Special Rare", "UR": "Ultra Rare", "LR": "Legend Rare"}
RARITY_COL = {  # main, light, accent
    "C": ("#c8bda8", "#f5ead5", "#9aa4b8"),
    "UC": ("#b8cce8", "#e5efff", "#7d9bc1"),
    "R": ("#67f7ad", "#b6ffe4", "#2dd4bf"),
    "SR": ("#6dbbff", "#bef2ff", "#8b8dff"),
    "SSR": ("#ff696e", "#ffd6ac", "#ff3987"),
    "UR": ("#ffd45e", "#fff4c1", "#ff8b35"),
    "LR": ("#dc9cff", "#ffe9a3", "#8ca7ff"),
}
MAJOR_COL = {"person": "#f8d27a", "place": "#7bd7f0", "organization": "#b6c4ff",
             "work": "#ff9a9a", "fiction": "#d1a6ff", "biology": "#89e58f",
             "event": "#ffb56b", "thing": "#92d0ff", "concept": "#8fe0d2",
             "time": "#d3d7e8", "meta": "#f5c5ff", "other": "#d0d5dd"}

INK = (14, 18, 28)             # near-black text on light fills
PAPER = (226, 231, 240)        # body text on dark panels
CREDIT_COL = (172, 180, 198)
STAT_COL = {"ATK": (255, 128, 110), "DEF": (110, 182, 255), "QUAL": (255, 212, 94)}


def _rgb(h: str) -> tuple[int, int, int]:
    h = h.lstrip("#")
    return (int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16))


def _mix(a, b, t: float):
    return tuple(int(round(a[i] + (b[i] - a[i]) * t)) for i in range(3))


def _darken(c, t):
    return _mix(c, (0, 0, 0), t)


def _lighten(c, t):
    return _mix(c, (255, 255, 255), t)


def _tier(r: str) -> int:
    return RARITIES.index(r) + 1 if r in RARITIES else 1


def _rar(card) -> str:
    r = str(getattr(card, "rarity", "C") or "C").upper()
    return r if r in RARITY_COL else "C"


# --------------------------------------------------------------------------- fonts
# DejaVu is bundled (wgtts/fonts/); the system paths below are fallbacks. CJK and script
# fallback fonts come from platform_paths (Noto on Linux, Yu Gothic/YaHei/Malgun... on Windows).
_DJ = "/usr/share/fonts/truetype/dejavu/"
_CJK_REG = "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc"
_CJK_BOLD = "/usr/share/fonts/opentype/noto/NotoSansCJK-Bold.ttc"
_CJK_INDEX = {"jp": 0, "ja": 0, "ko": 1, "kr": 1, "zh": 2}   # JP, KR, SC in the .ttc
_LAYOUT = ImageFont.Layout.RAQM if features.check("raqm") else ImageFont.Layout.BASIC

ROLES = {  # role -> (primary DejaVu file, bold CJK?)
    "title": ("DejaVuSansCondensed-Bold.ttf", True),
    "bold": ("DejaVuSans-Bold.ttf", True),
    "cbold": ("DejaVuSansCondensed-Bold.ttf", True),
    "body": ("DejaVuSans.ttf", False),
    "flavor": ("DejaVuSerif-Italic.ttf", False),
    "serifb": ("DejaVuSerif-Bold.ttf", True),
}


@functools.lru_cache(maxsize=None)
def _extra_fonts(bold: bool) -> tuple[tuple[str, int], ...]:
    """Optional last-resort fallbacks: installed Noto Sans script fonts on Linux, the system
    UI fonts (Segoe UI, Nirmala, Leelawadee, Ebrima, ...) on Windows."""
    return tuple(platform_paths.script_fallback_fonts(bold))


_FONT_DIRS = tuple(platform_paths.system_font_dirs())


@functools.lru_cache(maxsize=None)
def _find_font(fname: str) -> str:
    """Path of a font file: the DejaVu fonts bundled in wgtts/fonts/ first (identical renders
    on every OS), then the Debian/Ubuntu DejaVu folder, then any system font folder, then
    fontconfig's best match for the same family/style (Linux)."""
    p = os.path.join(str(platform_paths.bundled_font_dir()), fname)
    if os.path.exists(p):
        return p
    p = _DJ + fname
    if not platform_paths.is_windows() and os.path.exists(p):
        return p
    for d in _FONT_DIRS:
        hits = sorted(glob.glob(os.path.join(d, "**", fname), recursive=True))
        if hits:
            return hits[0]
    stem = fname.rsplit(".", 1)[0]
    fam, _, style = stem.partition("-")
    fam = re.sub(r"(?<=[a-z])(?=[A-Z])", " ", fam)          # DejaVuSansCondensed -> DejaVu Sans Condensed
    fam = fam.replace("Deja Vu", "DejaVu")
    if not platform_paths.is_windows():
        try:
            out = subprocess.run(["fc-match", "-f", "%{file}", f"{fam}:style={style or 'Book'}"],
                                 capture_output=True, text=True, timeout=10).stdout.strip()
            if out and os.path.exists(out):
                return out
        except (OSError, subprocess.SubprocessError):
            pass
    raise OSError(f"Font {fname} not found. It should be bundled in {platform_paths.bundled_font_dir()} "
                  "(restore that folder from the project), or install the DejaVu fonts: on Linux e.g. "
                  "'sudo apt install fonts-dejavu', on Windows download them from "
                  "https://dejavu-fonts.github.io/ and install them for your user.")


def _chain(role: str, lang: str) -> tuple[tuple[str, int], ...]:
    prim, bold = ROLES[role]
    chain = [(_find_font(prim), 0)]
    chain += platform_paths.cjk_fonts(lang, bold)
    return tuple(chain)


@functools.lru_cache(maxsize=512)
def _font(path: str, idx: int, size: int) -> ImageFont.FreeTypeFont:
    return ImageFont.truetype(path, max(4, int(size)), index=idx, layout_engine=_LAYOUT)


@functools.lru_cache(maxsize=None)
def _probe(path: str, idx: int):
    f = ImageFont.truetype(path, 24, index=idx, layout_engine=ImageFont.Layout.BASIC)
    return f, _glyph_img(f, "\uffff")


def _glyph_img(f, ch) -> bytes:
    im = Image.new("L", (64, 48))
    ImageDraw.Draw(im).text((6, 4), ch, font=f, fill=255)
    return im.tobytes()


@functools.lru_cache(maxsize=65536)
def _covers(path: str, idx: int, ch: str) -> bool:
    try:
        f, notdef = _probe(path, idx)
    except OSError:
        return False
    return _glyph_img(f, ch) != notdef


_ATTACH = {"Mn", "Me", "Cf", "Zs", "Cc"}


@functools.lru_cache(maxsize=8192)
def _runs(text: str, chain: tuple, bold: bool) -> tuple[tuple[str, tuple[str, int]], ...]:
    """Split text into (substring, font key) runs by glyph coverage."""
    runs: list[list] = []
    cur = None
    for ch in text:
        cat = unicodedata.category(ch)
        if cur is not None and (cat in _ATTACH or ch.isspace()):
            runs[-1][0] += ch
            continue
        key = None
        if cat in _ATTACH or ch.isspace():
            key = chain[0]
        else:
            for k in chain:
                if _covers(k[0], k[1], ch):
                    key = k
                    break
            if key is None:
                for k in _extra_fonts(bold):
                    if _covers(k[0], k[1], ch):
                        key = k
                        break
            if key is None:  # no installed font has it (e.g. emoji): drop rather than tofu
                continue
        if key == cur:
            runs[-1][0] += ch
        else:
            runs.append([ch, key])
            cur = key
    return tuple((t, k) for t, k in runs)


def _has_rtl(text: str) -> bool:
    return any(unicodedata.bidirectional(ch) in ("R", "AL") for ch in text)


# Fonts that can draw a whole RTL line that also holds Latin text (raqm then does bidi).
_RTL_WHOLE = {False: ("DejaVuSans.ttf",), True: ("DejaVuSans-Bold.ttf",)}


def _run_dir(t: str):
    for ch in t:
        b = unicodedata.bidirectional(ch)
        if b in ("R", "AL"):
            return "R"
        if b == "L":
            return "L"
    return None


def _visual_runs(runs, base_rtl: bool):
    """Reorder font runs left-to-right for drawing (run-level bidi: neutral runs take
    their neighbours' direction, else the base; RTL segments are reversed)."""
    dirs = [_run_dir(t) for t, _ in runs]
    base = "R" if base_rtl else "L"
    res = []
    for i, dr in enumerate(dirs):
        if dr is None:
            prev = next((dirs[j] for j in range(i - 1, -1, -1) if dirs[j]), base)
            nxt = next((dirs[j] for j in range(i + 1, len(dirs)) if dirs[j]), base)
            dr = prev if prev == nxt else base
        res.append(dr)
    segs: list[list] = []
    for run, dr in zip(runs, res):
        if segs and segs[-1][0] == dr:
            segs[-1][1].append(run)
        else:
            segs.append([dr, [run]])
    out = []
    for dr, rs in (reversed(segs) if base_rtl else segs):
        out.extend(reversed(rs) if dr == "R" else rs)
    return out


def _is_rtl(text: str) -> bool:
    for ch in text:
        b = unicodedata.bidirectional(ch)
        if b in ("R", "AL"):
            return True
        if b == "L":
            return False
    return False


_NO_START = set("、。，．・：；！？）」』】〕〉》｝〟ゝゞーァィゥェォッャュョヮヵヶぁぃぅぇぉっゃゅょゎ々…‥")


def _wide(ch: str) -> bool:
    return unicodedata.east_asian_width(ch) in ("W", "F")


class Text:
    """Tiny multi-font text engine: fallback runs, wrapping, fitting, ellipsis."""

    def __init__(self, role: str, lang: str = "en"):
        self.role = role
        self.bold = ROLES[role][1]
        self.chain = _chain(role, lang)

    def runs(self, text):
        return _runs(text, self.chain, self.bold)

    def whole_font(self, text: str):
        """For a line mixing fonts and holding RTL text: one font that covers all of it
        (so raqm can lay out the bidi line correctly), or None."""
        runs = self.runs(text)
        if len(runs) < 2 or not _has_rtl(text):
            return None
        cands = list(self.chain)
        for f in _RTL_WHOLE[self.bold]:
            try:
                cands.append((_find_font(f), 0))
            except OSError:
                pass
        cands += list(_extra_fonts(self.bold))
        need = [ch for ch in text if not (unicodedata.category(ch) in _ATTACH or ch.isspace())]
        for k in cands:
            if all(_covers(k[0], k[1], ch) for ch in need):
                return k
        return None

    def width(self, text: str, size: int) -> float:
        k = self.whole_font(text)
        if k is not None:
            return _font(k[0], k[1], size).getlength(text)
        return sum(_font(k[0], k[1], size).getlength(t) for t, k in self.runs(text))

    @staticmethod
    def tokens(text: str) -> list[str]:
        toks: list[str] = []
        buf = ""
        for ch in text:
            if ch in _NO_START and not buf and toks:
                toks[-1] += ch  # kinsoku: never start a line with closing punctuation
                continue
            if _wide(ch):
                if buf:
                    toks.append(buf)
                    buf = ""
                toks.append(ch)
            elif ch == " ":
                buf += ch
                toks.append(buf)
                buf = ""
            else:
                # punctuation right after a wide char attaches to it (no line-start comma)
                if not buf and toks and _wide(toks[-1][-1]) and unicodedata.category(ch).startswith("P"):
                    toks[-1] += ch
                else:
                    buf += ch
        if buf:
            toks.append(buf)
        return toks

    def wrap(self, text: str, size: int, maxw: float) -> list[str]:
        lines: list[str] = []
        cur = ""
        for tok in self.tokens(text):
            cand = cur + tok
            if self.width(cand.rstrip(), size) <= maxw:
                cur = cand
                continue
            if cur.strip():
                lines.append(cur.rstrip())
                cur = ""
            if self.width(tok.rstrip(), size) <= maxw:
                cur = tok
                continue
            for ch in tok:  # overlong token: hard-break by character
                if self.width((cur + ch).rstrip(), size) <= maxw or not cur:
                    cur += ch
                else:
                    lines.append(cur.rstrip())
                    cur = ch
        if cur.strip():
            lines.append(cur.rstrip())
        return lines

    def ellipsize(self, line: str, size: int, maxw: float, force: bool = False) -> str:
        if not force and self.width(line, size) <= maxw:
            return line
        ell = "..."
        t = line.rstrip()
        while t and self.width(t + ell, size) > maxw:
            # drop one whole character with its combining marks (never leave a bare base letter)
            while t and unicodedata.category(t[-1]) in ("Mn", "Me"):
                t = t[:-1]
            t = t[:-1]
        t = t.rstrip(" ,;:-–—(")
        while t.endswith("."):
            t = t[:-1]
        return (t + ell) if t else ell

    def fit(self, text: str, maxw: float, maxh: float, max_size: int, min_size: int,
            max_lines: int = 99, lead: float = 1.24, step: int = 1):
        """Largest size in [min,max] whose wrap fits; else min size truncated with '...'."""
        size = max_size
        while True:
            lines = self.wrap(text, size, maxw)
            allowed = max(1, min(max_lines, int((maxh - size) // (size * lead)) + 1))
            if len(lines) <= allowed:
                return size, lines
            if size - step < min_size:
                break
            size -= step
        size = min_size
        lines = self.wrap(text, size, maxw)
        allowed = max(1, min(max_lines, int((maxh - size) // (size * lead)) + 1))
        if len(lines) > allowed:
            keep = lines[:allowed]
            keep[-1] = self.ellipsize(keep[-1], size, maxw, force=True)
            lines = keep
        return size, lines

    def draw_line(self, d: ImageDraw.ImageDraw, x: float, baseline: float, line: str,
                  size: int, fill, align: str = "left", maxw: float = 0,
                  stroke: int = 0, stroke_fill=None, base_rtl: bool | None = None):
        runs = self.runs(line)
        w = self.width(line, size)
        if base_rtl is None:
            base_rtl = _is_rtl(line)
        if align == "auto":
            align = "right" if base_rtl else "left"
        if align == "center":
            x += (maxw - w) / 2
        elif align == "right":
            x += maxw - w
        whole = self.whole_font(line)
        if whole is not None:
            runs = ((line, whole),)
        if len(runs) == 1:  # one font: let raqm handle bidi/shaping of the whole line
            t, k = runs[0]
            d.text((x, baseline), t, font=_font(k[0], k[1], size), fill=fill, anchor="ls",
                   stroke_width=stroke, stroke_fill=stroke_fill)
            return w
        if _has_rtl(line):
            runs = _visual_runs(runs, base_rtl)
        for t, k in runs:
            f = _font(k[0], k[1], size)
            d.text((x, baseline), t, font=f, fill=fill, anchor="ls",
                   stroke_width=stroke, stroke_fill=stroke_fill)
            x += f.getlength(t)
        return w

    def draw_block(self, d, x, top, lines, size, fill, maxw, lead=1.24, align="left",
                   asc=0.93, **kw):
        y = top + size * asc
        base_rtl = _is_rtl(" ".join(lines))          # one direction for the whole block
        if align == "auto":
            align = "right" if base_rtl else "left"
        for ln in lines:
            self.draw_line(d, x, y, ln, size, fill, align=align, maxw=maxw, base_rtl=base_rtl, **kw)
            y += size * lead
        return top + size * asc + (len(lines) - 1) * size * lead + size * 0.27


def _block_h(n: int, size: int, lead: float = 1.24) -> float:
    return 0 if n == 0 else size * 1.2 + (n - 1) * size * lead


# --------------------------------------------------------------------------- primitives
@functools.lru_cache(maxsize=64)
def _rmask(w: int, h: int, r: int) -> Image.Image:
    m = Image.new("L", (w, h), 0)
    ImageDraw.Draw(m).rounded_rectangle((0, 0, w - 1, h - 1), r, fill=255)
    return m


def _gradient(w: int, h: int, stops: list, angle_deg: float = 90, res: int = 48) -> Image.Image:
    """Multi-stop linear gradient (RGB). angle 90 = top->bottom, 0 = left->right."""
    gw, gh = max(2, res), max(2, int(res * h / max(1, w)))
    small = Image.new("RGB", (gw, gh))
    a = math.radians(angle_deg)
    dx, dy = math.cos(a), math.sin(a)
    proj = [(x / (gw - 1)) * dx * w + (y / (gh - 1)) * dy * h
            for y in (0, gh - 1) for x in (0, gw - 1)]
    lo, hi = min(proj), max(proj)
    px = small.load()
    for y in range(gh):
        for x in range(gw):
            t = ((x / (gw - 1)) * dx * w + (y / (gh - 1)) * dy * h - lo) / ((hi - lo) or 1)
            px[x, y] = _stop(stops, t)
    return small.resize((w, h), Image.BILINEAR)


def _stop(stops, t):
    t = min(1.0, max(0.0, t))
    n = len(stops) - 1
    i = min(n - 1, int(t * n))
    return _mix(stops[i], stops[i + 1], t * n - i)


def _star(cx, cy, r, points=5, inner=0.45, rot=-90):
    pts = []
    for i in range(points * 2):
        rr = r if i % 2 == 0 else r * inner
        a = math.radians(rot + i * 180 / points)
        pts.append((cx + rr * math.cos(a), cy + rr * math.sin(a)))
    return pts


def _sparkle(layer: Image.Image, cx, cy, r, col=(255, 255, 255), alpha=230):
    d = ImageDraw.Draw(layer)
    d.polygon(_star(cx, cy, r, 4, 0.22, -90), fill=col + (alpha,))
    d.ellipse((cx - r * 0.18, cy - r * 0.18, cx + r * 0.18, cy + r * 0.18), fill=(255, 255, 255, 255))


# --------------------------------------------------------------------------- layout (1x units)
FR = 11                              # frame thickness
BAN = (18, 18, 391, 72)             # banner box
GEM = (18, 14, 92, 76)              # rarity badge (slightly taller than banner)
ART = (18, 80, 391, 318)            # art box
TXT = (18, 330, 391, 514)           # text panel
STAT = (18, 520, 391, 558)          # stat bar
CREDIT_Y = 567                      # credit baseline-ish centre


def _box(b):
    return tuple(s(v) for v in b)


def _frame_stops(r: str):
    main, light, acc = (_rgb(c) for c in RARITY_COL[r])
    t = _tier(r)
    if t <= 2:
        return [_lighten(main, 0.15), main, _darken(main, 0.18)]
    if t == 3:
        return [light, main, acc, _darken(acc, 0.2)]
    if t <= 5:
        return [light, main, acc, main, light, main, acc]
    if t == 6:  # gold foil
        return [light, main, acc, main, light, main, acc, main, light]
    # LR: holographic rainbow pulled toward the tier colours
    out = []
    for i in range(10):
        hr, hg, hb = colorsys.hsv_to_rgb((i / 9.0 * 0.85 + 0.72) % 1.0, 0.42, 1.0)
        out.append(_mix((int(hr * 255), int(hg * 255), int(hb * 255)), main if i % 2 else light, 0.35))
    return out


@functools.lru_cache(maxsize=16)
def _template(r: str) -> Image.Image:
    main, light, acc = (_rgb(c) for c in RARITY_COL[r])
    t = _tier(r)
    img = _gradient(W, H, _frame_stops(r), angle_deg=58 if t >= 4 else 90).convert("RGBA")
    d = ImageDraw.Draw(img)
    # thin dark outer keyline + inner bevel line
    d.rounded_rectangle((s(1), s(1), W - s(1), H - s(1)), s(17), outline=_darken(main, 0.55) + (255,), width=s(1.5))
    # inner dark panel
    ip = (s(FR), s(FR), W - s(FR), H - s(FR))
    pw, ph = ip[2] - ip[0], ip[3] - ip[1]
    panel = _gradient(pw, ph, [_mix((30, 38, 56), main, 0.10), (17, 21, 32), (11, 14, 22)], 90)
    img.paste(panel, ip[:2], _rmask(pw, ph, s(10)))
    d.rounded_rectangle(ip, s(10), outline=_darken(main, 0.45) + (255,), width=s(1.5))
    d.rounded_rectangle((ip[0] + s(2), ip[1] + s(2), ip[2] - s(2), ip[3] - s(2)), s(9),
                        outline=_mix(main, (20, 25, 36), 0.55) + (255,), width=s(1))

    # glow behind art for SSR+
    if t >= 5:
        glow = Image.new("RGBA", (W, H), (0, 0, 0, 0))
        gd = ImageDraw.Draw(glow)
        a = _box(ART)
        gd.rounded_rectangle((a[0] - s(4), a[1] - s(2), a[2] + s(4), a[3] + s(4)), s(12),
                             fill=(acc if t != 6 else main) + (200,))
        glow = glow.filter(ImageFilter.GaussianBlur(s(6)))
        img.alpha_composite(glow)

    # banner (title plate)
    b = _box(BAN)
    bw, bh = b[2] - b[0], b[3] - b[1]
    plate = _gradient(bw, bh, [_lighten(light, 0.35), light, _mix(light, main, 0.55)], 90)
    img.paste(plate, b[:2], _rmask(bw, bh, s(9)))
    d.rounded_rectangle(b, s(9), outline=_darken(main, 0.5) + (255,), width=s(1.5))
    if t >= 4:  # foil streaks on the plate
        streak = Image.new("RGBA", (bw, bh), (0, 0, 0, 0))
        sd = ImageDraw.Draw(streak)
        for x0, wdt in ((0.52, 0.07), (0.63, 0.025), (0.86, 0.05)):
            x = x0 * bw
            sd.polygon([(x, 0), (x + wdt * bw, 0), (x + wdt * bw - bh * 0.6, bh), (x - bh * 0.6, bh)],
                       fill=(255, 255, 255, 70))
        m = Image.new("L", (bw, bh), 0)
        m.paste(streak.getchannel("A"), (0, 0), _rmask(bw, bh, s(9)))
        streak.putalpha(m)
        img.alpha_composite(streak, b[:2])

    # rarity gem / badge
    g = _box(GEM)
    gw, gh = g[2] - g[0], g[3] - g[1]
    sh = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    ImageDraw.Draw(sh).rounded_rectangle((g[0] + s(1), g[1] + s(3), g[2] + s(2), g[3] + s(3)), s(12),
                                         fill=(0, 0, 0, 150))
    img.alpha_composite(sh.filter(ImageFilter.GaussianBlur(s(3))))
    gem_stops = [_darken(acc, 0.05), _darken(main, 0.15), _darken(main, 0.45)] if t <= 2 else \
        [acc, _darken(main, 0.25), _darken(acc, 0.5)]
    gem = _gradient(gw, gh, gem_stops, 75)
    img.paste(gem, g[:2], _rmask(gw, gh, s(12)))
    d.rounded_rectangle(g, s(12), outline=_lighten(light, 0.3) + (255,), width=s(2.5))
    d.rounded_rectangle((g[0] + s(4), g[1] + s(4), g[2] - s(4), g[3] - s(4)), s(9),
                        outline=_lighten(main, 0.25) + (150,), width=s(1))
    code = r
    tx = Text("bold")
    size = s(34)
    while tx.width(code, size) > gw - s(14) and size > s(14):
        size -= 1
    tx.draw_line(d, g[0], g[1] + gh / 2 + size * 0.36, code, size, (255, 255, 255), align="center",
                 maxw=gw, stroke=s(2), stroke_fill=_darken(main, 0.7))

    # text panel
    tp = _box(TXT)
    d.rounded_rectangle(tp, s(8), fill=(24, 30, 44, 255), outline=_mix(main, (24, 30, 44), 0.6) + (255,),
                        width=s(1))
    # stat bar
    sb = _box(STAT)
    d.rounded_rectangle(sb, s(8), fill=(9, 12, 19, 255), outline=_mix(main, (9, 12, 19), 0.35) + (255,),
                        width=s(1.5))
    cw = (sb[2] - sb[0]) / 3
    lab = Text("cbold")
    for i, k in enumerate(("ATK", "DEF", "QUAL")):
        x0 = sb[0] + cw * i
        if i:
            d.line((x0, sb[1] + s(7), x0, sb[3] - s(7)), fill=(60, 68, 86, 255), width=s(1))
        _stat_icon(d, k, x0 + s(16), (sb[1] + sb[3]) / 2, s(8.5))
        lab.draw_line(d, x0 + s(29), sb[1] + s(14), k, s(9.5), STAT_COL[k])

    # flair: sparkles on the frame/banner for SR+
    if t >= 4:
        fl = Image.new("RGBA", (W, H), (0, 0, 0, 0))
        rnd = random.Random(1000 + t)
        n = {4: 6, 5: 9, 6: 12, 7: 16}[t]
        spots = [(rnd.uniform(0.03, 0.97) * W, rnd.choice([s(5.5), H - s(5.5)])) for _ in range(n // 2)] + \
                [(rnd.choice([s(5.5), W - s(5.5)]), rnd.uniform(0.04, 0.96) * H) for _ in range(n - n // 2)]
        for cx, cy in spots:
            _sparkle(fl, cx, cy, s(rnd.uniform(3.5, 6.5)), _lighten(light, 0.5), 235)
        for cx in (0.70, 0.93):
            _sparkle(fl, b[0] + cx * bw, b[1] + s(8), s(4.5 if t < 6 else 5.5), (255, 255, 255), 210)
        img.alpha_composite(fl)
    return img


def _stat_icon(d, kind, cx, cy, r):
    col = STAT_COL[kind]
    if kind == "ATK":  # sword-ish: diagonal blade + guard
        d.line((cx - r * 0.8, cy + r * 0.8, cx + r * 0.85, cy - r * 0.85), fill=col, width=max(2, int(r * 0.38)))
        d.line((cx - r * 0.75, cy - r * 0.05, cx - r * 0.05, cy + r * 0.75), fill=col, width=max(2, int(r * 0.3)))
    elif kind == "DEF":  # shield
        d.polygon([(cx - r * 0.85, cy - r * 0.8), (cx + r * 0.85, cy - r * 0.8), (cx + r * 0.8, cy + r * 0.1),
                   (cx, cy + r), (cx - r * 0.8, cy + r * 0.1)], fill=col)
    else:  # star
        d.polygon(_star(cx, cy, r * 1.05), fill=col)


@functools.lru_cache(maxsize=16)
def _stars_layer(r: str) -> Image.Image:
    """Tier pips (1..7 stars) for the bottom-right of the art box."""
    t = _tier(r)
    main, light, acc = (_rgb(c) for c in RARITY_COL[r])
    rad, gap = s(7.2), s(15)
    w = int(gap * t + s(14))
    h = s(24)
    lay = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    d = ImageDraw.Draw(lay)
    d.rounded_rectangle((0, 0, w - 1, h - 1), h // 2, fill=(10, 13, 20, 200))
    for i in range(t):
        cx = s(7) + gap * i + gap / 2
        d.polygon(_star(cx, h / 2 + s(0.5), rad), fill=_lighten(light, 0.15), outline=_darken(main, 0.4))
    return lay


@functools.lru_cache(maxsize=8)
def _art_sheen(t: int) -> Image.Image | None:
    if t < 5:
        return None
    a = _box(ART)
    aw, ah = a[2] - a[0], a[3] - a[1]
    lay = Image.new("RGBA", (aw, ah), (0, 0, 0, 0))
    d = ImageDraw.Draw(lay)
    for x0, wd, al in ((-0.05, 0.16, 38), (0.18, 0.05, 30), (0.62, 0.10, 26)):
        x = x0 * aw
        d.polygon([(x + ah * 0.55, 0), (x + ah * 0.55 + wd * aw, 0), (x + wd * aw, ah), (x, ah)],
                  fill=(255, 255, 255, al))
    return lay


# --------------------------------------------------------------------------- art
def _prepare_art(art: Image.Image, w: int, h: int) -> Image.Image:
    im = art
    if im.mode in ("I", "I;16", "I;16B", "I;16L", "F"):
        im = im.convert("F").point(lambda v: v / 256.0 if v > 255 else v).convert("L")
    if im.mode == "P":
        im = im.convert("RGBA" if "transparency" in im.info else "RGB")
    if im.mode in ("RGBA", "LA", "PA", "La", "RGBa"):
        im = im.convert("RGBA")
        bg = Image.new("RGBA", im.size, (236, 239, 244, 255))
        bg.alpha_composite(im)
        im = bg.convert("RGB")
    elif im.mode != "RGB":
        im = im.convert("RGB")
    iw, ih = im.size
    if iw < 1 or ih < 1:
        raise ValueError("empty image")
    flat = _flat_border(im)
    if flat is not None and abs(math.log((iw / ih) / (w / h))) > 0.12:
        # logo / diagram / map on a plain background: show all of it (contain-fit)
        scale = min(w / iw, h / ih) * 0.94
        nw, nh = max(1, round(iw * scale)), max(1, round(ih * scale))
        out = Image.new("RGB", (w, h), flat)
        out.paste(im.resize((nw, nh), Image.LANCZOS, reducing_gap=3.0), ((w - nw) // 2, (h - nh) // 2))
        return out
    scale = max(w / iw, h / ih)
    cw, ch = w / scale, h / scale
    cx = (iw - cw) / 2
    # portraits: bias crop upward (faces tend to be in the top third)
    cy = (ih - ch) * (0.28 if ih > iw * 1.05 else 0.5)
    box = (cx, cy, cx + cw, cy + ch)
    return im.resize((w, h), Image.LANCZOS, box=box, reducing_gap=3.0)


def _flat_border(im: Image.Image):
    """The background colour if the image's border is (almost) one flat colour, else None."""
    sm = im.resize((64, 64), Image.BILINEAR) if max(im.size) > 64 else im.copy()
    px = sm.load()
    sw, sh = sm.size
    if sw < 4 or sh < 4:
        return None
    border = [px[x, y] for x in range(sw) for y in (0, 1, sh - 2, sh - 1)]
    border += [px[x, y] for y in range(2, sh - 2) for x in (0, 1, sw - 2, sw - 1)]
    med = tuple(sorted(c[i] for c in border)[len(border) // 2] for i in range(3))
    near = sum(1 for c in border if max(abs(c[i] - med[i]) for i in range(3)) <= 14)
    return med if near >= 0.9 * len(border) else None


@functools.lru_cache(maxsize=32)
def _placeholder_bg(major: str, w: int, h: int) -> Image.Image:
    base = _rgb(MAJOR_COL.get(major, MAJOR_COL["other"]))
    img = _gradient(w, h, [_darken(base, 0.35), _darken(base, 0.62)], 60)
    lay = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    d = ImageDraw.Draw(lay)
    step = s(22)
    for i in range(-h, w + h, step):  # diagonal hatch
        d.line((i, 0, i - h, h), fill=_lighten(base, 0.2) + (34,), width=s(5))
    for y in range(s(14), h, s(28)):  # dotted grid
        for x in range(s(14) + (y // s(28)) % 2 * s(14), w, s(28)):
            d.ellipse((x - s(1.6), y - s(1.6), x + s(1.6), y + s(1.6)), fill=(255, 255, 255, 40))
    out = img.convert("RGBA")
    out.alpha_composite(lay)
    return out


def _placeholder(card, w: int, h: int, masked: bool) -> Image.Image:
    major = str(getattr(card, "major", "") or "other")
    out = _placeholder_bg(major if major in MAJOR_COL else "other", w, h).copy()
    d = ImageDraw.Draw(out)
    title = (getattr(card, "title", "") or "").strip()
    initial = next((c for c in title if c.isalnum()), "?")
    if len(initial.upper()) == 1:          # "ß".upper() is "SS": keep one letter
        initial = initial.upper()
    lang = getattr(card, "lang", "en")
    tx = Text("serifb", lang)
    size = s(120)
    base = _rgb(MAJOR_COL.get(major, MAJOR_COL["other"]))
    tx.draw_line(d, 0, h / 2 + size * 0.36, initial, size, _lighten(base, 0.55) + (235,), align="center",
                 maxw=w, stroke=s(3), stroke_fill=_darken(base, 0.7) + (255,))
    label = "IMAGE HIDDEN" if masked else "NO IMAGE"
    lt = Text("cbold")
    lw = lt.width(label, s(11))
    d.rounded_rectangle((s(8), s(8), s(8) + lw + s(16), s(28)), s(10), fill=(0, 0, 0, 120))
    lt.draw_line(d, s(16), s(22.5), label, s(11), (235, 238, 245))
    return out.convert("RGB")


# --------------------------------------------------------------------------- face
def _fmt_int(v) -> str:
    try:
        return f"{int(v):,}"
    except (TypeError, ValueError):
        return "?"


def _fmt_q(v) -> str:
    try:
        return f"{float(v):.1f}"
    except (TypeError, ValueError):
        return "?"


def _clean(t) -> str:
    t = "" if t is None else str(t)
    return " ".join(t.replace("\u200b", "").split())


def render_face(card: "CardView", art: Image.Image | None) -> Image.Image:
    r = _rar(card)
    main, light, acc = (_rgb(c) for c in RARITY_COL[r])
    t = _tier(r)
    lang = getattr(card, "lang", "en") or "en"
    img = _template(r).copy()
    d = ImageDraw.Draw(img)

    # ---- art
    a = _box(ART)
    aw, ah = a[2] - a[0], a[3] - a[1]
    masked = bool(getattr(card, "image_masked", False))
    pic = None
    if art is not None and not masked:
        try:
            pic = _prepare_art(art, aw, ah)
        except Exception:
            pic = None
    if pic is None:
        pic = _placeholder(card, aw, ah, masked)
    pic = pic.convert("RGBA")
    sheen = _art_sheen(t)
    if sheen is not None:
        pic.alpha_composite(sheen)
    img.paste(pic, a[:2], _rmask(aw, ah, s(8)))
    d.rounded_rectangle((a[0] - s(1), a[1] - s(1), a[2] + s(1), a[3] + s(1)), s(9),
                        outline=_lighten(light, 0.2) + (255,), width=s(2))

    # stars (tier) bottom-right of art
    st = _stars_layer(r)
    img.alpha_composite(st, (a[2] - st.width - s(6), a[3] - st.height - s(6)))

    # category chip bottom-left of art
    cat = _clean(getattr(card, "category", ""))
    major = str(getattr(card, "major", "") or "other")
    if cat:
        ccol = _rgb(MAJOR_COL.get(major, MAJOR_COL["other"]))
        ct = Text("cbold", lang)
        csz = s(12)
        maxcw = aw - st.width - s(30) - s(26)
        label = ct.ellipsize(cat, csz, maxcw)
        cw = ct.width(label, csz)
        x0, y1 = a[0] + s(6), a[3] - s(6)
        y0 = y1 - s(24)
        d.rounded_rectangle((x0 - s(1), y0 - s(1), x0 + cw + s(27), y1 + s(1)), s(13), fill=(10, 13, 20, 220))
        d.rounded_rectangle((x0, y0, x0 + cw + s(26), y1), s(12), fill=ccol + (255,))
        d.ellipse((x0 + s(7), (y0 + y1) / 2 - s(4), x0 + s(15), (y0 + y1) / 2 + s(4)),
                  fill=_darken(ccol, 0.55) + (255,))
        ct.draw_line(d, x0 + s(19), y1 - s(7.5), label, csz, INK)

    # ---- title
    b = _box(BAN)
    g = _box(GEM)
    tx0, tx1 = g[2] + s(8), b[2] - s(10)
    tw, th = tx1 - tx0, (b[3] - b[1]) - s(8)
    title = _clean(getattr(card, "title", "")) or "Untitled"
    tt = Text("title", lang)
    size, lines = tt.fit(title, tw, th, s(23), s(17), max_lines=1)
    if len(lines) == 1 and tt.width(title, size) <= tw:
        pass
    else:
        size, lines = tt.fit(title, tw, th, s(18), s(13), max_lines=2, lead=1.08)
    lead = 1.08
    bh = _block_h(len(lines), size, lead)
    top = b[1] + ((b[3] - b[1]) - bh) / 2 + size * 0.02
    tt.draw_block(d, tx0, top, lines, size, INK, tw, lead=lead, align="auto")

    # ---- text panel: flavor quote + abstract
    tp = _box(TXT)
    pad = s(10)
    x0, x1 = tp[0] + pad, tp[2] - pad
    maxw = x1 - x0
    avail = (tp[3] - tp[1]) - 2 * pad
    flavor = _clean(getattr(card, "flavor", None))
    abstract = _clean(getattr(card, "abstract", "")) or "No description available."
    blocks = []
    used = 0.0
    gap = s(9)
    ftx = Text("flavor", lang)
    if flavor:
        q = "\u201c" + flavor.strip('"\u201c\u201d') + "\u201d"
        fsize, flines = ftx.fit(q, maxw - s(10), avail * 0.48, s(15), s(11), max_lines=3, lead=1.2)
        fh = _block_h(len(flines), fsize, 1.2)
        blocks.append(("flavor", fsize, flines, fh))
        used += fh + gap
    atx = Text("body", lang)
    asize, alines = atx.fit(abstract, maxw, avail - used, s(15), s(10), lead=1.25)
    ah2 = _block_h(len(alines), asize, 1.25)
    blocks.append(("abs", asize, alines, ah2))
    used += ah2
    y = tp[1] + pad + max(0.0, (avail - used) * 0.4)
    for kind, sz, lns, bh_ in blocks:
        if kind == "flavor":
            d.rounded_rectangle((x0, y + s(1), x0 + s(3), y + bh_ - s(1)), s(1.5), fill=main + (255,))
            ftx.draw_block(d, x0 + s(10), y, lns, sz, _lighten(light, 0.25), maxw - s(10), lead=1.2,
                           align="auto")
            y += bh_ + gap / 2
            d.line((x0 + s(10), y - s(0.5), x1, y - s(0.5)), fill=_mix(main, (24, 30, 44), 0.7) + (255,),
                   width=s(1))
            y += gap / 2
        else:
            atx.draw_block(d, x0, y, lns, sz, PAPER, maxw, lead=1.25, align="auto")

    # ---- stats
    sb = _box(STAT)
    cw = (sb[2] - sb[0]) / 3
    nt = Text("bold")
    vals = (_fmt_int(getattr(card, "atk", 0)), _fmt_int(getattr(card, "def_", 0)),
            _fmt_q(getattr(card, "quality", 0)))
    for i, v in enumerate(vals):
        cx0 = sb[0] + cw * i + s(29)
        room = cw - s(33)
        vs = s(17)
        while nt.width(v, vs) > room and vs > s(10):
            vs -= 1
        nt.draw_line(d, cx0, sb[3] - s(6.5), v, vs, (255, 255, 255))

    # ---- credit line
    cid = getattr(card, "id", "")
    credit = f"Text: Wikipedia, CC BY-SA 4.0 \u00b7 Image: own licence \u00b7 curid {cid}"
    ct = Text("body")
    csz = s(9)
    while ct.width(credit, csz) > W - s(28) and csz > s(7):
        csz -= 1
    ct.draw_line(d, 0, s(CREDIT_Y) + s(3.5), credit, csz, CREDIT_COL, align="center", maxw=W)

    return img.convert("RGB").resize((CELL_W, CELL_H), Image.LANCZOS)


# --------------------------------------------------------------------------- emblem / back / logo
def _emblem(size: int) -> Image.Image:
    """Seven-tier ring with a serif W - shared by back and logo. RGBA square."""
    em = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    d = ImageDraw.Draw(em)
    c = size / 2
    R = size * 0.48
    # ring of 7 tier arcs
    for i, r in enumerate(RARITIES):
        start = -90 + i * (360 / 7) + 2.2
        d.pieslice((c - R, c - R, c + R, c + R), start, start + 360 / 7 - 4.4, fill=_rgb(RARITY_COL[r][0]) + (255,))
    ri = R * 0.80
    d.ellipse((c - ri, c - ri, c + ri, c + ri), fill=(10, 12, 24, 255))
    # inner disc with soft gradient
    rd = R * 0.74
    disc = _gradient(int(rd * 2), int(rd * 2), [(46, 52, 96), (24, 26, 52), (14, 15, 30)], 90)
    m = Image.new("L", disc.size, 0)
    ImageDraw.Draw(m).ellipse((0, 0, disc.width - 1, disc.height - 1), fill=255)
    em.paste(disc, (int(c - rd), int(c - rd)), m)
    d.ellipse((c - rd, c - rd, c + rd, c + rd), outline=(236, 214, 160, 255), width=max(1, int(size * 0.008)))
    # the W
    tx = Text("serifb")
    fs = int(size * 0.50)
    gold = _gradient(size, size, [(255, 244, 205), (240, 206, 128), (190, 140, 62)], 90).convert("RGBA")
    wm = Image.new("L", (size, size), 0)
    tx.draw_line(ImageDraw.Draw(wm), 0, c + fs * 0.36, "W", fs, 255, align="center", maxw=size)
    shadow = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    shadow.putalpha(wm.filter(ImageFilter.GaussianBlur(size * 0.012)).point(lambda v: v * 0.8))
    em.alpha_composite(shadow, (int(size * 0.008), int(size * 0.014)))
    em.paste(gold, (0, 0), wm)
    # small sparkles
    _sparkle(em, c + R * 0.43, c - R * 0.43, size * 0.05, (255, 250, 230), 255)
    _sparkle(em, c - R * 0.47, c + R * 0.40, size * 0.03, (255, 250, 230), 220)
    return em


def _spaced(d, tx: Text, text, cx, baseline, size, fill, spacing):
    widths = [tx.width(ch, size) for ch in text]
    total = sum(widths) + spacing * (len(text) - 1)
    x = cx - total / 2
    for ch, w in zip(text, widths):
        tx.draw_line(d, x, baseline, ch, size, fill)
        x += w + spacing


@functools.lru_cache(maxsize=1)
def _back_cached() -> Image.Image:
    navy0, navy1 = (34, 38, 82), (9, 10, 24)
    # radial background
    sm = Image.new("RGB", (41, 59))
    px = sm.load()
    for y in range(59):
        for x in range(41):
            dd = math.hypot((x - 20) / 20, (y - 29) / 29) / 1.2
            px[x, y] = _mix(navy0, navy1, min(1, dd))
    img = sm.resize((W, H), Image.BILINEAR).convert("RGBA")
    # outer gold frame
    frame = _gradient(W, H, [(250, 230, 170), (196, 150, 70), (250, 230, 170), (150, 108, 44)], 58).convert("RGBA")
    m = Image.new("L", (W, H), 255)
    ImageDraw.Draw(m).rounded_rectangle((s(FR), s(FR), W - s(FR), H - s(FR)), s(10), fill=0)
    img.paste(frame, (0, 0), m)
    d = ImageDraw.Draw(img)
    # lattice pattern
    pat = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    pd = ImageDraw.Draw(pat)
    step = s(26)
    for i in range(-H, W + H, step):
        pd.line((i, 0, i + H * 0.7, H), fill=(140, 150, 230, 26), width=s(1))
        pd.line((i, 0, i - H * 0.7, H), fill=(140, 150, 230, 26), width=s(1))
    pm = Image.new("L", (W, H), 0)
    ImageDraw.Draw(pm).rounded_rectangle((s(FR), s(FR), W - s(FR), H - s(FR)), s(10), fill=255)
    pat.putalpha(Image.composite(pat.getchannel("A"), Image.new("L", (W, H), 0), pm))
    img.alpha_composite(pat)
    # inner rules: gold, then seven tier colours
    ins = s(FR + 7)
    d.rounded_rectangle((ins, ins, W - ins, H - ins), s(8), outline=(226, 196, 120, 255), width=s(1.5))
    seg = (H - 2 * ins - s(40)) / 7
    for side in (ins + s(5), W - ins - s(5)):
        for i, r in enumerate(RARITIES):
            y0 = ins + s(20) + seg * i
            d.line((side, y0 + s(2), side, y0 + seg - s(2)), fill=_rgb(RARITY_COL[r][0]) + (255,), width=s(3))
    segw = (W - 2 * ins - s(40)) / 7
    for yy in (ins + s(5), H - ins - s(5)):
        for i, r in enumerate(RARITIES):
            x0 = ins + s(20) + segw * i
            d.line((x0 + s(2), yy, x0 + segw - s(2), yy), fill=_rgb(RARITY_COL[r][0]) + (255,), width=s(3))
    # corner diamonds
    for cx, cy in ((ins + s(5), ins + s(5)), (W - ins - s(5), ins + s(5)),
                   (ins + s(5), H - ins - s(5)), (W - ins - s(5), H - ins - s(5))):
        r_ = s(7)
        d.polygon([(cx, cy - r_), (cx + r_, cy), (cx, cy + r_), (cx - r_, cy)], fill=(240, 214, 150, 255))
    # emblem with halo
    es = s(250)
    halo = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    ImageDraw.Draw(halo).ellipse((W / 2 - es * 0.56, H / 2 - es * 0.56, W / 2 + es * 0.56, H / 2 + es * 0.56),
                                 fill=(120, 110, 255, 90))
    img.alpha_composite(halo.filter(ImageFilter.GaussianBlur(s(18))))
    em = _emblem(es)
    img.alpha_composite(em, (int(W / 2 - es / 2), int(H / 2 - es / 2)))
    # wordmark above, and the same upside down below: reads the same from either side
    tx = Text("serifb")
    wm = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    _spaced(ImageDraw.Draw(wm), tx, "WIKIGACHA", W / 2, H / 2 - es / 2 - s(24), s(27), (240, 218, 160), s(6))
    img.alpha_composite(wm)
    img.alpha_composite(wm.rotate(180))
    return img.convert("RGB").resize((CELL_W, CELL_H), Image.LANCZOS)


def render_back() -> Image.Image:
    return _back_cached().copy()


def render_logo(size: int = 512) -> Image.Image:
    S2 = size * 2
    img = _gradient(S2, S2, [(38, 42, 90), (14, 15, 34)], 90).convert("RGBA")
    d = ImageDraw.Draw(img)
    bw = max(2, S2 // 40)
    d.rectangle((bw // 2, bw // 2, S2 - bw // 2 - 1, S2 - bw // 2 - 1), outline=(226, 196, 120, 255), width=bw)
    # Layout matches the Skinner tile's buttons (skinner.lua makeUI): the info label covers
    # roughly y 0.10-0.19, the Skin/Restore buttons y 0.62-0.88, so the emblem sits between
    # them and the wordmark goes in the strip under the buttons.
    es = int(S2 * 0.42)
    cy = 0.405
    halo = Image.new("RGBA", (S2, S2), (0, 0, 0, 0))
    ImageDraw.Draw(halo).ellipse((S2 / 2 - es * 0.56, S2 * cy - es * 0.56, S2 / 2 + es * 0.56,
                                  S2 * cy + es * 0.56), fill=(120, 110, 255, 90))
    img.alpha_composite(halo.filter(ImageFilter.GaussianBlur(S2 * 0.03)))
    img.alpha_composite(_emblem(es), (int(S2 / 2 - es / 2), int(S2 * cy - es / 2)))
    _spaced(d, Text("serifb"), "WIKIGACHA", S2 / 2, S2 * 0.085, int(S2 * 0.042), (240, 218, 160), int(S2 * 0.012))
    _spaced(d, Text("cbold"), "SKINNER", S2 / 2, S2 * 0.94, int(S2 * 0.045), (170, 180, 230), int(S2 * 0.02))
    return img.convert("RGB").resize((size, size), Image.LANCZOS)


# --------------------------------------------------------------------------- sheet
def assemble_sheet(faces: Iterable[Image.Image]) -> Image.Image:
    faces = list(faces)
    if not 1 <= len(faces) <= SHEET_COLS * SHEET_ROWS:
        raise ValueError(f"assemble_sheet needs 1..{SHEET_COLS * SHEET_ROWS} faces, got {len(faces)}")
    sheet = Image.new("RGB", (SHEET_W, SHEET_H), (0, 0, 0))
    back = None
    for i in range(SHEET_COLS * SHEET_ROWS):
        if i < len(faces):
            f = faces[i]
            if f.size != (CELL_W, CELL_H):
                f = f.resize((CELL_W, CELL_H), Image.LANCZOS)
            if f.mode != "RGB":
                f = f.convert("RGB")
        else:
            back = back or _back_cached()
            f = back
        sheet.paste(f, ((i % SHEET_COLS) * CELL_W, (i // SHEET_COLS) * CELL_H))
    return sheet
