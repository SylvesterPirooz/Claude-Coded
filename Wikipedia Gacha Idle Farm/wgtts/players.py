"""Multiplayer: players import their own WikiGacha collection (SPEC_MP section 4.4).

Flow: a player clicks "Import my collection" on the Skinner, uploads their .wgbak to their
own TTS cloud (Modding > Assets), pastes its link and their passphrase into TTS dialogs. The host's
helper (`wikigacha_tts.py watch`) then, in a background worker:

    take_import (the passphrase, once, XOR a one-time pad) -> download the .wgbak (Steam
    cloud hosts only, 50 MiB cap, in memory only) -> decrypt in memory (backup.DecodeLimits:
    no gzip bombs) -> art (reads the host's cache when the source matches; new art goes to
    players/<steam id>/art, only from wikigacha.com / Wikimedia hosts) -> render that
    player's 10x7 sheets -> upload them to the host's cloud folder (WikiGachaPlayers) ->
    push the collection into every Skinner (chunked) -> tell the player.

Merge decision: a re-import REPLACES that player's collection with the new backup (like
`build` does for the host). Placement is incremental (the player's previous manifest), so
sheets whose cards didn't change are neither re-rendered nor re-uploaded.

Saved state (the "save feature"), all on the host, owner-only (dirs 0700, files 0600):
    CACHE_DIR/players/registry.json        players + every player sheet URL ever uploaded
    CACHE_DIR/players/<steam id>/manifest.json, collection.json (for Magic), payload.json
    CACHE_DIR/players/<steam id>/sheets/   rendered sheets not uploaded yet (deleted after upload)
    CACHE_DIR/players/<steam id>/upload/   upload staging
    CACHE_DIR/players/<steam id>/art/      this player's own art (never overwrites the host's)
When the helper starts (and whenever a new Skinner appears, and every 60 s) every saved
player is re-attached to the Skinner(s) with zero uploads and zero renders.

The passphrase: only in memory (ImportRequest.passphrase, hidden from repr), cleared right
after decoding, never logged, never written to disk. The downloaded backup bytes are never
written to disk either. Public cloud file names carry no Steam ID (wgp_<hash>.jpg).
"""

from __future__ import annotations

import hashlib
import http.client
import json
import os
import queue
import re
import shutil
import socket
import tempfile
import threading
import time
import traceback
import urllib.error
import urllib.parse
import urllib.request
import uuid
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from . import CACHE_DIR, USER_AGENT, WGTTSError, platform_paths
from .progress import ProgressLine, fmt_duration, log as plog, safe_name

PLAYERS_FOLDER = "WikiGachaPlayers"
MAX_BACKUP_BYTES = 50 * 1024 * 1024
MAX_PLAYER_CARDS = 15000
REGISTRY_VERSION = 1
URL_MAX = 512
PASS_MIN, PASS_MAX = 8, 256
STEAM_ID_RE = re.compile(r"[0-9]{5,20}")
SHEET_COLS, SHEET_ROWS = 10, 7
ATTACH_EVERY = 60.0

# hosts tests may add (e.g. "127.0.0.1" for a local http.server); empty in normal use
TEST_ALLOWED_HOSTS: set[str] = set()

# ---------------------------------------------------------------- in-game texts (SPEC_MP 4.5)
M_START = ("WikiGacha: importing your collection: {count:,} cards found. Making your card sheets; "
           "this can take a few minutes.")
M_HALF = "WikiGacha: import about halfway ({done}/{total} sheets)."
M_NOART = " {left:,} of your cards have no picture and were left out."
M_DONE = ("WikiGacha: done! Your collection is ready ({count:,} cards).{noart} Select a deck (drag a box around it "
          "or Ctrl+click) and click Skin selected to use your cards. You can now delete the uploaded backup from "
          "Modding > Assets (its link keeps working for anyone who has it, so keep your passphrase strong).")
E_DOWNLOAD = ("WikiGacha: import failed: couldn't download the file from that link ({reason}). Nothing was "
              "changed. Check the link and try again.")
E_NOTBACKUP = ("WikiGacha: import failed: that file isn't a WikiGacha backup (.wgbak). Nothing was changed. "
               "Upload your .wgbak renamed to .txt, then in Modding > Assets click it and click Copy to get its link, and try again.")
E_PASS = ("WikiGacha: import failed: wrong passphrase, or the file is damaged. Nothing was changed. Click "
          "Import my collection to try again.")
E_NOCARDS = "WikiGacha: import failed: that backup has no cards. Nothing was changed."
E_TOOBIG = "WikiGacha: import failed: that collection has more than 15,000 cards. Nothing was changed."
E_TOOBIG_DATA = ("WikiGacha: import failed: that backup holds more data than the host's helper accepts. Nothing "
                 "was changed.")
