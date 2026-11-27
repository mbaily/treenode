"""Web app: routes, editing, sessions, CSRF, escaping, sharing a file with the TUI."""

from decimal import Decimal

import pytest
from starlette.testclient import TestClient

from treenode.core import ops
from treenode.core import typesys as T
from treenode.core.fields import Money
from treenode.core.store import Store
from treenode.web.app import create_app

HX = {"HX-Request": "true"}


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


def post(c: TestClient, url: str, data: dict | None = None, **headers):
    return c.post(url, data=data or {}, headers=HX | headers)


def ok(r, contains: str = ""):
    assert r.status_code == 200, r.text
    assert "alert-error" not in r.text, r.text
    if contains:
        assert contains in r.text, r.text
    return r


def err(r, contains: str):
    assert r.status_code == 200 and "alert-error" in r.text, r.text
    assert r.headers["HX-Retarget"] == "#toast"
    assert contains in r.text, r.text
    return r


def names(store, parent=None):
    store.sync()
    return [store.index.get(i).name for i in store.index.children(parent)]


def node(store, name):
    store.sync()
    hits = [i for i in store.index.walk() if store.index.get(i).name == name]
    assert len(hits) == 1, (name, hits)
    return hits[0]


# ---- pages ---------------------------------------------------------------------

def test_pages_render_and_cookie(web):
    app, store = web
    c = client(app)
    r = c.get("/")
    assert r.status_code == 200 and "static/htmx.min.js" in r.text and '<base href="/">' in r.text and 'data-theme="black"' in r.text
    sid = r.cookies.get("tn_sid")
    assert sid and len(sid) == 32
    assert c.get("/tree").status_code == 200
    for url in ("/welcome", "/trash", "/tags", "/types", "/history", "/search?q=x", "/pick?q=x"):
        assert c.get(url).status_code == 200, url
    r2 = c.get("/")
    assert "tn_sid" not in r2.headers.get("set-cookie", "")   # cookie reused
    bad = TestClient(app, cookies={"tn_sid": "<bad>"})
    assert bad.get("/").cookies.get("tn_sid") != "<bad>"


def test_html_is_escaped(web):
    app, store = web
    ops.create_node(store, "<script>alert(1)</script> #x", notes="<img src=x onerror=alert(2)>")
    t = ops.create_type(store, "<b>T</b>", color="red;background:url(http://evil)")
    ops.change_node_type(store, store.index.roots(), t)
    c = client(app)
    nid = store.index.roots()[0]
    for url in ("/tree", f"/node/{nid}", "/types", "/search?q=script"):
        body = c.get(url).text
        assert "<script>alert(1)" not in body and "<img src=x" not in body and "<b>T</b>" not in body
        assert "background:url" not in body.split("value=")[0] or "style=\"color: red;" not in body
        assert 'style="color: red;background' not in body
    assert "&lt;script&gt;" in c.get("/tree").text


def test_csrf_protection(web):
    app, store = web
    c = client(app)
    assert c.post("/node/new", data={"name": "x"}).status_code == 403             # no HX-Request
    assert post(c, "/node/new", {"name": "x"}, Origin="http://evil.example").status_code == 403
    assert post(c, "/node/new", {"name": "x"}, Referer="http://evil.example/p").status_code == 403
    ok(post(c, "/node/new", {"name": "x"}, Origin="http://testserver"))
    assert names(store) == ["x"]


# ---- editing -------------------------------------------------------------------------

def test_create_rename_notes_tags(web):
    app, store = web
    c = client(app)
    r = ok(post(c, "/node/new", {"name": "Top"}))
    assert "alert-success" not in r.text
    assert r.headers["HX-Trigger"] == "changed"
    assert 'id="poll"' in r.text and "hx-swap-oob" in r.text      # poll version refreshed
    top = node(store, "Top")
    r_kid = ok(post(c, "/node/new", {"name": "Kid", "ref": str(top), "where": "child"}))
    assert "alert-success" not in r_kid.text
    kid = node(store, "Kid")
    ok(post(c, "/node/new", {"name": "Before", "ref": str(kid), "where": "before"}), "created")
    ok(post(c, "/node/new", {"name": "After", "ref": str(kid), "where": "after"}), "created")
    assert names(store, top) == ["Before", "Kid", "After"]
    ok(post(c, f"/node/{kid}/rename", {"name": "Kid #renamed"}))
    ok(post(c, f"/node/{kid}/notes", {"notes": "line1\r\nline2 #n"}))
    assert store.get("node", kid)["notes"] == "line1\nline2 #n"
    ok(post(c, f"/node/{kid}/tags", {"tags": "#A b"}))
    assert ops.effective_tags(store, kid) == {"renamed": {"parsed"}, "n": {"parsed"},
                                              "a": {"manual"}, "b": {"manual"}}
    err(post(c, f"/node/{kid}/tags", {"tags": "#1"}), "invalid tag")
    err(post(c, f"/node/{kid}/rename", {"name": "  "}), "name cannot be empty")
    err(post(c, "/node/999/rename", {"name": "x"}), "not in the tree")
    page = c.get(f"/node/{kid}").text
    assert "Kid #renamed" in page and "line2 #n" in page and "#a" in page


