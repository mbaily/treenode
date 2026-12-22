import 'fake-indexeddb/auto';
import * as idb from './idb';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import {
  createLocalDb,
  deleteDbBundle,
  enableWriteStats,
  getWriteStats,
  resetWriteStats,
  setExpandedSync,
  getOfflineOptIns,
  getOrCreateClientId,
  applyDbWrite,
  getOutboxCount,
  listDbMetas,
  listOutboxCounts,
  loadDbBundle,
  planDbWrite,
  planIsEmpty,
  resetIdbConnectionForTests,
  saveDbBundle,
  savedStateOf,
  setMountCache,
  storageUsage,
} from './idb';
import { NetworkSim } from './headless';
import { NodeIndex } from './index';
import { exportTablesToJson, importJsonToTables } from './json_io';
import {
  applyServerChanges,
  lwwWins,
  mergeLwwMaps,
  monotonicUtcNow,
  newestSeen,
  normalizeTs,
  remapOutbox,
  remapTables,
  remapUrlPath,
  remapWikilinksText,
} from './lww';
import * as ops from './domain/ops';
import { TreenodeClient } from './client';
import { StorageProbe } from './storage_probe';
import { hasTempRows, SyncEngine } from './sync';
import { emptyTables, type DbTables, type NodeRow, type SyncOp } from './types';

function makeNode(overrides: Partial<NodeRow> & { id: number; name: string }): NodeRow {
  return {
    parent_id: null,
    position: 0,
    type_id: 1,
    notes: '',
    expanded: 0,
    created_at: '2026-01-01T00:00:00.000000Z',
    modified_at: '2026-01-01T00:00:00.000000Z',
    deleted_at: null,
    deleted_batch: null,
    orig_parent_id: null,
    orig_position: null,
    branch_id: null,
    ...overrides,
  };
}

beforeEach(async () => {
  // These tests check storage right after each call: save immediately.
  // (Write-behind saving has its own tests.)
  SyncEngine.defaultPersistDelayMs = 0;
  resetIdbConnectionForTests();
  // Clean database between tests
  await new Promise<void>((resolve) => {
    const req = indexedDB.deleteDatabase('treenode_pwa_v1');
    req.onsuccess = () => resolve();
    req.onerror = () => resolve();
    req.onblocked = () => resolve();
  });
});

describe('NodeIndex', () => {
  it('maintains tree order, paths, ancestors, topmost, and filters trashed/inactive nodes', () => {
    const nodes: NodeRow[] = [
      makeNode({ id: 1, name: 'Projects', position: 0 }),
      makeNode({ id: 2, name: 'Alpha', parent_id: 1, position: 1 }),
      makeNode({ id: 3, name: 'Beta', parent_id: 1, position: 0 }),
      makeNode({ id: 4, name: 'Trashed', deleted_at: '2026-01-02T00:00:00Z', position: -1 }),
      makeNode({ id: 5, name: 'Inactive', parent_id: 1, position: 2, branch_id: 7 }),
      makeNode({ id: 6, name: 'Inbox', position: 1 }),
    ];
    const idx = new NodeIndex(nodes);
    expect(idx.roots()).toEqual([1, 6]);
    expect(idx.children(1)).toEqual([3, 2]); // ordered by position
    expect(idx.path(2)).toBe('Projects/Alpha');
    expect(idx.isLive(2)).toBe(true);
    expect(idx.isLive(4)).toBe(false);
    expect(idx.isTrashed(4)).toBe(true);
    expect(idx.isLive(5)).toBe(false);
    expect(idx.isInInactiveBranch(5)).toBe(true);
    expect([...idx.walk()]).toEqual([1, 3, 2, 6]);
    expect(idx.topmost([2, 1, 6])).toEqual([1, 6]);
    expect(idx.search('alp')).toEqual([2]);
  });
});

describe('LWW & ID Remapping', () => {
  it('generates strictly monotonic 27-char UTC microsecond timestamps', () => {
    const seen = new Set<string>();
    let prev = '';
    for (let i = 0; i < 50; i++) {
      const ts = monotonicUtcNow();
      expect(ts).toMatch(/^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{6}Z$/);
      expect(ts > prev).toBe(true);
      seen.add(ts);
      prev = ts;
    }
    expect(seen.size).toBe(50);
  });

  it('normalizes timestamps and resolves LWW conflicts deterministically', () => {
    const jsTs = normalizeTs('2026-11-27T10:00:00.123Z');
    const pyTs = normalizeTs('2026-11-27T10:00:00.123456Z');
    expect(jsTs).toBe('2026-11-27T10:00:00.123000Z');
    expect(jsTs < pyTs).toBe(true);

    expect(lwwWins(undefined, jsTs, 'a')).toBe(true);
    expect(lwwWins([jsTs, 'a'], pyTs, 'a')).toBe(true);
    expect(lwwWins([pyTs, 'a'], jsTs, 'b')).toBe(false);
    // Tie break by writer
    expect(lwwWins([jsTs, 'client-a'], jsTs, 'client-b')).toBe(true);
    expect(lwwWins([jsTs, 'client-b'], jsTs, 'client-a')).toBe(false);
    // Python and SQLite compare Unicode code points, not UTF-16 units.
    expect(lwwWins([jsTs, '\uE000'], jsTs, '😀')).toBe(true);
    // Same writer same timestamp wins
    expect(lwwWins([jsTs, 'client-a'], jsTs, 'client-a')).toBe(true);

    const merged = mergeLwwMaps(
      { 'node:1:name': [pyTs, 'a'], 'node:1:notes': [jsTs, 'a'] },
      { 'node:1:name': [jsTs, 'b'], 'node:1:notes': [pyTs, 'b'] },
    );
    expect(merged['node:1:name']).toEqual([pyTs, 'a']);
    expect(merged['node:1:notes']).toEqual([pyTs, 'b']);
  });

  it('remaps temp IDs across tables, wikilinks, node_link fields, outbox, and URLs', () => {
    const tables: DbTables = {
      ...emptyTables(),
      node: [
        makeNode({ id: -1, name: 'Parent', notes: 'See [[#-2]] and [[#-2#Sec|Alias]]' }),
        makeNode({ id: -2, name: 'Child', parent_id: -1 }),
      ],
      field_def: [
        {
          id: -10,
          owner_kind: 'node',
          owner_id: -1,
          name: 'Link',
          kind: 'node_link',
          position: 0,
          required: 0,
          default_value: '-2',
          min_value: null,
          max_value: null,
          regex: null,
          enum_values: null,
          rollup: null,
          overrides_def_id: null,
          allow_cancelled: 0,
        },
      ],
      field_value: [
        { node_id: -1, field_def_id: -10, value_text: '-2', value_num: -2, currency_code: null },
      ],
      bookmark: [{ id: -20, letter: 'a', name: 'BM', node_id: -1, position: 0 }],
    };

    const idMap = {
      node: { '-1': 41, '-2': 42 },
      field_def: { '-10': 101 },
      bookmark: { '-20': 201 },
    };

    tables.field_def.push(
      { ...tables.field_def[0], id: 102, kind: 'string', default_value: '[[#-2]]' },
      { ...tables.field_def[0], id: 103, kind: 'text', default_value: '[[#-2]]' },
    );
    const remapped = remapTables(tables, idMap);
    expect(remapped.field_def.map((d) => d.default_value)).toEqual(['42', '[[#-2]]', '[[#42]]']);
    expect(remapped.node[0].id).toBe(41);
    expect(remapped.node[0].notes).toBe('See [[#42]] and [[#42#Sec|Alias]]');
    expect(remapped.node[1].id).toBe(42);
    expect(remapped.node[1].parent_id).toBe(41);
    expect(remapped.field_def[0].id).toBe(101);
    expect(remapped.field_def[0].owner_id).toBe(41);
    expect(remapped.field_value[0]).toMatchObject({
      node_id: 41,
      field_def_id: 101,
      value_text: '42',
      value_num: 42,
    });
    expect(remapped.bookmark[0]).toMatchObject({ id: 201, node_id: 41 });

    const ops: SyncOp[] = [
      {
        op_id: 'o1',
        type: 'field_value.set',
        ts: monotonicUtcNow(),
        payload: { node_id: -1, def_id: -10, value: '#-2' },
      },
      {
        op_id: 'o2',
        type: 'node.set_notes',
        ts: monotonicUtcNow(),
        payload: { node_id: -2, notes: 'Back to [[#-1]]' },
      },
    ];
    const defs = remapped.field_def;
    const defaults = remapOutbox([
      { ...ops[0], type: 'field_def.add', payload: { kind: 'node_link', default_value: '#-2' } },
      { ...ops[0], type: 'field_def.bulk_add', payload: { kind: 'text', default_value: '[[#-2]]' } },
      { ...ops[0], type: 'field_def.override', payload: { base_def_id: -10, default_value: '-2' } },
      { ...ops[0], type: 'field_def.update', payload: { def_id: 102, default_value: '[[#-2]]' } },
    ], idMap, defs);
    expect(defaults.map((op) => op.payload.default_value)).toEqual(['42', '[[#42]]', '42', '[[#-2]]']);
    const values = [[102, '[[#-2]]'], [103, '#-2'], [103, '[[#-2]]'], [101, -2], [101, '-2']];
    for (const [def_id, value] of values) {
      ops.push({ ...ops[0], payload: { node_id: -1, def_id, value } });
    }
    const remappedOps = remapOutbox(ops, idMap, defs);
    expect(remappedOps.slice(2).map((op) => op.payload.value)).toEqual(['[[#-2]]', '#-2', '[[#42]]', 42, 42]);
    expect(remappedOps[0].payload).toEqual({ node_id: 41, def_id: 101, value: '#42' });
    expect(remappedOps[1].payload).toEqual({ node_id: 42, notes: 'Back to [[#41]]' });

    expect(remapUrlPath('/work/node/-1/sheet/-10?hoist=-2', idMap)).toBe(
      '/work/node/41/sheet/101?hoist=42',
    );
    expect(remapWikilinksText('[[#-1]] [[#99]] [[#-2#h|a]]', idMap.node)).toBe(
      '[[#41]] [[#99]] [[#42#h|a]]',
    );
  });

  it('remaps saved searches and tree links while preserving the mount, filter and fragment', () => {
    const map = { node: { '-2': 7 }, saved_search: { '-3': 9 } };
    expect(remapUrlPath('/prefix/work/search?id=-3#hits', map)).toBe('/prefix/work/search?id=9#hits');
    expect(remapUrlPath('/prefix/work/search?view=tree&id=-3&q=-3', map))
      .toBe('/prefix/work/search?view=tree&id=9&q=-3');
    expect(remapUrlPath('/work/home?reveal=-2&filter=%23test&hoist=-2', map))
      .toBe('/work/home?reveal=7&filter=%23test&hoist=7');
    expect(remapUrlPath('/work/?node=-2', map)).toBe('/work/?node=7');
    expect(remapUrlPath('/work/search?q=/node/-2#?hoist=-2', map)).toBe('/work/search?q=/node/-2#?hoist=-2');
  });

  it('applies incremental server changes cleanly', () => {
    const base = emptyTables();
    const afterInsert = applyServerChanges(base, [
      { table: 'node', op: 'i', pk: { id: 1 }, row: makeNode({ id: 1, name: 'One' }) as unknown as Record<string, unknown> },
    ]);
    expect(afterInsert.node.length).toBe(1);
    const afterUpdate = applyServerChanges(afterInsert, [
      { table: 'node', op: 'u', pk: { id: 1 }, row: makeNode({ id: 1, name: 'One!' }) as unknown as Record<string, unknown> },
    ]);
    expect(afterUpdate.node[0].name).toBe('One!');
    const afterDelete = applyServerChanges(afterUpdate, [
      { table: 'node', op: 'd', pk: { id: 1 }, row: null },
    ]);
    expect(afterDelete.node.length).toBe(0);
  });
});

describe('WebKit-safe IndexedDB layer & Local JSON IO', () => {
  it('checks the live outbox before disabling or replacing a cache, even after confirmation', async () => {
    const dbKey = 'mount:work';
    const engine = new SyncEngine({ dbKey, mode: 'synced', apiBase: '/work' });
    const snapshot = { meta: engine.meta, tables: emptyTables(), lww: {}, idMap: {}, outbox: [] };
    expect(await setMountCache(dbKey, snapshot)).toEqual([]);
    const op = { op_id: 'a', type: 'node.rename', ts: 't', payload: {} };
    await saveDbBundle({ ...snapshot, outbox: [op] });
    expect(await setMountCache(dbKey, snapshot)).toEqual(['a']);
    const pending = await setMountCache(dbKey, null);
    expect(pending).toEqual(['a']);
    await saveDbBundle({ ...snapshot, outbox: [{ ...op, op_id: 'b' }] });
    expect(await setMountCache(dbKey, null, pending)).toEqual(['b']);
    expect((await getOfflineOptIns())[dbKey]).toBe(true);
    expect(await getOutboxCount(dbKey)).toBe(1);
    expect(await setMountCache(dbKey, null, ['b'])).toEqual([]);
    expect((await getOfflineOptIns())[dbKey]).toBeUndefined();
    expect(await loadDbBundle(dbKey)).toBeNull();
    engine.destroy();
  });

  it('persists client ID, local DBs, and exports/imports JSON', async () => {
    const [cid1, cid2] = await Promise.all([getOrCreateClientId(), getOrCreateClientId()]);
    expect(cid1).toBeTruthy();
    expect(cid2).toBe(cid1);

    const localMeta = await createLocalDb('Scratchpad');
    expect(localMeta.kind).toBe('local');
    const bundle = await loadDbBundle(localMeta.dbKey);
    expect(bundle).not.toBeNull();

    // Populate a node & export/import roundtrip
    bundle!.tables.node.push(makeNode({ id: 2, name: 'Idea', notes: 'Hello #note' }));
    bundle!.tables.bookmark.push({ id: 3, letter: 'i', name: 'Idea', node_id: 2, position: 0 });
    await saveDbBundle(bundle!);

    const reloaded = await loadDbBundle(localMeta.dbKey);
    expect(reloaded!.tables.node[0].name).toBe('Idea');

    const jsonStr = exportTablesToJson(reloaded!.tables);
    const parsed = JSON.parse(jsonStr);
    expect(parsed.format).toBe('treenode');
    expect(parsed.nodes[0].name).toBe('Idea');

    const imported = importJsonToTables(jsonStr);
    expect(imported.tables.node[0].name).toBe('Idea');
    expect(imported.tables.bookmark.length).toBe(1);

    expect((await listDbMetas()).length).toBe(1);
    await deleteDbBundle(localMeta.dbKey);
    expect((await listDbMetas()).length).toBe(0);
  });
});

