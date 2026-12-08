import 'fake-indexeddb/auto';
import { beforeEach, describe, expect, it } from 'vitest';
import { TreenodeClient } from './client';
import { SyncEngine } from './sync';
import * as ops from './domain/ops';
import { checkboxStates } from './domain/ops';
import { openHeadless } from './headless';
import { createLocalDb, loadDbBundle, resetIdbConnectionForTests, storageUsage } from './idb';
import { StorageProbe } from './storage_probe';

beforeEach(async () => {
  // These tests check storage right after each call: save immediately.
  // (Write-behind saving has its own tests.)
  SyncEngine.defaultPersistDelayMs = 0;
  resetIdbConnectionForTests();
  await new Promise<void>((resolve) => {
    const req = indexedDB.deleteDatabase('treenode_pwa_v1');
    req.onsuccess = () => resolve();
    req.onerror = () => resolve();
    req.onblocked = () => resolve();
  });
});

describe('TreenodeClient (headless editing API)', () => {
  it('runs commands, saves them, and undoes/redoes locally', async () => {
    const h = await openHeadless({ mode: 'local', title: 'API' });
    const c = h.client;
    const a = await c.createNode('Todos 2026-11-28');
    const b = await c.createNode('Child', { parentId: a });
    await c.renameNode(b, 'Renamed child');
    await c.setNotes(a, 'some notes');
    const filled = await c.fillSeries([a]);
    expect(filled.name).toBe('Todos 2026-11-29');
    expect(c.index.children(null).map((i) => c.index.get(i)!.name)).toEqual([
      'Todos 2026-11-28',
      'Todos 2026-11-29',
    ]);
    await c.moveNodes([b], filled.id);
    expect(c.index.get(b)!.parent_id).toBe(filled.id);

    // persisted
    const stored = (await loadDbBundle(c.engine.dbKey))!;
    expect(stored.tables.node.map((n) => n.name).sort()).toEqual(
      ['Renamed child', 'Todos 2026-11-28', 'Todos 2026-11-29'].sort(),
    );

    // undo the move, then redo it
    expect((await c.undo()).message).toBe('undid: Move 1 node');
    expect(c.index.get(b)!.parent_id).toBe(a);
    expect((await c.redo()).message).toBe('redid: Move 1 node');
    expect(c.index.get(b)!.parent_id).toBe(filled.id);
    expect(c.undoHistory().map((g) => g.label)).toEqual([
      "Create 'Todos 2026-11-28'",
      "Create 'Child'",
      "Rename to 'Renamed child'",
      'Edit notes',
      'Fill series',
      'Move 1 node',
    ]);

    // a failing command throws and leaves the tables unchanged
    const before = JSON.stringify(c.tables);
    await expect(c.renameNode(a, '')).rejects.toThrow('name cannot be empty');
    expect(JSON.stringify(c.tables)).toBe(before);
    h.close();
  });

  it('toggles checkbox fields and the storage probe reports the writes', async () => {
    const meta = await createLocalDb('Probe');
    const c = new TreenodeClient({ dbKey: meta.dbKey, mode: 'local', apiBase: '' });
    await c.engine.init();
    const typeId = await c.mutate('Create type', (ctx) => {
      const id = ops.createType(ctx, 'Todo');
      ops.addFieldDef(ctx, 'type', id, 'Done', 'checkbox', { default_value: 'false' });
      return { result: id, syncType: 'type.create', payload: {} };
    });
    const n = await c.createNode('Task', { typeId });
    const def = checkboxStates(c.tables, n)[0][0];

    const probe = new StorageProbe().start();
    expect(await c.toggleFieldValue(n, def.id)).toBe(true);
    expect(await c.toggleFieldValue(n, def.id)).toBe(false);
    probe.stop();
    const s = probe.summary();
    expect(s.commits).toBe(2); // one save per edit in a local DB
    expect(s.targets.map((t) => t.target).sort()).toEqual(['rows:field_value', 'rows:node']);
    expect(probe.format()).toContain('rows:field_value');

    const usage = await storageUsage(meta.dbKey);
    expect(usage.find((u) => u.table === 'node')!.records).toBe(1);
    expect(usage.find((u) => u.table === 'meta')!.records).toBe(1);
    c.engine.destroy();
  });

  it('fillSeriesNames carries over uncompleted children and undoes in one step', async () => {
    const h = await openHeadless({ mode: 'local', title: 'Carry' });
    const c = h.client;
    const taskT = await c.createType('Task');
    const compDef = await c.addFieldDef('type', taskT, 'completed', 'checkbox');
    const day1 = await c.createNode('Day 2026-12-01');
    await c.createNode('Open task', { parentId: day1, typeId: taskT });
    const done = await c.createNode('Done parent', { parentId: day1, typeId: taskT });
    await c.setFieldValue(done, compDef, true);
    await c.createNode('Child of done', { parentId: done, typeId: taskT });

    const created = await c.fillSeriesNames([day1], ['Day 2026-12-02', 'Day 2026-12-03'], {
      carryUncompleted: true,
    });
    expect(created.length).toBe(2);
    expect(c.index.children(created[0])).toEqual([]);
    expect(c.index.children(created[1]).map((i) => c.index.get(i)!.name)).toEqual(['Open task']);

    await c.undo();
    expect(c.index.children(null).map((i) => c.index.get(i)!.name)).toEqual(['Day 2026-12-01']);
    await c.redo();
    expect(c.index.children(null).map((i) => c.index.get(i)!.name)).toEqual([
      'Day 2026-12-01',
      'Day 2026-12-02',
      'Day 2026-12-03',
    ]);
    h.close();
  });

  it('fillSeriesNames moves uncompleted children when carryMode is move and undoes in one step', async () => {
    const h = await openHeadless({ mode: 'local', title: 'CarryMove' });
    const c = h.client;
    const taskT = await c.createType('Task');
    const compDef = await c.addFieldDef('type', taskT, 'completed', 'checkbox');
    const day1 = await c.createNode('Day 2026-12-01');
    const openTask = await c.createNode('Open task', { parentId: day1, typeId: taskT });
    const done = await c.createNode('Done parent', { parentId: day1, typeId: taskT });
    await c.setFieldValue(done, compDef, true);
    await c.createNode('Child of done', { parentId: done, typeId: taskT });

    const created = await c.fillSeriesNames([day1], ['Day 2026-12-02', 'Day 2026-12-03'], {
      carryUncompleted: true,
      carryMode: 'move',
    });
    expect(created.length).toBe(2);
    expect(c.index.children(created[0])).toEqual([]);
    // Moved with its original ID and removed from day1
    expect(c.index.children(created[1])).toEqual([openTask]);
    expect(c.index.children(day1)).toEqual([done]);

    await c.undo();
    expect(c.index.children(null).map((i) => c.index.get(i)!.name)).toEqual(['Day 2026-12-01']);
    expect(c.index.children(day1)).toEqual([openTask, done]);
    await c.redo();
    expect(c.index.children(created[1])).toEqual([openTask]);
    expect(c.index.children(day1)).toEqual([done]);
    h.close();
  });
});
