"""The player state machine: an explicit playhead over the cassette.

`Player` replaces the old quadruply-nested playback loops. It holds the
cassette plus a playhead (`phase_idx, group_idx, round_idx, ex_idx`) and
reacts to typed `Event`s returned by the screens in `screens.py`.

Movement is non-destructive: `previous_group` ('b') just moves the playhead
back one group — progress is never cleared. On arrival a group resumes at
its first incomplete set. `advance_group` moves to the next incomplete group
in cassette order, skipping done/skipped ones.
"""

import time
from collections.abc import Callable, Iterator
from dataclasses import replace
from datetime import date, datetime
from statistics import median

from rich.console import Console
from rich.live import Live
from rich.text import Text

from . import settings as user_settings
from . import ui
from .audio import (
    play_sound,
    sound_group_complete,
    sound_session_complete,
    sound_set_complete,
)
from .audio import settings as audio_settings
from .buddy import BuddyProfile, bar_weight, react
from .cassette import all_groups, count_sets, group_done, rounds_completed, workout_done
from .events import Event
from .finish import Poster, finish_screen, post_note
from .history import (
    append_record,
    build_record,
    content_hash,
    last_performance,
    read_records,
    training_profile,
)
from .jumpmenu import JumpTarget
from .mattermost import load_config
from .models import Cassette, Group
from .screens import (
    HOLD_GO,
    HOLD_OVER,
    HOLD_READY,
    OVERTIME_NAGS,
    Session,
    SetResult,
    context_screen,
    full_screen,
    jump_menu_screen,
    next_up_line,
    play_set,
    rest_timer,
    transition_screen,
)
from .state import (
    clear_state,
    print_log,
    render_partial_log,
    save_partial_log,
    save_state,
)
from .term import WorkoutPaused
from .tts import prerender, retry_voices, say, speak, terminate_say, wind_down
from .wrapup import Wrapup, anything_done, posts_by_itself, save_finished


def clear_group_progress(group: Group) -> None:
    """Reset all completed sets in a group so it can be replayed.

    Kept for the future explicit 'redo' action — the only deliberately
    destructive operation. Normal navigation never clears progress."""
    group.skipped = False
    for ex in group.exercises:
        for s in ex.sets:
            s.actual_reps = None
            s.failure = False


