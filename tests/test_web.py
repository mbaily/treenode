"""Web app: SPA shell, sync JSON API, editing, sessions, CSRF, escaping,
export/import/check/repair/backup, and sharing a file with the TUI."""

from decimal import Decimal
import itertools

import pytest
from starlette.testclient import TestClient

from treenode.core import ops
from treenode.core import typesys as T
from treenode.core.fields import Money
from treenode.core.store import Store
from treenode.web.app import create_app

SYNC_HDR = {"X-Requested-With": "treenode"}
_OP_SEQ = itertools.count(1)


@pytest.fixture
def db(tmp_path):
    return tmp_path / "web.db"


@pytest.fixture
def web(db):
    store = Store.open(db, session="web")
    app = create_app(store)
    yield app, store
    store.close()


def client(app) -> TestClient:
    return TestClient(app, base_url="http://testserver")


def push(c: TestClient, op_type: str, payload: dict, *, client_id: str = "c1", ts: str | None = None, **headers):
    n = next(_OP_SEQ)
    stamp = ts or f"2030-01-01T00:00:{n // 1000:02d}.{n % 1000:06d}Z"
    return c.post(
        "/api/sync/push",
        json={"client_id": client_id, "ops": [{"op_id": f"op-{n}", "type": op_type, "ts": stamp, "payload": payload}]},
        headers=SYNC_HDR | headers,
    )


def ok_push(c: TestClient, op_type: str, payload: dict, **kw):
    r = push(c, op_type, payload, **kw)
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["ok"] is True, body
    assert body["results"][0]["status"] == "applied", body
    return body["results"][0]


def err_push(c: TestClient, op_type: str, payload: dict, contains: str, **kw):
    r = push(c, op_type, payload, **kw)
    assert r.status_code == 200, r.text
    res = r.json()["results"][0]
    assert res["status"] == "error", res
    assert contains.lower() in (res.get("error") or "").lower(), res
    return res


def names(store, parent=None):
    store.sync()
    return [store.index.get(i).name for i in store.index.children(parent)]


def node(store, name):
    store.sync()
    hits = [i for i in store.index.walk() if store.index.get(i).name == name]
    assert len(hits) == 1, (name, hits)
    return hits[0]


# ---- pages, cookies, escaping & CSRF ----------------------------------------

def test_spa_pages_render_and_cookie(web):
    app, store = web
    c = client(app)
    r = c.get("/")
    assert r.status_code == 200
    assert "static/app/app.js" in r.text
    assert '<base href="/">' in r.text
    assert 'data-theme="black"' in r.text
    assert 'id="tn-bootstrap"' in r.text
    sid = r.cookies.get("tn_sid")
    assert sid and len(sid) == 32
    for url in ("/home", "/welcome", "/trash", "/bookmarks", "/tags", "/types", "/snapshots", "/history", "/tools"):
        resp = c.get(url)
        assert resp.status_code == 200 and "static/app/app.js" in resp.text, url
    r2 = c.get("/")
    assert "tn_sid" not in r2.headers.get("set-cookie", "")   # cookie reused
    bad = TestClient(app, cookies={"tn_sid": "<bad>"})
    assert bad.get("/").cookies.get("tn_sid") != "<bad>"


def test_inline_bootstrap_html_is_escaped(web):
    app, store = web
    ops.create_node(store, "<script>alert(1)</script> #x", notes="<img src=x onerror=alert(2)>")
    t = ops.create_type(store, "<b>T</b>", color="red;background:url(http://evil)")
    ops.change_node_type(store, store.index.roots(), t)
    c = client(app)
    nid = store.index.roots()[0]
    for url in ("/", "/home", f"/node/{nid}", "/types"):
        body = c.get(url).text
        assert "<script>alert(1)" not in body
        assert "<img src=x" not in body
        assert "<b>T</b>" not in body
        assert "\\u003cscript\\u003e" in body


def test_csrf_protection(web):
    app, store = web
    c = client(app)
    payload = {"client_id": "c1", "ops": [{"op_id": "x1", "type": "node.create", "ts": "2030-01-01T00:00:01Z", "payload": {"temp_id": -1, "name": "x", "parent_id": None}}]}
    assert c.post("/api/sync/push", json=payload).status_code == 403  # no X-Requested-With
    assert c.post("/api/sync/push", json=payload, headers=SYNC_HDR | {"Origin": "http://evil.example"}).status_code == 403
    assert c.post("/api/sync/push", json=payload, headers=SYNC_HDR | {"Referer": "http://evil.example/p"}).status_code == 403
    ok_push(c, "node.create", {"temp_id": -1, "name": "x", "parent_id": None}, Origin="http://testserver")
    assert names(store) == ["x"]


