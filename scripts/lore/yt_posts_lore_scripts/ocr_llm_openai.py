#!/usr/bin/env python3
"""
ocr_llm_openai.py — read the text in each image with an OpenAI vision model,
word for word.

    # what would it cost? sends nothing
    venv/bin/python scripts/lore/yt_posts_lore_scripts/ocr_llm_openai.py --dry-run

    # trial: 5 images, never spend more than 10 cents
    venv/bin/python scripts/lore/yt_posts_lore_scripts/ocr_llm_openai.py --limit 5 --max-cost 0.10

    # only the images a sync just reported as new
    venv/bin/python scripts/lore/yt_posts_lore_scripts/ocr_llm_openai.py --only a.jpg,b.jpg --max-cost 0.10

    # the whole archive, hard-capped at 3 dollars
    venv/bin/python scripts/lore/yt_posts_lore_scripts/ocr_llm_openai.py --max-cost 3.00

Reads  lore/YTelsaTVposts/index.json            which images exist
       lore/YTelsaTVposts/images/<file>         the original (unstamped) image
Writes lore/YTelsaTVposts/llm_text.json
       lore/YTelsaTVposts/llm_spend.json        what every run has cost, per model

    {"generated_at": "...", "model": "...",
     "images": {"<file>": {"file": "...", "text": "...", "chars": 0, "ok": true}}}

Same output as ocr_llm.py (the Gemini one), so build_day_index.py does not care
which provider filled llm_text.json. The file name and shape are identical on
purpose — you can switch providers without rebuilding the index.

THREE BRAKES, ALL OF THEM YOURS
-------------------------------
The point of this script is that the spending limit lives in the code, not in a
vendor dashboard you have to trust:

  --max-images N   hard count. It cannot process more than N images per run.
  --max-cost N     hard dollar ceiling. It checks the running total BEFORE each
                   request and stops when the next one could cross N. It does
                   not spend first and tell you after.
  --limit N        "just do this many right now", for trials.

  --dry-run        prices the job and exits. No requests, no spend, no writes.

All three are enforced in CostPolicy below, before each request. A request is
priced at its WORST case — the largest image we would send plus the full reply
budget — so a run can finish under the ceiling but never over it. If you pass
none of them the run is uncapped — so pass one.

WHY THE PROMPT IS SO RUDE
-------------------------
The text burned into these images (captions on photos, screenshots of comments,
DJ decks, receipts) is part of the lore. It is not a summary: it is what the
picture says, exactly as it says it. So the model is told, in as few words as
possible, to retype everything it can read and invent nothing. No intents, no
interpretation, no "the image appears to be…", no tidy-up of spelling, no
translation. If it cannot read something it writes [illegible].

This runs on the ORIGINAL image, not the datestamped copy, so the black date bar
we stamped on top can never be mistaken for content.

SETUP
-----
Put your key in .env (never committed — it is gitignored):

    OPENAI_API_KEY=sk-...

Runs are resumable: whatever is already in llm_text.json is skipped, so a run
that hits the cap is not wasted. Run it again tomorrow with a fresh cap.

PRICING NUMBERS ARE ESTIMATES
-----------------------------
The per-token prices in PRICES are the ones in effect when this was written. The
TOKEN counts are real — they come back in every API response and are what the
cap is actually enforced against. Only the dollars-per-token guess is a constant
you may need to update. If OpenAI changes prices, fix PRICES and the cap stays
honest.
"""
import argparse
import base64
import io
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Callable, Mapping, Protocol, Sequence

from PIL import Image

import sys

sys.path.insert(0, str(Path(__file__).resolve().parent))

from lore_io import env_value, read_json, read_json_images, write_json_atomic  # noqa: E402

ROOT = Path('lore/YTelsaTVposts')
INDEX = ROOT / 'index.json'
IMAGES = ROOT / 'images'
OUT = ROOT / 'llm_text.json'
LEDGER = ROOT / 'llm_spend.json'

MODEL = 'gpt-4o-mini'
ENDPOINT = 'https://api.openai.com/v1/chat/completions'