class Player:
    """Explicit-playhead state machine over a cassette.

    `now` and `read_key` are injectable (default: real clock/terminal) so the
    player can be driven headlessly in tests. `sleep` likewise. `session` holds
    what outlives a suspension; `prior_elapsed` is how long the session had
    been running before this player took over.

    **Speech.** Authored lines queue, so none is cut off by the next automatic
    one. Only a key that moves on (`_moved_on`) makes what is being said
    history: the next line then interrupts it.
    """

    def __init__(
        self,
        cassette: Cassette,
        cassette_path: str | None = None,
        *,
        now: Callable[[], float] = time.time,
        read_key: Callable[[], str] | None = None,
        sleep: Callable[[float], None] = time.sleep,
        persist_state: bool = True,
        session: Session | None = None,
        prior_elapsed: float = 0.0,
    ) -> None:
        self.cassette = cassette
        self.cassette_path = cassette_path
        self.now = now
        self.read_key = read_key
        self.sleep = sleep
        # --only runs disable this so they can never clobber a saved
        # full-session state file.
        self.persist_state = persist_state
        self.session = session or Session()
        self.session.on_fix = self._save_state
        self._began = now() - prior_elapsed
        self._moved_on = False
        self._voice_prepared = False
        self.finale = False  # the last set of the workout was the last thing to happen

        # Playhead, on the first group: a phase may have none.
        self.phase_idx, self.group_idx = next(
            ((pi, gi) for pi, gi, _ in all_groups(cassette)), (0, 0),
        )
        self.round_idx = 0
        self.ex_idx = 0

        self.rep_set_durations: list[float] = []
        # Per-exercise rep-set durations, for the persisted pace medians
        # (timed holds already know their duration and are never tracked).
        self.set_durations_by_name: dict[str, list[float]] = {}

        # (phase_idx, group_idx) of every group whose rest period was cut
        # short by 'b' (or 'j'). Re-entering such a group mid-round restarts
        # its rest instead of dropping the user straight into the next set.
        # A set, not a single slot: jumping around can interrupt several
        # groups' rests and each one stays owed independently.
        self._pending_rest: set[tuple[int, int]] = set()
        # Every screen's ETA must charge the rests still owed here, but only
        # this player knows them — publish the live set the same way the
        # learned paces reach build_progress_bar (ui reads the module global).
        ui.pending_rests = self._pending_rest

        # How to re-enter the interrupted group when the jump menu is
        # cancelled: True = the via_back way (no transition screen, no intro
        # replay — set by rest/rep-set/completed screens), False = re-show
        # the setup screen (set by the fresh transition screen, where
        # nothing has started yet).
        self._jump_resume_via_back = True

    @property
    def _screen(self) -> dict:
        """The keyword arguments every screen takes."""
        return {
            "session": self.session, "now": self.now, "read_key": self.read_key,
            "sleep": self.sleep,
        }

    def elapsed(self) -> float:
        """Seconds since the session began, suspensions left out."""
        return self.now() - self._began

    # -- playhead queries ---------------------------------------------------

    def current_group(self) -> Group:
        return self.cassette.phases[self.phase_idx].groups[self.group_idx]

    def is_complete(self) -> bool:
        """True when every group in the cassette is done or skipped."""
        return workout_done(self.cassette)

    def _flat_pos(self) -> tuple[list[tuple[int, int, Group]], int]:
        groups = all_groups(self.cassette)
        for i, (pi, gi, _) in enumerate(groups):
            if (pi, gi) == (self.phase_idx, self.group_idx):
                return groups, i
        raise ValueError(f"playhead ({self.phase_idx},{self.group_idx}) not in cassette")

    # -- playhead moves -----------------------------------------------------

    def jump_to(self, phase_idx: int, group_idx: int) -> None:
        """Move the playhead to a group; resume at its first incomplete set."""
        self.phase_idx = phase_idx
        self.group_idx = group_idx
        self.round_idx = rounds_completed(self.current_group())
        self.ex_idx = 0

    def advance_set(self) -> None:
        """Advance past the current set slot; rolls into the next round after
        the last exercise of a round."""
        group = self.current_group()
        self.ex_idx += 1
        if self.ex_idx >= len(group.exercises):
            self.ex_idx = 0
            self.round_idx += 1

    def advance_group(self) -> bool:
        """Move to the next incomplete group in cassette order, skipping
        done/skipped ones (wrapping to earlier incomplete groups if needed).
        Returns False when nothing is left to play."""
        groups, pos = self._flat_pos()
        for pi, gi, group in groups[pos + 1:] + groups[:pos]:
            if not group_done(group):
                self.jump_to(pi, gi)
                return True
        return False

    def previous_group(self) -> bool:
        """Move the playhead back one group. Pure playhead move — no progress
        is cleared. Returns False when already at the first group."""
        groups, pos = self._flat_pos()
        if pos == 0:
            return False
        pi, gi, _ = groups[pos - 1]
        self.jump_to(pi, gi)
        return True

    # -- playback -----------------------------------------------------------

    def avg_rep_set(self) -> float:
        if self.rep_set_durations:
            return sum(self.rep_set_durations) / len(self.rep_set_durations)
        return 30.0

    def _learn_pace(self, name: str, secs: float) -> None:
        """Remember how long a set took, unless it was tapped through or left
        open: neither says anything about the next one."""
        if user_settings.sane_pace(secs) is None:
            return
        self.rep_set_durations.append(secs)
        self.set_durations_by_name.setdefault(name, []).append(secs)

    def session_paces(self) -> dict[str, int]:
        """Median observed rep-set seconds per exercise name this session —
        what update_paces persists at session end so the NEXT session's ETA
        is right from set one."""
        return {
            name: round(median(durs))
            for name, durs in self.set_durations_by_name.items()
        }

    # -- voice --------------------------------------------------------------

    def _say(self, line: str | None) -> None:
        """Speak an authored line: after the ones before it, or instead of them
        if the user has moved on since."""
        if line:
            speak(line, interrupt=self._moved_on)
            self._moved_on = False

    def _hush(self) -> None:
        """Drop lines about what the user has already left behind."""
        if self._moved_on:
            terminate_say()
            wind_down()
            self._moved_on = False

    def _wind_down(self) -> None:
        """A screen opens without a line of its own: what is being said ends
        there, but Rep does not go on about the screen before."""
        if self._moved_on:
            wind_down()

    def prepare_voice(self) -> None:
        """Have the lines of this session rendered ahead, once. Nothing is
        rendered while muted, so this is asked again at every group."""
        if not self._voice_prepared and audio_settings.effective() > 0:
            self._voice_prepared = True
            retry_voices()
            prerender(self._lines_to_come())

    def _lines_to_come(self) -> Iterator[str | None]:
        """What the voice is going to say, in order, as far as that is known."""
        yield self.cassette.voice_session_intro
        yield from (ctx.voice for ctx in self.cassette.context_exercises)
        for phase in self.cassette.phases:
            groups = [group for group in phase.groups if not group_done(group)]
            if groups:
                yield phase.voice_intro
            for group in groups:
                yield next_up_line(group)
                yield group.voice_intro
                if any(ex.timed for ex in group.exercises):
                    yield from (HOLD_READY, HOLD_GO, HOLD_OVER)
                yield from (cue.line for cues in group.voice_during_set for cue in cues)
                yield from group.voice_round_complete
                yield group.voice_group_complete
        yield self.cassette.voice_session_complete
        yield from OVERTIME_NAGS

    # -- playback -----------------------------------------------------------

    def open(self, live: Live) -> None:
        """The session's intro and its context notes."""
        self._say(self.cassette.voice_session_intro)
        for ctx in self.cassette.context_exercises:
            self._say(ctx.voice)
            self._wind_down()
            context_screen(
                live, self.cassette, ctx.name, ctx.note, self.avg_rep_set(), **self._screen,
            )
            self._moved_on = True

    def run(self, live: Live) -> None:
        """Play from the playhead until the cassette is complete."""
        if group_done(self.current_group()) and not self.advance_group():
            return

        via_back = False
        spoken_phase: int | None = None
        while True:
            self.prepare_voice()
            if not via_back and self.phase_idx != spoken_phase:
                self._say(self.cassette.phases[self.phase_idx].voice_intro)
            spoken_phase = self.phase_idx

            ev = self.play_group(live, via_back)
            via_back = False
            if ev is Event.BACK:
                if self.previous_group():
                    via_back = True
                continue
            if ev is Event.JUMP:
                via_back = self._apply_jump(live)
                continue
            if not self.advance_group():
                return

    def _apply_jump(self, live: Live) -> bool:
        """Show the jump menu and apply the selection.

        Returns True when the interrupted group should be re-entered the
        via_back way (menu cancelled from a mid-group screen: no transition
        replay, no re-spoken intro, completed sets stay guarded)."""
        target = jump_menu_screen(
            live, self.cassette, self.phase_idx, self.group_idx, self.avg_rep_set(),
            **self._screen,
        )
        if target is None:
            self._moved_on = False  # back where we were
            return self._jump_resume_via_back
        group = self.cassette.phases[target.phase_idx].groups[target.group_idx]
        if target.redo:
            # Reuses the REDO semantics: the one destructive action, already
            # 'y'-confirmed inside the menu. Only this group is cleared.
            clear_group_progress(group)
            self.jump_to(target.phase_idx, target.group_idx)
            return False
        if target.round_idx is not None:
            self.play_single_set(live, target)
            # One set only: do NOT continue the rest of that group — return
            # to the normal flow at the next incomplete group in cassette
            # order. When nothing else is incomplete this is a no-op and
            # run() resumes this same group at its first incomplete set.
            self.advance_group()
            return False
        # Group-level jump: never clears progress. A skipped group becomes
        # playable again, and play resumes at its first incomplete set
        # (jump_to's rounds_completed arithmetic).
        group.skipped = False
        self.jump_to(target.phase_idx, target.group_idx)
        return False

    def play_single_set(self, live: Live, target: JumpTarget) -> None:
        """Play exactly one exercise's set slot (a set-level jump).

        For a superset this is one exercise of the round, not the whole
        round — the spec-free way to do one side of a unilateral exercise.
        The result is recorded exactly like normal play; the caller then
        returns to the normal flow instead of continuing the group.
        SKIP/BACK/JUMP mid-set abandon the detour without recording anything
        (and without skip-flagging the group)."""
        self.phase_idx, self.group_idx = target.phase_idx, target.group_idx
        self.round_idx, self.ex_idx = target.round_idx, target.ex_idx
        group = self.current_group()
        if self._play_set(live).event is Event.DONE and group_done(group):
            # This set filled the group's last missing slot (the subsequent
            # play_group re-entry sees it complete and stays silent).
            self._say(group.voice_group_complete)

    def _play_set(self, live: Live) -> SetResult:
        """Perform the set under the playhead. DONE means it is recorded."""
        group = self.current_group()
        ex = group.exercises[self.ex_idx]
        if ex.timed:
            self._hush()  # the countdown to a hold waits until the voice is done
        self._wind_down()

        def recorded(reaction: str) -> None:
            # Only now that a set was actually performed does a detour revive
            # a skipped group: an abandoned one leaves the skip untouched.
            group.skipped = False
            self._recorded(group, reaction)

        result = play_set(
            live, self.cassette, self.phase_idx, self.group_idx, self.round_idx, self.ex_idx,
            self.avg_rep_set(), recorded=recorded, **self._screen,
        )
        # A full hold ends by itself, with a "Done" that should be heard.
        self._moved_on = not (ex.timed and result.reaction in ("set", "beat"))
        if result.event is Event.DONE and not ex.timed:
            self._learn_pace(ex.name, result.seconds)
        return result

    def _recorded(self, group: Group, reaction: str) -> None:
        """Save what was just recorded, and answer it with a reaction and one
        sound: that of the biggest thing it completed."""
        self._save_state()
        at = self.now()
        react(reaction, at)
        if not group_done(group):
            play_sound(sound_set_complete())
            return
        react("group", at)
        # An --only run has no finale: the rest of the workout was not played.
        self.finale = self.persist_state and self.is_complete()
        play_sound(sound_session_complete() if self.finale else sound_group_complete())

    def play_group(self, live: Live, via_back: bool = False) -> Event:
        """Play the group under the playhead from its first incomplete set.
        Returns DONE when the group finished or was skipped, BACK on 'b',
        JUMP on 'j' (the in-flight set is not recorded in either case)."""
        group = self.current_group()
        self.round_idx = rounds_completed(group)
        self.ex_idx = 0

        if not group.exercises:
            return Event.DONE

        if via_back:
            # Landing on a skipped group via back makes it playable again
            # (progress itself is never touched).
            group.skipped = False
        if self.round_idx >= group.rounds and not via_back:
            # Already complete on arrival: nothing to play, no fanfare.
            return Event.DONE
        self._hush()
        if self.round_idx >= group.rounds:
            # 'b' onto a finished group: offer an explicit redo — the one
            # deliberately destructive action (recommendations §3).
            ev = self._set_up(live, completed=True)
            if ev in (Event.BACK, Event.JUMP):
                self._jump_resume_via_back = True  # cancel re-shows this screen
                return ev
            if ev is not Event.REDO:
                return Event.DONE
            clear_group_progress(group)
            self.round_idx = 0
            self._say(group.voice_intro)
        elif self.round_idx == 0 and not via_back:
            ev = self._set_up(live)
            if ev in (Event.BACK, Event.JUMP):
                # Nothing has started yet: a cancelled menu should land back
                # on this setup screen, not mid-group.
                self._jump_resume_via_back = False
                return ev
            if ev is Event.SKIP:
                group.skipped = True
                self._save_state()
                return Event.DONE
            if ev is Event.DID_IT:
                self.session.record_group(
                    self.cassette, self.phase_idx, self.group_idx, at=self.now(),
                )
                self._recorded(group, "set")
                self._say(group.voice_group_complete)
                return Event.DONE
            self._say(group.voice_intro)
        # Note: the intro is only spoken at round 0 — re-entering a group
        # mid-round (e.g. after 'b' bounced off the first group) must not
        # repeat it.

        # If 'b' interrupted this group's rest period, restart the rest now
        # instead of dropping the user straight into the next set. A pending
        # rest that no longer applies (round 0 after a redo) is dropped. One
        # for a DIFFERENT group deliberately survives playing this one —
        # jumping away mid-rest and doing other work doesn't waive the rest
        # still owed before that group's next set.
        here = self.phase_idx, self.group_idx
        if here in self._pending_rest:
            self._pending_rest.discard(here)
            if 0 < self.round_idx < group.rounds:
                left = self._rest(live)
                if left is not None:
                    return left

        played_in_round = False
        while self.round_idx < group.rounds:
            r = self.round_idx
            if group.exercises[self.ex_idx].sets[r].actual_reps is None:
                played_in_round = True
                ev = self._play_set(live).event
                if ev is Event.SKIP:
                    return self._skip_group(group)
                if ev is not Event.DONE:
                    # The in-flight set simply isn't recorded.
                    self._jump_resume_via_back = True
                    return ev

            last_in_round = self.ex_idx == len(group.exercises) - 1
            self.advance_set()
            if not last_in_round:
                continue
            if played_in_round:
                # A round whose sets were all recorded earlier (set-level
                # jumps) is passed over silently: no announcement and no
                # second rest with no work in between.
                if r < len(group.voice_round_complete):
                    self._say(group.voice_round_complete[r])
                if not group_done(group):
                    left = self._rest(live)
                    if left is not None:
                        return left
            played_in_round = False

        self._say(group.voice_group_complete)
        return Event.DONE

    def _set_up(self, live: Live, *, completed: bool = False) -> Event:
        """The setup screen of the current group, or the one of a finished
        group. Every way out of it is a key."""
        ev = transition_screen(
            live, self.cassette, self.phase_idx, self.group_idx, self.current_group(),
            self.avg_rep_set(), completed=completed, **self._screen,
        )
        self._moved_on = True
        return ev

    def _rest(self, live: Live) -> Event | None:
        """Rest before the round under the playhead. None: go on. Otherwise
        the event that ends the group for now."""
        group = self.current_group()
        self._wind_down()
        ev = rest_timer(
            live, self.cassette, self.phase_idx, self.group_idx, group.rest,
            self.avg_rep_set(), **self._screen,
        )
        self._moved_on = True
        if ev is Event.SKIP:
            return self._skip_group(group)
        if ev in (Event.BACK, Event.JUMP):
            # Remember the interrupted rest so re-entering this group restarts
            # it rather than skipping straight to the next set (BACK and JUMP
            # alike).
            self._pending_rest.add((self.phase_idx, self.group_idx))
            self._jump_resume_via_back = True
            return ev
        return None

    def _skip_group(self, group: Group) -> Event:
        group.skipped = True
        say(f"Skipping {group.exercises[0].name}", interrupt=True)
        self._moved_on = False
        self._save_state()
        return Event.DONE

    def _save_state(self) -> None:
        """Keep the progress on disk. A full disk must not end a workout: the
        last word on that is the save when it is left.

        Once nothing is left to do, the time of that is kept with it. If the
        app does not get to save the workout itself, the next start does."""
        if not self.persist_state:
            return
        if not self.session.ended and self.is_complete():
            self.session.ended = time.time()
        position = {
            "phase_idx": self.phase_idx, "group_idx": self.group_idx,
            "round_idx": rounds_completed(self.current_group()),
        }
        try:
            save_state(
                self.cassette, position, self.cassette_path,
                session_elapsed=self.elapsed(), active_elapsed=self.session.active,
                timestamp=self.session.ended,
            )
        except OSError:
            pass


