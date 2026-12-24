"""Plan an MTG skin request: identify every card state, look the cards up on Scryfall, decide
which states are skinnable, assign WikiGacha (WG) cards, build the faces to render and the TTS
Nickname/Description for every skinned state, plus a report.

    from wgtts.mtg.plan import plan_request, load_collection
    coll = load_collection(".wgtts-cache/collection_en.json")
    plan = plan_request(objects, coll, rng=1234)          # objects: list[model.ObjectDesc]
    for key, fp in plan.faces.items(): render(fp) ...      # unique FacePlans, deduped by key
    applies = plan.to_apply({key: (url, w, h, slot), ...}) # -> list[model.ObjectApply]
    print(plan.report.text())
    plan.generic_guids                                     # objects with no Magic card at all

Rules (SPEC_MTG.md "Agreed design"):
  * mechanics come from Scryfall Oracle data; only name, art and flavor come from WG cards
  * one WG card per oracle_id across the whole request (all copies share it); different
    oracle_ids get different WG cards while the collection allows
  * extra WG cards supply sub-names: 2nd..nth half of split/aftermath/room cards, the
    adventure / prepare spell, the flip bottom, and the BACK face of two-image DFCs (which also
    uses that WG card's art and flavor). One-image layouts use the main WG card's art.
  * WG cards with art are preferred for faces that show art; name-only sub-names take no-art
    WG cards first so art-having ones are kept for faces that show them
  * if two different oracle_ids must share a WG name, "named <self>" clauses keep the real name
  * with `affinities` (Wikipedia tags -> Magic colors) a card draws an article of its own color
    when one is free, but a card with art always beats one without; without them it is random
  * tokens, emblems, art series, planes, schemes, vanguards, front cards, augment/host
    (model.UNSKINNABLE_LAYOUTS) and meld RESULTS are never skinned (skin None)
  * unidentified cards inside a Magic object are left untouched and reported; objects without
    any identified Magic card are handed back to the generic skin (Plan.generic_guids)
"""
from __future__ import annotations

import dataclasses
import hashlib
import json
import os
import random
import re
from dataclasses import dataclass, field
from typing import Iterable, NamedTuple, Optional

from . import scryfall as sfmod
from .model import (NAME_CLOSE, NAME_OPEN, UNSKINNABLE_LAYOUTS, CardApply, FacePlan, ObjectApply,
                    ObjectDesc, PartPlan, SkinState, WGCard)
from .selfref import rename_self_refs

try:
    from .. import WGTTSError
except ImportError:  # pragma: no cover
    class WGTTSError(Exception):
        pass

DESCRIPTION_MAX = 1500
FLAVOR_SOFT_MIN, FLAVOR_MAX = 110, 140
NO_DESCRIPTION = "No description available."
COLOR_NAMES = {"W": "White", "U": "Blue", "B": "Black", "R": "Red", "G": "Green", "C": "Colorless"}
DFC_LAYOUTS = frozenset({"transform", "modal_dfc", "battle"})     # back face gets its own WG card
NAME_ROLE_MAIN, NAME_ROLE_BACK, NAME_ROLE_SUB = "main", "back", "sub"


# =========================================================================== result types
@dataclass
class StateSkinPlan:
    """The skin planned for ONE original state (rendered face + TTS text)."""
    face_key: str
    nickname: str
    description: str


@dataclass
class CardPlan:
    index: int                                   # CardDesc.index
    skins: list                                  # list[Optional[StateSkinPlan]], one per original state
    names: list = field(default_factory=list)    # real Oracle name per state ("" if unidentified)
    reasons: list = field(default_factory=list)  # per state: "" when skinned, else why not

    @property
    def skinned(self) -> bool:
        return any(s is not None for s in self.skins)


@dataclass
class ObjectPlan:
    guid: str
    kind: str
    name: str
    is_mtg: bool
    decision: str                                # why it is / isn't treated as a Magic object
    cards: list = field(default_factory=list)    # list[CardPlan]


@dataclass
class SkipEntry:
    guid: str
    object_name: str
    index: int            # CardDesc.index
    state: int            # 1-based original state
    name: str             # Oracle name, or the parsed Nickname for unidentified states
    reason: str


@dataclass
class Assignment:
    """WG cards chosen for one oracle_id."""
    oracle_id: str
    oracle_name: str
    layout: str
    main: WGCard
    back: Optional[WGCard] = None                # two-image DFC back face
    subs: list = field(default_factory=list)     # sub-name WG cards (split halves, adventure, flip...)
    shared: bool = False                         # main WG name also used by another oracle_id
    protect_named: bool = False                  # "named <self>" clauses keep the real name
    copies: int = 0                              # skinned states using this oracle_id
    match: str = ""                              # main: "exact" | "wider" | "type" | "random"; "" = colorless
    back_match: str = ""                         # same for `back` ("" also when affinities are off)


@dataclass
class PlanReport:
    counts: dict = field(default_factory=dict)
    skipped: list = field(default_factory=list)  # list[SkipEntry]
    warnings: list = field(default_factory=list)
    objects: list = field(default_factory=list)  # (guid, name, is_mtg, decision)

    def lines(self) -> list:
        c = self.counts
        out = [f"MTG skin plan: {c.get('objects', 0)} object(s) - {c.get('mtg_objects', 0)} Magic, "
               f"{c.get('generic_objects', 0)} handed to the generic skin; "
               f"{c.get('cards', 0)} card(s) in Magic objects, {c.get('states', 0)} state(s)"]
        out.append(f"  skinned: {c.get('cards_skinned', 0)} card(s) / {c.get('states_skinned', 0)} state(s) "
                   f"as {c.get('oracle_ids', 0)} distinct Magic card(s) -> {c.get('faces', 0)} unique face(s)")
        out.append(f"  WikiGacha cards used: {c.get('wg_used', 0)} of {c.get('collection', 0)} "
                   f"({c.get('collection_art', 0)} with art); names needed {c.get('names_needed', 0)}")
        cm = c.get("color_match")
        if cm:
            out.append(f"  color match: {cm['exact']} exact theme, {cm['wider']} wider theme, "
                       f"{cm['random']} random, {cm['colorless']} colorless"
                       + (f", {cm['type']} picked for the card type" if cm.get("type") else ""))
        if c.get("scryfall_calls") is not None:
            out.append(f"  Scryfall requests: {c['scryfall_calls']}")
        by = {}
        for s in self.skipped:
            by[s.reason] = by.get(s.reason, 0) + 1
        if by:
            out.append("  left untouched: " + ", ".join(f"{n} x {r}" for r, n in sorted(by.items())))
        for s in self.skipped:
            if s.reason.startswith("unidentified") or s.reason.startswith("unique back"):
                out.append(f"    - {s.object_name or s.guid} [{s.guid}] card {s.index} state {s.state}: "
                           f"{s.name or '(no name)'} ({s.reason})")
        for g, name, is_mtg, decision in self.objects:
            if not is_mtg:
                out.append(f"  generic: {name or g} [{g}] ({decision})")
        for w in self.warnings:
            out.append("  warning: " + w)
        return out

    def text(self) -> str:
        return "\n".join(self.lines())


@dataclass
class Plan:
    objects: list                                # list[ObjectPlan] (every requested object)
    faces: dict                                  # face key -> FacePlan (unique, insertion order)
    generic_guids: list                          # objects with no identified Magic card
    assignments: dict                            # oracle_id -> Assignment
    report: PlanReport

    def face_list(self) -> list:
        return list(self.faces.values())

    def to_apply(self, face_slots: dict) -> list:
        """face_slots: {face_key: (url, w, h, slot)} -> list[model.ObjectApply] for the Magic
        objects.  Cards with no skinned state (and objects without such cards) are omitted, so
        the Skinner never touches them.  Raises KeyError if a planned face has no slot."""
        out = []
        for op in self.objects:
            if not op.is_mtg:
                continue
            cards = []
            for cp in op.cards:
                if not cp.skinned:
                    continue
                skins = []
                for s in cp.skins:
                    if s is None:
                        skins.append(None)
                        continue
                    url, w, h, slot = face_slots[s.face_key]
                    skins.append(SkinState(url=url, w=int(w), h=int(h), slot=int(slot),
                                           nickname=s.nickname, description=s.description))
                cards.append(CardApply(index=cp.index, skins=skins))
            if cards:
                out.append(ObjectApply(guid=op.guid, cards=cards))
        return out