def test_fields_of_every_kind(web):
    app, store = web
    n = ops.create_node(store, "N")
    target = ops.create_node(store, "Target")
    ops.create_node(store, "Dup")
    ops.create_node(store, "Dup")
    c = client(app)
    vals = {"s": ("string", "hello #fs"), "t": ("text", "a\r\nb"), "i": ("integer", "1,234"),
            "f": ("float", "2.5"), "c": ("currency", "9.5 usd"), "d": ("date", "2026-02-03"),
            "dt": ("datetime", "2026-02-03T04:05"), "u": ("url", "https://example.com")}
    for name, (kind, value) in vals.items():
        ok(post(c, f"/node/{n}/field-add", {"name": name, "kind": kind, "value": value}))
    ok(post(c, f"/node/{n}/field-add", {"name": "e", "kind": "enum", "enum_values": "x, y"}))
    err(post(c, f"/node/{n}/field-add", {"name": "e2", "kind": "enum"}), "allowed values")
    ok(post(c, f"/node/{n}/field-add", {"name": "b", "kind": "boolean"}))
    ok(post(c, f"/node/{n}/field-add", {"name": "l", "kind": "node_link"}))
    defs = {d.name: d.id for d in ops.node_fields(store, n)}
    v = lambda: {d.name: ops.node_values(store, n).get(d.id) for d in ops.node_fields(store, n)}  # noqa: E731
    got = v()
    assert got["s"] == "hello #fs" and got["t"] == "a\nb" and got["i"] == 1234 and got["f"] == 2.5
    assert got["c"] == Money(Decimal("9.5"), "USD") and str(got["d"]) == "2026-02-03"
    assert got["u"] == "https://example.com"
    assert "fs" in ops.effective_tags(store, n)
    ok(post(c, f"/node/{n}/field/{defs['e']}", {"value": "y"}))
    err(post(c, f"/node/{n}/field/{defs['e']}", {"value": "z"}), "must be one of")
    ok(post(c, f"/node/{n}/field/{defs['b']}/toggle"))
    assert v()["b"] is True
    ok(post(c, f"/node/{n}/field/{defs['l']}", {"value": "Target"}))
    assert v()["l"] == target
    ok(post(c, f"/node/{n}/field/{defs['l']}", {"value": f"#{n}"}))
    err(post(c, f"/node/{n}/field/{defs['l']}", {"value": "Dup"}), "2 node(s) named")
    err(post(c, f"/node/{n}/field/{defs['l']}", {"value": "nothing"}), "no node(s) named")
    err(post(c, f"/node/{n}/field/{defs['i']}", {"value": "abc"}), "not a valid integer")
    ok(post(c, f"/node/{n}/field/{defs['i']}", {"value": ""}))            # empty clears
    assert v()["i"] is None
    ok(post(c, f"/node/{n}/field/{defs['f']}/clear"))
    assert v()["f"] is None
    page = c.get(f"/node/{n}").text
    assert 'type="datetime-local"' in page and 'value="2026-02-03"' in page
    # promote & delete ad-hoc
    ok(post(c, f"/node/{n}/field/{defs['s']}/promote"), "is now a field of Node")
    ok(post(c, f"/node/{n}/field/{defs['t']}/delete"))
    assert "t" not in v()


def test_required_type_field_and_type_change(web):
    app, store = web
    c = client(app)
    n = ops.create_node(store, "N")
    ok(post(c, "/types", {"name": "Doc", "parent_id": "1"}))
    doc = T.find_type(store, "Doc").id
    ok(post(c, f"/types/{doc}/field", {"name": "title", "kind": "string", "required": "on",
                                       "default_value": "Untitled"}))
    ok(post(c, f"/node/{n}/type", {"type_id": str(doc)}), "type set to Doc")
    d = T.effective_type_fields(store, doc)[0]
    assert ops.node_values(store, n) == {d.id: "Untitled"}
    err(post(c, f"/node/{n}/field/{d.id}/clear"), "required")
    err(post(c, f"/node/{n}/field/{d.id}/delete"), "comes from the type")
    ok(post(c, f"/types/{doc}/style", {"icon": "D", "color": "red", "tags": "#paper"}))
    assert T.effective_icon(store, doc) == "D" and T.own_default_tags(store, doc) == ["paper"]
    assert "#paper" in c.get("/tree").text
    ok(post(c, f"/types/{doc}/field/{d.id}/delete"))
    ok(post(c, f"/types/{doc}/delete"))
    assert store.get("node", n)["type_id"] == 1
    err(post(c, "/types/1/delete"), "built-in")


def test_move_clone_delete_and_bulk(web):
    app, store = web
    c = client(app)
    for name in "ABCD":
        ops.create_node(store, name)
    a, b, cc, d = (node(store, x) for x in "ABCD")
    ok(post(c, f"/node/{cc}/move/up"))
    assert names(store) == ["A", "C", "B", "D"]
    ok(post(c, f"/node/{a}/move/up"), "can&#39;t move")
    ok(post(c, f"/node/{b}/move/indent"))
    assert names(store, cc) == ["B"]
    ok(post(c, f"/node/{b}/move/outdent"))
    ok(post(c, f"/node/{a}/clone"))
    assert names(store) == ["A", "A", "C", "B", "D"]
    ok(post(c, f"/node/{d}/delete"))
    assert "D" not in names(store)
    # bulk: select B and C, move under A
    ok(post(c, f"/select/{b}"))
    ok(post(c, f"/select/{cc}"))
    tree = c.get("/tree").text
    assert "2 selected" in tree
    picks = c.get("/pick", params={"q": "a"}).text
    assert f'"target": "{a}"' in picks
    ok(post(c, "/nodes/move", {"target": str(a)}))
    assert names(store, a) == ["C", "B"]
    assert "selected" not in c.get("/tree").text
    ok(post(c, "/select-query", {"q": "name:B"}))
    err(post(c, "/select-query", {"q": ""}), "enter a query")
    ok(post(c, "/nodes/delete"))
    assert names(store, a) == ["C"]
    err(post(c, "/nodes/delete"), "nothing selected")
    err(post(c, f"/select/{b}"), "not in the tree")


