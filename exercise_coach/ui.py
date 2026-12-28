"""What the workout looks like: plan, card, progress line, and the frame.

Builders are pure. They take the session's data (and, where something moves,
the seconds involved) and return size-less descriptions: an `Overview`, a
`Card`, a `ProgressBar`. Only `render_layout` knows the terminal: it lays the
three out so that the card and the progress line are always on screen and the
plan gets what is left.
"""

import math
import re
import time
from collections.abc import Sequence
from dataclasses import dataclass, field, replace
from datetime import date

from rich import box
from rich.console import Console
from rich.live import Live
from rich.segment import Segment
from rich.style import Style
from rich.table import Table
from rich.text import Text

from . import settings as user_settings
from .audio import settings as audio_settings
from .buddy import Mood, buddy_panel
from .cassette import count_sets, rounds_completed
from .history import (
    LastPerformance,
    record_active_duration,
    record_duration,
    record_set_counts,
)
from .models import Cassette, ExerciseData, Group, SetData
from .tts import CAPTION_DURATION, VoiceStatus, current_caption, voice_status
from .widgets import (
    BRIGHT,
    DONE,
    DOT,
    FAINT,
    HOT,
    LATE,
    LATE_BG,
    LATE_PULSE,
    MUTED,
    REP,
    REST,
    SHORT,
    WORK,
    Body,
    Card,
    Geometry,
    Hint,
    Line,
    Menu,
    big_rows,
    boxed,
    clock,
    cut,
    flat,
    geometry,
    header,
    hidden_row,
    key_line,
    largest_scale,
    numerals,
    seconds_left,
    set_marks,
    squeeze,
    stopwatch,
    text,
    time_bar,
    track,
    window,
)

# ---------------------------------------------------------------------------
# Words for a set
# ---------------------------------------------------------------------------

def format_rep_target(
    ex: ExerciseData, reps: int, *,
    timed_suffix: str = "", reps_suffix: str = "",
) -> str:
    """Display label for a set's rep target, with the v1.2 transforms.

    Base is "12" (reps) or "30s" (timed), plus the caller's context suffix
    (" reps" / " hold"). `per_side` turns the base into "12/side" / "30s/side"
    (the suffix is dropped — "/side" already reads as a complete target).
    `tempo` is appended after " · ". Display-only: log output never uses this.
    """
    if ex.timed:
        label = f"{reps}s"
        suffix = timed_suffix
    else:
        label = str(reps)
        suffix = reps_suffix
    if ex.per_side:
        label += "/side"
    elif suffix:
        label += suffix
    if ex.tempo:
        label += f" · {ex.tempo}"
    return label


def _targets(ex: ExerciseData, reps: int, **suffixes: str) -> list[str]:
    """The rep target with its tempo and, for when space is short, without."""
    full = format_rep_target(ex, reps, **suffixes)
    return [full, format_rep_target(replace(ex, tempo=None), reps, **suffixes)]


def _first_target(ex: ExerciseData) -> int:
    return ex.sets[0].reps if ex.sets else 0


def _amount(ex: ExerciseData, reps: int) -> str:
    return f"{reps}s" if ex.timed else str(reps)


def _unit(ex: ExerciseData) -> str:
    return "sec" if ex.timed else "/side" if ex.per_side else "reps"


def _load(ex: ExerciseData) -> str:
    return flat(ex.load).strip() if ex.load else ""


_PLAIN_LOAD = re.compile(r"(\d{1,4}(?:\.\d+)?)\s*(lbs?|kgs?|)", re.ASCII | re.IGNORECASE)


def plain_load(load: str) -> tuple[str, str] | None:
    """("70", "lbs") when the whole load is one plain weight, else None. Only
    those are ever drawn large: a misread weight is worse than a small one."""
    weight = _PLAIN_LOAD.fullmatch(str(load).strip())
    return weight.groups() if weight else None


def set_state(s: SetData) -> str:
    """How a set went against its target: todo, done, beat or short."""
    if s.actual_reps is None:
        return "todo"
    if s.actual_reps == s.reps:
        return "done"
    return "beat" if s.actual_reps > s.reps else "short"


def set_outcome(ex: ExerciseData, s: SetData) -> Text:
    """ "9, on target", "11, beat 9 by 2" or "7 of 9"."""
    actual, target = _amount(ex, s.actual_reps or 0), _amount(ex, s.reps)
    match set_state(s):
        case "beat":
            over = _amount(ex, s.actual_reps - s.reps)
            return text(f"{actual}, beat {target} by {over}", DONE)
        case "done":
            return text(f"{actual}, on target", DONE)
        case _:
            return text(f"{actual} of {target}", SHORT)


def just_did(ex: ExerciseData, round_idx: int, *, named: bool = True) -> Line | None:
    """The remark that repeats the last recorded set, which is what `e` fixes."""
    s = ex.sets[round_idx]
    if s.actual_reps is None:
        return None
    name = text("Just did  ", MUTED).append(f"{flat(ex.name)}  " if named else "")
    return lambda width: squeeze(name, [set_outcome(ex, s)], width)


# ---------------------------------------------------------------------------
# The plan
# ---------------------------------------------------------------------------

_PLAN_MARKS = {"current": "►", "done": "✓", "skipped": "–", "todo": " "}
NAME_COLUMN = 25


@dataclass(frozen=True)
class PlanRow:
    """One line of the plan: a heading, a note, an earlier session, or an
    exercise."""
    kind: str               # "heading", "note", "session", or a _PLAN_MARKS key
    name: str
    details: tuple[str, ...] = ()  # sets, reps and load; without tempo second
    column: int = NAME_COLUMN      # cells reserved for the name

    def line(self, width: int, accent: str) -> Text:
        if self.kind == "heading":
            return cut(text(f" {self.name}", f"bold {MUTED}"), width)
        if self.kind == "note":
            return cut(text(f"     {self.name}", MUTED), width)
        if self.kind == "session":
            name = Text("   ✓ ", no_wrap=True).append(flat(self.name))
            name.stylize(DONE, 0, 4)
            return squeeze(
                name, [text(d, MUTED) for d in self.details], width, pad=self.column + 5,
            )
        name = text(f" {_PLAN_MARKS[self.kind]} {self.name}")
        details = [text(f" {d}") for d in self.details]
        line = squeeze(name, details, width, pad=self.column + 5)
        line.style = {
            "current": f"bold {accent}", "todo": "",
        }.get(self.kind, MUTED)
        if self.kind == "done":
            line.stylize(DONE, 1, 2)
        return line


@dataclass(frozen=True)
class Overview:
    """The header line and the plan. Printed on its own it shows everything;
    `render_layout` asks for the rows that fit."""
    title: str
    place: str = ""                      # right end of the header: "MAIN 4/6"
    rows: tuple[PlanRow, ...] = ()
    position: tuple[int, int] = (-1, -1)  # (phase, group) of the playhead

    def header(self, width: int, warning: str = "") -> Text:
        return header(text(self.title, "bold"), self.place, width, warning)

    def plan(self, width: int, height: int, accent: str = WORK) -> list[Text]:
        """Exactly `height` rows. When not all fit: exercises only, from the
        current group on, and a count of the hidden ones."""
        rows = self.rows
        if len(rows) > height:
            rows = [row for row in rows if row.kind in _PLAN_MARKS] or rows[:max(0, height)]
        current = next((i for i, row in enumerate(rows) if row.kind == "current"), 0)
        return window([row.line(width, accent) for row in rows], current, height)

    def __rich_console__(self, console, options):
        yield self.header(options.max_width)
        yield from self.plan(options.max_width, len(self.rows))


