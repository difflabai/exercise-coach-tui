"""Text-to-speech: piper/say/espeak backends, the speech queue, and captions.

`say` returns at once. Its line joins a queue that one background thread speaks
in order, so an automatic line never cuts off the one before it; one about
this very moment (`timely`) is dropped when it would come too late.

Piper's lines are rendered to WAV files and kept, so a line that `prerender`
(or an earlier session) has seen starts immediately. When a voice fails the
next one takes over, starting with the very line that failed; `voice_status`
says so in plain words. After a while the better voice gets another chance: a
headset that was gone for a moment must not cost the rest of the session.
"""

import atexit
import json
import math
import os
import shutil
import signal
import subprocess
import tempfile
import threading
import time
import wave
from collections.abc import Callable, Collection, Iterable, Iterator
from pathlib import Path
from typing import BinaryIO, NamedTuple

from . import voice
from .audio import chime_seconds_left, scale_wav, wait_then_clean, wav_seconds
from .audio import settings as audio_settings

CAPTION_DURATION = 12.0  # seconds to show caption

PIPER_PREFERRED_VOICE = "en_US-ryan-high.onnx"

FALLBACK_VOICES = ("say", "espeak-ng", "espeak")

STALE_AFTER = 10.0        # seconds a timely line may wait for its turn before it is dropped
RETRY_AFTER = 60.0        # seconds a failed voice is left alone; doubles if it fails again
LAST_LINE_STARTS = 2.0    # longest the exit waits for the last line to begin
RENDER_TIMEOUT = 10.0     # seconds piper gets for a line that is due now
PRERENDER_TIMEOUT = 30.0  # ... and for one rendered ahead, at low priority
CHIME_GRACE = 0.05        # lets a chime requested right after a line go first
STOP_GRACE = 0.5          # seconds a process gets to end when it is asked to

_say_procs: list[subprocess.Popen] = []     # speaking, or rendering the line to speak now
_render_procs: list[subprocess.Popen] = []  # rendering ahead
_rendering: dict[Path, threading.Event] = {}  # files being rendered -> set when over
# Guards the three above. Processes are started while holding it, so once
# terminate_say has cancelled a line no process for it can still appear.
_lock = threading.Lock()


class Failure(NamedTuple):
    reason: str
    wait: float = 0.0   # seconds the voice is left alone
    until: float = 0.0  # ... and until when that is (monotonic)


# The key for what plays piper's lines. It can fail while piper is fine, and
# the other way round: lines rendered earlier need no piper.
PLAYER = "piper's player"

# Voices whose last line failed. Replaced, never changed: other threads read it.
_failed: dict[str, Failure] = {}

_caption: str = ""
_caption_time: float = 0.0
_winding_down = False  # the caption goes as soon as its line has been spoken


def current_caption() -> tuple[str, float]:
    """Return (caption text, seconds since it was set)."""
    if _winding_down and not _speech.busy():
        _set_caption("")
    return _caption, time.time() - _caption_time


def _piper_model() -> str | None:
    """Locate a piper voice model. Honors $PIPER_MODEL, otherwise scans common dirs."""
    env = os.environ.get("PIPER_MODEL")
    if env and os.path.isfile(env):
        return env
    dirs = [os.path.expanduser(d) for d in (
        "~/.local/share/piper-voices", "~/piper-voices", "~/.local/share/piper",
    )]
    for d in dirs:
        preferred = os.path.join(d, PIPER_PREFERRED_VOICE)
        if os.path.isfile(preferred):
            return preferred
    for d in dirs:
        if os.path.isdir(d):
            for name in sorted(os.listdir(d)):
                if name.endswith(".onnx"):
                    return os.path.join(d, name)
    return None


def _piper_sample_rate(model: str) -> int:
    try:
        with open(model + ".json") as f:
            return int(json.load(f).get("audio", {}).get("sample_rate", 22050))
    except (OSError, ValueError):
        return 22050


class VoiceStatus(NamedTuple):
    """`backend` speaks the next line (None: nothing can). `degraded` means the
    user should be told; `message` is that sentence, else empty."""
    backend: str | None
    degraded: bool
    message: str


_status: tuple[dict, VoiceStatus] | None = None  # (the failures it is about, status)


