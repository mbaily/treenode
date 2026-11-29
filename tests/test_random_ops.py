"""Randomised operation sequences: integrity, index sync and full undo/redo."""

import random

import pytest

from conftest import dump, fuzz_seeds, index_snapshot
from treenode.core import ops
from treenode.core import typesys as T
from treenode.core import versioning as V
from treenode.core.check import check
from treenode.core.fields import Kind
from treenode.core.index import NodeIndex
from treenode.core.sheet import Sheet
from treenode.core.store import Store
from treenode.core.tagops import rename_tag
from treenode.errors import TreenodeError

WORDS = ["alpha", "beta #x", "gamma #y/z", "delta", "#q eps", "zeta"]
VALUES = {Kind.STRING: ["s #v", "plain"], Kind.INTEGER: ["1", "-5", "x"], Kind.FLOAT: ["2.5"],
          Kind.CURRENCY: ["3 USD", "4"], Kind.DATE: ["2026-01-01"], Kind.BOOLEAN: ["yes"],
          Kind.CHECKBOX: ["yes", "no"],
          Kind.TEXT: ["multi\nline #t"],
          Kind.SPREADSHEET: ["{}", '{"v":1,"cells":{"A1":"10","A2":"=A1*2"}}', "not-json"]}


def live(store):
    return list(store.index.walk())


