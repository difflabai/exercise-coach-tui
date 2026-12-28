"""Tests for Rep, the ASCII buddy coach (recommendations §2, PR A).

Covers: the geometry of every drawing and of the rendered block, movements
matched to exercise names and their tempo, idle life (blinks, surprises), the
five reactions, the rotation of his lines, the gear he earns, buddy_panel frame
cycling/rotation at explicit frame times (no clock needed), panel snapshot
substrings via Console(record=True)/export_text, narrow-width collapse, per-screen mood
selection (screens driven headlessly with a fake clock + scripted keys), the
transient celebration window stamped by the player, caption-to-speech-bubble
routing (and the classic caption row when the buddy is off or no mood is
passed), and --no-buddy/--buddy persistence via config.toml.
"""

from io import StringIO

import pytest
from rich.cells import cell_len
from rich.console import Console
from rich.live import Live
from rich.panel import Panel

from exercise_coach import audio, buddy, cli, rep_art, screens, tts, ui
from exercise_coach import settings as user_settings
from exercise_coach.buddy import (
    BuddyProfile,
    Mood,
    bar_weight,
    buddy_panel,
    current_reaction,
    movement_for,
    pose_name,
    react,
)
from exercise_coach.cassette import load_cassette_from_dict
from exercise_coach.events import Event

# Distinctive art tokens per mood/frame set (all frames of a set contain them).
READY_FACE = "(•‿•)"
WORKING_FACE = "(ง"
HOLD_CALM_FACE = "(¬_¬"
HOLD_TREMBLE_FACE = "(>_<)"
REST_ASLEEP_FACE = "(－ω－)"
REST_AWAKE_FACE = "(o_o)"
OVERTIME_FACE = "(ಠ_ಠ)"
CELEBRATE_FACE = "\\(^o^)"
PAUSED_FACE = "(‑_‑)"


def render_to_text(renderable, width: int = 100) -> str:
    console = Console(file=StringIO(), record=True, width=width)
    console.print(renderable)
    return console.export_text()


class Clock:
    """Inline now/sleep pair; sleep just advances the fake clock."""

    def __init__(self, start: float = 1_000_000.0) -> None:
        self.t = start

    def now(self) -> float:
        return self.t

    def sleep(self, secs: float) -> None:
        self.t += secs


def make_live(width: int = 100) -> Live:
    # Not started: live.update() just stores the frame for inspection.
    return Live(console=Console(file=StringIO(), force_terminal=True, width=width, height=50))


def last_frame(live: Live, width: int = 100) -> str:
    return render_to_text(live.renderable, width)


def scripted(*keys: str):
    queue = list(keys)
    return lambda: queue.pop(0) if queue else ""


# ---------------------------------------------------------------------------
# buddy_panel: frames, rotation, intensity, narrow collapse
# ---------------------------------------------------------------------------

class TestBuddyPanel:
    def test_snapshot_contains_title_art_and_speech(self):
        text = render_to_text(buddy_panel(Mood.READY, 0.0, "Next up: RDLs!"), width=40)
        assert "Rep" in text
        assert READY_FACE in text
        assert "“Next up: RDLs!”" in text

    def test_silent_buddy_falls_back_to_encouragement(self):
        text = render_to_text(buddy_panel(Mood.WORKING, 0.0))
        assert "“Make every rep count!”" in text

    def test_frames_cycle_and_wrap(self):
        f0 = render_to_text(buddy_panel(Mood.WORKING, 0.0))
        f1 = render_to_text(buddy_panel(Mood.WORKING, 0.5))
        assert f0 != f1  # 2 fps: half a second flips the frame
        assert render_to_text(buddy_panel(Mood.WORKING, 1.0)) == f0  # wraps around

    def test_output_is_deterministic(self):
        a = render_to_text(buddy_panel(Mood.RESTING, 123.4, intensity=30.0))
        b = render_to_text(buddy_panel(Mood.RESTING, 123.4, intensity=30.0))
        assert a == b

    def test_encouragement_rotates_over_time(self):
        # Frame index is identical at t=0 and t=8 (int(t*2) both even) —
        # only the rotated encouragement line differs.
        f0 = render_to_text(buddy_panel(Mood.PAUSED, 0.0))
        f8 = render_to_text(buddy_panel(Mood.PAUSED, 8.0))
        assert f0 != f8
        assert "“Paused. I'll wait.”" in f0
        assert "“Take your time.”" in f8

    def test_holding_trembles_near_the_end(self):
        calm = render_to_text(buddy_panel(Mood.HOLDING, 0.0, intensity=0.2))
        tense = render_to_text(buddy_panel(Mood.HOLDING, 0.0, intensity=0.95))
        assert HOLD_CALM_FACE in calm
        assert HOLD_TREMBLE_FACE not in calm
        assert HOLD_TREMBLE_FACE in tense

    def test_resting_wakes_up_with_ten_seconds_left(self):
        asleep = render_to_text(buddy_panel(Mood.RESTING, 0.0, intensity=45.0))
        awake = render_to_text(buddy_panel(Mood.RESTING, 0.0, intensity=8.0))
        assert REST_ASLEEP_FACE in asleep
        assert "zzz" in asleep.lower()
        assert REST_AWAKE_FACE in awake
        assert "zz" not in awake.lower()

    def test_overtime_taps_faster_per_nag(self):
        # At the base 2 fps a quarter second stays on frame 0; at nag level 4
        # (2 + 4 = 6 fps) it has already flipped.
        base = render_to_text(buddy_panel(Mood.OVERTIME, 0.0, intensity=0.0))
        assert render_to_text(buddy_panel(Mood.OVERTIME, 0.25, intensity=0.0)) == base
        assert render_to_text(buddy_panel(Mood.OVERTIME, 0.25, intensity=4.0)) != base

    def test_narrow_width_collapses_to_title_face(self):
        text = render_to_text(
            buddy_panel(Mood.RESTING, 0.0, "Shake it out.", intensity=60.0, width=50),
            width=50,
        )
        assert REST_ASLEEP_FACE in text          # face moved into the title
        assert "“Shake it out.”" in text         # body keeps only the speech line
        assert "_/" not in text                  # no art body
        assert len(text.strip().splitlines()) <= 4

    def test_wide_width_keeps_the_art(self):
        text = render_to_text(buddy_panel(Mood.WORKING, 0.0, width=80))
        assert WORKING_FACE in text


