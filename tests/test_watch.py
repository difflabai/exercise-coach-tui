"""The waiting screen: workouts that arrive as files, or are pasted."""

import json
from pathlib import Path

import pytest

from exercise_coach import term, watch
from exercise_coach.cassette import load_cassette_from_dict
from exercise_coach.events import Event
from exercise_coach.inbox import Candidate, Watcher
from exercise_coach.watch import Arrival, watch_screen


def workout(title: str) -> dict:
    return {
        "version": "1.2", "meta": {"date": "2026-03-21", "title": title},
        "phases": [{"type": "main", "groups": [
            {"type": "straight", "rounds": 2, "rest": 60, "exercises": [{"name": "Squat", "reps": 5}]},
        ]}],
    }


class FakeWatcher:
    """Hands out what `arrive` was given."""
    scans = 0

    def __init__(self) -> None:
        self.waiting: list[Candidate] = []

    def arrive(self, title: str) -> None:
        self.waiting.append(Candidate(Path(title), title, None, 0.0, title, False))

    def poll(self) -> Candidate | None:
        self.scans += 1
        return self.waiting.pop(0) if self.waiting else None


@pytest.fixture
def watcher():
    return FakeWatcher()


def load(path: Path):
    return None if path.name == "broken" else load_cassette_from_dict(workout(path.name))


def test_a_file_is_offered_and_enter_starts_it(screen, watcher):
    def nothing_yet():
        assert "Waiting for today's workout" in screen.text
        assert screen.sounds == []
        watcher.arrive("Leg day")

    def offered():
        assert "Leg day" in screen.text

    # Enter does nothing while there is nothing to start.
    arrival = screen.run(watch_screen, watcher, load, steps=["enter", 1, nothing_yet, 1, offered, "enter"])
    assert (arrival.event, arrival.candidate.title) == (Event.DONE, "Leg day")
    assert arrival.cassette.meta["title"] == "Leg day"
    assert [name for name, _ in screen.sounds] == ["workout_found"]


def test_x_goes_back_to_waiting(screen, watcher):
    def waiting_again():
        assert "Waiting for today's workout" in screen.text

    watcher.arrive("Leg day")
    arrival = screen.run(watch_screen, watcher, load, steps=[1, "x", 1, waiting_again, "q"])
    assert arrival == Arrival(Event.QUIT)


def test_a_newer_file_takes_the_place_of_the_first(screen, watcher):
    watcher.arrive("Leg day")
    arrival = screen.run(
        watch_screen, watcher, load,
        steps=[1, lambda: watcher.arrive("Leg day, corrected"), 1, "enter"],
    )
    assert arrival.candidate.title == "Leg day, corrected"


def test_a_file_that_does_not_load_is_ignored(screen, watcher):
    watcher.arrive("broken")
    arrival = screen.run(watch_screen, watcher, load, steps=[1, 1, "enter", "q"])
    assert arrival.event is Event.QUIT
    assert screen.sounds == []


@pytest.mark.parametrize("spoil", ["load", "draw"])
def test_a_file_that_breaks_something_is_ignored_too(screen, watcher, monkeypatch, spoil):
    """It would end the waiting again at every start."""
    def broken(*_args, **_kwargs):
        raise RuntimeError("no such luck")

    def still_waiting():
        assert "Waiting for today's workout" in screen.text

    if spoil == "draw":
        monkeypatch.setattr(watch, "build_found_panel", broken)
    watcher.arrive("Leg day")
    arrival = screen.run(
        watch_screen, watcher, broken if spoil == "load" else load, steps=[1, 1, still_waiting, "q"],
    )
    assert arrival.event is Event.QUIT
    assert screen.sounds == []


def test_pasting_right_here_brings_the_text_along(screen, watcher, monkeypatch):
    monkeypatch.setattr(term, "_pasted", '{"a": 1}')
    arrival = screen.run(watch_screen, watcher, load, steps=[1, "paste"])
    assert arrival == Arrival(Event.PASTE, text='{"a": 1}')


def test_v_asks_for_the_paste_prompt(screen, watcher):
    assert screen.run(watch_screen, watcher, load, steps=["v"]) == Arrival(Event.PASTE)


def test_with_a_real_folder(screen, tmp_path):
    clock = screen.clock
    watcher = Watcher([tmp_path], interval=1, clock=clock.now)

    def download():
        (tmp_path / "today.json").write_text(json.dumps(workout("Downloaded")))

    arrival = screen.run(
        watch_screen, watcher, lambda p: load_cassette_from_dict(json.loads(p.read_text())),
        steps=[1, download, 1, 1, 1, "enter"], watching="a folder", posts_to="#training",
    )
    assert arrival.cassette.meta["title"] == "Downloaded"
    assert watcher.scans == 4


def test_a_notice_shows_for_a_moment(screen, watcher):
    def shown():
        assert "! no workout in that paste" in screen.text

    def gone():
        assert "no workout in that paste" not in screen.text

    screen.run(
        watch_screen, watcher, load, notice="! no workout in that paste",
        steps=[1, shown, 5, 0.1, gone, "q"],
    )
