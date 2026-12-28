"""CLI tests: the try_resume safety gate and main()'s resume-source fallback chain.

All headless and hermetic: ``input()`` is monkeypatched (never a TTY),
``cli.play_cassette`` is replaced with a recorder (nothing ever plays), and
every state/log file lands in tmp_path via conftest's autouse fixtures.
"""

import contextlib
import json
import threading
import time
import types
from dataclasses import replace
from datetime import date, datetime, timedelta

import pytest
from conftest import FakeClock

from exercise_coach import cli, history, mattermost, tts
from exercise_coach import state as state_mod
from exercise_coach.cassette import all_groups, parse_input
from exercise_coach.events import Event
from exercise_coach.player import clear_group_progress
from exercise_coach.term import WorkoutPaused
from exercise_coach.ui import workout_title
from exercise_coach.watch import Arrival
from exercise_coach.wrapup import LastWorkout, load_last, save_last

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def cassette_from(raw):
    """Parse a raw cassette dict exactly the way main() does."""
    c, _ = parse_input(json.dumps(raw), 75)
    return c


def write_cassette(tmp_path, raw, name="workout.json"):
    p = tmp_path / name
    p.write_text(json.dumps(raw))
    return p


def save_progress_state(raw, path=None, *, done_sets=1):
    """Save a state file with the first `done_sets` sets of group 1 complete."""
    text = path.read_text() if path is not None else json.dumps(raw)
    c, _ = parse_input(text, 75)
    for s in c.phases[0].groups[0].exercises[0].sets[:done_sets]:
        s.actual_reps = s.reps
    position = {"phase_idx": 0, "group_idx": 0, "round_idx": done_sets}
    state_mod.save_state(c, position, str(path) if path is not None else None)
    return position


def forbid_input(monkeypatch):
    def boom():
        raise AssertionError("input() must not be called on this path")
    monkeypatch.setattr("builtins.input", boom)


@pytest.fixture
def played(monkeypatch):
    """Replace cli.play_cassette with a recorder of (cassette, cassette_path)."""
    calls = []

    def _record(cassette, cassette_path=None, **_kwargs):
        calls.append((cassette, cassette_path))

    monkeypatch.setattr(cli, "play_cassette", _record)
    return calls


def run_main(monkeypatch, *argv):
    monkeypatch.setattr("sys.argv", ["coach", *argv])
    cli.main()


def first_sets(cassette):
    return [s.actual_reps for s in cassette.phases[0].groups[0].exercises[0].sets]


# ---------------------------------------------------------------------------
# try_resume: the safety gate
# ---------------------------------------------------------------------------


class TestTryResume:
    def test_no_saved_state_returns_none(self, straight_cassette, monkeypatch):
        forbid_input(monkeypatch)
        assert cli.try_resume(cassette_from(straight_cassette()), None) is None

    def test_cassette_hash_mismatch_clears_state(
        self, straight_cassette, tmp_path, monkeypatch, capsys
    ):
        """Progress from one cassette must never be stamped onto another."""
        forbid_input(monkeypatch)
        raw = straight_cassette()
        path = write_cassette(tmp_path, raw)
        save_progress_state(raw, path)
        # The file on disk changes -> saved hash no longer matches.
        path.write_text(json.dumps(straight_cassette(reps=12)))
        fresh = cassette_from(straight_cassette(reps=12))

        assert cli.try_resume(fresh, str(path)) is None

        assert not state_mod.STATE_FILE.exists()  # stale state destroyed
        assert "doesn't match" in capsys.readouterr().err
        assert first_sets(fresh) == [None, None, None]  # nothing applied

    def test_completed_workout_state_is_auto_cleared(
        self, straight_cassette, tmp_path, monkeypatch
    ):
        """A finished workout must not resume (and re-log) forever."""
        forbid_input(monkeypatch)
        raw = straight_cassette()
        path = write_cassette(tmp_path, raw)
        save_progress_state(raw, path, done_sets=3)  # all 3 sets done

        assert cli.try_resume(cassette_from(raw), str(path)) is None
        assert not state_mod.STATE_FILE.exists()

    def test_auto_resume_applies_state_without_prompting(
        self, straight_cassette, tmp_path, monkeypatch
    ):
        forbid_input(monkeypatch)
        raw = straight_cassette()
        path = write_cassette(tmp_path, raw)
        position = save_progress_state(raw, path)
        fresh = cassette_from(raw)

        assert cli.try_resume(fresh, str(path), auto=True) == position

        assert first_sets(fresh) == [10, None, None]
        assert state_mod.STATE_FILE.exists()  # resuming keeps the state file

    def test_stale_state_warns_with_age(self, straight_cassette, monkeypatch, capsys):
        forbid_input(monkeypatch)
        raw = straight_cassette()
        save_progress_state(raw)
        data = json.loads(state_mod.STATE_FILE.read_text())
        data["timestamp"] = time.time() - 5 * 3600  # older than STALE_HOURS
        state_mod.STATE_FILE.write_text(json.dumps(data))

        assert cli.try_resume(cassette_from(raw), None, auto=True) is not None

        err = capsys.readouterr().err
        assert "hours ago" in err
        assert "Saved progress found: 1/3" in err

    @pytest.mark.parametrize("answer", ["y", "Y", "yes", ""])
    def test_interactive_yes_resumes(self, straight_cassette, monkeypatch, answer):
        raw = straight_cassette()
        position = save_progress_state(raw)
        fresh = cassette_from(raw)
        monkeypatch.setattr("builtins.input", lambda: answer)

        assert cli.try_resume(fresh, None) == position
        assert first_sets(fresh) == [10, None, None]

    def test_interactive_no_clears_state(self, straight_cassette, monkeypatch):
        raw = straight_cassette()
        save_progress_state(raw)
        fresh = cassette_from(raw)
        monkeypatch.setattr("builtins.input", lambda: "n")

        assert cli.try_resume(fresh, None) is None

        assert not state_mod.STATE_FILE.exists()
        assert first_sets(fresh) == [None, None, None]

    def test_interactive_eof_defaults_to_resume(self, straight_cassette, monkeypatch):
        """Piped stdin (EOF at the prompt) must resume, not crash or clear."""
        raw = straight_cassette()
        position = save_progress_state(raw)

        def eof():
            raise EOFError

        monkeypatch.setattr("builtins.input", eof)
        assert cli.try_resume(cassette_from(raw), None) == position

    @pytest.mark.parametrize("skipped", [False, True])
    def test_only_progress_is_worth_a_question(
        self, straight_cassette, monkeypatch, skipped
    ):
        """The terminal was closed on the first screen: today's workout must
        not have to wait behind yesterday's."""
        raw = straight_cassette()
        raw["phases"][0]["groups"] *= 2
        cassette = cassette_from(raw)
        cassette.phases[0].groups[0].skipped = skipped
        state_mod.save_state(cassette, {"phase_idx": 0})
        asked = []
        monkeypatch.setattr("builtins.input", lambda: asked.append(1) or "n")
        assert cli.try_resume(cassette_from(raw), None) is None
        assert (bool(asked), state_mod.STATE_FILE.exists()) == (skipped, False)

    def test_interactive_ctrl_c_aborts_with_130(self, straight_cassette, monkeypatch):
        raw = straight_cassette()
        save_progress_state(raw)

        def interrupt():
            raise KeyboardInterrupt

        monkeypatch.setattr("builtins.input", interrupt)
        with pytest.raises(SystemExit) as exc:
            cli.try_resume(cassette_from(raw), None)
        assert exc.value.code == 130
        assert state_mod.STATE_FILE.exists()  # aborting must not destroy progress


# ---------------------------------------------------------------------------
# main() --resume: cassette source fallback chain
# ---------------------------------------------------------------------------


