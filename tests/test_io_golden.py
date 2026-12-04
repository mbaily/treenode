"""Backward-compatibility golden fixture tests for treenode JSON & JSONL v1.

Fixtures in `tests/fixtures/json_golden/` are frozen snapshots of v1 exports and
lightweight input forms. Never casually regenerate them — any diff here signals
a wire-format change that could break imports of older user backups.
"""

from __future__ import annotations

import json
from pathlib import Path

from treenode.core import fields as F, ops, typesys as T
from treenode.core.check import check
from treenode.core.sheet import Sheet
from treenode.core.store import Store
from treenode.io import export_text, import_text

GOLDEN_DIR = Path(__file__).parent / "fixtures" / "json_golden"


def _read_golden(name: str) -> str:
    return (GOLDEN_DIR / name).read_text(encoding="utf-8")


def test_golden_v1_full_import_and_exact_reexport():
    """Importing the frozen full v1 envelope into an empty DB preserves every
    feature (all 13 field kinds, type inheritance + overrides + child_type +
    default_tags, ad-hoc fields, spreadsheets, forward/backward node links,
    bookmarks, pinned saved searches, voice readouts) and re-exports
    byte-for-byte identically."""
    raw = _read_golden("v1_full.json")
    s = Store.memory()
    roots = import_text(s, "json", raw)
    assert len(roots) == 2
    assert check(s) == []

    # Exact byte-for-byte wire-format compatibility on whole-DB and subtree re-export
    assert export_text(s, "json") == raw
    assert export_text(s, "json", [roots[0]]) == _read_golden("v1_subtree.json")

    # Semantic verification of key features
    t_work = T.find_type(s, "WorkItem")
    t_sprint = T.find_type(s, "SprintTask")
    assert t_sprint.parent_id == t_work.id
    assert t_work.child_type_id == t_sprint.id

    n1 = roots[0]
    kids = list(s.index.children(n1))
    assert len(kids) == 1
    n2 = kids[0]

    vals1 = {d.name: v for d, v in _field_map(s, n1)}
    vals2 = {d.name: v for d, v in _field_map(s, n2)}
    assert vals1["code"] == "WI-101"
    assert vals1["points"] == 42
    assert vals1["hours"] == 3.75
    assert vals1["billable"] is True
    assert vals1["done"] is True
    assert vals1["related"] == n2  # forward link remapped accurately
    assert vals2["related"] == n1  # backward link remapped accurately
    assert vals2["done"] == "cancelled"
    assert vals1["owner"] == "Alice"  # ad-hoc field preserved

    # Spreadsheet preserved and formula evaluates cleanly
    sheet = vals1["estimate"] if isinstance(vals1["estimate"], Sheet) else Sheet.loads(str(vals1["estimate"]))
    assert sheet.evaluate()["B3"].value == 100

    # Bookmarks, saved searches, voice readouts
    bms = s.read("SELECT letter, name, node_id FROM bookmark ORDER BY position")
    assert [(b["letter"], b["name"], b["node_id"]) for b in bms] == [
        ("a", "Alpha Root", n1),
        (None, "API Task", n2),
        ("z", "Other Note", roots[1]),
    ]
    searches = s.read("SELECT name, query, pinned FROM saved_search ORDER BY position")
    assert [(r["name"], r["query"], r["pinned"]) for r in searches] == [
        ("Urgent Work", "#alpha type:WorkItem", 1),
        ("All Notes", "type:Standalone", 0),
    ]
    voices = s.read("SELECT name, query, max_words, skip_tags, pinned FROM voice_readout ORDER BY position")
    assert [(r["name"], r["query"], r["max_words"], r["skip_tags"], r["pinned"]) for r in voices] == [
        ("Morning Brief", "#alpha", 12, 1, 1),
        ("Quick Check", "type:SprintTask", 6, 0, 0),
    ]


def test_golden_v1_subtree_import():
    """Importing a frozen v1 subtree export (no saved_searches/voice_readouts)
    creates only its required type closure and re-exports identically."""
    raw = _read_golden("v1_subtree.json")
    s = Store.memory()
    roots = import_text(s, "json", raw)
    assert len(roots) == 1
    assert check(s) == []
    custom_types = {t.name for t in T.all_types(s) if not t.builtin}
    assert custom_types == {"WorkItem", "SprintTask"}
    assert export_text(s, "json", [roots[0]]) == raw


