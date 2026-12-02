"""Randomized tests of the text formats: import/export round-trips (json, opml,
md, csv, txt), importing mangled input, the subtree notes document
(core/subtreedoc.py), the node document (core/nodedoc.py) and the query
language (parse + run + group on random queries).

Each seed builds a random tree with awkward names/notes/tags/types/fields.
Invariants: exports re-import to the same outline (plus notes, tags, types
and fields where the format carries them), any import either fails with a
TreenodeError or leaves an intact database whose undo removes it, documents
round-trip and apply as one undo step, and queries never fail with anything
but a QueryError. Run many seeds with tools/fuzz_campaign.py.
"""

from __future__ import annotations

import random

import pytest
from conftest import dump, fuzz_seeds, index_snapshot

from treenode.core import nodedoc as ND
from treenode.core import ops
from treenode.core import subtreedoc as SD
from treenode.core import typesys as T
from treenode.core.check import check
from treenode.core.fields import Kind
from treenode.core.index import NodeIndex
from treenode.core.query import QueryError, run_grouped_query, run_query
from treenode.core.store import Store
from treenode.errors import TreenodeError
from treenode.io import export_text, import_text

NAME_BITS = [
    "alpha", "Beta", "gamma #x", "#lead", "δέλτα", "日本", "a,b", 'q"uote', "it's", "<&>", "a/b",
    "x\\y", "- dash", "* star", "1. one", "## hash", "@@@", "[1] br", "  pad", "tab\tin", "😀",
    "#a/b", "e=mc", "a:b", "(paren)", "OR", "NOT", "-neg", "!", "~", "%", "​", "ﬁ",
]
NOTE_LINES = [
    "", "plain", "#tag in notes", "  indented", "- [ ] task", "# heading", "@@@ marker",
    "\\@@@ esc", "<b>x</b>", "a,b,\"c\"", "trailing ", "\ttab", "[[Alpha]]", "> quote", "1. item",
    "```", "---", "日本語",
]
QUERY_ATOMS = [
    "alpha", "Beta", "#x", "#a/*", "#*", "#*a*", "#a?b", "type:Task", "type:Node", "name:al",
    "notes:plain", "text:plain", 'text:"a b"', 'under:"alpha"', "has:notes", "has:children", "has:tags", "has:score",
    "defined:score", "is:trashed", "is:tagged", "is:leaf", "is:root", "is:bookmarked",
    "score>1", "score<=3", "score=2", "score!=2", "when>today", "when<-3d", "when>=+1w",
    "created>-1d", "modified<today", "depth>1", "depth=0", "done=true", "done=false",
    "title~a", 'title="a b"', "sort:name", "sort:-created", "sort:score", "sort:depth",
    "group:tag", "group:tagset", "group:type", "group:parent", "group:score", "group:ancestor",
    "group:ancestor/2", "group:created/day", "group:when/week", "group:when/month", "group:-name",
    "OR", "AND", "NOT", "-", "(", ")", '"', "or", "and", "-#x", "-(", "parent:(", "child:(",
    "ancestor:(", "descendant:(", "日本", "*", "=", ":", "#", "score>", ">", "when>2026-01-01",
    "when<2026-13-45", "score>abc", "price>3", "price<10 USD",
]
KINDS = [Kind.STRING, Kind.INTEGER, Kind.FLOAT, Kind.CURRENCY, Kind.DATE, Kind.CHECKBOX,
         Kind.BOOLEAN, Kind.TEXT, Kind.URL]
VALUES = {
    Kind.STRING: ["a", "a b #v", "x,y"], Kind.INTEGER: ["0", "3", "-7"], Kind.FLOAT: ["2.5", "-0.1"],
    Kind.CURRENCY: ["3 USD", "4.25 EUR"], Kind.DATE: ["2026-01-01", "2025-12-31"],
    Kind.CHECKBOX: ["yes", "no"], Kind.BOOLEAN: ["yes", "no"], Kind.TEXT: ["multi\nline #t", "one"],
    Kind.URL: ["https://example.com/a?b=c"],
}


