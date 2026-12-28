"""Tests for exercise_coach.ui: ETA formatting, remaining-time estimation,
pace persistence, progress-bar math, and overview rendering (Rich snapshot
substrings)."""

from dataclasses import replace
from datetime import date
from io import StringIO

import pytest
from rich.cells import cell_len
from rich.console import Console
from rich.live import Live
from rich.panel import Panel
from rich.text import Text

from exercise_coach import audio, tts, ui
from exercise_coach import settings as user_settings
from exercise_coach.buddy import Mood
from exercise_coach.cassette import load_cassette_from_dict
from exercise_coach.history import LastPerformance
from exercise_coach.models import Cassette
from exercise_coach.ui import (
    POST_STATES,
    PostStatus,
    RecentSession,
    build_complete_panel,
    build_context_panel,
    build_count_panel,
    build_finish_panel,
    build_found_panel,
    build_hold_panel,
    build_idle_progress,
    build_overview,
    build_pause_panel,
    build_progress_bar,
    build_ready_panel,
    build_recent,
    build_rest_panel,
    build_set_panel,
    build_setup_panel,
    build_summary_table,
    build_waiting_panel,
    compose,
    estimate_remaining,
    format_eta,
    just_did,
    plain_load,
    render_layout,
    versus_line,
)
from exercise_coach.widgets import (
    BRIGHT,
    DONE,
    HOT,
    LATE,
    LATE_BG,
    LATE_PULSE,
    MUTED,
    REST,
    SHORT,
    WORK,
    Menu,
    MenuRow,
)


def render_to_text(renderable, width: int = 100) -> str:
    console = Console(file=StringIO(), record=True, width=width)
    console.print(renderable)
    return console.export_text()


def complete_round(group, round_idx: int) -> None:
    """Mark every exercise's set for `round_idx` as done at target reps."""
    for ex in group.exercises:
        ex.sets[round_idx].actual_reps = ex.sets[round_idx].reps


# ---------------------------------------------------------------------------
# format_eta
# ---------------------------------------------------------------------------

class TestFormatEta:
    def test_zero_is_done(self):
        assert format_eta(0) == "done"

    def test_negative_is_done(self):
        assert format_eta(-30) == "done"

    def test_seconds_only(self):
        assert format_eta(45) == "45s"

    def test_exact_minute_pads_seconds(self):
        assert format_eta(60) == "1m 00s"

    def test_minutes_and_seconds(self):
        assert format_eta(125) == "2m 05s"


# ---------------------------------------------------------------------------
# estimate_remaining
# ---------------------------------------------------------------------------

class TestEstimateRemaining:
    def test_empty_cassette_is_zero(self):
        cassette = Cassette(version="1.1", meta={})
        assert estimate_remaining(cassette) == 0

    def test_fresh_rep_group(self, straight_cassette):
        # 3 rep sets x 30s each + (3-1) rests of 60s between rounds
        cassette = load_cassette_from_dict(straight_cassette(rounds=3, rest=60))
        assert estimate_remaining(cassette) == 3 * 30 + 2 * 60

    def test_avg_rep_set_override(self, straight_cassette):
        cassette = load_cassette_from_dict(straight_cassette(rounds=2, rest=45))
        assert estimate_remaining(cassette, avg_rep_set=20.0) == 2 * 20 + 1 * 45

    def test_partial_completion_drops_done_sets_and_rests(self, straight_cassette):
        cassette = load_cassette_from_dict(straight_cassette(rounds=3, rest=60))
        group = cassette.phases[0].groups[0]
        complete_round(group, 0)
        # 2 sets left x 30s + (2 rounds left - 1) rest
        assert estimate_remaining(cassette) == 2 * 30 + 1 * 60

    def test_fully_completed_is_zero(self, straight_cassette):
        cassette = load_cassette_from_dict(straight_cassette(rounds=2, rest=60))
        group = cassette.phases[0].groups[0]
        complete_round(group, 0)
        complete_round(group, 1)
        assert estimate_remaining(cassette) == 0

    def test_skipped_group_contributes_nothing(self, straight_cassette):
        cassette = load_cassette_from_dict(straight_cassette(rounds=3, rest=60))
        cassette.phases[0].groups[0].skipped = True
        assert estimate_remaining(cassette) == 0

    def test_timed_sets_use_hold_duration_plus_countdown(self, timed_cassette):
        # 2 timed sets of 30s: each counts 30 + 3, plus (2-1) rest of 45s
        cassette = load_cassette_from_dict(timed_cassette(rounds=2, seconds=30, rest=45))
        assert estimate_remaining(cassette) == 2 * (30 + 3) + 1 * 45

    def test_timed_differs_from_rep_estimate(self, timed_cassette, straight_cassette):
        timed = load_cassette_from_dict(timed_cassette(rounds=1, seconds=60, rest=45))
        rep = load_cassette_from_dict(straight_cassette(rounds=1, rest=45))
        assert estimate_remaining(timed) == 63  # duration-based
        assert estimate_remaining(rep) == 30    # flat avg_rep_set

    def test_superset_counts_all_exercise_sets(self, superset_cassette):
        # 2 exercises x 3 rounds = 6 rep sets, plus 2 rests of 90s
        cassette = load_cassette_from_dict(superset_cassette(rounds=3, rest=90))
        assert estimate_remaining(cassette) == 6 * 30 + 2 * 90


