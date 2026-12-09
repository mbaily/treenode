"""Full-fidelity JSON export & import fuzzer (Python core + web /api/export/json).

Each seed constructs a rich, adversarial database exercising every feature JSON
full-fidelity export carries:
  - multi-level custom type hierarchies (icon, color, child_type, default_tags)
  - all 13 field kinds (string, text, integer, float, currency, boolean,
    checkbox incl. allow_cancelled + 'cancelled', date, datetime, enum, url,
    node_link, spreadsheet)
  - field options (required, default_value, min_value, max_value, regex,
    enum_values, rollup, allow_cancelled)
  - subtype field overrides (both tightening AND relaxing/clearing options,
    including multi-level A -> B -> C overrides)
  - ad-hoc node fields with options, cleared default values, type changes,
    non-contiguous IDs, trashed nodes/subtrees
  - bookmarks (with/without letter, custom names, positions), saved searches
    (pinned/unpinned), voice readouts (max_words, skip_tags, pinned),
    expanded flags, created_at/modified_at timestamps
  - empty DBs, unicode/emoji/special chars

Invariants per seed:
  1. Whole-DB JSON export -> fresh import -> intact DB -> deep structural
     equality (types, overrides, effective fields, nodes, notes, timestamps,
     expanded, tags, values, node_links, spreadsheets, bookmarks, saved
     searches, voice readouts) + ref-normalized fixed-point re-export + undo/redo.
  2. Subtree JSON export (random 1..3 roots incl. ancestor/descendant overlap)
     -> no saved_searches/voice_readouts, minimal type closure, only in-subtree
     bookmarks -> fresh import & re-import into source + undo.
  3. Web `/api/export/json` endpoint (whole DB & `?roots=...`) matches
     `export_text` byte-for-byte with proper headers.
  4. Mangled JSON & structurally adversarial JSON payloads either fail cleanly
     with TreenodeError (zero mutations) or leave an intact, undoable DB.
"""

from __future__ import annotations

import copy
import json
import random
from datetime import UTC, datetime
from typing import Any

import pytest
from conftest import dump, fuzz_seeds, index_snapshot
from uihelp import run_ui

from treenode.cli import main as cli_main
from treenode.core import fields as F
from treenode.core import ops
from treenode.core import typesys as T
from treenode.core import versioning as V
from treenode.core.check import check
from treenode.core.fields import Kind
from treenode.core.index import NodeIndex
from treenode.core.sheet import Sheet
from treenode.core.store import Store
from treenode.errors import TreenodeError
from treenode.io import export_file, export_text, import_file, import_text
from treenode.web.app import create_app

ALL_KINDS = list(Kind)

NAME_BITS = [
    "alpha", "Beta", "gamma #x", "#lead", "δέλτα", "日本", "a,b", 'q"uote', "it's", "<&>",
    "a/b", "x\\y", "- dash", "* star", "1. one", "## hash", "@@@", "[1] br", "tab\tin",
    "😀", "👨‍👩‍👧‍👦", "#a/b", "e=mc", "a:b", "(paren)", "!", "~", "%", "ﬁ", "café", "e\u0301", "مرحبا",
]
NOTE_LINES = [
    "", "plain", "#tag in notes", "  indented", "- [ ] task", "# heading", "@@@ marker",
    "\\@@@ esc", "<b>x</b>", 'a,b,"c"', "trailing ", "\ttab", "[[Alpha]]", "> quote",
    "1. item", "```", "---", "日本語", "line with 'quotes' & \"double\"", "👨‍👩‍👧‍👦 مرحبا",
]
TYPE_NAMES = [
    "Task", "Project", "Sub Task", "Café", "项目", "Item-A", "Log_1", "Invoice", "Note+",
    "Event", "Metric", "Contact", "Bug #1", "Multi\nLineType",
]
ICONS = [None, "★", "📋", "D", "🔧", "$", "🔥"]
COLORS = [None, "red", "cyan", "#ff00aa", "green", "yellow"]
TAGS = ["m1", "a/b", "x", "日本", "work", "urgent", "a/b/c", "t_1", "foo-bar"]
ENUM_POOLS = [
    ["low", "med", "high"],
    ["open", "in progress", "done", "über"],
    ["a, b", 'q"x', "plain"],
    ["one", "two"],
]


def rname(rnd: random.Random) -> str:
    name = " ".join(rnd.choice(NAME_BITS) for _ in range(rnd.randint(1, 3))).strip()
    return name or "x"


def rnotes(rnd: random.Random) -> str:
    if rnd.random() < 0.35:
        return ""
    return "\n".join(rnd.choice(NOTE_LINES) for _ in range(rnd.randint(1, 4)))


def rsheet(rnd: random.Random) -> str:
    mode = rnd.random()
    if mode < 0.2:
        return Sheet.empty().dumps()
    s = Sheet.empty()
    s = s.set_cell(0, 0, rnd.choice(["Item", "商品", 'Q"1', "line1\nline2", "👨‍👩‍👧‍👦"]))
    s = s.set_cell(0, 1, "Cost")
    v1 = str(rnd.randint(1, 50))
    v2 = f"{rnd.randint(1, 50)}.5"
    s = s.set_cell(1, 0, "x")
    s = s.set_cell(1, 1, v1)
    s = s.set_cell(2, 0, "y")
    s = s.set_cell(2, 1, v2)
    s = s.set_cell(3, 1, rnd.choice(["=SUM(B2:B3)", '=IF(B2>10,"hi","lo")']))
    if rnd.random() < 0.35:
        s = s.set_cell(0, 26, "wide_AA1")
    if rnd.random() < 0.5:
        s = s.set_col_width(0, rnd.randint(8, 24))
    return s.dumps()


