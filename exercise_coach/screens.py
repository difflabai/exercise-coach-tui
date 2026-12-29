"""Interactive screens, all built on a single `run_screen` key/render loop.

Every screen is a render closure plus a key→Event map. `run_screen` owns the
wait/read/render cycle and the global keys:

- `p` shows the pause overlay (when a `pause` callable is supplied); the
  screen's clock (`_Stage`) stands still meanwhile, and with it its timers,
  its sound cues and the buddy.
- Ctrl-Z raises `WorkoutPaused` so the CLI can suspend the process.

What outlives one screen is in `Session`: the player makes one per workout and
passes it to every screen. `play_set` is a whole set: it shows the right
screens, asks for the count when needed, and records the result.

`now`, `read_key`, and `sleep` are injectable so screens can be driven
headlessly in tests; the defaults are the real clock/terminal.
"""

import contextlib
import math
import time
from collections.abc import Iterable, Iterator, Mapping
from dataclasses import dataclass, field, replace
from typing import Callable, NamedTuple

from rich.console import Console
from rich.live import Live

from .audio import (
    chime_seconds_left,
    play_sound,
    sound_go,
    sound_rest_done,
    sound_rest_warning,
    sound_tick,
    stop_sounds,
)
from .audio import settings as audio_settings
from .buddy import BuddyProfile, Mood, Movement, movement_for
from .cassette import rounds_completed
from .events import Event
from .history import LastPerformance
from .jumpmenu import (
    EditMenuState,
    JumpMenuState,
    JumpTarget,
    recorded_rows,
    render_edit_panel,
    render_jump_panel,
)
from .models import Cassette, ExerciseData, Group, SetData, TimedCue
from .term import (
    WorkoutPaused,
    cbreak,
    drain_stdin,
    held_down,
    tolerate_encoding,
    unwind_on_signals,
    wait_for_key,
)
from .term import (
    read_key as _real_read_key,
)
from .tts import say, terminate_say, wait_for_speech, wind_down
from .ui import (
    FLASH_SECONDS,
    NAG_PERIOD,
    build_complete_panel,
    build_context_panel,
    build_count_panel,
    build_hold_panel,
    build_overview,
    build_pause_panel,
    build_progress_bar,
    build_ready_panel,
    build_rest_panel,
    build_set_panel,
    build_setup_panel,
    just_did,
    render_layout,
    rest_line,
)
from .widgets import Line

OVERTIME_NAGS = [
    "Rest is over, let's go.",
    "Time's up.",
    "Clock's done, you're not.",
    "Let's move.",
]

# Soft warning tick this many seconds before the rest ends...
REST_WARNING_AT = 5
# ...but not for tiny rests, where the blip and the rest-done ding would
# land back-to-back.
REST_WARNING_MIN = 8
COUNTDOWN = 3        # beats before a hold starts, and before a rest ends
INTRO_WAIT = 10      # seconds a hold's countdown waits for the lift's intro
CHIME_WAIT = 0.5     # ... and for a chime before it says that it waits

# What the voice says around a hold.
HOLD_READY, HOLD_GO, HOLD_OVER = "Get in position", "Go", "Done"

FRAME = 1 / 12       # seconds between frames while something is moving
CALM_FRAME = 1 / 4   # ... and on screens where only the buddy fidgets

# A screen left open longer than this was a break, not training.
LONGEST_SCREEN = 600


def get_cues_for_round(group: Group, round_idx: int) -> list[TimedCue]:
    if round_idx < len(group.voice_during_set):
        return group.voice_during_set[round_idx]
    return []


# ---------------------------------------------------------------------------
# The session: what outlives a screen
# ---------------------------------------------------------------------------

Place = tuple[int, int, int, int]  # phase, group, round, exercise


def set_at(cassette: Cassette, place: Place) -> SetData:
    phase, group, round_idx, ex_idx = place
    return cassette.phases[phase].groups[group].exercises[ex_idx].sets[round_idx]


def record_set(s: SetData, actual: int, *, failed: bool = False) -> None:
    """Write down a result. Below the target is a failure and above it never
    is; exactly on it only when it was reported as one with 'f'."""
    s.actual_reps = actual
    s.failure = actual < s.reps or (failed and actual == s.reps)


@dataclass
class Session:
    """What the screens of one workout share."""
    last: Mapping[str, LastPerformance] = field(default_factory=dict)  # by exercise name
    profile: BuddyProfile = BuddyProfile()
    on_fix: Callable[[], None] | None = None  # called after a set was corrected
    latest: Place | None = None  # the set recorded last
    landed_at: float = -math.inf  # when that was
    active: float = 0.0           # seconds of training, without pauses and long absences
    ended: float = 0.0            # time.time() when nothing was left to do, 0 until then
    finished: bool = False        # the workout is over and saved: nothing to resume
    quit: bool = False            # Ctrl-C on the finish screen: leave the app, too

    def record(
        self, cassette: Cassette, place: Place, actual: int, *, at: float, failed: bool = False,
    ) -> None:
        record_set(set_at(cassette, place), actual, failed=failed)
        self.latest, self.landed_at = place, at

    def record_group(self, cassette: Cassette, phase: int, group_idx: int, *, at: float) -> None:
        """Every set of the group that has no result yet was done as prescribed."""
        group = cassette.phases[phase].groups[group_idx]
        for r in range(group.rounds):
            for e, ex in enumerate(group.exercises):
                if ex.sets[r].actual_reps is None:
                    self.record(cassette, (phase, group_idx, r, e), ex.sets[r].reps, at=at)

    def fixable(self, cassette: Cassette) -> Place | None:
        """The set that `e` corrects: the one recorded last. After a resume,
        or when that one was cleared, the last one in the workout."""
        if self.latest and set_at(cassette, self.latest).actual_reps is not None:
            return self.latest
        rows = recorded_rows(cassette)
        return rows[-1].place if rows else None