class TestEstimateRemainingLiveRestAndPaces:
    """The §6 ETA fixes: the in-progress rest is charged via `rest_remaining`
    (the cassette alone can't see it) and per-set charges prefer the learned
    per-exercise pace over the session average."""

    def test_live_rest_is_charged_on_top_of_structural_rests(self, straight_cassette):
        cassette = load_cassette_from_dict(straight_cassette(rounds=3, rest=60))
        complete_round(cassette.phases[0].groups[0], 0)
        # Mid-rest after round 1, 45s on the clock: 2 sets + the one rest
        # still between rounds 2 and 3 + the live 45s.
        assert estimate_remaining(cassette, 30.0, rest_remaining=45) == 2 * 30 + 60 + 45

    def test_round_boundary_has_no_cliff(self, straight_cassette):
        """The instant a round completes, the estimate with the full rest
        passed live must equal the pre-completion estimate minus only the
        set that was just performed — not minus a whole rest period."""
        cassette = load_cassette_from_dict(straight_cassette(rounds=3, rest=60))
        before = estimate_remaining(cassette)  # 3*30 + 2*60 = 210
        complete_round(cassette.phases[0].groups[0], 0)
        at_rest_start = estimate_remaining(cassette, rest_remaining=60)
        assert at_rest_start == before - 30

    def test_overtime_rest_clamps_to_zero(self, straight_cassette):
        cassette = load_cassette_from_dict(straight_cassette(rounds=2, rest=60))
        complete_round(cassette.phases[0].groups[0], 0)
        base = estimate_remaining(cassette)
        assert estimate_remaining(cassette, rest_remaining=-12.5) == base

    def test_learned_pace_beats_session_average(self, straight_cassette):
        cassette = load_cassette_from_dict(
            straight_cassette(name="Goblet Squat", rounds=2, rest=45)
        )
        est = estimate_remaining(cassette, 25.0, paces={"Goblet Squat": 18})
        assert est == 2 * 18 + 45

    def test_unknown_exercise_falls_back_to_session_average(self, straight_cassette):
        cassette = load_cassette_from_dict(straight_cassette(rounds=2, rest=45))
        est = estimate_remaining(cassette, 25.0, paces={"Some Other Lift": 18})
        assert est == 2 * 25 + 45

    def test_timed_holds_ignore_paces(self, timed_cassette):
        cassette = load_cassette_from_dict(timed_cassette(rounds=1, seconds=30, rest=45))
        assert estimate_remaining(cassette, paces={"Plank": 5}) == 30 + 3

    def test_pending_rest_charges_one_extra_full_rest(self, straight_cassette):
        """A rest interrupted by 'b'/'j' restarts in full on re-entry, so a
        mid-round group in `pending_rests` costs one extra rest period —
        without it the ETA under-states by the whole rest while the user is
        on any other group's screens."""
        cassette = load_cassette_from_dict(straight_cassette(rounds=2, rest=60))
        complete_round(cassette.phases[0].groups[0], 0)
        base = estimate_remaining(cassette)  # 1 set left, 0 structural rests
        assert base == 30
        assert estimate_remaining(cassette, pending_rests={(0, 0)}) == base + 60

    def test_pending_rest_for_fresh_or_done_group_is_ignored(self, straight_cassette):
        """Mirrors play_group's replay guard (0 < rc < rounds): a stale
        pending entry for a fresh (redone) or completed group costs nothing."""
        fresh = load_cassette_from_dict(straight_cassette(rounds=2, rest=60))
        assert (
            estimate_remaining(fresh, pending_rests={(0, 0)})
            == estimate_remaining(fresh)
        )
        done = load_cassette_from_dict(straight_cassette(rounds=2, rest=60))
        complete_round(done.phases[0].groups[0], 0)
        complete_round(done.phases[0].groups[0], 1)
        assert estimate_remaining(done, pending_rests={(0, 0)}) == 0


class TestPaceSettings:
    """settings.py pace persistence: merge-on-save, sanitizing, and the cap."""

    def test_round_trip(self, isolated_state):
        user_settings.update_paces({"Goblet Squat": 22, "Bench Press": 31})
        user_settings.paces = {}
        user_settings.load_paces()
        assert user_settings.paces == {"Goblet Squat": 22, "Bench Press": 31}

    def test_update_merges_and_keeps_other_settings_keys(self, isolated_state):
        user_settings.save_data({"volume": 0.5, "buddy": False})
        user_settings.update_paces({"Row": 28})
        user_settings.update_paces({"Row": 25, "Curl": 19})

        data = user_settings.load_data()
        assert data["paces"] == {"Row": 25, "Curl": 19}
        assert data["volume"] == 0.5
        assert data["buddy"] is False

    def test_invalid_and_nonpositive_entries_are_dropped(self, isolated_state):
        user_settings.save_data({"paces": {"Good": 20, "Bad": "fast", "Zero": 0, "Flag": True}})
        user_settings.load_paces()
        assert user_settings.paces == {"Good": 20}
        user_settings.update_paces({"Noise": 0})
        assert "Noise" not in user_settings.paces

    def test_infinity_and_nan_in_file_are_dropped_not_crashes(self, isolated_state):
        """TOML accepts inf/nan/1e999 floats — a hand-edited file must never
        crash startup (load_paces) or the session-end update_paces merge
        with an OverflowError."""
        path = user_settings.config_file()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            "[paces]\nRDL = inf\nCurl = nan\nBig = 1e999\nGood = 20\n"
        )
        user_settings.load_paces()
        assert user_settings.paces == {"Good": 20}
        user_settings.update_paces({"Squat": 25})  # merge path reads the file too
        assert user_settings.paces == {"Good": 20, "Squat": 25}

    def test_subsecond_float_is_dropped_not_stored_as_zero(self, isolated_state):
        """0.5 passed the old raw-value filter (0.5 > 0) but int() stored a
        0 pace, making every remaining set of that exercise free in the ETA."""
        user_settings.save_data({"paces": {"Squat": 0.5, "Row": 20.9}})
        user_settings.load_paces()
        assert user_settings.paces == {"Row": 20}  # truncated, but positive

    def test_cap_evicts_longest_untouched_first(self, isolated_state):
        user_settings.update_paces(
            {f"Exercise {i}": 20 for i in range(user_settings.MAX_PACES)}
        )
        user_settings.update_paces({"Exercise 0": 21, "Newcomer": 30})

        assert len(user_settings.paces) == user_settings.MAX_PACES
        assert user_settings.paces["Newcomer"] == 30
        assert user_settings.paces["Exercise 0"] == 21  # re-inserted, survives
        assert "Exercise 1" not in user_settings.paces  # oldest untouched evicted


# ---------------------------------------------------------------------------
# build_progress_bar
# ---------------------------------------------------------------------------

class TestBuildProgressBar:
    def test_fresh_cassette_empty_bar(self, straight_cassette):
        cassette = load_cassette_from_dict(straight_cassette(rounds=4, rest=60))
        bar = build_progress_bar(cassette)
        assert "░" * 30 in bar
        assert "█" not in bar
        assert "0/4 sets (0%)" in bar

    def test_partial_fill_math(self, straight_cassette):
        cassette = load_cassette_from_dict(straight_cassette(rounds=4, rest=60))
        complete_round(cassette.phases[0].groups[0], 0)
        bar = build_progress_bar(cassette)
        # 1/4 done -> int(30 * 1/4) = 7 filled, 23 empty
        assert "█" * 7 + "░" * 23 in bar
        assert "1/4 sets (25%)" in bar
        # ETA: 3 sets x 30s + (3 rounds left - 1) x 60s rest = 210s
        assert "ETA: 3m 30s" in bar

    def test_complete_cassette_full_bar(self, straight_cassette):
        cassette = load_cassette_from_dict(straight_cassette(rounds=2, rest=60))
        group = cassette.phases[0].groups[0]
        complete_round(group, 0)
        complete_round(group, 1)
        bar = build_progress_bar(cassette)
        assert "█" * 30 in bar
        assert "░" not in bar
        assert "2/2 sets (100%)" in bar
        assert "ETA: done" in bar

    def test_zero_total_sets_shows_full_bar(self):
        cassette = Cassette(version="1.1", meta={})
        bar = build_progress_bar(cassette)
        assert "█" * 30 in bar
        assert "0/0 sets (100%)" in bar
        assert "ETA: done" in bar

    def test_learned_paces_reach_the_rendered_eta(self, straight_cassette):
        """The end-to-end wiring finding: build_progress_bar must feed the
        loaded user_settings.paces into estimate_remaining — with the global
        set, the rendered ETA changes; disconnecting it (paces=None) would
        fall back to 2*30+60 = "2m 00s"."""
        cassette = load_cassette_from_dict(
            straight_cassette(name="Goblet Squat", rounds=2, rest=60)
        )
        assert "ETA: 2m 00s" in build_progress_bar(cassette)  # default pace
        user_settings.paces = {"Goblet Squat": 90}
        assert "ETA: 4m 00s" in build_progress_bar(cassette)  # 2*90 + 60

    def test_pending_rests_reach_the_rendered_eta(self, straight_cassette):
        """Same wiring guarantee for ui.pending_rests (bound by the Player):
        a mid-round pending rest must show up in every screen's ETA."""
        from exercise_coach import ui

        cassette = load_cassette_from_dict(straight_cassette(rounds=2, rest=60))
        complete_round(cassette.phases[0].groups[0], 0)
        assert "ETA: 30s" in build_progress_bar(cassette)  # one 30s set left
        ui.pending_rests = {(0, 0)}
        assert "ETA: 1m 30s" in build_progress_bar(cassette)  # + the owed 60s