def workout_title(cassette: Cassette) -> str:
    title = cassette.meta.get("title", "Workout")
    program = cassette.meta.get("program", "")
    return flat(f"{title} — {program}" if program else title)


def build_overview(cassette: Cassette, cur_phase: int, cur_group: int) -> Overview:
    """The plan of the whole workout: all phases, groups, and exercises."""
    rows: list[PlanRow] = []
    place, number = "", 0
    for pi, phase in enumerate(cassette.phases):
        rows.append(PlanRow("heading", str(phase.type).upper()))
        for gi, group in enumerate(phase.groups):
            number += 1
            is_current = (pi, gi) == (cur_phase, cur_group)
            if is_current:
                place = f"{str(phase.type).upper()} {number}/"
            rows += _group_rows(group, is_current)
    if cassette.context_exercises:
        rows.append(PlanRow("heading", "── Context ──"))
        rows += [
            PlanRow("note", f"{ctx.name}: {ctx.note}") for ctx in cassette.context_exercises
        ]
    return Overview(
        title=workout_title(cassette), place=f"{place}{number}" if place else "",
        rows=tuple(rows), position=(cur_phase, cur_group),
    )


def _group_rows(group: Group, is_current: bool) -> list[PlanRow]:
    done = rounds_completed(group)
    if is_current:
        kind = "current"
    elif group.skipped:
        kind = "skipped"
    else:
        kind = "done" if done >= group.rounds else "todo"
    rounds = str(group.rounds)
    if group.skipped:
        rounds += "[0]"
    elif kind != "todo":
        rounds += f"[{done}]"

    rows = []
    last = len(group.exercises) - 1
    for ei, ex in enumerate(group.exercises):
        connector = "  " if last == 0 else "┌ " if ei == 0 else "└ " if ei == last else "├ "
        load = f" | {_load(ex)}" if _load(ex) else ""
        rows.append(PlanRow(kind, f"{connector}{flat(ex.name)}", tuple(
            f"{rounds}×{target}{load}" for target in _targets(ex, _first_target(ex))
        )))
    return rows


@dataclass(frozen=True)
class RecentSession:
    day: date | None
    title: str
    sets: int
    seconds: int = 0  # 0 when unknown


def build_recent(sessions: Sequence[RecentSession], watching: str) -> Overview:
    """The waiting screen's plan: the last few sessions, newest first."""
    rows = []
    titles = max((text(s.title).cell_len for s in sessions[:4]), default=0)
    for s in sessions[:4]:
        day = f"{s.day:%a} {s.day.day:>2} {s.day:%b}" if s.day else " " * 10
        minutes = f"   {max(1, round(s.seconds / 60)):>2} min" if s.seconds > 0 else ""
        rows.append(PlanRow(
            "session", f"{day}   {flat(s.title)}", (f"{s.sets:>2} sets{minutes}",),
            column=13 + max(22, titles + 2),
        ))
    heading = [PlanRow("heading", "RECENT")] if rows else []
    return Overview("Exercise coach", f"watching {flat(watching)}", (*heading, *rows))


# ---------------------------------------------------------------------------
# Key lines
# ---------------------------------------------------------------------------

_FIX: Hint = ("e", "fix last")
_NAV: tuple[Hint, ...] = (("s", "skip"), ("b", "back"), ("j", "jump"), ("p", "pause"))
SET_KEYS: tuple[Hint, ...] = (
    ("Enter", "done"), ("0-9", "other count"), ("f", "failed"), *_NAV,
)
READY_KEYS: tuple[Hint, ...] = (("s", "skip"), ("b", "back"), ("p", "pause"))
HOLD_KEYS: tuple[Hint, ...] = (("Enter", "end early"), ("f", "broke earlier"), *READY_KEYS)
PAUSE_KEYS: tuple[Hint, ...] = (
    ("p", "resume"), ("Enter", "resume"), ("Ctrl-Z", "to shell"), ("Ctrl-C", "save and quit"),
)
CONTEXT_KEYS: tuple[Hint, ...] = (("Enter", "continue"), ("p", "pause"))
WAITING_KEYS: tuple[Hint, ...] = (("v", "paste"), ("q", "quit"))
FOUND_KEYS: tuple[Hint, ...] = (("Enter", "start"), ("x", "not this one"), *WAITING_KEYS)
JUMP_KEYS: tuple[Hint, ...] = (
    ("↑↓", "move"), ("→", "sets"), ("←", "close"), ("Enter", "go"), ("1-9", "row"),
    ("r", "redo"), ("Esc", "cancel"),
)
EDIT_KEYS: tuple[Hint, ...] = (("↑↓", "move"), ("Enter", "change"), ("Esc", "back"))


def _with_fix(first: Sequence[Hint], can_fix: bool, rest: Sequence[Hint]) -> tuple[Hint, ...]:
    return (*first, *((_FIX,) if can_fix else ()), *rest)


# ---------------------------------------------------------------------------
# Rows shared by the cards
# ---------------------------------------------------------------------------

def _name_row(ex: ExerciseData, lead: str = "") -> Line:
    """ "Goblet Squat  •  24kg" """
    name = Text.assemble((lead, MUTED), (flat(ex.name), "bold"))
    load = Text(DOT if _load(ex) else "").append(_load(ex), style="bold")
    return lambda width: squeeze(name, [load], width)


def _round_row(ex: ExerciseData, round_idx: int, rounds: int, then: str = "") -> Line:
    """ "Round 3 of 3  •  9 reps · 3s eccentric" """
    lead = text(f"Round {round_idx + 1} of {rounds}{DOT}")
    targets = _targets(ex, ex.sets[round_idx].reps, timed_suffix=" hold", reps_suffix=" reps")
    return lambda width: squeeze(lead, [text(f"{t}{then}") for t in targets], width)


def _last_row(last: LastPerformance | None) -> Line:
    """ "Last time  9  9  7  •  65 lbs", blank without an earlier session."""
    if last is None:
        return Text("")
    unit = "s" if last.timed else ""
    sets = text("Last time" + "".join(f"  {reps}{unit}" for reps in last.sets), MUTED)
    load = text(f"{DOT}{last.load}" if last.load else "", MUTED)
    return lambda width: squeeze(sets, [load], width)


def _superset_row(
    group: Group, round_idx: int, ex_idx: int, active: int, accent: str,
) -> Line:
    """ "► Lateral Raise  •  12 reps  •  15 lbs" """
    ex = group.exercises[ex_idx]
    if ex_idx == active:
        marker, marker_style, style = "►", "", f"bold {accent}"
    elif ex.sets[round_idx].actual_reps is not None:
        marker, marker_style, style = "✓", DONE, MUTED
    else:
        marker, marker_style, style = " ", "", ""
    name = text(f"{marker} {flat(ex.name)}", style)
    name.stylize(marker_style, 0, 1)
    load = f"{DOT}{_load(ex)}" if _load(ex) else ""
    tails = [
        text(f"{DOT}{target}{load}", style)
        for target in _targets(ex, ex.sets[round_idx].reps, reps_suffix=" reps")
    ]
    return lambda width: squeeze(name, tails, width)


