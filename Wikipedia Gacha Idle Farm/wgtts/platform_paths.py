"""Operating-system specific paths and helpers (Linux and Windows hosts).

Everything that differs between a Linux and a Windows host lives here, so the rest of the
package never hard-codes a '/' path, never imports fcntl/msvcrt unconditionally and never
assumes a POSIX-only signal:

    find_tts_cli()          the TTS 2.0 `tts` command-line tool (tts.exe on Windows)
    saved_objects_dir()     TTS's "Saved Objects" folder
    file_lock(path)         exclusive inter-process lock (fcntl / msvcrt / lock-dir fallback)
    chmod_private(path)     0600 / 0700 on POSIX, a no-op on Windows
    install_term_handler()  SIGTERM (+ SIGHUP on POSIX, SIGBREAK on Windows) if available
    configure_stdio()       never crash on characters the console can't encode
    cjk_fonts(), script_fallback_fonts(), system_font_dirs(), bundled_font_dir()

Path strings are built with `ntpath` when `windows` is true and `posixpath` otherwise, so
tests can simulate a Windows host on Linux by passing `windows=True` (or by monkeypatching
`is_windows`) together with `env` / `home` / `exists`.
"""
from __future__ import annotations

import glob
import ntpath
import os
import posixpath
import re
import shutil
import signal
import sys
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Callable, Iterable, Mapping

from . import PKG_DIR

TTS_DIR_NAME = "Tabletop Simulator"
ENV_TTS = "WGTTS_TTS"
ENV_SAVED_OBJECTS = "WGTTS_SAVED_OBJECTS"


# --------------------------------------------------------------------------- basics
def is_windows() -> bool:
    """True on a Windows host. Tests monkeypatch this."""
    return os.name == "nt"


def _win(windows: bool | None) -> bool:
    return is_windows() if windows is None else bool(windows)


def _pm(windows: bool):
    return ntpath if windows else posixpath


def _env(env: Mapping[str, str] | None) -> Mapping[str, str]:
    return os.environ if env is None else env


def _home(home: str | None, env: Mapping[str, str], windows: bool) -> str:
    if home:
        return home
    if windows:
        h = env.get("USERPROFILE")
        if h:
            return h
        if env.get("HOMEDRIVE") and env.get("HOMEPATH"):
            return env["HOMEDRIVE"] + env["HOMEPATH"]
    if not windows and env.get("HOME"):
        return env["HOME"]
    return str(Path.home())


def _dedupe(paths: Iterable[str], windows: bool) -> list[str]:
    out, seen = [], set()
    pm = _pm(windows)
    for p in paths:
        if not p:
            continue
        key = pm.normcase(pm.normpath(p))
        if key not in seen:
            seen.add(key)
            out.append(p)
    return out


def _read_text_file(path: str) -> str | None:
    try:
        with open(path, encoding="utf-8", errors="replace") as fh:
            return fh.read()
    except OSError:
        return None


# --------------------------------------------------------------------------- Steam / TTS CLI
def _steam_roots(env: Mapping[str, str], home: str, windows: bool) -> list[str]:
    pm = _pm(windows)
    if windows:
        roots = []
        reg = _registry_steam_path() if is_windows() else None
        if reg:
            roots.append(reg)
        for var in ("ProgramFiles(x86)", "ProgramFiles"):
            if env.get(var):
                roots.append(pm.join(env[var], "Steam"))
        roots.append(r"C:\Program Files (x86)\Steam")
        return _dedupe(roots, True)
    return [pm.join(home, ".steam", "steam"),
            pm.join(home, ".steam", "root"),
            pm.join(home, ".local", "share", "Steam"),
            pm.join(home, ".var", "app", "com.valvesoftware.Steam", ".local", "share", "Steam")]


def _registry_steam_path() -> str | None:  # pragma: no cover - real Windows only
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Software\Valve\Steam") as k:
            v, _ = winreg.QueryValueEx(k, "SteamPath")
        return str(v).replace("/", "\\") if v else None
    except Exception:
        return None


_VDF_PATH = re.compile(r'"path"\s+"((?:[^"\\]|\\.)*)"', re.IGNORECASE)


