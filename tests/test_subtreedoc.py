"""Subtree notes document (core/subtreedoc.py, TUI `g n`, web node/ID/notes,
sync op node.edit_subtree)."""

import pytest
from starlette.testclient import TestClient

from conftest import assert_undo_roundtrip
from treenode.core import ops
from treenode.core import subtreedoc as SD
from treenode.core.store import Store
from treenode.errors import ValidationError
from treenode.web.app import create_app

API_HDR = {"X-Requested-With": "treenode"}

# Shared with frontend/src/lib/domain/subtreedoc.test.ts (parity), keep in sync.
TRICKY_NOTES = [
    "",
    "one line",
    "trailing newline\n",
    "\n",
    "\n\nlead blanks",
    "two\n\nparas\n\n",
    "@@@ looks like a marker",
    "\\@@@ already escaped\n\\\\@@@ twice",
    "@@@",
    "# markdown heading\n## sub\n- [ ] task",
    "  indented\n\ttab",
]


@pytest.fixture
def tree(store):
    root = ops.create_node(store, "Garden")
    beds = ops.create_node(store, "Beds #todo", root, notes="bed notes")
    tom = ops.create_node(store, "Tomatoes", beds)
    shed = ops.create_node(store, "Shed", root, notes="fix the door")
    other = ops.create_node(store, "Elsewhere")
    return {"root": root, "beds": beds, "tom": tom, "shed": shed, "other": other}


def test_render_format(store, tree):
    t = SD.render(store, tree["root"])
    body = t[t.index("\n@@@ [") + 1:]
    assert body == (
        f"@@@ [{tree['root']}] Garden\n\n"
        f"@@@   [{tree['beds']}] Beds #todo\nbed notes\n\n"
        f"@@@     [{tree['tom']}] Tomatoes\n\n"
        f"@@@   [{tree['shed']}] Shed\nfix the door\n\n"
    )


@pytest.mark.parametrize("notes", TRICKY_NOTES)
def test_roundtrip_exact_and_unchanged_save_is_noop(store, tree, notes):
    ops.set_notes(store, tree["beds"], notes)
    ops.set_notes(store, tree["shed"], notes)   # also as the last section
    secs = SD.subtree_sections(store, tree["root"])
    text = SD.render_sections(secs)
    parsed = SD.parse(text)
    assert [(s.id, s.depth, s.name, s.notes) for s in parsed] == \
        [(s.id, s.depth, s.name, s.notes) for s in secs]
    # CRLF line endings (e.g. a pasted copy) parse the same
    for variant in (text, text.replace("\n", "\r\n")):
        assert [s.notes for s in SD.parse(variant)] == [s.notes for s in secs]
    n = len(store.undo_history())
    assert SD.apply(store, tree["root"], SD.parse(text)) is False
    assert len(store.undo_history()) == n


def test_edit_names_notes_and_add_nodes_in_one_undo_step(store, tree):
    r, beds, tom, shed = tree["root"], tree["beds"], tree["tom"], tree["shed"]
    text = SD.render(store, r)
    text = (text.replace("Beds #todo\nbed notes", "Raised beds #todo\nbed notes\nmore")
                .replace(f"[{tom}] Tomatoes\n", f"[{tom}] Tomatoes\nwater daily\n"
                         "@@@       Cherry\nsmall ones\n\n@@@     Basil\n")
                .replace("@@@   [", "@@@   New first\n\n@@@   [", 1))

    def edit():
        assert SD.apply(store, r, SD.parse(text)) is True
    assert_undo_roundtrip(store, edit)
    idx = store.index
    kids = [idx.entries[i].name for i in idx.children(r)]
    assert kids == ["New first", "Raised beds #todo", "Shed"]
    assert [idx.entries[i].name for i in idx.children(beds)] == ["Tomatoes", "Basil"]
    cherry = idx.children(tom)[0]
    assert store.get("node", cherry)["notes"] == "small ones"
    assert store.get("node", tom)["notes"] == "water daily"
    assert store.get("node", beds)["notes"] == "bed notes\nmore"
    assert store.get("node", shed)["notes"] == "fix the door"
    assert "todo" in ops.effective_tags(store, beds)
    assert store.undo_history()[-1]["label"] == "Edit subtree notes"
    # Re-render then apply again: idempotent
    assert SD.apply(store, r, SD.parse(SD.render(store, r))) is False


def test_only_changes_since_opening_are_written(store, tree):
    r, beds, shed = tree["root"], tree["beds"], tree["shed"]
    base = SD.subtree_sections(store, r)
    text = SD.render_sections(base).replace("fix the door", "door fixed")
    # meanwhile, another device edits Beds' notes and adds a child
    ops.set_notes(store, beds, "edited elsewhere")
    late = ops.create_node(store, "Added elsewhere", r)
    assert SD.apply(store, r, SD.parse(text), base) is True
    assert store.get("node", beds)["notes"] == "edited elsewhere"   # not reverted
    assert store.get("node", shed)["notes"] == "door fixed"
    assert store.index.is_live(late)                                 # not "removed"


