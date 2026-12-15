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
import re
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
            offline_url = pg.url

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
            _wait_idb_has(pg, "=SUM(A1:A2)")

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

            # A history entry saved offline still points at the negative ID.
            pg.evaluate("url => { history.pushState(null, '', url); history.back(); }", offline_url)
            pg.wait_for_function("() => !location.pathname.includes('/node/-')")
            pg.go_forward()
            pg.wait_for_function("id => location.pathname.endsWith('/node/' + id)", arg=off_proj_id, timeout=5000)
            pg.wait_for_selector("#panel input[aria-label=name][value='Offline Project']")

            assert page_errors == []
            browser.close()
    finally:
        srv.should_exit = True
        th.join(timeout=5)
        reg.close_all()
        tui.close()


def _wait_idb_has(pg, text: str, timeout: float = 10.0) -> None:
    """Wait until some record stored in the PWA's IndexedDB contains text.

    The UI updates before the IndexedDB write commits, and a reload aborts a
    write still in progress, so tests must wait for it before reloading.
    (Polls with page.evaluate, which awaits the promise; wait_for_function
    would treat the returned promise itself as truthy.)"""
    check = """text => new Promise(resolve => {
        const req = indexedDB.open('treenode_pwa_v1');
        req.onerror = () => resolve(false);
        req.onsuccess = () => {
            const db = req.result;
            // One record per row (see frontend/src/lib/idb.ts)
            const all = db.transaction('rows', 'readonly').objectStore('rows').getAll();
            all.onerror = () => { db.close(); resolve(false); };
            all.onsuccess = () => {
                db.close();
                resolve(all.result.some(r => JSON.stringify(r).includes(text)));
            };
        };
    })"""
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if pg.evaluate(check, text) is True:
            return
        time.sleep(0.1)
    raise AssertionError(f"IndexedDB never stored {text!r}")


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
            # The row renders before the IndexedDB write commits; reloading
            # earlier would abort that transaction.
            _wait_idb_has(pg, "Local Idea")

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


def test_pwa_upgrades_v1_indexeddb_to_per_row_storage(tmp_path):
    """A local DB saved by the old one-record-per-database layout (IndexedDB v1)
    must survive the upgrade to per-row records, and stay editable after it."""
    from playwright.sync_api import sync_playwright

    db = tmp_path / "x.db"
    Store.open(db).close()
    srv, th, reg, port = _start_multi_server({"x": db})
    base = f"http://127.0.0.1:{port}"
    page_errors: list[str] = []
    try:
        with sync_playwright() as pw:
            browser = pw.chromium.launch(executable_path=CHROME, args=["--no-sandbox"])
            pg = browser.new_page()
            pg.on("pageerror", lambda e: page_errors.append(str(e)))
            # A blank same-origin page, so no app code opens IndexedDB at v2 first.
            pg.goto(f"{base}/static/app.css")
            pg.evaluate(
                """() => new Promise((resolve, reject) => {
                    const dbKey = 'local:legacy0001';
                    const node = (id, name, position) => ({
                        id, parent_id: null, position, type_id: 1, name, notes: '', expanded: 0,
                        created_at: '2026-01-01T00:00:00.000000Z', modified_at: '2026-01-01T00:00:00.000000Z',
                        deleted_at: null, deleted_batch: null, orig_parent_id: null, orig_position: null,
                        branch_id: null });
                    const tables = {
                        type: [{ id: 1, parent_id: null, position: 0, name: 'Node', icon: null, color: null, builtin: 1,
                                 child_type_id: null }],
                        type_default_tag: [], node: [node(2, 'Legacy One', 0), node(3, 'Legacy Two', 1)],
                        node_tag: [{ node_id: 2, tag: 'old', source: 'manual' }], field_def: [],
                        field_value: [], bookmark: [], saved_search: [], node_branch: [],
                        node_snapshot: [], db_snapshot: [] };
                    const req = indexedDB.open('treenode_pwa_v1', 1);
                    req.onupgradeneeded = () => {
                        const db = req.result;
                        for (const n of ['meta', 'data', 'outbox', 'lww', 'idmap'])
                            db.createObjectStore(n, { keyPath: 'dbKey' });
                        db.createObjectStore('prefs', { keyPath: 'key' });
                    };
                    req.onerror = () => reject(req.error);
                    req.onsuccess = () => {
                        const db = req.result;
                        const tx = db.transaction(['meta', 'data', 'outbox', 'lww', 'idmap'], 'readwrite');
                        tx.objectStore('meta').put({ dbKey, kind: 'local', localId: 'legacy0001',
                            title: 'Legacy', fileUuid: 'u-legacy', seq: 0, readonly: false,
                            defaultCurrency: 'AUD', lastSyncedAt: null,
                            createdAt: '2026-01-01T00:00:00Z', nextTempId: 4 });
                        tx.objectStore('data').put({ dbKey, tables });
                        tx.objectStore('outbox').put({ dbKey, ops: [] });
                        tx.objectStore('lww').put({ dbKey, lww: {} });
                        tx.objectStore('idmap').put({ dbKey, idMap: {} });
                        tx.oncomplete = () => { db.close(); resolve(); };
                        tx.onerror = () => reject(tx.error);
                    };
                })"""
            )

            pg.goto(f"{base}/local/legacy0001/")
            pg.wait_for_selector("#tree a:has-text('Legacy One')")
            pg.wait_for_selector("#tree a:has-text('Legacy Two')")
            stores = pg.evaluate(
                """() => new Promise(resolve => {
                    const req = indexedDB.open('treenode_pwa_v1');
                    req.onsuccess = () => { const db = req.result; resolve([db.version, [...db.objectStoreNames]]);
                                            db.close(); };
                })"""
            )
            assert stores[0] == 4
            assert "rows" in stores[1]
            for gone in ("data", "lww", "outbox", "idmap"):
                assert gone not in stores[1], stores

            # Still editable, and the edit survives a reload
            pg.fill("input[aria-label='new top-level node']", "Added After Upgrade")
            pg.click("button[aria-label='Add node']")
            pg.wait_for_selector("#tree a:has-text('Added After Upgrade')")
            _wait_idb_has(pg, "Added After Upgrade")
            pg.reload()
            pg.wait_for_selector("#tree a:has-text('Added After Upgrade')")
            pg.wait_for_selector("#tree a:has-text('Legacy One')")
            assert page_errors == []
            browser.close()
    finally:
        srv.should_exit = True
        th.join(timeout=5)
        reg.close_all()


