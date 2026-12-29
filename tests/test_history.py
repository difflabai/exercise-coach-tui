"""Tests for the JSONL session history and end-of-session summary (rec. §7, PR D).

Covers: the record shape (full and partial), one appended line per session
(normal end, Ctrl-C stop, --only partial), durations measured on the player's
fake clock, corrupt-line resilience when reading, last-session-for-title
lookup, build_summary_table snapshots with and without a prior session, and
the queries built on the records: active duration, done-detection, last
performance and the training profile.

All hermetic: history.jsonl lands in tmp_path via conftest's isolated_state,
audio/TTS are recorded (no_audio), and every session is driven headlessly on
a FakeClock with ScriptedKeys.
"""

import json
from datetime import date
from io import StringIO

import pytest
from conftest import LEAVE, FakeClock, ScriptedKeys
from rich.console import Console

from exercise_coach import history
from exercise_coach.cassette import load_cassette_from_dict
from exercise_coach.player import play_cassette, play_only_group
from exercise_coach.ui import build_summary_table

# ---------------------------------------------------------------------------
# Helpers (cassette-dict builders mirroring test_player's)
# ---------------------------------------------------------------------------


def ex(name: str, reps: int = 10, timed: bool = False) -> dict:
    return {"name": name, "reps": reps, "timed": timed}


def group(*exercises: dict, rounds: int = 1, rest: int = 30) -> dict:
    return {"type": "straight", "rounds": rounds, "rest": rest, "exercises": list(exercises)}


def cassette(*groups: dict, title: str = "Test") -> dict:
    return {
        "version": "1.1",
        "meta": {"date": "2026-07-12", "title": title, "rest_default": 75},
        "phases": [{"type": "main", "groups": list(groups)}],
    }


def run_session(raw: dict, keys: list[str]) -> float:
    """play_cassette on a fresh parse of `raw`, with an Enter that leaves the
    finish screen; returns the elapsed fake time."""
    cass = load_cassette_from_dict(raw)
    clock = FakeClock()
    play_cassette(cass, now=clock.now, read_key=ScriptedKeys([*keys, *LEAVE]), sleep=clock.sleep)
    return clock.t - 1_000_000.0


def render(table) -> str:
    console = Console(file=StringIO(), width=80)
    console.print(table)
    return console.file.getvalue()


# ---------------------------------------------------------------------------
# build_record: the record shape
# ---------------------------------------------------------------------------


class TestBuildRecord:
    def make_played_cassette(self):
        """Two groups: Squat done once + failed once; Plank group skipped."""
        cass = load_cassette_from_dict(cassette(
            group(ex("Squat"), rounds=2),
            group(ex("Plank", reps=20, timed=True)),
            title="Shape Day",
        ))
        squat = cass.phases[0].groups[0].exercises[0]
        squat.sets[0].actual_reps = 10
        squat.sets[1].actual_reps = 6
        squat.sets[1].failure = True
        cass.phases[0].groups[1].skipped = True
        return cass

    def test_full_record_shape(self):
        record = history.build_record(
            self.make_played_cassette(), 123.4, {"Squat": 31},
            timestamp="2026-07-12T09:00:00",
        )
        assert record == {
            "schema_version": 1,
            "timestamp": "2026-07-12T09:00:00",
            "title": "Shape Day",
            "program": "",
            "partial": False,
            "matched_name": None,
            "duration_seconds": 123,
            "groups": [
                {"skipped": False, "exercises": [{"name": "Squat", "load": "", "sets": [
                    {"target": 10, "actual": 10, "failure": False, "timed": False},
                    {"target": 10, "actual": 6, "failure": True, "timed": False},
                ]}]},
                {"skipped": True, "exercises": [{"name": "Plank", "load": "", "sets": [
                    {"target": 20, "actual": None, "failure": False, "timed": True},
                ]}]},
            ],
            "paces": {"Squat": 31},
        }
        assert history.record_set_counts(record) == (1, 1, 1)  # done/skipped/failed

    def test_partial_record_has_only_the_played_group(self):
        record = history.build_record(
            self.make_played_cassette(), 60, {}, partial=True,
            matched_name="Plank", group_pos=(0, 1), timestamp="2026-07-12T09:00:00",
        )
        assert record["partial"] is True
        assert record["matched_name"] == "Plank"
        assert [e["name"] for g in record["groups"] for e in g["exercises"]] == ["Plank"]

    def test_optional_fields_are_added_only_when_known(self):
        cass = self.make_played_cassette()
        bare = history.build_record(cass, 100, {}, timestamp="2026-07-12T09:00:00")
        full = history.build_record(
            cass, 100, {}, timestamp="2026-07-12T09:00:00",
            active_seconds=80.6, cassette_hash="abc",
        )
        assert full == {**bare, "active_seconds": 81, "cassette_hash": "abc"}

    def test_load_is_recorded_per_exercise(self):
        cass = load_cassette_from_dict(cassette(
            group({**ex("Split Squat"), "load": "40 lbs"}, {**ex("Calf Raise"), "load": "BW"}),
        ))
        record = history.build_record(cass, 0, {})
        assert [e["load"] for e in record["groups"][0]["exercises"]] == ["40 lbs", "BW"]

    def test_timestamp_defaults_to_now_iso(self):
        from datetime import datetime
        record = history.build_record(self.make_played_cassette(), 0, {})
        # Parseable ISO, roughly now.
        stamp = datetime.fromisoformat(record["timestamp"])
        assert abs((datetime.now() - stamp).total_seconds()) < 60


