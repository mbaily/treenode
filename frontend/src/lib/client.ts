/**
 * TreenodeClient: the app's editing API without any UI.
 *
 * Wraps a SyncEngine (storage + sync) and provides:
 *  - `mutate()`: run a domain op optimistically, queue its sync message, record undo;
 *  - local undo / redo / undoTo / clearUndo (server-side when online);
 *  - typed commands (createNode, toggleField, updateSheet, ...) that bundle each
 *    domain op with the exact sync message the server expects.
 *
 * Plain TypeScript (no Svelte), so it runs in the browser UI (via DbController),
 * headless in Node (fake-indexeddb + any fetch), and as a debugging API.
 * Errors are thrown; callers decide how to report them.
 */

import { CANCELLED } from './domain/fields';
import type { FieldKind } from './types';
import { importCsv, importMarkdown, importOpml } from './domain/io_formats';
import { pyStrip } from './domain/pystr';
import { buildImportInventory, snapshotInventoryLengths } from './import_inventory';
import * as planner from './domain/planner';
import * as ops from './domain/ops';
import * as V from './domain/versioning';
import * as subtreedoc from './domain/subtreedoc';
import { monotonicUtcNow, remapOutbox, remapTables, withFixedNow } from './lww';
import { readPush, SyncProtocolError } from './sync_protocol';
import { SyncEngine, type FetchLike } from './sync';
import type { DbTables, EventLogItem, EventLogNodeRef, EventLogResponse, IdMap, SyncOp, UndoHistoryItem } from './types';

export interface LocalUndoEntry {
  id: number;
  label: string;
  created_at: string;
  undone: number;
  before: DbTables;
  after: DbTables;
  opId?: string;
  /** The queued sync op (to re-queue it on a local redo). */
  op?: SyncOp;
  /** Undone locally while still unsynced: its op was taken out of the outbox. */
  requeue?: boolean;
  /** `engine.externalEpoch` when `before`/`after` were captured (guards against stale table restores after sync/remap). */
  epoch?: number;
}

/** What a domain op returns to `mutate`: its result and the sync message to queue. */
export interface LocalOpResult<T> {
  result: T;
  syncType: string | null; // null when the command made no change
  payload: Record<string, unknown>;
}

/** Outcome of undo/redo/undoTo/clearUndo, for the caller to show. */
export interface HistoryResult {
  ok: boolean;
  message: string;
  /** Number of steps moved (undoTo). */
  steps?: number;
}

export interface ClientOptions {
  dbKey: string;
  mode: 'online' | 'synced' | 'local';
  apiBase: string;
  title?: string;
  readonly?: boolean;
  defaultCurrency?: string;
  fetchFn?: FetchLike;
  /** SyncEngine write-behind delay (ms) */
  persistDelayMs?: number;
}

/**
 * Per-call options for commands. `onApplied` runs right after the local change
 * (before saving and pushing), for UI that must update at once: the returned
 * promise only settles after the save and, when online, the push.
 */
export interface CmdOpts<T> {
  label?: string;
  onApplied?: (result: T) => void;
}

const plural = (n: number, word: string) => `${n} ${word}${n === 1 ? '' : 's'}`;

/**
 * The live sibling after `id`: a sync anchor for where a node was put. A plain
 * index lands elsewhere once another writer adds or removes an earlier sibling.
 */
function nextSibling(tables: DbTables, id: number): number | null {
  const row = tables.node.find((n) => n.id === id);
  if (!row) return null;
  const sibs = tables.node
    .filter((n) => n.parent_id === row.parent_id && n.deleted_at === null && n.branch_id === null && n.position >= 0)
    .sort((a, b) => a.position - b.position);
  const i = sibs.findIndex((n) => n.id === id);
  return i >= 0 && i + 1 < sibs.length ? sibs[i + 1].id : null;
}

/** Same for the flat lists (bookmarks, searches, ...) and for sibling types. */
function nextInList(rows: { id: number; position: number }[] | undefined, id: number): number | null {
  const order = [...(rows ?? [])].sort((a, b) => a.position - b.position || a.id - b.id);
  return order[order.findIndex((r) => r.id === id) + 1]?.id ?? null;
}

function checkboxRaw(v: unknown): string {
  return v === CANCELLED ? CANCELLED : v ? 'true' : 'false';
}

// Names can be reused before a push and the server can be in another time
// zone. Queue the ID or UTC instant that was actually applied on this device.
function fieldInput(ctx: ops.OpContext, nodeId: number, defId: number, raw: string): string {
  const kind = ctx.tables.field_def.find((d) => d.id === defId)?.kind;
  if (kind !== 'node_link' && kind !== 'datetime') return raw;
  return ctx.tables.field_value.find((v) => v.node_id === nodeId && v.field_def_id === defId)!.value_text;
}

function fieldOptions(
  ctx: ops.OpContext,
  defId: number,
  opts: Record<string, unknown>,
  includeConvertedDatetime = false,
) {
  const def = ctx.tables.field_def.find((d) => d.id === defId);
  if (def?.kind !== 'datetime') return opts;
  const out = { ...opts };
  for (const key of ['default_value', 'min_value', 'max_value'] as const) {
    if (opts[key] != null || (includeConvertedDatetime && def[key] != null)) out[key] = def[key];
  }
  return out;
}

export interface EventLogQuery {
  nodeId?: number;
  source?: 'all' | 'tui' | 'web' | string;
  q?: string;
  beforeId?: number;
  limit?: number;
}

export interface EventLogPage {
  events: EventLogItem[];
  hasMore: boolean;
  offline?: boolean;
}

function diffEventNodes(before: DbTables, after: DbTables): EventLogNodeRef[] {
  const beforeMap = new Map(before.node.map((n) => [n.id, n]));
  const afterMap = new Map(after.node.map((n) => [n.id, n]));
  const ids: number[] = [];
  const seen = new Set<number>();
  const add = (id: number) => {
    if (!seen.has(id)) {
      seen.add(id);
      ids.push(id);
    }
  };
  for (const [id, n] of afterMap) {
    const prev = beforeMap.get(id);
    if (!prev) {
      add(id);
    } else if (
      prev.name !== n.name ||
      prev.notes !== n.notes ||
      prev.parent_id !== n.parent_id ||
      prev.type_id !== n.type_id ||
      prev.deleted_at !== n.deleted_at ||
      prev.branch_id !== n.branch_id ||
      prev.modified_at !== n.modified_at
    ) {
      add(id);
    }
  }
  for (const [id] of beforeMap) {
    if (!afterMap.has(id)) add(id);
  }
  return ids.slice(0, 20).map((id) => ({
    id,
    name: afterMap.get(id)?.name ?? beforeMap.get(id)?.name ?? `#${id}`,
  }));
}

export class TreenodeClient {
  readonly engine: SyncEngine;
  /** Local undo stack (local DBs, and edits made while offline). */
  localUndo: LocalUndoEntry[] = [];
  /** Local event log for standalone browser-only DBs. */
  localEvents: EventLogItem[] = [];
  /** Called after every local change (the UI redraws from it). */
  onLocalChange?: () => void;
  private pendingEdits = 0;
  private nextUndoId = 1;
  private nextEventId = 1;

  constructor(opts: ClientOptions | SyncEngine) {
    this.engine = opts instanceof SyncEngine ? opts : new SyncEngine(opts);
  }

  get tables(): DbTables {
    return this.engine.tables;
  }

  get index() {
    return this.engine.index;
  }

  get readonly(): boolean {
    return this.engine.meta.readonly;
  }

  /** True when undo/redo run against the local stack rather than the server. */
  usesLocalHistory(status = this.engine.status): boolean {
    return this.engine.mode === 'local' || status === 'offline' || this.engine.outbox.length > 0;
  }

  undoHistory(status = this.engine.status): UndoHistoryItem[] {
    if (this.usesLocalHistory(status)) {
      return this.localUndo.map((g) => ({ id: g.id, label: g.label, created_at: g.created_at, undone: g.undone }));
    }
    return this.engine.undoHistory;
  }

  makeOpCtx(): ops.OpContext {
    return {
      tables: this.engine.tables,
      index: this.engine.index,
      allocId: () => this.engine.allocId(),
      defaultCurrency: this.engine.meta.defaultCurrency,
    };
  }

  /** Resolve a temporary local ID to its remapped server ID (if already synced). */
  resolveId(kind: string, id: number): number {
    return this.engine.idMap[kind]?.[String(id)] ?? id;
  }

  /** Rewrite temp ids in the local undo stack after the server assigned real ones. */
  remapUndo(idMap: IdMap): void {
    this.localUndo = this.localUndo.map((g) => ({
      ...g,
      before: remapTables(g.before, idMap),
      after: remapTables(g.after, idMap),
      op: g.op ? remapOutbox([g.op], idMap, this.tables.field_def)[0] : undefined,
    }));
  }

  // ---- Optimistic mutation --------------------------------------------------

