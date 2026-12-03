"""Real-browser Playwright E2E tests for full-fidelity JSON export & import
across Chromium and WebKit (Safari engine):
  1. Online server DB (including behind a subpath prefix `/treenode_web`):
     Tools -> Download export (Whole tree, Hoisted subtree, Selected nodes) ->
     verify exact byte-for-byte parity with `export_text`, then upload & import
     into a second mounted DB and verify SQLite convergence (`check == []`).
  2. Offline cached server DB (`context.set_offline(True)`):
     Opt in offline mode -> go offline -> make offline edits (negative temp IDs)
     -> Tools -> Download export (Whole tree + Hoisted subtree) -> verify
     offline edits are included and the downloaded JSON cleanly imports into a
     fresh Python `Store.memory()`.
  3. Standalone browser-only IndexedDB local DB (tested in BOTH Chromium AND
     WebKit/Safari):
     Upload JSON on Mounts page -> open local DB -> click Export JSON on Mounts
     page (verifying delayed `URL.revokeObjectURL` works cleanly on WebKit!)
     and Download export in Tools -> verify full-fidelity round-trip & zero
     `pageerror`s.
"""

from __future__ import annotations

import json
import shutil
import socket
import threading
import time
from pathlib import Path

import pytest
import uvicorn

from treenode.core import ops
from treenode.core.check import check
from treenode.core.sheet import Sheet
from treenode.core.store import Store
from treenode.io import export_text, import_text
from treenode.web.server import Registry, Server

playwright = pytest.importorskip("playwright.sync_api")
CHROME = shutil.which("google-chrome") or shutil.which("chromium") or shutil.which("chrome")


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class _PrefixProxy:
    """Minimal ASGI proxy simulating Caddy `handle_path /prefix/*` + `X-Forwarded-Prefix`."""

    def __init__(self, app, prefix: str):
        self.app = app
        self.prefix = prefix.rstrip("/")

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http" and self.prefix and scope["path"].startswith(self.prefix):
            s = dict(scope)
            s["path"] = scope["path"][len(self.prefix):] or "/"
            s["headers"] = list(scope["headers"]) + [
                (b"x-forwarded-prefix", self.prefix.encode("ascii"))
            ]
            await self.app(s, receive, send)
            return
        await self.app(scope, receive, send)


def _start_multi_server(db_paths: dict[str, Path], *, root_path: str = ""):
    reg = Registry()
    for name, p in db_paths.items():
        reg.add(p, name)
    app = Server(reg, root_path=root_path)
    asgi = _PrefixProxy(app, root_path) if root_path else app
    port = _free_port()
    srv = uvicorn.Server(
        uvicorn.Config(asgi, host="127.0.0.1", port=port, log_level="warning")
    )
    th = threading.Thread(target=srv.run, daemon=True)
    th.start()
    for _ in range(100):
        if srv.started:
            break
        time.sleep(0.05)
    return srv, th, reg, port


def _seed_rich_db(path: Path) -> dict[str, int]:
    s = Store.open(path)
    try:
        t_proj = ops.create_type(s, "Project", icon="P", color="cyan")
        t_task = ops.create_type(s, "Task", parent_id=t_proj, icon="T", color="green")
        ops.set_type_default_tags(s, t_proj, ["proj"])
        f_title = ops.add_field_def(s, "type", t_proj, "title", "string", required=True)
        f_done = ops.add_field_def(s, "type", t_task, "done", "checkbox", allow_cancelled=True)
        f_cost = ops.add_field_def(s, "type", t_task, "cost", "currency", rollup="sum")
        f_grid = ops.add_field_def(s, "type", t_task, "grid", "spreadsheet")
        # Relax inherited required=True -> False on subtype
        ops.set_field_override(s, t_task, f_title, required=False)

        root = ops.create_node(s, "Projects #top", notes="Main notes\n日本語", type_id=t_proj)
        ops.set_field_value(s, root, f_title, "Main")
        ops.set_expanded(s, root, True)

        child = ops.create_node(s, "Build Rocket", root, type_id=t_task, notes="Specs #eng")
        ops.set_field_value(s, child, f_done, "cancelled")
        ops.set_field_value(s, child, f_cost, "1250.50 USD")
        sh = Sheet.empty().set_cell(0, 0, "Fuel").set_cell(0, 1, "100").set_cell(1, 1, "=B1*2")
        ops.set_field_value(s, child, f_grid, sh.dumps())
        ops.add_manual_tags(s, [child], ["urgent"])

        other = ops.create_node(s, "Inbox Item")
        ops.set_bookmark(s, child, letter="r", name="Rocket")
        sid = ops.save_search(s, "Urgent", "#urgent")
        ops.set_search_pinned(s, sid, True)
        vid = ops.save_voice_readout(s, "Morning", "#urgent", 12, skip_tags=True)
        ops.set_voice_readout_pinned(s, vid, True)
        return {"root": root, "child": child, "other": other}
    finally:
        s.close()