# ---------------------------------------------------------------------------
# The one key-input screen loop
# ---------------------------------------------------------------------------

@contextlib.contextmanager
def full_screen(console: Console | None = None) -> Iterator[Live]:
    """The alternate screen, for as long as the block lasts.

    Only `render_layout` paints it, once per changed frame. Whatever ends the
    block (Ctrl-C, Ctrl-Z, an error, a kill), the terminal is put back."""
    tolerate_encoding()
    with (
        unwind_on_signals(), cbreak(),
        Live(console=console or Console(), screen=True, auto_refresh=False) as live,
    ):
        yield live
        # Keys meant for this screen must not reach the shell.
        drain_stdin()


def run_screen(
    live: Live,
    render_fn: Callable[[], None],
    keymap: dict[str, Event],
    tick: Callable[[], Event | None] | None = None,
    *,
    now: Callable[[], float] = time.time,
    read_key: Callable[[], str] | None = None,
    pause: Callable[[], None] | None = None,
    char_handler: Callable[[str], object] | None = None,
    takes: Callable[[str], bool] | None = None,
    poll: float = 0.25,
    frame: float | Callable[[], float] = FRAME,
    sleep: Callable[[float], None] = time.sleep,
    suspendable: bool = True,
) -> Event:
    """Run one interactive screen until a mapped key (or tick) yields an Event.

    - `render_fn()` draws the current frame.
    - `keymap` maps keys (as returned by `read_key`) to Events.
    - `tick()` runs each cycle before rendering; returning an Event ends the
      screen (used by timers).
    - `pause` (if given) is invoked on 'p'; it is expected to show the pause
      overlay and compensate the screen's timers.
    - `takes` sees every key first and returns True for the ones it used up
      (digits being typed in place of a number).
    - `char_handler` receives unmapped non-empty keys (digit input etc.).
    - `frame` is how many seconds a frame may stand, or a function that knows
      when the next thing is due. A key ends the wait at once.
    - Ctrl-Z raises WorkoutPaused, unless `suspendable=False` (screens with
      pending unsaved input, like the failure-reps prompt, ignore it).

    When a custom `read_key` is injected (tests), the real terminal is left
    untouched, and each cycle sleeps `poll` seconds instead of a frame.
    """
    real_input = read_key is None
    if real_input:
        read_key = _real_read_key

    def wait() -> None:
        if real_input:
            wait_for_key(frame() if callable(frame) else frame)
        else:
            sleep(poll)

    with cbreak() if real_input else contextlib.nullcontext():
        while True:
            if tick is not None:
                ev = tick()
                if ev is not None:
                    return ev

            render_fn()

            key = read_key()
            if not key:
                wait()
                continue
            repeated = real_input and held_down(key)
            # A key held a moment too long must not run through screens.
            if repeated and (key in keymap or key in ("enter", "p", "m")):
                continue
            if takes is not None and takes(key):
                continue
            if key in keymap:
                return keymap[key]
            if key == "ctrl-z":
                if suspendable:
                    raise WorkoutPaused()
                wait()
                continue
            if key == "p" and pause is not None:
                pause()
                continue
            # Global volume keys, available on every screen. A screen-specific
            # mapping always wins (keymap is checked first, above), and these
            # never count as activity: no timer state is touched — the loop
            # just re-renders with the new footer level.
            if key == "-":
                audio_settings.step_down()
                continue
            if key in ("+", "="):  # '=' is unshifted '+' on most layouts
                audio_settings.step_up()
                continue
            if key == "m":
                audio_settings.toggle_mute()
                if audio_settings.muted:
                    # Hard mute: silence in-flight speech and chimes too,
                    # not just the next utterance.
                    terminate_say()
                    stop_sounds()
                continue
            if key == "\x0c" and live is not None:  # Ctrl-L: something wrote over us
                live.refresh()
                continue
            if char_handler is not None:
                char_handler(key)
            if not real_input:
                sleep(poll)