# =========================================================================== collection
def wgcard_from_dict(d: dict, base_dir: Optional[str] = None, lang: str = "en") -> Optional[WGCard]:
    """One collection-JSON item {id,title,flavor,abstract,rarity,art,masked[,url]} -> WGCard.
    Relative art paths resolve against base_dir; missing files count as no art."""
    if not isinstance(d, dict):
        return None
    try:
        cid = int(d.get("id"))
    except (TypeError, ValueError):
        return None
    title = _clean_title(d.get("title") or "")
    if not title or cid < 0:
        return None
    art = d.get("art") or d.get("art_path")
    if d.get("masked") or not isinstance(art, str) or not art.strip():
        art = None
    else:
        art = art.strip()
        if not os.path.isabs(art) and base_dir:
            art = os.path.join(base_dir, art)
        if not os.path.isfile(art):
            art = None
    flavor = d.get("flavor")
    flavor = flavor.strip() if isinstance(flavor, str) and flavor.strip() else None
    abstract = d.get("abstract") if isinstance(d.get("abstract"), str) else ""
    host = {"jp": "ja"}.get(lang, lang)
    url = d.get("url") if isinstance(d.get("url"), str) else f"https://{host}.wikipedia.org/?curid={cid}"
    return WGCard(id=cid, title=title, flavor=flavor, abstract=abstract.strip(),
                  rarity=str(d.get("rarity") or "C"), art_path=art, url=url)


def load_collection(path: str) -> list:
    """Read a collection JSON ({"lang","built","cards":[...]}) -> list[WGCard].
    Relative art paths are resolved against the JSON file's directory."""
    with open(path, encoding="utf-8") as f:
        data = json.load(f)
    base = os.path.dirname(os.path.abspath(path))
    lang = data.get("lang") or "en" if isinstance(data, dict) else "en"
    items = data.get("cards") if isinstance(data, dict) else data
    out = []
    for d in items or []:
        c = wgcard_from_dict(d, base, lang)
        if c:
            out.append(c)
    return _normalise_collection(out)


def _normalise_collection(collection) -> list:
    out, seen = [], set()
    for c in collection or []:
        if isinstance(c, dict):
            c = wgcard_from_dict(c)
        if not isinstance(c, WGCard) or c.id in seen:
            continue
        t = _clean_title(c.title)
        if not t:
            continue
        if t != c.title:
            c = dataclasses.replace(c, title=t)
        seen.add(c.id)
        out.append(c)
    return out


_SENTINELS = re.compile("[\ue000\ue001]")


def _clean_title(t: str) -> str:
    return re.sub(r"\s+", " ", _SENTINELS.sub("", t or "")).strip()


_DISAMBIG = re.compile(r"\s+\([^()]*\)$")


def display_name(title: str) -> str:
    """WG title as used on the card: a trailing Wikipedia disambiguator "(…)" is dropped
    ("Mercury (planet)" -> "Mercury") unless nothing would be left."""
    t = _clean_title(title)
    d = _DISAMBIG.sub("", t).strip()
    return d or t


# =========================================================================== flavor
_ABBREV = {"mr", "mrs", "ms", "dr", "st", "jr", "sr", "mt", "ft", "vs", "etc", "eg", "ie", "no", "nos",
           "co", "inc", "ltd", "corp", "approx", "c", "ca", "b", "d", "gen", "col", "lt", "sgt", "rev",
           "prof", "hon", "gov", "sen", "rep", "pres", "jan", "feb", "mar", "apr", "jun", "jul", "aug",
           "sep", "sept", "oct", "nov", "dec", "ave", "blvd", "rd", "op", "vol", "fig", "al", "cf",
           "est", "dept", "univ", "assn", "bros", "capt", "cmdr", "adm", "maj", "messrs", "fl", "pp"}
_SENT_END = re.compile(r"[.!?。！？](?:[\"”’')\]]*)(?=\s+[\"“‘(\[]?[A-Z0-9À-ÖØ-Þ]|\s*$)")
_PAREN = re.compile(r"\s*\([^()]*\)|\s*\[[^\[\]]*\]")       # parentheses and [IPA] brackets


def first_sentence(text: str) -> str:
    """First complete sentence of `text` (abbreviation- and initial-aware); the whole text if
    no sentence end is found."""
    t = re.sub(r"\s+", " ", text or "").strip()
    for m in _SENT_END.finditer(t):
        head = t[:m.start()]
        words = head.split()
        last = words[-1] if words else ""
        bare = last.strip("\"“”'‘’([").lower().replace(".", "")
        if t[m.start()] == ".":
            if re.fullmatch(r"(?:[A-Za-z]\.)+[A-Za-z]?", last + ".") and len(bare) <= 3:
                continue                            # initials / U.S. / e.g.
            if bare in _ABBREV or (len(bare) == 1 and bare.isalpha()):
                continue
        return t[:m.end()].strip()
    return t


def trim_flavor(text: str, hi: int = FLAVOR_MAX) -> str:
    """Cut to <= hi chars at a word boundary, ending in "…"."""
    t = text.strip()
    if t.endswith("...") and not t.endswith("...."):
        t = t[:-3].rstrip() + "…"
    if len(t) <= hi:
        return t
    cut = t[:hi - 1]
    sp = cut.rfind(" ")
    if sp >= 60:
        cut = cut[:sp]
    prev = None
    while prev != cut:                      # "Voivodeship, and" -> "Voivodeship" (no ",…")
        prev = cut
        cut = re.sub(r"[\s,;:\-–—(\[\"“'‘/]+$", "", cut)
        cut = re.sub(r"\s+(?:of|the|a|an|to|in|on|at|for|with|by|from|as|and|or|but)$", "", cut, flags=re.I)
    return cut.rstrip() + "…"


def abstract_flavor(abstract: str) -> Optional[str]:
    """First complete sentence of a WG abstract, trimmed to ~110-140 chars ("…" when cut)."""
    a = (abstract or "").strip()
    if not a or a == NO_DESCRIPTION:
        return None
    s = first_sentence(a)
    no_paren = re.sub(r"\s+([,.;:])", r"\1", _PAREN.sub("", s)).strip()
    if len(no_paren) >= 20:
        s = no_paren
    s = trim_flavor(s)
    return s or None


def choose_flavor(wg: WGCard) -> tuple:
    """-> (text, is_quote).  WG flavor (drawn in curly quotes) if present, else the abstract's
    first sentence.  Always literal text."""
    if wg.flavor:
        f = wg.flavor.strip()
        if len(f) >= 2 and f[0] in "\"“" and f[-1] in "\"”":
            f = f[1:-1].strip()
        if f:
            return f, True
    t = abstract_flavor(wg.abstract)
    return (t, False) if t else (None, False)


_BB = re.compile(r"\[(/?[biusx]|/?sub|/?sup|-|[0-9a-fA-F]{6}|[0-9a-fA-F]{8})\]")


def _no_bbcode(s: str) -> str:
    """Neutralise BBCode-looking runs in text taken from Wikipedia (TTS would interpret them)."""
    return _BB.sub(lambda m: "(" + m.group(1) + ")", s or "")


def _plain(s: str) -> str:
    return (s or "").replace(NAME_OPEN, "").replace(NAME_CLOSE, "")


# =========================================================================== helpers
def _seed_rng(rng) -> random.Random:
    if isinstance(rng, random.Random):
        return rng
    return random.Random(rng)


def _face_count(card: dict) -> int:
    return len(card.get("card_faces") or []) or 1


def _type_main(type_line: str) -> str:
    return (type_line or "").split(" — ")[0].strip()


def _is_token_or_emblem(type_line: str) -> bool:
    words = (type_line or "").split(" — ")[0].split()
    return "Token" in words or "Emblem" in words or (type_line or "").startswith("Card")