# ---------------------------------------------------------------------------
# Top-level playback
# ---------------------------------------------------------------------------

def _persist_paces(player: Player) -> None:
    """Persist the per-exercise paces learned by this player."""
    paces = player.session_paces()
    if paces:
        user_settings.update_paces(paces)


def _source_hash(cassette: Cassette) -> str | None:
    return content_hash(cassette._source) if cassette._source else None


def _recall(session: Session, cassette: Cassette) -> None:
    """Tell the screens what the history knows: how each lift went last time,
    and what Rep has earned."""
    records = read_records()
    names = {ex.name for _, _, group in all_groups(cassette) for ex in group.exercises}
    found = {
        name: last_performance(name, records=records, current_hash=_source_hash(cassette))
        for name in names
    }
    session.last = {name: last for name, last in found.items() if last is not None}
    session.profile = _profile(records)


def _profile(records: list[dict]) -> BuddyProfile:
    profile = training_profile(date.today(), records=records)
    return BuddyProfile(profile.sessions, profile.week_streak)


def _bar_growth(cassette: Cassette, before: int, after: int) -> tuple[str, str]:
    """("115", "120 lb") when this session made Rep's own bar heavier."""
    if after <= before or not user_settings.buddy_enabled:
        return "", ""
    loads = [
        ui.plain_load(ex.load) for _, _, group in all_groups(cassette) for ex in group.exercises
    ]
    unit = "kg" if any(load and load[1].lower().startswith("kg") for load in loads) else "lb"
    return bar_weight(before, unit).split()[0], bar_weight(after, unit)