def _set_head(
    group: Group, round_idx: int, ex_idx: int, last: LastPerformance | None, accent: str,
) -> tuple[tuple[Line, ...], Line]:
    """(the three head rows, what is left for the remark row)."""
    if len(group.exercises) == 1:
        ex = group.exercises[0]
        return (_name_row(ex), _round_row(ex, round_idx, group.rounds), _last_row(last)), Text("")
    rows = [
        _superset_row(group, round_idx, ei, ex_idx, accent)
        for ei in range(len(group.exercises))
    ]
    if len(rows) == 2:
        return (*rows, _last_row(last)), Text("")
    top = max(0, min(ex_idx - 1, len(rows) - 3))
    return tuple(rows[top:top + 3]), _last_row(last)


def _titled(title: str, group: Group, round_idx: int) -> str:
    """Grouped lifts have no round row, so the title carries the round."""
    if len(group.exercises) == 1:
        return title
    if title == "Set":
        title = "Superset" if group.type == "superset" else "Circuit"
    return f"{title} (Round {round_idx + 1} of {group.rounds})"


def _marks_row(
    group: Group, accent: str, now: tuple[int, int] | None = None, *,
    flash: tuple[int, int] | None = None, colour: str = "",
) -> Line:
    """One mark per set of the group; `now` is the (round, exercise) up next."""
    def mark(r: int, e: int) -> tuple[str, str]:
        ex = group.exercises[e]
        if r >= len(ex.sets):
            return "todo", ""
        s = ex.sets[r]
        shown = _amount(ex, s.reps if s.actual_reps is None else s.actual_reps)
        return "now" if (r, e) == now else set_state(s), shown

    rounds = [
        [mark(r, e) for e in range(len(group.exercises))] for r in range(group.rounds)
    ]
    return lambda width: set_marks(
        rounds, width, accent, active=now[1] if now else 0, flash=flash, colour=colour,
    )


def _bar_row(fraction: float, style: str, **options: str) -> Line:
    return lambda width: time_bar(fraction, width, style, **options)


def _number(
    numeral: str, style: str, labels: Sequence[str | Text] = (),
    second: tuple[str, str] | None = None,
) -> Body:
    words = [text(x, MUTED) if isinstance(x, str) else x for x in labels]
    return lambda width, rows, scale: numerals(
        numeral, scale, width, rows, style, words, second,
    )


def _in_place_of(number: Body, line: Text) -> Body:
    """A line where the number will be, as tall as that, so nothing moves."""
    def body(width: int, rows: int, scale: int) -> list[Text]:
        above = len(number(width, rows, scale)) - 1
        return [*(Text("") for _ in range(above)), cut(line, width)] if above >= 0 else []
    return body


def _count_look(ex: ExerciseData, count: int, target: int) -> tuple[str, list[str | Text]]:
    """Colour and labels of a rep count beside its target."""
    unit = _unit(ex)
    if count > target:
        return DONE, [text(f"+{count - target}", f"bold {DONE}"), unit]
    if count < target:
        return SHORT, [text(f"of {target}", SHORT), unit]
    return WORK, [unit]


# ---------------------------------------------------------------------------
# Cards: one per screen
# ---------------------------------------------------------------------------

def build_set_panel(
    group: Group, round_idx: int, ex_idx: int, *,
    typed: str = "", last: LastPerformance | None = None,
    flash: tuple[int, int] | None = None,
) -> Card:
    """A rep set. `typed` is the count being entered in place of the target;
    `last` is history.last_performance for the exercise."""
    ex = group.exercises[ex_idx]
    target = ex.sets[round_idx].reps
    count = int(typed) if typed else target
    style, labels = _count_look(ex, count, target)
    head, remark = _set_head(group, round_idx, ex_idx, last, WORK)
    return Card(
        title=_titled("Set", group, round_idx), accent=WORK, head=head,
        body=_number(str(count), style, labels, plain_load(_load(ex))),
        foot=(_marks_row(group, WORK, (round_idx, ex_idx), flash=flash), Text(""), remark),
        hints=(
            ("Enter", f"record {count}"), ("Backspace", "erase"), ("Esc", "clear"),
        ) if typed else SET_KEYS,
        slot=(round_idx, ex_idx),
    )


def build_ready_panel(
    group: Group, round_idx: int, ex_idx: int, secs_left: int, *,
    last: LastPerformance | None = None, waiting: bool = False, counting: bool = True,
) -> Card:
    """The three seconds before a hold, `counting` once they have begun.
    `waiting`: they have not, because the voice still talks. A 3 that stands
    still would look like a hung app."""
    head, remark = _set_head(group, round_idx, ex_idx, last, REST)
    body = _number(str(secs_left), REST, ("get in", "position"))
    if waiting:
        body = _in_place_of(body, text("Starts when the voice is done", REST))
    return Card(
        title=_titled("Get ready", group, round_idx), accent=REST, head=head, body=body,
        foot=(_marks_row(group, REST, (round_idx, ex_idx)), _bar_row(1.0, REST), remark),
        timed=True, hints=READY_KEYS if counting else (("Enter", "start now"), *READY_KEYS),
        slot=(round_idx, ex_idx),
    )


def build_hold_panel(
    group: Group, round_idx: int, ex_idx: int, remaining: float, *,
    last: LastPerformance | None = None,
) -> Card:
    """A running hold with `remaining` seconds to go."""
    total = group.exercises[ex_idx].sets[round_idx].reps
    head, remark = _set_head(group, round_idx, ex_idx, last, DONE)
    return Card(
        title=_titled("Hold", group, round_idx), accent=DONE, head=head,
        body=_number(
            clock(seconds_left(remaining, total)), HOT if remaining <= 3 else DONE,
            ("sec left", f"of {clock(total)}"),
        ),
        foot=(
            _marks_row(group, DONE, (round_idx, ex_idx)),
            _bar_row(remaining / total if total else 0.0, DONE), remark,
        ),
        timed=True, hints=HOLD_KEYS, slot=(round_idx, ex_idx),
    )


def build_count_panel(
    group: Group, round_idx: int, ex_idx: int, typed: str = "", *,
    recorded: int | None = None, title: str = "", rest: tuple[str, str] = ("", REST),
) -> Card:
    """Asks how many reps (or seconds) a set had. With `recorded` it corrects
    a set: that number shows, and stays, until a digit replaces it. `rest` is
    the rest_line of the rest that goes on meanwhile."""
    ex = group.exercises[ex_idx]
    target = ex.sets[round_idx].reps
    count = int(typed) if typed else recorded
    keep: tuple[Hint, ...] = ()
    if recorded is not None:
        keep = (("Esc", f"keep {_amount(ex, recorded)}"),)
    return Card(
        title=title or ("How many?" if recorded is None else "Fix last set"), accent=WORK,
        head=(
            _name_row(ex), _round_row(ex, round_idx, group.rounds),
            text(f"Recorded  {_amount(ex, recorded)}" if keep else "", MUTED),
        ),
        body=_number(
            "_" if count is None else str(count),
            WORK if count is None else _count_look(ex, count, target)[0],
            (f"of {target}", _unit(ex)),
        ),
        foot=(
            _marks_row(group, WORK, (round_idx, ex_idx)), text(*rest),
            text("Type the number, then Enter", MUTED),
        ),
        timed=bool(rest[0]), hints=(("Enter", "save"), ("Backspace", "erase"), *keep),
        slot=(round_idx, ex_idx),
    )


def rest_line(remaining: float | None) -> tuple[str, str]:
    """(words, colour) of the rest clock, for the screens that cover it. No
    words when nobody is resting."""
    if remaining is None:
        return "", REST
    if remaining < 0:
        return f"Rest over +{stopwatch(int(-remaining))}", LATE
    return f"Rest {stopwatch(math.ceil(remaining))} left", REST