# ---------------------------------------------------------------------------
# Drawings: every frame has one size, so nothing jitters
# ---------------------------------------------------------------------------

GEAR = [(0, 0), (10, 1), (20, 2), (25, 3), (50, 4), (100, 5), (150, 5), (900, 60)]


def poses_over(mood: Mood, seconds: float, step: float = 0.05, **options) -> list[str]:
    """The drawings of `mood` in order, without immediate repeats."""
    poses: list[str] = []
    for i in range(round(seconds / step)):
        pose = pose_name(mood, i * step, **options)
        if poses[-1:] != [pose]:
            poses.append(pose)
    return poses


def block_rows(panel) -> list[str]:
    return panel.plain.split("\n")


class TestDrawings:
    @pytest.mark.parametrize("pose", rep_art.POSES)
    def test_every_drawing_is_the_same_size(self, pose):
        figure = rep_art.POSES[pose]
        assert len(figure) == rep_art.ART_ROWS - 1
        # Measured unpadded: art() would silently crop a row that is too wide.
        assert max(cell_len(row) for row in figure) <= rep_art.ART_WIDTH
        for sessions, weeks in GEAR:
            rows = rep_art.art(pose, sessions, weeks)
            assert len(rows) == rep_art.ART_ROWS
            assert {cell_len(row) for row in rows} == {rep_art.ART_WIDTH}

    @pytest.mark.parametrize("pose", rep_art.POSES)
    def test_gear_covers_nothing_he_had(self, pose):
        plain, dressed = rep_art.art(pose), rep_art.art(pose, sessions=150)
        for before, after in zip(plain[:-1], dressed[:-1], strict=True):
            for old, new in zip(before, after, strict=True):
                assert old in (" ", new) or (old, new) == ("o", "█")

    @pytest.mark.parametrize("mood", Mood)
    @pytest.mark.parametrize("height", [13, 16, 21])
    def test_block_is_exactly_height_by_width_and_stands_on_its_floor(self, mood, height):
        long = "Next up: " + "a very long authored cassette line " * 12
        for speech in ("", "Go.", long):
            for i in range(60):
                panel = buddy_panel(mood, i * 0.7, speech, height=height,
                                    intensity=i / 20, profile=BuddyProfile(60, 3))
                rows = block_rows(panel)
                assert len(rows) == height
                assert {cell_len(row) for row in rows} == {buddy.REP_WIDTH}
                assert " Rep " in rows[-1]

    @pytest.mark.parametrize("height", [1, 3, 7, 8])
    def test_a_short_block_keeps_its_size_and_floor(self, height):
        rows = block_rows(buddy_panel(Mood.READY, 0.0, "Hello there.", height=height))
        assert len(rows) == height
        assert " Rep " in rows[-1]

    def test_speech_sits_right_above_the_drawing_and_never_moves_it(self):
        short = block_rows(buddy_panel(Mood.PAUSED, 0.0, "Go."))
        long = block_rows(buddy_panel(Mood.PAUSED, 0.0, "Straight into calves. Full stretch."))
        assert short[-7:] == long[-7:]
        assert short[-8].strip() == "“Go.”"
        assert long[-9].strip() == "“Straight into calves."
        assert long[-8].strip() == "Full stretch.”"

    def test_speech_carries_no_escape_sequences(self):
        block = buddy_panel(Mood.READY, 0.0, "Row\x1b[2J now").plain
        assert "\x1b" not in block and "Row [2J" in block

    def test_speech_that_does_not_fit_is_cut_with_an_ellipsis(self):
        rows = block_rows(buddy_panel(Mood.READY, 0.0, "word " * 100, height=10))
        assert [row.strip()[-2:] for row in rows[:3]] == ["rd", "rd", "…”"]

    def test_unbroken_and_wide_speech_still_fits(self):
        for speech in ("x" * 90, "深蹲" * 40):
            rows = block_rows(buddy_panel(Mood.READY, 0.0, speech))
            assert {cell_len(row) for row in rows} == {buddy.REP_WIDTH}

    @pytest.mark.parametrize("mood", Mood)
    def test_collapsed_form_is_one_row_that_fits(self, mood):
        for width in (12, 30, 59):
            for i in range(80):
                line = buddy_panel(mood, i * 0.31, "A line longer than this pane." * 3,
                                   intensity=i / 8, width=width)
                assert "\n" not in line.plain
                assert cell_len(line.plain) <= width

    @pytest.mark.parametrize("pose", rep_art.POSES)
    def test_every_drawing_has_a_face_for_the_collapsed_form(self, pose):
        assert "(" in buddy._mini_face(pose)

    def test_compact_collapses_on_a_wide_terminal(self):
        line = buddy_panel(Mood.RESTING, 0.0, "Shake it out.", intensity=60.0,
                           width=120, compact=True)
        assert line.plain == " Rep (－ω－) zzz  “Shake it out.”"


