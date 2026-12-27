# Wikipedia Gacha Idle Farm

## Players: use your WikiGacha cards in Tabletop Simulator

You don't install or run anything. The host runs the program; you only use the **WikiGacha Skinner** tile on their table. These steps are the same on Linux and Windows.

**Import your collection (once per table host)**

1. **Export your backup.** On wikigacha.com open **Collection → LOCAL BACKUP → Export**. Type a passphrase twice (8+ characters) and remember it exactly, including capitals. You get a `.wgbak` file, usually in your **Downloads** folder.
2. **Rename it to `.txt`.** Change the end of the file name from `.wgbak` to `.txt` (for example `wikigacha_backup_en_20261222_032619.txt`). TTS's file browser hides `.wgbak` files. Renaming doesn't change the file.
3. **Upload it in TTS.** In the top menu open **Modding → Assets** and click **Upload File…**. Click **Home folder**, open **Downloads**, click your `.txt` file, click **Select**, then **Upload**.
4. **Copy its link.** Click the uploaded file in the Assets window. The box that opens shows scrambled text at the top; ignore it. Click **Copy** next to **URL**.
5. **Import.** Click **Import my collection** on the Skinner, click **OK**, paste the link (**Ctrl+V**), click **OK**, then type your passphrase and click **OK**. Only you see these boxes.
6. **Wait for "done!"** in chat. It takes a few minutes for a big collection, and you can keep playing meanwhile.

**Skin a deck**

7. **Select (highlight) a deck or cards first:** drag a box around them, or Ctrl+click each one, so they glow. With nothing selected the Skinner only reminds you to select something.
8. Click **Skin selected**. Click it again to reroll. **Restore selected** puts the original faces back. Magic cards stay fully playable: only the name, picture and flavor text change.

**Look up a skinned card**

Select skinned cards, then type one of these in the chat. Only you see the answer, and the command itself doesn't show in the chat.

| Type | What you get |
|---|---|
| `!wg tags` | The Wikipedia article on the card, its tags and the Magic color it suits (also **Card tags** when you right-click the Skinner) |
| `!wg link` | The article's Wikipedia address |
| `!wg skin` / `!wg restore` | The same as the two buttons |
| `!wg help` | This list |

A deck only gives totals, a face-down deck only how many of its cards are skinned, and face-down cards give nothing, so nobody learns what's hidden. Tags need the host's helper; the link works without it.

**Good to know**

- **"Wrong passphrase, or the file is damaged":** the passphrase must match the one you typed when exporting, exactly. To check it, import the same file on wikigacha.com (Collection → Import); importing there never deletes cards.
- **"The host's helper isn't running":** ask the host to start it, then click **Import my collection** again.
- **Afterwards** you can delete the uploaded backup from **Modding → Assets** (hover over it, click the three dots, **Delete**). Its link keeps working for anyone who has it, so use a strong passphrase.
- **Next time:** the host's computer remembers your collection, so you don't import again unless you want newer cards.

---

## Hosts: the idle farm

Opens packs on wikigacha.com as fast as the site hands them out and saves a picture of every card, which you can look through and star in a window.

## Start it with a click

Open **Wikipedia Gacha Farm** from your desktop or applications menu. It starts farming right away; closing the window finishes the current pack, exports your collection and quits. To add the launcher (once, and again if you move this folder):

```bash
cd "/home/slyberhaxorkoota/Claude Coded Projects/Wikipedia Gacha Idle Farm" && .venv/bin/python gacha_gui.py --install
```

On Windows, make a shortcut to `.venv\Scripts\pythonw.exe gacha_gui.py` instead (not tested there).

- **Star** a card to keep it: its picture moves from `Open-Pack-Screenshots/Temp/` to `Open-Pack-Screenshots/Favorites/`. Click a card to see it full size (Left/Right to browse, S to star, Esc to close).
- **Delete non-favorites** deletes every picture in `Temp/` after asking. Favorites and the cards in your collection aren't affected.
- **Storage:** about 17 KB a card, or roughly 120 MB for a full day of farming. When `Temp/` passes 500 MB, the oldest C and UC pictures are removed automatically; R and above only go when you delete them. Change this with `--temp-limit`.
- To only look at your cards without farming, run `gacha_gui.py --no-start`.

