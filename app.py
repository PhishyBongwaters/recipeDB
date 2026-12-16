#!/usr/bin/env python3
"""recipeDB: a tiny recipe database, Python standard library only.

Storage is SQLite. The database file lives outside the repo (in the
container, a named volume mounted at /data), so rebuilding the image
never wipes recipes. On every start, the app inserts any recipe from
data/seed.json whose slug is not already in the database — so a new
seed recipe reaches an existing database too. It never overwrites
existing recipes.

In the container, the seed file is at /app/data/seed.json (copied in
by the Dockerfile). /data holds only the SQLite database, recipes.db.

Routes:
  GET /                     recipe list (HTML), ?q= searches title,
                            description and ingredients; ?tag= filters
                            by tag (food, drink, sauce…); ?favorite=1
                            shows favorites only (favorites sort
                            first, marked ★). Tags are set on the
                            add/edit form, comma-separated, and shown
                            on list cards and recipe pages. Saving a
                            recipe also auto-tags it from its title
                            and ingredients (drink + spirit, sauce, or
                            food) merged with any tags typed by hand;
                            untagged recipes already in the database
                            are backfilled the same way on start.
  GET /add                  add-recipe form (HTML)
  POST /add                 save a new recipe, redirect to its page
  GET /bar                  My bar (HTML): the cabinet list (add a
                            single item or paste a list, remove items),
                            the matching table, and the drink views:
                            Can make now, Need 1, Need 2, Need 3+.
                            Matching skips ice, garnish, rim, "for
                            serving" and optional ingredient lines.
  POST /bar/add             add one bar item (`item`) and/or a pasted
                            list (`items`, one per line; commas also
                            split), redirect to /bar
  POST /bar/remove          remove a bar item by id, redirect to /bar
  GET /import?url=...       start a background import and show a
                            progress indicator while it fetches the
                            page/video, transcribes audio and
                            structures it — the add form fills in
                            when the job finishes
  GET /import/status/<job>  import job progress (JSON)
  GET /recipes/<slug>       one recipe (HTML) — a board of draggable,
                            resizable section cards (Recipe, Ingredients,
                            Steps, Details); layout is saved per recipe
                            in the browser, with a Reset layout button.
                            Tap a measurement to convert it (cup/tbsp/
                            tsp/ml/fl oz/L, lb/oz/g/kg; drinks too: cl,
                            shot, jigger, pony, dash — and bare "oz" of a
                            liquid reads as fl oz); hover shows all
                            equivalents. "Show metric" converts them all.
  GET /recipes/<slug>/delete confirm deleting a recipe (HTML)
  POST /recipes/<slug>/delete delete it, redirect to the list. A deleted
                            recipe stays deleted: its slug is remembered
                            and seed() never re-inserts it, and re-adding
                            the same slug clears that record.
  GET /recipes/<slug>/edit  edit form, prefilled with every field (HTML)
  POST /recipes/<slug>/edit save the edited recipe, redirect to its page.
                            The slug never changes, so an edited title
                            keeps its URL. Ingredient groups round-trip
                            as [Part] header lines in the textarea.
  POST /recipes/<slug>/tried flip the recipe's tried flag, redirect
                            back to the recipe page. Also settable from
                            the "Tried it" checkbox on the add/edit form;
                            tried recipes show a ✓ Tried mark on the list
                            and a chip on the recipe page.
  POST /recipes/<slug>/favorite flip the recipe's favorite flag,
                            redirect back to where the button was
                            (list card or recipe page). Also settable
                            from the "Favorite" checkbox on the
                            add/edit form; favorites show a ★ mark on
                            the list and a chip on the recipe page.
  GET /api/recipes          all recipes (JSON), ?q= filters the same way
  GET /api/recipes/<slug>   one recipe (JSON)
  GET /health               {"status": "ok"}

Recipes added through the form go into the SQLite database (the
volume), not into data/seed.json.

Environment:
  RECIPEDB_PATH  SQLite path, default /data/recipes.db
  RECIPEDB_SEED  seed JSON path, default data/seed.json next to app.py
  PORT           listen port, default 8080
"""

import html
import json
import os
import re
import secrets
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unicodedata
from glob import glob
from html.parser import HTMLParser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, quote, unquote, urlparse
from urllib.request import Request, urlopen

BASE = Path(__file__).resolve().parent
DB_PATH = Path(os.environ.get("RECIPEDB_PATH", "/data/recipes.db"))
SEED_PATH = Path(os.environ.get("RECIPEDB_SEED", BASE / "data" / "seed.json"))
PORT = int(os.environ.get("PORT", "8080"))

SCHEMA = """
CREATE TABLE IF NOT EXISTS recipes (
    id INTEGER PRIMARY KEY,
    slug TEXT UNIQUE NOT NULL,
    title TEXT NOT NULL,
    description TEXT DEFAULT '',
    source TEXT DEFAULT '',
    submitted_by TEXT DEFAULT '',
    prep_time TEXT DEFAULT '',
    cook_time TEXT DEFAULT '',
    total_time TEXT DEFAULT '',
    serves INTEGER,
    oven_temperature TEXT DEFAULT '',
    pan TEXT DEFAULT '',
    done_temperature TEXT DEFAULT '',
    storage TEXT DEFAULT '',
    tried INTEGER NOT NULL DEFAULT 0,
    tags TEXT DEFAULT '',
    favorite INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS ingredients (
    id INTEGER PRIMARY KEY,
    recipe_id INTEGER NOT NULL REFERENCES recipes(id),
    position INTEGER NOT NULL,
    part TEXT DEFAULT '',
    text TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS steps (
    id INTEGER PRIMARY KEY,
    recipe_id INTEGER NOT NULL REFERENCES recipes(id),
    position INTEGER NOT NULL,
    text TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS deleted (
    -- Slugs deleted by the user. seed() never re-inserts these, so a
    -- deleted seed recipe stays deleted across restarts. Re-adding a
    -- recipe with the same slug clears its row (see insert_recipe).
    slug TEXT PRIMARY KEY,
    deleted_at TEXT DEFAULT (datetime('now'))
);
CREATE TABLE IF NOT EXISTS bar_items (
    -- "My bar": the cook's cabinet list. `name` is shown as typed;
    -- `norm` is the lowercase, accent-free key used for matching and
    -- to stop duplicates ("Gin" and "gin" are one item).
    id INTEGER PRIMARY KEY,
    name TEXT NOT NULL,
    norm TEXT NOT NULL UNIQUE
);
"""


def connect():
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


# --- Auto tags ---
# A recipe is tagged from its title and ingredients so adding a drink
# does not mean remembering to type "drink, gin" by hand. Detection
# is deliberately conservative and ordered: an explicit drink title
# wins, then a sauce title (but "meatballs in tomato sauce" is food,
# not sauce), then a food title (bourbon chicken and rum cake stay
# food even though they contain spirits), then drink ingredients,
# then a sauce-shaped ingredient list, and food is the default.
# Spirit tags follow the house style already in the database: base
# spirits plus kahlua, not every liqueur, wine float or garnish.

def _norm_text(text):
    """Lowercase, accent-free text for keyword matching (Kahlúa)."""
    text = unicodedata.normalize("NFKD", text or "")
    text = "".join(c for c in text if not unicodedata.combining(c))
    return text.lower().replace("’", "'")


# (tag, pattern) — order here is only a tie-break; detected spirits
# are ordered by where they first appear in the ingredients.
_SPIRIT_PATTERNS = [
    ("gin", r"\bgin\b"),
    ("vodka", r"\bvodka\b"),
    ("rum", r"\brum\b"),
    ("tequila", r"\btequila\b"),
    ("mezcal", r"\bmezcal\b"),
    ("whiskey", r"\b(?:whiskey|whisky|bourbon|scotch)\b|\brye whiskey\b"),
    ("brandy", r"\b(?:brandy|cognac)\b"),
    ("kahlua", r"\bkahlua\b|\bcoffee liqueur\b"),
]

# Drink ingredients that are not base spirits: liqueurs, fortified
# wine, mixers and bitters. Wine/beer are matched after stripping
# "wine vinegar" / "ginger beer" / "root beer" (see detect_tags).
_DRINK_INGREDIENT = re.compile(
    r"\b(?:aperol|campari|vermouth|chartreuse|maraschino|cointreau"
    r"|triple sec|chambord|baileys|irish cream|amaro|absinthe|lillet"
    r"|prosecco|champagne|cava|sake|soju|schnapps|liqueur|bitters"
    r"|club soda|soda water|sparkling water|tonic water|ginger ale"
    r"|wine|beer)\b"
)

_DRINK_TITLE = re.compile(
    r"\b(?:cocktail|mocktail|martini|margarita|negroni|daiquiri|mojito"
    r"|spritz|spritzer|sangria|eggnog|mulled wine|bloody mary"
    r"|moscow mule|old fashioned|manhattan|mimosa|bellini|lemonade"
    r"|smoothie|milkshake|fizz|cooler|refresher|punch)\b"
)

_SAUCE_TITLE = re.compile(
    r"\b(?:sauce|dressing|marinade|chimichurri|aioli|salsa|gravy"
    r"|glaze|dip)\b"
)

_FOOD_TITLE = re.compile(
    r"\b(?:meatloaf|meatballs?|chicken|beef|pork|steak|ribs?|wings?"
    r"|salmon|shrimp|pasta|spaghetti|lasagna|pizza|burger|sandwich"
    r"|bagel|bread|loaf|cake|cookies?|brownies?|muffins?|pie|soup"
    r"|stew|chili|curry|casserole|roast|salad|tacos?|burritos?"
    r"|pancakes?|waffles?|omelettes?|omelets?)\b"
)

_TAG_CATEGORIES = {"food", "drink", "sauce"}


def _ingredient_texts(ingredients):
    texts = []
    for item in ingredients or []:
        if isinstance(item, str):
            texts.append(item)
        elif isinstance(item, dict):
            texts.append(item.get("text", ""))
        elif isinstance(item, (list, tuple)) and len(item) >= 2:
            texts.append(str(item[1]))
    return texts


def detect_tags(title, ingredients):
    """Tags detected from a recipe's title and ingredients.

    Returns an ordered list like ["drink", "gin", "vodka"],
    ["sauce"] or ["food"]. Pure function of the recipe text, so it
    is used the same way on save, on import preview, and when
    backfilling untagged recipes already in the database.
    """
    title_n = _norm_text(title)
    ing_n = _norm_text("\n".join(_ingredient_texts(ingredients)))
    # False friends: vinegar and soft drinks are not wine/beer.
    ing_clean = re.sub(r"\b(?:red |white )?wine vinegar\b", "vinegar", ing_n)
    ing_clean = re.sub(r"\b(?:ginger|root) beer\b", "soda", ing_clean)

    spirits = []
    for tag, pattern in _SPIRIT_PATTERNS:
        m = re.search(pattern, ing_clean)
        if m:
            spirits.append((m.start(), tag))
        elif re.search(pattern, title_n):
            spirits.append((len(ing_clean) + 1, tag))
    spirit_tags = [tag for _pos, tag in sorted(spirits)]

    syrup_citrus = (
        "simple syrup" in ing_clean
        and re.search(r"\b(?:lemon|lime) juice\b", ing_clean)
    )
    drink_ingredient = bool(
        spirit_tags or _DRINK_INGREDIENT.search(ing_clean) or syrup_citrus
    )

    # "Meatballs in tomato sauce" is a dish in a sauce, not a sauce.
    food_in_sauce = bool(
        re.search(r"\bin (?:a |the )?(?:\w+ )?sauce\b", title_n)
        and _FOOD_TITLE.search(title_n)
    )
    if _DRINK_TITLE.search(title_n):
        category = "drink"
    elif _SAUCE_TITLE.search(title_n) and not food_in_sauce:
        category = "sauce"
    elif _FOOD_TITLE.search(title_n):
        category = "food"
    elif drink_ingredient:
        category = "drink"
    elif (
        "ketchup" in ing_clean
        and re.search(r"\b(?:vinegar|molasses|brown sugar)\b", ing_clean)
        and not re.search(r"\b(?:ground beef|ground pork|chicken|flour)\b",
                          ing_clean)
    ):
        category = "sauce"
    else:
        category = "food"

    if category == "drink":
        return ["drink"] + spirit_tags
    return [category]


def merge_tags(existing, detected):
    """Merge detected tags with hand-typed ones, normalized.

    Detected tags come first (drink, gin, then the cook's own tags),
    everything is lowercased and deduped — so "Drink, Gin" and
    "drink, gin" stop showing as different tags. A category typed by
    hand (food/drink/sauce) wins over a different detected category:
    the cook overrules the detector, and spirit tags are only kept
    when the recipe is a drink.
    """
    existing = [t.strip().lower() for t in (existing or []) if t.strip()]
    detected = [t.strip().lower() for t in (detected or []) if t.strip()]
    hand_category = next((t for t in existing if t in _TAG_CATEGORIES), None)
    if hand_category and hand_category not in detected:
        detected = [t for t in detected if t not in _TAG_CATEGORIES]
        if hand_category != "drink":
            spirit_names = {tag for tag, _p in _SPIRIT_PATTERNS}
            detected = [t for t in detected if t not in spirit_names]
    out, seen = [], set()
    for tag in detected + existing:
        if tag not in seen:
            seen.add(tag)
            out.append(tag)
    return out


def backfill_tags(conn):
    """Tag recipes that have no tags at all, from their own text.

    Only empty-tag recipes are touched — a recipe the cook already
    tagged is left exactly as tagged. Runs on start, so deploying
    the detector also fixes recipes added before it existed.
    Returns how many recipes were tagged.
    """
    rows = conn.execute(
        "SELECT id, title FROM recipes"
        " WHERE tags IS NULL OR trim(tags) = ''"
    ).fetchall()
    tagged = 0
    for row in rows:
        ingredients = [
            r[0]
            for r in conn.execute(
                "SELECT text FROM ingredients WHERE recipe_id = ?"
                " ORDER BY position",
                (row[0],),
            )
        ]
        tags = detect_tags(row[1], ingredients)
        if tags:
            conn.execute(
                "UPDATE recipes SET tags = ? WHERE id = ?",
                (", ".join(tags), row[0]),
            )
            tagged += 1
    if tagged:
        conn.commit()
    return tagged


