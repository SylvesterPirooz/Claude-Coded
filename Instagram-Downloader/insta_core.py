"""
Instagram side of the downloader: logging in, listing posts, saving files.

No window code in here. Everything that can block is meant to run in a background thread
and takes a threading.Event that aborts it.
"""

import configparser
import json
import os
import pickle
import random
import re
import tempfile
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone
from urllib.parse import urljoin, urlparse

import instaloader
import requests
from instaloader.exceptions import (
    AbortDownloadException, BadCredentialsException, BadResponseException, InstaloaderException,
    LoginException, LoginRequiredException, PostChangedException,
    PrivateProfileNotFollowedException, ProfileNotExistsException,
    QueryReturnedBadRequestException, QueryReturnedNotFoundException,
    TwoFactorAuthRequiredException,
)
from instaloader.instaloader import get_default_session_filename
from instaloader.instaloadercontext import copy_session

IMAGE_EXTS = ("jpg", "jpeg", "webp", "png", "gif", "heic", "avif")
VIDEO_EXTS = ("mp4", "mov", "webm", "m4v")
FOLLOWING_PAGE = 12         # accounts asked for at a time, as many as Instagram's website does
DOWNLOAD_TRIES = 3
CHECK_PAUSE = 4, 9          # s between accounts when checking for new posts
CAPTION_MAX = 100           # letters of a caption used as a folder name
USERNAME_RE = re.compile(r"[A-Za-z0-9._]{1,30}")
SESSION_PREFIX = "session-"


class InstaError(Exception):
    """Something to show the user as is."""


class Refused(InstaError):
    """Instagram is turning this account away for now, so asking for more won't help."""


class LoginNeeded(Refused):
    """The saved login is missing or no longer accepted."""


class RateLimited(Refused):
    def __init__(self):
        super().__init__("Instagram says there were too many requests. Wait a while "
                         "(30 minutes is usually enough) before trying again.")


class CheckpointNeeded(InstaError):
    """Instagram wants the user to confirm the login in a browser."""

    def __init__(self, url):
        super().__init__("Instagram wants you to confirm this login in a browser first.")
        self.url = url


class Cancelled(Exception):
    """The user pressed Stop."""


# ---------- posts ----------