def test_debug_api_window_treenode(tmp_path):
    """With treenode-web --debug-api, window.treenode drives the open database
    from the console and reports IndexedDB writes; without it, it is absent."""
    from playwright.sync_api import sync_playwright

    from treenode.web.app import set_client_options

    db = tmp_path / "x.db"
    s = Store.open(db)
    ops.create_node(s, "Existing")
    s.close()
    srv, th, reg, port = _start_multi_server({"x": db})
    base = f"http://127.0.0.1:{port}"
    page_errors: list[str] = []
    try:
        with sync_playwright() as pw:
            browser = pw.chromium.launch(executable_path=CHROME, args=["--no-sandbox"])
            pg = browser.new_page()
            pg.on("pageerror", lambda e: page_errors.append(str(e)))
            pg.goto(f"{base}/")
            pg.wait_for_selector("a:has-text('x')")
            assert pg.evaluate("() => typeof window.treenode") == "undefined"

            set_client_options(debug_api=True)
            pg.reload()
            pg.wait_for_selector("input[aria-label='Enable offline mode for x']")
            pg.click("input[aria-label='Enable offline mode for x']")
            pg.wait_for_selector("text=Offline mode enabled for x")
            pg.click("a:has-text('x')")
            pg.wait_for_selector("#tree a:has-text('Existing')")
            _wait_idb_has(pg, "Existing")
            assert "measure(fn)" in pg.evaluate("() => window.treenode.help()")

            r = pg.evaluate("""async () => {
                const t = window.treenode;
                const res = await t.measure((c) => c.createNode('From console'));
                t.find('From console');
                const usage = await t.storage();
                return { res, usage };
            }""")
            assert r["res"]["commits"] >= 1 and r["res"]["puts"] >= 2, r["res"]
            assert any(t["target"] == "rows:node" for t in r["res"]["targets"]), r["res"]
            assert any(u["table"] == "node" and u["records"] == 2 for u in r["usage"]), r["usage"]
            pg.wait_for_selector("#tree a:has-text('From console')")
            st = Store.open(db)
            try:
                assert any(st.index.get(i).name == "From console" for i in st.index.walk())
            finally:
                st.close()
            assert page_errors == []
            browser.close()
    finally:
        set_client_options()
        srv.should_exit = True
        th.join(timeout=5)
        reg.close_all()


def test_write_stats_counter_on_databases_page(tmp_path):
    """With treenode-web --write-stats the databases page shows a local write
    counter that grows as the app writes to IndexedDB."""
    from playwright.sync_api import sync_playwright

    from treenode.web.app import set_client_options

    db = tmp_path / "x.db"
    Store.open(db).close()
    set_client_options(write_stats=True)
    srv, th, reg, port = _start_multi_server({"x": db})
    base = f"http://127.0.0.1:{port}"
    page_errors: list[str] = []
    try:
        with sync_playwright() as pw:
            browser = pw.chromium.launch(executable_path=CHROME, args=["--no-sandbox"])
            pg = browser.new_page()
            pg.on("pageerror", lambda e: page_errors.append(str(e)))
            pg.on("dialog", lambda d: d.accept())
            pg.goto(f"{base}/")
            pg.wait_for_selector("[data-write-stats]")

            def counted() -> int:
                return pg.evaluate("""async () => {
                    const db = await new Promise(r => { const q = indexedDB.open('treenode_pwa_v1');
                                                         q.onsuccess = () => r(q.result); });
                    const v = await new Promise(r => { const g = db.transaction('prefs').objectStore('prefs')
                                                         .get('write_stats'); g.onsuccess = () => r(g.result); });
                    db.close();
                    return v ? v.value.bytes : 0;
                }""")

            before = counted()
            pg.fill("input[aria-label='New local database name']", "Counted")
            pg.click("button:has-text('Create local DB')")
            pg.click("a:has-text('Counted')")
            pg.wait_for_selector("[data-sync-status='local']")
            pg.fill("input[aria-label='new top-level node']", "Counted node " + "x" * 500)
            pg.click("button[aria-label='Add node']")
            pg.wait_for_selector("#tree a:has-text('Counted node')")
            _wait_idb_has(pg, "Counted node")
            after = counted()
            assert after > before + 500, (before, after)

            pg.click("a[aria-label='All databases']")
            pg.wait_for_selector("[data-write-stats-bytes]")
            assert re.fullmatch(r"\d+(\.\d+)? (B|KB|MB)", pg.inner_text("[data-write-stats-bytes]"))
            assert page_errors == []
            browser.close()
    finally:
        set_client_options(write_stats=False)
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
            _wait_idb_has(pg, "CaddyNode")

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


