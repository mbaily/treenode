/**
 * Security & adversarial property tests for JS full-fidelity JSON export/import
 * (`exportTablesToJson` / `importJsonToTables`), including prototype pollution,
 * Object.prototype key names, lone surrogates, deeply nested DoS payloads,
 * tricky Unicode/control chars, cyclic types, and Python-vs-JS parity.
 */

import { execFileSync } from 'child_process';
import { resolve } from 'path';
import { describe, expect, it } from 'vitest';
import { checkTables } from './domain/check';
import { exportTablesToJson, importJsonToTables } from './json_io';
import type { DbTables } from './types';

const REPO_ROOT = resolve(__dirname, '../../..');

const PROTO_NAMES = [
  '__proto__',
  'constructor',
  'prototype',
  'toString',
  'valueOf',
  'hasOwnProperty',
  '__defineGetter__',
];

describe('JS JSON full-fidelity security & adversarial tests', () => {
  it('never pollutes Object.prototype and round-trips prototype-key names cleanly', () => {
    const hostile = JSON.stringify({
      format: 'treenode',
      version: 1,
      __proto__: { polluted_root: true },
      types: PROTO_NAMES.map((name) => ({
        name,
        parent: 'Node',
        icon: null,
        color: null,
        child_type: null,
        default_tags: [],
        fields: [{ name, kind: 'string' }],
        overrides: [],
      })),
      nodes: PROTO_NAMES.map((name, idx) => ({
        ref: idx + 1,
        name,
        type: name,
        notes: `note for ${name}`,
        tags: [],
        expanded: false,
        created_at: '2026-05-01T00:00:00.000000Z',
        modified_at: '2026-05-01T00:00:00.000000Z',
        fields: [
          { name, kind: 'string', value: `val_${name}` },
          { name: `ah_${name}`, kind: 'string', value: name, adhoc: true },
        ],
        children: [],
      })),
      bookmarks: PROTO_NAMES.map((name, idx) => ({ letter: null, name, node: idx + 1 })),
      saved_searches: PROTO_NAMES.map((name) => ({ name, query: `name:"${name}"` })),
      voice_readouts: PROTO_NAMES.map((name) => ({ name, query: name, max_words: 10 })),
    });

    // Inject raw JSON "__proto__" keys directly into JSON text (JSON.stringify strips literal __proto__ properties)
    const rawHostile = hostile.replace(
      '"version":1,',
      '"version":1,"__proto__":{"polluted":true},',
    );

    const { tables } = importJsonToTables(rawHostile);
    expect(({} as Record<string, unknown>).polluted).toBeUndefined();
    expect(({} as Record<string, unknown>).polluted_root).toBeUndefined();
    expect(checkTables(tables)).toEqual([]);

    const re = exportTablesToJson(tables);
    const parsed = JSON.parse(re) as { types: { name: string }[]; nodes: { name: string }[] };
    expect(parsed.types.map((t) => t.name)).toEqual(PROTO_NAMES);
    expect(parsed.nodes.map((n) => n.name)).toEqual(PROTO_NAMES);
  });

  it('rejects lone UTF-16 surrogates, non-standard constants, and DoS nesting cleanly', () => {
    const badPayloads = [
      '{"format": "treenode", "version": 1, "nodes": [{"name": "x", "fields": [{"name": "f", "kind": "float", "value": NaN}]}]}',
      '{"format": "treenode", "version": 1, "nodes": [{"name": "x", "fields": [{"name": "f", "kind": "float", "value": Infinity}]}]}',
      '{"format": "treenode", "version": 1, "nodes": [{"name": "x", "fields": [{"name": "f", "kind": "float", "value": 1e1000}]}]}',
      '{"format": "treenode", "version": 1, "nodes": [{"name": "\\ud800"}]}',
      '{"format": "treenode", "version": 1, "nodes": [{"name": "ok", "notes": "bad \\udfff"}]}',
      '{"format": "treenode", "version": 1, "types": [{"name": "T\\ud800"}], "nodes": []}',
      '['.repeat(50_000) + ']'.repeat(50_000),
      '{"format":"treenode","version":1,"nodes":[' + '{"name":"a","children":['.repeat(25_000) + ']'.repeat(25_000) + ']}',
    ];

    for (const p of badPayloads) {
      let caught: unknown = null;
      try {
        importJsonToTables(p);
      } catch (e) {
        caught = e;
      }
      expect(caught).toBeInstanceOf(Error);
      // Must be a clean validation Error, never an uncaught RangeError/TypeError
      expect(caught).not.toBeInstanceOf(RangeError);
      expect(caught).not.toBeInstanceOf(TypeError);
    }
  });

  it('handles cyclic type parents, invalid regex, and non-integer refs cleanly', () => {
    const cyclic = JSON.stringify({
      format: 'treenode',
      version: 1,
      types: [
        { name: 'A', parent: 'B' },
        { name: 'B', parent: 'A' },
        { name: 'Self', parent: 'Self' },
      ],
      nodes: [
        { name: 'n1', type: 'A' },
        { name: 'n2', type: 'Self' },
      ],
    });
    const { tables } = importJsonToTables(cyclic);
    expect(checkTables(tables)).toEqual([]);

    const badRegex = JSON.stringify({
      format: 'treenode',
      version: 1,
      types: [{ name: 'T', fields: [{ name: 'f', kind: 'string', regex: '[unclosed' }] }],
      nodes: [],
    });
    expect(() => importJsonToTables(badRegex)).toThrow();

    const floatRef = JSON.stringify({
      format: 'treenode',
      version: 1,
      nodes: [{ name: 'n', ref: 1.5 }],
    });
    expect(() => importJsonToTables(floatRef)).toThrow(/ref/i);
  });

  it('matches Python byte-for-byte on prototype names, control chars, and tricky Unicode', () => {
    const py = `
import json
from treenode.core import ops, sync
from treenode.core.store import Store
from treenode.io import export_text

s = Store.memory()
for nm in ${JSON.stringify(PROTO_NAMES)}:
    tid = ops.create_type(s, nm)
    fid = ops.add_field_def(s, "type", tid, nm, "string")
    nid = ops.create_node(s, nm, notes="a\\x00b\\r\\nc\\u2028d\\u2029e\\u202e👨‍👩‍👧‍👦", type_id=tid)
    ops.set_field_value(s, nid, fid, "v_" + nm)
    ops.set_bookmark(s, nid, name=nm)
    ops.save_search(s, nm, nm)
    ops.save_voice_readout(s, nm, nm, 5)
ops.create_node(s, "nul\\x00ctrl\\x01\\x1fls\\u2028ps\\u2029zw\\u200be\\u0301", notes="\\x00\\b\\f\\t\\"\\\\")
print(json.dumps({"tables": sync.get_full_snapshot(s)["tables"], "py_json": export_text(s, "json")}))
`;
    const raw = execFileSync('uv', ['run', 'python', '-c', py], {
      cwd: REPO_ROOT,
      encoding: 'utf-8',
      maxBuffer: 1 << 24,
    });
    const { tables, py_json } = JSON.parse(raw) as { tables: DbTables; py_json: string };
    expect(exportTablesToJson(tables)).toBe(py_json);

    const { tables: imported } = importJsonToTables(py_json);
    expect(checkTables(imported)).toEqual([]);
    const reExport = exportTablesToJson(imported);
    expect(JSON.parse(reExport).types).toEqual(JSON.parse(py_json).types);
  });
});