def parse_library_folders(text: str) -> list[str]:
    """Library paths from Steam's steamapps/libraryfolders.vdf (backslashes are escaped)."""
    out = []
    for m in _VDF_PATH.finditer(text or ""):
        out.append(re.sub(r"\\(.)", r"\1", m.group(1)))
    return out


def steam_library_dirs(env: Mapping[str, str] | None = None, home: str | None = None,
                       windows: bool | None = None,
                       read_text: Callable[[str], str | None] = _read_text_file) -> list[str]:
    """Default Steam root(s) + every library listed in steamapps/libraryfolders.vdf, deduped."""
    windows = _win(windows)
    env = _env(env)
    home = _home(home, env, windows)
    pm = _pm(windows)
    roots = _steam_roots(env, home, windows)
    libs = list(roots)
    for r in roots:
        txt = read_text(pm.join(r, "steamapps", "libraryfolders.vdf"))
        if txt:
            libs.extend(parse_library_folders(txt))
    return _dedupe(libs, windows)


def tts_cli_candidates(env: Mapping[str, str] | None = None, home: str | None = None,
                       windows: bool | None = None,
                       read_text: Callable[[str], str | None] = _read_text_file) -> list[str]:
    """Where the `tts` CLI may live, best first (not checked for existence).
    The WGTTS_TTS override is not part of this list (find_tts_cli checks it first)."""
    windows = _win(windows)
    env = _env(env)
    home = _home(home, env, windows)
    pm = _pm(windows)
    exe = "tts.exe" if windows else "tts"
    out = [pm.join(home, ".tts", exe)]
    for lib in steam_library_dirs(env, home, windows, read_text):
        out.append(pm.join(lib, "steamapps", "common", TTS_DIR_NAME, exe))
    return _dedupe(out, windows)


def _is_executable(p: str, windows: bool) -> bool:
    if not os.path.isfile(p):
        return False
    return True if windows else os.access(p, os.X_OK)


def find_tts_cli(env: Mapping[str, str] | None = None, *, home: str | None = None,
                 windows: bool | None = None, exists: Callable[[str], bool] | None = None,
                 which: Callable[[str], str | None] = shutil.which,
                 read_text: Callable[[str], str | None] = _read_text_file) -> Path:
    """The TTS CLI: $WGTTS_TTS (if it is a file) > known locations > PATH.
    Raises FileNotFoundError (ttscli turns it into TTSNotFound)."""
    windows = _win(windows)
    env = _env(env)
    override = env.get(ENV_TTS)
    is_file = exists or os.path.isfile
    if override and is_file(override):
        return Path(override)
    check = exists or (lambda p: _is_executable(p, windows))
    for c in tts_cli_candidates(env, home, windows, read_text):
        if check(c):
            return Path(c)
    for name in (("tts.exe", "tts") if windows else ("tts", "tts.exe")):
        w = which(name)
        if w:
            return Path(w)
    raise FileNotFoundError("tts CLI not found")


def tts_cli_help(windows: bool | None = None) -> str:
    """Human text naming the places find_tts_cli looks in (for error messages)."""
    if _win(windows):
        return (r"%USERPROFILE%\.tts\tts.exe, tts.exe in the Steam 'Tabletop Simulator' folder "
                r"(e.g. C:\Program Files (x86)\Steam\steamapps\common\Tabletop Simulator) and PATH; "
                "set WGTTS_TTS to the full path to override")
    return ("~/.tts/tts, the Steam 'Tabletop Simulator' folder (~/.steam/steam/steamapps/common/"
            "Tabletop Simulator, other Steam libraries, Flatpak Steam) and PATH; set WGTTS_TTS to "
            "the full path to override")