describe('Per-row IndexedDB storage', () => {
  async function rowCount(dbKey: string): Promise<number> {
    return new Promise((resolve, reject) => {
      const req = indexedDB.open('treenode_pwa_v1');
      req.onsuccess = () => {
        const db = req.result;
        const r = db
          .transaction('rows', 'readonly')
          .objectStore('rows')
          .count(IDBKeyRange.bound([dbKey], [dbKey, []]));
        r.onsuccess = () => {
          db.close();
          resolve(r.result);
        };
        r.onerror = () => reject(r.error);
      };
      req.onerror = () => reject(req.error);
    });
  }

  it('plans only the changed rows, deletes removed ones, and nothing when unchanged', async () => {
    const meta = await createLocalDb('Rows');
    const bundle = (await loadDbBundle(meta.dbKey))!;
    for (let i = 2; i < 52; i++) bundle.tables.node.push(makeNode({ id: i, name: `n${i}`, position: i }));
    bundle.tables.node_tag.push({ node_id: 2, tag: 'daily', source: 'manual' });
    bundle.lww['node:2:name'] = ['2026-01-01T00:00:00.000000Z', 'c1'];
    await saveDbBundle(bundle);
    expect(await rowCount(meta.dbKey)).toBe(55); // built-in Node type + Default planner profile + 50 nodes + 1 tag + 1 lww entry + _state

    const loaded = (await loadDbBundle(meta.dbKey))!;
    expect(loaded.tables.node).toHaveLength(50);
    expect(loaded.tables.node_tag).toEqual([{ node_id: 2, tag: 'daily', source: 'manual' }]);
    expect(loaded.lww).toEqual(bundle.lww);
    const base = savedStateOf(loaded);

    // Unchanged -> empty plan
    expect(planIsEmpty(planDbWrite(loaded, base).plan)).toBe(true);

    // Rename one node, drop the tag, change one LWW entry -> 2 puts + 1 delete
    loaded.tables.node.find((n) => n.id === 7)!.name = 'renamed';
    loaded.tables.node_tag = [];
    loaded.lww['node:2:name'] = ['2026-02-01T00:00:00.000000Z', 'c2'];
    const { plan, next } = planDbWrite(loaded, base);
    expect(plan.replace).toBe(false);
    expect(plan.puts).toHaveLength(2);
    expect(plan.deletes).toEqual([[meta.dbKey, 'node_tag', 2, 'daily', 'manual']]);
    expect(plan.meta).toBeNull();
    expect(plan.dataChanged).toBe(true);
    await applyDbWrite(plan);

    const again = (await loadDbBundle(meta.dbKey))!;
    expect(again.tables.node.find((n) => n.id === 7)!.name).toBe('renamed');
    expect(again.tables.node_tag).toEqual([]);
    expect(again.lww['node:2:name']).toEqual(['2026-02-01T00:00:00.000000Z', 'c2']);
    expect(savedStateOf(again)).toEqual(next);

    // Deleting the database removes all its rows
    await deleteDbBundle(meta.dbKey);
    expect(await rowCount(meta.dbKey)).toBe(0);
  });

  it('a late acknowledgement cannot remove a new op at a reused outbox position', async () => {
    const { dbKey } = await createLocalDb('Queue');
    const bundle = (await loadDbBundle(dbKey))!;
    const op = { op_id: 'old', type: 'node.rename', ts: monotonicUtcNow(), payload: {} };
    bundle.outbox = [op];
    await saveDbBundle(bundle);
    const stale = savedStateOf(bundle);
    bundle.outbox = [];
    const ack = planDbWrite(bundle, stale);
    await applyDbWrite(ack.plan);
    bundle.outbox = [{ ...op, op_id: 'next' }];
    await applyDbWrite(planDbWrite(bundle, ack.next).plan);
    await applyDbWrite(ack.plan);
    expect((await loadDbBundle(dbKey))!.outbox).toEqual(bundle.outbox);
  });

  it('keeps databases apart and a full save replaces stale rows', async () => {
    const a = await createLocalDb('A');
    const b = await createLocalDb('B');
    const ba = (await loadDbBundle(a.dbKey))!;
    ba.tables.node.push(makeNode({ id: 2, name: 'a-only' }), makeNode({ id: 3, name: 'gone' }));
    await saveDbBundle(ba);
    const bb = (await loadDbBundle(b.dbKey))!;
    bb.tables.node.push(makeNode({ id: 2, name: 'b-only' }));
    await saveDbBundle(bb);

    ba.tables.node = ba.tables.node.filter((n) => n.id !== 3);
    await saveDbBundle(ba); // no baseline: replace
    expect((await loadDbBundle(a.dbKey))!.tables.node.map((n) => n.name)).toEqual(['a-only']);
    expect((await loadDbBundle(b.dbKey))!.tables.node.map((n) => n.name)).toEqual(['b-only']);
  });

  it('migrates v1 single-record databases into per-row records', async () => {
    const dbKey = 'local:legacy';
    const tables = emptyTables();
    tables.node.push(makeNode({ id: 2, name: 'Legacy' }), makeNode({ id: 3, name: 'Two', position: 1 }));
    tables.field_value.push({ node_id: 2, field_def_id: 5, value_text: 'x', value_num: null } as never);
    const meta = {
      dbKey, kind: 'local', localId: 'legacy', title: 'Legacy', fileUuid: 'u', seq: 0, readonly: false,
      defaultCurrency: 'AUD', lastSyncedAt: null, createdAt: '2026-01-01T00:00:00Z', nextTempId: 4,
    };
    await new Promise<void>((resolve, reject) => {
      const req = indexedDB.open('treenode_pwa_v1', 1);
      req.onupgradeneeded = () => {
        const db = req.result;
        for (const n of ['meta', 'data', 'outbox', 'lww', 'idmap']) db.createObjectStore(n, { keyPath: 'dbKey' });
        db.createObjectStore('prefs', { keyPath: 'key' });
      };
      req.onsuccess = () => {
        const db = req.result;
        const tx = db.transaction(['meta', 'data', 'outbox', 'lww', 'idmap'], 'readwrite');
        tx.objectStore('meta').put(meta);
        tx.objectStore('data').put({ dbKey, tables });
        tx.objectStore('outbox').put({ dbKey, ops: [{ op_id: 'o1', type: 'node.create', ts: 't1', payload: {} }] });
        tx.objectStore('lww').put({ dbKey, lww: { 'node:2:name': ['2026-01-01T00:00:00.000000Z', 'c1'] } });
        tx.objectStore('idmap').put({ dbKey, idMap: { node: { '-1': 2 } } });
        tx.oncomplete = () => {
          db.close();
          resolve();
        };
        tx.onerror = () => reject(tx.error);
      };
      req.onerror = () => reject(req.error);
    });

    resetIdbConnectionForTests();
    const loaded = (await loadDbBundle(dbKey))!;
    expect(loaded.meta.title).toBe('Legacy');
    expect(loaded.tables.node.map((n) => n.name)).toEqual(['Legacy', 'Two']);
    expect(loaded.tables.field_value).toEqual(tables.field_value);
    expect(loaded.lww).toEqual({ 'node:2:name': ['2026-01-01T00:00:00.000000Z', 'c1'] });
    expect(loaded.idMap).toEqual({ node: { '-1': 2 } });
    expect(loaded.outbox.map((o) => o.op_id)).toEqual(['o1']);
    const names = await new Promise<string[]>((resolve) => {
      const req = indexedDB.open('treenode_pwa_v1');
      req.onsuccess = () => {
        resolve([...req.result.objectStoreNames]);
        req.result.close();
      };
    });
    expect(names).not.toContain('data');
    expect(names).not.toContain('lww');
    expect(names).not.toContain('outbox');
    expect(names).not.toContain('idmap');
  });

  it('migrates v2 single-record outbox and id map into per-entry records, keeping queue order', async () => {
    const dbKey = 'mount:v2';
    const ops = ['a', 'b', 'c'].map((id) => ({ op_id: id, type: 'node.rename', ts: `t-${id}`, payload: { id } }));
    await new Promise<void>((resolve, reject) => {
      const req = indexedDB.open('treenode_pwa_v1', 2);
      req.onupgradeneeded = () => {
        const db = req.result;
        for (const n of ['meta', 'outbox', 'idmap']) db.createObjectStore(n, { keyPath: 'dbKey' });
        db.createObjectStore('prefs', { keyPath: 'key' });
        db.createObjectStore('rows');
      };
      req.onsuccess = () => {
        const db = req.result;
        const tx = db.transaction(['meta', 'rows', 'outbox', 'idmap'], 'readwrite');
        tx.objectStore('meta').put({
          dbKey, kind: 'synced', title: 'V2', fileUuid: 'u', seq: 3, readonly: false, defaultCurrency: 'AUD',
          lastSyncedAt: null, createdAt: '2026-01-01T00:00:00Z', nextTempId: -4,
        });
        tx.objectStore('rows').put(makeNode({ id: 1, name: 'Kept' }), [dbKey, 'node', 1]);
        tx.objectStore('outbox').put({ dbKey, ops });
        tx.objectStore('idmap').put({ dbKey, idMap: { node: { '-1': 10, '-2': 11 }, type: { '-3': 4 } } });
        tx.oncomplete = () => {
          db.close();
          resolve();
        };
        tx.onerror = () => reject(tx.error);
      };
      req.onerror = () => reject(req.error);
    });

    resetIdbConnectionForTests();
    const loaded = (await loadDbBundle(dbKey))!;
    expect(loaded.tables.node.map((n) => n.name)).toEqual(['Kept']);
    expect(loaded.outbox.map((o) => o.op_id)).toEqual(['a', 'b', 'c']);
    expect(loaded.idMap).toEqual({ node: { '-1': 10, '-2': 11 }, type: { '-3': 4 } });
    expect(await getOutboxCount(dbKey)).toBe(3);
    expect(await listOutboxCounts()).toEqual({ [dbKey]: 3 });
  });

  it('keeps node notes in their own records: node changes do not rewrite them', async () => {
    const meta = await createLocalDb('Notes');
    const bundle = (await loadDbBundle(meta.dbKey))!;
    const long = 'A line of notes.\n'.repeat(2000);
    bundle.tables.node.push(makeNode({ id: 2, name: 'With notes', notes: long }), makeNode({ id: 3, name: 'Plain' }));
    await saveDbBundle(bundle);
    const loaded = (await loadDbBundle(meta.dbKey))!;
    expect(loaded.tables.node.find((n) => n.id === 2)!.notes).toBe(long);
    expect(loaded.tables.node.find((n) => n.id === 3)!.notes).toBe('');
    const usage = await storageUsage(meta.dbKey);
    expect(usage.find((u) => u.table === '_notes')!.records).toBe(1);
    expect(usage.find((u) => u.table === 'node')!.bytes).toBeLessThan(1000);

    // rename + modified_at: only the small node row
    const base = savedStateOf(loaded);
    const n2 = loaded.tables.node.find((n) => n.id === 2)!;
    n2.name = 'Renamed';
    n2.modified_at = '2026-02-02T00:00:00.000000Z';
    let { plan, next } = planDbWrite(loaded, base);
    expect(plan.puts.map(([k]) => (k as unknown[])[1])).toEqual(['node']);
    expect(JSON.stringify(plan.puts[0][1]).length).toBeLessThan(1000);
    await applyDbWrite(plan);

    // notes edit: only the notes record; clearing notes deletes it
    n2.notes = long + 'more';
    ({ plan, next } = planDbWrite(loaded, next));
    expect(plan.puts.map(([k]) => (k as unknown[])[1])).toEqual(['_notes']);
    await applyDbWrite(plan);
    n2.notes = '';
    ({ plan } = planDbWrite(loaded, next));
    expect(plan.puts).toEqual([]);
    expect(plan.deletes).toEqual([[meta.dbKey, '_notes', 2]]);
    await applyDbWrite(plan);
    expect((await loadDbBundle(meta.dbKey))!.tables.node.find((n) => n.id === 2)!.notes).toBe('');
  });

  it('upgrading from v3 moves notes out of stored node rows', async () => {
    const dbKey = 'local:v3';
    await new Promise<void>((resolve, reject) => {
      const req = indexedDB.open('treenode_pwa_v1', 3);
      req.onupgradeneeded = () => {
        const db = req.result;
        db.createObjectStore('meta', { keyPath: 'dbKey' });
        db.createObjectStore('prefs', { keyPath: 'key' });
        db.createObjectStore('rows');
      };
      req.onsuccess = () => {
        const db = req.result;
        const tx = db.transaction(['meta', 'rows'], 'readwrite');
        tx.objectStore('meta').put({
          dbKey, kind: 'local', localId: 'v3', title: 'V3', fileUuid: 'u', seq: 0, readonly: false,
          defaultCurrency: 'AUD', lastSyncedAt: null, createdAt: '2026-01-01T00:00:00Z', nextTempId: 5,
        });
        tx.objectStore('rows').put(makeNode({ id: 2, name: 'N', notes: 'old notes' }), [dbKey, 'node', 2]);
        tx.objectStore('rows').put(makeNode({ id: 3, name: 'M' }), [dbKey, 'node', 3]);
        tx.oncomplete = () => {
          db.close();
          resolve();
        };
        tx.onerror = () => reject(tx.error);
      };
      req.onerror = () => reject(req.error);
    });
    resetIdbConnectionForTests();
    const loaded = (await loadDbBundle(dbKey))!;
    expect(loaded.tables.node.map((n) => [n.name, n.notes])).toEqual([['N', 'old notes'], ['M', '']]);
    const usage = await storageUsage(dbKey);
    expect(usage.find((u) => u.table === '_notes')!.records).toBe(1);
    // the stored node row no longer carries the notes
    const stored = await new Promise<{ notes: string }>((resolve) => {
      const req = indexedDB.open('treenode_pwa_v1');
      req.onsuccess = () => {
        const g = req.result.transaction('rows').objectStore('rows').get([dbKey, 'node', 2]);
        g.onsuccess = () => {
          req.result.close();
          resolve(g.result);
        };
      };
    });
    expect(stored.notes).toBe('');
  });

  it('a cross-tab reload cannot replace a local edit made while reading IndexedDB', async () => {
    const meta = await createLocalDb('Tabs');
    const engine = new SyncEngine({ dbKey: meta.dbKey, mode: 'local', apiBase: '/' });
    let channel!: BroadcastChannel;
    vi.stubGlobal('BroadcastChannel', class {
      constructor() { channel = this as unknown as BroadcastChannel; }
      postMessage() {}
      close() {}
    });
    try {
      await engine.init();
      const load = idb.loadDbBundle;
      vi.spyOn(idb, 'loadDbBundle').mockImplementationOnce(async (key) => {
        const stale = await load(key);
        engine.tables.node.push(makeNode({ id: 2, name: 'during reload' }));
        await engine.enqueueOp('node.create', {});
        return stale;
      });
      await channel.onmessage!(new MessageEvent('message', {
        data: { kind: 'idb-updated', dbKey: meta.dbKey },
      }));
      expect(engine.tables.node.map((n) => n.name)).toEqual(['during reload']);
      expect((await load(meta.dbKey))!.tables.node).toEqual(engine.tables.node);
    } finally {
      engine.destroy();
      vi.restoreAllMocks();
      vi.unstubAllGlobals();
    }
  });

  it('local engine: overlapping saves end with IndexedDB equal to memory', async () => {
    const meta = await createLocalDb('Engine');
    const engine = new SyncEngine({ dbKey: meta.dbKey, mode: 'local', apiBase: '/' });
    await engine.init();
    engine.tables.node.push(makeNode({ id: 2, name: 'v0' }));
    await engine.enqueueOp('node.create', {});

    // Change and change back while the first save is still queued.
    const row = engine.tables.node.find((n) => n.id === 2)!;
    row.name = 'v1';
    const p1 = engine.persist();
    row.name = 'v0';
    const p2 = engine.persist();
    await Promise.all([p1, p2]);
    expect((await loadDbBundle(meta.dbKey))!.tables.node.map((n) => n.name)).toEqual(['v0']);

    engine.tables.node = [];
    await engine.persist();
    expect((await loadDbBundle(meta.dbKey))!.tables.node).toEqual([]);
    engine.destroy();
  });
});