def _unit_layout(card: dict, face: Optional[dict]) -> str:
    if sfmod.layout_of(card) == "reversible_card" and face is not None:
        return face.get("layout") or "normal"
    return sfmod.layout_of(card)


class _StateRef:
    __slots__ = ("oi", "ci", "si", "sd", "ident", "card", "face", "reason", "confirmed", "skin")

    def __init__(self, oi, ci, si, sd, ident):
        self.oi, self.ci, self.si, self.sd, self.ident = oi, ci, si, sd, ident
        self.card = None        # Scryfall card JSON
        self.face = None        # face index this state shows
        self.reason = ""
        self.confirmed = False  # name-only identification confirmed by nickname shape / description
        self.skin = None        # StateSkinPlan once planned


def _desc_matches(desc: str, card: dict) -> bool:
    """Importer Descriptions carry the oracle text: confirm a name-only identification."""
    d = sfmod.norm_name(sfmod.strip_bbcode(desc or ""))[:60]
    if len(d) < 12:
        return False
    for f in sfmod.faces(card):
        o = sfmod.norm_name(f.get("oracle_text") or "")[:60]
        if o and (d.startswith(o[:30]) or o.startswith(d[:30])):
            return True
    return False


_OUR_SHEET = re.compile(r"/mtg/sheets/[0-9a-f]{64}\.jpg$|wgmtg_[0-9a-f]{16}\.jpg", re.I)


def _is_our_sheet(url, known) -> bool:
    if not url:
        return False
    return bool((known and url in known) or _OUR_SHEET.search(url))


_SF_BACK_IMG = re.compile(r"scryfall\.(?:io|com)/.*/back/", re.I)


def _back_url_is_back_face(r) -> bool:
    """A 1-state DFC whose TTS card back is the real back face image: skinning only the front
    would leave the real back (name, art) one flip away, so such cards are left alone."""
    bu = getattr(r.sd, "back_url", "") or ""
    if not bu:
        return False
    if _SF_BACK_IMG.search(bu):
        return True
    cid = (r.card or {}).get("id") or ""
    return bool(cid) and cid in bu


def _face_for_state(card: dict, ref: _StateRef, n_states: int) -> int:
    if not sfmod.is_two_image(card):
        return 0
    fl = sfmod.faces(card)
    nf = len(fl)
    hint = ref.ident.face_hint if ref.ident else None
    if hint == "back":
        return 1
    if hint == "front":
        return 0
    pn = ref.ident.parsed_name if ref.ident else None
    if not pn:
        pn = sfmod.parse_nickname(ref.sd.nickname)[0]
    if pn:
        n = sfmod.norm_name(pn)
        hits = [i for i, f in enumerate(fl)
                if n in {sfmod.norm_name(f.get("name")), sfmod.norm_name(f.get("printed_name")),
                         sfmod.norm_name(f.get("flavor_name"))} - {""}]
        if len(hits) == 1:
            return hits[0]
        if len(hits) > 1:
            return hits[min(ref.si, len(hits) - 1)]
    return min(ref.si, nf - 1) if n_states > 1 else 0