def valid_value_for(rnd: random.Random, d: F.FieldDef, live_ids: list[int]) -> str | None:
    """Produce a valid value string satisfying `d`'s constraints, or None if unavailable."""
    k = d.kind
    if k is Kind.STRING:
        if d.regex:
            candidates = ["abc", "a1", "hello", "X_9", "foo"]
        else:
            candidates = ["a", "hello #t", "x,y", 'q"u', "日本語", "plain val"]
        lo = int(d.min_value) if d.min_value is not None else 0
        hi = int(d.max_value) if d.max_value is not None else 1000
        ok = [c for c in candidates if lo <= len(c) <= hi]
        return rnd.choice(ok) if ok else ("a" * max(1, lo))
    if k is Kind.TEXT:
        candidates = ["one", "multi\nline #t", "日本語\n\nline2", 'q"u\n\\slash']
        lo = int(d.min_value) if d.min_value is not None else 0
        hi = int(d.max_value) if d.max_value is not None else 1000
        ok = [c for c in candidates if lo <= len(c) <= hi]
        return rnd.choice(ok) if ok else ("a" * max(1, lo))
    if k is Kind.INTEGER:
        if d.min_value is None and d.max_value is None and rnd.random() < 0.2:
            return rnd.choice(["0", "9007199254740991", "-9007199254740991", "12345678901234567890123456", "-999999999999999999999"])
        lo = int(d.min_value) if d.min_value is not None else -500
        hi = int(d.max_value) if d.max_value is not None else 500
        if lo > hi:
            return None
        return str(rnd.randint(lo, hi))
    if k is Kind.FLOAT:
        if d.min_value is None and d.max_value is None and rnd.random() < 0.35:
            return repr(rnd.choice([
                0.0, -0.0, 1.0, 1e-10, 1e-5, 1e-4, 1e15, 1e16, 1e20,
                -1e-7, 3.141592653589793, 0.30000000000000004, 1e-300, 1e300,
            ]))
        lo = float(d.min_value) if d.min_value is not None else -100.0
        hi = float(d.max_value) if d.max_value is not None else 100.0
        if lo > hi:
            return None
        picks = [0.0, -0.0, 1.0, 2.5, -0.125, 1e-5, 1e-4, round(rnd.uniform(lo, hi), 4)]
        ok = [p for p in picks if lo <= p <= hi]
        return repr(rnd.choice(ok) if ok else lo)
    if k is Kind.CURRENCY:
        if d.min_value is None and d.max_value is None and rnd.random() < 0.25:
            return rnd.choice(["0.00 AUD", "10.50 USD", "-0.01 EUR", "100 JPY", "123456789012.3456 GBP"])
        lo = float(d.min_value) if d.min_value is not None else -200.0
        hi = float(d.max_value) if d.max_value is not None else 500.0
        if lo > hi:
            return None
        amt = round(rnd.uniform(lo, hi), 2)
        code = rnd.choice(["AUD", "USD", "EUR", "JPY", "GBP"])
        return f"{amt:.2f} {code}"
    if k is Kind.BOOLEAN:
        return rnd.choice(["true", "false"])
    if k is Kind.CHECKBOX:
        opts = ["true", "false"]
        if d.allow_cancelled:
            opts.append("cancelled")
        return rnd.choice(opts)
    if k is Kind.DATE:
        picks = ["2024-01-15", "2025-06-30", "2026-05-01", "2026-12-31"]
        ok = [
            p for p in picks
            if (d.min_value is None or p >= d.min_value)
            and (d.max_value is None or p <= d.max_value)
        ]
        return rnd.choice(ok) if ok else (d.min_value or "2026-05-01")
    if k is Kind.DATETIME:
        picks = [
            "2024-02-29T23:59:59.999999Z",
            "2024-03-10T09:15:00Z",
            "2025-11-20T23:59:59Z",
            "2026-01-01T00:00:00.000001Z",
            "2026-01-01T00:00:00.100000Z",
            "2026-05-01T12:30:00Z",
            "2026-06-15T08:00:00.123456Z",
        ]
        ok = [
            p for p in picks
            if (d.min_value is None or p >= d.min_value)
            and (d.max_value is None or p <= d.max_value)
        ]
        return rnd.choice(ok) if ok else (d.min_value or "2026-05-01T12:30:00Z")
    if k is Kind.ENUM:
        if d.enum_values:
            return rnd.choice(d.enum_values)
        return rnd.choice(["alpha", "beta", "über"])
    if k is Kind.URL:
        return rnd.choice([
            "https://example.com/a?b=1&c=2#frag",
            "https://example.org/path/日本",
            "http://localhost:8080/test",
        ])
    if k is Kind.NODE_LINK:
        return str(rnd.choice(live_ids)) if live_ids else None
    if k is Kind.SPREADSHEET:
        return rsheet(rnd)
    return None


