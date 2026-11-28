import 'fake-indexeddb/auto';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import {
  createLocalDb,
  deleteDbBundle,
  getOfflineOptIns,
  getOrCreateClientId,
  listDbMetas,
  loadDbBundle,
  resetIdbConnectionForTests,
  saveDbBundle,
  setOfflineOptIn,
} from './idb';
import { NodeIndex } from './index';
import { exportTablesToJson, importJsonToTables } from './json_io';
import {
  applyServerChanges,
  lwwWins,
  mergeLwwMaps,
  monotonicUtcNow,
  normalizeTs,
  remapOutbox,
  remapTables,
  remapUrlPath,
  remapWikilinksText,
} from './lww';
import { SyncEngine } from './sync';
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
          default_value: null,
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

    const remapped = remapTables(tables, idMap);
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
    const remappedOps = remapOutbox(ops, idMap);
    expect(remappedOps[0].payload).toEqual({ node_id: 41, def_id: 101, value: '#42' });
    expect(remappedOps[1].payload).toEqual({ node_id: 42, notes: 'Back to [[#41]]' });

    expect(remapUrlPath('/work/node/-1/sheet/-10?hoist=-2', idMap)).toBe(
      '/work/node/41/sheet/101?hoist=42',
    );
    expect(remapWikilinksText('[[#-1]] [[#99]] [[#-2#h|a]]', idMap.node)).toBe(
      '[[#41]] [[#99]] [[#42#h|a]]',
    );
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
  it('persists client ID, offline opt-ins, local DBs, and exports/imports JSON', async () => {
    const cid1 = await getOrCreateClientId();
    const cid2 = await getOrCreateClientId();
    expect(cid1).toBeTruthy();
    expect(cid2).toBe(cid1);

    await setOfflineOptIn('mount:work', true);
    expect((await getOfflineOptIns())['mount:work']).toBe(true);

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
            id_map: { node: { '-1': 99 } },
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

    // Go offline and create a node with temp ID -1
    online = false;
    const tempId = engine.allocId();
    expect(tempId).toBe(-1);
    engine.tables.node.push(makeNode({ id: tempId, name: 'OfflineChild', position: 1 }));
    await engine.enqueueOp('node.create', { temp_id: tempId, name: 'OfflineChild' });

    expect(engine.status).toBe('offline');
    expect(engine.outbox.length).toBe(1);

    // Verify persisted in IndexedDB across reload!
    const saved = await loadDbBundle('mount:work');
    expect(saved!.outbox.length).toBe(1);
    expect(saved!.tables.node.some((n) => n.id === -1)).toBe(true);

    // Reconnect and sync!
    online = true;
    await engine.syncNow();

    expect(engine.status).toBe('idle');
    expect(engine.outbox.length).toBe(0);
    expect(remappedEvents).toEqual([{ node: { '-1': 99 } }]);
    expect(engine.tables.node.find((n) => n.id === 99)?.name).toBe('OfflineChild');
    expect(engine.tables.node.find((n) => n.id === -1)).toBeUndefined();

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
});
