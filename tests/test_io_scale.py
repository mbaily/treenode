"""Scale, depth, and performance stress tests for full-fidelity JSON export/import
(Python core, CLI, and Web HTTP endpoints)."""

from __future__ import annotations

import json
import time
from decimal import Decimal

from treenode.cli import main as cli_main
from treenode.core import ops
from treenode.core.check import check
from treenode.core.sheet import Sheet
from treenode.core.store import Store
from treenode.io import export_text, import_text
from treenode.web.app import create_app


def _build_large_db(n_nodes: int) -> Store:
    """Build a multi-level DB of `n_nodes` with custom types, fields, tags,
    bookmarks, saved searches, and voice readouts."""
    s = Store.memory(undo_depth=10)
    t_proj = ops.create_type(s, "Project", icon="P", color="cyan")
    t_task = ops.create_type(s, "Task", parent_id=t_proj, icon="T", color="green")
    f_score = ops.add_field_def(s, "type", t_proj, "score", "integer", rollup="sum")
    f_cost = ops.add_field_def(s, "type", t_task, "cost", "currency", rollup="sum")
    f_done = ops.add_field_def(s, "type", t_task, "done", "checkbox", allow_cancelled=True)
    ops.set_type_default_tags(s, t_proj, ["proj"])

    from treenode.core.fields import Money

    roots: list[int] = []
    nodes: list[int] = []
    with s.action("seed large") as tx:
        d_score = ops._get_def(tx, f_score)
        d_cost = ops._get_def(tx, f_cost)
        d_done = ops._get_def(tx, f_done)
        for i in range(n_nodes):
            if i % 50 == 0:
                parent = None
                tid = t_proj
            elif i % 10 == 0:
                parent = roots[-1]
                tid = t_proj
            else:
                parent = nodes[max(0, i - (i % 7) - 1)]
                tid = t_task
            nid = ops._create_node(
                tx,
                f"Item {i}" + (" #hot" if i % 25 == 0 else ""),
                parent,
                None,
                tid,
                f"Note for {i}" if i % 5 == 0 else "",
            )
            if parent is None:
                roots.append(nid)
            nodes.append(nid)
            if i % 3 == 0:
                ops._write_value(tx, nid, d_score, i % 100)
            if tid == t_task and i % 4 == 0:
                ops._write_value(tx, nid, d_cost, Money(Decimal(f"{i % 99}.50"), "USD"))
            if tid == t_task and i % 6 == 0:
                ops._write_value(tx, nid, d_done, "cancelled" if i % 18 == 0 else True)
            if i % 20 == 0:
                tx.insert("node_tag", {"node_id": nid, "tag": "batch", "source": "manual"})
    ops.set_bookmark(s, nodes[0], letter="a", name="First")
    ops.set_bookmark(s, nodes[-1], letter="z", name="Last")
    sid = ops.save_search(s, "Hot", "#hot")
    ops.set_search_pinned(s, sid, True)
    vid = ops.save_voice_readout(s, "Brief", "#hot", 15, skip_tags=True)
    ops.set_voice_readout_pinned(s, vid, True)
    return s


def test_python_json_deep_tree_3000():
    s = Store.memory()
    with s.action("deep") as tx:
        p = None
        for i in range(3000):
            p = ops._create_node(tx, f"depth_{i}", p, None, 1)

    t0 = time.perf_counter()
    payload = export_text(s, "json")
    t_exp = time.perf_counter() - t0

    dst = Store.memory()
    t1 = time.perf_counter()
    import_text(dst, "json", payload)
    t_imp = time.perf_counter() - t1

    assert len(dst.index.entries) == 3000
    deepest = max(dst.index.entries)
    assert len(dst.index.ancestors(deepest)) == 2999
    assert dst.index.get(deepest).name == "depth_2999"
    assert not check(dst)
    assert t_exp < 10.0, f"deep export slow: {t_exp:.2f}s"
    assert t_imp < 15.0, f"deep import slow: {t_imp:.2f}s"


def test_python_json_large_15000_nodes():
    n = 15_000
    s = _build_large_db(n)

    t0 = time.perf_counter()
    payload = export_text(s, "json")
    t_exp = time.perf_counter() - t0

    dst = Store.memory()
    t1 = time.perf_counter()
    import_text(dst, "json", payload)
    t_imp = time.perf_counter() - t1

    assert len(dst.index.entries) == n
    assert not check(dst)
    # Spot check structure, bookmarks, saved searches, voice readouts
    d1 = json.loads(payload)
    d2 = json.loads(export_text(dst, "json"))
    assert len(d2["types"]) == len(d1["types"])
    assert len(d2["bookmarks"]) == 2
    assert d2["saved_searches"] == d1["saved_searches"]
    assert d2["voice_readouts"] == d1["voice_readouts"]
    assert t_exp < 10.0, f"15k export slow: {t_exp:.2f}s"
    assert t_imp < 30.0, f"15k import slow: {t_imp:.2f}s"