def test_golden_v1_legacy_minimal_backward_compat():
    """An older v1 backup written before `voice_readouts`, `overrides`, and
    `saved_search.pinned` existed must still import cleanly with zero data loss."""
    raw = _read_golden("v1_legacy_minimal.json")
    s = Store.memory()
    roots = import_text(s, "json", raw)
    assert len(roots) == 1
    assert check(s) == []

    root = roots[0]
    assert s.index.get(root).name == "Old Backup Root #archive"
    vals = {d.name: v for d, v in _field_map(s, root)}
    assert vals["done"] is True
    assert F.canonical_text(F.Kind.CURRENCY, vals["cost"]) == "49.95 USD"

    bms = s.read("SELECT letter, name, node_id FROM bookmark")
    assert bms == [{"letter": "b", "name": "Legacy Root", "node_id": root}]
    searches = s.read("SELECT name, query, pinned, view_mode FROM saved_search")
    assert searches == [{"name": "Legacy Items", "query": "type:LegacyTask", "pinned": 0, "view_mode": "list"}]
    assert s.read("SELECT * FROM voice_readout") == []


def test_golden_v1_shorthand_and_bare():
    """Frozen bare-node array with shorthand `fields` imports cleanly and is
    idempotent under `merge=True, merge_key='sku'`."""
    raw = _read_golden("v1_shorthand_and_bare.json")
    s = Store.memory()
    roots = import_text(s, "json", raw)
    assert len(roots) == 2
    assert check(s) == []

    w_a, w_b = roots
    vals_a = {d.name: (d.kind, v) for d, v in _field_map(s, w_a)}
    assert vals_a["sku"] == (F.Kind.STRING, "SKU-001")
    assert vals_a["count"] == (F.Kind.INTEGER, 7)
    assert vals_a["in_stock"] == (F.Kind.BOOLEAN, True)
    assert vals_a["price"][0] is F.Kind.CURRENCY
    assert F.canonical_text(F.Kind.CURRENCY, vals_a["price"][1]) == "19.95 AUD"
    assert vals_a["launch"][0] is F.Kind.DATE

    vals_b = {d.name: (d.kind, v) for d, v in _field_map(s, w_b)}
    assert vals_b["homepage"] == (F.Kind.URL, "https://example.com/widget-b")

    # Re-importing with merge_key="sku" must update in place without duplicating
    before_count = len(s.index.entries)
    stats: dict[str, int] = {}
    import_text(s, "json", raw, merge=True, merge_key="sku", stats=stats)
    assert len(s.index.entries) == before_count
    assert stats["created"] == 0
    assert stats["updated"] >= 2
    assert check(s) == []


def test_golden_v1_stream_jsonl():
    """Frozen JSONL stream mixing a full v1 envelope + bare shorthand lines
    imports cleanly with types, bookmarks, searches, and voice readouts intact."""
    raw = _read_golden("v1_stream.jsonl")
    s = Store.memory()
    roots = import_text(s, "jsonl", raw)
    assert len(roots) == 3
    assert check(s) == []

    names = [s.index.get(r).name for r in roots]
    assert names == ["Dune #scifi", "Foundation #scifi", "Standalone Entry"]
    assert [s.index.get(c).name for c in s.index.children(roots[1])] == ["Part 1"]

    vals_dune = {d.name: v for d, v in _field_map(s, roots[0])}
    vals_fnd = {d.name: v for d, v in _field_map(s, roots[1])}
    assert vals_dune["author"] == "Frank Herbert"
    assert vals_fnd["author"] == "Isaac Asimov"

    assert s.read("SELECT letter, name, node_id FROM bookmark") == [
        {"letter": "d", "name": "Dune", "node_id": roots[0]}
    ]
    assert s.read("SELECT name, query, pinned FROM saved_search") == [
        {"name": "Sci-Fi", "query": "#scifi", "pinned": 1}
    ]
    assert s.read("SELECT name, query, max_words, skip_tags FROM voice_readout") == [
        {"name": "Books", "query": "type:Book", "max_words": 8, "skip_tags": 1}
    ]


def _field_map(store: Store, node_id: int) -> list[tuple[F.FieldDef, object]]:
    defs = ops.node_fields(store, node_id)
    vals = ops.node_values(store, node_id)
    return [(d, vals[d.id]) for d in defs if d.id in vals]
