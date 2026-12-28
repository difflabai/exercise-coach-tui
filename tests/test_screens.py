"""The interactive screens, one at a time: counts, corrections, clocks, sounds."""

import copy
import os
import pty
import signal
import sys
import termios
import threading
import time
from io import StringIO

import pytest
from conftest import ScreenHarness
from rich.console import Console

from exercise_coach import screens, term
from exercise_coach.cassette import load_cassette_from_dict
from exercise_coach.events import Event
from exercise_coach.screens import CountEntry, Cues, Session, SetResult


def exercise(name="Squat", reps=10, **more) -> dict:
    return {"name": name, "reps": reps, "load": "50 lbs", **more}


def cassette_of(*groups: dict):
    return load_cassette_from_dict({
        "version": "1.2",
        "meta": {"date": "2026-03-21", "title": "Screens", "rest_default": 60},
        "phases": [{"type": "main", "groups": list(groups)}],
    })


def group_of(*exercises: dict, rounds=3, **more) -> dict:
    kind = "superset" if len(exercises) > 1 else "straight"
    return {"type": kind, "rounds": rounds, "rest": 60, "exercises": list(exercises), **more}


@pytest.fixture
def workout():
    """Squat 3x10, then Row + Curl 2x8/12, then Plank 2x30s."""
    return cassette_of(
        group_of(exercise()),
        group_of(exercise("Row", 8), exercise("Curl", 12), rounds=2),
        group_of(exercise("Plank", 30, timed=True), rounds=2),
    )


def results(cassette) -> list[tuple[int | None, bool]]:
    return [
        (s.actual_reps, s.failure)
        for phase in cassette.phases for group in phase.groups
        for ex in group.exercises for s in ex.sets
    ]


# ---------------------------------------------------------------------------
# A whole set
# ---------------------------------------------------------------------------

class TestRepSet:
    def play(self, screen, workout, *steps, session=None) -> SetResult:
        return screen.run(
            screens.play_set, workout, 0, 0, 0, 0, steps=steps, session=session or Session(),
        )

    @pytest.mark.parametrize("keys, actual, failure, reaction", [
        (["enter"], 10, False, "set"),
        (["1", "2", "enter"], 12, False, "beat"),
        (["1", "0", "enter"], 10, False, "set"),
        (["7", "enter"], 7, True, "fail"),
        (["0", "enter"], 0, True, "fail"),
        # f after the number means: failed at that one.
        (["7", "f"], 7, True, "fail"),
        (["1", "0", "f"], 10, True, "fail"),
        (["1", "2", "f"], 12, False, "beat"),
        # f first, as ever.
        (["f", "7", "enter"], 7, True, "fail"),
        (["f", "1", "0", "enter"], 10, True, "fail"),
        (["f", "enter"], 0, True, "fail"),
        (["f", "1", "2", "enter"], 12, False, "beat"),
    ])
    def test_counts(self, screen, workout, keys, actual, failure, reaction):
        result = self.play(screen, workout, *keys)
        assert (result.event, result.reaction) == (Event.DONE, reaction)
        assert results(workout)[0] == (actual, failure)
        assert all(r == (None, False) for r in results(workout)[1:])

    def test_typing_shows_and_backspace_and_escape_undo_it(self, screen, workout):
        def shows(words, there=True):
            def look():
                assert (words in screen.text) is there, screen.text
            return look

        self.play(
            screen, workout, shows("record", False),
            "1", "3", shows("Enter record 13"), "\x7f", shows("Enter record 1 "),
            "esc", shows("record", False), "enter",
        )
        assert results(workout)[0] == (10, False)

    def test_letters_do_nothing_while_a_number_shows(self, screen, workout):
        result = self.play(screen, workout, "1", "s", "b", "j", "p", "1", "enter")
        assert result.reaction == "beat"
        assert results(workout)[0] == (11, False)

    @pytest.mark.parametrize("key, event", [
        ("s", Event.SKIP), ("b", Event.BACK), ("j", Event.JUMP),
    ])
    def test_leaving_records_nothing(self, screen, workout, key, event):
        session = Session()
        assert self.play(screen, workout, key, session=session) == SetResult(event)
        assert all(r == (None, False) for r in results(workout))
        assert session.latest is None

    def test_escape_takes_back_an_accidental_f(self, screen, workout):
        def nothing_yet():
            assert results(workout)[0] == (None, False)

        result = self.play(screen, workout, "f", "4", "esc", nothing_yet, "enter")
        assert result.reaction == "set"
        assert results(workout)[0] == (10, False)

    def test_the_time_covers_the_set_alone(self, screen, workout):
        # 20 s of work, a 60 s pause, 5 s more, then 40 s of looking for keys.
        result = self.play(screen, workout, 20, "p", 60, "p", 5, "f", 40, "8", "enter")
        assert result.seconds == pytest.approx(25)

    def test_ctrl_z_is_ignored_while_a_count_is_asked(self, screen, workout):
        self.play(screen, workout, "f", "4", "ctrl-z", "enter")
        assert results(workout)[0] == (4, True)

    def test_ctrl_z_suspends_from_the_set(self, screen, workout):
        with pytest.raises(term.WorkoutPaused):
            self.play(screen, workout, "ctrl-z")

    def test_without_an_entry_digits_mean_nothing(self, screen, workout):
        group = workout.phases[0].groups[0]
        ev, _ = screen.run(
            screens.rep_set_screen, workout, 0, 0, group, group.exercises[0], 0, 0,
            steps=["5", lambda: None, "enter"],
        )
        assert ev is Event.DONE
        assert "other count" not in screen.text


