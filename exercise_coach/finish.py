"""The finish screen, and the posting that happens on it.

By the time it opens the workout is saved, so closing the terminal here loses
nothing. What is left is optional: look, copy, correct a set, share.
"""

import math
import queue
import threading
import time
from collections.abc import Callable
from dataclasses import replace

from rich.live import Live

from .buddy import Mood
from .events import Event
from .mattermost import MattermostConfig, PostResult, dated, post, queue_failed
from .models import Cassette
from .screens import CALM_FRAME, FRAME, Place, Session, edit_set_screen, run_screen
from .share import as_code_block, copy_to_clipboard, render_share_text
from .tts import terminate_say
from .ui import (
    FINISH_SECONDS,
    PostStatus,
    build_finish_panel,
    build_overview,
    build_progress_bar,
    render_layout,
)

COPIED_SECONDS = 2.0
TAPPING_SECONDS = 1.0  # Enters closer together than this belong together...
TAPPED_OUT = 3.0       # ...but this long after the screen opened, each one counts


def _on_a_thread(job: Callable[[], None]) -> None:
    threading.Thread(target=job, name="poster", daemon=True).start()


class Poster:
    """Gets the finished workout into the channel, one post at a time.

    `state` is one of ui.POST_STATES. `send` blocks, so it runs on a thread of
    its own (`spawn`); `poll` collects its result. `keep` stores a text that
    was definitely not posted, to be sent another day. `note` hears of every
    change, and of a post before it goes out: a kill can come at any time, and
    the next start has to know that there may be one."""

    def __init__(
        self, channel: str, send: Callable[[str], PostResult], keep: Callable[[str], bool], *,
        auto: bool = True, countdown: float = 8,
        spawn: Callable[[Callable[[], None]], None] = _on_a_thread,
        note: Callable[[PostStatus], None] = lambda _status: None,
    ) -> None:
        self.channel = channel
        self.state = "countdown" if auto else "stopped"
        self.error = ""
        self._send, self._keep, self._spawn, self._note = send, keep, spawn, note
        self._countdown = countdown
        self._due = math.inf  # when the countdown ends; inf while it is on hold
        self._results: queue.SimpleQueue[PostResult] = queue.SimpleQueue()
        self._text = ""

    @classmethod
    def for_config(
        cls, config: MattermostConfig, post_id: str, *, day: str = "", **options,
    ) -> "Poster":
        """`post_id` names this workout: the same for every attempt and edit.
        `day` is the ISO date it was done on."""
        return cls(
            f"#{config.channel}",
            lambda text: post(config, dated(text, day), post_id=post_id),
            lambda text: queue_failed(text, post_id, day),
            auto=config.auto_post, countdown=config.countdown_seconds, **options,
        )

    def _become(self, state: str, error: str = "") -> None:
        self.state, self.error = state, error
        self._note(self.status(0))

    def arm(self, at: float) -> None:
        """Start the countdown at `at`, from the top."""
        self._due = at + self._countdown

    def hold(self) -> None:
        self._due = math.inf

    def stop(self) -> None:
        if self.state == "countdown":
            self._become("stopped")

    def start(self, text: str) -> None:
        """Post now, unless that is under way or done."""
        if self.state in ("sending", "posted"):
            return
        self._text = text
        self._become("sending")
        self._spawn(lambda: self._results.put(self._attempt(text)))

    def _attempt(self, text: str) -> PostResult:
        try:
            return self._send(text)
        except Exception:  # without a result the screen would wait for ever
            return PostResult(False, "Something went wrong while posting", ambiguous=True)

    def _kept(self, text: str) -> str:
        return "failed" if self._keep(text) else "lost"

    def poll(self, now: float, text: str) -> None:
        """Start when the countdown is over; notice when a post is finished."""
        if self.state == "countdown" and now >= self._due:
            self.start(text)
        if self.state != "sending" or self._results.empty():
            return
        result = self._results.get()
        if result.ok:
            self._become("posted")
        elif result.ambiguous:
            self._become("unsure", result.error)
        else:
            self._become(self._kept(self._text), result.error)

    def changed(self, text: str) -> None:
        """The workout was corrected."""
        if self.state in ("posted", "unsure"):
            self._become("changed")
        elif self.state == "failed":
            self._keep(text)  # replaces the old one in the outbox

    def give_up(self) -> None:
        """Leave now. A post under way may or may not arrive."""
        self.stop()
        if self.state == "sending":
            self._become("unsure")

    def abandon(self, text: str) -> None:
        """The app is being killed: what would have been posted goes out next
        time. One that is on its way may arrive, so it is left alone. It stays
        noted as "sending": nobody is there to read that its fate is unclear,
        so the next start says it."""
        if self.state == "countdown":
            self._become(self._kept(text))
        elif self.state == "sending":
            self.state = "unsure"

    def status(self, now: float) -> PostStatus:
        left = self._countdown if self._due == math.inf else self._due - now
        seconds = min(math.ceil(self._countdown), max(0, math.ceil(left)))
        return PostStatus(self.state, self.channel, seconds, self.error)


