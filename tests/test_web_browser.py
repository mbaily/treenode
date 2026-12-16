"""End-to-end: real Chrome (via Playwright) against a real uvicorn server,
with a TUI-side Store editing the same file at the same time.

Layout: one main pane — the tree — which flips to a node's details (or to
trash, tags, types, history) and back; toolbar buttons are icons."""

import shutil
import socket
import threading
import time

import pytest

from treenode.core import ops
from treenode.core.store import Store

playwright = pytest.importorskip("playwright.sync_api")
CHROME = shutil.which("google-chrome") or shutil.which("chromium") or shutil.which("chrome")
pytestmark = pytest.mark.skipif(CHROME is None, reason="needs Chrome")


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture
def server(tmp_path):
    import uvicorn

    from treenode.web.app import create_app

    db = tmp_path / "e2e.db"
    seed = Store.open(db)
    p = ops.create_node(seed, "Projects")
    ops.create_node(seed, "Alpha", p)
    ops.create_node(seed, "Beta", p)
    ops.create_node(seed, "Inbox")
    seed.close()
    store = Store.open(db, session="web")
    port = free_port()
    srv = uvicorn.Server(uvicorn.Config(create_app(store), host="127.0.0.1", port=port,
                                        log_level="warning"))
    t = threading.Thread(target=srv.run, daemon=True)
    t.start()
    for _ in range(100):
        if srv.started:
            break
        time.sleep(0.05)
    tui = Store.open(db)  # the terminal app, editing simultaneously
    # Test polling must never use the server thread's SQLite connection.
    # Retain the web session for setup and undo-history assertions.
    observer = Store.open(db, session="web")
    yield f"http://127.0.0.1:{port}", observer, tui
    observer.close()
    srv.should_exit = True
    t.join(timeout=5)
    tui.close()
    store.close()


@pytest.fixture
def page(server):
    with playwright.sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=CHROME, args=["--no-sandbox"])
        pg = browser.new_page(viewport={"width": 1300, "height": 900})
        errors: list[str] = []
        pg.on("pageerror", lambda e: errors.append(str(e)))
        pg.on("dialog", lambda d: d.accept())
        pg.goto(server[0] + "/")
        pg.wait_for_selector("#tree li")
        yield pg, server[1], server[2], server[0]
        assert errors == []
        browser.close()


def names(store, parent=None):
    store.sync()
    return [store.index.get(i).name for i in store.index.children(parent)]


def nid(store, name):
    store.sync()
    return next(i for i in store.index.walk() if store.index.get(i).name == name)


def wait_until(fn, timeout=6.0, interval=0.05):
    """Poll fn() until truthy. The PWA is local-first: the UI updates before
    the edit reaches the server, so server-side checks must wait for the push."""
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if fn():
            return
        time.sleep(interval)
    assert fn()


def wait_names(store, parent, expected):
    wait_until(lambda: names(store, parent) == expected)
    assert names(store, parent) == expected


def row_id(pg, store, name):
    """Server id of a node created in the browser, once its tree row has been
    re-keyed from the temporary client id (#row--1) to that server id."""
    wait_until(lambda: any(store.index.get(i).name == name for i in (store.sync(), store.index.walk())[1]))
    i = nid(store, name)
    pg.wait_for_selector(f"#row-{i}", state="attached")
    return i


def wait_tree(pg, text, present=True, timeout=6000):
    expr = ("t => { const e = document.querySelector('#tree'); return e && e.innerText.includes(t); }"
            if present else
            "t => { const e = document.querySelector('#tree'); return e && !e.innerText.includes(t); }")
    pg.wait_for_function(expr, arg=text, timeout=timeout)


def to_tree(pg):
    pg.click("button[aria-label=Tree]")
    pg.wait_for_selector("#tree")


def open_node(pg, store, name):
    pg.click(f"#row-{nid(store, name)} a")
    pg.wait_for_selector("#panel input[aria-label=name]")
    assert pg.query_selector("#tree") is None          # the pane flipped: no tree


def toast_has(pg, text):
    pg.wait_for_function("t => document.querySelector('#toast').innerText.includes(t)", arg=text)


def test_toolbar_is_icons(page):
    pg, store, tui, base = page
    for label in ("All databases", "Undo", "Redo", "Trash", "Tags", "Types", "History"):
        btn = pg.query_selector(f"[aria-label='{label}']")
        assert btn is not None, label
        assert btn.inner_text().strip() == "" and btn.query_selector("svg") is not None, label
        assert btn.get_attribute("title")                 # tooltip


def test_flip_to_node_and_back(page):
    pg, store, tui, base = page
    projects = nid(store, "Projects")
    pg.click(f"#row-{projects} button[aria-label=toggle]")
    wait_tree(pg, "Alpha")
    open_node(pg, store, "Alpha")
    assert pg.url == f"{base}/node/{nid(store, 'Alpha')}"
    pg.fill("#panel input[aria-label=name]", "Alpha renamed #x")
    pg.click("#panel button:has-text('Rename')")
    toast_has(pg, "renamed")
    # back via the browser's Back button: the tree, with the node highlighted
    pg.go_back()
    wait_tree(pg, "Alpha renamed #x")
    assert pg.url.rstrip("/") == base
    assert "Alpha renamed #x" in pg.inner_text("#tree .tn-current")
    pg.go_forward()
    pg.wait_for_selector("#panel input[aria-label=name]")
    # a reload of a node URL gives the full page with that node
    pg.reload()
    pg.wait_for_selector("#panel input[aria-label=name]")
    assert pg.input_value("#panel input[aria-label=name]") == "Alpha renamed #x"
    # the breadcrumb and the Tree icon also go back
    pg.click("#panel .breadcrumbs a:has-text('Tree')")
    wait_tree(pg, "Alpha renamed #x")
    open_node(pg, store, "Beta")
    to_tree(pg)
    wait_tree(pg, "Beta")


def test_edit_in_details_and_undo(page):
    pg, store, tui, base = page
    open_node(pg, store, "Inbox")
    pg.fill("#panel input[placeholder='New child']", "Grandchild")
    pg.click("#panel button:has-text('Add child')")
    pg.wait_for_selector("#panel a:has-text('Grandchild')")        # children list
    assert pg.inner_text("#toast").strip() == ""
    pg.fill("#panel input[placeholder='new field name']", "price")
    pg.select_option("#panel select[name=kind]", "currency")
    pg.fill("#panel input[placeholder='value (optional)']", "12.50 EUR")
    pg.click("#panel button:has-text('Add field')")
    pg.wait_for_selector("#panel input[aria-label=price]")
    assert pg.input_value("#panel input[aria-label=price]") == "12.50 EUR"
    pg.click("[aria-label=Undo]")
    pg.wait_for_selector("#panel input[aria-label=price]", state="detached")
    pg.click("[aria-label=Undo]")
    pg.wait_for_selector("#panel a:has-text('Grandchild')", state="detached")
    assert names(store, nid(store, "Inbox")) == []
    pg.click("[aria-label=Redo]")
    pg.wait_for_selector("#panel a:has-text('Grandchild')")
    # deleting the node you are looking at flips back to the tree
    pg.click("#panel button:has-text('Delete')")
    wait_tree(pg, "Inbox", present=False)
    assert pg.url.endswith("/home")


def test_edits_from_tui_appear_live(page):
    pg, store, tui, base = page
    ops.create_node(tui, "Typed in the terminal")
    wait_tree(pg, "Typed in the terminal")            # via the poll, no reload
    inbox = nid(tui, "Inbox")
    open_node(pg, store, "Inbox")
    # while typing in a field, a refresh must not wipe the text
    pg.click("#panel textarea[aria-label=notes]")
    pg.keyboard.type("half-written note")
    ops.rename_node(tui, inbox, "Inbox (renamed in TUI)")
    time.sleep(3)                                     # a poll cycle passes
    assert pg.input_value("#panel textarea[aria-label=notes]") == "half-written note"
    pg.click("#panel button:has-text('Save notes')")
    toast_has(pg, "notes saved")
    pg.wait_for_selector("#panel input[aria-label=name][value='Inbox (renamed in TUI)']")
    tui.sync()
    assert tui.get("node", inbox)["notes"] == "half-written note"
    ops.trash_nodes(tui, [inbox])                     # the TUI deletes what we're viewing
    pg.wait_for_selector("#panel:has-text('no longer in the tree')", timeout=6000)
    pg.click("#panel button:has-text('Back to the tree')")
    wait_tree(pg, "Projects")


def test_search_reveal_and_query(page):
    pg, store, tui, base = page
    pg.fill("#search", "bet")
    pg.wait_for_selector("#search-results a:has-text('Beta')")
    pg.click("#search-results a:has-text('Beta')")
    pg.wait_for_selector("#panel input[aria-label=name]")
    assert pg.input_value("#panel input[aria-label=name]") == "Beta"
    to_tree(pg)
    wait_tree(pg, "Beta")                              # ancestors were expanded
    pg.fill("#search", "?name:alp")
    pg.wait_for_selector("#search-results a:has-text('Alpha')")
    pg.fill("#search", "?type:Nope")
    pg.wait_for_selector("#search-results:has-text('no type named')")
    # Query syntax help appears inside dropdown in query mode
    pg.wait_for_selector("#search-results summary:has-text('Query syntax help')")


def test_tags_browser_query_filter_and_v2_dsl(page):
    pg, store, tui, base = page
    task_t = ops.create_type(store, "Task")
    f_done = ops.add_field_def(store, "type", task_t, "completed", "checkbox")
    ops.create_node(store, "Buy milk #errand #shared", type_id=task_t)
    t_done = ops.create_node(store, "Paid rent #doneonly #shared", type_id=task_t)
    ops.set_field_value(store, t_done, f_done, "true")

    pg.goto(f"{base}/tags")
    pg.wait_for_selector("#tags-query-filter")
    pg.wait_for_selector("#panel a:has-text('#errand')")
    pg.wait_for_selector("#panel a:has-text('#doneonly')")

    # Filter tags by completed=false (catches unset checkbox!)
    pg.fill("#tags-query-filter", "completed=false")
    pg.wait_for_selector("[data-tags-scope-status]:has-text('from 1 matching node(s)')")
    assert pg.query_selector("#panel a:has-text('#errand')") is not None
    assert pg.query_selector("#panel a:has-text('#doneonly')") is None
    assert "q=completed%3Dfalse" in pg.url

    # Clicking #shared runs composed query returning only open task
    pg.click("#panel a:has-text('#shared')")
    pg.wait_for_selector("#search-results a:has-text('Buy milk')")
    assert pg.input_value("#search") == "?#shared completed=false"
    assert pg.query_selector("#search-results a:has-text('Paid rent')") is None

    # v2 DSL in navbar search: OR, #*, sort:
    pg.fill("#search", "?(#errand OR #doneonly) sort:name")
    pg.wait_for_selector("#search-results a:has-text('Buy milk')")
    pg.wait_for_selector("#search-results a:has-text('Paid rent')")
    pg.fill("#search", "?#* completed=false")
    pg.wait_for_selector("#search-results a:has-text('Buy milk')")
    assert pg.query_selector("#search-results a:has-text('Paid rent')") is None


def test_bulk_select_move_and_delete(page):
    pg, store, tui, base = page
    projects = nid(store, "Projects")
    pg.click(f"#row-{projects} button[aria-label=toggle]")
    wait_tree(pg, "Alpha")
    inbox = nid(store, "Inbox")

    def select(name):
        pg.click(f"#row-{nid(store, name)} input[aria-label=select]")
        pg.wait_for_function(f"() => document.querySelector('#row-{nid(store, name)} input').checked")

    # one selected: the text picker; a tap highlights, the button moves
    select("Alpha")
    pg.wait_for_selector("#tree:has-text('1 selected')")
    pg.fill("#tree input[placeholder^='Move selected']", "inb")
    pg.click("#pick-results button:has-text('Inbox')")
    pg.wait_for_selector("#pick-results button[aria-selected=true]:has-text('Inbox')")
    assert names(store, inbox) == []
    pg.click("[data-move-confirm]:has-text('under Inbox')")
    pg.wait_for_function("() => !document.querySelector('#tree').innerText.includes('selected')")
    wait_names(store, inbox, ["Alpha"])
    # the picker was cleared with the selection
    select("Beta")
    assert pg.input_value("#tree input[placeholder^='Move selected']") == ""
    assert pg.query_selector("#pick-results") is None

    # two selected: first selected moves into the second; swap flips them
    select("Inbox")
    pg.wait_for_selector("[data-move-pair]")
    assert pg.query_selector("#tree input[placeholder^='Move selected']") is None
    assert pg.inner_text("[data-move-src]") == "Beta" and pg.inner_text("[data-move-dst]") == "Inbox"
    pg.click("[data-move-swap]")
    assert pg.inner_text("[data-move-src]") == "Inbox" and pg.inner_text("[data-move-dst]") == "Beta"
    pg.click("[data-move-swap]")
    pg.click("[data-move-pair-go]")
    pg.wait_for_function("() => !document.querySelector('#tree').innerText.includes('selected')")
    wait_names(store, inbox, ["Alpha", "Beta"])
    pg.wait_for_load_state("networkidle")   # let the post-move refresh land before typing
    pg.fill("input[placeholder='select by query']", "name:o")   # Projects, Inbox
    pg.press("input[placeholder='select by query']", "Enter")
    try:
        pg.wait_for_function("() => document.querySelector('#toast').innerText.includes('selected 2')",
                             timeout=5000)
    except Exception:  # known automation race: the input was replaced while typing; retry once
        pg.wait_for_load_state("networkidle")
        pg.fill("input[placeholder='select by query']", "name:o")
        pg.press("input[placeholder='select by query']", "Enter")
        toast_has(pg, "selected 2 node(s)")
    if not pg.query_selector("#tree:has-text('selected')"):
        # known rare race: the tree may not redraw right after this submit
        to_tree(pg)
    pg.wait_for_selector("#tree:has-text('selected')")
    pg.click("#tree button[aria-label='Delete selected']")
    wait_tree(pg, "Projects", present=False)
    store.sync()
    assert store.index.roots() == []
    assert sorted(r["name"] for r in ops.trash_items(store)) == ["Inbox", "Projects"]


