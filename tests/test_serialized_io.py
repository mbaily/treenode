"""Tests for enhanced JSON/JSONL serialization, placement, merge/upsert, TUI, and CLI."""

import json
import subprocess
import sys

import pytest
from conftest import assert_undo_roundtrip
from treenode.cli import main as cli_main
from treenode.core import fields as F
from treenode.core import ops
from treenode.core import typesys as T
from treenode.core.store import Store
from treenode.errors import ValidationError
from treenode.io import export_text, guess_format, import_text, resolve_target
from uihelp import run_ui


def _outline(store: Store, root: int | None = None) -> list[str]:
    out = []
    for nid in store.index.walk(root):
        d = len(store.index.ancestors(nid)) - (0 if root is None else len(store.index.ancestors(root)) + 1)
        out.append("  " * d + store.index.get(nid).name)
    return out


def test_clean_subtree_json_export_prunes_unused_types_and_saved_searches(store):
    t_used_parent = ops.create_type(store, "Thing")
    t_used_child = ops.create_type(store, "Appliance", parent_id=t_used_parent)
    t_child_def = ops.create_type(store, "Part")
    ops.set_type_child_type(store, t_used_child, t_child_def)
    ops.create_type(store, "UnusedType")

    k = ops.create_node(store, "Kitchen")
    mixer = ops.create_node(store, "Mixer", k, type_id=t_used_child)
    other = ops.create_node(store, "Other")
    ops.set_bookmark(store, mixer, letter="m", name="My Mixer")
    ops.set_bookmark(store, other, letter="o", name="Other BM")
    ops.save_search(store, "GlobalSearch", "#foo")

    # Whole-DB export still includes everything
    whole = json.loads(export_text(store, "json"))
    whole_types = {t["name"] for t in whole["types"]}
    assert {"Thing", "Appliance", "Part", "UnusedType"} <= whole_types
    assert len(whole["saved_searches"]) == 1
    assert len(whole["bookmarks"]) == 2

    # Subtree export of Kitchen omits UnusedType, saved_searches, and Other's bookmark
    sub = json.loads(export_text(store, "json", [k]))
    sub_types = {t["name"] for t in sub["types"]}
    assert sub_types == {"Thing", "Appliance", "Part"}
    assert "saved_searches" not in sub
    assert [b["name"] for b in sub["bookmarks"]] == ["My Mixer"]
    assert [n["name"] for n in sub["nodes"]] == ["Kitchen"]


def test_bare_node_array_and_shorthand_fields_import(store):
    t_item = ops.create_type(store, "Item")
    ops.add_field_def(store, "type", t_item, "Cost", "currency")

    payload = {
        "name": "Kitchen",
        "tags": ["#room", "home"],
        "notes": "Main cooking area",
        "children": [
            {
                "name": "Kettle #electric",
                "type": "Item",
                "fields": {
                    "cost": "89.50 AUD",  # matches existing type field case-insensitively
                    "photo_id": "IMG_001",
                    "qty": 2,
                    "weight": 1.25,
                    "working": True,
                    "purchased": "2026-05-10",
                    "manual": "https://example.com/kettle",
                    "details": "Line 1\nLine 2",
                    "warranty": {"kind": "currency", "value": "15 USD"},
                    "ignored_null": None,
                },
            }
        ],
    }

    ids = import_text(store, "json", json.dumps(payload))
    assert len(ids) == 1
    assert _outline(store) == ["Kitchen", "  Kettle #electric"]
    kettle = store.index.children(ids[0])[0]
    defs = {d.name: d for d in ops.node_fields(store, kettle)}
    vals = ops.node_values(store, kettle)

    assert defs["Cost"].kind is F.Kind.CURRENCY and not defs["Cost"].is_adhoc
    assert defs["photo_id"].kind is F.Kind.STRING
    assert defs["qty"].kind is F.Kind.INTEGER and vals[defs["qty"].id] == 2
    assert defs["weight"].kind is F.Kind.FLOAT and vals[defs["weight"].id] == 1.25
    assert defs["working"].kind is F.Kind.BOOLEAN and vals[defs["working"].id] is True
    assert defs["purchased"].kind is F.Kind.DATE
    assert defs["manual"].kind is F.Kind.URL
    assert defs["details"].kind is F.Kind.TEXT and vals[defs["details"].id] == "Line 1\nLine 2"
    assert defs["warranty"].kind is F.Kind.CURRENCY
    assert "ignored_null" not in defs

    # Array of bare nodes
    arr = [{"name": "Garage"}, {"name": "Shed"}]
    import_text(store, "json", json.dumps(arr))
    assert _outline(store) == ["Kitchen", "  Kettle #electric", "Garage", "Shed"]

    # Reject non-treenode envelope and nameless object
    with pytest.raises(ValidationError):
        import_text(store, "json", '{"format": "other"}')
    with pytest.raises(ValidationError):
        import_text(store, "json", '{"no_name_here": 1}')