def random_field_opts(rnd: random.Random, kind: Kind) -> dict[str, Any]:
    opts: dict[str, Any] = {}
    if rnd.random() < 0.25:
        opts["required"] = True
    if kind is Kind.STRING:
        if rnd.random() < 0.25:
            opts["min_value"] = "1"
        if rnd.random() < 0.25:
            opts["max_value"] = "40"
        if rnd.random() < 0.2:
            opts["regex"] = r"[A-Za-z0-9 _#/-]+"
        if rnd.random() < 0.3:
            opts["default_value"] = "abc"
    elif kind is Kind.TEXT:
        if rnd.random() < 0.2:
            opts["min_value"] = "1"
        if rnd.random() < 0.2:
            opts["max_value"] = "200"
        if rnd.random() < 0.25:
            opts["default_value"] = "def\nline"
    elif kind is Kind.INTEGER:
        if rnd.random() < 0.3:
            opts["min_value"] = "-100"
        if rnd.random() < 0.3:
            opts["max_value"] = "500"
        if rnd.random() < 0.4:
            opts["rollup"] = rnd.choice(["none", "sum", "count", "avg", "min", "max"])
        if rnd.random() < 0.3:
            opts["default_value"] = "7"
    elif kind is Kind.FLOAT:
        if rnd.random() < 0.3:
            opts["min_value"] = "-50.5"
        if rnd.random() < 0.3:
            opts["max_value"] = "250.5"
        if rnd.random() < 0.4:
            opts["rollup"] = rnd.choice(["none", "sum", "count", "avg", "min", "max"])
        if rnd.random() < 0.3:
            opts["default_value"] = "1.5"
    elif kind is Kind.CURRENCY:
        if rnd.random() < 0.3:
            opts["min_value"] = "-100"
        if rnd.random() < 0.3:
            opts["max_value"] = "500"
        if rnd.random() < 0.4:
            opts["rollup"] = rnd.choice(["none", "sum", "count", "avg", "min", "max"])
        if rnd.random() < 0.3:
            opts["default_value"] = "12.50 USD"
    elif kind is Kind.BOOLEAN:
        if rnd.random() < 0.3:
            opts["default_value"] = rnd.choice(["true", "false"])
    elif kind is Kind.CHECKBOX:
        if rnd.random() < 0.55:
            opts["allow_cancelled"] = True
        if rnd.random() < 0.3:
            opts["default_value"] = rnd.choice(["true", "false", "cancelled"] if opts.get("allow_cancelled") else ["true", "false"])
    elif kind is Kind.DATE:
        if rnd.random() < 0.25:
            opts["min_value"] = "2020-01-01"
        if rnd.random() < 0.25:
            opts["max_value"] = "2030-12-31"
        if rnd.random() < 0.25:
            opts["default_value"] = "2026-05-01"
    elif kind is Kind.DATETIME:
        if rnd.random() < 0.25:
            opts["min_value"] = "2020-01-01T00:00:00Z"
        if rnd.random() < 0.25:
            opts["max_value"] = "2030-12-31T23:59:59Z"
        if rnd.random() < 0.25:
            opts["default_value"] = "2026-05-01T12:30:00Z"
    elif kind is Kind.ENUM:
        ev = rnd.choice(ENUM_POOLS)
        opts["enum_values"] = ev
        if rnd.random() < 0.3:
            opts["default_value"] = rnd.choice(ev)
    elif kind is Kind.URL:
        if rnd.random() < 0.25:
            opts["default_value"] = "https://example.com/def"
    elif kind is Kind.SPREADSHEET:
        if rnd.random() < 0.2:
            opts["default_value"] = Sheet.empty().dumps()
    return opts


