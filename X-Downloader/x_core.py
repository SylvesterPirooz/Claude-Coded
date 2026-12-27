"""
X side of the downloader: the login, an account's pictures and videos, who you follow, saving.

No window code in here. Everything that can block is meant to run in a background thread
and takes a threading.Event that aborts it.

X's private web addresses change every few weeks. The gallery-dl library keeps up with them,
so all requests to X go through its Twitter reader (class Reader below).
"""

import configparser
import functools
import html
import json
import os
import re
import shutil
import sqlite3
import tempfile
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone
from urllib.parse import unquote, urlparse

import requests
from gallery_dl import exception as gdl
from gallery_dl.extractor import twitter

IMAGE_EXTS = ("jpg", "jpeg", "webp", "png", "gif", "heic", "avif")
VIDEO_EXTS = ("mp4", "mov", "webm", "m4v")
DOWNLOAD_TRIES = 3
CHECK_PAUSE = 1, 2          # s between accounts when checking for new posts
CAPTION_MAX = 100           # letters of a caption used as a folder name
PAGE = 50                   # posts or accounts asked for at a time
UNREADABLE_PAGES = 3        # pages with nothing but hidden or deleted posts to read past
LONGEST_WAIT = 16 * 60      # X's request limits reset every 15 minutes
PREVIEW_BITRATE = 2_500_000     # the hover preview plays a lighter version than this
USERNAME_RE = re.compile(r"[A-Za-z0-9_]{1,20}")
CONFIG_DIR = os.path.expanduser("~/.config/x-downloader")
LOGIN_COOKIES = ("auth_token", "ct0", "twid", "kdt", "guest_id", "lang")    # all that's kept
USER_AGENT = "Mozilla/5.0 (X11; Linux x86_64; rv:140.0) Gecko/20100101 Firefox/140.0"


class XError(Exception):
    """Something to show the user as is."""


class LoginNeeded(XError):
    """The saved login is missing or no longer accepted."""


class RateLimited(XError):
    pass


class Outdated(XError):
    """X changed something, which a newer gallery-dl usually fixes."""

    def __init__(self, detail=""):
        super().__init__("X answered in a way this program doesn't know. X changes often: choose "
                         "\"Update the X reader and restart\" in the account menu at the top "
                         "right." + (f" ({detail})" if detail else ""))


OFFLINE = "Couldn't reach X. Check your internet connection."
BUSY = "X is having trouble right now. Try again in a few minutes."
NO_POST = "That post doesn't exist, or your account can't see it."


class Cancelled(Exception):
    """The user pressed Stop."""


# ---------- posts ----------