def test_jsonl_import_export_roundtrip_and_errors(store):
    assert guess_format("items.jsonl") == "jsonl"
    assert guess_format("items.NDJSON") == "jsonl"

    lines = "\n".join([
        json.dumps({"name": "Kitchen", "tags": ["room"], "children": [{"name": "Toaster"}]}),
        "",
        json.dumps({"name": "Study", "fields": {"photo_id": "P2", "count": 3}}),
    ]) + "\n"

    ids = import_text(store, "jsonl", lines)
    assert len(ids) == 2
    assert _outline(store) == ["Kitchen", "  Toaster", "Study"]

    # Export to JSONL and re-import into fresh DB
    exported = export_text(store, "jsonl")
    assert len([ln for ln in exported.splitlines() if ln.strip()]) == 2
    fresh = Store.memory()
    import_text(fresh, "jsonl", exported)
    assert _outline(fresh) == ["Kitchen", "  Toaster", "Study"]
    fresh.close()

    # Bad JSONL reports line number
    with pytest.raises(ValidationError, match="line 2"):
        import_text(store, "jsonl", '{"name": "ok"}\n{broken json\n')


@pytest.mark.parametrize("fmt,payload", [
    ("json", json.dumps([{"name": "X"}, {"name": "Y"}])),
    ("jsonl", '{"name":"X"}\n{"name":"Y"}\n'),
    ("txt", "X\nY\n"),
])
def test_import_placement_below_above_child_top(store, fmt, payload):
    a = ops.create_node(store, "A")
    b = ops.create_node(store, "B")
    c = ops.create_node(store, "C")

    # --below B
    assert_undo_roundtrip(
        store,
        lambda: import_text(store, fmt, payload, where="below", target_id=b),
    )
    assert _outline(store) == ["A", "B", "X", "Y", "C"]
    store.undo()
    assert _outline(store) == ["A", "B", "C"]

    # --above B
    import_text(store, fmt, payload, where="above", target_id=b)
    assert _outline(store) == ["A", "X", "Y", "B", "C"]
    store.undo()

    # --child A
    import_text(store, fmt, payload, where="child", target_id=a)
    assert _outline(store) == ["A", "  X", "  Y", "B", "C"]
    store.undo()

    # --top
    import_text(store, fmt, payload, where="top")
    assert _outline(store) == ["A", "B", "C", "X", "Y"]
    assert store.index.is_live(c)