# ---------------------------------------------------------------------------
# Movements
# ---------------------------------------------------------------------------

class TestMovements:
    @pytest.mark.parametrize("name, lift", [
        ("Goblet Squat", "squat"), ("Walking Lunge", "squat"), ("Leg Press", "squat"),
        ("Step-Ups", "squat"), ("Bulgarian Split Squat", "squat"), ("Overhead Squat", "squat"),
        ("DB RDL", "hinge"), ("Romanian Deadlift", "hinge"), ("Kettlebell Swings", "hinge"),
        ("Hip Thrust", "hinge"), ("Good Morning", "hinge"), ("Power Clean", "hinge"),
        ("Barbell Row", "row"), ("Bench-Supported Row", "row"), ("Rows", "row"),
        ("Bench Press", "bench"), ("Incline DB Bench", "bench"), ("Floor Press", "bench"),
        ("Push-ups", "push"), ("Press Ups", "push"), ("Bench Dips", "push"),
        ("Overhead Press", "press"), ("OHP", "press"), ("Push Press", "press"),
        ("Pull-ups", "pull"), ("Chin Up", "pull"), ("Lat Pulldown", "pull"),
        ("Lateral Raise", "raise"), ("Reverse Flyes", "raise"), ("Band Pull-Aparts", "raise"),
        ("Jumping Jacks", "raise"), ("Standing Calf Raise", "calf"),
        ("Hammer Curl", "curl"), ("Leg Curls", "curl"),
        ("Crunches", "crunch"), ("Sit-ups", "crunch"), ("Hanging Leg Raise", "crunch"),
        ("Farmer's Carry", "carry"), ("Leg Swings", "march"), ("Easy Walk", "march"),
        ("Mystery Machine", "curl"), ("", "curl"),
    ])
    def test_lift_is_matched_by_name(self, name, lift):
        assert movement_for(name).lift == lift
        assert movement_for(name.upper()).lift == lift

    @pytest.mark.parametrize("name, hold", [
        ("Side Plank", "plank"), ("L-Sit", "plank"), ("Dead Hang", "hang"),
        ("Wall Sit", "sit"), ("Wall-Sit", "sit"), ("Goblet Squat Hold", "sit"),
        ("Hamstring Stretch", "stretch"), ("Farmer's Carry", "loaded"),
        ("Mystery Machine", "still"),
    ])
    def test_hold_is_matched_by_name(self, name, hold):
        movement = movement_for(name)
        assert pose_name(Mood.HOLDING, 3.0, movement=movement, intensity=0.2) == hold

    @pytest.mark.parametrize("hold", rep_art.HOLDS)
    def test_holds_are_motionless_until_they_tremble(self, hold):
        movement = buddy.Movement("curl", hold, (1.0, 1.0, 1.0, 1.0))
        assert poses_over(Mood.HOLDING, 60, intensity=0.5, movement=movement) == [hold]
        assert poses_over(Mood.HOLDING, 1, intensity=0.8, movement=movement) == [
            f"{hold}T0", f"{hold}T1", f"{hold}T0", f"{hold}T1"]

    @pytest.mark.parametrize("lift", rep_art.LIFTS)
    def test_a_lift_steps_frame_by_frame_and_loops_without_a_jump(self, lift):
        strip = rep_art.LIFTS[lift]
        movement = buddy.Movement(lift, "still", strip.seconds)
        bout = sum(strip.seconds) * buddy.REPS_PER_BOUT + buddy.BREATH
        poses = poses_over(Mood.WORKING, bout * 2, step=0.02, movement=movement)
        assert poses[0] == strip.poses[-1 if strip.from_top else 0]
        assert set(poses) == set(strip.poses)
        order = [strip.poses.index(pose) for pose in poses]
        assert {abs(a - b) for a, b in zip(order, order[1:], strict=False)} == {1}

    def test_he_starts_at_the_start_of_a_rep_when_the_screen_opens(self):
        squat = movement_for("Goblet Squat")
        for opened in (0.0, 17.3, 1_000_003.9):
            assert pose_name(Mood.WORKING, opened, movement=squat, since=opened) == "squat2"
            assert pose_name(Mood.WORKING, opened + 0.36 + 1.4, movement=squat,
                             since=opened) == "squat0"

    def test_a_clock_behind_the_screen_start_does_not_break_him(self):
        assert pose_name(Mood.WORKING, 5.0, movement=movement_for("Row"), since=9.0) == "hinge0"

    @pytest.mark.parametrize("tempo, seconds", [
        (None, (0.9, 0.35, 1.4, 0.3)),
        ("controlled", (0.9, 0.35, 1.4, 0.3)),
        ("3s eccentric", (0.9, 0.35, 3.0, 0.3)),
        ("3-second negative", (0.9, 0.35, 3.0, 0.3)),
        ("2s down, 1s pause, 1s up", (1.0, 0.35, 2.0, 1.0)),
        ("2s pause at the top", (0.9, 2.0, 1.4, 0.3)),
        ("1.5s hold at bottom", (0.9, 0.35, 1.4, 1.5)),
        ("3-1-2-0", (2.0, 0.15, 3.0, 1.0)),
        ("31X1", (0.9, 1.0, 3.0, 1.0)),
        ("30s eccentric", (0.9, 0.35, 8.0, 0.3)),
    ])
    def test_tempo_sets_the_parts_of_a_rep(self, tempo, seconds):
        assert movement_for("Goblet Squat", tempo).seconds == seconds

    def test_a_slow_eccentric_makes_his_lowering_slow(self):
        curl = movement_for("Hammer Curl", "3s eccentric")
        up, top, *_ = curl.seconds
        lowering = [
            pose_name(Mood.WORKING, up + top + 0.01 + t, movement=curl) for t in (0.0, 1.5, 2.9)
        ]
        assert lowering == ["mid", "rack", "curl0"]