  /**
   * Apply a domain op locally, queue its sync message (saved, then pushed when
   * online) and record undo. On error the tables are rolled back and the error
   * is rethrown. `onApplied` runs after the local change, before saving.
   */
  async mutate<T>(
    label: string,
    localFn: (ctx: ops.OpContext) => LocalOpResult<T>,
    opts: { recordUndo?: boolean; onApplied?: (result: T) => void } = {},
  ): Promise<T> {
    if (this.engine.needsCacheInit) await this.engine.prepareCachedEdit();
    if (this.engine.meta.readonly) throw new Error('database is read-only');
    const before = JSON.parse(JSON.stringify(this.engine.tables)) as DbTables;
    const epochBefore = this.engine.externalEpoch;
    // a rejected edit also gives back the temp ids it took (else memory's
    // counter runs ahead of the saved one with nothing to save)
    const tempIdBefore = this.engine.meta.nextTempId;
    const rollback = () => {
      this.engine.tables = before;
      this.engine.index.rebuild(before.node);
      this.engine.meta.nextTempId = tempIdBefore;
    };
    const ts = monotonicUtcNow();
    let result: T;
    let syncType: string | null;
    let payload: Record<string, unknown>;
    let after: DbTables;
    try {
      // Row stamps = the edit's sync timestamp (the server stamps with it too).
      ({ result, syncType, payload } = withFixedNow(ts, () => localFn(this.makeOpCtx())));
      if (syncType === null) {
        opts.onApplied?.(result);
        return result;
      }
      after = JSON.parse(JSON.stringify(this.engine.tables)) as DbTables;
    } catch (err) {
      rollback();
      throw err;
    }
    // The tree already includes this edit. History must not restore an older
    // snapshot until its outbox operation and undo entry agree.
    this.pendingEdits++;
    let op: SyncOp;
    try {
      this.onLocalChange?.();
      opts.onApplied?.(result);
      op = await this.engine.enqueueOp(syncType, payload, ts);
    } catch (err) {
      rollback();
      throw err;
    } finally {
      this.pendingEdits--;
    }
    if (opts.recordUndo !== false) {
      // Record in local undo stack (discarding redo branch)
      this.localUndo = [
        ...this.localUndo.filter((g) => g.undone === 0),
        { id: this.nextUndoId++, label, created_at: ts, undone: 0, before, after, opId: op.op_id, op, epoch: epochBefore },
      ];
    }
    if (this.engine.mode === 'local') {
      const nodes = diffEventNodes(before, after);
      this.localEvents.push({
        id: this.nextEventId++,
        created_at: ts,
        source: 'local',
        label,
        nodes,
        node_count: nodes.length,
      });
    }
    return result;
  }

  async fetchEvents(opts: EventLogQuery = {}): Promise<EventLogPage> {
    const limit = Math.max(1, Math.min(500, opts.limit ?? 100));
    if (this.engine.mode === 'local') {
      const q = (opts.q ?? '').trim().toLowerCase();
      const filtered: EventLogItem[] = [];
      for (let i = this.localEvents.length - 1; i >= 0; i--) {
        const ev = this.localEvents[i];
        if (opts.beforeId !== undefined && ev.id >= opts.beforeId) continue;
        if (opts.nodeId !== undefined && !ev.nodes.some((n) => n.id === opts.nodeId)) continue;
        if (q) {
          const hit =
            ev.label.toLowerCase().includes(q) ||
            ev.nodes.some((n) => n.name.toLowerCase().includes(q));
          if (!hit) continue;
        }
        filtered.push(ev);
        if (filtered.length > limit) break;
      }
      return {
        events: filtered.slice(0, limit),
        hasMore: filtered.length > limit,
      };
    }
    const qs = new URLSearchParams();
    qs.set('limit', String(limit));
    if (opts.nodeId !== undefined) qs.set('node_id', String(opts.nodeId));
    if (opts.source && opts.source !== 'all') qs.set('source', opts.source);
    if (opts.q && opts.q.trim()) qs.set('q', opts.q.trim());
    if (opts.beforeId !== undefined) qs.set('before_id', String(opts.beforeId));
    try {
      const resp = await this.engine.fetchFn(`${this.engine.apiBase}/api/events?${qs.toString()}`, {
        credentials: 'same-origin',
        cache: 'no-store',
      });
      if (!resp.ok) {
        return { events: [], hasMore: false, offline: resp.status === 503 };
      }
      const data = (await resp.json()) as EventLogResponse;
      return {
        events: data.events ?? [],
        hasMore: Boolean(data.has_more),
      };
    } catch {
      return { events: [], hasMore: false, offline: true };
    }
  }

  // ---- Undo / redo ----------------------------------------------------------

  private historyUnavailable(): HistoryResult | null {
    if (this.engine.meta.readonly) return { ok: false, message: 'database is read-only' };
    if (this.pendingEdits) return { ok: false, message: 'An edit is still saving. Try again in a moment.' };
    return null;
  }

  /** Send one control op (undo/redo/...) to the server now. */
  private async serverHistoryOp(type: string, payload: Record<string, unknown> = {}) {
    const ops = [{ op_id: this.engine.newOpId(), type, ts: monotonicUtcNow(), payload }];
    const clientId = await this.engine.ensureClientId();
    const body: Record<string, unknown> = { client_id: clientId, ops };
    if (this.engine.meta.fileUuid) body.file_uuid = this.engine.meta.fileUuid;
    const request: RequestInit = {
      method: 'POST',
      credentials: 'same-origin',
      headers: { 'Content-Type': 'application/json', Accept: 'application/json', 'X-Requested-With': 'treenode' },
      body: JSON.stringify(body),
    };
    // A lost reply can follow a committed undo. Retry the identical operation
    // once so the server returns the stored receipt instead of undoing twice.
    for (let attempt = 0; ; attempt++) {
      try {
        const resp = await this.engine.fetchFn(`${this.engine.apiBase}/api/sync/push`, request);
        const [r0] = (await readPush(resp, ops)).results;
        const error = r0.status === 'applied' ? null : r0.error || r0.reason || 'History operation failed';
        return { r0, error };
      } catch (error) {
        if (error instanceof SyncProtocolError) return { r0: undefined, error: error.message };
        if (attempt > 0) {
          return { r0: undefined, error: 'Could not confirm the history change. Reconnect and check history before retrying.' };
        }
      }
    }
  }

  /** Online with nothing queued: the server's history is authoritative. */
  private useServerHistory(status: string): boolean {
    return this.engine.mode !== 'local' && status !== 'offline' && this.engine.outbox.length === 0;
  }

  private async restore(tables: DbTables): Promise<void> {
    this.engine.tables = JSON.parse(JSON.stringify(tables)) as DbTables;
    this.engine.index.rebuild(this.engine.tables.node);
    // Undoing the final queued edit leaves an empty outbox in memory, but
    // the old outbox on disk could still replay that edit on the next open.
    await this.engine.saveAfterChange();
    if (this.engine.hasPendingSave) await this.engine.flush();
  }

  async undo(status = this.engine.status): Promise<HistoryResult> {
    if (this.engine.needsCacheInit) await this.engine.prepareCachedEdit();
    const unavailable = this.historyUnavailable();
    if (unavailable) return unavailable;
    if (this.useServerHistory(status)) {
      try {
        const { r0, error } = await this.serverHistoryOp('undo');
        if (error) return { ok: false, message: error };
        await this.engine.syncNow({ force: true });
        return { ok: true, message: r0?.label ? `undid: ${r0.label}` : 'nothing to undo' };
      } catch (error) {
        return { ok: false, message: String(error) };
      }
    }
    const active = [...this.localUndo].reverse().find((g) => g.undone === 0);
    if (!active) return { ok: true, message: 'nothing to undo' };
    const blocked = this.localUndoBlocked([active], 'undo');
    if (blocked) return blocked;
    this.applyLocalHistory([active], 'undo');
    await this.restore(active.before);
    return { ok: true, message: `undid: ${active.label}` };
  }

  /**
   * Local undo/redo restores whole-table snapshots, which is only right while
   * nothing from the server has been applied since: for a server-backed DB,
   * only for edits still queued (pulls wait until the outbox is empty), and
   * redo only for edits undone that way. Returns why not, or null if allowed.
   */
  private localUndoBlocked(entries: LocalUndoEntry[], dir: 'undo' | 'redo'): HistoryResult | null {
    const stale = entries.find((g) => g.epoch !== undefined && g.epoch !== this.engine.externalEpoch);
    if (stale) {
      return {
        ok: false,
        message: `can't ${dir} '${stale.label}' — newer changes have been synced since`,
      };
    }
    if (this.engine.mode === 'local') return null;
    if (dir === 'undo') {
      const syncing = entries.find((g) => g.opId && this.engine.inFlightPushIds.has(g.opId));
      if (syncing) {
        return {
          ok: false,
          message: `can't undo '${syncing.label}' while it is syncing — try again in a moment`,
        };
      }
    }
    const queued = new Set(this.engine.outbox.map((o) => o.op_id));
    const bad = entries.find((g) => (dir === 'undo' ? !g.opId || !queued.has(g.opId) : !g.requeue || !g.op));
    if (!bad) return null;
    return {
      ok: false,
      message: `can't ${dir} '${bad.label}' without the server (it is already synced) — try again when online`,
    };
  }

