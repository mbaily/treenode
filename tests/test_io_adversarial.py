"""Security & adversarial property tests for JSON/JSONL import & export
across Python core, JSONL, and Web HTTP `/api/import/json`."""

from __future__ import annotations

import json

import pytest
from conftest import dump
from treenode.core import ops
from treenode.core.check import check
from treenode.core.store import Store
from treenode.errors import TreenodeError, ValidationError
from treenode.io import export_text, import_text
from treenode.web.app import create_app

PROTO_NAMES = [
    "__proto__",
    "constructor",
    "prototype",
    "toString",
    "valueOf",
    "hasOwnProperty",
    "__defineGetter__",
]


def _web_import(store: Store, text: str):
    from starlette.testclient import TestClient

    app = create_app(store)
    with TestClient(app, base_url="http://testserver", raise_server_exceptions=False) as client:
        return client.post(
            "/api/import/json",
            json={"text": text, "parent_id": None},
            headers={"X-Requested-With": "treenode", "Accept": "application/json"},
        )


@pytest.mark.parametrize("bad_const", ["NaN", "Infinity", "-Infinity"])
@pytest.mark.parametrize("fmt", ["json", "jsonl"])
def test_rejects_nonstandard_json_constants(bad_const: str, fmt: str):
    payloads = [
        f'{{"format": "treenode", "version": 1, "nodes": [{{"name": "x", "fields": [{{"name": "f", "kind": "float", "value": {bad_const}}}]}}]}}',
        f'{{"name": "x", "fields": {{"f": {bad_const}}}}}',
    ]
    for p in payloads:
        s = Store.memory()
        b0 = dump(s)
        with pytest.raises(ValidationError):
            import_text(s, fmt, p)
        assert dump(s) == b0
        if fmt == "json":
            r = _web_import(s, p)
            assert r.status_code == 400 and r.json()["ok"] is False


@pytest.mark.parametrize(
    "payload",
    [
        '{"format": "treenode", "version": 1, "nodes": [{"name": "\\ud800"}]}',
        '{"format": "treenode", "version": 1, "nodes": [{"name": "ok", "notes": "bad \\udfff note"}]}',
        '{"format": "treenode", "version": 1, "types": [{"name": "T\\ud800"}], "nodes": []}',
        '{"format": "treenode", "version": 1, "nodes": [{"name": "ok", "fields": [{"name": "f\\ud800", "kind": "string", "value": "v", "adhoc": true}]}]}',
        '{"format": "treenode", "version": 1, "nodes": [{"name": "ok", "fields": [{"name": "f", "kind": "string", "value": "v\\udc00", "adhoc": true}]}]}',
        '{"format": "treenode", "version": 1, "nodes": [{"name": "ok", "ref": 1}], "bookmarks": [{"node": 1, "name": "bm\\ud800"}]}',
        '{"format": "treenode", "version": 1, "nodes": [], "saved_searches": [{"name": "s\\ud800", "query": "a"}]}',
        '{"format": "treenode", "version": 1, "nodes": [], "voice_readouts": [{"name": "v\\ud800", "query": "a"}]}',
    ],
)
def test_lone_utf16_surrogates_rejected_cleanly_without_500(payload: str):
    s = Store.memory()
    b0 = dump(s)
    with pytest.raises(ValidationError, match="surrogate|UTF-8|invalid"):
        import_text(s, "json", payload)
    assert dump(s) == b0

    # Also verify JSONL and Web HTTP endpoint return 400 (never 500 UnicodeEncodeError)
    with pytest.raises(ValidationError):
        import_text(s, "jsonl", payload)
    assert dump(s) == b0

    r = _web_import(s, payload)
    assert r.status_code == 400 and r.json()["ok"] is False


def test_huge_integer_and_overflow_float_literals_rejected_cleanly():
    huge_int = "9" * 5000
    payloads = [
        f'{{"format": "treenode", "version": 1, "nodes": [{{"name": "x", "ref": {huge_int}}}]}}',
        f'{{"name": "x", "fields": {{"big": {huge_int}}}}}',
        '{"name": "x", "fields": {"ovf": 1e1000}}',
        '{"name": "x", "fields": {"ovf": -1e1000}}',
        '{"format": "treenode", "version": 1, "nodes": [{"name": "x", "fields": [{"name": "f", "kind": "float", "value": 1e1000}]}]}',
    ]
    for p in payloads:
        s = Store.memory()
        b0 = dump(s)
        with pytest.raises(ValidationError):
            import_text(s, "json", p)
        assert dump(s) == b0

        r = _web_import(s, p)
        assert r.status_code == 400 and r.json()["ok"] is False


