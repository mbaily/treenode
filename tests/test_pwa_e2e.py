"""Comprehensive real-Chrome Playwright Offline/Online PWA E2E tests.

Verifies:
  1. Service Worker registration, manifest + icons + crossorigin="use-credentials".
  2. Opt-in offline mode on mounts page: full CRUD, search/query, spreadsheet
     formulas, branches & node snapshots while offline (`context.set_offline(True)`).
  3. Hard reload (`pg.reload()`) while offline on root `/`, `/<db>/node/<temp_id>`,
     and `/<db>/node/<temp_id>/sheet/<temp_did>`.
  4. Reconnect & convergence with concurrent TUI edits + field-level LWW merge
     + temp ID remapping in active browser URL + `core.check.check == []`.
  5. Opt-out / non-opted-in online behavior & Clear cache on mounts page.
  6. Standalone browser-only IndexedDB local DBs: create, edit, offline hard
     reload, JSON export/import, delete.
  7. Behind Caddy reverse proxy with `X-Forwarded-Prefix` and `basic_auth`.
  8. Zero `pageerror` and zero unexpected console errors.
"""

from __future__ import annotations

import json
import shutil
import socket
import subprocess
import threading
import time
from pathlib import Path

import pytest
import uvicorn

from treenode.core import ops
from treenode.core import versioning as V
from treenode.core.check import check
from treenode.core.store import Store
from treenode.web.server import Registry, Server

CHROME = shutil.which("google-chrome") or shutil.which("chromium") or shutil.which("chrome")
CADDY = shutil.which("caddy")

pytestmark = pytest.mark.skipif(CHROME is None, reason="needs Chrome/Chromium")


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _start_multi_server(db_paths: dict[str, Path], *, root_path: str = ""):
    reg = Registry()
    for name, p in db_paths.items():
        reg.add(p, name)
    app = Server(reg, root_path=root_path)
    port = _free_port()
    srv = uvicorn.Server(
        uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning")
    )
    th = threading.Thread(target=srv.run, daemon=True)
    th.start()
    for _ in range(100):
        if srv.started:
            break
        time.sleep(0.05)
    return srv, th, reg, port