  /** Mark entries undone/redone and take their ops out of / back into the outbox. */
  private applyLocalHistory(entries: LocalUndoEntry[], dir: 'undo' | 'redo'): void {
    const e = this.engine;
    if (dir === 'undo') {
      const ids = new Set(entries.map((g) => g.opId));
      for (const g of entries) {
        g.undone = 1;
        if (e.mode !== 'local') g.requeue = true;
        else {
          const nodes = diffEventNodes(g.after, g.before);
          this.localEvents.push({
            id: this.nextEventId++,
            created_at: monotonicUtcNow(),
            source: 'local',
            label: `Undo: ${g.label}`,
            nodes,
            node_count: nodes.length,
          });
        }
      }
      e.outbox = e.outbox.filter((o) => !ids.has(o.op_id));
    } else {
      for (const g of [...entries].sort((a, b) => a.id - b.id)) {
        g.undone = 0;
        if (g.requeue && g.op && !e.outbox.some((o) => o.op_id === g.op!.op_id)) e.outbox = [...e.outbox, g.op];
        g.requeue = false;
        if (e.mode === 'local') {
          const nodes = diffEventNodes(g.before, g.after);
          this.localEvents.push({
            id: this.nextEventId++,
            created_at: monotonicUtcNow(),
            source: 'local',
            label: `Redo: ${g.label}`,
            nodes,
            node_count: nodes.length,
          });
        }
      }
    }
  }

  async redo(status = this.engine.status): Promise<HistoryResult> {
    if (this.engine.needsCacheInit) await this.engine.prepareCachedEdit();
    const unavailable = this.historyUnavailable();
    if (unavailable) return unavailable;
    if (this.useServerHistory(status)) {
      try {
        const { r0, error } = await this.serverHistoryOp('redo');
        if (error) return { ok: false, message: error };
        await this.engine.syncNow({ force: true });
        return { ok: true, message: r0?.label ? `redid: ${r0.label}` : 'nothing to redo' };
      } catch (error) {
        return { ok: false, message: String(error) };
      }
    }
    const undone = this.localUndo.find((g) => g.undone === 1);
    if (!undone) return { ok: true, message: 'nothing to redo' };
    const blocked = this.localUndoBlocked([undone], 'redo');
    if (blocked) return blocked;
    this.applyLocalHistory([undone], 'redo');
    await this.restore(undone.after);
    if (this.engine.mode !== 'local') void this.engine.syncNow();
    return { ok: true, message: `redid: ${undone.label}` };
  }

  async undoTo(groupId: number, status = this.engine.status): Promise<HistoryResult> {
    if (this.engine.needsCacheInit) await this.engine.prepareCachedEdit();
    const unavailable = this.historyUnavailable();
    if (unavailable) return unavailable;
    if (this.useServerHistory(status)) {
      try {
        const { r0, error } = await this.serverHistoryOp('undo_to', { group_id: groupId });
        if (error) return { ok: false, message: error };
        await this.engine.syncNow({ force: true });
        const steps = r0?.steps ?? 0;
        return { ok: true, steps, message: steps ? `jumped ${steps} step(s)` : 'already at that point' };
      } catch (error) {
        return { ok: false, message: String(error) };
      }
    }
    const idx = this.localUndo.findIndex((g) => g.id === groupId);
    if (idx < 0) return { ok: false, message: 'history entry not found' };
    const target = this.localUndo[idx];
    const dir: 'undo' | 'redo' = target.undone === 0 ? 'undo' : 'redo';
    const entries =
      dir === 'undo'
        ? this.localUndo.slice(idx + 1).filter((g) => g.undone === 0)
        : this.localUndo.slice(0, idx + 1).filter((g) => g.undone === 1);
    if (entries.length === 0) return { ok: true, steps: 0, message: 'already at that point' };
    const blocked = this.localUndoBlocked(entries, dir);
    if (blocked) return blocked;
    this.applyLocalHistory(entries, dir);
    // The target itself can predate a pull. Only the entries being undone
    // have passed the epoch check, so use the first of their snapshots.
    await this.restore(dir === 'undo' ? entries[0].before : target.after);
    if (dir === 'redo' && this.engine.mode !== 'local') void this.engine.syncNow();
    const steps = entries.length;
    return { ok: true, steps, message: `jumped ${steps} step(s)` };
  }

  async clearUndo(status = this.engine.status): Promise<HistoryResult> {
    if (this.engine.needsCacheInit) await this.engine.prepareCachedEdit();
    const unavailable = this.historyUnavailable();
    if (unavailable) return unavailable;
    if (this.useServerHistory(status)) {
      try {
        const { error } = await this.serverHistoryOp('undo.clear');
        if (error) return { ok: false, message: error };
        this.localUndo = [];
        await this.engine.syncNow({ force: true });
        return { ok: true, message: 'history cleared' };
      } catch (error) {
        return { ok: false, message: String(error) };
      }
    }
    this.localUndo = [];
    return { ok: true, message: 'history cleared' };
  }

  // ---- Commands (domain op + sync message) ----------------------------------
  //
  // Each command applies one domain op and queues the sync message the server
  // expects for it (core/sync.py). Payloads must stay identical to what the
  // server applies; temp ids are the locally allocated ids.

  /** Run one op as a command: label, op returning [result, syncType, payload]. */
  private cmd<T>(
    label: string,
    opts: CmdOpts<T> | undefined,
    fn: (ctx: ops.OpContext) => [T, string | null, Record<string, unknown>],
    recordUndo = true,
  ): Promise<T> {
    return this.mutate(
      opts?.label ?? label,
      (ctx) => {
        const [result, syncType, payload] = fn(ctx);
        return { result, syncType, payload };
      },
      { recordUndo, onApplied: opts?.onApplied },
    );
  }

  // -- nodes --

  createNode(
    name: string,
    where: { parentId?: number | null; position?: number | null; typeId?: number | null } = {},
    opts?: CmdOpts<number>,
  ): Promise<number> {
    const parentId = where.parentId ?? null;
    const position = where.position ?? null;
    const typeId = where.typeId ?? null;
    return this.cmd(`Create '${name}'`, opts, (ctx) => {
      const id = ops.createNode(ctx, name, parentId, position, typeId);
      return [id, 'node.create', {
        temp_id: id,
        name,
        parent_id: parentId,
        ...(position !== null ? { position, before_id: nextSibling(ctx.tables, id) } : {}),
        ...(parentId !== null || typeId !== null ? { type_id: ctx.index.get(id)!.type_id } : {}),
      }];
    });
  }

  renameNode(nodeId: number, name: string, opts?: CmdOpts<void>): Promise<void> {
    return this.cmd(`Rename to '${name}'`, opts, (ctx) => {
      ops.renameNode(ctx, nodeId, name);
      return [undefined, 'node.rename', { node_id: nodeId, name }];
    });
  }

  setNodeFavourite(nodeId: number, favourite: boolean, opts?: CmdOpts<void>): Promise<void> {
    return this.cmd('Set node favourite', opts, (ctx) => {
      ops.setNodeFavourite(ctx, nodeId, favourite);
      return [undefined, 'node.set_favourite', { node_id: nodeId, favourite }];
    });
  }

  setNotes(nodeId: number, notes: string, opts?: CmdOpts<void>): Promise<void> {
    return this.cmd('Edit notes', opts, (ctx) => {
      ops.setNotes(ctx, nodeId, notes);
      return [undefined, 'node.set_notes', { node_id: nodeId, notes }];
    });
  }

  /** The subtree notes document of a node (domain/subtreedoc.ts), for editSubtree. */
  subtreeDoc(rootId: number): string {
    return subtreedoc.render(this.engine, this.resolveId('node', rootId));
  }

  /**
   * Check a subtree notes document against the one it was opened from and
   * work out its changes (throws SubtreeDocError). Ids rendered while they
   * were temporary (offline-created nodes) are mapped to their server ids.
   */
  planSubtreeEdit(rootId: number, text: string, baseText: string): subtreedoc.Plan {
    const fix = (secs: subtreedoc.Section[]) =>
      secs.map((s) => (s.id === null ? s : { ...s, id: this.resolveId('node', s.id) }));
    const root = this.resolveId('node', rootId);
    return subtreedoc.plan(this.engine, root, fix(subtreedoc.parse(text)), fix(subtreedoc.parse(baseText)));
  }