def build_rich_db(rnd: random.Random) -> Store:
    """Build a rich random database covering all JSON full-fidelity features."""
    s = Store.memory(undo_depth=10_000)
    if rnd.random() < 0.03:
        # Empty DB (possibly with a saved search or voice readout)
        if rnd.random() < 0.5:
            sid = ops.save_search(s, "EmptySearch", "#todo")
            if rnd.random() < 0.5:
                ops.set_search_pinned(s, sid, True)
            if rnd.random() < 0.5:
                ops.set_search_view_mode(s, sid, "tree")
        return s

    # 1. Custom types (1..6, multi-level hierarchy)
    n_types = rnd.randint(1, 6)
    type_names = rnd.sample(TYPE_NAMES, n_types)
    type_ids: list[int] = []
    field_seq = 0
    for tname in type_names:
        parent_id = rnd.choice([1] + type_ids) if type_ids and rnd.random() < 0.65 else 1
        tid = ops.create_type(
            s, tname, parent_id=parent_id,
            icon=rnd.choice(ICONS), color=rnd.choice(COLORS),
        )
        type_ids.append(tid)
        if rnd.random() < 0.5:
            ops.set_type_default_tags(s, tid, rnd.sample(TAGS, rnd.randint(1, 3)))
        # Add 0..4 own fields covering all 13 kinds
        for _ in range(rnd.randint(0, 4)):
            field_seq += 1
            kind = rnd.choice(ALL_KINDS)
            fname = f"f{field_seq}_{kind.value[:3]}"
            opts = random_field_opts(rnd, kind)
            ops.add_field_def(s, "type", tid, fname, kind, **opts)

    # Wire child_type references (including forward refs & self refs)
    for tid in type_ids:
        if rnd.random() < 0.45:
            ops.set_type_child_type(s, tid, rnd.choice(type_ids))

    # Add subtype overrides (tightening AND relaxing/clearing!)
    for tid in type_ids:
        chain = T.type_chain(s, tid)
        if len(chain) <= 2:  # only Node -> tid, no custom ancestor
            continue
        anc_defs = [
            d for t in chain[1:-1]
            for d in T.own_field_defs(s, "type", t.id)
            if d.overrides_def_id is None
        ]
        for base in anc_defs:
            if rnd.random() < 0.5:
                ov: dict[str, Any] = {}
                # Flip required (including True -> False!)
                if rnd.random() < 0.5:
                    ov["required"] = not base.required
                # Flip allow_cancelled (including True -> False!)
                if base.kind is Kind.CHECKBOX and rnd.random() < 0.6:
                    next_ac = not base.allow_cancelled
                    ov["allow_cancelled"] = next_ac
                    if not next_ac and base.default_value == "cancelled":
                        ov["default_value"] = "false"
                # Set or clear min/max/default/rollup/regex
                if base.kind in (Kind.INTEGER, Kind.FLOAT, Kind.CURRENCY) and rnd.random() < 0.5:
                    ov["min_value"] = None if base.min_value is not None and rnd.random() < 0.6 else "-10"
                if base.kind in (Kind.INTEGER, Kind.FLOAT, Kind.CURRENCY) and rnd.random() < 0.5:
                    ov["rollup"] = rnd.choice([None, "none", "sum", "count", "avg", "min", "max"])
                if base.kind is Kind.STRING and rnd.random() < 0.4:
                    ov["regex"] = None if base.regex is not None else r"[A-Za-z0-9 _#/-]+"
                if base.kind is Kind.ENUM and rnd.random() < 0.4:
                    ev = rnd.choice(ENUM_POOLS)
                    ov["enum_values"] = ev
                    if base.default_value is not None and base.default_value not in ev:
                        ov["default_value"] = None
                if rnd.random() < 0.4 and base.kind is not Kind.NODE_LINK:
                    if base.default_value is not None and rnd.random() < 0.6:
                        ov["default_value"] = None
                    elif base.kind is Kind.INTEGER:
                        ov["default_value"] = "3"
                    elif base.kind is Kind.STRING and not ov.get("regex", base.regex):
                        ov["default_value"] = "ovdef"
                if ov:
                    try:
                        ops.set_field_override(s, tid, base.id, **ov)
                    except TreenodeError:
                        pass

    # 2. Nodes (1..28)
    n_nodes = rnd.randint(1, 28)
    ids: list[int] = []
    for _ in range(n_nodes):
        parent = rnd.choice(ids) if ids and rnd.random() < 0.72 else None
        tid = rnd.choice([1] + type_ids) if rnd.random() < 0.8 else None
        nid = ops.create_node(s, rname(rnd), parent, notes=rnotes(rnd), type_id=tid)
        ids.append(nid)
        if rnd.random() < 0.45:
            ops.set_expanded(s, nid, True)
        if rnd.random() < 0.45:
            ops.add_manual_tags(s, [nid], rnd.sample(TAGS, rnd.randint(1, 3)))

    # Populate type fields, occasionally clearing defaults, and add ad-hoc fields
    for nid in ids:
        eff_defs = ops.node_fields(s, nid)
        # Shuffle field population order so field_value row order != def order
        order = list(eff_defs)
        rnd.shuffle(order)
        for d in order:
            if d.default_value is not None and not d.required and rnd.random() < 0.35:
                # Explicitly clear a defaulted field!
                ops.clear_field_value(s, nid, d.id)
                continue
            if rnd.random() < 0.65:
                v = valid_value_for(rnd, d, ids)
                if v is not None:
                    try:
                        ops.set_field_value(s, nid, d.id, v)
                    except TreenodeError:
                        pass
        # Ad-hoc fields (0..2)
        for _ in range(rnd.randint(0, 2)):
            if rnd.random() < 0.45:
                field_seq += 1
                kind = rnd.choice(ALL_KINDS)
                fname = f"ah{field_seq}_{kind.value[:3]}"
                opts = random_field_opts(rnd, kind)
                try:
                    did = ops.add_field_def(s, "node", nid, fname, kind, **opts)
                    d = [x for x in ops.node_fields(s, nid) if x.id == did][0]
                    v = valid_value_for(rnd, d, ids)
                    if v is not None:
                        ops.set_field_value(s, nid, did, v)
                except TreenodeError:
                    pass

    # Post-population mutations: type changes, constraint tightening, and inactive branches
    if ids and type_ids and rnd.random() < 0.35:
        # Change type of a node (may convert/orphan fields to ad-hoc '(old)')
        try:
            ops.change_node_type(s, [rnd.choice(ids)], rnd.choice([1] + type_ids))
        except TreenodeError:
            pass
    if type_ids and rnd.random() < 0.3:
        # Tighten a field constraint AFTER nodes already hold values
        cand_defs = [
            d for tid in type_ids
            for d in T.own_field_defs(s, "type", tid)
            if d.overrides_def_id is None
        ]
        if cand_defs:
            cd = rnd.choice(cand_defs)
            try:
                if cd.kind is Kind.INTEGER and cd.max_value is None and cd.default_value is None:
                    ops.update_field_def(s, cd.id, min_value="200")
                elif cd.kind is Kind.STRING and cd.default_value is None:
                    ops.update_field_def(s, cd.id, regex=r"^[A-Z]+$")
                elif cd.kind is Kind.CHECKBOX and cd.allow_cancelled and cd.default_value != "cancelled":
                    ops.update_field_def(s, cd.id, allow_cancelled=False)
            except TreenodeError:
                pass
    if ids and rnd.random() < 0.25:
        # Create an inactive version branch so branch_id IS NOT NULL rows exist
        live_now = [i for i in ids if s.index.is_live(i)]
        if live_now:
            try:
                V.create_branch(s, rnd.choice(live_now), "alt")
            except TreenodeError:
                pass

    # Assign varied created_at / modified_at timestamps (6-digit UTC microseconds)
    for nid in ids:
        t0 = 1760000000 - rnd.randint(0, 200) * 86400 + rnd.randint(0, 86399)
        t1 = t0 + rnd.randint(0, 50000)
        us0 = rnd.randint(0, 999999)
        us1 = rnd.randint(0, 999999)
        c_ts = datetime.fromtimestamp(t0, UTC).strftime("%Y-%m-%dT%H:%M:%S") + f".{us0:06d}Z"
        m_ts = datetime.fromtimestamp(t1, UTC).strftime("%Y-%m-%dT%H:%M:%S") + f".{us1:06d}Z"
        s.conn.execute("UPDATE node SET created_at=?, modified_at=? WHERE id=?", (c_ts, m_ts, nid))
    s.conn.commit()

    # Trash 0..3 nodes (creating gaps & possibly dangling links/bookmarks)
    for nid in rnd.sample(ids, min(len(ids), rnd.randint(0, 3))):
        if s.index.is_live(nid):
            ops.trash_nodes(s, [nid])

    live = list(s.index.walk())
    # 3. Bookmarks (0..5)
    used_letters: set[str] = set()
    for _ in range(rnd.randint(0, 5)):
        target_pool = live if live and rnd.random() < 0.85 else ids
        if not target_pool:
            break
        target = rnd.choice(target_pool)
        letter = None
        if rnd.random() < 0.65:
            avail = [c for c in "abcdefghij" if c not in used_letters]
            if avail:
                letter = rnd.choice(avail)
                used_letters.add(letter)
        bname = rnd.choice([None, f"BM {rnd.randint(1, 9)}", "日本語 BM", 'q"b'])
        ops.set_bookmark(s, target, letter=letter, name=bname)

    # 4. Saved searches (0..4)
    for i in range(rnd.randint(0, 4)):
        sname = rnd.choice(["Search", "検索", "S-1", "Q/a"]) + f"_{i}"
        q = rnd.choice(["#work", "type:Task", "has:notes", 'name:"alpha" sort:-created'])
        sid = ops.save_search(s, sname, q)
        if rnd.random() < 0.5:
            ops.set_search_pinned(s, sid, True)
        if rnd.random() < 0.5:
            ops.set_search_view_mode(s, sid, "tree")

    # 5. Voice readouts (0..4)
    for i in range(rnd.randint(0, 4)):
        vname = rnd.choice(["Brief", "Inbox", "日本語", "Top-Items"]) + f"_{i}"
        q = rnd.choice(["#work", "is:root", "has:tags", "alpha"])
        mw = rnd.choice([0, 5, 10, 25])
        vid = ops.save_voice_readout(s, vname, q, mw, skip_tags=rnd.random() < 0.5)
        if rnd.random() < 0.5:
            ops.set_voice_readout_pinned(s, vid, True)

    # 6. Planner profiles, contexts & config
    profile_ids = [1]
    if rnd.random() < 0.35:
        profile_ids.append(ops.create_planner_profile(s, rnd.choice(["Activities", "Errands", "Work"])))
    elif rnd.random() < 0.2:
        ops.rename_planner_profile(s, 1, "Errands")
    for pid in profile_ids:
        for i in range(rnd.randint(0, 3)):
            cname = rnd.choice(["Town", "Desk", "Workshop", "Café"]) + f"_{i}"
            ctags = rnd.sample(["coles", "kmart", "work", "urgent", "home"], rnd.randint(1, 3))
            cost = rnd.choice([0.5, 1.0, 2.5])
            ops.save_planner_context(s, cname, ctags, cost, pinned=rnd.random() < 0.4, profile_id=pid)
        if rnd.random() < 0.6:
            ops.set_planner_config(s, {
                "scope_query": rnd.choice(["", "has:tags", "is:root"]),
                "tag_prefix": rnd.choice(["", "ctx/"]),
                "match_mode": rnd.choice(["any", "all"]),
                "inherit_tags": rnd.random() < 0.8,
                "group_inherited": rnd.random() < 0.8,
                "aliases": {"woolies": "woolworths"} if rnd.random() < 0.5 else {},
                "implies": {"coles": ["supermarket"]} if rnd.random() < 0.5 else {},
                "flexible_tags": ["errand"] if rnd.random() < 0.5 else [],
                "muted_tags": ["ikea"] if rnd.random() < 0.3 else [],
            }, profile_id=pid)

    return s


