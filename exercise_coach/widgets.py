"""The look: colour tokens, big numerals, bars, marks, and the frame's geometry.

Pure building blocks that know nothing about workouts: values in, Rich `Text`
out. ui.py fills them with a session's data. Two rules hold everywhere:

- Words from a cassette become a `Text` through `flat`, never a markup string,
  so "Row [paused]" shows its brackets instead of being parsed as a tag.
- Colours are xterm palette indexes, so tmux looks the same with or without
  truecolor.
"""

import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass

from rich import box
from rich.cells import cell_len, chop_cells
from rich.console import Group
from rich.panel import Panel
from rich.text import Text

# ---------------------------------------------------------------------------
# Colour tokens: one meaning each
# ---------------------------------------------------------------------------

WORK = "color(80)"         # your move
REST = "color(214)"        # resting, get ready, setup notes
HOT = "color(230)"         # the last seconds of a clock; a set landing
LATE = "color(203)"        # rest is over; something failed
LATE_BG = "color(52)"      # card background while rest is over
LATE_PULSE = "color(88)"   # that background for the first half second
DONE = "color(114)"        # recorded, on target, beaten, a running hold
SHORT = "color(177)"       # a set that came up short: effort, not an error
REP = "color(177)"         # the buddy, and the waiting screen
BRIGHT = "color(231)"      # the load numeral; numerals on the red card
MUTED = "color(245)"       # labels, key words, finished rows
FAINT = "color(240)"       # lines, never words (except the volume keys)
TRACK = "color(238)"       # the empty part of a time bar
MUTED_ON_LATE = "color(252)"  # MUTED is too dim on the red card

DOT = "  •  "


# ---------------------------------------------------------------------------
# Text that fits
# ---------------------------------------------------------------------------

def flat(value: object) -> str:
    """Cassette text as one printable line: control characters (newlines, tabs,
    escape sequences) would break the frame or reach the terminal, and half an
    emoji cannot be written anywhere."""
    return re.sub(r"[\x00-\x1f\x7f-\x9f\ud800-\udfff]+", " ", str(value))


def text(value: object, style: str = "") -> Text:
    return Text(flat(value), style=style, no_wrap=True)


def cut(line: Text, width: int) -> Text:
    """`line` in at most `width` cells, ending in "…" when it was longer."""
    line = line.copy()
    line.no_wrap = True
    if line.cell_len > width:
        line.truncate(max(1, width), overflow="ellipsis")
    return line


def squeeze(name: Text, tails: Sequence[Text], width: int, pad: int = 0) -> Text:
    """`name` followed by the first of `tails` that fits.

    `tails` go from most to least detailed. When not even the last one fits,
    the name gives way: a load is never what gets dropped first. `pad` lines
    names up in a column, as long as there is room for it."""
    name = Text(no_wrap=True).append_text(name)  # its style must not reach the tail

    def padded(cells: int) -> Text:
        line = name.copy()
        line.append(" " * (cells - line.cell_len))
        return line

    column = max(pad, name.cell_len)
    for tail in tails:
        if column + tail.cell_len <= width:
            return padded(column).append_text(tail)
    room = width - tails[-1].cell_len
    if room >= name.cell_len:
        return padded(room).append_text(tails[-1])
    if room >= min(8, name.cell_len):
        return cut(name, room).append_text(tails[-1])
    return cut(name.copy().append_text(tails[-1]), width)


def wrap(words: object, width: int) -> list[str]:
    """Word-wrap by terminal cells, so wide characters count double. A word
    longer than the line is split; blank lines are dropped."""
    width = max(2, width)
    lines = []
    for paragraph in str(words).splitlines():
        line = ""
        for word in flat(paragraph).split():
            if line and cell_len(line) + 1 + cell_len(word) <= width:
                line += f" {word}"
                continue
            if line:
                lines.append(line)
            *full, line = chop_cells(word, width)
            lines += full
        if line:
            lines.append(line)
    return lines


def _fill(rows: Sequence[Text], count: int) -> list[Text]:
    """Exactly `count` rows, blank below."""
    return list(rows)[:count] + [Text("") for _ in range(count - len(rows))]


# ---------------------------------------------------------------------------
# Clocks
# ---------------------------------------------------------------------------

def clock(seconds: int) -> str:
    """ "47" below a minute, then "1:24", then "1:02:33"."""
    return str(max(0, seconds)) if seconds < 60 else stopwatch(seconds)