# ---------------------------------------------------------------------------
# One appended line per session
# ---------------------------------------------------------------------------


class TestAppendPerSession:
    def test_full_session_appends_one_record_with_player_clock_duration(self, no_audio):
        raw = cassette(group(ex("Squat")), title="History Day")
        # transition, then a 10.0s set (40 empty reads x 0.25s), then done.
        run_session(raw, ["enter"] + [""] * 40 + ["enter"])

        records = history.read_records()
        assert len(records) == 1
        rec = records[0]
        assert rec["title"] == "History Day"
        assert rec["partial"] is False
        assert rec["duration_seconds"] == 10  # the fake clock, not time.time
        assert rec["groups"][0]["exercises"][0]["sets"] == [
            {"target": 10, "actual": 10, "failure": False, "timed": False},
        ]

    def test_two_sessions_append_two_records(self, no_audio):
        raw = cassette(group(ex("Squat")), title="Twice")
        run_session(raw, ["enter", "enter"])
        run_session(raw, ["enter"] + [""] * 20 + ["enter"])

        records = history.read_records()
        assert [r["title"] for r in records] == ["Twice", "Twice"]
        assert [r["duration_seconds"] for r in records] == [0, 5]

    def test_ctrl_c_still_appends_a_record_flagged_partial(self, no_audio):
        cass = load_cassette_from_dict(cassette(group(ex("Squat"), rounds=2), title="Cut Short"))
        clock = FakeClock()
        queue = ["enter"] + [""] * 8 + ["enter"]  # transition + a 2s set 1

        def read_key():
            if queue:
                return queue.pop(0)
            raise KeyboardInterrupt  # Ctrl-C during the rest

        with pytest.raises(KeyboardInterrupt):
            play_cassette(cass, now=clock.now, read_key=read_key, sleep=clock.sleep)

        records = history.read_records()
        assert len(records) == 1
        rec = records[0]
        # partial: an aborted session must never become the "vs last"
        # comparison baseline for the next full run of this title.
        assert rec["partial"] is True
        assert history.last_session_for_title("Cut Short") is None
        assert rec["duration_seconds"] == 2
        sets = rec["groups"][0]["exercises"][0]["sets"]
        assert sets[0]["actual"] == 10
        assert sets[1]["actual"] is None  # cut short: never recorded

    def test_prior_elapsed_backdates_the_session_clock(self, no_audio):
        """A Ctrl-Z/Ctrl-C resume re-enters play_cassette; prior_elapsed
        (the seconds already worked before the re-entry) must be included
        in the record's duration, not silently dropped."""
        cass = load_cassette_from_dict(cassette(group(ex("Squat")), title="Paused Day"))
        clock = FakeClock()
        keys = ScriptedKeys(["enter"] + [""] * 20 + ["enter", *LEAVE])  # 5s of play, finish
        play_cassette(
            cass, now=clock.now, read_key=keys, sleep=clock.sleep,
            prior_elapsed=60.0,
        )
        (rec,) = history.read_records()
        assert rec["duration_seconds"] == 65  # 60s before the pause + 5s now

    def test_prior_elapsed_reaches_the_ctrl_c_record_too(self, no_audio):
        cass = load_cassette_from_dict(cassette(group(ex("Squat"), rounds=2), title="Paused Cut"))
        clock = FakeClock()
        queue = ["enter"] + [""] * 8 + ["enter"]  # transition + a 2s set 1

        def read_key():
            if queue:
                return queue.pop(0)
            raise KeyboardInterrupt

        with pytest.raises(KeyboardInterrupt):
            play_cassette(
                cass, now=clock.now, read_key=read_key, sleep=clock.sleep,
                prior_elapsed=30.0,
            )
        (rec,) = history.read_records()
        assert rec["duration_seconds"] == 32

    def test_only_run_appends_a_partial_record(self, no_audio):
        cass = load_cassette_from_dict(cassette(
            group(ex("Squat")), group(ex("Row", reps=12)), title="Only Day",
        ))
        clock = FakeClock()
        keys = ScriptedKeys(["enter"] + [""] * 12 + ["enter"])  # one 3s Row set

        play_only_group(cass, 0, 1, "Row", now=clock.now, read_key=keys, sleep=clock.sleep)

        records = history.read_records()
        assert len(records) == 1
        rec = records[0]
        assert rec["partial"] is True
        assert rec["matched_name"] == "Row"
        assert rec["duration_seconds"] == 3
        # Only the played group, not the whole cassette.
        assert [e["name"] for g in rec["groups"] for e in g["exercises"]] == ["Row"]


