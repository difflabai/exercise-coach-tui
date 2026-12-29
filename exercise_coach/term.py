"""Terminal helpers: single keypresses, waiting for one, and leaving cleanly."""

import atexit
import contextlib
import os
import re
import select
import signal
import sys
import termios
import time
import tty
from collections.abc import Iterator


class WorkoutPaused(Exception):
    """Raised when user presses Ctrl-Z to suspend to shell."""
    pass


# ---------------------------------------------------------------------------
# Terminal modes
# ---------------------------------------------------------------------------

_old_term = None

# Asks the terminal to put markers around pasted text, so that a paste arrives
# as one key instead of as a hundred of them.
_PASTE_MARKERS_ON, _PASTE_MARKERS_OFF = b"\x1b[?2004h", b"\x1b[?2004l"


def enter_cbreak() -> None:
    """Deliver keys one by one, unechoed. No-op when that is already so."""
    global _old_term
    if _old_term is not None:
        return
    _pending_keys.clear()  # setcbreak flushes the raw bytes behind them
    try:
        fd = sys.stdin.fileno()
        _old_term = termios.tcgetattr(fd)
        tty.setcbreak(fd)
        # setcbreak leaves ISIG enabled, so without this the kernel consumes
        # Ctrl-Z as SUSP and stops the process dead — read_key would never see
        # byte 0x1a and the graceful save-and-suspend path could never run.
        # Disable just the SUSP character (0 = _POSIX_VDISABLE on Linux/macOS)
        # so Ctrl-Z becomes a readable key while Ctrl-C keeps raising
        # KeyboardInterrupt via ISIG.
        mode = termios.tcgetattr(fd)
        mode[6][termios.VSUSP] = b"\x00"
        termios.tcsetattr(fd, termios.TCSADRAIN, mode)
        os.write(fd, _PASTE_MARKERS_ON)
    except (termios.error, ValueError, OSError):
        pass


def restore_terminal() -> None:
    global _old_term
    if _old_term is not None:
        try:
            fd = sys.stdin.fileno()
            termios.tcsetattr(fd, termios.TCSADRAIN, _old_term)
            os.write(fd, _PASTE_MARKERS_OFF)
        except (termios.error, ValueError, OSError):
            pass
        _old_term = None


atexit.register(restore_terminal)


@contextlib.contextmanager
def cbreak() -> Iterator[None]:
    """Single keypresses inside the block. Blocks nest: only the outermost one
    changes the terminal, and it always changes it back."""
    outermost = _old_term is None
    try:
        if outermost:
            enter_cbreak()
        yield
    finally:
        if outermost:
            restore_terminal()


_FATAL_SIGNALS = (signal.SIGTERM, signal.SIGHUP, signal.SIGQUIT)


def _exit_on_signal(signum: int, _frame) -> None:
    # A terminal that goes away sends more than one. The next must not cut
    # short what is being saved because of the first.
    for each in _FATAL_SIGNALS:
        signal.signal(each, signal.SIG_IGN)
    raise SystemExit(128 + signum)


@contextlib.contextmanager
def unwind_on_signals() -> Iterator[None]:
    """Turn being killed, or the terminal going away, into SystemExit inside
    the block, so that every `finally` on the way out gets to run."""
    previous = {}
    try:
        for signum in _FATAL_SIGNALS:
            # Only the main thread may do this. One ignored on purpose (nohup)
            # stays ignored.
            with contextlib.suppress(ValueError):
                if signal.getsignal(signum) == signal.SIG_DFL:
                    previous[signum] = signal.signal(signum, _exit_on_signal)
        yield
    finally:
        for signum, handler in previous.items():
            if signal.getsignal(signum) == _exit_on_signal:  # still waiting for one
                signal.signal(signum, handler)


def take_keys_from_terminal() -> None:
    """After a workout was piped in, or stdin is closed: the keys still come
    from the terminal, if there is one."""
    if sys.stdin.isatty() or not sys.stdout.isatty():
        return
    with contextlib.suppress(OSError, ValueError):
        terminal = os.open("/dev/tty", os.O_RDWR)
        os.dup2(terminal, sys.stdin.fileno())
        os.close(terminal)