# ---------------------------------------------------------------------------
# Idle life
# ---------------------------------------------------------------------------

class TestIdleLife:
    def test_setup_waves_hello_then_stands(self):
        assert poses_over(Mood.READY, 3.0, since=0.0) == ["waveA", "waveB"] * 4 + ["stand"]

    def test_countdown_stands_still(self):
        assert poses_over(Mood.READY, 60.0, intensity=1.0) == ["stand"]

    def test_he_blinks_at_uneven_moments(self):
        starts = [
            i / 100 for i in range(1600)
            if pose_name(Mood.ASKING, i / 100) == "askBlink"
            and pose_name(Mood.ASKING, (i - 1) / 100) == "ask"
        ]
        gaps = [round(b - a, 1) for a, b in zip(starts, starts[1:], strict=False)]
        assert len(starts) == 4
        assert len(set(gaps)) == len(gaps)

    def test_surprises_take_turns_and_are_brief(self):
        for mood, surprises in {
            Mood.READY: {"lookL", "lookR", "flex", "yawn"},
            Mood.RESTING: {"dreamA", "dreamB", "peek"},
            Mood.PAUSED: {"teaA", "teaB"},
            Mood.WATCHING: {"mailWave"},
        }.items():
            seen = [pose_name(mood, i / 10, intensity=0 if mood is Mood.READY else 90, since=0.0)
                    for i in range(1200)]
            assert surprises <= set(seen)
            assert sum(pose in surprises for pose in seen) < len(seen) * 0.12
            assert not surprises & set(seen[:150])  # never on a screen that just opened

    def test_screens_open_on_different_surprises(self):
        dreams = pose_name(Mood.RESTING, 139.0, intensity=60.0, since=100.0)
        peeks = pose_name(Mood.RESTING, 340.5, intensity=60.0, since=301.0)
        assert (dreams, peeks) == ("dreamB", "peek")

    def test_rest_goes_from_dozing_to_waking_to_holding_his_bar(self):
        assert pose_name(Mood.RESTING, 0.0, intensity=10.1) == "dozeA"
        assert pose_name(Mood.RESTING, 0.0, intensity=10.0) == "wakeA"
        assert pose_name(Mood.RESTING, 0.0, intensity=5.0) == "armed"

    def test_overtime_checks_his_watch_from_the_second_nag_and_taps_no_faster_than_six(self):
        assert poses_over(Mood.OVERTIME, 1.0, intensity=1.0)[:2] == ["tapA", "tapB"]
        assert poses_over(Mood.OVERTIME, 1.0, intensity=2.0)[:2] == ["watchA", "watchB"]
        fastest = poses_over(Mood.OVERTIME, 2.0, step=0.01, intensity=4.0)
        assert poses_over(Mood.OVERTIME, 2.0, step=0.01, intensity=40.0) == fastest

    def test_finish_locks_out_his_bar_then_waves(self):
        assert poses_over(Mood.FINISHED, 6.0, since=0.0) == [
            "lift0", "lift1", "lift2", "bye", "rested"]

    def test_watching_and_found(self):
        assert poses_over(Mood.WATCHING, 6.0, step=0.5) == ["mailA", "mailB", "mailA", "mailC"]
        assert poses_over(Mood.FOUND, 30.0) == ["found"]

    @pytest.mark.parametrize("mood", Mood)
    def test_same_pose_name_means_same_figure(self, mood):
        """Callers skip a repaint when the name has not changed."""
        figures: dict[str, list[str]] = {}
        for i in range(400):
            rows = block_rows(buddy_panel(mood, i * 0.13, "Same.", intensity=20.0))[-7:]
            assert figures.setdefault(pose_name(mood, i * 0.13, intensity=20.0), rows) == rows


# ---------------------------------------------------------------------------
# Reactions
# ---------------------------------------------------------------------------

