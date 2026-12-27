#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.10"
# dependencies = [
#     "instaloader>=4.16.1",
#     "browser-cookie3>=0.20.1",
#     "PySide6-Essentials>=6.7",
#     "PySide6-Addons>=6.7",
# ]
# ///
"""
Window for picking and downloading pictures from an Instagram profile.

    python3 insta_gui.py

Needs insta_core.py in the same folder. The libraries listed above are fetched by uv into
their own environment the first time, so nothing is installed into Ubuntu's Python.
PySide6-Addons brings Qt's video player, used to play videos in the hover preview.
"""

import json
import os
import random
import shutil
import sys
import threading
import gc
import time
import zlib
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor

try:
    import browser_cookie3  # noqa: F401  (used by insta_core)
    import instaloader  # noqa: F401
    import requests
    from PySide6.QtCore import (
        QAbstractListModel, QBuffer, QByteArray, QDir, QEvent, QIODevice, QItemSelection,
        QLoggingCategory, QMimeData,
        QItemSelectionModel, QModelIndex, QObject, QPersistentModelIndex, QPoint, QRect,
        QSettings, QSize, QSortFilterProxyModel, QStringListModel, Qt, QTimer, QUrl, Signal,
    )
    from PySide6.QtGui import (
        QAction, QColor, QDesktopServices, QFont, QFontMetrics, QGuiApplication, QIcon, QImage,
        QKeySequence, QMovie, QPainter, QPainterPath, QPalette, QPen, QPixmap, QShortcut,
        QStandardItem, QStandardItemModel, QTransform,
    )
    from PySide6.QtWidgets import (
        QAbstractItemView, QApplication, QCheckBox, QComboBox, QCompleter, QDialog,
        QDialogButtonBox, QFileDialog, QFileSystemModel, QFormLayout, QFrame,
        QHBoxLayout, QInputDialog, QLabel, QLineEdit, QListView, QMainWindow, QMenu,
        QMessageBox, QProgressBar, QPushButton, QSplitter, QStyle, QStyledItemDelegate,
        QStyleOptionViewItem, QTreeView, QTabWidget, QToolButton, QVBoxLayout, QWidget,
    )
except ImportError as e:
    # Started with plain python3: start again through uv, which supplies the libraries.
    uv = shutil.which("uv") or os.path.expanduser("~/.local/bin/uv")
    if os.environ.get("INSTA_GUI_VIA_UV") or not os.path.exists(uv):
        sys.exit(f"Missing library: {e.name}. Start it with:  uv run --script insta_gui.py")
    print("Starting through uv (the first time downloads about 100 MB of libraries)…", flush=True)
    os.environ["INSTA_GUI_VIA_UV"] = "1"
    os.execv(uv, [uv, "run", "--script", os.path.abspath(__file__), *sys.argv[1:]])

try:
    # Qt's video player. Without it, videos show a still picture in the preview.
    from PySide6.QtMultimedia import QMediaPlayer, QVideoSink
except ImportError:
    QMediaPlayer = QVideoSink = None

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import insta_core as core  # noqa: E402

DEFAULT_OUT = os.path.expanduser("~/Pictures/instaloader")
TILE = 176                  # picture size in the grid
PAD = 8
LABEL_H = 20
CHECK = 26                  # checkbox size, large enough to hit easily
THUMB_THREADS = 6
THUMB_CACHE = 1500          # pictures kept in memory; older ones are fetched again if needed
DOWNLOAD_THREADS = 3
HOVER_DELAY = 180           # ms
PREVIEW_MAX = 640
ANIMATIONS_KEPT = 8         # moving pictures kept in memory for the preview
AVATAR = 30                 # profile pictures in the Following list
FOLLOWING_STALE = 24 * 3600  # the Following list syncs by itself when older than this (s)
AMOUNTS = [("50 posts", 50), ("100 posts", 100), ("250 posts", 250), ("1000 posts", 1000),
           ("every post", None)]
ACCENT = QColor("#2f9e5b")
NEW_ON_LIGHT, NEW_ON_DARK = QColor("#2f9fe0"), QColor("#7cc8ff")      # light blue

MediaRole, SortRole = Qt.UserRole + 1, Qt.UserRole + 2
FolderRole, CountRole = Qt.UserRole + 3, Qt.UserRole + 4

SHORTCUTS = """
<h3>Highlighting</h3>
<table cellpadding=3>
<tr><td><b>Click</b></td><td>Highlight one picture</td></tr>
<tr><td><b>Ctrl + click</b></td><td>Add or remove one picture</td></tr>
<tr><td><b>Shift + click</b></td><td>Highlight everything in between</td></tr>
<tr><td><b>Drag</b></td><td>Draw a box around pictures (hold Ctrl to add to the highlight)</td></tr>
<tr><td><b>Arrow keys, Home, End, Page Up/Down</b></td><td>Move (hold Shift to extend)</td></tr>
<tr><td><b>Ctrl + A</b></td><td>Highlight everything shown</td></tr>
<tr><td><b>Ctrl + I</b></td><td>Invert the highlight</td></tr>
<tr><td><b>Esc</b></td><td>Clear the highlight</td></tr>
</table>
<h3>Ticking (what gets downloaded)</h3>
<table cellpadding=3>
<tr><td><b>Space</b></td><td>Tick or untick everything highlighted</td></tr>
<tr><td><b>Click a checkbox</b></td><td>Tick that picture, or all highlighted ones if it's one of
them</td></tr>
<tr><td><b>Shift + click a checkbox</b></td><td>Tick everything since the last checkbox</td></tr>
<tr><td><b>Double-click</b></td><td>Tick or untick one picture</td></tr>
<tr><td><b>Ctrl + Shift + A</b></td><td>Untick everything</td></tr>
<tr><td><b>Untick saved</b></td><td>Untick only the highlighted ones you already have. The button
shows when the highlight has any</td></tr>
</table>
<h3>Folders in the Following list</h3>
<table cellpadding=3>
<tr><td><b>Drag</b></td><td>Move accounts or folders into a folder, or out of it</td></tr>
<tr><td><b>Ctrl or Shift + click</b></td><td>Highlight several to move together</td></tr>
<tr><td><b>Right-click</b></td><td>New folder, move to, rename, remove</td></tr>
<tr><td><b>F2, Delete</b></td><td>Rename or remove a folder (you keep following everyone)</td></tr>
</table>
<h3>New posts</h3>
<table cellpadding=3>
<tr><td><b>(3 New Posts!)</b></td><td>Posts added since you last opened that account here. A
closed folder shows the total of what's in it</td></tr>
<tr><td><b>Check for new posts</b></td><td>Checks everyone, with a few seconds
between accounts to stay clear of Instagram's limits. You can stop it and go on later</td></tr>
<tr><td><b>Right-click</b></td><td>Check only the highlighted accounts or folders, or mark them
as seen</td></tr>
</table>
<h3>Other</h3>
<table cellpadding=3>
<tr><td><b>Ctrl + F</b></td><td>Search captions and dates</td></tr>
<tr><td><b>Ctrl + L</b></td><td>Go to the profile box</td></tr>
<tr><td><b>Ctrl + G</b></td><td>Go to the Following list's filter (Enter opens the first
match)</td></tr>
<tr><td><b>Ctrl + Enter</b></td><td>Download what's ticked</td></tr>
<tr><td><b>Ctrl + ,</b></td><td>Settings: the default folder, and when to ask where to
save</td></tr>
<tr><td><b>Right-click</b></td><td>More actions, such as highlighting the whole post</td></tr>
</table>
<p>The hover preview plays videos, GIFs and animated WebP pictures on a loop, without
sound. The pictures in the grid stay still.</p>
"""


def collect_on_gui_thread(parent):
    """Python's cyclic garbage collector runs on whichever thread happens to allocate. If that's
    a background thread while it frees Qt objects, Qt can crash. So it only runs from here."""
    if getattr(collect_on_gui_thread, "timer", None):
        return
    gc.disable()
    ticks = [0]

    def collect():
        ticks[0] += 1
        gc.collect(2 if ticks[0] % 30 == 0 else 0)
    timer = collect_on_gui_thread.timer = QTimer(QApplication.instance(), interval=1000)
    timer.timeout.connect(collect)
    timer.start()


def quiet_video_logs():
    """FFmpeg reports every cancelled video download (the mouse moved on before it opened) as an
    error, and describes every file it opens. Harmless, so keep it out of the terminal.
    Set INSTA_GUI_VIDEO_LOG=1 to see it again."""
    if os.environ.get("INSTA_GUI_VIDEO_LOG"):
        return
    QLoggingCategory.setFilterRules("qt.multimedia.ffmpeg*=false")
    try:
        import ctypes
        with open("/proc/self/maps", encoding="utf-8") as f:
            paths = {line.split()[-1] for line in f if "/libavutil.so" in line}
        for path in paths:        # the copy Qt's video player loaded, whatever its version
            lib = ctypes.CDLL(path, mode=os.RTLD_NOLOAD | os.RTLD_GLOBAL)
            lib.av_log_set_level(-8)                    # AV_LOG_QUIET
    except (OSError, AttributeError, ValueError):
        pass                    # the messages stay; nothing else depends on this


def plural(n, word):
    return f"{n:,} {word}{'' if n == 1 else 's'}"


def new_posts(n):
    return f"({n:,} New Post{'' if n == 1 else 's'}!)"


class Bridge(QObject):
    """Runs functions on the window's thread when called from any other thread."""
    _call = Signal(object)

    def __init__(self):
        super().__init__()
        self.closed = False
        self._call.connect(self._run, Qt.QueuedConnection)

    def _run(self, fn):
        if not self.closed:
            fn()

    def __call__(self, fn):
        if not self.closed:
            try:
                self._call.emit(fn)
            except RuntimeError:        # the window is being torn down
                pass


# ---------- pictures ----------

def exif_turn(raw):
    """The EXIF orientation of a JPEG (1 to 8), 1 if there's none. Pure Python on purpose:
    it runs in background threads."""
    if not raw.startswith(b"\xff\xd8"):
        return 1
    i = 2
    while i + 4 <= len(raw) and raw[i] == 0xFF:
        marker, size = raw[i + 1], int.from_bytes(raw[i + 2:i + 4], "big")
        if marker == 0xE1 and raw[i + 4:i + 10] == b"Exif\x00\x00":
            tiff = raw[i + 10:i + 2 + size]
            order = {b"II": "little", b"MM": "big"}.get(tiff[:2])
            if not order or len(tiff) < 10:
                return 1
            at = int.from_bytes(tiff[4:8], order)
            count = int.from_bytes(tiff[at:at + 2], order)
            for n in range(count):
                e = at + 2 + 12 * n
                if e + 12 > len(tiff):
                    break
                if int.from_bytes(tiff[e:e + 2], order) == 0x0112:
                    turn = int.from_bytes(tiff[e + 8:e + 10], order)
                    return turn if 1 <= turn <= 8 else 1
            return 1
        if marker in (0xDA, 0xD9):       # the picture itself starts: no EXIF before it
            return 1
        i += 2 + size
    return 1


def upright(image, turn):
    """Apply an EXIF orientation."""
    if turn in (2, 4, 5, 7):
        across = turn in (2, 5, 7)
        if hasattr(image, "flipped"):                   # Qt 6.9 and newer
            image = image.flipped(Qt.Horizontal if across else Qt.Vertical)
        else:
            image = image.mirrored(across, not across)
    degrees = {3: 180, 5: 270, 6: 90, 7: 90, 8: 270}.get(turn)
    if degrees:
        image = image.transformed(QTransform().rotate(degrees))
    return image


def may_move(raw):
    """True for a GIF or an animated WebP. Whether it really has frames is settled later."""
    if raw[:6] in (b"GIF87a", b"GIF89a"):
        return True
    return (raw[:4] == b"RIFF" and raw[8:16] == b"WEBPVP8X" and len(raw) > 20
            and bool(raw[20] & 0x02))


def decode(raw, kind, size):
    """(still image, raw bytes if it may move) from a file's bytes, whatever its name says.

    kind "thumb"/"avatar": the shorter side becomes `size`. "preview": the longer side.
    Only previews keep the bytes of a moving picture: the grid always shows the first frame.
    QImage.fromData decodes inside Qt, so it's safe in background threads."""
    image = QImage.fromData(raw)
    if image.isNull():
        return image, None
    image = upright(image, exif_turn(raw))
    side = max if kind == "preview" else min
    if side(image.width(), image.height()) > size:
        image = image.scaled(size, size, Qt.KeepAspectRatio if kind == "preview"
                             else Qt.KeepAspectRatioByExpanding, Qt.SmoothTransformation)
    return image, (raw if kind == "preview" and may_move(raw) else None)


class ImageLoader(QObject):
    """Fetches thumbnails and previews, newest request first so what's on screen wins.

    A "url" that starts with / is a file on this computer."""
    loaded = Signal(str, str, QImage, object)   # kind, url, image (empty if it failed), bytes

    def __init__(self, threads=THUMB_THREADS):
        super().__init__()
        self.jobs = OrderedDict()       # (kind, url) -> size
        self.active = set()
        self.cond = threading.Condition()
        self.closed = False
        for _ in range(threads):
            threading.Thread(target=self._work, daemon=True).start()

    def request(self, kind, url, size):
        """kind "thumb"/"avatar": the shorter side becomes `size`. "preview": the longer side."""
        job = (kind, url)
        with self.cond:
            if job in self.active:
                return
            self.jobs.pop(job, None)
            self.jobs[job] = size
            while len(self.jobs) > 300:           # scrolled far past these
                self.jobs.popitem(last=False)
            self.cond.notify()

    def clear(self):
        with self.cond:
            self.jobs.clear()

    def close(self):
        with self.cond:
            self.closed = True
            self.jobs.clear()
            self.cond.notify_all()

    def _work(self):
        session = requests.Session()
        while True:
            with self.cond:
                while not self.jobs and not self.closed:
                    self.cond.wait()
                if self.closed:
                    return
                (kind, url), size = self.jobs.popitem(last=True)
                self.active.add((kind, url))
            image, moving = QImage(), None
            try:
                if url.startswith("/"):
                    with open(url, "rb") as f:
                        raw = f.read()
                else:
                    resp = session.get(url, timeout=(10, 30))
                    resp.raise_for_status()
                    raw = resp.content
                image, moving = decode(raw, kind, size)
            except (requests.RequestException, OSError):
                pass
            with self.cond:
                self.active.discard((kind, url))
                if self.closed:
                    return
            try:
                self.loaded.emit(kind, url, image, moving)
            except RuntimeError:
                return


class PixmapCache:
    def __init__(self, limit, dropped=None):
        self.limit = limit
        self.items = OrderedDict()
        self.dropped = dropped or (lambda key: None)     # called when an item is pushed out

    def get(self, url):
        if url in self.items:
            self.items.move_to_end(url)
            return self.items[url]
        return None

    def put(self, url, pixmap):
        self.items[url] = pixmap
        self.items.move_to_end(url)
        while len(self.items) > self.limit:
            self.dropped(self.items.popitem(last=False)[0])


# ---------- the list of pictures ----------

