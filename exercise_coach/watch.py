"""The waiting screen: a workout starts by being downloaded, or pasted here."""

import time
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import NamedTuple

from rich.live import Live

from .audio import play_sound, sound_workout_found
from .buddy import BuddyProfile, Mood
from .events import Event
from .inbox import Candidate, Watcher
from .models import Cassette
from .screens import CALM_FRAME, FRAME, run_screen
from .term import take_paste
from .ui import (
    RecentSession,
    build_found_panel,
    build_idle_progress,
    build_recent,
    build_waiting_panel,
    compose,
    render_layout,
)

NOTICE_SECONDS = 5.0


class Arrival(NamedTuple):
    event: Event                        # DONE (play `cassette`), PASTE, or QUIT
    candidate: Candidate | None = None  # the file it came from
    cassette: Cassette | None = None
    text: str = ""                      # with PASTE: what was pasted, "" after a plain 'v'


def watch_screen(
    live: Live, watcher: Watcher, load: Callable[[Path], Cassette | None],
    *,
    recent: Sequence[RecentSession] = (), watching: str = "~/Downloads", posts_to: str = "",
    profile: BuddyProfile | None = None, notice: str = "",
    now: Callable[[], float] = time.time,
    read_key: Callable[[], str] | None = None,
    sleep: Callable[[float], None] = time.sleep,
) -> Arrival:
    """Wait for a workout file and offer it.

    `load` turns its path into a cassette, or None to ignore the file. Enter
    starts it, 'x' goes back to waiting, and a newer arrival takes its place.
    A workout pasted right here ends the screen too, as does 'v' for the
    line-by-line prompt. `notice` shows in the header for a moment."""
    overview = build_recent(recent, watching)
    found: Arrival | None = None
    opened = since = now()

    def showable(path: Path) -> Cassette | None:
        """The workout in the file, if there is one and its card can be drawn.
        Nobody chose this file, so nothing that is wrong with it may end the
        waiting: it would do so again at every start."""
        try:
            cassette = load(path)
            if cassette is not None:
                card = build_found_panel(cassette, posts_to=posts_to)
                compose(live.console, overview, card, build_idle_progress())
            return cassette
        except Exception:
            return None

    def tick() -> None:
        nonlocal found, since
        candidate = watcher.poll()
        cassette = showable(candidate.path) if candidate else None
        if cassette is not None:
            found, since = Arrival(Event.DONE, candidate, cassette), now()
            play_sound(sound_workout_found())

    def render() -> None:
        if found is not None:
            card = build_found_panel(found.cassette, age=now() - since, posts_to=posts_to)
        else:
            card = build_waiting_panel(watcher.scans, posts_to=posts_to)
        render_layout(
            live, overview, card, build_idle_progress(),
            mood=Mood.WATCHING if found is None else Mood.FOUND, now=now(),
            profile=profile, since=since,
            warning=notice if notice and now() - opened < NOTICE_SECONDS else None,
        )

    def takes(key: str) -> bool:
        nonlocal found, since
        if found is not None and key == "x":
            found, since = None, now()
            return True
        return key == "enter" and found is None

    ev = run_screen(
        live, render,
        {"enter": Event.DONE, "v": Event.PASTE, "paste": Event.PASTE, "q": Event.QUIT},
        tick=tick, takes=takes, now=now, read_key=read_key, sleep=sleep,
        frame=lambda: FRAME if found and now() - since < 1 else CALM_FRAME,
    )
    if ev is Event.DONE:
        return found
    return Arrival(ev, text=take_paste() if ev is Event.PASTE else "")
