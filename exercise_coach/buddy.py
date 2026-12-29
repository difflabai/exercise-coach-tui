"""Rep, the ASCII buddy coach (recommendations §2).

A small kaomoji character who stands beside the active panel and mirrors the
player state: waving on setup, doing your lift at its tempo during a set,
trembling through holds, dozing through rest, tapping his foot in overtime.
`buddy_panel` renders one frame and `pose_name` names the drawing in it. Both
derive everything from their arguments — `frame_time` drives the animation,
the blinks, the idle surprises and the rotation of his lines — so output is
reproducible under a fake clock (no random, no datetime.now).

The only module state is the reaction in progress: the player stamps
`react(kind, now)` when a set, a lift or the session ends, and Rep plays it
over whatever mood he is given until the window closes.

The drawings, lift strips and earned gear live in rep_art.py.
"""

import re
from collections import Counter
from dataclasses import dataclass
from enum import Enum, auto
from typing import NamedTuple

from rich.cells import cell_len, chop_cells, set_cell_size
from rich.text import Text

from .rep_art import ART_ROWS, HOLD_RULES, HOLDS, LIFT_RULES, LIFTS, POSES, art
from .widgets import flat


class Mood(Enum):
    READY = auto()
    WORKING = auto()
    HOLDING = auto()
    RESTING = auto()
    OVERTIME = auto()
    CELEBRATING = auto()
    PAUSED = auto()
    ASKING = auto()     # number entry: how many did you get?
    WATCHING = auto()   # waiting for a workout file to arrive
    FOUND = auto()      # one arrived
    FINISHED = auto()   # the finish screen


@dataclass(frozen=True)
class BuddyProfile:
    """What the history says about you; it decides what Rep has earned."""
    sessions: int = 0
    week_streak: int = 0


TREMBLE_AT = 0.7      # HOLDING: fraction of the hold elapsed that starts the trembling
WAKE_AT = 10.0        # RESTING: seconds of rest left at which Rep wakes up
ARM_AT = 5.0          # RESTING: seconds of rest left at which he picks up his bar
WATCH_AT_NAG = 2      # OVERTIME: nag count at which he starts checking his watch
MAX_TAP_RATE = 6.0    # OVERTIME: foot taps per second, however many nags
CELEBRATE_DURATION = 2.0
BACK_TO_WORK = 1.2    # a reaction is cut to this on set and hold screens
COLLAPSE_WIDTH = 60   # terminal columns below which Rep collapses to one line

REP_WIDTH = 25        # cells of the full block
REP_HEIGHT = 16       # its default rows: the active panel's height at 80x24
_ART_LEFT = 6
_SPEECH_WIDTH = 24

_REP_STYLE = "color(177)"
_FLOOR_STYLE = "color(240)"
_BOARD_STYLE = "color(245)"
_SPARK_STYLE = "color(230)"


# ---------------------------------------------------------------------------
# Movements: which lift he does, and how fast
# ---------------------------------------------------------------------------

REPS_PER_BOUT = 4     # reps in a row before he takes a breath
BREATH = 1.8
_PART_LIMITS = (0.15, 8.0)

_UP, _TOP, _DOWN, _BOTTOM = range(4)
_TEMPO_WORDS = (
    (_UP, r"concentric|up\b"),
    (_TOP, r"squeeze|(?:pause |hold )?(?:at )?(?:the )?top"),
    (_DOWN, r"eccentric|negative|down|lower"),
    (_BOTTOM, r"pause(?! (?:at )?(?:the )?top)|(?:hold )?(?:at )?(?:the )?bottom"),
)


@dataclass(frozen=True)
class Movement:
    """How Rep performs one exercise: a LIFTS strip with the seconds of each
    part of a rep (up, top, down, bottom), and a HOLDS pose if it is timed."""
    lift: str
    hold: str
    seconds: tuple[float, float, float, float]