class Cues:
    """Sounds tied to moments of a screen's clock.

    Each plays once, on the first frame at or after its moment, however late
    that frame is. If it is so late that several are due, only the newest
    plays: two beats at once would sound like one loud one. The clock stands
    still during a pause, so pausing neither skips nor repeats a sound."""

    def __init__(self, cues: Iterable[tuple[float, Callable[[], None]]]) -> None:
        self._cues = sorted(cues, key=lambda cue: cue[0])

    def play(self, elapsed: float) -> None:
        due = [sound for at, sound in self._cues if at <= elapsed]
        del self._cues[:len(due)]
        if due:
            due[-1]()

    def wait(self, elapsed: float) -> float:
        """Seconds until the next one."""
        return self._cues[0][0] - elapsed if self._cues else math.inf


class CountEntry:
    """A number typed in place of the one on screen. Three digits, or room for
    ten times the `target`: some count steps or metres."""

    def __init__(self, target: int = 0) -> None:
        self.digits = ""
        self._most = max(3, len(str(int(target))) + 1)

    @property
    def count(self) -> int | None:
        return int(self.digits) if self.digits else None

    def take(self, key: str) -> bool:
        """Edit the number. False for keys that have nothing to do with it."""
        # ASCII only: isdigit() also accepts '²' etc., which int() would crash
        # on — non-ASCII digits are simply ignored.
        if key.isascii() and key.isdigit():
            self.digits = (self.digits + key)[:self._most]
        elif key in ("\x7f", "\x08"):  # backspace
            self.digits = self.digits[:-1]
        else:
            return False
        return True

    def take_over(self, key: str) -> bool:
        """Like `take`, for a screen that has keys of its own: while a number
        shows, letters are more likely typos than wishes. Only `f` (failed at
        this number) and the volume keys still work."""
        if self.take(key):
            return True
        if key == "esc":
            self.digits = ""
            return True
        return bool(self.digits) and key.isalpha() and len(key) == 1 and key not in "fm"


# ---------------------------------------------------------------------------
# What every workout screen has in common
# ---------------------------------------------------------------------------

class _Stage:
    """One screen of the workout: its place, its clock, and its frame."""

    def __init__(
        self, live: Live, cassette: Cassette, phase: int, group_idx: int,
        avg_rep_set: float, session: Session | None, now, read_key, sleep,
    ) -> None:
        self.live, self.cassette = live, cassette
        self.phase, self.group_idx = phase, group_idx
        self.avg_rep_set = avg_rep_set
        self.session = session or Session()
        self.now, self.read_key, self.sleep = now, read_key, sleep
        self.start = now()   # shifted by pauses
        self.paused = 0.0
        self.movement: Movement | None = None
        # What the pause card shows: its arguments, asked for when 'p' is hit.
        self.pause_card: Callable[[], dict] = dict
        # Seconds of rest to go, also while another screen covers the rest.
        # None when nobody is resting.
        self.rest_left: Callable[[], float] | None = None

    @property
    def elapsed(self) -> float:
        return self.now() - self.start

    @property
    def io(self) -> dict:
        return {"now": self.now, "read_key": self.read_key, "sleep": self.sleep}

    @property
    def place(self) -> tuple:
        """The leading arguments of every screen function."""
        return self.live, self.cassette, self.phase, self.group_idx

    def rest_line(self) -> tuple[str, str]:
        """The rest clock, for a card that covers it."""
        return rest_line(self.rest_left() if self.rest_left else None)

    def flash(self) -> Place | None:
        """The set that landed a moment ago."""
        fresh = 0 <= self.now() - self.session.landed_at < FLASH_SECONDS
        return self.session.latest if fresh else None

    def group_flash(self) -> tuple[int, int] | None:
        place = self.flash()
        return place[2:] if place and place[:2] == (self.phase, self.group_idx) else None

    def draw(
        self, panel, mood: Mood, *, intensity: float = 0.0, at: tuple[int, int] | None = None,
    ) -> None:
        """`at` is the (phase, group) to mark, if not the one being played."""
        # The in-progress rest belongs to the round already recorded, so the
        # cassette can't see it: the ETA gets the live countdown.
        rest_remaining = max(0.0, self.rest_left()) if self.rest_left else 0.0
        render_layout(
            self.live, build_overview(self.cassette, *(at or (self.phase, self.group_idx))), panel,
            build_progress_bar(self.cassette, self.avg_rep_set, rest_remaining),
            mood=mood, mood_intensity=intensity, now=self.now(), flash=self.flash(),
            movement=self.movement, profile=self.session.profile, since=self.start,
        )

    def pause(self) -> None:
        began = self.now()
        try:
            pause_screen(
                *self.place, self.avg_rep_set, session=self.session, **self.pause_card(), **self.io,
            )
        finally:
            away = self.now() - began
            self.start += away
            self.paused += away

    def run(self, render: Callable[[], None], keymap: dict[str, Event], **options) -> Event:
        """A screen that can be paused, and whose time counts as training."""
        try:
            return self.overlay(render, keymap, pause=self.pause, **options)
        finally:
            self.session.active += min(max(0.0, self.elapsed), LONGEST_SCREEN)

    def overlay(self, render: Callable[[], None], keymap: dict[str, Event], **options) -> Event:
        # Suspending keeps the progress of a workout; a finished one has none.
        options.setdefault("suspendable", not self.session.finished)
        return run_screen(self.live, render, keymap, **options, **self.io)

    # -- the set that `e` corrects ------------------------------------------

    def remark(self) -> Line | None:
        """What was recorded last: the set `e` corrects."""
        place = self.session.fixable(self.cassette)
        if place is None:
            return None
        phase, group_idx, round_idx, ex_idx = place
        group = self.cassette.phases[phase].groups[group_idx]
        here = (phase, group_idx) == (self.phase, self.group_idx)
        return just_did(
            group.exercises[ex_idx], round_idx, named=not here or len(group.exercises) > 1,
        )

    def fix_keys(self, tick: Callable[[], None] | None = None) -> Callable[[str], bool]:
        """Handles `e` inside a screen, which goes on underneath: `tick` keeps
        its clock and sounds going."""
        def takes(key: str) -> bool:
            if key != "e" or self.session.fixable(self.cassette) is None:
                return False
            fix_last_set(
                *self.place, self.avg_rep_set, session=self.session, tick=tick,
                rest_left=self.rest_left, **self.io,
            )
            return True
        return takes


