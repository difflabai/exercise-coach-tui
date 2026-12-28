"""Jump and edit menu models: pure, unit-testable state (recommendations §3).

`build_jump_rows`/`build_set_rows` compute the rows the menus show,
`JumpMenuState.handle_key` is the cursor/expansion/digit-entry/confirm state
machine, `EditMenuState` its little sister that picks a recorded set, and the
`render_*_panel` functions turn a state into a widgets.Menu. None of them
touch the terminal or the clock — the interactive loops live in screens.py,
and --only reuses the same rows via `match_only`.
"""

from dataclasses import dataclass

from .cassette import all_groups, rounds_completed
from .models import Cassette, ExerciseData, Group
from .ui import EDIT_KEYS, JUMP_KEYS
from .widgets import LATE, REST, Menu, MenuRow


@dataclass(frozen=True)
class JumpTarget:
    """A selected destination. Group-level when ex_idx/round_idx are None;
    set-level otherwise: exactly one exercise's set slot — for a superset
    that is one exercise of the round, not the whole round. redo=True means
    clear the group's progress first (already 'y'-confirmed in the menu)."""
    phase_idx: int
    group_idx: int
    ex_idx: int | None = None
    round_idx: int | None = None
    redo: bool = False


@dataclass(frozen=True)
class JumpRow:
    phase_idx: int
    group_idx: int
    label: str       # exercise names, " + " joined
    status: str      # "✓ done" / "2/3" / "skipped" / "→ current"
    completed: bool  # all rounds recorded: eligible for redo


@dataclass(frozen=True)
class SetRow:
    phase_idx: int
    group_idx: int
    ex_idx: int
    round_idx: int
    label: str       # "set 2 · Bench Press ×8"
    status: str      # "✓ 8" / "▴ 11" / "✗ 5 (failed)" / "" (pending)
    completed: bool

    @property
    def place(self) -> tuple[int, int, int, int]:
        """(phase, group, round, exercise)"""
        return self.phase_idx, self.group_idx, self.round_idx, self.ex_idx


def build_jump_rows(cassette: Cassette, cur_phase: int, cur_group: int) -> list[JumpRow]:
    """One row per group across all phases, in cassette order. The playhead
    group shows "→ current" regardless of its progress."""
    rows = []
    for pi, gi, group in all_groups(cassette):
        label = " + ".join(ex.name for ex in group.exercises) or "(empty)"
        rc = rounds_completed(group)
        completed = bool(group.exercises) and rc >= group.rounds
        if (pi, gi) == (cur_phase, cur_group):
            status = "→ current"
        elif group.skipped:
            status = "skipped"
        elif completed or not group.exercises:
            status = "✓ done"
        else:
            status = f"{rc}/{group.rounds}"
        rows.append(JumpRow(pi, gi, label, status, completed))
    return rows


def _target_label(ex: ExerciseData, reps: int) -> str:
    return f"{reps}s" if ex.timed else str(reps)


def build_set_rows(phase_idx: int, group_idx: int, group: Group) -> list[SetRow]:
    """Per-set rows for one group, round-major: for a superset each row is
    one exercise's set slot in one round (the set-level jump unit)."""
    rows = []
    for r in range(group.rounds):
        for ei, ex in enumerate(group.exercises):
            if r >= len(ex.sets):
                continue
            s = ex.sets[r]
            # A hold's actuals are seconds, not reps (rep rows stay bare).
            unit = "s" if ex.timed else ""
            if s.failure:
                status = f"✗ {s.actual_reps or 0}{unit} (failed)"
            elif s.actual_reps is not None and s.actual_reps > s.reps:
                status = f"▴ {s.actual_reps}{unit}"
            elif s.actual_reps is not None:
                status = f"✓ {s.actual_reps}{unit}"
            else:
                status = ""
            rows.append(SetRow(
                phase_idx, group_idx, ei, r,
                label=f"set {r + 1} · {ex.name} ×{_target_label(ex, s.reps)}",
                status=status,
                completed=s.actual_reps is not None,
            ))
    return rows


def recorded_rows(cassette: Cassette) -> list[SetRow]:
    """Every set with a result, in cassette order."""
    return [
        row for pi, gi, group in all_groups(cassette)
        for row in build_set_rows(pi, gi, group) if row.completed
    ]


def match_only(rows: list[JumpRow], spec: str) -> list[JumpRow]:
    """--only matching: all-digits = 1-based menu row index, anything else =
    case-insensitive substring of the row label. Returns every candidate so
    the caller can report ambiguity."""
    spec = spec.strip()
    # isascii() too: str.isdigit() accepts characters int() rejects ('²'…) —
    # those fall through to substring matching and get the friendly no-match
    # error instead of a ValueError crash.
    if spec.isascii() and spec.isdigit():
        n = int(spec)
        return [rows[n - 1]] if 1 <= n <= len(rows) else []
    needle = spec.lower()
    return [r for r in rows if needle in r.label.lower()]


# ---------------------------------------------------------------------------
# Key-driven menu state
# ---------------------------------------------------------------------------

# ("jump", target) / ("redo", target) / ("cancel", None)
Action = tuple[str, JumpTarget | None]


