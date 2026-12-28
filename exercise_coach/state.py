"""State persistence and log output."""

import hashlib
import json
import math
import os
import shutil
import sys
import time
from datetime import datetime
from pathlib import Path

from .cassette import all_groups, cassette_content_hash, rounds_completed
from .history import MAX_WALL_SECONDS
from .models import Cassette, ExerciseData, Group, Reps, SetData
from .settings import atomic_write_bytes, atomic_write_text


def _data_dir() -> Path:
    """XDG data dir for state/log files ($XDG_DATA_HOME or ~/.local/share)."""
    base = os.environ.get("XDG_DATA_HOME")
    root = Path(base) if base else Path.home() / ".local" / "share"
    return root / "exercise-coach"


DATA_DIR = _data_dir()
STATE_FILE = DATA_DIR / ".workout_state.json"
LOG_FILE = DATA_DIR / "workout_log.txt"

# Where state/log files used to live: next to coach.py (the repo root).
_LEGACY_DIR = Path(__file__).resolve().parent.parent


def migrate_legacy_files() -> None:
    """One-time migration: move state/log from the old repo-root location.

    Only moves a file when it exists in the old spot and the new one doesn't.
    Best-effort: a failed move (permissions, read-only dir, ...) must never
    brick the CLI — warn and carry on with the legacy file left in place.
    """
    for new_path in (STATE_FILE, LOG_FILE):
        old_path = _LEGACY_DIR / new_path.name
        try:
            if old_path.exists() and not new_path.exists():
                DATA_DIR.mkdir(parents=True, exist_ok=True)
                shutil.move(str(old_path), str(new_path))  # works across filesystems
        except OSError as e:
            print(
                f"Warning: could not migrate {old_path.name} to {new_path}: {e}",
                file=sys.stderr,
            )


# ---------------------------------------------------------------------------
# State persistence
# ---------------------------------------------------------------------------

def _played_source(cassette: Cassette, cassette_path: str | None) -> tuple[str, str, str]:
    """(path, file hash, source text) to store for a later resume.

    The file is only referenced while it still holds the workout being
    played. Once it is deleted, or replaced by a newer download of the same
    name, resuming from it would put this progress on another workout."""
    played = cassette._source
    if not cassette_path:
        return "", "", played
    try:
        text = Path(cassette_path).read_text()
        if played in ("", text):
            path = str(Path(cassette_path).resolve())
            return path, cassette_content_hash(cassette_path), text
    except (OSError, ValueError):
        pass
    played_bytes = played.encode("utf-8", "surrogatepass")
    return "", hashlib.sha256(played_bytes).hexdigest() if played else "", played


def save_state(
    cassette: Cassette,
    position: dict,
    cassette_path: str | None = None,
    *,
    session_elapsed: float = 0.0,
    active_elapsed: float | None = None,
    timestamp: float | None = None,
) -> None:
    """Save current playback state.

    `session_elapsed` is how long the session has been running, suspensions
    left out, and `active_elapsed` how much of that was training. A resumed
    session starts from both, so that its history record covers the whole
    workout and not just the final segment. `timestamp` is now by default."""
    groups_state = []
    for pi, phase in enumerate(cassette.phases):
        for gi, group in enumerate(phase.groups):
            sets_data = []
            for ex in group.exercises:
                ex_sets = []
                for s in ex.sets:
                    ex_sets.append({
                        "actual_reps": s.actual_reps,
                        "failure": s.failure,
                    })
                sets_data.append(ex_sets)
            groups_state.append({
                "phase_idx": pi,
                "group_idx": gi,
                "skipped": group.skipped,
                "rounds_completed": rounds_completed(group),
                "sets": sets_data,
            })

    stored_path, file_hash, source = _played_source(cassette, cassette_path)
    data = {
        "timestamp": timestamp or time.time(),
        "cassette_hash": file_hash,
        "cassette_path": stored_path,
        "cassette_source": source,
        "position": position,
        "groups_state": groups_state,
        "session_elapsed": round(session_elapsed, 1),
    }
    if active_elapsed is not None:
        data["active_elapsed"] = round(active_elapsed, 1)
    atomic_write_text(STATE_FILE, json.dumps(data, indent=2))


def _typed(value, kind, default):
    return value if isinstance(value, kind) else default


def _number(value, default):
    """A finite JSON number, else `default` (bool is an int subclass)."""
    if isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value):
        return value
    return default