def test_types_trash_history_views(page):
    pg, store, tui, base = page
    pg.click("[aria-label=Types]")
    pg.wait_for_selector("#panel h2:has-text('Types')")
    assert pg.query_selector("#tree") is None
    pg.fill("#panel input[placeholder='New type name']", "Task")
    pg.click("#panel button:has-text('Create type')")
    pg.wait_for_selector("#panel span:has-text('Task')")
    to_tree(pg)
    open_node(pg, store, "Inbox")
    task = [o for o in pg.eval_on_selector_all("#panel select[aria-label=type] option",
                                               "os => os.map(o => [o.value, o.textContent])")
            if "Task" in o[1]][0][0]
    pg.select_option("#panel select[aria-label=type]", task)
    toast_has(pg, "type set")
    pg.click("#panel button:has-text('Delete')")
    wait_tree(pg, "Inbox", present=False)
    pg.click("[aria-label=Trash]")
    pg.wait_for_selector("#panel td:has-text('Inbox')")
    pg.click("#panel button:has-text('Restore')")
    pg.wait_for_selector("#panel:has-text('The trash is empty')")
    pg.click("[aria-label=History]")
    pg.wait_for_selector("#panel li:has-text('Restore 1 node')")
    pg.click("[aria-label=Tags]")
    pg.wait_for_selector("#panel h2:has-text('Tags')")
    to_tree(pg)
    wait_tree(pg, "Inbox")


def test_add_child_under_one_selected(page):
    pg, store, tui, base = page
    inbox = nid(store, "Inbox")
    pg.click(f"#row-{inbox} input[aria-label=select]")
    pg.wait_for_selector("input[aria-label='add child under selected']")
    pg.wait_for_load_state("networkidle")
    pg.fill("input[aria-label='add child under selected']", "first child")
    pg.press("input[aria-label='add child under selected']", "Enter")
    wait_tree(pg, "first child")
    assert names(store, inbox) == ["first child"]
    assert pg.input_value("input[aria-label='add child under selected']") == ""
    pg.click(f"#row-{nid(store, 'Projects')} input[aria-label=select]")
    pg.wait_for_selector("#tree:has-text('Select just one node')")
    assert pg.query_selector("#quick-add") is None
    assert pg.query_selector("input[aria-label='add child under selected']") is None


def test_tree_text_alignment_with_checkboxes(page):
    pg, store, tui, base = page
    from test_child_type import _setup_mixed
    with store.action("setup"):
        _setup_mixed(store)
    pg.reload()
    pg.wait_for_selector("#tree a:has-text('Parent')")
    pg.click(f"#row-{nid(store, 'Parent')} button[aria-label=toggle]")
    wait_tree(pg, "two")
    x = {n: pg.eval_on_selector(f"#row-{nid(store, n)} a", "e => e.getBoundingClientRect().left")
         for n in ("Parent", "none", "one", "two", "Inbox")}
    assert abs(x["none"] - x["one"]) < 1 and abs(x["one"] - x["two"]) < 1
    assert abs(x["Parent"] - x["Inbox"]) < 1                     # top-level siblings too
    assert x["none"] - x["Parent"] > 15                          # clearly indented under it
    sel = {n: pg.eval_on_selector(f"#row-{nid(store, n)} input[aria-label=select]",
                                  "e => e.getBoundingClientRect().left") for n in ("Parent", "two")}
    assert abs(sel["Parent"] - sel["two"]) < 1                   # selection column fixed


def test_database_name_goes_back_to_tree(page):
    pg, store, tui, base = page
    assert pg.query_selector("[aria-label=Tree] svg") is None      # no separate tree icon
    name_btn = pg.query_selector("[aria-label=Tree]")
    assert name_btn.inner_text().strip() == "e2e.db"
    open_node(pg, store, "Inbox")
    pg.click("[aria-label=Tree]")
    wait_tree(pg, "Inbox")


def test_selection_bar_reachable_when_scrolled(page):
    pg, store, tui, base = page
    with store.action("many"):
        for i in range(120):
            ops.create_node(store, f"row {i:03}")
    pg.set_viewport_size({"width": 1000, "height": 600})
    pg.reload()
    pg.wait_for_selector("#tree a:has-text('row 119')")
    # with nothing selected, there is no empty spacer under the new-node input bar
    gap_idle = pg.evaluate("""() => {
        const f = document.querySelector("form[hx-post='node/new']");
        return document.documentElement.scrollHeight - (f.getBoundingClientRect().bottom + window.scrollY);
    }""")
    assert 0 <= gap_idle <= 24, gap_idle
    last = nid(store, "row 119")
    pg.eval_on_selector(f"#row-{last}", "e => e.scrollIntoView()")
    pg.click(f"#row-{last} input[aria-label=select]")
    bar = pg.wait_for_selector("#selection-bar")
    box = bar.bounding_box()
    assert box["y"] + box["height"] <= 600 + 1 and box["y"] > 300     # on screen, at the bottom
    # the selected row is not hidden behind the bar
    pg.evaluate("() => window.scrollTo({top: document.documentElement.scrollHeight, behavior: 'instant'})")
    pg.wait_for_function("() => window.innerHeight + window.scrollY >= document.documentElement.scrollHeight - 1")
    row = pg.query_selector(f"#row-{last}").bounding_box()
    assert row["y"] + row["height"] <= box["y"] + 1
    # use it without scrolling: add a child under the one selected node
    pg.wait_for_load_state("networkidle")
    header = pg.query_selector("header").bounding_box()
    qa = pg.query_selector("#quick-add").bounding_box()
    assert header["y"] + header["height"] <= qa["y"] <= 120           # pinned under the header
    pg.fill("#quick-add input[name=name]", "added from the top")
    pg.press("#quick-add input[name=name]", "Enter")
    wait_tree(pg, "added from the top")
    assert names(store, last) == ["added from the top"]
    # clearing selection removes the bottom-bar padding again
    pg.click("#selection-bar button[aria-label='Clear selection']")
    pg.wait_for_selector("#selection-bar", state="detached")
    gap_after = pg.evaluate("""() => {
        const f = document.querySelector("form[hx-post='node/new']");
        return document.documentElement.scrollHeight - (f.getBoundingClientRect().bottom + window.scrollY);
    }""")
    assert 0 <= gap_after <= 24, gap_after


def test_selection_bar_moves_siblings(page):
    pg, store, tui, base = page
    projects = nid(store, "Projects")
    gamma = ops.create_node(store, "Gamma", projects)
    pg.click(f"#row-{projects} button[aria-label=toggle]")
    wait_tree(pg, "Gamma")
    up = pg.get_by_role("button", name="Move selected up")
    down = pg.get_by_role("button", name="Move selected down")
    rows = pg.locator("#tree li a.tn-node-name")

    pg.click(f"#row-{nid(store, 'Beta')} input[aria-label=select]")
    for arrow in (up, down):
        playwright.expect(arrow).to_have_text("")
        playwright.expect(arrow.locator("svg")).to_be_visible()
    up.click()
    playwright.expect(rows).to_have_text(["Projects", "Beta", "Alpha", "Gamma", "Inbox"])

    pg.click(f"#row-{gamma} input[aria-label=select]")
    playwright.expect(pg.get_by_text("2 selected", exact=True)).to_be_visible()
    up.click()
    playwright.expect(rows).to_have_text(["Projects", "Beta", "Gamma", "Alpha", "Inbox"])
    up.click()
    toast_has(pg, "can't move further")

    down.click()
    playwright.expect(rows).to_have_text(["Projects", "Alpha", "Beta", "Gamma", "Inbox"])
    playwright.expect(pg.get_by_text("2 selected", exact=True)).to_be_visible()
    pg.get_by_role("button", name="Undo").click()
    playwright.expect(rows).to_have_text(["Projects", "Beta", "Gamma", "Alpha", "Inbox"])
    assert names(store, projects) == ["Beta", "Gamma", "Alpha"]


def test_quick_add_keeps_focus_for_several_children(page):
    pg, store, tui, base = page
    inbox = nid(store, "Inbox")
    pg.click(f"#row-{inbox} input[aria-label=select]")
    pg.wait_for_selector("#quick-add input[placeholder='child of Inbox']")
    pg.wait_for_load_state("networkidle")
    pg.click("#quick-add input[name=name]")
    for name in ("one", "two", "three"):
        pg.keyboard.type(name)
        pg.keyboard.press("Enter")
        wait_tree(pg, name)
        pg.wait_for_function("() => document.activeElement && document.activeElement.closest('#quick-add')")
    wait_names(store, inbox, ["one", "two", "three"])


def test_quick_add_plus_button_and_no_top_level_toast(page):
    pg, store, tui, base = page
    # Adding a new top-level node should not show a toast
    pg.fill("input[placeholder='New top-level node']", "todos")
    pg.click("form:has(input[placeholder='New top-level node']) button")
    wait_tree(pg, "todos")
    assert pg.inner_text("#toast").strip() == ""

    todos = nid(store, "todos")
    # Clicking the '+' button on '#quick-add' must work on narrow/medium viewports
    # (not be intercepted by the fixed '#toast' overlay at top-right)
    for width, child_name in ((400, "buy milk"), (1000, "walk dog")):
        pg.set_viewport_size({"width": width, "height": 700})
        if not pg.is_checked(f"#row-{todos} input[aria-label=select]"):
            pg.click(f"#row-{todos} input[aria-label=select]")
        pg.wait_for_selector("#quick-add input[placeholder='child of todos']")
        pg.fill("#quick-add input[name=name]", child_name)
        pg.click("#quick-add button[aria-label='Add child']")
        wait_tree(pg, child_name)
    assert names(store, todos) == ["buy milk", "walk dog"]


def test_tristate_checkbox_shows_cancelled_x_without_reload(page):
    pg, store, tui, base = page
    inbox = nid(store, "Inbox")
    ops.add_field_def(store, "node", inbox, "done", "checkbox", allow_cancelled=True)
    pg.reload()
    cb_sel = f"#row-{inbox} input[aria-label='done']"
    pg.wait_for_selector(cb_sel)

    # unchecked -> checked
    pg.click(cb_sel)
    pg.wait_for_selector(f"{cb_sel}[data-state='checked']")
    assert pg.is_checked(cb_sel) is True

    # checked -> cancelled: DOM .checked must stay True so .tn-cancelled:checked draws the X
    pg.click(cb_sel)
    pg.wait_for_selector(f"{cb_sel}[data-state='cancelled']")
    assert pg.is_checked(cb_sel) is True
    bg = pg.eval_on_selector(cb_sel, "el => getComputedStyle(el).backgroundImage")
    assert "41%" in bg and "59%" in bg, bg

    # cancelled -> unchecked
    pg.click(cb_sel)
    pg.wait_for_selector(f"{cb_sel}[data-state='unchecked']")
    assert pg.is_checked(cb_sel) is False

    # Same tri-state cycle on the NodeDetails checkbox
    open_node(pg, store, "Inbox")
    dcb_sel = "#panel input[type='checkbox'][aria-label='done']"
    pg.click(dcb_sel)
    pg.wait_for_selector(f"{dcb_sel}[data-state='checked']")
    assert pg.is_checked(dcb_sel) is True

    pg.click(dcb_sel)
    pg.wait_for_selector(f"{dcb_sel}[data-state='cancelled']")
    assert pg.is_checked(dcb_sel) is True
    bg_details = pg.eval_on_selector(dcb_sel, "el => getComputedStyle(el).backgroundImage")
    assert "41%" in bg_details and "59%" in bg_details, bg_details

    pg.click(dcb_sel)
    pg.wait_for_selector(f"{dcb_sel}[data-state='unchecked']")
    assert pg.is_checked(dcb_sel) is False