# --------------------------------------------------------------------------- Saved Objects
def _known_documents() -> str | None:  # pragma: no cover - real Windows only
    """Documents folder from SHGetKnownFolderPath(FOLDERID_Documents) (honours OneDrive and
    relocated Documents). None if unavailable."""
    try:
        import ctypes
        import uuid
        from ctypes import wintypes

        class GUID(ctypes.Structure):
            _fields_ = [("Data1", wintypes.DWORD), ("Data2", wintypes.WORD),
                        ("Data3", wintypes.WORD), ("Data4", ctypes.c_ubyte * 8)]

        u = uuid.UUID("{FDD39AD0-238F-46AF-ADB4-6C85480369C7}")
        g = GUID(u.fields[0], u.fields[1], u.fields[2],
                 (ctypes.c_ubyte * 8).from_buffer_copy(u.bytes[8:]))
        out = ctypes.c_wchar_p()
        shell32 = ctypes.windll.shell32
        if shell32.SHGetKnownFolderPath(ctypes.byref(g), 0, None, ctypes.byref(out)) != 0:
            return None
        try:
            return out.value
        finally:
            ctypes.windll.ole32.CoTaskMemFree(out)
    except Exception:
        return None


def _iter_strings(v, depth: int = 0):
    if depth > 6:
        return
    if isinstance(v, str):
        yield v
    elif isinstance(v, dict):
        for x in v.values():
            yield from _iter_strings(x, depth + 1)
    elif isinstance(v, (list, tuple)):
        for x in v:
            yield from _iter_strings(x, depth + 1)


def saves_dir_from_tts(tts, windows: bool | None = None) -> str | None:
    """Ask TTS (saves.list) and return its 'Saves' folder if the answer contains a path.
    TTS 2.0 currently reports file names only, so this usually returns None."""
    if tts is None:
        return None
    try:
        res = tts.call("saves.list", {"limit": 1}, 15)
    except Exception:
        return None
    for s in _iter_strings(res):
        m = _SAVES_RE.match(s)
        if m:
            return m.group(1)
    return None


# greedy: the last "Saves" component of an absolute-looking path, e.g. C:\...\Saves\x.json
_SAVES_RE = re.compile(r"^((?:[A-Za-z]:)?[\\/].*[\\/]Saves)(?:[\\/].*)?$")


def windows_documents_candidates(env: Mapping[str, str] | None = None, home: str | None = None) -> list[str]:
    """Documents folders to try on Windows, best first."""
    env = _env(env)
    home = _home(home, env, True)
    out = []
    kd = _known_documents()
    if kd:
        out.append(kd)
    out.append(ntpath.join(home, "Documents"))
    for var in ("OneDrive", "OneDriveConsumer", "OneDriveCommercial"):
        if env.get(var):
            out.append(ntpath.join(env[var], "Documents"))
    out.append(ntpath.join(home, "OneDrive", "Documents"))
    return _dedupe(out, True)


def saved_objects_dir(tts=None, env: Mapping[str, str] | None = None, home: str | None = None,
                      windows: bool | None = None, exists: Callable[[str], bool] = os.path.isdir) -> Path:
    """TTS's "Saved Objects" folder (not created here).

    $WGTTS_SAVED_OBJECTS > the path TTS reports via saves.list (if any) >
    Windows: <Documents>\\My Games\\Tabletop Simulator\\Saves\\Saved Objects, where Documents is
    the first of (known folder, %USERPROFILE%\\Documents, OneDrive Documents) that holds
    'My Games\\Tabletop Simulator', else the first candidate >
    Linux: ${XDG_DATA_HOME:-~/.local/share}/Tabletop Simulator/Saves/Saved Objects, or the
    Flatpak Steam sandbox's copy (~/.var/app/com.valvesoftware.Steam/{.local/share,data}/...)
    when only that one holds 'Tabletop Simulator/Saves'."""
    windows = _win(windows)
    env = _env(env)
    pm = _pm(windows)
    ov = env.get(ENV_SAVED_OBJECTS)
    if ov:
        return Path(ov)
    saves = saves_dir_from_tts(tts, windows)
    if saves:
        return Path(pm.join(saves, "Saved Objects"))
    if windows:
        docs = windows_documents_candidates(env, home)
        pick = next((d for d in docs if exists(ntpath.join(d, "My Games", TTS_DIR_NAME))), docs[0])
        return Path(ntpath.join(pick, "My Games", TTS_DIR_NAME, "Saves", "Saved Objects"))
    h = _home(home, env, False)
    data = env.get("XDG_DATA_HOME") or posixpath.join(h, ".local", "share")
    flat = posixpath.join(h, ".var", "app", "com.valvesoftware.Steam")
    for d in (data, posixpath.join(flat, ".local", "share"), posixpath.join(flat, "data")):
        if exists(posixpath.join(d, TTS_DIR_NAME, "Saves")):
            return Path(posixpath.join(d, TTS_DIR_NAME, "Saves", "Saved Objects"))
    return Path(posixpath.join(data, TTS_DIR_NAME, "Saves", "Saved Objects"))


