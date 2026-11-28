/**
 * Reactive Svelte 5 database controller wrapping SyncEngine + local domain ops +
 * per-browser view state (expanded, selection, hoist, wrap, current, toasts, undo/redo).
 */

import * as ops from './domain/ops';
import { getExpandedSync, getPref, setExpandedSync, setPref } from './idb';
import { monotonicUtcNow, remapTables } from './lww';
import { SyncEngine, type SyncStatus } from './sync';
import type { DbTables, IdMap, LwwMap, SyncConflictEntry, UndoHistoryItem } from './types';

export interface LocalUndoEntry {
  id: number;
  label: string;
  created_at: string;
  undone: number;
  before: DbTables;
  after: DbTables;
  opId?: string;
}

export class DbController {
  readonly engine: SyncEngine;
  rev = $state(0);
  ready = $state(false);
  unmounted = $state(false);
  status = $state<SyncStatus>('idle');
  pendingCount = $state(0);

  // Per-browser UI state
  expanded = $state<Set<number>>(new Set());
  selection = $state<Set<number>>(new Set());
  current = $state<number | null>(null);
  hoist = $state<number | null>(null);
  wrap = $state(false);
  treeFilter = $state('');
  rowFields = $state<string[]>([]);

  // Notifications & scroll helpers
  toastMsg = $state('');
  toastError = $state(false);
  pendingScrollHeading = $state<string | null>(null);
  shouldScrollCurrentIntoView = $state(false);
  conflicts = $state<SyncConflictEntry[]>([]);
  conflictNotify = $state(true);
  private toastTimer: ReturnType<typeof setTimeout> | null = null;

  // Local undo/redo (used for local-only DBs and offline synced edits)
  localUndo = $state<LocalUndoEntry[]>([]);
  private nextUndoId = 1;
  private expandedInitialized = false;
  private unsub: (() => void) | null = null;
  private onRemapCb?: (idMap: IdMap) => void;

  constructor(
    opts: {
      dbKey: string;
      mode: 'online' | 'synced' | 'local';
      apiBase: string;
      title?: string;
      readonly?: boolean;
      defaultCurrency?: string;
      onRemap?: (idMap: IdMap) => void;
    },
  ) {
    this.onRemapCb = opts.onRemap;
    this.engine = new SyncEngine({
      dbKey: opts.dbKey,
      mode: opts.mode,
      apiBase: opts.apiBase,
      title: opts.title,
      readonly: opts.readonly,
      defaultCurrency: opts.defaultCurrency,
    });
    this.status = this.engine.status;

    this.unsub = this.engine.subscribe((ev) => {
      if (ev.type === 'status' && ev.status) {
        this.status = ev.status;
        this.pendingCount = this.engine.outbox.length;
      } else if (ev.type === 'updated') {
        this.pendingCount = this.engine.outbox.length;
        this.pruneViewState();
        this.rev += 1;
      } else if (ev.type === 'remapped' && ev.idMap) {
        this.remapViewState(ev.idMap);
        this.onRemapCb?.(ev.idMap);
        this.rev += 1;
      } else if (ev.type === 'conflict') {
        if (ev.error) {
          this.showToast(ev.error, true);
        }
        if (ev.skipped && ev.skipped.length > 0) {
          const plain = [...ev.skipped, ...this.conflicts.map((c) => ({ ...c }))].slice(0, 50);
          this.conflicts = plain;
          void setPref(`conflicts:${this.engine.dbKey}`, plain);
          if (this.conflictNotify) {
            const n = ev.skipped.length;
            this.showToast(
              n === 1
                ? `1 offline edit superseded by newer change (${ev.skipped[0].reason})`
                : `${n} offline edits superseded by newer changes (see History)`,
              true,
            );
          }
        }
      } else if (ev.type === 'unmounted') {
        this.unmounted = true;
      }
    });
  }

  get tables(): DbTables {
    void this.rev;
    return this.engine.tables;
  }

  get index() {
    void this.rev;
    return this.engine.index;
  }

  get title(): string {
    void this.rev;
    return this.engine.meta.title;
  }

  get readonly(): boolean {
    void this.rev;
    return this.engine.meta.readonly;
  }

  get defaultCurrency(): string {
    void this.rev;
    return this.engine.meta.defaultCurrency;
  }

  get undoHistory(): UndoHistoryItem[] {
    void this.rev;
    if (this.engine.mode === 'local' || this.status === 'offline') {
      return this.localUndo.map((g) => ({
        id: g.id,
        label: g.label,
        created_at: g.created_at,
        undone: g.undone,
      }));
    }
    return this.engine.undoHistory;
  }