# ---------------------------------------------------------------------------
# Reading: corrupt lines, missing file, last-session lookup
# ---------------------------------------------------------------------------


def append_line(text: str) -> None:
    path = history.history_file()
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a") as f:
        f.write(text + "\n")


def make_record(title: str, *, timestamp: str, duration: int = 100,
                partial: bool = False) -> dict:
    cass = load_cassette_from_dict(cassette(group(ex("Squat")), title=title))
    cass.phases[0].groups[0].exercises[0].sets[0].actual_reps = 10
    return history.build_record(
        cass, duration, {}, partial=partial,
        matched_name="Squat" if partial else None,
        group_pos=(0, 0) if partial else None, timestamp=timestamp,
    )


class TestReading:
    def test_missing_file_reads_empty(self):
        assert history.read_records() == []
        assert history.last_session_for_title("Anything") is None

    def test_corrupt_and_blank_lines_are_skipped(self):
        good1 = make_record("Good One", timestamp="2026-07-01T08:00:00")
        good2 = make_record("Good Two", timestamp="2026-07-02T08:00:00")
        append_line(json.dumps(good1))
        append_line("{truncated by a crash mid-wri")
        append_line("")
        append_line("not json at all")
        append_line("[1, 2]")  # valid JSON, but not a record object
        append_line(json.dumps(good2))

        records = history.read_records()
        assert [r["title"] for r in records] == ["Good One", "Good Two"]

    def test_undecodable_bytes_cost_only_their_own_line(self):
        append_line(json.dumps(make_record("Before", timestamp="2026-07-01T08:00:00")))
        with open(history.history_file(), "ab") as f:
            f.write(b'{"title": "\xc3\n')
        append_line(json.dumps(make_record("After", timestamp="2026-07-02T08:00:00")))
        assert [r["title"] for r in history.read_records()] == ["Before", "After"]

    def test_a_write_cut_short_does_not_swallow_the_next_record(self):
        history.append_record(make_record("Before", timestamp="2026-07-01T08:00:00"))
        with open(history.history_file(), "a") as f:
            f.write('{"title": "Cut sho')  # no newline: the process died here
        history.append_record(make_record("After", timestamp="2026-07-02T08:00:00"))
        history.append_record(make_record("Later", timestamp="2026-07-03T08:00:00"))
        assert [r["title"] for r in history.read_records()] == ["Before", "After", "Later"]

    def test_unwritable_history_never_raises(self, isolated_state):
        isolated_state.write_text("a file where the data dir belongs")
        history.append_record(make_record("Lost", timestamp="2026-07-01T08:00:00"))
        assert history.read_records() == []

    def test_last_session_picks_the_right_title_and_most_recent(self):
        history.append_record(make_record("Push Day", timestamp="2026-07-01T08:00:00", duration=100))
        history.append_record(make_record("Pull Day", timestamp="2026-07-02T08:00:00", duration=200))
        history.append_record(make_record("Push Day", timestamp="2026-07-03T08:00:00", duration=300))

        last = history.last_session_for_title("Push Day")
        assert last is not None
        assert (last["timestamp"], last["duration_seconds"]) == ("2026-07-03T08:00:00", 300)
        assert history.last_session_for_title("Leg Day") is None

    def test_last_session_ignores_partial_records(self):
        history.append_record(make_record("Push Day", timestamp="2026-07-01T08:00:00", duration=100))
        history.append_record(
            make_record("Push Day", timestamp="2026-07-02T08:00:00", duration=50, partial=True),
        )
        last = history.last_session_for_title("Push Day")
        assert last["duration_seconds"] == 100  # the full session, not the --only detour


