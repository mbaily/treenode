/**
 * Browser debugging API: `window.treenode`, enabled by the server option
 * `treenode-web --debug-api` (data-debug-api="1" on the page).
 *
 * In the browser console (desktop, or a phone via Safari Web Inspector):
 *   treenode.help()
 *   await treenode.measure((c) => c.toggleFieldValue(treenode.find('Task 5'), 1))
 *   await treenode.storage()
 *
 * The same TreenodeClient + StorageProbe as the headless runner
 * (scripts/headless.ts), on the database currently open in this tab.
 */

import type { TreenodeClient } from './client';
import type { DbController } from './controller.svelte';
import * as ops from './domain/ops';
import { getWriteStats, storageUsage, writeStatsEnabled } from './idb';
import { StorageProbe, type ProbeSummary } from './storage_probe';

let enabled = false;
let active: DbController | null = null;

/** Called with each database controller as it is created (no-op unless enabled). */
export function setDebugController(ctrl: DbController): void {
  if (enabled) active = ctrl;
}

function current(): DbController {
  if (!active) throw new Error('no database open in this tab');
  return active;
}

const HELP = `treenode debugging API (server option --debug-api)
  treenode.client             TreenodeClient of the open database (commands, undo/redo, engine)
  treenode.ctrl               its DbController (view state)
  treenode.tables             the in-memory tables
  treenode.find(name)         id of the live node with that name
  treenode.ops                domain ops (read helpers like ops.nodeValues)
  await treenode.measure(fn)  run fn(client), sync, and report IndexedDB writes per table
  treenode.probe()            a started StorageProbe (call .format() / .summary() / .stop())
  await treenode.storage()    what is stored for this database, per table
  await treenode.writeStats() the --write-stats counter (if enabled)
  await treenode.sync()       push/pull now until nothing is queued, then save`;

const api = {
  help(): string {
    console.log(HELP);
    return HELP;
  },
  get ctrl(): DbController {
    return current();
  },
  get client(): TreenodeClient {
    return current().client;
  },
  get tables() {
    return current().client.tables;
  },
  ops,
  StorageProbe,
  find(name: string): number {
    const c = current().client;
    const n = c.tables.node.find((r) => r.name === name && c.index.isLive(r.id));
    if (!n) throw new Error(`no live node named ${name}`);
    return n.id;
  },
  probe(): StorageProbe {
    return new StorageProbe().start();
  },
  async sync(rounds = 10): Promise<void> {
    const e = current().client.engine;
    for (let i = 0; i < rounds; i++) {
      await e.syncNow();
      if (e.outbox.length === 0) break;
    }
    await e.flush(); // write-behind save
  },
  /** Run fn(client), sync, and report what it wrote to IndexedDB. */
  async measure(fn: (client: TreenodeClient) => unknown): Promise<ProbeSummary & { text: string }> {
    const probe = new StorageProbe().start();
    try {
      await fn(current().client);
      await api.sync();
    } finally {
      probe.stop();
    }
    current().rev += 1; // redraw after edits made from the console
    const text = probe.format();
    console.log(text);
    return { ...probe.summary(), text };
  },
  async storage(dbKey?: string) {
    const rows = await storageUsage(dbKey ?? current().client.engine.dbKey);
    console.table(rows);
    return rows;
  },
  async writeStats() {
    if (!writeStatsEnabled()) return null;
    return getWriteStats();
  },
};

export type DebugApi = typeof api;

/** Install `window.treenode`. */
export function enableDebugApi(): void {
  enabled = true;
  (globalThis as unknown as { treenode: DebugApi }).treenode = api;
}
