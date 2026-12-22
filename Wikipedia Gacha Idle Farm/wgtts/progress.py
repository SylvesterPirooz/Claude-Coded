"""One updating status line per long job, without flooding the terminal.

* On a terminal (TTY): the status line is redrawn in place with a carriage return
  ("\\r" + text padded with spaces). No ANSI escapes, so it works the same in Linux
  terminals, Windows Terminal and cmd.exe. Text is cut to the terminal width minus one
  column, counted in screen columns (CJK and emoji take two), so it never wraps (a wrapped
  line can't be redrawn with "\\r").
* Not a terminal (piped / redirected to a file): a plain line only when another 10% is
  reached (0%, 10%, ... 100%) and on finish().
* Normal log lines go through `log()` / `Console.log()`: the status line is cleared first
  and redrawn after, so a log line never gets glued onto a status line. Several jobs (an
  import in a worker thread and a Magic request) share one Console; the status line
  belongs to the most recent ProgressLine.
"""

from __future__ import annotations

import re
import shutil
import sys
import threading
import time
import unicodedata

__all__ = ["Console", "console", "log", "ProgressLine", "safe_name", "fmt_duration"]

_CTRL = re.compile(r"[\x00-\x1f\x7f-\x9f]")


def safe_name(s, limit: int = 32) -> str:
    """Printable, single-line name: control chars and BBCode brackets removed, spaces collapsed."""
    s = _CTRL.sub(" ", str(s or "")).replace("[", "").replace("]", "")
    s = " ".join(s.split())
    return s[:limit].strip()


def char_cols(ch: str) -> int:
    """Screen columns of one character: 2 for wide/fullwidth (CJK) and emoji (non-BMP),
    0 for combining marks, 1 otherwise."""
    if unicodedata.combining(ch):
        return 0
    if unicodedata.east_asian_width(ch) in ("W", "F") or ord(ch) > 0xFFFF:
        return 2
    return 1


def text_cols(s: str) -> int:
    return sum(char_cols(c) for c in s)


def cut_cols(s: str, width: int) -> str:
    """The longest prefix of `s` that fits in `width` screen columns."""
    n = 0
    for i, c in enumerate(s):
        n += char_cols(c)
        if n > width:
            return s[:i]
    return s


def fmt_duration(seconds: float) -> str:
    s = int(round(max(0.0, seconds)))
    if s < 60:
        return f"{s}s"
    m, s = divmod(s, 60)
    if m < 60:
        return f"{m}m{s:02d}s"
    h, m = divmod(m, 60)
    return f"{h}h{m:02d}m"


class Console:
    def __init__(self, stream=None, tty: bool | None = None):
        self._stream = stream
        self._tty = tty
        self._lock = threading.RLock()
        self._status = ""          # text currently shown on the status line
        self._shown = 0            # chars drawn on the status line (for padding)
        self.owner = None          # the ProgressLine that owns the status line
        self._muted = False        # set while shutting down: worker threads print nothing more

    @property
    def stream(self):
        return self._stream if self._stream is not None else sys.stdout

    @property
    def tty(self) -> bool:
        if self._tty is not None:
            return self._tty
        try:
            return bool(self.stream.isatty())
        except (AttributeError, ValueError):
            return False

    def _width(self) -> int:
        try:
            return max(20, shutil.get_terminal_size((100, 24)).columns - 1)
        except (OSError, ValueError):
            return 99

    def mute(self) -> None:
        """Drop all further output (shutting down: a worker thread still finishing must not
        print after the final "Stopped" line)."""
        with self._lock:
            self._muted = True

    def _write(self, s: str) -> None:
        if self._muted:
            return
        try:
            self.stream.write(s)
            self.stream.flush()
        except (OSError, ValueError, UnicodeError):
            pass

    def _draw(self, text: str) -> None:
        text = cut_cols(text, self._width())
        cols = text_cols(text)
        self._write("\r" + text + " " * max(0, self._shown - cols))
        self._shown = cols

    def _erase(self) -> None:
        if self._shown:
            self._write("\r" + " " * self._shown + "\r")
            self._shown = 0

    def log(self, msg: str) -> None:
        with self._lock:
            if self.tty:
                self._erase()
            self._write(f"{msg}\n")
            if self.tty and self._status:
                self._draw(self._status)

    def status(self, text: str) -> None:
        if not self.tty:
            return
        with self._lock:
            self._status = text
            self._draw(text)

    def clear_status(self) -> None:
        with self._lock:
            self._status = ""
            if self.tty:
                self._erase()


console = Console()


def log(msg: str) -> None:
    """print() replacement that never breaks the status line (thread-safe)."""
    console.log(str(msg))


class ProgressLine:
    def __init__(self, label: str, total: int, unit: str = "", console: Console | None = None,
                 min_interval: float = 0.25):
        self.label = label
        self.total = max(0, int(total or 0))
        self.unit = unit
        self.console = console if console is not None else globals()["console"]
        self.min_interval = min_interval
        self.done = 0
        self.extra = ""
        self._last = 0.0
        self._decile = -1
        self._finished = False
        self._printed = None       # last plain line printed (non-TTY)

    @property
    def fraction(self) -> float:
        return min(1.0, self.done / self.total) if self.total else 0.0

    def text(self) -> str:
        unit = f" {self.unit}" if self.unit else ""
        extra = f" ({self.extra})" if self.extra else ""
        return f"{self.label}: {self.done:,}/{self.total:,}{unit}{extra}"

    def update(self, done: int, extra: str = "", total: int | None = None) -> None:
        if self._finished:
            return
        if total is not None:
            self.total = max(0, int(total))
        self.done = int(done)
        self.extra = extra
        c = self.console
        last = self.total and self.done >= self.total
        if c.tty:
            now = time.monotonic()
            if last or now - self._last >= self.min_interval or c.owner is not self:
                self._last = now
                c.owner = self
                c.status(self.text())
        else:
            decile = int(10 * self.done // self.total) if self.total else 0
            if decile > self._decile:
                self._decile = decile
                self._printed = self.text()
                c.log(self._printed)

    def close(self) -> None:
        """Remove the status line without printing a final line (a summary line follows)."""
        if self._finished:
            return
        self._finished = True
        c = self.console
        with c._lock:
            if c.owner is self:
                c.clear_status()
                c.owner = None

    def finish(self, text: str | None = None) -> None:
        """Replace the status line with a final line (always printed, also when not a TTY)."""
        if self._finished:
            return
        self._finished = True
        c = self.console
        with c._lock:
            if c.owner is self or c.owner is None:
                c.clear_status()
                c.owner = None
            text = text if text is not None else self.text()
            if c.tty or text != self._printed:      # non-TTY: don't repeat the 100% line
                c.log(text)
