"""Tests for exercise_coach.audio (tone generation/playback) and exercise_coach.tts
(backend selection, the speech queue, falling back, captions, process reaping).

The autouse ``no_audio`` fixture replaces ``audio.play_sound`` and
``tts._submit`` with recorders. These tests exercise the *real* functions,
so the originals are captured at import time (collection runs before any
fixture) and the modules' subprocess/shutil references are re-patched with
recording fakes. Only TestRealProcesses spawns anything: tiny shell scripts of
its own that stand in for the voices, on a PATH that holds nothing else.
"""

import array
import io
import json
import math
import os
import shutil
import signal
import subprocess
import threading
import time
import types
import wave
from pathlib import Path

import pytest

from exercise_coach import audio, screens, tts, voice
from exercise_coach.events import Event

# Real functions, captured before the autouse no_audio fixture patches them.
REAL_PLAY_SOUND = audio.play_sound
REAL_START_SAY = tts._start_say
REAL_SUBMIT = tts._submit
REAL_REAP_WHEN_DONE = audio._reap_when_done

SAMPLE_RATE = 44100


# ---------------------------------------------------------------------------
# Fake subprocess machinery
# ---------------------------------------------------------------------------

class RecordingPipe(io.BytesIO):
    """BytesIO that snapshots its contents on close (piper stdin gets closed)."""

    value: bytes = b""

    def close(self) -> None:
        self.value = self.getvalue()
        super().close()


class FakePopen:
    """Records the command; supports poll/wait/terminate/kill and PIPE stdio."""

    def __init__(self, cmd, stdin=None, stdout=None, stderr=None, **_kw):
        self.cmd = list(cmd)
        self.stdin = RecordingPipe() if stdin == subprocess.PIPE else None
        self.stdout = RecordingPipe() if stdout == subprocess.PIPE else None
        self.returncode = None
        self.terminated = False

    def poll(self):
        return self.returncode

    def wait(self, timeout=None):
        if self.returncode is None:
            self.returncode = 0
        return self.returncode

    def terminate(self):
        self.terminated = True
        self.returncode = -15

    def kill(self):
        self.returncode = -9

    def communicate(self, input=None, timeout=None):
        """Only piper is ever spoken to: it renders the file it was asked for."""
        self.stdin.write(input)
        self.stdin.close()
        Path(self.cmd[-1]).write_bytes(audio._generate_tone(220, 200))
        self.returncode = 0
        return None, None


def make_subprocess_stub(spawned: list, fail: tuple[str, ...] = ()):
    """A subprocess-module stand-in whose Popen records into ``spawned``.

    Commands whose argv[0] is in ``fail`` raise FileNotFoundError (binary
    missing), matching how the real Popen reports an absent player.
    """

    def popen(cmd, **kwargs):
        if cmd[0] in fail:
            raise FileNotFoundError(cmd[0])
        proc = FakePopen(cmd, **kwargs)
        spawned.append(proc)
        return proc

    return types.SimpleNamespace(
        Popen=popen,
        PIPE=subprocess.PIPE,
        DEVNULL=subprocess.DEVNULL,
        TimeoutExpired=subprocess.TimeoutExpired,
    )


def wav_params(data: bytes) -> tuple[int, int, int, int]:
    """(nchannels, sampwidth, framerate, nframes) of a WAV byte string."""
    with wave.open(io.BytesIO(data), "rb") as w:
        return w.getnchannels(), w.getsampwidth(), w.getframerate(), w.getnframes()


def wav_peak(data: bytes) -> int:
    """Peak absolute sample value of a 16-bit WAV byte string."""
    with wave.open(io.BytesIO(data), "rb") as w:
        frames = w.readframes(w.getnframes())
    return max(
        abs(int.from_bytes(frames[i:i + 2], "little", signed=True))
        for i in range(0, len(frames), 2)
    )


# ---------------------------------------------------------------------------
# audio.py — tone generation
# ---------------------------------------------------------------------------

CHIMES = [
    audio.sound_set_complete, audio.sound_group_complete, audio.sound_rest_done,
    audio.sound_rest_warning, audio.sound_tick, audio.sound_go,
    audio.sound_session_complete, audio.sound_workout_found,
]


