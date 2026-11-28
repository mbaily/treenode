/**
 * Generic headless runner: run any TreenodeClient code against a treenode-web
 * (or a browser-only local DB) and print what it wrote to IndexedDB.
 *
 *   npm run headless -- --url http://127.0.0.1:3109 --mount work [--mode synced|online|local] \
 *       --eval "const id = await client.createNode('x'); await client.renameNode(id, 'y');"
 *   npm run headless -- --url ... --mount work scenario.ts      # default export async ({ client, ... }) => {}
 *
 * In --eval / scenarios: client (TreenodeClient), ops (domain ops), find(name) -> node id,
 * settle() (sync until nothing is queued), probe (StorageProbe, recording),
 * log(...) and the value returned is printed. The probe records only the
 * scenario, not opening the database. Add --json for machine-readable output.
 */

import 'fake-indexeddb/auto';
import { resolve } from 'node:path';
import { pathToFileURL } from 'node:url';
import * as ops from '../src/lib/domain/ops';
import { openHeadless } from '../src/lib/headless';
import { storageUsage } from '../src/lib/idb';
import { StorageProbe } from '../src/lib/storage_probe';

function arg(name: string, dflt?: string): string | undefined {
  const i = process.argv.indexOf(`--${name}`);
  return i >= 0 ? process.argv[i + 1] : dflt;
}

const FLAGS_WITH_VALUES = new Set(['--url', '--mount', '--mode', '--eval', '--title']);

async function main() {
  const mode = arg('mode', arg('url') ? 'synced' : 'local') as 'synced' | 'online' | 'local';
  const h = await openHeadless({ serverUrl: arg('url'), mount: arg('mount'), mode, title: arg('title') });
  const { client } = h;
  const find = (name: string): number => {
    const n = client.tables.node.find((r) => r.name === name && client.index.isLive(r.id));
    if (!n) throw new Error(`no live node named ${name}`);
    return n.id;
  };
  const logs: unknown[] = [];
  const probe = new StorageProbe().start();
  const ctx = { client, ops, find, settle: () => h.settle(), probe, log: (...a: unknown[]) => logs.push(a) };

  let result: unknown;
  const code = arg('eval');
  if (code) {
    const AsyncFunction = Object.getPrototypeOf(async () => {}).constructor;
    result = await new AsyncFunction(...Object.keys(ctx), code)(...Object.values(ctx));
  } else {
    const file = process.argv.slice(2).find(
      (a, i, all) => !a.startsWith('--') && !FLAGS_WITH_VALUES.has(all[i - 1]),
    );
    if (!file) throw new Error('give --eval CODE or a scenario file');
    const mod = await import(pathToFileURL(resolve(process.cwd(), file)).href);
    result = await mod.default(ctx);
  }
  await h.settle();
  probe.stop();

  const usage = await storageUsage(client.engine.dbKey);
  if (process.argv.includes('--json')) {
    console.log(JSON.stringify({ mode, result, logs, ...probe.summary(), stored: usage }));
  } else {
    for (const l of logs) console.log(...(l as unknown[]));
    if (result !== undefined) console.log('result:', result);
    console.log(`writes (${mode} mode): ${probe.format()}`);
    console.log('stored now:');
    for (const t of usage) {
      console.log(`  ${t.table.padEnd(24)} ${String(t.records).padStart(6)} records ${String(t.bytes).padStart(9)} bytes`);
    }
  }
  h.close();
}

main().catch((e) => {
  console.error(e instanceof Error ? e.stack ?? e.message : e);
  process.exit(1);
});