# ---------------------------------------------------------------------------
# Pause
# ---------------------------------------------------------------------------

def pause_screen(
    live: Live, cassette: Cassette, cur_phase: int, cur_group: int,
    avg_rep_set: float = 30.0,
    *,
    session: Session | None = None,
    now: Callable[[], float] = time.time,
    read_key: Callable[[], str] | None = None,
    sleep: Callable[[float], None] = time.sleep,
    **card,
) -> float:
    """Show pause overlay. Returns seconds spent paused. `card` goes to
    build_pause_panel: the lift, and the clock that stands still."""
    terminate_say()
    wind_down()  # what was cut off is not Rep's comment on a pause
    stage = _Stage(
        live, cassette, cur_phase, cur_group, avg_rep_set, session, now, read_key, sleep,
    )

    if card.get("clock_name") == "Rest":
        stage.rest_left = lambda: card["remaining"]

    def render() -> None:
        stage.draw(build_pause_panel(stage.elapsed, **card), Mood.PAUSED)

    stage.overlay(render, {"p": Event.DONE, "enter": Event.DONE}, frame=CALM_FRAME)
    return stage.elapsed


# ---------------------------------------------------------------------------
# Jump menu overlay
# ---------------------------------------------------------------------------

def _run_menu(stage: _Stage, state, panel, tick: Callable[[], None] | None = None):
    """Drive a menu state with keys until one of them settles it; returns what
    its handle_key returned.

    'p' pause is deliberately absent here (the menu itself is already a
    stopping point); the global volume keys stay live."""
    settled = []

    def on_tick() -> Event | None:
        # char_handler can't end run_screen directly; it parks the resolving
        # action here and the next tick ends the screen.
        if tick is not None:
            tick()
        return Event.DONE if settled else None

    def on_char(key: str) -> None:
        action = state.handle_key(key)
        if action is not None:
            settled.append(action)

    stage.overlay(
        lambda: stage.draw(panel(state), Mood.READY), {}, tick=on_tick,
        char_handler=on_char, poll=0.1, frame=CALM_FRAME,
    )
    return settled[0]


def jump_menu_screen(
    live: Live, cassette: Cassette, cur_phase: int, cur_group: int,
    avg_rep_set: float = 30.0,
    *,
    session: Session | None = None,
    now: Callable[[], float] = time.time,
    read_key: Callable[[], str] | None = None,
    sleep: Callable[[float], None] = time.sleep,
) -> JumpTarget | None:
    """Show the jump-menu overlay. Returns the chosen JumpTarget (group- or
    set-level, redo-flagged after a 'y' confirmation) or None on cancel.

    All menu logic lives in the pure JumpMenuState."""
    stage = _Stage(
        live, cassette, cur_phase, cur_group, avg_rep_set, session, now, read_key, sleep,
    )
    kind, target = _run_menu(
        stage, JumpMenuState(cassette, cur_phase, cur_group), render_jump_panel,
    )
    return target if kind != "cancel" else None


# ---------------------------------------------------------------------------
# Correcting a recorded set
# ---------------------------------------------------------------------------

def _count_screen(
    stage: _Stage, place: Place, keymap: dict[str, Event], *,
    recorded: int | None = None, title: str = "", hints=(),
    tick: Callable[[], None] | None = None,
) -> tuple[Event, int | None]:
    """Ask for the reps (or seconds) of one set. Returns the event and the
    number, None if none was typed. `hints` name keys beyond the card's own."""
    phase, group_idx, round_idx, ex_idx = place
    group = stage.cassette.phases[phase].groups[group_idx]
    entry = CountEntry(group.exercises[ex_idx].sets[round_idx].reps)

    def render() -> None:
        card = build_count_panel(
            group, round_idx, ex_idx, entry.digits, recorded=recorded, title=title,
            rest=stage.rest_line(),
        )
        stage.draw(
            replace(card, hints=(*card.hints, *hints)), Mood.ASKING, at=(phase, group_idx),
        )

    # suspendable=False: Ctrl-Z would discard the typed count (it is only
    # written down after this returns), so ignore it here.
    ev = stage.overlay(
        render, keymap, tick=tick, char_handler=entry.take,
        poll=0.1, frame=CALM_FRAME, suspendable=False,
    )
    return ev, entry.count