@dataclass(frozen=True)
class Media:
    """One picture or video. A post with several slides becomes several of these."""
    shortcode: str
    index: int              # slide number, from 1
    count: int              # slides in the post
    in_album: bool          # file name gets a _1, _2, ... ending, like Instaloader's
    taken: int              # when it was posted (UTC timestamp)
    is_video: bool
    file_url: str
    preview_url: str
    thumb_url: str
    caption: str = ""
    owner: str = ""

    @property
    def key(self):
        return (self.shortcode, self.index)

    @property
    def link(self):
        link = f"https://www.instagram.com/p/{self.shortcode}/"
        return f"{link}?img_index={self.index}" if self.count > 1 else link

    @property
    def local_time(self):
        return datetime.fromtimestamp(self.taken)

    @property
    def stem(self):
        """File name without extension, the same as Instaloader uses."""
        return f"{self.date_name}_{self.index}" if self.in_album else self.date_name

    @property
    def date_name(self):
        return datetime.fromtimestamp(self.taken, timezone.utc).strftime("%Y-%m-%d_%H-%M-%S_UTC")

    @property
    def folder_name(self):
        """What a post with several slides calls its folder: its caption, or the date without one.

        Also works on drives and phones that don't take every character Linux does."""
        text = self.caption.encode("utf-8", "ignore").decode()     # drops halves of characters
        text = " ".join(text.split())
        text = "".join("-" if c in "/\\:" else "" if c in '*?"<>|' or ord(c) < 32 or ord(c) == 127
                       else c for c in text)
        text = " ".join(text.split())
        if len(text) > CAPTION_MAX:
            cut = text[:CAPTION_MAX + 1]
            text = cut.rsplit(" ", 1)[0] if " " in cut[CAPTION_MAX // 2:] else cut[:-1]
        text = text.encode()[:180].decode("utf-8", "ignore")       # disks count bytes, up to 255
        return text.strip(" .") or self.date_name


def _pick_images(item):
    """(full, preview, thumb) URLs from the sizes Instagram offers, or None."""
    sizes = [c for c in (item.get("image_versions2") or {}).get("candidates") or [] if c.get("url")]
    if not sizes:
        url = item.get("display_url")
        return (url, url, url) if url else None
    full = sizes[0]

    def ratio(c):
        return (c.get("width") or 0) / (c.get("height") or 1)
    # Some of the small sizes are square crops. Prefer ones showing the whole picture.
    whole = [c for c in sizes if abs(ratio(c) - ratio(full)) < 0.05] or [full]

    def at_least(width):
        big = [c for c in whole if (c.get("width") or 0) >= width]
        return (min(big, key=lambda c: c["width"]) if big
                else max(whole, key=lambda c: c.get("width") or 0))["url"]
    # Same cleanup as Instaloader: "se" asks for a recompressed copy.
    best = re.sub(r"([?&])se=\d+&?", r"\1", full["url"]).rstrip("&?")
    return best, at_least(640), at_least(300)


def _pick_video(item):
    versions = [v for v in item.get("video_versions") or [] if v.get("url")]
    if versions:
        return max(versions, key=lambda v: (v.get("width") or 0) * (v.get("height") or 0))["url"]
    return item.get("video_url")


def media_from_post(post):
    """Every picture and video in an instaloader Post, without any extra request."""
    node = post._node
    raw = node.get("iphone_struct") or node
    slides = raw.get("carousel_media") or []
    in_album = bool(slides) or node.get("__typename") == "GraphSidecar"
    if not slides and in_album:
        slides = [e["node"] for e in
                  (node.get("edge_sidecar_to_children") or {}).get("edges") or []]
    taken = int(raw.get("taken_at") or node.get("date") or node.get("taken_at_timestamp") or 0)
    caption = raw.get("caption")
    caption = (caption.get("text") if isinstance(caption, dict) else caption) or ""
    owner = ((raw.get("user") or {}).get("username")
             or (node.get("owner") or {}).get("username") or "").lower()

    items = slides or [raw]
    found = []
    for i, item in enumerate(items, 1):
        images = _pick_images(item)
        is_video = item.get("media_type") == 2 or bool(item.get("is_video"))
        video = _pick_video(item) if is_video else None
        file_url = video if is_video else (images and images[0])
        if not file_url:
            continue
        _, preview, thumb = images or (None, "", "")
        found.append(Media(post.shortcode, i, len(items), in_album, taken, is_video,
                           file_url, preview, thumb, caption, owner))
    return found


def parse_target(text):
    """Turn what was typed into ("profile", name) or ("post", shortcode)."""
    text = text.strip()
    if not text:
        raise InstaError("Enter a profile name, or paste a link to a profile or post.")
    if "/" in text or "instagram.com" in text.lower():
        url = urlparse(text if "://" in text else "https://" + text)
        host = (url.hostname or "").lower()
        if host != "instagram.com" and not host.endswith(".instagram.com"):
            raise InstaError("That isn't an Instagram link.")
        parts = [p for p in url.path.split("/") if p]
        for i, part in enumerate(parts[:-1]):
            # also matches /<name>/p/<code>/ and /share/p/... is handled below
            if part in ("p", "reel", "reels", "tv") and "share" not in parts[:i]:
                if re.fullmatch(r"[A-Za-z0-9_-]{5,}", parts[i + 1]):
                    return "post", parts[i + 1]
        if not parts or parts[0] in ("share", "stories", "explore", "accounts", "direct",
                                     "p", "reel", "reels", "tv"):
            raise InstaError("Only links to a profile or a single post work here.")
        text = parts[0]
    name = text.lstrip("@").strip()
    if not USERNAME_RE.fullmatch(name) or not name.strip("."):
        raise InstaError(f"\"{name}\" isn't a valid Instagram profile name.")
    return "profile", name.lower()


@dataclass(frozen=True)
class Followed:
    """An account the logged-in account follows."""
    username: str
    full_name: str = ""
    is_private: bool = False
    is_verified: bool = False
    pic_url: str = ""
    id: str = field(default="", compare=False)     # stays the same when the username changes

    @classmethod
    def from_json(cls, d):
        """From Instagram's reply or the saved list. None if there's no usable name."""
        if not isinstance(d, dict):
            return None
        name = str(d.get("username") or "").lower()
        if not USERNAME_RE.fullmatch(name):
            return None
        return cls(name, str(d.get("full_name") or ""), bool(d.get("is_private")),
                   bool(d.get("is_verified")),
                   str(d.get("pic_url") or d.get("profile_pic_url") or ""),
                   str(d.get("id") or d.get("pk") or ""))


# ---------- saved logins ----------

def session_dir():
    return os.path.dirname(get_default_session_filename("x"))


def saved_logins():
    """Usernames with a saved login, most recently used first."""
    try:
        names = [n for n in os.listdir(session_dir())
                 if n.startswith(SESSION_PREFIX)
                 and USERNAME_RE.fullmatch(n[len(SESSION_PREFIX):])]
    except OSError:
        return []
    names.sort(key=lambda n: -os.path.getmtime(os.path.join(session_dir(), n)))
    return [n[len(SESSION_PREFIX):] for n in names]


def forget_login(username):
    try:
        os.remove(get_default_session_filename(username))
    except FileNotFoundError:
        pass


# ---------- talking to Instagram ----------

class _Rates(instaloader.RateController):
    """Instaloader's own pacing, but Stop works while waiting and a 429 isn't retried."""

    def __init__(self, context, client):
        super().__init__(context)
        self.client = client

    def sleep(self, secs):
        if secs > 5:
            self.client.notify(f"Pausing {_duration(secs)} to stay within Instagram's limits…")
        self.client.pause(secs)

    def handle_429(self, query_type):
        raise RateLimited


def _duration(secs):
    return f"{round(secs)} s" if secs < 90 else f"{round(secs / 60)} min"


class Client:
    """One Instagram login. Only one request runs at a time."""

    def __init__(self, notify=None):
        self.notify = notify or (lambda msg: None)
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self.errors = []
        self.loader = instaloader.Instaloader(
            quiet=True, request_timeout=30.0, iphone_support=False,
            rate_controller=lambda ctx: _Rates(ctx, self))
        ctx = self.loader.context
        # The library's random pause between requests, but one that Stop can interrupt.
        ctx.do_sleep = lambda: self.pause(min(random.expovariate(0.6), 15.0))
        ctx.error = lambda msg, repeat_at_end=True: self.errors.append(str(msg))

    @property
    def username(self):
        return self.loader.context.username

    def pause(self, secs):
        if self._stop.wait(secs):
            raise Cancelled

    @contextmanager
    def _request(self, stop):
        """Run one step against Instagram, turning library errors into readable ones."""
        while not self._lock.acquire(timeout=0.2):
            if stop.is_set():
                raise Cancelled
        try:
            self._stop = stop
            if stop.is_set():
                raise Cancelled
            self.errors.clear()
            yield self.loader.context
        except (InstaError, Cancelled):
            raise
        except (InstaloaderException, AbortDownloadException,
                requests.RequestException) as e:
            raise explain(e) from e
        finally:
            self._lock.release()

    # ----- logging in -----
    @classmethod
    def from_saved(cls, username, stop, notify=None):
        """Load a saved login and ask Instagram whether it's still good.

        Returns (client, verified). Not verified means Instagram couldn't answer just now."""
        client = cls(notify)
        try:
            client.loader.load_session_from_file(username)
        except FileNotFoundError:
            raise LoginNeeded(f"There's no saved login for {username}.") from None
        except Exception:
            raise LoginNeeded(f"The saved login for {username} can't be read. "
                              "Log in again.") from None
        try:
            with client._request(stop) as ctx:
                name = ctx.test_login()
                problems = " ".join(client.errors)
        except RateLimited:
            return client, False
        if name:
            ctx.username = name
            if name != username:        # renamed, or saved under a phone number
                try:
                    client.save_login()
                    forget_login(username)
                except OSError:
                    pass
            return client, True
        # The library reports a logged-out page and a network failure in the same way.
        if problems and not _logged_out(problems):
            return client, False
        raise LoginNeeded(f"Instagram no longer accepts the saved login for {username}. "
                          "Log in again.")

    @classmethod
    def from_browser(cls, source, stop, notify=None):
        cookies = read_browser_cookies(source)
        client = cls(notify)
        client.loader.load_session("", {"csrftoken": "", **cookies})
        with client._request(stop) as ctx:
            name = ctx.test_login()
            if not name:
                if client.errors and not _logged_out(" ".join(client.errors)):
                    raise InstaError("Couldn't check the login with Instagram. "
                                     f"{client.errors[-1]}")
                raise LoginNeeded(f"The Instagram login in {source.label} has expired. Open "
                                  "instagram.com there, log in again, then retry.")
        ctx.username = name
        client._keep_login(stop)
        return client

    def login(self, username, password, stop):
        """Log in with a password. Returns False if a two-factor code is needed next."""
        with self._request(stop) as ctx:
            try:
                ctx.login(username, password)
            except TwoFactorAuthRequiredException:
                return False
            except BadCredentialsException:
                raise InstaError("Wrong password.") from None
            except LoginException as e:
                m = re.search(r"Point your browser to (\S+)", str(e))
                if m:
                    raise CheckpointNeeded(
                        urljoin("https://www.instagram.com/", m.group(1))) from None
                raise InstaError(str(e).removeprefix("Login error: ")) from None
            except (KeyError, ValueError):
                raise InstaError("Instagram refused the login without saying why. "
                                 "Using your browser's login usually works.") from None
        self._keep_login(stop)
        return True

    def two_factor(self, code, stop):
        with self._request(stop) as ctx:
            try:
                # If the code was accepted before but the step after it failed, don't resend it.
                if ctx.two_factor_auth_pending or not self.username:
                    ctx.two_factor_login(code)
            except BadCredentialsException as e:
                raise InstaError(str(e)) from None
            except (KeyError, ValueError):
                raise InstaError("Instagram didn't accept the code.") from None
        self._keep_login(stop)

    def _keep_login(self, stop):
        """Save a new login, under the account's real name if an email or number was typed."""
        typed = self.username
        is_name = bool(USERNAME_RE.fullmatch(typed))
        if not is_name or typed.isdigit():
            with self._request(stop) as ctx:
                name = ctx.test_login()
            if not name and not is_name:
                raise InstaError("Logged in, but Instagram didn't say what the account is "
                                 "called. Press Log in to try again, or use the username "
                                 "instead of an email.")
            ctx.username = name or typed
        if stop.is_set():
            raise Cancelled
        self.save_login()

    def take_login(self, other):
        """Continue with another client's login to the same account."""
        self.loader.context._session = other.loader.context._session

    def save_login(self):
        """Save the login cookie (never the password), readable only by this user."""
        path = get_default_session_filename(self.username)
        os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path), prefix=".tmp-")    # mode 0600
        try:
            with os.fdopen(fd, "wb") as f:
                pickle.dump(self.loader.context.save_session(), f)
            os.replace(tmp, path)
        except BaseException:
            os.unlink(tmp)
            raise

    # ----- listing -----
    def open(self, target, stop):
        """Start listing a profile or a single post. Returns a Listing."""
        kind, value = target
        with self._request(stop) as ctx:
            if kind == "post":
                try:
                    post = _full_post(ctx, value)
                except BadResponseException as e:
                    if "Fetching Post metadata failed" not in str(e):
                        raise
                    raise InstaError("That post doesn't exist, or your account "
                                     "can't see it.") from None
                media = media_from_post(post)
                return Listing(self, (media[0].owner if media else "") or value, iter([post]), 1)
            profile = _find_profile(ctx, value)
            posts = profile.get_posts()
            try:
                total = int(profile.mediacount)
            except Exception:
                total = None
            return Listing(self, value, posts, total)

    def following(self, stop, progress=None):
        """Every account this login follows, in the order Instagram gives them.

        progress(count) is called after each page."""
        progress = progress or (lambda n: None)
        with self._request(stop) as ctx:
            me = ctx.user_id
            if not me or not str(me).isdigit():
                # Logins made some other ways lack the cookie with the account number.
                if not self.username:
                    raise LoginNeeded("This login doesn't say which account it is. "
                                      "Log in again.")
                me = _find_profile(ctx, self.username).userid
        found, seen, max_id = [], set(), None

        def take(users):
            for d in users:
                f = Followed.from_json(d)
                if f and f.username not in seen:
                    seen.add(f.username)
                    found.append(f)
            progress(len(found))

        # Asked the way Instagram's website asks. Instagram's phone app address is the backup,
        # used only if the website's first page doesn't come back as data. (Instaloader's own
        # older way is not used: Instagram answers it with "feedback_required", its warning
        # that an account looks automated.)
        path, route = f"api/v1/friendships/{me}/following/", "website"
        while True:
            params = {"count": FOLLOWING_PAGE}
            if max_id:
                params["max_id"] = max_id
            self._wait_turn("other" if route == "website" else "iphone", stop)
            switch = False
            with self._request(stop) as ctx:
                try:
                    if route == "website":
                        data = _website_json(ctx, path, params, self.username)
                    else:
                        data = ctx.get_iphone_json(path, params)
                except (QueryReturnedNotFoundException, QueryReturnedBadRequestException,
                        instaloader.exceptions.ConnectionException) as e:
                    if found or route != "website" or not _wrong_reply(e):
                        raise
                    switch = True
            if stop.is_set():               # pressed while the page was on its way
                raise Cancelled
            if switch:
                route = "phone"
                continue
            users = data.get("users") if isinstance(data, dict) else None
            if not isinstance(users, list):
                raise InstaError("Instagram's reply had no list of accounts in it. Updating "
                                 "Instaloader may help." if not found else
                                 "Instagram stopped sending the list part way. Sync again later.")
            take(users)
            next_id = data.get("next_max_id")
            if (not users or not next_id or str(next_id) == str(max_id)
                    or data.get("has_more") is False):
                return found
            max_id = str(next_id)

    def post_count(self, account, stop):
        """How many posts a followed account has, or None if Instagram doesn't say."""
        with self._request(stop) as ctx:
            if account.id.isdigit():        # one request, the same one that opens a profile
                profile = instaloader.Profile(ctx, {"id": account.id,
                                                    "username": account.username})
            else:
                profile = _find_profile(ctx, account.username)
            try:
                return int(profile.mediacount)
            except (KeyError, TypeError, ValueError):
                return None

    def _wait_turn(self, query_type, stop):
        """Wait out Instagram's request limit before taking the client, so a long sync
        doesn't hold up loading and downloads while it waits. Stop ends the wait."""
        try:
            secs = self.loader.context._rate_controller.query_waittime(
                query_type, time.monotonic(), False)
        except Exception:
            return              # the library changed: its own wait inside the request still works
        if secs > 5:
            self.notify(f"Pausing {_duration(secs)} to stay within Instagram's limits…")
        if secs > 0 and stop.wait(secs):
            raise Cancelled

    def refresh(self, media, stop):
        """Download links expire after a while. Get a new one for the same picture."""
        with self._request(stop) as ctx:
            post = _full_post(ctx, media.shortcode)
            for fresh in media_from_post(post):
                if fresh.index == media.index:
                    return fresh
        raise InstaError("It's no longer on Instagram.")