class TestCountEntry:
    def test_three_digits_at_most(self):
        entry = CountEntry()
        for key in "1234":
            entry.take(key)
        assert entry.count == 123

    @pytest.mark.parametrize(("target", "count"), [(12, 123), (999, 1234), (1500, 12345)])
    def test_a_long_target_has_room(self, target, count):
        entry = CountEntry(target)
        for key in "123456":
            entry.take(key)
        assert entry.count == count

    @pytest.mark.parametrize("keys", [
        ["1", "5", "0", "0", "enter"], ["f", "1", "5", "0", "0", "enter"],
    ])
    def test_a_thousand_steps_are_recorded_as_such(self, screen, keys):
        steps = cassette_of(group_of(exercise("Steps", 2000), rounds=1))
        session = Session()
        screen.run(screens.play_set, steps, 0, 0, 0, 0, steps=keys, session=session)
        assert steps.phases[0].groups[0].exercises[0].sets[0].actual_reps == 1500
        screen.run(
            screens.fix_last_set, steps, 0, 0, session=session, steps=["1", "7", "0", "0", "enter"],
        )
        assert steps.phases[0].groups[0].exercises[0].sets[0].actual_reps == 1700

    def test_only_plain_digits_count(self):
        entry = CountEntry()
        assert not entry.take("²")
        assert not entry.take("x")
        assert entry.count is None

    def test_keys_keep_their_meaning_until_a_number_shows(self):
        entry = CountEntry()
        assert not entry.take_over("s")
        entry.take_over("4")
        assert entry.take_over("s")
        for key in ("f", "m", "enter", "-", "+", "ctrl-z"):
            assert not entry.take_over(key)


