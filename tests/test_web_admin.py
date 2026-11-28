"""Several databases served at once, each at its own subpath, managed with
treenode-ctl; and the whole thing behind a real Caddy as deployed."""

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
from treenode.web.server import create_server, default_name

SYNC_HDR = {"X-Requested-With": "treenode"}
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
def server(tmp_path):
    srv = create_server(token=TOKEN, mounts_file=tmp_path / "mounts.json")
    yield srv
    srv.registry.close_all()


def add(c, path, name=None, **kw):
    return c.post("/admin/mounts", json={"path": str(path), "name": name, **kw}, headers=auth())


def test_admin_auth(server):
    c = TestClient(server)
    assert c.get("/admin/mounts").status_code == 401
    assert c.get("/admin/mounts", headers=auth("wrong")).status_code == 401
    for h in ("X-Forwarded-For", "X-Forwarded-Prefix", "Via"):
        assert c.get("/admin/mounts", headers=auth() | {h: "/x"}).status_code == 403
    assert c.post("/admin/mounts", json={"path": "/x"}).status_code == 401
    assert c.delete("/admin/mounts/x").status_code == 401
    no_token = create_server()
    assert TestClient(no_token).get("/admin/mounts", headers=auth("")).status_code == 401


def test_add_list_remove_and_serve(server, tmp_path):
    a = make_db(tmp_path / "work notes.db", "in A")
    b = make_db(tmp_path / "b.db", "in B")
    c = TestClient(server)
    assert c.get("/admin/mounts", headers=auth()).json() == {"mounts": []}
    assert "No databases mounted yet" in c.get("/").text

    r = add(c, a)                                   # default name from the file
    assert r.status_code == 200, r.text
    assert r.json() == {"name": "work-notes", "path": str(a), "readonly": False,
                        "url": "/work-notes/", "nodes": 1}
    assert add(c, b, "bee", readonly=True).json()["readonly"] is True
    names = [m["name"] for m in c.get("/admin/mounts", headers=auth()).json()["mounts"]]
    assert names == ["work-notes", "bee"]
    saved = json.loads((tmp_path / "mounts.json").read_text())
    assert [m["name"] for m in saved["mounts"]] == ["work-notes", "bee"]

    # each subpath serves its own file, simultaneously
    r = c.get("/work-notes/")
    assert '<base href="/work-notes/">' in r.text and "Path=/work-notes/" in r.headers["set-cookie"]
    snap_a = c.get("/work-notes/api/sync/full").json()
    assert [n["name"] for n in snap_a["tables"]["node"]] == ["in A"]
    snap_b = c.get("/bee/api/sync/full").json()
    assert [n["name"] for n in snap_b["tables"]["node"]] == ["in B"]
    assert c.get("/bee", follow_redirects=False).headers["location"] == "/bee/"
    ok = c.post(
        "/work-notes/api/sync/push",
        json={"client_id": "t1", "ops": [{"op_id": "1", "type": "node.create", "ts": "2030-01-01T00:00:01Z", "payload": {"temp_id": -1, "name": "added to A", "parent_id": None}}]},
        headers=SYNC_HDR,
    )
    assert ok.status_code == 200 and ok.json()["ok"] is True
    ro_push = c.post(
        "/bee/api/sync/push",
        json={"client_id": "t1", "ops": [{"op_id": "2", "type": "node.create", "ts": "2030-01-01T00:00:02Z", "payload": {"temp_id": -1, "name": "x", "parent_id": None}}]},
        headers=SYNC_HDR,
    )
    assert ro_push.status_code == 403  # read-only
    assert c.get("/work-notes/static/app/app.js").status_code == 200
    index = c.get("/").text
    assert 'href="work-notes/"' in index and "read-only" in index

    # errors
    for path, name, kw, msg in [
        (a, "other", {}, "already mounted as 'work-notes'"),
        (tmp_path / "c.db", "bee", {"create": True}, "'bee' is already mounted"),
        (tmp_path / "missing.db", None, {}, "use --create"),
        ("relative.db", None, {}, "must be absolute"),
        (tmp_path, None, {}, "is a directory"),
        (tmp_path / "c.db", "admin", {"create": True}, "invalid name"),
        (tmp_path / "c.db", "has/slash", {"create": True}, "invalid name"),
        (tmp_path / "c.db", "-x", {"create": True}, "invalid name"),
    ]:
        r = add(c, path, name, **kw)
        assert r.status_code == 400 and msg in r.json()["error"], (path, name, r.json())
    (tmp_path / "junk.db").write_text("not sqlite")
    assert "not a database" in add(c, tmp_path / "junk.db").json()["error"]
    assert add(c, tmp_path / "fresh.db", create=True).json()["nodes"] == 0
    assert c.post("/admin/mounts", content=b"x", headers=auth()).status_code == 400

    # remove: the subpath stops; open pages reload; the file is untouched
    store_b = server.registry.mounts["bee"].store
    r = c.delete("/admin/mounts/bee", headers=auth())
    assert r.json() == {"removed": "bee", "path": str(b)}
    with pytest.raises(Exception):
        store_b.read("SELECT 1")
    assert c.get("/bee/api/sync/full").status_code == 404
    assert "Nothing is mounted at" in c.get("/bee/").text
    assert c.get("/bee/api/meta").status_code == 404
    assert c.delete("/admin/mounts/bee", headers=auth()).status_code == 404
    check_b = Store.open(b)
    assert [check_b.index.get(i).name for i in check_b.index.roots()] == ["in B"]
    check_b.close()


