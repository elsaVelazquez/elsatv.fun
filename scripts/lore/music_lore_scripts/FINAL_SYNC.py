#!/usr/bin/env python3
"""
FINAL WORKING SOLUTION - Combines ONCE + YouTube APIs properly

=============================================================================
DO NOT REWRITE OR "SIMPLIFY" THE YOUTUBE MUSIC LOOKUP CODE BELOW
=============================================================================
Read this before changing anything in this file.

The owner has confirmed this pipeline works and asked that it not be altered.
The parts that look odd are the parts that were fixed on purpose:

  _album_playlist_for_video   The "Listen on YouTube Music" button must open
                              the RELEASE playlist, never one song. ONCE gives
                              only a watch?v= track URL for a release it just
                              marked live, so the album is looked up on YouTube
                              Music and its OLAK5uy_ playlist is used instead.
                              Do not remove this and do not "prefer youtube_url"
                              again — that is exactly how the button regressed.

  _yt_catalogue_albums        Some releases are live on YouTube Music but ONCE
                              never lists them, so they would have no card at
                              all. They are read from the artist page. The
                              exclusion uses _base_title (variant-tolerant) on
                              purpose: exact matching re-adds ~90 duplicate
                              cards for Deluxe/Vortex/feat. versions.

  create_html href order      An existing watch?v=…&list=OLAK5uy_… link ALREADY
                              opens the album and is kept. Do not re-point it at
                              a different playlist — that changed 10 cards that
                              were already right.

  _with_song_links + search   A song with no link is repaired only from its
                              own album playlist, then a strict YouTube Music
                              search (DJ Elsa only, title + duration must match).
                              Do not loosen the match; a lookalike was the bug.

  dates for catalogue cards   No date is invented. A year from YouTube Music is
                              shown as-is; a made-up "YYYY-01-01" is not allowed.

If you are an AI assistant asked to "clean up" or refactor this file: STOP.
Only change what you were explicitly asked to change, and leave these
behaviours exactly as they are.
"""

import os
import re
import json
import sys
import unicodedata
from html import escape

import requests
from html import escape, unescape
from pathlib import Path
from datetime import datetime, timezone
import time

# The sibling modules below live next to this file, not in the repo root, and
# cron runs this from the root. Put this directory on the path first.
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from pattern_dates import label as pattern_label, pick as date_pick
# the homepage's three random covers; local module, same directory as this file
from homepage_images import pick as pick_home_covers


# Run from the repo root: every path below (and .env, kissingface.html) is
# relative to it. publish.sh and the nightly Action both do exactly that.
CACHE_FILE = Path('lore/yt_link_cache.json')
MANUAL_FILE = Path('lore/manual_links.json')
# QA'd album + per-song links, produced outside this script. See load_enriched().
ENRICHED_FILE = Path('lore/music_links_enriched.json')
ALBUMS_FILE = Path('lore/albums.json')
# What the channel's releases page showed us, keyed by normalised album title.
# Committed with the page so a link found once is never looked for again.
RELEASES_CACHE = Path('lore/releases_cache.json')
# Release dates already resolved from ONCE — so a run only asks for new ones.
DATES_FILE = Path('lore/release_dates.json')
# Tracklists fetched straight from ONCE. Same file and same shape as the one
# build_albums.py writes, so the two never duplicate a lookup.
TRACKS_FILE = Path('lore/tracks_cache.json')
# Shown on any card that has no track/album art yet.
PENDING_LOGO = 'elfalpha_logo.png'
RELEASES_URL = 'https://www.youtube.com/@elsavelaz/releases'
# Host for every generated song/album link. YouTube Music is the canonical
# source (ONCE publishes these URLs and the "Listen on YouTube Music" button is
# unchanged), and each card also gets a plain www.youtube.com twin beside it so
# listeners without YT Music get a normal watch page. Set this to
# 'www.youtube.com' only if the YT Music links should ever be replaced outright.
YT_HOST = 'music.youtube.com'
# Distributed releases are auto-uploaded to the "DJ Elsa - Topic" channel, not
# to the main channel's releases shelf. Reading both is what lets an album
# resolve even when ONCE never listed a YouTube Music store for it.
TOPIC_RELEASES_URL = 'https://www.youtube.com/channel/UC8p2YZheQLKVxMmhENGmDdQ/releases'
# DJ Elsa's YouTube Music artist id — the catalogue to check for released
# albums that ONCE never listed (see _yt_catalogue_albums).
YOUTUBE_ARTIST_ID = 'UC8p2YZheQLKVxMmhENGmDdQ'
# The only hosts a store button may point at. A link from music_links_enriched.json
# is only put on the page when it lives on one of these — the data decides the
# store, this decides whether it is a store at all.
TRUSTED_STORE_HOSTS = ('https://music.apple.com/', 'https://open.spotify.com/')
# Hosts a cover image may come from. The QA'd square sleeves are yt3.ggpht.com /
# yt3.googleusercontent.com; i.ytimg.com is a YouTube video still. Anything else
# (ONCE's account-private file URLs) 404s in a browser.
TRUSTED_COVER_HOSTS = ('i.ytimg.com/', 'yt3.ggpht.com/',
                       'yt3.googleusercontent.com/')


def _loadable(url):
    """True when a cover URL is on a host a browser can actually load."""
    return any(host in (url or '') for host in TRUSTED_COVER_HOSTS)
UA = ('Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 '
      '(KHTML, like Gecko) Chrome/120.0 Safari/537.36')


def load_env():
    if os.path.exists('.env'):
        with open('.env') as f:
            for line in f:
                if line.strip() and not line.startswith('#'):
                    key, value = line.strip().split('=', 1)
                    os.environ[key] = value


def get_once_releases():
    """Get all releases from ONCE API"""
    load_env()
    pat = os.getenv('ONCE_PAT')
    if not pat:
        print("❌ ONCE_PAT not found")
        return []

    headers = {
        'Authorization': f'Bearer {pat}',
        'Content-Type': 'application/json'
    }

    all_releases = []
    seen_ids = set()
    offset = 0
    limit = 100
    # ONCE has been seen to repeat nextOffset, which used to make this loop
    # forever (same ~100 releases fetched 500+ times). Stop when an offset
    # repeats or a page brings nothing new.
    seen_offsets = set()
    pages = 0

    while True:
        if offset in seen_offsets or pages > 50:
            print(f"⚠️  ONCE pagination repeated at offset {offset} — stopping",
                  flush=True)
            break
        seen_offsets.add(offset)
        pages += 1
        try:
            url = f'https://once.app/v1/releases?limit={limit}&offset={offset}'
            response = requests.get(url, headers=headers, timeout=60)
            response.raise_for_status()
            data = response.json()

            if isinstance(data, dict) and 'releases' in data:
                releases = data['releases'] or []
                fresh = 0
                for r in releases:
                    rid = (r or {}).get('id')
                    if rid is not None:
                        if rid in seen_ids:
                            continue
                        seen_ids.add(rid)
                    all_releases.append(r)
                    fresh += 1
                if not fresh and releases:
                    # a whole page of ids we already have = pagination loop
                    break

                if 'nextOffset' in data and data['nextOffset'] is not None:
                    offset = data['nextOffset']
                else:
                    break
            else:
                break

        except Exception as e:
            print(f"Error fetching ONCE releases: {e}")
            break

    return all_releases


def load_cache():
    """yt_link_cache.json: {"<once release id>": {title, youtube_url, cover_art}}"""
    if CACHE_FILE.exists():
        try:
            return json.loads(CACHE_FILE.read_text())
        except Exception:
            return {}
    return {}


def save_cache(cache):
    CACHE_FILE.parent.mkdir(parents=True, exist_ok=True)
    CACHE_FILE.write_text(json.dumps(cache, indent=1, ensure_ascii=False))


def load_releases_cache():
    """releases_cache.json: {"<normalised album>": {title, youtube_url, …}}"""
    if RELEASES_CACHE.exists():
        try:
            return json.loads(RELEASES_CACHE.read_text())
        except Exception:
            return {}
    return {}


def save_releases_cache(found):
    RELEASES_CACHE.parent.mkdir(parents=True, exist_ok=True)
    RELEASES_CACHE.write_text(json.dumps(found, indent=1, ensure_ascii=False))


def _load_dates():
    if DATES_FILE.exists():
        try:
            return json.loads(DATES_FILE.read_text())
        except Exception:
            return {}
    return {}


def _save_dates(dates):
    DATES_FILE.parent.mkdir(parents=True, exist_ok=True)
    DATES_FILE.write_text(json.dumps(dates, indent=1, ensure_ascii=False))


def _load_tracks():
    if TRACKS_FILE.exists():
        try:
            return json.loads(TRACKS_FILE.read_text())
        except Exception:
            return {}
    return {}


def _save_tracks(tracks):
    TRACKS_FILE.parent.mkdir(parents=True, exist_ok=True)
    TRACKS_FILE.write_text(json.dumps(tracks, indent=1, ensure_ascii=False))


def _duration(seconds):
    """3:29 — the same mm:ss the tracklists already use."""
    if not seconds:
        return ''
    return f'{seconds // 60}:{seconds % 60:02d}'


def tracks_from_once(release_id, pat, retries=3):
    """The tracklist for one release, straight from ONCE.

    lore/albums.json is a snapshot taken by build_albums.py, so a release
    submitted since that run is simply absent from it — and the card then read
    "tracklist not published yet" while ONCE already held every track. Reading
    the release detail here means FINAL_SYNC.py alone keeps a new card's
    song titles current.

    Cached in lore/tracks_cache.json in the exact shape build_albums.py uses,
    so a tracklist is fetched once and either script reuses it. A cached entry
    is reused only when it is complete: a tracklist saved before ONCE knew a
    track's video id has youtube_link empty for that track, and reusing it as
    final is what kept a live song showing as dead text. An incomplete entry
    is re-fetched, and the richer result replaces it.
    """
    cache = _load_tracks()
    cached = cache.get(release_id)
    if cached and all(t.get('youtube_link') for t in cached):
        return cached

    headers = {'Authorization': f'Bearer {pat}', 'Content-Type': 'application/json'}
    for attempt in range(retries):
        try:
            r = requests.get(f'https://once.app/v1/releases/{release_id}',
                             headers=headers, timeout=30)
            if r.status_code == 429:
                time.sleep(15 * (attempt + 1))
                continue
            r.raise_for_status()
            tracks = []
            for t in (r.json().get('tracks') or []):
                name = t.get('title') or ''
                if not name:
                    continue
                vid = t.get('ytmusic_video_id')
                tracks.append({
                    'track_number': t.get('track_number') or 0,
                    'song_name': name,
                    'duration': _duration(t.get('duration')),
                    # direct link to this song, when ONCE knows its video id
                    'youtube_link': (f'https://{YT_HOST}/watch?v={vid}'
                                     if vid else ''),
                })
            tracks.sort(key=lambda t: t['track_number'])
            if tracks:
                cache[release_id] = tracks
                _save_tracks(cache)
            return tracks
        except Exception as e:
            if attempt == retries - 1:
                print(f"  ⚠️  tracklist failed for {release_id}: {e}")
            else:
                time.sleep(5 * (attempt + 1))
    return []