def test_pwa_backlog_ergonomics_ui_and_drag_drop(tmp_path):
    """Real-Chrome E2E covering Phase 1 & 2 backlog features:
    - Leading '?' stripping (Tree filter, Tags filter, Select-by-query)
    - Multi-line <textarea> saved searches & ↑/↓ reordering
    - Live query autocomplete (#tags, type:, under:, field names)
    - Inline node rename (button + Esc cancel + Enter save)
    - Drag-and-drop reorder (before) & reparent (inside)
    - #quick-add non-overlap with tree toolbar & zero vertical row shift
    - Keyboard shortcuts modal (?)
    - PWA update prompt banner
    """
    from playwright.sync_api import sync_playwright

    db = tmp_path / "ux.db"
    seed = Store.open(db)
    t_task = ops.create_type(seed, "Task")
    d_prio = ops.add_field_def(seed, "type", t_task, "priority", "integer")
    a = ops.create_node(seed, "Alpha #work", type_id=t_task)
    ops.set_field_value(seed, a, d_prio, 1)
    b = ops.create_node(seed, "Beta #home", type_id=t_task)
    ops.set_field_value(seed, b, d_prio, 2)
    c_id = ops.create_node(seed, "Gamma #work")
    ops.save_search(seed, "Work", "#work")
    ops.save_search(seed, "Home", "#home")
    seed.close()

    srv, th, reg, port = _start_multi_server({"ux": db})
    base = f"http://127.0.0.1:{port}"
    page_errors: list[str] = []

    try:
        with sync_playwright() as p:
            browser = p.chromium.launch(executable_path=CHROME, headless=True)
            ctx = browser.new_context(viewport={"width": 1280, "height": 800})
            pg = ctx.new_page()
            pg.on("pageerror", lambda err: page_errors.append(str(err)))

            pg.goto(f"{base}/ux/", wait_until="networkidle")
            pg.wait_for_selector(f"#row-{a}")

            # 1. Leading '?' stripping in Select-by-query + #quick-add non-overlap & 0px row shift
            row_c_before = pg.locator(f"#row-{c_id}").bounding_box()
            assert row_c_before is not None

            pg.fill("input[placeholder='select by query']", "?#home")
            pg.locator("input[placeholder='select by query']").press("Enter")
            pg.wait_for_selector("#quick-add input[name='name']")

            row_c_after = pg.locator(f"#row-{c_id}").bounding_box()
            assert row_c_after is not None
            assert abs(row_c_after["y"] - row_c_before["y"]) < 0.5, (
                f"tree row shifted vertically: {row_c_before['y']} -> {row_c_after['y']}"
            )

            # Verify #quick-add does not overlap toolbar buttons (Expand/Collapse, Wrap, Paste, Fields)
            qa_box = pg.locator("#quick-add").bounding_box()
            assert qa_box is not None
            toolbar_selectors = [
                "[data-tree-toolbar] button[aria-label='Expand all']",
                "[data-tree-toolbar] button[aria-label='Collapse all']",
                "[data-tree-toolbar] button[aria-label='Toggle word wrap']",
                "[data-tree-toolbar] button:has-text('Paste')",
                "[data-tree-toolbar] button:has-text('Fields')",
            ]
            for sel in toolbar_selectors:
                btn = pg.locator(sel).first
                if btn.is_visible():
                    bb = btn.bounding_box()
                    assert bb is not None
                    overlaps_x = qa_box["x"] < bb["x"] + bb["width"] and qa_box["x"] + qa_box["width"] > bb["x"]
                    overlaps_y = qa_box["y"] < bb["y"] + bb["height"] and qa_box["y"] + qa_box["height"] > bb["y"]
                    assert not (overlaps_x and overlaps_y), f"#quick-add overlaps toolbar button {sel}"
            # Actually click Wrap while #quick-add is open to verify no pointer interception
            pg.click("[data-tree-toolbar] button[aria-label='Toggle word wrap']")
            # Deselect Beta
            pg.click(f"#row-{b} input[type='checkbox']")
            pg.wait_for_selector("input[placeholder='select by query']")

            # 2. Leading '?' stripping & live autocomplete in Tree filter
            pg.click("button:has-text('Filter')")
            tf = pg.locator("#tree-filter-input")
            tf.wait_for(state="visible")
            tf.fill("#wo")
            pg.wait_for_selector("[data-query-ac-item]:has-text('#work')")
            tf.press("Tab")
            assert "#work" in tf.input_value()
            tf.fill("?#work")
            tf.press("Enter")
            pg.wait_for_selector(f"#row-{a}")
            pg.wait_for_selector(f"#row-{b}", state="detached")
            # Clear tree filter
            pg.click("button:has-text('Clear')")
            pg.wait_for_selector(f"#row-{b}")

            # 3. Live autocomplete in navbar #search (type:, field names)
            sb = pg.locator("#search")
            sb.fill("?type:Ta")
            pg.wait_for_selector("#search-results [data-query-ac-item]:has-text('type:Task')")
            sb.press("Tab")
            assert "type:Task" in sb.input_value()
            sb.fill("?prio")
            pg.wait_for_selector("#search-results [data-query-ac-item]:has-text('priority')")
            sb.fill("")
            sb.press("Escape")

            # 4. Tags filter strips leading '?'
            pg.click("button[aria-label='Tags']")
            pg.wait_for_selector("#tags-query-filter")
            pg.fill("#tags-query-filter", "?#work")
            pg.locator("#tags-query-filter").press("Enter")
            pg.wait_for_selector("#panel a:has-text('#work')")
            assert pg.query_selector("#panel a:has-text('#home')") is None

            # 5. Saved searches: multi-line <textarea> + ↑/↓ reordering
            pg.click("button[aria-label='Bookmarks']")
            pg.wait_for_selector("textarea[aria-label='New saved search query']")
            pg.fill("input[aria-label='New saved search name']", "Multi")
            pg.fill("textarea[aria-label='New saved search query']", "?#work\npriority=1")
            pg.click("button:has-text('Save search')")
            pg.wait_for_selector("#panel a:has-text('Multi')")
            # Reorder: move 'Work' (first) down once -> order becomes Home, Work, Multi
            pg.locator("button[aria-label='Move saved search down']").first.click()
            pg.wait_for_selector("#toast:has-text('moved saved search down')")
            search_names = pg.eval_on_selector_all(
                "#panel ul >> nth=1 >> li > div > a",
                "els => els.map(e => e.textContent.trim())",
            )
            assert search_names == ["Home", "Work", "Multi"]

            # Return to Tree
            pg.click("button[aria-label='Tree']")
            pg.wait_for_selector(f"#row-{a}")

            # 6. Inline rename icons omitted; F2 inline rename works (Esc cancel + Enter save)
            assert pg.locator("[data-inline-rename]").count() == 0
            pg.click(f"#row-{c_id} input[type='checkbox']")
            pg.keyboard.press("F2")
            inp = pg.locator(f"#row-{c_id} [data-inline-rename-input]")
            inp.wait_for(state="visible")
            inp.fill("CancelledName")
            inp.press("Escape")
            assert pg.locator(f"#row-{c_id} a.tn-node-name").inner_text().strip() == "Gamma #work"

            pg.keyboard.press("F2")
            inp = pg.locator(f"#row-{c_id} [data-inline-rename-input]")
            inp.wait_for(state="visible")
            inp.fill("GammaRenamed #work")
            inp.press("Enter")
            pg.wait_for_selector(f"#row-{c_id} a.tn-node-name:has-text('GammaRenamed #work')")
            pg.click(f"#row-{c_id} input[type='checkbox']")

            # 6b. Mobile viewport (360px): New top-level node form fits with zero horizontal overflow
            pg.set_viewport_size({"width": 360, "height": 740})
            pg.wait_for_timeout(100)
            overflow = pg.evaluate("() => document.documentElement.scrollWidth - window.innerWidth")
            assert overflow <= 0, f"mobile horizontal overflow at 360px: {overflow}px"
            form_box = pg.locator("form[hx-post='node/new']").bounding_box()
            assert form_box is not None and form_box["x"] + form_box["width"] <= 360.5, (
                f"New top-level node form overflows 360px mobile viewport: {form_box}"
            )
            pg.set_viewport_size({"width": 1280, "height": 800})
            pg.wait_for_timeout(100)

            # 7. Drag-and-drop: reorder GammaRenamed before Alpha, then reparent Beta inside Alpha
            pg.evaluate(
                """([srcId, dstId]) => {
                    const src = document.getElementById('row-' + srcId);
                    const dst = document.getElementById('row-' + dstId);
                    const rect = dst.getBoundingClientRect();
                    const dt = new DataTransfer();
                    src.dispatchEvent(new DragEvent('dragstart', { bubbles: true, cancelable: true, dataTransfer: dt }));
                    dst.dispatchEvent(new DragEvent('dragover', {
                        bubbles: true, cancelable: true, dataTransfer: dt,
                        clientX: rect.left + 10, clientY: rect.top + 2
                    }));
                    dst.dispatchEvent(new DragEvent('drop', {
                        bubbles: true, cancelable: true, dataTransfer: dt,
                        clientX: rect.left + 10, clientY: rect.top + 2
                    }));
                    src.dispatchEvent(new DragEvent('dragend', { bubbles: true, dataTransfer: dt }));
                }""",
                [c_id, a],
            )
            pg.wait_for_timeout(200)
            top_order = pg.eval_on_selector_all(
                "#tree > ul > li a.tn-node-name",
                "els => els.map(e => e.textContent.trim())",
            )
            assert top_order[0] == "GammaRenamed #work"

            # Reparent Beta inside Alpha (middle 50% of Alpha)
            pg.evaluate(
                """([srcId, dstId]) => {
                    const src = document.getElementById('row-' + srcId);
                    const dst = document.getElementById('row-' + dstId);
                    const rect = dst.getBoundingClientRect();
                    const dt = new DataTransfer();
                    src.dispatchEvent(new DragEvent('dragstart', { bubbles: true, cancelable: true, dataTransfer: dt }));
                    dst.dispatchEvent(new DragEvent('dragover', {
                        bubbles: true, cancelable: true, dataTransfer: dt,
                        clientX: rect.left + 10, clientY: rect.top + rect.height / 2
                    }));
                    dst.dispatchEvent(new DragEvent('drop', {
                        bubbles: true, cancelable: true, dataTransfer: dt,
                        clientX: rect.left + 10, clientY: rect.top + rect.height / 2
                    }));
                    src.dispatchEvent(new DragEvent('dragend', { bubbles: true, dataTransfer: dt }));
                }""",
                [b, a],
            )
            pg.wait_for_timeout(300)
            a_box = pg.locator(f"#row-{a} a.tn-node-name").bounding_box()
            b_box = pg.locator(f"#row-{b} a.tn-node-name").bounding_box()
            assert a_box is not None and b_box is not None
            assert b_box["x"] > a_box["x"] + 8, f"expected Beta indented under Alpha: {a_box} vs {b_box}"
            verify_st = Store.open(db)
            try:
                assert verify_st.index.get(b).parent_id == a
            finally:
                verify_st.close()

            # 8. Keyboard shortcuts modal (?)
            pg.locator("body").click(position={"x": 5, "y": 5})
            pg.keyboard.press("?")
            pg.wait_for_selector("[data-shortcuts-modal]")
            modal_text = pg.locator("[data-shortcuts-modal]").inner_text().lower()
            assert "spreadsheet" in modal_text
            assert "markdown reader" in modal_text
            pg.keyboard.press("Escape")
            pg.wait_for_selector("[data-shortcuts-modal]", state="detached")

            # 9. PWA update prompt banner
            pg.evaluate("window.dispatchEvent(new Event('tn-pwa-update'))")
            pg.wait_for_selector("[data-pwa-update-banner]:has-text('New version available')")
            pg.click("[data-pwa-update-banner] button[aria-label='Dismiss update notification']")
            pg.wait_for_selector("[data-pwa-update-banner]", state="detached")

            assert page_errors == []
            browser.close()
    finally:
        srv.should_exit = True
        th.join(timeout=5)
        reg.close_all()