@dataclass(frozen=True)
class Media:
    """One picture or video. A post with several becomes several of these."""
    post: str               # the post's number
    index: int              # which one in the post, from 1
    count: int              # how many the post has
    taken: int              # when it was posted (UTC timestamp)
    is_video: bool          # GIFs too: X turns them into mp4 files
    is_gif: bool
    is_reply: bool          # posted in a reply to someone else
    file_url: str
    preview_url: str
    thumb_url: str
    play_url: str = ""      # lighter version of a video, for the preview
    caption: str = ""
    owner: str = ""

    @property
    def key(self):
        return (self.post, self.index)

    @property
    def link(self):
        return f"https://x.com/{self.owner or 'i'}/status/{self.post}"

    @property
    def local_time(self):
        return datetime.fromtimestamp(self.taken)

    @property
    def stem(self):
        """File name without extension. The post's number makes it unique."""
        name = f"{self.date_name}_{self.post}"
        return f"{name}_{self.index}" if self.count > 1 else name

    @property
    def date_name(self):
        return datetime.fromtimestamp(self.taken, timezone.utc).strftime("%Y-%m-%d_%H-%M-%S_UTC")

    @property
    def folder_name(self):
        """What a post with several pictures calls its folder: its caption, or the date without one.

        Also works on drives and phones that don't take every character Linux does."""
        text = self.caption.encode("utf-8", "ignore").decode()     # drops halves of characters
        text = " ".join(re.sub(r"https?://\S+", " ", text).split())
        text = "".join("-" if c in "/\\:" else "" if c in '*?"<>|' or ord(c) < 32 or ord(c) == 127
                       else c for c in text)
        text = " ".join(text.split())
        if len(text) > CAPTION_MAX:
            cut = text[:CAPTION_MAX + 1]
            text = cut.rsplit(" ", 1)[0] if " " in cut[CAPTION_MAX // 2:] else cut[:-1]
        text = text.encode()[:180].decode("utf-8", "ignore")       # disks count bytes, up to 255
        return text.lstrip(" .").rstrip(" .-") or self.date_name


def sized(url, name):
    """A picture's address in one of X's sizes: small, medium, large, orig, ..."""
    base, _, ext = url.partition("?")[0].rpartition(".")
    if not base or "/" in ext:
        return url
    return f"{base}?format={ext}&name={name}"


def _posted(tweet_id, legacy):
    number = int(tweet_id)
    if number >= 300_000_000_000_000:           # these numbers contain the time
        return ((number >> 22) + 1_288_834_974_657) // 1000
    return int(datetime.strptime(legacy["created_at"], "%a %b %d %H:%M:%S %z %Y").timestamp())


def _text(tweet, legacy):
    note = (((tweet.get("note_tweet") or {}).get("note_tweet_results") or {}).get("result") or {})
    text = html.unescape(note.get("text") or legacy.get("full_text") or legacy.get("text") or "")
    return re.sub(r"\s*https://t\.co/\w+\s*$", "", text)     # the link to its own picture


def _author(tweet):
    return (((tweet.get("core") or {}).get("user_results") or {}).get("result") or {})


def media_from_post(tweet, user_id=None):
    """Every picture and video the post's author put in it. Empty for reposts and quoted posts,
    and for pictures or videos taken over from someone else's post.

    user_id: only this account's posts count."""
    legacy = tweet.get("legacy") or tweet
    author = _author(tweet)
    author_id = str(author.get("rest_id") or legacy.get("user_id_str") or "")
    if ("retweeted_status_id_str" in legacy or "retweeted_status_result" in legacy
            or "quoted_by_id_str" in legacy or (user_id and author_id != str(user_id))):
        return []
    tweet_id = str(tweet.get("rest_id") or legacy["id_str"])
    reply_to = legacy.get("in_reply_to_user_id_str")
    is_reply = bool(reply_to) and str(reply_to) != author_id     # their own threads aren't replies
    items = (legacy.get("extended_entities") or {}).get("media") or []
    taken = _posted(tweet_id, legacy)
    caption = _text(tweet, legacy)
    owner = str((author.get("core") or author.get("legacy") or {}).get("screen_name") or "")
    found = []
    for i, item in enumerate(items, 1):
        source = item.get("source_user_id_str")
        if source and str(source) != author_id:
            continue
        still = item.get("media_url_https") or ""
        is_video = item.get("type") in ("video", "animated_gif") or "video_info" in item
        play = ""
        if is_video:
            files = [v for v in (item.get("video_info") or {}).get("variants") or []
                     if v.get("url") and v.get("content_type", "video/mp4") == "video/mp4"]
            if not files:
                continue
            files.sort(key=lambda v: v.get("bitrate") or 0)
            url = files[-1]["url"]
            play = ([v for v in files if (v.get("bitrate") or 0) <= PREVIEW_BITRATE]
                    or files[:1])[-1]["url"]
        elif still:
            url = sized(still, "orig")
        else:
            continue
        found.append(Media(tweet_id, i, len(items), taken, is_video,
                           item.get("type") == "animated_gif", is_reply, url,
                           sized(still, "medium"), sized(still, "small"), play, caption, owner))
    return found


_LINK_HOSTS = ("x.com", "twitter.com", "fxtwitter.com", "vxtwitter.com", "fixupx.com",
               "fixvx.com")
_NOT_NAMES = {"home", "explore", "search", "settings", "notifications", "messages", "compose",
              "hashtag", "intent", "login", "i", "share", "tos", "privacy", "jobs"}


def parse_target(text):
    """Turn what was typed into ("profile", name) or ("post", number)."""
    text = text.strip()
    if not text:
        raise XError("Enter an account name, or paste a link to an account or post.")
    if "/" in text or re.search(r"\.com\b", text, re.I):
        url = urlparse(text if "://" in text else "https://" + text)
        host = (url.hostname or "").lower()
        if not any(host == h or host.endswith("." + h) for h in _LINK_HOSTS):
            raise XError("That isn't an X link.")
        parts = [p for p in url.path.split("/") if p]
        for i, part in enumerate(parts[:-1]):
            if part in ("status", "statuses") and re.fullmatch(r"\d+", parts[i + 1]):
                return "post", parts[i + 1]
        if not parts or parts[0].lower() in _NOT_NAMES:
            raise XError("Only links to an account or a single post work here.")
        text = parts[0]
    name = text.lstrip("@").strip()
    if not USERNAME_RE.fullmatch(name):
        raise XError(f"\"{name}\" isn't a valid X account name.")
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
    posts: int | None = field(default=None, compare=False)      # with pictures or videos

    @classmethod
    def from_user(cls, user):
        """From X's reply, in its newer or older shape. None if there's no usable name."""
        old = user.get("legacy") or {}
        core = user.get("core") or old
        name = str(core.get("screen_name") or "").lower()
        if not USERNAME_RE.fullmatch(name):
            return None
        pic = ((user.get("avatar") or {}).get("image_url")
               or old.get("profile_image_url_https") or "")
        checks = user.get("verification") or {}
        return cls(name, html.unescape(str(core.get("name") or "")),
                   bool((user.get("privacy") or old).get("protected")),
                   bool(user.get("is_blue_verified") or checks.get("verified")
                        or checks.get("verified_type")),
                   str(pic).replace("_normal.", "_bigger."),
                   str(user.get("rest_id") or old.get("id_str") or ""),
                   _count(user, "tweet_counts", "media_tweets", "media_count"))

    @classmethod
    def from_json(cls, d):
        """From the saved list."""
        name = str(d.get("username") or "") if isinstance(d, dict) else ""
        if not USERNAME_RE.fullmatch(name):
            return None
        return cls(name, str(d.get("full_name") or ""), bool(d.get("is_private")),
                   bool(d.get("is_verified")), str(d.get("pic_url") or ""),
                   str(d.get("id") or ""))


def _count(user, group, new, old):
    """A number from a user in X's newer or older shape, or None."""
    try:
        value = (user.get(group) or {}).get(new)
        return int(value if value is not None else user["legacy"][old])
    except (KeyError, TypeError, ValueError):
        return None


# ---------- saved logins ----------

def _login_file(username):
    return os.path.join(CONFIG_DIR, f"login-{username}.json")


def saved_logins():
    """Usernames with a saved login, most recently used first."""
    try:
        names = [m[1] for m in (re.fullmatch(r"login-(\w+)\.json", n)
                                for n in os.listdir(CONFIG_DIR)) if m]
    except OSError:
        return []

    def used(name):
        try:
            return os.path.getmtime(_login_file(name))
        except OSError:
            return 0
    return sorted(names, key=used, reverse=True)


def forget_login(username):
    try:
        os.remove(_login_file(username))
    except FileNotFoundError:
        pass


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


# ---------- talking to X ----------

class _Log:
    """Stands in for gallery-dl's logger: keeps its warnings instead of printing them."""

    def __init__(self):
        self.lines = []

    def debug(self, *a, **k):
        pass
    info = traceback = debug

    def warning(self, msg, *args, **k):
        try:
            self.lines.append(str(msg) % args if args else str(msg))
        except (TypeError, ValueError):
            self.lines.append(str(msg))
    error = warning


class Reader(twitter.TwitterExtractor):
    """gallery-dl's reader for X, set up for a window: Stop works at any time, nothing is
    printed, and the user's own gallery-dl settings and cache aren't touched.

    Each job gets its own, so a long wait in one doesn't hold up the others."""
    subcategory = "window"
    pattern = r"x-downloader:"
    example = "x-downloader:"
    KEYS_LAST = 3600        # s; X's page keys are read again after this
    _keys_read = 0.0

    @classmethod
    def make(cls, cookies, stop, notify=None, cursor=None):
        now = time.monotonic()
        if now - Reader._keys_read > cls.KEYS_LAST:
            Reader._keys_read = now
            twitter.TwitterAPI.client_transaction = None
        reader = cls.from_url("x-downloader:")
        reader.log = _Log()
        reader.stop = stop
        reader.notify = notify or (lambda msg: None)
        reader._options = {"cookies": dict(cookies), "limit": PAGE, "retries": 2,
                           "retries-api": 2, "sleep-request": "0.5-1.5", "articles": False,
                           "cursor": cursor or True}
        reader._kept = {}
        reader._last, reader._repeats, reader._answer = None, 0, None
        reader._log_from = 0        # where the lines about the current question start
        reader.initialize()
        return reader

    def __init__(self, match):
        twitter.Extractor.__init__(self, match)
        self.user = None

    def config(self, key, default=None):
        return self._options.get(key, default)

    def cache(self, func, *args, _key=0, _exp=0, _mem=True):
        key = (func.__name__, args[:1] if _key is not None else ())
        if key not in self._kept:
            self._kept[key] = func(*args)
        return self._kept[key]

    def _assign_user(self, user):
        # The library also reads the biography, location and so on, and calls the account
        # missing if X leaves one of them out. None of that is used here.
        self._user_obj, self._user = user, {}

    def pause(self, secs):
        if self.stop.wait(max(0, secs)):
            raise Cancelled

    def sleep(self, seconds, reason):
        self.pause(seconds)

    def wait(self, seconds=None, until=None, adjust=1.0, reason="rate limit"):
        secs = (float(seconds) if seconds else float(until) - time.time()) + adjust
        if secs > LONGEST_WAIT:
            raise RateLimited("X says there were too many requests. Try again after "
                              f"{time.strftime('%H:%M', time.localtime(time.time() + secs))}.")
        if secs > 5:
            self.notify("X's request limit is reached. Continuing at "
                        f"{time.strftime('%H:%M', time.localtime(time.time() + secs + 59))}…")
        self._repeats = 0
        self.pause(secs)

    def request(self, url, **kwargs):
        if self.stop.is_set():
            raise Cancelled
        # The library asks again when an answer is incomplete, without a limit.
        asked = (url, str(kwargs.get("params")))
        if asked != self._last and "/graphql/" in url:
            self._log_from = len(self.log.lines)
        self._repeats = self._repeats + 1 if asked == self._last else 0
        self._last = asked
        if self._repeats > 4:
            raise explain(gdl.AbortExtraction("incomplete answers"), self.recent_log())
        if url.endswith("/TweetDetail") and '"cursor"' in str(kwargs.get("params")):
            # The post itself is in the first answer. After that come only replies to it.
            raise XError(NO_POST)
        response = super().request(url, **kwargs)
        if self.stop.is_set():
            raise Cancelled
        if response.status_code == 900:
            # gallery-dl's stand-in for an answer that never came. It would pass for an empty one.
            raise XError(BUSY if re.match(r"'?5\d\d ", response.reason) else OFFLINE)
        self._answer = response
        return response

    def recent_log(self):
        """What the library said about the current question, not about earlier pages."""
        return self.log.lines[self._log_from:]

    def list_was_complete(self):
        """False if the last answer had no list in it. The library ends quietly then."""
        try:
            data = self._answer.json()["data"]["user"]["result"]["timeline"]["timeline"]
            return isinstance(data["instructions"], list)
        except (AttributeError, KeyError, TypeError, ValueError):
            return False


@contextmanager
def _readable(reader):
    """Turn the library's errors into ones that can be shown."""
    try:
        yield
    except (XError, Cancelled):
        raise
    except (gdl.GalleryDLException, requests.RequestException, LookupError, TypeError,
            ValueError, AttributeError) as e:
        raise explain(e, reader.recent_log()) from e


def explain(e, log=()):
    text = str(e)
    said = " ".join([text, *log[-5:]])
    if ("ould not authenticate you" in said or "redirect to login page" in said
            or re.match(r"'?401 ", text)):
        return LoginNeeded("X no longer accepts this login. Log in to X in your browser again, "
                           "then log in here.")
    if "temporarily locked" in said:
        return XError("X has locked your account for now. Open x.com in your browser, follow what "
                      "it asks, then try again.")
    if re.match(r"'?403 ", text):
        return LoginNeeded("X refused this login. Log in to X in your browser again, then log in "
                           "here. If that doesn't help, choose \"Update the X reader and "
                           "restart\" in the account menu.")
    if isinstance(e, gdl.NotFoundError) and "suspended" in text.lower():
        return XError("X has suspended that account.")
    if "No status found" in said:
        return XError(NO_POST)
    if re.search(r"\bTimeout\b|Internal(?: error|:)|Dependency:|Over ?capacity|Service ?Unavailable",
                 said, re.IGNORECASE):
        return XError(BUSY)
    if isinstance(e, gdl.NotFoundError):
        return XError("That account doesn't exist. Check the spelling.")
    if "Tweets are protected" in text:
        return XError("That account is protected and this login doesn't follow it.")
    if "blocked your account" in text:
        return XError("That account has blocked yours.")
    if isinstance(e, gdl.ChallengeError):
        return XError("X wants to check that you're human. Open x.com in your browser, then try "
                      "again later.")
    if isinstance(e, requests.RequestException) or (isinstance(e, gdl.HttpError)
                                                    and not e.status):
        return XError(OFFLINE)
    if isinstance(e, gdl.HttpError) and e.status >= 500 or re.match(r"'?5\d\d ", text):
        return XError(BUSY)
    if not isinstance(e, gdl.GalleryDLException):
        return Outdated(f"{type(e).__name__}: {text}")
    return Outdated(re.sub(r"\s+", " ", text)[:200])


class Client:
    """One X login."""

    def __init__(self, cookies, username="", notify=None):
        self.cookies = {k: v for k, v in cookies.items() if k in LOGIN_COOKIES and v}
        self.username = username
        self.notify = notify or (lambda msg: None)
        self.version = 0            # goes up when the login is replaced by a newer one
        self.following_total = None     # how many accounts X says this one follows
        self._lock = threading.Lock()

    @property
    def user_id(self):
        m = re.search(r"\d+", unquote(self.cookies.get("twid", "")).partition("=")[2])
        return m[0] if m else ""

    def reader(self, stop, cursor=None, notify=None):
        with self._lock:
            cookies = dict(self.cookies)
        # notify is looked up when used: it's set after the client is made
        return Reader.make(cookies, stop, notify or (lambda msg: self.notify(msg)), cursor)

    def keep_cookies(self, reader, version):
        """X renews one of the cookies as it goes."""
        with self._lock:
            if version != self.version:
                return              # the login was replaced meanwhile
            for c in reader.cookies:
                if c.name == "ct0" and c.value and c.domain.lstrip(".") == "x.com":
                    self.cookies["ct0"] = c.value

    # ----- logging in -----
    def check(self, stop):
        """Ask X who this login is."""
        if not self.cookies.get("auth_token") or not self.user_id:
            raise LoginNeeded("This login is incomplete. Log in again.")
        reader, version = self.reader(stop), self.version
        with _readable(reader):
            user = reader.api.user_by_rest_id(self.user_id)
            name = str((user.get("core") or user["legacy"])["screen_name"]).lower()
        self.keep_cookies(reader, version)
        if not USERNAME_RE.fullmatch(name):
            raise Outdated("no account name")
        return name

    @classmethod
    def from_saved(cls, username, stop, notify=None):
        """Load a saved login and ask X whether it's still good.

        Returns (client, verified). Not verified means X couldn't answer just now."""
        try:
            with open(_login_file(username), encoding="utf-8") as f:
                cookies = json.load(f)["cookies"]
            client = cls(cookies, username, notify)
        except FileNotFoundError:
            raise LoginNeeded(f"There's no saved login for {username}.") from None
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            raise LoginNeeded(f"The saved login for {username} can't be read. "
                              "Log in again.") from None
        try:
            name = client.check(stop)
        except LoginNeeded:
            raise
        except XError as e:
            client.problem = str(e)
            return client, False
        if name != username:                    # renamed on X
            client.username = name
            try:
                client.save_login()
                forget_login(username)
            except OSError:
                pass
        return client, True

    @classmethod
    def from_browser(cls, source, stop, notify=None):
        client = cls(read_browser_cookies(source), "", notify)
        try:
            client.username = client.check(stop)
        except LoginNeeded:
            raise LoginNeeded(f"X doesn't accept the login in {source.label}. Open x.com there, "
                              "log in again, then retry. If that doesn't help, choose \"Update "
                              "the X reader and restart\" in the account menu.") from None
        if stop.is_set():
            raise Cancelled
        try:
            client.save_login()
        except OSError as e:
            raise XError(f"Couldn't save the login: {e.strerror or e}") from e
        return client

    def take_login(self, other):
        """Continue with another client's login to the same account."""
        with self._lock:
            self.cookies = dict(other.cookies)
            self.version += 1

    def save_login(self):
        """Save the login cookies, readable only by this user."""
        with self._lock:
            cookies = dict(self.cookies)
        _write_private(_login_file(self.username), {"cookies": cookies})

    # ----- listing -----
    def open(self, target, stop):
        """Start listing an account or a single post. Returns a Listing."""
        kind, value = target
        reader, version = self.reader(stop), self.version
        with _readable(reader):
            if kind == "post":
                tweet = None
                for t in reader.api.tweet_detail(value):
                    if str(t.get("rest_id")) == value:
                        tweet = t
                        break
                if tweet is None:
                    raise XError(NO_POST)
                user = _author(tweet)
                posts = iter([tweet])
            else:
                try:
                    user = reader.api.user_by_screen_name(value)
                except KeyError:            # an answer without an account in it
                    if reader.recent_log():     # X named another reason
                        raise gdl.AbortExtraction(reader.recent_log()[-1]) from None
                    raise gdl.NotFoundError("user") from None
                if "rest_id" not in user:
                    raise gdl.NotFoundError(str(user.get("message") or user.get("reason")
                                                or "user"), False)
                posts = None
            name = str((user.get("core") or user.get("legacy") or {}).get("screen_name")
                       or value).lower()
            total = 1 if posts else _count(user, "tweet_counts", "media_tweets", "media_count")
            user_id = str(user.get("rest_id") or "")
        self.keep_cookies(reader, version)
        return Listing(self, name, user_id, total, posts)

    def post_count(self, account, stop):
        """How many posts with pictures or videos an account has, or None if X doesn't say."""
        return self.open(("profile", account.username), stop).total

    def following(self, stop, progress=None, notify=None):
        """Every account this login follows. progress(count) is called now and then, and
        notify(text) when there's a wait."""
        progress = progress or (lambda n: None)
        reader, version = self.reader(stop, notify=notify), self.version
        found = {}
        with _readable(reader):
            for user in reader.api.user_following(f"id:{self.user_id}"):
                f = Followed.from_user(user)
                if f:
                    found.setdefault(f.username, f)
                    if len(found) % 25 == 0:
                        progress(len(found))
        if stop.is_set():
            raise Cancelled
        self.keep_cookies(reader, version)
        self.following_total = _count(reader._user_obj or {}, "relationship_counts", "following",
                                      "friends_count")
        if not reader.list_was_complete():
            raise XError("X stopped sending the list part way. Sync again later.")
        if not found and self.following_total:
            raise Outdated("an empty list")
        return list(found.values())


class Listing:
    """An account's media posts, read a bit at a time so loading can pause and continue."""

    def __init__(self, client, name, user_id, total, posts=None):
        self.client = client
        self.name = name            # also the folder name
        self.user_id = user_id
        self.total = total          # media posts X says there are, if known
        self.loaded = 0             # posts with something in them, replies to others not counted
        self.unreadable = 0         # posts in a shape we don't know
        self.age_hidden = False     # X held back posts because of their age rating
        self.finished = False
        self.single = posts is not None
        self._posts = posts
        self._reader = None
        self._version = client.version
        self._cursor = None         # where the current page starts
        self._seen = set()

    def _start(self, stop):
        """Ask for the account's Media page, from where reading got to."""
        self._posts = None          # if this fails, the next try starts over too
        version, reader = self.client.version, self.client.reader(stop, self._cursor)
        self._version = version
        with _readable(reader):
            # A page can be all hidden or deleted posts and still have more after it.
            reader.api._pagination_tweets = functools.partial(
                reader.api._pagination_tweets, stop_tweets=UNREADABLE_PAGES)
            posts = reader.api.user_media(f"id:{self.user_id}")
        self._reader, self._posts = reader, posts

    def read(self, limit, stop, on_media):
        """Read up to `limit` more posts (None: all), calling on_media(list) for each.

        Replies to others come along (Media.is_reply) but don't count towards the limit."""
        if self.single:
            for tweet in self._posts:
                with _readable_post():
                    media = media_from_post(tweet)
                self.loaded = 1
                on_media([_not_a_reply(m) for m in media])
            self.finished = True
            return
        if self._posts is None or self._version != self.client.version:
            self._start(stop)
        reader = self._reader
        reader.stop = stop
        done = 0
        try:
            while limit is None or done < limit:
                if stop.is_set():
                    raise Cancelled
                with _readable(reader):
                    tweet = next(self._posts, None)
                self._cursor = reader._cursor or self._cursor
                if tweet is None:
                    self.finished = True
                    return
                if "quoted_by_id_str" in (tweet.get("legacy") or {}):
                    continue        # comes along with the post quoting it; may be listed itself
                tweet_id = str(tweet.get("rest_id"))
                if tweet_id in self._seen:
                    continue
                self._seen.add(tweet_id)
                try:
                    media = media_from_post(tweet, self.user_id)
                except (KeyError, TypeError, ValueError, AttributeError):
                    self.unreadable += 1
                    continue
                if media:
                    if not media[0].is_reply:
                        done += 1
                        self.loaded += 1
                    on_media(media)
        except BaseException:
            # The library's reader ends with an error. The next one starts at the same page.
            self._cursor = reader._cursor or self._cursor
            self._posts = None
            raise
        finally:
            self.age_hidden = self.age_hidden or any(
                "Age-restricted" in line for line in reader.log.lines)
            self.client.keep_cookies(reader, self._version)


@contextmanager
def _readable_post():
    try:
        yield
    except (KeyError, TypeError, ValueError, AttributeError) as e:
        raise Outdated(f"{type(e).__name__}: {e}") from e


def _not_a_reply(m):
    """A post that was asked for by its link is shown even if it's a reply."""
    return Media(**{**m.__dict__, "is_reply": False})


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
    """X's login cookies, and only those, from one browser profile."""
    try:
        if source.browser == "firefox":
            cookies = _firefox_cookies(source.cookie_file)
        else:
            cookies = _chromium_cookies(source)
    except Exception as e:
        raise XError(f"Couldn't read the login from {source.label}. If Ubuntu asked to "
                     f"unlock your keyring, try again and allow it.\n({e})") from e
    if not cookies.get("auth_token") or not cookies.get("twid"):
        raise XError(f"You aren't logged in to X in {source.label}. Log in there first, or pick "
                     "another browser profile.")
    return cookies


def _chromium_cookies(source):
    import browser_cookie3
    jar = getattr(browser_cookie3, source.browser)(
        cookie_file=source.cookie_file, domain_name="x.com")
    # the name also matches netflix.com and the like, so check the domain
    return {c.name: c.value for c in jar
            if c.domain.lstrip(".") == "x.com" and c.name in LOGIN_COOKIES}


def _firefox_cookies(path):
    """Firefox's cookies aren't encrypted, so the copy goes in a folder only this user can open.
    The -wal file has the newest ones while Firefox is running."""
    folder = tempfile.mkdtemp(prefix="x-downloader-")                  # mode 0700
    try:
        copy = os.path.join(folder, "cookies.sqlite")
        shutil.copyfile(path, copy)
        if os.path.exists(path + "-wal"):
            shutil.copyfile(path + "-wal", copy + "-wal")
        db = sqlite3.connect(copy)
        try:
            rows = db.execute("SELECT originAttributes, name, value FROM moz_cookies "
                              "WHERE host IN ('x.com', '.x.com')").fetchall()
        finally:
            db.close()
    finally:
        shutil.rmtree(folder, ignore_errors=True)
    # Each container tab has its own login. Never mix them, and prefer the normal tabs.
    logins = {}
    for container, name, value in rows:
        if name in LOGIN_COOKIES:
            logins.setdefault(container or "", {})[name] = value
    whole = [c for c in sorted(logins) if logins[c].get("auth_token") and logins[c].get("twid")]
    return logins[whole[0]] if whole else {}


# ---------- the saved list of followed accounts ----------

def following_file(folder, username):
    return os.path.join(folder, f"following-{username}.json")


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

# the file name of a picture from a post with several: the date, the post's number, its own
SLIDE_RE = re.compile(r"\d{4}-\d\d-\d\d_\d\d-\d\d-\d\d_UTC_(\d+)_\d+")


def saved_files(folder):
    """What's in the folder already: {(name without extension, is_video): path}. Pictures from
    posts with several also count in the folders inside it, whatever those are called.

    Extensions count in any case: .JPG, .jpeg, .MOV, ..."""
    found = {}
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
        stem = os.path.basename(name).rpartition(".")[0]
        kind = media_kind(name)
        path = os.path.join(folder, name)
        if stem and kind and os.path.isfile(path):
            found.setdefault((stem, kind == "video"), path)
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
        raise XError(f"X sent {kind} instead of a file.")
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


def download(media, folder, stop):
    """Save one picture or video into folder. Returns the path.

    The file only gets its real name once it's complete."""
    urls = [media.file_url]
    if not media.is_video and "name=orig" in media.file_url:
        # X sometimes lacks the original; its next largest sizes are the fallback
        urls += [media.file_url.replace("name=orig", f"name={n}") for n in ("4096x4096", "large")]
    problem = None
    attempt = 0
    while attempt < DOWNLOAD_TRIES:
        if attempt and stop.wait(2 ** attempt):
            raise Cancelled
        if stop.is_set():
            raise Cancelled
        part = None
        try:
            # A plain request: the login cookies are not sent to the media servers.
            with requests.get(urls[0], stream=True, timeout=(10, 20),
                              headers={"User-Agent": USER_AGENT}) as resp:
                if resp.status_code in (403, 404, 410):
                    if len(urls) > 1:
                        urls.pop(0)
                        continue                    # doesn't count as a try
                    raise XError("It's no longer on X.")
                resp.raise_for_status()
                chunks = resp.iter_content(1 << 16)
                head = b""
                for chunk in chunks:                # the first bytes say what the file is
                    head += chunk
                    if len(head) >= 64:
                        break
                ext = _extension(resp, urls[0], media.is_video, head)
                final = os.path.join(folder, f"{media.stem}.{ext}")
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
                os.replace(part, final)
                return final
        except requests.RequestException as e:
            problem = e
            attempt += 1
        except OSError as e:
            raise XError(f"Couldn't save the file: {e.strerror or e}") from e
        finally:
            if part:
                _unfinished.discard(part)
                if os.path.exists(part):
                    os.unlink(part)
    raise XError(f"Download failed: {problem}")
