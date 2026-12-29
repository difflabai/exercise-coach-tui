"""Rep's drawings, and how he moves through them. Data plus `art`, no clock.

Every drawing is six figure rows of at most 15 cells with the spine on column
7, so frames of one movement line up; `art` pads them and adds the floor. Add a
drawing by adding a POSES entry; add a lift by adding a LIFTS strip and a rule.
"""

from typing import NamedTuple

from rich.cells import cell_len, set_cell_size

ART_WIDTH = 15
ART_ROWS = 7

POSES: dict[str, list[str]] = {
    # The generic pump, and the start of the curl and press strips.
    "rack":   ["", "", "    (ง'-')ง", "    o==|==o", "       |", "      / \\"],
    "mid":    ["", "", "  o=(ง'-')ง=o", "       |", "       |", "      / \\"],
    "top":    ["", "    o==|==o", "    (ง'o')ง", "       |", "       |", "      / \\"],
    "curl0":  ["", "", "     ('-')", "      /|\\", "    o==|==o", "      / \\"],
    "press2": ["", "    o==|==o", "    (ง'o')ง", "       |", "       |", "      / \\"],
    "press3": ["   o===|===o", "     \\   /", "     ('o')", "       |", "       |", "      / \\"],
    "squat0": ["", "", "", "    (ง'-')ง", "    o==|==o", "    __/ \\__"],
    "squat1": ["", "", "    (ง'-')ง", "    o==|==o", "       |", "     _/ \\_"],
    "squat2": ["", "    (ง'o')ง", "    o==|==o", "       |", "       |", "      / \\"],
    "hinge0": ["", "", "", "      ____('-')", "     /    |", "     |\\o==|==o"],
    "hinge1": ["", "", "         ('-')", "      _/ |", "     |o==|==o", "     |\\"],
    "hinge2": ["", "", "     ('o')", "      /|\\", "    o==|==o", "      / \\"],
    "row1":   ["", "", "", "      ____('-')", "     / o==|==o", "     |\\"],
    "row2":   ["", "", "", "      _/\\_('o')", "     / o==|==o", "     |\\"],
    "pull0":  ["", "  ════╤═╤════", "      \\ /", "     ('-')", "       |", "      / \\"],
    "pull1":  ["", "  ═══╤═══╤═══", "     ('-')", "       |", "      / \\", ""],
    "pull2":  ["     ('o')", "  ═══╧═|═╧═══", "       |", "      / \\", "", ""],
    "raise0": ["", "", "     ('-')", "      /|\\", "     o | o", "      / \\"],
    "raise1": ["", "", "     ('-')", "     _/|\\_", "    o  |  o", "      / \\"],
    "raise2": ["", "", " o___('o')___o", "       |", "       |", "      / \\"],
    "calf0":  ["", "", "     ('-')", "      /|\\", "     o | o", "      / \\"],
    "calf1":  ["", "     ('o')", "      /|\\", "     o | o", "      / \\", "      ' '"],
    "push0":  ["", "", "", "", "", " ('-')______\\__"],
    "push1":  ["", "", "", "", " ('o')______", "   /|       \\__"],
    "bench0": ["", "", "", "   o==|==o", " ('-')=====\\", "  ╥─────╥  |_"],
    "bench1": ["", "", "   o==|==o", "      |", " ('-')=====\\", "  ╥─────╥  |_"],
    "bench2": ["", "   o==|==o", "      |", "      |", " ('o')=====\\", "  ╥─────╥  |_"],
    "crunch0": ["", "", "", "", "           /\\", " ('-')____/  \\_"],
    "crunch1": ["", "", "", "  ('-')", "      \\    /\\", "       \\__/  \\_"],
    "crunch2": ["", "", "", "     ('o')", "       |   /\\", "       |__/  \\_"],
    "carry0": ["", "", "     ('-')", "      /|\\", "     o | o", "      /  \\"],
    "carry1": ["", "", "     ('-')", "      /|\\", "     o | o", "       |\\"],
    "march0": ["", "", "     ('-')", "     _/|\\", "       |_", "      /  |"],
    "march1": ["", "", "     ('-')", "      /|\\_", "      _|", "     |  \\"],
    # Holds: the calm pose, then two trembling ones.
    "plank":  ["", "", "", "", " (¬_¬)______", "   /|       \\__"],
    "plankT0": ["", "", "", "  ~     ~    ~", " (>_<)______", "   /|       \\__"],
    "plankT1": ["", "", "", "    ~     ~", " (>_<)______", "  ~/|       \\__"],
    "hang":   ["", "  ════╤═╤════", "      \\ /", "     (¬_¬)", "       |", "      / \\"],
    "hangT0": ["", "  ════╤═╤════", "    ~ \\ /", "     (>_<)", "       |  ~", "      / \\"],
    "hangT1": ["", "  ════╤═╤════", "      \\ / ~", "     (>_<)", "    ~  |", "      / \\"],
    "sit":    ["", "", "  |(¬_¬)", "  | /|", "  | \\|___", "  |     |_"],
    "sitT0":  ["", "", "  |(>_<) ~", "  | /|", "  |~\\|___", "  |     |_"],
    "sitT1":  ["", "", "  |(>_<)", "  |~/|  ~", "  | \\|___", "  |     |_"],
    "stretch": ["", "", "      (¬_¬)", "       /|", "      _/|__", " ____/    |_"],
    "stretchT0": ["", "", "    ~ (>_<)", "       /|", "      _/|__ ~", " ____/    |_"],
    "stretchT1": ["", "", "      (>_<) ~", "       /|", "    ~ _/|__", " ____/    |_"],
    "loaded":  ["", "", "     (¬_¬)", "      /|\\", "     o | o", "      / \\"],
    "loadedT0": ["", "", "    ~(>_<)~", "      /|\\", "     o | o", "      / \\"],
    "loadedT1": ["", "", "     (>_<)", "    ~ /|\\ ~", "     o | o", "      / \\"],
    "still":  ["", "", "     (¬_¬)", "     /| |\\", "      | |", "      | |"],
    "stillT0": ["", "", "    ~(>_<)~", "     /| |\\", "      | |", "      | |"],
    "stillT1": ["", "", "     (>_<)", "    ~/| |\\~", "      | |", "      | |"],
    # Between lifts.
    "stand":  ["", "", "     (•‿•)", "      /|\\", "       |", "      / \\"],
    "waveA":  ["", "", "     (•‿•)/", "      /|", "       |", "      / \\"],
    "waveB":  ["", "          _", "     (•‿•)/", "      /|", "       |", "      / \\"],
    "lookL":  ["", "", "    (•‿• )", "      /|\\", "       |", "      / \\"],
    "lookR":  ["", "", "     ( •‿•)", "      /|\\", "       |", "      / \\"],
    "yawn":   ["", "", "    \\(-O-)/", "       |", "       |", "      / \\"],
    "flex":   ["", "", "    7(^_^)F", "      \\|/", "       |", "      / \\"],
    "dozeA":  ["", "", "           zzz", "    (－ω－)", "      /|\\", "    __/ \\__"],
    "dozeB":  ["", "", "            zzZ", "    (－ω－)", "      (|)", "    __/ \\__"],
    "dreamA": ["", "", "          .", "    (－ω－)", "      /|\\", "    __/ \\__"],
    "dreamB": ["", "           o==o", "          .", "    (－ω－)", "      (|)", "    __/ \\__"],
    "peek":   ["", "", "           ...", "    (－ω・)", "      /|\\", "    __/ \\__"],
    "wakeA":  ["", "", "     (o_o)!", "      \\|/", "       |", "      / \\"],
    "wakeB":  ["", "", "    \\(o_o)/", "       |", "       |", "      / \\"],
    "armed":  ["", "", "     (o_o)", "    o==|==o", "       |", "      / \\"],
    "tapA":   ["", "", "     (ಠ_ಠ)", "      <|>", "       |", "      / \\_"],
    "tapB":   ["", "", "     (ಠ_ಠ)", "      <|>", "       |", "      / \\/ tap"],
    "watchA": ["", "", "     (ಠ_ಠ)", "      /|_@", "       |", "      / \\_"],
    "watchB": ["", "", "     (ಠ_ಠ)", "      /|_@'", "       |", "      / \\/ tap"],
    "pauseA": ["", "", "     (‑_‑)", "      /|\\", "       |  ▍▍", "      / \\"],
    "pauseB": ["", "", "     (‑_‑)ᶻ", "      /|\\", "       |  ▍▍", "      / \\"],
    "teaA":   ["", "", "     (‑_‑)c[_]", "      /|/", "       |  ▍▍", "      / \\"],
    "teaB":   ["", "", "     (‑o‑)[_]", "      /|/", "       |  ▍▍", "      / \\"],
    "ask":    ["", "", "     (•_•)", "      /|\\", "       |", "      / \\"],
    "mailA":  ["", "", "     (•_•)", "      /|\\   ┌─┐", "       |    │ │", "      / \\   └┬┘"],
    "mailB":  ["", "", "     ( •_•)", "      /|\\   ┌─┐", "       |    │ │", "      / \\   └┬┘"],
    "mailC":  ["", "", "    (•_• )", "      /|\\   ┌─┐", "       |    │ │", "      / \\   └┬┘"],
    "mailWave": ["", "", "     (•o•)/", "      /|    ┌─┐", "       |    │ │", "      / \\   └┬┘"],
    "found":  ["", "", "     ( ^o^)", "      /|--  ┌─┐", "       |    │▄│", "      / \\   └┬┘"],
    # Reactions and the finish.
    "crouch": ["", "", "", "     (^o^)", "     /|_|\\", "     _/ \\_"],
    "air":    ["", "    \\(^o^)/", "       |", "      / \\", "", "      ' '"],
    "land":   ["", "", "    \\(^o^)/", "       |", "       |", "      / \\"],
    "high":   ["    \\(^o^)/", "       |", "      / \\", "", "    *     *", "      ' '"],
    "sparkA": ["", "   *       *", "    \\(^o^)/", "       |", "       |", "      / \\"],
    "sparkB": ["", " *           *", "    \\(^o^)/", "       |", "       |", "      / \\"],
    "nodA":   ["", "", "     (•_•)", "      /|\\", "       |", "      / \\"],
    "nodB":   ["", "", "     (-_-)b", "      /|", "       |", "      / \\"],
    "nodC":   ["", "", "     (•_•)b", "      /|", "       |", "      / \\"],
    "lift0":  ["", "", "", "     (>_<)", "     /   \\", "  o==_/ \\_==o"],
    "lift1":  ["", "", "     (>_<)", "      /|\\", "  o====|====o", "      / \\"],
    "lift2":  ["", "", "     (^o^)", "      /|\\", "  o====|====o", "      / \\"],
    "bye":    ["", "", "     (^_^)/", "      /|", "       |", "      / \\"],
    "rested": ["", "", "     (^_^)", "      /|\\", "       |", "      / \\"],
}