NAG_PERIOD = 15     # seconds of overtime between spoken nags
PULSE_SECONDS = 0.5  # how long the red card lights up at zero and at each nag
FLASH_SECONDS = 0.25  # how long a set that just landed is lit


def build_rest_panel(
    rest_seconds: int, remaining: float, overtime: bool, *,
    group: Group | None = None, round_idx: int = 0, ex_idx: int = 0,
    last: LastPerformance | None = None, remark: Line | None = None,
    can_fix: bool = False, flash: tuple[int, int] | None = None,
) -> Card:
    """The rest clock, and what comes after it: `round_idx`/`ex_idx` of `group`,
    with `last` for that exercise. `remark` defaults to the set just recorded
    in this group."""
    accent = LATE if overtime else REST
    head: tuple[Line, ...] = ()
    marks: Line = Text("")
    if group is not None:
        ex = group.exercises[ex_idx]
        others = [flat(e.name) for e in group.exercises[ex_idx + 1:]]
        then = f"{DOT}then {', '.join(others)}" if others else ""
        head = (
            _name_row(ex, "Next  "), _round_row(ex, round_idx, group.rounds, then),
            _last_row(last),
        )
        marks = _marks_row(group, accent, (round_idx, ex_idx), flash=flash)
        if remark is None:
            remark = _latest_remark(group, round_idx, ex_idx)

    if overtime:
        late = max(0, int(-remaining))
        pulse = -remaining % NAG_PERIOD < PULSE_SECONDS
        numeral, style, word = f"+{clock(late)}", BRIGHT, "over"
        background = LATE_PULSE if pulse else LATE_BG
        bar = _bar_row(0.0, LATE, track=LATE_PULSE)
    else:
        numeral = clock(seconds_left(remaining, rest_seconds))
        style, word, background = HOT if remaining <= 5 else REST, "left", ""
        bar = _bar_row(remaining / rest_seconds if rest_seconds else 0.0, REST)
    return Card(
        title="Rest over" if overtime else "Rest", accent=accent, head=head,
        body=_number(numeral, style, (word, f"of {clock(rest_seconds)}")),
        foot=(marks, bar, remark or Text("")), timed=True, background=background,
        hints=_with_fix((("Enter", "go"),), can_fix, _NAV),
    )


def _latest_remark(group: Group, round_idx: int, ex_idx: int) -> Line | None:
    """The recorded set closest before (round_idx, ex_idx) in this group."""
    named = len(group.exercises) > 1
    slots = [(r, e) for r in range(round_idx + 1) for e in range(len(group.exercises))]
    for r, e in reversed(slots[:round_idx * len(group.exercises) + ex_idx]):
        if remark := just_did(group.exercises[e], r, named=named):
            return remark
    return None


def _plural(count: int, word: str) -> str:
    return f"{count} {word}" if count == 1 else f"{count} {word}s"


def build_setup_panel(
    group: Group, *, last: LastPerformance | None = None,
    remark: Line | None = None, can_fix: bool = False,
) -> Card:
    """What to fetch before the next group. The main number is the weight; the
    setup note is never cut. `remark` is `just_did` for the set before this."""
    exercises = group.exercises
    rounds = _plural(group.rounds, "round")
    rest = ""
    if group.rounds > 1 and group.rest:
        rest = f"{DOT}rest {stopwatch(group.rest) if group.rest >= 60 else f'{group.rest}s'}"
    if len(exercises) == 1:
        ex = exercises[0]
        reps = _first_target(ex)
        targets = _targets(ex, reps, timed_suffix=" hold", reps_suffix=" reps")
        head: tuple[Line, ...] = (
            _name_row(ex),
            lambda width: squeeze(
                text(f"{rounds}{DOT}"), [text(f"{t}{rest}") for t in targets], width,
            ),
            _last_row(last),
        )
        weight = plain_load(_load(ex))
        if weight:
            body = _number(weight[0], WORK, (weight[1],) if weight[1] else ())
        else:
            body = _number(f"{group.rounds}×{reps}", WORK, (_unit(ex),))
    else:
        kind = "Superset" if group.type == "superset" else "Circuit"
        targets = [
            format_rep_target(
                replace(ex, tempo=None), _first_target(ex), timed_suffix=" hold", reps_suffix=" reps",
            ) for ex in exercises
        ]
        head = (
            text(" + ".join(flat(ex.name) for ex in exercises), "bold"),
            lambda width: squeeze(
                Text(""), [text(f"{kind}{DOT}{rounds}{rest}"), text(f"{rounds}{rest}")], width,
            ),
            text(" + ".join(targets)),
        )
        body = _loads(exercises)
    return Card(
        title="Next up", accent=WORK, head=head, body=body,
        foot=(Text(""), Text(""), remark or Text("")),
        note=str(group.setup) if group.setup else "",
        hints=_with_fix((("Enter", "ready"), ("d", "did it")), can_fix, _NAV),
    )


def _loads(exercises: Sequence[ExerciseData]) -> Body:
    """The weights of a superset: a small numeral each for two exercises, a
    line of text each when there are more or space is short."""
    def lines(width: int, rows: int) -> list[Text]:
        column = max(len(_load(ex)) for ex in exercises)
        out = [
            Text.assemble(
                (f"{_load(ex):<{column}}  " if column else "", f"bold {WORK}"), flat(ex.name),
            ) for ex in exercises
        ]
        if len(out) > rows:
            out = [*out[:max(0, rows - 1)], hidden_row(0, len(out) - rows + 1)]
        return out

    def body(width: int, rows: int, scale: int) -> list[Text]:
        size = 2 if scale >= 5 else 1
        if len(exercises) != 2 or rows < 2 * big_rows(size) + 1:
            return lines(width, rows)
        out: list[Text] = []
        for ex in exercises:
            weight = plain_load(_load(ex))
            if weight and largest_scale(weight[0], size, width, rows):
                block = numerals(weight[0], size, width, big_rows(size), WORK)
                block[-1].append(f" {weight[1]}".rstrip(), style=MUTED)
            else:
                block = [Text.assemble((_load(ex), f"bold {WORK}"))]
            block[-1].append(f"  {flat(ex.name)}")
            out += [Text(""), *block] if out else block
        return out

    return body


def build_complete_panel(
    group: Group, *, last: LastPerformance | None = None, can_fix: bool = False,
) -> Card:
    """Coming back to a group that is already finished."""
    exercises = group.exercises
    return Card(
        title="Group complete", accent=DONE,
        head=(
            _name_row(exercises[0]) if len(exercises) == 1
            else text(" + ".join(flat(ex.name) for ex in exercises), "bold"),
            Text("Already done. Nothing here to do."), _last_row(last),
        ),
        body=_number("✓", DONE),
        foot=(
            _marks_row(group, DONE), Text(""),
            text("r clears these sets and starts the lift again", MUTED),
        ),
        hints=_with_fix(
            (("Enter", "continue"), ("r", "redo")), can_fix, _NAV[1:],
        ),
    )


def build_context_panel(name: str, note: str) -> Card:
    return Card(
        title="Any time today", accent=REST, head=(text(name, "bold"),),
        note=str(note), hints=CONTEXT_KEYS,
    )


