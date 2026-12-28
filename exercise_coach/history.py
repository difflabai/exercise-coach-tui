"""JSONL session history: one structured record per session (recommendations §7).

history.jsonl sits next to workout_log.txt in the XDG data dir and gets one
JSON line per session: a full session's normal end, a Ctrl-C stop (flagged
partial — it is not a completed session), and an --only partial run. It is
the structured mirror of the prose log — it powers the end-of-session
summary (vs. the previous session with the same title), "last time" beside
today's target, the training profile behind Rep, and the check for workouts
that are already done.

Durations come from the player's injectable clock (not time.time) so they
are testable. Reading is defensive: corrupt or truncated lines are skipped,
never fatal — a bad line can only ever cost its own record.
"""

import hashlib
import json
import math
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import NamedTuple

from .models import Cassette, Group
from .settings import atomic_write_bytes

SCHEMA_VERSION = 1

# Longest wall-clock duration still believed for records without active_seconds:
# past this the session was left open, not trained.
MAX_WALL_SECONDS = 3 * 3600


def history_file() -> Path:
    # Lazy import: state.py's DATA_DIR is patched in tests, read it live.
    from . import state
    return state.DATA_DIR / "history.jsonl"


# ---------------------------------------------------------------------------
# Building and writing records
# ---------------------------------------------------------------------------

def _group_record(group: Group) -> dict:
    return {
        "skipped": group.skipped,
        "exercises": [
            {
                "name": ex.name,
                "load": ex.load,
                "sets": [
                    {"target": s.reps, "actual": s.actual_reps,
                     "failure": s.failure, "timed": ex.timed}
                    for s in ex.sets
                ],
            }
            for ex in group.exercises
        ],
    }


def build_record(
    cassette: Cassette,
    duration_seconds: float,
    paces: dict[str, int],
    *,
    partial: bool = False,
    matched_name: str | None = None,
    group_pos: tuple[int, int] | None = None,
    timestamp: str | None = None,
    active_seconds: float | None = None,
    cassette_hash: str | None = None,
) -> dict:
    """Build one session record (pure — nothing is written).

    `duration_seconds` is the wall clock from player start to end, measured
    on the player's clock. `paces` is the session's per-exercise pace
    medians (player.session_paces()). `partial` marks any record that is not
    a completed full session — an --only run or a Ctrl-C abort — so
    last_session_for_title never uses it as a comparison baseline. A partial
    (--only) run additionally passes `group_pos` so only the played group is
    recorded, mirroring render_partial_log. `active_seconds` is the time
    actually spent training, without pauses and idle screens; `cassette_hash`
    is content_hash() of the source text. Both are left out when unknown."""
    if group_pos is not None:
        pi, gi = group_pos
        groups = [cassette.phases[pi].groups[gi]]
    else:
        groups = [g for phase in cassette.phases for g in phase.groups]
    record = {
        "schema_version": SCHEMA_VERSION,
        "timestamp": timestamp or datetime.now().isoformat(timespec="seconds"),
        "title": cassette.meta.get("title", "Workout"),
        "program": cassette.meta.get("program", ""),
        "partial": partial,
        "matched_name": matched_name,
        "duration_seconds": int(round(duration_seconds)),
        "groups": [_group_record(g) for g in groups],
        "paces": dict(paces),
    }
    if active_seconds is not None:
        record["active_seconds"] = int(round(active_seconds))
    if cassette_hash is not None:
        record["cassette_hash"] = cassette_hash
    return record


def append_record(record: dict) -> bool:
    """Append one JSON line. Best-effort: never interrupts a workout. False
    when it could not be written."""
    try:
        path = history_file()
        path.parent.mkdir(parents=True, exist_ok=True)
        line = json.dumps(record).encode() + b"\n"
        with open(path, "a+b") as f:
            if f.seek(0, 2):
                f.seek(-1, 2)
                if f.read(1) != b"\n":  # a write cut short must not swallow this record too
                    line = b"\n" + line
            f.write(line)
    except (OSError, TypeError, ValueError):
        return False
    return True