# The same drawing with its eyes shut, for the poses he stands still in.
POSES |= {
    f"{name}Blink": [row.replace("•", "-") for row in POSES[name]]
    for name in ("stand", "ask", "mailA", "mailB", "mailC")
}


class Strip(NamedTuple):
    """One lift: its drawings from bottom to top, the default seconds of each
    part of a rep (up, hold at the top, down, hold at the bottom), and which
    end a rep starts from."""
    poses: tuple[str, ...]
    seconds: tuple[float, float, float, float]
    from_top: bool = False


LIFTS: dict[str, Strip] = {
    "curl": Strip(("curl0", "rack", "mid"), (0.7, 0.35, 1.2, 0.3)),
    "press": Strip(("rack", "mid", "press2", "press3"), (0.8, 0.35, 1.3, 0.3)),
    "raise": Strip(("raise0", "raise1", "raise2"), (0.8, 0.3, 1.3, 0.3)),
    "pull": Strip(("pull0", "pull1", "pull2"), (0.9, 0.3, 1.5, 0.4)),
    "row": Strip(("hinge0", "row1", "row2"), (0.7, 0.35, 1.1, 0.25)),
    "calf": Strip(("calf0", "calf1"), (0.6, 0.4, 1.0, 0.2)),
    "crunch": Strip(("crunch0", "crunch1", "crunch2"), (0.8, 0.3, 1.2, 0.3)),
    "carry": Strip(("carry0", "carry1"), (0.5, 0.15, 0.5, 0.15)),
    "march": Strip(("march0", "march1"), (0.5, 0.15, 0.5, 0.15)),
    "squat": Strip(("squat0", "squat1", "squat2"), (0.9, 0.35, 1.4, 0.3), from_top=True),
    "hinge": Strip(("hinge0", "hinge1", "hinge2"), (0.9, 0.35, 1.4, 0.25), from_top=True),
    "push": Strip(("push0", "push1"), (0.8, 0.3, 1.2, 0.25), from_top=True),
    "bench": Strip(("bench0", "bench1", "bench2"), (0.8, 0.35, 1.3, 0.3), from_top=True),
}

