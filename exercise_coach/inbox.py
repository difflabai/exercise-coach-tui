"""Getting a workout in without effort: find it, notice it arriving, or paste it.

Workouts arrive as .json downloads, so this module looks through the top
level of a few directories for files that really are cassettes. It only ever
reads: nothing is moved, renamed, or deleted, and nothing is printed.
"""

import contextlib
import datetime as dt
import io
import json
import os
import re
import stat
import sys
import time
import types
from collections.abc import Callable, Collection, Iterable, Iterator
from dataclasses import dataclass
from pathlib import Path

from . import history, settings
from .cassette import load_cassette_from_dict, parse_exercise, rest_seconds
from .models import Cassette
from .term import stdin_ready
from .widgets import flat

MAX_FILE_BYTES = 512 * 1024  # a long cassette is a few tens of KB
MAX_FILES = 200              # newest .json files opened per scan
MAX_AGE_DAYS = 14
MAX_ROUNDS = 100             # more than anyone trains
SCAN_INTERVAL = 0.5          # seconds between directory scans while watching
PASTE_BLANK_LIMIT = 3        # consecutive blank lines that end unfinished JSON
PASTE_GAP = 0.1              # seconds within which the rest of a paste follows a line


@dataclass(frozen=True)
class Candidate:
    path: Path
    title: str
    date: dt.date | None  # meta.date; None when missing or unreadable
    mtime: float
    content_hash: str
    done: bool


# ---------------------------------------------------------------------------
# Where to look
# ---------------------------------------------------------------------------

def cassette_dirs() -> list[Path]:
    """Directories to search: the cassette_dirs config key, else the defaults.

    An explicit empty list turns discovery off. A value of the wrong type
    is ignored, like every other bad config value."""
    value = settings.load_data().get("cassette_dirs")
    if isinstance(value, str):
        value = [value]
    if isinstance(value, list):
        chosen = [v for v in value if isinstance(v, str) and v.strip()]
        if chosen or not value:
            return [Path(os.path.expanduser(v)) for v in chosen]
    # Lazy import: state.py's DATA_DIR is patched in tests, read it live.
    from . import state
    return [Path(os.path.expanduser("~/Downloads")), state.DATA_DIR / "inbox"]


# ---------------------------------------------------------------------------
# Reading one file
# ---------------------------------------------------------------------------

def _is_int(value) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _load_quietly(data: dict) -> Cassette:
    with contextlib.redirect_stderr(io.StringIO()):
        return load_cassette_from_dict(data)


def looks_like_cassette(data) -> bool:
    """True if parsed JSON is a workout, and one that needs no guessing.

    Plenty of other JSON has a "phases" key. The loader makes the best of what
    it is given on purpose; a file nobody chose has to be right by itself."""
    if not isinstance(data, dict) or not isinstance(data.get("meta"), dict):
        return False
    try:
        groups = [g for p in data["phases"] for g in p.get("groups", [])]
        if not all(_is_int(r) and 1 <= r <= MAX_ROUNDS for r in (g.get("rounds", 1) for g in groups)):
            return False
        rests = [data["meta"].get("rest_default"), *(g.get("rest") for g in groups)]
        if any(rest is not None and rest_seconds(rest) is None for rest in rests):
            return False
        names = [ex["name"] for g in groups for ex in g.get("exercises", [])]
        if not names or not all(isinstance(name, str) and flat(name).strip() for name in names):
            return False
        cassette = _load_quietly(data)
        return all(  # a target in words is a Reps
            type(s.reps) is int
            for p in cassette.phases for g in p.groups for ex in g.exercises for s in ex.sets
        )
    except (AttributeError, IndexError, KeyError, TypeError, ValueError, RecursionError):
        return False


def _clean(text: str) -> str:
    """One printable line: file names and titles go straight to a terminal."""
    return "".join(ch for ch in " ".join(text.split()) if ch.isprintable())


def _meta_title(meta: dict, path: Path) -> str:
    title = meta.get("title")
    return (_clean(title) if isinstance(title, str) else "") or _clean(path.stem) or "Workout"


def _meta_date(meta: dict) -> dt.date | None:
    try:
        return dt.date.fromisoformat(meta["date"].strip()[:10])
    except (AttributeError, KeyError, ValueError):
        return None


def _signature(info: os.stat_result) -> tuple[int, int, int]:
    return info.st_mtime_ns, info.st_size, info.st_ino


def _read_candidate(
    path: Path, info: os.stat_result, done_hashes: Collection[str],
) -> Candidate | None:
    """The file as a Candidate, or None if it is not a finished cassette.

    A half-written file does not parse, and one that changed since `info`
    was taken is left for the next scan."""
    try:
        with open(path, encoding="utf-8-sig") as f:
            text = f.read(MAX_FILE_BYTES + 1)
        if _signature(os.stat(path)) != _signature(info) or '"phases"' not in text:
            return None
        data = json.loads(text)
    except (OSError, ValueError, RecursionError):
        return None
    if not looks_like_cassette(data):
        return None
    digest = history.content_hash(text)
    return Candidate(
        path=path,
        title=_meta_title(data["meta"], path),
        date=_meta_date(data["meta"]),
        mtime=info.st_mtime,
        content_hash=digest,
        done=digest in done_hashes,
    )


