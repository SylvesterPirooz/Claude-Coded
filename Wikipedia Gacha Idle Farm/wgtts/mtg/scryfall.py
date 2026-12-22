"""Identify the Magic: The Gathering cards inside Tabletop Simulator objects and fetch their
Oracle (mechanics) data from Scryfall.

Port of the tested research prototype (.wgtts-dev/mtg-research/scry.py, 52/52) with hardening:
atomic cache writes, per-endpoint throttling (collection/named/search 2 req/s, others 10 req/s),
429 / Retry-After handling with a bounded number of retries, bisection of a batch Scryfall
rejects with HTTP 400, shorter expiry for cached misses, an offline mode and an in-memory
`StaticScryfall` for tests.  Standard library only.

    from wgtts.mtg.scryfall import Scryfall, identify_state, faces
    sf = Scryfall()                               # cache: .wgtts-cache/scryfall/, 7-day expiry
    ident = identify_state(state_desc)            # model.StateDesc -> Ident | None
    cards = sf.lookup_many([ident, ...])          # {ident.key: card dict | None}
    for f in faces(cards[ident.key]): ...

Identification order for one TTS card state:
  1. a Scryfall card UUID in the FaceURL (then BackURL) - cards.scryfall.io, c1.scryfall.com,
     img.scryfall.com new style, api.scryfall.com/cards/<uuid>.  The FaceURL also tells which
     face shows (/front/ or /back/).  Sprite-sheet URLs (NumWidth*NumHeight > 1) are ignored.
  2. legacy img.scryfall.com/cards/<size>/<lang>/<set>/<num>.jpg and api.../cards/<set>/<num>
     -> set+collector_number; multiverse / Gatherer URLs -> multiverse_id; named?exact= -> name
  3. a UUID in Memo (Amuzet / Omes importers store the oracle_id there), then GMNotes and
     custom fields such as commander2tts's C2TTSData (tried as id, then oracle_id)
  4. the card name parsed from the Nickname (BBCode stripped, first line, CMC/type/set
     decorations removed), with a set code / collector number if one was present.
"""
from __future__ import annotations

import difflib
import hashlib
import json
import os
import re
import tempfile
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Iterable, Optional

try:                                   # package context
    from .. import CACHE_DIR as _CACHE_DIR, USER_AGENT as _UA, WGTTSError as _BaseError
except ImportError:                    # pragma: no cover - loaded stand-alone
    _CACHE_DIR = Path(".wgtts-cache")
    _UA = "WikiGachaTTS/0.1 (personal hobby tool)"

    class _BaseError(Exception):
        pass

API = "https://api.scryfall.com"
HEADERS = {"User-Agent": _UA, "Accept": "application/json"}
DEFAULT_CACHE_DIR = Path(_CACHE_DIR) / "scryfall"
# Scryfall limits (docs/api/rate-limits, Dec 2026):
#   /cards/search, /cards/named, /cards/random, /cards/collection: 2/s (500 ms)
#   everything else: 10/s (100 ms).  *.scryfall.io file hosts: unlimited.
SLOW_ENDPOINTS = ("/cards/collection", "/cards/named", "/cards/search", "/cards/random")
SLOW_GAP, FAST_GAP = 0.5, 0.1
CACHE_TTL = 7 * 24 * 3600          # Scryfall asks for >= 24 h caching; gameplay data changes rarely
MISS_TTL = 24 * 3600               # a cached "not found" expires sooner
COLLECTION_MAX = 75                # /cards/collection hard limit per request
MAX_429_RETRIES = 3

UUID = r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"
UUID_RE = re.compile(UUID, re.I)

# Layouts whose faces carry their own image (TTS: one state per face).
TWO_IMAGE_LAYOUTS = frozenset({"transform", "modal_dfc", "double_faced_token", "art_series",
                               "reversible_card", "battle"})
# Layouts drawn as several named parts on ONE image.
ONE_IMAGE_MULTI_LAYOUTS = frozenset({"split", "flip", "adventure", "prepare"})


class ScryfallError(_BaseError):
    """Scryfall could not be reached or answered with an unexpected error."""


# ---------------------------------------------------------------- URL parsing
_SCRY_HOST = re.compile(r"^https?://([a-z0-9-]+\.)*scryfall\.(com|io)/", re.I)
_LEGACY_IMG = re.compile(
    r"img\.scryfall\.com/cards/[a-z_]+/(?P<lang>[a-z]{2,3})/(?P<set>[a-z0-9]{2,6})/"
    r"(?P<num>[^/?#.]+(?:%E2%98%85|★)?)(?:[a-z]?)\.(?:jpg|png)", re.I)
_API_SETNUM = re.compile(
    r"api\.scryfall\.com/cards/(?P<set>[a-z0-9]{2,6})/(?P<num>[0-9a-z★%-]+?)(?:/(?P<lang>[a-z]{2,3}))?(?:[?#]|$)", re.I)