def _normalize_doc(raw: str) -> dict:
    from test_fuzz_json_export import normalize_json_doc

    return normalize_json_doc(raw)


@pytest.mark.skipif(CHROME is None, reason="needs Chrome/Chromium")
def test_e2e_online_json_export_scopes_and_reimport_with_subpath(tmp_path):
    """Online browser export (whole tree, hoisted subtree, selected nodes) behind
    a subpath prefix `/treenode_web`, plus file-upload re-import into a second DB."""
    from playwright.sync_api import sync_playwright

    work_db = tmp_path / "work.db"
    dest_db = tmp_path / "dest.db"
    ids = _seed_rich_db(work_db)
    Store.open(dest_db).close()

    # Capture ground truth from Python
    ref_store = Store.open(work_db, readonly=True)
    try:
        expected_whole = export_text(ref_store, "json")
        expected_hoist = export_text(ref_store, "json", [ids["root"]])
        expected_sel = export_text(ref_store, "json", [ids["other"]])
    finally:
        ref_store.close()

    srv, th, reg, port = _start_multi_server(
        {"work": work_db, "dest": dest_db}, root_path="/treenode_web"
    )
    base = f"http://127.0.0.1:{port}/treenode_web"
    page_errors: list[str] = []

    try:
        with sync_playwright() as pw:
            browser = pw.chromium.launch(executable_path=CHROME, args=["--no-sandbox"])
            context = browser.new_context(accept_downloads=True, viewport={"width": 1280, "height": 900})
            pg = context.new_page()
            pg.on("pageerror", lambda e: page_errors.append(str(e)))

            # 1. Open `work` under subpath prefix and export Whole tree as JSON
            pg.goto(f"{base}/work/")
            pg.wait_for_selector("#tree a:has-text('Projects #top')")
            pg.click("button[aria-label='Tools']")
            pg.wait_for_selector("[data-tools-export]")
            pg.select_option("[data-tools-export] select[aria-label='Export format']", "json")
            pg.select_option("[data-tools-export] select[aria-label='Export scope']", "all")

            whole_file = tmp_path / "downloaded_whole.json"
            with pg.expect_download() as dl_info:
                pg.click("[data-tools-export] button:has-text('Download export')")
            dl = dl_info.value
            assert dl.suggested_filename.endswith(".json")
            dl.save_as(str(whole_file))
            assert whole_file.read_text(encoding="utf-8") == expected_whole

            # 2. Export Hoisted subtree via Tools
            pg.goto(f"{base}/work/?hoist={ids['root']}")
            pg.wait_for_selector("#tree a:has-text('Build Rocket')")
            pg.click("button[aria-label='Tools']")
            pg.wait_for_selector(
                "[data-tools-export] select[aria-label='Export scope'] option[value='hoist']",
                state="attached",
            )
            pg.select_option("[data-tools-export] select[aria-label='Export scope']", "hoist")

            hoist_file = tmp_path / "downloaded_hoist.json"
            with pg.expect_download() as dl_hoist:
                pg.click("[data-tools-export] button:has-text('Download export')")
            dl_hoist.value.save_as(str(hoist_file))
            assert hoist_file.read_text(encoding="utf-8") == expected_hoist

            # 3. Export Selected nodes via Tools
            pg.goto(f"{base}/work/")
            pg.wait_for_selector(f"#row-{ids['other']} input[aria-label='select']")
            pg.check(f"#row-{ids['other']} input[aria-label='select']")
            pg.click("button[aria-label='Tools']")
            pg.wait_for_selector(
                "[data-tools-export] select[aria-label='Export scope'] option[value='selected']",
                state="attached",
            )
            pg.select_option("[data-tools-export] select[aria-label='Export scope']", "selected")

            sel_file = tmp_path / "downloaded_sel.json"
            with pg.expect_download() as dl_sel:
                pg.click("[data-tools-export] button:has-text('Download export')")
            dl_sel.value.save_as(str(sel_file))
            assert sel_file.read_text(encoding="utf-8") == expected_sel

            # 4. Upload whole_file into `dest` DB via Tools -> Load from file -> Import
            pg.goto(f"{base}/dest/tools")
            pg.wait_for_selector("[data-tools-import]")
            pg.set_input_files("[data-tools-import] input[type='file']", str(whole_file))
            # Auto-selects JSON format on .json file load
            assert pg.input_value("[data-tools-import] select[aria-label='Import format']") == "json"
            pg.click("[data-tools-import] button[type='submit']")
            pg.wait_for_selector("text=imported 2 top-level node")

            pg.click("button:has-text('← Tree')")
            pg.wait_for_selector("#tree a:has-text('Projects #top')")
            pg.wait_for_selector("#tree a:has-text('Inbox Item')")

            browser.close()
    finally:
        srv.should_exit = True
        th.join(timeout=5)
        reg.close_all()

    assert page_errors == [], page_errors

    # Verify dest_db SQLite matches work_db with full fidelity and zero check issues
    dst_store = Store.open(dest_db, readonly=True)
    try:
        assert check(dst_store) == []
        assert _normalize_doc(export_text(dst_store, "json")) == _normalize_doc(expected_whole)
    finally:
        dst_store.close()


