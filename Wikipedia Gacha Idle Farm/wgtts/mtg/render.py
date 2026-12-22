"""MTG-mode card face renderer ("encyclopedic" design C, production port).

    render_face(fp: FacePlan) -> PIL.Image   (RGB 409x585)
    RENDER_VERSION                           (part of every FacePlan.key / face cache key)

An ORIGINAL frame laid out like a Magic card -- name bar + cost, Oracle-name line (CR 201.6),
art, type line + rarity gem, rules box, flavor, P/T / loyalty / defense box -- themed on an
encyclopedia article (serif article title, infobox-style panels and header bands, a faint
jigsaw pattern in the frame, a wireframe-globe watermark).  No Wizards of the Coast frame art,
fonts or symbol art: every symbol is drawn here, fonts are DejaVu (+ Noto fallbacks).

Mechanics come from the FacePlan's PartPlans (Oracle data, self-references already renamed by
the planner); only the name(s), art and flavor are WikiGacha's.  Inserted names (between
NAME_OPEN / NAME_CLOSE) and flavor text are drawn LITERALLY: no {symbol} parsing, never
italicised as reminder text.

Layouts: normal / creature / vehicle / planeswalker / saga / battle / basic land / class /
leveler / station / case / prototype / mutate / meld front / transform + modal DFC faces
(front/back marker, colour indicator, back hint) / reversible / split (+ fuse bar, aftermath
tag) / rooms / adventure / prepare / flip (upside-down bottom half).

Everything is drawn at 2x (818x1170) and downscaled with LANCZOS.
"""
from __future__ import annotations

import functools
import math
import re
import unicodedata
from typing import Optional

from PIL import Image, ImageDraw, ImageFilter, ImageFont

from wgtts.mtg.model import NAME_CLOSE, NAME_OPEN, FacePlan, PartPlan
from wgtts import render as _gr     # generic renderer: font discovery + coverage/bidi helpers
from wgtts import platform_paths as _pp

RENDER_VERSION = "mtgC-1.1"

CELL_W, CELL_H = 409, 585
S = 2
W, H = CELL_W * S, CELL_H * S           # 818 x 1170 canvas

# ============================================================================ fonts / text
_ROLE_FILE = {
    "title": ("DejaVuSerif-Bold.ttf", True),
    "titlec": ("DejaVuSerifCondensed-Bold.ttf", True),
    "type": ("DejaVuSansCondensed-Bold.ttf", True),
    "r": ("DejaVuSansCondensed.ttf", False),
    "i": ("DejaVuSansCondensed-Oblique.ttf", False),
    "b": ("DejaVuSansCondensed-Bold.ttf", True),
    "flavor": ("DejaVuSerifCondensed-Italic.ttf", False),
    "num": ("DejaVuSans-Bold.ttf", True),
    "small": ("DejaVuSansCondensed.ttf", False),
}
_CJK = {False: "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",    # Linux default (kept for
        True: "/usr/share/fonts/opentype/noto/NotoSansCJK-Bold.ttc"}       # reference; see platform_paths)


@functools.lru_cache(maxsize=None)
def _chain(role: str):
    """DejaVu (bundled, see render._find_font) + CJK fallback(s) from platform_paths
    (Noto Sans CJK face 0 on Linux as before; Yu Gothic / YaHei / Malgun ... on Windows)."""
    fname, bold = _ROLE_FILE[role]
    ch = [(_gr._find_font(fname), 0)]
    ch += _pp.cjk_fonts("", bold)
    return tuple(ch), bold


def _font(role: str, size: float) -> ImageFont.FreeTypeFont:
    path, idx = _chain(role)[0][0]
    return _gr._font(path, idx, max(6, int(size)))


def _ffont(key, size):
    return _gr._font(key[0], key[1], max(6, int(size)))


@functools.lru_cache(maxsize=8192)
def _whole_rtl_font(text: str, role: str):
    """One font covering every glyph of an RTL-containing string (raqm then does bidi)."""
    chain, bold = _chain(role)
    cands = list(chain)
    for f in _gr._RTL_WHOLE[bold]:
        try:
            cands.append((_gr._find_font(f), 0))
        except OSError:
            pass
    cands += list(_gr._extra_fonts(bold))
    need = [c for c in text if not (unicodedata.category(c) in _gr._ATTACH or c.isspace())]
    for k in cands:
        if all(_gr._covers(k[0], k[1], c) for c in need):
            return k
    return None


def _runs(text: str, role: str):
    chain, bold = _chain(role)
    return _gr._runs(text, chain, bold)


def _tlen(text: str, role: str, size: float) -> float:
    if not text:
        return 0.0
    if _gr._has_rtl(text):
        k = _whole_rtl_font(text, role)
        if k is not None:
            return _ffont(k, size).getlength(text)
    return sum(_ffont(k, size).getlength(t) for t, k in _runs(text, role))


def _tdraw(d: ImageDraw.ImageDraw, x: float, y: float, text: str, role: str, size: float, fill) -> float:
    """Draw text with its baseline at y; returns the advance.  Bidi/shaping aware."""
    if not text:
        return 0.0
    if _gr._has_rtl(text):
        k = _whole_rtl_font(text, role)
        if k is not None:
            f = _ffont(k, size)
            d.text((x, y), text, font=f, fill=fill, anchor="ls")
            return f.getlength(text)
        runs = _gr._visual_runs(list(_runs(text, role)), _gr._is_rtl(text))
    else:
        runs = _runs(text, role)
    x0 = x
    for t, k in runs:
        f = _ffont(k, size)
        d.text((x, y), t, font=f, fill=fill, anchor="ls")
        x += f.getlength(t)
    return x - x0


def _ellipsize(text, role, size, max_w):
    if _tlen(text, role, size) <= max_w:
        return text
    while text and _tlen(text + "…", role, size) > max_w:
        text = text[:-1]
    return text.rstrip() + "…"


def _fit_size(text, role, size, min_size, max_w):
    while size > min_size and _tlen(text, role, size) > max_w:
        size -= 1
    return size


# ============================================================================ colours
def _hex(h):
    h = h.lstrip("#")
    return tuple(int(h[i:i + 2], 16) for i in (0, 2, 4))


def _mix(a, b, t):
    return tuple(int(round(a[i] + (b[i] - a[i]) * t)) for i in range(3))


# frame / header tint / dark accent / mid border
SCHEMES = {
    "W": ("#d8cfae", "#f3eed9", "#7b6d43", "#b3a678"),
    "U": ("#3f79b5", "#d6e5f5", "#173f6b", "#2d5f95"),
    "B": ("#4a4446", "#e0dadc", "#1b1819", "#2f2a2c"),
    "R": ("#c0553a", "#f7d9cd", "#6e2412", "#9c3a22"),
    "G": ("#3f8551", "#d6ecd9", "#164a26", "#2d6a3d"),
    "M": ("#c8a344", "#f5eac4", "#6d5414", "#a3832a"),     # multicolour (gold)
    "A": ("#9fa8b2", "#e7ebef", "#47505a", "#7b858f"),     # artifact / colourless
    "L": ("#9a8667", "#eee6d6", "#4f4029", "#7a6a50"),     # land
}
_SCH = {k: tuple(_hex(c) for c in v) for k, v in SCHEMES.items()}
SYM_BASE = {"W": "#f6f0d0", "U": "#aed3f0", "B": "#c9bfbb", "R": "#f2a88a", "G": "#a6d9b5",
            "C": "#d6d3cf", "N": "#d2ccc6"}
SYM_BASE_RGB = {k: _hex(v) for k, v in SYM_BASE.items()}
SYM_INK = (38, 32, 28)
PAPER = (248, 249, 250)
RULE = (162, 169, 177)
INK = (24, 24, 26)
GREY = (88, 90, 98)
ORDER = "WUBRG"
COLOR_KEYS = set(ORDER)
SYM_RE = re.compile(r"\{([^{}]+)\}")


def _cost_syms(cost: str):
    return SYM_RE.findall(cost or "")


def _cost_colors(cost: str):
    found = set()
    for s in _cost_syms(cost):
        for p in s.upper().split("/"):
            if p in COLOR_KEYS:
                found.add(p)
    return [c for c in ORDER if c in found]


def _scheme_for(cols):
    if not cols:
        return _SCH["A"]
    if len(cols) == 1:
        return _SCH[cols[0]]
    return _SCH["M"]


def _frame_colors(type_line: str, colors, indicator, produced, costs):
    """-> (scheme keys [1 or 2 = hybrid split], accent colours for the segmented underline)."""
    cols = [c for c in ORDER if c in (indicator or colors or [])]
    if "Land" in type_line and "Creature" not in type_line:
        prod = [c for c in ORDER if c in (produced or [])]
        return ["L"], prod if len(prod) <= 2 else []
    if not cols:
        return ["A"], []
    if len(cols) == 1:
        return [cols[0]], []
    if len(cols) == 2:
        syms = [s.upper() for c in costs for s in _cost_syms(c)]
        coloured = [s for s in syms if any(ch in COLOR_KEYS for ch in s.split("/"))]
        hy = [s.split("/") for s in coloured if "/" in s and not s.startswith("2/")
              and not (s.count("/") == 1 and s.endswith("/P"))]
        if coloured and len(hy) == len(coloured) and all(h[0] in COLOR_KEYS and h[1] in COLOR_KEYS for h in hy):
            return [hy[0][0], hy[0][1]], []
        return ["M"], cols
    return ["M"], cols


# ============================================================================ shapes / masks
def _rr(d, box, r, fill=None, outline=None, width=1):
    d.rounded_rectangle([int(v) for v in box], radius=int(r), fill=fill, outline=outline, width=width)


def _poly_star(cx, cy, ro, ri, n, rot=-90):
    pts = []
    for k in range(2 * n):
        r = ro if k % 2 == 0 else ri
        a = math.radians(rot + 180 * k / n)
        pts.append((cx + r * math.cos(a), cy + r * math.sin(a)))
    return pts


def _ngon(cx, cy, r, n, rot=-90):
    return [(cx + r * math.cos(math.radians(rot + 360 * k / n)), cy + r * math.sin(math.radians(rot + 360 * k / n)))
            for k in range(n)]