def _poster(cassette: Cassette, wrapup: Wrapup) -> Poster | None:
    """What posts this workout, or None when posting is not set up."""
    config = load_config()
    if config is None:
        return None
    if not posts_by_itself(cassette):
        config = replace(config, auto_post=False)
    return Poster.for_config(
        config, wrapup.last.post_id, day=wrapup.last.finished[:10], note=wrapup.posted,
    )


def _save_wrapup(player: Player, wrapup: Wrapup) -> None:
    """The progress goes first: should the app be killed half way through, or
    the disk be full, the next start finishes this from it."""
    player._save_state()
    wrapup.save()
    if wrapup.saved:
        clear_state()


def _finish(live: Live, player: Player, wrapup: Wrapup) -> ui.PostStatus:
    """The finish screen. The workout is saved already; a correction made
    here saves it again."""
    cassette, session, now = player.cassette, player.session, player.now
    records = read_records()
    before, session.profile = session.profile, _profile(records)
    session.on_fix = lambda: _save_wrapup(player, wrapup)
    react("session", now())
    return finish_screen(
        live, cassette, seconds=wrapup.seconds, versus=wrapup.versus,
        bar=_bar_growth(cassette, before.sessions, session.profile.sessions),
        place=f"session {sum(not record.get('partial') for record in records)}",
        poster=_poster(cassette, wrapup),
        # "(skipped)" lines alone are not worth what is on the clipboard.
        auto_copy=anything_done(cassette) and user_settings.get_flag("auto_copy", True),
        **player._screen,
    )