class TestMainResume:
    def test_no_saved_state_exits_1(self, played, monkeypatch, capsys):
        forbid_input(monkeypatch)
        with pytest.raises(SystemExit) as exc:
            run_main(monkeypatch, "--resume")
        assert exc.value.code == 1
        assert "No saved state to resume" in capsys.readouterr().err
        assert played == []

    def test_file_arg_wins_over_saved_path(
        self, straight_cassette, played, tmp_path, monkeypatch
    ):
        forbid_input(monkeypatch)
        raw = straight_cassette(title="File Arg Wins")
        file_a = write_cassette(tmp_path, raw, "a.json")
        save_progress_state(raw, file_a)
        file_b = write_cassette(tmp_path, raw, "b.json")  # same content, new path

        run_main(monkeypatch, "--resume", str(file_b))

        (cassette, path), = played
        assert path == str(file_b)  # the explicit arg, not the saved path
        assert first_sets(cassette) == [10, None, None]  # progress applied

    def test_saved_path_used_when_no_file_arg(
        self, straight_cassette, played, tmp_path, monkeypatch
    ):
        forbid_input(monkeypatch)
        raw = straight_cassette(title="Saved Path")
        file = write_cassette(tmp_path, raw)
        save_progress_state(raw, file)

        run_main(monkeypatch, "--resume")

        (cassette, path), = played
        assert path == str(file.resolve())
        assert cassette.meta["title"] == "Saved Path"
        assert first_sets(cassette) == [10, None, None]

    def test_embedded_source_used_when_no_path_saved(
        self, straight_cassette, played, monkeypatch
    ):
        forbid_input(monkeypatch)
        raw = straight_cassette(title="From Source")
        save_progress_state(raw)  # no path: only the embedded snapshot

        run_main(monkeypatch, "--resume")

        (cassette, path), = played
        assert path is None
        assert cassette.meta["title"] == "From Source"
        assert first_sets(cassette) == [10, None, None]

    def test_embedded_source_used_when_saved_path_is_gone(
        self, straight_cassette, played, tmp_path, monkeypatch
    ):
        forbid_input(monkeypatch)
        raw = straight_cassette(title="Snapshot Fallback")
        file = write_cassette(tmp_path, raw)
        save_progress_state(raw, file)
        file.unlink()  # stale path on disk -> embedded snapshot must win

        run_main(monkeypatch, "--resume")

        (cassette, path), = played
        assert path is None
        assert cassette.meta["title"] == "Snapshot Fallback"
        assert first_sets(cassette) == [10, None, None]

    def test_no_cassette_anywhere_exits_1(self, played, monkeypatch, capsys):
        forbid_input(monkeypatch)
        state_mod.DATA_DIR.mkdir(parents=True)
        state_mod.STATE_FILE.write_text(json.dumps({
            "timestamp": time.time(),
            "cassette_hash": "",
            "cassette_path": "",
            "cassette_source": "",
            "position": {"phase_idx": 0, "group_idx": 0, "round_idx": 0},
            "groups_state": [],
        }))

        with pytest.raises(SystemExit) as exc:
            run_main(monkeypatch, "--resume")
        assert exc.value.code == 1
        assert "No saved cassette to resume" in capsys.readouterr().err
        assert played == []

    def test_completed_state_starts_fresh(
        self, straight_cassette, played, tmp_path, monkeypatch, capsys
    ):
        forbid_input(monkeypatch)
        raw = straight_cassette()
        file = write_cassette(tmp_path, raw)
        save_progress_state(raw, file, done_sets=3)  # workout already finished

        run_main(monkeypatch, "--resume")

        assert "Nothing to resume; starting fresh." in capsys.readouterr().err
        (cassette, path), = played  # still plays, from scratch
        assert path == str(file.resolve())
        assert first_sets(cassette) == [None, None, None]
        assert not state_mod.STATE_FILE.exists()


# ---------------------------------------------------------------------------
# main() without a file: the resume offer
# ---------------------------------------------------------------------------


class TestMainResumeOffer:
    def test_offer_accepted_plays_saved_cassette(
        self, straight_cassette, played, tmp_path, monkeypatch
    ):
        raw = straight_cassette(title="Offered")
        file = write_cassette(tmp_path, raw)
        save_progress_state(raw, file)
        monkeypatch.setattr("builtins.input", lambda: "y")

        run_main(monkeypatch)  # no file argument at all

        (cassette, path), = played
        assert path == str(file.resolve())
        assert cassette.meta["title"] == "Offered"
        assert first_sets(cassette) == [10, None, None]

    def test_offer_accepted_from_embedded_source(
        self, straight_cassette, played, monkeypatch
    ):
        raw = straight_cassette(title="Offered Source")
        save_progress_state(raw)  # pathless state
        monkeypatch.setattr("builtins.input", lambda: "y")

        run_main(monkeypatch)

        (cassette, path), = played
        assert path is None
        assert cassette.meta["title"] == "Offered Source"

    def test_offer_declined_falls_back_to_pasted_input(
        self, straight_cassette, played, tmp_path, monkeypatch
    ):
        raw = straight_cassette(title="Declined")
        file = write_cassette(tmp_path, raw)
        save_progress_state(raw, file)
        # "n" declines the resume, then the pasted-workout prompt gets a
        # legacy text workout terminated by an empty line.
        answers = iter(["n", "Push-ups 2x8 | bodyweight", ""])
        monkeypatch.setattr("builtins.input", lambda: next(answers))

        run_main(monkeypatch)

        (cassette, path), = played
        assert path is None
        assert cassette.meta["title"] == "Workout"  # the text cassette, not "Declined"
        group = cassette.phases[0].groups[0]
        assert group.exercises[0].name == "Push-ups"
        assert group.rounds == 2
        assert group.rest == 75  # text input default
        assert not state_mod.STATE_FILE.exists()  # declining cleared the state


# ---------------------------------------------------------------------------
# main(): the session wall clock survives pause/resume
# ---------------------------------------------------------------------------


class TestSessionElapsedCarryover:
    """A paused/resumed session's history duration must cover the whole
    workout: main() feeds prior active seconds into play_cassette (and the
    state file) instead of letting each (re-)invocation re-clock from zero."""

    @pytest.fixture
    def recorded_plays(self, monkeypatch):
        """Like `played`, but records the prior_elapsed keyword."""
        seen = []

        def _record(cassette, cassette_path=None, *, prior_elapsed=0.0, **_kw):
            seen.append(prior_elapsed)

        monkeypatch.setattr(cli, "play_cassette", _record)
        return seen

    def test_fresh_run_passes_zero_prior_elapsed(
        self, recorded_plays, straight_cassette, tmp_path, monkeypatch
    ):
        forbid_input(monkeypatch)
        path = write_cassette(tmp_path, straight_cassette())
        run_main(monkeypatch, str(path))
        assert recorded_plays == [0.0]

    def test_resume_feeds_saved_session_elapsed_into_play_cassette(
        self, recorded_plays, straight_cassette, tmp_path, monkeypatch, capsys
    ):
        forbid_input(monkeypatch)
        raw = straight_cassette()
        path = write_cassette(tmp_path, raw)
        c = cassette_from(raw)
        c.phases[0].groups[0].exercises[0].sets[0].actual_reps = 10
        state_mod.save_state(
            c, {"phase_idx": 0, "group_idx": 0, "round_idx": 1}, str(path),
            session_elapsed=345.6,
        )

        run_main(monkeypatch, "--resume")

        assert recorded_plays == [345.6]

    def test_offered_resume_accepted_feeds_saved_elapsed(
        self, recorded_plays, straight_cassette, tmp_path, monkeypatch, capsys
    ):
        raw = straight_cassette()
        path = write_cassette(tmp_path, raw)
        c = cassette_from(raw)
        c.phases[0].groups[0].exercises[0].sets[0].actual_reps = 10
        state_mod.save_state(
            c, {"phase_idx": 0, "group_idx": 0, "round_idx": 1}, str(path),
            session_elapsed=61.5,
        )
        monkeypatch.setattr("builtins.input", lambda: "y")

        run_main(monkeypatch)  # no file arg: the interactive resume offer

        assert recorded_plays == [61.5]

    def test_file_arg_resume_accepted_feeds_saved_elapsed(
        self, recorded_plays, straight_cassette, tmp_path, monkeypatch, capsys
    ):
        raw = straight_cassette()
        path = write_cassette(tmp_path, raw)
        c = cassette_from(raw)
        c.phases[0].groups[0].exercises[0].sets[0].actual_reps = 10
        state_mod.save_state(
            c, {"phase_idx": 0, "group_idx": 0, "round_idx": 1}, str(path),
            session_elapsed=42.0,
        )
        monkeypatch.setattr("builtins.input", lambda: "y")

        run_main(monkeypatch, str(path))  # explicit file + accepted prompt

        assert recorded_plays == [42.0]

    def test_ctrl_z_pause_accumulates_active_time_across_reentry(
        self, straight_cassette, tmp_path, monkeypatch, capsys
    ):
        """The pause loop: 60s of work, Ctrl-Z (suspended 300s), fg, finish.
        The re-invocation must get the pre-pause 60s — and only the 60s of
        *active* time, not the suspension — and the state file saved at the
        pause must carry it too."""
        forbid_input(monkeypatch)
        path = write_cassette(tmp_path, straight_cassette())
        clock = FakeClock()
        monkeypatch.setattr(cli, "time", types.SimpleNamespace(time=clock.now))
        # Suspension must not actually stop the test process; model it as
        # 300s of wall time passing while suspended.
        monkeypatch.setattr(
            cli, "os",
            types.SimpleNamespace(kill=lambda *_a: clock.sleep(300), getpid=lambda: 0),
        )
        monkeypatch.setattr(
            cli, "signal",
            types.SimpleNamespace(signal=lambda *_a: None, SIGTSTP=0, SIG_DFL=0),
        )

        seen = []
        saved_at_pause = []

        def _fake_play(cassette, cassette_path=None, *, prior_elapsed=0.0, **_kw):
            seen.append(prior_elapsed)
            if len(seen) == 1:
                clock.sleep(60)  # 60s of active work, then Ctrl-Z
                raise WorkoutPaused()

        monkeypatch.setattr(cli, "play_cassette", _fake_play)
        real_save_state = state_mod.save_state

        def _spy_save_state(*args, **kwargs):
            saved_at_pause.append(kwargs.get("session_elapsed", 0.0))
            real_save_state(*args, **kwargs)

        monkeypatch.setattr(cli, "save_state", _spy_save_state)

        run_main(monkeypatch, str(path))

        assert seen == [0.0, 60.0]
        assert saved_at_pause == [60.0]