  /**
   * Save a subtree notes document (domain/subtreedoc.ts): changed names and
   * notes plus new nodes, as one undo step. `baseText` is the document as it
   * was opened, so only what the user changed is written. Resolves to the new
   * node ids, or null when nothing changed. Throws SubtreeDocError on a bad document.
   */
  editSubtree(rootId: number, text: string, baseText: string, opts?: CmdOpts<number[] | null>): Promise<number[] | null> {
    let p: subtreedoc.Plan;
    try {
      p = this.planSubtreeEdit(rootId, text, baseText);
    } catch (err) {
      return Promise.reject(err);
    }
    if (subtreedoc.planIsEmpty(p)) return Promise.resolve(null);
    return this.cmd('Edit subtree notes', opts, (ctx) => {
      const { created, payload } = subtreedoc.applyPlan(ctx, p);
      return [created, 'node.edit_subtree', payload as unknown as Record<string, unknown>];
    });
  }

  /** Replace a node's manual tags (raw list, e.g. ['#home', 'errand']). */
  setManualTags(nodeId: number, rawTags: string[], opts?: CmdOpts<void>): Promise<void> {
    return this.cmd('Edit tags', opts, (ctx) => {
      const diff = ops.setManualTags(ctx, nodeId, rawTags);
      return [undefined, 'node.set_tags', { node_id: nodeId, add: diff.add, remove: diff.remove }];
    });
  }

  bulkEditTags(
    ids: number[],
    add: string[],
    remove: string[],
    opts?: CmdOpts<{ add: string[]; remove: string[] }>,
  ): Promise<{ add: string[]; remove: string[] }> {
    return this.cmd('Edit tags', opts, (ctx) => {
      const res = ops.bulkEditManualTags(ctx, ids, add, remove);
      return [res, 'node.bulk_tags', { ids, add: res.add, remove: res.remove }];
    });
  }

  renameTag(oldTag: string, newTag: string, includeNested: boolean, opts?: CmdOpts<number>): Promise<number> {
    return this.cmd(`Rename #${oldTag} to #${newTag}`, opts, (ctx) => {
      const n = ops.renameTag(ctx, oldTag, newTag, includeNested);
      return [n, 'tag.rename', { old: oldTag, new: newTag, include_nested: includeNested }];
    });
  }

  changeNodeType(ids: number[], typeId: number, opts?: CmdOpts<void>): Promise<void> {
    return this.cmd(`Change type of ${plural(ids.length, 'node')}`, opts, (ctx) => {
      ops.changeNodeType(ctx, ids, typeId);
      return [undefined, 'node.change_type', { ids, type_id: typeId, default_currency: ctx.defaultCurrency }];
    });
  }

  moveNodes(
    ids: number[],
    parentId: number | null,
    position: number | null = null,
    opts?: CmdOpts<number[]>,
  ): Promise<number[]> {
    return this.cmd(`Move ${plural(ids.length, 'node')}`, opts, (ctx) => {
      const res = ops.moveNodes(ctx, ids, parentId, position);
      const anchor = position !== null && res.length > 0 ? { before_id: nextSibling(ctx.tables, res[res.length - 1]) } : {};
      return [res, 'node.move', { ids: res, parent_id: parentId, ...(position !== null ? { position } : {}), ...anchor }];
    });
  }

  /** Move among siblings; resolves to whether anything moved. */
  shiftNodes(ids: number[], delta: number, opts?: CmdOpts<boolean>): Promise<boolean> {
    return this.cmd(delta < 0 ? 'Move up' : 'Move down', opts, (ctx) => {
      const moved: number[] = [];
      const changed = ops.shiftNodes(ctx, ids, delta, moved);
      return [changed, changed ? 'node.shift' : null, {
        ids: moved, delta,
        parent_ids: moved.map((i) => ctx.index.get(i)!.parent_id),
        before_ids: moved.map((i) => nextSibling(ctx.tables, i)),
      }];
    });
  }

  indentNodes(ids: number[], opts?: CmdOpts<void>): Promise<void> {
    return this.cmd(`Indent ${plural(ids.length, 'node')}`, opts, (ctx) => {
      const moved = ops.indentNodes(ctx, ids);
      // The parents chosen here: the server's previous sibling may differ.
      const parentIds = moved.map((i) => ctx.index.get(i)!.parent_id);
      return [undefined, moved.length ? 'node.indent' : null, { ids: moved, parent_ids: parentIds }];
    });
  }

  outdentNodes(ids: number[], opts?: CmdOpts<void>): Promise<void> {
    return this.cmd(`Outdent ${plural(ids.length, 'node')}`, opts, (ctx) => {
      const moved = ops.outdentNodes(ctx, ids);
      // Where each node went: "after its parent" is re-resolved on the server.
      const parentIds = moved.map((i) => ctx.index.get(i)!.parent_id);
      const beforeIds = moved.map((i) => nextSibling(ctx.tables, i));
      return [undefined, moved.length ? 'node.outdent' : null, { ids: moved, parent_ids: parentIds, before_ids: beforeIds }];
    });
  }

  /** Copy subtrees (deep) or single nodes under parentId at position; resolves to the new root ids. */
  cloneNodes(
    ids: number[],
    parentId: number | null,
    position: number,
    deep = true,
    opts?: CmdOpts<number[]>,
  ): Promise<number[]> {
    return this.cmd(`Clone ${ids.length} node(s)`, opts, (ctx) => {
      const beforeInv = snapshotInventoryLengths(ctx.tables);
      const allocOrder = new Map<number, number>();
      let allocSeq = 0;
      const trackedCtx: ops.OpContext = {
        ...ctx,
        allocId: () => {
          const id = ctx.allocId();
          allocOrder.set(id, allocSeq++);
          return id;
        },
      };
      const nodeIds: number[] = [];
      const defIds: number[] = [];
      const created = ops.cloneNodes(trackedCtx, ids, parentId, position, deep, { nodeIds, defIds });
      const { import_digest: cloneDigest } = buildImportInventory(ctx.tables, beforeInv, allocOrder);
      return [created, 'node.clone', {
        ids,
        parent_id: parentId,
        position,
        before_id: created.length > 0 ? nextSibling(ctx.tables, created[created.length - 1]) : null,
        deep,
        temp_ids: created,
        temp_node_ids: nodeIds,
        temp_def_ids: defIds,
        clone_digest: cloneDigest,
      }];
    });
  }

  sortChildren(parentId: number | null, key = 'name', descending = false, opts?: CmdOpts<void>): Promise<void> {
    return this.cmd(`Sort by ${key}`, opts, (ctx) => {
      ops.sortChildren(ctx, parentId, key, descending);
      return [undefined, 'node.sort', { parent_id: parentId, key, descending }];
    });
  }

  /** Create nodes from indented text lines; resolves to the new top-level ids. */
  pasteOutline(
    text: string,
    parentId: number | null,
    opts?: CmdOpts<number[]> & ops.PastePlacement,
  ): Promise<number[]> {
    const where = opts?.where;
    const targetId = opts?.targetId ?? null;
    return this.cmd('Paste outline', opts, (ctx) => {
      const beforeInv = snapshotInventoryLengths(ctx.tables);
      const allocOrder = new Map<number, number>();
      let allocSeq = 0;
      const trackedCtx: ops.OpContext = {
        ...ctx,
        allocId: () => {
          const id = ctx.allocId();
          allocOrder.set(id, allocSeq++);
          return id;
        },
      };
      const created = ops.pasteOutline(
        trackedCtx,
        text,
        parentId,
        where ? { where, targetId } : undefined,
      );
      const payload: Record<string, unknown> = { parent_id: parentId, text };
      if (where) payload.where = where;
      if (targetId !== null) {
        payload.target_id = targetId;
        // Where to put it if the target is gone when the server replays this.
        if (where === 'below' || where === 'above') payload.parent_id = ctx.index.get(targetId)!.parent_id;
      }
      if (this.engine.mode !== 'local') {
        Object.assign(payload, buildImportInventory(ctx.tables, beforeInv, allocOrder));
      }
      return [created, 'node.paste_outline', payload];
    });
  }

  importText(fmt: 'opml' | 'md' | 'csv', text: string, parentId: number | null, opts?: CmdOpts<number[]>): Promise<number[]> {
    return this.cmd(`Import ${fmt}`, opts, (ctx) => {
      const beforeInv = snapshotInventoryLengths(ctx.tables);
      const allocOrder = new Map<number, number>();
      let allocSeq = 0;
      const trackedCtx: ops.OpContext = {
        ...ctx,
        allocId: () => {
          const id = ctx.allocId();
          allocOrder.set(id, allocSeq++);
          return id;
        },
      };
      const created =
        fmt === 'opml' ? importOpml(trackedCtx, text, parentId) : fmt === 'md' ? importMarkdown(trackedCtx, text, parentId) : importCsv(trackedCtx, text, parentId);
      const payload: Record<string, unknown> = {
        fmt,
        parent_id: parentId,
        text,
        ...(fmt === 'csv' ? { default_currency: ctx.defaultCurrency } : {}),
      };
      if (this.engine.mode !== 'local') {
        Object.assign(payload, buildImportInventory(ctx.tables, beforeInv, allocOrder));
      }
      return [created, 'node.import_text', payload];
    });
  }