def _clean_set(raw) -> dict:
    raw = _typed(raw, dict, {})
    actual = raw.get("actual_reps")
    if isinstance(actual, str) and actual and raw.get("failure") is False:
        actual = Reps(actual)  # older versions copied a target such as "8-10" or "AMRAP"
    actual = _number(actual, None)
    return {
        "actual_reps": None if actual is None else max(0, int(actual)),
        "failure": raw.get("failure") is True,
    }


def _clean_state(data: dict) -> dict:
    """The state with every malformed part replaced by its empty value, so a
    damaged file costs only the damaged part. Unknown keys are kept."""
    groups = [
        {
            **gs,
            "skipped": gs.get("skipped") is True,
            "sets": [
                [_clean_set(s) for s in _typed(ex_sets, list, [])]
                for ex_sets in _typed(gs.get("sets"), list, [])
            ],
        }
        for gs in _typed(data.get("groups_state"), list, [])
        if isinstance(gs, dict) and "phase_idx" in gs and "group_idx" in gs
    ]
    cleaned = {**data, "groups_state": groups, "timestamp": _number(data.get("timestamp"), 0)}
    for key in ("cassette_hash", "cassette_path", "cassette_source"):
        cleaned[key] = _typed(data.get(key), str, "")
    if not isinstance(data.get("position"), dict):
        cleaned.pop("position", None)  # apply_state supplies the default
    return cleaned


def load_state_data(path: Path | None = None) -> dict | None:
    """The saved state, or None when there is none or it is not readable.
    `path` is one of unsaved_files() instead of the current one."""
    try:
        data = json.loads((path or STATE_FILE).read_text())
    except (OSError, ValueError, RecursionError):
        return None
    return _clean_state(data) if isinstance(data, dict) else None


def apply_state(cassette: Cassette, state: dict) -> dict:
    """Apply saved state to a cassette. Returns the resume position."""
    groups_state = state.get("groups_state", [])
    flat_groups = all_groups(cassette)

    for gs in groups_state:
        pi, gi = gs["phase_idx"], gs["group_idx"]
        # Find matching group
        for fpi, fgi, group in flat_groups:
            if fpi == pi and fgi == gi:
                group.skipped = gs.get("skipped", False)
                sets_data = gs.get("sets", [])
                for ei, ex in enumerate(group.exercises):
                    if ei < len(sets_data):
                        for ri, s_data in enumerate(sets_data[ei]):
                            if ri < len(ex.sets):
                                ex.sets[ri].actual_reps = s_data.get("actual_reps")
                                ex.sets[ri].failure = s_data.get("failure", False)
                break

    return state.get("position", {"phase_idx": 0, "group_idx": 0, "round_idx": 0})


def saved_session_elapsed(state: dict | None) -> float:
    """The running time recorded in a saved state; 0.0 when absent or invalid
    (older state files, hand-edits)."""
    return float(max(0, _number((state or {}).get("session_elapsed"), 0)))


def saved_active_elapsed(state: dict | None) -> float:
    """The training seconds recorded in a saved state. A file from before they
    were kept only has the running time, which counts unless the session was
    evidently left open."""
    active = _number((state or {}).get("active_elapsed"), None)
    if active is None:
        running = saved_session_elapsed(state)
        active = running if running <= MAX_WALL_SECONDS else 0
    return float(max(0, active))


def clear_state() -> None:
    if STATE_FILE.exists():
        STATE_FILE.unlink()


def set_aside_state() -> None:
    """Make room for the next workout: this one is finished, but could not be
    saved yet. Moving a file works on a full disk, too."""
    try:
        STATE_FILE.replace(DATA_DIR / f".unsaved_{time.time_ns()}.json")
    except OSError:
        pass


def unsaved_files() -> list[Path]:
    """What set_aside_state has put aside, oldest first."""
    return sorted(DATA_DIR.glob(".unsaved_*.json"))


# ---------------------------------------------------------------------------
# Log output
# ---------------------------------------------------------------------------

def _set_notes(ex: ExerciseData) -> str:
    """What the sets x target part cannot say: every failed set, then every
    set that went past its target. "" when there is nothing to add.

    The first failure keeps the wording of docs/cassette-spec.md; the rest
    follow it as "N on set K", so one failure reads exactly as it always did.
    Timed holds carry their "s", rep counts stay bare."""
    unit = "s" if ex.timed else ""

    def listed(verb: str, sets: list[tuple[int, SetData]]) -> list[str]:
        text = ", ".join(f"{s.actual_reps or 0}{unit} on set {n}" for n, s in sets)
        return [f"{verb} {text}"] if text else []

    numbered = list(enumerate(ex.sets, 1))
    failed = [(n, s) for n, s in numbered if s.failure]
    beaten = [
        (n, s) for n, s in numbered
        if not s.failure and s.actual_reps is not None and s.actual_reps > s.reps
    ]
    notes = listed("failed at", failed) + listed("hit", beaten)
    return f" - {', '.join(notes)}" if notes else ""


