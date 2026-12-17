#!/bin/bash
# sync_all.sh — the one command that syncs BOTH pages, commits every changed
# file (code included), and pushes to GitHub.
#
#   ./sync_all.sh
#
# What it does, in order, from the repo root:
#   1. posts.html — scripts/lore/yt_posts_lore_scripts/sync_posts.py
#      (fetch new posts/images only, read only images with no reading yet,
#       rebuild days.json + posts.html). `--max-cost` caps the paid vision
#       pass for the whole run (default $0.50; --max-cost 0 skips it).
#   2. kissingface.html — scripts/lore/music_lore_scripts/sync_music.py --skip-links
#      (rebuild the music page from the stored data; no network lookups)
#   3. Everything else that changed — CODE and notes (scripts/*.py, *.sh,
#      *.md, ...) — committed as "Code: sync", so a fix never sits on the Mac
#      un-pushed again.
#   4. One push to origin main (with three retries), only if there is anything
#      to push. If nothing changed at all it stops without committing.
#
# Flags:
#   --no-posts     skip the posts pipeline
#   --music        also look up NEW song links (sync_music.py without --skip-links)
#   --max-cost N   vision-model ceiling for the posts OCR pass (default 0.50)
#   --no-push      commit but don't push
#   --dry-run      say what would change; change nothing
#   --no-open      do not open the two pages at the end
#
# Sets (options, not flags):
#   SKIP_PUSH=1    same as --no-push
#   SYNC_LOCKED=1  internal — set while holding the lock
#   NO_OCR=1       same as --max-cost 0 for the posts pass
#
# Safe to run any time, and safe to run again: every step is resumable, a run
# with nothing new commits nothing, and two runs at once are prevented by a
# lock — the second one says so and exits cleanly.
set -uo pipefail

HERE="$(cd "$(dirname "$0")" && pwd)"
cd "$HERE" || exit 1
export PATH="/usr/local/bin:/opt/homebrew/bin:/usr/bin:/bin:$PATH"
export GIT_TERMINAL_PROMPT=0

# The interpreter this repo already uses.
if [ -x venv/bin/python ]; then
    PY="$HERE/venv/bin/python"
elif command -v python3 >/dev/null 2>&1; then
    PY="python3"
else
    echo "no python found — create venv first: python3 -m venv venv" >&2
    exit 1
fi

# --------------------------------------------------------------------------- #
# args — parsed AFTER the lock re-exec below, so the flags survive it
# --------------------------------------------------------------------------- #
DO_POSTS=1
MUSIC_LOOKUP=0        # 0 = --skip-links (fast, default), 1 = also look up links
MAX_COST=0.50
DO_PUSH=1
DRY_RUN=0
DO_OPEN=1

# --------------------------------------------------------------------------- #
# one run at a time — a second run says so and exits cleanly (not an error)
# --------------------------------------------------------------------------- #
if [ "${SYNC_LOCKED:-0}" != "1" ]; then
    exec "$PY" -c '
import fcntl, os, sys
lock = open(".daily_sync.lock", "a+")
try:
    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
except BlockingIOError:
    print("another sync is already running — skipping this run.")
    sys.exit(0)
os.environ["SYNC_LOCKED"] = "1"
os.set_inheritable(lock.fileno(), True)
os.execv("/bin/bash", ["/bin/bash", sys.argv[1], *sys.argv[2:]])
' "$0" "$@"
fi

while [ $# -gt 0 ]; do
    case "$1" in
        --no-posts) DO_POSTS=0 ;;
        --music)    MUSIC_LOOKUP=1 ;;
        --max-cost) MAX_COST="$2"; shift ;;
        --no-push)  DO_PUSH=0 ;;
        --dry-run)  DRY_RUN=1 ;;
        --no-open)  DO_OPEN=0 ;;
        -h|--help)  sed -n '2,40p' "$0"; exit 0 ;;
        *) echo "unknown argument: $1 (try --help)" >&2; exit 2 ;;
    esac
    shift