# ---------------------------------------------------------------------------
# main(): --rest override rule and input validation
# ---------------------------------------------------------------------------


class TestMainRestOverride:
    def test_json_cassette_keeps_its_own_rest_without_flag(
        self, straight_cassette, played, tmp_path, monkeypatch
    ):
        forbid_input(monkeypatch)
        file = write_cassette(tmp_path, straight_cassette(rest=90))

        run_main(monkeypatch, str(file))

        (cassette, _), = played
        assert cassette.phases[0].groups[0].rest == 90

    def test_explicit_rest_overrides_json(
        self, straight_cassette, played, tmp_path, monkeypatch
    ):
        forbid_input(monkeypatch)
        file = write_cassette(tmp_path, straight_cassette(rest=90))

        run_main(monkeypatch, str(file), "--rest", "20")

        (cassette, _), = played
        assert cassette.phases[0].groups[0].rest == 20

    def test_rest_75_still_overrides_json(
        self, straight_cassette, played, tmp_path, monkeypatch
    ):
        """--rest 75 equals the text default, but as an explicit flag it must
        override the JSON cassette's own rest (the args.rest-is-None sentinel)."""
        forbid_input(monkeypatch)
        file = write_cassette(tmp_path, straight_cassette(rest=90))

        run_main(monkeypatch, str(file), "--rest", "75")

        (cassette, _), = played
        assert cassette.phases[0].groups[0].rest == 75

    def test_text_input_defaults_to_75(self, played, tmp_path, monkeypatch):
        forbid_input(monkeypatch)
        file = tmp_path / "workout.txt"
        file.write_text("Squats 3x10 | 24kg\n")

        run_main(monkeypatch, str(file))

        (cassette, path), = played
        assert path == str(file)
        assert cassette.phases[0].groups[0].rest == 75

    def test_text_input_honors_rest_flag(self, played, tmp_path, monkeypatch):
        forbid_input(monkeypatch)
        file = tmp_path / "workout.txt"
        file.write_text("Squats 3x10 | 24kg\n")

        run_main(monkeypatch, str(file), "--rest", "30")

        (cassette, _), = played
        assert cassette.phases[0].groups[0].rest == 30

    def test_unparseable_input_exits_1(self, played, tmp_path, monkeypatch, capsys):
        forbid_input(monkeypatch)
        file = tmp_path / "junk.txt"
        file.write_text("no sets or reps here\n")

        with pytest.raises(SystemExit) as exc:
            run_main(monkeypatch, str(file))
        assert exc.value.code == 1
        assert "No exercises parsed" in capsys.readouterr().err
        assert played == []


# ---------------------------------------------------------------------------
# Startup wiring: persisted paces are loaded before playback
# ---------------------------------------------------------------------------


class TestStartupLoadsPaces:
    def test_main_loads_persisted_paces_before_playing(
        self, played, straight_cassette, tmp_path, monkeypatch,
    ):
        """The mutation gate: deleting main()'s user_settings.load_paces()
        call must fail a test — otherwise the persisted paces silently never
        reach the live ETA (build_progress_bar reads the module global)."""
        from exercise_coach import settings as user_settings

        user_settings.update_paces({"Squat": 42})
        user_settings.paces = {}  # simulate a fresh process
        forbid_input(monkeypatch)
        path = write_cassette(tmp_path, straight_cassette())

        run_main(monkeypatch, str(path))

        assert user_settings.paces == {"Squat": 42}
        assert len(played) == 1  # the workout actually started


# ---------------------------------------------------------------------------
# Test-process hermeticity: color-forcing env vars are neutralized
# ---------------------------------------------------------------------------


class TestColorEnvNeutralized:
    """conftest deletes FORCE_COLOR & co. before Rich is imported and keeps
    them out per-test — `FORCE_COLOR=3 pytest` once broke try_resume's capsys
    assertions with ANSI escapes. Assert the neutralization directly (a
    subprocess pytest-in-pytest run would be slow)."""

    def test_color_forcing_vars_absent_from_environ(self):
        import os
        for var in ("FORCE_COLOR", "NO_COLOR", "CLICOLOR_FORCE", "COLORTERM"):
            assert var not in os.environ

    def test_rich_console_emits_no_ansi_to_a_plain_file(self):
        from io import StringIO

        from rich.console import Console

        out = StringIO()
        Console(file=out).print("[red]styled[/red]")
        assert "\x1b[" not in out.getvalue()

    def test_try_resume_output_is_plain_text(self, straight_cassette, monkeypatch, capsys):
        """The exact §-hermeticity victim: try_resume's stderr must be
        ANSI-free under capsys no matter the invoking shell's env."""
        forbid_input(monkeypatch)
        raw = straight_cassette()
        save_progress_state(raw)

        cli.try_resume(cassette_from(raw), None, auto=True)

        err = capsys.readouterr().err
        assert "Saved progress found: 1/3" in err
        assert "\x1b[" not in err


# ---------------------------------------------------------------------------
# Resuming finds the workout by its content
# ---------------------------------------------------------------------------


@pytest.fixture
def raw(straight_cassette):
    return straight_cassette()


class TestResumeByContent:
    def test_a_pasted_workout_resumes_when_pasted_again(self, raw, monkeypatch):
        """Before, a paste had no path, so any saved progress was applied to it."""
        save_progress_state(raw)
        assert cli.try_resume(cassette_from(raw), None, auto=True) is not None

    def test_progress_of_another_workout_is_not_applied_to_a_paste(
        self, raw, monkeypatch, capsys
    ):
        save_progress_state(raw)
        other = json.loads(json.dumps(raw))
        other["meta"]["title"] = "Something else"
        assert cli.try_resume(cassette_from(other), None) is None
        assert "doesn't match" in capsys.readouterr().err

    def test_a_file_that_was_overwritten_resumes_from_the_copy_in_the_state(
        self, played, raw, tmp_path, monkeypatch
    ):
        path = write_cassette(tmp_path, raw)
        save_progress_state(raw, path)
        other = json.loads(json.dumps(raw))
        other["meta"]["title"] = "Tomorrow"
        path.write_text(json.dumps(other))
        run_main(monkeypatch, "--resume")
        [(cassette, cassette_path)] = played
        assert (workout_title(cassette), cassette_path) == (raw["meta"]["title"], None)
        assert first_sets(cassette)[0] is not None


# ---------------------------------------------------------------------------
# Today's workout at the prompt
# ---------------------------------------------------------------------------


def answers(monkeypatch, *lines):
    """What the user types, line by line, then the end of input."""
    queue = list(lines)

    def read(*_args):
        if not queue:
            raise EOFError
        return queue.pop(0)

    monkeypatch.setattr("builtins.input", read)


