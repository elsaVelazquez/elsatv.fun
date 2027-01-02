# Daily publish

```sh
./publish.sh
```

That's the whole routine. It syncs, commits the three generated files, and
pushes. If nothing changed it stops without committing.

Run manually instead:

```sh
cd <project-folder>
source venv/bin/activate
# your prompt now starts with (venv)
python -V        # sanity check: should be 3.13
```

Then, for a hand-edited page such as `index.html`:

```sh
git status                       # what's modified
git diff index.html              # read your own changes
git add index.html
git commit -m "Homepage: describe your change here"
git push origin main
```

## If making changes to other pages besides kissingface

`main` takes direct pushes, so there is no pull request and nothing to
"merge" — the push is the update. Use a branch only when you *want* a diff to
review before it goes live:

```sh
git switch -c notes/instructions
git commit -am "Notes: my personal instructions"
git push -u origin notes/instructions
```

GitHub then offers "Compare & pull request" for that branch.

## When to use ./publish.sh instead

If your change is to the music page (`kissingface.html`) or the album/track
data — i.e. you edited `manual_links.json` and want the page regenerated —
then:

```sh
venv/bin/python scripts/lore/music_lore_scripts/sync_music.py --skip-links
```

Not `FINAL_SYNC.py` on its own. `FINAL_SYNC.py` only *reads* links out of
`lore/albums.json`; it never fetches them. A release first seen while it was
still *submitted* cached empty song links in `lore/tracks_cache.json`, and only
`build_albums.py` (which `sync_music.py` runs) re-asks ONCE for those. Run
`sync_music.py` with no flag to also look up new song links.

Always run script commands **from the repo root** (`~CODE/elsatvfun/elsatv.fun`),
not from inside `scripts/`. The scripts find `lore/`, `.env` and `kissingface.html`
relative to wherever you are standing.

## What a normal run does (about 20 seconds)

1. GET the ONCE release list — this is how new releases are found
2. Every link already in `lore/yt_link_cache.json` or `lore/manual_links.json`
   is reused. **No ONCE status lookups, no scraping for those.**
3. Every release date already in `lore/release_dates.json` is reused too — the
   release detail endpoint is only called for a release with no stored date.
4. Re-scraping is limited to what has no link yet: the channel's releases page is
   fetched only when a release has no YouTube link in ONCE, no manual link and
   is not already marked `checked_status`. What it returns is stored in
   `lore/releases_cache.json`, so a link found there is never looked for twice
   — if the scrape ever comes back with nothing, nothing is re-scraped.
5. Writes `kissingface.html`, `lore/songs.json`, `lore/yt_link_cache.json`,
   `lore/releases_cache.json`, `lore/release_dates.json`

Commit those two cache files along with the page (the music step does it for
both), or the next run starts over without them.

Releases already looked for and not found are marked `checked_status`, so they
are skipped until their ONCE status changes (e.g. they go live).

## When a new release says "Coming soon"

It means ONCE has no store link yet. If you can see it on YouTube:

```sh
venv/bin/python scripts/lore/music_lore_scripts/add_link.py "Album Name" "https://www.youtube.com/watch?v=XXX&list=OLAK5uy_..."

venv/bin/python scripts/lore/music_lore_scripts/add_link.py --missing   # what still needs one
venv/bin/python scripts/lore/music_lore_scripts/add_link.py --list      # what is pinned manually
```

Then commit the manual file too, or the link only exists on this machine:

```sh
git add lore/manual_links.json && git commit -m "Add link for Album Name"
```

## Things to remember

- `kissingface.html` is generated — never hand-edit it, a sync overwrites it.
- `.env` is gitignored and stays local. Never commit it, never paste its
  contents anywhere.
- `manual_links.json` wins over ONCE and the scrape, and is never overwritten.

## to add links manually

-while in main:

```sh
git add lore/manual_links.json
git commit -m "manual_links: Real Dream Is Real; honour typed playlists"
./publish.sh
```

## Updating https://elsatv.fun/posts.html

`./publish.sh` is for the **music page only** — it never touches `posts.html`.
The posts page has its own orchestrator, run from the repo root:

```sh
venv/bin/python scripts/lore/yt_posts_lore_scripts/sync_posts.py
```

That is the one command. It looks at what is already on disk and fetches only
what is missing — new post ids only, new images only, new dates and comments
only — then rebuilds `days.json` and `posts.html`. Nothing already collected is
re-downloaded. `--dry-run` reports what it would do and exits without writing.

**This script does not commit or push.** It has no git calls on purpose —
review the page first, then publish it yourself:

```sh
git add posts.html
git commit -m "Posts: sync"
git push origin main
```

### `git add posts.html` is the whole `git add`

Only `posts.html` (repo root) ships to GitHub. Everything else the pipeline
writes lives in `lore/YTelsaTVposts/`, which is **gitignored on purpose**
(1.7 GB of images plus the JSON that is regenerated from them).

So never run this:

```sh
git add posts.html lore/YTelsaTVposts/     # ✗ fails, folder is ignored
```

`git add` exits non-zero on the ignored path, and because the command is
chained with `&&`, the commit and push never run — the page looks "not
updated" while everything actually worked. Add `posts.html` alone.

The images are not in the repo at all: `posts.html` links them from YouTube's
CDN (`yt3.ggpht.com/...=s800`), so nothing large is stored on GitHub.

### What the sync prints

Seen on a real run that picked up one new post:

```sh

▸ 1/7 fetch posts not already in index.json
  $ scripts/lore/yt_posts_lore_scripts/archive_posts.py
→ https://www.youtube.com/@elsaTVfun/posts
  posts on first page: 10
  on disk already: 203 post(s)
  page 1: all known — stopping
  seen in feed: 20, new: 1
  [1/1] 10/10 images
  images downloaded this run: 9.4 MB

→ lore/YTelsaTVposts/index.json
→ lore/YTelsaTVposts/posts.md
  204 posts (1 new, 0 metadata updates), 1655 images
  ✓ archive_posts.py (7.1s)

new: 1 post(s), 10 image(s)
  + 4 hours ago                      10 img  Nov 15 2026 Vortex(0, 6, 0) in my SIM in these songs, I show

▸ 2/7 dates for 1 new post(s)
  $ scripts/lore/yt_posts_lore_scripts/post_dates.py --limit 1
→ resolving 1 post date(s)
  [1/1] 2026-11-15  Nov 15, 2026 3:39 PM

→ lore/YTelsaTVposts/dates.json
  204 post(s) dated, 0 without a date
  ✓ post_dates.py (0.9s)

▸ 3/7 comments for 1 new post(s)
```

DO NOT modify these notes

OCR is deliberately not in `sync_posts.py` — it is the slow, paid step. Run it
afterwards on the new images only, then rebuild the page:

```sh
venv/bin/python scripts/lore/yt_posts_lore_scripts/ocr_multi.py --limit 20
venv/bin/python scripts/lore/yt_posts_lore_scripts/ocr_llm_openai.py --max-cost 0.10
venv/bin/python scripts/lore/yt_posts_lore_scripts/build_posts_html.py
```

DO NOT change the process for this as of Dec 3, 2026, it is working perfectly
use these commands to update https://elsatv.fun/posts.html:
uSE THIS ONE
```sh
venv/bin/python scripts/lore/yt_posts_lore_scripts/sync_posts.py
git add posts.html
git commit -m "Posts: sync"
git push origin main
open "https://elsatv.fun/posts.html"
```

How the sync decides what is new (the OCR queue):

- An image is queued for the **vision model** only if `llm_text.json` has no
  entry for it. A tesseract reading alone does **not** count as read for the
  vision pass — that used to re-queue the whole archive every day at $0.50.
- `--max-cost` is for the **whole run** (one vision call, newest posts first),
  and each run only ever queues the images still missing from `llm_text.json`,
  so the queue shrinks instead of refilling.
- `backfill_quality.py` runs every sync, is free, and writes `quality.json`:
  how many images have a real reading, how many are only vision (tesseract
  returned noise), and how many still need the vision pass.