def _website_json(ctx, path, params, username):
    """A request to www.instagram.com with the headers Instagram's website sends. Without them
    Instagram answers some addresses with its web page instead of data."""
    with copy_session(ctx._session, ctx.request_timeout) as session:
        session.headers.update({
            "X-CSRFToken": session.cookies.get_dict().get("csrftoken", ""),
            "X-IG-WWW-Claim": "0", "X-ASBD-ID": "129477", "Accept": "*/*",
            "Referer": f"https://www.instagram.com/{username or ''}/following/".replace(
                ".com//", ".com/"),
            "Sec-Fetch-Site": "same-origin", "Sec-Fetch-Mode": "cors", "Sec-Fetch-Dest": "empty",
        })
        return ctx.get_json(path, params, session=session)


def _wrong_reply(e):
    """True if an address answered with something other than data: a web page, or "not here"."""
    if isinstance(e, QueryReturnedNotFoundException):
        return True
    if isinstance(e, QueryReturnedBadRequestException):
        return not _throttled(str(e))
    return isinstance(e.__cause__, json.JSONDecodeError) or "Expecting value" in str(e)


def _find_profile(ctx, name):
    try:
        return instaloader.Profile.from_username(ctx, name)
    except AbortDownloadException as e:
        # The library looks profiles up as a visitor who isn't logged in. If Instagram sends
        # visitors to the login page, that says nothing about this login, so use it to search.
        if "login page" not in str(e):
            raise
    try:
        for found in instaloader.TopSearchResults(ctx, name).get_profiles():
            if found.username == name:
                return instaloader.Profile.from_id(ctx, found.userid)
    except (KeyError, TypeError, ValueError):
        pass
    raise InstaError(f"Instagram isn't showing {name}'s page to visitors right now, and a search "
                     "didn't find it. Your login is fine. Check the spelling or try again later.")


