"""Rewrite an MTG card's references to itself so they use the card's new (WikiGacha) name.

Rules basis (Comprehensive Rules, 2026-11-06 edition):
  201.5   Text that refers to the object it's on by name means just that object.
  201.5c  A shortened version of the card's own name is treated as the full name
          ("Phage" on Phage the Untouchable, "Arlinn" on Arlinn, the Moon's Fury).
  201.6   Alternate-name printings: the printed alternate name may appear in rules text and
          refers to the Oracle name.  This is exactly our situation, so a self-reference that
          uses the new name is still read as the card's real name.
  Since the Foundations (Nov 2024) Oracle update most permanents say "this creature",
  "this land", "this Vehicle", "this spell" ... and need no rewriting at all; names remain on
  instants/sorceries ("Shock deals 2 damage"), legendary short names, characteristic-defining
  abilities ("Tarmogoyf's power"), "named <this card>" deck/count clauses, meld clauses and
  "<Name> can be your commander".

What is NOT changed (other cards keep their real Oracle names; players must be able to find them):
  "Partner with <other>", "(Melds with <other>.)", "meld them into <result>", "named <other card>",
  a short name that is the start of a longer, different name ("Mishra, Lost to Phyrexia" on
  Mishra, Claimed by Gix), "<Short>'s <Capitalized>" ("Urza's Saga", always), a name used as
  its own subtype ("each Garruk you control", "another Ajani"), names glued to other words
  ("Snow-Covered Plains" when the card is Plains), and names that are also rules words
  ("Exile", "Regenerate", "Fear", "Plains", "Sacrifice") unless the context is clearly the card
  itself ("Exile deals", "named Exile", "Exile's").
  The type line is never passed through here: subtypes such as "Urza's" or "Jace" must not change.

Public API:
  rename_self_refs(oracle_text, card_name, face_names, new_name, new_face_names,
                   *, type_line=None, face_index=None, other_names=(),
                   wrap=True, protect_named=False) -> str
  find_self_refs(...same args minus wrap...) -> list of (start, end, matched, replacement)

  wrap=True           every inserted name is wrapped in model.NAME_OPEN / NAME_CLOSE so the
                      renderer draws it literally (no {symbol} parsing, no reminder italics).
  protect_named=True  keep the REAL name in "named <self>" clauses (used when the collection is
                      too small and this card's WikiGacha name is shared with another card).

Port of the research prototype (.wgtts-dev/mtg-research/selfref.py, 86/86 tests); the test
suite lives outside the package.
"""
from __future__ import annotations

import json
import os
import re
from functools import lru_cache

from .model import NAME_CLOSE, NAME_OPEN

HERE = os.path.dirname(os.path.abspath(__file__))
CATALOG_PATH = os.path.join(HERE, "data", "catalogs.json")   # Scryfall type/keyword catalogs

# Fallback vocabulary if the Scryfall catalogs are not cached next to this file.
_FALLBACK_VOCAB = {
    "artifact", "battle", "creature", "enchantment", "instant", "land", "planeswalker", "sorcery",
    "kindred", "tribal", "legendary", "basic", "snow", "world", "ongoing", "plains", "island",
    "swamp", "mountain", "forest", "desert", "gate", "cave", "sphere", "lair", "locus", "mine",
    "power-plant", "tower", "urza's", "town", "exile", "destroy", "sacrifice", "regenerate", "fight",
    "scry", "mill", "counter", "tap", "untap", "attach", "cast", "play", "reveal", "discard", "explore",
    "investigate", "proliferate", "transform", "flying", "fear", "flash", "haste", "lifelink",
    "vigilance", "trample", "reach", "deathtouch", "defender", "menace", "ward", "hexproof",
    "indestructible", "shroud", "intimidate", "protection", "equip", "fog", "clue", "food",
    "treasure", "blood", "rat", "wall", "sliver", "goblin", "elf", "human", "wizard", "dragon",
}

# Words that can never be a short name on their own (titles / function words / common verbs).
_NOT_SHORT = {
    "the", "a", "an", "of", "and", "lord", "lady", "captain", "general", "grand", "sir", "dame",
    "king", "queen", "prince", "princess", "high", "elder", "master", "saint", "admiral",
    "commander", "duke", "baron", "count", "chief", "doctor", "professor", "will", "may", "can",
    "all", "one", "two", "first", "last", "great", "old", "young", "little", "big", "mister", "miss",
}

# Context that marks a vocabulary-word name as the card itself ("Exile deals", "named Exile").
_SELF_AFTER = re.compile(
    r"(?:'s\b|’s\b| deals\b| enters\b| has\b| gets\b| is\b| isn't\b| can't\b| can be your commander"
    r"| attacks\b| blocks\b| becomes\b| gains\b| loses\b| dies\b| leaves\b| was\b| would\b)"
)
_SELF_BEFORE = re.compile(r"(?:\bnamed |\bcast |\bexile |\breturn |\bsacrifice |\bcounter )$")