def replace_record(old: dict, new: dict) -> bool:
    """Put a corrected record in the place of the one append_record wrote. If
    that is no longer in the file, append it. False when neither worked."""
    path = history_file()
    try:
        before, found, after = path.read_bytes().rpartition(json.dumps(old).encode())
        if found:
            atomic_write_bytes(path, before + json.dumps(new).encode() + after)
            return True
    except FileNotFoundError:
        pass
    except (OSError, TypeError, ValueError):
        return False
    return append_record(new)


# ---------------------------------------------------------------------------
# Reading
# ---------------------------------------------------------------------------

def read_records() -> list[dict]:
    """Every parseable record, in file (chronological) order.

    Corrupt, truncated, or non-object lines are skipped — a history file
    damaged mid-line must never break the summary or a future --stats."""
    try:
        lines = history_file().read_text(encoding="utf-8", errors="replace").split("\n")
    except OSError:
        return []
    records = []
    for line in lines:
        line = line.strip()
        if not line:
            continue
        try:
            record = json.loads(line)
        except (ValueError, RecursionError):
            continue
        if isinstance(record, dict):
            records.append(record)
    return records


def last_session_for_title(title: str) -> dict | None:
    """The most recent full-session record with this title, or None.

    Partial records (--only runs and Ctrl-C aborts) are ignored: comparing
    a full session against a single-group detour or a cut-short run would
    make the summary deltas nonsense."""
    for record in reversed(read_records()):
        if record.get("title") == title and not record.get("partial"):
            return record
    return None


def _as_list(value) -> list:
    """The value if it is a list, else [] — a hand-edited container of the
    wrong type (null, number, ...) must cost its own contents, not crash."""
    return value if isinstance(value, list) else []


def _record_exercises(record: dict) -> Iterator[tuple[dict, list[dict]]]:
    """(exercise, its sets) for every well-formed exercise in a record."""
    for group in _as_list(record.get("groups")):
        if not isinstance(group, dict):
            continue
        for ex in _as_list(group.get("exercises")):
            if isinstance(ex, dict):
                yield ex, [s for s in _as_list(ex.get("sets")) if isinstance(s, dict)]


def _recorded_reps(sets: list[dict]) -> tuple[int, ...]:
    """The actual reps (or seconds) of every set that was recorded."""
    return tuple(
        s["actual"] for s in sets
        if isinstance(s.get("actual"), int) and not isinstance(s["actual"], bool)
    )


def record_set_counts(record: dict) -> tuple[int, int, int]:
    """(done, skipped, failed) set counts for a record.

    Done = recorded without a reported failure; skipped = never recorded
    (skipped groups, or a session cut short by Ctrl-C). Shape-defensive
    like read_records: a hand-mangled record must not crash the summary."""
    done = skipped = failed = 0
    for _, sets in _record_exercises(record):
        for s in sets:
            if s.get("failure"):
                failed += 1
            elif s.get("actual") is not None:
                done += 1
            else:
                skipped += 1
    return done, skipped, failed


def record_reps(record: dict) -> int:
    """All the reps in a record. Holds are left out: they count seconds."""
    return sum(
        sum(_recorded_reps([s for s in sets if s.get("timed") is not True]))
        for _, sets in _record_exercises(record)
    )


def _seconds(value) -> int:
    """A JSON number as whole seconds; 0 for anything malformed."""
    if isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value):
        return int(value)
    return 0


def record_duration(record: dict) -> int:
    """A record's wall-clock duration_seconds; 0 for anything malformed."""
    return _seconds(record.get("duration_seconds"))


def record_active_duration(record: dict) -> int:
    """Seconds actually trained, or 0 when unknown.

    Records from before active_seconds fall back to the wall clock, unless
    it says the session was left open. 0 means "do not compare"."""
    active = _seconds(record.get("active_seconds"))
    if active > 0:
        return active
    wall = record_duration(record)
    return wall if 0 < wall <= MAX_WALL_SECONDS else 0