def test_todo_type_picker_and_custom_field_delete_chips(page):
    pg, store, tui, base = page
    todo = ops.create_type(store, "Todo")
    ops.set_type_child_type(store, todo, todo)
    comp = ops.add_field_def(store, "type", todo, "Completed", "checkbox",
                             default_value="false", allow_cancelled=True)
    vote = ops.create_node(store, "Vote", type_id=todo)
    pg.reload()
    pg.wait_for_selector(f"#row-{vote}")

    # Select Vote: quick-add type picker defaults to parent's child_type (Todo)
    pg.click(f"#row-{vote} input[aria-label=select]")
    pg.wait_for_selector("#quick-add select[aria-label='type for new child']")
    assert pg.input_value("#quick-add select[aria-label='type for new child']") == str(todo)

    # Add a default child (Todo) -> gets checkbox
    pg.fill("#quick-add input[name=name]", "Do task")
    pg.click("#quick-add button[aria-label='Add child']")
    wait_tree(pg, "Do task")
    do_task = row_id(pg, store, "Do task")
    assert pg.query_selector(f"#row-{do_task} input[aria-label='Completed']") is not None

    # Switch type picker to Node -> add a plain note without checkbox
    pg.select_option("#quick-add select[aria-label='type for new child']", "1")
    pg.fill("#quick-add input[name=name]", "Polling hours")
    pg.click("#quick-add button[aria-label='Add child']")
    wait_tree(pg, "Polling hours")
    note_id = row_id(pg, store, "Polling hours")
    assert pg.query_selector(f"#row-{note_id} input[aria-label='Completed']") is None

    # Add another Todo child and check it so one is unchecked and one is checked
    pg.select_option("#quick-add select[aria-label='type for new child']", str(todo))
    pg.fill("#quick-add input[name=name]", "Checked task")
    pg.click("#quick-add button[aria-label='Add child']")
    wait_tree(pg, "Checked task")
    checked_id = row_id(pg, store, "Checked task")
    pg.click(f"#row-{checked_id} input[aria-label='Completed']")
    pg.wait_for_selector(f"#row-{checked_id} input[aria-label='Completed'][data-state='checked']")

    # Select both Todo children and change type to Node:
    # - unchecked 'Do task' loses its checkbox cleanly (default 'false' dropped)
    # - checked 'Checked task' preserves Completed as custom field, shown as delete chip
    pg.click("#selection-bar button[aria-label='Clear selection']")
    pg.click(f"#row-{do_task} input[aria-label=select]")
    pg.click(f"#row-{checked_id} input[aria-label=select]")
    pg.select_option("#selection-bar select[aria-label='type for selected']", "1")
    pg.click("#selection-bar button[aria-label='Set type']")
    pg.wait_for_selector(f"#row-{do_task} input[aria-label='Completed']", state="detached")
    pg.wait_for_selector("#selection-bar [data-custom-fields-bar] button[aria-label='Delete field Completed']")

    # Click the Completed delete chip (accept confirm) -> removes remaining custom checkbox
    pg.once("dialog", lambda d: d.accept())
    pg.click("#selection-bar [data-custom-fields-bar] button[aria-label='Delete field Completed']")
    pg.wait_for_selector(f"#row-{checked_id} input[aria-label='Completed']", state="detached")
    wait_until(lambda: (store.sync(), ops.node_fields(store, do_task) == []
                                     and ops.node_fields(store, checked_id) == [])[1])


def test_no_horizontal_scroll(page):
    pg, store, tui, base = page
    for width in (1300, 800, 400):
        pg.set_viewport_size({"width": width, "height": 700})
        pg.click(f"#row-{nid(store, 'Inbox')} input[aria-label=select]")
        pg.wait_for_selector("#quick-add")
        assert pg.query_selector("#quick-add").inner_text().strip() == ""   # no text, just input + icon
        assert pg.query_selector("#quick-add button svg") is not None
        overflow = pg.evaluate("() => document.documentElement.scrollWidth - document.documentElement.clientWidth")
        assert overflow <= 0, (width, overflow)
        pg.click("#selection-bar button[aria-label='Clear selection']")
        pg.wait_for_selector("#quick-add", state="detached")


def test_ticking_boxes_does_not_redraw_or_move_the_tree(page):
    pg, store, tui, base = page
    with store.action("many"):
        for i in range(80):
            ops.create_node(store, f"row {i:02}")
    pg.set_viewport_size({"width": 1100, "height": 600})
    pg.reload()
    pg.wait_for_selector("#tree a:has-text('row 79')")
    pg.evaluate("() => window.scrollTo(0, 900)")
    pg.wait_for_load_state("networkidle")
    full_reloads = []
    pg.on("request", lambda r: full_reloads.append(r.url) if r.url.endswith("/home") else None)
    a, b = nid(store, "row 46"), nid(store, "row 44")       # both on screen
    pg.evaluate(f"() => {{ window.tnMark = document.querySelector('#row-{b}'); }}")
    before = {
        "y": pg.eval_on_selector(f"#row-{b}", "e => e.getBoundingClientRect().top"),
        "scroll": pg.evaluate("() => window.scrollY"),
    }
    for target, expect in ((a, "1 selected"), (b, "2 selected"), (a, "1 selected")):
        pg.click(f"#row-{target} input[aria-label=select]")
        pg.wait_for_selector(f"#selection-bar:has-text('{expect}')")
        assert pg.evaluate(f"() => window.tnMark === document.querySelector('#row-{b}')")  # not redrawn
        assert pg.eval_on_selector(f"#row-{b}", "e => e.getBoundingClientRect().top") == before["y"]
        assert pg.evaluate("() => window.scrollY") == before["scroll"]
    assert "bg-secondary/25" in pg.get_attribute(f"#row-{b}", "class")         # highlight kept
    assert "bg-secondary/25" not in (pg.get_attribute(f"#row-{a}", "class") or "")
    assert pg.query_selector("#quick-add") is not None                         # exactly one selected
    assert full_reloads == []


def test_ticking_boxes_never_scrolls_to_the_last_opened_node(page):
    pg, store, tui, base = page
    with store.action("many"):
        for i in range(80):
            ops.create_node(store, f"row {i:02}")
    pg.set_viewport_size({"width": 1100, "height": 600})
    pg.reload()
    pg.wait_for_selector("#tree a:has-text('row 79')")
    open_node(pg, store, "row 05")                       # becomes the "current" node
    to_tree(pg)
    pg.wait_for_selector("#tree .tn-current")
    pg.evaluate("() => window.scrollTo(0, 1000)")      # current node is now far off screen
    pg.wait_for_load_state("networkidle")
    y0 = pg.evaluate("() => window.scrollY")
    for n in ("row 60", "row 62", "row 64", "row 62"):
        pg.click(f"#row-{nid(store, n)} input[aria-label=select]")
        pg.wait_for_load_state("networkidle")
        assert pg.evaluate("() => window.scrollY") == y0, n
    pg.click("#selection-bar button[aria-label='Clear selection']")   # a full refresh: still no jump
    pg.wait_for_selector("#selection-bar", state="detached")
    pg.wait_for_load_state("networkidle")
    assert abs(pg.evaluate("() => window.scrollY") - y0) < 2
    # navigating back to the tree still brings the current node into view
    open_node(pg, store, "row 70")
    pg.evaluate("() => window.scrollTo(0, 0)")
    to_tree(pg)
    pg.wait_for_function("() => { const r = document.querySelector('#tree .tn-current').getBoundingClientRect();"
                         " return r.top > 0 && r.bottom < window.innerHeight; }")


def test_markdown_notes_preview_and_edit_toggle(page):
    pg, store, tui, base = page
    n = ops.create_node(tui, "Doc", notes="# Hello\n\n**world**")
    pg.reload()
    pg.wait_for_selector(f"#row-{n}")
    open_node(pg, store, "Doc")
    # Rendered Markdown preview is visible; edit textarea is hidden
    pg.wait_for_selector("[data-notes-preview] h1:has-text('Hello')")
    assert pg.is_visible("[data-notes-preview]")
    assert not pg.is_visible("#panel textarea[aria-label=notes]")
    # Toggle to Edit, update, and save -> refreshed panel shows new rendered Markdown
    pg.click("[data-notes-toggle]")
    assert pg.is_visible("#panel textarea[aria-label=notes]")
    pg.fill("#panel textarea[aria-label=notes]", "## Updated\n\n- bullet")
    pg.click("#panel button:has-text('Save notes')")
    toast_has(pg, "notes saved")
    pg.wait_for_selector("[data-notes-preview] h2:has-text('Updated')")
    assert pg.is_visible("[data-notes-preview]")
    assert not pg.is_visible("#panel textarea[aria-label=notes]")


def test_wikilink_navigation_and_backlinks_in_browser(page):
    pg, store, tui, base = page
    p = nid(store, "Projects")
    a = nid(store, "Alpha")
    b = nid(store, "Beta")
    ops.set_notes(tui, a, "# Alpha\n\nCheck [[../Beta#Details|Beta Details]] and [[Missing]].")
    ops.set_notes(tui, b, "# Beta\n\n## Details\n\nFound via wiki link!")
    pg.reload()
    pg.click(f"#row-{p} button[aria-label=toggle]")
    wait_tree(pg, "Alpha")
    open_node(pg, store, "Alpha")
    pg.wait_for_selector("a.tn-wikilink:has-text('Beta Details')")
    assert pg.is_visible("span.tn-wikilink-broken:has-text('Missing')")
    # Click resolved wiki link -> navigates to Beta via HTMX
    pg.click("a.tn-wikilink:has-text('Beta Details')")
    pg.wait_for_selector("[data-notes-preview] h2:has-text('Details')")
    assert pg.input_value("#panel input[aria-label=name]") == "Beta"
    # Beta shows Backlinks section pointing back to Alpha; clicking navigates to Alpha
    pg.wait_for_selector("[data-backlinks] a:has-text('Alpha')")
    pg.click("[data-backlinks] a:has-text('Alpha')")
    pg.wait_for_selector("[data-notes-preview] h1:has-text('Alpha')")
    assert pg.input_value("#panel input[aria-label=name]") == "Alpha"


def test_copy_path_buttons(page):
    pg, store, tui, base = page
    pg.context.grant_permissions(["clipboard-read", "clipboard-write"], origin=base)
    p = nid(store, "Projects")
    a = nid(store, "Alpha")
    pg.click(f"#row-{p} button[aria-label=toggle]")
    wait_tree(pg, "Alpha")

    # 1. Selection bar copy-path button (single selected node)
    pg.click(f"#row-{a} input[aria-label=select]")
    pg.wait_for_selector("#selection-bar button[aria-label='Copy path']")
    pg.click("#selection-bar button[aria-label='Copy path']")
    toast_has(pg, "Copied path: Projects/Alpha")
    assert pg.evaluate("() => navigator.clipboard.readText()") == "Projects/Alpha"

    # 2. Hoist bar copy-path button
    pg.click("#selection-bar button[aria-label='Zoom into Alpha']")
    pg.wait_for_selector("button[aria-label='Zoom out']")
    pg.evaluate("() => navigator.clipboard.writeText('')")
    pg.click("#panel button[aria-label='Copy path']")
    toast_has(pg, "Copied path: Projects/Alpha")
    assert pg.evaluate("() => navigator.clipboard.readText()") == "Projects/Alpha"

    # 3. Node details header copy-path button
    pg.click(".breadcrumbs a:has-text('Alpha')")
    pg.wait_for_selector("#panel input[aria-label=name]")
    pg.evaluate("() => navigator.clipboard.writeText('')")
    pg.click("#panel button[aria-label='Copy path']")
    toast_has(pg, "Copied path: Projects/Alpha")
    assert pg.evaluate("() => navigator.clipboard.readText()") == "Projects/Alpha"


def test_paste_outline_siblings_checkboxes_and_clipboard(page):
    pg, store, tui, base = page
    pg.context.grant_permissions(["clipboard-read", "clipboard-write"], origin=base)
    p = nid(store, "Projects")
    a = nid(store, "Alpha")
    pg.click(f"#row-{p} button[aria-label=toggle]")
    wait_tree(pg, "Alpha")

    # Select Alpha, open Paste bar, read from clipboard, paste as siblings below
    pg.click(f"#row-{a} input[aria-label=select]")
    pg.click("button:has-text('Paste')")
    pg.wait_for_selector("[data-paste-outline-bar]")
    pg.evaluate("() => navigator.clipboard.writeText('[ ] Open item\\n[X] Done item\\n[C] Dropped item\\n')")
    pg.click("[data-paste-read-clipboard]")
    pg.click("[data-paste-where='below']")
    pg.click("[data-paste-outline-bar] button[type='submit']")
    toast_has(pg, "pasted 3 top-level node(s)")
    wait_tree(pg, "Open item")

    store.sync()
    kids = store.index.children(p)
    names = [store.index.get(i).name for i in kids]
    idx_a = names.index("Alpha")
    assert names[idx_a : idx_a + 4] == ["Alpha", "Open item", "Done item", "Dropped item"]
    assert ops.checkbox_states(store, kids[idx_a + 1])[0][1] is False
    assert ops.checkbox_states(store, kids[idx_a + 2])[0][1] is True
    assert ops.checkbox_states(store, kids[idx_a + 3])[0][1] == "cancelled"

    # Paste as sibling above Alpha
    pg.click("button:has-text('Paste')")
    pg.wait_for_selector("[data-paste-outline-bar]")
    pg.fill("[data-paste-outline-bar] textarea", "Before Alpha\n")
    pg.click("[data-paste-where='above']")
    pg.click("[data-paste-outline-bar] button[type='submit']")
    toast_has(pg, "pasted 1 top-level node(s)")
    wait_tree(pg, "Before Alpha")

    store.sync()
    names2 = [store.index.get(i).name for i in store.index.children(p)]
    assert names2.index("Before Alpha") + 1 == names2.index("Alpha")