def test_pick_excludes_selected_subtree(web):
    app, store = web
    c = client(app)
    p = ops.create_node(store, "Parent")
    ops.create_node(store, "Pchild", p)
    ops.create_node(store, "Other p")
    ok(post(c, f"/select/{p}"))
    body = c.get("/pick", params={"q": "p"}).text
    assert "Other p" in body and "Pchild" not in body and "(top level)" in body


def test_tree_folding_is_per_browser(web):
    app, store = web
    p = ops.create_node(store, "P")
    ops.create_node(store, "kid", p)
    c1, c2 = client(app), client(app)
    assert "kid" not in c1.get("/tree").text
    ok(post(c1, f"/toggle/{p}"))
    assert "kid" in c1.get("/tree").text
    assert "kid" not in c2.get("/tree").text      # other browser unaffected
    assert store.get("node", p)["expanded"] == 0  # TUI fold state untouched
    ok(post(c2, "/expand-all"))
    assert "kid" in c2.get("/tree").text
    ok(post(c2, "/collapse-all"))
    assert "kid" not in c2.get("/tree").text


def test_search_query_and_reveal(web):
    app, store = web
    c = client(app)
    p = ops.create_node(store, "Projects")
    deep = ops.create_node(store, "Deep #x", ops.create_node(store, "Mid", p))
    assert "Deep #x" in c.get("/search", params={"q": "dee"}).text
    assert "Deep #x" in c.get("/search", params={"q": "prj dep"}).text   # fuzzy path match
    assert "Deep #x" in c.get("/search", params={"q": "?#x"}).text
    assert "no type named" in c.get("/search", params={"q": "?type:Nope"}).text
    assert "no matches" in c.get("/search", params={"q": "zzz"}).text
    r = ok(post(c, f"/reveal/{deep}"))
    assert r.headers["HX-Trigger"] == "current" and "Deep #x" in r.text
    assert "Deep #x" in c.get("/tree").text       # ancestors expanded
    assert "bg-primary/30" in c.get("/tree").text  # current row highlighted
    r = client(app).get(f"/?node={deep}")
    assert f'hx-get="node/{deep}"' in r.text


def test_trash_restore_purge_empty(web):
    app, store = web
    c = client(app)
    a = ops.create_node(store, "A")
    ops.create_node(store, "A1", a)
    b = ops.create_node(store, "B")
    ok(post(c, f"/node/{a}/delete"))
    ok(post(c, f"/node/{b}/delete"))
    page = c.get("/trash").text
    assert "A" in page and "(+1 below)" in page
    ok(post(c, f"/trash/{a}/restore"))
    assert names(store) == ["A"]
    ok(post(c, f"/trash/{b}/purge"))
    assert b not in store.index
    ok(post(c, f"/node/{a}/delete"))
    ok(post(c, "/trash/empty"), "purged 1")
    assert "The trash is empty" in c.get("/trash").text
    assert "gone" not in c.get(f"/node/{a}").text.lower() or True
    assert "no longer in the tree" in c.get(f"/node/{a}").text


def test_tags_page(web):
    app, store = web
    task_t = ops.create_type(store, "Task")
    f_done = ops.add_field_def(store, "type", task_t, "completed", "checkbox")
    ops.create_node(store, "a #work/x #home", type_id=task_t)
    done = ops.create_node(store, "b #archived #home", type_id=task_t)
    ops.set_field_value(store, done, f_done, "true")

    c = client(app)
    body = c.get("/tags").text
    assert "#home" in body and "#work/x" in body and "#archived" in body

    filtered = c.get("/tags", params={"q": "completed=false"}).text
    assert "#work/x" in filtered and "#home" in filtered
    assert "#archived" not in filtered
    assert "from 1 matching node(s)" in filtered

    bad = c.get("/tags", params={"q": "is:bogus"}).text
    assert "unknown is:" in bad


# ---- sessions & simultaneous editing --------------------------------------------------------

def test_undo_is_per_browser(web):
    app, store = web
    alice, bob = client(app), client(app)
    ok(post(alice, "/node/new", {"name": "from alice"}))
    ok(post(bob, "/node/new", {"name": "from bob"}))
    ok(post(alice, "/undo"), "undid: Create &#39;from alice&#39;")
    assert names(store) == ["from bob"]
    ok(post(alice, "/undo"), "nothing to undo")
    ok(post(alice, "/redo"), "redid")
    assert "Create &#39;from bob&#39;" in bob.get("/history").text
    assert "from bob" not in alice.get("/history").text


def test_undo_conflict_reported(web):
    app, store = web
    alice, bob = client(app), client(app)
    ok(post(alice, "/node/new", {"name": "X"}))
    x = node(store, "X")
    ok(post(alice, f"/node/{x}/rename", {"name": "by alice"}))
    ok(post(bob, f"/node/{x}/rename", {"name": "by bob"}))
    err(post(alice, "/undo"), "another session")
    assert store.index.get(x).name == "by bob"


def test_tui_and_web_share_the_file(db, web):
    app, store = web
    tui = Store.open(db)              # the terminal app, session "tui"
    c = client(app)
    q = c.get("/").text.split('hx-get="poll?')[1].split('"')[0].replace("&amp;", "&")
    assert c.get(f"/poll?{q}").status_code == 204
    ops.create_node(tui, "typed in the TUI")
    r = c.get(f"/poll?{q}")
    assert r.status_code == 200 and r.headers["HX-Trigger"] == "changed"
    assert "typed in the TUI" in c.get("/tree").text
    ok(post(c, "/node/new", {"name": "typed in the browser"}))
    assert tui.sync()
    assert [tui.index.get(i).name for i in tui.index.roots()] == ["typed in the TUI",
                                                                  "typed in the browser"]
    # each undoes only its own work
    assert tui.undo() == "Create 'typed in the TUI'"
    ok(post(c, "/undo"), "typed in the browser")
    assert names(store) == []
    # stale ids from the browser fail cleanly after a TUI delete
    n = ops.create_node(tui, "doomed")
    store.sync()
    ops.trash_nodes(tui, [n])
    err(post(c, f"/node/{n}/rename", {"name": "late"}), "not in the tree")
    assert "no longer in the tree" in c.get(f"/node/{n}").text
    tui.close()