done
[ "${SKIP_PUSH:-0}" = "1" ] && DO_PUSH=0
if [ "${NO_OCR:-0}" = "1" ]; then MAX_COST=0; fi

echo "===== sync_all started: $(date) ====="

if [ "$(git branch --show-current)" != "main" ]; then
    echo "ERROR: not on main — switch back to main first." >&2
    exit 1
fi

# Get whatever GitHub has that this Mac doesn't, so a push can never be a
# non-fast-forward. Nothing local is deleted by --ff-only; if it fails we stop
# before changing anything.
if [ "${ELSA_SYNC_NO_PULL:-0}" != "1" ]; then
    if ! git pull --ff-only origin main; then
        echo "ERROR: could not update from GitHub (local commits diverged?)." >&2
        echo "Fix it by hand: git fetch origin && git status" >&2
        exit 1
    fi
fi

# caffeinate keeps the Mac awake so a long OCR run is not cut off.
NO_SLEEP=""
if command -v caffeinate >/dev/null 2>&1; then
    NO_SLEEP="caffeinate -dimsu"
fi

# Track whether we created any commit, so the push only happens if needed.
START_HEAD="$(git rev-parse HEAD)"
CHANGED=0

# --------------------------------------------------------------------------- #
# 1. posts.html
# --------------------------------------------------------------------------- #
if [ "$DO_POSTS" = "1" ]; then
    echo "--- 1/4 posts.html ---"
    POSTS_ARGS=("--max-cost" "$MAX_COST")
    [ "$DRY_RUN" = "1" ] && POSTS_ARGS+=("--dry-run")
    if $NO_SLEEP "$PY" scripts/lore/yt_posts_lore_scripts/sync_posts.py \
            "${POSTS_ARGS[@]}"; then
        if [ "$DRY_RUN" = "0" ] && ! git diff --quiet HEAD -- posts.html; then
            git add -- posts.html
            git commit -q -m "Posts: sync" -- posts.html \
                && { echo "→ committed posts.html"; CHANGED=1; }
        fi
    else
        echo "ERROR: posts sync failed — stopping here (nothing else was touched)." >&2
        exit 1
    fi
else
    echo "--- 1/4 posts.html — skipped (--no-posts) ---"
fi

# --------------------------------------------------------------------------- #
# 2. kissingface.html
# --------------------------------------------------------------------------- #
echo "--- 2/4 kissingface.html ---"
MUSIC_ARGS=()
[ "$MUSIC_LOOKUP" = "0" ] && MUSIC_ARGS+=("--skip-links")
[ "$DRY_RUN" = "1" ] && {
    echo "  (dry run) would run: sync_music.py ${MUSIC_ARGS[*]:-} --no-push"
} || if "$PY" scripts/lore/music_lore_scripts/sync_music.py \
        "${MUSIC_ARGS[@]}" --no-push; then
    MUSIC_FILES=(
        kissingface.html lore/songs.json lore/albums.json
        lore/music_links_enriched.json lore/yt_link_cache.json
        lore/releases_cache.json lore/release_dates.json
        lore/tracks_cache.json lore/release_cache.json
    )
    git add -- "${MUSIC_FILES[@]}" 2>/dev/null
    for f in "${MUSIC_FILES[@]}"; do [ -e "$f" ] && git add -- "$f"; done
    if ! git diff --cached --quiet; then
        # A regeneration timestamp alone is not a change.
        if [ -z "$(git diff --cached -U0 | grep -E '^[-+] ' \
                | grep -vE '^[-+]  "(generated_at|source_generated_at)"')" ]; then
            echo "  only timestamps changed — nothing to commit"
            git reset -q
        else
            git commit -q -m "Update music page" && { echo "→ committed music page"; CHANGED=1; }
        fi
    fi
else
    echo "ERROR: music sync failed — stopping here." >&2
    exit 1
fi