@pytest.mark.skipif(CHROME is None, reason="needs Chrome/Chromium")
def test_e2e_offline_cached_json_export_after_offline_edits(tmp_path):
    """Enable offline cache, go offline, create an offline node (negative temp ID),
    download JSON exports (Whole tree + Hoisted subtree) directly from IndexedDB
    while offline, and verify they import cleanly into Python."""
    from playwright.sync_api import sync_playwright

    work_db = tmp_path / "work.db"
    ids = _seed_rich_db(work_db)
    srv, th, reg, port = _start_multi_server({"work": work_db})
    base = f"http://127.0.0.1:{port}"
    page_errors: list[str] = []

    try:
        with sync_playwright() as pw:
            browser = pw.chromium.launch(executable_path=CHROME, args=["--no-sandbox"])
            context = browser.new_context(accept_downloads=True, viewport={"width": 1280, "height": 900})
            pg = context.new_page()
            pg.on("pageerror", lambda e: page_errors.append(str(e)))

            # Opt in offline mode on mounts page and ensure SW controls the page
            pg.goto(f"{base}/")
            pg.wait_for_selector("a:has-text('work')")
            pg.evaluate("async () => { await navigator.serviceWorker.ready; }")
            pg.reload()
            pg.wait_for_selector("a:has-text('work')")
            pg.click("input[aria-label='Enable offline mode for work']")
            pg.wait_for_selector("text=Offline mode enabled for work")
            pg.click("a:has-text('work')")
            pg.wait_for_selector("#tree a:has-text('Projects #top')")

            # Go OFFLINE!
            context.set_offline(True)

            # Create a new offline node (gets negative temp ID)
            pg.fill("input[placeholder='New top-level node']", "Offline Added #local")
            pg.click("button[aria-label='Add node']")
            pg.wait_for_selector("#tree a:has-text('Offline Added #local')")

            # Export Whole tree while OFFLINE (generated by JS exportTablesToJson)
            pg.click("button[aria-label='Tools']")
            pg.wait_for_selector("[data-tools-export]")
            off_whole = tmp_path / "offline_whole.json"
            with pg.expect_download() as dl_off:
                pg.click("[data-tools-export] button:has-text('Download export')")
            dl_off.value.save_as(str(off_whole))
            off_text = off_whole.read_text(encoding="utf-8")
            off_doc = json.loads(off_text)
            assert off_doc["format"] == "treenode"
            root_names = [n["name"] for n in off_doc["nodes"]]
            assert root_names == ["Projects #top", "Inbox Item", "Offline Added #local"]
            assert any(n["ref"] < 0 for n in off_doc["nodes"])  # negative temp ID!
            assert len(off_doc["saved_searches"]) == 1
            assert len(off_doc["voice_readouts"]) == 1

            # Also test Hoisted subtree export while OFFLINE
            pg.click("button:has-text('← Tree')")
            pg.wait_for_selector(f"#row-{ids['root']} a:has-text('Projects #top')")
            pg.click(f"#row-{ids['root']} a:has-text('Projects #top')")
            pg.wait_for_selector("button[aria-label='Zoom into this subtree']")
            pg.click("button[aria-label='Zoom into this subtree']")
            pg.wait_for_selector("#tree a:has-text('Build Rocket')")
            pg.click("button[aria-label='Tools']")
            pg.wait_for_selector(
                "[data-tools-export] select[aria-label='Export scope'] option[value='hoist']",
                state="attached",
            )
            pg.select_option("[data-tools-export] select[aria-label='Export scope']", "hoist")

            off_hoist = tmp_path / "offline_hoist.json"
            with pg.expect_download() as dl_hoist:
                pg.click("[data-tools-export] button:has-text('Download export')")
            dl_hoist.value.save_as(str(off_hoist))
            hoist_doc = json.loads(off_hoist.read_text(encoding="utf-8"))
            assert [n["name"] for n in hoist_doc["nodes"]] == ["Projects #top"]
            assert "saved_searches" not in hoist_doc
            assert "voice_readouts" not in hoist_doc

            browser.close()
    finally:
        srv.should_exit = True
        th.join(timeout=5)
        reg.close_all()

    assert page_errors == [], page_errors

    # Offline-exported JSON (including negative temp ID) imports cleanly into Python
    fresh = Store.memory()
    import_text(fresh, "json", off_text)
    assert check(fresh) == []
    assert [fresh.index.get(i).name for i in fresh.index.roots()] == [
        "Projects #top",
        "Inbox Item",
        "Offline Added #local",
    ]