@pytest.fixture
def downloads(tmp_path):
    folder = tmp_path / "home" / "Downloads"
    folder.mkdir(parents=True)
    return folder


def dated(raw, day=None, title="Pull day [A]"):
    copy = json.loads(json.dumps(raw))
    copy["meta"] |= {"date": (day or date.today()).isoformat(), "title": title}
    return copy


class TestPastingAtTheResumeQuestion:
    """The first line of a paste is no answer: it must cost neither the saved
    progress nor the workout that was pasted."""

    @pytest.fixture(autouse=True)
    def no_waiting(self, monkeypatch):
        monkeypatch.setattr(cli, "swallow_enter", lambda _seconds: None)

    @pytest.mark.parametrize("argv", [[], ["--watch"]])
    def test_the_pasted_workout_is_played(self, played, raw, downloads, monkeypatch, argv):
        save_progress_state(raw)
        pasted = json.dumps(dated(raw, title="Pasted"), indent=2)
        answers(monkeypatch, *pasted.splitlines(), "")
        monkeypatch.setattr(cli, "watch_screen", lambda *_a, **_k: Arrival(Event.QUIT))
        monkeypatch.setattr(cli, "full_screen", contextlib.nullcontext)
        run_main(monkeypatch, *argv)
        [(cassette, path)] = played
        assert (workout_title(cassette), path) == ("Pasted", None)
        assert not any(first_sets(cassette))

    def test_so_is_one_in_text(self, played, raw, monkeypatch):
        save_progress_state(raw)
        answers(monkeypatch, "Squat 3x5 | main", "Row 3x8 | main", "")
        run_main(monkeypatch)
        [(cassette, _)] = played
        names = [group.exercises[0].name for _, _, group in all_groups(cassette)]
        assert names == ["Squat", "Row"]

    def test_the_same_workout_again_can_go_on(self, played, raw, monkeypatch):
        save_progress_state(raw)
        answers(monkeypatch, *json.dumps(raw, indent=2).splitlines(), "y")
        run_main(monkeypatch)
        [(cassette, _)] = played
        assert first_sets(cassette)[0] is not None

    def test_one_that_cannot_be_read_costs_nothing(self, played, raw, monkeypatch, capsys):
        save_progress_state(raw)
        before = state_mod.STATE_FILE.read_text()
        answers(monkeypatch, "{", '  "phases": []', "}")
        assert exit_code(monkeypatch) == 1
        assert "No exercises parsed" in capsys.readouterr().err
        assert (played, state_mod.STATE_FILE.read_text()) == ([], before)

    def test_anything_else_is_asked_again(self, played, raw, monkeypatch, capsys):
        save_progress_state(raw)
        answers(monkeypatch, "what?", "Monday", "n", "Squat 3x5 | main", "")
        run_main(monkeypatch)
        assert capsys.readouterr().err.count("Resume? (Y/n)") == 3
        assert len(played) == 1


class TestTodaysWorkout:
    def test_enter_plays_it(self, played, raw, downloads, monkeypatch, capsys):
        path = write_cassette(downloads, dated(raw))
        answers(monkeypatch, "")
        run_main(monkeypatch)
        [(cassette, cassette_path)] = played
        assert (workout_title(cassette), cassette_path) == ("Pull day [A]", str(path))
        shown = capsys.readouterr().err
        assert "Today's workout: Pull day [A]" in shown
        assert "~/Downloads/workout.json" in shown

    def test_a_file_name_cannot_repaint_the_terminal(
        self, played, raw, downloads, monkeypatch, capsys
    ):
        write_cassette(downloads, dated(raw), "day\x1b[2J.json")
        answers(monkeypatch, "")
        run_main(monkeypatch)
        assert "~/Downloads/day [2J.json" in capsys.readouterr().err

    def test_a_paste_at_that_prompt_wins(
        self, played, raw, downloads, monkeypatch
    ):
        write_cassette(downloads, dated(raw))
        answers(monkeypatch, *json.dumps(dated(raw, title="Pasted")).splitlines())
        run_main(monkeypatch)
        assert [(workout_title(c), path) for c, path in played] == [("Pasted", None)]

    def test_no_input_at_all_starts_nothing(
        self, played, raw, downloads, monkeypatch, capsys
    ):
        write_cassette(downloads, dated(raw))
        answers(monkeypatch)
        with pytest.raises(SystemExit) as exit_info:
            run_main(monkeypatch)
        assert (exit_info.value.code, played) == (1, [])
        assert "No exercises parsed" in capsys.readouterr().err

    @pytest.mark.parametrize("case", ["yesterday", "done"])
    def test_others_are_not_offered(
        self, played, raw, downloads, monkeypatch, capsys, case
    ):
        day = date.today() - timedelta(days=case == "yesterday")
        path = write_cassette(downloads, dated(raw, day))
        if case == "done":
            history.append_record(history.build_record(
                cassette_from(raw), 60, {},
                cassette_hash=history.content_hash(path.read_text()),
            ))
        answers(monkeypatch, "Squat 3x5 | main")
        run_main(monkeypatch)
        assert "Paste your workout below" in capsys.readouterr().err
        assert [c.phases[0].groups[0].exercises[0].name for c, _ in played] == ["Squat"]

    def test_a_workout_that_was_only_looked_at_is_not_in_the_way(
        self, played, raw, downloads, monkeypatch, capsys
    ):
        save_progress_state(raw, done_sets=0)
        path = write_cassette(downloads, dated(raw))
        answers(monkeypatch, "")
        run_main(monkeypatch)
        assert "Resume?" not in capsys.readouterr().err
        assert [p for _, p in played] == [str(path)]

    def test_the_resume_offer_comes_first(
        self, played, raw, downloads, monkeypatch, capsys
    ):
        write_cassette(downloads, dated(raw))
        save_progress_state(raw)
        answers(monkeypatch, "y")
        run_main(monkeypatch)
        assert "Today's workout" not in capsys.readouterr().err
        assert first_sets(played[0][0])[0] is not None


# ---------------------------------------------------------------------------
# Ending a session
# ---------------------------------------------------------------------------


class TestTrain:
    @pytest.fixture
    def ending(self, monkeypatch):
        """play_cassette that ends the way the test says."""
        def set_up(error, *, finished=False, active=300.0):
            def play(cassette, _path=None, *, session, **_kwargs):
                cassette.phases[0].groups[0].exercises[0].sets[0].actual_reps = 10
                session.active, session.finished = active, finished
                raise error
            monkeypatch.setattr(cli, "play_cassette", play)
        return set_up

    def test_ctrl_c_keeps_the_progress_and_the_training_time(
        self, ending, raw, tmp_path, monkeypatch, capsys
    ):
        ending(KeyboardInterrupt())
        run_main(monkeypatch, str(write_cassette(tmp_path, raw)))
        assert "Workout stopped. Progress saved." in capsys.readouterr().out
        saved = state_mod.load_state_data()
        assert state_mod.saved_active_elapsed(saved) == 300.0
        assert state_mod.LOG_FILE.read_text().count("--- ") == 1

    def test_the_training_time_goes_on_after_a_resume(
        self, raw, tmp_path, monkeypatch
    ):
        path = write_cassette(tmp_path, raw)
        cassette = cassette_from(raw)
        cassette.phases[0].groups[0].exercises[0].sets[0].actual_reps = 10
        state_mod.save_state(
            cassette, {"phase_idx": 0, "group_idx": 0, "round_idx": 1}, str(path),
            session_elapsed=900, active_elapsed=400,
        )
        seen = []
        monkeypatch.setattr(cli, "play_cassette", lambda *_a, prior_elapsed, session:
                            seen.append((prior_elapsed, session.active)))
        run_main(monkeypatch, "--resume")
        assert seen == [(900, 400)]

    def test_a_kill_saves_too(self, ending, raw, tmp_path, monkeypatch):
        ending(SystemExit(129))
        with pytest.raises(SystemExit) as exit_info:
            run_main(monkeypatch, str(write_cassette(tmp_path, raw)))
        assert exit_info.value.code == 129
        assert state_mod.STATE_FILE.exists()
        assert state_mod.LOG_FILE.read_text().count("--- ") == 1

    @pytest.mark.parametrize("error", [KeyboardInterrupt(), SystemExit(129)])
    def test_a_finished_workout_is_not_saved_a_second_time(
        self, ending, raw, tmp_path, monkeypatch, error
    ):
        ending(error, finished=True)
        with contextlib.suppress(SystemExit):
            run_main(monkeypatch, str(write_cassette(tmp_path, raw)))
        assert not state_mod.STATE_FILE.exists()
        assert not state_mod.LOG_FILE.exists()

    def test_a_full_disk_is_not_called_saved(
        self, ending, raw, tmp_path, monkeypatch, capsys
    ):
        def full(*_args, **_kwargs):
            raise OSError(28, "No space left on device")
        monkeypatch.setattr(cli, "save_state", full)
        ending(KeyboardInterrupt())
        run_main(monkeypatch, str(write_cassette(tmp_path, raw)))
        out = capsys.readouterr().out
        assert "could NOT be saved: No space left on device" in out
        assert "Progress saved" not in out

    def test_ctrl_z_after_the_end_does_not_play_it_again(
        self, ending, raw, tmp_path, monkeypatch
    ):
        ending(WorkoutPaused(), finished=True)
        monkeypatch.setattr(cli, "_suspend", lambda _message: pytest.fail("suspended"))
        run_main(monkeypatch, str(write_cassette(tmp_path, raw)))
        assert not state_mod.STATE_FILE.exists()

    def test_a_backup_voice_is_mentioned_once(
        self, played, raw, tmp_path, monkeypatch, capsys
    ):
        status = tts.VoiceStatus("espeak-ng", True, "piper is not installed")
        monkeypatch.setattr(cli, "voice_status", lambda: status)
        path = str(write_cassette(tmp_path, raw))
        run_main(monkeypatch, path)
        assert capsys.readouterr().err.count("Voice: piper is not installed") == 1
        run_main(monkeypatch, "--mute", path)
        assert "Voice:" not in capsys.readouterr().err