def rname(rnd: random.Random) -> str:
    name = " ".join(rnd.choice(NAME_BITS) for _ in range(rnd.randint(1, 3))).strip()
    return name or "x"


def rnotes(rnd: random.Random) -> str:
    if rnd.random() < 0.4:
        return ""
    return "\n".join(rnd.choice(NOTE_LINES) for _ in range(rnd.randint(1, 5)))


def build(rnd: random.Random, n: int = 25) -> Store:
    s = Store.memory(undo_depth=10_000)
    task = ops.create_type(s, "Task")
    fields = {}
    for fname, kind in [("score", Kind.INTEGER), ("when", Kind.DATE), ("done", Kind.CHECKBOX),
                        ("title", Kind.STRING), ("price", Kind.CURRENCY)]:
        fields[fname] = (ops.add_field_def(s, "type", task, fname, kind), kind)
    ids: list[int] = []
    for _ in range(n):
        parent = rnd.choice(ids) if ids and rnd.random() < 0.7 else None
        tid = task if rnd.random() < 0.5 else None
        nid = ops.create_node(s, rname(rnd), parent, notes=rnotes(rnd), type_id=tid)
        ids.append(nid)
        if tid is not None:
            for fid, kind in fields.values():
                if rnd.random() < 0.5:
                    ops.set_field_value(s, nid, fid, rnd.choice(VALUES[kind]))
        if rnd.random() < 0.3:
            ops.add_manual_tags(s, [nid], [rnd.choice(["m1", "a/b", "x", "日本"])])
        if rnd.random() < 0.15:
            kind = rnd.choice(KINDS)
            fid = ops.add_field_def(s, "node", nid, f"f{rnd.randint(0, 3)}", kind)
            ops.set_field_value(s, nid, fid, rnd.choice(VALUES[kind]))
    for nid in rnd.sample(ids, min(len(ids), 3)):
        if rnd.random() < 0.5 and s.index.is_live(nid):
            ops.trash_nodes(s, [nid])
    if ids and rnd.random() < 0.5:
        live = [i for i in ids if s.index.is_live(i)]
        if live:
            ops.set_bookmark(s, rnd.choice(live), letter="a")
    return s


def outline(store: Store, parent=None, depth=0) -> list[str]:
    out = []
    for c in store.index.children(parent):
        out.append("  " * depth + store.index.get(c).name)
        out += outline(store, c, depth + 1)
    return out


def walk_rows(store: Store) -> list[dict]:
    return [store.get("node", i) for i in store.index.walk()]


def manual_tags(store: Store, nid: int) -> set[str]:
    return {t for t, src in ops.effective_tags(store, nid).items() if "manual" in src}


def assert_intact(store: Store, what: str) -> None:
    issues = [x for x in check(store) if x.kind not in ("missing_required", "broken_wikilink")]
    assert not issues, f"{what}: {issues}"
    fresh = NodeIndex(store.conn)
    assert {i: (e.parent_id, e.position, e.name, e.type_id, e.deleted_at)
            for i, e in fresh.entries.items()} == index_snapshot(store), what


# ---- import/export round trips ----------------------------------------------

NOTES_FORMATS = ("json", "jsonl", "opml", "md", "csv")
TYPE_TAG_FORMATS = ("json", "jsonl", "opml", "csv")


