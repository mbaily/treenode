/**
 * Bidirectional Sync Engine + Multi-Tab BroadcastChannel Coordinator.
 *
 * Supports three storage modes through one unified interface:
 *   1. `online`: Mounted server DB without offline opt-in (in-memory + immediate sync).
 *   2. `synced`: Mounted server DB with offline opt-in (IndexedDB + outbox + delta sync).
 *   3. `local`:  Standalone browser-only IndexedDB DB (no server calls).
 */

import {
  applyDbWrite,
  deleteDbBundle,
  getOrCreateClientId,
  loadDbBundle,
  planDbWrite,
  savedStateOf,
  setHasOutboxSync,
  type CachedDbBundle,
  type SavedState,
} from './idb';
import { readPull, readPush, SyncProtocolError } from './sync_protocol';
import { NodeIndex } from './index';
import {
  applyServerChanges,
  mergeLwwMaps,
  monotonicUtcNow,
  newestSeen,
  observeUtc,
  remapOutbox,
  remapTables,
} from './lww';
import {
  emptyTables,
  type DbMetaRecord,
  type DbTables,
  type IdMap,
  type LwwMap,
  type SyncConflictEntry,
  type SyncOp,
  type SyncPushResponse,
  type UndoHistoryItem,
} from './types';

export type SyncStatus = 'idle' | 'syncing' | 'offline' | 'error' | 'local';

export interface SyncEvent {
  type: 'updated' | 'remapped' | 'status' | 'conflict' | 'unmounted';
  idMap?: IdMap;
  status?: SyncStatus;
  error?: string;
  skipped?: SyncConflictEntry[];
}

type Listener = (ev: SyncEvent) => void;

export interface FetchLike {
  (input: RequestInfo | URL, init?: RequestInit): Promise<Response>;
}

/** Columns holding entity ids (temp ids are negative until the server maps them). */
const ID_COLUMNS = [
  'id', 'node_id', 'field_def_id', 'type_id', 'owner_id', 'parent_id', 'branch_id', 'profile_id',
  'orig_parent_id', 'child_type_id', 'overrides_def_id', 'stash_node_id', 'base_snapshot_id',
];

const NEG_PLANNER_STATE_KEY_RE = /^(?:config|session):-\d+$/;
const NEG_CTX_KEY_RE = /^ctx:-\d+(?:~visit\d+)?$/;
const NEG_ITEM_KEY_RE = /^node:-\d+(?:~leg\d+)?$/;
const NEG_INT_KEY_RE = /^-\d+$/;

function sessionHasTempIds(valueJson: string): boolean {
  if (!valueJson.includes('-')) return false;
  let parsed: unknown;
  try {
    parsed = JSON.parse(valueJson);
  } catch {
    return false;
  }
  if (!parsed || typeof parsed !== 'object' || Array.isArray(parsed)) return false;
  const s = parsed as Record<string, unknown>;
  if (Array.isArray(s.order) && s.order.some((k) => typeof k === 'string' && NEG_CTX_KEY_RE.test(k))) {
    return true;
  }
  if (s.visits && typeof s.visits === 'object' && !Array.isArray(s.visits)) {
    for (const [k, v] of Object.entries(s.visits as Record<string, unknown>)) {
      if (NEG_CTX_KEY_RE.test(k)) return true;
      if (v && typeof v === 'object' && !Array.isArray(v)) {
        const rec = v as Record<string, unknown>;
        if (Array.isArray(rec.item_ids) && rec.item_ids.some((x) => typeof x === 'string' && NEG_ITEM_KEY_RE.test(x))) {
          return true;
        }
        if (Array.isArray(rec.exhausted_ids) && rec.exhausted_ids.some((x) => typeof x === 'string' && NEG_ITEM_KEY_RE.test(x))) {
          return true;
        }
      }
    }
  }
  if (s.assignments && typeof s.assignments === 'object' && !Array.isArray(s.assignments)) {
    for (const k of Object.keys(s.assignments as Record<string, unknown>)) {
      if (NEG_ITEM_KEY_RE.test(k)) return true;
    }
  }
  if (s.legs_done && typeof s.legs_done === 'object' && !Array.isArray(s.legs_done)) {
    for (const k of Object.keys(s.legs_done as Record<string, unknown>)) {
      if (NEG_INT_KEY_RE.test(k)) return true;
    }
  }
  if (Array.isArray(s.paused_nodes) && s.paused_nodes.some((x) => typeof x === 'number' && x < 0)) {
    return true;
  }
  if (s.dismissed && typeof s.dismissed === 'object' && !Array.isArray(s.dismissed)) {
    for (const k of Object.keys(s.dismissed as Record<string, unknown>)) {
      if (NEG_INT_KEY_RE.test(k)) return true;
    }
  }
  return false;
}

