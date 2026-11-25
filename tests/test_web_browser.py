"""End-to-end: real Chrome (via Playwright) against a real uvicorn server,
with a TUI-side Store editing the same file at the same time."""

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
    yield f"http://127.0.0.1:{port}", store, tui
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
        yield pg, server[1], server[2]
        assert errors == []
        browser.close()


def tree_text(pg) -> str:
    return pg.inner_text("#tree")


def names(store, parent=None):
    store.sync()
    return [store.index.get(i).name for i in store.index.children(parent)]


def nid(store, name):
    store.sync()
    return next(i for i in store.index.walk() if store.index.get(i).name == name)


def wait_tree(pg, text, present=True, timeout=6000):
    if present:
        pg.wait_for_function("t => document.querySelector('#tree').innerText.includes(t)",
                             arg=text, timeout=timeout)
    else:
        pg.wait_for_function("t => !document.querySelector('#tree').innerText.includes(t)",
                             arg=text, timeout=timeout)


def test_browse_edit_undo(page):
    pg, store, tui = page
    assert "Projects" in tree_text(pg) and "Alpha" not in tree_text(pg)
    projects = nid(store, "Projects")
    pg.click(f"#row-{projects} button[aria-label=toggle]")
    wait_tree(pg, "Alpha")
    # open details, rename
    pg.click(f"#row-{nid(store, 'Alpha')} a")
    pg.wait_for_selector("#panel input[aria-label=name]")
    pg.fill("#panel input[aria-label=name]", "Alpha renamed #x")
    pg.click("#panel button:has-text('Rename')")
    wait_tree(pg, "Alpha renamed #x")
    assert "renamed" in pg.inner_text("#toast")
    # add a child from the details panel
    pg.fill("#panel input[placeholder='New child']", "Grandchild")
    pg.click("#panel button:has-text('Add child')")
    wait_tree(pg, "Grandchild")
    # ad-hoc field with a value
    pg.fill("#panel input[placeholder='new field name']", "price")
    pg.select_option("#panel select[name=kind]", "currency")
    pg.fill("#panel input[placeholder='value (optional)']", "12.50 EUR")
    pg.click("#panel button:has-text('Add field')")
    pg.wait_for_selector("#panel input[aria-label=price]")
    assert pg.input_value("#panel input[aria-label=price]") == "12.50 EUR"
    # undo the field, then the child
    pg.click("text=↶ Undo")
    pg.wait_for_selector("#panel input[aria-label=price]", state="detached")
    pg.click("text=↶ Undo")
    wait_tree(pg, "Grandchild", present=False)
    assert names(store, projects) == ["Alpha renamed #x", "Beta"]
    pg.click("text=↷ Redo")
    wait_tree(pg, "Grandchild")


def test_edits_from_tui_appear_live(page):
    pg, store, tui = page
    ops.create_node(tui, "Typed in the terminal")
    wait_tree(pg, "Typed in the terminal")            # via the poll, no reload
    inbox = nid(tui, "Inbox")
    pg.click(f"#row-{inbox} a")
    pg.wait_for_selector("#panel textarea[aria-label=notes]")
    # while typing in a field, a refresh must not wipe the text
    pg.click("#panel textarea[aria-label=notes]")
    pg.keyboard.type("half-written note")
    ops.rename_node(tui, nid(tui, "Projects"), "Projects (renamed in TUI)")
    wait_tree(pg, "Projects (renamed in TUI)")
    assert pg.input_value("#panel textarea[aria-label=notes]") == "half-written note"
    pg.click("#panel button:has-text('Save notes')")
    pg.wait_for_function("() => document.querySelector('#toast').innerText.includes('notes saved')")
    tui.sync()
    assert tui.get("node", inbox)["notes"] == "half-written note"
    # the TUI deletes the node the browser is showing
    ops.trash_nodes(tui, [inbox])
    pg.wait_for_selector("#panel:has-text('no longer in the tree')", timeout=6000)


def test_search_reveal_and_query(page):
    pg, store, tui = page
    pg.fill("#search", "bet")
    pg.wait_for_selector("#search-results a:has-text('Beta')")
    pg.click("#search-results a:has-text('Beta')")
    pg.wait_for_selector("#panel input[aria-label=name]")
    assert pg.input_value("#panel input[aria-label=name]") == "Beta"
    wait_tree(pg, "Beta")                              # ancestors expanded
    pg.fill("#search", "?name:alp")
    pg.wait_for_selector("#search-results a:has-text('Alpha')")
    pg.fill("#search", "?type:Nope")
    pg.wait_for_selector("#search-results:has-text('no type named')")


def test_bulk_select_move_and_delete(page):
    pg, store, tui = page
    projects = nid(store, "Projects")
    pg.click(f"#row-{projects} button[aria-label=toggle]")
    wait_tree(pg, "Alpha")
    for name in ("Alpha", "Beta"):
        pg.click(f"#row-{nid(store, name)} input[aria-label=select]")
        pg.wait_for_function(f"() => document.querySelector('#row-{nid(store, name)} input').checked")
    pg.wait_for_selector("#tree:has-text('2 selected')")
    pg.fill("#tree input[placeholder^='Move selected']", "inb")
    pg.click("#pick-results a:has-text('Inbox')")
    pg.wait_for_function("() => !document.querySelector('#tree').innerText.includes('selected')")
    assert names(store, nid(store, "Inbox")) == ["Alpha", "Beta"]
    # select by query, bulk delete (confirm dialog auto-accepted)
    pg.fill("input[placeholder='select by query']", "name:o")   # Projects, Inbox
    pg.press("input[placeholder='select by query']", "Enter")
    pg.wait_for_selector("#tree:has-text('selected')")
    pg.click("#tree button:has-text('Delete')")
    wait_tree(pg, "Projects", present=False)
    store.sync()
    assert store.index.roots() == []
    assert sorted(r["name"] for r in ops.trash_items(store)) == ["Inbox", "Projects"]


def test_types_trash_history_panels(page):
    pg, store, tui = page
    pg.click("text=Types")
    pg.fill("#panel input[placeholder='New type name']", "Task")
    pg.click("#panel button:has-text('Create type')")
    pg.wait_for_selector("#panel span:has-text('Task')")
    inbox = nid(store, "Inbox")
    pg.click(f"#row-{inbox} a")
    pg.wait_for_selector("#panel select[aria-label=type]")
    task = [o for o in pg.eval_on_selector_all("#panel select[aria-label=type] option",
                                               "os => os.map(o => [o.value, o.textContent])")
            if "Task" in o[1]][0][0]
    pg.select_option("#panel select[aria-label=type]", task)
    pg.wait_for_function("() => document.querySelector('#toast').innerText.includes('type set')")
    pg.click("#panel button:has-text('Delete')")
    wait_tree(pg, "Inbox", present=False)
    pg.click("text=Trash")
    pg.wait_for_selector("#panel td:has-text('Inbox')")
    pg.click("#panel button:has-text('Restore')")
    wait_tree(pg, "Inbox")
    pg.click("text=History")
    pg.wait_for_selector("#panel li:has-text('Restore 1 node')")
