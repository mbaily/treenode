/**
 * Scale, depth, and performance stress tests for JS full-fidelity JSON
 * export/import (`exportTablesToJson` / `importJsonToTables`), including
 * deep trees (no stack overflow), 20,000-node DBs, multi-MB notes, large
 * spreadsheets, and Python-vs-JS scale parity.
 */

import { execFileSync } from 'child_process';
import { resolve } from 'path';
import { describe, expect, it } from 'vitest';
import { checkTables } from './domain/check';
import { Sheet } from './domain/sheet';
import { NodeIndex } from './index';
import { exportTablesToJson, importJsonToTables } from './json_io';
import { emptyTables, type DbTables } from './types';

const REPO_ROOT = resolve(__dirname, '../../..');

function buildDeepTables(depth: number): DbTables {
  const tables = emptyTables();
  const ts = '2026-05-01T00:00:00.000000Z';
  for (let i = 0; i < depth; i++) {
    tables.node.push({
      id: i + 1,
      parent_id: i === 0 ? null : i,
      position: 0,
      type_id: 1,
      name: `depth_${i}`,
      notes: '',
      expanded: i % 2,
      created_at: ts,
      modified_at: ts,
      deleted_at: null,
      deleted_batch: null,
      orig_parent_id: null,
      orig_position: null,
      branch_id: null,
    });
  }
  return tables;
}

function buildLargeTables(n: number): DbTables {
  const tables = emptyTables();
  const ts = '2026-05-01T00:00:00.000000Z';
  tables.type.push({
    id: 2,
    parent_id: 1,
    position: 0,
    name: 'Task',
    icon: 'T',
    color: 'cyan',
    builtin: 0,
    child_type_id: null,
  });
  tables.field_def.push(
    {
      id: 10,
      owner_kind: 'type',
      owner_id: 2,
      name: 'score',
      kind: 'integer',
      position: 0,
      required: 0,
      default_value: null,
      min_value: null,
      max_value: null,
      regex: null,
      enum_values: null,
      rollup: 'sum',
      overrides_def_id: null,
      allow_cancelled: 0,
    },
    {
      id: 11,
      owner_kind: 'type',
      owner_id: 2,
      name: 'cost',
      kind: 'currency',
      position: 1,
      required: 0,
      default_value: null,
      min_value: null,
      max_value: null,
      regex: null,
      enum_values: null,
      rollup: 'sum',
      overrides_def_id: null,
      allow_cancelled: 0,
    },
  );
  const childPos = new Map<number | null, number>();
  const roots: number[] = [];
  for (let i = 0; i < n; i++) {
    const id = i + 1;
    const parentId = i % 50 === 0 ? null : i % 10 === 0 ? roots[roots.length - 1] : Math.max(1, id - (i % 7) - 1);
    const pos = childPos.get(parentId) ?? 0;
    childPos.set(parentId, pos + 1);
    if (parentId === null) roots.push(id);
    const isTask = i % 2 === 0;
    tables.node.push({
      id,
      parent_id: parentId,
      position: pos,
      type_id: isTask ? 2 : 1,
      name: `Item ${i}${i % 25 === 0 ? ' #hot' : ''}`,
      notes: i % 5 === 0 ? `Note ${i}` : '',
      expanded: i % 4 === 0 ? 1 : 0,
      created_at: ts,
      modified_at: ts,
      deleted_at: null,
      deleted_batch: null,
      orig_parent_id: null,
      orig_position: null,
      branch_id: null,
    });
    if (isTask) {
      tables.field_value.push({
        node_id: id,
        field_def_id: 10,
        value_text: String(i % 100),
        value_num: i % 100,
        currency_code: null,
      });
      if (i % 4 === 0) {
        tables.field_value.push({
          node_id: id,
          field_def_id: 11,
          value_text: `${i % 99}.50`,
          value_num: (i % 99) + 0.5,
          currency_code: 'USD',
        });
      }
    }
    if (i % 20 === 0) {
      tables.node_tag.push({ node_id: id, tag: 'batch', source: 'manual' });
    }
    if (i % 25 === 0) {
      tables.node_tag.push({ node_id: id, tag: 'hot', source: 'parsed' });
    }
  }
  tables.bookmark.push(
    { id: 100, letter: 'a', name: 'First', node_id: 1, position: 0 },
    { id: 101, letter: 'z', name: 'Last', node_id: n, position: 1 },
  );
  tables.saved_search.push({ id: 200, name: 'Hot', query: '#hot', position: 0, pinned: 1 });
  tables.voice_readout.push({ id: 300, name: 'Brief', query: '#hot', max_words: 15, position: 0, skip_tags: 1, pinned: 1 });
  return tables;
}