def test_pwa_offline_io_formats_and_lww_conflict_log(tmp_path):
    """Real-Chrome E2E covering Phase 3 Web features:
    - Client-side OPML, Markdown, and CSV import & export on a local IndexedDB DB
    - Optional LWW conflict notification & Sync Conflict Log on reconnect
    """
    from playwright.sync_api import sync_playwright

    db = tmp_path / "conflict.db"
    seed = Store.open(db)
    alpha_id = ops.create_node(seed, "Alpha")
    seed.close()

    srv, th, reg, port = _start_multi_server({"conflict": db})
    tui = Store.open(db, session="tui")
    base = f"http://127.0.0.1:{port}"
    page_errors: list[str] = []

    try:
        with sync_playwright() as p:
            browser = p.chromium.launch(executable_path=CHROME, headless=True)
            ctx = browser.new_context(accept_downloads=True, viewport={"width": 1280, "height": 800})
            pg = ctx.new_page()
            pg.on("pageerror", lambda err: page_errors.append(str(err)))

            # Part A: Standalone local DB — client-side OPML, Markdown, CSV import & export
            pg.goto(f"{base}/", wait_until="networkidle")
            pg.fill("input[aria-label='New local database name']", "OfflineIO")
            pg.click("button:has-text('Create local DB')")
            pg.wait_for_selector("a:has-text('OfflineIO')")
            pg.click("a:has-text('OfflineIO')")
            pg.wait_for_selector("button[aria-label='Tools']")
            pg.click("button[aria-label='Tools']")
            pg.wait_for_selector("[data-tools-import]")

            # Import OPML
            pg.select_option("select[aria-label='Import format']", "opml")
            pg.fill(
                "textarea[aria-label='Import text']",
                '<?xml version="1.0" encoding="UTF-8"?><opml version="2.0"><head><title>x</title></head>'
                '<body><outline text="OpmlItem" _note="NoteA"><outline text="OpmlChild" /></outline></body></opml>',
            )
            pg.click("[data-tools-import] button[type='submit']")
            pg.wait_for_selector("#toast:has-text('imported 1 top-level node')")

            # Import Markdown
            pg.select_option("select[aria-label='Import format']", "md")
            pg.fill("textarea[aria-label='Import text']", "# MdHeading\n- MdBullet\n")
            pg.click("[data-tools-import] button[type='submit']")
            pg.wait_for_selector("#toast:has-text('imported 1 top-level node')")

            # Import CSV
            pg.select_option("select[aria-label='Import format']", "csv")
            pg.fill("textarea[aria-label='Import text']", "path,type,tags,notes\nCsvRoot,Node,t1,hello\n")
            pg.click("[data-tools-import] button[type='submit']")
            pg.wait_for_selector("#toast:has-text('imported 1 top-level node')")

            # Export OPML, Markdown, and CSV client-side and verify contents
            for fmt, needle in (("opml", "OpmlItem"), ("md", "MdHeading"), ("csv", "CsvRoot")):
                pg.select_option("select[aria-label='Export format']", fmt)
                with pg.expect_download() as dl_info:
                    pg.click("[data-tools-export] button:has-text('Download export')")
                dl_path = dl_info.value.path()
                assert dl_path is not None
                content = Path(dl_path).read_text(encoding="utf-8")
                assert needle in content, f"{fmt} export missing {needle}"

            # Verify imported nodes appear in tree
            pg.click("button:has-text('← Tree')")
            pg.wait_for_selector("#tree a:has-text('OpmlItem')")
            pg.wait_for_selector("#tree a:has-text('MdHeading')")
            pg.wait_for_selector("#tree a:has-text('CsvRoot')")

            # Part B: Server DB offline LWW conflict log & notification
            pg.goto(f"{base}/", wait_until="networkidle")
            pg.wait_for_selector("a:has-text('conflict')")
            pg.click("input[aria-label='Enable offline mode for conflict']")
            pg.wait_for_selector("text=Offline mode enabled for conflict")
            pg.click("a:has-text('conflict')")
            pg.wait_for_selector(f"#row-{alpha_id}")

            # Go offline and rename Alpha in browser (earlier LWW timestamp) via F2 inline rename
            ctx.set_offline(True)
            pg.click(f"#row-{alpha_id} input[type='checkbox']")
            pg.keyboard.press("F2")
            inp = pg.locator(f"#row-{alpha_id} [data-inline-rename-input]")
            inp.wait_for(state="visible")
            inp.fill("Alpha Browser Older")
            inp.press("Enter")
            pg.wait_for_selector(f"#row-{alpha_id} a.tn-node-name:has-text('Alpha Browser Older')")

            # Sleep briefly so TUI edit gets a strictly newer LWW timestamp
            time.sleep(0.15)
            tui.sync()
            ops.rename_node(tui, alpha_id, "Alpha TUI Newer")

            # Go back online -> sync pushes browser op -> server LWW skips it -> browser reconciles & logs conflict!
            ctx.set_offline(False)
            pg.wait_for_selector(f"#row-{alpha_id} a.tn-node-name:has-text('Alpha TUI Newer')", timeout=15000)
            pg.wait_for_selector("[data-conflict-badge]", timeout=10000)

            # Click conflict badge -> opens History view with Sync Conflict Log populated
            pg.click("[data-conflict-badge]")
            pg.wait_for_selector("[data-sync-conflicts] [data-conflict-row]")
            assert "node.rename" in pg.locator("[data-sync-conflicts]").inner_text()

            # Toggle notification checkbox & clear log
            cb = pg.locator("[data-sync-conflicts] input[type='checkbox']")
            assert cb.is_checked()
            cb.uncheck()
            assert not cb.is_checked()
            pg.click("[data-sync-conflicts] button:has-text('Clear log')")
            pg.wait_for_selector("[data-conflict-row]", state="detached")
            pg.wait_for_selector("[data-conflict-badge]", state="detached")

            assert page_errors == []
            browser.close()
    finally:
        tui.close()
        srv.should_exit = True
        th.join(timeout=5)
        reg.close_all()


