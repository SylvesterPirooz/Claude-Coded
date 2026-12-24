"""Wikipedia tags of the WikiGacha cards, kept on disk, and the Magic color each article suits.

Record: CACHE/wiki_tags_<lang>.json (owner-only, written atomically, merged under a file lock)
    {"v": 1, "lang": "en", "cards": {"<pageid>": {"t": title, "d": short description,
                                                  "p": [WikiProject names], "at": "YYYY-MM-DD"[, "gone": true]}}}
It holds the RAW tags, never colors: an article is asked for once, and changing the themes below
costs no request. Only `update_tags()` touches the network; everything else reads the record.

    up = update_tags(CACHE_DIR, "en", {pageid: title, ...}, first=ids_with_art, log=print)
    affinities = load_affinities(CACHE_DIR, "en")       # {pageid: Affinity}
    affinities[48664].colors                            # {"G": Score(level=2, score=5)}

Themes (level 2 = exact, 1 = wider). In a level a description hit scores 3 and a WikiProject hit 2:
    G  parks, reserves, forests          / plants, animals, fungi
    R  mountains, volcanoes, hills       / battles and wars, earthquakes, deserts, wildfires
    W  places of worship, religion       / law, castles and forts, hospitals
    B  cemeteries, burial, historic and archaeological sites, diseases   (nothing wider)
    U  energy and technology             / rivers, lakes, seas, islands, sciences, schools
"""

from __future__ import annotations

import datetime
import email.utils
import gzip
import http.client
import json
import os
import re
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import zlib
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Callable, Iterable, Mapping, NamedTuple

from . import USER_AGENT, WGTTSError, platform_paths

RECORD_VERSION = 1
LANGS = ("en",)                 # the other Wikipedias have no (or few) WikiProject assessments
API = "https://en.wikipedia.org/w/api.php"
BATCH = 50                      # pageids/titles per request (the API's limit for anonymous users)
PACE = 5.0                      # seconds between requests: the limits are per minute
MAX_FAILURES = 5                # failed attempts in a row before giving up
MAX_WAIT = 300.0                # a longer Retry-After means "come back later": give up instead
MAX_BYTES = 16 * 1024 * 1024
MAX_ID = 10 ** 12 - 1            # no article has a larger id; one huge number makes the API refuse its whole request
LOCK_TIMEOUT = 60.0
TITLES_URL_MAX = 5000           # encoded characters of titles in one request (servers cap the URL)
DROP_PROJECTS = frozenset({"Project-independent assessment"})

COLORS = "WUBRG"
COLOR_NAMES = {"W": "white", "U": "blue", "B": "black", "R": "red", "G": "green"}
EXACT, WIDER = 2, 1
DESC_POINTS, TAG_POINTS = 3, 2


class TagRecordError(WGTTSError):
    """The record can't be used (unreadable, or written by a newer version)."""


# --------------------------------------------------------------------------- record
def record_path(cache: Path, lang: str) -> Path:
    return Path(cache) / f"wiki_tags_{lang}.json"


def _clean_entry(e) -> dict | None:
    if not isinstance(e, dict) or not isinstance(e.get("p"), list):
        return None
    out = {"t": str(e.get("t") or ""), "d": str(e.get("d") or ""),
           "p": [p for p in e["p"] if isinstance(p, str) and p], "at": str(e.get("at") or "")}
    if e.get("gone"):
        out["gone"] = True
    return out


def _parse(raw: bytes, path: Path) -> dict[int, dict]:
    """ValueError if corrupt, TagRecordError if a newer version wrote it."""
    d = json.loads(raw.decode("utf-8"))
    if not isinstance(d, dict) or not isinstance(d.get("cards"), dict) or not isinstance(d.get("v"), int):
        raise ValueError("not a tag record")
    if d["v"] > RECORD_VERSION:
        raise TagRecordError(f"{path.name} was written by a newer version of this tool; not touching it.")
    out = {}
    for k, v in d["cards"].items():
        entry = _clean_entry(v)
        if entry is not None and k.isascii() and k.isdigit():
            out[int(k)] = entry
    return out


def read_record(cache: Path, lang: str) -> dict[int, dict]:
    """{pageid: entry}; {} when there is no usable record. OSError when it can't be read right now."""
    path = record_path(cache, lang)
    try:
        return _parse(path.read_bytes(), path)
    except (FileNotFoundError, ValueError, RecursionError, TagRecordError):
        return {}


def load_record(cache: Path, lang: str) -> dict[int, dict]:
    """{pageid: entry}; {} when there is no usable record. Read-only, never raises."""
    try:
        return read_record(cache, lang)
    except OSError:
        return {}


def _load_for_update(path: Path, log) -> dict[int, dict]:
    """Call with the lock held: a corrupt record is moved aside, not overwritten."""
    try:
        raw = path.read_bytes()
    except FileNotFoundError:
        return {}
    except OSError as e:
        raise TagRecordError(f"could not read {path}: {e}") from None
    try:
        return _parse(raw, path)
    except (ValueError, RecursionError):
        bad = path.with_name(path.name + ".bad")
        n = 2
        while bad.exists():
            bad = path.with_name(f"{path.name}.bad{n}")
            n += 1
        platform_paths.replace_with_retry(path, bad)
        log(f"The saved Wikipedia tags were damaged: moved to {bad.name}, starting a new record.")
        return {}


