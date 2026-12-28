"""The finish screen and the posting on it. Nothing here opens a connection:
the poster gets a `send` of its own, which runs when the test says so."""

from datetime import date

import pytest

from exercise_coach import finish
from exercise_coach.cassette import load_cassette_from_dict
from exercise_coach.finish import Poster, finish_screen
from exercise_coach.mattermost import MattermostConfig, PostResult
from exercise_coach.screens import Session
from exercise_coach.ui import FINISH_SECONDS

OK = PostResult(True)
DOWN = PostResult(False, "chat.example.com does not answer")
UNCLEAR = PostResult(False, "timed out", ambiguous=True)


class Channel:
    """The far end: collects posts, and answers with `answers` in turn."""

    def __init__(self, *answers: PostResult, keeps: bool = True, **options) -> None:
        self.answers, self.keeps = list(answers), keeps
        self.sent: list[str] = []
        self.kept: list[str] = []
        self.jobs: list = []
        self.poster = Poster(
            "#training", self._send, self._keep, countdown=8, spawn=self.jobs.append, **options,
        )

    def _send(self, text: str) -> PostResult:
        self.sent.append(text)
        return self.answers.pop(0)

    def _keep(self, text: str) -> bool:
        self.kept.append(text)
        return self.keeps

    def answer(self) -> None:
        self.jobs.pop(0)()


@pytest.fixture
def workout():
    cassette = load_cassette_from_dict({
        "version": "1.2", "meta": {"date": "2026-03-21", "title": "Finished"},
        "phases": [{"type": "main", "groups": [
            {"type": "straight", "rounds": 2, "rest": 60,
             "exercises": [{"name": "Squat", "reps": 5, "load": "50 lbs"}]},
        ]}],
    })
    Session().record_group(cassette, 0, 0, at=0)
    return cassette


LOG = "```\nSquat                     2×5 | 50 lbs\n```"
OPENING = FINISH_SECONDS  # the countdown starts when the numbers stand still


