#!/usr/bin/env python3
"""
build_albums.py — album-level view of the discography.

Writes lore/albums.json:

    {
      "generated_at": "2026-11-13T…",
      "album_count": 78,
      "albums": [
        {
          "album_name": "Puppets",
          "date_published": "2026-10-24",
          "youtube_link": "https://www.youtube.com/watch?v=Zi0UoWCs9Qk&list=OLAK5uy_…",
          "album_link": "https://music.youtube.com/playlist?list=OLAK5uy_…",
          "cover_art": "https://i.ytimg.com/vi/Zi0UoWCs9Qk/hqdefault.jpg",
          "songs": [
            {"track_number": 1, "song_name": "Spiral's Lei Line Bend", "duration": "7:02"},
            …
          ]
        }
      ]
    }

Sources, same precedence as FINAL_SYNC.py:
    lore/manual_links.json   album_link (authoritative, has the OLAK5uy_ id)
    lore/yt_link_cache.json  track link + cover, already resolved
    ONCE  /releases/{id}     the tracklist
    scrape @elsavelaz/releases  album playlist for anything manual missed

    venv/bin/python build_albums.py
"""
import json
import os
import re
import time
from datetime import datetime, timezone
from pathlib import Path

import requests

from pattern_dates import label as pattern_label, pick as date_pick

MANUAL_FILE = Path('lore/manual_links.json')
CACHE_FILE = Path('lore/yt_link_cache.json')
TRACKS_FILE = Path('lore/tracks_cache.json')
# QA'd album + per-song links, written by collect_music_links.py. This script
# only reads it when deciding the album link (see main).
ENRICHED_FILE = Path('lore/music_links_enriched.json')
# release_date lives only on the per-release endpoint; cached so the nightly
# run makes one extra call per release instead of one per render.
RELEASE_FILE = Path('lore/release_cache.json')
OUT = Path('lore/albums.json')

RELEASES_URL = 'https://www.youtube.com/@elsavelaz/releases'
UA = ('Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 '
      '(KHTML, like Gecko) Chrome/120.0 Safari/537.36')


def load_env():
    if os.path.exists('.env'):
        with open('.env') as f:
            for line in f:
                if line.strip() and not line.startswith('#'):
                    key, value = line.strip().split('=', 1)
                    os.environ[key] = value


def norm(s):
    s = (s or '').replace('\u200b', '').replace(
        '\u200c', '').replace('\u200d', '')
    return re.sub(r'[^a-z0-9]', '', s.lower())


def load_enriched():
    """{'normalised album': {'album_link': …}} from music_links_enriched.json.

    Read for the album playlist only, exactly as FINAL_SYNC.py reads it, so the
    two scripts pick the same link for the same release. A missing file is fine.
    """
    data = load_json(ENRICHED_FILE, {})
    out = {}
    for a in data.get('albums') or []:
        title = a.get('album_name') or ''
        if title:
            out[norm(title)] = a.get('youtubemusic_album_link') or ''
    return out


def video_id(url):
    m = re.search(r'[?&]v=([A-Za-z0-9_-]{11})', url or '')
    return m.group(1) if m else None


def playlist_id(url):
    m = re.search(r'[?&]list=(OLAK5uy_[A-Za-z0-9_-]+)', url or '')
    return m.group(1) if m else None


def as_album_url(url):
    """Turn any watch?v=…&list=OLAK5uy_… into the canonical playlist URL."""
    pid = playlist_id(url)
    return f'https://music.youtube.com/playlist?list={pid}' if pid else ''


def duration(seconds):
    if not seconds:
        return ''
    return f'{seconds // 60}:{seconds % 60:02d}'


def load_json(path, default):
    if not path.exists():
        return default
    try:
        return json.loads(path.read_text())
    except Exception:
        return default


# --------------------------------------------------------------------------- #
def get_releases(pat):
    headers = {'Authorization': f'Bearer {pat}',
               'Content-Type': 'application/json'}
    out, offset = [], 0
    while True:
        r = requests.get(f'https://once.app/v1/releases?limit=100&offset={offset}',
                         headers=headers, timeout=60)
        r.raise_for_status()
        data = r.json()
        out.extend(data.get('releases') or [])
        if data.get('nextOffset') is None:
            break
        offset = data['nextOffset']
    return out