# ---- editing via Sync API ---------------------------------------------------

def test_create_rename_notes_tags(web):
    app, store = web
    c = client(app)
    top = ok_push(c, "node.create", {"temp_id": -1, "name": "Top", "parent_id": None})["id"]
    kid = ok_push(c, "node.create", {"temp_id": -2, "name": "Kid", "parent_id": top})["id"]
    ok_push(c, "node.create", {"temp_id": -3, "name": "Before", "parent_id": top, "position": 0})
    ok_push(c, "node.create", {"temp_id": -4, "name": "After", "parent_id": top, "position": 2})
    assert names(store, top) == ["Before", "Kid", "After"]

    ok_push(c, "node.rename", {"node_id": kid, "name": "Kid #renamed"})
    ok_push(c, "node.set_notes", {"node_id": kid, "notes": "line1\r\nline2 #n"})
    assert store.get("node", kid)["notes"] == "line1\nline2 #n"
    ok_push(c, "node.set_tags", {"node_id": kid, "tags": ["#A", "b"]})
    assert ops.effective_tags(store, kid) == {
        "renamed": {"parsed"}, "n": {"parsed"}, "a": {"manual"}, "b": {"manual"},
    }
    err_push(c, "node.set_tags", {"node_id": kid, "tags": ["#1"]}, "invalid tag")
    err_push(c, "node.rename", {"node_id": kid, "name": "  "}, "name cannot be empty")
    r_missing = push(c, "node.rename", {"node_id": 999, "name": "x"})
    assert r_missing.json()["results"][0]["status"] == "lww_skipped"


def test_fields_of_every_kind(web):
    app, store = web
    n = ops.create_node(store, "N")
    target = ops.create_node(store, "Target")
    ops.create_node(store, "Dup")
    ops.create_node(store, "Dup")
    c = client(app)
    vals = {
        "s": ("string", "hello #fs"),
        "t": ("text", "a\r\nb"),
        "i": ("integer", "1,234"),
        "f": ("float", "2.5"),
        "c": ("currency", "9.5 usd"),
        "d": ("date", "2026-02-03"),
        "dt": ("datetime", "2026-02-03T04:05"),
        "u": ("url", "https://example.com"),
    }
    for name, (kind, value) in vals.items():
        ok_push(c, "field_def.add", {"owner_kind": "node", "owner_id": n, "name": name, "kind": kind, "value": value})
    ok_push(c, "field_def.add", {"owner_kind": "node", "owner_id": n, "name": "e", "kind": "enum", "enum_values": ["x", "y"]})
    err_push(c, "field_def.add", {"owner_kind": "node", "owner_id": n, "name": "bad", "kind": "bogus"}, "invalid field kind")
    ok_push(c, "field_def.add", {"owner_kind": "node", "owner_id": n, "name": "b", "kind": "boolean"})
    ok_push(c, "field_def.add", {"owner_kind": "node", "owner_id": n, "name": "l", "kind": "node_link"})
    defs = {d.name: d.id for d in ops.node_fields(store, n)}
    v = lambda: {d.name: ops.node_values(store, n).get(d.id) for d in ops.node_fields(store, n)}  # noqa: E731
    got = v()
    assert got["s"] == "hello #fs" and got["t"] == "a\nb" and got["i"] == 1234 and got["f"] == 2.5
    assert got["c"] == Money(Decimal("9.5"), "USD") and str(got["d"]) == "2026-02-03"
    assert got["u"] == "https://example.com"
    assert "fs" in ops.effective_tags(store, n)

    ok_push(c, "field_value.set", {"node_id": n, "def_id": defs["e"], "value": "y"})
    err_push(c, "field_value.set", {"node_id": n, "def_id": defs["e"], "value": "z"}, "must be one of")
    ok_push(c, "field_value.set", {"node_id": n, "def_id": defs["b"], "value": True})
    assert v()["b"] is True
    ok_push(c, "field_value.set", {"node_id": n, "def_id": defs["l"], "value": "Target"})
    assert v()["l"] == target
    ok_push(c, "field_value.set", {"node_id": n, "def_id": defs["l"], "value": f"#{n}"})
    err_push(c, "field_value.set", {"node_id": n, "def_id": defs["l"], "value": "Dup"}, "2 node(s) named")
    err_push(c, "field_value.set", {"node_id": n, "def_id": defs["l"], "value": "nothing"}, "no node(s) named")
    err_push(c, "field_value.set", {"node_id": n, "def_id": defs["i"], "value": "abc"}, "not a valid integer")
    ok_push(c, "field_value.clear", {"node_id": n, "def_id": defs["f"]})
    assert v()["f"] is None
    # promote & delete ad-hoc
    ok_push(c, "field_def.promote", {"adhoc_def_id": defs["s"]})
    ok_push(c, "field_def.delete", {"def_id": defs["t"]})
    assert "t" not in v()


