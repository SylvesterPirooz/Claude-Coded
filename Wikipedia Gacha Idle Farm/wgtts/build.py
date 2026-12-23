"""Build pipeline: backup -> cards -> art -> incremental sprite sheets -> uploads ->
WikiGacha Skinner object (saved-object file, optionally spawned on the table).

Manifest (CACHE_DIR/manifest_<lang>.json, one per collection language; a --limit test
run plans on a copy, CACHE_DIR/manifest_<lang>_limit.json, so it never disturbs the
real placement):
  {"version":1,"render_version":"…","lang":"en",
   "back":{"hash":…,"url":…|null}, "logo":{"hash":…,"url":…|null},
   "sheets":[{"hash":…,"cards":[id,…<=70],"url":…|null,"file":"sheets/<hash>.jpg"}],
   "cards":{"<id>":{"title":…,"sheet":<index>,"slot":<0-based>}},
   "url_history":[every sheet URL ever baked]}   # baked as "known" so old skins restore

Art-only (default): only cards with usable art (a cached image, not masked) go on the sheets
and into the Skinner's pool; --include-no-art keeps the "NO IMAGE" faces too. A collection
with no art at all falls back to every card. The Magic collection cache stays complete.

Incremental rules: placed cards keep their sheet/slot; a sheet whose hash is unchanged
and that has a url is neither re-rendered nor re-uploaded; new cards (seed-shuffled)
top up the last sheet if it has room, then fill new sheets; existing sheets are never
reshuffled (--rebuild reshuffles everything). When the cards would fit in noticeably fewer
sheets (needs_repack: e.g. after half the cards were left out) every card is repacked into full
sheets, in its existing relative order. A sheet whose hash didn't change keeps its URL. A
RENDER_VERSION change changes every sheet hash, so everything is re-rendered and re-uploaded
with the same placement. Every URL an old sheet had stays in url_history (restore keeps working
after --prune-cloud deletes those files).
The manifest is saved after every render and every upload, so an interrupted build
resumes where it stopped.
"""

from __future__ import annotations

import hashlib
import json
import os
import random
import re
import shutil
import tempfile
import time
import uuid
from dataclasses import asdict, dataclass, field
from datetime import datetime
from pathlib import Path

from . import CACHE_DIR, SKINNER_LUA, WGTTSError, platform_paths
from .art import ArtCache, ArtRequest, load_rgb
from .progress import ProgressLine
from .backup import card_records, decode_wgbak
from .cards import CardView, art_source, clean_abstract, normalize, tts_description

MANIFEST_VERSION = 1
SHEET_CAP = 70
SHEET_COLS, SHEET_ROWS = 10, 7
JPEG_QUALITY = 88
GMNOTES = "wikigacha-skinner"
# SAVED_OBJECTS (module attribute, kept for compatibility) = default_saved_objects(), resolved
# lazily (see __getattr__ below) because it may ask TTS / the OS.
SPAWN_CHUNK = 200 * 1024          # bytes of object JSON per `lua run`
TILE_SCALE = 2.0
TILE_THICKNESS = 0.2


class BuildError(WGTTSError):
    pass


def default_saved_objects(tts=None) -> Path:
    """TTS's "Saved Objects" folder on this OS ($WGTTS_SAVED_OBJECTS, the folder TTS reports,
    Documents\\My Games\\... on Windows, ~/.local/share/... on Linux)."""
    from . import platform_paths
    return Path(platform_paths.saved_objects_dir(tts=tts))


def __getattr__(name):          # module attribute SAVED_OBJECTS, evaluated lazily
    if name == "SAVED_OBJECTS":
        return default_saved_objects()
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


@dataclass
class BuildOptions:
    backup: Path
    passphrase: str = field(repr=False)
    object_name: str = "WikiGacha Skinner"
    spawn: bool = False
    upload: bool = True
    rebuild: bool = False
    limit: int | None = None
    cloud_folder: str = "WikiGacha"
    preview: int = 0
    lang: str | None = None
    name_prefix: str = ""                   # prefix for cloud file names (tests: "zz_wgtest_")
    include_no_art: bool = False            # also put cards without art on the sheets
    prune_cloud: bool = False               # after a successful upload, delete our unreferenced sheets
    cache_dir: Path = CACHE_DIR
    saved_objects_dir: Path | None = None   # None: default_saved_objects(tts) (TTS's own folder)
    skinner_path: Path = SKINNER_LUA


@dataclass
class BuildResult:
    lang: str = ""
    cards: int = 0
    sheets: int = 0
    rendered: int = 0
    uploaded: int = 0
    assets_uploaded: int = 0                # back/logo images uploaded this run
    reused: int = 0
    art_ok: int = 0
    art_missing: int = 0
    art_masked: int = 0
    pool: int = 0                           # cards on the sheets (the Skinner's pool)
    left_out: int = 0                       # cards without art left out (art-only)
    pruned: int = 0                         # old sheet files deleted from the cloud (--prune-cloud)
    pruned_bytes: int = 0
    object_file: Path | None = None
    thumb_file: Path | None = None
    spawned_guid: str | None = None
    replaced: int = 0
    previews: list[Path] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)


