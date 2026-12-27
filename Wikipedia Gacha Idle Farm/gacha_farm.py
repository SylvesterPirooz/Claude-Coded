#!/usr/bin/env python3
"""Wikipedia Gacha idle farm.

Open a pack on wikigacha.com, skip to the results, save a picture of each card as
AVIF in Open-Pack-Screenshots/Temp/, click "BACK TO PACKS" and repeat.
gacha_gui.py is the window around this script: it shows the cards and lets you star them.

Pacing: the site refills one pack every 60 seconds and stores up to 10, so 60 packs an
hour is the most there is. Stored packs are opened INTERVAL seconds apart (default 30);
after that the farm waits for the site's own "Next pack in" countdown. If the site answers
"too many requests" (or refuses us), the farm backs off for longer each time, and stops
after 5 refusals in a row.

The browser profile is kept in .browser-profile/ so your collection and
daily pack count persist between runs (the site stores them in the browser).

Your account lives in the site's browser storage, so "logging in" means
importing your encrypted .wgbak backup (Collection > LOCAL BACKUP > Import)
into the script's browser profile, and "exporting" writes a fresh .wgbak you
can import on the real site to see everything the farm pulled. Imports merge:
missing cards are added and the higher copy count is kept.

Automatic sync: on start the farm logs in with the newest .wgbak in Exports/
(skipped if this browser already has it), and when it stops (Ctrl+C, kill,
closing the terminal, or --count reached) it exports a new .wgbak there.
On Windows only Ctrl+C (or Ctrl+Break) and --count export: closing the console
window gives a program only about 5 seconds, too little for the site's export,
and Task Manager / taskkill /F end it without any signal. The cards are still
kept in the farm's browser profile, so nothing is lost; they're exported on the
next clean stop.
The newest 10 exports are kept.

The passphrase is read from .encryption/passphrase. If that file doesn't
exist you're asked once and it's saved there (plain text, chmod 600 on Linux;
on Windows it relies on your user profile's permissions).
$WIKIGACHA_PASSPHRASE overrides it.

Usage (Linux):
    .venv/bin/python gacha_farm.py                    # log in, farm forever, export on stop
    .venv/bin/python gacha_farm.py --headed           # watch it in a window
    .venv/bin/python gacha_farm.py --count 5          # stop after 5 packs
    .venv/bin/python gacha_farm.py --no-login --no-export
    .venv/bin/python gacha_farm.py login [FILE.wgbak] # import only
    .venv/bin/python gacha_farm.py export             # export only

Usage (Windows, cmd or PowerShell, in the project folder):
    .venv\\Scripts\\python.exe gacha_farm.py            # same commands and flags as above
    .venv\\Scripts\\python.exe gacha_farm.py --headed
"""

import argparse
import getpass
import io
import os
import re
import signal
import sys
import threading
import time
from datetime import datetime
from pathlib import Path
from urllib.parse import urlparse

from PIL import Image
from playwright.sync_api import TimeoutError as PWTimeout
from playwright.sync_api import sync_playwright

import card_store
from card_store import RARITY_ORDER
from wgtts import platform_paths

URL = "https://wikigacha.com/?lang=EN"
HERE = Path(__file__).resolve().parent
PROFILE_DIR = HERE / ".browser-profile"
EXPORT_DIR = HERE / "Exports"
PASSPHRASE_FILE = HERE / ".encryption" / "passphrase"
SYNC_MARKER = PROFILE_DIR / "wgfarm-last-synced.txt"
FARM_LOCK = HERE / ".farm"  # .farm.lock: one farm at a time, they share a browser profile
STOP = threading.Event()    # set by Ctrl+C / kill while farming
BLOCK_STATUSES = (403, 429, 503)
MAX_BLOCKS = 5


def log(msg: str) -> None:
    try:
        print(f"[{datetime.now():%H:%M:%S}] {msg}", flush=True)
    except OSError:
        pass  # the terminal or GUI reading this is gone; still finish the export