def test_hoist_and_wrap_persisted_in_url_across_reload_and_back(page):
    pg, store, tui, base = page
    p = nid(store, "Projects")
    # This test is about a user whose default is "no wrap" (Settings page)
    pg.evaluate("() => localStorage.setItem('tn:settings', JSON.stringify({ wrapByDefault: false }))")
    pg.goto(f"{base}/")
    pg.wait_for_selector("#tree li")
    assert pg.query_selector("#tree ul.tn-wrap") is None

    # Toggle wrap on -> URL gains ?wrap=1 and survives a full browser reload
    pg.click("button[aria-label='Toggle word wrap']")
    pg.wait_for_selector("#tree ul.tn-wrap")
    assert pg.url.endswith("?wrap=1")
    pg.reload()
    pg.wait_for_selector("#tree ul.tn-wrap")
    assert pg.url.endswith("?wrap=1")

    # Hoist into Projects -> URL becomes /home?hoist=<id>&wrap=1 and survives reload
    pg.click(f"#row-{p} input[aria-label=select]")
    pg.wait_for_selector("#selection-bar button[aria-label='Zoom into Projects']")
    pg.click("#selection-bar button[aria-label='Zoom into Projects']")
    pg.wait_for_selector("button[aria-label='Zoom out']")
    assert pg.url == f"{base}/home?hoist={p}&wrap=1"
    assert pg.query_selector("#tree ul.tn-wrap") is not None
    assert pg.query_selector("#tree a:has-text('Inbox')") is None

    # Full reload keeps both hoist and wrap
    pg.reload()
    pg.wait_for_selector("button[aria-label='Zoom out']")
    assert pg.query_selector("#tree ul.tn-wrap") is not None
    assert pg.query_selector("#tree a:has-text('Alpha')") is not None
    assert pg.query_selector("#tree a:has-text('Inbox')") is None

    # Browser Back unhoists while keeping wrap=1 from the previous URL
    pg.go_back()
    pg.wait_for_selector("button[aria-label='Zoom out']", state="detached")
    wait_tree(pg, "Inbox")
    assert pg.query_selector("#tree ul.tn-wrap") is not None

    # Browser Forward re-hoists with wrap=1
    pg.go_forward()
    pg.wait_for_selector("button[aria-label='Zoom out']")
    assert pg.url == f"{base}/home?hoist={p}&wrap=1"
    assert pg.query_selector("#tree ul.tn-wrap") is not None

    # Toggle wrap off while hoisted -> URL drops wrap=1, keeps hoist=<id>
    pg.click("button[aria-label='Toggle word wrap']")
    pg.wait_for_selector("#tree ul.tn-wrap", state="detached")
    assert pg.url == f"{base}/home?hoist={p}"
    pg.reload()
    pg.wait_for_selector("button[aria-label='Zoom out']")
    assert pg.query_selector("#tree ul.tn-wrap") is None

    # Zoom out -> URL drops hoist, returns to /home
    pg.click("button[aria-label='Zoom out']")
    pg.wait_for_selector("button[aria-label='Zoom out']", state="detached")
    wait_tree(pg, "Inbox")
    assert pg.url == f"{base}/home"


def _notes(store, name):
    store.sync()
    return store.get("node", nid(store, name))["notes"]


def _editor_path(pg):
    return pg.inner_text("[data-notes-editor] [data-notes-path]")


def test_notes_editor_keyboard_loop(page):
    """Like the TUI: move with ↓/j, Enter opens the full-screen editor,
    Alt+↓ saves and edits the next node, Ctrl+S saves, Esc closes."""
    pg, store, tui, base = page
    for n in ("NA", "NB", "NC"):
        ops.create_node(store, n)
    pg.reload()
    pg.wait_for_selector("#tree a:has-text('NC')")
    pg.click("body", position={"x": 5, "y": 5})  # focus the page, not a control
    rows = pg.eval_on_selector_all("#tree li[id^=row-]", "els => els.map(e => e.innerText.trim())")
    start = next(i for i, r in enumerate(rows) if r.startswith("NA"))
    for _ in range(start + 1):
        pg.keyboard.press("ArrowDown")
    assert "NA" in pg.inner_text("#tree .tn-current")

    pg.keyboard.press("Enter")
    pg.wait_for_selector("[data-notes-editor]")
    assert _editor_path(pg).endswith("NA")
    pg.keyboard.type("notes for A")
    pg.wait_for_selector("[data-notes-dirty]")
    pg.keyboard.press("Alt+ArrowDown")                       # save + next
    pg.wait_for_function("() => document.querySelector('[data-notes-path]').innerText.endsWith('NB')")
    assert pg.query_selector("[data-notes-dirty]") is None
    pg.keyboard.type("notes for B")
    pg.keyboard.press("Control+s")                           # save, stay in the editor
    pg.wait_for_function("() => !document.querySelector('[data-notes-dirty]')")
    assert pg.query_selector("[data-notes-editor]")
    pg.keyboard.press("Escape")                              # close (nothing unsaved: no question)
    pg.wait_for_selector("[data-notes-editor]", state="detached")
    wait_until(lambda: _notes(store, "NA") == "notes for A" and _notes(store, "NB") == "notes for B")
    assert "NB" in pg.inner_text("#tree .tn-current")         # back on the last node edited
    assert pg.get_attribute(f"#row-{nid(store, 'NA')} [aria-label='Edit notes']", "data-has-notes") == "1"

    pg.keyboard.press("j")
    assert "NC" in pg.inner_text("#tree .tn-current")
    pg.keyboard.press("e")
    pg.wait_for_selector("[data-notes-editor]")
    pg.keyboard.type("throw away")
    pg.keyboard.press("Escape")                              # confirm() is accepted by the fixture
    pg.wait_for_selector("[data-notes-editor]", state="detached")
    assert _notes(store, "NC") == ""


def test_notes_editor_on_a_phone(page):
    """Phone width: the row's notes icon opens the editor in one tap; the
    header's icon buttons fit; ▶ saves and steps; ✓ saves; ↗ opens the node."""
    pg, store, tui, base = page
    a = ops.create_node(store, "PA")
    ops.create_node(store, "PB")
    ops.set_notes(store, a, "# Title\nexisting")
    pg.set_viewport_size({"width": 390, "height": 760})
    pg.reload()
    pg.wait_for_selector("#tree a:has-text('PB')")
    pg.click(f"#row-{nid(store, 'PA')} [aria-label='Edit notes']")
    pg.wait_for_selector("[data-notes-editor]")
    assert pg.input_value("[data-notes-editor] textarea") == "# Title\nexisting"
    for label in ("Previous node", "Next node", "Show in tree", "Open node", "Preview", "Outline", "Close", "Save"):
        box = pg.query_selector(f"[data-notes-editor] [aria-label='{label}']").bounding_box()
        assert box and box["x"] >= 0 and box["x"] + box["width"] <= 390, label

    pg.fill("[data-notes-editor] textarea", "# Title\nedited on the phone")
    pg.click("[data-notes-editor] [aria-label='Next node']")
    pg.wait_for_function("() => document.querySelector('[data-notes-path]').innerText.endsWith('PB')")
    wait_until(lambda: _notes(store, "PA") == "# Title\nedited on the phone")
    pg.fill("[data-notes-editor] textarea", "b notes")
    pg.click("[data-notes-editor] [aria-label='Save']")       # saves, stays open
    wait_until(lambda: _notes(store, "PB") == "b notes")
    assert pg.query_selector("[data-notes-editor]")
    pg.click("[data-notes-editor] [aria-label='Show in tree']")
    pg.wait_for_selector("[data-notes-editor]", state="detached")
    assert "PB" in pg.inner_text("#tree .tn-current")

    pg.click(f"#row-{nid(store, 'PB')} [aria-label='Edit notes']")
    pg.click("[data-notes-editor] [aria-label='Open node']")
    pg.wait_for_selector("#panel input[aria-label=name][value='PB']")


def test_notes_editor_from_details_page_with_outline(page):
    pg, store, tui, base = page
    n = ops.create_node(store, "Doc")
    ops.set_notes(store, n, "# One\ntext\n\n## Two\nmore\n" + "filler\n" * 80 + "## Three\nend")
    pg.reload()
    open_node(pg, store, "Doc")
    pg.click("[data-notes-fullscreen]")
    pg.wait_for_selector("[data-notes-editor]")
    pg.click("[data-notes-editor] [aria-label='Outline']")
    pg.wait_for_selector("[data-notes-outline] button:has-text('Three')")
    pg.click("[data-notes-outline] button:has-text('Three')")
    sel = pg.eval_on_selector("[data-notes-editor] textarea", "t => t.value.slice(t.selectionStart, t.selectionStart + 9)")
    assert sel == "## Three\n"
    assert pg.eval_on_selector("[data-notes-editor] textarea", "t => t.scrollTop") > 0
    pg.click("[data-notes-editor] [aria-label='Preview']")
    pg.wait_for_selector("[data-notes-editor-preview] h2:has-text('Two')")
    pg.click("[data-notes-editor] [aria-label='Close']")
    pg.wait_for_selector("[data-notes-editor]", state="detached")
    assert pg.query_selector("#panel input[aria-label=name][value='Doc']")

    # from the node's page, "show in tree" opens the tree on that node
    pg.click("[data-notes-fullscreen]")
    pg.click("[data-notes-editor] [aria-label='Show in tree']")
    pg.wait_for_selector("#tree .tn-current")
    assert "Doc" in pg.inner_text("#tree .tn-current")


def test_notes_links_open_in_new_tabs(page):
    """Ctrl/Cmd-click (or middle-click) on the notes buttons and on the
    editor's open-node / show-in-tree buttons opens them in a new tab."""
    pg, store, tui, base = page
    n = ops.create_node(store, "TabNode")
    ops.set_notes(store, n, "tab notes")
    pg.reload()
    pg.wait_for_selector("#tree a:has-text('TabNode')")
    row_btn = f"#row-{n} a[aria-label='Edit notes']"
    assert pg.get_attribute(row_btn, "href") == f"node/{n}/edit"

    with pg.context.expect_page() as info:
        pg.click(row_btn, modifiers=["Control"])
    tab = info.value
    tab.wait_for_selector("[data-notes-editor]")              # opens straight into the editor
    assert tab.inner_text("[data-notes-path]").endswith("TabNode")
    assert tab.input_value("[data-notes-editor] textarea") == "tab notes"
    assert pg.query_selector("[data-notes-editor]") is None   # this tab is unchanged

    # in the editor, open-node and show-in-tree are links too
    assert tab.get_attribute("[data-notes-editor] a[aria-label='Open node']", "href") == f"node/{n}"
    assert tab.get_attribute("[data-notes-editor] a[aria-label='Show in tree']", "href") == f"home?reveal={n}"
    with tab.context.expect_page() as info2:
        tab.click("[data-notes-editor] a[aria-label='Open node']", modifiers=["Control"])
    info2.value.wait_for_selector("#panel input[aria-label=name][value='TabNode']")
    assert tab.query_selector("[data-notes-editor]")          # the editor stays open here
    with tab.context.expect_page() as info3:
        tab.click("[data-notes-editor] a[aria-label='Show in tree']", modifiers=["Control"])
    info3.value.wait_for_selector(f"#row-{n}.tn-current")

    assert tab.url.endswith(f"/node/{n}/edit")
    # opened from its URL, closing goes to the tree (and leaves the editor's URL)
    tab.keyboard.press("Escape")
    tab.wait_for_selector("[data-notes-editor]", state="detached")
    tab.wait_for_selector(f"#row-{n}.tn-current")
    assert "/edit" not in tab.url

    # the node page's full-screen button is a link too
    open_node(pg, store, "TabNode")
    assert pg.get_attribute("[data-notes-fullscreen]", "href") == f"node/{n}/edit"


def test_notes_editor_url_and_back_button(page):
    """The full-screen notes editor has its own URL (node/ID/edit, kept in
    step by ◀ ▶) and the browser's Back button closes it, back on the page it
    was opened from; unsaved changes are saved first. Old
    home?reveal=ID&notes=1 links still open it."""
    pg, store, tui, base = page
    a = ops.create_node(store, "BackA", notes="a notes")
    b = ops.create_node(store, "BackB")
    pg.reload()
    pg.wait_for_selector("#tree a:has-text('BackB')")
    home_url = pg.url

    # from the tree
    pg.click(f"#row-{a} a[aria-label='Edit notes']")
    pg.wait_for_selector("[data-notes-editor]")
    assert pg.url.endswith(f"/node/{a}/edit")
    pg.click("[data-notes-editor] [aria-label='Next node']")
    pg.wait_for_function(f"() => location.pathname.endsWith('/node/{b}/edit')")
    pg.go_back()
    pg.wait_for_selector("[data-notes-editor]", state="detached")
    assert pg.url == home_url
    pg.wait_for_selector(f"#row-{b}.tn-current")      # the last node edited is current
    pg.go_forward()                                    # forward reopens it
    pg.wait_for_selector("[data-notes-editor]")
    assert pg.inner_text("[data-notes-path]").endswith("BackB")
    pg.keyboard.press("Escape")
    pg.wait_for_selector("[data-notes-editor]", state="detached")

    # from a node page: Back returns to that page, saving unsaved changes
    open_node(pg, store, "BackA")
    node_url = pg.url
    pg.click("[data-notes-fullscreen]")
    pg.wait_for_selector("[data-notes-editor]")
    pg.fill("[data-notes-editor] textarea", "changed")
    pg.go_back()
    wait_until(lambda: (store.sync(), store.get("node", a)["notes"] == "changed")[1])
    pg.wait_for_selector("[data-notes-editor]", state="detached")
    pg.wait_for_function(f"() => location.href === {node_url!r}")
    pg.wait_for_selector("#panel input[aria-label=name][value='BackA']")

    # direct and old-style links open the editor
    pg.goto(f"{base}/node/{b}/edit")
    pg.wait_for_selector("[data-notes-editor]")
    assert pg.inner_text("[data-notes-path]").endswith("BackB")
    pg.goto(f"{base}/home?reveal={a}&notes=1")
    pg.wait_for_selector("[data-notes-editor]")
    assert pg.url.endswith(f"/node/{a}/edit")