# ---------------------------------------------------------------------------
# Scanning
# ---------------------------------------------------------------------------

def _json_files(dirs: Iterable[Path | str]) -> dict[Path, os.stat_result]:
    """Every plausible .json file at the top level of `dirs`, by path.

    Unfinished browser downloads carry another suffix (.part, .crdownload),
    a dot prefix, or no bytes yet. Unreadable directories count as empty."""
    files = {}
    for directory in {os.path.realpath(d): d for d in dirs}.values():
        try:
            with os.scandir(directory) as entries:
                for entry in entries:
                    if entry.name.startswith(".") or not entry.name.lower().endswith(".json"):
                        continue
                    with contextlib.suppress(OSError):
                        info = entry.stat()
                        if stat.S_ISREG(info.st_mode) and 0 < info.st_size <= MAX_FILE_BYTES:
                            files[Path(entry.path)] = info
        except OSError:
            continue
    return files


def _newest_first(candidates: Iterable[Candidate]) -> list[Candidate]:
    return sorted(candidates, key=lambda c: c.mtime, reverse=True)


def _scan(
    files: dict[Path, os.stat_result], done_hashes: Collection[str],
    max_age_days: float, now: float,
) -> list[Candidate]:
    oldest = now - max_age_days * 86400
    recent = [(p, info) for p, info in files.items() if info.st_mtime >= oldest]
    recent.sort(key=lambda item: item[1].st_mtime, reverse=True)
    read = (_read_candidate(p, info, done_hashes) for p, info in recent[:MAX_FILES])
    return [c for c in read if c is not None]


def find_cassettes(
    dirs: Iterable[Path | str] | None = None,
    *,
    done_hashes: Collection[str] = frozenset(),
    max_age_days: float = MAX_AGE_DAYS,
    now: float | None = None,
) -> list[Candidate]:
    """Workouts in `dirs` (default cassette_dirs()), newest file first.

    The same workout downloaded twice is listed once, as its newest copy."""
    files = _json_files(cassette_dirs() if dirs is None else dirs)
    unique: dict[str, Candidate] = {}
    for c in _scan(files, done_hashes, max_age_days, time.time() if now is None else now):
        unique.setdefault(c.content_hash, c)
    return list(unique.values())


def pick_today(candidates: Iterable[Candidate], today: dt.date) -> Candidate | None:
    """The newest workout dated today that is not done yet, or None.

    An older or undated workout is never chosen here; offering one is a
    question for the user."""
    return next(
        (c for c in _newest_first(candidates) if c.date == today and not c.done), None,
    )


# ---------------------------------------------------------------------------
# Watching
# ---------------------------------------------------------------------------

class Watcher:
    """Reports workouts as they arrive; call poll() as often as you like.

    The first poll returns today's unfinished workout if it is already
    there. After that, each file that appears or changes is returned once,
    when it has held still between two scans. Touching a file without
    changing its content is not news. An arrival whose content is in
    `done_hashes` is still returned, with done=True, because downloading it
    again was deliberate."""

    def __init__(
        self,
        dirs: Iterable[Path | str] | None = None,
        *,
        done_hashes: Collection[str] = frozenset(),
        interval: float = SCAN_INTERVAL,
        clock: Callable[[], float] = time.monotonic,
        today: Callable[[], dt.date] = dt.date.today,
    ) -> None:
        self._dirs = list(cassette_dirs() if dirs is None else dirs)
        self._done_hashes = done_hashes
        self._interval = interval
        self._clock = clock
        self._today = today
        self._next_scan = clock() + interval
        self.scans = 0  # how often poll() has looked at the disk

        files = _json_files(self._dirs)
        present = _scan(files, done_hashes, MAX_AGE_DAYS, time.time())
        self._handled = {path: _signature(info) for path, info in files.items()}
        self._settling: dict[Path, tuple[int, int, int]] = {}
        self._hashes = {c.path: c.content_hash for c in present}
        first = pick_today(present, today())
        self._queue = [first] if first else []

    def poll(self) -> Candidate | None:
        """The next arrival, or None. Reads the disk at most once per interval."""
        if not self._queue and self._clock() >= self._next_scan:
            self._next_scan = self._clock() + self._interval
            self.scans += 1
            self._queue = self._arrivals()
        return self._queue.pop(0) if self._queue else None

    def _arrivals(self) -> list[Candidate]:
        found = []
        for path, info in _json_files(self._dirs).items():
            signature = _signature(info)
            if self._handled.get(path) == signature:
                continue
            if self._settling.get(path) != signature:
                self._settling[path] = signature
                continue
            del self._settling[path]
            self._handled[path] = signature
            candidate = _read_candidate(path, info, self._done_hashes)
            if candidate and self._hashes.get(path) != candidate.content_hash:
                self._hashes[path] = candidate.content_hash
                found.append(candidate)
        # A week of workouts can land at once: lead with the one for today.
        today = self._today()
        return sorted(_newest_first(found), key=lambda c: c.done or c.date != today)