## How fast it goes

The site refills one pack every 60 seconds and stores up to 10, so 60 packs an hour is the most there is. The farm opens stored packs 30 seconds apart, then waits for the site's own countdown. Going faster gets no extra packs.

If the site refuses a request (HTTP 403, 429 or 503), the farm waits 2 minutes, then 4, 8 and so on, or as long as the site asks. After 5 refusals in a row it stops.

How it works: Wikipedia Gacha keeps your account in the browser, not on a server, and your .wgbak file is locked with your passphrase. So the script uses the site's own Collection → LOCAL BACKUP buttons inside its own browser, typing your passphrase into the site's prompts when asked.

## Run it in a terminal

```bash
cd "/home/slyberhaxorkoota/Claude Coded Projects/Wikipedia Gacha Idle Farm" && .venv/bin/python gacha_farm.py
```

That one command does everything:

1. **Logs in** with the newest `.wgbak` in `Exports/` (or skips this if the farm's browser already has that backup).
2. **Farms** packs at the pace described above.
3. **Exports** a new `.wgbak` to `Exports/` when it stops, whether that's Ctrl+C, `kill`, closing the terminal, or `--count` being reached. The newest 10 exports are kept. (On Windows only Ctrl+C, Ctrl+Break and `--count` export: closing the window or ending the task stops it too fast. Nothing is lost; the cards stay in the farm's browser and are exported on the next clean stop.)

The first time, it asks for your passphrase and saves it to `.encryption/passphrase` (plain text, readable only by you on Linux; on Windows, as private as the folder the project is in, so keep the project inside your user folder). After that it never asks. To change it, edit or delete that file. `WIKIGACHA_PASSPHRASE` overrides the file if set.

Useful options:

| Option | What it does |
|---|---|
| `--headed` | Show the browser window |
| `--count 5` | Stop after 5 packs |
| `--interval 60` | Seconds between stored packs (default 30) |
| `--temp-limit 200` | Size limit for `Temp/` in MB (default 500, 0 = none) |
| `--login FILE` | Log in with a specific backup instead of the newest |
| `--no-login` / `--no-export` | Skip the automatic login / export |
| `--keep-exports 0` | Keep every export (default keeps the newest 10) |

You can also log in or export without farming:

```bash
cd "/home/slyberhaxorkoota/Claude Coded Projects/Wikipedia Gacha Idle Farm" && .venv/bin/python gacha_farm.py login
```

```bash
cd "/home/slyberhaxorkoota/Claude Coded Projects/Wikipedia Gacha Idle Farm" && .venv/bin/python gacha_farm.py export
```

## See your collection on the real site

Stop the farm (it exports on the way out), then on wikigacha.com in your normal browser open **Collection → LOCAL BACKUP → Import**, pick the newest file in `Exports/`, and enter the passphrase.

To bring cards you pulled on the real site into the farm, export them there and drop the file into `Exports/`. As the newest file, it's what the farm logs in with next start.

## Things to know

- **Importing never deletes anything.** It adds cards you're missing and keeps the higher copy count for cards you already have, so syncing back and forth is safe.
- **Pack counts and missions aren't in the backup.** The farm's browser has its own daily pack limit, separate from your real browser's.
- **Only one farm runs at a time.** They share one browser profile, so a second one refuses to start.
- **Old exports are removed automatically.** Only files named `wikigacha_backup_*.wgbak` count toward the 10 kept, and the original in `~/Downloads` is never touched.
- `Exports/`, `.encryption/` and `.browser-profile/` are kept out of git.

# WikiGacha Deck Skinner for Tabletop Simulator 2.0