def seed(conn):
    """Insert seed recipes whose slug is not already in the database.

    Runs on every start, so a new seed recipe reaches an existing
    database. Existing recipes (including form-added ones) are never
    touched or duplicated.
    """
    if not SEED_PATH.exists():
        return 0
    recipes = json.loads(SEED_PATH.read_text(encoding="utf-8"))
    if isinstance(recipes, dict):
        recipes = recipes.get("recipes", [])
    inserted = 0
    deleted = {r[0] for r in conn.execute("SELECT slug FROM deleted")}
    for recipe in recipes:
        exists = conn.execute(
            "SELECT 1 FROM recipes WHERE slug = ?", (recipe["slug"],)
        ).fetchone()
        if exists or recipe["slug"] in deleted:
            continue
        inserted += 1
        cur = conn.execute(
            """INSERT INTO recipes
               (slug, title, description, source, submitted_by, prep_time,
                cook_time, total_time, serves, oven_temperature, pan,
                done_temperature, storage, tags)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                recipe["slug"],
                recipe["title"],
                recipe.get("description", ""),
                recipe.get("source", ""),
                recipe.get("submitted_by", ""),
                recipe.get("prep_time", ""),
                recipe.get("cook_time", ""),
                recipe.get("total_time", ""),
                recipe.get("serves"),
                recipe.get("oven_temperature", ""),
                recipe.get("pan", ""),
                recipe.get("done_temperature", ""),
                recipe.get("storage", ""),
                ", ".join(merge_tags(
                    recipe.get("tags"),
                    detect_tags(recipe["title"],
                                recipe.get("ingredients", [])),
                )),
            ),
        )
        recipe_id = cur.lastrowid
        for i, ingredient in enumerate(recipe.get("ingredients", [])):
            if isinstance(ingredient, str):
                part, text = "", ingredient
            else:
                part, text = ingredient.get("part", ""), ingredient["text"]
            conn.execute(
                "INSERT INTO ingredients (recipe_id, position, part, text)"
                " VALUES (?, ?, ?, ?)",
                (recipe_id, i, part, text),
            )
        for i, step in enumerate(recipe.get("steps", [])):
            conn.execute(
                "INSERT INTO steps (recipe_id, position, text) VALUES (?, ?, ?)",
                (recipe_id, i, step),
            )
    conn.commit()
    return inserted


def init_db():
    conn = connect()
    conn.executescript(SCHEMA)
    # Migration: recipes created before the tried flag / tags /
    # favorite flag need them.
    cols = [r[1] for r in conn.execute("PRAGMA table_info(recipes)")]
    for col, ddl in (("tried", "INTEGER NOT NULL DEFAULT 0"),
                     ("tags", "TEXT DEFAULT ''"),
                     ("favorite", "INTEGER NOT NULL DEFAULT 0")):
        if col not in cols:
            conn.execute(f"ALTER TABLE recipes ADD COLUMN {col} {ddl}")
            conn.commit()
    seeded = seed(conn)
    backfilled = backfill_tags(conn)
    if backfilled:
        print(f"recipeDB: auto-tagged {backfilled} untagged recipe(s)",
              flush=True)
    conn.close()
    return seeded


def get_recipe(conn, slug):
    row = conn.execute(
        "SELECT * FROM recipes WHERE slug = ?", (slug,)
    ).fetchone()
    if row is None:
        return None
    recipe = dict(row)
    recipe["tags"] = [t.strip() for t in (row["tags"] or "").split(",") if t.strip()]
    recipe["ingredients"] = [
        dict(r)
        for r in conn.execute(
            "SELECT part, text FROM ingredients WHERE recipe_id = ?"
            " ORDER BY position",
            (row["id"],),
        )
    ]
    recipe["steps"] = [
        r["text"]
        for r in conn.execute(
            "SELECT text FROM steps WHERE recipe_id = ? ORDER BY position",
            (row["id"],),
        )
    ]
    return recipe


def list_recipes(conn, q=None, tag=None, favorite=False):
    # Favorites sort first so the starred recipes are the easy ones
    # to reach; everything else stays alphabetical.
    if q:
        like = f"%{q}%"
        rows = conn.execute(
            """SELECT slug, title, total_time, serves, tried, tags, favorite
               FROM recipes
               WHERE title LIKE ? OR description LIKE ?
               OR EXISTS (SELECT 1 FROM ingredients
                          WHERE ingredients.recipe_id = recipes.id
                          AND ingredients.text LIKE ?)
               ORDER BY favorite DESC, title""",
            (like, like, like),
        ).fetchall()
    else:
        rows = conn.execute(
            "SELECT slug, title, total_time, serves, tried, tags, favorite"
            " FROM recipes ORDER BY favorite DESC, title"
        ).fetchall()
    out = []
    for r in rows:
        d = dict(r)
        d["tags"] = [t.strip() for t in (d["tags"] or "").split(",") if t.strip()]
        if tag and tag.lower() not in [t.lower() for t in d["tags"]]:
            continue
        if favorite and not d.get("favorite"):
            continue
        out.append(d)
    return out


def slugify(text):
    slug = re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")
    return slug or "recipe"


def insert_recipe(conn, recipe, ingredients, steps, tried=False):
    cur = conn.execute(
        """INSERT INTO recipes
           (slug, title, description, source, submitted_by, prep_time,
            cook_time, total_time, serves, oven_temperature, pan,
            done_temperature, storage, tried, tags, favorite)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (
            recipe["slug"],
            recipe["title"],
            recipe.get("description", ""),
            recipe.get("source", ""),
            recipe.get("submitted_by", ""),
            recipe.get("prep_time", ""),
            recipe.get("cook_time", ""),
            recipe.get("total_time", ""),
            recipe.get("serves"),
            recipe.get("oven_temperature", ""),
            recipe.get("pan", ""),
            recipe.get("done_temperature", ""),
            recipe.get("storage", ""),
            1 if tried else 0,
            ", ".join(recipe.get("tags") or []),
            1 if recipe.get("favorite") else 0,
        ),
    )
    recipe_id = cur.lastrowid
    for i, (part, text) in enumerate(ingredients):
        conn.execute(
            "INSERT INTO ingredients (recipe_id, position, part, text)"
            " VALUES (?, ?, ?, ?)",
            (recipe_id, i, part, text),
        )
    for i, text in enumerate(steps):
        conn.execute(
            "INSERT INTO steps (recipe_id, position, text) VALUES (?, ?, ?)",
            (recipe_id, i, text),
        )
    # Re-adding a slug the user deleted before clears the deletion
    # record, so the seed check does not fight the re-add.
    conn.execute("DELETE FROM deleted WHERE slug = ?", (recipe["slug"],))
    conn.commit()
    return recipe_id


def update_recipe(conn, slug, recipe, ingredients, steps, tried):
    """Replace every field of the recipe at `slug` (slug itself never
    changes — it is the recipe's identity, so edited titles keep
    their URL). Ingredients and steps are replaced wholesale, in
    order. Returns True when a recipe was updated.
    """
    row = conn.execute(
        "SELECT id, favorite FROM recipes WHERE slug = ?", (slug,)
    ).fetchone()
    if row is None:
        return False
    recipe_id = row[0]
    # A caller that does not mention favorite leaves it as it was,
    # so an edit path that forgets the checkbox cannot unstar a
    # recipe by accident. The form always sends it explicitly.
    favorite = recipe.get("favorite")
    if favorite is None:
        favorite = row[1]
    conn.execute(
        """UPDATE recipes SET title = ?, description = ?, source = ?,
           submitted_by = ?, prep_time = ?, cook_time = ?,
           total_time = ?, serves = ?, oven_temperature = ?, pan = ?,
           done_temperature = ?, storage = ?, tried = ?, tags = ?,
           favorite = ?
           WHERE id = ?""",
        (
            recipe["title"],
            recipe.get("description", ""),
            recipe.get("source", ""),
            recipe.get("submitted_by", ""),
            recipe.get("prep_time", ""),
            recipe.get("cook_time", ""),
            recipe.get("total_time", ""),
            recipe.get("serves"),
            recipe.get("oven_temperature", ""),
            recipe.get("pan", ""),
            recipe.get("done_temperature", ""),
            recipe.get("storage", ""),
            1 if tried else 0,
            ", ".join(recipe.get("tags") or []),
            1 if favorite else 0,
            recipe_id,
        ),
    )
    conn.execute("DELETE FROM ingredients WHERE recipe_id = ?", (recipe_id,))
    conn.execute("DELETE FROM steps WHERE recipe_id = ?", (recipe_id,))
    for i, (part, text) in enumerate(ingredients):
        conn.execute(
            "INSERT INTO ingredients (recipe_id, position, part, text)"
            " VALUES (?, ?, ?, ?)",
            (recipe_id, i, part, text),
        )
    for i, text in enumerate(steps):
        conn.execute(
            "INSERT INTO steps (recipe_id, position, text) VALUES (?, ?, ?)",
            (recipe_id, i, text),
        )
    conn.commit()
    return True


def _toggle_flag(conn, slug, column):
    """Flip a 0/1 recipe flag. The column name is never user input —
    it is whitelisted here because SQL cannot bind an identifier."""
    if column not in ("tried", "favorite"):
        raise ValueError(f"not a toggleable flag: {column!r}")
    row = conn.execute(
        f"SELECT {column} FROM recipes WHERE slug = ?", (slug,)
    ).fetchone()
    if row is None:
        return None
    new = 0 if row[0] else 1
    conn.execute(
        f"UPDATE recipes SET {column} = ? WHERE slug = ?", (new, slug))
    conn.commit()
    return bool(new)


def toggle_tried(conn, slug):
    """Flip a recipe's tried flag. Returns the new value (True/False),
    or None when there is no such recipe.
    """
    return _toggle_flag(conn, slug, "tried")


def toggle_favorite(conn, slug):
    """Flip a recipe's favorite flag. Returns the new value
    (True/False), or None when there is no such recipe.
    """
    return _toggle_flag(conn, slug, "favorite")


def delete_recipe(conn, slug):
    """Delete a recipe and remember its slug so seed() never revives it.

    Returns True when a recipe was deleted.
    """
    row = conn.execute(
        "SELECT id FROM recipes WHERE slug = ?", (slug,)
    ).fetchone()
    if row is None:
        return False
    recipe_id = row[0]
    conn.execute("DELETE FROM ingredients WHERE recipe_id = ?", (recipe_id,))
    conn.execute("DELETE FROM steps WHERE recipe_id = ?", (recipe_id,))
    conn.execute("DELETE FROM recipes WHERE id = ?", (recipe_id,))
    conn.execute(
        "INSERT OR REPLACE INTO deleted (slug) VALUES (?)", (slug,)
    )
    conn.commit()
    return True


# --- Import from URL / YouTube ---
# The /import route fills the manual add form from a source, so the
# user always reviews before saving. Two sources:
#   * Recipe pages: fetch the HTML (plain curl-style UA — browser UAs
#     get Cloudflare-blocked on some recipe sites, verified 2026-11-27)
#     and read the schema.org Recipe JSON-LD block most recipe blogs
#     publish. Deterministic, no model needed. Pages with no JSON-LD
#     (old plain-HTML sites, e.g. donair.org) fall back to reading the
#     page text: the main content's paragraphs/lists split on a
#     Directions/Instructions heading, with "N each of" ingredient
#     groups expanded (see extract_plain_recipe).
#   * YouTube: yt-dlp for the title/description/captions. Ingredients
#     usually live in the video description; steps come from a
#     "Method"/"Instructions" section there, or the transcript is
#     structured by the local Ollama model (qwen2.5:3b on 1070-d,
#     CPU for now — see llm_parse_transcript). When captions are
#     missing or rate-limited, the audio track is transcribed with
#     the whisper service instead (see transcribe_audio).

FETCH_TIMEOUT = 20
FETCH_MAX_BYTES = 2_000_000
FETCH_UA = "curl/8.5.0"

# Local AI services on 1070-d (the host). The container reaches the
# host via host.docker.internal (see extra_hosts in
# docker-compose.yml). Ollama runs CPU-only until the GPU driver
# lands, then uses the GPU with no reinstall. Models live on
# /mnt/ssd1, not /.
OLLAMA_URL = os.environ.get(
    "OLLAMA_URL", "http://host.docker.internal:11434").rstrip("/")
OLLAMA_MODEL = os.environ.get("OLLAMA_MODEL", "qwen2.5:3b")
WHISPER_URL = os.environ.get(
    "WHISPER_URL", "http://host.docker.internal:8899").rstrip("/")


class ImportFailed(Exception):
    pass


def fetch_url(url):
    """Fetch a page. Returns (final_url, html_text)."""
    req = Request(
        url,
        headers={
            "User-Agent": FETCH_UA,
            "Accept": "text/html,application/xhtml+xml,*/*;q=0.8",
            "Accept-Language": "en-US,en;q=0.5",
        },
    )
    try:
        with urlopen(req, timeout=FETCH_TIMEOUT) as resp:
            if resp.status != 200:
                raise ImportFailed(f"That page answered HTTP {resp.status}.")
            raw = resp.read(FETCH_MAX_BYTES + 1)
            if len(raw) > FETCH_MAX_BYTES:
                raise ImportFailed("That page is too large to import.")
            final = resp.geturl()
    except HTTPError as e:
        raise ImportFailed(f"That page answered HTTP {e.code}.")
    except URLError as e:
        raise ImportFailed(f"Could not fetch that page ({e.reason}).")
    except TimeoutError:
        raise ImportFailed("That page took too long to answer.")
    return final, raw.decode("utf-8", "replace")


def extract_json_ld(html_text):
    """First schema.org Recipe block in the page, or None."""
    for m in re.finditer(
        r'<script[^>]+type=["\']application/ld\+json["\'][^>]*>(.*?)</script>',
        html_text,
        re.DOTALL | re.IGNORECASE,
    ):
        try:
            data = json.loads(m.group(1).strip())
        except (ValueError, TypeError):
            continue
        found = _find_recipe(data)
        if found is not None:
            return found
    return None


def _find_recipe(data):
    if isinstance(data, dict):
        t = data.get("@type")
        types = t if isinstance(t, list) else [t]
        if "Recipe" in types:
            return data
        graph = data.get("@graph")
        if isinstance(graph, list):
            for item in graph:
                found = _find_recipe(item)
                if found is not None:
                    return found
    elif isinstance(data, list):
        for item in data:
            found = _find_recipe(item)
            if found is not None:
                return found
    return None


def parse_iso8601_minutes(value):
    """'PT1H30M' -> 90, 'PT25M' -> 25, anything else -> None."""
    if not isinstance(value, str):
        return None
    m = re.match(r"^PT(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?$", value.strip())
    if not m or not any(m.groups()):
        return None
    hours = int(m.group(1) or 0)
    minutes = int(m.group(2) or 0)
    seconds = int(m.group(3) or 0)
    return hours * 60 + minutes + (1 if seconds >= 30 else 0)


def format_minutes(minutes):
    if minutes is None:
        return ""
    if minutes < 60:
        return f"{minutes} minutes"
    hours, mins = divmod(minutes, 60)
    if mins:
        return f"{hours} hour{'s' if hours != 1 else ''} {mins} minutes"
    return f"{hours} hour{'s' if hours != 1 else ''}"


def parse_serves(value):
    if isinstance(value, int):
        return value
    if isinstance(value, list) and value:
        return parse_serves(value[0])
    if isinstance(value, str):
        m = re.search(r"\d+", value)
        if m:
            return int(m.group(0))
    return None


def _instruction_texts(instructions):
    """Flatten recipeInstructions (strings, HowToSteps, HowToSections)."""
    texts = []
    if isinstance(instructions, str):
        return [instructions]
    if not isinstance(instructions, list):
        return texts
    for item in instructions:
        if isinstance(item, str):
            texts.append(item)
        elif isinstance(item, dict):
            if item.get("@type") == "HowToSection":
                texts.extend(_instruction_texts(item.get("itemListElement", [])))
            elif item.get("text"):
                texts.append(item["text"])
    return [t.strip() for t in texts if t and t.strip()]


def recipe_from_json_ld(data, source_url):
    prep = parse_iso8601_minutes(data.get("prepTime"))
    cook = parse_iso8601_minutes(data.get("cookTime"))
    total = parse_iso8601_minutes(data.get("totalTime"))
    if total is None and (prep is not None or cook is not None):
        total = (prep or 0) + (cook or 0) or None
    ingredients = []
    for item in data.get("recipeIngredient") or []:
        if isinstance(item, dict):
            item = item.get("text", "")
        if isinstance(item, str) and item.strip():
            # Recipe pages escape entities in JSON-LD ("1 shot&nbsp;espresso");
            # unescape so the stored text is what the cook reads.
            ingredients.append(html.unescape(item).replace("\xa0", " ").strip())
    return {
        "title": html.unescape(data.get("name") or "").replace("\xa0", " ").strip(),
        "description": html.unescape(data.get("description") or "").replace("\xa0", " ").strip(),
        "source": source_url,
        "prep_time": format_minutes(prep),
        "cook_time": format_minutes(cook),
        "total_time": format_minutes(total),
        "serves": parse_serves(data.get("recipeYield")),
        "ingredients": ingredients,
        "steps": [html.unescape(t).replace("\xa0", " ") for t in _instruction_texts(data.get("recipeInstructions"))],
    }


