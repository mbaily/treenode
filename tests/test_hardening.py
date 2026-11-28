"""Regression tests for bug-hardening pass: validation, XSS/URL safety, IO, config, and Web/Server."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from starlette.testclient import TestClient

from treenode.config import load_config
from treenode.core import fields as F
from treenode.core import nodedoc, ops
from treenode.core.fields import Kind
from treenode.core.check import check as db_check
from treenode.core.store import Store
from treenode.errors import NotFoundError, ValidationError
from treenode.io import csv_io, json_io, markdown
from treenode.web.app import create_app, safe_url
from treenode.web.server import Registry, Server

SYNC_HDR = {"X-Requested-With": "treenode"}


# ---------------------------------------------------------------------------
# Fields & Ops validation
# ---------------------------------------------------------------------------

def test_non_finite_and_inverted_field_bounds_rejected():
    s = Store.open(":memory:")
    nid = ops.create_node(s, "Item")
    for bad in ("NaN", "Infinity", "-Infinity", "inf"):
        with pytest.raises(ValidationError):
            ops.add_field_def(s, "node", nid, "Score", Kind.FLOAT, min_value=bad)
        with pytest.raises(ValidationError):
            ops.add_field_def(s, "node", nid, "Score", Kind.FLOAT, max_value=bad)
    with pytest.raises(ValidationError, match="min_value cannot exceed max_value"):
        ops.add_field_def(s, "node", nid, "Count", Kind.INTEGER, min_value="10", max_value="5")
    with pytest.raises(ValidationError, match="min_value cannot exceed max_value"):
        ops.add_field_def(s, "node", nid, "When", Kind.DATE, min_value="2026-12-01", max_value="2026-01-01")
    with pytest.raises(ValidationError, match="min_value cannot exceed max_value"):
        ops.add_field_def(s, "node", nid, "Code", Kind.STRING, min_value="10", max_value="3")
    # Valid equal bounds are allowed
    did = ops.add_field_def(s, "node", nid, "Exact", Kind.INTEGER, min_value="5", max_value="5")
    ops.set_field_value(s, nid, did, "5")
    assert db_check(s) == []
    s.close()


def test_invalid_field_kind_raises_validation_error():
    s = Store.open(":memory:")
    nid = ops.create_node(s, "Item")
    with pytest.raises(ValidationError, match="invalid field kind"):
        ops.add_field_def(s, "node", nid, "Bad", "not_a_real_kind")
    did = ops.add_field_def(s, "node", nid, "Good", Kind.STRING)
    with pytest.raises(ValidationError, match="invalid field kind"):
        ops.update_field_def(s, did, kind="not_a_real_kind")
    s.close()


# ---------------------------------------------------------------------------
# NodeDoc edge cases
# ---------------------------------------------------------------------------

def test_nodedoc_missing_node_and_invalid_tag():
    s = Store.open(":memory:")
    nid = ops.create_node(s, "Doc")
    doc = nodedoc.parse("Name: Doc\nTags: #ok\n\n@@@ notes\nhi\n")
    ops.trash_nodes(s, [nid])
    ops.purge_nodes(s, [nid])
    with pytest.raises(NotFoundError):
        nodedoc.render(s, nid)
    with pytest.raises(NotFoundError):
        nodedoc.apply(s, nid, doc)

    nid2 = ops.create_node(s, "Doc2")
    bad_doc = nodedoc.parse("Name: Doc2\nTags: #12345\n")
    with pytest.raises(ValidationError):
        nodedoc.apply(s, nid2, bad_doc)
    s.close()


# ---------------------------------------------------------------------------
# Config validation
# ---------------------------------------------------------------------------

def test_config_rejects_bad_editor_negative_ints_and_bad_row_fields(tmp_path: Path):
    cfg_file = tmp_path / "config.json"
    cfg_file.write_text(json.dumps({
        "editor": 123,
        "undo_depth": -10,
        "backup": {"enabled": True, "keep": -3},
        "tree": {"show_tags": True, "row_fields": ["ok", 42], "indent": -2},
    }))
    cfg = load_config(cfg_file, create=False)
    assert cfg["editor"] is None
    assert cfg["undo_depth"] == 1000
    assert cfg["backup"]["keep"] == 5
    assert cfg["tree"]["indent"] == 2
    assert cfg["tree"]["row_fields"] == []
    assert len(cfg.warnings) == 5


# ---------------------------------------------------------------------------
# IO importers
# ---------------------------------------------------------------------------

def test_csv_import_multiline_adhoc_bad_nodelink_and_padded_type():
    s = Store.open(":memory:")
    tid = ops.create_type(s, "Task")
    ops.add_field_def(s, "type", tid, "Related", Kind.NODE_LINK)

    # Multi-line unknown extra column becomes Kind.TEXT; padded type name resolves cleanly
    csv_ok = 'name,type,Extra\n"Alpha"," Task ","line 1\nline 2"\n'
    with s.action("Import ok") as tx:
        roots = csv_io.import_(tx, csv_ok, None)
    assert len(roots) == 1
    defs = {d.name: d for d in ops.node_fields(s, roots[0])}
    assert defs["Extra"].kind is Kind.TEXT
    assert ops.node_values(s, roots[0])[defs["Extra"].id] == "line 1\nline 2"

    # Nonexistent node link target raises ValidationError
    csv_bad_link = 'name,type,Related\n"Beta","Task","#999999"\n'
    with pytest.raises(ValidationError, match="no node #999999"):
        with s.action("Import bad link") as tx:
            csv_io.import_(tx, csv_bad_link, None)
    assert db_check(s) == []
    s.close()


def test_markdown_import_skips_empty_atx_heading():
    s = Store.open(":memory:")
    md = "# Real Heading\n## #\n- Child item\n"
    with s.action("Import md") as tx:
        roots = markdown.import_(tx, md, None)
    assert len(roots) == 1
    assert s.index.get(roots[0]).name == "Real Heading"
    assert db_check(s) == []
    s.close()


def test_json_import_invalid_kind_and_bad_link_ref():
    s = Store.open(":memory:")
    bad_kind = json.dumps({
        "format": "treenode", "version": 1, "types": [],
        "nodes": [{"ref": 1, "name": "A", "fields": [{"name": "x", "kind": "bogus", "value": "1"}]}],
    })
    with pytest.raises(ValidationError, match="invalid field kind"):
        with s.action("Import bad kind") as tx:
            json_io.import_(tx, bad_kind, None)

    bad_link = json.dumps({
        "format": "treenode", "version": 1, "types": [],
        "nodes": [{"ref": 1, "name": "A", "fields": [
            {"name": "Ref", "kind": "node_link", "value": "not-an-int", "adhoc": True}
        ]}],
    })
    with s.action("Import bad link") as tx:
        roots = json_io.import_(tx, bad_link, None)
    assert len(roots) == 1
    assert db_check(s) == []
    s.close()


# ---------------------------------------------------------------------------
# Web hardening: malformed form inputs, duplicate keys, XSS/URL safety
# ---------------------------------------------------------------------------

def test_web_malformed_form_inputs_return_clean_error_not_500():
    s = Store.open(":memory:")
    nid = ops.create_node(s, "Root")
    tid = ops.create_type(s, "Task")
    client = TestClient(create_app(s), raise_server_exceptions=False)

    bad_ops = [
        ("node.create", {"name": "X", "parent_id": "not-an-int"}),
        ("node.create", {"name": "X", "type_id": "not-an-int"}),
        ("node.change_type", {"ids": [nid], "type_id": "not-an-int"}),
        ("field_def.add", {"owner_kind": "node", "owner_id": nid, "name": "F", "kind": "bogus"}),
        ("node.move", {"ids": [nid], "parent_id": "not-an-int"}),
        ("type.create", {"name": "Sub", "parent_id": "not-an-int"}),
        ("type.child_type", {"type_id": tid, "child_type_id": "not-an-int"}),
    ]
    for idx, (op_type, payload) in enumerate(bad_ops):
        r = client.post(
            "/api/sync/push",
            json={"client_id": "bad", "ops": [{"op_id": f"b{idx}", "type": op_type, "ts": "2030-01-01T00:00:01Z", "payload": payload}]},
            headers=SYNC_HDR,
        )
        assert r.status_code == 200, f"{op_type} returned {r.status_code}: {r.text}"
        assert r.json()["results"][0]["status"] == "error", f"{op_type} did not return error: {r.json()}"

    # Malformed JSON body returns clean 400 (not 500)
    r = client.post("/api/sync/push", content="{bad", headers=SYNC_HDR | {"Content-Type": "application/json"})
    assert r.status_code == 400

    # Cloning a trashed node returns clean lww_skipped (not 500)
    ops.trash_nodes(s, [nid])
    r = client.post(
        "/api/sync/push",
        json={"client_id": "bad", "ops": [{"op_id": "cl1", "type": "node.clone", "ts": "2030-01-01T00:00:02Z", "payload": {"ids": [nid]}}]},
        headers=SYNC_HDR,
    )
    assert r.status_code == 200
    assert r.json()["results"][0]["status"] == "lww_skipped"
    s.close()


def test_web_url_field_and_markdown_block_unsafe_schemes():
    assert safe_url("https://example.com") == "https://example.com"
    assert safe_url("http://example.com") == "http://example.com"
    assert safe_url("mailto:a@b.com") == "mailto:a@b.com"
    assert safe_url("javascript:alert(1)") is None
    assert safe_url("JavaScript:alert(1)") is None
    assert safe_url("data:text/html,<script>alert(1)</script>") is None
    assert safe_url("vbscript:msgbox(1)") is None

    s = Store.open(":memory:")
    nid = ops.create_node(s, "Links", notes="[bad](javascript:alert(1)) [ok](https://example.com)")
    d_bad = ops.add_field_def(s, "node", nid, "Evil", Kind.URL)
    d_good = ops.add_field_def(s, "node", nid, "Good", Kind.URL)
    ops.set_field_value(s, nid, d_bad, "javascript:alert(1)")
    ops.set_field_value(s, nid, d_good, "https://example.com/page")

    client = TestClient(create_app(s))
    r = client.get(f"/node/{nid}")
    assert r.status_code == 200
    assert 'href="javascript:' not in r.text
    s.close()


# ---------------------------------------------------------------------------
# Multi-DB server hardening
# ---------------------------------------------------------------------------

def test_server_corrupt_mounts_sync_and_exact_root_path(tmp_path: Path):
    # Corrupt mounts.json does not crash Registry.restore()
    mf = tmp_path / "mounts.json"
    mf.write_text('{"mounts": 123}')
    reg = Registry(mf)
    probs = reg.restore()
    assert len(probs) == 1
    assert reg.mounts == {}

    mf.write_text('[]')
    probs2 = reg.restore()
    assert len(probs2) == 1

    # MountEntry.describe syncs external changes; Server handles exact root_path
    dbp = tmp_path / "live.db"
    s_ext = Store.open(dbp)
    ops.create_node(s_ext, "One")

    reg2 = Registry(tmp_path / "mounts2.json")
    entry = reg2.add(dbp, "live")
    assert entry.describe("")["nodes"] == 1
    ops.create_node(s_ext, "Two")
    assert entry.describe("")["nodes"] == 2

    srv = Server(reg2, root_path="/treenode_web")
    client = TestClient(srv, root_path="/treenode_web")
    r = client.get("/treenode_web")
    assert r.status_code == 200
    assert "live" in r.text

    reg2.close_all()
    s_ext.close()


# ---------------------------------------------------------------------------
# TUI do_open_url scheme check
# ---------------------------------------------------------------------------

def test_tui_open_url_blocks_dangerous_schemes():
    from treenode.ui.screens.details import DetailsScreen, Row
    from rich.text import Text

    s = Store.open(":memory:")
    nid = ops.create_node(s, "Site")
    did = ops.add_field_def(s, "node", nid, "Link", Kind.URL)
    fdef = ops.get_field_def(s, did)

    scr = DetailsScreen(nid)
    scr.rows = [Row("field", Text("Link"), field=fdef, value="javascript:alert(1)")]

    class _DummyLst:
        cursor = 0

    opened: list[str] = []

    class _DummyApp:
        def open_url(self, u: str) -> None:
            opened.append(u)

    scr.__dict__["lst"] = _DummyLst()
    # Patch properties on a tiny subclass to exercise do_open_url directly without full Textual pilot
    class _TestableDetails(DetailsScreen):
        @property
        def row(self):
            return self._test_row

        @property
        def tapp(self):
            return _DummyApp()

        def flash(self, message: str, error: bool = False) -> None:
            pass

    tscr = _TestableDetails(nid)
    tscr._test_row = Row("field", Text("Link"), field=fdef, value="javascript:alert(1)")
    with pytest.raises(ValidationError, match="unsupported URL scheme"):
        tscr.do_open_url()
    assert opened == []

    tscr._test_row = Row("field", Text("Link"), field=fdef, value="file:///etc/passwd")
    with pytest.raises(ValidationError, match="unsupported URL scheme"):
        tscr.do_open_url()
    assert opened == []

    tscr._test_row = Row("field", Text("Link"), field=fdef, value="https://example.com")
    tscr.do_open_url()
    assert opened == ["https://example.com"]
    s.close()


# ---------------------------------------------------------------------------
# Pass #3 hardening: query, rollups, check/repair, markdown links, editor
# ---------------------------------------------------------------------------

def test_query_negated_is_trashed():
    from treenode.core.query import run_query

    s = Store.open(":memory:")
    a = ops.create_node(s, "Alive")
    b = ops.create_node(s, "Deleted")
    ops.trash_nodes(s, [b])

    assert run_query(s, "is:trashed") == [b]
    assert run_query(s, "-is:trashed") == [a]
    s.close()


def test_rollup_ignores_non_numeric_siblings_and_formats_mixed_currencies():
    from treenode.core.rollup import rollups

    s = Store.open(":memory:")
    root = ops.create_node(s, "Project")
    c1 = ops.create_node(s, "Sub1", root)
    c2 = ops.create_node(s, "Sub2", root)
    c3 = ops.create_node(s, "Sub3", root)
    d_num = ops.add_field_def(s, "node", c1, "Cost", Kind.INTEGER, rollup="sum")
    d_cur = ops.add_field_def(s, "node", c2, "Cost", Kind.CURRENCY, rollup="sum")
    d_str = ops.add_field_def(s, "node", c3, "Cost", Kind.STRING)
    ops.set_field_value(s, c1, d_num, "10")
    ops.set_field_value(s, c2, d_cur, "20 AUD")
    ops.set_field_value(s, c3, d_str, "free")

    ru = rollups(s, root)
    assert len(ru) == 1
    assert ru[0].count == 2  # only numeric values counted, not the string field
    assert "  " not in ru[0].format()
    assert ru[0].format() == "10 + 20 AUD"

    # When only string values exist for a rolled-up numeric name, count is 0
    ops.clear_field_value(s, c1, d_num)
    ops.clear_field_value(s, c2, d_cur)
    ru2 = rollups(s, root)
    assert ru2[0].count == 0
    assert ru2[0].value is None
    s.close()


def test_check_and_repair_handle_orphan_field_values_and_corrupt_node_links():
    from treenode.core.check import check, repair

    s = Store.open(":memory:")
    nid = ops.create_node(s, "Host")
    did = ops.add_field_def(s, "node", nid, "Ref", Kind.NODE_LINK)
    # Inject corrupt non-integer node_link and orphan field_value (bypassing FK temporarily)
    s.conn.execute("PRAGMA foreign_keys = OFF")
    s.conn.execute(
        "INSERT INTO field_value (node_id, field_def_id, value_text) VALUES (?, ?, ?)",
        (nid, did, "not-an-id"),
    )
    s.conn.execute(
        "INSERT INTO field_value (node_id, field_def_id, value_text) VALUES (?, ?, ?)",
        (99999, did, "1"),
    )
    s.conn.execute("PRAGMA foreign_keys = ON")

    issues = check(s)
    kinds = {i.kind for i in issues}
    assert "broken_link" in kinds
    assert "field_value_stray" in kinds

    repair(s)
    assert check(s) == []
    s.close()


def test_markdown_open_link_blocks_unsafe_schemes():
    from treenode.ui.screens.markdown import MarkdownScreen

    opened: list[str] = []
    flashed: list[tuple[str, bool]] = []

    class _DummyApp:
        def open_url(self, u: str) -> None:
            opened.append(u)

    class _TestableMd(MarkdownScreen):
        @property
        def tapp(self):
            return _DummyApp()

        def flash(self, message: str, error: bool = False) -> None:
            flashed.append((message, error))

    scr = _TestableMd(1)
    scr.open_markdown_link("file:///etc/passwd")
    scr.open_markdown_link("javascript://alert(1)")
    assert opened == []
    assert all(err for _, err in flashed)

    scr.open_markdown_link("https://example.com")
    scr.open_markdown_link("mailto:test@example.com")
    assert opened == ["https://example.com", "mailto:test@example.com"]


def test_app_edit_text_bad_editor_command_raises_validation_error():
    import asyncio
    from treenode.config import Config, DEFAULTS
    from treenode.ui.app import TreenodeApp

    s = Store.open(":memory:")
    cfg = Config(DEFAULTS | {"editor": "vim 'unclosed quote"})
    app = TreenodeApp(s, cfg)
    with pytest.raises(ValidationError, match="could not run editor"):
        asyncio.run(app.edit_text("hello"))
    s.close()


def test_help_screen_search_on_empty_list_does_not_divide_by_zero():
    from treenode.ui.screens.lists import HelpScreen

    class _EmptyLst:
        cursor = 0
        def row_count(self) -> int:
            return 0

    class _TestableHelp(HelpScreen):
        @property
        def lst(self):
            return _EmptyLst()

    scr = _TestableHelp(None)
    scr._show_match("anything", 0)  # must not raise ZeroDivisionError


# ---------------------------------------------------------------------------
# Pass #4 hardening: Web async session lock, XSS escaping, readonly, WAL concurrency
# ---------------------------------------------------------------------------

def test_web_concurrent_sessions_isolate_undo_attribution():
    """Two concurrent POSTs from different browser sessions must never interleave
    `store.session` across `await ctx.form()` and misattribute undo history."""
    import asyncio
    from urllib.parse import urlencode

    s = Store.open(":memory:", session="web")
    a = ops.create_node(s, "NodeA")
    b = ops.create_node(s, "NodeB")
    s.clear_undo()
    app = create_app(s)

    async def send_post(sid: str, op_id: str, node_id: int, new_name: str, delay: float) -> int:
        import json as _json
        body = _json.dumps({
            "client_id": sid,
            "ops": [{"op_id": op_id, "type": "node.rename", "ts": "2030-01-01T00:00:01Z",
                     "payload": {"node_id": node_id, "name": new_name}}],
        }).encode()
        sent = False

        async def receive():
            nonlocal sent
            if not sent:
                sent = True
                if delay:
                    await asyncio.sleep(delay)
                return {"type": "http.request", "body": body, "more_body": False}
            return {"type": "http.disconnect"}

        status_holder: list[int] = []

        async def send(msg):
            if msg["type"] == "http.response.start":
                status_holder.append(msg["status"])

        scope = {
            "type": "http",
            "asgi": {"version": "3.0"},
            "http_version": "1.1",
            "method": "POST",
            "scheme": "http",
            "path": "/api/sync/push",
            "raw_path": b"/api/sync/push",
            "query_string": b"",
            "headers": [
                (b"host", b"testserver"),
                (b"x-requested-with", b"treenode"),
                (b"content-type", b"application/json"),
                (b"cookie", f"tn_sid={sid}".encode()),
            ],
            "client": ("127.0.0.1", 12345),
            "server": ("testserver", 80),
        }
        await app(scope, receive, send)
        return status_holder[0]

    async def run_both():
        return await asyncio.gather(
            send_post("aaaa1111", "opA", a, "NodeA_renamed", 0.02),
            send_post("bbbb2222", "opB", b, "NodeB_renamed", 0.0),
        )

    statuses = asyncio.run(run_both())
    assert statuses == [200, 200]
    assert s.session == "web"
    with s.as_session("web:aaaa1111"):
        assert len(s.undo_history()) == 1
    with s.as_session("web:bbbb2222"):
        assert len(s.undo_history()) == 1
    assert s.read("SELECT id FROM undo_group WHERE session = 'web'") == []
    assert db_check(s) == []
    s.close()


def test_web_xss_escaping_and_readonly_enforcement(tmp_path: Path):
    from treenode.core import versioning as V
    from treenode.core.sheet import Sheet

    xss = "</script><img src=x onerror=alert(1)>\"'"
    s = Store.open(":memory:")
    tid = ops.create_type(s, "T_" + xss)
    fd_str = ops.add_field_def(s, "type", tid, "F_" + xss, Kind.STRING)
    fd_sh = ops.add_field_def(s, "type", tid, "S_" + xss, Kind.SPREADSHEET)
    nid = ops.create_node(s, "N_" + xss, type_id=tid, notes="Notes " + xss)
    ops.set_field_value(s, nid, fd_str, "Val_" + xss)
    ops.update_sheet(s, nid, fd_sh, Sheet.empty().set_cell(0, 0, xss))
    b_alt = V.create_branch(s, nid, "B_" + xss, switch=True)
    ops.rename_node(s, nid, "N2_" + xss)
    ns = V.create_node_snapshot(s, nid, "NS_" + xss)
    dbs = V.create_db_snapshot(s, "DBS_" + xss)

    client = TestClient(create_app(s), raise_server_exceptions=False)
    for url in (
        "/", "/home", f"/node/{nid}", f"/node/{nid}/sheet/{fd_sh}",
        "/snapshots", "/types", "/history", "/tags", "/bookmarks", "/trash", "/tools",
    ):
        r = client.get(url)
        assert r.status_code == 200
        assert "<img src=x onerror=alert(1)>" not in r.text
        assert "</script><img" not in r.text
    s.close()

    # Readonly enforcement
    dbp = tmp_path / "ro.db"
    sw = Store.open(dbp)
    rn = ops.create_node(sw, "Root")
    rf = ops.add_field_def(sw, "node", rn, "Sh", Kind.SPREADSHEET)
    rb = V.create_branch(sw, rn, "alt", switch=False)
    rns = V.create_node_snapshot(sw, rn, "s1")
    rdbs = V.create_db_snapshot(sw, "db1")
    sw.close()

    sr = Store.open(dbp, readonly=True)
    rc = TestClient(create_app(sr), raise_server_exceptions=False)
    for idx, (op_type, payload) in enumerate((
        ("node.create", {"temp_id": -1, "name": "X", "parent_id": None}),
        ("node.rename", {"node_id": rn, "name": "Y"}),
        ("branch.create", {"temp_id": -2, "node_id": rn, "name": "b2"}),
        ("branch.switch", {"node_id": rn, "branch_id": rb}),
        ("node_snapshot.restore", {"snapshot_id": rns, "mode": "inplace"}),
        ("db_snapshot.restore", {"snapshot_id": rdbs}),
        ("sheet.update", {"node_id": rn, "def_id": rf, "sheet_json": "{}"}),
        ("undo", {}),
    )):
        r = rc.post(
            "/api/sync/push",
            json={"client_id": "ro", "ops": [{"op_id": f"r{idx}", "type": op_type, "ts": "2030-01-01T00:00:01Z", "payload": payload}]},
            headers=SYNC_HDR,
        )
        assert r.status_code == 403
        assert "read-only" in r.json()["error"].lower()
    assert rc.post("/api/import/txt", json={"text": "hello"}, headers=SYNC_HDR).status_code == 403
    assert rc.post("/api/repair", json={}, headers=SYNC_HDR).status_code == 403
    sr.close()


def test_two_session_wal_concurrency_invariants(tmp_path: Path):
    import random
    from treenode.core import typesys as T
    from treenode.core import versioning as V
    from treenode.core.index import NodeIndex
    from treenode.errors import TreenodeError

    db = tmp_path / "shared.db"
    rng = random.Random(7)
    sa = Store.open(db, session="tui")
    sb = Store.open(db, session="web:1")
    c = 0
    for _ in range(100):
        s = rng.choice([sa, sb])
        if rng.random() < 0.5:
            s.sync()
        live = list(s.index.walk())
        op = "create" if len(live) < 3 else rng.choice([
            "create", "rename", "move", "trash", "restore", "branch_create",
            "branch_switch", "snap_create", "snap_restore", "undo", "redo",
        ])
        try:
            c += 1
            if op == "create":
                ops.create_node(s, f"N{c}", rng.choice([None, *live]) if live else None)
            elif op == "rename" and live:
                ops.rename_node(s, rng.choice(live), f"R{c} #t{c % 3}")
            elif op == "move" and len(live) >= 2:
                src = rng.choice(live)
                bad = {src, *s.index.descendants(src)}
                ops.move_nodes(s, [src], rng.choice([None, *[x for x in live if x not in bad]]))
            elif op == "trash" and len(live) > 2:
                ops.trash_nodes(s, [rng.choice(live)])
            elif op == "restore":
                tr = ops.trash_items(s)
                if tr:
                    ops.restore_nodes(s, [rng.choice(tr)["id"]])
            elif op == "branch_create" and live:
                V.create_branch(s, rng.choice(live), f"b{c}", switch=True)
            elif op == "branch_switch":
                brs = [b for b in s.read("SELECT id, node_id FROM node_branch WHERE is_active = 0")
                       if s.index.is_live(b["node_id"])]
                if brs:
                    b = rng.choice(brs)
                    V.switch_branch(s, b["node_id"], b["id"])
            elif op == "snap_create" and live:
                V.create_node_snapshot(s, rng.choice(live), f"sn{c}")
            elif op == "snap_restore":
                sns = [x for x in s.read("SELECT id, node_id FROM node_snapshot")
                       if s.index.is_live(x["node_id"])]
                if sns:
                    V.restore_node_snapshot(s, rng.choice(sns)["id"], mode="inplace")
            elif op == "undo":
                s.undo()
            elif op == "redo":
                s.redo()
        except TreenodeError:
            pass
        sa.sync()
        sb.sync()
        for st in (sa, sb):
            assert [i for i in db_check(st) if i.kind != "broken_wikilink"] == []
            assert list(st.index.walk()) == list(NodeIndex(st.conn).walk())
    sa.close()
    sb.close()


def test_type_node_counts_exclude_descendants_of_trashed_nodes():
    from treenode.ui.sources import TypeSource

    s = Store.open(":memory:")
    tid = ops.create_type(s, "Task")
    parent = ops.create_node(s, "Folder")
    ops.create_node(s, "TaskInFolder", parent, type_id=tid)
    ops.create_node(s, "LiveTask", type_id=tid)

    # Trash Folder -> TaskInFolder is a descendant of a trashed node (its own deleted_at is NULL)
    ops.trash_nodes(s, [parent])

    # TUI TypeSource must count only 1 live Task
    ts = TypeSource(s)
    assert "(1)" in ts.label(tid).plain

    # Sync full snapshot preserves trashed parent so client NodeIndex counts only 1 live Task
    client = TestClient(create_app(s))
    snap = client.get("/api/sync/full").json()
    live_task_nodes = [
        n for n in snap["tables"]["node"]
        if n["type_id"] == tid and n["deleted_at"] is None
        and (n["parent_id"] is None or any(p["id"] == n["parent_id"] and p["deleted_at"] is None for p in snap["tables"]["node"]))
    ]
    assert [n["name"] for n in live_task_nodes] == ["LiveTask"]
    s.close()
