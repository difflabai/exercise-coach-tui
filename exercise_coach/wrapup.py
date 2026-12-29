"""What a finished workout leaves behind: an entry in the log, a record in the
history, and the text to share.

There is exactly one of each per workout. A correction on the finish screen
rewrites all three, so they never disagree.
"""

import json
import time
from collections.abc import Callable
from dataclasses import asdict, dataclass, replace
from datetime import datetime
from pathlib import Path

from .history import (
    append_record,
    build_record,
    last_session_for_title,
    read_records,
    record_active_duration,
    record_reps,
    replace_record,
)
from .models import Cassette
from .settings import atomic_write_text
from .share import render_share_text, shared_phases
from .state import logged_entry, replace_log, save_log
from .ui import PostStatus, versus_line

# ---------------------------------------------------------------------------
# The last finished workout, for `coach --share`
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class LastWorkout:
    title: str
    finished: str       # ISO timestamp
    text: str           # what is shared, without the code block
    post_id: str        # the same for every attempt to post this workout
    post: str = "off"   # what became of the post: a ui.POST_STATES key


def last_workout_file() -> Path:
    # Lazy import: state.py's DATA_DIR is patched in tests, read it live.
    from . import state
    return state.DATA_DIR / "last_workout.json"


def load_last() -> LastWorkout | None:
    try:
        last = LastWorkout(**json.loads(last_workout_file().read_text(encoding="utf-8")))
    except (OSError, TypeError, ValueError):
        return None
    return last if all(isinstance(value, str) for value in asdict(last).values()) else None


def save_last(last: LastWorkout) -> None:
    """Best-effort: the log and the history hold the workout itself."""
    try:
        atomic_write_text(last_workout_file(), json.dumps(asdict(last), indent=2))
    except OSError:
        pass


# ---------------------------------------------------------------------------
# Saving a finished workout
# ---------------------------------------------------------------------------

def anything_done(cassette: Cassette) -> bool:
    return any(
        s.actual_reps is not None
        for phase in cassette.phases for group in phase.groups
        for ex in group.exercises for s in ex.sets
    )


def posts_by_itself(cassette: Cassette) -> bool:
    """Is this worth posting without being asked? Not when most of what would
    be posted was skipped: that workout was cut short, or only looked at."""
    sets = [
        s for phase in shared_phases(cassette) for group in phase.groups
        for ex in group.exercises for s in ex.sets
    ]
    done = sum(s.actual_reps is not None for s in sets)
    return done > 0 and 2 * done >= len(sets)


class Wrapup:
    """Saves one finished workout: `save` writes it, and rewrites it after a
    correction. `saved` is False when the disk did not take it.

    `now` says when it ended, which is part of everything that is written.
    That makes it possible to save it `again`, when nobody knows how far an
    earlier attempt got: what is there already is replaced."""

    def __init__(
        self, cassette: Cassette, *, seconds: float, active: float, paces: dict[str, int],
        cassette_hash: str | None, now: Callable[[], datetime] = datetime.now,
        again: bool = False,
    ) -> None:
        self.cassette = cassette
        self.saved = False
        self._ended = now()
        self._facts = {
            "duration_seconds": seconds, "active_seconds": active, "paces": paces,
            # A workout that was only skipped through is still to be done.
            "cassette_hash": cassette_hash if anything_done(cassette) else None,
            "timestamp": self._ended.isoformat(timespec="seconds"),
        }
        self.record = build_record(cassette, **self._facts)
        self.previous = last_session_for_title(self.record["title"])
        self._entry: str | None = None  # as it stands in the log
        self._recorded = False          # `record` is in the history
        self._latest = True             # no later workout is on file for --share
        self.last = LastWorkout(
            title=str(self.record["title"]), finished=self.record["timestamp"],
            text=render_share_text(cassette),
            post_id=f"{self.record['timestamp']} {cassette_hash or self.record['title']}",
        )
        if again:
            self._find_earlier()

    def _find_earlier(self) -> None:
        def same(record: dict) -> bool:
            return not record.get("partial") and all(
                record.get(key) == self.record.get(key)
                for key in ("timestamp", "title", "cassette_hash")
            )

        record = next(filter(same, read_records()), None)
        if record is not None:
            self.record, self._recorded = record, True
        self._entry = logged_entry(self.cassette, self._ended)
        last = load_last()
        if last is None:
            return
        if last.post_id == self.last.post_id:
            corrected = last.text != self.last.text and last.post in ("posted", "unsure")
            self.last = replace(self.last, post="changed" if corrected else last.post)
        else:
            self._latest = last.finished <= self.last.finished

    def save(self) -> None:
        old, self.record = self.record, build_record(self.cassette, **self._facts)
        recorded = replace_record(old, self.record) if self._recorded else append_record(self.record)
        self._recorded = self._recorded or recorded
        try:
            if self._entry is None:
                self._entry = save_log(self.cassette, self._ended)
            else:
                self._entry = replace_log(self._entry, self.cassette)
            self.saved = recorded
        except OSError:
            self.saved = False
        self._remember(text=render_share_text(self.cassette))

    def posted(self, status: PostStatus) -> None:
        self._remember(post=status.state)

    def _remember(self, **changes: str) -> None:
        self.last = replace(self.last, **changes)
        if self._latest and anything_done(self.cassette):
            save_last(self.last)

    @property
    def seconds(self) -> int:
        """Training time, for the screen."""
        return record_active_duration(self.record)

    def versus(self) -> str:
        """How it compares with the last session of the same title."""
        if self.previous is None:
            return ""
        return versus_line(
            self.seconds, record_active_duration(self.previous),
            record_reps(self.record), record_reps(self.previous),
        )


def save_finished(
    cassette: Cassette, *, seconds: float, active: float, ended: float, cassette_hash: str | None,
) -> Wrapup:
    """Save a workout of which only the progress was kept: the disk was full
    when it ended, or the app was killed right then. Dropping the progress once
    it is `saved` is up to the caller."""
    if not 0 < ended <= time.time():
        ended = time.time()
    wrapup = Wrapup(
        cassette, seconds=seconds, active=active, paces={}, cassette_hash=cassette_hash,
        now=lambda: datetime.fromtimestamp(ended), again=True,
    )
    wrapup.save()
    return wrapup
