"""Tests for exercise_coach.state: persistence round-trip, legacy migration, log rendering."""

import hashlib
import json

import pytest

from exercise_coach import state
from exercise_coach.cassette import all_groups, load_cassette_from_dict, parse_exercise
from exercise_coach.models import ExerciseData, Group, Reps, SetData


def _progress_snapshot(cassette):
    """Observable per-set progress: (skipped, [[(actual_reps, failure), ...], ...]) per group."""
    return [
        (g.skipped, [[(s.actual_reps, s.failure) for s in ex.sets] for ex in g.exercises])
        for _, _, g in all_groups(cassette)
    ]


def _mark_progress(cassette):
    """Stamp a mixed bag of progress onto the straight fixture cassette."""
    groups = {(pi, gi): g for pi, gi, g in all_groups(cassette)}
    # Warmup fully done.
    for s in groups[(0, 0)].exercises[0].sets:
        s.actual_reps = 20
    # Goblet squats: one clean set, then a failure mid-set-2, set 3 untouched.
    squat = groups[(1, 0)].exercises[0]
    squat.sets[0].actual_reps = 10
    squat.sets[1].actual_reps = 6
    squat.sets[1].failure = True
    # Push-ups skipped entirely.
    groups[(1, 1)].skipped = True


# ---------------------------------------------------------------------------
# save_state / load_state_data / apply_state
# ---------------------------------------------------------------------------

class TestStateRoundTrip:
    def test_round_trip_reproduces_per_set_progress(self, fixture_cassette):
        cassette = fixture_cassette("straight")
        _mark_progress(cassette)
        position = {"phase_idx": 1, "group_idx": 1, "round_idx": 0}

        state.save_state(cassette, position)

        fresh = fixture_cassette("straight")
        assert _progress_snapshot(fresh) != _progress_snapshot(cassette)  # sanity

        loaded = state.load_state_data()
        assert loaded is not None
        resume_pos = state.apply_state(fresh, loaded)

        assert resume_pos == position
        assert _progress_snapshot(fresh) == _progress_snapshot(cassette)

    def test_round_trip_preserves_failure_flags_exactly(self, fixture_cassette):
        cassette = fixture_cassette("straight")
        _mark_progress(cassette)
        state.save_state(cassette, {"phase_idx": 1, "group_idx": 0, "round_idx": 1})

        fresh = fixture_cassette("straight")
        state.apply_state(fresh, state.load_state_data())

        squat = fresh.phases[1].groups[0].exercises[0]
        assert [(s.actual_reps, s.failure) for s in squat.sets] == [
            (10, False), (6, True), (None, False),
        ]
        assert fresh.phases[1].groups[1].skipped is True
        assert fresh.phases[0].groups[0].skipped is False

    def test_save_state_with_cassette_path_records_hash_path_source(
        self, fixture_cassette, tmp_path
    ):
        raw = fixture_cassette("straight", raw=True)
        cassette_file = tmp_path / "straight.json"
        cassette_file.write_text(json.dumps(raw))
        cassette = load_cassette_from_dict(raw)

        state.save_state(cassette, {"phase_idx": 0, "group_idx": 0, "round_idx": 0},
                         str(cassette_file))

        saved = json.loads(state.STATE_FILE.read_text())
        assert saved["cassette_hash"] == hashlib.sha256(cassette_file.read_bytes()).hexdigest()
        assert saved["cassette_path"] == str(cassette_file.resolve())
        assert saved["cassette_source"] == cassette_file.read_text()

    def test_save_state_without_path_uses_in_memory_source(self, fixture_cassette):
        cassette = fixture_cassette("straight")
        cassette._source = '{"the": "original text"}'

        state.save_state(cassette, {"phase_idx": 0, "group_idx": 0, "round_idx": 0})

        saved = json.loads(state.STATE_FILE.read_text())
        assert saved["cassette_hash"] == ""
        assert saved["cassette_path"] == ""
        assert saved["cassette_source"] == '{"the": "original text"}'

    def test_save_state_records_session_elapsed(self, fixture_cassette):
        """The Ctrl-C/Ctrl-Z handlers persist the active seconds already
        worked so a resumed session's history duration covers the whole
        workout, not just the final segment."""
        cassette = fixture_cassette("straight")
        state.save_state(cassette, {"phase_idx": 0}, session_elapsed=123.44)
        assert state.saved_session_elapsed(state.load_state_data()) == 123.4

        state.save_state(cassette, {"phase_idx": 0})  # default: none worked
        assert state.saved_session_elapsed(state.load_state_data()) == 0.0

    def test_saved_session_elapsed_tolerates_missing_or_invalid(self):
        for bad in (
            None, {}, {"session_elapsed": "long"}, {"session_elapsed": -5},
            {"session_elapsed": True}, {"session_elapsed": float("inf")},
            {"session_elapsed": float("nan")},
        ):
            assert state.saved_session_elapsed(bad) == 0.0
        assert state.saved_session_elapsed({"session_elapsed": 90}) == 90.0

    def test_save_state_creates_data_dir(self, fixture_cassette):
        assert not state.DATA_DIR.exists()
        state.save_state(fixture_cassette("straight"), {"phase_idx": 0})
        assert state.STATE_FILE.exists()

    def test_load_state_data_returns_none_when_no_file(self):
        assert state.load_state_data() is None

    def test_load_state_data_returns_none_on_corrupt_json(self):
        state.DATA_DIR.mkdir(parents=True)
        state.STATE_FILE.write_text("{not valid json")
        assert state.load_state_data() is None

    def test_apply_state_defaults_position_when_missing(self, fixture_cassette):
        pos = state.apply_state(fixture_cassette("straight"), {"groups_state": []})
        assert pos == {"phase_idx": 0, "group_idx": 0, "round_idx": 0}

    def test_apply_state_tolerates_mismatched_state(self, fixture_cassette):
        """Extra groups/exercises/sets in the saved state must not crash apply."""
        fresh = fixture_cassette("straight")
        state_dict = {
            "position": {"phase_idx": 0, "group_idx": 0, "round_idx": 0},
            "groups_state": [
                {"phase_idx": 99, "group_idx": 0, "skipped": True, "sets": [[]]},
                {
                    "phase_idx": 0,
                    "group_idx": 0,
                    "skipped": False,
                    # more sets than the cassette has, plus a phantom exercise
                    "sets": [
                        [{"actual_reps": 20, "failure": False}] * 5,
                        [{"actual_reps": 1, "failure": True}],
                    ],
                },
            ],
        }
        state.apply_state(fresh, state_dict)
        warmup = fresh.phases[0].groups[0].exercises[0]
        assert [s.actual_reps for s in warmup.sets] == [20, 20]


