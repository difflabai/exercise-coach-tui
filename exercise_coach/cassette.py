"""Cassette loading, parsing, validation, and pure cassette queries.

Also home of the legacy text data model (`Exercise`) and its parsers,
kept for text-input backward compatibility.
"""

import hashlib
import json
import math
import re
import sys
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from rich.console import Console

from .models import (
    Cassette,
    ContextExercise,
    ExerciseData,
    Group,
    Phase,
    Reps,
    SetData,
    TimedCue,
)
from .widgets import flat

# ---------------------------------------------------------------------------
# Legacy data model (for text input backward compat)
# ---------------------------------------------------------------------------

SET_RE = re.compile(
    r"(\d+)"           # total sets
    r"(?:\[(\d+)\])?"  # optional [completed]
    r"[×x]"            # separator
    r"(\d+)(s)?"       # reps or seconds
)


@dataclass
class Exercise:
    name: str
    total_sets: int
    reps: int
    timed: bool
    weight: str
    phase: str
    completed_sets: int = 0

    @property
    def done(self) -> bool:
        return self.completed_sets >= self.total_sets


def parse_exercise(line: str) -> Exercise | None:
    line = flat(line).strip()
    if not line:
        return None
    parts = [p.strip() for p in line.split("|")]
    if not parts:
        return None
    first = parts[0]
    m = SET_RE.search(first)
    if not m:
        return None
    name = first[: m.start()].strip()
    total_sets = int(m.group(1))
    completed = int(m.group(2)) if m.group(2) else 0
    reps = int(m.group(3))
    timed = m.group(4) == "s"
    weight = parts[1].strip() if len(parts) > 1 else ""
    phase = parts[2].strip() if len(parts) > 2 else ""
    return Exercise(
        name=name, total_sets=total_sets, reps=reps, timed=timed,
        weight=weight, phase=phase, completed_sets=completed,
    )


def parse_workout(text: str) -> list[Exercise]:
    exercises = []
    for line in text.splitlines():
        ex = parse_exercise(line)
        if ex:
            exercises.append(ex)
    return exercises


# ---------------------------------------------------------------------------
# Cassette loading
# ---------------------------------------------------------------------------

# Schema versions this player fully understands. Unknown (future) versions
# get a one-line stderr warning and best-effort parsing — never a crash.
KNOWN_VERSIONS = ("1.0", "1.1", "1.2")

MAX_ROUNDS = 1000
MAX_REPS = 100_000
MAX_REST = 24 * 3600


# Cassettes are written by hand and by models, so any field may hold anything.
# What the player, the log and the terminal get is settled here, once.

def _line(value: object) -> str | None:
    """Text for one line; None when there is none."""
    return flat(value) if value else None


def _paragraphs(value: object) -> str | None:
    return "\n".join(flat(line) for line in str(value).splitlines()) if value else None


def _items(value: object) -> list:
    return value if isinstance(value, list) else []


def _is_number(value: object) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def _reps(value: object) -> int:
    """A target that is a plain number, also in quotes, as an int; anything
    else keeps its wording."""
    if isinstance(value, str) and re.fullmatch(r"0|[1-9]\d{0,4}", value, re.ASCII):
        return int(value)
    plain = isinstance(value, int) and not isinstance(value, bool) and 0 <= value <= MAX_REPS
    return value if plain else Reps(flat(value))


def rest_seconds(value: object) -> int | None:
    """A rest that can be counted down, else None."""
    return int(value) if _is_number(value) and 0 <= value <= MAX_REST else None


def _cues(value: object) -> list[TimedCue]:
    return [
        TimedCue(at_seconds=c["at_seconds"], line=flat(c["line"]))
        for c in _items(value)
        if isinstance(c, dict) and _is_number(c.get("at_seconds")) and c.get("line")
    ]


def load_cassette(path: str) -> Cassette:
    """Load and validate a cassette JSON file."""
    return load_cassette_from_dict(json.loads(Path(path).read_text()))