def get_release(release_id, pat, retries=4):
    """Full release record. Cached in lore/release_cache.json.

    The list endpoint omits `release_date` (it comes back None), so the date a
    release actually goes live is only available here.
    """
    cache = load_json(RELEASE_FILE, {})
    cached = cache.get(release_id)
    if cached and cached.get('release_date'):
        return cached

    headers = {'Authorization': f'Bearer {pat}',
               'Content-Type': 'application/json'}
    for attempt in range(retries):
        try:
            r = requests.get(f'https://once.app/v1/releases/{release_id}',
                             headers=headers, timeout=60)
            if r.status_code == 429:
                time.sleep(15 * (attempt + 1))
                continue
            r.raise_for_status()
            rel = r.json().get('release') or {}
            rel = {k: rel.get(k) for k in
                   ('release_date', 'original_release_date', 'created_at',
                    'first_distributed_at', 'status')}
            cache[release_id] = rel
            RELEASE_FILE.parent.mkdir(parents=True, exist_ok=True)
            RELEASE_FILE.write_text(json.dumps(
                cache, indent=1, ensure_ascii=False))
            return rel
        except Exception as e:
            if attempt == retries - 1:
                print(f'  ⚠️  release detail failed for {release_id}: {e}')
            else:
                time.sleep(5 * (attempt + 1))
    return {}


def date_published(rel, detail):
    """The date the lore shows for a release.

    ONCE records several real dates per release, and they need not agree:
    `release_date` is the scheduled go-live day, `created_at` the day it was
    submitted, `first_distributed_at` the day delivery began.

    The 0/3/6/9 pattern decides which of those to show: the scheduled date wins
    when it lands on the pattern, otherwise the first of the others that does.
    When none of them land (many releases genuinely don't), it falls back to
    `release_date` — the scheduled date is always the default answer.

    Order is therefore release_date first, then the alternates, so `pick()`
    only ever moves off release_date when that date misses AND another real
    date hits. No date is invented or adjusted.
    """
    candidates = (detail.get('release_date'),
                  detail.get('original_release_date'),
                  detail.get('first_distributed_at'),
                  rel.get('first_distributed_at'),
                  rel.get('created_at'))
    return date_pick(candidates)


def get_tracks(release_id, pat, retries=4):
    """Tracklist for one release. Cached in lore/tracks_cache.json.

    A cached list is reused when it has the per-song link key and at least one
    link. It is re-fetched when it predates that key or holds no links at all: a
    release first read while still "submitted" caches empty links, and treating
    that as final meant it could never gain them, however long it had been live.

    An EMPTY result never replaces a non-empty cache. ONCE returns no tracks for
    a release it has not published yet; writing that over a real tracklist is
    how a good one gets destroyed by a routine sync. When the fetch is empty the
    cached copy (if any) is returned instead, so the card keeps its songs.
    """
    cache = load_json(TRACKS_FILE, {})
    cached = cache.get(release_id)
    if cached and all('youtube_link' in t for t in cached) \
            and any(t.get('youtube_link') for t in cached):
        return cached

    headers = {'Authorization': f'Bearer {pat}',
               'Content-Type': 'application/json'}
    for attempt in range(retries):
        try:
            r = requests.get(f'https://once.app/v1/releases/{release_id}',
                             headers=headers, timeout=60)
            if r.status_code == 429:
                time.sleep(15 * (attempt + 1))
                continue
            r.raise_for_status()
            tracks = []
            for t in (r.json().get('tracks') or []):
                vid = t.get('ytmusic_video_id')
                tracks.append({
                    'track_number': t.get('track_number') or 0,
                    'song_name': t.get('title') or '',
                    'duration': duration(t.get('duration')),
                    # direct link to this song, from ONCE's per-track video id
                    'youtube_link': (f'https://music.youtube.com/watch?v={vid}'
                                     if vid else ''),
                    # kept so the artwork can be built from a real video id
                    'ytmusic_video_id': vid or '',
                })
            tracks.sort(key=lambda t: t['track_number'])
            if not tracks:
                # ONCE knows the release but not its tracks yet. Keep whatever
                # we already had rather than overwriting it with nothing.
                return cached or []
            cache[release_id] = tracks
            TRACKS_FILE.parent.mkdir(parents=True, exist_ok=True)
            TRACKS_FILE.write_text(json.dumps(
                cache, indent=1, ensure_ascii=False))
            return tracks
        except Exception as e:
            if attempt == retries - 1:
                print(f'  ⚠️  tracklist failed for {release_id}: {e}')
            else:
                time.sleep(5 * (attempt + 1))
    return cached or []


