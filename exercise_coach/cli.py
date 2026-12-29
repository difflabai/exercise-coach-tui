"""CLI entry point: argparse, choosing a workout, and the loops around playing one."""

import argparse
import contextlib
import copy
import io
import os
import queue
import signal
import sys
import threading
import time
from collections.abc import Iterator
from dataclasses import replace
from datetime import date
from pathlib import Path
from typing import NamedTuple

from rich.console import Console
from rich.text import Text

from . import settings as user_settings
from . import tts
from .audio import load_settings
from .audio import settings as audio_settings
from .buddy import BuddyProfile
from .cassette import (
    ask,
    cassette_content_hash,
    count_sets,
    parse_input,
    read_file,
    read_input,
    rounds_completed,
    workout_done,
)
from .events import Event
from .history import (
    completed_hashes,
    content_hash,
    read_records,
    record_active_duration,
    record_date,
    record_set_counts,
    training_profile,
)
from .inbox import (
    Candidate,
    Watcher,
    cassette_dirs,
    find_cassettes,
    pick_today,
    read_paste_or_enter,
    read_yes_or_paste,
)
from .jumpmenu import build_jump_rows, match_only
from .mattermost import (
    TIMEOUT,
    MattermostConfig,
    PostResult,
    being_sent,
    dated,
    flush_outbox,
    host_of,
    is_queued,
    is_waiting,
    load_config,
    outbox_file,
    post,
    queue_failed,
    queue_unsure,
    setup_interactive,
    take_unsure,
)
from .models import Cassette
from .player import play_cassette, play_only_group
from .screens import Session, full_screen
from .share import as_code_block, copy_to_clipboard
from .state import (
    apply_state,
    clear_state,
    load_state_data,
    migrate_legacy_files,
    print_log,
    render_log,
    save_log,
    save_state,
    saved_active_elapsed,
    saved_session_elapsed,
    set_aside_state,
    unsaved_files,
)
from .term import (
    WorkoutPaused,
    restore_terminal,
    swallow_enter,
    take_keys_from_terminal,
    tolerate_encoding,
)
from .tts import leave_last_line, terminate_say, voice_status, wind_down
from .ui import RecentSession, workout_title
from .watch import watch_screen
from .widgets import flat
from .wrapup import load_last, save_finished, save_last

STALE_HOURS = 4

AFTER_PASTE = 1.0       # seconds in which an Enter still belongs to the paste
NO_EXERCISES = "No exercises parsed. Check your input format."


class Workout(NamedTuple):
    cassette: Cassette
    path: str | None = None
    elapsed: float = 0.0  # seconds the session has been running
    active: float = 0.0   # ... of which training


# ---------------------------------------------------------------------------
# Resume logic
# ---------------------------------------------------------------------------

def _is_for(state: dict, cassette: Cassette, cassette_path: str | None) -> bool:
    """Does the saved progress belong to this workout? Compared by content, so
    it does not matter whether it was pasted, or downloaded again."""
    source = state.get("cassette_source", "")
    if source and cassette._source:
        return content_hash(source) == content_hash(cassette._source)
    saved_hash = state.get("cassette_hash", "")
    return not (cassette_path and saved_hash) or saved_hash == cassette_content_hash(cassette_path)


def _finished_workout(
    state: dict, cassette: Cassette | None = None, path: str | None = None,
) -> Cassette | None:
    """The workout the saved progress is about, if nothing of it is left to do.
    `cassette` is the one to go by when the state has no copy of its own."""
    saved = _saved_source(state)
    if saved is not None:
        workout, _ = parse_input(saved[0], user_settings.rest_default())
    elif cassette is not None and _is_for(state, cassette, path):
        workout = copy.deepcopy(cassette)
    else:
        return None
    if not count_sets(workout)[0]:
        return None
    apply_state(workout, state)
    return workout if workout_done(workout) else None