def load_cassette_from_dict(data: dict, rest_fallback: int = 75) -> Cassette:
    """Build a Cassette from a parsed JSON dict.

    Unknown fields anywhere are silently ignored (forward compat), and a value
    of the wrong kind is read as well as it can be: it must not end a workout.
    `rest_fallback` applies only when neither the group nor meta.rest_default
    provides a rest (an out-of-spec but tolerated cassette) — the CLI passes
    the persisted rest_default here so the config's promise holds even then.
    """
    version = data.get("version", "1.0")
    if version not in KNOWN_VERSIONS:
        print(
            f"Warning: unknown cassette version {version!r} "
            f"(supported: {', '.join(KNOWN_VERSIONS)}); attempting best-effort playback.",
            file=sys.stderr,
        )

    meta = {k: flat(v) if isinstance(v, str) else v for k, v in data.get("meta", {}).items()}
    rest_default = rest_seconds(meta.get("rest_default"))
    if rest_default is None:
        rest_default = rest_fallback

    phases = []
    for phase_data in data.get("phases", []):
        groups = []
        for g in phase_data.get("groups", []):
            rest = rest_seconds(g.get("rest"))
            if rest is None:
                rest = rest_default

            rounds = int(g.get("rounds", 1))
            if rounds > MAX_ROUNDS:
                raise ValueError(f"{rounds} rounds")
            exercises = []
            for ex in g.get("exercises", []):
                sets = [SetData(reps=_reps(s["reps"])) for s in ex.get("sets") or []]
                # If sets not specified, generate from rounds
                if not sets:
                    default_reps = _reps(ex.get("reps", 0))
                    sets = [SetData(reps=default_reps) for _ in range(rounds)]
                elif len(sets) < rounds:
                    # An explicit sets list shorter than the group's rounds
                    # would crash playback with an IndexError mid-workout;
                    # pad by repeating the last set's target.
                    print(
                        f"Warning: {ex['name']!r} lists {len(sets)} sets for "
                        f"{rounds} rounds; padding with the last set's target.",
                        file=sys.stderr,
                    )
                    sets.extend(
                        SetData(reps=sets[-1].reps) for _ in range(rounds - len(sets))
                    )
                exercises.append(ExerciseData(
                    name=flat(ex["name"]), load=_line(ex.get("load")) or "",
                    timed=bool(ex.get("timed", False)), sets=sets,
                    tempo=_line(ex.get("tempo")),
                    per_side=bool(ex.get("per_side", False)),
                ))

            timed_cues = []
            for r, round_cues in enumerate(_items(g.get("voice_during_set"))):
                timed_cues.append(_cues(round_cues))
                # A cue at/past the hold's duration never fires (the hold
                # loop ends first). Playback tolerates it; say so loudly.
                hold = max(
                    (ex.sets[r].reps for ex in exercises if ex.timed and r < len(ex.sets)),
                    default=None,
                )
                if hold is not None:
                    for cue in timed_cues[-1]:
                        if cue.at_seconds >= hold:
                            print(
                                f"Warning: round {r + 1} cue at {cue.at_seconds}s "
                                f"is at or past the {hold}s hold — it will never fire.",
                                file=sys.stderr,
                            )

            groups.append(Group(
                type=flat(g.get("type", "straight")),
                rounds=rounds,
                rest=rest,
                exercises=exercises,
                voice_intro=_line(g.get("voice_intro")),
                voice_round_complete=[
                    _line(line) for line in _items(g.get("voice_round_complete"))
                ],
                voice_group_complete=_line(g.get("voice_group_complete")),
                voice_during_set=timed_cues,
                setup=_paragraphs(g.get("setup")),
            ))
        phases.append(Phase(
            type=flat(phase_data.get("type", "main")),
            voice_intro=_line(phase_data.get("voice_intro")),
            groups=groups,
        ))

    ctx = [
        ContextExercise(
            name=flat(c["name"]), note=_paragraphs(c["note"]) or "", voice=_line(c.get("voice")),
        )
        for c in data.get("context_exercises", [])
    ]

    return Cassette(
        version=version,
        meta=meta,
        phases=phases,
        context_exercises=ctx,
        voice_session_intro=_line(data.get("voice", {}).get("session_intro")),
        voice_session_complete=_line(data.get("voice", {}).get("session_complete")),
    )