# ---------------------------------------------------------------------------
# build_overview rendering (snapshot substrings, not whole-screen equality)
# ---------------------------------------------------------------------------

class TestBuildOverview:
    def test_superset_fresh_at_playhead(self, fixture_cassette):
        cassette = fixture_cassette("superset")
        text = render_to_text(build_overview(cassette, cur_phase=0, cur_group=0))

        # Title combines meta title and program
        assert "Superset Day — Test Program" in text
        # Phase header
        assert "MAIN" in text
        # Both exercises with superset connectors
        assert "┌ Bench Press" in text
        assert "└ Bent-over Row" in text
        # Current group shows [rounds_completed] progress marker with reps/load
        assert "3[0]×8 | 60kg" in text
        assert "3[0]×10 | 50kg" in text

    def test_superset_progress_marker_advances(self, fixture_cassette):
        cassette = fixture_cassette("superset")
        complete_round(cassette.phases[0].groups[0], 0)
        text = render_to_text(build_overview(cassette, cur_phase=0, cur_group=0))
        assert "3[1]×8" in text
        assert "3[1]×10" in text

    def test_completed_group_keeps_marker_when_not_current(self, fixture_cassette):
        cassette = fixture_cassette("superset")
        group = cassette.phases[0].groups[0]
        for r in range(group.rounds):
            complete_round(group, r)
        # Playhead moved past this group
        text = render_to_text(build_overview(cassette, cur_phase=0, cur_group=1))
        assert "3[3]×8" in text
        assert "3[3]×10" in text

    def test_non_current_unstarted_group_has_no_marker(self, fixture_cassette):
        cassette = fixture_cassette("superset")
        text = render_to_text(build_overview(cassette, cur_phase=0, cur_group=99))
        assert "3×8 | 60kg" in text
        assert "3[0]" not in text

    def test_skipped_group_shows_zero_marker(self, fixture_cassette):
        cassette = fixture_cassette("superset")
        cassette.phases[0].groups[0].skipped = True
        text = render_to_text(build_overview(cassette, cur_phase=0, cur_group=99))
        assert "3[0]×8" in text
        assert "3[0]×10" in text

    def test_straight_fixture_timed_and_context(self, fixture_cassette):
        cassette = fixture_cassette("straight")
        text = render_to_text(build_overview(cassette, cur_phase=1, cur_group=0))

        assert "Straight Sets Day — Test Program" in text
        # Both phase headers
        assert "WARMUP" in text
        assert "MAIN" in text
        # Single-exercise groups get no connectors
        assert "┌" not in text
        assert "└" not in text
        assert "Jumping Jacks" in text
        # Current group (main phase group 0) shows its marker + load
        assert "3[0]×10 | 24kg" in text
        # Non-current groups show plain rounds×reps
        assert "2×20" in text
        assert "3×15" in text
        # Context exercises section
        assert "── Context ──" in text
        assert "Dead Hangs: Accumulate 2 minutes throughout the day." in text

    def test_timed_exercise_reps_render_with_seconds_suffix(self, fixture_cassette):
        cassette = fixture_cassette("timed_holds")
        text = render_to_text(build_overview(cassette, cur_phase=0, cur_group=0))
        # Timed sets show "Ns" (seconds), current group with marker
        assert "[0]×" in text
        assert "s" in text
        # Every timed exercise line must carry the seconds suffix on its reps
        for group in cassette.phases[0].groups:
            for ex in group.exercises:
                assert f"×{ex.sets[0].reps}s" in text


# ---------------------------------------------------------------------------
# Whole screens
# ---------------------------------------------------------------------------

SIZES = [(50, 20), (80, 24), (100, 40), (200, 50)]
OTHER_SIZES = [(50, 24), (60, 24), (72, 24), (80, 14), (80, 23), (160, 50)]
LONG_SETUP = (
    "Bench at thirty degrees, second notch. Fetch both dumbbells before you sit down, and "
    "leave the lighter pair by the rack for the next lift. Shoulder blades back, feet flat, "
    "wrists over the elbows. LAST."
)
LAST = LastPerformance(None, "55 lbs", (9, 9, 7))


def day(done: int = 0, setup: str = "") -> Cassette:
    """An invented day of 14 sets with the first `done` of them on target."""
    def lift(name, reps, load="", **more):
        return {"name": name, "reps": reps, "load": load, **more}

    def group(rounds, rest, *exercises, **more):
        kind = "superset" if len(exercises) > 1 else "straight"
        return {"type": kind, "rounds": rounds, "rest": rest, "exercises": list(exercises), **more}

    cassette = load_cassette_from_dict({
        "version": "1.2",
        "meta": {"date": "2026-01-05", "title": "Sample push", "program": "Block Q",
                 "rest_default": 60},
        "phases": [
            {"type": "warmup", "groups": [
                group(1, 0, lift("Arm Circles", 12)),
                group(2, 0, lift("Band Pull-apart", 15)),
            ]},
            {"type": "main", "groups": [
                group(3, 120, lift("Incline Press", 9, "60 lbs", tempo="3s eccentric"),
                      setup=setup or None),
                group(3, 90, lift("Lateral Raise", 12, "15 lbs"),
                      lift("Split Squat", 10, "30 lbs", per_side=True)),
            ]},
            {"type": "cooldown", "groups": [group(2, 0, lift("Side Plank", 30, timed=True))]},
        ],
    })
    slots = [
        ex.sets[r] for phase in cassette.phases for g in phase.groups
        for r in range(g.rounds) for ex in g.exercises
    ]
    for s in slots[:done]:
        s.actual_reps = s.reps
    return cassette


def frame(panel, cassette=None, at=(1, 0), size=(80, 24), **options):
    """compose() the way a screen would: with the buddy, unless mood=None."""
    console = Console(
        file=StringIO(), force_terminal=True, color_system="truecolor",
        width=size[0], height=size[1],
    )
    if cassette is None:
        overview, progress = build_recent(SESSIONS, "~/Downloads"), build_idle_progress()
    else:
        overview, progress = build_overview(cassette, *at), build_progress_bar(cassette)
    overview = options.pop("overview", overview)
    progress = options.pop("progress", progress)
    options.setdefault("mood", Mood.WORKING)
    return compose(console, overview, panel, progress, now=1000.0, **options)


def rows_of(shown) -> list[str]:
    return ["".join(segment.text for segment in line).rstrip() for line in shown.lines]


def recorded(shown) -> list[str]:
    """What a real print of the frame leaves on a recording console."""
    width, height = shown.size
    console = Console(file=StringIO(), record=True, width=width, height=height)
    console.print(shown, end="")
    return console.export_text().rstrip("\n").split("\n")