def _save_from_file(tmp_path, raw):
    """A session started from a file, as the CLI does it."""
    file = tmp_path / "day.json"
    file.write_text(json.dumps(raw))
    cassette = load_cassette_from_dict(raw)
    cassette._source = file.read_text()
    return file, cassette


class TestStateFileSafety:
    def test_interrupted_save_keeps_the_previous_state(self, fixture_cassette, monkeypatch):
        cassette = fixture_cassette("straight")
        state.save_state(cassette, {"phase_idx": 0})
        before = state.STATE_FILE.read_text()

        def interrupted(*_args):
            raise KeyboardInterrupt

        monkeypatch.setattr("os.replace", interrupted)
        _mark_progress(cassette)
        with pytest.raises(KeyboardInterrupt):
            state.save_state(cassette, {"phase_idx": 1})
        assert state.STATE_FILE.read_text() == before
        assert [p.name for p in state.DATA_DIR.iterdir()] == [state.STATE_FILE.name]

    def test_workout_file_deleted_mid_session(self, fixture_cassette, tmp_path):
        file, cassette = _save_from_file(tmp_path, fixture_cassette("straight", raw=True))
        source = file.read_text()
        file.unlink()

        state.save_state(cassette, {"phase_idx": 0}, str(file))

        saved = state.load_state_data()
        assert (saved["cassette_path"], saved["cassette_source"]) == ("", source)

    def test_workout_file_replaced_mid_session(self, fixture_cassette, tmp_path):
        """A newer download under the same name must not become the workout
        this progress is resumed on, nor match its hash."""
        file, cassette = _save_from_file(tmp_path, fixture_cassette("straight", raw=True))
        source = file.read_text()
        file.write_text(json.dumps(fixture_cassette("superset", raw=True)))

        state.save_state(cassette, {"phase_idx": 0}, str(file))

        saved = state.load_state_data()
        assert (saved["cassette_path"], saved["cassette_source"]) == ("", source)
        assert saved["cassette_hash"] == hashlib.sha256(source.encode()).hexdigest()

    @pytest.mark.parametrize("content", [
        b"", b"null", b"[1, 2]", b'"text"', b'{"cut": "off', b'{"a": "\xc3', b"[" * 100_000,
    ])
    def test_unreadable_state_is_no_state(self, content):
        state.DATA_DIR.mkdir(parents=True)
        state.STATE_FILE.write_bytes(content)
        assert state.load_state_data() is None

    def test_damaged_parts_cost_only_themselves(self, fixture_cassette):
        state.DATA_DIR.mkdir(parents=True)
        state.STATE_FILE.write_text(json.dumps({
            "timestamp": "today", "cassette_path": None, "cassette_source": 5,
            "position": [1], "session_elapsed": "long", "from_the_future": {"kept": True},
            "groups_state": [
                "junk",
                {"group_idx": 0},
                {"phase_idx": 1, "group_idx": 0, "sets": [
                    [{"actual_reps": 10}, {"actual_reps": "six", "failure": "yes"}, None],
                    "junk",
                ]},
                {"phase_idx": 1, "group_idx": 1, "skipped": True, "sets": None},
            ],
        }))
        loaded = state.load_state_data()
        assert (loaded["timestamp"], loaded["cassette_path"], loaded["cassette_source"]) == (0, "", "")
        assert loaded["from_the_future"] == {"kept": True}

        cassette = fixture_cassette("straight")
        assert state.apply_state(cassette, loaded) == {
            "phase_idx": 0, "group_idx": 0, "round_idx": 0,
        }
        squat, pushup = cassette.phases[1].groups[:2]
        assert [(s.actual_reps, s.failure) for s in squat.exercises[0].sets] == [
            (10, False), (None, False), (None, False),
        ]
        assert pushup.skipped is True

    def test_sets_from_an_older_version_stay_done(self, fixture_cassette):
        """It copied targets such as "8-10" as they were."""
        cassette = fixture_cassette("straight")
        state.save_state(cassette, {"phase_idx": 1})
        old = json.loads(state.STATE_FILE.read_text())
        for reps, actual in zip(old["groups_state"][1]["sets"][0], ("8-10", "AMRAP"), strict=False):
            reps["actual_reps"] = actual
        state.STATE_FILE.write_text(json.dumps(old))
        state.apply_state(cassette, state.load_state_data())
        first, second, third = cassette.phases[1].groups[0].exercises[0].sets
        assert (first.actual_reps, third.actual_reps) == (int(Reps("8-10")), None)
        assert second.actual_reps == int(Reps("AMRAP"))

    def test_reps_beyond_the_target_survive_a_resume(self, fixture_cassette):
        cassette = fixture_cassette("straight")
        cassette.phases[1].groups[0].exercises[0].sets[0].actual_reps = 14
        state.save_state(cassette, {"phase_idx": 1})
        fresh = fixture_cassette("straight")
        state.apply_state(fresh, state.load_state_data())
        assert fresh.phases[1].groups[0].exercises[0].sets[0].actual_reps == 14