def scrape_albums():
    """{"normalised title": {"playlist_id": …}} from the public releases page."""
    try:
        r = requests.get(RELEASES_URL, headers={'User-Agent': UA}, timeout=60)
        r.raise_for_status()
    except Exception as e:
        print(f'  ⚠️  could not scrape releases page: {e}')
        return {}

    html = r.text
    found = {}

    def add(title, playlist):
        title = re.sub(r'\\u([0-9a-fA-F]{4})',
                       lambda m: chr(int(m.group(1), 16)), title)
        found[norm(title.replace('&amp;', '&'))] = playlist

    for card in html.split('<ytd-rich-item-renderer')[1:]:
        m = re.search(
            r'title="([^"]+)" href="[^"]*list=(OLAK5uy_[A-Za-z0-9_-]+)', card)
        if m:
            add(m.group(1), m.group(2))

    if not found:
        for chunk in html.split('"playlistRenderer":{')[1:]:
            pid = re.search(r'"playlistId":"(OLAK5uy_[A-Za-z0-9_-]+)"', chunk)
            name = re.search(r'"title":\{"simpleText":"([^"]+)"', chunk) or \
                re.search(r'"title":\{"runs":\[\{"text":"([^"]+)"', chunk)
            if pid and name:
                add(name.group(1), pid.group(1))

    print(f'  📄 releases page: {len(found)} albums')
    return found