class TestToneGeneration:
    def test_generate_tone_is_valid_wav_with_expected_format(self):
        data = audio._generate_tone(440, 250, 0.5)
        nchannels, sampwidth, framerate, nframes = wav_params(data)
        assert nchannels == 1
        assert sampwidth == 2  # 16-bit
        assert framerate == SAMPLE_RATE
        assert nframes == SAMPLE_RATE * 250 // 1000  # 250ms exactly

    def test_generate_tone_amplitude_matches_volume(self):
        data = audio._generate_tone(440, 100, 0.5)
        with wave.open(io.BytesIO(data), "rb") as w:
            frames = w.readframes(w.getnframes())
        peak = max(
            abs(int.from_bytes(frames[i:i + 2], "little", signed=True))
            for i in range(0, len(frames), 2)
        )
        assert peak <= int(0.5 * 32767)
        assert peak > int(0.45 * 32767)  # a 100ms 440Hz sine reaches near-full swing
        assert not math.isclose(peak, 0)

    def test_set_complete_chime_is_two_notes_long(self):
        # 120ms + 200ms notes concatenated
        _, _, framerate, nframes = wav_params(audio.sound_set_complete())
        expected = SAMPLE_RATE * 120 // 1000 + SAMPLE_RATE * 200 // 1000
        assert framerate == SAMPLE_RATE
        assert nframes == expected

    def test_group_complete_chime_is_three_notes_long(self):
        # 100ms + 100ms + 250ms notes concatenated
        _, _, _, nframes = wav_params(audio.sound_group_complete())
        expected = sum(SAMPLE_RATE * ms // 1000 for ms in (100, 100, 250))
        assert nframes == expected

    def test_rest_done_is_valid_300ms_tone(self):
        nchannels, sampwidth, framerate, nframes = wav_params(audio.sound_rest_done())
        assert (nchannels, sampwidth, framerate) == (1, 2, SAMPLE_RATE)
        assert nframes == SAMPLE_RATE * 300 // 1000

    def test_rest_warning_is_shorter_and_quieter_than_rest_done(self):
        """The T-5s tick is a soft single blip: a 120ms 660Hz tone generated
        below full amplitude, unlike every other tone (which is generated at
        1.0 and only scaled at play time)."""
        nchannels, sampwidth, framerate, nframes = wav_params(audio.sound_rest_warning())
        assert (nchannels, sampwidth, framerate) == (1, 2, SAMPLE_RATE)
        assert nframes == SAMPLE_RATE * 120 // 1000  # shorter than the 300ms ding
        assert wav_peak(audio.sound_rest_warning()) < wav_peak(audio.sound_rest_done()) * 0.5

    def test_tones_are_lazily_cached(self):
        # lru_cache: repeated calls return the identical object, not a rebuild
        assert audio.sound_set_complete() is audio.sound_set_complete()
        assert audio.sound_group_complete() is audio.sound_group_complete()
        assert audio.sound_rest_done() is audio.sound_rest_done()
        assert audio.sound_rest_warning() is audio.sound_rest_warning()
        assert audio.sound_session_complete() is audio.sound_session_complete()

    @pytest.mark.parametrize("sound", CHIMES, ids=lambda f: f.__name__)
    def test_chimes_never_click(self, sound):
        """A click is a jump in the waveform: a note that starts or stops away
        from silence, or one that is cut off by the next."""
        with wave.open(io.BytesIO(sound()), "rb") as w:
            samples = array.array("h", w.readframes(w.getnframes()))
        peak = max(map(abs, samples))
        one_ms = SAMPLE_RATE // 1000
        assert samples[0] == samples[-1] == 0
        assert max(map(abs, samples[:one_ms])) < 0.1 * peak
        assert max(map(abs, samples[-one_ms:])) < 0.01 * peak
        # The steepest any of these notes gets by itself is about a fifth.
        assert max(abs(b - a) for a, b in zip(samples, samples[1:], strict=False)) < 0.25 * peak

    def test_countdown_tick_is_softer_and_shorter_than_go(self):
        tick, go = audio.sound_tick(), audio.sound_go()
        assert wav_peak(tick) < wav_peak(go) * 0.5
        assert audio.wav_seconds(tick) < audio.wav_seconds(go) * 0.5

    def test_every_chime_is_a_different_sound(self):
        assert len({sound() for sound in CHIMES}) == len(CHIMES) == 8


# ---------------------------------------------------------------------------
# audio.py — play_sound temp-file handling
# ---------------------------------------------------------------------------

@pytest.fixture
def impatient():
    """A wait() that Ctrl-C interrupts, on the way out."""
    before = signal.getsignal(signal.SIGINT)

    def wait(timeout=None):
        raise KeyboardInterrupt

    yield wait
    signal.signal(signal.SIGINT, before)


@pytest.fixture
def sound_env(no_audio, monkeypatch, tmp_path):
    """Wire the real play_sound to fakes: recorded Popen (afplay 'missing',
    aplay 'present'), a tempdir under tmp_path, and fresh module caches.

    Volume is pinned to 1.0 so play-time PCM scaling is the identity and the
    written WAV equals the generated tone byte-for-byte (scaling behavior is
    covered in test_volume.py)."""
    audio.settings.volume = 1.0
    spawned: list[FakePopen] = []
    monkeypatch.setattr(audio, "subprocess", make_subprocess_stub(spawned, fail=("afplay",)))
    sound_dir = tmp_path / "sounds"

    def fake_mkdtemp(prefix=""):
        sound_dir.mkdir(exist_ok=True)
        return str(sound_dir)

    monkeypatch.setattr(audio, "tempfile", types.SimpleNamespace(mkdtemp=fake_mkdtemp))
    monkeypatch.setattr(audio, "atexit", types.SimpleNamespace(register=lambda _f: None))
    monkeypatch.setattr(audio, "_sound_dir", None)
    monkeypatch.setattr(audio, "_sound_files", {})
    monkeypatch.setattr(audio, "_players", [])
    return spawned, sound_dir


class TestPlaySound:
    def test_falls_back_to_aplay_and_plays_written_file(self, sound_env):
        spawned, sound_dir = sound_env
        data = audio.sound_rest_done()
        REAL_PLAY_SOUND(data)
        assert len(spawned) == 1
        cmd = spawned[0].cmd
        assert cmd[0] == "aplay"  # afplay was "missing"
        path = cmd[-1]
        assert path.startswith(str(sound_dir))
        with open(path, "rb") as f:
            assert f.read() == data

    def test_same_sound_reuses_one_temp_file(self, sound_env):
        spawned, sound_dir = sound_env
        data = audio.sound_set_complete()
        for _ in range(3):
            REAL_PLAY_SOUND(data)
        files = list(sound_dir.iterdir())
        assert len(files) == 1  # no accumulation across calls
        assert len({tuple(p.cmd) for p in spawned}) == 1  # same path every time

    def test_distinct_sounds_get_distinct_files(self, sound_env):
        _, sound_dir = sound_env
        REAL_PLAY_SOUND(audio.sound_set_complete())
        REAL_PLAY_SOUND(audio.sound_group_complete())
        assert len(list(sound_dir.iterdir())) == 2

    def test_finished_players_are_reaped(self, sound_env):
        _, _ = sound_env
        data = audio.sound_rest_done()
        for _ in range(5):
            REAL_PLAY_SOUND(data)
            audio._players[-1].returncode = 0  # proc finishes
        assert len(audio._players) == 1  # only the latest survives each reap

    def test_no_player_binary_is_a_silent_noop(self, no_audio, monkeypatch, tmp_path):
        spawned: list[FakePopen] = []
        monkeypatch.setattr(
            audio, "subprocess", make_subprocess_stub(spawned, fail=("afplay", "aplay"))
        )
        monkeypatch.setattr(
            audio, "tempfile",
            types.SimpleNamespace(mkdtemp=lambda prefix="": str(tmp_path)),
        )
        monkeypatch.setattr(audio, "atexit", types.SimpleNamespace(register=lambda _f: None))
        monkeypatch.setattr(audio, "_sound_dir", None)
        monkeypatch.setattr(audio, "_sound_files", {})
        monkeypatch.setattr(audio, "_players", [])
        REAL_PLAY_SOUND(audio.sound_rest_done())  # must not raise
        assert spawned == []
        assert audio._players == []
        assert audio.chime_seconds_left() == 0.0

    def test_knows_how_long_the_chime_will_ring(self, sound_env):
        assert audio.chime_seconds_left() == 0.0
        REAL_PLAY_SOUND(audio.sound_group_complete())
        assert 0.3 < audio.chime_seconds_left() <= 0.45 + audio.PLAYER_STARTUP
        REAL_PLAY_SOUND(audio.sound_tick())  # a shorter one does not cut that short
        assert audio.chime_seconds_left() > 0.3

    def test_stopping_the_chimes_makes_it_quiet_at_once(self, sound_env):
        spawned, _ = sound_env
        REAL_PLAY_SOUND(audio.sound_session_complete())
        audio.stop_sounds()
        assert spawned[0].terminated
        assert audio.chime_seconds_left() == 0.0

    def test_every_player_is_reaped_without_a_further_chime(self, sound_env, monkeypatch):
        spawned, _ = sound_env
        monkeypatch.setattr(audio, "_reap_when_done", REAL_REAP_WHEN_DONE)
        REAL_PLAY_SOUND(audio.sound_tick())
        for thread in threading.enumerate():
            if thread.name == "chime-reaper":
                thread.join(timeout=2)
        assert spawned[0].returncode == 0  # somebody waited for it

    def test_a_player_that_hangs_is_ended(self, monkeypatch):
        monkeypatch.setattr(audio, "subprocess", subprocess)
        monkeypatch.setattr(audio, "PLAYER_TIMEOUT", 0.01)
        player = StageProc(None, ["aplay"], None)
        audio._reap(player)
        assert player.terminated

    def test_none_of_them_outlives_the_app(self, monkeypatch, tmp_path):
        player = StageProc(None, ["aplay"], None)
        monkeypatch.setattr(audio, "subprocess", subprocess)
        monkeypatch.setattr(audio, "_players", [player])
        monkeypatch.setattr(audio, "_sound_dir", str(tmp_path / "sounds"))
        monkeypatch.setattr(audio, "EXIT_GRACE", 0.01)
        audio._cleanup_sounds()
        assert player.terminated

    def test_ctrl_c_cuts_the_wait_at_the_end_short(self, monkeypatch, tmp_path, impatient):
        """No traceback, no folder left behind, and nothing that still runs."""
        player = StageProc(None, ["aplay"], None)
        player.wait = impatient
        sounds = tmp_path / "sounds"
        sounds.mkdir()
        monkeypatch.setattr(audio, "subprocess", subprocess)
        monkeypatch.setattr(audio, "_players", [player])
        monkeypatch.setattr(audio, "_sound_dir", str(sounds))
        audio._cleanup_sounds()
        assert player.terminated
        assert not sounds.exists()

    def test_nor_does_it_stop_the_cleaning_up(self, impatient):
        done = []

        def clean():
            done.append(1)
            if len(done) == 1:
                raise KeyboardInterrupt

        audio.wait_then_clean(lambda: None, clean)
        assert len(done) == 2
        assert signal.getsignal(signal.SIGINT) is signal.SIG_IGN  # a third one is too late

    def test_a_cleaned_up_tempdir_is_replaced(self, sound_env):
        spawned, sound_dir = sound_env
        REAL_PLAY_SOUND(audio.sound_tick())
        shutil.rmtree(sound_dir)
        REAL_PLAY_SOUND(audio.sound_tick())
        REAL_PLAY_SOUND(audio.sound_go())
        assert len(spawned) == 3
        assert all(Path(proc.cmd[-1]).exists() for proc in spawned)

    @pytest.mark.parametrize("junk", [b"", b"RIFF", b"not a wav at all"])
    def test_wav_seconds_of_junk_is_zero(self, junk, tmp_path):
        assert audio.wav_seconds(junk) == 0.0
        (tmp_path / "junk.wav").write_bytes(junk)
        assert audio.wav_seconds(tmp_path / "junk.wav") == 0.0
        assert audio.wav_seconds(tmp_path / "missing.wav") == 0.0


# ---------------------------------------------------------------------------
# tts.py — backend selection
# ---------------------------------------------------------------------------

@pytest.fixture
def tts_env(no_audio, monkeypatch, tmp_path):
    """Factory: install fake which/Popen into tts; returns the spawn log.

    install("piper", "aplay", ...) makes exactly those binaries "exist".
    piper_rate (when set) also creates a model file + json and points
    PIPER_MODEL at it.
    """
    spawned: list[FakePopen] = []

    def install(*available: str, piper_rate: int | None = None):
        monkeypatch.setattr(
            tts, "shutil",
            types.SimpleNamespace(
                which=lambda name: f"/usr/bin/{name}" if name in available else None
            ),
        )
        monkeypatch.setattr(tts, "subprocess", make_subprocess_stub(spawned))
        monkeypatch.setattr(tts, "_say_procs", [])
        if piper_rate is not None:
            model = tmp_path / "en_US-test.onnx"
            model.write_bytes(b"onnx")
            (tmp_path / "en_US-test.onnx.json").write_text(
                json.dumps({"audio": {"sample_rate": piper_rate}})
            )
            monkeypatch.setenv("PIPER_MODEL", str(model))
        else:
            # Keep _piper_model from scanning the developer's real voice dirs.
            monkeypatch.delenv("PIPER_MODEL", raising=False)
            monkeypatch.setattr(tts, "_piper_model", lambda: None)
        return spawned

    return install


class TestBackendSelection:
    def test_piper_preferred_when_all_backends_exist(self, tts_env):
        spawned = tts_env("piper", "aplay", "say", "espeak-ng", "espeak", piper_rate=16000)
        REAL_START_SAY("hello world")
        # Piper renders a WAV file, and only then does aplay start on it (what
        # aplay gets to read is covered in test_volume.py).
        assert [p.cmd[0] for p in spawned] == ["piper", "aplay"]
        piper, aplay = spawned
        assert piper.cmd == ["piper", "--model", piper.cmd[2], "--output_file", piper.cmd[4]]
        assert piper.cmd[2].endswith("en_US-test.onnx")
        assert piper.stdin.value == b"hello world\n"  # text fed via stdin
        assert aplay.cmd == ["aplay", "-q", "-"]  # the WAV itself carries the sample rate
        assert tts._say_procs == [aplay]

    # Fallback commands carry the master volume (default 0.7): `say` gets
    # inline [[volm]] markup, espeak-ng/espeak get -a 0..100 (0.7 -> 70).
    # The mapping itself is covered in test_volume.py.

    def test_piper_without_aplay_falls_back(self, tts_env):
        spawned = tts_env("piper", "say")  # aplay missing -> piper chain unusable
        REAL_START_SAY("hi")
        assert [p.cmd for p in spawned] == [["say", "[[volm 0.70]] hi"]]

    def test_piper_without_model_falls_back(self, tts_env):
        spawned = tts_env("piper", "aplay", "espeak-ng")  # binaries yes, model no
        REAL_START_SAY("hi")
        assert [p.cmd for p in spawned] == [["espeak-ng", "-a", "70", "hi"]]

    def test_say_only(self, tts_env):
        spawned = tts_env("say")
        REAL_START_SAY("hi")
        assert [p.cmd for p in spawned] == [["say", "[[volm 0.70]] hi"]]
        assert tts._say_procs == spawned

    def test_espeak_ng_fallback(self, tts_env):
        spawned = tts_env("espeak-ng", "espeak")
        REAL_START_SAY("hi")
        assert [p.cmd for p in spawned] == [["espeak-ng", "-a", "70", "hi"]]

    def test_plain_espeak_is_last_resort(self, tts_env):
        spawned = tts_env("espeak")
        REAL_START_SAY("hi")
        assert [p.cmd for p in spawned] == [["espeak", "-a", "70", "hi"]]

    def test_no_backend_is_a_silent_noop(self, tts_env):
        spawned = tts_env()  # nothing installed
        REAL_START_SAY("hi")  # must not raise
        assert spawned == []
        assert tts._say_procs == []

    def test_fallback_cmd_order(self, tts_env):
        tts_env("say", "espeak-ng", "espeak")
        assert tts._tts_fallback_cmd("x")[0] == "say"
        tts_env("espeak-ng", "espeak")
        assert tts._tts_fallback_cmd("x")[0] == "espeak-ng"

    def test_a_failed_voice_is_not_chosen_again(self, tts_env):
        tts_env("say", "espeak-ng", "espeak")
        tts._give_up_on("say", "it broke")
        assert tts._tts_fallback_cmd("x")[0] == "espeak-ng"
        tts._give_up_on("espeak-ng", "it broke")
        tts._give_up_on("espeak", "it broke")
        assert tts._tts_fallback_cmd("x") == []

    def test_a_line_starting_with_a_dash_is_not_an_option(self, tts_env):
        tts_env("espeak-ng")
        assert tts._tts_fallback_cmd("-5 to go") == ["espeak-ng", "-a", "70", " -5 to go"]


# ---------------------------------------------------------------------------
# tts.py — the speech queue, on fake processes that end when the test says so
# ---------------------------------------------------------------------------

class StageProc:
    """A process that runs until the test (or terminate) ends it."""

    def __init__(self, stage, cmd, stdin):
        self.stage = stage
        self.cmd = list(cmd)
        self.name = "piper" if "piper" in cmd else cmd[0]  # piper may run under nice
        self.heard = stdin.read() if hasattr(stdin, "read") else None  # aplay's WAV
        self.text = None if self.name in ("piper", "aplay", "afplay") else cmd[-1]
        self.returncode = None
        self.terminated = False
        self._over = threading.Event()

    def end(self, code=0):
        self.returncode = code
        self._over.set()

    def poll(self):
        return self.returncode

    def wait(self, timeout=None):
        if not self._over.wait(timeout):
            raise subprocess.TimeoutExpired(self.cmd, timeout)
        return self.returncode

    def communicate(self, input=None, timeout=None):
        self.text = input.decode().strip()
        self.stage.render(self)
        self.wait(timeout)
        return None, None

    def terminate(self):
        self.terminated = True
        self.end(-15)

    kill = terminate


class Stage:
    """The machine as tts sees it: which programs exist and how they behave.

    ``codes`` maps a program to the exit code it ends with at once; a program
    without one keeps running. Piper writes a proper WAV unless ``piper_wav``
    says otherwise."""

    def __init__(self):
        self.programs: set[str] = set()
        self.codes: dict[str, int] = {"piper": 0}
        self.piper_wav = audio._generate_tone(220, 200, 1.0)
        self.procs: list[StageProc] = []
        self._changed = threading.Condition()

    def popen(self, cmd, stdin=None, **_kwargs):
        proc = StageProc(self, cmd, stdin)
        if proc.name in self.codes and proc.name != "piper":
            proc.end(self.codes[proc.name])
        with self._changed:
            self.procs.append(proc)
            self._changed.notify_all()
        return proc

    def render(self, piper):
        if "piper" in self.codes:
            Path(piper.cmd[-1]).write_bytes(self.piper_wav)
            piper.end(self.codes["piper"])

    def ran(self):
        return [proc.name for proc in self.procs]

    def nth(self, name, n=0):
        """The n-th process of that name, once it has been started."""
        def started():
            return [proc for proc in self.procs if proc.name == name]
        with self._changed:
            assert self._changed.wait_for(lambda: len(started()) > n, timeout=2), self.ran()
        return started()[n]


def finish_speech(timeout=2.0):
    assert tts.wait_for_speech(timeout)


@pytest.fixture
def stage(no_audio, monkeypatch, tmp_path):
    """The real queue and voices, on a Stage. Set ``stage.programs`` first."""
    stage = Stage()
    model = tmp_path / "en_US-test.onnx"
    model.write_bytes(b"onnx")
    monkeypatch.setenv("PIPER_MODEL", str(model))
    monkeypatch.setattr(
        tts, "shutil",
        types.SimpleNamespace(which=lambda name: name if name in stage.programs else None),
    )
    monkeypatch.setattr(
        tts, "subprocess",
        types.SimpleNamespace(
            Popen=stage.popen, PIPE=subprocess.PIPE, DEVNULL=subprocess.DEVNULL,
            TimeoutExpired=subprocess.TimeoutExpired,
        ),
    )
    monkeypatch.setattr(tts, "_submit", REAL_SUBMIT)
    monkeypatch.setattr(tts, "CHIME_GRACE", 0.0)
    return stage


@pytest.fixture
def espeak(stage):
    """A stage with the simplest voice: one process per line."""
    stage.programs = {"espeak-ng"}
    return stage


@pytest.fixture
def piper(stage):
    stage.programs = {"piper", "aplay", "espeak-ng", "nice"}
    return stage


class TestSpeechQueue:
    def test_the_next_line_waits_for_the_one_before_it(self, espeak):
        tts.say("Round three done.")
        first = espeak.nth("espeak-ng")
        tts.speak("Squats complete.")
        tts.say("Next up: Rows")
        assert len(espeak.procs) == 1
        first.end()
        second = espeak.nth("espeak-ng", 1)
        second.end()
        third = espeak.nth("espeak-ng", 2)
        third.end()
        finish_speech()
        assert [p.text for p in espeak.procs] == [
            "Round three done.", "Squats complete.", "Next up: Rows",
        ]
        assert not any(p.terminated for p in espeak.procs)

    @pytest.mark.parametrize("speak", [tts.say, tts.speak])
    def test_interrupt_drops_the_current_and_the_queued_lines(self, espeak, speak):
        tts.say("Get in position")
        first = espeak.nth("espeak-ng")
        tts.say("Never heard")
        speak("Go", interrupt=True)
        assert first.terminated
        go = espeak.nth("espeak-ng", 1)
        assert go.text == "Go"
        go.end()
        finish_speech()
        assert len(espeak.procs) == 2

    def test_terminate_say_clears_the_queue_too(self, espeak):
        tts.say("Speaking")
        first = espeak.nth("espeak-ng")
        tts.say("Waiting")
        tts.terminate_say()
        assert first.terminated  # already, on return
        finish_speech()
        assert len(espeak.procs) == 1
        assert tts._say_procs == []

    def test_speech_works_again_after_terminate_say(self, espeak):
        espeak.codes["espeak-ng"] = 0
        tts.terminate_say()
        tts.say("Back again")
        finish_speech()
        assert [p.text for p in espeak.procs] == ["Back again"]

    def test_mute_key_silences_speech_queue_and_chimes(self, espeak, monkeypatch):
        chime = FakePopen(["aplay"])
        monkeypatch.setattr(audio, "_players", [chime])
        tts.say("Speaking")
        first = espeak.nth("espeak-ng")
        tts.say("Waiting")
        keys = ["m", "enter"]
        screens.run_screen(
            None, lambda: None, {"enter": Event.DONE},
            read_key=lambda: keys.pop(0), sleep=lambda _s: None,
        )
        assert first.terminated and chime.terminated
        finish_speech()
        assert len(espeak.procs) == 1

    def test_a_line_that_waited_too_long_is_dropped(self, espeak, monkeypatch):
        clock = {"t": 0.0}
        monkeypatch.setattr(tts._speech, "_now", lambda: clock["t"])
        tts.say("A very long story")
        story = espeak.nth("espeak-ng")
        tts.say("Halfway", timely=True)
        clock["t"] = tts.STALE_AFTER + 1
        tts.say("Nearly there", timely=True)
        story.end()
        last = espeak.nth("espeak-ng", 1)
        assert last.text == "Nearly there"
        last.end()
        finish_speech()
        assert len(espeak.procs) == 2

    def test_but_not_one_that_is_still_true(self, espeak, monkeypatch):
        """'Next up' after a long story by the author is news all the same."""
        clock = {"t": 0.0}
        monkeypatch.setattr(tts._speech, "_now", lambda: clock["t"])
        tts.say("A very long story")
        story = espeak.nth("espeak-ng")
        tts.say("Next up: Rows")
        clock["t"] = 10 * tts.STALE_AFTER
        story.end()
        last = espeak.nth("espeak-ng", 1)
        assert last.text == "Next up: Rows"
        last.end()
        finish_speech()

    def test_a_chime_is_not_talked_over(self, espeak, monkeypatch):
        """Also when it is asked for just after the line, as at a group's end."""
        monkeypatch.setattr(tts, "CHIME_GRACE", 0.05)
        tts.say("Squats complete.")
        time.sleep(0.005)
        assert espeak.procs == []
        audio._quiet_at = rung_out = time.monotonic() + 0.06
        espeak.nth("espeak-ng").end()
        assert time.monotonic() >= rung_out
        finish_speech()

    def test_nor_is_one_that_starts_while_the_line_renders(self, piper):
        del piper.codes["piper"]
        tts.say("Main work.")
        render = piper.nth("piper")
        audio._quiet_at = rung_out = time.monotonic() + 0.06
        Path(render.cmd[-1]).write_bytes(piper.piper_wav)
        render.end()
        piper.nth("aplay").end()
        assert time.monotonic() >= rung_out
        finish_speech()

    def test_silencing_does_not_wait_for_the_chime(self, espeak):
        audio._quiet_at = time.monotonic() + 60
        tts.say("Never heard")
        tts.terminate_say()
        finish_speech()
        assert espeak.procs == []

    @pytest.mark.parametrize("line", ["...", "💪", " — "])
    def test_a_line_without_words_is_only_captioned(self, espeak, line):
        tts.say(line)
        assert tts.current_caption()[0] == line
        finish_speech()
        assert espeak.procs == []

    def test_wait_for_speech_gives_up_but_does_not_stop_it(self, espeak):
        tts.say("Done. Go eat.")
        last = espeak.nth("espeak-ng")
        assert tts.wait_for_speech(0.01) is False
        assert not last.terminated
        last.end()
        assert tts.wait_for_speech(2) is True


class TestQueuedCaptions:
    def test_a_waiting_line_is_captioned_when_its_turn_comes(self, espeak):
        tts.say("Round three done.")
        first = espeak.nth("espeak-ng")
        assert tts.current_caption()[0] == "Round three done."
        tts.say("Next up: Rows")
        assert tts.current_caption()[0] == "Round three done."
        first.end()
        second = espeak.nth("espeak-ng", 1)
        assert tts.current_caption()[0] == "Next up: Rows"
        second.end()
        finish_speech()

    def test_silencing_still_captions_the_newest_waiting_line(self, espeak):
        tts.say("Round three done.")
        espeak.nth("espeak-ng")
        tts.say("Squats complete.")
        tts.say("Next up: Rows")
        tts.terminate_say()
        assert tts.current_caption()[0] == "Next up: Rows"

    def test_an_interrupting_line_is_captioned_at_once(self, espeak):
        tts.say("Get in position")
        espeak.nth("espeak-ng")
        tts.say("Waiting")
        tts.say("Go", interrupt=True)
        assert tts.current_caption()[0] == "Go"
        espeak.nth("espeak-ng", 1).end()
        finish_speech()


class TestWindDown:
    """The screen a line belongs to is gone, and nothing takes its place."""

    def test_the_line_ends_and_takes_its_caption_along(self, espeak):
        tts.say("Round three done.")
        line = espeak.nth("espeak-ng")
        tts.wind_down()
        assert tts.current_caption()[0] == "Round three done."  # still being said
        assert not line.terminated
        line.end()
        finish_speech()
        assert tts.current_caption()[0] == ""

    def test_lines_that_have_not_begun_are_forgotten(self, espeak):
        tts.say("Round three done.")
        line = espeak.nth("espeak-ng")
        tts.say("Now rest.")
        tts.wind_down()
        line.end()
        finish_speech()
        assert len(espeak.procs) == 1

    def test_a_caption_without_a_voice_goes_at_once(self, no_audio):
        audio.settings.muted = True
        tts.say("Squats, three sets.")
        assert tts.current_caption()[0]
        tts.wind_down()
        assert tts.current_caption()[0] == ""

    def test_the_next_line_stays_as_usual(self, espeak):
        espeak.codes["espeak-ng"] = 0
        tts.wind_down()
        tts.say("Next up: Rows")
        finish_speech()
        assert tts.current_caption()[0] == "Next up: Rows"


class TestLeaving:
    def test_the_last_line_plays_on_without_the_app(self, espeak):
        tts.say("Done. Go eat.")
        last = espeak.nth("espeak-ng")
        before = time.monotonic()
        tts.leave_last_line()
        assert time.monotonic() - before < 1
        assert not last.terminated and last.returncode is None
        last.end()
        finish_speech()

    def test_of_several_only_the_newest_is_left(self, espeak):
        tts.say("Row, all sets done.")
        first = espeak.nth("espeak-ng")
        tts.say("Halfway.")
        tts.say("Done. Go eat.")
        tts.leave_last_line()
        assert first.terminated
        last = espeak.nth("espeak-ng", 1)
        assert last.text == "Done. Go eat."
        assert not last.terminated
        last.end()
        finish_speech()
        assert len(espeak.procs) == 2

    def test_a_voice_that_does_not_get_ready_is_not_waited_for(self, piper, monkeypatch):
        monkeypatch.setattr(tts, "LAST_LINE_STARTS", 0.02)
        del piper.codes["piper"]
        tts.say("Done. Go eat.")
        render = piper.nth("piper")
        tts.leave_last_line()
        assert render.terminated
        finish_speech()
        assert piper.ran() == ["piper"]

    def test_with_nothing_to_say_there_is_no_wait(self, espeak):
        tts.leave_last_line()
        assert espeak.procs == []

    def test_rendering_ahead_ends_with_the_app(self, piper):
        del piper.codes["piper"]
        tts.prerender(["Much later.", "Later still."])
        ahead = piper.nth("piper")
        Path(ahead.cmd[ahead.cmd.index("piper") + 4]).write_bytes(b"RIFF")
        tts._stop_rendering()
        assert ahead.terminated
        assert not list(voice.cache_dir().iterdir())  # nothing half done either
        assert piper.ran() == ["piper"]
        assert not tts.voice_status().degraded


    def test_ctrl_c_does_not_wait_for_that(self, piper, impatient):
        del piper.codes["piper"]
        tts.prerender(["Much later."])
        ahead = piper.nth("piper")
        real_wait, ahead.wait = ahead.wait, impatient
        ahead.terminate = lambda: None  # it takes its time
        ahead.communicate = None
        tts._stop_rendering()
        assert ahead.terminated
        assert real_wait(0) == -15
        assert not list(voice.cache_dir().iterdir())

    def test_a_player_that_hangs_ends_without_the_app(self, piper):
        """Nobody is left to stop the last line, so it brings its own end."""
        piper.programs |= {"timeout"}
        piper.codes["timeout"] = 0
        tts.say("Main work.")
        finish_speech()
        limited = piper.procs[-1].cmd
        assert limited[:3] == ["timeout", "-k", "1"]
        assert limited[4:] == ["aplay", "-q", "-"]
        # Later than the app would have ended it: 5 s after the end of the line.
        assert 6 <= int(limited[3]) <= 8
        piper.programs = {"espeak-ng", "timeout"}
        tts.say("Main work.")
        finish_speech()
        limited = piper.procs[-1].cmd
        assert (limited[0], limited[4], limited[-1]) == ("timeout", "espeak-ng", "Main work.")

    def test_without_that_program_it_plays_as_before(self, piper):
        piper.codes["aplay"] = 0
        tts.say("Main work.")
        finish_speech()
        assert piper.procs[-1].cmd == ["aplay", "-q", "-"]


class TestSecondChance:
    """A headset that was gone for a moment must not cost the whole session."""

    @pytest.fixture
    def clock(self, monkeypatch):
        clock = types.SimpleNamespace(t=1000.0)
        monkeypatch.setattr(tts, "time", types.SimpleNamespace(
            monotonic=lambda: clock.t, time=time.time, sleep=time.sleep,
        ))
        return clock

    def say(self, line="Main work."):
        tts.say(line)
        finish_speech()

    def test_a_failed_voice_is_tried_again_later(self, espeak, clock):
        espeak.codes["espeak-ng"] = 1
        self.say()
        self.say()
        assert len(espeak.procs) == 1
        clock.t += tts.RETRY_AFTER
        espeak.codes["espeak-ng"] = 0
        self.say()
        assert len(espeak.procs) == 2
        assert tts.voice_status() == ("espeak-ng", False, "")

    def test_one_that_keeps_failing_is_tried_less_often(self, espeak, clock):
        espeak.codes["espeak-ng"] = 1
        for _ in range(8):
            self.say()
            clock.t += tts.RETRY_AFTER
        assert len(espeak.procs) == 4  # after 0, 1, 3 and 7 minutes
        assert tts.voice_status().degraded

    def test_a_player_that_fails_once_costs_one_line(self, piper):
        piper.codes.update({"aplay": 1, "espeak-ng": 0})
        self.say()
        assert "exit code 1" in tts.voice_status().message
        piper.codes["aplay"] = 0
        self.say()
        assert piper.ran() == ["piper", "aplay", "espeak-ng", "aplay"]
        assert not tts.voice_status().degraded

    def test_a_rendered_line_does_not_mend_a_broken_piper(self, piper, clock):
        """It needs only the player. Neither the warning nor the wait for the
        next try may go away because of it."""
        piper.codes.update({"aplay": 0, "espeak-ng": 0})
        self.say("Go")
        piper.codes["piper"] = 1
        self.say("First.")
        broken = tts._failed["piper"]
        for _ in range(3):
            self.say("Go")
            assert piper.procs[-1].name == "aplay"  # in the good voice, all the same
            assert tts.voice_status().degraded
            assert "exit code 1" in tts.voice_status().message
        assert tts._failed["piper"] == broken
        clock.t += tts.RETRY_AFTER
        self.say("Second.")
        assert tts._failed["piper"].wait == 2 * broken.wait
        clock.t += 2 * tts.RETRY_AFTER
        piper.codes["piper"] = 0
        self.say("Third.")
        assert tts.voice_status() == ("piper", False, "")

    def test_a_player_that_failed_is_not_mended_by_rendering(self, piper, clock):
        piper.codes.update({"aplay": 1, "espeak-ng": 0})
        self.say()
        tts.prerender(["Later."])
        assert tts._ahead.wait_idle(2)
        assert "exit code 1" in tts.voice_status().message

    def test_one_glitch_seen_by_two_threads_counts_once(self, clock):
        for _ in range(2):
            tts._give_up_on("piper", "it took too long")
        assert tts._failed["piper"].wait == tts.RETRY_AFTER
        clock.t += tts.RETRY_AFTER
        tts._give_up_on("piper", "it took too long")
        assert tts._failed["piper"].wait == 2 * tts.RETRY_AFTER

    def test_a_new_workout_does_not_wait_for_that(self, espeak, clock):
        espeak.codes["espeak-ng"] = 1
        self.say()
        tts.retry_voices()
        assert tts.voice_status().degraded  # nobody has heard it yet
        espeak.codes["espeak-ng"] = 0
        self.say()
        assert not tts.voice_status().degraded

    def test_a_stand_in_that_failed_is_not_missed(self, piper, clock):
        piper.codes.update({"piper": 1, "espeak-ng": 1})
        self.say()
        assert tts.voice_status().backend is None
        clock.t += tts.RETRY_AFTER
        piper.codes.update({"piper": 0, "aplay": 0})
        self.say()
        assert tts.voice_status() == ("piper", False, "")


class TestBrokenVoices:
    """A voice that fails never means silence, and is then left alone."""

    def test_healthy_voice_has_nothing_to_report(self, piper):
        assert tts.voice_status() == ("piper", False, "")

    def test_broken_piper_hands_over_from_the_same_line_on(self, piper):
        piper.codes.update({"piper": 1, "espeak-ng": 0})
        tts.say("Main work.")
        tts.say("Squats, three sets.")
        finish_speech()
        assert piper.ran() == ["piper", "espeak-ng", "espeak-ng"]
        assert [p.text for p in piper.procs[1:]] == ["Main work.", "Squats, three sets."]
        status = tts.voice_status()
        assert (status.backend, status.degraded) == ("espeak-ng", True)
        assert status.message == (
            "piper: it stopped with exit code 1. Using espeak-ng instead."
        )

    @pytest.mark.parametrize("wav", [b"", audio._generate_tone(220, 20)], ids=["empty", "blip"])
    def test_piper_that_exits_0_without_speech_is_broken(self, piper, wav):
        piper.piper_wav = wav
        piper.codes["espeak-ng"] = 0
        tts.say("Main work.")
        finish_speech()
        assert piper.ran() == ["piper", "espeak-ng"]
        assert "it produced no sound" in tts.voice_status().message
        assert not list(voice.cache_dir().iterdir())  # and nothing bad was kept

    def test_piper_that_hangs_is_stopped(self, piper, monkeypatch):
        monkeypatch.setattr(tts, "RENDER_TIMEOUT", 0.01)
        del piper.codes["piper"]
        piper.codes["espeak-ng"] = 0
        tts.say("Main work.")
        finish_speech()
        assert piper.nth("piper").terminated
        assert piper.ran() == ["piper", "espeak-ng"]
        assert "it took too long" in tts.voice_status().message

    def test_silencing_a_render_is_not_a_failure(self, piper):
        del piper.codes["piper"]  # keeps rendering
        tts.say("Main work.")
        render = piper.nth("piper")
        tts.terminate_say()
        assert render.terminated
        finish_speech()
        assert piper.ran() == ["piper"]
        assert tts.voice_status().degraded is False

    def test_a_line_silenced_after_its_render_is_not_played(self, piper):
        tts.prerender(["Main work."])
        assert tts._ahead.wait_idle(2)
        cancelled = threading.Event()
        cancelled.set()
        assert tts._start_say("Main work.", cancelled) is None
        assert piper.ran() == ["piper"]
        assert tts.voice_status().degraded is False

    def test_silencing_a_spoken_line_is_not_a_failure(self, espeak):
        tts.say("Main work.")
        espeak.nth("espeak-ng")
        tts.terminate_say()
        finish_speech()
        assert tts.voice_status() == ("espeak-ng", False, "")

    def test_a_player_that_fails_hands_over_too(self, piper):
        piper.codes.update({"aplay": 1, "espeak-ng": 0})
        tts.say("Main work.")
        finish_speech()
        assert piper.ran() == ["piper", "aplay", "espeak-ng"]

    def test_each_fallback_gets_its_turn(self, stage):
        stage.programs = {"say", "espeak-ng", "espeak"}
        stage.codes = {"say": 1, "espeak-ng": 1, "espeak": 0}
        tts.say("Main work.")
        finish_speech()
        assert stage.ran() == ["say", "espeak-ng", "espeak"]
        assert tts.voice_status().backend == "espeak"

    def test_when_every_voice_fails_the_captions_remain(self, espeak):
        espeak.codes["espeak-ng"] = 1
        tts.say("Main work.")
        finish_speech()
        tts.say("Squats, three sets.")
        finish_speech()
        assert espeak.ran() == ["espeak-ng"]
        assert tts.current_caption()[0] == "Squats, three sets."
        status = tts.voice_status()
        assert (status.backend, status.degraded) == (None, True)
        assert "Captions still show every line" in status.message

    def test_a_program_that_cannot_be_started_hands_over(self, espeak, monkeypatch):
        espeak.programs = {"espeak-ng", "espeak"}
        espeak.codes["espeak"] = 0

        def popen(cmd, **kwargs):
            if cmd[0] == "espeak-ng":
                raise PermissionError(cmd[0])
            return espeak.popen(cmd, **kwargs)

        monkeypatch.setattr(tts.subprocess, "Popen", popen)
        tts.say("Main work.")
        finish_speech()
        assert espeak.ran() == ["espeak"]
        assert "it could not be started" in tts.voice_status().message

    def test_no_voice_installed_says_so(self, stage):
        assert tts.voice_status() == (
            None, True, "No voice program is installed. Captions still show every line.",
        )

    def test_unwritable_cache_still_speaks_with_piper(self, piper, monkeypatch, tmp_path):
        (tmp_path / "file").write_text("in the way")
        monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "file"))
        monkeypatch.setattr(audio, "_sound_dir", str(tmp_path))
        piper.codes["aplay"] = 0
        tts.say("Main work.")
        finish_speech()
        assert piper.ran() == ["piper", "aplay"]