def _voices(allowed: Callable[[str], bool]) -> Iterator[str]:
    """The installed voices that are allowed, best first."""
    if (
        allowed("piper") and shutil.which("piper")
        and (shutil.which("aplay") or shutil.which("afplay")) and _piper_model()
    ):
        yield "piper"
    for name in FALLBACK_VOICES:
        if allowed(name) and shutil.which(name):
            yield name


def _due(backend: str) -> bool:
    """May this voice be tried now?"""
    failure = _failed.get(backend)
    return failure is None or time.monotonic() >= failure.until


def _piper_plays() -> bool:
    """May a line that piper has rendered be played now?"""
    return _due(PLAYER) and next(_voices(lambda name: name == "piper"), None) is not None


def _piper_renders() -> bool:
    return _due("piper") and _piper_plays()


def _note_failure(backend: str, failure: Failure | None) -> None:
    """None: the voice works (again)."""
    global _failed
    with _lock:
        others = {name: f for name, f in _failed.items() if name != backend}
        _failed = others if failure is None else {**others, backend: failure}


def _give_up_on(backend: str, reason: str) -> None:
    """Leave a voice alone for a while. Each try costs a silent moment, so one
    that keeps failing gets fewer of them. Two lines can run into the same
    trouble at once, one of them rendered ahead: that counts once."""
    before = _failed.get(backend)
    if before and time.monotonic() < before.until:
        return
    wait = 2 * before.wait if before and before.wait else RETRY_AFTER
    _note_failure(backend, Failure(reason, wait, time.monotonic() + wait))


def retry_voices() -> None:
    """A new workout: every voice may be tried again. What was wrong with it
    stays known until it has spoken."""
    global _failed
    with _lock:
        _failed = {name: Failure(failure.reason) for name, failure in _failed.items()}


def _trouble(voice_name: str, failed: dict[str, Failure]) -> Failure | None:
    """What is wrong with a voice. Piper's has two parts."""
    return failed.get(voice_name) or (failed.get(PLAYER) if voice_name == "piper" else None)


def _describe_status(backend: str | None, failed: dict[str, Failure]) -> VoiceStatus:
    # A voice that is only there to stand in for this one is not missed.
    voices = ("piper", *FALLBACK_VOICES)
    better = voices[:voices.index(backend)] if backend else voices
    problems = " ".join(
        f"{name}: {failure.reason}." for name in better if (failure := _trouble(name, failed))
    )
    if backend is None:
        why = problems or "No voice program is installed."
        return VoiceStatus(None, True, f"{why} Captions still show every line.")
    if problems:
        return VoiceStatus(backend, True, f"{problems} Using {backend} instead.")
    return VoiceStatus(backend, False, "")


def voice_status() -> VoiceStatus:
    """Which voice speaks, and whether another had to stand in for it. Cheap
    enough to call on every frame: it only looks again after a failure, or
    when a voice that failed has spoken again."""
    global _status
    failed = _failed
    if _status is None or _status[0] is not failed:
        backend = next(_voices(lambda name: not _trouble(name, failed)), None)
        _status = failed, _describe_status(backend, failed)
    return _status[1]


# ---------------------------------------------------------------------------
# Processes
# ---------------------------------------------------------------------------

def _spawn(
    cmd: list[str], procs: list[subprocess.Popen], cancelled: threading.Event,
    stdin: int | BinaryIO = subprocess.DEVNULL,
) -> subprocess.Popen | None:
    """Start `cmd` and track it in `procs`. None if cancelled or not startable.

    A session of its own keeps Ctrl-C and a closing terminal away from it: the
    app decides what is cut off (terminate_say), and a line it leaves running
    at exit is heard to the end."""
    with _lock:
        if cancelled.is_set():
            return None
        try:
            proc = subprocess.Popen(
                cmd, stdin=stdin, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                start_new_session=True,
            )
        except OSError:
            return None
        procs.append(proc)
        return proc


def _limited(cmd: list[str], seconds: float) -> list[str]:
    """`cmd` with an end of its own, soon after the app would have stopped it.
    Speech may outlive the app, and then nobody else is there to end a player
    that hangs. The -k is for one that ignores being asked."""
    if not shutil.which("timeout"):  # part of coreutils, so not on macOS
        return cmd
    return ["timeout", "-k", "1", str(math.ceil(seconds) + 1), *cmd]