def check_roundtrip(src: Store, fmt: str, seed: int) -> None:
    what = f"seed={seed} fmt={fmt}"
    text = export_text(src, fmt)
    dst = Store.memory()
    import_text(dst, fmt, text)
    assert_intact(dst, what)
    assert outline(dst) == outline(src), what
    a, b = list(src.index.walk()), list(dst.index.walk())
    for x, y in zip(a, b):
        if fmt in NOTES_FORMATS:
            want = src.get("node", x)["notes"]
            if fmt == "md":  # blank lines come back empty; leading/trailing ones go
                want = "\n".join(ln if ln.strip() else "" for ln in want.split("\n")).strip("\n")
            assert dst.get("node", y)["notes"] == want, f"{what} notes of {x}"
        if fmt in TYPE_TAG_FORMATS:
            assert manual_tags(dst, y) == manual_tags(src, x), f"{what} tags of {x}"
            tx = T.get_type(src, src.get("node", x)["type_id"]).name
            ty = T.get_type(dst, dst.get("node", y)["type_id"]).name
            assert tx == ty, f"{what} type of {x}"
        if fmt == "json":
            vx = {d.name: ops.node_values(src, x).get(d.id) for d in ops.node_fields(src, x)}
            vy = {d.name: ops.node_values(dst, y).get(d.id) for d in ops.node_fields(dst, y)}
            assert vx == vy, f"{what} values of {x}"
        elif fmt == "jsonl":
            vx = {d.name: v for d in ops.node_fields(src, x)
                  if (v := ops.node_values(src, x).get(d.id)) is not None}
            vy = {d.name: v for d in ops.node_fields(dst, y)
                  if (v := ops.node_values(dst, y).get(d.id)) is not None}
            assert vx == vy, f"{what} values of {x}"
    # exporting the copy is a fixed point (export -> import -> export is stable)
    if fmt not in ("json", "jsonl"):
        again = export_text(dst, fmt)
        d3 = Store.memory()
        import_text(d3, fmt, again)
        assert export_text(d3, fmt) == again, what + " export not stable"
    # importing again under a node, then undo, restores the copy
    before = dump(dst), index_snapshot(dst)
    if b:
        import_text(dst, fmt, text, b[0])
        assert_intact(dst, what + " nested")
        assert dst.undo() is not None
        assert (dump(dst), index_snapshot(dst)) == before, what + " nested undo"


def mangle(rnd: random.Random, text: str) -> str:
    chars = list(text)
    for _ in range(rnd.randint(1, 8)):
        if not chars:
            break
        i = rnd.randrange(len(chars))
        op = rnd.random()
        if op < 0.3:
            del chars[i:i + rnd.randint(1, 20)]
        elif op < 0.6:
            chars.insert(i, rnd.choice(['"', "<", ">", "&", "\n", " ", "\t", ",", "{", "}", "[", "]",
                                        "#", "-", "\\", "\x00", "﻿", "\r", "@@@ "]))
        elif op < 0.8:
            j = rnd.randrange(len(chars))
            chars[i], chars[j] = chars[j], chars[i]
        else:
            chars[i:i] = chars[rnd.randrange(len(chars)):][:rnd.randint(1, 40)]
    return "".join(chars)


def check_mangled_import(src: Store, fmt: str, rnd: random.Random, seed: int) -> None:
    text = mangle(rnd, export_text(src, fmt))
    dst = Store.memory()
    before = dump(dst)
    try:
        import_text(dst, fmt, text)
    except TreenodeError:
        assert dump(dst) == before, f"seed={seed} fmt={fmt}: failed import left changes"
        return
    assert_intact(dst, f"seed={seed} fmt={fmt} mangled")
    if dump(dst) != before:
        assert dst.undo() is not None
    assert dump(dst) == before, f"seed={seed} fmt={fmt}: undo of import"


# ---- subtree notes document ---------------------------------------------------