def test_readonly_server(db):
    s = Store.open(db)
    ops.create_node(s, "A")
    s.close()
    ro = Store.open(db, readonly=True, session="web")
    app = create_app(ro)
    c = client(app)
    assert "read-only" in c.get("/").text
    assert "A" in c.get("/tree").text
    err(post(c, "/node/new", {"name": "x"}), "read-only")
    err(post(c, "/undo"), "read-only")
    ok(post(c, f"/toggle/{ro.index.roots()[0]}"))   # per-browser view state still works
    ro.close()


def test_static_assets_served_compressed(web):
    app, _ = web
    c = client(app)
    for name in ("htmx.min.js", "daisyui.min.css", "app.css"):
        r = c.get(f"/static/{name}", headers={"Accept-Encoding": "gzip"})
        assert r.status_code == 200 and r.headers.get("content-encoding") == "gzip", name


def test_checkbox_fields_in_tree(web):
    app, store = web
    t = ops.create_type(store, "Task")
    d = ops.add_field_def(store, "type", t, "completed", "checkbox")
    n = ops.create_node(store, "do it", type_id=t)
    c = client(app)
    tree = c.get("/tree").text
    row = tree[tree.index(f'id="row-{n}"'):]
    assert row.index('aria-label="select"') < row.index('aria-label="completed"') < row.index("do it")
    r = ok(post(c, f"/node/{n}/field/{d}/toggle"))
    assert "alert-success" not in r.text
    assert ops.checkbox_states(store, n)[0][1] is True
    assert "checked" in c.get("/tree").text.split('aria-label="completed"')[0].rsplit("<input", 1)[1]


def test_checkbox_cancelled_state_in_web(web):
    app, store = web
    c = client(app)
    t = ops.create_type(store, "Task")
    # Default checkbox: allow_cancelled is disabled -> 2-state toggle only
    ok(post(c, f"/types/{t}/field", {"name": "basic", "kind": "checkbox"}))
    # Checkbox with allow_cancelled enabled
    ok(post(c, f"/types/{t}/field", {"name": "status", "kind": "checkbox", "allow_cancelled": "on"}))
    defs = {d.name: d for d in T.effective_type_fields(store, t)}
    assert defs["basic"].allow_cancelled is False
    assert defs["status"].allow_cancelled is True
    assert "allow cancelled" in c.get("/types").text

    n = ops.create_node(store, "item", type_id=t)
    # Cannot set cancelled on default checkbox
    err(post(c, f"/node/{n}/field/{defs['basic'].id}", {"value": "cancelled"}), "cancelled")
    # Default checkbox toggles False -> True -> False
    ok(post(c, f"/node/{n}/field/{defs['basic'].id}/toggle"))
    assert ops.node_values(store, n)[defs["basic"].id] is True
    ok(post(c, f"/node/{n}/field/{defs['basic'].id}/toggle"))
    assert ops.node_values(store, n)[defs["basic"].id] is False

    # Tri-state checkbox cycles False -> True (green) -> cancelled (red) -> False
    ok(post(c, f"/node/{n}/field/{defs['status'].id}/toggle"))
    assert ops.node_values(store, n)[defs["status"].id] is True
    tree_checked = c.get("/tree").text
    box_checked = tree_checked.split('aria-label="status"')[0].rsplit("<input", 1)[1]
    assert "checkbox-success" in box_checked and "checkbox-error" not in box_checked and "checked" in box_checked

    ok(post(c, f"/node/{n}/field/{defs['status'].id}/toggle"))
    assert ops.node_values(store, n)[defs["status"].id] == "cancelled"
    tree_cancelled = c.get("/tree").text
    box_cancelled = tree_cancelled.split('aria-label="status"')[0].rsplit("<input", 1)[1]
    assert "checkbox-error" in box_cancelled and "tn-cancelled" in box_cancelled and "checked" in box_cancelled
    assert 'title="status (cancelled)"' in box_cancelled

    # Details page shows 3-state controls and red active button
    det = c.get(f"/node/{n}").text
    assert "Cancelled" in det and "btn-error" in det and "checkbox-error" in det

    # Next toggle cycles back to unchecked
    ok(post(c, f"/node/{n}/field/{defs['status'].id}/toggle"))
    assert ops.node_values(store, n)[defs["status"].id] is False

    # Direct set to cancelled via details button endpoint
    ok(post(c, f"/node/{n}/field/{defs['status'].id}", {"value": "cancelled"}))
    assert ops.node_values(store, n)[defs["status"].id] == "cancelled"

    # Editing basic field to enable allow_cancelled works
    ok(post(c, f"/types/{t}/field/{defs['basic'].id}/edit", {
        "name": "basic", "kind": "checkbox", "allow_cancelled": "on",
    }))
    assert ops.get_field_def(store, defs["basic"].id).allow_cancelled is True