def _save_late(workout: Cassette, state: dict, *, sharing: bool = False) -> bool:
    """Save a finished workout of which only the progress was kept, and say
    so. False if that still does not work. `sharing`: --share shows it next."""
    wrapup = save_finished(
        workout, seconds=saved_session_elapsed(state), active=saved_active_elapsed(state),
        ended=state["timestamp"],
        cassette_hash=content_hash(workout._source) if workout._source else None,
    )
    name = f"{workout_title(workout)}, {wrapup.last.finished[:16].replace('T', ' ')}"
    console = Console(stderr=True)
    if not wrapup.saved:
        console.print(
            Text(f"A finished workout still cannot be saved: {name}. Copy it:", "red"),
            Text(render_log(workout)), sep="\n", soft_wrap=True,
        )
        return False
    console.print(Text(f"Saved a workout you had finished: {name}.", "green"), soft_wrap=True)
    if not sharing and load_last() == wrapup.last:
        console.print(
            Text("coach --share copies or posts it, until you finish the next one:", "green"),
            Text(wrapup.last.text), sep="\n", soft_wrap=True,
        )
    return True


def _save_finished(
    state: dict | None, cassette: Cassette | None = None, path: str | None = None, *,
    sharing: bool = False,
) -> bool:
    """Progress is kept until its workout is saved. If all of it is done, the
    disk was full then, or the app was killed right after the last set: save
    the workout now. True if there was one."""
    workout = _finished_workout(state, cassette, path) if state else None
    if workout is None:
        return False
    if _save_late(workout, state, sharing=sharing):
        clear_state()
    else:
        set_aside_state()
    return True


def _unsaved() -> Iterator[tuple[Path, dict, Cassette]]:
    """The finished workouts that could not even be saved late."""
    for file in unsaved_files():
        state = load_state_data(file)
        workout = _finished_workout(state) if state else None
        if workout is not None:
            yield file, state, workout


def _save_unsaved(*, sharing: bool = False) -> None:
    """The next try for those."""
    for file, state, workout in _unsaved():
        if _save_late(workout, state, sharing=sharing):
            with contextlib.suppress(OSError):
                file.unlink()


def try_resume(
    cassette: Cassette, cassette_path: str | None, auto: bool = False,
) -> dict | str | None:
    """Check for saved state and optionally resume. Returns the resume position,
    None to start afresh, or the text of a workout that was pasted in place of
    an answer. The progress is kept then."""
    console = Console(stderr=True)
    state = load_state_data()
    if state is None or _save_finished(state, cassette, cassette_path):
        return None

    ts = state.get("timestamp", 0)
    age_hours = (time.time() - ts) / 3600

    if not _is_for(state, cassette, cassette_path):
        console.print("[yellow]Saved state doesn't match this cassette, starting fresh.[/yellow]")
        clear_state()
        return None

    # Check progress
    groups_state = state.get("groups_state", [])
    total_done = sum(
        sum(1 for ex_sets in gs.get("sets", []) for s in ex_sets if s.get("actual_reps") is not None)
        for gs in groups_state
    )
    total_sets, _ = count_sets(cassette)

    # Nothing in it is worth a question: left on the first screen, or empty.
    if total_done >= total_sets or not (total_done or any(gs["skipped"] for gs in groups_state)):
        clear_state()
        return None

    if age_hours > STALE_HOURS:
        console.print(f"[yellow]Found saved state from {age_hours:.1f} hours ago.[/yellow]")

    console.print(f"[cyan]Saved progress found: {total_done}/{total_sets} sets complete.[/cyan]")

    if auto:
        console.print("[green]Resuming...[/green]")
        return apply_state(cassette, state)

    def ask_whether() -> None:
        console.print("[cyan]Resume? (Y/n):[/cyan] ", end="")

    ask_whether()
    answer = ask(lambda: read_yes_or_paste(ask_whether))
    if answer is True:
        console.print("[green]Resuming...[/green]")
        return apply_state(cassette, state)
    if answer is False:
        clear_state()
        return None
    return answer