class _PlainPageParser(HTMLParser):
    """Ordered text blocks from a page, grouped by content container.

    Collects <p>, <li> and <h2>-<h4> blocks in document order, plus
    the <h1> and <title> text. A block belongs to a container when it
    sits inside <article>/<main> or a div whose class list has
    content / entry-content / article-body / recipe-content /
    post-content, or whose id is content/main. Old Drupal pages have
    several such divs (sidebar ads, the article, the comment form),
    so blocks are grouped per container and the caller uses the
    richest group; sidebar and nav blocks outside any container are
    only used when the page has no container at all. <form> contents
    are skipped outright — a comment form is never the recipe.
    """

    CONTENT_TAGS = {"article", "main"}
    CONTENT_CLASSES = {"content", "entry-content", "article-body",
                       "recipe-content", "post-content"}
    CONTENT_IDS = {"content", "main"}
    BLOCK_KINDS = {"p": "p", "li": "li", "h2": "h", "h3": "h", "h4": "h"}
    SKIP_TAGS = {"script", "style", "header", "nav", "footer", "aside",
                 "form"}

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.title_text = ""
        self.h1_text = ""
        self.blocks = []  # (kind, text, container_id or None)
        self._stack = []  # (in_content, container_id) per open element
        self._container_seq = 0
        self._skip = 0
        self._in_title = False
        self._in_h1 = False
        self._cur_kind = None
        self._cur_container = None
        self._cur_text = []

    def _current(self):
        return self._stack[-1] if self._stack else (False, None)

    def handle_starttag(self, tag, attrs):
        if tag in self.SKIP_TAGS:
            self._skip += 1
        if tag == "title":
            self._in_title = True
        if tag == "h1":
            self._in_h1 = True
        attrs_d = dict(attrs)
        classes = set((attrs_d.get("class") or "").split())
        parent_in, parent_cid = self._current()
        is_container = (
            tag in self.CONTENT_TAGS
            or bool(classes & self.CONTENT_CLASSES)
            or attrs_d.get("id") in self.CONTENT_IDS
        )
        mine = parent_in or is_container
        cid = parent_cid
        if mine and not parent_in:
            # A new content root: its own group of blocks.
            self._container_seq += 1
            cid = self._container_seq
        self._stack.append((mine, cid if mine else None))
        if tag in self.BLOCK_KINDS and not self._skip:
            self._finish_block()
            self._cur_kind = self.BLOCK_KINDS[tag]
            self._cur_container = self._current()[1]
            self._cur_text = []

    def handle_endtag(self, tag):
        if tag in self.SKIP_TAGS and self._skip:
            self._skip -= 1
        if tag == "title":
            self._in_title = False
        if tag == "h1":
            self._in_h1 = False
        if tag in self.BLOCK_KINDS:
            self._finish_block()
        if self._stack:
            self._stack.pop()

    def handle_data(self, data):
        if self._skip:
            return
        if self._in_title:
            self.title_text += data
        if self._in_h1:
            self.h1_text += data
        if self._cur_kind is not None:
            self._cur_text.append(data)

    def _finish_block(self):
        if self._cur_kind is None:
            return
        text = re.sub(r"\s+", " ", "".join(self._cur_text)).strip()
        if text:
            self.blocks.append((self._cur_kind, text, self._cur_container))
        self._cur_kind = None
        self._cur_text = []

    def content_blocks(self):
        """Blocks from the richest content container, else all blocks."""
        groups = {}
        for kind, text, cid in self.blocks:
            if cid is not None:
                groups.setdefault(cid, []).append((kind, text, cid))
        if groups:
            # Richest group wins; ties keep the earliest container.
            return max(groups.values(), key=len)
        return self.blocks


DIRECTION_HEADINGS = {
    "directions", "instructions", "method", "preparation",
    "how to make", "steps", "cooking instructions",
}


def _is_direction_heading(text):
    low = text.strip().lower().rstrip(":").strip()
    return low in DIRECTION_HEADINGS or low.startswith(
        ("directions", "instructions", "how to make"))


def _plain_cook_minutes(steps_text):
    """'bake for 1 hour and 20 minutes' -> 80, else None."""
    m = re.search(
        r"(?:bake|cook|roast|simmer)\s+for\s+"
        r"(?:(\d+)\s*hours?\s*(?:and\s*)?)?"
        r"(?:(\d+)\s*minutes?)?",
        steps_text, re.IGNORECASE)
    if not m or not any(m.groups()):
        return None
    return int(m.group(1) or 0) * 60 + int(m.group(2) or 0)


def _plain_oven_temperature(steps_text):
    """'Preheat the oven to 350 degrees' -> '350 degrees F'."""
    m = re.search(
        r"preheat[^.;]{0,80}?\bto\s+(\d{2,3})\s*(?:degrees|°)",
        steps_text, re.IGNORECASE)
    if not m:
        return ""
    return f"{m.group(1)} degrees F"


def extract_plain_recipe(html_text, source_url):
    """Recipe from a plain-HTML page with no JSON-LD, or None.

    Splits the main content's blocks on a Directions/Instructions
    heading: the first paragraph before it is the description, the
    rest are ingredients, the list after it is the steps. A line like
    '1 teaspoon each of' followed by a list expands to one amount
    per item ('1 teaspoon ground oregano', ...). A paragraph after
    the steps list is a serving note, folded into the description.
    Returns None when the page has no such heading or no usable
    ingredients/steps — the caller then reports a plain failure
    instead of guessing.
    """
    parser = _PlainPageParser()
    parser.feed(html_text)
    parser.close()
    title = (parser.h1_text or parser.title_text).strip()
    title = re.split(r"\s+[|\-–—]\s+", title)[0].strip()
    blocks = parser.content_blocks()
    heading_idx = None
    for i, (kind, text, _in) in enumerate(blocks):
        if kind in ("p", "h") and _is_direction_heading(text):
            heading_idx = i
            break
    if heading_idx is None:
        return None
    pre = blocks[:heading_idx]
    post = blocks[heading_idx + 1:]
    description = ""
    ingredient_blocks = pre
    if pre and pre[0][0] == "p":
        description = pre[0][1]
        ingredient_blocks = pre[1:]
    ingredients = []
    pending_amount = None
    for kind, text, _in in ingredient_blocks:
        m = re.match(r"^(.+?)\s+each of\s*$", text, re.IGNORECASE)
        if kind == "p" and m:
            pending_amount = m.group(1).strip()
            continue
        if kind == "li" and pending_amount:
            ingredients.append(f"{pending_amount} {text}")
            continue
        pending_amount = None
        ingredients.append(text)
    step_items = [t for kind, t, _in in post if kind == "li"]
    trailing = [t for kind, t, _in in post if kind == "p"]
    if step_items:
        steps = step_items
        if trailing:
            description = (description + " " + " ".join(trailing)).strip()
    elif trailing:
        steps = trailing
    else:
        steps = []
    if not title or not ingredients or not steps:
        return None
    steps_text = " ".join(steps)
    cook = _plain_cook_minutes(steps_text)
    return {
        "title": title,
        "description": description,
        "source": source_url,
        "prep_time": "",
        "cook_time": format_minutes(cook),
        "total_time": format_minutes(cook),
        "serves": None,
        "oven_temperature": _plain_oven_temperature(steps_text),
        "ingredients": ingredients,
        "steps": steps,
    }


def _clean_list_line(line):
    line = re.sub(r"^(\s*[-•*–—]\s*|\s*\[\s*\]\s*|\s*\d+[.)]\s*)", "", line).strip()
    return line


def sections_from_description(text):
    """Split a video description into (ingredients, steps) by headings.

    Looks for a heading line naming ingredients, then collects lines
    until a method/instructions heading (or the end). Same for steps.
    Returns ([ingredient lines], [step lines]).
    """
    ingredients, steps = [], []
    current = None
    junk = re.compile(
        r"subscribe|follow me|patreon|sponsor|link in (the |my |bio)"
        r"|check out my|watch (more|next)|merch|donate",
        re.IGNORECASE,
    )
    for raw in (text or "").splitlines():
        line = raw.strip()
        if not line:
            continue
        if current is not None and junk.search(line):
            current = None
            continue
        low = line.lower().strip(":#* ")
        heading = len(line) < 45 and (
            low in ("ingredients", "ingredient", "ingredients:")
            or low.startswith("ingredients")
            or low in ("method", "instructions", "directions", "steps",
                        "preparation", "how to make", "recipe")
            or low.startswith(("method", "instruction", "direction"))
        )
        if heading:
            if "ingredient" in low:
                current = "ingredients"
            elif low.startswith(("method", "instruction", "direction")) \
                    or low in ("steps", "preparation", "how to make", "recipe"):
                current = "steps"
            else:
                current = None
            continue
        if current == "ingredients":
            if line.startswith(("http://", "https://", "www.")):
                continue
            cleaned = _clean_list_line(line)
            if cleaned and len(cleaned) <= 120:
                ingredients.append(cleaned)
        elif current == "steps":
            cleaned = _clean_list_line(line)
            cleaned = re.sub(r"^step\s*\d+\s*[:.-]\s*", "", cleaned, flags=re.I)
            if cleaned:
                steps.append(cleaned)
    return ingredients, steps


COOKING_VERBS = {
    "add", "mix", "stir", "bake", "cook", "chop", "pour", "heat", "fry",
    "boil", "simmer", "whisk", "fold", "knead", "roll", "slice", "dice",
    "mince", "grate", "season", "marinate", "roast", "grill", "steam",
    "blend", "combine", "sprinkle", "spread", "layer", "cover", "remove",
    "transfer", "serve", "preheat", "grease", "line", "drain", "rinse",
    "toss", "coat", "brush", "place", "put", "set", "let", "rest",
}


def transcript_candidate_steps(transcript, limit=30):
    """Draft steps from a transcript: clauses with a cooking verb.

    Best-effort only — auto captions often have no punctuation, so
    long unpunctuated stretches are split on commas/'then' too. The
    user reviews the prefilled form before saving, and the Ollama
    step will replace this with a real parse.
    """
    text = re.sub(r"\[[^\]]*\]", " ", transcript or "")
    text = re.sub(r"\s+", " ", text).strip()
    pieces = re.split(r"(?<=[.!?])\s+", text)
    clauses = []
    for p in pieces:
        if len(p) <= 300:
            clauses.append(p)
        else:
            for c in re.split(r",\s+|\s+and then\s+|\s+then\s+", p):
                if c.strip():
                    clauses.append(c.strip())
    steps, seen = [], set()
    for s in clauses:
        s = s.strip().rstrip(",")
        words = set(re.findall(r"[a-z]+", s.lower()))
        if len(s) < 12 or len(s) > 200:
            continue
        if not (words & COOKING_VERBS):
            continue
        key = s.lower()
        if key in seen:
            continue
        seen.add(key)
        steps.append(s[0].upper() + s[1:])
        if len(steps) >= limit:
            break
    return steps


def ollama_generate(prompt, timeout=240):
    """One Ollama /api/generate call with JSON output. None on failure."""
    body = json.dumps({
        "model": OLLAMA_MODEL,
        "prompt": prompt,
        "format": "json",
        "stream": False,
        "options": {"temperature": 0.1, "num_predict": 1500,
                    "repeat_penalty": 1.1},
    }).encode()
    req = Request(OLLAMA_URL + "/api/generate", data=body,
                  headers={"Content-Type": "application/json"})
    try:
        with urlopen(req, timeout=timeout) as r:
            data = json.loads(r.read().decode("utf-8", "replace"))
    except (URLError, HTTPError, ValueError, TimeoutError, OSError):
        return None
    return data.get("response") or None


def llm_parse_transcript(transcript, on_step=None):
    """Transcript -> {"ingredients": [...], "steps": [...]} via Ollama.

    None when Ollama is unreachable or the answer isn't usable JSON —
    the caller falls back to description sections / draft steps.
    Retries once with the same prompt: the model sometimes returns
    an unusable answer and the same prompt works on the second try
    (seen live on the Hodge Podge video — first call unusable, an
    identical re-run gave 6 ingredients and 18 steps in 8.8s).
    """
    text = (transcript or "").strip()
    if not text:
        return None
    prompt = (
        "You are structuring a cooking video transcript into a recipe.\n"
        "Return ONLY JSON: {\"ingredients\": [...], \"steps\": [...]}.\n"
        "Ingredients are short lines with amounts where spoken, e.g. "
        "\"2 cups flour\". Steps are short imperative sentences in order, "
        "one action each, no timestamps, no chatter, no intro or outro. "
        "List each distinct step ONCE, never repeat a step, and close "
        "the JSON as soon as every step is listed.\n"
        "Leave a list empty when the transcript has nothing for it.\n\n"
        "Transcript:\n\"\"\"" + text[:10000] + "\"\"\""
    )
    for attempt in (1, 2):
        if attempt == 2:
            _step(on_step, "The model's first answer wasn't usable — retrying…")
        raw = ollama_generate(prompt)
        if not raw:
            continue
        try:
            data = json.loads(raw)
        except ValueError:
            continue
        if not isinstance(data, dict):
            continue
        ingredients = [str(x).strip() for x in data.get("ingredients") or []
                       if str(x).strip()]
        steps = [str(x).strip() for x in data.get("steps") or []
                 if str(x).strip()]
        if not ingredients and not steps:
            continue
        return {"ingredients": ingredients, "steps": steps}
    return None


def transcribe_audio(url, timeout=600):
    """Transcribe a video's audio track via the whisper service.

    Returns the transcript text, or "" when the service is down or
    the transcription fails. Used only when captions are missing or
    rate-limited — captions are free and fast when they work. Audio
    transcription takes a few minutes on CPU.
    """
    body = json.dumps({"url": url}).encode()
    req = Request(WHISPER_URL + "/transcribe", data=body,
                  headers={"Content-Type": "application/json"})
    try:
        with urlopen(req, timeout=timeout) as r:
            data = json.loads(r.read().decode("utf-8", "replace"))
    except (URLError, HTTPError, ValueError, TimeoutError, OSError):
        return ""
    return (data.get("transcript") or "").strip()


YT_HOSTS = {"www.youtube.com", "youtube.com", "youtu.be", "m.youtube.com",
            "music.youtube.com"}


def _run_yt_dlp(args, timeout=90, client=None):
    """Run yt-dlp; `client` selects a YouTube player client.

    YouTube rate-limits the default web client after a burst of
    requests — the android client usually still answers, so callers
    retry with it (see _yt_with_fallback).
    """
    cmd = ["yt-dlp", "--no-playlist", "--no-warnings"]
    if client:
        cmd += ["--extractor-args", f"youtube:player_client={client}"]
    try:
        proc = subprocess.run(
            cmd + args,
            capture_output=True, text=True, timeout=timeout,
        )
    except FileNotFoundError:
        raise ImportFailed("yt-dlp is not installed in the recipeDB image.")
    except subprocess.TimeoutExpired:
        raise ImportFailed("YouTube took too long to answer.")
    if proc.returncode != 0:
        detail = (proc.stderr or "").strip().splitlines()
        raise ImportFailed(
            "YouTube refused that video"
            + (f" ({detail[-1][:120]})" if detail else ".")
        )
    return proc.stdout


def _yt_with_fallback(args, timeout=90):
    """One yt-dlp call, retried once as the android client.

    The web client gets rate-limited after a few imports in a row;
    android usually still answers. A genuine failure (private or
    missing video) fails on both, and the second error is the one
    shown.
    """
    try:
        return _run_yt_dlp(args, timeout=timeout)
    except ImportFailed:
        return _run_yt_dlp(args, timeout=timeout, client="android")


def fetch_youtube(url, on_step=None):
    """(title, description, transcript, captions, source) for a URL.

    `captions` is "" when a transcript came back, "rate_limited"
    when YouTube 429'd the caption download, or "unavailable" when
    the video simply has no English captions. `source` is
    "captions", "audio" (transcribed by the whisper service when
    captions failed), or "" when no transcript came back at all.
    """
    info_raw = _yt_with_fallback(["--skip-download", "--dump-json", url])
    try:
        info = json.loads(info_raw)
    except ValueError:
        raise ImportFailed("YouTube gave an unreadable answer.")
    title = (info.get("title") or "").strip()
    description = info.get("description") or ""
    video_id = info.get("id") or "video"
    transcript = ""
    captions = ""
    with tempfile.TemporaryDirectory(prefix="yt-") as tmp:
        out = os.path.join(tmp, f"{video_id}.%(ext)s")
        subs_args = [
            "--skip-download", "--write-subs", "--write-auto-subs",
            "--sub-lang", "en", "--sub-format", "json3",
            "-o", out, url,
        ]
        _step(on_step, "Getting the captions…")
        try:
            _yt_with_fallback(subs_args)
        except ImportFailed as first:
            # YouTube 429s the caption endpoint after a burst of
            # imports. One retry after a short pause sometimes gets
            # through; if it doesn't, report why instead of failing
            # the whole import.
            _step(on_step, "Captions rate-limited — retrying in a moment…")
            time.sleep(15)
            try:
                _run_yt_dlp(subs_args)
            except ImportFailed as second:
                err = f"{first} {second}"
                captions = ("rate_limited" if "429" in err
                            else "unavailable")
                # Fall through: the glob loop finds nothing, and the
                # whisper fallback below gets its turn.
        for path in glob(os.path.join(tmp, "*.json3")):
            try:
                data = json.loads(Path(path).read_text(encoding="utf-8"))
            except (ValueError, OSError):
                continue
            parts = []
            for event in data.get("events", []):
                for seg in event.get("segs", []):
                    piece = (seg.get("utf8") or "").strip()
                    if piece and (not parts or parts[-1] != piece):
                        parts.append(piece)
            transcript = re.sub(r"\s+", " ", " ".join(parts)).strip()
            if transcript:
                break
    source = "captions" if transcript else ""
    if not transcript:
        if not captions:
            captions = "unavailable"
        _step(on_step, "No captions — transcribing the audio, this takes a while…")
        audio = transcribe_audio(url)
        if audio:
            transcript = audio
            source = "audio"
    return title, description, transcript, captions, source


