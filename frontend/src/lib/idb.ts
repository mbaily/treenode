/**
 * WebKit / iOS Safari-safe IndexedDB storage layer for treenode PWA.
 *
 * CRITICAL WEBKIT INVARIANT:
 * Never `await` any non-IDB promise inside an IDBTransaction! Safari auto-commits
 * transactions on microtask ticks when no IDBRequest is pending. Every helper below
 * executes all IDB requests synchronously inside `tx` and resolves on `tx.oncomplete`.
 */

import type { DbMetaRecord, DbTables, IdMap, LwwMap, SyncOp, TableName } from './types';
import { emptyTables, TABLE_NAMES, TABLE_PKS } from './types';

const IDB_NAME = 'treenode_pwa_v1';
/**
 * v1: one record per database holding every table (`data`), the whole LWW map
 *     (`lww`), the whole outbox (`outbox`) and the whole id map (`idmap`).
 * v2: tables and LWW entries one record per row in `rows`.
 * v4: node notes in their own [dbKey, '_notes', id] records, so changing a
 *     node (checkbox, rename, move: all touch modified_at) does not rewrite
 *     its notes, which can be large.
 * v3: outbox and id map one record per entry in `rows` too, so queueing or
 *     sending an edit writes one small record (phone flash wear).
 */
const IDB_VERSION = 4;

export const STORE_META = 'meta';
export const STORE_ROWS = 'rows';
export const STORE_PREFS = 'prefs';
/** Old per-database stores, migrated into `rows` and dropped by the upgrade. */
const OLD_STORE_DATA = 'data';
const OLD_STORE_LWW = 'lww';
const OLD_STORE_OUTBOX = 'outbox';
const OLD_STORE_IDMAP = 'idmap';
/**
 * Internal pseudo-tables in `rows` (all keys start with dbKey):
 *   [dbKey, '_lww', entity_key]        -> [ts, writer]
 *   [dbKey, '_outbox', seq]            -> SyncOp   (seq orders the queue)
 *   [dbKey, '_idmap', kind, client_id] -> server id
 */
const LWW_TABLE = '_lww';
/**
 * Meta fields that change during normal use (sync position, temp-id counter,
 * last-synced time) live in the small record [dbKey, '_state'] in `rows`, so a
 * sync rewrites ~90 bytes instead of the whole ~250-byte meta record. Readers
 * overlay it on the meta record (older databases without it still read fine).
 */
const STATE_TABLE = '_state';
/** Node notes, kept out of the node row: [dbKey, '_notes', node_id] -> notes text (non-empty only). */
const NOTES_TABLE = '_notes';

/** A node row as stored: notes moved to their own record (see NOTES_TABLE). */
function splitNotes(row: Record<string, unknown>): [Record<string, unknown>, string] {
  const notes = typeof row.notes === 'string' ? row.notes : '';
  return [notes ? { ...row, notes: '' } : row, notes];
}
type DbState = Pick<DbMetaRecord, 'seq' | 'nextTempId' | 'lastSyncedAt' | 'needFullPull' | 'clock'>;

function stateOf(meta: DbMetaRecord): DbState {
  // needFullPull always present, so it overrides a stale value in the meta record
  return {
    seq: meta.seq, nextTempId: meta.nextTempId, lastSyncedAt: meta.lastSyncedAt, needFullPull: !!meta.needFullPull,
    ...(meta.clock ? { clock: meta.clock } : {}),
  };
}

function withState(meta: DbMetaRecord, state: DbState | undefined): DbMetaRecord {
  return state ? { ...meta, ...state } : meta;
}
const OUTBOX_TABLE = '_outbox';
const IDMAP_TABLE = '_idmap';

export interface PrefRecord {
  key: string;
  value: unknown;
}

export interface CachedDbBundle {
  meta: DbMetaRecord;
  tables: DbTables;
  outbox: SyncOp[];
  /** Stored sequence number of each outbox op (set by loadDbBundle; else index order). */
  outboxSeqs?: number[];
  lww: LwwMap;
  idMap: IdMap;
}

let _dbPromise: Promise<IDBDatabase> | null = null;

export function resetIdbConnectionForTests(): void {
  _dbPromise = null;
}

export function openIdb(): Promise<IDBDatabase> {
  if (_dbPromise) return _dbPromise;
  _dbPromise = new Promise<IDBDatabase>((resolve, reject) => {
    const req = indexedDB.open(IDB_NAME, IDB_VERSION);
    req.onupgradeneeded = (ev) => {
      const db = req.result;
      const upgradeTx = req.transaction!;
      const hadRows = db.objectStoreNames.contains(STORE_ROWS);
      if (!db.objectStoreNames.contains(STORE_META)) db.createObjectStore(STORE_META, { keyPath: 'dbKey' });
      if (!db.objectStoreNames.contains(STORE_PREFS)) db.createObjectStore(STORE_PREFS, { keyPath: 'key' });
      if (!hadRows) {
        // Out-of-line array keys: [dbKey, table, ...primary key values]
        db.createObjectStore(STORE_ROWS);
      }
      // v2-v3 `rows` hold node rows with notes inside: move the notes out (v4).
      if (hadRows && ev.oldVersion < 4) splitStoredNotes(upgradeTx);
      migrateOldStores(db, upgradeTx);
    };
    req.onsuccess = () => {
      const db = req.result;
      db.onversionchange = () => {
        db.close();
        _dbPromise = null;
      };
      resolve(db);
    };
    req.onerror = () => {
      _dbPromise = null;
      reject(req.error ?? new Error('Failed to open IndexedDB'));
    };
  });
  return _dbPromise;
}