def dismiss_popups(page) -> None:
    """Close the update notice / campaign modals if they are showing.

    Ticks their "don't show again" boxes first so they stay away.
    """
    for name in ("OK", "Got it"):
        btn = page.get_by_role("button", name=name, exact=True)
        try:
            if btn.count() and btn.first.is_visible():
                for box in page.locator("input[type=checkbox]:visible").all():
                    if not box.is_checked():
                        box.check(timeout=2000)
                btn.first.click(timeout=2000)
                page.wait_for_timeout(500)
        except PWTimeout:
            pass


def load_site(page) -> None:
    """Open the site and clear the popups, which appear a moment after load."""
    page.goto(URL, wait_until="domcontentloaded")
    page.wait_for_selector("#gacha-pack-container", timeout=30000)
    page.wait_for_timeout(4000)
    dismiss_popups(page)
    dismiss_popups(page)  # the campaign modal can show up right after the notice


def packs_left(page) -> int | None:
    m = re.search(r"DAILY PACKS:\s*(\d+)\s*/", page.inner_text("body"))
    return int(m.group(1)) if m else None


def refill_seconds(page) -> int | None:
    """Seconds on the site's "Next pack in: m:ss" countdown (None when packs are full)."""
    m = re.search(r"Next pack in:\s*(\d+):(\d\d)", page.inner_text("body"))
    return int(m.group(1)) * 60 + int(m.group(2)) if m else None


def next_wait(left: int | None, refill: int | None, interval: float) -> float:
    """Seconds between the last pack and the next: INTERVAL while packs are stored,
    else until the site hands out a new one."""
    if left == 0:
        return max(5, (refill if refill is not None else 60) + 2)
    return interval


class SiteWatch:
    """Notices when the site refuses us, so the farm slows down instead of hammering it."""

    def __init__(self, page):
        self.refused: tuple[int, float] | None = None  # (status, Retry-After seconds)
        self.streak = 0
        page.on("response", self._on_response)

    def _on_response(self, response) -> None:
        if response.status not in BLOCK_STATUSES:
            return
        url = urlparse(response.url)
        if url.netloc != urlparse(URL).netloc:
            return
        if not (url.path.startswith("/api/") or response.request.resource_type == "document"):
            return
        after = response.headers.get("retry-after", "")
        self.refused = (response.status, float(after) if after.isdigit() else 0)

    def cooldown(self) -> float:
        """Take the current refusal; seconds to stay away (2 min, doubling, up to 1 h)."""
        status, after = self.refused
        self.refused = None
        self.streak += 1
        wait = max(after, min(3600, 120 * 2 ** (self.streak - 1)))
        log(f"The site refused a request (HTTP {status}). Backing off for {wait / 60:.0f} min.")
        return wait


# The five cards on the results screen: rarity from the label, position on the page, title.
_FIND_CARDS = """() => [...document.querySelectorAll('button[aria-label*="Select a card"]')].map(b => {
    const r = b.getBoundingClientRect(), t = b.parentElement.querySelector('.truncate');
    return {label: b.getAttribute('aria-label'), title: t ? t.textContent.trim() : '',
            x: r.x + scrollX, y: r.y + scrollY, w: r.width, h: r.height};
})"""
# Toasts ("trophy unlocked") and the bottom bar float over the page and can cover a card.
_HIDE_FLOATING = """() => { for (const e of document.querySelectorAll('body *')) {
    if (getComputedStyle(e).position === 'fixed' && !e.querySelector('button[aria-label*="Select a card"]')
        && e.style.visibility !== 'hidden') { e.dataset.wgfarmHid = '1'; e.style.visibility = 'hidden'; } } }"""
_SHOW_FLOATING = """() => { for (const e of document.querySelectorAll('[data-wgfarm-hid]')) {
    e.style.visibility = ''; delete e.dataset.wgfarmHid; } }"""


