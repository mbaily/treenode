"""Fill series (core/series.py, ops.fill_series, TUI `+` / :fill)."""

import random

import pytest

from conftest import assert_undo_roundtrip, dump, fuzz_seeds, index_snapshot
from treenode.core import ops
from treenode.core.check import check
from treenode.core.fields import CANCELLED, YES_NO_KINDS
from treenode.core.index import NodeIndex
from treenode.core.series import next_in_series
from treenode.core.store import Store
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

    (nid,) = assert_undo_roundtrip(store, lambda: ops.fill_series(store, [a]))
    idx = store.index
    assert [idx.get(c).name for c in idx.children(p)] == [
        "Todos 2026-11-28", "Todos 2026-11-29", "Later"]
    assert idx.get(nid).type_id == t
    assert ops.effective_tags(store, nid).get("daily") == {"manual"}
    assert store.get("node", nid)["notes"] == ""


def test_fill_series_step_from_selection_and_errors(store):
    a = ops.create_node(store, "Week 1")
    b = ops.create_node(store, "Week 3")
    (nid,) = ops.fill_series(store, [a, b])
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


# ---- fill preview: offsets, today, up to today (g +, web Fill…) ----------------

T = (2026, 11, 30)   # a Monday


def test_series_names_offsets_counts_and_today():
    from treenode.core.series import can_jump_to_today, series_names
    assert series_names(["Journal 2026-11-25"]) == ["Journal 2026-11-26"]
    assert series_names(["Journal 2026-11-25"], offset=3, count=2) == ["Journal 2026-11-28", "Journal 2026-11-29"]
    assert series_names(["Journal 2026-11-25"], offset=0, today=T) == ["Journal 2026-11-30"]
    assert series_names(["Journal 2026-11-25"], offset=-1, count=2, today=T) == [
        "Journal 2026-11-29", "Journal 2026-11-30"]
    assert series_names(["2026-11-01", "2026-11-08"], offset=0, count=2, today=T) == ["2026-11-30", "2026-12-07"]
    assert series_names(["Week 9"], offset=3, count=2) == ["Week 12", "Week 13"]
    assert series_names(["Week 9"], today=T) is None and not can_jump_to_today(["Week 9"])
    # today in each calendar kind, in the slot's own style
    assert series_names(["2026-W40"], 0, today=T) == ["2026-W49"]
    assert series_names(["Q1"], 0, today=T) == ["Q4"]
    assert series_names(["2026 q1"], 0, today=T) == ["2026 q4"]
    assert series_names(["Nov 2025"], 0, today=T) == ["Nov 2026"]
    assert series_names(["JANUARY"], 0, today=T) == ["NOVEMBER"]
    assert series_names(["fri"], 0, today=T) == ["mon"]
    assert series_names(["x"]) is None
    assert series_names(["Week 9"], count=0) is None


def test_series_up_to_today():
    from treenode.core.series import MAX_FILL, series_up_to_today
    assert series_up_to_today(["Journal 2026-11-27"], T) == [
        "Journal 2026-11-28", "Journal 2026-11-29", "Journal 2026-11-30"]
    assert series_up_to_today(["Journal 2026-11-30"], T) == []
    assert series_up_to_today(["Journal 2026-12-03"], T) == []
    assert series_up_to_today(["2026-11-01", "2026-11-08"], T) == ["2026-11-15", "2026-11-22", "2026-11-29"]
    assert series_up_to_today(["2026-W46"], T) == ["2026-W47", "2026-W48", "2026-W49"]
    assert series_up_to_today(["Aug 2026"], T) == ["Sep 2026", "Oct 2026", "Nov 2026"]
    assert series_up_to_today(["Fri"], T) == ["Sat", "Sun", "Mon"]
    assert series_up_to_today(["Mon"], T) == []
    assert series_up_to_today(["Week 9"], T) == []
    assert len(series_up_to_today(["1990-01-01"], T)) == MAX_FILL


def test_fill_series_with_names_is_one_undo_step(store):
    p = ops.create_node(store, "Journal")
    a = ops.create_node(store, "Day 2026-11-25", p)
    ops.add_manual_tags(store, [a], ["daily"])
    ops.create_node(store, "Later", p)
    new = assert_undo_roundtrip(store, lambda: ops.fill_series(
        store, [a], ["Day 2026-11-29", "Day 2026-11-30"]))
    idx = store.index
    assert [idx.get(c).name for c in idx.children(p)] == [
        "Day 2026-11-25", "Day 2026-11-29", "Day 2026-11-30", "Later"]
    assert all(ops.effective_tags(store, n).get("daily") == {"manual"} for n in new)
    with pytest.raises(ValidationError):
        ops.fill_series(store, [a], [])
    with pytest.raises(ValidationError):
        ops.fill_series(store, [a], [" "])
    with pytest.raises(ValidationError, match="at most"):
        ops.fill_series(store, [a], ["x"] * 401)


def test_sync_fill_series_op(tmp_path):
    from starlette.testclient import TestClient

    from treenode.core.store import Store
    from treenode.web.app import create_app
    store = Store.open(tmp_path / "w.db", session="web")
    try:
        p = ops.create_node(store, "Journal")
        a = ops.create_node(store, "Day 2026-11-25", p)
        ops.create_node(store, "Later", p)
        c = TestClient(create_app(store), base_url="http://testserver")
        r = c.post("/api/sync/push", headers={"X-Requested-With": "treenode"}, json={
            "client_id": "c1", "ops": [{"op_id": "o1", "type": "node.fill_series",
                                        "ts": "2030-01-01T00:00:00.000001Z", "payload": {
                                            "temp_ids": [-5, -6], "names": ["Day 2026-11-29", "Day 2026-11-30"],
                                            "parent_id": p, "position": 1, "type_id": None, "tags": ["daily"]}}]})
        body = r.json()
        assert body["results"][0]["status"] == "applied", body
        new = body["results"][0]["ids"]
        assert body["id_map"]["node"] == {"-5": new[0], "-6": new[1]}
        store.sync()
        assert [store.index.get(i).name for i in store.index.children(p)] == [
            "Day 2026-11-25", "Day 2026-11-29", "Day 2026-11-30", "Later"]
        assert store.read("SELECT label FROM undo_group ORDER BY id DESC LIMIT 1")[0]["label"] == "Fill series"
        assert ops.effective_tags(store, new[1]).get("daily") == {"manual"}
    finally:
        store.close()