def _write_record(path: Path, lang: str, cards: dict[int, dict]) -> None:
    text = json.dumps({"v": RECORD_VERSION, "lang": lang, "cards": {str(k): cards[k] for k in sorted(cards)}},
                      ensure_ascii=False, separators=(",", ":"))
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=path.name + ".", suffix=".tmp")   # 0600 on POSIX
    try:
        with os.fdopen(fd, "w", encoding="utf-8", errors="replace") as f:
            f.write(text)
        platform_paths.chmod_private(tmp)
        platform_paths.replace_with_retry(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def _merge(path: Path, lang: str, new: Mapping[int, dict], log, refetch: bool) -> dict[int, dict]:
    """Add `new` to what is on disk now (another process may have saved meanwhile)."""
    with platform_paths.file_lock(path, timeout=LOCK_TIMEOUT):
        cards = _load_for_update(path, log)
        changed = False
        for cid, entry in new.items():
            old = cards.get(cid)
            if old is not None and not refetch:
                continue
            if old is not None and entry.get("gone"):       # deleted since: its tags are still good
                entry = {**old, "at": entry["at"], "gone": True}
            cards[cid] = entry
            changed = True
        if changed:
            _write_record(path, lang, cards)
        return cards


# --------------------------------------------------------------------------- fetching
@dataclass
class TagUpdate:
    already: int = 0            # in the record before: not asked for
    fetched: int = 0            # looked up now (articles that exist)
    gone: int = 0               # looked up now: no such article any more
    requests: int = 0           # HTTP requests sent
    remaining: int = 0          # still not looked up
    error: str | None = None    # why it ended early, for the user
    available: bool = True      # False: this language has no tags
    stopped: bool = False       # ended by `stop`
    retry_after: float = 0.0    # seconds Wikipedia still wants us to wait (any next call does)


class _GiveUp(Exception):
    pass


class _Stopped(Exception):
    pass


def http_transport(url: str, headers: dict, timeout: float = 30) -> tuple[int, Mapping[str, str], bytes]:
    """GET -> (status, headers, body). OSError when there is no answer."""
    req = urllib.request.Request(url, headers={**headers, "Accept-Encoding": "gzip"})
    try:
        try:
            r = urllib.request.urlopen(req, timeout=timeout)
        except urllib.error.HTTPError as e:
            r = e
        with r:
            body = r.read(MAX_BYTES + 1)
            if len(body) > MAX_BYTES:
                raise OSError("answer too large")
            if (r.headers.get("Content-Encoding") or "").lower() == "gzip":
                body = gzip.decompress(body)
            return r.status, dict(r.headers.items()), body
    except (http.client.HTTPException, EOFError, zlib.error) as e:
        raise OSError(str(e) or type(e).__name__) from None


def _retry_after(headers: Mapping[str, str]) -> float | None:
    v = next((v for k, v in headers.items() if k.lower() == "retry-after"), None)
    if v is None:
        return None
    try:
        return max(0.0, float(v))
    except ValueError:
        pass
    try:
        when = email.utils.parsedate_to_datetime(v)
        return max(0.0, when.timestamp() - time.time())
    except (TypeError, ValueError):
        return None


_NET = threading.Lock()         # one request at a time in this process
# Shared by all update_tags() calls: a new one (a collection changed) may not cut a wait short.
_last_request = None            # clock() of the last request
_not_before = 0.0               # clock() before which Wikipedia asked for no request


class _Api:
    def __init__(self, up: TagUpdate, log, transport, sleep, clock, stop):
        self.up, self.log, self.clock = up, log, clock
        self.transport = transport or http_transport
        self.sleep = sleep
        self._stop = stop

    def stopped(self) -> bool:
        s = self._stop
        if s is None:
            return False
        return bool(s.is_set() if hasattr(s, "is_set") else s())

    def _pause(self, seconds: float) -> None:
        if self.sleep is not None:
            if seconds > 0:
                self.sleep(seconds)
        else:
            end = time.monotonic() + seconds
            while not self.stopped() and (left := end - time.monotonic()) > 0:
                time.sleep(min(0.25, left))
        if self.stopped():
            raise _Stopped

    def _send(self, params: dict) -> tuple[int, Mapping[str, str], bytes]:
        global _last_request
        with _NET:
            gap = 0.0 if _last_request is None else min(PACE, PACE - (self.clock() - _last_request))
            wait = _not_before - self.clock()
            if wait > MAX_WAIT:
                raise _GiveUp(f"Wikipedia asks to slow down (for about {wait / 60:.0f} min)")
            self._pause(max(gap, wait, 0.0))
            self.up.requests += 1
            try:
                return self.transport(API + "?" + urllib.parse.urlencode(params),
                                      {"User-Agent": USER_AGENT, "Accept": "application/json"})
            finally:
                _last_request = self.clock()

    def get(self, params: dict) -> dict:
        """One API answer (dict with "query"), retried politely. _GiveUp after MAX_FAILURES."""
        global _not_before
        fails = 0
        while True:
            retry = None
            try:
                status, headers, body = self._send(params)
                retry = _retry_after(headers)
                try:
                    data = json.loads(body.decode("utf-8"))
                except (ValueError, RecursionError):
                    data = None
                err = data.get("error") if isinstance(data, dict) else None
                code = str(err.get("code") or "") if isinstance(err, dict) else ""
                if status == 429 or code == "ratelimited":
                    why = "Wikipedia asks to slow down"
                elif code == "maxlag":
                    why = "Wikipedia is busy"
                elif status >= 500 or code.startswith("internal_api_error") or code == "readonly":
                    why = f"Wikipedia had a problem (HTTP {status})"
                elif status != 200:
                    raise _GiveUp(f"Wikipedia refused the request (HTTP {status})")
                elif code:
                    raise _GiveUp(f"Wikipedia refused the request ({code})")
                elif isinstance(data, dict) and isinstance(data.get("query"), dict):
                    return data
                else:
                    why = "Wikipedia sent an answer that makes no sense"
            except OSError as e:
                why = f"could not reach Wikipedia ({getattr(e, 'reason', None) or e})"
            fails += 1
            if retry:
                _not_before = max(_not_before, self.clock() + retry)
            if (retry or 0) > MAX_WAIT:
                raise _GiveUp(f"{why} (for about {retry / 60:.0f} min)")
            if fails >= MAX_FAILURES:
                raise _GiveUp(why)
            wait = max(retry or 0.0, PACE * 2 ** (fails - 1))
            _not_before = max(_not_before, self.clock() + wait)
            self.log(f"  {why}; trying again in {wait:.0f} s")

    def pages(self, **which) -> tuple[list[dict], dict]:
        """All pages of a query, every continuation merged -> (pages, {from title: to title})."""
        base = {"action": "query", "format": "json", "formatversion": "2",
                "prop": "description|pageassessments|info", "palimit": "max", "maxlag": "5", **which}
        pages: dict = {}
        moved: dict[str, str] = {}
        cont: dict = {}
        seen = set()
        while True:
            data = self.get({**base, **cont})
            q = data["query"]
            for kind in ("normalized", "redirects"):
                for r in q.get(kind) or []:
                    moved[r["from"]] = r["to"]
            for p in q.get("pages") or []:
                m = pages.setdefault(p.get("pageid") or p.get("title"), {"projects": []})
                m.update((k, v) for k, v in p.items() if k != "pageassessments")
                m["projects"] += [n for n in p.get("pageassessments") or {}
                                  if n not in DROP_PROJECTS and n not in m["projects"]]
            cont = data.get("continue") or {}
            if not cont:
                return list(pages.values()), moved
            token = json.dumps(cont, sort_keys=True)
            if token in seen:
                raise _GiveUp("Wikipedia keeps repeating the same answer")
            seen.add(token)


def _entry(title: str, page: dict | None, at: str) -> dict:
    if page is None or page.get("missing") or page.get("invalid"):
        return {"t": title, "d": "", "p": [], "at": at, "gone": True}
    return {"t": title, "d": str(page.get("description") or ""), "p": page["projects"], "at": at}


def _title_chunks(titles: Iterable[str]) -> Iterable[list[str]]:
    chunk: list[str] = []
    size = 0
    for t in titles:
        n = len(urllib.parse.quote_plus(t)) + 3
        if chunk and (len(chunk) >= BATCH or size + n > TITLES_URL_MAX):
            yield chunk
            chunk, size = [], 0
        chunk.append(t)
        size += n
    if chunk:
        yield chunk


def _fetch_batch(api: _Api, titles: dict[int, str], save: Callable[[dict[int, dict]], None]) -> None:
    at = datetime.date.today().isoformat()
    done: dict[int, dict] = {}
    redirects: dict[str, list[int]] = {}
    pages, _ = api.pages(pageids="|".join(map(str, titles)))
    for p in pages:
        cid = p.get("pageid")
        if cid not in titles:
            continue
        title = str(p.get("title") or titles[cid])
        if p.get("redirect") and p.get("title"):
            redirects.setdefault(title, []).append(cid)
        else:
            done[cid] = _entry(title, p, at)
    if done:
        save(done)
    for chunk in _title_chunks(redirects):          # merged articles: the target's tags, the card's id
        pages, moved = api.pages(titles="|".join(chunk), redirects="1")
        by_title = {p.get("title"): p for p in pages}
        done = {}
        for title in chunk:
            to, hops = title, 0
            while to in moved and hops < 10:
                to, hops = moved[to], hops + 1
            for cid in redirects[title]:
                done[cid] = _entry(title, by_title.get(to), at)
        save(done)


def update_tags(cache: Path, lang: str, ids_and_titles: Mapping[int, str] | Iterable[tuple[int, str]], *,
                first: Iterable[int] = (), log=print, progress=None, stop=None, transport=None,
                sleep=None, refetch: bool = False, clock=time.monotonic) -> TagUpdate:
    """Look up the articles that aren't in the record yet, the ids in `first` (cards with art) first.

    Saved after every batch, so Ctrl+C (KeyboardInterrupt passes through), `stop` (an Event or a
    callable) and errors keep what was fetched, and the next call goes on from there. Expected
    failures don't raise: they are in the result's `error`.
    progress(done, total) counts the articles looked up by this call.
    transport(url, headers) -> (status, headers, body); sleep(seconds) replaces the real waiting."""
    up = TagUpdate()
    pairs = ids_and_titles.items() if isinstance(ids_and_titles, Mapping) else ids_and_titles
    want = {int(i): str(t or "") for i, t in pairs if int(i) > 0}
    if lang not in LANGS:
        up.available, up.remaining = False, len(want)
        up.error = f"Wikipedia tags are not available for '{lang}' cards (only English): no color matching."
        return up
    path = record_path(cache, lang)
    api = _Api(up, log, transport, sleep, clock, stop)
    todo: list[int] = []
    left: set[int] = set()
    try:
        have = _merge(path, lang, {}, log, False)
        order = dict.fromkeys([int(i) for i in first if int(i) in want] + list(want))
        todo = [i for i in order if refetch or i not in have]
        left = set(todo)
        up.already = len(want) - len(todo)

        def save(entries: dict[int, dict]) -> None:
            nonlocal have
            have = _merge(path, lang, entries, log, refetch)
            for cid, e in entries.items():
                if cid in left:
                    left.discard(cid)
                    up.gone += bool(e.get("gone"))
                    up.fetched += not e.get("gone")
            if progress:
                progress(len(todo) - len(left), len(todo))

        # (ids come from backups, players' too)
        bad = [i for i in todo if i > MAX_ID]
        if bad:
            save({i: _entry(want[i], None, datetime.date.today().isoformat()) for i in bad})
        queue = [i for i in todo if i <= MAX_ID]
        while queue:
            if api.stopped():
                raise _Stopped
            batch, queue = queue[:BATCH], queue[BATCH:]
            _fetch_batch(api, {i: want[i] for i in batch}, save)
            if not refetch and queue:           # another process may have looked some up meanwhile
                other = {i for i in queue if i in have}
                if other:
                    up.already += len(other)
                    left -= other
                    queue = [i for i in queue if i not in other]
    except _Stopped:
        up.stopped = True
    except (_GiveUp, TagRecordError) as e:
        up.error = str(e)
    except OSError as e:                        # disk full, lock timeout, no permission
        up.error = f"could not save the Wikipedia tags: {e}"
    up.remaining = len(left) if todo else (len(want) - up.already)
    up.retry_after = max(0.0, _not_before - clock())
    if up.error is None and not up.stopped and up.remaining:
        up.error = f"Wikipedia did not answer for {up.remaining} article(s)"
    return up


# --------------------------------------------------------------------------- themes
class Score(NamedTuple):
    level: int                  # EXACT (2) or WIDER (1)
    score: int                  # description hit 3 + tag hit 2


# What an article is about -> the only cards it goes on (mtg/plan.py does the matching; FILTERS.md explains it).
KINDS = {"person": ("a person", "creature cards"), "animal": ("an animal", "creature cards"),
         "flyer": ("a bird, bug or other flying animal", "cards with flying"),
         "aircraft": ("an aircraft or spacecraft", "cards with flying"), "vehicle": ("a vehicle", "Vehicle cards"),
         "event": ("an event", "instants and sorceries"), "town": ("a town or municipality", "lands"),
         "transport": ("a place of transportation", "colorless lands"), "song": ("a song or album", "instants and sorceries"),
         "story": ("a film, show, book or game", "enchantments"), "building": ("a building", "lands"),
         "gear": ("a weapon or clothing", "Equipment and other artifacts"), "object": ("an object, food or artwork", "artifacts")}
SOFT_KINDS = frozenset({"story", "building", "gear", "object"})     # those cards only get them first; any card may
_COLORLESS_KINDS = frozenset({"town", "transport", "vehicle", "aircraft", "event", "song"})      # these never have a color


@dataclass(frozen=True)
class Affinity:
    colors: dict[str, Score] = field(default_factory=dict)      # the article's color(s); several: a tie
    people: bool = False                                        # about one person: only their job gives a color
    reasons: dict[str, tuple[str, ...]] = field(default_factory=dict)    # color -> why
    kind: str = ""                                              # one of KINDS: which cards may get it

    @property
    def level(self) -> int:
        return max((s.level for s in self.colors.values()), default=0)


def _words(pattern: str) -> re.Pattern:
    return re.compile(rf"(?<![\w-])(?:{pattern})(?![\w-])", re.I)


# A theme word only counts as the thing described, not as an attribute: "mountain village",
# "church musician" and "forest railway" are none of the themes.
_NEXT = (r"and|or|of|for|to|with|between|against|that|which|built|fought|used|caused|dedicated|located|known|operated|"
         r"owned|now|site|complex|buildings?|ruins?|group|tradition|type|system|structure|project|museum|area")
# Diseases are described by what they do ("Genetic disorder affecting mostly the lungs"), so more may follow.
_ILL_NEXT = (r"affecting|affects|involving|resulting|characteri[sz]ed|causing|causes|originating|occurring|related|"
             r"associated|due|marked|transmitted|spread|among")


def _things(pattern: str, following: str = _NEXT) -> re.Pattern:
    return re.compile(rf"(?<![\w-])(?:{pattern})(?=\s*(?:$|[,;:()/]|[–—-]\s)|\s+(?:{following})(?![\w-]))", re.I)


def _illness(pattern: str) -> re.Pattern:
    return _things(pattern, f"{_NEXT}|{_ILL_NEXT}")


_ANIMALS = (r"birds?|mammals?|rodents?|bats?|fish(?:es)?|sharks?|insects?|beetles?|moths?|butterfl(?:y|ies)|"
            r"flies|bees?|wasps?|ants?|(?<!software )bugs?|spiders?|arachnids?|mites?|crustaceans?|crabs?|shrimps?|"
            r"molluscs?|mollusks?|gastropods?|snails?|bivalves?|cephalopods?|reptiles?|lizards?|snakes?|turtles?|"
            r"amphibians?|frogs?|toads?|salamanders?|dinosaurs?|primates?|(?<!computer )worms?|corals?|sponges?|"
            r"echinoderms?|invertebrates?|vertebrates?|arthropods?")
_PLANTS = (r"(?:flowering |vascular |grass-like |aquatic |carnivorous )?plants?|trees?|shrubs?|orchids?|"
           r"grass(?:es)?|ferns?|moss(?:es)?|legumes?|cact(?:us|i)|algae?|flowers?|"
           r"fung(?:us|i)|mushrooms?|lichens?")

# color, level, description pattern, WikiProjects (real names, checked against Wikipedia's list)
_THEMES: tuple[tuple[str, int, tuple[re.Pattern, ...], frozenset], ...] = (
    ("G", EXACT, (
        _things(r"(?:national|state|provincial|regional|territorial|nature|natural|forest|marine|wildlife|"
                r"conservation) (?:parks?|(?:recreation|scenic) areas?|reserves?|preserves?|reservations?|refuges?|sanctuar(?:y|ies))|"
                r"(?:game|biosphere|ecological|bird|animal) (?:reserves?|sanctuar(?:y|ies)|refuges?)|"
                r"(?:\w+ )?protected areas?|(?:marine|nature|wildlife) conservation areas?|"
                r"(?:national )?wildlife (?:refuges?|management areas?)|wilderness areas?|"
                r"sites? of special scientific interest|"
                r"(?:rain|cloud)?forests?|woodlands?|woods|jungles?|taiga"),),
     frozenset({"Protected areas", "Forestry"})),
    ("G", WIDER, (
        _words(r"(?:sub)?species of (?!virus|bacteri|archae)[\w -]+|gen(?:us|era) of (?!virus|bacteri|archae)[\w -]+|"
               r"(?:variety|cultivar|hybrid|family|sub-?family|superfamily|order|suborder|class|tribe|clade|breed|"
               r"group|type|common names?) (?:of|for) (?:[\w-]+ ){0,3}?(?:" + _ANIMALS + "|" + _PLANTS + r")|"
               r"(?:dog|cat|horse|cattle|sheep|goat|pig|chicken) breeds?|breeds? of [\w ]+"),
        _things(_ANIMALS),
        _things(r"flowering plants?|trees?|shrubs?|orchids?|ferns?|moss(?:es)?|fung(?:us|i)|mushrooms?|lichens?"),),
     frozenset({"Plants", "Carnivorous plants", "Fungi", "Algae", "Animals", "Birds", "Mammals", "Fishes",
                "Aquarium Fishes", "Insects", "Lepidoptera", "Beetles", "Spiders", "Gastropods", "Bivalves",
                "Cephalopods", "Amphibians and Reptiles", "Turtles", "Sharks", "Cetaceans", "Primates", "Rodents",
                "Dogs", "Cats", "Dinosaurs", "Marine life"})),
    ("R", EXACT, (
        _things(r"mountains?|(?:mountain|volcanic|hill) (?:ranges?|chains?|peaks?|pass(?:es)?|massifs?|summits?)|"
                r"ranges? of (?:mountains|hills)|mountainous (?:region|area)|massifs?|peaks?|summits?|hills?|"
                r"hillocks?|(?:strato|super)?volcano(?:e?s)?|calderas?|lava (?:domes?|fields?|flows?)|"
                r"volcanic (?:eruptions?|craters?|fields?|cones?|islands?|plugs?|complex(?:es)?)|cordilleras?"),),
     frozenset({"Mountains", "Mountains of the Alps", "Volcanoes"})),
    ("R", WIDER, (
        _things(r"battles?|(?<!cold )wars?|sieges?|(?:military|armed) (?:conflicts?|campaigns?|operations?|"
                r"offensives?|engagements?|confrontations?)|skirmish(?:es)?|invasions?|rebellions?|"
                r"earthquakes?|deserts?|(?:wild|bush|forest )fires?"),),
     frozenset({"Earthquakes", "Deserts", "Wildfire", "Crusades"})),
    ("W", EXACT, (
        _things(r"church(?:es)?|cathedrals?|chapels?|basilicas?|temples?|mosques?|synagogues?|"
                r"monaster(?:y|ies)|abbeys?|priory|priories|convents?|friar(?:y|ies)|nunner(?:y|ies)|"
                r"hermitages?|shrines?|pagodas?|stupas?|gurdwaras?|places? of worship|religious (?:buildings?|sites?|"
                r"orders?|movements?|concepts?|texts?|festivals?|communit(?:y|ies)|denominations?|beliefs?)|"
                r"(?:christian|protestant|catholic|islamic|buddhist|hindu|jewish) (?:denominations?|festivals?|"
                r"holidays?|holy days?|pilgrimages?|prayers?|sects?)|"
                r"(?:holy|sacred) (?:places?|sites?|wells?|mountains?|texts?|cit(?:y|ies))|holiest \w+|"
                r"pilgrimages?(?: (?:sites?|routes?|destinations?|church(?:es)?))?|religions?|theology|"
                r"(?:arch)?dioceses?|(?:\w+ )?deit(?:y|ies)|gods?|goddess(?:es)?"),
        _words(r"theological (?:position|concept|term|doctrine|view)s?|"
               r"(?:in|of) (?:hinduism|buddhism|islam|judaism|christianity|sikhism|jainism|catholicism)")),
     frozenset({"Religion", "Christianity", "Catholicism", "Eastern Orthodoxy", "Oriental Orthodoxy", "Anglicanism",
                "Lutheranism", "Calvinism", "Reformed Christianity", "Evangelical Christianity",
                "Latter Day Saint movement", "Seventh-day Adventist Church", "Religious Society of Friends (Quakers)",
                "Saints", "Bible", "Theology", "Religious texts",
                "Religious Buildings, Architecture and Monasticism", "Islam", "Judaism", "Hinduism", "Buddhism",
                "Sikhism", "Jainism", "Taoism", "Zoroastrianism", "Bahá'í Faith", "Neopaganism"})),
    ("W", WIDER, (
        _things(r"(?<!tennis )(?<!food )(?<!basketball )courts?|courthouses?|(?:\w+ )?laws?|legislatures?|"
                r"legislative (?:sessions?|bod(?:y|ies)|assembl(?:y|ies)|chambers?)|parliaments?|legislation|statutes?|"
                r"constitutions?|treat(?:y|ies)|legal (?:cases?|terms?|concepts?|doctrines?)|acts? of (?:the )?[\w ]*(?:parliament|congress)|"
                r"castles?|forts?|fortress(?:es)?|fortifications?|citadels?|hospitals?|health clinics?"),),
     frozenset({"Law", "Indian Law", "U.S. Supreme Court cases", "United States courts and judges",
                "Scottish Castles", "Hospitals"})),
    ("B", EXACT, (
        _things(r"(?:\w+ )?cemeter(?:y|ies)|graveyards?|churchyards?|(?:mass |war |passage )?graves?|"
                r"burial(?: (?:grounds?|places?|sites?|mounds?|chambers?|practices?|customs?|rites?|vaults?|techniques?|methods?))?|burials|"
                r"tombs?|mausoleums?|mausolea|sepulchres?|crypts?|catacombs?|necropolis(?:es)?|necropoleis|tumul(?:us|i)|"
                r"barrows?|dolmens?|ossuar(?:y|ies)|charnel houses?|crematori(?:um|a)|cremations?|embalming|"
                r"mumm(?:y|ies|ification)|funerals?|human remains"),
        _words(r"funerary [\w ]+|funeral (?:rites?|practices?|customs?|homes?|traditions?)"),
        _illness(r"diseases?|(?:genetic|neurological|blood|autoimmune|metabolic|skin|mental|eating|sleep) disorders?|"
                 r"medical conditions?|epidemics?|pandemics?|outbreaks?|plagues?|infections?|syndromes?|cancers?|"
                 r"(?<!computer )(?:(?!anti)\w+)?virus(?:es)?"),),
     frozenset({"Cemeteries", "AIDS", "Viruses", "COVID-19"})),
    ("U", EXACT, (
        _things(r"(?:(?:hydro)?electric(?:al)?|nuclear|thermal|solar|wind|geothermal|coal|gas|tidal)?[ -]?"
                r"power (?:stations?|plants?|grids?|lines?)|dams?|(?:wind|solar) (?:farms?|turbines?|parks?)|"
                r"(?:nuclear |research )?reactors?|(?:oil|gas) (?:fields?|refiner(?:y|ies)|pipelines?|platforms?)|"
                r"pipelines?|electricity|(?:renewable|nuclear|solar|wind|geothermal|atomic) (?:energy|power)|energy (?:sources?|storage)|"
                r"engineering|telecommunications?|technology|technologies|semiconductors?|"
                r"(?:mobile |smart|tele)phones?|transistors?|microprocessors?|computers?"),
        _words(r"generate electricity|software|computer (?!virus|worm|scientist|game)\w+|computing|"
               r"operating systems?|programming languages?|"
               r"electric(?:al)? (?:utility|power|grid)[\w ]*|electronic (?:device|component|circuit)s?|"
               r"(?:tech|technology|energy|electronics|telecommunications?|oil|power|semiconductor) "
               r"(?:company|companies|corporation|manufacturer|provider|operator)|"
               r"web (?:browser|server|framework)s?|network protocols?|data (?:structure|format|cent(?:er|re))s?|"
               r"(?:android|apple) (?:smartphones?|tablets?)|smartphones?|freeware"),),
     frozenset({"Energy", "Dams", "Computing", "Computer science", "Computer Security", "Computer security",
                "Computer graphics", "Computer Vision", "Software", "Free Software", "Linux", "Microsoft Windows",
                "Internet", "Electronics", "Electrical engineering", "Engineering", "Civil engineering",
                "Chemical and Bio Engineering", "Robotics", "Telecommunications", "Technology"})),
    ("U", WIDER, (
        _things(r"rivers?|streams?|creeks?|brooks?|tributar(?:y|ies)|lakes?|reservoirs?|lagoons?|ponds?|seas?|oceans?|"
                r"bays?|gulfs?|straits?|fjords?|estuar(?:y|ies)|waterfalls?|canals?|islands?|islets?|isles?|"
                r"archipelagos?|atolls?|reefs?|"
                r"schools?(?! of thought)|universit(?:y|ies)|colleges?|librar(?:y|ies)|academ(?:y|ies)|"
                r"scien(?:ce|ces)|physics|chemistry|mathematics|biology|geology|astronomy"),
        _words(r"scientific [\w ]+|chemical compounds?|(?:sulfate|silicate|oxide|carbonate) minerals?|"
               r"(?:optical|physical|chemical|quantum|natural) (?:phenomenon|phenomena|process|solution|element|reaction)|"
               r"(?:mathematical|astronomical|chemistry|physics|mathematics|biological) [\w ]+|"
               r"theorem|galax(?:y|ies)|asteroids?|exoplanets?|main-belt asteroid|constellation"),),
     frozenset({"Rivers", "River Thames", "UK Waterways", "Lakes", "Oceans", "Limnology and Oceanography", "Islands",
                "Science", "Physics", "Biophysics", "Chemistry", "Chemicals", "Mathematics", "Astronomy", "Biology",
                "Molecular Biology", "Molecular and Cell Biology", "Evolutionary biology", "Genetics", "Geology",
                "Neuroscience", "Spaceflight", "Space", "Schools", "Higher education", "Universities",
                "Education", "Libraries"})),
)
_ILLNESS = ("B", EXACT, 2)      # the disease pattern's place in _THEMES
_BY_TAG: dict[str, tuple[str, int]] = {t: (c, lv) for c, lv, _, tags in _THEMES for t in tags}

# With the Medicine tag (which alone is far too broad) weaker words are enough to be a disease...
_SICK_WORDS = _illness(r"disorders?|(?:inflammatory|chronic) conditions?|inflammations?|tumou?rs?|arthritis")
# ...and so is a title that names one ("Lung cancer" is a "Malignant tumor", "Dementia" a "Cognitive decline").
_SICK_TITLE = re.compile(
    r"(?<![\w-])(?:diseases?|syndromes?|disorders?|cancers?|\w+ fever|infections?|plagues?|(?:\w+)?pox|influenza|"
    r"(?!anti)\w*virus(?:es)?|\w+viridae|pandemics?|epidemics?|outbreaks?|HIV(?:-\d)?|(?:HIV/)?AIDS|COVID-19|SARS-CoV-\d|"
    r"diabetes|dementia|epilepsy|stroke|hypertension|migraine|gout|scurvy|pneumonia|asthma|"
    r"\w+itis|\w{2,}a?emia|(?!dipl)\w{3,}oma|(?!diagn|progn|hypn|osm|apopt|mit|mei|symbi)\w+osis)$", re.I)
_FEVER = re.compile(r"(?<![\w-])\w+ fevers?(?![\w-])", re.I)      # "Hemorrhagic fever caused by ebolaviruses"
_SICK_TAGS = frozenset({"AIDS", "Viruses", "COVID-19"})     # vaccines, companies and agencies carry them as well
# About diseases, but none itself.
_NOT_SICK = _words(
    r"(?:medication|drug|vaccine|antibiotic|organi[sz]ation|agency|charity|treatment|therapy|therapies|company|companies|"
    r"corporation|manufacturer|foundation|institute|institution|hospital|laboratory|activist|activism|(?:advocacy|support) group|"
    r"technique|procedure|test|study|studies|branch|field|specialty|research|classification|protein|gene|"
    r"preparation|enzyme|hormone|molecule|(?:bio)?marker|symptom|medical sign|software|campaign|law|policy|response|impact)s?")

# Old buildings of every kind carry these: black only when no other exact theme matches.
_OLD_PLACE = (r"(?:ancient|pre-columbian) (?:[\w-]+ ){0,3}?(?:monuments?|cit(?:y|ies)|towns?|settlements?|ruins?|places?|"
              r"structures?|amphitheat(?:er|re)s?)")
_HISTORIC = _things(
    r"(?:pre)?historic(?:al)? (?:[\w-]+ ){0,2}?(?:sites?|places?|houses?|homes?|buildings?|mansions?|districts?|landmarks?|"
    r"monuments?|farms?|villas?|estates?|structures?|propert(?:y|ies)|castles?|ruins?|parks?|settlements?)|"
    r"historic district contributing propert(?:y|ies)|"
    r"(?:[\w-]+ )?arch(?:a|e|ae|æ)olog(?:ical|ic) (?:sites?|parks?|remains|excavations?|complex(?:es)?|cultures?)|"
    r"(?:scheduled|megalithic) (?:monuments?|settlements?)|" + _OLD_PLACE + r"|"
    r"megaliths?|stone circles?|hill ?forts?|ruins|ruin(?= of)")
_ANCIENT = _words(r"prehistoric|megalithic|neolithic|" + _OLD_PLACE + r"|"
                  r"arch(?:a|e|ae|æ)olog(?:ical|ic) sites?|hill ?forts?|stone circles?")
_HISTORIC_TAGS = frozenset({"Historic sites", "National Register of Historic Places", "Archaeology"})
_RUIN_TAGS = frozenset({"Historic sites", "Archaeology"})
# These say so little that historic or burial evidence beats them when nothing else speaks for their color:
# US historic sites are "Protected areas", every custom is "Religion".
_WEAK_TAGS = {"G": "Protected areas", "W": "Religion"}
_OUTDOORS = _words(r"parks?|preserves?|reserves?|forests?|woods|woodlands?|wilderness|gardens?|refuges?|seashores?|"
                   r"lakeshores?|beach(?:es)?|canyons?|geysers?|trails?|valleys?|rivers?|lakes?|islands?|caves?|natural")

# These tags alone say little when the description or the tag of a war says something else.
_LIFE_SCIENCE = frozenset({"Neuroscience", "Molecular Biology", "Molecular and Cell Biology", "Genetics", "Biology"})
_WAR_TAG = "Military history"
_WAR_WORDS = _words(r"battles?|wars?|sieges?|revolts?|rebellions?|uprisings?|campaigns?|offensives?|invasions?|"
                    r"insurgency|skirmish|raid|crusades?")
_NOT_A_WAR = _words(r"(?:war|campaign|battle)[\w ]* (?:medals?|ships?|memorials?|museums?|films?|stars?|ribbons?)|"
                    r"medals?|ships?|destroyers?|regiments?|battalions?|squadrons?|units?|aircraft|rifles?|weapons?|"
                    r"command|authority|army|officers?|air forces?|treat(?:y|ies)|armistices?|geneva conventions?")
_TREATY = _words(r"treat(?:y|ies)|armistices?|peace (?:agreements?|accords?)|geneva conventions?")

_PLACE_TAGS = frozenset({"Cities", "Villages"})
_PLACE = re.compile(r"^(.*?\b(?:village|town|city|commune|comune|municipality|suburb|neighbou?rhood|district|hamlet|"
                    r"settlement|township|locality|community|county|province|region|ward|parish|borough|county seat|"
                    r"subdistrict|capital|ortsteil|quarter|part))\s+of\s.*$", re.I)
_TOWN = re.compile(r"\b(?:village|town|city|commune|comune|municipality|suburb|neighbou?rhood|hamlet|settlement|"
                   r"township|unincorporated community|census-designated place|county seat)\s*(?:$|,)", re.I)
_CUT = re.compile(r"\s(?:in|near|at|on|along|within|from|by|around|off|during|inside|outside|under|"
                  r"through|across|between|based|located|situated|endemic|native|found|above|overlooking|surrounding|"
                  r"(?:[ns][ew]?|[ew]|(?:north|south)(?:[- ]?(?:east|west))?|east|west)(?= of ))\s", re.I)
_PARENS = re.compile(r"\s*\([^)]*\)")

_BORN = re.compile(r"\b(?:born|died)\s+(?:c\.\s*|in\s+)?(?:\w+\s+){0,2}\d{3,4}\b|\((?:b|d|fl|r)\.\s", re.I)
_LIFESPAN = re.compile(r"\((?:c\.\s*)?\d{3,4}\s*[–-]\s*(?:c\.\s*)?\d{2,4}\)")
_JOB_WORDS = (r"politician|statesman|painter|artist|writer|author|poet|novelist|composer|musician|singer|rapper|actor|"
              r"actress|director|journalist|historian|philosopher|theologian|priest|bishop|archbishop|cardinal|"
              r"missionary|monk|nun|saint|king|queen|emperor|empress|prince|princess|duke|duchess|noble(?:man|woman)|"
              r"soldier|officer|general|admiral|engineer|architect|scientist|physicist|chemist|biologist|botanist|"
              r"zoologist|entomologist|astronomer|mathematician|geologist|physician|surgeon|lawyer|judge|"
              r"businessman|businesswoman|entrepreneur|activist|explorer|mountaineer|(?:foot|basket|base)ball(?:er| player)|"
              r"footballer|player|cricketer|athlete|cyclist|boxer|wrestler|swimmer|coach|teacher|professor|academic|"
              r"economist|sculptor|photographer|criminal|serial killer|scholar|designer|inventor|dancer|editor|translator|critic|diplomat")
_JOB = _words(_JOB_WORDS)

_WORK_TAGS = frozenset({"Film", "Albums", "Songs", "Novels", "Television", "Video games", "Anime and manga", "Comics",
                        "Webcomics", "Discographies", "Musical Theatre", "Opera", "Role-playing games",
                        "Board and table games", "Football", "Baseball", "Basketball", "College football",
                        "College basketball", "Ice Hockey", "Cricket", "Rugby league", "Rugby union", "Horse racing",
                        "Song Contests", "Record Labels", "Disambiguation", "Anthroponymy"})
_WORK = _words(
    r"films?|movies?|documentar(?:y|ies)|albums?|EP|mixtapes?|soundtracks?|songs?(?! dynasty)|\d{4} single|singles? by|"
    r"novels?|novella|short story|(?:rock|metal|punk|pop|folk|music|musical|indie|jazz|hardcore|boy|girl) (?:band|group|duo)|"
    r"bands?(?= (?:from|formed)|$)|(?:tv|television|web|radio|book|comics?|manga|anime|drama|novel) (?:series|show|programme|"
    r"program|channel|network|station)|sitcom|talk show|episodes?|manga|anime|comics?|(?:video|board|card|role-playing) games?|"
    r"books? by|(?:stage )?play by|poems?|musical|opera(?! houses?)|(?<!cave )paintings?|exhibition(?! (?:cent|hall|building))|fictional|fictitious|"
    r"seasons?|(?:football|soccer|sports|rugby|cricket|hockey|basketball|baseball|athletic|tennis|golf|handball|"
    r"volleyball) (?:[\w-]+ )?(?:clubs?|teams?|leagues?|games?|match(?:es)?|tournaments?|cups?|competitions?|"
    r"championships?|results)|tournaments?|championships?|(?:horse|auto|motor|cycling|road) races?|racehorse|"
    r"record label|surnames?|given name|name list|topics referred to|index of")
_WORK_TITLE = re.compile(r"\((?:[^()]*\s)?(?:film|album|song|single|EP|novel|band|book|TV series|video game|comics|"
                         r"manga|musical|opera|play|miniseries|soundtrack)\)\s*$", re.I)

_NONE = Affinity()
_PERSON = Affinity(people=True, kind="person")

# People and animals only go on creature cards. Unlike `people`, this has no say in the color, and a wrong
# hit only keeps an article off the other cards, so it also reads plain job words, bands and peoples.
_PEOPLE = _things(_JOB_WORDS + r"|(?:\w+ )?bands?|(?:\w+ )?duos?|(?:music(?:al)?|vocal|girl|boy|pop|ethnic|tribal|indigenous) groups?|"
                  r"(?:indigenous |native )?peoples?|(?:fictional |\w+ )?characters?|superhero(?:es)?|supervillains?|"
                  r"famil(?:y|ies)(?= (?:from|in)|$)|noble famil(?:y|ies)|dynast(?:y|ies)|clans?|superheroines?|protagonists?|"
                  r"nymphs?|naiads?|mercenar(?:y|ies)|sp(?:y|ies)|(?:legendary|mythical|mythological|biblical|folkloric) (?:\w+ )?figures?|music collectives?|"
                  r"antagonists?|(?<!-)gods?|goddess(?:es)?|deit(?:y|ies)|demigods?|hero(?:es)?|heroines?|warriors?|seafarers?",
                  _NEXT + r"|created|appearing|featured|portrayed|played|associated")
_NOT_PEOPLE = re.compile(r"\b(?:text|media|music|audio|video|image|source|web|record|cd|dvd|mp3|vector) (?:editor|player)|"
                         r"\b(?:rna|protein|gene|language|font|type|car|engine|radio|frequency|rubber|waist) (?:famil|band|character)|"
                         r"\bchinese character", re.I)
_CREATURES = (_ANIMALS + r"|animals?|cats?|dogs?|horses?|racehorses?|pon(?:y|ies)|donkeys?|cattle|cows?|bulls?|sheep|goats?|"
              r"pigs?|swine|chickens?|ducks?|gee?se|goose|pigeons?|parrots?|owls?|eagles?|penguins?|whales?|dolphins?|porpoises?|"
              r"seals?(?! of)|elephants?|bears?|wol(?:f|ves)|fox(?:es)?|deer|antelopes?|monkeys?|apes?|gorillas?|chimpanzees?|"
              r"lemurs?|marsupials?|kangaroos?|hares?|rabbits?|squirrels?|mice|mouse|rats?|shrews?|moles?|carnivorans?|"
              r"ungulates?|crocodil(?:es?|ians?)|alligators?|tortoises?|geckos?|skinks?|pterosaurs?|trilobites?|ammonites?|"
              r"octopus(?:es)?|squids?|slugs?|oysters?|clams?|mussels?|barnacles?|lobsters?|copepods?|isopods?|"
              r"nematodes?|flatworms?|harvestm[ae]n|sea (?:slugs?|cucumbers?|urchins?|stars?|anemones?)|starfish|jellyfish|tunicates?|"
              r"scorpions?|centipedes?|millipedes?|ticks?|flea|fleas|mosquito(?:e?s)?|crickets?|grasshoppers?|cicadas?|"
              r"dragonfl(?:y|ies)|damselfl(?:y|ies)|weevils?|cockroach(?:es)?|termites?|aphids?|thrips|lice|louse|"
              r"herbivores?|carnivores?|omnivores?|(?:sea|water|shore|song)birds?|hominids?|felines?|canines?|"
              r"hornets?|finch(?:es)?|wrens?|sparrows?|kingfishers?|hummingbirds?|hawks?|falcons?|vultures?|swans?|gulls?|mantis(?:es)?|midges?|locusts?")
_RANK = (r"(?:sub-?|super-?|infra-?)?(?:species|genus|genera|famil(?:y|ies)|orders?|class(?:es)?|tribes?|clades?|phylum|breeds?|"
         r"group|types?|variety|hybrid|common names?)")
_TAXON = _words(_RANK + r" (?:of|for)")
_TAXON_ANIMAL = _words(_RANK + r" (?:of|for) (?:[\w-]+,? ){0,5}?(?:" + _CREATURES + r")|(?:[\w-]+ )?breeds?(?= of|$)|"
                       r"(?:" + _CREATURES + r") (?:species|breeds?)(?= |$)")
_NO_ANIMAL = _words(r"(?!trees?[ -](?:dwelling|living|frogs?|snakes?|kangaroos?|squirrels?|shrews?))(?:" + _PLANTS + r")" + r"|\w*virus(?:es)?|bacteri(?:a|um)|archaea|parasitoses|diseases?|proteins?|genes?|dead|wooden|"
                   r"shaped|resembling|cand(?:y|ies)|spiced|fried|roast(?:ed)?|grilled|smoked|braised|cooked|dish(?:es)?")
_ANIMAL = _things(_CREATURES, _NEXT + r"|common|popular|kept|raised|noted")
_ANIMAL_TAGS = frozenset({"Animals", "Birds", "Mammals", "Fishes", "Aquarium Fishes", "Insects", "Lepidoptera", "Beetles",
                          "Spiders", "Gastropods", "Bivalves", "Cephalopods", "Amphibians and Reptiles", "Turtles", "Sharks",
                          "Cetaceans", "Primates", "Rodents", "Dogs", "Cats", "Dinosaurs"})
_HEAD = re.compile(r"\s(?:of|for|about|with|to|against|that|which|who|causing|caused|made|depicting|commemorating|describing)\s", re.I)


_TITLE_NOTE = re.compile(r"\(([^()]+)\)\s*$")


def _subject(desc: str) -> str:
    """What the thing IS: "Diamond mine in the Kalahari Desert" -> "Diamond mine"."""
    s = _PARENS.sub("", desc).strip()
    m = _CUT.search(s)
    if m and m.start() > 0:
        s = s[:m.start()]
    m = _PLACE.match(s)
    return m.group(1) if m else s


def _is_person(desc: str, tags) -> bool:
    head = _HEAD.split(_subject(desc), maxsplit=1)[0]
    if (m := _ANIMAL.search(head)) and m.end() == len(head) and "," not in head and not _JOB.search(head) \
            and not _job(head) and not re.search(r"\b(?:loan|card|pool) sharks?$|\bmoles?$", head, re.I):
        return False                    # "Last known Pinta Island tortoise"
    if "Biography" in tags or _BORN.search(desc):
        return True
    return bool(_LIFESPAN.search(desc) and _JOB.search(_subject(desc)))


# What people did gives them a color. The job named first decides ("lawyer and politician" is white); of several
# that start at the same word the longest wins ("chess player"). "" has no color on purpose: leaders, and artists
# and performers (undecided so far). FILTERS.md lists these groups: keep it up to date.
_FAITHS = (r"methodist|baptist|lutheran|presbyterian|unitarian|universalist|anglican|episcopal(?:ian)?|protestant|christian|"
           r"congregational(?:ist)?|calvinist|reformed|pentecostal|evangelical|adventist|mormon|nonconformist|church|puritan|quaker")
_SPORTS = (r"football|soccer|rugby|cricket|hockey|basketball|baseball|softball|volleyball|handball|tennis|golf|lacrosse|netball|"
           r"athletics|track and field|swimming|cycling|boxing|wrestling|gymnastics|racing|motorsport|skiing|skating|bowls|"
           r"kabaddi|futsal|padel|pickleball|bandy|snooker|billiards|pool|darts|floorball|goalball|boccia|croquet|shinty|p[eé]tanque|sepak takraw|pelota|"
           r"taekwondo|kung fu|aikido|badminton|squash|table tennis|water polo|polo|hurling|camogie|curling|rowing|fencing|judo|karate|sports?|olympic")
_JOBS: tuple[tuple[str, str], ...] = (
    ("W", r"lawyers?|attorneys?(?![ -]general)|barristers?|solicitors?(?![ -]general)|jurists?|judges?|magistrates?|prosecutors?|notary|"
          r"legal (?:scholars?|experts?)|(?:chief|associate|(?:supreme |high )?court) justices?|justices?(?=$|,| and)|public defenders?|(?:king|queen)['’]s counsel|"
          r"police(?:man|woman| (?:officers?|chief|commissioner|inspector|detective))|detectives?(?! (?:writer|novelist|fiction|story))|sheriff|firefighters?|lawm[ae]n|(?:fbi|dea) (?:special )?agents?|u\.?s\.? marshals?|coroners?|"
          r"clerg(?:y|yman|ymen|ywoman)|(?:arch|prince )?bishops?|cardinals?|popes?|antipope|priest(?:s|ess)?|deacon|vicar|curate|rectors?(?= )|"
          r"prelates?|abbots?|abbess|monks?|nuns?|friars?|pastors?|preachers?|(?:tele|tel)?evangelists?|clerics?|patriarchs?|muftis?|jesuits?(?=$|,| and)|apostles?|canons?(?=$|,| and)|zen masters?|reverend|chaplain|missionar(?:y|ies)|"
          r"rabbis?|imams?|ayatollah|mullah|lamas?|gurus?|saints?|martyrs?|theologians?|(?:religious|spiritual|islamic|muslim|buddhist|hindu|zen|sufi|hasidic|torah|dharma|bible) (?:leaders?|teachers?|scholars?)|"
          rf"(?:{_FAITHS}) (?:ministers?|leaders?)|ministers? of religion|religious sister|prophets?|swami|mystics?|"
          r"soldiers?|(?:military|army|naval|navy|air force|marine corps|marines?|cavalry|infantry|artillery|coast guard|militia|"
          r"staff|warrant|flying|law enforcement|submarine|raf|u[ -]boat|luftwaffe|wehrmacht) (?:officers?|personnel|commanders?|aviators?|captains?|pilots?|sailors?)|\w+(?:ish|ian|an|ese|ch) officers?|"
          r"generals?(?![ -](?:manager|secretary|practitioner|contractor|counsel|director))|(?:major|brigadier|lieutenant)[ -]generals?|"
          r"(?:vice |rear )?admirals?|colonels?|field marshals?|brigadiers?|sergeants?|lieutenants?|commanders?|marines?(?=$|,| (?:and|who)\b)|condottier[oi]|mercenar(?:y|ies)|centurions?|conquistadors?|"
          r"warlords?|warriors?|gladiators?|airm[ae]n|navy seals?|green berets?|commandos?|test pilots?|"
          r"samurai|swordsm[ae]n|knights?|crusaders?|paratroopers?|snipers?|fighter pilots?|fighter aces?|flying aces?|(?:war )?veterans?|resistance fighters?|"
          r"(?:medal of honor|victoria cross) recipients?|"
          r"physicians?|doctors?(?= |$|,)|(?<!tree )\w*surgeons?|nurses?|midwi(?:fe|ves)|dentists?|psychiatrists?|pa?ediatricians?|"
          r"pharmacists?|paramedics?|general practitioners?|veterinarians?|obstetricians?|(?:neur|cardi|onc|gyna?ec|dermat|ophthalm|path|epidemi|ur|endocrin|nephr|gastroenter|rheumat|immun|hemat|haemat|pulmon|"
          r"radi|an(?:a)?esthesi)ologists?|medical (?:doctors?|researchers?)|healers?|physiotherapists?|osteopaths?|chiropractors?|orthop(?:a)?edists?|apothecar(?:y|ies)"),
    ("U", r"\w*scientists?|\w*physicists?|\w*chemists?|mathematicians?|statisticians?|astronomers?|naturalists?|botanists?|"
          r"(?!astr|cosmet|mix)\w+ologists?|geneticists?|geographers?|cartographers?|economists?|\w*historians?|philosophers?|"
          r"scholars?|academics?|professors?|researchers?|lecturers?|teachers?|educators?|educationists?|educationalists?|schoolteachers?|"
          r"headmasters?|headteachers?|schoolmasters?|university presidents?|librarians?|archivists?|curators?|linguists?|philologists?|lexicographers?|grammarians?|orientalists?|"
          r"classicists?|theorists?|logicians?|polymaths?|folklorists?|demographers?|metallurgists?|encyclop(?:a)?edists?|ethicists?|codebreakers?|intellectuals?|antiquar(?:y|ian|ians)|"
          r"engineers?|inventors?|architects?|programmers?|(?:software|video game|game) developers?|(?:aircraft|engine|locomotive|ship|software) designers?|computer (?:scientists?|programmers?|engineers?|pioneers?)|cryptographers?|cryptanalysts?|"
          r"astronauts?|cosmonauts?|taikonauts?|surveyors?|"
          r"writers?|authors?|novelists?|poets?|poetess|essayists?|playwrights?|dramatists?|journalists?|columnists?|correspondents?|"
          r"editors?|translators?|critics?|biographers?|diarists?|chroniclers?|publicists?|memoirists?|\w*journalists?|reporters?|sportswriters?|bloggers?|ghostwriters?|newsreaders?|news anchors?|"
          r"(?:chess|go|shogi|checkers|draughts|xiangqi) (?:players?|masters?|grandmasters?)|chess \w+"),
    ("B", r"criminals?|war criminals?|murderers?|(?:serial |spree |mass |contract )?killers?|mass murderers?|hitm[ae]n|assassins?|"
          r"gangsters?|mobsters?|mafiosi|mafioso|mob boss|(?:crime|drug|mafia) (?:boss|lords?|kingpin|famil(?:y|ies)|figures?)|"
          r"drug (?:dealers?|traffickers?|smugglers?)|smugglers?|bootleggers?|drug runners?|kidnappers?|rapists?|sex offenders?|arsonists?|poisoners?|"
          r"pirates?|privateers?|buccaneers?|corsairs?|outlaws?|bandits?|highwaym[ae]n|bank robbers?|robbers?|thie(?:f|ves)|burglars?|"
          r"fraudsters?|swindlers?|con (?:artist|m[ae]n)|confidence tricksters?|forgers?|counterfeiters?|impostors?|"
          r"spy|spies|double agents?|secret agents?|intelligence (?:officers?|agents?|operatives?)|spymasters?|(?:cia|kgb|gru|nkvd|mi5|mi6|mossad|stasi|undercover) (?:officers?|agents?|operatives?|spy)|"
          r"bushrangers?|racketeers?|embezzlers?|money launderers?|hijackers?|(?:human|sex) traffickers?|yakuza(?: \w+)?|spree shooters?|mass shooters?|hangm[ae]n|"
          r"(?:nazi )?concentration camp (?:guards?|commandants?|officers?)|"
          r"terrorists?|cult leaders?|occultists?|witch(?:es)?|sorcerers?|sorceress(?:es)?|necromancers?|warlocks?|vampires?|demons?|"
          r"(?:super)?villain(?:s|ess)?|executioners?|slave (?:traders?|owners?)|slavers?|ss[- ](?:officers?|doctors?|physicians?|guards?|commanders?|members?|functionar(?:y|ies)|\w*führer)|"
          r"(?:nazi|gestapo) (?:officers?|officials?|war criminals?|doctors?|physicians?|collaborators?|spy|agents?)|"
          r"business ?(?:m[ae]n|wom[ae]n|persons?|people|executives?|magnates?|owners?|leaders?)|entrepreneurs?|industrialists?|merchants?|bankers?|"
          r"financiers?|investors?|tycoons?|(?:\w+ )?magnates?|venture capitalists?|hedge fund managers?|(?:\w+ )?proprietors?|restaurateurs?|hoteliers?|publishers?|"
          r"(?:\w+ )?traders?|ship ?owners?|brewers?|(?:\w+ )?manufacturers?|"
          rf"(?!(?:{_SPORTS}) )(?:\w+ )?executives?|chief executives?(?: officer)?|ceo|property developers?|real estate developers?|(?:stock|art|arms) (?:brokers?|dealers?)|stockbrokers?|billionaires?"),
    ("G", r"\w*(?:foot|basket|base|hand|volley|net|soft)ballers?|cricketers?|athletes?|sports?(?:m[ae]n|wom[ae]n|persons?|people)|"
          r"matadors?|bullfighters?|toreros?|windsurfers?|skydivers?|luchador(?:as?|es)?|mountain bikers?|ice dancers?|(?:ufc|mma) fighters?|orienteers?|"
          r"(?:bull|rodeo|horse) riders?|racehorse trainers?|horse trainers?|olympic (?:champions?|(?:gold |silver |bronze )?medall?ists?)|"
          r"merchant (?:navy|marine|seam[ae]n|mariners?|sailors?)(?: \w+)?|"
          r"olympians?|paralympians?|(?:runners?|sprinters?|hurdlers?|jumpers?|throwers?|putters?|vaulters?)|shot[ -]putters?|"
          r"race ?walkers?|decathletes?|heptathletes?|triathletes?|biathletes?|pentathletes?|swimmers?|divers?|rowers?|canoeists?|kayakers?|"
          r"hurlers?|sailors?|yachtsm[ae]n|surfers?|cyclists?|boxers?|kickboxers?|wrestlers?|sumo \w+|judokas?|karatekas?|martial artists?|mixed martial artists?|"
          r"fencers?|archers?|weightlifters?|powerlifters?|bodybuilders?|strongm[ae]n|gymnasts?|golfers?|jockeys?|equestrians?|"
          r"(?:\w+ )?skaters?|skateboarders?|\w*skiers?|snowboarders?|lugers?|bobsledders?|curlers?|bowlers?|snooker \w+|darts? \w+|"
          r"(?:sports?|sport) shooters?|(?:racing|race car|rally|racecar|formula one|nascar|stock car) drivers?|drag racers?|\w* ?racers?|(?:motorcycle|speedway|motocross|bmx) (?:\w+ )?riders?|"
          r"(?:quarter|full|half|corner|running |defensive |line)[ -]?backs?|linebackers?|tight ends?|place ?kickers?|punters?|(?:defensive|offensive) (?:ends?|tackles?|linem[ae]n|guards?)|"
          r"shortstops?|(?:first|second|third) basem[ae]n|(?:point|shooting) guards?|(?:power|small) forwards?|wicket[ -]?keepers?|batsm[ae]n|wide receivers?|pitchers?|catchers?|outfielders?|infielders?|goalkeepers?|goaltenders?|"
          rf"(?:{_SPORTS}) (?:\w+ ){{0,2}}?(?:players?|coach(?:es)?|managers?|umpires?|referees?|officials?|executives?|administrators?|trainers?|captains?|practitioners?|competitors?|forwards?|defenders?|midfielders?|defencem[ae]n|defensem[ae]n|wingers?|strikers?|centres?|centers?|hookers?|props?|locks?|safety|kickers?|guards?)|"
          r"coach(?:es)?|referees?|umpires?|wushu practitioners?|"
          r"(?:polar )?explorers?|adventurers?|navigators?|mountaineers?|(?:rock |mountain )?climbers?|alpinists?|mountain guides?|hikers?|"
          r"farmers?|ranchers?|planters?|gardeners?|horticultur(?:al)?ists?|horticulturalists?|agronomists?|foresters?|agricultural (?:workers?|labou?rers?)|winemakers?|beekeepers?|"
          r"fisherm[ae]n|hunters?|trappers?|frontiersm[ae]n|cowboys?|conservationists?|environmentalists?|park rangers?|zookeepers?|falconers?|whalers?|anglers?|shepherds?|lumberjacks?|mountain m[ae]n|tree surgeons?"),
    ("", r"politicians?|politic\w+ (?:leaders?|figures?|activists?|advis[eo]rs?|consultants?|strategists?|operatives?)|states(?:man|men|woman|person)|presidents?|vice[ -]presidents?|"
         r"(?:\w+ )?ministers?|premiers?|chancellors?|governors?(?:[ -]general)?|lieutenant[ -]governors?|mayors?|mayoress|senators?|congress(?:man|woman)|councill?ors?|legislators?|"
         r"members? of (?:the )?(?:\w+ )?(?:parliament|congress|legislature)|parliamentarians?|"
         r"kings?|queens?|emperors?|empress(?:es)?|monarchs?|sovereigns?|pharaohs?|sultans?|sultana|caliphs?|shahs?|khans?|tsars?|tsarina|maharajas?|rajas?|"
         r"emirs?|sheikhs?|rulers?|regents?|viceroys?|princes?|princess(?:es)?|dukes?|duchess(?:es)?|earls?|counts?|countess(?:es)?|barons?|baroness(?:es)?|"
         r"baronets?|viscounts?|viscountess|marquess|margraves?|landgraves?|nobles?|noble(?:man|men|woman|women)|aristocrats?|peers?|peeress|lords?|royalty|"
         r"dictators?|(?:\w+ )?leaders?|chieftains?|(?:tribal |paramount )chiefs?|revolutionar(?:y|ies)|activists?|suffragettes?|suffragists?|"
         r"trade unionists?|(?:union|labou?r) (?:leaders?|organi[sz]ers?)|diplomats?|ambassadors?|consuls?|envoys?|(?:colonial |public )?administrators?|"
         r"civil servants?|(?:government )?officials?|bureaucrats?|(?:attorney|solicitor|governor|consul|director|secretary|postmaster|surgeon|auditor|inspector)[ -]generals?|"
         r"secretar(?:y|ies)|first lady|consorts?|courtiers?|"
         r"actors?|actress(?:es)?|(?:\w+ )?(?:directors?|producers?)|filmmakers?|(?:film|sound|music|video) editors?|screenwriters?|cinematographers?|animators?|comedians?|entertainers?|"
         r"(?:\w+ )?presenters?|(?:\w+ )?broadcasters?|\w*casters?|(?:\w+ )?commentators?|(?:\w+ )?announcers?|(?:television|tv|reality|talent show) judges?|television personalit(?:y|ies)|(?:\w+ )?personalit(?:y|ies)|youtubers?|influencers?|(?:disc |radio )jockeys?|djs?|"
         r"singers?|rappers?|musicians?|songwriters?|composers?|lyricists?|conductors?|(?:sound|audio|recording|mixing|mastering) engineers?|instrumentalists?|"
         r"(?:guitar|bass|piano|violin|cello|drum|trumpet|horn|saxophone|harp|flute|organ|banjo|sitar|tabla|keyboard|double bass|harmonica|tuba|trombone|clarinet|oboe|bassoon|viola|lute|fiddle|accordion|percussion|pipa|koto|erhu|sarod|veena|"
         r"bansuri|oud|mandolin|ukulele|bagpipes?|shamisen|shakuhachi|theremin|poker|bridge|"
         r"blackjack|backgammon|e[ -]?sports?|video game|quiz|professional video game) (?:players?|personalit(?:y|ies))|"
         r"(?:music(?:al)?|theatre|theater|art|film) (?:artists?|teachers?|educators?|managers?|executives?)|(?:record|television|media|film|music|radio) producers?|"
         r"artists?|painters?|sculptors?|illustrators?|cartoonists?|(?:\w+ )?photographers?|printmakers?|engravers?|potters?|ceramicists?|(?:\w+ )?designers?|"
         r"(?:ballet|dance|drama|acting|singing|voice|vocal|piano|violin) teachers?|(?:vocal|voice|singing|acting|dialect|drama|dance|life|dating|speech|business|executive) coach(?:es)?|"
         r"(?:bounty|nazi|witch|vampire|demon|ghost|monster|treasure|fossil|autograph) hunters?|pirate radio \w+|dancers?|ballerinas?|choreographers?|models?|fashion \w+|(?:\w+ )?chefs?|magicians?|stunt (?:performers?|m[ae]n)|circus \w+|drag queens?|beauty (?:queens?|pageant)|"
         r"(?:\w+ )?bands?|(?:\w+ )?duos?|(?:\w+ )?groups?"),
)
_JOB_COLORS = tuple((c, _words(p)) for c, p in _JOBS)
# "Spy novelist", "criminal lawyer": the word before only says what kind.
_KIND_OF = re.compile(r" (?:novelists?|writers?|authors?|fiction|story|radio|hunters?|historians?|scholars?|lawyers?|law|defen[sc]e|justice|"
                      r"psychologists?|profilers?|investigators?|films?|navy|marine|seam[ae]n|mariners?|sailors?|journalists?|reporters?)\b", re.I)
# "Murder victim", "Doctor's wife": not what they did themselves.
_NOT_THEIR_JOB = _words(r"victims?|survivors?|suspects?|accusers?|whistleblowers?|hostages?|widows?|"
                        r"\w+['’]s (?:wife|husband|son|daughter|mother|father|brother|sister|widow)")
_SERVED = re.compile(r"^(?:[\w-]+ ){0,3}?(?:officers?|captain|sailors?|pilots?|aviators?|member|service(?:m[ae]n|wom[ae]n)) (?:in|of|with) (?:the )?"
                     r"(?:[\w.'’-]+ ){0,4}?(?:army|navy|marines|marine corps|air force|coast guard|luftwaffe|wehrmacht|resistance)\b|"
                     r"^(?:\w+ )?founder of (?:islam|buddhism|christianity|sikhism|jainism|taoism|hinduism|the bah\w+[\w'’]* faith|zoroastrianism|mormonism)\b|"
                     r"^recipient of the (?:victoria cross|medal of honor)|^marshal of (?:france|the)\b", re.I)
_OF_NAMES = re.compile(r"\bhall of fame\b|\bdoctors? of \w+|\barchitects? of the\b", re.I)
_CHURCH_OF = re.compile(r"\bChurch of (?:the )?[A-Z]\w+")
_JOB_TAGS = {"Football": "G", "American football": "G", "National Football League": "G", "College football": "G", "Baseball": "G",
             "Basketball": "G", "Ice Hockey": "G", "Field hockey": "G", "Cricket": "G", "Rugby league": "G", "Rugby union": "G",
             "Athletics": "G", "Running": "G", "Cycling": "G", "Swimming": "G", "Tennis": "G", "Golf": "G", "Boxing": "G",
             "Martial arts": "G", "Mixed martial arts": "G", "Professional wrestling": "G", "Gymnastics": "G", "Figure Skating": "G",
             "Skiing and Snowboarding": "G", "Rowing": "G", "Olympics": "G", "Mathematics": "U", "Physics": "U", "Chemistry": "U",
             "Astronomy": "U", "Philosophy": "U", "Saints": "W"}
_NO_PERSON = re.compile(r"^(?:topics referred to|(?:wikimedia )?disambiguation|(?:[\w-]+ ){0,2}?(?:surnames?|(?:given|family|first|last) names?)\b|"
                        r"names?(?: list|$|,| \())", re.I)
_TALE = _words(r"fictional|legend|legendary|legends|folklore|mythology|mythical")


def _job(text: str) -> tuple[str, str, int] | None:
    """(color or "", job, where it ends) of the first job named in this text; None if there is none."""
    best = None
    for color, pat in _JOB_COLORS:
        for m in pat.finditer(text):
            if color == "B" and _KIND_OF.match(text, m.end()):
                continue
            if best is None or (m.start(), -m.end()) < best[0]:
                best = ((m.start(), -m.end()), (color, m.group(0).lower(), m.end()))
            break
    return best[1] if best else None


def _job_text(desc: str) -> str:
    """The part of a description that says what someone was: "Church of England priest in Kent" -> "Church priest"."""
    text = _CHURCH_OF.sub("Church", _OF_NAMES.sub("", _PARENS.sub("", desc))).strip()
    text = _HEAD.split(_CUT.split(text, maxsplit=1)[0], maxsplit=1)[0]
    parts = re.split(r"(,\s*|\s+and\s+)", text)
    return "".join(x for x in parts if not _NOT_THEIR_JOB.search(x)).replace("-", " ").strip(" ,")


def _job_affinity(title: str, desc: str, tags, a: Affinity) -> Affinity:
    """The color of a person, by what they did. Without a job, `a` stays as it is; gods keep their color."""
    if a.colors and not a.people:
        return a
    if desc.startswith("Head of the Catholic Church"):
        job = ("W", "pope", 0)
    elif m := _SERVED.search(desc):
        job = ("W", m.group(0).lower(), 0)
    else:
        job = _job(_job_text(desc))
    if not job and not _NOT_THEIR_JOB.search(desc) and (m := _TITLE_NOTE.search(title)):
        job = _job(m.group(1))
    if job:
        color, name, _ = job
        return replace(a, colors={color: Score(EXACT, DESC_POINTS)} if color else {},
                       reasons={color: ("job: " + name,)} if color else {})
    if a.people and not _NOT_THEIR_JOB.search(desc):
        found = {c: t for t in sorted(tags) if (c := _JOB_TAGS.get(t))}
        if len(found) == 1:                 # nothing but a sport or a science to go by
            (color, tag), = found.items()
            return replace(a, colors={color: Score(WIDER, TAG_POINTS)}, reasons={color: (f"tag: {tag}",)})
    return a


# Things that happened (or happen, like a yearly race): these only go on instants and sorceries.
_HAPPENED = (
    r"battles?|(?<!cold )wars?|sieges?|invasions?|(?:military |armed |political |border |ethnic |diplomatic )?(?:conflicts?|crisis|crises|"
    r"confrontations?|standoffs?)|skirmish(?:es)?|raids?|ambush(?:es)?|"
    r"(?:military|naval|covert|rescue|aerial|bombing|special|political|election|presidential) (?:operations?|campaigns?|offensives?|engagements?|actions?|missions?)|"
    r"landing operations?|(?:moon|lunar|crewed|amphibious) landings?|blockades?|re-?conquests?|crusades?|"
    r"ethnic cleansing|(?:forced|mass) (?:relocations?|deportations?|migrations?)|conflagrations?|dust storms?|"
    r"landing missions?|carnivals?|(?:mass )?starvation|gold rush(?:es)?|championship games?|legal proceedings|"
    r"protest movements?|economic depressions?|marathons?|(?:space|shuttle|lunar) missions?|"
    r"offensives?|airstrikes?|rebellions?|revolutions?|revolts?|uprisings?|insurrections?|insurgenc(?:y|ies)|mutin(?:y|ies)|coups?(?: d['’][ée]tat)?|riots?|"
    r"protests?|demonstrations?|(?:labou?r |general |hunger )?strikes?(?! zone)|massacres?|genocides?|assassinations?|murders?|killings?|"
    r"executions?|lynchings?|(?:terror(?:ist)? |suicide |arson |knife |cyber)?attacks?|bombings?|shootings?|stabbings?|hijackings?|kidnappings?|"
    r"abductions?|robber(?:y|ies)|heists?|disappearances?|scandals?|incidents?|(?:political )?affairs?|"
    r"disasters?|accidents?|crash(?:es)?|collisions?|derailments?|shipwrecks?|sinkings?|explosions?|(?:wild|bush|forest )?fires?|floods?|"
    r"hurricanes?|typhoons?|(?:tropical |extratropical )?(?:cyclones?|storms?)|tornado(?:e?s)?|tornado outbreaks?|blizzards?|heat ?waves?|droughts?|"
    r"famines?|earthquakes?|tsunamis?|landslides?|rockslides?|avalanches?|(?:volcanic )?eruptions?|(?:solar |lunar )?eclipses?|"
    r"epidemics?|pandemics?|outbreaks?|(?:\w+ )?events?(?: results)?|"
    r"elections?|by-elections?|referendums?|referenda|coronations?|weddings?|funerals?|(?:\w+ )?ceremon(?:y|ies)|inaugurations?|"
    r"trials?|expeditions?|voyages?|evacuations?|space ?flights?|space missions?|"
    r"conferences?|symposi(?:um|a)|(?:diplomatic|summit) meetings?|festivals?|expositions?|world'?s fairs?|exhibitions?(?! (?:cent|hall|building))|"
    r"parades?|(?:concert )?tours?|concerts?|tournaments?|championships?|(?:\w+ )?competitions?|contests?|olympics|(?:olympic|commonwealth|asian) games|"
    r"(?:horse|auto|motor|cycling|road|sailing|endurance|foot|boat|bicycle|car|yacht|stakes|fell|ski|trail|speedway) ?races?|(?:football|lacrosse|all-star|cricket|tennis|chess|boxing|rugby|basketball|baseball|"
    r"hockey|college football|bowl)(?: union| league)? (?:games?|match(?:es)?)|(?:competition |championship |tournament )?seasons?")
_EVENT = _things(_HAPPENED, _NEXT + r"|results|held|hosted")
_CONCEPT = re.compile(rf"(?:{_HAPPENED})", re.I)       # "War", "Festival": the idea, not something that happened
_EVENTS_OF = _words(r"(?:series|waves?|string|spate|sequence|set|group) of (?:[\w-]+ ){0,3}?(?:" + _HAPPENED + r")")
_EVENT_TITLE = re.compile(r"^\d{3,4} in |\bat the (?:\d{4} |[IVXLC]+ )|^\d{4}\b.*\b(?:Games|Cup|Open|Grand Prix|Bowl|Horse Show)\b|\bWorld (?:\w+ )?Championships? \d{4}\b", re.I)
# Well-known events are often described loosely ("1789-1799 sociopolitical change in France"), but named plainly.
_EVENT_NAME = re.compile(
    r"^(?:the )?(?:[\w'’.-]+ ){0,3}?(?:battle|siege|sinking|assassination|murder|killing|bombing|invasion|storming|burning|"
    r"evacuation|partition|defenestrations?) of |"
    r"^(?:the )?great (?:[\w'’-]+ )?(?:fire|famine|plague|flood) of |"
    r"\s(?:war|revolution|rebellion|uprising|revolt|mutiny|crusade|massacre|invasion|incident|disaster|crisis|plot|riots?|"
    r"protests?|earthquake|famine|pandemic|landings|trials?|conference|gold rush)$", re.I)
_EVENT_NAME_DATED = re.compile(r"^(?:the )?(?:fall|congress|destruction|death|surrender|liberation) of |^(?:the )?(?:(?:meiji|bourbon|stuart|kenmu) restoration|(?:prague|arab|croatian|beijing|seoul) spring)$", re.I)
# "1930 British Lions tour to New Zealand", "Athletics at the 1991 Mediterranean Games", "2016 Wollongong state by-election"
_EVENT_YEARLY = re.compile(r"^\d{4}(?:[–-]\d{2,4})? .*\b(?:tour|by-election|election|championships?|games|cup|open|grand prix|bowl|marathon|horse show|race|final|festival)"
                           r"(?:$| (?:to|of|in|at|for|[–-])\s)|\bat the \d{4} .*\b(?:games|olympics|championships?|cup)\b", re.I)
_YEAR = re.compile(r"\b\d{3,4}s?\b")
_NAMED_AFTER = _words(r"memorials?|monuments?|museums?|parks?|cemeter(?:y|ies)|sites?|buildings?|streets?|villages?|towns?|"
                      r"communit(?:y|ies)|ships?|compan(?:y|ies)|organi[sz]ations?|part(?:y|ies)|teams?|theor(?:y|ies)|concepts?|"
                      r"doctrines?|terms?|magazines?|websites?|statues?|sculptures?|reliefs?|books?|articles?|cocktails?|"
                      r"roller coasters?|rides?|brands?|genres?|styles?|types?|forms?")
_SHOW = _words(r"(?:tv|television|web|radio|anime|drama) (?:series|show|season|program(?:me)?)|"
               r"episodes?|fictional")


def _is_event(title: str, desc: str) -> bool:
    if title.startswith(("List of ", "Lists of ")) or _WORK_TITLE.search(title) or _SHOW.search(desc):
        return False
    text = _PARENS.sub("", desc).strip()
    if not text:
        return bool(_EVENT_TITLE.search(title) or _EVENT.search(_subject(title)))
    if " " not in title and _CONCEPT.fullmatch(title):
        return False
    subject = _subject(desc)
    head = _HEAD.split(subject, maxsplit=1)[0]
    if _EVENT.search(head) or _EVENTS_OF.search(text):
        return True
    if _WORK.search(desc) or _NAMED_AFTER.search(head):
        return False
    return bool(_EVENT_NAME.search(_PARENS.sub("", title)) or _EVENT_YEARLY.search(title) or (_EVENT_NAME_DATED.search(title) and _YEAR.search(desc)))


def _living(title: str, desc: str, tags) -> str:
    """"animal", "person" or "": what the article itself is about, not a place, work or illness of theirs."""
    if title.startswith(("List of ", "Lists of ")):
        return ""
    text = _PARENS.sub("", desc).strip()
    m = _TAXON_ANIMAL.search(text)
    if m and not _NO_ANIMAL.search(text[:m.end()]):
        return "animal"
    if tags & _ANIMAL_TAGS and (not text or _TAXON.search(text)) and not _NO_ANIMAL.search(text):
        return "animal"
    if tags & _ANIMAL_TAGS and _ANIMAL.fullmatch(title.strip()):       # "Hornet": "Largest of the eusocial wasps"
        return "animal"
    if m := _TITLE_NOTE.search(title):              # "Secretariat (horse)", "Thor (character)"
        if _ANIMAL.search(m.group(1)):
            return "animal"
        if _PEOPLE.search(m.group(1)) and not _WORK_TITLE.search(title):
            return "person"
    head = _HEAD.split(_subject(desc), maxsplit=1)[0]
    if _ANIMAL.search(head) and not _NO_ANIMAL.search(head):
        return "animal"
    if _PEOPLE.search(head) and not _NOT_PEOPLE.search(head):
        of = re.match(r"(?:[\w-]+ ){0,2}famil(?:y|ies) of (.*)", desc, re.I)
        if not of or _job(of.group(1)) or re.search(r"\b(?:people|descent|origin|nobility|dynasty)\b", desc):      # not "Family of operating systems"
            return "person"
    if re.match(r"(?:People|Persons|Citizens|Residents|Inhabitants|[A-Z]\w+(?:ans|ese|ish)) of (?:[\w-]+ ){1,3}(?:birth|descent|ancestry|origin|heritage)\b", desc):
        return "person"
    if _TALE.search(desc) and not _WORK_TITLE.search(title):        # "Fictional detective created by ..."
        text = _job_text(desc)
        if (job := _job(text)) and job[2] == len(text):
            return "person"
    if re.fullmatch(r"(?:[\w-]+ )?(?:communit(?:y|ies)|castes?)", head, re.I) and not tags & _PLACE_TAGS and (
            "Ethnic groups" in tags or re.search(r"\b(?:India|South Asia|Pakistan|Nepal|Sri Lanka|Bangladesh)\b", desc)):
        return "person"
    return ""


# Municipalities, parts of them and the districts around them: these go on any land, but on nothing else.
# Regions, states and countries are not meant, nor ruins of towns (black) or holy cities (white).
_TOWN_NEXT = r"and|or|that|which|known|located|situated|formerly|now|founded|established|incorporated"
_TOWNS = _things(
    r"villages?|towns?|cit(?:y|ies)|communes?|comun[ei]s?|municipalit(?:y|ies)|suburbs?|exurbs?|neighbou?rhoods?|hamlets?|"
    r"townships?|boroughs?|megacity|metropolis|conurbation|ortsteil|stadtteil|frazion[ei]|barangays?|barrios?|gminas?|"
    r"(?:unincorporated|rural|urban|residential|farming|fishing|mining|gated|planned|bedroom|suburban|coastal|island|beach|"
    r"resort|agricultural|first nations?|inuit) communit(?:y|ies)|community areas?|census[- ]designated places?|"
    r"(?:populated|inhabited) places?|(?:human|urban|rural|urban-type|work|informal|squatter|former|jewish|israeli|small|dispersed) settlements?|"
    r"(?:urban|rural|dispersed rural|populated) (?:localit(?:y|ies)|areas?)|(?:unorganized|unincorporated) territor(?:y|ies)|"
    r"(?:village|town) development committees?|union councils?|local government areas?|"
    r"municipal (?:units?|districts?|boroughs?|arrondissements?)|county seats?|county towns?|civil parish(?:es)?|municipal seats?|myeon|eup|territorial authorit(?:y|ies)|gram panchayats?|"
    r"regenc(?:y|ies)|partidos?|planning areas?|khet|tambons?|mukims?|hromadas?|corregimientos?|council areas?|hill stations?|selo|thanas?|kecamatan|"
    r"samtgemeinde|verbandsgemeinde|townlands?|special wards?|rion[ei]|(?:residential|inner[- ]city|urban) areas?|"
    r"(?:city|town|state|federal|national|provincial|regional|district|administrative|former) capitals?|kibbutz(?:im)?|moshav(?:im)?|shtetl", _TOWN_NEXT)
# The whole subject has to be one of these: "District in Iran", but not "School district in Ohio".
_TOWN_MOD = (r"(?:(?:former|administrative|rural|urban|metropolitan|city|inner|outer|central|coastal|residential|small|large|largest|"
             r"historical|second-level|third-level|autonomous|non-metropolitan|suburban|inner-city|affluent|upscale|business|"
             r"red-light|shopping|financial|entertainment|most populous|\d+(?:st|nd|rd|th)) )*")
_DISTRICT = re.compile(rf"{_TOWN_MOD}(?:districts?|sub-?districts?|count(?:y|ies)|parish(?:es)?|arrondissements?|cantons?|raions?|tehsils?|"
                       r"talukas?|taluks?|upazilas?|woredas?|wards?|prefecture-level division|capital|municipal area|settlements?)", re.I)
_NAMED_DISTRICT = re.compile(r"(?:[^\W\d_a-z][\w'’-]* ){1,2}[Dd]istrict")                              # "Warsaw district"
_OTHER_DISTRICT = _words(r"school|electoral|judicial|police|fire|historic|congressional|legislative|senate|water|park|health|lakes?|peak|"
                         r"transit|federal|court|council|special|conservation|improvement|utility|hospital|library")
_AREA_OF_CITY = re.compile(r"(?:Area|Part) (?:of|in) (?:(?:the|north|south|east|west|central|inner|\w+ern) )*[^\W\d_a-z][\w'’ -]*, [^\W\d_a-z]")
_VAGUE = re.compile(rf"{_TOWN_MOD}(?:places?|communit(?:y|ies)|localit(?:y|ies))", re.I)           # "Place in Hungary"
_PART = re.compile(rf"{_TOWN_MOD}(?:areas?|parts?|quarters?|sections?|sectors?|divisions?)", re.I)    # needs the tag as well
_CITY_STATE = _words(r"city-states?|microstate|(?:island )?country|special administrative region|seat of government")    # with the tag
_NOT_TOWN = _words(r"fictional|fictitious|legendary|mythical|mythological|mythic|biblical|imaginary|hol(?:y|iest)|sacred|roman catholic|catholic|"
                   r"anglican|ecclesiastical|sister|legal|divorce|autonomous communit(?:y|ies)|archa?eological")
_SERVING = re.compile(r"\s(?:serving|representing|covering|serves|for|connecting|linking|named|called|owned|run|operated|"
                      r"dedicated|belonging|adjacent|next)\s|(?<!and)\sthe\s", re.I)
_ABOUT_TOWN = _words(r"history|histories|timeline|geography|economy|demographics|culture|politics|government|mayors?|transport(?:ation)?|"
                     r"education|architecture|sports?|flag|seal|coat of arms|council|halls?|police|tourism|climate|media|railway|"
                     r"stations?|streets?|roads?|bridges?|parks?|squares?|schools?|church|airport|stadium|buildings?|towers?|"
                     r"houses?|hotels?|museums?|district courts?|markets?|skyline|neighbou?rhoods in|"
                     r"cities|towns|villages|urban|status|alliance|idiot|freedom")


def _is_town(title: str, desc: str, tags) -> bool:
    """A municipality or the like, not something in one, serving one or about one."""
    if title.startswith(("List of ", "Lists of ")) or _WORK_TITLE.search(title):
        return False
    text = _PARENS.sub("", desc).strip()
    if not text:
        return bool(tags & _PLACE_TAGS) and not tags & _WORK_TAGS and not _ABOUT_TOWN.search(title)
    if _NOT_TOWN.search(text) or _SHOW.search(text):
        return False
    head = _SERVING.split(_HEAD.split(_subject(desc), maxsplit=1)[0], maxsplit=1)[0]
    if _HISTORIC.search(head) or _ANCIENT.search(head):
        return False
    parts = [p.strip() for p in re.split(r",|;|\sand\s", head)]
    first = parts[0]
    if _TOWNS.search(head):
        return True
    if any(_DISTRICT.fullmatch(p) or _NAMED_DISTRICT.fullmatch(p) for p in parts) and not _OTHER_DISTRICT.search(text):
        return True
    if _AREA_OF_CITY.match(text) or re.match(r"(?:\w+ )?[Ll]ocality of [A-Z]", text):
        return True
    if _VAGUE.fullmatch(first):
        return bool(tags & _PLACE_TAGS) or text[len(first):].startswith(" in ")
    if first.lower() == "quarter" and re.match(r"Quarter of [A-Z]", text):
        return True
    return bool(tags & _PLACE_TAGS and (_PART.fullmatch(first) or _CITY_STATE.search(text)))


# --- things that fly, vehicles and the places vehicles need
_FLYING = _words(
    r"(?:\w+)?birds?|(?:mega|micro|fruit |vesper )?bats?|flying fox(?:es)?|moths?|butterfl(?:y|ies)|(?:\w+)?fl(?:y|ies)|(?:bumble)?bees?|wasps?|"
    r"hornets?|insects?|(?:true )?bugs?|beetles?|weevils?|mosquito(?:e?s)?|midges?|gnats?|cicadas?|grasshoppers?|locusts?|crickets?|"
    r"flying (?:mammals?|reptiles?)|finch(?:es)?|wrens?|sparrows?|kingfishers?|hummingbirds?|mantis(?:es)?|mantids?|ladybirds?|ladybugs?|lacewings?|thrips|aphids?|termites?|ants?|cockroach(?:es)?|"
    r"owls?|eagles?|hawks?|falcons?|vultures?|parrots?|pigeons?|doves?|ducks?|geese|goose|swans?|gulls?|songbirds?|raptors?|pterosaurs?|pterodactyls?")
_FLYING_TAGS = frozenset({"Birds", "Insects", "Lepidoptera", "Beetles"})
_FLIGHTLESS = _words(r"flightless|wingless|struthio|dromaius|casuarius|apteryx|aepyornis|mullerornis|dinornis|spheniscus|eudyptes|pygoscelis|"
                     r"aptenodytes|hesperornis|phorusrhac\w+|kagu|weka|takah[eē]|k[aā]k[aā]p[oō]|penguins?|ostrich(?:es)?|emus?|kiwis?|cassowar(?:y|ies)|rheas?|moas?|ratites?|elephant birds?|"
                     r"dodo|great auk|(?<!prairie )chickens?|(?:domestic|breeds? of(?: domestic)?) turkeys?|domestic turkeys?|"
                     r"fleas?(?! beetles?)|lice|louse(?! fl(?:y|ies))|silverfish")
_ANY_CREATURE = _words(_CREATURES + "|" + r"hornets?|finch(?:es)?|wrens?|sparrows?|kingfishers?|hummingbirds?|mammoths?|flying (?:mammals?|reptiles?)|"
                       r"\w+fl(?:y|ies)|\w+birds?|mantis(?:es)?|midges?|gnats?|locusts?|hawks?|falcons?|vultures?|doves?|swans?|gulls?")
_NOT_ITSELF = re.compile(r"\s(?:that|which|known|used|bred|including|parasitic|parasiti[sz]ing|infecting|infesting|feeding|related|resembling|mimicking)\s", re.I)

# What moves
_AIRCRAFT = (
    r"(?:\w+)?aircraft|air ?planes?|aeroplanes?|airliners?|jetliners?|(?:fighter|attack|spy|passenger|cargo|transport|war|sea|float|sail|bi|mono|tri|ski)[ -]?planes?|"
    r"(?:business|private|jumbo|fighter|regional|passenger|executive|military|light|trainer) jets?|jet (?:fighters?|trainers?|bombers?)|"
    r"(?:heavy|medium|light|strategic|tactical|dive|torpedo|stealth|night|naval|interceptor|fast|supersonic|escort|multirole|stealth multirole|air superiority) "
    r"(?:fighters?|bombers?)|fighter-bombers?|(?:\w+ )?helicopters?|(?:military |hang |training )?gliders?|paragliders?|flying boats?|airships?|zeppelins?|blimps?|"
    r"(?:hot[ -]air|gas|observation|barrage) balloons?|auto ?gyros?|gyrocopters?|gyroplanes?|rotorcraft|tiltrotors?|(?:\w+ )?drones?|"
    r"unmanned aerial vehicles?|UAVs?|ultralights?|(?:\w+)?spacecraft|spaceplanes?|space (?:shuttles?|probes?|capsules?|stations?|telescopes?)|"
    r"(?:\w+ )?orbiters?|launch vehicles?|(?:[\w-]+ )?rockets?|(?:nano|micro|cube)satellites?|cubesats?|"
    r"(?:artificial|communications?|weather|military|reconnaissance|navigation|earth observation|scientific|research|television|broadcasting|"
    r"meteorological|telecommunications?|spy|remote sensing|imaging) satellites?")
_VEHICLES = (
    r"(?<!investment )(?<!purpose )(?<!financial )(?<!funding )(?:motor |land |armou?red |military |electric |off-road |all-terrain |utility |amphibious |tracked |combat |fighting |recovery |concept )?vehicles?|"
    r"(?<!cable )(?<!playing )cars?|automobiles?|sports ?cars?|supercars?|hatchbacks?|sedans?|saloons?(?= (?:car|produced|built|manufactured))|coup[eé]s?|roadsters?|"
    r"microcars?|grand tourers?|(?:sport|motor|dirt|mountain|touring|racing) bikes?|freighters?|minivans?|vans?|SUVs?|crossovers?|limousines?|taxicabs?|pickups?|trucks?|lorr(?:y|ies)|tractors?|(?<!data )(?<!computer )(?<!serial )bus(?:es)?|"
    r"minibus(?:es)?|trolleybus(?:es)?|motor ?cycles?|motorbikes?|scooters?|mopeds?|(?:motor)?bicycles?|tricycles?|velomobiles?|snowmobiles?|"
    r"(?<!think )(?<!fish )(?<!water )(?<!septic )(?<!storage )(?<!fuel )(?<!gas )(?<!oil )(?<!shark )tanks?|tankettes?|tank destroyers?|"
    r"self-propelled (?:\w+ )?(?:guns?|howitzers?|artillery)|(?:armou?red )?personnel carriers?|half-tracks?|bulldozers?|"
    r"(?:\w+ )?locomotives?|railcars?|railbus(?:es)?|trainsets?|(?:electric |diesel )?multiple[ -]units?|(?:railway|railroad|passenger|freight|"
    r"tram|sleeping|dining) (?:cars?|carriages?|wagons?)|trams?|streetcars?|(?:\w+ )?trains?|rolling stock|"
    r"(?:\w+)?ships?|(?:\w+)?boats?|(?<!blood )(?<!pressure )(?<!cooking )(?<!drinking )(?<!ceramic )vessels?|(?:aircraft|escort|bulk|helicopter) carriers?|"
    r"(?:battle|light |heavy |armou?red |protected |auxiliary )?cruisers?|destroyers?|(?:destroyer )?escorts?(?= (?:built|of))|frigates?|corvettes?|submarines?|submersibles?|"
    r"U-boats?|dreadnoughts?|pre-dreadnoughts?|ironclads?|minesweepers?|minelayers?|sloops?(?:-of-war)?|brigs?|brigantines?|schooners?|barques?|barquentines?|"
    r"galleons?|galleys?|triremes?|longships?|clippers?|ketch(?:es)?|cutters?|yachts?|dingh(?:y|ies)|catamarans?|canoes?|kayaks?|ferr(?:y|ies)|steamers?|"
    r"paddle steamers?|trawlers?|tugs?|barges?|junks?|dhows?|icebreakers?|(?:ocean |passenger )?liners?|(?:oil |fleet )?tankers?|hovercraft|hydrofoils?|landing craft|watercraft|"
    r"third-rates?|(?:first|second|fourth|fifth|sixth)-rates?|ships? of the line|"
    r"chariots?|(?:horse-drawn |stage)?coach(?:es)?(?= (?:used|drawn))|stagecoach(?:es)?|carriages?|carts?|wagons?|sleds?|sleighs?|rickshaws?")
_MADE = (r"and|or|that|which|built|used|operated|launched|sunk|scuttled|wrecked|produced|manufactured|designed|developed|made|introduced|converted|"
         r"commissioned|lost|preserved|owned|class(?:es)?|types?|models?|series|famil(?:y|ies)|prototypes?|variants?|concepts?|project|proposals?|design|"
         r"(?!speed|feed|seed|shed|bed|need)[a-z]+ed|(?:special|specifical|original|previous|former|current|primari|main|partial|full)ly|"
         r"flown|driven|held|drawn|sent|capable|able|using|carrying|without")
# These say "spacecraft" or "aircraft" only together with the tag: moons are satellites too.
_IN_SPACE = _things(r"satellites?|rovers?|landers?|impactors?|launch systems?|(?:\w+ )?space observator(?:y|ies)|(?:space )?observator(?:y|ies)|space planes?", _MADE)
_IN_AIR = _things(r"bombers?|interceptors?|jets?|balloons?|fighters?", _MADE)
_SPACE_NOTE = re.compile(r"\((?:spacecraft|satellite|space probe|rover|rocket|rocket family)\)$", re.I)
_TO_FLY = _words(r"flying (?:vehicle|machine)|able to fly|designed to fly")
_NOT_REAL = _words(r"toy|miniature|scale models?|physical model|slot|model kit")
_WEAPON = _words(r"air-to-\w+|surface-to-\w+|unguided|artillery|military rockets?|anti-\w+")
_OBJECT = re.compile(r"\b\w+ing (?:an?|the)\s|^(?:person|people|someone|act|practice|process)\b", re.I)     # "Riding a bicycle"
_AIRCRAFT_HEAD, _VEHICLE_HEAD = _things(_AIRCRAFT, _MADE), _things(_VEHICLES, _MADE)
# These name other things as well ("Transparent tank of water", "Organic vessel"): alone they need a tag.
_MAYBE_VEHICLE = re.compile(r"(?:tanks?|vessels?|cutters?|junks?|clippers?|crossovers?|convertibles?|liners?|galleys?|tugs?|pickups?|carriages?|"
                            r"scooters?|barges?|cruisers?|trains?|carts?|sleds?|rockets?|drones?|orbiters?|bus(?:es)?)", re.I)
_VEHICLE_TAGS = frozenset({"Ships", "Shipwrecks", "Sailing", "Trains", "Automobiles", "Trucks", "Buses", "Motorcycling", "Cycling", "Transport",
                           "Aviation", "Aircraft", "Rocketry", "Spaceflight", "Military history", "Streetcars"})
_CLASS_OF = re.compile(r"(?<![\w-])(?:class(?:es)?|types?|series|famil(?:y|ies)|range|models?|line|group|pair|generation|versions?|variants?|"
                       r"prototypes?|makes?) of (.*)$", re.I)
_SHIP_TITLE = re.compile(r"^(?:HMS|USS|USNS|USCGC|SS|MV|MS|RMS|HMAS|HMCS|HMNZS|HMVS|INS|SMS|HNLMS|HMT|RV|MY|PS|TSS|TSMV|HMY|ORP|KRI|HDMS|HSwMS|HTMS|JDS|JS|ROKS|BRP|TCG|HMRC|USAT|USRC|SM U)\b")
_SHIP_WORDS = _words(r"ships?|submarine|destroyer|frigate|cruiser|battleship|corvette|gunboat|minesweeper|ironclad|aircraft carrier|torpedo boat|steamship|yacht")
_NOT_A_SHIPWRECK = _words(r"sinking|wreck|disaster|loss|shipwrecks")
_CLASS_TITLE = re.compile(r"\bclass(?: \w+)?$|\bclass\b", re.I)

_RAIL = (r"rail(?:way|road)?|train|metro|subway|underground|tram(?:way)?|streetcar|bus|light rail|rapid transit|commuter rail|monorail|MRT|LRT|MTR|"
         r"S-Bahn|U-Bahn|SkyTrain|elevated|transit|funicular|Amtrak|BART|coach|trolleybus|cable car|ferry|passenger|freight")
_TRANSPORT = _things(
    rf"(?:{_RAIL}|interchange) (?:stations?|stops?|halts?|terminals?|terminus|depots?|yards?|junctions?|lines?|systems?|networks?|routes?|interchanges?|"
    r"tunnels?|bridges?|viaducts?|crossings?|corridors?|hubs?|tracks?)|"
    r"(?:cruise|shipping|container|cargo|airport|transport(?:ation)?|intermodal) (?:terminals?|hubs?|interchanges?)|marshalling yards?|"
    r"(?:\w+ )?airports?|aerodromes?|airfields?|airstrips?|air ?bases?|(?:royal |united states )?air force (?:bases?|stations?)|naval air stations?|heliports?|helipads?|"
    r"spaceports?|cosmodromes?|runways?|(?:rocket )?launch (?:sites?|pads?|complex(?:es)?)|"
    r"railways?|railroads?|tramways?|funiculars?|monorails?|aerial (?:tramways?|lifts?)|gondola lifts?|cableways?|cable cars?|rail(?:way)? links?|trolley systems?|"
    r"light stations?|truck stops?|rapid transit|bus rapid transit|"
    r"(?:rail)?roads?|streets?|avenues?|boulevards?|(?:\w+ )?highways?|motorways?|freeways?|expressways?|parkways?|turnpikes?|autobahn|autostrada|"
    r"thoroughfares?|bypass(?:es)?|roundabouts?|(?:road|highway|motorway|freeway) (?:junctions?|interchanges?|tunnels?|bridges?|systems?|networks?)|"
    r"(?:state|regional|national|provincial|county|bus|numbered|U\.?S\.?|territorial) routes?|interstates?|cycleways?|bikeways?|"
    r"(?:foot|draw|rail|road|sky)?bridges?|viaducts?|overpass(?:es)?|causeways?|tunnels?|car parks?|parking (?:lots?|garages?)|"
    r"(?:sea)?ports?|harbou?rs?|marinas?|docks?|dockyards?|piers?|wharf|wharves|quays?|jett(?:y|ies)|"
    r"lighthouses?|(?:railway|train|road|bus|tram) sheds?|toll plazas?|(?:rest|service) areas?",
    r"and|or|that|which|linking|connecting|serving|served|carrying|crossing|running|spanning|over|operated|operating|built|opened|closed|formerly|"
    r"network|system|project|complex|proposed|under|on|owned|used|designated|suitable|encircling")
_NOT_TRANSPORT = _words(r"museums?|compan(?:y|ies)|operators?|ports? of entry|"
                        r"(?:natural|land|dental|card|water|supply|sewage|utility|accelerator|smuggling|wind|hardware|video|network|device|medical|implanted|"
                        r"broadcast|usb|serial|parallel|computer|software) (?:bridges?|harbou?rs?|tunnels?|ports?|service areas?)")
_TRANSPORT_TAGS = frozenset({"Trains", "Stations", "Rapid transit", "Buses", "London Transport", "Streetcars", "Bridges and Tunnels", "Bridges", "Highways",
                             "U.S. Roads", "Australian Roads", "Canada Roads", "UK Roads", "Aviation", "Airports", "Lighthouses", "Transport"})
_NO_MOVING_TAGS = frozenset({"Computing", "Electronics", "Computer hardware", "Finance & Investment", "Finance"})
_STATION = _things(r"(?:\w+ )?(?:stations?|stops?)")
_ABOUT_TRANSPORT = _words(r"history|museums?|compan(?:y|ies)|accidents?|proposals?|disaster|architecture|economy|list|act|strike|workers?|union")
_STATION_TAGS = frozenset({"Trains", "Stations", "Rapid transit", "Buses", "London Transport"})
_PART_OF = re.compile(r"^(?:former |proposed )?(?:one of (?:the |two |three |several )?(?=\w)|(?:sections?|parts?|segments?|portions?|stretch|set|series|pair|group|network) of )", re.I)


def _moves(title: str, desc: str, tags) -> str:
    """"aircraft", "vehicle", "transport" or "": never a maker, operator, crew or part of one."""
    if (title.startswith(("List of ", "Lists of ")) or tags & _WORK_TAGS or _WORK.search(desc) or _WORK_TITLE.search(title)
            or _SHOW.search(desc) or tags & _NO_MOVING_TAGS):
        return ""
    name = _PARENS.sub("", title).strip()
    if tags & {"Spaceflight", "Rocketry"} and _SPACE_NOTE.search(title):
        return "aircraft"
    text = _PARENS.sub("", desc).strip()
    if not text:
        if "Ships" in tags and _SHIP_TITLE.search(title) or "Trains" in tags and _CLASS_TITLE.search(title):
            return "vehicle"
        if "Ships" in tags and _SHIP_WORDS.search(name) and not _NOT_A_SHIPWRECK.search(name):
            return "vehicle"
        if "Aviation" in tags and _AIRCRAFT_HEAD.search(name):
            return "aircraft"
        if not tags & _TRANSPORT_TAGS or _ABOUT_TRANSPORT.search(name):
            return ""
        return "transport" if _TRANSPORT.search(name) or (tags & _STATION_TAGS and _STATION.search(name)) else ""
    if tags & _VEHICLE_TAGS | tags & _TRANSPORT_TAGS:           # the article about the idea: "Submarine", "Bus station"
        for kind, pattern in (("aircraft", _AIRCRAFT_HEAD), ("vehicle", _VEHICLE_HEAD), ("transport", _TRANSPORT)):
            if pattern.fullmatch(name):
                return kind
    subject = _subject(text)
    heads = [_HEAD.split(subject, maxsplit=1)[0]]
    if m := _CLASS_OF.search(subject):
        heads.append(_HEAD.split(m.group(1), maxsplit=1)[0])
    odd = _NOT_REAL.search(subject) or _OBJECT.search(subject)
    for head in () if odd else heads:
        if "Spaceflight" in tags and _IN_SPACE.search(head) or "Aviation" in tags and _IN_AIR.search(head):
            return "aircraft"
        for kind, pattern in (("aircraft", _AIRCRAFT_HEAD), ("vehicle", _VEHICLE_HEAD)):
            m = pattern.search(head)
            if m and (tags & _VEHICLE_TAGS or not _MAYBE_VEHICLE.fullmatch(m.group(0).split()[-1])):
                if m.group(0).lower().endswith(("rocket", "rockets")) and _WEAPON.search(subject):
                    return ""
                return "aircraft" if kind == "vehicle" and _TO_FLY.search(text) else kind
    subject = _subject(_PART_OF.sub("", text))
    head = _HEAD.split(subject, maxsplit=1)[0]
    if _NOT_TRANSPORT.search(subject) or tags & {"Medicine", "Physics"}:
        return ""
    first, *more = re.split(r"\sand\s", head)
    if more and not _TRANSPORT.search(first) and any(p.search(first) for _, _, ps, _ in _THEMES for p in ps):
        return ""                       # "Dam and causeway"
    if _TRANSPORT.search(head) or (tags & _STATION_TAGS and _STATION.search(head)):
        return "transport"
    return ""


def _flies(title: str, desc: str, tags) -> bool:
    """An animal that flies: birds, bats and insects, but no penguins or fleas."""
    text = _NOT_ITSELF.split(_subject(desc), maxsplit=1)[0]
    if _FLIGHTLESS.search(f"{_PARENS.sub('', title)} | {text}"):
        return False
    if re.search(r"\bbats?$", title, re.I):
        return True
    m = _ANY_CREATURE.search(text)              # the first animal named; of "game birds" and "spider wasps" the last word
    while m and (n := _ANY_CREATURE.match(text, m.end() + 1)):
        m = n
    if m and not (m.group(0).lower().startswith("mammal") or tags & _FLYING_TAGS and m.group(0).lower().startswith("animal")):
        return bool(_FLYING.fullmatch(m.group(0)))
    return bool(tags & _FLYING_TAGS)


# Things people made. Songs only go on instants and sorceries, like events; the other groups are only asked for first
# by some cards (enchantments, artifacts, lands) and may go on any card.
_SONGS = _things(
    r"albums?|mixtapes?|(?:cd |lead |charity |double a-side )?singles?|songs?|eps?|extended plays?|soundtracks?|film scores?|musical (?:compositions?|works?|pieces?|suites?)|"
    r"symphon(?:y|ies)|concertos?|concerti|sonatas?|cantatas?|oratorios?|(?:string|piano|wind) (?:quartets?|quintets?|trios?)|hymns?|anthems?|(?:christmas )?carols?|"
    r"lullab(?:y|ies)|nursery rhymes?|ballads?|requiems?|(?:tone|symphonic) poems?|symphonic fairy tales?|overtures?|waltz(?:es)?|jazz standards?|"
    r"(?:orchestral|piano|concert|keyboard|choral|chamber|symphonic|organ|ragtime piano) (?:suites?|works?|pieces?|compositions?|overtures?|cycles?)", _NEXT + r"|recorded|released|performed|published|written|composed|sung|featuring|containing|consisting")
_SONG_NOTE = re.compile(r"\((?:[^()]*\s)?(?:album|song|single|EP|soundtrack|mixtape|hymn)\)\s*$", re.I)
# The idea, not one piece of music: "Hymn", "Studio album", "B-side". And what else an album can be.
_SONG_IDEA = re.compile(r"(?:[\w-]+ ){0,2}(?:songs?|albums?|singles?|symphony|concerto|sonata|cantata|oratorio|hymn|anthem|carol|lullaby|nursery rhyme|ballad|requiem|"
                        r"overture|waltz|extended play|mixtape|soundtrack|b-side|shanty|tone poem|string quartet|jazz standard)", re.I)
_ONE_SONG = re.compile(r"\b\d{4}\b|\b(?:by|from)\b", re.I)
_NOT_SONG = _words(r"albums? for|(?:photo|photograph|stamp|scrap|autograph) albums?")
_ENSEMBLE = _words(r"(?:string|piano|wind|brass|saxophone|vocal|jazz|clarinet) (?:quartets?|quintets?|trios?|sextets?|octets?)")
_FOR_PLAYING = re.compile(r"^(?:[\w-]+ )?(?:composition|piece|work)s? for (?:solo )?(?:piano|orchestra|violin|organ|cello|strings|choir|guitar|harpsichord|string|wind|flute)\b", re.I)
_NO_SONG_TAGS = frozenset({"Record Labels", "Record Charts", "Companies", "Websites", "Biography"})
# "Clothing and accessories retailer", "Album and singles chart": the last word says what it is.
_ORGANIZED = re.compile(r"\b(?:compan(?:y|ies)|corporation|conglomerate|retailers?|manufacturers?|makers?|producers?|developers?|publishers?|distributors?|studios?|labels?|charts?|"
                        r"magazines?|newspapers?|journals?|websites?|troupes?|chains?|networks?|agenc(?:y|ies)|associations?|organi[sz]ations?|firms?|business(?:es)?|industry|brands?|"
                        r"services?|platforms?|awards?|festivals?|teams?|clubs?|societ(?:y|ies)|union)$", re.I)
_DOING = re.compile(r"^(?!(?:painting|building|drawing|engraving|etching|clothing|carving|wedding|racing|fighting|string|performing|shopping|sewing|washing|writing|printing|living|fishing|sporting|swimming|training|sailing|walking|hunting|cooking pot|drinking|measuring|musical)\b)\w+ing \w", re.I)
_MADE_CUT = re.compile(r"\s(?:regulating|involving|into|accompanying|indicating|imitating|than)\s", re.I)
_STORIES = _things(
    r"(?:short |feature |television |tv |silent |animated )?films?|movies?|(?:tele|mini)?-?documentar(?:y|ies)|docudramas?|docuseries|(?:tv|television|web|radio|film|book|novel|comics?|"
    r"comic book|manga|anime|animated|drama|reality|streaming|anthology|children's|video game|game|podcast) (?:series|serials?|shows?|sitcoms?|dramas?|programmes?|programs?|specials?|"
    r"pilots?|movies?|trilog(?:y|ies)|franchises?|adaptations?|miniseries|plays?|episodes?|soap operas?)|media franchises?|"
    r"telenovelas?|sitcoms?|soap operas?|mini-?series|(?:talk|game|quiz|variety|chat|reality) shows?|episodes?|podcasts?|web ?(?:series|comics?|toons?)|"
    r"(?:light |graphic |visual )?novels?|literary works?|novellas?|novelettes?|short stor(?:y|ies)|stor(?:y|ies)|books?|picture books?|trilog(?:y|ies)|memoirs?|autobiograph(?:y|ies)|"
    r"plays?|traged(?:y|ies)|comed(?:y|ies)|tragicomed(?:y|ies)|musicals?(?=$|[,;]| (?:and|with|based|written|for|of)\b)|operas?|operettas?|ballets?|pantomimes?|poems?|epics?|sonnets?|fairy ?tales?|folk ?tales?|fables?|legends?|"
    r"manga|anime|comics?|comic (?:books?|strips?)|(?:video|computer|mobile|board|card|role[- ]playing|tabletop|arcade|puzzle|strategy|adventure|shooter|racing|platform|dice|fighting|"
    r"stealth|horror|party) games?|gamebooks?|fictional (?:universe|world|planet|country|city|town|village|island|location|place|setting|realm|continent)s?",
    _NEXT + r"|written|attributed|directed|published|created|released|developed|produced|starring|aired|featuring|hosted|set")
_STORY_NOTE = re.compile(r"\((?:[^()]*\s)?(?:film|novel|book|TV series|series|miniseries|TV programme|TV program|video game|board game|game|comics?|manga|anime|musical|"
                         r"opera|ballet|play|poem|short story|novella|graphic novel|podcast)\)\s*$", re.I)
_NOT_STORY = _words(r"(?:mass|current|urban) legends?|role[- ]plays?|comic (?:artist|writer)")
_BUILDINGS = _things(
    r"museums?|(?:art )?galler(?:y|ies)|(?:\w+ )?houses?|mansions?|villas?|manors?|palaces?|ch[aâ]teaux?|castles?|forts?|fortress(?:es)?|fortifications?|citadels?|(?:spanish|franciscan|jesuit|catholic) missions?|madras(?:a|ah|as|ahs)|towers?|skyscrapers?|"
    r"buildings?|hotels?|motels?|resorts?|inns?|pubs?|taverns?|restaurants?|caf[eé]s?|nightclubs?|casinos?|theat(?:er|re)s?|cinemas?|(?:concert|city|town|county|market|guild|village|dance|music|"
    r"exhibition|residence|sports) halls?|opera houses?|auditoriums?|arenas?|stadiums?|velodromes?|(?:\w+ )?venues?|(?:football|cricket|sports|rugby|recreation) grounds?|ballparks?|gymnasiums?|"
    r"(?:\w+ )?schools?|colleges?|universit(?:y|ies)|kindergartens?|librar(?:y|ies)|hospitals?|sanatoriums?|asylums?|church(?:es)?|cathedrals?|chapels?|basilicas?|monaster(?:y|ies)|"
    r"abbeys?|priory|priories|convents?|hermitages?|mosques?|temples?|synagogues?|shrines?|pagodas?|stupas?|gurdwaras?|monuments?|memorials?|triumphal arch(?:es)?|city gates?|obelisks?|"
    r"prisons?|jails?|gaols?|penitentiar(?:y|ies)|courthouses?|embass(?:y|ies)|(?:shopping|convention|exhibition|arts?|cultural|community|civic|conference|visitor|performing arts) cent(?:er|re)s?|"
    r"shopping malls?|malls?|department stores?|factor(?:y|ies)|(?:wind|water|saw|paper|textile|cotton|grist|flour|steel)? ?mills?|power (?:stations?|plants?)|barns?|farmhouses?|cottages?|residences?|"
    r"apartments?|(?:apartment|residential|office|housing|tower) (?:blocks?|complex(?:es)?)|barracks|bunkers?|warehouses?|greenhouses?|pavilions?|observator(?:y|ies)|mausoleums?|pyramids?|amphitheat(?:er|re)s?|ziggurats?|minarets?|(?:royal|official) residences?",
    _NEXT + r"|serving|designed|constructed|opened|established|founded|housing|listed|converted|demolished|run")
_NOT_BUILDING = _words(r"schools? of (?!(?:music|art|law|medicine|engineering|nursing|business)\b)[\w ]+|(?:lower|upper|publishing|auction|fashion|production|royal|noble|princely|ducal|record|"
                       r"trading|software|merchant|clearing|ruling|banking) houses?|houses? of|electoral college|theat(?:er|re)s? of|church(?:es)? of|autocephalous|denominations?|"
                       r"(?:philosophical|art|architectural|legal|buddhist|martial arts?) schools?|air force|temples? of the|(?:national|state|largest christian|oriental orthodox christian|worldwide) church(?:es)?")
_DENOMINATION = re.compile(r"^(?:the )?church of (?!the |st\b|saint|our |all |santa |san |christ,|sant)|^(?:the )?(?:roman |eastern |coptic |greek |russian )?(?:catholic|orthodox|lutheran) church(?:es)?$", re.I)
_GEAR = _things(
    r"(?:\w+ )?weapons?|siege engines?|explosive devices?|(?:\w+ )?bows?|(?:\w+ )?swimsuits?|swimwear|underwear|undergarments?|(?:engagement|wedding|finger|signet) rings?|head coverings?|neck ?ties?|bow ties?|firearms?|(?:\w+[ -])?rifles?|handguns?|(?:machine|submachine|assault|air|anti-tank|anti-aircraft|naval|field|tank|railway|coastal) ?guns?|guns?|pistols?|revolvers?|shotguns?|carbines?|"
    r"muskets?|(?:\w+ )?swords?|sabres?|sabers?|katanas?|daggers?|(?:\w+ )?(?:knife|knives)|axes?|battle ?axes?|spears?|lances?|halberds?|polearms?|maces?|clubs?(?= weapon)|"
    r"(?:cross|long)bows?|bows? and arrows?|(?:hand )?grenades?|grenade launchers?|(?:land|naval) mines?|(?:\w+ )?bombs?|(?:\w+ )?missiles?|torpedo(?:e?s)?|howitzers?|mortars?|cannons?|"
    r"(?:\w+ )?artillery pieces?|rocket launchers?|flamethrowers?|helmets?|(?:body )?armou?r|shields?|(?:\w+ )?vests?|clothing|(?:clothing |fashion )?accessor(?:y|ies)|garments?|dress(?:es)?|"
    r"skirts?|kimonos?|robes?|gowns?|costumes?|uniforms?|hats?|caps?(?= worn|$)|headgear|headdress(?:es)?|turbans?|veils?|(?:\w+ )?shoes?|footwear|boots?|sandals?|sneakers?|jackets?|coats?|trousers|"
    r"jeans|shirts?|gloves?|scar(?:f|ves)|belts?|masks?|handbags?|backpacks?|jewel(?:le)?ry|necklaces?|bracelets?|crowns?|tiaras?|brooch(?:es)?|eyewear|sunglasses",
    _MADE + r"|worn|thrown|carried|chambered")
_OBJECTS = _things(
    r"(?:\w+ )?tools?|(?:\w+ )?devices?|(?:(?:musical|string|stringed|wind|percussion|keyboard|scientific|astronomical|measuring|surgical|optical|navigational|brass|woodwind|bowed|plucked|medical) )+instruments?|instruments?|hammers?|umbrellas?|mirrors?|compass(?:es)?|(?:military )?decorations?|"
    r"guitars?|pianos?|violins?|drums?|flutes?|trumpets?|synthesi[sz]ers?|lutes?|harps?|(?:\w+ )?machines?|(?:home |kitchen )?appliances?|containers?|box(?:es)?|baskets?|bottles?|vases?|"
    r"furniture|chairs?|beds?(?= |$)|desks?|sofas?|lamps?|candles?|lanterns?|clocks?|watch(?:es)?|wristwatch(?:es)?|cameras?|lens(?:es)?|telescopes?|microscopes?|(?:smart|mobile |cell |tele)?phones?|"
    r"(?:\w+ )?computers?|laptops?|notebooks?|calculators?|(?:\w+ )?consoles?|(?:game|video game) controllers?|microprocessors?|processors?|printers?|televisions?|radios?|loudspeakers?|"
    r"(?:\w+ )?engines?|electric (?:motors?|batter(?:y|ies))|toys?|dolls?|puppets?|puzzles?|playing cards?|"
    r"(?:\w+ )?dish(?:es)?|foods?|foodstuffs?|(?:\w+ )?(?:drinks?|beverages?)|(?:\w+ )?cheeses?|breads?|flatbreads?|desserts?|cakes?|pastr(?:y|ies)|cookies?|biscuits?|pies?|soups?|stews?|sauces?|condiments?|"
    r"salads?|sandwich(?:es)?|sausages?|noodles?|pasta|dumplings?|snacks?|confections?|confectioner(?:y|ies)|cand(?:y|ies)|chocolate(?: bars?)?|ice creams?|cocktails?|beers?|wines?|liqueurs?|whisk(?:e)?ys?|teas?|coffees?|"
    r"(?:\w+ )?paintings?|(?:\w+ )?sculptures?|statues?|statuettes?|busts?|frescos?|frescoes|murals?|mosaics?|tapestr(?:y|ies)|altarpieces?|triptychs?|(?:woodblock )?prints?|drawings?|engravings?|etchings?|photographs?|"
    r"artworks?|works? of art|figurines?|manuscripts?|codex|codices|papyrus|papyri|scrolls?|stel(?:e|a|ae)|(?:\w+ )?medals?|coins?|banknotes?|postage stamps?|flags?|troph(?:y|ies)|"
    r"(?:\w+ )?coffins?|sarcophag(?:us|i)|embroider(?:y|ies)|diamonds?|gemstones?|gems?|potter(?:y|ies)|porcelain|ceramics?|textiles?|fabrics?|carpets?|rugs?|quilts?|(?:\w+ )?artifacts?|(?:\w+ )?artefacts?|relics?",
    _MADE + r"|eaten|served|created|painted|depicting|consumed|drunk|played|found|traditionally")
_NOT_OBJECT = _words(r"(?:version control|control|testing|planning|narrative|development|diagnostic|international|binding|security|teaching|learning|marketing|communication|software|configuration|online|web|command[- ]line|statistical|mathematical|literary|rhetorical|plot|analysis|analytical|management|assessment|programming|musical) (?:tools?|devices?|(?<!musical )instruments?)|chemical weapons?|"
                     r"(?:search|game|physics|chess|template|rendering|inference|workflow|storage|database|browser|graphics|3d) engines?|(?:virtual|state|turing|abstract|political|java virtual|support vector|finite[- ]state) machines?|"
                     r"(?:legal|financial|policy|statutory|debt|survey) instruments?|quantum computers?|text|word|water dish|satellite dish|deep[- ]fried bacteria|mine|deposit|ore|(?:data|event|signal|image) processors?|"
                     r"(?:cruise )?missile crisis|bomb disposal|time bombs?|photo?bombs?|logic bombs?|fork bombs?|cluster of")
_KIND_WORDS = re.compile(r"^(?:[\w'’-]+ ){0,3}?(?:pieces?|items?|articles?|types?|kinds?|variet(?:y|ies)|brands?|series|collections?|sets?|categor(?:y|ies)|lines?|ranges?|models?|pairs?|makes?|"
                         r"remains|ruins) of (?:an? |the )?(?=\w)", re.I)
_LISTED = re.compile(r"^(?:u\.?s\.?|united states|grade \w+\*?|national)? ?(?:listed buildings?|(?:historic|heritage) (?:place|site|building|landmark|property)|national historic landmark|"
                     r"historic district contributing property)\b", re.I)          # says nothing: the title has to
_BUILDING_TITLE = re.compile(r"[A-Z][\w.'’-]* (?:Palace|Castle|Tower|Stadium|Cathedral|Museum|Madrasa|Madrasah)$")
_CHATEAU = re.compile(r"^(?:ch[aâ]teau|schloss|burg|palazzo|castello|castillo|palacio|palais) \w", re.I)


def _made(title: str, desc: str, tags) -> str:
    """"song", "story", "building", "gear", "object" or "": what people made, not a company, event or idea."""
    if title.startswith(("List of ", "Lists of ")) or re.search(r"\b(?:discography|filmography|bibliography|videography)$", title, re.I):
        return ""
    text = _PARENS.sub("", desc).strip()
    if not text or _LISTED.search(text):
        if _SONG_NOTE.search(title) or ({"Songs", "Albums"} & tags and not tags & _NO_SONG_TAGS and not title[:1].isdigit()):
            return "song"
        if _STORY_NOTE.search(title):
            return "story"
        name = _subject(title)
        return "building" if (_BUILDINGS.search(name) or _CHATEAU.search(title)) and not _NOT_BUILDING.search(title) else ""
    if re.search(r"\b(?:Medal|Trophy)$", _PARENS.sub("", title)) and re.search(r"\baward\b", text, re.I):
        return "object"
    m = _KIND_WORDS.match(text)
    whole = [text] if not m else [text[m.end():], text]
    idea = _SONG_IDEA.fullmatch(_PARENS.sub("", title).strip()) and not _ONE_SONG.search(text)
    if _FOR_PLAYING.search(text) and not idea:
        return "song"
    for part in whole:
        head = _MADE_CUT.split(_HEAD.split(_CUT.split(part, maxsplit=1)[0], maxsplit=1)[0], maxsplit=1)[0].strip()
        if _ORGANIZED.search(head) or _DOING.search(head):
            return ""
        if _ENSEMBLE.search(head) and not re.search(r"\b(?:by|composed|composition)\b", text, re.I):
            return "" if idea else "person"
        if (part is text or re.match(r"(?:set|series|collection|cycle|group) of", text, re.I)) and _SONGS.search(head):
            return "" if idea or _NOT_SONG.search(text) else "song"
        if (_STORIES.search(head) and not _NOT_STORY.search(head)) or (re.search(r"\bseason$", head, re.I) and _SHOW.search(desc)):
            return "story"
        if _BUILDINGS.search(head) and not _NOT_BUILDING.search(part) and not _DENOMINATION.search(title):
            return "building"
        if _GEAR.search(head) and not _NOT_OBJECT.search(head):
            return "gear"
        if _OBJECTS.search(head) and not _NOT_OBJECT.search(head) and not (
                {"Computing", "Software"} & tags and re.search(r"\btools?\b", head, re.I)):
            return "object"
    if _STORY_NOTE.search(title):
        return "story"
    if _SONG_NOTE.search(title):
        return "song"
    return "building" if _BUILDING_TITLE.search(title) else ""


def classify(entry: Mapping | None) -> Affinity:
    """The Magic color(s) of one record entry, and what kind of thing it is about (KINDS).
    Pure; cheap enough for a whole collection."""
    if not entry:
        return _NONE
    title, desc = entry.get("t") or "", entry.get("d") or ""
    if _NO_PERSON.search(desc) or title.endswith("(disambiguation)"):
        return _NONE                    # lists of what shares a name carry the tags of whatever is on them
    # "Murder of ..." has the Biography tag as well, but not a birth year
    event = _is_event(title, desc) and not _BORN.search(desc)
    projects = {t.split("/", 1)[0] for t in entry.get("p") or ()}
    if (event and re.match(r"(?:\w+ )?shipwreck\b", desc, re.I) and ("Ships" in projects or _SHIP_TITLE.search(title))
            and not _NOT_A_SHIPWRECK.search(title)):
        return Affinity(kind="vehicle")
    a = _colors(entry, event)
    tags = {t.split("/", 1)[0] for t in entry.get("p") or ()}
    kind = "event" if event else a.kind or _living(title, desc, tags)
    if kind == "person" and not a.kind and (moves := _moves(title, desc, tags)) in ("aircraft", "vehicle"):
        kind = moves                    # "Family of utility helicopters"
    if kind == "animal" and _flies(title, desc, tags):
        kind = "flyer"
    if not kind:
        # "United States historic place" says nothing: only the title does
        told = "" if _LISTED.search(_PARENS.sub("", desc).strip()) else desc
        kind = "town" if _is_town(title, desc, tags) else _moves(title, desc, tags) \
            or (not told and _moves(title, told, tags)) or _made(title, desc, tags)
    if kind in _COLORLESS_KINDS:
        return Affinity(kind=kind)
    if kind != a.kind:
        a = replace(a, kind=kind)
    if not a.colors and kind in ("animal", "flyer"):        # a racehorse is an animal, whatever its tags are about
        return replace(a, colors={"G": Score(WIDER, DESC_POINTS)}, reasons={"G": ("an animal",)})
    if not a.colors and kind == "building" and re.search(r"\b(?:castle|fort|fortress|citadel)$", _subject(title), re.I):
        return replace(a, colors={"W": Score(WIDER, DESC_POINTS)}, reasons={"W": ("title: " + title.split()[-1].lower(),)})
    return _job_affinity(title, desc, tags, a) if kind == "person" else a


def _colors(entry: Mapping, event: bool = False) -> Affinity:
    title, desc = entry.get("t") or "", entry.get("d") or ""
    tags = [t.split("/", 1)[0] for t in entry.get("p") or ()]
    tagset = set(tags)
    if not event and _is_person(desc, tagset) and not title.startswith(("List of ", "Lists of ")) and not desc.startswith("List of "):
        return _PERSON
    if tagset & _WORK_TAGS or _WORK.search(desc) or _WORK_TITLE.search(title):
        return _NONE                    # about a work or a team, whatever its name or plot says
    subject = _subject(desc)
    place = bool(tagset & _PLACE_TAGS or _TOWN.search(subject))     # a town is tagged with whatever stands in or near it

    said: dict[tuple[str, int], str] = {}
    medical = "Medicine" in tagset
    about = _NOT_SICK.search(subject)               # "Study of diseases", but not "Disease with skin symptoms"
    named = list(_NOT_SICK.finditer(title))         # "Vaccine", "Smallpox vaccine": the title itself says so
    not_ill = bool(named) and named[-1].end() == len(title)
    for color, level, patterns, _ in _THEMES:
        for i, pat in enumerate(patterns):
            # "concept in Hinduism" sits behind the preposition: that pattern reads the whole text
            m = pat.search(desc if (color, level, i) == ("W", EXACT, 1) else subject)
            if m and not ((color, level, i) == _ILLNESS
                          and (not_ill or (about and about.start() < m.start()))):
                said[color, level] = "description: " + m.group(0).strip().lower()
                break
    if ("B", EXACT) not in said and not about and not not_ill and (medical or tagset & _SICK_TAGS):
        name = _subject(title)
        if (medical and (m := _SICK_WORDS.search(subject))) or (m := _FEVER.search(subject)):
            said["B", EXACT] = "description: " + m.group(0).strip().lower()
        elif " of the " not in name and (m := _SICK_TITLE.search(name)):
            said["B", EXACT] = "title: " + m.group(0).strip().lower()
    if re.search(r"\bpeace treat(?:y|ies)\b", subject, re.I):
        said.setdefault(("W", WIDER), "description: peace treaty")
    if _TREATY.search(subject):
        said.pop(("R", WIDER), None)
    war = _WAR_TAG in tagset
    ancient = bool(_ANCIENT.search(subject))
    tagged: dict[tuple[str, int], str] = {}
    for t in dict.fromkeys(tags):
        color, level = _BY_TAG.get(t, ("", 0))
        if not color:
            continue
        if t in _SICK_TAGS and ("B", EXACT) not in said:
            continue
        if t == "Cemeteries" and title.casefold() == "death":
            continue                    # death in general is no theme, only burial is
        if medical and t in _LIFE_SCIENCE:
            continue                    # a disease that wasn't recognised is not "science"
        if level == EXACT and (color, EXACT) not in said and color != "B":
            if place or (war and color == "W"):
                continue
            if ancient or any(c != color for c, _ in said):
                level = WIDER           # a tag alone doesn't outrank what the article says it is
        elif (place or (war and color == "W")) and (color, level) not in said:
            continue
        tagged.setdefault((color, level), t)
    if war and ("R", WIDER) not in tagged:
        text = f"{title} {subject}"
        if (("R", WIDER) in said and not _TREATY.search(text)) or (_WAR_WORDS.search(text) and not _NOT_A_WAR.search(text)):
            tagged["R", WIDER] = _WAR_TAG

    # historic sites: the description, or the tag unless it is a living town that merely has some
    m = _HISTORIC.search(subject)
    living = bool(_TOWN.search(subject) or (tagset & _PLACE_TAGS and not tagset & _RUIN_TAGS))
    tag = next((t for t in tags if t in _HISTORIC_TAGS), None) if m or not living else None
    for c, weak in _WEAK_TAGS.items():
        if ((c, EXACT) in said or (c, EXACT) not in tagged
                or any(_BY_TAG.get(t) == (c, EXACT) for t in tagset if t != weak)):
            continue
        buried = ("B", EXACT) in said or ("B", EXACT) in tagged
        if buried or m or (tag and c == "G" and not (_OUTDOORS.search(f"{title} {subject}"))):
            del tagged[c, EXACT]
    if not any(lv == EXACT for _, lv in (*said, *tagged)):
        if m:
            said["B", EXACT] = "description: " + m.group(0).strip().lower()
        if tag:
            tagged["B", EXACT] = tag

    points: dict[tuple[str, int], int] = {}
    for k in said:
        points[k] = DESC_POINTS
    for k in tagged:
        points[k] = points.get(k, 0) + TAG_POINTS
    if not points:
        return _NONE
    best = max((lv, n) for (_, lv), n in points.items())
    colors, reasons = {}, {}
    for c in COLORS:
        for lv in (EXACT, WIDER):
            if (lv, points.get((c, lv), 0)) == best:
                colors[c] = Score(*best)
                why = []
                if (c, lv) in said:
                    why.append(said[c, lv])
                if (c, lv) in tagged:
                    why.append(f"tag: {tagged[c, lv]}")
                reasons[c] = tuple(why)
    return Affinity(colors, False, reasons)


# --------------------------------------------------------------------------- helpers
def load_affinities(cache: Path, lang: str) -> dict[int, Affinity]:
    """{pageid: Affinity} for every article in the record (people and uncolored ones too)."""
    if lang not in LANGS:
        return {}
    return {cid: classify(e) for cid, e in load_record(cache, lang).items()}


def _card_id_art(card) -> tuple[int, bool]:
    if isinstance(card, Mapping):
        return int(card["id"]), bool(card.get("art") or card.get("art_path"))
    if isinstance(card, int):
        return card, False
    return int(card.id), bool(getattr(card, "art_path", None))


def tag_stats(cache: Path, lang: str, cards: Iterable, has_art: Callable[[int], bool] | None = None) -> dict:
    """Counts for a collection (WGCard-like objects, collection-file dicts or plain ids).
    An article with two colors counts in both. has_art(id) overrides the cards' own art path."""
    affinities = load_affinities(cache, lang)
    out = {"total": 0, "looked_up": 0, "not_looked_up": 0, "people": 0, "no_color": 0,
           "kinds": dict.fromkeys(KINDS, 0),
           "colors": {c: {"exact": 0, "exact_art": 0, "wider": 0, "wider_art": 0} for c in COLORS}}
    seen = set()
    for card in cards:
        cid, art = _card_id_art(card)
        if cid in seen:
            continue
        seen.add(cid)
        if has_art is not None:
            art = bool(has_art(cid))
        out["total"] += 1
        a = affinities.get(cid)
        if a is None:
            out["not_looked_up"] += 1
            continue
        out["looked_up"] += 1
        if a.kind:
            out["kinds"][a.kind] += 1
        if a.people and not a.colors:
            out["people"] += 1
        elif not a.colors:
            out["no_color"] += 1
        for c, s in a.colors.items():
            key = "exact" if s.level == EXACT else "wider"
            out["colors"][c][key] += 1
            out["colors"][c][key + "_art"] += art
    return out


def describe_card(entry: Mapping | None, affinity: Affinity | None = None) -> list[str]:
    """Plain text lines about one article: title, description, tags, color and why."""
    if not entry:
        return ["Not looked up on Wikipedia yet."]
    a = affinity if affinity is not None else classify(entry)
    lines = [entry.get("t") or "(no title)"]
    if entry.get("d"):
        lines.append(entry["d"])
    lines.append("Tags: " + (", ".join(entry.get("p") or ()) or "none"))
    if a.people and not a.colors:
        lines.append("Color: none (about a person without a job that has a color)")
    elif a.kind in _COLORLESS_KINDS:
        lines.append(f"Color: none (about {KINDS[a.kind][0]})")
    elif not a.colors:
        lines.append("Color: none (no theme matches)")
    else:
        theme = "exact theme" if a.level == EXACT else "wider theme"
        lines.append(f"Color: {' or '.join(COLOR_NAMES[c] for c in a.colors)} ({theme})")
        for c in a.colors:
            prefix = f"Why {COLOR_NAMES[c]}: " if len(a.colors) > 1 else "Why: "
            lines.append(prefix + "; ".join(a.reasons.get(c, ())))
    if a.kind:
        lines.append("About {}: {} {}".format(KINDS[a.kind][0], "goes first on" if a.kind in SOFT_KINDS else "only goes on", KINDS[a.kind][1]))
    if entry.get("gone"):
        lines.append("The article no longer exists on Wikipedia.")
    return lines