def record_date(record: dict) -> date | None:
    """The calendar day of a record, or None when its timestamp is malformed."""
    try:
        return datetime.fromisoformat(record["timestamp"]).date()
    except (KeyError, TypeError, ValueError):
        return None


# ---------------------------------------------------------------------------
# Done-detection
# ---------------------------------------------------------------------------

def content_hash(source_text: str) -> str:
    """The identity of a workout, however it got here.

    A pasted cassette and the downloaded file must match, so JSON is hashed
    by value and other text without line-ending and trailing-space noise."""
    text = source_text.removeprefix("\ufeff").strip()
    try:
        text = json.dumps(json.loads(text), sort_keys=True, separators=(",", ":"))
    except (ValueError, RecursionError):
        text = "\n".join(line.rstrip() for line in text.splitlines())
    return hashlib.sha256(text.encode("utf-8", "surrogatepass")).hexdigest()


def completed_hashes(*, records: list[dict] | None = None) -> set[str]:
    """content_hash() of every workout that was played to the end."""
    return {
        record["cassette_hash"]
        for record in (read_records() if records is None else records)
        if not record.get("partial") and isinstance(record.get("cassette_hash"), str)
    }


# ---------------------------------------------------------------------------
# Last time / training profile
#
# These read the whole file when `records` is not given: call them when a
# session starts or ends, not once per frame.
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class LastPerformance:
    date: date | None
    load: str  # "" when there was none, or the record predates loads
    sets: tuple[int, ...]  # reps (or seconds) of each recorded set, in order
    timed: bool = False


def _name_key(name) -> str:
    return " ".join(str(name).split()).casefold()


def last_performance(
    name: str,
    *,
    records: list[dict] | None = None,
    current_hash: str | None = None,
) -> LastPerformance | None:
    """What was done the last time this exercise came up, or None.

    Partial records count: the sets were done. The exception is an aborted
    run of `current_hash`, the workout being played now: those sets belong
    to this session, resumed. When a record has the exercise twice, the later
    one is used, so a warmup feeler does not hide the working sets."""
    key = _name_key(name)
    for record in reversed(read_records() if records is None else records):
        aborted = record.get("partial") and record.get("matched_name") is None
        if aborted and current_hash and record.get("cassette_hash") == current_hash:
            continue
        for ex, sets in reversed(list(_record_exercises(record))):
            reps = _recorded_reps(sets)
            if reps and _name_key(ex.get("name")) == key:
                load = ex.get("load")
                return LastPerformance(
                    date=record_date(record),
                    load=load if isinstance(load, str) else "",
                    sets=reps,
                    timed=any(s.get("timed") is True for s in sets),
                )
    return None


class TrainingProfile(NamedTuple):
    sessions: int
    sessions_this_week: int
    week_streak: int


def _week_start(day: date) -> date:
    return day - timedelta(days=day.weekday())


def training_profile(today: date, *, records: list[dict] | None = None) -> TrainingProfile:
    """How much training the history holds, up to and including `today`.

    A session is a calendar day with at least one recorded set, so stopping
    and resuming, or adding an --only run, never counts twice. `week_streak`
    is the number of consecutive Monday-to-Sunday weeks with a session,
    ending this week, or last week while this one is still empty."""
    days = {
        day
        for record in (read_records() if records is None else records)
        if (day := record_date(record)) is not None and day <= today
        and any(_recorded_reps(sets) for _, sets in _record_exercises(record))
    }
    weeks = {_week_start(day) for day in days}
    this_week = _week_start(today)
    week = this_week if this_week in weeks else this_week - timedelta(weeks=1)
    streak = 0
    while week in weeks:
        streak += 1
        week -= timedelta(weeks=1)
    return TrainingProfile(
        sessions=len(days),
        sessions_this_week=sum(_week_start(day) == this_week for day in days),
        week_streak=streak,
    )