describe('Storage writes (phone flash wear)', () => {
  /** Count IndexedDB readwrite transactions and put() calls while fn runs. */
  async function countWrites(fn: () => Promise<void>): Promise<{ txs: number; puts: number; bytes?: number }> {
    const proto = IDBDatabase.prototype as unknown as { transaction: (...a: unknown[]) => IDBTransaction };
    const putProto = IDBObjectStore.prototype as unknown as { put: (...a: unknown[]) => IDBRequest };
    const origTx = proto.transaction;
    const origPut = putProto.put;
    const n = { txs: 0, puts: 0 };
    let bytes = 0;
    proto.transaction = function (this: IDBDatabase, ...a: unknown[]) {
      if (a[1] === 'readwrite') n.txs += 1;
      return origTx.apply(this, a);
    };
    putProto.put = function (this: IDBObjectStore, ...a: unknown[]) {
      n.puts += 1;
      bytes += JSON.stringify(a[0]).length;
      return origPut.apply(this, a);
    };
    try {
      await fn();
    } finally {
      proto.transaction = origTx;
      putProto.put = origPut;
    }
    lastBytes = bytes;
    return n;
  }

  /** Bytes (JSON length) put by the last countWrites call. */
  let lastBytes = 0;

  function serverWith(nodes: NodeRow[]) {
    const tables = emptyTables();
    tables.node.push(...nodes);
    const snap = {
      full: true as const, title: 'w.db', file_uuid: 'uuid-w', schema_version: 6, readonly: false,
      default_currency: 'AUD', seq: 7, min_seq: 1, tables, lww: {}, undo_history: [],
    };
    const fetchFn = vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input);
      const body = url.includes('/api/sync/full')
        ? snap
        : { full: false, title: 'w.db', file_uuid: 'uuid-w', readonly: false, seq: 7, changes: [], lww: {},
            undo_history: [] };
      return new Response(JSON.stringify(body), { status: 200, headers: { 'Content-Type': 'application/json' } });
    });
    return { snap, fetchFn };
  }

  const manyNodes = () => Array.from({ length: 200 }, (_, i) => makeNode({ id: i + 2, name: `n${i}`, position: i }));

  it('caches only affected owners and exact field IDs for bulk edits', async () => {
    const { fetchFn } = serverWith(manyNodes().slice(0, 3));
    const dbKey = 'mount:bulk';
    const client = new TreenodeClient({
      dbKey, mode: 'synced', apiBase: '/bulk', fetchFn, persistDelayMs: 0,
    });
    try {
      await client.engine.init();
      fetchFn.mockRejectedValue(new TypeError('offline'));
      const first = await client.addFieldDef('node', 2, 'Ref', 'text');
      const { tempIds } = await client.addAdhocFieldToMany([2, 3], 'Ref', 'text', null);
      await client.deleteAdhocFieldFromMany([3, 4, 2], 'Ref');
      const { outbox } = (await loadDbBundle(dbKey))!;
      expect(outbox[1].payload.ids).toEqual([3]);
      expect(outbox[2].payload).toEqual({ ids: [3, 2], def_ids: [tempIds['3'], first], name: 'Ref' });
    } finally {
      client.engine.destroy();
    }
  });

  it('keeps both offline creation sequences when two tabs edit the same cache before receiving broadcasts', async () => {
    const { fetchFn } = serverWith([]);
    const opts = { dbKey: 'mount:w', mode: 'synced' as const, apiBase: '/w', fetchFn };
    const seed = new SyncEngine(opts);
    await seed.init();
    seed.destroy();
    vi.stubGlobal('BroadcastChannel', undefined);
    const offline = { ...opts, fetchFn: async () => { throw new TypeError('offline'); } };
    const a = new TreenodeClient(offline);
    const b = new TreenodeClient(offline);
    try {
      await Promise.all([a.engine.init(), b.engine.init()]);
      const [first, second] = await Promise.all([a.createNode('A'), b.createNode('B')]);
      await Promise.all([a.renameNode(first, 'A2'), b.renameNode(second, 'B2')]);
      const cached = (await loadDbBundle(opts.dbKey))!;
      expect(cached.outbox).toHaveLength(4);
      expect(first).not.toBe(second);
      expect(cached.tables.node.map((n) => n.name).sort()).toEqual(['A2', 'B2']);
      for (const id of [first, second]) {
        expect(cached.outbox.filter((op) => (op.payload.temp_id ?? op.payload.node_id) === id)
          .map((op) => op.type)).toEqual(['node.create', 'node.rename']);
      }
    } finally {
      a.engine.destroy();
      b.engine.destroy();
      vi.unstubAllGlobals();
    }
  });

  it('notifies the current view when another tab assigns permanent IDs', async () => {
    const { snap } = serverWith([]);
    const engine = new SyncEngine({ dbKey: 'mount:remap', mode: 'synced', apiBase: '/remap',
      fetchFn: async () => { throw new TypeError('offline'); } });
    let channel!: BroadcastChannel;
    vi.stubGlobal('BroadcastChannel', class {
      constructor() { channel = this as unknown as BroadcastChannel; }
      postMessage() {}
      close() {}
    });
    try {
      engine.applyBootstrap(snap);
      await engine.init();
      const temp = await new TreenodeClient(engine).createNode('Draft');
      const events: unknown[] = [];
      engine.subscribe((ev) => events.push(ev.type === 'remapped' ? ev.idMap : ev.type));
      const fromOtherTab = (await loadDbBundle(engine.dbKey))!;
      fromOtherTab.idMap = { node: { [temp]: 41 } };
      fromOtherTab.tables = remapTables(fromOtherTab.tables, fromOtherTab.idMap);
      fromOtherTab.outbox = [];
      await saveDbBundle(fromOtherTab);
      const update = new MessageEvent('message', { data: { kind: 'idb-updated', dbKey: engine.dbKey } });
      await channel.onmessage!(update);
      await channel.onmessage!(update);
      expect(events).toEqual([fromOtherTab.idMap, 'updated', 'updated']);
      expect(engine.index.isLive(41)).toBe(true);
    } finally {
      engine.destroy();
      vi.unstubAllGlobals();
    }
  });

  it('a failed save retries its diff without replacing another tab’s queued edits', async () => {
    const { snap } = serverWith([]);
    const opts = { dbKey: 'mount:retry', mode: 'synced' as const, apiBase: '/retry',
      fetchFn: async () => { throw new TypeError('offline'); } };
    vi.stubGlobal('BroadcastChannel', undefined);
    const first = new TreenodeClient(opts);
    const second = new TreenodeClient(opts);
    try {
      first.engine.applyBootstrap(snap);
      await first.engine.init();
      await second.engine.init();
      await first.createNode('First tab');
      idb.idbFaults.abortNextWrites = 1;
      await second.createNode('Second tab');
      await second.engine.flush();
      const cached = (await loadDbBundle(opts.dbKey))!;
      expect(cached.outbox.map((op) => op.payload.name)).toEqual(['First tab', 'Second tab']);
      expect(cached.tables.node.map((n) => n.name).sort()).toEqual(['First tab', 'Second tab']);
    } finally {
      idb.idbFaults.abortNextWrites = 0;
      first.engine.destroy();
      second.engine.destroy();
      vi.unstubAllGlobals();
    }
  });

  it('keeps a new offline edit during the reload after another tab blocked an empty-queue save', async () => {
    const { snap } = serverWith([]);
    const opts = { dbKey: 'mount:guard', mode: 'synced' as const, apiBase: '/guard',
      fetchFn: async () => { throw new TypeError('offline'); } };
    vi.stubGlobal('BroadcastChannel', undefined);
    const first = new TreenodeClient(opts);
    const second = new TreenodeClient(opts);
    try {
      first.engine.applyBootstrap(snap);
      await first.engine.init();
      await second.engine.init();
      await first.createNode('First tab');

      let edit!: Promise<number>;
      const load = idb.loadDbBundle;
      vi.spyOn(idb, 'loadDbBundle').mockImplementationOnce(async (key) => {
        const snapshot = await load(key);
        edit = second.createNode('Second tab');
        return snapshot;
      });
      second.engine.meta.title = 'Updated title';
      await second.engine.schedulePersist();
      await edit;
      const cached = (await load(opts.dbKey))!;
      expect(cached.outbox.map((op) => op.payload.name)).toEqual(['First tab', 'Second tab']);
      expect(cached.tables.node.map((n) => n.name).sort()).toEqual(['First tab', 'Second tab']);
      expect(second.tables.node.some((n) => n.name === 'Second tab')).toBe(true);
    } finally {
      first.engine.destroy();
      second.engine.destroy();
      vi.restoreAllMocks();
      vi.unstubAllGlobals();
    }
  });

  it('keeps both first offline edits when two tabs open an uncached database with write-behind enabled', async () => {
    const { fetchFn } = serverWith([]);
    const opts = { dbKey: 'mount:first', mode: 'synced' as const, apiBase: '/first', fetchFn, persistDelayMs: 60000 };
    vi.stubGlobal('BroadcastChannel', undefined);
    const a = new TreenodeClient(opts);
    const b = new TreenodeClient(opts);
    try {
      await Promise.all([a.engine.init(), b.engine.init()]);
      fetchFn.mockRejectedValue(new TypeError('offline'));
      await a.createNode('A');
      await b.createNode('B');
      const cached = (await loadDbBundle(opts.dbKey))!;
      expect(cached.outbox.map((op) => op.payload.name)).toEqual(['A', 'B']);
      expect(cached.tables.node.map((n) => n.name).sort()).toEqual(['A', 'B']);
    } finally {
      a.engine.destroy();
      b.engine.destroy();
      vi.unstubAllGlobals();
    }
  });

  it('loads unpushed edits before accepting an edit on the server-rendered first frame', async () => {
    const { snap } = serverWith([]);
    const opts = { dbKey: 'mount:startup', mode: 'synced' as const, apiBase: '/startup',
      fetchFn: async () => { throw new TypeError('offline'); } };
    const previous = new TreenodeClient(opts);
    previous.engine.applyBootstrap(structuredClone(snap));
    await previous.engine.init();
    await previous.createNode('Before reload');
    const original = previous.engine.outbox[0].op_id;
    previous.engine.destroy();

    const next = new TreenodeClient(opts);
    next.engine.applyBootstrap(structuredClone(snap));
    await next.createNode('During startup');
    await next.engine.init();
    await next.engine.whenIdle();
    await next.engine.flush();
    const cached = (await loadDbBundle(opts.dbKey))!;
    expect(cached.outbox.map((op) => op.payload.name)).toEqual(['Before reload', 'During startup']);
    expect(cached.outbox[0].op_id).toBe(original);
    expect(next.engine.outbox).toEqual(cached.outbox);
    expect(cached.tables.node.map((n) => n.name).sort()).toEqual(['Before reload', 'During startup']);
    next.engine.destroy();
  });

  it('idle sync polls write nothing; the synced-at stamp is refreshed at most every few minutes', async () => {
    const { fetchFn } = serverWith(manyNodes());
    const engine = new SyncEngine({ dbKey: 'mount:w', mode: 'synced', apiBase: '/w', fetchFn });
    await engine.init();
    const idle = await countWrites(async () => {
      for (let i = 0; i < 5; i++) await engine.syncNow();
    });
    expect(fetchFn.mock.calls.length).toBeGreaterThan(5);
    expect(idle).toEqual({ txs: 0, puts: 0 });

    // Once the stored stamp is old enough, one small meta write (no rows).
    const realNow = Date.now;
    Date.now = () => realNow() + 6 * 60 * 1000;
    const spy = vi.spyOn(Date.prototype, 'toISOString').mockReturnValue(
      new Date(realNow() + 6 * 60 * 1000).toJSON(),
    );
    try {
      const later = await countWrites(() => engine.syncNow());
      expect(later).toEqual({ txs: 1, puts: 1 });
    } finally {
      Date.now = realNow;
      spy.mockRestore();
    }
    engine.destroy();
  });

  it('queueing edits offline writes one record each, keeps order, and sending deletes them', async () => {
    const { fetchFn } = serverWith(manyNodes());
    let online = true;
    const offlineFetch = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      if (!online) throw new TypeError('offline');
      const url = String(input);
      if (url.endsWith('/api/sync/push')) {
        const body = JSON.parse(String(init?.body)) as { ops: SyncOp[] };
        return new Response(
          JSON.stringify({ ok: true, seq: 7, id_map: {}, undo_history: [],
            results: body.ops.map((o) => ({ op_id: o.op_id, status: 'applied' })) }),
          { status: 200, headers: { 'Content-Type': 'application/json' } },
        );
      }
      return fetchFn(input);
    });
    const engine = new SyncEngine({ dbKey: 'mount:w', mode: 'synced', apiBase: '/w', fetchFn: offlineFetch });
    await engine.init();
    online = false;

    const perEdit: number[] = [];
    const bytesPerEdit: number[] = [];
    for (let i = 0; i < 20; i++) {
      const w = await countWrites(async () => {
        engine.tables.node[i].name = `edit ${i}`;
        await engine.enqueueOp('node.rename', { node_id: engine.tables.node[i].id, name: `edit ${i}` });
      });
      perEdit.push(w.puts);
      bytesPerEdit.push(lastBytes);
    }
    expect(engine.outbox).toHaveLength(20);
    // one changed row + one queued op, however long the queue is
    expect(new Set(perEdit)).toEqual(new Set([2]));
    expect(Math.max(...bytesPerEdit)).toBeLessThan(Math.min(...bytesPerEdit) * 1.2);
    const stored = (await loadDbBundle('mount:w'))!;
    expect(stored.outbox.map((o) => o.payload.name)).toEqual(engine.outbox.map((o) => o.payload.name));
    expect(await getOutboxCount('mount:w')).toBe(20);

    online = true;
    await engine.syncNow();
    expect(engine.outbox).toHaveLength(0);
    expect(await getOutboxCount('mount:w')).toBe(0);
    engine.destroy();
  });

  describe('write-behind saving', () => {
    const wait = (ms: number) => new Promise((r) => setTimeout(r, ms));

    it('one commit per synced edit: the queued op never reaches storage', async () => {
      const { fetchFn } = serverWith(manyNodes());
      const pushFetch = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
        if (String(input).endsWith('/api/sync/push')) {
          const body = JSON.parse(String(init?.body)) as { ops: SyncOp[] };
          return new Response(
            JSON.stringify({ ok: true, seq: 7, id_map: {}, undo_history: [],
              results: body.ops.map((o) => ({ op_id: o.op_id, status: 'applied' })) }),
            { status: 200, headers: { 'Content-Type': 'application/json' } },
          );
        }
        return fetchFn(input);
      });
      const engine = new SyncEngine({ dbKey: 'mount:w', mode: 'synced', apiBase: '/w', fetchFn: pushFetch, persistDelayMs: 40 });
      await engine.init();
      const probe = new StorageProbe().start();
      engine.tables.node[0].name = 'edited';
      await engine.enqueueOp('node.rename', { node_id: engine.tables.node[0].id, name: 'edited' });
      expect(engine.hasPendingSave).toBe(true);
      expect(probe.summary().commits).toBe(0); // nothing written yet
      await wait(80);
      probe.stop();
      const s = probe.summary();
      expect(s.commits).toBe(1);
      expect(s.targets.map((t) => t.target)).not.toContain('rows:_outbox');
      expect((await loadDbBundle('mount:w'))!.tables.node[0].name).toBe('edited');
      engine.destroy();
    });

    it('browser-only databases save each edit at once (no server copy)', async () => {
      const meta = await createLocalDb('Local');
      const engine = new SyncEngine({ dbKey: meta.dbKey, mode: 'local', apiBase: '/', persistDelayMs: 60_000 });
      await engine.init();
      const probe = new StorageProbe().start();
      engine.tables.node.push(makeNode({ id: 10, name: 'n' }));
      await engine.enqueueOp('node.create', {});
      expect(probe.stop().summary().commits).toBe(1);
      expect(engine.hasPendingSave).toBe(false);
      engine.destroy();
    });

    it('offline edits are saved at once; pending saves are flushed when the page is hidden', async () => {
      const { fetchFn } = serverWith(manyNodes());
      let online = true;
      const f = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
        if (!online) throw new TypeError('offline');
        if (String(input).endsWith('/api/sync/push')) {
          const body = JSON.parse(String(init?.body)) as { ops: SyncOp[] };
          return new Response(
            JSON.stringify({ ok: true, seq: 7, id_map: {}, undo_history: [],
              results: body.ops.map((o) => ({ op_id: o.op_id, status: 'applied' })) }),
            { status: 200, headers: { 'Content-Type': 'application/json' } },
          );
        }
        return fetchFn(input);
      });
      const engine = new SyncEngine({ dbKey: 'mount:w', mode: 'synced', apiBase: '/w', fetchFn: f, persistDelayMs: 60_000 });
      await engine.init();
      await engine.flush();

      // Offline: the queued edit is the only copy, so it is saved before enqueueOp returns.
      online = false;
      const probe = new StorageProbe().start();
      engine.tables.node[0].name = 'offline edit';
      await engine.enqueueOp('node.rename', { node_id: engine.tables.node[0].id, name: 'offline edit' });
      expect(probe.summary().commits).toBe(1);
      expect((await loadDbBundle('mount:w'))!.outbox).toHaveLength(1);

      // Online again: pushed, then the save is deferred...
      online = true;
      await engine.syncNow();
      expect(engine.hasPendingSave).toBe(true);
      // ...until the page is hidden (app switch, screen lock).
      Object.defineProperty(document, 'visibilityState', { value: 'hidden', configurable: true });
      document.dispatchEvent(new Event('visibilitychange'));
      await engine.flush();
      Object.defineProperty(document, 'visibilityState', { value: 'visible', configurable: true });
      expect(engine.hasPendingSave).toBe(false);
      expect((await loadDbBundle('mount:w'))!.outbox).toHaveLength(0);
      probe.stop();
      engine.destroy();
    });
  });

  it('reopening an offline-cached database writes only what changed on the server', async () => {
    const nodes = manyNodes();
    const first = serverWith(nodes);
    const e1 = new SyncEngine({ dbKey: 'mount:w', mode: 'synced', apiBase: '/w', fetchFn: first.fetchFn });
    await e1.init();
    e1.destroy();

    // Server changed one node since; the page bootstraps with the fresh snapshot.
    const changed = nodes.map((n) => (n.id === 5 ? { ...n, name: 'renamed on server' } : { ...n }));
    const second = serverWith(changed);
    const e2 = new SyncEngine({ dbKey: 'mount:w', mode: 'synced', apiBase: '/w', fetchFn: second.fetchFn });
    const reopen = await countWrites(async () => {
      e2.applyBootstrap(second.snap);
      await e2.init();
    });
    expect(reopen.txs).toBe(1);
    expect(reopen.puts).toBeLessThanOrEqual(2); // the changed node (+ meta stamp)
    expect((await loadDbBundle('mount:w'))!.tables.node.find((n) => n.id === 5)!.name).toBe('renamed on server');
    e2.destroy();
  });
});

