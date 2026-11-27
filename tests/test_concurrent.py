"""Simultaneous editing: several Stores (as in several processes) on one file."""

import random
import sqlite3
import subprocess
import sys
import textwrap

import pytest

from conftest import dump
from test_random_ops import assert_consistent, step
from treenode.core import ops
from treenode.core.check import check
from treenode.core.index import NodeIndex
from treenode.core.store import ConflictError, Store
from treenode.errors import NotFoundError, TreenodeError


@pytest.fixture
def pair(tmp_path):
    p = tmp_path / "shared.db"
    a = Store.open(p, session="a")
    b = Store.open(p, session="b")
    yield a, b
    a.close()
    b.close()


def names(store, parent=None):
    return [store.index.get(i).name for i in store.index.children(parent)]


def test_changes_become_visible_after_sync(pair):
    a, b = pair
    x = ops.create_node(a, "X")
    assert names(b) == []          # b's index is stale until it syncs
    assert b.sync()
    assert names(b) == ["X"]
    v = b.version
    ops.rename_node(b, x, "X2")
    assert b.version == v + 1
    assert a.sync() and a.index.get(x).name == "X2"


def test_ops_validate_against_fresh_data(pair):
    a, b = pair
    p = ops.create_node(a, "P")
    q = ops.create_node(a, "Q")
    b.sync()
    ops.trash_nodes(a, [p])
    # b has not synced, but its action re-syncs inside the write lock
    with pytest.raises(NotFoundError):
        ops.move_nodes(b, [q], p)
    with pytest.raises(NotFoundError):
        ops.create_node(b, "child", p)
    assert names(b) == ["Q"]


def test_positions_stay_consistent_when_both_append(pair):
    a, b = pair
    p = ops.create_node(a, "P")
    b.sync()
    for i in range(5):
        ops.create_node(a, f"a{i}", p)
        ops.create_node(b, f"b{i}", p, position=0)
    a.sync()
    assert [a.index.get(c).position for c in a.index.children(p)] == list(range(10))
    assert names(a, p) == names(b, p)
    assert [i for i in check(a)] == []


def test_undo_is_per_session(pair):
    a, b = pair
    ops.create_node(a, "from a")
    ops.create_node(b, "from b")
    assert b.undo() == "Create 'from b'"
    a.sync()
    assert names(a) == ["from a"]
    assert b.undo() is None                      # b has nothing else to undo
    assert [g["label"] for g in a.undo_history()] == ["Create 'from a'"]
    assert a.undo() == "Create 'from a'"
    assert names(a) == []
    assert b.redo() == "Create 'from b'"         # b's redo still works
    b.sync()
    assert names(b) == ["from b"]


def test_new_action_only_discards_own_redo(pair):
    a, b = pair
    ops.create_node(a, "a1")
    ops.create_node(b, "b1")
    a.undo()
    b.undo()
    ops.create_node(b, "b2")                     # drops b's redo, not a's
    assert a.can_redo() and not b.can_redo()


def test_undo_refused_when_rows_changed_elsewhere(pair):
    a, b = pair
    x = ops.create_node(a, "X")
    ops.rename_node(a, x, "by a")
    ops.rename_node(b, x, "by b")
    before = dump(a)
    with pytest.raises(ConflictError, match="another session"):
        a.undo()
    assert dump(a) == before
    a.sync()
    assert a.index.get(x).name == "by b"
    assert a.can_undo()                          # still there, can retry later
    assert b.undo() == "Rename to 'by b'"        # b can undo its own change
    assert a.undo() == "Rename to 'by a'"        # now a's undo applies cleanly
    assert a.index.get(x).name == "X"


def test_undo_of_deleted_node_creation_conflicts(pair):
    a, b = pair
    x = ops.create_node(a, "X")
    b.sync()
    ops.add_manual_tags(b, [x], ["t"])
    with pytest.raises(ConflictError):
        a.undo()                                  # would orphan b's tag row
    assert x in a.index