def test_notes_links_heading_urls_file_links_and_missing_mount(tmp_path):
    """Heading links carry node/ID#slug; a relative file link (../README.md)
    opens the node of that name or says there is none, never leaving the
    database; after a "nothing mounted" page the databases still open."""
    from playwright.sync_api import sync_playwright

    db = tmp_path / "mydb.db"
    s = Store.open(db)
    filler = "\n\n".join(f"para {i}" for i in range(80))
    help_id = ops.create_node(s, "help", notes=(
        f"# Top\n\n[go down](#far-away) [readme](../README.md) [guide](docs/Guide.md#Part%20Two)\n\n"
        f"{filler}\n\n## Far Away\n\nthe end\n"))
    guide_id = ops.create_node(s, "guide", notes=f"# Guide\n\n{filler}\n\n## Part Two\n\nhere\n")
    s.close()
    srv, th, reg, port = _start_multi_server({"mydb": db})
    base = f"http://127.0.0.1:{port}"
    page_errors: list[str] = []
    try:
        with sync_playwright() as pw:
            browser = pw.chromium.launch(executable_path=CHROME, args=["--no-sandbox"])
            pg = browser.new_page(viewport={"width": 1000, "height": 700})
            pg.on("pageerror", lambda e: page_errors.append(str(e)))
            pg.goto(f"{base}/mydb/node/{help_id}")
            prev = "[data-notes-preview]"
            pg.wait_for_selector(f"{prev} a:has-text('go down')")
            assert pg.get_attribute(f"{prev} a:has-text('go down')", "href") == f"node/{help_id}#far-away"
            pg.click(f"{prev} a:has-text('go down')")
            pg.wait_for_function("() => location.hash === '#far-away'")
            assert pg.evaluate("location.pathname") == f"/mydb/node/{help_id}"

            # no node named README: a toast, and we stay on the page
            pg.click(f"{prev} [data-md-file-missing]:has-text('readme')")
            pg.wait_for_selector("[role=alert]:has-text('No node named README.md')")
            assert pg.evaluate("location.pathname") == f"/mydb/node/{help_id}"

            # docs/Guide.md#Part Two opens node 'guide' at that heading
            pg.click(f"{prev} a:has-text('guide')")
            pg.wait_for_function(f"() => location.pathname === '/mydb/node/{guide_id}'")
            pg.wait_for_selector(f"{prev} [data-md-heading='part-two']")
            pg.wait_for_function("""() => { const r = document.querySelector("[data-md-heading='part-two']")
                                            .getBoundingClientRect(); return r.top >= 0 && r.top < innerHeight; }""")

            # a copied heading URL opens the node scrolled to that heading
            pg.goto(f"{base}/mydb/node/{help_id}#far-away")
            pg.wait_for_selector(f"{prev} [data-md-heading='far-away']")
            pg.wait_for_function("""() => { const r = document.querySelector("[data-md-heading='far-away']")
                                            .getBoundingClientRect(); return r.top >= 0 && r.top < innerHeight; }""")

            # a page for an unknown mount, then the real database still opens
            pg.goto(f"{base}/README.md")
            pg.wait_for_selector("text=Nothing is mounted at")
            pg.click("a[href='mydb/']")
            pg.wait_for_function("() => location.pathname.startsWith('/mydb/')")
            pg.wait_for_selector("#tree a:has-text('help')")
            assert not pg.is_visible("text=Nothing is mounted at")
            assert page_errors == []
            browser.close()
    finally:
        srv.should_exit = True
        th.join(timeout=5)
        reg.close_all()


def test_node_page_opens_at_top_not_tree_scroll(tmp_path):
    """Opening a node from a scrolled tree starts its page at the top (it used
    to keep the tree's scroll position, landing partway down on a phone)."""
    from playwright.sync_api import sync_playwright

    db = tmp_path / "m.db"
    s = Store.open(db)
    for i in range(60):
        ops.create_node(s, f"node {i}", notes="some notes\n" * 3)
    filler = "\n\n".join(f"para {i}" for i in range(80))
    target = ops.create_node(s, "target", notes=f"{filler}\n\n## End\n\nthe end\n")
    ops.create_node(s, "linker", notes=f"[[target#End]]")
    s.close()
    srv, th, reg, port = _start_multi_server({"m": db})
    base = f"http://127.0.0.1:{port}"
    try:
        with sync_playwright() as pw:
            browser = pw.chromium.launch(executable_path=CHROME, args=["--no-sandbox"])
            pg = browser.new_page(viewport={"width": 390, "height": 844})
            pg.goto(f"{base}/m/")
            row = pg.locator("#tree a:text-is('node 40')")
            row.scroll_into_view_if_needed()
            assert pg.evaluate("scrollY") > 200
            row.click()
            pg.wait_for_function("() => location.pathname.includes('/node/')")
            pg.wait_for_selector("[data-notes-preview]")
            pg.wait_for_timeout(300)
            assert pg.evaluate("scrollY") == 0

            # a link to a heading still lands on the heading
            pg.goto(f"{base}/m/")
            pg.locator("#tree a:text-is('linker')").click()
            pg.click("[data-notes-preview] a.tn-wikilink")
            pg.wait_for_function(f"() => location.pathname === '/m/node/{target}'")
            pg.wait_for_function("""() => { const r = document.querySelector("[data-md-heading='end']")
                                            ?.getBoundingClientRect(); return r && r.top >= 0 && r.top < innerHeight; }""")
            browser.close()
    finally:
        srv.should_exit = True
        th.join(timeout=5)
        reg.close_all()