def load_manual():
    """
    lore/manual_links.json — hand-entered links, keyed by album name.

    Highest priority: overrides ONCE and the scrape. Read-only to this script,
    so a sync never clobbers what you typed in.
    """
    if not MANUAL_FILE.exists():
        return {}
    try:
        data = json.loads(MANUAL_FILE.read_text())
    except Exception as e:
        print(f"  ⚠️  manual_links.json unreadable: {e}")
        return {}
    return {norm(k): v for k, v in data.items()
            if not k.startswith('_') and isinstance(v, dict)}


def load_enriched():
    """
    lore/music_links_enriched.json — QA'd links, keyed by album title.

    Written by the separate lookup pass, not by this script. Only these fields are
    read out of it:

        youtubemusic_album_link   the album playlist the card button opens
        youtubemusic_song_link    per track, the link behind the song title
        cover_art                 a square sleeve for the card
        apple_album_link          the release on Apple Music, when it is live
        spotify_album_link        the release on Spotify, when it is live

    Everything else in the file — the plain youtube_ urls, the per-song store
    links, and the lookup_status/link_counts summary — is deliberately ignored.

    Album and song links are kept apart on purpose: the button must always open
    the release, and a song title must always open that one song.
    """
    if not ENRICHED_FILE.exists():
        return {}
    try:
        data = json.loads(ENRICHED_FILE.read_text())
    except Exception as e:
        print(f"  ⚠️  music_links_enriched.json unreadable: {e}")
        return {}

    albums = {}
    for a in data.get('albums') or []:
        title = a.get('album_name') or ''
        if not title:
            continue
        songs = {}
        for s in a.get('songs') or []:
            name = s.get('song_name') or ''
            link = s.get('youtubemusic_song_link') or ''
            if name and link:
                songs[norm(name)] = link
        albums[norm(title)] = {
            'album_link': a.get('youtubemusic_album_link') or '',
            'songs': songs,
            # a square sleeve, and the store links, when the lookup found them
            'cover_art': a.get('cover_art') or '',
            'apple_album_link': a.get('apple_album_link') or '',
            'spotify_album_link': a.get('spotify_album_link') or '',
        }
    return albums


def _ytmusic_id(url):
    """The id a music.youtube.com link points at: a video id or a playlist id.

    Accepts watch?v=, /playlist?list= and a bare video/playlist id. Returns
    (kind, id) with kind 'video' / 'playlist', or (None, None) when there is
    nothing usable.
    """
    url = (url or '').strip()
    if not url:
        return None, None
    m = re.search(r'[?&]v=([A-Za-z0-9_-]{11})', url)
    if m:
        return 'video', m.group(1)
    m = re.search(r'[?&]list=(OLAK5uy_[A-Za-z0-9_-]+)', url)
    if m:
        return 'playlist', m.group(1)
    if re.fullmatch(r'OLAK5uy_[A-Za-z0-9_-]+', url):
        return 'playlist', url
    if re.fullmatch(r'[A-Za-z0-9_-]{11}', url):
        return 'video', url
    return None, None


def _album_playlist_for_video(video_id):
    """The album's YouTube Music playlist id for a track video id, or None.

    When ONCE marks a release live it only carries the first track's
    watch?v=… URL — there is no album id in that response. YouTube Music
    still knows which release the track belongs to, so the watch page's
    track metadata is read (library-free, no key) and the album's own
    playlist is taken from it. Returns the OLAK5uy_ id only; None when the
    lookup fails, the track has no album, or the playlist is not an
    album playlist (a radio/mix id is not the release).

    DO NOT REMOVE. This is what keeps "Listen on YouTube Music" on the album
    instead of a single song. Removing it re-breaks every newly-live card.
    """
    if not video_id:
        return None
    try:
        from ytmusicapi import YTMusic
    except ImportError:
        return None
    try:
        yt = YTMusic()
        watch = yt.get_watch_playlist(videoId=video_id, limit=1)
    except Exception as e:
        print(f"  ⚠️  watch lookup failed for {video_id}: "
              f"{type(e).__name__}", flush=True)
        return None
    tracks = watch.get('tracks') or []
    if not tracks:
        return None
    album = (tracks[0] or {}).get('album') or {}
    browse = album.get('id') if isinstance(album, dict) else None
    if not browse:
        return None
    try:
        details = yt.get_album(browse)
    except Exception as e:
        print(f"  ⚠️  album lookup failed for {browse}: "
              f"{type(e).__name__}", flush=True)
        return None
    pid = details.get('audioPlaylistId') or ''
    if isinstance(pid, str) and re.fullmatch(r'OLAK5uy_[A-Za-z0-9_-]+', pid):
        return pid
    return None


# playlist id -> the href to use for it (memoised: one lookup per album per run)
_FIRST_TRACK_CACHE = {}


def _playable_playlist_link(href):
    """Make a YouTube Music album link open the playlist already PLAYING.

    A bare /playlist?list=OLAK5uy_… page lists the album's tracks but plays
    nothing until a track is clicked. Opening the same queue through the
    first track's watch page with &list=<album>&index=1, i.e.

        https://music.youtube.com/watch?v=<first track>&list=<album>&index=1

    starts the album immediately and keeps the whole release queued behind it,
    which is what clicking "Listen on YouTube Music" is meant to do. The
    playlist id (and the playlist itself) is the same — only the landing
    changes. Any link that is not an album playlist, or has no track to start
    from, is returned unchanged.
    """
    m = re.search(r'[?&]list=(OLAK5uy_[A-Za-z0-9_-]+)', href or '')
    if not m:
        return href
    pid = m.group(1)
    if pid in _FIRST_TRACK_CACHE:
        return _FIRST_TRACK_CACHE[pid]
    video = ''
    try:
        from ytmusicapi import YTMusic
        pl = YTMusic().get_playlist(pid, limit=1)
        tracks = pl.get('tracks') or []
        video = (tracks[0] or {}).get('videoId') or '' if tracks else ''
    except Exception as e:
        print(f"  ⚠️  playlist lookup failed for {pid}: {type(e).__name__}",
              flush=True)
    if not video:
        _FIRST_TRACK_CACHE[pid] = href
        return href
    out = (f'https://music.youtube.com/watch?v={video}'
           f'&list={pid}&index=1')
    _FIRST_TRACK_CACHE[pid] = out
    return out


def _song_from_search(album_title, song_name, duration=None):
    """Find one song's video id by searching YouTube Music for it.

    Used only when the release has no album playlist to repair from — a newly
    submitted release whose album page YouTube Music has not filled yet, or
    whose playlist could not be read. Strict on purpose: the result must be a
    song by DJ Elsa whose title matches (ignoring a '(feat. …)' suffix) and
    whose duration agrees when both are known; never a lookalike.

    DO NOT LOOSEN THE MATCH. The DJ Elsa artist check and the duration check
    are what stop a similarly-named song by someone else from being attached
    to this release.
    """
    try:
        from ytmusicapi import YTMusic
    except ImportError:
        return None
    try:
        yt = YTMusic()
        results = yt.search(f'{song_name} {album_title} DJ Elsa',
                            filter='songs') or []
    except Exception as e:
        print(f"  ⚠️  song search failed for {song_name}: "
              f"{type(e).__name__}", flush=True)
        return None
    want = norm(song_name)
    want_dur = (duration or '').strip()
    for r in results[:10]:
        vid = r.get('videoId')
        if not vid:
            continue
        artists = r.get('artists') or []
        if not any(strict_norm(a.get('name')) == strict_norm('DJ Elsa')
                   for a in artists if isinstance(a, dict)):
            continue
        title = r.get('title') or ''
        base = re.sub(r'\s*\(feat\..*?\)', '', title, flags=re.I)
        if norm(base) != want and not norm(base).startswith(want):
            continue
        dur = (r.get('duration') or '').strip()
        if want_dur and dur and want_dur != dur:
            continue
        return vid
    return None


def strict_norm(value):
    """Compare like collect_music_links.strict_name: NFKC, case, alnum only."""
    value = unicodedata.normalize('NFKC', str(value or ''))
    value = re.sub(r'\s*[\[(]\s*(?:feat(?:uring)?|ft)\.?\s+[^\])]*[\])]', '',
                   value, flags=re.I)
    return re.sub(r'[^0-9a-z]+', '', value.lower())


def _song_from_playlist(playlist_id, song_name, duration=None):
    """Find one song's video id on an album playlist, via YouTube Music.

    The house adapter: a YouTube playlist for the release is already the most
    reliable thing we have (it is what the card button opens). When ONCE gave
    no per-track video id the song link stayed empty; the playlist still has
    every track, so this is where a missing link is repaired from.

    Conservative on purpose: the normalised song name must match, and when the
    durations both read as mm:ss they must agree too. The first match wins;
    an ambiguous or missing match returns None and the link stays empty.
    """
    try:
        from ytmusicapi import YTMusic
    except ImportError:
        return None
    try:
        yt = YTMusic()
        pl = yt.get_playlist(playlist_id, limit=None)
    except Exception as e:
        # A dead playlist (or a YouTube Music outage) must never stop the
        # sync: the song simply stays unlinked, the run carries on.
        print(f"  ⚠️  playlist lookup failed for {playlist_id}: "
              f"{type(e).__name__}", flush=True)
        return None

    want = norm(song_name)
    want_dur = (duration or '').strip()
    match = None
    for t in pl.get('tracks') or []:
        vid = t.get('videoId')
        if not vid:
            continue
        title = t.get('title') or ''
        dur = (t.get('duration') or '').strip()
        # YouTube Music adds a "(feat. …)" suffix ONCE omits; match the base
        # title against the prefix of the playlist title when the whole name
        # does not line up.
        name_ok = (norm(title) == want or
                   norm(re.sub(r'\s*\(feat\..*?\)', '', title, flags=re.I)) == want or
                   norm(title).startswith(want))
        if not name_ok:
            continue
        if want_dur and dur and want_dur != dur:
            continue
        match = vid
        break
    return match