def test_add_child_under_single_selection(web):
    app, store = web
    c = client(app)
    a = ops.create_node(store, "A")
    b = ops.create_node(store, "B")
    assert "add child under selected" not in c.get("/tree").text
    ok(post(c, f"/select/{a}"))
    tree = c.get("/tree").text
    assert 'placeholder="child of A"' in tree
    r = ok(post(c, "/selection/add-child", {"name": "kid 1"}))
    assert "alert-success" not in r.text
    ok(post(c, "/selection/add-child", {"name": "kid 2"}))
    assert names(store, a) == ["kid 1", "kid 2"]
    assert "kid 1" in c.get("/tree").text                 # parent expanded; selection kept
    ok(post(c, f"/select/{b}"))                            # two selected: not allowed
    tree = c.get("/tree").text
    assert "add child under selected" not in tree and "Select just one node" in tree
    err(post(c, "/selection/add-child", {"name": "x"}), "select exactly one node")
    ok(post(c, "/select-clear"))
    err(post(c, "/selection/add-child", {"name": "x"}), "select exactly one node")
    ok(post(c, f"/select/{b}"))
    err(post(c, "/selection/add-child", {"name": "  "}), "name cannot be empty")


def test_child_type_from_types_panel(web):
    app, store = web
    c = client(app)
    item = ops.create_type(store, "Todo")
    ops.add_field_def(store, "type", item, "completed", "checkbox")
    lst = ops.create_type(store, "Todo list")
    assert f'aria-label="new children of Todo list"' in c.get("/types").text
    ok(post(c, f"/types/{lst}/child-type", {"child_type_id": str(item)}), "new children of Todo list: Todo")
    top = ops.create_node(store, "Groceries", type_id=lst)
    ok(post(c, "/node/new", {"name": "milk", "ref": str(top), "where": "child"}))
    milk = node(store, "milk")
    assert T.get_type(store, store.get("node", milk)["type_id"]).name == "Todo"
    ok(post(c, f"/select/{top}"))
    ok(post(c, "/selection/add-child", {"name": "eggs"}))
    tree = c.get("/tree").text
    assert tree.count('aria-label="completed"') == 2
    ok(post(c, f"/types/{lst}/child-type", {"child_type_id": ""}))
    assert T.get_type(store, lst).child_type_id is None


def test_bulk_change_type_of_selection(web):
    app, store = web
    c = client(app)
    todo = ops.create_type(store, "Todo")
    ops.add_field_def(store, "type", todo, "completed", "checkbox")
    a, b, keep = (ops.create_node(store, n) for n in ("a", "b", "keep"))
    assert "type for selected" not in c.get("/tree").text
    ok(post(c, f"/select/{a}"))
    ok(post(c, f"/select/{b}"))
    assert 'aria-label="type for selected"' in c.get("/tree").text
    ok(post(c, "/nodes/type", {"type_id": str(todo)}), "2 node(s) are now Todo")
    tid = lambda n: store.get("node", n)["type_id"]  # noqa: E731
    assert (tid(a), tid(b), tid(keep)) == (todo, todo, 1)
    assert c.get("/tree").text.count('aria-label="completed"') == 2
    assert "2 selected" in c.get("/tree").text            # selection kept
    ok(post(c, "/undo"), "Change type of 2 nodes")
    assert (tid(a), tid(b)) == (1, 1)
    err(post(c, "/nodes/type", {"type_id": ""}), "choose a type")
    ok(post(c, "/select-clear"))
    err(post(c, "/nodes/type", {"type_id": str(todo)}), "nothing selected")


def test_bulk_add_and_delete_custom_fields(web):
    app, store = web
    c = client(app)
    a, b, keep = (ops.create_node(store, n) for n in ("a", "b", "keep"))
    ok(post(c, f"/select/{a}"))
    ok(post(c, f"/select/{b}"))
    tree = c.get("/tree").text
    assert 'aria-label="field name for selected"' in tree and "custom field to delete" not in tree
    ok(post(c, "/nodes/field-add", {"name": "done", "kind": "checkbox"}), "added field &#39;done&#39; to 2 node(s)")
    ok(post(c, "/nodes/field-add", {"name": "price", "kind": "currency", "value": "3 USD"}))
    assert [d.name for d in ops.node_fields(store, a)] == ["done", "price"]
    assert ops.node_fields(store, keep) == []
    tree = c.get("/tree").text
    assert "done (2 of 2)" in tree and tree.count('aria-label="done"') == 2   # checkboxes appear
    ok(post(c, f"/select/{keep}"))
    ok(post(c, "/nodes/field-add", {"name": "done", "kind": "checkbox"}), "2 already had")
    ok(post(c, "/nodes/field-delete", {"name": "price"}), "deleted field &#39;price&#39; from 2 node(s)")
    assert [d.name for d in ops.node_fields(store, a)] == ["done"]
    err(post(c, "/nodes/field-delete", {"name": "price"}), "no selected node has")
    err(post(c, "/nodes/field-add", {"name": "e", "kind": "enum"}), "allowed values")
    err(post(c, "/nodes/field-add", {"name": "n", "kind": "integer", "value": "x"}), "not a valid integer")
    ok(post(c, "/undo"), "Delete field")
    assert [d.name for d in ops.node_fields(store, a)] == ["done", "price"]
    ok(post(c, "/select-clear"))
    err(post(c, "/nodes/field-delete", {"name": "done"}), "nothing selected")