# --------------------------------------------------------------------------- locking
class LockTimeout(TimeoutError):
    pass


def _lock_path(path) -> str:
    p = os.fspath(path)
    return p + ".lock"


@contextmanager
def file_lock(path, timeout: float | None = None, poll: float = 0.05):
    """Exclusive inter-process lock held while the block runs. The lock file is `path`.lock
    (its parent folder is created). timeout=None waits forever; else LockTimeout.

    POSIX: fcntl.flock. Windows: msvcrt.locking(LK_NBLCK) on byte 0, retried every 50 ms.
    Neither available: an atomic lock *directory* (`path`.lock.d), stale after 10 minutes."""
    lp = _lock_path(path)
    os.makedirs(os.path.dirname(os.path.abspath(lp)), exist_ok=True)
    deadline = None if timeout is None else time.monotonic() + timeout
    if is_windows():
        try:
            import msvcrt
        except ImportError:
            msvcrt = None
        if msvcrt is not None:
            with open(lp, "a+b") as fh:
                while True:
                    fh.seek(0)
                    try:
                        msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
                        break
                    except OSError:
                        if deadline is not None and time.monotonic() >= deadline:
                            raise LockTimeout(f"could not lock {lp} within {timeout}s") from None
                        time.sleep(poll)
                try:
                    yield
                finally:
                    fh.seek(0)
                    try:
                        msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
                    except OSError:
                        pass
            return
    else:
        try:
            import fcntl
        except ImportError:
            fcntl = None
        if fcntl is not None:
            with open(lp, "a+b") as fh:
                if deadline is None:
                    fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
                else:
                    while True:
                        try:
                            fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                            break
                        except OSError:
                            if time.monotonic() >= deadline:
                                raise LockTimeout(f"could not lock {lp} within {timeout}s") from None
                            time.sleep(poll)
                try:
                    yield
                finally:
                    fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
            return
    with _dir_lock(lp + ".d", deadline, timeout, poll):
        yield


STALE_LOCK_SECONDS = 600.0


@contextmanager
def _dir_lock(d: str, deadline, timeout, poll: float):
    while True:
        try:
            os.mkdir(d)
            break
        except FileExistsError:
            try:
                if time.time() - os.path.getmtime(d) > STALE_LOCK_SECONDS:
                    os.rmdir(d)
                    continue
            except OSError:
                pass
            if deadline is not None and time.monotonic() >= deadline:
                raise LockTimeout(f"could not lock {d} within {timeout}s") from None
            time.sleep(poll)
    try:
        yield
    finally:
        try:
            os.rmdir(d)
        except OSError:
            pass


# --------------------------------------------------------------------------- permissions
def replace_with_retry(src, dst, attempts: int = 10, windows: bool | None = None, sleep=time.sleep) -> None:
    """os.replace(), retried on Windows when it fails with PermissionError ("Access is denied":
    another handle on `dst`, e.g. a reader in another process, an antivirus scan, the search
    indexer or OneDrive sync). POSIX: a single os.replace."""
    if not _win(windows):
        os.replace(src, dst)
        return
    delay = 0.05
    for i in range(attempts):
        try:
            os.replace(src, dst)
            return
        except PermissionError:
            if i == attempts - 1:
                raise
            sleep(delay)
            delay = min(0.2, delay * 1.5)


