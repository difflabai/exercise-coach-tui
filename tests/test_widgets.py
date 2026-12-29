"""Tests for exercise_coach.widgets: the look's building blocks, which know
nothing about workouts. Whole screens are tested in test_ui.py."""

from io import StringIO

import pytest
from rich.cells import cell_len
from rich.console import Console
from rich.text import Text

from exercise_coach import widgets
from exercise_coach.widgets import (
    DONE,
    GLYPHS,
    HOT,
    LATE,
    LATE_BG,
    MUTED,
    MUTED_ON_LATE,
    REST,
    SHORT,
    WORK,
    Card,
    Menu,
    MenuRow,
    big,
    big_rows,
    big_width,
    clock,
    cut,
    flat,
    geometry,
    header,
    key_line,
    numerals,
    seconds_left,
    set_marks,
    squeeze,
    stopwatch,
    text,
    time_bar,
    track,
    window,
    wrap,
)

SIZES = [(50, 20), (80, 24), (100, 40), (200, 50)]


def printed(renderable, width: int = 80) -> list[str]:
    console = Console(file=StringIO(), record=True, width=width)
    console.print(renderable)
    return console.export_text().splitlines()


def style_at(line: Text, words: str) -> str:
    """The styles that apply where `words` starts in `line`."""
    at = line.plain.index(words)
    spans = [str(span.style) for span in line.spans if span.start <= at < span.end]
    return " ".join([str(line.style), *spans]).strip()


# ---------------------------------------------------------------------------
# Text that fits
# ---------------------------------------------------------------------------

class TestText:
    def test_markup_and_emoji_codes_stay_literal(self):
        assert printed(text("Row [bold]wide[/bold] [/] :fire:")) == [
            "Row [bold]wide[/bold] [/] :fire:"
        ]

    def test_control_characters_cannot_reach_the_terminal(self):
        assert flat("Row\n\x1b[2Jheavy\tone") == "Row [2Jheavy one"

    def test_non_strings_are_shown_not_crashed_on(self):
        assert flat(70) == "70"

    def test_cut_marks_what_it_cut(self):
        assert cut(Text("Goblet Squat"), 8).plain == "Goblet …"
        assert cut(Text("Squat"), 8).plain == "Squat"

    def test_cut_counts_cells_not_characters(self):
        assert cut(Text("懸垂懸垂懸垂"), 7).cell_len <= 7

    def test_cut_leaves_the_original_alone(self):
        line = Text("Goblet Squat")
        cut(line, 4)
        assert line.plain == "Goblet Squat"


class TestSqueeze:
    TAILS = [Text("9 reps · 3s eccentric | 45 lbs"), Text("9 reps | 45 lbs")]

    def test_the_first_tail_that_fits_wins(self):
        assert squeeze(Text("Row "), self.TAILS, 40).plain == "Row 9 reps · 3s eccentric | 45 lbs"
        assert squeeze(Text("Row "), self.TAILS, 20).plain == "Row 9 reps | 45 lbs"

    def test_a_long_name_gives_way_before_the_load(self):
        line = squeeze(Text("Alternating Arm Curls "), self.TAILS, 28)
        assert line.plain == "Alternating …9 reps | 45 lbs"

    def test_padding_shrinks_before_the_name(self):
        assert squeeze(Text("Row"), self.TAILS, 40, pad=20).plain == f"{'Row':<20}9 reps | 45 lbs"
        assert squeeze(Text("Row"), self.TAILS, 20, pad=20).plain == f"{'Row':<5}9 reps | 45 lbs"

    def test_the_names_style_stays_on_the_name(self):
        line = squeeze(Text("Next ", style=MUTED), [Text("45 lbs")], 40)
        assert MUTED in style_at(line, "Next")
        assert MUTED not in style_at(line, "45 lbs")

    @pytest.mark.parametrize("width", range(1, 40))
    def test_never_wider_than_asked(self, width):
        line = squeeze(Text("Alternating Arm Curls "), self.TAILS, width, pad=25)
        assert line.cell_len <= width