def swallow_enter(seconds: float) -> None:
    """Give an Enter pressed out of habit, after a paste that ended by itself,
    `seconds` to arrive, and drop it: it would skip the first screen."""
    if sys.stdin.isatty():
        stdin_ready(seconds)
        with contextlib.suppress(termios.error, ValueError, OSError):
            termios.tcflush(sys.stdin.fileno(), termios.TCIFLUSH)


def tolerate_encoding() -> None:
    """Without UTF-8 a terminal shows "?" for what it lacks; do not crash."""
    encoding = getattr(sys.stdout, "encoding", None) or "utf-8"
    if not encoding.lower().startswith("utf"):
        with contextlib.suppress(AttributeError, ValueError):
            sys.stdout.reconfigure(errors="replace")


# ---------------------------------------------------------------------------
# Waiting for input
# ---------------------------------------------------------------------------

# Stdin ended (a pipe, not a keyboard): it reads as "ready" for ever after.
_at_eof = False


def stdin_ready(timeout: float = 0) -> bool:
    try:
        return bool(select.select([sys.stdin], [], [], timeout)[0])
    except (ValueError, OSError):
        return False


def wait_for_key(timeout: float) -> None:
    """Sleep until a key arrives, but at most `timeout` seconds."""
    if _pending_keys or timeout <= 0:
        return
    ends = time.monotonic() + timeout
    if _at_eof or not stdin_ready(timeout):
        # Also when stdin cannot be waited on, which returns at once.
        time.sleep(max(0.0, ends - time.monotonic()))


def drain_stdin() -> None:
    # Type-ahead already split into keys must be flushed with the raw bytes.
    _pending_keys.clear()
    while stdin_ready():
        try:
            if not os.read(sys.stdin.fileno(), 1024):
                break
        except OSError:
            break


# ---------------------------------------------------------------------------
# Keys
# ---------------------------------------------------------------------------

# Named key sequences ("\x1bO..." are the application-cursor-mode variants).
# A lone \x1b is the Escape key itself.
_KEY_NAMES = {
    b"\n": "enter", b"\r": "enter",
    b"\x1a": "ctrl-z",
    b"\x1b": "esc",
    b"\x1b[A": "up", b"\x1b[B": "down", b"\x1b[C": "right", b"\x1b[D": "left",
    b"\x1bOA": "up", b"\x1bOB": "down", b"\x1bOC": "right", b"\x1bOD": "left",
}

# Escape sequences, longest first, so "\x1b[A" wins over its "\x1b" prefix.
_ESC_SEQS = sorted(
    (seq for seq in _KEY_NAMES if len(seq) > 1 and seq.startswith(b"\x1b")),
    key=len, reverse=True,
)

# Keys split from a chunk but not yet returned by read_key().
_pending_keys: list[str] = []


def split_keys(raw: bytes) -> list[str]:
    """Split one os.read chunk into individual keypresses.

    Key auto-repeat (or two presses within one poll window) coalesces several
    escape sequences / characters into a single read; matching the whole chunk
    at once would silently drop every key in it. Unknown CSI/SS3 sequences
    (Home, F-keys, ...) are consumed through their final byte and dropped so
    their payload never leaks in as ordinary characters."""
    keys: list[str] = []
    i, n = 0, len(raw)
    while i < n:
        if raw[i] == 0x1B:
            for seq in _ESC_SEQS:
                if raw.startswith(seq, i):
                    keys.append(_KEY_NAMES[seq])
                    i += len(seq)
                    break
            else:
                if raw[i + 1:i + 2] in (b"[", b"O"):
                    # Unknown escape sequence: skip parameter bytes up to the
                    # final byte (0x40-0x7E) and drop the whole thing.
                    j = i + 2
                    while j < n and not 0x40 <= raw[j] <= 0x7E:
                        j += 1
                    i = j + 1
                else:
                    keys.append("esc")
                    i += 1
            continue
        one = raw[i:i + 1]
        if one in _KEY_NAMES:
            keys.append(_KEY_NAMES[one])
            i += 1
            continue
        # Plain text run up to the next special byte: one key per decoded
        # character (multi-byte UTF-8 stays a single key).
        j = i + 1
        while j < n and raw[j] != 0x1B and raw[j:j + 1] not in _KEY_NAMES:
            j += 1
        keys.extend(raw[i:j].decode("utf-8", errors="ignore").lower())
        i = j
    return keys