# ---- normalization & deep comparison ----------------------------------------


def assert_intact(store: Store, what: str) -> None:
    issues = [x for x in check(store) if x.kind not in ("missing_required", "broken_wikilink")]
    assert not issues, f"{what}: {issues}"
    fresh = NodeIndex(store.conn)
    assert {
        i: (e.parent_id, e.position, e.name, e.type_id, e.deleted_at)
        for i, e in fresh.entries.items()
    } == index_snapshot(store), what


def normalize_json_doc(raw_text: str) -> dict[str, Any]:
    """Normalize a treenode JSON export so sequential node refs (`0, 1, ...`)
    replace arbitrary DB node IDs across `ref`, `node_link` values, and
    `bookmarks[].node` (with out-of-export links/bookmarks preserved as None)."""
    doc = copy.deepcopy(json.loads(raw_text))
    ref_map: dict[Any, int] = {}

    def collect(nodes: list[dict[str, Any]]) -> None:
        for n in nodes:
            if "ref" in n:
                ref_map[n["ref"]] = len(ref_map)
            collect(n.get("children", []))

    collect(doc.get("nodes", []))

    def rewrite(nodes: list[dict[str, Any]]) -> None:
        for n in nodes:
            if "ref" in n:
                n["ref"] = ref_map[n["ref"]]
            new_fields = []
            for f in n.get("fields", []):
                f = dict(f)
                if f.get("kind") == "node_link":
                    raw = f.get("value")
                    mapped = ref_map.get(raw)
                    if mapped is None:
                        try:
                            mapped = ref_map.get(int(raw))
                        except (TypeError, ValueError):
                            mapped = None
                    if mapped is None:
                        # Dangling links to unexported/trashed nodes are dropped on import
                        continue
                    f["value"] = str(mapped)
                new_fields.append(f)
            n["fields"] = new_fields
            rewrite(n.get("children", []))

    rewrite(doc.get("nodes", []))
    if "bookmarks" in doc:
        for b in doc["bookmarks"]:
            b["node"] = ref_map.get(b["node"])
    return doc


def effective_type_summary(store: Store) -> list[dict[str, Any]]:
    """Summarize every custom type's hierarchy, metadata, and effective fields."""
    out = []
    stack = list(reversed(T.child_types(store, None)))
    while stack:
        t = stack.pop()
        stack.extend(reversed(T.child_types(store, t.id)))
        if t.builtin:
            continue
        eff = T.effective_type_fields(store, t.id)
        out.append({
            "name": t.name,
            "parent": T.get_type(store, t.parent_id).name if t.parent_id else None,
            "icon": t.icon,
            "color": t.color,
            "child_type": T.get_type(store, t.child_type_id).name if t.child_type_id else None,
            "default_tags": T.own_default_tags(store, t.id),
            "effective_fields": [
                {
                    "name": d.name,
                    "kind": d.kind.value,
                    **{k: getattr(d, k) for k in F.OPTION_KEYS},
                }
                for d in eff
            ],
        })
    return out