def post_note(status: PostStatus, *, kept: bool = True) -> str:
    """What became of the post, in a line for after the screen has closed.
    `kept`: coach --share has this workout. It has none that was only skipped
    through, and would post the one before."""
    why = f": {status.error}" if status.error else ""
    note, share = {
        "posted": (f"Posted to {status.channel}.", ""),
        "stopped": ("Not posted.", " coach --share posts it."),
        "failed": (
            f"Not posted{why}. It is saved and goes out next time, or now with coach --sync.", "",
        ),
        "lost": (f"Not posted{why}.", " coach --share tries again."),
        # The error, if there is one, already sends the user to the channel.
        "unsure": (
            f"Maybe posted{why or f'. Look in {status.channel} before you post it again'}.", "",
        ),
        "changed": (
            f"Corrected after it went to {status.channel}.", " coach --share posts the new one.",
        ),
    }.get(status.state, ("", ""))
    return note + share if kept else note


def finish_screen(
    live: Live, cassette: Cassette,
    *,
    seconds: int, versus: Callable[[], str] = str, bar: tuple[str, str] = ("", ""),
    place: str = "", poster: Poster | None = None, session: Session | None = None,
    auto_copy: bool = False,
    now: Callable[[], float] = time.time,
    read_key: Callable[[], str] | None = None,
    sleep: Callable[[float], None] = time.sleep,
) -> PostStatus:
    """How it went, and the text to share. Returns what became of the post.

    Enter leaves, but never drops a post: during the countdown it posts at
    once, and the screen closes when that has worked. The Enters of someone
    who is still tapping through the last sets do nothing, for a few seconds at
    most, and the key line does not offer Enter until it works. Ctrl-C leaves
    without posting. After a set was corrected, `versus` is asked again;
    saving the correction is up to session.on_fix. `place` is the header's
    right end. With `auto_copy` the text is copied by itself, also after a
    correction."""
    session = session or Session(finished=True)
    io = {"now": now, "read_key": read_key, "sleep": sleep}
    opened = now()
    enter_from = opened + FINISH_SECONDS
    lines, comparison = render_share_text(cassette), versus()
    leaving = False
    copied_at = refused_at = -math.inf
    drawn = on_clipboard = False
    to_copy = auto_copy
    fixed: Place | None = None
    if poster is not None:
        poster.arm(opened + FINISH_SECONDS)

    def copy() -> bool:
        nonlocal on_clipboard
        on_clipboard = bool(copy_to_clipboard(as_code_block(lines)))
        return on_clipboard

    def tick() -> Event | None:
        nonlocal leaving, copied_at, to_copy
        if to_copy and drawn:  # a clipboard tool may be slow: show the screen first
            to_copy = False
            if copy() and (poster is None or poster.state != "countdown"):
                copied_at = now()
        if poster is None:
            return None
        poster.poll(now(), as_code_block(lines))
        if leaving and poster.state == "posted":
            return Event.DONE
        if poster.state != "sending":
            leaving = False  # it did not work: stay and say so
        return None

    def enter_works() -> bool:
        pending = poster is None or poster.state in ("countdown", "sending", "stopped")
        return now() >= enter_from or not pending

    def render() -> None:
        nonlocal drawn
        drawn = True
        panel = build_finish_panel(
            cassette, lines, seconds=seconds, versus=comparison, bar=bar,
            post=poster.status(now()) if poster else None,
            # With no channel there is nothing else to say, so it stays.
            copied=on_clipboard if poster is None else now() - copied_at < COPIED_SECONDS,
            age=now() - opened, enter=enter_works(),
        )
        render_layout(
            live, replace(build_overview(cassette, -1, -1), place=place), panel,
            build_progress_bar(cassette), mood=Mood.FINISHED, now=now(),
            profile=session.profile, since=opened,
            warning="! could not copy" if now() - refused_at < COPIED_SECONDS else None,
        )

    def edit() -> None:
        nonlocal fixed, lines, comparison, on_clipboard, to_copy
        if poster is not None:
            poster.hold()
        corrected = edit_set_screen(live, cassette, start=fixed, session=session, **io)
        if corrected is not None:
            fixed, lines, comparison = corrected, render_share_text(cassette), versus()
            on_clipboard, to_copy = False, auto_copy
        if poster is not None:
            if corrected is not None:
                poster.changed(as_code_block(lines))
            poster.arm(now())

    def takes(key: str) -> bool:
        nonlocal leaving, copied_at, refused_at, enter_from
        state = poster.state if poster is not None else "off"
        if key == "enter" and not enter_works():
            enter_from = max(enter_from, min(now() + TAPPING_SECONDS, opened + TAPPED_OUT))
        elif key == "enter" and state in ("countdown", "sending"):
            leaving = True
            poster.start(as_code_block(lines))
        elif key == "t" and poster is not None:
            poster.start(as_code_block(lines))
        elif key == "x" and poster is not None:
            poster.stop()
        elif key == "e" and state != "sending":
            edit()
        elif key == "c":
            if copy():
                copied_at = now()
            else:
                refused_at = now()
        else:
            return False
        return True

    try:
        # Everything is saved, so there is nothing to suspend: Ctrl-Z would
        # only bring back a finished workout.
        run_screen(
            live, render, {"enter": Event.DONE}, tick=tick, takes=takes, suspendable=False,
            frame=lambda: FRAME if now() - opened < 5 else CALM_FRAME, **io,
        )
    except KeyboardInterrupt:
        session.quit = True
        terminate_say()
        if poster is not None:
            poster.give_up()
    except SystemExit:
        if poster is not None:
            poster.abandon(as_code_block(lines))
        raise
    return poster.status(now()) if poster is not None else PostStatus()