def test_move_picker_phone_keyboard_and_pair(tmp_path):
    """The move picker fits a phone (no sideways scroll with long paths), is
    keyboard driven (↑↓, Enter highlights then moves, Esc clears), is cleared
    with the selection; two selected show source → destination instead, with
    the move refused when the destination is inside the source."""
    from playwright.sync_api import sync_playwright

    db = tmp_path / "m.db"
    s = Store.open(db)
    long = "a very long node name that goes on and on " * 3
    p = None
    for i in range(4):
        p = ops.create_node(s, f"{long}{i}", p)
    target = ops.create_node(s, "Target box", p)
    mover = ops.create_node(s, "Mover")
    outer = ops.create_node(s, "Outer")
    inner = ops.create_node(s, "Inner", outer)
    s.close()
    srv, th, reg, port = _start_multi_server({"m": db})
    base = f"http://127.0.0.1:{port}"
    try:
        with sync_playwright() as pw:
            browser = pw.chromium.launch(executable_path=CHROME, args=["--no-sandbox"])
            pg = browser.new_page(viewport={"width": 390, "height": 844})
            pg.goto(f"{base}/m/")

            def select(i):
                pg.click(f"#row-{i} input[aria-label=select]")

            select(mover)
            box = "#tree input[placeholder^='Move selected']"
            pg.fill(box, "target")
            pg.wait_for_selector("#pick-results button:has-text('Target box')")
            assert pg.evaluate("document.documentElement.scrollWidth <= innerWidth")
            assert pg.evaluate("""() => { const u = document.querySelector('#pick-results ul');
                                          return u.scrollWidth <= u.clientWidth; }""")
            pg.press(box, "Escape")
            assert pg.input_value(box) == ""
            pg.fill(box, "target")
            pg.press(box, "Enter")   # highlights the best match
            pg.wait_for_selector("#pick-results button[aria-selected=true]:has-text('Target box')")
            pg.press(box, "ArrowUp")  # (top level)
            pg.wait_for_selector("#pick-results button[aria-selected=true]:has-text('(top level)')")
            pg.press(box, "ArrowDown")
            pg.press(box, "Enter")   # moves
            pg.wait_for_selector("[data-move-confirm]", state="detached")

            def parent_of(i):
                st = Store.open(db)
                try:
                    return st.index.get(i).parent_id
                finally:
                    st.close()
            for _ in range(100):
                if parent_of(mover) == target:
                    break
                pg.wait_for_timeout(50)
            assert parent_of(mover) == target

            # clearing the selection clears the picker
            select(outer)
            pg.fill(box, "inn")
            pg.click("button[aria-label='Clear selection']")
            select(outer)
            assert pg.input_value(box) == ""

            # pair: Outer into Inner (its own child) is refused; swapped it is allowed
            if not pg.is_visible(f"#row-{inner}"):
                pg.click(f"#row-{outer} button[aria-label=toggle]")
            select(inner)
            pg.wait_for_selector("[data-move-pair]")
            assert pg.is_disabled("[data-move-pair-go]")
            pg.click("[data-move-swap]")
            assert not pg.is_disabled("[data-move-pair-go]")
            assert pg.evaluate("document.documentElement.scrollWidth <= innerWidth")
            browser.close()
    finally:
        srv.should_exit = True
        th.join(timeout=5)
        reg.close_all()


def test_toasts_off_hides_only_those_toasts(tmp_path):
    """web-toasts.json: a switched-off toast is not shown, others are."""
    from playwright.sync_api import sync_playwright

    from treenode.web.app import set_client_options

    db = tmp_path / "m.db"
    s = Store.open(db)
    a = ops.create_node(s, "Alpha")
    s.close()
    srv, th, reg, port = _start_multi_server({"m": db})
    set_client_options(toasts_off=["selection.cleared"])
    try:
        with sync_playwright() as pw:
            browser = pw.chromium.launch(executable_path=CHROME, args=["--no-sandbox"])
            pg = browser.new_page()
            pg.goto(f"http://127.0.0.1:{port}/m/")
            pg.click(f"#row-{a} input[aria-label=select]")
            pg.click("button[aria-label='Clear selection']")
            pg.wait_for_timeout(500)
            assert not pg.is_visible("[role=alert]:has-text('selection cleared')")
            pg.click(f"#row-{a} input[aria-label=select]")
            pg.click("#selection-bar button:has-text('Clone')")   # tree.cloned is still on
            pg.wait_for_selector("[role=alert]:has-text('cloned 1 node(s)')")
            browser.close()
    finally:
        set_client_options()
        srv.should_exit = True
        th.join(timeout=5)
        reg.close_all()


def test_fill_dialog_step_today_up_to_today(tmp_path):
    """Fill… (web): step the proposal, ×N, Up to today, typed name; one undo
    step per fill; fits a phone."""
    from datetime import date, timedelta

    from playwright.sync_api import sync_playwright

    today = date.today()
    d = lambda n: (today + timedelta(days=n)).isoformat()   # noqa: E731
    db = tmp_path / "m.db"
    s = Store.open(db)
    day = ops.create_node(s, f"Day {d(-4)}")
    ops.create_node(s, "Other")
    s.close()
    srv, th, reg, port = _start_multi_server({"m": db})

    def names_now():
        st = Store.open(db)
        try:
            return [st.index.get(i).name for i in st.index.roots()]
        finally:
            st.close()

    def wait_names(want):
        for _ in range(100):
            if names_now() == want:
                return
            time.sleep(0.05)
        assert names_now() == want

    try:
        with sync_playwright() as pw:
            browser = pw.chromium.launch(executable_path=CHROME, args=["--no-sandbox"])
            pg = browser.new_page(viewport={"width": 390, "height": 844})
            pg.goto(f"http://127.0.0.1:{port}/m/")
            pg.click(f"#row-{day} input[aria-label=select]")
            pg.click("#selection-fill-series-preview")
            pg.wait_for_selector("[data-fill-dialog]")
            assert pg.input_value("[data-fill-name]") == f"Day {d(-3)}"
            assert pg.evaluate("document.documentElement.scrollWidth <= innerWidth")
            pg.click("[data-fill-up]")
            pg.click("[data-fill-up]")
            assert pg.input_value("[data-fill-name]") == f"Day {d(-1)}"
            pg.fill("[data-fill-count]", "2")
            assert pg.inner_text("[data-fill-add]") == "Add 2"
            pg.click("[data-fill-add]")
            pg.wait_for_selector("[data-fill-dialog]", state="detached")
            wait_names([f"Day {d(-4)}", f"Day {d(-1)}", f"Day {d(0)}", "Other"])

            # up to today from the first one (after a reload: nothing selected)
            st = Store.open(db)
            for nid in st.index.roots():
                if st.index.get(nid).name in (f"Day {d(-1)}", f"Day {d(0)}"):
                    ops.trash_nodes(st, [nid])
            st.close()
            pg.reload()
            pg.click(f"#row-{day} input[aria-label=select]")
            pg.click("#selection-fill-series-preview")
            pg.click("[data-fill-upto]")
            assert pg.inner_text("[data-fill-upto]") == "Up to today (4)"
            assert pg.inner_text("[data-fill-add]") == "Add 4"
            pg.keyboard.press("Enter")
            wait_names([f"Day {d(-4)}", f"Day {d(-3)}", f"Day {d(-2)}", f"Day {d(-1)}", f"Day {d(0)}", "Other"])

            # a typed name adds just that (the fill keeps the selection)
            pg.click("#selection-fill-series-preview")
            pg.fill("[data-fill-name]", "Custom")
            assert pg.is_disabled("[data-fill-count]")
            pg.click("[data-fill-add]")
            wait_names([f"Day {d(-4)}", "Custom", f"Day {d(-3)}", f"Day {d(-2)}", f"Day {d(-1)}",
                        f"Day {d(0)}", "Other"])

            # Mobile selection bar must stay capped at <= 28% of viewport height and scroll vertically
            bar_box = pg.locator("#selection-bar").bounding_box()
            assert bar_box is not None
            assert bar_box["height"] <= 844 * 0.28 + 2, f"selection bar too tall on mobile: {bar_box}"
            scroll_info = pg.evaluate("""() => {
                const el = document.getElementById('selection-bar');
                const cs = getComputedStyle(el);
                return { overflowY: cs.overflowY, scrollHeight: el.scrollHeight, clientHeight: el.clientHeight };
            }""")
            assert scroll_info["overflowY"] in ("auto", "scroll"), scroll_info
            assert scroll_info["scrollHeight"] > scroll_info["clientHeight"], scroll_info

            # Carry-over Move (default) vs Copy choice in FillSeriesDialog
            st = Store.open(db)
            task_t = ops.create_type(st, "Task")
            t_comp = ops.add_field_def(st, "type", task_t, "completed", "checkbox")
            open_id = ops.create_node(st, "Open task", day, type_id=task_t)
            done_id = ops.create_node(st, "Done task", day, type_id=task_t)
            ops.set_field_value(st, done_id, t_comp, True)
            st.close()

            pg.reload()
            pg.click(f"#row-{day} input[aria-label=select]")
            pg.click("#selection-fill-series-preview")
            pg.wait_for_selector("[data-fill-dialog]")
            # Move is selected by default
            assert pg.get_attribute("[data-fill-carry-move]", "aria-pressed") == "true"
            assert pg.get_attribute("[data-fill-carry-copy]", "aria-pressed") == "false"
            # Switch to Copy (also checks carry-over) and add
            pg.click("[data-fill-carry-copy]")
            assert pg.is_checked("[data-fill-carry]")
            assert pg.get_attribute("[data-fill-carry-copy]", "aria-pressed") == "true"
            pg.fill("[data-fill-name]", "Day Copy")
            pg.click("[data-fill-add]")
            pg.wait_for_selector("[data-fill-dialog]", state="detached")
            # Wait for sync: Copy kept Open task on original `day` AND copied into `Day Copy`
            for _ in range(80):
                st = Store.open(db)
                copy_nodes = [i for i in st.index.roots() if st.index.get(i).name == "Day Copy"]
                ok = (
                    len(copy_nodes) == 1
                    and [st.index.get(c).name for c in st.index.children(copy_nodes[0])] == ["Open task"]
                    and [st.index.get(c).name for c in st.index.children(day)] == ["Open task", "Done task"]
                )
                st.close()
                if ok:
                    break
                time.sleep(0.05)
            assert ok, "Copy carry-over did not sync as expected"

            # Now test default Move carry-over from `day` into `Day Move`
            pg.click("#selection-fill-series-preview")
            pg.wait_for_selector("[data-fill-dialog]")
            assert pg.get_attribute("[data-fill-carry-move]", "aria-pressed") == "true"
            pg.check("[data-fill-carry]")
            pg.fill("[data-fill-name]", "Day Move")
            pg.click("[data-fill-add]")
            pg.wait_for_selector("[data-fill-dialog]", state="detached")
            for _ in range(80):
                st = Store.open(db)
                move_nodes = [i for i in st.index.roots() if st.index.get(i).name == "Day Move"]
                ok = (
                    len(move_nodes) == 1
                    and st.index.children(move_nodes[0]) == [open_id]
                    and st.index.children(day) == [done_id]
                )
                st.close()
                if ok:
                    break
                time.sleep(0.05)
            assert ok, "Move carry-over did not move Open task with its original ID"
            browser.close()
    finally:
        srv.should_exit = True
        th.join(timeout=5)
        reg.close_all()


