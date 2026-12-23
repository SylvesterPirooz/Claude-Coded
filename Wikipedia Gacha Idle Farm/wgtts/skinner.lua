--[[
WikiGacha Skinner -- Tabletop Simulator object script.

Select ("highlight") decks or cards, then click "Skin selected": every card gets a
random card from your WikiGacha collection as its name, description and face.
Gameplay data is untouched: card count, order, GUIDs, backs, tags, scripts, notes
and hidden-info settings stay as they were. Each card's original look is kept as
an alternate State (state 2), so a player can flip back (state keys or the
right-click States menu). "Restore selected" puts the original faces back; where
the card is, which way up, lock, tags and notes stay as they are now.

Cards in a player's hand are skipped. A WikiGacha face is recognised by its
reserved CustomDeck key (7000-7999) AND a sheet URL baked into this object
(current or earlier builds), so a deck that natively uses those keys is left alone.

The collection data (sheet URLs, names, descriptions) is baked into this object's
saved state by `wikigacha_tts.py build`; nothing is downloaded by this script.

External API (for `wikigacha_tts.py skin|restore`, via `tts lua call` on this
object's GUID, or obj.call from Global):
  wgApiSkin({guids={...}, color="White", quiet=false})    -> report table
  wgApiRestore({guids={...}, color="White", quiet=false}) -> report table
  wgApiSkinSelected({color="White"}) / wgApiRestoreSelected({color="White"})
  wgApiInfo()                                              -> {v,built,count,sheets}
Report: {ok, action, skinned, restored, skipped, objects={{guid,new_guid,name,type,
  cards,changed,skipped,sheets,notes={...}}...}, messages={...}}

MTG mode (playable Magic cards; faces rendered by `wikigacha_tts.py skin|watch`):
  wgApiDescribe({guids={...}})            -> {token, len, objects}   (JSON text, ASCII only)
  wgApiReadChunk({token, offset, size})   -> string (offset 1-based, size <= 150000)
  wgApiPutChunk({token, data})            -> {ok, len}               (appends)
  wgApiApplyMtg({token, color, quiet})    -> report (action="mtg")
  wgApiPoll({})                           -> {{id,color,guids,action}...}  (empty -> {})
  wgApiRequestDone({id, color, messages}) -> {ok}
  wgApiGenericSkin({guids, color, quiet}) -> report (the generic skin)
  wgApiDropToken({token})                 -> {ok}
An MTG-skinned card with original states 1..N has 2N states: 1..N are the skins
(a state without a skin is a copy of its original), N+1..2N are the originals.
Its skinned faces use CustomDeck keys 8000-8999 with key % 10 == N, on a sheet URL
listed in this object's known MTG URLs (baked "mtg_known" + every applied sheet).

Multiplayer (players use their own WikiGacha collection; needs the host's helper,
`wikigacha_tts.py watch`, running in the HOST's terminal; players run nothing):
  "Import my collection" (button / right-click menu): the clicking player gets three
  dialogs (only they see them): Modding > Assets upload steps, paste the link of their uploaded
  .wgbak, their backup passphrase. The request is queued for the helper WITHOUT the
  passphrase; the passphrase stays in a memory-only table until the helper takes it
  once (wgApiTakeImport). It is never saved, logged, broadcast or returned elsewhere.
  wgApiPoll entries: skin {id,color,guids,action="skin",steam_id};
                     import {id,color,action="import",steam_id,steam_name,url}
  wgApiTakeImport({id})                  -> {ok,id,passphrase,url,steam_id,steam_name,color} once,
                                            else {ok=false,error="expired"}
  wgApiImportDone({id, ok, text})        -> {ok, delivered}   (text to that player)
  wgApiNotify({steam_id?|color?, text})  -> {ok, delivered}   (private milestone message)
  wgApiPutChunk({token="pl...", data}) then wgApiSetPlayer({token, steam_id})
                                         -> {ok,steam_id,count,sheets,hash,persisted[,unchanged]}
                                            or {ok=false,error}
  wgApiClearPlayer({steam_id})           -> {ok, removed}
  wgApiListPlayers({})                   -> {{steam_id,name,count,sheets,built,hash,persisted}...}
  wgApiAddKnownGeneric({urls<=150})      -> {ok, added, known_extra}
  wgApiGenericSkin / wgApiSkin / wgApiSkinSelected accept steam_id (else the colour's
  Player.steam_id is used); a player with an imported collection gets their own cards,
  everyone else the host's baked collection. Reports carry collection="player"|"host".
  wgApiInfo() also returns mp=1, players, persisted.
  Test hooks: wgApiImportStart({color}), wgApiSetHeartbeat({age}),
              wgApiTestSetSteamId({color, steam_id|nil}), wgApiTestTimeouts({queue, secret}).
  wgApiInfo().imports = {queued, inflight, secrets, dialogs} (counts only).
  Player payload: {"v":1,"steam_id","name","lang","built","count","hash",
                   "sheets":[{url,w,h,cards:[{i,n,d}]}]}  (ASCII JSON)

Card info (what article a skinned card shows, its tags and Magic color):
  Chat, for the cards that player has selected (case and spaces don't matter; the command
  itself is kept out of the chat and only that player sees the answer):
    !wg tags   article, short description, tags, color and why   (needs the host's helper;
               without it: title + Wikipedia address + a hint)
    !wg link   the article's Wikipedia address                    (works without the helper)
    !wg skin / !wg restore   the two buttons
    !wg help   the list (also the answer to an unknown command)
  "Card tags" in the right-click menu = !wg tags. With several Skinners on the table one of them
  answers (the lowest GUID; see chatLeader). All other chat passes through untouched.
  Hidden information stays hidden: nothing is said about a face-down card, or a card in another
  player's hand or hidden zone; a deck only ever gives totals, never names, and a face-down deck
  only the number of skinned cards (its colors would tell what is in it, or what was just drawn).
  Only asked when the helper polls with info=true (one from before this feature doesn't know it).
  wgApiPoll entry: info {id,color,action="info",steam_id,deck,total,distinct,cards={{id,title,n,lang}...}}
    cards: at most 200 distinct articles (n = copies, lang = the Wikipedia it is on, "en"). More than that: an even sample, and
    `distinct` / `total` are the real numbers of articles / cards. deck=true: a deck is part of the
    selection, so the answer may only hold totals; the cards are then sorted by id (no deck order).
    Answer with wgApiRequestDone({id, color, steam_id, messages}), as for a skin. Those
    messages are plain text: [ ] become ( ) because article text could look like BBCode.
  wgApiCardInfo({guids?, color, quiet})  -> {ok, deck, total, distinct, seen, ids={...},
      cards={{id,title,n,url}...}, face_down, hidden, plain, unknown, other, down_decks, down_skinned,
      messages={...}[, request]}
    guids: default the colour's selection. quiet=true only returns the data; otherwise it also
    does what !wg tags does for that colour. face_down / hidden / plain / unknown count what was
    left out (face-down decks: down_decks, with down_skinned skinned cards in them): face-down cards, cards in someone else's hand or hidden zone, cards that aren't
    skinned, skins whose article can't be told. For the host's tools, not for players: with
    deck=true the caller must not show the list to anyone.

Saved state (onSave / script_state):
  - no players and no extra known URLs: the baked JSON exactly as built (old format);
  - otherwise {"wgmp":1,"blen":<#base>,"base":<baked JSON, verbatim>,
               "players":[<payload text as a JSON string>...],"known_extra":[urls]}.
  Limits: player data is kept newest import first up to 4,000,000 characters in total
  (roughly one 7,000-card collection plus a small one); players that don't fit are
  memory-only and the host's helper re-attaches them from its cache. known_extra keeps
  the last 20,000 player sheet URLs (so restore still recognises old player skins).
]]

local KEY_MIN, KEY_MAX = 7000, 7999
local MTG_MIN, MTG_MAX = 8000, 8999
local KNOWN_MTG = {}      -- set of MTG sheet URLs (baked + applied)
local MTG_LIST = {}       -- the same, in order (persisted by onSave)
local MTG_BAKED = 0       -- how many of MTG_LIST came from the baked state
local LAST_POLL = nil     -- Time.time of the watcher's last wgApiPoll
local POLL_INFO = false   -- that watcher answers info requests (!wg tags)
local QUEUE = {}          -- pending watch requests
local REQ_N = 0
local TOKENS = {}         -- describe results: token -> JSON text
local TOKEN_ORDER = {}
local PUTS = {}           -- apply plans being uploaded: token -> {parts}
local PUT_ORDER = {}
local INFLIGHT = {}       -- watch requests handed to the watcher: id -> {t, color}
local QUEUE_MAX_AGE = 60  -- seconds a queued request may wait for a watcher
local STATUS_BTN = nil    -- button index of the "Magic helper" label
local STATUS_ON = nil
local STATE_JSON = ""
local WG = nil            -- decoded baked data, or nil
local SHEETS = {}         -- usable sheets: {url,w,h,cards={{i,n,d}...}}
local TOTAL = 0           -- usable card count
local KNOWN = {}          -- FaceURLs of every WikiGacha sheet this build knows (current + older builds)
local ACTIVE_BACK = nil   -- back for built-in cards in the running skin (WG.back)

-- multiplayer
local PLAYERS = {}        -- steam_id -> {name,lang,built,count,hash,sheets,total,raw,enc,t}
local PLAYER_T = 0        -- import order counter (newest = highest)
local PERSISTED = {}      -- steam_id -> true when that player is in FULL_STATE
local KNOWN_EXTRA = {}    -- player sheet URLs (current + historical), insertion order
local KNOWN_EXTRA_SET = {}
local FULL_STATE = nil    -- saved-state text when players / KNOWN_EXTRA exist (else STATE_JSON)
local IMPORT_DIALOG = {}  -- color -> {step, steam_id, url, t, gen}: dialogs in progress
local DIALOG_GEN = 0
local SECRETS = {}        -- import id -> {passphrase, t, polled}  MEMORY ONLY, never persisted/logged
local IMPORT_INFLIGHT = {}-- import id -> {color, steam_id, steam_name, url, t}: polled, waiting for done
local SID_OVERRIDE = {}   -- test hook: color -> steam_id
local PERSIST_MAX = 4000000
local PAYLOAD_MAX = 8000000
local MAX_PLAYER_CARDS = 15000
local KNOWN_EXTRA_KEEP = 20000
local PASS_MIN, PASS_MAX, URL_MAX = 8, 256, 512
local MAX_IMPORTS = 4     -- imports queued or in flight, all players
local SECRET_TTL = 1800   -- seconds an untaken passphrase may wait after the helper polled it
local DIALOG_TTL = 600
local INFO_MAX = 200      -- distinct articles in one info request
local INFO_LINES = 5      -- cards listed by !wg link (and !wg tags without the helper)

-- The fields that make up a card's look. Restore takes only these from the stored
-- original; everything else (position, rotation, lock, tags, notes, script state,
-- hands, ...) stays as it is now, so a card that was moved or turned face down
-- during play stays where and how it is.
local LOOK = { "Nickname", "Description", "CardID", "CustomDeck", "SidewaysCard" }

---------------------------------------------------------------- helpers

local function copy(t)
  if type(t) ~= "table" then return t end
  local r = {}
  for k, v in pairs(t) do r[k] = copy(v) end
  return r
end

local function shuffle(list)
  for i = #list, 2, -1 do
    local j = math.random(i)
    list[i], list[j] = list[j], list[i]
  end
  return list
end

local function keyOf(card)
  local id = tonumber(card and card.CardID)
  if not id then return nil end
  return math.floor(id / 100)
end

local function inRange(k) return k ~= nil and k >= KEY_MIN and k <= KEY_MAX end
local function inMtgRange(k) return k ~= nil and k >= MTG_MIN and k <= MTG_MAX end

-- CustomDeck lookup that accepts integer keys (getData) or string keys (save files)
local function cdGet(cd, key)
  if type(cd) ~= "table" or key == nil then return nil end
  return cd[key] or cd[tostring(key)]
end

-- The CustomDeck entry a card's face comes from: the card's own entry for its key,
-- else the card's only entry, else the deck's entry for its key (decks whose cards
-- carry no CustomDeck of their own). nil for built-in cards.
local function entryOf(card, deckCD)
  if type(card) ~= "table" then return nil end
  local k = keyOf(card)
  local e = cdGet(card.CustomDeck, k)
  if e then return e end
  if type(card.CustomDeck) == "table" then
    local only, n = nil, 0
    for _, v in pairs(card.CustomDeck) do only = v; n = n + 1 end
    if n == 1 then return only end
  end
  return cdGet(deckCD, k)
end

-- Is this face one of our WikiGacha faces? Reserved key AND a sheet URL we baked.
local function isOurFace(card)
  if type(card) ~= "table" or not inRange(keyOf(card)) then return false end
  local e = cdGet(card.CustomDeck, keyOf(card))
  return type(e) == "table" and KNOWN[e.FaceURL] == true
end

-- Is this face one of our MTG faces? A known MTG sheet URL. The key range is not
-- required: TTS renumbers a CustomDeck key that clashes with another object's key
-- (e.g. two decks skinned in different sessions), and the face must stay recognisable.
local function isMtgFace(card)
  if type(card) ~= "table" then return false end
  local k = keyOf(card)
  if k == nil then return false end
  local e = cdGet(card.CustomDeck, k)
  return type(e) == "table" and KNOWN_MTG[e.FaceURL] == true
end

-- card.States as {[int id] = data}; the active state id is the smallest missing id
local function stateMap(card)
  local m = {}
  if type(card.States) == "table" then
    for k, v in pairs(card.States) do
      local n = tonumber(k)
      if n and type(v) == "table" then m[n] = v end
    end
  end
  local active = 1
  while m[active] do active = active + 1 end
  return m, active
end

local function setStates(card, m)
  if next(m) == nil then card.States = nil else card.States = m end
end

--[[ Skinned layout of a card that had n states with state `a` showing:
       state 1 = the WikiGacha face (active), state 2 = the original (state a),
       states 3..n+1 = the card's other states in their old order.
     `a` is kept in the key: key % 10 == a - 1 (a > 10 is stored as 10).
     origIdOf maps a skinned state id (>= 2) back to its original id. ]]
local function origIdOf(sid, a)
  if sid == 2 then return a end
  local j = sid - 2
  if j < a then return j end
  return j + 1
end

-- "active" (skin showing), "flipped" (skin stored as state 1) or nil (not ours)
local function skinStatus(card)
  local m, active = stateMap(card)
  if active == 1 then
    if isOurFace(card) and m[2] and not isOurFace(m[2]) then return "active", m, active end
  elseif m[1] and isOurFace(m[1]) and not isOurFace(card) then
    return "flipped", m, active
  end
  return nil
end

-- Undo our skin on one card's data, in place. Returns true if something changed.
local function restoreCard(card)
  local status, m, active = skinStatus(card)
  if status == nil then return false end
  local newStates = {}
  if status == "active" then
    local a = (keyOf(card) % 10) + 1
    local orig = m[2]
    for sid, v in pairs(m) do
      if sid >= 3 then newStates[origIdOf(sid, a)] = v end
    end
    -- take only the look from the original; keep the card's current everything-else
    for _, f in ipairs(LOOK) do card[f] = copy(orig[f]) end
  else -- flipped: some original state is showing; drop the stored skin (state 1)
    local a = (keyOf(m[1]) % 10) + 1
    local cur = origIdOf(active, a)
    for sid, v in pairs(m) do
      if sid >= 2 then
        local id = origIdOf(sid, a)
        if id ~= cur then newStates[id] = v end
      end
    end
  end
  card.States = nil
  setStates(card, newStates)
  -- TTS adds empty script fields to spawned state data; drop them again
  if card.LuaScript == "" then card.LuaScript = nil end
  if card.LuaScriptState == "" then card.LuaScriptState = nil end
  return true
end

--[[ MTG "N-state mirror" layout. A card's states in id order: the showing state is
     the card itself (its States ignored), the others come from card.States.
     Returns list (list[i] = state table, the showing one is `card` itself) and the
     position of the showing state. ]]
local function orderedStates(card)
  local m, active = stateMap(card)
  local ids = { active }
  for id in pairs(m) do ids[#ids + 1] = id end
  table.sort(ids)
  local list, pos = {}, 1
  for i, id in ipairs(ids) do
    if id == active then list[i] = card; pos = i else list[i] = m[id] end
  end
  return list, pos
end

-- If the card carries an MTG skin: list, pos (as orderedStates) and N; else nil.
local function mtgStatus(card)
  if type(card) ~= "table" or type(card.States) ~= "table" then return nil end
  local list, pos = orderedStates(card)
  local t = #list
  if t < 2 or t % 2 ~= 0 then return nil end
  local n = t / 2
  local found = false
  for i = 1, n do
    if isMtgFace(list[i]) then
      found = true
    elseif isOurFace(list[i]) then
      return nil
    end
  end
  if not found then return nil end
  for i = n + 1, t do
    if isMtgFace(list[i]) or isOurFace(list[i]) then return nil end
  end
  return list, pos, n
end

-- Undo an MTG skin on one card's data, in place: the originals become states 1..N
-- again, showing the original of whichever state is showing now. Only the look
-- fields come from the stored original; everything else stays as it is now.
local function restoreMtg(card)
  local list, pos, n = mtgStatus(card)
  if not list then return false end
  local o = (pos <= n) and pos or (pos - n)
  local newStates = {}
  for j = 1, n do
    if j ~= o then newStates[j] = list[n + j] end
  end
  if pos <= n then
    local orig = list[n + pos]
    for _, f in ipairs(LOOK) do card[f] = copy(orig[f]) end
  end
  card.States = nil
  setStates(card, newStates)
  if card.LuaScript == "" then card.LuaScript = nil end
  if card.LuaScriptState == "" then card.LuaScriptState = nil end
  return true
end

-- Undo whichever skin the card has. Returns "generic", "mtg" or nil.
local function restoreAny(card)
  if restoreMtg(card) then return "mtg" end
  if restoreCard(card) then return "generic" end
  return nil
end

---------------------------------------------------------------- CustomDeck keys

local function sigOf(e)
  if type(e) ~= "table" then return "?" end
  return table.concat({ tostring(e.FaceURL), tostring(e.BackURL), tostring(e.NumWidth), tostring(e.NumHeight),
    tostring(e.BackIsHidden), tostring(e.UniqueBack), tostring(e.Type) }, "|")
end

-- Record every CustomDeck key used anywhere in a data tree: keys[key] = signature
-- of its entry, or "#" when the key is used with different entries / no entry.
local function collectKeys(t, keys, depth)
  depth = depth or 0
  if type(t) ~= "table" or depth > 8 then return end
  local function put(k, sig)
    if k == nil then return end
    local old = keys[k]
    if old == nil then keys[k] = sig elseif old ~= sig then keys[k] = "#" end
  end
  if type(t.CustomDeck) == "table" then
    for key, e in pairs(t.CustomDeck) do put(tonumber(key), sigOf(e)) end
  end
  local k = keyOf(t)
  if k and keys[k] == nil and cdGet(t.CustomDeck, k) == nil then keys[k] = "#" end
  if type(t.States) == "table" then
    for _, v in pairs(t.States) do collectKeys(v, keys, depth + 1) end
  end
  if type(t.ContainedObjects) == "table" then
    for _, v in pairs(t.ContainedObjects) do collectKeys(v, keys, depth + 1) end
  end
end

-- Keys in use by every deck/card/bag on the table, so a new skin key never clashes
-- with another object's key once decks are merged.
local function tableKeys()
  local keys = {}
  for _, o in ipairs(getAllObjects()) do
    local t = o.type
    if t == "Deck" or t == "Card" or t == "Bag" or t == "Infinite" then
      local ok, d = pcall(function() return o.getData() end)
      if ok then collectKeys(d, keys) end
    end
  end
  return keys
end

local function strHash(s)
  local h = 5381
  for i = 1, #s do h = (h * 33 + s:byte(i)) % 1000003 end
  return h
end

-- A key for entry e whose last digit encodes the original active state a (1..10).
-- The same entry always gets the same key (so separately skinned decks agree), and a
-- key already used on the table for a different entry is never taken.
local function keyFor(e, a, keys, base, digit)
  local sig = sigOf(e)
  local j0 = strHash(sig) % 100
  base = base or KEY_MIN
  digit = digit or (a - 1)
  for p = 0, 99 do
    local key = base + ((j0 + p) % 100) * 10 + digit
    local used = keys[key]
    if used == nil or used == sig then
      keys[key] = sig
      return key
    end
  end
  return nil
end

-- A key for an MTG skin entry: hashed over the whole 8000-8999 range (no digit is
-- encoded: N is #states / 2), so separately skinned decks rarely pick the same key.
local function mtgKeyFor(e, keys)
  local sig = sigOf(e)
  local j0 = strHash(sig) % 1000
  for p = 0, 999 do
    local key = MTG_MIN + ((j0 + p) % 1000)
    local used = keys[key]
    if used == nil or used == sig then
      keys[key] = sig
      return key
    end
  end
  return nil
end

---------------------------------------------------------------- card picking

-- Pick the fewest random sheets whose capacity >= n, then sample n (sheet, slot)
-- picks; cards repeat only if the whole collection is smaller than n.
local function pickCards(n)
  local order = {}
  for i = 1, #SHEETS do order[i] = { idx = i, r = math.random(), cap = #SHEETS[i].cards } end
  local fits = {}
  for _, s in ipairs(order) do if s.cap >= n then fits[#fits + 1] = s end end
  local chosen = {}
  if #fits > 0 then
    chosen[1] = fits[math.random(#fits)].idx
  else
    table.sort(order, function(a, b)
      if a.cap ~= b.cap then return a.cap > b.cap end
      return a.r < b.r
    end)
    local cap = 0
    for _, s in ipairs(order) do
      if cap >= n then break end
      chosen[#chosen + 1] = s.idx
      cap = cap + s.cap
    end
  end
  local pool = {}
  for _, si in ipairs(chosen) do
    for slot = 0, #SHEETS[si].cards - 1 do pool[#pool + 1] = { sheet = si, slot = slot } end
  end
  local picks = {}
  if #pool == 0 then return picks, 0 end
  while #picks < n do
    shuffle(pool)
    for _, p in ipairs(pool) do
      if #picks >= n then break end
      picks[#picks + 1] = p
    end
  end
  return picks, #chosen
end

---------------------------------------------------------------- per-object work

-- Rebuild a deck's CustomDeck / DeckIDs from its cards' active faces, keeping the
-- deck's other original entries (never dropping a CustomDeck the deck had).
local function rebuildDeckIndex(data, oldCD)
  local cd, ids = {}, {}
  for i, c in ipairs(data.ContainedObjects) do
    ids[i] = c.CardID
    local k = keyOf(c)
    local e = cdGet(c.CustomDeck, k)
    if k and e then cd[k] = e end
  end
  if type(oldCD) == "table" then
    for key, e in pairs(oldCD) do
      local n = tonumber(key)
      if n and cd[n] == nil and type(e) == "table" and not (inRange(n) and KNOWN[e.FaceURL])
          and not (inMtgRange(n) and KNOWN_MTG[e.FaceURL]) then cd[n] = e end
    end
  end
  data.DeckIDs = ids
  if next(cd) ~= nil then data.CustomDeck = cd else data.CustomDeck = nil end
end

local function cardList(data)
  if type(data.ContainedObjects) == "table" then return data.ContainedObjects, true end
  return { data }, false
end

-- Cards of a deck that only the deck's CustomDeck describes get their own entry,
-- so their back and face are known and survive being skinned and restored.
local function fillCardEntries(data)
  if type(data.ContainedObjects) ~= "table" or type(data.CustomDeck) ~= "table" then return end
  for _, c in ipairs(data.ContainedObjects) do
    local k = keyOf(c)
    if k and cdGet(c.CustomDeck, k) == nil then
      local e = cdGet(data.CustomDeck, k)
      if e then
        if type(c.CustomDeck) ~= "table" then c.CustomDeck = {} end
        c.CustomDeck[k] = copy(e)
      end
    end
  end
end

-- Reskin one object's data in place. Returns info table.
local function skinData(data, keys)
  local info = { changed = 0, skipped = 0, sheets = 0, notes = {}, builtin = 0 }
  local cards, isDeck = cardList(data)
  local oldCD = copy(data.CustomDeck)
  keys = keys or {}
  collectKeys(data, keys)

  fillCardEntries(data)
  -- Re-skinning a skinned card = reroll: restore it in data first.
  for _, c in ipairs(cards) do restoreAny(c) end

  local targets = {}
  for idx, c in ipairs(cards) do
    local e = entryOf(c, oldCD)
    if e and e.UniqueBack == true then
      info.skipped = info.skipped + 1
    else
      targets[#targets + 1] = idx
    end
  end
  if info.skipped > 0 then
    info.notes[#info.notes + 1] = info.skipped .. " card(s) skipped: their sheet uses unique backs per card"
  end
  if #targets == 0 then
    if isDeck then rebuildDeckIndex(data, oldCD) end
    return info
  end

  local picks, nSheets = pickCards(#targets)
  if #picks < #targets then
    info.notes[#info.notes + 1] = "No WikiGacha cards in the baked data"
    return info
  end
  info.sheets = nSheets

  local bakedBack = ACTIVE_BACK
  if bakedBack == nil then bakedBack = WG and WG.back or nil end
  for n, idx in ipairs(targets) do
    local card = cards[idx]
    local pick = picks[n]
    local sheet = SHEETS[pick.sheet]
    local wc = sheet.cards[pick.slot + 1]
    local orig = entryOf(card, oldCD)
    local back, typ
    if orig then
      back = orig.BackURL
      typ = tonumber(orig.Type) or 0
    else
      back = bakedBack
      typ = 0
      info.builtin = info.builtin + 1
    end
    if back == nil or back == "" then back = bakedBack end
    local entry = { FaceURL = sheet.url, BackURL = back, NumWidth = sheet.w, NumHeight = sheet.h,
                    BackIsHidden = true, UniqueBack = false, Type = typ }

    local m, active = stateMap(card)
    local key = keyFor(entry, math.min(active, 10), keys)
    if not key then
      info.notes[#info.notes + 1] = "ran out of free CustomDeck keys"
      break
    end

    -- the original look (with its own states) moves behind the skin, as state 2
    local o = copy(card)
    o.States = nil
    o.GUID = card.GUID
    local ids = {}
    for id in pairs(m) do ids[#ids + 1] = id end
    table.sort(ids)
    local newStates = { [2] = o }
    for j, id in ipairs(ids) do newStates[j + 2] = m[id] end

    card.Nickname = wc.n or ""
    card.Description = wc.d or ""
    card.CardID = key * 100 + pick.slot
    card.CustomDeck = { [key] = entry }
    card.SidewaysCard = false
    card.States = newStates
    info.changed = info.changed + 1
  end
  if info.builtin > 0 then
    info.notes[#info.notes + 1] = info.builtin .. " built-in card(s) now use the WikiGacha back - skin every "
      .. "card of that deck together (including cards in hands and discards), or the skinned ones can be "
      .. "told apart face down"
  end
  if isDeck then rebuildDeckIndex(data, oldCD) end
  return info
end

local function restoreData(data)
  local info = { changed = 0, skipped = 0, sheets = 0, notes = {} }
  local cards, isDeck = cardList(data)
  local oldCD = copy(data.CustomDeck)
  for _, c in ipairs(cards) do
    if restoreAny(c) then info.changed = info.changed + 1 end
  end
  if isDeck and info.changed > 0 then rebuildDeckIndex(data, oldCD) end
  return info
end

-- Replace obj with an object spawned from data. If that fails, put the untouched
-- object (`before`) back. Returns new object (or nil) and an error text.
-- The Player object of a colour, or nil. Never raises: TTS raises for "Grey" when nobody
-- spectates and for unknown colour names, and that error must not abort a caller halfway.
local function playerOf(color)
  if type(color) ~= "string" or color == "" then return nil end
  local ok, p = pcall(function() return Player[color] end)
  if ok and p ~= nil then return p end
  return nil
end

local function respawn(obj, data, before, color, reselect)
  obj.destruct()
  local ok, o = pcall(spawnObjectData, { data = data })
  if not ok or o == nil then
    local err = ok and "spawn returned nothing" or tostring(o)
    local ok2, o2 = pcall(spawnObjectData, { data = before })
    if ok2 and o2 then return nil, err .. " (the original was put back unchanged)" end
    return nil, err .. " (could not put the original back either)"
  end
  if reselect and playerOf(color) then pcall(function() o.addToPlayerSelection(color) end) end
  return o, nil
end

local function rewind()
  if type(storeRewindState) == "function" then
    pcall(storeRewindState, function() end)
  end
end

-- GUIDs of objects in any player's hand -> that player's colour (those are skipped:
-- respawning them would drop them face up on the table).
local function handGuids()
  local set = {}
  local ok, colors = pcall(function() return Player.getAvailableColors() end)
  if not ok or type(colors) ~= "table" then colors = {} end
  for _, c in ipairs(colors) do
    pcall(function()
      local p = Player[c]
      local n = p.getHandCount() or 0
      for i = 1, n do
        for _, o in ipairs(p.getHandObjects(i) or {}) do set[o.getGUID()] = c end
      end
    end)
  end
  return set
end

---------------------------------------------------------------- actions

local function objName(obj, isDeck)
  local n = obj.getName()
  if n == nil or n == "" then n = isDeck and "deck" or "card" end
  return n
end

local function plural(n, word) return n .. " " .. word .. (n == 1 and "" or "s") end

-- What a player sees when they click Skin/Restore selected with nothing usable selected.
-- `other`: the selection had objects, but no decks/cards.
local function noSelectionText(action, other)
  local t
  if action == "skin" then
    t = "WikiGacha: nothing to skin. First select (highlight) the deck or cards you want: drag a box around "
      .. "them on the table, or Ctrl+click each one, so they glow. Then click Skin selected again."
  else
    t = "WikiGacha: nothing to restore. First select (highlight) the skinned deck or cards: drag a box around "
      .. "them, or Ctrl+click each one. Then click Restore selected again."
  end
  if other then
    t = t .. " (Only decks and cards can be " .. (action == "skin" and "skinned" or "restored")
      .. "; the selected objects aren't.)"
  end
  return t
end

-- The clicking player's Steam ID as a string ("" if unavailable, e.g. hotseat).
local function sidOf(color)
  if type(color) ~= "string" or color == "" then return "" end
  local o = SID_OVERRIDE[color]
  if o ~= nil then return o end
  local ok, s = pcall(function() return Player[color].steam_id end)
  if ok and type(s) == "string" then return s end
  if ok and type(s) == "number" then return string.format("%d", s) end
  return ""
end

-- Run fn(...) with the module-level collection (SHEETS, TOTAL, ACTIVE_BACK) swapped to
-- player `sid`'s, if that player imported one; always swaps back. -> result, "player"|"host"
local function withCollection(sid, fn, ...)
  local pl = (type(sid) == "string" and sid ~= "") and PLAYERS[sid] or nil
  if pl == nil then return fn(...), "host" end
  local s0, t0, b0 = SHEETS, TOTAL, ACTIVE_BACK
  SHEETS, TOTAL, ACTIVE_BACK = pl.sheets, pl.total, (WG and WG.back or nil)
  local res = { pcall(fn, ...) }
  SHEETS, TOTAL, ACTIVE_BACK = s0, t0, b0
  if not res[1] then error(res[2], 0) end
  return res[2], "player"
end

local function processRaw(objs, action, color, quiet, reselect)
  local report = { ok = true, action = action, skinned = 0, restored = 0, skipped = 0,
                   objects = {}, messages = {} }
  local function say(msg, tint)
    report.messages[#report.messages + 1] = msg
    if not quiet and playerOf(color) then
      broadcastToColor(msg, color, tint or { 0.95, 0.85, 0.4 })
    end
  end

  if action == "skin" and TOTAL == 0 then
    report.ok = false
    say("WikiGacha Skinner has no card data. Run 'wikigacha_tts.py build' and spawn the new Skinner.")
    return report
  end

  local todo = {}
  for _, o in ipairs(objs or {}) do
    if o ~= nil and o ~= self and (o.type == "Deck" or o.type == "Card") then todo[#todo + 1] = o end
  end
  if #todo == 0 then
    report.ok = false
    local other = false
    for _, o in ipairs(objs or {}) do
      if o ~= nil and o ~= self then other = true; break end
    end
    say(noSelectionText(action, other))
    return report
  end

  rewind()
  local keys = (action == "skin") and tableKeys() or nil
  local inHand = handGuids()
  for _, obj in ipairs(todo) do
    local data = obj.getData()
    local isDeck = type(data.ContainedObjects) == "table"
    local name = objName(obj, isDeck)
    local rec = { guid = obj.getGUID(), name = name, type = obj.type,
                  cards = isDeck and #data.ContainedObjects or 1, notes = {} }
    if inHand[rec.guid] then
      rec.changed, rec.skipped = 0, rec.cards
      rec.notes[1] = "in a player's hand"
      say("WikiGacha: '" .. name .. "' is in a player's hand; put it on the table first.")
    elseif obj.held_by_color then
      rec.changed, rec.skipped = 0, rec.cards
      rec.notes[1] = "held by " .. tostring(obj.held_by_color) .. "; drop it and try again"
      say("WikiGacha: '" .. name .. "' is being held; drop it and try again.")
    else
      local ok, info = pcall(action == "skin" and skinData or restoreData, data, keys)
      if not ok then
        rec.changed, rec.skipped, rec.error = 0, rec.cards, tostring(info)
        report.ok = false
        say("WikiGacha: could not process '" .. name .. "': " .. tostring(info), { 1, 0.4, 0.4 })
      else
        rec.changed, rec.skipped, rec.sheets, rec.notes = info.changed, info.skipped, info.sheets, info.notes
        if info.changed > 0 then
          local o, err = respawn(obj, data, obj.getData(), color, reselect)
          rec.new_guid = o and o.getGUID() or nil
          if o == nil then
            rec.error = err
            rec.skipped, rec.changed = rec.cards, 0
            info.changed = 0
            report.ok = false
            say("WikiGacha: could not respawn '" .. name .. "': " .. tostring(err), { 1, 0.4, 0.4 })
          elseif action == "restore" then name = objName(o, isDeck); rec.name = name end
        end
        local extra = (#info.notes > 0) and (" Note: " .. table.concat(info.notes, "; ") .. ".") or ""
        if rec.error then
          -- already reported
        elseif action == "skin" then
          if info.changed > 0 then
            say("Skinned " .. plural(info.changed, "card") .. " in '" .. name .. "' ("
              .. plural(info.sheets, "sheet") .. "). Flip a card to its original face with the "
              .. "state keys (PgUp/PgDn or 1/2)." .. extra)
          else
            say("Nothing to skin in '" .. name .. "'." .. extra)
          end
        else
          if info.changed > 0 then
            say("Restored " .. plural(info.changed, "card") .. " in '" .. name .. "' to the original faces.")
          else
            say("No WikiGacha-skinned cards in '" .. name .. "'.")
          end
        end
      end
    end
    report.skinned = report.skinned + ((action == "skin") and (rec.changed or 0) or 0)
    report.restored = report.restored + ((action == "restore") and (rec.changed or 0) or 0)
    report.skipped = report.skipped + (rec.skipped or 0)
    report.objects[#report.objects + 1] = rec
  end
  rewind()
  return report
end

-- process() with the right collection: a skin uses player `sid`'s collection (default:
-- the colour's Steam ID) if they imported one, else the host's baked collection.
local function process(objs, action, color, quiet, reselect, sid)
  if action ~= "skin" then return processRaw(objs, action, color, quiet, reselect) end
  if type(sid) ~= "string" or sid == "" then sid = sidOf(color) end
  local r, which = withCollection(sid, processRaw, objs, action, color, quiet, reselect)
  if type(r) == "table" then r.collection = which end
  return r
end

-- Opening the Skinner's right-click menu makes the Skinner itself the whole selection. So a timer
-- (onLoad) notes what each player has selected, and selectedOf falls back on it in that case only.
-- (globals on purpose: a Lua script may have only 200 locals)
wgSelBefore = {}      -- colour -> GUIDs

function wgOnlySkinner(sel) return #sel == 1 and sel[1] == self end

function wgNoteSelections()
  for _, p in ipairs(Player.getPlayers()) do
    pcall(function()
      local sel = p.getSelectedObjects() or {}
      if wgOnlySkinner(sel) then return end
      local guids = {}
      for _, o in ipairs(sel) do guids[#guids + 1] = o.getGUID() end
      wgSelBefore[p.color] = guids
    end)
  end
end

local function selectedOf(color)
  if not playerOf(color) then return {} end
  local ok, sel = pcall(function() return Player[color].getSelectedObjects() end)
  if not ok or type(sel) ~= "table" then return {} end
  if wgOnlySkinner(sel) and #(wgSelBefore[color] or {}) > 0 then
    local before = {}
    for _, g in ipairs(wgSelBefore[color]) do
      local o = getObjectFromGUID(g)
      if o then before[#before + 1] = o end
    end
    if #before > 0 then return before end
  end
  return sel
end

local function guidsToObjects(guids)
  local objs = {}
  for _, g in ipairs(guids or {}) do
    local o = getObjectFromGUID(g)
    if o then objs[#objs + 1] = o end
  end
  return objs
end

---------------------------------------------------------------- MTG: JSON text

-- Our own JSON writer: arrays are explicit (A{...}), so nothing is ever padded with
-- nulls or turned from {} into []; every string is escaped to plain ASCII, so the
-- text can be cut into chunks anywhere (TTS strings are UTF-16 inside).
local ARR = {}
local function A(t) return setmetatable(t or {}, ARR) end

local ESC = { [34] = '\\"', [92] = '\\\\', [10] = '\\n', [13] = '\\r', [9] = '\\t', [8] = '\\b', [12] = '\\f' }

local function jstr(s, out)
  s = tostring(s)
  local n = #s
  out[#out + 1] = '"'
  local i = 1
  while i <= n do
    local j = math.min(n, i + 499)
    local codes = { string.unicode(s, i, j) }
    local run = nil
    for k = 1, #codes do
      local c = codes[k]
      if c >= 32 and c < 127 and c ~= 34 and c ~= 92 then
        if not run then run = i + k - 1 end
      else
        if run then out[#out + 1] = s:sub(run, i + k - 2); run = nil end
        out[#out + 1] = ESC[c] or string.format("\\u%04x", c)
      end
    end
    if run then out[#out + 1] = s:sub(run, j) end
    i = j + 1
  end
  out[#out + 1] = '"'
end

local function isSeq(t)
  local n = #t
  if n == 0 then return false end
  local c = 0
  for _ in pairs(t) do c = c + 1 end
  return c == n
end

local function jenc(v, out, depth)
  depth = depth or 0
  local tv = type(v)
  if v == nil then out[#out + 1] = "null"
  elseif tv == "boolean" then out[#out + 1] = v and "true" or "false"
  elseif tv == "number" then
    if v ~= v or v == math.huge or v == -math.huge then out[#out + 1] = "null"
    elseif v == math.floor(v) and math.abs(v) < 2 ^ 53 then out[#out + 1] = string.format("%d", v)
    else out[#out + 1] = string.format("%.14g", v) end
  elseif tv == "string" then jstr(v, out)
  elseif tv == "table" and depth < 40 then
    if getmetatable(v) == ARR or isSeq(v) then
      out[#out + 1] = "["
      for i = 1, #v do
        if i > 1 then out[#out + 1] = "," end
        jenc(v[i], out, depth + 1)
      end
      out[#out + 1] = "]"
    else
      out[#out + 1] = "{"
      local first = true
      local ks = {}
      for k in pairs(v) do ks[#ks + 1] = tostring(k) end
      table.sort(ks)
      for _, ks1 in ipairs(ks) do
        local val = v[ks1]
        if val == nil then val = v[tonumber(ks1)] end
        if not first then out[#out + 1] = "," end
        first = false
        jstr(ks1, out)
        out[#out + 1] = ":"
        jenc(val, out, depth + 1)
      end
      out[#out + 1] = "}"
    end
  else out[#out + 1] = "null" end
end

local function toJSON(v)
  local out = {}
  jenc(v, out)
  return table.concat(out)
end

local function newToken(prefix)
  REQ_N = REQ_N + 1
  return prefix .. REQ_N .. "_" .. math.random(100000, 999999)
end

local function keepToken(token, text)
  TOKENS[token] = text
  TOKEN_ORDER[#TOKEN_ORDER + 1] = token
  while #TOKEN_ORDER > 6 do
    TOKENS[table.remove(TOKEN_ORDER, 1)] = nil
  end
end

---------------------------------------------------------------- multiplayer: player collections

local STEAM_ID_RE = "^%d%d%d%d%d+$"   -- plus the 20-digit cap checked in validSid

local function validSid(s)
  return type(s) == "string" and #s <= 20 and s:match(STEAM_ID_RE) ~= nil
end

-- Steam names in messages / payloads: no control characters, no [ ] (BBCode), <= 32 chars.
local function safeName(s)
  s = tostring(s or "")
  s = (s:gsub("[%c%[%]]", ""):gsub("%s+", " "))
  s = (s:gsub("^%s+", ""):gsub("%s+$", ""))
  if #s > 32 then s = s:sub(1, 32) end
  if s == "" then s = "Player" end
  return s
end

-- Bytes -> lowercase hex (ASCII only, so the text survives any console code page between
-- TTS and the helper, e.g. a non-UTF-8 Windows console).
-- TTS Lua (MoonSharp) strings are UTF-16 inside: s:byte(i) turns anything above U+00FF into
-- "?" (63), so text is converted to its real UTF-8 bytes from string.unicode code units
-- (surrogate pairs joined). Without this a passphrase or Steam name with accents, other
-- alphabets or emoji reached the helper changed.
local function utf8Bytes(s)
  s = tostring(s or "")
  local uni, out, i, n = string.unicode, {}, 1, #s
  while i <= n do
    local c = uni and uni(s, i) or s:byte(i)
    if c >= 0xD800 and c <= 0xDBFF and i < n then
      local d = uni(s, i + 1)
      if d >= 0xDC00 and d <= 0xDFFF then
        c = 0x10000 + (c - 0xD800) * 0x400 + (d - 0xDC00)
        i = i + 1
      end
    end
    if c < 0x80 then
      out[#out + 1] = c
    elseif c < 0x800 then
      out[#out + 1] = 0xC0 + math.floor(c / 0x40)
      out[#out + 1] = 0x80 + c % 0x40
    elseif c < 0x10000 then
      out[#out + 1] = 0xE0 + math.floor(c / 0x1000)
      out[#out + 1] = 0x80 + math.floor(c / 0x40) % 0x40
      out[#out + 1] = 0x80 + c % 0x40
    else
      out[#out + 1] = 0xF0 + math.floor(c / 0x40000)
      out[#out + 1] = 0x80 + math.floor(c / 0x1000) % 0x40
      out[#out + 1] = 0x80 + math.floor(c / 0x40) % 0x40
      out[#out + 1] = 0x80 + c % 0x40
    end
    i = i + 1
  end
  return out
end

local function hexOf(s)
  local out = {}
  for i, b in ipairs(utf8Bytes(s)) do out[i] = string.format("%02x", b) end
  return table.concat(out)
end

local function xor8(a, b)
  local r, bit = 0, 1
  for _ = 1, 8 do
    local x, y = a % 2, b % 2
    if x ~= y then r = r + bit end
    a, b, bit = (a - x) / 2, (b - y) / 2, bit * 2
  end
  return r
end

-- `s` XOR the one-time pad `padHex` (hex, at least #s bytes) as hex; nil if the pad is unusable.
-- The helper's take request carries a fresh random pad, so the passphrase never appears in
-- clear in TTS's history of recent CLI results.
local function padded(s, padHex)
  local bytes = utf8Bytes(s)
  if type(padHex) ~= "string" or #padHex < 2 * #bytes or padHex:find("[^%x]") then return nil end
  local out = {}
  for i, b in ipairs(bytes) do
    out[i] = string.format("%02x", xor8(b, tonumber(padHex:sub(2 * i - 1, 2 * i), 16)))
  end
  return table.concat(out)
end

local function addKnownExtra(url)
  if type(url) ~= "string" or url == "" or #url > 1024 or KNOWN_EXTRA_SET[url] then return false end
  KNOWN_EXTRA_SET[url] = true
  KNOWN_EXTRA[#KNOWN_EXTRA + 1] = url
  KNOWN[url] = true
  return true
end

-- A JSON string literal of ASCII text (fast path); anything else goes through jstr.
local function jsonString(s)
  if not s:find("[^ -~]") then
    return '"' .. s:gsub('[\\"]', { ["\\"] = "\\\\", ['"'] = '\\"' }) .. '"'
  end
  local out = {}
  jstr(s, out)
  return table.concat(out)
end

-- Validate a player payload (2.2). sid: the expected Steam ID (nil: take it from the
-- payload). -> player table, or nil + reason.
local function parsePlayer(text, sid)
  if type(text) ~= "string" or text == "" then return nil, "empty" end
  if #text > PAYLOAD_MAX then return nil, "too long" end
  local ok, d = pcall(JSON.decode, text)
  if not ok or type(d) ~= "table" then return nil, "not JSON" end
  if tonumber(d.v) ~= 1 then return nil, "unsupported version" end
  local psid = type(d.steam_id) == "string" and d.steam_id or ""
  if sid == nil then sid = psid end
  if not validSid(sid) then return nil, "bad steam_id" end
  if psid ~= sid then return nil, "steam_id does not match" end
  if type(d.sheets) ~= "table" or #d.sheets == 0 then return nil, "no sheets" end
  local sheets, total = {}, 0
  for n, s in ipairs(d.sheets) do
    if type(s) ~= "table" or type(s.url) ~= "string" or s.url == "" or type(s.cards) ~= "table"
        or #s.cards == 0 then
      return nil, "sheet " .. n .. " has no url or no cards"
    end
    local w, h = math.floor(tonumber(s.w) or 10), math.floor(tonumber(s.h) or 7)
    if w < 1 or h < 1 or w * h > 100 then return nil, "sheet " .. n .. " has a bad size" end
    local cards = {}
    for i = 1, math.min(#s.cards, w * h) do
      local c = s.cards[i]
      if type(c) ~= "table" then return nil, "sheet " .. n .. " card " .. i .. " is not an object" end
      cards[i] = c
    end
    sheets[#sheets + 1] = { url = s.url, w = w, h = h, cards = cards }
    total = total + #cards
    if total > MAX_PLAYER_CARDS then return nil, "more than " .. MAX_PLAYER_CARDS .. " cards" end
  end
  return { name = safeName(d.name), lang = tostring(d.lang or ""), built = tostring(d.built or ""),
           count = math.floor(tonumber(d.count) or total), hash = tostring(d.hash or ""),
           sheets = sheets, total = total, raw = text, sid = sid }
end

-- Rebuild FULL_STATE (the saved-state text) after PLAYERS / KNOWN_EXTRA / STATE_JSON
-- changed, and write it to self.script_state (unless noWrite).
local function rebuildFullState(noWrite)
  PERSISTED = {}
  if next(PLAYERS) == nil and #KNOWN_EXTRA == 0 then
    FULL_STATE = nil
  else
    local base = (STATE_JSON ~= "") and STATE_JSON or "{}"
    local list = {}
    for sid, pl in pairs(PLAYERS) do list[#list + 1] = { sid = sid, pl = pl } end
    table.sort(list, function(a, b) return a.pl.t > b.pl.t end)
    local parts, total = {}, 0
    for _, e in ipairs(list) do
      if e.pl.enc == nil then e.pl.enc = jsonString(e.pl.raw) end
      if total + #e.pl.enc <= PERSIST_MAX then
        parts[#parts + 1] = e.pl.enc
        total = total + #e.pl.enc
        PERSISTED[e.sid] = true
      end
    end
    local ke = A()
    for i = math.max(1, #KNOWN_EXTRA - KNOWN_EXTRA_KEEP + 1), #KNOWN_EXTRA do ke[#ke + 1] = KNOWN_EXTRA[i] end
    FULL_STATE = '{"wgmp":1,"blen":' .. #base .. ',"base":' .. base .. ',"players":['
      .. table.concat(parts, ",") .. '],"known_extra":' .. toJSON(ke) .. "}"
  end
  if not noWrite then
    pcall(function() self.script_state = FULL_STATE or STATE_JSON end)
  end
end

-- Install a validated player (from wgApiSetPlayer or the saved state).
local function installPlayer(pl, t)
  pl.t = t
  PLAYERS[pl.sid] = pl
  for _, s in ipairs(pl.sheets) do addKnownExtra(s.url) end
end

local function nPlayers()
  local n = 0
  for _ in pairs(PLAYERS) do n = n + 1 end
  return n
end

local function nPersisted()
  local n = 0
  for _ in pairs(PERSISTED) do n = n + 1 end
  return n
end

local function playerSummary(sid, pl)
  return { steam_id = sid, name = pl.name, count = pl.count, sheets = #pl.sheets, built = pl.built,
           hash = pl.hash, persisted = PERSISTED[sid] == true }
end

-- Split a saved state into (base text, {players, known_extra}) or (text, nil) for the old format.
local function splitState(s)
  if s:sub(1, 17) ~= '{"wgmp":1,"blen":' then return s, nil end
  local digits = s:match('^{"wgmp":1,"blen":(%d+),"base":')
  if not digits then return s, nil end
  local start = 17 + #digits + #',"base":' + 1
  local blen = tonumber(digits) or -1
  if blen < 0 then return s, nil end
  local base = s:sub(start, start + blen - 1)
  local rest = s:sub(start + blen)
  if #base ~= blen or rest:sub(1, 11) ~= ',"players":' then return s, nil end
  local ok, d = pcall(JSON.decode, "{" .. rest:sub(2))
  if not ok or type(d) ~= "table" then return s, nil end
  return base, d
end

---------------------------------------------------------------- MTG: known URLs

local function addKnownMtg(url)
  if type(url) ~= "string" or url == "" or KNOWN_MTG[url] then return end
  KNOWN_MTG[url] = true
  MTG_LIST[#MTG_LIST + 1] = url
end

local function countKnownMtg() return #MTG_LIST end

-- Write the known MTG URL list into the saved state text (spliced in, so the big
-- baked collection is never re-encoded) and into self.script_state, so a reload,
-- copy or respawn of this object keeps it even before the next game save.
local function persistKnownMtg()
  if #MTG_LIST == MTG_BAKED then return end
  local arr = toJSON(A(copy(MTG_LIST)))
  local s = (STATE_JSON ~= "") and STATE_JSON or "{}"
  local out = nil
  local i = (s:find('"mtg_known"', 1, true))
  if i then
    local j = (s:find("[", i, true))
    if j and s:sub(i + 11, j - 1):match("^%s*:%s*$") then
      local k, inStr, n = j + 1, false, #s
      while k <= n do
        local c = s:sub(k, k)
        if inStr then
          if c == "\\" then k = k + 1 elseif c == '"' then inStr = false end
        elseif c == '"' then inStr = true
        elseif c == "]" then break end
        k = k + 1
      end
      if k <= n then out = s:sub(1, j - 1) .. arr .. s:sub(k + 1) end
    end
  else
    local b = (s:find("{", 1, true))
    if b then
      local rest = s:sub(b + 1)
      out = s:sub(1, b) .. '"mtg_known":' .. arr .. (rest:match("^%s*}") and "" or ",") .. rest
    end
  end
  if out == nil then
    -- unusual text: re-encode the decoded state (empty tables there are lists)
    local d = (type(WG) == "table") and copy(WG) or {}
    local function lists(t, depth)
      for _, v in pairs(t) do
        if type(v) == "table" and depth < 6 then
          if next(v) == nil then setmetatable(v, ARR) else lists(v, depth + 1) end
        end
      end
    end
    lists(d, 0)
    d.mtg_known = A(copy(MTG_LIST))
    out = toJSON(d)
  end
  STATE_JSON = out
  MTG_BAKED = #MTG_LIST
  rebuildFullState()   -- writes the full state (base + players) to self.script_state
end

---------------------------------------------------------------- MTG: describe

local function stateDesc(s, deckCD)
  local e = entryOf(s, deckCD)
  local cid = tonumber(s.CardID) or 0
  local extra = {}
  if s.C2TTSData ~= nil then extra.C2TTSData = s.C2TTSData end
  if type(s.Tags) == "table" and #s.Tags > 0 then extra.Tags = A(copy(s.Tags)) end
  if s.Name ~= nil then extra.Name = s.Name end
  return {
    nickname = s.Nickname or "", description = s.Description or "",
    memo = s.Memo or "", gm_notes = s.GMNotes or "",
    face_url = (e and e.FaceURL) or "", back_url = (e and e.BackURL) or "",
    sheet_w = (e and tonumber(e.NumWidth)) or 1, sheet_h = (e and tonumber(e.NumHeight)) or 1,
    slot = cid % 100, unique_back = (e and e.UniqueBack == true) or false,
    card_type = (e and tonumber(e.Type)) or 0, extra = extra,
  }
end

-- CardDesc of one card: its ORIGINAL states (a skinned card is restored on a copy).
local function cardDesc(card, index, deckCD)
  local c = copy(card)
  local skinned = restoreAny(c) or "none"
  local list, pos = orderedStates(c)
  local states = A()
  for i, s in ipairs(list) do states[i] = stateDesc(s, deckCD) end
  return { index = index, active = pos, skinned = skinned, states = states }
end

local function describeObjects(objs, wanted)
  local inHand = handGuids()
  local res = A()
  local seen = {}
  for _, g in ipairs(wanted or {}) do
    local o = getObjectFromGUID(g)
    if o == nil then
      res[#res + 1] = { guid = g, kind = "Missing", name = "", cards = A() }
    else
      seen[g] = true
      objs[#objs + 1] = o
    end
  end
  for _, o in ipairs(objs) do
    local g = o.getGUID()
    local t = o.type
    if t ~= "Deck" and t ~= "Card" then
      res[#res + 1] = { guid = g, kind = tostring(t), name = o.getName() or "", cards = A() }
    elseif inHand[g] then
      res[#res + 1] = { guid = g, kind = "InHand", name = o.getName() or "", cards = A() }
    else
      local data = o.getData()
      local cards, isDeck = cardList(data)
      local descs = A()
      for i, c in ipairs(cards) do descs[i] = cardDesc(c, i, isDeck and data.CustomDeck or nil) end
      res[#res + 1] = { guid = g, kind = t, name = o.getName() or "", cards = descs }
    end
  end
  return res
end

---------------------------------------------------------------- MTG: apply

local function plain(v)
  -- JSON.decode gives JSON null as a missing key; also accept false as "no skin"
  if v == nil or v == false then return nil end
  return v
end

-- Apply one card's skins in place (N-state mirror). Returns "skinned", "restored",
-- nil (nothing changed), plus a reason when the card was skipped.
local function applyCard(card, skins, keys, deckCD)
  local was = restoreAny(card)
  local list, pos = orderedStates(card)
  local n = #list
  local any, cnt = false, 0
  for i = 1, n do if plain(skins[i]) then any = true; cnt = cnt + 1 end end
  for k in pairs(skins) do
    local ki = tonumber(k)
    if ki and ki > n and plain(skins[k]) then
      return was and "restored" or nil, "plan has " .. ki .. "+ skins but the card has " .. n .. " state(s)"
    end
  end
  if not any then return was and "restored" or nil, nil end
  if n > 9 then return was and "restored" or nil, "more than 9 states" end
  for i = 1, n do
    local e = entryOf(list[i], deckCD)
    if e and e.UniqueBack == true then
      return was and "restored" or nil, "its sheet uses unique backs per card"
    end
  end
  local orig = {}
  for i = 1, n do
    local o = copy(list[i])
    o.States = nil
    orig[i] = o
  end
  local new = {}
  for i = 1, n do
    local sk = plain(skins[i])
    local s = copy(orig[i])
    if sk then
      local w, h = math.floor(tonumber(sk.w) or 10), math.floor(tonumber(sk.h) or 7)
      local slot = math.floor(tonumber(sk.slot) or 0)
      if type(sk.url) ~= "string" or sk.url == "" or slot < 0 or slot >= w * h or slot > 99 then
        return was and "restored" or nil, "bad skin for state " .. i
      end
      addKnownMtg(sk.url)
      local e = entryOf(orig[i], deckCD)
      local back = e and e.BackURL or nil
      if back == nil or back == "" then back = WG and WG.back or "" end
      local entry = { FaceURL = sk.url, BackURL = back, NumWidth = w, NumHeight = h,
                      BackIsHidden = true, UniqueBack = false, Type = (e and tonumber(e.Type)) or 0 }
      local key = mtgKeyFor(entry, keys)
      if not key then return was and "restored" or nil, "ran out of free CustomDeck keys" end
      s.Nickname = tostring(sk.nickname or "")
      s.Description = tostring(sk.description or "")
      s.CardID = key * 100 + slot
      s.CustomDeck = { [key] = entry }
      s.SidewaysCard = false
    end
    new[i] = s
    new[n + i] = orig[i]
  end
  -- install: the skin of the showing original shows; all others become States
  for k in pairs(card) do card[k] = nil end
  for k, v in pairs(new[pos]) do card[k] = v end
  local st = {}
  for i = 1, 2 * n do
    if i ~= pos then st[i] = new[i] end
  end
  card.States = st
  return "skinned", nil
end

-- Does the card still match what was described when the plan was made? (A shuffle,
-- a draw or a rearrangement between describe and apply would otherwise put the
-- wrong card's rules on every face.) check = {{nickname, face_url, slot}...} per
-- ORIGINAL state, as in the describe data.
local function ascii(v)   -- compare only the ASCII bytes (non-BMP text may round-trip differently)
  return (tostring(v or ""):gsub("[\128-\255]", ""))
end

local function cardMatches(card, idx, check, deckCD)
  if type(check) ~= "table" then return true end
  local d = cardDesc(card, idx, deckCD)
  if #d.states ~= #check then return false end
  for i, st in ipairs(d.states) do
    local c = check[i]
    if type(c) ~= "table" then return false end
    if ascii(c[1]) ~= ascii(st.nickname) or ascii(c[2]) ~= ascii(st.face_url)
        or (tonumber(c[3]) or -1) ~= st.slot then
      return false
    end
  end
  return true
end

local CHANGED_MSG = "the deck changed after it was read (shuffled, drawn from or rearranged?); "
  .. "nothing was changed - click Skin selected again"

local function applyObject(obj, plan, keys)
  local data = obj.getData()
  local cards, isDeck = cardList(data)
  local oldCD = copy(data.CustomDeck)
  if plan.ncards ~= nil and math.floor(tonumber(plan.ncards) or -1) ~= #cards then
    error(CHANGED_MSG, 0)
  end
  for _, ca in ipairs(plan.cards or {}) do
    local idx = math.floor(tonumber(ca.index) or 0)
    local card = cards[idx]
    if card == nil or not cardMatches(card, idx, ca.check, isDeck and oldCD or nil) then
      error(CHANGED_MSG, 0)
    end
  end
  collectKeys(data, keys)
  fillCardEntries(data)
  local info = { changed = 0, skinned = 0, restored = 0, skipped = 0, notes = {}, skipped_cards = A() }
  local deckCD = isDeck and oldCD or nil
  for _, ca in ipairs(plan.cards or {}) do
    local idx = math.floor(tonumber(ca.index) or 0)
    local card = cards[idx]
    if card == nil then
      info.skipped = info.skipped + 1
      info.skipped_cards[#info.skipped_cards + 1] = { index = idx, reason = "no such card" }
    else
      local ok, r, why = pcall(applyCard, card, type(ca.skins) == "table" and ca.skins or {}, keys, deckCD)
      if not ok then why = tostring(r); r = nil end
      if r == "skinned" then info.skinned = info.skinned + 1; info.changed = info.changed + 1
      elseif r == "restored" then info.restored = info.restored + 1; info.changed = info.changed + 1 end
      if why then
        info.skipped = info.skipped + 1
        info.skipped_cards[#info.skipped_cards + 1] = { index = idx, reason = why }
      end
    end
  end
  if info.skipped > 0 then
    local reasons, order = {}, {}
    for _, s in ipairs(info.skipped_cards) do
      if not reasons[s.reason] then reasons[s.reason] = 0; order[#order + 1] = s.reason end
      reasons[s.reason] = reasons[s.reason] + 1
    end
    for _, r in ipairs(order) do info.notes[#info.notes + 1] = reasons[r] .. " card(s) skipped: " .. r end
  end
  if isDeck and info.changed > 0 then rebuildDeckIndex(data, oldCD) end
  return info, data
end

local function applyMtg(plan, color, quiet, reselect)
  local report = { ok = true, action = "mtg", skinned = 0, restored = 0, skipped = 0,
                   objects = A(), messages = A() }
  local function say(msg, tint)
    report.messages[#report.messages + 1] = msg
    if not quiet and playerOf(color) then
      broadcastToColor(msg, color, tint or { 0.95, 0.85, 0.4 })
    end
  end
  local objs = plan.objects
  if type(objs) ~= "table" then objs = {} end
  for _, u in ipairs(type(plan.known) == "table" and plan.known or {}) do addKnownMtg(u) end
  rewind()
  local keys = tableKeys()
  local inHand = handGuids()
  for _, op in ipairs(objs) do
    local g = tostring(op.guid)
    local obj = getObjectFromGUID(g)
    local rec = { guid = g, notes = A() }
    if obj == nil or (obj.type ~= "Deck" and obj.type ~= "Card") then
      rec.changed, rec.skipped, rec.error = 0, 0, "not a deck or card on the table"
      report.ok = false
    elseif inHand[g] then
      rec.changed, rec.skipped = 0, 0
      rec.notes[1] = "in a player's hand"
      say("WikiGacha: '" .. objName(obj, obj.type == "Deck") .. "' is in a player's hand; put it on the table first.")
    elseif obj.held_by_color then
      rec.changed, rec.skipped = 0, 0
      rec.notes[1] = "held by " .. tostring(obj.held_by_color) .. "; drop it and try again"
      say("WikiGacha: '" .. objName(obj, obj.type == "Deck") .. "' is being held; drop it and try again.")
    else
      local isDeck = obj.type == "Deck"
      local name = objName(obj, isDeck)
      rec.name, rec.type = name, obj.type
      local before = obj.getData()
      local ok, info, data = pcall(applyObject, obj, op, keys)
      if not ok then
        rec.changed, rec.skipped, rec.error = 0, 0, tostring(info)
        report.ok = false
        say("WikiGacha: could not process '" .. name .. "': " .. tostring(info), { 1, 0.4, 0.4 })
      else
        rec.cards = isDeck and #data.ContainedObjects or 1
        rec.changed, rec.skipped, rec.skinned, rec.restored = info.changed, info.skipped, info.skinned, info.restored
        for _, nt in ipairs(info.notes) do rec.notes[#rec.notes + 1] = nt end
        rec.skipped_cards = info.skipped_cards
        if info.changed > 0 then
          local o, err = respawn(obj, data, before, color, reselect)
          rec.new_guid = o and o.getGUID() or nil
          if o == nil then
            rec.error = err
            rec.changed, rec.skinned, rec.restored = 0, 0, 0
            report.ok = false
            say("WikiGacha: could not respawn '" .. name .. "': " .. tostring(err), { 1, 0.4, 0.4 })
          end
        end
        if not rec.error then
          local extra = (#info.notes > 0) and (" Note: " .. table.concat(info.notes, "; ") .. ".") or ""
          if rec.skinned > 0 then
            say("Skinned " .. plural(rec.skinned, "Magic card") .. " in '" .. name .. "'." .. extra)
          elseif rec.changed > 0 then
            say("Restored " .. plural(rec.changed, "card") .. " in '" .. name .. "'." .. extra)
          else
            say("Nothing to skin in '" .. name .. "'." .. extra)
          end
        end
      end
    end
    report.skinned = report.skinned + (rec.skinned or 0)
    report.restored = report.restored + (rec.restored or 0)
    report.skipped = report.skipped + (rec.skipped or 0)
    report.objects[#report.objects + 1] = rec
  end
  rewind()
  persistKnownMtg()
  return report
end

---------------------------------------------------------------- MTG: detection, watch queue

local UUID = "^%x%x%x%x%x%x%x%x%-%x%x%x%x%-%x%x%x%x%-%x%x%x%x%-%x%x%x%x%x%x%x%x%x%x%x%x$"
local MTG_TYPES = { Legendary = 1, Basic = 1, Snow = 1, World = 1, Tribal = 1, Kindred = 1, Artifact = 1,
  Creature = 1, Enchantment = 1, Instant = 1, Sorcery = 1, Land = 1, Planeswalker = 1, Battle = 1,
  Token = 1, Emblem = 1, Ongoing = 1 }

local function stateLooksMtg(s, deckCD)
  if type(s) ~= "table" then return false end
  if isMtgFace(s) or s.C2TTSData ~= nil then return true end
  local e = entryOf(s, deckCD)
  if e then
    local f, b = tostring(e.FaceURL or ""), tostring(e.BackURL or "")
    -- backs.scryfall.io is Scryfall's generic card back: not a sign of Magic faces on its own
    -- (the planner ignores it too); a card image URL on any scryfall host is
    if f:find("scryfall", 1, true) or (b:find("scryfall", 1, true) and not b:find("backs.scryfall.io", 1, true)) then
      return true
    end
  end
  local memo = tostring(s.Memo or ""):lower()
  if memo:match(UUID) then return true end
  local nick = tostring(s.Nickname or "")
  if nick:find("%dCMC") or nick:find("CMC%d") then return true end
  local second = nick:match("\n%s*([^\n]+)")
  if second then
    second = (second:gsub("%[%/?%w*%]", ""))
    local w = second:match("^%s*(%a+)")
    if w and MTG_TYPES[w] then return true end
  end
  return false
end

local function looksMtg(obj)
  local ok, data = pcall(function() return obj.getData() end)
  if not ok or type(data) ~= "table" then return false end
  local cards, isDeck = cardList(data)
  local deckCD = isDeck and data.CustomDeck or nil
  for _, c in ipairs(cards) do
    if stateLooksMtg(c, deckCD) then return true end
    if type(c.States) == "table" then
      for _, s in pairs(c.States) do if stateLooksMtg(s, deckCD) then return true end end
    end
  end
  return false
end

local function watchAge()
  if LAST_POLL == nil then return -1 end
  return Time.time - LAST_POLL
end

local function watcherOnline()
  local a = watchAge()
  if a < 0 then return false end
  if a <= 6 then return true end
  -- busy with a request (a long upload can hold up the heartbeat): online for a while longer
  return (next(INFLIGHT) ~= nil or next(IMPORT_INFLIGHT) ~= nil) and a <= 180
end

local BLUE, GREEN, ORANGE = { 0.6, 0.85, 1 }, { 0.5, 1, 0.55 }, { 1, 0.6, 0.4 }

-- A private message to one player (never to anyone else). Never raises.
-- false when nobody sits at that colour (an empty seat must not get someone else's message).
local function tell(color, msg, tint)
  local p = playerOf(color)
  if p == nil then return false end
  local oks, seated = pcall(function() return p.seated end)
  if oks and seated == false then return false end
  local ok = pcall(broadcastToColor, tostring(msg), color, tint or BLUE)
  return ok
end

-- The colour a Steam ID currently sits at (seats can change). A valid Steam ID that is not
-- in the game any more gives nil (never the old seat: someone else may sit there now);
-- `fallback` is only used when there is no valid Steam ID (hotseat) or the lookup failed.
local function colorOfSid(sid, fallback)
  if validSid(sid) then
    local lists, looked = {}, false
    local ok, ps = pcall(function() return Player.getPlayers() end)
    if ok and type(ps) == "table" then lists[#lists + 1] = ps; looked = true end
    local ok2, sp = pcall(function() return Player.getSpectators() end)
    if ok2 and type(sp) == "table" then lists[#lists + 1] = sp end
    for _, l in ipairs(lists) do
      for _, p in ipairs(l) do
        local okc, c = pcall(function() return p.color end)
        if okc and type(c) == "string" and sidOf(c) == sid then return c end
      end
    end
    if looked then return nil end
  end
  return fallback
end

local T_NO_STEAM = "WikiGacha: importing needs a Steam account (no Steam ID for this seat)."
local T_OFFLINE = "WikiGacha: the host's helper isn't running, so collections can't be imported right now. "
  .. "Ask the host to run \"wikigacha_tts.py watch\" on their computer, then click Import my collection again."
local T_BUSY_SELF = "WikiGacha: your import is still running. You'll get a message when it's done."
local T_BUSY_ALL = "WikiGacha: the host's helper is busy with other imports. Try again in a few minutes."
local T_BAD_URL = "WikiGacha: that doesn't look like a TTS Cloud link. In Modding > Assets, click your uploaded "
  .. "backup file and click Copy in the box that opens, then click Import my collection again."
local T_SHORT_PASS = "WikiGacha: that passphrase is too short (WikiGacha passphrases have at least 8 characters). "
  .. "Click Import my collection to try again."
local T_LONG_PASS = "WikiGacha: that passphrase is too long."
local T_QUEUED = "WikiGacha: got it! The host's helper is importing your collection. This can take a few minutes; "
  .. "you'll get a message when it's done. You can keep playing."
local T_OFFLINE_DROPPED = "WikiGacha: your import was dropped because the host's helper isn't running. Nothing was "
  .. "changed. Ask the host to start it, then import again."
local T_HELPER_STOPPED = "WikiGacha: the host's helper stopped before your import finished. Nothing was changed. "
  .. "Ask the host to start it, then import again."
local T_SEAT_CHANGED = "WikiGacha: you changed seats during the import steps. Click Import my collection to start again."
local T_TIMED_OUT = "WikiGacha: your import timed out waiting for the host's helper. Nothing was changed. "
  .. "Click Import my collection to try again."
local T_LOST = "WikiGacha: the host's helper lost track of your import. Nothing was changed. "
  .. "Click Import my collection to try again."
local D_STEP1 = "Import your WikiGacha collection (step 1 of 3)\n\n"
  .. "1. On your computer, rename your WikiGacha backup so it ends in .txt instead of .wgbak (for example "
  .. "wikigacha_backup_en_....txt). TTS's file browser hides .wgbak files; the file itself doesn't change. "
  .. "It's usually in your Downloads folder.\n"
  .. "2. In the top menu, open Modding > Assets and click Upload File.... TTS's file browser opens.\n"
  .. "3. Click Home folder, then open Downloads (or type the folder's path in the box at the top and press "
  .. "Enter). Click your .txt backup, click Select, then click Upload.\n"
  .. "4. When the upload finishes, click the file in the Assets window. The box that opens shows the file's "
  .. "scrambled text at the top; ignore that. Click Copy next to URL. That copies its link.\n\n"
  .. "Note: anyone who has that link can download your (encrypted) backup, even after you delete it from "
  .. "Modding > Assets. Only share it here, and use a strong passphrase.\n\n"
  .. "Click OK when the link is copied."
local D_STEP2 = "Step 2 of 3: paste the link you copied (Ctrl+V). It starts with https:// and points to steamusercontent."
local D_STEP3 = "Step 3 of 3: your WikiGacha backup passphrase (the one you chose when you exported the backup). "
  .. "Only the host's helper uses it, to unlock this backup; it isn't saved anywhere. The box shows what you "
  .. "type, on your screen only. (Your uploaded file stays downloadable by its link even after you delete it, "
  .. "so a strong passphrase matters.)"

-- End one import (queued or in flight): the passphrase is wiped on every path.
local function dropImport(id, msg)
  local f = IMPORT_INFLIGHT[id]
  SECRETS[id] = nil
  IMPORT_INFLIGHT[id] = nil
  if f and msg then tell(colorOfSid(f.steam_id, f.color), msg, ORANGE) end
end

-- Requests whose watcher went away: tell the player instead of leaving them waiting,
-- and never run them later (hours later, on whatever is selected then).
-- Every table is updated first and the messages are sent last, so nothing (a player who left,
-- a "Grey" seat) can stop an expiry pass halfway and leave a passphrase in memory.
local MAGIC_DROPPED = "Magic skin request dropped: the host's helper isn't running."
local MAGIC_STOPPED = "The host's helper stopped before finishing; nothing was changed. Try again."
local INFO_DROPPED = "WikiGacha: no tags this time, the host's helper didn't answer. Try again in a moment; "
  .. "!wg link works without it."
local function expireRequests()
  local now = Time.time
  local msgs = {}     -- {sid, color, text}
  local keep = {}
  for _, q in ipairs(QUEUE) do
    if now - (q.t or now) <= QUEUE_MAX_AGE then keep[#keep + 1] = q
    elseif q.action == "import" then
      SECRETS[q.id] = nil
      msgs[#msgs + 1] = { q.steam_id, q.color, T_OFFLINE_DROPPED }
    else
      msgs[#msgs + 1] = { q.steam_id, q.color, q.action == "info" and INFO_DROPPED or MAGIC_DROPPED }
    end
  end
  QUEUE = keep
  local function drop(id, text)
    local f = IMPORT_INFLIGHT[id]
    SECRETS[id] = nil
    IMPORT_INFLIGHT[id] = nil
    if f and text then msgs[#msgs + 1] = { f.steam_id, f.color, text } end
  end
  -- passphrases the helper polled but never took (the helper keeps `polled` fresh while the
  -- import waits in its queue, see wgApiPoll)
  local ids = {}
  for id in pairs(SECRETS) do ids[#ids + 1] = id end
  for _, id in ipairs(ids) do
    local sc = SECRETS[id]
    if sc then
      if sc.polled and now - sc.polled > SECRET_TTL then drop(id, T_TIMED_OUT)
      elseif not sc.polled and now - (sc.t or now) > QUEUE_MAX_AGE + 10 then SECRETS[id] = nil end
    end
  end
  ids = {}
  for id in pairs(IMPORT_INFLIGHT) do ids[#ids + 1] = id end
  for _, id in ipairs(ids) do
    local f = IMPORT_INFLIGHT[id]
    -- (`seen` is refreshed by every poll while the helper still has the import)
    if f and now - (f.seen or f.t or now) > 4 * 3600 then drop(id, T_TIMED_OUT) end
  end
  local cs = {}
  for c in pairs(IMPORT_DIALOG) do cs[#cs + 1] = c end
  for _, c in ipairs(cs) do
    local d = IMPORT_DIALOG[c]
    if d and now - (d.t or now) > DIALOG_TTL then IMPORT_DIALOG[c] = nil end
  end
  if not watcherOnline() then
    ids = {}
    for id in pairs(INFLIGHT) do ids[#ids + 1] = id end
    for _, id in ipairs(ids) do
      local f = INFLIGHT[id]
      INFLIGHT[id] = nil
      if f then
        msgs[#msgs + 1] = { f.steam_id, f.color, f.action == "info" and INFO_DROPPED or MAGIC_STOPPED }
      end
    end
    ids = {}
    for id in pairs(IMPORT_INFLIGHT) do ids[#ids + 1] = id end
    for _, id in ipairs(ids) do drop(id, T_HELPER_STOPPED) end
  end
  for _, m in ipairs(msgs) do
    pcall(function() tell(colorOfSid(m[1], m[2]), m[3], ORANGE) end)
  end
end

local function refreshStatus()
  pcall(expireRequests)
  if STATUS_BTN == nil then return end
  local on = watcherOnline()
  if on == STATUS_ON then return end
  STATUS_ON = on
  pcall(function()
    self.editButton({ index = STATUS_BTN, label = on and "Host helper: online" or "Host helper: offline",
      font_color = on and { 0.5, 1, 0.55 } or { 0.75, 0.75, 0.75 } })
  end)
end

-- The "Skin selected" button: Magic decks go to the watcher (or get a hint),
-- everything else gets the generic skin.
local function skinClick(color, reselect)
  local raw = selectedOf(color)
  local sel = {}
  for _, o in ipairs(raw) do
    if o ~= nil and o ~= self and (o.type == "Deck" or o.type == "Card") then sel[#sel + 1] = o end
  end
  if #sel == 0 then
    -- nothing usable selected: tell the player how to select (never queue anything)
    return process(raw, "skin", color, false, reselect)
  end
  if watcherOnline() then
    local guids = A()
    for _, o in ipairs(sel) do guids[#guids + 1] = o.getGUID() end
    local id = newToken("r")
    QUEUE[#QUEUE + 1] = { id = id, color = color, guids = guids, action = "skin", t = Time.time,
                          steam_id = sidOf(color) }
    tell(color, "Working on it\u{2026} (the host's helper is skinning your selection)", BLUE)
    return { ok = true, action = "queued", id = id, objects = #guids }
  end
  local rest, mtg = {}, 0
  for _, o in ipairs(sel) do
    if looksMtg(o) then mtg = mtg + 1 else rest[#rest + 1] = o end
  end
  if mtg > 0 and playerOf(color) then
    broadcastToColor("Magic deck detected \u{2014} the host's helper isn't running. To skin it as playable "
      .. "Magic cards, the host runs `wikigacha_tts.py watch` on their computer.", color, { 0.6, 0.85, 1 })
  end
  if mtg > 0 and #rest == 0 then
    return { ok = false, action = "skin", skinned = 0, restored = 0, skipped = 0, objects = {},
             messages = { "Magic deck detected; watcher not running" }, mtg_skipped = mtg }
  end
  local r = process(rest, "skin", color, false, reselect)
  r.mtg_skipped = mtg
  return r
end

---------------------------------------------------------------- multiplayer: import dialogs

-- Is this an allowed TTS (Steam) cloud host? steamusercontent.com, *.steamusercontent.com,
-- steamusercontent-<alnum>.akamaihd.net
local function allowedHost(h)
  if type(h) ~= "string" or h == "" or not h:match("^[%w%-%.]+$") then return false end
  if h == "steamusercontent.com" then return true end
  if #h > 21 and h:sub(-21) == ".steamusercontent.com" and h:sub(1, 1) ~= "." then return true end
  return h:match("^steamusercontent%-%w+%.akamaihd%.net$") ~= nil
end

-- The pasted link, trimmed, if it is an http(s) link on a TTS cloud host; else nil.
local function cleanUrl(text)
  local s = tostring(text or "")
  s = (s:gsub("^%s+", ""):gsub("%s+$", ""))
  if s == "" or #s > URL_MAX or s:find("[%s%c]") then return nil end
  local low = s:lower()
  local host = low:match("^https?://([^/:%?#]+)")
  if not allowedHost(host) then return nil end
  return s
end

-- "self" (this player has an import queued / running), "all" (too many imports), or nil
local function importBusy(sid)
  local n = 0
  for _, q in ipairs(QUEUE) do
    if q.action == "import" then
      if q.steam_id == sid then return "self" end
      n = n + 1
    end
  end
  for _, f in pairs(IMPORT_INFLIGHT) do
    if f.steam_id == sid then return "self" end
    n = n + 1
  end
  if n >= MAX_IMPORTS then return "all" end
  return nil
end

-- The dialog state for a callback, or nil if it is stale / the player changed seats.
-- d.c2 is the colour to talk to now.
local function dialogFor(color, gen, pc)
  local d = IMPORT_DIALOG[color]
  if d == nil then return nil end
  if d.gen ~= gen then return nil end
  local c2 = (type(pc) == "string" and pc ~= "") and pc or color
  if not playerOf(c2) then IMPORT_DIALOG[color] = nil; return nil end
  if sidOf(c2) ~= d.steam_id then
    IMPORT_DIALOG[color] = nil
    tell(c2, T_SEAT_CHANGED, ORANGE)
    return nil
  end
  d.t = Time.time
  d.c2 = c2
  return d
end

local function importOnlineOr(color, c2)
  if watcherOnline() then return true end
  IMPORT_DIALOG[color] = nil
  tell(c2, T_OFFLINE, ORANGE)
  return false
end

local function importStep3(color, gen, text, pc)
  -- the passphrase lives in `box` only until it is moved into SECRETS (or dropped)
  local box = { v = (type(text) == "string") and text or "" }
  text = ""
  local d = dialogFor(color, gen, pc)
  if d == nil then box.v = nil; return end
  local c2 = d.c2
  local why = nil
  if d.step ~= 3 then why = "stale"
  elseif #box.v < PASS_MIN then why = T_SHORT_PASS
  elseif #box.v > PASS_MAX then why = T_LONG_PASS
  elseif not watcherOnline() then why = T_OFFLINE
  else
    local busy = importBusy(d.steam_id)
    if busy == "self" then why = T_BUSY_SELF elseif busy == "all" then why = T_BUSY_ALL end
  end
  if why ~= nil then
    box.v = nil
    if why ~= "stale" then
      IMPORT_DIALOG[color] = nil
      tell(c2, why, ORANGE)
    end
    return
  end
  local id = newToken("i")
  SECRETS[id] = { passphrase = box.v, t = Time.time }
  box.v = nil
  local nm = ""
  pcall(function() nm = Player[c2].steam_name end)
  QUEUE[#QUEUE + 1] = { id = id, color = c2, action = "import", steam_id = d.steam_id,
                        steam_name = safeName(nm), url = d.url, t = Time.time }
  IMPORT_DIALOG[color] = nil
  tell(c2, T_QUEUED, GREEN)
end

local function importStep2(color, gen, text, pc)
  local d = dialogFor(color, gen, pc)
  if d == nil then return end
  local c2 = d.c2
  if d.step ~= 2 then return end
  local url = cleanUrl(text)
  if url == nil then
    IMPORT_DIALOG[color] = nil
    tell(c2, T_BAD_URL, ORANGE)
    return
  end
  -- never ask for the passphrase while the helper is offline
  if not importOnlineOr(color, c2) then return end
  d.url = url
  d.step = 3
  pcall(function()
    Player[c2].showInputDialog(D_STEP3, "", function(t, p) importStep3(color, gen, t, p) end)
  end)
end

local function importStep1(color, gen, pc)
  local d = dialogFor(color, gen, pc)
  if d == nil then return end
  local c2 = d.c2
  if d.step ~= 1 then return end
  if not importOnlineOr(color, c2) then return end
  d.step = 2
  pcall(function()
    Player[c2].showInputDialog(D_STEP2, "", function(t, p) importStep2(color, gen, t, p) end)
  end)
end

-- Counts only (never contents): imports queued, in flight, passphrases held, dialogs open.
local function importCounts()
  local q, f, s, d = 0, 0, 0, 0
  for _, e in ipairs(QUEUE) do if e.action == "import" then q = q + 1 end end
  for _ in pairs(IMPORT_INFLIGHT) do f = f + 1 end
  for _ in pairs(SECRETS) do s = s + 1 end
  for _ in pairs(IMPORT_DIALOG) do d = d + 1 end
  return { queued = q, inflight = f, secrets = s, dialogs = d }
end

-- The "Import my collection" click. A new click restarts that player's dialogs.
local function importStart(color)
  if not playerOf(color) then
    return { ok = false, started = false, reason = "no_player" }
  end
  local sid = sidOf(color)
  if not validSid(sid) then
    tell(color, T_NO_STEAM, ORANGE)
    return { ok = true, started = false, reason = "no_steam" }
  end
  if not watcherOnline() then
    tell(color, T_OFFLINE, ORANGE)
    return { ok = true, started = false, reason = "offline" }
  end
  local busy = importBusy(sid)
  if busy then
    tell(color, busy == "self" and T_BUSY_SELF or T_BUSY_ALL, ORANGE)
    return { ok = true, started = false, reason = "busy_" .. busy }
  end
  DIALOG_GEN = DIALOG_GEN + 1
  local gen = DIALOG_GEN
  IMPORT_DIALOG[color] = { step = 1, steam_id = sid, t = Time.time, gen = gen }
  local ok, err = pcall(function()
    Player[color].showConfirmDialog(D_STEP1, function(p) importStep1(color, gen, p) end)
  end)
  if not ok then
    IMPORT_DIALOG[color] = nil
    return { ok = false, started = false, reason = "dialog: " .. tostring(err) }
  end
  return { ok = true, started = true }
end

---------------------------------------------------------------- card info (!wg tags, !wg link)

local noBB, collectInfo, cardInfo
do   -- (a block of its own: a Lua script may only have 200 local names at the top level)

-- Article text for a message: TTS reads [b], [ff0000], ... as BBCode.
function noBB(s)
  return (tostring(s or ""):gsub("%[", "("):gsub("%]", ")"))
end

local function oneLine(s)
  s = (noBB(s):gsub("[%c%s]+", " "))
  return (s:gsub("^ ", ""):gsub(" $", ""))
end

local function articleId(digits)
  if digits == nil or #digits > 12 then return nil end
  local id = tonumber(digits)
  if id == nil or id < 1 then return nil end
  return math.floor(id)
end

-- The credit line every skin's Description ends with -> id, host, title (title: Magic skins only).
--   generic: Text: Wikipedia, CC BY-SA 4.0 <dot> en.wikipedia.org/?curid=<id>
--   Magic:   Wikipedia: <title> <dot> CC BY-SA 4.0 <dot> en.wikipedia.org/?curid=<id>
local function creditOf(s)
  if type(s) ~= "table" then return nil end
  local d = (tostring(s.Description or ""):gsub("%s+$", ""))
  local last = d:match(".*\n(.*)$") or d
  local host, id = last:match("CC BY%-SA 4%.0 .-([%w%-]+%.wikipedia%.org)/%?curid=(%d+)$")
  id = articleId(id)
  if id == nil then return nil end
  return id, host, last:match("^Wikipedia: (.+) %S+ CC BY%-SA 4%.0 ")
end

-- The skinned state to talk about: the showing one, or the stored skin when the original is
-- showing. nil: the card isn't skinned. A skin this Skinner doesn't know (made by another build
-- or Skinner) is recognised by its credit line, on a card that has other states.
local function skinOf(card)
  local function ours(s) return isOurFace(s) or isMtgFace(s) or creditOf(s) ~= nil end
  if type(card.States) ~= "table" or next(card.States) == nil then
    return (isOurFace(card) or isMtgFace(card)) and card or nil
  end
  if ours(card) then return card end
  local list, pos = orderedStates(card)
  local half = #list / 2
  if #list % 2 == 0 and pos > half and ours(list[pos - half]) then return list[pos - half] end
  for _, s in ipairs(list) do if ours(s) then return s end end
  return nil
end

-- FaceURL -> sheet, for the host's and every player's current sheets
local function sheetIndex()
  local idx = {}
  for _, pl in pairs(PLAYERS) do
    for _, s in ipairs(pl.sheets) do idx[s.url] = s end
  end
  for _, s in ipairs(SHEETS) do idx[s.url] = s end
  return idx
end

-- {id, title, url} of a skinned state, or nil if its article can't be told.
local function articleOf(s, idx)
  local id, host, title = creditOf(s)
  local e = cdGet(s.CustomDeck, keyOf(s))
  local sheet = type(e) == "table" and idx[e.FaceURL] or nil
  local wc = sheet and sheet.cards[(tonumber(s.CardID) or 0) % 100 + 1] or nil
  if type(wc) == "table" and articleId(tostring(wc.i or ""):match("^%d+")) then
    -- the sheet can't be edited in the game, the Description can
    id = articleId(tostring(wc.i):match("^%d+"))
    local _, h = creditOf({ Description = wc.d })
    host, title = h or host, wc.n
  end
  if id == nil then
    local d = tostring(s.Description or "")          -- (someone added text after the credit line)
    id = articleId(d:match(".*curid=(%d+)"))
    host = d:match("([%w%-]+%.wikipedia%.org)/%?curid=")
  end
  if id == nil then return nil end
  title = oneLine(title or "")
  if title == "" then title = oneLine(s.Nickname) end
  if title == "" then title = "Article " .. string.format("%d", id) end
  return { id = id, title = title,
           url = "https://" .. (host or "en.wikipedia.org") .. "/?curid=" .. string.format("%d", id) }
end

-- Is this object in another player's hand, or in a hidden zone this player can't look into?
local function hiddenFrom(obj, color, hands)
  local owner = hands[obj.getGUID()]
  if owner ~= nil and owner ~= color then return true end
  local hidden = false
  pcall(function()
    for _, z in ipairs(obj.getZones() or {}) do
      local t = z.type
      if t == "Hand" or t == "Hidden" then
        local who = nil
        pcall(function() who = z.getValue() end)
        if t == "Hidden" then
          local reversed = true                      -- (unreadable zone: assume the worst)
          pcall(function() reversed = z.getData().FogReverseHiding == true end)
          if who ~= color or reversed then hidden = true end
        elseif type(who) == "string" and who ~= "" and who ~= color then
          hidden = true
        end
      end
    end
  end)
  return hidden
end

-- What `color` may know about these objects. `cards`: distinct articles, `loose`: those of
-- single cards (never from a deck).
function collectInfo(objs, color)
  local info = { cards = A(), loose = {}, deck = false, total = 0, distinct = 0, seen = 0, usable = 0,
                 face_down = 0, hidden = 0, plain = 0, unknown = 0, other = 0,
                 down_decks = 0, down_skinned = 0 }
  local hands, idx, byId, looseId = handGuids(), sheetIndex(), {}, {}
  for _, o in ipairs(objs) do
    if o == nil or o == self or (o.type ~= "Deck" and o.type ~= "Card") then
      info.other = info.other + 1
    else
      info.usable = info.usable + 1
      local isDeck = o.type == "Deck"
      if hiddenFrom(o, color, hands) then
        info.hidden = info.hidden + 1
      elseif not isDeck and o.is_face_down ~= false then
        info.face_down = info.face_down + 1
      else
        local data = o.getData()
        fillCardEntries(data)
        local down = isDeck and o.is_face_down ~= false
        if isDeck then info.deck = true end
        if down then
          info.down_decks = info.down_decks + 1
          for _, c in ipairs((cardList(data))) do
            if skinOf(c) then info.down_skinned = info.down_skinned + 1 end
          end
          data = nil
        end
        for _, c in ipairs(data and (cardList(data)) or {}) do
          info.seen = info.seen + 1
          local s = skinOf(c)
          local a = s and articleOf(s, idx) or nil
          if s == nil then info.plain = info.plain + 1
          elseif a == nil then info.unknown = info.unknown + 1
          else
            info.total = info.total + 1
            local e = byId[a.url]                    -- (an id means another article on another Wikipedia)
            if e then e.n = e.n + 1
            else
              e = { id = a.id, title = a.title, url = a.url, n = 1 }
              byId[a.url] = e
              info.cards[#info.cards + 1] = e
            end
            if not isDeck and not looseId[a.url] then
              looseId[a.url] = true
              info.loose[#info.loose + 1] = e
            end
          end
        end
      end
    end
  end
  info.distinct = #info.cards
  if info.deck then table.sort(info.cards, function(a, b) return a.id < b.id end) end
  if #info.cards > INFO_MAX then
    local some = A()
    for i = 0, INFO_MAX - 1 do some[i + 1] = info.cards[math.floor(i * info.distinct / INFO_MAX) + 1] end
    info.cards = some
  end
  return info
end

-- "Title: address" lines for the single cards of a selection
local function articleLines(info)
  local lines = {}
  for i = 1, math.min(#info.loose, INFO_LINES) do
    lines[i] = info.loose[i].title .. "\n" .. info.loose[i].url
  end
  if #info.loose > INFO_LINES then
    lines[#lines + 1] = "... and " .. (#info.loose - INFO_LINES) .. " more (select fewer cards to see them)."
  end
  return lines
end

-- What was left out and why, without saying anything about the cards themselves
local function leftOutLines(info)
  local lines = {}
  if info.down_decks > 0 then
    lines[#lines + 1] = "WikiGacha: " .. plural(info.down_skinned, "skinned card") .. " in the face down deck"
      .. (info.down_decks == 1 and "" or "s") .. ". Turn it face up, or take a card out, to see more."
  end
  if info.face_down > 0 then
    lines[#lines + 1] = plural(info.face_down, "face-down card") .. " left out: turn "
      .. (info.face_down == 1 and "it" or "them") .. " face up first."
  end
  if info.hidden > 0 then
    lines[#lines + 1] = "Left out: something in another player's hand or a hidden zone."
  end
  if info.unknown > 0 then
    lines[#lines + 1] = plural(info.unknown, "skinned card") .. ": can't tell which article (description edited?)."
  end
  return lines
end

-- !wg tags / !wg link for these objects: tells `color` and returns the messages (and the id of
-- the request queued for the host's helper, if any).
function cardInfo(objs, color, what)
  local info = collectInfo(objs, color)
  local lines, request, tint = {}, nil, BLUE
  local function add(list) for _, l in ipairs(list) do lines[#lines + 1] = l end end

  if info.usable == 0 then
    tint = ORANGE
    lines[1] = "WikiGacha: no card selected. First select (highlight) a skinned card: drag a box around it on the "
      .. "table, or Ctrl+click it, so it glows. Then type !wg " .. what .. " again."
    if info.other > 0 then lines[2] = "(The selected objects aren't cards or decks.)" end
  elseif info.total == 0 then
    tint = ORANGE
    if info.seen > info.unknown then
      if info.deck then lines[1] = "WikiGacha: there are no skinned cards in that selection."
      else
        lines[1] = info.seen == 1 and "WikiGacha: that card isn't skinned." or "WikiGacha: those cards aren't skinned."
      end
    elseif info.down_decks == 0 then
      lines[1] = "WikiGacha: nothing to show."
    end
    add(leftOutLines(info))
  elseif what == "link" then
    if #info.loose > 0 then add(articleLines(info)) end
    if info.deck and info.down_decks == 0 then
      lines[#lines + 1] = "WikiGacha: a deck's cards stay secret. Take a card out and select it to get its link."
    end
    add(leftOutLines(info))
  elseif watcherOnline() and POLL_INFO then
    local keep = {}                                  -- a newer question replaces an unanswered one
    local sid = sidOf(color)
    for _, q in ipairs(QUEUE) do
      if not (q.action == "info" and q.color == color and q.steam_id == sid) then keep[#keep + 1] = q end
    end
    QUEUE = keep
    local cards = A()
    for i, c in ipairs(info.cards) do
      cards[i] = { id = c.id, title = c.title, n = c.n, lang = c.url:match("^https://([%w%-]+)%.") }
    end
    request = newToken("q")
    QUEUE[#QUEUE + 1] = { id = request, color = color, action = "info", t = Time.time, steam_id = sid,
                          deck = info.deck, total = info.total, distinct = info.distinct, cards = cards }
    if not info.deck and info.distinct == 1 then
      lines[1] = "WikiGacha: looking up the tags of " .. info.loose[1].title .. "\u{2026}"
    else
      lines[1] = "WikiGacha: looking up the tags of " .. plural(info.total, "skinned card") .. "\u{2026}"
    end
    add(leftOutLines(info))
  else
    add(articleLines(info))
    if info.deck then
      lines[#lines + 1] = "WikiGacha: " .. info.total .. " of the " .. plural(info.seen, "selected card")
        .. (info.total == 1 and " is" or " are") .. " skinned."
    end
    add(leftOutLines(info))
    lines[#lines + 1] = watcherOnline()
      and "Tags need a newer helper: the host has to restart \"wikigacha_tts.py watch\"."
      or "Tags need the host's helper, and it isn't running. The host starts it with \"wikigacha_tts.py watch\"."
  end
  tell(color, table.concat(lines, "\n"), tint)
  return info, lines, request
end

end

---------------------------------------------------------------- chat commands

wgChat = 1   -- (global on purpose) other Skinners read it with getVar: this one answers !wg

do

-- With several Skinners on the table every one of them sees a chat message; the one the
-- helper can find (GM notes) with the lowest GUID answers. Older Skinners don't know !wg.
local function chatLeader()
  local function rank(o)
    local ok, notes = pcall(function() return o.getGMNotes() end)
    return ((ok and notes == "wikigacha-skinner") and "0" or "1") .. tostring(o.getGUID())
  end
  local mine = rank(self)
  for _, o in ipairs(getAllObjects()) do
    if o ~= self then
      local ok, v = pcall(function() return o.getVar("wgChat") end)
      if ok and v ~= nil and rank(o) < mine then return false end
    end
  end
  return true
end

local CHAT_HELP = "WikiGacha commands. Select (highlight) cards first; only you see the answers.\n"
  .. "!wg tags: the article on a skinned card, its tags and its Magic color\n"
  .. "!wg link: the article's Wikipedia address\n"
  .. "!wg skin: the same as Skin selected\n"
  .. "!wg restore: the same as Restore selected\n"
  .. "!wg help: this list"

local function chatCommand(cmd, color)
  if cmd == "tags" or cmd == "tag" then cardInfo(selectedOf(color), color, "tags")
  elseif cmd == "link" or cmd == "links" then cardInfo(selectedOf(color), color, "link")
  elseif cmd == "skin" then skinClick(color, true)
  elseif cmd == "restore" then process(selectedOf(color), "restore", color, false, true)
  else tell(color, CHAT_HELP, BLUE) end
end

-- TTS event. Returning false keeps the command out of the chat; nil lets a message through.
function onChat(message, player)
  if type(message) ~= "string" then return nil end
  local first, rest = message:match("^%s*(%S+)%s*(%S*)")
  if first == nil or first:lower() ~= "!wg" then return nil end
  local color = nil
  local ok = pcall(function()
    color = player.color
    if playerOf(color) and chatLeader() then chatCommand(rest:lower(), color) end
  end)
  if not ok then pcall(tell, color, "WikiGacha: that didn't work. Try again, or type !wg help.", ORANGE) end
  return false
end

end

---------------------------------------------------------------- UI handlers

function wgSkinClick(obj, player_color, alt_click)
  return skinClick(player_color, true)
end

function wgRestoreClick(obj, player_color, alt_click)
  return process(selectedOf(player_color), "restore", player_color, false, true)
end

function wgImportClick(obj, player_color, alt_click)
  return importStart(player_color)
end

function wgInfoClick(obj, player_color, alt_click)
  if playerOf(player_color) then
    local pl = PLAYERS[sidOf(player_color)]
    local mine
    if pl then
      mine = "your own collection (" .. pl.count .. " cards" .. (pl.built ~= "" and (", imported " .. pl.built) or "")
        .. ")"
    else
      mine = "the host's collection (" .. TOTAL .. " cards on " .. plural(#SHEETS, "sheet")
        .. (WG and WG.built and (", built " .. tostring(WG.built)) or "") .. ")"
    end
    broadcastToColor("WikiGacha Skinner\n"
      .. "Your cards: " .. mine .. "\n"
      .. "How to skin: select (highlight) a deck or cards first: drag a box around them or Ctrl+click each one. "
      .. "Then click Skin selected (click again to reroll). Restore selected puts the original faces back.\n"
      .. "Own cards: click Import my collection (needs the host's helper; it's "
      .. (watcherOnline() and "online" or "offline") .. ").", player_color, BLUE)
  end
end

function wgNoop() end

---------------------------------------------------------------- external API

local function params(p)
  if type(p) ~= "table" then p = {} end
  return p
end

-- steam_id of the request (string), or nil to use the colour's
local function reqSid(p)
  local s = p.steam_id
  if type(s) == "number" then s = string.format("%d", s) end
  if type(s) == "string" and s ~= "" then return s end
  return nil
end

function wgApiSkin(p)
  p = params(p)
  return process(guidsToObjects(p.guids), "skin", p.color, p.quiet, nil, reqSid(p))
end

function wgApiRestore(p)
  p = params(p)
  return process(guidsToObjects(p.guids), "restore", p.color, p.quiet)
end

function wgApiSkinSelected(p)
  p = params(p)
  return process(selectedOf(p.color), "skin", p.color, p.quiet, true, reqSid(p))
end

function wgApiRestoreSelected(p)
  p = params(p)
  return process(selectedOf(p.color), "restore", p.color, p.quiet, true)
end

function wgApiInfo()
  return { v = WG and WG.v or nil, built = WG and WG.built or nil, count = TOTAL, sheets = #SHEETS,
           mtg_known = countKnownMtg(), watch_age = watchAge(), mp = 1, players = nPlayers(),
           persisted = nPersisted(), imports = importCounts() }
end

-- The generic skin, for objects the MTG pipeline could not identify.
function wgApiGenericSkin(p)
  p = params(p)
  return process(guidsToObjects(p.guids), "skin", p.color, p.quiet, p.reselect == true, reqSid(p))
end

-- Describe objects (their ORIGINAL card states) as JSON text kept on this object.
-- {guids={...}} (or {color=...} for that player's selection) -> {token, len, objects}
function wgApiDescribe(p)
  p = params(p)
  local objs, wanted = {}, {}
  if type(p.guids) == "table" then
    for _, g in ipairs(p.guids) do wanted[#wanted + 1] = tostring(g) end
  elseif p.color then
    for _, o in ipairs(selectedOf(p.color)) do if o ~= self then objs[#objs + 1] = o end end
  end
  local list = describeObjects(objs, wanted)
  local text = toJSON(list)
  local token = newToken("d")
  keepToken(token, text)
  return { token = token, len = #text, objects = #list }
end

-- {token, offset (1-based), size <= 150000} -> string ("" past the end)
function wgApiReadChunk(p)
  p = params(p)
  local text = TOKENS[tostring(p.token)]
  if text == nil then error("wgApiReadChunk: unknown token " .. tostring(p.token)) end
  local off = math.max(1, math.floor(tonumber(p.offset) or 1))
  local size = math.min(150000, math.max(1, math.floor(tonumber(p.size) or 150000)))
  return text:sub(off, off + size - 1)
end

function wgApiDropToken(p)
  p = params(p)
  local t = tostring(p.token)
  TOKENS[t] = nil
  PUTS[t] = nil
  return { ok = true }
end

-- {token, data}: append one chunk of an apply plan -> {ok, len}
function wgApiPutChunk(p)
  p = params(p)
  local t = tostring(p.token or "")
  if t == "" then error("wgApiPutChunk: token required") end
  local buf = PUTS[t]
  if buf == nil then
    buf = { parts = {}, len = 0 }
    PUTS[t] = buf
    PUT_ORDER[#PUT_ORDER + 1] = t
    while #PUT_ORDER > 6 do PUTS[table.remove(PUT_ORDER, 1)] = nil end   -- abandoned uploads
  end
  local d = tostring(p.data or "")
  buf.parts[#buf.parts + 1] = d
  buf.len = buf.len + #d
  return { ok = true, len = buf.len }
end

-- {token, color, quiet, reselect}: decode the uploaded plan and apply it.
-- Plan: {"objects":[{guid, cards:[{index, skins:[{url,w,h,slot,nickname,description}|null...]}]}],
--        "known":[sheet urls]}   (a bare list of objects is accepted too)
function wgApiApplyMtg(p)
  p = params(p)
  local t = tostring(p.token or "")
  local buf = PUTS[t]
  if buf == nil then error("wgApiApplyMtg: unknown token " .. t) end
  PUTS[t] = nil
  local ok, plan = pcall(JSON.decode, table.concat(buf.parts))
  if not ok or type(plan) ~= "table" then error("wgApiApplyMtg: plan is not valid JSON") end
  if plan.objects == nil and plan[1] ~= nil then plan = { objects = plan, known = p.known } end
  local r = applyMtg(plan, p.color, p.quiet, p.reselect == true)
  r.mtg_known = countKnownMtg()
  return r
end

local IMPORT_LOST_GRACE = 90   -- s a polled import may be missing from the helper's active list

-- The watcher's poll: returns (and removes) pending requests, records a heartbeat.
-- p.active (newer helpers): ids of the imports the helper still has (queued in its worker or
-- running). Those keep their passphrase TTL fresh while they wait behind a long import, and a
-- polled import the helper no longer has (it lost the take answer, it restarted) is ended
-- after IMPORT_LOST_GRACE instead of blocking that player for hours.
function wgApiPoll(p)
  p = params(p)
  pcall(expireRequests)
  local now = Time.time
  LAST_POLL = now
  POLL_INFO = p.info == true
  if type(p.active) == "table" then
    local act = {}
    for _, id in ipairs(p.active) do act[tostring(id)] = true end
    local ids = {}
    for id in pairs(IMPORT_INFLIGHT) do ids[#ids + 1] = id end
    for _, id in ipairs(ids) do
      local f = IMPORT_INFLIGHT[id]
      if act[id] then
        f.seen = now
        if SECRETS[id] and SECRETS[id].polled then SECRETS[id].polled = now end
      elseif now - (f.seen or f.t or now) > IMPORT_LOST_GRACE then
        pcall(dropImport, id, T_LOST)
      end
    end
  end
  refreshStatus()
  local out = A()
  for _, q in ipairs(QUEUE) do
    if q.action == "import" then
      -- never the passphrase: the helper takes it once with wgApiTakeImport
      IMPORT_INFLIGHT[q.id] = { t = now, seen = now, color = q.color, steam_id = q.steam_id,
                                steam_name = q.steam_name, url = q.url }
      if SECRETS[q.id] then SECRETS[q.id].polled = now end
      out[#out + 1] = { id = q.id, color = q.color, action = "import", steam_id = q.steam_id,
                        steam_name = q.steam_name, steam_name_hex = hexOf(q.steam_name), url = q.url }
    elseif q.action == "info" then
      INFLIGHT[q.id] = { t = now, color = q.color, steam_id = q.steam_id, action = "info" }
      out[#out + 1] = { id = q.id, color = q.color, action = "info", steam_id = q.steam_id or "",
                        deck = q.deck, total = q.total, distinct = q.distinct, cards = q.cards }
    else
      INFLIGHT[q.id] = { t = now, color = q.color, steam_id = q.steam_id }
      out[#out + 1] = { id = q.id, color = q.color, guids = q.guids, action = q.action,
                        steam_id = q.steam_id or "" }
    end
  end
  QUEUE = {}
  return out
end

-- {id, color, steam_id?, messages={...}}: show the watcher's result to that player (found by
-- Steam ID when there is one, so a player who left never has it shown to their old seat).
function wgApiRequestDone(p)
  p = params(p)
  local f = nil
  if p.id ~= nil then f = INFLIGHT[tostring(p.id)]; INFLIGHT[tostring(p.id)] = nil end
  local sid = reqSid(p) or (f and f.steam_id) or ""
  local color = colorOfSid(sid, p.color)
  local n = 0
  for _, m in ipairs(type(p.messages) == "table" and p.messages or {}) do
    m = tostring(m)
    if f and f.action == "info" then m = noBB(m) end
    if tell(color, m, { 0.95, 0.85, 0.4 }) then n = n + 1 end
  end
  return { ok = true, id = p.id, delivered = n > 0 }
end

-- {urls={...}}: MTG sheet URLs this Skinner should recognise (the helper's URL history),
-- so a Skinner that never applied those skins (loaded from Saved Objects, another
-- Skinner on the table) can still restore them and never nests a skin over them.
function wgApiAddKnown(p)
  p = params(p)
  local before = countKnownMtg()
  for _, u in ipairs(type(p.urls) == "table" and p.urls or {}) do addKnownMtg(u) end
  if countKnownMtg() ~= before then persistKnownMtg() end
  return { ok = true, added = countKnownMtg() - before, mtg_known = countKnownMtg() }
end

-- {guids?, color, quiet}: which articles these skinned cards show (see the header).
function wgApiCardInfo(p)
  p = params(p)
  local objs = type(p.guids) == "table" and guidsToObjects(p.guids) or selectedOf(p.color)
  local info, lines, request
  if p.quiet == true then info = collectInfo(objs, p.color)
  else info, lines, request = cardInfo(objs, p.color, "tags") end
  local ids = A()
  for i, c in ipairs(info.cards) do ids[i] = c.id end
  return { ok = true, deck = info.deck, total = info.total, distinct = info.distinct, seen = info.seen,
           ids = ids, cards = info.cards, face_down = info.face_down, hidden = info.hidden, plain = info.plain,
           down_decks = info.down_decks, down_skinned = info.down_skinned,
           unknown = info.unknown, other = info.other, messages = A(lines or {}), request = request }
end

-- Test hook: pretend a watcher polled `age` seconds ago (nil = never).
function wgApiSetHeartbeat(p)
  p = params(p)
  if p.age == nil then LAST_POLL = nil else LAST_POLL = Time.time - (tonumber(p.age) or 0) end
  refreshStatus()
  return { ok = true, watch_age = watchAge() }
end

---------------------------------------------------------------- external API: multiplayer

-- {id}: the helper takes a polled import's passphrase, exactly once (wiped here).
function wgApiTakeImport(p)
  p = params(p)
  local id = tostring(p.id or "")
  local s, f = SECRETS[id], IMPORT_INFLIGHT[id]
  SECRETS[id] = nil
  if s == nil or f == nil or type(s.passphrase) ~= "string" then
    -- (a repeated take of an import already taken means the helper lost the first answer)
    if f ~= nil then dropImport(id, f.taken and T_LOST or T_TIMED_OUT) end
    return { ok = false, error = "expired" }
  end
  local r = { ok = true, id = id, url = f.url, steam_id = f.steam_id, steam_name = f.steam_name,
              steam_name_hex = hexOf(f.steam_name), color = f.color }
  local x = padded(s.passphrase, p.pad)
  if x ~= nil then r.passphrase_x = x else r.passphrase = s.passphrase end  -- (old helpers: no pad)
  s.passphrase = nil
  f.taken = true
  f.seen = Time.time
  return r
end

-- {id, ok, text}: the import finished; tell that player (wherever they sit now).
function wgApiImportDone(p)
  p = params(p)
  local id = tostring(p.id or "")
  local f = IMPORT_INFLIGHT[id]
  SECRETS[id] = nil
  IMPORT_INFLIGHT[id] = nil
  local delivered = false
  local text = tostring(p.text or "")
  if #text > 2000 then text = text:sub(1, 2000) end
  local sid = (f and f.steam_id) or reqSid(p) or ""
  local color = colorOfSid(sid, (f and f.color) or p.color)
  if text ~= "" then delivered = tell(color, text, (p.ok == true) and GREEN or ORANGE) end
  return { ok = true, delivered = delivered }
end

-- {steam_id? | color?, text}: a private milestone message to one player.
function wgApiNotify(p)
  p = params(p)
  local text = tostring(p.text or "")
  if #text > 2000 then text = text:sub(1, 2000) end
  local color = colorOfSid(reqSid(p) or "", p.color)
  local delivered = false
  if text ~= "" then delivered = tell(color, text, BLUE) end
  return { ok = true, delivered = delivered }
end

-- {token, steam_id}: install the player payload uploaded with wgApiPutChunk(token).
function wgApiSetPlayer(p)
  p = params(p)
  local t = tostring(p.token or "")
  local buf = PUTS[t]
  if buf == nil then return { ok = false, error = "unknown token " .. t } end
  PUTS[t] = nil
  local sid = reqSid(p) or ""
  if not validSid(sid) then return { ok = false, error = "invalid player payload: bad steam_id" } end
  local pl, why = parsePlayer(table.concat(buf.parts), sid)
  if pl == nil then return { ok = false, error = "invalid player payload: " .. tostring(why) } end
  local old = PLAYERS[sid]
  if old and old.hash ~= "" and old.hash == pl.hash then
    local r = playerSummary(sid, old)
    r.ok, r.unchanged = true, true
    return r
  end
  PLAYER_T = PLAYER_T + 1
  installPlayer(pl, PLAYER_T)
  rebuildFullState()
  local r = playerSummary(sid, pl)
  r.ok = true
  return r
end

-- {steam_id}: forget a player's collection (their sheet URLs stay known for restore).
function wgApiClearPlayer(p)
  p = params(p)
  local sid = reqSid(p) or ""
  local removed = PLAYERS[sid] ~= nil
  if removed then
    PLAYERS[sid] = nil
    rebuildFullState()
  end
  return { ok = true, removed = removed }
end

function wgApiListPlayers(p)
  local list = {}
  for sid, pl in pairs(PLAYERS) do list[#list + 1] = { sid = sid, pl = pl } end
  table.sort(list, function(a, b) return a.pl.t > b.pl.t end)
  local out = A()
  for _, e in ipairs(list) do out[#out + 1] = playerSummary(e.sid, e.pl) end
  return out
end

-- {urls}: player sheet URLs (current + historical) to recognise as WikiGacha faces.
function wgApiAddKnownGeneric(p)
  p = params(p)
  local added = 0
  local urls = type(p.urls) == "table" and p.urls or {}
  for i = 1, math.min(#urls, 150) do
    if addKnownExtra(urls[i]) then added = added + 1 end
  end
  if added > 0 then rebuildFullState() end
  return { ok = true, added = added, known_extra = #KNOWN_EXTRA }
end

-- Test hook: start the Import dialogs for `color`, exactly like a button click.
function wgApiImportStart(p)
  p = params(p)
  return importStart(p.color)
end

-- Test hook: pretend the player at `color` has this Steam ID (nil: back to the real one).
function wgApiTestSetSteamId(p)
  p = params(p)
  if type(p.color) ~= "string" then return { ok = false } end
  if p.steam_id == nil then SID_OVERRIDE[p.color] = nil else SID_OVERRIDE[p.color] = tostring(p.steam_id) end
  return { ok = true }
end

-- Test hook: shorten the queue / passphrase timeouts (seconds); nil keeps a value.
function wgApiTestTimeouts(p)
  p = params(p)
  QUEUE_MAX_AGE = tonumber(p.queue) or QUEUE_MAX_AGE
  SECRET_TTL = tonumber(p.secret) or SECRET_TTL
  return { ok = true, queue = QUEUE_MAX_AGE, secret = SECRET_TTL }
end

---------------------------------------------------------------- lifecycle

-- Player collections and extra known URLs from the multiplayer saved state.
local function loadPlayers(extra)
  if type(extra) ~= "table" then return end
  for _, u in ipairs(type(extra.known_extra) == "table" and extra.known_extra or {}) do addKnownExtra(u) end
  local list = type(extra.players) == "table" and extra.players or {}
  local n = #list
  for i, text in ipairs(list) do
    local pl = parsePlayer(text, nil)          -- bad entries are skipped silently
    if pl and PLAYERS[pl.sid] == nil then installPlayer(pl, n - i + 1) end
  end
  PLAYER_T = n
  rebuildFullState(true)
end

local function loadState(script_state)
  local base, extra = splitState(script_state or "")
  STATE_JSON = base
  WG, SHEETS, TOTAL, KNOWN, ACTIVE_BACK = nil, {}, 0, {}, nil
  KNOWN_MTG, MTG_LIST, MTG_BAKED = {}, {}, 0
  PLAYERS, PERSISTED, KNOWN_EXTRA, KNOWN_EXTRA_SET, FULL_STATE, PLAYER_T = {}, {}, {}, {}, nil, 0
  if STATE_JSON == "" then return end
  local ok, d = pcall(JSON.decode, STATE_JSON)
  if not ok or type(d) ~= "table" then loadPlayers(extra); return end
  WG = d
  ACTIVE_BACK = d.back
  for _, u in ipairs(type(d.known) == "table" and d.known or {}) do
    if type(u) == "string" then KNOWN[u] = true end
  end
  for _, u in ipairs(type(d.mtg_known) == "table" and d.mtg_known or {}) do addKnownMtg(u) end
  MTG_BAKED = #MTG_LIST
  for _, s in ipairs(d.sheets or {}) do
    if type(s) == "table" and type(s.url) == "string" and s.url ~= ""
        and type(s.cards) == "table" and #s.cards > 0 then
      local w, h = tonumber(s.w) or 10, tonumber(s.h) or 7
      local cards = {}
      for i = 1, math.min(#s.cards, w * h) do cards[i] = s.cards[i] end
      SHEETS[#SHEETS + 1] = { url = s.url, w = w, h = h, cards = cards }
      KNOWN[s.url] = true
      TOTAL = TOTAL + #cards
    end
  end
  loadPlayers(extra)
end

local function makeUI()
  self.clearButtons()
  self.createButton({ click_function = "wgSkinClick", function_owner = self, label = "Skin selected",
    position = { 0, 0.3, 0.38 }, width = 760, height = 150, font_size = 100,
    color = { 0.1, 0.45, 0.25, 0.95 }, font_color = { 1, 1, 1 },
    tooltip = "Select (highlight) decks/cards first, then click: they get random WikiGacha faces (gameplay "
      .. "unchanged). Magic decks become playable Magic cards while the host's helper is running" })
  self.createButton({ click_function = "wgRestoreClick", function_owner = self, label = "Restore selected",
    position = { 0, 0.3, 0.68 }, width = 760, height = 115, font_size = 80,
    color = { 0.25, 0.25, 0.3, 0.95 }, font_color = { 1, 1, 1 },
    tooltip = "Put the original faces back on the selected decks/cards" })
  local label = (TOTAL > 0) and (TOTAL .. " WikiGacha cards") or "No WikiGacha data"
  self.createButton({ click_function = "wgInfoClick", function_owner = self, label = label,
    position = { 0, 0.3, -0.72 }, width = 640, height = 90, font_size = 64,
    color = { 0, 0, 0, 0.65 }, font_color = { 1, 0.9, 0.6 },
    tooltip = "Collection info" })
  STATUS_ON = watcherOnline()
  self.createButton({ click_function = "wgNoop", function_owner = self,
    label = STATUS_ON and "Host helper: online" or "Host helper: offline",
    position = { 0, 0.3, 0.9 }, width = 520, height = 60, font_size = 44,
    color = { 0, 0, 0, 0.6 }, font_color = STATUS_ON and { 0.5, 1, 0.55 } or { 0.75, 0.75, 0.75 },
    tooltip = "Is 'wikigacha_tts.py watch' running on the host's computer? Needed for Magic decks and for "
      .. "importing collections" })
  STATUS_BTN = 3
  self.createButton({ click_function = "wgImportClick", function_owner = self, label = "Import my collection",
    position = { 0, 0.3, 0.12 }, width = 760, height = 100, font_size = 64,
    color = { 0.15, 0.3, 0.6, 0.95 }, font_color = { 1, 1, 1 },
    tooltip = "Use YOUR WikiGacha cards on this table: upload your backup (renamed to .txt) in Modding > Assets and "
      .. "paste its link (the host's helper does the rest)" })

  self.clearContextMenu()
  self.addContextMenuItem("Skin selected", function(player_color)
    skinClick(player_color, true)
  end)
  self.addContextMenuItem("Restore selected", function(player_color)
    process(selectedOf(player_color), "restore", player_color, false, true)
  end)
  self.addContextMenuItem("Import my collection", function(player_color)
    importStart(player_color)
  end)
  self.addContextMenuItem("Card tags", function(player_color)
    cardInfo(selectedOf(player_color), player_color, "tags")
  end)
end

function onLoad(script_state)
  pcall(function() math.randomseed(os.time()) end)
  loadState(script_state)
  makeUI()
  Wait.time(refreshStatus, 2, -1)
  Wait.time(wgNoteSelections, 0.25, -1)
end

-- The baked state (with the known MTG URL list kept up to date by persistKnownMtg), wrapped
-- with the player collections when there are any (see the header). Never holds a passphrase.
function onSave()
  return FULL_STATE or STATE_JSON
end