class TestHold:
    def play(self, screen, workout, *steps, session=None) -> SetResult:
        return screen.run(
            screens.play_set, workout, 0, 2, 0, 0, steps=steps, session=session or Session(),
        )

    @pytest.mark.parametrize("steps, held, failure, reaction", [
        ([3, 10, 21], 30, False, "set"),
        ([3, 12.5, "enter"], 13, True, "fail"),
        ([3, 5, "f", "9", "enter"], 9, True, "fail"),
        ([3, 5, "f", "3", "0", "enter"], 30, True, "fail"),
        # Held on after the bell: that is more than asked, not less.
        ([3, 5, "f", "4", "5", "enter"], 45, False, "beat"),
    ])
    def test_counts(self, screen, workout, steps, held, failure, reaction):
        assert self.play(screen, workout, *steps).reaction == reaction
        assert results(workout)[-2] == (held, failure)

    @pytest.mark.parametrize("steps, event", [
        (["s"], Event.SKIP), ([1, "b"], Event.BACK), ([3, 4, "s"], Event.SKIP),
    ])
    def test_leaving_records_nothing(self, screen, workout, steps, event):
        assert self.play(screen, workout, *steps) == SetResult(event)
        assert results(workout)[-2] == (None, False)

    def test_the_count_in_beats_once_a_second(self, screen, workout):
        self.play(screen, workout, *[0.1] * 35, "s")
        assert [name for name, _ in screen.sounds] == ["tick", "tick", "tick", "go"]
        for (_, at), due in zip(screen.sounds, (0, 1, 2, 3), strict=True):
            assert due <= at <= due + 0.11

    def test_a_pause_stops_the_count_in(self, screen, workout):
        def quiet():
            assert screen.sounds == [("tick", 0), ("tick", 1.5)]

        self.play(screen, workout, 1.5, "p", 30, quiet, "p", 0.4, quiet, 0.2, 1, "s")
        assert screen.sounds[2:] == [("tick", 32.1), ("go", 33.1)]

    def test_a_pause_stops_the_hold(self, screen, workout):
        def paused():
            assert "Hold stays at 0:20" in screen.text

        self.play(screen, workout, 3, 10.5, "p", 100, paused, "p", 19, 1)
        assert results(workout)[-2] == (30, False)

    @pytest.fixture
    def talking(self, monkeypatch):
        """The voice is in the middle of a line until `talking.clear()`."""
        busy = threading.Event()
        busy.set()
        monkeypatch.setattr(screens, "wait_for_speech", lambda _seconds: not busy.is_set())
        monkeypatch.setattr(screens, "terminate_say", busy.clear)
        return busy

    def test_the_count_in_waits_for_the_voice(self, screen, workout, no_audio, talking):
        def still_waiting():
            assert (screen.sounds, no_audio.spoken) == ([], [])

        self.play(screen, workout, 4, still_waiting, talking.clear, 0.5, 3, "s")
        assert no_audio.spoken == ["Get in position", "Go"]
        assert screen.sounds == [("tick", 4), ("go", 7.5)]

    def test_but_not_forever(self, screen, workout, no_audio, talking):
        self.play(screen, workout, screens.INTRO_WAIT, 3, "s")
        assert no_audio.spoken == ["Get in position", "Go"]

    def test_enter_does_not_wait_for_the_voice(self, screen, workout, talking):
        self.play(screen, workout, 1, "enter", 3, "s")
        assert not talking.is_set()  # it was cut off
        assert screen.sounds == [("tick", 1), ("go", 4)]

    def test_waiting_does_not_look_like_a_countdown(self, screen, workout, talking):
        def says(what, *, counting):
            assert ("Starts when the voice is done" in screen.text) is not counting, what
            assert ("Enter start now" in screen.text) is not counting, what
            assert ("position" in screen.text) is counting, what

        self.play(
            screen, workout, lambda: says("from the first frame on", counting=False),
            1, lambda: says("waits", counting=False), talking.clear,
            0.1, lambda: says("counts", counting=True), 3, "s",
        )

    def test_a_chime_is_too_short_to_mention(self, screen, workout, monkeypatch):
        monkeypatch.setattr(screens, "chime_seconds_left", lambda: 1.0)

        def says(what, *, waits):
            assert ("Starts when the voice is done" in screen.text) is waits, what
            assert "Enter start now" in screen.text  # it does, all the while

        self.play(
            screen, workout, 0.1, lambda: says("no flicker", waits=False),
            0.5, lambda: says("it takes long", waits=True), "enter", 3, "s",
        )

    def test_the_count_in_waits_for_the_chime_before_it(self, screen, workout, monkeypatch):
        rung_out = screen.clock.t + 0.4
        monkeypatch.setattr(
            screens, "chime_seconds_left", lambda: max(0.0, rung_out - screen.clock.t),
        )
        self.play(screen, workout, *[0.1] * 5, 3, "s")
        assert [name for name, _ in screen.sounds][:1] == ["tick"]
        assert screen.sounds[0][1] >= 0.4

    def test_done_comes_after_the_chime_of_the_set(self, screen, workout, no_audio):
        screen.run(
            screens.play_set, workout, 0, 2, 0, 0, steps=[3, 10, 21], session=Session(),
            recorded=lambda reaction: no_audio.spoken.append(f"({reaction})"),
        )
        assert no_audio.spoken[-2:] == ["(set)", "Done"]

    def test_cues_are_spoken_on_time(self, screen, no_audio):
        c = cassette_of(group_of(exercise("Plank", 30, timed=True), rounds=1, voice_during_set=[
            [{"at_seconds": 10, "line": "Breathe."}],
        ]))
        screen.run(screens.play_set, c, 0, 0, 0, 0, session=Session(), steps=[
            3, 9, lambda: no_audio.spoken.append("(9 s)"), 1.5, 20,
        ])
        assert no_audio.spoken == ["Get in position", "Go", "(9 s)", "Breathe.", "Done"]