def _step(on_step, text):
    # Progress hook for background imports: None when the caller
    # doesn't care (the import still works synchronously).
    if on_step:
        on_step(text)


def import_web(url, on_step=None):
    _step(on_step, "Fetching the page…")
    final_url, html_text = fetch_url(url)
    _step(on_step, "Reading the recipe details…")
    data = extract_json_ld(html_text)
    if data is not None:
        recipe = recipe_from_json_ld(data, final_url)
        note = (
            f"Imported from the page: {len(recipe['ingredients'])} ingredients, "
            f"{len(recipe['steps'])} steps. Check it over, then save."
        )
    else:
        _step(on_step, "No structured recipe data — reading the page text…")
        recipe = extract_plain_recipe(html_text, final_url)
        if recipe is None:
            raise ImportFailed(
                "No recipe details found on that page — it may not publish "
                "them, or it blocked the fetch."
            )
        note = (
            "Imported from the page text (no structured recipe data on "
            f"the page): {len(recipe['ingredients'])} ingredients, "
            f"{len(recipe['steps'])} steps. Check it over, then save."
        )
    if not recipe["title"] or not recipe["ingredients"]:
        raise ImportFailed(
            "That page has recipe details but they look empty."
        )
    # Prefill the Tags field too, so the cook sees (and can change)
    # the auto-detected tags before saving.
    recipe["tags"] = detect_tags(recipe["title"], recipe["ingredients"])
    return recipe, note


def import_youtube(url, on_step=None):
    _step(on_step, "Getting the video details…")
    title, description, transcript, captions, source = fetch_youtube(
        url, on_step=on_step)
    ingredients, steps = sections_from_description(description)
    if transcript:
        _step(on_step, "Structuring with the local model…")
    llm = llm_parse_transcript(transcript, on_step=on_step) if transcript else None
    if llm:
        if not ingredients:
            ingredients = llm["ingredients"]
        if not steps:
            steps = llm["steps"]
    if not steps:
        steps = transcript_candidate_steps(transcript)
    recipe = {
        "title": title,
        "description": "",
        "source": url,
        "prep_time": "",
        "cook_time": "",
        "total_time": "",
        "serves": None,
        "ingredients": ingredients,
        "steps": steps,
        "tags": detect_tags(title, ingredients),
        "transcript": transcript,
    }
    if not title:
        raise ImportFailed("Could not read that video.")
    if not ingredients and not steps and not transcript:
        # We got the video but nothing usable came back — keep the
        # title and source prefilled instead of throwing them away,
        # and say plainly what was missing.
        reasons = []
        if description.strip():
            reasons.append(
                "the description has no ingredient or method list"
            )
        else:
            reasons.append("the video has no description")
        if captions == "rate_limited":
            reasons.append(
                "YouTube wouldn't give us the captions right now "
                "(rate-limited) — try the import again in a bit"
            )
        elif captions == "unavailable":
            reasons.append("the video has no English captions")
        note = (
            f"Got the video, but {'; '.join(reasons)}. The title is "
            "filled in — add the rest by hand."
        )
        return recipe, note
    bits = []
    if ingredients:
        bits.append(f"{len(ingredients)} ingredients")
    if steps:
        bits.append(f"{len(steps)} steps")
    if source == "audio":
        bits.append("transcribed from the audio track")
    elif transcript:
        bits.append("transcript shown below for reference")
    if llm:
        structuring = (" Structured by the local model from the "
                       "transcript — check it over.")
    else:
        structuring = (" The local model couldn't structure this one, "
                       "so the steps are a rough draft picked from the "
                       "transcript — check them over.")
    note = (
        "Imported from YouTube"
        + (f": {', '.join(bits)}." if bits else ".")
        + structuring
        + (" No captions found, so steps are thin."
           if not transcript else "")
        + " Then save."
    )
    return recipe, note


def import_url(url, on_step=None):
    host = (urlparse(url).hostname or "").lower()
    if host in YT_HOSTS:
        return import_youtube(url, on_step=on_step)
    if not host:
        raise ImportFailed("That does not look like a URL.")
    return import_web(url, on_step=on_step)


# --- Background imports with progress ---
# GET /import used to run the whole import inside the request, so the
# browser sat with no feedback for minutes (captions retry, whisper
# transcription, LLM structuring). Now it starts a job in a thread and
# returns a progress page at once; the page polls /import/status/<job>
# and fills the add form when the job finishes. Jobs live only in
# memory — a restart drops them, and the page then says to retry.
IMPORT_JOBS = {}
IMPORT_JOBS_LOCK = threading.Lock()


def _run_import_job(job_id, url):
    def on_step(text):
        with IMPORT_JOBS_LOCK:
            job = IMPORT_JOBS.get(job_id)
            if job is not None:
                job["step"] = text

    try:
        recipe, note = import_url(url, on_step=on_step)
    except ImportFailed as e:
        with IMPORT_JOBS_LOCK:
            job = IMPORT_JOBS.get(job_id)
            if job is not None:
                job.update({"status": "error", "error": str(e)})
    except Exception as e:  # never leave a job stuck on "running"
        with IMPORT_JOBS_LOCK:
            job = IMPORT_JOBS.get(job_id)
            if job is not None:
                job.update({"status": "error", "error": f"Import failed: {e}"})
    else:
        with IMPORT_JOBS_LOCK:
            job = IMPORT_JOBS.get(job_id)
            if job is not None:
                job.update({"status": "done", "recipe": recipe, "note": note})


def start_import_job(url):
    job_id = secrets.token_hex(8)
    with IMPORT_JOBS_LOCK:
        # Keep the table small: drop finished jobs past the last 20.
        finished = [k for k, j in IMPORT_JOBS.items()
                    if j["status"] in ("done", "error")]
        for k in finished[:-19]:
            del IMPORT_JOBS[k]
        IMPORT_JOBS[job_id] = {
            "status": "running", "step": "Starting…", "url": url,
        }
    threading.Thread(target=_run_import_job, args=(job_id, url),
                     daemon=True).start()
    return job_id


# --- Measurement conversion (issue #2) ---
# Parses the leading quantity + unit of an ingredient line so the UI
# can convert it (tap to cycle units, hover for all equivalents).

UNICODE_FRACTIONS = {
    "½": (1, 2), "⅓": (1, 3), "⅔": (2, 3), "¼": (1, 4), "¾": (3, 4),
    "⅛": (1, 8), "⅜": (3, 8), "⅝": (5, 8), "⅞": (7, 8),
    "⅕": (1, 5), "⅖": (2, 5), "⅗": (3, 5), "⅘": (4, 5),
    "⅙": (1, 6), "⅚": (5, 6), "⅐": (1, 7), "⅑": (1, 9), "⅒": (1, 10),
}
FRACTION_CHARS = {
    (1, 2): "½", (1, 3): "⅓", (2, 3): "⅔", (1, 4): "¼", (3, 4): "¾",
    (1, 8): "⅛", (3, 8): "⅜", (5, 8): "⅝", (7, 8): "⅞",
}
# alias -> (family, canonical unit, factor to base unit: ml for volume, g for weight)
UNITS = {}
for _alias, _fam, _canon, _factor in [
    ("tsp", "volume", "tsp", 4.92892159375),
    ("teaspoon", "volume", "tsp", 4.92892159375),
    ("teaspoons", "volume", "tsp", 4.92892159375),
    ("tbsp", "volume", "tbsp", 14.78676478125),
    ("tablespoon", "volume", "tbsp", 14.78676478125),
    ("tablespoons", "volume", "tbsp", 14.78676478125),
    ("cup", "volume", "cup", 236.5882365),
    ("cups", "volume", "cup", 236.5882365),
    ("fl oz", "volume", "fl oz", 29.5735295625),
    ("fluid ounce", "volume", "fl oz", 29.5735295625),
    ("fluid ounces", "volume", "fl oz", 29.5735295625),
    # Drink units: cl is the standard cocktail unit; a shot/jigger is
    # 1.5 fl oz, a pony 1 fl oz, a dash ~1/8 tsp, a splash ~1 tsp.
    ("cl", "volume", "cl", 10.0),
    ("centiliter", "volume", "cl", 10.0),
    ("centiliters", "volume", "cl", 10.0),
    ("centilitre", "volume", "cl", 10.0),
    ("centilitres", "volume", "cl", 10.0),
    ("shot", "volume", "shot", 44.36029434375),
    ("shots", "volume", "shot", 44.36029434375),
    ("jigger", "volume", "jigger", 44.36029434375),
    ("jiggers", "volume", "jigger", 44.36029434375),
    ("pony", "volume", "pony", 29.5735295625),
    ("ponies", "volume", "pony", 29.5735295625),
    ("dash", "volume", "dash", 0.61611519921875),
    ("dashes", "volume", "dash", 0.61611519921875),
    ("drop", "volume", "drop", 0.05),
    ("drops", "volume", "drop", 0.05),
    ("splash", "volume", "splash", 4.92892159375),
    ("splashes", "volume", "splash", 4.92892159375),
    ("pint", "volume", "pint", 473.176473),
    ("pints", "volume", "pint", 473.176473),
    ("quart", "volume", "quart", 946.352946),
    ("quarts", "volume", "quart", 946.352946),
    ("l", "volume", "L", 1000.0),
    ("L", "volume", "L", 1000.0),
    ("liter", "volume", "L", 1000.0),
    ("liters", "volume", "L", 1000.0),
    ("litre", "volume", "L", 1000.0),
    ("litres", "volume", "L", 1000.0),
    ("ml", "volume", "ml", 1.0),
    ("milliliter", "volume", "ml", 1.0),
    ("milliliters", "volume", "ml", 1.0),
    ("millilitre", "volume", "ml", 1.0),
    ("millilitres", "volume", "ml", 1.0),
    ("gal", "volume", "gal", 3785.411784),
    ("gallon", "volume", "gal", 3785.411784),
    ("gallons", "volume", "gal", 3785.411784),
    ("g", "weight", "g", 1.0),
    ("gram", "weight", "g", 1.0),
    ("grams", "weight", "g", 1.0),
    ("kg", "weight", "kg", 1000.0),
    ("kilogram", "weight", "kg", 1000.0),
    ("kilograms", "weight", "kg", 1000.0),
    ("oz", "weight", "oz", 28.349523125),
    ("ounce", "weight", "oz", 28.349523125),
    ("ounces", "weight", "oz", 28.349523125),
    ("lb", "weight", "lb", 453.59237),
    ("lbs", "weight", "lb", 453.59237),
    ("pound", "weight", "lb", 453.59237),
    ("pounds", "weight", "lb", 453.59237),
]:
    UNITS[_alias] = (_fam, _canon, _factor)

CYCLE_UNITS = {
    "volume": ["cup", "tbsp", "tsp", "ml", "fl oz", "L"],
    "weight": ["lb", "oz", "g", "kg"],
}


# Bare "oz" is weight in food ("8 oz chicken") but fluid in drinks
# ("2 oz gin"). When the ingredient names a liquid, read oz as fl oz.
LIQUID_WORDS = {
    "gin", "vodka", "rum", "tequila", "whiskey", "whisky", "bourbon",
    "scotch", "brandy", "cognac", "vermouth", "liqueur", "campari",
    "aperol", "cointreau", "curacao", "chartreuse", "absinthe", "mezcal",
    "pisco", "sake", "wine", "champagne", "prosecco", "beer", "cider",
    "juice", "syrup", "soda", "tonic", "water", "milk", "cream", "coffee",
    "espresso", "lemonade", "cola", "ale", "sherry", "port", "amaro",
    "bitters", "stock", "broth", "oil", "vinegar",
}
# ...except these are weighed, not poured ("8 oz cream cheese").
SOLID_VETO_WORDS = {"cheese", "ice"}


def _maybe_fluid_oz(fam, canon, rest):
    """Remap a bare-oz measurement to fl oz when the ingredient is a liquid."""
    if canon != "oz":
        return fam, canon
    words = set(re.findall(r"[a-z]+", rest.lower()))
    if words & LIQUID_WORDS and not (words & SOLID_VETO_WORDS):
        return "volume", "fl oz"
    return fam, canon


def unit_display(unit, amount):
    if unit == "cup":
        return "cup" if amount == 1 else "cups"
    if unit == "pint":
        return "pint" if amount == 1 else "pints"
    if unit == "quart":
        return "quart" if amount == 1 else "quarts"
    if unit == "shot":
        return "shot" if amount == 1 else "shots"
    if unit == "dash":
        return "dash" if amount == 1 else "dashes"
    if unit == "jigger":
        return "jigger" if amount == 1 else "jiggers"
    if unit == "pony":
        return "pony" if amount == 1 else "ponies"
    if unit == "drop":
        return "drop" if amount == 1 else "drops"
    if unit == "splash":
        return "splash" if amount == 1 else "splashes"
    return unit


def fmt_amount(x, unit):
    """Format an amount: fractions for US units, rounded for metric."""
    if unit in ("ml", "g"):
        if x >= 100:
            return str(int(round(x)))
        r = round(x, 1)
        return str(int(r)) if r == int(r) else f"{r:.1f}"
    if unit in ("kg", "L"):
        return f"{x:.2f}".rstrip("0").rstrip(".")
    from fractions import Fraction

    frac = Fraction(x).limit_denominator(8)
    if abs(float(frac) - x) > 0.02:
        # No close fraction (e.g. 0.08 gal) — a decimal is more honest.
        return f"{x:.2f}".rstrip("0").rstrip(".")
    whole = frac.numerator // frac.denominator
    rem = frac - whole
    if rem == 0:
        return str(whole)
    fchar = FRACTION_CHARS.get((rem.numerator, rem.denominator))
    if fchar is None:
        return f"{x:.2f}".rstrip("0").rstrip(".")
    return f"{whole}{fchar}" if whole else fchar


def convert_amount(amount, from_unit, to_unit):
    _fam, _canon, f1 = UNITS[from_unit]
    _fam2, _canon2, f2 = UNITS[to_unit]
    return amount * f1 / f2


def _parse_number(s):
    """Parse a leading number (mixed, fraction, unicode, decimal).

    Returns (value, chars_consumed) or None.
    """
    m = re.match(r"^(\d+)\s+(\d+)/(\d+)", s)
    if m:
        return int(m.group(1)) + int(m.group(2)) / int(m.group(3)), m.end()
    m = re.match(r"^(\d+)/(\d+)", s)
    if m:
        return int(m.group(1)) / int(m.group(2)), m.end()
    m = re.match(r"^(\d+(?:\.\d+)?)\s*([½⅓⅔¼¾⅛⅜⅝⅞⅕⅖⅗⅘⅙⅚⅐⅑⅒])", s)
    if m:
        num, den = UNICODE_FRACTIONS[m.group(2)]
        return float(m.group(1)) + num / den, m.end()
    m = re.match(r"^([½⅓⅔¼¾⅛⅜⅝⅞⅕⅖⅗⅘⅙⅚⅐⅑⅒])", s)
    if m:
        num, den = UNICODE_FRACTIONS[m.group(1)]
        return num / den, m.end()
    m = re.match(r"^(\d+(?:\.\d+)?)", s)
    if m:
        return float(m.group(1)), m.end()
    return None


def _match_unit(rest):
    """Match a leading unit in rest. Returns (family, canon, rest) or None.

    A trailing period after the unit is cocktail notation ("1 oz.
    vodka") and is consumed, not part of the ingredient name.
    """
    low = rest.lower()
    for alias in sorted(UNITS, key=len, reverse=True):
        if low == alias or low.startswith(alias + " ") or low.startswith(alias + "."):
            fam, canon, _factor = UNITS[alias]
            tail = rest[len(alias):]
            if tail.startswith("."):
                tail = tail[1:]
            return fam, canon, tail.strip()
    return None


def parse_measure(text):
    """Parse the leading measurement of an ingredient line.

    Returns {"amount"|"low"/"high", "unit", "family", "rest"} or None
    when the line starts with no convertible measurement.
    """
    s = text.strip()
    m = re.match(r"^(\d+(?:\.\d+)?)\s*[–-]\s*(\d+(?:\.\d+)?)\s+(.*)$", s)
    if m:
        unit = _match_unit(m.group(3))
        if unit:
            fam, canon, rest = unit
            fam, canon = _maybe_fluid_oz(fam, canon, rest)
            return {
                "low": float(m.group(1)),
                "high": float(m.group(2)),
                "unit": canon,
                "family": fam,
                "rest": rest,
            }
        return None
    num = _parse_number(s)
    if not num:
        return None
    value, idx = num
    unit = _match_unit(s[idx:].strip())
    if not unit:
        return None
    fam, canon, rest = unit
    fam, canon = _maybe_fluid_oz(fam, canon, rest)
    return {"amount": value, "unit": canon, "family": fam, "rest": rest}