def _match(rules: tuple[tuple[str, str], ...], name: str, default: str) -> str:
    return next((key for key, pattern in rules if re.search(pattern, name)), default)


def _tempo_parts(tempo: str) -> list[float | None]:
    """Seconds for (up, top, down, bottom); None where the text says nothing.

    Reads digit tempos in the usual eccentric-pause-concentric-top order
    ("3-1-1-0", "31X1") and phrases such as "3s eccentric, 1s pause"."""
    text = tempo.lower()
    digits = re.fullmatch(r"\s*(\d)[-/ ]?(\d)[-/ ]?(\d|x)(?:[-/ ]?(\d))?\s*", text)
    if digits:
        down, bottom, up, top = digits.groups()
        return [None if up == "x" else float(up), float(top or 0), float(down), float(bottom)]
    parts: list[float | None] = [None] * 4
    for part, words in _TEMPO_WORDS:
        found = re.search(
            rf"(\d+(?:\.\d+)?)[\s-]*(?:seconds?|secs?|s)?[\s-]*(?:{words})", text)
        if found:
            parts[part] = float(found.group(1))
    return parts


def movement_for(exercise_name: str, tempo: str | None = None) -> Movement:
    """Match an exercise by the words in its name. Unknown lifts become a
    curl and unknown holds a plain stand; an unreadable tempo changes nothing."""
    name = exercise_name.lower()
    lift = _match(LIFT_RULES, name, "curl")
    shortest, longest = _PART_LIMITS
    up, top, down, bottom = (
        default if asked is None else min(longest, max(shortest, asked))
        for asked, default in zip(_tempo_parts(str(tempo or "")), LIFTS[lift].seconds, strict=True)
    )
    return Movement(lift, _match(HOLD_RULES, name, "still"), (up, top, down, bottom))


def _lift_pose(movement: Movement, t: float) -> str:
    """The drawing `t` seconds in: a few reps, a breath where they started,
    and round again. A position from 0 (bottom) to 1 (top) picks the frame."""
    poses, _, from_top = LIFTS[movement.lift]
    up, top, down, bottom = movement.seconds
    parts = [(up, 0, 1), (top, 1, 1), (down, 1, 0), (bottom, 0, 0)]
    if from_top:
        parts = parts[1:] + parts[:1]
    start = poses[-1] if from_top else poses[0]
    rep = up + top + down + bottom
    t %= rep * REPS_PER_BOUT + BREATH
    if t >= rep * REPS_PER_BOUT:
        return start
    t %= rep
    for seconds, begin, end in parts:
        if t < seconds:
            position = begin + (end - begin) * t / seconds
            return poses[min(len(poses) - 1, int(position * len(poses)))]
        t -= seconds
    return start


# ---------------------------------------------------------------------------
# Sequences: (seconds, pose) frames
# ---------------------------------------------------------------------------

Frames = tuple[tuple[float, str], ...]


def _loop(frames: Frames, t: float) -> str:
    return _once(frames, t % sum(seconds for seconds, _ in frames))


def _once(frames: Frames, t: float) -> str:
    """Play through and stay on the last frame."""
    for seconds, pose in frames:
        if t < seconds:
            return pose
        t -= seconds
    return frames[-1][1]


_PUMP: Frames = ((4 / 12, "rack"), (1 / 12, "mid"), (5 / 12, "top"), (2 / 12, "mid"))
_WAVE: Frames = ((0.25, "waveA"), (0.25, "waveB"))
_WAKE: Frames = ((0.5, "wakeA"), (0.5, "wakeB"))
_LOCKOUT: Frames = ((0.6, "lift0"), (0.5, "lift1"), (1.9, "lift2"))
_LOCKOUT_SECONDS = 3.0
_WAVE_SECONDS = 2.0


class _Idle(NamedTuple):
    """A resting loop, and the surprises that take turns ending each `every`
    seconds of it."""
    loop: Frames
    every: float = 60.0
    surprises: tuple[Frames, ...] = ()