E_UPLOAD = ("WikiGacha: import failed while uploading your card sheets to the host's cloud ({short}). Nothing "
            "was changed; finished sheets are kept, so trying again is faster.")
E_INTERNAL = ("WikiGacha: import failed because of an unexpected error on the host's computer. Nothing was "
              "changed. The host can see details in the helper's terminal.")
E_STOPPED = ("WikiGacha: the host's helper was stopped before your import finished. Nothing was changed. Ask "
             "the host to start it, then import again.")


class PlayerImportError(WGTTSError):
    """terminal: shown in the host's terminal; player_text: sent to the player in-game."""

    def __init__(self, terminal: str, player_text: str):
        super().__init__(terminal)
        self.terminal = terminal
        self.player_text = player_text


def _upload_short(e: BaseException) -> str:
    """A fixed category for the player's message (the details, which can hold the host's file
    paths and user name, stay in the host's terminal)."""
    import errno as _errno
    if isinstance(e, OSError) and e.errno in (_errno.ENOSPC, getattr(_errno, "EDQUOT", -1)):
        return "the host's disk is full"
    if isinstance(e, OSError) and not isinstance(e, (ConnectionError, TimeoutError)):
        return "a file error on the host's computer"
    return "the TTS cloud upload failed"


def _download_error(reason: str, detail: str = "") -> PlayerImportError:
    return PlayerImportError(f"download failed: {reason}" + (f" ({detail})" if detail else ""),
                             E_DOWNLOAD.format(reason=reason))


@dataclass
class PlayerOptions:
    cache_dir: Path = CACHE_DIR
    cloud_folder: str = PLAYERS_FOLDER
    name_prefix: str = ""                 # tests: "zz_wgtest_"
    include_no_art: bool = False          # also put a player's cards without art on their sheets
    upload: bool = True                   # False: file:// sheet URLs (offline tests only)
    max_bytes: int = MAX_BACKUP_BYTES
    allow_file_urls: bool = False         # tests only: accept file:// backup links
    only_skinner: str | None = None       # tests: push/attach only to this Skinner GUID


@dataclass
class ImportRequest:
    req_id: str
    skinner: str
    color: str
    steam_id: str
    steam_name: str
    url: str
    passphrase: str = field(default="", repr=False)


# ---------------------------------------------------------------- validation
def validate_steam_id(sid) -> str:
    s = str(sid if sid is not None else "").strip()
    if not STEAM_ID_RE.fullmatch(s):
        raise PlayerImportError("invalid Steam ID in the request",
                                "WikiGacha: importing needs a Steam account (no Steam ID for this seat).")
    return s


def host_allowed(host: str) -> bool:
    h = (host or "").lower().rstrip(".")
    if h in TEST_ALLOWED_HOSTS:
        return True
    return (h == "steamusercontent.com" or h.endswith(".steamusercontent.com")
            or re.fullmatch(r"steamusercontent-[a-z0-9]+\.akamaihd\.net", h) is not None)


def url_host(url: str) -> str:
    try:
        return (urllib.parse.urlsplit(url).hostname or "").lower()
    except ValueError:
        return ""


def validate_url(url: str, allow_file: bool = False) -> str:
    """A TTS Cloud (Steam) link: http/https, allowed host, no user info, default port,
    <= URL_MAX chars. allow_file (tests only): also file:// links."""
    u = str(url or "").strip()
    bad = _download_error("not a TTS Cloud link")
    if not u or len(u) > URL_MAX or any(c in u for c in "\\\r\n\t "):
        raise bad
    try:
        parts = urllib.parse.urlsplit(u)
        port = parts.port
    except ValueError:
        raise bad from None
    scheme = parts.scheme.lower()
    if allow_file and scheme == "file":
        return u
    if scheme not in ("http", "https") or "@" in parts.netloc:
        raise bad
    host = (parts.hostname or "").lower()
    if not host_allowed(host):
        raise bad
    if port is not None and host not in TEST_ALLOWED_HOSTS and port != (443 if scheme == "https" else 80):
        raise bad
    return u


# ---------------------------------------------------------------- download (memory only)
class _CheckedRedirect(urllib.request.HTTPRedirectHandler):
    """Re-validates every redirect target against the allow-list."""
    max_redirections = 5

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        validate_url(urllib.parse.urljoin(req.full_url, newurl))
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def default_opener():
    return urllib.request.build_opener(_CheckedRedirect)