def save_cards(page, quality: int) -> list[str]:
    """Save each card on the results screen as its own picture; returns their rarities."""
    found = page.evaluate(_FIND_CARDS)
    if not found:
        raise RuntimeError("no cards found on the results screen (did the site change?)")
    page.evaluate(_HIDE_FLOATING)
    try:
        shot = Image.open(io.BytesIO(page.screenshot(full_page=True))).convert("RGB")
    finally:
        page.evaluate(_SHOW_FLOATING)
    scale = page.evaluate("devicePixelRatio")
    now, rarities, margin = datetime.now(), [], 4
    for i, c in enumerate(found, 1):
        m = re.search(r"·\s*([A-Z]+)\s*$", c["label"])
        rarity = m.group(1) if m else "unknown"
        box = (max(0, c["x"] - margin), max(0, c["y"] - margin),
               c["x"] + c["w"] + margin, c["y"] + c["h"] + margin)
        card_store.save(shot.crop(tuple(round(v * scale) for v in box)),
                        card_store.file_name(now, i, rarity, c["title"]), quality)
        rarities.append(rarity)
    return rarities


def wait_for_images(page) -> None:
    # The site never goes "network idle" because of ads/analytics, so check images directly.
    try:
        page.wait_for_function("[...document.images].every(i => i.complete)", timeout=10000)
    except PWTimeout:
        pass  # take the shot anyway rather than waste the pack


def open_one_pack(page, quality: int) -> bool:
    """Open a pack and save its cards. False if there was no pack to open."""
    dismiss_popups(page)
    page.wait_for_selector("#gacha-pack-container", timeout=20000)
    if packs_left(page) == 0:
        return False

    try:
        page.click("#gacha-pack-container", timeout=5000)
    except PWTimeout:  # a late popup is covering the pack
        dismiss_popups(page)
        page.click("#gacha-pack-container", timeout=5000)

    # Skip the opening animation (it isn't always offered, so don't insist).
    skip = page.get_by_role("button", name="Skip to results")
    try:
        skip.wait_for(state="visible", timeout=15000)
        skip.click()
    except PWTimeout:
        pass

    back = page.get_by_role("button", name="BACK TO PACKS")
    back.wait_for(state="visible", timeout=30000)
    wait_for_images(page)
    page.wait_for_timeout(2000)  # reveal effects settle, and missing art is looked up late
    wait_for_images(page)

    rarities = save_cards(page, quality)
    back.click()
    page.wait_for_selector("#gacha-pack-container", timeout=20000)
    log(f"Pulled {', '.join(rarities)} ({packs_left(page)} packs left)")
    return True


# ---------------------------------------------------------------------------
# Account backup: "login" (import) and export via the site's LOCAL BACKUP panel
# ---------------------------------------------------------------------------

class BackupDialogs:
    """Answers the site's prompt()/confirm()/alert() dialogs during backup flows.

    Prompts get the passphrase, confirms are accepted, and alert texts are
    recorded so we can tell success from a wrong passphrase.
    """

    def __init__(self, page, passphrase: str):
        self.passphrase = passphrase
        self.alerts: list[str] = []
        page.on("dialog", self._handle)

    def _handle(self, dialog) -> None:
        try:
            if dialog.type == "prompt":
                dialog.accept(self.passphrase)
            else:
                if dialog.type == "alert":
                    self.alerts.append(dialog.message)
                dialog.accept()
        except Exception:
            pass  # page navigated/closed while the dialog was up

    def wait_for_alert(self, page, timeout_s: float = 120) -> str:
        """Block until the site shows its result alert (encryption is slow)."""
        deadline = time.monotonic() + timeout_s
        while not self.alerts and time.monotonic() < deadline:
            page.wait_for_timeout(250)
        if not self.alerts:
            raise RuntimeError("The site never reported a result for the backup step.")
        return self.alerts.pop(0)