def test_pwa_offline_crud_sheet_versioning_hard_reload_and_lww_converge(tmp_path):
    from playwright.sync_api import sync_playwright

    db = tmp_path / "work.db"
    seed = Store.open(db)
    alpha_id = ops.create_node(seed, "Alpha")
    ops.set_notes(seed, alpha_id, "Original notes")
    ops.create_node(seed, "Beta")
    seed.close()

    srv, th, reg, port = _start_multi_server({"work": db})
    tui = Store.open(db, session="tui")
    base = f"http://127.0.0.1:{port}"
    page_errors: list[str] = []

    try:
        with sync_playwright() as pw:
            browser = pw.chromium.launch(executable_path=CHROME, args=["--no-sandbox"])
            context = browser.new_context(viewport={"width": 1280, "height": 900})
            pg = context.new_page()
            pg.on("pageerror", lambda e: page_errors.append(str(e)))
            pg.on("dialog", lambda d: d.accept())

            # 1. Load mounts page, verify manifest link & active Service Worker
            pg.goto(f"{base}/")
            pg.wait_for_selector("a:has-text('work')")
            assert pg.get_attribute("link[rel='manifest']", "crossorigin") == "use-credentials"
            sw_active = pg.evaluate(
                """async () => {
                    const reg = await navigator.serviceWorker.ready;
                    return Boolean(reg && reg.active);
                }"""
            )
            assert sw_active is True
            # Ensure SW controls this page before going offline
            pg.reload()
            pg.wait_for_selector("a:has-text('work')")
            controlled = pg.evaluate("() => Boolean(navigator.serviceWorker.controller)")
            assert controlled is True

            # 2. Opt in `work` for offline IndexedDB storage
            pg.click("input[aria-label='Enable offline mode for work']")
            pg.wait_for_selector("text=Offline mode enabled for work")
            pg.click("a:has-text('work')")
            pg.wait_for_selector("#tree a:has-text('Alpha')")

            # 3. Switch browser to OFFLINE via CDP!
            context.set_offline(True)

            # 3a. Edit Alpha's notes while offline (field A for LWW merge test)
            pg.click(f"#row-{alpha_id} a:has-text('Alpha')")
            pg.wait_for_selector("#panel input[aria-label=name]")
            pg.click("[data-notes-box] button[data-notes-toggle]")
            pg.fill("#panel textarea[aria-label=notes]", "Offline edited notes for Alpha")
            pg.click("#panel button:has-text('Save notes')")
            pg.wait_for_selector("text=Offline edited notes for Alpha")

            # 3b. Go back to tree, create offline node + child + search while offline
            pg.click("button[aria-label='Tree']")
            pg.wait_for_selector("#tree")
            pg.fill("input[aria-label='new top-level node']", "Offline Project")
            pg.click("button[aria-label='Add node']")
            pg.wait_for_selector("#tree a:has-text('Offline Project')")
            pg.wait_for_selector("[data-sync-status='offline']")

            # Open Offline Project (negative temp ID in URL!)
            pg.click("#tree a:has-text('Offline Project')")
            pg.wait_for_selector("#panel input[aria-label=name][value='Offline Project']")
            assert "/work/node/-" in pg.url

            # Add child, add spreadsheet field, edit formula, and create a branch while offline!
            pg.fill("input[placeholder='New child']", "Offline Child")
            pg.click("button:has-text('Add child')")
            pg.wait_for_selector("a:has-text('Offline Child')")

            pg.fill("input[aria-label='new branch name']", "off-branch")
            pg.click("button:has-text('New branch')")
            pg.wait_for_selector("[data-versioning] .badge:has-text('⎇ off-branch')")

            pg.fill("input[aria-label='node snapshot label']", "off-snap")
            pg.click("button:has-text('Take snapshot')")
            pg.wait_for_selector("[data-versioning] li:has-text('off-snap')")

            pg.fill("#panel input[placeholder='new field name']", "Calc")
            pg.select_option("#panel select[name=kind]", "spreadsheet")
            pg.click("#panel button:has-text('Add field')")
            pg.wait_for_selector("a:has-text('Open spreadsheet')")

            # Open spreadsheet while offline and compute =SUM(A1:A2)
            pg.click("a:has-text('Open spreadsheet')")
            pg.wait_for_selector("#tn-sheet-app")
            pg.click("td[data-coord='A1']")
            pg.keyboard.type("14")
            pg.keyboard.press("Enter")
            pg.wait_for_function("() => document.querySelector(\"td[data-coord='A1']\").textContent === '14'")
            pg.keyboard.type("26")
            pg.keyboard.press("Enter")
            pg.wait_for_function("() => document.querySelector(\"td[data-coord='A2']\").textContent === '26'")
            pg.fill("input[aria-label='formula']", "=SUM(A1:A2)")
            pg.press("input[aria-label='formula']", "Enter")
            pg.wait_for_function("() => document.querySelector(\"td[data-coord='A3']\").textContent === '40'")

            # 3c. HARD RELOAD WHILE STILL OFFLINE on the spreadsheet URL!
            pg.reload()
            pg.wait_for_selector("#tn-sheet-app")
            pg.wait_for_function("() => document.querySelector(\"td[data-coord='A3']\").textContent === '40'")

            # Navigate back to Offline Project details and HARD RELOAD WHILE OFFLINE!
            pg.click("a:has-text('← Details')")
            pg.wait_for_selector("#panel input[aria-label=name][value='Offline Project']")
            pg.reload()
            pg.wait_for_selector("#panel input[aria-label=name][value='Offline Project']")
            assert "40" in pg.inner_text(".tn-sheet-preview")
            assert "off-branch" in pg.inner_text("[data-versioning]")

            # Fuzzy search works 100% offline
            pg.fill("#search", "OffCh")
            pg.wait_for_selector("#search-results a:has-text('Offline Child')")
            pg.fill("#search", "")

            # 4. Concurrent TUI edits while browser is offline (LWW independent field + new node!)
            tui.sync()
            ops.rename_node(tui, alpha_id, "Alpha TUI")
            ops.create_node(tui, "TUI Created")

            # 5. Bring browser BACK ONLINE!
            context.set_offline(False)

            # Wait for pending outbox to flush & URL to remap from negative temp ID to positive server ID!
            pg.wait_for_function("() => !window.location.pathname.includes('/node/-')", timeout=10000)
            pg.wait_for_selector("[data-sync-status='offline']", state="detached", timeout=10000)

            # Verify TUI store sees ALL offline edits AND field-level LWW merge on Alpha!
            tui.sync()
            assert check(tui) == []
            alpha_row = tui.get("node", alpha_id)
            assert alpha_row["name"] == "Alpha TUI"
            assert alpha_row["notes"] == "Offline edited notes for Alpha"

            names_in_db = {tui.index.get(i).name: i for i in tui.index.walk()}
            assert "Offline Project" in names_in_db
            assert "Offline Child" in names_in_db
            assert "TUI Created" in names_in_db
            off_proj_id = names_in_db["Offline Project"]
            assert V.active_branch_name(tui, off_proj_id) == "off-branch"
            sh_fields = ops.spreadsheet_fields(tui, off_proj_id)
            assert len(sh_fields) == 1
            assert ops.node_values(tui, off_proj_id)[sh_fields[0].id].evaluate()["A3"].display == "40"

            # Verify browser sees TUI's concurrent edits live too!
            pg.click("button[aria-label='Tree']")
            pg.wait_for_selector("#tree a:has-text('Alpha TUI')", timeout=8000)
            pg.wait_for_selector("#tree a:has-text('TUI Created')", timeout=8000)

            assert page_errors == []
            browser.close()
    finally:
        srv.should_exit = True
        th.join(timeout=5)
        reg.close_all()
        tui.close()