export function hasTempRows(tables: DbTables): boolean {
  for (const rows of Object.values(tables) as Record<string, unknown>[][]) {
    for (const r of rows) {
      for (const k of ID_COLUMNS) {
        const v = r[k];
        if (typeof v === 'number' && v < 0) return true;
      }
    }
  }
  for (const r of tables.planner_state ?? []) {
    if (NEG_PLANNER_STATE_KEY_RE.test(r.key)) return true;
    if ((r.key === 'session' || r.key.startsWith('session:')) && sessionHasTempIds(r.value_json)) {
      return true;
    }
  }
  return false;
}

export class SyncEngine {
  /**
   * Synced (offline-cache) mode saves edits write-behind: up to this long after
   * the edit, so one commit covers the edit and the server's reply instead of
   * one each (phone flash wear). Only while the edit is safe on the server:
   * if the push fails or we are offline, the edit is saved at once; browser-only
   * (local) databases always save at once. Also saved when the page is hidden
   * or closed, the engine is destroyed, or flush() is called.
   */
  static defaultPersistDelayMs = 1000;
  readonly persistDelayMs: number;
  private persistTimer: ReturnType<typeof setTimeout> | null = null;
  private persistDirty = false;
  private persistChain: Promise<void> = Promise.resolve();
  private flushOnHide: (() => void) | null = null;
  private flushOnPageHide: (() => void) | null = null;
  readonly dbKey: string;
  readonly mode: 'online' | 'synced' | 'local';
  readonly apiBase: string; // e.g. "/treenode_web/work" or "" (single-db mode)
  /** Network access (injectable: tests and the headless client pass their own). */
  readonly fetchFn: FetchLike;

  meta: DbMetaRecord;
  tables: DbTables = emptyTables();
  index: NodeIndex = new NodeIndex([]);
  outbox: SyncOp[] = [];
  /** Op IDs currently in an active `/api/sync/push` request (blocks local undo). */
  readonly inFlightPushIds = new Set<string>();
  lww: LwwMap = {};
  idMap: IdMap = {};
  /** What IndexedDB holds for this database as of the last save/load (null: unknown, rewrite all). */
  private saved: SavedState | null = null;
  undoHistory: UndoHistoryItem[] = [];
  conflicts: SyncConflictEntry[] = [];
  status: SyncStatus;
  lastError: string | null = null;
  generation: number | null = null;
  /** Incremented whenever `tables` is modified outside local client ops (pull, remap, reload, multi-tab). */
  externalEpoch = 0;

  private clientId = '';
  private nextCachedId: number | null = null;
  private cacheCleared = false;
  private syncPending = false;
  private listeners = new Set<Listener>();
  private channel: BroadcastChannel | null = null;
  private pollTimer: ReturnType<typeof setInterval> | null = null;
  private syncInFlight: Promise<void> | null = null;
  private onlineHandler: (() => void) | null = null;
  private offlineHandler: (() => void) | null = null;
  private destroyed = false;
  private bootstrapped = false;
  private initializing: Promise<void> | null = null;
  private cacheReady = false;

  constructor(opts: {
    dbKey: string;
    mode: 'online' | 'synced' | 'local';
    apiBase: string;
    title?: string;
    readonly?: boolean;
    defaultCurrency?: string;
    fetchFn?: FetchLike;
    /** Write-behind delay for saving edits (ms); 0 saves before enqueueOp returns. */
    persistDelayMs?: number;
  }) {
    this.persistDelayMs = opts.persistDelayMs ?? SyncEngine.defaultPersistDelayMs;
    this.dbKey = opts.dbKey;
    this.mode = opts.mode;
    this.apiBase = opts.apiBase.replace(/\/+$/, '');
    this.fetchFn = opts.fetchFn ?? ((i, init) => fetch(i, init));
    this.status = opts.mode === 'local' ? 'local' : 'idle';
    this.meta = {
      dbKey: opts.dbKey,
      kind: opts.mode === 'local' ? 'local' : 'synced',
      mountName: opts.dbKey.startsWith('mount:') ? opts.dbKey.slice(6) : undefined,
      title: opts.title ?? 'treenode',
      fileUuid: '',
      seq: 0,
      readonly: opts.readonly ?? false,
      defaultCurrency: opts.defaultCurrency ?? 'AUD',
      lastSyncedAt: null,
      createdAt: new Date().toISOString(),
      nextTempId: opts.mode === 'local' ? 2 : -1,
    };
  }