def chmod_private(path, directory: bool = False) -> None:
    """Owner-only permissions (0700 for folders, 0600 for files) on POSIX. No-op on Windows:
    there a file is as private as the folder it is in (inside your user profile, only you and
    administrators can read it; elsewhere, e.g. D:\\Games, other local accounts may). Never raises."""
    if is_windows():
        return
    try:
        os.chmod(path, 0o700 if directory else 0o600)
    except OSError:
        pass


def private_mkdir(path) -> Path:
    """mkdir -p, then owner-only permissions on the folder itself."""
    p = Path(path)
    p.mkdir(parents=True, exist_ok=True)
    chmod_private(p, directory=True)
    return p


# --------------------------------------------------------------------------- signals / console
def install_term_handler(handler) -> list[str]:
    """Route "terminate" signals to handler(signum, frame): SIGTERM everywhere, SIGHUP on POSIX
    (terminal closed), SIGBREAK on Windows (Ctrl+Break / console closed). Missing signals and
    calls from a non-main thread are skipped silently. Returns the names installed."""
    done = []
    for name in ("SIGTERM", "SIGHUP", "SIGBREAK"):
        sig = getattr(signal, name, None)
        if sig is None:
            continue
        try:
            signal.signal(sig, handler)
            done.append(name)
        except (ValueError, OSError, RuntimeError):
            pass
    return done


def configure_stdio() -> None:
    """Never crash printing a card name the console can't encode (Windows code pages):
    unencodable characters become '?'. No-op where reconfigure is unsupported."""
    for s in (sys.stdout, sys.stderr):
        try:
            s.reconfigure(errors="replace")
        except (AttributeError, ValueError, OSError):
            pass


# --------------------------------------------------------------------------- fonts
def bundled_font_dir() -> Path:
    """The DejaVu fonts shipped with the package (identical renders on every OS)."""
    return PKG_DIR / "fonts"


def system_font_dirs(windows: bool | None = None, env: Mapping[str, str] | None = None,
                     home: str | None = None) -> list[str]:
    windows = _win(windows)
    env = _env(env)
    if windows:
        windir = env.get("WINDIR") or env.get("SystemRoot") or r"C:\Windows"
        out = [ntpath.join(windir, "Fonts")]
        if env.get("LOCALAPPDATA"):
            out.append(ntpath.join(env["LOCALAPPDATA"], "Microsoft", "Windows", "Fonts"))
        return _dedupe(out, True)
    h = _home(home, env, False)
    out = ["/usr/share/fonts", "/usr/local/share/fonts"]
    if env.get("XDG_DATA_HOME"):
        out.append(posixpath.join(env["XDG_DATA_HOME"], "fonts"))
    out += [posixpath.join(h, ".local", "share", "fonts"), posixpath.join(h, ".fonts")]
    return _dedupe(out, False)


# Linux: Noto Sans CJK collections; index = JP, KR, SC face inside the .ttc (as before).
LINUX_CJK = {False: ("/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
                     "/usr/share/fonts/noto-cjk/NotoSansCJK-Regular.ttc",          # Arch
                     "/usr/share/fonts/google-noto-cjk/NotoSansCJK-Regular.ttc"),  # Fedora
             True: ("/usr/share/fonts/opentype/noto/NotoSansCJK-Bold.ttc",
                    "/usr/share/fonts/noto-cjk/NotoSansCJK-Bold.ttc",
                    "/usr/share/fonts/google-noto-cjk/NotoSansCJK-Bold.ttc")}
CJK_INDEX = {"jp": 0, "ja": 0, "ko": 1, "kr": 1, "zh": 2}

# Windows: per language, (bold file, regular file) pairs, best first; index 0 in each.
WINDOWS_CJK = {
    "jp": [("YuGothB.ttc", "YuGothM.ttc"), ("meiryob.ttc", "meiryo.ttc"), ("msgothic.ttc", "msgothic.ttc")],
    "zh": [("msyhbd.ttc", "msyh.ttc"), ("simsun.ttc", "simsun.ttc")],
    "ko": [("malgunbd.ttf", "malgun.ttf")],
}
_LANG_ALIAS = {"ja": "jp", "kr": "ko"}