class TestFinishScreen:
    def test_without_a_channel_enter_closes_it(self, screen, workout):
        status = screen.run(finish_screen, workout, seconds=1800, steps=[OPENING, "x", "t", "enter"])
        assert status.state == "off"
        assert "2/2 sets" in screen.text

    def test_posts_by_itself_and_stays_open(self, screen, workout):
        channel = Channel(OK)

        def counting():
            assert "Posting to #training in 1" in screen.text
            assert channel.jobs == []

        status = screen.run(finish_screen, workout, seconds=1800, poster=channel.poster, steps=[
            OPENING, 7.5, counting, 0.6, channel.answer, 600, "t", "enter",
        ])
        assert (status.state, channel.sent, channel.kept) == ("posted", [LOG], [])

    def test_enter_posts_at_once_and_closes_when_that_worked(self, screen, workout):
        channel = Channel(OK)
        status = screen.run(finish_screen, workout, seconds=1800, poster=channel.poster, steps=[
            OPENING, "enter", 1, 1, "enter", 1, channel.answer,
        ])
        assert (status.state, channel.sent) == ("posted", [LOG])

    def test_x_means_no_post(self, screen, workout):
        channel = Channel()
        status = screen.run(finish_screen, workout, seconds=1800, poster=channel.poster, steps=[
            1, "x", 60, "enter",
        ])
        assert (status.state, channel.jobs, channel.kept) == ("stopped", [], [])

    def test_without_auto_post_only_t_posts(self, screen, workout):
        channel = Channel(OK, auto=False)
        status = screen.run(finish_screen, workout, seconds=1800, poster=channel.poster, steps=[
            60, lambda: channel.jobs and pytest.fail("posted unasked"), "t", "t", channel.answer,
            1, "enter",
        ])
        assert (status.state, channel.sent) == ("posted", [LOG])

    def test_a_failure_keeps_the_post_and_the_screen(self, screen, workout):
        channel = Channel(DOWN, OK)

        def says_so():
            assert "Not posted. Saved." in screen.text
            assert DOWN.error in screen.text
            assert channel.kept == [LOG]

        status = screen.run(finish_screen, workout, seconds=1800, poster=channel.poster, steps=[
            OPENING, "enter", channel.answer, 1, says_so, "t", channel.answer, 1, "enter",
        ])
        assert (status.state, channel.sent) == ("posted", [LOG, LOG])

    def test_a_failure_that_cannot_be_kept_says_so(self, screen, workout):
        channel = Channel(DOWN, keeps=False)

        def says_so():
            assert "Not posted. c copies it" in screen.text

        status = screen.run(finish_screen, workout, seconds=1800, poster=channel.poster, steps=[
            "t", channel.answer, OPENING, says_so, "enter",
        ])
        assert status.state == "lost"

    def test_an_unclear_answer_is_neither_kept_nor_repeated(self, screen, workout):
        channel = Channel(UNCLEAR)
        status = screen.run(finish_screen, workout, seconds=1800, poster=channel.poster, steps=[
            "t", channel.answer, 100, "enter",
        ])
        assert (status.state, channel.sent, channel.kept) == ("unsure", [LOG], [])

    def test_editing_holds_the_countdown_and_changes_the_post(self, screen, workout):
        channel, saves = Channel(OK), []

        def fresh_countdown():
            assert "Posting to #training in 8" in screen.text
            assert channel.jobs == []

        status = screen.run(
            finish_screen, workout, seconds=1800, poster=channel.poster,
            session=Session(on_fix=lambda: saves.append(1)),
            steps=[
                OPENING, 7, "e", 300, "enter", 300, "7", "enter", lambda: None, fresh_countdown,
                8.1, channel.answer, 1, "enter",
            ],
        )
        assert status.state == "posted"
        assert channel.sent == [LOG.replace("2×5", "2×5 - hit 7 on set 2")]
        assert saves == [1]

    def test_editing_after_the_post_offers_another(self, screen, workout):
        channel = Channel(OK, OK)

        def offered():
            assert channel.poster.state == "changed"
            assert channel.jobs == []

        status = screen.run(finish_screen, workout, seconds=1800, poster=channel.poster, steps=[
            "t", channel.answer, 1, "e", "enter", "7", "enter", 60, offered, "t", channel.answer,
            1, "enter",
        ])
        assert (status.state, len(channel.sent)) == ("posted", 2)
        assert channel.sent[0] != channel.sent[1]

    def test_editing_after_a_failure_replaces_what_was_kept(self, screen, workout):
        channel = Channel(DOWN)
        screen.run(finish_screen, workout, seconds=1800, poster=channel.poster, steps=[
            "t", channel.answer, 1, "e", "enter", "7", "enter", 1, "enter",
        ])
        assert channel.kept[0] == LOG
        assert "hit 7 on set 2" in channel.kept[1]

    def test_no_editing_while_a_post_is_on_its_way(self, screen, workout):
        channel = Channel(OK)

        def still_here():
            assert "Workout complete" in screen.text

        screen.run(finish_screen, workout, seconds=1800, poster=channel.poster, steps=[
            "t", "e", lambda: None, still_here, channel.answer, OPENING, "enter",
        ])

    def test_the_comparison_follows_an_edit(self, screen, workout):
        squat = workout.phases[0].groups[0].exercises[0]

        def look():
            assert "12 reps" in screen.text

        screen.run(
            finish_screen, workout, seconds=1800,
            versus=lambda: f"{sum(s.actual_reps for s in squat.sets)} reps",
            steps=["e", "enter", "7", "enter", OPENING, look, "enter"],
        )

    def test_c_copies_the_log(self, screen, workout, clipboard):
        def copied():
            assert "Copied" in screen.text

        screen.run(finish_screen, workout, seconds=1800, steps=["c", 0.1, copied, OPENING, "enter"])
        assert clipboard == [LOG]

    def test_a_copy_that_failed_says_so(self, screen, workout, monkeypatch):
        monkeypatch.setattr(finish, "copy_to_clipboard", lambda _text: None)

        def says_so():
            assert "could not copy" in screen.text

        screen.run(finish_screen, workout, seconds=1800, steps=["c", 0.1, says_so, OPENING, "enter"])


def ctrl_c():
    raise KeyboardInterrupt


def killed():
    raise SystemExit(143)