def test_merge_by_name_and_merge_key_non_destructive(store):
    house = ops.create_node(store, "House")
    first_import = json.dumps({
        "name": "Kitchen",
        "tags": ["room"],
        "notes": "Initial note",
        "children": [
            {"name": "Blender", "fields": {"photo_id": "IMG_10", "brand": "OldBrand"}},
            {"name": "Knife", "fields": {"photo_id": "IMG_11"}},
        ],
    })
    stats1: dict[str, int] = {}
    import_text(store, "json", first_import, where="child", target_id=house,
                merge=True, merge_key="photo_id", stats=stats1)
    assert stats1 == {"created": 3, "updated": 0}

    # User customizes in treenode: renames Blender, adds manual tag, extra field, extra child
    kitchen = store.index.children(house)[0]
    blender = store.index.children(kitchen)[0]
    ops.rename_node(store, blender, "Vitamix Blender")
    ops.add_manual_tags(store, [blender], ["favorite"])
    extra_fd = ops.add_field_def(store, "node", blender, "location", "string")
    ops.set_field_value(store, blender, extra_fd, "top shelf")
    ops.create_node(store, "UserAddedItem", kitchen)

    # Second import from photos_receiver: updates Kitchen & IMG_10 (even though renamed!), adds IMG_12
    second_import = json.dumps({
        "name": "kitchen",  # case-insensitive sibling match
        "tags": ["ground_floor"],
        "children": [
            {
                "name": "Vitamix 5200",
                "tags": ["appliance"],
                "fields": {"photo_id": "IMG_10", "brand": "Vitamix"},
            },
            {
                "name": "Air Fryer",
                "fields": {"photo_id": "IMG_12"},
            },
        ],
    })
    stats2: dict[str, int] = {}
    assert_undo_roundtrip(
        store,
        lambda: import_text(store, "json", second_import, where="child", target_id=house,
                            merge=True, merge_key="photo_id", stats=stats2),
    )
    assert stats2 == {"created": 1, "updated": 2}

    # Verify non-destructive merge:
    # - Still only 1 Kitchen, with notes preserved (wasn't in second_import) and tags unioned
    assert len(store.index.children(house)) == 1
    assert store.get("node", kitchen)["notes"] == "Initial note"
    assert ops.effective_tags(store, kitchen) == {"room": {"manual"}, "ground_floor": {"manual"}}

    # - Blender updated in place (same node id!), user tag + user field preserved, brand updated
    assert store.index.get(blender).name == "Vitamix 5200"
    assert ops.effective_tags(store, blender) == {"favorite": {"manual"}, "appliance": {"manual"}}
    b_vals = {d.name: ops.node_values(store, blender).get(d.id) for d in ops.node_fields(store, blender)}
    assert b_vals["photo_id"] == "IMG_10"
    assert b_vals["brand"] == "Vitamix"
    assert b_vals["location"] == "top shelf"

    # - Unmentioned existing children (Knife, UserAddedItem) kept, Air Fryer added
    assert [store.index.get(c).name for c in store.index.children(kitchen)] == [
        "Vitamix 5200", "Knife", "UserAddedItem", "Air Fryer"
    ]

    # Merge refused for non-JSON formats
    with pytest.raises(ValidationError, match="json"):
        import_text(store, "txt", "foo\n", merge=True)


def test_tui_import_placement_merge_and_subtree_export(store, tmp_path):
    a = ops.create_node(store, "A")
    b = ops.create_node(store, "B")
    ops.create_node(store, "B1", b)
    ops.set_expanded(store, b, True)

    f_below = tmp_path / "below.json"
    f_below.write_text(json.dumps({"name": "Between"}), encoding="utf-8")
    f_above = tmp_path / "above.jsonl"
    f_above.write_text('{"name":"BeforeA","fields":{"k":"1"}}\n', encoding="utf-8")
    f_merge = tmp_path / "merge.jsonl"
    f_merge.write_text('{"name":"BeforeA Updated","fields":{"k":"1","extra":9}}\n', encoding="utf-8")
    f_out = tmp_path / "sub.json"

    async def s(ui):
        await ui.goto("A")
        await ui.cmd(f"import {f_below} --below")
        assert ui.children(None) == ["A", "Between", "B"]

        await ui.goto("A")
        await ui.cmd(f"import {f_above} --above")
        assert ui.children(None) == ["BeforeA", "A", "Between", "B"]

        # Merge at top level by merge-key k
        await ui.cmd(f"import {f_merge} --top --merge-key k")
        assert "merged: 0 created, 1 updated" in ui.status
        assert ui.children(None) == ["BeforeA Updated", "A", "Between", "B"]

        # Subtree export of B
        await ui.goto("B")
        await ui.cmd(f"export {f_out} --subtree")
        doc = json.loads(f_out.read_text(encoding="utf-8"))
        assert [n["name"] for n in doc["nodes"]] == ["B"]
        assert "saved_searches" not in doc

        # Conflicting flags produce clean error
        await ui.cmd(f"import {f_below} --above --below")
        assert "choose only one" in ui.status

    run_ui(store, s)
    assert store.index.is_live(a)