@pytest.mark.parametrize("standalone", [False, True], ids=["synced", "standalone"])
def test_quick_todos_offline_history_and_replica_sync(tmp_path, standalone):
    from playwright.sync_api import expect, sync_playwright

    from treenode.core.remote_sync import clone_remote, sync_once

    db = tmp_path / "work.db"
    Store.open(db).close()
    srv, thread, registry, port = _start_multi_server({"work": db})
    base = f"http://127.0.0.1:{port}"
    replica = None
    try:
        if not standalone:
            replica_path = tmp_path / "laptop.db"
            clone_remote(f"{base}/work", replica_path, remotes_file=tmp_path / "remotes.json")
            replica = Store.open(replica_path)
        with sync_playwright() as pw:
            browser = pw.chromium.launch(executable_path=CHROME, args=["--no-sandbox"])
            context = browser.new_context()
            pg = context.new_page()
            errors = []
            pg.on("pageerror", lambda error: errors.append(str(error)))
            pg.goto(base)
            pg.evaluate("async () => { await navigator.serviceWorker.ready; }")
            pg.reload()
            if standalone:
                pg.get_by_label("New local database name").fill("Personal")
                pg.get_by_role("button", name="Create local DB").click()
                pg.get_by_role("link", name="Personal").click()
                pg.locator("[data-sync-status=local]").wait_for()
            else:
                pg.get_by_label("Enable offline mode for work").click()
                pg.get_by_text("Offline mode enabled for work").wait_for()
                pg.get_by_role("link", name="work", exact=True).click()
            entry = pg.get_by_placeholder("New top-level node")
            entry.wait_for()
            context.set_offline(True)
            entry.fill("Daily")
            entry.press("Enter")
            pg.locator("#tree").get_by_role("link", name="Daily", exact=True).click()
            star = pg.get_by_role("button", name="Add to favourites")
            unstar = pg.get_by_role("button", name="Remove from favourites")
            undo = pg.get_by_role("button", name="Undo", exact=True)
            redo = pg.get_by_role("button", name="Redo", exact=True)
            star.click()
            unstar.wait_for()
            undo.click()
            star.wait_for()
            redo.click()
            unstar.wait_for()
            pg.get_by_role("button", name="Tree", exact=True).click()
            pg.locator("[data-favourite-node]").click()
            child = pg.get_by_placeholder("New child under Daily")
            child.fill("Buy milk")
            child.press("Enter")
            task = pg.locator("#tree").get_by_role("link", name="Buy milk", exact=True)
            task.wait_for()
            undo.click()
            expect(task).to_have_count(0)
            redo.click()
            task.wait_for()
            _wait_idb_has(pg, "Buy milk")
            pg.reload()
            child.wait_for()
            task.wait_for()

            if replica is not None:
                assert "hoist=-" in pg.url
                context.set_offline(False)
                pg.wait_for_url(re.compile(r"/todos\?hoist=\d+$"))
                nid = int(pg.url.split("hoist=")[1])
                task.wait_for()
                assert not sync_once(replica).conflicts
                assert replica.get("node", nid)["favourite"] == 1
                assert len(replica.index.children(nid)) == 1

                # Web history after reconnect now uses the server's undo group.
                undo.click()
                expect(task).to_have_count(0)
                assert not sync_once(replica).conflicts
                assert replica.index.children(nid) == []
                pg.locator(".breadcrumbs").get_by_role("link", name="Daily").click()
                undo.click()
                star.wait_for()
                assert not sync_once(replica).conflicts
                assert replica.get("node", nid)["favourite"] == 0
                redo.click()
                unstar.wait_for()
                assert not sync_once(replica).conflicts
                assert replica.get("node", nid)["favourite"] == 1
                pg.go_back()
                child.wait_for()
                redo.click()
                task.wait_for()
                assert not sync_once(replica).conflicts
                assert len(replica.index.children(nid)) == 1

                ops.rename_node(replica, nid, "Today's list")
                ops.set_node_favourite(replica, nid, False)
                assert replica.undo()
                assert replica.redo()
                assert not sync_once(replica).conflicts
                pg.get_by_placeholder("New child under Today's list").wait_for()
                pg.get_by_role("button", name="Tree", exact=True).click()
                expect(pg.locator("[data-favourite-node]")).to_have_count(0)
                assert replica.undo()
                assert not sync_once(replica).conflicts
                expect(pg.locator("[data-favourite-node]")).to_have_text("Today's list")
                assert check(replica) == []
            assert errors == []
            browser.close()
    finally:
        if replica is not None:
            replica.close()
        srv.should_exit = True
        thread.join(timeout=5)
        registry.close_all()