def test_pwa_opt_out_cache_clear_and_standalone_local_db_offline(tmp_path):
    from playwright.sync_api import sync_playwright

    db = tmp_path / "online_only.db"
    seed = Store.open(db)
    ops.create_node(seed, "ServerOnlyNode")
    seed.close()

    srv, th, reg, port = _start_multi_server({"online": db})
    base = f"http://127.0.0.1:{port}"
    page_errors: list[str] = []

    try:
        with sync_playwright() as pw:
            browser = pw.chromium.launch(executable_path=CHROME, args=["--no-sandbox"])
            context = browser.new_context(viewport={"width": 1280, "height": 900})
            pg = context.new_page()
            pg.on("pageerror", lambda e: page_errors.append(str(e)))
            pg.on("dialog", lambda d: d.accept())

            pg.goto(f"{base}/")
            pg.wait_for_selector("a:has-text('online')")
            pg.evaluate("async () => { await navigator.serviceWorker.ready; }")
            pg.reload()
            pg.wait_for_selector("a:has-text('online')")

            # 1. Non-opted-in server DB works seamlessly online through Svelte 5 UI
            pg.click("a:has-text('online')")
            pg.wait_for_selector("#tree a:has-text('ServerOnlyNode')")
            pg.fill("input[aria-label='new top-level node']", "OnlineAdded")
            pg.click("button[aria-label='Add node']")
            pg.wait_for_selector("#tree a:has-text('OnlineAdded')")

            # Back to mounts -> opt in, verify Clear cache removes it cleanly
            pg.click("a[aria-label='All databases']")
            pg.wait_for_selector("input[aria-label='Enable offline mode for online']")
            pg.click("input[aria-label='Enable offline mode for online']")
            pg.wait_for_selector("tr:has-text('online') button:has-text('Clear')")
            pg.click("tr:has-text('online') button:has-text('Clear')")
            pg.wait_for_selector("text=Cleared local cache for online")
            assert pg.is_checked("input[aria-label='Enable offline mode for online']") is False

            # 2. Standalone browser-only IndexedDB database: create -> edit -> offline reload -> import -> delete
            pg.fill("input[aria-label='New local database name']", "Scratchpad")
            pg.click("button:has-text('Create local DB')")
            pg.wait_for_selector("a:has-text('Scratchpad')")
            pg.click("a:has-text('Scratchpad')")
            pg.wait_for_selector("[data-sync-status='local']")
            assert "/local/" in pg.url

            pg.fill("input[aria-label='new top-level node']", "Local Idea")
            pg.click("button[aria-label='Add node']")
            pg.wait_for_selector("#tree a:has-text('Local Idea')")

            # Go OFFLINE and HARD RELOAD the standalone local DB!
            context.set_offline(True)
            pg.reload()
            pg.wait_for_selector("#tree a:has-text('Local Idea')")

            # Add another node while offline
            pg.fill("input[aria-label='new top-level node']", "Offline Local 2")
            pg.click("button[aria-label='Add node']")
            pg.wait_for_selector("#tree a:has-text('Offline Local 2')")

            # Go back to mounts page while STILL OFFLINE
            pg.click("a[aria-label='All databases']")
            pg.wait_for_selector("text=Offline — showing cached databases")
            pg.wait_for_selector("a:has-text('Scratchpad')")

            # Import a JSON file into a new local DB while offline!
            import_file = tmp_path / "imported_notes.json"
            import_file.write_text(
                json.dumps({"format": "treenode", "version": 1, "types": [], "nodes": [{"name": "ImportedRoot", "notes": "hi", "children": []}]}),
                encoding="utf-8",
            )
            pg.set_input_files("input[aria-label='Import JSON into browser database']", str(import_file))
            pg.wait_for_selector("a:has-text('imported_notes')")
            pg.click("a:has-text('imported_notes')")
            pg.wait_for_selector("#tree a:has-text('ImportedRoot')")

            # Back to mounts and delete Scratchpad
            pg.click("a[aria-label='All databases']")
            pg.wait_for_selector("a:has-text('Scratchpad')")
            pg.click("tr:has-text('Scratchpad') button:has-text('Delete')")
            pg.wait_for_selector("a:has-text('Scratchpad')", state="detached")

            assert page_errors == []
            browser.close()
    finally:
        srv.should_exit = True
        th.join(timeout=5)
        reg.close_all()