def test_required_type_field_and_type_change(web):
    app, store = web
    c = client(app)
    n = ops.create_node(store, "N")
    doc = ok_push(c, "type.create", {"name": "Doc", "parent_id": 1})["id"]
    did = ok_push(c, "field_def.add", {
        "owner_kind": "type", "owner_id": doc, "name": "title", "kind": "string",
        "required": True, "default_value": "Untitled",
    })["id"]
    ok_push(c, "node.change_type", {"ids": [n], "type_id": doc})
    assert ops.node_values(store, n) == {did: "Untitled"}
    err_push(c, "field_value.clear", {"node_id": n, "def_id": did}, "required")
    ok_push(c, "type.style", {"type_id": doc, "icon": "D", "color": "red", "tags": ["#paper"]})
    assert T.effective_icon(store, doc) == "D" and T.own_default_tags(store, doc) == ["paper"]
    ok_push(c, "field_def.delete", {"def_id": did})
    ok_push(c, "type.delete", {"type_id": doc, "reassign": True})
    assert store.get("node", n)["type_id"] == 1
    err_push(c, "type.delete", {"type_id": 1}, "built-in")


def test_move_clone_delete_bulk_and_trash(web):
    app, store = web
    c = client(app)
    for name in "ABCD":
        ops.create_node(store, name)
    a, b, cc, d = (node(store, x) for x in "ABCD")
    ok_push(c, "node.shift", {"ids": [cc], "delta": -1})
    assert names(store) == ["A", "C", "B", "D"]
    ok_push(c, "node.indent", {"ids": [b]})
    assert names(store, cc) == ["B"]
    ok_push(c, "node.outdent", {"ids": [b]})
    ok_push(c, "node.clone", {"ids": [a]})
    assert names(store) == ["A", "A", "C", "B", "D"]
    ok_push(c, "node.trash", {"ids": [d]})
    assert "D" not in names(store)
    ok_push(c, "node.move", {"ids": [b, cc], "parent_id": a})
    assert names(store, a) == ["C", "B"]
    ok_push(c, "node.restore", {"ids": [d]})
    assert "D" in names(store)
    ok_push(c, "node.trash", {"ids": [d]})
    ok_push(c, "node.purge", {"ids": [d]})
    assert d not in store.index
    ok_push(c, "node.trash", {"ids": [a]})
    ok_push(c, "trash.empty", {})
    assert ops.trash_items(store) == []


def test_bookmarks_and_saved_searches_including_reorder(web):
    app, store = web
    c = client(app)
    a = ops.create_node(store, "Alpha")
    b = ops.create_node(store, "Beta")
    ops.add_manual_tags(store, [a], ["urgent"])

    b1 = ok_push(c, "bookmark.add", {"node_id": a})["id"]
    b2 = ok_push(c, "bookmark.add", {"node_id": b})["id"]
    ok_push(c, "bookmark.shift", {"bookmark_id": b2, "delta": -1})
    assert [r["node_id"] for r in store.read("SELECT node_id FROM bookmark ORDER BY position, id")] == [b, a]
    ok_push(c, "bookmark.rename", {"bookmark_id": b1, "name": "Pinned Alpha"})
    ok_push(c, "bookmark.set_letter", {"bookmark_id": b1, "letter": "a"})
    assert store.get("bookmark", b1)["letter"] == "a"
    ok_push(c, "bookmark.delete", {"bookmark_id": b2})
    assert len(store.read("SELECT id FROM bookmark")) == 1

    # Saved searches: validate, save, reorder, update, delete
    err_push(c, "saved_search.save", {"name": "Bad", "query": "is:bogus"}, "unknown is:")
    s1 = ok_push(c, "saved_search.save", {"name": "Urgent", "query": "?#urgent"})["id"]
    s2 = ok_push(c, "saved_search.save", {"name": "All", "query": "name:a"})["id"]
    assert store.get("saved_search", s1)["query"] == "#urgent"
    ok_push(c, "saved_search.shift", {"search_id": s2, "delta": -1})
    assert [r["id"] for r in store.read("SELECT id FROM saved_search ORDER BY position, id")] == [s2, s1]
    ok_push(c, "saved_search.update", {"search_id": s1, "name": "All Urgent", "query": "#urgent"})
    assert store.get("saved_search", s1)["name"] == "All Urgent"
    ok_push(c, "saved_search.delete", {"search_id": s1})
    ok_push(c, "saved_search.delete", {"search_id": s2})
    assert store.read("SELECT id FROM saved_search") == []


