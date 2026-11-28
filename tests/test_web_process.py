"""Three processes on one file at once: the real TUI (in a pty), the real
treenode-web server, and HTTP requests from a 'browser'."""

import os
import pty
import select
import socket
import sqlite3
import subprocess
import sys
import time

import httpx
import pytest

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="needs a pty")
SYNC_HDR = {"X-Requested-With": "treenode"}


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class Tui:
    def __init__(self, db, env):
        self.master, slave = pty.openpty()
        self.proc = subprocess.Popen([sys.executable, "-m", "treenode.cli", str(db)], stdin=slave,
                                     stdout=slave, stderr=slave, env=env, close_fds=True)
        os.close(slave)
        self.out = bytearray()
        self.pump(2.5)

    def pump(self, seconds):
        end = time.time() + seconds
        while time.time() < end:
            if select.select([self.master], [], [], 0.05)[0]:
                try:
                    self.out.extend(os.read(self.master, 65536))
                except OSError:
                    return

    def keys(self, *ks, wait=0.4):
        for k in ks:
            os.write(self.master, k.encode())
            self.pump(wait)

    def quit(self):
        self.keys("ZZ")
        deadline = time.time() + 15
        while self.proc.poll() is None and time.time() < deadline:
            self.pump(0.2)
        if self.proc.poll() is None:
            self.proc.kill()
        os.close(self.master)
        return self.proc.wait()


def test_tui_web_and_browser_together(tmp_path):
    db = tmp_path / "together.db"
    env = os.environ | {"TERM": "xterm-256color", "XDG_CONFIG_HOME": str(tmp_path / "cfg")}
    tui = Tui(db, env)                          # creates the file
    tui.keys("o", "Hello from TUI\r")

    port = free_port()
    web = subprocess.Popen([sys.executable, "-m", "treenode.web.cli", str(db), "--port", str(port)],
                           env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    base = f"http://127.0.0.1:{port}"
    try:
        for _ in range(100):
            try:
                httpx.get(base + "/", timeout=1)
                break
            except httpx.TransportError:
                time.sleep(0.1)
        with httpx.Client(base_url=base, timeout=10) as browser:
            # the server mounted the file under its name
            assert 'href="together/"' in browser.get("/").text
            browser.base_url = base + "/together"
            def _live_names() -> list[str]:
                snap = browser.get("/api/sync/full").json()
                return [n["name"] for n in snap["tables"]["node"] if n["deleted_at"] is None]
            assert "Hello from TUI" in _live_names()   # TUI's edit visible
            r = browser.post(
                "/api/sync/push",
                json={"client_id": "browser1", "ops": [{"op_id": "p1", "type": "node.create", "ts": "2030-01-01T00:00:01Z", "payload": {"temp_id": -1, "name": "Hello from web", "parent_id": None}}]},
                headers=SYNC_HDR,
            )
            assert r.status_code == 200 and r.json()["ok"] is True, r.text

            tui.pump(1.8)                        # TUI polls once a second
            tui.keys("G", "dd")                  # last row is now the web's node
            tui.keys("o", "TUI again\r")
            assert "TUI again" in _live_names()
            assert "Hello from web" not in _live_names()   # deleted by the TUI

            # each side undoes only its own work
            r = browser.post(
                "/api/sync/push",
                json={"client_id": "browser1", "ops": [{"op_id": "p2", "type": "undo", "ts": "2030-01-01T00:00:02Z", "payload": {}}]},
                headers=SYNC_HDR,
            )
            assert r.status_code == 200
            tui.keys("u")                        # TUI undoes "TUI again"
            names_after = _live_names()
            assert "TUI again" not in names_after and "Hello from TUI" in names_after
    finally:
        web.terminate()
        web.wait(timeout=10)
    assert tui.quit() == 0

    c = sqlite3.connect(db)
    live = [r[0] for r in c.execute("SELECT name FROM node WHERE deleted_at IS NULL ORDER BY id")]
    assert live == ["Hello from TUI"]
    sessions = {r[0] for r in c.execute("SELECT DISTINCT session FROM undo_group")}
    assert "tui" in sessions and any(s.startswith("web:") for s in sessions)
    from treenode.core.check import check
    from treenode.core.store import Store
    s = Store.open(db)
    assert [i for i in check(s) if i.kind != "missing_required"] == []
    s.close()