  /** Add a sibling below the last of ids continuing the name pattern; resolves to its id and name. */
  fillSeries(ids: number[], opts?: CmdOpts<{ id: number; name: string }>): Promise<{ id: number; name: string }> {
    return this.cmd('Fill series', opts, (ctx) => {
      const r = ops.fillSeries(ctx, ids);
      return [{ id: r.id, name: r.name }, 'node.create', {
        temp_id: r.id,
        name: r.name,
        parent_id: r.parentId,
        position: r.position,
        before_id: nextSibling(ctx.tables, r.id),
        type_id: r.typeId,
        ...(r.tags.length > 0 ? { tags: r.tags } : {}),
      }];
    });
  }

  /** The fill preview: add `names` below the last of ids (one undo step). */
  fillSeriesNames(
    ids: number[],
    names: string[],
    opts?: CmdOpts<number[]> & { carryUncompleted?: boolean; carryMode?: ops.CarryMode },
  ): Promise<number[]> {
    const carry = Boolean(opts?.carryUncompleted);
    const carryMode: ops.CarryMode = opts?.carryMode ?? 'copy';
    return this.cmd('Fill series', opts, (ctx) => {
      const beforeInv = snapshotInventoryLengths(ctx.tables);
      const allocOrder = new Map<number, number>();
      let allocSeq = 0;
      const trackedCtx: ops.OpContext = carry ? {
        ...ctx,
        allocId: () => {
          const id = ctx.allocId();
          allocOrder.set(id, allocSeq++);
          return id;
        },
      } : ctx;
      const r = ops.fillSeriesNames(trackedCtx, ids, names, carry, carryMode);
      const carryDigest = r.carryFromId !== null
        ? buildImportInventory(ctx.tables, beforeInv, allocOrder).import_digest
        : undefined;
      return [r.ids, 'node.fill_series', {
        temp_ids: r.ids,
        names,
        parent_id: r.parentId,
        position: r.position,
        before_id: r.ids.length > 0 ? nextSibling(ctx.tables, r.ids[r.ids.length - 1]) : null,
        type_id: r.typeId,
        ...(r.tags.length > 0 ? { tags: r.tags } : {}),
        ...(r.carryFromId !== null ? {
          carry_from_id: r.carryFromId,
          carry_mode: r.carryMode ?? carryMode,
          carry_temp_ids: r.carriedNodeIds,
          carry_def_temp_ids: r.carriedDefIds,
          ...(carryDigest ? { carry_digest: carryDigest } : {}),
        } : {}),
      }];
    });
  }

  // -- trash --

  trashNodes(ids: number[], opts?: CmdOpts<void>): Promise<void> {
    return this.cmd(`Delete ${plural(ids.length, 'node')}`, opts, (ctx) => {
      ops.trashNodes(ctx, ids);
      return [undefined, 'node.trash', { ids }];
    });
  }

  /** Restore from trash; resolves to the ids that went to top level (old parent gone). */
  restoreNodes(ids: number[], opts?: CmdOpts<number[]>): Promise<number[]> {
    return this.cmd(`Restore ${plural(ids.length, 'node')}`, opts, (ctx) => {
      const fallback = ops.restoreNodes(ctx, ids);
      return [fallback, 'node.restore', { ids }];
    });
  }

  restoreBatch(batch: number, opts?: CmdOpts<{ ids: number[]; fallback: number[] }>): Promise<{ ids: number[]; fallback: number[] }> {
    return this.cmd(`Restore batch ${batch}`, opts, (ctx) => {
      const r = ops.restoreBatch(ctx, batch);
      return [r, 'node.restore', { ids: r.ids }];
    });
  }

  purgeNodes(ids: number[], opts?: CmdOpts<void>): Promise<void> {
    return this.cmd(`Purge ${plural(ids.length, 'node')}`, opts, (ctx) => {
      ops.purgeNodes(ctx, ids);
      return [undefined, 'node.purge', { ids }];
    });
  }

  /** Resolves to the number of items purged. */
  emptyTrash(opts?: CmdOpts<number>): Promise<number> {
    if (ops.trashItems(this.tables).length === 0) return Promise.resolve(0);
    return this.cmd('Empty trash', opts, (ctx) => {
      const ids = ops.trashItems(ctx.tables).map((r) => r.id);
      if (ids.length > 0) ops.purgeNodes(ctx, ids);
      return [ids.length, 'node.purge', { ids }];
    });
  }

  // -- field values --

  setFieldValue(nodeId: number, defId: number, raw: string, opts?: CmdOpts<void>): Promise<void> {
    return this.cmd('Set field', opts, (ctx) => {
      ops.setFieldValue(ctx, nodeId, defId, raw);
      return [undefined, 'field_value.set', {
        node_id: nodeId,
        def_id: defId,
        value_kind: ctx.tables.field_def.find((d) => d.id === defId)?.kind,
        value: fieldInput(ctx, nodeId, defId, raw),
        default_currency: ctx.defaultCurrency,
      }];
    });
  }

  /** Cycle a checkbox field (unchecked -> checked [-> cancelled]); resolves to the new state. */
  toggleFieldValue(nodeId: number, defId: number, opts?: CmdOpts<unknown>): Promise<unknown> {
    return this.cmd('Set field', opts, (ctx) => {
      const next = ops.toggleFieldValue(ctx, nodeId, defId);
      return [next, 'field_value.set', {
        node_id: nodeId, def_id: defId, value: checkboxRaw(next),
        value_kind: ctx.tables.field_def.find((d) => d.id === defId)?.kind,
      }];
    });
  }

  clearFieldValue(nodeId: number, defId: number, opts?: CmdOpts<void>): Promise<void> {
    return this.cmd('Clear field', opts, (ctx) => {
      ops.clearFieldValue(ctx, nodeId, defId);
      return [undefined, 'field_value.clear', { node_id: nodeId, def_id: defId }];
    });
  }

  updateSheet(nodeId: number, defId: number, sheetJson: string, opts?: CmdOpts<void>): Promise<void> {
    const label = opts?.label ?? 'Edit sheet';
    return this.cmd(label, opts, (ctx) => {
      ops.updateSheet(ctx, nodeId, defId, sheetJson);
      return [undefined, 'sheet.update', { node_id: nodeId, def_id: defId, sheet_json: sheetJson, label }];
    });
  }

  // -- field definitions --

  /** Add a field to a type or a node (ad-hoc); for a node, optionally set its value too. Resolves to the def id. */
  addFieldDef(
    ownerKind: 'type' | 'node',
    ownerId: number,
    name: string,
    kind: FieldKind,
    fieldOpts: Record<string, unknown> = {},
    value?: string,
    opts?: CmdOpts<number>,
  ): Promise<number> {
    return this.cmd(`Add field '${name}'`, opts, (ctx) => {
      const id = ops.addFieldDef(ctx, ownerKind, ownerId, name, kind, fieldOpts);
      const hasValue = value !== undefined && pyStrip(value) !== '';
      if (hasValue && ownerKind === 'node') ops.setFieldValue(ctx, ownerId, id, value);
      return [id, 'field_def.add', {
        temp_id: id,
        owner_kind: ownerKind,
        owner_id: ownerId,
        name,
        kind,
        default_currency: ctx.defaultCurrency,
        ...(hasValue && ownerKind === 'node' ? { value: fieldInput(ctx, ownerId, id, value) } : {}),
        ...fieldOptions(ctx, id, fieldOpts),
      }];
    });
  }

  updateFieldDef(defId: number, name: string, kind: FieldKind, fieldOpts: Record<string, unknown>, opts?: CmdOpts<void>): Promise<void> {
    return this.cmd('Edit field', opts, (ctx) => {
      const prevKind = ctx.tables.field_def.find((d) => d.id === defId)?.kind;
      const conversions = new Map<string, string>();
      ops.updateFieldDef(ctx, defId, { name, kind, opts: fieldOpts }, conversions);
      return [undefined, 'field_def.update', {
        def_id: defId,
        name,
        kind,
        default_currency: ctx.defaultCurrency,
        ...fieldOptions(ctx, defId, fieldOpts, prevKind !== kind),
        ...(conversions.size ? { date_conversions: Object.fromEntries(conversions) } : {}),
      }];
    });
  }

  deleteFieldDef(defId: number, opts?: CmdOpts<void>): Promise<void> {
    return this.cmd('Delete field', opts, (ctx) => {
      ops.deleteFieldDef(ctx, defId);
      return [undefined, 'field_def.delete', { def_id: defId }];
    });
  }

