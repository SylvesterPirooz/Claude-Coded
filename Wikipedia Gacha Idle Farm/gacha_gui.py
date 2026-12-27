#!/usr/bin/env python3
"""Wikipedia Gacha Farm window: starts farming as soon as it opens and shows the cards.

    .venv/bin/python gacha_gui.py             # open and start farming
    .venv/bin/python gacha_gui.py --no-start  # only look at the cards
    .venv/bin/python gacha_gui.py --install   # add the clickable launcher (Linux)

Star a card to move it to Open-Pack-Screenshots/Favorites/. "Delete non-favorites" clears
Open-Pack-Screenshots/Temp/. Closing the window stops the farm, which exports your collection.
"""
from __future__ import annotations

import argparse
import os
import queue
import subprocess
import sys
import threading
import tkinter as tk
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tkinter import messagebox, simpledialog, ttk

from PIL import Image, ImageDraw, ImageTk

import card_store
from wgtts import platform_paths

HERE = Path(__file__).resolve().parent
APP = "Wikipedia Gacha Farm"
WM_CLASS = "wikigachafarm"
PASSPHRASE_FILE = HERE / ".encryption" / "passphrase"
ICON = HERE / "assets" / "farm-icon.png"
PAGE_SIZE = 60
THUMB = (200, 280)

BG, PANEL, TILE = "#14161c", "#1d2029", "#232733"
TEXT, MUTED, GOLD, RED, BLUE = "#eceef4", "#a3a9b8", "#ffcc33", "#b3373f", "#2f6fdb"
RARITY_COLOR = {"C": "#c08a5a", "UC": "#a9b4c6", "R": "#4bd06a", "SR": "#5aa9ff",
                "SSR": "#ff5a4a", "UR": "#ffd700", "LR": "#ff8bd0"}


def human(size: float) -> str:
    return f"{size / 1024:.0f} KB" if size < 1024 ** 2 else f"{size / 1024 ** 2:.1f} MB"


class Farm:
    """The gacha_farm.py process. Its output lines arrive in `events`."""

    def __init__(self, extra: list[str]):
        self.extra = extra
        self.proc: subprocess.Popen | None = None
        self.events: queue.Queue = queue.Queue()

    @property
    def alive(self) -> bool:
        return self.proc is not None

    def start(self) -> None:
        kw = {"creationflags": subprocess.CREATE_NO_WINDOW} if os.name == "nt" else {"start_new_session": True}
        self.proc = subprocess.Popen(
            [sys.executable, "-u", str(HERE / "gacha_farm.py"), "run", "--stop-on-stdin-close", *self.extra],
            cwd=HERE, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            text=True, encoding="utf-8", errors="replace",
            env={**os.environ, "PYTHONIOENCODING": "utf-8"}, **kw)
        threading.Thread(target=self._read, args=(self.proc,), daemon=True).start()

    def _read(self, proc) -> None:
        for line in proc.stdout:
            if line.strip():
                self.events.put(("line", line.rstrip()))
        self.events.put(("exit", proc.wait()))

    def stop(self) -> None:
        """Ask the farm to finish its pack, export and quit."""
        try:
            self.proc.stdin.close()
        except OSError:
            pass


