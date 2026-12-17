#!/usr/bin/env python3
"""
ocr_multi.py — a second, harsher OCR reading of each image, so the archive keeps
what the first pass missed.

    venv/bin/python scripts/lore/yt_posts_lore_scripts/ocr_multi.py                  # every image
    venv/bin/python scripts/lore/yt_posts_lore_scripts/ocr_multi.py --limit 20       # just a sample
    venv/bin/python scripts/lore/yt_posts_lore_scripts/ocr_multi.py --reocr          # redo everything
    venv/bin/python scripts/lore/yt_posts_lore_scripts/ocr_multi.py --only a.jpg,b.jpg  # just these

Reads  lore/YTelsaTVposts/images/*.jpg
       lore/YTelsaTVposts/ocr.json         the first pass, to de-duplicate against
Writes lore/YTelsaTVposts/ocr_extra.json   (adds to what is already there)

Why: text drawn ON a photo (captions, usernames, stickers, burned-in subtitles)
is often light-on-dark, small, or on a busy background, and one tesseract pass
with one page-segmentation mode reads only part of it. This runs tesseract
several more ways — sparse text, light text on dark, an upscaled grayscale
copy, and then the top, middle, bottom and centre of the frame on their own,
each in both polarities — and keeps every line those passes found that the
first pass did not already have. Nothing is interpreted, summarised or
reworded: it is the same characters, read again more stubbornly.

The result is filed per image and later merged, under the key "ocr_text", into
the same block as the first pass, with the extra lines appended. The two
readings are kept separate in this file so that a re-run never loses either.

Safe to interrupt and re-run: images already present are skipped, and the file
is rewritten every SAVE_EVERY images so a kill loses in-flight work only.
"""
import argparse
import sys
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Callable, Iterable

from PIL import Image, ImageOps

sys.path.insert(0, str(Path(__file__).resolve().parent))

from lore_io import read_json_images, write_json_atomic          # noqa: E402
from ocr_engine import TESSERACT, LineDeduper, tesseract_text   # noqa: E402

ROOT = Path('lore/YTelsaTVposts')
IMAGES = ROOT / 'images'
BASE_OCR = ROOT / 'ocr.json'
OUT = ROOT / 'ocr_extra.json'

SAVE_EVERY = 25      # images between writes, so a kill loses little
TILE_PSM = '6'       # one uniform block: right for a caption sitting on a photo


# --------------------------------------------------------------------------- prep
def upscale_gray(im, factor=2, max_side=3200):
    """Grayscale at ~2x, but not past max_side — small text survives, memory does not blow."""
    im = im.convert('L')
    w, h = im.size
    scale = min(factor, max_side / max(w, h))
    if scale <= 1:
        return im
    return im.resize((int(w * scale), int(h * scale)), Image.LANCZOS)


def crop(im, box):
    """The `(x0, y0, x1, y1)` fraction-of-size box of an image, as a new image."""
    w, h = im.size
    x0, y0, x1, y1 = box
    return im.crop((int(w * x0), int(h * y0), int(w * x1), int(h * y1)))


def invert(im):
    """Light-on-dark reading: RGB inverted, as PIL's own invert requires."""
    return ImageOps.invert(im.convert('RGB'))


def upscale_inverted(im: Image.Image) -> Image.Image:
    """A tile in the other polarity, EXACTLY as the original loop built it.

    `upscale_gray(invert(region))`: the region is made RGB, inverted, and only
    then converted to L and upscaled. Inverting after the grayscale step instead
    looks equivalent but is not — LANCZOS resizes the three RGB channels with
    different rounding than a single L channel, and tesseract then reads
    measurably different text (proved on a real image while refactoring this).
    """
    return upscale_gray(invert(im))


# --------------------------------------------------------------------------- passes
@dataclass(frozen=True)
class Pass:
    """One transformation of the picture, ready to hand to tesseract.

    A `Reading` below picks the pixels (whole frame or a tile) and the order to
    read them in; a Pass only says *how* to render those pixels and *how* to
    segment them. Keeping the two apart is what lets the tile readings keep the
    order they always ran in.
    """
    name: str
    psm: str
    prepare: Callable[[Image.Image], Image.Image]

    def apply(self, im: Image.Image, name: str = 'image') -> str:
        """This pass's reading of `im`, as cleaned text ('' if nothing was found)."""
        return tesseract_text(self.prepare(im), psm=self.psm, name=name)


@dataclass(frozen=True)
class Reading:
    """A pass, aimed at a region: the unit actually run once per image.

    `region` is a fraction of the frame as `(x0, y0, x1, y1)`; None is the whole
    picture. `key` is the name recorded in ocr_extra.json's `passes` list — it
    is deliberately not the pass name, because an inverted tile reading was never
    listed separately and existing records must stay comparable.
    """
    key: str
    pass_: Pass
    region: tuple[float, float, float, float] | None = None

    def apply(self, im: Image.Image, name: str = 'image') -> str:
        source = im if self.region is None else crop(im, self.region)
        return self.pass_.apply(source, name)


# The whole-frame readings.
#   sparse = no layout assumptions, whole picture — floating captions
#   dark   = white letters on a dark photo, inverted first
#   big    = grayscale, upscaled — small text
WHOLE_FRAME: tuple[Reading, ...] = (
    Reading('sparse', Pass('sparse', '11', lambda im: im)),
    Reading('dark', Pass('dark', '6', invert)),
    Reading('big', Pass('big', '3', upscale_gray)),
)