def conversions_tooltip(m):
    """'1⅓ cups = 21⅓ tbsp · 64 tsp · 315 ml · …' for the title tooltip.

    Only the units the click-cycle offers, and never a unit the amount
    rounds to zero in (no '0 quarts' for 2 tsp).
    """
    parts = []
    for unit in CYCLE_UNITS[m["family"]]:
        if unit == m["unit"]:
            continue
        if "amount" in m:
            v = convert_amount(m["amount"], m["unit"], unit)
            if fmt_amount(v, unit) == "0":
                continue
            parts.append(f"{fmt_amount(v, unit)} {unit_display(unit, v)}")
        else:
            lo = convert_amount(m["low"], m["unit"], unit)
            hi = convert_amount(m["high"], m["unit"], unit)
            if fmt_amount(hi, unit) == "0":
                continue
            parts.append(
                f"{fmt_amount(lo, unit)}–{fmt_amount(hi, unit)} "
                f"{unit_display(unit, hi)}"
            )
    return " = ".join(parts)


def ingredient_li(text):
    """Render one ingredient line, with a tap-to-convert button when
    it starts with a convertible measurement."""
    m = parse_measure(text)
    if not m:
        return f"<li>{html.escape(text)}</li>"
    if "amount" in m:
        data = f" data-base-amount='{m['amount']}'"
    else:
        data = f" data-base-low='{m['low']}' data-base-high='{m['high']}'"
    title = html.escape(conversions_tooltip(m), quote=True)
    return (
        f"<li><button type='button' class='conv' data-base-unit='{m['unit']}'"
        f" data-family='{m['family']}'{data}"
        f" data-rest='{html.escape(m['rest'], quote=True)}'"
        f" title='Click to convert · {title}'>{html.escape(text)}</button></li>"
    )


def page(title, body):
    # Dark is the default theme; the toggle stores a light/dark choice
    # in localStorage, applied in <head> so there is no light flash.
    return (
        "<!doctype html><html data-theme='dark'><head><meta charset='utf-8'>"
        "<meta name='viewport' content='width=device-width, initial-scale=1'>"
        f"<title>{html.escape(title)}</title>"
        "<script>(function(){try{var t=localStorage.getItem('recipedb-theme');"
        "if(t==='light'||t==='dark'){document.documentElement"
        ".setAttribute('data-theme',t);}}catch(e){}})();</script>"
        "<style>"
        ":root,[data-theme='dark']{color-scheme:dark;"
        "--bg:#17191f;--surface:#1f232b;--fg:#e8e6e3;--muted:#a8a29a;"
        "--border:#333842;--link:#7fb3ff;--chip-bg:#2a2f3a;"
        "--input-bg:#22262e;--input-border:#444a56;"
        "--btn-bg:#e8e6e3;--btn-fg:#17191f;"
        "--error-bg:#3a1d1d;--error-border:#8a3a3a}"
        "[data-theme='light']{color-scheme:light;"
        "--bg:#ffffff;--surface:#f6f6f6;--fg:#222;--muted:#555;"
        "--border:#ddd;--link:#0b5cad;--chip-bg:#eef3f8;"
        "--input-bg:#ffffff;--input-border:#bbb;"
        "--btn-bg:#222;--btn-fg:#fff;"
        "--error-bg:#fdecea;--error-border:#e57373}"
        "body{font-family:system-ui,sans-serif;max-width:760px;margin:0 auto;"
        "padding:1rem;line-height:1.5;color:var(--fg);background:var(--bg)}"
        "header{display:flex;justify-content:space-between;align-items:baseline;"
        "flex-wrap:wrap;gap:.5rem;border-bottom:2px solid var(--border);"
        "padding-bottom:.5rem}"
        "header a{color:var(--fg);text-decoration:none;font-weight:600}"
        "nav{display:flex;gap:.5rem;align-items:center}"
        "a{color:var(--link)}"
        ".card{border:1px solid var(--border);border-radius:10px;"
        "padding:1rem;margin:1rem 0;background:var(--surface)}"
        ".card h2{margin:0 0 .25rem}"
        ".meta{color:var(--muted);font-size:.9rem}"
        ".chip{display:inline-block;background:var(--chip-bg);border-radius:20px;"
        "padding:.15rem .6rem;margin:.15rem .25rem .15rem 0;font-size:.85rem}"
        "form.search{display:flex;gap:.5rem;margin:1rem 0}"
        "form.search input[type=search]{flex:1;padding:.6rem;font-size:1rem}"
        "label{display:block;margin:.75rem 0 .25rem;font-weight:600}"
        "input[type=text],input[type=url],input[type=number],input[type=search],textarea{"
        "width:100%;box-sizing:border-box;padding:.6rem;font-size:1rem;"
        "border:1px solid var(--input-border);border-radius:6px;"
        "background:var(--input-bg);color:var(--fg)}"
        "textarea{min-height:6rem}"
        "button{padding:.6rem 1.2rem;font-size:1rem;border:0;border-radius:6px;"
        "background:var(--btn-bg);color:var(--btn-fg);cursor:pointer}"
        "button.theme-toggle{padding:.3rem .6rem;font-size:.9rem;"
        "background:transparent;color:var(--fg);"
        "border:1px solid var(--border)}"
        ".fav{color:#f0b429}"
        "button.fav-btn{padding:.2rem .55rem;font-size:.95rem;"
        "background:transparent;color:var(--muted);"
        "border:1px solid var(--border)}"
        "button.fav-btn.on{color:#f0b429;border-color:#f0b429}"
        ".error{background:var(--error-bg);border:1px solid var(--error-border);"
        "border-radius:6px;padding:.75rem 1rem}"
        ".progress{border:1px solid var(--border);border-radius:6px;"
        "padding:.75rem 1rem;background:var(--surface)}"
        ".spinner{display:inline-block;width:.9rem;height:.9rem;"
        "border:2px solid var(--muted);border-top-color:var(--fg);"
        "border-radius:50%;animation:spin 1s linear infinite;"
        "vertical-align:-2px}"
        "@keyframes spin{to{transform:rotate(360deg)}}"
        ".board{position:relative}"
        ".board-tools{display:flex;justify-content:flex-end;margin-bottom:.5rem}"
        ".node{position:relative;background:var(--surface);"
        "border:1px solid var(--border);border-radius:12px;margin:0 0 1rem;"
        "box-shadow:0 2px 10px rgba(0,0,0,.25)}"
        ".board.laid-out .node{position:absolute;margin:0;max-width:100%}"
        ".node-head{display:flex;align-items:center;gap:.5rem;"
        "padding:.5rem .75rem;border-bottom:1px solid var(--border);"
        "cursor:grab;user-select:none;touch-action:none;font-weight:600}"
        ".node-head:active{cursor:grabbing}"
        ".node-head .theme-toggle{margin-left:auto}"
        ".grip{opacity:.55}"
        ".node-body{padding:.75rem 1rem}"
        ".node-body h2,.node-body h3{margin:.5rem 0 .25rem}"
        ".node-body ul,.node-body ol{margin:.25rem 0;padding-left:1.25rem}"
        ".resize-handle{position:absolute;right:5px;bottom:5px;width:16px;"
        "height:16px;cursor:nwse-resize;touch-action:none;opacity:.55;"
        "background:linear-gradient(135deg,transparent 50%,var(--muted) 50%,"
        "var(--muted) 62%,transparent 62%,transparent 72%,var(--muted) 72%,"
        "var(--muted) 84%,transparent 84%)}"
        "button.conv{background:none;border:0;padding:0;font:inherit;"
        "color:inherit;text-align:left;cursor:pointer;"
        "text-decoration:underline dotted}"
        "button.conv:hover{color:var(--link)}"
        ".bar-items{display:flex;flex-wrap:wrap;gap:.4rem;margin:.5rem 0}"
        ".bar-item{display:inline-flex;align-items:center;gap:.3rem;"
        "background:var(--chip-bg);border-radius:20px;"
        "padding:.15rem .25rem .15rem .6rem;font-size:.9rem}"
        "button.bar-x{padding:0 .4rem;font-size:.85rem;line-height:1.2;"
        "background:transparent;color:var(--muted);border:0;border-radius:50%}"
        "button.bar-x:hover{color:var(--fg)}"
        "table.bar-map{border-collapse:collapse;width:100%;font-size:.9rem}"
        "table.bar-map td,table.bar-map th{border-bottom:1px solid var(--border);"
        "padding:.3rem .4rem;text-align:left;vertical-align:top}"
        "</style>"
        f"</head><body><header><a href='/'>🍲 recipeDB</a>"
        "<nav><a href='/bar'>My bar</a><a href='/add'>+ Add recipe</a>"
        "<button class='theme-toggle' id='theme-toggle' type='button'>"
        "☀️ Light</button></nav></header>"
        f"<h1>{html.escape(title)}</h1>{body}"
        "<script>(function(){var btn=document.getElementById('theme-toggle');"
        "if(!btn)return;function label(){btn.textContent="
        "document.documentElement.getAttribute('data-theme')==='dark'"
        "?'☀️ Light':'🌙 Dark';}label();"
        "btn.addEventListener('click',function(){var next="
        "document.documentElement.getAttribute('data-theme')==='dark'"
        "?'light':'dark';document.documentElement.setAttribute('data-theme',next);"
        "try{localStorage.setItem('recipedb-theme',next);}catch(e){}label();});"
        "})();</script>"
        "<script>(function(){"
        "var CONV={volume:{tsp:4.92892159375,tbsp:14.78676478125,"
        "cup:236.5882365,'fl oz':29.5735295625,pint:473.176473,"
        "quart:946.352946,L:1000,ml:1,gal:3785.411784,"
        "cl:10,shot:44.36029434375,jigger:44.36029434375,"
        "pony:29.5735295625,dash:0.61611519921875,drop:0.05,"
        "splash:4.92892159375},"
        "weight:{g:1,kg:1000,oz:28.349523125,lb:453.59237}};"
        "var CYCLE={volume:['cup','tbsp','tsp','ml','fl oz','L'],"
        "weight:['lb','oz','g','kg']};"
        "var FRAC={'1/2':'½','1/3':'⅓','2/3':'⅔','1/4':'¼','3/4':'¾',"
        "'1/8':'⅛','3/8':'⅜','5/8':'⅝','7/8':'⅞'};"
        "function fmt(x,unit){"
        "if(unit==='ml'||unit==='g'){"
        "if(x>=100){return String(Math.round(x));}"
        "var r=Math.round(x*10)/10; return (r%1===0)?String(r):r.toFixed(1);}"
        "if(unit==='kg'||unit==='L'){"
        "return x.toFixed(2).replace(/0+$/,'').replace(/\\.$/,'');}"
        "var whole=Math.floor(x+1e-9), frac=x-whole, best=[0,1], bestErr=1;"
        "[2,3,4,8].forEach(function(d){var n=Math.round(frac*d);"
        "var e=Math.abs(frac-n/d); if(e<bestErr){bestErr=e; best=[n,d];}});"
        "if(bestErr<0.03&&best[0]>0){"
        "var ch=FRAC[best[0]+'/'+best[1]];"
        "if(ch){return whole?whole+ch:ch;}}"
        "if(bestErr<0.03&&best[0]===0){return String(whole);}"
        "return x.toFixed(2).replace(/0+$/,'').replace(/\\.$/,'');}"
        "function disp(unit,x){"
        "if(unit==='cup'){return x===1?'cup':'cups';}"
        "if(unit==='pint'){return x===1?'pint':'pints';}"
        "if(unit==='quart'){return x===1?'quart':'quarts';}"
        "if(unit==='shot'){return x===1?'shot':'shots';}"
        "if(unit==='dash'){return x===1?'dash':'dashes';}"
        "if(unit==='jigger'){return x===1?'jigger':'jiggers';}"
        "if(unit==='pony'){return x===1?'pony':'ponies';}"
        "if(unit==='drop'){return x===1?'drop':'drops';}"
        "if(unit==='splash'){return x===1?'splash':'splashes';}"
        "return unit;}"
        "function convert(b,unit){"
        "var fam=b.getAttribute('data-family');"
        "var base=b.getAttribute('data-base-unit');"
        "var rest=b.getAttribute('data-rest');"
        "function amt(v){return v*CONV[fam][base]/CONV[fam][unit];}"
        "var txt;"
        "if(b.hasAttribute('data-base-amount')){"
        "var v=amt(parseFloat(b.getAttribute('data-base-amount')));"
        "txt=fmt(v,unit)+' '+disp(unit,v)+' '+rest;"
        "}else{"
        "var lo=amt(parseFloat(b.getAttribute('data-base-low')));"
        "var hi=amt(parseFloat(b.getAttribute('data-base-high')));"
        "txt=fmt(lo,unit)+'–'+fmt(hi,unit)+' '+disp(unit,hi)+' '+rest;}"
        "b.setAttribute('data-unit',unit); b.textContent=txt;}"
        "document.querySelectorAll('.conv').forEach(function(b){"
        "b.setAttribute('data-unit',b.getAttribute('data-base-unit'));"
        "b.addEventListener('click',function(){"
        "var cycle=CYCLE[b.getAttribute('data-family')];"
        "var idx=cycle.indexOf(b.getAttribute('data-unit'));"
        "convert(b,cycle[(idx+1)%cycle.length]);});});"
        "var metricBtn=document.getElementById('units-metric');"
        "if(metricBtn){metricBtn.addEventListener('click',function(){"
        "var toMetric=metricBtn.getAttribute('data-mode')!=='metric';"
        "document.querySelectorAll('.conv').forEach(function(b){"
        "var fam=b.getAttribute('data-family');"
        "convert(b,toMetric?(fam==='volume'?'ml':'g')"
        ":b.getAttribute('data-base-unit'));});"
        "metricBtn.setAttribute('data-mode',toMetric?'metric':'us');"
        "metricBtn.textContent=toMetric?'Show US units':'Show metric';});}"
        "var board=document.getElementById('board');"
        "if(!board){return;}"
        "var slug=board.getAttribute('data-slug');"
        "var key='recipedb-layout-'+slug;"
        "var nodes=Array.prototype.slice.call(board.querySelectorAll('.node'));"
        "var saved=null;"
        "try{saved=JSON.parse(localStorage.getItem(key)||'null');}catch(e){}"
        "function boardHeight(){var h=0;"
        "nodes.forEach(function(n){h=Math.max(h,n.offsetTop+n.offsetHeight);});"
        "board.style.height=h+'px';}"
        "function save(){var out={};"
        "nodes.forEach(function(n){var o={left:n.style.left,top:n.style.top,"
        "width:n.style.width};"
        "if(n.style.height){o.height=n.style.height;}"
        "out[n.getAttribute('data-card')]=o;});"
        "try{localStorage.setItem(key,JSON.stringify(out));}catch(e){}}"
        "if(saved){"
        "nodes.forEach(function(n){var o=saved[n.getAttribute('data-card')];"
        "if(!o){return;}"
        "n.style.left=o.left; n.style.top=o.top; n.style.width=o.width;"
        "if(o.height){n.style.height=o.height; n.style.overflow='auto';}});"
        "board.classList.add('laid-out');"
        "requestAnimationFrame(boardHeight);"
        "}else{"
        "var br=board.getBoundingClientRect();"
        "nodes.forEach(function(n){var r=n.getBoundingClientRect();"
        "n.style.left=(r.left-br.left)+'px';"
        "n.style.top=(r.top-br.top)+'px';"
        "n.style.width=r.width+'px';});"
        "board.classList.add('laid-out'); boardHeight();}"
        "nodes.forEach(function(n){"
        "var head=n.querySelector('.node-head');"
        "head.addEventListener('pointerdown',function(e){"
        "if(e.target.closest('button')){return;}"
        "e.preventDefault();"
        "var sx=e.clientX, sy=e.clientY, sl=n.offsetLeft, st=n.offsetTop;"
        "head.setPointerCapture(e.pointerId);"
        "function move(ev){"
        "n.style.left=(sl+ev.clientX-sx)+'px';"
        "n.style.top=Math.max(0,st+ev.clientY-sy)+'px'; boardHeight();}"
        "function up(){"
        "head.removeEventListener('pointermove',move);"
        "head.removeEventListener('pointerup',up); save();}"
        "head.addEventListener('pointermove',move);"
        "head.addEventListener('pointerup',up);});"
        "var h=n.querySelector('.resize-handle');"
        "h.addEventListener('pointerdown',function(e){"
        "e.preventDefault(); e.stopPropagation();"
        "var sx=e.clientX, sy=e.clientY, sw=n.offsetWidth, sh=n.offsetHeight;"
        "h.setPointerCapture(e.pointerId);"
        "function move(ev){"
        "n.style.width=Math.max(240,sw+ev.clientX-sx)+'px';"
        "n.style.height=Math.max(80,sh+ev.clientY-sy)+'px';"
        "n.style.overflow='auto'; boardHeight();}"
        "function up(){"
        "h.removeEventListener('pointermove',move);"
        "h.removeEventListener('pointerup',up); save();}"
        "h.addEventListener('pointermove',move);"
        "h.addEventListener('pointerup',up);});});"
        "var reset=document.getElementById('layout-reset');"
        "if(reset){reset.addEventListener('click',function(){"
        "try{localStorage.removeItem(key);}catch(e){} location.reload();});}"
        "})();</script>"
        "</body></html>"
    ).encode("utf-8")