class App:
    def __init__(self, root: tk.Tk, farm: Farm):
        self.root, self.farm = root, farm
        self.view, self.rarity, self.page = "all", "All", 0
        self.cards: list[card_store.Card] = []
        self.known: tuple = ()
        self.tiles: list[Tile] = []
        self.columns = 0
        self.closing = self.stopping = False
        self.photos: OrderedDict[str, ImageTk.PhotoImage] = OrderedDict()
        self.pool = ThreadPoolExecutor(2)
        self.loaded: queue.Queue = queue.Queue()
        self._build()
        self.reload(force=True)
        self._tick()
        self._watch()

    # ---------------------------------------------------------------- layout
    def _build(self) -> None:
        r = self.root
        r.title(APP)
        r.configure(bg=BG)
        r.geometry("1180x820")
        r.minsize(720, 480)
        r.protocol("WM_DELETE_WINDOW", self.close)
        st = ttk.Style()
        st.theme_use("clam")
        st.configure("TCombobox", fieldbackground=TILE, background=TILE, foreground=TEXT, arrowcolor=TEXT)
        st.map("TCombobox", fieldbackground=[("readonly", TILE)], foreground=[("readonly", TEXT)])

        top = tk.Frame(r, bg=PANEL, padx=16, pady=12)
        top.pack(fill="x")
        self.toggle = self._button(top, "Start farming", self.toggle_farm, BLUE)
        self.toggle.pack(side="right", padx=(12, 0))
        self.state = tk.Label(top, text="Stopped", bg=PANEL, fg=TEXT, font=("TkDefaultFont", 14, "bold"), anchor="w")
        self.state.pack(fill="x")
        self.detail = tk.Label(top, text="", bg=PANEL, fg=MUTED, anchor="w")
        self.detail.pack(fill="x")

        bar = tk.Frame(r, bg=BG, padx=16, pady=10)
        bar.pack(fill="x")
        self.tab_all = self._button(bar, "All cards", lambda: self.show("all"))
        self.tab_all.pack(side="left")
        self.tab_fav = self._button(bar, "Favorites", lambda: self.show("favorites"))
        self.tab_fav.pack(side="left", padx=(6, 16))
        tk.Label(bar, text="Rarity", bg=BG, fg=MUTED).pack(side="left", padx=(0, 6))
        self.pick = ttk.Combobox(bar, state="readonly", width=6, values=["All", *reversed(card_store.RARITY_ORDER)])
        self.pick.set("All")
        self.pick.bind("<<ComboboxSelected>>", lambda e: self.filter_rarity())
        self.pick.pack(side="left")
        self.delete = self._button(bar, "Delete non-favorites", self.delete_non_favorites, RED)
        self.delete.pack(side="right")
        self.storage = tk.Label(bar, text="", bg=BG, fg=MUTED)
        self.storage.pack(side="right", padx=12)

        foot = tk.Frame(r, bg=BG, padx=16, pady=8)
        foot.pack(side="bottom", fill="x")
        self.prev = self._button(foot, "Newer", lambda: self.turn(-1))
        self.prev.pack(side="left")
        self.next = self._button(foot, "Older", lambda: self.turn(1))
        self.next.pack(side="left", padx=6)
        self.where = tk.Label(foot, text="", bg=BG, fg=MUTED)
        self.where.pack(side="left", padx=8)
        self.fresh = self._button(foot, "", self.show_new, BLUE)

        mid = tk.Frame(r, bg=BG)
        mid.pack(fill="both", expand=True)
        self.canvas = tk.Canvas(mid, bg=BG, highlightthickness=0)
        sb = ttk.Scrollbar(mid, orient="vertical", command=self.canvas.yview)
        sb.pack(side="right", fill="y")
        self.canvas.pack(side="left", fill="both", expand=True)
        self.canvas.configure(yscrollcommand=sb.set)
        self.grid = tk.Frame(self.canvas, bg=BG)
        self.grid_id = self.canvas.create_window(0, 0, window=self.grid, anchor="nw")
        self.empty = tk.Label(self.grid, bg=BG, fg=MUTED, font=("TkDefaultFont", 12), pady=60)
        self.grid.bind("<Configure>", lambda e: self.canvas.configure(scrollregion=self.canvas.bbox("all")))
        self.canvas.bind("<Configure>", lambda e: self.arrange())
        r.bind_all("<MouseWheel>", lambda e: self.scroll(-1 if e.delta > 0 else 1))
        r.bind_all("<Button-4>", lambda e: self.scroll(-1))
        r.bind_all("<Button-5>", lambda e: self.scroll(1))

    @staticmethod
    def _button(parent, text, command, color=TILE) -> tk.Button:
        return tk.Button(parent, text=text, command=command, bg=color, fg=TEXT, activebackground=color,
                         activeforeground="white", disabledforeground="#6f7686", relief="flat", bd=0,
                         padx=14, pady=7, cursor="hand2", highlightthickness=2,
                         highlightbackground=parent["bg"], highlightcolor=GOLD)

    def scroll(self, step: int) -> None:
        if self.canvas.bbox("all") and self.canvas.bbox("all")[3] > self.canvas.winfo_height():
            self.canvas.yview_scroll(step * 2, "units")

    # ---------------------------------------------------------------- cards
    def _scan(self) -> list[card_store.Card]:
        self.temp = card_store.cards(card_store.TEMP_DIR)
        self.favs = card_store.cards(card_store.FAVORITES_DIR)
        have = self.favs if self.view == "favorites" else self.temp + self.favs
        if self.rarity != "All":
            have = [c for c in have if c.rarity == self.rarity]
        have = sorted(have, key=lambda c: c.position)
        return sorted(have, key=lambda c: c.stamp, reverse=True)

    def update_counts(self) -> None:
        used = sum(c.size for c in self.temp)
        self.tab_all.config(text=f"All cards ({len(self.temp) + len(self.favs):,})",
                            bg=BLUE if self.view == "all" else TILE)
        self.tab_fav.config(text=f"Favorites ({len(self.favs):,})", bg=BLUE if self.view == "favorites" else TILE)
        self.storage.config(text=f"Temp: {len(self.temp):,} cards, {human(used)}   "
                                 f"Favorites: {human(sum(c.size for c in self.favs))}")
        self.delete.config(state="normal" if self.temp else "disabled")

    def reload(self, force: bool = False) -> None:
        """Rescan the folders. New cards appear by themselves only while you're at the top of the
        first page; otherwise a button offers them, so cards don't move under the mouse."""
        found = self._scan()
        self.update_counts()
        names = tuple(c.path.name for c in found)
        if not force:
            if names == self.known:
                return
            if self.page or self.canvas.yview()[0] > 0:
                n = len(set(names) - set(self.known))
                if n:
                    self.fresh.config(text=f"Show {n} new card{'s' * (n > 1)}")
                    self.fresh.pack(side="right")
                return
        self.cards, self.known = found, names
        self.page = min(self.page, max(0, (len(found) - 1) // PAGE_SIZE))
        self.fresh.pack_forget()
        self.draw()

    def draw(self) -> None:
        for t in self.tiles:
            t.frame.destroy()
        first = self.page * PAGE_SIZE
        self.tiles = [Tile(self, c) for c in self.cards[first:first + PAGE_SIZE]]
        if self.tiles:
            self.empty.grid_forget()
        else:
            what = "No favorites yet. Click the star on a card to keep it." if self.view == "favorites" \
                else "No cards yet. They show up here as packs are opened."
            self.empty.config(text="No cards of this rarity." if self.rarity != "All" else what)
            self.empty.grid(row=0, column=0, padx=24)
        last = min(first + PAGE_SIZE, len(self.cards))
        self.where.config(text=f"{first + 1:,}-{last:,} of {len(self.cards):,}" if self.cards else "")
        self.prev.config(state="normal" if self.page else "disabled")
        self.next.config(state="normal" if last < len(self.cards) else "disabled")
        self.columns = 0
        self.arrange()

    def arrange(self) -> None:
        cols = max(1, (self.canvas.winfo_width() - 16) // (THUMB[0] + 28))
        if cols == self.columns:
            return
        self.columns = cols
        for i, t in enumerate(self.tiles):
            t.frame.grid(row=i // cols, column=i % cols, padx=(12, 0), pady=(0, 12))

    def show(self, view: str) -> None:
        self.view, self.page = view, 0
        self.to_top()

    def filter_rarity(self) -> None:
        self.rarity, self.page = self.pick.get(), 0
        self.pick.selection_clear()
        self.to_top()

    def show_new(self) -> None:
        self.page = 0
        self.to_top()

    def to_top(self) -> None:
        self.reload(force=True)
        self.canvas.yview_moveto(0)

    def turn(self, step: int) -> None:
        self.page = max(0, self.page + step)
        self.to_top()

    def photo(self, card, done) -> None:
        """Hand the thumbnail to done(photo), decoding it off the main thread."""
        key = card.path.name
        if key in self.photos:
            self.photos.move_to_end(key)
            done(self.photos[key])
            return

        def load(paths=(card.path, card_store.FAVORITES_DIR / key, card_store.TEMP_DIR / key)):
            for p in paths:  # the card may have been starred meanwhile
                try:
                    with Image.open(p) as im:
                        im = im.convert("RGB")
                        im.thumbnail(THUMB, Image.LANCZOS)
                    self.loaded.put((key, im, done))
                    return
                except OSError:
                    continue
        self.pool.submit(load)

    def star(self, card) -> card_store.Card | None:
        """Toggle a card's star; returns the moved card, or None if its file is gone."""
        try:
            path = card_store.set_favorite(card, not card.favorite)
        except OSError as e:
            if not isinstance(e, FileNotFoundError):
                messagebox.showerror(APP, f"Couldn't move the card:\n{e}", parent=self.root)
            self.reload(force=True)
            return None
        moved = card_store.Card(path, card.stamp, card.position, card.rarity, card.title, card.size)
        self.cards = [moved if c.path.name == path.name else c for c in self.cards]
        for t in self.tiles:
            if t.card.path.name == path.name:
                t.set_card(moved)
        self.temp = card_store.cards(card_store.TEMP_DIR)
        self.favs = card_store.cards(card_store.FAVORITES_DIR)
        self.update_counts()
        if self.view == "favorites":
            self.reload(force=True)
        return moved

    def delete_non_favorites(self) -> None:
        # Fixed list: cards pulled while the question is open are not deleted unseen.
        doomed = card_store.cards(card_store.TEMP_DIR)
        if not doomed:
            return
        good = {r: sum(c.rarity == r for c in doomed) for r in ("LR", "UR", "SSR", "SR")}
        rare = ", ".join(f"{n} {r}" for r, n in good.items() if n)
        if not messagebox.askyesno(
                "Delete non-favorites",
                f"Delete {len(doomed):,} pictures without a star ({human(sum(c.size for c in doomed))})?\n\n"
                + (f"That includes {rare}.\n\n" if rare else "")
                + "This can't be undone. Your favorites and the cards in your collection are kept.",
                icon="warning", default="no", parent=self.root):
            return
        card_store.delete_temp(doomed)
        self.page = 0
        self.to_top()

    # ---------------------------------------------------------------- farm
    def set_state(self, text: str, color: str = TEXT) -> None:
        self.state.config(text=text, fg=color)

    def start_farm(self) -> None:
        if not os.environ.get("WIKIGACHA_PASSPHRASE") and not PASSPHRASE_FILE.is_file():
            pw = simpledialog.askstring(APP, "Backup passphrase (8+ characters).\nUse the one from your .wgbak "
                                             "backup. It is saved in .encryption/.", show="*", parent=self.root)
            if not pw or len(pw) < 8:
                self.set_state("Not started")
                self.detail.config(text="A passphrase of at least 8 characters is needed.")
                return
            import gacha_farm  # noqa: PLC0415 (loads Playwright; only needed here)
            gacha_farm.save_passphrase(pw)
        self.stopping = False
        self.farm.start()
        self.toggle.config(text="Stop farming", bg=TILE, activebackground=TILE)
        self.set_state("Starting")
        self.detail.config(text="Opening the site and logging in...")

    def stop_farm(self) -> None:
        self.stopping = True
        self.farm.stop()
        self.toggle.config(state="disabled")
        self.set_state("Stopping")
        self.detail.config(text="Finishing up and exporting your collection...")

    def toggle_farm(self) -> None:
        self.stop_farm() if self.farm.alive else self.start_farm()

    def _farm_event(self, kind: str, value) -> None:
        if kind == "line":
            self.detail.config(text=value)
            if "] Farming." in value and not self.stopping:
                self.set_state("Farming", RARITY_COLOR["R"])
            elif "Backing off" in value:
                self.set_state("Paused by the site", GOLD)
            elif "] Pulled " in value and not self.stopping:
                self.set_state("Farming", RARITY_COLOR["R"])
            return
        self.farm.proc = None
        self.toggle.config(text="Start farming", bg=BLUE, activebackground=BLUE, state="normal")
        self.set_state("Stopped" if value == 0 else "Stopped with an error", TEXT if value == 0 else "#ff7b84")
        if self.closing:
            if value != 0:
                messagebox.showwarning(APP, "The farm stopped with an error, so your collection may not have been "
                                            "exported. The cards are still in the farm's browser.\n\n"
                                            + self.detail["text"], parent=self.root)
            self.root.destroy()

    def close(self) -> None:
        if self.closing:
            return
        self.closing = True
        if self.farm.alive:
            if not self.stopping:
                self.stop_farm()
        else:
            self.root.destroy()

    # ---------------------------------------------------------------- timers
    def _tick(self) -> None:
        for _ in range(12):
            try:
                key, im, done = self.loaded.get_nowait()
            except queue.Empty:
                break
            ph = self.photos[key] = ImageTk.PhotoImage(im)
            while len(self.photos) > 4 * PAGE_SIZE:
                self.photos.popitem(last=False)
            done(ph)
        self.root.after(40, self._tick)
        try:  # last, because the exit event may close the window
            while True:
                self._farm_event(*self.farm.events.get_nowait())
        except queue.Empty:
            pass

    def _watch(self) -> None:
        self.reload()
        self.root.after(2000, self._watch)


class Tile:
    def __init__(self, app: App, card):
        self.app = app
        self.frame = tk.Frame(app.grid, bg=TILE, padx=6, pady=6)
        box = tk.Frame(self.frame, bg=TILE, width=THUMB[0], height=THUMB[1])
        box.pack_propagate(False)
        box.pack()
        self.picture = tk.Label(box, bg=TILE, cursor="hand2")
        self.picture.pack(expand=True)
        self.picture.bind("<Button-1>", lambda e: Viewer(app, self.card))
        row = tk.Frame(self.frame, bg=TILE)
        row.pack(fill="x", pady=(4, 0))
        tk.Label(row, text=card.rarity, bg=TILE, fg=RARITY_COLOR.get(card.rarity, TEXT),
                 font=("TkDefaultFont", 11, "bold")).pack(side="left")
        self.button = App._button(row, "", lambda: app.star(self.card))
        self.button.pack(side="right")
        self.set_card(card)
        app.photo(card, self._show)

    def _show(self, photo) -> None:
        if self.picture.winfo_exists():
            self.picture.config(image=photo)
            self.picture.image = photo

    def set_card(self, card) -> None:
        self.card = card
        self.button.config(text="★ Starred" if card.favorite else "☆ Star", fg=GOLD if card.favorite else TEXT)


class Viewer:
    """One card at full size. Left/Right move, S stars, Esc closes."""

    def __init__(self, app: App, card):
        self.app, self.card = app, card
        w = self.win = tk.Toplevel(app.root, bg=BG)
        w.transient(app.root)
        self.picture = tk.Label(w, bg=BG)
        self.picture.pack(padx=16, pady=(16, 8))
        row = tk.Frame(w, bg=BG)
        row.pack(fill="x", padx=16, pady=(0, 16))
        App._button(row, "Previous", lambda: self.move(-1)).pack(side="left")
        App._button(row, "Next", lambda: self.move(1)).pack(side="right")
        self.button = App._button(row, "", self.star)
        self.button.pack()
        for key, fn in (("<Left>", lambda e: self.move(-1)), ("<Right>", lambda e: self.move(1)),
                        ("s", lambda e: self.star()), ("<Escape>", lambda e: w.destroy())):
            w.bind(key, fn)
        self.draw()
        w.focus_set()

    def draw(self) -> None:
        self.win.title(f"{self.card.rarity}  {self.card.title}")
        self.button.config(text="★ Starred" if self.card.favorite else "☆ Star",
                           fg=GOLD if self.card.favorite else TEXT)
        try:
            with Image.open(self.card.path) as im:
                im = im.convert("RGB")
        except OSError:
            self.win.destroy()
            return
        room = self.win.winfo_screenheight() - 200
        if im.height > room:
            im.thumbnail((im.width, room), Image.LANCZOS)
        self.photo = ImageTk.PhotoImage(im)
        self.picture.config(image=self.photo)

    def move(self, step: int) -> None:
        names = [c.path.name for c in self.app.cards]
        if self.card.path.name in names:
            i = names.index(self.card.path.name) + step
            if 0 <= i < len(names):
                self.card = self.app.cards[i]
                self.draw()

    def star(self) -> None:
        moved = self.app.star(self.card)
        if moved is None:
            self.win.destroy()
            return
        self.card = moved
        self.draw()


# -------------------------------------------------------------------- launcher
def make_icon() -> Path:
    s = 4
    im = Image.new("RGBA", (256 * s, 256 * s))
    d = ImageDraw.Draw(im)
    d.rounded_rectangle((44 * s, 14 * s, 212 * s, 242 * s), 22 * s, fill="#1d2029", outline="#ffcc33", width=9 * s)
    d.rounded_rectangle((64 * s, 176 * s, 192 * s, 192 * s), 8 * s, fill="#a3a9b8")
    d.rounded_rectangle((64 * s, 204 * s, 154 * s, 218 * s), 7 * s, fill="#5b6172")
    d.polygon(_star(128 * s, 100 * s, 58 * s), fill="#ffcc33")
    ICON.parent.mkdir(exist_ok=True)
    im.resize((256, 256), Image.LANCZOS).save(ICON)
    return ICON


def _star(x, y, r):
    from math import cos, pi, sin
    return [(x + (r if i % 2 == 0 else r * .45) * sin(i * pi / 5), y - (r if i % 2 == 0 else r * .45) * cos(i * pi / 5))
            for i in range(10)]


def install() -> None:
    """Add the app to the applications menu and the desktop (Linux)."""
    if os.name == "nt":
        sys.exit("On Windows, make a shortcut to: .venv\\Scripts\\pythonw.exe gacha_gui.py")
    make_icon()
    python = HERE / ".venv" / "bin" / "python"
    entry = (f"[Desktop Entry]\nType=Application\nName={APP}\n"
             "Comment=Open packs, look through the cards and star the good ones\n"
             f'Exec="{python}" "{HERE / "gacha_gui.py"}"\nPath={HERE}\nIcon={ICON}\n'
             f"Terminal=false\nCategories=Game;\nStartupWMClass={WM_CLASS}\n")
    data = Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local/share")
    try:
        desk = subprocess.run(["xdg-user-dir", "DESKTOP"], capture_output=True, text=True).stdout.strip()
    except OSError:
        desk = ""
    for folder in (data / "applications", Path(desk or Path.home() / "Desktop")):
        folder.mkdir(parents=True, exist_ok=True)
        f = folder / "wikigacha-farm.desktop"
        f.write_text(entry, encoding="utf-8")
        f.chmod(0o755)
        # GNOME only launches desktop icons marked as trusted.
        try:
            subprocess.run(["gio", "set", str(f), "metadata::trusted", "true"], capture_output=True)
        except OSError:
            pass
        print(f"Installed {f}")


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--no-start", action="store_true", help="don't start farming on open")
    ap.add_argument("--install", action="store_true", help="add the clickable launcher (Linux)")
    args, farm_args = ap.parse_known_args()  # anything else goes to gacha_farm.py run
    if args.install:
        install()
        return
    root = tk.Tk(className=WM_CLASS)
    if ICON.is_file():
        root.icon = tk.PhotoImage(file=str(ICON))
        root.iconphoto(True, root.icon)
    try:
        with platform_paths.file_lock(HERE / ".farm-gui", timeout=0):
            app = App(root, Farm(farm_args))
            if not args.no_start:
                root.after(200, app.start_farm)
            root.mainloop()
    except platform_paths.LockTimeout:
        root.withdraw()
        messagebox.showinfo(APP, "The farm window is already open.")


if __name__ == "__main__":
    main()