@functools.lru_cache(maxsize=8)
def _puzzle_mask(w, h, cell):
    k = 3
    m = Image.new("L", (w * k // 2, h * k // 2), 0)
    d = ImageDraw.Draw(m)
    c = cell * k // 2
    lw = max(2, k)
    for j in range(m.height // c + 2):
        for i in range(m.width // c + 2):
            x, y = i * c, j * c
            s = 1 if (i + j) % 2 else -1
            d.line([(x, y), (x + c * 0.38, y)], fill=255, width=lw)
            d.line([(x + c * 0.62, y), (x + c, y)], fill=255, width=lw)
            kr = c * 0.13
            d.arc([x + c / 2 - kr, y - kr + s * kr * 0.9, x + c / 2 + kr, y + kr + s * kr * 0.9],
                  180 if s < 0 else 0, 360 if s < 0 else 180, fill=255, width=lw)
            s2 = -s
            d.line([(x, y), (x, y + c * 0.38)], fill=255, width=lw)
            d.line([(x, y + c * 0.62), (x, y + c)], fill=255, width=lw)
            d.arc([x - kr + s2 * kr * 0.9, y + c / 2 - kr, x + kr + s2 * kr * 0.9, y + c / 2 + kr],
                  90 if s2 < 0 else 270, 270 if s2 < 0 else 90, fill=255, width=lw)
    return m.resize((w, h), Image.LANCZOS)


@functools.lru_cache(maxsize=16)
def _globe_mask(size, notch=True):
    k = 3
    n = size * k
    m = Image.new("L", (n, n), 0)
    d = ImageDraw.Draw(m)
    lw = max(3, n // 140)
    d.ellipse([lw, lw, n - lw, n - lw], outline=255, width=lw)
    for f in (0.28, 0.62):
        dx = n / 2 * f
        d.ellipse([n / 2 - dx, lw, n / 2 + dx, n - lw], outline=255, width=lw)
    d.line([(n / 2, lw), (n / 2, n - lw)], fill=255, width=lw)
    for f in (-0.5, 0.0, 0.5):
        y = n / 2 + f * n / 2
        half = math.sqrt(max(0.0, (n / 2) ** 2 - (y - n / 2) ** 2))
        d.line([(n / 2 - half, y), (n / 2 + half, y)], fill=255, width=lw)
    if notch:
        d.pieslice([lw, lw, n - lw, n - lw], -60, -25, fill=0)
    return m.resize((size, size), Image.LANCZOS)


# ============================================================================ mana symbols
def _glyph(d, key, cx, cy, r, ink=SYM_INK):
    """Our own colour glyphs (deliberately unlike the official symbols)."""
    if key == "W":    # eight-point compass star
        d.polygon(_poly_star(cx, cy, r * 0.82, r * 0.30, 8), fill=ink)
        d.ellipse([cx - r * 0.16, cy - r * 0.16, cx + r * 0.16, cy + r * 0.16], fill=SYM_BASE_RGB["W"])
    elif key == "U":  # two waves
        for yy in (-0.28, 0.22):
            pts = [(cx + (-0.72 + 1.44 * t / 40) * r,
                    cy + (yy + 0.16 * math.sin((-0.72 + 1.44 * t / 40) * 2 * math.pi * 1.05)) * r) for t in range(41)]
            d.line(pts, fill=ink, width=max(2, int(r * 0.22)), joint="curve")
    elif key == "B":  # crescent moon
        d.ellipse([cx - r * 0.7, cy - r * 0.7, cx + r * 0.7, cy + r * 0.7], fill=ink)
        o = r * 0.36
        d.ellipse([cx - r * 0.62 + o, cy - r * 0.72 - o * 0.35, cx + r * 0.62 + o, cy + r * 0.52 - o * 0.35],
                  fill=SYM_BASE_RGB["B"])
    elif key == "R":  # flame
        pts = []
        for t in range(61):
            a = 2 * math.pi * t / 60
            pts.append((cx + math.sin(a) * (1 - math.cos(a)) * 0.38 * r * 1.25, cy + (-math.cos(a) * 0.78 + 0.12) * r))
        d.polygon(pts, fill=ink)
        d.polygon([(cx - r * 0.1, cy + r * 0.62), (cx + r * 0.16, cy + r * 0.05), (cx + r * 0.3, cy + r * 0.5)],
                  fill=SYM_BASE_RGB["R"])
    elif key == "G":  # leaf
        pts = []
        ca, sa = math.cos(math.radians(35)), math.sin(math.radians(35))
        for t in range(61):
            a = 2 * math.pi * t / 60
            x, y = 0.36 * math.sin(a), 0.78 * math.cos(a) * (1 - 0.12 * math.sin(a))
            pts.append((cx + (x * ca - y * sa) * r, cy + (x * sa + y * ca) * r))
        d.polygon(pts, fill=ink)
        d.line([(cx - r * 0.45, cy + r * 0.64), (cx + r * 0.42, cy - r * 0.6)], fill=SYM_BASE_RGB["G"],
               width=max(2, int(r * 0.1)))
    elif key == "C":  # three-dot triangle (colourless) - deliberately unlike the official diamond
        for k in range(3):
            a = math.radians(-90 + 120 * k)
            px_, py_ = cx + math.cos(a) * r * 0.42, cy + math.sin(a) * r * 0.42 + r * 0.06
            d.ellipse([px_ - r * 0.2, py_ - r * 0.2, px_ + r * 0.2, py_ + r * 0.2], fill=ink)
    elif key == "PHY":  # life drop (our Phyrexian glyph)
        pts = []
        for t in range(61):
            a = 2 * math.pi * t / 60
            pts.append((cx + math.sin(a) * (1 - math.cos(a)) * 0.33 * r * 1.2, cy + (-math.cos(a) * 0.7 + 0.06) * r))
        d.line(pts + [pts[0]], fill=ink, width=max(2, int(r * 0.16)), joint="curve")
    elif key == "PAW":  # pawprint
        d.ellipse([cx - r * 0.34, cy - r * 0.02, cx + r * 0.34, cy + r * 0.56], fill=ink)
        for dx, dy in ((-0.5, -0.2), (-0.18, -0.5), (0.18, -0.5), (0.5, -0.2)):
            d.ellipse([cx + (dx - 0.15) * r, cy + (dy - 0.17) * r, cx + (dx + 0.15) * r, cy + (dy + 0.17) * r], fill=ink)
    elif key == "S":  # snowflake
        lw = max(2, int(r * 0.12))
        for k in range(6):
            a = math.radians(90 + 60 * k)
            d.line([(cx, cy), (cx + math.cos(a) * r * 0.75, cy + math.sin(a) * r * 0.75)], fill=ink, width=lw)
            mx, my = cx + math.cos(a) * r * 0.45, cy + math.sin(a) * r * 0.45
            for sgn in (-1, 1):
                b = a + sgn * math.radians(40)
                d.line([(mx, my), (mx + math.cos(b) * r * 0.25, my + math.sin(b) * r * 0.25)], fill=ink, width=lw)
    elif key == "E":  # lightning bolt
        pts = [(-0.12, -0.75), (0.38, -0.75), (0.08, -0.12), (0.4, -0.12), (-0.22, 0.8), (-0.02, 0.1), (-0.36, 0.1)]
        d.polygon([(cx + x * r, cy + y * r) for x, y in pts], fill=ink)
    elif key in ("T", "Q"):  # tap / untap arrow
        lw = max(2, int(r * 0.2))
        box = [cx - r * 0.55, cy - r * 0.55, cx + r * 0.55, cy + r * 0.55]
        if key == "T":
            d.arc(box, -60, 210, fill=ink, width=lw)
            a = math.radians(-60)
            tx, ty = cx + math.cos(a) * r * 0.55, cy + math.sin(a) * r * 0.55
            d.polygon([(tx - r * 0.32, ty - r * 0.12), (tx + r * 0.22, ty - r * 0.25), (tx + r * 0.05, ty + r * 0.3)], fill=ink)
        else:
            d.arc(box, -30, 240, fill=ink, width=lw)
            a = math.radians(240)
            tx, ty = cx + math.cos(a) * r * 0.55, cy + math.sin(a) * r * 0.55
            d.polygon([(tx + r * 0.3, ty - r * 0.12), (tx - r * 0.24, ty - r * 0.25), (tx - r * 0.06, ty + r * 0.3)], fill=ink)


@functools.lru_cache(maxsize=1024)
def symbol(code: str, size: int, shadow: bool = False) -> Image.Image:
    """Render one {CODE} symbol (code without braces) as an RGBA image `size` px wide."""
    k = 4
    n = size * k
    pad = int(n * 0.08) if shadow else 0
    im = Image.new("RGBA", (n + pad, n + pad), (0, 0, 0, 0))
    d = ImageDraw.Draw(im)
    if shadow:
        d.ellipse([pad, pad, n + pad - 1, n + pad - 1], fill=(0, 0, 0, 150))
    r = n / 2
    cx = cy = r
    box = [1, 1, n - 2, n - 2]
    parts = code.upper().split("/")
    outline = (30, 28, 26, 255)
    olw = max(2, int(n * 0.035))

    def base(c):
        return SYM_BASE_RGB.get(c, SYM_BASE_RGB["N"])

    def number(txt, x, y, frac):
        fs = n * frac * (1.0 if len(txt) == 1 else 0.8 if len(txt) == 2 else 0.62 if len(txt) <= 3 else 0.46)
        while fs > 4 and _font("num", int(fs)).getlength(txt) > n * 0.8:   # {1000000}, {CHAOS}
            fs *= 0.9
        d.text((x, y + n * 0.02), txt, font=_font("num", int(fs)), fill=SYM_INK, anchor="mm")

    if len(parts) == 1:
        c = parts[0]
        if c in COLOR_KEYS or c == "C":
            d.ellipse(box, fill=base(c))
            _glyph(d, c, cx, cy, r)
        elif c in ("H",):                     # generic Phyrexian
            d.ellipse(box, fill=base("N"))
            _glyph(d, "PHY", cx, cy, r)
        elif c == "P":                        # pawprint (CR 107.18)
            d.ellipse(box, fill=base("N"))
            _glyph(d, "PAW", cx, cy, r)
        elif c == "S":
            d.ellipse(box, fill=(214, 232, 242))
            _glyph(d, "S", cx, cy, r)
        elif c == "E":
            d.ellipse(box, fill=(52, 50, 58))
            _glyph(d, "E", cx, cy, r, ink=(250, 214, 90))
        elif c == "T":
            d.ellipse(box, fill=base("N"))
            _glyph(d, "T", cx, cy, r)
        elif c == "Q":
            d.ellipse(box, fill=(40, 38, 40))
            _glyph(d, "Q", cx, cy, r, ink=(245, 245, 245))
        elif c in ("∞", "INFINITY"):
            d.ellipse(box, fill=base("N"))
            lw = max(2, int(n * 0.07))
            for sgn in (-1, 1):
                d.ellipse([cx + sgn * r * 0.27 - r * 0.27, cy - r * 0.22, cx + sgn * r * 0.27 + r * 0.27, cy + r * 0.22],
                          outline=SYM_INK, width=lw)
        elif c in ("½", "HALF"):
            d.ellipse(box, fill=base("N"))
            f = _font("num", int(n * 0.36))
            d.text((cx - r * 0.28, cy - r * 0.22), "1", font=f, fill=SYM_INK, anchor="mm")
            d.text((cx + r * 0.28, cy + r * 0.26), "2", font=f, fill=SYM_INK, anchor="mm")
            d.line([(cx - r * 0.38, cy + r * 0.42), (cx + r * 0.38, cy - r * 0.42)], fill=SYM_INK, width=max(2, int(n * 0.05)))
        elif len(c) == 2 and c[0] == "H" and c[1] in COLOR_KEYS:   # half-colour {HW}
            d.pieslice(box, 90, 270, fill=base(c[1]))
            d.pieslice(box, -90, 90, fill=(235, 235, 235))
            _glyph(d, c[1], cx - r * 0.28, cy, r * 0.55)
        else:
            d.ellipse(box, fill=base("N"))
            number(c, cx, cy, 0.66)
        d.ellipse(box, outline=outline, width=olw)
    else:
        a, b = parts[0], parts[1]
        phyr = parts[-1] == "P"
        if len(parts) == 2 and phyr and a in COLOR_KEYS:   # {W/P}: colour glyph + life drop
            d.pieslice(box, 135, 315, fill=base(a))
            d.pieslice(box, -45, 135, fill=(246, 246, 246))
            _glyph(d, a, cx - r * 0.36, cy - r * 0.36, r * 0.5)
            _glyph(d, "PHY", cx + r * 0.34, cy + r * 0.34, r * 0.55)
            d.line([(cx - r * 0.7, cy + r * 0.7), (cx + r * 0.7, cy - r * 0.7)], fill=outline, width=max(1, olw // 2))
        elif len(parts) == 2 and phyr:          # {C/P} etc.
            d.ellipse(box, fill=base(a) if a in SYM_BASE_RGB else base("N"))
            _glyph(d, "PHY", cx, cy, r)
        else:                                    # hybrid {W/U}, {2/W}, {C/W}, {G/W/P}
            d.pieslice(box, 135, 315, fill=base(a) if a in COLOR_KEYS or a == "C" else base("N"))
            d.pieslice(box, -45, 135, fill=base(b))
            sub = r * 0.5
            ax, ay, bx, by = cx - r * 0.36, cy - r * 0.36, cx + r * 0.36, cy + r * 0.36
            if a in COLOR_KEYS or a == "C":
                _glyph(d, a, ax, ay, sub)
            else:
                d.text((ax, ay + n * 0.01), a, font=_font("num", int(n * 0.36)), fill=SYM_INK, anchor="mm")
            if b in COLOR_KEYS or b == "C":
                _glyph(d, b, bx, by, sub)
            d.line([(cx - r * 0.7, cy + r * 0.7), (cx + r * 0.7, cy - r * 0.7)], fill=outline, width=max(1, olw // 2))
            if phyr:
                d.ellipse([cx - r * 0.3, cy - r * 0.3, cx + r * 0.3, cy + r * 0.3], fill=(250, 250, 250))
                _glyph(d, "PHY", cx, cy, r * 0.36)
        d.ellipse(box, outline=outline, width=olw)
    out_n = size + (int(size * 0.08) if shadow else 0)
    return im.resize((out_n, out_n), Image.LANCZOS)


# ============================================================================ rules-text engine
_WIDE = "\u1100-\u115F\u2E80-\u9FFF\uAC00-\uD7AF\uF900-\uFAFF\uFF00-\uFFEF\u3000-\u303F"
WIDE_CH = re.compile(f"[{_WIDE}]")
_NO_START = set("、。，．・：；！？）」』】〕〉》｝,.!?:;)…")


class Run:
    __slots__ = ("kind", "text", "style")

    def __init__(self, kind, text, style="r"):
        self.kind, self.text, self.style = kind, text, style


ROLE = {"r": "r", "i": "i", "b": "b", "f": "flavor"}


def _tokenize(text: str, base_style="r", italic_parens=True, italic_prefix=0, symbols=True):
    """text -> chunks [(space_before, [Run...])].  Runs: Run('t', text, style) / Run('s', code).

    Text between NAME_OPEN and NAME_CLOSE is an inserted WikiGacha name: literal (no symbol
    parsing), upright (never reminder/ability-word italics), parentheses inside it don't count.
    Flavor is tokenized with symbols=False, italic_parens=False."""
    chunks: list = []
    runs: list = []
    space_before = False
    state = {"sb": False}
    in_name = False
    depth = 0
    pos = 0                     # position in the text outside names (for italic_prefix)
    rtl_name = False
    i, n = 0, len(text)

    def add_text(ch, style):
        if runs and runs[-1].kind == "t" and runs[-1].style == style:
            runs[-1].text += ch
        else:
            runs.append(Run("t", ch, style))

    def flush(next_space):
        nonlocal runs
        if runs:
            chunks.append((state["sb"], runs))
            runs = []
            state["sb"] = next_space
        else:
            state["sb"] = state["sb"] or next_space

    while i < n:
        ch = text[i]
        if ch == NAME_OPEN:
            in_name = True
            j = text.find(NAME_CLOSE, i + 1)
            seg = text[i + 1: j if j >= 0 else n]
            rtl_name = _gr._has_rtl(seg)
            i += 1
            continue
        if ch == NAME_CLOSE:
            in_name = False
            rtl_name = False
            i += 1
            continue
        if ch == " " or ch == "\t":
            if in_name and rtl_name:
                add_text(" ", base_style)
            else:
                flush(True)
            if not in_name:
                pos += 1
            i += 1
            continue
        if in_name:
            if WIDE_CH.match(ch) and not rtl_name:
                if runs and not (ch in _NO_START):
                    flush(False)
                add_text(ch, base_style)
                i += 1
                continue
            add_text(ch, base_style)
            i += 1
            continue
        if symbols and ch == "{":
            m = SYM_RE.match(text, i)
            if m:
                runs.append(Run("s", m.group(1)))
                i = m.end()
                pos += len(m.group(0))
                continue
        if italic_parens and ch == "(":
            depth += 1
        style = "i" if (depth > 0 or pos < italic_prefix) else base_style
        if italic_parens and ch == ")":
            depth = max(0, depth - 1)
        if WIDE_CH.match(ch):
            if runs and ch not in _NO_START:
                flush(False)
            add_text(ch, style)
        elif ch in _NO_START and runs == [] and chunks and not state["sb"]:
            # closing punctuation after a wide char: glue to the previous chunk
            prev = chunks.pop()
            runs = prev[1]
            state["sb"] = prev[0]
            add_text(ch, style)
        else:
            if runs and runs[-1].kind == "t" and WIDE_CH.match(runs[-1].text[-1]) and ch not in _NO_START:
                flush(False)
            add_text(ch, style)
        pos += 1
        i += 1
    flush(False)
    return chunks


def _chunk_w(runs, size):
    w = 0.0
    for r in runs:
        if r.kind == "s":
            w += size * 0.96 + 2
        else:
            w += _tlen(r.text, ROLE[r.style], size)
    return w


def _split_long(runs, size, avail):
    """Break a chunk wider than `avail` into hyphenated pieces (one huge word, e.g. a
    record-length place name), so nothing runs past the text box edge."""
    pieces, cur, cur_w = [], [], 0.0
    for r in runs:
        if r.kind == "s":
            w = size * 0.96 + 2
            if cur and cur_w + w > avail:
                pieces.append(cur)
                cur, cur_w = [], 0.0
            cur.append(r)
            cur_w += w
            continue
        role = ROLE[r.style]
        text = r.text
        while text:
            hy = _tlen("-", role, size)
            n = len(text)
            if cur_w + _tlen(text, role, size) > avail:
                lo, hi = 1, n
                while lo < hi:                         # longest prefix that fits with a hyphen
                    mid = (lo + hi + 1) // 2
                    if cur_w + _tlen(text[:mid], role, size) + hy <= avail:
                        lo = mid
                    else:
                        hi = mid - 1
                if cur_w + _tlen(text[:lo], role, size) + hy > avail and cur:
                    pieces.append(cur)
                    cur, cur_w = [], 0.0
                    continue
                cur.append(Run("t", text[:lo] + "-", r.style))
                pieces.append(cur)
                cur, cur_w = [], 0.0
                text = text[lo:]
            else:
                cur.append(Run("t", text, r.style))
                cur_w += _tlen(text, role, size)
                text = ""
    if cur:
        pieces.append(cur)
    return pieces


def _wrap(chunks, size, width, first_indent=0.0, indent=0.0, role_space="r"):
    sp = _tlen(" ", ROLE.get(role_space, "r"), size)
    avail = max(size * 2.0, width - max(first_indent, indent))
    split = []
    for space_before, runs in chunks:
        if _chunk_w(runs, size) > avail:
            parts = _split_long(runs, size, avail)
            split.append((space_before, parts[0]))
            split.extend((False, p) for p in parts[1:])
        else:
            split.append((space_before, runs))
    lines, cur, x = [], [], first_indent
    for space_before, runs in split:
        cw = _chunk_w(runs, size)
        gap = sp if (space_before and cur) else 0.0
        if cur and x + gap + cw > width:
            lines.append(cur)
            cur, x, gap = [], indent, 0.0
        cur.append((x + gap, runs))
        x += gap + cw
    if cur or not lines:
        lines.append(cur)
    return lines


def _line_w(line, size):
    if not line:
        return 0.0
    x, runs = line[-1]
    return x + _chunk_w(runs, size)


def _draw_line(d, img, line, x0, baseline, size, fill):
    for x, runs in line:
        xx = x0 + x
        for r in runs:
            if r.kind == "s":
                ss = int(size * 0.96)
                img.alpha_composite(symbol(r.text, ss), (int(xx + 1), int(baseline - size * 0.80)))
                xx += size * 0.96 + 2
            else:
                xx += _tdraw(d, xx, baseline, r.text, ROLE[r.style], size, fill)


_KEYWORDS = frozenset(
    "Absorb|Affinity|Afflict|Afterlife|Aftermath|Amplify|Annihilator|Ascend|Assist|Augment|Awaken|Backup|"
    "Banding|Bargain|Battle Cry|Bestow|Blitz|Bloodthirst|Boast|Bushido|Buyback|Cascade|Casualty|Champion|"
    "Changeling|Cipher|Cleave|Companion|Compleated|Conspire|Convoke|Craft|Crew|Cumulative upkeep|Cycling|Dash|"
    "Daybound|Deathtouch|Decayed|Defender|Delve|Demonstrate|Dethrone|Devoid|Devour|Disguise|Disturb|Dredge|Echo|"
    "Embalm|Emerge|Enchant|Encore|Enlist|Entwine|Epic|Equip|Escalate|Escape|Eternalize|Evoke|Evolve|Exalted|"
    "Exhaust|Exploit|Extort|Fabricate|Fading|Fear|First strike|Flanking|Flash|Flashback|Flying|Forecast|"
    "Foretell|Fortify|Freerunning|Frenzy|Fuse|Gift|Graft|Gravestorm|Harmonize|Haste|Haunt|Hexproof|Hideaway|"
    "Horsemanship|Impending|Improvise|Increment|Indestructible|Infect|Ingest|Intensity|Intimidate|Jump-start|"
    "Kicker|Landwalk|Level Up|Lifelink|Living metal|Living weapon|Madness|Max speed|Mayhem|Megamorph|Melee|"
    "Menace|Mentor|Miracle|Mobilize|Modular|Morph|Multikicker|Mutate|Myriad|Nightbound|Ninjutsu|Offering|"
    "Offspring|Outlast|Overload|Paradigm|Partner|Persist|Phasing|Poisonous|Power-up|Protection|Prototype|"
    "Provoke|Prowess|Prowl|Rampage|Ravenous|Reach|Read Ahead|Rebound|Reconfigure|Recover|Reinforce|Renown|"
    "Replicate|Retrace|Riot|Ripple|Saddle|Scavenge|Shadow|Shroud|Skulk|Sneak|Solved|Soulbond|Soulshift|"
    "Specialize|Spectacle|Splice|Split second|Spree|Squad|Station|Storm|Sunburst|Surge|Suspend|Teamwork|"
    "Tiered|Toxic|Training|Trample|Transfigure|Transmute|Tribute|Undaunted|Undying|Unearth|Unleash|Vanishing|"
    "Vigilance|Ward|Warp|Wither|To solve|Chapter|Level".split("|"))
ABILITY_WORD_RE = re.compile(r"^([A-Z][A-Za-z' ,!.-]{1,40}?) — ")
LOYALTY_RE = re.compile(r"^([+\u2212\-]?(?:\d+|X)): (.*)$")
CHAPTER_RE = re.compile(r"^((?:I|II|III|IV|V|VI)(?:, (?:I|II|III|IV|V|VI))*) — (.*)$")
LEVEL_RE = re.compile(r"^LEVEL (\d+(?:-\d+|\+))$")
STATION_RE = re.compile(r"^STATION (\d+\+)$")
STATION_BAND_RE = re.compile(r"^(\d+\+) \| (.*)$")        # Scryfall's real form: "12+ | text"
PT_LINE_RE = re.compile(r"^([0-9*+X\u2212-]+/[0-9*+X\u2212-]+)$")
CLASS_RE = re.compile(r"^((?:\{[^{}]+\})+): (Level \d+)$")
CASE_RE = re.compile(r"^(To solve|Solved) — (.*)$")
PROTO_RE = re.compile(r"^Prototype ((?:\{[^{}]+\})+) — (\S+/\S+)\s*(.*)$")


def _para_block(para: str):
    bullet = para.startswith("•")
    if bullet:
        para = para.lstrip("• ").strip()
    prefix = 0
    m = ABILITY_WORD_RE.match(para)
    if m:
        w = m.group(1)
        if not w.startswith(("Choose", "Chapter")) and w not in _KEYWORDS and "{" not in w:
            prefix = len(w)
    return ("p", _tokenize(para, italic_prefix=prefix), bullet)


def _parse_rules(text: str, kind: str, part: Optional[PartPlan] = None):
    """oracle text (already renamed) -> list of blocks."""
    paras = [p.strip() for p in (text or "").split("\n") if p.strip()]
    blocks = []
    if kind in ("leveler", "station"):
        bands = [["", [], None]]          # label, paragraphs, pt
        for p in paras:
            m = (LEVEL_RE if kind == "leveler" else STATION_RE).match(p)
            if m:
                bands.append([m.group(1), [], None])
                continue
            m = STATION_BAND_RE.match(p) if kind == "station" else None
            if m:
                bands.append([m.group(1), [m.group(2)] if m.group(2).strip() else [], None])
                continue
            if PT_LINE_RE.match(p) and len(bands) > 1 and bands[-1][2] is None and not bands[-1][1]:
                bands[-1][2] = p
                continue
            bands[-1][1].append(p)
        if part is not None and part.power is not None:
            if kind == "leveler":
                bands[0][2] = f"{part.power}/{part.toughness}"
            elif bands[-1][2] is None:
                bands[-1][2] = f"{part.power}/{part.toughness}"
        word = "LEVEL" if kind == "leveler" else "STATION"
        for lab, ps, pt in bands:
            if not lab and not ps and not pt:
                continue
            blocks.append(("band", (word if lab else "", lab), [_para_block(x) for x in ps], pt))
        return blocks
    for para in paras:
        if kind == "planeswalker":
            m = LOYALTY_RE.match(para)
            if m:
                blocks.append(("loy", m.group(1).replace("-", "\u2212"), _tokenize(m.group(2))))
                continue
        if kind == "saga":
            m = CHAPTER_RE.match(para)
            if m:
                blocks.append(("chap", m.group(1), _tokenize(m.group(2))))
                continue
        if kind == "class":
            m = CLASS_RE.match(para)
            if m:
                blocks.append(("level", _cost_syms(m.group(1)), m.group(2)))
                continue
        if kind == "case":
            m = CASE_RE.match(para)
            if m:
                blocks.append(("row", m.group(1), _tokenize(m.group(2))))
                continue
        if kind == "prototype":
            m = PROTO_RE.match(para)
            if m:
                blocks.append(("proto", _cost_syms(m.group(1)), m.group(2)))
                if m.group(3):
                    blocks.append(_para_block(m.group(3)))
                continue
        blocks.append(_para_block(para))
    return blocks


def _layout_blocks(blocks, size, width):
    """-> (items [(kind, data, height, offset)], total height)."""
    lh = size * 1.22
    pgap = size * 0.42
    out = []
    total = 0.0
    prev = None
    for b in blocks:
        k = b[0]
        if prev is not None and not (prev in ("head", "level", "divider") or k in ("divider",)):
            total += pgap
        prev = k
        if k == "p":
            if b[2]:
                ind = size * 1.05
                lines = _wrap(b[1], size, width, first_indent=ind, indent=ind)
                out.append(("bullet", lines, len(lines) * lh, total))
            else:
                lines = _wrap(b[1], size, width)
                out.append(("p", lines, len(lines) * lh, total))
        elif k in ("loy", "chap", "row"):
            lab = b[1]
            if k == "chap":
                lab_w = size * (3.3 if "," in lab else 2.7)
            elif k == "row":
                lab_w = max(_tlen(w, "b", size * 0.78) for w in lab.split()) + size * 0.8
            else:
                lab_w = size * 2.7
            lines = _wrap(b[2], size, width - lab_w - size * 0.45)
            h = max(len(lines) * lh, size * 1.55) + size * 0.25
            out.append((k, (lab, lines, lab_w), h, total))
        elif k == "band":
            (word, lab), paras, pt = b[1], b[2], b[3]
            lab_w = size * 2.9
            pt_w = size * 2.9 if pt else 0.0
            tw = width - lab_w - pt_w - size * 0.7
            sub = []
            hh = 0.0
            for pb in paras:
                lines = _wrap(pb[1], size, tw)
                if sub:
                    hh += pgap * 0.7
                sub.append((lines, hh))
                hh += len(lines) * lh
            h = max(hh, size * 2.0) + size * 0.5
            out.append(("band", (word, lab, sub, pt, lab_w, pt_w, hh), h, total))
        elif k == "head":
            h = size * 2.3
            out.append(("head", b, h, total))
        elif k == "level":
            h = size * 1.55
            out.append(("level", b, h, total))
        elif k == "proto":
            h = size * 1.75
            out.append(("proto", b, h, total))
        elif k == "fuse":
            lines = _wrap(b[1], size, width - size * 0.6)
            out.append(("fuse", lines, len(lines) * lh + size * 0.5, total))
        elif k == "divider":
            total += size * 0.25
            out.append(("divider", b, size * 0.3, total))
            total += size * 0.3 + size * 0.25
            continue
        elif k == "bigsym":
            out.append(("bigsym", b, size * 3.4, total))
        total += out[-1][2]
    return out, total


# ============================================================================ art (design A policy)
def _flat_border(im):
    sm = im.resize((48, 48), Image.BILINEAR)
    px = sm.load()
    border = [px[x, y] for x in range(48) for y in (0, 1, 46, 47)] + \
             [px[x, y] for y in range(2, 46) for x in (0, 1, 46, 47)]
    med = tuple(sorted(c[i] for c in border)[len(border) // 2] for i in range(3))
    near = sum(1 for c in border if max(abs(c[i] - med[i]) for i in range(3)) <= 14)
    return med if near >= 0.9 * len(border) else None


def _prepare_art(im: Image.Image, w: int, h: int) -> Image.Image:
    """Photos: cover-crop (top bias for portrait shapes).  Logos / diagrams / transparent
    images: shown whole on their own background colour.  Very tall or very wide images:
    shown whole-ish over a blurred backdrop of themselves."""
    if im.mode == "P":
        im = im.convert("RGBA" if "transparency" in im.info else "RGB")
    has_alpha = im.mode in ("RGBA", "LA", "PA")
    if has_alpha:
        im = im.convert("RGBA")
        if im.getchannel("A").getextrema()[0] >= 250:
            has_alpha = False
        bg = Image.new("RGBA", im.size, PAPER + (255,))
        bg.alpha_composite(im)
        im = bg.convert("RGB")
    elif im.mode != "RGB":
        im = im.convert("RGB")
    iw, ih = im.size
    if iw < 2 or ih < 2:
        return Image.new("RGB", (w, h), PAPER)
    flat = _flat_border(im)
    ratio = (iw / ih) / (w / h)
    if (flat is not None or has_alpha) and abs(math.log(ratio)) > 0.10:
        bgc = flat or PAPER
        sc = min(w / iw, h / ih) * 0.92
        nw, nh = max(1, round(iw * sc)), max(1, round(ih * sc))
        out = Image.new("RGB", (w, h), bgc)
        out.paste(im.resize((nw, nh), Image.LANCZOS), ((w - nw) // 2, (h - nh) // 2))
        return out
    if ratio < 0.62:      # very tall into a wide box
        bh = min(ih, iw * h / w)
        back = im.resize((w // 4, h // 4), Image.BILINEAR, box=(0, ih * 0.15, iw, ih * 0.15 + bh))
        back = back.filter(ImageFilter.GaussianBlur(5)).resize((w, h), Image.BILINEAR)
        back = Image.blend(back, Image.new("RGB", (w, h), (20, 20, 22)), 0.35)
        sc = max(w * 0.62 / iw, h / ih)
        nw, nh = round(iw * sc), round(ih * sc)
        fg = im.resize((nw, nh), Image.LANCZOS)
        top = int((nh - h) * 0.25)
        fg = fg.crop((0, top, nw, top + h))
        back.paste(fg, ((w - nw) // 2, 0))
        return back
    if ratio > 1.9:       # very wide (panoramas)
        bw = min(iw, ih * w / h)
        back = im.resize((w // 4, h // 4), Image.BILINEAR, box=((iw - bw) / 2, 0, (iw + bw) / 2, ih))
        back = back.filter(ImageFilter.GaussianBlur(5)).resize((w, h), Image.BILINEAR)
        back = Image.blend(back, Image.new("RGB", (w, h), (20, 20, 22)), 0.35)
        nw = int(w * 1.3)
        nh = max(1, int(ih * nw / iw))
        fg = im.resize((nw, nh), Image.LANCZOS).crop(((nw - w) // 2, 0, (nw - w) // 2 + w, nh))
        back.paste(fg, (0, int((h - nh) * 0.5)))
        return back
    sc = max(w / iw, h / ih)
    cw, ch = min(iw, w / sc), min(ih, h / sc)       # min(): float rounding can overshoot by ~1e-14
    cx = max(0.0, (iw - cw) / 2)
    cy = max(0.0, (ih - ch) * (0.28 if ih > iw * 0.9 else 0.45))
    return im.resize((w, h), Image.LANCZOS, box=(cx, cy, cx + cw, cy + ch))


@functools.lru_cache(maxsize=8)
def _load_art(path: Optional[str]):
    if not path:
        return None
    try:
        im = Image.open(path)
        im.draft("RGB", (1200, 1200))
        im.load()
        return im
    except Exception:
        return None


def _placeholder(w, h, sch, name):
    im = Image.new("RGB", (w, h), _mix(sch[1], PAPER, 0.4))
    g = _globe_mask(min(w, h) - 40)
    im.paste(Image.new("RGB", g.size, sch[3]), ((w - g.width) // 2, (h - g.height) // 2), g.point(lambda v: v * 0.35))
    d = ImageDraw.Draw(im)
    ch = next((c for c in name if c.isalnum()), "?").upper()
    sz = int(h * 0.42)
    tw = _tlen(ch, "title", sz)
    _tdraw(d, w / 2 - tw / 2, h / 2 + sz * 0.36, ch, "title", sz, sch[2])
    return im


# ============================================================================ widgets
RARITY_GEM = {
    "common": ((34, 34, 38), (110, 110, 118)),
    "uncommon": ((120, 140, 156), (226, 238, 246)),
    "rare": ((184, 136, 36), (255, 226, 140)),
    "mythic": ((206, 70, 24), (255, 186, 100)),
    "special": ((120, 60, 164), (220, 176, 246)),
    "bonus": ((120, 60, 164), (220, 176, 246)),
}


@functools.lru_cache(maxsize=16)
def _rarity_gem(size, rarity):
    """A brilliant-cut gem seen from above: octagonal table + facets + dark outline."""
    k = 4
    n = size * k
    im = Image.new("RGBA", (n, n), (0, 0, 0, 0))
    d = ImageDraw.Draw(im)
    dark, light = RARITY_GEM.get(rarity, RARITY_GEM["common"])
    c = n / 2
    outer = _ngon(c, c, n * 0.47, 8, rot=-90 + 22.5)
    d.polygon(outer, fill=(8, 8, 10, 255))
    o2 = _ngon(c, c, n * 0.40, 8, rot=-90 + 22.5)
    inner = _ngon(c, c, n * 0.22, 8, rot=-90 + 22.5)
    for i in range(8):
        a, b = o2[i], o2[(i + 1) % 8]
        ia, ib = inner[i], inner[(i + 1) % 8]
        t = 0.5 + 0.5 * math.cos(math.radians(45 * i + 22.5 - 135 - 90))   # light from top-left
        col = _mix(dark, light, 0.15 + 0.75 * t)
        d.polygon([a, b, ib, ia], fill=col + (255,))
    d.polygon(inner, fill=_mix(dark, light, 0.55) + (255,))
    for i in range(8):
        d.line([o2[i], inner[i]], fill=_mix(dark, (0, 0, 0), 0.35) + (255,), width=max(1, n // 80))
    d.polygon(inner, outline=_mix(dark, (0, 0, 0), 0.35) + (255,), width=max(1, n // 80))
    d.ellipse([c - n * 0.14, c - n * 0.16, c - n * 0.04, c - n * 0.06], fill=(255, 255, 255, 200))
    return im.resize((size, size), Image.LANCZOS)


def _frame_fill(img, box, keys, radius, base=None):
    x0, y0, x1, y1 = box
    w, h = x1 - x0, y1 - y0
    if len(keys) == 1:
        a = base or _SCH[keys[0]][0]
        layer = Image.new("RGB", (w, h), a)
        g = Image.linear_gradient("L").resize((w, h))
        layer = Image.composite(Image.new("RGB", (w, h), _mix(a, (0, 0, 0), 0.22)), layer, g.point(lambda v: int(v * 0.55)))
    else:
        a, b = _SCH[keys[0]][0], _SCH[keys[1]][0]
        g = Image.linear_gradient("L").rotate(90, expand=True).resize((w, h))
        g = g.point(lambda v: 0 if v < 118 else 255 if v > 138 else int((v - 118) / 20 * 255))
        layer = Image.composite(Image.new("RGB", (w, h), b), Image.new("RGB", (w, h), a), g)
    pm = _puzzle_mask(w, h, 74)
    lum = sum(layer.resize((1, 1)).getpixel((0, 0))) / 3
    pat = Image.new("RGB", (w, h), (255, 255, 255) if lum < 150 else (0, 0, 0))
    layer = Image.composite(pat, layer, pm.point(lambda v: int(v * (0.2 if lum < 150 else 0.15))))
    mask = Image.new("L", (w, h), 0)
    ImageDraw.Draw(mask).rounded_rectangle([0, 0, w - 1, h - 1], radius=radius, fill=255)
    img.paste(layer, (x0, y0), mask)


def _strip_disambig(name: str) -> str:
    m = re.match(r"^(.*\S)\s+\([^()]*\)$", name)
    return m.group(1) if m else name


def _fit_title(name, max_w, max_h):
    """-> (role, size, [lines]); 1 or 2 lines.  Drops a trailing "(…)" before ellipsizing."""
    for role in ("title", "titlec"):
        for size in range(42, 29, -2):
            if _tlen(name, role, size) <= max_w:
                return role, size, [name]
    for size in range(30, 23, -1):
        if _tlen(name, "titlec", size) <= max_w:
            return "titlec", size, [name]
    words = name.split(" ")
    for size in range(28, 17, -1):
        if size * 2.1 > max_h:
            continue
        best = None
        for i in range(1, len(words)):
            a, b = " ".join(words[:i]), " ".join(words[i:])
            wmax = max(_tlen(a, "titlec", size), _tlen(b, "titlec", size))
            if wmax <= max_w and (best is None or wmax < best[0]):
                best = (wmax, [a, b])
        if best:
            return "titlec", size, best[1]
    if WIDE_CH.search(name) and " " not in name.strip():    # CJK without spaces: split by chars
        for size in range(28, 17, -1):
            if size * 2.1 > max_h:
                continue
            cut = len(name)
            while cut > 1 and _tlen(name[:cut], "titlec", size) > max_w:
                cut -= 1
            if _tlen(name[cut:], "titlec", size) <= max_w:
                return "titlec", size, [name[:cut], name[cut:]]
    short = _strip_disambig(name)
    if short != name:
        return _fit_title(short, max_w, max_h)
    for size in range(28, 17, -1):        # hyphenate one over-long word across two lines
        if size * 2.1 > max_h:
            continue
        for wi, wd in enumerate(words):
            if len(wd) < 8 or _tlen(wd, "titlec", size) <= max_w:
                continue
            for cut in range(len(wd) - 3, 3, -1):
                a = " ".join(words[:wi] + [wd[:cut]]) + "-"
                b = " ".join([wd[cut:]] + words[wi + 1:])
                if _tlen(a, "titlec", size) <= max_w:
                    if _tlen(b, "titlec", size) <= max_w:
                        return "titlec", size, [a, b]
                    break
    size = int(min(20, max_h / 2.1))
    words, l1 = name.split(" "), ""
    while words and _tlen((l1 + " " + words[0]).strip(), "titlec", size) <= max_w:
        l1 = (l1 + " " + words.pop(0)).strip()
    rest = " ".join(words)
    if not l1:
        cut = len(rest)
        while cut > 1 and _tlen(rest[:cut] + "-", "titlec", size) > max_w:
            cut -= 1
        l1, rest = rest[:cut] + ("-" if not WIDE_CH.match(rest[cut - 1]) else ""), rest[cut:]
    if not rest:
        return "titlec", size, [l1]
    return "titlec", size, [l1, _ellipsize(rest, "titlec", size, max_w)]


def _dfc_marker(img, d, cx, cy, r, side, dark):
    """Front: globe in a dark disc.  Back: a turned page (dog-eared sheet) in a dark disc.
    Neither resembles a mana symbol."""
    d.ellipse([cx - r, cy - r, cx + r, cy + r], fill=dark, outline=PAPER, width=2)
    if side == "back":
        pw, ph = r * 1.05, r * 1.35
        x0, y0 = cx - pw / 2, cy - ph / 2
        f = pw * 0.42
        d.polygon([(x0, y0), (x0 + pw - f, y0), (x0 + pw, y0 + f), (x0 + pw, y0 + ph), (x0, y0 + ph)], fill=PAPER)
        d.polygon([(x0 + pw - f, y0), (x0 + pw - f, y0 + f), (x0 + pw, y0 + f)], fill=(170, 174, 182))
        for k in range(3):
            yy = y0 + ph * (0.48 + 0.17 * k)
            d.line([(x0 + pw * 0.18, yy), (x0 + pw * 0.82, yy)], fill=dark, width=2)
    else:
        gm = _globe_mask(int(2 * r - 6), False)
        img.paste(Image.new("RGB", gm.size, PAPER), (int(cx - gm.width / 2), int(cy - gm.height / 2)), gm)


def _indicator_dot(d, cx, cy, r, cols):
    d.ellipse([cx - r - 3, cy - r - 3, cx + r + 3, cy + r + 3], fill=PAPER, outline=INK, width=2)
    for i, c in enumerate(cols):
        a0 = -90 + 360 * i / len(cols)
        a1 = -90 + 360 * (i + 1) / len(cols)
        d.pieslice([cx - r, cy - r, cx + r, cy + r], a0, a1, fill=_SCH[c][0])
    d.ellipse([cx - r, cy - r, cx + r, cy + r], outline=INK, width=2)


def _pt_box(d, box, label, dark, tint, vehicle=False, fsz=42, shadow=True):
    bx0, by0, bx1, by1 = box
    if shadow:
        _rr(d, (bx0 + 3, by0 + 4, bx1 + 3, by1 + 4), 12, fill=(0, 0, 0, 110))
    fill = (74, 62, 52) if vehicle else PAPER
    _rr(d, (bx0, by0, bx1, by1), 12, fill=fill, outline=dark, width=4)
    d.rectangle([bx0 + 10, by0 + 6, bx1 - 10, by0 + 9], fill=tint if not vehicle else (140, 120, 100))
    while fsz > 18 and _font("num", fsz).getlength(label) > (bx1 - bx0) - 26:
        fsz -= 2
    d.text(((bx0 + bx1) / 2, (by0 + by1) / 2 + 3), label, font=_font("num", fsz),
           fill=(255, 255, 255) if vehicle else INK, anchor="mm")


# ============================================================================ face model helpers
def _kind_of(part: PartPlan, layout: str) -> str:
    tl = part.type_line or ""
    txt = part.rules_text or ""
    if layout == "leveler" or (re.search(r"^LEVEL \d", txt, re.M) and "Level up" in txt):
        return "leveler"
    if re.search(r"^STATION \d+\+$", txt, re.M) or re.search(r"^\d+\+ \| ", txt, re.M):
        return "station"
    if "Planeswalker" in tl:
        return "planeswalker"
    if "Saga" in tl:
        return "saga"
    if layout == "class" or ("Class" in tl and re.search(CLASS_RE.pattern, txt, re.M)):
        return "class"
    if "Case" in tl and re.search(r"^To solve — ", txt, re.M):
        return "case"
    if re.search(r"^Prototype \{", txt, re.M):
        return "prototype"
    return "normal"


def _has_pt(p: PartPlan):
    return p.power is not None and p.toughness is not None


def _flavor_text(fp: FacePlan) -> str:
    f = (fp.flavor or "").strip()
    if not f:
        return ""
    if fp.flavor_is_quote and not (f.startswith(("“", '"', "«", "「")) and len(f) > 1):
        f = "“" + f + "”"
    return f


def _flavor_variants(text: str):
    """Shorter flavor candidates: drop whole sentences from the end (keeping >= 1)."""
    parts = [p for p in re.split(r"(?<=[.!?。！？…])(?:[”\"»」])?\s+", text) if p]
    out = []
    if len(parts) > 1:
        for k in range(len(parts) - 1, 0, -1):
            t = " ".join(parts[:k]).rstrip()
            if text.startswith("“") and not t.endswith("”"):
                t += "”"
            out.append(t)
    return out


# ============================================================================ the renderer
def render_face(fp: FacePlan) -> Image.Image:
    parts = list(fp.parts or [])
    if not parts:
        raise ValueError("FacePlan has no parts")
    kinds = [p.kind for p in parts]
    if "flip_top" in kinds or "flip_bottom" in kinds or fp.layout == "flip" and len(parts) >= 2:
        return _render_flip(fp)
    return _render_standard(fp)


def _colors_setup(fp: FacePlan, type_line: str, costs):
    keys, accents = _frame_colors(type_line, fp.colors, fp.color_indicator, fp.produced_mana, costs)
    sch = _SCH[keys[0]]
    if keys == ["L"] and len(accents) == 1:
        c = _SCH[accents[0]]
        sch = tuple(_mix(sch[i], c[i], t) for i, t in enumerate((0.45, 0.5, 0.4, 0.4)))
    frame, tint, dark, mid = sch
    sch2 = None
    if len(keys) == 2:
        sch2 = _SCH[keys[1]]
        tint, dark, mid = _mix(sch[1], sch2[1], 0.5), _mix(sch[2], sch2[2], 0.5), _mix(sch[3], sch2[3], 0.5)
    return keys, accents, sch, sch2, frame, tint, dark, mid


def _draw_name_bar(img, d, box, name, oracle_name, syms, dark, accents, keys, dfc_side=None, ssz=38,
                   tag=None):
    nx0, ny0, nx1, ny1 = box
    _rr(d, (nx0 + 2, ny0 + 4, nx1 + 2, ny1 + 4), 14, fill=(0, 0, 0, 90))
    _rr(d, (nx0, ny0, nx1, ny1), 14, fill=PAPER, outline=dark, width=3)
    n = len(syms)
    if n > 6:
        ssz = max(24, int(ssz * 6 / n))
    cost_w = n * (ssz + 3)
    name_x = nx0 + 18 + (44 if dfc_side else 0)
    title_h = (ny1 - ny0) - 34
    name_max = (nx1 - 14 - cost_w - (12 if n else 0)) - name_x
    role, nsz, nlines = _fit_title(name, name_max, title_h)
    # cost symbols, vertically centred on the title area
    tmid = ny0 + 6 + title_h / 2
    x = nx1 - 14 - cost_w
    for s in syms:
        img.alpha_composite(symbol(s, ssz, shadow=True), (int(x), int(tmid - ssz / 2 - 1)))
        x += ssz + 3
    if dfc_side:
        _dfc_marker(img, d, nx0 + 33, tmid, 20, dfc_side, dark)
    if len(nlines) == 1:
        _tdraw(d, name_x, tmid + nsz * 0.36, nlines[0], role, nsz, INK)
    else:
        _tdraw(d, name_x, tmid - nsz * 0.12, nlines[0], role, nsz, INK)
        _tdraw(d, name_x, tmid + nsz * 0.92, nlines[1], role, nsz, INK)
    # underline: segmented colours for gold / dual lands, else a hairline
    uy = ny1 - 30
    if accents and len(keys) == 1 and keys[0] in ("M", "L"):
        seg = (nx1 - nx0 - 40) / len(accents)
        for i, c in enumerate(accents):
            d.rectangle([nx0 + 20 + i * seg, uy - 2, nx0 + 20 + (i + 1) * seg - (3 if i < len(accents) - 1 else 0), uy + 3],
                        fill=_SCH[c][0])
    else:
        d.line([(nx0 + 20, uy), (nx1 - 20, uy)], fill=RULE, width=2)
    # Oracle-name line (CR 201.6 secondary title)
    oy = ny1 - 9
    lab = "Oracle name: "
    tag_w = 0
    if tag:
        tag_w = _tlen(tag, "b", 17) + 18
    osz = 21
    avail = nx1 - nx0 - 44 - tag_w
    while osz > 15 and _tlen(lab, "small", osz) + _tlen(oracle_name, "b", osz) > avail:
        osz -= 1
    if _tlen(lab, "small", osz) + _tlen(oracle_name, "b", osz) > avail:
        lab = ""
    xx = nx0 + 20
    xx += _tdraw(d, xx, oy, lab, "small", osz, GREY)
    _tdraw(d, xx, oy, _ellipsize(oracle_name, "b", osz, avail - (xx - nx0 - 20)), "b", osz, (60, 62, 70))
    if tag:
        tx1 = nx1 - 18
        tx0 = tx1 - tag_w
        _rr(d, (tx0, oy - 19, tx1, oy + 4), 8, fill=dark)
        _tdraw(d, tx0 + 9, oy - 1, tag, "b", 17, PAPER)


def _draw_type_band(img, d, box, type_line, rarity, tint, dark, sch=None, sch2=None, indicator=None):
    nx0, ty0, nx1, ty1 = box
    _rr(d, (nx0 + 2, ty0 + 4, nx1 + 2, ty1 + 4), 12, fill=(0, 0, 0, 90))
    _rr(d, (nx0, ty0, nx1, ty1), 12, fill=tint, outline=dark, width=3)
    if sch2 is not None:
        bw_, bh_ = nx1 - nx0 - 6, ty1 - ty0 - 6
        g = Image.linear_gradient("L").rotate(90, expand=True).resize((bw_, bh_))
        band = Image.composite(Image.new("RGB", (bw_, bh_), _mix(sch2[1], sch2[0], 0.25)),
                               Image.new("RGB", (bw_, bh_), _mix(sch[1], sch[0], 0.25)), g)
        m = Image.new("L", (bw_, bh_), 0)
        ImageDraw.Draw(m).rounded_rectangle([0, 0, bw_ - 1, bh_ - 1], radius=9, fill=255)
        img.paste(band, (nx0 + 3, ty0 + 3), m)
    gs = 44
    img.alpha_composite(_rarity_gem(gs, rarity or "common"), (nx1 - 12 - gs, int((ty0 + ty1) / 2 - gs / 2)))
    tx = nx0 + 16
    if indicator:
        ci = [c for c in ORDER if c in indicator]
        if ci:
            r = 12
            _indicator_dot(d, tx + r + 2, (ty0 + ty1) / 2, r, ci)
            tx += 2 * r + 14
    tmax = nx1 - 12 - gs - 10 - tx
    tsz = _fit_size(type_line, "type", 30, 17, tmax)
    _tdraw(d, tx, (ty0 + ty1) / 2 + tsz * 0.36, _ellipsize(type_line, "type", tsz, tmax), "type", tsz, INK)


def _draw_rules_items(img, d, items, x0, x1, y0, size, tint, dark, mid):
    """Draw laid-out rule items into the column [x0, x1] (x0 = box left edge)."""
    pad = 20
    tx0 = x0 + pad
    lh = size * 1.22
    th = items[-1][3] + items[-1][2] if items else 0
    for it_kind, data, h, off in items:
        y = y0 + off
        if it_kind in ("p", "bullet"):
            for li, line in enumerate(data):
                bl = y + li * lh + size * 0.98
                if it_kind == "bullet" and li == 0:
                    bx, by = tx0 + size * 0.38, bl - size * 0.36
                    d.ellipse([bx - size * 0.16, by - size * 0.16, bx + size * 0.16, by + size * 0.16], fill=dark)
                _draw_line(d, img, line, tx0, bl, size, INK)
        elif it_kind in ("loy", "chap", "row"):
            label, lines, lab_w = data
            rh = h - size * 0.25
            d.rectangle([x0 + 2, y - size * 0.12, x0 + 6 + lab_w + 4, y + rh + size * 0.12], fill=_mix(tint, PAPER, 0.2))
            d.line([(x0 + 8 + lab_w + 4, y - size * 0.12), (x0 + 8 + lab_w + 4, y + rh + size * 0.12)], fill=RULE, width=2)
            cx, cy = x0 + 6 + lab_w / 2 + 2, y + rh / 2
            if it_kind == "loy":
                bw, bh = lab_w * 0.4, size * 0.68
                if label.startswith("+"):
                    pts = [(cx - bw, cy - bh * 0.55), (cx, cy - bh * 1.15), (cx + bw, cy - bh * 0.55),
                           (cx + bw, cy + bh), (cx - bw, cy + bh)]
                elif label.startswith("\u2212"):
                    pts = [(cx - bw, cy - bh), (cx + bw, cy - bh), (cx + bw, cy + bh * 0.55),
                           (cx, cy + bh * 1.15), (cx - bw, cy + bh * 0.55)]
                else:
                    pts = [(cx - bw, cy - bh), (cx + bw, cy - bh), (cx + bw, cy + bh), (cx - bw, cy + bh)]
                d.polygon(pts, fill=dark)
                fsz = int(size * (1.0 if len(label) <= 2 else 0.85))
                d.text((cx, cy + (size * 0.06 if label.startswith("+") else -size * 0.06 if label.startswith("\u2212") else 0)),
                       label, font=_font("num", fsz), fill=(255, 255, 255), anchor="mm")
            elif it_kind == "chap":
                fsz = int(size * (0.92 if len(label) <= 3 else 0.72))
                tw = _font("num", fsz).getlength(label) / 2 + size * 0.3
                hw, hh_ = max(tw, size * 0.62), size * 0.8
                d.polygon([(cx - hw - hh_ * 0.5, cy), (cx - hw, cy - hh_), (cx + hw, cy - hh_),
                           (cx + hw + hh_ * 0.5, cy), (cx + hw, cy + hh_), (cx - hw, cy + hh_)], fill=dark)
                d.text((cx, cy), label, font=_font("num", fsz), fill=(255, 255, 255), anchor="mm")
            else:    # case row label: "To solve" / "Solved"
                ws = label.split()
                fsz = size * 0.78
                for k, wd in enumerate(ws):
                    yy = cy + (k - (len(ws) - 1) / 2) * fsz * 1.1 + fsz * 0.36
                    _tdraw(d, cx - _tlen(wd, "b", fsz) / 2, yy, wd, "b", fsz, dark)
            ty = y + max(0, (rh - len(lines) * lh) / 2)
            for li, line in enumerate(lines):
                _draw_line(d, img, line, x0 + 6 + lab_w + 4 + size * 0.45, ty + li * lh + size * 0.98, size, INK)
            if off + h < th - 1:
                yl = y + rh + size * 0.12 + size * 0.2
                d.line([(x0 + 2, yl), (x1 - 2, yl)], fill=_mix(RULE, PAPER, 0.4), width=1)
        elif it_kind == "band":
            word, lab, sub, pt, lab_w, pt_w, hh = data
            yb0, yb1 = y - size * 0.1, y + h - size * 0.1
            d.rectangle([x0 + 2, yb0, x1 - 2, yb1], fill=_mix(tint, PAPER, 0.55) if lab else None)
            if lab:
                d.rectangle([x0 + 2, yb0, x0 + 4 + lab_w, yb1], fill=_mix(tint, dark, 0.12))
                cx = x0 + 3 + lab_w / 2
                ws = size * 0.6
                _tdraw(d, cx - _tlen(word, "b", ws) / 2, (yb0 + yb1) / 2 - size * 0.18, word, "b", ws, dark)
                ls_ = size * 1.05
                while ls_ > size * 0.6 and _tlen(lab, "num", ls_) > lab_w - 8:
                    ls_ -= 1
                _tdraw(d, cx - _tlen(lab, "num", ls_) / 2, (yb0 + yb1) / 2 + size * 0.85, lab, "num", ls_, INK)
            d.line([(x0 + 2, yb1), (x1 - 2, yb1)], fill=RULE, width=2)
            tx = x0 + 4 + lab_w + size * 0.35
            ty = y + max(0.0, (h - size * 0.5 - hh) / 2) + size * 0.15
            for lines, o in sub:
                for li, line in enumerate(lines):
                    _draw_line(d, img, line, tx, ty + o + li * lh + size * 0.98, size, INK)
            if pt:
                bw = pt_w - size * 0.3
                bh = min(size * 1.7, h - size * 0.5)
                bx1 = x1 - size * 0.2
                cy = (yb0 + yb1) / 2
                _pt_box(d, (bx1 - bw, cy - bh / 2, bx1, cy + bh / 2), pt, dark, tint, fsz=int(size * 1.1), shadow=False)
        elif it_kind == "head":
            _, nm, oracle, csyms, sub, tag, htint = data
            hh = size * 2.05
            d.rectangle([x0 + 2, y, x1 - 2, y + hh], fill=htint)
            d.line([(x0 + 2, y + hh), (x1 - 2, y + hh)], fill=dark, width=2)
            css = int(size * 0.98)
            cw = len(csyms) * (css + 2)
            cx = x1 - 10 - cw
            for s in csyms:
                img.alpha_composite(symbol(s, css, shadow=True), (int(cx), int(y + size * 0.18)))
                cx += css + 2
            hs = size * 1.0
            avail_w = x1 - 10 - cw - 10 - (tx0 - 6)
            _tdraw(d, tx0 - 6, y + size * 1.0, _ellipsize(nm, "titlec", hs, avail_w), "titlec", hs, INK)
            ss = size * 0.7
            line2 = f"Oracle name: {oracle}"
            tag_w = (_tlen(tag, "b", ss * 0.9) + ss) if tag else 0
            avail2 = x1 - 10 - tag_w - (tx0 - 6)
            used = _tdraw(d, tx0 - 6, y + size * 1.82, _ellipsize(line2, "b", ss, avail2 * (0.6 if sub else 1)),
                          "b", ss, (60, 62, 70))
            if sub:
                _tdraw(d, tx0 - 6 + used, y + size * 1.82, _ellipsize("  ·  " + sub, "i", ss, avail2 - used), "i", ss, GREY)
            if tag:
                tx1_ = x1 - 10
                _rr(d, (tx1_ - tag_w, y + size * 1.3, tx1_, y + size * 1.95), 6, fill=dark)
                _tdraw(d, tx1_ - tag_w + ss * 0.5, y + size * 1.82, tag, "b", ss * 0.9, PAPER)
        elif it_kind == "level":
            _, csyms, lab = data
            hh = size * 1.4
            d.rectangle([x0 + 2, y, x1 - 2, y + hh], fill=_mix(tint, dark, 0.1))
            d.line([(x0 + 2, y), (x1 - 2, y)], fill=dark, width=2)
            css = int(size * 0.96)
            cx = tx0
            for s in csyms:
                img.alpha_composite(symbol(s, css, shadow=True), (int(cx), int(y + (hh - css) / 2)))
                cx += css + 2
            cx += _tdraw(d, cx, y + hh / 2 + size * 0.36, ":", "b", size, INK) + size * 0.3
            _tdraw(d, cx, y + hh / 2 + size * 0.36, lab, "b", size, INK)
        elif it_kind == "proto":
            _, csyms, pt = data
            hh = size * 1.5
            pcol = _cost_colors("".join("{%s}" % s for s in csyms))
            psch = _scheme_for(pcol)
            _rr(d, (tx0 - 8, y, x1 - 12, y + hh), 8, fill=_mix(psch[1], psch[0], 0.25), outline=psch[2], width=2)
            cx = tx0 + 2
            cx += _tdraw(d, cx, y + hh / 2 + size * 0.36, "Prototype", "b", size, INK) + size * 0.4
            css = int(size * 0.96)
            for s in csyms:
                img.alpha_composite(symbol(s, css, shadow=True), (int(cx), int(y + (hh - css) / 2)))
                cx += css + 2
            bw = _font("num", size).getlength(pt) + size * 1.2
            _pt_box(d, (x1 - 18 - bw, y + 4, x1 - 18, y + hh - 4), pt, psch[2], psch[1], fsz=int(size * 1.0), shadow=False)
        elif it_kind == "fuse":
            d.rectangle([x0 + 2, y, x1 - 2, y + h - size * 0.1], fill=_mix(tint, dark, 0.1))
            d.line([(x0 + 2, y), (x1 - 2, y)], fill=dark, width=2)
            for li, line in enumerate(data):
                w_ = _line_w(line, size)
                _draw_line(d, img, line, (x0 + x1) / 2 - w_ / 2, y + size * 0.25 + li * lh + size * 0.98, size, INK)
        elif it_kind == "divider":
            d.line([(x0 + 2, y + h / 2), (x1 - 2, y + h / 2)], fill=dark, width=3)
        elif it_kind == "bigsym":
            ss = int(size * 3.2)
            img.alpha_composite(symbol(data[1], ss, shadow=True), (int((x0 + x1) / 2 - ss / 2), int(y)))


def _draw_rules_box(img, d, box, tint, mid, dark):
    ax0, top, ax1, bottom = box
    _rr(d, (ax0, top, ax1, bottom), 4, fill=_mix(PAPER, tint, 0.18), outline=RULE, width=2)
    d.rectangle([ax0 + 2, top + 2, ax1 - 2, top + 6], fill=mid)
    gsz = int(min(ax1 - ax0, bottom - top) * 0.82)
    if gsz > 20:
        gm = _globe_mask(gsz).point(lambda v: int(v * 0.07))
        img.paste(Image.new("RGB", gm.size, dark), (int((ax0 + ax1) / 2 - gsz / 2), int((top + bottom) / 2 - gsz / 2)), gm)


def _flavor_lines(text: str, fs: float, width: float):
    """Flavor is LITERAL: no symbol parsing, no paren italics.  RTL flavor is wrapped as
    plain strings and drawn bidi-aware per line."""
    if _gr._has_rtl(text):
        words = text.split(" ")
        lines, cur = [], ""
        for w in words:
            t = (cur + " " + w).strip()
            if cur and _tlen(t, "flavor", fs) > width:
                lines.append(cur)
                cur = w
            else:
                cur = t
        if cur:
            lines.append(cur)
        return [("rtl", l) for l in lines]
    chunks = _tokenize(text, base_style="f", italic_parens=False, symbols=False)
    return [("ltr", l) for l in _wrap(chunks, fs, width, role_space="f")]


def _flavor_one_line(text: str, fs: float, width: float):
    lines = _flavor_lines(text, fs, width)
    if len(lines) <= 1:
        return lines
    t = text
    closing = "”" if text.startswith("“") else ""
    words = t.split(" ")
    while len(words) > 1:
        words.pop()
        cand = " ".join(words).rstrip(",;:—-") + "…" + closing
        if len(_flavor_lines(cand, fs, width)) == 1:
            return _flavor_lines(cand, fs, width)
    return _flavor_lines(_ellipsize(t, "flavor", fs, width - 10), fs, width)


def _draw_flavor(img, d, lines, x0, x1, y, fs):
    for li, (kind, line) in enumerate(lines):
        bl = y + li * fs * 1.2 + fs * 0.95
        if kind == "rtl":
            w = _tlen(line, "flavor", fs)
            _tdraw(d, x1 - w, bl, line, "flavor", fs, (40, 40, 46))
        else:
            _draw_line(d, img, line, x0, bl, fs, (40, 40, 46))


def _fit_content(blocks, flavor, rules_w, box_h_for_art, art_hs, corner_h, allow_flavor=True):
    """Choose (art_h, size, items, flavor lines) following the agreed fit order:
    1) rules >= ~80% size (art shrinks first below 14.5 px) with full flavor (<= 4 lines);
    2) at the largest rules size that fits: shrink flavor, cut whole sentences, one line, drop;
    3) rules shrink further (to 8 px), last-resort clipping never needed for real cards."""
    MAX = 34
    cands = []
    for s in (34, 32, 30):
        cands.append((s, art_hs[0]))
    for ah in art_hs:
        cands.append((29, ah))
    for s in range(28, 25, -1):
        cands.append((s, art_hs[-1]))
    extreme = max(120, int(art_hs[-1] * 0.7)) if art_hs[-1] > 0 else 0
    for s in range(26, 15, -1):           # absurd text: the art gives up more height first
        cands.append((s, extreme))
    cache = {}

    def lay(size):
        if size not in cache:
            cache[size] = _layout_blocks(blocks, size, rules_w)
        return cache[size]

    def fits(size, ah, fl_lines, fs):
        items, th = lay(size)
        avail = box_h_for_art(ah) - 28 - corner_h(size)
        fl_h = 0.0
        if fl_lines:
            fl_h = len(fl_lines) * fs * 1.2 + (size * 0.8 if items else 0)
        return th + fl_h <= avail, items, th, fl_h, avail

    def result(size, ah, fl, fs):
        ok, items, th, fl_h, avail = fits(size, ah, fl, fs)
        return dict(size=size, art_h=ah, items=items, th=th, fl_lines=fl, fl_h=fl_h, fs=fs, avail=avail)

    flv = flavor if (flavor and allow_flavor) else ""
    if flv:
        for size, ah in cands:
            if size < int(MAX * 0.8):
                break
            fs = max(18, int(size * 0.94))
            fl = _flavor_lines(flv, fs, rules_w)
            if len(fl) <= 4 and fits(size, ah, fl, fs)[0]:
                return result(size, ah, fl, fs)
    for size, ah in cands:
        if not fits(size, ah, [], 0)[0]:
            continue
        if flv:
            fs0 = max(18, int(size * 0.94))
            for fs in range(fs0, max(17, int(size * 0.72)) - 1, -1):
                fl = _flavor_lines(flv, fs, rules_w)
                if len(fl) <= 4 and fits(size, ah, fl, fs)[0]:
                    return result(size, ah, fl, fs)
            fsm = max(17, int(size * 0.72))
            for v in _flavor_variants(flv):
                fl = _flavor_lines(v, fsm, rules_w)
                if len(fl) <= 3 and fits(size, ah, fl, fsm)[0]:
                    return result(size, ah, fl, fsm)
            fl = _flavor_one_line(flv, fsm, rules_w)
            if fits(size, ah, fl, fsm)[0]:
                return result(size, ah, fl, fsm)
        return result(size, ah, [], 0)
    return result(16, extreme, [], 0)


def _render_standard(fp: FacePlan) -> Image.Image:
    parts = fp.parts
    layout = fp.layout or "normal"
    multi = [p for p in parts if p.kind in ("split_half", "aftermath", "room")]
    is_split = len(multi) >= 2 or (layout == "split" and len(parts) >= 2)
    if is_split:
        multi = list(parts)
    main = parts[0]
    adv = [p for p in parts[1:] if p.kind in ("adventure",)]
    prep = [p for p in parts[1:] if p.kind in ("prepare",)]
    if not is_split:
        main = next((p for p in parts if p.kind == "main"), parts[0])
        if not adv and not prep and len(parts) > 1:
            if layout == "prepare":
                prep = [p for p in parts if p is not main]
            else:
                adv = [p for p in parts if p is not main]

    if is_split:
        tls = []
        for p in multi:
            if p.type_line not in tls:
                tls.append(p.type_line)
        type_line = " // ".join(tls)
        name = " // ".join(p.new_name for p in multi)
        oracle_name = " // ".join(p.oracle_name for p in multi)
        costs = [p.mana_cost for p in multi]
        syms = []
        kind = "normal"
    else:
        type_line = main.type_line or ""
        name = main.new_name
        oracle_name = main.oracle_name
        costs = [main.mana_cost] + [p.mana_cost for p in adv + prep]
        syms = _cost_syms(main.mana_cost)
        kind = _kind_of(main, layout)

    keys, accents, sch, sch2, frame, tint, dark, mid = _colors_setup(fp, type_line, [main.mana_cost] if not is_split else costs)

    # ------------------------------------------------------------- blocks
    def head(p, tag=None):
        pc = _cost_colors(p.mana_cost)
        ps = _scheme_for(pc) if pc else (sch if not is_split else _SCH["A"])
        return ("head", p.new_name, p.oracle_name, _cost_syms(p.mana_cost), p.type_line, tag, _mix(ps[1], ps[0], 0.18))

    blocks = []
    if is_split:
        texts = [p.rules_text or "" for p in multi]
        paras = [[x.strip() for x in t.split("\n") if x.strip()] for t in texts]
        shared = None
        fuse = all(ps and ps[-1].startswith("Fuse") for ps in paras) and len({ps[-1] for ps in paras}) == 1
        if fuse:
            shared = ("fuse", paras[0][-1])
            paras = [ps[:-1] for ps in paras]
        elif all(ps and ps[-1].startswith("(") for ps in paras) and len({ps[-1] for ps in paras}) == 1 \
                and any(p.kind == "room" or "Room" in (p.type_line or "") for p in multi):
            shared = ("shared", paras[0][-1])
            paras = [ps[:-1] for ps in paras]
        for i, p in enumerate(multi):
            if i:
                blocks.append(("divider",))
            tag = "AFTERMATH" if p.kind == "aftermath" or (i and any(x.startswith("Aftermath") for x in paras[i])) else None
            if p.kind == "room" or "Room" in (p.type_line or ""):
                tag = f"DOOR {i + 1}"
            blocks.append(head(p, tag))
            blocks += _parse_rules("\n".join(paras[i]), _kind_of(p, "normal"))
        if shared and shared[0] == "fuse":
            blocks.append(("fuse", _tokenize(shared[1])))
        elif shared:
            blocks.append(("divider",))
            blocks.append(_para_block(shared[1]))
    else:
        for p in adv:
            blocks.append(head(p))
            blocks += _parse_rules(p.rules_text, "normal")
            blocks.append(("divider",))
        tl = main.type_line or ""
        if "Basic" in tl and "Land" in tl and fp.produced_mana:
            blocks.append(("bigsym", fp.produced_mana[0]))
        blocks += _parse_rules(main.rules_text, kind, main)
        for p in prep:
            blocks.append(("divider",))
            blocks.append(head(p, "PREPARE"))
            blocks += _parse_rules(p.rules_text, "normal")

    pt_in_bands = kind in ("leveler", "station") and any(b[0] == "band" and b[3] for b in blocks)
    has_pt = (not is_split) and _has_pt(main) and not pt_in_bands
    has_loy = (not is_split) and main.loyalty is not None
    has_def = (not is_split) and main.defense is not None
    corner = has_pt or has_loy or has_def
    back_hint = (fp.back_hint or "").strip()
    flv = _flavor_text(fp)
    allow_flavor = kind not in ("planeswalker", "leveler", "station")

    # ------------------------------------------------------------- geometry
    img = Image.new("RGBA", (W, H), (14, 14, 16, 255))
    d = ImageDraw.Draw(img)
    B = 18
    FB = H - 40
    _frame_fill(img, (B, B, W - B, FB), keys, 22, base=frame if len(keys) == 1 else None)
    d = ImageDraw.Draw(img)
    nx0, nx1 = 36, W - 36
    ny0, ny1 = 34, 136
    ax0, ax1 = 50, W - 50
    art_top = ny1 + 9
    type_h = 50
    rules_w = (ax1 - ax0) - 40
    if is_split:
        art_hs = (360, 300, 240, 190)
    elif adv or prep:
        art_hs = (400, 350, 300, 250)
    else:
        art_hs = (468, 420, 372, 320)

    def box_h(ah):
        top = art_top + ah + 8 + type_h + 6
        return (FB - 14) - top

    def corner_h(size):
        # space kept free above the bottom edge for the corner badge / back hint (2x px)
        if has_def:
            return 50
        if has_loy:
            return 36
        if has_pt or back_hint:
            return max(26, size * 0.9)
        return 0

    ch = _fit_content(blocks, flv, rules_w, box_h, art_hs, corner_h, allow_flavor)
    art_h = ch["art_h"]
    size = ch["size"]

    # ------------------------------------------------------------- name bar
    tag = "MELD" if layout == "meld" else None
    _draw_name_bar(img, d, (nx0, ny0, nx1, ny1), name, oracle_name, syms, dark, accents, keys,
                   dfc_side=fp.dfc_side, tag=tag)

    # ------------------------------------------------------------- art
    ay0, ay1 = art_top, art_top + art_h
    d.rectangle([ax0 - 5, ay0 - 5, ax1 + 4, ay1 + 4], fill=PAPER, outline=RULE, width=2)
    src = _load_art(fp.art_path)
    art = _prepare_art(src, ax1 - ax0, art_h) if src is not None else _placeholder(ax1 - ax0, art_h, sch, name)
    img.paste(art, (ax0, ay0))
    d.rectangle([ax0, ay0, ax1 - 1, ay1 - 1], outline=(60, 60, 64), width=1)

    # ------------------------------------------------------------- type band
    ty0 = ay1 + 8
    _draw_type_band(img, d, (nx0, ty0, nx1, ty0 + type_h), type_line, fp.rarity, tint, dark, sch, sch2,
                    fp.color_indicator if (not main.mana_cost or fp.color_indicator) else None)

    # ------------------------------------------------------------- rules box
    top = ty0 + type_h + 6
    bottom = FB - 14
    _draw_rules_box(img, d, (ax0, top, ax1, bottom), tint, mid, dark)
    d = ImageDraw.Draw(img)
    items, th, fl_lines, fl_h, fs = ch["items"], ch["th"], ch["fl_lines"], ch["fl_h"], ch["fs"]
    avail = ch["avail"]
    y0 = top + 14 + max(0.0, (avail - th - fl_h) / 2)
    _draw_rules_items(img, d, items, ax0, ax1, y0, size, tint, dark, mid)
    if fl_lines:
        fy = y0 + th
        if items:
            fy += size * 0.34
            cxm = (ax0 + ax1) / 2
            d.line([(ax0 + 90, fy), (cxm - 12, fy)], fill=RULE, width=2)
            d.line([(cxm + 12, fy), (ax1 - 90, fy)], fill=RULE, width=2)
            d.polygon([(cxm, fy - 5), (cxm + 6, fy), (cxm, fy + 5), (cxm - 6, fy)], fill=RULE)
            fy += size * 0.46
        _draw_flavor(img, d, fl_lines, ax0 + 20, ax1 - 20, fy, fs)
    if back_hint:
        bh = back_hint
        line = _wrap(_tokenize("Back: " + bh, base_style="b", italic_parens=False), 22, 10_000)[0]
        maxw = (ax1 - ax0) - 40 - (160 if corner else 0)
        bsz = 22
        while bsz > 15 and _line_w(line, bsz) > maxw:
            bsz -= 1
            line = _wrap(_tokenize("Back: " + bh, base_style="b", italic_parens=False), bsz, 10_000)[0]
        _draw_line(d, img, line, ax0 + 18 if corner else ax1 - 18 - _line_w(line, bsz), bottom - 10, bsz, (125, 125, 132))

    # ------------------------------------------------------------- corner
    if has_pt:
        bw, bh = 150, 62
        _pt_box(d, (nx1 - bw, FB + 12 - bh, nx1, FB + 12), f"{main.power}/{main.toughness}", dark, tint,
                vehicle="Vehicle" in type_line or "Spacecraft" in type_line)
    elif has_loy:
        cx, cy, r = nx1 - 50, FB - 14, 48
        d.polygon(_ngon(cx + 3, cy + 4, r, 6), fill=(0, 0, 0, 110))
        d.polygon(_ngon(cx, cy, r, 6), fill=dark)
        d.polygon(_ngon(cx, cy, r - 6, 6), fill=_mix(dark, (255, 255, 255), 0.08), outline=tint, width=2)
        lab = str(main.loyalty)
        d.text((cx, cy + 2), lab, font=_font("num", 44 if len(lab) <= 2 else 32), fill=(255, 255, 255), anchor="mm")
    elif has_def:
        bw, bh = 128, 84
        bx1, by1 = nx1, FB + 12
        bx0, by0 = bx1 - bw, by1 - bh
        mer = 18
        pts = [(bx0, by1), (bx0, by0)]
        step = bw / 7
        for k in range(7):
            yy = by0 if k % 2 == 0 else by0 + mer
            pts += [(bx0 + k * step, yy), (bx0 + (k + 1) * step, yy)]
        pts += [(bx1, by0), (bx1, by1)]
        d.polygon([(x + 3, y + 4) for x, y in pts], fill=(0, 0, 0, 110))
        d.polygon(pts, fill=dark, outline=tint, width=3)
        d.text(((bx0 + bx1) / 2, by0 + mer + (bh - mer) / 2 - 4), str(main.defense), font=_font("num", 46),
               fill=(255, 255, 255), anchor="mm")

    _footer(img, d, fp, FB, nx1, corner)
    return img.convert("RGB").resize((CELL_W, CELL_H), Image.LANCZOS)


def _footer(img, d, fp, FB, nx1, corner):
    credit = fp.credit or f"Name, art & flavor: Wikipedia (CC BY-SA 4.0) · curid {fp.wg_id}"
    gx, gy = 34, FB + 20
    gm = _globe_mask(18)
    img.paste(Image.new("RGB", gm.size, (210, 210, 214)), (gx, gy - 9), gm)
    fx1 = (nx1 - 160) if corner else nx1 - 10
    _tdraw(d, gx + 26, gy + 6, _ellipsize(credit, "small", 17, fx1 - gx - 26), "small", 17, (214, 214, 218))


# ============================================================================ flip layout
def _render_flip(fp: FacePlan) -> Image.Image:
    parts = fp.parts
    top_p = next((p for p in parts if p.kind == "flip_top"), parts[0])
    bot_p = next((p for p in parts if p.kind == "flip_bottom"), parts[1] if len(parts) > 1 else parts[0])
    cost = top_p.mana_cost or bot_p.mana_cost
    keys, accents, sch, sch2, frame, tint, dark, mid = _colors_setup(fp, top_p.type_line or "", [cost])
    img = Image.new("RGBA", (W, H), (14, 14, 16, 255))
    d = ImageDraw.Draw(img)
    B = 18
    FB = H - 40
    _frame_fill(img, (B, B, W - B, FB), keys, 22, base=frame if len(keys) == 1 else None)
    d = ImageDraw.Draw(img)
    BLK = 424
    art_y0, art_y1 = 34 + BLK + 8, FB - 14 - BLK - 8 + 14
    ax0, ax1 = 50, W - 50

    def block(p: PartPlan, flip_note: bool):
        lay = Image.new("RGBA", (W, BLK + 16), (0, 0, 0, 0))
        ld = ImageDraw.Draw(lay)
        _draw_name_bar(lay, ld, (36, 0, W - 36, 102), p.new_name, p.oracle_name, _cost_syms(cost), dark,
                       accents, keys)
        _draw_type_band(lay, ld, (36, 108, W - 36, 156), p.type_line or "", fp.rarity, tint, dark, sch, sch2)
        rtop, rbot = 162, BLK
        _draw_rules_box(lay, ld, (ax0, rtop, ax1, rbot), tint, mid, dark)
        ld = ImageDraw.Draw(lay)
        blocks = _parse_rules(p.rules_text, _kind_of(p, "normal"), p)
        corner = _has_pt(p)
        ch = _fit_content(blocks, "", (ax1 - ax0) - 40 - (0 if not corner else 0), lambda ah: rbot - rtop,
                          (0,), lambda s: s * 0.9 if corner else 0, False)
        y0 = rtop + 14 + max(0.0, (ch["avail"] - ch["th"]) / 2)
        _draw_rules_items(lay, ld, ch["items"], ax0, ax1, y0, ch["size"], tint, dark, mid)
        if corner:
            _pt_box(ld, (W - 36 - 140, BLK + 14 - 56, W - 36, BLK + 14), f"{p.power}/{p.toughness}", dark, tint)
        return lay

    top_l = block(top_p, False)
    img.alpha_composite(top_l, (0, 34))
    bot_l = block(bot_p, True).rotate(180)
    img.alpha_composite(bot_l, (0, FB - 14 - BLK - 16 + 14))
    d = ImageDraw.Draw(img)
    ay0, ay1 = 34 + BLK + 26, FB - 14 - BLK - 16 + 14 - 12
    d.rectangle([ax0 - 5, ay0 - 5, ax1 + 4, ay1 + 4], fill=PAPER, outline=RULE, width=2)
    src = _load_art(fp.art_path)
    art = _prepare_art(src, ax1 - ax0, ay1 - ay0) if src is not None else _placeholder(ax1 - ax0, ay1 - ay0, sch, top_p.new_name)
    img.paste(art, (ax0, ay0))
    d.rectangle([ax0, ay0, ax1 - 1, ay1 - 1], outline=(60, 60, 64), width=1)
    _footer(img, d, fp, FB, W - 36, False)
    return img.convert("RGB").resize((CELL_W, CELL_H), Image.LANCZOS)


__all__ = ["render_face", "RENDER_VERSION", "symbol", "CELL_W", "CELL_H"]
