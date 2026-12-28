"""term key reading: chunk splitting (PR B fix).

Key auto-repeat (or two presses within one poll window) coalesces several
escape sequences / characters into a single os.read chunk; every press must
still come out of read_key, one per call — never a silently dropped chunk.

Also pastes, waiting, and putting the terminal back.

Hermetic: split_keys is pure; read_key is driven with the term module's
stdin_ready/os/sys references stubbed (no TTY, no real stdin). Terminal modes
are tried on a pseudo-terminal.
"""

import io
import json
import os
import pty
import signal
import sys
import termios
import types

import pytest

from exercise_coach import term


@pytest.fixture(autouse=True)
def clear_pending_keys():
    """read_key's carry-over queue is module-global — keep tests independent."""
    term._pending_keys.clear()
    term._at_eof = False
    yield
    term._pending_keys.clear()
    term._at_eof = False


class TestSplitKeys:
    def test_single_sequences_keep_their_names(self):
        assert term.split_keys(b"\x1b[A") == ["up"]
        assert term.split_keys(b"\x1bOB") == ["down"]
        assert term.split_keys(b"\r") == ["enter"]
        assert term.split_keys(b"\n") == ["enter"]
        assert term.split_keys(b"\x1a") == ["ctrl-z"]
        assert term.split_keys(b"\x1b") == ["esc"]

    def test_coalesced_arrow_repeat_yields_every_press(self):
        # Holding an arrow key puts several sequences into one read chunk;
        # the old whole-chunk lookup dropped all of them (menu stutter bug).
        assert term.split_keys(b"\x1b[B\x1b[B\x1b[B") == ["down", "down", "down"]

    def test_mixed_modes_arrows_digit_and_enter(self):
        assert term.split_keys(b"\x1bOA\x1b[B2\r") == ["up", "down", "2", "enter"]

    def test_digit_then_enter_typed_fast(self):
        assert term.split_keys(b"2\r") == ["2", "enter"]

    def test_esc_followed_by_plain_char(self):
        assert term.split_keys(b"\x1bq") == ["esc", "q"]

    def test_unknown_escape_sequences_are_dropped_whole(self):
        # Home (\x1b[H), a parameterized sequence, and an SS3 key: none of
        # their payload bytes may leak through as ordinary characters (a
        # leaked "esc" would cancel the jump menu on a stray Home press).
        assert term.split_keys(b"\x1b[H\x1b[B") == ["down"]
        assert term.split_keys(b"\x1b[1;5C") == []
        assert term.split_keys(b"\x1bOH") == []

    def test_text_is_lowercased_one_key_per_character(self):
        assert term.split_keys(b"JQ") == ["j", "q"]

    def test_multibyte_utf8_char_is_one_key(self):
        assert term.split_keys("²é".encode()) == ["²", "é"]


class TestReadKeyQueue:
    def stub_stdin(self, monkeypatch, chunks):
        chunks = list(chunks)
        monkeypatch.setattr(term, "stdin_ready", lambda: bool(chunks))
        monkeypatch.setattr(
            term, "os", types.SimpleNamespace(read=lambda _fd, _n: chunks.pop(0)),
        )
        monkeypatch.setattr(
            term, "sys",
            types.SimpleNamespace(stdin=types.SimpleNamespace(fileno=lambda: 0)),
        )

    def test_read_key_returns_queued_keys_one_per_call(self, monkeypatch):
        self.stub_stdin(monkeypatch, [b"\x1b[B\x1b[B\r"])
        assert term.read_key() == "down"
        assert term.read_key() == "down"
        assert term.read_key() == "enter"
        assert term.read_key() == ""  # nothing left

    def test_drain_stdin_flushes_already_split_keys_too(self, monkeypatch):
        self.stub_stdin(monkeypatch, [b"\x1b[B\x1b[B"])
        assert term.read_key() == "down"
        term.drain_stdin()  # type-ahead flush must include the split queue
        assert term.read_key() == ""


LATER = "later"  # in a list of chunks: the next one is still on its way


