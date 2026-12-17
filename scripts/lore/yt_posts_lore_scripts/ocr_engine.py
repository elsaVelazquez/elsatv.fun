"""
ocr_engine.py — the parts of the image-text pipeline that are about reading a
picture rather than about a particular script: shelling out to tesseract,
deciding whether a line looks like language, and de-duplicating one reading
against another.

Both tesseract scripts import from here, so a fix to the noise filter or to the
de-duplication lands in both at once. Nothing here prints, touches the network,
or knows where the archive lives — it takes images and strings and returns
strings, which is also what makes it testable without tesseract installed.
"""
import re
import subprocess
import tempfile
from pathlib import Path

TESSERACT = 'tesseract'
LANG = 'eng'


# --------------------------------------------------------------------------- text
def clean_text(text: str) -> str:
    """Drop the blank lines tesseract emits; keep the line breaks inside a post."""
    lines = [line.strip() for line in text.splitlines()]
    return '\n'.join(line for line in lines if line)


# A line is kept only if a decent share of its characters land in real words.
# This is a spelling test, not a judgement: it drops tesseract's guesses at
# texture and noise ("RFs", "Ay hy", "2 Se SH") and keeps every readable word.
WORD_MIN_RATIO = 0.62

_WORD = re.compile(r"[A-Za-z']+")
_LETTERS = re.compile(r'[^A-Za-z]+')
_LINE_NOISE = re.compile(r'[^0-9a-z]+')

SHORT_WORDS = frozenset({
    'a', 'am', 'an', 'and', 'as', 'at', 'be', 'by', 'do', 'for', 'go', 'he', 'i',
    'if', 'in', 'is', 'it', 'me', 'my', 'no', 'not', 'of', 'ok', 'on', 'or', 'so',
    'the', 'to', 'up', 'us', 'we', 'you',
})


def signature(line: str) -> str:
    """What counts as 'the same line' when de-duplicating two readings."""
    return _LINE_NOISE.sub('', line.lower())


def plausible(line: str) -> bool:
    """True if most of the line is spelled in recognisable words.

    No meaning is inferred and nothing is rewritten — this only answers
    'does this look like language or like speckle?'. A line of digits alone
    (timestamps, like counts) is never plausible on its own.
    """
    words = _WORD.findall(line)
    if not words:
        return False
    total = len(_LETTERS.sub('', line)) or 1
    in_words = sum(len(w) for w in words
                   if len(w) >= 3 or w.lower() in SHORT_WORDS)
    long_words = sum(1 for w in words if len(w) >= 3)
    return in_words / total >= WORD_MIN_RATIO and long_words >= 2


class LineDeduper:
    """Keeps lines that are readable and not already known, in the order seen.

    One instance per image: it remembers the signatures of everything already
    known (the first OCR pass, plus whatever earlier readings of this image
    already contributed), so 12 readings of the same picture yield the union of
    their distinct lines rather than 12 near-copies of each other.
    """

    def __init__(self, known: str = '') -> None:
        self._seen = {signature(line)
                      for line in known.splitlines() if line.strip()}
        self._known_blob = signature(known)

    def __call__(self, text: str) -> list[str]:
        """New lines from one reading — plausible, unseen, and not repeated within it.

        Lines kept are remembered, so a later reading of the same picture that
        found the same fingerprint cannot be kept twice.
        """
        kept: list[str] = []
        for line in text.splitlines():
            sig = signature(line)
            if len(sig) < 4:            # stray punctuation / specks
                continue
            if not plausible(line):
                continue
            if sig in self._seen or sig in self._known_blob:
                continue
            self._seen.add(sig)
            kept.append(line)
        return kept


# --------------------------------------------------------------------------- tesseract
def tesseract_text(image, *, psm: str, lang: str = LANG, timeout: int = 180,
                   name: str = 'image') -> str:
    """One tesseract reading of an already-opened PIL image, cleaned.

    Writes the image and the result through temp files and always removes them.
    Returns '' on timeout or any failure, naming the image in a warning, because
    one unreadable picture must not stop a 1700-image run.
    """
    tmp_img = tmp_base = None
    try:
        with tempfile.NamedTemporaryFile(suffix='.png', delete=False) as f:
            tmp_img = f.name
        image.save(tmp_img)
        with tempfile.NamedTemporaryFile(suffix='.txt', delete=False) as f:
            tmp_base = f.name[:-4]
        subprocess.run(
            [TESSERACT, tmp_img, tmp_base, '-l', lang, '--psm', psm],
            check=True, capture_output=True, timeout=timeout)
        out = Path(tmp_base + '.txt')
        return clean_text(out.read_text(errors='replace') if out.exists() else '')
    except subprocess.TimeoutExpired:
        print(f'    ⚠️  timed out: {name}')
        return ''
    except Exception as e:                      # missing binary, bad image, ...
        print(f'    ⚠️  {name}: {e}')
        return ''
    finally:
        for p in (tmp_img, tmp_base and tmp_base + '.txt'):
            if p:
                Path(p).unlink(missing_ok=True)
