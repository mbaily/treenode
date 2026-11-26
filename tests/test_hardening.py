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

HX = {"HX-Request": "true"}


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
    # Select nid so bulk selection endpoints execute
    assert client.post(f"/select/{nid}", headers=HX).status_code == 200

    bad_posts = [
        ("/node/new", {"name": "X", "ref": "not-an-int", "where": "child"}),
        ("/node/new", {"name": "X", "type_id": "not-an-int"}),
        (f"/node/{nid}/type", {"type_id": "not-an-int"}),
        (f"/node/{nid}/field-add", {"name": "F", "kind": "bogus"}),
        ("/nodes/type", {"type_id": "not-an-int"}),
        ("/nodes/move", {"target": "not-an-int"}),
        ("/types", {"name": "Sub", "parent_id": "not-an-int"}),
        (f"/types/{tid}/child-type", {"child_type_id": "not-an-int"}),
    ]
    for url, data in bad_posts:
        r = client.post(url, data=data, headers=HX)
        assert r.status_code == 200, f"{url} returned {r.status_code}"
        assert "alert-error" in r.text, f"{url} did not return error toast: {r.text}"

    # Duplicate form parameters should never raise AttributeError / 500
    r = client.post(f"/node/{nid}/rename", content="name=First&name=Second",
                    headers=HX | {"Content-Type": "application/x-www-form-urlencoded"})
    assert r.status_code == 200
    assert s.index.get(nid).name == "Second"

    # Cloning a trashed node returns clean error toast (not 500)
    ops.trash_nodes(s, [nid])
    r = client.post(f"/node/{nid}/clone", headers=HX)
    assert r.status_code == 200
    assert "alert-error" in r.text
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
    r = client.get(f"/node/{nid}", headers=HX)
    assert r.status_code == 200
    assert 'href="javascript:' not in r.text
    assert 'href="https://example.com/page"' in r.text
    assert 'href="https://example.com"' in r.text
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