/**
 * Split old per-database records (v1 `data`/`lww`, v1-v2 `outbox`/`idmap`)
 * into per-entry records in `rows`, then drop the old stores. Runs inside the
 * versionchange transaction (IDB requests only, no other awaits).
 */
function migrateOldStores(db: IDBDatabase, tx: IDBTransaction): void {
  const rows = tx.objectStore(STORE_ROWS);
  const each = (store: string, fn: (rec: Record<string, unknown> & { dbKey: string }) => void) => {
    if (!db.objectStoreNames.contains(store)) return;
    const cur = tx.objectStore(store).openCursor();
    cur.onsuccess = () => {
      const c = cur.result;
      if (!c) {
        db.deleteObjectStore(store);
        return;
      }
      fn(c.value);
      c.continue();
    };
  };
  each(OLD_STORE_DATA, (rec) => {
    const tables = rec.tables as DbTables | undefined;
    for (const table of TABLE_NAMES) {
      for (const raw of tables?.[table] ?? []) {
        const key = rowKey(rec.dbKey, table, raw as unknown as Record<string, unknown>);
        if (table === 'node') {
          const [row, notes] = splitNotes(raw as unknown as Record<string, unknown>);
          rows.put(row, key);
          if (notes) rows.put(notes, [rec.dbKey, NOTES_TABLE, (raw as { id: number }).id]);
        } else {
          rows.put(raw, key);
        }
      }
    }
  });
  each(OLD_STORE_LWW, (rec) => {
    for (const [k, v] of Object.entries((rec.lww as LwwMap) ?? {})) rows.put(v, [rec.dbKey, LWW_TABLE, k]);
  });
  each(OLD_STORE_OUTBOX, (rec) => {
    ((rec.ops as SyncOp[]) ?? []).forEach((op, i) => rows.put(op, [rec.dbKey, OUTBOX_TABLE, i]));
  });
  each(OLD_STORE_IDMAP, (rec) => {
    for (const [kind, m] of Object.entries((rec.idMap as IdMap) ?? {})) {
      if (!m || typeof m !== 'object') continue;
      for (const [cid, sid] of Object.entries(m)) rows.put(sid, [rec.dbKey, IDMAP_TABLE, kind, cid]);
    }
  });
}

/** v4 upgrade: move notes out of stored node rows into their own records. */
function splitStoredNotes(tx: IDBTransaction): void {
  const rows = tx.objectStore(STORE_ROWS);
  const cur = rows.openCursor();
  cur.onsuccess = () => {
    const c = cur.result;
    if (!c) return;
    const key = c.key as IDBValidKey[];
    if (key[1] === 'node') {
      const [row, notes] = splitNotes(c.value as Record<string, unknown>);
      if (notes) {
        rows.put(notes, [key[0], NOTES_TABLE, key[2]]);
        c.update(row);
      }
    }
    c.continue();
  };
}

function rowKey(dbKey: string, table: TableName, row: Record<string, unknown>): IDBValidKey {
  return [dbKey, table, ...TABLE_PKS[table].map((c) => row[c] as IDBValidKey)];
}

/** All keys [dbKey, ...]: arrays sort after strings and numbers, so [dbKey, []] bounds them. */
function dbRange(dbKey: string): IDBKeyRange {
  return IDBKeyRange.bound([dbKey], [dbKey, []]);
}

function tableRange(dbKey: string, table: string): IDBKeyRange {
  return IDBKeyRange.bound([dbKey, table], [dbKey, table, []]);
}

// ---- Local write statistics (enabled by the server: treenode-web --write-stats) ----
//
// Counts the logical size of everything this app writes to the device's local
// storage: IndexedDB puts/deletes (JSON size of value + key) and localStorage
// writes, and the number of write operations (IndexedDB readwrite transactions
// + localStorage writes). Physical flash writes are larger (browser logs, page
// granularity), so this is a lower bound for comparing behaviour, not a meter.
//
// The total is stored in the `prefs` record `write_stats`, updated inside the
// app's own readwrite transactions (read-modify-write, so tabs add up) so it
// costs no extra commits. Writes made outside a transaction (localStorage) wait
// in memory for the next one, or are flushed when the page is hidden.

export interface WriteStats {
  bytes: number;
  writes: number;
  since: string;
}

const WRITE_STATS_KEY = 'write_stats';
let statsEnabled = false;
let pendingBytes = 0;
let pendingWrites = 0;
let flushHookInstalled = false;

export function enableWriteStats(on: boolean): void {
  statsEnabled = on;
  if (on && !flushHookInstalled && typeof document !== 'undefined') {
    flushHookInstalled = true;
    document.addEventListener('visibilitychange', () => {
      if (document.visibilityState === 'hidden' && pendingWrites > 0) void flushWriteStats();
    });
  }
}

export function writeStatsEnabled(): boolean {
  return statsEnabled;
}

function sizeOf(v: unknown): number {
  try {
    return JSON.stringify(v)?.length ?? 0;
  } catch {
    return 0;
  }
}