  subscribe(fn: Listener): () => void {
    this.listeners.add(fn);
    return () => this.listeners.delete(fn);
  }

  private emit(ev: SyncEvent): void {
    for (const fn of this.listeners) {
      try {
        fn(ev);
      } catch {
        // isolate listener errors
      }
    }
  }

  private setStatus(st: SyncStatus, error: string | null = null): void {
    this.status = st;
    this.lastError = error;
    this.emit({ type: 'status', status: st, error: error ?? undefined });
  }

  /** Allocate a fresh local ID (negative for synced offline entities, positive for local-only DBs). */
  allocId(): number {
    if (this.mode === 'local') {
      const id = this.meta.nextTempId;
      this.meta.nextTempId = id + 1;
      return id;
    }
    const id = this.nextCachedId ?? this.meta.nextTempId;
    this.meta.nextTempId = id - 1;
    if (this.nextCachedId !== null) this.nextCachedId = id - 1;
    return id;
  }

  newOpId(): string {
    return typeof crypto !== 'undefined' && crypto.randomUUID
      ? crypto.randomUUID()
      : `op-${Date.now()}-${Math.random().toString(36).slice(2, 10)}`;
  }

  getClientId(): string {
    return this.clientId;
  }

  /** Lazily ensure clientId is initialized (guards Frame-1 edits/undo before init() finishes). */
  async ensureClientId(): Promise<string> {
    if (this.clientId) return this.clientId;
    this.clientId = this.mode === 'online' ? this.newOpId() : await getOrCreateClientId();
    return this.clientId;
  }

  private ensureCachedIdCounter(): void {
    if (this.mode === 'synced' && this.nextCachedId === null) {
      // Tabs share one server client ID. A counter from the last cached snapshot
      // can be reused by another tab, or after clearing the cache. Give each
      // opening its own random 52-bit starting point, then allocate downwards.
      const [hi, lo] = crypto.getRandomValues(new Uint32Array(2));
      this.nextCachedId = -1 - (hi & 0xfffff) * 2 ** 32 - lo;
    }
  }

  /** Synchronously hydrate engine state from a server-inlined snapshot (zero refresh flicker). */
  applyBootstrap(snap: {
    file_uuid: string;
    seq: number;
    readonly: boolean;
    default_currency: string;
    now?: string;
    title?: string;
    generation?: number;
    tables: DbTables;
    lww: LwwMap;
    undo_history?: UndoHistoryItem[];
  }): void {
    if (snap.title) this.meta.title = snap.title;
    this.meta.readonly = Boolean(snap.readonly);
    this.meta.fileUuid = snap.file_uuid;
    this.meta.defaultCurrency = snap.default_currency || this.meta.defaultCurrency;
    this.meta.seq = snap.seq;
    this.meta.lastSyncedAt = new Date().toISOString();
    if (snap.generation !== undefined) this.generation = snap.generation;
    this.tables = { ...emptyTables(), ...snap.tables };
    this.externalEpoch += 1;
    this.lww = snap.lww || {};
    this.observeClock(this.lww, snap.now);
    if (snap.undo_history) this.undoHistory = snap.undo_history;
    this.index.rebuild(this.tables.node);
    this.ensureCachedIdCounter();
    this.bootstrapped = true;
    this.status = 'idle';
  }

  private observeClock(lww: LwwMap, serverNow?: string): void {
    const seen = newestSeen(lww, serverNow);
    if (seen > (this.meta.clock ?? '')) this.meta.clock = seen;
    if (this.meta.clock) observeUtc(this.meta.clock);
  }

  // A server-rendered page is interactive before init normally runs. Load
  // the saved queue once before allowing an early edit to replace the cache.
  get needsCacheInit(): boolean {
    return this.mode === 'synced' && !this.cacheReady && (this.bootstrapped || !!this.initializing);
  }

  async prepareCachedEdit(): Promise<void> {
    const file = this.meta.fileUuid;
    await this.init();
    if (file && file !== this.meta.fileUuid) throw new Error('Database changed while loading');
  }

  init(): Promise<void> {
    return this.initializing ??= this.initialize();
  }