def _yes(*, default: bool) -> bool:
    """The answer to a question that has been printed. No input is a no."""
    try:
        answer = ask(input).strip().lower()
    except EOFError:
        return False
    return answer in ("y", "yes") or (not answer and default)


def _saved_source(state: dict) -> tuple[str, str | None] | None:
    """(text, path) of the workout the saved progress is about. Its file only
    counts while it still holds that workout; the state has a copy."""
    path, source = state.get("cassette_path", ""), state.get("cassette_source", "")
    if path and Path(path).exists():
        with contextlib.suppress(OSError, ValueError):
            text = Path(path).read_text()
            if not source or content_hash(text) == content_hash(source):
                return text, path
    return (source, None) if source else None


def _resumed(cassette: Cassette, path: str | None, state: dict | None) -> Workout:
    return Workout(cassette, path, saved_session_elapsed(state), saved_active_elapsed(state))


def _ask_to_resume(
    cassette: Cassette, path: str | None, args: argparse.Namespace,
) -> Workout | None:
    """The workout with its saved progress, or None if there is none or it is
    not wanted. One pasted in place of the answer is played instead."""
    # Read the state before try_resume: a declined prompt clears the file.
    state = load_state_data()
    answer = try_resume(cassette, path)
    if isinstance(answer, str):
        pasted = _parse_or_exit(answer, args)
        _settle_paste(pasted)
        return _ask_to_resume(pasted, None, args) or Workout(pasted)
    return None if answer is None else _resumed(cassette, path, state)


def _offer_resume(args: argparse.Namespace) -> Workout | None:
    """The workout that was left unfinished, if there is one and it is wanted."""
    state = load_state_data()
    saved = _saved_source(state) if state else None
    if saved is None:
        return None
    text, path = saved
    cassette, _ = parse_input(text, _rest(args))
    return _ask_to_resume(cassette, path, args)


def _resume(args: argparse.Namespace) -> Workout:
    """--resume: no questions."""
    state = load_state_data()
    if state is None:
        print("No saved state to resume.", file=sys.stderr)
        sys.exit(1)
    saved = (read_file(args.file), args.file) if args.file else _saved_source(state)
    if saved is None:
        print("No saved cassette to resume from.", file=sys.stderr)
        sys.exit(1)
    text, path = saved
    cassette, _ = parse_input(text, _rest(args))
    # Go through try_resume so --resume gets the same safety checks as the
    # interactive prompt: another workout's progress and already-complete
    # states clear the stale state and start fresh instead of stamping one
    # cassette's progress onto another or re-logging forever.
    if try_resume(cassette, path, auto=True) is None:
        print("Nothing to resume; starting fresh.", file=sys.stderr)
        return Workout(cassette, path)
    return _resumed(cassette, path, state)


# ---------------------------------------------------------------------------
# Choosing a workout
# ---------------------------------------------------------------------------

def _rest(args: argparse.Namespace) -> int:
    """When neither --rest nor a JSON cassette provides a rest, the persisted
    rest_default (75 unless config.toml says otherwise) applies. Text input
    always uses it."""
    return args.rest if args.rest is not None else user_settings.rest_default()


def _parse(text: str, args: argparse.Namespace) -> Cassette | None:
    """The workout in `text`, or None if there is none. --rest overrides a
    JSON cassette only when it was explicitly passed (including --rest 75)."""
    rest = _rest(args)
    cassette, is_json = parse_input(text, rest)
    if not any(phase.groups for phase in cassette.phases):
        return None
    if not is_json or args.rest is not None:
        for phase in cassette.phases:
            for group in phase.groups:
                group.rest = rest
    return cassette


def _parse_or_exit(text: str, args: argparse.Namespace) -> Cassette:
    cassette = _parse(text, args)
    if cassette is None:
        print(NO_EXERCISES, file=sys.stderr)
        sys.exit(1)
    return cassette


def _short_path(path: Path) -> str:
    """The path as people write it, with ~ for the home directory."""
    try:
        return flat(f"~/{path.relative_to(Path.home())}")
    except ValueError:
        return flat(path)


