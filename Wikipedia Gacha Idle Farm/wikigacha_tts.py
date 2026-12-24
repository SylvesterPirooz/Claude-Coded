#!/usr/bin/env python3
"""WikiGacha -> Tabletop Simulator 2.0 deck skinner.

Turns your WikiGacha collection (the newest encrypted .wgbak in Exports/) into card
faces, uploads them to your TTS cloud, and writes a "WikiGacha Skinner" object.
In the game, select decks or cards and click "Skin selected" on the Skinner: every
card gets a random WikiGacha card's name, description and face. Gameplay is not
changed, and each card keeps its original face as state 2 ("Restore selected" undoes it).

Usage:
    .venv/bin/python wikigacha_tts.py build              # newest backup -> sheets -> upload -> Saved Object
    .venv/bin/python wikigacha_tts.py build --spawn      # ...and put the Skinner on the current table
    .venv/bin/python wikigacha_tts.py build --no-upload  # local test build (file:// images, this PC only)
    .venv/bin/python wikigacha_tts.py build --rebuild    # reshuffle the whole collection onto new sheets
    .venv/bin/python wikigacha_tts.py build --prune-cloud  # ...and delete old, unused sheets from the cloud
    .venv/bin/python wikigacha_tts.py build --include-no-art  # also cards without a picture ("NO IMAGE")
    .venv/bin/python wikigacha_tts.py skin               # skin the host's selected decks/cards
                                                         # (Magic decks become playable Magic cards)
    .venv/bin/python wikigacha_tts.py watch              # host helper: makes the in-game "Skin selected"
                                                         # button handle Magic decks and lets players
                                                         # import their own collection (Ctrl+C to stop)
    .venv/bin/python wikigacha_tts.py skin --random      # ...without matching articles to card colors
    .venv/bin/python wikigacha_tts.py restore            # restore them (generic and Magic skins)
    .venv/bin/python wikigacha_tts.py status             # TTS connection + build summary
    .venv/bin/python wikigacha_tts.py players list       # players who imported their collection (saved)
    .venv/bin/python wikigacha_tts.py players forget NAME   # forget one (their cloud files stay)
    .venv/bin/python wikigacha_tts.py players attach     # push every saved player to the table now
    .venv/bin/python wikigacha_tts.py tags               # how many cards suit each Magic color
    .venv/bin/python wikigacha_tts.py tags update        # look up new articles' Wikipedia tags (each one once)
    .venv/bin/python wikigacha_tts.py tags card          # tags of the skinned cards you selected in TTS
    .venv/bin/python wikigacha_tts.py tags find WORD     # your cards whose title, description or tags have WORD

On Windows use .venv\\Scripts\\python.exe instead of .venv/bin/python, e.g.
    .venv\\Scripts\\python.exe wikigacha_tts.py watch

The backup passphrase comes from $WIKIGACHA_PASSPHRASE or .encryption/passphrase
(the same as gacha_farm.py). Requires Tabletop Simulator 2.0 running with AI
Assistant Access enabled (Settings > Other) for uploads, --spawn, skin and restore.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

from wgtts import CACHE_DIR, WGTTSError  # noqa: E402


DEFAULT_OBJECT_NAME = "WikiGacha Skinner"
LOCAL_OBJECT_NAME = "WikiGacha Skinner (local test)"   # --no-upload never replaces the real one


def _newest_manifest():
    ms = [m for m in CACHE_DIR.glob("manifest*.json") if "_limit" not in m.name]
    return max(ms, key=lambda m: m.stat().st_mtime) if ms else None


def _farm():
    import gacha_farm  # heavy (playwright); only needed for the passphrase/backup helpers
    return gacha_farm


def cmd_build(a) -> int:
    from wgtts.build import BuildOptions, build

    if a.backup:
        backup = Path(a.backup).expanduser()
        if not backup.is_file():
            raise WGTTSError(f"Backup not found: {backup}")
    else:
        gf = _farm()
        backup = gf.newest_backup(gf.EXPORT_DIR)
        if not backup:
            raise WGTTSError(f"No .wgbak backups in {gf.EXPORT_DIR}. Run `gacha_farm.py export` first, "
                             "or pass --backup FILE.")
    pw = os.environ.get("WIKIGACHA_PASSPHRASE") or _farm().get_passphrase()
    object_name = a.object_name or (LOCAL_OBJECT_NAME if a.no_upload else DEFAULT_OBJECT_NAME)
    opts = BuildOptions(backup=backup, passphrase=pw, object_name=object_name, spawn=a.spawn,
                        upload=not a.no_upload, rebuild=a.rebuild, limit=a.limit, cloud_folder=a.cloud_folder,
                        preview=a.preview, lang=a.lang, name_prefix=a.name_prefix,
                        include_no_art=a.include_no_art, prune_cloud=a.prune_cloud)
    if a.cache_dir:
        opts.cache_dir = Path(a.cache_dir).expanduser()
    if a.saved_objects_dir:
        opts.saved_objects_dir = Path(a.saved_objects_dir).expanduser()
    tts = None
    if opts.upload or opts.spawn:
        from wgtts.ttscli import TTS
        tts = TTS()
        st = tts.status()  # fail early (before rendering) if the game isn't reachable
        if opts.spawn and st.get("phase") != "ready":
            raise WGTTSError(f"--spawn needs a loaded table (TTS is at '{st.get('phase')}').")
    r = build(opts, tts=tts)

    print()
    print("Done.")
    print(f"  cards:   {r.cards} ({r.lang}); art {r.art_ok}, no image {r.art_missing}, masked {r.art_masked}")
    if r.left_out:
        print(f"  on the sheets: {r.pool} cards with art ({r.left_out} without art left out; "
              "--include-no-art keeps them)")
    up = (f", uploaded {r.uploaded}, reused {r.reused}" + (f" (+{r.assets_uploaded} back/logo image(s) uploaded)"
                                                          if r.assets_uploaded else "")
          if opts.upload else " (not uploaded: --no-upload)")
    print(f"  sheets:  {r.sheets} total, rendered {r.rendered}{up}")
    print(f"  object:  {r.object_file}")
    if r.pruned:
        print(f"  cloud:   removed {r.pruned} old sheet(s) ({r.pruned_bytes / 1e6:,.0f} MB) from '{opts.cloud_folder}'")
    if r.previews:
        print(f"  previews: {r.previews[0].parent}")
    if r.spawned_guid:
        extra = f" (replaced {r.replaced} old Skinner)" if r.replaced else ""
        print(f"  spawned: GUID {r.spawned_guid}{extra}")
    else:
        print("  In TTS: Objects > Saved Objects > " + opts.object_name + " (or run with --spawn).")
    if not opts.upload:
        print("  NOTE: local build - the images only show on this computer.")
    for n in r.notes:
        print(f"  note: {n}")
    if not a.no_tags and not a.limit:
        from wgtts.build import tag_step
        print()
        tag_step(opts.cache_dir, r.lang)
    return 0


def _print_report(r: dict) -> None:
    rep = r.get("report")
    msgs = rep.get("messages") if isinstance(rep, dict) else None
    if isinstance(msgs, dict):
        msgs = list(msgs.values())
    if msgs:
        for m in msgs:
            print(m)
    elif isinstance(rep, dict):
        print(json.dumps({k: rep.get(k) for k in ("ok", "action", "skinned", "restored", "skipped")}))
    else:
        print(f"The Skinner returned: {rep!r}")


def _pipeline_opts(a):
    from wgtts.mtg.pipeline import PipelineOptions
    o = PipelineOptions(upload=not a.no_upload, cloud_folder=a.cloud_folder, seed=a.seed,
                        collection=Path(a.collection).expanduser() if a.collection else None,
                        lang=a.lang, name_prefix=a.name_prefix,
                        backup=Path(a.backup).expanduser() if a.backup else None, match_colors=not a.random)
    if a.cache_dir:
        o.cache_dir = Path(a.cache_dir).expanduser()
    return o


def _host_color(tts) -> str:
    try:
        return str((tts.player_state() or {}).get("color") or "")
    except Exception:  # noqa: BLE001 - the Lua side falls back to the host's colour
        return ""


def cmd_skin(a) -> int:
    """Magic decks -> playable Magic cards with WikiGacha names/art/flavor; other decks -> generic skin."""
    from wgtts.mtg.pipeline import print_result, run_skin
    from wgtts.ttscli import TTS
    tts = TTS()
    tts.require_ready(host=True)
    opts = _pipeline_opts(a)
    print(f"Skinning {'GUIDs ' + ', '.join(a.guids) if a.guids else 'the host' + chr(39) + 's selection'}"
          f" ({'upload to ' + repr(opts.cloud_folder) if opts.upload else 'local file:// images, this PC only'}) ...")
    res = run_skin(tts, list(a.guids) if a.guids else None, _host_color(tts), opts)
    print_result(res)
    if not opts.upload and res.cards_skinned:
        print("NOTE: --no-upload: the Magic faces use file:// images that only this computer can see.")
    return 0 if res.ok else 1


def _player_opts(a):
    from wgtts.players import PlayerOptions
    return PlayerOptions(cache_dir=_cache_dir(a), cloud_folder=a.players_folder, name_prefix=a.name_prefix,
                         include_no_art=getattr(a, "include_no_art", False), upload=not a.no_upload, allow_file_urls=a.allow_file_urls,
                         only_skinner=a.only_skinner or None)


def cmd_watch(a) -> int:
    from wgtts import progress
    from wgtts.mtg.pipeline import watch
    from wgtts.ttscli import TTS
    try:
        watch(TTS(), _pipeline_opts(a), log=progress.log,
              players=None if a.no_imports else _player_opts(a), tag_lookup=not a.no_tag_lookup,
              only_skinner=a.only_skinner or None)
    except KeyboardInterrupt:
        progress.console.clear_status()
        print("\nStopped watching. (The in-game button now skins Magic decks and imports collections only "
              "while `watch` runs.)")
        # a player import may still be downloading art in background threads: print nothing more
        # and exit now instead of waiting for them (every file write is atomic)
        progress.console.mute()
        sys.stdout.flush()
        sys.stderr.flush()
        os._exit(0)
    return 0


def cmd_players(a) -> int:
    from wgtts import players as P
    cache = _cache_dir(a)
    if a.pcmd == "list":
        rows = P.list_players(cache)
        if not rows:
            print("No saved players.")
            return 0
        table = [("NAME", "STEAM ID", "CARDS", "SHEETS", "IMPORTED")]
        for e in rows:
            table.append((str(e.get("name") or "Player"), e["steam_id"], f"{int(e.get('count') or 0):,}",
                          str(int(e.get("sheets") or 0)), str(e.get("imported") or e.get("built") or "-")))
        w = [max(len(r[i]) for r in table) for i in range(5)]
        for r in table:
            print("  ".join(c.ljust(w[i]) if i < 4 else c for i, c in enumerate(r)).rstrip())
        print(f"\n{len(rows)} saved player(s); data in {cache / 'players'}")
        return 0
    if a.pcmd == "forget":
        sid, e = P.find_player(cache, a.who)
        name = str(e.get("name") or "Player")
        if not a.yes:
            if not sys.stdin.isatty():
                raise WGTTSError("Add --yes to forget a player when not running in a terminal.")
            if input(f"Forget {name}? [y/N] ").strip().lower() not in ("y", "yes"):
                print("Nothing changed.")
                return 1
        info = P.forget(cache, sid)
        cleared = _clear_on_table(sid, a)
        n = info["sheets"]
        print(f"Forgot {name}. Their {n} uploaded sheet(s) stay in your TTS cloud folder "
              f"'{info['cloud_folder']}' (cloud links keep working even after deleting files). To delete them: in "
              "TTS open Modding > Assets.")
        if cleared:
            print(f"Removed them from {cleared} Skinner(s) on the table.")
        print("A saved TTS game made earlier keeps its own copy until you save it again.")
        return 0
    # attach
    from wgtts.ttscli import TTS
    tts = TTS()
    tts.require_ready(host=True)
    opts = P.PlayerOptions(cache_dir=cache, only_skinner=a.only_skinner or None)
    saved = P.list_players(cache)
    if not saved:
        print("No saved players.")
        return 0
    n = P.attach_all(tts, opts, None)
    print(f"{len(saved)} saved player(s); {n} sent to the table (0 uploads), the others were already there.")
    return 0


def _tags_file(a) -> tuple[Path, str, dict]:
    """(collection file, lang, {id: title}) for the `tags` commands. Never decodes a backup."""
    from wgtts import wikitags
    from wgtts.mtg.pipeline import PipelineOptions, collection_file, scan_collection
    f = collection_file(PipelineOptions(cache_dir=_cache_dir(a), lang=a.lang,
                                        collection=Path(a.collection) if a.collection else None))
    if f is not None and not a.collection:          # only English cards have tags, whatever was built last
        en = f.with_name("collection_en.json")
        f = en if en.is_file() else f
    if f is None:
        raise WGTTSError("No collection yet. Run `wikigacha_tts.py build` first.")
    lang, titles, _ = scan_collection(f)
    if not titles:
        raise WGTTSError(f"{f} has no cards.")
    if lang not in wikitags.LANGS:
        raise WGTTSError(f"Wikipedia tags are only available for English cards; {f.name} is '{lang}'.")
    return f, lang, titles


def cmd_tags(a) -> int:
    return {None: _tags_stats, "update": _tags_update, "card": _tags_card, "find": _tags_find}[a.tcmd](a)


def _tags_stats(a) -> int:
    from wgtts import wikitags
    from wgtts.mtg.pipeline import scan_collection, tag_eta
    f, lang, titles = _tags_file(a)
    art = set(scan_collection(f)[2])
    st = wikitags.tag_stats(_cache_dir(a), lang, titles, has_art=art.__contains__)
    print(f"{f.name}: {st['total']:,} cards, {len(art):,} with a picture")
    left = st["not_looked_up"]
    print(f"Looked up on Wikipedia: {st['looked_up']:,}" + (
        f"; not yet: {left:,} (`wikigacha_tts.py tags update`, {tag_eta(left)})" if left else " (all of them)"))
    if not st["looked_up"]:
        return 0
    rows = [("COLOR", "EXACT THEME", "WITH PICTURE", "WIDER THEME", "WITH PICTURE")]
    for c in wikitags.COLORS:
        n = st["colors"][c]
        rows.append((wikitags.COLOR_NAMES[c], *(f"{n[k]:,}" for k in ("exact", "exact_art", "wider", "wider_art"))))
    w = [max(len(r[i]) for r in rows) for i in range(5)]
    print()
    for r in rows:
        print(r[0].ljust(w[0]) + "".join("  " + r[i].rjust(w[i]) for i in range(1, 5)))
    print(f"\nNo color: {st['no_color']:,}; about a person without a color: {st['people']:,}. "
          "A card that suits two colors equally counts in both.")
    print("\nWhich cards they go on (see FILTERS.md):")
    for kind, (about, where) in wikitags.KINDS.items():
        print(f"  {st['kinds'][kind]:>6,}  about {about}: {'first' if kind in wikitags.SOFT_KINDS else 'only'} on {where}")
    return 0


def _tags_update(a) -> int:
    from wgtts.mtg.pipeline import TAGS_BUSY, lookup_tags_now, tag_targets
    from wgtts.players import collection_files
    cache = _cache_dir(a)
    files = collection_files(cache)
    try:
        files.insert(0, _tags_file(a)[0])
    except WGTTSError:
        if a.collection or not tag_targets(files)[0]:
            raise
        print("You have no English collection, so this only looks up your saved players' cards.")
    up = lookup_tags_now(cache, *tag_targets(files), refetch=a.refetch)
    if up.stopped:
        return 130
    return 1 if up.error and (up.error != TAGS_BUSY or a.refetch) else 0


def _tags_card(a) -> int:
    from wgtts.mtg.pipeline import SkinnerLink, _info_cards, _int, article_lines, info_lines
    from wgtts.ttscli import TTS, LuaError
    tts = TTS()
    tts.require_ready(host=True)
    color = _host_color(tts)
    link = SkinnerLink(tts)
    if not color:
        color = link.selection("")[0]
    link.find()                                     # (says what is wrong if there is none)
    r = None
    for s in link.find_all():                       # an older Skinner may lie next to the new one
        if not s["mtg"]:
            continue
        link.guid = s["guid"]
        try:
            r = link.call("wgApiCardInfo", {"color": color, "quiet": True}, 60, required=False)
        except LuaError:
            continue
        if isinstance(r, dict):
            break
    if not isinstance(r, dict):
        raise WGTTSError("The Skinner on the table is too old for this. Rebuild it with "
                         "`wikigacha_tts.py build --spawn`.")
    cards = _info_cards(r)
    if cards and not r.get("deck"):
        for i, (cid, title, lang) in enumerate(cards[:20]):
            print(("\n" if i else "") + "\n".join(article_lines(_cache_dir(a), cid, title, lang, max_tags=None)))
            print(f"https://{lang}.wikipedia.org/?curid={cid}")
        if _int(r.get("distinct")) > 20:
            print(f"\n... and {_int(r['distinct']) - 20} more; select fewer cards to see them.")
    elif cards:
        # a deck: counts only, in the terminal too (its order and contents stay secret)
        print("\n".join(info_lines(r, _cache_dir(a))))
    for key, text in (("plain", "not skinned"), ("face_down", "face-down (turn face up first)"),
                      ("hidden", "in another player's hand or a hidden zone"),
                      ("unknown", "skinned, but the article can't be told")):
        if _int(r.get(key)):
            print(f"Left out: {_int(r[key])} {text}")
    if _int(r.get("down_decks")):
        print(f"Face-down deck: {_int(r.get('down_skinned'))} skinned card(s). Turn it face up, or take a card out, "
              "to see tags.")
    if not cards and not any(_int(r.get(k)) for k in ("down_decks", "plain", "face_down", "hidden", "unknown")):
        raise WGTTSError("Nothing is selected. Select (highlight) skinned cards in the game first."
                         + (" (Only cards and decks have tags.)" if _int(r.get("other")) else ""))
    return 0


def _tags_find(a) -> int:
    from wgtts import wikitags
    from wgtts.mtg.pipeline import load_tags, scan_collection
    f, lang, titles = _tags_file(a)
    record, affinities = load_tags(_cache_dir(a), lang)
    art = set(scan_collection(f)[2])
    word = " ".join(" ".join(a.word).split()).casefold()
    if not word:
        raise WGTTSError("Give a word to look for.")
    hits = []
    for cid, title in titles.items():
        e = record.get(cid) or {"d": "", "p": []}
        tags = [t for t in e["p"] if word in t.casefold()]
        if tags or word in title.casefold() or word in e["d"].casefold():
            hits.append((title, cid, e["d"], tags))
    for title, cid, desc, tags in sorted(hits, key=lambda h: (h[0].casefold(), h[1]))[:None if a.all else 50]:
        aff = affinities.get(cid)
        color = ("not looked up yet" if aff is None else
                 " or ".join(wikitags.COLOR_NAMES[c] for c in aff.colors)
                 + (" (exact)" if aff.level == wikitags.EXACT else " (wider)") if aff.colors else "no color")
        print(f"{title}{' - ' + desc if desc else ''}\n    {color}{'' if cid in art else '; no picture'}"
              + (f"; tags: {', '.join(tags)}" if tags else ""))
    n = len(hits)
    left = sum(1 for i in titles if i not in record)
    print(f"{n:,} of {len(titles):,} cards match" + (" (the first 50 shown; --all shows every one)"
                                                     if n > 50 and not a.all else "")
          + (f". {left:,} cards have no tags yet, so only their titles were searched." if left else "."))
    return 0 if n else 1


def _clear_on_table(sid: str, a) -> int:
    """Best effort: drop a forgotten player from every multiplayer Skinner on the table."""
    try:
        from wgtts.mtg.pipeline import SkinnerLink
        from wgtts.ttscli import TTS
        tts = TTS()
        st = tts.status()
        if st.get("phase") != "ready":
            return 0
        n = 0
        for f in SkinnerLink(tts).find_all():
            if not f.get("mp") or (getattr(a, "only_skinner", None) and f["guid"] != a.only_skinner):
                continue
            r = SkinnerLink(tts, f["guid"]).clear_player(sid)
            n += bool(isinstance(r, dict) and r.get("removed"))
        return n
    except Exception:  # noqa: BLE001 - TTS not running etc.: the cache is already updated
        return 0


def _cache_dir(a) -> Path:
    return Path(a.cache_dir).expanduser() if getattr(a, "cache_dir", None) else CACHE_DIR


def cmd_restore(a) -> int:
    from wgtts.build import call_skinner
    from wgtts.ttscli import TTS
    tts = TTS()
    if a.guids:
        from wgtts.mtg.pipeline import SkinnerLink
        tts.require_ready(host=True)
        link = SkinnerLink(tts)
        link.find(require_mtg=False)
        from wgtts.mtg.pipeline import read_url_history
        try:
            link.add_known(read_url_history(_cache_dir(a) / "mtg"))   # recognise every skin made on this PC
        except WGTTSError:
            pass
        rep = link.restore(list(a.guids), _host_color(tts), False)
        r = {"report": rep}
    else:
        r = call_skinner(tts, "restore", _cache_dir(a))
    _print_report(r)
    rep = r.get("report")
    return 0 if not isinstance(rep, dict) or rep.get("ok", True) else 1


def cmd_status(a) -> int:
    from wgtts.ttscli import TTS, TTSError
    ok = True
    try:
        tts = TTS()
        print(f"TTS tool:   {tts.binary}")
        st = tts.status()
        print(f"TTS game:   phase {st.get('phase')}, authority {st.get('authority')}, "
              f"table {st.get('tableId') or '-'}")
        if st.get("phase") == "ready":
            try:
                n = tts.lua_run(
                    'local n=0 for _,o in ipairs(getAllObjects()) do local ok,g=pcall(function() '
                    'return o.getGMNotes() end) if ok and g=="wikigacha-skinner" then n=n+1 end end return n', 20)
                print(f"On table:   {n} WikiGacha Skinner(s)")
                if n:
                    _status_skinner(tts)
            except TTSError as e:
                print(f"On table:   (can't check: {e})")
    except TTSError as e:
        ok = False
        print(f"TTS:        {e}")
    m = _newest_manifest()
    if m is not None and m.is_file():
        try:
            d = json.loads(m.read_text(encoding="utf-8"))
            sheets = d.get("sheets") or []
            up = sum(1 for s in sheets if s.get("url"))
            print(f"Build:      {len(d.get('cards') or {})} '{d.get('lang')}' cards on {len(sheets)} sheets "
                  f"({up} uploaded), render {d.get('render_version')}")
            print(f"            back {'uploaded' if (d.get('back') or {}).get('url') else 'not uploaded'}, "
                  f"logo {'uploaded' if (d.get('logo') or {}).get('url') else 'not uploaded'}")
        except (OSError, ValueError) as e:
            print(f"Build:      manifest unreadable ({e})")
    else:
        print("Build:      none yet (run `wikigacha_tts.py build`)")
    _status_mtg()
    return 0 if ok else 1


def _status_skinner(tts) -> None:
    from wgtts.mtg.pipeline import SkinnerLink
    from wgtts.ttscli import TTSError
    try:
        link = SkinnerLink(tts)
        link.find(require_mtg=False)
        info = link.info()
    except TTSError as e:
        print(f"Skinner:    (can't read: {e})")
        return
    if "mtg_known" not in info:
        print("Skinner:    no Magic support (old version: run `wikigacha_tts.py build --spawn`)")
        return
    age = info.get("watch_age")
    try:
        age = float(age)
    except (TypeError, ValueError):
        age = -1.0
    helper = (f"online (polled {age:.0f}s ago)" if 0 <= age <= 6 else
              "offline (run `wikigacha_tts.py watch` for the in-game button)")
    print(f"Skinner:    {info.get('count', '?')} WikiGacha cards baked, {info.get('mtg_known')} known Magic sheet(s); "
          f"helper {helper}")
    if info.get("mp") == 1:
        from wgtts.players import list_players
        saved = list_players(CACHE_DIR)
        names = ", ".join(str(e.get("name") or "Player") for e in saved[:8]) + (", ..." if len(saved) > 8 else "")
        print(f"Players:    {len(saved)} saved" + (f" ({names})" if saved else "")
              + f"; on the table: {int(info.get('players') or 0)}")


def _status_mtg() -> None:
    colls = sorted(CACHE_DIR.glob("collection_*.json"))
    if colls:
        for c in colls:
            try:
                d = json.loads(c.read_text(encoding="utf-8"))
                cards = d.get("cards") or []
                art = sum(1 for x in cards if isinstance(x, dict) and x.get("art"))
                print(f"Collection: {c.name}: {len(cards)} cards ({art} with art), built {d.get('built')}")
            except (OSError, ValueError) as e:
                print(f"Collection: {c.name} unreadable ({e})")
    else:
        print("Collection: no cache yet (`build` writes it; `skin`/`watch` would decode the backup instead)")
    mdir = CACHE_DIR / "mtg"
    try:
        hist = json.loads((mdir / "url_history.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        hist = []
    faces = len(list((mdir / "faces").glob("*.png"))) if (mdir / "faces").is_dir() else 0
    sheets = len(list((mdir / "sheets").glob("*.jpg"))) if (mdir / "sheets").is_dir() else 0
    print(f"Magic:      {faces} rendered face(s), {sheets} sheet(s) cached, {len(hist)} sheet URL(s) in history")


def main(argv=None) -> int:
    from wgtts import platform_paths
    platform_paths.configure_stdio()
    ap = argparse.ArgumentParser(description="Skin Tabletop Simulator decks with your WikiGacha collection.",
                                 formatter_class=argparse.RawDescriptionHelpFormatter, epilog=__doc__.split("Usage:")[1])
    sub = ap.add_subparsers(dest="cmd", required=True)
    b = sub.add_parser("build", help="render + upload card sheets and write the WikiGacha Skinner object")
    b.add_argument("--backup", metavar="FILE", help="a .wgbak file (default: newest in Exports/)")
    b.add_argument("--object-name", default=None, metavar="NAME",
                   help=f"name of the object and its Saved Objects file (default: '{DEFAULT_OBJECT_NAME}', "
                        f"or '{LOCAL_OBJECT_NAME}' with --no-upload)")
    b.add_argument("--spawn", action="store_true", help="also put the Skinner on the current table")
    b.add_argument("--no-upload", action="store_true",
                   help="render only; the object uses file:// URLs (works only on this computer)")
    b.add_argument("--rebuild", action="store_true", help="reshuffle all cards onto new sheets")
    b.add_argument("--include-no-art", action="store_true",
                   help="also put cards without a picture on the sheets (default: only cards with art)")
    b.add_argument("--prune-cloud", action="store_true",
                   help="after a successful build, delete this tool's old sheet files that the new build "
                        "doesn't use from the cloud folder")
    b.add_argument("--no-tags", action="store_true",
                   help="don't look up new articles' Wikipedia tags at the end (color matching for Magic decks)")
    b.add_argument("--limit", type=int, metavar="N", help="only the first N cards (testing)")
    b.add_argument("--cloud-folder", default="WikiGacha", metavar="NAME", help="TTS cloud folder (default: %(default)s)")
    b.add_argument("--preview", type=int, default=0, metavar="N",
                   help="also write N single card faces to .wgtts-cache/previews/")
    b.add_argument("--lang", choices=["en", "es", "fr", "pt", "zh", "jp"],
                   help="which collection to use if the backup has several (default: the biggest)")
    b.add_argument("--name-prefix", default="", help=argparse.SUPPRESS)        # tests: zz_wgtest_
    b.add_argument("--saved-objects-dir", default=None, help=argparse.SUPPRESS)  # tests
    b.add_argument("--cache-dir", default=None, help=argparse.SUPPRESS)          # tests
    def folder_name(v):
        if not re.fullmatch(r"[A-Za-z0-9]+(/[A-Za-z0-9]+)*", v or ""):
            raise argparse.ArgumentTypeError("use letters and digits only (TTS rejects other characters)")
        return v

    def mtg_opts(p):
        p.add_argument("--guids", nargs="+", metavar="G", help="these objects instead of the host's selection"
                       if p.prog.endswith("skin") else argparse.SUPPRESS)
        p.add_argument("--no-upload", action="store_true",
                       help="don't upload: Magic faces use file:// images (only this computer sees them)")
        p.add_argument("--cloud-folder", type=folder_name, default="WikiGachaMTG", metavar="NAME",
                       help="TTS cloud folder for Magic sheets (default: %(default)s)")
        p.add_argument("--seed", type=int, metavar="N", help="repeatable WikiGacha card choice")
        p.add_argument("--random", action="store_true",
                       help="pick articles for Magic cards at random instead of by the card's color")
        p.add_argument("--lang", choices=["en", "es", "fr", "pt", "zh", "jp"], help="collection language")
        p.add_argument("--collection", metavar="FILE", help=argparse.SUPPRESS)   # tests: any collection JSON
        p.add_argument("--backup", metavar="FILE", help=argparse.SUPPRESS)       # no-cache fallback backup
        p.add_argument("--name-prefix", default="", help=argparse.SUPPRESS)       # tests: zz_wgtest_
        p.add_argument("--cache-dir", default=None, help=argparse.SUPPRESS)       # tests

    mtg_opts(sub.add_parser("skin", help="skin the host's selected decks/cards (Magic decks stay playable "
                                         "Magic cards)"))
    w = sub.add_parser("watch", help="host helper: lets the in-game 'Skin selected' button skin Magic decks and "
                                     "players import their own collection (Ctrl+C to stop)")
    mtg_opts(w)
    w.add_argument("--players-folder", type=folder_name, default="WikiGachaPlayers", metavar="NAME",
                   help="TTS cloud folder for players' imported card sheets (default: %(default)s)")
    w.add_argument("--no-imports", action="store_true", help="don't accept 'Import my collection' requests")
    w.add_argument("--no-tag-lookup", action="store_true",
                   help="don't look up new articles' Wikipedia tags in the background")
    w.add_argument("--include-no-art", action="store_true",
                   help="players' imports also put cards without a picture on their sheets (default: art only)")
    w.add_argument("--only-skinner", default=None, help=argparse.SUPPRESS)       # tests: one Skinner GUID
    w.add_argument("--allow-file-urls", action="store_true", help=argparse.SUPPRESS)  # tests: file:// backups
    pl = sub.add_parser("players", help="players who imported their own collection (saved on this computer)")
    psub = pl.add_subparsers(dest="pcmd", required=True)
    p1 = psub.add_parser("list", help="list saved players")
    p2 = psub.add_parser("forget", help="forget a saved player (their uploaded sheets stay in your TTS cloud)")
    p2.add_argument("who", metavar="WHO", help="Steam ID or name (as `players list` shows it)")
    p2.add_argument("--yes", action="store_true", help="don't ask")
    p3 = psub.add_parser("attach", help="send every saved player to the Skinner(s) on the table now (no uploads)")
    p3.add_argument("--only-skinner", default=None, metavar="GUID", help="only this Skinner")
    for x in (p1, p2, p3):
        x.add_argument("--cache-dir", default=None, help=argparse.SUPPRESS)      # tests
    t = sub.add_parser("tags", help="Wikipedia tags of your cards: counts per Magic color, update, card, find")
    t.set_defaults(lang=None, collection=None, cache_dir=None, refetch=False, all=False)
    tsub = t.add_subparsers(dest="tcmd")
    t1 = tsub.add_parser("update", help="look up the articles that weren't looked up yet (yours and saved players')")
    t1.add_argument("--refetch", action="store_true", help="ask Wikipedia again about every article")
    t2 = tsub.add_parser("card", help="article, tags and color of the skinned cards you selected in TTS")
    t3 = tsub.add_parser("find", help="your cards whose title, description or tags contain WORD (offline)")
    t3.add_argument("word", metavar="WORD", nargs="+")
    t3.add_argument("--all", action="store_true", help="show every match (default: the first 50)")
    for x in (t, t1, t2, t3):       # (SUPPRESS: a subcommand must not reset what stood before it)
        x.add_argument("--lang", choices=["en"], default=argparse.SUPPRESS, help=argparse.SUPPRESS)
        x.add_argument("--collection", metavar="FILE", default=argparse.SUPPRESS, help=argparse.SUPPRESS)  # tests
        x.add_argument("--cache-dir", default=argparse.SUPPRESS, help=argparse.SUPPRESS)                   # tests
    r = sub.add_parser("restore", help="restore the host's selected decks/cards (generic and Magic skins)")
    r.add_argument("--cache-dir", default=None, help=argparse.SUPPRESS)          # tests
    r.add_argument("--guids", nargs="+", metavar="G", help="these objects instead of the host's selection")
    sub.add_parser("status", help="TTS connection and build summary")
    a = ap.parse_args(argv)
    if getattr(a, "limit", None) is not None and a.limit < 1:
        ap.error("--limit must be at least 1")
    if getattr(a, "preview", 0) < 0:
        ap.error("--preview must be >= 0")

    from wgtts import platform_paths

    def _on_term(*_):
        raise KeyboardInterrupt
    platform_paths.install_term_handler(_on_term)
    try:
        if a.cmd == "build":
            return cmd_build(a)
        if a.cmd == "skin":
            return cmd_skin(a)
        if a.cmd == "watch":
            return cmd_watch(a)
        if a.cmd == "restore":
            return cmd_restore(a)
        if a.cmd == "players":
            return cmd_players(a)
        if a.cmd == "tags":
            return cmd_tags(a)
        return cmd_status(a)
    except KeyboardInterrupt:
        print("\nInterrupted. Progress is saved; run the same command again to resume.", file=sys.stderr)
        sys.stdout.flush()
        sys.stderr.flush()
        # exit now instead of waiting for in-flight art downloads to time out (every
        # file write is atomic, so nothing is left half-written)
        os._exit(130)
    except (WGTTSError, OSError) as e:
        from wgtts import progress
        progress.console.clear_status()      # never glue the error onto a progress line
        print(f"error: {e}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