  /** Override an inherited field on a type (fieldOpts null: reset the override). */
  setFieldOverride(typeId: number, baseDefId: number, fieldOpts: Record<string, unknown> | null, opts?: CmdOpts<void>): Promise<void> {
    return this.cmd('Override field', opts, (ctx) => {
      const beforeIds = new Set(ctx.tables.field_def.map((d) => d.id));
      ops.setFieldOverride(ctx, typeId, baseDefId, fieldOpts);
      const created = ctx.tables.field_def.find(
        (d) => !beforeIds.has(d.id) && d.owner_kind === 'type' && d.owner_id === typeId && d.overrides_def_id === baseDefId,
      );
      return [undefined, 'field_def.override', {
        type_id: typeId,
        base_def_id: baseDefId,
        default_currency: ctx.defaultCurrency,
        ...(created ? { temp_id: created.id } : {}),
        ...(fieldOpts === null ? { reset: true } : fieldOptions(ctx, created?.id ?? baseDefId, fieldOpts)),
      }];
    });
  }

  /** Turn a node's ad-hoc field into a field of a type; resolves to the new def id. */
  promoteField(adhocDefId: number, typeId?: number, opts?: CmdOpts<number>): Promise<number> {
    return this.cmd('Promote field', opts, (ctx) => {
      const adhoc = ctx.tables.field_def.find((d) => d.id === adhocDefId);
      const resolvedTypeId = typeId ?? ctx.tables.node.find((n) => n.id === adhoc?.owner_id)?.type_id;
      const id = ops.promoteField(ctx, adhocDefId, typeId);
      return [id, 'field_def.promote', {
        temp_id: id,
        adhoc_def_id: adhocDefId,
        default_currency: ctx.defaultCurrency,
        ...(resolvedTypeId !== undefined ? { type_id: resolvedTypeId } : {}),
      }];
    });
  }

  /** Move a field (with its value) to another node; resolves to the new def id. */
  moveFieldToNode(srcNodeId: number, defId: number, dstNodeId: number, opts?: CmdOpts<number>): Promise<number> {
    return this.cmd('Move field', opts, (ctx) => {
      const beforeDefs = new Set(ctx.tables.field_def.map((d) => d.id));
      const id = ops.moveFieldToNode(ctx, srcNodeId, defId, dstNodeId);
      return [id, 'field_def.move_to_node', {
        src_node_id: srcNodeId,
        def_id: defId,
        dst_node_id: dstNodeId,
        ...(!beforeDefs.has(id) ? { temp_id: id } : {}),
      }];
    });
  }

  addAdhocFieldToMany(
    ids: number[],
    name: string,
    kind: FieldKind,
    value: string | null,
    fieldOpts: Record<string, unknown> = {},
    opts?: CmdOpts<{ added: number; skipped: number; tempIds: Record<string, number> }>,
  ): Promise<{ added: number; skipped: number; tempIds: Record<string, number> }> {
    return this.cmd(`Add field '${name}' to ${plural(ids.length, 'node')}`, opts, (ctx) => {
      const r = ops.addAdhocFieldToMany(ctx, ids, name, kind, value, fieldOpts);
      const [owner, defId] = Object.entries(r.tempIds)[0];
      const input = value && pyStrip(value) ? fieldInput(ctx, Number(owner), defId, value) : value;
      return [r, 'field_def.bulk_add', {
        ids: ids.filter((id) => Object.hasOwn(r.tempIds, id)), name, kind, value: input,
        default_currency: ctx.defaultCurrency,
        temp_ids: r.tempIds, ...fieldOptions(ctx, defId, fieldOpts),
      }];
    });
  }

  /** Resolves to the number of nodes the field was deleted from. */
  deleteAdhocFieldFromMany(ids: number[], name: string, opts?: CmdOpts<number>): Promise<number> {
    return this.cmd(`Delete field '${name}' from ${plural(ids.length, 'node')}`, opts, (ctx) => {
      const deleted = new Map<number, number>();
      const n = ops.deleteAdhocFieldFromMany(ctx, ids, name, deleted);
      return [n, 'field_def.bulk_delete', { ids: [...deleted.keys()], def_ids: [...deleted.values()], name }];
    });
  }

  // -- types --

  createType(name: string, parentId: number, opts?: CmdOpts<number>): Promise<number> {
    return this.cmd(`Create type '${name}'`, opts, (ctx) => {
      const id = ops.createType(ctx, name, parentId);
      return [id, 'type.create', { temp_id: id, name, parent_id: parentId }];
    });
  }

  renameType(typeId: number, name: string, opts?: CmdOpts<void>): Promise<void> {
    return this.cmd(`Rename type to '${name}'`, opts, (ctx) => {
      ops.renameType(ctx, typeId, name);
      return [undefined, 'type.rename', { type_id: typeId, name }];
    });
  }

  moveType(typeId: number, parentId: number, opts?: CmdOpts<void>): Promise<void> {
    return this.cmd('Move type', opts, (ctx) => {
      ops.moveType(ctx, typeId, parentId);
      return [undefined, 'type.move', { type_id: typeId, parent_id: parentId, default_currency: ctx.defaultCurrency }];
    });
  }

  shiftType(typeId: number, direction: 'up' | 'down', opts?: CmdOpts<boolean>): Promise<boolean> {
    return this.cmd('Move type', opts, (ctx) => {
      const moved = ops.shiftType(ctx, typeId, direction);
      const parentId = ctx.tables.type.find((t) => t.id === typeId)!.parent_id;
      return [moved, moved ? 'type.shift' : null, {
        type_id: typeId, direction, parent_id: parentId,
        next_id: nextInList(ctx.tables.type.filter((t) => t.parent_id === parentId), typeId),
      }];
    });
  }

  /** Delete a type; its nodes get the parent type. */
  deleteType(typeId: number, opts?: CmdOpts<void>): Promise<void> {
    return this.cmd('Delete type', opts, (ctx) => {
      ops.deleteType(ctx, typeId);
      return [undefined, 'type.delete', { type_id: typeId, reassign: true }];
    });
  }

  setTypeStyle(typeId: number, icon: string | null, color: string | null, tags: string[], opts?: CmdOpts<void>): Promise<void> {
    return this.cmd('Edit type', opts, (ctx) => {
      const changes = ops.setTypeStyle(ctx, typeId, icon, color, tags);
      return [undefined, 'type.style', { type_id: typeId, ...changes }];
    });
  }

  setTypeChildType(typeId: number, childTypeId: number | null, opts?: CmdOpts<void>): Promise<void> {
    return this.cmd('Set child type', opts, (ctx) => {
      ops.setTypeChildType(ctx, typeId, childTypeId);
      return [undefined, 'type.child_type', { type_id: typeId, child_type_id: childTypeId }];
    });
  }

  // -- bookmarks & saved searches --

  /** Resolves to the new bookmark id. */
  setBookmark(nodeId: number, opts?: CmdOpts<number>): Promise<number> {
    return this.cmd('Set bookmark', opts, (ctx) => {
      const bid = ops.setBookmark(ctx, nodeId);
      return [bid, 'bookmark.add', { temp_id: bid, node_id: nodeId }];
    });
  }

  deleteBookmark(bookmarkId: number, opts?: CmdOpts<void>): Promise<void> {
    return this.cmd('Delete bookmark', opts, (ctx) => {
      ops.deleteBookmark(ctx, bookmarkId);
      return [undefined, 'bookmark.delete', { bookmark_id: bookmarkId }];
    });
  }

  renameBookmark(bookmarkId: number, name: string, opts?: CmdOpts<void>): Promise<void> {
    return this.cmd('Rename bookmark', opts, (ctx) => {
      ops.renameBookmark(ctx, bookmarkId, name);
      return [undefined, 'bookmark.rename', { bookmark_id: bookmarkId, name }];
    });
  }

  setBookmarkLetter(bookmarkId: number, letter: string | null, opts?: CmdOpts<void>): Promise<void> {
    return this.cmd(letter ? `Assign bookmark '${letter}` : 'Clear bookmark shortcut', opts, (ctx) => {
      ops.setBookmarkLetter(ctx, bookmarkId, letter);
      return [undefined, 'bookmark.set_letter', { bookmark_id: bookmarkId, letter }];
    });
  }

  shiftBookmark(bookmarkId: number, delta: number, opts?: CmdOpts<boolean>): Promise<boolean> {
    return this.cmd('Reorder bookmark', opts, (ctx) => {
      const moved = ops.shiftBookmark(ctx, bookmarkId, delta);
      return [moved, moved ? 'bookmark.shift' : null, {
        bookmark_id: bookmarkId, delta, next_id: nextInList(ctx.tables.bookmark, bookmarkId),
      }];
    });
  }

  /** Resolves to the new search id and its current matches. */
  saveSearch(
    name: string,
    query: string,
    viewMode?: 'list' | 'tree',
    opts?: CmdOpts<{ id: number; hits: number[] }>,
  ): Promise<{ id: number; hits: number[] }> {
    return this.cmd(`Save search '${name}'`, opts, (ctx) => {
      const beforeIds = new Set(ctx.tables.saved_search.map((s) => s.id));
      const r = ops.saveSearch(ctx, name, query, viewMode);
      if (beforeIds.has(r.id)) {
        const payload: Record<string, unknown> = { search_id: r.id, query };
        if (viewMode !== undefined) payload.view_mode = viewMode;
        return [r, 'saved_search.update', payload];
      }
      const payload: Record<string, unknown> = { temp_id: r.id, name, query };
      if (viewMode !== undefined) payload.view_mode = viewMode;
      return [r, 'saved_search.save', payload];
    });
  }