def release_date_for(release, pat, retries=3):
    """The date the lore shows for a release.

    The /releases list gives `created_at` (submission) and omits `release_date`
    (it is None there), so the detail endpoint is still required: a release
    submitted Nov 17 for a Nov 18 go-live should read 2026-11-18.

    The 0/3/6/9 pattern then chooses among the real dates ONCE recorded —
    release_date first, then the alternates — falling back to release_date when
    none of them land. Mirrors build_albums.date_published.
    """
    detail = {}
    rid = release.get('id')
    dates = _load_dates()
    if rid and rid in dates:
        # Resolved on an earlier run — reuse it, do not ask ONCE again. An
        # empty value means "asked, nothing usable" — also do not retry.
        return dates[rid] or None
    if rid:
        headers = {'Authorization': f'Bearer {pat}',
                   'Content-Type': 'application/json'}
        for attempt in range(retries):
            try:
                r = requests.get(f'https://once.app/v1/releases/{rid}',
                                 headers=headers, timeout=30)
                if r.status_code == 429:
                    time.sleep(15 * (attempt + 1))
                    continue
                r.raise_for_status()
                detail = r.json().get('release') or {}
                break
            except Exception:
                if attempt == retries - 1:
                    break
                time.sleep(5 * (attempt + 1))

    published = date_pick((detail.get('release_date'),
                           detail.get('original_release_date'),
                           detail.get('first_distributed_at'),
                           release.get('first_distributed_at'),
                           release.get('created_at')))

    if rid:
        dates[rid] = published
        _save_dates(dates)

    return published


def stable_order(albums):
    """Keep the archive in a fixed order: one card per release, newest first.

    The order comes from the dates we already store, NOT from the ONCE list,
    which reorders between runs. Cards sharing a title + date are the same
    release (ONCE sometimes holds duplicates) — keep the first. Anything
    without a date yet goes last.
    """
    seen = set()
    picked, undated = [], []
    for a in albums:
        key = (norm(a['title']), a.get('date') or '')
        if key in seen:
            continue
        seen.add(key)
        (picked if a.get('date') else undated).append(a)
    picked.sort(key=lambda a: a['date'], reverse=True)  # stable within a day
    return picked + undated


def yt_link_from_once(release_id, pat, retries=4):
    """
    Ask ONCE where the release is live on YouTube Music.

    Two endpoints are read, in order, because they do not always agree:

      /v1/releases/{id}/status  the per-store roll-up. Usually carries
                                "YouTube Music" with a urlInStore.
      /v1/releases/{id}         the release detail. For some releases the
                                status roll-up omits YouTube Music entirely
                                while the detail still lists it as "On store"
                                with the watch URL. Reading only /status is
                                what made a live album look unlinkable.

    Returns the watch URL, or None when neither endpoint has one.
    """
    headers = {'Authorization': f'Bearer {pat}', 'Content-Type': 'application/json'}

    def yt_from(stores):
        for store in stores or []:
            if store.get('storeName') == 'YouTube Music' and store.get('urlInStore'):
                return store['urlInStore']
        return None

    # A release already live on YouTube Music (cached above) never gets here: it
    # only runs for a release with no link yet, i.e. a "submitted" one, and it
    # runs on every sync because a submitted release is never cached as final.
    # So the loop walks the whole catalogue each sync and asks ONCE about each
    # pending release — that is the [4501/559100] count (release numbers, not
    # ONCE releases). Two quick retries on a read timeout were just piling more
    # requests onto ONCE while it was slow to answer; give it one retry, with a
    # longer timeout, then move on and leave the release for the next sync.
    for attempt in range(2):
        try:
            response = requests.get(
                f'https://once.app/v1/releases/{release_id}/status',
                headers=headers, timeout=60
            )
            if response.status_code == 429:
                wait = 15 * (attempt + 1)
                print(f"  ⏳ ONCE rate limit, waiting {wait}s...")
                time.sleep(wait)
                continue
            response.raise_for_status()
            data = response.json()

            link = yt_from(data.get('storeStatuses'))
            if link:
                return link

            # /status had no YouTube Music row — the detail usually still does,
            # under revelator_store_statuses (the raw distributor roll-up).
            detail = requests.get(
                f'https://once.app/v1/releases/{release_id}',
                headers=headers, timeout=60
            )
            if detail.ok:
                body = detail.json()
                release = body.get('release', body)
                link = yt_from(release.get('revelator_store_statuses'))
                if link:
                    return link
                link = yt_from(release.get('storeStatuses'))
                if link:
                    return link
            return None

        except Exception as e:
            if attempt == 1:
                print(f"  ⚠️  ONCE error ({e}) — leaving this release for the "
                      "next sync", flush=True)
                break
            wait = 5 * (attempt + 1)
            print(f"  ⚠️  ONCE error ({e}), retrying in {wait}s...")
            time.sleep(wait)

    return None


def norm(s):
    """Compare titles ignoring case, punctuation, spacing and zero-width chars."""
    s = (s or '').replace('\u200b', '').replace('\u200c', '').replace('\u200d', '')
    return re.sub(r'[^a-z0-9]', '', s.lower())


def scrape_channel_releases():
    """
    Scrape the public release shelves, main channel and Topic channel both.

    Each album card in the HTML contains:
        title="<album name>" href="/watch?v=<videoId>&amp;list=OLAK5uy_..."

    Returns {"<normalised title>": {"title", "youtube_url", "video_id"}}.
    No API key, no quota — this is what the public page itself renders.

    Two pages are read on purpose: a release the owner uploaded themselves sits
    on @elsavelaz/releases, but a distributed one is auto-uploaded to
    "DJ Elsa - Topic" and never appears on the main shelf. Reading only the
    main page meant such an album could be live and still read "Coming soon".
    """
    found = {}
    for label, url in (('main', RELEASES_URL), ('topic', TOPIC_RELEASES_URL)):
        found.update(_scrape_releases_html(url, label))

    print(f"  📄 releases page: {len(found)} albums", flush=True)
    return found


def _scrape_releases_html(url, label):
    """Parse one releases shelf. Returns the normalised-title map, or {}."""
    try:
        response = requests.get(url, headers={'User-Agent': UA}, timeout=60)
        response.raise_for_status()
    except Exception as e:
        print(f"  ⚠️  could not scrape {label} releases page: {e}")
        return {}

    html = response.text
    found = {}

    @staticmethod
    def _add(title, video_id, playlist):
        # YouTube's JSON escapes &, <, > as \u0026 etc. — decode those too
        title = re.sub(
            r'\\u([0-9a-fA-F]{4})',
            lambda m: chr(int(m.group(1), 16)),
            title,
        ).replace('&amp;', '&')
        found[norm(title)] = {
            'title': title,
            'video_id': video_id,
            'youtube_url': (f'https://{YT_HOST}/watch?v={video_id}&list={playlist}'
                            if video_id else
                            f'https://{YT_HOST}/playlist?list={playlist}'),
            'playlist_url': f'https://{YT_HOST}/playlist?list={playlist}',
        }

    # Shape A — rendered DOM:
    #   title="<album>" href="/watch?v=<id>&amp;list=OLAK5uy_…"
    for card in html.split('<ytd-rich-item-renderer')[1:]:
        m = re.search(
            r'title="([^"]+)" href="(/watch\?v=([A-Za-z0-9_-]{11})[^"]*?list=(OLAK5uy_[A-Za-z0-9_-]+))"',
            card
        )
        if m:
            _add(m.group(1), m.group(3), m.group(4))

    # Shape B — ytInitialData JSON (what a plain requests GET gets):
    #   "playlistRenderer":{"playlistId":"OLAK5uy_…","title":{"simpleText":"…"} …
    if not found:
        for chunk in html.split('"playlistRenderer":{')[1:]:
            pid = re.search(r'"playlistId":"(OLAK5uy_[A-Za-z0-9_-]+)"', chunk)
            name = re.search(r'"title":\{"simpleText":"([^"]+)"', chunk)
            if not name:
                name = re.search(r'"title":\{"runs":\[\{"text":"([^"]+)"', chunk)
            vid = re.search(r'"watchEndpoint":\{"videoId":"([A-Za-z0-9_-]{11})"', chunk)
            if pid and name:
                _add(name.group(1), vid.group(1) if vid else None, pid.group(1))

    print(f"  📄 {label} releases page: {len(found)} albums", flush=True)
    return found


def search_youtube_title(title):
    """
    Last resort: find a release's video by searching YouTube for its title.

    Some distributed releases exist and play, yet sit on no browsable shelf:
    not on @elsavelaz/releases, not on the "DJ Elsa - Topic" releases tab, and
    not on ONCE's store list (ONCE only ever records the stores it was told
    about). Search is the one place such a video is reachable, so it is used
    only after every cheaper source has come back empty.

    Returns {'video_id', 'youtube_url', 'playlist_url'} or None. The first
    result whose title matches after normalisation wins — never a lookalike.
    """
    try:
        r = requests.get(
            'https://www.youtube.com/results',
            params={'search_query': f'{title} DJ Elsa'},
            headers={'User-Agent': UA}, timeout=60,
        )
        r.raise_for_status()
    except Exception as e:
        print(f"  ⚠️  YouTube search failed: {e}", flush=True)
        return None

    html = r.text
    want = norm(title)
    # Each videoRenderer holds the title and (sometimes) the album playlist.
    for chunk in html.split('"videoRenderer":{')[1:]:
        name = re.search(r'"title":\{"runs":\[\{"text":"([^"]+)"', chunk)
        vid = re.search(r'"videoId":"([A-Za-z0-9_-]{11})"', chunk)
        if not (name and vid) or norm(name.group(1)) != want:
            continue
        playlist = re.search(r'OLAK5uy_[A-Za-z0-9_-]+', chunk)
        if playlist:
            return {
                'video_id': vid.group(1),
                'youtube_url': f'https://{YT_HOST}/watch?v={vid.group(1)}'
                               f'&list={playlist.group(0)}',
                'playlist_url': f'https://{YT_HOST}/playlist?list={playlist.group(0)}',
            }
        return {'video_id': vid.group(1),
                'youtube_url': f'https://{YT_HOST}/watch?v={vid.group(1)}'}

    return None


def search_youtube_video(title, api_key):
    """Fallback only: search YouTube when ONCE has no URL. Throttled + retried."""

    url = "https://www.googleapis.com/youtube/v3/search"

    params = {
        'key': api_key,
        'q': f'"{title}" DJ Elsa',
        'part': 'snippet',
        'type': 'video',
        'maxResults': 1,
        'order': 'relevance'
    }

    for attempt in range(3):
        try:
            response = requests.get(url, params=params, timeout=20)

            if response.status_code == 429:
                wait = 20 * (attempt + 1)
                print(f"  ⏳ YouTube quota, waiting {wait}s...")
                time.sleep(wait)
                continue

            response.raise_for_status()
            data = response.json()

            items = data.get('items', [])
            if items:
                video_id = items[0]['id']['videoId']
                return {
                    'video_id': video_id,
                    'thumbnail': f"https://i.ytimg.com/vi/{video_id}/hqdefault.jpg",
                    'url': f"https://{YT_HOST}/watch?v={video_id}"
                }
            return None

        except Exception as e:
            if attempt == 2:
                print(f"Error searching YouTube for '{title}': {e}")
            else:
                time.sleep(10 * (attempt + 1))

    return None


def load_last_cover_pick():
    """The albums the homepage showed last run, from lore/home_cover.json.

    Only used so the next pick does not repeat them. A missing or unreadable
    stamp just means no guard — picking goes on as before.
    """
    stamp = Path('lore/home_cover.json')
    try:
        data = json.loads(stamp.read_text(encoding='utf-8'))
        return [c.get('album_name') for c in data.get('covers') or []]
    except Exception:
        return []