def test_settings_page_word_wrap_default(page):
    """Word wrap is on by default; the Settings page (linked from Import,
    Export & Maintenance) turns the default off, and it sticks across reloads."""
    pg, store, tui, base = page
    pg.wait_for_selector("#tree ul.tn-wrap")                  # on by default
    assert "wrap=" not in pg.url

    pg.click("button[aria-label='Tools']")
    assert pg.get_attribute("[data-open-settings]", "href") == "settings"
    pg.click("[data-open-settings]")
    pg.wait_for_selector("[data-settings]")
    assert pg.url.endswith("/settings")
    assert pg.is_checked("[data-setting-wrap]")
    pg.click("[data-setting-wrap]")
    assert not pg.is_checked("[data-setting-wrap]")

    pg.goto(f"{base}/")
    pg.wait_for_selector("#tree li")
    assert pg.query_selector("#tree ul.tn-wrap") is None      # new default applies
    pg.goto(f"{base}/settings")
    pg.wait_for_selector("[data-settings]")
    assert not pg.is_checked("[data-setting-wrap]")           # remembered
    pg.click("[data-setting-wrap]")
    pg.goto(f"{base}/")
    pg.wait_for_selector("#tree ul.tn-wrap")
    # the tree's wrap button overrides it for this view, recorded in the URL
    pg.click("button[aria-label='Toggle word wrap']")
    pg.wait_for_selector("#tree ul.tn-wrap", state="detached")
    assert pg.url.endswith("?wrap=0")
    pg.reload()
    pg.wait_for_selector("#tree li")
    assert pg.query_selector("#tree ul.tn-wrap") is None

    # Drag-and-drop setting: on by default, turning it off disables row/link dragging
    # so users can highlight and copy text directly from tree rows without opening the node
    assert pg.get_attribute("#tree li", "draggable") == "true"
    pg.goto(f"{base}/settings")
    pg.wait_for_selector("[data-settings]")
    assert pg.is_checked("[data-setting-drag-drop]")
    pg.click("[data-setting-drag-drop]")
    assert not pg.is_checked("[data-setting-drag-drop]")
    pg.goto(f"{base}/")
    pg.wait_for_selector("#tree li")
    assert pg.get_attribute("#tree li", "draggable") == "false"
    assert pg.get_attribute("#tree li a.tn-node-name", "draggable") == "false"
    box = pg.locator("#tree li a.tn-node-name").first.bounding_box()
    assert box is not None
    pg.mouse.move(box["x"] + 2, box["y"] + box["height"] / 2)
    pg.mouse.down()
    pg.mouse.move(box["x"] + min(box["width"] - 2, 60), box["y"] + box["height"] / 2, steps=5)
    pg.mouse.up()
    selected = pg.evaluate("window.getSelection().toString()")
    assert len(selected) > 0
    assert "/node/" not in pg.url  # highlighting text did not navigate into the node
    # remembered across reload
    pg.reload()
    pg.wait_for_selector("#tree li")
    assert pg.get_attribute("#tree li", "draggable") == "false"

    # Favourite voice readout appears as a chip above the main tree
    pg.click("button[aria-label='Voice readouts']")
    pg.wait_for_selector("[data-voice-config]")
    pg.fill("input[aria-label='New voice readout name']", "Daily Brief")
    pg.fill("textarea[aria-label='New voice readout query']", "is:root")
    pg.click("[data-voice-add-form] button:has-text('Save readout')")
    pg.wait_for_selector("[data-voice-row='Daily Brief']")
    pg.click("[data-voice-row='Daily Brief'] [data-voice-pin]")
    pg.click("button:has-text('← Tree')")
    pg.wait_for_selector("[data-pinned-voice]")
    chip_text = pg.locator("[data-pinned-voice]").first.inner_text()
    assert "Daily Brief" in chip_text


def test_word_wrap_flows_notes_icon_and_tags_with_the_name(page):
    """In word-wrap mode the notes icon and #tags follow the name's last
    word on the same wrapping line, not in a separate column beside it."""
    pg, store, tui, base = page
    long = "A rather long node name that certainly needs several lines on a phone screen to show fully"
    n = ops.create_node(store, long)
    ops.set_notes(store, n, "some notes")
    ops.add_manual_tags(store, [n], ["flowtag"])
    pg.set_viewport_size({"width": 390, "height": 760})
    pg.reload()
    pg.wait_for_selector("#tree ul.tn-wrap")                    # wrap is on by default
    name = pg.locator(f"#row-{n} a.tn-node-name").bounding_box()
    icon = pg.locator(f"#row-{n} [aria-label='Edit notes']").bounding_box()
    tag = pg.locator(f"#row-{n} button:has-text('#flowtag')").bounding_box()
    assert name["height"] > 30                                  # the name really wraps
    for b in (icon, tag):
        # on the name's last line (bottom band), not beside the whole name block
        assert b["y"] >= name["y"] + name["height"] - 24, (b, name)

    # without wrap: still one line, name cut off with the icon and tag after it
    pg.click("button[aria-label='Toggle word wrap']")
    pg.wait_for_selector("#tree ul.tn-wrap", state="detached")
    name = pg.locator(f"#row-{n} a.tn-node-name").bounding_box()
    icon = pg.locator(f"#row-{n} [aria-label='Edit notes']").bounding_box()
    assert name["height"] < 30 and abs(icon["y"] - name["y"]) < 12


def test_pinned_search_shortcuts_sync_and_full_page(page):
    """Pin a saved search: a chip with its match count appears above the tree
    on every device (stored in SQLite, synced); it opens a full results page
    whose notes editor steps through the results; counts stay live."""
    pg, store, tui, base = page
    a = ops.create_node(store, "Task one #todo")
    ops.create_node(store, "Task two #todo")
    ops.create_node(store, "Not a match")
    sid = ops.save_search(store, "Todo", "#todo")
    pg.reload()
    pg.wait_for_selector("#tree a:has-text('Task two')")
    assert pg.query_selector("[data-pinned-searches]") is None

    pg.click("button[aria-label='Bookmarks']")
    pg.click("button[aria-label='Pin Todo']")
    wait_until(lambda: (store.sync(), store.get("saved_search", sid)["pinned"] == 1)[1])

    pg.click("button[aria-label='Tree']")
    chip = f"[data-pinned-search='{sid}']"
    pg.wait_for_selector(chip)
    assert "Todo" in pg.inner_text(chip) and "2" in pg.inner_text(chip)
    assert pg.get_attribute(chip, "href") == f"search?id={sid}"

    # another device sees the same pin
    other = pg.context.browser.new_context()
    pg2 = other.new_page()
    pg2.goto(f"{base}/")
    pg2.wait_for_selector(chip)

    # the chip opens the full results page
    pg.click(chip)
    pg.wait_for_selector("[data-search-page]")
    assert pg.url.endswith(f"/search?id={sid}")
    assert pg.inner_text("[data-search-title]") == "Todo"
    assert pg.inner_text("[data-search-count]") == "2 matches"
    pg.click(f"[data-result='{a}'] a[aria-label='Edit notes']")
    pg.wait_for_selector("[data-notes-editor]")
    pg.click("[data-notes-editor] [aria-label='Next node']")      # steps through the results
    pg.wait_for_function("() => document.querySelector('[data-notes-path]').innerText.endsWith('Task two #todo')")
    pg.keyboard.press("Escape")
    pg.wait_for_selector("[data-notes-editor]", state="detached")

    # live: a new match from the TUI shows up
    ops.create_node(tui, "Task three #todo")
    pg.wait_for_function("() => document.querySelector('[data-search-count]').innerText === '3 matches'")

    # unpin from the page: the chip goes, on the other device too
    pg.click("[data-pin-search]")
    wait_until(lambda: (store.sync(), store.get("saved_search", sid)["pinned"] == 0)[1])
    pg2.wait_for_selector(chip, state="detached", timeout=10000)
    other.close()

    # any query can open as a full page from the search box
    pg.fill("#search", "?#todo")
    pg.click("[data-open-search-page]")
    pg.wait_for_selector("[data-search-page]")
    assert "/search?q=" in pg.url
    assert pg.inner_text("[data-search-count]") == "3 matches"
    assert pg.query_selector("[data-save-search]")              # unsaved query: can be saved


def test_pinned_search_tree_view_mode(page):
    """Per-saved-search List/Tree toggle in Bookmarks -> Saved Searches controls
    whether the pinned chip opens search?id= (flat list) or filters the tree."""
    pg, store, _tui, base = page
    parent = ops.create_node(store, "Work")
    ops.create_node(store, "Report #todo", parent)
    ops.create_node(store, "Unrelated")
    sid = ops.save_search(store, "Todo", "#todo")
    ops.set_search_pinned(store, sid, True)
    pg.reload()

    chip = f"[data-pinned-search='{sid}']"
    pg.wait_for_selector(chip)
    assert pg.get_attribute(chip, "data-pinned-search-view") == "list"
    assert pg.get_attribute(chip, "href") == f"search?id={sid}"

    # toggle to Tree in Bookmarks -> Saved Searches
    pg.click("button[aria-label='Bookmarks']")
    toggle = "button[aria-label='Switch Todo to tree view']"
    pg.wait_for_selector(toggle)
    assert pg.inner_text(toggle).strip() == "List"
    pg.click(toggle)
    wait_until(lambda: (store.sync(), store.get("saved_search", sid)["view_mode"] == "tree")[1])
    pg.wait_for_selector("button[aria-label='Switch Todo to list view']")
    assert pg.inner_text("button[aria-label='Switch Todo to list view']").strip() == "Tree"

    # another device sees the tree-mode chip too
    other = pg.context.browser.new_context()
    pg2 = other.new_page()
    pg2.goto(f"{base}/")
    pg2.wait_for_selector(f"{chip}[data-pinned-search-view='tree']")
    other.close()

    # back to tree: chip now filters the tree in place and clicking again clears it
    pg.click("button[aria-label='Tree']")
    pg.wait_for_selector(f"{chip}[data-pinned-search-view='tree']")
    assert "home?filter=" in (pg.get_attribute(chip, "href") or "")
    pg.click(chip)
    pg.wait_for_selector("[data-tree-filter-bar]")
    assert pg.query_selector("[data-search-page]") is None
    assert "filter=" in pg.url
    pg.wait_for_selector("#tree a:has-text('Report #todo')")
    assert pg.query_selector("#tree a:has-text('Unrelated')") is None
    assert pg.get_attribute(chip, "aria-current") == "true"

    # clicking active tree-mode chip clears the filter
    pg.click(chip)
    pg.wait_for_selector("[data-tree-filter-bar]", state="detached")
    pg.wait_for_selector("#tree a:has-text('Unrelated')")

    # creating a new saved search with Tree selected in Bookmarks -> Saved Searches
    pg.click("button[aria-label='Bookmarks']")
    pg.fill("input[aria-label='New saved search name']", "WorkTree")
    pg.fill("textarea[aria-label='New saved search query']", "name:Report")
    pg.select_option("[data-new-search-view-mode]", "tree")
    pg.click("button:has-text('Save search')")
    wait_until(lambda: (store.sync(), store.read_one("SELECT view_mode FROM saved_search WHERE name = 'WorkTree'"))[1] == {"view_mode": "tree"})


def test_focus_fullscreen_mode(page):
    """Top-toolbar icon toggles full-screen mode: keeps top toolbar, hides
    favourites chips, the select-by-query row, and the active filter box while
    keeping the tree filtered and full-width."""
    pg, store, _tui, _base = page
    parent = ops.create_node(store, "Work")
    ops.create_node(store, "Task #todo", parent)
    ops.create_node(store, "Other")
    sid = ops.save_search(store, "Todo", "#todo", view_mode="tree")
    ops.set_search_pinned(store, sid, True)
    pg.reload()

    # Apply the tree-mode pinned chip so favourites, tree toolbar, and filter box are all visible
    chip = f"[data-pinned-search='{sid}']"
    pg.wait_for_selector(chip)
    pg.click(chip)
    pg.wait_for_selector("[data-tree-filter-bar]")
    assert pg.query_selector("[data-pinned-searches]") is not None
    assert pg.query_selector("[data-tree-toolbar]") is not None
    assert pg.query_selector("[data-tree-filter-bar]") is not None

    # Toggle full-screen mode on via top toolbar icon button
    btn = "[data-focus-mode-toggle]"
    pg.click(btn)
    pg.wait_for_selector("main[data-focus-mode='1']")
    assert pg.get_attribute(btn, "aria-pressed") == "true"
    assert pg.query_selector("header .tn-navbar") is not None
    assert pg.query_selector("[data-pinned-searches]") is None
    assert pg.query_selector("[data-tree-toolbar]") is None
    assert pg.query_selector("[data-tree-filter-bar]") is None
    # Tree remains filtered
    pg.wait_for_selector("#tree a:has-text('Task #todo')")
    assert pg.query_selector("#tree a:has-text('Other')") is None

    # Survives reload in the same tab
    pg.reload()
    pg.wait_for_selector("main[data-focus-mode='1']")
    assert pg.query_selector("[data-pinned-searches]") is None
    assert pg.query_selector("[data-tree-toolbar]") is None
    assert pg.query_selector("[data-tree-filter-bar]") is None

    # In full-screen mode with a single node selected, the bottom add form adds a child under it
    pg.click(f"#row-{parent} input[aria-label=select]")
    bottom_input = "[data-bottom-add] input[name='name']"
    pg.wait_for_function(
        "() => document.querySelector(\"[data-bottom-add] input[name='name']\")?.placeholder === 'Add child under Work'"
    )
    pg.fill(bottom_input, "Subtask #todo")
    pg.press(bottom_input, "Enter")
    wait_until(
        lambda: (
            store.sync(),
            any(
                store.index.get(c).name == "Subtask #todo"
                for c in store.index.children(parent)
            ),
        )[1]
    )
    pg.wait_for_selector("#tree a:has-text('Subtask #todo')")

    # Deselecting reverts the bottom add form to New top-level node
    pg.click(f"#row-{parent} input[aria-label=select]")
    pg.wait_for_function(
        "() => document.querySelector(\"[data-bottom-add] input[name='name']\")?.placeholder === 'New top-level node'"
    )

    # Toggle off: all three sections return
    pg.click(btn)
    pg.wait_for_selector("[data-pinned-searches]")
    assert pg.query_selector("main[data-focus-mode='1']") is None
    assert pg.get_attribute(btn, "aria-pressed") == "false"
    assert pg.query_selector("[data-tree-toolbar]") is not None
    assert pg.query_selector("[data-tree-filter-bar]") is not None


