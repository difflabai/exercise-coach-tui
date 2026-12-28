"""Sound effects: tone generation and playback, plus the master AudioSettings."""

import array
import atexit
import functools
import hashlib
import io
import math
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import wave
from collections.abc import Callable
from pathlib import Path

from .settings import load_data, save_data

# ---------------------------------------------------------------------------
# Master volume / mute
# ---------------------------------------------------------------------------

def _clamp(volume: float) -> float:
    """Clamp to 0.0-1.0, rounded to 2 decimals so 10% steps stay exact."""
    return min(1.0, max(0.0, round(volume, 2)))


class AudioSettings:
    """Master volume (0.0-1.0, default 0.7) and mute. Shared instance: `settings`.

    Steps are 10% and clamped. User-driven changes (step_up/step_down/
    toggle_mute) are persisted to config.toml; `set_volume` and direct
    attribute writes (CLI flags) deliberately are not, so flags override for
    one run without sticking.
    """

    STEP = 0.1

    def __init__(self, volume: float = 0.7, muted: bool = False) -> None:
        self.volume = _clamp(volume)
        self.muted = muted

    def set_volume(self, volume: float) -> None:
        self.volume = _clamp(volume)

    def step_up(self) -> None:
        self.set_volume(self.volume + self.STEP)
        save_settings("volume")

    def step_down(self) -> None:
        self.set_volume(self.volume - self.STEP)
        save_settings("volume")

    def toggle_mute(self) -> None:
        self.muted = not self.muted
        save_settings("muted")

    def effective(self) -> float:
        """Playback level: 0.0 when muted, else the master volume."""
        return 0.0 if self.muted else self.volume

    def percent(self) -> int:
        return int(round(self.volume * 100))


settings = AudioSettings()


def load_settings() -> None:
    """Load persisted volume/mute into `settings`. Missing/corrupt file keeps defaults."""
    data = load_data()
    try:
        settings.set_volume(float(data.get("volume", settings.volume)))
        settings.muted = bool(data.get("muted", settings.muted))
    except (ValueError, TypeError):
        pass


def save_settings(*keys: str) -> None:
    """Persist the named keys ("volume"/"muted"; no args = both) via
    settings.py's merge-on-save.

    Merging matters: CLI flags override for one run without being persisted,
    so a toggle_mute must write only "muted" — writing both would silently
    replace the saved volume with a transient --volume flag value."""
    save_data({key: getattr(settings, key) for key in keys or ("volume", "muted")})


# ---------------------------------------------------------------------------
# PCM scaling (audioop was removed in 3.13 — this is the pure replacement)
# ---------------------------------------------------------------------------

def scale_pcm(data: bytes, factor: float) -> bytes:
    """Scale raw signed 16-bit little-endian PCM by `factor` (0.0-1.0).

    Pure Python: int16 samples are multiplied and truncated. A trailing odd
    byte (mid-sample split) is passed through untouched.
    """
    if factor >= 1.0:
        return data
    if factor <= 0.0:
        return b"\x00" * len(data)
    tail = b""
    if len(data) % 2:
        data, tail = data[:-1], data[-1:]
    samples = array.array("h")
    samples.frombytes(data)
    if sys.byteorder == "big":
        samples.byteswap()
    for i in range(len(samples)):
        samples[i] = int(samples[i] * factor)
    if sys.byteorder == "big":
        samples.byteswap()
    return samples.tobytes() + tail


def scale_wav(data: bytes, factor: float) -> bytes:
    """Return a copy of a 16-bit WAV with its samples scaled by `factor`."""
    if factor >= 1.0:
        return data
    with wave.open(io.BytesIO(data), "rb") as w:
        params = w.getparams()
        frames = w.readframes(w.getnframes())
    buf = io.BytesIO()
    with wave.open(buf, "wb") as out:
        out.setparams(params)
        out.writeframes(scale_pcm(frames, factor))
    return buf.getvalue()


def wav_seconds(source: bytes | str | Path) -> float:
    """Playing time of a WAV (its bytes, or its path); 0.0 if it cannot be read."""
    try:
        with wave.open(io.BytesIO(source) if isinstance(source, bytes) else str(source), "rb") as w:
            return w.getnframes() / w.getframerate()
    except (OSError, EOFError, wave.Error, ZeroDivisionError):
        return 0.0


_sound_dir: str | None = None
_sound_files: dict[str, str] = {}
_players: list[subprocess.Popen] = []
_quiet_at: float = 0.0  # monotonic time at which the last chime has rung out

