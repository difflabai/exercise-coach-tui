"""Tests for finding, watching for, and pasting workouts.

Hermetic: every directory is under tmp_path (HOME included, because the
default search path is ~/Downloads), file ages are set with os.utime, and
the Watcher runs on a fake clock."""

import builtins
import datetime as dt
import json
import os
import sys
import time
import types

import pytest

from exercise_coach import history, inbox, settings, state
from exercise_coach.cassette import parse_input
from exercise_coach.inbox import (
    Candidate,
    Watcher,
    cassette_dirs,
    find_cassettes,
    looks_like_cassette,
    pick_today,
    read_paste,
    read_paste_or_enter,
    read_yes_or_paste,
)

TODAY = dt.date(2026, 3, 21)
NOW = time.time()


def cassette(title="Upper A", date="2026-03-21", **overrides) -> dict:
    data = {
        "version": "1.2",
        "meta": {"date": date, "title": title, "rest_default": 90},
        "phases": [{"type": "main", "groups": [{
            "type": "straight", "rounds": 2,
            "exercises": [{"name": "Row", "load": "50 lbs", "timed": False,
                           "sets": [{"reps": 8}, {"reps": 8}]}],
        }]}],
        "voice": {},
    }
    return data | overrides


def with_group(**overrides) -> dict:
    data = cassette()
    data["phases"][0]["groups"][0].update(overrides)
    return data


def write(path, data, age=0.0):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(data if isinstance(data, str) else json.dumps(data), encoding="utf-8")
    os.utime(path, (NOW - age, NOW - age))
    return path