def step(store: Store, rnd: random.Random) -> None:
    nodes = live(store)
    trash = [r["id"] for r in ops.trash_items(store)]
    types = [t.id for t in T.all_types(store)]
    pick = lambda xs: rnd.choice(xs) if xs else None  # noqa: E731
    some = lambda xs: rnd.sample(xs, min(len(xs), rnd.randint(1, 4))) if xs else []  # noqa: E731
    op = rnd.choice([
        "create", "create", "create", "rename", "move", "trash", "restore", "purge", "clone",
        "shift", "indent", "outdent", "sort", "tag", "untag", "field", "value", "clearval",
        "delfield", "movefield", "sheetedit", "togglebox", "linkfield", "type",
        "newtype", "movetype", "deltype", "typefield", "typestyle", "childtype",
        "promote", "renametag", "notes", "bookmark", "delbookmark", "savesearch",
        "bulkfield", "delbulkfield", "mkbranch", "swbranch", "promotebranch",
        "delbranch", "mksnap", "restoresnap",
    ])
    match op:
        case "create":
            ops.create_node(store, rnd.choice(WORDS), pick(nodes + [None]),
                            rnd.choice([None, 0, 1]), type_id=rnd.choice(types))
        case "rename" if nodes:
            ops.rename_node(store, pick(nodes), rnd.choice(WORDS))
        case "notes" if nodes:
            ops.set_notes(store, pick(nodes), rnd.choice(["", "n #note", "x"]))
        case "move" if nodes:
            ops.move_nodes(store, some(nodes), pick(nodes + [None]), rnd.choice([None, 0, 2]))
        case "trash" if nodes:
            ops.trash_nodes(store, some(nodes))
        case "restore" if trash:
            ops.restore_nodes(store, some(trash))
        case "purge" if trash:
            ops.purge_nodes(store, some(trash))
        case "clone" if nodes:
            ops.clone_nodes(store, some(nodes), pick(nodes + [None]), deep=rnd.random() < 0.7)
        case "shift" if nodes:
            ops.shift_nodes(store, some(nodes), rnd.choice([-1, 1]))
        case "indent" if nodes:
            ops.indent_nodes(store, some(nodes))
        case "outdent" if nodes:
            ops.outdent_nodes(store, some(nodes))
        case "sort":
            ops.sort_children(store, pick(nodes + [None]), rnd.choice(["name", "type", "n"]),
                              rnd.random() < 0.5)
        case "tag" if nodes:
            ops.add_manual_tags(store, some(nodes), [rnd.choice(["a", "b/c", "x"])])
        case "untag" if nodes:
            ops.remove_manual_tags(store, some(nodes), [rnd.choice(["a", "b/c", "x"])])
        case "field" if nodes:
            ops.add_field_def(store, "node", pick(nodes), rnd.choice(["n", "m", "k"]),
                              rnd.choice(list(VALUES)))
        case "linkfield" if nodes:
            nid = pick(nodes)
            did = ops.add_field_def(store, "node", nid, rnd.choice(["ref", "lnk"]), Kind.NODE_LINK)
            ops.set_field_value(store, nid, did, pick(nodes))
        case "value" if nodes:
            nid = pick(nodes)
            defs = ops.node_fields(store, nid)
            if defs:
                d = rnd.choice(defs)
                if d.kind is Kind.NODE_LINK:
                    ops.set_field_value(store, nid, d.id, pick(nodes))
                else:
                    ops.set_field_value(store, nid, d.id, rnd.choice(VALUES.get(d.kind, ["1"])))
        case "clearval" if nodes:
            nid = pick(nodes)
            defs = ops.node_fields(store, nid)
            if defs:
                ops.clear_field_value(store, nid, rnd.choice(defs).id)
        case "delfield" if nodes:
            adhoc = store.read("SELECT id FROM field_def WHERE owner_kind = 'node'")
            if adhoc:
                ops.delete_field_def(store, rnd.choice(adhoc)["id"])
        case "movefield" if len(nodes) >= 2:
            src, dst = rnd.sample(nodes, 2)
            defs = ops.node_fields(store, src)
            if defs:
                ops.move_field_to_node(store, src, rnd.choice(defs).id, dst)
        case "sheetedit" if nodes:
            nid = pick(nodes)
            sfields = ops.spreadsheet_fields(store, nid)
            if sfields:
                did = rnd.choice(sfields).id
                cur = ops.node_values(store, nid).get(did)
                sh = cur if isinstance(cur, Sheet) else Sheet.empty()
                act = rnd.choice(["cell", "insrow", "delrow", "inscol", "delcol", "paste", "csv"])
                if act == "cell":
                    sh = sh.set_cell(rnd.randint(0, 3), rnd.randint(0, 2),
                                     rnd.choice(["10", "20", "=A1+A2", "=SUM(A1:A3)", ""]))
                elif act == "insrow":
                    sh = sh.insert_row(rnd.randint(0, 2))
                elif act == "delrow":
                    sh = sh.delete_row(rnd.randint(0, 2))
                elif act == "inscol":
                    sh = sh.insert_col(rnd.randint(0, 2))
                elif act == "delcol":
                    sh = sh.delete_col(rnd.randint(0, 2))
                elif act == "paste":
                    sh = sh.paste_block(rnd.randint(0, 2), rnd.randint(0, 1),
                                        [["1", "=A1*2"], ["3", "4"]], src_origin=(0, 0))
                else:
                    sh = Sheet.from_csv("A,B\n1,=A2*2\n")
                ops.update_sheet(store, nid, did, sh, label=f"Sheet {act}")
        case "togglebox" if nodes:
            ops.toggle_checkbox(store, some(nodes), rnd.choice(["n", "m", "k"]))
        case "type" if nodes:
            ops.change_node_type(store, some(nodes), rnd.choice(types))
        case "newtype":
            ops.create_type(store, f"T{rnd.randint(0, 30)}", rnd.choice(types))
        case "movetype" if len(types) > 1:
            ops.move_type(store, rnd.choice(types[1:]), rnd.choice(types))
        case "deltype" if len(types) > 1:
            ops.delete_type(store, rnd.choice(types[1:]), reassign=rnd.random() < 0.8)
        case "typefield":
            ops.add_field_def(store, "type", rnd.choice(types), rnd.choice(["n", "m", "k"]),
                              rnd.choice(list(VALUES)), default_value=None)
        case "typestyle":
            tid = rnd.choice(types)
            with store.action("Edit type"):
                ops.set_type_style(store, tid, icon=rnd.choice([None, "*"]), color=rnd.choice([None, "#ff0000"]))
                ops.set_type_default_tags(store, tid, rnd.choice([[], ["dt"], ["dt", "x"]]))
        case "childtype":
            ops.set_type_child_type(store, rnd.choice(types), rnd.choice([None, *types]))
        case "promote":
            adhoc = store.read("SELECT id FROM field_def WHERE owner_kind = 'node'")
            if adhoc:
                ops.promote_field(store, rnd.choice(adhoc)["id"])
        case "renametag":
            rename_tag(store, rnd.choice(["a", "x", "q", "y"]), rnd.choice(["a", "x", "w"]))
        case "bookmark" if nodes:
            ops.set_bookmark(store, pick(nodes), letter=rnd.choice([None, "a", "b"]))
        case "delbookmark":
            bms = store.read("SELECT id FROM bookmark")
            if bms:
                ops.delete_bookmark(store, rnd.choice(bms)["id"])
        case "savesearch":
            ops.save_search(store, rnd.choice(["s1", "s2"]), rnd.choice(["#x", "alpha"]))
        case "bulkfield" if nodes:
            ops.add_adhoc_field_to_many(store, some(nodes), rnd.choice(["bf1", "bf2"]), Kind.STRING, "v")
        case "delbulkfield" if nodes:
            ops.delete_adhoc_field_from_many(store, some(nodes), rnd.choice(["bf1", "bf2"]))
        case "mkbranch" if nodes:
            V.create_branch(store, pick(nodes), f"b{rnd.randint(1, 4)}", switch=rnd.random() < 0.7)
        case "swbranch" if nodes:
            nid = pick(nodes)
            brs = V.list_branches(store, nid)
            if brs:
                V.switch_branch(store, nid, rnd.choice(brs).id)
        case "promotebranch" if nodes:
            nid = pick(nodes)
            brs = [b for b in V.list_branches(store, nid) if b.name != V.MAIN_BRANCH]
            if brs:
                V.promote_branch(store, rnd.choice(brs).id)
        case "delbranch" if nodes:
            nid = pick(nodes)
            brs = [b for b in V.list_branches(store, nid) if not b.is_active and b.name != V.MAIN_BRANCH]
            if brs:
                V.delete_branch(store, rnd.choice(brs).id)
        case "mksnap" if nodes:
            V.create_node_snapshot(store, pick(nodes), f"s{rnd.randint(1, 5)}")
        case "restoresnap" if nodes:
            nid = pick(nodes)
            snaps = V.list_node_snapshots(store, nid)
            if snaps:
                V.restore_node_snapshot(store, rnd.choice(snaps).id,
                                        mode=rnd.choice(["inplace", "copy"]))


def assert_consistent(store: Store) -> None:
    issues = [i for i in check(store) if i.kind != "missing_required"]
    assert issues == [], issues
    fresh = NodeIndex(store.conn)
    assert {i: (e.parent_id, e.position, e.name, e.type_id, e.deleted_at)
            for i, e in fresh.entries.items()} == index_snapshot(store)


@pytest.mark.parametrize("seed", fuzz_seeds(range(12)))
def test_random_sequences(seed):
    rnd = random.Random(seed)
    store = Store.memory(undo_depth=10_000)
    start = dump(store)
    errors = 0
    for _ in range(150):
        try:
            step(store, rnd)
        except TreenodeError:
            errors += 1
        assert_consistent(store)
    end = dump(store), index_snapshot(store)
    while store.undo():
        pass
    assert dump(store) == start
    assert_consistent(store)
    while store.redo():
        pass
    assert (dump(store), index_snapshot(store)) == end
    assert_consistent(store)
    assert errors < 150