def stopwatch(seconds: int) -> str:
    """Like `clock`, but always with minutes: "0:47"."""
    minutes, secs = divmod(max(0, seconds), 60)
    hours, minutes = divmod(minutes, 60)
    return f"{hours}:{minutes:02d}:{secs:02d}" if hours else f"{minutes}:{secs:02d}"


def seconds_left(remaining: float, total: float) -> int:
    """The number a countdown shows: the second in progress counts, but the
    first frame never shows more than the whole."""
    return min(int(total), int(remaining) + 1)


# ---------------------------------------------------------------------------
# Big numerals: a 3x5 pixel font at any scale
# ---------------------------------------------------------------------------

GLYPHS = {
    "0": ("111", "101", "101", "101", "111"),
    "1": ("010", "110", "010", "010", "111"),
    "2": ("111", "001", "111", "100", "111"),
    "3": ("111", "001", "111", "001", "111"),
    "4": ("101", "101", "111", "001", "001"),
    "5": ("111", "100", "111", "001", "111"),
    "6": ("111", "100", "111", "101", "111"),
    "7": ("111", "001", "010", "010", "010"),
    "8": ("111", "101", "111", "101", "111"),
    "9": ("111", "101", "111", "001", "111"),
    ":": ("0", "1", "0", "1", "0"),
    ".": ("0", "0", "0", "0", "1"),
    "+": ("000", "010", "111", "010", "000"),
    "×": ("000", "101", "010", "101", "000"),
    "_": ("000", "000", "000", "000", "111"),
    "‖": ("11011", "11011", "11011", "11011", "11011"),
    "↓": ("00100", "00100", "11111", "01110", "00100"),
    "✓": ("00001", "00011", "10110", "11100", "01000"),
}

_HALF_BLOCKS = {"11": "█", "10": "▀", "01": "▄", "00": " "}


def big_width(numeral: str, scale: int) -> int:
    return sum(len(GLYPHS[c][0]) + 1 for c in numeral) * scale - scale


def big_rows(scale: int) -> int:
    return (5 * scale + 1) // 2


def big(numeral: str, scale: int, style: str) -> list[Text]:
    """`numeral` in big_rows(scale) rows. One font pixel is `scale` cells wide
    and `scale` half-rows tall."""
    pixels = ["0".join(GLYPHS[c][y] for c in numeral) for y in range(5)]
    halves = ["".join(p * scale for p in row) for row in pixels for _ in range(scale)]
    if len(halves) % 2:
        halves.append("0" * len(halves[0]))
    lines = []
    for upper, lower in zip(halves[::2], halves[1::2], strict=True):
        blocks = "".join(_HALF_BLOCKS[a + b] for a, b in zip(upper, lower, strict=True))
        line = Text(no_wrap=True).append(blocks, style=style)
        # Same colour behind full blocks: fonts with line gaps show no seams.
        line.highlight_regex("█+", f"{style} on {style}")
        lines.append(line)
    return lines


def largest_scale(numeral: str, scale: int, width: int, rows: int) -> int:
    """The largest scale up to `scale` at which `numeral` fits, or 0."""
    if not numeral or any(c not in GLYPHS for c in numeral):
        return 0
    for k in range(scale, 0, -1):
        if big_width(numeral, k) <= width and big_rows(k) <= rows:
            return k
    return 0


def numerals(
    numeral: str, scale: int, width: int, rows: int, style: str,
    labels: Sequence[Text] = (), second: tuple[str, str] | None = None,
) -> list[Text]:
    """The card's main number, as large as `scale`, `width` and `rows` allow.

    `labels` sit right of it, on its base line, and go when they do not fit.
    `second` is (number, unit) of the load: one scale smaller, in a column that
    depends only on `scale`, so it stays put while a rep count is typed. With
    no room for even the smallest numeral this is one line of plain text."""
    if rows < 1:
        return []
    limit, column, small = width, 0, 0
    if second is not None:
        number, unit = second
        column = big_width("00", scale) + 11
        small = largest_scale(
            number, max(1, scale - 1), width - column - (cell_len(unit) + 1 if unit else 0), rows,
        )
        if small and largest_scale(numeral, scale, column - 2, rows):
            limit = column - 2
        else:
            small = 0

    k = largest_scale(numeral, scale, limit, rows)
    if not k:
        line = Text(no_wrap=True).append(flat(numeral), style=f"bold {style}")
        for label in labels:
            line.append("  ").append_text(label)
        return [cut(line, width)]

    small = min(small, k)  # a very long numeral is the smaller one
    lines = big(numeral, k, style)
    label_width = max((label.cell_len for label in labels), default=0)
    if labels and len(labels) <= len(lines) and big_width(numeral, k) + 2 + label_width <= limit:
        for line, label in zip(lines[-len(labels):], labels, strict=True):
            line.append("  ").append_text(label)
    if small:
        load = big(number, small, BRIGHT)
        for line, part in zip(lines[-len(load):], load, strict=True):
            line.append(" " * (column - line.cell_len)).append_text(part)
        if unit:
            lines[-1].append(f" {unit}", style=MUTED)
    return lines