/** Record a write made outside an IndexedDB transaction (e.g. localStorage). */
export function noteLocalWrite(bytes: number): void {
  if (!statsEnabled) return;
  pendingBytes += bytes;
  pendingWrites += 1;
}

// ---- Write observers (debugging API: storage_probe.ts) -------------------------

/** One write the app made: a put/delete inside readwrite transaction `tx`, or its commit. */
export interface WriteEvent {
  tx: number;
  kind: 'put' | 'delete' | 'commit' | 'abort';
  store: string;
  /** Record key (for `rows`: [dbKey, table, ...]); for put without a key, the value's keyPath field */
  key: unknown;
  /** Logical size: JSON length of value + key (deletes: key only; ranges: 0) */
  bytes: number;
}

type WriteObserver = (ev: WriteEvent) => void;
const writeObservers = new Set<WriteObserver>();
let nextTxId = 1;

/** Observe every IndexedDB write the app makes. Returns an unsubscribe function. */
export function addWriteObserver(fn: WriteObserver): () => void {
  writeObservers.add(fn);
  return () => writeObservers.delete(fn);
}

function emit(ev: WriteEvent): void {
  for (const fn of writeObservers) {
    try {
      fn(ev);
    } catch {
      // observers must not break writes
    }
  }
}

/** Wrap a readwrite transaction's put/delete calls so their sizes are counted/observed. */
function countTxWrites(tx: IDBTransaction, stores: string[]): void {
  const txId = nextTxId++;
  const objectStore = tx.objectStore.bind(tx);
  tx.objectStore = (name: string) => {
    const store = objectStore(name);
    const put = store.put.bind(store);
    const del = store.delete.bind(store);
    store.put = (value: unknown, key?: IDBValidKey) => {
      const bytes = sizeOf(value) + (key === undefined ? 0 : sizeOf(key));
      if (statsEnabled) pendingBytes += bytes;
      if (writeObservers.size) {
        const v = value as Record<string, unknown> | null;
        emit({ tx: txId, kind: 'put', store: name, key: key ?? v?.dbKey ?? v?.key, bytes });
      }
      return key === undefined ? put(value) : put(value, key);
    };
    store.delete = (key: IDBValidKey | IDBKeyRange) => {
      const bytes = key instanceof IDBKeyRange ? 0 : sizeOf(key);
      if (statsEnabled) pendingBytes += bytes;
      if (writeObservers.size) {
        const k = key instanceof IDBKeyRange ? { range: [key.lower, key.upper] } : key;
        emit({ tx: txId, kind: 'delete', store: name, key: k, bytes });
      }
      return del(key);
    };
    return store;
  };
  if (writeObservers.size) {
    const store = stores.join(',');
    tx.addEventListener('complete', () => emit({ tx: txId, kind: 'commit', store, key: null, bytes: 0 }));
    tx.addEventListener('abort', () => emit({ tx: txId, kind: 'abort', store, key: null, bytes: 0 }));
  }
}

/** Add the pending counts to the stored total, inside tx (which must include prefs). */
function flushStatsInTx(tx: IDBTransaction): void {
  pendingWrites += 1; // this transaction
  const bytes = pendingBytes;
  const writes = pendingWrites;
  pendingBytes = 0;
  pendingWrites = 0;
  const prefs = tx.objectStore(STORE_PREFS);
  const req = prefs.get(WRITE_STATS_KEY);
  req.onsuccess = () => {
    const old = (req.result as PrefRecord | undefined)?.value as WriteStats | undefined;
    const value: WriteStats = {
      bytes: (old?.bytes ?? 0) + bytes,
      writes: (old?.writes ?? 0) + writes,
      since: old?.since ?? new Date().toISOString(),
    };
    // (the wrapped put counts this record's own size into the next flush)
    prefs.put({ key: WRITE_STATS_KEY, value });
  };
  tx.addEventListener('abort', () => {
    pendingBytes += bytes;
    pendingWrites += writes - 1;
  });
}

/** Store pending counts now (used when the page is hidden). */
export async function flushWriteStats(): Promise<void> {
  if (!statsEnabled) return;
  await runTx<void>(STORE_PREFS, 'readwrite', () => {});
}

/** Stored total plus counts not yet stored. */
export async function getWriteStats(): Promise<WriteStats> {
  const rec = await runTx<PrefRecord | undefined>(STORE_PREFS, 'readonly', (tx, set) => {
    const req = tx.objectStore(STORE_PREFS).get(WRITE_STATS_KEY);
    req.onsuccess = () => set(req.result as PrefRecord | undefined);
  });
  const v = rec?.value as WriteStats | undefined;
  return {
    bytes: (v?.bytes ?? 0) + pendingBytes,
    writes: (v?.writes ?? 0) + pendingWrites,
    since: v?.since ?? new Date().toISOString(),
  };
}

export async function resetWriteStats(): Promise<void> {
  pendingBytes = 0;
  pendingWrites = 0;
  const value: WriteStats = { bytes: 0, writes: 0, since: new Date().toISOString() };
  // Plain put (not via runTx) so the reset itself does not count.
  const db = await openIdb();
  await new Promise<void>((resolve, reject) => {
    const tx = db.transaction(STORE_PREFS, 'readwrite');
    tx.objectStore(STORE_PREFS).put({ key: WRITE_STATS_KEY, value });
    tx.oncomplete = () => resolve();
    tx.onerror = () => reject(tx.error);
  });
}

