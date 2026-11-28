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
import * as ops from './domain/ops';
import { monotonicUtcNow, remapTables, withFixedNow } from './lww';
import { SyncEngine, type FetchLike } from './sync';
import type { DbTables, IdMap, SyncOp, UndoHistoryItem } from './types';

export interface LocalUndoEntry {
  id: number;
  label: string;
  created_at: string;
  undone: number;
  before: DbTables;
  after: DbTables;
  opId?: string;
}

/** What a domain op returns to `mutate`: its result and the sync message to queue. */
export interface LocalOpResult<T> {
  result: T;
  syncType: string;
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
}

function checkboxRaw(v: unknown): string {
  return v === CANCELLED ? CANCELLED : v ? 'true' : 'false';
}

export class TreenodeClient {
  readonly engine: SyncEngine;
  /** Local undo stack (local DBs, and edits made while offline). */
  localUndo: LocalUndoEntry[] = [];
  private nextUndoId = 1;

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
    return this.engine.mode === 'local' || status === 'offline';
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
    opts: { recordUndo?: boolean; onApplied?: () => void } = {},
  ): Promise<T> {
    if (this.engine.meta.readonly) throw new Error('database is read-only');
    const before = JSON.parse(JSON.stringify(this.engine.tables)) as DbTables;
    const ts = monotonicUtcNow();
    let result: T;
    let syncType: string;
    let payload: Record<string, unknown>;
    let after: DbTables;
    try {
      // Row stamps = the edit's sync timestamp (the server stamps with it too).
      ({ result, syncType, payload } = withFixedNow(ts, () => localFn(this.makeOpCtx())));
      after = JSON.parse(JSON.stringify(this.engine.tables)) as DbTables;
    } catch (err) {
      this.engine.tables = before;
      this.engine.index.rebuild(before.node);
      throw err;
    }
    opts.onApplied?.();
    let op: SyncOp;
    try {
      op = await this.engine.enqueueOp(syncType, payload, ts);
    } catch (err) {
      this.engine.tables = before;
      this.engine.index.rebuild(before.node);
      throw err;
    }
    if (opts.recordUndo !== false) {
      // Record in local undo stack (discarding redo branch)
      this.localUndo = [
        ...this.localUndo.filter((g) => g.undone === 0),
        { id: this.nextUndoId++, label, created_at: ts, undone: 0, before, after, opId: op.op_id },
      ];
    }
    return result;
  }

  // ---- Undo / redo ----------------------------------------------------------

  /** Send one control op (undo/redo/...) to the server now. */
  private async serverHistoryOp(type: string, payload: Record<string, unknown> = {}) {
    const resp = await this.engine.fetchFn(`${this.engine.apiBase}/api/sync/push`, {
      method: 'POST',
      credentials: 'same-origin',
      headers: { 'Content-Type': 'application/json', Accept: 'application/json', 'X-Requested-With': 'treenode' },
      body: JSON.stringify({
        client_id: this.engine.getClientId(),
        ops: [{ op_id: this.engine.newOpId(), type, ts: monotonicUtcNow(), payload } satisfies SyncOp],
      }),
    });
    const data = await resp.json();
    const r0 = data?.results?.[0];
    const error = !resp.ok || !data?.ok || r0?.status === 'error' ? r0?.error || data?.error || null : null;
    return { r0, error };
  }

  /** Online with nothing queued: the server's history is authoritative. */
  private useServerHistory(status: string): boolean {
    return this.engine.mode !== 'local' && status !== 'offline' && this.engine.outbox.length === 0;
  }

  private async restore(tables: DbTables): Promise<void> {
    this.engine.tables = JSON.parse(JSON.stringify(tables)) as DbTables;
    this.engine.index.rebuild(this.engine.tables.node);
    await this.engine.persist();
  }

  async undo(status = this.engine.status): Promise<HistoryResult> {
    if (this.engine.meta.readonly) return { ok: false, message: 'database is read-only' };
    if (this.useServerHistory(status)) {
      try {
        const { r0, error } = await this.serverHistoryOp('undo');
        if (error) return { ok: false, message: error || 'Undo failed' };
        await this.engine.syncNow();
        return { ok: true, message: r0?.label ? `undid: ${r0.label}` : 'nothing to undo' };
      } catch {
        // network dropped: fall through to the local stack
      }
    }
    const active = [...this.localUndo].reverse().find((g) => g.undone === 0);
    if (!active) return { ok: true, message: 'nothing to undo' };
    active.undone = 1;
    // If this op was never pushed yet, pop it cleanly from the outbox
    if (active.opId) this.engine.outbox = this.engine.outbox.filter((o) => o.op_id !== active.opId);
    await this.restore(active.before);
    return { ok: true, message: `undid: ${active.label}` };
  }

  async redo(status = this.engine.status): Promise<HistoryResult> {
    if (this.engine.meta.readonly) return { ok: false, message: 'database is read-only' };
    if (this.useServerHistory(status)) {
      try {
        const { r0, error } = await this.serverHistoryOp('redo');
        if (error) return { ok: false, message: error || 'Redo failed' };
        await this.engine.syncNow();
        return { ok: true, message: r0?.label ? `redid: ${r0.label}` : 'nothing to redo' };
      } catch {
        // fall through to local redo
      }
    }
    const undone = this.localUndo.find((g) => g.undone === 1);
    if (!undone) return { ok: true, message: 'nothing to redo' };
    undone.undone = 0;
    await this.restore(undone.after);
    return { ok: true, message: `redid: ${undone.label}` };
  }

  async undoTo(groupId: number, status = this.engine.status): Promise<HistoryResult> {
    if (this.engine.meta.readonly) return { ok: false, message: 'database is read-only' };
    if (this.useServerHistory(status)) {
      try {
        const { r0, error } = await this.serverHistoryOp('undo_to', { group_id: groupId });
        if (error) return { ok: false, message: error || 'Jump failed' };
        await this.engine.syncNow();
        const steps = r0?.steps ?? 0;
        return { ok: true, steps, message: steps ? `jumped ${steps} step(s)` : 'already at that point' };
      } catch {
        // fall through to local undoTo
      }
    }
    const idx = this.localUndo.findIndex((g) => g.id === groupId);
    if (idx < 0) return { ok: false, message: 'history entry not found' };
    const target = this.localUndo[idx];
    let steps = 0;
    if (target.undone === 0) {
      for (let i = this.localUndo.length - 1; i > idx; i--) {
        if (this.localUndo[i].undone === 0) {
          this.localUndo[i].undone = 1;
          steps++;
        }
      }
    } else {
      for (let i = 0; i <= idx; i++) {
        if (this.localUndo[i].undone === 1) {
          this.localUndo[i].undone = 0;
          steps++;
        }
      }
    }
    if (steps > 0) await this.restore(target.after);
    return { ok: true, steps, message: steps ? `jumped ${steps} step(s)` : 'already at that point' };
  }

  async clearUndo(status = this.engine.status): Promise<HistoryResult> {
    if (this.engine.meta.readonly) return { ok: false, message: 'database is read-only' };
    if (this.useServerHistory(status)) {
      try {
        const { error } = await this.serverHistoryOp('undo.clear');
        if (error) return { ok: false, message: error || 'Clear history failed' };
        this.localUndo = [];
        await this.engine.syncNow();
        return { ok: true, message: 'history cleared' };
      } catch {
        // fall through to local clear
      }
    }
    this.localUndo = [];
    return { ok: true, message: 'history cleared' };
  }

  // ---- Commands (domain op + sync message) ----------------------------------

  async createNode(
    name: string,
    opts: { parentId?: number | null; position?: number | null; typeId?: number | null } = {},
  ): Promise<number> {
    const parentId = opts.parentId ?? null;
    const position = opts.position ?? null;
    const typeId = opts.typeId ?? null;
    return this.mutate(`Create '${name}'`, (ctx) => {
      const id = ops.createNode(ctx, name, parentId, position, typeId);
      return {
        result: id,
        syncType: 'node.create',
        payload: {
          temp_id: id,
          name,
          parent_id: parentId,
          ...(position !== null ? { position } : {}),
          ...(typeId !== null ? { type_id: typeId } : {}),
        },
      };
    });
  }

  async renameNode(nodeId: number, name: string): Promise<void> {
    await this.mutate(`Rename to '${name}'`, (ctx) => {
      ops.renameNode(ctx, nodeId, name);
      return { result: undefined, syncType: 'node.rename', payload: { node_id: nodeId, name } };
    });
  }

  async setNotes(nodeId: number, notes: string): Promise<void> {
    await this.mutate('Edit notes', (ctx) => {
      ops.setNotes(ctx, nodeId, notes);
      return { result: undefined, syncType: 'node.set_notes', payload: { node_id: nodeId, notes } };
    });
  }

  async setFieldValue(nodeId: number, defId: number, raw: string): Promise<void> {
    await this.mutate('Set field', (ctx) => {
      ops.setFieldValue(ctx, nodeId, defId, raw);
      return { result: undefined, syncType: 'field_value.set', payload: { node_id: nodeId, def_id: defId, value: raw } };
    });
  }

  /** Cycle a checkbox field (unchecked -> checked [-> cancelled]); returns the new state. */
  async toggleFieldValue(
    nodeId: number,
    defId: number,
    onApplied?: (next: unknown) => void,
  ): Promise<unknown> {
    let next: unknown;
    return this.mutate(
      'Set field',
      (ctx) => {
        next = ops.toggleFieldValue(ctx, nodeId, defId);
        return {
          result: next,
          syncType: 'field_value.set',
          payload: { node_id: nodeId, def_id: defId, value: checkboxRaw(next) },
        };
      },
      { onApplied: () => onApplied?.(next) },
    );
  }

  async clearFieldValue(nodeId: number, defId: number): Promise<void> {
    await this.mutate('Clear field', (ctx) => {
      ops.clearFieldValue(ctx, nodeId, defId);
      return { result: undefined, syncType: 'field_value.clear', payload: { node_id: nodeId, def_id: defId } };
    });
  }

  async updateSheet(nodeId: number, defId: number, sheetJson: string, label = 'Edit sheet'): Promise<void> {
    await this.mutate(label, (ctx) => {
      ops.updateSheet(ctx, nodeId, defId, sheetJson);
      return {
        result: undefined,
        syncType: 'sheet.update',
        payload: { node_id: nodeId, def_id: defId, sheet_json: sheetJson, label },
      };
    });
  }

  async moveNodes(ids: number[], parentId: number | null, position: number | null = null): Promise<number[]> {
    return this.mutate(`Move ${ids.length} node${ids.length === 1 ? '' : 's'}`, (ctx) => {
      const res = ops.moveNodes(ctx, ids, parentId, position);
      return {
        result: res,
        syncType: 'node.move',
        payload: { ids, parent_id: parentId, ...(position !== null ? { position } : {}) },
      };
    });
  }

  async shiftNodes(ids: number[], delta: number): Promise<boolean> {
    return this.mutate(delta < 0 ? 'Move up' : 'Move down', (ctx) => {
      const moved = ops.shiftNodes(ctx, ids, delta);
      return { result: moved, syncType: 'node.shift', payload: { ids, delta } };
    });
  }

  async trashNodes(ids: number[]): Promise<void> {
    await this.mutate(`Delete ${ids.length} node${ids.length === 1 ? '' : 's'}`, (ctx) => {
      ops.trashNodes(ctx, ids);
      return { result: undefined, syncType: 'node.trash', payload: { ids } };
    });
  }

  /** Add a sibling below the last of ids continuing the name pattern; returns its id and name. */
  async fillSeries(ids: number[]): Promise<{ id: number; name: string }> {
    return this.mutate('Fill series', (ctx) => {
      const r = ops.fillSeries(ctx, ids);
      return {
        result: { id: r.id, name: r.name },
        syncType: 'node.create',
        payload: {
          temp_id: r.id,
          name: r.name,
          parent_id: r.parentId,
          position: r.position,
          type_id: r.typeId,
          ...(r.tags.length > 0 ? { tags: r.tags } : {}),
        },
      };
    });
  }
}