def test_deeply_nested_malicious_json_dos_rejected_cleanly():
    # 50,000 nested arrays (exceeds MAX_DEPTH headroom)
    bomb_arr = "[" * 50_000 + "]" * 50_000
    # 25,000 nested node children
    bomb_nodes = '{"format":"treenode","version":1,"nodes":[' + '{"name":"a","children":[' * 25_000 + ']' * 25_000 + ']}'
    for p in (bomb_arr, bomb_nodes):
        s = Store.memory()
        b0 = dump(s)
        with pytest.raises(ValidationError):
            import_text(s, "json", p)
        assert dump(s) == b0

        r = _web_import(s, p)
        assert r.status_code == 400 and r.json()["ok"] is False


def test_prototype_pollution_and_special_js_names_roundtrip():
    s = Store.memory()
    tids = []
    for name in PROTO_NAMES:
        tid = ops.create_type(s, name)
        ops.add_field_def(s, "type", tid, name, "string")
        tids.append(tid)

    for idx, (name, tid) in enumerate(zip(PROTO_NAMES, tids)):
        nid = ops.create_node(s, name, notes=f"note for {name}", type_id=tid)
        d = [f for f in ops.node_fields(s, nid) if f.name == name][0]
        ops.set_field_value(s, nid, d.id, f"val_{name}")
        ah = ops.add_field_def(s, "node", nid, f"ah_{name}", "string")
        ops.set_field_value(s, nid, ah, name)
        ops.set_bookmark(s, nid, name=name)
        ops.save_search(s, name, f'name:"{name}"')
        ops.save_voice_readout(s, name, name, 10)

    payload = export_text(s, "json")
    dst = Store.memory()
    import_text(dst, "json", payload)
    assert not check(dst)
    assert [dst.index.get(i).name for i in dst.index.walk()] == PROTO_NAMES
    assert [x["name"] for x in json.loads(export_text(dst, "json"))["types"]] == PROTO_NAMES


def test_control_chars_and_tricky_unicode_roundtrip():
    s = Store.memory()
    tricky_names = [
        "nul\x00byte",
        "ctrl\x01\x07\x08\x1fend",
        "ls\u2028ps\u2029sep",
        "zwsp\u200bzwj👨‍👩‍👧‍👦rlo\u202eabc",
        "combining e\u0301 \ufeff bom",
        "cr\rinside",
    ]
    tricky_notes = [
        "a\x00b\r\nc\u2028d\u2029e",
        "\x01\x02\x03\t\b\f\"'\\",
        "👨‍👩‍👧‍👦\u202eمرحبا",
    ]
    for i, nm in enumerate(tricky_names):
        ops.create_node(s, nm, notes=tricky_notes[i % len(tricky_notes)])

    payload = export_text(s, "json")
    dst = Store.memory()
    import_text(dst, "json", payload)
    assert not check(dst)
    for src_id, dst_id in zip(s.index.roots(), dst.index.roots()):
        assert dst.get("node", dst_id)["name"] == s.get("node", src_id)["name"]
        assert dst.get("node", dst_id)["notes"] == s.get("node", src_id)["notes"]


def test_cyclic_type_parents_and_invalid_regex_handled_cleanly():
    # Self-referencing and mutual parent cycles in types must not infinite-loop
    cyclic = json.dumps({
        "format": "treenode",
        "version": 1,
        "types": [
            {"name": "A", "parent": "B"},
            {"name": "B", "parent": "A"},
            {"name": "Self", "parent": "Self"},
        ],
        "nodes": [{"name": "n1", "type": "A"}, {"name": "n2", "type": "Self"}],
    })
    s = Store.memory()
    import_text(s, "json", cyclic)
    assert not check(s)

    # Invalid regex in field option raises clean ValidationError with zero mutations
    bad_regex = json.dumps({
        "format": "treenode",
        "version": 1,
        "types": [{"name": "T", "fields": [{"name": "f", "kind": "string", "regex": "[unclosed"}]}],
        "nodes": [],
    })
    s2 = Store.memory()
    b0 = dump(s2)
    with pytest.raises(TreenodeError):
        import_text(s2, "json", bad_regex)
    assert dump(s2) == b0