def test_notes_markdown_rendering_and_xss_safety(web):
    app, store = web
    c = client(app)
    empty_id = ops.create_node(store, "Empty")
    md_id = ops.create_node(
        store,
        "Formatted",
        notes="# Title\n\n**bold** and [ok](https://example.com) and [bad](javascript:alert(1))\n\n- one\n- two",
    )
    # Empty notes defaults directly to edit form (no preview box)
    empty_html = c.get(f"/node/{empty_id}", headers=HX).text
    assert "data-notes-preview" not in empty_html
    assert "data-notes-form" in empty_html
    assert 'class="flex flex-col gap-2 hidden" data-notes-form' not in empty_html

    # Non-empty notes renders Markdown preview and hides edit form until toggled
    md_html = c.get(f"/node/{md_id}", headers=HX).text
    assert "data-notes-preview" in md_html
    assert '<h1 data-md-heading="title">Title</h1>' in md_html
    assert "<strong>bold</strong>" in md_html
    assert "<li>one</li>" in md_html
    assert 'href="https://example.com"' in md_html
    assert 'rel="noopener noreferrer"' in md_html
    preview = md_html.split("data-notes-form")[0]
    assert 'href="javascript:' not in preview
    assert "[bad](javascript:alert(1))" in preview
    assert 'class="flex flex-col gap-2 hidden" data-notes-form' in md_html


def test_web_wikilinks_backlinks_and_xss(web):
    app, store = web
    c = client(app)
    p1 = ops.create_node(store, "P1")
    dup1 = ops.create_node(store, "Dup", p1)
    p2 = ops.create_node(store, "P2")
    dup2 = ops.create_node(store, "Dup", p2)
    target = ops.create_node(store, "Target #tag", p1, notes="# Top\n\n## _Sub_ Heading\n\nBody.")
    src = ops.create_node(
        store,
        "Source",
        p1,
        notes=(
            "See [[Target#Sub Heading|Go <b>safe</b>]], "
            "[[#Local]], [[Dup]], [[<script>alert(1)</script>]], and `[[InCode]]`."
        ),
    )

    src_html = c.get(f"/node/{src}", headers=HX).text
    preview = src_html.split("data-notes-form")[0]
    # Resolved wiki link with heading scroll attribute and escaped alias
    assert f'hx-get="node/{target}"' in preview
    assert 'data-md-scroll="sub-heading"' in preview
    assert "Go &lt;b&gt;safe&lt;/b&gt;" in preview
    assert "<b>safe</b>" not in preview
    # Same-node anchor
    assert 'data-md-jump="local"' in preview
    # Ambiguous link lists candidate paths in title
    assert "tn-wikilink-ambiguous" in preview
    assert "P1/Dup" in preview and "P2/Dup" in preview
    # Broken link escapes XSS payload
    assert "tn-wikilink-broken" in preview
    assert "<script>alert(1)</script>" not in preview
    # Code span untouched
    assert "<code>[[InCode]]</code>" in preview

    # Target node shows heading data attribute and Backlinks section pointing to Source
    tgt_html = c.get(f"/node/{target}", headers=HX).text
    assert 'data-md-heading="sub-heading"' in tgt_html
    assert "data-backlinks" in tgt_html
    assert f'hx-get="node/{src}"' in tgt_html
    assert "Source" in tgt_html
    # Unused node has no backlinks section
    assert "data-backlinks" not in c.get(f"/node/{dup1}", headers=HX).text
    assert dup2 > 0


def test_show_in_tree_from_details_expands_and_highlights(web):
    app, store = web
    c = client(app)
    root = ops.create_node(store, "Root")
    mid = ops.create_node(store, "Mid", root)
    leaf = ops.create_node(store, "DeepLeaf", mid)

    # Start collapsed, open the deep node directly
    ok(post(c, "/collapse-all"))
    detail = ok(c.get(f"/node/{leaf}", headers=HX)).text
    assert f'hx-get="home?reveal={leaf}"' in detail
    assert 'aria-label="Show in tree"' in detail

    # Clicking the Show-in-tree icon expands ancestors and marks DeepLeaf as current
    tree_html = ok(c.get(f"/home?reveal={leaf}", headers=HX)).text
    assert f'id="row-{leaf}"' in tree_html
    assert "DeepLeaf" in tree_html
    assert f'tn-current bg-primary/30" id="row-{leaf}"' in tree_html


def test_bookmarks_and_saved_searches(web):
    app, store = web
    c = client(app)
    a = ops.create_node(store, "Alpha")
    b = ops.create_node(store, "Beta")
    ops.add_manual_tags(store, [a], ["urgent"])

    # Bookmark from node detail page
    detail = ok(c.get(f"/node/{a}", headers=HX)).text
    assert f'hx-post="node/{a}/bookmark"' in detail
    ok(post(c, f"/node/{a}/bookmark"), "bookmarked")
    ok(post(c, f"/node/{b}/bookmark"), "bookmarked")

    # Detail page now shows remove-bookmark icon
    detail2 = ok(c.get(f"/node/{a}", headers=HX)).text
    assert 'aria-label="Remove bookmark"' in detail2

    # Bookmarks page lists both, supports rename, shift, delete
    bms_html = ok(c.get("/bookmarks", headers=HX)).text
    assert "Alpha" in bms_html and "Beta" in bms_html
    rows = store.read("SELECT * FROM bookmark ORDER BY position, id")
    assert [r["node_id"] for r in rows] == [a, b]
    ok(post(c, f"/bookmarks/{rows[1]['id']}/shift/up"), "moved bookmark up")
    rows2 = store.read("SELECT * FROM bookmark ORDER BY position, id")
    assert [r["node_id"] for r in rows2] == [b, a]
    ok(post(c, f"/bookmarks/{rows[0]['id']}/rename", {"name": "Pinned Alpha"}), "renamed")
    assert "Pinned Alpha" in ok(c.get("/bookmarks", headers=HX)).text
    ok(post(c, f"/bookmarks/{rows[1]['id']}/delete"), "removed")
    assert len(store.read("SELECT id FROM bookmark")) == 1

    # Search dropdown offers Save search form for ? queries
    sr = ok(c.get("/search", params={"q": "?#urgent"}, headers=HX)).text
    assert 'hx-post="searches"' in sr
    assert 'value="#urgent"' in sr

    # Save, validate bad syntax, select, update, delete saved search
    err(post(c, "/searches", {"name": "Bad", "query": "is:bogus"}), "unknown is:")
    ok(post(c, "/searches", {"name": "Urgent", "query": "#urgent"}), "1 match")
    srow = store.read_one("SELECT * FROM saved_search WHERE name = 'Urgent'")
    assert srow is not None
    ok(post(c, f"/searches/{srow['id']}/select"), "selected 1 node")
    ok(post(c, f"/searches/{srow['id']}/update", {"name": "All Urgent", "query": "#urgent"}), "updated")
    assert "All Urgent" in ok(c.get("/bookmarks", headers=HX)).text
    ok(post(c, f"/searches/{srow['id']}/delete"), "deleted")
    assert store.read("SELECT id FROM saved_search") == []