  private async initialize(): Promise<void> {
    // Online-only tabs start independent temporary ID sequences at -1.
    // Sharing a server mapping would let one tab redirect another tab's edits.
    await this.ensureClientId();
    this.ensureCachedIdCounter();
    this.setupMultiTab();

    if (this.mode === 'local') {
      const bundle = await loadDbBundle(this.dbKey);
      if (bundle) {
        this.applyBundle(bundle);
      } else {
        await this.persist();
      }
      this.setStatus('local');
      this.emit({ type: 'updated' });
      return;
    }

    // Load cached bundle if opted in; prefer IDB if it has queued offline edits or newer seq
    let hadCached = false;
    let hasPendingOutbox = this.outbox.length > 0;
    if (this.mode === 'synced') {
      const cached = await loadDbBundle(this.dbKey);
      if (cached) {
        hadCached = true;
        hasPendingOutbox = hasPendingOutbox || cached.outbox.length > 0;
        const sameFile = cached.meta.fileUuid === this.meta.fileUuid;
        if (this.outbox.length > 0) {
          // Early Frame-1 edits arrived while IDB was loading: keep in-memory state + outbox.
          this.saved = savedStateOf(cached);
          if (sameFile) this.idMap = { ...cached.idMap, ...this.idMap };
          await this.persist();
        } else if (!this.bootstrapped || cached.outbox.length > 0 || (sameFile && cached.meta.seq > this.meta.seq)) {
          this.applyBundle(cached);
          this.bootstrapped = false;
          this.emit({ type: 'updated' });
        } else {
          // Server bootstrap is at least as fresh and outbox is empty -> persist to IDB.
          // Diff against what is cached so opening the app rewrites only rows that
          // changed on the server, not the whole database.
          this.meta.nextTempId = cached.meta.nextTempId;
          if (sameFile) this.idMap = cached.idMap;
          this.saved = savedStateOf(cached);
          await this.persist();
        }
      } else if (this.bootstrapped) {
        await this.persist();
      }
    }

    this.cacheReady = true;
    if (this.destroyed) return;

    // Listen for browser online/offline transitions
    if (typeof window !== 'undefined') {
      this.onlineHandler = () => {
        void this.syncNow();
      };
      this.offlineHandler = () => {
        if (this.mode === 'synced') {
          this.setStatus('offline');
        }
      };
      window.addEventListener('online', this.onlineHandler);
      window.addEventListener('offline', this.offlineHandler);
    }

    // If already hydrated from server bootstrap (with no pending outbox) or IDB cache,
    // don't block paint on another full network fetch.
    if (this.bootstrapped && !hasPendingOutbox) {
      return;
    }
    if (hadCached) {
      void this.syncNow();
    } else {
      await this.syncNow();
    }
  }

  startPolling(intervalMs = 2000): void {
    if (this.mode === 'local' || this.pollTimer || this.destroyed) return;
    this.pollTimer = setInterval(() => {
      if (this.destroyed) return;
      if (typeof document !== 'undefined' && document.visibilityState === 'hidden') return;
      void this.syncNow();
    }, intervalMs);
  }

  destroy(): void {
    void this.flush();
    if (this.flushOnHide && typeof document !== 'undefined') {
      document.removeEventListener('visibilitychange', this.flushOnHide);
      if (this.flushOnPageHide) window.removeEventListener('pagehide', this.flushOnPageHide);
      this.flushOnHide = null;
      this.flushOnPageHide = null;
    }
    this.destroyed = true;
    if (this.pollTimer) {
      clearInterval(this.pollTimer);
      this.pollTimer = null;
    }
    if (this.channel) {
      this.channel.close();
      this.channel = null;
    }
    if (typeof window !== 'undefined') {
      if (this.onlineHandler) window.removeEventListener('online', this.onlineHandler);
      if (this.offlineHandler) window.removeEventListener('offline', this.offlineHandler);
    }
    this.listeners.clear();
  }

  private applyBundle(bundle: CachedDbBundle): void {
    this.meta = bundle.meta;
    // Older bootstraps could overwrite the mount name in the cached meta.
    if (this.dbKey.startsWith('mount:')) this.meta.mountName ??= this.dbKey.slice(6);
    this.tables = { ...emptyTables(), ...bundle.tables };
    this.externalEpoch += 1;
    this.outbox = bundle.outbox;
    this.lww = bundle.lww;
    if (this.meta.clock) observeUtc(this.meta.clock);
    this.idMap = bundle.idMap;
    this.index.rebuild(this.tables.node);
    this.saved = savedStateOf(bundle);
    setHasOutboxSync(this.dbKey, this.outbox.length > 0);
  }

  /**
   * Mark the database as needing a save and save it within persistDelayMs
   * (write-behind; see defaultPersistDelayMs). With a 0 delay, saves now.
   */
  schedulePersist(): Promise<void> {
    if (this.mode === 'online' || this.cacheCleared) return Promise.resolve();
    this.persistDirty = true;
    if (this.persistDelayMs <= 0) return this.flush();
    this.installFlushOnHide();
    if (!this.persistTimer) {
      this.persistTimer = setTimeout(() => {
        this.persistTimer = null;
        void this.flush();
      }, this.persistDelayMs);
    }
    return Promise.resolve();
  }