_API_MULTI = re.compile(r"api\.scryfall\.com/cards/multiverse/(?P<n>\d+)", re.I)
_GATHERER = re.compile(r"gatherer\.wizards\.com/.*multiverseid=(?P<n>\d+)", re.I)
_API_NAMED = re.compile(r"api\.scryfall\.com/cards/named\?(?P<q>[^#]+)", re.I)
_CARD_BACKS = re.compile(r"backs\.scryfall\.io/", re.I)  # generic card back, not a card
_API_RESERVED = ("named", "search", "random", "autocomplete", "collection", "multiverse", "mtgo",
                 "arena", "tcgplayer", "cardmarket")

# Ident sources considered "strong" (a machine identifier, not a guessed name).
STRONG_SOURCES = frozenset({"url-uuid", "url-legacy", "url-api-setnum", "url-multiverse",
                            "url-gatherer", "memo-oracle", "C2TTSData-id", "GMNotes-id",
                            "C2TTSData-uuid", "GMNotes-uuid", "Memo-uuid"})
_RANK = {"url-uuid": 0, "url-legacy": 1, "url-api-setnum": 1, "url-multiverse": 1, "url-gatherer": 1,
         "memo-oracle": 2, "C2TTSData-id": 2, "GMNotes-id": 2}


@dataclass
class Ident:
    """One way of asking Scryfall for a card.  `ids` is a list of /cards/collection
    identifiers tried in order (first hit wins); `name` is kept for the fuzzy fallback.
    `face_hint` is 'front'/'back' when an image URL said which face the state shows;
    `parsed_name` is the name read from the Nickname (used to pick the face)."""
    key: str
    ids: list = field(default_factory=list)
    name: Optional[str] = None
    source: str = ""
    face_hint: Optional[str] = None
    parsed_name: Optional[str] = None

    @property
    def strong(self) -> bool:
        return self.source in STRONG_SOURCES

    def __repr__(self):
        return f"Ident({self.key!r}, src={self.source})"


def ident_from_url(url: Optional[str]) -> Optional[Ident]:
    if not url or not isinstance(url, str):
        return None
    u = url.strip()
    if _CARD_BACKS.search(u):
        return None
    if _SCRY_HOST.match(u):
        m = UUID_RE.search(u)
        if m:
            uid = m.group(0).lower()
            face = "back" if "/back/" in u else ("front" if "/front/" in u else None)
            return Ident(f"id:{uid}", [{"id": uid}], source="url-uuid", face_hint=face)
        m = _LEGACY_IMG.search(u)
        if m:
            s, n = m.group("set").lower(), urllib.parse.unquote(m.group("num"))
            return Ident(f"setnum:{s}/{n}", [{"set": s, "collector_number": n}], source="url-legacy")
        m = _API_MULTI.search(u)
        if m:
            n = int(m.group("n"))
            return Ident(f"mv:{n}", [{"multiverse_id": n}], source="url-multiverse")
        m = _API_NAMED.search(u)
        if m:
            q = urllib.parse.parse_qs(m.group("q"))
            nm = (q.get("exact") or q.get("fuzzy") or [None])[0]
            if nm:
                return name_ident(nm, (q.get("set") or [None])[0], source="url-named")
        m = _API_SETNUM.search(u)
        if m and m.group("set").lower() not in _API_RESERVED:
            s, n = m.group("set").lower(), urllib.parse.unquote(m.group("num"))
            return Ident(f"setnum:{s}/{n}", [{"set": s, "collector_number": n}], source="url-api-setnum")
    m = _GATHERER.search(u)
    if m:
        n = int(m.group("n"))
        return Ident(f"mv:{n}", [{"multiverse_id": n}], source="url-gatherer")
    return None


# ----------------------------------------------------------- Nickname parsing
_BBCODE = re.compile(r"\[(?:/?[biusx]|/?sub|/?sup|-|[0-9a-f]{6}|[0-9a-f]{8})\]", re.I)
_TRAIL_CMC = re.compile(r"\s*(?:[-–—|]\s*)?(?:CMC\s*\d+(?:\.\d+)?|\d+(?:\.\d+)?\s*CMC)(?:\s*DFC)?\s*$", re.I)
_TRAIL_DFC = re.compile(r"\s+DFC\s*$")
_LEAD_QTY = re.compile(r"^\s*(?:\d{1,2}\s*[xX]?\s+|\d+\s*[xX]\s+)(?=\S)")   # not "1996 World Champion"
_TRAIL_QTY = re.compile(r"\s+[xX]\s*\d+\s*$")
_TRAIL_SETNUM = re.compile(r"\s+\((?P<set>[A-Za-z0-9]{2,6})\)(?:\s+(?P<num>[0-9A-Za-z★-]+))?(?:\s+\*[A-Z]\*)?\s*$")
_TRAIL_BRACKET = re.compile(r"\s*\[(?P<set>[A-Za-z0-9]{2,6})(?::(?P<num>[0-9A-Za-z★-]+))?\]\s*$")
TYPE_WORDS = ("Legendary", "Basic", "Snow", "World", "Token", "Artifact", "Creature", "Enchantment",
              "Instant", "Land", "Planeswalker", "Sorcery", "Battle", "Kindred", "Tribal", "Conspiracy",
              "Dungeon", "Emblem", "Phenomenon", "Plane", "Scheme", "Vanguard", "Ongoing", "Elite", "Host")