# --------------------------------------------------------------------------- #
# 3. everything else that changed — the code and notes
# --------------------------------------------------------------------------- #
# This is what makes a code change (FINAL_SYNC.py, sync_posts.py, a note, an
# edited homepage sentence) go up with the same command. It is deliberately
# LAST: the generated files above were staged by their own steps, so this one
# picks up what is left.
echo "--- 3/4 code and notes ---"
if [ "$DRY_RUN" = "1" ]; then
    # Show all the dirty (non-ignored) files this step would pick up; the pages
    # themselves commit in steps 1–2, so filter those two lines out.
    OTHERS=$(git status --short | grep -vE ' (posts\.html|kissingface\.html)$' || true)
    if [ -n "$OTHERS" ]; then
        echo "$OTHERS"
        echo "  (dry run) the lines above would be committed as 'Code: sync'"
    else
        echo "  (dry run) no other changes"
    fi
else
    # Stage everything tracked that changed plus every new file (the archive
    # and .env are gitignored, so they can never be picked up here).
    git add -u
    while IFS= read -r f; do
        [ -n "$f" ] && git add -- "$f"
    done < <(git ls-files --others --exclude-standard)
    # The homepage's random sleeve rotation is its OWN generated change
    # (index.html + lore/covers + home_cover.json), so it gets its own commit
    # instead of riding along inside "Code: sync".
    git diff --cached --name-only \
        | grep -E '^(index\.html|lore/covers/|lore/home_cover\.json)$' \
        | xargs git reset -q 2>/dev/null || true
    COVER_FILES=()
    for f in index.html lore/home_cover.json; do
        [ -n "$(git status --porcelain -uall -- "$f")" ] && COVER_FILES+=("$f")
    done
    while IFS= read -r f; do
        [ -n "$f" ] && COVER_FILES+=("$f")
    done < <(git ls-files --others --exclude-standard -- lore/covers/ 2>/dev/null)
    if [ ${#COVER_FILES[@]} -gt 0 ]; then
        git add -- "${COVER_FILES[@]}"
        if ! git diff --cached --quiet; then
            git commit -q -m "Homepage: rotate covers" && {
                echo "→ committed homepage covers"; CHANGED=1; }
        fi
    fi
    # Then the code and notes — a python fix, a shell script, a note.
    if ! git diff --cached --quiet; then
        git commit -q -m "Code: sync" && { echo "→ committed code changes"; CHANGED=1; }
    else
        echo "  no code or note changes"
    fi
fi

# --------------------------------------------------------------------------- #
# 4. push
# --------------------------------------------------------------------------- #
echo "--- 4/4 push ---"
if [ "$DRY_RUN" = "1" ]; then
    echo "  (dry run) nothing pushed"
elif [ "$DO_PUSH" = "0" ]; then
    echo "  not pushing (--no-push). To push: git push origin main"
elif [ "$(git rev-parse HEAD)" = "$START_HEAD" ] && \
     [ -z "$(git log origin/main..HEAD --oneline)" ]; then
    echo "  nothing new to push — already current"
else
    # Three tries, a little backoff: GitHub occasionally resets a connection.
    PUSHED=0
    for attempt in 1 2 3; do
        if git push origin main; then PUSHED=1; break; fi
        echo "  push attempt $attempt failed — retrying in $((attempt * 3))s"
        sleep $((attempt * 3))
    done
    if [ "$PUSHED" != "1" ]; then
        echo "WARNING: push failed 3 times." >&2
        echo "The commit IS on this Mac — finish with: git push origin main" >&2
        exit 1
    fi
    echo "✓ pushed to origin main"
fi

# --------------------------------------------------------------------------- #
# 5. open the pages (local, best effort — never fails the run)
# --------------------------------------------------------------------------- #
if [ "$DO_OPEN" = "1" ] && [ "$DRY_RUN" = "0" ] && [ "$DO_PUSH" = "1" ]; then
    command -v open >/dev/null 2>&1 && {
        open "https://elsatv.fun/posts.html" 2>/dev/null
        sleep 1
        open "https://elsatv.fun/kissingface.html" 2>/dev/null
    }
fi

echo "===== sync_all finished: $(date) ====="