def _reap() -> None:
    """Drop finished procs from the live lists, reaping their exit status."""
    with _lock:
        for procs in (_say_procs, _render_procs):
            procs[:] = [p for p in procs if p.poll() is None]


def _stop(procs: list[subprocess.Popen]) -> None:
    """Terminate `procs` and reap them, by force if they do not go quietly."""
    for p in procs:
        try:
            p.terminate()
        except OSError:
            pass
    for p in procs:
        try:
            p.wait(timeout=STOP_GRACE)
        except subprocess.TimeoutExpired:
            try:
                os.killpg(p.pid, signal.SIGKILL)  # _spawn gave it a group of its own
                p.wait(timeout=STOP_GRACE)
            except (OSError, subprocess.TimeoutExpired):
                pass
        except OSError:
            pass


# ---------------------------------------------------------------------------
# Piper: render to a cached WAV, then play that
# ---------------------------------------------------------------------------

def _run_piper(
    text: str, model: str, out: Path, cancelled: threading.Event, background: bool,
) -> str | None:
    """Render `text` into the file `out`. Returns what went wrong, or None."""
    cmd = ["piper", "--model", model, "--output_file", str(out)]
    if background and shutil.which("nice"):
        cmd = ["nice", "-n", "10", *cmd]
    proc = _spawn(
        cmd, _render_procs if background else _say_procs, cancelled, subprocess.PIPE,
    )
    if proc is None:
        return "it could not be started"
    try:
        proc.communicate(
            text.encode() + b"\n", timeout=PRERENDER_TIMEOUT if background else RENDER_TIMEOUT,
        )
    except subprocess.TimeoutExpired:
        # Look once more before blaming piper: the clock also runs while the
        # whole app is suspended.
        if proc.poll() is None:
            _stop([proc])
            return "it took too long"
    except (OSError, ValueError):
        pass  # its end of the pipe is gone; the exit code tells why
    finally:
        _reap()
    if proc.returncode != 0:
        return f"it stopped with exit code {proc.returncode}"
    if not voice.is_speech(out):
        return "it produced no sound"
    return None


def _render(text: str, cancelled: threading.Event, *, background: bool = False) -> Path | None:
    """The WAV of `text` in piper's voice, rendered now unless it is cached.

    None if there is none to play: cancelled, still being rendered by the other
    thread after a fair wait, or piper failed, now or not long ago."""
    try:
        model = _piper_model()
        if model is None:
            return None
        path = voice.cached_path(text, model, _piper_sample_rate(model))
        if voice.is_speech(path):
            voice.mark_used(path)
            return path
        if not _due("piper"):
            return None
        with _lock:
            elsewhere = _rendering.get(path)
            if elsewhere is None:
                over = _rendering[path] = threading.Event()
        if elsewhere is not None:
            deadline = time.monotonic() + RENDER_TIMEOUT
            while not elsewhere.wait(0.02) and time.monotonic() < deadline:
                if cancelled.is_set():
                    return None
            return path if voice.is_speech(path) else None
        part = voice.part_path(path)
        try:
            problem = _run_piper(text, model, part, cancelled, background)
            if problem is None:
                os.replace(part, path)
                voice.prune(path.parent)
                if "piper" in _failed:
                    _note_failure("piper", None)
                return path
        finally:
            with _lock:
                del _rendering[path]
            over.set()
            part.unlink(missing_ok=True)
    except OSError:
        problem = "its files could not be read or saved"
    if not cancelled.is_set():
        _give_up_on("piper", problem)
    return None


def _at_volume(path: Path, volume: float) -> BinaryIO:
    """The WAV at `path` as an open file, scaled to `volume`.

    A nameless file (not a pipe) for the player's stdin: nothing to clean up,
    and nothing that breaks off when the app exits in the middle of a line."""
    if volume >= 1.0:
        return open(path, "rb")
    scaled = tempfile.TemporaryFile()
    scaled.write(scale_wav(path.read_bytes(), volume))
    scaled.seek(0)
    return scaled


class Speaking(NamedTuple):
    backend: str
    proc: subprocess.Popen
    timeout: float  # seconds after which it must be stuck