class MediaModel(QAbstractListModel):
    ticks_changed = Signal()

    def __init__(self):
        super().__init__()
        self.rows = []
        self.row_of = {}
        self.ticked = set()             # keys
        self.saved = set()              # keys already in the folder
        self.newest_first = True
        self.on_disk = {}               # what core.saved_files found
        self.paths = {}                 # key -> the saved file, for the preview
        self.stems = {}                 # (file name, is_video) -> key, so no two share one

    def stem(self, m):
        """File name for a picture. Two posts from the same second get different ones."""
        name, longer = (m.stem, m.is_video), f"{m.stem}_{m.shortcode}"
        owner = self.on_disk.get(name)
        if owner == m.shortcode:
            self.stems[name] = m.key
        elif owner or (longer, m.is_video) in self.on_disk:
            return longer
        return m.stem if self.stems.setdefault(name, m.key) == m.key else longer

    def post_folders(self, media, folder):
        """{post: its own folder in there}, for the posts with several slides."""
        homes, users = {}, {}       # users: folder -> the posts with slides in it
        for (stem, _), path in getattr(self.on_disk, "paths", {}).items():
            slide = core.SLIDE_RE.fullmatch(stem)
            if slide and os.path.dirname(path) != folder:
                users.setdefault(os.path.dirname(path).casefold(), set()).add(
                    (self.on_disk.get((stem, _)), slide[1]))
        for (post, _), path in self.paths.items():
            if os.path.dirname(path) != folder:
                homes[post] = os.path.dirname(path)     # the rest of it joins, whatever the name
        for m in media:
            if m.count < 2 or m.shortcode in homes:
                continue
            name = m.folder_name
            for extra in ("", m.date_name[:10], m.date_name, m.shortcode):
                path = os.path.join(folder, f"{name} ({extra})" if extra else name)
                others = users.setdefault(path.casefold(), set())
                if all(day == m.date_name and post in ("", m.shortcode) for post, day in others):
                    break                   # not another post with the same caption
            others.add((m.shortcode, m.date_name))
            homes[m.shortcode] = path
        return {m.shortcode: homes[m.shortcode] for m in media if m.count > 1}

    def check_disk(self, media):
        """Mark the ones that are in the folder already."""
        found, paths = set(), getattr(self.on_disk, "paths", {})
        for m in media:
            name = (self.stem(m), m.is_video)
            if name in self.on_disk:
                found.add(m.key)
                if name in paths:
                    self.paths[m.key] = paths[name]
        self.add_saved(found)

    def saved_as(self, media, path):
        """A download finished."""
        name = (self.stem(media), media.is_video)
        self.on_disk[name] = media.shortcode
        if hasattr(self.on_disk, "paths"):
            self.on_disk.paths[name] = path
        self.paths[media.key] = path
        self.add_saved({media.key})

    def add_saved(self, keys):
        self.saved |= keys
        self.refresh(keys)

    def rowCount(self, parent=QModelIndex()):
        return 0 if parent.isValid() else len(self.rows)

    def data(self, index, role=Qt.DisplayRole):
        if not index.isValid():
            return None
        m = self.rows[index.row()]
        if role == MediaRole:
            return m
        if role == SortRole:
            # Slides of one post stay in order 1, 2, 3 whichever way the dates run.
            return float(m.taken * 1000 + (-m.index if self.newest_first else m.index))
        if role == Qt.DisplayRole:
            return m.local_time.strftime("%Y-%m-%d %H:%M")
        if role == Qt.CheckStateRole:
            return Qt.Checked if m.key in self.ticked else Qt.Unchecked
        if role == Qt.AccessibleTextRole:
            kind = "Video" if m.is_video else "Picture"
            return f"{kind} from {m.local_time:%Y-%m-%d %H:%M}"
        return None

    def add(self, media):
        media = [m for m in media if m.key not in self.row_of]
        if not media:
            return []
        start = len(self.rows)
        self.beginInsertRows(QModelIndex(), start, start + len(media) - 1)
        for i, m in enumerate(media, start):
            self.row_of[m.key] = i
        self.rows += media
        self.endInsertRows()
        return media

    def clear(self):
        self.beginResetModel()
        self.rows, self.row_of, self.stems, self.paths = [], {}, {}, {}
        self.ticked, self.saved = set(), set()
        self.endResetModel()
        self.ticks_changed.emit()

    def set_ticked(self, keys, on):
        keys = set(keys)
        changed = keys - self.ticked if on else keys & self.ticked
        if changed:
            self.ticked = self.ticked | changed if on else self.ticked - changed
            self.refresh(changed)
            self.ticks_changed.emit()

    def set_disk(self, files):
        """The folder changed: work out again which pictures are in it."""
        before, self.saved = self.saved, set()
        self.on_disk, self.stems, self.paths = files, {}, {}
        self.check_disk(self.rows)
        self.refresh(before)

    def refresh(self, keys):
        rows = [self.row_of[k] for k in keys if k in self.row_of]
        if rows:
            self.dataChanged.emit(self.index(min(rows)), self.index(max(rows)),
                                  [Qt.CheckStateRole])


class MediaFilter(QSortFilterProxyModel):
    def __init__(self, model):
        super().__init__()
        self.words, self.kind = [], "all"
        self.setSortRole(SortRole)
        self.setSourceModel(model)
        self.sort(0, Qt.DescendingOrder)

    def set_order(self, newest_first):
        self.sourceModel().newest_first = newest_first
        self.invalidate()               # the sort values themselves changed
        self.sort(0, Qt.DescendingOrder if newest_first else Qt.AscendingOrder)

    def set_filter(self, text, kind):
        changing = hasattr(self, "endFilterChange")         # Qt 6.10 and newer
        if changing:
            self.beginFilterChange()
        self.words, self.kind = text.casefold().split(), kind
        if changing:
            self.endFilterChange()
        else:
            self.invalidateFilter()

    def filterAcceptsRow(self, row, parent):
        m = self.sourceModel().rows[row]
        if self.kind != "all" and m.is_video != (self.kind == "videos"):
            return False
        if not self.words:
            return True
        text = f"{m.caption} {m.local_time:%Y-%m-%d %H:%M %B %A}".casefold()
        return all(w in text for w in self.words)


