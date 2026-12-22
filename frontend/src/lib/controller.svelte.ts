/**
 * Reactive Svelte 5 database controller: per-browser view state (expanded,
 * selection, hoist, wrap, current, toasts) around a TreenodeClient, which owns
 * editing, sync and undo/redo (see client.ts). This class adds reactivity
 * (`rev`) and turns client errors into toasts.
 */

import {
  TreenodeClient,
  type EventLogPage,
  type EventLogQuery,
  type HistoryResult,
  type LocalOpResult,
} from './client';
import type * as ops from './domain/ops';
import { getExpandedSync, getPref, setExpandedSync, setPref } from './idb';
import { getSettings } from './settings';
import { toastEnabled, type Toast, type ToastId } from './toasts';
import type { SyncEngine, SyncStatus } from './sync';
import type { DbTables, IdMap, LwwMap, SyncConflictEntry, UndoHistoryItem } from './types';

export type { LocalUndoEntry } from './client';

export interface OpenNotesOpts {
  order?: () => number[];
  onClose?: (lastId: number) => void;
}

export class DbController {
  readonly client: TreenodeClient;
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
  wrap = $state(getSettings().wrapByDefault);
  dragDrop = $state(getSettings().treeDragDrop);
  treeFilter = $state('');
  rowFields = $state<string[]>([]);

  // Notifications & scroll helpers
  toastMsg = $state('');
  toastError = $state(false);
  pendingScrollHeading = $state<string | null>(null);
  shouldScrollCurrentIntoView = $state(false);
  /** Set by DbShell: opens the full-screen notes editor (its own URL, node/ID/edit). */
  openNotesHandler: ((id: number, opts: OpenNotesOpts) => void) | null = null;
  conflicts = $state<SyncConflictEntry[]>([]);
  conflictNotify = $state(true);
  private toastTimer: ReturnType<typeof setTimeout> | null = null;