_TRAIL_TYPELINE = re.compile(
    r"\s+(?:(?:" + "|".join(TYPE_WORDS) + r")\s+)*(?:" + "|".join(TYPE_WORDS) + r")(?:\s+[—–-]\s+.*)?$")
_TYPE_WORD_RE = re.compile(r"\b(?:" + "|".join(TYPE_WORDS) + r")\b")
_CMC_RE = re.compile(r"\bCMC\s*\d|\d\s*CMC\b", re.I)


def strip_bbcode(s: str) -> str:
    return _BBCODE.sub("", s or "")


def parse_nickname(nick: Optional[str]) -> tuple[Optional[str], Optional[str], Optional[str]]:
    """-> (name, set_code, collector_number) parsed from a TTS Nickname."""
    if not nick or not isinstance(nick, str):
        return None, None, None
    s = _BBCODE.sub("", nick).replace("\r", "")
    line = next((ln.strip() for ln in s.split("\n") if ln.strip()), "")
    if not line:
        return None, None, None
    set_code = num = None
    for _ in range(3):  # decorations can be stacked
        before = line
        line = _TRAIL_CMC.sub("", line)
        line = _TRAIL_DFC.sub("", line)
        m = _TRAIL_SETNUM.search(line) or _TRAIL_BRACKET.search(line)
        if m:
            set_code = m.group("set").lower()
            num = m.group("num")
            line = line[:m.start()]
        line = _TRAIL_QTY.sub("", line)
        line = _LEAD_QTY.sub("", line)
        line = line.strip().strip('"').strip()
        if line == before:
            break
    # strip a type line glued onto the name only when it looks like one ("Name Creature — Elf");
    # keep names such as "Elite Vanguard" / "Basic Conjuration".
    m = _TRAIL_TYPELINE.search(line)
    if m and ("—" in m.group(0) or "–" in m.group(0)) and m.start() > 0:
        line = line[:m.start()].strip()
    # normalise split separators: "A/B", "A // B", "A//B"
    if "/" in line and re.search(r"\S\s*//?\s*\S", line):
        line = re.sub(r"\s*/{1,2}\s*", " // ", line)
    return (line or None), set_code, num


def nickname_looks_mtg(nick: Optional[str]) -> bool:
    """True when a Nickname has an importer-style shape: a second line with a type word or a
    'CMC' decoration (Amuzet, Omes, mtgfail, tts-deckconverter, archiTop)."""
    if not nick or not isinstance(nick, str):
        return False
    s = _BBCODE.sub("", nick)
    lines = [ln.strip() for ln in s.replace("\r", "").split("\n") if ln.strip()]
    if _CMC_RE.search(s):
        return True
    return len(lines) >= 2 and any(_TYPE_WORD_RE.search(ln) for ln in lines[1:])


def name_ident(name: str, set_code: Optional[str] = None, num: Optional[str] = None,
               source="nickname") -> Ident:
    # /cards/collection 'name' matches a single FACE name ("Fire", "Insectile Aberration") but
    # NOT the combined "Fire // Ice" (verified Dec 2026): multi-face names use the front face.
    qname = name.split(" // ")[0].strip() if " // " in name else name
    ids = []
    if set_code and num:
        ids.append({"set": set_code, "collector_number": str(num)})
    if set_code:
        ids.append({"name": qname, "set": set_code})
    ids.append({"name": qname})
    key = "name:" + name.lower() + (f"@{set_code}" if set_code else "") + (f"#{num}" if set_code and num else "")
    return Ident(key, ids, name=name, source=source, parsed_name=name)


def identify(card_data: dict, *, use_urls: bool = True) -> Optional[Ident]:
    """Identify a single TTS card *state* given as TTS save JSON (ignores its States)."""
    cds = card_data.get("CustomDeck") or {}
    name, set_code, num = parse_nickname(card_data.get("Nickname"))
    it = _identify_inner(card_data, cds, name, set_code, num, use_urls)
    if it is not None and it.parsed_name is None:
        it.parsed_name = name
    return it