  /** Synchronously hydrate from server-inlined snapshot so Frame 1 renders the full view with zero flicker. */
  bootstrap(snap: {
    file_uuid: string;
    seq: number;
    readonly: boolean;
    default_currency: string;
    title?: string;
    generation?: number;
    tables: DbTables;
    lww: LwwMap;
    undo_history?: UndoHistoryItem[];
  }): void {
    this.engine.applyBootstrap(snap);
    const savedExp = getExpandedSync(this.engine.dbKey);
    if (savedExp !== null) {
      this.expanded = new Set(savedExp);
    } else {
      this.expanded = new Set(
        this.engine.tables.node.filter((n) => n.expanded === 1).map((n) => n.id),
      );
      setExpandedSync(this.engine.dbKey, [...this.expanded]);
    }
    this.expandedInitialized = true;
    this.pruneViewState();
    this.ready = true;
    this.rev += 1;
  }

  async init(): Promise<void> {
    await this.engine.init();
    if (!this.expandedInitialized) {
      // Restore per-browser expanded state (sync mirror first, then IDB, else seed once from SQLite)
      const syncExp = getExpandedSync(this.engine.dbKey);
      const savedExp =
        syncExp !== null ? syncExp : await getPref<number[] | null>(`expanded:${this.engine.dbKey}`, null);
      if (savedExp !== null) {
        this.expanded = new Set(savedExp);
        if (syncExp === null) setExpandedSync(this.engine.dbKey, savedExp);
      } else {
        this.expanded = new Set(
          this.engine.tables.node.filter((n) => n.expanded === 1).map((n) => n.id),
        );
        const arr = [...this.expanded];
        setExpandedSync(this.engine.dbKey, arr);
        await setPref(`expanded:${this.engine.dbKey}`, arr);
      }
      this.expandedInitialized = true;
    } else {
      // Already hydrated synchronously; keep IDB pref synced in background
      void setPref(`expanded:${this.engine.dbKey}`, [...this.expanded]);
    }
    this.pruneViewState();
    const savedRowFields = await getPref<string[]>(`rowFields:${this.engine.dbKey}`, []);
    if (Array.isArray(savedRowFields)) {
      this.rowFields = savedRowFields.filter((s) => typeof s === 'string' && s.trim() !== '');
    }
    const savedNotify = await getPref<boolean>('conflictNotify', true);
    this.conflictNotify = savedNotify !== false;
    const savedConflicts = await getPref<SyncConflictEntry[]>(`conflicts:${this.engine.dbKey}`, []);
    if (Array.isArray(savedConflicts) && savedConflicts.length > 0 && this.conflicts.length === 0) {
      this.conflicts = savedConflicts.slice(0, 50);
    }
    this.ready = true;
    this.rev += 1;
    this.engine.startPolling(1500);
  }

  destroy(): void {
    this.unsub?.();
    this.engine.destroy();
    if (this.toastTimer) clearTimeout(this.toastTimer);
  }

  setConflictNotify(on: boolean): void {
    this.conflictNotify = on;
    void setPref('conflictNotify', on);
  }

  clearConflicts(): void {
    this.conflicts = [];
    this.engine.conflicts = [];
    void setPref(`conflicts:${this.engine.dbKey}`, []);
  }

  showToast(msg: string, isError = false): void {
    if (this.toastTimer) clearTimeout(this.toastTimer);
    if (!msg) {
      this.toastMsg = '';
      this.toastError = false;
      return;
    }
    this.toastMsg = msg;
    this.toastError = isError;
    this.toastTimer = setTimeout(() => {
      this.toastMsg = '';
      this.toastError = false;
    }, 3500);
  }

  async copyText(text: string): Promise<void> {
    let ok = false;
    if (navigator.clipboard && navigator.clipboard.writeText) {
      try {
        await navigator.clipboard.writeText(text);
        ok = true;
      } catch {
        // fallback below
      }
    }
    if (!ok) {
      const ta = document.createElement('textarea');
      ta.value = text;
      ta.setAttribute('readonly', '');
      ta.style.position = 'fixed';
      ta.style.opacity = '0';
      document.body.appendChild(ta);
      ta.select();
      try {
        ok = document.execCommand('copy');
      } catch {
        ok = false;
      }
      ta.remove();
    }
    this.showToast(ok ? `Copied path: ${text}` : 'Could not copy to clipboard', !ok);
  }

  // ---- View State Helpers ---------------------------------------------------

  private persistExpanded(): void {
    if (!this.expandedInitialized) return;
    const arr = [...this.expanded];
    setExpandedSync(this.engine.dbKey, arr);
    void setPref(`expanded:${this.engine.dbKey}`, arr);
  }

