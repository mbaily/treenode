/**
 * Headless storage probe: what does toggling a checkbox write to IndexedDB?
 *
 *   npx vite-node scripts/probe_checkbox.ts -- --url http://127.0.0.1:3109 --mount work \
 *       [--mode synced|online|local] [--clicks 3] [--node "Task 5"] [--json]
 *
 * Uses the first checkbox field on the node (default: the first node that has one).
 * Prints the writes per table; --json prints the summary as JSON (for tests).
 */

import 'fake-indexeddb/auto';
import { checkboxStates } from '../src/lib/domain/ops';
import { openHeadless } from '../src/lib/headless';
import { storageUsage } from '../src/lib/idb';
import { StorageProbe } from '../src/lib/storage_probe';

function arg(name: string, dflt?: string): string | undefined {
  const i = process.argv.indexOf(`--${name}`);
  return i >= 0 ? process.argv[i + 1] : dflt;
}

async function main() {
  const mode = (arg('mode', 'synced') as 'synced' | 'online' | 'local');
  const clicks = Number(arg('clicks', '3'));
  const h = await openHeadless({ serverUrl: arg('url'), mount: arg('mount'), mode });
  const { client } = h;
  const wanted = arg('node');
  const node = client.tables.node.find(
    (n) => client.index.isLive(n.id) && (wanted ? n.name === wanted : checkboxStates(client.tables, n.id).length > 0),
  );
  if (!node) throw new Error(wanted ? `no node named ${wanted}` : 'no node with a checkbox field');
  const states = checkboxStates(client.tables, node.id);
  if (states.length === 0) throw new Error(`${node.name} has no checkbox field`);
  const def = states[0][0];

  const probe = new StorageProbe().start();
  for (let i = 0; i < clicks; i++) {
    await client.toggleFieldValue(node.id, def.id);
    await h.settle();
  }
  probe.stop();
  if (process.argv.includes('--json')) {
    console.log(JSON.stringify({ node: node.name, field: def.name, clicks, mode, ...probe.summary() }));
  } else {
    console.log(`${clicks} click(s) on '${def.name}' of '${node.name}' (${mode} mode):`);
    console.log(probe.format());
    console.log('\nStored for this database now:');
    for (const t of await storageUsage(client.engine.dbKey)) {
      console.log(`  ${t.table.padEnd(24)} ${String(t.records).padStart(6)} records ${String(t.bytes).padStart(9)} bytes`);
    }
  }
  h.close();
}

main().catch((e) => {
  console.error(e);
  process.exit(1);
});