# ---- sessions, simultaneous editing, readonly, static & tools API -----------

def test_undo_is_per_browser_and_conflict_reported(web):
    app, store = web
    alice, bob = client(app), client(app)
    ok_push(alice, "node.create", {"temp_id": -1, "name": "from alice", "parent_id": None}, client_id="alice")
    ok_push(bob, "node.create", {"temp_id": -1, "name": "from bob", "parent_id": None}, client_id="bob")
    u = ok_push(alice, "undo", {}, client_id="alice")
    assert u["label"] == "Create 'from alice'"
    assert names(store) == ["from bob"]
    assert ok_push(alice, "undo", {}, client_id="alice")["label"] is None
    assert ok_push(alice, "redo", {}, client_id="alice")["label"] == "Create 'from alice'"

    # Undo conflict when another session edits the same node
    x = node(store, "from alice")
    ok_push(alice, "node.rename", {"node_id": x, "name": "by alice"}, client_id="alice")
    ok_push(bob, "node.rename", {"node_id": x, "name": "by bob"}, client_id="bob")
    err_push(alice, "undo", {}, "another session", client_id="alice")
    assert store.index.get(x).name == "by bob"


def test_tui_and_web_share_the_file(db, web):
    app, store = web
    tui = Store.open(db)
    c = client(app)
    seq0 = c.get("/api/sync/full").json()["seq"]
    ops.create_node(tui, "typed in the TUI")
    delta = c.get(f"/api/sync/pull?since={seq0}").json()
    assert any(ch["table"] == "node" and ch["row"]["name"] == "typed in the TUI" for ch in delta["changes"])
    ok_push(c, "node.create", {"temp_id": -1, "name": "typed in the browser", "parent_id": None})
    assert tui.sync()
    assert [tui.index.get(i).name for i in tui.index.roots()] == ["typed in the TUI", "typed in the browser"]
    assert tui.undo() == "Create 'typed in the TUI'"
    assert ok_push(c, "undo", {})["label"] == "Create 'typed in the browser'"
    assert names(store) == []
    tui.close()


def test_readonly_server_and_static_assets(db):
    s = Store.open(db)
    ops.create_node(s, "A")
    s.close()
    ro = Store.open(db, readonly=True, session="web")
    app = create_app(ro)
    c = client(app)
    assert 'data-readonly="1"' in c.get("/").text
    assert c.get("/api/meta").json()["readonly"] is True
    assert push(c, "node.create", {"temp_id": -1, "name": "x", "parent_id": None}).status_code == 403
    assert push(c, "undo", {}).status_code == 403
    for name in ("app/app.js", "daisyui.min.css", "app.css"):
        r = c.get(f"/static/{name}", headers={"Accept-Encoding": "gzip"})
        assert r.status_code == 200 and r.headers.get("content-encoding") == "gzip", name
    assert c.get("/static/htmx.min.js").status_code == 404
    ro.close()


def test_export_import_check_repair_and_backup_apis(web, tmp_path):
    app, store = web
    c = client(app)
    p = ops.create_node(store, "Projects #work", notes="top note")
    ops.create_node(store, "Child A", p)

    # All 5 export formats work
    for fmt in ("json", "opml", "md", "csv", "txt"):
        r = c.get(f"/api/export/{fmt}")
        assert r.status_code == 200, fmt
        assert "Projects" in r.text and "Child A" in r.text

    # Import via API (md, opml, csv, txt)
    r_md = c.post("/api/import/md", json={"text": "- Imported MD\n  - Sub MD\n", "parent_id": p}, headers=SYNC_HDR)
    assert r_md.status_code == 200 and r_md.json()["count"] == 1
    assert "Imported MD" in names(store, p)

    # Check & repair APIs
    chk = c.get("/api/check").json()
    assert chk["ok"] is True and chk["issues"] == []
    rep = c.post("/api/repair", json={}, headers=SYNC_HDR).json()
    assert rep["ok"] is True and rep["repaired"] == 0

    # Backup API
    bak = c.post("/api/backup", json={}, headers=SYNC_HDR).json()
    assert bak["ok"] is True and ".bak-" in bak["filename"]


def test_spa_exposes_app_version(web):
    from treenode import __version__

    app, _ = web
    c = client(app)
    html = c.get("/").text
    assert f'data-version="{__version__}"' in html