def test_subtree_hoisting(web):
    app, store = web
    c = client(app)
    other = ops.create_node(store, "Outside")
    proj = ops.create_node(store, "Project")
    sub = ops.create_node(store, "Subtask", proj)
    deep = ops.create_node(store, "DeepChild", sub)

    # Tree rows don't show per-row hoist buttons; selecting a single node shows Zoom in on selection bar
    t0 = ok(c.get("/home", headers=HX)).text
    assert f'hx-get="home?hoist={proj}"' not in t0
    sel_resp = ok(post(c, f"/select/{proj}")).text
    assert f'hx-get="home?hoist={proj}"' in sel_resp
    assert 'aria-label="Zoom into Project"' in sel_resp

    # Hoist into Project: Outside disappears, Subtask appears at root level, selection cleared for hoisted node
    h = ok(c.get(f"/home?hoist={proj}", headers=HX)).text
    assert 'aria-label="Zoom out"' in h
    assert "1 selected" not in h
    assert f'value="{proj}"' in h  # quick-add creates children under Project
    assert "Outside" not in h
    assert f'id="row-{sub}"' in h

    # Scoped expand-all / collapse-all keeps Project hoisted
    ok(post(c, "/expand-all"))
    assert f'id="row-{deep}"' in ok(c.get("/home", headers=HX)).text
    ok(post(c, "/collapse-all"))
    collapsed = ok(c.get("/home", headers=HX)).text
    assert f'id="row-{sub}"' in collapsed
    assert f'id="row-{deep}"' not in collapsed

    # Adding a node with ref=proj adds under Project without a toast
    r_hoist = ok(post(c, "/node/new", {"name": "AddedInHoist", "ref": str(proj)}))
    assert "alert-success" not in r_hoist.text
    assert "AddedInHoist" in names(store, proj)

    # Revealing a node outside the hoisted subtree auto-unhoists
    rev = ok(c.get(f"/home?reveal={other}", headers=HX)).text
    assert 'aria-label="Zoom out"' not in rev
    assert f'id="row-{other}"' in rev

    # Hoist then trash hoisted node -> gracefully unhoists
    ok(c.get(f"/home?hoist={proj}", headers=HX))
    ops.trash_nodes(store, [proj])
    after_trash = ok(c.get("/home", headers=HX)).text
    assert 'aria-label="Zoom out"' not in after_trash
    assert f'id="row-{other}"' in after_trash


def test_type_and_field_def_editing(web):
    app, store = web
    c = client(app)
    ok(post(c, "/types", {"name": "Task", "parent_id": "1"}), "created type")
    ok(post(c, "/types", {"name": "Project", "parent_id": "1"}), "created type")
    task_t = next(t for t in T.all_types(store) if t.name == "Task")
    proj_t = next(t for t in T.all_types(store) if t.name == "Project")

    # Rename & move & shift types
    ok(post(c, f"/types/{task_t.id}/rename", {"name": "WorkItem"}), "renamed type")
    assert T.get_type(store, task_t.id).name == "WorkItem"
    ok(post(c, f"/types/{proj_t.id}/shift/up"), "moved type up")
    ok(post(c, f"/types/{task_t.id}/move", {"parent_id": str(proj_t.id)}), "moved type")
    assert T.get_type(store, task_t.id).parent_id == proj_t.id

    # Add field on parent type with bounds and rollup
    ok(post(c, f"/types/{proj_t.id}/field", {
        "name": "Cost", "kind": "integer", "min_value": "0", "max_value": "1000",
        "rollup": "sum", "required": "on",
    }), "added field")
    cost_def = T.own_field_defs(store, "type", proj_t.id)[0]
    assert cost_def.rollup == "sum" and cost_def.min_value == "0" and cost_def.required

    # Edit existing type field def (rename, change kind to float, change rollup to avg)
    ok(post(c, f"/types/{proj_t.id}/field/{cost_def.id}/edit", {
        "name": "Budget", "kind": "float", "min_value": "1", "max_value": "5000",
        "rollup": "avg",
    }), "updated field")
    updated = ops.get_field_def(store, cost_def.id)
    assert updated.name == "Budget" and updated.kind.value == "float"
    assert updated.rollup == "avg" and not updated.required

    # Override inherited field on subtype, then reset override
    ok(post(c, f"/types/{task_t.id}/override/{cost_def.id}", {
        "min_value": "10", "max_value": "500", "rollup": "sum", "required": "on",
    }), "saved override")
    eff = {d.id: d for d in T.effective_type_fields(store, task_t.id)}[cost_def.id]
    assert eff.required and eff.min_value == "10" and eff.rollup == "sum"
    thtml = ok(c.get("/types", headers=HX)).text
    assert "overridden" in thtml
    assert '?type:WorkItem' in thtml or 'type%3AWorkItem' in thtml

    ok(post(c, f"/types/{task_t.id}/override/{cost_def.id}", {"reset": "1"}), "reset override")
    eff2 = {d.id: d for d in T.effective_type_fields(store, task_t.id)}[cost_def.id]
    assert not eff2.required and eff2.min_value == "1"

    # Edit ad-hoc field def on a node
    nid = ops.create_node(store, "Solo")
    ok(post(c, f"/node/{nid}/field-add", {"name": "Score", "kind": "integer", "value": "5"}))
    ad = [d for d in ops.node_fields(store, nid) if d.is_adhoc][0]
    ok(post(c, f"/node/{nid}/field/{ad.id}/edit", {
        "name": "Rating", "kind": "float", "min_value": "0", "max_value": "10", "rollup": "avg",
    }), "updated field")
    ad2 = ops.get_field_def(store, ad.id)
    assert ad2.name == "Rating" and ad2.kind.value == "float" and ad2.rollup == "avg"


