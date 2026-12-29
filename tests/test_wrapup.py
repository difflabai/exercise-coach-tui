"""How a session ends: what is saved, when, and what is posted.

`play_cassette` runs whole sessions here, on a fake clock with scripted keys.
Posting goes to a recorder instead of a server.
"""

import contextlib
from datetime import datetime

import pytest
from conftest import LEAVE, FakeClock, ScriptedKeys

from exercise_coach import finish, history, player, state, wrapup
from exercise_coach import settings as user_settings
from exercise_coach.cassette import all_groups, parse_input
from exercise_coach.history import content_hash, read_records
from exercise_coach.mattermost import MattermostConfig, PostResult
from exercise_coach.player import play_cassette
from exercise_coach.screens import Session
from exercise_coach.wrapup import LastWorkout, Wrapup, load_last, posts_by_itself, save_last

TEXT = "Bench Press 1x8 | 100 lbs | main\nPlank Row 1x10 | 20 lbs | main\n"
BENCH = "Bench Press               1×8 | 100 lbs"
ROW = "Plank Row                 1×10 | 20 lbs"


def workout(text=TEXT):
    return parse_input(text, 30)[0]


def record_all(cassette, reps=None):
    for _, _, group in all_groups(cassette):
        for ex in group.exercises:
            for s in ex.sets:
                s.actual_reps = s.reps if reps is None else reps


def log_text():
    return state.LOG_FILE.read_text(encoding="utf-8") if state.LOG_FILE.exists() else ""


def actuals(record):
    return [s["actual"] for g in record["groups"] for ex in g["exercises"] for s in ex["sets"]]


# ---------------------------------------------------------------------------
# Wrapup
# ---------------------------------------------------------------------------

def wrap(cassette, **changes):
    facts = {"seconds": 600, "active": 540, "paces": {}, "cassette_hash": "abc"}
    return Wrapup(cassette, **{**facts, **changes}, now=lambda: datetime(2026, 7, 12, 18, 30))


class TestWrapup:
    def test_leaves_one_of_each(self):
        cassette = workout()
        record_all(cassette)
        done = wrap(cassette)
        done.save()
        assert done.saved
        assert [r["duration_seconds"] for r in read_records()] == [600]
        assert log_text().count("--- Workout") == 1
        assert load_last().text == f"{BENCH}\n{ROW}"

    def test_a_correction_rewrites_all_three(self):
        cassette = workout()
        record_all(cassette)
        done = wrap(cassette)
        done.save()
        cassette.phases[0].groups[0].exercises[0].sets[0].actual_reps = 11
        done.save()
        done.save()
        assert [actuals(r) for r in read_records()] == [[11, 10]]
        assert log_text().count("--- ") == 1
        assert "hit 11 on set 1" in log_text()
        assert "hit 11 on set 1" in load_last().text

    def test_other_entries_are_left_alone(self):
        first, second = workout(), workout("Squat 1x5 | 200 lbs | main\n")
        record_all(first)
        record_all(second)
        wrap(first).save()
        done = wrap(second)
        done.save()
        second.phases[0].groups[0].exercises[0].sets[0].actual_reps = 7
        done.save()
        assert [actuals(r) for r in read_records()] == [[8, 10], [7]]
        assert log_text().count("--- ") == 2
        assert BENCH in log_text()

    def test_a_log_that_cannot_be_written_does_not_cost_the_history(self, monkeypatch):
        def full(*_args):
            raise OSError(28, "No space left on device")
        monkeypatch.setattr(wrapup, "save_log", full)
        cassette = workout()
        record_all(cassette)
        done = wrap(cassette)
        done.save()
        assert not done.saved
        assert len(read_records()) == 1
        monkeypatch.undo()

    def test_a_correction_that_was_cut_off_is_finished_later(self):
        """`again` finds the entry of the workout as it was before."""
        cassette = workout()
        record_all(cassette)
        first = wrap(cassette)
        first.save()
        first.posted(finish.PostStatus("posted", "#training", 0, ""))
        cassette.phases[0].groups[0].exercises[0].sets[0].actual_reps = 11
        for _ in range(2):
            again = wrap(cassette, again=True)
            again.save()
            assert again.saved
            assert [actuals(r) for r in read_records()] == [[11, 10]]
            assert log_text().count("--- ") == 1
            assert "hit 11 on set 1" in log_text()
            assert "hit 11 on set 1" in load_last().text
            assert load_last().post == "changed"  # the channel has the old one

    def test_saving_an_old_one_late_leaves_the_newest_to_share(self):
        cassette = workout()
        record_all(cassette)
        newest = LastWorkout("Leg day", "2026-07-13T18:30:00", "Squat", "id")
        save_last(newest)
        wrap(cassette, again=True).save()
        assert len(read_records()) == 1
        assert load_last() == newest

    def test_a_skipped_through_workout_is_still_to_be_done(self):
        done = wrap(workout())
        done.save()
        assert done.saved
        assert history.completed_hashes() == set()
        assert load_last() is None  # nothing to share, so the one before stays

    def test_what_became_of_the_post_is_remembered(self):
        cassette = workout()
        record_all(cassette)
        done = wrap(cassette)
        done.save()
        done.posted(finish.PostStatus("posted", "#training", 0, ""))
        assert load_last().post == "posted"

    def test_a_damaged_file_is_no_last_workout(self):
        save_last(LastWorkout("Leg day", "2026-07-12T18:30:00", "Squat", "id"))
        assert load_last().title == "Leg day"
        for damaged in ("", "[]", '{"title": 1}', '{"title": "x", "extra": "y"}'):
            wrapup.last_workout_file().write_text(damaged)
            assert load_last() is None