def check_subtreedoc(store: Store, rnd: random.Random, seed: int) -> None:
    live = list(store.index.walk())
    if not live:
        return
    root = rnd.choice(live)
    what = f"seed={seed} subtreedoc root={root}"
    text = SD.render(store, root)
    base = SD.parse(text)
    assert base == [SD.Section(s.id, s.depth, s.name, s.notes, s.line) for s in base]
    assert [(s.id, s.depth, s.name, s.notes) for s in base] == \
        [(s.id, s.depth, s.name, s.notes) for s in SD.subtree_sections(store, root)], what
    assert SD.plan(store, root, base).empty, what
    # random edits: renames, notes, new sections after existing ones
    doc = [SD.Section(s.id, s.depth, s.name, s.notes) for s in base]
    out: list[SD.Section] = []
    for i, s in enumerate(doc):
        if rnd.random() < 0.3:
            s.name = rname(rnd)
        if rnd.random() < 0.3:
            s.notes = rnotes(rnd)
        out.append(s)
        if rnd.random() < 0.25:
            nxt = doc[i + 1].depth if i + 1 < len(doc) else 1
            # a new section can sit at depth 1..s.depth+1 but must not adopt the next
            # existing section as its child (that would move it)
            lo = max(1, nxt)
            if lo <= s.depth + 1:
                name = rname(rnd)
                if name.startswith("["):  # '@@@ [N] ...' would read as existing node N
                    name = "n" + name
                out.append(SD.Section(None, rnd.randint(lo, s.depth + 1), name, rnotes(rnd)))
    edited = SD.render_sections(out)
    parsed = SD.parse(edited)
    assert [(s.id, s.depth, s.name, s.notes) for s in parsed] == \
        [(s.id, s.depth, s.name, s.notes) for s in out], what + " render/parse of edited doc"
    before = dump(store), index_snapshot(store)
    changed = SD.apply(store, root, parsed, base)
    assert_intact(store, what)
    after = SD.subtree_sections(store, root)
    want = [(s.name, s.notes, s.depth) for s in out]
    got = [(s.name, s.notes, s.depth) for s in after]
    assert got == want, what + " applied result"
    if changed:
        assert store.undo() is not None
        assert (dump(store), index_snapshot(store)) == before, what + " undo"
        assert store.redo() is not None
        assert [(s.name, s.notes, s.depth) for s in SD.subtree_sections(store, root)] == want


def check_mangled_subtreedoc(store: Store, rnd: random.Random, seed: int) -> None:
    live = list(store.index.walk())
    if not live:
        return
    root = rnd.choice(live)
    base = SD.subtree_sections(store, root)
    text = mangle(rnd, SD.render(store, root))
    before = dump(store), index_snapshot(store)
    try:
        doc = SD.parse(text)
        changed = SD.apply(store, root, doc, base)
    except TreenodeError:
        assert (dump(store), index_snapshot(store)) == before
        return
    assert_intact(store, f"seed={seed} mangled subtreedoc")
    if changed:
        assert store.undo() is not None
    assert (dump(store), index_snapshot(store)) == before


# ---- node document ------------------------------------------------------------


def check_nodedoc(store: Store, rnd: random.Random, seed: int) -> None:
    live = list(store.index.walk())
    if not live:
        return
    nid = rnd.choice(live)
    what = f"seed={seed} nodedoc node={nid}"
    before = dump(store), index_snapshot(store)
    doc = ND.parse(ND.render(store, nid))
    assert not ND.apply(store, nid, doc), what + ": unchanged document applied changes"
    assert (dump(store), index_snapshot(store)) == before, what
    text = mangle(rnd, ND.render(store, nid))
    try:
        changed = ND.apply(store, nid, ND.parse(text))
    except TreenodeError:
        assert (dump(store), index_snapshot(store)) == before, what
        return
    assert_intact(store, what + " mangled")
    if changed:
        assert store.undo() is not None
    assert (dump(store), index_snapshot(store)) == before, what + " undo"


# ---- query language -------------------------------------------------------------


def rquery(rnd: random.Random) -> str:
    parts = []
    for _ in range(rnd.randint(1, 6)):
        a = rnd.choice(QUERY_ATOMS)
        if rnd.random() < 0.1:
            a = a[: rnd.randint(0, len(a))]
        parts.append(a)
    sep = " " if rnd.random() < 0.9 else ""
    return sep.join(parts)