@pytest.mark.parametrize("engine_name", ["chromium", "webkit"])
def test_e2e_local_db_json_import_and_export_chromium_and_webkit(tmp_path, engine_name: str):
    """Test MountsPage Import JSON -> Export JSON and Tools Download export on
    standalone local IndexedDB databases in BOTH Chromium and WebKit (Safari)."""
    from playwright.sync_api import sync_playwright

    work_db = tmp_path / "work.db"
    _seed_rich_db(work_db)
    ref_store = Store.open(work_db, readonly=True)
    try:
        seed_json = export_text(ref_store, "json")
    finally:
        ref_store.close()
    seed_file = tmp_path / "seed_rich.json"
    seed_file.write_text(seed_json, encoding="utf-8")

    srv, th, reg, port = _start_multi_server({"work": work_db})
    base = f"http://127.0.0.1:{port}"
    page_errors: list[str] = []

    try:
        with sync_playwright() as pw:
            if engine_name == "chromium":
                if CHROME is None:
                    pytest.skip("needs Chrome/Chromium")
                browser = pw.chromium.launch(executable_path=CHROME, args=["--no-sandbox"])
            else:
                try:
                    browser = pw.webkit.launch()
                except Exception as exc:
                    pytest.skip(f"WebKit browser unavailable: {exc}")

            context = browser.new_context(accept_downloads=True, viewport={"width": 1280, "height": 900})
            pg = context.new_page()
            pg.on("pageerror", lambda e: page_errors.append(str(e)))

            # 1. Import JSON into a new standalone local browser DB on Mounts page
            pg.goto(f"{base}/")
            pg.wait_for_selector("input[aria-label='Import JSON into browser database']", state="attached")
            pg.set_input_files("input[aria-label='Import JSON into browser database']", str(seed_file))
            pg.wait_for_selector("a:has-text('seed_rich')")

            # 2. Click `Export JSON` right on MountsPage (exercises Safari-safe revokeObjectURL!)
            mounts_dl_file = tmp_path / f"mounts_{engine_name}.json"
            with pg.expect_download() as dl_mounts:
                pg.click("button:has-text('Export JSON')")
            dl_mounts.value.save_as(str(mounts_dl_file))
            mounts_text = mounts_dl_file.read_text(encoding="utf-8")
            assert _normalize_doc(mounts_text) == _normalize_doc(seed_json)

            # 3. Open the local DB, verify tree loaded, and export from Tools too
            pg.click("a:has-text('seed_rich')")
            pg.wait_for_selector("#tree a:has-text('Projects #top')")
            pg.wait_for_selector("#tree a:has-text('Build Rocket')")
            pg.click("button[aria-label='Tools']")
            pg.wait_for_selector("[data-tools-export]")

            tools_dl_file = tmp_path / f"tools_{engine_name}.json"
            with pg.expect_download() as dl_tools:
                pg.click("[data-tools-export] button:has-text('Download export')")
            dl_tools.value.save_as(str(tools_dl_file))
            assert _normalize_doc(tools_dl_file.read_text(encoding="utf-8")) == _normalize_doc(seed_json)

            browser.close()
    finally:
        srv.should_exit = True
        th.join(timeout=5)
        reg.close_all()

    assert page_errors == [], page_errors