# How long a player takes from being started to being heard.
PLAYER_STARTUP = 0.05
PLAYER_TIMEOUT = 5.0  # no chime is half as long
EXIT_GRACE = 3.0      # seconds a chime gets to ring out when the app ends


def wait_then_clean(wait: Callable[[], None], clean: Callable[[], None]) -> None:
    """For the way out. Ctrl-C means that the user will not `wait`; it must not
    keep the app from cleaning up, nor end in a traceback. `clean` is quick,
    and starts over if it was interrupted."""
    try:
        wait()
        clean()
    except KeyboardInterrupt:
        signal.signal(signal.SIGINT, signal.SIG_IGN)
        clean()


def _cleanup_sounds() -> None:
    """Remove the per-session tempdir, but only after giving any in-flight
    player a moment to finish — otherwise the rmtree could delete a WAV out
    from under a just-spawned aplay/afplay (silencing the final chime). One
    that hangs must not outlive the app."""
    deadline = time.monotonic() + EXIT_GRACE

    def ring_out() -> None:
        for p in _players:
            try:
                p.wait(timeout=max(0.0, deadline - time.monotonic()))
            except (OSError, subprocess.TimeoutExpired):
                pass

    def clean() -> None:
        for p in _players:
            if p.poll() is None:
                p.kill()
        if _sound_dir is not None:
            shutil.rmtree(_sound_dir, ignore_errors=True)

    wait_then_clean(ring_out, clean)


def stop_sounds() -> None:
    """Stop any in-flight tone players (hard mute). Each has a thread waiting
    to reap it, so just terminate the live ones."""
    global _quiet_at
    _quiet_at = 0.0
    for p in _players:
        if p.poll() is None:
            try:
                p.terminate()
            except OSError:
                pass


def chime_seconds_left() -> float:
    """Seconds until the chimes started so far have rung out (0.0 = quiet now)."""
    return max(0.0, _quiet_at - time.monotonic())


def session_dir() -> str:
    """The per-session tempdir, made on first use and removed at interpreter
    exit, so playback never leaks orphaned WAVs. In an app that is left open
    for days the system may clean it up; then there is a new one."""
    global _sound_dir
    if _sound_dir is None:
        atexit.register(_cleanup_sounds)
    if _sound_dir is None or not os.path.isdir(_sound_dir):
        _sound_dir = tempfile.mkdtemp(prefix="exercise-coach-")
    return _sound_dir


def _sound_path(sound_data: bytes) -> str:
    """Return the path of a temp WAV for `sound_data`, writing it once per session."""
    key = hashlib.sha256(sound_data).hexdigest()[:16]
    path = _sound_files.get(key)
    if path is None or not os.path.exists(path):
        path = os.path.join(session_dir(), f"{key}.wav")
        with open(path, "wb") as f:
            f.write(sound_data)
        _sound_files[key] = path
    return path


# ---------------------------------------------------------------------------
# Chimes
# ---------------------------------------------------------------------------

SAMPLE_RATE = 44100

# Every chime is built from these notes of C major, so any two that overlap
# still agree with each other.
C5, E5, G5, C6, E6 = 523.25, 659.26, 783.99, 1046.50, 1318.51

# The sound of one note: (multiple of its pitch, level, share of the ring time).
# The brighter partials die away first, as they do on a struck wooden bar.
PARTIALS = ((1, 1.0, 1.0), (2, 0.28, 0.5), (3, 0.10, 0.3))

ATTACK_MS = 5
RELEASE_MS = 40


def _ramp(n: int) -> list[float]:
    """n steps from 0 up to 1 along a half cosine: no corner at either end."""
    return [0.5 - 0.5 * math.cos(math.pi * i / n) for i in range(n)]


