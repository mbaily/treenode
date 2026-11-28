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
 * v1: one record per database holding every table (`data`) and the whole LWW map (`lww`).
 * v2: one record per row in `rows`, so an edit writes only the rows it changed.
 */
const IDB_VERSION = 2;

export const STORE_META = 'meta';
export const STORE_ROWS = 'rows';
export const STORE_OUTBOX = 'outbox';
export const STORE_IDMAP = 'idmap';
export const STORE_PREFS = 'prefs';
/** v1-only stores, migrated into `rows` and dropped by the v2 upgrade. */
const STORE_DATA_V1 = 'data';
const STORE_LWW_V1 = 'lww';
/** Pseudo-table name for LWW entries in `rows`: key [dbKey, '_lww', entity_key]. */
const LWW_TABLE = '_lww';

export interface StoredOutboxRecord {
  dbKey: string;
  ops: SyncOp[];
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
      const upgradeTx = req.transaction!;
      for (const [name, keyPath] of [
        [STORE_META, 'dbKey'],
        [STORE_OUTBOX, 'dbKey'],
        [STORE_IDMAP, 'dbKey'],
        [STORE_PREFS, 'key'],
      ] as const) {
        if (!db.objectStoreNames.contains(name)) db.createObjectStore(name, { keyPath });
      }
      if (!db.objectStoreNames.contains(STORE_ROWS)) {
        // Out-of-line array keys: [dbKey, table, ...primary key values]
        db.createObjectStore(STORE_ROWS);
      }
      migrateV1Stores(db, upgradeTx);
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
 * Split v1 per-database records into per-row records, then drop the v1 stores.
 * Runs inside the versionchange transaction (IDB requests only, no other awaits).
 */
function migrateV1Stores(db: IDBDatabase, tx: IDBTransaction): void {
  const rows = tx.objectStore(STORE_ROWS);
  if (db.objectStoreNames.contains(STORE_DATA_V1)) {
    const cur = tx.objectStore(STORE_DATA_V1).openCursor();
    cur.onsuccess = () => {
      const c = cur.result;
      if (!c) {
        db.deleteObjectStore(STORE_DATA_V1);
        return;
      }
      const rec = c.value as { dbKey: string; tables: DbTables };
      for (const table of TABLE_NAMES) {
        for (const row of rec.tables?.[table] ?? []) {
          rows.put(row, rowKey(rec.dbKey, table, row as unknown as Record<string, unknown>));
        }
      }
      c.continue();
    };
  }
  if (db.objectStoreNames.contains(STORE_LWW_V1)) {
    const cur = tx.objectStore(STORE_LWW_V1).openCursor();
    cur.onsuccess = () => {
      const c = cur.result;
      if (!c) {
        db.deleteObjectStore(STORE_LWW_V1);
        return;
      }
      const rec = c.value as { dbKey: string; lww: LwwMap };
      for (const [k, v] of Object.entries(rec.lww ?? {})) rows.put(v, [rec.dbKey, LWW_TABLE, k]);
      c.continue();
    };
  }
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
    // Called on every save: skip no-op writes (storage wear on phones).
    const key = `tn:hasOutbox:${dbKey}`;
    if (has === (ls.getItem(key) === '1')) return;
    if (has) ls.setItem(key, '1');
    else ls.removeItem(key);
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
    [STORE_META, STORE_ROWS, STORE_OUTBOX, STORE_IDMAP],
    'readonly',
    (tx, set) => {
      let meta: DbMetaRecord | undefined;
      let outbox: StoredOutboxRecord | undefined;
      let idMap: StoredIdMapRecord | undefined;
      const tables = emptyTables();
      const lww: LwwMap = {};

      // Requests in one transaction complete in order: the last one finalizes.
      const rm = tx.objectStore(STORE_META).get(dbKey);
      rm.onsuccess = () => { meta = rm.result; };
      const rows = tx.objectStore(STORE_ROWS);
      for (const table of TABLE_NAMES) {
        const r = rows.getAll(tableRange(dbKey, table));
        r.onsuccess = () => { (tables as unknown as Record<string, unknown[]>)[table] = r.result; };
      }
      const rk = rows.getAllKeys(tableRange(dbKey, LWW_TABLE));
      const rv = rows.getAll(tableRange(dbKey, LWW_TABLE));
      rv.onsuccess = () => {
        const keys = rk.result as IDBValidKey[][];
        (rv.result as [string, string][]).forEach((v, i) => { lww[keys[i][2] as string] = v; });
      };
      const ro = tx.objectStore(STORE_OUTBOX).get(dbKey);
      ro.onsuccess = () => { outbox = ro.result; };
      const ri = tx.objectStore(STORE_IDMAP).get(dbKey);
      ri.onsuccess = () => {
        idMap = ri.result;
        set(meta ? { meta, tables, outbox: outbox?.ops ?? [], lww, idMap: idMap?.idMap ?? {} } : null);
      };
    },
  );
}