def format_exercise_log(ex: ExerciseData, group: Group) -> str:
    target = ex.sets[0].reps if ex.sets else 0
    reps_str = f"{target}s" if ex.timed else str(target)
    load_str = f" | {ex.load}" if ex.load else ""

    if group.skipped:
        return f"{ex.name:<25} (skipped){load_str}"

    first_failure = next((i for i, s in enumerate(ex.sets) if s.failure), None)
    completed = sum(1 for s in ex.sets if s.actual_reps is not None)
    if first_failure is not None:
        sets_str = f"{group.rounds}[{first_failure}]"
    elif completed >= group.rounds:
        sets_str = str(group.rounds)
    else:
        sets_str = f"{group.rounds}[{completed}]"
    return f"{ex.name:<25} {sets_str}×{reps_str}{_set_notes(ex)}{load_str}"


def render_log(cassette: Cassette) -> str:
    lines = []
    for ctx in cassette.context_exercises:
        lines.append(f"{ctx.name:<25} — (see notes)")
    for phase in cassette.phases:
        for group in phase.groups:
            for ex in group.exercises:
                lines.append(format_exercise_log(ex, group))
    return "\n".join(lines)


def print_log(cassette: Cassette) -> None:
    print("\n" + render_log(cassette) + "\n")


def _log_header(cassette: Cassette, marker: str = "", at: datetime | None = None) -> str:
    title = cassette.meta.get("title", "Workout")
    program = cassette.meta.get("program", "")
    header = f"--- {title}"
    if program:
        header += f" ({program})"
    if marker:
        header += f" {marker}"
    header += f" | {(at or datetime.now()).strftime('%Y-%m-%d %H:%M')} ---"
    return header


def _append_log(entry: str) -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    with open(LOG_FILE, "a", encoding="utf-8") as f:
        f.write(entry)


def _log_entry(header: str, cassette: Cassette) -> str:
    return f"{header}\n{render_log(cassette)}\n\n"


def log_entry(cassette: Cassette, at: datetime | None = None) -> str:
    """The log entry of a workout that ended `at`, by default now."""
    return _log_entry(_log_header(cassette, at=at), cassette)


def save_log(cassette: Cassette, at: datetime | None = None) -> str:
    """Append a timestamped workout log entry to the log file and return it."""
    entry = log_entry(cassette, at)
    _append_log(entry)
    return entry


def logged_entry(cassette: Cassette, at: datetime) -> str:
    """The log entry of a workout that ended `at`, as it stands in the file:
    it may be from before a correction. If there is none, what it would be."""
    header = f"{_log_header(cassette, at=at)}\n"
    try:
        log = LOG_FILE.read_bytes().decode("utf-8", "surrogateescape")
    except OSError:
        log = ""
    _, found, below = log.rpartition(header)
    lines, end, _ = below.partition("\n\n")
    return header + lines + end if found else log_entry(cassette, at)


def replace_log(entry: str, cassette: Cassette) -> str:
    """Rewrite `entry`, from save_log or logged_entry, after the workout was
    corrected. It keeps its place and its time. Returns the new entry. One that
    is no longer in the file is appended: the correction must not get lost."""
    corrected = _log_entry(entry.partition("\n")[0], cassette)
    try:
        before, found, after = LOG_FILE.read_bytes().rpartition(
            entry.encode("utf-8", "surrogateescape"),
        )
    except FileNotFoundError:
        found = b""
    if found:
        atomic_write_bytes(LOG_FILE, before + corrected.encode() + after)
    else:
        _append_log(corrected)
    return corrected


def render_partial_log(cassette: Cassette, phase_idx: int, group_idx: int) -> str:
    """Log body for a single group (an --only run): only its exercises."""
    group = cassette.phases[phase_idx].groups[group_idx]
    return "\n".join(format_exercise_log(ex, group) for ex in group.exercises)


def save_partial_log(cassette: Cassette, phase_idx: int, group_idx: int, matched_name: str) -> None:
    """Append a partial-session log entry: one group, header marked
    "(partial: <matched name>)"."""
    _append_log(
        _log_header(cassette, marker=f"(partial: {matched_name})")
        + "\n" + render_partial_log(cassette, phase_idx, group_idx) + "\n\n"
    )