class TestPrerender:
    def finish(self):
        assert tts._ahead.wait_idle(2)

    def test_a_prerendered_line_needs_no_piper(self, piper):
        tts.prerender(["Main work.", "Squats."])
        self.finish()
        assert piper.ran() == ["piper", "piper"]
        tts.say("Squats.")
        piper.nth("aplay").end()
        finish_speech()
        assert piper.ran() == ["piper", "piper", "aplay"]

    def test_lines_are_rendered_one_at_a_time_in_order_at_low_priority(self, piper):
        del piper.codes["piper"]
        tts.prerender(["Main work.", None, "", "Squats.", "Main work.", "..."])
        for n, text in enumerate(["Main work.", "Squats."]):
            render = piper.nth("piper", n)
            assert len(piper.procs) == n + 1
            assert render.cmd[:4] == ["nice", "-n", "10", "piper"]
            while render.text is None:
                time.sleep(0.001)
            assert render.text == text
            Path(render.cmd[-1]).write_bytes(piper.piper_wav)
            render.end()
        self.finish()
        assert len(piper.procs) == 2

    def test_cached_lines_are_not_rendered_again(self, piper):
        for _ in range(2):
            tts.prerender(["Main  work.", "Main work.\n"])
            self.finish()
        assert piper.ran() == ["piper"]

    def test_volume_is_not_part_of_what_is_cached(self, piper):
        piper.codes["aplay"] = 0
        for volume in (1.0, 0.5):
            audio.settings.volume = volume
            tts.say("Main work.")
            finish_speech()
        assert piper.ran() == ["piper", "aplay", "aplay"]
        loud, soft = (wav_peak(p.heard) for p in piper.procs[1:])
        assert soft == pytest.approx(loud * 0.5, abs=2)

    def test_a_replaced_model_renders_anew(self, piper, tmp_path):
        tts.prerender(["Main work."])
        self.finish()
        (tmp_path / "en_US-test.onnx").write_bytes(b"another voice")
        tts.prerender(["Main work."])
        self.finish()
        assert piper.ran() == ["piper", "piper"]

    def test_a_line_being_rendered_is_waited_for_not_rendered_twice(self, piper):
        del piper.codes["piper"]
        tts.prerender(["Lower body today."])
        render = piper.nth("piper")
        tts.say("Lower body today.")
        Path(render.cmd[-1]).write_bytes(piper.piper_wav)
        render.end()
        piper.nth("aplay").end()
        finish_speech()
        assert piper.ran() == ["piper", "aplay"]

    def test_a_line_due_now_does_not_wait_for_the_ones_ahead(self, piper):
        del piper.codes["piper"]
        tts.prerender(["Much later."])
        ahead = piper.nth("piper")
        tts.say("Now.")
        now = piper.nth("piper", 1)
        assert now.cmd[0] == "piper"  # at normal priority
        Path(now.cmd[-1]).write_bytes(piper.piper_wav)
        now.end()
        piper.nth("aplay").end()
        finish_speech()
        assert ahead.returncode is None
        ahead.end(0)

    def test_silencing_speech_leaves_the_rendering_alone(self, piper):
        del piper.codes["piper"]
        tts.prerender(["Much later."])
        ahead = piper.nth("piper")
        tts.terminate_say()
        assert not ahead.terminated
        ahead.end(0)

    def test_breakage_is_known_before_the_first_line(self, piper):
        piper.codes["piper"] = 1
        tts.prerender(["Main work.", "Squats.", "Done."])
        self.finish()
        assert piper.ran() == ["piper"]  # one failure is enough
        assert tts.voice_status().degraded

    def test_does_nothing_without_piper_or_when_muted(self, piper):
        audio.settings.muted = True
        tts.prerender(["Main work."])
        audio.settings.muted = False
        piper.programs = {"espeak-ng"}
        tts.prerender(["Main work."])
        self.finish()
        assert piper.procs == []


