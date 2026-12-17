#!/usr/bin/env python3
"""
recover_llm_text.py — rebuild llm_text.json from posts.html, or check it.

    venv/bin/python scripts/lore/yt_posts_lore_scripts/recover_llm_text.py --check
    venv/bin/python scripts/lore/yt_posts_lore_scripts/recover_llm_text.py --write

posts.html embeds every vision reading verbatim, under a
<div class="ocr llm"> block next to the image's alt="<file>". So the page is a
complete, already-committed copy of llm_text.json: if that JSON is ever lost or
truncated, the readings can be restored from the page with no API calls and no
re-reading — the text is the same text.

--check prints how many vision readings the page holds and how many the JSON
holds, and whether the JSON is missing any. --write adds every reading the JSON
does not already have (it never removes or overwrites one).
"""
import argparse
import html
import re
import sys
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from lore_io import read_json_images, write_json_atomic  # noqa: E402

PAGE = Path('posts.html')
OUT = Path('lore/YTelsaTVposts/llm_text.json')

FIGURE = re.compile(r'<figure class="shot">.*?</figure>', re.S)
ALT = re.compile(r'alt="([^"]+)"')
LLM = re.compile(r'<div class="ocr llm">.*?<span class="said">(.*?)</span></div>',
                 re.S)


def from_page(path: Path) -> dict[str, str]:
    """{image file: vision text} for every image the page shows with one."""
    found: dict[str, str] = {}
    for fig in FIGURE.findall(path.read_text(encoding='utf-8')):
        alt = ALT.search(fig)
        block = LLM.search(fig)
        if not alt or not block:
            continue
        text = html.unescape(block.group(1).replace('<br>', '\n'))
        found[html.unescape(alt.group(1))] = text
    return found


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split('\n\n')[0])
    mode = ap.add_mutually_exclusive_group()
    mode.add_argument('--check', action='store_true', help='report only')
    mode.add_argument('--write', action='store_true',
                      help='add the page readings the JSON is missing')
    args = ap.parse_args(argv)

    if not PAGE.exists():
        raise SystemExit(f'no {PAGE} — nothing to recover from')
    page = from_page(PAGE)
    have = read_json_images(OUT)
    missing = {k: v for k, v in page.items() if k not in have}

    print(f'posts.html: {len(page)} vision reading(s)')
    print(f'{OUT}: {len(have)} reading(s)')
    print(f'missing from the JSON: {len(missing)}')
    if not missing:
        return 0
    if not args.write:
        print('\n(dry: --write adds them; no API is called)')
        return 0

    merged = dict(have)
    merged.update(missing)
    write_json_atomic(OUT, {
        'generated_at': datetime.now().isoformat(timespec='seconds'),
        'model': 'gpt-4o-mini',
        'count': len(merged),
        'images': dict(sorted(merged.items())),
    })
    print(f'\n→ {OUT}  ({len(merged)} reading(s), +{len(missing)} restored)')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
