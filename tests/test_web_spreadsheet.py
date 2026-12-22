"""Web UI tests for the spreadsheet feature: Starlette HTTP API (CSRF, undo,
formulas, row/col ops, CSV, XSS, read-only) + real Chrome Playwright E2E tests
including simultaneous TUI live-sync."""

import shutil
import socket
import threading
import time

import pytest
from starlette.testclient import TestClient

from treenode.core import ops
from treenode.core.fields import Kind
from treenode.core.sheet import Sheet
from treenode.core.store import Store
from treenode.web.app import create_app

SYNC_HDR = {"X-Requested-With": "treenode", "Accept": "application/json"}


def _push(c: TestClient, op_type: str, payload: dict, op_id: str, ts: str = "2030-01-01T00:00:01Z"):
    return c.post(
        "/api/sync/push",
        json={"client_id": "sheet-test", "ops": [{"op_id": op_id, "type": op_type, "ts": ts, "payload": payload}]},
        headers=SYNC_HDR,
    )


# =============================================================================
# HTTP API & Template Tests (TestClient)
# =============================================================================

@pytest.fixture
def client(tmp_path):
    db = tmp_path / "web_sheet.db"
    store = Store.open(db)
    n = ops.create_node(store, "Finance")
    did = ops.add_field_def(store, "node", n, "Budget", Kind.SPREADSHEET)
    ops.update_sheet(
        store, n, did,
        Sheet.empty().set_cell(0, 0, "Item").set_cell(0, 1, "Cost")
        .set_cell(1, 0, "Host").set_cell(1, 1, "12.50")
        .set_cell(2, 0, "Domain").set_cell(2, 1, "10")
        .set_cell(3, 0, "Total").set_cell(3, 1, "=SUM(B2:B3)"),
    )
    app = create_app(store)
    with TestClient(app) as c:
        yield c, store, n, did
    store.close()


def test_web_sheet_get_preview_and_csrf(client):
    c, store, n, did = client

    # SPA routes render spa.html with Frame-1 bootstrap containing spreadsheet field & formula
    for url in ("/home", f"/node/{n}", f"/node/{n}/sheet/{did}"):
        r = c.get(url)
        assert r.status_code == 200
        assert 'id="tn-bootstrap"' in r.text
        assert "=SUM(B2:B3)" in r.text

    # Missing node or field still serves SPA cleanly (SPA renders GoneView)
    assert c.get("/node/9999/sheet/1").status_code == 200
    assert c.get(f"/node/{n}/sheet/9999").status_code == 200

    # CSRF enforced on POST endpoints
    assert c.post("/api/sync/push", json={"client_id": "x", "ops": []}).status_code == 403