# =========================================================================== the planner
def plan_request(objects: Iterable[ObjectDesc], collection, rng=None, *, scry=None,
                 render_version: Optional[str] = None, fuzzy: bool = True,
                 protect_other_names: bool = True, log=None, skinned_urls=None,
                 affinities=None) -> Plan:
    """Plan one skin request.

    objects         list[model.ObjectDesc] as described by the Skinner (original states)
    collection      list[model.WGCard] (or collection-JSON card dicts) to pick skins from
    rng             random.Random, an int seed, or None (unseeded) - all choices go through it
    scry            a scryfall.Scryfall (default: cached client in .wgtts-cache/scryfall/) or
                    scryfall.StaticScryfall for offline tests
    render_version  string mixed into FacePlan keys (default: render.RENDER_VERSION, else "0")
    fuzzy           allow fuzzy /cards/named fallback for names in objects judged to be Magic
    protect_other_names  pass other cards' names in the request to the self-ref renamer
    skinned_urls    MTG sheet URLs this PC made (url_history.json): a state still showing one
                    of them is a skin the Skinner did not recognise - never skin over it
    affinities      {WG card id: object with .colors = {"W"|"U"|"B"|"R"|"G": score}}, where
                    score.level is 2 (exact theme) or 1 (wider theme).  Cards missing from it
                    have no color.  None or {} = no color matching (purely random)
    """
    objects = list(objects or [])
    rnd = _seed_rng(rng)
    scry = scry if scry is not None else sfmod.Scryfall()
    calls0 = getattr(scry, "calls", 0)
    rv = render_version if render_version is not None else _render_version()
    report = PlanReport()

    # ---------------------------------------------------------------- 1. identify
    refs: list = []                     # all _StateRef
    per_card: dict = {}                 # (oi, ci) -> [refs]
    unique_back: set = set()
    for oi, ob in enumerate(objects):
        for ci, cd in enumerate(ob.cards or []):
            states = list(cd.states or [])
            if any(getattr(s, "unique_back", False) for s in states):
                unique_back.add((oi, ci))
            lst = []
            for si, sd in enumerate(states):
                try:
                    ident = sfmod.identify_state(sd)
                except Exception:       # malformed state data must not sink the request
                    ident = None
                r = _StateRef(oi, ci, si, sd, ident)
                lst.append(r)
                refs.append(r)
            per_card[(oi, ci)] = lst

    # ---------------------------------------------------------------- 2. lookup (exact)
    # Privacy: plain names are only sent to Scryfall when they ARE Magic card names (checked
    # locally against Scryfall's card-name catalog).  Without the catalog, only objects that
    # already look like Magic (a machine id, an importer-shaped Nickname, or >= 3 named cards)
    # have their names looked up.
    try:
        catalog = scry.card_name_set() if hasattr(scry, "card_name_set") else None
    except Exception:
        catalog = None
    obj_hint: dict = {}
    for oi, ob in enumerate(objects):
        orefs = [r for r in refs if r.oi == oi and r.ident]
        obj_hint[oi] = (any(r.ident.strong for r in orefs)
                        or any(sfmod.nickname_looks_mtg(r.sd.nickname) for r in orefs)
                        or len({r.ci for r in orefs}) >= 3)

    def _sendable(r) -> bool:
        if r.ident.strong:
            return True
        if catalog is not None and r.ident.name:
            return sfmod.norm_name(r.ident.name) in catalog
        return obj_hint[r.oi]

    found = scry.lookup_many([r.ident for r in refs if r.ident and _sendable(r)], fuzzy_fallback=False)
    for r in refs:
        if r.ident and _sendable(r):
            r.card = found.get(r.ident.key)

    # ---------------------------------------------------------------- 3. Magic object decision
    obj_mtg: list = []
    for oi, ob in enumerate(objects):
        orefs = [r for r in refs if r.oi == oi]
        strong = [r for r in orefs if r.ident and r.ident.strong and r.card]
        named = [r for r in orefs if r.ident and not r.ident.strong]
        named_hit = [r for r in named if r.card]
        for r in named_hit:
            r.confirmed = sfmod.nickname_looks_mtg(r.sd.nickname) or _desc_matches(r.sd.description, r.card)
        n_cards_named = len({r.ci for r in named})
        n_cards_hit = len({r.ci for r in named_hit})
        if strong:
            ok, why = True, f"{len({r.ci for r in strong})} card(s) identified by Scryfall id/URL/Memo"
        elif any(r.confirmed for r in named_hit):
            ok, why = True, "importer-style names/descriptions matched Scryfall"
        elif n_cards_named >= 3 and n_cards_hit / max(1, n_cards_named) >= 0.6:
            ok, why = True, f"{n_cards_hit}/{n_cards_named} card names matched Scryfall"
        elif 1 <= n_cards_named < 3 and n_cards_hit == n_cards_named and catalog is not None \
                and all(sfmod.norm_name(r.ident.parsed_name or r.ident.name) in sfmod.card_names(r.card)
                        for r in named_hit):
            ok, why = True, f"every card name ({n_cards_hit}) is exactly a Magic card name"
        elif not orefs:
            ok, why = False, "no cards"
        elif n_cards_hit:
            ok, why = False, (f"only {n_cards_hit} of {max(1, n_cards_named)} card name(s) matched a Magic card; "
                              "not treated as a Magic deck")
        else:
            ok, why = False, "no Magic card identified"
        obj_mtg.append((ok, why))
        report.objects.append((ob.guid, ob.name, ok, why))
        if not ok:
            for r in orefs:
                r.card = None

    # ---------------------------------------------------------------- 4. fuzzy fallback (Magic objects only)
    if fuzzy:
        miss = [r for r in refs if obj_mtg[r.oi][0] and r.card is None and r.ident and r.ident.name]
        if miss:
            res = scry.lookup_many([r.ident for r in miss], fuzzy_fallback=True)
            for r in miss:
                r.card = res.get(r.ident.key)
            for asked, got in sorted(set(getattr(scry, "fuzzy_accepted", []) or [])):
                report.warnings.append(f"name '{asked}' read as the Magic card '{got}' (close spelling)")
            for asked, got in sorted(set(getattr(scry, "fuzzy_rejected", []) or [])):
                report.warnings.append(f"'{asked}' is not a Magic card name (closest: '{got}'); left untouched")

    # ---------------------------------------------------------------- 5. per-state face / skinnability
    for (oi, ci), lst in per_card.items():
        if not obj_mtg[oi][0]:
            continue
        n = len(lst)
        # sibling inference: an unidentified state of a 2-state two-image card is the other face
        known = [r for r in lst if r.card is not None]
        for r in lst:
            if r.card is not None:
                r.face = _face_for_state(r.card, r, n)
        if n == 2 and len(known) == 1 and sfmod.is_two_image(known[0].card):
            other = next(r for r in lst if r.card is None)
            other.card = known[0].card
            other.face = 1 - (known[0].face or 0)
        # two states of a two-image card claiming the same face: trust state order
        if n == 2 and all(r.card is not None for r in lst) and lst[0].card.get("id") == lst[1].card.get("id") \
                and sfmod.is_two_image(lst[0].card) and lst[0].face == lst[1].face:
            lst[0].face, lst[1].face = 0, 1
        back_face = any(r.card is not None and sfmod.is_two_image(r.card) and _back_url_is_back_face(r)
                        for r in lst)
        nested = any(_is_our_sheet(r.sd.face_url, skinned_urls) for r in lst)
        for r in lst:
            if (oi, ci) in unique_back:
                r.reason = "unique back sheet (not supported)"
                continue
            if nested:
                r.reason = ("unidentified: already Magic-skinned, but this Skinner doesn't know the sheet "
                            "(restore it with the Skinner that skinned it)")
                continue
            if back_face:
                r.reason = "unique back: double-faced card with its back face as the card back (not supported)"
                continue
            if r.card is None:
                r.reason = "unidentified"
                continue
            c = r.card
            fl = sfmod.faces(c)
            face = fl[r.face] if sfmod.is_two_image(c) and r.face is not None and r.face < len(fl) else None
            lay = _unit_layout(c, face)
            if sfmod.layout_of(c) in UNSKINNABLE_LAYOUTS or lay in UNSKINNABLE_LAYOUTS:
                r.reason = f"not skinned: {sfmod.layout_of(c) if sfmod.layout_of(c) in UNSKINNABLE_LAYOUTS else lay}"
            elif sfmod.is_meld_result(c):
                r.reason = "meld result (kept original)"
            elif _is_token_or_emblem((face or c).get("type_line") or c.get("type_line") or ""):
                r.reason = "not skinned: token/emblem type"
            elif not (face or c).get("oracle_id") and not c.get("oracle_id"):
                r.reason = "unidentified (no oracle id)"

    live = [r for r in refs if obj_mtg[r.oi][0] and r.card is not None and not r.reason]

    # ---------------------------------------------------------------- 6. units (one per oracle_id)
    units: dict = {}                    # oracle_id -> dict(card, face(for reversible), layout, ...)
    for r in live:
        uid, c, face = _unit_key(r)
        if uid not in units:
            units[uid] = {"card": c, "face": face, "layout": _unit_layout(c, face),
                          "reversible": sfmod.layout_of(c) == "reversible_card"}
    all_names = set()
    if protect_other_names:
        for r in live:
            c = r.card
            all_names.add(c.get("name") or "")
            for f in c.get("card_faces") or []:
                all_names.add(f.get("name") or "")
        all_names.discard("")

    coll = _normalise_collection(collection)
    if units and not coll:
        raise WGTTSError("the WikiGacha collection is empty: nothing to skin Magic cards with")

    # ---------------------------------------------------------------- 7. assign WG cards
    assignments = _assign(units, coll, rnd, affinities)
    names_needed = sum(1 + (1 if a.back is not None else 0) + len(a.subs) for a in assignments.values())

    # display names (drop "(…)" disambiguators unless that makes two different WG cards collide)
    used_wg = {}
    for a in assignments.values():
        for w in [a.main] + ([a.back] if a.back else []) + a.subs:
            used_wg[w.id] = w
    disp_by_id = {}
    by_disp: dict = {}
    for w in used_wg.values():
        by_disp.setdefault(display_name(w.title).lower(), set()).add(w.id)
    for w in used_wg.values():
        d = display_name(w.title)
        disp_by_id[w.id] = d if len(by_disp[d.lower()]) == 1 else _clean_title(w.title)

    # sharing: a main name used by more than one oracle_id (or as another card's sub-name)
    use_count: dict = {}
    for a in assignments.values():
        roles = [a.main] + ([a.back] if a.back else []) + a.subs
        for w in {x.id: x for x in roles}.values():
            k = disp_by_id[w.id].lower()
            use_count[k] = use_count.get(k, 0) + 1
    for uid, a in assignments.items():
        names_here = {disp_by_id[w.id].lower() for w in [a.main] + ([a.back] if a.back else []) + a.subs}
        a.shared = any(use_count[k] > 1 for k in names_here)
        a.protect_named = a.shared

    # ---------------------------------------------------------------- 8. faces + per-state skins
    faces: dict = {}
    face_cache: dict = {}               # (card id, face idx) -> (key, nickname, description)
    named_kept = set()
    for r in live:
        uid, c, _ = _unit_key(r)
        a = assignments[uid]
        ck = (c.get("id"), r.face if sfmod.is_two_image(c) else 0)
        if ck not in face_cache:
            fp, nick, desc, kept = _build_face(c, ck[1], a, disp_by_id, all_names, rv)
            if kept:
                named_kept.add(a.oracle_name)
            faces.setdefault(fp.key, fp)
            face_cache[ck] = (fp.key, nick, desc)
        key, nick, desc = face_cache[ck]
        a.copies += 1
        r.skin = StateSkinPlan(face_key=key, nickname=nick, description=desc)

    # ---------------------------------------------------------------- 9. assemble object plans + report
    obj_plans = []
    generic = []
    skipped = []
    n_cards = n_states = cards_sk = states_sk = 0
    already = {"generic": 0, "mtg": 0}
    for oi, ob in enumerate(objects):
        ok, why = obj_mtg[oi]
        op = ObjectPlan(guid=ob.guid, kind=ob.kind, name=ob.name, is_mtg=ok, decision=why)
        if not ok:
            generic.append(ob.guid)
            obj_plans.append(op)
            continue
        for ci, cd in enumerate(ob.cards or []):
            lst = per_card[(oi, ci)]
            n_cards += 1
            n_states += len(lst)
            if cd.skinned in already:
                already[cd.skinned] += 1
            cp = CardPlan(index=cd.index, skins=[], names=[], reasons=[])
            for r in lst:
                skin = r.skin
                nm = _state_oracle_name(r)
                cp.skins.append(skin)
                cp.names.append(nm)
                cp.reasons.append("" if skin else (r.reason or "not skinned"))
                if skin:
                    states_sk += 1
                else:
                    shown = nm or (sfmod.parse_nickname(r.sd.nickname)[0] or "").strip()
                    skipped.append(SkipEntry(ob.guid, ob.name, cd.index, r.si + 1, shown,
                                             r.reason or "not skinned"))
            if cp.skinned:
                cards_sk += 1
            op.cards.append(cp)
        obj_plans.append(op)
    report.skipped = skipped
    coll_art = sum(1 for w in coll if w.art_path)
    report.counts = {
        "objects": len(objects), "mtg_objects": sum(1 for o in obj_mtg if o[0]),
        "generic_objects": len(generic), "cards": n_cards, "states": n_states,
        "cards_skinned": cards_sk, "states_skinned": states_sk, "oracle_ids": len(assignments),
        "faces": len(faces), "collection": len(coll), "collection_art": coll_art,
        "wg_used": len(used_wg), "names_needed": names_needed,
        "already_skinned_generic": already["generic"], "already_skinned_mtg": already["mtg"],
        "scryfall_calls": getattr(scry, "calls", 0) - calls0,
    }
    if affinities:
        cm = {"exact": 0, "wider": 0, "random": 0, "colorless": 0}
        for a in assignments.values():
            for m in (a.match, a.back_match) if a.back is not None else (a.match,):
                m = m or "colorless"
                cm[m] = cm.get(m, 0) + 1
        report.counts["color_match"] = cm
    if assignments and len(coll) < names_needed:
        report.warnings.append(
            f"collection has {len(coll)} WikiGacha card(s) but {names_needed} names were needed: "
            "some names are reused")
    shared = sorted(a.oracle_name for a in assignments.values() if a.shared)
    if shared:
        report.warnings.append(f"{len(shared)} Magic card(s) share a WikiGacha name with another card "
                               + ("(collection too small)" if len(coll) < names_needed or not affinities else
                                  "(too few articles suit these cards, see FILTERS.md)") + "; their 'named …' clauses keep the real name")
    if named_kept:
        report.warnings.append("real name kept in 'named …' clause: " + ", ".join(sorted(named_kept)))
    if assignments and coll_art == 0:
        report.warnings.append("no WikiGacha card in the collection has art: faces use the placeholder")
    if already["generic"] or already["mtg"]:
        report.warnings.append(f"re-skinning {already['generic'] + already['mtg']} card(s) that were already "
                               f"skinned ({already['generic']} generic, {already['mtg']} Magic)")
    return Plan(objects=obj_plans, faces=faces, generic_guids=generic, assignments=assignments,
                report=report)