def check_queries(store: Store, rnd: random.Random, seed: int) -> None:
    live = list(store.index.walk())
    for _ in range(40):
        q = rquery(rnd)
        root = rnd.choice(live) if live and rnd.random() < 0.2 else None
        try:
            ids = run_query(store, q, root)
            groups = run_grouped_query(store, q, root)
        except QueryError:
            continue
        except TreenodeError as e:  # e.g. under: no such node
            if "QueryError" in type(e).__name__ or "not found" in str(e).lower() or \
                    "no node" in str(e).lower():
                continue
            raise AssertionError(f"seed={seed} query {q!r}: {type(e).__name__}: {e}") from e
        except Exception as e:
            raise AssertionError(f"seed={seed} query {q!r}: {type(e).__name__}: {e}") from e
        assert len(ids) == len(set(ids)), f"seed={seed} query {q!r}: duplicate ids"
        if root is not None and "is:trashed" not in q:
            sub = set(store.index.walk(root))
            assert set(ids) <= sub, f"seed={seed} query {q!r}: result outside root"
        if groups is not None:
            grouped = {i for g in groups for i in g.ids}
            assert grouped <= set(ids), f"seed={seed} query {q!r}: group has non-result"


# ---- JSON/JSONL placement, subtree export, shorthand fields & merge fuzzing ----


def _rand_shorthand_fields(rnd: random.Random, ext_id: str | None) -> dict:
    fields: dict = {}
    if ext_id is not None:
        fields["ext_id"] = ext_id
    pool = [
        ("qty", rnd.randint(-50, 500)),
        ("weight", round(rnd.uniform(-10, 99), 2)),
        ("ok", rnd.choice([True, False])),
        ("when", f"2026-{rnd.randint(1, 12):02d}-{rnd.randint(1, 28):02d}"),
        ("link", f"https://example.com/{rnd.randint(1, 99)}"),
        ("memo", f"l1\nl2 {rnd.randint(1, 9)}"),
        ("label", rnd.choice(["plain", "with #hash", "a/b", 'q"uote', "日本語"])),
        ("price", {"kind": "currency", "value": f"{rnd.randint(1, 99)}.50 AUD"}),
        ("done", {"kind": "checkbox", "value": rnd.choice(["true", "false"])}),
        ("empty_val", None),
    ]
    for k, v in rnd.sample(pool, rnd.randint(0, 5)):
        fields[k] = v
    return fields


def _rand_bare_node(rnd: random.Random, depth: int, counter: list[int], with_key: bool) -> dict:
    idx = counter[0]
    counter[0] += 1
    name = f"N{idx} " + rnd.choice(["Kitchen", "Garage", "Item/1", 'A "B"', "cafe", "棚"])
    node: dict = {"name": name}
    if rnd.random() < 0.7:
        node["notes"] = rnd.choice(["", "note line", "line1\n\nline2 #parsed"])
    if rnd.random() < 0.7:
        node["tags"] = rnd.sample(["#room", "home", "a/b", "#item"], rnd.randint(0, 3))
    ext_id = f"K{idx}" if (with_key and rnd.random() < 0.75) else None
    fields = _rand_shorthand_fields(rnd, ext_id)
    if fields:
        node["fields"] = fields
    if depth < 2 and rnd.random() < 0.65:
        node["children"] = [
            _rand_bare_node(rnd, depth + 1, counter, with_key)
            for _ in range(rnd.randint(1, 3))
        ]
    return node


