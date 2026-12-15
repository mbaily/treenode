/**
 * Headless TreenodeClient: the app's editing + storage + sync code in Node,
 * with no browser. IndexedDB is `fake-indexeddb`; the network is Node's fetch
 * against a running treenode-web (or any FetchLike you pass), through a
 * NetworkSim that can simulate being offline and failing requests.
 *
 *   import 'fake-indexeddb/auto';            // before anything opens IndexedDB
 *   const h = await openHeadless({ serverUrl: 'http://127.0.0.1:3109', mount: 'work', mode: 'synced' });
 *   const probe = new StorageProbe().start();
 *   await h.client.toggleFieldValue(nodeId, defId);
 *   await h.settle();                        // push + pull until nothing is queued, then save
 *   console.log(probe.format());
 *   h.net.offline = true;                    // edits now queue and are saved locally
 *   await h.reopen();                        // like reloading the app: reload from IndexedDB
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
  /** SyncEngine write-behind delay (default: the app's) */
  persistDelayMs?: number;
}

/**
 * Network simulation in front of fetch. `offline`: every request fails like a
 * dropped connection. `failNext`: the next n requests fail that way.
 * `pushLostReply`: the next push reaches the server but its reply is lost
 * (the client must not apply the op twice). `serverErrorNext`: the next n
 * requests get HTTP 503.
 */
export class NetworkSim {
  offline = false;
  failNext = 0;
  pushLostReply = 0;
  serverErrorNext = 0;
  requests = 0;
  bytesSent = 0;
  bytesReceived = 0;

  constructor(private readonly inner: FetchLike) {}

  readonly fetch: FetchLike = async (input, init) => {
    this.requests += 1;
    if (this.offline) throw new TypeError('network offline (simulated)');
    if (this.failNext > 0) {
      this.failNext -= 1;
      throw new TypeError('network error (simulated)');
    }
    if (this.serverErrorNext > 0) {
      this.serverErrorNext -= 1;
      return new Response('service unavailable (simulated)', { status: 503 });
    }
    const body = typeof init?.body === 'string' ? init.body : '';
    this.bytesSent += new TextEncoder().encode(body).byteLength;
    const resp = await this.inner(input, init);
    if (this.pushLostReply > 0 && String(input).endsWith('/api/sync/push')) {
      this.pushLostReply -= 1;
      await resp.text();
      throw new TypeError('connection dropped after the server applied the push (simulated)');
    }
    // Preserve the original bytes, including invalid UTF-8, for the real decoder.
    const bytes = await resp.arrayBuffer();
    this.bytesReceived += bytes.byteLength;
    return new Response(bytes, { status: resp.status, headers: resp.headers });
  };
}

export interface Headless {
  readonly client: TreenodeClient;
  readonly net: NetworkSim;
  /** Sync until the outbox is empty (or `rounds` passes), then save. */
  settle(rounds?: number): Promise<void>;
  /**
   * Like reloading the app: drop the client (saving pending changes unless
   * `save: false`, which simulates the page closing before a deferred save),
   * then open the database again from IndexedDB.
   */
  reopen(opts?: { save?: boolean }): Promise<TreenodeClient>;
  close(): void;
}

export async function openHeadless(opts: HeadlessOptions): Promise<Headless> {
  let make: () => TreenodeClient;
  const net = new NetworkSim(opts.fetchFn ?? ((input, init) => fetch(input, init)));
  if (opts.mode === 'local') {
    const meta = await createLocalDb(opts.title ?? 'headless');
    make = () => new TreenodeClient({ dbKey: meta.dbKey, mode: 'local', apiBase: '', persistDelayMs: opts.persistDelayMs });
  } else {
    if (!opts.serverUrl || !opts.mount) throw new Error('serverUrl and mount are required');
    const base = opts.serverUrl.replace(/\/+$/, '');
    const mount = opts.mount;
    const mode = opts.mode;
    make = () =>
      new TreenodeClient({
        dbKey: `mount:${mount}`,
        mode,
        apiBase: `${base}/${mount}`,
        fetchFn: net.fetch,
        persistDelayMs: opts.persistDelayMs,
      });
  }
  let client = make();
  await client.engine.init();
  await client.engine.flush(); // start measurements from a saved state
  return {
    get client() {
      return client;
    },
    net,
    async settle(rounds = 10) {
      for (let i = 0; i < rounds; i++) {
        await client.engine.syncNow();
        if (client.engine.outbox.length === 0) break;
      }
      await client.engine.flush(); // write-behind save
    },
    async reopen({ save = true } = {}) {
      if (save) await client.engine.flush();
      else client.engine.dropPendingSave();
      client.engine.destroy();
      client = make();
      await client.engine.init();
      return client;
    },
    close() {
      client.engine.destroy(); // also saves anything pending
    },
  };
}