describe('Local write counter (--write-stats)', () => {
  async function storedStats(): Promise<unknown> {
    return new Promise((resolve) => {
      const req = indexedDB.open('treenode_pwa_v1');
      req.onsuccess = () => {
        const db = req.result;
        const r = db.transaction('prefs', 'readonly').objectStore('prefs').get('write_stats');
        r.onsuccess = () => {
          db.close();
          resolve(r.result);
        };
      };
    });
  }

  it('stays off by default: nothing is counted or stored', async () => {
    enableWriteStats(false);
    await createLocalDb('Quiet');
    expect(await storedStats()).toBeUndefined();
  });

  it('counts IndexedDB and localStorage writes inside existing transactions, and resets', async () => {
    enableWriteStats(true);
    try {
      const meta = await createLocalDb('Counted');
      const s1 = await getWriteStats();
      expect(s1.bytes).toBeGreaterThan(300);
      expect(s1.writes).toBeGreaterThanOrEqual(1);

      const engine = new SyncEngine({ dbKey: meta.dbKey, mode: 'local', apiBase: '/' });
      await engine.init();
      engine.tables.node.push(makeNode({ id: 2, name: 'x'.repeat(1000) }));
      await engine.enqueueOp('node.create', {});
      const s2 = await getWriteStats();
      expect(s2.bytes - s1.bytes).toBeGreaterThan(1000);
      expect(s2.writes - s1.writes).toBeGreaterThanOrEqual(1);

      // localStorage write is counted at once (pending), stored with the next transaction
      setExpandedSync(meta.dbKey, [1, 2, 3]);
      const s3 = await getWriteStats();
      expect(s3.writes).toBe(s2.writes + 1);
      engine.tables.node[0].name = 'y';
      await engine.persist();
      const stored = (await storedStats()) as { value: { writes: number } };
      expect(stored.value.writes).toBeGreaterThanOrEqual(s3.writes + 1);

      await resetWriteStats();
      const s4 = await getWriteStats();
      expect(s4.bytes).toBe(0);
      expect(s4.writes).toBe(0);
      engine.destroy();
    } finally {
      enableWriteStats(false);
    }
  });
});