def check_serialized_io_fuzz(src: Store, rnd: random.Random, seed: int) -> None:
    import json

    live = list(src.index.walk())
    if live:
        # 1. Clean subtree export: never includes saved_searches; only used type closure
        picks = rnd.sample(live, min(len(live), rnd.randint(1, 3)))
        sub_text = export_text(src, "json", picks)
        parsed = json.loads(sub_text)
        assert "saved_searches" not in parsed, f"seed={seed}: subtree export included saved_searches"
        # Import subtree with random placement (--child/--below/--above/--top) across any format + undo
        pfmt = rnd.choice(["json", "jsonl", "opml", "md", "csv", "txt"])
        sub_payload = sub_text if pfmt == "json" else export_text(src, pfmt, picks)
        dst = Store.memory()
        import_text(dst, "json", export_text(src, "json"))
        dst_live = list(dst.index.walk())
        if dst_live:
            where = rnd.choice(["child", "below", "above", "top"])
            target = None if where == "top" else rnd.choice(dst_live)
            before = dump(dst), index_snapshot(dst)
            if where in ("below", "above") and target is not None:
                te = dst.index.get(target)
                sib_before = list(dst.index.children(te.parent_id))
                want_pos = te.position + (1 if where == "below" else 0)
            got = import_text(dst, pfmt, sub_payload, where=where, target_id=target)
            assert_intact(dst, f"seed={seed} subtree fmt={pfmt} where={where}")
            if where in ("below", "above") and target is not None and got:
                sib_after = list(dst.index.children(te.parent_id))
                assert sib_after[want_pos:want_pos + len(got)] == got, (
                    f"seed={seed} fmt={pfmt} placement {where} wrong slot"
                )
                assert len(sib_after) == len(sib_before) + len(got)
            if got:
                assert dst.undo() is not None
                assert (dump(dst), index_snapshot(dst)) == before, f"seed={seed} placement undo"

    # 2. Bare JSON / JSONL + shorthand fields + placement + non-destructive merge/upsert
    fmt = rnd.choice(["json", "jsonl"])
    counter = [0]
    wave1 = [_rand_bare_node(rnd, 0, counter, with_key=True) for _ in range(rnd.randint(1, 4))]
    if fmt == "json":
        payload1 = json.dumps(wave1[0] if len(wave1) == 1 and rnd.random() < 0.5 else wave1)
    else:
        payload1 = "\n".join(json.dumps(n) for n in wave1) + "\n"

    ms = Store.memory()
    anchor = ops.create_node(ms, "Anchor")
    stats1: dict[str, int] = {}
    import_text(ms, fmt, payload1, where="child", target_id=anchor,
                merge=True, merge_key="ext_id", stats=stats1)
    assert_intact(ms, f"seed={seed} merge wave1 fmt={fmt}")
    assert stats1["created"] >= len(wave1) and stats1["updated"] == 0

    # User customizations in treenode: rename some keyed nodes, add tags/fields/children
    user_tags: dict[int, str] = {}
    user_fields: dict[int, str] = {}
    user_kids: dict[int, int] = {}
    for nid in list(ms.index.walk(anchor)):
        vals = {d.name: ops.node_values(ms, nid).get(d.id) for d in ops.node_fields(ms, nid)}
        if "ext_id" in vals and rnd.random() < 0.5:
            ops.rename_node(ms, nid, f"UserRenamed_{nid}")
        if rnd.random() < 0.5:
            ops.add_manual_tags(ms, [nid], ["usertag"])
            user_tags[nid] = "usertag"
        if rnd.random() < 0.4:
            fd = ops.add_field_def(ms, "node", nid, "user_only", "string")
            ops.set_field_value(ms, nid, fd, f"keep_{nid}")
            user_fields[nid] = f"keep_{nid}"
        if rnd.random() < 0.3:
            user_kids[nid] = ops.create_node(ms, f"UserChild_{nid}", nid)

    # Wave 2: mutate wave1 copy (change notes/fields/names, add a new item) and merge again
    wave2 = json.loads(json.dumps(wave1))
    for n in wave2:
        if rnd.random() < 0.5:
            n["notes"] = f"updated note {seed}"
        else:
            n.pop("notes", None)  # omitted -> must preserve existing notes
        n["tags"] = ["#wave2"]
        if isinstance(n.get("fields"), dict):
            n["fields"]["wave"] = 2
    wave2.append(_rand_bare_node(rnd, 0, counter, with_key=True))
    payload2 = json.dumps(wave2) if fmt == "json" else "\n".join(json.dumps(n) for n in wave2) + "\n"

    before_w2 = dump(ms), index_snapshot(ms)
    stats2: dict[str, int] = {}
    import_text(ms, fmt, payload2, where="child", target_id=anchor,
                merge=True, merge_key="ext_id", stats=stats2)
    assert_intact(ms, f"seed={seed} merge wave2 fmt={fmt}")
    assert stats2["updated"] >= 1 and stats2["created"] >= 1

    # Non-destructive invariants: user tags, user fields, and user children survived!
    for nid, tag in user_tags.items():
        assert tag in manual_tags(ms, nid), f"seed={seed}: merge dropped user tag on {nid}"
    for nid, val in user_fields.items():
        got_vals = {d.name: ops.node_values(ms, nid).get(d.id) for d in ops.node_fields(ms, nid)}
        assert got_vals.get("user_only") == val, f"seed={seed}: merge dropped user field on {nid}"
    for parent_nid, kid_nid in user_kids.items():
        assert ms.index.is_live(kid_nid) and ms.index.get(kid_nid).parent_id == parent_nid, (
            f"seed={seed}: merge dropped user child {kid_nid}"
        )

    # Undo/redo roundtrip of merge
    after_w2 = dump(ms), index_snapshot(ms)
    assert ms.undo() is not None
    assert (dump(ms), index_snapshot(ms)) == before_w2, f"seed={seed}: merge undo diverged"
    assert ms.redo() is not None
    assert (dump(ms), index_snapshot(ms)) == after_w2, f"seed={seed}: merge redo diverged"

    # 3. Adversarial malformed payloads must raise TreenodeError cleanly with zero mutations
    bad_payloads = [
        '{"name": null}',
        '{"name": 123}',
        '{"name": ["a"]}',
        '{"name": ""}',
        '{"name": "   "}',
        '{"name": "line1\\nline2"}',
        '{"name": "ok", "notes": 123}',
        '{"name": "ok", "type": 123}',
        '{"name": "ok", "tags": "home"}',
        '{"name": "ok", "tags": [123]}',
        '{"name": "ok", "tags": 123}',
        '{"name": "ok", "created_at": [1]}',
        '{"name": "ok", "ref": [1, 2]}',
        '{"name": "ok", "ref": true}',
        '{"name": "ok", "fields": 123}',
        '{"name": "ok", "fields": ["bad"]}',
        '{"name": "ok", "fields": {"": "v"}}',
        '{"name": "ok", "fields": [{"name": 123, "value": "1"}]}',
        '{"name": "ok", "fields": [{"name": "x", "kind": "nope", "value": "1"}]}',
        '{"name": "ok", "fields": {"x": {"kind": "integer", "value": "not_int"}}}',
        '{"name": "ok", "children": "not_a_list"}',
        '{"name": "ok", "children": 123}',
        '{"name": "ok", "children": [123]}',
        '{"format": "treenode", "version": 999, "nodes": []}',
        '{"format": "treenode", "version": "1", "nodes": []}',
        '{"format": "treenode", "version": null, "nodes": []}',
        '{"format": "treenode", "version": true, "nodes": []}',
        '{"format": "treenode", "version": 1, "types": 123, "nodes": []}',
        '{"format": "treenode", "version": 1, "types": [{"name": "T", "icon": [1]}], "nodes": []}',
        '{"format": "wrong", "nodes": []}',
        '[1, 2, 3]',
        '[{"name": null}]',
    ]
    for bad in rnd.sample(bad_payloads, 4):
        bs = Store.memory()
        b0 = dump(bs)
        for bfmt in ("json", "jsonl"):
            with pytest.raises(TreenodeError):
                import_text(bs, bfmt, bad)
            assert dump(bs) == b0, f"seed={seed} bad {bfmt} left dirty state: {bad}"


# ---- driver -----------------------------------------------------------------------


@pytest.mark.parametrize("seed", fuzz_seeds(range(20)))
def test_fuzz_formats(seed):
    rnd = random.Random(seed)
    src = build(rnd, rnd.randint(1, 30))
    assert_intact(src, f"seed={seed} build")
    for fmt in ("json", "jsonl", "opml", "md", "csv", "txt"):
        check_roundtrip(src, fmt, seed)
        check_mangled_import(src, fmt, rnd, seed)
    check_serialized_io_fuzz(src, rnd, seed)
    for _ in range(3):
        check_subtreedoc(src, rnd, seed)
        check_mangled_subtreedoc(src, rnd, seed)
        check_nodedoc(src, rnd, seed)
    check_queries(src, rnd, seed)
