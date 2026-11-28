"""Fill series (core/series.py, ops.fill_series, TUI `+` / :fill)."""

import pytest

from conftest import assert_undo_roundtrip
from treenode.core import ops
from treenode.core.series import next_in_series
from treenode.errors import ValidationError
from uihelp import run_ui

# Shared with frontend/src/lib/domain/series.test.ts (parity), keep in sync.
CASES: list[tuple[list[str], str | None]] = [
    (["Todos 2026-11-28"], "Todos 2026-11-29"),
    (["Todos 2026-12-31"], "Todos 2027-01-01"),
    (["2028-02-28"], "2028-02-29"),
    (["2026-02-30"], "2026-02-31"),  # not a date: the trailing number steps
    (["Week 9"], "Week 10"),
    (["Ch 09"], "Ch 10"),
    (["Item 0"], "Item 1"),
    (["v1.2"], "v1.3"),
    (["Week 1", "Week 3"], "Week 5"),
    (["v1.2", "v1.4"], "v1.6"),
    (["Item 3", "Item 2"], "Item 1"),
    (["Item 1", "Item 0"], None),
    (["2026-11-28", "2026-12-05"], "2026-12-12"),
    (["2026-01-31", "2026-03-31"], "2026-05-31"),
    (["Report 2026-01-31", "Report 2026-02-28"], "Report 2026-03-28"),
    (["Todos 2026-11-28", "Todos 2026-11-28"], "Todos 2026-11-29"),
    (["2026-W52"], "2026-W53"),
    (["2026-W53"], "2027-W01"),
    (["2020-W53"], "2021-W01"),
    (["2025-W53"], "2025-W54"),  # no week 53 in 2025: just a number
    (["Q4 2026"], "Q1 2027"),
    (["2026-Q4"], "2027-Q1"),
    (["2026 q2"], "2026 q3"),
    (["Q4"], "Q1"),
    (["q4"], "q1"),
    (["Q1", "Q3"], "Q1"),
    (["Nov"], "Dec"),
    (["Dec 2026"], "Jan 2027"),
    (["november"], "december"),
    (["SEP"], "OCT"),
    (["Sept"], "Oct"),
    (["May"], "Jun"),
    (["May 3"], "May 4"),
    (["Nov 2026", "Jan 2027"], "Mar 2027"),
    (["Feb", "Apr"], "Jun"),
    (["Monday"], "Tuesday"),
    (["Sun"], "Mon"),
    (["sat", "mon"], "wed"),
    (["FRIDAY"], "SATURDAY"),
    (["09:30"], "10:30"),
    (["23:30"], "00:30"),
    (["9:00", "9:15"], "9:30"),
    (["Mon 2026-11-30 todo 3"], "Mon 2026-11-30 todo 4"),
    (["Week 3 Mon", "Week 4 Mon"], "Week 5 Mon"),
    (["Monitor 3"], "Monitor 4"),
    (["Plain"], None),
    (["Item 99999999999999999"], None),
    (["9999-12-31"], None),
    (["Ünïcode 7 ✓"], "Ünïcode 8 ✓"),
    ([], None),
]


@pytest.mark.parametrize("names,want", CASES)
def test_next_in_series(names, want):
    assert next_in_series(names) == want


def test_fill_series_inserts_below_with_type_and_tags(store):
    t = ops.create_type(store, "Day")
    p = ops.create_node(store, "Journal")
    a = ops.create_node(store, "Todos 2026-11-28", p, type_id=t)
    ops.create_node(store, "Later", p)
    ops.add_manual_tags(store, [a], ["daily"])
    ops.set_notes(store, a, "not copied")

    nid = assert_undo_roundtrip(store, lambda: ops.fill_series(store, [a]))
    idx = store.index
    assert [idx.get(c).name for c in idx.children(p)] == [
        "Todos 2026-11-28", "Todos 2026-11-29", "Later"]
    assert idx.get(nid).type_id == t
    assert ops.effective_tags(store, nid).get("daily") == {"manual"}
    assert store.get("node", nid)["notes"] == ""


def test_fill_series_step_from_selection_and_errors(store):
    a = ops.create_node(store, "Week 1")
    b = ops.create_node(store, "Week 3")
    nid = ops.fill_series(store, [a, b])
    assert store.index.get(nid).name == "Week 5"
    assert store.index.get(nid).position == 2
    c = ops.create_node(store, "No pattern")
    with pytest.raises(ValidationError, match="no series pattern"):
        ops.fill_series(store, [c])
    with pytest.raises(ValidationError):
        ops.fill_series(store, [])


def test_tui_plus_key_and_fill_command(store):
    ops.create_node(store, "Todos 2026-11-28")
    ops.create_node(store, "Other")

    async def s(ui):
        await ui.press("plus")
        assert ui.visible() == ["Todos 2026-11-28", "Todos 2026-11-29", "Other"]
        assert ui.cursor_name == "Todos 2026-11-29"
        await ui.press("plus")
        assert ui.cursor_name == "Todos 2026-11-30"
        await ui.press("u")
        assert ui.visible() == ["Todos 2026-11-28", "Todos 2026-11-29", "Other"]
        await ui.goto("Other")
        await ui.press("plus")
        assert "no series pattern" in ui.status
        await ui.cmd("fill")
        assert len(ui.visible()) == 3
    run_ui(store, s)


def test_tui_fill_uses_selection_step(store):
    ops.create_node(store, "2026-11-28")
    ops.create_node(store, "2026-12-05")

    async def s(ui):
        await ui.press("space", "space")  # select both
        await ui.press("plus")
        assert ui.visible() == ["2026-11-28", "2026-12-05", "2026-12-12"]
    run_ui(store, s)