class TestReactions:
    def played(self, kind: str) -> list[str]:
        react(kind, 0.0)
        return [pose for pose in poses_over(Mood.RESTING, 4.0, step=0.01, intensity=60.0)
                if not pose.startswith("doze")]

    def test_each_kind_has_its_own_moves(self):
        assert self.played("set") == ["crouch", "air", "land"]
        assert self.played("group") == ["crouch", "air", "crouch", "air", "land"]
        assert self.played("beat") == ["crouch", "high", "crouch", "sparkA", "sparkB", "land"]
        assert self.played("fail") == ["nodA", "nodB", "nodC"]
        assert self.played("session") == ["lift0", "lift1", "lift2"]

    @pytest.mark.parametrize("kind", ["set", "group", "beat", "fail", "session"])
    def test_current_reaction_covers_the_window(self, kind):
        react(kind, 1000.0)
        assert current_reaction(999.9) is None
        assert current_reaction(1000.0) == kind
        assert current_reaction(1001.9) == kind
        assert current_reaction(1003.0) is None

    def test_duration_can_be_given(self):
        react("fail", 1000.0, 5.0)
        assert current_reaction(1004.9) == "fail"
        assert current_reaction(1005.0) is None

    def test_only_a_set_that_ended_short_is_no_celebration(self):
        for kind in ("set", "group", "beat", "session"):
            react(kind, 1000.0)
            assert buddy.celebrating(1000.0)
        react("fail", 1000.0)
        assert not buddy.celebrating(1000.0)

    def test_celebrate_is_the_set_reaction(self):
        buddy.celebrate(1000.0)
        assert current_reaction(1000.0) == "set"

    @pytest.mark.parametrize("mood", [Mood.WORKING, Mood.HOLDING])
    def test_he_is_back_on_the_lift_early(self, mood):
        react("set", 1000.0)
        assert pose_name(mood, 1001.1) == "land"
        assert pose_name(mood, 1001.25) != "land"
        assert pose_name(Mood.READY, 1001.25) == "land"

    @pytest.mark.parametrize("news", ["beat", "fail"])
    def test_finishing_the_lift_does_not_talk_over_its_last_set(self, news):
        react(news, 1000.0)
        react("group", 1000.0)
        assert current_reaction(1000.5) == news
        react("group", 1010.0)
        assert current_reaction(1010.5) == "group"

    def test_the_next_set_replaces_the_reaction(self):
        react("fail", 1000.0)
        react("set", 1000.4)
        assert current_reaction(1000.5) == "set"

    def test_what_the_coach_says_comes_before_the_reaction_line(self):
        react("beat", 0.0)
        line = buddy._REACTION_LINES["beat"][0]
        assert line in " ".join(render_to_text(buddy_panel(Mood.RESTING, 0.5)).split())
        spoken = render_to_text(buddy_panel(Mood.RESTING, 0.5, "Two left."))
        assert "“Two left.”" in spoken
        assert pose_name(Mood.RESTING, 0.5) == "high"


# ---------------------------------------------------------------------------
# Lines
# ---------------------------------------------------------------------------

class TestLines:
    HOUR = 3600

    def spoken(self, panel) -> str:
        return " ".join("".join(block_rows(panel)[:-7]).split())

    @pytest.mark.parametrize("mood, intensity", [
        (Mood.READY, 0.0), (Mood.WORKING, 0.0), (Mood.HOLDING, 0.5),
        (Mood.RESTING, 60.0), (Mood.RESTING, 8.0), (Mood.OVERTIME, 0.0),
    ])
    @pytest.mark.parametrize("start", [0, 1_000_000, 1_700_000_123])
    def test_no_line_comes_back_within_an_hour(self, mood, intensity, start):
        shown: list[str] = []
        for t in range(start, start + self.HOUR, 5):
            line = buddy._encouragement(mood, t, intensity)
            if shown[-1:] != [line]:
                shown.append(line)
        assert len(shown) >= 20
        assert len(set(shown)) == len(shown)

    @pytest.mark.parametrize("kind, times", [
        ("set", 28), ("group", 10), ("beat", 10), ("fail", 10)])
    def test_reaction_lines_do_not_repeat_within_a_session(self, kind, times):
        lines = []
        for i in range(times):
            now = 500_000.0 + i * 47
            react(kind, now)
            lines.append(self.spoken(buddy_panel(Mood.RESTING, now, intensity=60.0)))
        assert len(set(lines)) == times

    def test_another_day_starts_with_another_line(self):
        openers = []
        for day in range(5):
            buddy.reset()
            react("set", day * 86_400.0)
            openers.append(self.spoken(buddy_panel(Mood.RESTING, day * 86_400.0)))
        assert len(set(openers)) == 5

    def test_finish_line_stays_when_the_reaction_ends(self):
        react("session", 1000.0)
        during = self.spoken(buddy_panel(Mood.FINISHED, 1001.0, since=1000.0))
        assert self.spoken(buddy_panel(Mood.FINISHED, 1009.0, since=1000.0)) == during

    def test_no_line_belongs_to_two_moments(self):
        pools = [pool.lines for pool in buddy._POOLS.values()]
        pools += [buddy._WAKING.lines, *buddy._REACTION_LINES.values()]
        lines = [line for pool in pools for line in pool]
        assert len(set(lines)) == len(lines)

    def test_every_line_takes_at_most_two_rows(self):
        pools = [*(pool.lines for pool in buddy._POOLS.values()), buddy._WAKING.lines,
                 *buddy._REACTION_LINES.values()]
        for line in (line for pool in pools for line in pool):
            assert len(buddy._wrap(f"“{line}”", 24, 9)) <= 2, line

    def test_ending_short_gets_respect(self):
        banned = ("almost", "only", "just", "next time", "fail", "sorry", "unlucky")
        for line in buddy._REACTION_LINES["fail"]:
            assert not [word for word in banned if word in line.lower()], line