ADD_FIELDS = [
    ("title", "Title *", "text"),
    ("slug", "Slug (optional — auto-generated from the title)", "text"),
    ("description", "Description", "text"),
    ("source", "Source URL", "url"),
    ("submitted_by", "Submitted by", "text"),
    ("prep_time", "Prep time", "text"),
    ("cook_time", "Cook time", "text"),
    ("total_time", "Total time", "text"),
    ("serves", "Serves", "number"),
    ("oven_temperature", "Oven temperature", "text"),
    ("pan", "Pan", "text"),
    ("done_temperature", "Done temperature", "text"),
    ("storage", "Storage notes", "text"),
    ("tags", "Tags — comma-separated (auto-detected if left blank)", "text"),
]


def import_box_html():
    return (
        "<form class='search' method='get' action='/import'>"
        "<input type='url' name='url' required"
        " placeholder='Paste a recipe URL or YouTube link…'>"
        "<button type='submit'>Import</button></form>"
        "<p class='meta'>Import reads the page's recipe "
        "details (or a YouTube video's description and "
        "captions) and fills the form below — check it, then "
        "save. Manual entry still works as before.</p>"
    )


def parse_recipe_form(fields, slug=None):
    """Shared validation for the add and edit forms.

    `slug` is the existing slug for an edit (the slug never changes);
    None for an add, where the slug comes from the form or the title.
    Returns (values, recipe, ingredients, steps, tried, error) —
    `error` is a message string when the form is invalid, else None.
    """
    values = {name: fields.get(name, "") for name, _, _ in ADD_FIELDS}
    values["ingredients"] = fields.get("ingredients", "")
    values["steps"] = fields.get("steps", "")
    # Keep checkbox state so an error re-render does not lose it.
    values["tried"] = "tried" in fields
    values["favorite"] = "favorite" in fields
    title = values["title"].strip()
    # Ingredient lines are (part, text) pairs. A line like "[Dough]"
    # starts a new part group — that is how the edit form round-trips
    # the seed recipes' grouped ingredients instead of flattening them.
    ingredients = []
    part = ""
    for line in values["ingredients"].splitlines():
        line = line.strip()
        if not line:
            continue
        group = re.fullmatch(r"\[(.+)\]", line)
        if group:
            part = group.group(1).strip()
            continue
        ingredients.append((part, line))
    steps = [
        line.strip() for line in values["steps"].splitlines() if line.strip()
    ]
    if slug is None:
        slug = slugify(values["slug"] or title)
    serves = None
    if values["serves"].strip():
        try:
            serves = int(values["serves"])
        except ValueError:
            return (
                values, None, ingredients, steps, False,
                "Serves must be a whole number.",
            )
    if not title or not ingredients or not steps:
        return (
            values, None, ingredients, steps, False,
            "Title, at least one ingredient, and at least one step"
            " are required.",
        )
    recipe = {
        "slug": slug,
        "title": title,
        "description": values["description"].strip(),
        "source": values["source"].strip(),
        "submitted_by": values["submitted_by"].strip(),
        "prep_time": values["prep_time"].strip(),
        "cook_time": values["cook_time"].strip(),
        "total_time": values["total_time"].strip(),
        "serves": serves,
        "oven_temperature": values["oven_temperature"].strip(),
        "pan": values["pan"].strip(),
        "done_temperature": values["done_temperature"].strip(),
        "storage": values["storage"].strip(),
        # Hand-typed tags merged with auto-detected ones: leaving the
        # field blank still tags the recipe (drink, gin…), and typing
        # your own tags keeps them — a hand-typed category wins over
        # a different detected one (see merge_tags).
        "tags": merge_tags(
            [t.strip() for t in values["tags"].split(",") if t.strip()],
            detect_tags(title, [text for _part, text in ingredients]),
        ),
        "favorite": "favorite" in fields,
    }
    return values, recipe, ingredients, steps, "tried" in fields, None


def recipe_form_values(recipe):
    """Prefill values for the edit form, including [Part] group headers
    so grouped ingredients round-trip instead of flattening.
    """
    lines = []
    current_part = None
    for item in recipe["ingredients"]:
        if item.get("part") and item["part"] != current_part:
            current_part = item["part"]
            lines.append(f"[{current_part}]")
        lines.append(item["text"])
    return {
        "title": recipe["title"],
        "slug": recipe["slug"],
        "description": recipe["description"],
        "source": recipe["source"],
        "submitted_by": recipe["submitted_by"],
        "prep_time": recipe["prep_time"],
        "cook_time": recipe["cook_time"],
        "total_time": recipe["total_time"],
        "serves": str(recipe["serves"]) if recipe["serves"] else "",
        "oven_temperature": recipe["oven_temperature"],
        "pan": recipe["pan"],
        "done_temperature": recipe["done_temperature"],
        "storage": recipe["storage"],
        "tags": ", ".join(recipe.get("tags") or []),
        "ingredients": "\n".join(lines),
        "steps": "\n".join(recipe["steps"]),
        "tried": recipe.get("tried"),
        "favorite": recipe.get("favorite"),
    }


def add_form(values=None, error=None, action="/add",
             submit_label="Save recipe", slug_readonly=False):
    values = values or {}
    parts = []
    if error:
        parts.append(f"<p class='error'>{html.escape(error)}</p>")
    parts.append(f"<form method='post' action='{html.escape(action, quote=True)}'>")
    for name, label, kind in ADD_FIELDS:
        if name == "slug" and slug_readonly:
            label = "Slug (doesn't change — it's the recipe's address)"
        readonly = " readonly" if name == "slug" and slug_readonly else ""
        parts.append(
            f"<label for='{name}'>{html.escape(label)}</label>"
            f"<input type='{kind}' id='{name}' name='{name}'{readonly}"
            f" value='{html.escape(values.get(name, ''), quote=True)}'>"
        )
    checked = " checked" if values.get("tried") else ""
    fav_checked = " checked" if values.get("favorite") else ""
    parts.append(
        "<label for='ingredients'>Ingredients * — one per line ([Part] starts a group)</label>"
        f"<textarea id='ingredients' name='ingredients'>{html.escape(values.get('ingredients', ''))}</textarea>"
        "<label for='steps'>Steps * — one per line</label>"
        f"<textarea id='steps' name='steps'>{html.escape(values.get('steps', ''))}</textarea>"
        f"<label><input type='checkbox' name='tried'{checked}> Tried it</label>"
        f"<label><input type='checkbox' name='favorite'{fav_checked}>"
        " <span class='fav'>★</span> Favorite</label>"
        f"<p><button type='submit'>{html.escape(submit_label)}</button></p>"
        "</form>"
    )
    return "".join(parts)


def import_progress_html(job_id):
    # Progress box + the (disabled) add form + the polling script.
    # The form stays disabled while the job runs so the import can't
    # overwrite something the user is typing; the script enables it
    # and fills it in when the job finishes.
    script = (
        "<script>(function(){"
        "var jobId=" + json.dumps(job_id) + ";"
        "var box=document.getElementById('import-progress');"
        "var stepEl=document.getElementById('import-step');"
        "var elapsedEl=document.getElementById('import-elapsed');"
        "var fields=document.getElementById('recipe-fields');"
        "var started=Date.now();"
        "function esc(s){return String(s==null?'':s)"
        ".replace(/&/g,'&amp;').replace(/</g,'&lt;')"
        ".replace(/>/g,'&gt;').replace(/\"/g,'&quot;');}"
        "function setVal(id,v){var el=document.getElementById(id);"
        "if(el&&v!==undefined&&v!==null)el.value=v;}"
        "var timer=setInterval(function(){"
        "elapsedEl.textContent=' ('+Math.floor((Date.now()-started)/1000)+'s)';"
        "fetch('/import/status/'+jobId).then(function(r){return r.json();})"
        ".then(function(job){"
        "if(job.status==='running'){stepEl.textContent=job.step||'Working…';return;}"
        "clearInterval(timer);"
        "fields.removeAttribute('disabled');"
        "if(job.status==='error'||!job.recipe){"
        "box.innerHTML=\"<p class='error'>\"+esc(job.error||'Import was interrupted — try again.')+'</p>';"
        "return;}"
        "var r=job.recipe;"
        "setVal('title',r.title);setVal('description',r.description);"
        "setVal('source',r.source);setVal('prep_time',r.prep_time);"
        "setVal('cook_time',r.cook_time);setVal('total_time',r.total_time);"
        "setVal('serves',r.serves);setVal('oven_temperature',r.oven_temperature);"
        "setVal('tags',(r.tags||[]).join(', '));"
        "document.getElementById('ingredients').value=(r.ingredients||[]).join('\\n');"
        "document.getElementById('steps').value=(r.steps||[]).join('\\n');"
        "var out='<p>'+esc(job.note)+'</p>';"
        "if(r.transcript){var t=r.transcript.slice(0,6000);"
        "if(r.transcript.length>6000)t+='…';"
        "out+='<details><summary>Video transcript ('+r.transcript.length"
        "+' chars) — for reference while you fill in the steps</summary><p>'+esc(t)+'</p></details>';}"
        "box.innerHTML=out;"
        "}).catch(function(){clearInterval(timer);"
        "fields.removeAttribute('disabled');"
        "box.innerHTML=\"<p class='error'>Lost contact with the import — try again.</p>\";});"
        "},1000);"
        "})();</script>"
    )
    return (
        "<div class='progress' id='import-progress'>"
        "<p><span class='spinner'></span> "
        "<span id='import-step'>Starting…</span>"
        "<span id='import-elapsed'></span></p></div>"
        "<fieldset id='recipe-fields' disabled>"
        + add_form()
        + "</fieldset>"
        + script
    )


def favorite_button_html(slug, is_favorite, next_path):
    """One-tap ★ toggle, used on list cards and the recipe page.

    `next_path` is where the POST redirects back to, so starring
    from the list stays on the list. The handler only honours
    same-site paths.
    """
    star = "★" if is_favorite else "☆"
    label = "Favorited" if is_favorite else "Favorite"
    on = " on" if is_favorite else ""
    return (
        "<form method='post' style='display:inline' action='/recipes/"
        f"{html.escape(slug, quote=True)}/favorite'>"
        f"<input type='hidden' name='next'"
        f" value='{html.escape(next_path, quote=True)}'>"
        f"<button type='submit' class='fav-btn{on}'"
        f" title='{label}' aria-label='{label}'>{star}</button></form>"
    )


# --- My bar ---
# The cook's cabinet list plus the drink views: Can make now, Need 1,
# Need 2, Need 3+. A bar item is a plain name ("gin", "limes",
# "Aperol"). Every ingredient line of a drink recipe is mapped to a
# requirement by the table below: "2 oz gin (I used Empress 1908 Gin)"
# needs the gin requirement, and a bar item "gin" covers it. Lines
# with alternatives ("lemon or lime juice", "cream or milk") match
# several requirements, and any one of them covers the line. An
# ingredient with no table match falls back to a literal phrase match
# on the ingredient text, so new ingredients work without a code
# change. Ice, garnish, rim, "for serving" and optional lines are
# never counted.