class TestWrap:
    def test_wraps_on_words(self):
        assert wrap("Set up by the wall.", 10) == ["Set up by", "the wall."]

    def test_paragraphs_start_new_lines_and_blank_ones_go(self):
        assert wrap("Warm up.\n\nBreathe.", 20) == ["Warm up.", "Breathe."]

    def test_a_word_longer_than_the_line_is_split_not_lost(self):
        assert "".join(wrap("a" * 25, 10)) == "a" * 25

    def test_wide_characters_count_double(self):
        assert all(cell_len(line) <= 9 for line in wrap("懸垂 " * 8, 9))

    def test_nothing_to_wrap(self):
        assert wrap("", 10) == []


# ---------------------------------------------------------------------------
# Clocks
# ---------------------------------------------------------------------------

def test_clock_shows_minutes_only_from_a_minute():
    assert [clock(s) for s in (0, 47, 59, 60, 84, 3723)] == [
        "0", "47", "59", "1:00", "1:24", "1:02:03",
    ]


def test_stopwatch_always_shows_minutes():
    assert [stopwatch(s) for s in (0, 9, 84, 3723)] == ["0:00", "0:09", "1:24", "1:02:03"]


def test_seconds_left_counts_the_second_in_progress():
    assert seconds_left(83.5, 120) == 84
    assert seconds_left(0.2, 120) == 1


def test_seconds_left_never_starts_above_the_whole():
    assert seconds_left(120.0, 120) == 120


# ---------------------------------------------------------------------------
# Numerals
# ---------------------------------------------------------------------------

class TestBigNumerals:
    @pytest.mark.parametrize("glyph", GLYPHS)
    def test_every_glyph_is_five_rows_of_equal_width(self, glyph):
        rows = GLYPHS[glyph]
        assert len(rows) == 5
        assert len({len(row) for row in rows}) == 1
        assert set("".join(rows)) <= {"0", "1"}

    @pytest.mark.parametrize("scale", [1, 2, 3, 4, 5])
    @pytest.mark.parametrize("numeral", ["1:24", "+18", "3×9", "62.5", "✓"])
    def test_size_is_what_big_width_and_big_rows_say(self, numeral, scale):
        lines = big(numeral, scale, WORK)
        assert len(lines) == big_rows(scale)
        assert {line.cell_len for line in lines} == {big_width(numeral, scale)}

    def test_drawing(self):
        assert [line.plain for line in big("7", 2, WORK)] == [
            "██████", "    ██", "  ██  ", "  ██  ", "  ██  ",
        ]

    def test_full_blocks_get_the_same_background(self):
        assert f"{WORK} on {WORK}" in style_at(big("8", 3, WORK)[0], "█")