/** Run synchronous IDB operations inside a single transaction (WebKit-safe). */
/**
 * Fault injection for tests (randomized headless tests, debugging API):
 * `abortNextWrites = n` aborts the next n readwrite transactions after their
 * requests are queued, as if the browser had cancelled them.
 */
export const idbFaults = { abortNextWrites: 0 };

async function runTx<T>(
  stores: string | string[],
  mode: IDBTransactionMode,
  fn: (tx: IDBTransaction, setResult: (val: T) => void) => void,
): Promise<T> {
  const db = await openIdb();
  const count = statsEnabled && mode === 'readwrite';
  const track = mode === 'readwrite' && (statsEnabled || writeObservers.size > 0);
  if (count) {
    const list = typeof stores === 'string' ? [stores] : stores;
    if (!list.includes(STORE_PREFS)) stores = [...list, STORE_PREFS];
  }
  return new Promise<T>((resolve, reject) => {
    const tx = db.transaction(stores, mode);
    if (track) countTxWrites(tx, typeof stores === 'string' ? [stores] : stores);
    let result!: T;
    const setResult = (val: T) => {
      result = val;
    };
    tx.oncomplete = () => resolve(result);
    tx.onerror = () => reject(tx.error ?? new Error('IndexedDB transaction failed'));
    tx.onabort = () => reject(tx.error ?? new Error('IndexedDB transaction aborted'));
    try {
      fn(tx, setResult);
      if (count) flushStatsInTx(tx);
      if (mode === 'readwrite' && idbFaults.abortNextWrites > 0) {
        idbFaults.abortNextWrites -= 1;
        tx.abort();
      }
    } catch (err) {
      try {
        tx.abort();
      } catch {
        // ignore abort error
      }
      reject(err);
    }
  });
}

/** Request persistent storage on browsers that support it (mitigates iOS Safari eviction). */
export async function requestPersistentStorage(): Promise<boolean> {
  try {
    if (typeof navigator !== 'undefined' && navigator.storage && navigator.storage.persist) {
      return await navigator.storage.persist();
    }
  } catch {
    // ignore
  }
  return false;
}

// ---- Preferences & Client Identity ------------------------------------------

export async function getPref<T>(key: string, fallback: T): Promise<T> {
  const rec = await runTx<PrefRecord | undefined>(STORE_PREFS, 'readonly', (tx, set) => {
    const req = tx.objectStore(STORE_PREFS).get(key);
    req.onsuccess = () => set(req.result as PrefRecord | undefined);
  });
  return rec ? (rec.value as T) : fallback;
}

export async function setPref(key: string, value: unknown): Promise<void> {
  await runTx<void>(STORE_PREFS, 'readwrite', (tx) => {
    tx.objectStore(STORE_PREFS).put({ key, value });
  });
}

export async function getOrCreateClientId(): Promise<string> {
  const existing = await getPref<string | null>('client_id', null);
  if (existing) return existing;
  // Multiple tabs can start together. Only one may allocate the ID used
  // for server-side deduplication and resolving queued temporary IDs.
  return runTx<string>(STORE_PREFS, 'readwrite', (tx, set) => {
    const prefs = tx.objectStore(STORE_PREFS);
    const req = prefs.get('client_id');
    req.onsuccess = () => {
      if (req.result?.value) return set(req.result.value);
      const cid = typeof crypto !== 'undefined' && crypto.randomUUID
        ? crypto.randomUUID()
        : `c-${Date.now()}-${Math.random().toString(36).slice(2, 10)}`;
      prefs.put({ key: 'client_id', value: cid });
      set(cid);
    };
  });
}

export async function getOfflineOptIns(): Promise<Record<string, boolean>> {
  return getPref<Record<string, boolean>>('offline_opt_in', {});
}

// ---- Synchronous localStorage mirrors (for zero-flicker Frame 1 bootstrap) ---

function safeLS(): Storage | null {
  try {
    return typeof localStorage !== 'undefined' ? localStorage : null;
  } catch {
    return null;
  }
}

export function getExpandedSync(dbKey: string): number[] | null {
  const ls = safeLS();
  if (!ls) return null;
  try {
    const raw = ls.getItem(`tn:expanded:${dbKey}`);
    if (raw === null) return null;
    const parsed = JSON.parse(raw);
    return Array.isArray(parsed) ? parsed : null;
  } catch {
    return null;
  }
}

export function setExpandedSync(dbKey: string, ids: number[]): void {
  const ls = safeLS();
  if (!ls) return;
  try {
    const raw = JSON.stringify(ids);
    ls.setItem(`tn:expanded:${dbKey}`, raw);
    noteLocalWrite(`tn:expanded:${dbKey}`.length + raw.length);
  } catch {
    // ignore quota / private mode
  }
}

export function getOfflineOptInSync(dbKey: string): boolean {
  const ls = safeLS();
  if (!ls) return false;
  try {
    return ls.getItem(`tn:optIn:${dbKey}`) === '1';
  } catch {
    return false;
  }
}

export function setOfflineOptInSync(dbKey: string, enabled: boolean): void {
  const ls = safeLS();
  if (!ls) return;
  try {
    if (enabled) ls.setItem(`tn:optIn:${dbKey}`, '1');
    else ls.removeItem(`tn:optIn:${dbKey}`);
    noteLocalWrite(`tn:optIn:${dbKey}`.length + 1);
  } catch {
    // ignore
  }
}