def build_pause_panel(
    paused_seconds: float, *, group: Group | None = None, round_idx: int = 0, ex_idx: int = 0,
    clock_name: str = "", remaining: float = 0.0, total: float = 0.0,
) -> Card:
    """Everything grey. `clock_name` ("Rest" or "Hold") is the frozen timer,
    `remaining` of `total` seconds."""
    head: list[Line] = []
    marks: Line = Text("")
    bar: Line = Text("")
    if clock_name:
        left = f"+{stopwatch(int(-remaining))}" if remaining < 0 else stopwatch(
            seconds_left(remaining, total)
        )
        head.append(text(f"{clock_name} stays at {left}", f"bold {MUTED}"))
        bar = _bar_row(remaining / total if total else 0.0, FAINT)
    if group is not None and group.exercises:
        ex = group.exercises[ex_idx]
        round_idx = min(round_idx, group.rounds - 1)
        where = f"{DOT}Round {round_idx + 1} of {group.rounds}"
        name = text(ex.name, MUTED if head else f"bold {MUTED}")
        head.append(lambda width: squeeze(name, [text(where, MUTED)], width))
        marks = _marks_row(group, MUTED, (round_idx, ex_idx), colour=MUTED)
    return Card(
        title="Paused", accent=MUTED, head=tuple(head),
        body=_number("‖", MUTED, ("paused", stopwatch(int(paused_seconds)))),
        foot=(marks, bar, Text("")), timed=bool(clock_name), hints=PAUSE_KEYS,
    )


def _posts_row(posts_to: str) -> Line:
    return text(f"Posts to {posts_to} when done" if posts_to else "", MUTED)


def build_waiting_panel(checks: int, *, posts_to: str = "") -> Card:
    """No workout yet. The dot moves one place per folder check, so it proves
    the watcher is alive. `posts_to` is "#channel on host" when set up."""
    dots = text("Looking ", MUTED)
    for i in range(5):
        here = i == checks % 5
        dots.append(" ●" if here else " ·", style=REP if here else FAINT)
    return Card(
        title="Waiting", accent=REP,
        head=(
            Text("Waiting for today's workout", style="bold"),
            Text("Download it. It opens here by itself."),
            text("Or paste it right here.", MUTED),
        ),
        body=_number("↓", REP), foot=(dots, Text(""), _posts_row(posts_to)),
        hints=WAITING_KEYS,
    )


def _eased(age: float, seconds: float) -> float:
    """0 to 1 over `seconds`, slowing into the stop."""
    left = 1 - min(1.0, max(0.0, age / seconds))
    return 1 - left ** 3


def build_found_panel(cassette: Cassette, *, age: float = 1.0, posts_to: str = "") -> Card:
    """A workout has arrived, `age` seconds ago. The big number is its sets."""
    total, _ = count_sets(cassette)
    minutes = round(estimate_remaining(cassette, paces=user_settings.paces) / 60)
    program = cassette.meta.get("program", "")
    first = next((ex for p in cassette.phases for g in p.groups for ex in g.exercises), None)
    starts = Text("")
    if first is not None:
        target = format_rep_target(
            replace(first, tempo=None), _first_target(first),
            timed_suffix=" hold", reps_suffix=" reps",
        )
        starts = text(f"Starts with {flat(first.name)}{DOT}{target}", MUTED)
    return Card(
        title="New workout", accent=WORK,
        head=(
            text(cassette.meta.get("title", "Workout"), "bold"),
            text((f"{program}{DOT}" if program else "") + f"about {max(1, minutes)} min"),
            starts,
        ),
        body=_number(str(round(total * _eased(age, 0.4))), WORK, ("sets",)),
        foot=(Text(""), Text(""), _posts_row(posts_to)), hints=FOUND_KEYS,
    )


# ---------------------------------------------------------------------------
# Time left
# ---------------------------------------------------------------------------

def format_eta(seconds: int) -> str:
    if seconds <= 0:
        return "done"
    minutes, secs = divmod(seconds, 60)
    if minutes > 0:
        return f"{minutes}m {secs:02d}s"
    return f"{secs}s"


# (phase_idx, group_idx) of every group whose rest was interrupted by 'b'/'j'
# and will therefore restart in full on re-entry (the Player's _pending_rest —
# the Player binds its live set here so every screen's progress bar sees it,
# the same way the learned `settings.paces` reach build_progress_bar).
pending_rests: set[tuple[int, int]] = set()


def estimate_remaining(
    cassette: Cassette, avg_rep_set: float = 30.0,
    rest_remaining: float = 0.0, paces: dict[str, int] | None = None,
    pending_rests: set[tuple[int, int]] | None = None,
) -> int:
    """Estimate seconds remaining based on cassette state.

    Rest accounting: each group is charged one full rest *between* each pair
    of its remaining rounds — `rounds_left - 1`. A rest currently counting
    down belongs to the round already recorded, so the cassette alone can't
    see it; the rest screen passes its live countdown as `rest_remaining`
    (clamped at 0 in overtime) so the ETA slides down through the rest
    instead of falling off a cliff the moment a round completes.

    A rest interrupted by 'b'/'j' restarts in full when its group is
    re-entered mid-round (the Player's pending-rest guarantee), so each
    group in `pending_rests` that is still mid-round is charged one extra
    full rest — otherwise the ETA under-states by a whole rest period while
    the user is on any other group's screens.

    Per-set charge: learned per-exercise pace (`paces`, median seconds from
    past sessions) > this session's `avg_rep_set` > the 30s default the
    caller bakes into `avg_rep_set`. Timed holds know their own duration.
    """
    remaining = int(max(0.0, rest_remaining))
    for pi, phase in enumerate(cassette.phases):
        for gi, group in enumerate(phase.groups):
            if group.skipped:
                continue
            for ex in group.exercises:
                for s in ex.sets:
                    if s.actual_reps is None:
                        if ex.timed:
                            remaining += s.reps + 3  # hold + countdown
                        elif paces and ex.name in paces:
                            remaining += int(paces[ex.name])
                        else:
                            remaining += int(avg_rep_set)
            # Rests between the remaining rounds
            rc = rounds_completed(group)
            rounds_left = group.rounds - rc
            if rounds_left > 0:
                remaining += (rounds_left - 1) * group.rest
            # An interrupted rest that will replay on re-entry (the Player
            # only restarts it mid-round: 0 < rc < rounds — mirroring
            # play_group's guard, so a stale pending entry costs nothing).
            if pending_rests and (pi, gi) in pending_rests and 0 < rc < group.rounds:
                remaining += group.rest
    return remaining


def format_duration(seconds: int) -> str:
    """"23m 41s" / "41s" — like format_eta but without the 'done' floor."""
    minutes, secs = divmod(max(0, int(seconds)), 60)
    if minutes > 0:
        return f"{minutes}m {secs:02d}s"
    return f"{secs}s"


def _signed_duration(delta: int) -> str:
    return ("+" if delta >= 0 else "-") + format_duration(abs(delta))


def versus_line(
    seconds: int, previous_seconds: int, reps: int = 0, previous_reps: int = 0,
) -> str:
    """ "3m 08s faster  •  2 more reps" against the last session. A zero means
    unknown, and a part with nothing true to say is left out."""
    parts = []
    if seconds > 0 and previous_seconds > 0 and seconds != previous_seconds:
        delta = previous_seconds - seconds
        parts.append(f"{format_duration(abs(delta))} {'faster' if delta > 0 else 'slower'}")
    if reps > 0 and previous_reps > 0 and reps != previous_reps:
        delta = reps - previous_reps
        word = "rep" if abs(delta) == 1 else "reps"
        parts.append(f"{abs(delta)} {'more' if delta > 0 else 'fewer'} {word}")
    return DOT.join(parts)