@pytest.mark.parametrize(("done", "worth_it"), [(0, False), (1, False), (2, True), (4, True)])
def test_a_workout_mostly_skipped_is_not_posted_by_itself(done, worth_it):
    cassette = workout("".join(f"Lift {n} 1x5 | main\n" for n in "ABCD"))
    for _, _, group in list(all_groups(cassette))[:done]:
        group.exercises[0].sets[0].actual_reps = 5
    assert posts_by_itself(cassette) is worth_it


# ---------------------------------------------------------------------------
# Whole sessions
# ---------------------------------------------------------------------------

CONFIG = MattermostConfig(
    url="https://chat.example.com", team="team", channel="training", channel_id="abc",
    auto_post=True, countdown_seconds=8,
)
WAIT = [""] * 80  # 20 seconds without a key


@pytest.fixture
def posts(monkeypatch):
    """Mattermost is set up. Returns the texts sent; `posts.answer` is what
    the server says."""
    class Posts(list):
        answer = PostResult(ok=True)

    sent = Posts()

    def post(_config, text, *, post_id):
        sent.append(text)
        return sent.answer

    monkeypatch.setattr(player, "load_config", lambda: CONFIG)
    monkeypatch.setattr(finish, "post", post)
    return sent


def play(*keys, cassette=None, session=None):
    clock = FakeClock()
    play_cassette(
        cassette or workout(), now=clock.now, read_key=ScriptedKeys(keys), sleep=clock.sleep,
        session=session,
    )


TRAIN = ["enter"] * 4  # setup and set, twice