export function hasOutboxSync(dbKey: string): boolean {
  const ls = safeLS();
  if (!ls) return false;
  try {
    return ls.getItem(`tn:hasOutbox:${dbKey}`) === '1';
  } catch {
    return false;
  }
}

export function setHasOutboxSync(dbKey: string, has: boolean): void {
  const ls = safeLS();
  if (!ls) return;
  try {
    // Called on every save: skip no-op writes (storage wear on phones).
    const key = `tn:hasOutbox:${dbKey}`;
    if (has === (ls.getItem(key) === '1')) return;
    if (has) ls.setItem(key, '1');
    else ls.removeItem(key);
    noteLocalWrite(key.length + 1);
  } catch {
    // ignore
  }
}

/** Change cache and preference together. Return pending IDs without changing
 * either if clearing would discard edits the user hasn't confirmed. */
export async function setMountCache(
  dbKey: string,
  snapshot: CachedDbBundle | null,
  discard: string[] = [],
): Promise<string[]> {
  if (snapshot) await requestPersistentStorage();
  const plan = snapshot ? planDbWrite(snapshot, null).plan : null;
  const pending = await runTx<string[]>([STORE_META, STORE_ROWS, STORE_PREFS], 'readwrite', (tx, set) => {
    const prefs = tx.objectStore(STORE_PREFS);
    const rows = tx.objectStore(STORE_ROWS);
    const opt = prefs.get('offline_opt_in');
    const queued = rows.getAll(tableRange(dbKey, OUTBOX_TABLE));
    queued.onsuccess = () => {
      const ids = (queued.result as SyncOp[]).map((op) => op.op_id);
      const approved = new Set(discard);
      if (ids.some((id) => !approved.has(id))) return set(ids);
      const next = { ...opt.result?.value };
      if (plan) {
        next[dbKey] = true;
        writePlan(tx, plan);
      } else {
        delete next[dbKey];
        tx.objectStore(STORE_META).delete(dbKey);
        rows.delete(dbRange(dbKey));
      }
      prefs.put({ key: 'offline_opt_in', value: next });
      set([]);
    };
  });
  if (!pending.length) {
    setOfflineOptInSync(dbKey, !!snapshot);
    setHasOutboxSync(dbKey, false);
    if (!snapshot && typeof BroadcastChannel !== 'undefined') {
      try {
        const ch = new BroadcastChannel(`treenode-sync:${dbKey}`);
        ch.postMessage({ kind: 'cache-cleared', dbKey });
        ch.close();
      } catch {
        // ignore closed / unsupported channel
      }
    }
  }
  return pending;
}

// ---- Database Bundles -------------------------------------------------------

export async function listDbMetas(): Promise<DbMetaRecord[]> {
  return runTx<DbMetaRecord[]>([STORE_META, STORE_ROWS], 'readonly', (tx, set) => {
    const req = tx.objectStore(STORE_META).getAll();
    req.onsuccess = () => {
      const metas = (req.result as DbMetaRecord[]) || [];
      const out = [...metas];
      set(out);
      metas.forEach((m, i) => {
        const st = tx.objectStore(STORE_ROWS).get([m.dbKey, STATE_TABLE]);
        st.onsuccess = () => { out[i] = withState(m, st.result as DbState | undefined); };
      });
    };
  });
}

export async function getDbMeta(dbKey: string): Promise<DbMetaRecord | null> {
  return runTx<DbMetaRecord | null>([STORE_META, STORE_ROWS], 'readonly', (tx, set) => {
    const req = tx.objectStore(STORE_META).get(dbKey);
    const st = tx.objectStore(STORE_ROWS).get([dbKey, STATE_TABLE]);
    st.onsuccess = () => {
      const m = req.result as DbMetaRecord | undefined;
      set(m ? withState(m, st.result as DbState | undefined) : null);
    };
  });
}

export async function loadDbBundle(dbKey: string): Promise<CachedDbBundle | null> {
  return runTx<CachedDbBundle | null>([STORE_META, STORE_ROWS], 'readonly', (tx, set) => {
    let meta: DbMetaRecord | undefined;
    const tables = emptyTables();
    const lww: LwwMap = {};
    const idMap: IdMap = {};
    const outbox: SyncOp[] = [];
    const outboxSeqs: number[] = [];

    // Requests in one transaction complete in order: the last one finalizes.
    const rm = tx.objectStore(STORE_META).get(dbKey);
    rm.onsuccess = () => { meta = rm.result; };
    const rows = tx.objectStore(STORE_ROWS);
    const rs = rows.get([dbKey, STATE_TABLE]);
    rs.onsuccess = () => {
      if (meta) meta = withState(meta, rs.result as DbState | undefined);
    };
    for (const table of TABLE_NAMES) {
      const r = rows.getAll(tableRange(dbKey, table));
      r.onsuccess = () => { (tables as unknown as Record<string, unknown[]>)[table] = r.result; };
    }
    /** Pseudo-table records with their keys (key suffix after [dbKey, table]). */
    const keyed = (table: string, fn: (key: IDBValidKey[], value: unknown) => void, last = false) => {
      const rk = rows.getAllKeys(tableRange(dbKey, table));
      const rv = rows.getAll(tableRange(dbKey, table));
      rv.onsuccess = () => {
        const keys = rk.result as IDBValidKey[][];
        (rv.result as unknown[]).forEach((v, i) => fn(keys[i].slice(2), v));
        if (last) set(meta ? { meta, tables, outbox, outboxSeqs, lww, idMap } : null);
      };
    };
    let nodeById: Map<unknown, { notes: string }> | null = null;
    keyed(NOTES_TABLE, ([id], v) => {
      nodeById ??= new Map(tables.node.map((r) => [r.id, r]));
      const n = nodeById.get(id);
      if (n) n.notes = v as string;
    });
    keyed(LWW_TABLE, ([k], v) => { lww[k as string] = v as [string, string]; });
    keyed(IDMAP_TABLE, ([kind, cid], v) => {
      // Older servers could include permanent IDs in the remapping.
      if (Number(cid) >= 0) return;
      (idMap[kind as string] ??= {})[cid as string] = v as number;
    });
    keyed(
      OUTBOX_TABLE,
      ([seq], v) => {
        outboxSeqs.push(seq as number);
        outbox.push(v as SyncOp);
      },
      true,
    );
  });
}