def live_node_summary(store: Store, roots: list[int] | None = None) -> list[dict[str, Any]]:
    """Summarize live nodes in walk order with ref-independent node_link indices."""
    root_ids = (
        list(store.index.roots())
        if roots is None
        else store.index.topmost([r for r in roots if store.index.is_live(r)])
    )
    walked: list[tuple[int, int]] = []
    stack = [(r, 0) for r in reversed(root_ids)]
    while stack:
        nid, depth = stack.pop()
        walked.append((nid, depth))
        stack.extend((c, depth + 1) for c in reversed(store.index.children(nid)))

    idx_of = {nid: i for i, (nid, _) in enumerate(walked)}
    out = []
    for nid, depth in walked:
        row = store.get("node", nid)
        assert row is not None
        vals = ops.node_values(store, nid)
        flds = []
        for d in ops.node_fields(store, nid):
            if d.id not in vals:
                continue
            v = vals[d.id]
            if d.kind is Kind.NODE_LINK:
                if v not in idx_of:
                    continue
                v_repr: Any = f"@{idx_of[v]}"
            else:
                v_repr = F.canonical_text(d.kind, v)
            entry: dict[str, Any] = {
                "name": d.name,
                "kind": d.kind.value,
                "adhoc": d.is_adhoc,
                "value": v_repr,
            }
            if d.is_adhoc:
                entry["opts"] = {k: getattr(d, k) for k in F.OPTION_KEYS}
            flds.append(entry)
        eff_tags = {t: sorted(srcs) for t, srcs in sorted(ops.effective_tags(store, nid).items())}
        out.append({
            "depth": depth,
            "name": row["name"],
            "notes": row["notes"],
            "type": T.get_type(store, row["type_id"]).name,
            "expanded": bool(row["expanded"]),
            "created_at": row["created_at"],
            "modified_at": row["modified_at"],
            "tags": eff_tags,
            "fields": flds,
        })
    return out


# ---- mangling ---------------------------------------------------------------


def mangle_text(rnd: random.Random, text: str) -> str:
    chars = list(text)
    for _ in range(rnd.randint(1, 8)):
        if not chars:
            break
        i = rnd.randrange(len(chars))
        op = rnd.random()
        if op < 0.35:
            del chars[i:i + rnd.randint(1, 30)]
        elif op < 0.7:
            chars.insert(i, rnd.choice(['"', "{", "}", "[", "]", ":", ",", "null", "true", "123", "\\", "\n", "\x00", "\ufeff"]))
        else:
            j = rnd.randrange(len(chars))
            chars[i], chars[j] = chars[j], chars[i]
    return "".join(chars)


def corrupt_doc(rnd: random.Random, text: str) -> str:
    doc = json.loads(text)
    choice = rnd.randrange(12)
    if choice == 0:
        doc["version"] = rnd.choice([2, 99, -1, "1", True, None])
    elif choice == 1:
        doc["format"] = rnd.choice(["other", "", None, 123])
    elif choice == 2 and doc.get("types"):
        t = rnd.choice(doc["types"])
        t[rnd.choice(["name", "parent", "icon", "color", "child_type", "default_tags", "fields", "overrides"])] = rnd.choice([None, 123, [1], {"bad": 1}, ""])
    elif choice == 3 and doc.get("types"):
        doc["types"].append(rnd.choice([None, 123, "bad", {}]))
    elif choice == 4 and doc.get("nodes"):
        n = rnd.choice(doc["nodes"])
        n[rnd.choice(["name", "notes", "type", "tags", "fields", "children", "ref", "created_at", "modified_at"])] = rnd.choice([None, 123, True, [1], {"x": 1}, "a\nb", ""])
    elif choice == 5 and doc.get("nodes"):
        doc["nodes"].append(rnd.choice([None, 42, "str", {}]))
    elif choice == 6:
        doc["bookmarks"] = rnd.choice([123, [None], [{"node": "x", "letter": 99}], [{"node": 1, "letter": "toolong"}]])
    elif choice == 7:
        doc["saved_searches"] = rnd.choice([123, [None], [{"name": "", "query": "a"}], [{"name": "ok", "query": 5}]])
    elif choice == 8:
        doc["voice_readouts"] = rnd.choice([123, [None], [{"name": "ok", "query": "a", "max_words": -1}], [{"name": "ok", "query": "a", "max_words": True}]])
    elif choice == 9 and doc.get("types"):
        # Mutate a field option to invalid type
        for t in doc["types"]:
            if t.get("fields"):
                f = rnd.choice(t["fields"])
                f[rnd.choice(["kind", "min_value", "max_value", "regex", "enum_values", "rollup", "allow_cancelled", "default_value"])] = rnd.choice([123, [1], {"a": 1}, "invalid_kind_xyz", "[unclosed"])
                break
    elif choice == 10 and doc.get("nodes"):
        # Mutate a node field entry
        for n in doc["nodes"]:
            if n.get("fields"):
                f = rnd.choice(n["fields"])
                f[rnd.choice(["name", "kind", "value"])] = rnd.choice([None, 123, [1], "bad_kind", "not_a_number"])
                break
    else:
        # Prefix with UTF-8 BOM (valid!) or trailing garbage
        return ("\ufeff" if rnd.random() < 0.5 else "}") + text
    return json.dumps(doc, ensure_ascii=False)


# ---- main parametrized fuzz test --------------------------------------------