def test_tui_fill_preview_screen(store):
    from datetime import date, timedelta
    today = date.today()
    d = lambda n: (today + timedelta(days=n)).isoformat()   # noqa: E731
    ops.create_node(store, f"Day {d(-4)}")
    ops.create_node(store, "Other")

    async def s(ui):
        await ui.press("g", "plus")
        assert ui.screen_name == "FillScreen"
        await ui.press("up", "up")              # 3 days after the last
        await ui.press("pageup")                # ×2
        await ui.press("enter")
        assert ui.visible() == [f"Day {d(-4)}", f"Day {d(-1)}", f"Day {d(0)}", "Other"]
        assert ui.cursor_name == f"Day {d(0)}"
        await ui.press("u")                     # one undo step for both
        assert ui.visible() == [f"Day {d(-4)}", "Other"]

        await ui.goto(f"Day {d(-4)}")
        await ui.press("g", "plus", "ctrl+o", "enter")   # up to today
        assert ui.visible() == [f"Day {d(-4)}", f"Day {d(-3)}", f"Day {d(-2)}", f"Day {d(-1)}",
                                f"Day {d(0)}", "Other"]
        await ui.press("u")
        await ui.goto(f"Day {d(-4)}")
        await ui.press("g", "plus", "ctrl+t", "down", "enter")   # today, then one earlier
        assert ui.visible() == [f"Day {d(-4)}", f"Day {d(-1)}", "Other"]
        await ui.press("u")
        await ui.goto(f"Day {d(-4)}")
        await ui.press("g", "plus", "ctrl+u")
        await ui.type("Custom name")
        await ui.press("enter")
        assert ui.visible() == [f"Day {d(-4)}", "Custom name", "Other"]
        await ui.goto("Other")
        await ui.press("g", "plus")
        assert "no series pattern" in ui.status
        await ui.goto(f"Day {d(-4)}")
        await ui.press("g", "plus", "escape")
        assert ui.screen_name == "TreeScreen" and len(ui.visible()) == 3
    run_ui(store, s)


def _subtree_outline(store, root_id: int) -> list[tuple[int, str]]:
    out: list[tuple[int, str]] = []

    def walk(nid: int, depth: int) -> None:
        for c in store.index.children(nid):
            out.append((depth, store.index.get(c).name))
            walk(c, depth + 1)

    walk(root_id, 0)
    return out