@pytest.fixture(autouse=True)
def home(monkeypatch, tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    return home


@pytest.fixture
def downloads(tmp_path):
    path = tmp_path / "dl"
    path.mkdir()
    return path


def titles(candidates) -> list[str]:
    return [c.title for c in candidates]


# ---------------------------------------------------------------------------
# cassette_dirs
# ---------------------------------------------------------------------------


class TestCassetteDirs:
    def test_defaults_to_downloads_and_the_data_dir_inbox(self, home):
        assert cassette_dirs() == [home / "Downloads", state.DATA_DIR / "inbox"]

    def test_config_replaces_the_defaults_and_expands_home(self, home):
        settings.save_data({"cassette_dirs": ["~/workouts", "/srv/drop"]})
        assert [str(p) for p in cassette_dirs()] == [str(home / "workouts"), "/srv/drop"]

    def test_a_single_string_is_accepted(self, home):
        settings.save_data({"cassette_dirs": "~/workouts"})
        assert cassette_dirs() == [home / "workouts"]

    def test_an_empty_list_turns_discovery_off(self):
        settings.save_data({"cassette_dirs": []})
        assert cassette_dirs() == []
        assert find_cassettes() == []

    @pytest.mark.parametrize("value", [7, True, "", [3, " "]])
    def test_an_unusable_value_falls_back_to_the_defaults(self, home, value):
        settings.save_data({"cassette_dirs": value})
        assert cassette_dirs()[0] == home / "Downloads"


# ---------------------------------------------------------------------------
# looks_like_cassette
# ---------------------------------------------------------------------------


class TestLooksLikeCassette:
    def test_accepts_a_cassette(self):
        assert looks_like_cassette(cassette())

    def test_accepts_a_cassette_without_timed_or_explicit_sets(self):
        assert looks_like_cassette(with_group(exercises=[{"name": "Plank", "reps": 30}]))

    def test_accepts_a_cooldown_with_no_groups(self):
        data = cassette()
        data["phases"].append({"type": "cooldown", "voice_intro": "Stretch."})
        assert looks_like_cassette(data)

    @pytest.mark.parametrize("data", [
        None, [], "phases", {}, {"phases": []},
        {"meta": {}, "phases": []},
        {"meta": {}, "phases": None},
        {"meta": {}, "phases": ["plan", "build"]},
        {"meta": {}, "phases": {"one": 1}},
        {"meta": {}, "phases": [{"name": "Discovery", "tasks": []}]},
        {"meta": {}, "phases": [{"groups": [{"name": "Team"}]}]},
        cassette(meta=None),
        cassette(voice=None),
    ])
    def test_rejects_other_json(self, data):
        assert not looks_like_cassette(data)

    @pytest.mark.parametrize("group", [
        {"rounds": "two"}, {"rounds": 0}, {"rounds": True}, {"rounds": 10**12},
        {"rest": "90s"},
        {"exercises": [{"load": "BW", "sets": [{"reps": 5}]}]},
        {"exercises": [{"name": " ", "sets": [{"reps": 5}]}]},
        {"exercises": [{"name": "Row", "sets": [{"reps": "AMRAP"}]}]},
        {"exercises": [{"name": "Row", "sets": [{"reps": -1}]}]},
        {"exercises": [{"name": "Row", "sets": [{}]}]},
        {"exercises": [{"name": "Row", "sets": 3}]},
    ])
    def test_rejects_groups_the_player_cannot_play(self, group):
        assert not looks_like_cassette(with_group(**group))

    @pytest.mark.parametrize("rest", ["1e999", "NaN", "1" + "0" * 30, "-1", "true"])
    def test_rejects_a_rest_nobody_can_count_down(self, rest):
        text = json.dumps(with_group(rest=12345)).replace("12345", rest)
        assert not looks_like_cassette(json.loads(text))
        text = json.dumps(cassette()).replace('"rest_default": 90', f'"rest_default": {rest}')
        assert not looks_like_cassette(json.loads(text))

    def test_accepts_what_the_loader_can_put_right(self):
        assert looks_like_cassette(with_group(
            rest=1.5, voice_round_complete=None,
            exercises=[{"name": "Row", "load": 50, "tempo": 3110, "reps": 8}],
        ))


# ---------------------------------------------------------------------------
# find_cassettes
# ---------------------------------------------------------------------------


class TestFindCassettes:
    def test_reads_every_field(self, downloads):
        path = write(downloads / "2026-03-21.json", cassette("Upper A"), age=60)
        [found] = find_cassettes([downloads])
        assert found == Candidate(
            path=path, title="Upper A", date=TODAY, mtime=path.stat().st_mtime,
            content_hash=history.content_hash(path.read_text()), done=False,
        )

    def test_hash_matches_the_source_the_player_holds(self, downloads):
        path = downloads / "crlf.json"
        path.write_bytes(json.dumps(cassette(), indent=1).replace("\n", "\r\n").encode())
        played, _ = parse_input(path.read_text(encoding="utf-8"), 75)
        [found] = find_cassettes([downloads])
        assert found.content_hash == history.content_hash(played._source)

    def test_newest_first_across_directories(self, downloads, tmp_path):
        other = tmp_path / "other"
        write(downloads / "a.json", cassette("Oldest"), age=300)
        write(other / "b.json", cassette("Middle"), age=200)
        write(downloads / "c.json", cassette("Newest"), age=100)
        assert titles(find_cassettes([downloads, other])) == ["Newest", "Middle", "Oldest"]

    def test_searches_the_configured_directories_by_default(self, home):
        write(home / "Downloads" / "a.json", cassette("From downloads"), age=10)
        write(state.DATA_DIR / "inbox" / "b.json", cassette("From inbox"), age=20)
        assert titles(find_cassettes()) == ["From downloads", "From inbox"]

    def test_marks_done_workouts(self, downloads):
        write(downloads / "a.json", cassette("Done one"), age=1)
        write(downloads / "b.json", cassette("Open one"), age=2)
        [done, _] = find_cassettes([downloads])
        found = find_cassettes([downloads], done_hashes={done.content_hash})
        assert [(c.title, c.done) for c in found] == [("Done one", True), ("Open one", False)]

    def test_a_repeated_download_is_listed_once(self, downloads):
        write(downloads / "day.json", cassette(), age=50)
        newest = write(downloads / "day (1).json", cassette(), age=10)
        assert [c.path for c in find_cassettes([downloads])] == [newest]

    def test_same_directory_twice_lists_files_once(self, downloads, tmp_path):
        write(downloads / "a.json", cassette())
        link = tmp_path / "link"
        link.symlink_to(downloads)
        assert len(find_cassettes([downloads, downloads, link])) == 1

    def test_only_top_level_json_files(self, downloads):
        write(downloads / "sub" / "deep.json", cassette())
        write(downloads / "notes.txt", cassette())
        write(downloads / ".hidden.json", cassette())
        (downloads / "folder.json").mkdir()
        write(downloads / "UPPER.JSON", cassette("Kept"))
        assert titles(find_cassettes([downloads])) == ["Kept"]

    def test_a_pipe_is_never_opened(self, downloads):
        os.mkfifo(downloads / "pipe.json")
        assert find_cassettes([downloads]) == []

    def test_partial_downloads_are_ignored(self, downloads):
        text = json.dumps(cassette())
        write(downloads / "a.json.crdownload", text)
        write(downloads / "b.json.part", text)
        write(downloads / "b.json", "")
        write(downloads / "c.json", text[:-10])
        assert find_cassettes([downloads]) == []

    def test_a_file_that_changes_while_being_read_is_skipped(self, downloads, monkeypatch):
        path = write(downloads / "a.json", cassette(), age=30)
        listed = path.stat()
        write(path, cassette("Rewritten"), age=5)
        assert inbox._read_candidate(path, listed, frozenset()) is None

    @pytest.mark.parametrize("content", [
        b"not json", b"[1, 2]", b'{"phases": [1, 2]}', b'\xff\xfe"phases"', b"null",
        b'{"phases": ' + b"[" * 100_000,
    ])
    def test_unreadable_content_is_skipped(self, downloads, content):
        (downloads / "bad.json").write_bytes(content)
        write(downloads / "good.json", cassette("Good"))
        assert titles(find_cassettes([downloads])) == ["Good"]

    def test_missing_and_non_directories_are_skipped(self, downloads, tmp_path):
        write(downloads / "a.json", cassette())
        file = write(tmp_path / "plain", "x")
        assert len(find_cassettes([tmp_path / "missing", file, downloads])) == 1

    def test_a_dangling_link_does_not_hide_its_neighbours(self, downloads):
        (downloads / "gone.json").symlink_to(downloads / "nowhere.json")
        write(downloads / "a.json", cassette())
        assert len(find_cassettes([downloads])) == 1

    def test_oversized_files_are_skipped(self, downloads):
        write(downloads / "big.json", cassette(padding="x" * inbox.MAX_FILE_BYTES))
        assert find_cassettes([downloads]) == []

    def test_age_limit(self, downloads):
        write(downloads / "old.json", cassette("Old"), age=15 * 86400)
        write(downloads / "recent.json", cassette("Recent"), age=13 * 86400)
        assert titles(find_cassettes([downloads], now=NOW)) == ["Recent"]
        assert titles(find_cassettes([downloads], max_age_days=30, now=NOW)) == ["Recent", "Old"]

    def test_opens_only_the_newest_files(self, downloads, monkeypatch):
        monkeypatch.setattr(inbox, "MAX_FILES", 2)
        for i in range(4):
            write(downloads / f"{i}.json", cassette(f"Day {i}"), age=i)
        assert titles(find_cassettes([downloads])) == ["Day 0", "Day 1"]

    def test_loader_warnings_are_not_printed(self, downloads, capsys):
        noisy = with_group(rounds=4) | {"version": "9.9"}
        write(downloads / "a.json", noisy)
        assert len(find_cassettes([downloads])) == 1
        assert capsys.readouterr() == ("", "")

    def test_scanning_writes_nothing(self, downloads, isolated_state):
        write(downloads / "a.json", cassette())
        find_cassettes([downloads])
        find_cassettes()
        assert [p.name for p in downloads.iterdir()] == ["a.json"]
        assert not isolated_state.exists()

    @pytest.mark.parametrize("title, shown", [
        ("  Upper\n A ", "Upper A"), ("\x1b[31mRed", "[31mRed"), ("", "day-1"), (None, "day-1"),
        (5, "day-1"),
    ])
    def test_titles_are_one_printable_line(self, downloads, title, shown):
        write(downloads / "day-1.json", cassette(title))
        assert titles(find_cassettes([downloads])) == [shown]

    @pytest.mark.parametrize("date, parsed", [
        ("2026-03-21", TODAY), ("2026-03-21T06:30:00Z", TODAY), (" 2026-03-21 ", TODAY),
        ("March 21", None), ("", None), (None, None), (20260321, None),
    ])
    def test_dates(self, downloads, date, parsed):
        write(downloads / "a.json", cassette(date=date))
        assert [c.date for c in find_cassettes([downloads])] == [parsed]


# ---------------------------------------------------------------------------
# pick_today
# ---------------------------------------------------------------------------


def candidate(title, date=TODAY, mtime=0.0, done=False) -> Candidate:
    return Candidate(inbox.Path(f"/x/{title}.json"), title, date, mtime, title, done)


class TestPickToday:
    def test_newest_of_todays_workouts(self):
        found = [candidate("early", mtime=1), candidate("late", mtime=2)]
        assert pick_today(found, TODAY).title == "late"

    def test_todays_date_beats_a_newer_file(self):
        tomorrow = candidate("tomorrow", TODAY + dt.timedelta(days=1), mtime=9)
        assert pick_today([tomorrow, candidate("today", mtime=1)], TODAY).title == "today"

    def test_done_workouts_are_passed_over(self):
        found = [candidate("done", mtime=2, done=True), candidate("open", mtime=1)]
        assert pick_today(found, TODAY).title == "open"

    @pytest.mark.parametrize("found", [
        [],
        [candidate("yesterday", TODAY - dt.timedelta(days=1), mtime=9)],
        [candidate("undated", None, mtime=9)],
        [candidate("done", done=True)],
    ])
    def test_never_settles_for_anything_else(self, found):
        assert pick_today(found, TODAY) is None


# ---------------------------------------------------------------------------
# Watcher
# ---------------------------------------------------------------------------


class Watch:
    """A Watcher on a fake clock; scan() advances one full interval."""

    def __init__(self, dirs, **kwargs):
        self.now = 0.0
        self.watcher = Watcher(dirs, clock=lambda: self.now, today=lambda: TODAY, **kwargs)

    def scan(self):
        self.now += 1.0
        return self.watcher.poll()

    def scans(self, n=5) -> list[str]:
        return [c.title for c in (self.scan() for _ in range(n)) if c]


class TestWatcher:
    def test_reports_todays_workout_at_once_and_only_once(self, downloads):
        write(downloads / "a.json", cassette("Today"), age=60)
        watch = Watch([downloads])
        assert watch.watcher.poll().title == "Today"
        assert watch.watcher.poll() is None
        assert watch.scans() == []

    def test_other_files_present_at_start_are_not_news(self, downloads):
        write(downloads / "old.json", cassette("Yesterday", "2026-03-20"), age=60)
        write(downloads / "undated.json", cassette("Undated", None), age=60)
        done = write(downloads / "done.json", cassette("Done"), age=60)
        done_hash = history.content_hash(done.read_text())
        assert Watch([downloads], done_hashes={done_hash}).scans() == []

    def test_reports_a_new_file_once(self, downloads):
        watch = Watch([downloads])
        assert watch.scans() == []
        path = write(downloads / "a.json", cassette("Arrived", "2026-03-20"))
        assert watch.scan() is None  # seen, not yet known to be stable
        found = watch.scan()
        assert (found.title, found.path, found.done) == ("Arrived", path, False)
        assert watch.scans() == []

    def test_an_old_modification_time_does_not_hide_an_arrival(self, downloads):
        watch = Watch([downloads])
        write(downloads / "a.json", cassette("Moved in"), age=60 * 86400)
        assert watch.scans() == ["Moved in"]

    def test_waits_for_a_growing_file_to_hold_still(self, downloads):
        text = json.dumps(cassette("Slow"))
        watch = Watch([downloads])
        for size, age in ((1, 9), (100, 8), (200, 7), (len(text), 6)):
            write(downloads / "a.json", text[:size], age=age)
            assert watch.scan() is None
        assert watch.scan().title == "Slow"

    def test_a_stalled_download_is_reported_when_it_finishes(self, downloads):
        text = json.dumps(cassette("Stalled"))
        path = write(downloads / "a.json", text[:100], age=9)
        watch = Watch([downloads])
        assert watch.scans() == []
        write(path, text, age=5)
        assert watch.scans() == ["Stalled"]

    def test_browser_rename_is_reported_under_the_final_name(self, downloads):
        watch = Watch([downloads])
        part = write(downloads / "a.json.crdownload", cassette("Renamed"))
        assert watch.scans() == []
        part.rename(downloads / "a.json")
        assert watch.scans() == ["Renamed"]

    def test_reports_changed_content_but_not_a_touch(self, downloads):
        path = write(downloads / "a.json", cassette("First"), age=60)
        watch = Watch([downloads])
        assert watch.scans() == ["First"]
        os.utime(path, (NOW - 30, NOW - 30))
        assert watch.scans() == []
        write(path, cassette("Second"), age=10)
        assert watch.scans() == ["Second"]

    def test_a_done_workout_downloaded_again_is_flagged(self, downloads):
        text = json.dumps(cassette("Again"))
        watch = Watch([downloads], done_hashes={history.content_hash(text)})
        write(downloads / "a.json", text)
        watch.scan()
        assert watch.scan().done is True

    def test_several_arrivals_come_one_per_poll_with_today_first(self, downloads):
        watch = Watch([downloads])
        write(downloads / "1.json", cassette("Tomorrow", "2026-03-22"), age=1)
        write(downloads / "2.json", cassette("Today"), age=2)
        write(downloads / "3.json", cassette("Yesterday", "2026-03-20"), age=3)
        assert watch.scans() == ["Today", "Tomorrow", "Yesterday"]

    def test_ignores_files_that_are_not_workouts(self, downloads):
        watch = Watch([downloads])
        write(downloads / "report.json", {"meta": {}, "phases": ["alpha", "beta"]})
        write(downloads / "broken.json", "{")
        assert watch.scans() == []

    def test_a_directory_may_appear_later(self, tmp_path):
        watch = Watch([tmp_path / "later"])
        assert watch.scans() == []
        write(tmp_path / "later" / "a.json", cassette("Late"))
        assert watch.scans() == ["Late"]

    def test_frequent_polls_do_not_touch_the_disk(self, downloads, monkeypatch):
        scans = []
        real = inbox._json_files
        monkeypatch.setattr(inbox, "_json_files", lambda dirs: scans.append(1) or real(dirs))
        watch = Watch([downloads], interval=1.0)
        for i in range(40):  # two seconds at 20 fps
            watch.now = i / 20
            watch.watcher.poll()
        assert len(scans) == 2  # the start, and one interval later

    def test_watches_the_configured_directories_by_default(self, home):
        watch = Watch(None)
        write(home / "Downloads" / "a.json", cassette("Default"))
        assert watch.scans() == ["Default"]


# ---------------------------------------------------------------------------
# read_paste
# ---------------------------------------------------------------------------


class Typist:
    """input() stand-in: hands out lines, then EOF, and knows what is left."""

    def __init__(self, text: str):
        self.left = text.split("\n")

    def __call__(self) -> str:
        if not self.left:
            raise EOFError
        return self.left.pop(0)


class TestReadline:
    def test_the_users_key_bindings_stay_out_of_it(self, monkeypatch):
        """With Tab bound to completion a pasted tab would not arrive."""
        monkeypatch.setenv("INPUTRC", "/somewhere/inputrc")
        read = []
        real_import = builtins.__import__

        def importing(name, *args, **kwargs):
            if name == "readline":
                read.append(os.environ["INPUTRC"])
                return types.SimpleNamespace()
            return real_import(name, *args, **kwargs)

        monkeypatch.setattr(builtins, "__import__", importing)
        assert inbox._plain_readline() is not None
        assert read == [os.devnull]
        assert os.environ["INPUTRC"] == "/somewhere/inputrc"
        monkeypatch.delenv("INPUTRC")
        inbox._plain_readline()
        assert "INPUTRC" not in os.environ

    def test_a_python_without_readline(self, monkeypatch):
        monkeypatch.setitem(sys.modules, "readline", None)
        assert inbox._plain_readline() is None
        inbox._allow_long_lines()


class TestReadPasteJson:
    def test_finishes_at_the_closing_brace_without_another_line(self):
        text = json.dumps(cassette(), indent=2)
        typist = Typist(text + "\nnext prompt")
        assert read_paste(input_fn=typist) == text
        assert typist.left == ["next prompt"]

    def test_a_single_line_object(self):
        text = json.dumps(cassette())
        typist = Typist(text + "\nrest")
        assert read_paste(input_fn=typist) == text
        assert typist.left == ["rest"]

    def test_blank_lines_inside_are_kept(self):
        text = json.dumps(cassette(), indent=2).replace("\n", "\n\n")
        text = text.replace("{\n\n", "{\n\n\n", 1)
        assert read_paste(input_fn=Typist(text)) == text

    def test_braces_and_quotes_inside_strings_do_not_count(self):
        text = json.dumps(cassette('Say "}" and \\ then {'), indent=2)
        typist = Typist(text + "\nrest")
        assert json.loads(read_paste(input_fn=typist))["meta"]["title"] == 'Say "}" and \\ then {'
        assert typist.left == ["rest"]

    def test_first_line_already_read_by_the_caller(self):
        first, rest = json.dumps(cassette(), indent=2).split("\n", 1)
        assert json.loads(read_paste(first, input_fn=Typist(rest))) == cassette()

    def test_a_complete_first_line_reads_nothing_more(self):
        text = json.dumps(cassette())
        typist = Typist("rest")
        assert read_paste(text, input_fn=typist) == text
        assert typist.left == ["rest"]

    def test_a_leading_blank_line_is_dropped(self):
        text = json.dumps(cassette(), indent=2)
        assert read_paste(input_fn=Typist("\n" + text)) == text

    def test_a_whole_paste_delivered_as_one_line(self):
        """Bracketed paste can hand input() text with newlines in it."""
        text = json.dumps(cassette(), indent=2)
        assert read_paste(input_fn=lambda: "  " + text + "\n") == "  " + text

    def test_text_after_the_object_on_its_line_is_dropped(self):
        assert read_paste(input_fn=Typist('{"a": {}} trailing')) == '{"a": {}}'

    def test_eof_returns_what_was_read(self):
        assert read_paste(input_fn=Typist('{\n"a": 1,')) == '{\n"a": 1,'

    def test_truncated_json_ends_after_repeated_enter(self):
        typist = Typist('{\n"a": 1,\n\n\n\nrest')
        assert read_paste(input_fn=typist).rstrip() == '{\n"a": 1,'
        assert typist.left == ["rest"]

    def test_json_with_a_typo_still_ends_at_its_last_brace(self):
        typist = Typist('{"a": [1, 2,\n"b": oops,,\n}\nrest')
        assert read_paste(input_fn=typist) == '{"a": [1, 2,\n"b": oops,,\n}'
        assert typist.left == ["rest"]

    def test_an_unclosed_string_does_not_swallow_the_rest(self):
        typist = Typist('{\n"a": "oops,\n"b": {}\n}\nrest')
        read_paste(input_fn=typist)
        assert typist.left == ["rest"]

    def test_a_long_paste_is_quick(self):
        data = cassette(padding=[{"note": "{}" * 20} for _ in range(5000)])
        started = time.perf_counter()
        assert json.loads(read_paste(input_fn=Typist(json.dumps(data, indent=2)))) == data
        assert time.perf_counter() - started < 2


class TestReadPasteText:
    def test_a_blank_line_ends_it(self):
        typist = Typist("Bench 4x10 | 55 lbs\nRow 3x8 | 60 lbs\n\nrest")
        assert read_paste(input_fn=typist) == "Bench 4x10 | 55 lbs\nRow 3x8 | 60 lbs"
        assert typist.left == ["rest"]

    def test_whitespace_counts_as_blank(self):
        assert read_paste(input_fn=Typist("Bench 4x10\n  \t\nrest")) == "Bench 4x10"

    def test_one_leading_blank_line_is_tolerated(self):
        assert read_paste(input_fn=Typist("\nBench 4x10\n\nrest")) == "\nBench 4x10"

    def test_two_blank_lines_end_an_empty_paste(self):
        typist = Typist("\n\nrest")
        assert read_paste(input_fn=typist).strip() == ""
        assert typist.left == ["rest"]

    def test_first_line_already_read_by_the_caller(self):
        assert read_paste("Bench 4x10", input_fn=Typist("Row 3x8\n")) == "Bench 4x10\nRow 3x8"

    def test_eof_ends_it(self):
        assert read_paste(input_fn=Typist("Bench 4x10")) == "Bench 4x10"
        nothing = Typist("")
        nothing.left.clear()
        assert read_paste(input_fn=nothing) == ""

    @pytest.mark.parametrize("text", [
        "{Superset} Bench 4x10\nRow 3x8", "Bench 4x10\n{\nRow 3x8\n}\nCurl 2x12",
    ])
    def test_a_brace_alone_does_not_make_it_json(self, text):
        assert read_paste(input_fn=Typist(text + "\n\nrest")) == text

    def test_reads_from_input_by_default(self, monkeypatch):
        monkeypatch.setattr("builtins.input", Typist("Bench 4x10\n\nrest"))
        assert read_paste() == "Bench 4x10"

    def test_ctrl_c_reaches_the_caller(self):
        def interrupt():
            raise KeyboardInterrupt
        with pytest.raises(KeyboardInterrupt):
            read_paste(input_fn=interrupt)


@pytest.fixture
def terminal(monkeypatch):
    """stdin is a terminal; returns the list that says whether more of a paste
    is waiting."""
    waiting = [False]
    monkeypatch.setattr(inbox.sys, "stdin", types.SimpleNamespace(isatty=lambda: True))
    monkeypatch.setattr(inbox, "stdin_ready", lambda _seconds: waiting[0])
    return waiting


class TestReadPasteOrEnter:
    """Enter alone takes the offer; anything else is a paste, as always."""

    def test_enter(self, terminal):
        typist = Typist("\nBench 4x10")
        assert read_paste_or_enter(input_fn=typist) is None
        assert typist.left == ["Bench 4x10"]  # whatever comes later is not read

    def test_a_paste(self, terminal):
        assert read_paste_or_enter(input_fn=Typist("Bench 4x10\nRow 3x8\n\nrest")) \
            == "Bench 4x10\nRow 3x8"

    def test_a_paste_that_begins_with_an_empty_line(self, terminal):
        terminal[0] = True
        assert read_paste_or_enter(input_fn=Typist("\nBench 4x10\n\nrest")) == "\nBench 4x10"

    def test_from_a_pipe(self, monkeypatch):
        monkeypatch.setattr(inbox.sys, "stdin", types.SimpleNamespace(isatty=lambda: False))
        assert read_paste_or_enter(input_fn=Typist("\nBench 4x10")) == "\nBench 4x10"
        assert read_paste_or_enter(input_fn=Typist("")) is None
        nothing = Typist("")
        nothing.left.clear()
        assert read_paste_or_enter(input_fn=nothing) == ""


class TestReadYesOrPaste:
    def ask(self, typed):
        """(answer, how often it was asked again, what was not read)"""
        again, typist = [], Typist(typed)
        answer = read_yes_or_paste(lambda: again.append(1), input_fn=typist)
        return answer, len(again), typist.left

    @pytest.mark.parametrize(("typed", "answer"), [
        ("", True), ("y", True), (" YES ", True), ("n", False), ("No", False),
    ])
    def test_answers(self, terminal, typed, answer):
        assert self.ask(f"{typed}\nBench 4x10") == (answer, 0, ["Bench 4x10"])

    def test_no_input_is_a_yes(self, terminal):
        nothing = Typist("")
        nothing.left.clear()
        assert read_yes_or_paste(lambda: None, input_fn=nothing) is True

    @pytest.mark.parametrize("above", ["", "\n", "Monday, upper body\n"])
    @pytest.mark.parametrize("pasted", ["Bench 4x10\nRow 3x8", json.dumps(cassette(), indent=2)])
    def test_a_paste(self, terminal, above, pasted):
        terminal[0] = True
        assert self.ask(f"{above}{pasted}\n\nrest") == (pasted, bool(above), ["", "rest"][
            pasted.startswith("Bench"):])

    def test_anything_else_is_no_answer(self, terminal):
        assert self.ask("what?\nnope\nn") == (False, 2, [])


def test_a_file_with_a_byte_order_mark_is_found(tmp_path):
    (tmp_path / "day.json").write_bytes(b"\xef\xbb\xbf" + json.dumps(cassette()).encode())
    assert [c.title for c in find_cassettes([tmp_path])] == ["Upper A"]
