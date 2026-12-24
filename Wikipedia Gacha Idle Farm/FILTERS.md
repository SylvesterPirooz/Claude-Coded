# Filters: which article goes on which Magic card

When you skin a Magic deck, two filters choose the WikiGacha article for each card:

1. **Card type:** some articles are only allowed on some cards.
2. **Color:** among the allowed articles, the ones that suit the card's color go first.

Both read the article's short description and its WikiProject tags on Wikipedia, which are saved in `.wgtts-cache/wiki_tags_en.json`. Only English cards have them. Decks that aren't Magic get random articles, and `--random` turns every filter off.

## 1. Card type

| Article about | Only goes on | Examples | Not included |
|---|---|---|---|
| **A person** | Creatures | People, bands, families, peoples, gods, fictional characters | Pages about a name or who shares it, and "List of ..." articles (any card) |
| **An animal** | Creatures | Fish, spiders, dogs, dinosaurs, penguins, chickens | Plants and fungi (any card) |
| **A flying animal** | Cards with flying | Birds, bats, pterosaurs and all insects ("bugs") | Flightless birds, fleas and lice (these are plain animals) |
| **An aircraft or spacecraft** | Cards with flying | Planes, jets, helicopters, gliders, airships, rockets, satellites, space stations | Airlines, aircraft makers, engines |
| **A vehicle** | Vehicle cards | Cars, trucks, motorcycles, bicycles, trains, ships, submarines, tanks, wagons | Car makers, bus companies |
| **An event** | Instants and sorceries | Battles, wars, elections, disasters, tournaments, festivals, trials, epidemics | |
| **A town or municipality** | Lands, of any color, basic or not | Cities, towns, villages, suburbs, neighborhoods, counties, local districts, city-states | Regions, states, countries; ruined cities (black); holy cities (white) |
| **A place of transportation** | Colorless lands | Railway stations and lines, airports, roads, bridges, tunnels, ports, lighthouses, metro systems | Canals (blue) |
| **A song or album** | Instants and sorceries | Songs, singles, albums, EPs, soundtracks, symphonies, hymns | Bands, quartets and musicians (people); music in general, like "Hymn" or "Studio album" (any card) |
| **Anything else** | Any card | Companies, teams, ideas, nature, science, and the four groups below | |

**These go first on some cards, but any other card may still get one:**

| Article about | Goes first on | Examples | Not included |
|---|---|---|---|
| **A story or game** | Enchantments, Sagas above all | Films, TV shows, episodes, books, plays, operas, poems, comics, video and board games | Magazines, TV channels, studios |
| **A building** | Lands, of any color, basic or not | Museums, houses, castles, hotels, stadiums, schools, churches, monuments | Companies and organizations |
| **A weapon or clothing** | Equipment, then other artifacts | Guns, swords, bombs, armor, hats, dresses, jewelry | |
| **An object, food or artwork** | Artifacts | Tools, instruments, phones, furniture, dishes, drinks, paintings, sculptures, medals | Software, materials, chemicals |

An article is only ever one of these. If it could be several, the order is: event, person, animal, town, aircraft, vehicle, place of transportation, song, story, building, weapon or clothing, object.

### What each card can get

| Card | Picks first | Can also get |
|---|---|---|
| Basic land | An exact color match, then a town or building, or a wider color match (even chance) | Anything else |
| Other land that makes colored mana | A town or building, or an exact color match (even chance) | Anything else |
| Colorless land (makes no colored mana, like Wastes or Evolving Wilds) | A town, building or place of transportation, or an exact color match if its other abilities have a color (even chance) | Anything else |
| Creature with flying | A flying animal or an aircraft | People, other animals, anything else |
| Creature without flying | A color match | People, animals that don't fly, anything else |
| Vehicle with flying | An aircraft, then another vehicle, then a flying animal | Anything else |
| Vehicle without flying | A vehicle that isn't an aircraft | Anything else |
| Other permanent with flying | A flying animal or an aircraft | Anything else |
| Instant, sorcery | An event or a song, or an exact color match (even chance) | Anything else |
| Saga | A story or game | Anything else |
| Other enchantment | A story or game, or an exact color match (even chance) | Anything else |
| Equipment | A weapon or clothing, then another object | Anything else |
| Other artifact | An object, weapon or clothing, or an exact color match (even chance) | Anything else |
| Planeswalker, battle | A color match | Anything else |