  /**
   * Save after a change: write-behind when everything is also on the server
   * (synced mode, nothing queued), otherwise now (local DB, or queued edits
   * that only this device has).
   */
  saveAfterChange(): Promise<void> {
    if (this.mode === 'online' || this.cacheCleared) return Promise.resolve();
    // Establish the first cache baseline before init returns. Otherwise two
    // newly opened tabs can both replace the whole DB on their first edit.
    if (this.mode === 'local' || this.outbox.length > 0 || !this.saved) {
      this.persistDirty = true;
      return this.flush();
    }
    return this.schedulePersist();
  }

  /** Save any pending (write-behind) changes now; resolves when saved. */
  flush(): Promise<void> {
    if (this.persistTimer) {
      clearTimeout(this.persistTimer);
      this.persistTimer = null;
    }
    if (this.persistDirty) {
      this.persistDirty = false;
      this.persistChain = this.persistChain.then(() => this.persist()).catch((err) => {
        this.persistDirty = true; // retried with the next edit or sync
        console.error('treenode: saving to IndexedDB failed', err);
      });
    }
    return this.persistChain;
  }

  /**
   * Forget pending (write-behind) changes without saving them: what happens
   * when the page is closed before a deferred save (tests and debugging only).
   */
  dropPendingSave(): void {
    if (this.persistTimer) {
      clearTimeout(this.persistTimer);
      this.persistTimer = null;
    }
    this.persistDirty = false;
  }

  /** True while edits are waiting to be saved. */
  get hasPendingSave(): boolean {
    return this.persistDirty;
  }

  private installFlushOnHide(): void {
    if (this.flushOnHide || typeof document === 'undefined' || typeof window === 'undefined') return;
    // Switching app/tab or locking the phone hides the page; closing it fires pagehide.
    this.flushOnHide = () => {
      if (document.visibilityState === 'hidden') void this.flush();
    };
    this.flushOnPageHide = () => void this.flush();
    document.addEventListener('visibilitychange', this.flushOnHide);
    window.addEventListener('pagehide', this.flushOnPageHide);
  }

  async persist(): Promise<void> {
    setHasOutboxSync(this.dbKey, this.outbox.length > 0);
    if (this.mode === 'online' || this.cacheCleared) return;
    // Diff against the last save and write only changed rows. The baseline
    // advances before the write is queued, so overlapping saves each write
    // their own delta (IndexedDB runs them in order).
    const previous = this.saved;
    const { plan, next } = planDbWrite(
      { meta: this.meta, tables: this.tables, outbox: this.outbox, lww: this.lww, idMap: this.idMap },
      this.saved,
    );
    // When this tab has no queued edits (and isn't deleting its own just-pushed
    // outbox entries), never overwrite or replace IDB if another tab queued ops.
    if (this.mode === 'synced' && this.outbox.length === 0 && (!previous || previous.outboxSeq.size === 0)) {
      plan.requireEmptyOutbox = true;
    }
    this.saved = next;
    let applied = true;
    try {
      applied = await applyDbWrite(plan);
    } catch (err) {
      // An aborted transaction changed nothing. Retry from its original
      // baseline so other tabs' unobserved edits survive the retry.
      if (this.saved === next) this.saved = previous;
      throw err;
    }
    if (!applied) {
      if (this.saved !== next) return;
      this.saved = previous;
      const fresh = await loadDbBundle(this.dbKey);
      // This empty-queue save was refused because another tab queued an
      // edit. Our own next edit can arrive during either IDB transaction.
      // Leave it in memory for the queued flush to append to that tab's ops.
      if (fresh && this.saved === previous && !this.outbox.length && !this.persistDirty) {
        this.applyBundle(fresh);
        this.emit({ type: 'updated' });
      }
      return;
    }
    if (plan.dataChanged) this.broadcast({ kind: 'idb-updated', dbKey: this.dbKey });
  }

  /** Enqueue a mutation op (already applied optimistically to `this.tables`), persist, and push if online. */
  async enqueueOp(
    type: string,
    payload: Record<string, unknown>,
    ts: string = monotonicUtcNow(),
  ): Promise<SyncOp> {
    const op: SyncOp = {
      op_id: this.newOpId(),
      type,
      ts,
      payload,
    };
    this.index.rebuild(this.tables.node);
    if (this.mode === 'local') {
      await this.saveAfterChange(); // no server copy: save now
      this.emit({ type: 'updated' });
      return op;
    }
    this.outbox = [...this.outbox, op];
    if (this.mode === 'synced') {
      await this.schedulePersist(); // deferred: the push below usually lands first
    }
    this.emit({ type: 'updated' });
    await this.syncNow();
    // Not on the server (offline / push failed): this device has the only copy.
    if (this.mode === 'synced' && this.outbox.length > 0) await this.flush();
    return op;
  }