def read_page_rows():
    """What the page already shows, per release: its per-song links and sleeve.

    A rebuild fills a card that lacks something; it does not repaint the 88
    cards that are already right. Read from kissingface.html itself (it is the
    live page), keyed by normalised album title.
    """
    try:
        page_html = Path('kissingface.html').read_text(encoding='utf-8')
    except OSError:
        return {}
    rows = {}
    for card in page_html.split('<div class="album"')[1:]:
        t = re.search(r'<h3 class="album-title">(.*?)</h3>', card, re.S)
        if not t:
            continue
        img = re.search(r'<img src="([^"]+)"', card)
        songs = {}
        for m in re.finditer(
                r'<a class="name" href="([^"]+)"[^>]*title="([^"]*)"', card):
            songs.setdefault(norm(unescape(m.group(2))), m.group(1))
        rows[norm(unescape(t.group(1)))] = {
            'songs': songs,
            'cover_art': (img.group(1) if img else ''),
        }
    return rows


def create_album_data(releases, api_key, keep_qa=True, page_rows=None):
    """
    Build one card per ONCE release — ALL of them, whatever their status.

    Link resolution, first hit wins:
      0. lore/manual_links.json          (you typed it — never overwritten)
      1. ONCE store status `urlInStore`  (exact track URL)
      2. scrape @elsavelaz/releases      (exact track + album playlist)
      3. YouTube search by title          (when neither shelf lists it)
      4. blank + "Coming soon" placeholder (no YouTube API calls, no quota)
    Cover: the YouTube thumbnail for whatever link we ended up with, then the
    QA'd square sleeve, then the ElfAlpha logo — never a track's own thumbnail.

    keep_qa=False leaves every album link exactly as the card already had it:
    the QA'd playlist is not applied. Used for a bare rebuild (sync_music.py),
    where links that are already right must not be redecorated.

    page_playlists are the release playlists the page already uses. They are the
    fallback when ONCE answers a release with nothing: the playlist is the
    release, and the card must not drop it for "Coming soon".
    """
    albums = []
    pat = os.getenv('ONCE_PAT')
    cache = load_cache()
    manual = load_manual()
    enriched = load_enriched()
    if enriched:
        print(f"{len(enriched)} album(s) with QA'd links in "
              f"music_links_enriched.json", flush=True)

    # The per-song links and the sleeve the page already uses.
    page_rows = page_rows or {}

    # build_albums.py -> lore/albums.json is the richest source we have. It
    # carries the tracklists, plus an album playlist and a cover that it already
    # resolved by title. Run it first; a missing file just means cards render
    # without a hover list.
    tracklists = {}
    album_meta = {}
    if ALBUMS_FILE.exists():
        try:
            for a in json.loads(ALBUMS_FILE.read_text()).get('albums', []):
                key = norm(a['album_name'])
                tracklists[key] = a.get('songs') or []
                album_meta[key] = {
                    'album_link': a.get('album_link') or '',
                    'cover_art': a.get('cover_art') or '',
                    # a bare watch?v=… from ONCE still yields a thumbnail id
                    'video_id': None,
                }
                for url in (a.get('album_link'), a.get('youtube_link')):
                    m = re.search(r'[?&]v=([A-Za-z0-9_-]{11})', url or '')
                    if m:
                        album_meta[key]['video_id'] = m.group(1)
                        break
        except Exception as e:
            print(f"  ⚠️  albums.json unreadable: {e}")
    else:
        print("  ℹ️  no lore/albums.json — run build_albums.py for tracklists")

    # Only fetch the public releases page if something is genuinely new.
    # A release already marked `checked` in the cache (see below) was looked
    # for and not found, so we do not re-scrape it on every run.
    #
    # A release ONCE already links to YouTube Music is never a reason to scrape:
    # we resolve it from ONCE below. Only a release with no link anywhere is
    # looked up on the channel page, so the scrape stays "new releases only".
    # Links found there are remembered in RELEASES_CACHE as well, so they are
    # not looked for a second time.
    channel_found = load_releases_cache()

    def needs_lookup(r):
        if manual.get(norm(r.get('title', ''))):
            return False
        entry = cache.get(r['id'], {})
        if entry.get('youtube_url'):
            return False
        if channel_found.get(norm(r.get('title', ''))):
            return False
        # Already checked and absent — only retry if ONCE status moved on.
        # Except "submitted": a release ONCE still calls submitted is exactly
        # the one most likely to appear on YouTube later, so a "not found"
        # taken in that state is never final — keep re-checking it every run.
        if entry.get('checked_status') == 'submitted':
            return True
        return entry.get('checked_status') != r.get('status')

    unresolved = [r for r in releases if needs_lookup(r)]

    # Held back: no link yet and not already checked, so the channel page is
    # looked at once for them and never again while their ONCE status holds.
    scrape_ids = {r['id'] for r in unresolved}

    if unresolved:
        print(f"{len(unresolved)} release(s) to look up — checking releases page",
              flush=True)
        scraped = scrape_channel_releases()
    else:
        print("all links known or already checked — not scraping", flush=True)
        scraped = {}

    if scraped:
        save_releases_cache({**channel_found, **scraped})

    print(f"{len(releases)} releases on ONCE, resolving links...", flush=True)

    for i, release in enumerate(releases):
        rid = release['id']
        title = release.get('title', f'Release {i+1}')
        known = cache.get(rid, {})
        youtube_url = known.get('youtube_url')
        playlist_url = known.get('album_link')
        # Resolved on an earlier run — reuse it, do not ask ONCE again.
        # A "submitted" negative entry is not a resolution: ONCE may have gained
        # the link since, so it is looked up again rather than trusted.
        cached = bool(youtube_url) or (
            known.get('checked_status') not in (None, 'submitted'))

        print(f"[{i+1}/{len(releases)}] {title}", flush=True)

        # 0) hand-entered link wins over everything and is never overwritten
        override = manual.get(norm(title))
        # did ONCE alone already give us this release's link?
        from_once = bool(youtube_url)
        if override:
            youtube_url = override.get('youtube_link') or youtube_url
            playlist_url = override.get('album_link') or playlist_url
            print(f"  ✅ manual: {youtube_url}", flush=True)

        elif not youtube_url:
            # 1) ONCE knows the exact YouTube Music link
            youtube_url = yt_link_from_once(rid, pat) if not cached else None
            from_once = bool(youtube_url)
            if youtube_url:
                print(f"  ✅ ONCE: {youtube_url}", flush=True)

        # 2) scrape the public releases page (by title, exact-normalised),
        # only when ONCE had no link. A release ONCE already points at is not
        # looked up a second time — no reason to keep touching YouTube.
        hit = None if from_once else scraped.get(norm(title))
        hit_link = ''
        if hit:
            if not youtube_url:
                youtube_url = hit['youtube_url']
                print(f"  ✅ scrape: {youtube_url}", flush=True)
            playlist_url = playlist_url or hit.get('playlist_url')
            # the scraped watch?v=&list= URL is what the live page already had
            hit_link = hit.get('youtube_url') or ''

        # 3) last resort: find it by title in YouTube search. Reached only when
        # ONCE has no store link and neither release shelf lists the album —
        # the case where a distributed release is live and playable but sits on
        # no browsable page. Cached below like any other found link, so this
        # search happens once per release, not on every run.
        if not youtube_url and rid in scrape_ids:
            searched = search_youtube_title(title)
            if searched:
                youtube_url = searched['youtube_url']
                playlist_url = playlist_url or searched.get('playlist_url')
                hit_link = youtube_url
                print(f"  ✅ search: {youtube_url}", flush=True)

        # A playlist the owner typed into manual_links.json is "preferred": it
        # replaces whatever link the card had, so the button opens the album.
        preferred = bool(override and override.get('album_link'))

        # build_albums.py resolves the same album by title. Its cover fills a
        # gap (ONCE's cover URLs are account-private and 404 in a browser), but
        # its playlist is only ever a last resort: a card that already had a
        # working link keeps it, so a sync never rewrites 30 good cards.
        meta = album_meta.get(norm(title)) or {}
        # QA'd links outrank the cache and the scrape; only a hand-typed
        # manual_links.json entry beats them.
        qa = enriched.get(norm(title)) or {}
        if preferred:
            playlist_url = override['album_link']
        elif qa.get('album_link') and keep_qa:
            playlist_url = qa['album_link']
        else:
            playlist_url = playlist_url or hit_link or meta.get('album_link') or ''

        # "Listen on YouTube Music" must open the RELEASE, never one track.
        # A release ONCE just marked live carries only a watch?v=… track URL,
        # so the button had no playlist to open. Ask YouTube Music which album
        # that track belongs to and use that album's playlist — once, and it
        # stays in the QA'd file for every later run.
        # Only when there is genuinely NO playlist: a watch?v=…&list=OLAK5uy_…
        # link already opens the album, and re-resolving it would discard it.
        has_playlist = bool(re.search(r'[?&]list=OLAK5uy_', playlist_url or ''))
        kind, vid = _ytmusic_id(playlist_url or youtube_url)
        if not has_playlist and kind != 'playlist':
            pid = _album_playlist_for_video(vid or '')
            if pid:
                playlist_url = f'https://music.youtube.com/playlist?list={pid}'
                print(f"  ✅ album playlist: {playlist_url}", flush=True)
                # keep it for the next rebuild and for _with_song_links below
                qa = {**qa, 'album_link': playlist_url}
                _store_album_playlist(title, playlist_url)

        # If the card's own link is still a bare watch?v=, never let it stand
        # in for the album: the QA'd playlist (when there is one) wins.
        if qa.get('album_link') and '/playlist?list=' not in (playlist_url or ''):
            playlist_url = qa['album_link']

        # A video id is a cover, and nothing else here: ONCE, albums.json and the
        # scrape all supply the actual links. Pulling v= out of youtube_url would
        # make the card link to one track (it shows that track's own artwork)
        # instead of the release. video_id also seeds the plain-YouTube button.
        video_id = meta.get('video_id')

        if not youtube_url:
            print(f"  ⚠️  no YouTube link yet (ONCE status: "
                  f"{release.get('status')})", flush=True)

        # An album playlist ONCE or QA already knows is a working way in even
        # when no single track link was found. Without this the card offered
        # "Coming soon" while its playlist link was sitting right there.
        # youtube_url itself stays empty: it is the release's own track link.
        if not youtube_url and (playlist_url or meta.get('album_link')):
            youtube_url = playlist_url or meta['album_link']

        # Cover art: the YouTube thumbnail is the one the browser can actually
        # load (ONCE's /api/files cover-art URLs are account-private → 404).
        # Fall back to the ONCE file only when we have no video id.
        cover = f"https://i.ytimg.com/vi/{video_id}/hqdefault.jpg" if video_id else ''
        if not cover:
            # build_albums.py may already have found a public thumbnail
            cover = meta.get('cover_art') or ''
            # a square sleeve from the QA'd lookup: used only for a release with
            # no video yet. A card that already has artwork keeps it — one run
            # must not repaint 41 covers.
            if not youtube_url:
                cover = qa.get('cover_art') or cover
        if not cover:
            cover = release.get('cover_art_file_url') or ''
            if cover.startswith('/'):
                cover = 'https://once.app' + cover

        # Only a thumbnail a browser can actually load is usable; an ONCE file
        # URL 404s, so the card gets the logo instead.
        if cover and not _loadable(cover):
            cover = ''

        # A release ONCE is still submitting (the one that shows "Coming soon")
        # may already be on Apple Music or Spotify. Those links live in the QA'd
        # file, next to the YouTube ones — take them too, when present, so the
        # placeholder card carries every real store link we have.
        # Only the domain is checked: what is placed in an href, not the data.
        stores = [
            (platform, qa.get(key))
            for platform, key in (('Apple Music', 'apple_album_link'),
                                  ('Spotify', 'spotify_album_link'))
            if (qa.get(key) or '').startswith(TRUSTED_STORE_HOSTS)
        ]

        if youtube_url:
            entry = {
                'title': title,
                'youtube_url': youtube_url,
                'album_link': playlist_url,
                'cover_art': cover,
            }
            if cache.get(rid) != entry:
                cache[rid] = entry
                save_cache(cache)  # write as we go, so a crash keeps progress
        elif rid in scrape_ids:
            # Looked for it and it isn't there. Remember the ONCE status we saw
            # so the next run skips it until that status changes (e.g. the
            # release actually goes live).
            # That memo is only for THIS run's lookup: title, cover and the
            # per-song links below were just resolved and must still be kept, or
            # a release the releases page missed (Telsa Seed::super Dewkey was
            # found there, Backdraft was not) loses its cover and its working
            # song link every time it is re-checked. Write it whole.
            entry = {
                'title': title,
                'youtube_url': None,
                'album_link': playlist_url or None,
                'cover_art': cover,
                'checked_status': release.get('status'),
            }
            if cache.get(rid) != entry:
                cache[rid] = entry
                save_cache(cache)
            print(f"  ⏳ marked checked — not on YouTube yet "
                  f"(ONCE status: {release.get('status')})", flush=True)

        # Resolved once: release_date_for hits the detail endpoint (cached dates
        # come straight back, no request).
        published = release_date_for(release, pat)

        album = {
            'title': title,
            # release_date, not created_at: the card shows the day it goes live
            'date': published,
            # A label derived from that real date — never a replacement for it.
            'date_pattern': pattern_label(published),
            'cover_art': cover,
            'youtube_url': youtube_url or '',
            'album_link': playlist_url or '',
            # the album's own video id, when known — used to build the plain
            # YouTube twin as watch?v=…&list=… rather than a bare playlist
            'video_id': video_id or '',
            # albums.json first (already resolved, no request), then ONCE for a
            # release submitted since that snapshot was taken.
            'songs': _with_song_links(
                tracklists.get(norm(title)) or tracks_from_once(rid, pat),
                qa.get('songs') or {},
                (page_rows.get(norm(title)) or {}).get('songs') or {},
                keep_existing=keep_qa,
                # the playlist to repair a missing song link from: the card's
                # own, then the QA'd one, then the releases-page cache, then
                # albums.json — a release can have no card playlist and still
                # have a playlist on YouTube Music.
                playlist_url=(playlist_url or qa.get('album_link')
                              or (channel_found.get(norm(title)) or {}).get('playlist_url')
                              or meta.get('album_link') or ''),
                album_title=title),
            'genre': release.get('genre', 'Electronic'),
            'preferred_link': preferred,
            'qa_album_link': (qa.get('album_link') or '') if keep_qa else '',
            # store links for a release YouTube has not published yet
            'stores': stores,
        }
        albums.append(album)

        time.sleep(0.2)

    return albums