  updateSavedSearch(searchId: number, name: string, query: string, opts?: CmdOpts<void>): Promise<void> {
    return this.cmd('Edit saved search', opts, (ctx) => {
      const row = ctx.tables.saved_search.find((s) => s.id === searchId);
      const oldName = row?.name;
      const oldQuery = row?.query;
      ops.updateSavedSearch(ctx, searchId, name, query);
      const renamed = row?.name !== oldName;
      return [undefined, 'saved_search.update', {
        search_id: searchId, query,
        ...(renamed && { name }),
        ...(renamed && row?.query === oldQuery && { rename_only: true }),
      }];
    });
  }

  shiftSavedSearch(searchId: number, delta: number, opts?: CmdOpts<boolean>): Promise<boolean> {
    return this.cmd('Reorder saved search', opts, (ctx) => {
      const moved = ops.shiftSavedSearch(ctx, searchId, delta);
      return [moved, moved ? 'saved_search.shift' : null, {
        search_id: searchId, delta, next_id: nextInList(ctx.tables.saved_search, searchId),
      }];
    });
  }

  /** Pin / unpin a saved search as a quick shortcut (stored on the server, synced to all devices). */
  setSearchPinned(searchId: number, pinned: boolean, opts?: CmdOpts<void>): Promise<void> {
    return this.cmd(`${pinned ? 'Pin' : 'Unpin'} saved search`, opts, (ctx) => {
      ops.setSearchPinned(ctx, searchId, pinned);
      return [undefined, 'saved_search.pin', { search_id: searchId, pinned }];
    });
  }

  /** Set whether a pinned saved search opens as a flat list or filtered tree (synced to all devices). */
  setSearchViewMode(searchId: number, viewMode: 'list' | 'tree', opts?: CmdOpts<void>): Promise<void> {
    return this.cmd(`Set saved search view to ${viewMode}`, opts, (ctx) => {
      ops.setSearchViewMode(ctx, searchId, viewMode);
      return [undefined, 'saved_search.view_mode', { search_id: searchId, view_mode: viewMode }];
    });
  }

  deleteSavedSearch(searchId: number, opts?: CmdOpts<void>): Promise<void> {
    return this.cmd('Delete saved search', opts, (ctx) => {
      ops.deleteSavedSearch(ctx, searchId);
      return [undefined, 'saved_search.delete', { search_id: searchId }];
    });
  }

  // -- voice readouts --

  saveVoiceReadout(
    name: string,
    query: string,
    maxWords = 10,
    skipTags = false,
    opts?: CmdOpts<{ id: number }>,
  ): Promise<{ id: number }> {
    return this.cmd(`Save voice readout '${name}'`, opts, (ctx) => {
      const beforeIds = new Set((ctx.tables.voice_readout ?? []).map((v) => v.id));
      const r = ops.saveVoiceReadout(ctx, name, query, maxWords, skipTags);
      if (beforeIds.has(r.id)) {
        return [r, 'voice_readout.update', { readout_id: r.id, name: pyStrip(name), query, max_words: maxWords, skip_tags: skipTags }];
      }
      return [r, 'voice_readout.save', { temp_id: r.id, name, query, max_words: maxWords, skip_tags: skipTags }];
    });
  }

  updateVoiceReadout(
    readoutId: number,
    name: string,
    query: string,
    maxWords: number,
    skipTags?: boolean,
    opts?: CmdOpts<void>,
  ): Promise<void> {
    return this.cmd('Edit voice readout', opts, (ctx) => {
      ops.updateVoiceReadout(ctx, readoutId, name, query, maxWords, skipTags);
      const payload: Record<string, unknown> = { readout_id: readoutId, name, query, max_words: maxWords };
      if (skipTags !== undefined) payload.skip_tags = skipTags;
      return [undefined, 'voice_readout.update', payload];
    });
  }

  shiftVoiceReadout(readoutId: number, delta: number, opts?: CmdOpts<boolean>): Promise<boolean> {
    return this.cmd('Reorder voice readout', opts, (ctx) => {
      const moved = ops.shiftVoiceReadout(ctx, readoutId, delta);
      return [moved, moved ? 'voice_readout.shift' : null, {
        readout_id: readoutId, delta, next_id: nextInList(ctx.tables.voice_readout, readoutId),
      }];
    });
  }

  setVoiceReadoutPinned(readoutId: number, pinned: boolean, opts?: CmdOpts<void>): Promise<void> {
    return this.cmd(`${pinned ? 'Pin' : 'Unpin'} voice readout`, opts, (ctx) => {
      ops.setVoiceReadoutPinned(ctx, readoutId, pinned);
      return [undefined, 'voice_readout.pin', { readout_id: readoutId, pinned }];
    });
  }

  deleteVoiceReadout(readoutId: number, opts?: CmdOpts<void>): Promise<void> {
    return this.cmd('Delete voice readout', opts, (ctx) => {
      ops.deleteVoiceReadout(ctx, readoutId);
      return [undefined, 'voice_readout.delete', { readout_id: readoutId }];
    });
  }

  // -- context / batch planner --

  createPlannerProfile(name: string, opts?: CmdOpts<{ id: number; name: string }>): Promise<{ id: number; name: string }> {
    return this.cmd(`Create planner profile '${name}'`, opts, (ctx) => {
      const r = ops.createPlannerProfile(ctx, name);
      return [r, 'planner_profile.create', { ...(r.id < 0 ? { temp_id: r.id } : {}), name: r.name }];
    });
  }

  renamePlannerProfile(profileId: number, name: string, opts?: CmdOpts<void>): Promise<void> {
    return this.cmd(`Rename planner profile to '${name}'`, opts, (ctx) => {
      const clean = ops.renamePlannerProfile(ctx, profileId, name);
      return [undefined, 'planner_profile.rename', { profile_id: profileId, name: clean }];
    });
  }

  deletePlannerProfile(profileId: number, opts?: CmdOpts<void>): Promise<void> {
    return this.cmd('Delete planner profile', opts, (ctx) => {
      ops.deletePlannerProfile(ctx, profileId);
      return [undefined, 'planner_profile.delete', { profile_id: profileId }];
    });
  }

  savePlannerContext(
    name: string,
    tags: string | string[],
    cost = 1.0,
    pinned = false,
    profileId = 1,
    opts?: CmdOpts<{ id: number }>,
  ): Promise<{ id: number }> {
    return this.cmd(`Save planner context '${name}'`, opts, (ctx) => {
      const beforeIds = new Set((ctx.tables.planner_context ?? []).map((c) => c.id));
      const r = ops.savePlannerContext(ctx, name, tags, cost, pinned, profileId);
      if (beforeIds.has(r.id)) {
        return [
          { id: r.id },
          'planner_context.update',
          { context_id: r.id, name: pyStrip(name), tags: r.tags, cost: r.cost, pinned },
        ];
      }
      return [
        { id: r.id },
        'planner_context.save',
        { ...(r.id < 0 ? { temp_id: r.id } : {}), profile_id: r.profileId, name, tags: r.tags, cost: r.cost, pinned },
      ];
    });
  }

  updatePlannerContext(
    contextId: number,
    updates: { name?: string; tags?: string | string[]; cost?: number; pinned?: boolean },
    opts?: CmdOpts<void>,
  ): Promise<void> {
    return this.cmd('Edit planner context', opts, (ctx) => {
      const r = ops.updatePlannerContext(ctx, contextId, updates);
      return [undefined, 'planner_context.update', { context_id: contextId, ...r }];
    });
  }

  shiftPlannerContext(contextId: number, delta: number, opts?: CmdOpts<boolean>): Promise<boolean> {
    return this.cmd('Reorder planner context', opts, (ctx) => {
      const moved = ops.shiftPlannerContext(ctx, contextId, delta);
      const contexts = ctx.tables.planner_context ?? [];
      const profile = contexts.find((c) => c.id === contextId)?.profile_id ?? 1;
      return [moved, moved ? 'planner_context.shift' : null, {
        context_id: contextId, delta,
        next_id: nextInList(contexts.filter((c) => (c.profile_id ?? 1) === profile), contextId),
      }];
    });
  }

  setPlannerContextPinned(contextId: number, pinned: boolean, opts?: CmdOpts<void>): Promise<void> {
    return this.cmd(`${pinned ? 'Pin' : 'Unpin'} planner context`, opts, (ctx) => {
      ops.setPlannerContextPinned(ctx, contextId, pinned);
      return [undefined, 'planner_context.pin', { context_id: contextId, pinned }];
    });
  }