  /** Resolves when no sync is running (does not start one). */
  async whenIdle(): Promise<void> {
    while (this.syncInFlight) await this.syncInFlight;
  }

  /** Push any queued ops and pull latest server deltas. Coalesces concurrent calls. */
  async syncNow(opts?: { force?: boolean }): Promise<void> {
    if (this.mode === 'local' || this.destroyed) return;
    if (this.needsCacheInit) await this.init();
    if (this.syncInFlight) {
      if (opts?.force) this.syncPending = true;
      await this.syncInFlight;
      // If new outbox items arrived or a forced pull was requested while previous sync ran, run one more pass
      const wantMore = this.syncPending || this.outbox.length > 0;
      this.syncPending = false;
      if (wantMore && !this.destroyed && this.status !== 'offline') {
        return this.syncNow();
      }
      return;
    }
    this.syncPending = false;
    this.syncInFlight = this._doSync().finally(() => {
      this.syncInFlight = null;
    });
    await this.syncInFlight;
  }

  private async _doSync(): Promise<void> {
    if (typeof navigator !== 'undefined' && navigator.onLine === false) {
      this.setStatus('offline');
      return;
    }
    this.setStatus('syncing');

    try {
      // 1. Push pending outbox in order
      let forceFullPull = !!this.meta.needFullPull;
      if (this.outbox.length > 0) {
        const pushEpoch = this.externalEpoch;
        const batch = this.outbox.slice();
        // Undo must not remove a captured op during client ID lookup or
        // while reading the response body (fetch resolves at the headers).
        for (const op of batch) this.inFlightPushIds.add(op.op_id);
        const structuralPrefixes = [
          'branch.',
          'node_snapshot.',
          'db_snapshot.',
          'node.clone',
          'node.paste_outline',
          'node.import_text',
          'node.sort',
          'tag.rename',
          'field_def.move_to_node',
          'field_def.promote',
        ];
        if (batch.some((o) => structuralPrefixes.some((p) => o.type.startsWith(p)))) {
          forceFullPull = true;
        }
        const clientId = await this.ensureClientId();
        if (this.externalEpoch !== pushEpoch || this.destroyed) {
          this.setStatus('idle');
          return;
        }
        const pushBody: Record<string, unknown> = {
          client_id: clientId,
          ops: batch,
          base_seq: this.meta.seq, // what these ops were made against
        };
        if (this.meta.fileUuid) {
          pushBody.file_uuid = this.meta.fileUuid;
        } else {
          forceFullPull = true;
        }
        const resp = await this.fetchFn(`${this.apiBase}/api/sync/push`, {
          method: 'POST',
          credentials: 'same-origin',
          headers: {
            'Content-Type': 'application/json',
            Accept: 'application/json',
            'X-Requested-With': 'treenode',
          },
          body: JSON.stringify(pushBody),
        });
        if (resp.status === 404 || resp.status === 503) {
          // An unmounted event reloads the page, losing online-only edits.
          this.setStatus('error', 'Database unavailable. Pending changes will retry.');
          return;
        }
        let data: SyncPushResponse;
        try {
          data = await readPush(resp, batch);
        } catch (error) {
          // A refused batch has no acknowledgements. Keep its original
          // operation IDs for retry, including edits made during the request.
          if (resp.status === 403 && /read-?only/i.test(String(error)) && !this.meta.readonly) {
            this.meta.readonly = true;
            this.emit({ type: 'updated' });
            await this.saveAfterChange();
          }
          throw error;
        }

        // A different bundle can reuse the same temporary IDs. Retry the
        // original operation IDs if they are still queued in that bundle.
        if (this.externalEpoch !== pushEpoch) {
          this.setStatus('idle');
          return;
        }

        // Our ops were applied optimistically on top of state the server had
        // already moved past (another device / the TUI changed it since our
        // last pull): the server's results may differ, and a delta pull cannot
        // undo optimistic changes to rows the server did not touch. Pull full.
        if (data.stale_base || data.results.some((r) => r.merged)) forceFullPull = true;

        // Remove pushed ops (keep any ops appended while push was in flight!)
        const pushedIds = new Set(batch.map((o) => o.op_id));
        this.outbox = this.outbox.filter((o) => !pushedIds.has(o.op_id));
        this.inFlightPushIds.clear();

        // Merge & apply ID remapping across tables, remaining outbox, and notify UI (for URL/undo)
        // Like the desktop replica, never let a legacy server redirect an
        // existing positive ID to another row on a concurrent named save.
        for (const mapping of Object.values(data.id_map ?? {})) {
          for (const [oldId, newId] of Object.entries(mapping)) {
            if (!(Number(oldId) < 0 && newId > 0)) {
              delete mapping[oldId];
              forceFullPull = true;
            }
          }
        }
        if (data.id_map && Object.keys(data.id_map).length > 0) {
          for (const [kind, m] of Object.entries(data.id_map)) {
            this.idMap[kind] = { ...(this.idMap[kind] ?? {}), ...m };
          }
          this.tables = remapTables(this.tables, data.id_map);
          this.externalEpoch += 1;
          this.outbox = remapOutbox(this.outbox, data.id_map, this.tables.field_def);
          this.index.rebuild(this.tables.node);
          this.emit({ type: 'remapped', idMap: data.id_map });
        }

        if (data.undo_history) {
          this.undoHistory = data.undo_history;
        }

        // Everything is pushed and remapped, yet a row still has a temp id: the
        // server made that row itself under its own id (e.g. the ad-hoc field
        // that keeps a value when a node changes type), so nothing maps ours.
        // Only a full pull drops the orphan.
        if (this.outbox.length === 0 && hasTempRows(this.tables)) forceFullPull = true;

        // Report any per-op errors cleanly. The rejected op's optimistic local
        // effect is still in our tables: pull full state to converge.
        const opErr = data.results.find((r) => r.status === 'error');
        if (opErr) {
          forceFullPull = true;
          this.emit({ type: 'conflict', error: opErr.error || 'Operation error' });
        }

        // Record & notify any LWW-skipped ops (offline edit superseded by a newer server edit)
        const opById = new Map(batch.map((o) => [o.op_id, o]));
        const skipped: SyncConflictEntry[] = [];
        for (const r of data.results) {
          if (r.status === 'lww_skipped') {
            const orig = r.op_id ? opById.get(r.op_id) : undefined;
            skipped.push({
              id: `${r.op_id ?? 'op'}-${Date.now()}-${Math.random().toString(36).slice(2, 6)}`,
              at: new Date().toISOString(),
              opId: r.op_id ?? '',
              opType: orig?.type ?? 'unknown',
              reason: r.reason || 'superseded by a newer change',
            });
          }
        }
        if (skipped.length > 0) {
          this.conflicts = [...skipped, ...this.conflicts].slice(0, 50);
          // Pull full state so local optimistic tables immediately reflect the server's winning values
          forceFullPull = true;
          this.emit({ type: 'conflict', skipped });
        }
      }

      // Remember the need for a full pull until one is applied: if this pull
      // fails (dropped request, 503) or the app is closed first, a later delta
      // pull would leave the optimistic rows of a rejected/skipped op behind.
      if (forceFullPull && !this.meta.needFullPull) {
        this.meta.needFullPull = true;
        await this.saveAfterChange();
      }

      // 2. Pull server state (full if first load or after structural/versioning push, else incremental delta)
      const epoch = this.externalEpoch;
      const cursor = !this.meta.fileUuid || forceFullPull ? undefined : { fileUuid: this.meta.fileUuid, seq: this.meta.seq };
      const url =
        !cursor
          ? `${this.apiBase}/api/sync/full`
          : `${this.apiBase}/api/sync/pull?since=${cursor.seq}&file_uuid=${encodeURIComponent(cursor.fileUuid)}`;

      const pullResp = await this.fetchFn(url, {
        method: 'GET',
        credentials: 'same-origin',
        headers: { Accept: 'application/json' },
      });
      if (pullResp.status === 404 || pullResp.status === 503) {
        if (this.outbox.length === 0) this.emit({ type: 'unmounted' });
        this.setStatus('error', 'Database unavailable');
        return;
      }
      if (!pullResp.ok) {
        this.setStatus('error', `Sync pull failed (${pullResp.status})`);
        return;
      }

      const pull = await readPull(pullResp, cursor);
      // Another tab refreshed our bundle while this request was in flight.
      if (epoch !== this.externalEpoch) {
        this.setStatus('idle');
        return;
      }
      let changed = this.meta.readonly !== pull.readonly;
      this.meta.readonly = pull.readonly;
      if (this.outbox.length === 0) {
        if (pull.title && pull.title !== this.meta.title) {
          this.meta.title = pull.title;
          changed = true;
        }
        if (pull.default_currency && pull.default_currency !== this.meta.defaultCurrency) {
          this.meta.defaultCurrency = pull.default_currency;
          changed = true;
        }
        if (pull.generation !== undefined) this.generation = pull.generation;
      }

      // Server state is applied only when nothing is queued (queued local ops
      // would be overwritten). Otherwise the sync position must NOT advance,
      // or those server changes would never be fetched again.
      if (pull.full) {
        if (this.outbox.length === 0) {
          // Identity and cursor must always describe the tables we applied.
          if (this.meta.fileUuid !== pull.file_uuid) this.idMap = {};
          this.meta.fileUuid = pull.file_uuid;
          this.tables = pull.tables;
          this.externalEpoch += 1;
          this.lww = pull.lww;
          this.observeClock(pull.lww, pull.now);
          this.index.rebuild(this.tables.node);
          this.meta.seq = pull.seq;
          delete this.meta.needFullPull;
          changed = true;
        }
      } else if (this.outbox.length === 0) {
        if (pull.changes.length > 0) {
          this.tables = applyServerChanges(this.tables, pull.changes);
          this.externalEpoch += 1;
          this.lww = mergeLwwMaps(this.lww, pull.lww);
          this.observeClock(pull.lww, pull.now);
          this.index.rebuild(this.tables.node);
          changed = true;
        }
        if (pull.seq > this.meta.seq) {
          this.meta.seq = pull.seq;
        }
      }

      if (this.outbox.length === 0) {
        if (pull.undo_history) this.undoHistory = pull.undo_history;
        this.meta.lastSyncedAt = new Date().toISOString();
      }

      if (this.mode === 'synced') {
        await this.saveAfterChange();
      }
      this.setStatus('idle');
      if (changed || pull.full) {
        this.emit({ type: 'updated' });
      }
    } catch (error) {
      if (error instanceof SyncProtocolError) {
        this.setStatus('error', error.message);
        return;
      }
      // Network failure -> transition smoothly to offline mode
      this.setStatus('offline');
    } finally {
      this.inFlightPushIds.clear();
    }
  }

