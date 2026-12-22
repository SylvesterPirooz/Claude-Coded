#!/usr/bin/env python3
"""Wikipedia Gacha idle farm.

Every INTERVAL seconds: open a pack on wikigacha.com, skip to the results,
save a screenshot of the pulled cards as AVIF in Open-Pack-Screenshots/,
then click "BACK TO PACKS" and repeat.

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
import time
from datetime import datetime
from pathlib import Path

from PIL import Image
from playwright.sync_api import TimeoutError as PWTimeout
from playwright.sync_api import sync_playwright

from wgtts import platform_paths

URL = "https://wikigacha.com/?lang=EN"
HERE = Path(__file__).resolve().parent
OUT_DIR = HERE / "Open-Pack-Screenshots"
PROFILE_DIR = HERE / ".browser-profile"
EXPORT_DIR = HERE / "Exports"
PASSPHRASE_FILE = HERE / ".encryption" / "passphrase"
SYNC_MARKER = PROFILE_DIR / "wgfarm-last-synced.txt"
RARITY_ORDER = ["C", "UC", "R", "SR", "SSR", "UR", "LR"]


def log(msg: str) -> None:
    print(f"[{datetime.now():%H:%M:%S}] {msg}", flush=True)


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


def best_rarity(page) -> str:
    """Highest rarity among pulled cards, read from the card buttons' labels."""
    labels = page.get_by_role("button", name=re.compile(r"Select a card to explore")).all()
    found = []
    for lbl in labels:
        m = re.search(r"·\s*([A-Z]+)\s*$", lbl.get_attribute("aria-label") or lbl.inner_text())
        if m and m.group(1) in RARITY_ORDER:
            found.append(m.group(1))
    return max(found, key=RARITY_ORDER.index) if found else "unknown"


def save_avif(png_bytes: bytes, path: Path, quality: int) -> None:
    Image.open(io.BytesIO(png_bytes)).convert("RGB").save(path, "AVIF", quality=quality)


def open_one_pack(page, quality: int) -> Path | None:
    dismiss_popups(page)
    page.wait_for_selector("#gacha-pack-container", timeout=20000)

    left = packs_left(page)
    if left == 0:
        log("No packs left — waiting for them to refill.")
        return None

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
    # Wait for card art to finish loading (the site never goes "network idle"
    # because of ads/analytics, so check the images directly).
    try:
        page.wait_for_function(
            "[...document.images].every(i => i.complete)", timeout=10000
        )
    except PWTimeout:
        pass  # take the shot anyway rather than waste the pack
    page.wait_for_timeout(1500)  # let the reveal effects settle

    rarity = best_rarity(page)
    path = OUT_DIR / f"{datetime.now():%Y-%m-%d_%H-%M-%S}_{rarity}.avif"
    save_avif(page.screenshot(full_page=True), path, quality)

    back.click()
    page.wait_for_selector("#gacha-pack-container", timeout=20000)
    log(f"Saved {path.name} (packs left before this one: {left})")
    return path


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
    platform_paths.private_mkdir(PASSPHRASE_FILE.parent)       # 0700 on Linux; Windows: user-profile ACLs
    PASSPHRASE_FILE.touch(exist_ok=True)
    platform_paths.chmod_private(PASSPHRASE_FILE)               # owner-only before the secret is written
    PASSPHRASE_FILE.write_text(pw + "\n", encoding="utf-8")
    platform_paths.chmod_private(PASSPHRASE_FILE)
    log(f"Saved passphrase to {PASSPHRASE_FILE.relative_to(HERE)}")
    return pw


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


def farm(page, args) -> int:
    OUT_DIR.mkdir(exist_ok=True)
    opened = 0
    log("Farming. Press Ctrl+C to stop (your collection is exported on the way out).")
    try:
        while True:
            start = time.monotonic()
            try:
                if open_one_pack(page, args.quality):
                    opened += 1
            except KeyboardInterrupt:
                raise
            except Exception as e:  # keep farming through hiccups
                log(f"Cycle failed ({type(e).__name__}: {e}); reloading page.")
                try:
                    load_site(page)
                except Exception:
                    pass

            if args.count and opened >= args.count:
                break
            time.sleep(max(0, args.interval - (time.monotonic() - start)))
    except KeyboardInterrupt:
        print()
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
    run.add_argument("--interval", type=float, default=30, help="seconds between packs (default 30)")
    run.add_argument("--count", type=int, default=0, help="stop after N packs (default: run forever)")
    run.add_argument("--quality", type=int, default=60, help="AVIF quality 0-100 (default 60)")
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

    with sync_playwright() as p:
        ctx, page = launch(p, args.headed)
        try:
            if backup:
                import_backup(page, backup, passphrase)
            if args.cmd == "run":
                farm(page, args)
        except KeyboardInterrupt:
            print()
            log("Interrupted.")
        finally:
            try:
                if wants_export:
                    # Ignore further Ctrl+C so the export can't be cut in half.
                    signal.signal(signal.SIGINT, signal.SIG_IGN)
                    log("Exporting collection — please wait...")
                    export_backup(page, passphrase, args.export_dir, args.keep_exports)
            finally:
                ctx.close()


if __name__ == "__main__":
    main()