# ---------------------------------------------------------------------------
# Pasting
# ---------------------------------------------------------------------------

_OBJECT_START_RE = re.compile(r'\s*\{\s*(["}]|$)')
# A string (unterminated ones stop at the line end) or a brace outside one.
_JSON_TOKEN_RE = re.compile(r'"[^"\\\n]*(?:\\.[^"\\\n]*)*"?|[{}]')


def read_paste(
    first_line: str | None = None, *, input_fn: Callable[[], str] | None = None,
) -> str:
    """Read a pasted workout line by line and return its text.

    JSON ends by itself at the brace that closes the object, so blank lines
    inside it are fine. JSON that never closes ends after a few blank lines
    in a row. Anything else is the text format and ends at the first blank
    line. EOF ends both. `first_line` is a line the caller already read, and
    `input_fn` defaults to input(). KeyboardInterrupt is the caller's to
    handle."""
    source = _pasted_lines(first_line, input_fn or _line_reader())
    lines: list[str] = []
    for line in source:
        if _OBJECT_START_RE.match(line) and not any(seen.strip() for seen in lines):
            return _read_object(line, source)
        if not line.strip() and lines:
            break
        lines.append(line)
    return "\n".join(lines)


def read_paste_or_enter(*, input_fn: Callable[[], str] | None = None) -> str | None:
    """`read_paste` at a prompt where Enter alone means yes: that gives None.
    "" means there was no input at all."""
    input_fn = input_fn or _line_reader()
    try:
        first = input_fn()
    except EOFError:
        return ""
    if first.strip():
        return read_paste(first, input_fn=input_fn)
    # A paste may begin with an empty line. From a terminal the rest of it is
    # there already; from a pipe, whatever follows belongs to it.
    if sys.stdin.isatty() and not stdin_ready(PASTE_GAP):
        return None
    text = read_paste(first, input_fn=input_fn)
    return text if text.strip() else None


def read_yes_or_paste(
    ask_again: Callable[[], None], *, input_fn: Callable[[], str] | None = None,
) -> bool | str:
    """The answer to a question that Enter, or no input at all, says yes to; or
    the workout that was pasted in its place. A line that is neither, such as
    one above the first exercise, answers nothing: `ask_again` is called."""
    input_fn = input_fn or _line_reader()
    while True:
        try:
            line = input_fn()
        except EOFError:
            return True
        answer = line.strip().lower()
        if answer in ("y", "yes"):
            return True
        if answer in ("n", "no"):
            return False
        if _OBJECT_START_RE.match(line) or parse_exercise(line):
            return read_paste(line, input_fn=input_fn)
        paste_begins = sys.stdin.isatty() and stdin_ready(PASTE_GAP)
        if not answer and not paste_begins:
            return True
        ask_again()


def _line_reader() -> Callable[[], str]:
    if sys.stdin.isatty():
        _allow_long_lines()
    return input


def _plain_readline() -> types.ModuleType | None:
    """readline without the user's key bindings, which it reads as it loads: a
    Tab bound to completion would eat the indentation of a pasted workout."""
    inputrc = os.environ.get("INPUTRC")
    os.environ["INPUTRC"] = os.devnull
    try:
        import readline
        return readline
    except ImportError:
        return None
    finally:
        if inputrc is None:
            del os.environ["INPUTRC"]
        else:
            os.environ["INPUTRC"] = inputrc


def _allow_long_lines() -> None:
    """Stop the terminal from cutting a pasted line off at 4095 characters.

    That limit belongs to the terminal's own line editing, and a cassette
    saved without line breaks is longer. readline replaces that editing."""
    if (readline := _plain_readline()) is None:
        return
    readline.set_auto_history(False)
    # Bracketed paste would hold everything back until Enter is pressed.
    readline.parse_and_bind("set enable-bracketed-paste off")


def _pasted_lines(first_line: str | None, input_fn: Callable[[], str]) -> Iterator[str]:
    if first_line is not None:
        yield first_line
    while True:
        try:
            line = input_fn()
        except EOFError:
            return
        yield line


def _read_object(line: str | None, source: Iterator[str]) -> str:
    lines: list[str] = []
    depth = blanks = 0
    while line is not None:
        depth, end = _scan_braces(line, depth)
        if end is not None:
            lines.append(line[:end])
            break
        blanks = 0 if line.strip() else blanks + 1
        if blanks == PASTE_BLANK_LIMIT:
            break
        lines.append(line)
        line = next(source, None)
    return "\n".join(lines)


def _scan_braces(line: str, depth: int) -> tuple[int, int | None]:
    """(depth after `line`, index just past the brace that closes the object).

    Counting braces instead of parsing means JSON with a typo in it still
    ends where its author ended it."""
    for token in _JSON_TOKEN_RE.finditer(line):
        if token[0] == "{":
            depth += 1
        elif token[0] == "}":
            depth -= 1
            if depth == 0:
                return 0, token.end()
    return depth, None