def test_subtree_notes_summary_and_edit_all(page):
    """node/ID/notes: a summary of a node's and its descendants' notes, and an
    'Edit all' document (same format as the TUI's g n) that saves changed
    names/notes plus new nodes as one undo step; bad edits show an error."""
    pg, store, tui, base = page
    root = ops.create_node(store, "Garden", notes="# Plan\nall the **beds**")
    beds = ops.create_node(store, "Beds", root, notes="bed notes")
    ops.create_node(store, "Tomatoes", beds)
    shed = ops.create_node(store, "Shed", root, notes="fix the door")
    pg.reload()
    open_node(pg, store, "Garden")
    pg.wait_for_selector("[data-subtree-notes-link]")
    assert pg.get_attribute("[data-subtree-notes-link]", "href") == f"node/{root}/notes"
    pg.click("[data-subtree-notes-link]")
    pg.wait_for_selector("[data-subtree-summary]")
    assert pg.url.endswith(f"/node/{root}/notes")
    assert pg.inner_text("[data-subtree-count]") == "4 nodes · 3 with notes"
    assert pg.inner_text(f"[data-subtree-section='{root}'] h1") == "Plan"   # notes rendered as markdown
    pg.check("[data-subtree-notes-only]")
    assert pg.query_selector_all("[data-subtree-section]").__len__() == 3
    pg.uncheck("[data-subtree-notes-only]")

    # live: a TUI edit shows up in the summary
    ops.set_notes(tui, shed, "door fixed")
    pg.wait_for_function(f"() => document.querySelector(\"[data-subtree-section='{shed}']\").innerText.includes('door fixed')")

    pg.click("[data-subtree-edit]")
    pg.wait_for_selector("[data-subtree-editor]")
    text = pg.input_value("[data-subtree-editor]")
    assert f"@@@   [{beds}] Beds\nbed notes\n" in text

    # a bad edit (removing a section) is refused with an explanation
    pg.fill("[data-subtree-editor]", text.replace(f"@@@   [{shed}] Shed\ndoor fixed\n", ""))
    pg.click("[data-subtree-save]")
    pg.wait_for_selector("[data-subtree-error]")
    assert "sections removed" in pg.inner_text("[data-subtree-error]")

    new = (text.replace("bed notes", "bed notes, watered")
               .replace(f"[{shed}] Shed", f"[{shed}] Garden shed")
               + "@@@   Compost\nturn weekly\n")
    pg.fill("[data-subtree-editor]", new)
    pg.keyboard.press("Control+s")
    pg.wait_for_selector("[data-subtree-error]", state="detached")
    wait_until(lambda: (store.sync(), store.get("node", beds)["notes"] == "bed notes, watered")[1])
    assert store.get("node", shed)["name"] == "Garden shed"
    kids = [store.index.entries[i].name for i in store.index.children(root)]
    assert kids == ["Beds", "Garden shed", "Compost"]
    # re-opened on the saved state: the new node now has its [id]
    pg.wait_for_function("() => /@@@   \\[\\d+\\] Compost/.test(document.querySelector('[data-subtree-editor]').value)")

    pg.click("[data-subtree-done]")
    pg.wait_for_selector("[data-subtree-summary]")
    assert "Compost" in pg.inner_text("[data-subtree-summary]")

    # from the tree: N on the current row opens it
    pg.goto(f"{base}/home?reveal={beds}")
    pg.wait_for_selector("#tree a.tn-node-name:has-text('Beds')")
    pg.keyboard.press("Shift+N")
    pg.wait_for_selector("[data-subtree-summary]")
    assert pg.url.endswith(f"/node/{beds}/notes")


def test_notes_editor_preview_toc_links_stay_in_editor(page):
    """#heading links (a table of contents) in the editor's preview scroll to
    the heading; they used to follow the href, which <base href> pointed at
    the tree, closing the editor."""
    pg, store, tui, base = page
    n = ops.create_node(store, "TocNode", notes="- [Go to End](#the-end)\n\n" + "filler\n\n" * 80 + "## The End\nbottom")
    pg.goto(f"{base}/node/{n}/edit")
    pg.wait_for_selector("[data-notes-editor]")
    pg.click("[data-notes-editor] [aria-label='Preview']")
    pg.click("[data-notes-editor-preview] a:has-text('Go to End')")
    pg.wait_for_function("() => document.querySelector('[data-notes-editor-preview]').scrollTop > 200")
    assert pg.url.endswith(f"/node/{n}/edit")
    assert pg.query_selector("[data-notes-editor]")


def test_search_page_groups_results(page):
    """group:tagset on the full-page results: one section per exact set of
    matching tags, most tags first; ◀ ▶ in the notes editor follow the groups."""
    pg, store, tui, base = page
    ops.create_node(store, "Cash #grpbank")
    ops.create_node(store, "Pay #grperrand #grpbank")
    ops.create_node(store, "Post #grperrand")
    pg.reload()
    pg.wait_for_selector("#tree a:has-text('Post')")
    q = "(#grpbank OR #grperrand) group:tagset"
    pg.goto(f"{base}/search?q={q.replace(' ', '%20').replace('#', '%23')}")
    pg.wait_for_selector("[data-search-group-label]")
    labels = [x.inner_text().split("\n")[0].strip() for x in pg.query_selector_all("[data-search-group-label] span:first-child")]
    assert labels == ["#grpbank #grperrand", "#grpbank", "#grperrand"]
    assert pg.inner_text("[data-search-count]") == "3 matches"
    assert pg.inner_text("[data-search-group-count]") == "3 groups"
    # group:tag lists a node under each of its tags
    q2 = "(#grpbank OR #grperrand) group:tag"
    pg.goto(f"{base}/search?q={q2.replace(' ', '%20').replace('#', '%23')}")
    pg.wait_for_selector("[data-search-group-label]")
    assert len(pg.query_selector_all("[data-result]")) == 4
    assert pg.inner_text("[data-search-count]") == "3 matches"


def test_search_page_rows_are_one_wrapping_line(page):
    """Each result is one word-wrapped line (name, notes icon, parent path
    flowing together), not columns."""
    pg, store, tui, base = page
    parent = ops.create_node(store, "Errands and other things to do around town")
    long_name = "Pick up the parcel from the post office before it closes #wrapq"
    ops.create_node(store, long_name, parent)
    pg.set_viewport_size({"width": 390, "height": 760})
    pg.goto(f"{base}/search?q=%23wrapq")
    pg.wait_for_selector("[data-result]")
    row = pg.locator("[data-result]").first
    name = row.locator("a.link").bounding_box()
    par = row.locator("[data-result-parent]").bounding_box()
    box = row.bounding_box()
    assert name["height"] > 30                      # the name wraps
    assert name["x"] - box["x"] < 12                # and starts at the row's left
    assert par["y"] >= name["y"]                    # the path follows on the same flow, not a column
    assert par["x"] - box["x"] < box["width"] / 2 or par["y"] > name["y"]
    pg.screenshot(path="/tmp/tn_search_wrap.png")


def test_search_page_query_text_hidden_until_asked(page):
    pg, store, tui, base = page
    ops.create_node(store, "Q item #qhide")
    pg.goto(f"{base}/search?q=%23qhide")
    pg.wait_for_selector("[data-result]")
    assert pg.query_selector("[data-search-query]") is None      # hidden to start with
    pg.click("[data-toggle-query]")
    assert pg.inner_text("[data-search-query]") == "?#qhide"
    assert pg.get_attribute("[data-toggle-query]", "aria-pressed") == "true"
    pg.click("[data-toggle-query]")
    assert pg.query_selector("[data-search-query]") is None


def test_tree_h_goes_to_parent_left_collapses(page):
    """h goes straight to the parent (collapsing nothing); ← collapses an
    expanded node first, as in the TUI."""
    pg, store, tui, base = page
    p = ops.create_node(store, "HP")
    k = ops.create_node(store, "HK", p)
    kk = ops.create_node(store, "HKK", k)
    pg.reload()
    pg.click(f"#row-{p} button[aria-label=toggle]")   # the web keeps its own expand state
    pg.click(f"#row-{k} button[aria-label=toggle]")
    pg.wait_for_selector("#tree a:has-text('HKK')")
    pg.click("body", position={"x": 5, "y": 5})

    def current():
        return pg.eval_on_selector("#tree .tn-current", "e => e.closest('li').id")
    rows = pg.eval_on_selector_all("#tree li[id^=row-]", "els => els.map(e => e.innerText.trim())")
    start = next(i for i, r in enumerate(rows) if r.startswith("HKK"))
    for _ in range(start + 1):
        pg.keyboard.press("ArrowDown")
    assert current() == f"row-{kk}"
    pg.keyboard.press("h")
    assert current() == f"row-{k}"
    pg.keyboard.press("h")                       # HK stays expanded
    assert current() == f"row-{p}"
    assert pg.is_visible("#tree a:has-text('HKK')")
    pg.keyboard.press("j")                       # HK
    pg.keyboard.press("ArrowLeft")               # expanded: collapses
    pg.wait_for_selector("#tree a:has-text('HKK')", state="detached")
    assert current() == f"row-{k}"
    pg.keyboard.press("ArrowLeft")               # collapsed: parent
    assert current() == f"row-{p}"


def test_event_log_history_and_node_details(page):
    """Web History view shows cross-session Event log (TUI + Web) with filters,
    and Node Details shows a collapsible per-node Event log."""
    pg, store, tui, base = page
    n = ops.create_node(tui, "LogTarget")
    pg.reload()
    pg.wait_for_selector(f"#row-{n}")

    # Rename in the web UI so we have both a TUI event and a Web event
    pg.click(f"#row-{n} a:has-text('LogTarget')")
    pg.wait_for_selector("input[name=name]")
    pg.fill("input[name=name]", "LogTarget Web")
    pg.press("input[name=name]", "Enter")
    pg.wait_for_selector("h1:has-text('LogTarget Web'), input[name=name][value='LogTarget Web']")

    # Expand per-node Event log on Node Details
    pg.click("[data-node-event-log] summary")
    pg.wait_for_selector("[data-node-event-row]:has-text('Create')")
    node_rows = pg.eval_on_selector_all("[data-node-event-row]", "els => els.map(e => e.innerText)")
    assert any("LogTarget Web" in r and "web" in r for r in node_rows)
    assert any("Create 'LogTarget'" in r and "tui" in r for r in node_rows)

    # Open History page -> Event log shows both sources and filters by source
    pg.click("[aria-label=History]")
    pg.wait_for_selector("[data-event-row]:has-text('LogTarget Web')")
    pg.click("[data-event-source='tui']")
    pg.wait_for_selector("[data-event-row]:has-text('LogTarget Web')", state="detached")
    tui_rows = pg.eval_on_selector_all("[data-event-row]", "els => els.map(e => e.innerText)")
    assert tui_rows and all("tui" in r for r in tui_rows)

    pg.click("[data-event-source='web']")
    pg.wait_for_selector("[data-event-row]:has-text('LogTarget Web')")
    pg.wait_for_selector("[data-event-row]:has-text(\"Create 'LogTarget'\")", state="detached")
    web_rows = pg.eval_on_selector_all("[data-event-row]", "els => els.map(e => e.innerText)")
    assert web_rows and all("web" in r for r in web_rows)


