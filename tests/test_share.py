"""Tests for exercise_coach.share: the shared text and the clipboard fallbacks."""

import base64
import subprocess
import time
import types

import pytest

from exercise_coach import share
from exercise_coach.cassette import load_cassette_from_dict
from exercise_coach.share import as_code_block, copy_to_clipboard, render_share_text
from exercise_coach.state import format_exercise_log, render_log


def _group(name, *, rounds=3, reps=10, load="40 lbs", **extra):
    return {"type": "straight", "rounds": rounds, "rest": 60,
            "exercises": [{"name": name, "load": load, "reps": reps, **extra}]}


def _cassette(*phases, context=()):
    return load_cassette_from_dict({
        "version": "1.2",
        "meta": {"title": "Share Test"},
        "context_exercises": [{"name": n, "note": "any time"} for n in context],
        "phases": [{"type": kind, "groups": groups} for kind, groups in phases],
    })


def _record(cassette, reps=None):
    for phase in cassette.phases:
        for group in phase.groups:
            for ex in group.exercises:
                for s in ex.sets:
                    s.actual_reps = s.reps if reps is None else reps


# ---------------------------------------------------------------------------
# Text
# ---------------------------------------------------------------------------

class TestRenderShareText:
    def test_only_the_main_phase_is_shared(self):
        cassette = _cassette(
            ("warmup", [_group("Arm Circles", rounds=1)]),
            ("main", [_group("Goblet Squat"), _group("Plank", rounds=2, reps=30, timed=True, load="")]),
            ("cooldown", [_group("Child's Pose", rounds=1)]),
            context=["Easy walk"],
        )
        _record(cassette)

        assert render_share_text(cassette) == (
            "Goblet Squat              3×10 | 40 lbs\n"
            "Plank                     2×30s"
        )

    def test_lines_are_the_ones_the_printed_log_has(self):
        cassette = _cassette(
            ("warmup", [_group("Arm Circles", rounds=1)]),
            ("main", [_group("Row"), _group("Dip"), _group("Curl")]),
        )
        _record(cassette)
        row, dip, _curl = cassette.phases[1].groups
        row.exercises[0].sets[2].actual_reps = 7
        row.exercises[0].sets[2].failure = True
        dip.skipped = True

        lines = render_share_text(cassette).splitlines()

        assert lines == render_log(cassette).splitlines()[1:]
        assert lines[0] == format_exercise_log(row.exercises[0], row)
        assert "(skipped)" in lines[1]

    def test_several_main_phases_are_all_shared_in_order(self):
        cassette = _cassette(("main", [_group("Row")]), ("warmup", [_group("Swing")]),
                             ("main", [_group("Curl")]))
        assert [line.split()[0] for line in render_share_text(cassette).splitlines()] == ["Row", "Curl"]

    @pytest.mark.parametrize("phases", [
        [("warmup", [_group("Swing")]), ("cooldown", [_group("Stretch")])],
        [("warmup", [_group("Swing")]), ("main", []), ("cooldown", [_group("Stretch")])],
    ])
    def test_without_main_work_every_phase_is_shared(self, phases):
        text = render_share_text(_cassette(*phases))
        assert [line.split()[0] for line in text.splitlines()] == ["Swing", "Stretch"]

    def test_note_follows_after_a_blank_line(self):
        text = render_share_text(_cassette(("main", [_group("Row")])), note="  slept badly \n")
        assert text.splitlines() == ["Row                       3[0]×10 | 40 lbs", "", "slept badly"]

    def test_blank_note_changes_nothing(self):
        cassette = _cassette(("main", [_group("Row")]))
        assert render_share_text(cassette, note=" \n") == render_share_text(cassette)


class TestAsCodeBlock:
    def test_wraps_in_three_backticks(self):
        assert as_code_block("Row 3×10") == "```\nRow 3×10\n```"

    def test_fence_outgrows_backticks_in_the_text(self):
        assert as_code_block("a ``` b") == "````\na ``` b\n````"


# ---------------------------------------------------------------------------
# Clipboard
# ---------------------------------------------------------------------------