  deletePlannerContext(contextId: number, opts?: CmdOpts<void>): Promise<void> {
    return this.cmd('Delete planner context', opts, (ctx) => {
      ops.deletePlannerContext(ctx, contextId);
      return [undefined, 'planner_context.delete', { context_id: contextId }];
    });
  }

  setPlannerConfig(config: planner.PlannerConfig, profileId = 1, opts?: CmdOpts<void>): Promise<void> {
    return this.cmd('Update planner settings', opts, (ctx) => {
      const clean = planner.configToDict(planner.normalizeConfig(config));
      ops.setPlannerState(ctx, 'config', clean as unknown as Record<string, unknown>, profileId);
      return [undefined, 'planner_state.set_config', { profile_id: profileId, config: clean }];
    });
  }

  setPlannerSession(session: planner.PlannerSession, profileId = 1, opts?: CmdOpts<void>): Promise<void> {
    return this.cmd('Update planner session', opts, (ctx) => {
      const clean = planner.sessionToDict(planner.normalizeSession(session));
      ops.setPlannerState(ctx, 'session', clean as unknown as Record<string, unknown>, profileId);
      return [undefined, 'planner_state.set_session', { profile_id: profileId, session: clean }];
    });
  }

  // -- branches & node snapshots --

  /** Create a branch on a node and switch to it; resolves to the branch id. */
  createBranch(nodeId: number, name: string, opts?: CmdOpts<number>): Promise<number> {
    return this.cmd(`Create branch '${name}'`, opts, (ctx) => {
      const hadMain = ctx.tables.node_branch.some(
        (b) => b.node_id === nodeId && b.name.toLowerCase() === 'main',
      );
      const id = V.createBranch(ctx, nodeId, name, { switchBranch: true });
      const newBr = ctx.tables.node_branch.find((b) => b.id === id);
      const mainBr = !hadMain
        ? ctx.tables.node_branch.find((b) => b.node_id === nodeId && b.name.toLowerCase() === 'main')
        : undefined;
      return [id, 'branch.create', {
        temp_id: id,
        node_id: nodeId,
        name,
        switch: true,
        ...(mainBr ? { temp_main_id: mainBr.id } : {}),
        ...(newBr?.base_snapshot_id != null ? { temp_base_snapshot_id: newBr.base_snapshot_id } : {}),
      }];
    });
  }

  switchBranch(nodeId: number, branchId: number, opts?: CmdOpts<string>): Promise<string> {
    return this.cmd('Switch branch', opts, (ctx) => {
      const name = V.switchBranch(ctx, nodeId, branchId);
      return [name, 'branch.switch', { node_id: nodeId, branch_id: branchId }];
    });
  }

  renameBranch(branchId: number, name: string, opts?: CmdOpts<void>): Promise<void> {
    return this.cmd(`Rename branch to '${name}'`, opts, (ctx) => {
      V.renameBranch(ctx, branchId, name);
      return [undefined, 'branch.rename', { branch_id: branchId, name }];
    });
  }

  /** Make a branch main (old main is snapshotted); resolves to that snapshot's id. */
  promoteBranch(branchId: number, opts?: CmdOpts<number>): Promise<number> {
    return this.cmd('Promote branch to main', opts, (ctx) => {
      const snapId = V.promoteBranch(ctx, branchId);
      return [snapId, 'branch.promote', { branch_id: branchId, temp_snapshot_id: snapId }];
    });
  }

  /** Copy a branch out as a sibling node; resolves to the new node id. */
  forkBranch(branchId: number, opts?: CmdOpts<number>): Promise<number> {
    return this.cmd('Fork branch to sibling', opts, (ctx) => {
      const beforeInv = snapshotInventoryLengths(ctx.tables);
      const allocOrder = new Map<number, number>();
      let allocSeq = 0;
      const trackedCtx: ops.OpContext = {
        ...ctx,
        allocId: () => {
          const id = ctx.allocId();
          allocOrder.set(id, allocSeq++);
          return id;
        },
      };
      const beforeNodes = ctx.tables.node.length;
      const beforeDefs = ctx.tables.field_def.length;
      const nid = V.forkBranchToSibling(trackedCtx, branchId);
      const allNodes = ctx.tables.node.slice(beforeNodes).map((n) => n.id);
      const allDefs = ctx.tables.field_def.slice(beforeDefs).map((d) => d.id);
      const { import_digest: forkDigest } = buildImportInventory(ctx.tables, beforeInv, allocOrder);
      return [nid, 'branch.fork', {
        branch_id: branchId,
        temp_id: nid,
        temp_node_ids: allNodes,
        temp_def_ids: allDefs,
        fork_digest: forkDigest,
        default_currency: ctx.defaultCurrency,
      }];
    });
  }

  deleteBranch(branchId: number, opts?: CmdOpts<void>): Promise<void> {
    return this.cmd('Delete branch', opts, (ctx) => {
      V.deleteBranch(ctx, branchId);
      return [undefined, 'branch.delete', { branch_id: branchId }];
    });
  }

  createNodeSnapshot(nodeId: number, label = '', opts?: CmdOpts<number>): Promise<number> {
    return this.cmd(`Snapshot '${label || 'auto'}'`, opts, (ctx) => {
      const id = V.createNodeSnapshot(ctx, nodeId, label);
      return [id, 'node_snapshot.create', { temp_id: id, node_id: nodeId, label }];
    });
  }

  /** Restore a node snapshot in place, into a new branch, or as a sibling copy. */
  restoreNodeSnapshot(
    snapshotId: number,
    mode: 'inplace' | 'branch' | 'copy',
    branchName?: string,
    opts?: CmdOpts<number>,
  ): Promise<number> {
    return this.cmd('Restore snapshot', opts, (ctx) => {
      const snap = ctx.tables.node_snapshot.find((s) => s.id === snapshotId);
      const hadMain = snap
        ? ctx.tables.node_branch.some((b) => b.node_id === snap.node_id && b.name.toLowerCase() === 'main')
        : true;
      const beforeNodes = ctx.tables.node.length;
      const beforeDefs = ctx.tables.field_def.length;
      const resId = V.restoreNodeSnapshot(ctx, snapshotId, { mode, branchName });
      const resolvedBranchName =
        mode === 'branch'
          ? (branchName || ctx.tables.node_branch.find((b) => b.id === resId)?.name)
          : branchName;
      const mainBr = mode === 'branch' && !hadMain && snap
        ? ctx.tables.node_branch.find((b) => b.node_id === snap.node_id && b.name.toLowerCase() === 'main')
        : undefined;
      const allNodes = mode === 'copy' ? ctx.tables.node.slice(beforeNodes).map((n) => n.id) : undefined;
      const allDefs = mode === 'copy' ? ctx.tables.field_def.slice(beforeDefs).map((d) => d.id) : undefined;
      return [resId, 'node_snapshot.restore', {
        snapshot_id: snapshotId,
        mode,
        branch_name: resolvedBranchName,
        default_currency: ctx.defaultCurrency,
        temp_id: mode === 'branch' || mode === 'copy' ? resId : undefined,
        ...(mainBr ? { temp_main_id: mainBr.id } : {}),
        ...(allNodes ? { temp_node_ids: allNodes } : {}),
        ...(allDefs ? { temp_def_ids: allDefs } : {}),
      }];
    });
  }

  deleteNodeSnapshot(snapshotId: number, opts?: CmdOpts<void>): Promise<void> {
    return this.cmd('Delete snapshot', opts, (ctx) => {
      V.deleteNodeSnapshot(ctx, snapshotId);
      return [undefined, 'node_snapshot.delete', { snapshot_id: snapshotId }];
    });
  }

  // -- whole-database snapshots (do not disturb undo/redo) --

  createDbSnapshot(label = '', opts?: CmdOpts<number>): Promise<number> {
    return this.cmd(`DB snapshot '${label || 'auto'}'`, opts, (ctx) => {
      const id = V.createDbSnapshot(ctx, label);
      return [id, 'db_snapshot.create', { temp_id: id, label }];
    }, false);
  }

  /** Restore the whole database (a safety snapshot is taken first; undoable). */
  restoreDbSnapshot(snapshotId: number, opts?: CmdOpts<number | null>): Promise<number | null> {
    return this.cmd('Restore DB snapshot', opts, (ctx) => {
      const safetyId = V.restoreDbSnapshot(ctx, snapshotId, true);
      return [safetyId, 'db_snapshot.restore', {
        snapshot_id: snapshotId,
        auto_snapshot: true,
        temp_safety_id: safetyId ?? undefined,
      }];
    });
  }

  deleteDbSnapshot(snapshotId: number, opts?: CmdOpts<void>): Promise<void> {
    return this.cmd('Delete DB snapshot', opts, (ctx) => {
      V.deleteDbSnapshot(ctx, snapshotId);
      return [undefined, 'db_snapshot.delete', { snapshot_id: snapshotId }];
    }, false);
  }
}