class JumpMenuState:
    """Pure key-driven menu state. `handle_key` returns an Action when a key
    resolves the menu, else None (the menu stays open)."""

    def __init__(self, cassette: Cassette, cur_phase: int, cur_group: int) -> None:
        self.cassette = cassette
        self.rows = build_jump_rows(cassette, cur_phase, cur_group)
        self.expanded: int | None = None  # row index whose set rows are shown
        self.digits = ""                  # typed row number
        self.confirm: int | None = None   # row index awaiting the redo 'y'
        self.cursor = 0                   # index into items()
        for i, row in enumerate(self.rows):
            if (row.phase_idx, row.group_idx) == (cur_phase, cur_group):
                self.cursor = i
                break

    def _group(self, row: JumpRow) -> Group:
        return self.cassette.phases[row.phase_idx].groups[row.group_idx]

    def items(self) -> list[tuple[str, object]]:
        """Flattened display list: ("group", row_idx) entries plus, under the
        expanded row, its ("set", SetRow) entries."""
        out: list[tuple[str, object]] = []
        for i, row in enumerate(self.rows):
            out.append(("group", i))
            if self.expanded == i:
                for sr in build_set_rows(row.phase_idx, row.group_idx, self._group(row)):
                    out.append(("set", sr))
        return out

    def handle_key(self, key: str) -> Action | None:
        if self.confirm is not None:
            # Redo is the only destructive action: it needs an explicit 'y';
            # any other key backs out of the confirmation.
            row = self.rows[self.confirm]
            self.confirm = None
            if key == "y":
                return ("redo", JumpTarget(row.phase_idx, row.group_idx, redo=True))
            return None
        if key in ("esc", "q"):
            return ("cancel", None)
        if key in ("up", "k"):
            self.cursor = max(0, self.cursor - 1)
            self.digits = ""
        elif key in ("down", "j"):  # 'j' means down *inside* the menu
            self.cursor = min(len(self.items()) - 1, self.cursor + 1)
            self.digits = ""
        elif key in ("right", "l"):
            self._expand()
        elif key == "left":
            self._collapse()
        elif key.isascii() and key.isdigit():
            # ASCII only: isdigit() also accepts '²' etc., which _select's
            # int() would crash on — non-ASCII digits are simply ignored.
            self.digits += key
        elif key == "\x7f":  # backspace
            self.digits = self.digits[:-1]
        elif key == "r":
            kind, val = self.items()[self.cursor]
            if kind == "group" and self.rows[val].completed:
                self.confirm = val
        elif key == "enter":
            return self._select()
        return None

    def _select(self) -> Action | None:
        if self.digits:
            n, self.digits = int(self.digits), ""
            if not 1 <= n <= len(self.rows):
                return None  # invalid row number: ignore, menu stays open
            row = self.rows[n - 1]
            return ("jump", JumpTarget(row.phase_idx, row.group_idx))
        kind, val = self.items()[self.cursor]
        if kind == "group":
            row = self.rows[val]
            return ("jump", JumpTarget(row.phase_idx, row.group_idx))
        if val.completed:
            # Replaying a recorded set would overwrite its result; redo is
            # the only destructive action, so a done set is not a target.
            return None
        return ("jump", JumpTarget(
            val.phase_idx, val.group_idx, ex_idx=val.ex_idx, round_idx=val.round_idx,
        ))

    def _expand(self) -> None:
        kind, val = self.items()[self.cursor]
        if kind != "group":
            return
        if self._group(self.rows[val]).exercises:
            self.expanded = val
            # Set rows insert below the group row, whose items() index is
            # exactly its row index while it is the (only) expanded row.
            self.cursor = val

    def _collapse(self) -> None:
        kind, val = self.items()[self.cursor]
        if kind == "set":
            self.cursor = self.expanded  # back onto the parent group row
            self.expanded = None
        elif kind == "group" and self.expanded == val:
            self.expanded = None
            self.cursor = val


class EditMenuState:
    """Picks one recorded set. Sets without a result are not listed: the jump
    menu plays those."""

    def __init__(self, cassette: Cassette, start: tuple[int, int, int, int] | None = None) -> None:
        self.rows = recorded_rows(cassette)
        places = [row.place for row in self.rows]
        self.cursor = places.index(start) if start in places else max(0, len(places) - 1)

    def handle_key(self, key: str) -> tuple[str, SetRow | None] | None:
        """("edit", row) or ("cancel", None) once a key settles it."""
        if key in ("esc", "q"):
            return ("cancel", None)
        if key in ("up", "k"):
            self.cursor = max(0, self.cursor - 1)
        elif key in ("down", "j"):
            self.cursor = max(0, min(len(self.rows) - 1, self.cursor + 1))
        elif key == "enter" and self.rows:
            return ("edit", self.rows[self.cursor])
        return None


# ---------------------------------------------------------------------------
# Renderers (pure: state in, Menu out)
# ---------------------------------------------------------------------------

_FINISHED = ("✓ done", "skipped")


def render_jump_panel(state: JumpMenuState) -> Menu:
    """The jump menu: rows, cursor, expansion, and below them the typed digits
    or the redo question."""
    rows = []
    for kind, val in state.items():
        if kind == "group":
            row = state.rows[val]
            rows.append(MenuRow(f"{val + 1:>2}. {row.label}", row.status, row.status in _FINISHED))
        else:
            rows.append(MenuRow(f"      {val.label}", val.status, muted=True))

    prompt, style = "", {}
    if state.confirm is not None:
        row = state.rows[state.confirm]
        n_recorded = sum(
            s.actual_reps is not None for ex in state._group(row).exercises for s in ex.sets
        )
        prompt = (
            f"Redo {row.label}? Clears {n_recorded} recorded set(s)"
            " — y = yes, any other key = no"
        )
        style = {"prompt_style": LATE}
    elif state.digits:
        prompt = f"Go to row: {state.digits}_"
    return Menu("Jump to", tuple(rows), state.cursor, prompt, hints=JUMP_KEYS, **style)


def render_edit_panel(state: EditMenuState, rest: tuple[str, str] = ("", REST)) -> Menu:
    """`rest` is the ui.rest_line of the rest that goes on meanwhile."""
    rows = tuple(MenuRow(row.label, row.status) for row in state.rows)
    return Menu("Edit a set", rows, state.cursor, *rest, hints=EDIT_KEYS)