// ---- Incremental (per-row) saving --------------------------------------------

/**
 * What was last written for one database: a fingerprint (JSON text) per row,
 * per LWW entry, and for the small single-record stores. Saving compares the
 * in-memory bundle against this and writes only what differs.
 */
export interface SavedState {
  /** JSON.stringify([table, ...pk]) -> JSON.stringify(row) */
  rows: Map<string, string>;
  /** entity_key -> JSON.stringify([ts, writer]) */
  lww: Map<string, string>;
  /** JSON of the meta record without lastSyncedAt (see META_STAMP_INTERVAL_MS) */
  meta: string;
  /** lastSyncedAt as stored */
  syncedAt: string | null;
  outbox: string;
  idMap: string;
}

/**
 * Sync polls run every 1.5s and each one bumps meta.lastSyncedAt. Writing that
 * alone would commit an IndexedDB transaction per poll (flash wear on phones),
 * so a lastSyncedAt-only change is stored at most this often. It is only shown
 * as "Synced N min ago" on the databases page.
 */
export const META_STAMP_INTERVAL_MS = 5 * 60 * 1000;

function metaFingerprint(meta: DbMetaRecord): string {
  return JSON.stringify({ ...meta, lastSyncedAt: null });
}

export interface DbWritePlan {
  dbKey: string;
  /** Delete every stored row of this database first (no baseline to diff against). */
  replace: boolean;
  puts: [IDBValidKey, unknown][];
  deletes: IDBValidKey[];
  meta: DbMetaRecord | null;
  outbox: SyncOp[] | null;
  idMap: IdMap | null;
  /** Rows, LWW, outbox or id map changed (meta-only saves don't need other tabs to reload). */
  dataChanged: boolean;
}

function rowFingerprints(tables: DbTables): Map<string, string> {
  const out = new Map<string, string>();
  for (const table of TABLE_NAMES) {
    const pk = TABLE_PKS[table];
    for (const row of tables[table] as unknown as Record<string, unknown>[]) {
      out.set(JSON.stringify([table, ...pk.map((c) => row[c])]), JSON.stringify(row));
    }
  }
  return out;
}

function lwwFingerprints(lww: LwwMap): Map<string, string> {
  const out = new Map<string, string>();
  for (const [k, v] of Object.entries(lww)) out.set(k, JSON.stringify(v));
  return out;
}