class TestFinishedButNotSaved:
    """All sets were done when the app was killed, or the disk was full. What
    is left is the progress file, and the next start makes the record of it."""

    ENDED = datetime(2026, 3, 4, 18, 30).timestamp()

    @pytest.fixture
    def left_over(self, raw):
        def leave(raw=raw, *, skipped=(), path=None):
            cassette = cassette_from(raw)
            for _, _, group in all_groups(cassette):
                for ex in group.exercises:
                    for s in ex.sets:
                        s.actual_reps = s.reps
            for index in skipped:
                group = cassette.phases[0].groups[index]
                clear_group_progress(group)
                group.skipped = True
            state_mod.save_state(
                cassette, {"phase_idx": 0, "group_idx": 0, "round_idx": 0}, path,
                session_elapsed=1800, active_elapsed=1500, timestamp=self.ENDED,
            )
        return leave

    def check_saved_once(self):
        [record] = history.read_records()
        assert not record["partial"]
        assert (record["duration_seconds"], record["active_seconds"]) == (1800, 1500)
        assert history.record_date(record) == date(2026, 3, 4)
        assert state_mod.LOG_FILE.read_text().count("--- ") == 1
        assert "2026-03-04 18:30" in state_mod.LOG_FILE.read_text()
        assert not state_mod.STATE_FILE.exists()
        assert load_last().finished.startswith("2026-03-04T18:30")

    def test_the_next_start_saves_it(self, left_over, played, raw, tmp_path, monkeypatch, capsys):
        left_over()
        other = json.loads(json.dumps(raw))
        other["meta"]["title"] = "Another day"
        run_main(monkeypatch, str(write_cassette(tmp_path, other)))
        self.check_saved_once()
        shown = capsys.readouterr().err
        assert "Saved a workout you had finished" in shown
        assert "coach --share" in shown
        [(cassette, _)] = played  # and the new one begins as if nothing had been
        assert workout_title(cassette) == "Another day"
        assert not any(first_sets(cassette))

    @pytest.mark.parametrize("argv", [["--watch"], [], ["--resume"]])
    def test_however_it_is_started(self, left_over, played, downloads, monkeypatch, argv):
        left_over()
        monkeypatch.setattr(cli, "watch_screen", lambda *_a, **_k: Arrival(Event.QUIT))
        monkeypatch.setattr(cli, "full_screen", contextlib.nullcontext)
        answers(monkeypatch)
        with contextlib.suppress(SystemExit):
            run_main(monkeypatch, *argv)
        self.check_saved_once()

    def test_share_finds_it(self, left_over, monkeypatch, clipboard):
        left_over()
        exit_code(monkeypatch, "--share")
        self.check_saved_once()
        assert load_last().text in clipboard[0]

    def test_a_workout_with_skipped_lifts_counts_too(self, left_over, played, monkeypatch):
        two = cassette_from(self.two_lifts())
        assert len(two.phases[0].groups) == 2
        left_over(self.two_lifts(), skipped=[1])
        with contextlib.suppress(SystemExit):
            answers(monkeypatch)
            run_main(monkeypatch)
        self.check_saved_once()

    def two_lifts(self):
        return {"meta": {"title": "Two"}, "phases": [{"name": "Main", "groups": [
            {"type": "straight", "rounds": 2, "rest_seconds": 60,
             "exercises": [{"name": name, "reps": 10}]} for name in ("Squat", "Row")
        ]}]}

    def test_a_kill_between_saving_and_clearing_does_not_double_it(
        self, left_over, played, raw, tmp_path, monkeypatch
    ):
        path = str(write_cassette(tmp_path, raw))
        for _ in range(3):
            left_over(path=path)
            run_main(monkeypatch, path)
        self.check_saved_once()

    def test_a_disk_that_is_still_full_costs_nothing_yet(
        self, left_over, played, raw, tmp_path, monkeypatch, capsys
    ):
        def full(*_args, **_kwargs):
            raise OSError(28, "No space left on device")

        left_over()
        with monkeypatch.context() as patch:
            patch.setattr("exercise_coach.wrapup.replace_log", full)
            run_main(patch, str(write_cassette(tmp_path, raw)))
        shown = capsys.readouterr().err
        assert "still cannot be saved" in shown
        assert "Goblet Squat" in shown  # the lines to copy
        # Out of the way of the workout that begins now.
        assert len(state_mod.unsaved_files()) == 1
        assert not state_mod.STATE_FILE.exists()
        run_main(monkeypatch, str(write_cassette(tmp_path, raw)))
        self.check_saved_once()
        assert state_mod.unsaved_files() == []

    def test_the_way_to_share_it_is_open_until_the_next_one(
        self, left_over, played, raw, tmp_path, monkeypatch, capsys
    ):
        left_over()
        run_main(monkeypatch, str(write_cassette(tmp_path, raw)))
        shown = capsys.readouterr().err
        assert "coach --share copies or posts it, until you finish the next one" in shown
        assert load_last().text in shown  # after that, this is where it is

    def test_share_does_not_have_the_one_before(self, left_over, played, raw, tmp_path,
                                                monkeypatch, capsys):
        newer = LastWorkout("Newer", "2026-03-05T18:30:00", "Row  3×8", "id-2")
        save_last(newer)
        left_over()
        run_main(monkeypatch, str(write_cassette(tmp_path, raw)))
        shown = capsys.readouterr().err
        assert "Saved a workout you had finished" in shown
        assert "--share" not in shown
        assert load_last() == newer


class TestAfterAPaste:
    """The Enter that used to end a paste must not skip the first screen."""

    @pytest.fixture
    def swallowed(self, monkeypatch):
        seconds = []
        monkeypatch.setattr(cli, "swallow_enter", seconds.append)
        return seconds

    def test_a_single_group(self, swallowed, raw, monkeypatch, tmp_path):
        monkeypatch.setattr(cli, "play_only_group", lambda *_a: None)
        run_main(monkeypatch, "--only", "1", str(write_cassette(tmp_path, raw)))
        assert swallowed == []
        monkeypatch.setattr(cli, "read_input", lambda _file: json.dumps(raw))
        run_main(monkeypatch, "--only", "1")
        assert swallowed == [cli.AFTER_PASTE]

    def test_in_watch_mode(self, swallowed, played, raw, downloads, monkeypatch):
        queue = [Arrival(Event.PASTE, text=json.dumps(raw)), Arrival(Event.QUIT)]
        monkeypatch.setattr(cli, "watch_screen", lambda *_a, **_k: queue.pop(0))
        monkeypatch.setattr(cli, "full_screen", contextlib.nullcontext)
        run_main(monkeypatch, "--watch")
        assert (len(played), swallowed) == (1, [cli.AFTER_PASTE])

    @pytest.mark.parametrize("argv", [[], ["--only", "1"], ["--watch"]])
    def test_ctrl_c_there_is_no_traceback(
        self, played, raw, downloads, monkeypatch, capsys, argv
    ):
        def interrupted(_seconds):
            raise KeyboardInterrupt

        monkeypatch.setattr(cli, "swallow_enter", interrupted)
        monkeypatch.setattr(cli, "read_input", lambda _file: json.dumps(raw))
        monkeypatch.setattr(
            cli, "watch_screen", lambda *_a, **_k: Arrival(Event.PASTE, text=json.dumps(raw)))
        monkeypatch.setattr(cli, "full_screen", contextlib.nullcontext)
        assert exit_code(monkeypatch, *argv) == 130
        assert "Aborted." in capsys.readouterr().err
        assert played == []


