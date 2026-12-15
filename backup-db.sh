#!/bin/bash
# Nightly backup of the live recipe database to GitHub.
# Takes a consistent SQLite snapshot from the running container, copies it
# into the repo as data/recipes.db, and commits+pushed only when it changed.
set -euo pipefail

REPO=/home/phishy/recipedb
cd "$REPO"

CONTAINER=$(docker compose -f "$REPO/docker-compose.yml" ps -q recipedb)
if [ -z "$CONTAINER" ]; then
  echo "$(date -Is) ERROR: recipedb container is not running"
  exit 1
fi

# Bring the repo up to date with origin (handles code pushes made elsewhere).
git fetch -q origin main
if ! git pull --ff-only -q origin main 2>/dev/null; then
  echo "$(date -Is) local branch diverged from origin/main; rebasing local backup commits"
  git pull --rebase -q origin main
fi

# 1. Consistent snapshot from the live db inside the container.
rm -f "$REPO/data/recipes.db.new"
docker exec "$CONTAINER" python3 -c "import sqlite3; s=sqlite3.connect('/data/recipes.db'); d=sqlite3.connect('/tmp/recipes.backup.db'); s.backup(d); d.close(); s.close()"
docker cp -q "$CONTAINER:/tmp/recipes.backup.db" "$REPO/data/recipes.db.new"
docker exec "$CONTAINER" rm -f /tmp/recipes.backup.db

# 2. Check the snapshot, then replace the repo copy.
python3 -c "import sqlite3,sys; c=sqlite3.connect('$REPO/data/recipes.db.new'); r=c.execute('pragma integrity_check').fetchone()[0]; sys.exit(0 if r=='ok' else 'integrity check failed: '+r)"
mv "$REPO/data/recipes.db.new" "$REPO/data/recipes.db"

# 3. Commit and push only when the database changed (or a push is pending).
git add data/recipes.db
if ! git diff --cached --quiet -- data/recipes.db; then
  git commit -q -m "Update recipe database backup ($(date -u +%Y-%m-%dT%H:%M:%SZ))"
fi

AHEAD=$(git rev-list --count origin/main..main)
if [ "$AHEAD" -gt 0 ]; then
  if git push -q origin main; then
    echo "$(date -Is) pushed $(git rev-parse --short HEAD)"
  else
    echo "$(date -Is) ERROR: push failed ($AHEAD commit(s) waiting)"
    exit 1
  fi
else
  echo "$(date -Is) no database changes"
fi