/** The SavedState matching a bundle exactly as it is stored (e.g. just loaded). */
export function savedStateOf(bundle: CachedDbBundle): SavedState {
  return {
    rows: rowFingerprints(bundle.tables),
    lww: lwwFingerprints(bundle.lww),
    meta: metaFingerprint(bundle.meta),
    syncedAt: bundle.meta.lastSyncedAt,
    outbox: JSON.stringify(bundle.outbox),
    idMap: JSON.stringify(bundle.idMap),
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
  const next = savedStateOf(bundle);
  const puts: [IDBValidKey, unknown][] = [];
  const deletes: IDBValidKey[] = [];
  for (const [k, json] of next.rows) {
    if (prev?.rows.get(k) !== json) puts.push([[dbKey, ...(JSON.parse(k) as IDBValidKey[])], JSON.parse(json)]);
  }
  for (const [k, json] of next.lww) {
    if (prev?.lww.get(k) !== json) puts.push([[dbKey, LWW_TABLE, k], JSON.parse(json)]);
  }
  if (prev) {
    for (const k of prev.rows.keys()) {
      if (!next.rows.has(k)) deletes.push([dbKey, ...(JSON.parse(k) as IDBValidKey[])]);
    }
    for (const k of prev.lww.keys()) {
      if (!next.lww.has(k)) deletes.push([dbKey, LWW_TABLE, k]);
    }
  }
  const outbox = prev?.outbox === next.outbox ? null : (JSON.parse(next.outbox) as SyncOp[]);
  const idMap = prev?.idMap === next.idMap ? null : (JSON.parse(next.idMap) as IdMap);
  // Write meta when a real field changed, or when lastSyncedAt is due a refresh.
  let writeMeta = !prev || prev.meta !== next.meta;
  if (!writeMeta && prev && next.syncedAt !== prev.syncedAt) {
    const age = Date.parse(next.syncedAt ?? '') - Date.parse(prev.syncedAt ?? '');
    writeMeta = prev.syncedAt === null || !(age < META_STAMP_INTERVAL_MS);
  }
  if (!writeMeta && prev) next.syncedAt = prev.syncedAt; // storage keeps the older stamp
  const plan: DbWritePlan = {
    dbKey,
    replace: prev === null,
    puts,
    deletes,
    meta: writeMeta ? (JSON.parse(JSON.stringify(bundle.meta)) as DbMetaRecord) : null,
    outbox,
    idMap,
    dataChanged: prev === null || puts.length > 0 || deletes.length > 0 || outbox !== null || idMap !== null,
  };
  return { plan, next };
}

export function planIsEmpty(plan: DbWritePlan): boolean {
  return !plan.dataChanged && plan.meta === null;
}

/** Apply a write plan atomically in one WebKit-safe transaction. */
export async function applyDbWrite(plan: DbWritePlan): Promise<void> {
  if (planIsEmpty(plan)) return;
  await runTx<void>([STORE_META, STORE_ROWS, STORE_OUTBOX, STORE_IDMAP], 'readwrite', (tx) => {
    const rows = tx.objectStore(STORE_ROWS);
    if (plan.replace) rows.delete(dbRange(plan.dbKey));
    for (const k of plan.deletes) rows.delete(k);
    for (const [k, v] of plan.puts) rows.put(v, k);
    if (plan.meta) tx.objectStore(STORE_META).put(plan.meta);
    if (plan.outbox) tx.objectStore(STORE_OUTBOX).put({ dbKey: plan.dbKey, ops: plan.outbox });
    if (plan.idMap) tx.objectStore(STORE_IDMAP).put({ dbKey: plan.dbKey, idMap: plan.idMap });
  });
}

/** Replace everything stored for a database with this bundle (one transaction). */
export async function saveDbBundle(bundle: CachedDbBundle): Promise<void> {
  await applyDbWrite(planDbWrite(bundle, null).plan);
}

/** Delete all IndexedDB state for a database (used for cache clear or deleting local DB). */
export async function deleteDbBundle(dbKey: string): Promise<void> {
  await runTx<void>([STORE_META, STORE_ROWS, STORE_OUTBOX, STORE_IDMAP], 'readwrite', (tx) => {
    tx.objectStore(STORE_META).delete(dbKey);
    tx.objectStore(STORE_ROWS).delete(dbRange(dbKey));
    tx.objectStore(STORE_OUTBOX).delete(dbKey);
    tx.objectStore(STORE_IDMAP).delete(dbKey);
  });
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
