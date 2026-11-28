# The Campaign

- **Status:** live preservation record — the structure and framing are written
  from the game and from this project's measurements. **The mission list is
  not shipped in this repository.** Mission titles live in your own installed
  copy (`data/language/<language>.dat`) and are read locally by Onslaught CE or
  `tools/language_dat_decode.py` rather than transcribed here.
- **Last updated:** 2026-11-27
- **Summary:** how the campaign is shaped, what the mission numbering means, and
  why mission titles are read from your own install rather than copied here.

## What you are playing

You are Hawk Winter, and for most of the campaign you are the only Battle Engine
the Forseti have. That is the premise the missions are built around: you arrive
where the line is failing, and the line is failing in more than one place at
once. The game is unusually willing to let you lose ground somewhere else while
you are busy — the artillery you did not silence keeps firing, the landing craft
you did not intercept keeps unloading.

It is a first-person war game that happens to be piloted from inside a mech,
rather than a mech game. The briefings talk about beachheads and supply, not
loadouts.

## How the missions are numbered

The game numbers levels `N.NN` — a chapter, then a mission inside it. The number
is not decoration: it is the level's real identity everywhere in the game's own
files, in the save format, and in Onslaught CE and this Toolkit's tools. `1.00`
is the training level.

Some numbers appear twice. Where the campaign returns to a map later in the war,
the game keeps the same code and gives it a different title — the same ground,
after things have gone worse. See [worlds.md](worlds.md) for the complete 43-node
career graph and every additional shipped numeric world.

The measured PC, Xbox, and PlayStation 2 language tables carry the same 43
mission codes and titles in American, English, French, German, Italian, and
Spanish. PS2's canonical tables are byte-identical to PC; Xbox Europe, Korea,
and USA carry byte-identical copies of the smaller Xbox tables. See
[The Same War on Different Platforms](platform-content-variants.md).

## Why the list is read from your game rather than printed here

The names are the game's own text. They live in
`data/language/<language>.dat` in your installation, alongside about two and a
half thousand other strings — every line of dialogue, every menu label, every
briefing. Onslaught CE and this Toolkit's `tools/language_dat_decode.py` /
`tools/content_catalog.py` read that file directly from your own install, so
that the names you see are the ones your copy actually uses.

What this project does not do is copy them into the repository. Shipping the
game's text inside a freely downloadable repository is redistributing the game's
content, which is not this project's to redistribute — and it would also pin one
language's names instead of reading whichever language your copy uses.