def _render_version() -> str:
    try:
        from . import render  # noqa: WPS433 - optional, owned by the render module
        return str(getattr(render, "RENDER_VERSION", "0"))
    except Exception:
        return "0"


def _unit_key(r: _StateRef):
    """-> (oracle_id, card, face-or-None).  Reversible cards: each face is its own card."""
    c = r.card
    if sfmod.layout_of(c) == "reversible_card":
        fl = sfmod.faces(c)
        f = fl[min(r.face or 0, len(fl) - 1)]
        return (f.get("oracle_id") or c.get("oracle_id") or c.get("id")), c, f
    return (c.get("oracle_id") or c.get("id")), c, None


def _state_oracle_name(r: _StateRef) -> str:
    c = r.card
    if not c:
        return ""
    if sfmod.is_two_image(c) and r.face is not None:
        fl = sfmod.faces(c)
        if r.face < len(fl):
            return fl[r.face].get("name") or c.get("name") or ""
    return c.get("name") or ""


# --------------------------------------------------------------------------- WG assignment
def _roles_for(unit: dict) -> tuple:
    """-> (needs_back, n_subs) for a unit."""
    c, face, lay = unit["card"], unit["face"], unit["layout"]
    if unit["reversible"]:
        return False, 0
    if lay in DFC_LAYOUTS or (sfmod.is_two_image(c) and lay not in UNSKINNABLE_LAYOUTS):
        return True, 0
    if lay in sfmod.ONE_IMAGE_MULTI_LAYOUTS or (c.get("card_faces") and not sfmod.is_two_image(c)):
        return False, max(0, _face_count(c) - 1)
    return False, 0


class _Pool:
    """Draws WG cards: unused art cards / unused no-art cards in a shuffled order, then reuse
    (least used first) avoiding the excluded ids where possible."""

    def __init__(self, coll: list, rnd: random.Random):
        art = [w for w in coll if w.art_path]
        noart = [w for w in coll if not w.art_path]
        rnd.shuffle(art)
        rnd.shuffle(noart)
        self.art, self.noart = art, noart
        self.order = art + noart
        self.uses = {w.id: 0 for w in coll}

    def take(self, prefer_art: bool, exclude: set) -> WGCard:
        first, second = (self.art, self.noart) if prefer_art else (self.noart, self.art)
        for lst in (first, second):
            for i, w in enumerate(lst):
                if w.id not in exclude:
                    lst.pop(i)
                    self.uses[w.id] += 1
                    return w
        # everything used once: reuse, least used first, preferring art when asked
        cands = [w for w in self.order if w.id not in exclude] or list(self.order)
        cands.sort(key=lambda w: (self.uses[w.id], 0 if (bool(w.art_path) == prefer_art) else 1))
        w = cands[0]
        self.uses[w.id] += 1
        return w


_BASIC_COLORS = {"Plains": "W", "Island": "U", "Swamp": "B", "Mountain": "R", "Forest": "G"}
_WUBRG = "WUBRG"
_ADD_MANA = re.compile(r"\badds?\b([^.\n]*)", re.I)
_ANY_COLOR = re.compile(r"\bany (?:one )?color\b|\bcombination of colors\b", re.I)


def _colors_in(symbols) -> frozenset:
    return frozenset(x for x in symbols or () if x in _WUBRG)


def _mana_colors(text: str) -> frozenset:
    """Colors of the {mana symbols} in a text, hybrid and Phyrexian ones included."""
    return frozenset(ch for sym in re.findall(r"\{([^{}]*)\}", text or "")
                     for ch in sym.split("/") if ch and ch in _WUBRG)


def _face_colors(card: dict, face: dict) -> tuple:
    """-> (Magic colors to match, is_basic_land) of a whole card (face is card) or one of its faces."""
    main, _, sub = (face.get("type_line") or card.get("type_line") or "").split(" // ")[0].partition(" — ")
    words = main.split()
    if "Land" not in words:
        return _colors_in(face.get("colors")) | _colors_in(face.get("color_indicator")), False
    if "Basic" in words:
        return frozenset(_BASIC_COLORS[w] for w in sub.split() if w in _BASIC_COLORS), True
    if face is not card:                # Scryfall gives produced_mana for both faces together
        added = " ".join(_ADD_MANA.findall(face.get("oracle_text") or ""))
        own = frozenset(_WUBRG) if _ANY_COLOR.search(added) else _mana_colors(added)
        if own:
            return own, False
    return _colors_in(card.get("produced_mana")) or _colors_in(card.get("color_identity")), False


# What an article is about (affinity.kind, see wikitags.KINDS and FILTERS.md) decides which cards may
# get it; an article about anything else can go on any card.
_THING, _LIVING, _HAPPENING, _UNKNOWN, _TOWN, _TRANSPORT, _VEHICLE, _AIRCRAFT, _FLYER, _STORY, _BUILDING, _GEAR, _OBJECT = range(13)
_KINDS = {"": _THING, "person": _LIVING, "animal": _LIVING, "event": _HAPPENING, "song": _HAPPENING, "town": _TOWN,
          "transport": _TRANSPORT, "vehicle": _VEHICLE, "aircraft": _AIRCRAFT, "flyer": _FLYER, "story": _STORY,
          "building": _BUILDING, "gear": _GEAR, "object": _OBJECT}
_NO_COLOR = frozenset({_TOWN, _TRANSPORT, _VEHICLE, _AIRCRAFT, _HAPPENING})
# Any card may get these, but the ones that ask for them (`own`) go first: for the others they come after all
# other colorless articles. One with a color is only asked for by cards of that color, or of none.
_SOFT = (_STORY, _BUILDING, _GEAR, _OBJECT)