def test_fill_series_carry_uncompleted_recursive(store):
    from treenode.core.fields import CANCELLED

    task_t = ops.create_type(store, "Task")
    t_comp = ops.add_field_def(store, "type", task_t, "completed", "checkbox", allow_cancelled=True)
    bool_t = ops.create_type(store, "BoolTask")
    b_comp = ops.add_field_def(store, "type", bool_t, "Completed", "boolean")

    journal = ops.create_node(store, "Journal")
    # Even if the source node itself is marked completed, carry-over scans its children
    day1 = ops.create_node(store, "Day 2026-12-01", journal, type_id=task_t)
    ops.set_field_value(store, day1, t_comp, True)

    # 1. Direct uncompleted task with notes, manual tag, and ad-hoc field -> kept with all data
    open1 = ops.create_node(store, "Open task", day1, type_id=task_t, notes="remember milk")
    ops.add_manual_tags(store, [open1], ["errand"])
    est_def = ops.add_field_def(store, "node", open1, "est", "integer")
    ops.set_field_value(store, open1, est_def, 30)

    # 2. Completed parent with uncompleted child -> BOTH excluded
    done_p = ops.create_node(store, "Done parent", day1, type_id=task_t)
    ops.set_field_value(store, done_p, t_comp, True)
    ops.create_node(store, "Uncompleted under done", done_p, type_id=task_t)

    # 3. Cancelled parent with uncompleted child -> BOTH excluded
    canc_p = ops.create_node(store, "Cancelled parent", day1, type_id=task_t)
    ops.set_field_value(store, canc_p, t_comp, CANCELLED)
    ops.create_node(store, "Uncompleted under cancelled", canc_p, type_id=task_t)

    # 4. Uncompleted parent with mixed children + empty plain child
    open_p = ops.create_node(store, "Parent open", day1, type_id=task_t)
    done_sub = ops.create_node(store, "Done sub", open_p, type_id=task_t)
    ops.set_field_value(store, done_sub, t_comp, True)
    ops.create_node(store, "Open sub", open_p, type_id=task_t)
    empty_plain = ops.create_node(store, "Empty plain sub", open_p)
    done_in_empty = ops.create_node(store, "Done in empty", empty_plain, type_id=task_t)
    ops.set_field_value(store, done_in_empty, t_comp, True)

    # 5. Uncompleted parent whose children are ALL completed -> parent still kept (without kids)
    open_all_done = ops.create_node(store, "Open parent all done kids", day1, type_id=task_t)
    kid_done = ops.create_node(store, "Done kid", open_all_done, type_id=task_t)
    ops.set_field_value(store, kid_done, t_comp, True)

    # 6. Plain container chain wrapping an uncompleted boolean 'Completed' task -> kept
    plain_keep = ops.create_node(store, "Work", day1)
    nested_plain = ops.create_node(store, "Urgent", plain_keep)
    ops.create_node(store, "Deep bool task", nested_plain, type_id=bool_t)
    done_bool = ops.create_node(store, "Done bool task", nested_plain, type_id=bool_t)
    ops.set_field_value(store, done_bool, b_comp, True)

    # 7. Plain container with only completed children + empty plain leaf -> pruned
    plain_prune = ops.create_node(store, "Pruned group", day1)
    done_in_plain = ops.create_node(store, "Done in group", plain_prune, type_id=task_t)
    ops.set_field_value(store, done_in_plain, t_comp, True)
    ops.create_node(store, "Plain leaf", day1)

    # 8. Ad-hoc 'completed' checkbox unchecked -> kept; non-boolean 'completed' string -> pruned
    adhoc_open = ops.create_node(store, "Adhoc open", day1)
    ops.add_field_def(store, "node", adhoc_open, "completed", "checkbox")
    non_bool = ops.create_node(store, "String completed", day1)
    s_def = ops.add_field_def(store, "node", non_bool, "completed", "string")
    ops.set_field_value(store, non_bool, s_def, "no")

    expected = [
        (0, "Open task"),
        (0, "Parent open"),
        (1, "Open sub"),
        (0, "Open parent all done kids"),
        (0, "Work"),
        (1, "Urgent"),
        (2, "Deep bool task"),
        (0, "Adhoc open"),
    ]
    preview = ops.carry_uncompleted_preview(store, day1)
    assert [(d, name) for _, d, name in preview] == expected

    # Default fill_series does NOT carry over
    (plain_next,) = ops.fill_series(store, [day1])
    assert store.index.children(plain_next) == []
    assert store.undo() is not None

    # Multi-node fill with carry_uncompleted=True puts carried tree ONLY under the last node, in one undo step
    src_before = _subtree_outline(store, day1)
    created = assert_undo_roundtrip(
        store,
        lambda: ops.fill_series(
            store, [day1], ["Day 2026-12-02", "Day 2026-12-03"], carry_uncompleted=True
        ),
    )
    day2, day3 = created
    assert store.index.children(day2) == []
    assert _subtree_outline(store, day3) == expected
    assert store.get("node", day3)["expanded"] == 1
    # Source node untouched as history
    assert _subtree_outline(store, day1) == src_before

    # Verify cloned node preserved notes, manual tags, and ad-hoc field values
    cloned_open1 = store.index.children(day3)[0]
    assert store.get("node", cloned_open1)["notes"] == "remember milk"
    assert ops.effective_tags(store, cloned_open1).get("errand") == {"manual"}
    vals = {d.name: ops.node_values(store, cloned_open1).get(d.id) for d in ops.node_fields(store, cloned_open1)}
    assert vals["est"] == 30


def test_fill_series_carry_uncompleted_move(store):
    from treenode.core.fields import CANCELLED

    task_t = ops.create_type(store, "Task")
    t_comp = ops.add_field_def(store, "type", task_t, "completed", "checkbox", allow_cancelled=True)
    bool_t = ops.create_type(store, "BoolTask")
    b_comp = ops.add_field_def(store, "type", bool_t, "Completed", "boolean")

    journal = ops.create_node(store, "Journal")
    day1 = ops.create_node(store, "Day 2026-12-01", journal, type_id=task_t)
    ops.set_field_value(store, day1, t_comp, True)

    # 1. Direct uncompleted task -> moved whole (same ID)
    open1 = ops.create_node(store, "Open task", day1, type_id=task_t, notes="remember milk")
    ops.add_manual_tags(store, [open1], ["errand"])
    est_def = ops.add_field_def(store, "node", open1, "est", "integer")
    ops.set_field_value(store, open1, est_def, 30)

    # 2. Completed & cancelled parents -> remain on source untouched
    done_p = ops.create_node(store, "Done parent", day1, type_id=task_t)
    ops.set_field_value(store, done_p, t_comp, True)
    ops.create_node(store, "Uncompleted under done", done_p, type_id=task_t)

    canc_p = ops.create_node(store, "Cancelled parent", day1, type_id=task_t)
    ops.set_field_value(store, canc_p, t_comp, CANCELLED)
    ops.create_node(store, "Uncompleted under cancelled", canc_p, type_id=task_t)

    # 3. Uncompleted parent with mixed children (completed sub, open sub, plain note) -> moved whole intact!
    open_p = ops.create_node(store, "Parent open", day1, type_id=task_t)
    done_sub = ops.create_node(store, "Done sub", open_p, type_id=task_t)
    ops.set_field_value(store, done_sub, t_comp, True)
    open_sub = ops.create_node(store, "Open sub", open_p, type_id=task_t)
    note_sub = ops.create_node(store, "Sub note", open_p)

    # 4. Pure plain container wrapping only uncompleted children -> plain container moves whole (no empty shell!)
    pure_plain = ops.create_node(store, "Personal", day1)
    personal_task = ops.create_node(store, "Buy milk", pure_plain, type_id=task_t)

    # 5. Mixed plain container chain (has both completed & uncompleted) -> plain containers split (cloned),
    #    uncompleted leaf moves (same ID), completed stays under original containers on day1
    mixed_plain = ops.create_node(store, "Work", day1)
    nested_plain = ops.create_node(store, "Urgent", mixed_plain)
    deep_bool = ops.create_node(store, "Deep bool task", nested_plain, type_id=bool_t)
    done_bool = ops.create_node(store, "Done bool task", nested_plain, type_id=bool_t)
    ops.set_field_value(store, done_bool, b_comp, True)

    # 6. Plain leaf -> stays on source
    ops.create_node(store, "Plain leaf", day1)

    expected_dest = [
        (0, "Open task"),
        (0, "Parent open"),
        (1, "Done sub"),
        (1, "Open sub"),
        (1, "Sub note"),
        (0, "Personal"),
        (1, "Buy milk"),
        (0, "Work"),
        (1, "Urgent"),
        (2, "Deep bool task"),
    ]
    preview = ops.carry_uncompleted_preview(store, day1, mode="move")
    assert [(d, name) for _, d, name in preview] == expected_dest

    created = assert_undo_roundtrip(
        store,
        lambda: ops.fill_series(
            store, [day1], ["Day 2026-12-02", "Day 2026-12-03"],
            carry_uncompleted=True, carry_mode="move",
        ),
    )
    day2, day3 = created
    assert store.index.children(day2) == []
    assert _subtree_outline(store, day3) == expected_dest
    assert store.get("node", day3)["expanded"] == 1

    # Moved nodes kept their exact IDs!
    day3_kids = store.index.children(day3)
    assert day3_kids[0] == open1
    assert day3_kids[1] == open_p
    assert store.index.children(open_p) == [done_sub, open_sub, note_sub]
    assert day3_kids[2] == pure_plain
    assert store.index.children(pure_plain) == [personal_task]
    # Split plain container got new IDs, while Deep bool task kept its ID!
    cloned_work = day3_kids[3]
    assert cloned_work != mixed_plain
    cloned_urgent = store.index.children(cloned_work)[0]
    assert cloned_urgent != nested_plain
    assert store.index.children(cloned_urgent) == [deep_bool]

    # Source day1 only keeps completed/cancelled items, mixed containers' completed history, and plain leaf
    assert _subtree_outline(store, day1) == [
        (0, "Done parent"),
        (1, "Uncompleted under done"),
        (0, "Cancelled parent"),
        (1, "Uncompleted under cancelled"),
        (0, "Work"),
        (1, "Urgent"),
        (2, "Done bool task"),
        (0, "Plain leaf"),
    ]
    # Preserved data on moved node
    assert store.get("node", open1)["notes"] == "remember milk"
    assert ops.effective_tags(store, open1).get("errand") == {"manual"}
    vals = {d.name: ops.node_values(store, open1).get(d.id) for d in ops.node_fields(store, open1)}
    assert vals["est"] == 30