@pytest.mark.parametrize("change, msg", [
    (lambda t, ids: t.replace(f"@@@     [{ids['tom']}] Tomatoes\n\n", ""), "sections removed"),
    (lambda t, ids: t.replace(f"@@@     [{ids['tom']}]", f"@@@   [{ids['tom']}]"), "moved to another parent"),
    (lambda t, ids: t.replace(f"[{ids['tom']}]", f"[{ids['other']}]"), "not in this subtree"),
    (lambda t, ids: t.replace(f"[{ids['shed']}]", f"[{ids['tom']}]"), "appears twice"),
    (lambda t, ids: t.replace("@@@     [", "@@@       ["), "more than one level"),
    (lambda t, ids: t.replace("@@@     [", "@@@    ["), "two spaces per level"),
    (lambda t, ids: t.replace("@@@   [", "@@@ [", 1), "only the first section"),
    (lambda t, ids: t.replace("Tomatoes", " "), "needs a node name"),
    (lambda t, ids: "stray text\n" + t, "before the first"),
    (lambda t, ids: t[t.index("@@@   ["):], "the first section must be"),
    (lambda t, ids: _swap_beds_and_shed(t, ids), "reordered"),
])
def test_rejected_edits(store, tree, change, msg):
    text = change(SD.render(store, tree["root"]), tree)
    before = len(store.undo_history())
    with pytest.raises(ValidationError, match=msg):
        SD.apply(store, tree["root"], SD.parse(text))
    assert len(store.undo_history()) == before


def _swap_beds_and_shed(t: str, ids: dict) -> str:
    # Shed moved above Beds
    shed = f"@@@   [{ids['shed']}] Shed\nfix the door\n\n"
    t = t.replace(shed, "")
    return t.replace(f"@@@   [{ids['beds']}]", shed + f"@@@   [{ids['beds']}]")


def test_sibling_reorder_rejected(store, tree):
    r = tree["root"]
    leaf1 = ops.create_node(store, "A", tree["shed"])
    leaf2 = ops.create_node(store, "B", tree["shed"])
    t = SD.render(store, r)
    a = f"@@@     [{leaf1}] A\n\n"
    b = f"@@@     [{leaf2}] B\n\n"
    t = t.replace(a + b, b + a)
    with pytest.raises(ValidationError, match="reordered"):
        SD.apply(store, r, SD.parse(t))


def test_sync_op_edit_subtree(tmp_path):
    db = tmp_path / "t.db"
    s = Store.open(db)
    r = ops.create_node(s, "Root")
    a = ops.create_node(s, "A", r, notes="old")
    b = ops.create_node(s, "B", r)
    s.close()
    tui = Store.open(db)
    web = Store.open(db, session="web")
    client = TestClient(create_app(web), base_url="http://testserver")
    ts = "2030-01-01T00:00:01.000000Z"
    payload = {
        "renames": {str(a): "A2"},
        "notes": {str(a): "new [[B]]"},
        "creates": [
            {"temp_id": -1, "parent_id": r, "after_id": a, "name": "Between", "notes": "n1", "type_id": 1},
            {"temp_id": -2, "parent_id": -1, "after_id": None, "name": "Child of new", "notes": "", "type_id": 1},
            {"temp_id": -3, "parent_id": r, "after_id": None, "name": "First", "notes": "", "type_id": 1},
        ],
    }
    res = client.post("/api/sync/push", headers=API_HDR, json={
        "client_id": "c1", "ops": [{"op_id": "o1", "type": "node.edit_subtree", "ts": ts, "payload": payload}]}).json()
    assert res["results"][0]["status"] == "applied", res
    new = res["id_map"]["node"]
    tui.sync()
    names = [tui.index.entries[i].name for i in tui.index.children(r)]
    assert names == ["First", "A2", "Between", "B"]
    assert tui.index.children(new["-1"]) == [new["-2"]]
    assert tui.get("node", a)["notes"] == "new [[B]]"
    assert tui.scalar("SELECT COUNT(*) FROM undo_group WHERE label = 'Edit subtree notes'") == 1
    # an older edit of the same field loses (per-field LWW)
    old = {"renames": {str(a): "stale"}, "notes": {}, "creates": []}
    res = client.post("/api/sync/push", headers=API_HDR, json={
        "client_id": "c2", "ops": [{"op_id": "o2", "type": "node.edit_subtree",
                                    "ts": "2030-01-01T00:00:00.000000Z", "payload": old}]}).json()
    assert res["results"][0]["status"] == "lww_skipped"
    tui.sync()
    assert tui.get("node", a)["name"] == "A2"
    web.close()
    tui.close()


def test_tui_g_n_edits_subtree(store, tree):
    from uihelp import run_ui
    seen: list[str] = []

    def editor(text: str) -> str:
        seen.append(text)
        if len(seen) == 1:      # a mistake first: the editor reopens with the error on top
            return text.replace("Tomatoes\n", "Tomatoes\n@@@          Too deep\n")
        assert text.startswith("# ERROR: line")
        return text.replace("@@@          Too deep\n", "@@@       Cherry\n").replace(
            "fix the door", "door fixed")

    async def s(ui):
        await ui.goto("Garden")
        await ui.press("g", "n")
        assert ui.store.get("node", tree["shed"])["notes"] == "door fixed"
        assert ui.children("Tomatoes") == ["Cherry"]
        assert "saved" in ui.status
        await ui.press("u")                # one undo step reverts it all
        assert ui.store.get("node", tree["shed"])["notes"] == "fix the door"
        assert ui.children("Tomatoes") == []
    run_ui(store, s, editor=editor)
    assert len(seen) == 2