class TestNumerals:
    def draw(self, numeral="9", scale=3, width=51, rows=8, **options) -> list[str]:
        return [line.plain for line in numerals(numeral, scale, width, rows, WORK, **options)]

    def test_labels_sit_on_the_base_line(self):
        lines = self.draw(labels=[Text("+2"), Text("reps")])
        assert lines[-2].endswith("█  +2")
        assert lines[-1].endswith("▀  reps")

    def test_labels_go_when_they_do_not_fit(self):
        assert not any("left" in line for line in self.draw(width=12, labels=[Text("left")]))

    def test_a_label_keeps_its_own_colour(self):
        lines = numerals("9", 3, 51, 8, WORK, [Text("reps", style=MUTED)])
        assert style_at(lines[-1], "reps") == MUTED

    def test_a_string_too_wide_steps_down(self):
        assert len(self.draw("1:24", width=30)) == big_rows(2)

    def test_a_string_too_tall_steps_down(self):
        assert len(self.draw(rows=6)) == big_rows(2)

    def test_text_when_not_even_the_smallest_fits(self):
        assert self.draw("+18", rows=2, labels=[Text("over")]) == ["+18  over"]

    def test_a_load_is_never_taller_than_a_long_numeral(self):
        lines = self.draw("100000", second=("50", "lbs"))
        assert lines[-1].endswith("lbs")

    def test_text_for_what_the_font_lacks(self):
        assert self.draw("8-12") == ["8-12"]

    def test_nothing_without_a_row(self):
        assert self.draw(rows=0) == []

    @pytest.mark.parametrize("scale,width", [(2, 46), (3, 51), (3, 76), (4, 71), (5, 71), (5, 94)])
    def test_the_load_stays_put_while_digits_are_typed(self, scale, width):
        columns = set()
        for numeral, label in (("9", "reps"), ("1", "of 9"), ("11", "+2"), ("100", "+91")):
            lines = self.draw(
                numeral, scale=scale, width=width, rows=big_rows(scale),
                labels=[Text(label)], second=("70", "lbs"),
            )
            assert lines[-1].endswith(" lbs")
            assert max(map(len, lines)) <= width
            columns.add(lines[-1].rindex(" lbs"))
        assert len(columns) == 1

    def test_a_load_that_does_not_fit_is_left_out(self):
        assert not any("lbs" in line for line in self.draw(width=30, second=("70", "lbs")))


# ---------------------------------------------------------------------------
# Bars, marks, track
# ---------------------------------------------------------------------------

class TestTimeBar:
    @pytest.mark.parametrize("fraction,blocks", [
        (1.0, "████"), (0.5, "██  "), (0.0, "    "), (3 / 32, "▍   "), (7 / 32, "▉   "),
        (2.0, "████"), (-1.0, "    "),
    ])
    def test_length_is_the_fraction_in_eighths(self, fraction, blocks):
        assert time_bar(fraction, 4, REST).plain == blocks

    def test_always_exactly_as_wide_as_asked(self):
        assert {time_bar(i / 97, 33, REST).cell_len for i in range(98)} == {33}


class TestSetMarks:
    STRAIGHT = [[("done", "9")], [("beat", "11")], [("short", "7")], [("now", "9")], [("todo", "9")]]
    SUPERSET = [
        [("done", "10"), ("done", "20")], [("done", "10"), ("now", "20")],
        [("todo", "10"), ("todo", "20")],
    ]

    def test_shapes_differ_not_only_colours(self):
        line = set_marks(self.STRAIGHT, 40, WORK)
        assert line.plain == "✓9  ▴11  ▾7  ▸9   9"
        assert style_at(line, "▴") == DONE
        assert style_at(line, "▾") == SHORT
        assert style_at(line, "▸") == f"bold {WORK}"

    def test_superset_spacing(self):
        assert set_marks(self.SUPERSET, 40, WORK).plain == "✓10 ✓20   ✓10 ▸20    10  20"

    def test_too_wide_keeps_the_active_exercise(self):
        assert set_marks(self.SUPERSET, 16, WORK, active=1).plain == "✓20  ▸20   20"

    def test_still_too_wide_drops_the_numbers(self):
        assert set_marks(self.STRAIGHT, 6, WORK).plain == "✓▴▾▸-"

    def test_the_set_that_just_landed_is_lit(self):
        line = set_marks(self.STRAIGHT, 40, WORK, flash=(0, 0))
        assert HOT in style_at(line, "✓")

    def test_one_colour_for_the_paused_card(self):
        line = set_marks(self.STRAIGHT, 40, WORK, colour=MUTED)
        assert {str(span.style) for span in line.spans} == {MUTED}

    def test_no_rounds(self):
        assert set_marks([], 40, WORK).plain == ""