def test_restore_after_restart(tmp_path):
    a = make_db(tmp_path / "a.db", "alpha")
    b = make_db(tmp_path / "b.db", "beta")
    s1 = create_server(token=TOKEN, mounts_file=tmp_path / "m.json")
    s1.registry.add(a, "a")
    s1.registry.add(b, "b", readonly=True)
    s1.registry.close_all()
    b.unlink()
    s2 = create_server(token=TOKEN, mounts_file=tmp_path / "m.json")
    problems = s2.registry.restore()
    assert len(problems) == 1 and problems[0].startswith("b:")
    c = TestClient(s2)
    ms = c.get("/admin/mounts", headers=auth()).json()["mounts"]
    assert ms[0]["nodes"] == 1 and "does not exist" in ms[1]["error"]
    assert any(n["name"] == "alpha" for n in c.get("/a/api/sync/full").json()["tables"]["node"])
    r = c.get("/b/")
    assert r.status_code == 503 and "could not be opened" in r.text
    c.delete("/admin/mounts/b", headers=auth())
    assert [m["name"] for m in c.get("/admin/mounts", headers=auth()).json()["mounts"]] == ["a"]
    s2.registry.close_all()


def test_prefixes(server, tmp_path):
    a = make_db(tmp_path / "a.db", "x")
    server.registry.add(a, "a")
    c = TestClient(server)
    r = c.get("/a/", headers={"X-Forwarded-Prefix": "/treenode_web"})
    assert '<base href="/treenode_web/a/">' in r.text
    assert "Path=/treenode_web/a/" in r.headers["set-cookie"]
    assert '<base href="/treenode_web/">' in c.get("/", headers={"X-Forwarded-Prefix": "/treenode_web"}).text
    assert c.get("/a", headers={"X-Forwarded-Prefix": "/treenode_web"},
                 follow_redirects=False).headers["location"] == "/treenode_web/a/"
    evil = c.get("/a/", headers={"X-Forwarded-Prefix": '/x"><script>'})
    assert '<base href="/a/">' in evil.text
    rooted = create_server(root_path="/treenode_web")
    rooted.registry.add(make_db(tmp_path / "r.db", "r"), "r")
    rc = TestClient(rooted, root_path="/treenode_web")
    assert '<base href="/treenode_web/r/">' in rc.get("/treenode_web/r/").text
    rooted.registry.close_all()


def test_default_names():
    assert default_name(Path("/x/My Notes (2026).db")) == "My-Notes-2026"
    assert default_name(Path("/x/.hidden.db")) == "hidden"
    assert default_name(Path("/x/___.db")) == "db___"


# ---- real processes -------------------------------------------------------------------------