# Phrases whose following name is some OTHER card and must keep its real Oracle name.
_OTHER_NAME_LEADS = re.compile(
    r"(?:Partner with |partner with |Melds with |melds with |meld them into )"
)
_NAME_RUN_END = re.compile(r"(?: \(|\.|\n|\)|$)")

_APOS = "['’]"


@lru_cache(maxsize=2)
def vocabulary(include_planeswalker_types: bool = True) -> frozenset:
    """Rules words (types, subtypes, keywords, keyword actions, ability words), lowercased.

    Planeswalker subtypes (Jace, Gideon, Arlinn ...) are excluded when deciding short names,
    because those are exactly the legendary short names (CR 201.5c)."""
    words = set(_FALLBACK_VOCAB)
    try:
        with open(CATALOG_PATH, encoding="utf-8") as f:
            cats = json.load(f)
        for cat, vals in cats.items():
            if cat == "planeswalker-types" and not include_planeswalker_types:
                continue
            for v in vals:
                words.add(v.lower())
    except (OSError, ValueError):
        pass
    return frozenset(words)


def _name_regex(name: str) -> str:
    # Escape, let ASCII and typographic apostrophes match each other.
    return re.sub(r"\\?['’]", _APOS, re.escape(name))


def short_names(name: str) -> list[str]:
    """Candidate shortened names (CR 201.5c) for a legendary card name."""
    cands: list[str] = []
    if ", " in name:
        cands.append(name.split(", ", 1)[0])                 # Arlinn, the Pack's Hope -> Arlinn
    else:
        m = re.match(r"^(.+?) (?:the|of) ", name)            # Zur the Enchanter, Kaalia of the Vast
        if m:
            cands.append(m.group(1))
        words = name.split()
        if len(words) >= 2:
            cands.append(words[0])                           # Garruk Relentless, Edgar Markov
    vocab = vocabulary(include_planeswalker_types=False)
    out = []
    for c in cands:
        if c == name or len(c) < 2:
            continue
        if c.lower() in _NOT_SHORT or c.lower() in vocab:
            continue                                         # Sliver Queen, Lord Windgrace, Captain ...
        if c not in out:
            out.append(c)
    return out


def _is_legendary(type_line: str | None, idx: int | None, n_faces: int) -> bool:
    if type_line is None:
        return False
    parts = [p.strip() for p in type_line.split("//")]
    if idx is not None and len(parts) == n_faces and n_faces > 1:
        return "Legendary" in parts[idx]
    return "Legendary" in type_line


def _masked_spans(text: str, other_names) -> list[tuple[int, int]]:
    spans = []
    for m in _OTHER_NAME_LEADS.finditer(text):
        end = _NAME_RUN_END.search(text, m.end())
        spans.append((m.end(), end.start() if end else len(text)))
    for nm in other_names or ():
        if not nm:
            continue
        for m in re.finditer(r"(?<![\w'’-])" + _name_regex(nm) + r"(?![\w-])", text):
            spans.append(m.span())
    return spans


def _extends_into_other_name(text: str, end: int) -> bool:
    """True if the matched name continues into a longer proper name ("Mishra, Lost to Phyrexia")."""
    rest = text[end:]
    if re.match(r"['’]s [A-Z]", rest):                     # Urza's Saga, Mishra's Factory
        return True
    if re.match(r", (?:(?:the|of) )?[A-Z]", rest):          # Mishra, Lost ... / Gisela, the Broken ...
        return True
    if re.match(r" (?:of |the )?[A-Z][\w'’-]*", rest):        # Gideon Blackblade, Shock Troops
        return True
    return False


def _build_candidates(card_name, face_names, new_name, new_face_names, type_line, face_index):
    """List of (name, replacement, kind) with kind in {"full","short"}; longest names first."""
    face_names = list(face_names or [])
    new_face_names = list(new_face_names or [])
    if len(new_face_names) < len(face_names):
        new_face_names += [new_name] * (len(face_names) - len(new_face_names))
    cands: dict[str, tuple[str, str]] = {}

    def add(name, repl, kind):
        if name and name not in cands:
            cands[name] = (repl, kind)

    # Full names: the current face first so ties resolve to it.
    order = list(range(len(face_names)))
    if face_index is not None and 0 <= face_index < len(face_names):
        order.remove(face_index)
        order.insert(0, face_index)
    add(card_name, new_name, "full")
    for i in order:
        add(face_names[i], new_face_names[i], "full")
    if not face_names:
        add(card_name, new_name, "full")
    # Short names (CR 201.5c), only for legendary faces.
    n = len(face_names) or 1
    sources = [(i, face_names[i], new_face_names[i]) for i in order] or [(None, card_name, new_name)]
    for i, fname, fnew in sources:
        if not _is_legendary(type_line, i, n):
            continue
        for s in short_names(fname):
            add(s, fnew, "short")
    return sorted(((k, v[0], v[1]) for k, v in cands.items()), key=lambda t: -len(t[0]))