# ---------------------------------------------------------------------------
# tts.py — the same on real processes: scripts standing in for the voices
# ---------------------------------------------------------------------------

@pytest.mark.skipif(not os.path.exists("/bin/sh"), reason="needs a shell")
class TestRealProcesses:
    @pytest.fixture
    def scripts(self, no_audio, monkeypatch, tmp_path):
        """Factory: scripts(piper="exit 1", ...) puts those programs, and no
        others, on the PATH. Each notes its name in the returned file."""
        ran = tmp_path / "ran"
        ran.touch()

        def install(**bodies):
            bin_dir = tmp_path / "bin"
            bin_dir.mkdir()
            for name, body in bodies.items():
                script = bin_dir / name.replace("_", "-")
                script.write_text(f'#!/bin/sh\necho "{script.name}" >> "{ran}"\n{body}\n')
                script.chmod(0o755)
            monkeypatch.setenv("PATH", str(bin_dir))
            model = tmp_path / "en_US-test.onnx"
            model.write_bytes(b"onnx")
            monkeypatch.setenv("PIPER_MODEL", str(model))
            monkeypatch.setattr(tts, "shutil", shutil)
            monkeypatch.setattr(tts, "subprocess", subprocess)
            monkeypatch.setattr(tts, "_submit", REAL_SUBMIT)
            monkeypatch.setattr(tts, "CHIME_GRACE", 0.0)
            return ran

        return install

    @pytest.fixture
    def started(self, monkeypatch):
        """Every Popen tts makes."""
        procs = []
        real_spawn = tts._spawn

        def spawn(*args, **kwargs):
            proc = real_spawn(*args, **kwargs)
            procs.append(proc)
            return proc

        monkeypatch.setattr(tts, "_spawn", spawn)
        return procs

    def test_piper_that_dies_at_startup_is_replaced_and_reaped(self, scripts, started, capfd):
        ran = scripts(piper="echo broken >&2; exit 1", aplay="exit 0", espeak_ng="exit 0")
        tts.say("Main work.")
        finish_speech(5)
        assert ran.read_text().split() == ["piper", "espeak-ng"]
        assert [p.returncode for p in started] == [1, 0]  # both reaped
        assert capfd.readouterr() == ("", "")  # nothing over the live screen

    def test_rendered_line_reaches_the_player_whole(self, scripts, tmp_path):
        wav = tmp_path / "said.wav"
        wav.write_bytes(audio._generate_tone(220, 200, 1.0))
        heard = tmp_path / "heard.wav"
        cat = shutil.which("cat")
        scripts(piper=f'{cat} "{wav}" > "$4"', aplay=f'{cat} > "{heard}"')
        audio.settings.volume = 0.5
        tts.say("Main work.")
        finish_speech(5)
        assert audio.wav_seconds(heard) == audio.wav_seconds(wav)
        assert wav_peak(heard.read_bytes()) == pytest.approx(wav_peak(wav.read_bytes()) / 2, abs=2)
        assert not tts.voice_status().degraded

    def test_terminate_say_stops_and_reaps_a_running_line(self, scripts, started):
        scripts(espeak_ng=f"exec {shutil.which('sleep')} 30")
        tts.say("A very long story")
        while not started:
            time.sleep(0.001)
        before = time.monotonic()
        tts.terminate_say()
        assert time.monotonic() - before < 1
        assert started[0].returncode == -15
        finish_speech()

    @pytest.mark.skipif(not shutil.which("timeout"), reason="needs coreutils")
    def test_one_that_ignores_being_asked_is_ended_with_all_it_started(
        self, scripts, started, tmp_path, monkeypatch
    ):
        """The player is a child of timeout, which alone would not take it along."""
        pid, timeout, sleep = tmp_path / "pid", shutil.which("timeout"), shutil.which("sleep")
        scripts(
            timeout=f'exec {timeout} "$@"',
            espeak_ng=f"trap '' TERM; echo $$ > \"{pid}\"; {sleep} 30; :",
        )
        monkeypatch.setattr(tts, "STOP_GRACE", 0.02)
        tts.say("A very long story")
        deadline = time.monotonic() + 5
        while not (pid.exists() and pid.read_text().strip()) and time.monotonic() < deadline:
            time.sleep(0.001)
        tts.terminate_say()
        assert started[0].returncode == -9
        with pytest.raises(ProcessLookupError):  # as soon as somebody has reaped it
            while time.monotonic() < deadline:
                os.kill(int(pid.read_text()), 0)
                time.sleep(0.001)
        finish_speech()