def _identify_inner(card_data, cds, name, set_code, num, use_urls) -> Optional[Ident]:
    if use_urls:
        for d in cds.values():           # 1-2. image URLs (FaceURL first)
            if not isinstance(d, dict):
                continue
            if int(d.get("NumWidth") or 1) * int(d.get("NumHeight") or 1) > 1:
                continue                 # a sprite sheet holds many cards: its URL is no id
            for k in ("FaceURL", "BackURL"):
                it = ident_from_url(d.get(k))
                if it:
                    if k == "BackURL":
                        it.face_hint = None      # the back image is not what this state shows
                    return it
    # 3. UUIDs in Memo / GMNotes / custom importer fields
    memo = card_data.get("Memo")
    if isinstance(memo, str) and UUID_RE.fullmatch(memo.strip()):
        u = memo.strip().lower()
        return Ident(f"oracle:{u}", [{"oracle_id": u}, {"id": u}], source="memo-oracle")
    for fld in ("GMNotes", "C2TTSData", "Memo"):
        v = card_data.get(fld)
        if isinstance(v, str) and v.strip().startswith("{"):
            try:
                v = json.loads(v)
            except ValueError:
                pass
        if isinstance(v, dict):  # commander2tts keeps {"id": <scryfall id>, "name": ...}
            if isinstance(v.get("id"), str) and UUID_RE.fullmatch(v["id"].strip()):
                u = v["id"].strip().lower()
                return Ident(f"id:{u}", [{"id": u}], source=f"{fld}-id")
            v = json.dumps(v)
        if isinstance(v, str):
            m = UUID_RE.search(v)
            if m:
                u = m.group(0).lower()
                return Ident(f"uuid:{u}", [{"id": u}, {"oracle_id": u}], source=f"{fld}-uuid")
    # 4. Nickname
    if name:
        return name_ident(name, set_code, num)
    return None


def state_to_tts(sd) -> dict:
    """model.StateDesc -> the TTS-JSON-shaped dict `identify` understands."""
    d = {
        "Nickname": sd.nickname or "",
        "Description": sd.description or "",
        "Memo": sd.memo or "",
        "GMNotes": sd.gm_notes or "",
        "CustomDeck": {"1": {"FaceURL": sd.face_url or "", "BackURL": sd.back_url or "",
                             "NumWidth": sd.sheet_w or 1, "NumHeight": sd.sheet_h or 1,
                             "UniqueBack": bool(sd.unique_back), "Type": sd.card_type or 0}},
    }
    for k, v in (sd.extra or {}).items():
        d.setdefault(k, v)
    return d


def identify_state(sd) -> Optional[Ident]:
    """Identify one model.StateDesc."""
    return identify(state_to_tts(sd))


def identify_card_object(card: dict) -> Optional[Ident]:
    """Identify a TTS card JSON including all its States (it may be showing its back face).
    Prefers machine identifiers, then URLs pointing at a front face."""
    states = [card] + [s for _, s in sorted((card.get("States") or {}).items(), key=lambda kv: int(kv[0]))]
    found = [i for i in (identify(s) for s in states) if i]
    if not found:
        return None
    found.sort(key=lambda i: (_RANK.get(i.source, 3), 0 if i.face_hint != "back" else 1))
    return found[0]


def iter_cards(obj: dict):
    """Yield every Card object inside a TTS object (Deck, Card, Bag ...)."""
    if obj.get("Name") in ("Card", "CardCustom"):
        yield obj
    for c in obj.get("ContainedObjects") or []:
        yield from iter_cards(c)


# ------------------------------------------------------------------- matching
def norm_name(s: Optional[str]) -> str:
    """Accent/case/punctuation-insensitive form used to compare card names."""
    s = unicodedata.normalize("NFKD", s or "")
    s = "".join(ch for ch in s if not unicodedata.combining(ch)).lower()
    return re.sub(r"[^a-z0-9/]", "", s.replace("æ", "ae"))


def card_names(card: dict) -> set:
    names = {norm_name(card.get("name"))} | {norm_name(f.get("name")) for f in card.get("card_faces") or []}
    names |= {norm_name(card.get("printed_name")), norm_name(card.get("flavor_name"))}
    for f in card.get("card_faces") or []:
        names |= {norm_name(f.get("printed_name")), norm_name(f.get("flavor_name"))}
    names.discard("")
    return names


def _name_set(names) -> frozenset:
    out = set()
    for n in names or ():
        for part in [n] + (n.split(" // ") if " // " in n else []):
            k = norm_name(part)
            if k:
                out.add(k)
    return frozenset(out)