def test_sync_fill_series_carry_uncompleted(tmp_path):
    from starlette.testclient import TestClient

    from treenode.core.store import Store
    from treenode.web.app import create_app

    store = Store.open(tmp_path / "carry.db", session="web")
    try:
        task_t = ops.create_type(store, "Task")
        t_comp = ops.add_field_def(store, "type", task_t, "completed", "checkbox")
        journal = ops.create_node(store, "Journal")
        day1 = ops.create_node(store, "Day 2026-12-01", journal)
        t1 = ops.create_node(store, "Keep me", day1, type_id=task_t)
        est = ops.add_field_def(store, "node", t1, "est", "integer")
        ops.set_field_value(store, t1, est, 15)
        t2 = ops.create_node(store, "Done me", day1, type_id=task_t)
        ops.set_field_value(store, t2, t_comp, True)
        ops.create_node(store, "Hidden under done", t2, type_id=task_t)

        c = TestClient(create_app(store), base_url="http://testserver")
        r = c.post(
            "/api/sync/push",
            headers={"X-Requested-With": "treenode"},
            json={
                "client_id": "c1",
                "ops": [
                    {
                        "op_id": "o1",
                        "type": "node.fill_series",
                        "ts": "2030-01-01T00:00:00.000001Z",
                        "payload": {
                            "temp_ids": [-10, -11],
                            "names": ["Day 2026-12-02", "Day 2026-12-03"],
                            "parent_id": journal,
                            "position": 1,
                            "type_id": None,
                            "tags": [],
                            "carry_from_id": day1,
                            "carry_temp_ids": [-12],
                            "carry_def_temp_ids": [-13],
                        },
                    },
                    # Follow-up op referencing the carried-over node's temp ID!
                    {
                        "op_id": "o2",
                        "type": "node.rename",
                        "ts": "2030-01-01T00:00:00.000002Z",
                        "payload": {"node_id": -12, "name": "Keep me edited"},
                    },
                ],
            },
        )
        body = r.json()
        assert body["results"][0]["status"] == "applied", body
        assert body["results"][1]["status"] == "applied", body
        day2, day3 = body["results"][0]["ids"]
        mapped_carry = body["id_map"]["node"]["-12"]
        assert "-13" in body["id_map"]["field_def"]
        store.sync()
        assert store.index.children(day2) == []
        assert store.index.children(day3) == [mapped_carry]
        assert store.index.get(mapped_carry).name == "Keep me edited"
        # Original untouched
        assert [store.index.get(i).name for i in store.index.children(day1)] == ["Keep me", "Done me"]
    finally:
        store.close()


