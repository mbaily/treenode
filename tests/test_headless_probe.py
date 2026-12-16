"""Headless debugging API: the web app's TreenodeClient + StorageProbe run in
Node (fake-indexeddb) against a real treenode-web, no browser needed.

Runs frontend/scripts/probe_checkbox.ts and checks what toggling a checkbox
writes to IndexedDB in each storage mode.
"""

import json
import os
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
        n = ops.create_node(s, f"Task {i}", type_id=t)
        if i == 7:
            ops.set_notes(s, n, "A line of markdown notes for the probe test.\n" * 1200)  # ~55 KB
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


def _probe(url: str, mode: str, clicks: int = 3, node: str = "Task 5") -> dict:
    out = subprocess.run(
        [NPX, "vite-node", "scripts/probe_checkbox.ts", "--", "--url", url, "--mount", "w",
         "--mode", mode, "--clicks", str(clicks), "--node", node, "--json"],
        cwd=FRONTEND, capture_output=True, text=True, timeout=120, check=True,
    )
    return json.loads(out.stdout.strip().splitlines()[-1])


def _targets(summary: dict) -> dict:
    return {t["target"]: t for t in summary["targets"]}


def test_offline_mode_checkbox_writes(server):
    url, db = server
    s = _probe(url, "synced")
    t = _targets(s)
    # Write-behind saving: one commit per click covers the edit and the
    # server's reply; the queued op is sent before it is ever saved.
    assert s["commits"] == 3
    assert "rows:_outbox" not in t
    # The server stamps rows with the edit's own timestamp, so its echo matches
    # the local row: one node write per click, not two.
    assert t["rows:node"]["puts"] == 3
    assert t["rows:field_value"]["puts"] == 3
    assert t["rows:_state"]["puts"] == 3             # sync position moved: small record...
    assert "meta" not in t                           # ...not the whole meta record
    assert s["bytes"] < 3 * 700
    # and the server really got the clicks: 3 toggles from unchecked -> checked
    st = Store.open(db)
    try:
        node = next(i for i in st.index.walk() if st.index.get(i).name == "Task 5")
        assert any(v is True for v in ops.node_values(st, node).values())
    finally:
        st.close()


def test_checkbox_on_node_with_long_notes_does_not_rewrite_notes(server):
    url, _ = server
    s = _probe(url, "synced", node="Task 7")
    t = _targets(s)
    assert "rows:_notes" not in t                    # the ~55 KB notes stay put
    assert t["rows:node"]["bytes"] < 3 * 400
    assert s["bytes"] < 3 * 900


def test_online_mode_writes_no_database_data(server):
    url, _ = server
    s = _probe(url, "online")
    assert s["puts"] == 0 and s["deletes"] == 0


COMPARED = ("type", "type_default_tag", "node", "node_tag", "field_def", "field_value",
            "bookmark", "saved_search", "voice_readout", "planner_profile", "planner_context", "planner_state")


def _rows(rows: list[dict]) -> list[str]:
    """Rows as comparable JSON; 1.0 == 1 (SQLite REAL vs JS number)."""
    def norm(v):
        return int(v) if isinstance(v, float) and v.is_integer() else v
    return sorted(json.dumps({k: norm(v) for k, v in r.items()}, sort_keys=True) for r in rows)


def test_cached_fields_keep_the_original_target_and_instant(server):
    """Replay after a rename/name reuse, with the browser in a different time zone."""
    url, db = server
    code = """
        const src = find('Task 0'), target = find('Task 1'), other = find('Task 2');
        h.net.offline = true;
        const ref = await client.addFieldDef('node', src, 'Ref', 'node_link');
        await client.setFieldValue(src, ref, 'Task 1');
        await client.addFieldDef('node', src, 'Initial', 'node_link', {}, 'Task 1');
        await client.addAdhocFieldToMany([src, other], 'Batch', 'node_link', 'Task 1');
        const instant = '2026-03-07T09:15:00.123456';
        const when = await client.addFieldDef('node', src, 'When', 'datetime', {
            default_value: instant, min_value: instant
        });
        await client.updateFieldDef(when, 'When', 'datetime', {max_value: instant});
        await client.setFieldValue(src, when, instant);
        const cached = await h.reopen();
        const local = cached.tables.field_value.find(v => v.field_def_id === when).value_text;
        const response = await fetch(arg('url') + '/w/api/sync/push', {
            method: 'POST', headers: {'Content-Type': 'application/json', 'X-Requested-With': 'treenode'},
            body: JSON.stringify({client_id:'another', ops:[target, other].map((node_id, i) => ({
                type:'node.rename', op_id:String(i), ts:new Date().toISOString(),
                payload:{node_id, name:i ? 'Task 1' : 'Original'}
            }))})
        });
        if (!(await response.json()).results.every(r => r.status === 'applied')) throw Error('rename failed');
        h.net.offline = false;
        await settle();
        return {src, target, local};
    """
    out = subprocess.run(
        [NPX, "vite-node", "scripts/headless.ts", "--", "--url", url, "--mount", "w",
         "--json", "--eval", code],
        cwd=FRONTEND, capture_output=True, text=True, timeout=90, env={**os.environ, "TZ": "Asia/Kathmandu"},
    )
    assert out.returncode == 0, out.stderr[-2000:]
    result = json.loads(out.stdout.strip().splitlines()[-1])["result"]
    st = Store.open(db)
    try:
        values = ops.node_values(st, result["src"])
        by_name = {d.name: values[d.id] for d in ops.node_fields(st, result["src"])}
        for name in ("Ref", "Initial", "Batch"):
            assert by_name[name] == result["target"]
        assert result["local"] == "2026-03-07T03:30:00.123456Z"
        assert by_name["When"].isoformat() == "2026-03-07T03:30:00.123456+00:00"
        when = next(d for d in ops.node_fields(st, result["src"]) if d.name == "When")
        assert when.default_value == when.min_value == when.max_value == result["local"]
    finally:
        st.close()