# ---------------------------------------------------------------------------
# build_summary_table snapshots
# ---------------------------------------------------------------------------


class TestSummaryTable:
    def this_session_record(self) -> dict:
        """3 sets done, 1 failed, 1 skipped, 23m 41s."""
        cass = load_cassette_from_dict(cassette(
            group(ex("Squat"), rounds=2), group(ex("Row", reps=12), rounds=2),
            group(ex("Plank", reps=20, timed=True)),
            title="Push Day",
        ))
        for g in cass.phases[0].groups[:2]:
            for s in g.exercises[0].sets:
                s.actual_reps = s.reps
        row = cass.phases[0].groups[1].exercises[0]
        row.sets[1].actual_reps = 8
        row.sets[1].failure = True
        cass.phases[0].groups[2].skipped = True
        return history.build_record(cass, 23 * 60 + 41, {}, timestamp="2026-07-12T09:00:00")

    def test_a_long_title_is_not_cut(self):
        record = self.this_session_record() | {"title": "Upper body with a very long name indeed"}
        assert "Upper body with a very long name indeed" in " ".join(
            render(build_summary_table(record, None)).split())

    def test_without_a_prior_session_no_comparison_column(self):
        text = render(build_summary_table(self.this_session_record(), None))
        assert "Session summary — Push Day" in text
        assert "vs last" not in text
        rows = {tuple(line.split()) for line in text.splitlines()}
        for row in (("Total", "time", "23m", "41s"), ("Sets", "done", "3"),
                    ("Sets", "skipped", "1"), ("Sets", "failed", "1")):
            assert row in rows, text

    def test_with_a_prior_session_shows_deltas(self):
        previous = make_record("Push Day", timestamp="2026-07-05T18:30:00", duration=25 * 60)
        # previous: 1 set done, 0 skipped/failed, 25m 0s.
        text = render(build_summary_table(self.this_session_record(), previous))
        assert "vs last (2026-07-05)" in text
        assert "-1m 19s" in text  # 23m41s vs 25m00s
        assert "+2" in text       # 3 done vs 1
        # skipped/failed rows carry no delta — only time and done compare.
        lines = [line for line in text.splitlines() if "Sets skipped" in line]
        assert lines and lines[0].rstrip().endswith("1")

    def test_delta_signs(self):
        record = self.this_session_record()
        slower_less = make_record("Push Day", timestamp="2026-07-05T18:30:00", duration=20 * 60)
        text = render(build_summary_table(record, slower_less))
        assert "+3m 41s" in text  # this session took longer

    def test_full_session_prints_summary_and_compares_to_history(self, no_audio, capsys):
        """End to end: the first run prints a summary with no comparison
        column; a second run of the same title compares against it."""
        raw = cassette(group(ex("Squat")), title="E2E Day")
        run_session(raw, ["enter"] + [""] * 40 + ["enter"])
        out1 = capsys.readouterr().out
        assert "Session summary — E2E Day" in out1
        assert "vs last" not in out1

        run_session(raw, ["enter"] + [""] * 20 + ["enter"])
        out2 = capsys.readouterr().out
        assert "Session summary — E2E Day" in out2
        assert "vs last" in out2
        assert "-5s" in out2   # 5s vs 10s
        assert "+0" in out2    # same sets done

    def test_hand_mangled_previous_record_never_crashes_the_table(self):
        """A line in history.jsonl is user-editable JSON: a shape-mangled but
        parseable previous record must render as zeros, not crash the
        end-of-session summary."""
        mangled = {
            "title": "Push Day",
            "timestamp": 12345,               # not a string
            "duration_seconds": "twenty",     # not a number
            "groups": ["junk", {"exercises": [{"sets": [5, {"actual": 3}]}, "junk"]}],
        }
        assert history.record_set_counts(mangled) == (1, 0, 0)
        assert history.record_duration(mangled) == 0
        text = render(build_summary_table(self.this_session_record(), mangled))
        assert "vs last" in text
        assert "+23m 41s" in text  # delta against a 0s previous

    def test_resumed_completion_compares_to_the_real_previous_session(self, no_audio, capsys):
        """Ctrl-C then resume-to-completion: the summary must compare against
        the last *real* session with this title, not the abort stub."""
        history.append_record(make_record(
            "Abort Day", timestamp="2026-07-01T08:00:00", duration=500,
        ))
        cass = load_cassette_from_dict(cassette(group(ex("Squat"), rounds=2), title="Abort Day"))
        clock = FakeClock()
        queue = ["enter"] + [""] * 8 + ["enter"]  # set 1, then Ctrl-C in the rest

        def read_key():
            if queue:
                return queue.pop(0)
            raise KeyboardInterrupt

        with pytest.raises(KeyboardInterrupt):
            play_cassette(cass, now=clock.now, read_key=read_key, sleep=clock.sleep)
        capsys.readouterr()

        # Resume the same progressed cassette (what cli's resume flow does).
        clock2 = FakeClock()
        keys = ScriptedKeys(["enter"] + [""] * 8 + ["enter", "enter", *LEAVE])
        play_cassette(cass, now=clock2.now, read_key=keys, sleep=clock2.sleep)
        out = capsys.readouterr().out
        assert "vs last (2026-07-01)" in out  # the real session, not today's stub

    @pytest.mark.parametrize("mangled", [
        {"title": "Push Day", "groups": None},
        {"title": "Push Day", "groups": 5},
        {"title": "Push Day", "groups": [{"exercises": None}]},
        {"title": "Push Day", "groups": [{"exercises": 7}]},
        {"title": "Push Day", "groups": [{"exercises": [{"sets": None}]}]},
        {"title": "Push Day", "groups": [{"exercises": [{"sets": 3}]}]},
    ])
    def test_non_list_containers_never_crash_the_table(self, mangled):
        """Wrong-typed *containers* (null/number where a list belongs — a
        natural hand-edit, since the schema uses null for other fields) must
        count as zeros, not TypeError at 'Workout complete!'."""
        assert history.record_set_counts(mangled) == (0, 0, 0)
        text = render(build_summary_table(self.this_session_record(), mangled))
        assert "vs last" in text

    def test_ctrl_c_and_only_runs_print_no_summary(self, no_audio, capsys):
        cass = load_cassette_from_dict(cassette(group(ex("Squat")), title="No Summary"))
        clock = FakeClock()
        keys = ScriptedKeys(["enter"] + [""] * 8 + ["enter"])
        play_only_group(cass, 0, 0, "Squat", now=clock.now, read_key=keys, sleep=clock.sleep)
        assert "Session summary" not in capsys.readouterr().out

        cass2 = load_cassette_from_dict(cassette(group(ex("Squat"), rounds=2), title="No Summary"))
        clock2 = FakeClock()

        def read_key():
            raise KeyboardInterrupt

        with pytest.raises(KeyboardInterrupt):
            play_cassette(cass2, now=clock2.now, read_key=read_key, sleep=clock2.sleep)
        assert "Session summary" not in capsys.readouterr().out