describe('JS JSON full-fidelity scale, depth, and performance stress tests', () => {
  it('round-trips a 1,500-deep tree iteratively without stack overflow', () => {
    const depth = 1500;
    const src = buildDeepTables(depth);
    const t0 = performance.now();
    const json1 = exportTablesToJson(src);
    const { tables: dst } = importJsonToTables(json1);
    const json2 = exportTablesToJson(dst);
    const elapsedMs = performance.now() - t0;

    expect(dst.node).toHaveLength(depth);
    const idx = new NodeIndex(dst.node);
    const deepest = dst.node[dst.node.length - 1];
    expect(idx.ancestors(deepest.id)).toHaveLength(depth - 1);
    expect(deepest.name).toBe(`depth_${depth - 1}`);
    expect(checkTables(dst, idx)).toEqual([]);
    expect(json2.length).toBeGreaterThan(0);
    expect(elapsedMs).toBeLessThan(10_000);
  });

  it('round-trips a 20,000-node rich database in linear time', () => {
    const n = 20_000;
    const src = buildLargeTables(n);
    const t0 = performance.now();
    const json1 = exportTablesToJson(src);
    const tExp = performance.now() - t0;

    const t1 = performance.now();
    const { tables: dst } = importJsonToTables(json1);
    const tImp = performance.now() - t1;

    expect(dst.node).toHaveLength(n);
    expect(dst.bookmark).toHaveLength(2);
    expect(dst.saved_search).toHaveLength(1);
    expect(dst.voice_readout).toHaveLength(1);
    expect(dst.field_value.length).toBe(src.field_value.length);
    const idx = new NodeIndex(dst.node);
    expect(checkTables(dst, idx)).toEqual([]);
    expect(tExp).toBeLessThan(10_000);
    expect(tImp).toBeLessThan(15_000);
  });

  it('round-trips multi-MB notes and a 1,200-cell formula spreadsheet', () => {
    const tables = emptyTables();
    const ts = '2026-05-01T00:00:00.000000Z';
    tables.type.push({
      id: 2,
      parent_id: 1,
      position: 0,
      name: 'SheetDoc',
      icon: null,
      color: null,
      builtin: 0,
      child_type_id: null,
    });
    tables.field_def.push({
      id: 10,
      owner_kind: 'type',
      owner_id: 2,
      name: 'grid',
      kind: 'spreadsheet',
      position: 0,
      required: 0,
      default_value: null,
      min_value: null,
      max_value: null,
      regex: null,
      enum_values: null,
      rollup: null,
      overrides_def_id: null,
      allow_cancelled: 0,
    });

    const bigChunk = '日本語 line with "quotes" & \\slashes\\ and #bigtag\n'.repeat(2000);
    for (let i = 0; i < 50; i++) {
      tables.node.push({
        id: i + 1,
        parent_id: null,
        position: i,
        type_id: 1,
        name: `BigNote ${i}`,
        notes: `${bigChunk}end_${i}`,
        expanded: 0,
        created_at: ts,
        modified_at: ts,
        deleted_at: null,
        deleted_batch: null,
        orig_parent_id: null,
        orig_position: null,
        branch_id: null,
      });
    }

    let sh = Sheet.empty();
    sh = sh.setCell(0, 0, 'Row').setCell(0, 1, 'Val').setCell(0, 2, 'Running');
    for (let r = 1; r < 400; r++) {
      sh = sh.setCell(r, 0, `r_${r}`).setCell(r, 1, String(r * 1.5)).setCell(r, 2, `=SUM(B2:B${r + 1})`);
    }
    sh = sh.setCell(400, 1, '=SUM(B2:B400)').setColWidth(0, 18).setColWidth(2, 22);
    const shDumped = sh.dumps();
    tables.node.push({
      id: 51,
      parent_id: null,
      position: 50,
      type_id: 2,
      name: 'BigSheet',
      notes: '',
      expanded: 0,
      created_at: ts,
      modified_at: ts,
      deleted_at: null,
      deleted_batch: null,
      orig_parent_id: null,
      orig_position: null,
      branch_id: null,
    });
    tables.field_value.push({
      node_id: 51,
      field_def_id: 10,
      value_text: shDumped,
      value_num: null,
      currency_code: null,
    });

    const t0 = performance.now();
    const json1 = exportTablesToJson(tables);
    expect(Buffer.byteLength(json1, 'utf-8')).toBeGreaterThan(5_000_000);
    const { tables: dst } = importJsonToTables(json1);
    const elapsedMs = performance.now() - t0;

    expect(dst.node).toHaveLength(51);
    for (let i = 0; i < 50; i++) {
      expect(dst.node[i].notes).toBe(tables.node[i].notes);
    }
    expect(dst.field_value[0].value_text).toBe(shDumped);
    expect(checkTables(dst)).toEqual([]);
    expect(elapsedMs).toBeLessThan(10_000);
  });

  it('matches Python byte-for-byte on a 5,000-node rich DB', { timeout: 60_000 }, () => {
    const py = `
import json, sys
sys.path.insert(0, "tests")
from test_io_scale import _build_large_db
from treenode.core import sync
from treenode.io import export_text
s = _build_large_db(5000)
print(json.dumps({"tables": sync.get_full_snapshot(s)["tables"], "py_json": export_text(s, "json")}))
`;
    const raw = execFileSync('uv', ['run', 'python', '-c', py], {
      cwd: REPO_ROOT,
      encoding: 'utf-8',
      maxBuffer: 1 << 30,
    });
    const { tables, py_json } = JSON.parse(raw) as { tables: DbTables; py_json: string };
    const jsJson = exportTablesToJson(tables);
    expect(jsJson).toBe(py_json);

    const { tables: imported } = importJsonToTables(py_json);
    expect(imported.node).toHaveLength(5000);
    expect(checkTables(imported)).toEqual([]);
  });
});