# ---------------------------------------------------------------------------
# Gear
# ---------------------------------------------------------------------------

class TestGear:
    def test_a_new_lifter_has_plain_gear(self):
        assert buddy_panel(Mood.READY, 3.0).plain == buddy_panel(
            Mood.READY, 3.0, profile=BuddyProfile()).plain
        assert rep_art.art("stand")[1].strip() == ""
        assert rep_art.art("stand")[-1] == "───── Rep ─────"

    def test_plates_grow_with_sessions_on_every_bar(self):
        ends = [rep_art.art("armed", n)[3].strip()[0] for n in (0, 9, 10, 25, 50, 99, 100, 500)]
        assert ends == ["o", "o", "O", "8", "@", "@", "█", "█"]
        assert rep_art.art("dreamB", 25)[1].strip() == "8==8"
        assert rep_art.art("mid", 25)[2].strip() == "8=(ง'-')ง=8"

    def test_a_hat_between_lifts_and_none_during(self):
        profile = BuddyProfile(sessions=20)
        assert ".-." in buddy_panel(Mood.RESTING, 0.0, intensity=60.0, profile=profile).plain
        squat = movement_for("Goblet Squat")
        assert ".-." not in buddy_panel(
            Mood.WORKING, 0.0, profile=profile, movement=squat).plain

    def test_the_hat_stays_on_through_a_whole_idle_loop(self):
        for mood in (Mood.READY, Mood.RESTING, Mood.PAUSED, Mood.WATCHING, Mood.OVERTIME,
                     Mood.ASKING, Mood.FOUND):
            for pose in poses_over(mood, 130.0, intensity=0 if mood is Mood.READY else 11):
                assert pose.removesuffix("Blink") in rep_art.HAT_POSES

    def test_weeks_in_a_row_relay_his_floor(self):
        floors = [rep_art.floor(weeks) for weeks in (0, 1, 3, 5, 40)]
        assert floors == [
            "───── Rep ─────", "────━ Rep ━────", "──━━━ Rep ━━━──",
            "━━━━━ Rep ━━━━━", "━━━━━ Rep ━━━━━"]

    def test_his_bar_never_gets_lighter(self):
        assert [bar_weight(n) for n in (0, 1, 15)] == ["45 lb", "50 lb", "120 lb"]
        assert [bar_weight(n, "kg") for n in (0, 1, 2)] == ["20 kg", "22.5 kg", "25 kg"]


# ---------------------------------------------------------------------------
# Mood selection per screen (driven headlessly; last rendered frame inspected)
# ---------------------------------------------------------------------------

