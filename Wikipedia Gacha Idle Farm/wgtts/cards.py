"""CardView + normalize(): turn a raw backup card record into display-ready data.

The cutting rules are a port of wikigacha.com's own text helpers (webpack module
2992 in chunk 5933: flavor = SL, abstract = YD), so cards read like the site's.
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass

RARITIES = ("C", "UC", "R", "SR", "SSR", "UR", "LR")
RARITY_NAMES = {"C": "Common", "UC": "Uncommon", "R": "Rare", "SR": "Super Rare",
                "SSR": "Super Special Rare", "UR": "Ultra Rare", "LR": "Legend Rare"}
RARITY_COLOURS = {  # code: (main, light, accent)
    "C": ("#c8bda8", "#f5ead5", "#9aa4b8"), "UC": ("#b8cce8", "#e5efff", "#7d9bc1"),
    "R": ("#67f7ad", "#b6ffe4", "#2dd4bf"), "SR": ("#6dbbff", "#bef2ff", "#8b8dff"),
    "SSR": ("#ff696e", "#ffd6ac", "#ff3987"), "UR": ("#ffd45e", "#fff4c1", "#ff8b35"),
    "LR": ("#dc9cff", "#ffe9a3", "#8ca7ff"),
}
MAJOR_LABELS = {"person": "People", "place": "Places", "organization": "Organizations", "work": "Works",
                "fiction": "Fiction", "biology": "Biology", "event": "Events", "thing": "Things",
                "concept": "Concepts", "time": "Time", "meta": "Meta"}
MINOR_LABELS = {"actor": "Actor", "singer": "Singer", "musician": "Musician", "politician": "Politician",
                "writer": "Writer", "scientist": "Scientist", "city": "City", "river": "River",
                "mountain": "Mountain", "bridge": "Bridge", "railway_station": "Railway Station",
                "metro_station": "Metro Station", "school": "School", "university": "University",
                "business": "Business", "government_agency": "Government Agency", "nonprofit": "Nonprofit",
                "album": "Album", "single": "Single", "song": "Song", "manga": "Manga", "anime": "Anime",
                "video_game": "Video Game", "theorem": "Theorem", "disease": "Disease", "taxon": "Taxon",
                "disambiguation": "Disambiguation", "list": "List"}
WIKI_HOST = {"jp": "ja"}  # store lang -> Wikipedia subdomain
CJK_LANGS = ("jp", "zh")
NO_DESCRIPTION = "No description available."


@dataclass(frozen=True)
class CardView:
    id: int                 # wiki page id
    lang: str               # 'en', 'es', 'fr', 'pt', 'zh', 'jp'
    title: str
    rarity: str             # 'C','UC','R','SR','SSR','UR','LR'
    flavor: str | None      # cleaned flavor_text, None if missing/masked
    abstract: str           # cleaned, cut abstract (never empty)
    atk: int                # true_attack
    def_: int               # true_defense
    quality: float          # quality_score
    category: str           # "People / Scientist", may be ""
    major: str              # raw major_category code
    count: int              # copies owned
    favorite: bool
    image_masked: bool
    url: str                # https://{lang}.wikipedia.org/?curid={id}


# --------------------------------------------------------------------------- site text helpers
_WS = re.compile(r"\s+")
_TRAIL_PUNCT = re.compile(r"[,\-–—:;]+$")
_TRAIL_DOTS = re.compile(r"\.{3,}$")
_ELLIPSIS = re.compile(r"…+")
_DASH_DOTS = re.compile(r"\s*[—-]\s*\.\.\.$")
_STOP = r"(?:of|the|a|an|to|in|on|at|for|with|by|from|as|and|or|but|into|onto|over|under|about|through)"
_STOP_DOTS = re.compile(r"\b" + _STOP + r"\s*\.\.\.$", re.I)
_ATTR_DOTS = re.compile(r"""\s+[—–-]\s+[A-Z][A-Za-z'".,()/-]{0,28}\.{3}$""")
_MANY_DOTS = re.compile(r"\.{4,}")
_ATTR_WORDS = re.compile(r"\b(?:Chronicler|Observatory|Archivist|Quartermaster|Chronicle|Compass|Journal|Dawn)\b", re.I)
_CAP_PHRASE = re.compile(r"""^[A-Z][A-Za-z'".,()/-]*(?:\s+[A-Z][A-Za-z'".,()/-]*){1,8}(?:\s*\.\.\.)?$""")
_CAP_WORD = re.compile(r"""^[A-Z][A-Za-z'".,()/-]*$""")
_TRAIL_STOP = re.compile(r"\b" + _STOP + r"\s*$", re.I)
_SENT_END = (".", "!", "?", "。", "！", "？")


def _collapse(s: str) -> str:
    return _WS.sub(" ", s).strip()


def _tidy_tail(s: str) -> str:
    """Site helper `f`: normalise ellipses, drop dangling punctuation/stop words."""
    a = s.strip()
    if not a:
        return a
    prev = None
    while a != prev:
        prev = a
        a = _ELLIPSIS.sub("...", a)
        a = _MANY_DOTS.sub("...", a).strip()
        a = _TRAIL_DOTS.sub("", a).strip()
        a = _TRAIL_PUNCT.sub("", a).strip()
        a = _TRAIL_STOP.sub("", a).strip()
        a = _ATTR_DOTS.sub("", a).strip()
    return a


def cut_text(e: str, limit: int, prefer_sentence_end: bool = True, min_sentence_ratio: float = 0.58) -> str:
    """Site helper `g`: cut to <= limit chars, preferring a sentence end, else a
    word boundary + '...'."""
    if len(e) <= limit:
        return e
    if limit <= 3:
        return e[:max(0, limit)]
    r = e[:limit - 3]
    o, sentence = "", False
    if prefer_sentence_end:
        idx = max(r.rfind(ch) for ch in _SENT_END)
        if idx >= math.floor((limit - 3) * min_sentence_ratio):
            o, sentence = r[:idx + 1].strip(), True
    if not o:
        sp = r.rfind(" ")
        o = r[:sp] if sp >= 24 else r
    o = _tidy_tail(o) or r.rstrip()
    if sentence and o.endswith(_SENT_END):
        return o
    s = _MANY_DOTS.sub("...", o + "...")
    s = _DASH_DOTS.sub("...", s)
    return _STOP_DOTS.sub("...", s)


def _split_attribution(e: str):
    best, sep = -1, ""
    for t in (" — ", " – ", " - ", "— ", " –", " —", "—", "–"):
        i = e.rfind(t)
        while i > 0 and t in ("—", "–") and e[i - 1:i].isdigit() and e[i + 1:i + 2].isdigit():
            i = e.rfind(t, 0, i)          # "1453–1922" is a range, not "— Attribution"
        if i > best:
            best, sep = i, t
    if best <= 0:
        return None
    head, tail = e[:best].strip(), e[best + len(sep):].strip()
    return (head, tail) if head and tail else None


def _looks_like_attribution(tail: str) -> bool:
    a = tail.strip()
    if len(a) < 8 or len(a) > 72 or a.endswith(("!", "?")) or ":" in a:
        return False
    words = a.split()
    if len(words) < 2 or len(words) > 10:
        return False
    alpha = [w for w in words if re.search(r"[A-Za-z]", w)]
    return bool(alpha) and sum(1 for w in alpha if _CAP_WORD.match(w)) / len(alpha) >= 0.7


def strip_attribution(e: str) -> str:
    parts = _split_attribution(e)
    if not parts:
        return e
    head, tail = parts
    short = len(tail) <= 80
    if (_looks_like_attribution(tail) or _ATTR_WORDS.search(tail) or (_CAP_PHRASE.match(tail) and short)
            or (tail.endswith("...") and short and len(tail.split()) <= 6)):
        return head
    return e


def clean_flavor(text, max_chars: int = 120) -> str:
    """Site helper `SL` (flavor text)."""
    if not text or not isinstance(text, str):
        return ""
    o = _collapse(text)
    if (o.startswith('"') and o.endswith('"') and len(o) >= 2) or (o.startswith("“") and o.endswith("”")):
        o = o[1:-1].strip()
    o = strip_attribution(o)
    return cut_text(_tidy_tail(o), max_chars, True, 0.62)


# Template-removal clutter in abstracts, e.g. "Qianlong (; Manchu:; Möllendorff:; 25 Sept…)".
_EMPTY_LABEL = re.compile(r"(?<=[(;,])\s*[^\s();,:][^();,:]{0,40}:\s*(?=[;,)])")
_PAREN_LEAD = re.compile(r"\(\s*[;,]+\s*")
_PAREN_TRAIL = re.compile(r"\s*[;,]+\s*\)")
_EMPTY_PARENS = re.compile(r"\s*[(\[]\s*[)\]]")
_DOUBLE_SEP = re.compile(r"\s*([;,])(?:\s*[;,])+")
# a space before punctuation is clutter, except before a dot that starts a word
# (".NET", ".com") or, in French, before : ; ! ? (typographic spaces)
_SPACE_BEFORE = re.compile(r"\s+([,;:!?)]|\.(?![^\W\d_]))")
_SPACE_BEFORE_FR = re.compile(r"\s+([,)]|\.(?![^\W\d_]))")
_LEAD_PUNCT = re.compile(r"^[\s,;:)\]]+")


def tidy_abstract(text: str, lang: str | None = None) -> str:
    space_before = _SPACE_BEFORE_FR if (lang or "").lower() == "fr" else _SPACE_BEFORE
    s = _collapse(text)
    prev = None
    while s != prev:
        prev = s
        s = _EMPTY_LABEL.sub("", s)
        s = _PAREN_LEAD.sub("(", s)
        s = _PAREN_TRAIL.sub(")", s)
        s = _EMPTY_PARENS.sub("", s)
        s = _DOUBLE_SEP.sub(r"\1", s)
        s = space_before.sub(r"\1", s)
        s = s.replace("( ", "(")
        s = _LEAD_PUNCT.sub("", s)
    return s.strip()


def clean_abstract(text, max_chars: int = 420, lang: str | None = None) -> str:
    """Site helper `YD` (abstract), plus clutter tidying."""
    if not text or not isinstance(text, str):
        return ""
    r = tidy_abstract(text, lang)
    r = _STOP_DOTS.sub("...", _DASH_DOTS.sub("...", r))
    r = _tidy_tail(r)
    return r if len(r) <= max_chars else cut_text(r, max_chars, True, 0.55)


# --------------------------------------------------------------------------- categories
def minor_label(minor) -> str:
    if not minor or not isinstance(minor, str):
        return ""
    m = minor.strip()
    return MINOR_LABELS.get(m) or " ".join(w[:1].upper() + w[1:] for w in m.replace("_", " ").split())


def category_label(major, minor) -> str:
    maj = major.strip() if isinstance(major, str) else ""
    mn = minor_label(minor)
    if not maj and not mn:
        return ""
    ml = MAJOR_LABELS.get(maj, "Other")
    return ml if not mn or mn.lower() == ml.lower() else f"{ml} / {mn}"


# --------------------------------------------------------------------------- normalize
def _masked(record: dict, *parts: str) -> bool:
    cm = record.get("content_mask")
    if not isinstance(cm, dict):
        return False
    return any(isinstance(cm.get(p), dict) and cm[p].get("is_masked") is True for p in parts)


def _int(v, default=0) -> int:
    try:
        if isinstance(v, bool):
            return default
        f = float(v)
        return int(f) if math.isfinite(f) else default
    except (TypeError, ValueError):
        return default


def _float(v, default=0.0) -> float:
    try:
        f = float(v)
        return f if math.isfinite(f) else default
    except (TypeError, ValueError):
        return default


def wiki_url(card_id: int, lang: str) -> str:
    return f"https://{WIKI_HOST.get(lang, lang)}.wikipedia.org/?curid={card_id}"


def normalize(record: dict, lang: str) -> CardView:
    """Raw backup record (one item of cards_<lang>) -> CardView.  Raises ValueError
    if the record has no usable id."""
    cid = record.get("id")
    if isinstance(cid, bool) or not isinstance(cid, (int, float, str)):
        raise ValueError(f"card record without id: {str(record)[:80]}")
    cid = _int(cid, -1)
    if cid < 0:
        raise ValueError(f"card record with bad id {record.get('id')!r}")
    cjk = lang in CJK_LANGS
    title = _collapse(record.get("title") or "") if isinstance(record.get("title"), str) else ""
    rarity = str(record.get("rarity_rank") or "C").strip().upper()
    if rarity not in RARITIES:
        rarity = "C"
    flavor = None
    if not _masked(record, "flavor_text", "card"):
        flavor = clean_flavor(record.get("flavor_text"), 96 if cjk else 120) or None
    limit = (128 if cjk else 190) if flavor else (205 if cjk else 300)
    abstract = clean_abstract(record.get("abstract"), limit, lang) or NO_DESCRIPTION
    major = record.get("major_category") if isinstance(record.get("major_category"), str) else ""
    return CardView(
        id=cid, lang=lang, title=title or f"Article {cid}", rarity=rarity, flavor=flavor,
        abstract=abstract, atk=_int(record.get("true_attack")), def_=_int(record.get("true_defense")),
        quality=round(_float(record.get("quality_score")), 4),
        category=category_label(major, record.get("minor_category")), major=major,
        count=max(1, _int(record.get("count"), 1)), favorite=record.get("is_favorite") is True,
        image_masked=_masked(record, "image", "card"), url=wiki_url(cid, lang))


def art_source(record: dict) -> tuple[str, str]:
    """(image_path, image_url) from a raw record, '' when absent."""
    p = record.get("image_path")
    u = record.get("image_url")
    return (p.strip() if isinstance(p, str) else "", u.strip() if isinstance(u, str) else "")


# --------------------------------------------------------------------------- TTS description
def tts_description(card: CardView, max_len: int = 450, colour: bool = True) -> str:
    """The plain-text Description baked into each skinned card (BBCode-coloured rarity line)."""
    host = card.url.split("://", 1)[-1]
    rline = f"[{card.rarity}] {RARITY_NAMES[card.rarity]}"
    if colour:
        rline = f"[{RARITY_COLOURS[card.rarity][0].lstrip('#')}]{rline}[-]"
    if card.category:
        rline += f" · {card.category}"
    stats = f"ATK {card.atk:,} · DEF {card.def_:,} · QUAL {card.quality:.1f}"
    credit = f"Text: Wikipedia, CC BY-SA 4.0 · {host}"
    flavor = f"\"{card.flavor}\"" if card.flavor else None
    fixed = [rline] + ([flavor] if flavor else []) + [stats, credit]
    budget = max_len - sum(len(x) + 1 for x in fixed)
    abstract = card.abstract if len(card.abstract) <= budget else cut_text(card.abstract, max(budget, 40), True, 0.55)
    lines = [rline] + ([flavor] if flavor else []) + [abstract, stats, credit]
    return "\n".join(lines)