  toggleExpand(nid: number): void {
    const next = new Set(this.expanded);
    if (next.has(nid)) next.delete(nid);
    else next.add(nid);
    this.expanded = next;
    this.persistExpanded();
  }

  ensureExpanded(ids: Iterable<number>): void {
    const next = new Set(this.expanded);
    let changed = false;
    for (const id of ids) {
      if (!next.has(id)) {
        next.add(id);
        changed = true;
      }
    }
    if (changed) {
      this.expanded = next;
      this.persistExpanded();
    }
  }

  expandAll(): void {
    const idx = this.engine.index;
    const next = new Set(this.expanded);
    if (this.hoist !== null && idx.isLive(this.hoist)) {
      next.add(this.hoist);
      for (const i of idx.descendants(this.hoist)) {
        if (idx.hasChildren(i)) next.add(i);
      }
    } else {
      next.clear();
      for (const i of idx.walk()) {
        if (idx.hasChildren(i)) next.add(i);
      }
    }
    this.expanded = next;
    this.persistExpanded();
    this.showToast('expanded all');
  }

  collapseAll(): void {
    const idx = this.engine.index;
    if (this.hoist !== null && idx.isLive(this.hoist)) {
      const next = new Set(this.expanded);
      for (const d of idx.descendants(this.hoist)) next.delete(d);
      next.add(this.hoist);
      this.expanded = next;
    } else {
      this.expanded = new Set();
    }
    this.persistExpanded();
    this.showToast('collapsed all');
  }

  expandSubtree(ids: number[]): void {
    const idx = this.engine.index;
    const next = new Set(this.expanded);
    for (const id of ids) {
      if (!idx.isLive(id)) continue;
      if (idx.hasChildren(id)) next.add(id);
      for (const d of idx.descendants(id)) {
        if (idx.hasChildren(d)) next.add(d);
      }
    }
    this.expanded = next;
    this.persistExpanded();
    this.showToast('expanded subtree');
  }

  collapseSubtree(ids: number[]): void {
    const idx = this.engine.index;
    const next = new Set(this.expanded);
    for (const id of ids) {
      if (!idx.isLive(id)) continue;
      next.delete(id);
      for (const d of idx.descendants(id)) next.delete(d);
    }
    this.expanded = next;
    this.persistExpanded();
    this.showToast('collapsed subtree');
  }

  selectSubtree(ids: number[]): void {
    const idx = this.engine.index;
    const next = new Set(this.selection);
    let added = 0;
    for (const id of ids) {
      if (!idx.isLive(id)) continue;
      if (!next.has(id)) { next.add(id); added++; }
      for (const d of idx.descendants(id)) {
        if (!next.has(d)) { next.add(d); added++; }
      }
    }
    this.selection = next;
    this.showToast(`selected subtree (${this.selection.size} total, +${added})`);
  }

  selectAllVisible(visibleIds: number[]): void {
    const live = visibleIds.filter((i) => this.engine.index.isLive(i));
    this.selection = new Set(live);
    this.showToast(`selected ${live.length} visible node(s)`);
  }

  invertSelection(visibleIds: number[]): void {
    const next = new Set(this.selection);
    for (const id of visibleIds) {
      if (!this.engine.index.isLive(id)) continue;
      if (next.has(id)) next.delete(id);
      else next.add(id);
    }
    this.selection = next;
    this.showToast(`inverted selection (${next.size} selected)`);
  }

  setRowFields(fields: string[]): void {
    const clean = [...new Set(fields.map((f) => f.trim()).filter(Boolean))];
    this.rowFields = clean;
    void setPref(`rowFields:${this.engine.dbKey}`, clean);
  }

  toggleSelect(nid: number): void {
    if (!this.engine.index.isLive(nid)) {
      this.showToast('node is not in the tree', true);
      return;
    }
    const next = new Set(this.selection);
    if (next.has(nid)) next.delete(nid);
    else next.add(nid);
    this.selection = next;
  }

  clearSelection(): void {
    this.selection = new Set();
    this.showToast('selection cleared');
  }

  addToSelection(ids: number[], msg?: string): void {
    const next = new Set(this.selection);
    for (const i of ids) next.add(i);
    this.selection = next;
    if (msg) this.showToast(msg);
  }

  replaceSelection(ids: number[], msg?: string): void {
    this.selection = new Set(ids);
    if (msg) this.showToast(msg);
  }

