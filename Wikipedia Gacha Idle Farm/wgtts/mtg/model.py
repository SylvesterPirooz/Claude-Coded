"""Shared data model for MTG mode (written first so every module agrees).

Pipeline:  TTS deck  --describe-->  CardDesc  --scryfall-->  oracle card JSON
           --plan-->  FacePlan (one per rendered face, with PartPlan(s))
           --render-->  409x585 face images  --sheets/upload-->  URLs
           --apply-->  per-card skins sent back to the Skinner in TTS.

Inserted WikiGacha names inside rules text are wrapped in NAME_OPEN/NAME_CLOSE so the
renderer draws them literally (no {symbol} parsing, no reminder-text italics). Flavor
text is ALWAYS literal text: the renderer must never parse {…} in it.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Optional

NAME_OPEN = "\ue000"   # private-use sentinels around an inserted (new) name
NAME_CLOSE = "\ue001"

# Scryfall layouts we never skin (left exactly as they are).
UNSKINNABLE_LAYOUTS = frozenset({
    "token", "double_faced_token", "emblem", "art_series", "planar", "scheme",
    "vanguard", "front_card", "augment", "host",
})


@dataclass
class StateDesc:
    """One ORIGINAL state of a TTS card, as reported by the Skinner's describe call."""
    nickname: str = ""
    description: str = ""
    memo: str = ""
    gm_notes: str = ""
    face_url: str = ""            # FaceURL of this state's CustomDeck entry ("" for built-in cards)
    back_url: str = ""
    sheet_w: int = 1
    sheet_h: int = 1
    slot: int = 0                 # CardID % 100
    unique_back: bool = False
    card_type: int = 0            # CustomDeck Type (card shape)
    extra: dict = field(default_factory=dict)   # e.g. C2TTSData, anything else useful for identify


@dataclass
class CardDesc:
    """One card (inside a deck, or a loose card) — its ORIGINAL states in state order."""
    index: int                    # 1-based position in the deck's ContainedObjects (1 for a loose card)
    states: list[StateDesc]       # original state 1..N (if already skinned, the Skinner reports the originals)
    active: int = 1               # which original state is currently showing (1-based)
    skinned: str = "none"         # "none" | "generic" | "mtg"   (current status before this request)


@dataclass
class ObjectDesc:
    guid: str
    kind: str                     # "Deck" | "Card"
    name: str
    cards: list[CardDesc]


@dataclass
class WGCard:
    """A WikiGacha card chosen as a skin (subset of wgtts.cards.CardView + art)."""
    id: int
    title: str
    flavor: Optional[str]         # cleaned WikiGacha flavor_text or None
    abstract: str                 # cleaned abstract
    rarity: str                   # WikiGacha rarity (not shown on MTG faces except tiny footer tag)
    art_path: Optional[str]       # local cached art file, None if no art / masked
    url: str                      # https://en.wikipedia.org/?curid=N


@dataclass
class PartPlan:
    """One named part drawn on a face: the whole face for normal cards; one half/inset for
    split, aftermath, room, adventure, prepare (omen), flip."""
    kind: str                     # "main" | "split_half" | "aftermath" | "room" | "adventure" | "prepare" | "flip_top" | "flip_bottom"
    oracle_name: str              # real Oracle name of this part (shown on the 201.6 "Oracle name" line)
    new_name: str                 # WikiGacha title used as this part's name
    mana_cost: str                # Scryfall string, e.g. "{1}{R}", "" if none
    type_line: str                # never renamed
    rules_text: str               # oracle text with self-refs renamed; inserted names wrapped in NAME_OPEN/CLOSE
    power: Optional[str] = None
    toughness: Optional[str] = None
    loyalty: Optional[str] = None
    defense: Optional[str] = None


@dataclass
class FacePlan:
    """Everything needed to render ONE TTS card face (409x585)."""
    key: str                      # stable id: f"{oracle_id}:{face_index}:{wg_main_id}:{render_version}"
    layout: str                   # Scryfall layout of the card
    parts: list[PartPlan]         # 1 for normal/DFC faces; 2+ for one-image multi-part layouts
    colors: list[str]             # face colours (W/U/B/R/G); [] colourless
    color_indicator: Optional[list[str]] = None
    produced_mana: Optional[list[str]] = None   # for land frame tint / basic land big symbol
    rarity: str = "common"        # MTG rarity: common/uncommon/rare/mythic/special/bonus
    frame_effects: list[str] = field(default_factory=list)
    dfc_side: Optional[str] = None   # None | "front" | "back"  (two-image layouts)
    back_hint: Optional[str] = None  # e.g. "4/4" grey hint on a transforming front (712.2c)
    flavor: Optional[str] = None     # literal text, already chosen/trimmed; renderer may shrink/drop it
    flavor_is_quote: bool = False    # True when it is the WikiGacha flavor line (draw in curly quotes)
    art_path: Optional[str] = None   # WikiGacha art (None -> placeholder)
    wg_id: int = 0                   # WikiGacha card (curid) for the footer credit
    wg_rarity: str = ""              # tiny footer tag only
    credit: str = ""                 # footer credit line (built by the planner)


@dataclass
class SkinState:
    """What the Skinner should put in ONE skinned state (paired with an original state)."""
    url: str                      # sheet URL
    w: int                        # sheet grid
    h: int
    slot: int                     # 0-based row-major
    nickname: str
    description: str


@dataclass
class CardApply:
    index: int
    skins: list[Optional[SkinState]]   # one per ORIGINAL state, same order; None = keep that state unskinned


@dataclass
class ObjectApply:
    guid: str
    cards: list[CardApply]