HOLDS: dict[str, tuple[str, str, str]] = {
    name: (name, f"{name}T0", f"{name}T1")
    for name in ("plank", "hang", "sit", "stretch", "loaded", "still")
}

# Matched against the lower-cased exercise name, first match wins.
LIFT_RULES: tuple[tuple[str, str], ...] = (
    ("pull", r"(pull|chin|muscle)[- ]?ups?\b|pull-?downs?"),
    ("raise", r"(lateral|front|rear|side)( delt)? raise|\bfly|face pull|pull-?apart"
              r"|dislocate|arm circle|jumping jack|wall (slide|angel)"),
    ("calf", r"\bcalf|\bcalves"),
    ("curl", r"(?<!leg )curl"),
    ("squat", r"squat|lunge|step[- ]?up|leg press|pistol|wall[- ]?sit|box jump"),
    ("hinge", r"deadlift|\brdls?\b|hinge|good ?morning|(?<!leg )swing|hip thrust|bridge"
              r"|back extension|hyperextension|pull-?through|\bcleans?\b"),
    ("row", r"\brow(s|er|ing)?\b"),
    ("push", r"(push|press)[- ]?ups?\b|\bdips?\b|burpee|mountain climber"),
    ("bench", r"bench|floor press|chest press"),
    ("carry", r"\bcarry|\bcarries|farmer"),
    ("press", r"press\b|\bohp\b|overhead|thruster|\bjerks?\b|snatch"),
    ("crunch", r"crunch|sit[- ]?up|\bv[- ]?ups?\b|(leg|knee) raise|dead ?bug|twist|hollow"),
    ("march", r"walk|march|\bjog|\brun|high knees?|leg swing|\bbike|treadmill|skipping"),
)
HOLD_RULES: tuple[tuple[str, str], ...] = (
    ("plank", r"plank|\bl-?sit|hollow|push-?up hold|bird ?dog|dead ?bug"),
    ("hang", r"\bhang"),
    ("stretch", r"stretch|pigeon|couch|flexor|\bpose\b"),
    ("sit", r"wall[- ]?sit|squat|horse stance"),
    ("loaded", r"\bcarry|\bcarries|farmer"),
)