def test_cli_export_and_import_subcommands(tmp_path, monkeypatch, capsys):
    db = tmp_path / "home.db"
    s = Store.open(db)
    bel = ops.create_node(s, "Belongings")
    kit = ops.create_node(s, "Kitchen", bel)
    ops.create_node(s, "Spoon", kit)
    gar = ops.create_node(s, "Garage", bel)
    s.close()

    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "cfg"))

    # 1. CLI export subtree to stdout by slash path
    rc = cli_main(["export", str(db), "-", "--subtree", "Belongings/Kitchen"])
    assert rc == 0
    out = json.loads(capsys.readouterr().out)
    assert [n["name"] for n in out["nodes"]] == ["Kitchen"]
    assert [c["name"] for c in out["nodes"][0]["children"]] == ["Spoon"]
    assert "saved_searches" not in out

    # 2. CLI export by #ID to JSONL file
    jsonl_out = tmp_path / "kit.jsonl"
    rc = cli_main(["export", str(db), str(jsonl_out), "--subtree", f"#{kit}"])
    assert rc == 0
    assert json.loads(jsonl_out.read_text(encoding="utf-8").strip())["name"] == "Kitchen"

    # 3. CLI import as sibling --above Garage via file
    items_file = tmp_path / "new_room.json"
    items_file.write_text(json.dumps({
        "name": "Laundry",
        "children": [{"name": "Washer", "fields": {"photo_id": "P99"}}],
    }), encoding="utf-8")
    rc = cli_main(["import", str(db), str(items_file), "--target", "Belongings/Garage", "--above"])
    assert rc == 0
    assert "imported 1 top-level node" in capsys.readouterr().out

    s2 = Store.open(db)
    assert [s2.index.get(c).name for c in s2.index.children(bel)] == ["Kitchen", "Laundry", "Garage"]
    s2.close()

    # 4. CLI import from stdin with --merge --merge-key via real subprocess pipe
    update_payload = json.dumps({
        "name": "Laundry",
        "children": [
            {"name": "Front Loader", "fields": {"photo_id": "P99", "notes_tag": "updated"}},
            {"name": "Dryer", "fields": {"photo_id": "P100"}},
        ],
    })
    proc = subprocess.run(
        [sys.executable, "-m", "treenode.cli", "import", str(db), "-",
         "--target", f"#{bel}", "--merge", "--merge-key", "photo_id"],
        input=update_payload,
        text=True,
        capture_output=True,
        env={"XDG_CONFIG_HOME": str(tmp_path / "cfg")},
    )
    assert proc.returncode == 0, proc.stderr
    assert "merged: 1 created, 2 updated" in proc.stdout

    s3 = Store.open(db)
    laundry = [c for c in s3.index.children(bel) if s3.index.get(c).name == "Laundry"][0]
    assert [s3.index.get(c).name for c in s3.index.children(laundry)] == ["Front Loader", "Dryer"]
    assert s3.event_log()[0]["label"] == "Merge json"
    s3.close()

    # 5. CLI validation errors
    assert cli_main(["import", str(db), str(items_file), "--below"]) == 1
    assert "--below requires --target" in capsys.readouterr().err
    assert cli_main(["import", str(db), str(items_file), "--target", f"#{bel}", "--top"]) == 1
    assert "cannot combine --top with --target" in capsys.readouterr().err
    assert cli_main(["export", str(tmp_path / "missing.db")]) == 1
    assert "no such file" in capsys.readouterr().err
    assert gar > 0


def test_resolve_target_errors(store):
    a = ops.create_node(store, "Dup")
    b = ops.create_node(store, "Sub")
    ops.create_node(store, "Dup", b)
    assert resolve_target(store, f"#{a}") == a
    assert resolve_target(store, "Sub/Dup") == store.index.children(b)[0]
    with pytest.raises(ValidationError, match="ambiguous"):
        resolve_target(store, "Dup")