# Tiles: text that is added ON TOP of a screenshot (a caption, a note, a
# sticker) usually sits in one part of the frame, and a whole-image pass reads
# the busy screenshot behind it better than the caption. Reading each region on
# its own gives that caption a clean, unobstructed pass. (key, x0, y0, x1, y1)
TILES: tuple[tuple[str, float, float, float, float], ...] = (
    ('top', 0.0, 0.0, 1.0, 0.40),
    ('middle', 0.0, 0.28, 1.0, 0.74),
    ('bottom', 0.0, 0.60, 1.0, 1.0),
    ('center', 0.15, 0.30, 0.85, 0.80),
)

# A caption can be dark-on-light or light-on-dark, so every tile is read both
# ways: upscaled grayscale first, then the same tile inverted.
TILE_READINGS: tuple[Reading, ...] = tuple(
    Reading(key, Pass(key, TILE_PSM, prepare), (x0, y0, x1, y1))
    for key, x0, y0, x1, y1 in TILES
    for prepare in (upscale_gray, upscale_inverted)
)

# Whole frame first, then the tiles — the order every stored record was built in.
EXTRA_READINGS: tuple[Reading, ...] = WHOLE_FRAME + TILE_READINGS


def extra_pass_names() -> list[str]:
    """The `passes` list a record carries: whole-frame passes, then one per tile."""
    return [r.key for r in WHOLE_FRAME] + [tile[0] for tile in TILES]


def read_all_passes(im: Image.Image, name: str = 'image') -> list[str]:
    """Every extra reading of one opened image, as cleaned text ('' where nothing)."""
    return [r.apply(im, name) for r in EXTRA_READINGS]


# --------------------------------------------------------------------------- per image
def extract(path: Path, base_text: str) -> dict | None:
    """Extra text for one image: all passes, de-duplicated against the first OCR pass
    and against everything the earlier readings of this same image contributed.

    Returns None if the image cannot be opened or read at all, so the caller can
    leave any earlier record for that file untouched.
    """
    try:
        with Image.open(path) as im:
            im.load()
            readings = read_all_passes(im, path.name)
    except Exception as e:
        print(f'    ⚠️  {path.name}: {e}')
        return None

    dedupe = LineDeduper(base_text)
    found: list[str] = []
    for text in readings:
        found.extend(dedupe(text))
    extra = '\n'.join(found)
    return {
        'file': path.name,
        'base_text': base_text,
        'extra_text': extra,
        'base_chars': len(base_text),
        'extra_chars': len(extra),
        'passes': extra_pass_names(),
    }


# --------------------------------------------------------------------------- I/O
def select(files: Iterable[Path], done: dict, *, only: set[str], limit: int,
           reocr: bool) -> list[Path]:
    """Files this run should read: unread ones, or all of them with --reocr."""
    todo = [p for p in files if reocr or p.name not in done]
    if only:
        todo = [p for p in todo if p.name in only]
    return todo[:limit] if limit else todo


def save(images: dict) -> None:
    write_json_atomic(OUT, {
        'generated_at': datetime.now().isoformat(timespec='seconds'),
        'engine': f'{TESSERACT} (multi-pass: ' + ', '.join(extra_pass_names()) + ')',
        'count': len(images),
        'images': dict(sorted(images.items())),
    })


# --------------------------------------------------------------------------- main
def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    ap = argparse.ArgumentParser(description=__doc__.split('\n\n')[0])
    ap.add_argument('--limit', type=int, default=0,
                    help='stop after N images (0 = all)')
    ap.add_argument('--reocr', action='store_true',
                    help='redo images already in ocr_extra.json')
    ap.add_argument('--only', default='',
                    help='comma-separated image filenames to consider, e.g. the '
                         'new ones a sync reported')
    return ap.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)

    files = sorted(IMAGES.glob('*.jpg'))
    if not files:
        raise SystemExit(f'no images in {IMAGES}')

    base_text = {name: (rec or {}).get('text', '')
                 for name, rec in read_json_images(BASE_OCR).items()}
    print(f'  first OCR pass known for {len(base_text)} image(s)')

    done = read_json_images(OUT)
    print(f'  {len(done)} image(s) already read extra-wise')

    only = {n.strip() for n in args.only.split(',') if n.strip()}
    todo = select(files, done, only=only, limit=args.limit, reocr=args.reocr)
    print(f'  reading {len(todo)} image(s) with {len(EXTRA_READINGS)} extra pass(es)')

    images = dict(done)
    for i, path in enumerate(todo, 1):
        record = extract(path, base_text.get(path.name, ''))
        if record is not None:
            images[path.name] = record
        extra = record['extra_chars'] if record else 0
        print(f'  [{i}/{len(todo)}] {path.name[:46]:<46} '
              f'+{extra} chars' + ('' if extra else '  (nothing new)'))
        if i % SAVE_EVERY == 0:
            save(images)

    save(images)
    gained = sum(1 for r in images.values() if r.get('extra_text'))
    print(f'\n→ {OUT}')
    print(
        f'  {len(images)} image(s) read; {gained} gained text the first pass missed')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
