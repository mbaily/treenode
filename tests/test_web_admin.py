"""Switching databases at runtime (admin API, treenode-ctl), running with no
database, and serving under a path prefix behind Caddy."""

import json
import os
import shutil
import socket
import subprocess
import sys
import time
from pathlib import Path

import httpx
import pytest
from starlette.testclient import TestClient

from treenode.core import ops
from treenode.core.store import Store
from treenode.web.app import create_app

HX = {"HX-Request": "true"}
TOKEN = "s3cret-token"
REPO = Path(__file__).resolve().parent.parent


def auth(token=TOKEN):
    return {"Authorization": f"Bearer {token}"}


def make_db(path: Path, *names: str) -> Path:
    s = Store.open(path)
    for n in names:
        ops.create_node(s, n)
    s.close()
    return path


@pytest.fixture
def app(tmp_path):
    return create_app(None, token=TOKEN, state_file=tmp_path / "state.json")


def test_starts_without_a_database(app):
    c = TestClient(app)
    r = c.get("/")
    assert r.status_code == 200 and "no database" in r.text
    assert "No database open" in c.get("/nodb").text
    assert "No database open" in c.get("/tree").text
    r = c.post("/node/new", data={"name": "x"}, headers=HX)
    assert "alert-error" in r.text and "treenode-ctl open" in r.text
    assert c.get("/admin/status", headers=auth()).json() == {"open": False, "generation": 0}


def test_admin_auth(app):
    c = TestClient(app)
    assert c.get("/admin/status").status_code == 401
    assert c.get("/admin/status", headers=auth("wrong")).status_code == 401
    assert c.get("/admin/status", headers=auth() | {"X-Forwarded-For": "1.2.3.4"}).status_code == 403
    assert c.get("/admin/status", headers=auth() | {"X-Forwarded-Prefix": "/treenode_web"}).status_code == 403
    assert c.post("/admin/open", json={"path": "/x"}).status_code == 401
    no_token = create_app(None)            # no token configured: admin disabled
    assert TestClient(no_token).get("/admin/status", headers=auth("")).status_code == 401


def test_open_switch_and_errors(app, tmp_path):
    a = make_db(tmp_path / "a.db", "in A")
    b = make_db(tmp_path / "b.db", "in B")
    (tmp_path / "junk.db").write_text("not sqlite")
    c = TestClient(app)
    browser = TestClient(app)

    def open_(path, **kw):
        return c.post("/admin/open", json={"path": str(path), **kw}, headers=auth())

    r = open_(a)
    assert r.status_code == 200 and r.json()["path"] == str(a) and r.json()["nodes"] == 1
    assert "in A" in browser.get("/tree").text
    q = browser.get("/").text.split('hx-get="poll?')[1].split('"')[0].replace("&amp;", "&")
    assert browser.get(f"/poll?{q}").status_code == 204
    ok = browser.post("/node/new", data={"name": "added in A"}, headers=HX)
    assert "alert-success" in ok.text
    first_store = app.state.tn.store

    r = open_(b)
    assert r.json()["generation"] == 2
    poll = browser.get(f"/poll?{q}")                         # open pages reload
    assert poll.status_code == 204 and poll.headers["HX-Refresh"] == "true"
    assert "in B" in browser.get("/tree").text and "in A" not in browser.get("/tree").text
    with pytest.raises(Exception):
        first_store.read("SELECT 1")                         # old file was closed
    assert json.loads((tmp_path / "state.json").read_text()) == {"db": str(b), "readonly": False}

    for path, kw, msg in [
        (tmp_path / "missing.db", {}, "does not exist (use --create"),
        ("relative.db", {}, "must be absolute"),
        (tmp_path, {}, "is a directory"),
        (tmp_path / "nodir" / "x.db", {"create": True}, "does not exist"),
        (tmp_path / "junk.db", {}, "not a database"),
        (tmp_path / "missing.db", {"readonly": True}, "does not exist"),
    ]:
        r = open_(path, **kw)
        assert r.status_code == 400 and msg in r.json()["error"], (path, r.json())
    assert app.state.tn.store.path == b                      # failed opens change nothing

    r = open_(tmp_path / "new.db", create=True)
    assert r.status_code == 200 and r.json()["nodes"] == 0
    r = open_(a, readonly=True)
    assert r.json()["readonly"] is True
    assert "alert-error" in browser.post("/node/new", data={"name": "x"}, headers=HX).text
    assert c.post("/admin/open", content=b"nope", headers=auth()).status_code == 400
    assert c.post("/admin/open", json={"x": 1}, headers=auth()).status_code == 400
    # A's edits are there; undo history from before the switch still works
    open_(a)
    assert "added in A" in browser.get("/tree").text
    assert "undid" in browser.post("/undo", headers=HX).text