# ---------------------------------------------------------------------------
# Rest
# ---------------------------------------------------------------------------

def rest(screen, workout, seconds, *steps, session=None) -> Event:
    return screen.run(
        screens.rest_timer, workout, 0, 0, seconds, steps=steps, session=session or Session(),
    )


class TestRestSounds:
    @pytest.mark.parametrize("frame", [1 / 12, 0.1, 0.23, 0.4, 0.7])
    def test_every_beat_once_whatever_the_frame_rate(self, screen, workout, frame):
        rest(screen, workout, 10, *[frame] * int(11 / frame), "enter")
        assert [n for n, _ in screen.sounds] == ["rest_warning", "tick", "tick", "tick", "rest_done"]
        for (_, at), due in zip(screen.sounds, (5, 7, 8, 9, 10), strict=True):
            assert due <= at <= due + frame + 0.001

    def test_frames_exactly_on_the_beat(self, screen, workout):
        rest(screen, workout, 10, *[1] * 10, 0.01, "enter")
        assert screen.sounds == [
            ("rest_warning", 5), ("tick", 7), ("tick", 8), ("tick", 9), ("rest_done", 10.01),
        ]

    def test_a_very_late_frame_plays_one_sound_not_three(self, screen, workout):
        rest(screen, workout, 10, 4, 4.5, 0.6, 5, 5, "enter")
        assert screen.sounds == [("tick", 8.5), ("tick", 9.1), ("rest_done", 14.1)]

    def test_pausing_neither_skips_nor_repeats_a_beat(self, screen, workout):
        rest(
            screen, workout, 10,
            7.2, "p", 60, "p", 0.5, "p", 60, "p", 0.4, 1, "p", 5, "p", 1, "enter",
        )
        assert screen.sounds == [
            ("tick", 7.2), ("tick", 128.1), ("tick", 129.1), ("rest_done", 135.1),
        ]

    @pytest.mark.parametrize("seconds, names", [
        (1, ["rest_done"]),
        (2, ["tick", "rest_done"]),
        (3, ["tick", "tick", "rest_done"]),
        (7, ["tick", "tick", "tick", "rest_done"]),
    ])
    def test_short_rests_get_the_beats_that_fit(self, screen, workout, seconds, names):
        rest(screen, workout, seconds, *[0.25] * (4 * seconds + 1), "enter")
        assert [name for name, _ in screen.sounds] == names

    def test_beats_go_on_while_a_set_is_corrected(self, screen, workout):
        session = Session()
        session.record(workout, (0, 0, 0, 0), 10, at=0)
        rest(
            screen, workout, 10, 6, "e", 1, "1", 1, "2", 1, "enter", 1.1, "enter", session=session,
        )
        assert [n for n, _ in screen.sounds] == ["rest_warning", "tick", "tick", "tick", "rest_done"]
        assert results(workout)[0] == (12, False)

    def test_nags_once_per_period(self, screen, workout, no_audio):
        rest(screen, workout, 10, 11, *[1] * 2 * screens.NAG_PERIOD, "enter")
        assert no_audio.spoken == screens.OVERTIME_NAGS[1:3]


class TestCues:
    def test_wait_leads_to_the_next_one(self):
        heard = []
        cues = Cues([(5, lambda: heard.append("b")), (2, lambda: heard.append("a"))])
        assert cues.wait(0.5) == 1.5
        cues.play(2)
        assert (heard, cues.wait(2)) == (["a"], 3)
        cues.play(9)
        cues.play(10)
        assert (heard, cues.wait(10)) == (["a", "b"], float("inf"))


class TestRestScreen:
    def test_shows_what_is_next_and_what_was(self, screen, workout):
        session = Session()
        session.record(workout, (0, 0, 0, 0), 12, at=0)
        rest(screen, workout, 90, 30, lambda: None, "enter", session=session)
        assert "Squat" in screen.text
        assert "Round 2 of 3" in screen.text
        assert "12, beat 10 by 2" in screen.text

    @pytest.mark.parametrize("key, event", [
        ("enter", Event.DONE), ("s", Event.SKIP), ("b", Event.BACK), ("j", Event.JUMP),
    ])
    def test_keys(self, screen, workout, key, event):
        assert rest(screen, workout, 60, 1, key) is event

    def test_the_pause_card_shows_the_clock_that_stands_still(self, screen, workout):
        def look():
            assert "Rest stays at 0:45" in screen.text
        rest(screen, workout, 60, 15.5, "p", 33, look, "enter", lambda: None, "enter")
        assert "Rest stays" not in screen.text