describe('Sync convergence (bugs found by the headless fuzz test)', () => {
  /** Scriptable mock server: full snapshot, delta pulls, pushes. */
  function mockServer() {
    const tables = emptyTables();
    tables.node.push(makeNode({ id: 1, name: 'Root' }));
    const srv = {
      seq: 5,
      urls: [] as string[],
      changes: [] as unknown[],
      onPush: (ops: SyncOp[]) => ({ results: ops.map((o) => ({ op_id: o.op_id, status: 'applied' })) as unknown[], stale_base: false }),
      fetch: vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
        const url = String(input);
        srv.urls.push(url.replace(/^.*\/api\/sync\//, '').replace(/\?.*$/, ''));
        const json = (b: unknown) => new Response(JSON.stringify(b), { status: 200, headers: { 'Content-Type': 'application/json' } });
        if (url.includes('/api/sync/full')) {
          return json({ full: true, title: 't', file_uuid: 'u', schema_version: 6, readonly: false, default_currency: 'AUD',
            seq: srv.seq, min_seq: 1, tables, lww: {}, undo_history: [] });
        }
        if (url.includes('/api/sync/pull')) {
          return json({ full: false, title: 't', file_uuid: 'u', readonly: false, seq: srv.seq, changes: srv.changes, lww: {}, undo_history: [] });
        }
        const body = JSON.parse(String(init?.body)) as { ops: SyncOp[] };
        const r = srv.onPush(body.ops);
        return json({ ok: true, seq: srv.seq, id_map: {}, undo_history: [], ...r });
      }),
    };
    return srv;
  }
  const otherDeviceInsert = (id: number, seq: number) => ({
    seq, table: 'node', op: 'i', pk: { id }, row: makeNode({ id, name: `other ${id}` }), client_id: 'other', ts: '2026-01-01T00:00:00.000000Z',
  });

  it('counts UTF-8 payload bytes and passes damaged bytes through the headless transport', async () => {
    const response = new Uint8Array([0x61, 0xff, 0x62]);
    const net = new NetworkSim(async () => new Response(response));
    const received = await net.fetch('/wire', { method: 'POST', body: 'é🐈' });
    expect(net.bytesSent).toBe(6);
    expect(net.bytesReceived).toBe(3);
    expect(new Uint8Array(await received.arrayBuffer())).toEqual(response);
  });

  it('rejects damaged or discontinuous deltas before advancing the cache', async () => {
    const srv = mockServer();
    const dbKey = 'mount:wire';
    const engine = new SyncEngine({ dbKey, mode: 'synced', apiBase: '/wire', fetchFn: srv.fetch });
    await engine.init();
    const a = otherDeviceInsert(2, 6);
    const b = otherDeviceInsert(3, 7);
    const delta = { full: false, file_uuid: 'u', readonly: false, seq: 7, lww: {}, changes: [a, b] };
    const bytes = new TextEncoder().encode(JSON.stringify(delta));
    bytes[JSON.stringify(delta).indexOf('other 2')] = 0xff;
    for (const reply of [
      { ...delta, changes: [b] },
      { ...delta, lww: { 'node:2:name': 'ab' } },
      { ...delta, changes: [a, { ...b, pk: { id: '3' }, row: { ...b.row, id: '3' } }] },
      { ...delta, full: true, schema_version: 17, tables: { ...emptyTables(), node: [a.row, a.row] } },
      { ...delta, full: true, schema_version: 17, tables: { ...emptyTables(), node: [{ name: 'no id' }] } },
      { ...delta, changes: [b, a] },
      { ...delta, changes: [a, a] },
      { ...delta, file_uuid: 'other' },
      { ...delta, changes: [a, { ...b, pk: { id: 4 } }] },
      { ...delta, changes: [a, { ...b, row: null }] },
      { ...delta, full: true, schema_version: 17, tables: { node: [] } },
      bytes,
    ]) {
      srv.fetch.mockResolvedValueOnce(new Response(reply instanceof Uint8Array ? reply : JSON.stringify(reply)));
      await engine.syncNow();
      expect(engine.status).toBe('error');
      expect(engine.meta.seq).toBe(5);
      expect(engine.tables.node.map((n) => n.id)).toEqual([1]);
      expect((await loadDbBundle(dbKey))!.meta.seq).toBe(5);
    }
    srv.fetch.mockResolvedValueOnce(new Response(JSON.stringify(delta)));
    await engine.syncNow();
    expect(engine.meta.seq).toBe(7);
    expect(engine.tables.node.map((n) => n.id)).toEqual([1, 2, 3]);
    engine.destroy();
  });

  it('requires a terminal acknowledgement for every operation before applying mappings', async () => {
    const srv = mockServer();
    const engine = new SyncEngine({ dbKey: 'mount:acks', mode: 'synced', apiBase: '/acks', fetchFn: srv.fetch });
    await engine.init();
    engine.outbox = ['a', 'b'].map((op_id) => ({ op_id, type: 'node.rename', ts: 't', payload: {} }));
    await engine.persist();
    const a = { op_id: 'a', status: 'applied' };
    for (const results of [[a], [a, a], [a, { ...a, op_id: 'c' }], [a, { op_id: 'b', status: 'pending' }]]) {
      srv.onPush = () => ({ results, id_map: { node: { '-1': 7 } }, stale_base: false });
      await engine.syncNow();
      expect(engine.status).toBe('error');
      expect(engine.outbox.map((op) => op.op_id)).toEqual(['a', 'b']);
      expect(engine.idMap).toEqual({});
      expect(await getOutboxCount(engine.dbKey)).toBe(2);
    }
    srv.onPush = () => ({ results: [{ ...a, op_id: 'b' }, a], id_map: { node: { '-1': 'bad' } }, stale_base: false });
    await engine.syncNow();
    expect(engine.status).toBe('error');
    expect(engine.outbox).toHaveLength(2);
    for (const id_map of [{}, { node: { '-1': 8 } }]) {
      const created = { node: { '-1': 7 } };
      srv.onPush = () => ({ results: [{ ...a, op_id: 'b' }, { ...a, created }], id_map, stale_base: false });
      await engine.syncNow();
      expect(engine.status).toBe('error');
      expect(engine.outbox).toHaveLength(2);
    }
    srv.onPush = () => ({ results: [{ ...a, op_id: 'b' }, a], stale_base: false });
    await engine.syncNow();
    expect(engine.outbox).toHaveLength(0);
    engine.destroy();
  });

  it('discards a late pull after a newer snapshot is applied', async () => {
    const srv = mockServer();
    const engine = new SyncEngine({ dbKey: 'mount:late', mode: 'online', apiBase: '/late', fetchFn: srv.fetch });
    await engine.init();
    srv.fetch.mockImplementationOnce(async () => {
      engine.applyBootstrap({ file_uuid: 'u', seq: 7, readonly: false, default_currency: 'AUD',
        tables: emptyTables(), lww: {} });
      return new Response(JSON.stringify({ full: false, file_uuid: 'u', readonly: false,
        seq: 6, changes: [otherDeviceInsert(2, 6)], lww: {} }));
    });
    await engine.syncNow();
    expect(engine.meta.seq).toBe(7);
    expect(engine.tables.node).toEqual([]);
    engine.destroy();
  });

  it('keeps an online-only tab open for retry when the mount is unavailable', async () => {
    const srv = mockServer();
    const engine = new SyncEngine({ dbKey: 'mount:down', mode: 'online', apiBase: '/down', fetchFn: srv.fetch });
    await engine.init();
    const events: string[] = [];
    engine.subscribe((ev) => events.push(ev.type));
    srv.fetch.mockResolvedValueOnce(new Response('', { status: 503 }));
    const op = await engine.enqueueOp('node.rename', { node_id: 1, name: 'New' });
    expect(events).not.toContain('unmounted');
    expect(engine.outbox).toEqual([op]);
    await engine.syncNow();
    expect(engine.outbox).toEqual([]);
    engine.destroy();
  });

  it('isolates online tabs and ignores permanent ID redirects from older servers', async () => {
    const srv = mockServer();
    const opts = { dbKey: 'mount:online', mode: 'online' as const, apiBase: '/online', fetchFn: srv.fetch };
    const first = new SyncEngine(opts);
    const second = new SyncEngine(opts);
    await Promise.all([first.init(), second.init()]);
    expect(first.allocId()).toBe(second.allocId());
    expect(first.getClientId()).not.toBe(second.getClientId());
    srv.onPush = (ops) => ({
      results: ops.map((op) => ({ op_id: op.op_id, status: 'applied' })),
      stale_base: false,
      id_map: { saved_search: { '1': 2 } },
    });
    await first.enqueueOp('saved_search.save', { temp_id: 1 });
    expect(first.idMap.saved_search?.['1']).toBeUndefined();
    expect(srv.urls.at(-1)).toBe('full');
    first.destroy();
    second.destroy();
  });

  it('preserves the original operation across read-only rejection and reload', async () => {
    const srv = mockServer();
    const dbKey = 'mount:waiting';
    let refused = true;
    const pushes: { file_uuid: string; ops: SyncOp[] }[] = [];
    const fetchFn = async (input: RequestInfo | URL, init?: RequestInit) => {
      if (init?.method === 'POST') {
        pushes.push(JSON.parse(String(init.body)));
        if (refused) return new Response(JSON.stringify({ error: 'database is open read-only' }), { status: 403 });
      }
      return srv.fetch(input, init);
    };
    const opts = { dbKey, mode: 'synced' as const, apiBase: '/waiting', fetchFn };
    const client = new TreenodeClient(opts);
    await client.engine.init();
    await client.renameNode(1, 'Waiting');
    expect((await loadDbBundle(dbKey))?.outbox).toEqual(pushes[0].ops);
    expect(client.readonly).toBe(true);
    expect(pushes[0].file_uuid).toBe('u');
    client.engine.destroy();
    refused = false;
    const reopened = new SyncEngine(opts);
    await reopened.init();
    await reopened.whenIdle();
    expect(pushes[1]).toEqual(pushes[0]);
    expect(reopened.tables.node[0].name).toBe('Waiting');
    expect(reopened.meta.readonly).toBe(false);
    expect(await getOutboxCount(dbKey)).toBe(0);
    reopened.destroy();
  });

  it('keeps a pending edit bound to the database visible before a racing pull', async () => {
    const srv = mockServer();
    const engine = new SyncEngine({ dbKey: 'mount:race', mode: 'synced', apiBase: '/race', fetchFn: srv.fetch });
    await engine.init();
    srv.fetch.mockImplementationOnce(async () => {
      engine.outbox = [{ op_id: 'edit', type: 'node.rename', ts: 't', payload: {} }];
      return new Response(JSON.stringify({ full: true, file_uuid: 'replacement', readonly: false,
        tables: emptyTables(), seq: 1, lww: {}, default_currency: 'USD' }));
    });
    await engine.syncNow();
    expect(engine.meta.fileUuid).toBe('u');
    expect(engine.meta.defaultCurrency).toBe('AUD');
    expect(engine.tables.node[0].name).toBe('Root');
    engine.destroy();
  });

  it('server changes pulled while edits are still queued are not lost', async () => {
    const srv = mockServer();
    const engine = new SyncEngine({ dbKey: 'mount:c1', mode: 'synced', apiBase: '/c', fetchFn: srv.fetch });
    await engine.init();
    // another device changed something; we push op1 and, while it is in flight, queue op2
    srv.changes = [otherDeviceInsert(99, 6)];
    srv.seq = 6;
    srv.onPush = (ops) => {
      if (ops.some((o) => o.op_id === 'op1')) engine.outbox = [...engine.outbox, { op_id: 'op2', type: 'node.rename', ts: 't', payload: {} }];
      return { results: ops.map((o) => ({ op_id: o.op_id, status: 'applied' })), stale_base: false };
    };
    engine.outbox = [{ op_id: 'op1', type: 'node.rename', ts: 't', payload: {} }];
    await engine.syncNow();
    expect(engine.outbox.map((o) => o.op_id)).toEqual(['op2']);
    expect(engine.tables.node.some((n) => n.id === 99)).toBe(false); // not applied over queued edits...
    expect(engine.meta.seq).toBe(5); // ...and the position did not skip past it
    await engine.syncNow(); // op2 pushed, outbox empty: now applied
    expect(engine.tables.node.some((n) => n.id === 99)).toBe(true);
    expect(engine.meta.seq).toBe(6);
    engine.destroy();
  });

  it('a rejected op or a stale base makes the next pull a full one', async () => {
    for (const reply of [
      { results: [{ op_id: 'x', status: 'error', error: 'node not found' }], stale_base: false },
      { results: [{ op_id: 'x', status: 'applied' }], stale_base: true },
    ]) {
      const srv = mockServer();
      const engine = new SyncEngine({ dbKey: 'mount:c2', mode: 'synced', apiBase: '/c', fetchFn: srv.fetch });
      await engine.init();
      srv.urls = [];
      srv.onPush = ([op]) => ({ ...reply, results: [{ ...reply.results[0], op_id: op.op_id }] });
      engine.tables.node[0].name = 'optimistic';
      await engine.enqueueOp('node.rename', { node_id: 1, name: 'optimistic' });
      expect(srv.urls).toEqual(['push', 'full']);
      expect(engine.tables.node[0].name).toBe('Root'); // converged to the server
      engine.destroy();
    }
  });

  it('local undo only for still-queued edits; local redo re-queues them', async () => {
    const srv = mockServer();
    let online = true;
    const f = vi.fn(async (i: RequestInfo | URL, init?: RequestInit) => {
      if (!online) throw new TypeError('offline');
      return srv.fetch(i, init);
    });
    const client = new TreenodeClient({ dbKey: 'mount:c3', mode: 'synced', apiBase: '/c', fetchFn: f });
    await client.engine.init();
    await client.renameNode(1, 'synced edit'); // pushed
    online = false;
    // offline: the server's undo is unreachable; the synced edit must not be reverted locally
    const r = await client.undo('offline');
    expect(r.ok).toBe(false);
    expect(r.message).toContain('already synced');
    expect(client.tables.node[0].name).toBe('synced edit');

    await client.renameNode(1, 'offline edit'); // queued
    expect(client.engine.outbox).toHaveLength(1);
    expect((await client.undo('offline')).ok).toBe(true);
    expect(client.tables.node[0].name).toBe('synced edit');
    expect(client.engine.outbox).toHaveLength(0);
    expect((await client.redo('offline')).ok).toBe(true);
    expect(client.tables.node[0].name).toBe('offline edit');
    expect(client.engine.outbox.map((o) => o.type)).toEqual(['node.rename']); // re-queued for the server
    client.engine.destroy();
  });

  it('blocks stale offline redo after server changes have been synced (fuzz seed 3007)', async () => {
    const srv = mockServer();
    let online = true;
    const f = vi.fn(async (i: RequestInfo | URL, init?: RequestInit) => {
      if (!online) throw new TypeError('offline');
      return srv.fetch(i, init);
    });
    const client = new TreenodeClient({ dbKey: 'mount:redo-stale', mode: 'synced', apiBase: '/c', fetchFn: f });
    await client.engine.init();

    // Offline: make edit, then undo it locally (marks entry.requeue = true with pre-sync snapshots)
    online = false;
    await client.renameNode(1, 'offline rename');
    expect((await client.undo('offline')).ok).toBe(true);
    expect(client.engine.outbox).toHaveLength(0);

    // Meanwhile another device inserts node 99 on the server; we reconnect and pull it
    srv.changes = [otherDeviceInsert(99, 6)];
    srv.seq = 6;
    online = true;
    await client.engine.syncNow();
    expect(client.tables.node.map((n) => n.id)).toContain(99);

    // Going offline again and pressing Redo must NOT overwrite tables with the stale pre-sync snapshot
    online = false;
    const res = await client.redo('offline');
    expect(res.ok).toBe(false);
    expect(res.message).toContain('synced since');
    expect(client.tables.node.map((n) => n.id)).toContain(99);
    expect(client.engine.outbox).toHaveLength(0);
    client.engine.destroy();
  });
});