# --------------------------------------------------------------------------- manifest
def _atomic_write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=path.name + ".", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
        umask = os.umask(0)
        os.umask(umask)
        os.chmod(tmp, 0o666 & ~umask)
        platform_paths.replace_with_retry(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


class Manifest:
    def __init__(self, path: Path):
        self.path = path
        self.data: dict = {}

    @classmethod
    def load(cls, path: Path) -> "Manifest":
        m = cls(path)
        try:
            d = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(d, dict) and d.get("version") == MANIFEST_VERSION and isinstance(d.get("sheets"), list):
                m.data = d
        except (OSError, ValueError):
            pass
        return m

    def save(self) -> None:
        _atomic_write(self.path, json.dumps(self.data, ensure_ascii=False, indent=1))

    @property
    def sheets(self) -> list[dict]:
        return self.data.setdefault("sheets", [])


# CardView fields not drawn on the face: changing them must not re-render/re-upload a sheet
_NOT_ON_FACE = ("count", "favorite")


def art_digest(path) -> str | None:
    """Content hash of a cached art file (None: no art)."""
    if not path:
        return None
    try:
        return hashlib.sha1(Path(path).read_bytes()).hexdigest()[:16]
    except OSError:
        return None


def card_token(card: CardView, art: str | bool | None) -> str:
    """Everything that affects a card's rendered face (art = art_digest(), or a bool)."""
    d = asdict(card)
    for k in _NOT_ON_FACE:
        d.pop(k, None)
    d["art"] = art if isinstance(art, str) else bool(art)
    return json.dumps(d, ensure_ascii=False, sort_keys=True)


def sheet_hash(render_version: str, ids: list[int], tokens: dict[int, str]) -> str:
    h = hashlib.sha256()
    h.update(f"{render_version}\n".encode())
    for i in ids:
        h.update(f"{i}\t{tokens[i]}\n".encode())
    return h.hexdigest()


def remember_urls(d: dict, urls) -> None:
    """Append http(s) URLs to the manifest's url_history (no duplicates, order kept)."""
    hist = [u for u in d.get("url_history") or [] if isinstance(u, str)]
    have = set(hist)
    for u in urls:
        if isinstance(u, str) and u.startswith("http") and u not in have:
            hist.append(u)
            have.add(u)
    if hist or "url_history" in d:
        d["url_history"] = hist


def needs_repack(n_sheets: int, n_cards: int) -> bool:
    """Would the cards fit in noticeably fewer sheets? (e.g. after half the cards were left out).
    Then plan_sheets repacks everything into full sheets; otherwise placement stays incremental."""
    ideal = -(-n_cards // SHEET_CAP)
    if n_sheets <= ideal:
        return False
    # only on a low average fill: losing a few percent of the cards (which would re-upload every
    # sheet on a repack) keeps the incremental placement
    return n_cards < 0.85 * n_sheets * SHEET_CAP


def plan_sheets(manifest: Manifest, ids: list[int], tokens: dict[int, str], render_version: str,
                lang: str, rebuild: bool, rng: random.Random | None = None) -> list[str]:
    """Update manifest placement in place for the current card ids. Returns notes."""
    notes = []
    d = manifest.data
    fresh = rebuild or not d or d.get("lang") != lang
    if d and d.get("lang") not in (None, lang) and not rebuild:
        notes.append(f"collection language changed ({d.get('lang')} -> {lang}): rebuilding all sheets")
    current = set(ids)
    # every URL the old sheets had stays in url_history (baked as "known"), so cards skinned with
    # them are still recognised and restored after a repack/rebuild, even if those files are gone
    remember_urls(d, [s.get("url") for s in d.get("sheets") or [] if isinstance(s, dict)])
    old_sheets = [] if fresh else [s for s in d.get("sheets", []) if isinstance(s, dict)]
    # an unchanged image (same hash) keeps its uploaded URL even if it moves in the list
    old_urls = {s.get("hash"): s.get("url") for s in old_sheets if s.get("hash") and s.get("url")}
    sheets: list[dict] = []
    placed: set[int] = set()
    removed = 0
    for s in old_sheets:
        cards = []
        for c in s.get("cards") or []:
            if isinstance(c, int) and c in current and c not in placed:
                cards.append(c)
                placed.add(c)
            else:
                removed += 1
        if cards:
            sheets.append({"hash": s.get("hash"), "cards": cards, "url": s.get("url"), "file": s.get("file")})
    if removed:
        notes.append(f"{removed:,} card(s) no longer on the sheets (not in this backup, or left out) were dropped")
    new = [i for i in ids if i not in placed]
    if new:
        rng = rng or random.Random(int(hashlib.sha256(",".join(map(str, sorted(new))).encode()).hexdigest()[:16], 16))
        new = sorted(new)
        rng.shuffle(new)
        if sheets and len(sheets[-1]["cards"]) < SHEET_CAP:
            room = SHEET_CAP - len(sheets[-1]["cards"])
            sheets[-1]["cards"].extend(new[:room])
            new = new[room:]
        for k in range(0, len(new), SHEET_CAP):
            sheets.append({"hash": None, "cards": new[k:k + SHEET_CAP], "url": None, "file": None})
    if needs_repack(len(sheets), sum(len(s["cards"]) for s in sheets)):
        flat = [c for s in sheets for c in s["cards"]]        # each card's existing relative order
        was = len(old_sheets)
        sheets = [{"hash": None, "cards": flat[k:k + SHEET_CAP], "url": None, "file": None}
                  for k in range(0, len(flat), SHEET_CAP)]
        notes.append(f"repacked {len(flat):,} cards into {len(sheets):,} full sheet{'s' if len(sheets) != 1 else ''}"
                     f" (was {was:,})")
    for s in sheets:
        h = sheet_hash(render_version, s["cards"], tokens)
        if h != s["hash"]:
            s["hash"], s["url"] = h, old_urls.get(h)
        s["file"] = f"sheets/{h}.jpg"
    d["version"] = MANIFEST_VERSION
    d["render_version"] = render_version
    d["lang"] = lang
    d.setdefault("back", {"hash": None, "url": None})
    d.setdefault("logo", {"hash": None, "url": None})
    d["sheets"] = sheets
    return notes


def has_art(card: CardView, art_paths: dict) -> bool:
    """Usable art: a cached image that isn't masked."""
    return bool(art_paths.get(card.id)) and not card.image_masked


def art_pool(cards: list[CardView], art_paths: dict, include_no_art: bool, log=print
             ) -> tuple[list[CardView], int]:
    """The cards that go on the sheets: only those with art, unless include_no_art (or no card
    has art: then all of them, with a warning; the Skinner is never built empty).
    Returns (pool, number left out)."""
    if include_no_art:
        return list(cards), 0
    pool = [c for c in cards if has_art(c, art_paths)]
    if not pool:
        log("  warning: no card has art; keeping every card on the sheets")
        return list(cards), 0
    left = len(cards) - len(pool)
    if left:
        log(f"  {left:,} card{'s' if left != 1 else ''} without art left out (use --include-no-art to keep them)")
    return pool, left


def refresh_card_index(manifest: Manifest, cards: dict[int, CardView]) -> None:
    idx = {}
    for si, s in enumerate(manifest.sheets):
        for slot, cid in enumerate(s["cards"]):
            idx[str(cid)] = {"title": cards[cid].title, "sheet": si, "slot": slot}
    manifest.data["cards"] = idx


# --------------------------------------------------------------------------- helpers
def _image_hash(im) -> str:
    h = hashlib.sha256()
    h.update(f"{im.mode}{im.size}".encode())
    h.update(im.tobytes())
    return h.hexdigest()


def _save_jpeg(im, path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".part")
    im.save(tmp, "JPEG", quality=JPEG_QUALITY, optimize=True)
    platform_paths.replace_with_retry(tmp, path)


def _save_png(im, path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".part")
    im.save(tmp, "PNG", optimize=True)
    platform_paths.replace_with_retry(tmp, path)


def _safe_filename(name: str) -> str:
    n = re.sub(r'[\x00-\x1f/\\:*?"<>|]', "_", name).strip().strip(".")
    if not n:
        raise BuildError("--object-name is empty after removing characters that can't be in a file name.")
    return n[:120]


def _lua_quote(s: str) -> str:
    from .ttscli import lua_long_string
    return lua_long_string(s)


ART_PATIENCE = 60.0         # seconds a build spends on pictures that won't download (see ArtCache)


def art_progress(label: str, total: int) -> tuple[ProgressLine, callable]:
    """ArtCache.prefetch progress -> one updating line "<label>: 812/7,240 images (31 without art)".
    prefetch only reports the images it downloads (todo of them); the others were cached."""
    pl = ProgressLine(label, total, "images")

    def cb(done, todo, failed=0):
        pl.update(max(0, pl.total - todo) + done, f"{failed:,} without art" if failed else "")
    return pl, cb


def cloud_index(tts, folder: str) -> dict[str, dict]:
    """One paged cloud.list of `folder`: {file name: file entry}."""
    out: dict[str, dict] = {}
    offset = 0
    while offset is not None:
        res = tts.call("cloud.list", {"folder": folder, "offset": offset, "limit": 200}, 30) or {}
        for f in res.get("files") or []:
            if isinstance(f, dict) and isinstance(f.get("name"), str):
                out.setdefault(f["name"], f)
        nxt = res.get("nextOffset")
        offset = nxt if isinstance(nxt, int) and nxt > offset else None
    return out


def upload_file(tts, path: Path, name: str, folder: str, staging: Path,
                cloud_index: dict[str, dict] | None = None) -> tuple[str, bool]:
    """Upload `path` as `name` to the TTS cloud folder; never resubmits: if a file of that name is
    already there (an earlier, interrupted run) its URL is reused. Returns (url, was_uploaded).
    `cloud_index` (from cloud_index()) avoids one cloud.list per file; it is updated in place."""
    if cloud_index is not None:
        found = cloud_index.get(name)
    else:
        found = tts.cloud_find(folder, name)
    if found and isinstance(found.get("url"), str) and found["url"].startswith("http") \
            and not found.get("uploading"):
        (Path(staging) / name).unlink(missing_ok=True)
        return found["url"], False
    if found:
        raise BuildError(f"{name} is still being uploaded by an earlier run. Wait a minute, then "
                         "run the same command again (it will not upload it twice).")
    # Upload sources live in a persistent folder and are deleted only after a successful
    # upload: an interrupted/timed-out upload may still be reading them.
    Path(staging).mkdir(parents=True, exist_ok=True)
    up = Path(staging) / name
    if not up.is_file():
        try:
            os.link(path, up)
        except OSError:
            shutil.copyfile(path, up)
    url = tts.cloud_upload(up, folder)
    up.unlink(missing_ok=True)
    if cloud_index is not None:
        cloud_index[name] = {"name": name, "url": url}
    return url, True


def _cloud_index_or_none(tts, folder: str, log=print) -> dict[str, dict] | None:
    try:
        return cloud_index(tts, folder)
    except (WGTTSError, AttributeError, TypeError, ValueError) as e:
        log(f"  (could not list the cloud folder '{folder}' at once: {e}; checking file by file)")
        return None


def baked_card(card: CardView) -> dict:
    """A card as the Skinner's baked state stores it ({"i","n","d"})."""
    return {"i": card.id, "n": card.title, "d": tts_description(card)}


# --------------------------------------------------------------------------- object JSON
def make_object(name: str, logo_url: str, lua: str, state_json: str, description: str) -> dict:
    return {
        "GUID": uuid.uuid4().hex[:6],
        "Name": "Custom_Tile",
        "Transform": {"posX": 0.0, "posY": 1.5, "posZ": 0.0, "rotX": 0.0, "rotY": 180.0, "rotZ": 0.0,
                      "scaleX": TILE_SCALE, "scaleY": 1.0, "scaleZ": TILE_SCALE},
        "Nickname": name,
        "Description": description,
        "GMNotes": GMNOTES,
        "AltLookAngle": {"x": 0.0, "y": 0.0, "z": 0.0},
        "ColorDiffuse": {"r": 1.0, "g": 1.0, "b": 1.0},
        "LayoutGroupSortIndex": 0,
        "Value": 0,
        "Locked": False,
        "Grid": True,
        "Snap": True,
        "IgnoreFoW": False,
        "MeasureMovement": False,
        "DragSelectable": True,
        "Autoraise": True,
        "Sticky": True,
        "Tooltip": True,
        "GridProjection": False,
        "HideWhenFaceDown": False,
        "Hands": False,
        "CustomImage": {
            "ImageURL": logo_url,
            "ImageSecondaryURL": logo_url,
            "ImageScalar": 1.0,
            "WidthScale": 0.0,
            "CustomTile": {"Type": 3, "Thickness": TILE_THICKNESS, "Stackable": False, "Stretch": True},
        },
        "LuaScript": lua,
        "LuaScriptState": state_json,
        "XmlUI": "",
    }


def make_saved_object_file(obj: dict, save_name: str) -> dict:
    return {
        "SaveName": save_name,
        "Date": datetime.now().strftime("%m/%d/%Y %I:%M:%S %p"),
        "VersionNumber": "",
        "GameMode": "",
        "GameType": "",
        "GameComplexity": "",
        "Tags": [],
        "Gravity": 0.5,
        "PlayArea": 0.5,
        "Table": "",
        "Sky": "",
        "Note": "",
        "TabStates": {},
        "LuaScript": "",
        "LuaScriptState": "",
        "XmlUI": "",
        "ObjectStates": [obj],
    }


def object_description(n_cards: int, n_sheets: int, built: str, local: bool) -> str:
    lines = [
        "Select (highlight) decks or cards, then click [b]Skin selected[/b]: each card gets a random "
        "WikiGacha card's name, description and face. Gameplay is unchanged (count, order, backs, tags, "
        "scripts stay). The original face is kept as state 2 - flip back with the state keys or the "
        "right-click States menu. [b]Restore selected[/b] puts the originals back.",
        f"{n_cards} cards on {n_sheets} sheet{'s' if n_sheets != 1 else ''}, built {built}.",
        "Card text adapted from Wikipedia (CC BY-SA 4.0); images from Wikipedia/Wikimedia Commons under "
        "their own licences; flavor text from WikiGacha (wikigacha.com).",
    ]
    if local:
        lines.append("[ff8080]LOCAL TEST BUILD: images use file:// URLs that only this computer can see.[-]")
    return "\n\n".join(lines)


# --------------------------------------------------------------------------- main build
def _render_one(render, card: CardView, art_path, res: BuildResult):
    """render_face with a fallback: if the art trips the renderer, render without art."""
    art = load_rgb(art_path)
    try:
        return render.render_face(card, art)
    except (KeyboardInterrupt, MemoryError):
        raise
    except Exception as e:
        if art is None:
            raise BuildError(f"The renderer failed on card {card.id} ({card.title!r}): {e!r}") from e
        res.notes.append(f"card {card.id}: rendering with its art failed ({e.__class__.__name__}); used no art")
        return render.render_face(card, None)


def render_sheet(render, sheet: dict, by_id: dict[int, CardView], art_paths: dict, out: Path,
                 res: BuildResult) -> None:
    """Render the faces of one manifest sheet ({"cards":[ids]}) and save the 10x7 JPEG to `out`."""
    faces = [_render_one(render, by_id[cid], art_paths.get(cid), res) for cid in sheet["cards"]]
    im = render.assemble_sheet(faces)
    del faces
    if im.size != (render.CELL_W * SHEET_COLS, render.CELL_H * SHEET_ROWS):
        res.notes.append(f"sheet size {im.size} differs from the expected 10x7 grid")
    _save_jpeg(im.convert("RGB"), out)
    del im


def load_collection(opts: BuildOptions, log=print) -> tuple[str, list[CardView], dict[int, dict]]:
    data = decode_wgbak(opts.backup, opts.passphrase)
    if not card_records(data):
        raise BuildError(f"{Path(opts.backup).name} contains no cards.")
    return cards_from_data(data, opts.lang, opts.limit, log)


def cards_from_data(data: dict, lang: str | None, limit: int | None = None, log=print
                    ) -> tuple[str, list[CardView], dict[int, dict]]:
    """Decoded backup -> (lang, cards, raw records by id). lang None: the biggest collection."""
    for w in data.get("warnings", []):
        log(f"  warning: {w}")
    by_lang = card_records(data)
    if not by_lang:
        raise BuildError("The backup contains no cards.")
    if lang:
        lang = lang.lower()
        if lang not in by_lang:
            raise BuildError(f"The backup has no '{lang}' cards (it has: {', '.join(sorted(by_lang))}).")
    else:
        lang = max(by_lang, key=lambda k: len(by_lang[k]))
        others = [f"{k} ({len(v)})" for k, v in by_lang.items() if k != lang]
        if others:
            log(f"  note: using the '{lang}' collection; also in the backup: {', '.join(others)} "
                "(use --lang to pick another)")
    cards: dict[int, CardView] = {}
    raw: dict[int, dict] = {}
    bad = 0
    for r in by_lang[lang]:
        try:
            c = normalize(r, lang)
        except ValueError:
            bad += 1
            continue
        if c.id in cards and cards[c.id].count >= c.count:
            continue
        cards[c.id] = c
        raw[c.id] = r
    if bad:
        log(f"  warning: skipped {bad} card record(s) without a valid id")
    order = list(cards.values())
    if limit:
        order = order[:max(1, limit)]
    return lang, order, raw


def build(opts: BuildOptions, tts=None, log=print) -> BuildResult:
    from . import render  # imported late so a broken renderer doesn't break `status`

    res = BuildResult()
    cache = Path(opts.cache_dir)
    cache.mkdir(parents=True, exist_ok=True)
    if not Path(opts.skinner_path).is_file():
        raise BuildError(f"Missing the in-game script {opts.skinner_path}.")
    lua_src = Path(opts.skinner_path).read_text(encoding="utf-8")

    # 1. cards
    log(f"Reading {Path(opts.backup).name} ...")
    lang, cards, raw = load_collection(opts, log)
    res.lang, res.cards = lang, len(cards)
    by_id = {c.id: c for c in cards}
    log(f"  {len(cards)} '{lang}' cards")

    # 2. art
    art_cache = ArtCache(cache / "art", patience=ART_PATIENCE)
    reqs = []
    for c in cards:
        p, u = art_source(raw[c.id])
        reqs.append(ArtRequest(c.id, lang, p, u, c.image_masked))
    res.art_masked = sum(1 for r in reqs if r.masked)
    log("Fetching card art (cached) ...")
    pl, cb = art_progress("  art", len(reqs))
    art_paths = art_cache.prefetch(reqs, cb)
    pl.close()
    res.art_ok = sum(1 for p in art_paths.values() if p)
    res.art_missing = len(cards) - res.art_ok - res.art_masked
    log(f"  art: {res.art_ok} images, {res.art_missing} without an image, {res.art_masked} masked")
    if art_cache.skipped:
        log(f"  {art_cache.skipped} picture(s) skipped for now: the downloads are too slow. The next build tries again.")

    # 2b. collection cache for MTG mode (`skin`/`watch` read it: no passphrase needed at skin time)
    if opts.limit:
        res.notes.append("--limit: the collection cache for Magic decks was not updated")
    else:
        p = write_collection_cache(cache, lang, cards, raw, art_paths)     # every card, art or not
        log(f"  wrote {p.name} (for Magic decks)")

    # 2c. the sheets' cards: art-only unless --include-no-art
    pool, res.left_out = art_pool(cards, art_paths, opts.include_no_art, log)
    res.pool = len(pool)

    # 3. previews
    if opts.preview:
        pdir = cache / "previews"
        for c in pool[:opts.preview]:
            out = pdir / f"{c.id}.png"
            _save_png(_render_one(render, c, art_paths.get(c.id), res), out)
            res.previews.append(out)
        log(f"  wrote {len(res.previews)} preview face(s) to {pdir}")

    # 4. placement
    main_path = cache / f"manifest_{lang}.json"
    legacy = cache / "manifest.json"
    if not main_path.exists() and legacy.exists():
        old = Manifest.load(legacy)
        if old.data.get("lang") == lang:
            old.path = main_path
            old.save()
            legacy.unlink(missing_ok=True)
    manifest = Manifest.load(main_path)
    # --prune-cloud deletes only sheets this cache's earlier builds made (their URLs are in its
    # url_history, so the new Skinner can restore decks skinned with them): no usable record of
    # earlier builds (first build here, or a missing/unreadable manifest) -> no pruning
    had_history = bool(manifest.data)
    if opts.limit:
        # a quick --limit test must not disturb the real placement: plan on a copy
        manifest.path = cache / f"manifest_{lang}_limit.json"
    tokens = {c.id: card_token(c, art_digest(art_paths.get(c.id))) for c in pool}
    rng = random.Random(random.SystemRandom().getrandbits(64)) if opts.rebuild else None
    plan_notes = plan_sheets(manifest, [c.id for c in pool], tokens, render.RENDER_VERSION, lang,
                             opts.rebuild, rng)
    for n in plan_notes:
        if n.startswith("repacked"):
            log(f"  {n}")
    res.notes += plan_notes
    refresh_card_index(manifest, by_id)
    manifest.save()
    sheets = manifest.sheets
    res.sheets = len(sheets)

    # 5. render sheets that need it
    def sheet_path(s):
        return cache / s["file"]

    need_render = [s for s in sheets if not sheet_path(s).is_file() and (not opts.upload or not s["url"])]
    if need_render:
        log(f"Rendering {len(need_render)} sheet(s) ...")
        pl = ProgressLine("  rendering sheets", len(need_render))
        try:
            for n, s in enumerate(need_render, 1):
                render_sheet(render, s, by_id, art_paths, sheet_path(s), res)
                res.rendered += 1
                manifest.save()
                pl.update(n)
        except BaseException:
            pl.close()           # an error message must not be glued onto the status line
            raise
        pl.finish()
    # tidy old sheet files (not on --limit test runs: the real build's files stay)
    if not opts.limit and (cache / "sheets").is_dir():
        keep = {sheet_path(s).name for s in sheets}
        for f in (cache / "sheets").iterdir():
            if (f.suffix == ".jpg" and f.name not in keep) or f.name.endswith(".part"):
                f.unlink(missing_ok=True)
    for f in cache.glob("*.part"):
        f.unlink(missing_ok=True)

    # 6. back + logo
    assets = {}
    for key, im in (("back", render.render_back()), ("logo", render.render_logo(512))):
        h = _image_hash(im)
        path = cache / f"{key}_{h[:16]}.png"
        if not path.is_file():
            _save_png(im, path)
        for old in cache.glob(f"{key}_*.png"):
            if old != path:
                old.unlink(missing_ok=True)
        entry = manifest.data.setdefault(key, {"hash": None, "url": None})
        if entry.get("hash") != h:
            entry["hash"], entry["url"] = h, None
        assets[key] = (path, im)
    manifest.save()

    # 7. uploads
    if opts.upload:
        if tts is None:
            from .ttscli import TTS
            tts = TTS()
        todo = [("sheet", s, sheet_path(s)) for s in sheets if not s["url"]]
        todo += [(k, manifest.data[k], assets[k][0]) for k in ("back", "logo") if not manifest.data[k].get("url")]
        res.reused = sum(1 for s in sheets if s["url"])
        if todo:
            log(f"Uploading {len(todo)} file(s) to the TTS cloud folder '{opts.cloud_folder}' ...")
            tts.ensure_cloud_folder(opts.cloud_folder)
            staging = cache / "upload"
            index = _cloud_index_or_none(tts, opts.cloud_folder, log)
            total_cards = sum(len(e["cards"]) for k, e, _ in todo if k == "sheet")
            pl = ProgressLine(f"  uploading to TTS cloud '{opts.cloud_folder}'", len(todo), "files")
            done_cards = already = 0
            try:
                for n, (kind, entry, path) in enumerate(todo, 1):
                    if kind == "sheet":
                        name = sheet_cloud_name(opts.name_prefix, entry['hash'])
                    else:
                        name = f"{opts.name_prefix}wikigacha_{kind}_{entry['hash'][:16]}.png"
                    # never resubmit: an earlier (interrupted) run may already have uploaded it
                    entry["url"], uploaded = upload_file(tts, path, name, opts.cloud_folder, staging, index)
                    manifest.save()
                    if not uploaded:
                        already += 1
                    elif kind == "sheet":
                        res.uploaded += 1
                    else:
                        res.assets_uploaded += 1
                    if kind == "sheet":
                        done_cards += len(entry["cards"])
                    pl.update(n, f"{done_cards:,}/{total_cards:,} cards" if total_cards else "")
            except BaseException:
                pl.close()       # an error message must not be glued onto the status line
                raise
            pl.finish(pl.text() + (f"; {already} already in the cloud from an earlier run" if already else ""))
        else:
            log("  nothing new to upload")
    else:
        res.reused = 0

    # 8. baked state
    def url_of(entry, path: Path) -> str:
        if opts.upload:
            if not entry.get("url"):
                raise BuildError("internal: missing URL after upload")
            return entry["url"]
        return path.resolve().as_uri()

    built = datetime.now().strftime("%Y-%m-%d %H:%M")
    state = {"v": 1, "built": built, "back": url_of(manifest.data["back"], assets["back"][0]),
             "count": len(pool), "sheets": []}
    for s in sheets:
        state["sheets"].append({
            "url": url_of(s, sheet_path(s)), "w": SHEET_COLS, "h": SHEET_ROWS,
            "cards": [baked_card(by_id[cid]) for cid in s["cards"]],
        })
    # every sheet URL ever baked: the Skinner recognises (and can restore) cards skinned
    # by earlier builds, and only those
    hist = [u for u in manifest.data.get("url_history") or [] if isinstance(u, str)]
    current = [sh["url"] for sh in state["sheets"]]
    hist = [u for u in hist if u not in current] + current
    manifest.data["url_history"] = hist
    manifest.save()
    old_urls = hist[:-len(current)] if current else hist
    # multiplayer: every sheet URL ever uploaded for an imported player (restore keeps working)
    from .players import known_urls
    old_urls = list(dict.fromkeys(old_urls + [u for u in known_urls(cache) if u not in current]))
    if old_urls:
        state["known"] = old_urls
    # every MTG sheet URL ever used by `skin`/`watch`: baked so the Skinner recognises (and can
    # restore) Magic skins even after it was replaced by a new build
    mtg_known = mtg_url_history(cache)
    if mtg_known:
        state["mtg_known"] = mtg_known
    state_json = json.dumps(state, ensure_ascii=False, separators=(",", ":"))
    _atomic_write(cache / "skinner_state.json", state_json)

    # 9. saved object file
    obj = make_object(opts.object_name, url_of(manifest.data["logo"], assets["logo"][0]), lua_src, state_json,
                      object_description(len(pool), len(sheets), built, not opts.upload))
    fname = _safe_filename(opts.object_name)
    out_dir = Path(opts.saved_objects_dir) if opts.saved_objects_dir else default_saved_objects(tts)
    out = out_dir / f"{fname}.json"
    if out.exists():
        try:
            old = json.loads(out.read_text(encoding="utf-8"))
            ours = any(isinstance(o, dict) and o.get("GMNotes") == GMNOTES for o in old.get("ObjectStates", []))
        except (OSError, ValueError, AttributeError):
            ours = False
        if not ours:
            raise BuildError(f"{out} already exists and is not a WikiGacha Skinner; not overwriting it. "
                             "Choose another --object-name.")
    _atomic_write(out, json.dumps(make_saved_object_file(obj, opts.object_name), ensure_ascii=False, indent=2))
    res.object_file = out
    thumb = out_dir / f"{fname}.png"
    _save_png(assets["logo"][1].resize((256, 256)), thumb)
    res.thumb_file = thumb

    # 10. spawn
    if opts.spawn:
        if tts is None:
            from .ttscli import TTS
            tts = TTS()
        res.spawned_guid, res.replaced = spawn_object(tts, obj, log)

    # 11. --prune-cloud: only after everything above worked (an exception skips this)
    if opts.prune_cloud:
        if not opts.upload:
            res.notes.append("--prune-cloud: skipped (nothing was uploaded: --no-upload)")
        elif opts.limit:
            res.notes.append("--prune-cloud: skipped on a --limit test build")
        elif not had_history:
            msg = ("--prune-cloud: skipped: this cache had no readable record of earlier builds "
                   f"({main_path.name} was missing or unreadable), so it can't tell which cloud sheets "
                   "were its own; nothing was removed")
            log(f"  warning: {msg[len('--prune-cloud: '):]}")
            res.notes.append(msg)
        else:
            res.pruned, res.pruned_bytes = prune_cloud(tts, opts.cloud_folder, opts.name_prefix, manifest,
                                                       cache, log)
            if res.pruned and not opts.spawn:
                log("  note: a Skinner from an earlier build (on the table or in a saved game) still uses the "
                    "removed sheets. Replace it with the new one (build --spawn, or load the saved object), "
                    "or decks you skin with it will show missing pictures.")
    return res


# --------------------------------------------------------------------------- --prune-cloud
def sheet_cloud_name(prefix: str, sheet_hash_: str) -> str:
    """The cloud file name build() uploads a sheet as."""
    return f"{prefix}wikigacha_sheet_{sheet_hash_[:16]}.jpg"


def _sheet_name_re(prefix: str) -> re.Pattern:
    return re.compile(re.escape(prefix) + r"wikigacha_sheet_[0-9a-f]{16}\.jpg")


def referenced_files(manifests: list[dict], prefix: str) -> tuple[set[str], set[str]]:
    """(cloud file names, URLs) that these manifests use: sheets, back and logo."""
    names, urls = set(), set()
    for d in manifests:
        if not isinstance(d, dict):
            continue
        for s in d.get("sheets") or []:
            if not isinstance(s, dict):
                continue
            if isinstance(s.get("hash"), str) and s["hash"]:
                names.add(sheet_cloud_name(prefix, s["hash"]))
            if isinstance(s.get("url"), str) and s["url"]:
                urls.add(s["url"])
        for k in ("back", "logo"):
            e = d.get(k)
            if isinstance(e, dict):
                if isinstance(e.get("hash"), str) and e["hash"]:
                    names.add(f"{prefix}wikigacha_{k}_{e['hash'][:16]}.png")
                if isinstance(e.get("url"), str) and e["url"]:
                    urls.add(e["url"])
    return names, urls


def select_prune(files, prefix: str, names: set[str], urls: set[str], history: set[str],
                 folder: str | None = None) -> list[dict]:
    """The cloud files --prune-cloud deletes: sheet files this tool made (exact name pattern,
    with this build's --name-prefix), whose URL is in this cache's url_history (a sheet an
    earlier build here baked, so the new Skinner's "known" list still restores decks skinned
    with it), that no manifest uses, in `folder` (when the entry says), with an id and a
    revision, and not still uploading. Everything else (wgmtg_*, wgp_*, back/logo, sheets of
    another cache or computer, other files) is kept."""
    pat = _sheet_name_re(prefix)
    out = []
    for f in files or []:
        if not isinstance(f, dict):
            continue
        name = f.get("name")
        if not isinstance(name, str) or not pat.fullmatch(name):
            continue
        url = f.get("url")
        if not isinstance(url, str) or url not in history:
            continue
        if name in names or url in urls:
            continue
        if folder is not None and isinstance(f.get("folder"), str) \
                and f["folder"].strip("/").lower() != folder.strip("/").lower():
            continue
        if not (isinstance(f.get("id"), str) and f["id"] and isinstance(f.get("revision"), str) and f["revision"]):
            continue
        if f.get("uploading"):
            continue
        out.append(f)
    return out


def _cache_manifests(cache: Path, current: Manifest) -> list[dict]:
    """The current manifest plus every manifest file in the cache (other languages, --limit
    copies, and the current one as saved on disk, in case another build saved it meanwhile):
    a sheet any of them uses is never deleted. Raises BuildError if one can't be read (prune
    is then skipped: never guess)."""
    out = [current.data]
    for p in sorted(Path(cache).glob("manifest*.json")):
        try:
            d = json.loads(p.read_text(encoding="utf-8"))
        except (OSError, ValueError) as e:
            raise BuildError(f"could not read {p.name} ({e.__class__.__name__})") from None
        if not isinstance(d, dict):
            raise BuildError(f"{p.name} is not a WikiGacha manifest")
        out.append(d)
    return out


def cloud_files(tts, folder: str) -> tuple[list[dict], bool]:
    """Every file entry in `folder` (duplicate names included), and whether TTS says an upload
    is in progress."""
    files: list[dict] = []
    uploading = False
    offset = 0
    while offset is not None:
        res = tts.call("cloud.list", {"folder": folder, "offset": offset, "limit": 200}, 30) or {}
        if not isinstance(res, dict):
            raise ValueError("unexpected cloud.list answer")
        uploading = uploading or bool(res.get("uploading"))
        files += [f for f in res.get("files") or [] if isinstance(f, dict) and isinstance(f.get("name"), str)]
        nxt = res.get("nextOffset")
        offset = nxt if isinstance(nxt, int) and nxt > offset else None
    return files, uploading


def prune_cloud(tts, folder: str, prefix: str, manifest: Manifest, cache: Path, log=print) -> tuple[int, int]:
    """Delete this collection's old sheet files from the cloud folder (see select_prune).
    Returns (files deleted, bytes). A listing error skips pruning (never guesses)."""
    try:
        manifests = _cache_manifests(cache, manifest)
    except BuildError as e:
        log(f"  warning: {e}; old sheets were not removed")
        return 0, 0
    try:
        files, uploading = cloud_files(tts, folder)
    except (WGTTSError, AttributeError, TypeError, ValueError) as e:
        log(f"  warning: could not list the cloud folder '{folder}' ({e}); old sheets were not removed")
        return 0, 0
    if uploading:
        log(f"  warning: TTS is still uploading to the cloud; old sheets were not removed (run the build "
            "with --prune-cloud again in a minute)")
        return 0, 0
    names, urls = referenced_files(manifests, prefix)
    history = {u for u in manifest.data.get("url_history") or [] if isinstance(u, str)}
    doomed = select_prune(files, prefix, names, urls, history, folder)
    if not doomed:
        log(f"No old sheets to remove from cloud folder '{folder}'.")
        return 0, 0
    deleted = size = 0
    errors: list[str] = []
    pl = ProgressLine(f"  removing old sheets from '{folder}'", len(doomed), "files")
    try:
        for n, f in enumerate(doomed, 1):
            try:
                tts.call("cloud.delete", {"id": f["id"], "revision": f["revision"], "confirm": True}, 60)
                deleted += 1
                try:
                    size += int(f.get("size") or 0)
                except (TypeError, ValueError):
                    pass
            except WGTTSError as e:
                errors.append(f"  could not delete {f['name']}: {e}")
            pl.update(n)
    finally:
        pl.close()
    for e in errors[:3]:
        log(e)
    failed = len(errors)
    log(f"Removed {deleted:,} old sheet{'s' if deleted != 1 else ''} ({size / 1e6:,.0f} MB) from cloud folder "
        f"'{folder}'. Their links may keep working for a while."
        + (f" {failed:,} could not be deleted; run the build with --prune-cloud again to retry." if failed else ""))
    return deleted, size


# --------------------------------------------------------------------------- MTG mode support
def write_collection_cache(cache: Path, lang: str, cards: list[CardView], raw: dict[int, dict],
                           art_paths: dict, path: Path | None = None) -> Path:
    """CACHE_DIR/collection_<lang>.json (or `path`): {"lang","built","cards":[{id,title,flavor,abstract,
    rarity,art (path relative to the file's folder, POSIX form, or null),masked}]}. Read by
    wgtts.mtg.pipeline."""
    from . import platform_paths
    path = Path(path) if path is not None else Path(cache) / f"collection_{lang}.json"
    base = path.parent.resolve()
    out = []
    for c in cards:
        ap = art_paths.get(c.id)
        rel = None
        if ap and not c.image_masked:
            try:
                rel = os.path.relpath(Path(ap).resolve(), base).replace(os.sep, "/")
            except ValueError:          # Windows: art on another drive
                rel = str(Path(ap).resolve())
        abstract = clean_abstract(raw.get(c.id, {}).get("abstract"), 600, lang) or c.abstract
        out.append({"id": c.id, "title": c.title, "flavor": c.flavor, "abstract": abstract, "rarity": c.rarity,
                    "art": rel, "masked": c.image_masked})
    _atomic_write(path, json.dumps({"lang": lang, "built": datetime.now().isoformat(timespec="seconds"),
                                    "cards": out}, ensure_ascii=False, indent=0))
    platform_paths.chmod_private(path)   # a plaintext copy of the (encrypted) collection: owner only
    return path


def tag_step(cache: Path, lang: str, log=None) -> None:
    """`build`'s last step, when the Skinner is already saved and spawned: look up the Wikipedia
    tags of the collection's new articles (color matching for Magic decks). Never fails the build:
    offline, errors and Ctrl+C only leave articles for later. No request when nothing is new."""
    from . import progress, wikitags
    from .mtg.pipeline import lookup_tags_now, tag_targets
    log = log or progress.log
    if lang not in wikitags.LANGS:
        log(f"Wikipedia tags: only available for English cards, so '{lang}' cards get no color matching.")
        return
    try:
        lookup_tags_now(cache, *tag_targets([Path(cache) / f"collection_{lang}.json"]), log=log)
    except KeyboardInterrupt:
        log("Wikipedia tags: stopped; `wikigacha_tts.py tags update` looks up the rest.")
    except Exception as e:  # noqa: BLE001 - the build itself is complete
        log(f"Wikipedia tags: lookup failed ({e.__class__.__name__}: {e}). The build itself is fine.")


def _lua_long(s: str) -> str:
    from .ttscli import lua_long_string
    return lua_long_string(s)


def mtg_url_history(cache: Path) -> list[str]:
    try:
        d = json.loads((Path(cache) / "mtg" / "url_history.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    return [u for u in d if isinstance(u, str) and u] if isinstance(d, list) else []


# --------------------------------------------------------------------------- spawning
_FIND_SKINNERS = """
local found = {}
for _, o in ipairs(getAllObjects()) do
  local ok, notes = pcall(function() return o.getGMNotes() end)
  if ok and notes == "%s" then found[#found + 1] = o end
end
""" % GMNOTES


def spawn_object(tts, obj: dict, log=print) -> tuple[str, int]:
    """Send the object JSON to the game in <=200 KiB chunks (Global buffer), then spawn it,
    replacing any WikiGacha Skinner already on the table (same position)."""
    tts.require_ready(host=True)
    text = json.dumps(obj, ensure_ascii=True, separators=(",", ":"))
    token = uuid.uuid4().hex[:8]
    buf = f"WGTTS_XFER_{token}"
    chunks = [text[i:i + SPAWN_CHUNK] for i in range(0, len(text), SPAWN_CHUNK)]
    log(f"Spawning on the table ({len(text) // 1024} KiB in {len(chunks)} chunk(s)) ...")
    try:
        tts.lua_run(f"{buf} = {{}}\nreturn true", 30)
        for n, ch in enumerate(chunks, 1):
            got = tts.lua_run(f"{buf}[#{buf} + 1] = {_lua_quote(ch)}\nreturn #{buf}", 60)
            if got != n:
                raise BuildError(f"spawn transfer out of sync (chunk {n}, game has {got})")
        script = _FIND_SKINNERS + f"""
local json = table.concat({buf})
{buf} = nil
local pos, rot = {{0, 2, 0}}, {{0, 180, 0}}
if found[1] then
  local p = found[1].getPosition(); pos = {{p.x, p.y + 0.5, p.z}}
  local r = found[1].getRotation(); rot = {{r.x, r.y, r.z}}
end
-- spawn the new Skinner first; remove the old ones only if that worked
local ok, o = pcall(spawnObjectJSON, {{json = json, position = pos, rotation = rot}})
if not ok or not o then return {{ok = false, error = tostring(o)}} end
local replaced = 0
for _, old in ipairs(found) do
  old.destruct()
  replaced = replaced + 1
end
return {{ok = true, guid = o.getGUID(), replaced = replaced}}
"""
        r = tts.lua_run(script, 60)
    except BaseException:
        try:
            tts.lua_run(f"{buf} = nil\nreturn true", 15)
        except Exception:
            pass
        raise
    if not isinstance(r, dict) or not r.get("ok"):
        raise BuildError(f"spawnObjectJSON failed: {r!r}")
    return str(r.get("guid")), int(r.get("replaced") or 0)


# --------------------------------------------------------------------------- skin / restore
def call_skinner(tts, action: str, cache: Path = CACHE_DIR) -> dict:
    """Run the Skinner's wgApiSkinSelected / wgApiRestoreSelected for the host's selection.
    First hands it this PC's MTG sheet URL history, so it recognises (restores, never nests
    over) Magic skins it did not apply itself (e.g. loaded from Saved Objects)."""
    tts.require_ready(host=True)
    known = mtg_url_history(cache)[-3000:]
    ps = tts.player_state()
    color = ps.get("color") or ""
    fn = {"skin": "wgApiSkinSelected", "restore": "wgApiRestoreSelected"}[action]
    script = _FIND_SKINNERS + f"""
if #found == 0 then return JSON.encode({{ok = false, error = "no_skinner"}}) end
-- prefer a Skinner with Magic support (it restores Magic skins too); older ones only know generic skins
table.sort(found, function(a, b)
  local function mtg(o)
    local ok, info = pcall(function() return o.call("wgApiInfo", {{}}) end)
    return ok and type(info) == "table" and info.mtg_known ~= nil
  end
  local ma, mb = mtg(a), mtg(b)
  if ma ~= mb then return ma end
  return a.getGUID() < b.getGUID()
end)
local color = {json.dumps(color)}
if color == "" then
  for _, p in ipairs(Player.getPlayers()) do if p.host then color = p.color end end
end
local sel = 0
if color ~= "" and Player[color] then sel = #Player[color].getSelectedObjects() end
if sel == 0 then return JSON.encode({{ok = false, error = "nothing_selected", color = color}}) end
local known = JSON.decode({_lua_long(json.dumps(known, ensure_ascii=True))})
if type(known) == "table" and #known > 0 then
  pcall(function() found[1].call("wgApiAddKnown", {{urls = known}}) end)
end
local rep = found[1].call("{fn}", {{color = color, quiet = false}})
return JSON.encode({{ok = true, color = color, skinners = #found, report = rep}})
"""
    raw = tts.lua_run(script, 120)
    try:
        r = json.loads(raw) if isinstance(raw, str) else {}
    except ValueError:
        r = {}
    if not r.get("ok"):
        err = r.get("error")
        if err == "no_skinner":
            raise BuildError("No WikiGacha Skinner on the table. Run `wikigacha_tts.py build --spawn` or load it "
                             "from Objects > Saved Objects.")
        if err == "nothing_selected":
            raise BuildError(f"Nothing is selected for {r.get('color') or 'the host'}. Select (highlight) decks or "
                             "cards in the game first.")
        raise BuildError(f"Unexpected answer from the game: {raw!r}")
    return r