def styles_of(shown, words: str) -> set[str]:
    """The styles of every segment that contains `words`."""
    return {
        str(segment.style) for line in shown.lines for segment in line if words in segment.text
    }


SESSIONS = [
    RecentSession(date(2026, 1, 3), "Sample upper", 26, 48 * 60),
    RecentSession(date(2026, 1, 2), "Sample [lower]", 24),
]
SHARE = "\n".join(f"{name:<25} 3x9" for name in ("Incline Press", "Lateral Raise", "Split Squat"))
POSTING = PostStatus("countdown", "#training", 5)


def groups_of(cassette):
    return cassette.phases[1].groups


def screens() -> dict[str, tuple]:
    """name -> (panel, cassette, playhead, words that must be on screen from
    50x20 up). None as the cassette: the screens before a workout."""
    five, seven, twelve = day(5), day(8), day(12)
    press, pair = groups_of(five)[0], groups_of(seven)[1]
    plank = twelve.phases[2].groups[0]
    fresh, done = day(3, setup=LONG_SETUP), day(14)
    return {
        "setup": (
            build_setup_panel(groups_of(fresh)[0], last=LAST), fresh, (1, 0),
            ["Next up", "Incline Press", "60 lbs", "3 rounds", "rest 2:00", "wrists over", "LAST."],
        ),
        "setup pair": (
            build_setup_panel(groups_of(day(6))[1]), day(6), (1, 1),
            ["Superset", "Lateral Raise", "Split Squat", "lbs"],
        ),
        "set": (
            build_set_panel(press, 2, 0, last=LAST), five, (1, 0),
            ["Set", "Incline Press", "60 lbs", "Round 3 of 3", "9 reps", "Last time  9  9  7", "✓9"],
        ),
        "typed": (
            build_set_panel(press, 2, 0, typed="11", last=LAST), five, (1, 0),
            ["Incline Press", "+2", "record 11"],
        ),
        "pair": (
            build_set_panel(pair, 1, 0), seven, (1, 1),
            ["Superset (Round 2 of 3)", "► Lateral Raise", "Split Squat", "15 lbs", "30 lbs"],
        ),
        "rest": (
            build_rest_panel(120, 83.5, False, group=press, round_idx=2, last=LAST), five, (1, 0),
            ["Rest", "Next  Incline Press", "60 lbs", "Last time  9  9  7", "left", "of 2:00",
             "Just did", "9, on target"],  # the two labels: see LABELS
        ),
        "overtime": (
            build_rest_panel(120, -18.7, True, group=press, round_idx=2, last=LAST), five, (1, 0),
            ["Rest over", "Next  Incline Press", "over", "of 2:00"],
        ),
        "ready": (
            build_ready_panel(plank, 0, 0, 3), twelve, (2, 0),
            ["Get ready", "Side Plank", "30s hold", "position"],
        ),
        "hold": (
            build_hold_panel(plank, 0, 0, 8.5), twelve, (2, 0),
            ["Hold", "Side Plank", "sec left", "of 30"],
        ),
        "count": (
            build_count_panel(press, 2, 0), five, (1, 0),
            ["How many?", "Incline Press", "of 9", "Type the number, then Enter"],
        ),
        "fix": (
            build_count_panel(press, 1, 0, "8", recorded=9), five, (1, 0),
            ["Fix last set", "Recorded  9", "keep 9"],
        ),
        "complete": (
            build_complete_panel(groups_of(seven)[0], last=LAST), seven, (1, 0),
            ["Group complete", "Incline Press", "Already done", "r redo"],
        ),
        "context": (
            build_context_panel("Easy walk", "Twenty minutes."), day(), (-1, -1),
            ["Any time today", "Easy walk", "Twenty minutes."],
        ),
        "pause": (
            build_pause_panel(134, group=press, round_idx=2, clock_name="Rest", remaining=83.5,
                              total=120), five, (1, 0),
            ["Paused", "Rest stays at 1:24", "Round 3 of 3", "2:14", "p resume"],
        ),
        "old rest": (build_rest_panel(120, 83.5, False), five, (1, 0), ["Rest", "of 2:00"]),
        "waiting": (
            build_waiting_panel(2, posts_to="#training on chat.example.com"), None, None,
            ["Waiting for today's workout", "Looking", "#training on chat.example.com", "v paste"],
        ),
        "found": (
            build_found_panel(day(), posts_to="#training on chat.example.com"), None, None,
            ["New workout", "Sample push", "Starts with Arm Circles", "sets", "Enter start"],
        ),
        "finish": (
            build_finish_panel(done, SHARE, seconds=2292, post=POSTING), done, (-1, -1),
            ["14/14 sets", "Log", "Posting to #training in 5", "Incline Press"],
        ),
        "menu": (
            Menu("Jump to", tuple(MenuRow(f"{i}. Lift {i}", "0/3") for i in range(40)), cursor=20),
            five, (1, 0), ["Jump to", "❯ 20. Lift 20", "0/3"],
        ),
    }


SCREEN_NAMES = list(screens())
LABELS = {"left", "of 2:00"}  # beside the clock; they give way to a larger numeral


def words_on(lines: list[str]) -> str:
    """Everything on screen as one line, then the card's column on its own (a
    sentence wrapped in the card has the buddy between its rows)."""
    inside = [line.split("│")[-3 if line.count("│") > 2 else 1] for line in lines if "│" in line]
    return " ".join(" ".join([*lines, *inside]).replace("│", " ").split())


@pytest.mark.parametrize("with_buddy", [True, False])
@pytest.mark.parametrize("size", SIZES + OTHER_SIZES)
@pytest.mark.parametrize("name", SCREEN_NAMES)
def test_every_screen_fits_and_shows_what_matters(name, size, with_buddy):
    panel, cassette, at, words = screens()[name]
    shown = frame(panel, cassette, at, size, mood=Mood.WORKING if with_buddy else None)
    lines = recorded(shown)
    assert len(lines) <= size[1]
    assert max(map(cell_len, lines)) <= size[0]

    progress = next(line for line in lines if "🔊 70%" in line)
    if cassette is not None:
        assert "/14 sets" in progress
    if size in SIZES:
        everything = words_on(lines)
        for expected in words:
            if expected not in LABELS or size == (80, 24):
                assert " ".join(expected.split()) in everything


@pytest.mark.parametrize("name", SCREEN_NAMES)
def test_every_screen_survives_any_terminal(name):
    panel, cassette, at, _ = screens()[name]
    for width in (1, 2, 7, 20, 33, 59, 61, 119, 131, 240):
        for height in (1, 2, 3, 5, 8, 13, 17, 19, 21, 33, 60):
            for mood in (Mood.WORKING, None):
                shown = frame(panel, cassette, at, (width, height), mood=mood)
                lines = rows_of(shown)
                assert len(lines) <= height
                assert max(map(cell_len, lines)) <= width
                if height >= 3 and width >= 20:
                    assert any("🔊 70%" in line for line in lines)