def download_backup(url: str, max_bytes: int = MAX_BACKUP_BYTES, progress=None, timeout: float = 60,
                    opener=None, allow_file: bool = False) -> bytes:
    """Download a .wgbak into memory (never written to disk). progress(done_bytes, total_or_0).
    Raises PlayerImportError with the E-download texts."""
    url = validate_url(url, allow_file)
    big = _download_error("the file is bigger than 50 MB" if max_bytes == MAX_BACKUP_BYTES
                          else f"the file is bigger than {max_bytes:,} bytes")
    if url.lower().startswith("file:"):           # tests only (allow_file)
        p = Path(urllib.request.url2pathname(urllib.parse.urlsplit(url).path))
        try:
            if p.stat().st_size > max_bytes:
                raise big
            data = p.read_bytes()
        except OSError as e:
            raise _download_error("network error", e.__class__.__name__) from None
        if progress:
            progress(len(data), len(data))
        return data
    opener = opener or default_opener()
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Accept": "*/*"})
    try:
        with opener.open(req, timeout=timeout) as resp:
            final = resp.geturl() if hasattr(resp, "geturl") else url
            if final and final != url:
                validate_url(final)
            code = getattr(resp, "status", None) or (resp.getcode() if hasattr(resp, "getcode") else 200)
            if code and int(code) >= 400:
                raise _download_error(f"HTTP {int(code)}")
            try:
                total = int(resp.headers.get("Content-Length") or 0)
            except (TypeError, ValueError, AttributeError):
                total = 0
            if total > max_bytes:
                raise big
            buf = bytearray()
            while True:
                chunk = resp.read(64 * 1024)
                if not chunk:
                    break
                buf += chunk
                if len(buf) > max_bytes:
                    raise big
                if progress:
                    progress(len(buf), total)
            return bytes(buf)
    except PlayerImportError:
        raise
    except urllib.error.HTTPError as e:
        raise _download_error(f"HTTP {e.code}") from None
    except (socket.timeout, TimeoutError):
        raise _download_error("timed out") from None
    except urllib.error.URLError as e:
        if isinstance(e.reason, (socket.timeout, TimeoutError)) or "timed out" in str(e.reason):
            raise _download_error("timed out") from None
        raise _download_error("network error", e.__class__.__name__) from None
    except (OSError, ValueError, http.client.HTTPException) as e:
        raise _download_error("network error", e.__class__.__name__) from None


class _BytesProgress(ProgressLine):
    def text(self) -> str:
        # backups under 1 MB (small collections) in KB, so the line doesn't read "0.0/0.0 MB"
        div, unit, fmt = (1e3, "KB", ".0f") if (self.total or self.done) < 1e6 else (1e6, "MB", ".1f")
        if self.total:
            return f"{self.label}: {self.done / div:{fmt}}/{self.total / div:{fmt}} {unit}"
        return f"{self.label}: {self.done / div:{fmt}} {unit}"


# ---------------------------------------------------------------- files
def player_dir(cache: Path, sid: str) -> Path:
    return Path(cache) / "players" / validate_steam_id(sid)


def _players_root(cache: Path) -> Path:
    return platform_paths.private_mkdir(Path(cache) / "players")


def _write_private(path: Path, text: str) -> None:
    """Atomic write, owner-only from the start (mkstemp creates 0600 files on POSIX)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=path.name + ".", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
        platform_paths.chmod_private(tmp)
        platform_paths.replace_with_retry(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise
    platform_paths.chmod_private(path)


def _read_json(path: Path, default):
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default


class Registry:
    """CACHE_DIR/players/registry.json. save() merges with what another process saved meanwhile
    (players this instance changed/removed win; url_history is a union)."""

    def __init__(self, cache: Path):
        self.cache = Path(cache)
        self.path = self.cache / "players" / "registry.json"
        self.players: dict[str, dict] = {}
        self.url_history: list[str] = []
        self._changed: set[str] = set()
        self._removed: set[str] = set()

    @classmethod
    def load(cls, cache: Path) -> "Registry":
        r = cls(cache)
        d = _read_json(r.path, {})
        if isinstance(d, dict) and d.get("version") == REGISTRY_VERSION:
            r.players = {k: v for k, v in (d.get("players") or {}).items()
                         if isinstance(v, dict) and STEAM_ID_RE.fullmatch(str(k))}
            r.url_history = [u for u in d.get("url_history") or [] if isinstance(u, str) and u]
        return r

    def set(self, sid: str, entry: dict) -> None:
        self.players[sid] = entry
        self._changed.add(sid)
        self._removed.discard(sid)

    def remove(self, sid: str) -> None:
        self.players.pop(sid, None)
        self._removed.add(sid)
        self._changed.discard(sid)

    def add_urls(self, urls) -> None:
        have = set(self.url_history)
        for u in urls:
            if isinstance(u, str) and u and u not in have:
                self.url_history.append(u)
                have.add(u)

    def save(self) -> None:
        _players_root(self.cache)
        with platform_paths.file_lock(self.path):
            disk = Registry.load(self.cache)
            players = dict(disk.players)
            for sid in self._removed:
                players.pop(sid, None)
            for sid in self._changed:
                if sid in self.players:
                    players[sid] = self.players[sid]
            # (players another process removed meanwhile, e.g. `players forget`, stay removed:
            # only the entries this instance changed itself are written back)
            hist = list(disk.url_history)
            seen = set(hist)
            hist += [u for u in self.url_history if u not in seen]
            self.players, self.url_history = players, hist
            _write_private(self.path, json.dumps({"version": REGISTRY_VERSION, "players": players,
                                                  "url_history": hist}, ensure_ascii=False, indent=1))
        self._changed.clear()
        self._removed.clear()


def known_urls(cache) -> list[str]:
    return list(Registry.load(Path(cache)).url_history)


def list_players(cache) -> list[dict]:
    reg = Registry.load(Path(cache))
    out = [{"steam_id": sid, **e} for sid, e in reg.players.items()]
    return sorted(out, key=lambda e: (str(e.get("name") or "").lower(), e["steam_id"]))


def find_player(cache, who: str) -> tuple[str, dict]:
    """WHO = a Steam ID, or a name (case-insensitive, must be unique)."""
    reg = Registry.load(Path(cache))
    w = str(who or "").strip()
    if w in reg.players:
        return w, reg.players[w]
    matches = [(sid, e) for sid, e in reg.players.items() if str(e.get("name") or "").lower() == w.lower()]
    if not matches:
        raise WGTTSError(f"No saved player called {w!r}. See `wikigacha_tts.py players list`.")
    if len(matches) > 1:
        raise WGTTSError(f"{len(matches)} saved players are called {w!r}; use the Steam ID instead "
                         "(`wikigacha_tts.py players list` shows it).")
    return matches[0]


def forget(cache, who: str) -> dict:
    """Remove a saved player (their folder and registry entry). url_history is kept, so cards
    skinned with their sheets stay restorable. Returns {"steam_id","name","sheets","cloud_folder"}."""
    sid, e = find_player(cache, who)
    d = player_dir(cache, sid)
    if d.is_dir():
        shutil.rmtree(d, ignore_errors=True)
    reg = Registry.load(Path(cache))
    reg.remove(sid)
    reg.save()
    return {"steam_id": sid, "name": e.get("name") or "Player", "sheets": int(e.get("sheets") or 0),
            "cloud_folder": e.get("cloud_folder") or PLAYERS_FOLDER}


def player_collection(cache, sid) -> tuple[str, list] | None:
    """(lang, [WGCard]) of an imported player (for Magic decks); None if there is none."""
    try:
        p = player_dir(cache, str(sid or "")) / "collection.json"
    except PlayerImportError:
        return None
    if not p.is_file():
        return None
    from .mtg.pipeline import read_collection_file
    try:
        return read_collection_file(p)
    except WGTTSError:
        return None


# ---------------------------------------------------------------- payload
def collection_files(cache) -> list[Path]:
    """collection.json of every saved player that has one."""
    files = (player_dir(cache, e["steam_id"]) / "collection.json" for e in list_players(cache))
    return [f for f in files if f.is_file()]


def payload_hash(lang: str, sheets_baked: list[dict]) -> str:
    canon = json.dumps({"lang": lang, "sheets": sheets_baked}, ensure_ascii=True, separators=(",", ":"),
                       sort_keys=True)
    return hashlib.sha256(canon.encode("ascii")).hexdigest()[:16]


def make_payload(sid, name, lang, built, sheets_baked) -> str:
    """The player payload text pushed to the Skinner (SPEC_MP 2.2), ASCII JSON."""
    d = {"v": 1, "steam_id": str(sid), "name": safe_name(name) or "Player", "lang": lang, "built": built,
         "count": sum(len(s["cards"]) for s in sheets_baked), "hash": payload_hash(lang, sheets_baked),
         "sheets": sheets_baked}
    return json.dumps(d, ensure_ascii=True, separators=(",", ":"))


def push_player(link, sid: str, payload_text: str, prog=None) -> dict:
    """Send the payload in chunks (wgApiPutChunk, token "pl…") and load it (wgApiSetPlayer)."""
    from .mtg.pipeline import PipelineError
    token = "pl" + uuid.uuid4().hex[:12]
    consumed = False
    try:
        link.put_text(token, payload_text, prog)
        consumed = True                      # wgApiSetPlayer consumes the token (also on errors)
        r = link.set_player(token, sid)
    finally:
        if not consumed:
            try:
                link.call("wgApiDropToken", {"token": token}, 30, required=False)
            except Exception:  # noqa: BLE001 - best effort
                pass
    if not isinstance(r, dict) or not r.get("ok"):
        raise PipelineError(f"the Skinner refused the collection: {(r or {}).get('error') or r!r}")
    return r


def _mp_guids(tts, opts: PlayerOptions, guids: list[str] | None = None) -> list[str]:
    from .mtg.pipeline import SkinnerLink
    if guids is None:
        guids = [f["guid"] for f in SkinnerLink(tts).find_all() if f.get("mp")]
    if opts.only_skinner:
        guids = [g for g in guids if g == opts.only_skinner]
    return list(dict.fromkeys(guids))


def _send_known(link, urls: list[str], log) -> None:
    if not urls:
        return
    try:
        link.add_known_generic(urls[-20000:])
    except WGTTSError as e:
        log(f"  (could not send the player sheet URL history to the Skinner: {e})")


_REPORTED_DAMAGED: set[tuple] = set()      # (steam id, payload mtime) already reported this run


def _payload_stamp(cache, sid):
    try:
        return (player_dir(cache, sid) / "payload.json").stat().st_mtime_ns
    except (OSError, PlayerImportError):
        return None


def attach_all(tts, opts: PlayerOptions, guids: list[str] | None, log=plog) -> int:
    """Push every saved player whose collection the Skinner(s) don't have yet (hash compare).
    Never renders, never uploads. guids None: every multiplayer Skinner on the table.
    Returns the number of pushes."""
    from .mtg.pipeline import SkinnerLink
    reg = Registry.load(Path(opts.cache_dir))
    pushed = 0
    for g in _mp_guids(tts, opts, guids):
        link = SkinnerLink(tts, g)
        try:
            loaded = {str(p.get("steam_id")): str(p.get("hash") or "") for p in link.list_players()}
        except WGTTSError as e:
            log(f"  (could not read the players of Skinner {g}: {e})")
            continue
        for sid, e in reg.players.items():
            name = safe_name(e.get("name")) or "Player"
            if loaded.get(sid) and loaded.get(sid) == e.get("hash"):
                continue
            try:
                text = (player_dir(opts.cache_dir, sid) / "payload.json").read_text(encoding="utf-8")
                d = json.loads(text)
                if not (isinstance(d, dict) and d.get("v") == 1 and str(d.get("steam_id")) == sid
                        and isinstance(d.get("sheets"), list) and d["sheets"]):
                    raise ValueError("bad payload")
            except (OSError, ValueError, PlayerImportError):
                key = (sid, _payload_stamp(opts.cache_dir, sid))
                if key not in _REPORTED_DAMAGED:        # once per helper run (attach runs every 60 s)
                    _REPORTED_DAMAGED.add(key)
                    log(f"[{name}] saved collection is missing or damaged: re-import needed")
                continue
            try:
                r = push_player(link, sid, text)
            except WGTTSError as ex:
                log(f"[{name}] could not re-attach: {ex}")
                continue
            pushed += 1
            log(f"[{name}] re-attached from cache ({int(d.get('count') or 0):,} cards, 0 uploads)"
                + ("" if r.get("persisted", True) else "; too big to keep in the saved game"))
        _send_known(link, reg.url_history, log)
    return pushed


# ---------------------------------------------------------------- import
def _decode(raw: bytes, req: ImportRequest) -> dict:
    from .backup import BackupTooBig, DecodeLimits, WgbakError, WrongPassphrase, decode_wgbak_bytes
    try:
        return decode_wgbak_bytes(raw, req.passphrase, "the downloaded file", DecodeLimits())
    except BackupTooBig as e:
        raise PlayerImportError(f"backup too big ({e})", E_TOOBIG_DATA) from None
    except WrongPassphrase:
        raise PlayerImportError("wrong passphrase or damaged backup", E_PASS) from None
    except WgbakError as e:
        msg = str(e)
        if "Passphrase must be" in msg:
            raise PlayerImportError("passphrase too short", E_PASS) from None
        if "not a WikiGacha backup" in msg or "header" in msg or "Unsupported" in msg \
                or "payloadFormat" in msg:
            raise PlayerImportError(f"not a WikiGacha backup ({msg})", E_NOTBACKUP) from None
        raise PlayerImportError(f"damaged backup ({msg})", E_PASS) from None
    finally:
        req.passphrase = ""


def import_player(tts, req: ImportRequest, opts: PlayerOptions, notify, log=plog,
                  cancel: threading.Event | None = None) -> dict:
    """Import one player's backup (steps in SPEC_MP 4.4). notify(text) sends a milestone to that
    player. Returns the registry entry. Raises PlayerImportError (nothing changed: the registry
    and payload are only written after everything succeeded)."""
    from . import render
    from .art import ArtCache, ArtCancelled, ArtRequest
    from .build import (BuildError, BuildResult, Manifest, _cloud_index_or_none, art_digest, art_pool,
                        art_progress, baked_card, card_token, cards_from_data, plan_sheets, refresh_card_index,
                        render_sheet, upload_file, write_collection_cache)
    from .cards import art_source

    t0 = time.monotonic()
    sid = validate_steam_id(req.steam_id)
    name = safe_name(req.steam_name) or "Player"
    tag = f"[{name}]"
    cache = Path(opts.cache_dir)

    def check_cancel():
        if cancel is not None and cancel.is_set():
            raise PlayerImportError("stopped (helper shutting down)", E_STOPPED)

    try:
        validate_url(req.url, opts.allow_file_urls)
    except PlayerImportError:
        req.passphrase = ""
        raise
    log(f"{tag} import started (backup link on {url_host(req.url) or 'a local file'})")

    # 1-3. download (memory only) + decode
    pl = _BytesProgress(f"{tag} downloading backup", 0)
    try:
        raw = download_backup(req.url, opts.max_bytes, lambda d, t: pl.update(d, total=t),
                              allow_file=opts.allow_file_urls)
    except PlayerImportError:
        req.passphrase = ""
        raise
    finally:
        pl.close()
    try:
        data = _decode(raw, req)             # clears req.passphrase
    finally:
        del raw
    check_cancel()

    # 4. cards
    try:
        lang, cards, rawrec = cards_from_data(data, None, None, lambda m: log(f"{tag} {m.strip()}"))
    except BuildError:
        raise PlayerImportError("the backup has no cards", E_NOCARDS) from None
    del data
    if not cards:
        raise PlayerImportError("the backup has no cards", E_NOCARDS)
    if len(cards) > MAX_PLAYER_CARDS:
        raise PlayerImportError(f"{len(cards):,} cards (more than {MAX_PLAYER_CARDS:,})", E_TOOBIG)
    by_id = {c.id: c for c in cards}
    _safe_notify(notify, M_START.format(count=len(cards)), log)

    # 5. art: reuses the host's cache when the source matches, but new art goes to this player's
    # own folder (a backup can't replace art the host and other players use), and only from
    # the site / Wikimedia (a backup can't make the host's computer fetch other addresses)
    pdir = player_dir(cache, sid)
    _players_root(cache)
    platform_paths.private_mkdir(pdir)
    art_cache = ArtCache(pdir / "art", shared=ArtCache(cache / "art"), trusted_only=True, cancel=cancel)
    reqs = []
    for c in cards:
        p, u = art_source(rawrec[c.id])
        reqs.append(ArtRequest(c.id, lang, p, u, c.image_masked))
    apl, cb = art_progress(f"{tag} art", len(reqs))
    try:
        art_paths = art_cache.prefetch(reqs, cb)
    except ArtCancelled:
        raise PlayerImportError("stopped (helper shutting down)", E_STOPPED) from None
    finally:
        apl.close()
    check_cancel()

    # 6. placement (collection.json for Magic is written with the payload, after success, and
    # keeps every card; the sheets are art-only unless include_no_art)
    pool, _left = art_pool(cards, art_paths, opts.include_no_art, lambda m: log(f"{tag} {m.strip()}"))
    platform_paths.private_mkdir(pdir / "sheets")
    manifest = Manifest.load(pdir / "manifest.json")
    old_urls = [s.get("url") for s in manifest.sheets if isinstance(s, dict) and s.get("url")]
    tokens = {c.id: card_token(c, art_digest(art_paths.get(c.id))) for c in pool}
    notes = plan_sheets(manifest, [c.id for c in pool], tokens, render.RENDER_VERSION, lang, rebuild=False)
    for n in notes:
        log(f"{tag} note: {n}")
    refresh_card_index(manifest, by_id)
    manifest.save()
    platform_paths.chmod_private(manifest.path)
    sheets = manifest.sheets

    # 7. render + upload
    def have(s) -> bool:
        return bool(s.get("url")) if opts.upload else (pdir / s["file"]).is_file()

    todo = [s for s in sheets if not have(s)]
    total_cards = sum(len(s["cards"]) for s in sheets)
    done_sheets = len(sheets) - len(todo)
    done_cards = sum(len(s["cards"]) for s in sheets if have(s))
    label = (f"{tag} rendering + uploading to TTS cloud" if opts.upload
             else f"{tag} rendering (local test, no upload)")
    spl = ProgressLine(label, len(sheets), "sheets")
    spl.update(done_sheets, f"{done_cards:,}/{total_cards:,} cards")
    res = BuildResult()
    uploaded = 0
    index = None
    half_sent = len(todo) < 6
    staging = platform_paths.private_mkdir(pdir / "upload")
    try:
        if todo and opts.upload:
            try:
                tts.ensure_cloud_folder(opts.cloud_folder)
            except (WGTTSError, OSError) as e:
                raise PlayerImportError(f"cloud folder: {e}", E_UPLOAD.format(short=_upload_short(e))) from None
            index = _cloud_index_or_none(tts, opts.cloud_folder, lambda m: log(f"{tag} {m.strip()}"))
        for k, s in enumerate(todo, 1):
            check_cancel()
            out = pdir / s["file"]
            if not out.is_file():
                render_sheet(render, s, by_id, art_paths, out, res)
                platform_paths.chmod_private(out)
            if opts.upload:
                cname = f"{opts.name_prefix}wgp_{s['hash'][:16]}.jpg"
                try:
                    s["url"], was = upload_file(tts, out, cname, opts.cloud_folder, staging, index)
                except (WGTTSError, OSError) as e:
                    raise PlayerImportError(f"upload failed: {e}",
                                            E_UPLOAD.format(short=_upload_short(e))) from None
                uploaded += was
                manifest.save()
                platform_paths.chmod_private(manifest.path)     # (the atomic save recreates the file)
                out.unlink(missing_ok=True)
            done_sheets += 1
            done_cards += len(s["cards"])
            spl.update(done_sheets, f"{done_cards:,}/{total_cards:,} cards")
            if not half_sent and k * 2 >= len(todo):
                half_sent = True
                _safe_notify(notify, M_HALF.format(done=done_sheets, total=len(sheets)), log)
    finally:
        spl.close()
    for n in res.notes:
        log(f"{tag} note: {n}")
    # tidy sheet files: keep only this collection's sheets that still need their local file
    keep = {Path(s["file"]).name for s in sheets if not (opts.upload and s.get("url"))}
    for f in (pdir / "sheets").glob("*"):
        if f.name not in keep:
            f.unlink(missing_ok=True)

    # 8. payload + registry (only now: a failed import leaves the previous state)
    def url_of(s) -> str:
        if opts.upload:
            return s["url"]
        return (pdir / s["file"]).resolve().as_uri()

    baked = [{"url": url_of(s), "w": SHEET_COLS, "h": SHEET_ROWS,
              "cards": [baked_card(by_id[cid]) for cid in s["cards"]]} for s in sheets]
    built = datetime.now().strftime("%Y-%m-%d %H:%M")
    text = make_payload(sid, name, lang, built, baked)
    write_collection_cache(cache, lang, cards, rawrec, art_paths, path=pdir / "collection.json")
    _write_private(pdir / "payload.json", text)
    phash = json.loads(text)["hash"]
    entry = {"name": name, "lang": lang, "count": len(pool), "total": len(cards), "sheets": len(sheets), "hash": phash,
             "built": built, "imported": datetime.now().isoformat(timespec="seconds"),
             "cloud_folder": opts.cloud_folder if opts.upload else "file"}
    reg = Registry.load(cache)
    reg.set(sid, entry)
    # (the previous sheets' URLs too: cards skinned with them stay restorable after a repack)
    reg.add_urls([u for u in old_urls if isinstance(u, str) and u.startswith("http")]
                 + [b["url"] for b in baked if opts.upload])
    reg.save()

    # 9. push to every multiplayer Skinner on the table
    from .mtg.pipeline import SkinnerLink
    guids = _mp_guids(tts, opts)
    if req.skinner and req.skinner not in guids and (not opts.only_skinner or req.skinner == opts.only_skinner):
        guids.insert(0, req.skinner)
    if not guids:
        log(f"{tag} no multiplayer Skinner on the table; the collection is saved and is attached when one appears")
    for g in guids:
        link = SkinnerLink(tts, g)
        cpl = ProgressLine(f"{tag} sending to the Skinner", 0, "chunks")
        try:
            push_player(link, sid, text, lambda d, t: cpl.update(d, total=t))
        except WGTTSError as e:
            if g == req.skinner:
                raise PlayerImportError(f"could not load the collection into the Skinner: {e}", E_INTERNAL) from None
            log(f"{tag} could not send the collection to Skinner {g}: {e}")
            continue
        finally:
            cpl.close()
        _send_known(link, reg.url_history, log)

    reused = len(sheets) - uploaded
    log(f"{tag} imported {len(pool):,} cards" + (f" ({len(cards) - len(pool):,} without art left out)"
                                                  if len(pool) < len(cards) else "")
        + f": {len(sheets)} sheet{'s' if len(sheets) != 1 else ''} "
        + (f"({uploaded} uploaded, {reused} already in the cloud)" if opts.upload else "(local test, not uploaded)")
        + f" in {fmt_duration(time.monotonic() - t0)}")
    return entry


def _safe_notify(notify, text: str, log) -> None:
    if notify is None:
        return
    try:
        notify(text)
    except Exception as e:  # noqa: BLE001 - a milestone message must never fail the import
        log(f"  (could not message the player: {e.__class__.__name__})")


# ---------------------------------------------------------------- background worker
class BackgroundWorker:
    """One thread, FIFO jobs: imports and re-attaches. Uses the same (locked) tts proxy as the
    watch loop, so every CLI call stays serialised."""

    def __init__(self, tts, opts: PlayerOptions, log=plog, errlog: Path | None = None):
        self.tts = tts
        self.opts = opts
        self.log = log
        self.errlog = errlog or Path(opts.cache_dir) / "mtg" / "watch_errors.log"
        self._q: queue.Queue = queue.Queue()
        self._lock = threading.Lock()
        self._pending: list[dict] = []          # import requests not finished
        self._attach_pending = False
        self.cancel = threading.Event()
        self.done_imports = 0
        self.attaches = 0
        self._t = threading.Thread(target=self._run, name="wg-players", daemon=True)
        self._t.start()

    # -- submit
    def submit_import(self, q: dict, skinner: str) -> None:
        q = {k: v for k, v in q.items() if k != "passphrase"}   # never kept (never sent anyway)
        q["skinner"] = skinner
        with self._lock:
            if any(p.get("id") == q.get("id") and p.get("skinner") == skinner for p in self._pending):
                return
            self._pending.append(q)
        self._q.put(("import", q))

    def submit_attach(self, guids: list[str]) -> None:
        with self._lock:
            if self._attach_pending:
                return
            self._attach_pending = True
        self._q.put(("attach", list(guids)))

    def pending(self) -> list[dict]:
        with self._lock:
            return list(self._pending)

    def idle(self) -> bool:
        with self._lock:
            return not self._pending and not self._attach_pending and self._q.empty()

    def stop(self, timeout: float = 0.0) -> None:
        self.cancel.set()
        self._q.put(None)
        if timeout:
            self._t.join(timeout)

    # -- thread
    def _run(self) -> None:
        while True:
            job = self._q.get()
            if job is None:
                return
            kind, arg = job
            if kind == "attach":
                with self._lock:
                    self._attach_pending = False
                if self.cancel.is_set():
                    continue
                try:
                    attach_all(self.tts, self.opts, arg, self.log)
                    self.attaches += 1
                except Exception as e:  # noqa: BLE001 - keep the worker alive
                    self.log(f"  (re-attaching saved players failed: {e.__class__.__name__}: {e})")
                continue
            try:
                if not self.cancel.is_set():
                    self._import(arg)
            finally:
                with self._lock:
                    self._pending = [p for p in self._pending if p is not arg]

    def _import(self, q: dict) -> None:
        from .mtg.pipeline import SkinnerLink
        req_id = q.get("id")
        skinner = str(q.get("skinner") or "")
        link = SkinnerLink(self.tts, skinner or None)
        name = safe_name(q.get("steam_name")) or "Player"
        try:
            r = link.take_import(req_id)
        except Exception as e:  # noqa: BLE001
            # (the Skinner may already have handed the passphrase out and marked the import as
            # taken: end it there, so the player isn't blocked and gets a message)
            self.log(f"[{name}] import request could not be read: {e.__class__.__name__}")
            self._report(link, req_id, False, E_INTERNAL, name)
            return
        if not r.get("ok"):
            self.log(f"[{name}] import request {req_id} expired before the helper got to it")
            return
        req = ImportRequest(req_id=str(req_id), skinner=skinner, color=str(r.get("color") or q.get("color") or ""),
                            steam_id=str(r.get("steam_id") or q.get("steam_id") or ""),
                            steam_name=str(r.get("steam_name") or q.get("steam_name") or ""),
                            url=str(r.get("url") or q.get("url") or ""),
                            passphrase=str(r.get("passphrase") or ""))
        r.clear()
        del r
        name = safe_name(req.steam_name) or "Player"

        def notify(text):
            link.notify(text, steam_id=req.steam_id, color=req.color)

        ok, text = False, E_INTERNAL
        try:
            entry = import_player(self.tts, req, self.opts, notify, self.log, self.cancel)
            count = int(entry.get("count") or 0)
            left = max(0, int(entry.get("total") or count) - count)
            ok, text = True, M_DONE.format(count=count, noart=M_NOART.format(left=left) if left else "")
            self.done_imports += 1
        except PlayerImportError as e:
            self.log(f"[{name}] import failed: {e.terminal}")
            text = e.player_text
        except Exception as e:  # noqa: BLE001 - details go to the error log (no locals, no secrets)
            self.log(f"[{name}] import failed: unexpected {e.__class__.__name__} (details in {self.errlog})")
            try:
                self.errlog.parent.mkdir(parents=True, exist_ok=True)
                with open(self.errlog, "a", encoding="utf-8") as f:
                    f.write(f"--- {datetime.now().isoformat()} import {req_id}\n{traceback.format_exc()}\n")
            except OSError:
                pass
        finally:
            req.passphrase = ""
        if self.cancel.is_set() and not ok:
            return              # the watch loop already told the player (E-stopped) while stopping
        self._report(link, req_id, ok, text, name)

    def _report(self, link, req_id, ok: bool, text: str, name: str) -> None:
        """wgApiImportDone, retried once (it also ends the import on the Skinner)."""
        for attempt in (1, 2):
            try:
                link.import_done(req_id, ok, text)
                return
            except Exception as e:  # noqa: BLE001
                if attempt == 2 or self.cancel.is_set():
                    self.log(f"[{name}] (could not report back to the game: {e.__class__.__name__})")
                    return
                time.sleep(1.0)