BAR_CANONICAL = [
    # (key, label, ingredient regex, bar-item regex)
    ("kahlua", "Kahlúa or coffee liqueur",
     r"\bkahlua\b|\bcoffee liqueur\b",
     r"\bkahlua\b|\bcoffee liqueur\b"),
    ("passion fruit liqueur", "passion fruit liqueur",
     r"\bpassion fruit liqueur\b",
     r"\bpassion fruit liqueur\b"),
    ("passion fruit puree", "passion fruit purée",
     r"\bpassion fruit\b(?!\s+liqueur)",
     r"\bpassion fruit\b(?!\s*liqueur)"),
    ("orange bitters", "orange bitters",
     r"\borange bitters\b",
     r"\borange bitters\b"),
    ("orange juice", "orange juice",
     r"\borange juice\b",
     r"\boranges?\b(?!\s+(?:bitters|juice|peel|twist|wheel))"
     r"|\borange juice\b"),
    ("orange", "orange",
     r"\borange(?:s)?\b(?!\s+(?:bitters|juice|twist|peel|wheel|vodka|liqueur))",
     r"\boranges?\b(?!\s+(?:bitters|juice|peel|twist|wheel|vodka|liqueur))"),
    ("lemon juice", "lemon juice",
     r"\blemons?\b(?!\s+(?:vodka|gin|rum|tequila|liqueur))",
     r"\blemons?\b(?!\s+(?:vodka|gin|rum|tequila|liqueur))"),
    ("lime juice", "lime juice",
     r"\blimes?\b(?!\s+(?:vodka|gin|rum|tequila|liqueur))",
     r"\blimes?\b(?!\s+(?:vodka|gin|rum|tequila|liqueur))"),
    ("cranberry juice", "cranberry juice",
     r"\bcranberry juice\b",
     r"\bcranberry juice\b|\bcranberries\b"
     r"|\bcranberry\b(?!\s+(?:ginger|seltzer))"),
    ("pineapple juice", "pineapple juice",
     r"\bpineapple\b",
     r"\bpineapple\b"),
    ("cranberry ginger ale", "cranberry ginger ale",
     r"\bcranberry ginger ale\b|\bcranberry seltzer\b",
     r"\bcranberry ginger ale\b|\bginger ale\b|\bcranberry seltzer\b"
     r"|\bseltzer\b|\bsparkling water\b|\bprosecco\b|\bchampagne\b"),
    ("prosecco", "prosecco",
     r"\bprosecco\b",
     r"\bprosecco\b|\bchampagne\b|\bsparkling wine\b|\bcava\b"),
    ("club soda", "club soda",
     r"\bclub soda\b|\bsoda water\b",
     r"\bclub soda\b|\bsoda water\b"),
    ("tonic water", "tonic water",
     r"\btonic\b",
     r"\btonic\b"),
    ("cola", "cola",
     r"\bcola\b",
     r"\bcola\b|\bcoke\b|\bcoca[- ]?cola\b"),
    ("water", "water",
     r"\bhot water\b|(?<!sparkling )(?<!soda )(?<!tonic )(?<!coconut )"
     r"\bwater\b",
     r"(?<!sparkling )(?<!soda )(?<!tonic )(?<!coconut )\bwater\b"),
    ("espresso", "espresso or cold brew",
     r"\bespresso\b|\bcold brew\b|\bcoffee concentrate\b",
     r"\bespresso\b|\bcold brew\b|\bcoffee\b(?!\s+liqueur)"),
    ("honey-ginger syrup", "honey-ginger syrup",
     r"\bhoney[- ]ginger syrup\b",
     r"\bhoney[- ]ginger\b|\bginger syrup\b"),
    ("honey syrup", "honey syrup",
     r"\bhoney syrup\b",
     r"\bhoney syrup\b|\bhoney\b(?![- ]*ginger)(?!\s+syrup)"),
    ("simple syrup", "simple syrup",
     r"\bsimple syrup\b",
     r"\bsimple syrup\b|\bsugar syrup\b"),
    ("honey", "honey",
     r"\bhoney\b(?![- ]*ginger)(?!\s+syrup)",
     r"\bhoney\b(?![- ]*ginger)(?!\s+syrup)"),
    ("agave syrup", "agave syrup",
     r"\bagave\b",
     r"\bagave\b"),
    ("raspberry syrup", "raspberry syrup",
     r"\braspberry syrup\b",
     r"\braspberry syrup\b|\bcreme de framboise\b"),
    ("egg white", "egg white",
     r"\begg whites?\b",
     r"\begg whites?\b"),
    ("eggs", "eggs",
     r"\beggs?\b(?!\s+white)",
     r"\beggs?\b(?!\s+white)"),
    ("ice cream", "ice cream",
     r"\bice cream\b",
     r"\bice cream\b"),
    ("milk", "milk",
     r"\bmilk\b(?!\s+ice)",
     r"\bmilk\b"),
    ("coconut cream", "coconut cream",
     r"\bcoconut cream\b|\bcream of coconut\b",
     r"\bcoconut cream\b|\bcream of coconut\b"),
    ("cream", "cream",
     r"(?<!ice )(?<!irish )(?<!coconut )\bcream\b(?!\s+of coconut)",
     r"(?<!ice )(?<!irish )(?<!coconut )\bcream\b(?!\s+of coconut)"),
    ("butter", "butter",
     r"\bbutter\b",
     r"\bbutter\b"),
    ("brown sugar", "brown sugar",
     r"\bbrown sugar\b",
     r"\bbrown sugar\b"),
    ("sugar", "sugar",
     r"(?<!brown )\bsugar\b",
     r"(?<!brown )\bsugar\b"),
    ("vanilla", "vanilla",
     r"\bvanilla\b(?!\s+vodka)",
     r"\bvanilla\b(?!\s+vodka)"),
    ("cinnamon", "cinnamon",
     r"\bcinnamon\b",
     r"\bcinnamon\b"),
    ("cloves", "cloves",
     r"\bcloves?\b",
     r"\bcloves?\b"),
    ("nutmeg", "nutmeg",
     r"\bnutmeg\b",
     r"\bnutmeg\b"),
    ("allspice", "allspice",
     r"\ballspice\b",
     r"\ballspice\b"),
    ("star anise", "star anise",
     r"\bstar anise\b",
     r"\bstar anise\b"),
    ("salt", "salt",
     r"\bsalt\b",
     r"\bsalt\b"),
    ("red wine", "red wine",
     r"\bwine\b(?! vinegar)",
     r"\bwine\b|\bred wine\b"),
    ("brandy", "brandy",
     r"\b(?:brandy|cognac)\b",
     r"\b(?:brandy|cognac)\b"),
    ("gin", "gin",
     r"\bgin\b",
     r"\bgin\b"),
    ("vodka", "vodka",
     r"\bvodka\b",
     r"\bvodka\b"),
    ("rum", "rum",
     r"\brum\b",
     r"\brum\b"),
    ("tequila", "tequila",
     r"\btequila\b",
     r"\btequila\b"),
    ("mezcal", "mezcal",
     r"\bmezcal\b",
     r"\bmezcal\b"),
    # Whiskey styles are distinct: a generic "whiskey" on the bar does
    # not cover a bourbon/rye/scotch line, and vice versa. A bar item
    # naming several styles ("Whiskey (Irish, Canadian, single malt)")
    # covers each style it names.
    ("bourbon", "bourbon",
     r"\bbourbon\b",
     r"\bbourbon\b"),
    ("rye", "rye whiskey",
     r"\brye\b",
     r"\brye\b"),
    ("scotch", "scotch",
     r"\bscotch\b|\bsingle malt\b",
     r"\bscotch\b|\bsingle malt\b"),
    ("irish whiskey", "Irish whiskey",
     r"\birish whiskey\b|\birish whisky\b",
     r"\birish\b(?!\s+cream)"),
    ("canadian whiskey", "Canadian whiskey",
     r"\bcanadian whiskey\b|\bcanadian whisky\b",
     r"\bcanadian\b"),
    ("whiskey", "whiskey",
     r"\bwhiskey\b|\bwhisky\b",
     r"\bwhiskey\b|\bwhisky\b"),
    ("aperol", "Aperol",
     r"\baperol\b",
     r"\baperol\b"),
    ("campari", "Campari",
     r"\bcampari\b",
     r"\bcampari\b"),
    # Sweet and dry vermouth are distinct, and an unspecified bar
    # "vermouth" counts as neither — name the bottle ("dry
    # vermouth") or it only covers an unspecified line. Any
    # vermouth covers an unspecified line.
    ("sweet vermouth", "sweet vermouth",
     r"\b(?:sweet|semi-sweet|rosso|red) vermouth\b",
     r"\b(?:sweet|semi-sweet|rosso|red) vermouth\b"),
    ("dry vermouth", "dry vermouth",
     r"\bdry vermouth\b",
     r"\bdry vermouth\b"),
    ("vermouth", "vermouth",
     r"\bvermouth\b",
     r"\bvermouth\b"),
    ("maraschino", "maraschino liqueur",
     r"\bmaraschino\b",
     r"\bmaraschino\b"),
    ("creme de violette", "crème de violette",
     r"\bviolette\b",
     r"\bviolette\b"),
    ("creme de mure", "crème de mûre",
     r"\bcreme de mure\b|\bblackberry liqueur\b",
     r"\bmure\b|\bblackberry liqueur\b"),
    ("chartreuse", "Chartreuse",
     r"\bchartreuse\b",
     r"\bchartreuse\b"),
    ("cointreau", "Cointreau",
     r"\bcointreau\b",
     r"\bcointreau\b|\btriple sec\b"),
    ("triple sec", "triple sec",
     r"\btriple sec\b",
     r"\btriple sec\b|\bcointreau\b"),
    ("chambord", "Chambord",
     r"\bchambord\b",
     r"\bchambord\b"),
    ("baileys", "Baileys or Irish cream",
     r"\bbaileys\b|\birish cream\b",
     r"\bbaileys\b|\birish cream\b"),
    ("amaro", "amaro",
     r"\bamaro\b|\bnonino\b",
     r"\bamaro\b|\bnonino\b"),
    ("lillet", "Lillet",
     r"\blillet\b",
     r"\blillet\b"),
    ("absinthe", "absinthe",
     r"\babsinthe\b",
     r"\babsinthe\b"),
    ("peychaud", "Peychaud's bitters",
     r"\bpeychaud'?s?\b",
     r"\bpeychaud"),
    ("angostura bitters", "Angostura bitters",
     r"\bangostura\b",
     r"\bangostura\b"),
    ("bitters", "bitters",
     r"\bbitters\b",
     r"\bbitters\b"),
    ("grenadine", "grenadine",
     r"\bgrenadine\b",
     r"\bgrenadine\b"),
    ("southern comfort", "Southern Comfort",
     r"\bsouthern comfort\b",
     r"\bsouthern comfort\b"),
    ("goldschlager", "Goldschläger",
     r"\bgoldschlager\b",
     r"\bgoldschlager\b"),
    ("marsala", "Marsala",
     r"\bmarsala\b",
     r"\bmarsala\b"),
    ("menthe", "crème de menthe",
     r"\bmenthe\b",
     r"\bmenthe\b"),
]

# When a line matches both a specific requirement and the generic
# one it belongs to ("rye whiskey", "sweet vermouth", "tonic water",
# "orange bitters"), only the specific one counts — otherwise the
# generic key would make the line an either/or it is not.
_BAR_SUPPRESSES = {
    "whiskey": {"bourbon", "rye", "scotch", "irish whiskey",
                "canadian whiskey"},
    "vermouth": {"sweet vermouth", "dry vermouth"},
    "water": {"tonic water", "club soda"},
    "bitters": {"orange bitters", "peychaud", "angostura bitters"},
    "cream": {"coconut cream"},
    "red wine": {"marsala"},
}

BAR_CANONICAL_RX = [
    (key, label, re.compile(ing_rx), re.compile(bar_rx))
    for key, label, ing_rx, bar_rx in BAR_CANONICAL
]

_BAR_SKIP_LINE = re.compile(
    r"^\s*ice\b|\bgarnish\b|\bfor the rim\b|\bfor serving\b"
    r"|\bto serve\b|\boptional\b"
)


def bar_norm(text):
    """Lowercase, accent-free key for a bar item name."""
    t = _norm_text(text or "")
    t = re.sub(r"[^a-z0-9' ]+", " ", t)
    return re.sub(r"\s+", " ", t).strip(" '")


def list_bar_items(conn):
    rows = conn.execute(
        "SELECT id, name, norm FROM bar_items ORDER BY name COLLATE NOCASE"
    ).fetchall()
    return [dict(r) for r in rows]


def add_bar_item(conn, name):
    clean = re.sub(r"\s+", " ", name or "").strip()
    norm = bar_norm(clean)
    if not clean or not norm or len(clean) > 80:
        return False
    cur = conn.execute(
        "INSERT OR IGNORE INTO bar_items (name, norm) VALUES (?, ?)",
        (clean, norm),
    )
    conn.commit()
    return cur.rowcount > 0


def add_bar_items(conn, text):
    """Add every item in a pasted list: one per line, commas split too."""
    added = 0
    for line in (text or "").splitlines():
        for piece in line.split(","):
            name = _clean_list_line(piece)
            if name and add_bar_item(conn, name):
                added += 1
    return added


def delete_bar_item(conn, item_id):
    try:
        item_id = int(item_id)
    except (TypeError, ValueError):
        return False
    cur = conn.execute("DELETE FROM bar_items WHERE id = ?", (item_id,))
    conn.commit()
    return cur.rowcount > 0


def bar_line_requirements(text):
    """Map one ingredient line to a requirement, or None if skipped.

    Returns (label, keys, fallback). `keys` are BAR_CANONICAL keys
    (more than one when the line gives alternatives like "lemon or
    lime juice"); empty for an ingredient with no table match, where
    `fallback` is the normalized phrase for a literal match.
    """
    low = _norm_text(text or "")
    if _BAR_SKIP_LINE.search(low):
        return None
    keys, labels = [], []
    for key, label, ing_rx, _bar_rx in BAR_CANONICAL_RX:
        if key not in keys and ing_rx.search(low):
            keys.append(key)
            labels.append(label)
    kept = [
        (key, label) for key, label in zip(keys, labels)
        if not (_BAR_SUPPRESSES.get(key, set()) & set(keys))
    ]
    if kept:
        return (" or ".join(label for _key, label in kept),
                [key for key, _label in kept], None)
    m = parse_measure(text)
    rest = m["rest"] if m else text
    rest = re.sub(r"\([^)]*\)", "", rest or "")
    rest = re.sub(r"\s+", " ", rest).strip(" ,.-")
    if not rest or not bar_norm(rest):
        return None
    return rest, [], bar_norm(rest)


def bar_drink_views(conn):
    """Sort drink recipes into make-now / need-1 / need-2 / need-3+.

    Returns (items, views). A view entry is {"slug", "title",
    "missing": [labels of ingredients not on the bar]}.
    """
    items = list_bar_items(conn)
    norms = [it["norm"] for it in items]
    covered = {
        key
        for key, _label, _ing_rx, bar_rx in BAR_CANONICAL_RX
        if any(bar_rx.search(n) for n in norms)
    }
    views = {"make_now": [], "need_1": [], "need_2": [], "need_3": []}
    for row in list_recipes(conn, tag="drink"):
        recipe = get_recipe(conn, row["slug"])
        missing, seen = [], set()
        for ing in recipe["ingredients"]:
            req = bar_line_requirements(ing["text"])
            if req is None:
                continue
            label, keys, fallback = req
            if keys:
                ident = ("keys", tuple(keys))
                matched = any(k in covered for k in keys)
            else:
                ident = ("text", fallback)
                # Containment either way, so a qualified bar item
                # ("red grenadine") covers the plain ingredient
                # ("grenadine") and a plain item covers a qualified
                # ingredient line.
                matched = any(
                    re.search(r"(?<!\w)" + re.escape(n) + r"(?!\w)", fallback)
                    or re.search(
                        r"(?<!\w)" + re.escape(fallback) + r"(?!\w)", n)
                    for n in norms
                )
            if not matched and ident not in seen:
                seen.add(ident)
                missing.append(label)
        entry = {"slug": recipe["slug"], "title": recipe["title"],
                 "missing": missing}
        n = len(missing)
        if n == 0:
            views["make_now"].append(entry)
        elif n == 1:
            views["need_1"].append(entry)
        elif n == 2:
            views["need_2"].append(entry)
        else:
            views["need_3"].append(entry)
    return items, views