class TestLayout:
    CARDS = ("setup", "set", "typed", "pair", "rest", "overtime", "ready", "hold", "count",
             "fix", "complete", "pause", "context")

    @pytest.mark.parametrize("size", SIZES + OTHER_SIZES)
    def test_nothing_moves_from_screen_to_screen(self, size):
        """The card's border and the progress line keep their rows, whatever
        the screen and the place in the workout."""
        places = set()
        all_screens = screens()
        for name in self.CARDS:
            panel, cassette, at, _ = all_screens[name]
            lines = rows_of(frame(panel, cassette, at, size))
            top = next((i for i, line in enumerate(lines) if "╭" in line), None)
            places.add((top, next(i for i, line in enumerate(lines) if "🔊" in line), len(lines)))
        assert len(places) == 1

    def test_the_plan_windows_around_the_current_group(self):
        panel, cassette, at, _ = screens()["set"]
        lines = rows_of(frame(panel, cassette, at))
        assert "►   Incline Press" in lines[1]
        assert "3[2]×9 · 3s eccentric | 60 lbs" in lines[1]
        assert "… 2 above" in lines[5]
        assert "╭─ Set" in lines[6]

    def test_the_whole_plan_when_there_is_room(self):
        panel, cassette, at, _ = screens()["set"]
        for size in ((100, 40), (200, 50)):
            text = "\n".join(rows_of(frame(panel, cassette, at, size)))
            assert "WARMUP" in text and "COOLDOWN" in text and "Side Plank" in text
            assert "above" not in text

    def test_a_long_setup_note_is_shown_in_full(self):
        """Today's 100-character cut lost the end of the note."""
        assert len(LONG_SETUP) > 200
        panel, cassette, at, _ = screens()["setup"]
        for size in SIZES:
            inside = [line.split("│")[1] for line in rows_of(frame(panel, cassette, at, size))
                      if line.count("│") >= 2]
            assert LONG_SETUP in " ".join(" ".join(inside).split())

    def test_the_header_names_workout_and_place(self):
        panel, cassette, at, _ = screens()["pair"]
        top = rows_of(frame(panel, cassette, at))[0]
        assert top.startswith(" Sample push — Block Q")
        assert top.endswith("MAIN 4/5")

    def test_a_warning_joins_the_header(self):
        panel, cassette, at, _ = screens()["set"]
        shown = frame(panel, cassette, at, warning="! no voice")
        assert "! no voice  MAIN 3/5" in rows_of(shown)[0]
        assert LATE in " ".join(styles_of(shown, "! no voice"))

    def test_keys_of_the_screen_or_of_the_caller(self):
        panel, cassette, at, _ = screens()["set"]
        assert rows_of(frame(panel, cassette, at))[-1] == (
            " Enter done   0-9 other count   f failed   s skip   b back   j jump   p pause"
        )
        custom = frame(panel, cassette, at, hints=[("Enter", "done"), ("q", "quit")])
        assert rows_of(custom)[-1] == " Enter done   q quit"

    def test_narrow_terminals_wrap_the_keys(self):
        panel, cassette, at, _ = screens()["set"]
        last_two = " ".join(rows_of(frame(panel, cassette, at, (50, 20)))[-2:])
        for hint in ("Enter done", "0-9 other count", "f failed", "s skip", "b back", "j jump",
                     "p pause"):
            assert hint in last_two

    @pytest.mark.parametrize("height", [1, 5, 12, 20, 45])
    @pytest.mark.parametrize("size", SIZES)
    def test_any_other_panel_leaves_the_progress_line_on_screen(self, size, height):
        panel = Panel("\n".join(["row"] * height), title="Other")
        lines = rows_of(frame(panel, day(5), size=size))
        assert len(lines) <= size[1]
        assert "/14 sets" in lines[-2] + lines[-3]
        assert any("Other" in line for line in lines)

    def test_a_plain_progress_string_still_works(self):
        panel, cassette, at, _ = screens()["set"]
        shown = frame(panel, cassette, at, progress="[bold]3 of 9[/bold]")
        assert any(line.strip() == "3 of 9" for line in rows_of(shown))

    def test_the_caption_has_a_row_without_the_buddy(self):
        panel, cassette, at, _ = screens()["set"]
        said = ("Elbows in [slowly].", 0.5)
        without = rows_of(frame(panel, cassette, at, mood=None, caption=said))
        assert sum("Elbows in [slowly]." in line for line in without) == 1
        stale = rows_of(frame(
            panel, cassette, at, mood=None, caption=("Elbows in.", tts.CAPTION_DURATION),
        ))
        assert not any("Elbows" in line for line in stale)


class TestRenderLayout:
    def make(self, auto_refresh=False, size=(80, 24)):
        console = Console(file=StringIO(), force_terminal=True, width=size[0], height=size[1])
        live = Live(console=console, auto_refresh=auto_refresh)
        updates = []
        update = live.update
        live.update = lambda shown, **kwargs: (updates.append(kwargs), update(shown, **kwargs))
        return live, updates

    def draw(self, live, panel, **options):
        cassette = day(5)
        render_layout(
            live, build_overview(cassette, 1, 0), panel, build_progress_bar(cassette),
            mood=Mood.WORKING, now=1000.0, **options,
        )

    def test_an_unchanged_frame_is_not_drawn_again(self):
        live, updates = self.make()
        group = groups_of(day(5))[0]
        self.draw(live, build_rest_panel(120, 83.50, False, group=group, round_idx=2))
        self.draw(live, build_rest_panel(120, 83.49, False, group=group, round_idx=2))
        assert updates == [{"refresh": True}]
        self.draw(live, build_rest_panel(120, 80.0, False, group=group, round_idx=2))
        assert len(updates) == 2

    def test_a_live_that_refreshes_itself_is_left_to_it(self):
        live, updates = self.make(auto_refresh=True)
        self.draw(live, build_rest_panel(120, 83.5, False))
        assert updates == [{"refresh": False}]

    def test_the_voice_warning_is_looked_up(self, monkeypatch):
        live, _ = self.make()
        monkeypatch.setattr(ui, "voice_status", lambda: tts.VoiceStatus("espeak-ng", True, "x"))
        self.draw(live, build_rest_panel(120, 83.5, False))
        assert "! backup voice" in rows_of(live.get_renderable())[0]
        self.draw(live, build_rest_panel(120, 83.5, False), warning="")
        assert "voice" not in rows_of(live.get_renderable())[0]

    def test_the_buddy_can_be_switched_off(self):
        live, _ = self.make()
        self.draw(live, build_rest_panel(120, 83.5, False))
        assert any("── Rep ──" in line for line in rows_of(live.get_renderable()))
        user_settings.buddy_enabled = False
        self.draw(live, build_rest_panel(120, 83.5, False), movement="press")
        lines = rows_of(live.get_renderable())
        assert not any("Rep" in line for line in lines)
        assert next(line for line in lines if "╭" in line).endswith("╮")
        assert len(next(line for line in lines if "╭" in line)) == 80


# ---------------------------------------------------------------------------
# Words from the cassette are never markup
# ---------------------------------------------------------------------------

