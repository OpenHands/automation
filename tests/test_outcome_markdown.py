"""Rendering a table.v1 value as a GitHub Flavored Markdown table."""

import re

import pytest

from openhands.automation.outcome_markdown import render_table_markdown
from openhands.automation.outcome_shapes import MAX_TABLE_COLUMNS, MAX_TABLE_ROWS


PR_COLUMNS = [
    {"name": "pr", "title": "PR", "type": "string"},
    {"name": "status", "type": "string"},
    {"name": "lines", "type": "integer"},
]
ONE_COLUMN = [{"name": "text", "type": "string"}]
SPECIAL_CHARACTERS = ["|", "\\", "`", "[", "]", "<", ">", "*", "_"]


def render_cells(*cells, columns=None):
    columns = columns or ONE_COLUMN
    return render_table_markdown({"rows": [list(cells)]}, columns).splitlines()[2]


def cell_count(line: str) -> int:
    return len(re.split(r"(?<!\\)\|", line)) - 2


def test_the_example_in_the_issue_renders_character_for_character():
    value = {
        "rows": [
            [
                {
                    "v": "#818",
                    "href": "https://github.com/OpenHands/automation/pull/818",
                },
                "open",
                412,
            ],
            [{"v": "#817", "f": "#817 (merged)"}, "merged", None],
        ],
        "total_rows": 140,
    }

    assert render_table_markdown(value, PR_COLUMNS) == (
        "| PR | status | lines |\n"
        "| :-- | :-- | --: |\n"
        "| [#818](https://github.com/OpenHands/automation/pull/818) | open | 412 |\n"
        "| #817 (merged) | merged |  |\n"
        "\n"
        "Showing 2 of 140 rows."
    )


@pytest.mark.parametrize("character", SPECIAL_CHARACTERS)
def test_each_special_character_is_escaped(character):
    assert render_cells(f"a{character}b") == f"| a\\{character}b |"


def test_a_backslash_is_escaped_once_before_the_other_characters():
    assert render_cells("\\|") == "| \\\\\\| |"


@pytest.mark.parametrize(
    "text", ["a\nb", "a\r\nb", "a\rb", "a\u2028b", "a\u2029b", "a\x0bb", "a\x85b"]
)
def test_a_line_break_becomes_a_space(text):
    assert render_cells(text) == "| a b |"


def test_two_line_breaks_become_two_spaces():
    assert render_cells("a\n\nb") == "| a  b |"


def test_a_link_cell_is_a_markdown_link():
    cell = {"v": "#1", "href": "/pulls/1"}
    assert render_cells(cell) == "| [#1](/pulls/1) |"


def test_the_text_of_a_link_is_escaped_and_prefers_f():
    cell = {"v": "plain", "f": "a]b", "href": "https://example.com/x"}
    assert render_cells(cell) == "| [a\\]b](https://example.com/x) |"


@pytest.mark.parametrize(
    ("character", "encoded"),
    [
        ("(", "%28"),
        (")", "%29"),
        ("|", "%7C"),
        ("<", "%3C"),
        (">", "%3E"),
        ("`", "%60"),
    ],
)
def test_a_character_that_breaks_a_link_is_percent_encoded_in_the_href(
    character, encoded
):
    cell = {"v": "x", "href": f"https://example.com/a{character}b"}
    assert render_cells(cell) == f"| [x](https://example.com/a{encoded}b) |"


def test_an_href_keeps_the_characters_a_url_needs():
    href = "https://example.com/a%20b?q=1&r=2#frag_x*y[1]"
    assert render_cells({"v": "x", "href": href}) == f"| [x]({href}) |"


def test_f_is_shown_instead_of_v():
    assert render_cells({"v": "raw", "f": "Display"}) == "| Display |"


def test_v_is_shown_when_f_is_absent():
    assert render_cells({"v": "raw"}) == "| raw |"


def test_an_f_that_is_an_empty_string_hides_v():
    assert render_cells({"v": "raw", "f": ""}) == "|  |"


def test_a_null_cell_is_empty():
    assert render_cells(None) == "|  |"


def test_a_cell_with_a_null_v_is_empty():
    assert render_cells({"v": None}) == "|  |"


@pytest.mark.parametrize(
    ("column_type", "delimiter"),
    [
        ("number", "--:"),
        ("integer", "--:"),
        ("string", ":--"),
        ("boolean", ":--"),
        ("datetime", ":--"),
    ],
)
def test_only_number_columns_are_right_aligned(column_type, delimiter):
    columns = [{"name": "c", "type": column_type}]
    lines = render_table_markdown({"rows": []}, columns).splitlines()
    assert lines[1] == f"| {delimiter} |"


@pytest.mark.parametrize(
    ("column_type", "value", "text"),
    [
        ("boolean", True, "true"),
        ("boolean", False, "false"),
        ("integer", 412, "412"),
        ("integer", -3, "-3"),
        ("number", 0.5, "0.5"),
        ("number", 7, "7"),
        ("datetime", "2026-11-24T10:00:00Z", "2026-11-24T10:00:00Z"),
    ],
)
def test_a_scalar_cell_shows_its_json_form(column_type, value, text):
    columns = [{"name": "c", "type": column_type}]
    assert render_cells(value, columns=columns) == f"| {text} |"
    assert render_cells({"v": value}, columns=columns) == f"| {text} |"


