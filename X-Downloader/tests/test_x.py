"""
Tests with a made-up account, made-up X replies and a local web server. Nothing here contacts X.

    uv run --with pytest --with gallery-dl --with browser-cookie3 --with PySide6-Essentials \\
        --with PySide6-Addons pytest tests

The video tests make their sample files with ffmpeg, and are skipped without it.
"""
import json
import os
import sqlite3
import shutil
import stat
import struct as binary
import subprocess
import sys
import threading
import time
import warnings
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pytest
import requests
from PySide6.QtCore import QBuffer, QPoint, QRect, QSettings, Qt, QTimer
from PySide6.QtGui import QColor, QImage, QPainter
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QMessageBox

import x_core as core
import x_gui as gui

app = QApplication.instance() or QApplication([])
app.setStyle("Fusion")
REAL_ASK_WHERE = gui.Window._ask_where


def picture(n, width, height, fmt):
    image = QImage(width, height, QImage.Format_RGB32)
    image.fill(QColor.fromHsv(n * 37 % 360, 150, 200))
    p = QPainter(image)
    font = p.font()
    font.setPixelSize(height // 3)
    p.setFont(font)
    p.drawText(image.rect(), Qt.AlignCenter, str(n))
    p.end()
    buf = QBuffer()
    buf.open(QBuffer.WriteOnly)
    image.save(buf, fmt)
    return bytes(buf.data())


class Server(BaseHTTPRequestHandler):
    log = []
    expired = set()
    files = {}              # kind -> (content type it's sent as, bytes)
    protocol_version = "HTTP/1.1"

    def do_GET(self):
        path = self.path.split("?")[0]
        Server.log.append((self.path, dict(self.headers)))
        _, kind, n, size = path.split("/")
        if self.path in Server.expired:
            return self.reply(403, "text/plain", b"expired")
        if kind in Server.files:
            return self.reply(200, *Server.files[kind])
        size = int(size.split(".")[0])
        if "name=small" in self.path or "name=medium" in self.path:
            size = 320 if "small" in self.path else 720
        if self.path in Server.expired:
            return self.reply(403, "text/plain", b"expired")
        if kind == "html":
            return self.reply(200, "text/html", b"<html>login</html>")
        if kind == "short":
            self.send_response(200)
            self.send_header("Content-Type", "image/jpeg")
            self.send_header("Content-Length", "5000")
            self.end_headers()
            self.wfile.write(b"x" * 100)
            self.close_connection = True
            return
        if kind == "mp4":
            return self.reply(200, "video/mp4", b"video" * 1000)
        fmt = {"webp": "WEBP"}.get(kind, "JPG")
        self.reply(200, "image/webp" if kind == "webp" else "image/jpeg",
                   picture(int(n), size, size * 5 // 4, fmt))

    def reply(self, code, kind, body):
        self.send_response(code)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *a):
        pass


@pytest.fixture(scope="session")
def web():
    server = ThreadingHTTPServer(("127.0.0.1", 0), Server)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_port}"
    server.shutdown()


def post_id(n, taken):
    """X's post numbers contain the time."""
    return str(((taken * 1000 - 1_288_834_974_657) << 22) | n)


def person(name="cats", number="1", **more):
    return {"rest_id": number, "core": {"screen_name": name, "name": name.title()},
            "legacy": {}, "privacy": {"protected": False}, "tweet_counts": {"media_tweets": 20},
            "relationship_counts": {"following": 3}, "verification": {}, **more}


def photo(url, **more):
    return {"type": "photo", "media_url_https": url, **more}


def clip(url, *others, kind="video", poster="https://pbs.test/a/b.jpg"):
    files = [{"content_type": "application/x-mpegURL", "url": "https://no.test/x.m3u8"}]
    for i, u in enumerate((*others, url)):
        files.append({"content_type": "video/mp4", "bitrate": i * 1_000_000, "url": u})
    return {"type": kind, "media_url_https": poster, "video_info": {"variants": files}}


def tweet(number, media, caption="a cat", user=None, **legacy):
    user = user or person()
    return {"__typename": "Tweet", "rest_id": number, "core": {"user_results": {"result": user}},
            "legacy": {"id_str": number, "user_id_str": user["rest_id"], "lang": "en",
                       "full_text": f"{caption} https://t.co/abc123", "entities": {},
                       "extended_entities": {"media": media}, **legacy}}


def struct(web, n, taken, slides=0, video=False, kind="jpg", caption="a cat", **legacy):
    if video:
        media = [clip(f"{web}/mp4/{n}/2", f"{web}/mp4/{n}/1", poster=f"{web}/jpg/{n}/1080.jpg")]
    elif slides:
        media = [photo(f"{web}/{kind}/{n * 10 + i}/1080.jpg") for i in range(1, slides + 1)]
    else:
        media = [photo(f"{web}/{kind}/{n}/1080.jpg")]
    return tweet(post_id(n, taken), media, caption, **legacy)


BASE = 1_700_000_000
FIRST = f"2023-11-14_22-13-20_UTC_{post_id(0, BASE)}"


def make_structs(web, count=20):
    out = []
    for n in range(count):
        out.append(struct(web, n, BASE - n * 86400, slides=3 if n == 2 else 0, video=n == 4,
                          kind="webp" if n == 5 else "jpg",
                          caption="a dog" if n % 2 else "a cat"))
    out.insert(0, out.pop(9))            # a pinned old post comes first on the profile
    return out


class FakeReader:
    _cursor, cookies = None, ()

    def __init__(self, structs):
        self.log, self.api, self.structs = core._Log(), self, structs
        self._pagination_tweets = lambda *a, **k: None

    def user_media(self, handle):
        return iter(self.structs)


class FakeClient(core.Client):
    """Real client with the network part replaced."""
    structs = []

    def __init__(self, username="me", token="old"):
        super().__init__({"auth_token": token, "ct0": "c", "twid": "u%3D7"}, username)

    def open(self, target, stop):
        return core.Listing(self, target[1], "1", len(self.structs))

    def reader(self, stop, cursor=None, notify=None):
        return FakeReader(self.structs)

    def save_login(self):
        pass

    follows = []

    def following(self, stop, progress=None, notify=None):
        return list(self.follows)


def wait(until, ms=8000):
    end = time.monotonic() + ms / 1000
    while not until():
        assert time.monotonic() < end, "timed out"
        QTest.qWait(10)


@pytest.fixture
def win(web, tmp_path, monkeypatch):
    monkeypatch.setattr(core, "saved_logins", lambda: [])
    w = gui.Window(QSettings(str(tmp_path / "s.ini"), QSettings.IniFormat))
    w.settings.setValue("folder", str(tmp_path / "out"))
    # "Save to" is answered with what it suggests
    monkeypatch.setattr(gui.Window, "_ask_where", lambda self, suggested, count: suggested)
    w.resize(1120 + w.split.sizes()[0] + w.split.handleWidth(), 800)   # grid as wide as before
    w.show()
    w.client = FakeClient()
    w.client.structs = make_structs(web)
    w.target.setText("cats")
    w.load()
    wait(lambda: w.load_stop is None)
    w.view.setFocus()
    yield w
    w.close()


def spot(w, row):
    return w.view.visualRect(w.proxy.index(row, 0)).center()


def box(w, row):
    return gui.TileDelegate.check_rect(w.view.visualRect(w.proxy.index(row, 0))).center()


def click(w, pos, mods=Qt.NoModifier):
    QTest.mouseClick(w.view.viewport(), Qt.LeftButton, mods, pos)


def rows(w):
    return sorted(i.row() for i in w.view.selectionModel().selectedIndexes())


def shown(w):
    return [w.proxy.index(r, 0).data(gui.MediaRole) for r in range(w.proxy.rowCount())]


# ---------- listing and order ----------

def test_sorted_by_date_with_slides_in_order(win):
    items = shown(win)
    assert len(items) == 22
    assert [m.taken for m in items] == sorted((m.taken for m in items), reverse=True)
    assert [m.index for m in items if m.count == 3] == [1, 2, 3]
    win.order.setCurrentIndex(1)
    items = shown(win)
    assert [m.taken for m in items] == sorted(m.taken for m in items)
    assert [m.index for m in items if m.count == 3] == [1, 2, 3]


def test_load_more_continues(win, web):
    win.client.structs = make_structs(web, 70)
    win.load()
    wait(lambda: win.load_stop is None)
    assert win.listing.loaded == 50 and win.more_btn.isEnabled()
    win.load_more()
    wait(lambda: win.load_stop is None)
    assert win.listing.loaded == 70 and not win.more_btn.isEnabled()
    items = shown(win)
    assert [m.taken for m in items] == sorted((m.taken for m in items), reverse=True)


def test_search_and_kind(win):
    win.search.setText("DOG")
    assert all("dog" in m.caption for m in shown(win)) and len(shown(win)) == 10
    win.search.setText("2023-11-14")
    assert len(shown(win)) == 1
    win.search.clear()
    win.kind.setCurrentIndex(2)
    assert [m.is_video for m in shown(win)] == [True]


def test_hidden_ticks_are_reported(win):
    win._tick_all()
    win.search.setText("dog")
    QTest.qWait(20)
    assert "12 hidden by the filter" in win.counts.text()


# ---------- highlighting like a file manager ----------

def test_click_ctrl_shift(win):
    click(win, spot(win, 1))
    assert rows(win) == [1]
    click(win, spot(win, 3), Qt.ControlModifier)
    assert rows(win) == [1, 3]
    click(win, spot(win, 6), Qt.ShiftModifier)
    assert rows(win) == [3, 4, 5, 6]
    click(win, spot(win, 4), Qt.ControlModifier)
    assert rows(win) == [3, 5, 6]
    click(win, spot(win, 0))
    assert rows(win) == [0]
    assert not win.model.ticked            # highlighting never ticks


def test_keyboard(win):
    v = win.view
    click(win, spot(win, 0))
    QTest.keyClick(v, Qt.Key_Right, Qt.ShiftModifier)
    QTest.keyClick(v, Qt.Key_Right, Qt.ShiftModifier)
    assert rows(win) == [0, 1, 2]
    QTest.keyClick(v, Qt.Key_Space)
    assert len(win.model.ticked) == 3
    QTest.keyClick(v, Qt.Key_Space)
    assert not win.model.ticked
    QTest.keyClick(v, Qt.Key_A, Qt.ControlModifier)
    assert len(rows(win)) == 22
    QTest.keyClick(v, Qt.Key_Escape)
    assert rows(win) == []
    click(win, spot(win, 2))
    win.view.invert_highlight()
    assert len(rows(win)) == 21 and 2 not in rows(win)
    QTest.keyClick(v, Qt.Key_Home)
    QTest.keyClick(v, Qt.Key_End, Qt.ShiftModifier)
    assert len(rows(win)) == 22


def test_shift_ranges_follow_order_not_screen(win):
    wide = next(r for r in range(1, 22) if spot(win, r).y() > spot(win, 0).y())    # per line
    click(win, spot(win, 2))
    click(win, spot(win, wide + 1), Qt.ShiftModifier)
    assert rows(win) == list(range(2, wide + 2))
    click(win, spot(win, 1), Qt.ShiftModifier)          # same anchor, other direction
    assert rows(win) == [1, 2]
    click(win, spot(win, wide), Qt.ControlModifier)
    click(win, spot(win, wide + 2), Qt.ShiftModifier | Qt.ControlModifier)
    assert rows(win) == [1, 2, wide, wide + 1, wide + 2]
    click(win, spot(win, 1))
    QTest.keyClick(win.view, Qt.Key_Down, Qt.ShiftModifier)
    assert rows(win) == list(range(1, wide + 2))
    QTest.keyClick(win.view, Qt.Key_Up, Qt.ShiftModifier)
    assert rows(win) == [1]


def test_space_with_mixed_ticks_ticks_all(win):
    click(win, box(win, 1))
    click(win, spot(win, 0))
    click(win, spot(win, 3), Qt.ShiftModifier)
    QTest.keyClick(win.view, Qt.Key_Space)
    assert len(win.model.ticked) == 4


@pytest.mark.parametrize("start_on_tile", [True, False])
def test_drag_box(win, start_on_tile):
    vp = win.view.viewport()
    a, b = win.view.visualRect(win.proxy.index(0, 0)), win.view.visualRect(win.proxy.index(2, 0))
    start = a.center() if start_on_tile else QPoint(b.right() + 200, b.bottom() - 5)
    end = b.center() if start_on_tile else a.center()
    if not start_on_tile:
        last = win.view.visualRect(win.proxy.index(win.proxy.rowCount() - 1, 0))
        win.view.scrollToBottom()
        last = win.view.visualRect(win.proxy.index(win.proxy.rowCount() - 1, 0))
        start, end = QPoint(last.right() + 60, last.center().y()), last.center()
        assert not win.view.indexAt(start).isValid()
    QTest.mousePress(vp, Qt.LeftButton, Qt.NoModifier, start)
    for i in range(1, 11):
        QTest.mouseMove(vp, start + (end - start) * i / 10)
        QTest.qWait(5)
    QTest.mouseRelease(vp, Qt.LeftButton, Qt.NoModifier, end)
    assert rows(win) == ([0, 1, 2] if start_on_tile else [21])


# ---------- ticking ----------

def test_checkbox_click_keeps_highlight(win):
    click(win, spot(win, 5))
    click(win, box(win, 1))
    assert win.model.ticked == {shown(win)[1].key} and rows(win) == [5]
    click(win, box(win, 1))
    assert not win.model.ticked


def test_checkbox_on_highlighted_applies_to_all(win):
    click(win, spot(win, 2))
    click(win, spot(win, 4), Qt.ShiftModifier)
    click(win, box(win, 3))
    assert win.model.ticked == {m.key for m in shown(win)[2:5]}


def test_shift_checkbox_range(win):
    click(win, box(win, 1))
    click(win, box(win, 6), Qt.ShiftModifier)
    assert win.model.ticked == {m.key for m in shown(win)[1:7]}


def test_double_click(win):
    QTest.mouseDClick(win.view.viewport(), Qt.LeftButton, Qt.NoModifier, spot(win, 2))
    QTest.mouseRelease(win.view.viewport(), Qt.LeftButton, Qt.NoModifier, spot(win, 2))
    assert win.model.ticked == {shown(win)[2].key}


# ---------- hover ----------

def test_hover_preview(win):
    vp = win.view.viewport()
    QTest.mouseMove(vp, QPoint(3, 3))
    for row in (0, 1, 2, 3, 8):
        QTest.mouseMove(vp, spot(win, row))
        wait(win.preview.isVisible)
        m = shown(win)[row]
        wait(lambda: win.previews.get(m.preview_url) is not None)
        QTest.qWait(30)
        assert win.preview.media == m
        assert not win.preview.picture.pixmap().isNull()
        page = win.preview.parentWidget().rect()
        assert page.contains(win.preview.geometry())
        tile = win.view.visualRect(win.proxy.index(row, 0))
        corner = vp.mapTo(win.preview.parentWidget(), tile.topLeft())
        assert not win.preview.geometry().intersects(QRect(corner, tile.size()))
    click(win, spot(win, 1))
    assert not win.preview.isVisible()


# ---------- downloading ----------

def saved_in(folder):
    """Every file in there, slides in their own folders included."""
    return sorted(str(p.relative_to(folder)) for p in folder.rglob("*") if p.is_file())


def get(win):
    win._download_clicked()
    wait(lambda: win.download_stop is None, 20000)


def test_download(win, tmp_path):
    win._tick_all()
    get(win)
    folder = tmp_path / "out" / "cats"
    files = saved_in(folder)
    assert len(files) == 22 and not win.model.ticked
    assert len([f for f in files if f.startswith("a cat/")]) == 3    # the post with 3 pictures
    assert f"{FIRST}.jpg" in files
    assert sum(f.endswith(("_1.jpg", "_2.jpg", "_3.jpg")) for f in files) == 3
    assert sum(f.endswith(".mp4") for f in files) == 1
    assert sum(f.endswith(".webp") for f in files) == 1
    assert int((folder / f"{FIRST}.jpg").stat().st_mtime) == BASE
    assert QImage(str(folder / f"{FIRST}.jpg")).width() == 1080
    assert len(win.model.saved) == 22
    # second time: nothing is fetched again
    Server.log.clear()
    win._tick_all()
    get(win)
    assert not [p for p, _ in Server.log if "name=orig" in p] and "already saved" in win.status.text()
    assert not any("auth_token" in h.get("Cookie", "") for _, h in Server.log)


@pytest.mark.parametrize("kind", ["html", "short"])
def test_bad_download_leaves_nothing(win, web, tmp_path, monkeypatch, kind):
    monkeypatch.setattr(core, "DOWNLOAD_TRIES", 1)
    said = []
    monkeypatch.setattr(QMessageBox, "warning", lambda *a: said.append(a[-1]))
    i = win.model.row_of[shown(win)[0].key]
    win.model.rows[i] = core.Media(**{**win.model.rows[i].__dict__,
                                      "file_url": f"{web}/{kind}/0/1.jpg"})
    win.model.set_ticked([win.model.rows[i].key], True)
    get(win)
    folder = tmp_path / "out" / "cats"
    assert not folder.exists() or not os.listdir(folder)
    assert said and len(win.model.ticked) == 1


def test_same_second_posts_get_own_files(win, web, tmp_path):
    win.client.structs = [struct(web, 1, BASE), struct(web, 2, BASE)]
    win.load()
    wait(lambda: win.load_stop is None)
    win._tick_all()
    get(win)
    assert len(os.listdir(tmp_path / "out" / "cats")) == 2


# ---------- problems found in review ----------

def load(win, web, count, limit_text=None):
    win.client.structs = make_structs(web, count)
    if limit_text:
        win.amount.setCurrentText(limit_text)
    win.load()
    wait(lambda: win.load_stop is None)


def drag(win, start, end, mods=Qt.NoModifier):
    from PySide6.QtCore import QPointF, QEvent
    from PySide6.QtGui import QMouseEvent
    vp = win.view.viewport()
    QTest.mousePress(vp, Qt.LeftButton, mods, start)
    for i in range(1, 11):
        pos = QPointF(start + (end - start) * i / 10)
        QApplication.sendEvent(vp, QMouseEvent(QEvent.MouseMove, pos, vp.mapToGlobal(pos),
                                               Qt.NoButton, Qt.LeftButton, mods))
    QTest.mouseRelease(vp, Qt.LeftButton, mods, end)


def test_ctrl_drag_always_adds(win):
    click(win, spot(win, 1))
    click(win, spot(win, 4), Qt.ShiftModifier)
    drag(win, spot(win, 3), spot(win, 9), Qt.ControlModifier)
    assert set(rows(win)) >= {1, 2, 3, 4, 8, 9}


def test_focus_goes_to_grid(win, web):
    win.target.setFocus()
    QTest.keyClick(win.target, Qt.Key_Return)
    wait(lambda: win.load_stop is None)
    assert win.view.hasFocus()
    QTest.mouseClick(win.tick_all_btn, Qt.LeftButton)
    assert win.view.hasFocus() and len(win.model.ticked) == 22
    QTest.keyClick(win.view, Qt.Key_A, Qt.ControlModifier | Qt.ShiftModifier)
    assert not win.model.ticked


def test_shift_checkbox_after_untick_all(win):
    click(win, box(win, 1))
    win._untick_all()
    click(win, box(win, 3), Qt.ShiftModifier)
    assert len(win.model.ticked) == 3


def test_right_click_moves_anchor(win):
    click(win, spot(win, 0))
    QTest.mouseClick(win.view.viewport(), Qt.RightButton, Qt.NoModifier, spot(win, 5))
    click(win, spot(win, 8), Qt.ShiftModifier)
    assert rows(win) == [5, 6, 7, 8]


def test_preview_follows_new_posts(win, web):
    win.order.setCurrentIndex(1)
    QTest.mouseMove(win.view.viewport(), QPoint(3, 3))
    QTest.mouseMove(win.view.viewport(), spot(win, 1))
    wait(win.preview.isVisible)
    old = win.preview.media
    win._add(core.media_from_post(struct(web, 99, BASE - 10 ** 8, slides=3)))
    wait(lambda: win.hover != old)
    assert win.preview.media == shown(win)[1]


def test_view_stays_put_when_posts_land_above(win, web):
    win.order.setCurrentIndex(1)
    win.view.verticalScrollBar().setValue(230)
    spot_ = QPoint(gui.PAD + 90, 90)
    before = win.view.indexAt(spot_).data(gui.MediaRole)
    for n in range(60, 70):
        win._add(core.media_from_post(struct(web, n, BASE - 10 ** 8 - n)))
    wait(lambda: len(win.model.rows) == 32)
    QTest.qWait(50)
    assert win.view.indexAt(spot_).data(gui.MediaRole) == before


def test_failed_thumbnail_is_retried(win):
    url = win.model.rows[0].thumb_url
    win.thumbs.items.clear()
    win._image_loaded("thumb", url, QImage())
    assert win._thumb(win.model.rows[0]).isNull()
    win.failures["thumb", url] = (1, 0)                 # the wait is over
    assert win._thumb(win.model.rows[0]) is None
    wait(lambda: win.thumbs.get(url) is not None)


def test_same_account_login_keeps_list(win, web):
    load(win, web, 70)
    win._tick_all()
    old = win.listing.client
    win.client = None
    fresh = FakeClient(token="new")
    win._adopt(fresh)
    assert win.client is old and win.more_btn.isEnabled() and win.model.ticked
    assert old.cookies["auth_token"] == "new"
    other = FakeClient("other")
    win._adopt(other)
    assert win.client is other and not win.more_btn.isEnabled()


def test_failed_switch_keeps_account(win, monkeypatch):
    def refuse(*a):
        raise core.LoginNeeded("expired")
    monkeypatch.setattr(core.Client, "from_saved", refuse)
    old = win.client
    win._use_saved("bob")
    wait(lambda: win.checking is None)
    assert win.client is old
    win._use_saved("me")
    wait(lambda: win.checking is None)
    assert win.client is None


def test_cancelled_login_dialog_keeps_check(win, monkeypatch):
    go, good = threading.Event(), FakeClient()
    monkeypatch.setattr(core.Client, "from_saved", lambda *a: (go.wait(5), (good, True))[1])
    monkeypatch.setattr(gui.LoginDialog, "exec", lambda self: 0)
    win.client = win.listing = None
    win._use_saved("me")
    win.log_in()
    go.set()
    wait(lambda: win.checking is None)
    assert win.client is good


def test_folder_locked_while_downloading(win):
    win._tick_all()
    win._download_clicked()
    assert not win.settings_btn.isEnabled()
    wait(lambda: win.download_stop is None, 20000)
    assert win.settings_btn.isEnabled()


def test_filter_stays_fast(win, web):
    win.client.structs = [struct(web, n, BASE - n * 999, video=n % 7 == 0) for n in range(5000)]
    win.amount.setCurrentText("every post")
    win.load()
    wait(lambda: win.load_stop is None, 60000)
    win._tick_all()
    win.view.selectAll()
    QTest.qWait(50)
    began = time.monotonic()
    win.kind.setCurrentIndex(1)
    QTest.qWait(1)
    win.kind.setCurrentIndex(0)
    QTest.qWait(1)
    took = time.monotonic() - began
    print(f"filter twice, 5000 items: {took:.2f} s")
    assert took < 3


def test_wobbly_ctrl_click_still_removes(win):
    click(win, spot(win, 0))
    click(win, spot(win, 2), Qt.ControlModifier)
    at = spot(win, 2)
    for wobble in (QPoint(1, 0), QPoint(-1, 1)):
        drag(win, at, at + wobble, Qt.ControlModifier)
        assert rows(win) == [0]
        drag(win, at, at + wobble, Qt.ControlModifier)
        assert rows(win) == [0, 2]


def test_no_preview_while_dragging(win):
    from PySide6.QtCore import QEvent, QPointF
    from PySide6.QtGui import QMouseEvent
    vp = win.view.viewport()
    QTest.mousePress(vp, Qt.LeftButton, Qt.NoModifier, spot(win, 0))
    pos = QPointF(spot(win, 6))
    QApplication.sendEvent(vp, QMouseEvent(QEvent.MouseMove, pos, vp.mapToGlobal(pos),
                                           Qt.NoButton, Qt.LeftButton, Qt.NoModifier))
    QTest.qWait(500)
    assert rows(win) and not win.preview.isVisible()
    QTest.mouseRelease(vp, Qt.LeftButton, Qt.NoModifier, pos.toPoint())


def test_switching_back_keeps_load_more(win, web):
    load(win, web, 70)
    me, other = win.client, FakeClient("bob")
    win._adopt(other)
    assert not win.more_btn.isEnabled()
    again = FakeClient()
    win._adopt(again)
    assert win.client is me and win.more_btn.isEnabled()


def test_log_out_while_switching(win, monkeypatch):
    monkeypatch.setattr(core, "forget_login", lambda name: None)
    bob = FakeClient("bob")

    def yes(*a):
        win._adopt(bob)                 # the check finishes while the question is open
        return QMessageBox.Yes
    monkeypatch.setattr(QMessageBox, "question", yes)
    win._log_out()
    assert win.client is bob and win.settings.value("account") == "bob"


# ---------- file kinds ----------

@pytest.fixture(scope="session")
def clips(tmp_path_factory):
    """Real sample files: a short video as .mp4 and .MOV, and GIFs with several and one frame."""
    if not shutil.which("ffmpeg"):
        pytest.skip("needs ffmpeg to make sample videos")
    d = tmp_path_factory.mktemp("clips")

    def ff(*args):
        subprocess.run(["ffmpeg", "-loglevel", "error", "-y", *args], check=True)
    ff("-f", "lavfi", "-i", "testsrc=size=96x72:rate=20", "-t", "0.6", "-pix_fmt", "yuv420p",
       str(d / "clip.mp4"))
    ff("-i", str(d / "clip.mp4"), "-c", "copy", "-f", "mov", str(d / "clip.MOV"))
    ff("-i", str(d / "clip.mp4"), "-vf", "fps=10", "-loop", "-1", str(d / "once.gif"))
    ff("-i", str(d / "clip.mp4"), "-vf", "fps=10", str(d / "anim.gif"))
    ff("-f", "lavfi", "-i", "testsrc=size=96x72", "-frames:v", "1", str(d / "still.gif"))
    files = {f.name: f.read_bytes() for f in d.iterdir()}
    Server.files.update({
        "agif": ("image/gif", files["anim.gif"]),
        "ogif": ("image/gif", files["once.gif"]),       # says: play once
        "sgif": ("image/gif", files["still.gif"]),
        "vid": ("video/mp4", files["clip.mp4"]),
        "qt": ("video/mp4", files["clip.MOV"]),        # the header says mp4, it's QuickTime
        "png": ("image/jpeg", picture(3, 400, 500, "PNG")),     # the header lies
    })
    return d


def jpeg_turned(turn, width=200, height=100):
    tiff = (b"MM\x00*\x00\x00\x00\x08" + binary.pack(">H", 1)
            + binary.pack(">HHIHH", 0x0112, 3, 1, turn, 0) + b"\x00\x00\x00\x00")
    app1 = b"Exif\x00\x00" + tiff
    raw = picture(1, width, height, "JPG")
    return raw[:2] + b"\xff\xe1" + binary.pack(">H", len(app1) + 2) + app1 + raw[2:]


@pytest.mark.parametrize("head,want", [
    (b"\xff\xd8\xff\xe0\x00\x10JFIF", "jpg"),
    (b"\x89PNG\r\n\x1a\n\x00\x00", "png"),
    (b"GIF89a\x10\x00", "gif"),
    (b"GIF87a\x10\x00", "gif"),
    (b"RIFF\x00\x00\x00\x00WEBPVP8 ", "webp"),
    (b"\x00\x00\x00\x18ftypisom\x00\x00\x02\x00isomiso2", "mp4"),
    (b"\x00\x00\x00\x14ftypqt  \x00\x00\x02\x00qt  ", "mov"),
    (b"\x00\x00\x00\x18ftypM4V \x00\x00\x00\x01M4V ", "m4v"),
    (b"\x00\x00\x00\x18ftypheic\x00\x00\x00\x00mif1heic", "heic"),
    (b"\x00\x00\x00\x1cftypavif\x00\x00\x00\x00avifmif1miaf", "avif"),
    (b"\x00\x00\x00\x1cftypmif1\x00\x00\x00\x00mif1avifmiaf", "avif"),
    (b"\x1aE\xdf\xa3\x9fB\x86", "webm"),
    (b"<!DOCTYPE html>", None),
    (b"\x00\x00\x00\x08ftyp", None),
    (b"", None),
])
def test_sniff(head, want):
    assert core.sniff(head) == want


def test_real_files_are_recognised(clips):
    for name, want in (("clip.mp4", "mp4"), ("clip.MOV", "mov"), ("anim.gif", "gif")):
        assert core.sniff((clips / name).read_bytes()) == want
    for name in ("x.JPG", "x.jpeg", "x.Png", "x.WebP", "x.GIF"):
        assert core.media_kind(name) == "image"
    for name in ("x.mp4", "x.MOV", "x.m4v"):
        assert core.media_kind(name) == "video"
    assert core.media_kind("x.txt") == ""


def test_files_are_named_by_what_they_are(web, clips, tmp_path):
    stop = threading.Event()
    def item(name, url, video=False):
        return core.Media(name, 1, 1, BASE, video, False, False, url, "", "")
    still = item("1", f"{web}/png/3/1.jpg")
    moving = item("2", f"{web}/agif/3/1.jpg")
    video = item("3", f"{web}/qt/3/1.mp4", True)
    paths = [core.download(m, str(tmp_path), stop) for m in (still, moving, video)]
    assert [p.rpartition(".")[2] for p in paths] == ["png", "gif", "mov"]
    assert (tmp_path / os.path.basename(paths[2])).read_bytes() == (clips / "clip.MOV").read_bytes()
    found = core.saved_files(str(tmp_path))
    assert found[(still.stem, False)] == paths[0]
    assert found[(video.stem, True)] == paths[2]


def test_saved_files_in_any_case(tmp_path):
    names = ["a.JPEG", "b.jpeg", "c.Png", "d.WebP", "e.GIF", "f.MOV", "g.mp4", "h.jpg.part",
             "notes.txt", ".jpg"]
    for n in names:
        (tmp_path / n).write_bytes(b"x")
    (tmp_path / "folder.jpg").mkdir()
    found = core.saved_files(str(tmp_path))
    assert set(found) == {("a", False), ("b", False), ("c", False), ("d", False), ("e", False),
                          ("f", True), ("g", True)}
    assert found[("f", True)] == str(tmp_path / "f.MOV")


def test_saved_mov_and_jpeg_count_as_saved(win, tmp_path):
    folder = tmp_path / "out" / "cats"
    folder.mkdir(parents=True)
    items = shown(win)
    video = next(m for m in items if m.is_video)
    photo = next(m for m in items if not m.is_video)
    (folder / f"{video.stem}.MOV").write_bytes(b"x")
    (folder / f"{photo.stem}.jpeg").write_bytes(b"x")
    win._recheck()
    assert {video.key, photo.key} <= win.model.saved
    assert win.model.paths[video.key].endswith(".MOV")


@pytest.mark.parametrize("turn,size", [(1, (200, 100)), (3, (200, 100)), (6, (100, 200)),
                                       (8, (100, 200)), (2, (200, 100)), (5, (100, 200))])
def test_phone_photos_are_turned_upright(turn, size):
    raw = jpeg_turned(turn)
    assert gui.exif_turn(raw) == turn
    image, moving = gui.decode(raw, "preview", 1000)
    assert (image.width(), image.height()) == size and moving is None


def test_only_previews_keep_moving_pictures(clips):
    raw = (clips / "anim.gif").read_bytes()
    assert gui.decode(raw, "preview", 500)[1] == raw
    assert gui.decode(raw, "thumb", 100)[1] is None
    assert gui.decode(picture(1, 50, 50, "WEBP"), "preview", 500)[1] is None


# ---------- moving previews ----------

def add_media(win, web, structs):
    win.client.structs = structs
    win.model.ticked.clear()
    win.target.setText("cats")
    win.load()
    wait(lambda: win.load_stop is None)


def hover(win, media):
    row = next(r for r, m in enumerate(shown(win)) if m.key == media.key)
    vp = win.view.viewport()
    QTest.mouseMove(vp, QPoint(2, 2))
    QTest.mouseMove(vp, spot(win, row))
    wait(lambda: win.preview.isVisible() and win.preview.media == media)


def struct_with(web, n, taken, kind, video=False):
    media = (clip(f"{web}/{kind}/{n}/1.mp4", poster=f"{web}/jpg/{n}/640.jpg") if video
             else photo(f"{web}/{kind}/{n}/640.jpg"))
    return tweet(post_id(n, taken), [media])


def test_gif_loops_only_in_the_preview(win, web, clips):
    add_media(win, web, [struct_with(web, 1, BASE, "agif"), struct_with(web, 2, BASE - 9, "ogif"),
                         struct_with(web, 3, BASE - 99, "jpg")])
    gif, once, still = shown(win)
    for m in (gif, once):
        hover(win, m)
        wait(lambda: win.preview.movie is not None and win.preview.frames > 1)
        numbers = []
        win.preview.movie.frameChanged.connect(numbers.append)
        wait(lambda: any(b < a for a, b in zip(numbers, numbers[1:])), 5000)    # went round
        assert win.preview.is_moving()
    # the grid's own pictures are plain still images
    assert all(not isinstance(p, bytes) for p in win.thumbs.items.values())
    assert not win.view.findChildren(gui.QMovie)
    hover(win, still)
    QTest.qWait(50)
    assert win.preview.movie is None and win.preview.motion is None
    assert not win.preview.is_moving()
    win._hover(None)
    assert win.preview.movie is None and not win.preview.isVisible()


def test_one_frame_gif_stays_still(win, web, clips):
    add_media(win, web, [struct_with(web, 1, BASE, "sgif")])
    m = shown(win)[0]
    hover(win, m)
    wait(lambda: win.previews.get(m.preview_url) is not None)
    QTest.qWait(100)
    assert win.preview.movie is None and not win.preview.is_moving()
    assert not win.preview.picture.pixmap().isNull()


needs_video = pytest.mark.skipif(gui.QMediaPlayer is None, reason="needs PySide6-Addons")


@needs_video
@pytest.mark.parametrize("kind", ["vid", "qt"])
def test_video_loops_in_the_preview(win, web, clips, kind):
    add_media(win, web, [struct_with(web, 1, BASE, kind, video=True),
                         struct_with(web, 2, BASE - 9, "jpg")])
    video, photo = shown(win)
    hover(win, video)
    player = win.preview.player
    positions = []
    player.positionChanged.connect(positions.append)
    wait(lambda: win.preview.frames > 3, 15000)
    wait(lambda: any(b < a for a, b in zip(positions, positions[1:])), 15000)   # went round
    assert player.loops() == gui.QMediaPlayer.Infinite and win.preview.is_moving()
    assert player.audioOutput() is None                 # no sound
    assert not win.preview.picture.pixmap().isNull()
    hover(win, photo)
    assert player.playbackState() != gui.QMediaPlayer.PlayingState
    assert player.source().isEmpty()


@needs_video
def test_saved_files_preview_from_disk(win, web, clips, tmp_path):
    add_media(win, web, [struct_with(web, 1, BASE, "vid", video=True),
                         struct_with(web, 2, BASE - 9, "jpg")])
    video, photo = shown(win)
    folder = tmp_path / "out" / "cats"
    folder.mkdir(parents=True)
    shutil.copy(clips / "clip.MOV", folder / f"{video.stem}.MOV")
    shutil.copy(clips / "anim.gif", folder / f"{photo.stem}.jpeg")    # a GIF with the wrong name
    win._recheck()
    hover(win, video)
    assert win.preview.player.source() == gui.QUrl.fromLocalFile(str(folder / f"{video.stem}.MOV"))
    wait(lambda: win.preview.frames > 2, 15000)
    hover(win, photo)
    wait(lambda: win.preview.movie is not None and win.preview.frames > 1)
    assert win.preview.motion[1] == str(folder / f"{photo.stem}.jpeg")


def test_still_picture_has_nothing_moving(win):
    hover(win, shown(win)[0])
    wait(lambda: win.previews.get(shown(win)[0].preview_url) is not None)
    QTest.qWait(50)
    assert win.preview.motion is None and not win.preview.is_moving()


# ---------- accounts you follow ----------

PEOPLE = [core.Followed("dogs", "Dog Club"), core.Followed("birds", "Bird Watch", True),
          core.Followed("cats_daily", "", False, True)]


def following_file(win, name="me"):
    return win._following_path(name)


def adopt(win, people=PEOPLE):
    c = FakeClient()
    c.structs = make_structs_cache[0]
    c.follows = list(people)
    win._adopt(c)
    wait(lambda: win.follow_stop is None)
    return c


make_structs_cache = [[]]


@pytest.fixture
def followed(win, web):
    make_structs_cache[0] = make_structs(web)
    win.listing = None
    win.model.clear()
    return win


def panel_rows(win):
    p = win.panel
    return [p.proxy.index(r, 0).data(gui.MediaRole).username for r in range(p.proxy.rowCount())]


def test_following_syncs_and_opens_an_account(followed):
    win = followed
    adopt(win)
    assert panel_rows(win) == ["birds", "cats_daily", "dogs"]
    assert "3 accounts" in win.panel.status.text()
    assert os.path.exists(following_file(win))
    assert stat.S_IMODE(os.stat(following_file(win)).st_mode) == 0o600
    assert win.names.stringList() == ["birds", "cats_daily", "dogs"]
    lst = win.panel.list
    QTest.mouseClick(lst.viewport(), Qt.LeftButton, Qt.NoModifier,
                     lst.visualRect(win.panel.proxy.index(2, 0)).center())
    wait(lambda: win.listing is not None and win.load_stop is None)
    assert win.target.text() == "dogs" and win.listing.name == "dogs"
    assert win.panel.model.current == "dogs" and len(win.model.rows) == 22


def test_following_filter_and_keyboard(followed):
    win = followed
    adopt(win)
    QTest.keyClick(win, Qt.Key_G, Qt.ControlModifier)
    assert win.panel.filter.hasFocus()
    QTest.keyClicks(win.panel.filter, "watch")             # full names count too
    assert panel_rows(win) == ["birds"]
    win.panel.filter.clear()
    QTest.keyClicks(win.panel.filter, "@Da")               # any case, @ ignored
    assert panel_rows(win) == ["cats_daily"]
    win.panel.filter.clear()
    assert len(panel_rows(win)) == 3
    win.panel.list.setCurrentIndex(win.panel.proxy.index(1, 0))
    win.panel.filter.setFocus()
    QTest.keyClick(win.panel.filter, Qt.Key_Down)
    assert win.panel.list.hasFocus()
    assert win.panel.list.currentIndex().data(gui.MediaRole).username == "dogs"
    QTest.keyClick(win.panel.list, Qt.Key_Return)
    wait(lambda: win.listing is not None and win.load_stop is None)
    assert win.listing.name == "dogs"
    win.panel.list.setFocus()
    QTest.keyClicks(win.panel.list, "bi")                  # typing in the list filters it
    assert win.panel.filter.hasFocus() and panel_rows(win) == ["birds"]


def test_following_enter_in_filter_opens_first(followed):
    win = followed
    adopt(win)
    QTest.keyClicks(win.panel.filter, "cat")
    QTest.keyClick(win.panel.filter, Qt.Key_Return)
    wait(lambda: win.listing is not None and win.load_stop is None)
    assert win.listing.name == "cats_daily"


def test_recent_list_is_not_synced_again(followed, monkeypatch):
    win = followed
    core.save_following(following_file(win), PEOPLE[:1], time.time() - 3600)
    calls = []
    monkeypatch.setattr(FakeClient, "following",
                        lambda self, stop, progress=None, notify=None: calls.append(1) or list(PEOPLE))
    adopt(win)
    assert not calls and panel_rows(win) == ["dogs"] and "1 hour ago" in win.panel.status.text()
    win._sync_clicked()                                     # Sync by hand
    wait(lambda: win.follow_stop is None)
    assert calls == [1] and len(panel_rows(win)) == 3


def test_old_list_syncs_by_itself(followed, monkeypatch):
    win = followed
    core.save_following(following_file(win), PEOPLE[:1], time.time() - 3 * 86400)
    adopt(win)
    assert len(panel_rows(win)) == 3


def test_failed_sync_keeps_the_old_list(followed, monkeypatch):
    win = followed
    core.save_following(following_file(win), PEOPLE[:2], time.time() - 3 * 86400)

    def fail(self, stop, progress=None, notify=None):
        raise core.RateLimited("too many")
    monkeypatch.setattr(FakeClient, "following", fail)
    c = adopt(win)
    assert panel_rows(win) == ["birds", "dogs"]
    assert "Couldn't sync" in win.panel.status.text() and "3 days ago" in win.panel.status.text()
    assert win.client is c


def test_stopping_a_sync(followed, monkeypatch):
    win = followed
    go = threading.Event()

    def slow(self, stop, progress=None, notify=None):
        progress(10)
        while not stop.is_set():
            go.wait(0.01)
        raise core.Cancelled
    monkeypatch.setattr(FakeClient, "following", slow)
    c = FakeClient()
    win._adopt(c)
    assert win.follow_stop is not None and win.panel.sync_btn.text() == "Stop"
    win._sync_clicked()
    wait(lambda: win.follow_stop is None)
    assert "stopped" in win.panel.status.text().lower() and win.panel.sync_btn.text() == "Sync"
    assert not os.path.exists(following_file(win))


def test_log_out_forgets_who_you_follow(followed, monkeypatch):
    win = followed
    adopt(win)
    monkeypatch.setattr(core, "forget_login", lambda name: None)
    monkeypatch.setattr(QMessageBox, "question", lambda *a: QMessageBox.Yes)
    win._log_out()
    assert not os.path.exists(following_file(win))
    assert panel_rows(win) == [] and win.names.stringList() == []


def test_switching_accounts_switches_the_list(followed):
    win = followed
    adopt(win)
    other = FakeClient("other")
    other.follows = [core.Followed("fish")]
    win._adopt(other)
    wait(lambda: win.follow_stop is None)
    assert panel_rows(win) == ["fish"]
    adopt(win)                                              # back: its saved list again
    assert panel_rows(win) == ["birds", "cats_daily", "dogs"]


def test_suggestion_opens_the_account(followed):
    win = followed
    adopt(win)
    win.target.setText("birds")
    win._completed("birds")
    wait(lambda: win.listing is not None and win.load_stop is None)
    assert win.listing.name == "birds"


def test_ticks_question_is_asked_once(followed, monkeypatch):
    win = followed
    adopt(win)
    win.target.setText("dogs")
    win.load()
    wait(lambda: win.load_stop is None)
    win._tick_all()
    asked = []

    def question(*a):
        asked.append(1)
        win.load()                  # a second request while the question is open
        return QMessageBox.No
    monkeypatch.setattr(QMessageBox, "question", question)
    win._follow_chosen("birds")
    assert asked == [1] and win.listing.name == "dogs"


def test_following_file_round_trip(tmp_path):
    path = core.following_file(str(tmp_path / "cfg"), "me")
    core.save_following(path, PEOPLE, 123.0)
    assert core.load_following(path) == (123.0, PEOPLE)
    with open(path, "w") as f:
        f.write("{broken")
    assert core.load_following(path) == (None, [])
    core.forget_following(path)
    core.forget_following(path)
    assert not os.path.exists(path)


# ---------- found in review ----------

def test_log_out_during_last_page_doesnt_bring_the_list_back(followed, monkeypatch):
    win = followed
    started, finish = threading.Event(), threading.Event()

    def last_page(self, stop, progress=None, notify=None):
        started.set()
        finish.wait(5)              # the request is on its way and doesn't look at Stop
        return list(PEOPLE)
    monkeypatch.setattr(FakeClient, "following", last_page)
    win._adopt(FakeClient())
    wait(started.is_set)
    monkeypatch.setattr(core, "forget_login", lambda name: None)
    monkeypatch.setattr(QMessageBox, "question", lambda *a: QMessageBox.Yes)
    win._log_out()
    finish.set()
    QTest.qWait(200)
    assert not os.path.exists(following_file(win)) and panel_rows(win) == []


def test_sync_keeps_the_account_you_were_on(followed, monkeypatch):
    win = followed
    core.save_following(following_file(win), PEOPLE, time.time() - 3 * 86400)
    go = threading.Event()

    def slow(self, stop, progress=None, notify=None):
        go.wait(5)
        return [*PEOPLE, core.Followed("ants")]
    monkeypatch.setattr(FakeClient, "following", slow)
    win._adopt(FakeClient())
    lst = win.panel.list
    lst.setCurrentIndex(win.panel.proxy.index(2, 0))
    assert lst.currentIndex().data(gui.MediaRole).username == "dogs"
    go.set()
    wait(lambda: win.follow_stop is None)
    assert len(panel_rows(win)) == 4
    assert lst.currentIndex().data(gui.MediaRole).username == "dogs"


def test_stale_refusal_doesnt_drop_a_renewed_login(followed, monkeypatch):
    win = followed
    go = threading.Event()

    def refused(self, stop, progress=None, notify=None):
        go.wait(5)
        raise core.LoginNeeded("expired")
    monkeypatch.setattr(FakeClient, "following", refused)
    c = FakeClient()
    win._adopt(c)
    c.take_login(FakeClient(token="new"))                 # logged in again
    go.set()
    wait(lambda: win.follow_stop is None)
    assert win.client is c


def test_picking_an_account_while_busy_says_why(followed):
    win = followed
    adopt(win)
    win.target.setText("cats")
    win.download_stop = threading.Event()
    win._follow_chosen("dogs")
    assert win.target.text() == "cats" and "download" in win.status.text()
    win.download_stop = None
    win.checking = threading.Event()
    win._follow_chosen("dogs")
    assert win.target.text() == "cats" and "checking" in win.status.text().lower()
    win.checking = None


def test_panel_cant_be_squeezed_away(win):
    assert not win.split.isCollapsible(0)
    win.split.setSizes([0, 2000])
    assert win.split.sizes()[0] > 0


def test_relogin_syncs_an_old_list(followed, monkeypatch):
    win = followed
    adopt(win)
    win.client = None
    core.save_following(following_file(win), PEOPLE[:1], time.time() - 3 * 86400)
    calls = []
    monkeypatch.setattr(FakeClient, "following",
                        lambda self, stop, progress=None, notify=None: calls.append(1) or list(PEOPLE))
    win._adopt(FakeClient())
    wait(lambda: win.follow_stop is None)
    assert calls == [1] and len(panel_rows(win)) == 3


def test_evicted_animation_is_fetched_again(win, web, clips):
    structs = [struct_with(web, n, BASE - n, "agif") for n in range(1, gui.ANIMATIONS_KEPT + 3)]
    add_media(win, web, structs)
    items = shown(win)
    for m in items:
        hover(win, m)
        wait(lambda: win.preview.movie is not None, 5000)
    first = items[0]
    assert len(win.animations.items) == gui.ANIMATIONS_KEPT
    # what's pushed out of the animations goes out of the stills too, so it's fetched again
    assert set(win.animations.items) >= {u for u in win.previews.items if "/agif/" in u}
    for m in items:
        if m.preview_url not in win.animations.items:
            assert m.preview_url not in win.previews.items
    hover(win, first)
    wait(lambda: win.preview.movie is not None and win.preview.frames > 1, 5000)


def test_failed_video_isnt_retried(win, web, clips):
    add_media(win, web, [struct_with(web, 1, BASE, "vid", video=True)])
    m = shown(win)[0]
    Server.expired.add(m.file_url.replace(web, ""))
    try:
        hover(win, m)
        wait(lambda: win.preview.failed, 15000)
        before = len([p for p, _ in Server.log if "/vid/1/" in p])
        win._show_preview()
        win._show_preview()
        QTest.qWait(300)
        assert win.preview.failed and "couldn't be played" in win.preview.text.text()
        assert len([p for p, _ in Server.log if "/vid/1/" in p]) == before
    finally:
        Server.expired.clear()


def test_one_frame_gif_isnt_called_moving(win, web, clips):
    add_media(win, web, [struct_with(web, 1, BASE, "sgif")])
    m = shown(win)[0]
    hover(win, m)
    wait(lambda: win.previews.get(m.preview_url) is not None)
    QTest.qWait(100)
    assert "moving" not in win.preview.text.text()


def test_garbage_is_collected_on_the_window_thread(win):
    import gc
    assert not gc.isenabled() and gui.collect_on_gui_thread.timer.isActive()


def test_sync_button_really_clicks(followed, monkeypatch):
    win = followed
    adopt(win)
    calls = []
    monkeypatch.setattr(FakeClient, "following",
                        lambda self, stop, progress=None, notify=None: calls.append(1) or list(PEOPLE))
    QTest.mouseClick(win.panel.sync_btn, Qt.LeftButton)
    wait(lambda: win.follow_stop is None and calls)
    assert calls == [1] and len(panel_rows(win)) == 3


@needs_video
def test_video_noise_is_quiet(clips, capfd):
    # in its own process: the log level is global to FFmpeg
    script = f"""
import sys; sys.path.insert(0, {os.path.dirname(os.path.dirname(os.path.abspath(__file__)))!r})
from PySide6.QtCore import QTimer, QUrl
from PySide6.QtWidgets import QApplication
import x_gui as gui
gui.hush_qt_video()                         # as main() does
app = QApplication([])
parent = gui.QWidget()
p = gui.Preview(parent)
p._start_video(QUrl.fromLocalFile({str(clips / 'clip.mp4')!r}))
QTimer.singleShot(600, lambda: p._start_video(QUrl("https://127.0.0.1:9/x.mp4")))
QTimer.singleShot(1200, lambda: p.player.setSource(QUrl()))
QTimer.singleShot(1800, app.quit)
app.exec()
print("done")
"""
    env = {**os.environ, "QT_QPA_PLATFORM": "offscreen"}
    env.pop("X_GUI_VIDEO_LOG", None)
    out = subprocess.run([sys.executable, "-c", script], capture_output=True, text=True,
                         env=env, timeout=60)
    assert "done" in out.stdout
    noise = [l for l in out.stderr.splitlines() if "propagateSizeHints" not in l]
    assert noise == [], noise


# ---------- what X sends ----------

def test_media_of_a_post():
    m = core.media_from_post(tweet(post_id(5, BASE), [
        photo("https://pbs.twimg.com/media/Abc.png"),
        clip("https://v.test/big.mp4", "https://v.test/0.mp4", "https://v.test/1.mp4",
             "https://v.test/2.mp4"),
        clip("https://v.test/gif.mp4", kind="animated_gif")], "Tom &amp; Jerry"))
    assert [(x.index, x.count, x.is_video, x.is_gif) for x in m] == [
        (1, 3, False, False), (2, 3, True, False), (3, 3, True, True)]
    assert m[0].file_url == "https://pbs.twimg.com/media/Abc?format=png&name=orig"
    assert m[0].thumb_url.endswith("name=small") and m[0].preview_url.endswith("name=medium")
    assert m[1].file_url == "https://v.test/big.mp4" and m[1].play_url == "https://v.test/2.mp4"
    assert m[0].taken == BASE and m[0].caption == "Tom & Jerry" and not m[0].is_reply
    assert m[0].link == f"https://x.com/cats/status/{post_id(5, BASE)}"
    assert m[1].stem.endswith(f"_{post_id(5, BASE)}_2")


def test_only_their_own_media():
    pic = photo("https://pbs.twimg.com/media/A.jpg")
    number, dog = post_id(1, BASE), person("dog", "2")

    def count(t):
        return len(core.media_from_post(t, "1"))
    assert count(tweet(number, [pic])) == 1
    assert count(tweet(number, [pic], user=dog)) == 0                       # someone else's
    assert count(tweet(number, [pic], retweeted_status_id_str="9")) == 0    # repost
    assert count(tweet(number, [pic], quoted_by_id_str="9")) == 0           # quoted post
    assert count(tweet(number, [])) == 0                                    # text only
    # a video or picture taken over from someone else's post
    assert count(tweet(number, [photo("https://p.test/a/B.jpg", source_user_id_str="2"), pic])) == 1
    assert count(tweet(number, [photo("https://p.test/a/B.jpg", source_user_id_str="1")])) == 1
    # their own thread isn't a reply; answering someone else is
    assert not core.media_from_post(tweet(number, [pic], in_reply_to_user_id_str="1"))[0].is_reply
    assert core.media_from_post(tweet(number, [pic], in_reply_to_user_id_str="2"))[0].is_reply


@pytest.mark.parametrize("text,want", [
    ("Cats", ("profile", "cats")), ("@Cats_1", ("profile", "cats_1")),
    ("https://x.com/Cats", ("profile", "cats")), ("x.com/cats/media?a=b", ("profile", "cats")),
    ("https://twitter.com/cats/status/123456/photo/1", ("post", "123456")),
    ("https://x.com/i/web/status/123456", ("post", "123456")),
    ("https://vxtwitter.com/cats/status/123?s=20", ("post", "123")),
])
def test_parse_target(text, want):
    assert core.parse_target(text) == want


@pytest.mark.parametrize("text", ["", "two words", "cats.dogs", "https://example.com/cats",
                                  "https://netflix.com/cats", "https://x.com/", "../../etc",
                                  "https://x.com/i/bookmarks", "https://x.com/search?q=cats"])
def test_parse_target_rejects(text):
    with pytest.raises(core.XError):
        core.parse_target(text)


# ---------- reading X through gallery-dl, with made-up answers ----------

class FakeX:
    """Answers gallery-dl's requests the way X does."""

    def __init__(self, monkeypatch):
        self.asked, self.pages, self.follows, self.detail = [], {}, [], {}
        self.fail = None                # (name of the request, function returning a response)
        self.me, self.artist = person("me", "7"), person()
        # as low as possible, so gallery-dl's own handling of failures runs too
        monkeypatch.setattr(requests.Session, "request",
                            lambda _, method, url, **k: self(url, **k))
        monkeypatch.setattr(core.Reader, "pause", lambda reader, secs: self.paused.append(secs))
        monkeypatch.setattr(core.twitter.TwitterAPI, "_transaction_id", lambda *a: None)
        self.paused = []

    def __call__(self, url, params=None, headers=None, **k):
        name = url.rpartition("/")[2]
        asked = json.loads(params["variables"])
        self.asked.append((name, asked))
        if self.fail and self.fail[0] == name:
            got = self.fail[1](asked)
            if got is not None:
                return got
        if name == "TweetDetail":
            return reply(self.detail)
        if name == "UserByRestId":
            return reply({"data": {"user": {"result":
                          self.me if asked["userId"] == "7" else self.artist}}})
        if name == "UserByScreenName":
            found = asked["screen_name"] == "cats"
            return reply({"data": {"user": {"result": self.artist}} if found else {}})
        if name == "UserMedia":
            tweets, after = self.pages[asked.get("cursor")]
            entries = [entry(t) for t in tweets]
        elif name == "Following":
            people, after = self.follows[int(asked.get("cursor", 0))]
            entries = [{"entryId": f"user-{p['rest_id']}", "content": {"itemContent": {
                "user_results": {"result": p}}}} for p in people]
        if after:
            entries.append({"entryId": "cursor-bottom-1", "content": {"value": after}})
        return reply({"data": {"user": {"result": {"timeline": {"timeline": {
            "instructions": [{"type": "TimelineAddEntries", "entries": entries}]}}}}}})


def entry(t):
    return {"entryId": f"tweet-{t.get('rest_id', '0')}",
            "content": {"itemContent": {"tweet_results": {"result": t}}}}


HIDDEN = {"tombstone": {"text": {"text": "Age-restricted adult content."}}}


def reply(data, status=200, reason="OK", **headers):
    r = requests.Response()
    r.status_code, r.reason = status, reason
    r._content = json.dumps(data).encode()
    r.headers.update({k.replace("_", "-"): v for k, v in headers.items()})
    return r


@pytest.fixture
def x(monkeypatch, tmp_path):
    monkeypatch.setattr(core, "CONFIG_DIR", str(tmp_path / "cfg"))
    fake = FakeX(monkeypatch)
    cats = [struct("https://p.test", n, BASE - n) for n in range(6)]
    cats[1]["legacy"]["in_reply_to_user_id_str"] = "99"
    fake.pages = {None: (cats[:3], "p2"), "p2": (cats[3:], "p3"), "p3": ([], None)}
    return fake


LIMIT = {"errors": [{"code": 88, "message": "Rate limit exceeded"}]}
COOKIES = {"auth_token": "a", "ct0": "c", "twid": "u%3D7", "secret_other": "z"}


def read_all(listing, limit=None, stop=None):
    got = []
    listing.read(limit, stop or threading.Event(), got.extend)
    return got


def test_listing_pages_and_limit(x):
    listing = core.Client(COOKIES, "me").open(("profile", "cats"), threading.Event())
    assert (listing.name, listing.total) == ("cats", 20)
    first = read_all(listing, 2)
    assert [m.is_reply for m in first] == [False, True, False]      # the reply isn't counted
    assert listing.loaded == 2 and not listing.finished
    rest = read_all(listing)
    assert len(rest) == 3 and listing.finished and listing.loaded == 5
    assert [a.get("cursor") for n, a in x.asked if n == "UserMedia"] == [None, "p2", "p3"]


def test_listing_continues_after_a_failure(x):
    def broken(asked):
        return reply({"errors": [{"message": "x"}]}, 503, "Down") if asked.get("cursor") else None
    x.fail = ("UserMedia", broken)
    listing = core.Client(COOKIES, "me").open(("profile", "cats"), threading.Event())
    got = []
    with pytest.raises(core.XError, match="having trouble"):
        listing.read(None, threading.Event(), got.extend)
    assert len(got) == 3 and not listing.finished
    x.fail = None
    x.asked.clear()
    got += read_all(listing)
    assert len({m.key for m in got}) == len(got) == 6 and listing.finished
    assert [a.get("cursor") for n, a in x.asked if n == "UserMedia"] == ["p2", "p3"]


def test_listing_uses_a_renewed_login(x):
    client = core.Client(COOKIES, "me")
    listing = client.open(("profile", "cats"), threading.Event())
    got = read_all(listing, 1)
    client.take_login(core.Client({**COOKIES, "auth_token": "new"}, "me"))
    got += read_all(listing)
    assert listing._reader.cookies.get("auth_token") == "new"
    assert len({m.key for m in got}) == len(got) == 6


def test_stop_while_reading(x):
    stop = threading.Event()
    listing = core.Client(COOKIES, "me").open(("profile", "cats"), stop)
    got = []
    with pytest.raises(core.Cancelled):
        listing.read(None, stop, lambda m: (got.extend(m), stop.set()))
    assert len(got) == 1
    assert len(read_all(listing)) == 5


@pytest.mark.parametrize("answer,kind,want", [
    (({"errors": [{"message": "Could not authenticate you"}]}, 401, "Unauthorized"),
     core.LoginNeeded, "no longer accepts"),
    (({}, 200, "OK"), core.XError, "doesn't exist"),
    (({"errors": [{"message": ""}]}, 404, "Not Found"), core.Outdated, "Update the X reader"),
    (({"data": {"user": {"result": {"__typename": "UserUnavailable",
                                    "message": "User is suspended"}}}}, 200, "OK"),
     core.XError, "suspended"),
    (({"errors": [{"message": "To protect our users, this account is temporarily locked"}]},
      403, "Forbidden"), core.XError, "locked your account"),
])
def test_refusals_are_explained(x, answer, kind, want):
    x.fail = ("UserByScreenName", lambda asked: reply(*answer))
    with pytest.raises(kind, match=want):
        core.Client(COOKIES, "me").open(("profile", "dogs"), threading.Event())


def test_rate_limit_waits_and_goes_on(x):
    answers = [reply(LIMIT, 429, "Too Many", x_rate_limit_reset=str(int(time.time()) + 300))]
    x.fail = ("UserMedia", lambda asked: answers.pop() if answers else None)
    said = []
    client = core.Client(COOKIES, "me")
    client.notify = said.append
    assert len(read_all(client.open(("profile", "cats"), threading.Event()))) == 6
    assert any(290 < p < 310 for p in x.paused) and "limit is reached" in said[0]


def test_long_rate_limit_is_an_error(x):
    x.fail = ("UserMedia", lambda asked: reply(
        LIMIT, 429, "Too Many", x_rate_limit_reset=str(int(time.time()) + 7200)))
    with pytest.raises(core.RateLimited, match="Try again after"):
        read_all(core.Client(COOKIES, "me").open(("profile", "cats"), threading.Event()))


def test_incomplete_answers_end(x):
    bad = struct("https://p.test", 1, BASE)
    del bad["core"]
    x.pages = {None: ([bad], "p2")}
    with pytest.raises(core.Outdated):
        read_all(core.Client(COOKIES, "me").open(("profile", "cats"), threading.Event()))
    assert len(x.asked) < 12


def test_real_pause_can_be_stopped():
    stop = threading.Event()
    reader = core.Reader.make(COOKIES, stop)
    threading.Timer(0.1, stop.set).start()
    began = time.monotonic()
    with pytest.raises(core.Cancelled):
        reader.wait(seconds=60)
    assert time.monotonic() - began < 5


def test_following(x):
    old = {"rest_id": "30", "legacy": {"screen_name": "Old_Shape", "name": "Old",
                                       "protected": True, "profile_image_url_https":
                                       "https://p.test/a_normal.jpg"}}
    x.follows = [([person("Dogs", "10", is_blue_verified=True), old], "1"),
                 ([person("birds", "20")], None)]
    client = core.Client(COOKIES, "me")
    got = client.following(threading.Event())
    assert got == [core.Followed("dogs", "Dogs", is_verified=True),
                   core.Followed("old_shape", "Old", True, False, "https://p.test/a_bigger.jpg"),
                   core.Followed("birds", "Birds")]
    assert client.following_total == 3
    x.follows = [([], None)]
    with pytest.raises(core.Outdated):                  # X says 3, so an empty list is wrong
        client.following(threading.Event())


def test_saved_login_round_trip(x):
    client = core.Client(COOKIES, "me")
    client.save_login()
    path = core._login_file("me")
    assert stat.S_IMODE(os.stat(path).st_mode) == 0o600
    with open(path) as f:
        assert "secret_other" not in f.read()
    assert core.saved_logins() == ["me"]
    again, verified = core.Client.from_saved("me", threading.Event())
    assert verified and again.username == "me" and again.cookies["auth_token"] == "a"
    x.me = person("New_Name", "7")                      # renamed on X
    again, _ = core.Client.from_saved("me", threading.Event())
    assert again.username == "new_name" and core.saved_logins() == ["new_name"]
    core.forget_login("new_name")
    core.forget_login("new_name")
    with pytest.raises(core.LoginNeeded):
        core.Client.from_saved("new_name", threading.Event())


def test_unreachable_x_keeps_the_login(x):
    core.Client(COOKIES, "me").save_login()

    def down(asked):
        raise requests.ConnectionError("no route")
    x.fail = ("UserByRestId", down)
    client, verified = core.Client.from_saved("me", threading.Event())
    assert not verified and "internet" in client.problem


def test_browser_cookies_only_from_x(monkeypatch):
    import browser_cookie3
    from http.cookiejar import Cookie

    def cookie(domain, name, value):
        return Cookie(0, name, value, None, False, domain, True, True, "/", True, True, None,
                      False, None, None, {})
    jar = [cookie(".netflix.com", "auth_token", "wrong"), cookie(".x.com", "auth_token", "right"),
           cookie(".x.com", "twid", "u%3D7"), cookie(".x.com", "tracking", "t")]
    monkeypatch.setattr(browser_cookie3, "chrome", lambda **k: jar)
    source = core.BrowserProfile("chrome", "Chrome", "/none")
    assert core.read_browser_cookies(source) == {"auth_token": "right", "twid": "u%3D7"}
    del jar[1]
    with pytest.raises(core.XError, match="aren't logged in"):
        core.read_browser_cookies(source)


def test_missing_original_falls_back(web, tmp_path):
    m = core.media_from_post(struct(web, 1, BASE))[0]
    Server.expired.add(m.file_url.replace(web, ""))
    try:
        path = core.download(m, str(tmp_path), threading.Event())
    finally:
        Server.expired.clear()
    assert os.path.getsize(path) and "name=4096x4096" in Server.log[-1][0]


# ---------- window parts that are only in the X version ----------

def test_replies_are_hidden_until_wanted(win, web):
    win.client.structs = [struct(web, 1, BASE),
                          struct(web, 2, BASE - 9, in_reply_to_user_id_str="50")]
    win.load()
    wait(lambda: win.load_stop is None)
    assert len(shown(win)) == 1 and "1 file in replies" in win.status.text()
    win.replies.setChecked(True)
    assert len(shown(win)) == 2 and win.settings.value("replies") == "true"
    win.replies.setChecked(False)
    win.client.structs = win.client.structs[1:]
    win.load()
    wait(lambda: win.load_stop is None)
    assert not shown(win) and "Replies to others" in win.empty.text()


def test_gif_label_and_light_video(win, web, clips):
    s = tweet(post_id(1, BASE), [clip(f"{web}/vid/1/1.mp4", kind="animated_gif",
                                      poster=f"{web}/jpg/1/640.jpg")])
    add_media(win, web, [s])
    m = shown(win)[0]
    hover(win, m)
    assert m.is_gif and "GIF" in win.preview.text.text()
    assert win.preview.motion[1].toString() == m.play_url


def test_login_dialog(win, monkeypatch):
    source = core.BrowserProfile("chrome", "Chrome – Me", "/none")
    monkeypatch.setattr(core, "browser_profiles", lambda: [source])
    answers = [core.LoginNeeded("log in there"), FakeClient("fresh")]

    def login(src, stop, notify=None):
        a = answers.pop(0)
        if isinstance(a, Exception):
            raise a
        return a
    monkeypatch.setattr(core.Client, "from_browser", login)
    d = gui.LoginDialog(win, win.bridge)
    QTest.mouseClick(d.go, Qt.LeftButton)
    wait(d.go.isEnabled)
    assert "log in there" in d.note.text() and d.client is None
    QTest.mouseClick(d.go, Qt.LeftButton)
    wait(lambda: d.client is not None)
    assert d.client.username == "fresh"


def test_update_restarts_only_if_it_worked(win, monkeypatch):
    problems = ["error: Failed to fetch", ""]
    monkeypatch.setattr(gui, "get_update", lambda: problems.pop(0))
    win._fill_account_menu()
    act = next(a for a in win.account_menu.actions() if "Update" in a.text())
    act.trigger()
    wait(lambda: not win.updating)
    assert win.isVisible() and not win.restart and "Failed to fetch" in win.status.text()
    win._tick_all()
    asked = []
    monkeypatch.setattr(QMessageBox, "question", lambda *a: asked.append(1) or QMessageBox.No)
    act.trigger()
    assert asked == [1] and not win.updating and len(problems) == 1
    monkeypatch.setattr(QMessageBox, "question", lambda *a: QMessageBox.Yes)
    act.trigger()
    wait(lambda: win.restart)
    assert not win.isVisible()


# ---------- found in review ----------

def test_quoting_an_own_post_doesnt_hide_it(x):
    old = struct("https://p.test", 1, BASE - 99)
    new = struct("https://p.test", 2, BASE)
    new["quoted_status_result"] = {"result": json.loads(json.dumps(old))}
    x.pages = {None: ([new], "p2"), "p2": ([old], None)}
    got = read_all(core.Client(COOKIES, "me").open(("profile", "cats"), threading.Event()))
    assert [m.post for m in got] == [new["rest_id"], old["rest_id"]]


def test_hidden_page_in_between(x):
    x.pages = {None: ([HIDDEN], "p2"), "p2": ([HIDDEN] * 3, "p3"),
               "p3": ([struct("https://p.test", 1, BASE)], None)}
    listing = core.Client(COOKIES, "me").open(("profile", "cats"), threading.Event())
    assert len(read_all(listing)) == 1 and listing.finished and listing.age_hidden


@pytest.mark.parametrize("answer,kind", [
    (({"errors": [{"message": "Could not authenticate you"}]}, 401, "Unauthorized"),
     core.LoginNeeded), (None, core.XError)])
def test_failure_when_reading_starts_again(x, answer, kind):
    client = core.Client(COOKIES, "me")
    listing = client.open(("profile", "cats"), threading.Event())
    read_all(listing, 1)
    client.take_login(core.Client({**COOKIES, "auth_token": "new"}, "me"))

    def fail(asked):
        if answer is None:
            raise requests.ConnectionError("offline")
        return reply(*answer)
    x.fail = ("UserByRestId", fail)
    with pytest.raises(kind):
        read_all(listing)
    x.fail = None
    assert len(read_all(listing)) == 5
    assert listing._reader.cookies.get("auth_token") == "new"


@pytest.mark.parametrize("name", ["UserByScreenName", "UserMedia", "Following"])
@pytest.mark.parametrize("problem,want", [("offline", "internet"), ("503", "having trouble"),
                                          ("timeout", "having trouble"),
                                          ("dependency", "having trouble|part way")])
def test_outages_are_named(x, name, problem, want):
    def fail(asked):
        if problem == "offline":
            raise requests.ConnectionError("no route")
        if problem == "503":
            return reply({}, 503, "Service Unavailable")
        text = {"timeout": "Timeout: Unspecified", "dependency": "Dependency: Internal error."}
        return reply({"errors": [{"message": text[problem]}], "data": {"user": {}}})
    x.fail = (name, fail)
    client = core.Client(COOKIES, "me")
    with pytest.raises(core.XError, match=want) as e:
        if name == "Following":
            client.following(threading.Event())
        else:
            read_all(client.open(("profile", "cats"), threading.Event()))
    assert not isinstance(e.value, core.Outdated)


def test_half_a_following_list_is_an_error(x):
    x.follows = [([person("dogs", "10")], "1")]
    x.fail = ("Following", lambda asked: reply({"data": {"user": {}}}) if "cursor" in asked
              else None)
    with pytest.raises(core.XError, match="part way"):
        core.Client(COOKIES, "me").following(threading.Event())


def detail(*entries):
    return {"data": {"threaded_conversation_with_injections_v2": {"instructions": [
        {"type": "TimelineAddEntries", "entries": list(entries)}]}}}


def test_single_post(x):
    client, stop = core.Client(COOKIES, "me"), threading.Event()
    mine = struct("https://p.test", 1, BASE, slides=2, in_reply_to_user_id_str="50")
    more = {"entryId": "cursor-bottom-1", "content": {"value": "next"}}
    x.detail = detail(entry(mine), entry(struct("https://p.test", 2, BASE)), more)
    listing = client.open(("post", mine["rest_id"]), stop)
    got = read_all(listing)
    assert listing.name == "cats" and len(got) == 2 and not got[0].is_reply and listing.finished
    # hidden: the replies below it aren't searched for it
    x.detail = detail(entry(HIDDEN), entry(struct("https://p.test", 2, BASE)), more)
    x.asked.clear()
    with pytest.raises(core.XError, match="can't see it"):
        client.open(("post", "123"), stop)
    assert len(x.asked) == 1
    x.detail = {"errors": [{"code": 144, "message": "_Missing: No status found with that ID."}],
                "data": {}}
    with pytest.raises(core.XError, match="doesn't exist"):
        client.open(("post", "123"), stop)


def firefox(path, rows):
    db = sqlite3.connect(path)
    db.execute("PRAGMA journal_mode=WAL")
    db.execute("CREATE TABLE moz_cookies (originAttributes, name, value, host)")
    db.commit()
    db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    db.executemany("INSERT INTO moz_cookies VALUES (?,?,?,?)", rows)
    db.commit()
    return db                       # still open, like a running Firefox


def test_firefox_login(tmp_path, monkeypatch):
    monkeypatch.setattr(core.tempfile, "tempdir", str(tmp_path / "tmp"))
    (tmp_path / "tmp").mkdir()
    rows = [("", "auth_token", "A", ".x.com"), ("", "twid", "u%3D1", ".x.com"),
            ("^userContextId=1", "auth_token", "B", ".x.com"),
            ("^userContextId=1", "twid", "u%3D2", ".x.com"),
            ("", "auth_token", "no", ".netflix.com")]
    db = firefox(tmp_path / "a.sqlite", rows)
    source = core.BrowserProfile("firefox", "Firefox", str(tmp_path / "a.sqlite"))
    assert core.read_browser_cookies(source) == {"auth_token": "A", "twid": "u%3D1"}
    db.execute("DELETE FROM moz_cookies WHERE originAttributes='' AND name='twid'")
    db.commit()                     # only the container's login is whole now
    assert core.read_browser_cookies(source) == {"auth_token": "B", "twid": "u%3D2"}
    db.close()
    assert not os.listdir(tmp_path / "tmp")


def test_messages_when_nothing_shows(win):
    broken = struct("https://p.test", 1, BASE)
    broken["legacy"]["extended_entities"]["media"] = ["new shape"]
    win.client.structs = [broken]
    win.load()
    wait(lambda: win.load_stop is None)
    assert "Update the X reader" in win.status.text() and "1 post" in win.status.text()
    text_only = tweet(post_id(1, BASE), [])
    win.client.open = lambda target, stop: core.Listing(win.client, "cats", "1", 1,
                                                        iter([text_only]))
    win.load()
    wait(lambda: win.load_stop is None)
    assert "That post has no pictures" in win.status.text()


def test_login_renewed_while_loading_is_kept(win, monkeypatch):
    monkeypatch.setattr(win, "log_in", lambda *a: pytest.fail("asked to log in again"))
    go, client = threading.Event(), win.client

    def refused(target, stop):
        go.wait(5)
        raise core.LoginNeeded("expired")
    client.open = refused
    win.listing = None
    win.load()
    client.take_login(FakeClient(token="new"))
    go.set()
    wait(lambda: win.load_stop is None)
    assert win.client is client and "login changed" in win.status.text()


def test_sync_waits_are_shown_in_the_panel(followed, monkeypatch):
    win, go = followed, threading.Event()

    def slow(self, stop, progress=None, notify=None):
        notify("limit reached")
        go.wait(5)
        return list(PEOPLE)
    monkeypatch.setattr(FakeClient, "following", slow)
    win._adopt(FakeClient())
    wait(lambda: win.panel.status.text() == "limit reached")
    assert "limit" not in win.status.text()
    go.set()
    wait(lambda: win.follow_stop is None)
    assert "3 accounts" in win.panel.status.text()


def test_unknown_problem_isnt_a_missing_account(x):
    client = core.Client(COOKIES, "me")
    for text, want in (("OverCapacity: Unspecified", "having trouble"),
                       ("Authorization: Denied", "Denied")):
        x.fail = ("UserByScreenName", lambda asked, text=text: reply(
            {"errors": [{"message": text}], "data": {}}))
        with pytest.raises(core.XError, match=want):
            client.open(("profile", "cats"), threading.Event())


def test_earlier_warnings_dont_explain_a_later_failure(x):
    def answer(asked):
        if asked.get("cursor"):
            return reply({"errors": [{"message": ""}]}, 404, "Not Found")
        x.fail = None
        page = x("https://x.com/i/api/graphql/a/UserMedia", {"variables": "{}"}).json()
        x.fail = ("UserMedia", answer)
        return reply({**page, "errors": [{"message": "Dependency: Unspecified"}]})
    x.fail = ("UserMedia", answer)
    listing = core.Client(COOKIES, "me").open(("profile", "cats"), threading.Event())
    with pytest.raises(core.Outdated):
        read_all(listing)
    assert listing.loaded == 2


def test_refused_browser_login_mentions_the_update(x, monkeypatch):
    monkeypatch.setattr(core, "read_browser_cookies", lambda source: dict(COOKIES))
    refused = reply({}, 403, "Forbidden")
    refused._content = b""                              # as X really sends it
    x.fail = ("UserByRestId", lambda asked: refused)
    with pytest.raises(core.LoginNeeded, match="Update the X reader"):
        core.Client.from_browser(core.BrowserProfile("chrome", "Chrome", "/n"), threading.Event())
    assert core.saved_logins() == []


def test_ticks_made_during_an_update_are_asked_about(win, monkeypatch):
    go, asked = threading.Event(), []
    monkeypatch.setattr(gui, "get_update", lambda: go.wait(5) and "")
    monkeypatch.setattr(QMessageBox, "question", lambda *a: asked.append(1) or QMessageBox.No)
    win._update_and_restart()
    win._tick_all()
    go.set()
    wait(lambda: not win.updating)
    QTest.qWait(20)
    assert asked == [1] and win.isVisible() and win.model.ticked and not win.restart


# ---------- folders for the accounts you follow ----------

def tree(win, parent=None):
    """The list as nested names: {folder: {...}} and usernames, top to bottom."""
    p = win.panel.proxy
    parent = parent if parent is not None else gui.QModelIndex()
    out = []
    for r in range(p.rowCount(parent)):
        i = p.index(r, 0, parent)
        a = i.data(gui.MediaRole)
        out.append(a.username if a is not None else {i.data(): tree(win, i)})
    return out


def row_of(win, name):
    return next(i for i in win.panel._rows() if i.data() in (name, f"@{name}"))


def folders_file(win, name="me"):
    return win._folders_path(name)


def answers(monkeypatch, *names):
    names = list(names)
    monkeypatch.setattr(gui.QInputDialog, "getText",
                        lambda *a: (names.pop(0), True) if names else ("", False))


def pick(win, *names):
    lst = win.panel.list
    lst.clearSelection()
    for n in names:
        lst.selectionModel().select(row_of(win, n), gui.QItemSelectionModel.Select)


def drag_rows(win, onto, *names):
    """Drop those rows on another one (or on the empty space below, for None)."""
    from PySide6.QtCore import QPointF
    from PySide6.QtGui import QDragMoveEvent, QDropEvent
    pick(win, *names)
    lst, model = win.panel.list, win.panel.proxy
    data = model.mimeData(lst.selectedIndexes())
    pos = lst.visualRect(row_of(win, onto)).center() if onto else \
        QPoint(20, lst.viewport().height() - 3)
    lst.setState(lst.State.DraggingState)
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", DeprecationWarning)
        move = QDragMoveEvent(pos, Qt.MoveAction, data, Qt.LeftButton, Qt.NoModifier)
    lst.dragMoveEvent(move)
    drop = QDropEvent(QPointF(pos), Qt.MoveAction, data, Qt.LeftButton, Qt.NoModifier)
    if move.isAccepted():
        lst.dropEvent(drop)
    lst.setState(lst.State.NoState)
    QTest.qWait(20)
    return move.isAccepted()


@pytest.fixture
def sorted_(followed):
    """Pets: dogs, with Wild inside it: birds. cats_daily isn't in a folder."""
    win = followed
    adopt(win)
    pets = win.panel.folders.add("Pets")
    wild = win.panel.folders.add("Wild", pets)
    win.panel.move_to(["dogs"], [], pets)
    win.panel.move_to(["birds"], [], wild)
    return win


SORTED = [{"Pets": [{"Wild": ["birds"]}, "dogs"]}, "cats_daily"]


def sync(win, people):
    win.client.follows = list(people)
    win._sync_clicked()
    wait(lambda: win.follow_stop is None)


def test_new_folder_and_moving_by_menu(followed, monkeypatch):
    win = followed
    assert not win.panel.folder_btn.isEnabled()             # no list to sort yet
    adopt(win)
    answers(monkeypatch, "  Pets ", "pets", "Wild & free")
    QTest.mouseClick(win.panel.folder_btn, Qt.LeftButton)
    assert tree(win) == [{"Pets": []}, "birds", "cats_daily", "dogs"]
    pick(win, "dogs", "birds")
    to = next(a.menu() for a in win.panel.menu().actions() if a.text() == "Move to")
    next(a for a in to.actions() if a.text() == "Pets").trigger()
    assert tree(win) == [{"Pets": ["birds", "dogs"]}, "cats_daily"]
    win.panel.new_folder()                                  # the name is taken: numbered
    assert tree(win)[1] == {"pets (2)": []}
    pick(win, "birds")
    to = next(a.menu() for a in win.panel.menu().actions() if a.text() == "Move to")
    to.actions()[0].trigger()                               # into a new folder
    assert {"Wild & free": ["birds"]} in tree(win)
    pick(win, "birds")
    to = next(a.menu() for a in win.panel.menu().actions() if a.text() == "Move to")
    assert "Wild && free" in [a.text() for a in to.actions()]
    win.panel.new_folder()                                  # cancelled
    assert len(win.panel.folders.folders) == 3
    assert stat.S_IMODE(os.stat(folders_file(win)).st_mode) == 0o600


def test_folders_survive_syncs(sorted_):
    win = sorted_
    assert tree(win) == SORTED
    sync(win, [*PEOPLE, core.Followed("ants")])             # someone new: not in a folder
    assert tree(win) == [SORTED[0], "ants", "cats_daily"]
    sync(win, PEOPLE[2:])                                   # an incomplete reply, or unfollowed
    assert tree(win) == [{"Pets": [{"Wild": []}]}, "cats_daily"]
    sync(win, PEOPLE)                                       # back where they were
    assert tree(win) == SORTED


def test_folders_survive_a_restart(sorted_, web):
    win = sorted_
    win.panel.list.collapse(row_of(win, "Wild"))
    again = gui.Window(QSettings(win.settings.fileName(), QSettings.IniFormat))
    try:
        again.show()
        c = FakeClient()
        c.follows = list(PEOPLE)
        again._adopt(c)
        wait(lambda: again.follow_stop is None)
        assert tree(again) == SORTED
        assert again.panel.list.isExpanded(row_of(again, "Pets"))
        assert not again.panel.list.isExpanded(row_of(again, "Wild"))
        sync(again, PEOPLE)
        assert not again.panel.list.isExpanded(row_of(again, "Wild"))
    finally:
        again.close()


def test_renamed_accounts_stay_in_their_folder(sorted_):
    win = sorted_
    ids = [core.Followed("dogs", id="1"), core.Followed("birds", id="2"),
           core.Followed("cats_daily", id="3")]
    sync(win, ids)
    sync(win, [core.Followed("hounds", id="1"), ids[1], ids[2]])
    assert tree(win) == [{"Pets": [{"Wild": ["birds"]}, "hounds"]}, "cats_daily"]
    assert "hounds" in open(folders_file(win)).read()
    # two trade names, and each still stays where it was
    sync(win, [core.Followed("birds", id="1"), core.Followed("hounds", id="2"), ids[2]])
    assert tree(win) == [{"Pets": [{"Wild": ["hounds"]}, "birds"]}, "cats_daily"]
    # a name someone else gave up
    sync(win, [core.Followed("birds", id="1"), core.Followed("hounds", id="2")])
    sync(win, [core.Followed("birds", id="1"), core.Followed("robins", id="2")])
    sync(win, [core.Followed("hounds", id="1"), core.Followed("robins", id="2")])
    assert tree(win) == [{"Pets": [{"Wild": ["robins"]}, "hounds"]}]


def test_the_saved_list_keeps_account_numbers(tmp_path):
    path = str(tmp_path / "f.json")
    core.save_following(path, [core.Followed("dogs", id="42")], 5.0)
    assert core.load_following(path)[1][0].id == "42"


def test_dragging(sorted_):
    win = sorted_
    assert drag_rows(win, "Wild", "cats_daily", "dogs")          # onto a folder
    assert tree(win) == [{"Pets": [{"Wild": ["birds", "cats_daily", "dogs"]}]}]
    assert drag_rows(win, None, "dogs")                          # onto the empty space: out of folders
    assert tree(win) == [{"Pets": [{"Wild": ["birds", "cats_daily"]}]}, "dogs"]
    assert drag_rows(win, "birds", "dogs")                       # onto an account: into its folder
    assert tree(win) == [{"Pets": [{"Wild": ["birds", "cats_daily", "dogs"]}]}]
    assert not drag_rows(win, "Wild", "Pets")                    # not into itself
    assert drag_rows(win, None, "Wild", "birds")                 # birds goes along in its folder
    assert tree(win) == [{"Pets": []}, {"Wild": ["birds", "cats_daily", "dogs"]}]
    saved, problem = core.load_folders(folders_file(win))
    assert not problem and [f.name for f in saved.folders] == ["Pets", "Wild"]


def test_the_mouse_starts_a_drag(sorted_, monkeypatch):
    win = sorted_
    lst, dragged, opened = win.panel.list, [], []
    monkeypatch.setattr(gui.FollowTree, "startDrag", lambda self, actions: dragged.append(
        gui.moving(self.selectedIndexes())), raising=False)
    monkeypatch.setattr(win, "load", lambda: opened.append(win.target.text()))
    start = lst.visualRect(row_of(win, "cats_daily")).center()
    QTest.mousePress(lst.viewport(), Qt.LeftButton, Qt.NoModifier, start)
    for dy in (10, 30, 50):
        QTest.mouseMove(lst.viewport(), start - QPoint(0, dy))
    QTest.mouseRelease(lst.viewport(), Qt.LeftButton, Qt.NoModifier, start - QPoint(0, 50))
    assert dragged[0] == (["cats_daily"], []) and not opened


def test_removing_a_folder_keeps_whats_in_it(sorted_, monkeypatch):
    win = sorted_
    asked = []
    monkeypatch.setattr(QMessageBox, "question", lambda *a: asked.append(a) or QMessageBox.No)
    pick(win, "Wild")
    QTest.keyClick(win.panel.list, Qt.Key_Delete)
    assert asked and tree(win) == SORTED
    monkeypatch.setattr(QMessageBox, "question", lambda *a: QMessageBox.Yes)
    QTest.keyClick(win.panel.list, Qt.Key_Delete)
    assert tree(win) == [{"Pets": ["birds", "dogs"]}, "cats_daily"]
    pick(win, "Pets")
    answers(monkeypatch, "Animals")
    QTest.keyClick(win.panel.list, Qt.Key_F2)
    assert tree(win) == [{"Animals": ["birds", "dogs"]}, "cats_daily"]
    pick(win, "dogs")
    QTest.keyClick(win.panel.list, Qt.Key_Delete)           # does nothing to an account
    assert len(win.panel.usernames()) == 3 and tree(win)[0] == {"Animals": ["birds", "dogs"]}


def test_filter_looks_inside_closed_folders(sorted_):
    win = sorted_
    lst = win.panel.list
    lst.collapse(row_of(win, "Pets"))
    QTest.keyClicks(win.panel.filter, "bird")
    assert tree(win) == [{"Pets": [{"Wild": ["birds"]}]}]
    assert lst.isExpanded(row_of(win, "Pets")) and lst.currentIndex().data() == "@birds"
    win.panel.filter.setText("pets")                        # a folder's name shows what's in it
    assert tree(win) == SORTED[:1]
    win.panel.filter.setText("bird")
    QTest.keyClick(win.panel.filter, Qt.Key_Return)
    wait(lambda: win.listing is not None and win.load_stop is None)
    assert win.listing.name == "birds"
    win.panel.filter.clear()
    assert tree(win) == SORTED and not lst.isExpanded(row_of(win, "Pets"))   # as it was left


def test_clicks_in_the_tree(sorted_, monkeypatch):
    win = sorted_
    lst, opened = win.panel.list, []
    monkeypatch.setattr(win, "load", lambda: opened.append(win.target.text()))

    def click_row(name, mods=Qt.NoModifier):
        QTest.mouseClick(lst.viewport(), Qt.LeftButton, mods, lst.visualRect(row_of(win, name))
                         .center())
    click_row("Pets")
    assert not lst.isExpanded(row_of(win, "Pets")) and not opened
    click_row("Pets")
    assert lst.isExpanded(row_of(win, "Pets"))
    click_row("dogs")
    assert opened == ["dogs"]
    click_row("cats_daily", Qt.ControlModifier)             # highlights, doesn't open
    assert opened == ["dogs"] and len(lst.selectedIndexes()) == 2


def test_sync_doesnt_open_folders_or_lose_the_highlight(sorted_):
    win = sorted_
    lst = win.panel.list
    lst.setCurrentIndex(row_of(win, "birds"))
    pick(win, "birds", "cats_daily")
    sync(win, PEOPLE)
    assert sorted(i.data() for i in lst.selectedIndexes()) == ["@birds", "@cats_daily"]
    assert lst.currentIndex().data() == "@birds"
    lst.collapse(row_of(win, "Pets"))
    sync(win, PEOPLE)
    assert not lst.isExpanded(row_of(win, "Pets"))


def test_each_login_has_its_own_folders(sorted_):
    win = sorted_
    other = FakeClient("other")
    other.follows = list(PEOPLE)
    win._adopt(other)
    wait(lambda: win.follow_stop is None)
    assert tree(win) == ["birds", "cats_daily", "dogs"]
    adopt(win)
    assert tree(win) == SORTED


def test_log_out_keeps_the_folders(sorted_, monkeypatch):
    win = sorted_
    monkeypatch.setattr(core, "forget_login", lambda name: None)
    monkeypatch.setattr(QMessageBox, "question", lambda *a: QMessageBox.Yes)
    win._log_out()
    assert tree(win) == [] and not win.panel.folder_btn.isEnabled()
    adopt(win)
    assert tree(win) == SORTED


def test_damaged_folders_file_is_set_aside(followed):
    win = followed
    for bad in ('{"half', '[]', '{"open": true, "folders": [{"name": 3}]}', '{"folders": 5}'):
        with open(folders_file(win), "w") as f:
            f.write(bad)
        folders, problem = core.load_folders(folders_file(win))
        assert folders.folders == [] and "Couldn't read your folders" in problem
        assert not os.path.exists(folders_file(win))
        assert open(folders_file(win) + ".damaged").read() == bad
    assert core.load_folders(folders_file(win))[1] == ""    # a missing one is normal
    adopt(win)
    assert len(panel_rows(win)) == 3


def test_folder_deeds_after_a_switch_are_dropped(sorted_):
    """A drop or a question that finishes after another login's list came up."""
    win = sorted_
    old = win.panel.folders.folders[0]
    win.panel.set_accounts(PEOPLE, core.Folder())
    win.panel.move_to(["dogs"], [], old)
    assert tree(win) == ["birds", "cats_daily", "dogs"]


# ---------- where files go ----------

def ask(win, monkeypatch, answer):
    """Answer the "Save to" question. Returns the folders it suggested."""
    asked = []

    def where(self, suggested, count):
        asked.append(suggested)
        return answer(suggested) if callable(answer) else answer
    monkeypatch.setattr(gui.Window, "_ask_where", where)
    return asked


def in_dialog(kind, act):
    """Run act(dialog) once a window of that kind is open."""
    def look():
        dialog = app.activeModalWidget()
        if isinstance(dialog, kind):
            act(dialog)
        else:
            QTimer.singleShot(10, look)
    QTimer.singleShot(0, look)


def press(dialog, button):
    QTest.mouseClick(dialog.buttons.button(button), Qt.LeftButton)


def tick_one(win, row=0):
    win._untick_all()
    win.model.set_ticked([shown(win)[row].key], True)


@pytest.fixture
def pets(win):
    """The open account, cats, is in Pets / Big & small."""
    win.client.follows = [core.Followed("cats"), core.Followed("dogs")]
    win._following_for(win.client)
    wait(lambda: win.follow_stop is None)
    folder = win.panel.folders.add("Pets")
    win.panel.move_to(["cats"], [], win.panel.folders.add("Big & small", folder))
    assert "cats" in win._sorted_places()
    return win


def test_download_asks_where_and_remembers(win, tmp_path, monkeypatch):
    base = tmp_path / "out"
    asked = ask(win, monkeypatch, str(base / "Best of" / "2024"))
    tick_one(win)
    get(win)
    assert asked == [str(base / "cats")]                    # suggests what it always did
    assert len(os.listdir(base / "Best of" / "2024")) == 1 and not (base / "cats").exists()
    assert len(win.model.saved) == 1
    win.load()
    wait(lambda: win.load_stop is None)
    assert len(win.model.saved) == 1                        # looked for where they went
    tick_one(win, 1)
    get(win)
    assert asked[1] == str(base / "Best of" / "2024")
    win.settings.setValue("folder", str(tmp_path / "new"))  # moves along with the default folder
    assert win._folder() == str(tmp_path / "new" / "Best of" / "2024")
    ask(win, monkeypatch, str(tmp_path / "elsewhere"))
    tick_one(win, 2)
    get(win)
    win.settings.setValue("folder", str(base))
    assert win._folder() == str(tmp_path / "elsewhere")     # outside it: stays
    ask(win, monkeypatch, str(base / "cats"))
    tick_one(win, 3)
    get(win)
    assert win._asked_places() == {} and win._folder() == str(base / "cats")
    win.settings.setValue("asked", "[broken")
    assert win._folder() == str(base / "cats")


def test_cancelling_the_question_downloads_nothing(win, tmp_path, monkeypatch):
    ask(win, monkeypatch, None)
    tick_one(win)
    win._download_clicked()
    assert win.download_stop is None and len(win.model.ticked) == 1
    assert not (tmp_path / "out").exists() and win._asked_places() == {}


def test_sorted_accounts_save_into_their_folder(pets, tmp_path, monkeypatch):
    win, base = pets, tmp_path / "out"
    asked = ask(win, monkeypatch, lambda suggested: suggested)
    assert "saves into" in win.where.text() and win.where.text().endswith("Pets/Big & small/cats")
    tick_one(win)
    get(win)
    assert not asked and len(os.listdir(base / "Pets" / "Big & small" / "cats")) == 1
    win.settings.setValue("folder_per_account", "false")
    tick_one(win, 1)
    get(win)
    assert not asked
    assert sum(p.is_file() for p in (base / "Pets" / "Big & small").iterdir()) == 1
    win.settings.setValue("save_by_folder", "false")        # asks again, as for anyone
    tick_one(win, 2)
    get(win)
    assert asked == [str(base / "cats")] and len(os.listdir(base / "cats")) == 1
    win._update()
    assert "Asks where to save" in win.where.text()


def test_accounts_not_followed_any_more_are_asked_about(pets, tmp_path, monkeypatch):
    win = pets
    win.client.follows = [core.Followed("dogs")]
    win._sync_clicked()
    wait(lambda: win.follow_stop is None)
    asked = ask(win, monkeypatch, None)
    tick_one(win)
    win._download_clicked()
    assert asked == [str(tmp_path / "out" / "cats")]


def test_saved_marks_follow_the_folder(pets, tmp_path):
    win = pets
    tick_one(win)
    get(win)
    assert len(win.model.saved) == 1
    win.panel.move_to(["cats"], [], win.panel.folders)      # out of its folder
    assert win.disk_folder == str(tmp_path / "out" / "cats") and not win.model.saved
    win.panel.move_to(["cats"], [], win.panel.folders.folders[0].folders[0])
    assert len(win.model.saved) == 1
    # sorted while downloading: this download finishes where it started
    win._tick_all()
    win._download_clicked()
    win.panel.move_to(["cats"], [], win.panel.folders.folders[0])
    assert win.disk_folder.endswith("Pets/Big & small/cats")
    wait(lambda: win.download_stop is None, 20000)
    assert len(saved_in(tmp_path / "out" / "Pets" / "Big & small" / "cats")) == 22
    assert win.disk_folder.endswith("Pets/cats") and not win.model.saved


def test_folder_names_are_safe_on_disk():
    assert core.disk_name("Art / Ink") == "Art - Ink"
    assert core.disk_name("..") == "Folder" and core.disk_name(".hidden") == "hidden"
    assert core.disk_name("../../etc") == "-..-etc"
    assert core.disk_name("Föö & 🐈") == "Föö & 🐈"


def test_save_window(win, tmp_path, monkeypatch):
    monkeypatch.setattr(gui.Window, "_ask_where", REAL_ASK_WHERE)
    base = tmp_path / "out"
    (base / "Art").mkdir(parents=True)
    (base / "note.txt").write_text("x")
    seen = {}

    def act(d):
        save = d.buttons.button(d.buttons.StandardButton.Save)
        seen["start"] = d.where.text(), d.note.text(), save.isEnabled()
        d.where.setText("note.txt/deeper")                  # a file is in the way
        seen["file"] = d.note.text(), save.isEnabled()
        d.where.setText("/somewhere/else")
        seen["absolute"] = d.folder()
        d.where.setText("")
        seen["empty"] = d.folder()
        d.tree.setCurrentIndex(d.files.index(str(base / "Art")))
        seen["picked"] = d.where.text(), d.note.text()
        monkeypatch.setattr(gui.QFileDialog, "getExistingDirectory",
                            lambda *a: seen.setdefault("from", a[-1]) and str(tmp_path))
        d._elsewhere()
        seen["outside"] = d.where.text()
        d.where.setText("Art/New one")
        QTest.keyClick(d.where, Qt.Key_Return)              # Enter saves
    in_dialog(gui.SaveDialog, act)
    tick_one(win)
    get(win)
    assert seen["start"][0] == "cats" and "a new folder" in seen["start"][1] and seen["start"][2]
    assert "is a file" in seen["file"][0] and not seen["file"][1]
    assert seen["absolute"] == "/somewhere/else" and seen["empty"] == str(base)
    assert seen["picked"][0] == "Art" and "new folder" not in seen["picked"][1]
    assert seen["from"] == str(base / "Art") and seen["outside"] == str(tmp_path)
    assert len(os.listdir(base / "Art" / "New one")) == 1 and not (base / "cats").exists()


def test_save_window_without_a_default_folder_yet(win, tmp_path, monkeypatch):
    monkeypatch.setattr(gui.Window, "_ask_where", REAL_ASK_WHERE)
    tick_one(win)
    in_dialog(gui.SaveDialog, lambda d: press(d, d.buttons.StandardButton.Cancel))
    win._download_clicked()
    assert not (tmp_path / "out").exists() and win.download_stop is None and not win.asking
    in_dialog(gui.SaveDialog, lambda d: press(d, d.buttons.StandardButton.Save))
    get(win)
    assert len(os.listdir(tmp_path / "out" / "cats")) == 1


def test_settings_window(pets, tmp_path):
    win, other = pets, tmp_path / "other"
    (other / "Pets" / "Big & small").mkdir(parents=True)
    (tmp_path / "file").write_text("x")

    def cancel(d):
        d.base.setText("/nowhere")
        d.by_folder.setChecked(False)
        press(d, d.buttons.StandardButton.Cancel)
    in_dialog(gui.SettingsDialog, cancel)
    QTest.mouseClick(win.settings_btn, Qt.LeftButton)
    assert win._base() == str(tmp_path / "out") and win._is_on("save_by_folder")

    def change(d):
        ok = d.buttons.button(d.buttons.StandardButton.Ok)
        assert d.by_folder.isChecked() and d.per_account.isChecked()
        d.base.setText(str(tmp_path / "file"))
        assert not ok.isEnabled()
        d.base.setText(str(other))
        assert "Art/someone" in d.note.text()
        d.per_account.setChecked(False)
        assert ok.isEnabled() and "Art/someone" not in d.note.text()
        press(d, d.buttons.StandardButton.Ok)
    in_dialog(gui.SettingsDialog, change)
    win._show_settings()
    assert win._folder() == str(other / "Pets" / "Big & small") == win.disk_folder
    again = QSettings(win.settings.fileName(), QSettings.IniFormat)
    win.settings.sync()
    again.sync()
    assert again.value("folder") == str(other) and again.value("folder_per_account") == "false"

    def off(d):
        d.by_folder.setChecked(False)
        assert not d.per_account.isEnabled()
        d.base.clear()                                      # empty: the usual place
        press(d, d.buttons.StandardButton.Ok)
    in_dialog(gui.SettingsDialog, off)
    win._show_settings()
    assert win._base() == gui.DEFAULT_OUT and win._sorted_places() == {}


def test_update_waits_for_the_save_window(win, monkeypatch):
    monkeypatch.setattr(gui, "get_update", lambda: "")
    monkeypatch.setattr(QMessageBox, "question", lambda *a: QMessageBox.Yes)
    tick_one(win)
    win.asking = True                   # the window is open
    win._update_and_restart()
    QTest.qWait(400)
    assert win.isVisible() and win.updating
    win.asking = False
    wait(lambda: not win.isVisible())
    assert win.restart


# ---------- posts with several pictures ----------

def load_posts(win, *structs):
    win.client.structs = list(structs)
    win.load()
    wait(lambda: win.load_stop is None)


def slide(caption, taken=BASE, count=6):
    return core.Media("5", 1, count, taken, False, False, False, "f", "p", "t", caption=caption)


def test_slides_go_into_a_folder_named_after_the_caption(win, web, tmp_path):
    folder = tmp_path / "out" / "cats"
    load_posts(win, struct(web, 1, BASE, slides=3, caption="Day 1: at the beach\n\n#sea #sun"),
               struct(web, 2, BASE - 50, caption="just one"),
               struct(web, 3, BASE - 86400, slides=2, caption=""))
    win._tick_all()
    get(win)
    beach = "Day 1- at the beach #sea #sun"
    assert saved_in(folder) == sorted([
        *(f"{beach}/2023-11-14_22-13-20_UTC_{post_id(1, BASE)}_{n}.jpg" for n in (1, 2, 3)),
        f"2023-11-14_22-12-30_UTC_{post_id(2, BASE - 50)}.jpg",     # one picture stays outside
        *(f"2023-11-13_22-13-20_UTC/2023-11-13_22-13-20_UTC_{post_id(3, BASE - 86400)}_{n}.jpg"
          for n in (1, 2))])
    assert len(win.model.saved) == 6
    win.load()                                              # recognised next time
    wait(lambda: win.load_stop is None)
    assert len(win.model.saved) == 6
    assert beach in win.model.paths[(post_id(1, BASE), 2)]


def test_later_slides_join_the_rest_of_the_post(win, web, tmp_path):
    folder = tmp_path / "out" / "cats"
    load_posts(win, struct(web, 1, BASE, slides=3, caption="Before"))
    tick_one(win)
    get(win)
    load_posts(win, struct(web, 1, BASE, slides=3, caption="Edited since"))
    assert win.model.saved == {(post_id(1, BASE), 1)}
    win._tick_all()
    get(win)
    assert {os.path.dirname(f) for f in saved_in(folder)} == {"Before"}
    assert len(saved_in(folder)) == 3


def test_posts_with_the_same_caption_get_their_own_folders(win, web, tmp_path):
    folder = tmp_path / "out" / "cats"
    same = [struct(web, n, BASE - ago, slides=2, caption="Cat" if n != 3 else "CAT")
            for n, ago in ((1, 0), (2, 0), (3, 60), (4, 86400 * 3))]
    load_posts(win, *same[:1])
    win._tick_all()
    get(win)
    load_posts(win, *same)
    assert len(win.model.saved) == 2
    win._tick_all()
    get(win)
    homes = {}
    for f in folder.rglob("*.jpg"):
        homes.setdefault(f.parent.name, set()).add(f.stem.split("_")[3])
    assert homes.pop("Cat") == {post_id(1, BASE)}
    assert len(homes) == 3 and all(len(posts) == 1 for posts in homes.values())
    assert "Cat (2023-11-11)" in homes
    win.load()
    wait(lambda: win.load_stop is None)
    assert len(win.model.saved) == 8


def test_slides_saved_before_there_were_folders_still_count(win, web, tmp_path):
    folder = tmp_path / "out" / "cats"
    folder.mkdir(parents=True)
    load_posts(win, struct(web, 1, BASE, slides=3, caption="Trip"))
    (folder / f"{shown(win)[0].stem}.jpg").write_bytes(b"x")
    (folder / "Something else").mkdir()
    (folder / "Something else" / f"{FIRST}.jpg").write_bytes(b"x")   # from a post with only one
    win._recheck()
    assert win.model.saved == {(post_id(1, BASE), 1)}
    win._tick_all()
    get(win)
    assert len(saved_in(folder / "Trip")) == 2


def test_failed_slides_leave_no_empty_folder(win, web, tmp_path, monkeypatch):
    monkeypatch.setattr(core, "DOWNLOAD_TRIES", 1)
    monkeypatch.setattr(QMessageBox, "warning", lambda *a: None)
    load_posts(win, struct(web, 1, BASE, slides=2, caption="Trip"))
    for i, m in enumerate(win.model.rows):
        win.model.rows[i] = core.Media(**{**m.__dict__, "file_url": f"{web}/short/0/1.jpg"})
    win._tick_all()
    get(win)
    assert len(win.model.ticked) == 2 and not (tmp_path / "out" / "cats" / "Trip").exists()


@pytest.mark.parametrize("caption,name", [
    ("  Two\n\nlines\t here ", "Two lines here"),
    ('What? "This" <is> a|b*c', "What This is abc"),
    ("a/b\\c", "a-b-c"),
    ("../../etc/passwd", "-..-etc-passwd"),
    ("...", "2023-11-14_22-13-20_UTC"),
    ("???", "2023-11-14_22-13-20_UTC"),
    ("The end...", "The end"),
    ("New https://t.co/abc12 prints: https://t.co/x", "New prints"),
    ("https://t.co/abc12", "2023-11-14_22-13-20_UTC"),
    ("half \ud83d of one", "half of one"),
    ("👨\u200d👩\u200d👧 family", "👨\u200d👩\u200d👧 family"),
])
def test_captions_as_folder_names(caption, name, tmp_path):
    assert slide(caption).folder_name == name
    (tmp_path / name).mkdir()


def test_long_captions_are_cut_between_words(tmp_path):
    name = slide("word " * 200).folder_name
    assert name.endswith("word") and 90 < len(name) <= 100
    for text in ("x" * 500, "🐈" * 500, "é" * 500):
        name = slide(text).folder_name
        assert 40 < len(name) <= 100 and len(name.encode()) <= 180
        (tmp_path / f"{name} (2023-11-14_22-13-20_UTC)").mkdir()


# ---------- unticking what's saved already ----------

def save_first(win, count):
    """Save the first few pictures, then highlight nothing."""
    click(win, spot(win, 0))
    click(win, spot(win, count - 1), Qt.ShiftModifier)
    win._toggle_highlighted()
    get(win)
    assert len(win.model.saved) == count and not win.model.ticked
    win.view.clearSelection()
    wait(lambda: not win.untick_saved_btn.isVisible())


def test_untick_saved_shows_only_with_saved_ones_highlighted(win):
    button = win.untick_saved_btn
    win.view.selectAll()
    app.processEvents()
    assert not button.isVisible()                       # nothing is saved yet
    save_first(win, 3)
    others = [b.pos().x() for b in (win.tick_btn, win.tick_all_btn, win.untick_btn)]
    click(win, spot(win, 4))
    app.processEvents()
    assert not button.isVisible()
    click(win, spot(win, 2), Qt.ControlModifier)
    wait(button.isVisible)
    assert not button.isEnabled() and button.text() == "Untick saved"   # none is ticked
    QTest.keyClick(win.view, Qt.Key_Space)
    wait(button.isEnabled)
    assert button.text() == "Untick 1 saved"
    assert [b.pos().x() for b in (win.tick_btn, win.tick_all_btn, win.untick_btn)] == others
    QTest.keyClick(win.view, Qt.Key_Escape)
    wait(lambda: not button.isVisible())


def test_untick_saved_leaves_the_new_ones(win):
    save_first(win, 3)
    saved, everything = set(win.model.saved), {m.key for m in shown(win)}
    QTest.keyClick(win.view, Qt.Key_A, Qt.ControlModifier)
    QTest.keyClick(win.view, Qt.Key_Space)
    assert win.model.ticked == everything
    wait(win.untick_saved_btn.isEnabled)
    assert win.untick_saved_btn.text() == "Untick 3 saved"
    QTest.mouseClick(win.untick_saved_btn, Qt.LeftButton)
    assert win.model.ticked == everything - saved
    assert win.model.saved == saved                     # they still count as saved
    assert len(win.view.highlighted_keys()) == len(everything) and win.view.hasFocus()
    app.processEvents()
    assert win.untick_saved_btn.isVisible() and not win.untick_saved_btn.isEnabled()


def test_untick_saved_only_touches_the_highlight(win):
    save_first(win, 3)
    win._tick_all()
    click(win, spot(win, 1))
    click(win, spot(win, 5), Qt.ControlModifier)
    wait(win.untick_saved_btn.isEnabled)
    kept = {m.key for m in shown(win)} - {shown(win)[1].key}
    QTest.mouseClick(win.untick_saved_btn, Qt.LeftButton)
    assert win.model.ticked == kept


def test_untick_saved_follows_the_folder(win, tmp_path):
    save_first(win, 2)
    QTest.keyClick(win.view, Qt.Key_A, Qt.ControlModifier)
    wait(win.untick_saved_btn.isVisible)
    win.settings.setValue("folder", str(tmp_path / "elsewhere"))
    win._recheck()                                      # nothing is saved in there
    assert not win.untick_saved_btn.isVisible()


def test_untick_saved_in_the_right_click_menu(win, monkeypatch):
    menus = []

    class Menu(gui.QMenu):
        def exec(self, *a):
            menus.append({a.text(): a for a in self.actions()})
    monkeypatch.setattr(gui, "QMenu", Menu)
    save_first(win, 2)
    QTest.keyClick(win.view, Qt.Key_A, Qt.ControlModifier)
    win._context_menu(spot(win, 0))
    assert not any("saved" in text for text in menus[-1])       # none is ticked
    QTest.keyClick(win.view, Qt.Key_Space)
    win._context_menu(spot(win, 0))
    menus[-1]["Untick 2 saved"].trigger()
    assert win.model.ticked and not win.model.ticked & win.model.saved


# ---------- new posts ----------

@pytest.fixture
def site(followed, monkeypatch):
    """The Following list with accounts whose number of posts the test decides. An error in
    place of a number is raised."""
    posts = {"dogs": 10, "birds": 20, "cats_daily": 30}
    asked = []

    def post_count(self, account, stop):
        asked.append(account.username)
        n = posts[account.username]
        if isinstance(n, Exception):
            raise n
        return n
    plain_open = FakeClient.open

    def open_(self, target, stop):
        listing = plain_open(self, target, stop)
        listing.total = posts.get(target[1])
        return listing
    monkeypatch.setattr(FakeClient, "post_count", post_count)
    monkeypatch.setattr(FakeClient, "open", open_)
    monkeypatch.setattr(core, "CHECK_PAUSE", (0, 0))
    followed.site, followed.asked = posts, asked
    adopt(followed)
    return followed


ALL = {"dogs", "birds", "cats_daily"}


def check(win, *names):
    """Check these accounts, or everyone, one by one."""
    win.panel.check_wanted.emit(set(names or ALL))
    wait(lambda: win.news_stop is None)
    return win.panel.status.text()


def light_blue(win, name):
    """How much light blue text there is in a row of the list, right of the picture."""
    lst = win.panel.list
    lst.clearSelection()                    # the highlight is blue too
    app.processEvents()
    ratio = lst.devicePixelRatioF()
    r = lst.visualRect(row_of(win, name)).adjusted(gui.AVATAR + 12, 0, 0, 0)
    image = lst.viewport().grab(r).toImage()
    want = gui.NEW_ON_LIGHT if lst.palette().color(gui.QPalette.Base).lightness() > 127 \
        else gui.NEW_ON_DARK
    near = 0
    for y in range(image.height()):
        for x in range(image.width()):
            c = image.pixelColor(x, y)
            near += (abs(c.red() - want.red()) + abs(c.green() - want.green())
                     + abs(c.blue() - want.blue())) < 12
    return near / ratio ** 2


def open_account(win, name):
    win._follow_chosen(name)
    wait(lambda: win.listing is not None and win.listing.name == name and win.load_stop is None)


def test_new_posts_text():
    assert gui.new_posts(1) == "(1 New Post!)"
    assert gui.new_posts(3) == "(3 New Posts!)" and gui.new_posts(1234) == "(1,234 New Posts!)"


def test_new_posts_show_next_to_the_account(site):
    win = site
    assert "first check" in check(win)
    assert win.panel.model.news == {} and not light_blue(win, "dogs")
    win.site["dogs"] = 13
    win.site["cats_daily"] = 31
    assert "Checked 3 accounts. 2 have new posts." in check(win)
    assert win.panel.model.news == {"dogs": 3, "cats_daily": 1}
    assert light_blue(win, "dogs") > 10 and light_blue(win, "cats_daily") > 10
    assert not light_blue(win, "birds")
    win.site["dogs"] = 14
    check(win)
    assert win.panel.model.news["dogs"] == 4                # since it was opened, not checked


def test_opening_an_account_clears_its_new_posts(site):
    win = site
    check(win)
    win.site.update(dogs=13, birds=25)
    check(win)
    open_account(win, "dogs")
    assert win.panel.model.news == {"birds": 5} and not light_blue(win, "dogs")
    check(win)
    assert win.panel.model.news == {"birds": 5}
    win.site["dogs"] = 15
    check(win)
    assert win.panel.model.news == {"birds": 5, "dogs": 2}


def test_opening_counts_as_the_first_check(site):
    win = site
    open_account(win, "dogs")
    win.site["dogs"] = 12
    assert check(win, "dogs") == "@dogs has 2 new posts."


def test_a_failed_opening_keeps_the_new_posts(site, monkeypatch):
    win = site
    check(win)
    win.site["dogs"] = 11
    check(win)

    def fail(self, limit, stop, on_media):
        raise core.RateLimited("Slow down.")
    monkeypatch.setattr(core.Listing, "read", fail)
    open_account(win, "dogs")
    assert win.panel.model.news == {"dogs": 1}


def test_opening_a_single_post_keeps_the_new_posts(site):
    win = site
    check(win)
    win.site["dogs"] = 11
    check(win)
    win.target.setText("https://x.com/dogs/status/123456")
    real = FakeClient.open
    win.client.open = lambda target, stop: real(win.client, ("post", "dogs"), stop)
    win.load()
    wait(lambda: win.listing is not None and win.load_stop is None)
    assert win.listing.name == "dogs" and win.panel.model.news == {"dogs": 1}


def test_new_posts_are_remembered(site):
    win = site
    check(win)
    win.site["birds"] = 22
    check(win)
    path = win._posts_path("me")
    assert stat.S_IMODE(os.stat(path).st_mode) == 0o600
    again = gui.Window(win.settings)
    again._adopt(win.client)
    wait(lambda: again.follow_stop is None)
    assert again.panel.model.news == {"birds": 2}
    again.close()
    with open(path, "w") as f:
        f.write('{"broken": 1}')
    assert core.PostCounts.load(path).entries == {}


def test_renamed_accounts_keep_their_new_posts():
    counts, old = core.PostCounts(), core.Followed("dogs", id="5")
    counts.checked(core.Followed("dogs"), 10, 1.0)          # before its number was known
    assert not counts.checked(old, 12, 2.0) and counts.new(old) == 2
    assert counts.new(core.Followed("hounds", id="5")) == 2
    assert counts.new(core.Followed("dogs", id="6")) == 0   # someone else took the name


def test_counts_going_down():
    counts, a = core.PostCounts(), core.Followed("dogs", id="5")
    counts.checked(a, 10, 1.0)
    counts.checked(a, 8, 2.0)                               # two were deleted
    assert counts.new(a) == 0
    counts.checked(a, 9, 3.0)
    assert counts.new(a) == 1
    counts.checked(a, 0, 4.0)                               # a glitch
    counts.checked(a, 9, 5.0)
    assert counts.new(a) == 1
    counts.opened(a, None, 6.0)
    assert counts.new(a) == 0
    counts.opened(core.Followed("new", id="9"), None, 6.0)  # nothing known: nothing noted
    assert "9" not in counts.entries


def test_closed_folders_show_the_total(site):
    win = site
    pets = win.panel.folders.add("Pets")
    wild = win.panel.folders.add("Wild", pets)
    win.panel.move_to(["dogs"], [], pets)
    win.panel.move_to(["birds"], [], wild)
    check(win)
    win.site.update(dogs=12, birds=23)
    check(win)
    assert win.panel.model.news_in(pets) == 5 and win.panel.model.news_in(wild) == 3
    win.panel.list.expandAll()
    assert not light_blue(win, "Pets") and light_blue(win, "dogs") > 10
    win.panel.list.setExpanded(row_of(win, "Pets"), False)
    assert light_blue(win, "Pets") > 10


def test_long_names_leave_room_for_new_posts(site):
    win = site
    long = [core.Followed("a_very_long_account_name_30_x"[:20], name, True, True, id=str(i))
            for i, name in enumerate(["Somebody With A Long Name Too", ""], 1)]
    long[1] = core.Followed("b" * 20, "", True, True, id="2")
    win.panel.set_accounts(long)
    win.panel.show_news({a.username: 128 for a in long})
    win.split.setSizes([600, 600])
    whole = [light_blue(win, a.username) for a in long]
    assert min(whole) > 10
    win.split.setSizes([win.panel.minimumWidth(), 900])
    app.processEvents()
    assert win.panel.width() < 230
    narrow = [light_blue(win, a.username) for a in long]
    assert all(abs(n - w) <= 3 for n, w in zip(narrow, whole)), (narrow, whole)     # not cut off


def test_right_click_checks_and_marks_as_seen(site):
    win = site
    menu = lambda: {a.text(): a for a in win.panel.menu().actions()}
    pick(win, "dogs", "birds")
    assert "Mark as seen" not in menu()
    menu()["Check for new posts"].trigger()
    wait(lambda: win.news_stop is None)
    assert sorted(win.asked) == ["birds", "dogs"]           # only those
    win.site.update(dogs=11, birds=21)
    menu()["Check for new posts"].trigger()
    wait(lambda: win.news_stop is None)
    pick(win, "dogs")
    menu()["Mark as seen"].trigger()
    assert win.panel.model.news == {"birds": 1}
    folder = win.panel.folders.add("Pets")
    win.panel.move_to(["birds"], [], folder)
    pick(win, "Pets")
    win.asked.clear()
    menu()["Check for new posts"].trigger()
    wait(lambda: win.news_stop is None)
    assert win.asked == ["birds"]


def test_one_account_that_fails_doesnt_stop_the_check(site):
    win = site
    check(win)
    win.site.update(birds=core.XError("It's gone."), dogs=11)
    text = check(win)
    assert "Checked 2 accounts. 1 has new posts. 1 couldn't be checked." in text
    assert win.panel.model.news == {"dogs": 1} and len(win.asked) == 6
    assert "It's gone." in check(win, "birds")


def test_refusals_end_the_check(site):
    win = site
    win.site.update({n: core.RateLimited("Slow down.") for n in ALL})
    assert check(win).startswith("Couldn't check: ") and len(win.asked) == 1
    win.asked.clear()
    win.site.update({n: core.LoginNeeded("Logged out.") for n in ALL})
    assert "Logged out." in check(win) and len(win.asked) == 1 and win.client is None


def test_no_internet_ends_the_check(site):
    win = site
    people = [core.Followed(f"p{i}") for i in range(9)]
    sync(win, people)
    win.site.update({a.username: core.XError("Offline.") for a in people})
    win.site["p0"] = 1
    text = check(win, *[a.username for a in people])
    assert text.startswith("Couldn't check any further: Offline.") and len(win.asked) == 4


def test_stopping_a_check(site, monkeypatch):
    win = site
    monkeypatch.setattr(core, "CHECK_PAUSE", (60, 60))
    win.panel.check_wanted.emit(ALL)
    wait(lambda: win.news_done == (1, 3))
    assert win.panel.news_btn.text() == "Stop checking (1 of 3)"
    QTest.mouseClick(win.panel.news_btn, Qt.LeftButton)
    wait(lambda: win.news_stop is None, 2000)
    assert win.panel.status.text().startswith("Stopped checking. Checked 1 account.")
    assert win.panel.news_btn.text() == "Check for new posts" and len(win.asked) == 1


def test_log_out_during_a_check(site, monkeypatch):
    win = site
    check(win)
    path = win._posts_path("me")
    assert os.path.exists(path)
    monkeypatch.setattr(core, "CHECK_PAUSE", (0.3, 0.3))
    win.panel.check_wanted.emit(ALL)
    wait(lambda: win.news_done[0] == 1)
    monkeypatch.setattr(core, "forget_login", lambda name: None)
    monkeypatch.setattr(QMessageBox, "question", lambda *a: QMessageBox.Yes)
    win._log_out()
    QTest.qWait(600)
    assert not os.path.exists(path) and win.panel.model.news == {} and win.news_stop is None
    assert not win.panel.news_btn.isEnabled()


def test_new_posts_belong_to_one_login(site):
    win = site
    check(win)
    win.site["dogs"] = 11
    check(win)
    other = FakeClient("other")
    other.follows = [core.Followed("dogs")]
    win._adopt(other)
    wait(lambda: win.follow_stop is None)
    assert win.panel.model.news == {}
    adopt(win)
    assert win.panel.model.news == {"dogs": 1}


def test_sync_checks_everyone(site):
    win = site
    people = lambda **n: [core.Followed(name, id=str(i), posts=n.get(name, 5))
                          for i, name in enumerate(sorted(ALL))]
    sync(win, people())
    assert "3 accounts · synced just now. This was the first check" in win.panel.status.text()
    win.client.follows = people(dogs=7, birds=6)
    QTest.mouseClick(win.panel.news_btn, Qt.LeftButton)
    wait(lambda: win.follow_stop is None)
    assert win.panel.model.news == {"dogs": 2, "birds": 1} and win.asked == []
    assert "2 have new posts." in win.panel.status.text()
    sync(win, [core.Followed("dogs", id="2")])              # X left the numbers out
    assert "X left out how many" in win.panel.status.text()
    assert win.panel.model.news == {"dogs": 2}


def test_new_posts_from_xs_replies(x, tmp_path, monkeypatch):
    """The window and the reader with everything but the network running for real."""
    monkeypatch.setattr(core, "saved_logins", lambda: [])
    monkeypatch.setattr(core, "CHECK_PAUSE", (0, 0))
    old = {"rest_id": "30", "legacy": {"screen_name": "Old_Shape", "name": "Old",
                                       "media_count": 4}}
    cats = x.artist
    x.follows = [([cats, old], "1"), ([person("birds", "20")], None)]
    w = gui.Window(QSettings(str(tmp_path / "s.ini"), QSettings.IniFormat))
    w._adopt(core.Client(COOKIES, "me"))
    wait(lambda: w.follow_stop is None)
    assert len(w.panel.model.accounts) == 3 and w.panel.model.news == {}
    cats["tweet_counts"]["media_tweets"] = 23
    old["legacy"]["media_count"] = 5
    w.panel.news_btn.click()
    wait(lambda: w.follow_stop is None)
    assert w.panel.model.news == {"cats": 3, "old_shape": 1}
    cats["tweet_counts"]["media_tweets"] = 24
    w.panel.check_wanted.emit({"cats"})
    wait(lambda: w.news_stop is None)
    assert w.panel.status.text() == "@cats has 4 new posts."
    w._follow_chosen("cats")
    wait(lambda: w.listing is not None and w.load_stop is None)
    assert w.model.rows and w.panel.model.news == {"old_shape": 1}
    x.fail = ("UserByScreenName", lambda asked: reply(LIMIT, 429, "Too Many Requests",
              x_rate_limit_remaining="0", x_rate_limit_reset=str(int(time.time()) + 9000)))
    w.panel.check_wanted.emit({"cats", "birds"})
    wait(lambda: w.news_stop is None)
    assert "too many requests" in w.panel.status.text() and w.client is not None
    w.close()