class TestScreenMoods:
    """Each screen routes its mood into render_layout; the buddy's face in
    the captured last frame identifies the mood that was rendered."""

    def _straight(self, straight_cassette, **kw):
        return load_cassette_from_dict(straight_cassette(**kw))

    def test_transition_screen_is_ready(self, straight_cassette, no_audio):
        cassette = self._straight(straight_cassette)
        live, clock = make_live(), Clock()
        screens.transition_screen(
            live, cassette, 0, 0, cassette.phases[0].groups[0],
            now=clock.now, read_key=scripted("enter"), sleep=clock.sleep,
        )
        assert READY_FACE in last_frame(live)

    def test_context_screen_is_ready(self, straight_cassette, no_audio):
        cassette = self._straight(straight_cassette)
        live, clock = make_live(), Clock()
        screens.context_screen(
            live, cassette, "Dead Hangs", "Accumulate 2 minutes.",
            now=clock.now, read_key=scripted("enter"), sleep=clock.sleep,
        )
        assert READY_FACE in last_frame(live)

    def test_rep_set_screen_is_working(self, straight_cassette, no_audio):
        cassette = self._straight(straight_cassette)
        group = cassette.phases[0].groups[0]
        live, clock = make_live(), Clock()
        screens.rep_set_screen(
            live, cassette, 0, 0, group, group.exercises[0], 0, 0,
            now=clock.now, read_key=scripted("enter"), sleep=clock.sleep,
        )
        assert WORKING_FACE in last_frame(live)

    def test_rest_timer_dozes_far_from_the_end(self, straight_cassette, no_audio):
        cassette = self._straight(straight_cassette)
        live, clock = make_live(), Clock()
        screens.rest_timer(
            live, cassette, 0, 0, 60,
            now=clock.now, read_key=scripted("enter"), sleep=clock.sleep,
        )
        assert REST_ASLEEP_FACE in last_frame(live)

    def test_rest_timer_wakes_buddy_with_ten_seconds_left(self, straight_cassette, no_audio):
        cassette = self._straight(straight_cassette)
        live, clock = make_live(), Clock()
        screens.rest_timer(
            live, cassette, 0, 0, 8,
            now=clock.now, read_key=scripted("enter"), sleep=clock.sleep,
        )
        assert REST_AWAKE_FACE in last_frame(live)

    def test_rest_overtime_is_overtime(self, straight_cassette, no_audio):
        cassette = self._straight(straight_cassette)
        live, clock = make_live(), Clock()
        # 1s rest, then ~20s of empty reads -> deep overtime before Enter.
        keys = [""] * 80 + ["enter"]
        screens.rest_timer(
            live, cassette, 0, 0, 1,
            now=clock.now, read_key=lambda: keys.pop(0), sleep=clock.sleep,
        )
        assert OVERTIME_FACE in last_frame(live)

    def test_timed_hold_countdown_is_ready(self, timed_cassette, no_audio):
        cassette = load_cassette_from_dict(timed_cassette(rounds=1, seconds=3, cues=[[]]))
        group = cassette.phases[0].groups[0]
        live, clock = make_live(), Clock()
        ev, _ = screens.timed_hold(
            live, cassette, 0, 0, group, group.exercises[0], 0, 0,
            now=clock.now, read_key=scripted("s"), sleep=clock.sleep,
        )
        assert ev is Event.SKIP  # skipped during the countdown
        assert READY_FACE in last_frame(live)

    def test_timed_hold_trembles_near_the_end(self, timed_cassette, no_audio):
        cassette = load_cassette_from_dict(timed_cassette(rounds=1, seconds=3, cues=[[]]))
        group = cassette.phases[0].groups[0]
        live, clock = make_live(), Clock()
        screens.timed_hold(
            live, cassette, 0, 0, group, group.exercises[0], 0, 0,
            now=clock.now, read_key=scripted(), sleep=clock.sleep,
        )
        # The last rendered frame is moments before the hold completes:
        # elapsed fraction near 1.0 -> the trembling frame set.
        assert HOLD_TREMBLE_FACE in last_frame(live)

    def test_rest_overtime_intensity_follows_the_nag_count(
        self, straight_cassette, no_audio, monkeypatch,
    ):
        """The screen must wire state["nags"] into buddy_panel's intensity
        (the spec'd foot-tap speed-up per nag), not a constant."""
        seen: list[tuple[Mood, float]] = []
        real_buddy_panel = ui.buddy_panel

        def spy(mood, frame_time, speech="", *, intensity=0.0, **options):
            seen.append((mood, intensity))
            return real_buddy_panel(mood, frame_time, speech, intensity=intensity, **options)

        monkeypatch.setattr(ui, "buddy_panel", spy)
        cassette = self._straight(straight_cassette)
        live, clock = make_live(), Clock()
        # 1s rest, then ~20s of empty reads -> past the first 15s nag.
        keys = [""] * 80 + ["enter"]
        screens.rest_timer(
            live, cassette, 0, 0, 1,
            now=clock.now, read_key=lambda: keys.pop(0), sleep=clock.sleep,
        )
        overtime = [i for m, i in seen if m is Mood.OVERTIME]
        assert overtime
        assert overtime[0] == 0.0   # overtime just started: no nag yet
        assert overtime[-1] == 1.0  # ~19s in: one nag -> faster foot-taps

    def test_pause_screen_is_paused(self, straight_cassette, no_audio):
        cassette = self._straight(straight_cassette)
        live, clock = make_live(), Clock()
        screens.pause_screen(
            live, cassette, 0, 0,
            now=clock.now, read_key=scripted("enter"), sleep=clock.sleep,
        )
        assert PAUSED_FACE in last_frame(live)


# ---------------------------------------------------------------------------
# Celebration window
# ---------------------------------------------------------------------------

class TestCelebration:
    def test_window_is_transient(self):
        buddy.celebrate(1000.0)
        assert buddy.celebrating(1000.0)
        assert buddy.celebrating(1001.9)
        assert not buddy.celebrating(1002.0)

    def test_reset_clears_the_window(self):
        buddy.celebrate(1000.0)
        buddy.reset()
        assert not buddy.celebrating(1000.0)

    def test_player_stamps_celebration_at_set_complete(self, make_player, straight_cassette):
        harness = make_player(straight_cassette(rounds=1), keys=["enter", "enter"])
        harness.run()
        assert harness.player.is_complete()
        assert buddy.celebrating(harness.clock.now())

    def test_failed_set_does_not_celebrate(self, make_player, straight_cassette):
        # 'f' + reps + Enter reports a failed set; 'b' interrupts the rest at
        # the exact moment the (skipped) celebration window would be open.
        harness = make_player(
            straight_cassette(rounds=2), keys=["enter", "f", "5", "enter", "b"],
        )
        ev = harness.play_group()
        assert ev is Event.BACK
        set0 = harness.cassette.phases[0].groups[0].exercises[0].sets[0]
        assert set0.failure is True and set0.actual_reps == 5
        assert not buddy.celebrating(harness.clock.now())

    def test_render_layout_overrides_mood_while_celebrating(self, no_audio):
        buddy.celebrate(1_000_000.0)
        live = make_live()
        ui.render_layout(live, Panel("overview"), Panel("active"), "progress",
                         mood=Mood.WORKING, now=1_000_000.5)
        assert CELEBRATE_FACE in last_frame(live)

    def test_override_expires_back_to_the_screen_mood(self, no_audio):
        buddy.celebrate(1_000_000.0)
        live = make_live()
        ui.render_layout(live, Panel("overview"), Panel("active"), "progress",
                         mood=Mood.WORKING, now=1_000_002.5)
        text = last_frame(live)
        assert CELEBRATE_FACE not in text
        assert WORKING_FACE in text


# ---------------------------------------------------------------------------
# Caption routing: speech bubble vs the classic caption row
# ---------------------------------------------------------------------------