class TestClearState:
    def test_clear_state_removes_file(self, fixture_cassette):
        state.save_state(fixture_cassette("straight"), {"phase_idx": 0})
        assert state.STATE_FILE.exists()
        state.clear_state()
        assert not state.STATE_FILE.exists()

    def test_clear_state_noop_when_no_file(self):
        state.clear_state()  # must not raise
        assert not state.STATE_FILE.exists()


class TestSettingAside:
    def test_makes_room_and_loses_nothing(self, fixture_cassette):
        for title in ("First", "Second"):
            cassette = fixture_cassette("straight")
            state.save_state(cassette, {"phase_idx": 0, "title": title})
            state.set_aside_state()
            assert not state.STATE_FILE.exists()
        loaded = [state.load_state_data(file) for file in state.unsaved_files()]
        assert [data["position"]["title"] for data in loaded] == ["First", "Second"]

    def test_with_nothing_there_nothing_happens(self):
        state.set_aside_state()
        assert state.unsaved_files() == []


# ---------------------------------------------------------------------------
# Legacy file migration
# ---------------------------------------------------------------------------

class TestLegacyMigration:
    def test_moves_both_legacy_files(self):
        legacy = state._LEGACY_DIR
        legacy.mkdir(parents=True)
        (legacy / state.STATE_FILE.name).write_text('{"old": "state"}')
        (legacy / state.LOG_FILE.name).write_text("old log\n")

        state.migrate_legacy_files()

        assert state.STATE_FILE.read_text() == '{"old": "state"}'
        assert state.LOG_FILE.read_text() == "old log\n"
        assert not (legacy / state.STATE_FILE.name).exists()
        assert not (legacy / state.LOG_FILE.name).exists()

    def test_moves_only_the_file_that_exists(self):
        legacy = state._LEGACY_DIR
        legacy.mkdir(parents=True)
        (legacy / state.LOG_FILE.name).write_text("just the log\n")

        state.migrate_legacy_files()

        assert state.LOG_FILE.read_text() == "just the log\n"
        assert not state.STATE_FILE.exists()

    def test_does_not_overwrite_existing_new_file(self):
        legacy = state._LEGACY_DIR
        legacy.mkdir(parents=True)
        (legacy / state.STATE_FILE.name).write_text("legacy contents")
        state.DATA_DIR.mkdir(parents=True)
        state.STATE_FILE.write_text("new contents")

        state.migrate_legacy_files()

        assert state.STATE_FILE.read_text() == "new contents"
        assert (legacy / state.STATE_FILE.name).read_text() == "legacy contents"

    def test_unwritable_destination_warns_but_does_not_crash(self, capsys):
        legacy = state._LEGACY_DIR
        legacy.mkdir(parents=True)
        (legacy / state.LOG_FILE.name).write_text("stuck log\n")
        # A plain file where DATA_DIR should be makes mkdir raise OSError.
        state.DATA_DIR.parent.mkdir(parents=True, exist_ok=True)
        state.DATA_DIR.write_text("not a directory")

        state.migrate_legacy_files()  # must not raise

        assert "could not migrate" in capsys.readouterr().err
        # Legacy file left in place for a later retry.
        assert (legacy / state.LOG_FILE.name).read_text() == "stuck log\n"

    def test_noop_when_nothing_to_migrate(self):
        state._LEGACY_DIR.mkdir(parents=True)
        state.migrate_legacy_files()
        assert not state.STATE_FILE.exists()
        assert not state.LOG_FILE.exists()