# ---------------------------------------------------------------------------
# tts.py — captions and proc reaping
# ---------------------------------------------------------------------------

class TestCaptionsAndReaping:
    def test_say_sets_caption(self, no_audio):
        tts.say("Three sets of squats.")
        text, age = tts.current_caption()
        assert text == "Three sets of squats."
        assert 0 <= age < 60  # just set (real wall clock)
        assert no_audio.spoken == ["Three sets of squats."]

    def test_speak_skips_empty_lines(self, no_audio):
        tts._set_caption("")
        tts.speak(None)
        tts.speak("")
        assert no_audio.spoken == []
        assert tts.current_caption()[0] == ""
        tts.speak("real line")
        assert no_audio.spoken == ["real line"]
        assert tts.current_caption()[0] == "real line"

    def test_reap_drops_finished_procs_only(self, monkeypatch):
        finished = FakePopen(["say", "done"])
        finished.returncode = 0
        running = FakePopen(["say", "going"])
        monkeypatch.setattr(tts, "_say_procs", [finished, running])
        tts._reap()
        assert tts._say_procs == [running]

    def test_terminate_say_stops_running_and_clears_list(self, monkeypatch):
        monkeypatch.setattr(tts, "subprocess", make_subprocess_stub([]))
        running = FakePopen(["say", "going"])
        monkeypatch.setattr(tts, "_say_procs", [running])
        tts.terminate_say()
        assert running.terminated
        assert tts._say_procs == []