def test_web_sheet_api_mutations_undo_csv_and_xss(client):
    c, store, n, did = client

    # Set cell with formula & verify recalculation via sheet.update sync op
    sh = ops.node_values(store, n)[did].set_cell(1, 1, "40")
    r = _push(c, "sheet.update", {"node_id": n, "def_id": did, "sheet_json": sh.dumps(), "label": "Set B2"}, "s1", "2030-01-01T00:00:01Z")
    assert r.status_code == 200 and r.json()["ok"] is True
    ev = ops.node_values(store, n)[did].evaluate()
    assert ev["B2"].display == "40" and ev["B4"].display == "50"

    # Paste with relative formula shifting + insert/delete rows & cols
    sh2 = ops.node_values(store, n)[did].paste_block(1, 2, [["=B1*2"]], src_origin=(0, 2))
    r = _push(c, "sheet.update", {"node_id": n, "def_id": did, "sheet_json": sh2.dumps(), "label": "Paste"}, "s2", "2030-01-01T00:00:02Z")
    assert r.status_code == 200
    assert ops.node_values(store, n)[did].evaluate()["C2"].display == "80"

    sh3 = ops.node_values(store, n)[did].insert_row(2)
    _push(c, "sheet.update", {"node_id": n, "def_id": did, "sheet_json": sh3.dumps(), "label": "Insert row"}, "s3", "2030-01-01T00:00:03Z")
    assert ops.node_values(store, n)[did].cells["B5"] == "=SUM(B2:B4)"

    sh4 = ops.node_values(store, n)[did].delete_row(2)
    _push(c, "sheet.update", {"node_id": n, "def_id": did, "sheet_json": sh4.dumps(), "label": "Delete row"}, "s4", "2030-01-01T00:00:04Z")
    assert ops.node_values(store, n)[did].cells["B4"] == "=SUM(B2:B3)"

    # Import CSV + Undo reverts it!
    sh_csv = Sheet.from_csv("A,B\n10,20\n,=A2+B2\n")
    _push(c, "sheet.update", {"node_id": n, "def_id": did, "sheet_json": sh_csv.dumps(), "label": "Import CSV"}, "s5", "2030-01-01T00:00:05Z")
    assert ops.node_values(store, n)[did].evaluate()["B3"].display == "30"
    assert "Total,50" not in ops.node_values(store, n)[did].to_csv(evaluated=True)

    r_undo = _push(c, "undo", {}, "s6", "2030-01-01T00:00:06Z")
    assert r_undo.status_code == 200
    assert r_undo.json()["results"][0]["label"] == "Import CSV"
    assert ops.node_values(store, n)[did].get_raw(0, 0) == "Item"
    assert "Total,50," in ops.node_values(store, n)[did].to_csv(evaluated=True)
    assert "Total,=SUM(B2:B3)," in ops.node_values(store, n)[did].to_csv(evaluated=False)

    # XSS safety: </script> inside a cell must never break out of <script id="tn-bootstrap">
    payload = "</script><img src=x onerror=alert(1)>"
    sh_xss = ops.node_values(store, n)[did].set_cell(0, 0, payload)
    r = _push(c, "sheet.update", {"node_id": n, "def_id": did, "sheet_json": sh_xss.dumps(), "label": "XSS"}, "s7", "2030-01-01T00:00:07Z")
    assert r.status_code == 200
    html_page = c.get(f"/node/{n}/sheet/{did}").text
    assert "</script><img" not in html_page
    assert "\\u003c/script\\u003e" in html_page
    details_html = c.get(f"/node/{n}").text
    assert "<img src=x" not in details_html

    # Malformed sheet_json returns per-op error (never 500)
    resp = _push(c, "sheet.update", {"node_id": n, "def_id": did, "sheet_json": "{not valid json"}, "s8", "2030-01-01T00:00:08Z")
    assert resp.status_code == 200
    assert resp.json()["results"][0]["status"] == "error"


def test_web_sheet_readonly_rejects_edits(tmp_path):
    db = tmp_path / "ro_web.db"
    s = Store.open(db)
    n = ops.create_node(s, "RO")
    did = ops.add_field_def(s, "node", n, "Sheet", Kind.SPREADSHEET)
    s.close()

    ro = Store.open(db, readonly=True)
    try:
        with TestClient(create_app(ro)) as c:
            r = _push(c, "sheet.update", {"node_id": n, "def_id": did, "sheet_json": Sheet.empty().set_cell(0, 0, "1").dumps()}, "ro1")
            assert r.status_code == 403
            assert r.json()["ok"] is False
    finally:
        ro.close()