def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class Proc:
    def __init__(self, tmp: Path, *args: str, port: int | None = None):
        self.port = port or free_port()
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


def test_ctl_with_real_server(tmp_path):
    a = make_db(tmp_path / "a.db", "alpha")
    make_db(tmp_path / "b.db", "beta")
    srv = Proc(tmp_path)
    try:
        tf = tmp_path / "cfg" / "treenode" / "web-token"
        assert oct(tf.stat().st_mode & 0o777) == "0o600"
        assert srv.ctl("list").stdout.strip() == "no databases mounted"
        r = srv.ctl("add", "a.db", cwd=tmp_path)                  # relative to the caller
        assert r.returncode == 0 and r.stdout.startswith("added  /a/") and str(a) in r.stdout
        r = srv.ctl("add", str(tmp_path / "b.db"), "beta-docs", "--readonly")
        assert r.returncode == 0 and "read-only" in r.stdout
        r = srv.ctl("add", "--create", str(tmp_path / "new.db"), "new")
        assert r.returncode == 0 and "0 node(s)" in r.stdout
        lines = srv.ctl("ls").stdout.strip().splitlines()
        assert [ln.split()[0] for ln in lines] == ["/a/", "/beta-docs/", "/new/"]
        assert any(n["name"] == "alpha" for n in httpx.get(srv.url + "/a/api/sync/full").json()["tables"]["node"])
        assert any(n["name"] == "beta" for n in httpx.get(srv.url + "/beta-docs/api/sync/full").json()["tables"]["node"])
        r = srv.ctl("add", str(a), "again")
        assert r.returncode != 0 and "already mounted as 'a'" in r.stderr
        r = srv.ctl("rm", "new")
        assert r.returncode == 0 and "removed new" in r.stdout and (tmp_path / "new.db").exists()
        r = srv.ctl("remove", "nope")
        assert r.returncode != 0 and "no database is mounted as 'nope'" in r.stderr
        (tmp_path / "bad").write_text("wrong\n")
        r = srv.ctl("--token-file", str(tmp_path / "bad"), "list")
        assert r.returncode != 0 and "bad or missing token" in r.stderr
        r = srv.ctl("--token-file", str(tmp_path / "missing"), "list")
        assert r.returncode != 0 and "cannot read token file" in r.stderr
    finally:
        srv.stop()
    srv2 = Proc(tmp_path)                              # restart: mappings come back
    try:
        assert [ln.split()[0] for ln in srv2.ctl("list").stdout.splitlines()] == ["/a/", "/beta-docs/"]
    finally:
        srv2.stop()
    srv3 = Proc(tmp_path, str(a))                      # PATH already mounted: not duplicated
    try:
        assert len(srv3.ctl("list").stdout.splitlines()) == 2
    finally:
        srv3.stop()
    r = subprocess.run([sys.executable, "-m", "treenode.web.ctl", "--url", "http://127.0.0.1:1",
                        "list"], env=srv.env, capture_output=True, text=True, timeout=30)
    assert r.returncode != 0 and "is the service running" in r.stderr


# ---- behind a real Caddy, exactly as deployed --------------------------------------------------

CADDY = shutil.which("caddy")


@pytest.fixture
def behind_caddy(tmp_path):
    if CADDY is None:
        pytest.skip("caddy not installed")
    srv = Proc(tmp_path, "--root-path", "/treenode_web")
    assert srv.ctl("add", str(make_db(tmp_path / "work.db", "work item")), "work").returncode == 0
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