class TestFinish:
    def test_everything_is_saved_before_the_finish_screen_opens(self, monkeypatch):
        seen = []

        def look(*_args, **_kwargs):
            seen.append((len(read_records()), log_text().count("---"), load_last().text,
                         state.STATE_FILE.exists()))
            return finish.PostStatus()

        monkeypatch.setattr(player, "finish_screen", look)
        play(*TRAIN)
        assert seen == [(1, 2, f"{BENCH}\n{ROW}", False)]

    def test_the_text_is_copied_without_asking(self, clipboard):
        play(*TRAIN, *LEAVE)
        assert clipboard == [f"```\n{BENCH}\n{ROW}\n```"]

    def test_unless_the_config_says_no(self, clipboard, tmp_path):
        config = user_settings.config_file()
        config.parent.mkdir(parents=True, exist_ok=True)
        config.write_text("auto_copy = false\n")
        play(*TRAIN, *LEAVE)
        assert clipboard == []

    def test_a_workout_of_skips_leaves_the_clipboard_alone(self, clipboard):
        play("s", "s", *LEAVE)
        assert clipboard == []

    def test_an_edit_reaches_the_log_the_history_and_the_clipboard(self, clipboard, capsys):
        play(*TRAIN, "", "e", "enter", "1", "2", "enter", *LEAVE)
        fixed = f"{BENCH}\nPlank Row                 1×10 - hit 12 on set 1 | 20 lbs"
        assert [actuals(r) for r in read_records()] == [[8, 12]]
        assert fixed in log_text()
        assert log_text().count("--- Workout") == 1
        assert load_last().text == fixed
        assert clipboard[-1] == f"```\n{fixed}\n```"
        assert fixed in capsys.readouterr().out
        assert not state.STATE_FILE.exists()  # an edit must not bring back a resume offer

    def test_ctrl_c_there_still_ends_a_finished_workout(self, capsys):
        cassette, session, presses = workout(), Session(), ScriptedKeys([*TRAIN, "", ""])
        clock = FakeClock()

        def read_key():
            if not presses.queue:
                raise KeyboardInterrupt
            return presses()

        play_cassette(
            cassette, now=clock.now, read_key=read_key, sleep=clock.sleep, session=session)
        assert (session.finished, session.quit) == (True, True)
        assert "Workout complete!" in capsys.readouterr().out
        assert [r["partial"] for r in read_records()] == [False]

    @pytest.mark.parametrize("error", [KeyboardInterrupt, lambda: SystemExit(129)])
    def test_the_end_of_the_app_right_after_the_last_set(self, monkeypatch, error):
        """Between the last set and the finish screen, while the chime is
        prepared, say: the workout is done and must be saved as such."""
        real, calls = player.play_sound, []

        def play_sound(sound):
            calls.append(sound)
            if len(calls) == 2:
                raise error()
            real(sound)

        monkeypatch.setattr(player, "play_sound", play_sound)
        session = Session()
        with contextlib.suppress(SystemExit):
            play(*TRAIN, session=session)
        assert [r["partial"] for r in read_records()] == [False]
        assert log_text().count("--- Workout") == 1
        assert session.finished
        assert not state.STATE_FILE.exists()

    def test_a_correction_while_the_disk_is_full_is_kept_too(self, monkeypatch):
        def full(*_args):
            raise OSError(28, "No space left on device")
        monkeypatch.setattr(wrapup, "save_log", full)
        play(*TRAIN, "", "e", "enter", "7", "enter", *LEAVE)
        saved = workout()
        state.apply_state(saved, state.load_state_data())
        assert 7 in [
            s.actual_reps for phase in saved.phases for group in phase.groups
            for ex in group.exercises for s in ex.sets
        ]

    @pytest.mark.parametrize(("step", "killed"), [
        ("replace_record", True), ("replace_log", True), ("save_last", True),
        ("replace_record", False), ("replace_log", False),
    ])
    def test_the_next_start_finishes_a_correction(self, monkeypatch, step, killed):
        """Killed, or the disk was full, half way through rewriting."""
        real = getattr(wrapup, step)

        def broken(*args):
            if step == "save_last" and "hit" not in args[0].text:
                return real(*args)  # that is not the correction yet
            if killed:
                raise SystemExit(129)
            if step == "replace_record":
                return False
            raise OSError(28, "No space left on device")

        with monkeypatch.context() as patch, contextlib.suppress(SystemExit):
            patch.setattr(wrapup, step, broken)
            play(*TRAIN, "", "e", "enter", "1", "2", "enter", *LEAVE)
        saved = state.load_state_data()
        assert saved is not None
        cassette = workout()
        state.apply_state(cassette, saved)
        late = wrapup.save_finished(
            cassette, seconds=60, active=60, ended=saved["timestamp"],
            cassette_hash=content_hash(TEXT),
        )
        assert late.saved
        assert [actuals(r) for r in read_records()] == [[8, 12]]
        assert log_text().count("--- Workout") == 1
        assert "hit 12 on set 1" in log_text()
        assert "hit 12 on set 1" in load_last().text

    def test_a_full_disk_is_said_and_keeps_the_progress(self, monkeypatch, capsys):
        def full(*_args):
            raise OSError(28, "No space left on device")
        monkeypatch.setattr(wrapup, "save_log", full)
        play(*TRAIN, *LEAVE)
        assert "could not be saved" in capsys.readouterr().out
        assert state.STATE_FILE.exists()

    def test_idle_time_is_not_training_time(self):
        """A set screen left open for two hours is not two hours of training."""
        clock = FakeClock()
        steps = iter(["enter", lambda: clock.advance(7200), "enter", "enter", "enter", *LEAVE])

        def read_key():
            step = next(steps)
            return step if isinstance(step, str) else step() or ""

        play_cassette(workout(), now=clock.now, read_key=read_key, sleep=clock.sleep)
        [record] = read_records()
        assert record["duration_seconds"] >= 7200
        assert record["active_seconds"] <= 1200

    def test_the_record_names_the_workout_it_is_about(self):
        play(*TRAIN, *LEAVE)
        assert history.completed_hashes() == {content_hash(TEXT)}


