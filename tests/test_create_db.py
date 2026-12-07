"""create_db.py: creates a new treenode database in the live data folder."""

import importlib.util
import json
import os
import subprocess
import sys
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from threading import Thread

from treenode.core import ops
from treenode.core.store import Store
from treenode.db.schema import SCHEMA_VERSION

SCRIPT = Path(__file__).resolve().parent.parent / "create_db.py"


def load_module():
    spec = importlib.util.spec_from_file_location("create_db", SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def run(*args, env=None, cwd=None):
    merged = os.environ.copy()
    if env:
        merged.update(env)
    return subprocess.run(
        [sys.executable, str(SCRIPT), *map(str, args)],
        capture_output=True,
        text=True,
        env=merged,
        cwd=cwd,
        timeout=60,
    )


def test_default_data_dir():
    mod = load_module()
    assert mod.DEFAULT_DATA_DIR == Path("/encrypted/web_apps_data/treenode_tui")


def test_creates_valid_db_in_data_dir(tmp_path):
    data_dir = tmp_path / "live"
    data_dir.mkdir()
    r = run("projects", "--dir", data_dir, "--no-mount")
    assert r.returncode == 0, r.stderr

    db = data_dir / "projects.db"
    assert db.is_file()
    assert f"created {db}" in r.stdout
    assert "treenode-ctl add" in r.stdout

    store = Store.open(db)
    try:
        assert int(store.scalar("SELECT value FROM meta WHERE key = 'schema_version'")) == SCHEMA_VERSION
        ops.create_node(store, "hello")
        assert [store.index.get(i).name for i in store.index.roots()] == ["hello"]
    finally:
        store.close()


def test_env_data_dir_and_extension_handling(tmp_path):
    data_dir = tmp_path / "env_live"
    data_dir.mkdir()
    cfg = tmp_path / "empty_cfg"
    env = {"TREENODE_DATA_DIR": str(data_dir), "XDG_CONFIG_HOME": str(cfg)}

    r = run("notes.db", env=env)
    assert r.returncode == 0, r.stderr
    assert (data_dir / "notes.db").is_file()
    assert "not running" in r.stdout

    r2 = run("other.sqlite", "--no-mount", env=env)
    assert r2.returncode == 0, r2.stderr
    assert (data_dir / "other.sqlite").is_file()
    assert not (data_dir / "other.sqlite.db").exists()


def test_explicit_path_overrides_data_dir(tmp_path):
    data_dir = tmp_path / "live"
    other_dir = tmp_path / "other"
    data_dir.mkdir()
    other_dir.mkdir()

    r = run(str(other_dir / "custom"), "--dir", data_dir, "--no-mount")
    assert r.returncode == 0, r.stderr
    assert (other_dir / "custom.db").is_file()
    assert not (data_dir / "custom.db").exists()

    r2 = run("./rel", "--dir", data_dir, "--no-mount", cwd=other_dir)
    assert r2.returncode == 0, r2.stderr
    assert (other_dir / "rel.db").is_file()


def test_refuses_overwrite_missing_dir_and_bad_names(tmp_path):
    data_dir = tmp_path / "live"
    data_dir.mkdir()

    # Refuses existing .db
    existing = data_dir / "taken.db"
    s = Store.open(existing)
    ops.create_node(s, "keep me")
    s.close()
    r = run("taken", "--dir", data_dir, "--no-mount")
    assert r.returncode != 0 and "refusing to overwrite" in r.stderr
    s = Store.open(existing)
    try:
        assert [s.index.get(i).name for i in s.index.roots()] == ["keep me"]
    finally:
        s.close()

    # Refuses stray -wal
    (data_dir / "wal_only.db-wal").write_bytes(b"x")
    r = run("wal_only", "--dir", data_dir, "--no-mount")
    assert r.returncode != 0 and "refusing to overwrite" in r.stderr
    assert not (data_dir / "wal_only.db").exists()

    # Refuses missing folder and does not create it
    missing = tmp_path / "not_mounted"
    r = run("work", "--dir", missing, "--no-mount")
    assert r.returncode != 0 and "does not exist" in r.stderr
    assert not missing.exists()

    # Refuses bad db names and reserved/invalid mount names
    for bad in ("", ".", ".."):
        r = run(bad, "--dir", data_dir, "--no-mount")
        assert r.returncode != 0
    for bad_mount in ("admin", "static", "bad name", "-leading"):
        r = run("valid", "--dir", data_dir, f"--mount-name={bad_mount}", "--no-mount")
        assert r.returncode != 0 and "invalid mount name" in r.stderr
        assert not (data_dir / "valid.db").exists()


def test_mounts_via_running_web_server_and_handles_rejection(tmp_path):
    data_dir = tmp_path / "live"
    data_dir.mkdir()
    token_file = tmp_path / "web-token"
    token_file.write_text("secret-token\n")
    mounted: dict[str, dict] = {}

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format, *args):
            pass

        def do_POST(self):
            assert self.path == "/admin/mounts"
            assert self.headers.get("Authorization") == "Bearer secret-token"
            length = int(self.headers.get("Content-Length", "0"))
            body = json.loads(self.rfile.read(length))
            p = Path(body["path"])
            name = body.get("name") or p.stem
            if name in mounted:
                self.send_response(400)
                self.end_headers()
                self.wfile.write(json.dumps({"error": f"{name!r} is already mounted"}).encode())
                return
            assert body["create"] is True
            s = Store.open(p)
            s.close()
            entry = {
                "name": name,
                "path": str(p),
                "readonly": False,
                "url": f"/treenode_web/{name}/",
                "nodes": 0,
            }
            mounted[name] = entry
            self.send_response(200)
            self.end_headers()
            self.wfile.write(json.dumps(entry).encode())

    httpd = HTTPServer(("127.0.0.1", 0), Handler)
    port = httpd.server_address[1]
    thread = Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    try:
        url = f"http://127.0.0.1:{port}"
        r = run("work", "--dir", data_dir, "--url", url, "--token-file", token_file)
        assert r.returncode == 0, r.stderr
        assert (data_dir / "work.db").is_file()
        assert "mounted /treenode_web/work/" in r.stdout
        assert "work" in mounted

        r2 = run("other", "--dir", data_dir, "--mount-name", "work",
                 "--url", url, "--token-file", token_file)
        assert r2.returncode != 0
        assert "already mounted" in r2.stderr
        assert not (data_dir / "other.db").exists()
    finally:
        httpd.shutdown()
        httpd.server_close()