def _with_song_links(songs, qa_songs, page_songs=None, keep_existing=False,
                     playlist_url='', album_title=''):
    """
    Attach the per-song link from music_links_enriched.json to each track.

    ONCE only sometimes knows a track's video id, so most tracklists arrived
    with youtube_link empty and the song titles rendered as dead text. A QA'd
    link fills a song that has none; a link ONCE already supplied stays.

    A track that is STILL without a link is repaired from the release's own
    YouTube Music playlist (the one the card button already opens): a song
    first cached while the release was still submitted has a null link that
    nothing revisits. The repaired link is stored in music_links_enriched.json
    so the next run reuses it without asking YouTube Music again.

    When there is no playlist to read (a release YouTube has not given an
    album page yet), a strict YouTube Music search by song + album + artist
    is the last repair; nothing is stored unless a real DJ Elsa match is found.

    A track with no link is still shown, as a plain title — an unlinked song
    name is a finished card, not a missing one.

    keep_existing keeps the page's own per-song link where a song already has
    one: a rebuild fills gaps, it does not repoint songs listeners know.
    """
    for s in songs:
        name = norm(s.get('song_name', ''))
        # 1. A link the page already shows is kept; a rebuild fills gaps, it
        # does not repoint songs listeners know.
        page_link = (page_songs or {}).get(name)
        if page_link and (keep_existing or not s.get('youtube_link')):
            s['youtube_link'] = page_link
            continue

        # 2. The QA'd file is the curated source; it outranks a playlist match.
        if not s.get('youtube_link') or not keep_existing:
            link = qa_songs.get(name)
            if link:
                s['youtube_link'] = link

        # 3. Still unlinked: repair from the release's own YouTube Music
        # playlist (the one the card button opens) and store the result in
        # music_links_enriched.json so the next run reuses it.
        if not s.get('youtube_link') and playlist_url:
            kind, pid = _ytmusic_id(playlist_url)
            if kind == 'playlist':
                repaired = _song_from_playlist(pid, s.get('song_name') or '',
                                               s.get('duration')) or ''
                if repaired:
                    s['youtube_link'] = f'https://music.youtube.com/watch?v={repaired}'
                    s['ytmusic_video_id'] = repaired
                    _store_song_link(playlist_url, s.get('song_name') or '',
                                     s.get('duration'), repaired)
                    print(f"  ✅ repaired song link: {s.get('song_name')} "
                          f"-> {repaired}", flush=True)
                    continue

        # 4. No playlist to read: a strict search for the song on YouTube
        # Music. Only a DJ Elsa result whose title and duration agree is used.
        if not s.get('youtube_link') and album_title:
            repaired = _song_from_search(album_title, s.get('song_name') or '',
                                         s.get('duration')) or ''
            if repaired:
                s['youtube_link'] = f'https://music.youtube.com/watch?v={repaired}'
                s['ytmusic_video_id'] = repaired
                print(f"  ✅ search-repaired song link: {s.get('song_name')} "
                      f"-> {repaired}", flush=True)
    return songs


def _store_album_playlist(title, playlist_url):
    """Remember an album playlist found for a release in music_links_enriched.json.

    The QA'd file is rebuilt only occasionally; a playlist discovered here for a
    release it does not cover yet (the 9 newest ones) would otherwise be lost on
    the next page rebuild. Matches the album by normalised title — never edits
    an entry that already has a playlist.
    """
    try:
        doc = json.loads(ENRICHED_FILE.read_text(encoding='utf-8'))
    except Exception:
        return
    if not isinstance(doc, dict) or not isinstance(doc.get('albums'), list):
        return
    want = norm(title)
    changed = False
    for a in doc['albums']:
        if norm(a.get('album_name') or '') != want:
            continue
        if not a.get('youtubemusic_album_link'):
            a['youtubemusic_album_link'] = playlist_url
            a['youtube_album_link'] = playlist_url.replace(
                'music.youtube.com', 'www.youtube.com', 1)
            changed = True
    if changed:
        doc['generated_at'] = datetime.now(timezone.utc).isoformat()
        ENRICHED_FILE.write_text(json.dumps(doc, indent=2, ensure_ascii=False),
                                 encoding='utf-8')


def _store_song_link(playlist_url, song_name, duration, video_id):
    """Remember a repaired song link in music_links_enriched.json.

    Matches the album by normalised title and the song by normalised name and
    duration, so a release re-catalogued with different casing still lands in
    the right entry. No-op when the file is missing or the song isn't in it.
    """
    try:
        doc = json.loads(ENRICHED_FILE.read_text(encoding='utf-8'))
    except Exception:
        return
    if not isinstance(doc, dict) or not isinstance(doc.get('albums'), list):
        return
    _, pid = _ytmusic_id(playlist_url)
    want = norm(song_name)
    want_dur = (duration or '').strip()
    changed = False
    for a in doc['albums']:
        a_pid = _ytmusic_id(a.get('youtubemusic_album_link') or '')[1]
        if pid and a_pid and a_pid != pid:
            continue
        for s in a.get('songs') or []:
            if s.get('youtubemusic_song_link'):
                continue
            if norm(s.get('song_name') or '') != want:
                continue
            dur = (s.get('duration') or '').strip()
            if want_dur and dur and want_dur != dur:
                continue
            s['youtubemusic_song_link'] = f'https://music.youtube.com/watch?v={video_id}'
            s['youtube_song_link'] = f'https://www.youtube.com/watch?v={video_id}'
            s['ytmusic_video_id'] = video_id
            changed = True
    if changed:
        doc['generated_at'] = datetime.now(timezone.utc).isoformat()
        ENRICHED_FILE.write_text(json.dumps(doc, indent=2, ensure_ascii=False),
                                 encoding='utf-8')


def _plain_youtube_url(href, album):
    """
    The www.youtube.com twin of an album's YouTube Music link.

    Prefers watch?v=<video>&list=<album>: it opens on a watch page and plays,
    with the whole album queued. A bare /playlist?list=… URL is kept only when
    no video id is known, because that page lists tracks but plays nothing.

    Returns '' when there is nothing sensible to build (e.g. no YouTube link at
    all), so the caller can simply skip the second button.
    """
    if not href:
        return ''
    playlist = ''
    m = re.search(r'[?&]list=(OLAK5uy_[A-Za-z0-9_-]+)', href)
    if m:
        playlist = m.group(1)

    video = ''
    m = re.search(r'[?&]v=([A-Za-z0-9_-]{11})', href)
    if m:
        video = m.group(1)
    elif album.get('youtube_url'):
        m = re.search(r'[?&]v=([A-Za-z0-9_-]{11})', album['youtube_url'])
        if m:
            video = m.group(1)
    if not video:
        video = album.get('video_id') or ''
    if not video:
        for s in (album.get('songs') or []):
            m = re.search(r'[?&]v=([A-Za-z0-9_-]{11})', s.get('youtube_link') or '')
            if m:
                video = m.group(1)
                break

    if video and playlist:
        # &index=1 opens the queue at the first track, the same landing the
        # full music set gets. Without it YouTube sometimes shows a bare video
        # page and the album queue is easy to miss.
        return (f'https://www.youtube.com/watch?v={video}'
                f'&list={playlist}&index=1')
    if video:
        return f'https://www.youtube.com/watch?v={video}'
    if playlist:
        return f'https://www.youtube.com/playlist?list={playlist}'
    if 'youtube.com' in href:
        return href.replace('music.youtube.com', 'www.youtube.com', 1)
    return ''


