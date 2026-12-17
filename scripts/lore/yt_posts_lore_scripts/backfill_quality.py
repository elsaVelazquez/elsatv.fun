#!/usr/bin/env python3
"""
backfill_quality.py — settle the readings that are noise, without reading or
paying for anything again.

    venv/bin/python scripts/lore/yt_posts_lore_scripts/backfill_quality.py
    venv/bin/python scripts/lore/yt_posts_lore_scripts/backfill_quality.py --dry-run

Reads  lore/YTelsaTVposts/index.json
       lore/YTelsaTVposts/ocr.json          tesseract pass 1
       lore/YTelsaTVposts/ocr_extra.json    tesseract multi-pass
       lore/YTelsaTVposts/llm_text.json     vision model
Writes lore/YTelsaTVposts/quality.json

Three things, all deterministic and all free:

  1. TUMBLEWEED. A tesseract reading with fewer than a few real words in it
     ("RFs / Ay hy / 2 Se SH") is not text, it is a guess at a photo's texture.
     Once the vision model has read that same image and kept its reading, the
     noise is marked `superseded` — truthfully, since backfill_quality.py does
     not touch the OCR files, it records which readings the page should trust.
     Tesseract is deterministic: re-reading those images would write the same
     noise again, so they are never queued for a second local pass.

  2. THE FIGURES. After that, `X.png 4 posts, 1 image(s), 250 of 1,910 images
     with vision text` means what it says — and compares, apples to apples, the
     images that HAVE a vision reading with the images that have NO usable
     reading from tesseract:

         ok     a real reading, from vision and/or tesseract
         noise  only a vision reading stands, tesseract was noise
         none   no usable reading from anywhere yet

     So "OK" being equal to "with vision text" is the truth on a page where the
     only real reader was the vision model — not a contradiction.

  3. The exact command for the images that still have no usable reading.

Everything it decides goes to quality.json; days.json and posts.html are
rebuilt by the steps that follow, so the page and this report agree. Idempotent:
running it twice changes nothing.
"""
import argparse
import re
import sys
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from lore_io import read_json, read_json_images, write_json_atomic_if_changed  # noqa: E402

ROOT = Path('lore/YTelsaTVposts')
INDEX = ROOT / 'index.json'
OCR = ROOT / 'ocr.json'
OCR_EXTRA = ROOT / 'ocr_extra.json'
LLM_TEXT = ROOT / 'llm_text.json'
OUT = ROOT / 'quality.json'

# Same rule sync_posts.py and ocr_engine.py use: a word counts when it is three
# letters or more, or one of the handful of real short words english is made of.
WORD = re.compile(r"[A-Za-z']{2,}")
SHORT_WORDS = frozenset(
    'a am an and as at be by do for go he if in is it me my no not of ok on or '
    'so to up us we you the'.split())
MIN_WORDS = 4          # below this a reading is noise, whatever it looks like


def words(text: str) -> int:
    """Real english words in one reading — the same count the sync uses."""
    if not isinstance(text, str):
        return 0
    return sum(1 for w in WORD.findall(text)
               if len(w) >= 3 or w.lower() in SHORT_WORDS)


def archive_images(index) -> list[str]:
    """Every image that belongs to a post, oldest post first, de-duplicated."""
    seen, out = set(), []
    for post in index.get('posts', []):
        for name in post.get('image_files') or []:
            if name not in seen:
                seen.add(name)
                out.append(name)
    return out


def local_text(rec, field: str) -> str:
    """One tesseract reading, whatever shape the record has."""
    if not isinstance(rec, dict):
        return ''
    return rec.get(field) or rec.get('extra_text') or ''


def vision_text(rec) -> str:
    """One vision reading, whatever shape the record has."""
    return rec.get('text', '') if isinstance(rec, dict) else ''


def classify(used, ocr, extra, llm):
    """{image: 'ok' | 'noise' | 'none'} and the list of readings superseded."""
    status, superseded = {}, {}
    for name in used:
        vision = vision_text(llm.get(name))
        vision_ok = words(vision) >= 1
        local_ok = {label: words(local_text(rec, field)) >= MIN_WORDS
                    for label, rec, field in (
                        ('pass 1', ocr.get(name), 'text'),
                        ('multi-pass', extra.get(name), 'ocr_extra'))}
        if any(local_ok.values()):
            status[name] = 'ok'
        elif vision_ok:
            # The vision reading is the record; the tesseract noise is kept on
            # disk but marked, so nothing ever queues it again.
            status[name] = 'noise'
            for label, ok in local_ok.items():
                if not ok and (ocr if label == 'pass 1' else extra).get(name):
                    superseded.setdefault(name, []).append(label)
        else:
            status[name] = 'none'
    return status, superseded


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split('\n\n')[0])
    ap.add_argument('--dry-run', action='store_true',
                    help='report only; write nothing')
    args = ap.parse_args(argv)

    index = read_json(INDEX, {}) or {}
    ocr = read_json_images(OCR)
    extra = read_json_images(OCR_EXTRA)
    llm = read_json_images(LLM_TEXT)
    used = archive_images(index)
    if not used:
        raise SystemExit(f'no images in {INDEX} — run sync_posts.py first')

    status, superseded = classify(used, ocr, extra, llm)
    counts = {k: sum(1 for v in status.values() if v == k)
              for k in ('ok', 'noise', 'none')}
    vision = [n for n in used if vision_text(llm.get(n)).strip()]
    none = [n for n in used if status[n] == 'none']

    payload = {
        'generated_at': datetime.now().isoformat(timespec='seconds'),
        'images': len(used),
        'with_vision': len(vision),
        'ok': counts['ok'],
        'noise': counts['noise'],
        'none': counts['none'],
        'status': status,
        'superseded': superseded,
    }
    changed = False if args.dry_run else write_json_atomic_if_changed(OUT, payload)

    print(f'→ {len(used)} image(s) in the archive')
    print(f'   ok     {counts["ok"]:>5}  a real reading (vision and/or tesseract)')
    print(f'   noise  {counts["noise"]:>5}  vision reading stands; tesseract was '
          f'noise ({sum(len(v) for v in superseded.values())} reading(s) marked)')
    print(f'   none   {counts["none"]:>5}  no usable reading yet')
    print(f'   vision {len(vision):>5}  of {len(used)} image(s) have a vision '
          'reading')
    if args.dry_run:
        print('\n(dry run — quality.json not written)')
    else:
        print(f'\n→ {OUT}  ({"updated" if changed else "unchanged"})')
    if none:
        print(f'\n   {len(none)} image(s) still need the vision model '
              f'(~${len(none) * 0.006:.2f}). Any sync queues exactly these:')
        print('     venv/bin/python scripts/lore/yt_posts_lore_scripts/sync_posts.py')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