describe('SyncEngine', () => {
  it('queues ops offline, persists to IDB, pushes & remaps IDs on reconnect', async () => {
    let online = true;
    const serverTables = emptyTables();
    serverTables.node.push(makeNode({ id: 1, name: 'ServerRoot' }));

    const mockFetch = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      if (!online) throw new TypeError('Failed to fetch');
      const url = String(input);
      if (url.endsWith('/api/sync/full')) {
        return new Response(
          JSON.stringify({
            full: true,
            title: 'work.db',
            file_uuid: 'uuid-work',
            schema_version: 6,
            readonly: false,
            default_currency: 'AUD',
            seq: 1,
            min_seq: 1,
            tables: serverTables,
            lww: {},
            undo_history: [],
          }),
          { status: 200, headers: { 'Content-Type': 'application/json' } },
        );
      }
      if (url.endsWith('/api/sync/push')) {
        const body = JSON.parse(String(init?.body)) as { ops: SyncOp[] };
        const created = makeNode({ id: 99, name: String(body.ops[0].payload.name) });
        serverTables.node.push(created);
        return new Response(
          JSON.stringify({
            ok: true,
            seq: 2,
            id_map: { node: { [String(body.ops[0].payload.temp_id)]: 99 } },
            results: [{ op_id: body.ops[0].op_id, status: 'applied', id: 99 }],
            undo_history: [],
          }),
          { status: 200, headers: { 'Content-Type': 'application/json' } },
        );
      }
      if (url.includes('/api/sync/pull')) {
        return new Response(
          JSON.stringify({
            full: false,
            title: 'work.db',
            file_uuid: 'uuid-work',
            readonly: false,
            seq: 2,
            changes: [
              {
                seq: 2,
                table: 'node',
                op: 'i',
                pk: { id: 99 },
                row: serverTables.node[1],
                client_id: 'c1',
                ts: monotonicUtcNow(),
              },
            ],
            lww: {},
            undo_history: [],
          }),
          { status: 200, headers: { 'Content-Type': 'application/json' } },
        );
      }
      return new Response('not found', { status: 404 });
    });

    const engine = new SyncEngine({
      dbKey: 'mount:work',
      mode: 'synced',
      apiBase: '/work',
      fetchFn: mockFetch,
    });
    const remappedEvents: unknown[] = [];
    engine.subscribe((ev) => {
      if (ev.type === 'remapped') remappedEvents.push(ev.idMap);
    });

    await engine.init();
    expect(engine.tables.node.map((n) => n.name)).toEqual(['ServerRoot']);
    expect(engine.status).toBe('idle');

    // Go offline and create a node with a temporary ID
    online = false;
    const tempId = engine.allocId();
    expect(tempId).toBeLessThan(0);
    expect(Number.isSafeInteger(tempId)).toBe(true);
    engine.tables.node.push(makeNode({ id: tempId, name: 'OfflineChild', position: 1 }));
    await engine.enqueueOp('node.create', { temp_id: tempId, name: 'OfflineChild' });

    expect(engine.status).toBe('offline');
    expect(engine.outbox.length).toBe(1);

    // Verify persisted in IndexedDB across reload!
    const saved = await loadDbBundle('mount:work');
    expect(saved!.outbox.length).toBe(1);
    expect(saved!.tables.node.some((n) => n.id === tempId)).toBe(true);

    // Reconnect and sync!
    online = true;
    await engine.syncNow();

    expect(engine.status).toBe('idle');
    expect(engine.outbox.length).toBe(0);
    expect(remappedEvents).toEqual([{ node: { [tempId]: 99 } }]);
    expect(engine.tables.node.find((n) => n.id === 99)?.name).toBe('OfflineChild');
    expect(engine.tables.node.find((n) => n.id === tempId)).toBeUndefined();

    engine.destroy();
  });

  it('records LWW conflicts and reconciles local tables when an offline edit loses a timestamp race', async () => {
    const serverTables = emptyTables();
    serverTables.node.push(makeNode({ id: 1, name: 'ServerWinner' }));
    let fullCalls = 0;

    const mockFetch = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      if (url.endsWith('/api/sync/full')) {
        fullCalls += 1;
        return new Response(
          JSON.stringify({
            full: true,
            title: 'work.db',
            file_uuid: 'uuid-lww',
            schema_version: 6,
            readonly: false,
            default_currency: 'AUD',
            seq: 5,
            min_seq: 1,
            tables: serverTables,
            lww: {},
            undo_history: [],
          }),
          { status: 200, headers: { 'Content-Type': 'application/json' } },
        );
      }
      if (url.endsWith('/api/sync/push')) {
        const body = JSON.parse(String(init?.body)) as { ops: SyncOp[] };
        return new Response(
          JSON.stringify({
            ok: true,
            seq: 5,
            id_map: {},
            results: [{ op_id: body.ops[0].op_id, status: 'lww_skipped', reason: 'stale rename' }],
            undo_history: [],
          }),
          { status: 200, headers: { 'Content-Type': 'application/json' } },
        );
      }
      return new Response('not found', { status: 404 });
    });

    const engine = new SyncEngine({
      dbKey: 'mount:lww',
      mode: 'synced',
      apiBase: '/lww',
      fetchFn: mockFetch,
    });
    const skippedEvents: unknown[] = [];
    engine.subscribe((ev) => {
      if (ev.type === 'conflict' && ev.skipped) skippedEvents.push(...ev.skipped);
    });

    await engine.init();
    expect(fullCalls).toBe(1);

    // Apply optimistic stale rename locally and enqueue
    engine.tables.node[0].name = 'StaleOfflineEdit';
    await engine.enqueueOp('node.rename', { node_id: 1, name: 'StaleOfflineEdit' }, '2020-01-01T00:00:00.000000Z');

    expect(engine.conflicts.length).toBe(1);
    expect(engine.conflicts[0].opType).toBe('node.rename');
    expect(engine.conflicts[0].reason).toBe('stale rename');
    expect(skippedEvents.length).toBe(1);
    // Forced full pull converged local state back to server winner
    expect(fullCalls).toBe(2);
    expect(engine.tables.node[0].name).toBe('ServerWinner');

    engine.destroy();
  });

  it('detects unresolved temporary references even when the row IDs have been mapped', () => {
    const tables = emptyTables();
    tables.node.push(makeNode({ id: 12, name: 'Orphan', orig_parent_id: -2 }));
    expect(hasTempRows(tables)).toBe(true);
    tables.node[0].orig_parent_id = null;
    tables.type[0].child_type_id = -3;
    expect(hasTempRows(tables)).toBe(true);
  });

  it('hasTempRows detects negative planner profile_id and planner_state temp IDs', () => {
    const clean = emptyTables();
    clean.planner_profile.push({ id: 1, name: 'Default', position: 0 });
    clean.planner_context.push({ id: 1, profile_id: 1, name: 'Shop', tags: '["shop"]', cost: 1, position: 0, pinned: 0 });
    clean.planner_state.push({ key: 'config:1', value_json: '{"match_mode":"any"}' });
    clean.planner_state.push({ key: 'session:1', value_json: '{"order":["ctx:1"],"paused_nodes":[5],"legs_done":{"5":1},"dismissed":{"5":"abc"}}' });
    expect(hasTempRows(clean)).toBe(false);

    // Negative planner_context.profile_id
    const negProf = structuredClone(clean);
    negProf.planner_context[0].profile_id = -1;
    expect(hasTempRows(negProf)).toBe(true);

    // Negative planner_state key (config:-1 / session:-1)
    const negCfgKey = structuredClone(clean);
    negCfgKey.planner_state.push({ key: 'config:-2', value_json: '{}' });
    expect(hasTempRows(negCfgKey)).toBe(true);

    // Negative ctx:-N in session.order
    const negOrder = structuredClone(clean);
    negOrder.planner_state[1].value_json = '{"order":["ctx:-3"]}';
    expect(hasTempRows(negOrder)).toBe(true);

    // Negative node:-N in session.assignments
    const negAssign = structuredClone(clean);
    negAssign.planner_state[1].value_json = '{"assignments":{"node:-4":"Home"}}';
    expect(hasTempRows(negAssign)).toBe(true);

    // Negative node ID in session.paused_nodes
    const negPaused = structuredClone(clean);
    negPaused.planner_state[1].value_json = '{"paused_nodes":[-5]}';
    expect(hasTempRows(negPaused)).toBe(true);

    // Negative node ID in session.legs_done
    const negLegs = structuredClone(clean);
    negLegs.planner_state[1].value_json = '{"legs_done":{"-6":1}}';
    expect(hasTempRows(negLegs)).toBe(true);

    // Negative node ID in session.dismissed
    const negDismissed = structuredClone(clean);
    negDismissed.planner_state[1].value_json = '{"dismissed":{"-7":"fp"}}';
    expect(hasTempRows(negDismissed)).toBe(true);
  });

  it('pre-v17 cache with empty planner_profile preserves Default on offline create and rename', () => {
    const tables = emptyTables();
    tables.planner_profile = [];
    const index = new NodeIndex([]);
    let nextId = -1;
    const ctx = { tables, index, allocId: () => nextId--, defaultCurrency: 'AUD' };

    // Creating a second profile on an unmigrated cache seeds Default (id=1) so it never vanishes
    const created = ops.createPlannerProfile(ctx, 'Activities');
    expect(created.id).toBe(-1);
    expect(tables.planner_profile.map((p) => [p.id, p.name])).toEqual([
      [1, 'Default'],
      [-1, 'Activities'],
    ]);

    // Renaming Default on an unmigrated cache also seeds Default (id=1) instead of throwing
    const tables2 = emptyTables();
    tables2.planner_profile = [];
    const ctx2 = { tables: tables2, index: new NodeIndex([]), allocId: () => -1, defaultCurrency: 'AUD' };
    ops.renamePlannerProfile(ctx2, 1, 'Errands');
    expect(tables2.planner_profile.map((p) => [p.id, p.name])).toEqual([[1, 'Errands']]);
  });

  it('distinguishes saved search renames from query edits even with a literal question mark', async () => {
    const engine = new SyncEngine({
      dbKey: 'mount:search', mode: 'synced', apiBase: '/search',
      fetchFn: async () => { throw new TypeError('offline'); },
    });
    const client = new TreenodeClient(engine);
    const { id } = await client.saveSearch('Initial', '??urgent');
    await client.updateSavedSearch(id, 'New', '??urgent');
    expect(engine.tables.saved_search[0].query).toBe('?urgent');
    expect(engine.outbox[1].payload).toEqual({
      search_id: id, name: 'New', rename_only: true, query: '??urgent',
    });
    await client.updateSavedSearch(id, 'New', '??later');
    expect(engine.outbox[2].payload).toEqual({ search_id: id, query: '??later' });
    engine.destroy();
  });

  it('queues only changed type style fields and normalized default tag edits', async () => {
    const engine = new SyncEngine({
      dbKey: 'mount:style', mode: 'synced', apiBase: '/style',
      fetchFn: async () => { throw new TypeError('offline'); },
    });
    Object.assign(engine.tables.type[0], { icon: 'A', color: 'red' });
    engine.tables.type_default_tag.push({ type_id: 1, tag: 'common' }, { type_id: 1, tag: 'remove' });
    const client = new TreenodeClient(engine);
    await client.setTypeStyle(1, ' B ', 'red', ['common', '#local']);
    expect(engine.outbox[0].payload).toEqual({
      type_id: 1, icon: 'B', tags: ['common', 'local'], add_tags: ['local'], remove_tags: ['remove'],
    });
    await client.setTypeStyle(1, 'B', '', ['common', 'local']);
    expect(engine.outbox[1].payload).toEqual({ type_id: 1, color: null });
    engine.destroy();
  });

  it('savePlannerContext omits temp_id when updating an existing positive-ID context', async () => {
    const engine = new SyncEngine({
      dbKey: 'mount:ctx-tempid',
      mode: 'synced',
      apiBase: '/ctx',
      fetchFn: vi.fn(async () => {
        throw new TypeError('offline');
      }),
    });
    engine.tables.planner_profile.push({ id: 1, name: 'Default', position: 0 });
    engine.tables.planner_context.push({
      id: 5,
      profile_id: 1,
      name: 'Shop',
      tags: '["groceries"]',
      cost: 1,
      position: 0,
      pinned: 0,
    });
    const client = new TreenodeClient(engine);

    // Updating existing server context by name should NOT emit temp_id
    await client.savePlannerContext('Shop', ['groceries', 'bakery'], 2, true, 1);
    expect(engine.outbox[0].payload.temp_id).toBeUndefined();

    // Creating a brand-new context offline SHOULD emit negative temp_id
    await client.savePlannerContext('Pharmacy', ['chemist'], 1, false, 1);
    expect(engine.outbox[1].payload.temp_id).toBe(-1);

    engine.destroy();
  });

  it('remapTables deduplicates planner_profile, planner_context, and planner_state on collision', () => {
    const tables = emptyTables();
    tables.planner_profile.push(
      { id: 2, name: 'Activities', position: 1 },
      { id: -1, name: 'Activities', position: 1 },
    );
    tables.planner_context.push(
      { id: 5, profile_id: 2, name: 'Shop', tags: '["a"]', cost: 1, position: 0, pinned: 0 },
      { id: -2, profile_id: -1, name: 'Shop', tags: '["b"]', cost: 2, position: 0, pinned: 1 },
    );
    tables.planner_state.push(
      { key: 'config:2', value_json: '{"match_mode":"any"}' },
      { key: 'config:-1', value_json: '{"match_mode":"all"}' },
    );
    const remapped = remapTables(tables, { planner_profile: { '-1': 2 }, planner_context: { '-2': 5 } });
    expect(remapped.planner_profile.map((p) => p.id)).toEqual([1, 2]);
    expect(remapped.planner_context.map((c) => c.id)).toEqual([5]);
    expect(remapped.planner_state.map((r) => r.key)).toEqual(['config:2']);
  });

  it('omits empty file_uuid on push and recovers via full pull instead of 409 deadlock', async () => {
    const pushBodies: Record<string, unknown>[] = [];
    const fetchFn = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      if (url.endsWith('/api/sync/push')) {
        const body = JSON.parse(String(init?.body)) as Record<string, unknown>;
        pushBodies.push(body);
        if ('file_uuid' in body && body.file_uuid !== 'srv-uuid') {
          return new Response(JSON.stringify({ ok: false, error: 'different database' }), { status: 409 });
        }
        return new Response(JSON.stringify({
          ok: true, seq: 1, stale_base: false, id_map: { node: { '-1': 1 } },
          results: [{ op_id: (body.ops as SyncOp[])[0].op_id, status: 'applied' }],
        }), { status: 200 });
      }
      return new Response(JSON.stringify({
        full: true, file_uuid: 'srv-uuid', schema_version: 17, readonly: false, default_currency: 'AUD',
        seq: 1, tables: emptyTables(), lww: {},
      }), { status: 200 });
    });

    const engine = new SyncEngine({ dbKey: 'mount:uncached', mode: 'online', apiBase: '/u', fetchFn });
    await engine.enqueueOp('node.create', { temp_id: -1, name: 'Late', parent_id: null });
    expect(pushBodies.length).toBe(1);
    expect('file_uuid' in pushBodies[0]).toBe(false);
    expect(pushBodies[0].client_id).toBeTruthy();
    expect(engine.meta.fileUuid).toBe('srv-uuid');
    expect(engine.outbox.length).toBe(0);
    engine.destroy();
  });

  it('usesLocalHistory stays aligned with outbox and pasteOutline/restoreBatch emit safe payloads', async () => {
    const engine = new SyncEngine({
      dbKey: 'mount:hist-align',
      mode: 'synced',
      apiBase: '/h',
      fetchFn: async () => { throw new TypeError('offline'); },
    });
    const client = new TreenodeClient(engine);
    const ids = await client.pasteOutline('RootA\n  ChildA\n', null);
    expect(engine.outbox[0].type).toBe('node.paste_outline');
    expect(engine.outbox[0].payload.import_ids).toEqual({ node: [ids[0], ids[0] - 1] });
    expect(typeof engine.outbox[0].payload.import_digest).toBe('string');
    expect((engine.outbox[0].payload.import_digest as string).length).toBe(64);

    // Even if status is 'error' (not 'offline'), non-empty outbox must report local history.
    engine.status = 'error';
    expect(client.usesLocalHistory('error')).toBe(true);

    // restoreBatch emits node.restore with explicit IDs instead of trash.restore_batch
    await client.trashNodes(ids);
    const batch = engine.tables.node.find((n) => n.id === ids[0])!.deleted_batch!;
    await client.restoreBatch(batch);
    expect(engine.outbox[engine.outbox.length - 1].type).toBe('node.restore');
    expect(engine.outbox[engine.outbox.length - 1].payload).toEqual({ ids });
    engine.destroy();
  });

  it('syncNow({ force: true }) runs another pull when a poll was already in flight', async () => {
    let pulls = 0;
    let releaseFirst!: () => void;
    const firstHold = new Promise<void>((r) => { releaseFirst = r; });
    const fetchFn = vi.fn(async () => {
      pulls += 1;
      if (pulls === 1) {
        await firstHold;
        return new Response(JSON.stringify({
          full: false, file_uuid: 'u1', readonly: false, seq: 0, changes: [], lww: {},
        }), { status: 200 });
      }
      return new Response(JSON.stringify({
        full: false, file_uuid: 'u1', readonly: false, seq: 1,
        changes: [{
          seq: 1, table: 'node', op: 'i', pk: { id: 1 },
          row: {
            id: 1, parent_id: null, position: 0, type_id: 1, name: 'Updated', notes: '',
            favourite: 0, expanded: 0, created_at: '2026-01-01T00:00:00.000000Z',
            modified_at: '2026-01-01T00:00:00.000000Z', deleted_at: null, deleted_batch: null,
            orig_parent_id: null, orig_position: null, branch_id: null,
          },
          client_id: 'other', ts: '2026-01-01T00:00:00.000000Z',
        }],
        lww: {},
      }), { status: 200 });
    });
    const engine = new SyncEngine({ dbKey: 'mount:coal', mode: 'online', apiBase: '/c', fetchFn });
    engine.meta.fileUuid = 'u1';
    engine.meta.seq = 0;
    const p1 = engine.syncNow();
    const p2 = engine.syncNow({ force: true });
    releaseFirst();
    await Promise.all([p1, p2]);
    expect(pulls).toBe(2);
    expect(engine.meta.seq).toBe(1);
    expect(engine.tables.node[0].name).toBe('Updated');
    engine.destroy();
  });

  it('remaps bulk field owners, values, deletion targets and subtree types', () => {
    const out = remapOutbox(
      [
        {
          op_id: '1', type: 'field_def.bulk_add', ts: '2026-01-01T00:00:00.000000Z',
          payload: { ids: [-1], name: 'ref', kind: 'node_link', value: '#-2', temp_ids: { '-1': -5 } },
        },
        {
          op_id: '2', type: 'node.edit_subtree', ts: '2026-01-01T00:00:01.000000Z',
          payload: { renames: {}, notes: {}, creates: [{ temp_id: -3, parent_id: 1, after_id: null, type_id: -7, name: 'X', notes: '' }] },
        },
        {
          op_id: '3', type: 'field_def.bulk_delete', ts: '2026-01-01T00:00:02.000000Z',
          payload: { ids: [-1, 3], def_ids: [-6, 4], name: 'old' },
        },
      ],
      { node: { '-1': 10, '-2': 20 }, type: { '-7': 4 }, field_def: { '-6': 11 } },
      [],
    );
    expect(out[0].payload).toEqual({
      ids: [10], name: 'ref', kind: 'node_link', value: '#20', temp_ids: { '10': -5 },
    });
    expect((out[1].payload.creates as Record<string, unknown>[])[0].type_id).toBe(4);
    expect(out[2].payload).toEqual({ ids: [10, 3], def_ids: [11, 4], name: 'old' });
  });

  it('S25: indent queues the chosen parents and remaps them with the ids', async () => {
    const engine = new SyncEngine({
      dbKey: 'mount:s25',
      mode: 'synced',
      apiBase: '/s25',
      fetchFn: vi.fn(async () => {
        throw new TypeError('offline');
      }),
    });
    const client = new TreenodeClient(engine);
    const a = await client.createNode('A');
    const b = await client.createNode('B');
    const c = await client.createNode('C');
    await client.indentNodes([b, c]);
    const op = engine.outbox[3];
    expect(op.type).toBe('node.indent');
    expect(op.payload).toEqual({ ids: [b, c], parent_ids: [a, a] });
    const [remapped] = remapOutbox([op], { node: { [String(a)]: 41, [String(b)]: 42, [String(c)]: 43 } }, []);
    expect(remapped.payload).toEqual({ ids: [42, 43], parent_ids: [41, 41] });
    engine.destroy();
  });

  it('S27/S29: create, move, outdent and clone queue the sibling anchor and remap it', async () => {
    const engine = new SyncEngine({
      dbKey: 'mount:s27',
      mode: 'synced',
      apiBase: '/s27',
      fetchFn: vi.fn(async () => {
        throw new TypeError('offline');
      }),
    });
    const client = new TreenodeClient(engine);
    const a = await client.createNode('A');
    const c = await client.createNode('C');
    const b = await client.createNode('B', { position: 1 });
    expect(engine.outbox[2].payload).toMatchObject({ position: 1, before_id: c });
    await client.moveNodes([c], null, 0);
    expect(engine.outbox[3].payload).toMatchObject({ ids: [c], position: 0, before_id: a });
    const d = await client.createNode('D', { parentId: b });
    expect(engine.outbox[4].payload).not.toHaveProperty('before_id');
    await client.outdentNodes([d]);
    expect(engine.outbox[5].payload).toEqual({ ids: [d], parent_ids: [null], before_ids: [null] });
    const [m] = remapOutbox([engine.outbox[2]], { node: { [String(c)]: 51 } }, []);
    expect(m.payload.before_id).toBe(51);
    // S29: clones carry the same anchor.
    await client.cloneNodes([a], null, 1); // C, copy of A, A, B, D
    expect(engine.outbox[6].payload).toMatchObject({ position: 1, before_id: a });
    engine.destroy();
  });

  it('S13/S16: emptyTrash queues node.purge with explicit ids and named saves emit update for existing rows', async () => {
    const engine = new SyncEngine({
      dbKey: 'mount:s13-s16',
      mode: 'synced',
      apiBase: '/s13',
      fetchFn: vi.fn(async () => {
        throw new TypeError('offline');
      }),
    });
    engine.tables.saved_search.push({
      id: 7, name: 'Inbox', query: '#inbox', position: 0, pinned: 0, view_mode: 'list',
    });
    engine.tables.voice_readout.push({
      id: 8, name: 'Brief', query: '#inbox', max_words: 10, position: 0, pinned: 0, skip_tags: 0,
    });
    engine.tables.planner_profile.push({ id: 1, name: 'Default', position: 0 });
    engine.tables.planner_context.push({
      id: 9, profile_id: 1, name: 'Errands', tags: '["shop"]', cost: 1, position: 0, pinned: 0,
    });
    const client = new TreenodeClient(engine);
    const nid = await client.createNode('TrashMe');
    await client.trashNodes([nid]);
    const purged = await client.emptyTrash();
    expect(purged).toBe(1);
    expect(engine.outbox[2].type).toBe('node.purge');
    expect(engine.outbox[2].payload).toEqual({ ids: [nid] });

    await client.saveSearch('Inbox', '#updated');
    expect(engine.outbox[3].type).toBe('saved_search.update');
    expect(engine.outbox[3].payload.search_id).toBe(7);

    await client.saveVoiceReadout('Brief', '#updated', 15, true);
    expect(engine.outbox[4].type).toBe('voice_readout.update');
    expect(engine.outbox[4].payload.readout_id).toBe(8);

    await client.savePlannerContext('Errands', ['shop', 'bank'], 2, true, 1);
    expect(engine.outbox[5].type).toBe('planner_context.update');
    expect(engine.outbox[5].payload.context_id).toBe(9);
    engine.destroy();
  });

  it('S17: blocks local undo for ops whose push is in flight', async () => {
    let online = false;
    let releasePush!: () => void;
    const pushStarted = new Promise<void>((res) => {
      releasePush = res;
    });
    let resolveFetch!: (r: Response) => void;
    const fetchFn = vi.fn(async (url: string) => {
      if (!online) throw new TypeError('offline');
      if (url.endsWith('/api/sync/push')) {
        releasePush();
        return new Promise<Response>((res) => {
          resolveFetch = res;
        });
      }
      return new Response(JSON.stringify({
        full: false, file_uuid: 'u1', readonly: false, seq: 1, changes: [], lww: {},
      }), { status: 200 });
    });
    const engine = new SyncEngine({
      dbKey: 'mount:s17-undo', mode: 'synced', apiBase: '/s17', fetchFn,
    });
    engine.meta.fileUuid = 'u1';
    engine.meta.seq = 0;
    const client = new TreenodeClient(engine);
    // Queue an edit while offline so it lands in both localUndo and outbox.
    await client.createNode('InFlight');
    expect(engine.outbox).toHaveLength(1);
    const opId = engine.outbox[0].op_id;

    // Reconnect and start pushing — pause while POST /api/sync/push is in flight.
    online = true;
    const syncPromise = engine.syncNow();
    await pushStarted;
    expect(engine.inFlightPushIds.has(opId)).toBe(true);
    const undoRes = await client.undo('offline');
    expect(undoRes.ok).toBe(false);
    expect(undoRes.message).toMatch(/syncing/i);
    expect(engine.outbox).toHaveLength(1);

    // Finish push cleanly
    resolveFetch(new Response(JSON.stringify({
      ok: true, seq: 1, stale_base: false, id_map: { node: { '-1': 1 } },
      results: [{ op_id: opId, status: 'applied', id: 1 }],
    }), { status: 200 }));
    await syncPromise;
    expect(engine.inFlightPushIds.size).toBe(0);
    engine.destroy();
  });

  it('S18: empty-outbox persist does not wipe another tab concurrent IDB outbox', async () => {
    const dbKey = 'mount:s18-tab-race';
    const offlineFetch = vi.fn(async () => {
      throw new TypeError('offline');
    });
    const tabB = new SyncEngine({ dbKey, mode: 'synced', apiBase: '/s18', fetchFn: offlineFetch });
    const clientB = new TreenodeClient(tabB);
    await clientB.createNode('FromTabB');
    await tabB.flush();

    // Tab A starts with empty outbox and no saved baseline (e.g. fresh bootstrap) and calls persist().
    const tabA = new SyncEngine({ dbKey, mode: 'synced', apiBase: '/s18', fetchFn: offlineFetch });
    tabA.meta.fileUuid = 'u1';
    tabA.meta.seq = 5;
    await tabA.persist();

    // Tab B's queued op must still be intact in IDB and reloaded into Tab A!
    const stored = await loadDbBundle(dbKey);
    expect(stored?.outbox.length).toBe(1);
    expect(stored?.outbox[0].payload.name).toBe('FromTabB');
    expect(tabA.outbox.length).toBe(1);
    expect(tabA.tables.node.some((n) => n.name === 'FromTabB')).toBe(true);
    tabA.destroy();
    tabB.destroy();
  });

  it('S13/S15: remaps snapshot payload, spaced/escaped wikilinks, and deduplicates tables on collision', () => {
    const tables = emptyTables();
    tables.type.push(
      { id: 2, parent_id: 1, position: 0, name: 'Task', icon: null, color: null, child_type_id: null },
      { id: -5, parent_id: 1, position: 1, name: 'Task', icon: null, color: null, child_type_id: null },
    );
    tables.node.push({
      id: -1, parent_id: null, position: 0, type_id: -5, name: 'N',
      notes: 'Link [[ #-1 \\| Pipe ]] and [[ #-1 ]]',
      favourite: 0, expanded: 0, created_at: '', modified_at: '',
      deleted_at: null, deleted_batch: null, orig_parent_id: null, orig_position: null, branch_id: null,
    });
    tables.node_snapshot.push({
      id: -2, node_id: -1, label: 's1', branch_name: 'main', node_count: 1, created_at: '',
      payload: JSON.stringify({
        orig_id: -1, name: 'N', notes: 'Snap [[ #-1 \\| Pipe ]]', type_id: -5, type_name: 'Task',
        manual_tags: [], adhoc_defs: [{ name: 'L', kind: 'node_link', position: 0, options: { default_value: '-1' } }],
        values: [{ name: 'L', kind: 'node_link', is_adhoc: true, value_text: '-1', value_num: -1, currency_code: null }],
        children: [],
      }),
    });
    const remapped = remapTables(tables, {
      node: { '-1': 42 }, type: { '-5': 2 }, node_snapshot: { '-2': 9 },
    });
    expect(remapped.type.filter((t) => t.id === 2)).toHaveLength(1);
    expect(remapped.node[0].notes).toBe('Link [[ #42 \\| Pipe ]] and [[ #42 ]]');
    const snap = JSON.parse(remapped.node_snapshot[0].payload);
    expect(snap.orig_id).toBe(42);
    expect(snap.type_id).toBe(2);
    expect(snap.notes).toBe('Snap [[ #42 \\| Pipe ]]');
    expect(snap.adhoc_defs[0].options.default_value).toBe('42');
    expect(snap.values[0].value_text).toBe('42');
    expect(snap.values[0].value_num).toBe(42);
  });
});