def _start_piper(text: str, cancelled: threading.Event) -> Speaking | None:
    """Render `text` (or find it in the cache) and start playing it."""
    path = _render(text, cancelled)
    if path is None:
        return None
    cancelled.wait(chime_seconds_left())  # one may have started while it rendered
    volume, seconds = audio_settings.effective(), wav_seconds(path) + 5
    if shutil.which("aplay"):
        try:
            with _at_volume(path, volume) as wav:
                cmd = _limited(["aplay", "-q", "-"], seconds)
                proc = _spawn(cmd, _say_procs, cancelled, wav)
        except (OSError, EOFError, wave.Error):
            proc = None
    else:
        cmd = _limited(["afplay", "-v", f"{volume:.2f}", str(path)], seconds)
        proc = _spawn(cmd, _say_procs, cancelled)
    if proc is None:
        if not cancelled.is_set():
            _note_failure(PLAYER, Failure("its sound could not be played"))
        return None
    return Speaking("piper", proc, seconds)


# ---------------------------------------------------------------------------
# Speaking a line
# ---------------------------------------------------------------------------

def _tts_fallback_cmd(text: str, tried: Collection[str] = ()) -> list[str]:
    """Single-command TTS fallback when piper isn't available: the first voice
    that is installed, has not failed lately, and was not `tried` for this line.

    Volume mapping per backend: macOS `say` gets inline `[[volm N]]` markup
    (0.0-1.0), espeak-ng/espeak get `-a` amplitude mapped to 0-100 so full
    volume equals espeak's nominal default of 100 (the flag goes to 200, but
    that overdrives/clips and would make every level louder than the app's
    pre-volume-control baseline)."""
    vol = audio_settings.effective()
    name = next(_voices(lambda v: v != "piper" and v not in tried and _due(v)), None)
    if name is None:
        return []
    if name == "say":
        return ["say", f"[[volm {vol:.2f}]] {text}"]
    # The space keeps a line like "-5 to go" from being read as an option.
    return [name, "-a", str(int(round(vol * 100))), f" {text}" if text[:1] == "-" else text]


def _start_say(
    text: str, cancelled: threading.Event | None = None, tried: Collection[str] = (),
) -> Speaking | None:
    """Kick off TTS for `text` on the best voice that starts: piper, then the
    single-command fallbacks. None if cancelled, or if nothing can speak."""
    cancelled = cancelled or threading.Event()
    if "piper" not in tried and _piper_plays():
        speaking = _start_piper(text, cancelled)
        if speaking is not None:
            return speaking
    seconds = 10 + len(text) / 5
    while not cancelled.is_set() and (cmd := _tts_fallback_cmd(text, tried)):
        proc = _spawn(_limited(cmd, seconds), _say_procs, cancelled)
        if proc is not None:
            return Speaking(cmd[0], proc, seconds)
        if not cancelled.is_set():
            _give_up_on(cmd[0], "it could not be started")
    return None


def _spoken(speaking: Speaking, cancelled: threading.Event) -> bool:
    """Wait for the line to end. False if its voice failed."""
    try:
        code = speaking.proc.wait(timeout=speaking.timeout)
        problem = f"it stopped with exit code {code}"
    except subprocess.TimeoutExpired:
        _stop([speaking.proc])
        code, problem = None, "it got stuck"
    _reap()
    if cancelled.is_set():
        return True
    part = PLAYER if speaking.backend == "piper" else speaking.backend
    if code == 0:
        if part in _failed:
            _note_failure(part, None)
        return True
    if part == PLAYER and code is not None:
        # That costs no time, and the next line may well be heard again.
        _note_failure(part, Failure(problem))
    else:
        _give_up_on(part, problem)
    return False


def _speak_line(line: voice.Line) -> None:
    """Speech thread: say one line, on the next voice if the first one fails."""
    line.cancelled.wait(CHIME_GRACE)
    line.cancelled.wait(chime_seconds_left())
    if line.cancelled.is_set():
        return
    _show(line)
    tried: list[str] = []
    while audio_settings.effective() > 0.0:
        speaking = _start_say(line.text, line.cancelled, tried)
        if speaking is None:
            return
        line.started.set()
        if _spoken(speaking, line.cancelled):
            return
        tried.append(speaking.backend)


def _prerender_line(line: voice.Line) -> None:
    if _piper_renders():
        _render(line.text, line.cancelled, background=True)


# ---------------------------------------------------------------------------
# Captions
# ---------------------------------------------------------------------------

def _set_caption(text: str) -> None:
    global _caption, _caption_time, _winding_down
    _caption = text
    _caption_time = time.time()
    _winding_down = False


