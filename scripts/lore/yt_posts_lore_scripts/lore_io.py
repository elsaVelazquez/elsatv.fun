"""
lore_io.py — the file concerns every lore script repeats: read a JSON file that
may be missing or corrupt, write one without ever leaving it half-written, and
find a secret in .env.

Kept dependency-free and side-effect-free at import time so any script in this
folder can import it regardless of what else it needs installed.
"""
import json
import os
from pathlib import Path
from typing import Any, Iterable, Mapping


# --------------------------------------------------------------------------- reading
def read_json(path: Path, default: Any = None, *, warn: bool = True) -> Any:
    """Parsed JSON at `path`, or `default` if it is missing or unreadable.

    Never raises. A corrupt cache must not take down a run that could otherwise
    finish; the caller gets the default and, unless silenced, a warning naming
    the file. Returns `default` (None if not given) when the file is absent.
    """
    try:
        return json.loads(Path(path).read_text())
    except (FileNotFoundError, NotADirectoryError):
        return default
    except (OSError, ValueError) as e:          # unreadable, or not JSON
        if warn:
            print(f'  ⚠️  {path} unreadable: {e}')
        return default


def read_json_images(path: Path) -> dict:
    """The `images` mapping of a lore JSON file, or {} — for any shape of payload.

    The OCR files are all `{"images": {"<file>": {...}}}`; a missing file, a
    corrupt one, one written by an older script without that key, or even a
    payload whose "images" is not a mapping all collapse to {} here, so a caller
    only ever deals with a dict.
    """
    payload = read_json(path, {})
    images = payload.get('images') if isinstance(payload, Mapping) else None
    return dict(images) if isinstance(images, Mapping) else {}


# --------------------------------------------------------------------------- writing
def write_json_atomic(path: Path, payload: Any, *, indent: int = 2) -> None:
    """Write JSON so a reader never sees a partially written file.

    The data goes to a sibling `.tmp` first and is then renamed over the target:
    rename is atomic on POSIX, so a kill mid-write leaves the old file intact and
    only in-flight work is lost. Creates the parent directory if needed.
    """
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + '.tmp')
    tmp.write_text(json.dumps(payload, indent=indent, ensure_ascii=False))
    tmp.replace(path)


def write_json_atomic_if_changed(path: Path, payload: Any, *,
                                 indent: int = 2) -> bool:
    """Atomic write, but only if the content actually changed.

    Returns True when the file was written. Used for derived reports (like
    quality.json) that a sync regenerates every time: an identical report must
    not touch the disk, so a run with nothing new leaves no modified files.
    """
    text = json.dumps(payload, indent=indent, ensure_ascii=False)
    try:
        if Path(path).read_text() == text:
            return False
    except (FileNotFoundError, OSError):
        pass
    write_json_atomic(path, payload, indent=indent)
    return True


# --------------------------------------------------------------------------- .env
def env_value(name: str, *, env_file: Path = Path('.env')) -> str:
    """`name` from the environment, else from `.env`; '' if neither has it.

    The process environment wins so a one-off `NAME=... python script.py` works.
    In `.env`, a `NAME=value` line is honoured with surrounding quotes stripped.
    """
    value = os.environ.get(name, '')
    if value or not Path(env_file).exists():
        return value
    try:
        lines: Iterable[str] = Path(env_file).read_text().splitlines()
    except OSError:
        return ''
    prefix = f'{name}='
    for line in lines:
        line = line.strip()
        if line.startswith(prefix):
            return line[len(prefix):].strip().strip('"').strip("'")
    return ''
