"""Tests for Milestone 2 PWA manifest, Service Worker scoping, and icons."""

from starlette.testclient import TestClient

from treenode.core import ops
from treenode.core.store import Store
from treenode.web.app import create_app
from treenode.web.server import create_server


def test_pwa_manifest_sw_and_icons_with_forwarded_prefix(tmp_path):
    db = tmp_path / "notes.db"
    s = Store.open(db)
    ops.create_node(s, "Hello")
    s.close()

    srv = create_server(token="t", mounts_file=tmp_path / "m.json")
    srv.registry.add(db, "notes")
    try:
        c = TestClient(srv)

        # Root manifest (no prefix)
        m0 = c.get("/manifest.webmanifest")
        assert m0.status_code == 200
        assert "application/manifest+json" in m0.headers["content-type"]
        j0 = m0.json()
        assert j0["start_url"] == "/"
        assert j0["scope"] == "/"
        assert j0["theme_color"] == "#000000"
        assert j0["background_color"] == "#000000"
        assert any(ic["sizes"] == "192x192" for ic in j0["icons"])
        assert any(ic["sizes"] == "512x512" and ic.get("purpose") == "maskable" for ic in j0["icons"])

        # Subpath manifest via X-Forwarded-Prefix
        m1 = c.get("/manifest.webmanifest", headers={"X-Forwarded-Prefix": "/treenode_web"})
        assert m1.status_code == 200
        j1 = m1.json()
        assert j1["start_url"] == "/treenode_web/"
        assert j1["scope"] == "/treenode_web/"
        assert all(ic["src"].startswith("/treenode_web/static/icons/") for ic in j1["icons"])

        # Service worker scoped to X-Forwarded-Prefix
        sw = c.get("/sw.js", headers={"X-Forwarded-Prefix": "/treenode_web"})
        assert sw.status_code == 200
        assert "javascript" in sw.headers["content-type"]
        assert sw.headers["service-worker-allowed"] == "/treenode_web/"
        assert 'const SCOPE = "/treenode_web/";' in sw.text
        assert 'credentials: "same-origin"' in sw.text

        # All PNG icons are served cleanly
        for icon in ("icon-192.png", "icon-512.png", "icon-512-maskable.png", "apple-touch-icon.png"):
            r = c.get(f"/static/icons/{icon}")
            assert r.status_code == 200, icon
            assert r.content[:8] == b"\x89PNG\r\n\x1a\n"
    finally:
        srv.registry.close_all()


def test_single_db_app_serves_manifest_and_sw():
    s = Store.memory()
    try:
        c = TestClient(create_app(s))
        assert c.get("/manifest.webmanifest").status_code == 200
        assert c.get("/sw.js").status_code == 200
    finally:
        s.close()


def test_write_stats_option_reaches_every_page(tmp_path):
    """treenode-web --write-stats turns on the browser's local write counter."""
    db = tmp_path / "notes.db"
    s = Store.open(db)
    ops.create_node(s, "Hello")
    s.close()
    for on in (False, True):
        srv = create_server(token="t", mounts_file=tmp_path / "m.json", write_stats=on)
        srv.registry.add(db, "notes")
        try:
            c = TestClient(srv)
            for path in ("/", "/notes/", "/local/abc/", "/nope/"):
                html = c.get(path).text
                assert ('data-write-stats="1"' in html) is on, (on, path)
                assert 'data-debug-api="1"' not in html
        finally:
            srv.registry.close_all()
    create_server(token="t", mounts_file=tmp_path / "m.json")  # back to the default (off)


def test_debug_api_option_reaches_every_page(tmp_path):
    """treenode-web --debug-api exposes window.treenode in the browser."""
    db = tmp_path / "notes.db"
    Store.open(db).close()
    for on in (False, True):
        srv = create_server(token="t", mounts_file=tmp_path / "m.json", debug_api=on)
        srv.registry.add(db, "notes")
        try:
            c = TestClient(srv)
            for path in ("/", "/notes/", "/local/abc/"):
                assert ('data-debug-api="1"' in c.get(path).text) is on, (on, path)
        finally:
            srv.registry.close_all()
    create_server(token="t", mounts_file=tmp_path / "m.json")  # back to the default (off)


def test_spa_and_sw_share_versioned_static_asset_urls(tmp_path):
    """HTML and SW precache must share exact ?v=<hash> URLs, and the SW must
    match ?v= strictly online so new HTML never loads stale JS/CSS."""
    from treenode.web.pwa import asset_version

    db = tmp_path / "notes.db"
    Store.open(db).close()
    srv = create_server(token="t", mounts_file=tmp_path / "m.json")
    srv.registry.add(db, "notes")
    try:
        c = TestClient(srv)
        ver = asset_version()
        hdrs = {"X-Forwarded-Prefix": "/treenode_web"}
        html = c.get("/notes/", headers=hdrs).text
        sw = c.get("/sw.js", headers=hdrs).text
        for rel in ("app/app.js", "app.css", "daisyui.min.css"):
            url = f"/treenode_web/static/{rel}?v={ver}"
            assert url in html, url
            assert f'"{url}"' in sw, url
        assert "await cache.match(req);" in sw
    finally:
        srv.registry.close_all()