# ---------------------------------------------------------------------------
# Bars, marks, and the progress track
# ---------------------------------------------------------------------------

def time_bar(fraction: float, width: int, style: str, track: str = TRACK) -> Text:
    """A bar whose length is time left, in eighths of a cell. Empty means act."""
    units = round(min(1.0, max(0.0, fraction)) * width * 8)
    full, eighths = divmod(units, 8)
    bar = Text("█" * full, style=f"{style} on {style}", no_wrap=True)
    if eighths:
        bar.append(" ▏▎▍▌▋▊▉"[eighths], style=f"{style} on {track}")
    bar.append(" " * (width - bar.cell_len), style=f"on {track}")
    return bar


# state: (glyph, colour); "now" takes the screen's accent
MARKS = {
    "done": ("✓", DONE),
    "beat": ("▴", DONE),
    "short": ("▾", SHORT),
    "now": ("▸", ""),
    "todo": (" ", MUTED),
    "skip": (" ", MUTED),
}

Mark = tuple[str, str]  # (state, reps as shown)


def set_marks(
    rounds: Sequence[Sequence[Mark]], width: int, accent: str, *,
    active: int = 0, flash: tuple[int, int] | None = None, colour: str = "",
) -> Text:
    """One mark per set: `rounds[r][e]` is round r of exercise e.

    Too wide: only the `active` exercise, then its marks without numbers.
    `flash` is the (round, exercise) that just landed; `colour` paints the
    whole row (the paused card)."""
    def draw(exercises: Sequence[int], numbers: bool = True) -> Text:
        line = Text(no_wrap=True)
        for r, marks in enumerate(rounds):
            if r:
                line.append("   " if len(exercises) > 1 else "  " if numbers else "")
            for i, e in enumerate(exercises):
                state, reps = marks[e]
                glyph, style = MARKS[state]
                if colour:
                    style = colour
                elif (r, e) == flash:
                    style = f"bold {HOT}"
                elif state == "now":
                    style = f"bold {accent}"
                shown = f"{glyph}{reps}" if numbers else glyph.replace(" ", "-")
                line.append(" " if i else "").append(shown, style=style)
        return line

    everyone = range(len(rounds[0])) if rounds else ()
    for line in (draw(everyone), draw([active]) if rounds else Text("")):
        if line.cell_len <= width:
            return line
    return cut(draw([active], numbers=False), width)


_SEGMENTS = {
    "done": ("━", DONE),
    "beat": ("━", DONE),
    "short": ("━", SHORT),
    "skip": ("┄", FAINT),
    "todo": ("─", FAINT),
}