# ---------------------------------------------------------------------------
# rest_timer: the T-5s pre-rest-end warning tick (recommendations §7)
# ---------------------------------------------------------------------------

def run_rest_timer(rest_seconds: int, spins: int, monkeypatch, *, real_sound: bool = False):
    """Drive screens.rest_timer headlessly for `spins` quarter-second loop
    iterations (then 'enter' ends it). Returns the list of (marker, elapsed)
    chimes fired — or, with real_sound=True, leaves screens.play_sound alone
    and returns nothing (the caller wires its own recorder)."""
    from conftest import FakeClock, ScriptedKeys
    from rich.console import Console
    from rich.live import Live

    from exercise_coach import screens
    from exercise_coach.cassette import load_cassette_from_dict

    cassette = load_cassette_from_dict({
        "version": "1.1",
        "meta": {"date": "2026-07-12", "title": "Tick Test", "rest_default": 75},
        "phases": [{"type": "main", "groups": [
            {"type": "straight", "rounds": 2, "rest": rest_seconds,
             "exercises": [{"name": "Squat", "reps": 10}]},
        ]}],
    })
    clock = FakeClock()
    start = clock.t
    fired: list[tuple[bytes, float]] = []
    if not real_sound:
        monkeypatch.setattr(
            screens, "play_sound", lambda data: fired.append((data, clock.t - start)),
        )
    keys = ScriptedKeys([""] * spins + ["enter"])
    live = Live(console=Console(file=io.StringIO(), force_terminal=True, width=100, height=40))
    screens.rest_timer(
        live, cassette, 0, 0, rest_seconds,
        now=clock.now, read_key=keys, sleep=clock.sleep,
    )
    return fired