Reskins any deck in Tabletop Simulator with random cards from your WikiGacha collection (Magic: The Gathering decks get a special skin; see below). Each card gets a WikiGacha card's name, flavor text and a generated card face (art, rarity, ATK/DEF, quality). Gameplay doesn't change: card count, order, GUIDs, backs, tags and card scripts stay the same, and every card keeps its original face as a second state.

## Build your Skinner (run in your terminal, with TTS open on a table you host)

TTS needs **Settings → Other → Tools → AI Assistant Access** turned on (it's on by default).

```bash
cd "/home/slyberhaxorkoota/Claude Coded Projects/Wikipedia Gacha Idle Farm" && .venv/bin/python wikigacha_tts.py build --spawn
```

This reads the newest backup in `Exports/` with the passphrase in `.encryption/passphrase`, downloads card art, and renders your collection into 10×7 card sheets. It uploads the sheets to the `WikiGacha` folder of your TTS cloud, so every player sees them, then puts the **WikiGacha Skinner** on the table. It also saves the Skinner under **Objects → Saved Objects**, so you can use it in any game.

Run it again after farming: only new or changed sheets are rendered and uploaded.

**Only cards with a picture go on the sheets.** Cards whose backup has no picture (or whose picture couldn't be downloaded) would only show a "NO IMAGE" face, so they're left out of the sheets and the Skinner. The build says how many, for example `3,577 cards without art left out (use --include-no-art to keep them)`. Add `--include-no-art` to keep them. If none of your cards has a picture, every card is used anyway. Magic decks still use every card for names.

**Repacking:** when the sheets are on average less than 85% full (for example after the cards without art were left out), every card is moved onto full sheets and the build says so, for example `repacked 3,663 cards into 53 full sheets (was 104)`. All those sheets are uploaded again once. Otherwise cards keep their places and unchanged sheets aren't uploaded again.

**Removing old sheets from your cloud (`--prune-cloud`):** after a build that worked completely, this deletes the sheet files in the build's cloud folder that earlier builds from this cache (`.wgtts-cache`) made and the new build doesn't use. It only touches files named like `wikigacha_sheet_<code>.jpg` whose link this cache has on record, so the new Skinner can still restore decks skinned with them. Magic faces, players' sheets, the back and logo in use, sheets from another cache or computer, and any other file are never deleted. It does nothing with `--no-upload` or `--limit`, if the build failed, or if the cache has no readable record of earlier builds (for example after you deleted `.wgtts-cache`). It prints one line, for example `Removed 136 old sheets (580 MB) from cloud folder 'WikiGacha'. Their links may keep working for a while.` On your collection expect roughly 130-140 old sheets to go, since earlier builds already left some unused sheets behind.

To switch to picture-only sheets and delete the old ones, run this once:

```bash
cd "/home/slyberhaxorkoota/Claude Coded Projects/Wikipedia Gacha Idle Farm" && .venv/bin/python wikigacha_tts.py build --spawn --prune-cloud
```

Decks you skinned with the old sheets can still be restored. Once those sheets are deleted, their skinned faces may show blank or broken pictures (TTS may still have them cached). Click **Restore selected** on such decks, then skin them again if you like. Use only the new Skinner from then on: an older Skinner (in a saved game, or a saved object from before) still points at the deleted sheets, so decks it skins would show missing pictures. `--spawn` replaces the one on your table; in other saved games, delete the old Skinner and load **WikiGacha Skinner** from Saved Objects.

Add `--no-upload --preview 5` to try it locally first. That builds "WikiGacha Skinner (local test)", which only shows on your computer, and writes 5 sample faces to `.wgtts-cache/previews/`.

## Use it in a game

1. Select (highlight) one or more decks or cards: drag a box around them, or Ctrl+click each one, so they glow. If nothing is selected, the Skinner tells you to do this first.
2. Click **Skin selected** on the Skinner. Click it again to reroll.
3. To see a card's original face, use its state keys (PgUp/PgDn or 1/2).
4. **Restore selected** puts decks back exactly as they were.

You can also do this from the terminal: `wikigacha_tts.py skin`, `restore` and `status`.

## Magic: The Gathering decks

Magic decks get their own kind of skin. The card stays a playable Magic card. Only the **name, art and flavor text** come from a WikiGacha card. Mana cost, type line, rules text (Flying, Trample…), power/toughness, loyalty and every other rule stay real. A small **Oracle name** line under the new name shows the card's real Magic name, because some rules (like "choose a card name" or Commander's one-copy limit) go by real names. Text that names its own card ("Tarmogoyf's power…") uses the new name.

Each card's real rules are looked up on Scryfall, and its face is drawn on your computer at that moment. So Magic skinning runs from the terminal:

```bash
cd "/home/slyberhaxorkoota/Claude Coded Projects/Wikipedia Gacha Idle Farm" && .venv/bin/python wikigacha_tts.py skin
```

That skins the decks you have selected in TTS. To use the in-game **Skin selected** button for Magic decks instead, leave the helper running in a terminal (Ctrl+C stops it). The Skinner shows "Host helper: online" while it runs. The same helper also lets other players import their own collection (see Multiplayer below):

```bash
cd "/home/slyberhaxorkoota/Claude Coded Projects/Wikipedia Gacha Idle Farm" && .venv/bin/python wikigacha_tts.py watch
```

How it works and what to know:
- **One WikiGacha card per Magic card.** All four copies of a card share one face. Double-faced cards get a different WikiGacha card on each side.
- **What gets skinned:** decks from Scryfall-based importers are recognised by their image links. Decks that only have card names, like Frogtown or sprite sheets, are recognised by name. Non-Magic decks still get the normal skin.
- **What's left alone:** tokens, emblems, homebrew cards and meld results.
- **Restore:** `restore` or **Restore selected** puts everything back exactly.
- **Transform buttons:** an importer's Transform button switches between the two skinned sides of a double-faced card. PgUp/PgDn shows the real cards too.
- **Uploads:** faces are uploaded to the `WikiGachaMTG` folder of your TTS cloud so other players see them. Uploads are public and permanent. Add `--no-upload` to keep them local; then only you see the faces.
- **Other options:** `--seed N` makes the WikiGacha card choice repeatable. `--random` turns color matching off (see below).
- **Network:** the first run downloads Scryfall's list of card names (about 740 KB, refreshed weekly). Only names on that list are ever looked up.
- **Run `build` first:** it writes the collection cache that `skin` and `watch` read, and it puts the Magic-aware Skinner on the table.
- **Shuffling while skinning:** if a deck is shuffled while its faces are being made, that deck is left unchanged. Click again.

### Articles that match a card's color

Magic cards first get articles that suit their color. The color comes from the article's Wikipedia tags (the WikiProjects it belongs to) and its short description:

| Color | Exact theme (first choice) | Wider theme (second choice) |
|---|---|---|
| White, Plains | Places of worship, religion | Law, castles, hospitals |
| Blue, Island | Energy and technology | Rivers, seas, science, schools |
| Black, Swamp | Cemeteries, burials, historical sites, diseases and plagues | (none) |
| Red, Mountain | Mountains, volcanoes | Deserts |
| Green, Forest | National parks, forests | Plants, animals, fungi |

**Some articles only go on some cards:**

| Article about | Only goes on |
|---|---|
| A person or an animal | Creatures (not land creatures) |
| A bird, bug, bat, aircraft or spacecraft | Cards with flying |
| A vehicle: a car, ship, train, tank... | Vehicle cards |
| An event: a battle, election, disaster, tournament, festival... | Instants and sorceries (never by color) |
| A song or album | Instants and sorceries (never by color) |
| A town, city, village or local district | Lands, basic or not |
| A place of transportation: a station, airport, road, bridge, port... | Colorless lands |

Films, shows, books and games go first on enchantments, objects and weapons on artifacts, and buildings on lands, but other cards may get them too. Everything else can go on any card. `--random` turns this off together with the color matching. **[FILTERS.md](FILTERS.md) explains every filter in full**, and what happens when articles run out.

If no matching article is left, the card gets one without a color. A picture always matters more than a match. People get a color from what they did, except leaders, artists and performers, who have none, and the `Death` tag isn't used. Decks that aren't Magic still get random cards.

**Each article is looked up once.** The tags are saved in `.wgtts-cache/wiki_tags_en.json`, and everything after that reads the file instead of asking Wikipedia: skinning, the counts and `!wg tags`. New articles are looked up at the end of `build` (your Skinner is already finished by then) and by the helper in the background, players' cards included. Wikipedia gets one request for 50 articles about every 5 seconds, so the first time takes around 12 minutes for 6,000 cards. You can stop it with Ctrl+C; the next run goes on from there.

See how many of your cards suit each color:

```bash
cd "/home/slyberhaxorkoota/Claude Coded Projects/Wikipedia Gacha Idle Farm" && .venv/bin/python wikigacha_tts.py tags
```

| Command | What it does |
|---|---|
| `tags update` | Looks up the articles that are still missing (`--refetch` asks again about all of them) |
| `tags card` | Shows the article, tags and color of the skinned cards you selected in TTS |
| `tags find WORD` | Lists your cards whose title, description or tags contain the word |
| `skin --random`, `watch --random` | Skins without color matching |
| `build --no-tags`, `watch --no-tag-lookup` | Doesn't look up new articles |

Only English cards have these tags; other languages are skinned at random. The chat commands need a Skinner built after this feature was added: run `build --spawn` once, restart `watch` if it was running, and replace the Skinner in older saved games.

## Multiplayer: players use their own cards

Players who join your table from their own computers can skin decks with **their own** WikiGacha collection. They don't run anything; your helper does the work.

**What you (the host) do:** keep the helper running in a terminal while you play (Ctrl+C stops it):

```bash
cd "/home/slyberhaxorkoota/Claude Coded Projects/Wikipedia Gacha Idle Farm" && .venv/bin/python wikigacha_tts.py watch
```

While a player imports, your terminal shows one line that updates in place instead of a line per card sheet, for example `[Alice] rendering + uploading to TTS cloud: 37/53 sheets (2,590/3,663 cards)`, then one summary line: `[Alice] imported 3,663 cards (3,577 without art left out): 53 sheets (47 uploaded, 6 already in the cloud) in 3m10s`. Like the host's build, only cards with a picture go on a player's sheets (start the helper with `--include-no-art` to keep the others). If the output goes to a file instead of a terminal, it's printed at every 10% instead.

**What players see:** they click **Import my collection** on the Skinner (or right-click it). TTS can't open a file browser on another player's computer from a script, so the Skinner walks them through TTS's own Assets window (Modding → Assets; older TTS help pages call it the Cloud Manager) in three short steps, in boxes only they see:

1. Rename their `.wgbak` backup so it ends in **`.txt`** (for example `wikigacha_backup_en_….txt`). TTS's file browser only lists certain file types (images, models, audio, video, PDF, `.txt`, `.json`), has no "all files" option, and hides `.wgbak`. Renaming doesn't change the file, and the helper reads backups by their content, so any name works. Then in the top menu they open **Modding → Assets**, click **Upload File…**, go to **Home folder → Downloads** (or type the folder's path in the box at the top), click the `.txt` file, click **Select**, then **Upload**. Finally they click the uploaded file in the Assets window. The box that opens shows the file's scrambled text at the top (ignore it) and the link under **URL**; they click **Copy** next to the URL.
2. Paste the link into the Skinner's box (Ctrl+V).
3. Type their WikiGacha backup passphrase.

Your helper downloads the backup, unlocks it, makes their card sheets and puts their collection into the Skinner. They get a message when it starts, maybe one halfway, and one when it's done (or what went wrong, for example a wrong passphrase; nothing changes then and they can try again). From then on, **Skin selected** uses their own cards when *they* click it, for normal and Magic decks. Everyone else keeps using yours. If the helper isn't running, the Skinner tells them to ask you to start it and doesn't ask for their passphrase. Importing again **replaces** that player's collection with the newer backup; card sheets that didn't change aren't uploaded again.

**The passphrase:** the player types it into a TTS box that shows on their own screen only. It travels to your game, your helper uses it once in memory to unlock that backup, and it's never saved: not in the table, your saves, logs, chat or terminal, and never on disk. It passes once through TTS's own network; on its way to the helper it is scrambled with a one-time random key, so TTS's list of recent command results never holds it readable. The downloaded backup is never written to disk either. The helper only downloads backups from TTS/Steam cloud links (up to 50 MB), refuses backups that unpack to more data than a 15,000-card collection needs, and downloads a player's card art only from wikigacha.com and Wikipedia/Wikimedia (art the player's backup points to elsewhere is left out). A player's art is kept in their own folder, so it never replaces yours.

**Tell your players:** the `.wgbak` they upload stays downloadable by anyone who has its link, even after they delete it from Modding → Assets. It's encrypted, but a short or common passphrase can be guessed, so they should use a strong one. The Skinner's steps say this too.

**Uploads:** players' card sheets go to the `WikiGachaPlayers` folder of *your* TTS cloud (change it with `--players-folder NAME`). Like all TTS uploads they're public and permanent: links keep working even after you delete the files. File names don't contain Steam IDs. To turn imports off, start the helper with `--no-imports`.

**Saved for next time:** everything needed is kept on your computer in `.wgtts-cache/players/` (readable only by you on Linux; on Windows as private as the project folder; kept out of git): each player's collection, their sheet links and a small registry keyed by Steam ID. When you host another table and start the helper, every saved player is put back into the Skinner automatically, with **no uploads**. That works with a fresh Skinner from **Objects → Saved Objects** or from `build --spawn` too. The Skinner also keeps imported players inside a saved TTS game (up to about 4 million characters of player data, roughly one 7,000-card collection plus a small one); players beyond that come back from your computer when the helper starts. That means a saved game (or a Skinner you save to Saved Objects) carries those players' names, Steam IDs and card lists: think about that before sharing such a save or publishing it to the Workshop; `players forget` and saving again removes a player.

Manage saved players:

```bash
cd "/home/slyberhaxorkoota/Claude Coded Projects/Wikipedia Gacha Idle Farm" && .venv/bin/python wikigacha_tts.py players list
```

```bash
cd "/home/slyberhaxorkoota/Claude Coded Projects/Wikipedia Gacha Idle Farm" && .venv/bin/python wikigacha_tts.py players forget "Alice"
```

```bash
cd "/home/slyberhaxorkoota/Claude Coded Projects/Wikipedia Gacha Idle Farm" && .venv/bin/python wikigacha_tts.py players attach
```

`forget` takes a name or Steam ID and asks first (add `--yes` to skip). It removes the player from your computer and from the Skinner on the table. Their uploaded sheets stay in your cloud folder (delete them in **Modding → Assets** if you want), and a TTS game you saved earlier keeps its own copy until you save it again. `attach` sends every saved player to the table right away; the helper also does this by itself.

## Windows hosts

Everything on the host also runs on Windows. The players' side is only TTS's own menus, so it's the same on every computer. You need **Python 3.10 or newer** (`py --version`). Use these commands in PowerShell or cmd, in the project folder:

| What | Windows | Linux |
|---|---|---|
| Make the venv | `py -3 -m venv .venv` | `python3 -m venv .venv` |
| Install | `.venv\Scripts\python.exe -m pip install -r requirements.txt` | `.venv/bin/python -m pip install -r requirements.txt` |
| Browser for the farm | `.venv\Scripts\python.exe -m playwright install chromium` | `.venv/bin/python -m playwright install chromium` |
| Farm | `.venv\Scripts\python.exe gacha_farm.py` | `.venv/bin/python gacha_farm.py` |
| Farm login / export only | `.venv\Scripts\python.exe gacha_farm.py login` (or `export`) | `.venv/bin/python gacha_farm.py login` (or `export`) |
| Build | `.venv\Scripts\python.exe wikigacha_tts.py build --spawn` | `.venv/bin/python wikigacha_tts.py build --spawn` |
| Helper | `.venv\Scripts\python.exe wikigacha_tts.py watch` | `.venv/bin/python wikigacha_tts.py watch` |
| Skin / restore / status | `.venv\Scripts\python.exe wikigacha_tts.py skin` (or `restore`, `status`) | `.venv/bin/python wikigacha_tts.py skin` (or `restore`, `status`) |
| Tags | `.venv\Scripts\python.exe wikigacha_tts.py tags` (or `tags update`, `tags card`, `tags find WORD`) | `.venv/bin/python wikigacha_tts.py tags` (or `tags update`, `tags card`, `tags find WORD`) |
| Saved players | `.venv\Scripts\python.exe wikigacha_tts.py players list` (or `forget NAME`, `attach`) | `.venv/bin/python wikigacha_tts.py players list` (or `forget NAME`, `attach`) |

The TTS command-line tool is found at `%USERPROFILE%\.tts\tts.exe` or next to the game in your Steam library (set `WGTTS_TTS` to its full path if it's somewhere else). Saved Objects go to `Documents\My Games\Tabletop Simulator\Saves\Saved Objects` (OneDrive Documents too; set `WGTTS_SAVED_OBJECTS` to override). The card fonts are included in `wgtts/fonts/`.

Setting those variables for one window: in PowerShell `$env:WGTTS_TTS = "C:\path\to\tts.exe"`, in cmd `set WGTTS_TTS=C:\path\to\tts.exe` (no quotes). `WGTTS_SAVED_OBJECTS` and `WIKIGACHA_PASSPHRASE` work the same way. On Linux: `export WGTTS_TTS=/path/to/tts`.

Windows notes: on Windows, "readable only by you" depends on the folder: keep the project inside your user folder (`C:\Users\<you>\...`), because on another drive such as `D:\` other accounts on the PC may be able to read the saved passphrase and players' collections. The farm exports on Ctrl+C or Ctrl+Break, not when you close its window.

**Not tested on a real Windows PC** (only simulated): the real `tts.exe`, finding Documents/OneDrive, file locking, the updating progress line in cmd/Windows Terminal (it needs no colour codes, so it should work), Magic rendering with several processes, and text shaping for complex scripts (Arabic, Hindi…), whose faces may look slightly different from Linux renders. Also untested anywhere: real remote players (only the host's seat could be tested), a player uploading through the **Upload File…** browser on their own PC (the host's browser was checked: it hides `.wgbak` and accepts the `.txt` rename, which uploads byte-for-byte), and a full 7,000-card import (only a 15-card test collection was uploaded).

## Things to know

- **Built-in decks** (like the standard playing cards) have no custom back, so their skinned cards get the WikiGacha back. Skin the whole deck together, including cards in hands and discards. Otherwise skinned cards can be told apart face down.
- **Decks with a different back on each card** are skipped, since their backs carry game information.
- **Deck size:** a deck of up to 70 cards uses one card sheet. Bigger decks use the fewest sheets possible.
- **Uploads are effectively public and permanent.** Cloud URLs keep working even after you delete the file, at least for a while. Card text is from Wikipedia (CC BY-SA 4.0); images keep their own licences.
- **Cards without a picture** are left off the sheets unless you add `--include-no-art` (to `build`, or to `watch` for players' imports). Players' imports are picture-only too.
- **`--prune-cloud` deletes files for good.** It only removes old sheet files (`wikigacha_sheet_*.jpg`) that earlier builds from the same cache made and that no manifest in that cache still uses. Sheets made from another computer or another `--cache-dir` are left alone. Decks skinned with deleted sheets still restore with **Restore selected** on the new Skinner; replace older Skinners (see above).
- **Host only:** the Skinner's script runs on the host, and so do `build --spawn`, `skin`, `restore` and `watch`. Other players only click the Skinner's buttons.