class TestCaptionRouting:
    def test_caption_renders_in_the_bubble_not_the_caption_row(self, no_audio):
        tts.say("Next up: squats")
        live = make_live()
        ui.render_layout(live, Panel("overview"), Panel("active"), "progress",
                         mood=Mood.WORKING, now=1_000_000.0)
        text = last_frame(live)
        assert "“Next up: squats”" in text
        assert "🗣" not in text  # no separate caption row in the buddy layout

    def test_expired_caption_falls_back_to_encouragement(self, no_audio, monkeypatch):
        tts.say("Next up: squats")
        # Age the caption past its display window: the bubble must drop it
        # and fall back to the rotating encouragement pool, not stick forever.
        monkeypatch.setattr(
            tts, "_caption_time", tts._caption_time - (tts.CAPTION_DURATION + 1.0),
        )
        live = make_live()
        ui.render_layout(live, Panel("overview"), Panel("active"), "progress",
                         mood=Mood.WORKING, now=1_000_000.0)
        text = last_frame(live)
        assert "Next up: squats" not in text
        assert "“Make every rep count!”" in text  # pool index 0 at this frame_time

    def test_disabled_buddy_keeps_the_caption_row(self, no_audio):
        user_settings.buddy_enabled = False
        tts.say("Next up: squats")
        live = make_live()
        ui.render_layout(live, Panel("overview"), Panel("active"), "progress",
                         mood=Mood.WORKING, now=1_000_000.0)
        text = last_frame(live)
        assert "🗣" in text
        assert "Next up: squats" in text
        assert WORKING_FACE not in text
        assert "Rep" not in text

    def test_no_mood_renders_the_classic_layout(self, no_audio):
        tts.say("hello")
        live = make_live()
        ui.render_layout(live, Panel("overview"), Panel("active"), "progress")
        text = last_frame(live)
        assert "🗣" in text
        assert "hello" in text
        assert "Rep" not in text


# ---------------------------------------------------------------------------
# Narrow-terminal layout: the buddy must never starve the active panel
# ---------------------------------------------------------------------------

class TestNarrowLayout:
    """Below COLLAPSE_WIDTH columns render_layout must not reserve a side
    column: the active panel keeps the full terminal width and the collapsed
    one-line buddy stacks underneath. Uses the real console width from the
    Live, so these also pin the width wiring into buddy_panel."""

    def test_narrow_console_keeps_the_active_panel_full_width(self, no_audio):
        live = make_live(width=50)
        ui.render_layout(live, Panel("overview"), Panel("active panel content here"),
                         "progress", mood=Mood.WORKING, now=0.0)
        text = last_frame(live, width=50)
        assert "active panel content here" in text  # one line — no side-column wrap
        assert "Rep (ง'-')ง" in text                # collapsed face in the title
        assert "o==" not in text                    # no 5-row dumbbell art body

    def test_very_narrow_console_still_renders_the_active_panel(self, no_audio):
        # At 30 columns the old fixed 30-col side column consumed the entire
        # width and the active panel was not rendered at all.
        live = make_live(width=30)
        ui.render_layout(live, Panel("overview"), Panel("Timer: 45s HOLD!"),
                         "progress", mood=Mood.HOLDING, mood_intensity=0.2, now=0.0)
        text = last_frame(live, width=30)
        assert "Timer: 45s HOLD!" in text
        assert "Rep (¬_¬)" in text

    def test_wide_console_keeps_the_side_by_side_art(self, no_audio):
        live = make_live(width=100)
        ui.render_layout(live, Panel("overview"), Panel("active"), "progress",
                         mood=Mood.WORKING, now=0.0)
        text = last_frame(live)
        assert "o==|==o" in text  # full art body in the 30-col side column


# ---------------------------------------------------------------------------
# --no-buddy / --buddy persistence
# ---------------------------------------------------------------------------

class TestBuddyPersistence:
    def test_no_buddy_flag_persists_without_clobbering_volume(
        self, isolated_state, monkeypatch, capsys,
    ):
        audio.settings.volume = 0.9
        audio.save_settings()
        # --reset exits early, right after the settings are applied.
        monkeypatch.setattr("sys.argv", ["coach", "--no-buddy", "--reset"])
        cli.main()
        assert user_settings.buddy_enabled is False
        data = user_settings.load_data()
        assert data["buddy"] is False
        assert data["volume"] == 0.9  # merge-write: the saved volume survives

    def test_next_load_sees_the_persisted_choice(self, isolated_state, monkeypatch, capsys):
        monkeypatch.setattr("sys.argv", ["coach", "--no-buddy", "--reset"])
        cli.main()
        user_settings.buddy_enabled = True  # a fresh process starts at the default
        user_settings.load_buddy_enabled()
        assert user_settings.buddy_enabled is False

    def test_buddy_flag_reenables_and_persists(self, isolated_state, monkeypatch, capsys):
        user_settings.set_buddy_enabled(False)
        monkeypatch.setattr("sys.argv", ["coach", "--buddy", "--reset"])
        cli.main()
        assert user_settings.buddy_enabled is True
        assert user_settings.load_data()["buddy"] is True

    def test_no_flag_keeps_default_on_and_writes_nothing(
        self, isolated_state, monkeypatch, capsys,
    ):
        monkeypatch.setattr("sys.argv", ["coach", "--reset"])
        cli.main()
        assert user_settings.buddy_enabled is True
        assert not user_settings.config_file().exists()

    def test_load_with_missing_key_keeps_default(self, isolated_state):
        user_settings.load_buddy_enabled()
        assert user_settings.buddy_enabled is True