# USD per 1,000,000 tokens. Input is billed higher than output on every OpenAI
# vision model. Update these if the price sheet moves; the brake uses them.
PRICES = {
    'gpt-4o-mini':  {'in': 0.15, 'out': 0.60},
    'gpt-4.1-mini': {'in': 0.40, 'out': 1.60},
    'gpt-4o':       {'in': 2.50, 'out': 10.00},
    'gpt-4.1':      {'in': 2.00, 'out': 8.00},
}

# Rough per-image token guess, used by --dry-run and as the ceiling's worst case.
# Images are resized to at most MAX_SIDE, which bounds what we send: 1600x1600 is
# 4,000,000 px, and OpenAI bills ~1 token per 750 px, so 5,334 tokens is the most
# one image can cost. Real counts come back in every response and are what the
# ledger records.
EST_OUTPUT_TOKENS = 400
MAX_SIDE = 1600          # downscale big photos; the text stays readable
MAX_REPLY_TOKENS = 2048  # the reply budget sent with every request
EST_IMAGE_TOKENS = 1200  # a typical image, for the dry run's estimate
MAX_IMAGE_TOKENS = 5334  # the worst case, for the ceiling
SLEEP = 0.3              # small pause between requests
MAX_FAIL_STREAK = 5      # give up after this many consecutive errors

PROMPT = (
    'Transcribe ALL text visible in this image, exactly as written. '
    'Include text overlaid on photos, captions, headings, small captions, '
    'signs, screens, labels, watermarks, and UI text such as comments, '
    'usernames, timestamps and like counts. '
    'Keep the original spelling, punctuation, capitalisation and line breaks. '
    'Do NOT summarise, explain, translate, correct, describe the picture, or '
    'guess at intent. Output only the transcription. '
    'If there is no readable text at all, output exactly: NO TEXT'
)


# --------------------------------------------------------------------------- pricing
def price_of(tokens_in: int, tokens_out: int, model: str) -> float:
    """USD for one response, from the token counts it reported."""
    price = PRICES.get(model, PRICES[MODEL])
    return (tokens_in * price['in'] + tokens_out * price['out']) / 1_000_000


def estimate(model: str) -> float:
    """What one image is guessed to cost, for --dry-run."""
    return price_of(EST_IMAGE_TOKENS, EST_OUTPUT_TOKENS, model)


def worst_case(model: str) -> float:
    """The most one request can cost: biggest image we send, fullest reply."""
    return price_of(MAX_IMAGE_TOKENS, MAX_REPLY_TOKENS, model)


# --------------------------------------------------------------------------- images
def open_image(path: Path) -> Image.Image:
    """The image, shrunk to MAX_SIDE and converted to RGB. Caller closes it."""
    img = Image.open(path)
    img = img.convert('RGB')
    if max(img.size) > MAX_SIDE:
        scale = MAX_SIDE / max(img.size)
        img = img.resize((int(img.width * scale), int(img.height * scale)),
                         Image.LANCZOS)
    return img


def image_data_uri(img: Image.Image) -> str:
    """An already-prepared image as a base64 JPEG data URI."""
    buf = io.BytesIO()
    img.save(buf, format='JPEG', quality=88)
    b64 = base64.b64encode(buf.getvalue()).decode()
    return f'data:image/jpeg;base64,{b64}'


def wanted_images(index: Mapping) -> list[str]:
    """Every image on every post, oldest post first, de-duplicated.

    index.json appends a new post at the end, so post order IS archive order:
    the first files are the oldest posts. `main()` walks this backwards for the
    default (newest-first) order.
    """
    seen, out = set(), []
    for post in index.get('posts', []):
        for name in post.get('image_files') or []:
            if name not in seen and (IMAGES / name).exists():
                seen.add(name)
                out.append(name)
    return out


def only_set(csv: str) -> set[str]:
    """--only a.jpg,b.jpg -> {'a.jpg', 'b.jpg'}."""
    return {n.strip() for n in csv.split(',') if n.strip()}


# --------------------------------------------------------------------------- transport
class Transport(Protocol):
    """How a request leaves this process. Injected so the loop can be tested."""

    def transcribe(self, data_uri: str, model: str, key: str) -> Mapping:
        """The decoded JSON reply for one image, or raise."""