# ---------------------------------------------------------------------------
# format_exercise_log / render_log
# ---------------------------------------------------------------------------

def _rep_group(*, name="Bench Press", load="60kg", rounds=3, reps=10, timed=False):
    ex = ExerciseData(
        name=name, load=load, timed=timed,
        sets=[SetData(reps=reps) for _ in range(rounds)],
    )
    return ex, Group(type="straight", rounds=rounds, rest=60, exercises=[ex])


class TestFormatExerciseLog:
    def test_all_sets_complete(self):
        ex, group = _rep_group()
        for s in ex.sets:
            s.actual_reps = 10
        assert state.format_exercise_log(ex, group) == f"{'Bench Press':<25} 3×10 | 60kg"

    def test_all_complete_without_load_has_no_suffix(self):
        ex, group = _rep_group(load="")
        for s in ex.sets:
            s.actual_reps = 10
        line = state.format_exercise_log(ex, group)
        assert line == f"{'Bench Press':<25} 3×10"

    def test_failure_line_reports_reps_and_set_number(self):
        ex, group = _rep_group()
        ex.sets[0].actual_reps = 10
        ex.sets[1].actual_reps = 6
        ex.sets[1].failure = True
        assert state.format_exercise_log(ex, group) == (
            f"{'Bench Press':<25} 3[1]×10 - failed at 6 on set 2 | 60kg"
        )

    def test_failure_with_no_recorded_reps_reports_zero(self):
        ex, group = _rep_group()
        ex.sets[0].failure = True
        line = state.format_exercise_log(ex, group)
        assert "failed at 0 on set 1" in line

    def test_partial_progress_shows_completed_count(self):
        ex, group = _rep_group()
        ex.sets[0].actual_reps = 10
        assert state.format_exercise_log(ex, group) == f"{'Bench Press':<25} 3[1]×10 | 60kg"

    def test_untouched_exercise_shows_zero_completed(self):
        ex, group = _rep_group()
        assert "3[0]×10" in state.format_exercise_log(ex, group)

    def test_skipped_group_marker(self):
        ex, group = _rep_group()
        ex.sets[0].actual_reps = 10  # progress is irrelevant once skipped
        group.skipped = True
        assert state.format_exercise_log(ex, group) == f"{'Bench Press':<25} (skipped) | 60kg"

    def test_timed_exercise_uses_seconds_suffix(self):
        ex, group = _rep_group(name="Plank", load="", rounds=2, reps=30, timed=True)
        for s in ex.sets:
            s.actual_reps = 30
        assert state.format_exercise_log(ex, group) == f"{'Plank':<25} 2×30s"

    def test_failed_hold_reports_seconds_held(self):
        """Mirrors the rep-failure line, but the actuals carry the 's' unit
        (the rep variant above stays byte-identical: bare number)."""
        ex, group = _rep_group(name="Plank", load="", rounds=2, reps=30, timed=True)
        ex.sets[0].actual_reps = 21
        ex.sets[0].failure = True
        assert state.format_exercise_log(ex, group) == (
            f"{'Plank':<25} 2[0]×30s - failed at 21s on set 1"
        )