def test_quick_todos_by_name_path(page):
    pg, store, tui, base = page
    month = ops.create_node(tui, "Todos Nov 2026", nid(tui, "Projects"))
    day = ops.create_node(tui, "Todos 2026-12-06", month)
    first = ops.create_node(tui, "First task", day)
    ops.create_node(tui, "Todos 2026-12-06", nid(tui, "Inbox"))

    url = f"{base}/todos?path=Todos%20Nov%202026/Todos%202026-12-06"
    pg.goto(url)
    pg.wait_for_selector("main[data-focus-mode='1'] .breadcrumbs")
    assert "Todos Nov 2026" in pg.inner_text(".breadcrumbs")
    assert pg.query_selector("[data-tree-toolbar]") is None
    assert pg.query_selector("#tree a:has-text('Inbox')") is None
    assert pg.evaluate("""() => document.querySelector('.breadcrumbs').parentElement.nextElementSibling
        === document.querySelector('[data-bottom-add]')""")

    pg.click(f"#row-{first} input[aria-label=select]")
    field = pg.get_by_placeholder("New child under Todos 2026-12-06")
    field.fill("Second task")
    field.press("Enter")
    wait_names(store, day, ["First task", "Second task"])
    pg.reload()
    pg.wait_for_selector("#tree a:has-text('Second task')")
    pg.click("[data-focus-mode-toggle]")
    assert f"home?hoist={day}" in pg.url
    assert pg.query_selector("main[data-focus-mode]") is None
    pg.go_back()
    field.wait_for()

    for path, message in [("Todos%202026-12-06", "Multiple nodes"), ("Missing", "No node matches")]:
        pg.goto(f"{base}/todos?path={path}")
        pg.get_by_role("alert").filter(has_text=message).wait_for()
        assert pg.query_selector("[data-bottom-add]") is None


def test_node_favourite_opens_quick_todos(page):
    pg, store, tui, base = page
    parent = nid(tui, "Projects")
    target = ops.create_node(tui, "Daily", parent)
    ops.create_node(tui, "Daily", parent)
    ops.create_node(tui, "Only here", target)
    pg.goto(f"{base}/node/{target}")
    pg.get_by_role("button", name="Add to favourites").click()
    wait_until(lambda: (store.sync(), store.get("node", target)["favourite"])[1])
    ops.rename_node(tui, target, "Daily / weekly")
    pg.goto(f"{base}/home")
    chip = pg.locator(f"[data-favourite-node='{target}']")
    assert chip.inner_text() == "Daily / weekly"
    assert chip.get_attribute("href") == f"todos?hoist={target}"
    chip.click()
    pg.get_by_placeholder("New child under Daily / weekly").wait_for()
    assert pg.locator("#tree").get_by_text("Only here").is_visible()
    pg.reload()
    pg.get_by_placeholder("New child under Daily / weekly").wait_for()
    pg.locator(".breadcrumbs").get_by_text("Daily / weekly").click()
    pg.get_by_role("button", name="Remove from favourites").click()
    wait_until(lambda: (store.sync(), store.get("node", target)["favourite"] == 0)[1])
    pg.goto(f"{base}/home")
    pg.wait_for_selector("#tree")
    assert chip.count() == 0


def test_markdown_toolbar_mobile_and_desktop(page):
    """Markdown toolbar stays strictly on one horizontally-scrollable row on
    mobile and desktop, and formats notes across full-screen, inline, and
    subtree note editors."""
    pg, store, tui, base = page
    n = ops.create_node(store, "MdNote")
    ops.set_notes(store, n, "hello world")

    # Mobile phone width: single row + horizontal scrolling, no page overflow
    pg.set_viewport_size({"width": 390, "height": 760})
    pg.reload()
    pg.wait_for_selector(f"#row-{n}")
    pg.click(f"#row-{n} [aria-label='Edit notes']")
    pg.wait_for_selector("[data-notes-editor] [data-md-toolbar]")

    tb_metrics = pg.evaluate("""() => {
        const tb = document.querySelector('[data-notes-editor] [data-md-toolbar]');
        const btns = [...tb.querySelectorAll('button')];
        const tops = btns.map(b => Math.round(b.getBoundingClientRect().top));
        const rect = tb.getBoundingClientRect();
        return {
            count: btns.length,
            minTop: Math.min(...tops),
            maxTop: Math.max(...tops),
            height: rect.height,
            clientWidth: tb.clientWidth,
            scrollWidth: tb.scrollWidth,
            docScrollWidth: document.documentElement.scrollWidth,
        };
    }""")
    assert tb_metrics["count"] >= 15
    assert tb_metrics["maxTop"] - tb_metrics["minTop"] <= 1, tb_metrics  # strictly one row
    assert tb_metrics["height"] <= 46, tb_metrics
    assert tb_metrics["scrollWidth"] > tb_metrics["clientWidth"], tb_metrics  # horizontally scrollable
    assert tb_metrics["docScrollWidth"] <= 390, tb_metrics  # does not overflow viewport

    # Scroll horizontally to the end and verify scrollLeft updates
    scrolled = pg.evaluate("""() => {
        const tb = document.querySelector('[data-notes-editor] [data-md-toolbar]');
        tb.scrollLeft = tb.scrollWidth;
        return tb.scrollLeft;
    }""")
    assert scrolled > 0

    # Scroll back to start, select "world" and click Bold, then Heading 2
    pg.evaluate("""() => {
        const tb = document.querySelector('[data-notes-editor] [data-md-toolbar]');
        tb.scrollLeft = 0;
        const ta = document.querySelector('[data-notes-editor] textarea');
        ta.focus();
        ta.setSelectionRange(6, 11);
    }""")
    pg.click("[data-notes-editor] [data-md-action='bold']")
    assert pg.input_value("[data-notes-editor] textarea") == "hello **world**"
    pg.click("[data-notes-editor] [data-md-action='h2']")
    assert pg.input_value("[data-notes-editor] textarea") == "## hello **world**"

    # Preview on mobile hides the toolbar along with the textarea; toggling back shows it
    pg.click("[data-notes-editor] [aria-label='Preview']")
    pg.wait_for_selector("[data-notes-editor-preview] h2 strong:has-text('world')")
    assert not pg.locator("[data-notes-editor] [data-md-toolbar]").is_visible()
    pg.click("[data-notes-editor] [aria-label='Preview']")
    assert pg.locator("[data-notes-editor] [data-md-toolbar]").is_visible()

    pg.click("[data-notes-editor] [aria-label='Save']")
    wait_until(lambda: _notes(store, "MdNote") == "## hello **world**")
    pg.click("[data-notes-editor] [aria-label='Close']")
    pg.wait_for_selector("[data-notes-editor]", state="detached")

    # Desktop width: inline node details editor and subtree notes editor
    pg.set_viewport_size({"width": 1280, "height": 800})
    open_node(pg, store, "MdNote")
    pg.click("[data-notes-toggle]")
    pg.wait_for_selector("[data-notes-form] [data-md-toolbar]")
    inline_tops = pg.evaluate("""() => {
        const btns = [...document.querySelectorAll('[data-notes-form] [data-md-toolbar] button')];
        const tops = btns.map(b => Math.round(b.getBoundingClientRect().top));
        return Math.max(...tops) - Math.min(...tops);
    }""")
    assert inline_tops <= 1
    pg.evaluate("""() => {
        const ta = document.querySelector('[data-notes-form] textarea');
        ta.focus();
        ta.setSelectionRange(0, ta.value.length);
    }""")
    pg.click("[data-notes-form] [data-md-action='quote']")
    assert pg.input_value("[data-notes-form] textarea") == "> ## hello **world**"
    pg.click("[data-notes-form] button:has-text('Save notes')")
    wait_until(lambda: _notes(store, "MdNote") == "> ## hello **world**")

    # Subtree notes editor
    pg.click("[data-subtree-notes-link]")
    pg.wait_for_selector("[data-subtree-edit]")
    pg.click("[data-subtree-edit]")
    pg.wait_for_selector("[data-subtree-notes] [data-md-toolbar]")
    sub_tops = pg.evaluate("""() => {
        const btns = [...document.querySelectorAll('[data-subtree-notes] [data-md-toolbar] button')];
        const tops = btns.map(b => Math.round(b.getBoundingClientRect().top));
        return Math.max(...tops) - Math.min(...tops);
    }""")
    assert sub_tops <= 1


def test_markdown_aware_textarea_dokuwiki_editing(page):
    """DokuWiki-style Markdown-aware textarea: Enter continues dashes/lists at
    the same indent, Space after an empty marker indents, Backspace outdents or
    clears the marker, and beforeinput works for mobile virtual keyboards."""
    pg, store, tui, base = page
    n = ops.create_node(store, "MdList")
    pg.reload()
    pg.wait_for_selector(f"#row-{n}")
    pg.click(f"#row-{n} [aria-label='Edit notes']")
    pg.wait_for_selector("[data-notes-editor] textarea")

    ta = pg.locator("[data-notes-editor] textarea")
    ta.click()
    ta.type("- parent")
    ta.press("Enter")
    assert ta.input_value() == "- parent\n- "

    # Space on an empty dash indents one level
    ta.press(" ")
    assert ta.input_value() == "- parent\n  - "

    ta.type("child 1")
    ta.press("Enter")
    assert ta.input_value() == "- parent\n  - child 1\n  - "

    ta.type("child 2")
    ta.press("Enter")
    assert ta.input_value() == "- parent\n  - child 1\n  - child 2\n  - "

    # Backspace on an indented empty dash outdents one level
    ta.press("Backspace")
    assert ta.input_value() == "- parent\n  - child 1\n  - child 2\n- "

    ta.type("sibling")
    ta.press("Enter")
    assert ta.input_value() == "- parent\n  - child 1\n  - child 2\n- sibling\n- "

    # Enter on a top-level empty dash exits the list
    ta.press("Enter")
    assert ta.input_value() == "- parent\n  - child 1\n  - child 2\n- sibling\n"

    # Mobile virtual keyboard fallback (beforeinput without keydown)
    ta.type("- mob")
    pg.evaluate("""() => {
        const el = document.querySelector('[data-notes-editor] textarea');
        el.dispatchEvent(new InputEvent('beforeinput', {
            inputType: 'insertLineBreak',
            cancelable: true,
            bubbles: true,
        }));
    }""")
    assert ta.input_value().endswith("- mob\n- ")
    pg.evaluate("""() => {
        const el = document.querySelector('[data-notes-editor] textarea');
        el.dispatchEvent(new InputEvent('beforeinput', {
            inputType: 'insertText',
            data: ' ',
            cancelable: true,
            bubbles: true,
        }));
    }""")
    assert ta.input_value().endswith("- mob\n  - ")
    pg.evaluate("""() => {
        const el = document.querySelector('[data-notes-editor] textarea');
        el.dispatchEvent(new InputEvent('beforeinput', {
            inputType: 'deleteContentBackward',
            cancelable: true,
            bubbles: true,
        }));
    }""")
    assert ta.input_value().endswith("- mob\n- ")

    pg.click("[data-notes-editor] [aria-label='Save']")
    wait_until(lambda: "- child 2\n- sibling\n- mob\n- " in _notes(store, "MdList"))
    pg.click("[data-notes-editor] [aria-label='Close']")
    pg.wait_for_selector("[data-notes-editor]", state="detached")

    # Inline node notes editor has the same behavior
    open_node(pg, store, "MdList")
    pg.click("[data-notes-toggle]")
    inline_ta = pg.locator("[data-notes-form] textarea")
    inline_ta.fill("")
    inline_ta.click()
    inline_ta.type("1. first")
    inline_ta.press("Enter")
    assert inline_ta.input_value() == "1. first\n2. "
    inline_ta.press(" ")
    assert inline_ta.input_value() == "1. first\n  1. "
    inline_ta.type("nested")
    pg.click("[data-notes-form] button:has-text('Save notes')")
    wait_until(lambda: _notes(store, "MdList") == "1. first\n  1. nested")


def test_planner_display_mode_and_shared_checkbox(page):
    pg, _, tui, _ = page
    nid = ops.create_node(tui, "Milk #shop #market")
    ops.add_field_def(tui, "node", nid, "done", "checkbox")
    ops.save_planner_context(tui, "Shop", ["shop"])
    ops.save_planner_context(tui, "Market", ["market"])
    pg.reload()
    pg.click("button[aria-label='Planner']")
    rows = pg.locator("[data-planner-stop] [data-planner-item]")
    mode = pg.get_by_label("Display mode", exact=True)
    playwright.expect(mode).to_have_value("all")
    playwright.expect(rows).to_have_count(2)
    playwright.expect(pg.locator("[data-planner-summary]")).to_contain_text("1/1 covered")
    playwright.expect(pg.locator("[data-planner-alternatives]")).to_have_count(0)

    pg.click("[data-planner-setup] summary")
    mode.select_option("optimised")
    playwright.expect(rows).to_have_count(1)
    playwright.expect(pg.locator("[data-planner-alternatives]")).to_contain_text("Market")
    pg.reload()
    playwright.expect(mode).to_have_value("optimised")
    pg.click("[data-planner-setup] summary")
    mode.select_option("all")
    playwright.expect(rows).to_have_count(2)
    rows.last.get_by_role("checkbox").click()
    playwright.expect(rows).to_have_count(0)
    wait_until(lambda: (tui.sync(), ops.checkbox_states(tui, nid)[0][1])[1] is True)