  private pruneViewState(): void {
    const idx = this.engine.index;
    let selChanged = false;
    for (const i of this.selection) {
      if (!idx.isLive(i)) {
        selChanged = true;
        break;
      }
    }
    if (selChanged) {
      this.selection = new Set([...this.selection].filter((i) => idx.isLive(i)));
    }
    if (this.hoist !== null && !idx.isLive(this.hoist)) {
      this.hoist = null;
    }
  }

  private remapViewState(idMap: IdMap): void {
    const nmap = idMap.node;
    if (!nmap) return;
    const mapOne = (id: number) => nmap[String(id)] ?? id;
    this.expanded = new Set([...this.expanded].map(mapOne));
    this.selection = new Set([...this.selection].map(mapOne));
    if (this.current !== null) this.current = mapOne(this.current);
    if (this.hoist !== null) this.hoist = mapOne(this.hoist);
    this.localUndo = this.localUndo.map((g) => ({
      ...g,
      before: remapTables(g.before, idMap),
      after: remapTables(g.after, idMap),
    }));
    this.persistExpanded();
  }

  // ---- Optimistic Mutation Runner -------------------------------------------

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

  /**
   * Execute a domain mutation optimistically locally and enqueue its SyncOp.
   * Returns the result of `localFn`, or `null` if rejected (e.g. validation / readonly).
   */
  async mutate<T>(
    label: string,
    localFn: (ctx: ops.OpContext) => { result: T; syncType: string; payload: Record<string, unknown> },
    toastText?: string,
    recordUndo = true,
  ): Promise<T | null> {
    if (this.engine.meta.readonly) {
      this.showToast('database is read-only', true);
      return null;
    }
    const before = JSON.parse(JSON.stringify(this.engine.tables)) as DbTables;
    const ts = monotonicUtcNow();
    try {
      const { result, syncType, payload } = localFn(this.makeOpCtx());
      const after = JSON.parse(JSON.stringify(this.engine.tables)) as DbTables;
      this.rev += 1;
      if (toastText !== undefined) {
        this.showToast(toastText);
      }
      const op = await this.engine.enqueueOp(syncType, payload, ts);
      if (recordUndo) {
        // Record in local undo stack (discarding redo branch)
        this.localUndo = [
          ...this.localUndo.filter((g) => g.undone === 0),
          {
            id: this.nextUndoId++,
            label,
            created_at: ts,
            undone: 0,
            before,
            after,
            opId: op.op_id,
          },
        ];
      }
      this.pendingCount = this.engine.outbox.length;
      this.rev += 1;
      return result;
    } catch (err) {
      // Roll back optimistic mutation on error
      this.engine.tables = before;
      this.engine.index.rebuild(before.node);
      this.rev += 1;
      this.showToast((err as Error).message || 'Operation failed', true);
      return null;
    }
  }

  async undo(): Promise<void> {
    if (this.engine.meta.readonly) {
      this.showToast('database is read-only', true);
      return;
    }
    // Online synced/online mode with empty outbox -> delegate to authoritative server undo!
    if (this.engine.mode !== 'local' && this.status !== 'offline' && this.engine.outbox.length === 0) {
      try {
        const resp = await fetch(`${this.engine.apiBase}/api/sync/push`, {
          method: 'POST',
          credentials: 'same-origin',
          headers: {
            'Content-Type': 'application/json',
            Accept: 'application/json',
            'X-Requested-With': 'treenode',
          },
          body: JSON.stringify({
            client_id: this.engine.getClientId(),
            ops: [{ op_id: this.engine.newOpId(), type: 'undo', ts: monotonicUtcNow(), payload: {} }],
          }),
        });
        const data = await resp.json();
        const r0 = data?.results?.[0];
        if (!resp.ok || !data?.ok || r0?.status === 'error') {
          this.showToast(r0?.error || data?.error || 'Undo failed', true);
          return;
        }
        await this.engine.syncNow();
        this.showToast(r0?.label ? `undid: ${r0.label}` : 'nothing to undo');
        return;
      } catch {
        // Fall through to offline undo if network dropped
      }
    }

    // Local / Offline undo
    const active = [...this.localUndo].reverse().find((g) => g.undone === 0);
    if (!active) {
      this.showToast('nothing to undo');
      return;
    }
    this.engine.tables = JSON.parse(JSON.stringify(active.before)) as DbTables;
    this.engine.index.rebuild(this.engine.tables.node);
    active.undone = 1;
    // If this op was never pushed yet, pop it cleanly from outbox!
    if (active.opId) {
      this.engine.outbox = this.engine.outbox.filter((o) => o.op_id !== active.opId);
    }
    this.pendingCount = this.engine.outbox.length;
    await this.engine.persist();
    this.rev += 1;
    this.showToast(`undid: ${active.label}`);
  }

