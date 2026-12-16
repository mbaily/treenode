/**
 * In-memory index of the node tree (exact port of `src/treenode/core/index.py`).
 */

import { pyCasefold } from './domain/pystr';
import type { NodeRow } from './types';

export interface IndexEntry {
  id: number;
  parent_id: number | null;
  position: number;
  name: string;
  type_id: number;
  deleted_at: string | null;
  branch_id: number | null;
}

export class NodeIndex {
  entries = new Map<number, IndexEntry>();
  private _children = new Map<number | null, number[]>();
  private _dirty = new Set<number | null>();

  constructor(nodes: NodeRow[] = []) {
    this.rebuild(nodes);
  }

  rebuild(nodes: NodeRow[]): void {
    this.entries.clear();
    this._children.clear();
    this._dirty.clear();
    for (const r of nodes) {
      const e: IndexEntry = {
        id: r.id,
        parent_id: r.parent_id,
        position: r.position,
        name: r.name,
        type_id: r.type_id,
        deleted_at: r.deleted_at,
        branch_id: r.branch_id ?? null,
      };
      this.entries.set(e.id, e);
      let list = this._children.get(e.parent_id);
      if (!list) {
        list = [];
        this._children.set(e.parent_id, list);
      }
      list.push(e.id);
    }
    for (const k of this._children.keys()) {
      this._dirty.add(k);
    }
  }

  onInsert(row: NodeRow): void {
    const e: IndexEntry = {
      id: row.id,
      parent_id: row.parent_id,
      position: row.position,
      name: row.name,
      type_id: row.type_id,
      deleted_at: row.deleted_at,
      branch_id: row.branch_id ?? null,
    };
    this.entries.set(e.id, e);
    let list = this._children.get(e.parent_id);
    if (!list) {
      list = [];
      this._children.set(e.parent_id, list);
    }
    if (!list.includes(e.id)) list.push(e.id);
    this._dirty.add(e.parent_id);
  }

  onUpdate(nodeId: number, changes: Partial<NodeRow>): void {
    const e = this.entries.get(nodeId);
    if (!e) return;
    if ('parent_id' in changes && changes.parent_id !== e.parent_id) {
      const oldList = this._children.get(e.parent_id);
      if (oldList) {
        const idx = oldList.indexOf(nodeId);
        if (idx >= 0) oldList.splice(idx, 1);
      }
      const nextParent = changes.parent_id ?? null;
      let newList = this._children.get(nextParent);
      if (!newList) {
        newList = [];
        this._children.set(nextParent, newList);
      }
      if (!newList.includes(nodeId)) newList.push(nodeId);
      this._dirty.add(nextParent);
      e.parent_id = nextParent;
    }
    if ('position' in changes && changes.position !== undefined) {
      e.position = changes.position;
      this._dirty.add(e.parent_id);
    }
    if ('name' in changes && changes.name !== undefined) e.name = changes.name;
    if ('type_id' in changes && changes.type_id !== undefined) e.type_id = changes.type_id;
    if ('deleted_at' in changes) e.deleted_at = changes.deleted_at ?? null;
    if ('branch_id' in changes) e.branch_id = changes.branch_id ?? null;
  }

  onDelete(nodeId: number): void {
    const e = this.entries.get(nodeId);
    if (!e) return;
    this.entries.delete(nodeId);
    const list = this._children.get(e.parent_id);
    if (list) {
      const idx = list.indexOf(nodeId);
      if (idx >= 0) list.splice(idx, 1);
    }
  }

  get(nodeId: number): IndexEntry | undefined {
    return this.entries.get(nodeId);
  }

  has(nodeId: number): boolean {
    return this.entries.has(nodeId);
  }

  private _sorted(parentId: number | null): number[] {
    const kids = this._children.get(parentId);
    if (!kids) return [];
    if (this._dirty.has(parentId)) {
      kids.sort((a, b) => {
        const ea = this.entries.get(a)!;
        const eb = this.entries.get(b)!;
        return ea.position - eb.position || ea.id - eb.id;
      });
      this._dirty.delete(parentId);
    }
    return kids;
  }

  children(parentId: number | null): number[] {
    return this._sorted(parentId).filter((i) => {
      const e = this.entries.get(i)!;
      return e.deleted_at === null && e.branch_id === null && e.position >= 0;
    });
  }

  roots(): number[] {
    return this.children(null);
  }