class TestHostileText:
    """Names are what somebody typed. Rich markup in them used to vanish, or
    crash the screen."""
    NAME = "Row [paused] [/bold]\x1b[2J"
    SHOWN = "Row [paused] [/bold] [2J"

    def cassette(self, straight_cassette, done=1, load="[b]40[/b]"):
        data = straight_cassette(name=self.NAME, load=load, title="Day [b]", rounds=3)
        data["meta"]["program"] = "[/] Block"
        data["phases"][0]["groups"][0]["setup"] = "Grab the [blue] band [/blue]."
        data["context_exercises"] = [{"name": "Walk [easy]", "note": "[i]outside[/i]"}]
        cassette = load_cassette_from_dict(data)
        for r in range(done):
            complete_round(cassette.phases[0].groups[0], r)
        return cassette

    @pytest.mark.parametrize("size", SIZES)
    def test_on_every_card(self, straight_cassette, size):
        cassette = self.cassette(straight_cassette)
        group = cassette.phases[0].groups[0]
        cards = [
            build_set_panel(group, 1, 0), build_ready_panel(group, 1, 0, 2),
            build_hold_panel(group, 1, 0, 4.0), build_count_panel(group, 1, 0),
            build_rest_panel(60, 30.0, False, group=group, round_idx=1),
            build_setup_panel(group), build_complete_panel(group),
        ]
        for card in cards:
            text = "\n".join(recorded(frame(card, cassette, (0, 0), size)))
            assert self.SHOWN in text
            assert "[b]40[/b]" in text
            assert "\x1b" not in text

    def test_in_plan_header_and_notes(self, straight_cassette):
        text = render_to_text(build_overview(self.cassette(straight_cassette), 0, 0), width=140)
        for words in ("Day [b] — [/] Block", self.SHOWN, "| [b]40[/b]",
                      "Walk [easy]: [i]outside[/i]"):
            assert words in text

    def test_in_a_setup_note(self, straight_cassette):
        cassette = self.cassette(straight_cassette)
        text = "\n".join(rows_of(frame(
            build_setup_panel(cassette.phases[0].groups[0]), cassette, (0, 0),
        )))
        assert "Grab the [blue] band [/blue]." in text

    def test_on_the_finish_screen(self, straight_cassette):
        cassette = self.cassette(straight_cassette, done=3)
        cassette.phases[0].groups[0].exercises[0].sets[0].actual_reps = 14
        post = PostStatus("failed", "#a[b]", error="[Errno 111] refused [/x]")
        text = "\n".join(rows_of(frame(
            build_finish_panel(cassette, f"{self.NAME} 3x10", seconds=60, post=post),
            cassette, (-1, -1),
        )))
        assert "[Errno 111] refused [/x]" in text
        assert text.count(self.SHOWN) == 2  # the best line and the log

    def test_in_the_summary_table(self):
        record = {"title": "Day [b] [/x]", "duration_seconds": 60, "exercises": []}
        previous = {**record, "timestamp": "[/red]2026"}
        text = render_to_text(build_summary_table(record, previous))
        assert "Day [b] [/x]" in text
        assert "vs last ([/red]2026)" in text

    def test_no_words_at_all(self, straight_cassette):
        cassette = load_cassette_from_dict(straight_cassette(name="", load=""))
        for size in SIZES:
            frame(build_set_panel(cassette.phases[0].groups[0], 0, 0), cassette, (0, 0), size)

    def test_long_words(self, straight_cassette):
        cassette = load_cassette_from_dict(straight_cassette(name="Very " * 60, load="60 lbs"))
        lines = rows_of(frame(build_set_panel(cassette.phases[0].groups[0], 0, 0), cassette, (0, 0)))
        assert max(map(cell_len, lines)) <= 80
        assert any("…  •  60 lbs" in line for line in lines)  # the name is cut, the load is not


# ---------------------------------------------------------------------------
# Cards
# ---------------------------------------------------------------------------

def card_rows(card, size=(80, 24), cassette=None, **options) -> list[str]:
    """The card's inside, trimmed."""
    lines = rows_of(frame(card, cassette or day(5), size=size, **options))
    return [line.split("│")[1].strip() for line in lines if line.count("│") >= 2]


class TestSetPanel:
    def test_target_and_weight_are_drawn_large(self):
        rows = card_rows(screens()["set"][0])
        assert rows[:3] == ["Incline Press  •  60 lbs", "Round 3 of 3  •  9 reps · 3s eccentric",
                            "Last time  9  9  7  •  55 lbs"]
        assert rows[10].endswith("lbs") and "reps" in rows[10]
        assert rows[11] == "✓9  ✓9  ▸9"

    @pytest.mark.parametrize("load", ["40 left, 35 right", "BW", "2 plates", "~60 lbs", ""])
    def test_only_a_plain_weight_is_drawn(self, straight_cassette, load):
        cassette = load_cassette_from_dict(straight_cassette(load=load))
        card = build_set_panel(cassette.phases[0].groups[0], 0, 0)
        rows = [row.plain for row in card.body(51, 8, 3)]
        plain = [row.plain for row in replace(card, body=ui._number("10", WORK, ("reps",))).body(51, 8, 3)]
        assert rows == plain

    @pytest.mark.parametrize("typed,colour,label", [
        ("11", DONE, "+2"), ("9", WORK, "reps"), ("7", SHORT, "of 9"), ("0", SHORT, "of 9"),
    ])
    def test_a_typed_count_says_how_it_compares(self, typed, colour, label):
        card = build_set_panel(groups_of(day(5))[0], 2, 0, typed=typed)
        rows = card.body(51, 8, 3)
        assert colour in str(rows[0].spans[0].style)
        assert any(label in row.plain for row in rows)
        assert card.hints[0] == ("Enter", f"record {int(typed)}")

    def test_a_superset_marks_done_active_and_next(self):
        cassette = day(9)  # one exercise into round 2
        rows = card_rows(build_set_panel(groups_of(cassette)[1], 1, 1), cassette=cassette)
        assert rows[0] == "✓ Lateral Raise  •  12 reps  •  15 lbs"
        assert rows[1] == "► Split Squat  •  10/side  •  30 lbs"
        assert "✓12 ✓10   ✓12 ▸10    12  10" in rows

    def test_a_long_circuit_keeps_the_active_exercise_in_view(self, superset_cassette):
        cassette = load_cassette_from_dict(superset_cassette(
            exercises=[(f"Lift {i}", 5, "") for i in range(6)],
        ))
        for active in range(6):
            rows = card_rows(build_set_panel(
                cassette.phases[0].groups[0], 0, active, last=LAST,
            ), cassette=cassette, at=(0, 0))
            assert any(row.startswith(f"► Lift {active}") for row in rows)

    def test_the_set_that_just_landed_is_lit(self):
        cassette = day(5)
        card = build_set_panel(groups_of(cassette)[0], 2, 0, flash=(1, 0))
        lit = styles_of(frame(card, cassette), "✓9")
        assert any(HOT in style for style in lit)