class _Take(NamedTuple):
    """What a face takes: the kinds of article it accepts, and which of them it asks for by itself,
    whatever their color. `own` holds groups of kinds, tried at `step` in this order before that step's
    color match; `even`: the groups and the color match get the same chance to go first."""
    kinds: tuple
    own: tuple = ()
    step: str = "exact"
    even: bool = False


_FREE = (_THING, *_SOFT)
_SITES = (_TOWN, _BUILDING)
_ANY = _Take(_FREE)
_CREATURE = _Take((*_FREE, _LIVING))
_SPELL = _Take((*_FREE, _HAPPENING), ((_HAPPENING,),), "exact", True)
_ENCHANTMENT = _Take(_FREE, ((_STORY,),), "exact", True)
_SAGA = _Take(_FREE, ((_STORY,),))
_ARTIFACT = _Take(_FREE, ((_OBJECT, _GEAR),), "exact", True)
_EQUIPMENT = _Take(_FREE, ((_GEAR,), (_OBJECT,)))
_BASIC_LAND = _Take((*_FREE, _TOWN), (_SITES,), "wider", True)       # a Forest is a forest first
_COLORED_LAND = _Take((*_FREE, _TOWN), (_SITES,), "exact", True)
_COLORLESS_LAND = _Take((*_FREE, _TOWN, _TRANSPORT), (_SITES, (_TRANSPORT,)), "exact", True)
_VEHICLE_CARD = _Take((*_FREE, _VEHICLE), ((_VEHICLE,),))
_FLYING_VEHICLE = _Take((*_FREE, _VEHICLE, _AIRCRAFT, _FLYER), ((_AIRCRAFT,), (_VEHICLE,), (_FLYER,)))
_FLYING_CREATURE = _Take((*_FREE, _LIVING, _AIRCRAFT, _FLYER), ((_AIRCRAFT, _FLYER),))
_FLYING_OTHER = _Take((*_FREE, _AIRCRAFT, _FLYER), ((_AIRCRAFT, _FLYER),))


def _has_flying(card: dict, face: dict) -> bool:
    """Flying as a keyword of the face itself, not given to something else or only at times."""
    text = face.get("oracle_text")
    if text is None and face is card and card.get("card_faces"):
        text = card["card_faces"][0].get("oracle_text")
    for line in re.sub(r"\([^()]*\)", "", text or "").split("\n"):
        if re.match(r"LEVEL \d", line):         # from here on: only after leveling up
            break
        words = [w.strip().lower() for w in re.split(r"[,;]", line)]
        if words[0] == "flying" or (not line.rstrip().endswith((".", '"', "”")) and "|" not in line and "flying" in words):
            return True
    return False


def _makes_colors(card: dict, face: dict) -> bool:
    """Whether this land face makes colored mana. (Its color to match may still come from its other abilities.)"""
    sub = (face.get("type_line") or card.get("type_line") or "").split(" // ")[0].partition(" — ")[2]
    if any(w in _BASIC_COLORS for w in sub.split()):
        return True
    added = "" if face is card else " ".join(_ADD_MANA.findall(face.get("oracle_text") or ""))
    if added:
        return bool(_ANY_COLOR.search(added) or _mana_colors(added))
    return bool(_colors_in(card.get("produced_mana")))


def _accepts(card: dict, face: dict) -> _Take:
    """The kinds of article this face may get (of a whole card: its front). A land creature is a land."""
    main, _, sub = (face.get("type_line") or card.get("type_line") or "").split(" // ")[0].partition(" — ")
    types = main.split()
    if "Land" in types:
        if not _makes_colors(card, face):
            return _COLORLESS_LAND
        return _BASIC_LAND if "Basic" in types else _COLORED_LAND
    if "Instant" in types or "Sorcery" in types:
        return _SPELL
    flying = _has_flying(card, face)
    if "Vehicle" in sub.split():
        return _FLYING_VEHICLE if flying else _VEHICLE_CARD
    if "Creature" in types:
        return _FLYING_CREATURE if flying else _CREATURE
    if flying:
        return _FLYING_OTHER
    if "Equipment" in sub.split():
        return _EQUIPMENT
    if "Enchantment" in types:
        return _SAGA if "Saga" in sub.split() else _ENCHANTMENT
    return _ARTIFACT if "Artifact" in types else _ANY


def _main_accepts(unit: dict) -> _Take:
    c = unit["card"]
    return _accepts(c, unit["face"] or (sfmod.faces(c)[0] if sfmod.is_two_image(c) else c))


def _sub_accepts(unit: dict, idx: int) -> _Take:
    fl = unit["card"].get("card_faces") or []
    return _accepts(unit["card"], fl[idx] if idx < len(fl) else {})


def _main_colors(unit: dict) -> tuple:
    c = unit["card"]
    if unit["face"] is not None:        # one side of a reversible card
        return _face_colors(c, unit["face"])
    if sfmod.is_two_image(c):
        return _face_colors(c, sfmod.faces(c)[0])
    cols, basic = _face_colors(c, c)
    if not cols and "colors" not in c:
        cols = frozenset().union(*(_colors_in(f.get("colors")) for f in sfmod.faces(c)))
    return cols, basic


def _sub_colors(unit: dict, idx: int) -> frozenset:
    """A split half / adventure: the colors of its own mana cost; flip bottoms have none: the card's."""
    fl = unit["card"].get("card_faces") or []       # raw: faces() fills in the whole card's colors
    f = fl[idx] if idx < len(fl) else {}
    if f.get("mana_cost"):
        return _colors_in(f.get("colors")) | _mana_colors(f["mana_cost"])
    return _colors_in(f.get("colors")) or _main_colors(unit)[0]