# ---------------------------------------------------------------------------
# Queries over the records
# ---------------------------------------------------------------------------


def played(
    *exercises: tuple, day: str = "2026-07-01", partial: bool = False, **extra,
) -> dict:
    """A record as written to disk. Each exercise is (name, load, [reps...]);
    a rep count of None is a set that was never recorded."""
    return {
        "schema_version": 1, "timestamp": f"{day}T08:00:00", "title": "Sample Day",
        "partial": partial, "matched_name": None,
        "groups": [
            {"skipped": False, "exercises": [{"name": name, "load": load, "sets": [
                {"target": 10, "actual": r, "failure": False, "timed": False} for r in reps
            ]}]}
            for name, load, reps in exercises
        ],
        **extra,
    }


SQUAT = ("Squat", "24kg", [10])

# Lines a hand edit or an interrupted write can leave behind: valid JSON
# objects with the wrong things inside.
MANGLED = [
    {},
    {"timestamp": None, "groups": None},
    {"timestamp": 12345, "groups": ["junk", {"exercises": [None, {"sets": [5]}]}]},
    {"timestamp": "yesterday", "groups": [{"exercises": [{"name": 7, "sets": [{"actual": 3}]}]}]},
    {"timestamp": "2026-07-01T08:00:00", "cassette_hash": ["x"], "groups": [
        {"exercises": [{"name": "Squat", "load": 5, "sets": [{"actual": "ten"}, {"actual": True}]}]},
    ]},
]