class TestRestPanel:
    def rest(self, remaining, **options):
        return build_rest_panel(
            120, remaining, remaining < 0, group=groups_of(day(5))[0], round_idx=2, **options,
        )

    def colours(self, card) -> str:
        return " ".join(str(span.style) for row in card.body(51, 8, 3) for span in row.spans)

    def test_last_seconds_turn_hot(self):
        assert HOT not in self.colours(self.rest(5.1))
        assert HOT in self.colours(self.rest(5.0))

    def test_overtime_is_a_red_card(self):
        card = self.rest(-18.7)
        assert (card.title, card.accent, card.background) == ("Rest over", LATE, LATE_BG)
        assert BRIGHT in self.colours(card)
        assert any(f"on {LATE_BG}" in style for style in styles_of(frame(card, day(5)), "Next"))

    def test_the_red_pulses_at_zero_and_with_every_nag(self):
        lit = [t / 10 for t in range(1, 400) if self.rest(-t / 10).background == LATE_PULSE]
        assert lit == [*(t / 10 for t in range(1, 5)), *(t / 10 for t in range(150, 155)),
                       *(t / 10 for t in range(300, 305))]

    def test_the_card_does_not_grow_in_overtime(self):
        before, after = (rows_of(frame(self.rest(t), day(5))) for t in (0.5, -0.5))
        assert len(before) == len(after)

    def test_what_was_just_done(self):
        cassette = day(5)
        press = groups_of(cassette)[0]
        for reps, words in ((9, "9, on target"), (11, "11, beat 9 by 2"), (7, "7 of 9")):
            press.exercises[0].sets[1].actual_reps = reps
            rows = card_rows(build_rest_panel(120, 60, False, group=press, round_idx=2))
            assert rows[-1] == f"Just did  {words}"

    def test_a_superset_says_what_comes_then_and_who_did_it(self):
        cassette = day(8)
        rows = card_rows(
            build_rest_panel(90, 60, False, group=groups_of(cassette)[1], round_idx=1),
            cassette=cassette,
        )
        assert rows[0] == "Next  Lateral Raise  •  15 lbs"
        assert rows[1] == "Round 2 of 3  •  12 reps  •  then Split Squat"
        assert rows[-1] == "Just did  Split Squat  10, on target"

    def test_fixing_is_offered_only_when_possible(self):
        assert ("e", "fix last") not in self.rest(60).hints
        assert ("e", "fix last") in self.rest(60, can_fix=True).hints

    def test_a_rest_of_zero_seconds(self):
        frame(build_rest_panel(0, 0.0, False), day(5))
        frame(build_rest_panel(0, -1.0, True), day(5))


class TestHoldPanel:
    def test_counts_down_to_one_never_above_the_target(self):
        plank = day(12).phases[2].groups[0]
        first = [row.plain for row in build_hold_panel(plank, 0, 0, 30.0).body(51, 1, 1)]
        last = [row.plain for row in build_hold_panel(plank, 0, 0, 0.1).body(51, 1, 1)]
        assert first == ["30  sec left  of 30"]
        assert last == ["1  sec left  of 30"]


class TestSetupPanel:
    def test_without_a_weight_the_sets_are_large(self):
        band = day().phases[0].groups[1]
        assert build_setup_panel(band).body(51, 1, 1)[0].plain == "2×15  reps"

    def test_two_weights(self):
        rows = card_rows(screens()["setup pair"][0], cassette=day(6))
        assert rows[:3] == ["Lateral Raise + Split Squat", "Superset  •  3 rounds  •  rest 1:30",
                            "12 reps + 10/side"]
        assert any(row.endswith("lbs  Lateral Raise") for row in rows)
        assert any(row.endswith("lbs  Split Squat") for row in rows)

    def test_a_circuit_lists_its_weights_as_text(self, superset_cassette):
        cassette = load_cassette_from_dict(superset_cassette(
            exercises=[("Swing", 15, "24kg"), ("Press", 8, "BW"), ("Row", 10, "")],
        ))
        rows = card_rows(build_setup_panel(cassette.phases[0].groups[0]), cassette=cassette)
        for line in ("24kg  Swing", "BW    Press", "Row"):
            assert line in rows

    def test_the_last_set_of_the_group_before(self):
        cassette = day(6)
        remark = just_did(groups_of(cassette)[0].exercises[0], 2)
        rows = card_rows(build_setup_panel(groups_of(cassette)[1], remark=remark), cassette=cassette)
        assert rows[-1] == "Just did  Incline Press  9, on target"

    def test_nothing_recorded_nothing_to_remark(self):
        assert just_did(groups_of(day())[0].exercises[0], 0) is None


class TestCountPanel:
    def test_a_correction_shows_the_recorded_number_until_a_digit(self):
        press = groups_of(day(5))[0]
        fixing = build_count_panel(press, 1, 0, recorded=9)
        assert fixing.body(51, 1, 1)[0].plain == "9  of 9  reps"
        assert ("Esc", "keep 9") in fixing.hints
        assert build_count_panel(press, 1, 0, "1", recorded=9).body(51, 1, 1)[0].plain == "1  of 9  reps"

    def test_a_broken_hold_asks_for_seconds(self):
        plank = day(12).phases[2].groups[0]
        assert build_count_panel(plank, 0, 0).body(51, 1, 1)[0].plain == "_  of 30  sec"


class TestPausePanel:
    def test_the_whole_card_is_grey(self):
        shown = frame(screens()["pause"][0], day(5))
        text = " ".join(style for word in ("Rest stays", "Paused", "2:14") for style in styles_of(shown, word))
        assert MUTED in text
        assert WORK not in text and REST not in text

    def test_paused_in_overtime(self):
        rows = card_rows(build_pause_panel(5, clock_name="Rest", remaining=-18.7, total=120))
        assert rows[0] == "Rest stays at +0:18"

    def test_without_a_clock_there_is_nothing_frozen(self):
        rows = card_rows(build_pause_panel(5, group=groups_of(day(5))[0], round_idx=2))
        assert rows[0] == "Incline Press  •  Round 3 of 3"
        assert not any("stays" in row for row in rows)


class TestWaitingAndFound:
    def test_the_dot_moves_with_every_check(self):
        looks = [build_waiting_panel(n).foot[0].plain for n in range(6)]
        assert len(set(looks)) == 5
        assert looks[0] == looks[5]

    def test_nothing_about_posting_until_it_is_set_up(self):
        assert not any("Posts" in line for line in rows_of(frame(build_waiting_panel(0))))

    def test_recent_sessions(self):
        lines = rows_of(frame(build_waiting_panel(0)))
        assert lines[0].endswith("watching ~/Downloads")
        assert lines[1:4] == [
            " RECENT",
            "   ✓ Sat  3 Jan   Sample upper          26 sets   48 min",
            "   ✓ Fri  2 Jan   Sample [lower]        24 sets",
        ]

    def test_the_first_ever_start_has_no_heading(self):
        assert build_recent([], "~/Downloads").rows == ()

    def test_the_sets_count_up(self):
        numbers = [
            int(build_found_panel(day(), age=age).body(51, 1, 1)[0].plain.split()[0])
            for age in (0.0, 0.1, 0.2, 0.4, 9.0)
        ]
        assert numbers == sorted(numbers)
        assert (numbers[0], numbers[-2:]) == (0, [14, 14])


# ---------------------------------------------------------------------------
# Finish
# ---------------------------------------------------------------------------