_NAMED_BEFORE = re.compile(r"\bnamed $")
# A name used as a SUBTYPE takes a determiner or "you control"; a self-reference never does.
_SUBTYPE_BEFORE = re.compile(r"(?:\b(?:[Ee]ach|[Aa]nother|[Oo]ther|[Tt]arget|[Aa]|[Aa]n|[Aa]ll|[Nn]o) |\bnon-)$")
_SUBTYPE_AFTER = re.compile(r"(?:s)? (?:you|an opponent|your opponents) (?:control|don't control|controls)\b"
                            r"|(?:s)? (?:cards?|spells?|permanents?)\b")


def find_self_refs(oracle_text, card_name, face_names, new_name, new_face_names,
                   *, type_line=None, face_index=None, other_names=(), protect_named=False):
    text = oracle_text or ""
    cands = _build_candidates(card_name, face_names, new_name, new_face_names, type_line, face_index)
    vocab = vocabulary()
    masks = _masked_spans(text, other_names)
    face_new = new_name
    if face_index is not None and new_face_names and 0 <= face_index < len(new_face_names):
        face_new = new_face_names[face_index]

    subtypes = set()
    for part in (type_line or "").split("//"):
        if "—" in part:
            subtypes.update(part.split("—", 1)[1].split())
    hits = []
    # Legacy placeholders (never in current Oracle text, but cheap to support).
    for m in re.finditer(r"\bCARDNAME\b|~", text):
        hits.append((m.start(), m.end(), m.group(0), face_new))

    if cands:
        lookup = {c[0]: c for c in cands}
        # also map apostrophe variants back to the candidate
        pattern = re.compile(
            r"(?<![\w'’-])(" + "|".join(_name_regex(c[0]) for c in cands) + r")(?![\w-])")
        for m in pattern.finditer(text):
            s, e = m.span(1)
            matched = m.group(1)
            key = matched if matched in lookup else matched.replace("’", "'")
            if key not in lookup:
                key = next((k for k in lookup if k.replace("’", "'") == key.replace("’", "'")), None)
                if key is None:
                    continue
            name, repl, kind = lookup[key]
            if any(a <= s < b for a, b in masks):
                continue
            before, after = text[max(0, s - 12):s], text[e:]
            if protect_named and _NAMED_BEFORE.search(before):
                continue                           # shared WG name: keep the real name here
            if re.match(_APOS + r"s [A-Z]", after):
                continue                           # "Urza's Saga", "Koma's Coil": another card/token
            if _extends_into_other_name(text, e) and not _SELF_AFTER.match(after):
                continue
            if kind == "short" and re.match(r" planeswalkers?\b", after):
                continue                           # "a Jace planeswalker card" = subtype, not the card
            if name in subtypes and (_SUBTYPE_BEFORE.search(text[max(0, s - 10):s])
                                     or _SUBTYPE_AFTER.match(after)):
                continue                           # "each Garruk you control" = the subtype
            risky = kind == "full" and name.lower() in vocab   # "Exile", "Plains", "Fear" (shorts pre-filtered)
            if risky and not (_SELF_AFTER.match(after) or _SELF_BEFORE.search(before)):
                continue
            hits.append((s, e, matched, repl))
    hits.sort()
    # drop overlaps (keep earliest / longest)
    out, last = [], -1
    for h in hits:
        if h[0] >= last:
            out.append(h)
            last = h[1]
    return out


def rename_self_refs(oracle_text, card_name, face_names, new_name, new_face_names,
                     *, type_line=None, face_index=None, other_names=(), wrap=True,
                     protect_named=False):
    """Return oracle_text with references to this card (full or short name) replaced.

    oracle_text     text of ONE face (or the whole card for single-faced cards)
    card_name       Scryfall card name, e.g. "Fire // Ice" or "Tarmogoyf"
    face_names      list of face names ([] or [card_name] for single-faced cards)
    new_name        new WikiGacha name for the card (front face)
    new_face_names  new name per face (same length as face_names)
    type_line       Scryfall type line (needed to enable legendary short names, CR 201.5c)
    face_index      which face oracle_text belongs to (short names resolve to that face)
    other_names     extra names to protect (e.g. every other card name in the deck)
    wrap            wrap inserted names in NAME_OPEN/NAME_CLOSE (default True)
    protect_named   leave "named <self>" clauses with the real name
    """
    text = oracle_text or ""
    pieces, pos = [], 0
    for s, e, _matched, repl in find_self_refs(text, card_name, face_names, new_name, new_face_names,
                                               type_line=type_line, face_index=face_index,
                                               other_names=other_names,
                                               protect_named=protect_named):
        pieces.append(text[pos:s])
        # plain string, never a regex template
        pieces.append(NAME_OPEN + repl + NAME_CLOSE if wrap else repl)
        pos = e
    pieces.append(text[pos:])
    return "".join(pieces)
