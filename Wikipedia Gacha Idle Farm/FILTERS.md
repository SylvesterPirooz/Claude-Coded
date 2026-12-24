# Filters: which article goes on which Magic card

When you skin a Magic deck, two filters choose the WikiGacha article for each card:

1. **Card type:** some articles are only allowed on some cards.
2. **Color:** among the allowed articles, the ones that suit the card's color go first.

Both read the article's short description and its WikiProject tags on Wikipedia, which are saved in `.wgtts-cache/wiki_tags_en.json`. Only English cards have them. Decks that aren't Magic get random articles, and `--random` turns every filter off.

## 1. Card type

| Article about | Only goes on | Examples | Not included |
|---|---|---|---|
| **A person** | Creatures | People, bands, families, peoples, gods, fictional characters | |
| **An animal** | Creatures | Fish, spiders, dogs, dinosaurs, penguins, chickens | Plants and fungi (any card) |
| **A flying animal** | Cards with flying | Birds, bats, pterosaurs and all insects ("bugs") | Flightless birds, fleas and lice (these are plain animals) |
| **An aircraft or spacecraft** | Cards with flying | Planes, jets, helicopters, gliders, airships, rockets, satellites, space stations | Airlines, aircraft makers, engines |
| **A vehicle** | Vehicle cards | Cars, trucks, motorcycles, bicycles, trains, ships, submarines, tanks, wagons | Car makers, bus companies |
| **An event** | Instants and sorceries | Battles, wars, elections, disasters, tournaments, festivals, trials, epidemics | |
| **A town or municipality** | Lands, of any color, basic or not | Cities, towns, villages, suburbs, neighborhoods, counties, local districts, city-states | Regions, states, countries; ruined cities (black); holy cities (white) |
| **A place of transportation** | Colorless lands | Railway stations and lines, airports, roads, bridges, tunnels, ports, lighthouses, metro systems | Canals (blue) |
| **Anything else** | Any card | Objects, buildings, companies, books, films, ideas | |

An article is only ever one of these. If it could be several, the order is: event, person, animal, town, aircraft, vehicle, place of transportation.

### What each card can get

| Card | Picks first | Can also get |
|---|---|---|
| Basic land | An exact color match, then a town or a wider color match (even chance) | Anything else |
| Other land that makes colored mana | A town or an exact color match (even chance) | Anything else |
| Colorless land (makes no colored mana, like Wastes or Evolving Wilds) | A town or a place of transportation, or an exact color match if its other abilities have a color (even chance) | Anything else |
| Creature with flying | A flying animal or an aircraft | People, other animals, anything else |
| Creature without flying | A color match | People, animals that don't fly, anything else |
| Vehicle with flying | An aircraft, then another vehicle, then a flying animal | Anything else |
| Vehicle without flying | A vehicle that isn't an aircraft | Anything else |
| Other permanent with flying | A flying animal or an aircraft | Anything else |
| Instant, sorcery | A color match | Events, anything else |
| Artifact, enchantment, planeswalker, battle | A color match | Anything else |

"Anything else" is the last row of the first table.

- **Land creatures** like Dryad Arbor count as lands. **Artifact creatures** count as creatures.
- **Flying** means the card has the keyword itself. Cards that give flying to something else, or only have it at times (like after leveling up), don't count.
- **Two-sided and split cards:** each side or half is checked by itself.

## 2. Color

| Color | Exact theme (first choice) | Wider theme (second choice) |
|---|---|---|
| **White**, Plains | Places of worship, religion, holy cities | Law, parliaments, castles and forts, hospitals |
| **Blue**, Island | Energy, technology, computers, engineering | Rivers, lakes, seas, islands, canals, sciences, schools, libraries |
| **Black**, Swamp | Cemeteries, burials, historical and archaeological sites, diseases and plagues | (none) |
| **Red**, Mountain | Mountains, volcanoes, hills | Battles and wars, earthquakes, deserts, wildfires |
| **Green**, Forest | National parks, nature reserves, forests | Plants, animals, fungi |

- **No color:** single persons (gods and peoples can have one), towns, vehicles, aircraft and places of transportation. Works such as films, albums and books, and sports teams, have none either.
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