// ---- Incremental (per-entry) saving ------------------------------------------

/**
 * What was last written for one database: a fingerprint (JSON text) of every
 * record in `rows` (table rows, LWW, outbox and id-map entries) and of meta.
 * Saving compares the in-memory bundle against this and writes only what differs.
 */
export interface SavedState {
  /** JSON.stringify(key after dbKey, e.g. ['node', 42]) -> JSON.stringify(value) */
  entries: Map<string, string>;
  /** outbox op_id -> its stored sequence number */
  outboxSeq: Map<string, number>;
  /** JSON of the meta record without its _state fields */
  meta: string;
  /** JSON of the _state record without lastSyncedAt (see META_STAMP_INTERVAL_MS) */
  state: string;
  /** lastSyncedAt as stored */
  syncedAt: string | null;
}

/**
 * Sync polls run every 1.5s and each one bumps meta.lastSyncedAt. Writing that
 * alone would commit an IndexedDB transaction per poll (flash wear on phones),
 * so a lastSyncedAt-only change is stored at most this often. It is only shown
 * as "Synced N min ago" on the databases page.
 */
export const META_STAMP_INTERVAL_MS = 5 * 60 * 1000;

function metaFingerprint(meta: DbMetaRecord): string {
  return JSON.stringify({ ...meta, seq: null, nextTempId: null, lastSyncedAt: null, needFullPull: null, clock: null });
}

function stateFingerprint(meta: DbMetaRecord): string {
  return JSON.stringify([meta.seq, meta.nextTempId, !!meta.needFullPull, meta.clock ?? '']);
}

export interface DbWritePlan {
  /** New outbox entries may have to move if another tab appended first. */
  append?: { first: number; next: SavedState };
  /** Protect earlier entries from stale acknowledgements after a slot is reused. */
  queueOwners?: Map<number, string>;
  dbKey: string;
  /** Delete everything stored for this database first (no baseline to diff against). */
  replace: boolean;
  puts: [IDBValidKey, unknown][];
  deletes: IDBValidKey[];
  meta: DbMetaRecord | null;
  state: DbState | null;
  /** Any rows/LWW/outbox/id-map record changed (meta/state-only saves don't make other tabs reload). */
  dataChanged: boolean;
  /** When set, abort the write without mutating IDB if another tab has queued entries in `_outbox`. */
  requireEmptyOutbox?: boolean;
}

function fingerprints(bundle: CachedDbBundle, outboxSeq: Map<string, number>): Map<string, string> {
  const out = new Map<string, string>();
  for (const table of TABLE_NAMES) {
    const pk = TABLE_PKS[table];
    for (const raw of bundle.tables[table] as unknown as Record<string, unknown>[]) {
      const key = [table, ...pk.map((c) => raw[c])];
      if (table === 'node') {
        const [row, notes] = splitNotes(raw);
        out.set(JSON.stringify(key), JSON.stringify(row));
        if (notes) out.set(JSON.stringify([NOTES_TABLE, raw.id]), JSON.stringify(notes));
      } else {
        out.set(JSON.stringify(key), JSON.stringify(raw));
      }
    }
  }
  for (const [k, v] of Object.entries(bundle.lww)) out.set(JSON.stringify([LWW_TABLE, k]), JSON.stringify(v));
  for (const [kind, m] of Object.entries(bundle.idMap)) {
    for (const [cid, sid] of Object.entries(m ?? {})) {
      out.set(JSON.stringify([IDMAP_TABLE, kind, cid]), JSON.stringify(sid));
    }
  }
  for (const op of bundle.outbox) {
    out.set(JSON.stringify([OUTBOX_TABLE, outboxSeq.get(op.op_id)]), JSON.stringify(op));
  }
  return out;
}

/**
 * Sequence numbers for the outbox: ops already stored keep theirs, new ops
 * (always appended at the end) get numbers after every stored one, so key
 * order is queue order.
 */
function assignOutboxSeqs(bundle: CachedDbBundle, prev: SavedState | null): Map<string, number> {
  const out = new Map<string, number>();
  if (!prev) {
    bundle.outbox.forEach((op, i) => out.set(op.op_id, bundle.outboxSeqs?.[i] ?? i));
    return out;
  }
  let next = 0;
  for (const s of prev.outboxSeq.values()) next = Math.max(next, s + 1);
  for (const op of bundle.outbox) out.set(op.op_id, prev.outboxSeq.get(op.op_id) ?? next++);
  return out;
}

