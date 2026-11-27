/**
 * WebKit / iOS Safari-safe IndexedDB storage layer for treenode PWA.
 *
 * CRITICAL WEBKIT INVARIANT:
 * Never `await` any non-IDB promise inside an IDBTransaction! Safari auto-commits
 * transactions on microtask ticks when no IDBRequest is pending. Every helper below
 * executes all IDB requests synchronously inside `tx` and resolves on `tx.oncomplete`.
 */

import type { DbMetaRecord, DbTables, IdMap, LwwMap, SyncOp } from './types';
import { emptyTables } from './types';

const IDB_NAME = 'treenode_pwa_v1';
const IDB_VERSION = 1;

export const STORE_META = 'meta';
export const STORE_DATA = 'data';
export const STORE_OUTBOX = 'outbox';
export const STORE_LWW = 'lww';
export const STORE_IDMAP = 'idmap';
export const STORE_PREFS = 'prefs';

export interface StoredOutboxRecord {
  dbKey: string;
  ops: SyncOp[];
}

export interface StoredDataRecord {
  dbKey: string;
  tables: DbTables;
}

export interface StoredLwwRecord {
  dbKey: string;
  lww: LwwMap;
}

export interface StoredIdMapRecord {
  dbKey: string;
  idMap: IdMap;
}

export interface PrefRecord {
  key: string;
  value: unknown;
}