def _ask_for_workout() -> tuple[str, str | None]:
    """(text, path). Today's workout is there for an Enter if it has been
    downloaded and not been done; pasting works either way."""
    today = pick_today(find_cassettes(done_hashes=completed_hashes()), date.today())
    if today is None:
        return read_input(None), None
    _show_offer(today)
    text = ask(read_paste_or_enter)
    if text is None:
        return read_file(str(today.path)), str(today.path)
    return text, None


def _show_offer(today: Candidate) -> None:
    console = Console(stderr=True)
    console.print(Text(f"Today's workout: {today.title}", "bold cyan"))
    console.print(Text(f"  {_short_path(today.path)}", "cyan"), soft_wrap=True)
    console.print(
        "[bold cyan]Press Enter to start it, or paste another one "
        "and end with an empty line:[/bold cyan]"
    )


def _choose(args: argparse.Namespace) -> Workout:
    if not args.file:
        resumed = _offer_resume(args)
        if resumed is not None:
            return resumed
    text, path = (read_file(args.file), args.file) if args.file else _ask_for_workout()
    cassette = _parse_or_exit(text, args)
    if path is None:
        _settle_paste(cassette)
    return _ask_to_resume(cassette, path, args) or Workout(cassette, path)


def _settle_paste(cassette: Cassette) -> None:
    """A pasted cassette is complete at its last brace. The Enter that used to
    end it may still come, out of habit, and must not skip the first screen."""
    total, _ = count_sets(cassette)
    Console(stderr=True).print(Text(f"Got it: {workout_title(cassette)}, {total} sets.", "green"))
    ask(lambda: swallow_enter(AFTER_PASTE))


# ---------------------------------------------------------------------------
# Playing one workout
# ---------------------------------------------------------------------------

def _first_open_position(cassette: Cassette) -> dict:
    for pi, phase in enumerate(cassette.phases):
        for gi, group in enumerate(phase.groups):
            done = rounds_completed(group)
            if done < group.rounds and not group.skipped:
                return {"phase_idx": pi, "group_idx": gi, "round_idx": done}
    return {"phase_idx": 0, "group_idx": 0, "round_idx": 0}


def _suspend(message: str) -> None:
    """Hand the terminal back to the shell until 'fg'."""
    print(message)
    signal.signal(signal.SIGTSTP, signal.SIG_DFL)
    os.kill(os.getpid(), signal.SIGTSTP)
    # --- execution resumes here after fg ---


def _train(workout: Workout) -> bool:
    """Play a workout to its end, through any number of suspensions. False if
    Ctrl-C ended it: whoever pressed that wants out."""
    cassette, path, elapsed, active = workout
    session = Session(active=active)

    def save() -> str:
        """Keep the progress for later. Returns what to tell the user."""
        try:
            save_state(
                cassette, _first_open_position(cassette), path,
                session_elapsed=elapsed, active_elapsed=session.active,
                timestamp=session.ended,
            )
        except OSError as e:
            return f"Progress could NOT be saved: {e.strerror}."
        return "Progress saved."

    def log_progress() -> None:
        if not session.ended:  # else the next start logs the finished workout
            with contextlib.suppress(OSError):
                save_log(cassette)

    take_keys_from_terminal()
    segment_start = time.time()
    while True:
        try:
            play_cassette(cassette, path, prior_elapsed=elapsed, session=session)
            return not session.quit
        except WorkoutPaused:
            if session.finished:  # there is nothing to come back to
                return True
            elapsed += time.time() - segment_start
            restore_terminal()
            saved = save()
            terminate_say()
            _suspend(f"\n\nWorkout paused. {saved} Type 'fg' to resume.\n")
            print("Resuming workout...\n")
            # Suspended time is not workout time: re-clock the segment so
            # only the time in the app accumulates into elapsed.
            segment_start = time.time()
        except KeyboardInterrupt:
            restore_terminal()
            terminate_say()
            if session.finished:  # it came after everything was saved
                return False
            elapsed += time.time() - segment_start
            print(f"\n\nWorkout stopped. {save()}\n")
            print_log(cassette)
            log_progress()
            return False
        except SystemExit:
            # Killed, or the terminal is gone: nobody is there to read.
            terminate_say()
            if not session.finished:
                elapsed += time.time() - segment_start
                save()
                log_progress()
            raise