def _full_post(ctx, shortcode):
    post = instaloader.Post(ctx, {"shortcode": shortcode})
    try:
        post._node = post._full_metadata
    except PostChangedException:
        pass            # same post under another code; the library has filled it in already
    return post


def _missing(media):
    """How many of a post's files came without a link."""
    return media[0].count - len(media) if media else 1


class Listing:
    """Posts of one profile, read a bit at a time so loading can pause and continue."""

    def __init__(self, client, name, posts, total):
        self.client = client
        self.name = name            # also the folder name
        self.posts = posts
        self.total = total          # posts Instagram says there are, if known
        self.loaded = 0
        self.unreadable = 0         # posts in a shape we don't know
        self.missing = 0            # pictures or videos Instagram gave no link for
        self.finished = False
        self._pending = None        # a post being worked on when reading was interrupted

    def read(self, limit, stop, on_media):
        """Read up to `limit` more posts (None: all), calling on_media(list) for each."""
        done = 0
        while limit is None or done < limit:
            before = getattr(self.posts, "total_index", None)
            try:
                with self.client._request(stop) as ctx:
                    post = self._pending or next(self.posts, None)
                    self._pending = post
                    media = media_from_post(post) if post else []
                    if post and _missing(media):
                        # The profile page sometimes leaves links out; the post itself has them.
                        try:
                            media = media_from_post(_full_post(ctx, post.shortcode)) or media
                        except (InstaloaderException, KeyError, TypeError):
                            pass
                        self.missing += _missing(media)
                if post is None:
                    self.finished = True
                    return
            except (KeyError, TypeError, AssertionError, IndexError) as e:
                # One post in a shape we don't know shouldn't end the whole listing. If the
                # iterator didn't move on, it's the page itself that failed.
                if not self._pending and (before is None or self.posts.total_index == before):
                    raise InstaError("Instagram sent a reply this program doesn't understand. "
                                     f"Updating Instaloader may help. ({type(e).__name__}: {e})"
                                     ) from e
                self.unreadable += 1
                media = []
            self._pending = None
            done += 1
            self.loaded += 1
            on_media(media)
            if self._at_end():
                self.finished = True
                return

    def _at_end(self):
        """True if the library already knows there's nothing after the last post it gave."""
        try:
            data = self.posts._data
            return (self.posts._page_index >= len(data["edges"])
                    and not data["page_info"]["has_next_page"])
        except (AttributeError, KeyError, TypeError):
            return False