def test_the_header_is_the_title_or_else_the_name():
    columns = [
        {"name": "pr", "title": "Pull request", "type": "string"},
        {"name": "status", "type": "string"},
    ]
    lines = render_table_markdown({"rows": []}, columns).splitlines()
    assert lines[0] == "| Pull request | status |"


def test_the_header_is_escaped():
    columns = [{"name": "a", "title": "a|b *c*", "type": "string"}]
    assert render_table_markdown({"rows": []}, columns).splitlines()[0] == (
        "| a\\|b \\*c\\* |"
    )


def test_an_empty_table_is_the_header_and_the_delimiter():
    assert render_table_markdown({"rows": []}, ONE_COLUMN) == "| text |\n| :-- |"


def test_an_empty_table_notes_the_rows_that_are_not_shown():
    value = {"rows": [], "total_rows": 5}
    assert render_table_markdown(value, ONE_COLUMN) == (
        "| text |\n| :-- |\n\nShowing 0 of 5 rows."
    )


def test_total_rows_larger_than_the_rows_adds_one_line_after_a_blank_line():
    value = {"rows": [["a"], ["b"]], "total_rows": 140}
    lines = render_table_markdown(value, ONE_COLUMN).splitlines()
    assert lines[-2:] == ["", "Showing 2 of 140 rows."]
    assert len(lines) == 6


@pytest.mark.parametrize("extra", [{}, {"total_rows": 2}])
def test_no_showing_line_when_every_row_is_shown(extra):
    value = {"rows": [["a"], ["b"]], **extra}
    assert render_table_markdown(value, ONE_COLUMN) == (
        "| text |\n| :-- |\n| a |\n| b |"
    )


def test_the_output_has_no_trailing_newline():
    value = {"rows": [["a"]], "total_rows": 9}
    assert not render_table_markdown(value, ONE_COLUMN).endswith("\n")
    assert not render_table_markdown({"rows": [["a"]]}, ONE_COLUMN).endswith("\n")


def hostile_cell(index):
    return {
        "v": f"a|b\n`c` [d] <e> *f* _g_ \\ {index}",
        "f": f"x|y\r\n[z]({index})",
        "href": f"https://example.com/p|q({index})",
    }


def test_a_table_at_the_caps_keeps_the_same_cell_count_in_every_row():
    columns = [
        {"name": f"c{i}", "title": f"t|{i}\n*", "type": "string"}
        for i in range(MAX_TABLE_COLUMNS)
    ]
    rows = [
        [hostile_cell(i * MAX_TABLE_COLUMNS + j) for j in range(MAX_TABLE_COLUMNS)]
        for i in range(MAX_TABLE_ROWS)
    ]

    lines = render_table_markdown(
        {"rows": rows, "total_rows": 500}, columns
    ).splitlines()

    table_lines = lines[: 2 + MAX_TABLE_ROWS]
    assert len(table_lines) == 2 + MAX_TABLE_ROWS
    assert {cell_count(line) for line in table_lines} == {MAX_TABLE_COLUMNS}
    assert lines[2 + MAX_TABLE_ROWS :] == ["", "Showing 20 of 500 rows."]


def test_a_cell_cannot_add_a_row():
    rows = [["a\n| injected |\n| --- |"]]
    lines = render_table_markdown({"rows": rows}, ONE_COLUMN).splitlines()
    assert len(lines) == 3
    assert cell_count(lines[2]) == 1


def test_the_same_input_gives_the_same_text():
    value = {"rows": [[hostile_cell(1)], [hostile_cell(2)]], "total_rows": 3}
    columns = ONE_COLUMN
    first = render_table_markdown(value, columns)
    assert render_table_markdown(value, columns) == first


def test_rendering_does_not_change_the_value():
    value = {"rows": [[{"v": "a|b", "href": "/x(1)"}]], "total_rows": 2}
    before = repr(value)
    render_table_markdown(value, ONE_COLUMN)
    assert repr(value) == before


@pytest.mark.parametrize(
    ("value", "message"),
    [
        ({"rows": [["a", "b"]]}, "table.rows[0] must be a list of 1 cells"),
        ({"rows": [[5]]}, "table.rows[0][0] is not a string"),
        ({"rows": [[{"v": "x", "href": "javascript:alert(1)"}]]}, "href"),
        ({"rows": [[{"v": "x", "href": "http://example.com"}]]}, "href"),
        ({"rows": "no"}, "table.rows must be a list"),
        ({"rows": [], "total_rows": -1}, "total_rows"),
    ],
)
def test_a_value_that_is_not_a_valid_table_is_refused(value, message):
    with pytest.raises(ValueError, match=re.escape(message)):
        render_table_markdown(value, ONE_COLUMN)