class OpenAIHttp:
    """The real transport: one POST to the chat-completions endpoint."""

    def __init__(self, endpoint: str = ENDPOINT, timeout: int = 180) -> None:
        self.endpoint = endpoint
        self.timeout = timeout

    def transcribe(self, data_uri: str, model: str, key: str) -> Mapping:
        import requests                     # deferred: --dry-run needs nothing sent

        payload = {
            'model': model,
            'temperature': 0,
            'max_tokens': MAX_REPLY_TOKENS,
            'messages': [{
                'role': 'user',
                'content': [
                    {'type': 'text', 'text': PROMPT},
                    {'type': 'image_url',
                     'image_url': {'url': data_uri, 'detail': 'high'}},
                ],
            }],
        }
        r = requests.post(
            self.endpoint,
            headers={'Authorization': f'Bearer {key}',
                     'Content-Type': 'application/json'},
            json=payload,
            timeout=self.timeout,
        )
        if r.status_code != 200:
            raise RuntimeError(f'HTTP {r.status_code}: {r.text[:300]}')
        return r.json()


@dataclass(frozen=True)
class Reading:
    """What one image cost and what the model saw in it."""
    text: str
    ok: bool
    usd: float
    tokens_in: int
    tokens_out: int


def parse_reply(data: Mapping, model: str) -> Reading:
    """Pull the transcription and the billed tokens out of one API reply."""
    usage = data.get('usage') or {}
    tokens_in = usage.get('prompt_tokens', 0)
    tokens_out = usage.get('completion_tokens', 0)
    cost = price_of(tokens_in, tokens_out, model)

    choices = data.get('choices') or []
    if not choices:
        return Reading('', False, cost, tokens_in, tokens_out)
    text = ((choices[0].get('message') or {}).get('content') or '').strip()
    if text.upper() == 'NO TEXT':
        text = ''
    return Reading(text, bool(text), cost, tokens_in, tokens_out)


def read_one(path: Path, model: str, key: str, transport: Transport) -> Reading:
    """One image read by the model."""
    with open_image(path) as img:
        data_uri = image_data_uri(img)
    return parse_reply(transport.transcribe(data_uri, model, key), model)


# --------------------------------------------------------------------------- brakes
@dataclass
class CostPolicy:
    """The brakes, checked before every request. All limits are per run.

    `limit` and `max_images` bound how many images this run may start;
    `max_cost` bounds what it may spend. Each image is priced at its worst case
    before the request goes out, so the ceiling is never crossed and never
    discovered after the fact.
    """
    limit: int = 0
    max_images: int = 0
    max_cost: float = 0.0
    model: str = MODEL

    @property
    def capped(self) -> bool:
        return bool(self.limit or self.max_images or self.max_cost)

    def how_many(self, todo: Sequence[str]) -> list[str]:
        """The images this run may start, after the two count brakes."""
        counts = [n for n in (self.limit, self.max_images) if n]
        return list(todo[:min(counts)]) if counts else list(todo)

    def may_spend(self, spent: float) -> bool:
        """False when the next request — at worst case — would cross the ceiling."""
        if not self.max_cost:
            return True
        return spent + worst_case(self.model) <= self.max_cost


class Ledger:
    """The running total per model, so cost survives across runs.

    Every save adds the governed spend of this run (exactly the dollars charged
    for images that were kept). It deliberately does NOT rewrite the ledger from
    the resumable output file: doing that inflated the total on every re-run.
    """

    def __init__(self, path: Path = LEDGER) -> None:
        self.path = path
        self.history: dict[str, float] = read_json(path, {}) or {}

    def add(self, model: str, spent: float) -> None:
        if not spent:
            return                     # a no-op run must not rewrite the file
        self.history[model] = round(self.history.get(model, 0) + spent, 6)
        self.history['total'] = round(
            sum(v for k, v in self.history.items() if k != 'total'), 6)
        write_json_atomic(self.path, self.history)


# --------------------------------------------------------------------------- output
def chars_of(done: Mapping) -> int:
    """Characters of text held — tolerant of a record that is just a string."""
    return sum(len(v) if isinstance(v, str) else v.get('chars', 0)
               for v in done.values())