def _logged_out(text):
    return any(sign in text for sign in ("login page", "login_required", "require_login",
                                         "token fb_dtsg"))


def _throttled(text):
    """Instagram's "slow down" replies that don't come as a 429."""
    return "Please wait a few minutes" in text or "wait a few minutes before" in text


def explain(e):
    text = str(e)
    if isinstance(e, ProfileNotExistsException):
        return InstaError("That profile doesn't exist. Check the spelling.")
    if isinstance(e, PrivateProfileNotFollowedException):
        return InstaError("That profile is private and this account doesn't follow it.")
    if isinstance(e, LoginRequiredException):
        return LoginNeeded("Instagram logged this account out. Log in again.")
    # "Please wait" comes with require_login both when throttled and when logged out. Waiting
    # is the safe reading: a login that really ended shows up on the next try.
    if "429 Too Many Requests" in text or _throttled(text):
        return RateLimited()
    if _logged_out(text):
        return LoginNeeded("Instagram logged this account out. Log in again.")
    if "checkpoint_required" in text or "challenge_required" in text:
        return Refused("Instagram wants you to confirm it's you. Open instagram.com in your "
                       "browser, follow what it asks, then try again.")
    if "feedback_required" in text:
        return Refused("Instagram has temporarily limited this account. "
                       "Stop for today and try again tomorrow.")
    if isinstance(e, requests.ConnectionError) or "Max retries exceeded" in text:
        return InstaError("Couldn't reach Instagram. Check your internet connection.")
    return InstaError(text or type(e).__name__)


# ---------- logins from a browser ----------

@dataclass(frozen=True)
class BrowserProfile:
    browser: str            # browser_cookie3 function name
    label: str
    cookie_file: str


_CHROMIUM = [
    ("chrome", "Chrome", ["~/.config/google-chrome"]),
    ("chromium", "Chromium", ["~/.config/chromium", "~/snap/chromium/common/chromium"]),
    ("brave", "Brave", ["~/.config/BraveSoftware/Brave-Browser"]),
    ("edge", "Edge", ["~/.config/microsoft-edge"]),
    ("vivaldi", "Vivaldi", ["~/.config/vivaldi"]),
]
_FIREFOX = ["~/.mozilla/firefox", "~/snap/firefox/common/.mozilla/firefox",
            "~/.config/mozilla/firefox"]