class TestLeaving:
    def test_the_shell_does_not_wait_for_the_voice(self, played, raw, tmp_path, monkeypatch):
        left = []
        monkeypatch.setattr(cli, "leave_last_line", lambda: left.append(1))
        run_main(monkeypatch, str(write_cassette(tmp_path, raw)))
        monkeypatch.setattr(cli, "play_only_group", lambda *_a: None)
        run_main(monkeypatch, "--only", "1", str(write_cassette(tmp_path, raw)))
        assert left == [1, 1]

    def test_ctrl_c_there_is_no_traceback(self, played, raw, tmp_path, monkeypatch):
        def interrupted():
            raise KeyboardInterrupt
        cut = []
        monkeypatch.setattr(cli, "leave_last_line", interrupted)
        monkeypatch.setattr(cli, "terminate_say", lambda: cut.append(1))
        run_main(monkeypatch, str(write_cassette(tmp_path, raw)))
        assert cut == [1]


# ---------------------------------------------------------------------------
# Watch mode
# ---------------------------------------------------------------------------


class TestWatch:
    @pytest.fixture
    def arrivals(self, monkeypatch):
        """watch_screen that answers with the given arrivals (or errors), and
        records what it was asked to show."""
        shown = []

        def set_up(*queue):
            queue = list(queue)

            def watch(_live, _watcher, _load, **options):
                shown.append(options)
                step = queue.pop(0)
                if isinstance(step, BaseException):
                    raise step
                return step

            monkeypatch.setattr(cli, "watch_screen", watch)
            monkeypatch.setattr(cli, "full_screen", contextlib.nullcontext)
            return shown
        return set_up

    def found(self, raw, path):
        candidate = types.SimpleNamespace(path=path)
        return Arrival(Event.DONE, candidate, cassette_from(raw))

    def test_plays_what_arrives_and_goes_back_to_waiting(
        self, arrivals, played, raw, downloads, monkeypatch
    ):
        path = downloads / "workout.json"
        shown = arrivals(
            self.found(raw, path), self.found(raw, path),
            Arrival(Event.QUIT),
        )
        run_main(monkeypatch, "--watch")
        assert [p for _, p in played] == [str(path)] * 2
        assert [options["watching"] for options in shown] == ["~/Downloads"] * 3

    def test_ctrl_c_while_waiting_leaves_quietly(
        self, arrivals, played, downloads, monkeypatch, capsys
    ):
        arrivals(KeyboardInterrupt())
        run_main(monkeypatch, "--watch")
        assert (played, capsys.readouterr().out) == ([], "")

    def test_a_stopped_workout_ends_it(
        self, arrivals, raw, downloads, monkeypatch
    ):
        def stop(*_args, **_kwargs):
            raise KeyboardInterrupt
        monkeypatch.setattr(cli, "play_cassette", stop)
        shown = arrivals(self.found(raw, downloads / "workout.json"))
        run_main(monkeypatch, "--watch")
        assert len(shown) == 1
        assert state_mod.STATE_FILE.exists()

    def test_ctrl_c_on_the_finish_screen_ends_it_too(
        self, arrivals, raw, downloads, monkeypatch
    ):
        def leave(*_args, session, **_kwargs):
            session.finished = session.quit = True
        monkeypatch.setattr(cli, "play_cassette", leave)
        shown = arrivals(self.found(raw, downloads / "workout.json"))
        run_main(monkeypatch, "--watch")
        assert len(shown) == 1

    def test_pasting(self, arrivals, played, raw, downloads, monkeypatch):
        shown = arrivals(
            Arrival(Event.PASTE, text="nothing in here"),
            Arrival(Event.PASTE, text=json.dumps(raw)),
            Arrival(Event.QUIT),
        )
        run_main(monkeypatch, "--watch")
        assert [path for _, path in played] == [None]
        assert [bool(options["notice"]) for options in shown] == [False, True, False]

    def test_resumes_first(self, arrivals, played, raw, downloads, monkeypatch):
        save_progress_state(raw)
        arrivals(Arrival(Event.QUIT))
        answers(monkeypatch, "y")
        run_main(monkeypatch, "--watch")
        assert first_sets(played[0][0])[0] is not None

    @pytest.fixture
    def trained(self, monkeypatch):
        """play_cassette that finishes every workout, as far as `trained.full`
        lets it be saved."""
        disk = types.SimpleNamespace(full=False)
        save = cli.save_finished

        def write(*args, **kwargs):
            def full(*_args, **_kwargs):
                raise OSError(28, "No space left on device")
            with monkeypatch.context() as patch:
                if disk.full:
                    patch.setattr("exercise_coach.wrapup.replace_log", full)
                    patch.setattr("exercise_coach.wrapup.append_record", lambda _record: False)
                return save(*args, **kwargs)

        def play(cassette, path=None, *, session, **_kwargs):
            session.record_group(cassette, 0, 0, at=0)
            session.ended = time.time()
            state_mod.save_state(cassette, {"phase_idx": 0}, path, timestamp=session.ended)
            wrapup = write(cassette, seconds=60, active=60, ended=session.ended,
                           cassette_hash=history.content_hash(cassette._source))
            if wrapup.saved:
                state_mod.clear_state()
            session.finished = True

        monkeypatch.setattr(cli, "save_finished", write)
        monkeypatch.setattr(cli, "play_cassette", play)
        return disk

    def test_one_that_could_not_be_saved_survives_the_next(
        self, arrivals, trained, raw, downloads, monkeypatch, capsys
    ):
        """The disk has room again only once the waiting screen is up."""
        queue = [
            self.found(dated(raw, title=title), downloads / f"{title}.json")
            for title in ("First", "Second")
        ] + [Arrival(Event.QUIT)]
        shown = arrivals()
        trained.full = True

        def watch(_live, _watcher, _load, **options):
            shown.append(options)
            trained.full = False if len(shown) == 2 else trained.full
            return queue.pop(0)

        monkeypatch.setattr(cli, "watch_screen", watch)
        run_main(monkeypatch, "--watch")
        assert [options["notice"] for options in shown] == [
            "", "! a workout is not saved yet", "",
        ]
        assert [r["title"] for r in history.read_records()] == ["First", "Second"]
        log = state_mod.LOG_FILE.read_text()
        assert (log.count("--- First"), log.count("--- Second")) == (1, 1)
        assert load_last().title == "Second"
        assert "Saved a workout you had finished: First" in capsys.readouterr().err
        assert not state_mod.STATE_FILE.exists()

    def test_nor_is_it_lost_while_the_disk_stays_full(
        self, arrivals, trained, raw, downloads, monkeypatch, capsys
    ):
        shown = arrivals(*(
            self.found(dated(raw, title=title), downloads / f"{title}.json")
            for title in ("First", "Second")
        ), Arrival(Event.QUIT))
        trained.full = True
        run_main(monkeypatch, "--watch")
        assert shown[-1]["notice"] == "! a workout is not saved yet"
        assert "still cannot be saved: First" in capsys.readouterr().err
        assert history.read_records() == []
        trained.full = False
        arrivals(Arrival(Event.QUIT))
        run_main(monkeypatch, "--watch")
        assert {r["title"] for r in history.read_records()} == {"First", "Second"}
        assert load_last().title == "Second"
        assert state_mod.unsaved_files() == []

    def test_rep_does_not_go_on_about_the_workout_before(
        self, arrivals, raw, downloads, no_audio, monkeypatch
    ):
        captions = []

        def play(*_args, **_kwargs):
            tts.say("Done. Go eat.")

        def watch(*_args, **_kwargs):
            captions.append(tts.current_caption()[0])
            return queue.pop(0)

        queue = [self.found(raw, downloads / "workout.json"), Arrival(Event.QUIT)]
        arrivals()
        monkeypatch.setattr(cli, "play_cassette", play)
        monkeypatch.setattr(cli, "watch_screen", watch)
        run_main(monkeypatch, "--watch")
        assert captions == ["", ""]

    def test_an_address_with_a_typo_does_not_end_it(self, arrivals, downloads, monkeypatch):
        config = replace(CONFIG, url="https://[chat")
        monkeypatch.setattr(cli, "load_config", lambda: config)
        shown = arrivals(Arrival(Event.QUIT))
        run_main(monkeypatch, "--watch")
        assert [options["posts_to"] for options in shown] == ["#training"]

    def test_the_watcher_learns_what_has_been_done(
        self, arrivals, raw, downloads, monkeypatch
    ):
        """Without that, coming back would offer the same file again."""
        watchers = []

        class Spy(cli.Watcher):
            def __init__(self, *args, done_hashes, **kwargs):
                watchers.append(done_hashes)
                super().__init__(*args, done_hashes=done_hashes, **kwargs)

        def play(cassette, *_args, **_kwargs):
            history.append_record(history.build_record(
                cassette, 60, {}, cassette_hash=history.content_hash(cassette._source)))

        monkeypatch.setattr(cli, "Watcher", Spy)
        monkeypatch.setattr(cli, "play_cassette", play)
        path = downloads / "workout.json"
        arrivals(self.found(raw, path), Arrival(Event.QUIT))
        run_main(monkeypatch, "--watch")
        [done] = watchers
        assert done == {history.content_hash(json.dumps(raw))}

    def test_says_where_it_posts_only_if_it_does(
        self, arrivals, downloads, monkeypatch
    ):
        shown = arrivals(Arrival(Event.QUIT), Arrival(Event.QUIT))
        for auto_post in (True, False):
            config = replace(CONFIG, auto_post=auto_post)
            monkeypatch.setattr(cli, "load_config", lambda config=config: config)
            run_main(monkeypatch, "--watch")
        assert [o["posts_to"] for o in shown] == ["#training on chat.example.com", ""]

    def test_recent_sessions_are_the_finished_ones(self, raw):
        cassette = cassette_from(raw)
        empty = history.build_record(cassette, 60, {})
        cassette.phases[0].groups[0].exercises[0].sets[0].actual_reps = 10
        full = history.build_record(cassette, 1800, {}, active_seconds=1500)
        partial = history.build_record(cassette, 60, {}, partial=True)
        [recent] = cli._recent([full, partial, empty])
        assert (recent.sets, recent.seconds) == (1, 1500)

    @pytest.mark.parametrize(("argv", "message"), [
        (["--watch", "/does/not/exist"], "needs a folder"),
        (["--watch", ".", "workout.json"], "takes no file"),
    ])
    def test_refuses(self, monkeypatch, capsys, argv, message):
        with pytest.raises(SystemExit) as exit_info:
            run_main(monkeypatch, *argv)
        assert exit_info.value.code
        assert message in f"{exit_info.value.code}{capsys.readouterr().err}"