def test_web_undo_noops_and_single_step_type_style(store):
    n = ops.create_node(store, "UndoWeb")
    did = ops.add_field_def(store, "node", n, "Sheet", Kind.SPREADSHEET)
    tid = ops.create_type(store, "Task")

    with TestClient(create_app(store)) as c:
        # 1. type.style (icon + color + tags) is ONE undo step
        r_style = _push(c, "type.style", {"type_id": tid, "icon": "★", "color": "#ff0000", "tags": ["work", "urgent"]}, "u1", "2030-01-01T00:00:01Z")
        assert r_style.status_code == 200
        r = _push(c, "undo", {}, "u2", "2030-01-01T00:00:02Z")
        assert r.json()["results"][0]["label"] == "Edit type"
        t = store.get("type", tid)
        assert t["icon"] is None and t["color"] is None
        assert store.read("SELECT tag FROM type_default_tag WHERE type_id = ?", (tid,)) == []

        # 2. No-op spreadsheet update preserves redo
        sh1 = Sheet.empty().set_cell(0, 0, "42")
        sh2 = sh1.set_cell(0, 1, "99")
        _push(c, "sheet.update", {"node_id": n, "def_id": did, "sheet_json": sh1.dumps(), "label": "Set A1"}, "u3", "2030-01-01T00:00:03Z")
        _push(c, "sheet.update", {"node_id": n, "def_id": did, "sheet_json": sh2.dumps(), "label": "Set B1"}, "u4", "2030-01-01T00:00:04Z")
        _push(c, "undo", {}, "u5", "2030-01-01T00:00:05Z")  # undo B1='99'
        # Redo must restore B1='99'!
        r = _push(c, "redo", {}, "u6", "2030-01-01T00:00:06Z")
        assert r.json()["results"][0]["label"] == "Set B1"
        assert ops.node_values(store, n)[did].get_raw(0, 1) == "99"

        # 3. Undoing Add field removes sheet def and Redo restores it
        _push(c, "field_def.add", {"temp_id": -1, "owner_kind": "node", "owner_id": n, "name": "TempSheet", "kind": "spreadsheet"}, "u7", "2030-01-01T00:00:07Z")
        assert any(d.name == "TempSheet" for d in ops.spreadsheet_fields(store, n))
        _push(c, "undo", {}, "u8", "2030-01-01T00:00:08Z")
        assert not any(d.name == "TempSheet" for d in ops.spreadsheet_fields(store, n))
        _push(c, "redo", {}, "u9", "2030-01-01T00:00:09Z")
        assert any(d.name == "TempSheet" for d in ops.spreadsheet_fields(store, n))


# =============================================================================
# Real Chrome Playwright End-to-End Tests
# =============================================================================