/** The SavedState matching a bundle exactly as it is stored (e.g. just loaded). */
export function savedStateOf(bundle: CachedDbBundle): SavedState {
  const outboxSeq = assignOutboxSeqs(bundle, null);
  return {
    entries: fingerprints(bundle, outboxSeq),
    outboxSeq,
    meta: metaFingerprint(bundle.meta),
    state: stateFingerprint(bundle.meta),
    syncedAt: bundle.meta.lastSyncedAt,
  };
}

/**
 * Compare bundle with what was last saved (prev) and plan the minimal write.
 * prev null: replace everything stored for the database. Values are re-parsed
 * from their JSON fingerprints, which yields plain objects (Svelte 5 $state
 * proxies cannot be structured-cloned into IndexedDB).
 */
export function planDbWrite(
  bundle: CachedDbBundle,
  prev: SavedState | null,
): { plan: DbWritePlan; next: SavedState } {
  const dbKey = bundle.meta.dbKey;
  const outboxSeq = assignOutboxSeqs(bundle, prev);
  const next: SavedState = {
    entries: fingerprints(bundle, outboxSeq),
    outboxSeq,
    meta: metaFingerprint(bundle.meta),
    state: stateFingerprint(bundle.meta),
    syncedAt: bundle.meta.lastSyncedAt,
  };
  const puts: [IDBValidKey, unknown][] = [];
  const deletes: IDBValidKey[] = [];
  for (const [k, json] of next.entries) {
    if (prev?.entries.get(k) !== json) puts.push([[dbKey, ...(JSON.parse(k) as IDBValidKey[])], JSON.parse(json)]);
  }
  if (prev) {
    for (const k of prev.entries.keys()) {
      if (!next.entries.has(k)) deletes.push([dbKey, ...(JSON.parse(k) as IDBValidKey[])]);
    }
  }
  // The full meta record only when a static field changed (title, ...); the
  // small _state record when seq/nextTempId changed or lastSyncedAt is due.
  const writeMeta = !prev || prev.meta !== next.meta;
  let writeState = !prev || prev.state !== next.state;
  if (!writeState && prev && next.syncedAt !== prev.syncedAt) {
    const age = Date.parse(next.syncedAt ?? '') - Date.parse(prev.syncedAt ?? '');
    writeState = prev.syncedAt === null || !(age < META_STAMP_INTERVAL_MS);
  }
  if (!writeState && prev) next.syncedAt = prev.syncedAt; // storage keeps the older stamp
  const plan: DbWritePlan = {
    dbKey,
    replace: prev === null,
    puts,
    deletes,
    meta: writeMeta ? (JSON.parse(JSON.stringify(bundle.meta)) as DbMetaRecord) : null,
    state: writeState ? (JSON.parse(JSON.stringify(stateOf(bundle.meta))) as DbState) : null,
    dataChanged: prev === null || puts.length > 0 || deletes.length > 0,
  };
  if (prev) {
    if (prev.outboxSeq.size && plan.dataChanged) {
      plan.queueOwners = new Map();
      for (const [id, seq] of prev.outboxSeq) plan.queueOwners.set(seq, id);
    }
    const firstNew = bundle.outbox.find((op) => !prev.outboxSeq.has(op.op_id));
    if (firstNew) plan.append = { first: outboxSeq.get(firstNew.op_id)!, next };
  }
  return { plan, next };
}

export function planIsEmpty(plan: DbWritePlan): boolean {
  return !plan.dataChanged && plan.meta === null && plan.state === null;
}

/** Apply a write plan atomically in one WebKit-safe transaction. Returns false if skipped by `requireEmptyOutbox`. */
export async function applyDbWrite(plan: DbWritePlan): Promise<boolean> {
  if (planIsEmpty(plan)) return true;
  return runTx<boolean>([STORE_META, STORE_ROWS], 'readwrite', (tx, set) => {
    const append = plan.append;
    if (plan.requireEmptyOutbox) {
      const rows = tx.objectStore(STORE_ROWS);
      const countReq = rows.count(tableRange(plan.dbKey, OUTBOX_TABLE));
      countReq.onsuccess = () => {
        if (countReq.result > 0) {
          set(false);
          return;
        }
        writePlan(tx, plan, rows);
        set(true);
      };
      return;
    }
    if (!append) {
      writePlan(tx, plan);
      set(true);
      return;
    }
    // Allocate queue positions inside the same write transaction as the rows.
    // A second tab may have appended since we last loaded this database.
    const rows = tx.objectStore(STORE_ROWS);
    const tail = rows.openKeyCursor(tableRange(plan.dbKey, OUTBOX_TABLE), 'prev');
    tail.onsuccess = () => {
      const last = tail.result ? Number((tail.result.key as IDBValidKey[])[2]) : -1;
      if (last >= append.first) {
        const offset = last + 1 - append.first;
        // Descending order prevents overwriting a fingerprint we still need.
        for (let i = plan.puts.length - 1; i >= 0; i--) {
          const [key, op] = plan.puts[i];
          if (!Array.isArray(key) || key[1] !== OUTBOX_TABLE || Number(key[2]) < append.first) continue;
          const old = JSON.stringify(key.slice(1));
          key[2] = Number(key[2]) + offset;
          append.next.outboxSeq.set((op as SyncOp).op_id, key[2]);
          append.next.entries.set(JSON.stringify(key.slice(1)), append.next.entries.get(old)!);
          append.next.entries.delete(old);
        }
      }
      writePlan(tx, plan, rows);
      set(true);
    };
  });
}