def fuzzy_close(query: Optional[str], card: Optional[dict]) -> bool:
    """Is a fuzzy /cards/named hit really the card that was asked for (a typo or punctuation
    variant), and not a different card whose name merely contains or resembles it?
    "Lightnig Bolt" -> Lightning Bolt: yes.  "Serra Angel Reborn" -> Serra Angel: no."""
    if not card:
        return False
    q = norm_name(query)
    if not q:
        return False
    names = card_names(card)
    for n in list(names):
        names |= set(x for x in n.split("//") if x)
    if q in names:
        return True
    for n in names:
        if abs(len(n) - len(q)) <= 2 and difflib.SequenceMatcher(None, q, n).ratio() >= 0.9:
            return True
    return False


def matches(ident: dict, card: dict) -> bool:
    """Does a /cards/collection identifier describe this card?"""
    if not isinstance(card, dict):
        return False
    if "id" in ident:
        return card.get("id") == ident["id"]
    if "oracle_id" in ident:
        return ident["oracle_id"] in {card.get("oracle_id")} | {f.get("oracle_id") for f in card.get("card_faces") or []}
    if "multiverse_id" in ident:
        return ident["multiverse_id"] in (card.get("multiverse_ids") or [])
    if "mtgo_id" in ident:
        return ident["mtgo_id"] == card.get("mtgo_id")
    if "illustration_id" in ident:
        return ident["illustration_id"] in {card.get("illustration_id")} | {f.get("illustration_id") for f in card.get("card_faces") or []}
    ok = True
    if "set" in ident:
        ok &= (card.get("set") or "").lower() == ident["set"].lower()
    if "collector_number" in ident:
        ok &= (card.get("collector_number") or "").lower() == str(ident["collector_number"]).lower()
    if "name" in ident:
        ok &= norm_name(ident["name"]) in card_names(card)
    return ok


def _valid_identifier(ident: dict) -> bool:
    """Reject shapes Scryfall would answer with HTTP 400 for the whole batch."""
    if not isinstance(ident, dict) or not ident:
        return False
    for k, v in ident.items():
        if k in ("id", "oracle_id", "illustration_id"):
            if not (isinstance(v, str) and UUID_RE.fullmatch(v)):
                return False
        elif k in ("multiverse_id", "mtgo_id"):
            if not isinstance(v, int) or isinstance(v, bool):
                return False
        elif k in ("set", "collector_number", "name"):
            if not isinstance(v, str) or not v.strip() or len(v) > 200:
                return False
        else:
            return False
    return True