# --------------------------------------------------------------------------- #
def main():
    load_env()
    pat = os.getenv('ONCE_PAT')
    if not pat:
        raise SystemExit('ONCE_PAT not found in .env')

    manual = {norm(k): v for k, v in load_json(MANUAL_FILE, {}).items()
              if not k.startswith('_')}
    cache = load_json(CACHE_FILE, {})
    enriched = load_enriched()
    # What the last run of this script resolved for each album, so a release
    # that comes back empty from ONCE on one run does not lose the date and
    # links it already had: the card would flip back to "Coming soon".
    previous = {norm(a.get('album_name')): a
                for a in (load_json(OUT, {}).get('albums') or [])}
    # release id -> songs / track artwork from lore/songs.json, the page's own
    # rows. Read before songs.json is rewritten, as a last place to find a song
    # list or a sleeve when ONCE returns neither for a release.
    catalog, tracks_by_id = {}, {}
    for row in load_json(Path('lore/songs.json'), []) or []:
        if not isinstance(row, dict):
            continue
        key = norm(row.get('album_name') or row.get('song_name'))
        if key and row.get('album_link'):
            catalog.setdefault(key, {})
            catalog[key].setdefault('album_link', row['album_link'])
        if key and row.get('cover_art'):
            catalog.setdefault(key, {})
            catalog[key].setdefault('cover_art', row['cover_art'])
        if key and row.get('songs'):
            catalog.setdefault(key, {})
            catalog[key].setdefault('songs', row['songs'])
        rid_row = row.get('release_id')
        if rid_row and row.get('songs'):
            tracks_by_id.setdefault(rid_row, row['songs'])

    releases = get_releases(pat)
    print(f'{len(releases)} releases on ONCE')

    scraped = scrape_albums()

    albums = []
    for i, rel in enumerate(releases, 1):
        rid, title = rel['id'], rel.get('title', '')
        known = cache.get(rid, {})
        over = manual.get(norm(title), {})

        # Album playlist: manual first, then the QA'd lookup, then the cache,
        # then the scraped page. Same precedence as FINAL_SYNC.py, so a release
        # ONCE links to YouTube Music is not written here as "Coming soon".
        album_url = over.get('album_link') or ''
        if not album_url:
            album_url = enriched.get(norm(title)) or ''
        if not album_url:
            album_url = as_album_url(known.get('youtube_url'))
        if not album_url:
            pid = scraped.get(norm(title))
            album_url = f'https://music.youtube.com/playlist?list={pid}' if pid else ''

        old = previous.get(norm(title)) or {}
        keep = catalog.get(norm(title)) or {}
        # A release ONCE answered nothing for on this run (a timeout looks like
        # "no link") keeps the link it already had, instead of flipping back to
        # "Coming soon".
        album_url = album_url or old.get('album_link') or ''
        track_url = (over.get('youtube_link') or known.get('youtube_url')
                     or old.get('youtube_link')
                     or as_album_url(old.get('album_link')) or '')

        # song name -> direct track URL, when we already know it
        by_title = {norm(v.get('title')): v.get('youtube_url')
                    for v in cache.values() if v.get('youtube_url')}

        songs = get_tracks(rid, pat)
        # Only fill songs ONCE gave no video id for. Overwriting unconditionally
        # threw away every link get_tracks had just fetched.
        for s in songs:
            if not s.get('youtube_link'):
                s['youtube_link'] = by_title.get(norm(s['song_name']), '')
        if not songs:
            # ONCE returned no tracklist for a release it already listed (a
            # timeout answers the same way). Keep the songs we had instead of
            # rewriting the album as "tracklist not published yet".
            songs = keep.get('songs') or tracks_by_id.get(rid) or []

        # Cover art is the RELEASE's own sleeve. That is the QA'd square image
        # when the lookup has one; otherwise the thumbnail of the release's own
        # video (track_url / album_url), which is the artwork YouTube shows for
        # it. Never a random track's still: that is a different picture.
        # A release with neither keeps no cover and the page shows the logo.
        cover = keep.get('cover_art') or ''
        if not cover:
            vid = video_id(track_url) or video_id(album_url)
            if not vid:
                # the releases page's own video for this release, then a video
                # ONCE already gave us for it — the card's artwork before it
                # was live
                vid = (scraped.get(norm(title)) or {}).get('video_id') or ''
            if not vid:
                m = re.search(r'/vi/([A-Za-z0-9_-]{11})', known.get('cover_art') or '')
                vid = m.group(1) if m else ''
            cover = f'https://i.ytimg.com/vi/{vid}/hqdefault.jpg' if vid else ''

        # A track's still is NOT the album art (see above). Only keep a video
        # thumbnail that was deliberately stored as this album's cover last run.
        old_cover = old.get('cover_art') or ''
        if not cover and ('ytimg' in old_cover or 'scdn.co' in old_cover):
            cover = old_cover

        print(f'[{i}/{len(releases)}] {title[:44]:44} {len(songs)} song(s)')

        published = (date_published(rel, get_release(rid, pat))
                     or old.get('date_published') or '')

        albums.append({
            'album_name': title,
            # release_date, not created_at: the card shows the day it goes live
            'date_published': published,
            # A label derived from that real date — never a replacement for it.
            'date_pattern': pattern_label(published),
            'youtube_link': album_url or track_url,
            'album_link': album_url,
            'cover_art': cover,
            'songs': songs,
        })

    # Links collected in DJ_Elsa_YouTube_and_YouTube_Music_Links.json are the
    # most reliable we have. Only blanks are filled: anything ONCE or the
    # scrape already supplied keeps priority. Template, per the owner:
    # https://music.youtube.com/watch?v= + youtube_video_id
    dump_file = Path('DJ_Elsa_YouTube_and_YouTube_Music_Links.json')
    if dump_file.exists():
        try:
            dump_links = {}
            for d in json.loads(dump_file.read_text(encoding='utf-8')):
                vid = d.get('youtube_video_id') or ''
                if not vid:
                    continue
                dump_links[(norm(d.get('album_name')),
                            norm(d.get('song_name')))] = (
                    d.get('youtube_music_link')
                    or f'https://music.youtube.com/watch?v={vid}')
            filled = 0
            for a in albums:
                key = norm(a['album_name'])
                for s in a['songs']:
                    if s.get('youtube_link'):
                        continue
                    url = dump_links.get((key, norm(s['song_name'])))
                    if url:
                        s['youtube_link'] = url
                        filled += 1
            print(f'    + {filled} song link(s) filled from the link dump')
        except Exception as e:
            print(f'    ! link dump unreadable: {e}')

    albums.sort(key=lambda a: a['date_published'] or '', reverse=True)

    payload = {
        'generated_at': datetime.now(timezone.utc).isoformat(timespec='seconds'),
        'album_count': len(albums),
        'song_count': sum(len(a['songs']) for a in albums),
        'albums': albums,
    }
    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text(json.dumps(payload, indent=2,
                   ensure_ascii=False), encoding='utf-8')

    with_album = sum(1 for a in albums if a['album_link'])
    print(f'\n→ {OUT}')
    print(f'  {len(albums)} albums, {payload["song_count"]} songs')
    print(f'  {with_album} with an album playlist link')
    no_cover = [a['album_name'] for a in albums if not a['cover_art']]
    if no_cover:
        print(f'  {len(no_cover)} without a cover — the page shows the logo')
        for name in no_cover:
            print(f'     - {name}')


if __name__ == '__main__':
    main()