def test_fold_state_never_conflicts(pair):
    a, b = pair
    p = ops.create_node(a, "P")
    c = ops.create_node(a, "C")
    ops.indent_nodes(a, [c])                      # tracked: sets P expanded
    b.sync()
    ops.set_expanded(b, p, False)                 # untracked fold change by b
    assert a.undo().startswith("Indent")


def test_redo_refused_when_rows_changed_elsewhere(pair):
    a, b = pair
    x = ops.create_node(a, "X")
    ops.rename_node(a, x, "one")
    a.undo()
    ops.rename_node(b, x, "two")
    with pytest.raises(ConflictError, match="redo"):
        a.redo()


def test_undo_to_is_session_scoped(pair):
    a, b = pair
    g = []
    for i in range(3):
        ops.create_node(a, f"a{i}")
        ops.create_node(b, f"b{i}")
    hist = a.undo_history()
    assert [h["label"] for h in hist] == ["Create 'a0'", "Create 'a1'", "Create 'a2'"]
    assert a.undo_to(hist[0]["id"]) == 2
    b.sync()
    assert names(b) == ["a0", "b0", "b1", "b2"]
    del g


def test_clear_undo_only_own(pair):
    a, b = pair
    ops.create_node(a, "a")
    ops.create_node(b, "b")
    a.clear_undo()
    assert not a.can_undo() and b.can_undo()


def test_migrate_v1_file(tmp_path):
    p = tmp_path / "old.db"
    s = Store.open(p)
    ops.create_node(s, "old")
    s.close()
    c = sqlite3.connect(p)   # turn it back into a schema-1 file
    c.executescript("""
        DROP INDEX undo_group_session;
        ALTER TABLE undo_group DROP COLUMN session;
        ALTER TABLE type DROP COLUMN child_type_id;
        UPDATE meta SET value = '1' WHERE key = 'schema_version';
    """)
    c.commit()
    c.close()
    with pytest.raises(TreenodeError, match="needs migrating"):
        Store.open(p, readonly=True)
    s = Store.open(p)        # TUI session: inherits the old history
    from treenode.db.schema import SCHEMA_VERSION
    assert s.scalar("SELECT value FROM meta WHERE key = 'schema_version'") == str(SCHEMA_VERSION)
    assert s.undo() == "Create 'old'"
    s.close()


@pytest.mark.parametrize("seed", range(8))
def test_random_interleaving(tmp_path, seed):
    rnd = random.Random(seed)
    p = tmp_path / "r.db"
    stores = [Store.open(p, session=f"s{i}") for i in range(3)]
    conflicts = 0
    for i in range(240):
        s = rnd.choice(stores)
        r = rnd.random()
        try:
            if r < 0.12:
                s.undo()
            elif r < 0.17:
                s.redo()
            else:
                step(s, rnd)
        except ConflictError:
            conflicts += 1
        except TreenodeError:
            pass
        if i % 20 == 0:
            for t in stores:
                t.sync()
                assert_consistent(t)
    for t in stores:
        t.sync()
        assert_consistent(t)
        fresh = NodeIndex(t.conn)
        assert set(fresh.entries) == set(t.index.entries)
    for t in stores:
        t.close()


WORKER = textwrap.dedent("""
    import random, sys
    sys.path.insert(0, {tests!r})
    from test_random_ops import step
    from treenode.core.store import Store
    from treenode.errors import TreenodeError
    rnd = random.Random(int(sys.argv[2]))
    s = Store.open(sys.argv[1], session="w" + sys.argv[2])
    ok = 0
    for i in range(int(sys.argv[3])):
        try:
            if rnd.random() < 0.1:
                s.undo()
            else:
                step(s, rnd)
            ok += 1
        except TreenodeError:
            pass
    s.close()
    print(ok)
""")