def build_summary_table(record: dict, previous: dict | None) -> Table:
    """End-of-session summary table (recommendations §7).

    Pure: takes the session's just-built history record plus the previous
    record with the same title (None when this title has no history), and
    returns the Table — so play_cassette just prints it and tests snapshot
    it. With no previous session the comparison column is omitted entirely;
    with one, the deltas cover total time and sets done."""
    done, skipped, failed = record_set_counts(record)
    duration = record_active_duration(record) or record_duration(record)

    table = Table(
        # Plain Text wraps: the table is often narrower than its title.
        title=Text(flat(f"Session summary — {record.get('title', 'Workout')}"), "italic"),
        box=box.SIMPLE_HEAVY, pad_edge=False,
    )
    table.add_column("", style="bold")
    table.add_column("This session", justify="right")

    deltas: dict[str, str] = {}
    if previous is not None:
        prev_date = flat(previous.get("timestamp", ""))[:10]
        table.add_column(
            Text(f"vs last ({prev_date})" if prev_date else "vs last"), justify="right",
        )
        prev_done, _, _ = record_set_counts(previous)
        deltas["Sets done"] = f"{done - prev_done:+d}"
        before = record_active_duration(previous)
        # Known wall clock but no believable active time: left open overnight.
        if before or not record_duration(previous):
            deltas["Total time"] = _signed_duration(duration - before)

    rows = [
        ("Total time", format_duration(duration)),
        ("Sets done", str(done)),
        ("Sets skipped", str(skipped)),
        ("Sets failed", str(failed)),
    ]
    for label, value in rows:
        if previous is None:
            table.add_row(label, value)
        else:
            table.add_row(label, value, deltas.get(label, ""))
    return table


# ---------------------------------------------------------------------------
# The progress line
# ---------------------------------------------------------------------------

def volume_label() -> str:
    """Volume indicator: '🔊 70%' or '🔇 muted'."""
    if audio_settings.muted:
        return "🔇 muted"
    return f"🔊 {audio_settings.percent()}%"


@dataclass(frozen=True)
class ProgressLine:
    """One segment per set, the count, the ETA, and always last the volume
    with its keys. Without `groups` (no workout yet) only the volume."""
    volume: str
    groups: tuple[tuple[str, ...], ...] = ()  # set states in playing order
    done: int = 0
    total: int = 0
    eta: str = ""
    offsets: dict[tuple[int, int], tuple[int, int]] = field(default_factory=dict)

    def _tail(self, words: str, with_keys: bool) -> Text:
        tail = text(f"{words}  " if words else "", MUTED).append(self.volume, style=MUTED)
        return tail.append("  m - +", style=FAINT) if with_keys else tail

    def _segment(self, *place: int) -> tuple[int, int] | None:
        """(phase, group, round, exercise) as (group, set) of the track."""
        if len(place) != 4 or place[:2] not in self.offsets:
            return None
        index, size = self.offsets[place[:2]]
        return index, place[2] * size + place[3]

    def line(
        self, width: int, accent: str = WORK, *, position: tuple[int, int] = (-1, -1),
        slot: tuple[int, int] | None = None, flash: tuple[int, int, int, int] | None = None,
    ) -> Text:
        """`position` is the playhead's (phase, group), `slot` the (round,
        exercise) being performed there, `flash` the full place of a set that
        just landed."""
        if not self.eta:
            tail = self._tail("", True)
            return cut(Text(" " * (width - 1 - tail.cell_len)).append_text(tail), width)
        percent = f"{self.done / self.total * 100 if self.total else 100:.0f}"
        sets = f"{self.done}/{self.total} sets"
        tails = [
            self._tail(f"{sets} ({percent}%)  ETA: {self.eta}", True),
            self._tail(f"{sets}  {self.eta}", True),
            self._tail(f"{sets}  {self.eta}", False),
        ]
        for tail in tails:
            bar = track(
                self.groups, width - 3 - tail.cell_len, accent,
                current=self._segment(*position, *(slot or ())), flash=self._segment(*(flash or ())),
            )
            if bar is not None:
                break
        else:  # more sets than cells: one bar for all of them
            tail = next((tail for tail in tails if width - 3 - tail.cell_len >= 12), tails[-1])
            if tail.cell_len + 2 > width:
                tail = self._tail(f"{self.done}/{self.total}", False)
            room = max(0, width - 3 - tail.cell_len)
            full = room * self.done // max(1, self.total)
            bar = Text("━" * full, style=DONE).append("─" * (room - full), style=FAINT)
        line = Text(" ", no_wrap=True).append_text(bar)
        line.append(" " * (width - 1 - tail.cell_len - line.cell_len))
        return cut(line.append_text(tail), width)


class ProgressBar(str):
    """One line of markup, plus the data to draw it at any width."""
    data: ProgressLine


def build_progress_bar(
    cassette: Cassette, avg_rep_set: float = 30.0, rest_remaining: float = 0.0,
) -> ProgressBar:
    total, done = count_sets(cassette)
    pct = done / total * 100 if total else 100
    bar_len = 30
    filled = int(bar_len * done / total) if total else bar_len
    bar = "█" * filled + "░" * (bar_len - filled)
    eta = format_eta(estimate_remaining(
        cassette, avg_rep_set, rest_remaining, user_settings.paces,
        pending_rests,
    ))
    progress = ProgressBar(
        f"[bold cyan]Progress:[/bold cyan] {bar} {done}/{total} sets ({pct:.0f}%)"
        f"  ETA: {eta}  {volume_label()}"
    )
    groups, offsets = [], {}
    for pi, phase in enumerate(cassette.phases):
        for gi, group in enumerate(phase.groups):
            offsets[pi, gi] = len(groups), len(group.exercises)
            groups.append(tuple(
                "skip" if group.skipped and s.actual_reps is None else set_state(s)
                for r in range(group.rounds) for ex in group.exercises for s in ex.sets[r:r + 1]
            ))
    progress.data = ProgressLine(volume_label(), tuple(groups), done, total, eta, offsets)
    return progress


def build_idle_progress() -> ProgressBar:
    """The progress line while there is no workout: just the volume."""
    progress = ProgressBar(volume_label())
    progress.data = ProgressLine(volume_label())
    return progress


# ---------------------------------------------------------------------------
# The finish screen
# ---------------------------------------------------------------------------

COUNT_UP_SECONDS = 0.8
LOG_FROM, LOG_STEP, FINISH_SECONDS = 0.2, 0.12, 1.2
LOCKOUT_SECONDS = 1.1  # when the buddy locks his bar out and its weight changes

_COPY: Hint = ("c", "copy")
_EDIT: Hint = ("e", "edit a set")
# state: (colour, words in the border, keys before copy and edit)
POST_STATES: dict[str, tuple[str, str, tuple[Hint, ...]]] = {
    "off": (MUTED, "c copies this", (("Enter", "finish"),)),
    "countdown": (REST, "Posting to {channel} in {seconds}", (
        ("Enter", "post and finish"), ("t", "post now"), ("x", "do not post"),
    )),
    "sending": (REST, "Posting to {channel}…", (("Enter", "finish"),)),
    "posted": (DONE, "✓ Posted to {channel}", (("Enter", "finish"),)),
    "stopped": (MUTED, "Not posting. t posts it", (("Enter", "finish"), ("t", "post"))),
    "failed": (LATE, "! Not posted. Saved.", (("Enter", "finish"), ("t", "try again"))),
    "lost": (LATE, "! Not posted. c copies it", (("Enter", "finish"), ("t", "try again"))),
    "unsure": (LATE, "! Maybe posted. Check first.", (("Enter", "finish"), ("t", "post again"))),
    "changed": (REST, "Changed. t posts it again", (("Enter", "finish"), ("t", "post again"))),
}