def _play_only(args: argparse.Namespace) -> None:
    """--only: play one group, log it as a partial session, exit. This path
    never calls try_resume and the player runs with state persistence off, so
    a saved full-session state stays untouched."""
    cassette = _parse_or_exit(read_input(args.file), args)
    if not args.file:
        _settle_paste(cassette)
    rows = build_jump_rows(cassette, -1, -1)
    matches = match_only(rows, args.only)
    if len(matches) != 1:
        kind = "No group matches" if not matches else "Multiple groups match"
        print(f"{kind} --only {args.only!r}. Groups:", file=sys.stderr)
        for i, row in enumerate(rows, 1):
            print(f"  {i}. {row.label}", file=sys.stderr)
        sys.exit(2)
    take_keys_from_terminal()
    row = matches[0]
    play_only_group(cassette, row.phase_idx, row.group_idx, row.label)


# ---------------------------------------------------------------------------
# Watch mode
# ---------------------------------------------------------------------------

def _recent(records: list[dict]) -> list[RecentSession]:
    """The last few finished sessions, newest first."""
    sessions = []
    for record in reversed(records):
        done, _, failed = record_set_counts(record)
        if record.get("partial") or not done + failed:
            continue
        sessions.append(RecentSession(
            record_date(record), str(record.get("title", "Workout")), done + failed,
            record_active_duration(record),
        ))
        if len(sessions) == 4:
            break
    return sessions


def _watched_dirs(args: argparse.Namespace) -> list[Path]:
    if args.watch:
        folder = Path(args.watch).expanduser()
        if not folder.is_dir():
            sys.exit(f"--watch needs a folder, and {args.watch} is not one.")
        return [folder]
    dirs = cassette_dirs()
    if not dirs:
        sys.exit("cassette_dirs is empty in config.toml. Name a folder: coach --watch DIR")
    return dirs


def _watch(args: argparse.Namespace, late_posts: "LatePosts") -> None:
    """Wait for a workout, play it, and wait for the next one."""
    dirs = _watched_dirs(args)
    resumed = _offer_resume(args)
    if resumed is not None and not _train(resumed):
        return
    take_keys_from_terminal()

    def load(path: Path) -> Cassette | None:
        # The loader's warnings would land in the middle of the screen.
        with contextlib.suppress(OSError, ValueError), contextlib.redirect_stderr(io.StringIO()):
            return _parse(path.read_text(), args)
        return None

    done = completed_hashes()
    watcher = Watcher(dirs, done_hashes=done)
    shown = next((d for d in dirs if d.is_dir()), dirs[0])
    notice = ""
    while True:
        late_posts.send()
        wind_down()  # the finish screen is gone, and so is what was said there
        if not notice and (any(_unsaved()) or _finished_workout(load_state_data() or {})):
            notice = "! a workout is not saved yet"
        records = read_records()
        profile = training_profile(date.today(), records=records)
        try:
            with full_screen() as live:
                arrival = watch_screen(
                    live, watcher, load, recent=_recent(records), watching=_short_path(shown),
                    posts_to=_posts_to(load_config()), notice=notice,
                    profile=BuddyProfile(profile.sessions, profile.week_streak),
                )
        except KeyboardInterrupt:
            return
        except WorkoutPaused:
            _suspend("\nNot watching for now. Type 'fg' to go on.\n")
            continue
        notice = ""
        if arrival.event is Event.QUIT:
            return
        if arrival.event is Event.PASTE:
            cassette, path = _parse(arrival.text or read_input(None), args), None
            if cassette is None:
                notice = "! no workout in that paste"
                continue
            _settle_paste(cassette)
        else:
            cassette, path = arrival.cassette, str(arrival.candidate.path)
        _save_unsaved()
        _save_finished(load_state_data())
        if not _train(Workout(cassette, path)):
            return
        late_posts.report()
        done |= completed_hashes()  # the watcher looks at this very set