# ---------------------------------------------------------------------------
# Correcting sets
# ---------------------------------------------------------------------------

@pytest.fixture
def halfway(workout):
    """Squat all done, Row and Curl after one round, Plank skipped."""
    session = Session()
    for place, actual in (
        ((0, 0, 0, 0), 10), ((0, 0, 1, 0), 9), ((0, 0, 2, 0), 10),
        ((0, 1, 0, 0), 8), ((0, 1, 0, 1), 12),
    ):
        session.record(workout, place, actual, at=0)
    workout.phases[0].groups[2].skipped = True
    return workout, session


class TestCorrecting:
    def test_the_time_to_go_does_not_jump(self, screen, workout):
        """The rest goes on under the card, so it stays part of the estimate."""
        session, shown = Session(), []
        for i in range(2):
            session.record(workout, (0, 0, i, 0), 10, at=0)

        def look():
            shown.append(screen.text.partition("ETA: ")[2].split()[0])

        rest(
            screen, workout, 600, 1, look, "e", 0.1, look, "e", 0.1, look,
            "esc", 0.1, look, "p", 0.1, look, "p", 0.1, look, "enter", session=session,
        )
        assert len(set(shown)) == 1, shown

    def check_only(self, workout, before, place, actual, failure):
        """Exactly one set differs from `before`, as given."""
        s = screens.set_at(before, place)
        s.actual_reps, s.failure = actual, failure
        assert workout == before

    def test_e_corrects_the_last_set_even_above_its_target(self, screen, halfway):
        workout, session = halfway
        before, fixes = copy.deepcopy(workout), []
        session.on_fix = lambda: fixes.append(results(workout))
        rest(screen, workout, 60, "e", "1", "5", "enter", "enter", session=session)
        self.check_only(workout, before, (0, 1, 0, 1), 15, False)
        assert fixes == [results(workout)]  # called once, after the change

    def test_below_the_target_is_a_failure_and_back_up_is_not(self, screen, halfway):
        workout, session = halfway
        before = copy.deepcopy(workout)
        rest(screen, workout, 60, "e", "9", "enter", "enter", session=session)
        self.check_only(workout, before, (0, 1, 0, 1), 9, True)
        rest(screen, workout, 60, "e", "1", "2", "enter", "enter", session=session)
        self.check_only(workout, before, (0, 1, 0, 1), 12, False)

    @pytest.mark.parametrize("keys", [["esc"], ["5", "esc"], ["enter"], ["e", "esc"],
                                      ["e", "enter", "5", "esc", "esc"]])
    def test_leaving_keeps_everything(self, screen, halfway, keys):
        workout, session = halfway
        before = copy.deepcopy(workout)
        session.on_fix = lambda: pytest.fail("nothing was corrected")
        rest(screen, workout, 60, "e", *keys, "enter", session=session)
        assert workout == before

    def test_e_twice_reaches_any_set(self, screen, halfway):
        workout, session = halfway
        before = copy.deepcopy(workout)
        rest(
            screen, workout, 60, "e", "e", "up", "up", "up", "enter", "1", "1", "enter", "enter",
            session=session,
        )
        self.check_only(workout, before, (0, 0, 1, 0), 11, False)

    def test_a_beat_can_be_corrected_from_the_setup_screen(self, screen, halfway):
        workout, session = halfway
        before = copy.deepcopy(workout)
        ev = screen.run(
            screens.transition_screen, workout, 0, 2, workout.phases[0].groups[2],
            steps=["e", "1", "4", "enter", "enter"], session=session,
        )
        assert ev is Event.DONE
        self.check_only(workout, before, (0, 1, 0, 1), 14, False)

    @pytest.mark.parametrize("keys", [["e"], ["e", "e"]], ids=["fix", "menu"])
    def test_the_rest_clock_stays_in_sight(self, screen, halfway, keys):
        workout, session = halfway

        def shows(clock):
            def look():
                assert clock in screen.text
            return look

        rest(
            screen, workout, 60, 18, *keys, 0.5, shows("Rest 0:42 left"), 40, shows("0:02 left"),
            5.5, shows("Rest over +0:04"), *["esc"] * len(keys), "enter", session=session,
        )

    @pytest.mark.parametrize("keys", [["e"], ["e", "e"]], ids=["fix", "menu"])
    def test_there_is_no_rest_clock_elsewhere(self, screen, halfway, keys):
        workout, session = halfway

        def look():
            assert "Edit a set" in screen.text or "Fix" in screen.text
            assert "Rest " not in screen.text

        screen.run(
            screens.transition_screen, workout, 0, 2, workout.phases[0].groups[2], session=session,
            steps=[*keys, 0.1, look, *["esc"] * len(keys), "enter"],
        )

    def test_after_a_resume_the_last_recorded_set_is_meant(self, halfway):
        workout, _ = halfway
        assert Session().fixable(workout) == (0, 1, 0, 1)

    def test_a_cleared_set_is_not_offered(self, halfway):
        workout, session = halfway
        for ex in workout.phases[0].groups[1].exercises:
            ex.sets[0].actual_reps = None
        assert session.fixable(workout) == (0, 0, 2, 0)

    def test_nothing_recorded_nothing_to_correct(self, screen, workout):
        rest(screen, workout, 60, "e", lambda: None, "enter")
        assert "fix last" not in screen.text
        assert Session().fixable(workout) is None
        assert screen.run(screens.edit_set_screen, workout, steps=[]) is None

    def test_edit_set_screen_says_which_set_it_changed(self, screen, halfway):
        workout, session = halfway
        options = {"session": session, "start": (0, 0, 1, 0)}
        fixed = screen.run(
            screens.edit_set_screen, workout, steps=["enter", "8", "enter"], **options,
        )
        assert fixed == (0, 0, 1, 0)
        assert screen.run(screens.edit_set_screen, workout, steps=["esc"], **options) is None