@dataclass(frozen=True)
class PostStatus:
    state: str = "off"    # a POST_STATES key
    channel: str = ""     # "#training"
    seconds: int = 0      # left in the countdown
    error: str = ""       # why it failed, one line

    @property
    def colour(self) -> str:
        return POST_STATES[self.state][0]

    @property
    def words(self) -> str:
        channel = flat(self.channel)
        return POST_STATES[self.state][1].format(channel=channel, seconds=self.seconds)

    @property
    def hints(self) -> tuple[Hint, ...]:
        keys = POST_STATES[self.state][2]
        return (*keys, _COPY) if self.state == "sending" else (*keys, _COPY, _EDIT)


@dataclass(frozen=True)
class Finish:
    """The finish screen: how it went, and below it the text to share."""
    seconds: int                  # active training time
    done: int
    total: int
    short: int                    # sets that came up short
    share_lines: tuple[str, ...]  # what copying and posting use, line by line
    versus: str = ""              # from versus_line
    bar: tuple[str, str] = ("", "")  # the buddy's bar: ("115", "120 lb")
    best: str = ""                # "Lateral Raise  12  12  15"
    post: PostStatus = PostStatus()
    copied: bool = False
    age: float = FINISH_SECONDS   # seconds since the screen opened
    enter: bool = True            # Enter works already

    accent = DONE

    @property
    def hints(self) -> tuple[Hint, ...]:
        return tuple(hint for hint in self.post.hints if self.enter or hint[0] != "Enter")

    @property
    def _words(self) -> str:
        return "Copied" if self.copied else self.post.words

    def _time(self) -> str:
        return stopwatch(round(self.seconds * _eased(self.age, COUNT_UP_SECONDS)))

    def _counts(self) -> list[Text]:
        counts = [text(f"{self.done}/{self.total} sets", "bold")]
        return counts + ([text(f"{self.short} short", SHORT)] if self.short else [])

    def _remarks(self) -> list[Text]:
        before, after = self.bar
        if before and self.age < LOCKOUT_SECONDS:
            weight = before + after.lstrip("0123456789.")  # "115" with the unit of "120 lb"
        else:
            weight = f"{before} → {after}" if before else after
        remarks = [
            Text.assemble((f"{label:<14}", MUTED), (flat(words), style))
            for label, words, style in (
                ("vs last time", "" if self.post.error else self.versus, ""),
                ("Rep's bar", weight, REST),
                ("Best", self.best, ""),
            ) if words
        ]
        return [text(self.post.error, LATE), *remarks] if self.post.error else remarks

    def share_rows(self, width: int, height: int) -> list[Text]:
        """The shared lines, appearing one by one. The screen may cut them;
        what is copied and posted never is."""
        lines = [cut(text(line), width) for line in self.share_lines]
        if len(lines) > height:
            more = len(lines) - max(0, height - 1)
            lines = [*lines[:max(0, height - 1)], text(f"… {more} more lines", MUTED)][:height]
        step = min(LOG_STEP, (FINISH_SECONDS - LOG_FROM) / max(1, len(lines)))
        shown = int((self.age - LOG_FROM) / step + 1e-6) + 1 if self.age >= LOG_FROM else 0
        if self.age >= FINISH_SECONDS:
            shown = len(lines)
        return [line if i < shown else Text("") for i, line in enumerate(lines)]

    def summary_rows(self, width: int, rows: int) -> list[Text]:
        out = [Text("Workout complete", style="bold")]
        if rows >= 11:
            out.append(Text(""))
        out += numerals(self._time(), 2, width, big_rows(2), DONE, self._counts())
        out += [Text(""), *self._remarks()]
        return [cut(line, width) for line in out[:rows]]

    def share_box(self, width: int, height: int):
        return boxed(
            self.share_rows(width - 4, height - 2), "Log", self.post.colour, width, height,
            right=self._words,
        )

    def bare_rows(self, width: int, height: int) -> list[Text]:
        """No boxes: a summary line, the log, the posting state."""
        summary = Text.assemble((f" {self._time()}", f"bold {DONE}"))
        for count in self._counts():
            summary.append("  ").append_text(count)
        if self.post.error:
            summary.append(f"  {flat(self.post.error)}", style=LATE)
        log = [Text(" ").append_text(row) for row in self.share_rows(width - 2, height - 2)]
        state = text(f" {self._words}", f"bold {self.post.colour}")
        rows = [summary, *log, state] if height >= 2 else [state]
        return [cut(row, width) for row in rows[:height]]


def build_finish_panel(
    cassette: Cassette, share_text: str, *, seconds: int,
    versus: str = "", bar: tuple[str, str] = ("", ""), post: PostStatus | None = None,
    copied: bool = False, age: float = FINISH_SECONDS, enter: bool = True,
) -> Finish:
    """`share_text` is share.render_share_text's, `seconds` the active time,
    `age` the time since the screen opened. `enter`: that key works already."""
    total, done = count_sets(cassette)
    exercises = [ex for p in cassette.phases for g in p.groups for ex in g.exercises]
    return Finish(
        seconds=int(seconds), done=done, total=total,
        short=sum(set_state(s) == "short" for ex in exercises for s in ex.sets),
        share_lines=tuple(share_text.splitlines()), versus=versus, bar=bar,
        best=best_line(exercises), post=post or PostStatus(), copied=copied, age=age, enter=enter,
    )


def best_line(exercises: Sequence[ExerciseData]) -> str:
    """The exercise whose target was beaten by the most, with all its sets."""
    def margin(ex: ExerciseData) -> int:
        return max((s.actual_reps - s.reps for s in ex.sets if s.actual_reps is not None), default=0)

    best = max(exercises, key=margin, default=None)
    if best is None or margin(best) <= 0:
        return ""
    reps = "  ".join(_amount(best, s.actual_reps) for s in best.sets if s.actual_reps is not None)
    return f"{flat(best.name)}  {reps}"


# ---------------------------------------------------------------------------
# The frame
# ---------------------------------------------------------------------------

SegmentLine = tuple[Segment, ...]


@dataclass(frozen=True)
class Frame:
    """A finished screen. Two equal frames need no repaint between them."""
    size: tuple[int, int]
    lines: tuple[SegmentLine, ...]

    def __rich_console__(self, console, options):
        for line in self.lines:
            yield from line
            yield Segment.line()


def _rendered(console: Console, renderable, width: int, style: str = "") -> list[SegmentLine]:
    """Lines of exactly `width` cells."""
    if width < 1:
        return []
    options = console.options.update(width=width, height=None)
    base = Style.parse(style) if style else None
    return [tuple(line) for line in console.render_lines(renderable, options, style=base)]


def _sized(lines: Sequence[SegmentLine], width: int, height: int) -> list[SegmentLine]:
    blank = (Segment(" " * width),)
    return list(lines)[:height] + [blank] * (height - len(lines))


def voice_warning(status: VoiceStatus) -> str:
    if not status.degraded:
        return ""
    return "! backup voice" if status.backend else "! no voice"