# ---------------------------------------------------------------------------
# --share, --sync, --setup-mattermost
# ---------------------------------------------------------------------------

CONFIG = mattermost.MattermostConfig(
    url="https://chat.example.com", team="team", channel="training", channel_id="abc",
    auto_post=True, countdown_seconds=8,
)
LAST = LastWorkout("Leg day", "2026-07-12T18:30:00", "Squat  3×5 | 200 lbs", "id-1")


def exit_code(monkeypatch, *argv):
    with pytest.raises(SystemExit) as exit_info:
        run_main(monkeypatch, *argv)
    return exit_info.value.code


@pytest.fixture
def server(monkeypatch):
    """A configured Mattermost. Returns the texts it got; `server.answer` is
    what it says."""
    class Server(list):
        answer = mattermost.PostResult(ok=True)

    got = Server()

    def send(_config, text, _post_id, _secret):
        got.append(text)
        return got.answer

    monkeypatch.setattr(cli, "load_config", lambda: CONFIG)
    monkeypatch.setattr(mattermost, "_send", send)
    return got


class TestShare:
    def test_nothing_yet(self, monkeypatch, capsys):
        assert exit_code(monkeypatch, "--share") == 1
        assert "no finished workout" in capsys.readouterr().err

    def test_copies_it_again(self, monkeypatch, clipboard, capsys):
        save_last(LAST)
        forbid_input(monkeypatch)  # with no channel there is nothing to ask
        assert exit_code(monkeypatch, "--share") == 0
        assert clipboard == [f"```\n{LAST.text}\n```"]
        assert LAST.text in capsys.readouterr().out

    @pytest.mark.parametrize(("before", "answer", "posted"), [
        ("stopped", "", 1), ("stopped", "n", 0), ("lost", "", 1), ("changed", "", 1),
        ("posted", "", 0), ("posted", "y", 1), ("unsure", "", 0),
        ("failed", "", 0),  # no longer queued, so it was sent in the meantime
    ])
    def test_enter_never_posts_the_same_twice(
        self, server, monkeypatch, clipboard, before, answer, posted
    ):
        save_last(replace(LAST, post=before))
        answers(monkeypatch, answer)
        exit_code(monkeypatch, "--share")
        assert len(server) == posted
        assert not posted or load_last().post == "posted"

    def test_no_answer_is_no(self, server, monkeypatch):
        save_last(LAST)
        answers(monkeypatch)
        assert exit_code(monkeypatch, "--share") == 0
        assert server == []

    def test_posting_a_queued_one_takes_it_off_the_queue(self, server, monkeypatch):
        save_last(replace(LAST, post="failed"))
        mattermost.queue_failed(f"```\n{LAST.text}\n```", LAST.post_id)
        answers(monkeypatch, "")
        exit_code(monkeypatch, "--share")
        exit_code(monkeypatch, "--sync")
        assert len(server) == 1

    def test_a_failure_is_queued(self, server, monkeypatch, capsys):
        save_last(LAST)
        server.answer = mattermost.PostResult(ok=False, error="No answer")
        answers(monkeypatch, "")
        assert exit_code(monkeypatch, "--share") == 1
        assert "Not posted: No answer. It is saved" in capsys.readouterr().out
        assert mattermost.is_queued(LAST.post_id)

    def test_an_unclear_answer_is_not_queued(self, server, monkeypatch, capsys):
        save_last(LAST)
        server.answer = mattermost.PostResult(ok=False, error="No answer", ambiguous=True)
        answers(monkeypatch, "")
        assert exit_code(monkeypatch, "--share") == 1
        assert "Maybe posted" in capsys.readouterr().out
        assert not mattermost.is_queued(LAST.post_id)
        assert load_last().post == "unsure"


    def test_a_late_one_says_which_day_it_is_about(self, server, monkeypatch, clipboard):
        save_last(LAST)
        server.answer = mattermost.PostResult(ok=False, error="No answer")
        answers(monkeypatch, "")
        exit_code(monkeypatch, "--share")
        server.answer = mattermost.PostResult(ok=True)
        exit_code(monkeypatch, "--sync")
        as_block = f"```\n{LAST.text}\n```"
        assert server == [mattermost.dated(as_block, LAST.finished[:10])] * 2
        assert server[0] != as_block
        assert clipboard == [as_block]  # the log line itself is as ever

    def test_a_kill_while_posting_leaves_a_trace(self, server, monkeypatch, capsys):
        save_last(LAST)
        answers(monkeypatch, "", "")

        def killed(*_args, **_kwargs):
            assert load_last().post == "sending"
            raise SystemExit(129)

        with monkeypatch.context() as patch:
            patch.setattr(cli, "post", killed)
            assert exit_code(patch, "--share") == 129
        exit_code(monkeypatch, "--share")
        assert "It may be in #training already" in capsys.readouterr().out
        assert server == []  # Enter means no

    def test_ctrl_c_while_posting(self, server, monkeypatch, capsys):
        def interrupted(*_args, **_kwargs):
            raise KeyboardInterrupt
        save_last(LAST)
        answers(monkeypatch, "")
        monkeypatch.setattr(cli, "post", interrupted)
        assert exit_code(monkeypatch, "--share") == 1
        assert "Maybe posted" in capsys.readouterr().out
        assert load_last().post == "unsure"

    def test_one_that_is_on_its_way_is_not_sent_twice(self, server, monkeypatch):
        """Another coach has taken it off the queue and is posting it now."""
        save_last(replace(LAST, post="failed"))
        mattermost.queue_failed(LAST.text, LAST.post_id)
        monkeypatch.setattr(cli, "is_waiting", lambda _post_id: False)
        answers(monkeypatch, "")
        exit_code(monkeypatch, "--share")
        assert server == []