def test_behind_caddy_subpaths(behind_caddy):
    base, srv, tmp = behind_caddy
    assert httpx.get(base + "/treenode_web/").status_code == 401        # login required
    with httpx.Client(base_url=base, auth=("tester", "pw"), timeout=10) as c:
        assert c.get("/treenode_web", follow_redirects=False).status_code == 308
        idx = c.get("/treenode_web/")
        assert idx.status_code == 200 and '<base href="/treenode_web/">' in idx.text
        assert 'href="work/"' in idx.text
        r = c.get("/treenode_web/work/")
        assert '<base href="/treenode_web/work/">' in r.text
        assert "Path=/treenode_web/work/" in r.headers["set-cookie"]
        assert any(n["name"] == "work item" for n in c.get("/treenode_web/work/api/sync/full").json()["tables"]["node"])
        r = c.get("/treenode_web/work", follow_redirects=False)
        assert r.status_code == 308 and r.headers["location"] == "/treenode_web/work/"
        r = c.post(
            "/treenode_web/work/api/sync/push",
            json={"client_id": "caddy1", "ops": [{"op_id": "c1", "type": "node.create", "ts": "2030-01-01T00:00:01Z", "payload": {"temp_id": -1, "name": "posted via caddy", "parent_id": None}}]},
            headers=SYNC_HDR | {"Origin": base},
        )
        assert r.status_code == 200 and r.json()["ok"] is True
        # a second database added from the command line appears at its own subpath
        assert srv.ctl("add", "--create", str(tmp / "home.db"), "home").returncode == 0
        assert c.get("/treenode_web/home/").status_code == 200
        assert 'href="home/"' in c.get("/treenode_web/").text
        # the admin API is not reachable through the proxy, even with the token
        token = (tmp / "cfg" / "treenode" / "web-token").read_text().strip()
        for path in ("/treenode_web/admin/mounts", "/treenode_web/admin"):
            assert c.get(path, headers={"Authorization": f"Bearer {token}"}).status_code == 404
        # ... while treenode-ctl on the loopback port reports the public URLs
        listing = srv.ctl("list").stdout
        assert "/treenode_web/work/" in listing and "/treenode_web/home/" in listing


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
        pg.click("a:has-text('work')")
        pg.wait_for_selector("#tree li:has-text('work item')")
        assert pg.url == base + "/treenode_web/work/"
        pg.fill("input[placeholder='New top-level node']", "added in browser")
        pg.click("form:has(input[placeholder='New top-level node']) button")
        pg.wait_for_selector("#tree li:has-text('added in browser')")
        pg.click("#tree a:has-text('added in browser')")
        pg.wait_for_selector("#panel input[aria-label=name]")
        assert pg.url.startswith(base + "/treenode_web/work/node/")
        pg.fill("#panel input[aria-label=name]", "renamed in browser")
        pg.click("#panel button:has-text('Rename')")
        pg.wait_for_selector("#panel input[aria-label=name][value='renamed in browser']")
        pg.reload()                                   # node URL works through the proxy
        pg.wait_for_selector("#panel input[aria-label=name][value='renamed in browser']")
        pg.click("[aria-label=Tree]")
        pg.wait_for_selector("#tree li:has-text('renamed in browser')")
        pg.click("[aria-label='All databases']")
        pg.wait_for_selector("td:has-text('2 node(s)')")
        # removing the mapping from the command line sends the open page back
        pg.goto(base + "/treenode_web/work/")
        pg.wait_for_selector("#tree li")
        assert srv.ctl("rm", "work").returncode == 0
        pg.wait_for_selector("text=Nothing is mounted at", timeout=10000)
        assert errors == []
        assert [u for u in failed if "/treenode_web/work/" not in u] == []
        browser.close()


def test_unavailable_mount_recovers_when_file_appears(tmp_path, monkeypatch):
    """E.g. the encrypted filesystem is unlocked only after the service started."""
    a = make_db(tmp_path / "a.db", "alpha")
    s1 = create_server(token=TOKEN, mounts_file=tmp_path / "m.json")
    s1.registry.add(a, "a")
    s1.registry.close_all()
    hidden = tmp_path / "hidden.db"
    a.rename(hidden)                                   # "locked"
    s2 = create_server(token=TOKEN, mounts_file=tmp_path / "m.json")
    s2.registry.restore()
    monkeypatch.setattr(s2.registry, "RETRY_SECONDS", 0.0)
    c = TestClient(s2)
    assert c.get("/a/").status_code == 503
    hidden.rename(a)                                   # "unlocked"
    assert c.get("/a/").status_code == 200 and any(n["name"] == "alpha" for n in c.get("/a/api/sync/full").json()["tables"]["node"])
    assert "error" not in c.get("/admin/mounts", headers=auth()).json()["mounts"][0]
    s2.registry.close_all()