class _ThemePool:
    """Like _Pool, but draws by Magic color.  A whole batch of draws is served step by step (every
    exact match first, then the wider ones, ...), so no card uses up an article whose color another
    card of the batch could still match.  A card only gets the kinds of article it accepts (_accepts);
    one whose tags aren't known (it could be any kind) only when nothing better is left."""
    STEPS = ("exact", "wider", "neutral", "other")

    def __init__(self, coll: list, rnd: random.Random, affinities):
        self.order = list(coll)
        rnd.shuffle(self.order)
        self.rnd = rnd
        self.uses = [0] * len(self.order)
        self.levels: list = []          # per article {color: 2 exact | 1 wider}
        self.kinds: list = []           # per article: its kind
        self.queues: dict = {}          # (has art, step, color or "", kind) -> [positions], next one last
        for i, w in enumerate(self.order):
            a = affinities.get(w.id)
            colors = getattr(a, "colors", None) or {}
            kind = _UNKNOWN if a is None else _KINDS.get(getattr(a, "kind", ""), _THING)
            self.kinds.append(kind)
            lv = {} if kind in _NO_COLOR else {
                c: (2 if s.level >= 2 else 1) for c, s in colors.items() if c in _WUBRG and s.level >= 1}
            self.levels.append(lv)
            art = bool(w.art_path)
            for c, n in lv.items():
                self.queues.setdefault((art, "exact" if n == 2 else "wider", c, kind), []).append(i)
            for c in (lv if kind in _SOFT and lv else ("",)):
                self.queues.setdefault((art, "own", c, kind), []).append(i)
            self.queues.setdefault((art, "other" if lv else "neutral", "", kind), []).append(i)
        for q in self.queues.values():
            q.reverse()

    def _level(self, i: int, target: frozenset) -> int:
        return max((n for c, n in self.levels[i].items() if c in target), default=0)

    def _unused(self, art: bool, step: str, target: frozenset, take: _Take) -> Optional[int]:
        """A random unused article for this step.  "other" needs no color check: a card only gets
        there once every article of its own colors (with the same art-ness) is taken."""
        kinds = take.kinds
        if step == "unknown":
            step, kinds = "neutral", (_UNKNOWN,)
        asked = {kind for group in take.own for kind in group}
        later = [kind for kind in kinds if kind in _SOFT and kind not in asked]
        keys = [(art, step, c, kind) for c in (sorted(target) if step in ("exact", "wider") else ("",)) for kind in kinds
                if not (step == "neutral" and kind in later)]
        if step == "other":
            keys += [(art, "neutral", "", kind) for kind in later]
        groups = [keys]
        if take.own and take.step == step:
            groups = [[(art, "own", c, kind) for kind in group for c in ("", *sorted(target))] for group in take.own] + groups
            if take.even:                       # (there are far more towns than exact matches)
                own = groups[:-1]
                if len(own) > 1:                # towns or transport: together one half of the even chance
                    self.rnd.shuffle(own)
                halves = [own, groups[-1:]]
                self.rnd.shuffle(halves)
                groups = halves[0] + halves[1]
        elif take.own and step == "neutral" and not target:     # colorless: what cards of that color left over
            groups = [[(art, "own", c, kind) for kind in group for c in _WUBRG] for group in take.own] + groups
        for group in groups:
            best = self._next(group)
            if best:
                return best.pop()
        return None

    def _next(self, keys: list) -> Optional[list]:
        """The queue among these whose next unused article comes first."""
        best = None
        for key in keys:
            q = self.queues.get(key) or []
            while q and self.uses[q[-1]]:
                q.pop()
            if q and (best is None or q[-1] < best[-1]):
                best = q
        return best

    def _reuse(self, prefer_art: bool, target: frozenset, exclude: set, take: _Take) -> int:
        kinds = take.kinds
        every = range(len(self.order))
        cands = [i for i in every if self.order[i].id not in exclude] or every
        # sharing a name beats an article of the wrong kind
        cands = ([i for i in cands if self.kinds[i] in kinds] or [i for i in every if self.kinds[i] in kinds]
                 or [i for i in cands if self.kinds[i] == _UNKNOWN]
                 or [i for i in every if self.kinds[i] == _UNKNOWN] or cands)

        def cost(i):
            lv = self._level(i, target)
            return (self.uses[i], bool(self.order[i].art_path) != prefer_art,
                    2 - lv if lv else (3 if self.levels[i] else 2), i)
        return min(cands, key=cost)

    def draw(self, wants: list, prefer_art: bool) -> list:
        """wants: [(colors, taken, _Take)] in priority order; `taken` is the set of article ids the
        Magic card already uses (updated here).  -> [(WGCard, "exact"|"wider"|"type"|"random"|"")]"""
        got: list = [None] * len(wants)
        left = list(range(len(wants)))
        rounds = [(art, step) for art in (prefer_art, not prefer_art) for step in self.STEPS]
        for art, step in rounds + [(prefer_art, "unknown"), (not prefer_art, "unknown")]:
            if left:
                rest = []
                if step == "neutral":   # creatures, spells and lands have articles of their own: they choose last
                    left.sort(key=lambda n: (len(wants[n][2].kinds), n))
                elif step == "exact":   # Equipment before other artifacts, Sagas before other enchantments
                    left.sort(key=lambda n: (not wants[n][2].own or wants[n][2].even, n))
                else:
                    left.sort()
                for n in left:
                    i = self._unused(art, step, wants[n][0], wants[n][2])
                    if i is None:
                        rest.append(n)
                    else:
                        got[n] = self._use(i, *wants[n])
                left = rest
        for n in left:                  # every article is used: share, least used first
            got[n] = self._use(self._reuse(prefer_art, *wants[n]), *wants[n])
        return got

    def _use(self, i: int, target: frozenset, taken: set, take: _Take) -> tuple:
        self.uses[i] += 1
        taken.add(self.order[i].id)
        if any(self.kinds[i] in group for group in take.own) and not (
                self.kinds[i] in _SOFT and self._level(i, target)):
            return self.order[i], "type"
        return self.order[i], ("random", "wider", "exact")[self._level(i, target)] if target else ""


def _assign_by_color(units: dict, coll: list, rnd: random.Random, affinities) -> dict:
    """_assign with color matching: basic lands choose first, then single-color cards, then
    multicolor ones (fewest colors first), then colorless ones; random order within each group."""
    pool = _ThemePool(coll, rnd, affinities)
    uids = list(units)
    rnd.shuffle(uids)
    taken: dict = {uid: set() for uid in units}

    def rank(colors, basic=False):
        return 0 if basic and colors else len(colors) or 9

    def draw(wants, prefer_art):        # wants: [(rank, uid, colors, kinds of article)]
        wants.sort(key=lambda w: w[0])
        res = pool.draw([(cols, taken[uid], kinds) for _, uid, cols, kinds in wants], prefer_art)
        return [(uid, wg, match) for (_, uid, _, _), (wg, match) in zip(wants, res)]

    # 1) mains, 2) DFC backs (both show art), 3) name-only sub-names
    wants = []
    for uid in uids:
        cols, basic = _main_colors(units[uid])
        wants.append((rank(cols, basic), uid, cols, _main_accepts(units[uid])))
    mains = {uid: (wg, match) for uid, wg, match in draw(wants, True)}
    out = {uid: _new_assignment(uid, u, *mains[uid]) for uid, u in units.items()}
    wants = []
    for uid in uids:
        if _roles_for(units[uid])[0]:
            fl = sfmod.faces(units[uid]["card"])
            back = fl[min(1, len(fl) - 1)]
            cols, basic = _face_colors(units[uid]["card"], back)
            wants.append((rank(cols, basic), uid, cols, _accepts(units[uid]["card"], back)))
    for uid, wg, match in draw(wants, True):
        out[uid].back, out[uid].back_match = wg, match
    # one round per sub-name position, so the names stay in the order of the card's parts
    for k in range(max((_roles_for(u)[1] for u in units.values()), default=0)):
        wants = []
        for uid in uids:
            if _roles_for(units[uid])[1] > k:
                cols = _sub_colors(units[uid], k + 1)
                wants.append((rank(cols), uid, cols, _sub_accepts(units[uid], k + 1)))
        for uid, wg, _ in draw(wants, False):
            out[uid].subs.append(wg)
    return out


def _new_assignment(uid: str, u: dict, main: WGCard, match: str = "") -> Assignment:
    c, face = u["card"], u["face"]
    nm = (face or c).get("name") or c.get("name") or ""
    return Assignment(oracle_id=uid, oracle_name=nm, layout=u["layout"], main=main, match=match)


def _assign(units: dict, coll: list, rnd: random.Random, affinities=None) -> dict:
    out: dict = {}
    if not units:
        return out
    # Order-independent and request-specific: the same seed with the objects selected in another
    # order gives the same names, and two different decks skinned with the same --seed (separate
    # watch requests) don't get the same WikiGacha names.
    units = {k: units[k] for k in sorted(units)}
    salt = hashlib.sha256((str(rnd.getrandbits(64)) + "\n" + "\n".join(units)).encode()).hexdigest()
    if affinities:
        return _assign_by_color(units, coll, random.Random(salt), affinities)
    pool = _Pool(coll, random.Random(salt))
    # 1) mains: one per oracle_id, distinct while possible, art first
    for uid, u in units.items():
        out[uid] = _new_assignment(uid, u, pool.take(True, set()))
    # 2) DFC backs (show art), 3) name-only sub-names (no art needed)
    for uid, u in units.items():
        needs_back, _ = _roles_for(u)
        if needs_back:
            a = out[uid]
            a.back = pool.take(True, {a.main.id})
    for uid, u in units.items():
        _, n_subs = _roles_for(u)
        a = out[uid]
        for _ in range(n_subs):
            a.subs.append(pool.take(False, {a.main.id} | {s.id for s in a.subs}))
    return out


# --------------------------------------------------------------------------- faces
def _part_kind(card: dict, idx: int, face: dict) -> str:
    lay = sfmod.layout_of(card)
    if lay == "adventure":
        return "main" if idx == 0 else "adventure"
    if lay == "prepare":
        return "main" if idx == 0 else "prepare"
    if lay == "flip":
        return "flip_top" if idx == 0 else "flip_bottom"
    if "Room" in (face.get("type_line") or "").split(" — ")[-1].split():
        return "room"
    if idx > 0 and ((face.get("oracle_text") or "").startswith("Aftermath")
                    or ("Aftermath" in (card.get("keywords") or []) and idx == _face_count(card) - 1)):
        return "aftermath"
    return "split_half"