def browser_profiles():
    """Browser profiles on this computer that have cookies. Doesn't open the cookies."""
    found = []
    for browser, title, roots in _CHROMIUM:
        for root in map(os.path.expanduser, roots):
            try:
                with open(os.path.join(root, "Local State"), encoding="utf-8") as f:
                    info = json.load(f)["profile"]["info_cache"]
            except (OSError, ValueError, KeyError, TypeError):
                info = {}
            try:
                folders = sorted(os.listdir(root))
            except OSError:
                continue
            for folder in folders:
                if folder != "Default" and not folder.startswith("Profile "):
                    continue
                for sub in ("Cookies", "Network/Cookies"):
                    path = os.path.join(root, folder, sub)
                    if os.path.isfile(path):
                        name = (info.get(folder) or {}).get("name") or folder
                        found.append(BrowserProfile(browser, f"{title} – {name}", path))
                        break
    for root in map(os.path.expanduser, _FIREFOX):
        ini = configparser.ConfigParser(interpolation=None)
        try:
            ini.read(os.path.join(root, "profiles.ini"), encoding="utf-8")
        except (configparser.Error, UnicodeDecodeError):
            continue
        for section in ini.sections():
            path = os.path.join(root, ini.get(section, "Path", fallback=""), "cookies.sqlite")
            if section.startswith("Profile") and os.path.isfile(path):
                name = ini.get(section, "Name", fallback="default")
                found.append(BrowserProfile("firefox", f"Firefox – {name}", path))
    return found


def read_browser_cookies(source):
    """Instagram's cookies, and only those, from one browser profile."""
    import browser_cookie3
    try:
        jar = getattr(browser_cookie3, source.browser)(
            cookie_file=source.cookie_file, domain_name="instagram.com")
        cookies = {c.name: c.value for c in jar
                   if c.domain.lstrip(".") == "instagram.com"
                   or c.domain.endswith(".instagram.com")}
    except Exception as e:
        raise InstaError(f"Couldn't read the login from {source.label}. If Ubuntu asked to "
                         f"unlock your keyring, try again and allow it.\n({e})") from e
    if not cookies.get("sessionid"):
        raise InstaError(f"You aren't logged in to Instagram in {source.label}. Log in there "
                         "first, or pick another browser profile.")
    return cookies


# ---------- the saved list of followed accounts ----------

def following_file(folder, username):
    return os.path.join(folder, f"following-{username}.json")


def _write_private(path, data):
    """Write JSON that only this user can read, in one step."""
    folder = os.path.dirname(path)
    os.makedirs(folder, mode=0o700, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=folder, prefix=".tmp-")             # mode 0600
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f)
        os.replace(tmp, path)
    except BaseException:
        os.unlink(tmp)
        raise


def save_following(path, accounts, when):
    """Keep the list for next time, readable only by this user."""
    _write_private(path, {"synced": when, "accounts": [a.__dict__ for a in accounts]})


def load_following(path):
    """(when it was synced, [Followed]), or (None, []) if there's no usable list."""
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        when = float(data["synced"])
        accounts = [a for a in map(Followed.from_json, data["accounts"]) if a]
    except (OSError, ValueError, KeyError, TypeError):
        return None, []
    return when, accounts


def forget_following(path):
    try:
        os.remove(path)
    except FileNotFoundError:
        pass


# ---------- new posts ----------

CHECKED_LATELY = 3600       # s; checking everyone skips accounts checked more recently


class PostCounts:
    """How many posts the followed accounts had when last opened here, and when last checked.
    The difference is what's new."""

    def __init__(self, entries=None):
        self.entries = entries or {}    # account number -> [posts when opened, posts now, when]

    @staticmethod
    def _key(account):
        return account.id or f"@{account.username}"

    def _entry(self, account):
        """Also finds what was noted before the account's number was known."""
        old = self.entries.pop(f"@{account.username}", None) if account.id else None
        if old:
            self.entries.setdefault(account.id, old)
        return self.entries.get(self._key(account))

    def new(self, account):
        entry = self._entry(account)
        return max(0, entry[1] - entry[0]) if entry else 0

    def checked(self, account, count, when):
        """Note how many posts there are now. True if it's the first time, when nothing can be
        called new yet."""
        entry = self._entry(account)
        if entry is None:
            self.entries[self._key(account)] = [count, count, when]
            return True
        entry[2] = when
        if count or not entry[1]:       # a sudden 0 is far more likely a glitch than the truth
            entry[0], entry[1] = min(entry[0], count), count    # fewer: some were deleted
        return False

    def opened(self, account, count, when):
        """Its posts were looked at. count: how many there are, or None if that's not known."""
        entry = self._entry(account)
        if entry is None:
            if count is not None:
                self.checked(account, count, when)
            return
        entry[0] = entry[1] = max(entry[1], count or 0)

    def due(self, accounts, now):
        """Those not checked lately, the longest ago first."""
        def when(account):
            entry = self._entry(account)
            return entry[2] if entry else 0
        return sorted((a for a in accounts if not 0 <= now - when(a) < CHECKED_LATELY), key=when)

    @classmethod
    def load(cls, path):
        """Starts over if the file is missing or damaged: the next check fills it again."""
        try:
            with open(path, encoding="utf-8") as f:
                return cls({str(k): [int(seen), int(now), float(when)]
                            for k, (seen, now, when) in json.load(f).items()})
        except (OSError, ValueError, TypeError, AttributeError):
            return cls()

    def save(self, path):
        _write_private(path, self.entries)


def posts_file(folder, username):
    return os.path.join(folder, f"posts-{username}.json")


# ---------- folders for the accounts you follow ----------