If a cron run reports "push failed", the commit is on the Mac but not on GitHub.
From a Terminal in the repo: `git push origin main`. (The cron wrapper now
retries the push three times and stores the GitHub token in the keychain, so
this should not come back. The token entry is a **credential** — never copy it
into a file, an email or anything that is published.)

use this to update the  https://elsatv.fun/kissingface.html

DO NOT change the process for this as of Dec 3, 2026, it is working perfectly

USE THIS ONE
```sh
venv/bin/python scripts/lore/music_lore_scripts/sync_music.py --skip-links
git add kissingface.html lore/songs.json lore/albums.json lore/tracks_cache.json lore/yt_link_cache.json lore/releases_cache.json lore/release_dates.json
git commit -m "Update music page"
git push origin main
open "https://elsatv.fun/kissingface.html"
```

then cmd + shift + r


to do all the above using automation, put this into command line 1 time, have to authorize bash to run scripts on mac:

```sh
➜  elsatv.fun git:(main) ✗ 
chmod +x daily_sync.sh
./daily_sync.sh

```

to update the home page

```sh
git add index.html
git commit -m "feat: add notes here"
git push origin main
```

## Which platforms is a release NOT live on yet?

Nothing in the music pipeline reports this — `sync_music.py` only cares about
YouTube links. This separate, read-only script asks ONCE directly and prints a
report you can copy and paste straight to ONCE support:

```sh
venv/bin/python scripts/lore/music_lore_scripts/album_status.py "Album Name"
```

It prints, for the album:

- album name, UPC, release date, ONCE status
- the album ISRC — only shown when every track shares one (ONCE has no
  album-level ISRC field, so nothing is invented)
- **every platform the release is NOT live on yet**, grouped by reason
- the tracklist, each song with its own ISRC

`"Album Name"` can be any part of the title — `"dream"` matches *Real Dream Is
Real*. With no title it reports every release; add `--limit N` for just the
newest N.

```sh
# write it out as well as printing it
venv/bin/python scripts/lore/music_lore_scripts/album_status.py "Album Name" --save report.txt
venv/bin/python scripts/lore/music_lore_scripts/album_status.py "Album Name" --save report.txt --md report.md

# no title matched? it lists every release on ONCE so you can copy a title
venv/bin/python scripts/lore/music_lore_scripts/album_status.py
```

### What "not live" means here

A platform counts as live only when ONCE's store record has a working link
(`urlInStore`) or a go-live timestamp (`dateLive`). Everything else is listed,
including **"Delivered to DSP"** — that means the file was handed to the store,
not that the store has published it. The ONCE wording is kept, grouped worst
first: *Upload failed* → *Inspection* → *Delivered to DSP, not published yet*.

This script only reads. It makes no changes, writes no cache, and does not
touch git — so it is always safe to run while a sync is going.



use these instructions

```sh
venv/bin/python scripts/lore/music_lore_scripts/sync_music.py --skip-links
git add kissingface.html lore/songs.json lore/albums.json lore/tracks_cache.json lore/yt_link_cache.json lore/releases_cache.json lore/release_dates.json
git commit -m "Update music page"
git push origin main
open "https://elsatv.fun/kissingface.html"
```

use these instructions for https://elsatv.fun/posts.html

```sh
venv/bin/python scripts/lore/yt_posts_lore_scripts/sync_posts.py
git add posts.html
git commit -m "Posts: sync"
git push origin main
open "https://elsatv.fun/posts.html"
```

That one command fetches only what is new: new post ids, new images, new dates and
comments only. It runs the image passes (`stamp_images.py`, `web_images.py`) and
the OCR (`ocr_images.py`, `ocr_multi.py`, `ocr_llm_openai.py`) **only on images
that have no reading yet** — the vision queue is just the images with no usable
reading from anywhere, so a run with nothing new reads nothing and costs nothing.
The vision pass stops at `--max-cost` for the whole run (default $0.50, newest
posts first); add `--max-cost 0` to skip OCR and just rebuild the page.
`--dry-run` says what it would do and writes nothing. Then rebuilds `days.json`
and `posts.html`. Only `posts.html` is committed — everything else it writes
lives in `lore/YTelsaTVposts/`, which is gitignored on purpose.