def _stat(p: PartPlan) -> str:
    if p.power is not None or p.toughness is not None:
        return f"{p.power or '0'}/{p.toughness or '0'}"
    if p.loyalty is not None:
        return f"Loyalty {p.loyalty}"
    if p.defense is not None:
        return f"Defense {p.defense}"
    return ""


def _flavor_allowed(card: dict, parts: list, lay: str) -> bool:
    if lay == "leveler":
        return False
    return not any("Planeswalker" in (p.type_line or "").split(" — ")[0] for p in parts)


def _build_face(card: dict, fi: int, a: Assignment, disp: dict, all_names: set, rv: str):
    """-> (FacePlan, nickname, description, named_clause_kept)"""
    lay_card = sfmod.layout_of(card)
    fl = sfmod.faces(card)
    two = sfmod.is_two_image(card)
    reversible = lay_card == "reversible_card"
    main_name = disp[a.main.id]
    if two and not reversible:
        new_face_names = [main_name, disp[a.back.id] if a.back else main_name]
        new_face_names += [main_name] * (len(fl) - len(new_face_names))
    elif not two and len(fl) > 1:
        new_face_names = [main_name] + [disp[s.id] for s in a.subs]
        new_face_names += [main_name] * (len(fl) - len(new_face_names))
    else:
        new_face_names = [main_name]

    if reversible:
        f = fl[fi]
        card_name, face_names, type_line = f.get("name") or "", [], f.get("type_line") or ""
        own_names = {card_name}
    else:
        card_name = card.get("name") or ""
        face_names = [f.get("name") or "" for f in card.get("card_faces") or []]
        type_line = card.get("type_line") or ""
        own_names = {card_name} | set(face_names)
    own_low = [n.lower() for n in own_names if n]
    others = sorted(n for n in all_names
                    if n not in own_names and not any(n.lower() in o for o in own_low))

    def rename(text, idx):
        return rename_self_refs(text or "", card_name, face_names, main_name, new_face_names,
                                type_line=type_line or None, face_index=idx if face_names else None,
                                other_names=others, wrap=True, protect_named=a.protect_named)

    named_kept = False

    def part_from(f, idx, kind, new_name, cost=None):
        nonlocal named_kept
        txt = rename(f.get("oracle_text"), idx)
        if a.protect_named and re.search(r"\bnamed " + re.escape(f.get("name") or card_name), txt or ""):
            named_kept = True
        return PartPlan(kind=kind, oracle_name=f.get("name") or card_name, new_name=new_name,
                        mana_cost=f.get("mana_cost") if cost is None else cost,
                        type_line=f.get("type_line") or "", rules_text=txt,
                        power=f.get("power"), toughness=f.get("toughness"),
                        loyalty=f.get("loyalty"), defense=f.get("defense"))

    wg = a.main
    dfc_side = back_hint = None
    if reversible:
        f = fl[fi]
        parts = [part_from(f, None, "main", main_name)]
        colors, ci = f.get("colors") or [], f.get("color_indicator")
        lay = f.get("layout") or "normal"
    elif two:
        f = fl[fi]
        parts = [part_from(f, fi, "main", new_face_names[fi])]
        colors, ci = f.get("colors") or [], f.get("color_indicator")
        lay = lay_card
        dfc_side = "front" if fi == 0 else "back"
        if fi > 0 and a.back is not None:
            wg = a.back
        other = fl[1 - fi] if len(fl) == 2 else None
        if other is not None:
            if lay_card == "modal_dfc":
                back_hint = _type_main(other.get("type_line")) or None
            elif fi == 0 and other.get("power") is not None:
                back_hint = f"{other.get('power')}/{other.get('toughness')}"
    elif len(fl) > 1:
        parts = []
        top_cost = fl[0].get("mana_cost") or ""
        for i, f in enumerate(fl):
            kind = _part_kind(card, i, f)
            cost = top_cost if kind == "flip_bottom" and not f.get("mana_cost") else None
            parts.append(part_from(f, i, kind, new_face_names[i], cost))
        colors, ci = card.get("colors") or [], card.get("color_indicator")
        lay = lay_card
    else:
        f = fl[0]
        parts = [part_from(f, None, "main", main_name)]
        colors, ci = card.get("colors") or f.get("colors") or [], card.get("color_indicator") or f.get("color_indicator")
        lay = lay_card

    flavor, is_quote = choose_flavor(wg)
    if not _flavor_allowed(card, parts, lay):
        flavor, is_quote = None, False
    credit = f"Wikipedia: {wg.title} · CC BY-SA 4.0"
    fp = FacePlan(key="", layout=lay, parts=parts, colors=list(colors or []),
                  color_indicator=list(ci) if ci else None,
                  produced_mana=list(card.get("produced_mana")) if card.get("produced_mana") else None,
                  rarity=card.get("rarity") or "common",
                  frame_effects=list(card.get("frame_effects") or []), dfc_side=dfc_side,
                  back_hint=back_hint, flavor=flavor, flavor_is_quote=is_quote,
                  art_path=wg.art_path, wg_id=wg.id, wg_rarity=wg.rarity, credit=credit)
    oracle_id = (fl[fi].get("oracle_id") if reversible else card.get("oracle_id")) or a.oracle_id
    face_index = fi if two else 0
    content = json.dumps(dataclasses.asdict(fp), sort_keys=True, ensure_ascii=False)
    digest = hashlib.sha1(content.encode("utf-8")).hexdigest()[:10]
    fp.key = f"{oracle_id}:{face_index}:{wg.id}:{rv}:{digest}"

    if len(parts) > 1:
        nickname = " // ".join(p.new_name for p in parts)
        oracle_line = card_name
    else:
        nickname = parts[0].new_name
        oracle_line = parts[0].oracle_name
    desc = _description(oracle_line, parts, fp, wg)
    return fp, nickname, desc, named_kept


def _description(oracle_line: str, parts: list, fp: FacePlan, wg: WGCard) -> str:
    """[b]Oracle name:[/b] <real name>\\n<mana cost> · <type line>\\n<rules text>\\n[b]<stat>[/b]
    \\n\\n<flavor>\\nWikipedia: <title> · CC BY-SA 4.0 · <host>/?curid=<id>   (≤ DESCRIPTION_MAX)"""
    def blocks(rules_limit=None):
        out = []
        for p in parts:
            b = []
            if len(parts) > 1:
                b.append(f"[b]{_no_bbcode(p.new_name)}[/b] ({p.oracle_name})")
            ind = ""
            if fp.color_indicator and not p.mana_cost:
                ind = "Color indicator: " + "/".join(COLOR_NAMES.get(x, x) for x in fp.color_indicator)
            head = " · ".join(x for x in (p.mana_cost, ind, p.type_line) if x)
            if head:
                b.append(head)
            rules = _plain(p.rules_text).strip()
            if rules_limit is not None and len(rules) > rules_limit:
                rules = rules[:max(0, rules_limit - 1)].rstrip() + "…"
            if rules:
                b.append(rules)
            st = _stat(p)
            if st:
                b.append(f"[b]{st}[/b]")
            out.append("\n".join(b))
        return "\n\n".join(out)

    head = f"[b]Oracle name:[/b] {oracle_line}"
    host = re.sub(r"^https?://", "", wg.url or f"en.wikipedia.org/?curid={wg.id}")
    credit = f"Wikipedia: {_no_bbcode(wg.title)} · CC BY-SA 4.0 · {host}"
    flavor = ""
    if fp.flavor:
        flavor = _no_bbcode(f"“{fp.flavor}”" if fp.flavor_is_quote else fp.flavor)
    body = blocks()
    text = "\n".join([head, body]) + ("\n\n" + flavor + "\n" if flavor else "\n\n") + credit
    if len(text) <= DESCRIPTION_MAX:
        return text
    text = "\n".join([head, body]) + "\n\n" + credit          # drop flavor first
    if len(text) <= DESCRIPTION_MAX:
        return text
    over = len(text) - DESCRIPTION_MAX
    longest = max(len(_plain(p.rules_text)) for p in parts)
    body = blocks(max(40, longest - over - 4 * len(parts)))
    return ("\n".join([head, body]) + "\n\n" + credit)[:DESCRIPTION_MAX]