def test_every_command_round_trips_to_the_server(server):
    """Most TreenodeClient commands, run against a real server in offline-cache
    mode: afterwards the browser's tables must equal the server's exactly (same
    sync messages, same row stamps, temp ids remapped)."""
    from treenode.core import sync as S

    url, db = server
    out = subprocess.run(
        [NPX, "vite-node", "scripts/headless.ts", "--", "--url", url, "--mount", "w", "--json",
         "scripts/scenarios/all_commands.ts"],
        cwd=FRONTEND, capture_output=True, text=True, timeout=180,
    )
    assert out.returncode == 0, out.stderr[-2000:]
    client_tables = json.loads(out.stdout.strip().splitlines()[-1])["result"]["tables"]
    st = Store.open(db)
    try:
        server_tables = S.get_full_snapshot(st)["tables"]
        names = {st.index.get(i).name for i in st.index.walk()}
    finally:
        st.close()
    assert {"Work", "Todos 2026-11-28", "Todos 2026-11-29", "Write the report", "Outline A",
            "Other renamed"} <= names
    for t in COMPARED:
        assert _rows(client_tables[t]) == _rows(server_tables[t]), t


@pytest.mark.parametrize("mode", ["online", "synced"])
def test_browser_datetime_conversion_across_zones(server, mode):
    """Changing the kind of populated fields must preserve local midnight and the local date."""
    url, db = server
    code = """
        const n = find('Task 0');
        if (arg('mode') === 'synced') h.net.offline = true;
        const raw = await client.addFieldDef('node', n, 'Raw', 'string', {}, '2026-03-07T00:00:00.123456');
        const when = await client.addFieldDef('node', n, 'Instant', 'datetime', {}, '2026-03-06T20:00:00Z');
        await client.updateFieldDef(client.resolveId('field_def', raw), 'Raw', 'datetime', {});
        await client.updateFieldDef(client.resolveId('field_def', when), 'Instant', 'date', {});
        if (h.net.offline) await h.reopen();
        h.net.offline = false;
        await settle();
        return n;
    """
    out = subprocess.run(
        [NPX, "vite-node", "scripts/headless.ts", "--", "--url", url, "--mount", "w",
         "--mode", mode, "--json", "--eval", code],
        cwd=FRONTEND, capture_output=True, text=True, timeout=90, env={**os.environ, "TZ": "Asia/Kathmandu"},
    )
    assert out.returncode == 0, out.stderr[-2000:]
    n = json.loads(out.stdout.strip().splitlines()[-1])["result"]
    st = Store.open(db)
    try:
        values = ops.node_values(st, n)
        fields = {d.name: values[d.id] for d in ops.node_fields(st, n)}
        assert fields["Raw"].isoformat() == "2026-03-06T18:15:00.123456+00:00"
        assert fields["Instant"].isoformat() == "2026-03-07"
    finally:
        st.close()


def test_cached_literal_cannot_turn_into_a_link(server):
    url, _ = server
    code = """
        const n = find('Task 0');
        const raw = await client.addFieldDef('node', n, 'Code', 'string');
        const did = client.resolveId('field_def', raw);
        h.net.offline = true;
        const response = await fetch(arg('url') + '/w/api/sync/push', {
            method: 'POST', headers: {'Content-Type': 'application/json', 'X-Requested-With': 'treenode'},
            body: JSON.stringify({client_id:'other', ops:[{op_id:'kind', type:'field_def.update',
                payload:{def_id:did, kind:'node_link'}}]})
        });
        if ((await response.json()).results[0].status !== 'applied') throw Error('kind change failed');
        await client.setFieldValue(n, did, 'Task 1');
        const cached = await h.reopen();
        h.net.offline = false;
        await settle();
        return {
            values: cached.tables.field_value.filter(v => v.field_def_id === did),
            conflicts: cached.engine.conflicts.map(c => c.opType)
        };
    """
    out = subprocess.run(
        [NPX, "vite-node", "scripts/headless.ts", "--", "--url", url, "--mount", "w", "--json", "--eval", code],
        cwd=FRONTEND, capture_output=True, text=True, timeout=90,
    )
    assert out.returncode == 0, out.stderr[-2000:]
    assert json.loads(out.stdout.strip().splitlines()[-1])["result"] == {
        "values": [], "conflicts": ["field_value.set"],
    }
