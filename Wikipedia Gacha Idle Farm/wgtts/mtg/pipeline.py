"""MTG-mode pipeline: TTS deck -> playable Magic cards with WikiGacha names, art and flavor.

    describe (chunked, via the Skinner)  ->  plan (wgtts.mtg.plan)
    -> render faces (wgtts.mtg.render, cached by FacePlan.key + art digest)
    -> 10x7 sheets (<=70 faces, JPEG q88, content-hash dedupe, faces already on an
       earlier sheet are reused)  ->  upload new sheets to the TTS cloud (or file://)
    -> push the apply plan (chunked)  ->  the Skinner applies it in Lua.

Objects with no identified Magic card are handed to the Skinner's generic skin.

Entry points:
    run_skin(tts, guids=None, color=None, opts=PipelineOptions(), log=print) -> SkinResult
    watch(tts, opts, log=print)        # helper loop for the in-game "Skin selected" button
    load_collection(opts, log) -> (lang, list[WGCard])

Cache layout (CACHE_DIR/mtg/):
    faces/<face id>.png       rendered faces (face id = sha1(FacePlan.key, art digest, RENDER_VERSION))
    sheets/<hash>.jpg         assembled sheets (hash = sha256 of the face ids in slot order)
    index.json                {"version":1,"sheets":{hash:{"faces":[face id…],"file":…,"urls":{folder:url}}}}
    url_history.json          every MTG sheet URL ever used (baked into the Skinner by `build`)
    upload/                   staging for uploads in progress
"""

from __future__ import annotations

import dataclasses
import hashlib
import json
import os
import random
import re
import shutil
import sys
import tempfile
import threading
import time
import traceback
import uuid
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from .. import CACHE_DIR, WGTTSError, platform_paths
from ..progress import ProgressLine
from .model import NAME_CLOSE, NAME_OPEN, CardDesc, FacePlan, ObjectApply, ObjectDesc, StateDesc, WGCard

CHUNK = 150_000                  # max chars (and UTF-8 bytes) per describe/apply transfer chunk
SHEET_COLS, SHEET_ROWS = 10, 7
SHEET_CAP = SHEET_COLS * SHEET_ROWS
CELL_W, CELL_H = 409, 585
JPEG_QUALITY = 88
DEFAULT_FOLDER = "WikiGachaMTG"
GMNOTES = "wikigacha-skinner"
INDEX_VERSION = 1
POLL_INTERVAL = 1.0
MAX_BACKOFF = 15.0


class PipelineError(WGTTSError):
    pass


@dataclass
class PipelineOptions:
    upload: bool = True
    cloud_folder: str = DEFAULT_FOLDER
    seed: int | None = None
    collection: Path | None = None     # a collection JSON (tests); default: CACHE_DIR/collection_<lang>.json
    lang: str | None = None
    backup: Path | None = None         # backup for the no-cache fallback (default: newest in Exports/)
    name_prefix: str = ""              # cloud file name prefix (tests: "zz_wgtest_")
    cache_dir: Path = CACHE_DIR
    workers: int = 0                   # render processes (0 = auto)


@dataclass
class SkinResult:
    objects: int = 0
    mtg_objects: int = 0
    cards_skinned: int = 0
    states_skinned: int = 0
    faces: int = 0
    rendered: int = 0
    render_cached: int = 0
    sheets_used: int = 0
    sheets_new: int = 0
    uploaded: int = 0
    generic_guids: list[str] = field(default_factory=list)
    plan_lines: list[str] = field(default_factory=list)
    lua_messages: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    timings: dict[str, float] = field(default_factory=dict)
    ok: bool = True

    def messages(self) -> list[str]:
        """Short lines for the in-game broadcast (watch mode)."""
        out = list(self.lua_messages)
        # Counts only: the per-card lines ("card 37 state 1: <name>") and the name-quoting
        # warnings would tell any player where unidentified cards sit in a hidden library.
        # The full details are printed in the helper's terminal.
        keep = ("left untouched", "warning")
        secret = ("warning: name '", "warning: '", "warning: real name kept")
        out += [ln.strip() for ln in self.plan_lines
                if ln.strip().startswith(keep) and not ln.strip().startswith(secret)][:8]
        out += self.notes
        # TTS reads "[2cf73e]" (a GUID in brackets) as a BBCode colour tag; show it as "(2cf73e)"
        out = [re.sub(r"\[([0-9a-fA-F]{6})\]", r"(\1)", m) for m in out]
        return out[:16]