class TileDelegate(QStyledItemDelegate):
    def __init__(self, view, thumbs, model):
        super().__init__(view)
        self.view, self.thumbs, self.model = view, thumbs, model

    def sizeHint(self, option, index):
        return QSize(TILE + 2 * PAD, TILE + LABEL_H + 2 * PAD)

    @staticmethod
    def picture_rect(rect):
        return QRect(rect.x() + (rect.width() - TILE) // 2, rect.y() + PAD, TILE, TILE)

    @classmethod
    def check_rect(cls, rect):
        p = cls.picture_rect(rect)
        return QRect(p.x() + 4, p.y() + 4, CHECK, CHECK)

    def paint(self, painter, option, index):
        m = index.data(MediaRole)
        pal = option.palette
        picked = bool(option.state & QStyle.State_Selected)
        ticked = m.key in self.model.ticked
        blue = pal.color(QPalette.Highlight)
        pic = self.picture_rect(option.rect)

        painter.save()
        painter.setRenderHint(QPainter.Antialiasing)
        if picked:
            fill = QColor(blue)
            fill.setAlpha(110)
            painter.setPen(Qt.NoPen)
            painter.setBrush(fill)
            painter.drawRoundedRect(option.rect.adjusted(2, 2, -2, -2), 7, 7)

        pixmap = self.thumbs(m)
        if pixmap is None or pixmap.isNull():
            painter.fillRect(pic, pal.color(QPalette.AlternateBase))
            painter.setPen(pal.color(QPalette.PlaceholderText))
            painter.drawText(pic, Qt.AlignCenter, "Loading…" if pixmap is None else "No preview")
        else:
            # fill the square, cropping the longer side evenly
            side = min(pixmap.width(), pixmap.height())
            painter.setRenderHint(QPainter.SmoothPixmapTransform)
            painter.drawPixmap(pic, pixmap, QRect((pixmap.width() - side) // 2,
                                                  (pixmap.height() - side) // 2, side, side))
        if picked:
            tint = QColor(blue)
            tint.setAlpha(60)
            painter.fillRect(pic, tint)
        if ticked:
            painter.setPen(QPen(ACCENT, 4))
            painter.setBrush(Qt.NoBrush)
            painter.drawRect(pic.adjusted(1, 1, -2, -2))

        # checkbox
        box = self.check_rect(option.rect).adjusted(3, 3, -3, -3)
        painter.setPen(QPen(Qt.white, 2))
        painter.setBrush(ACCENT if ticked else QColor(0, 0, 0, 130))
        painter.drawRoundedRect(box, 4, 4)
        if ticked:
            painter.setPen(QPen(Qt.white, 2.6, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin))
            x, y, s = box.x(), box.y(), box.width()
            painter.drawPolyline([QPoint(x + int(s * .24), y + int(s * .52)),
                                  QPoint(x + int(s * .43), y + int(s * .72)),
                                  QPoint(x + int(s * .78), y + int(s * .30))])

        small = QFont(option.font)
        small.setPointSizeF(max(7.0, option.font.pointSizeF() * 0.85))
        painter.setFont(small)
        corner = " ".join(filter(None, ["▶ video" if m.is_video else "",
                                        f"{m.index}/{m.count}" if m.count > 1 else ""]))
        if corner:
            self._badge(painter, pic, corner, Qt.AlignTop | Qt.AlignRight, QColor(0, 0, 0, 165))
        if m.key in self.model.saved:
            self._badge(painter, pic, "✓ saved", Qt.AlignBottom | Qt.AlignRight, ACCENT)

        painter.setFont(option.font)
        painter.setPen(pal.color(QPalette.HighlightedText if picked and fill.alpha() > 200
                                 else QPalette.Text))
        painter.drawText(QRect(pic.x(), pic.bottom() + 2, TILE, LABEL_H), Qt.AlignCenter,
                         index.data(Qt.DisplayRole))
        if option.state & QStyle.State_HasFocus and self.view.hasFocus():
            painter.setPen(QPen(pal.color(QPalette.Text), 1, Qt.DotLine))
            painter.setBrush(Qt.NoBrush)
            painter.drawRoundedRect(option.rect.adjusted(2, 2, -3, -3), 7, 7)
        painter.restore()

    @staticmethod
    def _badge(painter, pic, text, where, colour):
        size = painter.fontMetrics().size(Qt.TextSingleLine, text) + QSize(10, 4)
        x = pic.right() - size.width() - 4
        y = pic.top() + 5 if where & Qt.AlignTop else pic.bottom() - size.height() - 4
        rect = QRect(QPoint(x, y), size)
        painter.setPen(Qt.NoPen)
        painter.setBrush(colour)
        painter.drawRoundedRect(rect, 4, 4)
        painter.setPen(Qt.white)
        painter.drawText(rect, Qt.AlignCenter, text)


class MediaView(QListView):
    """Grid with file-manager highlighting. Highlighted is separate from ticked."""
    hovered = Signal(object)            # Media or None
    menu_wanted = Signal(QPoint)
    MOVES = {Qt.Key_Left: QAbstractItemView.MoveLeft, Qt.Key_Right: QAbstractItemView.MoveRight,
             Qt.Key_Up: QAbstractItemView.MoveUp, Qt.Key_Down: QAbstractItemView.MoveDown,
             Qt.Key_Home: QAbstractItemView.MoveHome, Qt.Key_End: QAbstractItemView.MoveEnd,
             Qt.Key_PageUp: QAbstractItemView.MovePageUp,
             Qt.Key_PageDown: QAbstractItemView.MovePageDown}

    def __init__(self, model, proxy):
        super().__init__()
        self.media, self.proxy = model, proxy
        self.last_check = None          # (key, ticked or not) of the last checkbox click
        self.double = None              # key of the picture while a double-click is held down
        self.mouse_at = None            # last mouse position over the grid
        self.held_at = None             # where the button went down, while it's down
        self.dragging = False           # the mouse has moved far enough to mean it
        self.anchor = QPersistentModelIndex()       # where a Shift range starts
        self.swallow = False            # this press was handled here, so ignore its release
        self.setModel(proxy)
        self.setViewMode(QListView.IconMode)
        self.setResizeMode(QListView.Adjust)
        self.setMovement(QListView.Static)
        self.setUniformItemSizes(True)
        self.setSelectionMode(QAbstractItemView.ExtendedSelection)
        self.setSelectionRectVisible(True)
        self.setDragEnabled(False)
        self.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.setVerticalScrollMode(QAbstractItemView.ScrollPerPixel)
        self.setMouseTracking(True)
        self.setContextMenuPolicy(Qt.CustomContextMenu)
        self.customContextMenuRequested.connect(self.menu_wanted)
        self.verticalScrollBar().valueChanged.connect(lambda _: self.hovered.emit(None))

    # ----- highlight and ticks -----
    def highlighted_keys(self):
        return [i.data(MediaRole).key for i in self.selectionModel().selectedIndexes()]

    def shown_keys(self):
        rows = self.media.rows
        return [rows[self.proxy.mapToSource(self.proxy.index(r, 0)).row()].key
                for r in range(self.proxy.rowCount())]

    def toggle(self, keys):
        keys = list(keys)
        if keys:
            self.media.set_ticked(keys, not all(k in self.media.ticked for k in keys))

    def invert_highlight(self):
        if self.proxy.rowCount():
            whole = QItemSelection(self.proxy.index(0, 0),
                                   self.proxy.index(self.proxy.rowCount() - 1, 0))
            self.selectionModel().select(whole, QItemSelectionModel.Toggle)

    def highlight(self, keys):
        keys, picked = set(keys), QItemSelection()
        for row, key in enumerate(self.shown_keys()):
            if key in keys:
                picked.select(self.proxy.index(row, 0), self.proxy.index(row, 0))
        self.selectionModel().select(picked, QItemSelectionModel.ClearAndSelect)
        if picked.size():
            first = min(picked.indexes(), key=lambda i: i.row())
            self.anchor = QPersistentModelIndex(first)
            self.selectionModel().setCurrentIndex(first, QItemSelectionModel.NoUpdate)

    def highlighted_count(self):
        return sum(span.height() for span in self.selectionModel().selection())

    def rehover(self):
        """Pictures moved under a mouse that stayed still."""
        if self.mouse_at is not None and self.held_at is None:
            index = self.indexAt(self.mouse_at)
            self.hovered.emit(index.data(MediaRole) if index.isValid() else None)

    def selectionCommand(self, index, event=None):
        # Dragging a box with Ctrl adds to the highlight, wherever the drag starts.
        if (event is not None and event.type() == QEvent.MouseMove
                and event.modifiers() & Qt.ControlModifier):
            return QItemSelectionModel.SelectCurrent
        return super().selectionCommand(index, event)

    def _extend_to(self, index, add):
        """Highlight everything in order from the anchor to index, as file managers do.

        Qt's own grid would highlight a rectangle on screen instead, and keep older picks."""
        if not self.anchor.isValid():
            self.anchor = QPersistentModelIndex(index)
        a, b = sorted((self.anchor.row(), index.row()))
        span = QItemSelection(self.proxy.index(a, 0), self.proxy.index(b, 0))
        picks = self.selectionModel()
        picks.select(span, QItemSelectionModel.Select if add
                     else QItemSelectionModel.ClearAndSelect)
        picks.setCurrentIndex(index, QItemSelectionModel.NoUpdate)

    def _check_at(self, pos):
        index = self.indexAt(pos)
        if index.isValid() and TileDelegate.check_rect(self.visualRect(index)).contains(pos):
            return index
        return None

    def _click_check(self, index, shift):
        key = index.data(MediaRole).key
        if shift and self.last_check is not None:
            start, on = self.last_check
            shown = self.shown_keys()
            if start in shown:
                a, b = sorted((shown.index(start), index.row()))
                self.media.set_ticked(shown[a:b + 1], on)
                return
        on = key not in self.media.ticked
        picked = self.selectionModel().isSelected(index)
        self.media.set_ticked(self.highlighted_keys() if picked else [key], on)
        self.last_check = (key, on)

    # ----- events -----
    def mousePressEvent(self, e):
        self.hovered.emit(None)
        self.double = None
        self.swallow = self.dragging = False
        self.held_at = e.position().toPoint()
        index = self.indexAt(e.position().toPoint())
        if e.button() == Qt.LeftButton and index.isValid():
            shift = bool(e.modifiers() & Qt.ShiftModifier)
            if self._check_at(e.position().toPoint()) is not None:
                self.swallow = True
                self._click_check(index, shift)
                return
            if shift:
                self.swallow = True
                self._extend_to(index, bool(e.modifiers() & Qt.ControlModifier))
                return
            self.anchor = QPersistentModelIndex(index)
        elif index.isValid() and not self.selectionModel().isSelected(index):
            self.anchor = QPersistentModelIndex(index)      # a right-click highlights it
        super().mousePressEvent(e)

    def mouseDoubleClickEvent(self, e):
        self.mousePressEvent(e)         # the second press also starts drags and the like
        pos = e.position().toPoint()
        index = self.indexAt(pos)
        if e.button() == Qt.LeftButton and index.isValid() and self._check_at(pos) is None:
            self.double = index.data(MediaRole).key

    def mouseReleaseEvent(self, e):
        double, self.double = self.double, None
        self.held_at = None
        if self.swallow:
            self.swallow = False
        else:
            super().mouseReleaseEvent(e)
        if double and not self.dragging:
            self.toggle([double])

    def mouseMoveEvent(self, e):
        self.mouse_at = e.position().toPoint()
        if self.swallow:
            return
        if e.buttons() == Qt.NoButton:
            self.held_at = None
            self.rehover()
        elif self.held_at is not None and not self.dragging:
            # A hand is never quite still: a click that wobbles isn't a drag.
            if ((self.mouse_at - self.held_at).manhattanLength()
                    < QApplication.startDragDistance()):
                return
            self.dragging = True
        super().mouseMoveEvent(e)

    def viewportEvent(self, e):
        # Not leaveEvent: moving onto the scroll bar leaves the pictures but not the widget.
        if e.type() == QEvent.Leave:
            self.mouse_at = None
            self.hovered.emit(None)
        return super().viewportEvent(e)

    def keyPressEvent(self, e):
        mods = e.modifiers() & ~Qt.KeypadModifier
        if e.key() == Qt.Key_Space and mods == Qt.NoModifier:
            if not e.isAutoRepeat():
                self.toggle(self.highlighted_keys())
        elif e.key() == Qt.Key_Escape:
            self.clearSelection()
        elif e.key() in self.MOVES and mods & Qt.ShiftModifier and self.currentIndex().isValid():
            if not self.anchor.isValid():
                self.anchor = QPersistentModelIndex(self.currentIndex())
            target = self.moveCursor(self.MOVES[e.key()], Qt.NoModifier)
            if target.isValid():
                self._extend_to(target, False)
        else:
            before = self.currentIndex()
            super().keyPressEvent(e)
            if e.key() in self.MOVES or self.currentIndex() != before:
                self.anchor = QPersistentModelIndex(self.currentIndex())


class Preview(QFrame):
    """The large picture next to the mouse. Lives inside the window and ignores the mouse.

    Videos, GIFs and animated WebP pictures play here on a loop, without sound. Nothing
    else in the window moves."""
    video_failed = Signal(object)       # Media whose video wouldn't play

    def __init__(self, parent):
        super().__init__(parent)
        self.setObjectName("preview")
        self.setStyleSheet("#preview{background:#16181c;border:1px solid #5a606b;"
                           "border-radius:8px} QLabel{color:#f0f2f5;background:transparent}")
        self.setAttribute(Qt.WA_TransparentForMouseEvents)
        self.picture = QLabel(alignment=Qt.AlignCenter)
        self.text = QLabel(wordWrap=True, textFormat=Qt.PlainText)
        box = QVBoxLayout(self)
        box.setContentsMargins(8, 8, 8, 8)
        box.addWidget(self.picture)
        box.addWidget(self.text)
        self.media = None
        self.motion = None              # ("movie", source) or ("video", QUrl) while it moves
        self.movie = self.movie_data = None
        self.player = self.sink = None
        self.frames = 0                 # frames shown since the motion started
        self.failed = False             # the video wouldn't play
        self.failed_url = None          # ...and this was its link: not tried again
        self.natural = QSize()          # size of what's shown, before fitting it in
        self.still = QPixmap()
        self.loading = False
        self.tile = QRect()
        self.hide()

    # ----- what to show -----
    def show_media(self, media, pixmap, tile, loading, motion=None):
        """tile: the hovered picture's rectangle in the parent's coordinates.

        motion: None, ("movie", source, bytes) for a moving picture, or ("video", QUrl)."""
        if media != self.media:
            self._stop_motion()
            self.failed, self.failed_url = False, None
        self.media, self.tile, self.loading = media, QRect(tile), loading
        want = tuple(motion[:2]) if motion else None
        if want and want[0] == "video" and want[1] == self.failed_url:
            want = self.motion              # it failed already; a new link brings it back
        if want != self.motion:
            self._stop_motion()
            self.failed = False
            if motion and motion[0] == "movie":
                self.motion = want
                self._start_movie(motion[2])
            elif motion and motion[0] == "video" and QMediaPlayer is not None:
                self.motion = want      # before starting: an error can come at once
                self._start_video(motion[1])
        self.still = pixmap if pixmap is not None else QPixmap()
        if not self.frames:
            self.natural = self.still.size() if not self.still.isNull() else QSize()
        self._fit()

    def _start_movie(self, data):
        self.movie_data = QBuffer()
        self.movie_data.setData(QByteArray(data))
        self.movie_data.open(QIODevice.ReadOnly)
        self.movie = QMovie(self.movie_data, QByteArray(), self)
        # No CacheAll: it keeps every decoded frame, which is gigabytes for a long, large GIF.
        self.movie.frameChanged.connect(self._movie_frame)
        self.movie.finished.connect(self.movie.start)   # loop even if the file says once
        if self.movie.isValid() and self.movie.frameCount() != 1:
            self.movie.start()
        else:                       # a GIF with one picture: stays still, and isn't tried again
            self.movie.frameChanged.disconnect(self._movie_frame)
            self.movie.finished.disconnect(self.movie.start)
            self.movie.deleteLater()
            self.movie = self.movie_data = None

    def _start_video(self, url):
        if self.player is None:
            self.player = QMediaPlayer(self)            # no audio output: silent
            self.sink = QVideoSink(self)
            self.player.setVideoSink(self.sink)
            self.player.setLoops(QMediaPlayer.Infinite)
            quiet_video_logs()                          # FFmpeg is loaded by now
            self.sink.videoFrameChanged.connect(self._video_frame)
            self.player.errorOccurred.connect(self._video_error)
        self.player.setSource(url)
        self.player.play()

    def _stop_motion(self):
        if self.movie is not None:
            self.movie.frameChanged.disconnect(self._movie_frame)
            self.movie.finished.disconnect(self.movie.start)
            self.movie.stop()
            self.movie.deleteLater()
            self.movie = self.movie_data = None
        if self.player is not None and self.motion and self.motion[0] == "video":
            self.player.stop()
            self.player.setSource(QUrl())               # also stops the download
        self.motion = None
        self.frames = 0

    def is_moving(self):
        """True while a video or moving picture plays."""
        if self.movie is not None:
            return self.movie.state() == QMovie.Running
        return (self.player is not None and self.motion is not None
                and self.player.playbackState() == QMediaPlayer.PlayingState)

    # ----- frames -----
    def _movie_frame(self, *_):
        if self.movie is not None:
            self._frame(self.movie.currentImage())

    def _video_frame(self, frame):
        if self.motion and self.motion[0] == "video" and frame.isValid():
            self._frame(frame.toImage())

    def _frame(self, image):
        if image.isNull() or not self.isVisible():
            return
        self.frames += 1
        if image.size() != self.natural:
            self.natural = image.size()
            self._fit(image)
        else:
            self._paint(image)

    def _paint(self, image):
        ratio = self.devicePixelRatioF()
        pixmap = QPixmap.fromImage(image.scaled(self.picture.size() * ratio, Qt.KeepAspectRatio,
                                                Qt.SmoothTransformation))
        pixmap.setDevicePixelRatio(ratio)
        self.picture.setPixmap(pixmap)

    def _video_error(self, error, text=""):
        if not self.motion or self.motion[0] != "video" or error == QMediaPlayer.NoError:
            return
        media, self.failed_url = self.media, self.motion[1]
        self._stop_motion()
        self.failed = True
        self._fit()
        self.video_failed.emit(media)

    # ----- size and place -----
    def _fit(self, frame=None):
        media = self.media
        if media is None:
            return
        area = self.parentWidget().rect().adjusted(8, 8, -8, -8)
        tile = self.tile
        left, right = tile.left() - area.left() - 8, area.right() - tile.right() - 8
        width = max(160, min(PREVIEW_MAX, max(left, right) - 18))
        height = max(160, min(PREVIEW_MAX, area.height() - 110))

        if self.natural.isEmpty():
            self.picture.setPixmap(QPixmap())
            self.picture.setText("Loading preview…" if self.loading else "No preview available")
            self.picture.setFixedSize(min(width, 300), min(height, 300))
        else:
            self.picture.setText("")
            self.picture.setFixedSize(self.natural.scaled(width, height, Qt.KeepAspectRatio))
            if frame is not None:
                self._paint(frame)
            elif self.frames and self.movie is not None:
                self._paint(self.movie.currentImage())
            elif not self.frames:
                self._paint(self.still.toImage())

        head = media.local_time.strftime("%A %d %B %Y, %H:%M")
        if media.is_video:
            head += ("  ·  video (couldn't be played)" if self.failed
                     else "  ·  video" if self.frames or QMediaPlayer is None
                     else "  ·  video, starting…" if self.motion else "  ·  video")
        elif self.movie is not None:
            head += "  ·  moving picture"
        if media.count > 1:
            head += f"  ·  {media.index} of {media.count}"
        caption = " ".join(media.caption.split())
        if len(caption) > 180:
            caption = caption[:179] + "…"
        self.text.setText(f"{head}\n{caption}" if caption else head)
        wide = max(self.picture.width(), min(width, 240))
        self.text.setFixedWidth(wide)
        self.text.setFixedHeight(self.text.heightForWidth(wide))
        self.resize(self.sizeHint())

        x = tile.right() + 8 if right >= left else tile.left() - 8 - self.width()
        y = tile.center().y() - self.height() // 2
        self.move(max(area.left(), min(x, area.right() - self.width())),
                  max(area.top(), min(y, area.bottom() - self.height())))
        self.show()
        self.raise_()

    def dismiss(self):
        self._stop_motion()
        self.media = None
        self.failed, self.failed_url = False, None
        self.hide()


# ---------- logging in ----------

class LoginDialog(QDialog):
    def __init__(self, parent, bridge, message=""):
        super().__init__(parent)
        self.setWindowTitle("Log in to Instagram")
        self.setMinimumWidth(460)
        self.bridge = bridge
        self.client = None              # the logged-in client, once accepted
        self.pending = None             # waiting for a two-factor code
        self.stop = threading.Event()

        self.tabs = QTabWidget()
        self.tabs.addTab(self._browser_tab(), "Use my browser's login")
        self.tabs.addTab(self._password_tab(), "Username and password")
        if not self.sources:
            self.tabs.setCurrentIndex(1)
        self.tabs.currentChanged.connect(self._tab_changed)
        self.note = QLabel(message, wordWrap=True, openExternalLinks=True)
        self.note.setTextInteractionFlags(Qt.TextBrowserInteraction)
        self.go = QPushButton("Log in", default=True, clicked=self._submit)
        cancel = QPushButton("Cancel", autoDefault=False, clicked=self.reject)
        row = QHBoxLayout()
        row.addStretch()
        row.addWidget(cancel)
        row.addWidget(self.go)
        box = QVBoxLayout(self)
        box.addWidget(self.tabs)
        box.addWidget(self.note)
        box.addLayout(row)
        self._tab_changed()

    def _browser_tab(self):
        page = QWidget()
        box = QVBoxLayout(page)
        box.addWidget(QLabel("Uses the Instagram login you already have in a browser. This is the "
                             "least likely to trigger a security check.", wordWrap=True))
        self.sources = core.browser_profiles()
        self.source = QComboBox()
        for s in self.sources:
            self.source.addItem(s.label, s)
        if not self.sources:
            self.source.addItem("No supported browser found")
            self.source.setEnabled(False)
        box.addWidget(self.source)
        box.addWidget(QLabel("Ubuntu may ask for your computer password to unlock the keyring.",
                             wordWrap=True))
        box.addStretch()
        return page

    def _password_tab(self):
        page = QWidget()
        form = QFormLayout(page)
        self.user = QLineEdit()
        self.password = QLineEdit(echoMode=QLineEdit.Password)
        self.code = QLineEdit(placeholderText="6-digit code or backup code")
        self.code_label = QLabel("Two-factor code:")
        form.addRow("Username:", self.user)
        form.addRow("Password:", self.password)
        form.addRow(self.code_label, self.code)
        form.addRow(QLabel("Your password goes only to Instagram and is never saved.",
                           wordWrap=True))
        self._show_code(False)
        return page

    def _show_code(self, on):
        self.code.setVisible(on)
        self.code_label.setVisible(on)
        self.user.setEnabled(not on)
        self.password.setEnabled(not on)

    def _tab_changed(self, *_):
        self.go.setEnabled(bool(self.sources) or self.tabs.currentIndex() == 1)

    def _submit(self):
        stop = self.stop
        if self.tabs.currentIndex() == 0:
            source = self.source.currentData()

            def job():
                return core.Client.from_browser(source, stop)
        elif self.pending:
            client, code = self.pending, self.code.text().replace(" ", "")
            if not code:
                self._say("Enter the code from your authenticator app or text message.")
                return

            def job():
                client.two_factor(code, stop)
                return client
        else:
            user = self.user.text().strip().lstrip("@").lower()
            password = self.password.text()
            if not user or not password:
                self._say("Enter your username and password.")
                return
            self.password.clear()

            def job():
                client = core.Client()
                return client if client.login(user, password, stop) else ("code", client)
        self._busy(True)
        self._say("Checking with Instagram…")

        def work():
            try:
                result, error = job(), None
            except core.Cancelled:
                return
            except Exception as e:
                result, error = None, e
            self.bridge(lambda: self._done(result, error))
        threading.Thread(target=work, daemon=True).start()

    def _done(self, result, error):
        if self.stop.is_set():
            return
        self._busy(False)
        if isinstance(error, core.CheckpointNeeded):
            url = error.url.replace("&", "&amp;").replace('"', "%22").replace("<", "%3C")
            self._say(f'{error}<br><a href="{url}">Open Instagram\'s check</a>, finish it there, '
                      "then log in again here.", rich=True)
        elif error:
            self._say(str(error) if isinstance(error, core.InstaError)
                      else f"Something went wrong: {type(error).__name__}: {error}")
        elif isinstance(result, tuple):
            self.pending = result[1]
            self._show_code(True)
            self.code.setFocus()
            self._say("Enter the two-factor code for your account.")
        else:
            self.client = result
            self.accept()

    def _say(self, text, rich=False):
        self.note.setTextFormat(Qt.RichText if rich else Qt.PlainText)
        self.note.setText(text)

    def _busy(self, on):
        self.tabs.setEnabled(not on)
        self.go.setEnabled(not on)

    def done(self, result):
        if result != QDialog.Accepted:
            self.stop.set()
        super().done(result)


# ---------- accounts you follow ----------

def ago(when):
    secs = max(0, time.time() - when)
    for size, word in ((86400, "day"), (3600, "hour"), (60, "minute")):
        if secs >= size:
            return f"{plural(int(secs // size), word)} ago"
    return "just now"


class FollowModel(QStandardItemModel):
    """Folders with accounts in them, then the accounts that aren't in any folder."""
    current_changed = Signal()
    dropped = Signal(object, object, object)        # usernames, folders, the folder to put them in

    def __init__(self):
        super().__init__()
        self.accounts = []
        self.folders = core.Folder()
        self.current = ""               # the account that's loaded, shown in bold
        self.news = {}                  # username -> how many new posts, if there are any
        self.dragged = [], []
        self.mime = f"application/x-following-{os.getpid()}-{id(self)}"    # only this list's

    def arrange(self, accounts, folders):
        self.accounts, self.folders = sorted(accounts, key=lambda a: a.username), folders
        self.clear()
        homes = {name: f for f in folders.walk() for name in f.accounts}
        inside = {}
        for a in self.accounts:
            inside.setdefault(id(homes.get(a.username, folders)), []).append(a)

        def fill(folder):
            rows, count = [], 0
            for sub in sorted(folder.folders, key=lambda f: f.name.casefold()):
                item = QStandardItem(sub.name)
                children, n = fill(sub)
                item.appendRows(children)
                item.setData(sub, FolderRole)
                item.setData(n, CountRole)
                item.setToolTip(f"{sub.name} · {plural(n, 'account')}")
                rows.append(item)
                count += n
            for a in inside.get(id(folder), ()):
                item = QStandardItem(f"@{a.username}")
                item.setData(a, MediaRole)
                item.setToolTip(" · ".join(filter(None, [
                    f"@{a.username}", a.full_name, "private" if a.is_private else "",
                    "verified" if a.is_verified else ""])))
                rows.append(item)
                count += 1
            return rows, count
        self.invisibleRootItem().appendRows(fill(folders)[0])

    def news_in(self, folder):
        return sum(self.news[name] for f in folder.walk()
                   for name in f.accounts & self.news.keys())

    def set_current(self, name):
        self.current = name or ""
        self.current_changed.emit()

    # ----- dragging -----
    def supportedDropActions(self):
        return Qt.MoveAction

    def supportedDragActions(self):
        return Qt.MoveAction

    def mimeTypes(self):
        return [self.mime]

    def mimeData(self, indexes):
        self.dragged = moving(indexes)
        data = QMimeData()
        data.setData(self.mime, b"1")
        return data

    def _target(self, parent):
        """The folder a drop lands in: next to an account means the folder it's in."""
        while parent.isValid():
            if parent.data(FolderRole) is not None:
                return parent.data(FolderRole)
            parent = parent.parent()
        return self.folders

    def canDropMimeData(self, data, action, row, column, parent):
        into = self._target(parent)
        return data.hasFormat(self.mime) and all(
            self.folders.can_move(f, into) for f in self.dragged[1])

    def dropMimeData(self, data, action, row, column, parent):
        if not self.canDropMimeData(data, action, row, column, parent):
            return False
        self.dropped.emit(*self.dragged, self._target(parent))
        return True

    def removeRows(self, row, count, parent=QModelIndex()):
        return False            # Qt tries this after a drag; the drop has already moved them


def moving(indexes):
    """(usernames, folders) picked, without what's inside a folder that's picked too."""
    folders = [i.data(FolderRole) for i in indexes if i.data(FolderRole) is not None]

    def covered(index):
        up = index.parent()
        while up.isValid():
            if any(up.data(FolderRole) is f for f in folders):
                return True
            up = up.parent()
        return False
    top = [i for i in indexes if not covered(i)]
    return ([i.data(MediaRole).username for i in top if i.data(MediaRole) is not None],
            [i.data(FolderRole) for i in top if i.data(FolderRole) is not None])


class FollowFilter(QSortFilterProxyModel):
    """A match shows the folders it's in; a matching folder shows everything in it."""
    def __init__(self, model):
        super().__init__()
        self.words = []
        self.setRecursiveFilteringEnabled(True)
        self.setAutoAcceptChildRows(True)
        self.setSourceModel(model)

    def set_text(self, text):
        changing = hasattr(self, "endFilterChange")
        if changing:
            self.beginFilterChange()
        self.words = text.casefold().lstrip("@").split()
        if changing:
            self.endFilterChange()
        else:
            self.invalidateFilter()

    def matches(self, index):
        a = index.data(MediaRole)
        text = (f"{a.username} {a.full_name}" if a is not None else
                str(index.data() or "")).casefold()
        return all(w in text for w in self.words)

    def filterAcceptsRow(self, row, parent):
        return not self.words or self.matches(self.sourceModel().index(row, 0, parent))


class FollowDelegate(QStyledItemDelegate):
    def __init__(self, view, avatars, model):
        super().__init__(view)
        self.avatars, self.model = avatars, model

    def sizeHint(self, option, index):
        return QSize(200, AVATAR + 10)

    def paint(self, painter, option, index):
        a = index.data(MediaRole)
        pal = option.palette
        painter.save()
        painter.setRenderHint(QPainter.Antialiasing)
        picked = option.state & QStyle.State_Selected
        if picked or option.state & QStyle.State_MouseOver:
            fill = QColor(self.parent().palette().color(QPalette.Highlight))
            fill.setAlpha(110 if picked else 45)
            painter.setPen(Qt.NoPen)
            painter.setBrush(fill)
            painter.drawRoundedRect(option.rect.adjusted(2, 1, -2, -1), 5, 5)
        if a is None:
            self._folder(painter, option, index)
        else:
            self._account(painter, option, a)
        painter.restore()

    def _folder(self, painter, option, index):
        r, pal, view = option.rect, option.palette, self.parent()
        icon = view.style().standardIcon(QStyle.SP_DirOpenIcon if view.isExpanded(index)
                                         else QStyle.SP_DirIcon)
        icon.paint(painter, QRect(r.x() + 6, r.y() + (r.height() - AVATAR) // 2, AVATAR, AVATAR)
                   .adjusted(3, 3, -3, -3))
        text = r.adjusted(AVATAR + 14, 2, -8, -2)
        count = f"{index.data(CountRole) or 0:,}"
        painter.setFont(option.font)
        painter.setPen(pal.color(QPalette.PlaceholderText))
        painter.drawText(text, Qt.AlignRight | Qt.AlignVCenter, count)
        metrics = painter.fontMetrics()
        text.setRight(text.right() - metrics.horizontalAdvance(count) - 8)
        news = 0 if view.isExpanded(index) else self.model.news_in(index.data(FolderRole))
        if news:
            used = metrics.horizontalAdvance(index.data())
            if used + 6 + self._news_width(option, news) <= text.width():
                self._news(painter, option, text.adjusted(used + 6, 0, 0, 0), news)
            else:                           # no room next to the name: below it
                half = text.height() // 2
                self._news(painter, option, text.adjusted(0, half, 0, 0), news)
                text.adjust(0, 0, 0, -half)
            painter.setFont(option.font)
        painter.setPen(pal.color(QPalette.Text))
        painter.drawText(text, Qt.AlignLeft | Qt.AlignVCenter,
                         metrics.elidedText(index.data(), Qt.ElideRight, text.width()))

    @staticmethod
    def _small(font, bold=False):
        font = QFont(font)
        font.setPointSizeF(max(7.0, font.pointSizeF() * 0.85))
        font.setBold(bold)
        return font

    def _news_width(self, option, count):
        font = self._small(option.font, bold=True)
        return QFontMetrics(font).horizontalAdvance(new_posts(count)) if count else 0

    def _news(self, painter, option, rect, count):
        dark = option.palette.color(QPalette.Base).lightness() < 128
        painter.setFont(self._small(option.font, bold=True))
        painter.setPen(NEW_ON_DARK if dark else NEW_ON_LIGHT)
        painter.drawText(rect, Qt.AlignLeft | Qt.AlignVCenter, new_posts(count))

    def _account(self, painter, option, a):
        pal, r = option.palette, option.rect
        pic = QRect(r.x() + 6, r.y() + (r.height() - AVATAR) // 2, AVATAR, AVATAR)
        round_ = QPainterPath()
        round_.addEllipse(pic)
        pixmap = self.avatars(a.pic_url) if a.pic_url else QPixmap()
        if pixmap is not None and not pixmap.isNull():
            painter.save()
            painter.setClipPath(round_)
            side = min(pixmap.width(), pixmap.height())
            painter.setRenderHint(QPainter.SmoothPixmapTransform)
            painter.drawPixmap(pic, pixmap, QRect((pixmap.width() - side) // 2,
                                                  (pixmap.height() - side) // 2, side, side))
            painter.restore()
        else:
            painter.fillPath(round_, QColor.fromHsv(zlib.crc32(a.username.encode()) % 360, 90, 170))
            painter.setPen(Qt.white)
            painter.drawText(pic, Qt.AlignCenter, a.username[:1].upper())

        text = r.adjusted(AVATAR + 14, 2, -6, -2)
        name = QFont(option.font)
        name.setBold(a.username == self.model.current)
        painter.setFont(name)
        painter.setPen(pal.color(QPalette.Text))
        marks = (" 🔒" if a.is_private else "") + (" ✓" if a.is_verified else "")
        metrics, line = painter.fontMetrics(), f"@{a.username}{marks}"
        used, news = metrics.horizontalAdvance(line), self.model.news.get(a.username, 0)
        wide = self._news_width(option, news)
        below = bool(news) and used + 6 + wide > text.width()       # no room next to the name
        first = text.adjusted(0, 0, 0, -text.height() // 2 if a.full_name or below else 0)
        second = text.adjusted(0, text.height() // 2, 0, 0)
        painter.drawText(first, Qt.AlignLeft | Qt.AlignVCenter,
                         metrics.elidedText(line, Qt.ElideRight, text.width()))
        if below:
            self._news(painter, option, second, news)
            second.setLeft(second.left() + wide + 6)
        elif news:
            self._news(painter, option, first.adjusted(used + 6, 0, 0, 0), news)
        if a.full_name:
            painter.setFont(self._small(option.font))
            painter.setPen(pal.color(QPalette.PlaceholderText))
            painter.drawText(second, Qt.AlignLeft | Qt.AlignVCenter,
                             painter.fontMetrics().elidedText(a.full_name, Qt.ElideRight,
                                                              second.width()))


class FollowTree(QTreeView):
    def __init__(self, model, proxy, delegate):
        super().__init__()
        self.setModel(proxy)
        self.setItemDelegate(delegate(self))
        self.mods = Qt.NoModifier           # keys held during the last click
        self.setHeaderHidden(True)
        self.setUniformRowHeights(True)
        self.setIndentation(16)
        self.setExpandsOnDoubleClick(False)     # one click does it
        self.setMouseTracking(True)
        self.setSelectionMode(QAbstractItemView.ExtendedSelection)
        self.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.setVerticalScrollMode(QAbstractItemView.ScrollPerPixel)
        self.setDragDropMode(QAbstractItemView.DragDrop)
        self.setDefaultDropAction(Qt.MoveAction)
        self.setAutoExpandDelay(600)            # a closed folder opens while dragging over it
        self.setContextMenuPolicy(Qt.CustomContextMenu)

    def drawRow(self, painter, option, index):
        """Without Qt's own highlight, which would also fill the gap left of the row."""
        option = QStyleOptionViewItem(option)
        option.palette.setBrush(QPalette.Highlight, Qt.transparent)
        super().drawRow(painter, option, index)

    def mouseReleaseEvent(self, e):
        self.mods = e.modifiers()
        super().mouseReleaseEvent(e)


class FollowingPanel(QWidget):
    """The accounts the logged-in account follows, sorted into folders. Clicking one opens it."""
    chosen = Signal(str)
    sync_clicked = Signal()
    folders_changed = Signal()
    check_wanted = Signal(object)       # usernames to check for new posts, or None: everyone
    seen_wanted = Signal(object)        # usernames whose new posts don't need showing any more

    def __init__(self, avatars):
        super().__init__()
        self.arranging = False              # folders open and close by themselves right now
        self.model = FollowModel()
        self.proxy = FollowFilter(self.model)
        title = QLabel("<b>Following</b>")
        self.folder_btn = QToolButton(clicked=lambda: self.new_folder())
        self.folder_btn.setIcon(self.style().standardIcon(QStyle.SP_FileDialogNewFolder))
        self.folder_btn.setToolTip("New folder, for sorting the accounts you follow")
        self.folder_btn.setEnabled(False)
        self.sync_btn = QPushButton("Sync", clicked=lambda: self.sync_clicked.emit())
        self.sync_btn.setToolTip("Get the list of accounts you follow from Instagram again")
        self.sync_btn.setAutoDefault(False)
        head = QHBoxLayout()
        head.addWidget(title, 1)
        head.addWidget(self.folder_btn)
        head.addWidget(self.sync_btn)
        self.filter = QLineEdit(placeholderText="Filter (Ctrl+G)", clearButtonEnabled=True)
        self.filter.textChanged.connect(self._filtered)
        self.filter.returnPressed.connect(self._choose_first)
        self.filter.installEventFilter(self)
        self.list = FollowTree(self.model, self.proxy,
                               lambda view: FollowDelegate(view, avatars, self.model))
        self.list.clicked.connect(self._mouse_clicked)
        self.list.expanded.connect(lambda index: self._opened(index, True))
        self.list.collapsed.connect(lambda index: self._opened(index, False))
        self.list.customContextMenuRequested.connect(
            lambda pos: self.menu().exec(self.list.viewport().mapToGlobal(pos)))
        self.list.installEventFilter(self)
        self.model.current_changed.connect(self.list.viewport().update)
        # after the drag is over: this replaces the rows Qt is still working with
        self.model.dropped.connect(self.move_to, Qt.QueuedConnection)
        self.news_btn = QPushButton("Check for new posts",
                                    clicked=lambda: self.check_wanted.emit(None))
        self.news_btn.setToolTip("See who posted since you last opened their account here")
        self.news_btn.setAutoDefault(False)
        self.can_check = False
        self.status = QLabel(wordWrap=True, textFormat=Qt.PlainText)
        self.status.setForegroundRole(QPalette.PlaceholderText)
        box = QVBoxLayout(self)
        box.setContentsMargins(0, 0, 4, 0)
        box.addLayout(head)
        box.addWidget(self.filter)
        box.addWidget(self.list, 1)
        box.addWidget(self.news_btn)
        box.addWidget(self.status)
        self.setMinimumWidth(180)

    @property
    def folders(self):
        return self.model.folders

    def _rows(self, parent=QModelIndex()):
        """Everything the filter lets through, top to bottom, closed folders included."""
        for row in range(self.proxy.rowCount(parent)):
            index = self.proxy.index(row, 0, parent)
            yield index
            yield from self._rows(index)

    @staticmethod
    def _key(index):
        a = index.data(MediaRole)
        return a.username if a is not None else id(index.data(FolderRole))

    def _in_view(self, index):
        """The row itself, or the closed folder it's in."""
        seen, up = index, index.parent()
        while up.isValid():
            if not self.list.isExpanded(up):
                seen = up
            up = up.parent()
        return seen

    def set_accounts(self, accounts, folders=None):
        """New list, keeping what's highlighted and the account the keyboard is on, so Enter
        still opens it."""
        current = self.list.currentIndex()
        current = self._key(current) if current.isValid() else None
        picked = {self._key(i) for i in self.list.selectedIndexes()}
        bar = self.list.verticalScrollBar().value()
        self.model.arrange(accounts, self.folders if folders is None else folders)
        self.proxy.set_text(self.filter.text())
        self._open_folders()
        rows = {self._key(i): i for i in self._rows()}
        if current in rows:
            self.list.setCurrentIndex(self._in_view(rows[current]))
            for key in picked & rows.keys():
                if self._in_view(rows[key]) == rows[key]:
                    self.list.selectionModel().select(rows[key], QItemSelectionModel.Select)
            self.list.verticalScrollBar().setValue(bar)
        elif self.proxy.rowCount():
            self.list.setCurrentIndex(self.proxy.index(0, 0))

    def _open_folders(self):
        """Folders the way they were left, or all open while filtering."""
        self.list.setRootIsDecorated(bool(self.folders.folders))    # no arrows, no gap for them
        self.arranging = True
        try:
            for index in self._rows():
                folder = index.data(FolderRole)
                if folder is not None:
                    self.list.setExpanded(index, bool(self.proxy.words) or folder.opened)
        finally:
            self.arranging = False

    def _opened(self, index, on):
        folder = index.data(FolderRole)
        if folder is not None and not self.arranging and not self.proxy.words:
            folder.opened = on
            self.folders_changed.emit()

    def usernames(self):
        return [a.username for a in self.model.accounts]

    def show_news(self, news):
        self.model.news = news
        self.list.viewport().update()

    def _filtered(self, *_):
        self.proxy.set_text(self.filter.text())
        self._open_folders()
        first = self.proxy.index(0, 0)
        if self.proxy.words:
            # Enter opens an account: one that matches itself before one in a matching folder
            accounts = [i for i in self._rows() if i.data(MediaRole) is not None]
            first = next((i for i in accounts if self.proxy.matches(i)),
                         accounts[0] if accounts else first)
        if first.isValid():
            self.list.setCurrentIndex(first)

    def _mouse_clicked(self, index):
        if not self.list.mods & (Qt.ControlModifier | Qt.ShiftModifier):    # those highlight
            self._clicked(index)

    def _clicked(self, index):
        if not index.isValid():
            return
        if index.data(FolderRole) is not None:
            self.list.setExpanded(index, not self.list.isExpanded(index))
        else:
            self.chosen.emit(index.data(MediaRole).username)

    def _choose_first(self):
        index = self.list.currentIndex()
        if not index.isValid() and self.proxy.rowCount():
            index = self.proxy.index(0, 0)
        self._clicked(index)

    # ----- folders -----
    def _changed(self):
        self.set_accounts(self.model.accounts)
        self.folders_changed.emit()

    def _ask_name(self, title, text=""):
        """A folder name, or None. None too if another login's list came up meanwhile."""
        folders = self.folders
        name, ok = QInputDialog.getText(self, title, "Name:", QLineEdit.Normal, text)
        return name if ok and name.strip() and folders is self.folders else None

    def new_folder(self, into=None, usernames=(), folders=()):
        name = self._ask_name("New folder")
        if name is None:
            return
        into = into or self.folders
        folder = self.folders.add(name, into)
        while into is not None:             # so the new folder can be seen
            into.opened, into = True, self.folders.parent_of(into)
        self.move_to(usernames, folders, folder)

    def move_to(self, usernames, folders, into):
        if not any(f is into for f in self.folders.walk()):
            return                          # gone, or another login's
        self.folders.put(usernames, into)
        for f in folders:
            self.folders.move(f, into)
        self._changed()

    def rename_folder(self, folder):
        name = self._ask_name("Rename folder", folder.name)
        if name is not None:
            self.folders.rename(folder, name)
            self._changed()

    def remove_folder(self, folder):
        followed, all_folders = set(self.usernames()), self.folders
        inside = sum(len(f.accounts & followed) for f in folder.walk())
        if (inside or folder.folders) and QMessageBox.question(
                self, "Remove folder?",
                f"Remove the folder \"{folder.name}\"? What's in it moves up one level.\n\n"
                "This only changes the list here. You keep following everyone."
                ) != QMessageBox.Yes:
            return
        if all_folders is self.folders:
            self.folders.remove(folder)
            self._changed()

    def menu(self):
        """The right-click menu for what's highlighted."""
        menu = QMenu(self)
        menu.setAttribute(Qt.WA_DeleteOnClose)
        names, folders = moving(self.list.selectedIndexes())
        if len(names) == 1 and not folders:
            menu.addAction(f"Open @{names[0]}", lambda: self.chosen.emit(names[0]))
        if names or folders:
            everyone = set(names).union(*(f.accounts for m in folders for f in m.walk()))
            everyone &= set(self.usernames())
            check = menu.addAction("Check for new posts", lambda: self.check_wanted.emit(everyone))
            check.setEnabled(self.can_check and bool(everyone))
            if everyone & self.model.news.keys():
                menu.addAction("Mark as seen", lambda: self.seen_wanted.emit(everyone))
            menu.addSeparator()
            to = menu.addMenu("Move to")
            to.addAction("New folder…", lambda: self.new_folder(None, names, folders))
            to.addSeparator()
            for f in self.folders.walk():
                if f is self.folders:
                    text = "Not in a folder" if not folders else "Top level"
                else:
                    text = " / ".join(self.folders.path_to(f)).replace("&", "&&")
                act = to.addAction(text, lambda f=f: self.move_to(names, folders, f))
                act.setEnabled(all(self.folders.can_move(m, f) for m in folders))
            menu.addSeparator()
        if len(folders) == 1 and not names:
            folder = folders[0]
            menu.addAction("New folder inside…", lambda: self.new_folder(folder))
            menu.addAction("Rename…", lambda: self.rename_folder(folder))
            menu.addAction("Remove folder", lambda: self.remove_folder(folder))
            menu.addSeparator()
        new = menu.addAction("New folder…", lambda: self.new_folder())
        new.setEnabled(self.folder_btn.isEnabled())
        if self.folders.folders:
            menu.addAction("Open all folders", lambda: self._open_all(True))
            menu.addAction("Close all folders", lambda: self._open_all(False))
        return menu

    def _open_all(self, on):
        for f in self.folders.walk():
            f.opened = on
        self._changed()

    def _folder_key(self, key):
        """F2 and Delete on a folder."""
        names, folders = moving(self.list.selectedIndexes())
        if len(folders) == 1 and not names:
            (self.rename_folder if key == Qt.Key_F2 else self.remove_folder)(folders[0])

    def eventFilter(self, obj, e):
        if e.type() == QEvent.KeyPress:
            key = e.key()
            if obj is self.filter and key in (Qt.Key_Down, Qt.Key_Up, Qt.Key_PageDown,
                                              Qt.Key_PageUp):
                self.list.setFocus()
                QApplication.sendEvent(self.list, e)
                return True
            if obj is self.list and key in (Qt.Key_Return, Qt.Key_Enter):
                self._clicked(self.list.currentIndex())
                return True
            if obj is self.list and key in (Qt.Key_F2, Qt.Key_Delete):
                self._folder_key(key)
                return True
            if obj is self.list and e.text().isprintable() and e.text().strip() and \
                    not e.modifiers() & (Qt.ControlModifier | Qt.AltModifier):
                self.filter.setFocus()          # typing in the list filters it
                self.filter.insert(e.text())
                return True
        return super().eventFilter(obj, e)


# ---------- where files go ----------

def tidy(path):
    """A path as people write it: ~ for the home folder."""
    home = os.path.expanduser("~")
    return "~" + path[len(home):] if path == home or path.startswith(home + os.sep) else path


def under(base, path):
    """The path as seen from the base folder, or the whole path if it's somewhere else."""
    inside = os.path.relpath(path, base)
    return path if inside == ".." or inside.startswith(".." + os.sep) else \
        "" if inside == "." else inside


def blocked_by(path):
    """The file that's in the way of making this folder, or ""."""
    while path != os.path.dirname(path):
        if os.path.lexists(path):
            return "" if os.path.isdir(path) else path
        path = os.path.dirname(path)
    return ""


class SaveDialog(QDialog):
    """Asks where in the default folder a download goes."""

    def __init__(self, parent, base, suggested, what):
        super().__init__(parent)
        self.base = base
        self.setWindowTitle("Save to")
        self.where = QLineEdit(under(base, suggested))
        self.where.setPlaceholderText("the default folder itself")
        self.where.textChanged.connect(self._check)
        row = QHBoxLayout()
        row.addWidget(QLabel(f"{tidy(base).rstrip(os.sep)}{os.sep}", textFormat=Qt.PlainText))
        row.addWidget(self.where, 1)
        self.tree = QTreeView(headerHidden=True)
        self.tree.setMinimumHeight(220)
        self.files = QFileSystemModel(self)
        self.files.setFilter(QDir.AllDirs | QDir.NoDotAndDotDot)
        if os.path.isdir(base):
            self.files.setRootPath(base)
            self.tree.setModel(self.files)
            self.tree.setRootIndex(self.files.index(base))
            for column in range(1, self.files.columnCount()):
                self.tree.hideColumn(column)
            if os.path.isdir(suggested) and under(base, suggested) not in ("", suggested):
                self.tree.setCurrentIndex(self.files.index(suggested))
            self.tree.selectionModel().currentChanged.connect(self._picked)
            self.where.textEdited.connect(lambda *_: self.tree.clearSelection())
        else:
            self.tree.hide()                # nothing in it to pick from yet
        self.note = QLabel(wordWrap=True, textFormat=Qt.PlainText)
        self.buttons = QDialogButtonBox(QDialogButtonBox.Save | QDialogButtonBox.Cancel)
        self.buttons.accepted.connect(self.accept)
        self.buttons.rejected.connect(self.reject)
        self.buttons.button(QDialogButtonBox.Save).setDefault(True)
        other = self.buttons.addButton("Somewhere else…", QDialogButtonBox.ActionRole)
        other.clicked.connect(self._elsewhere)
        other.setAutoDefault(False)
        box = QVBoxLayout(self)
        box.addWidget(QLabel(what, textFormat=Qt.PlainText))
        box.addLayout(row)
        box.addWidget(self.tree, 1)
        box.addWidget(self.note)
        box.addWidget(self.buttons)
        self.resize(560, 420 if os.path.isdir(base) else 0)
        self.where.selectAll()
        self.where.setFocus()
        self._check()

    def folder(self):
        text = os.path.expanduser(self.where.text().strip())
        return os.path.normpath(os.path.join(self.base, text))

    def _check(self, *_):
        folder = self.folder()
        file = blocked_by(folder)
        self.note.setText(f"{tidy(file)} is a file, not a folder." if file else
                          f"Saves into {tidy(folder)}"
                          f"{'' if os.path.isdir(folder) else '  (a new folder)'}")
        self.buttons.button(QDialogButtonBox.Save).setEnabled(not file)

    def _picked(self, index, _=None):
        if index.isValid():
            self.where.setText(under(self.base, self.files.filePath(index)))

    def _elsewhere(self):
        start = self.folder()
        while not os.path.isdir(start):
            start = os.path.dirname(start)
        folder = QFileDialog.getExistingDirectory(self, "Choose where to save", start)
        if folder:
            self.tree.clearSelection()
            self.where.setText(under(self.base, os.path.normpath(folder)))


class SettingsDialog(QDialog):
    def __init__(self, parent, base, by_folder, per_account):
        super().__init__(parent)
        self.setWindowTitle("Settings")
        self.base = QLineEdit(base)
        self.base.textChanged.connect(self._check)
        browse = QPushButton("Browse…", clicked=self._browse)
        browse.setAutoDefault(False)
        row = QHBoxLayout()
        row.addWidget(self.base, 1)
        row.addWidget(browse)
        self.by_folder = QCheckBox("Don't ask for accounts I've sorted into a folder",
                                   checked=by_folder)
        self.by_folder.toggled.connect(self._check)
        self.per_account = QCheckBox("Give each account its own folder inside that one",
                                     checked=per_account)
        self.note = QLabel(wordWrap=True, textFormat=Qt.PlainText)
        self.note.setForegroundRole(QPalette.PlaceholderText)
        self.per_account.toggled.connect(self._check)
        inner = QVBoxLayout()
        inner.setContentsMargins(24, 0, 0, 0)
        inner.addWidget(self.per_account)
        inner.addWidget(self.note)
        self.buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        self.buttons.accepted.connect(self.accept)
        self.buttons.rejected.connect(self.reject)
        box = QVBoxLayout(self)
        box.addWidget(QLabel("<b>Default folder for downloads</b>"))
        box.addLayout(row)
        box.addSpacing(10)
        box.addWidget(QLabel("<b>Asking where to save</b>"))
        box.addWidget(self.by_folder)
        box.addLayout(inner)
        box.addStretch(1)
        box.addWidget(self.buttons)
        self.setMinimumWidth(520)
        self._check()

    def folder(self):
        return os.path.abspath(os.path.expanduser(self.base.text().strip() or DEFAULT_OUT))

    def _check(self, *_):
        on, folder = self.by_folder.isChecked(), self.folder()
        self.per_account.setEnabled(on)
        file = blocked_by(folder)
        self.buttons.button(QDialogButtonBox.Ok).setEnabled(not file)
        if file:
            self.note.setText(f"{tidy(file)} is a file, not a folder.")
        elif on:
            example = os.path.join(folder, "Art", *(["someone"] if self.per_account.isChecked()
                                                    else []))
            self.note.setText(f"@someone in your folder \"Art\" saves into {tidy(example)}. "
                              "Everyone else still asks.")
        else:
            self.note.setText("Every download asks where to save.")

    def _browse(self):
        start = self.folder()
        while not os.path.isdir(start):
            start = os.path.dirname(start)
        folder = QFileDialog.getExistingDirectory(self, "Choose the default folder", start)
        if folder:
            self.base.setText(folder)


# ---------- main window ----------

class Window(QMainWindow):
    def __init__(self, settings=None):
        super().__init__()
        self.setWindowTitle("Instagram Downloader")
        self.resize(1120, 800)
        self.settings = settings or QSettings(
            os.path.expanduser("~/.config/instagram-downloader/settings.ini"),
            QSettings.IniFormat)
        collect_on_gui_thread(self)
        self.bridge = Bridge()
        self.client = None
        self.checking = None            # Event of the startup login check, while it runs
        self.listing = None
        self.load_stop = None           # Event while posts are loading
        self.download_stop = None       # Event while downloading
        self.after_login = None

        self.model = MediaModel()
        self.proxy = MediaFilter(self.model)
        self.images = ImageLoader()
        self.images.loaded.connect(self._image_loaded)
        self.thumbs, self.previews = PixmapCache(THUMB_CACHE), PixmapCache(40)
        self.hover = None
        self.hover_timer = QTimer(self, singleShot=True, interval=HOVER_DELAY)
        self.hover_timer.timeout.connect(self._show_preview)
        self.repaint_timer = QTimer(self, singleShot=True, interval=40)
        # Many changes can arrive at once, so these wait until things settle.
        self.update_timer = QTimer(self, singleShot=True, interval=0)
        self.incoming = []              # pictures read but not in the grid yet
        self.incoming_timer = QTimer(self, singleShot=True, interval=100)
        self.incoming_timer.timeout.connect(self._show_incoming)
        self.failures = {}              # (kind, url) -> (tries, when to try again)
        self.avatars = PixmapCache(600)
        # source -> bytes of a moving picture. When those go, the still goes too, so the next
        # hover fetches the file again rather than showing it without motion.
        self.animations = PixmapCache(ANIMATIONS_KEPT,
                                      lambda source: self.previews.items.pop(source, None))
        self.fresh_video = {}           # key -> renewed video link, after one stopped working
        self.renewing = set()           # keys whose video link is being renewed
        self.renew_stop = threading.Event()     # set when the login those renewals use goes
        self.follow_stop = None         # Event while the Following list syncs
        self.news_stop = None           # Event while accounts are checked for new posts
        self.news_done = 0, 0           # how many of how many, meanwhile
        self.post_counts = core.PostCounts()
        self.unseen = None              # listing of an account just opened, until posts show
        self.disk_folder = None         # where the model's saved marks come from
        self.follow_client = None       # whose list the Following panel shows
        self.asking = False             # a question or login window from load() is open

        self._build()
        self._restore()
        self._update()
        QTimer.singleShot(0, self._check_saved_login)

    # ----- layout -----
    def _build(self):
        self.target = QLineEdit(placeholderText="Profile name, or a link to a profile or post")
        self.target.returnPressed.connect(self.load)
        self.names = QStringListModel(self)
        completer = QCompleter(self.names, self)
        completer.setCaseSensitivity(Qt.CaseInsensitive)
        completer.setFilterMode(Qt.MatchContains)
        completer.setMaxVisibleItems(12)
        completer.activated.connect(self._completed)
        self.target.setCompleter(completer)
        self.follow_btn = QToolButton(text="Following", checkable=True)
        self.follow_btn.setToolTip("Show or hide the accounts you follow")
        self.follow_btn.toggled.connect(self._show_following)
        self.amount = QComboBox()
        for label, n in AMOUNTS:
            self.amount.addItem(label, n)
        self.load_btn = QPushButton("Load", clicked=self._load_clicked)
        self.more_btn = QPushButton("Load more", clicked=self.load_more)
        self.account_btn = QToolButton(popupMode=QToolButton.InstantPopup,
                                       toolButtonStyle=Qt.ToolButtonTextOnly)
        self.account_menu = QMenu(self)
        self.account_menu.aboutToShow.connect(self._fill_account_menu)
        self.account_btn.setMenu(self.account_menu)
        top = QHBoxLayout()
        top.addWidget(self.follow_btn)
        top.addWidget(QLabel("Profile:"))
        top.addWidget(self.target, 1)
        top.addWidget(self.amount)
        top.addWidget(self.load_btn)
        top.addWidget(self.more_btn)
        top.addSpacing(12)
        top.addWidget(self.account_btn)

        self.order = QComboBox()
        self.order.addItem("Newest first", True)
        self.order.addItem("Oldest first", False)
        self.order.currentIndexChanged.connect(self._order_changed)
        self.kind = QComboBox()
        for label, value in (("Pictures and videos", "all"), ("Pictures only", "images"),
                             ("Videos only", "videos")):
            self.kind.addItem(label, value)
        self.kind.currentIndexChanged.connect(self._filter_changed)
        self.search = QLineEdit(placeholderText="Search captions and dates (Ctrl+F)",
                                clearButtonEnabled=True)
        self.search.textChanged.connect(self._filter_changed)
        self.untick_saved_btn = QPushButton("Untick saved", clicked=self._untick_saved,
                                            visible=False)
        self.untick_saved_btn.setToolTip("Untick the highlighted ones that are already saved")
        self.tick_btn = QPushButton("Tick highlighted", clicked=self._toggle_highlighted)
        self.tick_btn.setToolTip("Tick or untick everything highlighted (Space)")
        self.tick_all_btn = QPushButton("Tick all", clicked=self._tick_all)
        self.untick_btn = QPushButton("Untick all", clicked=self._untick_all)
        self.untick_btn.setToolTip("Ctrl+Shift+A")
        help_btn = QPushButton("Shortcuts", clicked=self._show_help)
        help_btn.setToolTip("F1")
        tools = QHBoxLayout()
        for w in (self.order, self.kind):
            tools.addWidget(w)
        tools.addWidget(self.search, 1)
        # The one that comes and goes is next to the search box, so the others stay put.
        for w in (self.untick_saved_btn, self.tick_btn, self.tick_all_btn, self.untick_btn,
                  help_btn):
            tools.addWidget(w)

        self.view = MediaView(self.model, self.proxy)
        self.view.setItemDelegate(TileDelegate(self.view, self._thumb, self.model))
        self.view.hovered.connect(self._hover)
        self.view.menu_wanted.connect(self._context_menu)
        self.repaint_timer.timeout.connect(self.view.viewport().update)
        self.empty = QLabel(self.view, alignment=Qt.AlignCenter, wordWrap=True)
        self.empty.setAttribute(Qt.WA_TransparentForMouseEvents)
        self.view.installEventFilter(self)

        self.where = QLineEdit(readOnly=True, frame=False, focusPolicy=Qt.ClickFocus)
        self.where.setStyleSheet("background: transparent")
        self.settings_btn = QPushButton("Settings…", clicked=self._show_settings)
        self.settings_btn.setToolTip("The default folder, and when to ask where to save (Ctrl+,)")
        self.open_btn = QPushButton("Open folder", clicked=self._open_folder)
        self.get_btn = QPushButton(clicked=self._download_clicked)
        self.get_btn.setMinimumWidth(170)
        bottom = QHBoxLayout()
        bottom.addWidget(self.where, 1)
        for w in (self.settings_btn, self.open_btn, self.get_btn):
            bottom.addWidget(w)

        self.counts = QLabel()
        self.status = QLabel(wordWrap=True, textFormat=Qt.PlainText)
        self.bar = QProgressBar(maximumWidth=240, visible=False)
        info = QHBoxLayout()
        info.addWidget(self.status, 1)
        info.addWidget(self.bar)
        info.addWidget(self.counts)

        page = QWidget()
        box = QVBoxLayout(page)
        for part in (top, tools):
            box.addLayout(part)
        box.addWidget(self.view, 1)
        box.addLayout(info)
        box.addLayout(bottom)
        self.panel = FollowingPanel(lambda url: self._fetch(
            "avatar", self.avatars, url, round(AVATAR * self.devicePixelRatioF())))
        self.panel.chosen.connect(self._follow_chosen)
        self.panel.sync_clicked.connect(self._sync_clicked)
        self.panel.folders_changed.connect(self._save_folders)
        self.panel.check_wanted.connect(self._check_clicked)
        self.panel.seen_wanted.connect(self._mark_seen)
        self.panel.setContentsMargins(8, 8, 0, 8)
        self.split = QSplitter()
        self.split.addWidget(self.panel)
        self.split.addWidget(page)
        self.split.setStretchFactor(1, 1)
        self.split.setCollapsible(0, False)    # the Following button and Ctrl+G bring it back
        self.split.setCollapsible(1, False)
        self.split.setSizes([240, 880])
        self.split.splitterMoved.connect(lambda *_: self._hover(None))
        self.setCentralWidget(self.split)
        self.preview = Preview(page)
        self.preview.video_failed.connect(self._video_failed)
        # only Return in a text box or an explicit click should press these
        for b in page.findChildren(QPushButton):
            b.setAutoDefault(False)
            b.setFocusPolicy(Qt.TabFocus)       # a click leaves the keyboard with the grid

        self.repaint_timer.timeout.connect(self.panel.list.viewport().update)
        self.model.ticks_changed.connect(self._update)
        self.model.ticks_changed.connect(self.view.viewport().update)
        self.update_timer.timeout.connect(self._settled)
        for signal in (self.view.selectionModel().selectionChanged, self.proxy.rowsInserted,
                       self.proxy.rowsRemoved, self.proxy.modelReset, self.proxy.layoutChanged):
            signal.connect(lambda *_: self.update_timer.start())

        for keys, action in (("Ctrl+F", self._focus_search), ("Ctrl+L", self._focus_target),
                             ("Ctrl+G", self._focus_following),
                             ("Ctrl+Return", self._download_key), ("Ctrl+Enter", self._download_key),
                             ("Ctrl+,", self._show_settings), ("F1", self._show_help)):
            QShortcut(QKeySequence(keys), self, activated=action)
        for keys, action in (("Ctrl+I", self.view.invert_highlight),
                             ("Ctrl+Shift+A", self._untick_all)):
            QShortcut(QKeySequence(keys), self.view, activated=action,
                      context=Qt.WidgetShortcut)

    def _restore(self):
        self.amount.setCurrentIndex(max(0, self.amount.findText(
            str(self.settings.value("amount", "50 posts")))))
        self.order.setCurrentIndex(1 if self.settings.value("order") == "oldest" else 0)
        geometry = self.settings.value("geometry")
        if geometry:
            self.restoreGeometry(geometry)
        split = self.settings.value("split")
        if split:
            self.split.restoreState(split)
        shown = str(self.settings.value("following", "true")).lower() != "false"
        self.follow_btn.setChecked(shown)
        self.panel.setVisible(shown)

    def eventFilter(self, obj, e):
        if obj is self.view and e.type() == QEvent.Resize:
            self.empty.setGeometry(self.view.rect().adjusted(40, 0, -40, 0))
            self._hover(None)
        return super().eventFilter(obj, e)

    def _settled(self):
        self._update()
        self.view.rehover()

    def _update(self):
        """Make every button and counter match what's going on."""
        loading, downloading = self.load_stop is not None, self.download_stop is not None
        ticked, shown = len(self.model.ticked), self.proxy.rowCount()
        picked = self.view.highlighted_count()
        self.load_btn.setText("Stop loading" if loading else "Load")
        self.load_btn.setEnabled((loading and not self.load_stop.is_set())
                                 or (not loading and not downloading and not self.checking))
        self.more_btn.setEnabled(not loading and not self.checking
                                 and self._can_continue())
        self.target.setEnabled(not loading)
        self.account_btn.setEnabled(not loading and not downloading)
        self.account_btn.setText("Checking login…" if self.checking else
                                 f"@{self.client.username} ▾" if self.client else "Not logged in ▾")
        self.tick_btn.setEnabled(picked > 0)
        saved = self._highlighted_saved()
        extra = len(saved & self.model.ticked)
        self.untick_saved_btn.setText(f"Untick {extra:,} saved" if extra else "Untick saved")
        self.untick_saved_btn.setEnabled(extra > 0)
        self.untick_saved_btn.setVisible(bool(saved))
        self.tick_all_btn.setEnabled(shown > 0)
        self.untick_btn.setEnabled(ticked > 0)
        self.settings_btn.setEnabled(not downloading)
        name = self.listing.name if self.listing else None
        text = (f"Saving into {tidy(self.tally['folder'])}" if downloading else
                f"@{name} saves into {tidy(self._folder())}" if name in self._sorted_places() else
                f"Asks where to save, in {tidy(self._base())}")
        if text != self.where.text():
            self.where.setText(text)
            self.where.setCursorPosition(0)
            self.where.setToolTip(text)
        self.get_btn.setText("Stop download" if downloading else
                             f"Download {ticked:,} ticked" if ticked else "Download ticked")
        self.get_btn.setEnabled(not self.download_stop.is_set() if downloading else ticked > 0)
        self.open_btn.setEnabled(bool(self.listing))
        self.panel.folder_btn.setEnabled(self.follow_client is not None)
        syncing = self.follow_stop is not None
        self.panel.sync_btn.setText("Stop" if syncing else "Sync")
        self.panel.sync_btn.setEnabled(not self.follow_stop.is_set() if syncing
                                       else bool(self.client) and not self.checking)
        news = self.news_stop
        self.panel.can_check = (bool(self.client and self.panel.model.accounts)
                                and not self.checking and not news)
        self.panel.news_btn.setText("Stop checking ({:,} of {:,})".format(*self.news_done) if news
                                    else "Check for new posts")
        self.panel.news_btn.setEnabled(not news.is_set() if news else self.panel.can_check)

        parts = []
        if self.model.rows:
            parts.append(f"{shown:,} shown")
            parts.append(f"{picked:,} highlighted")
            hidden = ticked - len(self.model.ticked.intersection(self.view.shown_keys())) \
                if ticked and shown < len(self.model.rows) else 0
            parts.append(f"{ticked:,} ticked" + (f" ({hidden:,} hidden by the filter)"
                                                 if hidden else ""))
        self.counts.setText("  ·  ".join(parts))
        self.empty.setText("" if shown else
                           "Nothing matches the search." if self.model.rows else
                           "Loading…" if loading else
                           "Type a profile name above and press Load.\n\nThen highlight pictures "
                           "like files in a folder and press Space to tick them.")

    def say(self, text):
        self.status.setText(text)

    # ----- account -----
    def _check_saved_login(self):
        names = core.saved_logins()
        last = self.settings.value("account", "")
        if last == "-":                 # logged out on purpose
            return
        name = last if last in names else (names[0] if names else None)
        if name:
            self._use_saved(name)
        else:
            self.say("Log in to get started: click \"Not logged in\" at the top right.")

    def _use_saved(self, name):
        self._stop_checking()
        stop = self.checking = threading.Event()
        self.checking_name = name
        self.say(f"Checking the saved login for {name}…")
        self._update()

        def work():
            try:
                result, error = core.Client.from_saved(name, stop, self._notify), None
            except core.Cancelled:
                return
            except Exception as e:
                result, error = None, e
            self.bridge(lambda: finish(result, error))

        def finish(result, error):
            if self.checking is not stop:
                return
            self.checking = None
            if error:
                if (isinstance(error, core.LoginNeeded) and self.client
                        and self.client.username == name):
                    self.client = None
                text = str(error)
                if self.client:
                    text += f" Still using {self.client.username}."
                self.say(text)
            else:
                client, verified = result
                self._adopt(client, verified)
                if not verified:
                    self.say(f"Instagram couldn't check the login for {name} right now. "
                             "It will be tried when you load a profile.")
            self._update()
        threading.Thread(target=work, daemon=True).start()

    def _stop_checking(self):
        if self.checking:
            self.checking.set()
            self.checking = None

    def _adopt(self, client, verified=True):
        self._stop_checking()
        if self.listing and self.listing.client.username == client.username:
            # Same account again: keep the open list going with the new login.
            self.listing.client.take_login(client)
            client = self.listing.client
        client.notify = self._notify
        if self.client is not client:
            self._stop_renewals()
        self.client = client
        self.settings.setValue("account", client.username)
        self.say(f"Logged in as {client.username}.")
        self._following_for(client, sync=verified)
        self._update()

    def _can_continue(self):
        """"Load more" goes on with the account that started the list."""
        return (bool(self.listing) and not self.listing.finished
                and self.listing.client is self.client)

    def _notify(self, text):
        self.bridge(lambda: self.say(text))

    def _fill_account_menu(self):
        menu = self.account_menu
        menu.clear()
        current = self.client.username if self.client else None
        for name in core.saved_logins():
            act = QAction(f"@{name}", menu, checkable=True, checked=name == current)
            act.triggered.connect(lambda _=False, n=name: self._use_saved(n))
            menu.addAction(act)
        menu.addSeparator()
        menu.addAction("Log in to an account…", lambda: self.log_in())
        if current:
            menu.addAction(f"Log out {current} and forget the login…", self._log_out)

    def log_in(self, message=""):
        dialog = LoginDialog(self, self.bridge, message)
        if dialog.exec() == QDialog.Accepted and dialog.client:
            self._adopt(dialog.client)
            return True
        self._update()
        return False

    def _log_out(self):
        client, name = self.client, self.client.username
        if QMessageBox.question(
                self, "Log out?",
                f"Remove the saved login for {name} from this computer?\n\nThe instaloader "
                "command uses the same saved login, so it will need to log in again too. "
                "Your browser stays logged in, and your folders are kept for next time.") != QMessageBox.Yes:
            return
        try:
            core.forget_login(name)
        except OSError as e:
            QMessageBox.warning(self, "Couldn't log out", str(e))
            return
        if self.checking and self.checking_name == name:
            self._stop_checking()
        if self.client is client or (self.client and self.client.username == name):
            self.client = None
            self.settings.setValue("account", "-")
        # Who an account follows is its own business: forget that too. The folders stay, as
        # sorting everyone again is a lot of work, and the question above says so.
        self._stop_renewals()
        if self.follow_client and self.follow_client.username == name:
            self._stop_sync()
            self._stop_news()
            self.follow_client, self.post_counts = None, core.PostCounts()
            self.panel.set_accounts([], core.Folder())
            self.panel.show_news({})
            self.panel.status.setText("Log in to see the accounts you follow.")
            self.names.setStringList([])
            self._recheck(always=False)
        core.forget_following(self._following_path(name))
        core.forget_following(self._posts_path(name))
        self.say(f"Logged out {name}.")
        self._update()

    # ----- accounts you follow -----
    def _following_path(self, name):
        return core.following_file(os.path.dirname(os.path.abspath(self.settings.fileName())),
                                   name)

    def _posts_path(self, name):
        return core.posts_file(os.path.dirname(os.path.abspath(self.settings.fileName())), name)

    def _folders_path(self, name):
        return core.folders_file(os.path.dirname(os.path.abspath(self.settings.fileName())), name)

    def _save_folders(self):
        if self.follow_client is None:
            return
        try:
            core.save_folders(self._folders_path(self.follow_client.username), self.panel.folders)
        except OSError as e:
            self.say(f"Couldn't save your folders: {e.strerror or e}")
        self._recheck(always=False)

    def _following_for(self, client, sync=True):
        """Show the saved list for this login, and sync it if it's missing or old."""
        if self.follow_client is not None and self.follow_client.username == client.username:
            self.follow_client = client
            if sync and not self.follow_stop:
                when, _ = core.load_following(self._following_path(client.username))
                if when is None or time.time() - when > FOLLOWING_STALE:
                    self._sync(auto=True)
            return
        self._stop_sync()
        self._stop_news()
        self.follow_client = client
        self.post_counts = core.PostCounts.load(self._posts_path(client.username))
        when, accounts = core.load_following(self._following_path(client.username))
        folders, problem = core.load_folders(self._folders_path(client.username))
        self._show_accounts(accounts, when, folders)
        if problem:
            self.say(problem)
        if sync and (when is None or time.time() - when > FOLLOWING_STALE):
            self._sync(auto=True)

    def _show_accounts(self, accounts, when, folders=None):
        self.panel.set_accounts(accounts, folders)
        self._show_news()
        self.panel.model.set_current(self.listing.name if self.listing else "")
        self.names.setStringList([a.username for a in self.panel.model.accounts])
        if when is None:
            self.panel.status.setText("Not synced yet. Press Sync to get the accounts "
                                      "you follow.")
        else:
            self.panel.status.setText(f"{plural(len(accounts), 'account')} · synced "
                                      f"{ago(when)}")
        self._recheck(always=False)

    def _sync_clicked(self):
        if self.follow_stop:
            self.follow_stop.set()
            self.panel.status.setText("Stopping…")
            self._update()
        else:
            self._sync()

    def _stop_sync(self):
        if self.follow_stop:
            self.follow_stop.set()
            self.follow_stop = None

    def _sync(self, auto=False):
        client = self.client
        if self.follow_stop or not client:
            return
        if self.follow_client is not client:
            self._following_for(client, sync=False)
        stop = self.follow_stop = threading.Event()
        login = client.loader.context._session     # a new login to the same account replaces it
        self.panel.status.setText("Getting the accounts you follow…")
        self._update()

        def progress(n):
            self.bridge(lambda: stop is self.follow_stop and not stop.is_set()
                        and self.panel.status.setText(f"Getting the accounts you follow… "
                                                      f"{n:,} so far"))

        def work():
            try:
                accounts, error = client.following(stop, progress), None
            except core.Cancelled:
                accounts, error = None, "stopped"
            except Exception as e:
                accounts, error = None, e
            self.bridge(lambda: self._synced(stop, client, login, accounts, error, auto))
        threading.Thread(target=work, daemon=True).start()

    def _synced(self, stop, client, login, accounts, error, auto):
        if stop is self.follow_stop:
            self.follow_stop = None
        when = None
        if accounts is not None and stop.is_set():
            accounts, error = None, "stopped"   # e.g. logged out while the last page came in
        if accounts is not None:
            # Saved here, on the window's thread, so a log out can't happen in between.
            when = time.time()
            _, earlier = core.load_following(self._following_path(client.username))
            try:
                core.save_following(self._following_path(client.username), accounts, when)
            except OSError as e:
                self.say(f"Couldn't save the list of accounts you follow: {e.strerror or e}")
        mine = (self.follow_client is not None
                and self.follow_client.username == client.username)
        if mine and accounts is not None:
            if self.panel.folders.follow_renames(earlier, accounts):
                self._save_folders()
            self._show_accounts(accounts, when)
        elif mine and error:
            before, _ = core.load_following(self._following_path(client.username))
            known = f" Showing the list from {ago(before)}." if before else ""
            if error == "stopped":
                self.panel.status.setText(f"Sync stopped.{known}")
            else:
                text = (str(error) if isinstance(error, core.InstaError)
                        else f"Unexpected problem: {type(error).__name__}: {error}")
                self.panel.status.setText(f"Couldn't sync: {text}{known}")
        self._update()
        if (isinstance(error, core.LoginNeeded) and client is self.client
                and client.loader.context._session is login):  # not a login renewed since
            self.client = None
            self._update()
            if auto:
                self.say(str(error))
            else:
                self.log_in(str(error))

    # ----- new posts -----
    def _show_news(self):
        news = {a.username: self.post_counts.new(a) for a in self.panel.model.accounts}
        self.panel.show_news({name: n for name, n in news.items() if n})

    def _news_changed(self):
        self._show_news()
        try:
            self.post_counts.save(self._posts_path(self.follow_client.username))
        except OSError as e:
            self.say(f"Couldn't save which posts are new: {e.strerror or e}")

    def _check_clicked(self, names):
        if self.news_stop:
            if names is None:               # the button, which says Stop now
                self.news_stop.set()
                self._update()
            return
        if not self.panel.can_check:
            return
        client = self.client
        if self.follow_client is not client:
            self._following_for(client, sync=False)
        accounts = [a for a in self.panel.model.accounts if names is None or a.username in names]
        if names is None:
            accounts = self.post_counts.due(accounts, time.time())
            if not accounts:
                self.panel.status.setText(self._news_text() + "Everyone was checked in the last "
                                          "hour. Right-click an account to check it again now.")
                return
        if accounts:
            self._check_posts(client, accounts)

    def _news_text(self):
        """Who has new posts, for the start of a message."""
        n = len(self.panel.model.news)
        return f"{plural(n, 'account')} {'has' if n == 1 else 'have'} new posts. " if n else ""

    def _check_posts(self, client, accounts):
        """Ask how many posts these accounts have, one after the other."""
        stop = self.news_stop = threading.Event()
        login = client.loader.context._session
        self.news_done = 0, len(accounts)
        reached, first = [], []
        self._update()

        def counted(account, count):
            if stop is not self.news_stop:
                return                      # logged out or another login meanwhile
            self.news_done = self.news_done[0] + 1, len(accounts)
            if count is not None:
                reached.append(account)
                if self.post_counts.checked(account, count, time.time()):
                    first.append(account)
                self._news_changed()
            self._update()

        def work():
            error, failed, in_a_row = None, 0, 0
            for i, account in enumerate(accounts):
                if stop.is_set() or (i and stop.wait(random.uniform(*core.CHECK_PAUSE))):
                    break
                count = None
                try:
                    count = client.post_count(account, stop)
                    in_a_row = 0
                except core.Cancelled:
                    break
                except Exception as e:
                    failed, in_a_row = failed + 1, in_a_row + 1
                    # One account may be gone. Several in a row means it's not about them.
                    if (isinstance(e, core.Refused) or in_a_row == 3
                            or len(accounts) == 1):
                        error = e
                        break
                else:
                    failed += count is None
                self.bridge(lambda a=account, n=count: counted(a, n))
            self.bridge(lambda: self._checked(stop, client, login, accounts, reached,
                                              len(first), failed, error))
        threading.Thread(target=work, daemon=True).start()

    def _checked(self, stop, client, login, accounts, reached, first, failed, error):
        """The check is over. reached: the accounts it got a number for."""
        if stop is not self.news_stop:
            return
        self.news_stop = None
        found = sum(a.username in self.panel.model.news for a in reached)
        summary = (f"Checked {plural(len(reached), 'account')}. "
                   + self._checked_text(len(reached), found, first, 0 if error else failed)
                   if reached else "")
        if error:
            text = (str(error) if isinstance(error, core.InstaError)
                    else f"Unexpected problem: {type(error).__name__}: {error}")
            text = f"Couldn't check{' any further' if reached else ''}: {text} {summary}".strip()
        elif len(accounts) == 1 and (reached or failed):
            a = accounts[0]
            n = self.panel.model.news.get(a.username, 0)
            text = (f"Instagram didn't say how many posts @{a.username} has." if failed else
                    f"First check of @{a.username}. Posts added from now on will show as new."
                    if first else f"@{a.username} has {plural(n, 'new post')}." if n else
                    f"@{a.username} has no new posts since you last opened it here.")
        else:
            text = summary or (f"{plural(failed, 'account')} couldn't be checked."
                               if failed else "")
            if stop.is_set():
                text = f"Stopped checking. {text}".strip()
        self.panel.status.setText(text)
        self._update()
        if (isinstance(error, core.LoginNeeded) and client is self.client
                and client.loader.context._session is login):  # not a login renewed since
            self.client = None              # no window about it: this may have run for a while
            self.say(str(error))
            self._update()

    @staticmethod
    def _checked_text(done, found, first, failed=0):
        if first == done:
            text = "This was the first check, so posts added from now on will show as new."
        else:
            text = (f"{found:,} {'has' if found == 1 else 'have'} new posts." if found
                    else "No new posts.")
            if first:
                text += f" {first:,} checked for the first time: their new posts show from now on."
        if failed:
            text += f" {failed:,} couldn't be checked."
        return text

    def _mark_seen(self, names):
        for a in self.panel.model.accounts:
            if a.username in names:
                self.post_counts.opened(a, None, time.time())
        self._news_changed()

    def _mark_opened(self):
        """Posts of the account that was opened are on screen, so they aren't new any more."""
        listing, self.unseen = self.unseen, None
        if (listing is None or self.follow_client is None
                or listing.client.username != self.follow_client.username):
            return
        for a in self.panel.model.accounts:
            if a.username == listing.name:
                self.post_counts.opened(a, listing.total, time.time())
                self._news_changed()

    def _stop_news(self):
        if self.news_stop:
            self.news_stop.set()
            self.news_stop = None

    def _follow_chosen(self, name):
        if self.load_stop and self.listing and self.listing.name == name:
            return
        if self.load_stop:
            self.say("Stop loading first (the button at the top), then pick an account.")
            return
        if self.download_stop:
            self.say(f"Wait for the download to finish (or stop it), then pick @{name}.")
            return
        if self.checking:
            self.say(f"Still checking the login. Pick @{name} again in a moment.")
            return
        if self.asking:
            return
        self.target.setText(name)
        self.load()

    def _completed(self, text):
        # Picking a suggestion opens it straight away, after the box has taken the text.
        QTimer.singleShot(0, lambda: self.target.text().strip() == text and self.load())

    def _show_following(self, on):
        self.panel.setVisible(on)
        self.settings.setValue("following", "true" if on else "false")
        self._hover(None)

    def _stop_renewals(self):
        """The login changes: video links being renewed with the old one stop."""
        self.renew_stop.set()
        self.renew_stop = threading.Event()
        self.renewing.clear()

    def _focus_following(self):
        if not self.follow_btn.isChecked():
            self.follow_btn.setChecked(True)
        self.panel.filter.setFocus()
        self.panel.filter.selectAll()

    # ----- loading posts -----
    def _load_clicked(self):
        if self.load_stop:
            self.load_stop.set()
            self.say("Stopping…")
            self._update()
        else:
            self.load()

    def load(self):
        if self.load_stop or self.download_stop or self.checking or self.asking:
            return
        try:
            target = core.parse_target(self.target.text())
        except core.InstaError as e:
            self.say(str(e))
            self.target.setFocus()
            return
        self.asking = True
        try:
            if not self.client and not self.log_in("Log in first. It's remembered for next time."):
                return
            if self.model.ticked and QMessageBox.question(
                    self, "Load something else?",
                    f"You have {plural(len(self.model.ticked), 'picture')} ticked. Loading "
                    "clears the list and those ticks.") != QMessageBox.Yes:
                return
        finally:
            self.asking = False
        if self.load_stop or self.download_stop or self.checking or not self.client:
            return
        self._hover(None)
        self.images.clear()
        self.thumbs.items.clear()
        self.failures.clear()
        self.listing = None
        self.unseen = None
        self.model.clear()
        self.panel.model.set_current("")
        self.view.last_check = None
        self._read(target)

    def load_more(self):
        if self._can_continue() and not self.load_stop and not self.checking:
            self._read(None)

    def _read(self, target):
        stop = self.load_stop = threading.Event()
        client, limit = self.client, self.amount.currentData()
        places = self._places()
        listing = self.listing
        self.settings.setValue("amount", self.amount.currentText())
        self.say("Opening the profile…" if target else "Loading more…")
        if self.target.hasFocus():
            self.view.setFocus()        # ready for Ctrl+A, arrows and Space
        self._update()

        def work():
            nonlocal listing
            error = None
            try:
                if target:
                    listing = client.open(target, stop)
                    folder = places(listing.name)
                    files = core.saved_files(folder)
                    whole = target[0] == "profile"      # not a single post
                    self.bridge(lambda: self._opened(listing, folder, files, whole))
                listing.read(limit, stop, lambda m: self.bridge(lambda: self._add(m)))
                try:
                    listing.client.save_login()          # Instagram renews the cookie as it goes
                except OSError:
                    pass
            except core.Cancelled:
                error = "stopped"
            except Exception as e:
                error = e
            self.bridge(lambda: self._read_done(error, client if target else listing.client))
        threading.Thread(target=work, daemon=True).start()

    def _opened(self, listing, folder, files, whole=False):
        self.listing, self.disk_folder = listing, folder
        self.unseen = listing if whole else None
        self.model.on_disk = files
        self.panel.model.set_current(listing.name)
        self._recheck(always=False)         # it may have been sorted into a folder meanwhile

    def _add(self, media):
        self.incoming += media
        if not self.incoming_timer.isActive():
            self.incoming_timer.start()

    def _show_incoming(self):
        media, self.incoming = self.incoming, []
        if not self.listing:
            return
        # Posts can land above what's on screen (oldest first). Keep the view where it is.
        bar = self.view.verticalScrollBar()
        top = self.view.indexAt(QPoint(PAD + TILE // 2, PAD + TILE // 2)) if bar.value() else None
        top = QPersistentModelIndex(top) if top is not None and top.isValid() else None
        y = self.view.visualRect(self.proxy.index(top.row(), 0)).y() if top else 0
        self.model.check_disk(self.model.add(media))
        if media:
            self._mark_opened()
        if top and top.isValid():
            self.view.doItemsLayout()
            moved = self.view.visualRect(self.proxy.index(top.row(), 0)).y() - y
            if moved:
                bar.setValue(bar.value() + moved)
        if self.load_stop and not self.load_stop.is_set():
            of = f" of {self.listing.total:,}" if self.listing.total else ""
            self.say(f"Loaded {self.listing.loaded:,}{of} posts…")

    def _read_done(self, error, client):
        self.load_stop = None
        self.incoming_timer.stop()
        self._show_incoming()
        listing = self.listing
        if not error:
            self._mark_opened()             # there may have been nothing to show
        if listing:
            text = f"{plural(listing.loaded, 'post')} loaded, {plural(len(self.model.rows), 'file')}."
            if listing.unreadable:
                text += f" {plural(listing.unreadable, 'post')} couldn't be read."
            if listing.missing:
                text += f" Instagram gave no link for {plural(listing.missing, 'file')}."
            if not listing.loaded and not error:
                text = "No posts to show. The profile is empty, or private and not followed."
            elif not listing.finished and listing.loaded:
                text += " There are older posts: press Load more."
            elif listing.total and listing.loaded < listing.total:
                text += f" Instagram counts {listing.total:,} but offered no more."
        else:
            text = ""
        if error == "stopped":
            text = f"Stopped. {text}".strip()
        elif error:
            problem = (str(error) if isinstance(error, core.InstaError)
                       else f"Unexpected problem: {type(error).__name__}: {error}")
            text = f"{problem} {text}".strip()
        self.say(text)
        self._update()
        if isinstance(error, core.LoginNeeded) and client is self.client:
            self.client = None
            self._update()
            self.log_in(str(error))

    # ----- pictures -----
    def _fetch(self, kind, cache, url, size):
        """Pixmap, an empty pixmap if it failed, or None while it loads."""
        if not url:
            return QPixmap()
        pixmap = cache.get(url)
        if pixmap is None:
            if time.monotonic() < self.failures.get((kind, url), (0, 0))[1]:
                return QPixmap()
            self.images.request(kind, url, size)
        return pixmap

    def _thumb(self, media):
        return self._fetch("thumb", self.thumbs, media.thumb_url,
                           round(TILE * self.devicePixelRatioF()))

    def _image_loaded(self, kind, url, image, moving=None):
        if image.isNull():
            tries = self.failures.get((kind, url), (0, 0))[0] + 1
            wait = min(10 * 2 ** tries, 600)        # 20 s, 40 s, ... then every 10 minutes
            self.failures[kind, url] = (tries, time.monotonic() + wait)
            QTimer.singleShot(wait * 1000 + 100, self.repaint_timer.start)
        else:
            self.failures.pop((kind, url), None)
            cache = {"thumb": self.thumbs, "avatar": self.avatars}.get(kind, self.previews)
            cache.put(url, QPixmap.fromImage(image))
            if moving:
                self.animations.put(url, moving)
        hover = self.hover
        if hover and self.preview.isVisible() and url in (
                hover.preview_url, hover.thumb_url, self.model.paths.get(hover.key)):
            self._show_preview()
        if not self.repaint_timer.isActive():
            self.repaint_timer.start()

    def _hover(self, media):
        if media == self.hover:
            return
        self.hover = media
        if media is None:
            self.hover_timer.stop()
            self.preview.dismiss()
        elif self.preview.isVisible():
            self._show_preview()        # already browsing previews: switch at once
        else:
            self.hover_timer.start()

    def _show_preview(self):
        media = self.hover
        row = self.model.row_of.get(media.key) if media else None
        if row is None:
            return
        index = self.proxy.mapFromSource(self.model.index(row))
        if not index.isValid():
            return self._hover(None)
        size = PREVIEW_MAX * 2
        # A copy that's already saved is shown from the disk, whatever kind of file it is.
        local = self.model.paths.get(media.key)
        if local and not os.path.isfile(local):
            local = None
        motion = None
        if media.is_video:
            pixmap = self._fetch("preview", self.previews, media.preview_url, size)
            url = (QUrl.fromLocalFile(local) if local
                   else QUrl(self.fresh_video.get(media.key, media.file_url)))
            motion = ("video", url)
        else:
            pixmap = self._fetch("preview", self.previews, local, size) if local else None
            source = local
            if not local or (pixmap is not None and pixmap.isNull()):
                # not saved, or saved in a kind Qt can't show (such as HEIC): use Instagram's
                pixmap = self._fetch("preview", self.previews, media.preview_url, size)
                source = media.preview_url
            moving = self.animations.get(source) if pixmap is not None else None
            if moving:
                motion = ("movie", source, moving)
        loading = pixmap is None
        if pixmap is None or pixmap.isNull():
            pixmap = self.thumbs.get(media.thumb_url)       # small version until it arrives
        rect = self.view.visualRect(index)
        corner = self.view.viewport().mapTo(self.preview.parentWidget(), rect.topLeft())
        self.preview.show_media(media, pixmap, QRect(corner, rect.size()), loading, motion)

    def _video_failed(self, media):
        """A video link stops working after a while. Ask Instagram for a new one, once."""
        client = self.client
        local = self.model.paths.get(media.key) if media else None
        if (media is None or not client or media.key in self.renewing
                or media.key in self.fresh_video or (local and os.path.isfile(local))):
            return
        self.renewing.add(media.key)
        stop = self.renew_stop

        def work():
            try:
                url = client.refresh(media, stop).file_url
            except Exception:
                url = None
            self.bridge(lambda: renewed(url))

        def renewed(url):
            if stop.is_set() or not url or url == media.file_url:
                return              # the preview already says it couldn't be played
            self.fresh_video[media.key] = url
            self.renewing.discard(media.key)
            if self.hover == media and self.preview.media == media:
                self._show_preview()
        threading.Thread(target=work, daemon=True).start()

    # ----- choosing -----
    def _order_changed(self):
        newest = self.order.currentData()
        self.proxy.set_order(newest)
        self.settings.setValue("order", "newest" if newest else "oldest")
        self.view.scrollToTop()

    def _filter_changed(self, *_):
        self._hover(None)
        self.proxy.set_filter(self.search.text(), self.kind.currentData())
        self._update()

    def _toggle_highlighted(self):
        self.view.toggle(self.view.highlighted_keys())

    def _tick_all(self):
        self.model.set_ticked(self.view.shown_keys(), True)

    def _highlighted_saved(self):
        return self.model.saved.intersection(self.view.highlighted_keys()) \
            if self.model.saved else set()

    def _untick_saved(self):
        self.model.set_ticked(self._highlighted_saved(), False)

    def _untick_all(self):
        self.model.set_ticked(set(self.model.ticked), False)

    def _focus_search(self):
        self.search.setFocus()
        self.search.selectAll()

    def _focus_target(self):
        self.target.setFocus()
        self.target.selectAll()

    def _show_help(self):
        box = QMessageBox(self)
        box.setWindowTitle("Shortcuts")
        box.setTextFormat(Qt.RichText)
        box.setText(SHORTCUTS)
        box.exec()

    def _context_menu(self, pos):
        index = self.view.indexAt(pos)
        if not index.isValid():
            return
        self._hover(None)
        media = index.data(MediaRole)
        keys = self.view.highlighted_keys()
        menu = QMenu(self)
        n = f" {len(keys):,} highlighted" if len(keys) > 1 else ""
        menu.addAction(f"Tick{n}", lambda: self.model.set_ticked(keys, True))
        menu.addAction(f"Untick{n}", lambda: self.model.set_ticked(keys, False))
        extra = len(self._highlighted_saved() & self.model.ticked)
        if extra and len(keys) > 1:
            menu.addAction(f"Untick {extra:,} saved", self._untick_saved)
        if media.count > 1:
            menu.addAction(f"Highlight the whole post ({media.count})", lambda: self.view.highlight(
                m.key for m in self.model.rows if m.shortcode == media.shortcode))
        menu.addSeparator()
        menu.addAction("Open on Instagram",
                       lambda: QDesktopServices.openUrl(QUrl(media.link)))
        menu.addAction("Copy link", lambda: QGuiApplication.clipboard().setText(media.link))
        menu.exec(self.view.viewport().mapToGlobal(pos))

    # ----- saving -----
    def _base(self):
        """The default folder."""
        return os.path.abspath(os.path.expanduser(
            str(self.settings.value("folder") or "").strip() or DEFAULT_OUT))

    def _is_on(self, setting):
        return str(self.settings.value(setting, "true")).lower() != "false"

    def _sorted_places(self):
        """{account: where it saves without asking}, for those sorted into a folder."""
        places = {}
        if self._is_on("save_by_folder"):
            base, own = self._base(), self._is_on("folder_per_account")
            # Accounts no longer followed keep an unseen place in their folder. Those ask.
            followed, folders = set(self.panel.usernames()), self.panel.folders
            for f in folders.walk():
                path = os.path.join(base, *map(core.disk_name, folders.path_to(f)))
                for name in f.accounts & followed:
                    places[name] = os.path.join(path, name) if own else path
        return places

    def _asked_places(self):
        """{account: the folder picked last time}, seen from the default folder."""
        try:
            places = json.loads(self.settings.value("asked") or "{}")
            return {k: v for k, v in places.items() if isinstance(v, str)}
        except (ValueError, TypeError, AttributeError):
            return {}

    def _places(self):
        """A function that gives an account's folder. It can be used in any thread."""
        base, asked, by_itself = self._base(), self._asked_places(), self._sorted_places()
        return lambda name: by_itself.get(name) or os.path.normpath(
            os.path.join(base, asked.get(name, name)))

    def _folder(self):
        return self._places()(self.listing.name) if self.listing else self._base()

    def _ask_where(self, suggested, count):
        """The folder picked in the "Save to" window, or None."""
        dialog = SaveDialog(self, self._base(), suggested,
                            f"Where should {plural(count, 'file')} from @{self.listing.name} go?")
        picked = dialog.folder() if dialog.exec() == QDialog.Accepted else None
        dialog.deleteLater()
        return picked

    def _remember_place(self, name, folder):
        """Suggested next time, and looked in to mark what's saved already."""
        asked = self._asked_places()
        asked.pop(name, None)
        if folder != os.path.join(self._base(), name):
            asked[name] = under(self._base(), folder)
        self.settings.setValue("asked", json.dumps(asked))

    def _recheck(self, always=True):
        """Mark what's saved already, if the folder for this account may have changed."""
        if self.download_stop:
            return                              # done when it finishes
        if self.listing and (always or self._folder() != self.disk_folder):
            self.disk_folder = self._folder()
            self.model.set_disk(core.saved_files(self.disk_folder))
        self._update()

    def _show_settings(self):
        if self.download_stop or self.asking:
            return
        self._hover(None)
        dialog = SettingsDialog(self, self._base(), self._is_on("save_by_folder"),
                                self._is_on("folder_per_account"))
        if dialog.exec() == QDialog.Accepted:
            self.settings.setValue("folder", dialog.folder())
            for name, box in (("save_by_folder", dialog.by_folder),
                              ("folder_per_account", dialog.per_account)):
                self.settings.setValue(name, "true" if box.isChecked() else "false")
            self._recheck()
        dialog.deleteLater()

    def _open_folder(self):
        folder = self._folder()
        while not os.path.isdir(folder):
            folder = os.path.dirname(folder)
        QDesktopServices.openUrl(QUrl.fromLocalFile(folder))

    def _download_key(self):
        if not self.download_stop:
            self._download_clicked()

    def _download_clicked(self):
        if self.download_stop:
            self.download_stop.set()
            self.say("Stopping the download…")
            self._update()
            return
        if not self.model.ticked or not self.listing or self.asking:
            return
        listing = self.listing
        if listing.name not in self._sorted_places():
            self._hover(None)
            self.asking = True
            try:
                folder = self._ask_where(self._folder(), len(self.model.ticked))
            finally:
                self.asking = False
            if folder is None or listing is not self.listing or self.download_stop:
                return
            self._remember_place(listing.name, folder)
        chosen = [m for m in self.model.rows if m.key in self.model.ticked]
        self._recheck()                     # files may have come or gone since loading
        folder = self.disk_folder
        already = [m for m in chosen if m.key in self.model.saved]
        todo = [m for m in chosen if m.key not in self.model.saved]
        todo.sort(key=lambda m: (-m.taken, m.index))
        self.model.set_ticked([m.key for m in already], False)
        if not todo:
            self.say(f"All {plural(len(already), 'file')} were already saved in {folder}.")
            return
        stop = self.download_stop = threading.Event()
        self.tally = {"total": len(todo), "done": 0, "failed": [], "already": len(already),
                      "folder": folder, "refused": None}
        self.bar.setRange(0, len(todo))
        self.bar.setValue(0)
        self.bar.show()
        self.say(f"Downloading {plural(len(todo), 'file')} into {folder}…")
        self._update()
        client, tally = self.client, self.tally
        names = {m.key: self.model.stem(m) for m in todo}
        posts = self.model.post_folders(todo, folder)
        new = [p for p in set(posts.values()) if not os.path.exists(p)]

        def one(m):
            if stop.is_set():
                return
            path = None
            try:
                path = core.download(m, posts.get(m.shortcode, folder), stop,
                                     (lambda x: client.refresh(x, stop)) if client else None,
                                     names[m.key])
                error = None
            except core.Cancelled:
                return
            except core.Refused as e:
                tally["refused"] = tally["refused"] or str(e)
                stop.set()              # the other files would only be refused as well
                return
            except Exception as e:
                error = str(e) or type(e).__name__
            self.bridge(lambda: self._one_done(m, error, path))

        def work():
            with ThreadPoolExecutor(DOWNLOAD_THREADS) as pool:
                list(pool.map(one, todo))
            for path in new:
                try:
                    os.rmdir(path)          # only goes if nothing could be saved in it
                except OSError:
                    pass
            self.bridge(self._download_done)
        self.download_thread = threading.Thread(target=work, daemon=True)
        self.download_thread.start()

    def _one_done(self, media, error, path=None):
        t = self.tally
        if error:
            t["failed"].append((media, error))
        else:
            t["done"] += 1
            self.model.saved_as(media, path)
            self.model.set_ticked([media.key], False)
        self.bar.setValue(t["done"] + len(t["failed"]))

    def _download_done(self):
        stopped = self.download_stop.is_set()
        self.download_stop = None
        self.bar.hide()
        t = self.tally
        text = f"{'Stopped' if stopped else 'Done'}. Saved {plural(t['done'], 'file')} in {t['folder']}."
        if t["already"]:
            text += f" {t['already']:,} already there."
        if t["failed"]:
            text += f" {len(t['failed']):,} failed and stay ticked."
        if t["refused"]:
            text = f"{t['refused']} {text} The rest stay ticked."
        self.say(text)
        self._recheck(always=False)         # sorted into another folder meanwhile
        if t["failed"] and not stopped:
            lines = [f"• {m.local_time:%Y-%m-%d %H:%M}: {e}" for m, e in t["failed"][:10]]
            if len(t["failed"]) > 10:
                lines.append(f"…and {len(t['failed']) - 10} more")
            QMessageBox.warning(self, "Some files failed",
                                "These stay ticked, so you can press Download again.\n\n"
                                + "\n".join(lines))

    # ----- closing -----
    def closeEvent(self, e):
        if self.download_stop and QMessageBox.question(
                self, "Download running", "Stop the download and quit? Finished files are kept."
                ) != QMessageBox.Yes:
            e.ignore()
            return
        self.settings.setValue("geometry", self.saveGeometry())
        self.settings.setValue("split", self.split.saveState())
        self.settings.sync()
        self.bridge.closed = True
        self.preview.dismiss()
        for stop in (self.checking, self.load_stop, self.download_stop, self.follow_stop,
                     self.renew_stop, self.news_stop):
            if stop:
                stop.set()
        self.images.close()
        if self.download_stop:
            self.download_thread.join(3)
            core.remove_unfinished()
        e.accept()


def hush_qt_video():
    """Called before the app starts, so Qt's video player doesn't introduce itself either."""
    if not os.environ.get("INSTA_GUI_VIDEO_LOG"):
        QLoggingCategory.setFilterRules("qt.multimedia.ffmpeg*=false")


def main():
    hush_qt_video()
    app = QApplication(sys.argv)
    app.setApplicationName("Instagram Downloader")
    app.setDesktopFileName("instagram-downloader")     # matches the launcher, for the Dock
    # The installed icon, or the copy next to this file if the launcher isn't installed.
    app.setWindowIcon(QIcon.fromTheme("instagram-downloader", QIcon(
        os.path.join(os.path.dirname(os.path.abspath(__file__)), "icon.svg"))))
    app.setStyle("Fusion")
    window = Window()
    if len(sys.argv) > 1:
        window.target.setText(sys.argv[1])
    window.show()
    code = app.exec()
    sys.stdout.flush()
    os._exit(code)              # don't wait for a request that's still in progress


if __name__ == "__main__":
    main()