_LOOK: Frames = ((0.7, "lookL"), (0.2, "stand"), (0.7, "lookR"))
_YAWN: Frames = ((1.4, "yawn"),)
_FLEX: Frames = ((0.5, "flex"), (0.2, "stand"), (0.8, "flex"))
_DREAM: Frames = ((0.5, "dreamA"), (2.5, "dreamB"))
_PEEK: Frames = ((1.2, "peek"),)
_TEA: Frames = ((0.8, "teaA"), (1.2, "teaB"), (0.6, "teaA"))
_MAIL_WAVE: Frames = ((0.9, "mailWave"),)

_IDLE: dict[Mood, _Idle] = {
    Mood.READY: _Idle(((1.0, "stand"),), 20.0, (_LOOK, _FLEX, _YAWN)),
    Mood.RESTING: _Idle(((2.0, "dozeA"), (2.0, "dozeB")), 40.0, (_DREAM, _PEEK)),
    Mood.PAUSED: _Idle(((3.5, "pauseA"), (0.5, "pauseB")), 30.0, (_TEA,)),
    Mood.WATCHING: _Idle(
        ((1.5, "mailA"), (1.5, "mailB"), (1.5, "mailA"), (1.5, "mailC")), 24.0, (_MAIL_WAVE,)),
    Mood.FINISHED: _Idle(((0.5, "bye"), (2.5, "rested")), 24.0, (_FLEX,)),
    Mood.CELEBRATING: _Idle(((0.5, "land"), (0.35, "sparkA"), (0.35, "sparkB"))),
    Mood.ASKING: _Idle(((1.0, "ask"),)),
    Mood.FOUND: _Idle(((1.0, "found"),)),
}

# Blinks, as offsets into a cycle: uneven on purpose, with one double blink.
BLINK_CYCLE = 16.0
BLINK_SECONDS = 0.18
_BLINKS = (3.1, 7.4, 7.8, 12.9)