class TestFinish:
    def shown(self, size=(80, 24), share=SHARE, **options):
        cassette = day(14)
        cassette.phases[1].groups[0].exercises[0].sets[2].actual_reps = 7
        options = {"seconds": 2292, "post": POSTING, **options}
        return frame(
            build_finish_panel(cassette, share, **options), cassette, (-1, -1), size,
            mood=Mood.FINISHED,
        )

    def text(self, *args, **options) -> str:
        return "\n".join(rows_of(self.shown(*args, **options)))

    def test_the_numbers(self):
        text = self.text(versus="3m 08s faster", bar=("115", "120 lb"))
        for words in ("Workout complete", "14/14 sets", "1 short", "vs last time  3m 08s faster",
                      "Rep's bar     115 → 120 lb"):
            assert words in text

    def test_best_is_the_lift_that_beat_its_target_by_most(self):
        cassette = day(14)
        cassette.phases[1].groups[1].exercises[0].sets[2].actual_reps = 15
        cassette.phases[0].groups[0].exercises[0].sets[0].actual_reps = 13
        assert build_finish_panel(cassette, "", seconds=60).best == "Lateral Raise  12  12  15"
        assert build_finish_panel(day(14), "", seconds=60).best == ""
        assert build_finish_panel(day(), "", seconds=60).best == ""

    @pytest.mark.parametrize("state", POST_STATES)
    @pytest.mark.parametrize("size", SIZES)
    def test_every_posting_state_is_said_in_words(self, state, size):
        post = PostStatus(state, "#training", 5, "Could not reach chat.example.com")
        words = post.words
        text = self.text(size, post=post)
        assert words in text
        assert "Could not reach chat.example.com" in text
        for key, what in post.hints:
            assert f"{key} {what}" in text

    def test_no_edit_while_the_request_is_on_its_way(self):
        for state in POST_STATES:
            keys = [key for key, _ in PostStatus(state).hints]
            assert keys[0] == "Enter" and "c" in keys
            assert ("e" in keys) == (state != "sending")

    def test_copied_replaces_the_state_for_a_moment(self):
        text = self.text(copied=True)
        assert "Copied" in text and "Posting to" not in text

    def test_the_log_appears_line_by_line(self):
        seen = [
            sum(line in self.text(age=age) for line in SHARE.splitlines())
            for age in (0.0, 0.19, 0.2, 0.32, 0.44, 1.2)
        ]
        assert seen == [0, 0, 1, 2, 3, 3]

    def test_nothing_moves_while_it_appears(self):
        def boxes(age):
            return [i for i, line in enumerate(rows_of(self.shown(age=age))) if "╭" in line]
        assert boxes(0.0) == boxes(0.3) == boxes(5.0)

    def test_the_time_counts_up_and_the_bar_changes_at_lockout(self):
        panel = build_finish_panel(day(14), SHARE, seconds=2292, bar=("115", "120 lb"), age=0.0)
        assert panel._time() == "0:00"
        assert replace(panel, age=0.8)._time() == "38:12"
        assert "115 lb" in panel._remarks()[-1].plain
        assert "115 → 120 lb" in replace(panel, age=1.1)._remarks()[-1].plain

    def test_a_long_log_is_cut_on_screen_only(self):
        share = "\n".join(f"Lift {i:<20} 3x9" for i in range(30))
        text = self.text(share=share)
        assert "… 23 more lines" in text
        panel = build_finish_panel(day(14), share, seconds=60)
        assert "\n".join(panel.share_lines) == share

    def test_values_are_brighter_than_their_labels(self):
        shown = self.shown(versus="3m 08s faster")
        assert MUTED in " ".join(styles_of(shown, "vs last time"))
        assert MUTED not in " ".join(styles_of(shown, "3m 08s faster"))


@pytest.mark.parametrize("args,line", [
    ((2292, 2480, 120, 118), "3m 08s faster  •  2 more reps"),
    ((2480, 2292, 118, 119), "3m 08s slower  •  1 fewer rep"),
    ((2292, 0, 120, 118), "2 more reps"),
    ((2292, 2480), "3m 08s faster"),
    ((0, 2480, 0, 118), ""),
    ((60, 60, 5, 5), ""),
])
def test_versus_line_says_only_what_is_known(args, line):
    assert versus_line(*args) == line


@pytest.mark.parametrize("load,parts", [
    ("45 lbs", ("45", "lbs")), ("24kg", ("24", "kg")), ("62.5 kg", ("62.5", "kg")),
    (" 45 ", ("45", "")), ("100 LB", ("100", "LB")),
    ("", None), ("BW", None), ("40 left, 35 right", None), ("2x24kg", None), ("~45 lbs", None),
    ("45 lbs each", None), (".5 kg", None), ("70.", None), ("12345 lb", None), ("٧٠ kg", None),
])
def test_plain_load(load, parts):
    assert plain_load(load) == parts


# ---------------------------------------------------------------------------
# Progress line
# ---------------------------------------------------------------------------

class TestProgressLine:
    def line(self, width=80, done=5, **options) -> str:
        return build_progress_bar(day(done)).data.line(width, **options).plain

    def test_one_segment_per_set_and_the_volume_last(self):
        line = self.line(position=(1, 0), slot=(2, 0))
        track, rest = line[:line.index("5/14")], line[line.index("5/14"):]
        assert [len(group) for group in track.split()] == [2, 4, 6, 12, 4]
        assert rest.startswith("5/14 sets (36%)  ETA: ")
        assert rest.endswith("🔊 70%  m - +")

    def test_muted(self):
        audio.settings.muted = True
        assert self.line().endswith("🔇 muted  m - +")

    def test_skipped_groups_look_different(self):
        cassette = day(3)
        groups_of(cassette)[0].skipped = True
        assert "┄" in build_progress_bar(cassette).data.line(80).plain

    @pytest.mark.parametrize("width", range(1, 130, 3))
    def test_never_wider_and_the_volume_is_the_last_to_go(self, width):
        line = build_progress_bar(day(5)).data.line(width)
        assert line.cell_len <= width
        if width >= 20:
            assert "🔊 70%" in line.plain

    def test_a_workout_with_more_sets_than_cells(self, straight_cassette):
        cassette = load_cassette_from_dict(straight_cassette(rounds=60))
        for r in range(30):
            complete_round(cassette.phases[0].groups[0], r)
        line = build_progress_bar(cassette).data.line(50).plain
        assert "30/60 sets" in line
        assert line.count("━") > 0 and line.count("─") > 0

    def test_only_the_volume_without_a_workout(self):
        assert build_idle_progress().data.line(40).plain.strip() == "🔊 70%  m - +"

    def test_the_landed_set_is_lit(self):
        cassette = day(5)
        shown = frame(build_set_panel(groups_of(cassette)[0], 2, 0), cassette, flash=(1, 0, 1, 0))
        assert any(HOT in style for style in styles_of(shown, "━"))


# ---------------------------------------------------------------------------
# Summary table
# ---------------------------------------------------------------------------

def test_a_session_left_open_is_not_a_time_to_beat():
    """Hours of wall clock with no believable active time give no delta."""
    now = {"title": "Day", "timestamp": "2026-01-05T10:00:00", "duration_seconds": 2400,
           "active_seconds": 2400, "exercises": []}
    before = {"title": "Day", "timestamp": "2026-01-02T10:00:00", "duration_seconds": 50_000,
              "exercises": []}
    text = render_to_text(build_summary_table(now, before))
    assert "40m 00s" in text
    assert "vs last (2026-01-02)" in text
    assert not any("40m 00s" in line and "-" in line for line in text.splitlines())


def test_titles_with_emoji_codes_are_literal():
    assert ":fire:" in render_to_text(Text("") + ui.text("Day :fire:"))