function writePlan(tx: IDBTransaction, plan: DbWritePlan, rows = tx.objectStore(STORE_ROWS)): void {
  function write(key: IDBValidKey, value?: unknown) {
    const owner = Array.isArray(key) && key[1] === OUTBOX_TABLE
      ? plan.queueOwners?.get(Number(key[2])) : undefined;
    const apply = () => value === undefined ? rows.delete(key) : rows.put(value, key);
    if (!owner) return apply();
    // Another tab may have pushed this op, emptied the queue and started a new one.
    const current = rows.get(key);
    current.onsuccess = () => {
      if (current.result?.op_id === owner) apply();
    };
  }
  if (plan.replace) rows.delete(dbRange(plan.dbKey));
  for (const k of plan.deletes) write(k);
  for (const [k, v] of plan.puts) write(k, v);
  if (plan.state) rows.put(plan.state, [plan.dbKey, STATE_TABLE]);
  if (plan.meta) tx.objectStore(STORE_META).put(plan.meta);
}

/** Replace everything stored for a database with this bundle (one transaction). */
export async function saveDbBundle(bundle: CachedDbBundle): Promise<void> {
  await applyDbWrite(planDbWrite({ ...bundle, outboxSeqs: undefined }, null).plan);
}

/** Delete all IndexedDB state for a database (used for cache clear or deleting local DB). */
export async function deleteDbBundle(dbKey: string): Promise<void> {
  await runTx<void>([STORE_META, STORE_ROWS], 'readwrite', (tx) => {
    tx.objectStore(STORE_META).delete(dbKey);
    tx.objectStore(STORE_ROWS).delete(dbRange(dbKey));
  });
}

export async function getOutboxCount(dbKey: string): Promise<number> {
  return runTx<number>(STORE_ROWS, 'readonly', (tx, set) => {
    const req = tx.objectStore(STORE_ROWS).count(tableRange(dbKey, OUTBOX_TABLE));
    req.onsuccess = () => set(req.result);
  });
}

/** Pending outbox op count per database that has any. */
export async function listOutboxCounts(): Promise<Record<string, number>> {
  return runTx<Record<string, number>>([STORE_META, STORE_ROWS], 'readonly', (tx, set) => {
    const out: Record<string, number> = {};
    set(out);
    const keys = tx.objectStore(STORE_META).getAllKeys();
    keys.onsuccess = () => {
      for (const dbKey of keys.result as string[]) {
        const c = tx.objectStore(STORE_ROWS).count(tableRange(dbKey, OUTBOX_TABLE));
        c.onsuccess = () => {
          if (c.result > 0) out[dbKey] = c.result;
        };
      }
    };
  });
}

/** What is stored for one database, per table (logical JSON sizes). */
export async function storageUsage(
  dbKey: string,
): Promise<{ table: string; records: number; bytes: number }[]> {
  return runTx([STORE_META, STORE_ROWS], 'readonly', (tx, set) => {
    const out = new Map<string, { table: string; records: number; bytes: number }>();
    const add = (table: string, bytes: number) => {
      const e = out.get(table) ?? { table, records: 0, bytes: 0 };
      e.records += 1;
      e.bytes += bytes;
      out.set(table, e);
    };
    const rm = tx.objectStore(STORE_META).get(dbKey);
    rm.onsuccess = () => {
      if (rm.result) add('meta', sizeOf(rm.result));
    };
    const rows = tx.objectStore(STORE_ROWS);
    const rk = rows.getAllKeys(dbRange(dbKey));
    const rv = rows.getAll(dbRange(dbKey));
    rv.onsuccess = () => {
      const keys = rk.result as IDBValidKey[][];
      (rv.result as unknown[]).forEach((v, i) => add(String(keys[i][1]), sizeOf(v) + sizeOf(keys[i])));
      set([...out.values()].sort((a, b) => b.bytes - a.bytes));
    };
  });
}

/** Create a fresh standalone browser-only IndexedDB database. */
export async function createLocalDb(title: string, defaultCurrency = 'AUD'): Promise<DbMetaRecord> {
  const cleanTitle = title.trim();
  if (!cleanTitle) throw new Error('Database name cannot be empty');
  const localId =
    typeof crypto !== 'undefined' && crypto.randomUUID
      ? crypto.randomUUID().slice(0, 12)
      : `loc-${Date.now().toString(36)}`;
  const now = new Date().toISOString();
  const meta: DbMetaRecord = {
    dbKey: `local:${localId}`,
    kind: 'local',
    localId,
    title: cleanTitle,
    fileUuid:
      typeof crypto !== 'undefined' && crypto.randomUUID
        ? crypto.randomUUID()
        : `uuid-${localId}`,
    seq: 0,
    readonly: false,
    defaultCurrency,
    lastSyncedAt: null,
    createdAt: now,
    nextTempId: 2, // local DBs use positive IDs directly (type 1 = Node)
  };
  await requestPersistentStorage();
  await saveDbBundle({
    meta,
    tables: emptyTables(),
    outbox: [],
    lww: {},
    idMap: {},
  });
  return meta;
}