def test_real_processes_editing_simultaneously(tmp_path):
    p = tmp_path / "multi.db"
    Store.open(p).close()
    import pathlib
    tests = str(pathlib.Path(__file__).parent)
    procs = [subprocess.Popen([sys.executable, "-c", WORKER.format(tests=tests), str(p), str(i), "150"],
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
             for i in range(4)]
    for pr in procs:
        out, err = pr.communicate(timeout=300)
        assert pr.returncode == 0, err[-3000:]
        assert int(out.strip()) > 50
    s = Store.open(p)
    assert_consistent(s)
    assert len(s.undo_history()) == 0          # default session did nothing
    assert s.scalar('SELECT COUNT(*) FROM undo_group') > 50
    sessions = {r["session"] for r in s.read("SELECT DISTINCT session FROM undo_group")}
    assert sessions == {"w0", "w1", "w2", "w3"}
    s.close()


def test_undo_closes_gaps_left_by_other_sessions(pair):
    a, b = pair
    ops.create_node(a, "X")
    ops.create_node(b, "Y")      # appended after X
    a.undo()                     # removing X must not leave Y at position 1
    b.sync()
    assert [(b.index.get(i).name, b.index.get(i).position) for i in b.index.roots()] == [("Y", 0)]
    assert check(b) == []
    assert a.redo()
    b.sync()
    assert names(b) == ["X", "Y"] and check(b) == []
    assert b.undo() == "Create 'Y'"
    assert check(b) == []


# ---- TUI reacting to other sessions ------------------------------------------------

def test_tui_picks_up_external_changes(tmp_path):
    from uihelp import run_ui
    p = tmp_path / "ui.db"
    tui = Store.open(p)
    other = Store.open(p, session="web:x")
    ops.create_node(tui, "A")

    async def s(ui):
        ops.create_node(other, "from web")
        assert ui.visible() == ["A"]
        assert ui.app.check_external_changes()
        await ui.settle()
        assert ui.visible() == ["A", "from web"]
        assert "another session" in ui.status
        assert not ui.app.check_external_changes()
        # details screen reloads too
        await ui.press("e")
        ops.rename_node(other, ui.node("A"), "A renamed elsewhere")
        ui.app.check_external_changes()
        await ui.settle()
        assert "A renamed elsewhere" in str(ui.screen.rows[0].text)
        await ui.press("q")
        # node under the cursor deleted elsewhere: cursor moves on, no crash
        await ui.goto("from web")
        ops.trash_nodes(other, [ui.node("from web")])
        ui.app.check_external_changes()
        await ui.settle()
        assert ui.visible() == ["A renamed elsewhere"]
        await ui.press("i")
        await ui.press("escape")

    run_ui(tui, s)
    tui.close()
    other.close()


def test_tui_undo_conflict_is_reported(tmp_path):
    from uihelp import run_ui
    p = tmp_path / "ui2.db"
    tui = Store.open(p)
    other = Store.open(p, session="web:y")

    async def s(ui):
        await ui.press("o")
        await ui.enter_text("Mine")
        ops.rename_node(other, ui.node("Mine"), "Theirs")
        ui.app.check_external_changes()
        await ui.press("u")
        assert "another session" in ui.status and "cannot undo" in ui.status
        assert ui.visible() == ["Theirs"]
        # the other session's undo is independent
        assert other.undo() == "Rename to 'Theirs'"
        ui.app.check_external_changes()
        await ui.press("u")
        assert ui.visible() == []

    run_ui(tui, s)
    tui.close()
    other.close()


def test_tui_action_on_node_deleted_elsewhere(tmp_path):
    from uihelp import run_ui
    p = tmp_path / "ui3.db"
    tui = Store.open(p)
    other = Store.open(p, session="web:z")
    a = ops.create_node(tui, "A")
    ops.create_node(tui, "B")

    async def s(ui):
        ops.trash_nodes(other, [a])          # TUI has not polled yet
        await ui.press("a")                  # add child to the (stale) cursor node A
        await ui.enter_text("child")
        assert "not in the tree" in ui.status
        assert ui.visible() == ["B"]         # view refreshed after the failed action

    run_ui(tui, s)
    tui.close()
    other.close()