# An arrow key whose bytes are still on their way looks like Escape; so does
# any sequence cut off before its final byte.
_UNFINISHED_SEQ = re.compile(rb"\x1b(?:[\[O][0-?]*)?\Z")
SEQ_WAIT = 0.025  # seconds the rest of a sequence gets

_PASTE_START, _PASTE_END = b"\x1b[200~", b"\x1b[201~"
PASTE_WAIT = 0.25    # seconds of silence that end a paste without an end marker
TYPED_AT_ONCE = 20   # more bytes than fingers produce between two reads

_pasted = ""


def _read_more(raw: bytes, timeout: float) -> bytes:
    """`raw` plus the next chunk, or `raw` itself if none comes in time."""
    return raw + os.read(sys.stdin.fileno(), 4096) if stdin_ready(timeout) else raw


def _looks_pasted(raw: bytes) -> bool:
    """For terminals without paste markers. A held-down key repeats itself, so
    it never has this many different bytes."""
    if b"\x1b" in raw:
        return False
    return (raw.lstrip()[:1] == b"{" and len(raw) > 1) or (
        len(raw) >= TYPED_AT_ONCE and len(set(raw)) > 4
    )


def _keys_with_paste(raw: bytes) -> list[str]:
    """The keys in `raw`, in which a paste is the one key "paste"."""
    global _pasted
    before, marker, body = raw.partition(_PASTE_START)
    if not marker:
        before, body = b"", raw
    while _PASTE_END not in body:
        longer = _read_more(body, PASTE_WAIT)
        if longer == body:
            break
        body = longer
    body, _, after = body.partition(_PASTE_END)
    text = body.decode("utf-8", errors="replace")
    _pasted = text.replace("\r\n", "\n").replace("\r", "\n")
    return [*split_keys(before), "paste", *split_keys(after)]


def take_paste() -> str:
    """The text behind the last "paste" key, once."""
    global _pasted
    text, _pasted = _pasted, ""
    return text


def read_key() -> str:
    """Read a single keypress. Returns the character, or a name for special
    keys: 'enter', 'esc', 'ctrl-z', 'up'/'down'/'left'/'right'. When one read
    chunk holds several keypresses the extras are queued for later calls.
    Pasted text is the single key 'paste'; take_paste() returns it."""
    global _at_eof
    if _pending_keys:
        return _pending_keys.pop(0)
    if _at_eof or not stdin_ready():
        return ""
    raw = os.read(sys.stdin.fileno(), 1024)
    if not raw:
        _at_eof = True
        return ""
    while _UNFINISHED_SEQ.search(raw):
        longer = _read_more(raw, SEQ_WAIT)
        if longer == raw:
            break
        raw = longer
    keys = _keys_with_paste(raw) if _PASTE_START in raw or _looks_pasted(raw) else split_keys(raw)
    if not keys:
        return ""
    _pending_keys.extend(keys[1:])
    return keys[0]


REPEAT_GAP = 0.1  # seconds; repeats come 30 to 90 ms apart, taps do not

_last_press = ("", 0.0)


def held_down(key: str) -> bool:
    """Is this press the auto-repeat of a key that is being held? Ask once for
    every key read. The first repeat comes too late to tell from a tap."""
    global _last_press
    last_key, at = _last_press
    _last_press = key, time.monotonic()
    return key == last_key and _last_press[1] - at < REPEAT_GAP