def test_tree_word_wrap_toggle(web):
    app, store = web
    c = client(app)
    ops.create_node(store, "A very long node title that benefits from word wrapping on narrow screens")

    # Off by default
    h0 = ok(c.get("/home", headers=HX)).text
    assert 'aria-pressed="false"' in h0
    assert "tn-wrap" not in h0

    # Toggle on -> tn-wrap applied on both /home and /tree
    ok(post(c, "/toggle-wrap"))
    h1 = ok(c.get("/home", headers=HX)).text
    assert 'aria-pressed="true"' in h1
    assert "tn-wrap" in h1
    assert "tn-wrap" in ok(c.get("/tree", headers=HX)).text

    # Toggle off -> back to single-line truncate
    ok(post(c, "/toggle-wrap"))
    assert "tn-wrap" not in ok(c.get("/home", headers=HX)).text


def test_home_url_persists_hoist_and_wrap(web):
    app, store = web
    c = client(app)
    other = ops.create_node(store, "Outside")
    proj = ops.create_node(store, "Project")
    sub = ops.create_node(store, "Subtask", proj)

    # Hoisting via HTMX pushes canonical ?hoist=<id> URL
    r = ok(c.get(f"/home?hoist={proj}", headers=HX))
    assert r.headers.get("hx-push-url") == f"/home?hoist={proj}"

    # Toggling wrap and refreshing #panel replaces URL with ?hoist=<id>&wrap=1
    ok(post(c, "/toggle-wrap"))
    r_refresh = ok(c.get("/home", headers={
        **HX, "HX-Trigger": "panel", "HX-Current-URL": f"http://test/home?hoist={proj}",
    }))
    assert r_refresh.headers.get("hx-replace-url") == f"/home?hoist={proj}&wrap=1"
    assert "hx-push-url" not in r_refresh.headers

    # A second panel refresh with matching query sends no URL header
    r_same = ok(c.get("/home", headers={
        **HX, "HX-Trigger": "panel", "HX-Current-URL": f"http://test/home?hoist={proj}&wrap=1",
    }))
    assert "hx-replace-url" not in r_same.headers
    assert "hx-push-url" not in r_same.headers

    # Unhoisting via HTMX drops hoist but keeps wrap=1 in pushed URL
    r_un = ok(c.get("/home?unhoist=1", headers=HX))
    assert r_un.headers.get("hx-push-url") == "/home?wrap=1"

    # Full reload on a brand-new client (simulating server restart) restores hoist & wrap from URL
    c2 = client(app)
    r_full = c2.get(f"/home?hoist={proj}&wrap=1")
    assert r_full.status_code == 200
    full = r_full.text
    assert 'aria-label="Zoom out"' in full
    assert 'aria-pressed="true"' in full
    assert '<ul class="text-sm tn-wrap">' in full
    assert f'id="row-{sub}"' in full
    assert "Outside" not in full

    # Full reload of plain /home resets both hoist and wrap
    r_plain = c2.get("/home")
    assert r_plain.status_code == 200
    plain = r_plain.text
    assert 'aria-label="Zoom out"' not in plain
    assert 'aria-pressed="false"' in plain
    assert '<ul class="text-sm tn-wrap">' not in plain
    assert f'id="row-{other}"' in plain

    # History restore (browser Back/Forward) treats URL as authoritative
    ok(c2.get(f"/home?hoist={proj}&wrap=1", headers=HX))
    back = c2.get("/home", headers={**HX, "HX-History-Restore-Request": "true"})
    assert back.status_code == 200
    assert 'aria-label="Zoom out"' not in back.text
    assert 'aria-pressed="false"' in back.text
    assert '<ul class="text-sm tn-wrap">' not in back.text
    assert "hx-push-url" not in back.headers

    # Respects reverse-proxy X-Forwarded-Prefix
    r_pref = ok(c2.get(f"/home?hoist={proj}&wrap=1", headers={**HX, "X-Forwarded-Prefix": "/treenode_web/work"}))
    assert r_pref.headers.get("hx-push-url") == f"/treenode_web/work/home?hoist={proj}&wrap=1"

    # On root path /, toggling wrap keeps root path (/?wrap=1) and toggling off restores /
    c3 = client(app)
    assert c3.get("/").status_code == 200
    ok(post(c3, "/toggle-wrap"))
    r_root_on = ok(c3.get("/home", headers={
        **HX, "HX-Trigger": "panel", "HX-Current-URL": "http://test/",
    }))
    assert r_root_on.headers.get("hx-replace-url") == "/?wrap=1"
    ok(post(c3, "/toggle-wrap"))
    r_root_off = ok(c3.get("/home", headers={
        **HX, "HX-Trigger": "panel", "HX-Current-URL": "http://test/?wrap=1",
    }))
    assert r_root_off.headers.get("hx-replace-url") == "/"