# ------------------------------------------------------------------- client
class Scryfall:
    """Cached, rate-limited Scryfall client.

    Scryfall(cache_dir=None, ttl=CACHE_TTL, verbose=False, offline=False, miss_ttl=MISS_TTL,
             sleep=time.sleep, log=print)
      cache_dir  default .wgtts-cache/scryfall/ (cards/<id>.json + index.json)
      offline    never touch the network; answers come from the cache only (misses -> None)
      calls      number of HTTP requests made by this instance
    """

    def __init__(self, cache_dir=None, ttl: int = CACHE_TTL, verbose: bool = False,
                 offline: bool = False, miss_ttl: int = MISS_TTL, sleep: Callable = time.sleep,
                 log: Callable = print):
        self.dir = str(cache_dir or DEFAULT_CACHE_DIR)
        os.makedirs(os.path.join(self.dir, "cards"), exist_ok=True)
        self.ttl = ttl
        self.miss_ttl = min(miss_ttl, ttl)
        self.verbose = verbose
        self.offline = offline
        self._sleep = sleep
        self._log = log
        self._last: dict = {}        # bucket -> monotonic time of last call
        self.calls = 0
        self._dirty = False
        self.idx_path = os.path.join(self.dir, "index.json")
        try:
            with open(self.idx_path, encoding="utf-8") as f:
                idx = json.load(f)   # identifier-hash -> [card_id|None, timestamp]
            self.idx = idx if isinstance(idx, dict) else {}
        except (OSError, ValueError):
            self.idx = {}

    # -- http
    def _wait(self, path):
        bucket = "slow" if path.startswith(SLOW_ENDPOINTS) else "fast"
        gap = SLOW_GAP if bucket == "slow" else FAST_GAP
        dt = time.monotonic() - self._last.get(bucket, -1e9)
        if dt < gap:
            self._sleep(gap - dt + 0.02)
        self._last[bucket] = time.monotonic()

    def _request(self, path, body=None, params=None):
        """-> (status, json).  Raises ScryfallError on network failure or repeated 429s."""
        if self.offline:
            raise ScryfallError("Scryfall lookup needed but offline mode is on")
        url = API + path + ("?" + urllib.parse.urlencode(params) if params else "")
        data = json.dumps(body).encode() if body is not None else None
        hdr = dict(HEADERS)
        if data is not None:
            hdr["Content-Type"] = "application/json"
        net_err = None
        for attempt in range(MAX_429_RETRIES + 2):
            self._wait(path)
            self.calls += 1
            if self.verbose:
                self._log(f"scryfall {'POST' if data else 'GET'} {url}")
            req = urllib.request.Request(url, data=data, headers=hdr, method="POST" if data else "GET")
            try:
                with urllib.request.urlopen(req, timeout=30) as r:
                    return r.status, json.load(r)
            except urllib.error.HTTPError as e:
                if e.code == 429:            # locked out for ~30 s; must back off
                    try:
                        wait = float(e.headers.get("Retry-After") or 31)
                    except (TypeError, ValueError):
                        wait = 31.0
                    wait = max(1.0, min(wait, 120.0))
                    if attempt >= MAX_429_RETRIES:
                        self._log("Scryfall rate limit hit again; giving up for now")
                        break
                    self._log(f"Scryfall rate limit hit; waiting {wait:.0f} s")
                    self._sleep(wait)
                    continue
                if e.code >= 500 and attempt < 2:
                    self._sleep(2 + 2 * attempt)
                    continue
                try:
                    return e.code, json.load(e)
                except ValueError:
                    return e.code, {"object": "error", "status": e.code}
            except (urllib.error.URLError, TimeoutError, OSError, ValueError) as e:
                net_err = e
                if attempt >= 2:
                    break
                self._sleep(2)
        if net_err is not None:
            raise ScryfallError(f"could not reach Scryfall ({net_err})")
        raise ScryfallError("Scryfall kept answering 429 (rate limited); try again in a minute")

    # -- cache
    @staticmethod
    def _h(identifier: dict) -> str:
        return hashlib.sha1(json.dumps(identifier, sort_keys=True, ensure_ascii=False).lower()
                            .encode("utf-8")).hexdigest()[:20]

    def _card_path(self, cid):
        return os.path.join(self.dir, "cards", re.sub(r"[^0-9a-zA-Z-]", "_", cid) + ".json")

    def _atomic_write(self, path, obj):
        fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path), prefix=".tmp", suffix=".json")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(obj, f)
            os.replace(tmp, path)
        except BaseException:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise

    def _store(self, card):
        self._atomic_write(self._card_path(card["id"]), card)

    def _load(self, cid):
        try:
            with open(self._card_path(cid), encoding="utf-8") as f:
                c = json.load(f)
            return c if isinstance(c, dict) and c.get("object") == "card" else None
        except (OSError, ValueError):
            return None

    def _cached(self, identifier):
        """-> (hit, card).  hit=True with card=None is a cached miss."""
        ent = self.idx.get(self._h(identifier))
        if not isinstance(ent, list) or len(ent) != 2:
            return False, None
        age = time.time() - (ent[1] or 0)
        if ent[0] is None:
            return (age <= self.miss_ttl), None
        if age > self.ttl:
            return False, None
        c = self._load(ent[0])
        return (c is not None), c

    def _remember(self, identifier, card):
        self.idx[self._h(identifier)] = [card["id"] if card else None, int(time.time())]
        self._dirty = True
        if card:
            self._store(card)

    def save(self):
        if not self._dirty:
            return
        self._atomic_write(self.idx_path, self.idx)
        self._dirty = False

    # -- endpoints
    def _post_collection(self, uniq: list) -> tuple[list, list]:
        """POST one batch (<= 75).  On HTTP 400 bisect so one bad identifier can't sink the rest.
        -> (data, not_found)"""
        st, res = self._request("/cards/collection", body={"identifiers": uniq})
        if st == 200 and isinstance(res, dict):
            return list(res.get("data") or []), list(res.get("not_found") or [])
        if st == 400 and len(uniq) > 1:
            mid = len(uniq) // 2
            d1, n1 = self._post_collection(uniq[:mid])
            d2, n2 = self._post_collection(uniq[mid:])
            return d1 + d2, n1 + n2
        if st in (400, 404):
            return [], list(uniq)
        raise ScryfallError(f"Scryfall /cards/collection failed (HTTP {st}): "
                            f"{(res or {}).get('details', '')}")

    def collection(self, identifiers: list) -> list:
        """/cards/collection in batches of 75.  -> list aligned with `identifiers` (card or None).
        Uses the cache; invalid identifier shapes resolve to None without a request."""
        out = [None] * len(identifiers)
        todo = []
        for i, ident in enumerate(identifiers):
            if not _valid_identifier(ident):
                continue
            hit, card = self._cached(ident)
            if hit:
                out[i] = card
            elif not self.offline:
                todo.append(i)
        # de-duplicate across the whole request, then batch
        uniq: list = []
        seen = set()
        for i in todo:
            k = json.dumps(identifiers[i], sort_keys=True)
            if k not in seen:
                seen.add(k)
                uniq.append(identifiers[i])
        resolved: dict = {}
        for b in range(0, len(uniq), COLLECTION_MAX):
            chunk = uniq[b:b + COLLECTION_MAX]
            data, nf = self._post_collection(chunk)
            pool = list(data)
            local = {}
            for ident in chunk:
                k = json.dumps(ident, sort_keys=True)
                if any(ident == x for x in nf):
                    local[k] = None
                    continue
                for j, c in enumerate(pool):
                    if matches(ident, c):
                        local[k] = pool.pop(j)
                        break
                else:
                    local[k] = "?"
            # found but not matched by content: data is request order minus not_found
            unk = [k for k in local if local[k] == "?"]
            if unk and len(unk) == len(pool):
                for k, c in zip(unk, pool):
                    local[k] = c
            for k in unk:
                if local[k] == "?":
                    local[k] = None
            for ident in chunk:
                k = json.dumps(ident, sort_keys=True)
                self._remember(ident, local[k])
                resolved[k] = local[k]
        for i in todo:
            out[i] = resolved.get(json.dumps(identifiers[i], sort_keys=True))
        return out

    def named(self, name: str, fuzzy: bool = True, set_code: Optional[str] = None):
        ident = {"_named": name, "fuzzy": fuzzy, "set": set_code}
        hit, card = self._cached(ident)
        if hit or self.offline:
            return card
        p = {"fuzzy" if fuzzy else "exact": name}
        if set_code:
            p["set"] = set_code
        st, res = self._request("/cards/named", params=p)
        card = res if st == 200 and isinstance(res, dict) and res.get("object") == "card" else None
        if st not in (200, 404):
            raise ScryfallError(f"Scryfall /cards/named failed (HTTP {st})")
        self._remember(ident, card)
        return card

    def card(self, scry_id: str):
        ident = {"id": scry_id}
        hit, card = self._cached(ident)
        if hit or self.offline:
            return card
        st, res = self._request(f"/cards/{urllib.parse.quote(scry_id)}")
        card = res if st == 200 and isinstance(res, dict) and res.get("object") == "card" else None
        if st not in (200, 404):
            raise ScryfallError(f"Scryfall /cards/:id failed (HTTP {st})")
        self._remember(ident, card)
        return card

    def card_name_set(self):
        """Normalised names of every Magic card (Scryfall /catalog/card-names, both halves of
        "A // B" too), cached for CACHE_TTL.  Lets the planner check plain names LOCALLY, so
        names from non-Magic decks ("Grandma Ruth 1987") are never sent to Scryfall.
        -> frozenset, or None when the catalog is unavailable (offline and not cached)."""
        if getattr(self, "_names", None) is not None:
            return self._names
        path = os.path.join(self.dir, "catalog_card_names.json")
        stale = None
        try:
            with open(path, encoding="utf-8") as f:
                ent = json.load(f)
            if isinstance(ent, dict) and isinstance(ent.get("names"), list):
                stale = ent["names"]
                if time.time() - (ent.get("t") or 0) <= self.ttl:
                    self._names = _name_set(stale)
                    return self._names
        except (OSError, ValueError):
            pass
        names = None
        if not self.offline:
            try:
                st, res = self._request("/catalog/card-names")
                if st == 200 and isinstance(res, dict) and isinstance(res.get("data"), list):
                    names = [n for n in res["data"] if isinstance(n, str)]
                    self._atomic_write(path, {"t": int(time.time()), "names": names})
            except (ScryfallError, OSError):
                names = None
        names = names if names is not None else stale
        self._names = _name_set(names) if names else None
        return self._names

    def lookup_many(self, idents: Iterable[Optional[Ident]], fuzzy_fallback: bool = True) -> dict:
        """-> {ident.key: card-or-None}.  Tries each Ident's identifier list in order (one
        collection round per alternative level), then fuzzy /cards/named for named idents."""
        if not isinstance(getattr(self, "fuzzy_rejected", None), list):
            self.fuzzy_rejected = []         # (asked name, Scryfall's fuzzy answer) not accepted
        if not isinstance(getattr(self, "fuzzy_accepted", None), list):
            self.fuzzy_accepted = []         # accepted typo corrections
        uniq: dict = {}
        for it in idents:
            if it and it.key not in uniq:
                uniq[it.key] = it
        result = {k: None for k in uniq}
        pending = list(uniq.values())
        level = 0
        try:
            while pending:
                batch = [(it, it.ids[level]) for it in pending if level < len(it.ids)]
                if not batch:
                    break
                found = self.collection([b[1] for b in batch])
                pending = []
                for (it, _), card in zip(batch, found):
                    if card:
                        result[it.key] = card
                    else:
                        pending.append(it)
                level += 1
            if fuzzy_fallback:
                for k, it in uniq.items():
                    if result[k] is None and it.name:
                        q = it.name
                        card = self.named(q, fuzzy=True)
                        if card is None and " // " in it.name:
                            q = it.name.split(" // ")[0]
                            card = self.named(q, fuzzy=True)
                        if card is not None and not fuzzy_close(q, card):
                            self.fuzzy_rejected.append((it.name, card.get("name") or "?"))
                            card = None
                        elif card is not None and norm_name(q) not in card_names(card):
                            self.fuzzy_accepted.append((it.name, card.get("name") or "?"))
                        result[k] = card
        finally:
            self.save()
        return result