class TestTrack:
    GROUPS = [["done"], ["done", "short", "todo"], ["skip", "skip"]]

    def test_one_segment_per_set(self):
        assert track(self.GROUPS, 8, WORK).plain == "━ ━━─ ┄┄"

    def test_segments_grow_to_four_cells_at_most(self):
        assert track(self.GROUPS, 60, WORK).plain == "━━━━ ━━━━━━━━──── ┄┄┄┄┄┄┄┄"

    def test_current_and_flash(self):
        line = track(self.GROUPS, 8, WORK, current=(1, 2), flash=(1, 1))
        assert line.plain == "━ ━━━ ┄┄"
        assert [str(span.style) for span in line.spans][:4] == [DONE, DONE, HOT, WORK]

    def test_none_when_a_cell_each_is_too_much(self):
        assert track(self.GROUPS, 7, WORK) is None


# ---------------------------------------------------------------------------
# Key line and header
# ---------------------------------------------------------------------------

class TestKeyLine:
    HINTS = [("Enter", "go"), ("s", "skip"), ("b", "back"), ("p", "pause")]

    def test_one_line(self):
        [line] = key_line(self.HINTS, 80)
        assert line.plain == " Enter go   s skip   b back   p pause"
        assert style_at(line, "Enter") == "bold"
        assert style_at(line, "go") == MUTED

    def test_gaps_shrink_before_anything_goes(self):
        assert key_line(self.HINTS, 36)[0].plain == " Enter go  s skip  b back  p pause"

    def test_whole_hints_wrap(self):
        assert [line.plain for line in key_line(self.HINTS, 17, rows=2)] == [
            " Enter go  s skip", " b back  p pause",
        ]

    def test_always_as_many_rows_as_asked(self):
        assert len(key_line([], 80, rows=2)) == 2
        assert len(key_line(self.HINTS, 10, rows=1)) == 1


class TestHeader:
    def test_title_left_place_right(self):
        assert header(Text("Push Day"), "MAIN 4/6", 30).plain == " Push Day            MAIN 4/6 "

    def test_the_title_gives_way_to_the_warning(self):
        line = header(Text("A very long title indeed"), "MAIN 4/6", 40, "! no voice")
        assert line.plain.endswith("…  ! no voice  MAIN 4/6 ")
        assert LATE in style_at(line, "! no voice")
        assert line.cell_len == 40


# ---------------------------------------------------------------------------
# Geometry
# ---------------------------------------------------------------------------

class TestGeometry:
    @pytest.mark.parametrize("size,scale,card,plan_h,rep_w", [
        # The table in the design spec, for a plan of 12 rows.
        ((50, 24), 3, (50, 16), 3, 0),
        ((60, 24), 2, (35, 13), 7, 25),
        ((72, 24), 3, (47, 16), 4, 25),
        ((80, 20), 2, (55, 13), 4, 25),
        ((80, 23), 3, (55, 16), 4, 25),
        ((80, 24), 3, (55, 16), 5, 25),
        ((100, 24), 4, (75, 18), 3, 25),
        ((100, 40), 5, (75, 21), 12, 25),
        ((120, 40), 5, (95, 21), 12, 25),
        ((160, 50), 5, (73, 21), 21, 25),
    ])
    def test_the_documented_sizes(self, size, scale, card, plan_h, rep_w):
        geom = geometry(*size, plan_rows=12)
        assert (geom.scale, (geom.card_w, geom.card_h), geom.plan_h, geom.rep_w) == (
            scale, card, plan_h, rep_w,
        )

    def test_short_panes_are_compact(self):
        geom = geometry(80, 14, plan_rows=12)
        assert geom.compact
        assert (geom.card_w, geom.card_h, geom.scale) == (80, 11, 2)

    def test_wide_terminals_get_a_centred_frame(self):
        geom = geometry(200, 50, plan_rows=12)
        assert (geom.wide, geom.width, geom.left) == (True, 150, 25)

    @pytest.mark.parametrize("buddy", [True, False])
    def test_everything_fits_at_any_size(self, buddy):
        for width in range(1, 210, 7):
            for height in range(3, 70):
                for plan_rows in (0, 5, 12, 60):
                    g = geometry(width, height, plan_rows, buddy)
                    middle = max(g.card_h, g.plan_h) + 2 if g.wide else g.card_h + g.plan_h + g.gap
                    assert g.top + g.head_h + middle + g.line_h + 1 + g.keys_h <= height
                    side = g.plan_w + 2 if g.wide else 0
                    assert g.left + side + g.card_w + g.rep_w <= max(width, 1)