def _fix_set(
    stage: _Stage, place: Place, *, title: str = "", hints=(), more: dict[str, Event] | None = None,
    tick: Callable[[], None] | None = None,
) -> Event:
    """Show what a set has recorded and let a typed number replace it. Nothing
    else changes. Returns DONE, BACK (kept), or an event from `more`."""
    s = set_at(stage.cassette, place)
    ev, count = _count_screen(
        stage, place, {"enter": Event.DONE, "esc": Event.BACK, **(more or {})},
        recorded=s.actual_reps or 0, title=title, hints=hints, tick=tick,
    )
    if ev is Event.DONE and count is not None:
        record_set(s, count)
        if stage.session.on_fix is not None:
            stage.session.on_fix()
    return ev


def fix_last_set(
    live: Live, cassette: Cassette, cur_phase: int, cur_group: int,
    avg_rep_set: float = 30.0,
    *,
    session: Session | None = None,
    tick: Callable[[], None] | None = None,
    rest_left: Callable[[], float] | None = None,
    now: Callable[[], float] = time.time,
    read_key: Callable[[], str] | None = None,
    sleep: Callable[[float], None] = time.sleep,
) -> None:
    """Correct the set recorded last, or with another `e` any other one.
    `tick` runs every cycle: the clock of the screen underneath goes on, and
    so does the rest it may be counting down (`rest_left`)."""
    stage = _Stage(
        live, cassette, cur_phase, cur_group, avg_rep_set, session, now, read_key, sleep,
    )
    stage.rest_left = rest_left
    place = stage.session.fixable(cassette)
    if place is None:
        return
    several = len(recorded_rows(cassette)) > 1
    ev = _fix_set(
        stage, place, tick=tick,
        more={"e": Event.EDIT} if several else None,
        hints=(("e", "another set"),) if several else (),
    )
    if ev is Event.EDIT:
        edit_set_screen(
            live, cassette, cur_phase, cur_group, avg_rep_set,
            start=place, session=stage.session, tick=tick, rest_left=rest_left, **stage.io,
        )


def edit_set_screen(
    live: Live, cassette: Cassette, cur_phase: int = -1, cur_group: int = -1,
    avg_rep_set: float = 30.0,
    *,
    start: Place | None = None,
    session: Session | None = None,
    tick: Callable[[], None] | None = None,
    rest_left: Callable[[], float] | None = None,
    now: Callable[[], float] = time.time,
    read_key: Callable[[], str] | None = None,
    sleep: Callable[[float], None] = time.sleep,
) -> Place | None:
    """Pick any recorded set and correct it. The cursor begins on `start`, or
    on the last one. Returns the corrected set's place, None if all were kept."""
    if not recorded_rows(cassette):
        return None
    stage = _Stage(
        live, cassette, cur_phase, cur_group, avg_rep_set, session, now, read_key, sleep,
    )
    stage.rest_left = rest_left
    while True:
        kind, row = _run_menu(
            stage, EditMenuState(cassette, start),
            lambda state: render_edit_panel(state, stage.rest_line()), tick,
        )
        if kind == "cancel":
            return None
        if _fix_set(stage, row.place, title="Fix set", tick=tick) is Event.DONE:
            return row.place
        start = row.place


# ---------------------------------------------------------------------------
# Transition (setup) screen between groups
# ---------------------------------------------------------------------------

def next_up_line(group: Group) -> str:
    """What the voice says on the setup screen."""
    line = "Next up: " + " and ".join(ex.name for ex in group.exercises)
    if group.exercises and group.exercises[0].load:
        line += f", {group.exercises[0].load}"
    return line


def transition_screen(
    live: Live, cassette: Cassette, cur_phase: int, cur_group: int,
    group: Group, avg_rep_set: float = 30.0,
    *,
    completed: bool = False,
    session: Session | None = None,
    now: Callable[[], float] = time.time,
    read_key: Callable[[], str] | None = None,
    sleep: Callable[[float], None] = time.sleep,
) -> Event:
    """Show a setup/transition screen between groups. Blocks until a key.
    Returns DONE, SKIP, BACK, JUMP, or DID_IT (the caller records the group).

    With `completed=True` (reached via 'b' onto an already-finished group)
    it instead offers an explicit redo: Enter/s = move on (DONE),
    r = REDO (the caller clears the group's progress), b = further BACK."""
    stage = _Stage(
        live, cassette, cur_phase, cur_group, avg_rep_set, session, now, read_key, sleep,
    )
    stage.pause_card = lambda: {"group": group, "round_idx": rounds_completed(group)}
    first = group.exercises[0] if group.exercises else None
    last = stage.session.last.get(first.name) if len(group.exercises) == 1 else None

    if completed:
        keymap = {
            "enter": Event.DONE, "s": Event.DONE, "r": Event.REDO,
            "b": Event.BACK, "j": Event.JUMP,
        }
    else:
        keymap = {
            "enter": Event.DONE, "d": Event.DID_IT, "s": Event.SKIP,
            "b": Event.BACK, "j": Event.JUMP,
        }
        say(next_up_line(group))

    def render() -> None:
        remark = stage.remark()
        if completed:
            card = build_complete_panel(group, last=last, can_fix=remark is not None)
        else:
            card = build_setup_panel(group, last=last, remark=remark, can_fix=remark is not None)
        stage.draw(card, Mood.READY)

    return stage.run(
        render, keymap, takes=stage.fix_keys(),
        frame=lambda: FRAME if stage.elapsed < 3 else CALM_FRAME,  # he waves first
    )