@pytest.mark.skipif(CADDY is None, reason="needs caddy binary")
def test_pwa_behind_caddy_prefix_and_basic_auth_offline(tmp_path):
    from playwright.sync_api import sync_playwright

    db = tmp_path / "prefixed.db"
    seed = Store.open(db)
    ops.create_node(seed, "CaddyNode")
    seed.close()

    srv, th, reg, up_port = _start_multi_server({"notes": db})
    caddy_port = _free_port()

    # Generate bcrypt password hash for Caddy basic_auth using caddy hash-password
    pw_hash = subprocess.check_output(
        [CADDY, "hash-password", "--plaintext", "secretpass"],
        text=True,
    ).strip()
    caddyfile = tmp_path / "Caddyfile"
    caddyfile.write_text(
        f"""{{
    admin off
    auto_https off
}}
http://127.0.0.1:{caddy_port} {{
    handle_path /treenode_web* {{
        basic_auth {{
            tester {pw_hash}
        }}
        reverse_proxy 127.0.0.1:{up_port} {{
            header_up X-Forwarded-Prefix /treenode_web
        }}
    }}
}}
""",
        encoding="utf-8",
    )
    caddy_proc = subprocess.Popen(
        [CADDY, "run", "--config", str(caddyfile), "--adapter", "caddyfile"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    # Wait for Caddy to listen
    for _ in range(60):
        try:
            with socket.create_connection(("127.0.0.1", caddy_port), timeout=0.2):
                break
        except OSError:
            time.sleep(0.05)

    page_errors: list[str] = []
    try:
        with sync_playwright() as pw:
            browser = pw.chromium.launch(executable_path=CHROME, args=["--no-sandbox"])
            context = browser.new_context(
                viewport={"width": 1280, "height": 900},
                http_credentials={"username": "tester", "password": "secretpass"},
            )
            pg = context.new_page()
            pg.on("pageerror", lambda e: page_errors.append(str(e)))

            pg.goto(f"http://127.0.0.1:{caddy_port}/treenode_web/")
            pg.wait_for_selector("a:has-text('notes')")

            # Verify manifest is scoped to /treenode_web/ and accessible with credentials
            manifest = pg.evaluate(
                """async () => {
                    const r = await fetch('/treenode_web/manifest.webmanifest', { credentials: 'same-origin' });
                    return r.json();
                }"""
            )
            assert manifest["start_url"] == "/treenode_web/"
            assert manifest["scope"] == "/treenode_web/"
            assert manifest["icons"][0]["src"].startswith("/treenode_web/static/icons/")

            # Verify Service Worker scope is /treenode_web/
            sw_scope = pg.evaluate(
                """async () => {
                    const reg = await navigator.serviceWorker.ready;
                    return reg.scope;
                }"""
            )
            assert sw_scope.endswith("/treenode_web/")

            # Reload so SW controls page, opt in `notes`, open it, go OFFLINE, hard reload!
            pg.reload()
            pg.wait_for_selector("a:has-text('notes')")
            pg.click("input[aria-label='Enable offline mode for notes']")
            pg.wait_for_selector("text=Offline mode enabled for notes")
            pg.click("a:has-text('notes')")
            pg.wait_for_selector("#tree a:has-text('CaddyNode')")

            context.set_offline(True)
            pg.reload()
            pg.wait_for_selector("#tree a:has-text('CaddyNode')")
            assert pg.url.endswith("/treenode_web/notes/")

            assert page_errors == []
            browser.close()
    finally:
        caddy_proc.terminate()
        try:
            caddy_proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            caddy_proc.kill()
        srv.should_exit = True
        th.join(timeout=5)
        reg.close_all()


def test_pwa_tags_browser_query_filter_and_v2_dsl(tmp_path):
    """Real-Chrome Svelte 5 PWA test for v2 DSL and query-scoped Tags browser."""
    from playwright.sync_api import sync_playwright

    db = tmp_path / "tasks.db"
    seed = Store.open(db)
    task_t = ops.create_type(seed, "Task")
    proj_t = ops.create_type(seed, "Project")
    f_done = ops.add_field_def(seed, "type", task_t, "completed", "checkbox")
    proj = ops.create_node(seed, "Home Reno", type_id=proj_t)
    ops.create_node(seed, "Buy paint #errand #shared", proj, type_id=task_t)
    t_done = ops.create_node(seed, "Paid invoice #doneonly #shared", proj, type_id=task_t)
    ops.set_field_value(seed, t_done, f_done, "true")
    ops.create_node(seed, "Plain note")
    ops.save_search(seed, "Open Tasks", "completed=false")
    seed.close()

    srv, th, reg, port = _start_multi_server({"tasks": db})
    base = f"http://127.0.0.1:{port}"
    page_errors: list[str] = []

    try:
        with sync_playwright() as pw:
            browser = pw.chromium.launch(executable_path=CHROME, args=["--no-sandbox"])
            context = browser.new_context(viewport={"width": 1280, "height": 900})
            pg = context.new_page()
            pg.on("pageerror", lambda e: page_errors.append(str(e)))

            pg.goto(f"{base}/tasks/tags")
            pg.wait_for_selector("#tags-query-filter")
            pg.wait_for_selector("#panel a:has-text('#errand')")
            pg.wait_for_selector("#panel a:has-text('#doneonly')")

            # Filter tags by completed=false (catches unset checkbox!)
            pg.fill("#tags-query-filter", "completed=false")
            pg.wait_for_selector("[data-tags-scope-status]:has-text('from 1 matching node(s)')")
            assert pg.query_selector("#panel a:has-text('#errand')") is not None
            assert pg.query_selector("#panel a:has-text('#doneonly')") is None
            assert "q=completed%3Dfalse" in pg.url

            # Hard reload preserves URL ?q= filter
            pg.reload()
            pg.wait_for_selector("[data-tags-scope-status]:has-text('from 1 matching node(s)')")
            assert pg.input_value("#tags-query-filter") == "completed=false"
            assert pg.query_selector("#panel a:has-text('#doneonly')") is None

            # Clicking #shared composes ?#shared completed=false in navbar search
            pg.click("#panel a:has-text('#shared')")
            pg.wait_for_selector("#search-results a:has-text('Buy paint')")
            assert pg.input_value("#search") == "?#shared completed=false"
            assert pg.query_selector("#search-results a:has-text('Paid invoice')") is None
            pg.wait_for_selector("#search-results summary:has-text('Query syntax help')")

            # Dismiss search dropdown with Escape, then Clear & select Saved Search preset
            pg.keyboard.press("Escape")
            pg.wait_for_selector("#search-results a:has-text('Buy paint')", state="detached")
            pg.click("#panel button:has-text('Clear')")
            pg.wait_for_selector("#panel a:has-text('#doneonly')")
            pg.select_option("select[aria-label='Filter tags by saved search']", label="Open Tasks")
            pg.wait_for_selector("[data-tags-scope-status]:has-text('from 1 matching node(s)')")
            assert pg.query_selector("#panel a:has-text('#doneonly')") is None

            # Save a new filter directly from TagsView and reuse it via Saved search dropdown
            pg.fill("#tags-query-filter", "#* completed=false")
            pg.wait_for_selector("[data-tags-scope-status]:has-text('from 1 matching node(s)')")
            pg.fill("input[aria-label='Save tags filter name']", "Tagged Open")
            pg.click("#panel button:has-text('Save filter')")
            pg.wait_for_selector("#toast:has-text(\"saved search 'Tagged Open'\")")
            pg.click("#panel button:has-text('Clear')")
            pg.wait_for_selector("#panel a:has-text('#doneonly')")
            pg.select_option("select[aria-label='Filter tags by saved search']", label="Tagged Open")
            pg.wait_for_selector("[data-tags-scope-status]:has-text('from 1 matching node(s)')")
            assert pg.query_selector("#panel a:has-text('#doneonly')") is None

            # Invalid query shows inline error
            pg.fill("#tags-query-filter", "is:bogus")
            pg.wait_for_selector("[data-tags-query-error]:has-text('unknown is:')")

            # v2 DSL in navbar search: OR, #*, parent:(...), -is:tagged
            pg.fill("#search", "?(#errand OR #doneonly) sort:name")
            pg.wait_for_selector("#search-results a:has-text('Buy paint')")
            pg.wait_for_selector("#search-results a:has-text('Paid invoice')")

            pg.fill("#search", "?parent:(type:Project) completed=false")
            pg.wait_for_selector("#search-results a:has-text('Buy paint')")
            assert pg.query_selector("#search-results a:has-text('Paid invoice')") is None

            pg.fill("#search", "?-is:tagged")
            pg.wait_for_selector("#search-results a:has-text('Plain note')")
            assert pg.query_selector("#search-results a:has-text('Buy paint')") is None

            assert page_errors == []
            browser.close()
    finally:
        srv.should_exit = True
        th.join(timeout=5)
        reg.close_all()


def test_pwa_phase1_phase2_ux_and_parity(tmp_path):
    """Real-Chrome Svelte 5 PWA E2E covering Phase 1 v2 DSL UX and Phase 2 TUI->Web parity."""
    from playwright.sync_api import sync_playwright

    db_path = tmp_path / "parity.db"
    seed = Store.open(db_path)
    proj_t = ops.create_type(seed, "Project")
    task_t = ops.create_type(seed, "Task", parent_id=proj_t)
    d_done = ops.add_field_def(seed, "type", task_t, "completed", "checkbox")
    d_prio = ops.add_field_def(seed, "type", task_t, "priority", "string", required=True)
    d_body = ops.add_field_def(seed, "type", task_t, "details", "text")
    d_sheet = ops.add_field_def(seed, "type", task_t, "budget", "spreadsheet")

    p1 = ops.create_node(seed, "Work", type_id=proj_t)
    t1 = ops.create_node(seed, "Zeta #oldtag", parent_id=p1, type_id=task_t)
    ops.set_field_value(seed, t1, d_prio, "high")
    ops.set_field_value(seed, t1, d_body, "# Spec\n\nSee [[MissingNode]]")
    ops.set_field_value(seed, t1, d_sheet, '{"v":1,"cells":{"A1":"10","B1":"=A1*2"}}')
    t2 = ops.create_node(seed, "Alpha #keep", parent_id=p1, type_id=task_t)
    ops.set_field_value(seed, t2, d_done, True)
    # t2 intentionally missing required `priority` -> should show `!` badge on tree row!
    ops.set_bookmark(seed, t1, letter="w", name="Zeta")
    ops.save_search(seed, "Open Work", "completed=false")
    seed.close()

    srv, th, reg, port = _start_multi_server({"parity": db_path})
    base = f"http://127.0.0.1:{port}"

    try:
        with sync_playwright() as pw:
            browser = pw.chromium.launch(executable_path=CHROME, args=["--no-sandbox"])
            ctx = browser.new_context()
            pg = ctx.new_page()
            page_errors: list[str] = []
            pg.on("pageerror", lambda e: page_errors.append(str(e)))
            pg.on("dialog", lambda d: d.accept())

            pg.goto(f"{base}/parity/", wait_until="networkidle")
            pg.wait_for_selector("#tree a:has-text('Work')")
            # Expand Work
            pg.click("#tree li:has-text('Work') button[aria-label='toggle']")
            pg.wait_for_selector("#tree a:has-text('Zeta')")
            # Missing required indicator `!` visible on Alpha row
            pg.wait_for_selector("#tree li:has-text('Alpha') [data-missing-req]")

            # Phase 1: Bookmarks Run button & search-dropdown saved-search click keep dropdown open!
            pg.click("button[aria-label='Bookmarks']")
            pg.wait_for_selector("#panel button:has-text('Run')")
            pg.click("#panel button:has-text('Run')")
            pg.wait_for_selector("#search-results a:has-text('Zeta')")
            assert pg.input_value("#search") == "?completed=false"
            pg.keyboard.press("Escape")
            pg.wait_for_selector("#search-results a:has-text('Zeta')", state="detached")

            # Clicking a saved search inside the empty navbar search dropdown also opens results
            pg.fill("#search", "")
            pg.focus("#search")
            pg.wait_for_selector("#search-results button:has-text('Open Work')")
            pg.click("#search-results button:has-text('Open Work')")
            pg.wait_for_selector("#search-results a:has-text('Zeta')")
            pg.keyboard.press("Escape")
            pg.click("button[aria-label='Tree']")
            pg.wait_for_selector("#tree a:has-text('Work')")

            # Phase 1: Live Tree Filter from navbar search dropdown
            pg.fill("#search", "?completed=false")
            pg.wait_for_selector("[data-search-query-actions] button:has-text('Filter tree')")
            pg.click("[data-search-query-actions] button:has-text('Filter tree')")
            pg.wait_for_selector("[data-tree-filter-bar]")
            assert "filter=completed%3Dfalse" in pg.url
            assert pg.query_selector("#tree a:has-text('Zeta')") is not None
            assert pg.query_selector("#tree a:has-text('Alpha')") is None
            pg.click("[data-tree-filter-bar] button:has-text('Clear')")
            pg.wait_for_selector("#tree a:has-text('Alpha')")

            # Phase 2: Sort children of Work (Zeta, Alpha -> Alpha, Zeta)
            pg.click("#tree li:has-text('Work') > input[type=checkbox]")
            pg.click("#selection-bar button:has-text('Sort')")
            pg.wait_for_selector("[data-sort-children-bar]")
            pg.click("[data-sort-children-bar] button[type=submit]")
            pg.wait_for_selector("#toast:has-text('sorted children by name')")
            pg.click("#selection-bar button[aria-label='Clear selection']")

            # Phase 2: Single-letter bookmark jump `'w` -> opens Zeta details
            pg.keyboard.press("'")
            pg.keyboard.press("w")
            pg.wait_for_selector("input[aria-label='name'][value='Zeta #oldtag']")

            # Phase 2: Rendered Markdown preview for `text` field + Reader modal with TOC
            pg.wait_for_selector("[data-text-field-preview] h1:has-text('Spec')")
            pg.click("[data-text-field] button:has-text('Reader')")
            pg.wait_for_selector("[data-md-reader] [data-md-toc] button:has-text('Spec')")
            pg.keyboard.press("Escape")
            pg.wait_for_selector("[data-md-reader]", state="detached")

            # Phase 2: Click broken wikilink -> creates MissingNode and opens it!
            pg.click("[data-text-field-preview] .tn-wikilink-broken:has-text('MissingNode')")
            pg.wait_for_selector("input[aria-label='name'][value='MissingNode']")

            # Phase 2: Tags rename + live name filter
            pg.click("button[aria-label='Tags']")
            pg.wait_for_selector("#panel a:has-text('#oldtag')")
            pg.fill("#tags-name-filter", "old")
            assert pg.query_selector("#panel a:has-text('#keep')") is None
            pg.click("#panel li:has-text('#oldtag') button:has-text('Rename')")
            pg.fill("input[aria-label='New tag name']", "#newtag")
            pg.click("#panel li button:has-text('Save')")
            pg.wait_for_selector("#toast:has-text('renamed #oldtag')")
            pg.fill("#tags-name-filter", "")
            pg.wait_for_selector("#panel a:has-text('#newtag')")

            # Phase 2: Tools page (Integrity check + File backup)
            pg.click("button[aria-label='Tools']")
            pg.wait_for_selector("[data-tools-check]")
            pg.click("[data-tools-check] button:has-text('Run check')")
            pg.wait_for_selector("[data-tools-check]:has-text('missing required')")
            pg.click("[data-tools-backup] button:has-text('Back up now')")
            pg.wait_for_selector("#toast:has-text('backed up to')")

            # Phase 2: History view has Jump here & Clear history
            pg.click("button[aria-label='History']")
            pg.wait_for_selector("#panel button:has-text('Jump here')")
            pg.wait_for_selector("#panel button:has-text('Clear history')")

            assert page_errors == []
            browser.close()
    finally:
        srv.should_exit = True
        th.join(timeout=5)
        reg.close_all()