# --------------------------------------------------------------------------- small helpers
def _atomic_write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=path.name + ".", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
        platform_paths.replace_with_retry(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


@contextmanager
def _file_lock(path: Path):
    """Exclusive inter-process lock next to `path` (a concurrent `skin` and `watch` must not lose
    each other's index / URL-history entries). fcntl on POSIX, msvcrt on Windows."""
    from .. import platform_paths
    with platform_paths.file_lock(path):
        yield


def _cleanup_parts(d: Path, max_age: float = 3600.0) -> None:
    """Remove leftovers of interrupted renders / sheet saves."""
    try:
        now = time.time()
        for f in d.glob("*.part"):
            try:
                if now - f.stat().st_mtime > max_age:
                    f.unlink()
            except OSError:
                pass
    except OSError:
        pass


def _read_json(path: Path, default):
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default


def _strip_sentinels(s) -> str:
    return str(s or "").replace(NAME_OPEN, "").replace(NAME_CLOSE, "")


def chunk_text(text: str, limit: int = CHUNK) -> list[str]:
    """Split text into pieces of <= limit chars AND <= limit UTF-8 bytes (never inside a char)."""
    out, cur, size = [], [], 0
    for ch in text:
        b = len(ch.encode("utf-8"))
        if cur and (size + b > limit or len(cur) >= limit):
            out.append("".join(cur))
            cur, size = [], 0
        cur.append(ch)
        size += b
    if cur or not out:
        out.append("".join(cur))
    return out


def _lua_str(s: str) -> str:
    from ..ttscli import lua_long_string
    return lua_long_string(s)


# --------------------------------------------------------------------------- collection
def _wg_from_entry(c: dict, base: Path, lang: str) -> WGCard | None:
    from ..cards import wiki_url
    try:
        cid = int(c.get("id"))
    except (TypeError, ValueError):
        return None
    art = c.get("art")
    art_path = None
    if isinstance(art, str) and art and not c.get("masked"):
        p = Path(art)
        p = p if p.is_absolute() else base / p
        art_path = str(p) if p.is_file() else None
    title = str(c.get("title") or "").strip() or f"Article {cid}"
    flavor = c.get("flavor") if isinstance(c.get("flavor"), str) and c.get("flavor").strip() else None
    return WGCard(id=cid, title=title, flavor=flavor, abstract=str(c.get("abstract") or ""),
                  rarity=str(c.get("rarity") or "C"), art_path=art_path, url=wiki_url(cid, lang))


def read_collection_file(path: Path) -> tuple[str, list[WGCard]]:
    d = _read_json(path, None)
    if not isinstance(d, dict) or not isinstance(d.get("cards"), list):
        raise PipelineError(f"{path} is not a WikiGacha collection file (expected {{lang, built, cards:[…]}}).")
    lang = str(d.get("lang") or "en")
    base = Path(path).resolve().parent
    cards = [w for w in (_wg_from_entry(c, base, lang) for c in d["cards"] if isinstance(c, dict)) if w]
    seen, uniq = set(), []
    for w in cards:
        if w.id not in seen:
            seen.add(w.id)
            uniq.append(w)
    if not uniq:
        raise PipelineError(f"{path} contains no cards.")
    return lang, uniq


PENDING_SUFFIX = ".wgpending"   # art_path placeholder: art not downloaded yet (backup fallback)


def collection_from_backup(cache: Path, lang: str | None, log=print,
                           backup: Path | None = None) -> tuple[str, list[WGCard]]:
    """No collection cache: decode the newest backup (passphrase from $WIKIGACHA_PASSPHRASE or
    gacha_farm). Art that isn't cached yet gets a PENDING placeholder; fetch_pending_art()
    downloads it later for the WG cards the planner actually picked."""
    from ..art import ArtCache
    from ..backup import card_records, decode_wgbak
    from ..cards import art_source, normalize, wiki_url
    import gacha_farm  # noqa: PLC0415 (heavy; only here)

    backup = Path(backup) if backup else gacha_farm.newest_backup(gacha_farm.EXPORT_DIR)
    if not backup or not backup.is_file():
        raise PipelineError("No collection cache and no .wgbak backup in Exports/. Run "
                            "`gacha_farm.py export`, then `wikigacha_tts.py build`.")
    log(f"No collection cache yet; reading {backup.name} (run `wikigacha_tts.py build` to make this faster) ...")
    pw = os.environ.get("WIKIGACHA_PASSPHRASE") or gacha_farm.get_passphrase()
    data = decode_wgbak(backup, pw)
    del pw
    by_lang = card_records(data)
    if not by_lang:
        raise PipelineError(f"{backup.name} contains no cards.")
    if lang:
        if lang not in by_lang:
            raise PipelineError(f"The backup has no '{lang}' cards (it has: {', '.join(sorted(by_lang))}).")
    else:
        lang = max(by_lang, key=lambda k: len(by_lang[k]))
    art = ArtCache(Path(cache) / "art")
    out, seen = [], set()
    for r in by_lang[lang]:
        try:
            c = normalize(r, lang)
        except ValueError:
            continue
        if c.id in seen:
            continue
        seen.add(c.id)
        p, u = art_source(r)
        art_path = None
        if not c.image_masked and (p or u):
            cached = art.cached_path(lang, c.id, [p, u])
            art_path = str(cached) if cached else json.dumps([p, u]) + PENDING_SUFFIX
        out.append(WGCard(id=c.id, title=c.title, flavor=c.flavor, abstract=c.abstract, rarity=c.rarity,
                          art_path=art_path, url=wiki_url(c.id, lang)))
    return lang, out


def fetch_pending_art(faces: list[FacePlan], cache: Path, lang: str, log=print) -> None:
    from ..art import ArtCache, ArtRequest
    pend = {}
    for fp in faces:
        a = fp.art_path
        if isinstance(a, str) and a.endswith(PENDING_SUFFIX):
            pend.setdefault(fp.wg_id, a)
    if not pend:
        return
    reqs = []
    for wid, a in pend.items():
        try:
            p, u = json.loads(a[:-len(PENDING_SUFFIX)])
        except (ValueError, TypeError):
            p, u = "", ""
        reqs.append(ArtRequest(wid, lang, p, u, False))
    log(f"  fetching art for {len(reqs)} WikiGacha card(s) ...")
    got = ArtCache(Path(cache) / "art").prefetch(reqs)
    for fp in faces:
        a = fp.art_path
        if isinstance(a, str) and a.endswith(PENDING_SUFFIX):
            p = got.get(fp.wg_id)
            fp.art_path = str(p) if p else None


def load_collection(opts: PipelineOptions, log=print) -> tuple[str, list[WGCard]]:
    if opts.collection:
        p = Path(opts.collection).expanduser()
        if not p.is_file():
            raise PipelineError(f"Collection file not found: {p}")
        return read_collection_file(p)
    cache = Path(opts.cache_dir)
    if opts.lang:
        p = cache / f"collection_{opts.lang}.json"
        if p.is_file():
            return read_collection_file(p)
    else:
        cands = sorted(cache.glob("collection_*.json"), key=lambda f: f.stat().st_mtime, reverse=True)
        if cands:
            return read_collection_file(cands[0])
    return collection_from_backup(cache, opts.lang, log, opts.backup)


# --------------------------------------------------------------------------- describe parsing
def _as_list(v) -> list:
    if isinstance(v, list):
        return v
    if isinstance(v, dict):   # a Lua array that came back keyed "1","2",…
        try:
            return [v[k] for k in sorted(v, key=lambda k: int(k))]
        except (TypeError, ValueError):
            return list(v.values())
    return []


def _int(v, d=0) -> int:
    try:
        return int(v)
    except (TypeError, ValueError):
        return d


def parse_describe(data) -> list[ObjectDesc]:
    objs = []
    for o in _as_list(data):
        if not isinstance(o, dict):
            continue
        cards = []
        for c in _as_list(o.get("cards")):
            if not isinstance(c, dict):
                continue
            states = []
            for s in _as_list(c.get("states")):
                if not isinstance(s, dict):
                    continue
                extra = s.get("extra")
                states.append(StateDesc(
                    nickname=str(s.get("nickname") or ""), description=str(s.get("description") or ""),
                    memo=str(s.get("memo") or ""), gm_notes=str(s.get("gm_notes") or ""),
                    face_url=str(s.get("face_url") or ""), back_url=str(s.get("back_url") or ""),
                    sheet_w=_int(s.get("sheet_w"), 1) or 1, sheet_h=_int(s.get("sheet_h"), 1) or 1,
                    slot=_int(s.get("slot")), unique_back=bool(s.get("unique_back")),
                    card_type=_int(s.get("card_type")), extra=extra if isinstance(extra, dict) else {}))
            if states:
                cards.append(CardDesc(index=_int(c.get("index"), 1), states=states,
                                      active=max(1, min(len(states), _int(c.get("active"), 1))),
                                      skinned=str(c.get("skinned") or "none")))
        objs.append(ObjectDesc(guid=str(o.get("guid") or ""), kind=str(o.get("kind") or ""),
                               name=str(o.get("name") or ""), cards=cards))
    return objs


# --------------------------------------------------------------------------- talking to the Skinner
_FIND = """--WG:find
local found = {}
for _, o in ipairs(getAllObjects()) do
  local ok, notes = pcall(function() return o.getGMNotes() end)
  if ok and notes == "%s" then
    local ok2, info = pcall(function() return o.call("wgApiInfo", {}) end)
    found[#found + 1] = {guid = o.getGUID(), mtg = ok2 and type(info) == "table" and info.mtg_known ~= nil,
                         mp = ok2 and type(info) == "table" and info.mp == 1}
  end
end
return JSON.encode({found = found, n = #found})
""" % GMNOTES

_POLL = """--WG:poll
local only = __ONLY__
local active = __ACTIVE__
local reqs, n, skinners = {}, 0, {}
for _, o in ipairs(getAllObjects()) do
  local ok, notes = pcall(function() return o.getGMNotes() end)
  if ok and notes == "%s" and (only == nil or o.getGUID() == only) then
    local ok2, r = pcall(function() return o.call("wgApiPoll", {active = active}) end)
    if ok2 and type(r) == "table" then
      n = n + 1
      for _, q in ipairs(r) do q.skinner = o.getGUID(); reqs[#reqs + 1] = q end
      local ok3, info = pcall(function() return o.call("wgApiInfo", {}) end)
      skinners[#skinners + 1] = {guid = o.getGUID(), mp = ok3 and type(info) == "table" and info.mp == 1}
    end
  end
end
return JSON.encode({n = n, reqs = reqs, skinners = skinners})
""" % GMNOTES

_SELECTION = """--WG:selection
local color = %s
if color == "" then
  for _, p in ipairs(Player.getPlayers()) do if p.host then color = p.color end end
end
if color == "" or not Player[color] then return JSON.encode({color = color, guids = {}, other = 0}) end
local guids, other = {}, 0
for _, o in ipairs(Player[color].getSelectedObjects()) do
  local t = o.type or o.tag
  local ok, notes = pcall(function() return o.getGMNotes() end)
  if t == "Deck" or t == "Card" then guids[#guids + 1] = o.getGUID()
  elseif not (ok and notes == "%s") then other = other + 1 end
end
return JSON.encode({color = color, guids = guids, other = other})
"""


PASS_PAD_BYTES = 1024     # >= the UTF-8 bytes of the Skinner's PASS_MAX (256 characters, up to 4 bytes each)


def steam_name_of(d: dict) -> str:
    """The Steam name from a Skinner answer: `steam_name_hex` (ASCII hex of the UTF-8 bytes,
    safe through any console code page) when present, else `steam_name`."""
    h = d.pop("steam_name_hex", None)
    if isinstance(h, str):
        try:
            return bytes.fromhex(h).decode("utf-8", errors="replace")
        except ValueError:
            pass
    return str(d.get("steam_name") or "")


class NoSkinner(PipelineError):
    def __init__(self, message: str, old: bool = False):
        super().__init__(message)
        self.old = old          # a Skinner is there, but it predates MTG mode


class SkinnerLink:
    """Calls the WikiGacha Skinner's wgApi* functions on the table through `tts lua run`."""

    def __init__(self, tts, guid: str | None = None):
        self.tts = tts
        self.guid = guid

    def find(self, require_mtg: bool = True) -> str:
        raw = self.tts.lua_run(_FIND, 30)
        d = json.loads(raw) if isinstance(raw, str) else {}
        found = [f for f in _as_list(d.get("found")) if isinstance(f, dict)]
        if not found:
            raise NoSkinner("No WikiGacha Skinner on the table. Run `wikigacha_tts.py build --spawn` or load it "
                            "from Objects > Saved Objects.")
        mtg = [f for f in found if f.get("mtg")]
        if not require_mtg:
            self.guid = str((mtg or found)[0]["guid"])
            return self.guid
        if not mtg:
            raise NoSkinner("The WikiGacha Skinner on the table is too old for Magic decks. Rebuild it with "
                            "`wikigacha_tts.py build --spawn`.", old=True)
        self.guid = str(mtg[0]["guid"])
        return self.guid

    def find_all(self) -> list[dict]:
        """Every Skinner on the table: [{guid, mtg: bool, mp: bool}] (mp = multiplayer imports)."""
        raw = self.tts.lua_run(_FIND, 30)
        d = json.loads(raw) if isinstance(raw, str) else {}
        return [{"guid": str(f.get("guid")), "mtg": bool(f.get("mtg")), "mp": bool(f.get("mp"))}
                for f in _as_list(d.get("found")) if isinstance(f, dict) and f.get("guid")]

    def call(self, fn: str, args: dict, timeout: int = 60, data: str | None = None, required: bool = True,
             secret: bool = False):
        """o.call(fn, args) on the Skinner; args travel as JSON, `data` as a Lua long string.
        secret=True: the answer holds a secret (a passphrase): never quoted in an error."""
        if not self.guid:
            self.find()
        extra = f"a.data = {_lua_str(data)}\n" if data is not None else ""
        src = (f"--WG:call {fn}\n"
               f"local o = getObjectFromGUID({json.dumps(self.guid)})\n"
               f"if o == nil then return \"__WG_NO_SKINNER__\" end\n"
               f"local a = JSON.decode({_lua_str(json.dumps(args, ensure_ascii=True))})\n"
               f"{extra}"
               f"local r = o.call({json.dumps(fn)}, a)\n"
               f"if r == nil then return \"__WG_NIL__\" end\n"
               f"return JSON.encode({{r = r}})\n")
        raw = self.tts.lua_run(src, timeout)
        if raw == "__WG_NO_SKINNER__":
            self.guid = None
            raise NoSkinner("The WikiGacha Skinner left the table.")
        if raw == "__WG_NIL__":
            if required:
                raise PipelineError(f"The Skinner returned nothing for {fn} (is it an old version? Rebuild it with "
                                    "`wikigacha_tts.py build --spawn`).")
            return None
        try:
            return json.loads(raw)["r"]
        except (TypeError, ValueError, KeyError):
            if secret:
                raise PipelineError(f"Unexpected answer from the Skinner for {fn}.") from None
            raise PipelineError(f"Unexpected answer from the Skinner for {fn}: {str(raw)[:200]!r}") from None

    # -- API
    def selection(self, color: str = "") -> tuple[str, list[str], int]:
        raw = self.tts.lua_run(_SELECTION % (json.dumps(color or ""), GMNOTES), 30)
        d = json.loads(raw) if isinstance(raw, str) else {}
        return str(d.get("color") or ""), [str(g) for g in _as_list(d.get("guids"))], _int(d.get("other"))

    def describe(self, guids: list[str]) -> list[ObjectDesc]:
        r = self.call("wgApiDescribe", {"guids": guids}, 120)
        if not isinstance(r, dict) or not r.get("token"):
            raise PipelineError(f"wgApiDescribe gave no token: {str(r)[:200]}")
        token, total = str(r["token"]), _int(r.get("len"))
        parts, off = [], 1
        while off <= total:
            s = self.call("wgApiReadChunk", {"token": token, "offset": off, "size": CHUNK}, 60)
            if not isinstance(s, str) or not s:
                raise PipelineError(f"describe transfer broke at offset {off} of {total}")
            parts.append(s)
            off += CHUNK
        text = "".join(parts)
        try:
            data = json.loads(text) if text else []
        except ValueError as e:
            raise PipelineError(f"The Skinner's describe data is not valid JSON ({e}).") from None
        return parse_describe(data)

    def put_text(self, token: str, text: str, progress=None) -> int:
        """Send ASCII `text` to the Skinner's buffer `token` in CHUNK-sized wgApiPutChunk calls.
        progress(done_chunks, total_chunks) after each. Returns the number of chunks."""
        chunks = chunk_text(text)
        sent = 0
        for n, ch in enumerate(chunks, 1):
            got = self.call("wgApiPutChunk", {"token": token}, 60, data=ch, required=False)
            sent += len(ch)            # ASCII text: Lua's byte count == Python's char count
            have = got.get("len") if isinstance(got, dict) else None
            if isinstance(have, (int, float)) and not isinstance(have, bool) and int(have) != sent:
                raise PipelineError(f"transfer out of sync (chunk {n}: sent {sent} chars, "
                                    f"the Skinner has {int(have)})")
            if progress:
                progress(n, len(chunks))
        return len(chunks)

    def apply(self, payload: dict, color: str, quiet: bool):
        text = json.dumps(payload, ensure_ascii=True, separators=(",", ":"))
        token = "mtg" + uuid.uuid4().hex[:12]
        applied = False
        try:
            try:
                self.put_text(token, text)
            except PipelineError as e:
                raise PipelineError(f"apply {e}") from None
            applied = True                 # wgApiApplyMtg consumes the token itself
            return self.call("wgApiApplyMtg", {"token": token, "color": color, "quiet": quiet}, 300)
        finally:
            if not applied:
                try:
                    self.call("wgApiDropToken", {"token": token}, 30, required=False)
                except Exception:  # noqa: BLE001 - best effort; the Skinner also caps stale plans
                    pass

    def add_known(self, urls: list[str]) -> int:
        """Tell the Skinner every MTG sheet URL this PC ever used, so it recognises (restores,
        never nests over) skins it did not apply itself. Old Skinners just ignore it."""
        urls = [u for u in dict.fromkeys(urls) if isinstance(u, str) and u]
        added = 0
        for i in range(0, len(urls), 150):
            r = self.call("wgApiAddKnown", {"urls": urls[i:i + 150]}, 60, required=False)
            if isinstance(r, dict):
                added += _int(r.get("added"))
        return added

    def generic(self, guids: list[str], color: str, quiet: bool, steam_id: str = ""):
        args = {"guids": guids, "color": color, "quiet": quiet}
        if steam_id:
            args["steam_id"] = steam_id
        return self.call("wgApiGenericSkin", args, 300, required=False)

    # -- multiplayer imports (SPEC_MP 2.1)
    def take_import(self, req_id) -> dict:
        """The import request's secret (passphrase), once; the Skinner wipes it in the same call.
        The request carries a fresh random one-time pad: the Skinner returns the passphrase
        XOR the pad as hex (`passphrase_x`), so the clear passphrase never sits in TTS's history
        of recent CLI results, and the answer is pure ASCII whatever console code page the
        tts CLI writes in (Windows). Old Skinners ignore the pad and return `passphrase`."""
        import secrets as _secrets
        pad = _secrets.token_bytes(PASS_PAD_BYTES)
        r = self.call("wgApiTakeImport", {"id": req_id, "pad": pad.hex()}, 30, required=False, secret=True)
        if not isinstance(r, dict):
            return {"ok": False, "error": "no answer"}
        x = r.pop("passphrase_x", None)
        if isinstance(x, str):
            try:
                raw = bytes.fromhex(x)
                if len(raw) > len(pad):
                    raise ValueError("too long")
                r["passphrase"] = bytes(a ^ b for a, b in zip(raw, pad)).decode("utf-8")
            except (ValueError, UnicodeDecodeError):
                raise PipelineError("Unexpected answer from the Skinner for wgApiTakeImport.") from None
            finally:
                x = None
        r["steam_name"] = steam_name_of(r)
        return r

    def import_done(self, req_id, ok: bool, text: str):
        return self.call("wgApiImportDone", {"id": req_id, "ok": bool(ok), "text": text}, 30, required=False)

    def notify(self, text: str, steam_id: str = "", color: str = ""):
        args = {"text": text}
        if steam_id:
            args["steam_id"] = steam_id
        if color:
            args["color"] = color
        return self.call("wgApiNotify", args, 30, required=False)

    def set_player(self, token: str, steam_id: str) -> dict:
        r = self.call("wgApiSetPlayer", {"token": token, "steam_id": steam_id}, 120, required=False)
        return r if isinstance(r, dict) else {"ok": False, "error": f"no answer ({str(r)[:80]})"}

    def clear_player(self, steam_id: str) -> dict:
        r = self.call("wgApiClearPlayer", {"steam_id": steam_id}, 30, required=False)
        return r if isinstance(r, dict) else {"ok": False}

    def list_players(self) -> list[dict]:
        r = self.call("wgApiListPlayers", {}, 30, required=False)
        return [p for p in _as_list(r) if isinstance(p, dict)]

    def add_known_generic(self, urls: list[str]) -> int:
        urls = [u for u in dict.fromkeys(urls) if isinstance(u, str) and u]
        added = 0
        for i in range(0, len(urls), 150):
            r = self.call("wgApiAddKnownGeneric", {"urls": urls[i:i + 150]}, 60, required=False)
            if isinstance(r, dict):
                added += _int(r.get("added"))
        return added

    def done(self, req_id, color: str, messages: list[str], steam_id: str = ""):
        args = {"id": req_id, "color": color, "messages": messages[:40]}
        if steam_id:
            args["steam_id"] = steam_id
        return self.call("wgApiRequestDone", args, 30, required=False)

    def info(self) -> dict:
        r = self.call("wgApiInfo", {}, 30, required=False)
        return r if isinstance(r, dict) else {}

    def restore(self, guids: list[str], color: str, quiet: bool = False):
        return self.call("wgApiRestore", {"guids": guids, "color": color, "quiet": quiet}, 300, required=False)

    def poll(self) -> tuple[int, list[dict]]:
        d = self.poll_full()
        return d["n"], d["reqs"]

    def poll_full(self, only: str | None = None, active: list[str] | None = None) -> dict:
        """{"n": Skinners polled, "reqs": [requests], "skinners": [{guid, mp}]}.
        only: poll just this Skinner GUID (tests: leave every other Skinner on the table alone).
        active: ids of the imports this helper still has (None: an old-style poll without it)."""
        if active is None:
            act = "nil"
        else:
            act = "{" + ",".join(json.dumps(str(i)) for i in active
                                 if re.fullmatch(r"[A-Za-z0-9_]{1,40}", str(i))) + "}"
        raw = self.tts.lua_run(_POLL.replace("__ONLY__", json.dumps(only) if only else "nil")
                               .replace("__ACTIVE__", act), 20)
        d = json.loads(raw) if isinstance(raw, str) else {}
        reqs = [q for q in _as_list(d.get("reqs")) if isinstance(q, dict)]
        for q in reqs:
            if "steam_name_hex" in q:
                q["steam_name"] = steam_name_of(q)
        return {"n": _int(d.get("n")), "reqs": reqs,
                "skinners": [{"guid": str(x.get("guid")), "mp": bool(x.get("mp"))}
                             for x in _as_list(d.get("skinners")) if isinstance(x, dict) and x.get("guid")]}


def lua_messages(rep) -> list[str]:
    if isinstance(rep, dict):
        msgs = _as_list(rep.get("messages"))
        if msgs:
            return [str(m) for m in msgs]
        if rep.get("error"):
            return [f"Skinner: {rep.get('error')}"]
        return []
    if isinstance(rep, list):
        return [str(m) for m in rep]
    return [str(rep)] if rep else []


# --------------------------------------------------------------------------- plan adapter
def _plan_get(plan, *names):
    for n in names:
        v = plan.get(n) if isinstance(plan, dict) else getattr(plan, n, None)
        if v is not None:
            return v
    return None


def _report_lines(rep) -> list[str]:
    if rep is None:
        return []
    if callable(getattr(rep, "lines", None)):        # plan.PlanReport
        return [str(x) for x in rep.lines()]
    if isinstance(rep, str):
        return [ln for ln in rep.splitlines() if ln.strip()]
    if isinstance(rep, (list, tuple)):
        return [str(x) for x in rep]
    if dataclasses.is_dataclass(rep):
        rep = dataclasses.asdict(rep)
    if isinstance(rep, dict):
        for k in ("lines", "messages", "summary"):
            v = rep.get(k)
            if isinstance(v, (list, tuple)):
                return [str(x) for x in v]
            if isinstance(v, str):
                return [v]
        return [f"{k}: {v}" for k, v in rep.items() if not isinstance(v, (dict, list)) or v]
    return [str(rep)]


def _skin_key(s) -> str | None:
    if s is None:
        return None
    for n in ("face_key", "key"):
        v = s.get(n) if isinstance(s, dict) else getattr(s, n, None)
        if v:
            return str(v)
    return str(s.get("url") if isinstance(s, dict) else s.url)


def unpack_plan(plan) -> tuple[dict[str, FacePlan], list[ObjectApply], list[str] | None, list[str]]:
    """-> (faces by key, ObjectApply list whose SkinState.url holds a FacePlan.key, generic guids or None,
    report lines)."""
    faces_raw = _plan_get(plan, "faces", "face_plans") or []
    faces = dict(faces_raw) if isinstance(faces_raw, dict) else {fp.key: fp for fp in faces_raw}
    if callable(getattr(plan, "to_apply", None)):
        # wgtts.mtg.plan.Plan: to_apply({key: (url, w, h, slot)}); with url=key we get the
        # intermediate form (SkinState.url = FacePlan.key) the rest of the pipeline fills in
        applies = list(plan.to_apply({k: (k, 0, 0, 0) for k in faces}))
    else:
        applies = list(_plan_get(plan, "applies", "objects", "apply", "object_applies") or [])
    generic = _plan_get(plan, "generic_guids", "generic")
    rep = _report_lines(_plan_get(plan, "report"))
    return faces, applies, (list(generic) if generic is not None else None), rep


# --------------------------------------------------------------------------- face render cache
def art_digest(path) -> str:
    if not path:
        return "-"
    try:
        h = hashlib.sha1()
        with open(path, "rb") as f:
            for b in iter(lambda: f.read(1 << 20), b""):
                h.update(b)
        return h.hexdigest()[:16]
    except OSError:
        return "-"


def face_id(fp: FacePlan, render_version: str, digest: str) -> str:
    return hashlib.sha1(f"{render_version}\n{fp.key}\n{digest}".encode()).hexdigest()[:24]


_RENDER_MOD = None


def _render_job(args):
    """Worker: render one face to `out` (PNG). Returns (out, note or None)."""
    fp, out, modname = args
    import importlib
    from PIL import Image  # noqa: F401
    global _RENDER_MOD
    if _RENDER_MOD is None or _RENDER_MOD.__name__ != modname:
        _RENDER_MOD = importlib.import_module(modname)
    note = None
    try:
        im = _RENDER_MOD.render_face(fp)
    except (KeyboardInterrupt, MemoryError):
        raise
    except Exception as e:
        if not fp.art_path:
            raise
        note = f"{fp.parts[0].new_name if fp.parts else fp.key}: art failed ({e.__class__.__name__}); used no art"
        im = _RENDER_MOD.render_face(dataclasses.replace(fp, art_path=None))
        # not cached under the art's face id, so a later run (e.g. after a renderer fix) retries with art
        out = Path(out).with_suffix(".noart.png")
    if im.size != (CELL_W, CELL_H):
        im = im.resize((CELL_W, CELL_H))
    im = im.convert("RGB")
    out = Path(out)
    out.parent.mkdir(parents=True, exist_ok=True)
    tmp = out.with_name(out.name + f".{os.getpid()}.part")
    im.save(tmp, "PNG")
    platform_paths.replace_with_retry(tmp, out)
    return str(out), note


def render_faces(faces: list[FacePlan], fdir: Path, render_mod, workers: int, log, res: SkinResult) -> dict[str, Path]:
    """Render (or reuse) every face. Returns {FacePlan.key: png path}."""
    rv = getattr(render_mod, "RENDER_VERSION", "0")
    _cleanup_parts(fdir)
    out, jobs = {}, []
    for fp in faces:
        fid = face_id(fp, rv, art_digest(fp.art_path))
        p = fdir / f"{fid}.png"
        noart = p.with_suffix(".noart.png")
        out[fp.key] = p
        if p.is_file():
            res.render_cached += 1
        elif noart.is_file():
            # this exact face (same art file, same renderer) already failed with art: the
            # result would be the same; a renderer change alters the face id and retries
            out[fp.key] = noart
            res.render_cached += 1
        else:
            jobs.append((fp, str(p), render_mod.__name__))
    if not jobs:
        return out
    n = len(jobs)
    workers = workers or min(4, os.cpu_count() or 1)
    t0 = time.monotonic()
    done = 0
    pl = ProgressLine("  rendering faces", n, min_interval=0.3)

    def tick():
        pl.update(done, f"{time.monotonic() - t0:.0f}s")

    if workers <= 1 or n < 4:
        try:
            for j in jobs:
                path, note = _render_job(j)
                out[j[0].key] = Path(path)
                if note:
                    res.notes.append(note)
                done += 1
                tick()
        finally:
            pl.close()
    else:
        import multiprocessing as mp
        from concurrent.futures import ProcessPoolExecutor, as_completed
        # forkserver: safe while watch's heartbeat thread runs (fork + threads can deadlock)
        ctx = mp.get_context("forkserver" if "forkserver" in mp.get_all_start_methods() else None)
        ex = ProcessPoolExecutor(max_workers=min(workers, n), mp_context=ctx)
        try:
            futs = {ex.submit(_render_job, j): j for j in jobs}
            for f in as_completed(futs):
                try:
                    path, note = f.result()
                except Exception as e:  # noqa: BLE001 - report, don't die mid-deck
                    raise PipelineError(f"The card renderer failed: {e.__class__.__name__}: {e}") from e
                out[futs[f][0].key] = Path(path)
                if note:
                    res.notes.append(note)
                done += 1
                tick()
        except BaseException:
            ex.shutdown(wait=False, cancel_futures=True)
            pl.close()
            raise
        ex.shutdown(wait=True)
    pl.close()          # the "Faces: ..." summary line follows
    res.rendered += n
    return out


# --------------------------------------------------------------------------- sheets + uploads
class SheetIndex:
    def __init__(self, mdir: Path):
        self.path = mdir / "index.json"
        d = _read_json(self.path, {})
        if not isinstance(d, dict) or d.get("version") != INDEX_VERSION:
            d = {"version": INDEX_VERSION, "sheets": {}}
        self.data = d

    @property
    def sheets(self) -> dict:
        return self.data.setdefault("sheets", {})

    def save(self):
        with _file_lock(self.path):          # merge with entries another run saved meanwhile
            disk = _read_json(self.path, {})
            if isinstance(disk, dict) and disk.get("version") == INDEX_VERSION:
                for h, ds in (disk.get("sheets") or {}).items():
                    if not isinstance(ds, dict):
                        continue
                    mine = self.sheets.get(h)
                    if mine is None:
                        self.sheets[h] = ds
                    else:
                        urls = dict(ds.get("urls") or {})
                        urls.update(mine.get("urls") or {})
                        mine["urls"] = urls
            _atomic_write(self.path, json.dumps(self.data, indent=1))


def sheet_hash(fids: list[str]) -> str:
    return hashlib.sha256(("sheet-v1\n" + "\n".join(fids)).encode()).hexdigest()


def assemble(paths: list[Path]):
    """10x7 sheet (4090x4095); unused slots stay black (wgtts.render.assemble_sheet would fill
    them with the WikiGacha back, which only makes the upload bigger)."""
    from PIL import Image
    if not 1 <= len(paths) <= SHEET_CAP:
        raise PipelineError(f"internal: a sheet needs 1..{SHEET_CAP} faces, got {len(paths)}")
    sheet = Image.new("RGB", (CELL_W * SHEET_COLS, CELL_H * SHEET_ROWS), (0, 0, 0))
    for i, p in enumerate(paths):
        with Image.open(p) as im:
            im = im.convert("RGB")
            if im.size != (CELL_W, CELL_H):
                im = im.resize((CELL_W, CELL_H), Image.LANCZOS)
            sheet.paste(im, ((i % SHEET_COLS) * CELL_W, (i // SHEET_COLS) * CELL_H))
    return sheet


def append_url_history(mdir: Path, urls: list[str]) -> None:
    p = mdir / "url_history.json"
    with _file_lock(p):
        hist = [u for u in _as_list(_read_json(p, [])) if isinstance(u, str)]
        new = [u for u in dict.fromkeys(urls) if u and u not in hist]
        if new:
            _atomic_write(p, json.dumps(hist + new, indent=0))


def read_url_history(mdir: Path) -> list[str]:
    return [u for u in _as_list(_read_json(Path(mdir) / "url_history.json", [])) if isinstance(u, str)]


def place_faces(keys: list[str], face_png: dict[str, Path], fids: dict[str, str], idx: SheetIndex,
                mdir: Path, opts: PipelineOptions, tts, log, res: SkinResult) -> dict[str, tuple[str, int]]:
    """Put every face on a sheet with a usable URL. Returns {FacePlan.key: (url, slot)}."""
    folder = opts.cloud_folder if opts.upload else "file"

    def url_of(h: str, s: dict) -> str | None:
        if opts.upload:
            return (s.get("urls") or {}).get(folder)
        f = mdir / s.get("file", "")
        return f.resolve().as_uri() if s.get("file") and f.is_file() else None

    # 1. reuse faces already on a sheet that has a URL for this mode
    where: dict[str, tuple[str, int]] = {}
    by_fid: dict[str, tuple[str, int]] = {}
    for h, s in idx.sheets.items():
        u = url_of(h, s)
        if not u:
            continue
        for slot, fid in enumerate(s.get("faces") or []):
            by_fid.setdefault(fid, (u, slot))
    todo = []
    for k in keys:
        if fids[k] in by_fid:
            where[k] = by_fid[fids[k]]
        elif k not in todo:
            todo.append(k)
    reused_urls = {u for u, _ in where.values()}

    # 2. new sheets for the rest (deterministic order: as the plan listed them)
    new_sheets = []
    for i in range(0, len(todo), SHEET_CAP):
        ks = todo[i:i + SHEET_CAP]
        fl = [fids[k] for k in ks]
        h = sheet_hash(fl)
        s = idx.sheets.setdefault(h, {"faces": fl, "file": f"sheets/{h}.jpg", "urls": {}})
        new_sheets.append((h, s, ks))
    t0 = time.monotonic()
    built = 0
    for h, s, ks in new_sheets:
        f = mdir / s["file"]
        _cleanup_parts(f.parent)
        if not f.is_file():
            sheet = assemble([face_png[k] for k in ks])
            f.parent.mkdir(parents=True, exist_ok=True)
            tmp = f.with_name(f.name + ".part")
            sheet.convert("RGB").save(tmp, "JPEG", quality=JPEG_QUALITY, optimize=True)
            platform_paths.replace_with_retry(tmp, f)
            built += 1
    idx.save()
    if built:
        log(f"  assembled {built} sheet(s) in {time.monotonic() - t0:.1f}s")
    res.timings["sheets"] = res.timings.get("sheets", 0.0) + (time.monotonic() - t0)

    # 3. upload what has no URL yet
    t0 = time.monotonic()
    pending = [(h, s, ks) for h, s, ks in new_sheets if not url_of(h, s)]
    if pending and opts.upload:
        if tts is None:
            raise PipelineError("internal: upload without a TTS connection")
        log(f"  uploading {len(pending)} sheet(s) to the TTS cloud folder '{folder}' ...")
        tts.ensure_cloud_folder(folder)
        staging = mdir / "upload"
        staging.mkdir(parents=True, exist_ok=True)
        total_faces = sum(len(ks) for _, _, ks in pending)
        done_faces = 0
        pl = ProgressLine(f"  uploading to TTS cloud '{folder}'", len(pending), "sheets")
        try:
            for n, (h, s, ks) in enumerate(pending, 1):
                name = f"{opts.name_prefix}wgmtg_{h[:16]}.jpg"
                found = tts.cloud_find(folder, name)
                if found and isinstance(found.get("url"), str) and found["url"].startswith("http") \
                        and not found.get("uploading"):
                    url = found["url"]
                elif found:
                    raise PipelineError(f"{name} is still being uploaded by an earlier run. Wait a minute and try again.")
                else:
                    up = staging / name
                    if not up.is_file():
                        try:
                            os.link(mdir / s["file"], up)
                        except OSError:
                            shutil.copyfile(mdir / s["file"], up)
                    url = tts.cloud_upload(up, folder)
                    up.unlink(missing_ok=True)
                    res.uploaded += 1
                s.setdefault("urls", {})[folder] = url
                idx.save()
                append_url_history(mdir, [url])
                done_faces += len(ks)
                pl.update(n, f"{done_faces:,}/{total_faces:,} faces")
        finally:
            pl.close()      # the "Sheets: ..." summary line follows
    res.timings["upload"] = res.timings.get("upload", 0.0) + (time.monotonic() - t0)

    for h, s, ks in new_sheets:
        u = url_of(h, s)
        if not u:
            raise PipelineError(f"internal: sheet {h[:12]} has no URL")
        for slot, k in enumerate(ks):
            where[k] = (u, slot)
    res.sheets_new = len(new_sheets)
    res.sheets_used = len(reused_urls | {url_of(h, s) for h, s, _ in new_sheets})
    return where


# --------------------------------------------------------------------------- one request
def _modules(planner=None, renderer=None):
    if planner is None:
        from . import plan as planner  # noqa: PLC0415
    if renderer is None:
        from . import render as renderer  # noqa: PLC0415
    return planner, renderer


def _fmt_t(s: float) -> str:
    return f"{s:.1f}s"


def run_skin(tts, guids: list[str] | None = None, color: str | None = None, opts: PipelineOptions | None = None,
             log=print, quiet: bool = False, link: SkinnerLink | None = None, collection=None,
             planner=None, renderer=None, steam_id: str = "") -> SkinResult:
    """Skin `guids` (default: the host's current selection) as playable Magic cards.
    collection: an already loaded (lang, [WGCard]) (watch mode keeps it between requests)."""
    opts = opts or PipelineOptions()
    planner, renderer = _modules(planner, renderer)
    res = SkinResult()
    t_all = time.monotonic()
    if collection is None:          # first: a missing collection fails before touching the game
        collection = load_collection(opts, log)
    link = link or SkinnerLink(tts)
    if not link.guid:
        link.find()

    # 1. target
    if guids is None:
        color, guids, other = link.selection(color or "")
        if not guids:
            raise PipelineError(f"Nothing is selected for {color or 'the host'}. Select (highlight) decks or cards "
                                "in the game first." + (" (Only decks and cards can be skinned.)" if other else ""))
        if other:
            res.notes.append(f"{other} selected object(s) that aren't decks or cards were ignored")
    color = color or ""

    # 2. describe (first make sure the Skinner recognises every MTG skin made on this PC)
    t0 = time.monotonic()
    history = read_url_history(Path(opts.cache_dir) / "mtg")
    if history:
        try:
            link.add_known(history)
        except PipelineError as e:
            log(f"  (could not send the sheet URL history to the Skinner: {e})")
    objs = link.describe(list(guids))
    res.timings["describe"] = time.monotonic() - t0
    res.objects = len(objs)
    ncards = sum(len(o.cards) for o in objs)
    log(f"Read {len(objs)} object(s), {ncards} card(s) from the table ({_fmt_t(res.timings['describe'])})")
    described = {o.guid for o in objs}
    missing = [g for g in guids if g not in described]
    if missing:
        res.notes.append(f"{len(missing)} object(s) could not be read (not a deck/card, or in a hand)")

    # 3. collection + plan
    t0 = time.monotonic()
    lang, wg = collection
    seed = opts.seed if opts.seed is not None else random.SystemRandom().getrandbits(48)
    kw = {}
    try:
        import inspect
        params = inspect.signature(planner.plan_request).parameters
        if "log" in params:
            kw["log"] = lambda m: log(f"  {m}")
        if "skinned_urls" in params:
            kw["skinned_urls"] = set(history)
        if "scry" in params:
            # Scryfall cache lives under opts.cache_dir (so --cache-dir test runs are isolated)
            from .scryfall import Scryfall
            kw["scry"] = Scryfall(cache_dir=Path(opts.cache_dir) / "scryfall", log=log)
    except (TypeError, ValueError):
        pass
    plan = planner.plan_request(objs, wg, random.Random(seed), **kw)
    faces, applies, generic, rep = unpack_plan(plan)
    res.plan_lines = rep
    res.timings["plan"] = time.monotonic() - t0
    log(f"Planned {len(faces)} unique face(s) with {len(wg)} WikiGacha cards ({_fmt_t(res.timings['plan'])})")
    for ln in rep:
        log(f"  {ln}")

    # which objects go to the generic skin: objects the planner found no Magic card in
    applied_guids = {a.guid for a in applies if any(s is not None for c in a.cards for s in c.skins)}
    if generic is None:
        mentioned = {a.guid for a in applies}
        generic = [o.guid for o in objs if o.guid not in mentioned and o.cards]
    res.generic_guids = [g for g in generic if g in described and g not in applied_guids]
    res.mtg_objects = len(applied_guids)

    # 4. render + sheets + upload
    used_keys = []
    for a in applies:
        for c in a.cards:
            for s in c.skins:
                k = _skin_key(s)
                if k is not None:
                    if k not in faces:
                        raise PipelineError(f"internal: the plan refers to an unknown face {k!r}")
                    used_keys.append(k)
    uniq = list(dict.fromkeys(used_keys))
    res.faces = len(uniq)
    where = {}
    if uniq:
        fetch_pending_art([faces[k] for k in uniq], opts.cache_dir, lang, log)
        mdir = Path(opts.cache_dir) / "mtg"
        t0 = time.monotonic()
        face_png = render_faces([faces[k] for k in uniq], mdir / "faces", renderer, opts.workers, log, res)
        res.timings["render"] = time.monotonic() - t0
        log(f"Faces: {res.rendered} rendered, {res.render_cached} from cache ({_fmt_t(res.timings['render'])})")
        fids = {k: face_png[k].stem for k in uniq}
        idx = SheetIndex(mdir)
        where = place_faces(uniq, face_png, fids, idx, mdir, opts, tts, log, res)
        append_url_history(mdir, sorted({u for u, _ in where.values()}))
        log(f"Sheets: {res.sheets_used} used ({res.sheets_new} new, {res.uploaded} uploaded)"
            + (f" (sheets {_fmt_t(res.timings.get('sheets', 0))}, upload {_fmt_t(res.timings.get('upload', 0))})"
               if res.sheets_new else ""))

    # 5. apply
    t0 = time.monotonic()
    out_objs = []
    desc_by_guid = {o.guid: o for o in objs}
    for a in applies:
        cards = []
        od = desc_by_guid.get(a.guid)
        cd_by_index = {cd.index: cd for cd in (od.cards if od else [])}
        for c in a.cards:
            skins = []
            for s in c.skins:
                k = _skin_key(s)
                if k is None:
                    skins.append(None)
                    continue
                url, slot = where[k]
                skins.append({"url": url, "w": SHEET_COLS, "h": SHEET_ROWS, "slot": slot,
                              "nickname": _strip_sentinels(s.nickname), "description": _strip_sentinels(s.description)})
            if any(x is not None for x in skins):
                res.cards_skinned += 1
                res.states_skinned += sum(1 for x in skins if x is not None)
                card = {"index": c.index, "n": len(skins), "skins": skins}
                cd = cd_by_index.get(c.index)
                if cd is not None:
                    # fingerprint of the described card: the Skinner refuses the object if the
                    # deck was shuffled / drawn from / rearranged while the faces were rendered
                    card["check"] = [[st.nickname, st.face_url, int(st.slot)] for st in cd.states]
                cards.append(card)
        if cards:
            ob = {"guid": a.guid, "cards": cards}
            if od is not None:
                ob["ncards"] = len(od.cards)
            out_objs.append(ob)
    if out_objs:
        payload = {"objects": out_objs, "known": sorted({u for u, _ in where.values()})}
        rep_apply = link.apply(payload, color, quiet)
        res.lua_messages += lua_messages(rep_apply)
        if isinstance(rep_apply, dict) and rep_apply.get("ok") is False:
            res.ok = False
    if res.generic_guids:
        log(f"Handing {len(res.generic_guids)} non-Magic object(s) to the generic WikiGacha skin ...")
        rep_g = link.generic(res.generic_guids, color, quiet, steam_id=steam_id)
        res.lua_messages += lua_messages(rep_g)
    res.timings["apply"] = time.monotonic() - t0
    res.timings["total"] = time.monotonic() - t_all
    if not out_objs and not res.generic_guids:
        res.notes.append("Nothing to skin: no Magic cards that can be skinned and no other cards.")
    return res


def print_result(res: SkinResult, log=print) -> None:
    for m in res.lua_messages:
        log(m)
    for n in res.notes:
        log(f"note: {n}")
    t = res.timings
    order = ["describe", "plan", "render", "sheets", "upload", "apply"]
    parts = [f"{k} {t[k]:.1f}s" for k in order if k in t and t[k] >= 0.05]
    log(f"Done: {res.cards_skinned} Magic card(s) skinned ({res.states_skinned} face(s) incl. backs) in "
        f"{res.mtg_objects} object(s)"
        + (f", {len(res.generic_guids)} object(s) skinned generically" if res.generic_guids else "")
        + f" - {t.get('total', 0):.1f}s total" + (f" ({', '.join(parts)})" if parts else ""))


# --------------------------------------------------------------------------- watch loop
NO_IMPORTS_TEXT = ("WikiGacha: the host's helper was started with imports turned off, so collections can't be "
                   "imported right now. Nothing was changed. Ask the host to restart it without --no-imports.")
STOPPED_TEXT = "The Magic helper was stopped; nothing was changed. Start it again and click Skin selected."


def watch(tts, opts: PipelineOptions | None = None, log=None, planner=None, renderer=None,
          max_requests: int | None = None, sleep=time.sleep, *, players=None) -> int:
    """Poll the Skinner(s) every ~1 s and process skin requests from the in-game button, one at a
    time. Survives TTS restarts / table reloads (backs off). Ctrl+C stops it (KeyboardInterrupt
    propagates to the caller). Returns the number of skin requests handled.

    players: a wgtts.players.PlayerOptions to also serve "Import my collection" (imports run in a
    background worker, so Magic requests are never blocked) and to re-attach every saved player
    to the Skinner(s) (at start, when a new Skinner appears, every 60 s; never uploads). Skin
    requests from a player who imported use that player's collection. None: no player features."""
    from ..ttscli import TTSError, TTSNotFound
    from .. import progress

    log = log or progress.log
    opts = opts or PipelineOptions()
    planner, renderer = _modules(planner, renderer)
    tts = _Locked(tts)      # the heartbeat thread, the player worker and the request share one TTS connection
    worker = None
    if players is not None:
        from .. import players as P
        log(f"Watching for skin and import requests (polling every {POLL_INTERVAL:.0f}s). Press Ctrl+C to stop.")
        log(f"  uploads: {'cloud folder ' + repr(opts.cloud_folder) if opts.upload else 'off (file:// URLs, this PC only)'}"
            f". Player sheets: {'cloud folder ' + repr(players.cloud_folder) if players.upload else 'file:// (local test)'}.")
        log(f"  Saved players: {len(P.list_players(players.cache_dir))} (re-attached automatically)")
        worker = P.BackgroundWorker(tts, players, log, Path(opts.cache_dir) / "mtg" / "watch_errors.log")
    else:
        log(f"Watching for Magic skin requests (polling every {POLL_INTERVAL:.0f}s). Press Ctrl+C to stop.")
        log(f"  uploads: {'cloud folder ' + repr(opts.cloud_folder) if opts.upload else 'off (file:// URLs, this PC only)'}")
    attached: dict[str, float] = {}       # multiplayer Skinner guid -> last re-attach
    player_colls: dict[str, tuple] = {}   # steam id -> (collection.json mtime, (lang, cards))
    collection = None
    coll_stamp = None
    state = None          # last printed connection state
    backoff = 0.0
    handled = 0
    errlog = Path(opts.cache_dir) / "mtg" / "watch_errors.log"

    def say_state(s, msg):
        nonlocal state
        if s != state:
            state = s
            log(f"[{datetime.now():%H:%M:%S}] {msg}")

    queue: list[dict] = []
    qlock = threading.Lock()

    mp_seen: list[str] = []

    def _poll_into_queue() -> int:
        active = [str(p.get("id")) for p in worker.pending()] if worker is not None else None
        d = SkinnerLink(tts).poll_full(players.only_skinner if players is not None else None, active)
        n, reqs = d["n"], d["reqs"]
        if worker is not None:
            mp_seen[:] = [x["guid"] for x in d["skinners"] if x.get("mp")]
            for q in [q for q in reqs if q.get("action") == "import"]:
                worker.submit_import(q, str(q.get("skinner") or ""))
            reqs = [q for q in reqs if q.get("action") != "import"]
        with qlock:
            seen = {(q.get("skinner"), q.get("id")) for q in queue}
            queue.extend(q for q in reqs if (q.get("skinner"), q.get("id")) not in seen)
        return n

    def _maybe_attach() -> None:
        if worker is None:
            return
        guids = [g for g in mp_seen if not players.only_skinner or g == players.only_skinner]
        if not guids:
            return
        now = time.monotonic()
        if any(g not in attached for g in guids) or any(now - attached[g] >= P.ATTACH_EVERY for g in guids):
            for g in guids:
                attached[g] = now
            worker.submit_attach(guids)

    def _collection_for(sid: str):
        """The importing player's collection (if they imported one), else None (= the host's)."""
        if worker is None or not sid:
            return None
        try:
            f = P.player_dir(players.cache_dir, sid) / "collection.json"
            mt = f.stat().st_mtime_ns
        except (OSError, WGTTSError):
            player_colls.pop(sid, None)
            return None
        got = player_colls.get(sid)
        if got and got[0] == mt:
            return got[1]
        coll = P.player_collection(players.cache_dir, sid)
        if coll is None:
            return None
        player_colls[sid] = (mt, coll)
        return coll

    class Heartbeat:
        """While a request is processed, keep polling every ~3 s so the Skinner still sees the
        helper as online (requests that arrive meanwhile are queued, then handled in order)."""
        def __enter__(self):
            self.stop = threading.Event()
            self.t = threading.Thread(target=self.run, daemon=True)
            self.t.start()
            return self

        def run(self):
            while not self.stop.wait(3.0):
                try:
                    _poll_into_queue()
                except Exception:  # noqa: BLE001 - the main loop reports connection problems
                    pass

        def __exit__(self, *exc):
            self.stop.set()
            self.t.join(timeout=30)
            return False

    current: list = []        # the request being processed (for the Ctrl+C notice)

    def _loop():
        nonlocal collection, coll_stamp, backoff, handled
        while True:
            t_tick = time.monotonic()
            try:
                n = _poll_into_queue()
                if n == 0:
                    say_state("noskinner", "Connected, but no up-to-date WikiGacha Skinner on the table - waiting ...")
                    backoff = 3.0
                else:
                    say_state("online", f"Connected: {n} Skinner(s) on the table. Click 'Skin selected' in the game.")
                    backoff = 0.0
                    _maybe_attach()
            except TTSNotFound:
                raise
            except TTSError as e:
                short = str(e).split(". ")[0]
                say_state("offline:" + e.__class__.__name__, f"Waiting for Tabletop Simulator ({short}) ...")
                backoff = min(MAX_BACKOFF, max(2.0, backoff * 2))
            except (ValueError, TypeError, OSError) as e:   # garbled answer while TTS starts/stops
                say_state("garbled", f"Unexpected answer from Tabletop Simulator ({e.__class__.__name__}); retrying ...")
                backoff = min(MAX_BACKOFF, max(2.0, backoff * 2))
            while True:
                with qlock:
                    if not queue:
                        break
                    q = queue.pop(0)
                current[:] = [q]
                req_id = q.get("id")
                color = str(q.get("color") or "")
                guids = [str(g) for g in _as_list(q.get("guids"))]
                action = str(q.get("action") or "skin")
                link = SkinnerLink(tts, str(q.get("skinner") or "") or None)
                if action == "import":          # only reaches here with players=None (--no-imports)
                    current.clear()
                    log(f"[{datetime.now():%H:%M:%S}] Import request {req_id} ignored (imports are turned off)")
                    try:
                        link.import_done(req_id, False, NO_IMPORTS_TEXT)
                    except WGTTSError:
                        pass
                    continue
                sid = str(q.get("steam_id") or "")
                log(f"[{datetime.now():%H:%M:%S}] Request {req_id} from {color or '?'}: {action} {len(guids)} object(s)")
                msgs: list[str]
                try:
                    if action != "skin":
                        raise PipelineError(f"unknown action {action!r}")
                    if not guids:
                        raise PipelineError("nothing selected")
                    # reload the collection when its file changed (e.g. after a new `build`)
                    stamp = _collection_stamp(opts)
                    if collection is None or stamp != coll_stamp:
                        collection = load_collection(opts, log)
                        coll_stamp = stamp
                    use = _collection_for(sid)
                    if use is not None:
                        log(f"  using the imported collection of this player ({len(use[1]):,} cards)")
                    with Heartbeat():
                        res = run_skin(tts, guids, color, opts, log=lambda m: log("  " + m), quiet=True,
                                       link=link, collection=use or collection, planner=planner,
                                       renderer=renderer, steam_id=sid if worker is not None else "")
                    print_result(res, lambda m: log("  " + m))
                    msgs = res.messages() or [f"Skinned {res.cards_skinned} Magic card(s)."]
                    if not res.lua_messages:
                        msgs.insert(0, f"Skinned {res.cards_skinned} Magic card(s) in {res.timings.get('total', 0):.0f}s.")
                except KeyboardInterrupt:
                    raise
                except WGTTSError as e:
                    log(f"  error: {e}")
                    msgs = [f"Magic helper: {e}"]
                except Exception as e:  # noqa: BLE001 - keep the helper alive; details go to a log file
                    log(f"  unexpected error: {e.__class__.__name__}: {e} (details in {errlog})")
                    try:
                        errlog.parent.mkdir(parents=True, exist_ok=True)
                        with open(errlog, "a", encoding="utf-8") as f:
                            f.write(f"--- {datetime.now().isoformat()} request {req_id}\n{traceback.format_exc()}\n")
                    except OSError:
                        pass
                    msgs = [f"Magic helper: unexpected error ({e.__class__.__name__}); see the terminal."]
                try:
                    link.done(req_id, color, msgs, sid)
                except WGTTSError as e:
                    log(f"  (could not report back to the game: {e})")
                current.clear()
                handled += 1
                if max_requests is not None and handled >= max_requests:
                    if worker is not None:          # (tests) let running imports finish first
                        deadline = time.monotonic() + 600
                        while not worker.idle() and time.monotonic() < deadline:
                            time.sleep(0.2)
                    return handled
            wait = backoff if backoff else max(0.0, POLL_INTERVAL - (time.monotonic() - t_tick))
            sleep(wait)

    try:
        return _loop()
    except KeyboardInterrupt:
        # tell the players whose requests will not be answered now (never leave them waiting)
        with qlock:
            pending = current + queue
            queue.clear()
        imports = []
        if worker is not None:
            imports = worker.pending()
            worker.stop()
        if pending or imports:
            # the worker may hold the TTS connection for a whole cloud upload: say so, and let a
            # second Ctrl+C quit at once (KeyboardInterrupt from here reaches the caller)
            if not tts.acquire(2.0):
                log("Waiting for the current TTS upload to finish so the players can be told "
                    "(press Ctrl+C again to quit now) ...")
                while not tts.acquire(0.5):
                    pass
            try:
                for q in pending:
                    try:
                        SkinnerLink(tts, str(q.get("skinner") or "") or None).done(
                            q.get("id"), str(q.get("color") or ""), [STOPPED_TEXT], str(q.get("steam_id") or ""))
                    except Exception:  # noqa: BLE001 - best effort while shutting down
                        pass
                for q in imports:
                    try:
                        from ..players import E_STOPPED
                        SkinnerLink(tts, str(q.get("skinner") or "") or None).import_done(q.get("id"), False,
                                                                                       E_STOPPED)
                    except Exception:  # noqa: BLE001 - best effort while shutting down
                        pass
            finally:
                tts.release()
        raise
    finally:
        if worker is not None:
            worker.stop()


class _Locked:
    """Proxy that serialises every method call on the wrapped TTS object."""

    def __init__(self, inner):
        self._inner = inner
        self._lock = threading.RLock()

    def acquire(self, timeout: float) -> bool:
        """Hold the connection (re-entrant) for a series of calls; False after `timeout` s."""
        return self._lock.acquire(timeout=timeout)

    def release(self) -> None:
        self._lock.release()

    def __getattr__(self, name):
        v = getattr(self._inner, name)
        if not callable(v):
            return v

        def wrapped(*a, **k):
            with self._lock:
                return v(*a, **k)
        return wrapped


def _collection_stamp(opts: PipelineOptions):
    paths = [Path(opts.collection)] if opts.collection else sorted(Path(opts.cache_dir).glob("collection_*.json"))
    out = []
    for p in paths:
        try:
            out.append((str(p), p.stat().st_mtime_ns))
        except OSError:
            pass
    return tuple(out)