def track(
    groups: Sequence[Sequence[str]], width: int, accent: str, *,
    current: tuple[int, int] | None = None, flash: tuple[int, int] | None = None,
) -> Text | None:
    """The whole workout as one segment per set, a space between groups.
    `current` and `flash` are (group, set). None when a cell each is too much."""
    total = sum(len(group) for group in groups)
    size = min(4, (width - max(0, len(groups) - 1)) // max(1, total))
    if size < 1:
        return None
    line = Text(no_wrap=True)
    for g, states in enumerate(groups):
        line.append(" " if g else "")
        for s, state in enumerate(states):
            glyph, style = _SEGMENTS[state]
            if (g, s) == flash:
                style = HOT
            elif (g, s) == current:
                glyph, style = "━", accent
            line.append(glyph * size, style=style)
    return line


# ---------------------------------------------------------------------------
# Key line
# ---------------------------------------------------------------------------

Hint = tuple[str, str]  # (key, what it does)


def key_line(hints: Sequence[Hint], width: int, rows: int = 1) -> list[Text]:
    """Exactly `rows` lines of bold keys and muted words. Whole hints wrap onto
    the next line; when they do not fit, the gaps shrink from three to two."""
    lines: list[Text] = []
    for gap in ("   ", "  "):
        lines = [Text(" ", no_wrap=True)]
        for key, word in hints:
            hint = Text.assemble((flat(key), "bold"), (f" {flat(word)}", MUTED))
            line = lines[-1]
            if line.cell_len > 1:
                if line.cell_len + len(gap) + hint.cell_len <= width:
                    line.append(gap)
                else:
                    line = Text(" ", no_wrap=True)
                    lines.append(line)
            line.append_text(hint)
        if len(lines) <= rows:
            break
    return [cut(line, width) for line in _fill(lines, rows)]


def header(left: Text, right: str, width: int, warning: str = "") -> Text:
    """The top line: what is playing, and where in it. The title gives way."""
    tail = Text(no_wrap=True)
    if warning:
        tail.append(flat(warning), style=f"bold {LATE}").append("  " if right else "")
    tail.append(flat(right), style=MUTED).append(" ")
    line = cut(Text(" ", no_wrap=True).append_text(left), max(1, width - tail.cell_len - 2))
    line.append(" " * (width - line.cell_len - tail.cell_len)).append_text(tail)
    return cut(line, width)


# ---------------------------------------------------------------------------
# Geometry: a function of the terminal and the workout, never of the screen
# ---------------------------------------------------------------------------

REP_COLUMN = 25          # the buddy's column, right of the card
REP_COLUMN_FROM = 60     # terminal columns at which it appears
KEYS_ONE_ROW_FROM = 76
WIDE_FROM = (150, 26)    # columns and rows at which the plan moves beside the card
CARD_CHROME = 8          # borders, three head rows, three foot rows


@dataclass(frozen=True)
class Geometry:
    width: int       # of the frame
    left: int        # margins around it
    top: int
    wide: bool       # plan left of the card
    compact: bool    # no border, no buddy
    head_h: int
    plan_w: int
    plan_h: int
    gap: int         # blank row between plan and card
    card_w: int
    card_h: int
    scale: int       # of the numerals
    rep_w: int
    line_h: int      # the buddy's one-liner, or the caption row
    keys_h: int


def geometry(width: int, height: int, plan_rows: int, buddy: bool = True) -> Geometry:
    """Lay out the frame. `plan_rows` is what the full plan of this workout
    needs. The card gets the largest numerals that leave three plan rows."""
    rep_w = REP_COLUMN if buddy and width >= REP_COLUMN_FROM else 0
    line_h = 0 if rep_w else 1
    keys_h = 1 if width >= KEYS_ONE_ROW_FROM else 2
    if height < 15 + keys_h + line_h:
        return _compact_geometry(width, height)

    wide = width >= WIDE_FROM[0] and height >= WIDE_FROM[1]
    frame_w = WIDE_FROM[0] if wide else width
    plan_w = 50 if wide else frame_w
    card_w = frame_w - rep_w - (plan_w + 2 if wide else 0)
    chrome = 2 + keys_h + line_h  # header, progress, keys, buddy or caption line
    scale = next(
        (k for k in (5, 4, 3)
         if big_width("8:88", k) <= card_w - 4
         and height - chrome - big_rows(k) - CARD_CHROME >= 3),
        2,
    )
    card_h = big_rows(scale) + CARD_CHROME
    room = height - chrome - card_h
    if wide:
        plan_h = max(card_h, min(plan_rows, height - chrome - 2))
        gap = 1
        total = chrome + plan_h + 2
    else:
        plan_h = min(plan_rows, room)
        gap = 1 if room > plan_h else 0
        total = chrome + card_h + plan_h + gap
    return Geometry(
        width=frame_w, left=(width - frame_w) // 2, top=max(0, (height - total) // 3),
        wide=wide, compact=False, head_h=1, plan_w=plan_w, plan_h=plan_h, gap=gap,
        card_w=card_w, card_h=card_h, scale=scale, rep_w=rep_w, line_h=line_h, keys_h=keys_h,
    )


def _compact_geometry(width: int, height: int) -> Geometry:
    """Short tmux panes: everything but the card and the progress line goes,
    header last."""
    head_h, keys_h = int(height >= 6), int(height >= 5)
    return Geometry(
        width=width, left=0, top=0, wide=False, compact=True, head_h=head_h,
        plan_w=width, plan_h=0, gap=0, card_w=width,
        card_h=max(1, height - head_h - 1 - keys_h), scale=2 if height >= 11 else 1,
        rep_w=0, line_h=0, keys_h=keys_h,
    )


def window(rows: Sequence[Text], current: int, height: int) -> list[Text]:
    """`height` rows of the plan, from the current one on; the last row counts
    what is hidden."""
    if height <= 0 or not rows:
        return _fill([], height)
    if len(rows) <= height:
        return _fill(rows, height)
    if height == 1:
        return [rows[max(0, current)]]
    shown = height - 1
    top = max(0, min(current, len(rows) - shown))
    below = len(rows) - top - shown
    return [*rows[top:top + shown], hidden_row(top, below)]


def hidden_row(above: int, below: int) -> Text:
    counts = [f"{n} {side}" for n, side in ((above, "above"), (below, "below")) if n]
    return Text(f"    … {' · '.join(counts)}", style=MUTED, no_wrap=True)


# ---------------------------------------------------------------------------
# The card
# ---------------------------------------------------------------------------

# A row that knows how to fit itself, or a finished one that gets cut.
Line = Text | Callable[[int], Text]
# (width, rows, scale) -> at most `rows` lines, which end up bottom aligned.
Body = Callable[[int, int, int], list[Text]]


def _fit(line: Line, width: int) -> Text:
    return cut(line if isinstance(line, Text) else line(width), width)


def _on_late(line: Text) -> Text:
    """Lift muted words on the red card, where grey is too dim to read."""
    line = line.copy()
    line.spans = [
        span._replace(style=MUTED_ON_LATE) if span.style == MUTED else span
        for span in line.spans
    ]
    if line.style == MUTED:
        line.style = MUTED_ON_LATE
    return line


def boxed(
    rows: Sequence[Text], title: str, accent: str, width: int, height: int,
    *, right: str = "", background: str = "",
) -> Panel:
    """The one box style: title on the left of the border, state on the right."""
    label = Text(flat(title), style=f"bold {accent}")
    if right:
        right = cut(text(right), max(1, width - 9 - label.cell_len)).plain
        rule = width - 8 - label.cell_len - cell_len(right)
        label.append(f" {'─' * rule}", style=f"not bold {accent}").append(f" {right}")
    return Panel(
        Text("\n").join(rows), box=box.ROUNDED, title=label, title_align="left",
        border_style=accent, width=width, height=height, padding=(0, 1),
        style=f"on {background}" if background else "",
    )


@dataclass(frozen=True)
class Card:
    """What the active panel says, without a size: three head rows, a body of
    numerals, three foot rows. An unused row stays blank, so nothing moves
    between screens. `render_layout` sizes it."""
    title: str
    accent: str
    head: tuple[Line, ...] = ()
    body: Body | None = None
    foot: tuple[Line, ...] = ()     # marks, time bar, remark
    timed: bool = False             # the time bar matters more than the marks
    note: str = ""                  # wrapped into the foot; numerals shrink before it is cut
    background: str = ""
    hints: tuple[Hint, ...] = ()
    slot: tuple[int, int] | None = None  # (round, exercise) being performed

    def _edges(self, width: int) -> tuple[list[Text], list[Text], list[Text]]:
        note = [Text(line, style=REST, no_wrap=True) for line in wrap(self.note, width)]
        return (
            _fill([_fit(line, width) for line in self.head], 3),
            _fill([_fit(line, width) for line in self.foot], 3),
            note,
        )

    def _body_rows(self, width: int, rows: int, scale: int) -> list[Text]:
        lines = self.body(width, rows, scale)[:rows] if self.body and rows > 0 else []
        return _fill([], rows - len(lines)) + [_fit(line, width) for line in lines]

    def full_rows(self, width: int, rows: int, scale: int) -> list[Text]:
        """rows + 6 lines: head, `rows` of numerals, foot."""
        head, foot, note = self._edges(width)
        space = rows + 3
        if len(note) > space:  # the last resort before cutting a note
            head, space = head[:2], space + 1
        if len(note) > space:
            note = [*note[:space - 1], cut(note[space - 1].append(" …"), width)]
        if self.body is None:
            return head + _fill(note or foot, space)
        if note:
            foot = note if len(note) >= 3 else [*_fill(note, 2), foot[2]]
        return head + self._body_rows(width, space - len(foot), scale) + foot

    def compact_rows(self, width: int, height: int, scale: int) -> list[Text]:
        """`height` lines for a short pane, handed out by importance: numerals,
        head 1, clock or marks, head 2, the other of the two, remark, head 3."""
        head, foot, note = self._edges(width)
        needed = 1 + len(note)
        k = next((k for k in range(scale, 0, -1) if big_rows(k) + needed <= height), 0)
        rows = big_rows(k) if k else int(height > len(note))
        if self.body is None:
            rows = 0
        if note:
            wanted = [head[0], *note, head[1], foot[2], head[2]]
            below = [*note, foot[2]]
        else:
            marks, bar, remark = foot
            first, second = (bar, marks) if self.timed else (marks, bar)
            wanted = [head[0], first, head[1], second, remark, head[2]]
            below = foot
        kept = {id(line) for line in wanted[:max(0, height - rows)]}
        lines = [
            *(line for line in head if id(line) in kept),
            *self._body_rows(width, rows, max(1, k)),
            *(line for line in below if id(line) in kept),
        ]
        return _fill(lines, height)

    def render(self, geom: Geometry) -> Panel | list[Text]:
        """A box of exactly card_w x card_h, or bare rows when compact."""
        if geom.compact:
            rows = self.compact_rows(geom.card_w, geom.card_h, geom.scale)
        else:
            rows = self.full_rows(geom.card_w - 4, big_rows(geom.scale), geom.scale)
        if self.background:
            rows = [_on_late(row) for row in rows]
        if geom.compact:
            return rows
        return boxed(
            rows, self.title, self.accent, geom.card_w, geom.card_h,
            background=self.background,
        )

    def __rich_console__(self, console, options):
        """Printed on its own: the box at the available width."""
        yield self.render(geometry(options.max_width, 24, 0, buddy=False))


# ---------------------------------------------------------------------------
# The menu box
# ---------------------------------------------------------------------------

MENU_LABEL = 42  # cells before the status column


@dataclass(frozen=True)
class MenuRow:
    label: str
    status: str = ""
    muted: bool = False


@dataclass(frozen=True)
class Menu:
    """A scrolling list that takes the place of plan, card and buddy. `prompt`
    is a line of its own under the rows (typed digits, a question)."""
    title: str
    rows: tuple[MenuRow, ...]
    cursor: int = 0
    prompt: str = ""
    prompt_style: str = REST
    hints: tuple[Hint, ...] = ()
    accent: str = WORK

    def _row(self, index: int, width: int) -> Text:
        row, selected = self.rows[index], index == self.cursor
        style = f"bold {self.accent}" if selected else MUTED if row.muted else ""
        name = text(f"{'❯' if selected else ' '} {flat(row.label)}")
        status = text(f" {flat(row.status)}" if row.status else "")
        line = squeeze(name, [status], width, pad=MENU_LABEL + 2)
        line.style = style
        return line

    def lines(self, width: int, height: int) -> list[Text]:
        prompt = [
            Text(line, style=f"bold {self.prompt_style}", no_wrap=True)
            for line in wrap(self.prompt, width)
        ][:max(0, height - 1)]
        if prompt and height >= len(prompt) + 4:
            prompt.insert(0, Text(""))
        room = max(1, height - len(prompt))
        total = len(self.rows)
        if total <= room:
            return [self._row(i, width) for i in range(total)] + prompt
        # One row less than fits: the last one counts what is hidden.
        shown = max(1, room - 1)
        top = max(0, min(self.cursor - shown // 2, total - shown))
        rows = [self._row(i, width) for i in range(top, top + shown)]
        if room > 1:
            rows.append(hidden_row(top, total - top - shown))
        return rows + prompt

    def render(self, width: int, height: int):
        if height < 3:  # no room for a box
            return Group(*_fill(self.lines(width, height), height))
        return boxed(
            _fill(self.lines(width - 4, height - 2), height - 2),
            self.title, self.accent, width, height,
        )

    def __rich_console__(self, console, options):
        width = options.max_width
        prompt = len(wrap(self.prompt, width - 4))
        yield self.render(width, len(self.rows) + (prompt + 1 if prompt else 0) + 2)