def _idle_pose(mood: Mood, t: float, since: float | None) -> str:
    loop, every, surprises = _IDLE[mood]
    if surprises:
        # Offset by the screen's start, so each screen opens on another one.
        frames = surprises[(int(t // every) + int(since or 0)) % len(surprises)]
        into = t % every - every + sum(seconds for seconds, _ in frames)
        if into >= 0:
            return _once(frames, into)
    pose = _loop(loop, t)
    if f"{pose}Blink" in POSES:
        phase = t % BLINK_CYCLE
        if any(start <= phase < start + BLINK_SECONDS for start in _BLINKS):
            return f"{pose}Blink"
    return pose


# ---------------------------------------------------------------------------
# Lines
# ---------------------------------------------------------------------------

class _Pool(NamedTuple):
    """Fallback lines, one per `period` seconds of wall time, never random.
    From READY to OVERTIME a pool lasts over an hour, so a line that has gone
    does not come round again in a normal session."""
    period: float
    lines: tuple[str, ...]


_POOLS: dict[Mood, _Pool] = {
    Mood.READY: _Pool(160.0, (
        "Let's get after it!",
        "Ready when you are.",
        "Fresh set, fresh start.",
        "Chalk up. Here we go.",
        "This one's got your name on it.",
        "Plates on, doubts off.",
        "Shoes tied? Good.",
        "Set up like you mean it.",
        "I warmed the bar up for you.",
        "Feet first, then the rest.",
        "Check the weight. Then lift it.",
        "Nobody's watching. Except me.",
        "Clear the floor, clear your head.",
        "You showed up. Hard part's done.",
        "Grip it like it owes you money.",
        "Good lifts start boring.",
        "Quiet mind, loud muscles.",
        "Water first. Then heroics.",
        "Your spot's open.",
        "Smells like progress in here.",
        "Right. What have we got?",
        "New lift. Same stubborn you.",
        "One lift at a time.",
        "I stretched. Did you?",
    )),
    Mood.WORKING: _Pool(100.0, (
        "Make every rep count!",
        "Smooth and strong.",
        "You've got this!",
        "Own the last rep.",
        "I'm doing them too.",
        "Same rep, every time.",
        "Brace, then move.",
        "Move it like you mean it.",
        "That's the stuff.",
        "One at a time.",
        "Nice and tidy.",
        "Stay tight.",
        "Full range. No shortcuts.",
        "Keep it honest.",
        "Steady hands.",
        "Don't rush the good part.",
        "Look at you go.",
        "Gravity's having a bad day.",
        "The floor's not going anywhere.",
        "Keep them crisp.",
        "Right there with you.",
        "Heavy is just a word.",
        "Quality over hurry.",
        "Let the muscle do the talking.",
        "This is the bit that works.",
        "Every rep's a vote.",
        "Less thinking, more lifting.",
        "Tension is your friend.",
        "Make it look easy.",
        "I'd spot you, but: tiny arms.",
        "Finish what you started.",
        "Nothing fancy. Good reps.",
        "Strong start, strong finish.",
        "Breathe. Then again.",
        "You make this look planned.",
        "Try to keep up with me.",
        "Slow is strong too.",
        "Stay in it.",
        "Good. Again.",
        "That bar works for you.",
    )),
    Mood.HOLDING: _Pool(160.0, (
        "Breathe. Hold steady.",
        "Long exhale, stay tall.",
        "Don't you dare drop!",
        "Statue mode.",
        "Still water.",
        "Nothing to do but stay.",
        "Let the clock do the work.",
        "Find the quiet bit.",
        "Soft face, strong body.",
        "You and me. Not moving.",
        "Settle in.",
        "Slow breaths. Slower.",
        "It's only time.",
        "Unclench the jaw.",
        "Be a mountain.",
        "Here is fine. Stay here.",
        "Count breaths, not seconds.",
        "The wobble means it's working.",
        "Own this spot.",
        "Easy does it.",
        "Quiet and strong.",
        "Stay with me.",
        "I can feel this one too.",
        "Not going anywhere.",
    )),
    Mood.RESTING: _Pool(95.0, (
        "Shake it out.",
        "Good work — recover.",
        "Deep breaths now.",
        "Sip some water.",
        "Resting is part of the work.",
        "Muscles are taking notes.",
        "Walk a little lap.",
        "Let the heart come down.",
        "Sit if you want. I am.",
        "Loosen the grip.",
        "Wake me when it's time.",
        "Power nap.",
        "Nothing to prove right now.",
        "Dreaming of dumbbells.",
        "Hydrate, champ.",
        "Recharge in progress.",
        "You earned this chair.",
        "Slow it all down.",
        "The next one will wait.",
        "In through the nose.",
        "Stretch whatever's grumpy.",
        "Quick snooze. Carry on.",
        "Rest like a pro.",
        "Drop the shoulders.",
        "The bar's cooling off.",
        "Think about nothing.",
        "This is where it grows.",
        "Stay warm, stay loose.",
        "I'll watch the clock. Zzz.",
        "Wiggle the fingers.",
        "Let it all settle.",
        "Refill the tank.",
        "Nice and easy.",
        "Good. Now nothing.",
        "Towel. Water. Repeat.",
        "Low power mode.",
        "Half asleep, fully proud.",
        "Rest is a skill.",
        "Five more minutes... kidding.",
        "Shh. Recovering.",
    )),
    Mood.OVERTIME: _Pool(160.0, (
        "Rest's over, champ.",
        "The weights miss you.",
        "Any day now...",
        "Clock's done, you're not.",
        "That bar won't lift itself.",
        "I've started without you.",
        "Still with me?",
        "Tap tap.",
        "My foot's getting tired.",
        "The chair has had its turn.",
        "The bar's getting lonely.",
        "We were on a roll.",
        "Is it the phone? It's the phone.",
        "The next set's still there.",
        "I can do this all day.",
        "Muscles are cooling.",
        "Up, up, up.",
        "Dust is settling on the plates.",
        "Don't make me do it for you.",
        "One set. Then sit.",
        "Shall we?",
        "I saved your spot.",
        "The floor misses your feet.",
        "Psst. It's time.",
    )),
    Mood.PAUSED: _Pool(8.0, (
        "Paused. I'll wait.",
        "Take your time.",
        "Still here when you're back.",
        "Holding your spot.",
        "The clock's stopped too.",
        "No rush.",
        "I'll keep the bar warm.",
        "Life happens. I'm here.",
        "Kettle's on.",
        "Nothing's running. Relax.",
        "Say when.",
        "I brought tea.",
    )),
    Mood.ASKING: _Pool(60.0, ("What did you get?",)),
    Mood.WATCHING: _Pool(60.0, (
        "Eyes on the mailbox.",
        "Bar's loaded. Take your time.",
        "I'll keep an eye out.",
        "Drop it in. I'll catch it.",
        "Nothing yet. Still looking.",
        "I like getting mail.",
    )),
    Mood.FOUND: _Pool(60.0, ("There it is.",)),
}

_WAKING = _Pool(160.0, (
    "Nearly time.",
    "Back to it.",
    "Up we get.",
    "Hands on the bar.",
    "Here we go again.",
    "Big breath.",
    "Time to move.",
    "Find your feet.",
    "I'm up, I'm up.",
    "Nap over.",
    "Set your grip.",
    "Eyes on the next one.",
    "Step up to it.",
    "Deep breath, then work.",
    "Get in your spot.",
    "Right then.",
    "Warm hands, cool head.",
    "Seconds now.",
    "Let's have it.",
    "On your feet.",
    "Chalk. Bar. Go.",
    "Look alive.",
    "Good nap. Now this.",
    "Ready in three, two...",
))

# One line per reaction, dealt in turn. "fail" is a set that ended short of its
# target: usually prescribed, always effort, so it gets respect and no pity.
_REACTION_LINES: dict[str, tuple[str, ...]] = {
    "set": (
        "Nailed it!",
        "That's how it's done!",
        "Textbook. Beautiful.",
        "Clean.",
        "Boom. Done.",
        "In the book.",
        "Yes!",
        "Exactly as ordered.",
        "That's one for the log.",
        "Solid.",
        "Look at that.",
        "Strong work.",
        "Got every one of them.",
        "On the money.",
        "Tidy set.",
        "Good one.",
        "Count it.",
        "That'll do nicely.",
        "Sharp.",
        "Banked.",
        "High five!",
        "Locked in.",
        "Chef's kiss.",
        "Delivered.",
        "Big tick.",
        "Another one down.",
        "That looked easy.",
        "Like you've done it before.",
        "Set's yours.",
        "I felt that one.",
    ),
    "beat": (
        "That target never stood a chance.",
        "New floor.",
        "Saw that. Nice.",
        "Extra reps! Look at you.",
        "Above and beyond.",
        "The plan was too modest.",
        "Bonus reps. Love it.",
        "Where did that come from?",
        "You moved the line.",
        "Stronger than the paper.",
        "That's a statement.",
        "Somebody ate breakfast.",
    ),
    "fail": (
        "That was the job.",
        "Honest number.",
        "Logged. That counts.",
        "You found the edge. Good.",
        "That's real effort.",
        "Respect.",
        "All of those were yours.",
        "That's where growth lives.",
        "Hard set. Well fought.",
        "Left nothing on the bar.",
        "Good fight.",
        "I saw the work.",
        "That took guts.",
        "Full effort. That's the deal.",
        "The heavy ones teach the most.",
        "You went all the way in.",
    ),
    "group": (
        "That lift is in the bank.",
        "Done with that one.",
        "Rack it. What's next?",
        "Cross it off.",
        "One lift closer.",
        "All sets in. Lovely.",
        "Put it away. Proudly.",
        "Whole lift, done.",
        "Checked off.",
        "The bar's resting. You earned it.",
        "Moving on, stronger.",
        "Full marks.",
    ),
    "session": (
        "That's the work.",
        "Rack it. We're done.",
        "Done. Go eat.",
        "Good day at the office.",
        "Shower. Food. Glory.",
        "My bar got heavier. Thanks.",
        "Signed, sealed, lifted.",
        "Stick a fork in us.",
    ),
}


def _dealt(lines: tuple[str, ...], now: float, turn: int = 0) -> str:
    """Deal `lines` in order, one per turn, starting further on each day."""
    return lines[(int(now // 86_400) * 11 + turn) % len(lines)]


def _encouragement(mood: Mood, frame_time: float, intensity: float) -> str:
    if mood is Mood.CELEBRATING:
        return _dealt(_REACTION_LINES["set"], frame_time)
    if mood is Mood.FINISHED:
        return _dealt(_REACTION_LINES["session"], frame_time)
    waking = mood is Mood.RESTING and intensity <= WAKE_AT
    period, lines = _WAKING if waking else _POOLS[mood]
    return lines[int(frame_time / period) % len(lines)]


# ---------------------------------------------------------------------------
# Reactions
# ---------------------------------------------------------------------------

class _Reaction(NamedTuple):
    kind: str
    start: float
    until: float
    line: str


# kind: (seconds the window stays open, frames). Each plays once.
_REACTIONS: dict[str, tuple[float, Frames]] = {
    "set": (CELEBRATE_DURATION, ((0.12, "crouch"), (0.30, "air"), (1.0, "land"))),
    "group": (2.0, (
        (0.12, "crouch"), (0.30, "air"), (0.15, "crouch"), (0.30, "air"), (1.0, "land"))),
    "beat": (2.4, (
        (0.20, "crouch"), (0.40, "high"), (0.15, "crouch"),
        (0.35, "sparkA"), (0.35, "sparkB"), (1.0, "land"))),
    "fail": (2.0, ((0.35, "nodA"), (0.35, "nodB"), (1.0, "nodC"))),
    "session": (_LOCKOUT_SECONDS, _LOCKOUT),
}

_reaction: _Reaction | None = None
_turns: Counter[str] = Counter()


def react(kind: str, now: float, duration: float | None = None) -> None:
    """Play a reaction from `now`, over whatever mood is on screen.

    - "set": the target was met — a jump.
    - "beat": more reps than the target — a high jump and sparks.
    - "fail": the set ended short — a nod and a thumb up.
    - "group": every set of the lift is done — two jumps.
    - "session": the workout is done — he locks out his own bar.

    A "group" that lands while the last set's "beat" or "fail" is still
    playing leaves that one on screen: how the set went is the news."""
    global _reaction
    if kind == "group" and current_reaction(now) in ("beat", "fail"):
        return
    window, _ = _REACTIONS[kind]
    line = _dealt(_REACTION_LINES[kind], now, _turns[kind])
    _turns[kind] += 1
    _reaction = _Reaction(kind, now, now + (window if duration is None else duration), line)


def current_reaction(now: float) -> str | None:
    """The kind of reaction playing at `now`, or None."""
    if _reaction is not None and _reaction.start <= now < _reaction.until:
        return _reaction.kind
    return None


def celebrate(now: float, duration: float = CELEBRATE_DURATION) -> None:
    """React to a set that met its target."""
    react("set", now, duration)


def celebrating(now: float) -> bool:
    """Is a happy reaction playing? A set that ended short is not one."""
    return current_reaction(now) not in (None, "fail")


def reset() -> None:
    """Clear module state (the reaction and the dealt lines) — for tests."""
    global _reaction
    _reaction = None
    _turns.clear()


def _reaction_over(mood: Mood, frame_time: float) -> _Reaction | None:
    """The reaction to draw instead of `mood`. During a set or a hold it ends
    early, so Rep is back on the lift with you."""
    if current_reaction(frame_time) is None:
        return None
    if mood in (Mood.WORKING, Mood.HOLDING) and frame_time - _reaction.start >= BACK_TO_WORK:
        return None
    return _reaction


# ---------------------------------------------------------------------------
# Pose selection + rendering
# ---------------------------------------------------------------------------

def pose_name(
    mood: Mood, frame_time: float, *,
    intensity: float = 0.0, movement: Movement | None = None, since: float | None = None,
) -> str:
    """The rep_art drawing for this moment. Two calls that return the same
    name draw the same figure, so callers can skip a repaint. Arguments as
    for buddy_panel."""
    reaction = _reaction_over(mood, frame_time)
    if reaction is not None:
        return _once(_REACTIONS[reaction.kind][1], frame_time - reaction.start)

    t = frame_time if since is None else max(0.0, frame_time - since)
    if mood is Mood.WORKING:
        return _loop(_PUMP, t) if movement is None else _lift_pose(movement, t)
    if mood is Mood.HOLDING:
        calm, *trembling = HOLDS["still" if movement is None else movement.hold]
        return trembling[int(t * 4) % 2] if intensity >= TREMBLE_AT else calm
    if mood is Mood.OVERTIME:
        poses = ("tapA", "tapB") if intensity < WATCH_AT_NAG else ("watchA", "watchB")
        return poses[int(t * min(MAX_TAP_RATE, 2 + intensity)) % 2]
    if mood is Mood.RESTING and intensity <= WAKE_AT:
        return "armed" if intensity <= ARM_AT else _loop(_WAKE, t)
    if mood is Mood.READY:
        if intensity > 0:
            return "stand"
        if (t if since is not None else t % BLINK_CYCLE) < _WAVE_SECONDS:
            return _loop(_WAVE, t)
    if mood is Mood.FINISHED and since is not None and t < _LOCKOUT_SECONDS:
        return _once(_LOCKOUT, t)
    return _idle_pose(mood, t, since)


def bar_weight(sessions: int, unit: str = "lb") -> str:
    """What Rep's own bar weighs: an empty bar, plus a little per session."""
    if unit.startswith("kg"):
        return f"{20 + 2.5 * sessions:g} kg"
    return f"{45 + 5 * sessions} lb"


# Faces for the one-line form, by the eyes to look for in the drawing.
_MINI_FACES = (
    ("'-'", "(ง'-')ง"), ("'o'", "(ง'o')ง"),
    ("•‿•", "(•‿•)ﾉ"), ("-‿-", "(-‿-)ﾉ"), ("-O-", "(-O-)ﾉ"),
    ("－ω", "(－ω－) zzz"), ("o_o", "(o_o)!"), ("ಠ_ಠ", "(ಠ_ಠ)"),
    ("^o^", r"\(^o^)/"), ("(-_-)b", "(-_-)b"), ("(•_•)b", "(•_•)b"),
    ("•_•", "(•_•)"), ("-_-", "(-_-)"), ("•o•", "(•o•)"), ("^_^", "(^_^)/"),
    ("¬_¬", "(¬_¬)"), (">_<", "(>_<)"), ("‑_‑", "(‑_‑)"), ("‑o‑", "(‑o‑)"),
)


def _mini_face(pose: str) -> str:
    figure = "\n".join(POSES[pose])
    return next(face for eyes, face in _MINI_FACES if eyes in figure)


def _one_line(pose: str, bubble: str, width: int) -> Text:
    line = Text(no_wrap=True, overflow="ellipsis")
    line.append(f" Rep {_mini_face(pose)} ", style=_REP_STYLE)
    line.append(f" {bubble}", style="italic")
    line.truncate(max(1, width), overflow="ellipsis")
    return line


def _wrap(text: str, width: int, max_rows: int) -> list[str]:
    """Word-wrap by cell width; text that does not fit ends in `…`."""
    rows = [""]
    for word in text.split():
        for piece in chop_cells(word, width):
            joined = f"{rows[-1]} {piece}".strip()
            if cell_len(joined) <= width:
                rows[-1] = joined
            else:
                rows.append(piece)
    if len(rows) > max_rows:
        last = rows[max_rows - 1]
        rows = [*rows[:max_rows - 1], set_cell_size(last, min(cell_len(last), width - 2)) + "…”"]
    return rows


def _centred(text: str) -> str:
    return set_cell_size(" " * ((REP_WIDTH + 1 - cell_len(text)) // 2) + text, REP_WIDTH)


def _figure_row(row: str) -> Text:
    line = Text(" " * _ART_LEFT + row, style=_REP_STYLE)
    line.highlight_regex(r"\*", _SPARK_STYLE)
    line.pad_right(REP_WIDTH - line.cell_len)
    return line


def _floor_row(row: str) -> Text:
    line = Text(" " * _ART_LEFT + row, style=_FLOOR_STYLE)
    line.highlight_regex("━", _BOARD_STYLE)
    line.highlight_regex("Rep", _REP_STYLE)
    line.pad_right(REP_WIDTH - line.cell_len)
    return line


def buddy_panel(
    mood: Mood, frame_time: float, speech: str = "", *,
    intensity: float = 0.0, width: int = 80, height: int = REP_HEIGHT,
    movement: Movement | None = None, profile: BuddyProfile | None = None,
    since: float | None = None, compact: bool = False,
) -> Text:
    """Render one frame of Rep: his speech above his drawing, as a block of
    exactly `height` rows by REP_WIDTH cells with his floor on the last row.

    `speech` (the current TTS caption) is what he says; when nothing was said
    recently he uses his reaction's line, then a rotating line for the mood.
    `intensity` is mood-specific:

    - HOLDING: fraction of the hold elapsed (0-1) — trembles from TREMBLE_AT.
    - RESTING: seconds of rest remaining — wakes up at <= WAKE_AT, and stands
      with his bar at <= ARM_AT.
    - OVERTIME: nag count — the foot-tapping speeds up per nag, and from
      WATCH_AT_NAG he checks his watch.
    - READY: above 0 he stands still instead of waving (a hold's countdown).

    `movement` (from movement_for) makes him do that lift; without it he pumps
    a dumbbell. `since` is when this screen opened, shifted by pauses like the
    timers, so that he starts at the start of a rep. `profile` dresses him in
    what he has earned. Below `width` COLLAPSE_WIDTH, or when `compact`, he is
    one row of at most `width` cells instead: a face and his line.
    """
    reaction = _reaction_over(mood, frame_time)
    line = flat(speech) or (
        reaction.line if reaction else _encouragement(mood, frame_time, intensity)
    )
    bubble = f"“{line}”"
    pose = pose_name(mood, frame_time, intensity=intensity, movement=movement, since=since)

    if compact or width < COLLAPSE_WIDTH:
        return _one_line(pose, bubble, width)

    profile = profile or BuddyProfile()
    *figure, ground = art(pose, profile.sessions, profile.week_streak)
    spoken = _wrap(bubble, _SPEECH_WIDTH, height - ART_ROWS) if height > ART_ROWS else []
    rows = [Text(_centred(row), style="italic") for row in spoken]
    rows += [_figure_row(row) for row in figure]
    rows.append(_floor_row(ground))
    blank = Text(" " * REP_WIDTH)
    rows = [blank] * (height - len(rows)) + rows
    return Text("\n", no_wrap=True, overflow="crop").join(rows[-max(1, height):])
