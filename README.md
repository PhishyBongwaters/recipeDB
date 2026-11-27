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
all equivalents. The "Show metric" button converts every ingredient
on the page at once, and "Show US units" switches them back.

- `/` — recipe list, with a search box (searches title, description
  and ingredients; also `/?q=beef`)
- `/add` — add-recipe form: title, times, serves, oven/pan,
  ingredients (one per line) and steps (one per line). The slug is
  auto-generated from the title unless you enter one. Saving
  redirects to the new recipe's page. The same page has an Import
  box: paste a recipe page URL or a YouTube link and it fills the
  form for you to check and save (see Importing below).
- `/import?url=...` — import a recipe from a URL into the add form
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

## Importing

Paste a URL into the Import box on `/add`. The form is filled in
for you — check it, fix anything, then save. Nothing is saved
until you press Save.

- **Recipe pages:** the page is fetched and its schema.org Recipe
  JSON-LD block is read (title, ingredients, steps, times, serves).
  The fetch uses a plain curl-style user agent: browser user agents
  get Cloudflare-blocked on some recipe sites. Pages without recipe
  details fail with a plain error instead of guessing.
- **YouTube:** title, description and English captions come from
  yt-dlp. Ingredients usually come from the description's
  Ingredients section, steps from a Method/Instructions section
  there, or as a draft picked out of the transcript (sentences with
  a cooking verb). YouTube rate-limits the default client after a
  burst of imports — the importer retries once as the android
  client, which usually still answers. A proper transcript-to-recipe
  parse needs the Ollama step — see `parse_steps_with_llm` in
  `app.py`.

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
