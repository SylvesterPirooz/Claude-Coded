"""Where the farm's card pictures live, shared by gacha_farm.py and gacha_gui.py.

    Open-Pack-Screenshots/Temp/       every card pulled, until you delete it
    Open-Pack-Screenshots/Favorites/  cards you starred

One AVIF per card, named <date>_<time>_<position>_<rarity>_<title>.avif. Starring moves the
file, so nothing is stored twice. Files are written under a temporary name and then renamed,
so the GUI never sees half a picture.
"""
from __future__ import annotations

import os
import re
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from wgtts import platform_paths

ROOT = Path(__file__).resolve().parent / "Open-Pack-Screenshots"
TEMP_DIR = ROOT / "Temp"
FAVORITES_DIR = ROOT / "Favorites"
RARITY_ORDER = ["C", "UC", "R", "SR", "SSR", "UR", "LR"]
AUTO_PRUNE = ("C", "UC")  # the only rarities the size limit may remove by itself

_NAME = re.compile(r"^(\d{4}-\d\d-\d\d_\d\d-\d\d-\d\d)_(\d+)_([A-Za-z]+)_(.*)\.avif$")


@dataclass(frozen=True)
class Card:
    path: Path
    stamp: str
    position: int
    rarity: str
    title: str
    size: int

    @property
    def favorite(self) -> bool:
        return self.path.parent == FAVORITES_DIR


def file_name(when: datetime, position: int, rarity: str, title: str) -> str:
    # Drop what Windows forbids in names; cap in bytes because file systems count bytes.
    safe = re.sub(r'[<>:"/\\|?*\x00-\x1f]+', " ", title)
    safe = re.sub(r"\s+", " ", safe).strip(" .")
    safe = safe.encode("utf-8")[:150].decode("utf-8", "ignore").strip(" .") or "card"
    return f"{when:%Y-%m-%d_%H-%M-%S}_{position}_{rarity}_{safe}.avif"


def save(image, name: str, quality: int) -> Path:
    TEMP_DIR.mkdir(parents=True, exist_ok=True)
    path = TEMP_DIR / name
    part = path.with_suffix(".part")
    image.save(part, "AVIF", quality=quality, speed=4)
    platform_paths.replace_with_retry(part, path)
    return path


def cards(folder: Path) -> list[Card]:
    """Cards in a folder, newest pack first and in pack order."""
    out = []
    try:
        entries = list(os.scandir(folder))
    except FileNotFoundError:
        return []
    for e in entries:
        m = _NAME.match(e.name)
        if not m:
            continue
        try:
            size = e.stat().st_size
        except FileNotFoundError:
            continue
        out.append(Card(Path(e.path), m[1], int(m[2]), m[3], m[4], size))
    out.sort(key=lambda c: c.position)
    out.sort(key=lambda c: c.stamp, reverse=True)
    return out


def set_favorite(card: Card, favorite: bool) -> Path:
    folder = FAVORITES_DIR if favorite else TEMP_DIR
    folder.mkdir(parents=True, exist_ok=True)
    dest = folder / card.path.name
    platform_paths.replace_with_retry(card.path, dest)
    return dest


def delete_temp(selected: list[Card]) -> int:
    """Delete these cards. Refuses anything outside Temp/, so favorites can't be lost."""
    n = 0
    for c in selected:
        if c.path.parent != TEMP_DIR:
            continue
        try:
            c.path.unlink()
            n += 1
        except FileNotFoundError:
            pass  # starred (moved) or already gone
    return n


def prune(limit_mb: float) -> int:
    """Keep Temp/ under the limit by removing the oldest C and UC cards. R and up are never
    removed here, so the folder can go over the limit if it is full of those."""
    if limit_mb <= 0:
        return 0
    have = cards(TEMP_DIR)
    excess = sum(c.size for c in have) - limit_mb * 1024 * 1024
    victims = []
    for c in reversed(have):
        if excess <= 0:
            break
        if c.rarity in AUTO_PRUNE:
            victims.append(c)
            excess -= c.size
    return delete_temp(victims)
