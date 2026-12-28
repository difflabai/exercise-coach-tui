"""Tests for exercise_coach.voice: the cache of rendered lines and the queue
that hands lines to a voice. No processes here; those are in test_audio_tts.py."""

import os
import threading
import time

import pytest

from exercise_coach import audio, voice

SPEECH = audio._generate_tone(220, 200)


@pytest.fixture
def model(tmp_path):
    path = tmp_path / "en_US-test.onnx"
    path.write_bytes(b"onnx")
    return str(path)


# ---------------------------------------------------------------------------
# Cache
# ---------------------------------------------------------------------------

class TestCache:
    def test_lives_under_xdg_cache_home(self, monkeypatch, tmp_path):
        monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "c"))
        assert voice.cache_dir() == tmp_path / "c" / "exercise-coach" / "voice"
        assert voice.cache_dir().is_dir()

    def test_falls_back_to_the_session_dir(self, monkeypatch, tmp_path):
        (tmp_path / "file").touch()
        monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "file"))
        (tmp_path / "session").mkdir()
        monkeypatch.setattr(audio, "_sound_dir", str(tmp_path / "session"))
        assert voice.cache_dir() == tmp_path / "session"

    def test_name_depends_on_text_model_and_rate(self, model, tmp_path):
        path = voice.cached_path("Main work.", model, 22050)
        assert path == voice.cached_path("Main work.", model, 22050)
        other_model = tmp_path / "en_US-other.onnx"
        other_model.write_bytes(b"onnx")
        others = {
            voice.cached_path("Main work", model, 22050),
            voice.cached_path("Main work.", str(other_model), 22050),
            voice.cached_path("Main work.", model, 16000),
        }
        assert len(others | {path}) == 4

    def test_name_does_not_reveal_the_text(self, model):
        assert "main" not in voice.cached_path("Main work.", model, 22050).name.lower()

    @pytest.mark.parametrize("content,speech", [
        (SPEECH, True), (b"", False), (SPEECH[:20], False),
        (audio._generate_tone(220, 50), False),
    ], ids=["speech", "empty", "torn", "blip"])
    def test_is_speech(self, tmp_path, content, speech):
        path = tmp_path / "line.wav"
        assert not voice.is_speech(path)  # not there yet
        path.write_bytes(content)
        assert voice.is_speech(path) is speech

    def test_prune_drops_the_longest_unused_lines_first(self, tmp_path):
        for age, name in enumerate(["newest", "middle", "oldest"]):
            path = tmp_path / f"{name}.wav"
            path.write_bytes(b"x" * 100)
            os.utime(path, (1000 - age, 1000 - age))
        voice.mark_used(tmp_path / "oldest.wav")  # said again just now
        voice.prune(tmp_path, limit=250)
        assert {p.stem for p in tmp_path.iterdir()} == {"oldest", "newest"}

    def test_prune_leaves_a_cache_within_its_limit_alone(self, tmp_path):
        (tmp_path / "line.wav").write_bytes(b"x" * 100)
        voice.prune(tmp_path, limit=100)
        assert (tmp_path / "line.wav").exists()

    def test_prune_removes_only_abandoned_partial_renders(self, tmp_path):
        fresh, dead = (tmp_path / f"{voice.PART_PREFIX}{n}-x.wav" for n in (1, 2))
        for path in (fresh, dead):
            path.write_bytes(b"x")
        old = time.time() - voice.PART_MAX_AGE - 1
        os.utime(dead, (old, old))
        voice.prune(tmp_path, limit=0)
        assert fresh.exists() and not dead.exists()


# ---------------------------------------------------------------------------
# Queue
# ---------------------------------------------------------------------------

class TestLineQueue:
    def test_handles_lines_in_order_on_one_daemon_thread(self):
        seen = []
        queue = voice.LineQueue(
            "speech", lambda line: seen.append((line.text, threading.current_thread())),
        )
        for text in "abc":
            queue.put(text)
        assert queue.wait_idle(2)
        assert [text for text, _ in seen] == ["a", "b", "c"]
        assert all(thread.daemon for _, thread in seen)

    def test_the_thread_ends_with_the_last_line_and_returns_with_the_next(self):
        threads = []
        queue = voice.LineQueue("speech", lambda _line: threads.append(threading.current_thread()))
        for _ in range(2):
            queue.put("x")
            assert queue.wait_idle(2)
            threads[-1].join(2)
            assert not threads[-1].is_alive()
        assert len(set(threads)) == 2

    def test_an_error_costs_one_line_only(self, recwarn):
        seen = []

        def handle(line):
            if line.text == "bad":
                raise RuntimeError("boom")
            seen.append(line.text)

        queue = voice.LineQueue("speech", handle)
        queue.put("bad")
        queue.put("good")
        assert queue.wait_idle(2)
        assert seen == ["good"]

    def test_clear_cancels_the_current_line_and_returns_the_waiting_ones(self):
        entered = threading.Event()

        def handle(line):
            entered.set()
            assert line.cancelled.wait(2)

        queue = voice.LineQueue("speech", handle)
        assert not queue.busy()
        queue.put("current")
        assert entered.wait(2)
        queue.put("waiting", shown=False)
        assert queue.busy()
        assert [(line.text, line.shown) for line in queue.clear()] == [("waiting", False)]
        assert not queue.busy()  # even if the cancelled line takes a moment to end
        assert queue.wait_idle(2)

    def test_lines_past_their_time_go_to_on_stale(self):
        clock = {"t": 0.0}
        handled, stale = [], []

        def handle(line):
            handled.append(line.text)
            clock["t"] += 6  # each line takes six seconds to say

        gate = threading.Event()
        queue = voice.LineQueue(
            "speech", lambda line: (gate.wait(2), handle(line)),
            on_stale=lambda line: stale.append(line.text), now=lambda: clock["t"],
        )
        for text in "abcd":
            queue.put(text, stale_after=10)
        gate.set()
        assert queue.wait_idle(2)
        assert handled == ["a", "b"]
        assert stale == ["c", "d"]

    def test_wait_idle_reports_a_timeout(self):
        release = threading.Event()
        queue = voice.LineQueue("speech", lambda _line: release.wait(2))
        assert queue.wait_idle(0)
        queue.put("x")
        assert queue.wait_idle(0.01) is False
        release.set()
        assert queue.wait_idle(2) is True