describe('Pending edits during reconnect', () => {
  it('keeps the original target of a type or profile edit across a split push', () => {
    const edits = [
      { type: 'type.move', payload: { type_id: -1, parent_id: -2 } },
      { type: 'type.delete', payload: { type_id: -1 } },
      { type: 'planner_profile.rename', payload: { profile_id: -3, name: 'Mine' } },
      { type: 'node.create', payload: { type_id: -1 } },
      { type: 'planner_context.save', payload: { profile_id: -3 } },
    ].map((op, i) => ({ ...op, op_id: String(i), ts: 't' }));
    const mapped = remapOutbox(edits, { type: { '-1': 5, '-2': 6 }, planner_profile: { '-3': 7 } }, []);
    expect(mapped.map((o) => o.payload)).toEqual([
      { type_id: -1, parent_id: 6 }, { type_id: -1 }, { profile_id: -3, name: 'Mine' },
      { type_id: 5 }, { profile_id: 7 },
    ]);
  });

  it.each(['online', 'synced'] as const)('protects %s undo through receipt decoding', async (mode) => {
    let online = false;
    const decoding = Promise.withResolvers<void>();
    const resume = Promise.withResolvers<void>();
    const client = new TreenodeClient({
      dbKey: 'mount:body', mode, apiBase: '/body',
      fetchFn: async (url, init) => {
        if (!online) throw new TypeError('offline');
        if (String(url).includes('/pull')) {
          return Response.json({ full: false, file_uuid: 'u', readonly: false, seq: 0, changes: [], lww: {} });
        }
        const [op] = JSON.parse(String(init?.body)).ops;
        const response = Response.json({ ok: true, id_map: {}, results: [{ op_id: op.op_id, status: 'applied' }] });
        const body = response.arrayBuffer.bind(response);
        response.arrayBuffer = async () => {
          decoding.resolve();
          await resume.promise;
          return body();
        };
        return response;
      },
    });
    const e = client.engine;
    e.meta.fileUuid = 'u';
    e.tables.node.push(makeNode({ id: 1, name: 'Before' }));
    e.index.rebuild(e.tables.node);
    await client.renameNode(1, 'After');
    online = true;
    const pushing = e.syncNow();
    const protectedAtCapture = e.inFlightPushIds.has(e.outbox[0].op_id);
    await decoding.promise;
    const undo = await client.undo();
    resume.resolve();
    await pushing;
    e.destroy();
    expect(protectedAtCapture).toBe(true);
    expect(undo.ok).toBe(false);
    expect(e.tables.node[0].name).toBe('After');
    expect(e.inFlightPushIds.size).toBe(0);
  });

  it('refreshes cached currency on an empty delta and retains it offline', async () => {
    const opts = { dbKey: 'mount:money', mode: 'synced' as const, apiBase: '/money' };
    const engine = new SyncEngine({ ...opts, fetchFn: async () => Response.json({
      full: false, file_uuid: 'u', readonly: false, seq: 0, changes: [], lww: {}, default_currency: 'EUR',
    }) });
    engine.meta.fileUuid = 'u';
    await engine.syncNow();
    engine.destroy();
    const offline = new SyncEngine({ ...opts, fetchFn: async () => { throw new TypeError('offline'); } });
    await offline.init();
    offline.destroy();
    expect(offline.meta.defaultCurrency).toBe('EUR');
  });
});