  /** Clear cached IndexedDB data for this synced DB. */
  async clearCache(): Promise<void> {
    this.cacheCleared = true;
    this.dropPendingSave();
    await this.persistChain.catch(() => {});
    this.saved = null;
    await deleteDbBundle(this.dbKey);
    this.broadcast({ kind: 'cache-cleared', dbKey: this.dbKey });
  }

  // ---- Multi-tab coordination ---------------------------------------------

  private setupMultiTab(): void {
    if (typeof BroadcastChannel === 'undefined') return;
    try {
      this.channel = new BroadcastChannel(`treenode-sync:${this.dbKey}`);
      this.channel.onmessage = async (ev: MessageEvent) => {
        if (this.destroyed) return;
        const msg = ev.data as { kind?: string; dbKey?: string } | null;
        if (!msg || msg.dbKey !== this.dbKey) return;
        if (msg.kind === 'cache-cleared' && this.mode === 'synced') {
          this.cacheCleared = true;
          this.dropPendingSave();
          this.saved = null;
          setHasOutboxSync(this.dbKey, false);
          return;
        }
        if (msg.kind === 'idb-updated' && this.mode !== 'online' && !this.cacheCleared) {
          // A local edit or sync can finish while the read is in flight.
          // Retry against the latest save, and never reload after a failed save.
          while (!this.destroyed) {
            const saving = this.flush();
            await saving;
            if (this.destroyed || this.persistDirty) return;
            if (saving !== this.persistChain) continue;
            const baseline = this.saved;
            const epoch = this.externalEpoch;
            const fresh = await loadDbBundle(this.dbKey);
            if (!fresh || this.destroyed || this.persistDirty || epoch !== this.externalEpoch) return;
            if (saving !== this.persistChain || baseline !== this.saved) continue;
            // Resolve selected nodes and the open URL before the view prunes
            // missing temporary IDs. Only announce newly learned mappings.
            const remapped: IdMap = {};
            if (fresh.meta.fileUuid === this.meta.fileUuid) {
              for (const [kind, entries] of Object.entries(fresh.idMap)) {
                for (const [temp, id] of Object.entries(entries)) {
                  if (this.idMap[kind]?.[temp] !== id) (remapped[kind] ??= {})[temp] = id;
                }
              }
            }
            this.applyBundle(fresh);
            if (Object.keys(remapped).length) this.emit({ type: 'remapped', idMap: remapped });
            this.emit({ type: 'updated' });
            return;
          }
        }
      };
    } catch {
      this.channel = null;
    }
  }

  private broadcast(msg: Record<string, unknown>): void {
    try {
      this.channel?.postMessage(msg);
    } catch {
      // ignore closed channel
    }
  }
}