def test_sync_fill_series_carry_move(tmp_path):
    from starlette.testclient import TestClient

    from treenode.core.store import Store
    from treenode.web.app import create_app

    store = Store.open(tmp_path / "carry_move.db", session="web")
    try:
        task_t = ops.create_type(store, "Task")
        t_comp = ops.add_field_def(store, "type", task_t, "completed", "checkbox")
        journal = ops.create_node(store, "Journal")
        day1 = ops.create_node(store, "Day 2026-12-01", journal)
        t1 = ops.create_node(store, "Move me", day1, type_id=task_t)
        grp = ops.create_node(store, "Mixed", day1)
        g_def = ops.add_field_def(store, "node", grp, "area", "string")
        ops.set_field_value(store, grp, g_def, "work")
        t_open = ops.create_node(store, "Open in mixed", grp, type_id=task_t)
        t_done = ops.create_node(store, "Done in mixed", grp, type_id=task_t)
        ops.set_field_value(store, t_done, t_comp, True)

        c = TestClient(create_app(store), base_url="http://testserver")
        r = c.post(
            "/api/sync/push",
            headers={"X-Requested-With": "treenode"},
            json={
                "client_id": "c1",
                "ops": [
                    {
                        "op_id": "o1",
                        "type": "node.fill_series",
                        "ts": "2030-01-01T00:00:00.000001Z",
                        "payload": {
                            "temp_ids": [-10, -11],
                            "names": ["Day 2026-12-02", "Day 2026-12-03"],
                            "parent_id": journal,
                            "position": 1,
                            "type_id": None,
                            "tags": [],
                            "carry_from_id": day1,
                            "carry_mode": "move",
                            # Only the split plain container 'Mixed' is newly cloned
                            "carry_temp_ids": [-12],
                            "carry_def_temp_ids": [-13],
                        },
                    },
                    {
                        "op_id": "o2",
                        "type": "node.rename",
                        "ts": "2030-01-01T00:00:00.000002Z",
                        "payload": {"node_id": -12, "name": "Mixed carried"},
                    },
                    {
                        "op_id": "o3",
                        "type": "node.rename",
                        "ts": "2030-01-01T00:00:00.000003Z",
                        "payload": {"node_id": t1, "name": "Moved and renamed"},
                    },
                ],
            },
        )
        body = r.json()
        assert all(res["status"] == "applied" for res in body["results"]), body
        day2, day3 = body["results"][0]["ids"]
        mapped_grp = body["id_map"]["node"]["-12"]
        assert "-13" in body["id_map"]["field_def"]
        store.sync()
        assert store.index.children(day2) == []
        assert store.index.children(day3) == [t1, mapped_grp]
        assert store.index.get(t1).name == "Moved and renamed"
        assert store.index.get(mapped_grp).name == "Mixed carried"
        assert store.index.children(mapped_grp) == [t_open]
        # Original day1 keeps only Mixed -> Done in mixed
        assert store.index.children(day1) == [grp]
        assert store.index.children(grp) == [t_done]
    finally:
        store.close()


def test_tui_fill_preview_carry_uncompleted(store):
    task_t = ops.create_type(store, "Task")
    t_comp = ops.add_field_def(store, "type", task_t, "completed", "checkbox")
    day1 = ops.create_node(store, "Day 2026-12-01")
    ops.create_node(store, "Open A", day1, type_id=task_t)
    done = ops.create_node(store, "Done B", day1, type_id=task_t)
    ops.set_field_value(store, done, t_comp, True)
    ops.create_node(store, "Child of done", done, type_id=task_t)
    grp = ops.create_node(store, "Group", day1)
    ops.create_node(store, "Open C", grp, type_id=task_t)

    async def s(ui):
        # 1. Default OFF: pressing Enter does not carry over
        await ui.press("g", "plus", "enter")
        day2 = [c for c in store.index.roots() if store.index.get(c).name == "Day 2026-12-02"][0]
        assert store.index.children(day2) == []
        await ui.press("u")

        # 2. 1st ctrl+r -> Move mode (default when enabled) + ×2: moves under Day 2026-12-03 only
        await ui.goto("Day 2026-12-01")
        await ui.press("g", "plus")
        assert ui.screen_name == "FillScreen"
        await ui.press("ctrl+r")
        assert "carry: 3 (move)" in str(ui.screen.query_one("#title").render())
        await ui.press("pageup", "enter")
        assert ui.screen_name == "TreeScreen"
        roots = {store.index.get(c).name: c for c in store.index.roots()}
        assert store.index.children(roots["Day 2026-12-02"]) == []
        assert _subtree_outline(store, roots["Day 2026-12-03"]) == [
            (0, "Open A"),
            (0, "Group"),
            (1, "Open C"),
        ]
        # Source day1 only keeps Done B -> Child of done (Open A and pure Group moved!)
        assert _subtree_outline(store, day1) == [
            (0, "Done B"),
            (1, "Child of done"),
        ]
        # One undo removes both created days + moves carried subtree back to day1
        await ui.press("u")
        assert [store.index.get(c).name for c in store.index.roots()] == ["Day 2026-12-01"]
        assert _subtree_outline(store, day1) == [
            (0, "Open A"),
            (0, "Done B"),
            (1, "Child of done"),
            (0, "Group"),
            (1, "Open C"),
        ]

        # 3. 2nd ctrl+r -> Copy mode: copies under Day 2026-12-02 and leaves originals on day1
        await ui.goto("Day 2026-12-01")
        await ui.press("g", "plus")
        await ui.press("ctrl+r", "ctrl+r")
        assert "carry: 3 (copy)" in str(ui.screen.query_one("#title").render())
        await ui.press("enter")
        roots = {store.index.get(c).name: c for c in store.index.roots()}
        assert _subtree_outline(store, roots["Day 2026-12-02"]) == [
            (0, "Open A"),
            (0, "Group"),
            (1, "Open C"),
        ]
        # Source day1 untouched in Copy mode
        assert _subtree_outline(store, day1) == [
            (0, "Open A"),
            (0, "Done B"),
            (1, "Child of done"),
            (0, "Group"),
            (1, "Open C"),
        ]
        await ui.press("u")
        assert [store.index.get(c).name for c in store.index.roots()] == ["Day 2026-12-01"]

    run_ui(store, s)


