/**
 * Headless TreenodeClient: the app's editing + storage + sync code in Node,
 * with no browser. IndexedDB is `fake-indexeddb`; the network is Node's fetch
 * against a running treenode-web (or any FetchLike you pass).
 *
 *   import 'fake-indexeddb/auto';            // before anything opens IndexedDB
 *   const h = await openHeadless({ serverUrl: 'http://127.0.0.1:3109', mount: 'work', mode: 'synced' });
 *   const probe = new StorageProbe().start();
 *   await h.client.toggleFieldValue(nodeId, defId);
 *   await h.settle();                        // push + pull until nothing is queued
 *   console.log(probe.format());
 *   h.close();
 *
 * Not imported by the app, so it is not part of the browser bundle.
 */

import { TreenodeClient } from './client';
import { createLocalDb } from './idb';
import type { FetchLike } from './sync';

export interface HeadlessOptions {
  /** e.g. http://127.0.0.1:3109 or http://host/treenode_web (no trailing slash); not needed for local */
  serverUrl?: string;
  /** mount name on the server (the /<name>/ path) */
  mount?: string;
  /** online: no local storage; synced: offline cache in IndexedDB; local: browser-only DB */
  mode: 'online' | 'synced' | 'local';
  /** local mode: title of the new browser-only DB */
  title?: string;
  fetchFn?: FetchLike;
}

export interface Headless {
  client: TreenodeClient;
  /** Sync until the outbox is empty (or `rounds` passes), then save. */
  settle(rounds?: number): Promise<void>;
  close(): void;
}

export async function openHeadless(opts: HeadlessOptions): Promise<Headless> {
  let client: TreenodeClient;
  if (opts.mode === 'local') {
    const meta = await createLocalDb(opts.title ?? 'headless');
    client = new TreenodeClient({ dbKey: meta.dbKey, mode: 'local', apiBase: '' });
  } else {
    if (!opts.serverUrl || !opts.mount) throw new Error('serverUrl and mount are required');
    const base = opts.serverUrl.replace(/\/+$/, '');
    client = new TreenodeClient({
      dbKey: `mount:${opts.mount}`,
      mode: opts.mode,
      apiBase: `${base}/${opts.mount}`,
      fetchFn: opts.fetchFn ?? ((input, init) => fetch(input, init)),
    });
  }
  await client.engine.init();
  await client.engine.flush(); // start measurements from a saved state
  return {
    client,
    async settle(rounds = 10) {
      for (let i = 0; i < rounds; i++) {
        await client.engine.syncNow();
        if (client.engine.outbox.length === 0) break;
      }
      await client.engine.flush(); // write-behind save

    },
    close() {
      client.engine.destroy(); // also saves anything pending
    },
  };
}
