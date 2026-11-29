"""~/.config/treenode/web-toasts.json: one entry per web app toast, created
and kept up to date by treenode-web, choices kept; switched-off ids reach
every page as data-toasts-off."""

import html
import json
import re
from pathlib import Path

from starlette.testclient import TestClient

from treenode.core.store import Store
from treenode.web import cli
from treenode.web.server import create_server
from treenode.web.toasts import _strip_comments, list_toasts, sync_toasts_file, toast_ids, toast_kind


def load(f):
    """The file as the server reads it (its // headings skipped)."""
    return json.loads(_strip_comments(f.read_text()))


def test_registry_ids_are_well_formed():
    ids = toast_ids()
    assert len(ids) > 100
    for tid, example in ids.items():
        assert re.fullmatch(r"[a-z]+\.[a-z_]+", tid), tid
        assert example.strip(), tid


def test_file_is_created_with_every_toast_on(tmp_path):
    f = tmp_path / "sub" / "web-toasts.json"
    off, warns = sync_toasts_file(f)
    assert off == [] and warns == []
    data = load(f)
    assert set(data) == set(toast_ids())
    assert data["node.renamed"] == {"on": True, "example": "renamed"}
    text = f.read_text()
    # one toast per line, in sections under // headings: messages, then errors
    entries = [ln for ln in text.splitlines() if ln.startswith('  "')]
    assert len(entries) == len(data)
    heads = [ln.strip() for ln in text.splitlines() if ln.strip().startswith("// ----")]
    assert [h.split(":")[0] for h in heads] == ["// ---- Messages after an action ----", "// ---- Errors", "// ---- Errors"]
    order = [ln.split('"')[1] for ln in entries]
    kinds = [toast_kind(t) for t in order]
    assert kinds == sorted(kinds, key=["info", "error", "cant"].index)
    assert text.index('"op.failed"') > text.index("// ---- Errors: something failed")
    assert text.index('"selection.empty"') > text.index("// ---- Errors: can't do that")
    assert text.index('"node.renamed"') < text.index("// ---- Errors")


def test_every_red_toast_is_listed_as_an_error():
    """Toasts the frontend shows as errors (isError true) have kind error/cant."""
    src = Path(__file__).parent.parent / "frontend" / "src"
    red = set()
    for f in [*src.glob("components/*.svelte"), src / "lib" / "controller.svelte.ts"]:
        for m in re.finditer(r"showToast\('([a-z_.]+)',(.*?)\);", f.read_text(), re.S):
            if re.search(r",\s*true,?\s*$", m.group(2)):
                red.add(m.group(1))
    assert len(red) > 30
    assert {t for t in red if toast_kind(t) == "info"} == set()


def test_choices_kept_new_toasts_added_unknown_reported(tmp_path):
    f = tmp_path / "web-toasts.json"
    f.write_text(json.dumps({
        "node.renamed": {"on": False, "example": "old text"},
        "selection.cleared": False,          # a bare boolean works too
        "node.moved": {"on": "no"},          # bad: stays on, reported
        "gone.toast": {"on": False},         # no such toast: kept, reported
    }))
    off, warns = sync_toasts_file(f)
    assert off == ["node.renamed", "selection.cleared"]
    assert any("node.moved" in w for w in warns) and any("gone.toast" in w for w in warns)
    data = load(f)
    assert data["node.renamed"] == {"on": False, "example": "renamed"}  # example refreshed
    assert data["selection.cleared"]["on"] is False
    assert data["node.moved"]["on"] is True
    assert data["gone.toast"] == {"on": False}
    assert set(toast_ids()) <= set(data)
    # unchanged: not rewritten
    mtime = f.stat().st_mtime_ns
    assert sync_toasts_file(f)[0] == off
    assert f.stat().st_mtime_ns == mtime


def test_unreadable_file_is_left_alone(tmp_path):
    f = tmp_path / "web-toasts.json"
    f.write_text('{"node.renamed": {"on": false},')   # broken JSON
    off, warns = sync_toasts_file(f)
    assert off == [] and warns and "left as it is" in warns[0]
    assert f.read_text() == '{"node.renamed": {"on": false},'


def test_list_toasts_cli(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    f = tmp_path / "treenode" / "web-toasts.json"
    f.parent.mkdir()
    f.write_text(json.dumps({"selection.cleared": {"on": False}}))
    assert cli.main(["--list-toasts"]) == 0
    out = capsys.readouterr().out
    assert re.search(r"^off\s+selection\.cleared\s+selection cleared$", out, re.M)
    assert re.search(r"^\s+node\.renamed\s+renamed$", out, re.M)
    assert json.loads(f.read_text()) == {"selection.cleared": {"on": False}}  # read only
    assert "\noff " not in list_toasts(tmp_path / "missing.json")


def test_toasts_off_reaches_every_page(tmp_path):
    db = tmp_path / "notes.db"
    Store.open(db).close()
    srv = create_server(token="t", mounts_file=tmp_path / "m.json", toasts_off=["selection.cleared", "a\"b"])
    srv.registry.add(db, "notes")
    try:
        c = TestClient(srv)
        for path in ("/", "/notes/", "/local/abc/", "/nope/"):
            m = re.search(r'data-toasts-off="([^"]*)"', c.get(path).text)
            assert m and json.loads(html.unescape(m.group(1))) == ["selection.cleared", 'a"b'], path
    finally:
        srv.registry.close_all()
    create_server(token="t", mounts_file=tmp_path / "m.json")  # back to the default