def get_passphrase() -> str:
    """Backup passphrase, in order of preference:

    1. $WIKIGACHA_PASSPHRASE
    2. .encryption/passphrase (saved in plain text, readable only by you)
    3. asked for once, then saved to .encryption/passphrase for next time
    """
    pw = os.environ.get("WIKIGACHA_PASSPHRASE")
    if pw:
        return pw
    if PASSPHRASE_FILE.is_file():
        pw = PASSPHRASE_FILE.read_text(encoding="utf-8").strip()
        if pw:
            return pw
    if not sys.stdin.isatty():
        sys.exit(f"No passphrase saved. Put it in {PASSPHRASE_FILE} or set WIKIGACHA_PASSPHRASE.")
    pw = getpass.getpass("Backup passphrase (saved to .encryption/ for next time): ")
    if getpass.getpass("Repeat passphrase: ") != pw:
        sys.exit("Passphrases didn't match.")
    if len(pw) < 8:
        sys.exit("The site requires a passphrase of at least 8 characters.")
    save_passphrase(pw)
    log(f"Saved passphrase to {PASSPHRASE_FILE.relative_to(HERE)}")
    return pw


def save_passphrase(pw: str) -> None:
    platform_paths.private_mkdir(PASSPHRASE_FILE.parent)       # 0700 on Linux; Windows: user-profile ACLs
    PASSPHRASE_FILE.touch(exist_ok=True)
    platform_paths.chmod_private(PASSPHRASE_FILE)               # owner-only before the secret is written
    PASSPHRASE_FILE.write_text(pw + "\n", encoding="utf-8")
    platform_paths.chmod_private(PASSPHRASE_FILE)


def newest_backup(folder: Path) -> Path | None:
    backups = sorted(folder.glob("*.wgbak"), key=lambda f: f.stat().st_mtime)
    return backups[-1] if backups else None


def last_synced() -> str:
    """Name of the backup this browser profile last imported or exported.

    Kept inside the profile so deleting the profile also forgets it.
    """
    try:
        return SYNC_MARKER.read_text(encoding="utf-8").strip()
    except (OSError, UnicodeDecodeError):
        return ""


def mark_synced(backup: Path) -> None:
    SYNC_MARKER.write_text(backup.name + "\n", encoding="utf-8")


def prune_exports(folder: Path, keep: int) -> None:
    if keep <= 0:
        return
    backups = sorted(folder.glob("wikigacha_backup_*.wgbak"), key=lambda f: f.stat().st_mtime)
    for old in backups[:-keep]:
        old.unlink()


def open_collection(page) -> None:
    page.get_by_role("button", name="Collection", exact=True).click()
    page.get_by_role("button", name="Import", exact=True).wait_for(timeout=20000)
    page.wait_for_timeout(1000)


def collection_summary(page) -> str:
    m = re.search(r"Unique Cards:\s*([\d,]+).*?Total Pulls:\s*([\d,]+)", page.inner_text("body"), re.S)
    return f"{m.group(1)} unique cards, {m.group(2)} total pulls" if m else "unknown collection size"


def import_backup(page, backup: Path, passphrase: str) -> None:
    """Log in by importing a .wgbak into this browser profile (merges, never deletes)."""
    dialogs = BackupDialogs(page, passphrase)
    open_collection(page)
    log(f"Logging in with {backup.name} (before: {collection_summary(page)})")
    page.set_input_files("input[type=file]", str(backup))
    result = dialogs.wait_for_alert(page)
    if "completed" not in result.lower():
        raise RuntimeError(f"Import of {backup.name} failed — site said: {result.splitlines()[0]}")
    mark_synced(backup)
    page.wait_for_timeout(3000)  # the site reloads itself after importing
    load_site(page)
    open_collection(page)
    log(f"Logged in: {collection_summary(page)}")
    page.get_by_role("button", name="Gacha", exact=True).click()
    page.wait_for_selector("#gacha-pack-container", timeout=20000)


def export_backup(page, passphrase: str, out_dir: Path, keep: int = 0) -> Path:
    """Export the profile's collection as an encrypted .wgbak (importable on the real site)."""
    out_dir.mkdir(parents=True, exist_ok=True)
    dialogs = BackupDialogs(page, passphrase)
    open_collection(page)
    with page.expect_download(timeout=180000) as dl:
        page.get_by_role("button", name="Export", exact=True).click()
    path = out_dir / dl.value.suggested_filename
    dl.value.save_as(path)
    result = dialogs.wait_for_alert(page)
    if "saved" not in result.lower():
        path.unlink(missing_ok=True)
        raise RuntimeError(f"Export failed — site said: {result.splitlines()[0]}")
    mark_synced(path)
    prune_exports(out_dir, keep)
    log(f"Exported {collection_summary(page)} to {path.relative_to(HERE) if path.is_relative_to(HERE) else path}")
    return path


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def _raise_interrupt(signum, frame):
    raise KeyboardInterrupt