def _logged(results, *, targets=None, timed=False, load="60kg", rounds=None):
    """The log line for one exercise. A result is a rep count, None for a set
    not done, or ("fail", reps)."""
    targets = targets or [10] * len(results)
    sets = [
        SetData(reps=t, actual_reps=r[1], failure=True) if isinstance(r, tuple)
        else SetData(reps=t, actual_reps=r)
        for t, r in zip(targets, results, strict=True)
    ]
    ex = ExerciseData(name="Bench Press", load=load, timed=timed, sets=sets)
    group = Group(type="straight", rounds=rounds or len(sets), rest=60, exercises=[ex])
    return state.format_exercise_log(ex, group).removeprefix(f"{'Bench Press':<25} ")


class TestLogSaysWhatWasLost:
    """Further failed sets and beaten targets. Every line the format could
    already express is pinned by TestFormatExerciseLog above."""

    def test_every_failed_set_is_listed(self):
        assert _logged([10, ("fail", 8), ("fail", 7), ("fail", 5)]) == (
            "4[1]×10 - failed at 8 on set 2, 7 on set 3, 5 on set 4 | 60kg"
        )

    def test_failures_apart_from_each_other(self):
        assert _logged([("fail", 9), 10, ("fail", None)], load="") == (
            "3[0]×10 - failed at 9 on set 1, 0 on set 3"
        )

    def test_failed_holds_keep_their_unit(self):
        assert _logged([("fail", 21), ("fail", 18)], targets=[30, 30], timed=True) == (
            "2[0]×30s - failed at 21s on set 1, 18s on set 2 | 60kg"
        )

    def test_beaten_target(self):
        assert _logged([10, 10, 13]) == "3×10 - hit 13 on set 3 | 60kg"

    def test_several_beaten_targets_and_a_longer_hold(self):
        assert _logged([11, 10, 12]) == "3×10 - hit 11 on set 1, 12 on set 3 | 60kg"
        assert _logged([30, 41], targets=[30, 30], timed=True) == (
            "2×30s - hit 41s on set 2 | 60kg"
        )

    def test_beaten_target_in_an_unfinished_group(self):
        assert _logged([12, None, None]) == "3[1]×10 - hit 12 on set 1 | 60kg"

    def test_failures_come_before_beaten_targets(self):
        assert _logged([12, 10, ("fail", 7)]) == (
            "3[2]×10 - failed at 7 on set 3, hit 12 on set 1 | 60kg"
        )

    def test_each_set_is_held_to_its_own_target(self):
        assert _logged([10, 9, 8], targets=[10, 9, 8]) == "3×10 | 60kg"
        assert _logged([8, 10, 12], targets=[8, 10, 12]) == "3×8 | 60kg"
        assert _logged([10, 9, 11], targets=[10, 9, 8]) == "3×10 - hit 11 on set 3 | 60kg"

    def test_a_reported_failure_past_the_target_stays_a_failure(self):
        assert _logged([10, ("fail", 12)]) == "2[1]×10 - failed at 12 on set 2 | 60kg"

    def test_skipped_line_is_unchanged(self):
        ex = ExerciseData("Bench Press", "60kg", False, [SetData(10, 14), SetData(10, 3, True)])
        group = Group(type="straight", rounds=2, rest=60, exercises=[ex], skipped=True)
        assert state.format_exercise_log(ex, group) == f"{'Bench Press':<25} (skipped) | 60kg"

    def test_extended_lines_still_parse_as_a_workout(self):
        """The log can be pasted back in as text input; the notes must not
        disturb the name, sets, reps or load."""
        for results in ([10, ("fail", 8), ("fail", 7)], [10, 10, 13], [12, 10, ("fail", 7)]):
            parsed = parse_exercise("Bench Press  " + _logged(results))
            assert (parsed.name, parsed.total_sets, parsed.reps, parsed.weight) == (
                "Bench Press", 3, 10, "60kg",
            )

    def test_exercise_without_sets_does_not_break_the_log(self):
        ex = ExerciseData("Bench Press", "", False, [])
        group = Group(type="straight", rounds=0, rest=60, exercises=[ex])
        assert state.format_exercise_log(ex, group) == f"{'Bench Press':<25} 0×0"