def test_planner_view_weighted_set_cover_chains_and_session(page):
    """End-to-end browser check of the hashtag-based Batch / Context Planner."""
    pg, store, tui, base = page
    ops.create_node(tui, "Milk #supermarket")
    ops.create_node(tui, "Carry box #garage -> #study -> #garage")
    ops.create_node(tui, "Post parcel #errand")

    pg.click("button[aria-label='Planner']")
    pg.wait_for_selector("[data-planner-view]")

    # Add contexts (Garage, Study, Expensive Mall cost 5, Cheap Coles cost 1)
    def add_ctx(name: str, tags: str, cost: str = "1"):
        pg.fill("[data-planner-add-context] input[aria-label='New context name']", name)
        pg.fill("[data-planner-add-context] input[aria-label='New context tags']", tags)
        pg.fill("[data-planner-add-context] input[aria-label='New context cost']", cost)
        pg.click("[data-planner-add-context] button[type='submit']")
        pg.wait_for_selector(f"[data-planner-setup] li:has-text('{name}')")

    add_ctx("ColesLocal", "#coles", "1")
    add_ctx("BigMall", "#coles #garage", "5")
    add_ctx("Garage", "#garage", "1")
    add_ctx("Study", "#study", "1")

    # Add parent tag rule: #coles -> #supermarket, and flexible tag #errand
    pg.fill("input[aria-label='Implies child tag']", "#coles")
    pg.fill("input[aria-label='Implies parent tags']", "#supermarket")
    pg.click("button:has-text('Add rule')")
    pg.fill("input[aria-label='Add flexible tag']", "#errand")
    pg.click("button:has-text('Add flexible tag')")

    pg.select_option("[data-planner-display-mode]", "optimised")
    # Weighted Set Cover picks ColesLocal (cost 1), Garage (cost 1), Study (cost 1), plus Pass 2 of Garage!
    pg.wait_for_selector("[data-planner-stop]:has-text('ColesLocal')")
    pg.wait_for_selector("[data-planner-stop]:has-text('Pass 2')")
    pg.wait_for_selector("[data-planner-needs-assignment]:has-text('Post parcel')")

    # Assign flexible item to ColesLocal (merges by normalized name!)
    pg.fill("[data-planner-needs-assignment] input[placeholder='Assign context…']", "coleslocal")
    pg.click("[data-planner-needs-assignment] button:has-text('Set')")
    pg.wait_for_selector("[data-planner-needs-assignment]", state="detached")
    pg.wait_for_selector("[data-planner-stop]:has-text('ColesLocal'):has-text('Post parcel')")

    # Mark ColesLocal Done here -> Milk shifts to BigMall (alternative), Post parcel returns as Revisit!
    pg.locator("[data-planner-stop]:has-text('ColesLocal') [data-planner-mark-visited]").click()
    pg.wait_for_selector("[data-planner-stop]:has-text('BigMall'):has-text('Milk')")
    pg.wait_for_selector("[data-planner-stop][data-return-visit='1']:has-text('ColesLocal')")

    # Reload /planner directly and confirm persisted state survives
    pg.reload()
    pg.wait_for_selector("[data-planner-stop]:has-text('BigMall'):has-text('Milk')")
    pg.wait_for_selector("[data-planner-stop]:has-text('Pass 2')")

    # Notes icon is dim when empty, opens full-screen notes editor, and turns bright after saving
    milk_note_btn = pg.locator("[data-planner-stop]:has-text('BigMall') li:has-text('Milk') a[aria-label='Edit notes']")
    assert milk_note_btn.get_attribute("data-has-notes") == "0"
    milk_note_btn.click()
    pg.wait_for_selector("[data-notes-editor] textarea")
    pg.fill("[data-notes-editor] textarea", "Full cream 2L")
    pg.click("[data-notes-editor] [aria-label='Save']")
    pg.click("[data-notes-editor] [aria-label='Close']")
    pg.wait_for_selector("[data-planner-stop]:has-text('BigMall') li:has-text('Milk') a[data-has-notes='1']")

    # Reorder mode uses pointer drag handles (no arrow buttons) and persists order
    pg.click("[data-planner-rearrange]")
    coles_handle = pg.locator("[data-planner-stop]:has-text('ColesLocal') [data-planner-stop-handle]")
    first_card = pg.locator("[data-planner-stop]").first
    assert "ColesLocal" not in first_card.inner_text()
    cb = coles_handle.bounding_box()
    fb = first_card.bounding_box()
    assert cb is not None and fb is not None
    pg.mouse.move(cb["x"] + cb["width"] / 2, cb["y"] + cb["height"] / 2)
    pg.mouse.down()
    pg.mouse.move(fb["x"] + fb["width"] / 2, fb["y"] - 5, steps=8)
    pg.mouse.up()
    pg.wait_for_selector("[data-planner-stop]:first-child:has-text('ColesLocal')")
    from treenode.core.planner import load_planner_session
    wait_until(lambda: (store.sync(), bool(load_planner_session(store).order))[1])
    pg.reload()
    pg.wait_for_selector("[data-planner-stop]:first-child:has-text('ColesLocal')")


def test_planner_profiles_and_match_mode_all(page):
    """Creating/switching/renaming/deleting planner profiles and using match_mode='all'."""
    pg, store, tui, base = page
    ops.create_node(tui, "Milk #coles")
    ops.create_node(tui, "Picnic #sunny #park")
    ops.create_node(tui, "Greenhouse #sunny #indoor")

    pg.click("button[aria-label='Planner']")
    pg.wait_for_selector("[data-planner-view]")

    # Default profile: add Coles context
    pg.fill("[data-planner-add-context] input[aria-label='New context name']", "Supermarket")
    pg.fill("[data-planner-add-context] input[aria-label='New context tags']", "#coles")
    pg.click("[data-planner-add-context] button[type='submit']")
    pg.wait_for_selector("[data-planner-stop]:has-text('Supermarket'):has-text('Milk')")

    # Create a second profile "Activities"
    pg.click("[data-planner-new-profile]")
    pg.fill("[data-planner-profile-form] input[aria-label='Planner profile name']", "Activities")
    pg.click("[data-planner-profile-form] button[type='submit']")
    pg.wait_for_selector("[data-planner-profile-select] option:has-text('Activities')", state="attached")

    # Isolated: Supermarket is not in Activities; add Sunny Day & Rainy Home contexts
    assert pg.locator("[data-planner-stop]:has-text('Supermarket')").count() == 0
    pg.fill("[data-planner-add-context] input[aria-label='New context name']", "Sunny Day")
    pg.fill("[data-planner-add-context] input[aria-label='New context tags']", "#sunny #park")
    pg.click("[data-planner-add-context] button[type='submit']")
    pg.fill("[data-planner-add-context] input[aria-label='New context name']", "Rainy Home")
    pg.fill("[data-planner-add-context] input[aria-label='New context tags']", "#rainy #indoor")
    pg.click("[data-planner-add-context] button[type='submit']")
    pg.wait_for_selector("[data-planner-stop]:has-text('Sunny Day'):has-text('Picnic')")
    pg.wait_for_selector("[data-planner-stop]:has-text('Sunny Day'):has-text('Greenhouse')")

    # Switch to All tags (AND) -> Greenhouse (#sunny #indoor) moves to Unmatched, header badge shows match: ALL
    pg.select_option("[data-planner-match-mode]", "all")
    pg.wait_for_selector("[data-planner-match-badge]")
    pg.wait_for_selector("[data-planner-unmatched]:has-text('Greenhouse')")
    assert pg.locator("[data-planner-stop]:has-text('Greenhouse')").count() == 0

    # Rename profile to "Weekend"
    pg.click("[data-planner-rename-profile]")
    pg.fill("[data-planner-profile-form] input[aria-label='Planner profile name']", "Weekend")
    pg.click("[data-planner-profile-form] button[type='submit']")
    pg.wait_for_selector("[data-planner-profile-select] option:has-text('Weekend')", state="attached")

    # Reload persists selected profile & match_mode=all
    pg.reload()
    pg.wait_for_selector("[data-planner-match-badge]")
    pg.wait_for_selector("[data-planner-stop]:has-text('Sunny Day'):has-text('Picnic')")

    # Switch back to Default and confirm isolation
    pg.select_option("[data-planner-profile-select]", label="Default")
    pg.wait_for_selector("[data-planner-stop]:has-text('Supermarket'):has-text('Milk')")
    assert pg.locator("[data-planner-match-badge]").count() == 0

    # Switch to Weekend and delete it (accept confirm dialog)
    pg.select_option("[data-planner-profile-select]", label="Weekend")
    pg.wait_for_selector("[data-planner-match-badge]")
    pg.once("dialog", lambda d: d.accept())
    pg.click("[data-planner-delete-profile]")
    pg.wait_for_selector("[data-planner-stop]:has-text('Supermarket'):has-text('Milk')")
    assert pg.locator("[data-planner-profile-select] option").count() == 1


def test_db_title_button_returns_to_unhoisted_unfiltered_tree_root(page):
    """Clicking the DB title in the top bar clears hoist and tree filter and returns to tree root."""
    pg, store, tui, base = page
    projects = nid(tui, "Projects")
    ops.create_node(tui, "Inside #tag1", projects)
    ops.create_node(tui, "TopOnly")

    # Hoisted + filtered tree view -> clicking DB title returns to full unhoisted, unfiltered root
    pg.goto(f"{base}/home?hoist={projects}&filter=%23tag1")
    pg.wait_for_selector("#tree a:has-text('Inside')")
    assert pg.query_selector("#tree a:has-text('TopOnly')") is None
    assert pg.query_selector(".breadcrumbs") is not None
    assert pg.query_selector("[data-tree-filter-bar]") is not None

    pg.click("button[aria-label='Tree']")
    pg.wait_for_selector("#tree a:has-text('TopOnly')")
    assert pg.query_selector(".breadcrumbs") is None
    assert pg.query_selector("[data-tree-filter-bar]") is None
    assert "hoist=" not in pg.url and "filter=" not in pg.url

    # Also works when leaving quick-todos (/todos?hoist=...)
    pg.goto(f"{base}/todos?hoist={projects}")
    pg.wait_for_selector("main[data-focus-mode='1'] .breadcrumbs")
    pg.click("button[aria-label='Tree']")
    pg.wait_for_selector("#tree a:has-text('TopOnly')")
    assert pg.query_selector(".breadcrumbs") is None
    assert "hoist=" not in pg.url


def test_planner_offline_remap_preserves_profile_and_inline_edit(page):
    """Offline-created profile & context survive reconnect ID remapping without losing UI state."""
    pg, store, tui, base = page
    ops.create_node(tui, "Buy bread #bakery")

    pg.goto(f"{base}/planner")
    pg.wait_for_selector("[data-planner-view]")

    # Go offline via Playwright context
    pg.context.set_offline(True)
    try:
        # Create a new profile offline (gets negative temp_id)
        pg.click("[data-planner-new-profile]")
        pg.fill("[data-planner-profile-form] input", "OfflineTrip")
        pg.click("[data-planner-profile-form] button[type='submit']")
        pg.wait_for_selector("[data-planner-profile-select]")
        assert pg.locator("[data-planner-profile-select] option:checked").inner_text() == "OfflineTrip"

        # Add a context offline inside OfflineTrip, then open its inline edit form and start typing
        pg.fill("[data-planner-add-context] input[aria-label='New context name']", "CornerBakery")
        pg.fill("[data-planner-add-context] input[aria-label='New context tags']", "#bakery")
        pg.click("[data-planner-add-context] button[type='submit']")
        pg.wait_for_selector("[data-planner-context-row]:has-text('CornerBakery')")

        pg.locator("[data-planner-context-row]:has-text('CornerBakery') button[aria-label='Edit CornerBakery']").click()
        edit_name_input = pg.locator("[data-planner-context-row] input[aria-label='Edit context name']")
        edit_name_input.wait_for(state="visible")
        edit_name_input.fill("CornerBakeryEdited")
    finally:
        # Reconnect while edit form is open -> temp IDs remap to positive server IDs
        pg.context.set_offline(False)

    # Trigger sync and wait for server to receive OfflineTrip & CornerBakery
    pg.evaluate("window.dispatchEvent(new Event('online'))")
    for _ in range(40):
        tui.sync()
        if any(r["name"] == "OfflineTrip" for r in tui.read("SELECT name FROM planner_profile")):
            break
        pg.wait_for_timeout(100)
    assert any(r["name"] == "OfflineTrip" for r in tui.read("SELECT name FROM planner_profile"))

    # Active profile is STILL OfflineTrip, and inline edit form stayed open with unsaved input intact!
    assert pg.locator("[data-planner-profile-select] option:checked").inner_text() == "OfflineTrip"
    edit_name_input = pg.locator("[data-planner-context-row] input[aria-label='Edit context name']")
    assert edit_name_input.is_visible()
    assert edit_name_input.input_value() == "CornerBakeryEdited"

    # Now also test unmounted profile persistence: create another profile offline, leave to Tree, reconnect, return
    pg.context.set_offline(True)
    try:
        pg.click("[data-planner-new-profile]")
        pg.fill("[data-planner-profile-form] input", "UnmountedTrip")
        pg.click("[data-planner-profile-form] button[type='submit']")
        assert pg.locator("[data-planner-profile-select] option:checked").inner_text() == "UnmountedTrip"
        # Leave /planner for Tree while still offline
        pg.click("button[aria-label='Tree']")
        pg.wait_for_selector("#tree")
    finally:
        pg.context.set_offline(False)

    pg.evaluate("window.dispatchEvent(new Event('online'))")
    for _ in range(40):
        tui.sync()
        if any(r["name"] == "UnmountedTrip" for r in tui.read("SELECT name FROM planner_profile")):
            break
        pg.wait_for_timeout(100)
    assert any(r["name"] == "UnmountedTrip" for r in tui.read("SELECT name FROM planner_profile"))

    # Return to /planner: localStorage was remapped by DbShell.onRemap so UnmountedTrip stays selected!
    pg.goto(f"{base}/planner")
    pg.wait_for_selector("[data-planner-view]")
    assert pg.locator("[data-planner-profile-select] option:checked").inner_text() == "UnmountedTrip"
