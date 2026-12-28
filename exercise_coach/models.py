"""Cassette data model."""

import re
from dataclasses import dataclass, field


class Reps(int):
    """A target that is not a plain number, such as "8-10" or "AMRAP". It reads
    as it was written and counts as the first number in it, else as 0."""
    text: str

    def __new__(cls, text: object) -> "Reps":
        number = re.search(r"\d{1,6}", str(text), re.ASCII)
        self = super().__new__(cls, number[0] if number else 0)
        self.text = str(text)
        return self

    def __str__(self) -> str:
        return self.text


@dataclass
class SetData:
    reps: int  # target reps or seconds
    actual_reps: int | None = None
    failure: bool = False


@dataclass
class ExerciseData:
    name: str
    load: str
    timed: bool
    sets: list[SetData] = field(default_factory=list)
    tempo: str | None = None  # v1.2: display-only, e.g. "3s eccentric"
    per_side: bool = False  # v1.2: display rep target as "N/side"


@dataclass
class TimedCue:
    at_seconds: int
    line: str


@dataclass
class Group:
    type: str  # "straight", "superset", "circuit"
    rounds: int
    rest: int  # resolved (group.rest or meta.rest_default)
    exercises: list[ExerciseData] = field(default_factory=list)
    voice_intro: str | None = None
    voice_round_complete: list[str] = field(default_factory=list)
    voice_group_complete: str | None = None
    voice_during_set: list[list[TimedCue]] = field(default_factory=list)
    setup: str | None = None
    skipped: bool = False


@dataclass
class Phase:
    type: str  # "warmup", "main", "cooldown"
    voice_intro: str | None = None
    groups: list[Group] = field(default_factory=list)


@dataclass
class ContextExercise:
    name: str
    note: str
    voice: str | None = None


@dataclass
class Cassette:
    version: str
    meta: dict
    phases: list[Phase] = field(default_factory=list)
    context_exercises: list[ContextExercise] = field(default_factory=list)
    voice_session_intro: str | None = None
    voice_session_complete: str | None = None
    _source: str = ""  # raw input text for saving in state