class TestWindow:
    ROWS = [Text(f"row {i}") for i in range(7)]

    def plain(self, current: int, height: int) -> list[str]:
        return [row.plain for row in window(self.ROWS, current, height)]

    def test_everything_when_it_fits(self):
        assert self.plain(3, 9) == [*(f"row {i}" for i in range(7)), "", ""]

    def test_starts_at_the_current_row_and_counts_the_hidden(self):
        assert self.plain(3, 3) == ["row 3", "row 4", "    … 3 above · 2 below"]

    def test_near_the_end_fills_from_above(self):
        assert self.plain(6, 4) == ["row 4", "row 5", "row 6", "    … 4 above"]

    def test_from_the_start(self):
        assert self.plain(0, 3) == ["row 0", "row 1", "    … 5 below"]

    def test_a_single_row_is_the_current_one(self):
        assert self.plain(3, 1) == ["row 3"]

    def test_no_room(self):
        assert self.plain(3, 0) == []


# ---------------------------------------------------------------------------
# Card
# ---------------------------------------------------------------------------

def sample_card(**changes) -> Card:
    options = {
        "title": "Rest", "accent": REST,
        "head": (Text("head one"), Text("head two"), Text("head three")),
        "body": lambda width, rows, scale: numerals("47", scale, width, rows, REST),
        "foot": (Text("the marks"), Text("the bar"), Text("the remark")),
    }
    return Card(**{**options, **changes})


class TestCard:
    @pytest.mark.parametrize("size", SIZES)
    def test_a_box_of_exactly_the_geometry(self, size):
        geom = geometry(*size, plan_rows=12)
        lines = printed(sample_card().render(geom), width=size[0])
        assert len(lines) == geom.card_h
        assert {cell_len(line.rstrip()) for line in lines} == {geom.card_w}
        for words in ("Rest", "head one", "head three", "the marks", "the bar", "the remark"):
            assert any(words in line for line in lines)

    def test_unused_rows_stay_blank_so_nothing_moves(self):
        geom = geometry(80, 24, plan_rows=12)
        full = printed(sample_card().render(geom))
        bare = printed(sample_card(head=(Text("head one"),), foot=()).render(geom))
        assert full[4:12] == bare[4:12]

    def test_a_note_uses_the_foot(self):
        rows = sample_card(note="Grab chalk.").full_rows(51, 8, 3)
        assert [row.plain for row in rows[-3:]] == ["Grab chalk.", "", "the remark"]

    @pytest.mark.parametrize("words", [10, 60, 110])
    def test_numerals_shrink_before_a_note_is_cut(self, words):
        note = " ".join(f"word{i}" for i in range(words))
        rows = sample_card(note=note).full_rows(75, 13, 5)
        assert len(rows) == 19
        shown = " ".join(row.plain for row in rows)
        assert note in " ".join(shown.split())

    def test_a_note_beyond_all_room_says_so(self):
        rows = sample_card(note="word " * 500).full_rows(46, 5, 2)
        assert len(rows) == 11
        assert rows[-1].plain.endswith("…")

    def test_muted_words_are_lifted_on_the_red_card(self):
        card = sample_card(head=(Text("grey", style=MUTED),), background=LATE_BG)
        body = card.render(geometry(80, 24, plan_rows=12)).renderable
        assert MUTED_ON_LATE in style_at(body, "grey")

    @pytest.mark.parametrize("height,kept", [
        (11, {"head one", "head two", "head three", "the marks", "the bar", "the remark"}),
        (8, {"head one", "the bar", "head two"}),
        (7, {"head one", "the bar"}),
        (6, {"head one"}),
    ])
    def test_compact_rows_are_handed_out_by_importance(self, height, kept):
        rows = [row.plain for row in sample_card(timed=True).compact_rows(80, height, 2)]
        assert len(rows) == height
        assert sum("█" in row for row in rows) == 5
        assert {row for row in rows if row.isascii() and row} == kept

    def test_compact_marks_come_first_without_a_clock(self):
        rows = [row.plain for row in sample_card().compact_rows(80, 7, 2)]
        assert "the marks" in rows
        assert "the bar" not in rows

    def test_the_last_row_is_the_number_as_text(self):
        assert [row.plain for row in sample_card().compact_rows(80, 1, 1)] == ["47"]

    def test_compact_shows_the_note_too(self):
        rows = [row.plain for row in sample_card(note="Grab chalk.").compact_rows(80, 8, 2)]
        assert "Grab chalk." in rows

    def test_brackets_in_a_title_are_literal(self):
        lines = printed(sample_card(title="Rest [b]").render(geometry(80, 24, plan_rows=12)))
        assert "Rest [b]" in lines[0]