# ---------------------------------------------------------------------------
# Posting outside the finish screen
# ---------------------------------------------------------------------------

NOT_SET_UP = "Posting is not set up. Run: coach --setup-mattermost"


def _posts_to(config: MattermostConfig | None) -> str:
    """Where a finished workout goes by itself, "" if it does not."""
    if config is None or not config.auto_post:
        return ""
    host = host_of(config.url)
    return f"#{config.channel} on {host}" if host else f"#{config.channel}"


def _workouts(count: int) -> str:
    return f"{count} workout" if count == 1 else f"{count} workouts"


class LateResult(NamedTuple):
    channel: str
    sent: int
    left: int

    def report(self) -> list[str]:
        """Say what came of it. Returns the workouts that may or may not have
        been posted. Those stay in the outbox until they have been printed."""
        if self.sent:
            print(f"Posted {_workouts(self.sent)} from earlier to {self.channel}.")
        if self.left:
            print(f"{_workouts(self.left)} could not be posted yet. coach --sync tries again.")
        texts = take_unsure(show=self._show_unsure)
        # The last workout may have been one of them: --share must know.
        last = load_last()
        if last and last.post == "failed" and not is_queued(last.post_id):
            unsure = any(last.text in text for text in texts)
            save_last(replace(last, post="unsure" if unsure else "posted"))
        return texts

    def _show_unsure(self, texts: list[str]) -> None:
        for text in texts:
            print(f"Look in {self.channel} whether this workout is there. "
                  f"If it is not, post it by hand:\n{text}", flush=True)


def _send_late_posts(config: MattermostConfig) -> LateResult:
    return LateResult(f"#{config.channel}", *flush_outbox(config))


class LatePosts:
    """Sends the workouts that could not be posted earlier, while the user
    trains."""

    def __init__(self) -> None:
        self._results: queue.SimpleQueue[LateResult] = queue.SimpleQueue()
        self._thread: threading.Thread | None = None

    def send(self) -> None:
        config = load_config()
        if config is None or not outbox_file().exists():
            return
        if self._thread is None or not self._thread.is_alive():
            self._thread = threading.Thread(
                target=lambda: self._results.put(_send_late_posts(config)),
                name="late-posts", daemon=True,
            )
            self._thread.start()

    def report(self, wait: float = 0.0) -> None:
        """Say what came of it. Leaving while a post is under way would make
        its fate unknown, so the exit waits a little, or until Ctrl-C."""
        if wait and self._thread is not None and self._thread.is_alive():
            with contextlib.suppress(KeyboardInterrupt):
                with contextlib.suppress(OSError):  # the terminal may be gone
                    print("Still posting an earlier workout...", flush=True)
                self._thread.join(wait)
        with contextlib.suppress(OSError):
            while not self._results.empty():
                self._results.get().report()


def _mention_unclear_post(*, training: bool = False) -> None:
    """The app was killed while it posted the last workout. Say so, once.
    `training`: another workout is about to take its place, and --share knows
    only the last one. So its text is shown once more after that."""
    last = load_last()
    if last is None or last.post != "sending":
        return
    config = load_config()
    channel = f"#{config.channel}" if config else "the channel"
    print(
        f"{last.title} of {last.finished[:10]} may or may not have been posted. "
        f"Look in {channel}. If it is not there, coach --share posts it.",
        file=sys.stderr,
    )
    if training:
        queue_unsure(as_code_block(last.text), last.post_id, last.finished[:10])
    save_last(replace(last, post="unsure"))


