"""Randomized storage + sync test of the web app's client (headless, no
browser): frontend/scripts/scenarios/fuzz.ts against a real server.

Each seed is a random walk of client commands, edits from another device,
app reloads (sometimes losing a pending write-behind save), offline periods,
network faults and aborted IndexedDB saves, checking that IndexedDB equals
memory, reloads lose nothing, and the client converges to the server.
Reproduce a failure with:
  cd frontend && npm run headless -- --url URL --mount w --seed N --steps 300 scripts/scenarios/fuzz.ts
"""

import shutil
import socket
import subprocess
import threading
import time
from pathlib import Path

import pytest
import uvicorn
from conftest import fuzz_seeds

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


@pytest.mark.parametrize("seed", fuzz_seeds([1, 6, 42, 70]))
def test_client_storage_and_sync_random_walk(tmp_path, seed):
    db = tmp_path / "w.db"
    Store.open(db).close()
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
    try:
        out = subprocess.run(
            [NPX, "vite-node", "scripts/headless.ts", "--", "--url", f"http://127.0.0.1:{port}",
             "--mount", "w", "--seed", str(seed), "--steps", "250", "scripts/scenarios/fuzz.ts"],
            cwd=FRONTEND, capture_output=True, text=True, timeout=300,
        )
        assert out.returncode == 0 and f"fuzz seed {seed}: 250 steps ok" in out.stdout, (
            out.stdout[-3000:] + out.stderr[-4000:])
    finally:
        srv.should_exit = True
        th.join(timeout=5)
        reg.close_all()