def _note(frequency: float, n_samples: int, ring_ms: float) -> list[float]:
    """One struck note: soft attack, then every partial fading at its own rate."""
    total = [0.0] * n_samples
    for multiple, level, ring_share in PARTIALS:
        # Each partial is a spinning, shrinking vector, which costs one complex
        # multiplication per sample instead of a sine and an exponential.
        decay = -1000 / (ring_ms * ring_share * SAMPLE_RATE)
        turn = 2 * math.pi * frequency * multiple / SAMPLE_RATE
        step = complex(math.cos(turn), math.sin(turn)) * math.exp(decay)
        spin = complex(level, 0.0)
        for i in range(n_samples):
            total[i] += spin.imag
            spin *= step
    for i, gain in enumerate(_ramp(min(n_samples, SAMPLE_RATE * ATTACK_MS // 1000))):
        total[i] *= gain
    return total


def _chime(
    notes: list[tuple[int, float, float]], duration_ms: int, volume: float = 1.0,
    ring_ms: float = 200,
) -> bytes:
    """A WAV of (start ms, frequency, level) notes, each ringing on under the
    next until a soft release. The loudest sample sits exactly at `volume`."""
    n_samples = SAMPLE_RATE * duration_ms // 1000
    mix = [0.0] * n_samples
    for start_ms, frequency, level in notes:
        first = SAMPLE_RATE * start_ms // 1000
        for i, sample in enumerate(_note(frequency, n_samples - first, ring_ms), first):
            mix[i] += level * sample
    release = min(n_samples // 3, SAMPLE_RATE * RELEASE_MS // 1000)
    for i, gain in enumerate(_ramp(release), 1):
        mix[-i] *= gain
    scale = volume * 32767 / max(map(abs, mix))
    pcm = array.array("h", [int(s * scale) for s in mix])  # wave wants native order
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(SAMPLE_RATE)
        wf.writeframes(pcm.tobytes())
    return buf.getvalue()


def _generate_tone(frequency: float, duration_ms: int, volume: float = 0.5) -> bytes:
    """A single note as raw WAV bytes."""
    return _chime([(0, frequency, 1.0)], duration_ms, volume)


@functools.cache
def sound_set_complete() -> bytes:
    """Two notes up: one more set done."""
    return _chime([(0, G5, 0.8), (120, C6, 1.0)], 320)


@functools.cache
def sound_group_complete() -> bytes:
    """Three notes up, ending where the set chime ends but fuller."""
    return _chime([(0, E5, 0.8), (100, G5, 0.8), (200, C6, 1.0), (200, E6, 0.35)], 450)


@functools.cache
def sound_rest_done() -> bytes:
    """One clear ping when rest finishes. It rings longest of the short chimes,
    because it has to be noticed from across the room."""
    return _chime([(0, C6, 1.0), (0, C5, 0.4)], 300, ring_ms=350)


@functools.cache
def sound_rest_warning() -> bytes:
    # Pre-rest-end tick at T-5s (recommendations §7): a single soft blip,
    # deliberately shorter and quieter than the rest-done ding — generated
    # below full amplitude, then scaled by the master volume like every tone.
    return _generate_tone(E5, 120, 0.4)


@functools.cache
def sound_tick() -> bytes:
    """One beat of a countdown: the shortest and among the softest."""
    return _generate_tone(G5, 70, 0.35)


@functools.cache
def sound_go() -> bytes:
    """The beat after the ticks: an octave leap, start now."""
    return _chime([(0, C5, 0.7), (60, C6, 1.0)], 320, ring_ms=300)


@functools.cache
def sound_session_complete() -> bytes:
    """The whole chord, climbed and left to ring: the workout is over."""
    return _chime(
        [(0, C5, 0.8), (110, E5, 0.8), (220, G5, 0.8), (330, C6, 1.0), (440, E6, 0.5)],
        1200, ring_ms=320,
    )


@functools.cache
def sound_workout_found() -> bytes:
    """A doorbell, low and unhurried: the watched workout has arrived."""
    return _chime([(0, C5, 1.0), (150, G5, 0.8)], 600, 0.6, ring_ms=280)


def _reap(proc: subprocess.Popen) -> None:
    try:
        proc.wait(timeout=PLAYER_TIMEOUT)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait()


def _reap_when_done(proc: subprocess.Popen) -> None:
    """Collect the player's exit status as soon as it ends (no zombies), or
    end it when it hangs: with a busy sound device every chime would."""
    threading.Thread(target=_reap, args=(proc,), name="chime-reaper", daemon=True).start()


def play_sound(sound_data: bytes) -> None:
    """Play a WAV sound from bytes (non-blocking), scaled to the master volume.

    Tones are generated once at full amplitude; the int16 PCM is scaled here at
    play time. Temp files are cached per (tone, volume). Muted / zero volume
    skips playback entirely."""
    global _quiet_at
    vol = settings.effective()
    if vol <= 0.0:
        return
    try:
        path = _sound_path(scale_wav(sound_data, vol))
        for cmd in (["afplay", path], ["aplay", "-q", path]):
            try:
                proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            except FileNotFoundError:
                continue
            _players[:] = [p for p in _players if p.poll() is None]  # forget finished
            _players.append(proc)
            _reap_when_done(proc)
            ends = time.monotonic() + PLAYER_STARTUP + wav_seconds(sound_data)
            _quiet_at = max(_quiet_at, ends)
            return
    except OSError:
        pass