class TestSlowAndPastedInput:
    @pytest.fixture
    def arriving(self, monkeypatch):
        """Queue chunks for read_key. One behind LATER is found only by a call
        that waits for it."""
        chunks: list = []

        def ready(timeout=0):
            if chunks and chunks[0] is LATER and timeout:
                chunks.pop(0)
            return bool(chunks) and chunks[0] is not LATER

        monkeypatch.setattr(term, "stdin_ready", ready)
        monkeypatch.setattr(
            term, "os", types.SimpleNamespace(read=lambda _fd, _n: chunks.pop(0)),
        )
        monkeypatch.setattr(
            term, "sys",
            types.SimpleNamespace(stdin=types.SimpleNamespace(fileno=lambda: 0)),
        )
        return chunks.extend

    def all_keys(self) -> list[str]:
        return list(iter(term.read_key, ""))

    def test_an_arrow_key_in_two_pieces_is_not_an_escape(self, arriving):
        arriving([b"\x1b", LATER, b"[A"])
        assert self.all_keys() == ["up"]
        arriving([b"\x1b[1;", LATER, b"5C2"])
        assert self.all_keys() == ["2"]

    def test_escape_alone_is_escape(self, arriving):
        arriving([b"\x1b"])
        assert self.all_keys() == ["esc"]

    def test_a_marked_paste_is_one_key(self, arriving):
        arriving([b"\x1b[200~first\r\nqs", LATER, b"bf\n\x1b[201~q"])
        assert self.all_keys() == ["paste", "q"]
        assert term.take_paste() == "first\nqsbf\n"
        assert term.take_paste() == ""

    def test_a_paste_without_markers_is_recognised_too(self, arriving):
        text = json.dumps({"title": "quit, skip, back"}, indent=1)
        arriving([text[:9].encode(), LATER, text[9:].encode()])
        assert self.all_keys() == ["paste"]
        assert term.take_paste() == text

    @pytest.mark.parametrize("raw, keys", [
        (b"5" * 40, ["5"] * 40),                  # a key held down
        (b"\x1b[B" * 20, ["down"] * 20),
        (b"12\n", ["1", "2", "enter"]),           # typed fast
        (b"{", ["{"]),
    ])
    def test_typing_is_not_a_paste(self, arriving, raw, keys):
        arriving([raw])
        assert self.all_keys() == keys

    def test_the_end_of_stdin_does_not_spin(self, arriving, monkeypatch):
        slept = []
        monkeypatch.setattr(term, "time", types.SimpleNamespace(
            monotonic=lambda: 0.0, sleep=slept.append,
        ))
        arriving([b"", b"", b""])
        assert term.read_key() == ""
        for _ in range(3):
            assert term.read_key() == ""
            term.wait_for_key(0.25)
        assert slept == [0.25] * 3


def test_wait_for_key_returns_at_once_when_keys_are_left_over(monkeypatch):
    monkeypatch.setattr(term, "stdin_ready", lambda _t: pytest.fail("waited"))
    term._pending_keys.append("x")
    term.wait_for_key(5)


def test_held_down_tells_repeats_from_taps(monkeypatch):
    clock = types.SimpleNamespace(t=100.0)
    monkeypatch.setattr(term, "time", types.SimpleNamespace(monotonic=lambda: clock.t))
    monkeypatch.setattr(term, "_last_press", ("", 0.0))

    def press(key, after):
        clock.t += after
        return term.held_down(key)

    assert not press("enter", 1)
    assert press("enter", 0.03)
    assert press("enter", 0.09)
    assert not press("enter", 0.25)
    assert not press("m", 0.01)
    assert not press("enter", 0.01)


@pytest.fixture
def terminal(monkeypatch):
    """A pseudo-terminal as stdin. Returns its far end."""
    far, near = pty.openpty()
    with os.fdopen(near, "r") as stdin:
        monkeypatch.setattr(sys, "stdin", stdin)
        yield far
        term.restore_terminal()
        os.close(far)


