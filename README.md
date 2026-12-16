# recipeDB

A small, containerized recipe database. Python standard library only —
no pip dependencies, so the image build is just Python + the app.

Storage is SQLite, in a Docker named volume (`recipedb-data`), not in
the repo and not in the image. Rebuilding the container keeps recipes.

## Run

```sh
docker compose up --build
```

Then open http://localhost:8080

The UI is dark by default, with a Light/Dark toggle in the header.
Your choice is remembered in the browser (localStorage).

Each recipe page is a board of section cards — Recipe, Ingredients,
Steps, Details. Drag a card by its header to move it, drag its
bottom-right corner to resize it. The layout is saved per recipe in
the browser (localStorage), and the Reset layout button restores the
default arrangement.

Tap any measurement in the ingredients to convert it (cups ↔ tbsp ↔
tsp ↔ ml ↔ fl oz ↔ L, pounds ↔ oz ↔ g ↔ kg); hover over it to see
all equivalents. Drink measures work too (cl, shot, jigger, pony,
dash, drop, splash), and a bare "oz" of a liquid — "2 oz gin" — reads
as fluid ounces, while "8 oz chicken" still reads as weight. The
"Show metric" button converts every ingredient on the page at once,
and "Show US units" switches them back.

- `/` — recipe list, with a search box (searches title, description
  and ingredients; also `/?q=beef`), tag filter links (`/?tag=drink`)
  and a ★ Favorites filter (`/?favorite=1`); favorites sort first and
  every card has a one-tap ☆/★ favorite button
- `/add` — add-recipe form: title, times, serves, oven/pan,
  ingredients (one per line) and steps (one per line). The slug is
  auto-generated from the title unless you enter one. Saving
  redirects to the new recipe's page. The same page has an Import
  box: paste a recipe page URL or a YouTube link and it fills the
  form for you to check and save (see Importing below).
- `/bar` — My bar: your cabinet list. Add one item at a time, or
  paste a list (one per line; commas also work), and remove items
  with the × button. The page groups drink recipes as Can make now,
  Need 1, Need 2 and Need 3+, and lists the missing ingredients on
  each card. Matching uses a keyword/alias table (gin, limes, sweet
  vermouth, Kahlúa…) and skips ice, garnish, rim, "for serving" and
  optional ingredient lines; the "How bar items match ingredients"
  table shows what each bar item counts as. Styles stay distinct —
  generic whiskey does not cover bourbon, rye or scotch, sweet and
  dry vermouth do not cover each other (an unspecified "vermouth"
  counts as neither — name the bottle), and tonic water is not
  water. The list is stored in the database (`bar_items` table).
- `/import?url=...` — import a recipe from a URL into the add form.
  Runs in the background with a progress indicator (fetch →
  captions/audio → structuring) and an elapsed timer; the form
  fills in when it finishes. Progress is polled at
  `/import/status/<job>` (JSON).
- `/recipes/easy-meatloaf` — one recipe
- `/api/recipes` — all recipes as JSON (also accepts `?q=`)
- `/api/recipes/easy-meatloaf` — one recipe as JSON
- `/health` — health check

Recipes added through the form are saved in the SQLite volume, not
in `data/seed.json` — so they survive restarts and rebuilds, but
they are not committed to the repo. To share a recipe, add it to
`data/seed.json` as well (or export it from `/api/recipes/<slug>`).

## Seeding

On every start, the app inserts any recipe from `data/seed.json`
whose slug is not already in the database. So a new seed recipe
reaches an existing database on the next restart — no fresh volume
needed. Seeding never overwrites or duplicates existing recipes.
To reseed from scratch, stop the container and drop the volume
(`docker compose down -v`), then start again — that deletes all
recipes, so only do it on purpose.

Where the seed lives: in the repo it is `data/seed.json`; in the
container it is copied to `/app/data/seed.json`. `/data` itself
holds only the SQLite database (`recipes.db`), not the seed file.

## Adding recipes

Use the `/add` form in the running app, or add an entry to
`data/seed.json` before first run. Form-added recipes live in the
volume only; seed entries are the ones shared in the repo.

## Editing recipes

Every recipe page has an Edit link. It opens the same form, prefilled
with every field — title, description, source, times, serves, oven,
pan, done temperature, storage, ingredients, steps — and a "Tried it"
checkbox. Saving replaces all of it. The slug never changes, so an
edited title keeps its URL. Ingredient groups (dough / boiling water
bath / toppings on the bagel) show as `[Part]` header lines in the
ingredients box and are kept through an edit.

## Tags

Recipes can carry tags — food, drink, sauce, or anything else,
comma-separated in the Tags field on the add and edit forms. The list
page shows every tag in use as a filter link, and `/?tag=drink` shows
only that tag. Tags appear on list cards and on the recipe page, and
in the JSON API as a list.