class TestRenderLog:
    def test_renders_context_then_every_exercise(self, fixture_cassette):
        cassette = fixture_cassette("straight")
        _mark_progress(cassette)
        lines = state.render_log(cassette).splitlines()

        assert lines[0] == f"{'Dead Hangs':<25} — (see notes)"
        assert lines[1] == f"{'Jumping Jacks':<25} 2×20 | bodyweight"
        assert lines[2].startswith(f"{'Goblet Squat':<25} 3[1]×10 - failed at 6 on set 2")
        assert lines[3] == f"{'Push-up':<25} (skipped) | bodyweight"
        assert len(lines) == 4


# ---------------------------------------------------------------------------
# save_log
# ---------------------------------------------------------------------------

class TestSaveLog:
    def test_appends_header_and_body(self, fixture_cassette):
        cassette = fixture_cassette("straight")
        _mark_progress(cassette)

        state.save_log(cassette)

        content = state.LOG_FILE.read_text()
        first_line = content.splitlines()[0]
        assert first_line.startswith("--- Straight Sets Day (Test Program) | ")
        assert first_line.endswith(" ---")
        assert state.render_log(cassette) in content
        assert content.endswith("\n\n")

    def test_second_save_appends_not_overwrites(self, fixture_cassette):
        cassette = fixture_cassette("straight")
        state.save_log(cassette)
        first = state.LOG_FILE.read_text()
        state.save_log(cassette)
        second = state.LOG_FILE.read_text()

        assert second.startswith(first)
        assert second.count("--- Straight Sets Day") == 2

    def test_defaults_title_and_omits_empty_program(self, straight_cassette):
        raw = straight_cassette()
        raw["meta"] = {}  # no title, no program
        cassette = load_cassette_from_dict(raw)

        state.save_log(cassette)

        header = state.LOG_FILE.read_text().splitlines()[0]
        assert header.startswith("--- Workout | ")
        assert "(" not in header


# ---------------------------------------------------------------------------
# Corrections, and the training time
# ---------------------------------------------------------------------------


class TestReplaceLog:
    @pytest.fixture
    def cassette(self, straight_cassette):
        c = load_cassette_from_dict(straight_cassette())
        for _, _, group in all_groups(c):
            for ex in group.exercises:
                for s in ex.sets:
                    s.actual_reps = s.reps
        return c

    def test_changes_only_its_own_entry(self, cassette):
        """Also when the same workout stands in the log twice."""
        first = state.save_log(cassette)
        entry = state.save_log(cassette)
        all_groups(cassette)[0][2].exercises[0].sets[0].actual_reps = 99
        corrected = state.replace_log(entry, cassette)
        text = state.LOG_FILE.read_text(encoding="utf-8")
        assert "hit 99 on set 1" in corrected
        assert corrected.split("\n")[0] == entry.split("\n")[0]
        assert text == first + corrected

    def test_appends_when_the_log_was_cleared(self, cassette):
        entry = state.save_log(cassette)
        state.LOG_FILE.unlink()
        assert state.replace_log(entry, cassette) == state.LOG_FILE.read_text(encoding="utf-8")


@pytest.mark.parametrize(("saved", "seconds"), [
    (None, 0), ({}, 0), ({"active_elapsed": 400, "session_elapsed": 900}, 400),
    ({"session_elapsed": 900}, 900),          # from before the training time was kept
    ({"session_elapsed": 9 * 3600}, 0),       # ... and left open overnight
    ({"active_elapsed": "?"}, 0), ({"active_elapsed": -5}, 0),
])
def test_saved_active_elapsed(saved, seconds):
    assert state.saved_active_elapsed(saved) == seconds