def modes():
    return termios.tcgetattr(sys.stdin.fileno())


class TestTerminalModes:
    def test_cbreak_and_back(self, terminal):
        before = modes()
        with term.cbreak():
            lflag, chars = modes()[3], modes()[6]
            assert not lflag & (termios.ICANON | termios.ECHO)
            assert lflag & termios.ISIG             # Ctrl-C still interrupts
            assert chars[termios.VSUSP] == b"\x00"  # Ctrl-Z is a key
            assert os.read(terminal, 100) == b"\x1b[?2004h"
        assert modes() == before
        assert os.read(terminal, 100) == b"\x1b[?2004l"

    def test_blocks_nest(self, terminal):
        before = modes()
        with term.cbreak():
            inside = modes()
            with term.cbreak():
                pass
            assert modes() == inside
        assert modes() == before

    def test_entering_twice_still_leads_back(self, terminal):
        before = modes()
        term.enter_cbreak()
        term.enter_cbreak()
        term.restore_terminal()
        assert modes() == before

    @pytest.mark.parametrize("error", [KeyboardInterrupt, term.WorkoutPaused, SystemExit])
    def test_errors_lead_back(self, terminal, error):
        before = modes()
        with pytest.raises(error), term.cbreak():
            raise error
        assert modes() == before

    def test_without_a_terminal_nothing_happens(self, monkeypatch):
        monkeypatch.setattr(sys, "stdin", io.StringIO("x"))
        with term.cbreak():
            term.drain_stdin()


@pytest.mark.usefixtures("fatal_signals")
class TestSignals:
    @pytest.mark.parametrize("signum", [signal.SIGTERM, signal.SIGHUP, signal.SIGQUIT])
    def test_become_an_orderly_exit(self, signum):
        cleaned = []
        with pytest.raises(SystemExit) as exit_info, term.unwind_on_signals():
            try:
                signal.raise_signal(signum)
            finally:
                cleaned.append(1)
        assert (exit_info.value.code, cleaned) == (128 + signum, [1])

    def test_a_second_one_does_not_cut_the_way_out_short(self):
        """A closing terminal sends more than one, some after the screen is gone."""
        saved = []
        with pytest.raises(SystemExit):
            try:
                with term.unwind_on_signals():
                    try:
                        signal.raise_signal(signal.SIGHUP)
                    finally:
                        signal.raise_signal(signal.SIGHUP)
                        saved.append("history")
            finally:
                signal.raise_signal(signal.SIGTERM)
                saved.append("state")
        assert saved == ["history", "state"]

    def test_nothing_changes_when_none_came(self):
        before = signal.getsignal(signal.SIGHUP)
        with term.unwind_on_signals():
            assert signal.getsignal(signal.SIGHUP) != before
        assert signal.getsignal(signal.SIGHUP) == before

    def test_an_ignored_hangup_stays_ignored(self, monkeypatch):
        before = signal.signal(signal.SIGHUP, signal.SIG_IGN)
        try:
            with term.unwind_on_signals():
                signal.raise_signal(signal.SIGHUP)
        finally:
            signal.signal(signal.SIGHUP, before)


def test_a_terminal_without_utf8_gets_question_marks(monkeypatch):
    raw = io.BytesIO()
    monkeypatch.setattr(sys, "stdout", io.TextIOWrapper(raw, encoding="latin-1"))
    term.tolerate_encoding()
    print("3×9 ✓", end="", flush=True)
    assert raw.getvalue() == b"3\xd79 ?"


class TestAfterAPaste:
    def test_the_habitual_enter_is_dropped(self, terminal):
        os.write(terminal, b"\n")
        term.swallow_enter(1)
        assert not term.stdin_ready(0)

    def test_without_a_terminal_nothing_is_read(self, monkeypatch):
        stdin = io.StringIO("Bench 4x10")
        monkeypatch.setattr(sys, "stdin", stdin)
        term.swallow_enter(1)
        term.take_keys_from_terminal()
        assert stdin.read() == "Bench 4x10"
