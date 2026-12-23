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


@dataclass(frozen=True)
class Affinity:
    colors: dict[str, Score] = field(default_factory=dict)      # the article's color(s); several: a tie
    people: bool = False                                        # about a person: never has a color
    reasons: dict[str, tuple[str, ...]] = field(default_factory=dict)    # color -> why
    kind: str = ""                                              # "person" | "animal": only on creature cards;
                                                                # "event": only on instants and sorceries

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
                r"constitutions?|legal (?:cases?|terms?|concepts?|doctrines?)|acts? of (?:the )?[\w ]*(?:parliament|congress)|"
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
                    r"command|authority|army|officers?|air forces?")

_PLACE_TAGS = frozenset({"Cities", "Villages"})
_PLACE = re.compile(r"^(.*?\b(?:village|town|city|commune|comune|municipality|suburb|neighbou?rhood|district|hamlet|"
                    r"settlement|township|locality|community|county|province|region|ward|parish|borough|county seat|"
                    r"subdistrict|capital|ortsteil|quarter|part))\s+of\s.*$", re.I)
_TOWN = re.compile(r"\b(?:village|town|city|commune|comune|municipality|suburb|neighbou?rhood|hamlet|settlement|"
                   r"township|unincorporated community|census-designated place|county seat)\s*(?:$|,)", re.I)
_CUT = re.compile(r"\s(?:in|near|at|on|along|within|from|by|around|off|during|inside|outside|under|"
                  r"through|across|between|based|located|situated|endemic|native|found|above|overlooking|surrounding)\s", re.I)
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
              r"nematodes?|flatworms?|sea (?:slugs?|cucumbers?|urchins?|stars?|anemones?)|starfish|jellyfish|tunicates?|"
              r"scorpions?|centipedes?|millipedes?|ticks?|flea|fleas|mosquito(?:e?s)?|crickets?|grasshoppers?|cicadas?|"
              r"dragonfl(?:y|ies)|damselfl(?:y|ies)|weevils?|cockroach(?:es)?|termites?|aphids?|thrips|lice|louse|"
              r"herbivores?|carnivores?|omnivores?|(?:sea|water|shore|song)birds?|hominids?|felines?|canines?")
_RANK = (r"(?:sub-?|super-?|infra-?)?(?:species|genus|genera|famil(?:y|ies)|orders?|class(?:es)?|tribes?|clades?|phylum|breeds?|"
         r"group|types?|variety|hybrid|common names?)")
_TAXON = _words(_RANK + r" (?:of|for)")
_TAXON_ANIMAL = _words(_RANK + r" (?:of|for) (?:[\w-]+,? ){0,5}?(?:" + _CREATURES + r")|(?:[\w-]+ )?breeds?(?= of|$)|"
                       r"(?:" + _CREATURES + r") (?:species|breeds?)(?= |$)")
_NO_ANIMAL = _words(_PLANTS + r"|\w*virus(?:es)?|bacteri(?:a|um)|archaea|parasitoses|diseases?|proteins?|genes?|dead|wooden")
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
    if "Biography" in tags or _BORN.search(desc):
        return True
    return bool(_LIFESPAN.search(desc) and _JOB.search(_subject(desc)))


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
    r"(?:horse|auto|motor|cycling|road|sailing|endurance|foot|boat|bicycle|car|yacht) ?races?|(?:football|cricket|tennis|chess|boxing|rugby|basketball|baseball|"
    r"hockey|college football|bowl) (?:games?|match(?:es)?)|(?:competition |championship |tournament )?seasons?")