  private expandedInitialized = false;
  /** Toast to show when the running command's edit is applied (see run). */
  private applyToast: Toast | '' | undefined = undefined;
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
    this.client = new TreenodeClient({
      dbKey: opts.dbKey,
      mode: opts.mode,
      apiBase: opts.apiBase,
      title: opts.title,
      readonly: opts.readonly,
      defaultCurrency: opts.defaultCurrency,
    });
    this.engine = this.client.engine;
    // Redraw (and show the command's toast) as soon as an edit is applied
    // locally, not after it has been saved and pushed.
    this.client.onLocalChange = () => {
      this.rev += 1;
      if (this.applyToast !== undefined) {
        if (this.applyToast === '') this.showToast(null, '');
        else this.showToast(...this.applyToast);
        this.applyToast = undefined;
      }
    };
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
          this.showToast('sync.error', ev.error, true);
        }
        if (ev.skipped && ev.skipped.length > 0) {
          const plain = [...ev.skipped, ...this.conflicts.map((c) => ({ ...c }))].slice(0, 50);
          this.conflicts = plain;
          void setPref(`conflicts:${this.engine.dbKey}`, plain);
          if (this.conflictNotify) {
            const n = ev.skipped.length;
            this.showToast(
              'sync.conflict',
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
    return this.client.undoHistory(this.status);
  }

  /** Synchronously hydrate from server-inlined snapshot so Frame 1 renders the full view with zero flicker. */
  bootstrap(snap: {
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
      // Restore per-browser expanded state from localStorage. The IndexedDB pref is
      // only read as a fallback for state saved by older versions; it is no longer
      // written (one copy is enough: fewer writes to phone storage).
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
        setExpandedSync(this.engine.dbKey, [...this.expanded]);
      }
      this.expandedInitialized = true;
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

  /** Show toast `id` (unless the server config switches it off); id null
   * with an empty message just clears the current toast. */
  showToast(id: ToastId | null, msg: string, isError = false): void {
    if (id !== null && !toastEnabled(id)) return;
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
    if (ok) this.showToast('clipboard.copied', `Copied path: ${text}`);
    else this.showToast('clipboard.failed', 'Could not copy to clipboard', true);
  }

  /**
   * Node ids as rows appear in the tree (tree order, children only under
   * expanded nodes, from the hoisted node if any): the order the notes
   * editor's previous/next steps through.
   */
  /**
   * Open the full-screen notes editor on a node. It gets its own URL
   * (node/ID/edit), so the browser's back button closes it. `order` is what
   * ◀ ▶ step through (default: the tree's visible rows); `onClose` runs with
   * the node whose notes were last open.
   */
  openNotes(id: number, opts: OpenNotesOpts = {}): void {
    this.openNotesHandler?.(id, opts);
  }

  visibleOrder(): number[] {
    const idx = this.engine.index;
    const out: number[] = [];
    const root = this.hoist !== null && idx.isLive(this.hoist) ? this.hoist : null;
    const stack = [...idx.children(root)].reverse();
    while (stack.length) {
      const id = stack.pop()!;
      out.push(id);
      if (this.expanded.has(id)) stack.push(...[...idx.children(id)].reverse());
    }
    return out;
  }

  // ---- View State Helpers ---------------------------------------------------

  private persistExpanded(): void {
    if (!this.expandedInitialized) return;
    setExpandedSync(this.engine.dbKey, [...this.expanded]);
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
    this.showToast('tree.expanded_all', 'expanded all');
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
    this.showToast('tree.collapsed_all', 'collapsed all');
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
    this.showToast('tree.expanded_subtree', 'expanded subtree');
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
    this.showToast('tree.collapsed_subtree', 'collapsed subtree');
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
    this.showToast('selection.subtree', `selected subtree (${this.selection.size} total, +${added})`);
  }

  selectAllVisible(visibleIds: number[]): void {
    const live = visibleIds.filter((i) => this.engine.index.isLive(i));
    this.selection = new Set(live);
    this.showToast('selection.visible', `selected ${live.length} visible node(s)`);
  }

  invertSelection(visibleIds: number[]): void {
    const next = new Set(this.selection);
    for (const id of visibleIds) {
      if (!this.engine.index.isLive(id)) continue;
      if (next.has(id)) next.delete(id);
      else next.add(id);
    }
    this.selection = next;
    this.showToast('selection.inverted', `inverted selection (${next.size} selected)`);
  }

  setRowFields(fields: string[]): void {
    const clean = [...new Set(fields.map((f) => f.trim()).filter(Boolean))];
    this.rowFields = clean;
    void setPref(`rowFields:${this.engine.dbKey}`, clean);
  }

  toggleSelect(nid: number): void {
    if (!this.engine.index.isLive(nid)) {
      this.showToast('selection.not_in_tree', 'node is not in the tree', true);
      return;
    }
    const next = new Set(this.selection);
    if (next.has(nid)) next.delete(nid);
    else next.add(nid);
    this.selection = next;
  }

  clearSelection(): void {
    this.selection = new Set();
    this.showToast('selection.cleared', 'selection cleared');
  }

  addToSelection(ids: number[], toast?: Toast): void {
    const next = new Set(this.selection);
    for (const i of ids) next.add(i);
    this.selection = next;
    if (toast) this.showToast(...toast);
  }

  replaceSelection(ids: number[], toast?: Toast): void {
    this.selection = new Set(ids);
    if (toast) this.showToast(...toast);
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
    this.client.remapUndo(idMap);
    const nmap = idMap.node;
    if (!nmap) return;
    const mapOne = (id: number) => nmap[String(id)] ?? id;
    this.expanded = new Set([...this.expanded].map(mapOne));
    this.selection = new Set([...this.selection].map(mapOne));
    if (this.current !== null) this.current = mapOne(this.current);
    if (this.hoist !== null) this.hoist = mapOne(this.hoist);
    this.persistExpanded();
  }

  // ---- Editing (delegated to TreenodeClient) ---------------------------------

  makeOpCtx(): ops.OpContext {
    return this.client.makeOpCtx();
  }

  /** Resolve a temporary local ID to its remapped server ID (if already synced). */
  resolveId(kind: string, id: number): number {
    return this.client.resolveId(kind, id);
  }

  /**
   * Execute a domain mutation optimistically locally and enqueue its SyncOp.
   * Returns the result of `localFn`, or `null` if rejected (e.g. validation / readonly).
   * Prefer `run(() => ctrl.client.<command>(...))`.
   */
  async mutate<T>(
    label: string,
    localFn: (ctx: ops.OpContext) => LocalOpResult<T>,
    toast?: Toast | '',
    recordUndo = true,
  ): Promise<T | null> {
    return this.run(() => this.client.mutate(label, localFn, { recordUndo }), toast);
  }

  /**
   * Run a client command for the UI: `toast` ([id, message]) is shown when
   * the edit is applied locally (undefined: leave the toast alone; '' clears
   * it); errors become error toasts. Returns the command's result, or null if
   * it failed.
   */
  async run<T>(cmd: () => Promise<T>, toast?: Toast | ''): Promise<T | null> {
    // Finish cache hydration before setting the synchronous local-apply toast.
    if (this.engine.needsCacheInit) {
      try {
        await this.engine.prepareCachedEdit();
      } catch (error) {
        this.showToast('op.failed', (error as Error).message, true);
        return null;
      }
    }
    if (this.engine.meta.readonly) {
      this.showToast('db.readonly', 'database is read-only', true);
      return null;
    }
    if (this.engine.mode !== 'local' && !this.engine.meta.fileUuid) {
      this.showToast('op.failed', 'Database has not loaded yet — reconnect to load', true);
      return null;
    }
    this.applyToast = toast;
    let p: Promise<T>;
    try {
      p = cmd(); // the local edit is applied synchronously inside
    } finally {
      this.applyToast = undefined;
    }
    try {
      return await p;
    } catch (err) {
      this.showToast('op.failed', (err as Error).message || 'Operation failed', true);
      return null;
    } finally {
      this.pendingCount = this.engine.outbox.length;
      this.rev += 1;
    }
  }

  private async history(id: ToastId, fn: () => Promise<HistoryResult>): Promise<void> {
    if (this.engine.meta.readonly) {
      this.showToast('db.readonly', 'database is read-only', true);
      return;
    }
    const r = await fn();
    this.pendingCount = this.engine.outbox.length;
    this.rev += 1;
    this.showToast(id, r.message, !r.ok);
  }

  async undo(): Promise<void> {
    await this.history('history.undo', () => this.client.undo(this.status));
  }

  async redo(): Promise<void> {
    await this.history('history.redo', () => this.client.redo(this.status));
  }

  async undoTo(groupId: number): Promise<void> {
    await this.history('history.undo_to', () => this.client.undoTo(groupId, this.status));
  }

  async clearUndo(): Promise<void> {
    await this.history('history.cleared', () => this.client.clearUndo(this.status));
  }

  async fetchEvents(opts: EventLogQuery = {}): Promise<EventLogPage> {
    return this.client.fetchEvents(opts);
  }
}