def _show(line: voice.Line) -> None:
    """Caption a line that had to wait, now that its turn has come."""
    if not line.shown:
        line.shown = True
        _set_caption(line.text)


_speech = voice.LineQueue("speech", _speak_line, on_stale=_show)
_ahead = voice.LineQueue("prerender", _prerender_line)


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------

def terminate_say() -> None:
    """Silence speech at once: forget the queued lines and stop the one in
    flight, reaping its process (no zombies). Of the forgotten lines the newest
    still gets its caption."""
    dropped = _speech.clear()
    with _lock:
        procs = [p for p in _say_procs if p.poll() is None]
        _say_procs.clear()
    _stop(procs)
    if dropped:
        _show(dropped[-1])


def wind_down() -> None:
    """The screen that the lines so far belong to is gone, and nothing new is
    said yet. The current line is spoken to its end and takes its caption
    along; the ones after it are forgotten."""
    global _winding_down
    _speech.drop_unshown()
    _winding_down = True


# NOTE: deliberately no atexit hook for speech. On a normal exit the utterance
# in flight should keep playing detached, exactly like the original single-file
# app; init reaps the orphaned process. Lines still queued are lost, so call
# leave_last_line() first. The paths that must silence speech (Ctrl-C, suspend,
# pause, mute) call terminate_say() explicitly.


def leave_last_line() -> None:
    """For the way out: of all that is being said and queued only the newest
    line remains. Returns once that one has started, for it needs nobody any
    more; if it does not start soon, it is dropped."""
    with _lock:  # the newest line cannot start yet, so what runs is not its own
        newest, cut = _speech.keep_newest()
        procs = [p for p in _say_procs if cut and p.poll() is None]
    _stop(procs)
    if newest is not None and not newest.started.wait(LAST_LINE_STARTS):
        terminate_say()


@atexit.register
def _stop_rendering() -> None:
    """Nobody will play what is being rendered ahead now."""
    _ahead.clear()
    with _lock:
        procs = list(_render_procs)

    def clean() -> None:
        for p in procs:
            if p.poll() is None:
                p.kill()
        _ahead.wait_idle(0.5)  # its thread removes the unfinished file

    wait_then_clean(lambda: _stop(procs), clean)


def wait_for_speech(timeout: float) -> bool:
    """Wait until everything queued has been spoken. False if that took longer
    than `timeout` seconds; speech then simply goes on."""
    return _speech.wait_idle(timeout)


def _clean(text: str) -> str:
    """One line, single spaces: what is spoken, and what the cache is keyed on."""
    return " ".join(text.split())


def _pronounceable(text: str) -> bool:
    """A line of only dots or emoji makes piper fail, though nothing is broken."""
    return any(ch.isalnum() for ch in text)


def prerender(lines: Iterable[str | None]) -> None:
    """Render lines into the cache in the background, one at a time, at low
    priority, so that they later start instantly. Pass them in the order they
    will be spoken; empty ones are skipped. Does nothing when muted or when
    piper is not the voice."""
    if audio_settings.effective() <= 0.0 or not _piper_renders():
        return
    for text in dict.fromkeys(_clean(line) for line in lines if line):
        if _pronounceable(text):
            _ahead.put(text)


def _submit(text: str, shown: bool, stale_after: float = math.inf) -> None:
    """The one way into the speech queue."""
    _speech.put(text, shown=shown, stale_after=stale_after)


def say(text: str, *, interrupt: bool = False, timely: bool = False) -> None:
    """Non-blocking speech, after whatever is being said. `interrupt=True` drops
    the current and queued lines first. A `timely` line is about this very
    moment: if its turn does not come soon, it is only captioned.

    The caption appears when the line's turn comes: at once if nothing is being
    said. Muted/zero volume: it still fires at once (it is the no-audio
    channel), only the speech is skipped."""
    if interrupt:
        terminate_say()
    spoken = _clean(text)
    audible = audio_settings.effective() > 0.0 and _pronounceable(spoken)
    shown = not (audible and _speech.busy())
    if shown:
        _set_caption(text)
    if audible:
        _submit(spoken, shown, STALE_AFTER if timely else math.inf)


def speak(line: str | None, *, interrupt: bool = False) -> None:
    """Say a line if it exists. Skip silently if null/empty."""
    if line:
        say(line, interrupt=interrupt)