def _interrupted(error: BaseException) -> Callable[[], str]:
    """A read_key for a screen that is to end at once, the way `error` ends it."""
    def read_key() -> str:
        raise error
    return read_key


def play_cassette(
    cassette: Cassette,
    cassette_path: str | None = None,
    *,
    now: Callable[[], float] = time.time,
    read_key: Callable[[], str] | None = None,
    sleep: Callable[[float], None] = time.sleep,
    prior_elapsed: float = 0.0,
    session: Session | None = None,
) -> None:
    """Play a cassette from start to finish (or from resume position).

    `prior_elapsed` is how long this session had been running before this
    invocation — cli.main passes it when re-entering after a Ctrl-Z suspend,
    and from the saved state's session_elapsed on a Ctrl-C resume — so the
    history record's duration covers the whole session, not just the final
    segment. `session` carries the rest over: the seconds of training so far,
    and on the way out whether the workout was finished and saved."""
    console = Console()
    session = session or Session()

    total, done = count_sets(cassette)
    if total > 0 and done >= total:
        # Finished earlier, but never saved: a saved one leaves no progress.
        console.print("[green]All exercises already complete![/green]")
        print_log(cassette)
        wrapup = save_finished(
            cassette, seconds=prior_elapsed, active=session.active, ended=session.ended,
            cassette_hash=_source_hash(cassette),
        )
        if wrapup.saved:
            clear_state()
        session.finished = True
        return

    _recall(session, cassette)
    player = Player(
        cassette, cassette_path, now=now, read_key=read_key, sleep=sleep,
        session=session, prior_elapsed=prior_elapsed,
    )

    with full_screen(console) as live:
        try:
            player.prepare_voice()
            if done == 0:
                player.open(live)
            player.run(live)
        except (KeyboardInterrupt, SystemExit) as error:
            if not player.is_complete():
                # The prose log entry is written by the CLI's handler; the
                # structured history record needs the player's clock and paces, so
                # it is appended here on the way out. partial=True: an aborted
                # session must never become last_session_for_title's comparison
                # baseline (and a later resumed completion appends the real record).
                append_record(build_record(
                    cassette, player.elapsed(), player.session_paces(), partial=True,
                    active_seconds=session.active, cassette_hash=_source_hash(cassette),
                ))
                raise
            # It came just after the last set: the workout is done, and the
            # finish screen knows what this means for the post.
            player.read_key = _interrupted(error)
        finally:
            _persist_paces(player)

        # Everything goes to disk before the finish screen opens: whatever
        # happens there, the workout is safe.
        ended = session.ended = session.ended or time.time()
        wrapup = Wrapup(
            cassette, seconds=player.elapsed(), active=session.active,
            paces=player.session_paces(), cassette_hash=_source_hash(cassette),
            now=lambda: datetime.fromtimestamp(ended),
        )
        _save_wrapup(player, wrapup)
        session.finished = True
        if anything_done(cassette) and not player.finale:
            terminate_say()  # "Skipping ...": the chime is about more than that
            play_sound(sound_session_complete())
        player._say(cassette.voice_session_complete)
        player._wind_down()
        status = _finish(live, player, wrapup)

    console.print("[bold green]Workout complete![/bold green]\n")
    print_log(cassette)
    console.print(ui.build_summary_table(wrapup.record, wrapup.previous))
    console.print()
    if not wrapup.saved:
        console.print(
            "[red]The workout could not be saved. The next start of coach tries again. "
            "To be safe, copy the lines above.[/red]"
        )
    if note := post_note(status, kept=anything_done(cassette)):
        console.print(Text(note))