CHROME = shutil.which("google-chrome") or shutil.which("chromium") or shutil.which("chrome")


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.mark.skipif(CHROME is None, reason="needs Chrome")
def test_browser_spreadsheet_full_workflow_and_tui_sync(tmp_path):
    import uvicorn
    from playwright.sync_api import sync_playwright

    db = tmp_path / "e2e_sheet.db"
    seed = Store.open(db)
    nid = ops.create_node(seed, "Quarterly")
    seed.close()

    web_store = Store.open(db, session="web")
    tui_store = Store.open(db)
    port = _free_port()
    srv = uvicorn.Server(uvicorn.Config(create_app(web_store), host="127.0.0.1",
                                        port=port, log_level="warning"))
    th = threading.Thread(target=srv.run, daemon=True)
    th.start()
    for _ in range(100):
        if srv.started:
            break
        time.sleep(0.05)

    base = f"http://127.0.0.1:{port}"
    errors: list[str] = []
    try:
        with sync_playwright() as pw:
            browser = pw.chromium.launch(executable_path=CHROME, args=["--no-sandbox"])
            pg = browser.new_page(viewport={"width": 1300, "height": 900})
            pg.on("pageerror", lambda e: errors.append(str(e)))
            pg.on("dialog", lambda d: d.accept())

            # 1. Open node and add a spreadsheet field
            pg.goto(f"{base}/node/{nid}")
            pg.wait_for_selector("#panel input[aria-label=name]")
            pg.fill("#panel input[placeholder='new field name']", "Expenses")
            pg.select_option("#panel select[name=kind]", "spreadsheet")
            pg.click("#panel button:has-text('Add field')")
            pg.wait_for_selector("a:has-text('Open spreadsheet')")

            # 2. Open full spreadsheet view
            pg.click("a:has-text('Open spreadsheet')")
            pg.wait_for_selector("#tn-sheet-app")
            assert f"/node/{nid}/sheet/" in pg.url

            # 3. Direct typing into A1 -> ArrowDown commits and moves to A2;
            #    verify inline editor does NOT temporarily change column width!
            pg.click("td[data-coord='A1']")
            w_before = pg.eval_on_selector("td[data-coord='A1']", "el => el.getBoundingClientRect().width")
            pg.keyboard.type("15")
            w_during = pg.eval_on_selector("td[data-coord='A1']", "el => el.getBoundingClientRect().width")
            assert abs(w_during - w_before) < 1.0, f"column width jumped while typing: {w_before} -> {w_during}"
            pg.keyboard.press("ArrowDown")
            pg.wait_for_function("() => document.querySelector(\"td[data-coord='A1']\").textContent === '15'")
            w_after = pg.eval_on_selector("td[data-coord='A1']", "el => el.getBoundingClientRect().width")
            assert abs(w_after - w_before) < 1.0
            assert pg.inner_text("[data-sheet-addr]") == "A2"

            pg.keyboard.type("25")
            pg.keyboard.press("ArrowRight")
            pg.wait_for_function("() => document.querySelector(\"td[data-coord='A2']\").textContent === '25'")
            assert pg.inner_text("[data-sheet-addr]") == "B2"

            # Explicit edit on A1 (Enter) lets ArrowLeft move caret without committing
            pg.click("td[data-coord='A1']")
            pg.keyboard.press("Enter")
            pg.keyboard.press("ArrowLeft")
            pg.keyboard.type("0")
            pg.keyboard.press("Backspace")  # back to 15
            pg.keyboard.press("ArrowDown")  # ArrowDown commits and moves to A2
            pg.wait_for_function("() => document.querySelector(\"td[data-coord='A1']\").textContent === '15'")
            assert pg.inner_text("[data-sheet-addr]") == "A2"

            # Move to A3 and edit via formula bar
            pg.click("td[data-coord='A3']")
            pg.fill("input[aria-label='formula']", "=SUM(A1:A2)")
            pg.press("input[aria-label='formula']", "Enter")
            pg.wait_for_function("() => document.querySelector(\"td[data-coord='A3']\").textContent === '40'")

            # Verify TUI store sees the exact web edit!
            tui_store.sync()
            sfields = ops.spreadsheet_fields(tui_store, nid)
            assert len(sfields) == 1
            did = sfields[0].id
            assert ops.node_values(tui_store, nid)[did].evaluate()["A3"].display == "40"

            # 4. Shift+Click range selection A1:A3 shows live sum & avg
            pg.click("td[data-coord='A1']")
            pg.click("td[data-coord='A3']", modifiers=["Shift"])
            stats_text = pg.inner_text("[data-sheet-stats]")
            assert "sum=80" in stats_text

            # 5. Insert row below A1 -> formula shifts from A3 to A4 (=SUM(A1:A3))
            pg.click("td[data-coord='A1']")
            pg.click("button[data-sheet-act='row-ins']")
            pg.wait_for_function("() => document.querySelector(\"td[data-coord='A4']\").textContent === '40'")

            # 6. Toolbar Undo reverts row insert!
            pg.click("[aria-label='Undo']")
            pg.wait_for_function("() => document.querySelector(\"td[data-coord='A3']\").textContent === '40'")

            # 7. Reload page preserves full sheet
            pg.reload()
            pg.wait_for_selector("#tn-sheet-app")
            assert pg.inner_text("td[data-coord='A3']") == "40"

            # 8. Simultaneous TUI edit propagates live to browser via poll!
            cur_sheet = ops.node_values(tui_store, nid)[did]
            ops.update_sheet(tui_store, nid, did, cur_sheet.set_cell(0, 0, "100"), label="TUI edit A1")
            pg.wait_for_function(
                "() => document.querySelector(\"td[data-coord='A3']\").textContent === '125'",
                timeout=8000,
            )

            # 9. Copy/paste with formula shifting, double-click edit, header click, Delete clear
            pg.click("td[data-coord='B1']")
            pg.keyboard.type("=A1*2")
            pg.keyboard.press("Enter")
            pg.wait_for_function("() => document.querySelector(\"td[data-coord='B1']\").textContent === '200'")
            # Copy B1 (=A1*2) and paste to B2 -> shifts to =A2*2 (=50)
            pg.click("td[data-coord='B1']")
            pg.keyboard.press("Control+c")
            pg.click("td[data-coord='B2']")
            pg.keyboard.press("Control+v")
            pg.wait_for_function("() => document.querySelector(\"td[data-coord='B2']\").textContent === '50'")
            # Delete B2 clears it
            pg.keyboard.press("Delete")
            pg.wait_for_function("() => document.querySelector(\"td[data-coord='B2']\").textContent === ''")
            # Double-click inline edit on C1 (also test wide-text cell doesn't shrink while editing)
            pg.dblclick("td[data-coord='C1']")
            pg.wait_for_selector("input.tn-sheet-inline")
            pg.keyboard.type("Long column header value")
            pg.keyboard.press("Enter")
            pg.wait_for_function("() => document.querySelector(\"td[data-coord='C1']\").textContent === 'Long column header value'")
            w_wide_before = pg.eval_on_selector("td[data-coord='C1']", "el => el.getBoundingClientRect().width")
            pg.dblclick("td[data-coord='C1']")
            pg.wait_for_selector("input.tn-sheet-inline")
            w_wide_during = pg.eval_on_selector("td[data-coord='C1']", "el => el.getBoundingClientRect().width")
            assert abs(w_wide_during - w_wide_before) < 1.0, f"wide column shrank while editing: {w_wide_before} -> {w_wide_during}"
            pg.keyboard.press("Escape")
            # Clicking column header moves cursor to that column
            pg.click("th.tn-sheet-colhdr[data-col='3']")
            assert pg.inner_text("[data-sheet-addr]").startswith("D")

            # 10. Formula Point mode: click-drag range, Shift+Click, keyboard arrows, F4, Escape, auto-close ')'
            pg.click("button[data-sheet-act='import-toggle']")
            pg.fill("[data-sheet-import-text]", "10,2\n20,3\n30,4\n")
            pg.click("button[data-sheet-act='import-apply']")
            pg.wait_for_function("() => document.querySelector(\"td[data-coord='A3']\").textContent === '30'")

            # 10a. Mouse click-drag range picking in inline edit + auto-close ')'
            pg.click("td[data-coord='A4']")
            pg.keyboard.type("=SUM(")
            pg.wait_for_selector("input.tn-sheet-inline")
            a1_box = pg.locator("td[data-coord='A1']").bounding_box()
            a3_box = pg.locator("td[data-coord='A3']").bounding_box()
            pg.mouse.move(a1_box["x"] + a1_box["width"] / 2, a1_box["y"] + a1_box["height"] / 2)
            pg.mouse.down()
            pg.mouse.move(a3_box["x"] + a3_box["width"] / 2, a3_box["y"] + a3_box["height"] / 2)
            pg.mouse.up()
            assert pg.input_value("input.tn-sheet-inline") == "=SUM(A1:A3"
            assert pg.locator("td.tn-cell-point").count() == 1
            assert pg.locator("td.tn-cell-point-range").count() == 3
            pg.keyboard.press("F4")
            assert pg.input_value("input.tn-sheet-inline") == "=SUM($A$1:$A$3"
            pg.keyboard.press("Enter")
            pg.wait_for_function("() => document.querySelector(\"td[data-coord='A4']\").textContent === '60'")

            # 10b. Keyboard arrow + Shift+Arrow picking + operator '+' + Escape undo pick in B4
            pg.click("td[data-coord='B4']")
            pg.keyboard.type("=")
            pg.keyboard.press("ArrowUp")           # picks B3
            assert pg.input_value("input.tn-sheet-inline") == "=B3"
            pg.keyboard.press("Shift+ArrowUp")     # extends to B2:B3 -> then '+' accepts? Let's test single + single
            pg.keyboard.press("ArrowUp")           # unshifted collapses to B1 (wait: B2 -> B1)
            pg.keyboard.press("Escape")            # restores '='
            assert pg.input_value("input.tn-sheet-inline") == "="
            pg.keyboard.press("ArrowUp")           # B3 (4)
            pg.keyboard.type("+")                  # accepts B3, appends '+'
            pg.keyboard.press("ArrowLeft")         # A4 (60)
            assert pg.input_value("input.tn-sheet-inline") == "=B3+A4"
            pg.keyboard.press("Enter")
            pg.wait_for_function("() => document.querySelector(\"td[data-coord='B4']\").textContent === '64'")

            # 10c. Picking from the top formula bar via click + Shift+Click
            pg.click("td[data-coord='C1']")
            pg.click("input[aria-label='formula']")
            pg.fill("input[aria-label='formula']", "=SUM(")
            pg.click("td[data-coord='B1']")
            pg.click("td[data-coord='B3']", modifiers=["Shift"])
            assert pg.input_value("input[aria-label='formula']") == "=SUM(B1:B3"
            pg.press("input[aria-label='formula']", "Enter")
            pg.wait_for_function("() => document.querySelector(\"td[data-coord='C1']\").textContent === '9'")

            # 10d. External clipboard paste wins even after an earlier in-sheet Ctrl+C!
            pg.click("td[data-coord='D1']")
            pg.evaluate("""() => {
                const wrap = document.querySelector('[data-sheet-wrap]');
                const dt = new DataTransfer();
                dt.setData('text/plain', 'ExtA\\tExtB\\n5\\t6');
                wrap.dispatchEvent(new ClipboardEvent('paste', {clipboardData: dt, bubbles: true, cancelable: true}));
            }""")
            pg.wait_for_function("() => document.querySelector(\"td[data-coord='E2']\").textContent === '6'")
            assert pg.inner_text("td[data-coord='D1']") == "ExtA"
            assert pg.inner_text("td[data-coord='E1']") == "ExtB"
            assert pg.inner_text("td[data-coord='D2']") == "5"

            # 10e. Normal-mode click-and-drag range selection + tiling formula paste + Ctrl+D Fill Down
            pg.click("td[data-coord='C1']")
            pg.keyboard.type("=A1*B1")
            pg.keyboard.press("Enter")
            pg.wait_for_function("() => document.querySelector(\"td[data-coord='C1']\").textContent === '20'")
            # Copy C1 (=A1*B1), click-drag C2..C3 in Normal mode, paste -> fills C2 (=A2*B2=60) and C3 (=A3*B3=120)!
            pg.click("td[data-coord='C1']")
            pg.keyboard.press("Control+c")
            c2_box = pg.locator("td[data-coord='C2']").bounding_box()
            c3_box = pg.locator("td[data-coord='C3']").bounding_box()
            pg.mouse.move(c2_box["x"] + c2_box["width"] / 2, c2_box["y"] + c2_box["height"] / 2)
            pg.mouse.down()
            pg.mouse.move(c3_box["x"] + c3_box["width"] / 2, c3_box["y"] + c3_box["height"] / 2)
            pg.mouse.up()
            assert pg.inner_text("[data-sheet-addr]") == "C2:C3"
            pg.keyboard.press("Control+v")
            pg.wait_for_function("() => document.querySelector(\"td[data-coord='C3']\").textContent === '120'")
            assert pg.inner_text("td[data-coord='C2']") == "60"
            assert pg.inner_text("td[data-coord='C3']") == "120"

            # Ctrl+D Fill Down: put '=A1+B1' in F1, drag F1:F3, press Control+d -> fills F2=23, F3=34
            pg.click("td[data-coord='F1']")
            pg.keyboard.type("=A1+B1")
            pg.keyboard.press("Enter")
            pg.wait_for_function("() => document.querySelector(\"td[data-coord='F1']\").textContent === '12'")
            f1_box = pg.locator("td[data-coord='F1']").bounding_box()
            f3_box = pg.locator("td[data-coord='F3']").bounding_box()
            pg.mouse.move(f1_box["x"] + f1_box["width"] / 2, f1_box["y"] + f1_box["height"] / 2)
            pg.mouse.down()
            pg.mouse.move(f3_box["x"] + f3_box["width"] / 2, f3_box["y"] + f3_box["height"] / 2)
            pg.mouse.up()
            pg.keyboard.press("Control+d")
            pg.wait_for_function("() => document.querySelector(\"td[data-coord='F3']\").textContent === '34'")
            assert pg.inner_text("td[data-coord='F2']") == "23"

            # 11. Import CSV via UI box
            pg.click("button[data-sheet-act='import-toggle']")
            pg.fill("[data-sheet-import-text]", "Item,Val\nX,3\nY,4\nSum,=SUM(B2:B3)")
            pg.click("button[data-sheet-act='import-apply']")
            pg.wait_for_function("() => document.querySelector(\"td[data-coord='B4']\").textContent === '7'")

            # 11b. Full-screen mode: expands grid to viewport, persists across HTMX Undo/Redo,
            #      exits on Escape, and cleans up body scroll lock on navigation
            normal_wrap = pg.locator("[data-sheet-wrap]").bounding_box()
            pg.click("button[data-sheet-act='fullscreen']")
            pg.wait_for_selector("body.tn-sheet-fullscreen")
            fs_wrap = pg.locator("[data-sheet-wrap]").bounding_box()
            assert fs_wrap["width"] > normal_wrap["width"] + 50
            assert fs_wrap["height"] > normal_wrap["height"] + 20
            assert pg.get_attribute("button[data-sheet-act='fullscreen']", "aria-pressed") == "true"

            # Full-screen persists across Undo / Redo live refresh (including after HTMX settle!)
            pg.click("#tn-sheet-app button:has-text('Undo')")
            pg.wait_for_function("() => document.querySelector(\"td[data-coord='F3']\").textContent === '34'")
            pg.wait_for_timeout(100)
            assert pg.evaluate("() => document.body.classList.contains('tn-sheet-fullscreen')") is True
            pg.click("#tn-sheet-app button:has-text('Redo')")
            pg.wait_for_function("() => document.querySelector(\"td[data-coord='B4']\").textContent === '7'")
            pg.wait_for_timeout(100)
            assert pg.evaluate("() => document.body.classList.contains('tn-sheet-fullscreen')") is True

            # Escape on grid exits full-screen mode
            pg.click("td[data-coord='A1']")
            pg.keyboard.press("Escape")
            assert pg.evaluate("() => document.body.classList.contains('tn-sheet-fullscreen')") is False
            assert pg.get_attribute("button[data-sheet-act='fullscreen']", "aria-pressed") == "false"

            # 11c. Clicking Undo while inline-editing or with Import CSV open does NOT race or block refresh
            pg.click("td[data-coord='A1']")
            pg.keyboard.type("9999")  # uncommitted inline edit
            pg.wait_for_selector("input.tn-sheet-inline")
            pg.click("[aria-label='Undo']")  # must cancel inline edit, undo CSV import, NOT commit '9999'!
            pg.wait_for_function("() => document.querySelector(\"td[data-coord='F3']\").textContent === '34'")
            pg.wait_for_timeout(80)
            assert pg.inner_text("td[data-coord='A1']") != "9999"
            # Open Import CSV box (sets data-sheet-dirty), click Redo -> must NOT block swap!
            pg.click("button[data-sheet-act='import-toggle']")
            pg.wait_for_selector("[data-sheet-import-box]:not(.hidden)")
            pg.click("[aria-label='Redo']")
            pg.wait_for_function("() => document.querySelector(\"td[data-coord='B4']\").textContent === '7'")

            # Navigating away while in full-screen cleans up body full-screen class
            pg.click("button[data-sheet-act='fullscreen']")
            pg.wait_for_selector("body.tn-sheet-fullscreen")

            # 12. Back to Details shows evaluated preview table, Tree shows ⊞ quick button
            pg.click("a:has-text('← Details')")
            pg.wait_for_selector(".tn-sheet-preview")
            assert pg.evaluate("() => document.body.classList.contains('tn-sheet-fullscreen')") is False
            assert "Sum" in pg.inner_text(".tn-sheet-preview")

            # 13. Move spreadsheet field to another node via Web Details UI!
            dst_id = ops.create_node(tui_store, "ArchiveDest")
            pg.click(f"[data-field-move-toggle='{did}']")
            pg.fill(f"#field-move-box-{did} input[type=search]", "ArchiveDest")
            pg.wait_for_selector(f"#field-move-hits-{did} button:has-text('ArchiveDest')")
            pg.click(f"#field-move-hits-{did} button:has-text('ArchiveDest')")
            pg.wait_for_selector(".tn-sheet-preview", state="detached")
            # The page updates before the server has the edit.
            deadline = time.monotonic() + 6
            while ops.spreadsheet_fields(tui_store, nid) and time.monotonic() < deadline:
                time.sleep(0.05)
                tui_store.sync()
            assert ops.spreadsheet_fields(tui_store, nid) == []
            moved_fields = ops.spreadsheet_fields(tui_store, dst_id)
            assert len(moved_fields) == 1
            assert ops.node_values(tui_store, dst_id)[moved_fields[0].id].evaluate()["B4"].display == "7"

            # Undo moves it back!
            pg.click("[aria-label='Undo']")
            pg.wait_for_selector(".tn-sheet-preview")

            pg.click("button[aria-label='Tree']")
            pg.wait_for_selector("#tree a[aria-label='Open spreadsheet Expenses']")

            assert errors == []
            browser.close()
    finally:
        srv.should_exit = True
        th.join(timeout=5)
        tui_store.close()
        web_store.close()