def cjk_fonts(lang: str, bold: bool, windows: bool | None = None,
              exists: Callable[[str], bool] = os.path.exists,
              env: Mapping[str, str] | None = None) -> list[tuple[str, int]]:
    """CJK fallback font(s) (path, face index) that exist, best first.
    Linux: the first Noto Sans CJK collection found, with the language's face index
    (exactly today's behaviour). Windows: the language's fonts first, then the other CJK
    languages' fonts (so mixed text still finds glyphs)."""
    windows = _win(windows)
    lang = (lang or "").lower()
    if not windows:
        for p in LINUX_CJK[bool(bold)]:
            if exists(p):
                return [(p, CJK_INDEX.get(lang, 0))]
        return []
    key = _LANG_ALIAS.get(lang, lang)
    order = [key] if key in WINDOWS_CJK else []
    order += [k for k in ("jp", "zh", "ko") if k not in order]
    out: list[tuple[str, int]] = []
    seen = set()
    dirs = system_font_dirs(True, env)
    for k in order:
        for b, r in WINDOWS_CJK[k]:
            for fname in ((b, r) if bold else (r,)):
                for d in dirs:
                    p = ntpath.join(d, fname)
                    if p.lower() not in seen and exists(p):
                        seen.add(p.lower())
                        out.append((p, 0))
                        break
                else:
                    continue
                break
    return out


_LINUX_FALLBACK_PATTERNS = ("/usr/share/fonts/truetype/noto/NotoSans-%s.ttf",
                            "/usr/share/fonts/truetype/noto/NotoNaskhArabic-%s.ttf",
                            "/usr/share/fonts/truetype/noto/NotoSans*-%s.ttf",
                            "/usr/share/fonts/truetype/noto/NotoSerif*-%s.ttf",
                            # other distros' Noto folders (after Debian's, so Debian output is unchanged)
                            "/usr/share/fonts/noto/NotoSans*-%s.ttf",
                            "/usr/share/fonts/google-noto/NotoSans*-%s.ttf")

# Windows last-resort script fonts: (bold, regular) file names.
_WINDOWS_FALLBACK = (("segoeuib.ttf", "segoeui.ttf"),       # Latin/Greek/Cyrillic/Arabic/Hebrew/Georgian...
                     ("NirmalaB.ttf", "Nirmala.ttf"),       # Indic scripts (Windows 10)
                     ("Nirmala.ttc", "Nirmala.ttc"),        # Indic scripts (Windows 11)
                     ("leelauib.ttf", "leelawui.ttf"),      # Thai, Lao, Khmer
                     ("ebrimabd.ttf", "ebrima.ttf"),        # Ethiopic, N'Ko, ...
                     ("seguisym.ttf", "seguisym.ttf"),      # symbols
                     ("tahomabd.ttf", "tahoma.ttf"),
                     ("arialbd.ttf", "arial.ttf"))


def script_fallback_fonts(bold: bool, windows: bool | None = None,
                          exists: Callable[[str], bool] = os.path.exists,
                          env: Mapping[str, str] | None = None) -> list[tuple[str, int]]:
    """Last-resort fonts for scripts DejaVu/CJK don't cover (path, index), best first.
    Linux: installed Noto Sans/Serif script fonts (same order as before); Windows: the
    system UI fonts that cover the most scripts."""
    windows = _win(windows)
    out: list[tuple[str, int]] = []
    seen = set()
    if not windows:
        for pat in _LINUX_FALLBACK_PATTERNS:
            for f in sorted(glob.glob(pat % ("Bold" if bold else "Regular"))) + sorted(glob.glob(pat % "Regular")):
                if f not in seen and "Mono" not in f and "Emoji" not in f:
                    seen.add(f)
                    out.append((f, 0))
        return out
    dirs = system_font_dirs(True, env)
    for b, r in _WINDOWS_FALLBACK:
        for fname in ((b, r) if bold else (r,)):
            for d in dirs:
                p = ntpath.join(d, fname)
                if p.lower() not in seen and exists(p):
                    seen.add(p.lower())
                    out.append((p, 0))
                    break
    return out