class TestLeavingEarly:
    def test_tapping_through_the_last_sets_does_not_post(self, screen, workout):
        channel = Channel(OK)

        def nothing_yet():
            assert channel.jobs == []
            assert "Posting to #training" in screen.text

        status = screen.run(finish_screen, workout, seconds=1800, poster=channel.poster, steps=[
            0.3, "enter", 0.5, "enter", 0.5, "enter", 0.5, "enter", nothing_yet,
            1, "enter", lambda: None, channel.answer,
        ])
        assert (status.state, len(channel.sent)) == ("posted", 1)

    def test_it_does_not_close_an_unposted_workout_either(self, screen, workout):
        def still_here():
            assert "Workout complete" in screen.text

        screen.run(finish_screen, workout, seconds=1800, steps=[
            "enter", 0.5, "enter", still_here, OPENING, "enter",
        ])

    @pytest.mark.parametrize("apart", [0.3, 0.5, 0.8, 0.95])
    def test_enter_works_in_the_end_however_it_is_pressed(self, screen, workout, apart):
        """Pressing it again must not be what keeps it from working."""
        opened = screen.clock.now()
        with pytest.raises(AssertionError, match="closed early"):  # which is the point
            screen.run(finish_screen, workout, seconds=1800, steps=["enter", apart] * 20)
        assert screen.clock.now() - opened <= finish.TAPPED_OUT + apart

    def test_the_key_line_names_enter_once_it_works(self, screen, workout):
        def shows(enter):
            def look():
                assert ("Enter finish" in screen.text) is enter
                assert "copy" in screen.text
            return look

        screen.run(finish_screen, workout, seconds=1800, steps=[
            0.1, shows(False), "enter", 0.5, "enter", 0.9, shows(False), 0.2, shows(True), "enter",
        ])

    def test_enter_is_taken_at_once_when_the_post_is_done(self, screen, workout):
        channel, opened = Channel(OK), screen.clock.now()
        status = screen.run(finish_screen, workout, seconds=1800, poster=channel.poster, steps=[
            "t", 0.2, "enter", 0.2, channel.answer, "enter",
        ])
        assert status.state == "posted"
        assert screen.clock.now() - opened < OPENING

    @pytest.mark.parametrize("keys", [["e"], ["e", "enter"], ["e", "enter", "5"]])
    def test_there_is_nothing_to_suspend_in_the_menus(self, screen, workout, keys):
        """Coming back would log, count and post the workout once more."""
        screen.run(finish_screen, workout, seconds=1800, steps=[
            *keys, "ctrl-z", "esc", "esc", OPENING, "enter",
        ])

    def test_ctrl_c_silences_the_voice(self, screen, workout, monkeypatch):
        cut = []
        monkeypatch.setattr(finish, "terminate_say", lambda: cut.append(1))
        screen.run(finish_screen, workout, seconds=1800, steps=[OPENING, ctrl_c])
        assert cut == [1]

    def test_ctrl_c_during_the_countdown_does_not_post(self, screen, workout):
        channel = Channel()
        status = screen.run(finish_screen, workout, seconds=1800, poster=channel.poster, steps=[
            1, ctrl_c,
        ])
        assert (status.state, channel.jobs, channel.kept) == ("stopped", [], [])

    def test_ctrl_c_while_posting_does_not_claim_to_know(self, screen, workout):
        channel = Channel(OK)
        status = screen.run(finish_screen, workout, seconds=1800, poster=channel.poster, steps=[
            OPENING, "enter", 1, ctrl_c,
        ])
        assert (status.state, channel.kept) == ("unsure", [])

    def test_a_closed_terminal_leaves_the_post_for_next_time(self, screen, workout):
        channel = Channel()
        with pytest.raises(SystemExit):
            screen.run(finish_screen, workout, seconds=1800, poster=channel.poster, steps=[
                1, killed,
            ])
        assert (channel.kept, channel.jobs) == ([LOG], [])

    def test_a_closed_terminal_respects_x(self, screen, workout):
        channel = Channel()
        with pytest.raises(SystemExit):
            screen.run(finish_screen, workout, seconds=1800, poster=channel.poster, steps=[
                "x", killed,
            ])
        assert channel.kept == []