# ---------------------------------------------------------------------------
# Setup, jump, context
# ---------------------------------------------------------------------------

class TestSetupScreen:
    def open(self, screen, workout, *steps, **options):
        group = workout.phases[0].groups[0]
        return screen.run(
            screens.transition_screen, workout, 0, 0, group, steps=steps, **options,
        )

    def test_d_means_done_already(self, screen, workout):
        assert self.open(screen, workout, "d") is Event.DID_IT
        assert results(workout)[0] == (None, False)  # recording is up to the caller

    def test_a_finished_group_has_no_d(self, screen, workout):
        assert self.open(screen, workout, "d", "r", completed=True) is Event.REDO

    def test_record_group_fills_in_only_what_is_missing(self, workout):
        session = Session()
        session.record(workout, (0, 1, 0, 0), 5, at=0)
        session.record_group(workout, 0, 1, at=7)
        assert results(workout)[3:7] == [(5, True), (8, False), (12, False), (12, False)]
        assert (session.latest, session.landed_at) == ((0, 1, 1, 1), 7)
        assert all(r == (None, False) for r in results(workout)[:3] + results(workout)[7:])


class TestSessionTime:
    def test_counts_screens_without_pauses(self, screen, workout):
        session = Session()
        rest(screen, workout, 60, 20, "p", 500, "p", 10, "enter", session=session)
        assert session.active == pytest.approx(30)

    def test_a_forgotten_screen_counts_only_so_far(self, screen, workout):
        session = Session()
        rest(screen, workout, 60, 7200, "enter", session=session)
        assert session.active == screens.LONGEST_SCREEN

    def test_correcting_a_set_is_not_counted_twice(self, screen, halfway):
        workout, session = halfway
        rest(screen, workout, 60, 5, "e", 5, "esc", 5, "enter", session=session)
        assert session.active == pytest.approx(15)


class TestEverySize:
    @pytest.mark.parametrize("size", [(80, 24), (100, 40), (200, 60), (50, 20), (30, 8), (12, 3), (1, 1)])
    def test_no_screen_crashes_or_overflows(self, size, halfway):
        workout, session = halfway
        screen = ScreenHarness(*size)

        def fits():
            assert len(screen.text.rstrip("\n").split("\n")) <= size[1]

        squat = workout.phases[0].groups[0]
        rest(screen, workout, 60, 1, fits, "p", fits, "p", "e", fits, "esc", 70, fits, "enter",
             session=session)
        for completed in (True, False):
            screen.run(screens.transition_screen, workout, 0, 0, squat, completed=completed,
                       session=session, steps=[fits, "enter"])
        screen.run(screens.jump_menu_screen, workout, 0, 0, session=session, steps=[fits, "esc"])
        screen.run(screens.edit_set_screen, workout, session=session, steps=[fits, "esc"])
        screen.run(screens.context_screen, workout, "Walk", "A long note. " * 20,
                   session=session, steps=[fits, "enter"])
        for place in ((0, 1, 1, 1), (0, 2, 0, 0)):
            screen.run(screens.play_set, workout, *place, session=session, steps=[
                fits, 3, fits, "f", fits, "9", "9", fits, "enter",
            ])