def save(done: Mapping, model: str) -> None:
    """Write llm_text.json atomically, and REFUSE to throw readings away.

    A run may only ever add to this file. If a caller hands `run()` an empty
    `done` it means 'start a fresh file', but never 'replace the archive with
    nothing' — that silently re-queued 1,910 images once (a test called run()
    with done={} and the real OUT). Cheap insurance against the same mistake:
    if the existing file has more readings than we are about to write, the run
    would lose paid-for work, so we keep what is on disk and add to it.
    """
    existing = read_json_images(OUT)
    merged = dict(existing) if len(existing) > len(done) else dict(done)
    merged.update(done)
    write_json_atomic(OUT, {
        'generated_at': datetime.now().isoformat(timespec='seconds'),
        'model': model,
        'count': len(merged),
        'images': dict(sorted(merged.items())),
    })


def dry_run(names: Sequence[str], todo: Sequence[str], model: str) -> None:
    per_image = estimate(model)
    print(f'model          {model}')
    print(f'images total   {len(names)}')
    print(f'still to read  {len(todo)}')
    print(f'est. per image ${per_image:.5f}  '
          f'(~{EST_IMAGE_TOKENS} in + ~{EST_OUTPUT_TOKENS} out tokens)')
    print(f'est. this run  ${per_image * len(todo):.2f}')
    print(f'est. all done  ${per_image * len(names):.2f}')
    print(
        f'worst case one image  ${worst_case(model):.5f}  (the ceiling uses this)')
    print('\nnothing was sent, nothing was written. Add --max-cost to run.')


# --------------------------------------------------------------------------- run
@dataclass
class RunStats:
    processed: int = 0
    spent: float = 0.0
    errors: int = 0
    stopped_early: str = ''

    def stop(self, reason: str) -> None:
        self.stopped_early = self.stopped_early or reason


def run(todo: Sequence[str], done: dict, *, model: str, key: str,
        policy: CostPolicy, transport: Transport, ledger: Ledger,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.time) -> RunStats:
    """Read every image it is allowed to, saving as it goes.

    Returns the tallies the caller reports. `spent` is what THIS run's requests
    cost, which is what the ceiling bounds, so a caller that runs `run()` more
    than once must pass a fresh `policy.max_cost` budget for each call (sync_posts.py
    splits a run into batches; without this, each batch got the full ceiling).

    Stops early — without error — when the cost ceiling or the failure streak is
    reached; what was spent up to that point is already saved and resumable.
    """
    stats = RunStats()
    started = clock()
    charged = 0.0                 # dollars already written to the ledger

    for i, name in enumerate(todo, 1):
        # Brake 1: dollars, checked BEFORE the request at worst case, so a
        # request that could cross the line never goes out.
        if not policy.may_spend(stats.spent):
            stats.stop(f'cost ceiling reached (${stats.spent:.4f} spent of '
                       f'${policy.max_cost:.2f})')
            break

        try:
            reading = read_one(IMAGES / name, model, key, transport)
        except Exception as e:
            stats.errors += 1
            print(f'  [{i}/{len(todo)}] {name}: {e}')
            if stats.errors >= MAX_FAIL_STREAK:
                stats.stop(f'{MAX_FAIL_STREAK} failures in a row — '
                           f'check the key and quota')
                break
            sleep(3)
            continue

        stats.errors = 0
        stats.processed += 1
        stats.spent += reading.usd
        done[name] = {
            'file': name,
            'text': reading.text,
            'chars': len(reading.text),
            'ok': reading.ok,
            'note': '',
            'model': model,
            'tokens': {'in': reading.tokens_in, 'out': reading.tokens_out},
            'usd': round(reading.usd, 6),
        }
        if stats.processed % 20 == 0 or i == len(todo):
            save(done, model)
            # Only what has not been charged yet, so the ledger counts each
            # request once even though save() happens every 20 images.
            ledger.add(model, stats.spent - charged)
            charged = stats.spent
            rate = (clock() - started) / stats.processed
            left = (len(todo) - i) * rate
            print(f'  [{i}/{len(todo)}] {len(done)} saved · '
                  f'{chars_of(done):,} chars · ${stats.spent:.4f} spent · '
                  f'~{left/60:.0f} min left')
        sleep(SLEEP)

    save(done, model)
    ledger.add(model, stats.spent - charged)
    if policy.max_cost:
        print(f'  budget for THIS run ${policy.max_cost:.2f} · '
              f'${stats.spent:.4f} spent')
    return stats