def play_only_group(
    cassette: Cassette,
    phase_idx: int,
    group_idx: int,
    label: str,
    *,
    now: Callable[[], float] = time.time,
    read_key: Callable[[], str] | None = None,
    sleep: Callable[[float], None] = time.sleep,
) -> None:
    """Play a single group start-to-finish (--only), log a partial session.

    Design choices (recommendations §3):
    - State persistence is OFF (``persist_state=False``): an --only run must
      never clobber a saved full-session state — the state file is left
      byte-identical.
    - The jump menu is effectively absent: there is nowhere else to go, so
      'j' (like 'b') just bounces back into the group; mid-group re-entry
      resumes at the first incomplete set and an interrupted rest restarts
      via the pending-rest machinery.
    - Ctrl-C / Ctrl-Z end the run (nothing to resume without state); the
      partial log entry is still written.
    """
    console = Console()
    session = Session()
    _recall(session, cassette)
    player = Player(
        cassette, None, now=now, read_key=read_key, sleep=sleep,
        persist_state=False, session=session,
    )
    player.jump_to(phase_idx, group_idx)
    group = player.current_group()
    killed: SystemExit | None = None
    try:
        with full_screen(console) as live:
            player.prepare_voice()
            while not group_done(group):
                player.play_group(live)
    except (KeyboardInterrupt, WorkoutPaused):
        terminate_say()
        console.print("\n[yellow]Stopped.[/yellow]")
    except SystemExit as e:
        killed = e
    save_partial_log(cassette, phase_idx, group_idx, label)
    append_record(build_record(
        cassette, player.elapsed(), player.session_paces(),
        partial=True, matched_name=label, group_pos=(phase_idx, group_idx),
        active_seconds=session.active, cassette_hash=_source_hash(cassette),
    ))
    _persist_paces(player)
    if killed is not None:
        raise killed
    print("\n" + render_partial_log(cassette, phase_idx, group_idx) + "\n")