def launch(p, headed: bool):
    ctx = p.chromium.launch_persistent_context(
        str(PROFILE_DIR),
        headless=not headed,
        viewport={"width": 1280, "height": 900},
        device_scale_factor=2,  # sharp card pictures
        accept_downloads=True,
        # Let Python decide when to close the browser, so Ctrl+C can still
        # export before shutting down.
        handle_sigint=False,
        handle_sigterm=False,
        handle_sighup=False,
    )
    page = ctx.pages[0] if ctx.pages else ctx.new_page()
    load_site(page)
    return ctx, page


def _request_stop(signum, frame):
    STOP.set()


def stop_when_stdin_closes() -> None:
    """The GUI holds our stdin open and closes it to stop us. The pipe also closes if the GUI
    crashes, so the farm never keeps running with nobody watching. Works the same on Windows."""
    def wait():
        while os.read(0, 1024):
            pass
        STOP.set()
    threading.Thread(target=wait, daemon=True).start()


def rest(seconds: float) -> bool:
    """Wait, but wake up quickly to stop. True when the farm should stop."""
    end = time.monotonic() + seconds
    while True:
        left = end - time.monotonic()
        if STOP.is_set() or left <= 0:
            return STOP.is_set()
        time.sleep(min(0.5, left))


def farm(page, args) -> int:
    opened = failures = 0
    watch = SiteWatch(page)
    # A stop request lets the current pack finish, so the export starts from a normal page.
    signal.signal(signal.SIGINT, _request_stop)
    platform_paths.install_term_handler(_request_stop)
    log("Farming. Press Ctrl+C to stop (your collection is exported on the way out).")
    while not STOP.is_set():
        start = time.monotonic()
        ok = False
        try:
            if failures or watch.streak:
                load_site(page)
            if not watch.refused:
                if open_one_pack(page, args.quality):
                    opened += 1
                    pruned = card_store.prune(args.temp_limit)
                    if pruned:
                        log(f"Temp is at its {args.temp_limit:g} MB limit: removed the {pruned} oldest C/UC cards.")
                ok = True
        except Exception as e:  # keep farming through hiccups
            log(f"Cycle failed ({type(e).__name__}: {str(e).splitlines()[0] if str(e) else ''})")

        if args.count and opened >= args.count:
            break
        if watch.refused:
            if watch.streak + 1 >= MAX_BLOCKS:
                log(f"The site refused {MAX_BLOCKS} times in a row, so farming stops here. Try again tomorrow.")
                break
            wait = watch.cooldown()
        elif not ok:
            failures += 1
            wait = min(600, args.interval * 2 ** (failures - 1))
            log(f"Trying again in {wait:.0f}s.")
        else:
            failures = watch.streak = 0
            left, refill = packs_left(page), refill_seconds(page)
            wait = next_wait(left, refill, args.interval)
            if left == 0:
                log(f"No packs stored. Next one in {wait:.0f}s.")
            else:
                wait -= time.monotonic() - start
        if rest(wait):
            break
    log(f"Stopped. Opened {opened} pack(s) this run.")
    return opened