# --------------------------------------------------------------------------- cli
def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    ap = argparse.ArgumentParser(description=__doc__.split('\n\n')[0])
    ap.add_argument('--limit', type=int, default=0,
                    help='stop after N new images (0 = no limit)')
    ap.add_argument('--max-images', type=int, default=0,
                    help='hard cap on images processed in THIS run')
    ap.add_argument('--max-cost', type=float, default=0.0,
                    help='hard ceiling in USD for THIS run; stops before '
                         'crossing it (0 = no ceiling)')
    ap.add_argument('--model', default=MODEL, choices=sorted(PRICES),
                    help=f'vision model (default {MODEL})')
    ap.add_argument('--dry-run', action='store_true',
                    help='price it and exit; sends nothing')
    ap.add_argument('--reocr', action='store_true',
                    help='ignore what is already in llm_text.json')
    ap.add_argument('--only', default='',
                    help='comma-separated image filenames to consider, e.g. the '
                         'new ones a sync reported')
    return ap.parse_args(argv)


def api_key() -> str:
    key = env_value('OPENAI_API_KEY')
    if not key:
        raise SystemExit(
            'no OPENAI_API_KEY — put one in .env, on its own line:\n'
            '  OPENAI_API_KEY=sk-...')
    return key


def confirm_uncapped(policy: CostPolicy) -> None:
    """An uncapped run over the whole archive is a decision, not a default."""
    if policy.capped:
        return
    print('! no cap given (--max-cost / --max-images / --limit).')
    print('  Running the whole archive uncapped is a choice, not a default.')
    if input('  Continue uncapped? type yes: ').strip().lower() != 'yes':
        raise SystemExit('stopped, nothing spent.')


def report(done: Mapping, stats: RunStats, policy: CostPolicy,
           left: int) -> None:
    empty = sum(1 for v in done.values()
                if not (v if isinstance(v, str) else v.get('ok')))
    print(f'\n→ {OUT}')
    print(f'  {len(done)} image(s) read, {chars_of(done):,} characters, '
          f'{empty} with no readable text')
    print(f'  this run: {stats.processed} image(s), ${stats.spent:.4f}')
    if stats.stopped_early:
        print(f'  stopped: {stats.stopped_early}')
        print(f'  {left} image(s) left — run again when ready')


def main(argv: list[str] | None = None, *, transport: Transport | None = None,
         ledger: Ledger | None = None) -> int:
    args = parse_args(argv)

    index = read_json(INDEX, None)
    if index is None:
        raise SystemExit('no index.json — run the archive script first')
    names = wanted_images(index)
    if args.only:
        wanted = only_set(args.only)
        names = [n for n in names if n in wanted]

    done = {} if args.reocr else read_json_images(OUT)
    todo = [n for n in names if n not in done]
    # Default order is NEWEST POST FIRST. The archive grows at the top, so this
    # is what lets a capped run spend its money on what was just posted instead
    # of on the oldest pages year after year. `names` already is in post order
    # (post order is archive order, and a new post is appended) — this just
    # walks it backwards.
    if not args.only:
        todo = list(reversed(todo))
    policy = CostPolicy(limit=args.limit, max_images=args.max_images,
                        max_cost=args.max_cost, model=args.model)

    if args.dry_run:
        dry_run(names, policy.how_many(todo), args.model)
        return 0

    confirm_uncapped(policy)
    todo = policy.how_many(todo)

    print(f'→ {len(names)} image(s), {len(done)} already read, '
          f'{len(todo)} queued, model {args.model}')
    if args.max_cost:
        print(f'  ceiling ${args.max_cost:.2f} for this run')

    stats = run(todo, done, model=args.model, key=api_key(), policy=policy,
                transport=transport or OpenAIHttp(),
                ledger=ledger or Ledger())
    report(done, stats, policy, left=len(todo) - stats.processed)
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