def bar_page_html(items, views):
    parts = [
        "<h2>Add an item</h2>"
        "<form class='search' method='post' action='/bar/add'>"
        "<input type='text' name='item' maxlength='80'"
        " placeholder='e.g. gin, Aperol, limes'>"
        "<button type='submit'>Add</button></form>",
        "<h2>Add a list</h2>"
        "<form method='post' action='/bar/add'>"
        "<label for='bar-items-text'>One item per line (commas also work)</label>"
        "<textarea id='bar-items-text' name='items'"
        " placeholder='gin&#10;vodka&#10;...'></textarea>"
        "<p><button type='submit'>Add list</button></p></form>",
    ]
    if items:
        chips = "".join(
            "<span class='bar-item'>" + html.escape(it["name"])
            + "<form method='post' style='display:inline' action='/bar/remove'>"
            + f"<input type='hidden' name='id' value='{it['id']}'>"
            + "<button type='submit' class='bar-x' title='Remove'"
            + " aria-label='Remove "
            + html.escape(it["name"], quote=True) + "'>×</button></form></span>"
            for it in items
        )
        rows = []
        for it in items:
            labels = []
            for _key, label, _ing_rx, bar_rx in BAR_CANONICAL_RX:
                if bar_rx.search(it["norm"]) and label not in labels:
                    labels.append(label)
            used = (
                ", ".join(labels) if labels
                else f"ingredient lines that mention “{it['name']}”"
            )
            rows.append(
                f"<tr><td>{html.escape(it['name'])}</td>"
                f"<td>{html.escape(used)}</td></tr>"
            )
        parts.append(
            f"<h2>My bar ({len(items)})</h2>"
            f"<div class='bar-items'>{chips}</div>"
            "<details><summary>How bar items match ingredients</summary>"
            "<p class='meta'>Matching uses keywords and aliases, and skips"
            " ice, garnish, rim, “for serving” and optional lines. If a"
            " match looks wrong, rename the item (for example “limes” or"
            " “sweet vermouth”).</p>"
            "<table class='bar-map'><tr><th>Bar item</th>"
            "<th>Counts as</th></tr>" + "".join(rows) + "</table></details>"
        )
    else:
        parts.append(
            "<p class='meta'>Your bar is empty. Add items above — single"
            " items or a whole list — to see which drinks you can make now.</p>"
        )
    for key, heading in (
        ("make_now", "Can make now"),
        ("need_1", "Need 1"),
        ("need_2", "Need 2"),
        ("need_3", "Need 3+"),
    ):
        entries = views[key]
        cards = "".join(
            f"<div class='card'><h2><a href='/recipes/{html.escape(e['slug'])}'>"
            f"{html.escape(e['title'])}</a></h2>"
            + (
                f"<p class='meta'>Missing: "
                f"{html.escape(', '.join(e['missing']))}</p>"
                if e["missing"] else ""
            )
            + "</div>"
            for e in entries
        )
        parts.append(
            f"<h2>{heading} ({len(entries)})</h2>"
            + (cards if cards else "<p class='meta'>No drinks here.</p>")
        )
    return "".join(parts)


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):  # keep stdout clean
        pass

    def send_html(self, body, status=200):
        self.send_response(status)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def send_json(self, obj, status=200):
        body = json.dumps(obj, indent=2).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        parsed = urlparse(self.path)
        path = parsed.path.rstrip("/") or "/"
        query = parse_qs(parsed.query)
        q = (query.get("q", [""])[0] or "").strip()
        conn = connect()
        try:
            if path == "/health":
                self.send_json({"status": "ok"})
            elif path == "/add":
                self.send_html(page("Add recipe", import_box_html() + add_form()))
            elif path == "/bar":
                items, views = bar_drink_views(conn)
                self.send_html(page("My bar", bar_page_html(items, views)))
            elif path.startswith("/import/status/"):
                job_id = path[len("/import/status/"):]
                with IMPORT_JOBS_LOCK:
                    job = IMPORT_JOBS.get(job_id)
                if job is None:
                    self.send_json({"error": "unknown import"}, 404)
                elif job["status"] == "running":
                    self.send_json({"status": "running", "step": job["step"]})
                elif job["status"] == "error":
                    self.send_json({"status": "error", "error": job["error"]})
                else:
                    self.send_json({"status": "done", "recipe": job["recipe"],
                                    "note": job["note"]})
            elif path == "/import":
                url = (query.get("url", [""])[0] or "").strip()
                if not url:
                    self.send_html(
                        page(
                            "Add recipe",
                            import_box_html()
                            + add_form(error="Paste a URL first."),
                        )
                    )
                else:
                    job_id = start_import_job(url)
                    self.send_html(
                        page(
                            "Add recipe",
                            import_box_html()
                            + import_progress_html(job_id),
                        )
                    )
            elif path == "/":
                tag = (query.get("tag", [""])[0] or "").strip()
                favorite_only = (
                    (query.get("favorite", [""])[0] or "").strip().lower()
                    in ("1", "true", "yes")
                )
                recipes = list_recipes(
                    conn, q or None, tag or None, favorite=favorite_only)
                search = (
                    f"<form class='search' method='get' action='/'>"
                    f"<input type='search' name='q' placeholder='Search recipes…'"
                    f" value='{html.escape(q, quote=True)}'>"
                    "<button type='submit'>Search</button></form>"
                )
                if q:
                    search += (
                        f"<p>Results for “{html.escape(q)}” — "
                        f"<a href='/'>clear search</a></p>"
                    )
                # Tag bar: every tag in use, as a filter link.
                all_tags = []
                for r in list_recipes(conn):
                    for t in r["tags"]:
                        if t not in all_tags:
                            all_tags.append(t)
                links = " ".join(
                    f"<a href='/?tag={quote(t)}'>{html.escape(t)}</a>"
                    for t in sorted(all_tags, key=str.lower)
                )
                search += (
                    "<p><a href='/?favorite=1'>"
                    "<span class='fav'>★</span> Favorites</a>"
                    + (f" · Tags: {links}" if links else "")
                    + "</p>"
                )
                if tag:
                    search += (
                        f"<p>Showing “{html.escape(tag)}” — "
                        f"<a href='/'>clear filter</a></p>"
                    )
                if favorite_only:
                    search += (
                        "<p>Showing <span class='fav'>★</span> favorites — "
                        "<a href='/'>clear filter</a></p>"
                    )
                deleted = (query.get("deleted", [""])[0] or "").strip()
                if deleted:
                    search += f"<p>Deleted “{html.escape(deleted)}”.</p>"
                # Starring from a card returns to this same list view.
                list_params = []
                if q:
                    list_params.append(f"q={quote(q)}")
                if tag:
                    list_params.append(f"tag={quote(tag)}")
                if favorite_only:
                    list_params.append("favorite=1")
                list_next = "/" + (
                    "?" + "&".join(list_params) if list_params else "")
                cards = "".join(
                    f"<div class='card'><h2>"
                    f"{'<span class=\"fav\">★</span> ' if r.get('favorite') else ''}"
                    f"<a href='/recipes/{html.escape(r['slug'])}'>"
                    f"{html.escape(r['title'])}</a></h2>"
                    f"<p class='meta'>{html.escape(r['total_time'] or '')}"
                    f" · serves {r['serves']}"
                    f"{' · ✓ Tried' if r.get('tried') else ''}"
                    + (
                        " · " + " ".join(
                            f"<a href='/?tag={quote(t)}'>{html.escape(t)}</a>"
                            for t in r["tags"]
                        )
                        if r["tags"]
                        else ""
                    )
                    + " · " + favorite_button_html(
                        r["slug"], r.get("favorite"), list_next)
                    + f" · <a href='/recipes/{html.escape(r['slug'])}/delete'>Delete</a>"
                    "</p></div>"
                    for r in recipes
                )
                self.send_html(
                    page(
                        "Recipes",
                        search + (cards if cards else "<p>No recipes found.</p>"),
                    )
                )
            elif path == "/api/recipes":
                recipes = [
                    get_recipe(conn, r["slug"])
                    for r in list_recipes(conn, q or None)
                ]
                self.send_json(recipes)
            elif path.startswith("/api/recipes/"):
                recipe = get_recipe(conn, unquote(path[len("/api/recipes/"):]))
                if recipe is None:
                    self.send_json({"error": "not found"}, 404)
                else:
                    self.send_json(recipe)
            elif path.startswith("/recipes/") and path.endswith("/edit"):
                slug = unquote(path[len("/recipes/"):-len("/edit")].strip("/"))
                recipe = get_recipe(conn, slug)
                if recipe is None:
                    self.send_html(page("Not found", "<p>No such recipe.</p>"), 404)
                else:
                    self.send_html(
                        page(
                            f"Edit {recipe['title']}",
                            add_form(
                                recipe_form_values(recipe),
                                action=f"/recipes/{html.escape(slug, quote=True)}/edit",
                                submit_label="Save changes",
                                slug_readonly=True,
                            ),
                        )
                    )
            elif path.startswith("/recipes/") and path.endswith("/delete"):
                slug = unquote(path[len("/recipes/"):-len("/delete")].strip("/"))
                recipe = get_recipe(conn, slug)
                if recipe is None:
                    self.send_html(page("Not found", "<p>No such recipe.</p>"), 404)
                else:
                    body = (
                        f"<p>Delete <strong>{html.escape(recipe['title'])}</strong>?"
                        " This removes the recipe, its ingredients and its"
                        " steps permanently. A recipe from the seed file"
                        " will not come back on restart.</p>"
                        f"<form method='post' action='/recipes/"
                        f"{html.escape(slug, quote=True)}/delete'>"
                        "<button type='submit'>Delete this recipe</button></form>"
                        f"<p><a href='/recipes/{html.escape(slug, quote=True)}'>"
                        "Cancel</a></p>"
                    )
                    self.send_html(page("Delete recipe", body))
            elif path.startswith("/recipes/"):
                recipe = get_recipe(conn, unquote(path[len("/recipes/"):]))
                if recipe is None:
                    self.send_html(page("Not found", "<p>No such recipe.</p>"), 404)
                else:
                    # Ingredients grouped by part (dough / bath / toppings…),
                    # each line convertible when it starts with a measurement.
                    ing_groups = []
                    for i in recipe["ingredients"]:
                        part = i.get("part", "")
                        if not ing_groups or ing_groups[-1][0] != part:
                            ing_groups.append((part, []))
                        ing_groups[-1][1].append(i["text"])
                    ingredients = "".join(
                        (f"<h3>{html.escape(part)}</h3>" if part else "")
                        + "<ul class='ingredients'>"
                        + "".join(ingredient_li(t) for t in texts)
                        + "</ul>"
                        for part, texts in ing_groups
                    )
                    steps = "".join(
                        f"<li>{html.escape(s)}</li>" for s in recipe["steps"]
                    )
                    chips = "".join(
                        f"<span class='chip'>{html.escape(v)}</span>"
                        for v in [
                            f"Prep {recipe['prep_time']}" if recipe["prep_time"] else "",
                            f"Cook {recipe['cook_time']}" if recipe["cook_time"] else "",
                            f"Total {recipe['total_time']}" if recipe["total_time"] else "",
                            f"Serves {recipe['serves']}" if recipe["serves"] else "",
                            f"Oven {recipe['oven_temperature']}" if recipe["oven_temperature"] else "",
                            f"Pan {recipe['pan']}" if recipe["pan"] else "",
                            f"Done at {recipe['done_temperature']}" if recipe["done_temperature"] else "",
                            "✓ Tried" if recipe.get("tried") else "",
                            "★ Favorite" if recipe.get("favorite") else "",
                        ]
                        if v
                    )
                    storage = (
                        f"<h2>Storage</h2><p>{html.escape(recipe['storage'])}</p>"
                        if recipe["storage"]
                        else ""
                    )
                    source = (
                        f"<p>Source: <a href='{html.escape(recipe['source'], quote=True)}'>"
                        f"{html.escape(recipe['source'])}</a></p>"
                        if recipe["source"]
                        else ""
                    )
                    # Board of draggable, resizable section cards
                    # (issue #1, darkBoard-style nodes).
                    details = storage + source
                    tag_links = (
                        "<p>Tags: " + " ".join(
                            f"<a href='/?tag={quote(t)}'>{html.escape(t)}</a>"
                            for t in recipe.get("tags") or []
                        ) + "</p>"
                        if recipe.get("tags")
                        else ""
                    )
                    details_node = (
                        "<div class='node' data-card='details'>"
                        "<div class='node-head'><span class='grip'>⠿</span>"
                        "Details</div>"
                        f"<div class='node-body'>{details}</div>"
                        "<div class='resize-handle'></div></div>"
                        if details
                        else ""
                    )
                    body = (
                        "<div class='board-tools'>"
                        "<button type='button' id='layout-reset'"
                        " class='theme-toggle'>Reset layout</button></div>"
                        f"<div class='board' id='board' data-slug='"
                        f"{html.escape(recipe['slug'], quote=True)}'>"
                        "<div class='node' data-card='recipe'>"
                        "<div class='node-head'><span class='grip'>⠿</span>"
                        "Recipe</div>"
                        f"<div class='node-body'><p>"
                        f"{html.escape(recipe['description'])}</p>"
                        f"<p>{chips}</p>{tag_links}</div>"
                        "<div class='resize-handle'></div></div>"
                        "<div class='node' data-card='ingredients'>"
                        "<div class='node-head'><span class='grip'>⠿</span>"
                        "Ingredients"
                        "<button type='button' id='units-metric'"
                        " class='theme-toggle' data-mode='us'>"
                        "Show metric</button></div>"
                        f"<div class='node-body'>{ingredients}"
                        "<p class='meta'>Tap a measurement to convert it,"
                        " or hover for all equivalents.</p></div>"
                        "<div class='resize-handle'></div></div>"
                        "<div class='node' data-card='steps'>"
                        "<div class='node-head'><span class='grip'>⠿</span>"
                        "Steps</div>"
                        f"<div class='node-body'><ol>{steps}</ol></div>"
                        "<div class='resize-handle'></div></div>"
                        f"{details_node}"
                        "</div>"
                        f"<p><a href='/'>← All recipes</a> · "
                        f"<a href='/recipes/{html.escape(recipe['slug'], quote=True)}"
                        "/edit'>Edit this recipe</a> · "
                        f"<a href='/recipes/{html.escape(recipe['slug'], quote=True)}"
                        "/delete'>Delete this recipe</a> · "
                        "<form method='post' style='display:inline' action='/recipes/"
                        f"{html.escape(recipe['slug'], quote=True)}/tried'>"
                        "<button type='submit' class='theme-toggle'>"
                        f"{'✓ Tried — unmark' if recipe.get('tried') else 'Mark as tried'}"
                        "</button></form> · "
                        + favorite_button_html(
                            recipe["slug"], recipe.get("favorite"),
                            f"/recipes/{recipe['slug']}")
                        + f" {'★ Favorite' if recipe.get('favorite') else 'Favorite'}"
                        "</p>"
                    )
                    self.send_html(page(recipe["title"], body))
            else:
                self.send_html(page("Not found", "<p>No such page.</p>"), 404)
        finally:
            conn.close()

    def do_POST(self):
        parsed = urlparse(self.path)
        path = parsed.path.rstrip("/") or "/"
        if path in ("/bar/add", "/bar/remove"):
            try:
                length = int(self.headers.get("Content-Length", 0))
            except ValueError:
                length = 0
            fields = {}
            if 0 < length <= 50_000:
                raw = self.rfile.read(length).decode("utf-8", "replace")
                fields = {k: v[0] for k, v in parse_qs(raw).items()}
            conn = connect()
            try:
                if path == "/bar/add":
                    if fields.get("items", "").strip():
                        add_bar_items(conn, fields["items"])
                    if fields.get("item", "").strip():
                        add_bar_item(conn, fields["item"])
                else:
                    delete_bar_item(conn, fields.get("id", ""))
            finally:
                conn.close()
            self.send_response(303)
            self.send_header("Location", "/bar")
            self.end_headers()
            return
        if path.startswith("/recipes/") and path.endswith("/delete"):
            slug = unquote(path[len("/recipes/"):-len("/delete")].strip("/"))
            conn = connect()
            try:
                ok = delete_recipe(conn, slug)
            finally:
                conn.close()
            if not ok:
                self.send_html(page("Not found", "<p>No such recipe.</p>"), 404)
                return
            self.send_response(303)
            self.send_header("Location", f"/?deleted={quote(slug)}")
            self.end_headers()
            return
        if path.startswith("/recipes/") and path.endswith("/tried"):
            slug = unquote(path[len("/recipes/"):-len("/tried")].strip("/"))
            conn = connect()
            try:
                new = toggle_tried(conn, slug)
            finally:
                conn.close()
            if new is None:
                self.send_html(page("Not found", "<p>No such recipe.</p>"), 404)
                return
            self.send_response(303)
            self.send_header("Location", f"/recipes/{slug}")
            self.end_headers()
            return
        if path.startswith("/recipes/") and path.endswith("/favorite"):
            slug = unquote(path[len("/recipes/"):-len("/favorite")].strip("/"))
            # The button says where to return to (list or recipe
            # page); only same-site paths are honoured, so the field
            # cannot be turned into an open redirect.
            next_path = f"/recipes/{slug}"
            try:
                length = int(self.headers.get("Content-Length", 0))
            except ValueError:
                length = 0
            if 0 < length <= 10_000:
                raw = self.rfile.read(length).decode("utf-8", "replace")
                candidate = parse_qs(raw).get("next", [""])[0]
                if (
                    candidate.startswith("/")
                    and not candidate.startswith("//")
                    and "\\" not in candidate
                    and all(ord(c) >= 32 for c in candidate)
                ):
                    next_path = candidate
            conn = connect()
            try:
                new = toggle_favorite(conn, slug)
            finally:
                conn.close()
            if new is None:
                self.send_html(page("Not found", "<p>No such recipe.</p>"), 404)
                return
            self.send_response(303)
            self.send_header("Location", next_path)
            self.end_headers()
            return
        # /add and /recipes/<slug>/edit share the form body and validation.
        edit_slug = None
        if path.startswith("/recipes/") and path.endswith("/edit"):
            edit_slug = unquote(path[len("/recipes/"):-len("/edit")].strip("/"))
        elif path != "/add":
            self.send_html(page("Not found", "<p>No such page.</p>"), 404)
            return
        try:
            length = int(self.headers.get("Content-Length", 0))
        except ValueError:
            length = 0
        if length <= 0 or length > 200_000:
            if edit_slug:
                conn = connect()
                try:
                    recipe = get_recipe(conn, edit_slug)
                finally:
                    conn.close()
                if recipe is None:
                    self.send_html(page("Not found", "<p>No such recipe.</p>"), 404)
                    return
                body = add_form(
                    recipe_form_values(recipe),
                    "Form was empty or too large.",
                    action=f"/recipes/{html.escape(edit_slug, quote=True)}/edit",
                    submit_label="Save changes",
                    slug_readonly=True,
                )
                title = f"Edit {recipe['title']}"
            else:
                body = add_form(error="Form was empty or too large.")
                title = "Add recipe"
            self.send_html(page(title, body), 400)
            return
        raw = self.rfile.read(length).decode("utf-8", "replace")
        fields = {k: v[0] for k, v in parse_qs(raw).items()}
        values, recipe, ingredients, steps, tried, error = parse_recipe_form(
            fields, slug=edit_slug
        )
        if error:
            if edit_slug:
                body = add_form(
                    values, error,
                    action=f"/recipes/{html.escape(edit_slug, quote=True)}/edit",
                    submit_label="Save changes",
                    slug_readonly=True,
                )
                title = "Edit recipe"
            else:
                body = add_form(values, error)
                title = "Add recipe"
            self.send_html(page(title, body), 400)
            return
        conn = connect()
        try:
            if edit_slug:
                ok = update_recipe(conn, edit_slug, recipe, ingredients, steps, tried)
                if not ok:
                    self.send_html(page("Not found", "<p>No such recipe.</p>"), 404)
                    return
            else:
                try:
                    insert_recipe(conn, recipe, ingredients, steps, tried=tried)
                except sqlite3.IntegrityError:
                    self.send_html(
                        page(
                            "Add recipe",
                            add_form(
                                values,
                                f"A recipe with slug “{recipe['slug']}” already exists — pick a different slug.",
                            ),
                        ),
                        400,
                    )
                    return
        finally:
            conn.close()
        self.send_response(303)
        self.send_header("Location", f"/recipes/{recipe['slug']}")
        self.end_headers()


def main():
    seeded = init_db()
    print(f"recipeDB: {DB_PATH} (seeded {seeded} new recipe(s) from seed)", flush=True)
    server = ThreadingHTTPServer(("0.0.0.0", PORT), Handler)
    print(f"recipeDB: listening on http://localhost:{PORT}", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    sys.exit(main())