def _sync() -> int:
    """--sync: send what is waiting, now."""
    config = load_config()
    if config is None:
        print(NOT_SET_UP, file=sys.stderr)
        return 1
    _mention_unclear_post()
    try:
        result = _send_late_posts(config)
    except KeyboardInterrupt:
        print("\nStopped. If a workout was on its way, the next coach --sync says which.")
        return 130
    if result.report() or result.left:
        return 1
    if being_sent():
        print("A workout is being posted right now, by another coach.")
    elif not result.sent:
        print("Nothing is waiting to be posted.")
    return 0


def _share() -> int:
    """--share: the last finished workout again, copied and if wanted posted."""
    _save_unsaved(sharing=True)
    _save_finished(load_state_data(), sharing=True)
    last = load_last()
    if last is None:
        print("There is no finished workout to share yet.", file=sys.stderr)
        return 1
    print(f"{last.title}, {last.finished[:16].replace('T', ' ')}\n\n{last.text}\n")
    text = as_code_block(last.text)
    print("Copied." if copy_to_clipboard(text) else "Could not copy it. Select the lines above.")
    config = load_config()
    if config is None:
        return 0
    channel = f"#{config.channel}"
    before = last.post
    # "sending" was cut off before it could learn more. One that failed waits
    # in the queue; if it does not, it went out or is on its way.
    if before == "sending" or before == "failed" and not is_waiting(last.post_id):
        before = "unsure"
    if before == "posted":
        print(f"It is in {channel} already.")
    elif before == "unsure":
        print(f"It may be in {channel} already. Look there first.")
    elif before == "changed":
        print(f"{channel} has it as it was before your correction.")
    again = before in ("posted", "unsure")
    print(f"Post it to {channel}{' again? (y/N)' if again else '? (Y/n)'} ", end="", flush=True)
    if not _yes(default=not again):
        return 0
    day = last.finished[:10]
    save_last(replace(last, post="sending"))  # until it is known, whatever happens
    try:
        result = post(config, dated(text, day), post_id=last.post_id)
    except KeyboardInterrupt:
        result = PostResult(False, f"Stopped. Look in {channel}", ambiguous=True)
    if result.ok:
        save_last(replace(last, post="posted"))
        print(f"Posted to {channel}.")
        return 0
    if result.ambiguous:
        save_last(replace(last, post="unsure"))
        print(f"Maybe posted: {result.error}.")
        return 1
    kept = queue_failed(text, last.post_id, day)
    save_last(replace(last, post="failed" if kept else "lost"))
    print(f"Not posted: {result.error}." + (" It is saved for coach --sync." if kept else ""))
    return 1


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def _parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Workout Coach TUI")
    parser.add_argument("file", nargs="?", help="Workout file (.json cassette or .txt)")
    parser.add_argument(
        "--watch", nargs="?", const="", default=None, metavar="DIR",
        help="Wait for a workout to be downloaded (to ~/Downloads, or to DIR), offer it, and "
             "go back to waiting when it is done",
    )
    parser.add_argument(
        "--rest", type=int, default=None, metavar="N",
        help="Rest seconds. Text input defaults to 75; JSON cassettes keep their own "
             "rest unless this flag is passed explicitly (even --rest 75 overrides).",
    )
    parser.add_argument(
        "--volume", type=int, default=None, metavar="N",
        help="Master volume 0-100 for this run (overrides the persisted setting)",
    )
    parser.add_argument("--mute", action="store_true", help="Start muted (captions still show)")
    parser.add_argument(
        "--no-buddy", dest="buddy", action="store_false",
        help="Turn off Rep, the buddy coach panel. Persists for future runs — the buddy "
             "has no runtime key, so unlike --volume/--mute this flag saves the choice.",
    )
    parser.add_argument(
        "--buddy", dest="buddy", action="store_true",
        help="Turn the buddy coach panel back on (persisted, like --no-buddy)",
    )
    parser.set_defaults(buddy=None)
    parser.add_argument(
        "--quiet", action="store_true",
        help="Day mode: --mute --no-buddy in one flag, for this run only. Unlike "
             "--no-buddy, nothing is persisted.",
    )
    parser.add_argument(
        "--only", metavar="NAME|N", default=None,
        help="Play a single group and exit: case-insensitive exercise-name substring, or "
             "1-based jump-menu row number. Logs a partial session; never touches (or "
             "resumes) a saved full-session state.",
    )
    parser.add_argument("--resume", action="store_true", help="Resume last workout without prompting")
    parser.add_argument("--reset", "--restart", action="store_true", help="Discard saved state and exit")
    parser.add_argument("--log", action="store_true", help="Print current saved log and exit")
    parser.add_argument(
        "--share", action="store_true",
        help="Copy the last finished workout again, and offer to post it",
    )
    parser.add_argument(
        "--sync", action="store_true", help="Post the workouts that are waiting to be posted",
    )
    parser.add_argument(
        "--setup-mattermost", action="store_true",
        help="Choose the Mattermost channel that finished workouts are posted to",
    )
    args = parser.parse_args()
    if args.watch is not None and args.file:
        parser.error("--watch waits for workouts, so it takes no file")
    return args