def text_to_cassette(exercises: list[Exercise], rest: int) -> Cassette:
    """Wrap legacy parsed exercises in a cassette with no voice lines."""
    groups = []
    for ex in exercises:
        groups.append(Group(
            type="straight",
            rounds=ex.total_sets,
            rest=rest,
            exercises=[ExerciseData(
                name=ex.name,
                load=ex.weight,
                timed=ex.timed,
                sets=[SetData(reps=ex.reps) for _ in range(ex.total_sets)],
            )],
        ))
    return Cassette(
        version="1.1",
        meta={"date": "", "title": "Workout", "rest_default": rest},
        phases=[Phase(type="main", groups=groups)],
    )


def cassette_content_hash(path: str) -> str:
    """SHA256 of the cassette file contents for state verification."""
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


# ---------------------------------------------------------------------------
# Pure cassette queries (shared by state, ui, and player)
# ---------------------------------------------------------------------------

def all_groups(cassette: Cassette) -> list[tuple[int, int, Group]]:
    """Yield (phase_idx, group_idx, group) for every group in order."""
    result = []
    for pi, phase in enumerate(cassette.phases):
        for gi, group in enumerate(phase.groups):
            result.append((pi, gi, group))
    return result


def count_sets(cassette: Cassette) -> tuple[int, int]:
    """Return (total_sets, completed_sets) across the whole cassette."""
    total = 0
    done = 0
    for phase in cassette.phases:
        for group in phase.groups:
            for ex in group.exercises:
                total += len(ex.sets)
                done += sum(1 for s in ex.sets if s.actual_reps is not None)
    return total, done


def rounds_completed(group: Group) -> int:
    """Count how many full rounds are completed in a group."""
    if not group.exercises:
        return 0
    # A round is complete when all exercises have actual_reps for that round index
    for r in range(group.rounds):
        for ex in group.exercises:
            if r >= len(ex.sets) or ex.sets[r].actual_reps is None:
                return r
    return group.rounds


def group_done(group: Group) -> bool:
    """A group is done when it was skipped or all its rounds are complete."""
    if group.skipped or not group.exercises:
        return True
    return rounds_completed(group) >= group.rounds


def workout_done(cassette: Cassette) -> bool:
    """Is there nothing left to play?"""
    return all(group_done(group) for _, _, group in all_groups(cassette))


# ---------------------------------------------------------------------------
# Input handling
# ---------------------------------------------------------------------------

def read_file(path: str) -> str:
    """The text of a workout file. One that cannot be read ends the program."""
    try:
        return Path(path).read_text()
    except OSError as e:
        reason = e.strerror
    except ValueError:
        reason = "this is not a text file"
    print(f"Cannot read {path}: {reason}", file=sys.stderr)
    sys.exit(1)


def read_input(file_path: str | None) -> str:
    if file_path:
        return read_file(file_path)
    from .inbox import read_paste  # imports this module
    console = Console(stderr=True)
    console.print(
        "[bold cyan]Paste your workout below, then press Enter on an empty line:[/bold cyan]"
    )
    return ask(read_paste)


def ask[T](read: Callable[[], T]) -> T:
    """Run a prompt; Ctrl-C at it ends the program."""
    try:
        return read()
    except KeyboardInterrupt:
        Console(stderr=True).print("\nAborted.")
        sys.exit(130)


def parse_input(text: str, rest: int) -> tuple[Cassette, bool]:
    """Parse input text. Returns (cassette, is_json). Tries JSON first, then text format.

    `rest` is used for every text-input group, and as the last-resort
    fallback for JSON groups when neither the group nor meta.rest_default
    names one (so the persisted rest_default reaches such cassettes too)."""
    text = text.removeprefix("\ufeff")  # some editors put a byte order mark first
    stripped = text.strip()
    if stripped.startswith("{"):
        try:
            data = json.loads(stripped)
            if "phases" in data:
                c = load_cassette_from_dict(data, rest_fallback=rest)
                c._source = text
                return c, True
        except (
            AttributeError, IndexError, KeyError, OverflowError, RecursionError, TypeError, ValueError,
        ):
            pass
    exercises = parse_workout(text)
    c = text_to_cassette(exercises, rest)
    c._source = text
    return c, False