def test_prefix_base_href_and_cookie_path(tmp_path):
    store = Store.open(make_db(tmp_path / "p.db", "x"), session="web")
    app = create_app(store)
    c = TestClient(app)
    r = c.get("/", headers={"X-Forwarded-Prefix": "/treenode_web"})
    assert '<base href="/treenode_web/">' in r.text
    assert "Path=/treenode_web/" in r.headers["set-cookie"]
    evil = TestClient(app).get("/", headers={"X-Forwarded-Prefix": '/a"><script>'})
    assert '<base href="/">' in evil.text and "<script>" not in evil.text.split("<body")[0]
    rp = TestClient(app, root_path="/treenode_web").get("/")
    assert '<base href="/treenode_web/">' in rp.text
    store.close()


# ---- real processes: treenode-web + treenode-ctl -----------------------------------------

def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class Server:
    def __init__(self, tmp: Path, *args: str):
        self.port = free_port()
        self.env = os.environ | {"XDG_CONFIG_HOME": str(tmp / "cfg"),
                                 "TREENODE_WEB_URL": f"http://127.0.0.1:{self.port}"}
        self.proc = subprocess.Popen(
            [sys.executable, "-m", "treenode.web.cli", *args, "--port", str(self.port)],
            env=self.env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        self.url = f"http://127.0.0.1:{self.port}"
        for _ in range(150):
            try:
                httpx.get(self.url + "/", timeout=1)
                return
            except httpx.TransportError:
                if self.proc.poll() is not None:
                    raise RuntimeError(self.proc.stderr.read())
                time.sleep(0.1)
        raise RuntimeError("server did not start")

    def ctl(self, *args: str, cwd: Path | None = None) -> subprocess.CompletedProcess:
        return subprocess.run([sys.executable, "-m", "treenode.web.ctl", *args], env=self.env,
                              capture_output=True, text=True, cwd=cwd, timeout=60)

    def stop(self) -> str:
        self.proc.terminate()
        _, err = self.proc.communicate(timeout=10)
        return err


def test_ctl_switches_running_server(tmp_path):
    a = make_db(tmp_path / "a.db", "alpha")
    make_db(tmp_path / "b.db", "beta")
    srv = Server(tmp_path)                      # no path: starts with nothing open
    try:
        token_file = tmp_path / "cfg" / "treenode" / "web-token"
        assert oct(token_file.stat().st_mode & 0o777) == "0o600"
        r = srv.ctl("status")
        assert r.returncode == 0 and r.stdout.strip() == "no database open"
        r = srv.ctl("open", "a.db", cwd=tmp_path)            # relative to the caller's cwd
        assert r.returncode == 0 and r.stdout.strip() == f"serving {a} — 1 node(s)"
        assert "alpha" in httpx.get(srv.url + "/tree").text
        r = srv.ctl("open", str(tmp_path / "b.db"), "--readonly")
        assert "(read-only)" in r.stdout and "beta" in httpx.get(srv.url + "/tree").text
        r = srv.ctl("open", str(tmp_path / "nope.db"))
        assert r.returncode != 0 and "use --create" in r.stderr
        r = srv.ctl("open", "--create", str(tmp_path / "fresh.db"))
        assert r.returncode == 0 and "0 node(s)" in r.stdout
        r = srv.ctl("--token-file", str(tmp_path / "missing-token"), "status")
        assert r.returncode != 0 and "cannot read token file" in r.stderr
        (tmp_path / "bad-token").write_text("wrong\n")
        r = srv.ctl("--token-file", str(tmp_path / "bad-token"), "status")
        assert r.returncode != 0 and "bad or missing token" in r.stderr
    finally:
        srv.stop()
    # restarted without a path: reopens the last database
    srv2 = Server(tmp_path)
    try:
        assert srv2.ctl("status").stdout.strip() == f"serving {tmp_path / 'fresh.db'} — 0 node(s)"
    finally:
        srv2.stop()
    r = subprocess.run([sys.executable, "-m", "treenode.web.ctl", "--url", "http://127.0.0.1:1",
                        "status"], env=srv.env, capture_output=True, text=True, timeout=30)
    assert r.returncode != 0 and "is the service running" in r.stderr


def test_server_remembered_file_gone(tmp_path):
    a = make_db(tmp_path / "a.db", "alpha")
    srv = Server(tmp_path, str(a))
    srv.stop()
    a.unlink()
    srv = Server(tmp_path)
    try:
        assert srv.ctl("status").stdout.strip() == "no database open"
    finally:
        err = srv.stop()
    assert "could not reopen" in err


# ---- behind a real Caddy, exactly as deployed ------------------------------------------------

CADDY = shutil.which("caddy")


@pytest.fixture
def behind_caddy(tmp_path):
    if CADDY is None:
        pytest.skip("caddy not installed")
    db = make_db(tmp_path / "c.db", "via caddy")
    srv = Server(tmp_path, str(db))
    hashed = subprocess.run([CADDY, "hash-password", "--plaintext", "pw"], capture_output=True,
                            text=True, check=True).stdout.strip()
    users = tmp_path / "users"
    users.write_text(f"tester {hashed}\n")
    snippet = (REPO / "deploy" / "treenode_web.caddy").read_text()
    snippet = snippet.replace("/etc/caddy/treenode-users", str(users))
    snippet = snippet.replace("127.0.0.1:3109", f"127.0.0.1:{srv.port}")
    cport = free_port()
    caddyfile = tmp_path / "Caddyfile"
    caddyfile.write_text("{\n\tadmin off\n\tauto_https off\n\tpersist_config off\n}\n\n"
                         f"http://127.0.0.1:{cport} {{\n\tencode zstd gzip\n{snippet}\n"
                         "\thandle {\n\t\trespond \"Not found\" 404\n\t}\n}\n")
    caddy = subprocess.Popen([CADDY, "run", "--config", str(caddyfile), "--adapter", "caddyfile"],
                             env=srv.env | {"HOME": str(tmp_path)}, stdout=subprocess.PIPE,
                             stderr=subprocess.PIPE, text=True)
    base = f"http://127.0.0.1:{cport}"
    for _ in range(100):
        try:
            httpx.get(base + "/", timeout=1)
            break
        except httpx.TransportError:
            if caddy.poll() is not None:
                raise RuntimeError(caddy.stderr.read())
            time.sleep(0.1)
    yield base, srv, tmp_path
    caddy.terminate()
    caddy.wait(timeout=10)
    srv.stop()


def test_behind_caddy_subpath(behind_caddy):
    base, srv, tmp = behind_caddy
    assert httpx.get(base + "/treenode_web/").status_code == 401        # login required
    with httpx.Client(base_url=base, auth=("tester", "pw"), timeout=10) as c:
        r = c.get("/treenode_web", follow_redirects=False)
        assert r.status_code == 308 and r.headers["location"] in ("/treenode_web/", "/treenode_web/?")
        r = c.get("/treenode_web/")
        assert r.status_code == 200 and '<base href="/treenode_web/">' in r.text
        assert "Path=/treenode_web/" in r.headers["set-cookie"]
        assert "via caddy" in c.get("/treenode_web/tree").text
        assert c.get("/treenode_web/static/htmx.min.js").status_code == 200
        # a browser POST through the proxy (same origin) works
        r = c.post("/treenode_web/node/new", data={"name": "posted via caddy"},
                   headers=HX | {"Origin": base})
        assert "alert-success" in r.text
        # the admin API is not reachable through the proxy, even with the token
        token = (tmp / "cfg" / "treenode" / "web-token").read_text().strip()
        for path in ("/treenode_web/admin/status", "/treenode_web/admin/open", "/treenode_web/admin"):
            assert c.get(path, headers={"Authorization": f"Bearer {token}"}).status_code == 404
        # ... while treenode-ctl on the loopback port works
        assert "2 node(s)" in srv.ctl("status").stdout
        assert c.get("/elsewhere").status_code == 404


def test_browser_behind_caddy(behind_caddy):
    playwright = pytest.importorskip("playwright.sync_api")
    chrome = shutil.which("google-chrome") or shutil.which("chromium")
    if chrome is None:
        pytest.skip("needs Chrome")
    base, srv, tmp = behind_caddy
    with playwright.sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=chrome, args=["--no-sandbox"])
        ctx = browser.new_context(http_credentials={"username": "tester", "password": "pw"})
        pg = ctx.new_page()
        errors: list[str] = []
        pg.on("pageerror", lambda e: errors.append(str(e)))
        failed: list[str] = []
        pg.on("response", lambda r: failed.append(r.url) if r.status >= 400 else None)
        pg.goto(base + "/treenode_web/")
        pg.wait_for_selector("#tree li:has-text('via caddy')")
        pg.fill("aside input[placeholder='New top-level node']", "added in browser")
        pg.click("aside button:has-text('Add')")
        pg.wait_for_selector("#tree li:has-text('added in browser')")
        pg.click("#tree a:has-text('added in browser')")
        pg.wait_for_selector("#panel input[aria-label=name]")
        pg.fill("#panel input[aria-label=name]", "renamed in browser")
        pg.click("#panel button:has-text('Rename')")
        pg.wait_for_selector("#tree li:has-text('renamed in browser')")
        # switching the database from the command line reloads the open page
        other = make_db(tmp / "other.db", "in the other file")
        assert srv.ctl("open", str(other)).returncode == 0
        pg.wait_for_selector("#tree li:has-text('in the other file')", timeout=10000)
        assert errors == [] and failed == []
        browser.close()