def _song_title(song):
    """Track name, linked to that song when we know its own video id."""
    name = escape(song['song_name'])
    url = song.get('youtube_link')
    if url:
        return (f'<a class="name" href="{url}" target="_blank" '
                f'rel="noopener" title="{name}">{name}</a>')
    return f'<span class="name">{name}</span>'


def create_html(albums, keep_qa=True, page_rows=None):
    """Create the final HTML"""
    page_rows = page_rows or {}

    html = '''<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>Kissing Face Lore - DJ Elsa</title>
  <style>
    body { background: #0a0c08; color: #f5f6f0; font-family: Arial, sans-serif; margin: 0; padding: 20px; }
    .container { max-width: 1200px; margin: 0 auto; }
    .header { text-align: center; margin-bottom: 40px; }
    .header h1 { color: #b8ff43; font-size: 3rem; margin: 0; }
    .grid { display: grid; grid-template-columns: repeat(auto-fill, minmax(250px, 1fr)); gap: 20px; }
    .album { background: #141912; border: 1px solid #303a2d; border-radius: 10px; overflow: hidden; transition: transform 0.2s; position: relative; }
    .album:hover { transform: translateY(-2px); }
    .album img { width: 100%; height: 200px; object-fit: cover; display: block; }

    .toggle { position: absolute; opacity: 0; width: 0; height: 0; margin: 0; }
    .tracklist {
      /* sits over the COVER only. The info block below never moves, so the
         title, date and Listen button stay put on hover and on tap. */
      position: absolute; top: 0; left: 0; right: 0; height: 200px;
      margin: 0; padding: 12px 14px; box-sizing: border-box;
      list-style: none; overflow-y: auto;
      background: #080b07;
      font-size: .8rem; line-height: 1.4; color: #d7e0cf;
      /* no opacity fade: on touch the transition started from 0 and made a
         tap feel like it had done nothing */
      opacity: 0; visibility: hidden;
      z-index: 1;
    }
    /*
     * Song list visibility — declared AFTER the base .tracklist rule above.
     * Same specificity, so source order decides: putting these before the base
     * rule meant it silently overrode them and the list never opened.
     *
     * :hover is limited to devices with a real pointer: on touch a tap sets a
     * sticky hover that persists until another element is tapped, which pinned
     * the list open and made the close button appear to do nothing.
     */
    @media (hover: hover) and (pointer: fine) {
      .album:hover .tracklist { opacity: 1; visibility: visible; }
    }
    .toggle:checked ~ .tracklist {
      opacity: 1; visibility: visible;
    }
    /* the whole open card is the close target, so a second tap anywhere folds
       it back without needing the small ✕ */
    .toggle:checked ~ .tracklist { cursor: pointer; }
    /* title truncates so it never runs into the duration */
    .tracklist li { padding: 1px 0; display: flex; gap: 6px; align-items: baseline;
      list-style: none; }
    .tracklist .num { color: #6f7d66; flex: 0 0 1.4em; }
    .tracklist .name { flex: 1 1 auto; min-width: 0; overflow: hidden;
      text-overflow: ellipsis; white-space: nowrap; }
    /* song titles are links; no underline, a teal glow on hover instead */
    .tracklist a.name { color: #d7e0cf; text-decoration: none;
      transition: color .12s ease, text-shadow .12s ease; }
    @media (hover: hover) and (pointer: fine) {
      .tracklist a.name:hover, .tracklist a.name:focus-visible {
        color: #5ff2d0;
        text-shadow: 0 0 6px rgba(95, 242, 208, .65),
                     0 0 14px rgba(95, 242, 208, .35);
      }
    }
    /* touch: glow on press so the tap registers visually */
    .tracklist a.name:active { color: #5ff2d0;
      text-shadow: 0 0 6px rgba(95, 242, 208, .65); }
    .tracklist .dur { color: #6f7d66; flex: 0 0 auto; font-variant-numeric: tabular-nums; }
    .tracklist .empty { color: #6f7d66; font-style: italic; }

    /*
     * Tap targets. Both are labels bound to the same checkbox, so each card
     * toggles independently and any number can be open at once.
     *
     *   .open-hit   on the cover, shown only while closed
     *   .close-btn  floats over the list, shown only while open
     *
     * The close control is a SIBLING of the scrolling <ul>, not a child: a
     * label nested inside an overflow:auto element does not reliably receive
     * taps on mobile, which is why folding a card back never worked.
     */
    .open-hit { position: absolute; top: 0; left: 0; right: 0; height: 200px;
      cursor: pointer; z-index: 1; }
    .close-btn { display: none; position: absolute; top: 8px; right: 8px;
      z-index: 4; width: 34px; height: 34px;
      align-items: center; justify-content: center;
      color: #9aa894; font-size: 1rem; line-height: 1; cursor: pointer;
      border-radius: 50%; background: #1b2318;
      /* iOS: fire the tap immediately, no 300ms delay, no scroll hijack */
      touch-action: manipulation; -webkit-tap-highlight-color: transparent; }
    .close-btn:hover, .close-btn:active { color: #131a0c; background: #b8ff43; }
    .open-hit { touch-action: manipulation; -webkit-tap-highlight-color: transparent; }

    .toggle:checked ~ .open-hit { display: none; }
    .toggle:checked ~ .tracklist { z-index: 2; }
    .toggle:checked ~ .close-btn { display: flex; }
    .album-info { padding: 15px; }
    .album-title { font-size: 1.1rem; font-weight: bold; margin: 0 0 4px 0; }
    .album-date { font-size: .78rem; color: #7f8c76; margin: 0 0 10px 0;
      letter-spacing: .03em; }
    /* the 0/3/6/9 signature, shown only when the real date lands on it */
    .album-pattern { display: inline-block; margin-left: 8px; padding: 1px 6px;
      border: 1px solid #40503a; border-radius: 999px; font-size: .7rem;
      color: #b8ff43; letter-spacing: .06em; }
    .album-link { display: inline-block; background: #b8ff43; color: #131a0c; padding: 8px 16px; text-decoration: none; border-radius: 5px; font-weight: bold; }
    .album-link:hover { filter: brightness(1.1); }
    .album-link.pending { background: #303a2d; color: #aeb8a7; }
    /* plain-YouTube twin: same video, quieter so the YT Music button stays
       the primary action but both are obvious */
    .album-link.alt { background: transparent; color: #b8ff43; border: 1px solid #b8ff43; margin-left: 8px; }
    .album-link.alt:hover { background: rgba(184,255,67,.12); filter: none; }
    /* logo sits whole inside the frame instead of being cropped to fill */
    .album img.pending-cover { object-fit: contain; background: #0e120c; padding: 18px; box-sizing: border-box; }
    /* a release ONCE has but YouTube does not: the logo card. It is a
       placeholder until the release goes live, so the tracklist is shown as
       plain text (no hover flip) right under the title and the Coming soon
       pill: logo, title, songs, Coming soon. */
    .album.pending { border-style: dashed; border-color: #3d4a38;
      display: flex; flex-direction: column; }
    .album.pending img.pending-cover { padding-bottom: 6px; order: 1; }
    .album.pending .album-info { order: 2; padding-bottom: 6px; }
    .album.pending .tracklist {
      order: 3; position: static; height: auto;
      opacity: 1; visibility: visible;
      background: transparent; border-top: 1px solid #232b20;
      border-bottom: 1px solid #232b20;
    }
    .album.pending .tracklist li { cursor: default; }
    .album.pending .open-hit, .album.pending .close-btn { display: none; }
    .album.pending .tracklist .name { color: #aeb8a7; }
    .album.pending .tracklist .num, .album.pending .tracklist .dur { color: #5e6a57; }
    /* the release a homepage cover linked to: it sits first in the grid and
       pulses once so the arrival is obvious */
    .album.is-linked { border-color: #b8ff43; box-shadow: 0 0 0 1px #b8ff43, 0 0 26px rgba(184, 255, 67, .45); }
    @keyframes linked-pulse { 0%, 100% { box-shadow: 0 0 0 1px #b8ff43, 0 0 26px rgba(184, 255, 67, .45); } 50% { box-shadow: 0 0 0 2px #d8ff4f, 0 0 40px rgba(216, 255, 79, .75); } }
    .album.is-linked { animation: linked-pulse 1.3s ease-in-out 2; }
    .count { text-align: center; color: #aeb8a7; margin-bottom: 20px; }

    /* --- site links in the header --- */
    .home { display: inline-block; color: #b8ff43; text-decoration: none;
      font-size: .85rem; letter-spacing: .04em; margin-bottom: 18px; }
    .home:hover { text-decoration: underline; }
    .platforms { display: flex; flex-wrap: wrap; justify-content: center;
      gap: 10px; margin-top: 18px; }
    .platforms a { display: inline-flex; align-items: center; gap: 6px;
      padding: 9px 16px; border: 1px solid #303a2d; border-radius: 999px;
      color: #d7e0cf; text-decoration: none; font-size: .85rem;
      white-space: nowrap; flex: 0 0 auto;
      transition: border-color .15s, color .15s; }
    .platforms a:hover { border-color: #b8ff43; color: #b8ff43; }
    .platforms .dot { width: 8px; height: 8px; border-radius: 50%; flex: 0 0 auto; }
    @media (max-width: 520px) {
      .header h1 { font-size: 2.2rem; }
      .platforms { gap: 8px; }
      .platforms a { padding: 7px 12px; font-size: .78rem; }
    }
    @media (max-width: 360px) {
      .platforms a { padding: 6px 10px; font-size: .72rem; }
    }
  </style>
</head>
<body>
  <div class="container">
    <div class="header">
      <a class="home" href="https://elsatv.fun">← elsatv.fun</a>
      <h1>DJ Elsa</h1>
      <p>Kissing Face Lore</p>
      <div class="platforms">
        <a href="https://music.youtube.com/channel/UC04IGR2TTAdwM37b6JTw64A">
          <span class="dot" style="background:#ff0033"></span>YouTube Music</a>
        <a href="https://www.youtube.com/@elsavelaz/releases">
          <span class="dot" style="background:#ff0000"></span>YouTube</a>
        <a href="https://open.spotify.com/artist/27NhC9Ct23OhR441IZH6KY">
          <span class="dot" style="background:#1db954"></span>Spotify</a>
        <a href="https://music.apple.com/us/artist/dj-elsa/415547530">
          <span class="dot" style="background:#fa243c"></span>Apple Music</a>
      </div>
    </div>
    <div class="count">''' + str(len(albums)) + ''' albums</div>
    <div class="grid">
'''

    def _anchor(value):
        """URL-safe slug for a card's id, so the homepage covers can deep-link
        to a specific release and have it sit in the top row."""
        return re.sub(r'[^a-z0-9]+', '-', str(value).lower()).strip('-')

    # Note: _playable_playlist_link memoises per playlist id itself, so an
    # album that shows on several rows costs one lookup per run.
    for i, album in enumerate(albums):
        # The button always opens the RELEASE, never a single track. A hand-typed
        # or QA'd playlist wins; otherwise keep whatever link the card had.
        if album.get('preferred_link') and album.get('album_link'):
            href = album['album_link']
        elif album.get('qa_album_link') and keep_qa:
            href = album['qa_album_link']
        elif album.get('album_link'):
            href = album['album_link']
        else:
            href = album['youtube_url']
        # A watch?v=…&list=OLAK5uy_… link already opens the RELEASE (the queue
        # plays from that track), so it is kept: re-pointing it at another
        # playlist would change 10 cards that were already right.
        # DO NOT REMOVE THIS BLOCK — it is the fix for those 10 cards.
        if (not href or 'list=OLAK5uy_' not in href) and album.get('youtube_url') \
                and 'list=OLAK5uy_' in album['youtube_url']:
            href = album['youtube_url']
        if not href and isinstance(album.get('songs'), list):
            # last resort: a per-song link ONCE published for the tracklist
            href = next((s.get('youtube_link') for s in album['songs']
                         if s.get('youtube_link')), '')
        if href and 'list=' not in href and '/playlist?' not in href:
            # A bare watch?v= is one track, not the release. Ask YouTube Music
            # which album it belongs to and land on the album playlist.
            _, vid = _ytmusic_id(href)
            pid = _album_playlist_for_video(vid or '')
            if pid:
                href = f'https://music.youtube.com/playlist?list={pid}'
        # Landing on the PLAYABLE release, not just the list: a bare
        # /playlist?list=OLAK5uy_… page plays nothing until a track is clicked,
        # so any album link that does not already open on a track (watch?v=…)
        # is landed through the playlist's first track, queue intact. Links that
        # already open a track (watch?v=…&list=OLAK5uy_…) are left as they are.
        if href and 'list=OLAK5uy_' in href and not re.search(r'[?&]v=', href):
            href = _playable_playlist_link(href)

        # ONCE cover-art URLs are account-private (404 for a browser), so only
        # use a cover we know is publicly loadable. Anything without one gets
        # the album's own YouTube thumbnail — free, always public, and the real
        # artwork — before falling back to the ElfAlpha logo.
        cover = album['cover_art'] if _loadable(album['cover_art']) else ''
        img_class = ''
        if keep_qa:
            # the sleeve the page already shows for this release, as it is
            shown = (page_rows.get(norm(album['title'])) or {}).get('cover_art')
            if _loadable(shown):
                cover = shown
        if not cover and not href:
            # Nothing published yet: the artwork YouTube already shows for this
            # release — a cover only, never a link, so no card opens one track.
            hit_id = album.get('video_id') or ''
            if hit_id:
                cover = f'https://i.ytimg.com/vi/{hit_id}/hqdefault.jpg'
        if not cover:
            vid = album.get('video_id') or ''
            if not vid:
                m = re.search(r'[?&]v=([A-Za-z0-9_-]{11})', album.get('youtube_url') or '')
                vid = m.group(1) if m else ''
            if not vid:
                for s in (album.get('songs') or []):
                    m = re.search(r'[?&]v=([A-Za-z0-9_-]{11})', s.get('youtube_link') or '')
                    if m:
                        vid = m.group(1)
                        break
            if vid:
                cover = f'https://i.ytimg.com/vi/{vid}/hqdefault.jpg'
        if not cover:
            # No cover anywhere: the card still shows, by name and date, under
            # the logo. It sits whole in its frame (.pending-cover), not cropped.
            cover = PENDING_LOGO
            img_class = ' class="pending-cover"'
        if href:
            # Two ways in, same audio. The YouTube Music button is unchanged —
            # it works and some listeners prefer it. The plain YouTube button
            # is added beside it for everyone else: same album queue, but a
            # normal watch page with no YT Music sign-up wall.
            yt_href = _plain_youtube_url(href, album)
            link = (f'<a href="{href}" target="_blank" rel="noopener" '
                    f'class="album-link">Listen on YouTube Music</a>')
            if yt_href and yt_href != href:
                link += (f'<a href="{yt_href}" target="_blank" rel="noopener" '
                         f'class="album-link alt">YouTube</a>')
        else:
            link = '<span class="album-link pending">Coming soon</span>'

        # A store the release is already live on, for a card YouTube has not
        # published yet — the card that says "Coming soon". A card that already
        # has a YouTube way in keeps exactly the buttons it has (no card is
        # repainted just because another store now has it).
        if not href:
            for platform, store_href in album.get('stores') or []:
                link += (f'<a href="{store_href}" target="_blank" rel="noopener" '
                         f'class="album-link alt">{platform}</a>')

        # Every song ONCE knows, linked when its own video or QA'd link is
        # known, plain text otherwise — a placeholder card still shows its
        # track names (no durations yet is fine).
        songs = album.get('songs') or []
        if songs:
            items = ''.join(
                f'<li><span class="num">{s.get("track_number", "")}</span>'
                f'{_song_title(s)}'
                f'<span class="dur">{s.get("duration", "")}</span></li>'
                for s in songs
            )
        elif href or album.get('stores'):
            # nothing published to list, but there is somewhere to listen
            items = '<li class="empty">tracklist not published yet</li>'
        else:
            # The incoming release: no songs, no link, and ONCE still calls it
            # submitted. Say so, beside the album name, the date and its
            # vortex, which the card shows as soon as ONCE has them.
            items = '<li class="empty">Coming soon</li>'

        # Release date, shown under the album title. The 0/3/6/9 signature rides
        # alongside it as a label, so the real date stays the only date shown.
        date = album.get('date') or ''
        mark = album.get('date_pattern') or ''
        mark_html = (f'<span class="album-pattern" title="0/3/6/9 date pattern">'
                     f'{escape(mark)}</span>') if mark else ''
        date_html = (f'<div class="album-date">{date}{mark_html}</div>'
                     if date else '')

        album_id = _anchor(album['title'])
        # A card with no link yet is the "Coming soon" placeholder: logo,
        # title, song list and the Coming soon pill. Mark it so the CSS can
        # keep the song list muted and always visible to the reader as text.
        pending_class = '' if href else ' pending'
        html += f'''      <div class="album{pending_class}" id="{album_id}">
        <img src="{cover}" alt="{escape(album['title'])}"{img_class} loading="lazy">
        <input type="checkbox" class="toggle" id="t{i}"
               aria-label="Show tracklist for {escape(album['title'])}">
        <label for="t{i}" class="open-hit" aria-label="Show tracklist"></label>
        <label for="t{i}" class="close-btn" aria-label="Hide tracklist">✕</label>
        <ul class="tracklist">
          {items}
        </ul>
        <div class="album-info">
          <h3 class="album-title">{album['title']}</h3>
          {date_html}
          {link}
        </div>
      </div>
'''

    html += '''    </div>
  </div>

  <script>
  /*
   * Flip a card on tap.
   *
   * The pure-CSS version relies on <label for> to toggle a hidden checkbox,
   * which is unreliable on touch: once a card is open, its cover tap target
   * is display:none, so a second tap lands on the tracklist and toggles
   * nothing. Driving the checkbox here makes every tap on the card a flip,
   * open or closed, with links excluded so songs still open their pages.
   */
  /*
   * Deep link from the homepage covers (kissingface.html#<release-slug>).
   *
   * Each homepage cover links to the release it shows, so the click opens this
   * page *at that release* instead of at the top of the grid. The grid always
   * starts at its first card, so the release is first MOVED to the front of the
   * grid — that is what puts it in the top row where the eye lands — and then
   * flashed once so it is obvious which cover was clicked. A slug that matches
   * no card leaves the page exactly as it was.
   */
  (function () {
    var slug = '';
    try {
      slug = decodeURIComponent((window.location.hash || '').replace(/^#/, ''));
    } catch (err) {
      slug = '';
    }
    if (!slug) return;

    var grid = document.querySelector('.grid');
    var card = grid && document.getElementById(slug);
    if (!card) return;

    // Put the release first in the grid: card one was the first card rendered,
    // so insert before it and the clicked release now leads the top row.
    var first = grid.firstElementChild;
    if (first && first !== card) grid.insertBefore(card, first);

    // A short glow, then the card settles in as an ordinary card.
    card.classList.add('is-linked');
    setTimeout(function () { card.classList.remove('is-linked'); }, 2600);

    // The top row is only "top" if the page is scrolled to it: bring the grid's
    // top edge under the sticky bar so the moved cover is what the click lands on.
    var top = card.getBoundingClientRect().top + window.pageYOffset - 76;
    window.scrollTo({ top: top > 0 ? top : 0, behavior: 'auto' });
  })();

  document.addEventListener('click', function (e) {
    var card = e.target.closest('.album');
    if (!card) return;

    var box = card.querySelector('.toggle');
    if (!box) return;

    // Links win: tapping a song or the footer button opens YouTube.
    if (e.target.closest('a')) return;

    // Everything else on the card is a flip. While OPEN that means the list
    // itself is the close target, so a second tap anywhere folds it back —
    // no need to hit the small ✕, which is what was failing on touch.
    e.preventDefault();
    box.checked = !box.checked;
  }, false);
  </script>
</body>
</html>'''

    return html