# ---------------------------------------------------------------------------
# Context exercise screen
# ---------------------------------------------------------------------------

def context_screen(
    live: Live, cassette: Cassette, name: str, note: str,
    avg_rep_set: float = 30.0,
    *,
    session: Session | None = None,
    now: Callable[[], float] = time.time,
    read_key: Callable[[], str] | None = None,
    sleep: Callable[[float], None] = time.sleep,
) -> Event:
    """Show a context exercise note. Blocks until Enter."""
    stage = _Stage(live, cassette, -1, -1, avg_rep_set, session, now, read_key, sleep)
    return stage.run(
        lambda: stage.draw(build_context_panel(name, note), Mood.READY),
        {"enter": Event.DONE}, frame=lambda: FRAME if stage.elapsed < 3 else CALM_FRAME,
    )


# ---------------------------------------------------------------------------
# Rest timer
# ---------------------------------------------------------------------------

def _next_slot(group: Group) -> tuple[int, int] | None:
    """(round, exercise) of the first set without a result."""
    for r in range(group.rounds):
        for e, ex in enumerate(group.exercises):
            if r < len(ex.sets) and ex.sets[r].actual_reps is None:
                return r, e
    return None


def rest_timer(
    live: Live, cassette: Cassette, cur_phase: int, cur_group: int,
    rest_seconds: int, avg_rep_set: float = 30.0,
    *,
    session: Session | None = None,
    now: Callable[[], float] = time.time,
    read_key: Callable[[], str] | None = None,
    sleep: Callable[[float], None] = time.sleep,
) -> Event:
    """Countdown rest timer. Returns DONE, SKIP, BACK, or JUMP."""
    stage = _Stage(
        live, cassette, cur_phase, cur_group, avg_rep_set, session, now, read_key, sleep,
    )
    group = cassette.phases[cur_phase].groups[cur_group]
    slot = _next_slot(group)
    coming: dict = {}
    if slot is not None:
        coming = {"group": group, "round_idx": slot[0], "ex_idx": slot[1]}
    last = stage.session.last.get(group.exercises[slot[1]].name) if slot else None
    nags = 0

    # Beats on 3, 2, 1, then the ding just past zero, when the clock turns
    # over. A rest that starts inside the countdown gets the beats that are left.
    sounds = [
        (rest_seconds - n, lambda: play_sound(sound_tick())) for n in range(1, COUNTDOWN + 1)
    ]
    sounds = [(at, sound) for at, sound in sounds if at > 0]
    if rest_seconds >= REST_WARNING_MIN:
        sounds.append((rest_seconds - REST_WARNING_AT, lambda: play_sound(sound_rest_warning())))
    sounds.append((
        math.nextafter(rest_seconds, math.inf), lambda: play_sound(sound_rest_done()),
    ))
    cues = Cues(sounds)

    def tick() -> None:
        nonlocal nags
        cues.play(stage.elapsed)
        overtime = int(stage.elapsed - rest_seconds)
        if overtime // NAG_PERIOD > nags:
            nags = overtime // NAG_PERIOD
            say(OVERTIME_NAGS[nags % len(OVERTIME_NAGS)], timely=True)

    def render() -> None:
        remaining = rest_seconds - stage.elapsed
        late = remaining < 0
        remark = stage.remark()
        card = build_rest_panel(
            rest_seconds, remaining, late, **coming, last=last,
            remark=remark, can_fix=remark is not None, flash=stage.group_flash(),
        )
        stage.draw(
            card, Mood.OVERTIME if late else Mood.RESTING,
            intensity=float(nags) if late else remaining,  # seconds left: wakes Rep near 0
        )

    stage.rest_left = lambda: rest_seconds - stage.elapsed
    stage.pause_card = lambda: {
        **coming, "clock_name": "Rest", "remaining": rest_seconds - stage.elapsed,
        "total": rest_seconds,
    }
    return stage.run(
        render,
        {"enter": Event.DONE, "s": Event.SKIP, "b": Event.BACK, "j": Event.JUMP},
        tick=tick, takes=stage.fix_keys(tick),
        frame=lambda: min(FRAME, cues.wait(stage.elapsed)),
    )


# ---------------------------------------------------------------------------
# Timed hold
# ---------------------------------------------------------------------------