def _oracle_carry_tree(store: Store, source_id: int) -> list[tuple[int, dict]]:
    """Independent recursive reference oracle for uncompleted carry-over."""
    def node_state(nid: int) -> bool | None:
        defs = [
            d for d in ops.node_fields(store, nid)
            if d.kind in YES_NO_KINDS and d.name.casefold() == "completed"
        ]
        if not defs:
            return None
        vals = ops.node_values(store, nid)
        for d in defs:
            v = vals.get(d.id)
            if v is True or v == CANCELLED:
                return True
        return False

    def snap_node(nid: int) -> dict:
        row = store.get("node", nid)
        assert row is not None
        vals = ops.node_values(store, nid)
        return {
            "name": row["name"],
            "type_id": row["type_id"],
            "notes": row["notes"],
            "tags": ops.effective_tags(store, nid),
            "fields": sorted(
                (d.name, d.kind.value, vals.get(d.id))
                for d in ops.node_fields(store, nid)
            ),
        }

    def filter_sub(nid: int) -> list[tuple[int, dict]]:
        st = node_state(nid)
        if st is True:
            return []
        kept_kids: list[tuple[int, dict]] = []
        for c in store.index.children(nid):
            for depth, info in filter_sub(c):
                kept_kids.append((depth + 1, info))
        if st is False or kept_kids:
            return [(0, snap_node(nid)), *kept_kids]
        return []

    out: list[tuple[int, dict]] = []
    for c in store.index.children(source_id):
        out.extend(filter_sub(c))
    return out


def _actual_subtree_details(store: Store, root_id: int) -> list[tuple[int, dict]]:
    out: list[tuple[int, dict]] = []

    def walk(nid: int, depth: int) -> None:
        for c in store.index.children(nid):
            row = store.get("node", c)
            assert row is not None
            vals = ops.node_values(store, c)
            out.append((depth, {
                "name": row["name"],
                "type_id": row["type_id"],
                "notes": row["notes"],
                "tags": ops.effective_tags(store, c),
                "fields": sorted(
                    (d.name, d.kind.value, vals.get(d.id))
                    for d in ops.node_fields(store, c)
                ),
            }))
            walk(c, depth + 1)

    walk(root_id, 0)
    return out


@pytest.mark.parametrize("seed", fuzz_seeds(range(30)))
def test_fuzz_carry_uncompleted(seed):
    rnd = random.Random(seed)
    store = Store.memory()

    # Diverse type hierarchy with different checkbox/boolean/other fields
    task_t = ops.create_type(store, "Task")
    t_comp = ops.add_field_def(store, "type", task_t, "completed", "checkbox", allow_cancelled=True)
    sub_t = ops.create_type(store, "SubTask", parent_id=task_t)
    ops.add_field_def(store, "type", sub_t, "priority", "integer")
    bool_t = ops.create_type(store, "BoolTask")
    b_comp = ops.add_field_def(store, "type", bool_t, "Completed", "boolean")
    other_t = ops.create_type(store, "OtherCB")
    o_arch = ops.add_field_def(store, "type", other_t, "archived", "checkbox")

    container = ops.create_node(store, "Log") if rnd.random() < 0.7 else None
    src_type = rnd.choice([1, task_t, sub_t, bool_t, other_t])
    day0 = ops.create_node(store, "Day 2026-12-01", container, type_id=src_type)
    if src_type in (task_t, sub_t) and rnd.random() < 0.5:
        ops.set_field_value(store, day0, t_comp, rnd.choice([True, False, CANCELLED]))
    if rnd.random() < 0.5:
        ops.add_manual_tags(store, [day0], ["daily"])

    # Optionally create a second source sibling so multi-id fill_series is fuzzed too
    src_ids = [day0]
    if rnd.random() < 0.4:
        day1 = ops.create_node(store, "Day 2026-12-02", container, type_id=src_type)
        src_ids.append(day1)
    source = src_ids[-1]

    # Populate random multi-level subtree under `source`
    created_desc: list[int] = []
    parents = [source]
    n_nodes = rnd.randint(0, 45)
    for i in range(n_nodes):
        par = rnd.choice(parents)
        kind_choice = rnd.choice(["plain", "task", "sub", "bool", "other", "adhoc_cb", "adhoc_bool", "adhoc_str"])
        tid = {"task": task_t, "sub": sub_t, "bool": bool_t, "other": other_t}.get(kind_choice, 1)
        notes = rnd.choice(["", f"note {i}", f"line1 #t{i % 3}\nline2"])
        name = f"N{i}" + (f" #k{i % 4}" if rnd.random() < 0.3 else "")
        nid = ops.create_node(store, name, par, type_id=tid, notes=notes)
        created_desc.append(nid)
        if rnd.random() < 0.65:
            parents.append(nid)
        if rnd.random() < 0.4:
            ops.add_manual_tags(store, [nid], [f"m{i % 3}"])
        if rnd.random() < 0.3:
            ef = ops.add_field_def(store, "node", nid, f"extra_{i % 2}", "integer")
            ops.set_field_value(store, nid, ef, rnd.randint(-10, 99))

        if kind_choice in ("task", "sub"):
            st = rnd.choice([None, False, True, CANCELLED])
            if st is not None:
                ops.set_field_value(store, nid, t_comp, st)
        elif kind_choice == "bool":
            st = rnd.choice([None, False, True])
            if st is not None:
                ops.set_field_value(store, nid, b_comp, st)
        elif kind_choice == "other":
            ops.set_field_value(store, nid, o_arch, rnd.choice([True, False]))
        elif kind_choice == "adhoc_cb":
            d = ops.add_field_def(store, "node", nid, rnd.choice(["completed", "COMPLETED"]), "checkbox", allow_cancelled=True)
            st = rnd.choice([None, False, True, CANCELLED])
            if st is not None:
                ops.set_field_value(store, nid, d, st)
        elif kind_choice == "adhoc_bool":
            d = ops.add_field_def(store, "node", nid, "Completed", "boolean")
            st = rnd.choice([None, False, True])
            if st is not None:
                ops.set_field_value(store, nid, d, st)
        elif kind_choice == "adhoc_str":
            d = ops.add_field_def(store, "node", nid, "completed", "string")
            ops.set_field_value(store, nid, d, rnd.choice(["true", "no", ""]))

    # Trash a few random descendants (trashed nodes must never carry over)
    if created_desc and rnd.random() < 0.5:
        victims = [v for v in rnd.sample(created_desc, min(len(created_desc), rnd.randint(1, 3)))
                   if store.index.is_live(v)]
        if victims:
            ops.trash_nodes(store, victims)

    expected = _oracle_carry_tree(store, source)
    preview = ops.carry_uncompleted_preview(store, source)
    assert [(d, name) for _, d, name in preview] == [(d, info["name"]) for d, info in expected], f"seed={seed}"

    src_before = _actual_subtree_details(store, source)
    before = dump(store), index_snapshot(store)
    count = rnd.randint(1, 4)
    new_names = [f"Day 2026-12-{10 + k:02d}" for k in range(count)]

    created = ops.fill_series(store, src_ids, new_names, carry_uncompleted=True)

    # Structural integrity
    issues = [x for x in check(store) if x.kind not in ("missing_required", "broken_wikilink")]
    assert not issues, f"seed={seed}: {issues}"
    fresh = NodeIndex(store.conn)
    assert {i: (e.parent_id, e.position, e.name, e.type_id, e.deleted_at)
            for i, e in fresh.entries.items()} == index_snapshot(store), f"seed={seed}"

    # Earlier series nodes empty; last series node has exact oracle subtree
    for earlier in created[:-1]:
        assert store.index.children(earlier) == [], f"seed={seed}: earlier node got children"
    dest = created[-1]
    assert _actual_subtree_details(store, dest) == expected, f"seed={seed}"
    assert store.get("node", dest)["expanded"] == (1 if expected else 0), f"seed={seed}"
    # Source node untouched
    assert _actual_subtree_details(store, source) == src_before, f"seed={seed}: source mutated"

    # Undo & redo roundtrip
    after = dump(store), index_snapshot(store)
    assert store.undo() is not None
    assert (dump(store), index_snapshot(store)) == before, f"seed={seed}: undo diverged"
    assert store.redo() is not None
    assert (dump(store), index_snapshot(store)) == after, f"seed={seed}: redo diverged"