class TestRestWarningTick:
    """The warning at T-5s: once per rest_timer invocation, through the
    volume-gated play_sound, and never for tiny rests. The countdown ticks on
    3, 2 and 1 follow it (tests/test_screens.py has the details)."""

    def test_fires_exactly_once_at_t_minus_5(self, monkeypatch, no_audio):
        # 60s rest, ended at 57.5s elapsed: the first tick with remaining <= 5
        # runs at elapsed 55.0 exactly (0.25s loop steps), and only that one.
        fired = run_rest_timer(60, spins=230, monkeypatch=monkeypatch)
        assert fired == [(b"rest_warning", 55.0), (b"tick", 57.0)]

    def test_fires_before_the_rest_done_ding_in_overtime(self, monkeypatch, no_audio):
        # Run a 10s rest into overtime: warning at 5.0, ding just past 10.0.
        fired = run_rest_timer(10, spins=45, monkeypatch=monkeypatch)
        assert fired == [
            (b"rest_warning", 5.0),
            (b"tick", 7.0), (b"tick", 8.0), (b"tick", 9.0),
            (b"rest_done", 10.25),
        ]

    def test_skipped_entirely_for_short_rests(self, monkeypatch, no_audio):
        # A 6s rest spends most of its life with remaining <= 5, but rests
        # under 8s never blip — the blip and ding would land back-to-back.
        fired = run_rest_timer(6, spins=20, monkeypatch=monkeypatch)
        assert fired == [(b"tick", 3.0), (b"tick", 4.0), (b"tick", 5.0)]

    def test_8s_rest_is_the_shortest_that_warns(self, monkeypatch, no_audio):
        fired = run_rest_timer(8, spins=16, monkeypatch=monkeypatch)
        assert fired == [(b"rest_warning", 3.0)]

    def test_replayed_pending_rest_gets_its_own_warning(self, make_player, no_audio):
        """'b' during a rest leaves it pending; re-entering the group restarts
        the rest in full — a fresh rest_timer invocation, so the T-5s tick
        fires again for the replay."""
        cass = {
            "version": "1.1",
            "meta": {"date": "2026-07-12", "title": "Replay", "rest_default": 75},
            "phases": [{"type": "main", "groups": [
                {"type": "straight", "rounds": 2, "rest": 60,
                 "exercises": [{"name": "Squat", "reps": 10}]},
            ]}],
        }
        keys = (
            ["enter", "enter"]        # transition + set 1
            + [""] * 221 + ["b"]      # rest to T-5 (warning), then interrupt it
            + [""] * 221 + ["enter"]  # the replayed rest, warned again, ended
            + ["enter"]               # set 2
        )
        h = make_player(cass, keys=keys)
        h.run()
        assert h.player.is_complete()
        assert no_audio.sounds.count(b"rest_warning") == 2

    def test_muted_skips_the_warning_tick(self, monkeypatch, no_audio):
        """End-to-end through the real play_sound: muted means no temp WAV is
        ever written for the tick (same gate as every other tone)."""
        wavs: list[bytes] = []
        proc = types.SimpleNamespace(poll=lambda: 0)
        monkeypatch.setattr(audio, "_sound_path", lambda data: wavs.append(data) or "/nonexistent.wav")
        monkeypatch.setattr(
            audio, "subprocess",
            types.SimpleNamespace(Popen=lambda *a, **k: proc, DEVNULL=None),
        )
        monkeypatch.setattr(audio, "_players", [])
        from exercise_coach import screens
        monkeypatch.setattr(screens, "play_sound", REAL_PLAY_SOUND)
        monkeypatch.setattr(screens, "sound_rest_warning", audio.sound_rest_warning)

        # 225 loops end the rest at 56.25s: after the warning, before the ticks.
        audio.settings.muted = True
        run_rest_timer(60, spins=225, monkeypatch=monkeypatch, real_sound=True)
        assert wavs == []

        audio.settings.muted = False
        run_rest_timer(60, spins=225, monkeypatch=monkeypatch, real_sound=True)
        assert len(wavs) == 1  # unmuted control: the same run does play it