class TestActiveDuration:
    def test_active_seconds_win_over_the_wall_clock(self):
        record = {"duration_seconds": 40_000, "active_seconds": 2400}
        assert history.record_active_duration(record) == 2400
        assert history.record_duration(record) == 40_000

    def test_old_records_fall_back_to_a_believable_wall_clock(self):
        assert history.record_active_duration({"duration_seconds": 2700}) == 2700
        limit = history.MAX_WALL_SECONDS
        assert history.record_active_duration({"duration_seconds": limit}) == limit

    @pytest.mark.parametrize("record", [
        {"duration_seconds": 14 * 3600},  # left open overnight
        {"duration_seconds": -30},
        {"duration_seconds": "long"},
        {},
    ])
    def test_unknown_is_zero(self, record):
        assert history.record_active_duration(record) == 0

    @pytest.mark.parametrize("bad", [0, -5, None, True, "50m", float("nan"), float("inf")])
    def test_a_useless_active_value_falls_back_too(self, bad):
        assert history.record_active_duration(
            {"active_seconds": bad, "duration_seconds": 1800}) == 1800


class TestDoneDetection:
    def test_a_paste_matches_the_downloaded_file(self):
        data = {"version": "1.2", "meta": {"title": "Über – Day"}, "phases": []}
        compact = history.content_hash(json.dumps(data))
        assert history.content_hash(json.dumps(data, indent=2, ensure_ascii=False)) == compact
        assert history.content_hash("\ufeff" + json.dumps(data, indent=4) + "\r\n\n") == compact

    def test_any_changed_value_is_another_workout(self):
        assert history.content_hash('{"reps": 10}') != history.content_hash('{"reps": 11}')

    def test_text_workouts_ignore_only_line_noise(self):
        text = history.content_hash("Squat 3x10 | 24kg\nRow 3x8")
        assert history.content_hash("Squat 3x10 | 24kg  \r\nRow 3x8\r\n") == text
        assert history.content_hash("Squat 3x10 | 24kg\nRow 3x9") != text

    @pytest.mark.parametrize("text", ["", "{broken", "[" * 100_000, '"\\ud800"', "\ud800"])
    def test_every_text_has_a_hash(self, text):
        assert len(history.content_hash(text)) == 64

    def test_completed_hashes_lists_only_finished_workouts(self):
        history.append_record(played(SQUAT, cassette_hash="done"))
        history.append_record(played(SQUAT, cassette_hash="aborted", partial=True))
        history.append_record(played(SQUAT))  # from before hashes were stored
        assert history.completed_hashes() == {"done"}

    def test_finishing_after_an_abort_counts_as_done(self):
        records = [
            played(SQUAT, cassette_hash="a", partial=True), played(SQUAT, cassette_hash="a"),
        ]
        assert history.completed_hashes(records=records) == {"a"}

    def test_no_history_and_mangled_records(self):
        assert history.completed_hashes() == set()
        assert history.completed_hashes(records=MANGLED) == set()