class Folder:
    """A folder in the Following list. The outermost one has no name and holds everything;
    accounts that aren't in any folder aren't written down.

    Accounts you no longer follow keep their place here, so an incomplete sync loses nothing
    and following someone again puts them back."""

    def __init__(self, name="", opened=True):
        self.name, self.opened = name, opened
        self.folders, self.accounts = [], set()

    def walk(self):
        """This folder and every folder inside it."""
        yield self
        for f in self.folders:
            yield from f.walk()

    def parent_of(self, folder):
        return next((f for f in self.walk() if any(s is folder for s in f.folders)), None)

    def path_to(self, folder):
        """The names from here down to that folder."""
        names = []
        while folder is not None and folder is not self:
            names.insert(0, folder.name)
            folder = self.parent_of(folder)
        return names

    def free_name(self, name, besides=None):
        """The name, with a number added if a folder in here already has it."""
        name = " ".join(name.split())[:60].strip() or "New folder"
        taken = {f.name.casefold() for f in self.folders if f is not besides}
        new, n = name, 2
        while new.casefold() in taken:
            new, n = f"{name} ({n})", n + 1
        return new

    # The rest is meant for the outermost folder.
    def add(self, name, into=None):
        into = into or self
        folder = Folder(into.free_name(name))
        into.folders.append(folder)
        return folder

    def rename(self, folder, name):
        folder.name = self.parent_of(folder).free_name(name, besides=folder)

    def put(self, usernames, into):
        """Move accounts into a folder. Into the outermost one: out of every folder."""
        usernames = set(usernames)
        for f in self.walk():
            f.accounts -= usernames
        if into is not self:
            into.accounts |= usernames

    def can_move(self, folder, into):
        return not any(f is into for f in folder.walk())

    def move(self, folder, into):
        old = self.parent_of(folder)
        if old is into or not self.can_move(folder, into):
            return
        old.folders = [f for f in old.folders if f is not folder]
        folder.name = into.free_name(folder.name)
        into.folders.append(folder)

    def remove(self, folder):
        """Take a folder away. What's in it moves up to where the folder was."""
        parent = self.parent_of(folder)
        parent.folders = [f for f in parent.folders if f is not folder]
        for f in folder.folders:
            f.name = parent.free_name(f.name)
            parent.folders.append(f)
        if parent is not self:
            parent.accounts |= folder.accounts

    def follow_renames(self, before, now):
        """Accounts that changed their username since the last sync stay in their folder.
        True if there were any in a folder."""
        old = {a.id: a.username for a in before if a.id}
        new = {old[a.id]: a.username for a in now
               if a.id in old and old[a.id] != a.username}
        if not any(f.accounts & new.keys() for f in self.walk()):
            return False
        self.put(set(new.values()) - new.keys(), self)      # names given up by someone else
        for f in self.walk():
            f.accounts = {new.get(n, n) for n in f.accounts}
        return True

    def to_json(self):
        return {"name": self.name, "open": self.opened, "accounts": sorted(self.accounts),
                "folders": [f.to_json() for f in self.folders]}

    @classmethod
    def from_json(cls, d, _seen=None):
        """Raises ValueError, KeyError, TypeError or AttributeError if it isn't a folder."""
        outermost, seen = _seen is None, set() if _seen is None else _seen
        folder = cls("" if outermost else " ".join(d["name"].split()), bool(d["open"]))
        if not outermost:
            for name in d["accounts"]:
                if USERNAME_RE.fullmatch(name) and name not in seen:
                    seen.add(name)
                    folder.accounts.add(name)
        for sub in d["folders"]:
            sub = cls.from_json(sub, seen)
            sub.name = folder.free_name(sub.name)
            folder.folders.append(sub)
        return folder


def disk_name(name):
    """The name of a folder in the Following list, as a folder on the disk."""
    name = "".join("-" if c == "/" or ord(c) < 32 else c for c in name).lstrip(". ")
    return name or "Folder"


def folders_file(folder, username):
    return os.path.join(folder, f"folders-{username}.json")


def save_folders(path, folders):
    _write_private(path, folders.to_json())


def load_folders(path):
    """(the outermost Folder, a problem to tell the user about or ""). An unreadable file is
    set aside rather than overwritten by the next change."""
    try:
        with open(path, encoding="utf-8") as f:
            return Folder.from_json(json.load(f)), ""
    except FileNotFoundError:
        return Folder(), ""
    except (OSError, ValueError, KeyError, TypeError, AttributeError, RecursionError):
        aside = path + ".damaged"
        try:
            os.replace(path, aside)
        except OSError:
            pass
        return Folder(), f"Couldn't read your folders, so they start empty. The old file: {aside}"


# ---------- saving files ----------

_OWNER = "user.instagram_post"       # file attribute noting which post a file came from


# a slide's file name: the date, its number, and sometimes the post it's from
SLIDE_RE = re.compile(r"(\d{4}-\d\d-\d\d_\d\d-\d\d-\d\d_UTC)_\d+(_[\w-]+)?")


class SavedFiles(dict):
    """{(name without extension, is_video): post or ""}, plus .paths: the same keys -> file."""

    def __init__(self):
        super().__init__()
        self.paths = {}