def _oracle_carry_move(store: Store, source_id: int) -> tuple[list[tuple[int, dict]], list[tuple[int, dict]], set[int]]:
    """Independent recursive oracle for move-mode carry-over.
    Returns `(expected_dest_details, expected_remaining_src_details, expected_moved_ids)`."""
    def node_state(nid: int) -> bool | None:
        defs = [
            d for d in ops.node_fields(store, nid)
            if d.kind in YES_NO_KINDS and d.name.casefold() == "completed"
        ]
        if not defs:
            return None
        vals = ops.node_values(store, nid)
        for d in defs:
            v = vals.get(d.id)
            if v is True or v == CANCELLED:
                return True
        return False

    def details(nid: int) -> dict:
        row = store.get("node", nid)
        assert row is not None
        vals = ops.node_values(store, nid)
        return {
            "name": row["name"],
            "type_id": row["type_id"],
            "notes": row["notes"],
            "tags": ops.effective_tags(store, nid),
            "fields": sorted(
                (d.name, d.kind.value, vals.get(d.id))
                for d in ops.node_fields(store, nid)
            ),
        }

    def dump_whole(nid: int, depth: int) -> list[tuple[int, dict]]:
        out = [(depth, details(nid))]
        for c in store.index.children(nid):
            out.extend(dump_whole(c, depth + 1))
        return out

    # Classify each child recursively: returns ("skip" | "move" | "split", dest_rows, src_rows, moved_ids)
    def classify(nid: int, depth: int) -> tuple[str, list[tuple[int, dict]], list[tuple[int, dict]], set[int]]:
        st = node_state(nid)
        if st is True:
            return ("skip", [], dump_whole(nid, depth), set())
        if st is False:
            return ("move", dump_whole(nid, depth), [], {nid})
        children = store.index.children(nid)
        if not children:
            return ("skip", [], [(depth, details(nid))], set())
        res = [classify(c, depth + 1) for c in children]
        if all(r[0] == "skip" for r in res):
            return ("skip", [], dump_whole(nid, depth), set())
        if all(r[0] == "move" for r in res):
            return ("move", dump_whole(nid, depth), [], {nid})
        dest_rows = [(depth, details(nid))]
        src_rows = [(depth, details(nid))]
        moved: set[int] = set()
        for _, dr, sr, m in res:
            dest_rows.extend(dr)
            src_rows.extend(sr)
            moved.update(m)
        return ("split", dest_rows, src_rows, moved)

    dest_all: list[tuple[int, dict]] = []
    src_all: list[tuple[int, dict]] = []
    moved_all: set[int] = set()
    for c in store.index.children(source_id):
        _, dr, sr, m = classify(c, 0)
        dest_all.extend(dr)
        src_all.extend(sr)
        moved_all.update(m)
    return dest_all, src_all, moved_all


