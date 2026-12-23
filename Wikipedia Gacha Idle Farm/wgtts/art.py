"""Download and cache card art.

Source order: https://wikigacha.com/wiki_images_{lang}/{image_path} (jp: /wiki_images/),
then the record's image_url (a Wikimedia thumbnail). Masked images are never downloaded.

Cache: CACHE_DIR/art/<lang>/<id>.<ext>; a miss is remembered as <id>.none (JSON) so the
same dead link isn't fetched again (network errors are not remembered, they retry next run).
"""

from __future__ import annotations

import http.client
import io
import json
import random
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import warnings
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from dataclasses import dataclass
from pathlib import Path

from . import CACHE_DIR, USER_AGENT, platform_paths

SITE = "https://wikigacha.com"
MAX_BYTES = 25 * 1024 * 1024
MAX_SIDE = 1400           # downscale big art on load (the art box is < 600 px)
EXTS = {"image/jpeg": "jpg", "image/png": "png", "image/webp": "webp", "image/gif": "gif",
        "image/avif": "avif", "image/svg+xml": None}
PATIENCE_PER_TODO = 0.25  # seconds added to `patience` per picture to fetch...
PATIENCE_PER_IMAGE = 3.0  # ...and per picture that arrives
NEG_TTL = 30 * 86400      # re-try remembered misses after 30 days
_IMG_EXTS = ("jpg", "png", "webp", "gif", "avif", "bmp", "tif")


@dataclass(frozen=True)
class ArtRequest:
    id: int
    lang: str
    image_path: str = ""
    image_url: str = ""
    masked: bool = False


def candidate_urls(lang: str, image_path: str, image_url: str) -> list[str]:
    urls = []
    p = (image_path or "").strip()
    if p and p.lower() not in ("none", "error", "null"):
        if p.startswith(("http://", "https://")):
            urls.append(p)
        elif p.startswith("/"):
            urls.append(SITE + p)
        else:
            base = "/wiki_images" if lang == "jp" else f"/wiki_images_{lang}"
            urls.append(f"{SITE}{base}/{urllib.parse.quote(p, safe='/')}")
    u = (image_url or "").strip()
    if u.startswith(("http://", "https://")) and u not in urls:
        urls.append(u)
    return urls


class ArtCancelled(Exception):
    """prefetch() stopped because the `cancel` event was set."""


# Art hosts a backup from ANOTHER person (multiplayer import) may make the host's computer
# fetch: the site and the Wikimedia image hosts it links to. Anything else (the host's own
# network, loopback, any other site) is refused, also as a redirect target.
TRUSTED_ART_HOSTS = ("wikigacha.com", "wikimedia.org", "wikipedia.org")


def trusted_art_url(url: str) -> bool:
    try:
        parts = urllib.parse.urlsplit(url)
        port = parts.port
    except ValueError:
        return False
    scheme = parts.scheme.lower()
    host = (parts.hostname or "").lower().rstrip(".")
    if scheme not in ("http", "https") or "@" in parts.netloc:
        return False
    if port is not None and port != (443 if scheme == "https" else 80):
        return False
    return any(host == h or host.endswith("." + h) for h in TRUSTED_ART_HOSTS)


class _TrustedRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        target = urllib.parse.urljoin(req.full_url, newurl)
        if not trusted_art_url(target):
            raise urllib.error.HTTPError(target, 403, "redirect to an untrusted host", headers, fp)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