_EVENT = _things(_HAPPENED, _NEXT + r"|results|held|hosted")
_CONCEPT = re.compile(rf"(?:{_HAPPENED})", re.I)       # "War", "Festival": the idea, not something that happened
_EVENTS_OF = _words(r"(?:series|waves?|string|spate|sequence|set|group) of (?:[\w-]+ ){0,3}?(?:" + _HAPPENED + r")")
_EVENT_TITLE = re.compile(r"^\d{3,4} in |\bat the (?:\d{4} |[IVXLC]+ )|^\d{4}\b.*\b(?:Games|Cup|Open|Grand Prix|Bowl)\b", re.I)
# Well-known events are often described loosely ("1789-1799 sociopolitical change in France"), but named plainly.
_EVENT_NAME = re.compile(
    r"^(?:the )?(?:[\w'’.-]+ ){0,3}?(?:battle|siege|sinking|assassination|murder|killing|bombing|invasion|storming|burning|"
    r"evacuation|partition|defenestrations?) of |"
    r"^(?:the )?great (?:[\w'’-]+ )?(?:fire|famine|plague|flood) of |"
    r"\s(?:war|revolution|rebellion|uprising|revolt|mutiny|crusade|massacre|invasion|incident|disaster|crisis|plot|riots?|"
    r"protests?|earthquake|famine|pandemic|landings|trials?|conference|gold rush)$", re.I)
_EVENT_NAME_DATED = re.compile(r"^(?:the )?(?:fall|congress|destruction|death|surrender|liberation) of ", re.I)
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
    return bool(_EVENT_NAME.search(_PARENS.sub("", title)) or (_EVENT_NAME_DATED.search(title) and _YEAR.search(desc)))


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
    if m := _TITLE_NOTE.search(title):              # "Secretariat (horse)", "Thor (character)"
        if _ANIMAL.search(m.group(1)):
            return "animal"
        if _PEOPLE.search(m.group(1)) and not _WORK_TITLE.search(title):
            return "person"
    head = _HEAD.split(_subject(desc), maxsplit=1)[0]
    if _ANIMAL.search(head) and not _NO_ANIMAL.search(head):
        return "animal"
    if _PEOPLE.search(head) and not _NOT_PEOPLE.search(head):
        return "person"
    return ""


def classify(entry: Mapping | None) -> Affinity:
    """The Magic color(s) of one record entry, and whether it is about a person, an animal or an event.
    Pure; cheap enough for a whole collection."""
    if not entry:
        return _NONE
    title, desc = entry.get("t") or "", entry.get("d") or ""
    # "Murder of ..." has the Biography tag as well, but not a birth year
    event = _is_event(title, desc) and not _BORN.search(desc)
    a = _colors(entry, event)
    kind = "event" if event else a.kind or _living(title, desc, {t.split("/", 1)[0] for t in entry.get("p") or ()})
    return replace(a, kind=kind) if kind != a.kind else a


def _colors(entry: Mapping, event: bool = False) -> Affinity:
    title, desc = entry.get("t") or "", entry.get("d") or ""
    tags = [t.split("/", 1)[0] for t in entry.get("p") or ()]
    tagset = set(tags)
    if not event and _is_person(desc, tagset):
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
        if ("R", WIDER) in said or (_WAR_WORDS.search(text) and not _NOT_A_WAR.search(text)):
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
           "kinds": {"person": 0, "animal": 0, "event": 0},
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
        if a.people:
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
    if a.people:
        lines.append("Color: none (about a person)")
    elif not a.colors:
        lines.append("Color: none (no theme matches)")
    else:
        theme = "exact theme" if a.level == EXACT else "wider theme"
        lines.append(f"Color: {' or '.join(COLOR_NAMES[c] for c in a.colors)} ({theme})")
        for c in a.colors:
            prefix = f"Why {COLOR_NAMES[c]}: " if len(a.colors) > 1 else "Why: "
            lines.append(prefix + "; ".join(a.reasons.get(c, ())))
    if a.kind:
        lines.append({"person": "About a person: only goes on creature cards",
                      "animal": "About an animal: only goes on creature cards",
                      "event": "About an event: only goes on instants and sorceries"}[a.kind])
    if entry.get("gone"):
        lines.append("The article no longer exists on Wikipedia.")
    return lines