def test_bare_json_and_jsonl_create_missing_types(store):
    payload = '{"name": "Fix roof", "type": "Task", "fields": {"priority": 1}}\n'
    ids = import_text(store, "jsonl", payload)
    assert len(ids) == 1
    assert T.get_type(store, store.get("node", ids[0])["type_id"]).name == "Task"


def test_jsonl_cross_line_node_link_refs(store):
    payload = (
        '{"ref": "a", "name": "Source", "fields": [{"name": "rel", "kind": "node_link", "value": "b"}]}\n'
        '{"ref": "b", "name": "Target"}\n'
    )
    ids = import_text(store, "jsonl", payload)
    assert len(ids) == 2
    vals = {d.name: ops.node_values(store, ids[0]).get(d.id) for d in ops.node_fields(store, ids[0])}
    assert vals["rel"] == ids[1]


def test_jsonl_preserves_unicode_line_separator_and_nullable_fields(store):
    # U+2028 inside a JSON string must NOT split the JSONL line
    payload = (
        '{"name": "Obj", "notes": "before\u2028after", "tags": null, "children": null, "fields": null}\n'
    )
    ids = import_text(store, "jsonl", payload)
    assert len(ids) == 1
    assert store.get("node", ids[0])["notes"] == "before\u2028after"


def test_non_ascii_merge_key(store):
    root = ops.create_node(store, "Haus")
    import_text(
        store,
        "json",
        json.dumps([{"name": "Küche", "fields": {"Étage": "EG-1", "info": "v1"}}]),
        where="child",
        target_id=root,
        merge=True,
        merge_key="étage",
    )
    kid = store.index.children(root)[0]
    ops.rename_node(store, kid, "Meine Küche")
    stats: dict[str, int] = {}
    import_text(
        store,
        "json",
        json.dumps([{"name": "Küche", "fields": {"Étage": "EG-1", "info": "v2"}}]),
        where="child",
        target_id=root,
        merge=True,
        merge_key="ÉTAGE",
        stats=stats,
    )
    assert stats == {"created": 0, "updated": 1}
    assert len(store.index.children(root)) == 1
    vals = {d.name: ops.node_values(store, kid).get(d.id) for d in ops.node_fields(store, kid)}
    assert vals["info"] == "v2"


@pytest.mark.parametrize("bad", [
    '{"name": null}',
    '{"name": 123}',
    '{"name": "ok", "tags": "home"}',
    '{"name": "ok", "tags": [1]}',
    '{"name": "ok", "notes": 123}',
    '{"name": "ok", "type": 123}',
    '{"name": "ok", "created_at": [1]}',
    '{"name": "ok", "ref": [1]}',
    '{"name": "ok", "ref": true}',
    '{"name": "ok", "children": "bad"}',
    '{"name": "ok", "fields": {"": "x"}}',
    '{"name": "ok", "fields": [{"name": 123, "value": "x"}]}',
    '{"name": "ok", "fields": {"f": NaN}}',
    '{"format": "treenode", "version": "1", "nodes": []}',
    '{"format": "treenode", "version": null, "nodes": []}',
    '{"format": "treenode", "version": true, "nodes": []}',
    '{"format": "treenode", "version": 1, "types": 123, "nodes": []}',
    '{"format": "treenode", "version": 1, "types": [{"name": "T", "icon": [1]}], "nodes": []}',
    '{"format": "treenode", "version": 1, "nodes": "bad"}',
    '[{"name": null}]',
])
def test_malformed_json_and_jsonl_rejected_cleanly(store, bad):
    for fmt in ("json", "jsonl"):
        with pytest.raises(ValidationError):
            import_text(store, fmt, bad)
        assert list(store.index.roots()) == []


def test_json_merge_favourite_only_updates_when_changed(store):
    n = ops.create_node(store, "Todos")
    before = store.get("node", n)["modified_at"]
    import_text(store, "json", json.dumps([{"name": "Todos", "favourite": False}]), merge=True)
    assert store.get("node", n)["modified_at"] == before
    import_text(store, "json", json.dumps([{"name": "Todos", "favourite": True}]), merge=True)
    assert store.get("node", n)["favourite"] == 1