def _apply_settings(args: argparse.Namespace) -> None:
    # Volume: persisted setting first, CLI flags override (for this run only —
    # they are not persisted; runtime key changes are).
    load_settings()
    user_settings.load_buddy_enabled()
    user_settings.load_paces()  # learned per-exercise pace, for ETAs
    voice = user_settings.preferred_voice()
    if voice:
        tts.PIPER_PREFERRED_VOICE = voice
    if args.volume is not None:
        audio_settings.set_volume(args.volume / 100)
    if args.mute:
        audio_settings.muted = True
    if args.buddy is not None:
        user_settings.set_buddy_enabled(args.buddy)  # persists (no runtime buddy key)
    if args.quiet:
        # Day mode: mute + hide the buddy for THIS run only. Unlike --no-buddy
        # (which persists by design), nothing is written to config.toml — both
        # changes are in-memory, applied last so --quiet wins for the run.
        audio_settings.muted = True
        user_settings.buddy_enabled = False


def _print_saved_log(args: argparse.Namespace) -> None:
    state = load_state_data()
    if not state:
        print("No saved state.")
        return
    saved = (read_file(args.file), args.file) if args.file else _saved_source(state)
    if saved is None:
        print("No saved cassette for log.", file=sys.stderr)
        sys.exit(1)
    cassette, _ = parse_input(saved[0], _rest(args))
    apply_state(cassette, state)
    print(render_log(cassette))


def _tell_about_voice(told: str = "") -> str:
    """One line if the voice is not the one it should be, unless `told`."""
    message = voice_status().message if audio_settings.effective() > 0 else ""
    if message and message != told:
        print(f"Voice: {message}", file=sys.stderr)
    return message or told


def _leave_last_line() -> None:
    """The last line plays on after the app is gone; the shell need not wait."""
    try:
        leave_last_line()
    except KeyboardInterrupt:
        terminate_say()


def main() -> None:
    args = _parse_args()
    tolerate_encoding()
    migrate_legacy_files()
    user_settings.migrate_legacy_settings()  # settings.json -> config.toml, once
    _apply_settings(args)

    if args.setup_mattermost:
        sys.exit(setup_interactive())
    if args.sync:
        sys.exit(_sync())
    if args.share:
        sys.exit(_share())
    if args.reset:
        clear_state()
        print("State cleared.")
        return
    if args.log:
        _print_saved_log(args)
        return

    told = _tell_about_voice()
    _mention_unclear_post(training=args.only is None)
    if args.only is not None:
        _play_only(args)
    else:
        late_posts = LatePosts()
        _save_unsaved()
        try:
            if args.watch is not None:
                _watch(args, late_posts)
            else:
                workout = _resume(args) if args.resume else _choose(args)
                late_posts.send()
                _train(workout)
        finally:
            late_posts.report(wait=TIMEOUT)
    _tell_about_voice(told)
    _leave_last_line()