class TestLastPerformance:
    def test_most_recent_session_with_the_exercise(self):
        history.append_record(played(("Row", "50 lbs", [8, 8]), day="2026-07-01"))
        history.append_record(played(("Row", "55 lbs", [9, 9, 7]), day="2026-07-08"))
        history.append_record(played(SQUAT, day="2026-07-10"))
        assert history.last_performance("Row") == history.LastPerformance(
            date=date(2026, 7, 8), load="55 lbs", sets=(9, 9, 7),
        )
        assert history.last_performance("Curl") is None

    def test_no_history(self):
        assert history.last_performance("Row") is None

    def test_name_ignores_case_and_spacing_but_nothing_else(self):
        records = [played(("DB  Row", "50 lbs", [8]))]
        assert history.last_performance(" db row ", records=records) is not None
        assert history.last_performance("DB Row (feeler)", records=records) is None

    def test_sessions_where_it_was_never_done_are_passed_over(self):
        records = [
            played(("Row", "50 lbs", [8, 8]), day="2026-07-01"),
            played(("Row", "55 lbs", [None, None]), day="2026-07-08"),  # skipped that day
        ]
        assert history.last_performance("Row", records=records).load == "50 lbs"

    def test_only_recorded_sets_are_listed(self):
        records = [played(("Row", "50 lbs", [8, None, 6]))]
        assert history.last_performance("Row", records=records).sets == (8, 6)

    def test_a_warmup_feeler_does_not_hide_the_working_sets(self):
        record = played(("Row", "20 lbs", [8]), ("Squat", "", [10]), ("Row", "55 lbs", [9, 9]))
        last = history.last_performance("Row", records=[record])
        assert (last.load, last.sets) == ("55 lbs", (9, 9))

    def test_the_session_being_resumed_is_not_last_time(self):
        records = [
            played(("Row", "50 lbs", [8, 8]), day="2026-07-01", cassette_hash="old"),
            played(("Row", "55 lbs", [9]), day="2026-07-08", partial=True, cassette_hash="now"),
        ]
        last = history.last_performance("Row", records=records, current_hash="now")
        assert last.load == "50 lbs"
        # Any other aborted run is a real earlier performance.
        assert history.last_performance("Row", records=records).load == "55 lbs"

    def test_repeating_a_workout_or_an_only_run_still_counts(self):
        """Same file, but a session of its own: finished, or an --only detour."""
        finished = played(("Row", "50 lbs", [8]), cassette_hash="now")
        only = played(("Row", "55 lbs", [9]), cassette_hash="now", partial=True)
        only["matched_name"] = "Row"
        for record in (finished, only):
            assert history.last_performance("Row", records=[record], current_hash="now")

    def test_real_records_round_trip_including_holds_and_beaten_targets(self):
        cass = load_cassette_from_dict(cassette(
            group({**ex("Row", 9), "load": "55 lbs"}, rounds=2),
            group(ex("Plank", 30, timed=True)),
        ))
        row, plank = (g.exercises[0] for g in cass.phases[0].groups)
        row.sets[0].actual_reps, row.sets[1].actual_reps = 9, 12
        plank.sets[0].actual_reps = 30
        history.append_record(history.build_record(cass, 60, {}, timestamp="2026-07-12T09:00:00"))
        assert history.last_performance("Row") == history.LastPerformance(
            date(2026, 7, 12), "55 lbs", (9, 12), timed=False)
        assert history.last_performance("Plank") == history.LastPerformance(
            date(2026, 7, 12), "", (30,), timed=True)

    def test_records_from_before_loads_were_stored(self):
        record = played(("Row", "", [8]))
        del record["groups"][0]["exercises"][0]["load"]
        assert history.last_performance("Row", records=[record]).load == ""

    def test_mangled_records_are_passed_over(self):
        good = played(("Row", "50 lbs", [8]))
        assert history.last_performance("Row", records=[good, *MANGLED]).load == "50 lbs"
        assert history.last_performance("Squat", records=MANGLED) is None
        undated = history.last_performance("7", records=MANGLED)
        assert (undated.date, undated.sets) == (None, (3,))