def saved_files(folder):
    """What's in the folder already, and which slides are in the folders inside it, whatever
    those are called. Extensions count in any case: .JPG, .jpeg, .MOV, ...

    The post is only known for files this program saved, not for Instaloader's own."""
    found = SavedFiles()
    try:
        names = sorted(os.listdir(folder))
    except OSError:
        return found
    for sub in list(names):
        try:
            names += [os.path.join(sub, n) for n in sorted(os.listdir(os.path.join(folder, sub)))
                      if SLIDE_RE.fullmatch(n.rpartition(".")[0])]
        except OSError:
            pass                                # a file, or a folder that can't be read
    for name in names:
        stem, _, ext = os.path.basename(name).rpartition(".")
        ext = ext.lower()
        if stem and (ext in IMAGE_EXTS or ext in VIDEO_EXTS):
            path = os.path.join(folder, name)
            if not os.path.isfile(path):
                continue
            try:
                owner = os.getxattr(path, _OWNER).decode()
            except (OSError, ValueError):
                owner = ""
            key = stem, ext in VIDEO_EXTS
            if key not in found or (owner and not found[key]):
                found[key] = owner
                found.paths[key] = path
    return found


_unfinished = set()


def remove_unfinished():
    """Called when quitting: delete half-downloaded files a stuck download left."""
    for part in list(_unfinished):
        try:
            os.unlink(part)
        except OSError:
            pass


def sniff(head):
    """The file type from a file's first bytes, whatever its name or the server says."""
    head = bytes(head[:64])
    if head.startswith(b"\xff\xd8\xff"):
        return "jpg"
    if head.startswith(b"\x89PNG\r\n\x1a\n"):
        return "png"
    if head[:6] in (b"GIF87a", b"GIF89a"):
        return "gif"
    if head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return "webp"
    if head[4:8] == b"ftyp" and len(head) >= 12:
        size = int.from_bytes(head[:4], "big")
        brands = head[8:max(16, min(size, len(head)))]
        brands = [brands[i:i + 4] for i in range(0, len(brands) - 3, 4) if i != 4]
        if b"avif" in brands or b"avis" in brands:
            return "avif"
        if brands[0] in (b"heic", b"heix", b"heim", b"heis", b"mif1", b"msf1", b"hevc"):
            return "heic"
        if brands[0] == b"qt  ":
            return "mov"
        if brands[0] in (b"M4V ", b"M4VH", b"M4VP"):
            return "m4v"
        return "mp4"
    if head.startswith(b"\x1aE\xdf\xa3"):
        return "webm"
    return None


def _extension(resp, url, is_video, head=b""):
    kind = resp.headers.get("Content-Type", "").split(";")[0].strip().lower()
    main, _, sub = kind.partition("/")
    found = sniff(head)
    if main in ("text", "application") and sub != "octet-stream" and not found:
        raise InstaError(f"Instagram sent {kind} instead of a file.")
    allowed = VIDEO_EXTS if is_video else IMAGE_EXTS
    if found in allowed:
        return found
    sub = {"jpeg": "jpg", "pjpeg": "jpg", "quicktime": "mov", "heif": "heic",
           "x-m4v": "m4v"}.get(sub, sub)
    if sub in allowed:
        return sub
    ext = os.path.splitext(urlparse(url).path)[1].lstrip(".").lower().replace("jpeg", "jpg")
    return ext if ext in allowed else allowed[0]


def media_kind(path_or_ext):
    """"video", "image" or "" for a file name or extension, in any letter case."""
    ext = path_or_ext.rpartition(".")[2].lower()
    return "video" if ext in VIDEO_EXTS else "image" if ext in IMAGE_EXTS else ""


def download(media, folder, stop, refresh=None, stem=None):
    """Save one picture or video into folder. Returns the path.

    The file only gets its real name once it's complete. `refresh(media)` is asked for a new
    link if the current one has expired."""
    stem = stem or media.stem
    url = media.file_url
    problem = None
    attempt = 0
    while attempt < DOWNLOAD_TRIES:
        if attempt and stop.wait(2 ** attempt):
            raise Cancelled
        part = None
        try:
            # A plain request: the login cookie is not sent to the image servers.
            with requests.get(url, stream=True, timeout=(10, 20),
                              headers={"User-Agent": instaloader.instaloadercontext
                                       .default_user_agent()}) as resp:
                if resp.status_code in (403, 404, 410) and refresh:
                    url, refresh = refresh(media).file_url, None
                    continue                    # doesn't count as a try
                resp.raise_for_status()
                chunks = resp.iter_content(1 << 13)
                head = b""
                for chunk in chunks:                # the first bytes say what the file is
                    head += chunk
                    if len(head) >= 64:
                        break
                ext = _extension(resp, url, media.is_video, head)
                final = os.path.join(folder, f"{stem}.{ext}")
                os.makedirs(folder, exist_ok=True)
                part = f"{final}.part"
                _unfinished.add(part)
                size = len(head)
                with open(part, "wb") as f:
                    f.write(head)
                    for chunk in chunks:
                        if stop.is_set():
                            raise Cancelled
                        f.write(chunk)
                        size += len(chunk)
                expected = resp.headers.get("Content-Length")
                if not size or (expected and "Content-Encoding" not in resp.headers
                                and size != int(expected)):
                    raise requests.ConnectionError("the download was cut short")
                os.utime(part, (time.time(), media.taken))
                try:
                    os.setxattr(part, _OWNER, media.shortcode.encode())
                except OSError:
                    pass                        # not every disk supports it
                os.replace(part, final)
                return final
        except requests.RequestException as e:
            problem = e
            attempt += 1
        except OSError as e:
            raise InstaError(f"Couldn't save the file: {e.strerror or e}") from e
        finally:
            if part:
                _unfinished.discard(part)
                if os.path.exists(part):
                    os.unlink(part)
    raise InstaError(f"Download failed: {problem}")