def _count_in(stage: _Stage, group: Group, round_idx: int, ex_idx: int) -> Event:
    """3, 2, 1 before a hold. A real screen, not a blind sleep loop, so keys
    work here like everywhere: volume, pause, Ctrl-Z, and the hold's own s/b
    (skip/back apply to the whole hold).

    "Go" cuts off whatever is being said, so the count only starts when the
    voice has finished introducing the lift, and the last set's chime has rung
    out over which nobody would hear it. Enter does not wait for that."""
    last = stage.session.last.get(group.exercises[ex_idx].name)
    cues = Cues((n, lambda: play_sound(sound_tick())) for n in range(COUNTDOWN))
    counting = talking = False

    def start_counting() -> None:
        nonlocal counting
        counting = True
        stage.session.active += stage.elapsed
        stage.start = stage.now()
        say(HOLD_READY)

    def tick() -> Event | None:
        nonlocal talking
        if not counting:
            silent = wait_for_speech(0)
            talking = talking or not silent
            if not (silent and not chime_seconds_left()) and stage.elapsed < INTRO_WAIT:
                return None
            start_counting()
        if stage.elapsed >= COUNTDOWN:
            return Event.DONE
        cues.play(stage.elapsed)
        return None

    def takes(key: str) -> bool:
        if key != "enter" or counting:
            return False
        terminate_say()
        start_counting()
        return True

    def render() -> None:
        secs_left = max(1, COUNTDOWN - int(stage.elapsed)) if counting else COUNTDOWN
        card = build_ready_panel(
            group, round_idx, ex_idx, secs_left, last=last,
            # Not for the moment that a chime takes: that would only flicker.
            waiting=not counting and (talking or stage.elapsed >= CHIME_WAIT),
            counting=counting,
        )
        stage.draw(card, Mood.READY, intensity=1)

    def frame() -> float:
        if not counting:
            return FRAME
        return min(FRAME, cues.wait(stage.elapsed), COUNTDOWN - stage.elapsed)

    return stage.run(
        render, {"s": Event.SKIP, "b": Event.BACK}, tick=tick, takes=takes, frame=frame,
    )


def timed_hold(
    live: Live, cassette: Cassette, cur_phase: int, cur_group: int,
    group: Group, ex: ExerciseData, round_idx: int, ex_idx: int,
    avg_rep_set: float = 30.0,
    *,
    session: Session | None = None,
    now: Callable[[], float] = time.time,
    read_key: Callable[[], str] | None = None,
    sleep: Callable[[float], None] = time.sleep,
) -> tuple[Event, int]:
    """Run a timed hold. Returns (event, seconds held).

    - The timer running out returns (DONE, duration): a full hold.
    - Enter ends the hold early, crediting the second in progress:
      seconds held = int(elapsed) + 1, capped at the target — so ending
      during the final displayed second rounds up to the full duration.
      The caller records a shortfall (held < duration) as a failure.
    - 'f' ("I broke earlier") returns (FAIL, 0); the caller asks for the
      actual seconds.
    - SKIP/BACK return 0 seconds; nothing is recorded.
    """
    def new_stage() -> _Stage:
        stage = _Stage(
            live, cassette, cur_phase, cur_group, avg_rep_set, session, now, read_key, sleep,
        )
        stage.movement = movement_for(ex.name, ex.tempo)
        stage.pause_card = lambda: {"group": group, "round_idx": round_idx, "ex_idx": ex_idx}
        return stage

    ev = _count_in(new_stage(), group, round_idx, ex_idx)
    if ev is not Event.DONE:
        return ev, 0

    play_sound(sound_go())
    say(HOLD_GO, interrupt=True)
    stage = new_stage()
    duration = ex.sets[round_idx].reps
    cues = list(get_cues_for_round(group, round_idx))
    last = stage.session.last.get(ex.name)

    def tick() -> Event | None:
        elapsed = stage.elapsed
        if elapsed >= duration:
            return Event.DONE
        # Fire cues at their timestamps
        if cues and elapsed >= cues[0].at_seconds:
            say(cues.pop(0).line, interrupt=True)
        return None

    def render() -> None:
        remaining = duration - stage.elapsed
        # Fraction of the hold elapsed — Rep trembles harder as it approaches 1.
        elapsed_frac = min(1.0, max(0.0, 1 - remaining / duration)) if duration else 1.0
        card = build_hold_panel(group, round_idx, ex_idx, remaining, last=last)
        stage.draw(card, Mood.HOLDING, intensity=elapsed_frac)

    stage.pause_card = lambda: {
        "group": group, "round_idx": round_idx, "ex_idx": ex_idx, "clock_name": "Hold",
        "remaining": duration - stage.elapsed, "total": duration,
    }
    # 'j' stays unmapped mid-hold (deliberate): unlike a rep set there is no
    # way to abandon a hold into the jump menu without losing the clock.
    ev = stage.run(
        render,
        {"enter": Event.DONE, "f": Event.FAIL, "s": Event.SKIP, "b": Event.BACK},
        tick=tick, frame=lambda: min(FRAME, duration - stage.elapsed),
    )
    if ev is not Event.DONE:
        return ev, 0
    # Credit the second in progress (documented boundary above): the timer
    # running out lands at elapsed >= duration and caps to a full hold.
    return ev, min(duration, int(stage.elapsed) + 1)