@pytest.fixture(autouse=True)
def bare_terminal(monkeypatch):
    """A terminal without display, tmux or ssh, whose /dev/tty is a list."""
    for var in ("WAYLAND_DISPLAY", "DISPLAY", "TMUX", "SSH_CONNECTION", "SSH_TTY"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("TERM", "screen-256color")
    written = []
    monkeypatch.setattr(share, "_write_tty", lambda data: written.append(data) or True)
    return written


@pytest.fixture
def tools(monkeypatch):
    """Clipboard tools by name -> does it work. Records what was run."""
    ran = []
    working = set()

    def run(command, data):
        ran.append((command, data))
        return command[0] in working

    monkeypatch.setattr(share, "_run_tool", run)
    return types.SimpleNamespace(ran=ran, working=working, names=lambda: [c[0] for c, _ in ran])


class TestCopyOrder:
    def test_tries_every_tool_in_order_then_osc52(self, monkeypatch, tools, bare_terminal):
        monkeypatch.setenv("WAYLAND_DISPLAY", "wayland-0")
        monkeypatch.setenv("DISPLAY", ":0")
        assert copy_to_clipboard("x") == "osc52"
        assert tools.names() == ["wl-copy", "xclip", "xsel", "pbcopy"]
        assert len(bare_terminal) == 1

    def test_first_working_tool_wins(self, monkeypatch, tools, bare_terminal):
        monkeypatch.setenv("WAYLAND_DISPLAY", "wayland-0")
        monkeypatch.setenv("DISPLAY", ":0")
        tools.working.add("xclip")
        assert copy_to_clipboard("3×10") == "xclip"
        assert tools.names() == ["wl-copy", "xclip"]
        assert tools.ran[-1][1] == "3×10".encode()
        assert bare_terminal == []

    def test_no_display_means_no_display_tools(self, tools):
        copy_to_clipboard("x")
        assert tools.names() == ["pbcopy"]

    def test_over_ssh_the_far_clipboard_is_left_alone(self, monkeypatch, tools):
        monkeypatch.setenv("SSH_CONNECTION", "192.0.2.1 50000 192.0.2.2 22")
        monkeypatch.setenv("WAYLAND_DISPLAY", "wayland-0")
        tools.working.update({"wl-copy", "pbcopy"})
        assert copy_to_clipboard("x") == "osc52"
        assert tools.ran == []

    def test_over_ssh_a_forwarded_display_is_used(self, monkeypatch, tools):
        monkeypatch.setenv("SSH_TTY", "/dev/pts/9")
        monkeypatch.setenv("DISPLAY", "localhost:10.0")
        tools.working.add("xsel")
        assert copy_to_clipboard("x") == "xsel"

    def test_tmux_is_asked_before_the_raw_sequence(self, monkeypatch, tools, bare_terminal):
        monkeypatch.setenv("TMUX", "/tmp/example,1,0")
        tools.working.add("tmux")
        assert copy_to_clipboard("x") == "tmux"
        assert tools.ran[-1][0] == ["tmux", "load-buffer", "-w", "-"]
        assert bare_terminal == []


class TestOsc52:
    def test_plain_sequence_carries_the_text(self, tools, bare_terminal):
        assert copy_to_clipboard("Row 3×10") == "osc52"
        [data] = bare_terminal
        assert data.startswith(b"\x1b]52;c;") and data.endswith(b"\x07")
        assert base64.b64decode(data[7:-1]).decode() == "Row 3×10"

    def test_inside_tmux_it_is_wrapped_for_passthrough(self, monkeypatch, tools, bare_terminal):
        monkeypatch.setenv("TMUX", "/tmp/example,1,0")
        copy_to_clipboard("hi")
        assert bare_terminal == [b"\x1bPtmux;\x1b\x1b]52;c;aGk=\x07\x1b\\"]

    @pytest.mark.parametrize("term", ["", "dumb", "linux"])
    def test_terminals_without_a_clipboard_are_not_asked(self, monkeypatch, tools, bare_terminal, term):
        monkeypatch.setenv("TERM", term)
        assert copy_to_clipboard("x") is None
        assert bare_terminal == []

    def test_no_terminal_at_all_is_none(self, monkeypatch, tools):
        monkeypatch.setattr(share, "_write_tty", lambda data: False)
        assert copy_to_clipboard("x") is None


class TestRunTool:
    """Real child processes, but only small scripts in tmp_path."""

    @pytest.fixture
    def script(self, tmp_path):
        def make(body):
            path = tmp_path / "tool"
            path.write_text(f"#!/bin/sh\n{body}\n")
            path.chmod(0o755)
            return [str(path)]
        yield make
        for proc in share._holding:
            proc.kill()
            proc.wait()
        share._holding.clear()

    def test_missing_tool(self):
        assert share._run_tool(["/nonexistent/clipboard-tool"], b"x") is False

    def test_success_delivers_the_bytes(self, script, tmp_path):
        out = tmp_path / "out"
        assert share._run_tool(script(f"cat > '{out}'"), "3×10".encode()) is True
        assert out.read_text(encoding="utf-8") == "3×10"

    def test_failing_tool(self, script):
        assert share._run_tool(script("cat > /dev/null; exit 1"), b"x") is False

    def test_tool_that_exits_without_reading(self, script):
        assert share._run_tool(script("exit 1"), b"x" * 200_000) is False

    def test_tool_that_stays_in_the_foreground_counts_and_is_left_running(self, script, monkeypatch):
        monkeypatch.setattr(share, "TOOL_WAIT", 0.03)
        began = time.monotonic()
        assert share._run_tool(script("exec sleep 30"), b"x") is True
        assert time.monotonic() - began < 5
        [proc] = share._holding
        assert proc.poll() is None

    def test_tool_that_never_takes_the_text_is_killed(self, script, monkeypatch):
        monkeypatch.setattr(share, "TOOL_WAIT", 0.03)
        assert share._run_tool(script("exec sleep 30"), b"x" * 1_000_000) is False
        assert share._holding == []

    def test_background_copy_does_not_hold_us(self, script):
        """wl-copy and xclip fork, and the child keeps the inherited output."""
        assert share._run_tool(script("cat > /dev/null; sleep 1 & exit 0"), b"x") is True
        assert share._holding == []  # seen to finish, not given up on

    def test_tool_runs_in_its_own_session_without_a_pipe_for_output(self, monkeypatch):
        seen = {}

        def popen(command, **kwargs):
            seen.update(kwargs)
            raise FileNotFoundError

        monkeypatch.setattr(share, "subprocess", types.SimpleNamespace(
            Popen=popen, PIPE=subprocess.PIPE, DEVNULL=subprocess.DEVNULL,
            TimeoutExpired=subprocess.TimeoutExpired))
        assert share._run_tool(["xclip"], b"x") is False
        assert seen["start_new_session"] is True
        assert seen["stdout"] == seen["stderr"] == subprocess.DEVNULL