"Anything else" is the last row of the first table. Stories, buildings, weapons, clothing and objects come last there, so they are left for the cards that ask for them.

- **With a color:** a building or object that has one (a church is white, a phone blue) is only asked for by cards of that color, or by colorless cards once the cards of that color have chosen.

- **Cards with several types** count as the first of these: land, instant or sorcery, Vehicle, creature, Equipment, enchantment, artifact. So land creatures like Dryad Arbor are lands, artifact creatures and enchantment creatures are creatures, and an enchantment artifact is an enchantment.
- **When there are few:** Equipment chooses before other artifacts, and Sagas before other enchantments.
- **Flying** means the card has the keyword itself. Cards that give flying to something else, or only have it at times (like after leveling up), don't count.
- **Two-sided and split cards:** each side or half is checked by itself. A split card like Fire // Ice has one picture for both halves, so the article with the picture may match the color of either half.

## 2. Color

| Color | Exact theme (first choice) | Wider theme (second choice) |
|---|---|---|
| **White**, Plains | Places of worship, religion, holy cities | Law, peace treaties, parliaments, castles and forts, hospitals |
| **Blue**, Island | Energy, technology, computers, engineering | Rivers, lakes, seas, islands, canals, sciences, schools, libraries |
| **Black**, Swamp | Cemeteries, burials, historical and archaeological sites, diseases and plagues | (none) |
| **Red**, Mountain | Mountains, volcanoes, hills | Earthquakes and wars as ideas, deserts |
| **Green**, Forest | National parks, nature reserves, forests | Plants, animals, fungi |

Any other animal is also a wider match for green, even if its tags don't say so.

### People by what they did

The first job in the article's short description decides. It counts as an exact match, so these people are picked as often as anything else of that color, but still only for creatures.

| Color | People | Why |
|---|---|---|
| **White** | Lawyers, judges, police, clergy, saints, soldiers and officers, doctors, nurses | Law, order, faith and healing |
| **Blue** | Scientists, scholars, teachers, engineers, inventors, architects, astronauts, writers, journalists, chess players | Knowledge and invention |
| **Black** | Criminals, pirates, spies, terrorists, villains, business people | Ambition at any cost |
| **Green** | Athletes, coaches, explorers, mountaineers, farmers, hunters, conservationists | Strength and nature |
| **No color** | Leaders: politicians, royalty, nobles, presidents, activists, diplomats, officials | Left out on purpose |
| **No color for now** | Actors, musicians, artists, directors, models, bands | Not decided yet |

- "American lawyer and politician" is white, "American politician and lawyer" has no color.
- Someone without a known job gets a wider match if their tags name a sport (green), a science (blue) or saints (white). Otherwise they have no color.
- Being a victim or survivor, or a relative of someone, doesn't count as a job.
- Gods keep the color of their own theme.

### Good to know about colors

- **These never have a color:** events, songs and albums, towns, vehicles, aircraft and places of transportation. Films, books, games and sports teams have none either.
- **Plagues and wars that happened** (the Black Death, World War II) are events, so they have no color. A disease itself is still black.
- **The `Death` tag isn't used**, since too many articles have it.
- **A land's color** is the mana it makes, or the color of its other abilities if it makes none. A card with several colors can match any of them.
- **An article that suits two colors equally** can go on either.

## 3. When articles run out

1. A picture matters more than a match: articles with a picture are used up first. Second halves, adventures and flip sides only show the name, so there it is the other way around.
2. Then the card gets an allowed article without a picture.
3. An article nobody has looked up on Wikipedia yet could be about anything, so it is only used when no other allowed article is left.
4. If every allowed article is used, two cards share one. A card gets the wrong kind of article only if you own nothing else.

## Checking a card

- In the game, select a skinned card and type `!wg tags` in chat. It shows what the article is about, its color and why.
- `wikigacha_tts.py tags` counts your cards per color and per card type.
- `wikigacha_tts.py tags find WORD` searches your cards.

The rules go by short descriptions that people wrote, so an oddly described article can end up in the wrong group. They are in `wgtts/wikitags.py` (what an article is about) and `wgtts/mtg/plan.py` (which card gets it). Changing them needs no new Wikipedia lookups: restart `watch` and skin the deck again.
