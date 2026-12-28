"""Speech plumbing without any processes in it: the cache of rendered lines and
the queue of lines waiting their turn. tts.py supplies the voices."""

import hashlib
import os
import threading
import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

from .audio import session_dir, wav_seconds

# ---------------------------------------------------------------------------
# Rendered lines, kept as WAV files
# ---------------------------------------------------------------------------

CACHE_LIMIT_BYTES = 50_000_000  # around 300 spoken lines
PART_PREFIX = "part-"           # a render in progress
PART_MAX_AGE = 3600.0           # ... or one that died, once it is this old
MIN_SPEECH_SECONDS = 0.1        # anything shorter is not a spoken line


def cache_dir() -> Path:
    """Where rendered lines live ($XDG_CACHE_HOME or ~/.cache), created on
    demand. If it cannot be written, this session's tempdir stands in."""
    base = os.environ.get("XDG_CACHE_HOME")
    path = (Path(base) if base else Path.home() / ".cache") / "exercise-coach" / "voice"
    try:
        path.mkdir(parents=True, exist_ok=True)
        if os.access(path, os.W_OK | os.X_OK):
            return path
    except OSError:
        pass
    return Path(session_dir())


def cached_path(text: str, model: str, rate: int) -> Path:
    """The file that holds `text` spoken by `model`, whether it exists or not.
    A replaced model file gets new names, so its old lines are never reused."""
    stat = os.stat(model)
    identity = (text, os.path.basename(model), stat.st_size, stat.st_mtime_ns, rate)
    return cache_dir() / f"{hashlib.sha256(repr(identity).encode()).hexdigest()[:32]}.wav"


def part_path(path: Path) -> Path:
    """Where to render `path` before moving it into place in one step."""
    return path.with_name(f"{PART_PREFIX}{os.getpid()}-{threading.get_ident()}-{path.name}")


def is_speech(path: Path) -> bool:
    return wav_seconds(path) >= MIN_SPEECH_SECONDS


def mark_used(path: Path) -> None:
    """Pruning drops the longest-unused lines first; this keeps `path` young."""
    try:
        os.utime(path)
    except OSError:
        pass


def prune(directory: Path, limit: int = CACHE_LIMIT_BYTES) -> None:
    """Delete the longest-unused lines until the cache fits in `limit` bytes,
    along with abandoned partial renders."""
    lines = []
    for path in directory.glob("*.wav"):
        try:
            stat = path.stat()
            if not path.name.startswith(PART_PREFIX):
                lines.append((stat.st_mtime, stat.st_size, path))
            elif time.time() - stat.st_mtime > PART_MAX_AGE:
                path.unlink()
        except OSError:
            continue  # another coach got there first
    total = sum(size for _, size, _ in lines)
    for _, size, path in sorted(lines):
        if total <= limit:
            return
        try:
            path.unlink(missing_ok=True)
        except OSError:
            continue
        total -= size


# ---------------------------------------------------------------------------
# Lines waiting their turn
# ---------------------------------------------------------------------------

@dataclass(eq=False)
class Line:
    text: str
    queued_at: float
    shown: bool = True  # its caption is already on screen
    stale_after: float = float("inf")  # seconds it may wait for its turn
    cancelled: threading.Event = field(default_factory=threading.Event)
    started: threading.Event = field(default_factory=threading.Event)  # ... or over


class LineQueue:
    """Hands lines to `handle`, one at a time and in order, on a daemon thread
    that exists only while there are lines.

    A line that has waited longer than its `stale_after` seconds goes to
    `on_stale` instead. `handle` must return soon after its line's `cancelled`
    is set, and sets `started` once nobody has to be there for the rest."""

    def __init__(
        self, name: str, handle: Callable[[Line], None], *,
        on_stale: Callable[[Line], None] = lambda _line: None,
        now: Callable[[], float] = time.monotonic,
    ) -> None:
        self._name = name
        self._handle = handle
        self._on_stale = on_stale
        self._now = now
        self._changed = threading.Condition()
        self._waiting: deque[Line] = deque()
        self._current: Line | None = None
        self._running = False

    def put(self, text: str, *, shown: bool = True, stale_after: float = float("inf")) -> None:
        with self._changed:
            self._waiting.append(Line(text, self._now(), shown, stale_after))
            if not self._running:
                threading.Thread(target=self._run, name=self._name, daemon=True).start()
                self._running = True

    def busy(self) -> bool:
        """Is a line being handled or waiting? (A cancelled one no longer counts.)"""
        with self._changed:
            current = self._current
            return bool(self._waiting) or (
                current is not None and not current.cancelled.is_set()
            )

    def clear(self) -> list[Line]:
        """Cancel the current line and forget the waiting ones, which are returned."""
        with self._changed:
            dropped = list(self._waiting)
            self._waiting.clear()
            if self._current is not None:
                self._current.cancelled.set()
            return dropped

    def drop_unshown(self) -> None:
        """Forget every line that is not on screen yet. The current one goes on."""
        with self._changed:
            self._waiting.clear()
            if self._current is not None and not self._current.shown:
                self._current.cancelled.set()

    def keep_newest(self) -> tuple[Line | None, bool]:
        """Forget all lines but the newest. Returns that one, None if there is
        none, and whether the current line was cancelled for it."""
        with self._changed:
            current = self._current
            if current is not None and current.cancelled.is_set():
                current = None
            if not self._waiting:
                return current, False
            newest = self._waiting.pop()
            self._waiting.clear()
            self._waiting.append(newest)
            if current is not None:
                current.cancelled.set()
            return newest, current is not None

    def wait_idle(self, timeout: float | None = None) -> bool:
        """Wait until every line has been handled. False if that took too long."""
        with self._changed:
            return self._changed.wait_for(lambda: not self._running, timeout)

    def _run(self) -> None:
        while True:
            with self._changed:
                self._current = None
                if not self._waiting:
                    self._running = False
                    self._changed.notify_all()
                    return
                line = self._current = self._waiting.popleft()
            try:
                if self._now() - line.queued_at > line.stale_after:
                    self._on_stale(line)
                else:
                    self._handle(line)
            except Exception:
                # Losing one line beats losing all later ones, and an uncaught
                # error would print its traceback over the live screen.
                pass
            finally:
                line.started.set()