export interface CachedDbBundle {
  meta: DbMetaRecord;
  tables: DbTables;
  outbox: SyncOp[];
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
    req.onupgradeneeded = () => {
      const db = req.result;
      if (!db.objectStoreNames.contains(STORE_META)) {
        db.createObjectStore(STORE_META, { keyPath: 'dbKey' });
      }
      if (!db.objectStoreNames.contains(STORE_DATA)) {
        db.createObjectStore(STORE_DATA, { keyPath: 'dbKey' });
      }
      if (!db.objectStoreNames.contains(STORE_OUTBOX)) {
        db.createObjectStore(STORE_OUTBOX, { keyPath: 'dbKey' });
      }
      if (!db.objectStoreNames.contains(STORE_LWW)) {
        db.createObjectStore(STORE_LWW, { keyPath: 'dbKey' });
      }
      if (!db.objectStoreNames.contains(STORE_IDMAP)) {
        db.createObjectStore(STORE_IDMAP, { keyPath: 'dbKey' });
      }
      if (!db.objectStoreNames.contains(STORE_PREFS)) {
        db.createObjectStore(STORE_PREFS, { keyPath: 'key' });
      }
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

/** Run synchronous IDB operations inside a single transaction (WebKit-safe). */
async function runTx<T>(
  stores: string | string[],
  mode: IDBTransactionMode,
  fn: (tx: IDBTransaction, setResult: (val: T) => void) => void,
): Promise<T> {
  const db = await openIdb();
  return new Promise<T>((resolve, reject) => {
    const tx = db.transaction(stores, mode);
    let result!: T;
    const setResult = (val: T) => {
      result = val;
    };
    tx.oncomplete = () => resolve(result);
    tx.onerror = () => reject(tx.error ?? new Error('IndexedDB transaction failed'));
    tx.onabort = () => reject(tx.error ?? new Error('IndexedDB transaction aborted'));
    try {
      fn(tx, setResult);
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
  const cid =
    typeof crypto !== 'undefined' && crypto.randomUUID
      ? crypto.randomUUID()
      : `c-${Date.now()}-${Math.random().toString(36).slice(2, 10)}`;
  await setPref('client_id', cid);
  return cid;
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
    ls.setItem(`tn:expanded:${dbKey}`, JSON.stringify(ids));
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
    if (has) ls.setItem(`tn:hasOutbox:${dbKey}`, '1');
    else ls.removeItem(`tn:hasOutbox:${dbKey}`);
  } catch {
    // ignore
  }
}

export async function setOfflineOptIn(dbKey: string, enabled: boolean): Promise<void> {
  const cur = await getOfflineOptIns();
  const next = { ...cur };
  if (enabled) {
    next[dbKey] = true;
    await requestPersistentStorage();
  } else {
    delete next[dbKey];
  }
  setOfflineOptInSync(dbKey, enabled);
  await setPref('offline_opt_in', next);
}

// ---- Database Bundles -------------------------------------------------------

export async function listDbMetas(): Promise<DbMetaRecord[]> {
  return runTx<DbMetaRecord[]>(STORE_META, 'readonly', (tx, set) => {
    const req = tx.objectStore(STORE_META).getAll();
    req.onsuccess = () => set((req.result as DbMetaRecord[]) || []);
  });
}

export async function getDbMeta(dbKey: string): Promise<DbMetaRecord | null> {
  return runTx<DbMetaRecord | null>(STORE_META, 'readonly', (tx, set) => {
    const req = tx.objectStore(STORE_META).get(dbKey);
    req.onsuccess = () => set((req.result as DbMetaRecord | undefined) ?? null);
  });
}

export async function loadDbBundle(dbKey: string): Promise<CachedDbBundle | null> {
  return runTx<CachedDbBundle | null>(
    [STORE_META, STORE_DATA, STORE_OUTBOX, STORE_LWW, STORE_IDMAP],
    'readonly',
    (tx, set) => {
      let meta: DbMetaRecord | undefined;
      let data: StoredDataRecord | undefined;
      let outbox: StoredOutboxRecord | undefined;
      let lww: StoredLwwRecord | undefined;
      let idMap: StoredIdMapRecord | undefined;

      const r1 = tx.objectStore(STORE_META).get(dbKey);
      const r2 = tx.objectStore(STORE_DATA).get(dbKey);
      const r3 = tx.objectStore(STORE_OUTBOX).get(dbKey);
      const r4 = tx.objectStore(STORE_LWW).get(dbKey);
      const r5 = tx.objectStore(STORE_IDMAP).get(dbKey);

      const finalize = () => {
        if (!meta) {
          set(null);
          return;
        }
        set({
          meta,
          tables: data?.tables ?? emptyTables(),
          outbox: outbox?.ops ?? [],
          lww: lww?.lww ?? {},
          idMap: idMap?.idMap ?? {},
        });
      };

      r1.onsuccess = () => { meta = r1.result; };
      r2.onsuccess = () => { data = r2.result; };
      r3.onsuccess = () => { outbox = r3.result; };
      r4.onsuccess = () => { lww = r4.result; };
      r5.onsuccess = () => {
        idMap = r5.result;
        finalize();
      };
    },
  );
}

/** Atomically persist all stores for a database inside one WebKit-safe transaction. */
export async function saveDbBundle(bundle: CachedDbBundle): Promise<void> {
  // Clone plain JSON-safe structures before opening the IDB transaction
  // (also strips Svelte 5 $state proxies which cannot be structured-cloned!)
  const meta = JSON.parse(JSON.stringify(bundle.meta)) as DbMetaRecord;
  const tables = JSON.parse(JSON.stringify(bundle.tables)) as DbTables;
  const ops = JSON.parse(JSON.stringify(bundle.outbox)) as SyncOp[];
  const lww = JSON.parse(JSON.stringify(bundle.lww)) as LwwMap;
  const idMap = JSON.parse(JSON.stringify(bundle.idMap)) as IdMap;

  await runTx<void>(
    [STORE_META, STORE_DATA, STORE_OUTBOX, STORE_LWW, STORE_IDMAP],
    'readwrite',
    (tx) => {
      tx.objectStore(STORE_META).put(meta);
      tx.objectStore(STORE_DATA).put({ dbKey: meta.dbKey, tables });
      tx.objectStore(STORE_OUTBOX).put({ dbKey: meta.dbKey, ops });
      tx.objectStore(STORE_LWW).put({ dbKey: meta.dbKey, lww });
      tx.objectStore(STORE_IDMAP).put({ dbKey: meta.dbKey, idMap });
    },
  );
}

/** Delete all IndexedDB state for a database (used for cache clear or deleting local DB). */
export async function deleteDbBundle(dbKey: string): Promise<void> {
  await runTx<void>(
    [STORE_META, STORE_DATA, STORE_OUTBOX, STORE_LWW, STORE_IDMAP],
    'readwrite',
    (tx) => {
      tx.objectStore(STORE_META).delete(dbKey);
      tx.objectStore(STORE_DATA).delete(dbKey);
      tx.objectStore(STORE_OUTBOX).delete(dbKey);
      tx.objectStore(STORE_LWW).delete(dbKey);
      tx.objectStore(STORE_IDMAP).delete(dbKey);
    },
  );
}

export async function getOutboxCount(dbKey: string): Promise<number> {
  const rec = await runTx<StoredOutboxRecord | undefined>(STORE_OUTBOX, 'readonly', (tx, set) => {
    const req = tx.objectStore(STORE_OUTBOX).get(dbKey);
    req.onsuccess = () => set(req.result as StoredOutboxRecord | undefined);
  });
  return rec?.ops?.length ?? 0;
}

export async function listOutboxCounts(): Promise<Record<string, number>> {
  return runTx<Record<string, number>>(STORE_OUTBOX, 'readonly', (tx, set) => {
    const req = tx.objectStore(STORE_OUTBOX).getAll();
    req.onsuccess = () => {
      const out: Record<string, number> = {};
      for (const r of (req.result as StoredOutboxRecord[]) || []) {
        out[r.dbKey] = r.ops?.length ?? 0;
      }
      set(out);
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