class ArtCache:
    """root: where new art is written. shared (optional): another ArtCache that is only READ
    (a player's import reuses the host's art when the source matches, but never overwrites it).
    trusted_only: only fetch from TRUSTED_ART_HOSTS (backups from other people).
    cancel (optional): an Event that stops downloads like Ctrl+C does (the helper stopping).
    patience (optional, seconds): prefetch() gives up on pictures that keep failing after about this
    long. The more there are to fetch and the more arrive, the longer it goes on, so a big first
    download isn't cut short. `skipped` counts what it left for the next run."""

    def __init__(self, root: Path | None = None, concurrency: int = 4, timeout: float = 30, retries: int = 3,
                 shared: "ArtCache | None" = None, trusted_only: bool = False,
                 cancel: threading.Event | None = None, patience: float | None = None):
        self.root = Path(root) if root else CACHE_DIR / "art"
        self.concurrency = max(1, min(4, concurrency))
        self.timeout = timeout
        self.retries = retries
        self.shared = shared
        self.trusted_only = trusted_only
        self._cancel = cancel
        self.patience = patience
        self.skipped = 0
        self._stop = threading.Event()      # set on Ctrl+C: running fetches give up quickly
        self._opener = urllib.request.build_opener(_TrustedRedirect) if trusted_only else None

    def _stopped(self) -> bool:
        return self._stop.is_set() or (self._cancel is not None and self._cancel.is_set())

    def _sleep(self, seconds: float) -> bool:
        """Wait up to `seconds`; True if stopped meanwhile."""
        end = time.monotonic() + seconds
        while True:
            if self._stopped():
                return True
            left = end - time.monotonic()
            if left <= 0:
                return False
            self._stop.wait(min(0.25, left))

    def urls_for(self, lang: str, image_path: str, image_url: str) -> list[str]:
        urls = candidate_urls(lang, image_path, image_url)
        if self.trusted_only:
            urls = [u for u in urls if trusted_art_url(u)]
        return urls

    # -- paths
    def _dir(self, lang: str) -> Path:
        return self.root / lang

    def cached_path(self, lang: str, cid: int, src: list | None = None) -> Path | None:
        """The cached image, or None. With src=[image_path, image_url], an image cached
        from a different source (the backup now points at new art) doesn't count."""
        if self.shared is not None and src is not None:
            hit = self.shared.cached_path(lang, cid, src)
            if hit is not None:
                return hit
        d = self._dir(lang)
        for ext in _IMG_EXTS:
            f = d / f"{cid}.{ext}"
            if f.is_file() and f.stat().st_size > 0:
                if src is not None:
                    try:
                        old = json.loads((d / f"{cid}.src").read_text(encoding="utf-8"))
                    except (OSError, ValueError):
                        old = None          # cached before sources were recorded: keep it
                    if old is not None and old != list(src):
                        return None
                return f
        return None

    def _neg_path(self, lang: str, cid: int) -> Path:
        return self._dir(lang) / f"{cid}.none"

    def is_negative(self, req: ArtRequest) -> bool:
        f = self._neg_path(req.lang, req.id)
        if not f.is_file():
            return False
        try:
            info = json.loads(f.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return False
        # a different source (backup refreshed with a new image) invalidates the miss
        if info.get("src") != [req.image_path, req.image_url]:
            return False
        return time.time() - float(info.get("t", 0)) < NEG_TTL

    def _remember_miss(self, req: ArtRequest, reason: str) -> None:
        f = self._neg_path(req.lang, req.id)
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(json.dumps({"t": time.time(), "reason": reason, "src": [req.image_path, req.image_url]}),
                     encoding="utf-8")

    # -- network
    def _get(self, url: str) -> tuple[bytes, str] | None:
        """Bytes + content type; None for a permanent miss (4xx). Raises OSError on
        repeated transient failure."""
        last = None
        for attempt in range(self.retries + 1):
            if self._stopped():
                raise OSError(f"{url}: interrupted")
            if attempt:
                if self._sleep(min(20.0, 1.5 * 2 ** (attempt - 1)) + random.random()):
                    raise OSError(f"{url}: interrupted")
            if self.trusted_only and not trusted_art_url(url):
                return None
            req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Accept": "image/*,*/*;q=0.5"})
            try:
                opener = self._opener.open if self._opener is not None else urllib.request.urlopen
                with opener(req, timeout=self.timeout) as r:
                    ctype = (r.headers.get("Content-Type") or "").split(";")[0].strip().lower()
                    data = r.read(MAX_BYTES + 1)
                    if len(data) > MAX_BYTES:
                        return None
                    return data, ctype
            except urllib.error.HTTPError as e:
                if e.code in (429,) or e.code >= 500:
                    last = e
                    ra = e.headers.get("Retry-After") if e.headers else None
                    if ra and ra.isdigit():
                        self._sleep(min(int(ra), 30))
                    continue
                return None
            except (urllib.error.URLError, TimeoutError, ConnectionError, OSError, http.client.HTTPException) as e:
                last = e
        raise OSError(f"{url}: {last}")

    def fetch(self, req: ArtRequest) -> Path | None:
        """Ensure the art for one card is cached; return its path or None."""
        if req.masked:
            return None
        src = [req.image_path, req.image_url]
        hit = self.cached_path(req.lang, req.id, src)
        if hit:
            return hit
        urls = self.urls_for(req.lang, req.image_path, req.image_url)
        if not urls:
            return None
        if self.is_negative(req):
            return None
        transient = None
        for url in urls:
            try:
                got = self._get(url)
            except OSError as e:
                transient = e
                continue
            if not got:
                continue
            data, ctype = got
            ext = _sniff(data) or EXTS.get(ctype)
            if not ext:
                continue
            if not _decodable(data):
                continue
            d = self._dir(req.lang)
            d.mkdir(parents=True, exist_ok=True)
            for ext2 in _IMG_EXTS:            # drop art cached from an older source
                if ext2 != ext:
                    (d / f"{req.id}.{ext2}").unlink(missing_ok=True)
            out = d / f"{req.id}.{ext}"
            tmp = out.with_suffix(out.suffix + ".part")
            tmp.write_bytes(data)
            platform_paths.replace_with_retry(tmp, out)
            (d / f"{req.id}.src").write_text(json.dumps(src), encoding="utf-8")
            neg = self._neg_path(req.lang, req.id)
            if neg.exists():
                neg.unlink(missing_ok=True)
            return out
        if transient is None:   # every source answered "no image"
            self._remember_miss(req, "not found / not an image")
        return None

    def prefetch(self, reqs: list[ArtRequest], progress=None) -> dict[int, Path | None]:
        """Fetch many (<= 4 at a time). progress(done, total, failed) is called as they finish."""
        self.skipped = 0
        out: dict[int, Path | None] = {}
        todo = []
        for r in reqs:
            if r.masked:
                out[r.id] = None
            elif (p := self.cached_path(r.lang, r.id, [r.image_path, r.image_url])):
                out[r.id] = p
            elif not self.urls_for(r.lang, r.image_path, r.image_url):
                out[r.id] = None
            else:
                todo.append(r)
        if not todo:
            return out
        done = failed = 0
        self._stop.clear()
        ex = ThreadPoolExecutor(max_workers=self.concurrency)
        futs = {ex.submit(self.fetch, r): r for r in todo}
        waiting = set(futs)
        end = None if self.patience is None else time.monotonic() + self.patience + PATIENCE_PER_TODO * len(todo)
        try:
            while waiting:
                left = None if end is None else end - time.monotonic()
                if left is not None and left <= 0:
                    # running downloads stop by themselves; one that still arrives is cached for next time
                    self._stop.set()
                    ex.shutdown(wait=False, cancel_futures=True)
                    self.skipped = len(waiting)
                    for f in waiting:
                        out[futs[f].id] = None
                    return out
                ready, waiting = wait(waiting, timeout=left, return_when=FIRST_COMPLETED)
                for f in ready:
                    r = futs[f]
                    try:
                        out[r.id] = f.result()
                    except Exception:  # never let one image kill the build
                        out[r.id] = None
                    done += 1
                    if out[r.id] is not None and end is not None:
                        end += PATIENCE_PER_IMAGE
                    failed += out[r.id] is None and bool(self.urls_for(r.lang, r.image_path, r.image_url))
                    if progress:
                        progress(done, len(todo), failed)
                if self._cancel is not None and self._cancel.is_set():
                    raise ArtCancelled("stopped")    # the helper is stopping: same fast exit as Ctrl+C
        except BaseException:
            # Ctrl+C: don't wait for running downloads to finish their retries
            self._stop.set()
            ex.shutdown(wait=False, cancel_futures=True)
            raise
        ex.shutdown(wait=True)
        return out


def _sniff(data: bytes) -> str | None:
    if data[:3] == b"\xff\xd8\xff":
        return "jpg"
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return "png"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "webp"
    if data[:6] in (b"GIF87a", b"GIF89a"):
        return "gif"
    if data[4:12] in (b"ftypavif", b"ftypavis", b"ftypmif1", b"ftypheic"):
        return "avif"
    if data[:2] == b"BM":
        return "bmp"
    if data[:4] in (b"II*\x00", b"MM\x00*"):
        return "tif"
    return None


def _decodable(data: bytes) -> bool:
    from PIL import Image
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            with Image.open(io.BytesIO(data)) as im:
                im.verify()
            # verify() barely checks JPEGs: really decode (a small draft) so a truncated
            # download is rejected instead of cached forever
            with Image.open(io.BytesIO(data)) as im:
                im.draft("RGB", (256, 256))
                im.load()
        return True
    except Exception:
        return False


def load_rgb(path: Path | None, max_side: int = MAX_SIDE):
    """Open cached art as an RGB PIL image (alpha flattened on white, CMYK/palette/16-bit
    converted, EXIF rotation applied, first frame of animations). None if unusable."""
    if not path:
        return None
    from PIL import Image, ImageOps
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            im = Image.open(path)
            im.seek(0)
            im.draft("RGB", (max_side, max_side))
            im.load()
            try:
                im = ImageOps.exif_transpose(im)
            except Exception:
                pass
            if im.mode in ("I;16", "I;16B", "I;16L", "I"):
                im = im.point(lambda v: v * (1 / 256)).convert("L")
            elif im.mode == "F":
                im = im.convert("L")
            if im.mode == "P":
                im = im.convert("RGBA")
            if im.mode in ("RGBA", "LA", "PA") or (im.mode == "RGB" and "transparency" in im.info):
                im = im.convert("RGBA")
                bg = Image.new("RGB", im.size, (255, 255, 255))
                bg.paste(im, mask=im.getchannel("A"))
                im = bg
            elif im.mode != "RGB":
                im = im.convert("RGB")
            if max(im.size) > max_side:
                im.thumbnail((max_side, max_side), Image.LANCZOS)
            if im.width < 2 or im.height < 2:
                return None
            return im
    except Exception:
        return None


def get_art(req: ArtRequest, cache: ArtCache | None = None):
    """Convenience: download (if needed) and return a PIL RGB image or None."""
    cache = cache or ArtCache()
    return load_rgb(cache.fetch(req))