# ---------------------------------------------------------------------------
# Rep-based set
# ---------------------------------------------------------------------------

def rep_set_screen(
    live: Live, cassette: Cassette, cur_phase: int, cur_group: int,
    group: Group, ex: ExerciseData, round_idx: int, ex_idx: int,
    avg_rep_set: float = 30.0,
    *,
    entry: CountEntry | None = None,
    session: Session | None = None,
    now: Callable[[], float] = time.time,
    read_key: Callable[[], str] | None = None,
    sleep: Callable[[float], None] = time.sleep,
) -> tuple[Event, float]:
    """Wait for the user to finish a rep-based set.
    Returns (event, total seconds spent paused) so the caller can measure
    active set duration. Event is DONE, FAIL, SKIP, BACK, or JUMP.

    With an `entry`, typed digits take the target's place and end up there:
    DONE and FAIL are then about `entry.count`, unless that is None."""
    stage = _Stage(
        live, cassette, cur_phase, cur_group, avg_rep_set, session, now, read_key, sleep,
    )
    stage.movement = movement_for(ex.name, ex.tempo)
    stage.pause_card = lambda: {"group": group, "round_idx": round_idx, "ex_idx": ex_idx}
    last = stage.session.last.get(ex.name)

    def render() -> None:
        card = build_set_panel(
            group, round_idx, ex_idx, typed=entry.digits if entry else "", last=last,
            flash=stage.group_flash(),
        )
        if entry is None:
            card = replace(card, hints=tuple(h for h in card.hints if h[0] != "0-9"))
        stage.draw(card, Mood.WORKING)

    ev = stage.run(
        render,
        {"enter": Event.DONE, "f": Event.FAIL, "s": Event.SKIP,
         "b": Event.BACK, "j": Event.JUMP},
        takes=entry.take_over if entry else None,
    )
    return ev, stage.paused


# ---------------------------------------------------------------------------
# A whole set
# ---------------------------------------------------------------------------

class SetResult(NamedTuple):
    event: Event          # DONE (it is recorded), SKIP, BACK, or JUMP
    reaction: str = ""    # how it went, as buddy.react names it: set, beat, or fail
    seconds: float = 0.0  # spent on the set, without pauses and typing


def play_set(
    live: Live, cassette: Cassette, cur_phase: int, cur_group: int,
    round_idx: int, ex_idx: int, avg_rep_set: float = 30.0,
    *,
    session: Session,
    recorded: Callable[[str], None] = lambda _reaction: None,
    now: Callable[[], float] = time.time,
    read_key: Callable[[], str] | None = None,
    sleep: Callable[[float], None] = time.sleep,
) -> SetResult:
    """Perform one set, reps or hold, and record how it went.

    The count is the target, a number typed on the set screen, or the answer
    to "How many?" after 'f'. Above the target it is a beat, below it a
    failure; on the target 'f' still records a failure. `recorded` gets the
    reaction, and answers with a chime: the "Done" of a full hold follows it."""
    place = cur_phase, cur_group, round_idx, ex_idx
    group = cassette.phases[cur_phase].groups[cur_group]
    ex = group.exercises[ex_idx]
    s = ex.sets[round_idx]
    where = (live, cassette, cur_phase, cur_group, group, ex, round_idx, ex_idx, avg_rep_set)
    io = {"now": now, "read_key": read_key, "sleep": sleep}
    seconds = 0.0

    while True:
        entry = CountEntry(s.reps)
        start = now()
        if ex.timed:
            ev, count = timed_hold(*where, session=session, **io)
        else:
            ev, paused = rep_set_screen(*where, entry=entry, session=session, **io)
            # Measured before the prompt below can run: time spent typing a
            # count is not set-work time and must not pollute the learned pace.
            seconds += now() - start - paused
            count = s.reps if entry.count is None else entry.count
        if ev not in (Event.DONE, Event.FAIL):
            return SetResult(ev)
        failed = ev is Event.FAIL
        if failed and entry.count is None:
            stage = _Stage(
                live, cassette, cur_phase, cur_group, avg_rep_set, session, now, read_key, sleep,
            )
            keymap, hints = {"enter": Event.DONE}, ()
            if not ex.timed:  # 'f' hit by accident; a hold's clock is gone, though
                keymap, hints = {**keymap, "esc": Event.BACK}, (("Esc", "back to the set"),)
            ev, typed = _count_screen(stage, place, keymap, hints=hints)
            if ev is Event.BACK:
                continue
            count = typed or 0
        session.record(cassette, place, count, failed=failed, at=now())
        reaction = "fail" if s.failure else "beat" if count > s.reps else "set"
        ran_out = ex.timed and not failed and not s.failure
        if ran_out:
            terminate_say()  # a cue that came late
        recorded(reaction)
        if ran_out:
            say(HOLD_OVER)
        return SetResult(Event.DONE, reaction, seconds)