  async redo(): Promise<void> {
    if (this.engine.meta.readonly) {
      this.showToast('database is read-only', true);
      return;
    }
    if (this.engine.mode !== 'local' && this.status !== 'offline' && this.engine.outbox.length === 0) {
      try {
        const resp = await fetch(`${this.engine.apiBase}/api/sync/push`, {
          method: 'POST',
          credentials: 'same-origin',
          headers: {
            'Content-Type': 'application/json',
            Accept: 'application/json',
            'X-Requested-With': 'treenode',
          },
          body: JSON.stringify({
            client_id: this.engine.getClientId(),
            ops: [{ op_id: this.engine.newOpId(), type: 'redo', ts: monotonicUtcNow(), payload: {} }],
          }),
        });
        const data = await resp.json();
        const r0 = data?.results?.[0];
        if (!resp.ok || !data?.ok || r0?.status === 'error') {
          this.showToast(r0?.error || data?.error || 'Redo failed', true);
          return;
        }
        await this.engine.syncNow();
        this.showToast(r0?.label ? `redid: ${r0.label}` : 'nothing to redo');
        return;
      } catch {
        // Fall through to local redo
      }
    }

    const undone = this.localUndo.find((g) => g.undone === 1);
    if (!undone) {
      this.showToast('nothing to redo');
      return;
    }
    this.engine.tables = JSON.parse(JSON.stringify(undone.after)) as DbTables;
    this.engine.index.rebuild(this.engine.tables.node);
    undone.undone = 0;
    await this.engine.persist();
    this.rev += 1;
    this.showToast(`redid: ${undone.label}`);
  }

  async undoTo(groupId: number): Promise<void> {
    if (this.engine.meta.readonly) {
      this.showToast('database is read-only', true);
      return;
    }
    if (this.engine.mode !== 'local' && this.status !== 'offline' && this.engine.outbox.length === 0) {
      try {
        const resp = await fetch(`${this.engine.apiBase}/api/sync/push`, {
          method: 'POST',
          credentials: 'same-origin',
          headers: {
            'Content-Type': 'application/json',
            Accept: 'application/json',
            'X-Requested-With': 'treenode',
          },
          body: JSON.stringify({
            client_id: this.engine.getClientId(),
            ops: [{ op_id: this.engine.newOpId(), type: 'undo_to', ts: monotonicUtcNow(), payload: { group_id: groupId } }],
          }),
        });
        const data = await resp.json();
        const r0 = data?.results?.[0];
        if (!resp.ok || !data?.ok || r0?.status === 'error') {
          this.showToast(r0?.error || data?.error || 'Jump failed', true);
          return;
        }
        await this.engine.syncNow();
        const steps = r0?.steps ?? 0;
        this.showToast(steps ? `jumped ${steps} step(s)` : 'already at that point');
        return;
      } catch {
        // Fall through to local undoTo
      }
    }

    const idx = this.localUndo.findIndex((g) => g.id === groupId);
    if (idx < 0) {
      this.showToast('history entry not found', true);
      return;
    }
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
    if (steps > 0) {
      this.engine.tables = JSON.parse(JSON.stringify(target.after)) as DbTables;
      this.engine.index.rebuild(this.engine.tables.node);
      await this.engine.persist();
      this.rev += 1;
    }
    this.showToast(steps ? `jumped ${steps} step(s)` : 'already at that point');
  }

  async clearUndo(): Promise<void> {
    if (this.engine.meta.readonly) {
      this.showToast('database is read-only', true);
      return;
    }
    if (this.engine.mode !== 'local' && this.status !== 'offline' && this.engine.outbox.length === 0) {
      try {
        const resp = await fetch(`${this.engine.apiBase}/api/sync/push`, {
          method: 'POST',
          credentials: 'same-origin',
          headers: {
            'Content-Type': 'application/json',
            Accept: 'application/json',
            'X-Requested-With': 'treenode',
          },
          body: JSON.stringify({
            client_id: this.engine.getClientId(),
            ops: [{ op_id: this.engine.newOpId(), type: 'undo.clear', ts: monotonicUtcNow(), payload: {} }],
          }),
        });
        const data = await resp.json();
        const r0 = data?.results?.[0];
        if (!resp.ok || !data?.ok || r0?.status === 'error') {
          this.showToast(r0?.error || data?.error || 'Clear history failed', true);
          return;
        }
        this.localUndo = [];
        await this.engine.syncNow();
        this.showToast('history cleared');
        return;
      } catch {
        // Fall through to local clear
      }
    }
    this.localUndo = [];
    this.rev += 1;
    this.showToast('history cleared');
  }
}