class TestPosting:
    def test_posts_by_itself_after_the_countdown(self, posts, capsys):
        play(*TRAIN, *WAIT, "enter")
        assert posts == [f"```\n{BENCH}\n{ROW}\n```"]
        assert load_last().post == "posted"
        assert "Posted to #training." in capsys.readouterr().out

    def test_enter_does_not_drop_the_post(self, posts):
        play(*TRAIN, *LEAVE)
        assert len(posts) == 1

    def test_x_stops_it(self, posts, capsys):
        play(*TRAIN, "", "x", *WAIT, "enter")
        assert posts == []
        assert load_last().post == "stopped"
        assert "coach --share posts it" in capsys.readouterr().out

    def test_a_skipped_through_workout_waits_for_t(self, posts):
        play("s", "s", *WAIT, "enter")
        assert posts == []

    def test_and_does_not_send_anyone_to_share_the_one_before(self, posts, capsys):
        save_last(LastWorkout("Old day", "2026-07-01T18:30:00", "Squat", "id", "stopped"))
        play("s", "s", *WAIT, "enter")
        out = capsys.readouterr().out
        assert "Not posted." in out
        assert "--share" not in out

    def test_without_auto_post_t_posts(self, posts, monkeypatch):
        manual = MattermostConfig(
            url="https://chat.example.com", team="team", channel="training", channel_id="abc",
            auto_post=False, countdown_seconds=8,
        )
        monkeypatch.setattr(player, "load_config", lambda: manual)
        play(*TRAIN, *WAIT, "enter")
        assert posts == []
        play(*TRAIN, "", "t", *LEAVE)
        assert len(posts) == 1

    def test_a_stopped_workout_is_not_posted(self, posts):
        presses = ScriptedKeys(TRAIN[:3])
        clock = FakeClock()

        def read_key():
            if not presses.queue:
                raise KeyboardInterrupt
            return presses()

        with pytest.raises(KeyboardInterrupt):
            play_cassette(workout(), now=clock.now, read_key=read_key, sleep=clock.sleep)
        assert posts == []
        assert [r["partial"] for r in read_records()] == [True]

    def test_a_finished_one_opened_again_is_not_posted_again(self, posts):
        cassette = workout()
        record_all(cassette)
        play(cassette=cassette)
        assert posts == []

    def test_a_failure_is_said_and_kept_for_later(self, posts, clipboard, capsys, monkeypatch):
        kept = []
        monkeypatch.setattr(finish, "queue_failed", lambda text, _id, _day: kept.append(text) or True)
        posts.answer = PostResult(ok=False, error="No answer from chat.example.com")
        play(*TRAIN, *WAIT, "enter")
        assert kept == posts == clipboard[-1:]
        assert load_last().post == "failed"
        # The console wraps at 80 columns.
        out = " ".join(capsys.readouterr().out.split())
        assert "Not posted: No answer from chat.example.com" in out
        assert "coach --sync" in out