  hasChildren(nodeId: number): boolean {
    return this.children(nodeId).length > 0;
  }

  ancestors(nodeId: number): number[] {
    const out: number[] = [];
    const seen = new Set<number>([nodeId]);
    let p = this.entries.get(nodeId)?.parent_id ?? null;
    while (p !== null && !seen.has(p)) {
      const e = this.entries.get(p);
      if (!e) break;
      seen.add(p);
      out.push(p);
      p = e.parent_id;
    }
    return out;
  }

  isTrashed(nodeId: number): boolean {
    let cur: number | null = nodeId;
    const seen = new Set<number>();
    while (cur !== null && !seen.has(cur)) {
      seen.add(cur);
      const e = this.entries.get(cur);
      if (!e) return false;
      if (e.deleted_at !== null) return true;
      cur = e.parent_id;
    }
    return false;
  }

  isInInactiveBranch(nodeId: number): boolean {
    let cur: number | null = nodeId;
    const seen = new Set<number>();
    while (cur !== null && !seen.has(cur)) {
      seen.add(cur);
      const e = this.entries.get(cur);
      if (!e) return false;
      if (e.branch_id !== null) return true;
      cur = e.parent_id;
    }
    return false;
  }

  isLive(nodeId: number): boolean {
    return (
      this.entries.has(nodeId) &&
      !this.isTrashed(nodeId) &&
      !this.isInInactiveBranch(nodeId)
    );
  }

  /** Visible nodes whose name and immediate ancestors match the path suffix. */
  matchingNamePath(path: string): number[] {
    const names = path.split('/');
    if (names.some((name) => !name)) return [];
    const matches: number[] = [];
    for (const id of this.walk()) {
      let entry = this.get(id);
      for (let i = names.length - 1; i >= 0; i--) {
        if (!entry || entry.name !== names[i]) break;
        if (i === 0) matches.push(id);
        entry = entry.parent_id === null ? undefined : this.get(entry.parent_id);
      }
    }
    return matches;
  }

  path(nodeId: number, sep = '/'): string {
    const e = this.entries.get(nodeId);
    if (!e) return `#${nodeId}`;
    const names = this.ancestors(nodeId)
      .reverse()
      .map((i) => this.entries.get(i)!.name);
    names.push(e.name);
    return names.join(sep);
  }

  orderKey(nodeId: number): number[] {
    const chain = [nodeId, ...this.ancestors(nodeId)].reverse();
    return chain.map((i) => this.entries.get(i)?.position ?? 0);
  }

  compareOrderKey(a: number, b: number): number {
    const ka = this.orderKey(a);
    const kb = this.orderKey(b);
    const len = Math.min(ka.length, kb.length);
    for (let i = 0; i < len; i++) {
      if (ka[i] !== kb[i]) return ka[i] - kb[i];
    }
    return ka.length - kb.length;
  }

  *walk(root: number | null = null, includeRoot = false): Generator<number> {
    if (root !== null && includeRoot) {
      yield root;
    }
    const stack = this.children(root).slice().reverse();
    while (stack.length > 0) {
      const i = stack.pop()!;
      yield i;
      const kids = this.children(i);
      for (let k = kids.length - 1; k >= 0; k--) {
        stack.push(kids[k]);
      }
    }
  }

  descendants(nodeId: number): number[] {
    const out: number[] = [];
    const stack = this._sorted(nodeId).slice().reverse();
    const seen = new Set<number>([nodeId]);
    while (stack.length > 0) {
      const i = stack.pop()!;
      if (seen.has(i)) continue;
      seen.add(i);
      out.push(i);
      const kids = this._sorted(i);
      for (let k = kids.length - 1; k >= 0; k--) {
        stack.push(kids[k]);
      }
    }
    return out;
  }

  topmost(ids: Iterable<number>): number[] {
    const s = new Set(ids);
    const out = [...s].filter((i) => !this.ancestors(i).some((a) => s.has(a)));
    out.sort((a, b) => this.compareOrderKey(a, b));
    return out;
  }

  search(text: string, root: number | null = null): number[] {
    const needle = pyCasefold(text);
    if (!needle) return [];
    const out: number[] = [];
    for (const i of this.walk(root)) {
      if (pyCasefold(this.entries.get(i)!.name).includes(needle)) {
        out.push(i);
      }
    }
    return out;
  }
}