def test_pwa_sw_does_not_serve_stale_static_asset_for_new_version_query(tmp_path):
    """When a newer HTML page requests ?v=<new>, an older active Service Worker
    must fetch the new asset from the network instead of returning a cached
    ?v=<old> copy, while still falling back to cache if offline."""
    from playwright.sync_api import sync_playwright
    from treenode.web.pwa import asset_version

    db = tmp_path / "notes.db"
    Store.open(db).close()
    srv, th, reg, port = _start_multi_server({"notes": db})
    base = f"http://127.0.0.1:{port}"
    ver = asset_version()
    try:
        with sync_playwright() as pw:
            browser = pw.chromium.launch(executable_path=CHROME, args=["--no-sandbox"])
            context = browser.new_context()
            pg = context.new_page()
            pg.goto(f"{base}/notes/")
            pg.wait_for_selector("#tree")
            pg.evaluate("async () => { await navigator.serviceWorker.ready; }")
            pg.reload()
            pg.wait_for_selector("#tree")
            assert pg.evaluate("() => Boolean(navigator.serviceWorker.controller)")

            # Overwrite the active SW cache entry for the current ?v= with a
            # sentinel, simulating an older SW cache holding stale CSS.
            pg.evaluate(
                """async (url) => {
                    const keys = await caches.keys();
                    const name = keys.find(k => k.startsWith('treenode-pwa-'));
                    const cache = await caches.open(name);
                    await cache.put(url, new Response('/* STALE_V1 */', {
                        headers: { 'Content-Type': 'text/css' }
                    }));
                }""",
                f"{base}/static/app.css?v={ver}",
            )

            # Same ?v= hits cache; a newer ?v= bypasses the stale entry and fetches live CSS.
            same_text = pg.evaluate("async (u) => (await fetch(u)).text()", f"{base}/static/app.css?v={ver}")
            assert same_text == "/* STALE_V1 */"

            fresh_text = pg.evaluate("async (u) => (await fetch(u)).text()", f"{base}/static/app.css?v=nextver999")
            assert fresh_text != "/* STALE_V1 */"
            assert ".flex" in fresh_text

            # Offline fallback: an uncached ?v= still falls back to a cached copy.
            context.set_offline(True)
            offline_text = pg.evaluate("async (u) => (await fetch(u)).text()", f"{base}/static/app.css?v=offlineonly")
            assert offline_text != ""
            context.set_offline(False)
            browser.close()
    finally:
        srv.should_exit = True
        th.join(timeout=5)
        reg.close_all()


def test_readonly_reconnect_and_cancel_cache_removal(tmp_path):
    from playwright.sync_api import sync_playwright

    db = tmp_path / "work.db"
    Store.open(db).close()
    srv, th, reg, port = _start_multi_server({"work": db})
    base = f"http://127.0.0.1:{port}"
    try:
        with sync_playwright() as pw:
            browser = pw.chromium.launch(executable_path=CHROME, args=["--no-sandbox"])
            context = browser.new_context()
            pg = context.new_page()
            pg.set_default_timeout(10000)
            pg.goto(base)
            toggle = pg.get_by_label("Enable offline mode for work")
            toggle.click()
            pg.get_by_text("Offline mode enabled for work").wait_for()
            pg.goto(f"{base}/work/")
            pg.get_by_label("new top-level node").wait_for()
            context.set_offline(True)
            pg.get_by_label("new top-level node").fill("Waiting for access")
            pg.get_by_label("Add node", exact=True).click()
            pg.locator("[data-sync-status='offline']", has_text="(1)").wait_for()

            reg.mounts["work"].store.readonly = True
            context.set_offline(False)
            pg.locator("[data-sync-status='error']", has_text="1 pending").wait_for()
            pg.goto(base)
            pg.get_by_text("1 pending").wait_for()
            dialogs = []

            def cancel(dialog):
                dialogs.append(dialog.message)
                dialog.dismiss()

            pg.on("dialog", cancel)
            toggle.click()
            pg.wait_for_function("() => !document.querySelector('input.toggle').disabled")
            assert dialogs and "1 unsynced" in dialogs[0]
            assert toggle.is_checked()
            reg.mounts["work"].store.readonly = False
            with pg.expect_response("**/api/sync/push") as pushed:
                pg.goto(f"{base}/work/")
            assert pushed.value.ok
            pg.locator("#tree a", has_text="Waiting for access").wait_for()
            assert reg.mounts["work"].store.scalar("SELECT count(*) FROM node WHERE name = 'Waiting for access'") == 1
            browser.close()
    finally:
        srv.should_exit = True
        th.join(timeout=5)
        reg.close_all()


def test_two_cached_tabs_create_offline_then_reload_and_push(tmp_path):
    """Suspended tabs can edit the same cached snapshot before receiving broadcasts."""
    from playwright.sync_api import sync_playwright

    db = tmp_path / "shared.db"
    tui = Store.open(db)
    ops.create_node(tui, "Existing")
    srv, th, reg, port = _start_multi_server({"shared": db})
    base = f"http://127.0.0.1:{port}"
    try:
        with sync_playwright() as pw:
            browser = pw.chromium.launch(executable_path=CHROME, args=["--no-sandbox"])
            context = browser.new_context()
            # Force both tabs to work from their original snapshot.
            context.add_init_script("window.BroadcastChannel = undefined")
            a, b = context.new_page(), context.new_page()
            a.goto(f"{base}/")
            a.wait_for_selector("input[aria-label='Enable offline mode for shared']")
            a.evaluate("() => navigator.serviceWorker.ready.then(() => true)")
            a.click("input[aria-label='Enable offline mode for shared']")
            a.wait_for_selector("text=Offline mode enabled for shared")
            for tab in (a, b):
                tab.goto(f"{base}/shared/")
                tab.wait_for_selector("#tree a:has-text('Existing')")

            context.set_offline(True)
            for tab, name in [(a, "From A"), (b, "From B")]:
                tab.fill("input[aria-label='new top-level node']", name)
                tab.click("button[aria-label='Add node']")
                _wait_idb_has(tab, name)
            b.close()
            a.reload()
            for name in ["From A", "From B"]:
                a.wait_for_selector(f"#tree a:has-text('{name}')", timeout=6000)

            context.set_offline(False)
            for name in ["From A", "From B"]:
                a.wait_for_selector(f"#tree li[id^='row-']:not([id^='row--']) a:has-text('{name}')", timeout=10000)
            tui.sync()
            assert sorted(tui.index.get(i).name for i in tui.index.walk()) == ["Existing", "From A", "From B"]
            browser.close()
    finally:
        srv.should_exit = True
        th.join(timeout=5)
        reg.close_all()
        tui.close()