def _caption_row(caption: str, age: float, width: int) -> Text:
    """What the voice just said, when no buddy is there to say it."""
    if age < CAPTION_DURATION * 0.75:
        style = "bold italic bright_white on grey23"
    else:
        style = "italic grey62"
    line = cut(text(f" 🗣  {flat(caption)} ", style), width)
    return Text(" " * ((width - line.cell_len) // 2)).append_text(line)


def compose(
    console: Console, overview: Overview, panel, progress_text: str, *,
    mood: Mood | None = None, mood_intensity: float = 0.0, now: float = 0.0,
    hints: Sequence[Hint] | None = None, warning: str = "",
    flash: tuple[int, int, int, int] | None = None,
    caption: tuple[str, float] = ("", CAPTION_DURATION), **buddy_options,
) -> Frame:
    """Lay out one frame for the console's size. See render_layout."""
    width, height = console.size
    if isinstance(overview, Overview):
        plan_rows = len(overview.rows)
    else:
        plan_rows = len(_rendered(console, overview, width))
    geom = geometry(width, height, plan_rows, mood is not None)
    accent = getattr(panel, "accent", WORK)
    if hints is None:
        hints = getattr(panel, "hints", ())
    words, age = caption
    speech = words if age < CAPTION_DURATION else ""

    def rows(lines: Sequence[Text], line_width: int, style: str = "") -> list[SegmentLine]:
        return [_rendered(console, line, line_width, style)[0] for line in lines]

    def buddy(rep_height: int) -> list[SegmentLine]:
        """His column beside a box of `rep_height` rows, standing on its floor."""
        return _rendered(console, buddy_panel(
            mood, now, speech, intensity=mood_intensity, width=width, height=rep_height,
            **buddy_options,
        ), geom.rep_w)

    def beside(box_lines: list[SegmentLine]) -> list[SegmentLine]:
        if not geom.rep_w:
            return box_lines
        return [a + b for a, b in zip(box_lines, buddy(len(box_lines)), strict=True)]

    def under(line_width: int) -> list[SegmentLine]:
        """The row under the card: the buddy in one line, or the caption."""
        if not geom.line_h:
            return []
        if mood is not None:
            return _rendered(console, buddy_panel(
                mood, now, speech, intensity=mood_intensity, width=line_width, compact=True,
                **buddy_options,
            ), line_width)
        return rows([_caption_row(speech, age, line_width) if speech else Text("")], line_width)

    frame_w, left, top = geom.width, geom.left, geom.top
    if isinstance(panel, Menu):
        box_h = max(1, height - 1 - geom.head_h - geom.keys_h)
        top = 0
        middle = _rendered(console, panel.render(frame_w, box_h), frame_w)
    elif isinstance(panel, Finish):
        frame_w -= geom.plan_w + 2 if geom.wide else 0
        left = (width - frame_w) // 2
        middle, top = _finish_zone(console, panel, geom, frame_w, height, rows, beside, under)
    else:
        middle = _card_zone(console, overview, panel, geom, height, accent, rows, beside, under)

    if isinstance(overview, Overview):
        head = overview.header(frame_w, warning)
    else:
        head = header(Text(""), "", frame_w, warning)
    data = getattr(progress_text, "data", None)
    if data is not None:
        progress = data.line(
            frame_w, accent, position=getattr(overview, "position", (-1, -1)),
            slot=getattr(panel, "slot", None), flash=flash,
        )
    else:
        progress = cut(Text.from_markup(progress_text), frame_w)
    lines = [
        *rows([head][:geom.head_h], frame_w),
        *middle,
        *rows([progress, *key_line(hints, frame_w, geom.keys_h)], frame_w),
    ]
    lines = [()] * min(top, max(0, height - len(lines))) + lines
    margin = (Segment(" " * left),) if left else ()
    return Frame((width, height), tuple(margin + line for line in lines[:height]))


def _card_zone(
    console, overview, panel, geom: Geometry, height: int, accent: str, rows, beside, under,
) -> list[SegmentLine]:
    """Plan, card and buddy. A panel that is not a Card keeps its own height:
    the plan gives way to it, and only a terminal with fewer rows cuts it."""
    room = height - geom.head_h - 1 - geom.keys_h - geom.line_h - (2 if geom.wide else 0)
    if isinstance(panel, Card):
        card = panel.render(geom)
        if geom.compact:
            style = f"on {panel.background}" if panel.background else ""
            return rows(card, geom.card_w, style)
        box_lines = _rendered(console, card, geom.card_w)
    else:
        box_lines = _rendered(console, panel, geom.card_w)[:max(1, room)]
        box_lines = _sized(box_lines, geom.card_w, max(len(box_lines), geom.card_h))
    free = max(0, room - len(box_lines))
    plan_h = geom.plan_h if geom.wide else min(geom.plan_h, free)
    gap = min(geom.gap, free - plan_h)
    if isinstance(overview, Overview):
        plan = rows(overview.plan(geom.plan_w - 1, plan_h, accent), geom.plan_w)
    else:
        plan = _sized(_rendered(console, overview, geom.plan_w), geom.plan_w, plan_h)

    card_lines = beside(box_lines)
    if geom.wide:
        body = max(len(plan), len(card_lines))
        side = geom.width - geom.plan_w - 2
        gutter = (Segment("  "),)
        both = zip(
            _sized(plan, geom.plan_w, body), _sized(card_lines, side, body), strict=True,
        )
        return [(), *(a + gutter + b for a, b in both), *under(geom.width), ()]
    return [*plan, *([()] * gap), *card_lines, *under(geom.width)]


def _finish_zone(
    console, finish: Finish, geom: Geometry, width: int, height: int, rows, beside, under,
) -> tuple[list[SegmentLine], int]:
    """(the two boxes, blank rows above the frame)."""
    room = height - geom.head_h - 1 - geom.keys_h - geom.line_h
    if room < 14 or geom.compact:
        lines = rows(finish.bare_rows(width, max(1, room)), width)
        return [*_sized(lines, width, max(1, room)), *([()] * geom.line_h)], 0
    share_h = min(max(1, len(finish.share_lines)), room - 13) + 2
    done_h = min(16, room - share_h)
    card_w = width - geom.rep_w
    summary = boxed(
        finish.summary_rows(card_w - 4, done_h - 2), "Done", DONE, card_w, done_h,
    )
    share = _rendered(console, finish.share_box(width, share_h), width)
    lines = [*beside(_rendered(console, summary, card_w)), *under(width), *share]
    return lines, (room - share_h - done_h) // 3


def render_layout(
    live: Live, overview: Overview, panel, progress_text: str,
    *,
    mood: Mood | None = None,
    mood_intensity: float = 0.0,
    now: float | None = None,
    hints: Sequence[Hint] | None = None,
    warning: str | None = None,
    flash: tuple[int, int, int, int] | None = None,
    **buddy_options,
) -> None:
    """Compose and push a full screen update, whatever the terminal's size.

    `panel` is a Card, a Menu, a Finish, or any other renderable, which keeps
    its own height. The key line shows `hints`, or the panel's own. `warning`
    goes into the header; by default it is the voice's, if it has a problem.
    `flash` is the (phase, group, round, exercise) of a set recorded less than
    FLASH_SECONDS ago, lit in the progress line.
    Screens pass their `mood` (plus `mood_intensity`/`now`) to show Rep, the
    buddy coach, beside the card, with the caption as his speech; other
    keywords (movement, profile, since) go to `buddy_panel`. With no mood, or
    the buddy disabled, the caption gets a row under the card.

    A frame equal to the one on screen is not pushed again."""
    frame_time = time.time() if now is None else now
    if not user_settings.buddy_enabled:
        mood = None
    if warning is None:
        warning = voice_warning(voice_status())
    frame = compose(
        live.console, overview, panel, progress_text, mood=mood,
        mood_intensity=mood_intensity, now=frame_time, hints=hints, warning=warning,
        flash=flash, caption=current_caption(), **(buddy_options if mood is not None else {}),
    )
    if frame != live.get_renderable():
        live.update(frame, refresh=not live.auto_refresh)
