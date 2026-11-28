"""Headless debugging API: the web app's TreenodeClient + StorageProbe run in
Node (fake-indexeddb) against a real treenode-web, no browser needed.

Runs frontend/scripts/probe_checkbox.ts and checks what toggling a checkbox
writes to IndexedDB in each storage mode.
"""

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
from treenode.core.store import Store
from treenode.web.server import Registry, Server

FRONTEND = Path(__file__).resolve().parent.parent / "frontend"
NPX = shutil.which("npx")

pytestmark = pytest.mark.skipif(
    NPX is None or not (FRONTEND / "node_modules" / ".bin" / "vite-node").exists(),
    reason="needs Node and frontend/node_modules (npm ci)",
)


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture
def server(tmp_path):
    db = tmp_path / "w.db"
    s = Store.open(db)
    t = ops.create_type(s, "Todo")
    ops.add_field_def(s, "type", t, "Done", "checkbox", default_value="false")
    for i in range(30):
        ops.create_node(s, f"Task {i}", type_id=t)
    s.close()
    reg = Registry()
    reg.add(db, "w")
    port = _free_port()
    srv = uvicorn.Server(uvicorn.Config(Server(reg), host="127.0.0.1", port=port, log_level="warning"))
    th = threading.Thread(target=srv.run, daemon=True)
    th.start()
    for _ in range(100):
        if srv.started:
            break
        time.sleep(0.05)
    yield f"http://127.0.0.1:{port}", db
    srv.should_exit = True
    th.join(timeout=5)
    reg.close_all()


def _probe(url: str, mode: str, clicks: int = 3) -> dict:
    out = subprocess.run(
        [NPX, "vite-node", "scripts/probe_checkbox.ts", "--", "--url", url, "--mount", "w",
         "--mode", mode, "--clicks", str(clicks), "--node", "Task 5", "--json"],
        cwd=FRONTEND, capture_output=True, text=True, timeout=120, check=True,
    )
    return json.loads(out.stdout.strip().splitlines()[-1])


def _targets(summary: dict) -> dict:
    return {t["target"]: t for t in summary["targets"]}


def test_offline_mode_checkbox_writes(server):
    url, db = server
    s = _probe(url, "synced")
    t = _targets(s)
    # Per click: save the edit (+ queued op), then save what the server sent back.
    assert s["commits"] == 2 * 3
    assert t["rows:node"]["puts"] == 2 * 3          # local edit, then the server's modified_at
    assert t["rows:field_value"]["puts"] == 3
    assert t["rows:_outbox"]["puts"] == t["rows:_outbox"]["deletes"] == 3  # queued, then sent
    assert t["meta"]["puts"] == 3                    # sync position moved
    assert s["bytes"] < 3 * 1500
    # and the server really got the clicks: 3 toggles from unchecked -> checked
    st = Store.open(db)
    try:
        node = next(i for i in st.index.walk() if st.index.get(i).name == "Task 5")
        assert any(v is True for v in ops.node_values(st, node).values())
    finally:
        st.close()


def test_online_mode_writes_no_database_data(server):
    url, _ = server
    s = _probe(url, "online")
    assert s["puts"] == 0 and s["deletes"] == 0