class TestUnclearPost:
    """The app was killed in the middle of posting."""

    def test_the_next_start_says_so_once(
        self, server, played, raw, tmp_path, monkeypatch, capsys
    ):
        save_last(replace(LAST, post="sending"))
        path = str(write_cassette(tmp_path, raw))
        run_main(monkeypatch, path)
        shown = capsys.readouterr().err
        assert "may or may not have been posted. Look in #training" in shown
        assert load_last().post == "unsure"
        run_main(monkeypatch, path)
        assert "may or may not" not in capsys.readouterr().err

    def test_so_does_sync(self, server, monkeypatch, capsys):
        save_last(replace(LAST, post="sending"))
        exit_code(monkeypatch, "--sync")
        assert "may or may not have been posted" in capsys.readouterr().err

    @pytest.mark.parametrize("argv", [[], ["--watch"]])
    def test_the_next_workout_does_not_take_its_text_away(
        self, server, raw, downloads, monkeypatch, capsys, argv
    ):
        """--share knows only the last workout, so the advice to use it is
        good until the next one is finished."""
        def play(*_args, **_kwargs):
            save_last(replace(LAST, title="Next", text="Row  3×8", post_id="id-2", post="posted"))

        queue = [Arrival(Event.PASTE, text=json.dumps(raw)), Arrival(Event.QUIT)]
        monkeypatch.setattr(cli, "watch_screen", lambda *_a, **_k: queue.pop(0))
        monkeypatch.setattr(cli, "full_screen", contextlib.nullcontext)
        monkeypatch.setattr(cli, "swallow_enter", lambda _seconds: None)
        monkeypatch.setattr(cli, "read_input", lambda _file: json.dumps(raw))
        monkeypatch.setattr(cli, "play_cassette", play)
        save_last(replace(LAST, post="sending"))
        run_main(monkeypatch, *argv)
        out = capsys.readouterr().out
        assert "Look in #training whether this workout is there" in out
        assert out.count(mattermost.dated(f"```\n{LAST.text}\n```", LAST.finished[:10])) == 1
        assert server == []  # that is for the user to decide
        assert load_last().title == "Next"
        assert not mattermost.is_queued(LAST.post_id)

    @pytest.mark.parametrize("post", ["", "posted", "failed", "stopped", "unsure"])
    def test_otherwise_there_is_nothing_to_say(self, monkeypatch, capsys, post):
        save_last(replace(LAST, post=post))
        cli._mention_unclear_post()
        assert capsys.readouterr().err == ""


class TestLatePosts:
    @pytest.fixture
    def slow(self, server, monkeypatch):
        """A late post that takes until `release.set()`."""
        release = threading.Event()
        send = mattermost._send

        def slowly(*args):
            assert release.wait(2)
            return send(*args)

        monkeypatch.setattr(mattermost, "_send", slowly)
        mattermost.queue_failed("one", "id-1")
        return release

    def test_the_wait_at_the_end_is_explained(self, slow, server, capsys):
        late = cli.LatePosts()
        late.send()
        late.report()  # between two workouts nobody waits
        assert capsys.readouterr().out == ""
        threading.Timer(0.02, slow.set).start()
        late.report(wait=2)
        out = capsys.readouterr().out
        assert "Still posting an earlier workout" in out
        assert "Posted 1 workout from earlier" in out

    def test_what_nobody_could_read_is_said_the_next_time(self, server, monkeypatch, capsys):
        """The terminal is closed before the fate of a late post was shown."""
        def closed(*_args, **_kwargs):
            raise OSError(5, "Input/output error")

        server.answer = mattermost.PostResult(ok=False, error="No answer", ambiguous=True)
        mattermost.queue_failed("yesterday", "id-1")
        late = cli.LatePosts()
        late.send()
        late._thread.join(2)
        with monkeypatch.context() as patch:
            patch.setattr("builtins.print", closed)
            late.report(wait=1)
        assert mattermost.is_queued("id-1")
        assert exit_code(monkeypatch, "--sync") == 1
        assert "yesterday" in capsys.readouterr().out
        assert server == ["yesterday"]  # not sent a second time
        assert exit_code(monkeypatch, "--sync") == 0
        assert "yesterday" not in capsys.readouterr().out

    def test_ctrl_c_ends_it_quietly(self, slow, monkeypatch, capsys):
        late = cli.LatePosts()
        late.send()

        def interrupted(_wait):
            raise KeyboardInterrupt

        thread, late._thread = late._thread, types.SimpleNamespace(
            is_alive=lambda: True, join=interrupted,
        )
        late.report(wait=2)
        slow.set()
        thread.join(2)
        assert capsys.readouterr().out.count("\n") == 1


class TestSync:
    def test_ctrl_c_is_no_traceback(self, server, monkeypatch, capsys):
        def interrupted(*_args):
            raise KeyboardInterrupt
        mattermost.queue_failed("one", "id-1")
        monkeypatch.setattr(mattermost, "_send", interrupted)
        assert exit_code(monkeypatch, "--sync") == 130
        assert "Stopped" in capsys.readouterr().out

    def test_what_another_coach_is_sending_is_not_nothing(self, server, monkeypatch, capsys):
        monkeypatch.setattr(cli, "being_sent", lambda: 1)
        exit_code(monkeypatch, "--sync")
        out = capsys.readouterr().out
        assert "being posted right now" in out
        assert "Nothing is waiting" not in out

    def test_not_set_up(self, monkeypatch, capsys):
        assert exit_code(monkeypatch, "--sync") == 1
        assert "--setup-mattermost" in capsys.readouterr().err

    def test_nothing_waiting(self, server, monkeypatch, capsys):
        assert exit_code(monkeypatch, "--sync") == 0
        assert "Nothing is waiting" in capsys.readouterr().out

    def test_sends_what_waits_and_share_knows(self, server, monkeypatch, capsys):
        save_last(replace(LAST, post="failed"))
        mattermost.queue_failed("one", LAST.post_id)
        mattermost.queue_failed("two", "id-2")
        assert exit_code(monkeypatch, "--sync") == 0
        assert server == ["one", "two"]
        assert "Posted 2 workouts from earlier to #training." in capsys.readouterr().out
        assert load_last().post == "posted"

    def test_what_is_still_waiting_is_said(self, server, monkeypatch, capsys):
        save_last(replace(LAST, post="failed"))
        mattermost.queue_failed("one", LAST.post_id)
        server.answer = mattermost.PostResult(ok=False, error="No answer")
        assert exit_code(monkeypatch, "--sync") == 1
        assert "1 workout could not be posted yet" in capsys.readouterr().out
        assert load_last().post == "failed"

    def test_an_unclear_one_is_shown_to_be_checked(self, server, monkeypatch, capsys):
        save_last(replace(LAST, post="failed"))
        mattermost.queue_failed(LAST.text, LAST.post_id)
        server.answer = mattermost.PostResult(ok=False, error="No answer", ambiguous=True)
        assert exit_code(monkeypatch, "--sync") == 1
        assert LAST.text in capsys.readouterr().out
        assert load_last().post == "unsure"

    def test_a_session_sends_them_on_the_side(
        self, server, played, raw, tmp_path, monkeypatch, capsys
    ):
        mattermost.queue_failed("one", "id-2")
        run_main(monkeypatch, str(write_cassette(tmp_path, raw)))
        assert server == ["one"]
        assert "Posted 1 workout from earlier" in capsys.readouterr().out


def test_setup_returns_its_exit_code(monkeypatch):
    monkeypatch.setattr(cli, "setup_interactive", lambda: 3)
    assert exit_code(monkeypatch, "--setup-mattermost") == 3