Tags are also auto-detected from the title and ingredients when a
recipe is saved: a drink gets `drink` plus its base spirits (`gin`,
`vodka`, `rum`, `tequila`, `whiskey`, `brandy`, `kahlua`…), a sauce
gets `sauce`, everything else gets `food`. Detection is ordered so
"meatballs in tomato sauce" stays food, a steak sauce stays sauce,
and bourbon chicken or rum cake stay food despite the spirits.
Detected tags merge with tags typed by hand (a hand-typed food /
drink / sauce category wins over a different detected one), and
imports prefill the Tags field with the detected tags so you can see
and change them before saving. Recipes already in the database with
no tags at all are backfilled the same way on start; recipes that
already have tags are never retagged.

## Tried

A recipe you have made gets a ✓ Tried mark: tick "Tried it" on the
add or edit form, or hit "Mark as tried" on the recipe page (it flips
back with "✓ Tried — unmark"). Tried recipes show the mark on the
list and a chip on the recipe page.

## Favorites

Hit the ☆ button on a list card or the recipe page to star a recipe
(it flips back to ☆ the same way), or tick "★ Favorite" on the add
or edit form. Favorites sort to the top of the list, show a ★ mark
on their card and a ★ Favorite chip on the recipe page, and
`/?favorite=1` (the ★ Favorites link on the list page) shows only
favorites. The JSON API carries the flag as `favorite`.

## Deleting recipes

Every recipe page and list card has a Delete link. It opens a
confirmation page — deleting removes the recipe, its ingredients
and its steps. A deleted recipe stays deleted: its slug is
remembered in the database, so a seed recipe will not come back
on the next restart. Adding a recipe with the same slug again
clears that record.

## Importing

Paste a URL into the Import box on `/add`. The form is filled in
for you — check it, fix anything, then save. Nothing is saved
until you press Save.

The import runs in the background: the page shows a progress
indicator with the current step (fetching, captions, transcribing
audio, structuring) and an elapsed timer, and the form fills in
when it finishes. The form stays disabled while the import runs
so it can't overwrite anything you're typing.

- **Recipe pages:** the page is fetched and its schema.org Recipe
  JSON-LD block is read (title, ingredients, steps, times, serves).
  The fetch uses a plain curl-style user agent: browser user agents
  get Cloudflare-blocked on some recipe sites. Pages with no JSON-LD
  (old plain-HTML sites like donair.org) fall back to reading the
  page text — main-content paragraphs/lists split on a
  Directions/Instructions heading, "N each of" groups expanded,
  oven temperature and bake time picked out of the steps. Pages
  without recipe details fail with a plain error instead of guessing.
- **YouTube:** title, description and English captions come from
  yt-dlp. Ingredients usually come from the description's
  Ingredients section, steps from a Method/Instructions section
  there. Otherwise the transcript is structured into ingredients
  and steps by the local Ollama model (`qwen2.5:3b`, see Local AI
  below), falling back to a rough draft picked out of the transcript
  when the model is down. When captions are missing or rate-limited,
  the audio track is transcribed with the whisper service instead —
  that takes a few minutes on CPU.

## Local AI (1070-d)

YouTube imports use two small services running on the host:

- **Ollama** (`http://1070-d:11434`) — model `qwen2.5:3b`,
  user-space install in `/home/phishy/ollama`, models in
  `/mnt/ssd1/ollama-models`. On the GPU since 2026-11-27 (GTX
  1070, driver 580.105.08): ~424 tok/s prompt eval, ~60 tok/s
  decode, about 5x the old CPU speed.
- **Whisper** (`http://1070-d:8899`) — `faster-whisper` base model
  in `/home/phishy/whisper` (venv), transcribes a video's audio
  track when captions fail.

Both are started by `/home/phishy/start-services.sh` (also in
`@reboot` cron) and reached from the container as
`host.docker.internal`. The app talks to them only during an
import; if either is down, the import degrades gracefully
(draft steps, no audio fallback) instead of failing.

## Recipes in the seed

- Easy Meatloaf, from Allrecipes:
  https://www.allrecipes.com/recipe/16354/easy-meatloaf/
  Prep 15 mins, cook 1 hr, serves 8, done at 160°F in the middle.
- New York Style Bagel, from Urban Farm and Kitchen:
  https://urbanfarmandkitchen.com/new-york-style-bagel-recipe/
  Bake 20-25 mins at 425°F, makes 6 large or 9 small bagels.
  Note: the page gives no prep/total time or single serving count,
  so those fields are left blank in the seed rather than guessed.

## Layout

- `app.py` — the whole app: HTTP server + SQLite + seeding
- `data/seed.json` — seed recipes, loaded only into an empty database
- `Dockerfile` — python:3.12-slim image
- `docker-compose.yml` — app + named volume for `/data`