# ---------------------------------------------------------------------------
# The loop, on a real terminal
# ---------------------------------------------------------------------------

@pytest.fixture
def keyboard(monkeypatch):
    """A pseudo-terminal as stdin; returns the function that types on it."""
    master, slave = pty.openpty()
    with os.fdopen(slave, "r") as stdin:
        monkeypatch.setattr(sys, "stdin", stdin)
        monkeypatch.setattr(term, "_at_eof", False)
        monkeypatch.setattr(term, "_last_press", ("", 0.0))
        yield lambda keys: os.write(master, keys)
        term.restore_terminal()
        os.close(master)


class TestRunScreen:
    def test_a_key_ends_the_wait_at_once(self, keyboard):
        frames = []
        timer = threading.Timer(0.02, keyboard, [b"\n"])
        began = time.monotonic()
        with term.cbreak():
            timer.start()
            ev = screens.run_screen(
                None, lambda: frames.append(1), {"enter": Event.DONE}, frame=5,
            )
        assert ev is Event.DONE
        assert time.monotonic() - began < 2
        assert len(frames) == 2  # one before the key, one to read it

    def test_a_held_key_does_not_run_through_screens(self, keyboard):
        frames = []

        def tick():
            return Event.SKIP if len(frames) > 8 else None

        with term.cbreak():
            keyboard(b"\n\n\n\n")
            run = {"keymap": {"enter": Event.DONE}, "tick": tick, "frame": 0.001}
            first = screens.run_screen(None, lambda: None, **run)
            second = screens.run_screen(None, lambda: frames.append(1), **run)
        assert (first, second) == (Event.DONE, Event.SKIP)

    def test_an_equal_frame_is_not_painted_again(self, workout):
        out = StringIO()
        console = Console(file=out, force_terminal=True, width=80, height=24)
        sizes = []
        with screens.full_screen(console) as live:
            stage = screens._Stage(live, workout, 0, 0, 30, None, lambda: 5.0, None, None)
            for _ in range(3):
                stage.draw(screens.build_context_panel("Walk", ""), screens.Mood.READY)
                sizes.append(len(out.getvalue()))
        assert sizes[0] == sizes[1] == sizes[2]

    @pytest.mark.parametrize("ending", [None, KeyboardInterrupt, term.WorkoutPaused, ZeroDivisionError])
    def test_full_screen_always_puts_the_terminal_back(self, keyboard, ending):
        before = termios.tcgetattr(sys.stdin.fileno())
        out = StringIO()
        try:
            with screens.full_screen(Console(file=out, force_terminal=True)):
                assert termios.tcgetattr(sys.stdin.fileno()) != before
                if ending:
                    raise ending
        except (KeyboardInterrupt, term.WorkoutPaused, ZeroDivisionError) as e:
            assert type(e) is ending
        assert termios.tcgetattr(sys.stdin.fileno()) == before
        assert out.getvalue().rindex("\x1b[?1049l") > out.getvalue().rindex("\x1b[?1049h")
        assert "\x1b[?25h" in out.getvalue()  # the cursor

    def test_a_kill_unwinds_instead_of_ending_the_process(self, keyboard, fatal_signals):
        out = StringIO()
        with (
            pytest.raises(SystemExit) as exit_info,
            screens.full_screen(Console(file=out, force_terminal=True)),
        ):
            signal.raise_signal(signal.SIGTERM)
        assert exit_info.value.code == 128 + signal.SIGTERM
        assert "\x1b[?1049l" in out.getvalue()

    def test_mute_silences_a_line_in_flight(self, screen, workout, monkeypatch):
        cut = []
        monkeypatch.setattr(screens, "terminate_say", lambda: cut.append("voice"))
        monkeypatch.setattr(screens, "stop_sounds", lambda: cut.append("chimes"))
        rest(screen, workout, 60, "m", "enter")
        assert cut == ["voice", "chimes"]
        assert screens.audio_settings.muted