describe('Offline tree edits and history', () => {
  const offline = async () => { throw new TypeError('offline'); };

  it('queues the actual child type, including an inherited temporary type', async () => {
    const client = new TreenodeClient({ dbKey: 'mount:types', mode: 'synced', apiBase: '', fetchFn: offline });
    const folder = await client.createType('Folder', 1);
    const task = await client.createType('Task', 1);
    await client.setTypeChildType(folder, task);
    const parentId = await client.createNode('Project', { typeId: folder });
    await client.createNode('Draft', { parentId });
    const create = client.engine.outbox.at(-1)!;
    client.engine.destroy();
    expect(create.payload.type_id).toBe(task);
    expect(remapOutbox([create], { type: { [task]: 42 } }, [])[0].payload.type_id).toBe(42);
  });

  it('sorts mixed values with numbers first, missing last and Unicode field lookup', async () => {
    const client = new TreenodeClient({ dbKey: 'mount:sort', mode: 'synced', apiBase: '', fetchFn: offline });
    await client.createNode('Missing');
    for (const [name, kind, value] of [['Straße', 'string', 'alpha'], ['Ten', 'integer', '10'], ['Two', 'integer', '2']] as const) {
      const node = await client.createNode(name);
      await client.addFieldDef('node', node, 'Straße', kind, {}, value);
    }
    const names = () => client.index.children(null).map((id) => client.index.get(id)!.name);
    await client.sortChildren(null, 'STRASSE');
    expect(names()).toEqual(['Two', 'Ten', 'Straße', 'Missing']);
    await client.sortChildren(null, 'STRASSE', true);
    expect(names()).toEqual(['Straße', 'Ten', 'Two', 'Missing']);
    expect(client.index.search('STRASSE')).toHaveLength(1);
    client.engine.destroy();
  });

  it('undoTo keeps other-device edits received after the target entry', async () => {
    const client = new TreenodeClient({ dbKey: 'mount:jump', mode: 'synced', apiBase: '', fetchFn: offline });
    const e = client.engine;
    const initial = emptyTables();
    initial.node.push(makeNode({ id: 1, name: 'Original' }));
    const snap = { file_uuid: 'u', seq: 1, readonly: false, default_currency: 'AUD', tables: initial, lww: {} };
    e.applyBootstrap(snap);
    await e.init();
    await client.renameNode(1, 'First');
    const target = client.localUndo[0].id;
    e.outbox = [];
    const newer = structuredClone(initial);
    newer.node.push(makeNode({ id: 2, name: 'Other device', position: 1 }));
    e.applyBootstrap({ ...snap, seq: 3, tables: newer });
    await client.renameNode(1, 'Second');
    await client.setNotes(1, 'Third');
    expect((await client.undoTo(target)).steps).toBe(2);
    await e.flush();
    e.destroy();
    expect(e.tables.node.map((n) => n.name)).toEqual(['First', 'Other device']);
    expect((await loadDbBundle(e.dbKey))!.tables.node).toEqual(e.tables.node);
  });

  it('retries a lost server undo reply with its original operation ID', async () => {
    const ids: string[] = [];
    const net = new NetworkSim(async (_url, init) => {
      if (init?.method === 'POST') {
        const [op] = JSON.parse(String(init.body)).ops;
        ids.push(op.op_id);
        return Response.json({ ok: true, id_map: {}, results: [{ op_id: op.op_id, status: 'applied', label: 'Rename' }] });
      }
      return Response.json({ full: false, file_uuid: 'u', readonly: false, seq: 0, changes: [], lww: {} });
    });
    const client = new TreenodeClient({ dbKey: 'mount:lost', mode: 'online', apiBase: '', fetchFn: net.fetch });
    client.engine.meta.fileUuid = 'u';
    net.pushLostReply = 1;
    const r = await client.undo();
    client.engine.destroy();
    expect(ids).toEqual([ids[0], ids[0]]);
    expect(r).toMatchObject({ ok: true, message: 'undid: Rename' });
  });

  it('reports an unconfirmed history operation without clearing local history', async () => {
    const client = new TreenodeClient({ dbKey: 'mount:unconfirmed', mode: 'online', apiBase: '', fetchFn: offline });
    await client.createNode('Sent');
    client.engine.outbox = [];
    const result = await client.clearUndo('online');
    client.engine.destroy();
    expect(result.ok).toBe(false);
    expect(client.localUndo).toHaveLength(1);
  });

  it.each(['local', 'synced', 'online'] as const)('protects %s undo while a new edit is being saved', async (mode) => {
    const client = new TreenodeClient({ dbKey: 'mount:pending-' + mode, mode, apiBase: '', fetchFn: offline });
    await client.engine.init();
    const id = await client.createNode('First');
    const saving = client.renameNode(id, 'Second');
    const undo = await client.undo('offline');
    await saving;
    expect(undo.ok).toBe(false);
    expect(client.index.get(id)?.name).toBe('Second');
    expect((await client.undo('offline')).ok).toBe(true);
    expect(client.index.get(id)?.name).toBe('First');
    if (mode !== 'local') expect(client.engine.outbox.map((op) => op.type)).toEqual(['node.create']);
    client.engine.destroy();
  });

  it('queues only actual shifts with their chosen siblings, skipping blocked edits', async () => {
    const client = new TreenodeClient({ dbKey: 'mount:shift', mode: 'synced', apiBase: '', fetchFn: offline });
    const a = await client.createNode('A');
    const b = await client.createNode('B');
    const c = await client.createNode('C');
    const d = await client.createNode('D');
    expect(await client.shiftNodes([a], -1)).toBe(false);
    await client.indentNodes([a]);
    await client.outdentNodes([a]);
    expect(client.engine.outbox).toHaveLength(4);
    expect(client.localUndo).toHaveLength(4);
    expect(await client.shiftNodes([d, a, c], -1)).toBe(true);
    const op = client.engine.outbox.at(-1)!;
    client.engine.destroy();
    expect(op.payload).toEqual({ ids: [c, d], delta: -1, parent_ids: [null, null], before_ids: [d, b] });
    const [mapped] = remapOutbox([op], { node: { [b]: 22, [d]: 24 } }, []);
    expect(mapped.payload.before_ids).toEqual([24, 22]);
  });

  it('durably cancels the last offline edit before a tab can lose its deferred save', async () => {
    const opts = { dbKey: 'mount:cancel-last', mode: 'synced' as const, apiBase: '', fetchFn: offline, persistDelayMs: 60_000 };
    const client = new TreenodeClient(opts);
    await client.engine.init();
    await client.createNode('Cancelled');
    expect((await loadDbBundle(opts.dbKey))!.outbox).toHaveLength(1);
    expect((await client.undo('offline')).ok).toBe(true);
    client.engine.dropPendingSave();
    client.engine.destroy();
    const reopened = new TreenodeClient(opts);
    await reopened.engine.init();
    reopened.engine.destroy();
    expect(reopened.engine.outbox).toEqual([]);
    expect(reopened.tables.node).toEqual([]);
  });

  it('stamps an edit after the one it replaces, also after a restart, whatever the clocks say', async () => {
    const now = new Date().toISOString();
    const iso = (ms: number) => new Date(Date.now() + ms).toISOString().slice(0, -1) + '500Z';
    const [ahead, wrongDate] = [iso(3 * 60_000), iso(365 * 86_400_000)];
    const lww: Record<string, [string, string]> = { 'node:1:name': [ahead, 'phone'], 'node:9:name': [wrongDate, 'x'] };
    expect(newestSeen(lww, now)).toBe(ahead);
    expect(newestSeen(lww, undefined)).toBe('');
    const tables = { ...emptyTables(), node: [makeNode({ id: 1, name: 'Phone' })] };
    let online = true;
    const opts = {
      dbKey: 'mount:clock', mode: 'synced' as const, apiBase: '',
      fetchFn: async () => {
        if (!online) throw new TypeError('offline');
        return Response.json({
          full: true, file_uuid: 'u', schema_version: 17, readonly: false, default_currency: 'AUD', now,
          seq: 1, min_seq: 1, tables, lww, undo_history: [],
        });
      },
    };
    const first = new TreenodeClient(opts);
    await first.engine.init();
    first.engine.destroy();
    online = false;
    expect((await loadDbBundle(opts.dbKey))!.meta.clock).toBe(ahead);
    const client = new TreenodeClient(opts);
    await client.engine.init();
    await client.renameNode(1, 'Later');
    client.engine.destroy();
    expect(client.engine.outbox[0].ts > ahead).toBe(true);
    expect(client.engine.outbox[0].ts < wrongDate).toBe(true);
    expect(client.tables.node[0].modified_at).toBe(client.engine.outbox[0].ts);
  });

  it('queues the neighbour of a reordered type, bookmark, search, readout and context', async () => {
    const client = new TreenodeClient({ dbKey: 'mount:neighbour', mode: 'synced', apiBase: '', fetchFn: offline });
    const node = await client.createNode('N');
    const [t1, t2] = [await client.createType('A', 1), await client.createType('B', 1)];
    const [b1, b2] = [await client.setBookmark(node), await client.setBookmark(node)];
    const s = [await client.saveSearch('A', 'x'), await client.saveSearch('B', 'x')].map((r) => r.id);
    const v = [await client.saveVoiceReadout('A', 'x'), await client.saveVoiceReadout('B', 'x')].map((r) => r.id);
    const c = [await client.savePlannerContext('A', ['x']), await client.savePlannerContext('B', ['x'])].map((r) => r.id);
    await client.shiftType(t2, 'up');
    await client.shiftBookmark(b2, -1);
    await client.shiftSavedSearch(s[1], -1);
    await client.shiftVoiceReadout(v[1], -1);
    await client.shiftPlannerContext(c[0], 1);
    const shifts = client.engine.outbox.slice(-5);
    client.engine.destroy();
    expect(shifts.map((o) => o.payload.next_id)).toEqual([t1, b1, s[0], v[0], null]);
    expect(shifts[0].payload.parent_id).toBe(1);
    const mapped = remapOutbox(shifts, {
      type: { [t1]: 11, [t2]: 12 }, bookmark: { [b1]: 21, [b2]: 22 }, saved_search: { [s[0]]: 31, [s[1]]: 32 },
      voice_readout: { [v[0]]: 41, [v[1]]: 42 }, planner_context: { [c[0]]: 51 }, node: { [t1]: 99, [s[0]]: 98 },
    }, []);
    expect(mapped.map((o) => o.payload.next_id)).toEqual([11, 21, 31, 41, null]);
    // Rows a save can merge into keep their temporary target (S24, S33, S50).
    expect(mapped[2].payload.search_id).toBe(s[1]);
    expect(mapped[3].payload.readout_id).toBe(v[1]);
    expect(mapped[4].payload.context_id).toBe(c[0]);
    expect(mapped[1].payload.bookmark_id).toBe(22);
  });

  it('queues the parent of a paste next to a node, in case that node goes away', async () => {
    const client = new TreenodeClient({ dbKey: 'mount:paste', mode: 'synced', apiBase: '', fetchFn: offline });
    const p = await client.createNode('P');
    const b = await client.createNode('B', { parentId: p });
    await client.pasteOutline('Pasted', null, { where: 'below', targetId: b });
    const { payload } = client.engine.outbox.at(-1)!;
    client.engine.destroy();
    expect(payload).toMatchObject({ parent_id: p, target_id: b, where: 'below' });
  });
});