class StaticScryfall(Scryfall):
    """Offline stand-in for tests: answers from a fixed list of Scryfall card JSONs (matched with
    the same rules as the live collection endpoint; 'named' does exact face/printed/flavor-name
    matching).  `calls` counts simulated requests."""

    def __init__(self, cards: Iterable[dict]):
        self.cards = [c for c in cards if isinstance(c, dict) and c.get("object") == "card"]
        self.calls = 0
        self.offline = False
        self.verbose = False

    def save(self):
        pass

    def collection(self, identifiers: list) -> list:
        out = []
        if identifiers:
            self.calls += (len(identifiers) + COLLECTION_MAX - 1) // COLLECTION_MAX
        for ident in identifiers:
            hit = None
            if _valid_identifier(ident):
                cands = [c for c in self.cards if matches(ident, c)]
                if "oracle_id" in ident or ("name" in ident and "set" not in ident):
                    cands.sort(key=lambda c: c.get("released_at") or "", reverse=True)  # newest
                hit = cands[0] if cands else None
            out.append(hit)
        return out

    def named(self, name: str, fuzzy: bool = True, set_code: Optional[str] = None):
        self.calls += 1
        n = norm_name(name)
        full = [c for c in self.cards if norm_name(c.get("name")) == n]
        if full:
            return full[0]
        for c in self.cards:
            if n in card_names(c):
                return c
        return None

    def card(self, scry_id: str):
        self.calls += 1
        return next((c for c in self.cards if c.get("id") == scry_id), None)

    def card_name_set(self):
        names = set()
        for c in self.cards:
            names |= card_names(c)
        return _name_set(names)