def test_python_json_multi_mb_notes_and_large_spreadsheet():
    s = Store.memory()
    t = ops.create_type(s, "SheetDoc")
    f_sheet = ops.add_field_def(s, "type", t, "grid", "spreadsheet")

    # ~5 MB total notes with Unicode, quotes, newlines, and tags
    big_chunk = ("日本語 line with \"quotes\" & \\slashes\\ and #bigtag\n" * 2000)  # ~100KB
    for i in range(50):
        ops.create_node(s, f"BigNote {i}", notes=big_chunk + f"end_{i}")

    # 1,200-cell spreadsheet with formulas and column widths
    sh = Sheet.empty()
    sh = sh.set_cell(0, 0, "Row")
    sh = sh.set_cell(0, 1, "Val")
    sh = sh.set_cell(0, 2, "Running")
    for r in range(1, 400):
        sh = sh.set_cell(r, 0, f"r_{r}")
        sh = sh.set_cell(r, 1, str(r * 1.5))
        sh = sh.set_cell(r, 2, f"=SUM(B2:B{r + 1})")
    sh = sh.set_cell(400, 1, "=SUM(B2:B400)")
    sh = sh.set_col_width(0, 18)
    sh = sh.set_col_width(2, 22)
    sn = ops.create_node(s, "BigSheet", type_id=t)
    ops.set_field_value(s, sn, f_sheet, sh.dumps())

    t0 = time.perf_counter()
    payload = export_text(s, "json")
    assert len(payload.encode("utf-8")) > 5_000_000

    dst = Store.memory()
    import_text(dst, "json", payload)
    elapsed = time.perf_counter() - t0

    assert not check(dst)
    assert len(dst.index.roots()) == 51
    # Verify multi-MB notes exact equality
    for src_id, dst_id in zip(s.index.roots()[:50], dst.index.roots()[:50]):
        assert dst.get("node", dst_id)["notes"] == s.get("node", src_id)["notes"]
    # Verify 1,200-cell spreadsheet exact equality & formula evaluation
    dst_sn = dst.index.roots()[-1]
    dst_f = [d for d in ops.node_fields(dst, dst_sn) if d.name == "grid"][0]
    dst_sh = ops.node_values(dst, dst_sn)[dst_f.id]
    assert dst_sh.dumps() == sh.dumps()
    assert dst_sh.evaluate()["B401"] == sh.evaluate()["B401"]
    assert elapsed < 15.0, f"multi-MB + big sheet round-trip slow: {elapsed:.2f}s"


def test_web_and_cli_json_scale_5000_nodes(tmp_path):
    from starlette.testclient import TestClient

    s = _build_large_db(5_000)
    expected = export_text(s, "json")

    # Web GET /api/export/json -> POST /api/import/json
    app = create_app(s)
    with TestClient(app, base_url="http://testserver") as client:
        r = client.get("/api/export/json")
        assert r.status_code == 200
        assert r.text == expected

    web_dst = Store.memory()
    with TestClient(create_app(web_dst), base_url="http://testserver") as dclient:
        r_imp = dclient.post(
            "/api/import/json",
            json={"text": expected, "parent_id": None},
            headers={"X-Requested-With": "treenode", "Accept": "application/json"},
        )
        assert r_imp.status_code == 200 and r_imp.json()["ok"] is True
    assert len(web_dst.index.entries) == 5_000
    assert not check(web_dst)

    # CLI on-disk SQLite round-trip
    src_db = tmp_path / "src5k.db"
    dst_db = tmp_path / "dst5k.db"
    out_json = tmp_path / "out5k.json"
    disk = Store.open(src_db)
    s.conn.backup(disk.conn)
    disk.close()
    assert cli_main(["export", str(src_db), str(out_json)]) == 0
    assert out_json.read_text(encoding="utf-8") == expected
    assert cli_main(["import", str(dst_db), str(out_json)]) == 0
    reopened = Store.open(dst_db)
    try:
        assert len(reopened.index.entries) == 5_000
        assert not check(reopened)
    finally:
        reopened.close()