class TestTrainingProfile:
    TODAY = date(2026, 7, 15)  # a Wednesday; the week began on Monday the 13th

    def profile(self, *days: str, today: date = TODAY) -> tuple:
        return history.training_profile(today, records=[played(SQUAT, day=d) for d in days])

    def test_no_history(self):
        assert history.training_profile(self.TODAY) == (0, 0, 0)

    def test_reads_the_file_and_names_its_fields(self):
        history.append_record(played(SQUAT, day="2026-07-13"))
        profile = history.training_profile(self.TODAY)
        assert (profile.sessions, profile.sessions_this_week, profile.week_streak) == (1, 1, 1)

    def test_consecutive_weeks(self):
        assert self.profile("2026-06-30", "2026-07-08", "2026-07-13", "2026-07-15") == (4, 2, 3)

    def test_a_week_runs_monday_to_sunday(self):
        assert self.profile("2026-07-12") == (1, 0, 1)
        assert self.profile("2026-07-13", today=date(2026, 7, 19)) == (1, 1, 1)

    def test_this_week_still_empty_keeps_the_streak(self):
        assert self.profile("2026-07-01", "2026-07-08") == (2, 0, 2)

    def test_a_missed_week_ends_the_streak(self):
        assert self.profile("2026-06-23", "2026-07-08", "2026-07-14") == (3, 1, 2)
        assert self.profile("2026-06-23", "2026-06-30") == (2, 0, 0)

    def test_streak_crosses_the_new_year(self):
        days = ("2026-12-21", "2026-12-31", "2027-01-05")
        assert self.profile(*days, today=date(2027, 1, 6)) == (3, 1, 3)

    def test_one_day_counts_once(self):
        """Stopped, resumed to the end, then an --only detour."""
        only = played(SQUAT, day="2026-07-14", partial=True)
        only["matched_name"] = "Squat"
        records = [
            played(SQUAT, day="2026-07-14", partial=True), played(SQUAT, day="2026-07-14"), only,
        ]
        assert history.training_profile(self.TODAY, records=records) == (1, 1, 1)

    def test_a_partial_day_counts_once_a_set_was_done(self):
        done = played(SQUAT, day="2026-07-14", partial=True)
        empty = played(("Squat", "24kg", [None]), day="2026-07-15", partial=True)
        assert history.training_profile(self.TODAY, records=[done, empty]) == (1, 1, 1)

    def test_file_order_and_future_days_do_not_matter(self):
        assert self.profile("2026-07-14", "2026-07-01", "2027-01-01", "2026-07-08") == (3, 1, 3)

    def test_mangled_records_are_passed_over(self):
        records = [*MANGLED, played(SQUAT, day="2026-07-14")]
        assert history.training_profile(self.TODAY, records=records) == (1, 1, 1)


class TestReplaceRecord:
    def test_keeps_its_place(self):
        old, other = {"title": "A", "n": 1}, {"title": "B"}
        history.append_record(old)
        history.append_record(other)
        assert history.replace_record(old, {"title": "A", "n": 2})
        assert history.read_records() == [{"title": "A", "n": 2}, other]

    def test_appends_when_it_is_gone(self):
        assert history.replace_record({"title": "A"}, {"title": "A", "n": 2})
        assert history.read_records() == [{"title": "A", "n": 2}]