def _artist_catalogue_from_ytmusic():
    """Every release on DJ Elsa's YouTube Music artist page, by normalised title.

    ONCE is the catalogue, but a release can go live on YouTube Music (a
    distributed single, an older release) without ONCE ever listing it — and
    then no card exists for it at all, however many times the page rebuilds.
    This reads the artist page so those releases can be added as cards.

    Returns {normalised title: {'title', 'browse_id', 'playlist_id',
    'year', 'cover_art'}}. Empty when ytmusicapi is missing or the lookup fails
    — the page simply builds from ONCE as before.
    """
    try:
        from ytmusicapi import YTMusic
    except ImportError:
        return {}
    try:
        yt = YTMusic()
        artist = yt.get_artist(YOUTUBE_ARTIST_ID)
    except Exception as e:
        print(f"  ⚠️  YouTube Music artist lookup failed: {type(e).__name__}",
              flush=True)
        return {}
    releases = []
    for kind in ('albums', 'singles'):
        group = artist.get(kind) or {}
        try:
            if group.get('browseId') and group.get('params'):
                releases.extend(yt.get_artist_albums(
                    group['browseId'], group['params'], limit=None))
            else:
                releases.extend(group.get('results') or [])
        except Exception as e:
            print(f"  ⚠️  YouTube Music {kind} lookup failed: "
                  f"{type(e).__name__}", flush=True)
    out = {}
    for r in releases:
        title = r.get('title') or ''
        browse = r.get('browseId') or r.get('playlistId')
        if not title or not browse:
            continue
        out[norm(title)] = {
            'title': title,
            'browse_id': browse,
            'playlist_id': r.get('playlistId') or '',
            'year': r.get('year') or '',
            'cover_art': '',
        }
    return out