def main() -> None:
    platform_paths.configure_stdio()
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--headed", action="store_true", help="show the browser window")
    common.add_argument("--export-dir", type=Path, default=EXPORT_DIR,
                        help="where backups are read from and written to (default Exports/)")
    common.add_argument("--keep-exports", type=int, default=10,
                        help="keep only the newest N auto-exports, 0 = keep all (default 10)")
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd")

    run = sub.add_parser("run", parents=[common], help="farm packs (the default)")
    run.add_argument("--interval", type=float, default=30, help="seconds between stored packs (default 30)")
    run.add_argument("--count", type=int, default=0, help="stop after N packs (default: run forever)")
    run.add_argument("--quality", type=int, default=60, help="AVIF quality 0-100 (default 60)")
    run.add_argument("--temp-limit", type=float, default=500, metavar="MB",
                     help="over this size, remove the oldest C/UC cards from Temp/; 0 = no limit (default 500)")
    run.add_argument("--stop-on-stdin-close", action="store_true", help=argparse.SUPPRESS)  # used by the GUI
    run.add_argument("--login", type=Path, metavar="BACKUP",
                     help="import this .wgbak instead of the newest one in Exports/")
    run.add_argument("--no-login", action="store_true", help="don't import a backup on start")
    run.add_argument("--no-export", action="store_true", help="don't export when stopping")

    login = sub.add_parser("login", parents=[common], help="import a .wgbak (default: newest in Exports/)")
    login.add_argument("backup", type=Path, nargs="?")

    sub.add_parser("export", parents=[common], help="export the collection to Exports/ now")

    argv = sys.argv[1:]
    if not argv or (argv[0] not in sub.choices and argv[0] not in ("-h", "--help")):
        argv = ["run", *argv]  # plain `gacha_farm.py [--flags]` means farm
    args = ap.parse_args(argv)

    # Which backup to log in with.
    backup = None
    explicit = args.backup if args.cmd == "login" else getattr(args, "login", None)
    if explicit:
        if not explicit.is_file():
            sys.exit(f"No such backup file: {explicit}")
        backup = explicit
    elif args.cmd == "login" or (args.cmd == "run" and not args.no_login):
        newest = newest_backup(args.export_dir)
        if newest is None:
            if args.cmd == "login":
                sys.exit(f"No .wgbak files in {args.export_dir}")
            log(f"No backup in {args.export_dir.name}/ to log in with — farming on this browser's collection.")
        elif args.cmd == "run" and newest.name == last_synced():
            log(f"Already logged in with {newest.name}; skipping import.")
        else:
            backup = newest

    wants_export = args.cmd == "export" or (args.cmd == "run" and not args.no_export)
    passphrase = get_passphrase() if (backup or wants_export) else None

    # Closing the terminal or `kill` should also export before quitting (SIGTERM/SIGHUP on
    # Linux). On Windows, SIGBREAK covers Ctrl+Break; closing the console also arrives as
    # SIGBREAK, but Windows ends the process ~5 s later, before an export can finish, and
    # taskkill /F sends no signal at all, so there only Ctrl+C / Ctrl+Break export reliably.
    platform_paths.install_term_handler(_raise_interrupt)

    if getattr(args, "stop_on_stdin_close", False):
        stop_when_stdin_closes()
    try:
        with platform_paths.file_lock(FARM_LOCK, timeout=0):
            session(args, backup, passphrase, wants_export)
    except platform_paths.LockTimeout:
        sys.exit("The farm is already running. Stop that one first.")


def session(args, backup: Path | None, passphrase: str | None, wants_export: bool) -> None:
    with sync_playwright() as p:
        ctx, page = launch(p, args.headed)
        # Exporting before the login has finished would make a backup without your cards the
        # newest one, and the next start would log in with that.
        ready = backup is None
        try:
            if backup:
                import_backup(page, backup, passphrase)
                ready = True
            if args.cmd == "run":
                farm(page, args)
        except KeyboardInterrupt:
            log("Interrupted.")
        finally:
            try:
                if wants_export and ready:
                    # Ignore further stop requests so the export can't be cut in half.
                    signal.signal(signal.SIGINT, signal.SIG_IGN)
                    platform_paths.install_term_handler(signal.SIG_IGN)
                    log("Exporting collection, please wait...")
                    try:
                        export_backup(page, passphrase, args.export_dir, args.keep_exports)
                    except Exception:
                        load_site(page)  # the page may have been left in an odd state
                        export_backup(page, passphrase, args.export_dir, args.keep_exports)
            finally:
                ctx.close()


if __name__ == "__main__":
    main()