class TestNotes:
    """What is on disk about the post, should the app end right now."""

    def poster(self, *answers, **options):
        notes = []
        channel = Channel(*answers, note=lambda status: notes.append(status.state), **options)
        return channel, channel.poster, notes

    def test_a_post_is_noted_before_it_goes_out(self):
        channel, poster, notes = self.poster(OK)
        poster.start("log")
        assert (notes, channel.sent) == (["sending"], [])
        channel.answer()
        poster.poll(0, "log")
        assert notes == ["sending", "posted"]

    @pytest.mark.parametrize(("answer", "keeps", "state"), [
        (DOWN, True, "failed"), (DOWN, False, "lost"), (UNCLEAR, True, "unsure"),
    ])
    def test_so_is_what_went_wrong(self, answer, keeps, state):
        channel, poster, notes = self.poster(answer, keeps=keeps)
        poster.start("log")
        channel.answer()
        poster.poll(0, "log")
        assert notes == ["sending", state]

    def test_the_users_choices_are_noted(self):
        _, poster, notes = self.poster()
        poster.stop()
        poster.stop()
        assert notes == ["stopped"]

    def test_a_kill_while_posting_is_left_for_the_next_start_to_tell(self):
        channel, poster, notes = self.poster(OK)
        poster.start("log")
        poster.abandon("log")
        assert (poster.state, notes, channel.kept) == ("unsure", ["sending"], [])

    def test_ctrl_c_while_posting_has_been_told(self):
        _, poster, notes = self.poster(OK)
        poster.start("log")
        poster.give_up()
        assert notes == ["sending", "unsure"]

    def test_an_error_nobody_expected_ends_the_wait(self):
        def broken(_text):
            raise RecursionError("s3cr3t")

        poster = Poster("#training", broken, lambda _text: True, spawn=lambda job: job())
        poster.start("log")
        poster.poll(0, "log")
        assert poster.state == "unsure"
        assert "s3cr3t" not in poster.error


def test_for_config_posts_under_one_id(monkeypatch):
    calls = []
    monkeypatch.setattr(
        finish, "post", lambda config, text, *, post_id: calls.append((text, post_id)) or DOWN,
    )
    monkeypatch.setattr(finish, "queue_failed", lambda text, post_id, _day: calls.append((text, post_id)))
    config = MattermostConfig(url="https://chat.example.com", team="t", channel="training")
    poster = Poster.for_config(config, "workout-1")
    poster._spawn = lambda job: job()
    poster.start("log")
    poster.poll(0, "log")
    assert calls == [("log", "workout-1")] * 2
    assert poster.channel == "#training"


def test_a_late_post_says_which_day_it_is_from(monkeypatch):
    """The laptop slept through the countdown, say."""
    sent, kept = [], []
    monkeypatch.setattr(finish, "post", lambda _config, text, **_id: sent.append(text) or DOWN)
    monkeypatch.setattr(finish, "queue_failed", lambda text, _id, day: kept.append((text, day)))
    config = MattermostConfig(url="https://chat.example.com", team="t", channel="training")
    today = date.today().isoformat()
    for day in ("2026-03-04", today):
        poster = Poster.for_config(config, "workout-1", day=day, spawn=lambda job: job())
        poster.start("log")
        poster.poll(0, "log")
    assert sent == ["Wed 4 Mar\nlog", "log"]
    assert kept == [("log", "2026-03-04"), ("log", today)]  # the outbox adds the day itself


@pytest.mark.parametrize("state", ["stopped", "lost", "changed"])
def test_a_workout_that_was_not_kept_is_not_offered_to_share(state):
    status = finish.PostStatus(state, "#training", 0, "")
    assert "coach --share" in finish.post_note(status)
    assert finish.post_note(status).startswith(finish.post_note(status, kept=False))
    assert "--share" not in finish.post_note(status, kept=False)


@pytest.mark.parametrize(("state", "error", "note"), [
    ("off", "", ""),
    ("posted", "", "Posted to #training."),
    ("unsure", "No answer. Check the channel", "Maybe posted: No answer. Check the channel."),
    ("unsure", "", "Maybe posted. Look in #training before you post it again."),
    ("lost", "Disk full", "Not posted: Disk full. coach --share tries again."),
])
def test_the_line_left_in_the_terminal(state, error, note):
    assert finish.post_note(finish.PostStatus(state, "#training", 0, error)) == note