@pytest.mark.parametrize("seed", fuzz_seeds(range(30)))
def test_fuzz_carry_uncompleted_move(seed):
    rnd = random.Random(seed + 10000)
    store = Store.memory()

    task_t = ops.create_type(store, "Task")
    t_comp = ops.add_field_def(store, "type", task_t, "completed", "checkbox", allow_cancelled=True)
    sub_t = ops.create_type(store, "SubTask", parent_id=task_t)
    bool_t = ops.create_type(store, "BoolTask")
    b_comp = ops.add_field_def(store, "type", bool_t, "Completed", "boolean")
    other_t = ops.create_type(store, "OtherCB")
    o_arch = ops.add_field_def(store, "type", other_t, "archived", "checkbox")

    container = ops.create_node(store, "Log") if rnd.random() < 0.7 else None
    src_type = rnd.choice([1, task_t, sub_t, bool_t, other_t])
    day0 = ops.create_node(store, "Day 2026-12-01", container, type_id=src_type)
    if src_type in (task_t, sub_t) and rnd.random() < 0.5:
        ops.set_field_value(store, day0, t_comp, rnd.choice([True, False, CANCELLED]))
    src_ids = [day0]
    if rnd.random() < 0.4:
        src_ids.append(ops.create_node(store, "Day 2026-12-02", container, type_id=src_type))
    source = src_ids[-1]

    created_desc: list[int] = []
    parents = [source]
    for i in range(rnd.randint(0, 45)):
        par = rnd.choice(parents)
        kind_choice = rnd.choice(["plain", "task", "sub", "bool", "other", "adhoc_cb", "adhoc_bool", "adhoc_str"])
        tid = {"task": task_t, "sub": sub_t, "bool": bool_t, "other": other_t}.get(kind_choice, 1)
        notes = rnd.choice(["", f"note {i}", f"line1 #t{i % 3}\nline2"])
        name = f"N{i}" + (f" #k{i % 4}" if rnd.random() < 0.3 else "")
        nid = ops.create_node(store, name, par, type_id=tid, notes=notes)
        created_desc.append(nid)
        if rnd.random() < 0.65:
            parents.append(nid)
        if rnd.random() < 0.4:
            ops.add_manual_tags(store, [nid], [f"m{i % 3}"])
        if rnd.random() < 0.3:
            ef = ops.add_field_def(store, "node", nid, f"extra_{i % 2}", "integer")
            ops.set_field_value(store, nid, ef, rnd.randint(-10, 99))
        if kind_choice in ("task", "sub"):
            st = rnd.choice([None, False, True, CANCELLED])
            if st is not None:
                ops.set_field_value(store, nid, t_comp, st)
        elif kind_choice == "bool":
            st = rnd.choice([None, False, True])
            if st is not None:
                ops.set_field_value(store, nid, b_comp, st)
        elif kind_choice == "other":
            ops.set_field_value(store, nid, o_arch, rnd.choice([True, False]))
        elif kind_choice == "adhoc_cb":
            d = ops.add_field_def(store, "node", nid, rnd.choice(["completed", "COMPLETED"]), "checkbox", allow_cancelled=True)
            st = rnd.choice([None, False, True, CANCELLED])
            if st is not None:
                ops.set_field_value(store, nid, d, st)
        elif kind_choice == "adhoc_bool":
            d = ops.add_field_def(store, "node", nid, "Completed", "boolean")
            st = rnd.choice([None, False, True])
            if st is not None:
                ops.set_field_value(store, nid, d, st)
        elif kind_choice == "adhoc_str":
            d = ops.add_field_def(store, "node", nid, "completed", "string")
            ops.set_field_value(store, nid, d, rnd.choice(["true", "no", ""]))

    if created_desc and rnd.random() < 0.5:
        victims = [v for v in rnd.sample(created_desc, min(len(created_desc), rnd.randint(1, 3)))
                   if store.index.is_live(v)]
        if victims:
            ops.trash_nodes(store, victims)

    expected_dest, expected_src, expected_moved = _oracle_carry_move(store, source)
    preview = ops.carry_uncompleted_preview(store, source, mode="move")
    assert [(d, name) for _, d, name in preview] == [(d, info["name"]) for d, info in expected_dest], f"seed={seed}"

    before = dump(store), index_snapshot(store)
    count = rnd.randint(1, 4)
    new_names = [f"Day 2026-12-{10 + k:02d}" for k in range(count)]
    created = ops.fill_series(store, src_ids, new_names, carry_uncompleted=True, carry_mode="move")

    issues = [x for x in check(store) if x.kind not in ("missing_required", "broken_wikilink")]
    assert not issues, f"seed={seed}: {issues}"
    fresh = NodeIndex(store.conn)
    assert {i: (e.parent_id, e.position, e.name, e.type_id, e.deleted_at)
            for i, e in fresh.entries.items()} == index_snapshot(store), f"seed={seed}"

    for earlier in created[:-1]:
        assert store.index.children(earlier) == [], f"seed={seed}"
    dest = created[-1]
    assert _actual_subtree_details(store, dest) == expected_dest, f"seed={seed}"
    assert _actual_subtree_details(store, source) == expected_src, f"seed={seed}"
    assert store.get("node", dest)["expanded"] == (1 if expected_dest else 0), f"seed={seed}"
    # Every moved subtree root kept its exact ID and now sits under `dest`
    dest_desc = set(store.index.descendants(dest))
    assert expected_moved.issubset(dest_desc), f"seed={seed}: moved IDs not under dest"

    after = dump(store), index_snapshot(store)
    assert store.undo() is not None
    assert (dump(store), index_snapshot(store)) == before, f"seed={seed}: undo diverged"
    assert store.redo() is not None
    assert (dump(store), index_snapshot(store)) == after, f"seed={seed}: redo diverged"
