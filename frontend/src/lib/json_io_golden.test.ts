/**
 * Backward-compatibility golden fixture tests for the browser/PWA JSON engine
 * (`importJsonToTables` / `exportTablesToJson`).
 *
 * Uses the exact same frozen v1 fixtures in `tests/fixtures/json_golden/` as
 * Python's `tests/test_io_golden.py` so both engines remain mutually compatible
 * with historical user backups.
 */

import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import { describe, expect, it } from 'vitest';
import { exportTablesToJson, importJsonToTables } from './json_io';

const HERE = path.dirname(fileURLToPath(import.meta.url));
const GOLDEN_DIR = path.resolve(HERE, '../../../tests/fixtures/json_golden');

function readGolden(name: string): string {
  return fs.readFileSync(path.join(GOLDEN_DIR, name), 'utf8');
}

/**
 * Normalize auto-allocated `ref` / `node_link` / bookmark `node` IDs to
 * sequential pre-order 1..N so exports from engines with different starting IDs
 * (Python starts at 1, JS `importJsonToTables` starts at 2) compare cleanly.
 */
function normalizeRefs(rawJson: string): unknown {
  const doc = JSON.parse(rawJson);
  const idMap = new Map<number, number>();
  let next = 1;
  const assign = (nodes: any[]) => {
    for (const n of nodes) {
      idMap.set(n.ref, next++);
      assign(n.children ?? []);
    }
  };
  assign(doc.nodes ?? []);

  const rewrite = (nodes: any[]) => {
    for (const n of nodes) {
      n.ref = idMap.get(n.ref) ?? n.ref;
      for (const f of n.fields ?? []) {
        if (f.kind === 'node_link' && f.value !== '') {
          const oldId = Number(f.value);
          if (idMap.has(oldId)) f.value = String(idMap.get(oldId));
        }
      }
      rewrite(n.children ?? []);
    }
  };
  rewrite(doc.nodes ?? []);

  for (const bm of doc.bookmarks ?? []) {
    if (idMap.has(bm.node)) bm.node = idMap.get(bm.node);
  }
  return doc;
}

describe('JS JSON v1 golden fixtures (backward compatibility)', () => {
  it('imports v1_full.json and re-exports full + subtree identically to frozen v1 goldens', () => {
    const rawFull = readGolden('v1_full.json');
    const rawSub = readGolden('v1_subtree.json');

    const { tables } = importJsonToTables(rawFull);
    const reFull = exportTablesToJson(tables);
    expect(normalizeRefs(reFull)).toEqual(normalizeRefs(rawFull));

    const alphaRoot = tables.node.find((n) => n.name === 'Alpha Project #alpha');
    expect(alphaRoot).toBeDefined();
    const reSub = exportTablesToJson(tables, [alphaRoot!.id]);
    expect(normalizeRefs(reSub)).toEqual(normalizeRefs(rawSub));

    // Verify key entities in imported IndexedDB tables
    expect(tables.bookmark).toHaveLength(3);
    expect(tables.saved_search).toHaveLength(2);
    expect(tables.saved_search[0].pinned).toBe(1);
    expect(tables.voice_readout).toHaveLength(2);
    expect(tables.voice_readout[0].skip_tags).toBe(1);
    expect(tables.voice_readout[0].pinned).toBe(1);
  });

  it('imports v1_subtree.json with only required type closure and no DB-global sections', () => {
    const rawSub = readGolden('v1_subtree.json');
    const { tables } = importJsonToTables(rawSub);

    const customTypes = tables.type.filter((t) => !t.builtin).map((t) => t.name);
    expect(customTypes).toEqual(['WorkItem', 'SprintTask']);
    expect(tables.saved_search).toHaveLength(0);
    expect(tables.voice_readout).toHaveLength(0);

    const alphaRoot = tables.node.find((n) => n.name === 'Alpha Project #alpha');
    expect(alphaRoot).toBeDefined();
    expect(normalizeRefs(exportTablesToJson(tables, [alphaRoot!.id]))).toEqual(normalizeRefs(rawSub));
  });

  it('imports older v1_legacy_minimal.json (omitting voice_readouts, overrides, pinned)', () => {
    const rawLegacy = readGolden('v1_legacy_minimal.json');
    const { tables } = importJsonToTables(rawLegacy);

    expect(tables.node).toHaveLength(2);
    const root = tables.node.find((n) => n.name === 'Old Backup Root #archive');
    expect(root).toBeDefined();
    expect(tables.bookmark).toHaveLength(1);
    expect(tables.bookmark[0].letter).toBe('b');
    expect(tables.bookmark[0].node_id).toBe(root!.id);
    expect(tables.saved_search).toHaveLength(1);
    expect(tables.saved_search[0].name).toBe('Legacy Items');
    expect(tables.saved_search[0].pinned).toBe(0);
    expect(tables.saved_search[0].view_mode).toBe('list');
    expect(tables.voice_readout).toHaveLength(0);

    // Re-exporting produces a clean valid v1 JSON envelope
    const re = JSON.parse(exportTablesToJson(tables));
    expect(re.format).toBe('treenode');
    expect(re.version).toBe(1);
    expect(re.nodes[0].name).toBe('Old Backup Root #archive');
    expect(re.nodes[0].children[0].name).toBe('Legacy Child');
  });
});