def test_boxed_state_sits_on_the_right_of_the_border():
    top = printed(widgets.boxed([Text("a")], "Log", REST, 40, 3, right="✓ Posted"), width=40)[0]
    assert top.startswith("╭─ Log ─")
    assert top.endswith(" ✓ Posted ─╮")
    assert cell_len(top) == 40


# ---------------------------------------------------------------------------
# Menu
# ---------------------------------------------------------------------------

class TestMenu:
    def make(self, count: int = 30, **options) -> Menu:
        rows = tuple(MenuRow(f"{i + 1:>2}. Lift {i + 1} [x]", "0/3") for i in range(count))
        return Menu("Jump to", rows, **options)

    @pytest.mark.parametrize("size", SIZES)
    @pytest.mark.parametrize("cursor", [0, 13, 29])
    def test_the_cursor_is_always_visible(self, size, cursor):
        lines = printed(self.make(cursor=cursor).render(*size), width=size[0])
        assert len(lines) == size[1]
        assert max(map(cell_len, lines)) <= size[0]
        assert any(f"❯ {cursor + 1:>2}. Lift {cursor + 1} [x]" in line for line in lines)

    def test_counts_what_is_hidden(self):
        lines = self.make(cursor=14).lines(60, 11)
        assert len(lines) == 11
        assert lines[-1].plain.strip() == "… 9 above · 11 below"

    def test_statuses_line_up_and_survive_a_long_label(self):
        menu = Menu("Jump to", (MenuRow("1. Row", "✓ done"), MenuRow("2. " + "long " * 30, "2/3")))
        short, long = menu.lines(60, 10)
        assert short.plain.index("✓ done") == widgets.MENU_LABEL + 3
        assert long.plain.endswith("2/3")
        assert long.cell_len <= 60

    def test_the_prompt_gets_its_own_line(self):
        lines = [line.plain for line in self.make(4, prompt="Go to row: 2_").lines(60, 12)]
        assert lines[-2:] == ["", "Go to row: 2_"]

    def test_the_prompt_never_hides_the_cursor(self):
        menu = self.make(cursor=9, prompt="Redo? y = yes, any other key = no")
        for height in range(2, 12):
            lines = menu.lines(60, height)
            assert len(lines) <= height
            assert any("❯" in line.plain for line in lines)

    def test_printed_on_its_own_it_shows_every_row(self):
        lines = printed(self.make(prompt="Go to row: 2_"))
        assert sum("Lift" in line for line in lines) == 30
        assert any("Go to row: 2_" in line for line in lines)