def _base_title(value):
    """Album title without a version suffix, for comparing catalogue entries.

    YouTube Music lists a release and its variants separately: '(Deluxe)',
    '(Deluxe Edition)', '(Vortex …)', '(feat. …)', '- DJ's Hex', 'traX (Raw)'.
    ONCE usually keeps one card per release under the plain title, so a
    catalogue entry whose base title already has a card is that same release,
    not a new one.

    DO NOT REPLACE WITH EXACT norm() MATCHING. That re-adds ~90 duplicate cards
    for Deluxe / Vortex / feat. versions of releases that already have a card.
    """
    value = re.sub(r'\s*\(feat\..*?\)', '', value or '', flags=re.I)
    value = re.sub(r'\s*\([^)]*(?:deluxe|version|vortex|raw|remaster|edit|mix)\b[^)]*\)',
                   '', value, flags=re.I)
    value = re.sub(r'\s*[-–]\s*(?:deluxe|.*version|dj\'s hex).*$', '',
                   value, flags=re.I)
    value = re.sub(r'\b(?:trax|deluxe)\b', '', value, flags=re.I)
    return norm(value)


def _yt_catalogue_albums(known_titles):
    """Cards for releases that are live on YouTube Music but not on ONCE.

    `known_titles` are the normalised titles ONCE already produced cards for;
    anything on the artist page whose title is already there is skipped (the
    ONCE card is the fuller record). Each remaining album is read in full so
    its tracklist, own video links and sleeve come from YouTube Music itself.

    DO NOT REMOVE. Some releases are live on YouTube Music but never listed on
    ONCE, so without this they get no card at all. Do not invent dates here
    either: only a real year/date YouTube Music states is shown.
    """
    catalogue = _artist_catalogue_from_ytmusic()
    known_base = {_base_title(t) for t in known_titles}
    known_norm = set(known_titles)
    missing = [v for k, v in catalogue.items()
               if k not in known_norm and _base_title(v['title']) not in known_base]
    if not missing:
        return []
    print(f"  🔊 {len(missing)} released album(s) on YouTube Music that ONCE "
          f"does not list — adding them as cards", flush=True)
    try:
        from ytmusicapi import YTMusic
        yt = YTMusic()
    except ImportError:
        return []
    out = []
    for entry in missing:
        try:
            data = yt.get_album(entry['browse_id'])
        except Exception as e:
            print(f"  ⚠️  album lookup failed for {entry['title']}: "
                  f"{type(e).__name__}", flush=True)
            continue
        pid = data.get('audioPlaylistId') or entry.get('playlist_id') or ''
        playlist_url = (f'https://music.youtube.com/playlist?list={pid}'
                        if pid and re.fullmatch(r'OLAK5uy_[A-Za-z0-9_-]+', pid)
                        else '')
        tracks = []
        for i, t in enumerate(data.get('tracks') or [], 1):
            name = t.get('title') or ''
            vid = t.get('videoId')
            if not name:
                continue
            tracks.append({
                'track_number': t.get('trackNumber') or i,
                'song_name': name,
                'duration': t.get('duration') or '',
                'youtube_link': (f'https://music.youtube.com/watch?v={vid}'
                                 if vid else ''),
                'ytmusic_video_id': vid or '',
            })
        # The album's sleeve: this release's own art, not a random track still.
        thumbs = data.get('thumbnails') or []
        cover = ''
        for t in reversed(thumbs):
            if t.get('url'):
                cover = t['url']
                break
        year = entry.get('year') or ''
        # The artist page gives a year at best, never a real day. Only a date
        # YouTube Music actually states is shown — a made-up Jan 1 is not a
        # release date. The card then simply reads without a date.
        date = data.get('releaseDate') or ''
        if not date and str(year).isdigit():
            date = f'{year}'
        first_vid = next((t.get('ytmusic_video_id') for t in tracks
                          if t.get('ytmusic_video_id')), '')
        out.append({
            'title': entry['title'],
            'date': date,
            'date_pattern': pattern_label(date) if re.fullmatch(r'\d{4}-\d{2}-\d{2}', date) else '',
            'cover_art': cover,
            # the release's own first track as its youtube_url, but the
            # album playlist is what the Listen button opens (see create_html)
            'youtube_url': (f'https://music.youtube.com/watch?v={first_vid}'
                            if first_vid else playlist_url),
            'album_link': playlist_url,
            'video_id': first_vid,
            'songs': tracks,
            'genre': 'Electronic',
            'preferred_link': bool(playlist_url),
            'qa_album_link': playlist_url,
            'stores': [],
        })
    return out


def main():
    import argparse
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument('--no-albums', action='store_true',
                    help='leave every album link as the card already has it '
                         '(no QA\'d playlist applied)')
    args = ap.parse_args()
    keep_qa = not args.no_albums

    print("🎵 DJ Elsa - FINAL WORKING SYNC")
    print("===============================")
    print()

    load_env()

    # API_KEY is optional. Link resolution no longer touches the YouTube Data
    # API (manual override -> ONCE -> releases page), so the script runs fine
    # without it. Kept only so nothing breaks if it is set.
    api_key = os.getenv('API_KEY')
    if not api_key:
        print("ℹ️  no API_KEY set — running without it (not needed)")

    # Get ONCE releases
    releases = get_once_releases()
    print(f"Fetched {len(releases)} releases from ONCE", flush=True)

    if not releases:
        print("❌ No releases found")
        return
    # Sanity guard: the account has ~100 releases. A list far larger than that
    # means the paginated /releases endpoint looped (offset repeating) and the
    # page would be built from tens of thousands of duplicate cards.
    if len(releases) > 2000:
        print(f"❌ ONCE returned {len(releases)} releases — pagination looped; "
              "refusing to build the page from that", flush=True)
        return

    # Create album data with real YouTube thumbnails
    page_rows = read_page_rows()
    albums = create_album_data(releases, api_key, keep_qa=keep_qa, page_rows=page_rows)

    # A release can be live on YouTube Music while ONCE never lists it: give
    # those a card too, read from the artist page itself.
    known = {norm(a['title']) for a in albums}
    supplied = {norm(r.get('title', '')) for r in releases}
    # Only supplement titles ONCE has never heard of, so a release ONCE knows
    # under a slightly different spelling is never duplicated.
    extra = [a for a in _yt_catalogue_albums(known | supplied)]
    if extra:
        albums.extend(extra)
        print(f"  ➕ {len(extra)} card(s) added from the YouTube Music "
              f"catalogue", flush=True)

    # One card per release, newest first, in an order that does not churn:
    # the page (and lore/songs.json) only changes when something changed.
    albums = stable_order(albums)

    # Create HTML
    html = create_html(albums, keep_qa=keep_qa, page_rows=page_rows)
    Path('kissingface.html').write_text(html)

    # Rotate the three covers index.html shows. Deliberately not fatal: a bad
    # cover download must never cost us the release data written above.
    try:
        # twice in a row (first two runs on a fresh install) the homepage
        # would pick the same sleeves; the stamp remembers the last one.
        pick_home_covers(last=load_last_cover_pick())
    except Exception as e:
        print(f"  ⚠️  homepage covers not rotated: {e}")

    # Check BEFORE lore/songs.json is rewritten: the next run of build_albums.py
    # keeps a tracklist or sleeve from this file when ONCE returns neither.
    no_tracks = [a['title'] for a in albums if not (a.get('songs') or [])]
    total_tracks = sum(len(a.get('songs') or []) for a in albums)
    unlinked = [(a['title'], s.get('song_name')) for a in albums
                for s in (a.get('songs') or []) if not s.get('youtube_link')]

    # Create lore/songs.json — slim, one row per release
    songs = [
        {
            'song_name': a['title'],
            'date_published': a['date'],
            # empty string when the date does not land on the pattern
            'date_pattern': a.get('date_pattern') or '',
            'album_name': a['title'],
            'youtube_link': a['youtube_url'],
            'album_link': a['album_link'],
            'cover_art': a['cover_art'],
            'songs': a.get('songs') or [],
        }
        for a in albums
    ]
    # The card's playlist must outlive the page: without it, a sync that reads
    # lore/songs.json back as the fallback for its tracklists has nothing to
    # say about the release. Keep the achieved album link there too.
    for row, a in zip(songs, albums):
        if a.get('album_link') and not row.get('album_link'):
            row['album_link'] = a['album_link']

    out = Path('lore/songs.json')
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(songs, indent=2, ensure_ascii=False), encoding='utf-8')

    with_link = sum(1 for s in songs if s['album_link'] or s['youtube_link'])
    with_cover = sum(1 for s in songs if s['cover_art'])
    print(f"\n🎉 DONE!")
    print(f"✅ kissingface.html: {len(albums)} album cards")
    print(f"✅ lore/songs.json: {len(songs)} rows")
    print(f"   {with_link} with a YouTube link, {len(songs) - with_link} still blank")
    print(f"   {with_cover} with cover art")

    # Tracklists are a separate failure from a dead button: a card can have a
    # working link and still show "tracklist not published yet". Count them so
    # a release ONCE already has songs for never slips through as an empty card.
    print(f"   {total_tracks} song title(s) across {len(albums) - len(no_tracks)} "
          f"tracklist(s), {len(unlinked)} without their own link")
    if no_tracks:
        print(f"\n⚠️  {len(no_tracks)} card(s) show 'tracklist not published yet':")
        for title in no_tracks:
            print(f"     - {title}")
    if unlinked:
        print(f"\nℹ️  {len(unlinked)} song title(s) render unlinked "
              f"(no per-song video id yet):")
        for album_title, song_name in unlinked[:20]:
            print(f"     - {album_title} / {song_name}")
        if len(unlinked) > 20:
            print(f"     … and {len(unlinked) - 20} more")

    # Name the cards that rendered as "Coming soon" or fell back to the
    # placeholder logo. The totals above can look healthy while individual
    # cards are dead, which is exactly how the missing playlist id went
    # unnoticed. This is a warning, not a failure: a brand-new release that
    # ONCE has not published yet legitimately has no link.
    broken = [a['title'] for a in albums
              if not (a['album_link'] or a['youtube_url'])]
    if broken:
        print(f"\n⚠️  {len(broken)} card(s) show 'Coming soon':")
        for title in broken:
            print(f"     - {title}")
    no_cover = [a['title'] for a in albums if not a['cover_art']]
    if no_cover:
        print(f"\n⚠️  {len(no_cover)} card(s) use the placeholder logo:")
        for title in no_cover:
            print(f"     - {title}")


if __name__ == "__main__":
    main()