@pytest.mark.parametrize("seed", fuzz_seeds(range(20)))
def test_fuzz_json_full_fidelity(seed: int, tmp_path) -> None:
    rnd = random.Random(seed)
    src = build_rich_db(rnd)
    assert_intact(src, f"seed={seed} build")

    # 1. Whole-DB export -> fresh import -> deep comparison + fixed-point + undo/redo
    json1 = export_text(src, "json")
    dst = Store.memory(undo_depth=100)
    import_text(dst, "json", json1)
    assert_intact(dst, f"seed={seed} fresh import")

    # Types & overrides & effective fields preserved
    assert effective_type_summary(dst) == effective_type_summary(src), f"seed={seed}: types/overrides diverged"

    # Live nodes (outline, names, notes, types, expanded, timestamps, tags, fields, values, links, sheets)
    assert live_node_summary(dst) == live_node_summary(src), f"seed={seed}: live nodes diverged"

    # Ref-normalized JSON export is a fixed point
    json2 = export_text(dst, "json")
    assert normalize_json_doc(json2) == normalize_json_doc(json1), f"seed={seed}: export not fixed-point"

    # Bookmarks, saved searches, voice readouts preserved
    src_doc = normalize_json_doc(json1)
    dst_doc = normalize_json_doc(json2)
    assert dst_doc.get("bookmarks") == src_doc.get("bookmarks"), f"seed={seed}: bookmarks diverged"
    assert dst_doc.get("saved_searches") == src_doc.get("saved_searches"), f"seed={seed}: saved_searches diverged"
    assert dst_doc.get("voice_readouts") == src_doc.get("voice_readouts"), f"seed={seed}: voice_readouts diverged"
    assert dst_doc.get("planner_profiles") == src_doc.get("planner_profiles"), f"seed={seed}: planner_profiles diverged"
    assert dst_doc.get("planner_contexts") == src_doc.get("planner_contexts"), f"seed={seed}: planner_contexts diverged"
    assert dst_doc.get("planner_config") == src_doc.get("planner_config"), f"seed={seed}: planner_config diverged"

    # File-based export_file / import_file parity (TUI & CLI disk layer)
    f_out = tmp_path / f"exp_{seed}.json"
    export_file(src, None, f_out)
    assert f_out.read_text(encoding="utf-8") == json1, f"seed={seed}: export_file mismatch"
    f_dst = Store.memory()
    import_file(f_dst, None, f_out)
    assert_intact(f_dst, f"seed={seed} import_file")
    assert normalize_json_doc(export_text(f_dst, "json")) == src_doc, f"seed={seed}: import_file diverged"

    # Undo/redo of whole-DB import (when anything was imported)
    after_import = dump(dst), index_snapshot(dst)
    if dst.undo_history():
        assert dst.undo() is not None
        assert_intact(dst, f"seed={seed} undo fresh import")
        assert dst.index.roots() == [], f"seed={seed}: undo left roots"
        assert dst.redo() is not None
        assert (dump(dst), index_snapshot(dst)) == after_import, f"seed={seed}: redo diverged"

    # 2. Subtree export (1..3 random roots + empty roots + stale/non-live roots)
    live = list(src.index.walk())
    dead = [nid for nid in src.index.entries if not src.index.is_live(nid)]
    empty_sub = export_text(src, "json", [])
    parsed_empty = json.loads(empty_sub)
    assert parsed_empty["nodes"] == [] and "saved_searches" not in parsed_empty

    if live:
        picks = rnd.sample(live, min(len(live), rnd.randint(1, 3)))
        sub1 = export_text(src, "json", picks)
        parsed_sub = json.loads(sub1)
        assert "saved_searches" not in parsed_sub, f"seed={seed}: subtree had saved_searches"
        assert "voice_readouts" not in parsed_sub, f"seed={seed}: subtree had voice_readouts"
        assert "planner_profiles" not in parsed_sub, f"seed={seed}: subtree had planner_profiles"
        assert "planner_contexts" not in parsed_sub, f"seed={seed}: subtree had planner_contexts"
        assert "planner_config" not in parsed_sub, f"seed={seed}: subtree had planner_config"

        # Mixing non-existent / trashed / inactive-branch IDs into roots must ignore them cleanly
        dirty_roots = list(picks) + [999999] + (dead[:1] if dead else [])
        assert export_text(src, "json", dirty_roots) == sub1, f"seed={seed}: dirty roots diverged"

        sub_dst = Store.memory()
        import_text(sub_dst, "json", sub1)
        assert_intact(sub_dst, f"seed={seed} subtree fresh import")
        assert live_node_summary(sub_dst) == live_node_summary(src, picks), f"seed={seed}: subtree nodes diverged"

        # Re-export of imported subtree matches normalized subtree export (ignoring global saved_searches/voice_readouts)
        sub2 = export_text(sub_dst, "json", list(sub_dst.index.roots()))
        assert normalize_json_doc(sub2) == normalize_json_doc(sub1), f"seed={seed}: subtree export not fixed-point"

        # Import subtree back into src under a random live node (reusing types) + undo
        before_src = dump(src), index_snapshot(src)
        target = rnd.choice(live)
        import_text(src, "json", sub1, target)
        assert_intact(src, f"seed={seed} subtree re-import into src")
        assert src.undo() is not None
        assert (dump(src), index_snapshot(src)) == before_src, f"seed={seed}: subtree re-import undo"

    # 3. Web HTTP `/api/export/json`, `/api/import/json`, and `/api/sync/full` (1 in 5 seeds = 1200/6000)
    if seed % 5 == 0:
        from starlette.testclient import TestClient

        app = create_app(src)
        with TestClient(app, base_url="http://testserver") as client:
            resp = client.get("/api/export/json")
            assert resp.status_code == 200, f"seed={seed}: web export status {resp.status_code}"
            assert "application/json" in resp.headers.get("content-type", "")
            assert "attachment;" in resp.headers.get("content-disposition", "")
            assert resp.text == json1, f"seed={seed}: web /api/export/json mismatch"
            if live:
                picks = rnd.sample(live, min(len(live), 2))
                qs = ",".join(str(p) for p in picks)
                resp_sub = client.get(f"/api/export/json?roots={qs}")
                assert resp_sub.status_code == 200
                assert resp_sub.text == export_text(src, "json", picks), f"seed={seed}: web subtree export mismatch"
                # Stale/non-existent/dead root IDs in query string must not 500 or leak trashed nodes
                dirty_qs = qs + ",999999" + (f",{dead[0]}" if dead else "")
                resp_dirty = client.get(f"/api/export/json?roots={dirty_qs}")
                assert resp_dirty.status_code == 200, f"seed={seed}: web dirty roots status {resp_dirty.status_code}"
                assert resp_dirty.text == resp_sub.text, f"seed={seed}: web dirty roots mismatch"

        # Web POST /api/import/json into fresh server DB -> GET /api/export/json & /api/sync/full
        web_dst = Store.memory()
        dst_app = create_app(web_dst)
        with TestClient(dst_app, base_url="http://testserver") as dclient:
            r_imp = dclient.post(
                "/api/import/json",
                json={"text": json1, "parent_id": None},
                headers={"X-Requested-With": "treenode", "Accept": "application/json"},
            )
            assert r_imp.status_code == 200 and r_imp.json().get("ok") is True, (seed, r_imp.text)
            r_exp = dclient.get("/api/export/json")
            assert r_exp.status_code == 200
            assert normalize_json_doc(r_exp.text) == src_doc, f"seed={seed}: web import->export diverged"
            r_snap = dclient.get("/api/sync/full", headers={"Accept": "application/json"})
            assert r_snap.status_code == 200 and "tables" in r_snap.json()
        assert_intact(web_dst, f"seed={seed} web POST /api/import/json")

    # 4. TUI `:export` and `:import` commands (1 in 15 seeds = 400 real Textual TUI sessions / 6000)
    if seed % 15 == 0:
        tui_whole = tmp_path / f"tui_whole_{seed}.json"
        tui_hoist = tmp_path / f"tui_hoist_{seed}.json"
        tui_sub = tmp_path / f"tui_sub_{seed}.json"
        hoist_id = rnd.choice(live) if live else None
        sel_ids = rnd.sample(live, min(len(live), rnd.randint(1, 3))) if live else []

        async def _tui_export_session(ui):
            await ui.cmd(f"export {tui_whole}")
            assert "exported to" in ui.status, (seed, ui.status)
            if hoist_id is not None:
                ui.app.tree_screen.tree.root = hoist_id
                ui.app.tree_screen.refresh_tree()
                await ui.settle()
                await ui.cmd(f"export json {tui_hoist}")
                assert "exported to" in ui.status, (seed, ui.status)
                ui.app.tree_screen.tree.root = None
                ui.app.tree_screen.refresh_tree()
                await ui.settle()
            if sel_ids:
                ui.app.selection = set(sel_ids)
                await ui.settle()
                await ui.cmd(f"export json {tui_sub} --subtree")
                assert "exported to" in ui.status, (seed, ui.status)

        run_ui(src, _tui_export_session)
        assert tui_whole.read_text(encoding="utf-8") == json1, f"seed={seed}: TUI :export whole mismatch"
        if hoist_id is not None:
            assert tui_hoist.read_text(encoding="utf-8") == export_text(src, "json", [hoist_id]), (
                f"seed={seed}: TUI :export hoist mismatch"
            )
        if sel_ids:
            assert tui_sub.read_text(encoding="utf-8") == export_text(src, "json", sel_ids), (
                f"seed={seed}: TUI :export --subtree mismatch"
            )

        # Import in a fresh TUI session + TUI undo
        tui_dst = Store.memory()

        async def _tui_import_session(ui):
            await ui.cmd(f"import {tui_whole} --top")
            assert "imported" in ui.status, (seed, ui.status)
            assert normalize_json_doc(export_text(ui.store, "json")) == src_doc
            if ui.store.undo_history():
                await ui.press("u")
                assert ui.store.index.roots() == []

        run_ui(tui_dst, _tui_import_session)
        assert_intact(tui_dst, f"seed={seed} TUI :import + undo")

    # 5. CLI `treenode export` / `treenode import` on real SQLite DB files (1 in 20 seeds = 300/6000)
    if seed % 20 == 0:
        src_db = tmp_path / f"cli_src_{seed}.db"
        dst_db = tmp_path / f"cli_dst_{seed}.db"
        cli_json = tmp_path / f"cli_out_{seed}.json"
        # Save src memory DB to disk via SQLite backup API
        disk = Store.open(src_db)
        src.conn.backup(disk.conn)
        disk.close()
        assert cli_main(["export", str(src_db), str(cli_json)]) == 0
        assert cli_json.read_text(encoding="utf-8") == json1, f"seed={seed}: CLI export mismatch"
        assert cli_main(["import", str(dst_db), str(cli_json)]) == 0
        reopened = Store.open(dst_db)
        try:
            assert_intact(reopened, f"seed={seed} CLI import")
            assert normalize_json_doc(export_text(reopened, "json")) == src_doc, f"seed={seed}: CLI round-trip diverged"
        finally:
            reopened.close()

    # 6. Mangled text & structurally corrupted JSON payloads
    for bad in (mangle_text(rnd, json1), corrupt_doc(rnd, json1), corrupt_doc(rnd, json1)):
        ms = Store.memory()
        b0 = dump(ms)
        try:
            import_text(ms, "json", bad)
        except TreenodeError:
            assert dump(ms) == b0, f"seed={seed}: failed mangled json left changes"
            continue
        assert_intact(ms, f"seed={seed} mangled json")
        if dump(ms) != b0:
            assert ms.undo() is not None
        assert dump(ms) == b0, f"seed={seed}: mangled json undo failed"