# What training earns him: heavier plates, then something to wear between lifts.
# Both depend on total sessions, so nothing he has earned is ever taken away.
PLATES = ((0, "o"), (10, "O"), (25, "8"), (50, "@"), (100, "█"))
HATS = ((0, ""), (20, ".-."), (150, "wWw"))
HAT_POSES = frozenset({  # he takes it off to lift, and to celebrate
    "stand", "waveA", "waveB", "lookL", "lookR", "yawn", "flex",
    "dozeA", "dozeB", "dreamA", "dreamB", "peek", "wakeA", "wakeB",
    "tapA", "tapB", "watchA", "watchB", "pauseA", "pauseB", "teaA", "teaB",
    "ask", "mailA", "mailB", "mailC", "mailWave", "found", "bye", "rested",
})
FLOOR_BOARDS = 5  # cells of floor on each side of his name; one is relaid per week trained


def _earned(tiers: tuple[tuple[int, str], ...], sessions: int) -> str:
    return [gear for needed, gear in tiers if max(0, sessions) >= needed][-1]


def _with_hat(rows: list[str], hat: str) -> list[str]:
    """Set `hat` on the head: centred, on the row above the face."""
    head = next(i for i, row in enumerate(rows) if "(" in row)
    left = cell_len(rows[head][:rows[head].index("(")])
    right = cell_len(rows[head][:rows[head].index(")")])
    start = (left + right - len(hat) + 1) // 2
    above = set_cell_size(rows[head - 1], ART_WIDTH)
    return [*rows[:head - 1], above[:start] + hat + above[start + len(hat):], *rows[head:]]


def floor(week_streak: int = 0) -> str:
    laid = max(0, min(FLOOR_BOARDS, week_streak))
    boards = "─" * (FLOOR_BOARDS - laid) + "━" * laid
    return f"{boards} Rep {boards[::-1]}"


def art(pose: str, sessions: int = 0, week_streak: int = 0) -> list[str]:
    """The drawing as ART_ROWS rows of exactly ART_WIDTH cells, gear included."""
    plate = _earned(PLATES, sessions)
    rows = [row.replace("o=", f"{plate}=").replace("=o", f"={plate}") for row in POSES[pose]]
    hat = _earned(HATS, sessions)
    if hat and pose.removesuffix("Blink") in HAT_POSES:
        rows = _with_hat(rows, hat)
    return [set_cell_size(row, ART_WIDTH) for row in rows] + [floor(week_streak)]