# ------------------------------------------------------- face/mechanics view
FACE_FIELDS = ("name", "mana_cost", "type_line", "oracle_text", "power", "toughness", "loyalty",
               "defense", "colors", "color_indicator", "flavor_text", "printed_name", "flavor_name",
               "oracle_id", "layout", "illustration_id", "artist", "watermark", "cmc", "image_uris")
CARD_FIELDS = ("id", "oracle_id", "name", "layout", "cmc", "colors", "color_identity", "produced_mana",
               "keywords", "rarity", "frame", "frame_effects", "hand_modifier", "life_modifier",
               "set", "collector_number", "flavor_text", "border_color", "promo_types", "all_parts")


def faces(card: dict) -> list[dict]:
    """Normalised list of faces, each carrying every mechanical field (falling back to the root
    object for fields Scryfall only stores there).  Single-faced cards -> [root fields].
    Reversible cards keep each face's own oracle_id/layout/cmc (faces are independent cards)."""
    root = {k: card.get(k) for k in FACE_FIELDS if k in card}
    cf = card.get("card_faces")
    if not cf:
        root.setdefault("mana_cost", "")
        root.setdefault("oracle_text", "")
        return [root]
    out = []
    reversible = card.get("layout") == "reversible_card"
    for f in cf:
        d = dict(f)
        if not reversible:
            for k in ("colors", "oracle_id", "cmc", "layout"):  # root fallbacks
                if d.get(k) is None and card.get(k) is not None:
                    d[k] = card[k]
        d.setdefault("mana_cost", "")
        d.setdefault("oracle_text", "")
        out.append(d)
    return out


def layout_of(card: dict) -> str:
    return (card or {}).get("layout") or "normal"


def is_two_image(card: dict) -> bool:
    """Faces with their own images (TTS keeps them as separate states)."""
    cf = card.get("card_faces") or []
    if layout_of(card) in TWO_IMAGE_LAYOUTS:
        return len(cf) >= 2
    return len(cf) >= 2 and all("image_uris" in f for f in cf) and "image_uris" not in card


def meld_result_ids(card: dict) -> set:
    return {p.get("id") for p in card.get("all_parts") or [] if p.get("component") == "meld_result"}


def is_meld_result(card: dict) -> bool:
    """A meld RESULT (the back half of two melded cards; never skinned)."""
    if layout_of(card) != "meld":
        return False
    ids = meld_result_ids(card)
    if card.get("id") in ids:
        return True
    names = {norm_name(p.get("name")) for p in card.get("all_parts") or [] if p.get("component") == "meld_result"}
    return bool(names) and norm_name(card.get("name")) in names and not ids
