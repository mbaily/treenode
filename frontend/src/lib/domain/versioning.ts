/**
 * Node snapshots, whole-DB snapshots, per-node subtree branches, and structured diffs.
 * 1:1 TypeScript port of `src/treenode/core/versioning.py`.
 */

import pako from 'pako';
import { monotonicUtcNow } from '../lww';
import type {
  DbSnapshotRow,
  DbTables,
  FieldDefRow,
  FieldKind,
  NodeBranchRow,
  NodeRow,
} from '../types';
import {
  OPTION_KEYS,
  convertFieldValue,
  fieldDefFromRow,
  formatFieldValue,
  fromStorage,
  toStorage,
  validateFieldValue,
  type ParsedFieldDef,
} from './fields';
import * as ops from './ops';
import { pyCasefold, pyStrip, sqliteNocase } from './pystr';
import { Sheet } from './sheet';
import { effectiveTypeFields, getType, ownFieldDefs } from './typesys';

const ROOT_TYPE_ID = 1;

function defOptionsRow(opts: Record<string, unknown>): Partial<FieldDefRow> {
  const out: Partial<FieldDefRow> = {};
  for (const k of OPTION_KEYS) {
    if (!(k in opts)) continue;
    const v = opts[k];
    if (k === 'required') out.required = v ? 1 : 0;
    else if (k === 'allow_cancelled') out.allow_cancelled = v ? 1 : 0;
    else if (k === 'enum_values') {
      out.enum_values = Array.isArray(v) ? JSON.stringify(v) : null;
    } else {
      (out as Record<string, unknown>)[k] = v ?? null;
    }
  }
  return out;
}

export const MAIN_BRANCH = 'main';

// =============================================================================
// Data transfer objects
// =============================================================================

export interface BranchInfo {
  id: number;
  node_id: number;
  name: string;
  is_active: boolean;
  stash_node_id: number | null;
  base_snapshot_id: number | null;
  created_at: string;
  updated_at: string;
  node_count: number;
}

export interface SnapshotInfo {
  id: number;
  node_id: number;
  label: string;
  branch_name: string;
  node_count: number;
  created_at: string;
}

export interface DbSnapshotInfo {
  id: number;
  label: string;
  node_count: number;
  created_at: string;
  size_bytes: number;
}

export interface SheetCellDiff {
  coord: string;
  old_raw: string | null;
  new_raw: string | null;
  old_display: string | null;
  new_display: string | null;
}

export interface FieldDiff {
  name: string;
  kind: string;
  old_value: string | null;
  new_value: string | null;
  sheet_cells: SheetCellDiff[];
}

export interface NodeDiff {
  path: string;
  status: 'added' | 'removed' | 'modified';
  old_name: string | null;
  new_name: string | null;
  old_type: string | null;
  new_type: string | null;
  moved_from: string | null;
  notes_diff: string[];
  tags_added: string[];
  tags_removed: string[];
  field_diffs: FieldDiff[];
}

export interface SubtreeDiff {
  left_label: string;
  right_label: string;
  nodes: NodeDiff[];
  is_empty: boolean;
  summary: string;
}

export interface DbDiff {
  snapshot_label: string;
  current_label: string;
  types_added: string[];
  types_removed: string[];
  subtree_diff: SubtreeDiff;
  is_empty: boolean;
  summary: string;
}

export interface SerializedFieldValue {
  name: string;
  kind: string;
  is_adhoc: boolean;
  value_text: string;
  value_num: number | null;
  currency_code: string | null;
}

export interface SerializedAdhocDef {
  name: string;
  kind: string;
  position: number;
  options: Record<string, unknown>;
}

export interface SerializedNode {
  orig_id: number;
  name: string;
  notes: string;
  type_id: number;
  type_name: string;
  manual_tags: string[];
  adhoc_defs: SerializedAdhocDef[];
  values: SerializedFieldValue[];
  children: SerializedNode[];
}

// =============================================================================
// Compression helpers (whole-DB snapshots — compatible with Python zlib+base64)
// =============================================================================

function bytesToBase64(bytes: Uint8Array): string {
  let bin = '';
  const chunk = 0x8000;
  for (let i = 0; i < bytes.length; i += chunk) {
    bin += String.fromCharCode(...bytes.subarray(i, i + chunk));
  }
  return btoa(bin);
}

function base64ToBytes(b64: string): Uint8Array {
  const bin = atob(b64);
  const out = new Uint8Array(bin.length);
  for (let i = 0; i < bin.length; i++) {
    out[i] = bin.charCodeAt(i);
  }
  return out;
}

export function compressJson(obj: unknown): string {
  const jsonStr = JSON.stringify(obj);
  const utf8 = new TextEncoder().encode(jsonStr);
  const deflated = pako.deflate(utf8, { level: 6 });
  return 'gz:' + bytesToBase64(deflated);
}

export function decompressJson(text: string): unknown {
  if (text.startsWith('gz:')) {
    const bytes = base64ToBytes(text.slice(3));
    const inflated = pako.inflate(bytes);
    return JSON.parse(new TextDecoder().decode(inflated));
  }
  return JSON.parse(text);
}

// =============================================================================
// Branch lookup helpers
// =============================================================================

export function activeBranchName(tables: DbTables, nodeId: number): string | null {
  const row = tables.node_branch.find((b) => b.node_id === nodeId && b.is_active === 1);
  return row ? row.name : null;
}

export function activeNonMainBranches(tables: DbTables): Map<number, string> {
  const out = new Map<number, string>();
  for (const b of tables.node_branch) {
    if (b.is_active === 1 && b.name !== MAIN_BRANCH) {
      out.set(b.node_id, b.name);
    }
  }
  return out;
}

export function inactiveBranchLabel(tables: DbTables, nodeId: number): string | null {
  let cur: number | null = nodeId;
  const seen = new Set<number>();
  while (cur !== null && !seen.has(cur)) {
    seen.add(cur);
    const row = tables.node.find((n) => n.id === cur);
    if (!row) return null;
    if (row.branch_id !== null) {
      const b = tables.node_branch.find((x) => x.id === row.branch_id);
      return b ? b.name : 'inactive';
    }
    cur = row.parent_id;
  }
  return null;
}

function activeChildrenInScope(tables: DbTables, parentId: number, branchId: number | null): number[] {
  return tables.node
    .filter(
      (n) =>
        n.parent_id === parentId &&
        n.deleted_at === null &&
        n.branch_id === branchId &&
        n.position >= 0,
    )
    .sort((a, b) => a.position - b.position || a.id - b.id)
    .map((n) => n.id);
}

function subtreeIdsInScope(tables: DbTables, rootId: number, branchId: number | null): number[] {
  const out: number[] = [];
  const stack = [rootId];
  while (stack.length > 0) {
    const nid = stack.pop()!;
    out.push(nid);
    const kids = activeChildrenInScope(tables, nid, branchId);
    for (let i = kids.length - 1; i >= 0; i--) {
      stack.push(kids[i]);
    }
  }
  return out;
}

export function listBranches(tables: DbTables, nodeId: number): BranchInfo[] {
  const rows = tables.node_branch
    .filter((b) => b.node_id === nodeId)
    .sort((a, b) => {
      const am = a.name === MAIN_BRANCH ? 0 : 1;
      const bm = b.name === MAIN_BRANCH ? 0 : 1;
      return am - bm || a.id - b.id;
    });
  const nodeRow = tables.node.find((n) => n.id === nodeId);
  const enclosingBid = nodeRow ? nodeRow.branch_id : null;
  return rows.map((r) => {
    let cnt = 0;
    if (r.is_active) {
      cnt = subtreeIdsInScope(tables, nodeId, enclosingBid).length;
    } else if (r.stash_node_id !== null) {
      cnt = subtreeIdsInScope(tables, r.stash_node_id, r.id).length;
    }
    return {
      id: r.id,
      node_id: r.node_id,
      name: r.name,
      is_active: Boolean(r.is_active),
      stash_node_id: r.stash_node_id,
      base_snapshot_id: r.base_snapshot_id,
      created_at: r.created_at,
      updated_at: r.updated_at,
      node_count: cnt,
    };
  });
}

// =============================================================================
// Subtree serialization & restoration
// =============================================================================

export function serializeSubtree(
  tables: DbTables,
  rootId: number,
  branchId: number | null = null,
): [SerializedNode, number] {
  let bid = branchId;
  if (bid === null) {
    const r0 = tables.node.find((n) => n.id === rootId);
    if (!r0) throw new Error(`node ${rootId} not found`);
    bid = r0.branch_id;
  }
  let count = 0;

  const pack = (nid: number): SerializedNode => {
    count += 1;
    const row = tables.node.find((n) => n.id === nid);
    if (!row) throw new Error(`node ${nid} not found`);
    const t = getType(tables, row.type_id);
    const manualTags = tables.node_tag
      .filter((r) => r.node_id === nid && r.source === 'manual')
      .map((r) => r.tag)
      .sort();
    const adhocDefs: SerializedAdhocDef[] = ownFieldDefs(tables, 'node', nid).map((d) => {
      const options: Record<string, unknown> = {};
      for (const k of OPTION_KEYS) {
        options[k] = (d as unknown as Record<string, unknown>)[k];
      }
      return {
        name: d.name,
        kind: d.kind,
        position: d.position,
        options,
      };
    });
    const defsById = new Map(tables.field_def.map((d) => [d.id, d]));
    const values: SerializedFieldValue[] = tables.field_value
      .filter((v) => v.node_id === nid && defsById.has(v.field_def_id))
      .map((v) => ({ v, fd: defsById.get(v.field_def_id)! }))
      .sort((a, b) => a.fd.position - b.fd.position || a.fd.id - b.fd.id)
      .map(({ v, fd }) => ({
        name: fd.name,
        kind: fd.kind,
        is_adhoc: fd.owner_kind === 'node',
        value_text: v.value_text,
        value_num: v.value_num,
        currency_code: v.currency_code,
      }));
    const kids = activeChildrenInScope(tables, nid, bid).map(pack);
    return {
      orig_id: nid,
      name: row.name,
      notes: row.notes,
      type_id: row.type_id,
      type_name: t.name,
      manual_tags: manualTags,
      adhoc_defs: adhocDefs,
      values,
      children: kids,
    };
  };

  return [pack(rootId), count];
}

function resolveTypeId(tables: DbTables, nodeData: SerializedNode): number {
  const tid = nodeData.type_id;
  const tname = nodeData.type_name;
  if (tid !== undefined && tid !== null) {
    const r = tables.type.find((t) => t.id === tid);
    if (r && (!tname || pyCasefold(r.name) === pyCasefold(tname))) {
      return tid;
    }
  }
  if (tname) {
    const key = sqliteNocase(tname);
    const r = tables.type.find((t) => sqliteNocase(t.name) === key);
    if (r) return r.id;
  }
  return ROOT_TYPE_ID;
}

function applyNodeData(
  ctx: ops.OpContext,
  nid: number,
  data: SerializedNode,
  idMap: Map<number, number>,
  now: string,
): void {
  const { tables } = ctx;
  const tid = resolveTypeId(tables, data);
  const nodeRow = tables.node.find((n) => n.id === nid);
  if (!nodeRow) return;
  nodeRow.name = data.name;
  nodeRow.notes = data.notes ?? '';
  nodeRow.type_id = tid;
  nodeRow.modified_at = now;

  tables.node_tag = tables.node_tag.filter((r) => r.node_id !== nid);
  tables.field_value = tables.field_value.filter((r) => r.node_id !== nid);
  for (const tag of data.manual_tags ?? []) {
    if (!tables.node_tag.some((r) => r.node_id === nid && r.tag === tag && r.source === 'manual')) {
      tables.node_tag.push({ node_id: nid, tag, source: 'manual' });
    }
  }

  const typeDefs = new Map<string, ParsedFieldDef>(
    effectiveTypeFields(tables, tid).map((d) => [pyCasefold(d.name), d]),
  );
  const existingAdhoc = new Map<string, ParsedFieldDef>(
    ownFieldDefs(tables, 'node', nid).map((d) => [pyCasefold(d.name), d]),
  );
  const adhocByName = new Map<string, ParsedFieldDef>();
  const keptAdhocIds = new Set<number>();

  for (const ad of data.adhoc_defs ?? []) {
    const key = pyCasefold(ad.name);
    if (typeDefs.has(key) || adhocByName.has(key)) continue;
    const opts = ad.options ?? {};
    const oldD = existingAdhoc.get(key);
    let did: number;
    if (oldD && oldD.kind === ad.kind) {
      const row = tables.field_def.find((d) => d.id === oldD.id)!;
      row.name = ad.name;
      row.position = adhocByName.size;
      Object.assign(row, defOptionsRow(opts));
      did = oldD.id;
    } else {
      did = ctx.allocId();
      const row: FieldDefRow = {
        id: did,
        owner_kind: 'node',
        owner_id: nid,
        name: ad.name,
        kind: ad.kind as FieldKind,
        position: adhocByName.size,
        required: 0,
        default_value: null,
        min_value: null,
        max_value: null,
        regex: null,
        enum_values: null,
        rollup: null,
        overrides_def_id: null,
        allow_cancelled: 0,
        ...defOptionsRow(opts),
      };
      tables.field_def.push(row);
    }
    keptAdhocIds.add(did);
    const fdRow = tables.field_def.find((d) => d.id === did)!;
    adhocByName.set(key, fieldDefFromRow(fdRow));
  }

  for (const oldD of existingAdhoc.values()) {
    if (!keptAdhocIds.has(oldD.id)) {
      tables.field_def = tables.field_def.filter((d) => d.id !== oldD.id);
    }
  }

  for (const v of data.values ?? []) {
    const key = pyCasefold(v.name);
    const srcKind = v.kind as FieldKind;
    let dstDef = typeDefs.get(key) ?? adhocByName.get(key) ?? null;
    let rawVal = fromStorage(srcKind, v.value_text, v.currency_code ?? null);
    if (srcKind === 'node_link') {
      const mapped = idMap.get(Number(rawVal)) ?? Number(rawVal);
      if (!tables.node.some((n) => n.id === mapped)) continue;
      rawVal = mapped;
    }
    if (!dstDef) {
      const did = ctx.allocId();
      const row: FieldDefRow = {
        id: did,
        owner_kind: 'node',
        owner_id: nid,
        name: v.name,
        kind: srcKind,
        position: adhocByName.size,
        required: 0,
        default_value: null,
        min_value: null,
        max_value: null,
        regex: null,
        enum_values: null,
        rollup: null,
        overrides_def_id: null,
        allow_cancelled: 0,
      };
      tables.field_def.push(row);
      dstDef = fieldDefFromRow(row);
      adhocByName.set(key, dstDef);
    }
    const writeVal = (val: unknown) => {
      const [text, num, code] = toStorage(dstDef!.kind, val);
      const existing = tables.field_value.find(
        (x) => x.node_id === nid && x.field_def_id === dstDef!.id,
      );
      if (existing) {
        existing.value_text = text;
        existing.value_num = num;
        existing.currency_code = code;
      } else {
        tables.field_value.push({
          node_id: nid,
          field_def_id: dstDef!.id,
          value_text: text,
          value_num: num,
          currency_code: code,
        });
      }
    };
    if (dstDef.kind === srcKind) {
      try {
        validateFieldValue(dstDef, rawVal);
        writeVal(rawVal);
      } catch {
        // skip invalid restored value
      }
    } else {
      try {
        const conv = convertFieldValue(rawVal, srcKind, dstDef.kind, ctx.defaultCurrency);
        validateFieldValue(dstDef, conv);
        writeVal(conv);
      } catch {
        // skip unconvertible value
      }
    }
  }
  ops.recomputeParsedTags(tables, nid);
}

function collectAllOwnedNodes(tables: DbTables, rootIds: number[]): [number[], number[]] {
  const nodesSeen = new Set<number>();
  const nodesOrder: number[] = [];
  const branchesSeen = new Set<number>();
  const branchesOrder: number[] = [];
  const stack = [...rootIds].reverse();

  while (stack.length > 0) {
    const nid = stack.pop()!;
    if (nodesSeen.has(nid)) continue;
    nodesSeen.add(nid);
    nodesOrder.push(nid);
    const kids = tables.node
      .filter((n) => n.parent_id === nid)
      .sort((a, b) => a.position - b.position || a.id - b.id)
      .map((n) => n.id);
    for (let i = kids.length - 1; i >= 0; i--) stack.push(kids[i]);
    for (const br of tables.node_branch.filter((b) => b.node_id === nid)) {
      if (!branchesSeen.has(br.id)) {
        branchesSeen.add(br.id);
        branchesOrder.push(br.id);
      }
      if (br.stash_node_id !== null && !nodesSeen.has(br.stash_node_id)) {
        stack.push(br.stash_node_id);
      }
    }
  }
  return [nodesOrder, branchesOrder];
}

export function hardDeleteSubtrees(
  tables: DbTables,
  rootIds: number[],
  clearExternalLinks = true,
): void {
  if (rootIds.length === 0) return;
  const [doomedNodes, doomedBranches] = collectAllOwnedNodes(tables, rootIds);
  const doomedSet = new Set(doomedNodes);
  const doomedBranchSet = new Set(doomedBranches);
  const goneStrs = new Set(doomedNodes.map(String));

  if (clearExternalLinks && doomedSet.size > 0) {
    const linkDefIds = new Set(
      tables.field_def.filter((d) => d.kind === 'node_link').map((d) => d.id),
    );
    tables.field_value = tables.field_value.filter(
      (v) => !(linkDefIds.has(v.field_def_id) && goneStrs.has(v.value_text)),
    );
  }

  const doomedSnapIds = new Set(
    tables.node_snapshot.filter((s) => doomedSet.has(s.node_id)).map((s) => s.id),
  );
  for (const br of tables.node_branch) {
    if (br.base_snapshot_id !== null && doomedSnapIds.has(br.base_snapshot_id)) {
      br.base_snapshot_id = null;
    }
  }
  tables.node_branch = tables.node_branch.filter((b) => !doomedBranchSet.has(b.id));
  tables.node_snapshot = tables.node_snapshot.filter((s) => !doomedSnapIds.has(s.id));
  tables.node_tag = tables.node_tag.filter((t) => !doomedSet.has(t.node_id));
  tables.field_value = tables.field_value.filter((v) => !doomedSet.has(v.node_id));
  tables.field_def = tables.field_def.filter(
    (d) => !(d.owner_kind === 'node' && doomedSet.has(d.owner_id)),
  );
  tables.bookmark = tables.bookmark.filter((b) => !doomedSet.has(b.node_id));
  tables.node = tables.node.filter((n) => !doomedSet.has(n.id));
}

function applySubtreePayload(
  ctx: ops.OpContext,
  targetRootId: number,
  payload: SerializedNode,
  opts?: { branchId?: number | null; reuseIds?: boolean },
): void {
  const { tables } = ctx;
  const now = monotonicUtcNow();
  const r0 = tables.node.find((n) => n.id === targetRootId);
  if (!r0) throw new Error('target node not found');
  const branchId = opts?.branchId !== undefined ? opts.branchId : r0.branch_id;
  const reuseIds = opts?.reuseIds ?? true;

  const existingDesc = new Set(subtreeIdsInScope(tables, targetRootId, branchId));
  existingDesc.delete(targetRootId);

  const idMap = new Map<number, number>();
  if (payload.orig_id !== undefined) idMap.set(payload.orig_id, targetRootId);

  const kept = new Set<number>([targetRootId]);
  const nodesToFill: [number, SerializedNode][] = [[targetRootId, payload]];

  const ensureChildren = (parentId: number, kidsData: SerializedNode[]) => {
    for (let pos = 0; pos < kidsData.length; pos++) {
      const child = kidsData[pos];
      const oid = child.orig_id;
      let cid: number;
      if (reuseIds && oid !== undefined && existingDesc.has(oid) && !kept.has(oid)) {
        cid = oid;
        kept.add(cid);
        const row = tables.node.find((n) => n.id === cid)!;
        row.parent_id = parentId;
        row.position = pos;
        row.branch_id = branchId;
      } else {
        const tid = resolveTypeId(tables, child);
        cid = ctx.allocId();
        tables.node.push({
          id: cid,
          parent_id: parentId,
          position: pos,
          type_id: tid,
          name: child.name,
          notes: '',
          favourite: 0,
          expanded: 0,
          created_at: now,
          modified_at: now,
          deleted_at: null,
          deleted_batch: null,
          orig_parent_id: null,
          orig_position: null,
          branch_id: branchId,
        });
        kept.add(cid);
      }
      if (oid !== undefined) idMap.set(oid, cid);
      nodesToFill.push([cid, child]);
      ensureChildren(cid, child.children ?? []);
    }
  };

  ensureChildren(targetRootId, payload.children ?? []);

  const removed = [...existingDesc].filter((nid) => !kept.has(nid));
  if (removed.length > 0) {
    const remSet = new Set(removed);
    const topRemoved = removed.filter((nid) => {
      const p = tables.node.find((n) => n.id === nid)?.parent_id ?? null;
      return p === null || !remSet.has(p);
    });
    hardDeleteSubtrees(tables, topRemoved);
  }

  for (const [nid, data] of nodesToFill) {
    applyNodeData(ctx, nid, data, idMap, now);
  }
  ctx.index.rebuild(tables.node);
}

function cloneSubtreeIntoStash(
  ctx: ops.OpContext,
  srcRootId: number,
  dstBranchId: number,
  now: string,
): number {
  const { tables } = ctx;
  const srcRow = tables.node.find((n) => n.id === srcRootId)!;
  const srcBid = srcRow.branch_id;
  const idMap = new Map<number, number>();
  const nestedBranchOwners: [number, number][] = [];

  const cloneNodeShell = (
    oldId: number,
    parentId: number | null,
    pos: number,
    bid: number | null,
  ): number => {
    const r = tables.node.find((n) => n.id === oldId)!;
    const newId = ctx.allocId();
    tables.node.push({
      id: newId,
      parent_id: parentId,
      position: pos,
      type_id: r.type_id,
      name: r.name,
      notes: r.notes,
      favourite: 0,
      expanded: r.expanded,
      created_at: now,
      modified_at: now,
      deleted_at: null,
      deleted_batch: null,
      orig_parent_id: null,
      orig_position: null,
      branch_id: bid,
    });
    idMap.set(oldId, newId);
    return newId;
  };

  const copyAttrs = (oldId: number, newId: number) => {
    const defMap = new Map<number, number>();
    const oldDefs = tables.field_def
      .filter((d) => d.owner_kind === 'node' && d.owner_id === oldId)
      .sort((a, b) => a.position - b.position || a.id - b.id);
    for (const d of oldDefs) {
      const ndid = ctx.allocId();
      tables.field_def.push({ ...d, id: ndid, owner_id: newId });
      defMap.set(d.id, ndid);
    }
    for (const v of tables.field_value.filter((x) => x.node_id === oldId)) {
      const fd = tables.field_def.find((d) => d.id === v.field_def_id);
      let valText = v.value_text;
      let valNum = v.value_num;
      if (fd && fd.kind === 'node_link') {
        const parsed = parseInt(valText, 10);
        if (!Number.isNaN(parsed) && idMap.has(parsed)) {
          const mapped = idMap.get(parsed)!;
          valText = String(mapped);
          valNum = mapped;
        }
      }
      tables.field_value.push({
        ...v,
        node_id: newId,
        field_def_id: defMap.get(v.field_def_id) ?? v.field_def_id,
        value_text: valText,
        value_num: valNum,
      });
    }
    for (const t of tables.node_tag.filter((x) => x.node_id === oldId)) {
      tables.node_tag.push({ ...t, node_id: newId });
    }
  };

  const walkClone = (
    oldId: number,
    parentId: number | null,
    pos: number,
    srcScopeBid: number | null,
    dstScopeBid: number | null,
    cloneNested: boolean,
  ): number => {
    const newId = cloneNodeShell(oldId, parentId, pos, dstScopeBid);
    if (cloneNested) nestedBranchOwners.push([oldId, newId]);
    const kids = activeChildrenInScope(tables, oldId, srcScopeBid);
    for (let i = 0; i < kids.length; i++) {
      walkClone(kids[i], newId, i, srcScopeBid, dstScopeBid, true);
    }
    return newId;
  };

  const stashRoot = walkClone(srcRootId, null, -1, srcBid, dstBranchId, false);
  for (const [oldId, newId] of idMap.entries()) {
    copyAttrs(oldId, newId);
  }

  for (let i = 0; i < nestedBranchOwners.length; i++) {
    const [oldOwner, newOwner] = nestedBranchOwners[i];
    const brs = tables.node_branch
      .filter((b) => b.node_id === oldOwner)
      .sort((a, b) => a.id - b.id);
    for (const br of brs) {
      const newBid = ctx.allocId();
      const newBr: NodeBranchRow = {
        id: newBid,
        node_id: newOwner,
        name: br.name,
        is_active: br.is_active,
        stash_node_id: null,
        base_snapshot_id: null,
        created_at: now,
        updated_at: now,
      };
      tables.node_branch.push(newBr);
      if (!br.is_active && br.stash_node_id !== null) {
        newBr.stash_node_id = cloneSubtreeIntoStash(ctx, br.stash_node_id, newBid, now);
      }
    }
  }

  return stashRoot;
}

// =============================================================================
// Branch operations
// =============================================================================

function checkBranchName(name: string): string {
  const clean = pyStrip(name);
  if (!clean) throw new Error('branch name cannot be empty');
  if (clean.includes('\n') || clean.includes('\r')) {
    throw new Error('branch name must be a single line');
  }
  return clean;
}

function ensureMainBranch(ctx: ops.OpContext, nodeId: number, now: string): NodeBranchRow {
  const existing = ctx.tables.node_branch.find(
    (b) => b.node_id === nodeId && pyCasefold(b.name) === MAIN_BRANCH,
  );
  if (existing) return existing;
  const row: NodeBranchRow = {
    id: ctx.allocId(),
    node_id: nodeId,
    name: MAIN_BRANCH,
    is_active: 1,
    stash_node_id: null,
    base_snapshot_id: null,
    created_at: now,
    updated_at: now,
  };
  ctx.tables.node_branch.push(row);
  return row;
}

function swapRootAndStash(
  tables: DbTables,
  nodeId: number,
  outgoingBid: number,
  targetBid: number,
  stashId: number,
  now: string,
): void {
  const pRow = tables.node.find((n) => n.id === nodeId)!;
  const sRow = tables.node.find((n) => n.id === stashId)!;
  const enclosingBid = pRow.branch_id;

  const pKids = activeChildrenInScope(tables, nodeId, enclosingBid);
  const sKids = activeChildrenInScope(tables, stashId, targetBid);
  const outDesc: number[] = [];
  for (const k of pKids) outDesc.push(...subtreeIdsInScope(tables, k, enclosingBid));
  const inDesc: number[] = [];
  for (const k of sKids) inDesc.push(...subtreeIdsInScope(tables, k, targetBid));

  // 1. Swap node attributes
  const pSnap = {
    name: pRow.name,
    notes: pRow.notes,
    type_id: pRow.type_id,
    modified_at: pRow.modified_at,
  };
  pRow.name = sRow.name;
  pRow.notes = sRow.notes;
  pRow.type_id = sRow.type_id;
  pRow.modified_at = sRow.modified_at;

  sRow.name = pSnap.name;
  sRow.notes = pSnap.notes;
  sRow.type_id = pSnap.type_id;
  sRow.modified_at = pSnap.modified_at;
  sRow.branch_id = outgoingBid;

  // 2. Swap tags on P <-> S
  for (const t of tables.node_tag) {
    if (t.node_id === nodeId) t.node_id = stashId;
    else if (t.node_id === stashId) t.node_id = nodeId;
  }

  // 3. Swap field values & ad-hoc defs on P <-> S
  for (const d of tables.field_def) {
    if (d.owner_kind === 'node') {
      if (d.owner_id === nodeId) d.owner_id = stashId;
      else if (d.owner_id === stashId) d.owner_id = nodeId;
    }
  }
  for (const v of tables.field_value) {
    if (v.node_id === nodeId) v.node_id = stashId;
    else if (v.node_id === stashId) v.node_id = nodeId;
  }

  // 4. Swap direct children & branch scopes
  const pKidsSet = new Set(pKids);
  const sKidsSet = new Set(sKids);
  pKids.forEach((cid, pos) => {
    const r = tables.node.find((n) => n.id === cid)!;
    r.parent_id = stashId;
    r.position = pos;
    r.branch_id = outgoingBid;
  });
  for (const nid of outDesc) {
    if (!pKidsSet.has(nid)) {
      tables.node.find((n) => n.id === nid)!.branch_id = outgoingBid;
    }
  }
  sKids.forEach((cid, pos) => {
    const r = tables.node.find((n) => n.id === cid)!;
    r.parent_id = nodeId;
    r.position = pos;
    r.branch_id = enclosingBid;
  });
  for (const nid of inDesc) {
    if (!sKidsSet.has(nid)) {
      tables.node.find((n) => n.id === nid)!.branch_id = enclosingBid;
    }
  }

  // 5. Flip active/stash pointers on node_branch rows
  const outBr = tables.node_branch.find((b) => b.id === outgoingBid)!;
  outBr.is_active = 0;
  outBr.stash_node_id = stashId;
  outBr.updated_at = now;

  const tgtBr = tables.node_branch.find((b) => b.id === targetBid)!;
  tgtBr.is_active = 1;
  tgtBr.stash_node_id = null;
  tgtBr.updated_at = now;
}

function switchBranchInner(
  ctx: ops.OpContext,
  nodeId: number,
  targetBranchId: number,
  now: string,
): string {
  const { tables } = ctx;
  const target = tables.node_branch.find((b) => b.id === targetBranchId && b.node_id === nodeId);
  if (!target) throw new Error('branch not found on this node');
  if (target.is_active) return target.name;
  const active = tables.node_branch.find((b) => b.node_id === nodeId && b.is_active === 1);
  if (!active) throw new Error('no active branch found');
  const stashId = target.stash_node_id;
  if (stashId === null || !tables.node.some((n) => n.id === stashId)) {
    throw new Error(`branch '${target.name}' has missing stashed data`);
  }
  swapRootAndStash(tables, nodeId, active.id, target.id, stashId, now);
  ctx.index.rebuild(tables.node);
  return target.name;
}

export function createBranch(
  ctx: ops.OpContext,
  nodeId: number,
  name: string,
  opts?: { fromSnapshotId?: number | null; switchBranch?: boolean },
): number {
  const clean = checkBranchName(name);
  if (!ctx.index.isLive(nodeId)) throw new Error('node is not in the tree');
  const now = monotonicUtcNow();
  ensureMainBranch(ctx, nodeId, now);
  if (
    ctx.tables.node_branch.some(
      (b) => b.node_id === nodeId && pyCasefold(b.name) === pyCasefold(clean),
    )
  ) {
    throw new Error(`branch '${clean}' already exists on this node`);
  }

  let baseSnapId: number | null = null;
  let snapPayload: SerializedNode | null = null;
  if (opts?.fromSnapshotId !== undefined && opts.fromSnapshotId !== null) {
    const srow = ctx.tables.node_snapshot.find(
      (s) => s.id === opts.fromSnapshotId && s.node_id === nodeId,
    );
    if (!srow) throw new Error('snapshot not found on this node');
    baseSnapId = srow.id;
    snapPayload = JSON.parse(srow.payload) as SerializedNode;
  } else {
    const curBranch = activeBranchName(ctx.tables, nodeId) ?? MAIN_BRANCH;
    const [payload, cnt] = serializeSubtree(ctx.tables, nodeId);
    baseSnapId = ctx.allocId();
    ctx.tables.node_snapshot.push({
      id: baseSnapId,
      node_id: nodeId,
      label: `Base of ${clean}`,
      branch_name: curBranch,
      node_count: cnt,
      created_at: now,
      payload: JSON.stringify(payload),
    });
  }

  const newBid = ctx.allocId();
  const newBr: NodeBranchRow = {
    id: newBid,
    node_id: nodeId,
    name: clean,
    is_active: 0,
    stash_node_id: null,
    base_snapshot_id: baseSnapId,
    created_at: now,
    updated_at: now,
  };
  ctx.tables.node_branch.push(newBr);

  let stashId: number;
  if (snapPayload !== null) {
    const tid = resolveTypeId(ctx.tables, snapPayload);
    stashId = ctx.allocId();
    ctx.tables.node.push({
      id: stashId,
      parent_id: null,
      position: -1,
      type_id: tid,
      name: snapPayload.name,
      notes: '',
      favourite: 0,
      expanded: 0,
      created_at: now,
      modified_at: now,
      deleted_at: null,
      deleted_batch: null,
      orig_parent_id: null,
      orig_position: null,
      branch_id: newBid,
    });
    applySubtreePayload(ctx, stashId, snapPayload, { branchId: newBid, reuseIds: false });
  } else {
    stashId = cloneSubtreeIntoStash(ctx, nodeId, newBid, now);
  }
  newBr.stash_node_id = stashId;

  if (opts?.switchBranch !== false) {
    switchBranchInner(ctx, nodeId, newBid, now);
  } else {
    ctx.index.rebuild(ctx.tables.node);
  }
  return newBid;
}

export function switchBranch(ctx: ops.OpContext, nodeId: number, branchId: number): string {
  if (!ctx.index.isLive(nodeId)) throw new Error('node is not in the tree');
  return switchBranchInner(ctx, nodeId, branchId, monotonicUtcNow());
}

export function renameBranch(ctx: ops.OpContext, branchId: number, newName: string): void {
  const clean = checkBranchName(newName);
  const br = ctx.tables.node_branch.find((b) => b.id === branchId);
  if (!br) throw new Error('branch not found');
  if (!ctx.index.isLive(br.node_id)) throw new Error('node is not in the tree');
  if (pyCasefold(br.name) === MAIN_BRANCH) throw new Error(`cannot rename '${MAIN_BRANCH}'`);
  if (
    ctx.tables.node_branch.some(
      (b) => b.node_id === br.node_id && b.id !== branchId && pyCasefold(b.name) === pyCasefold(clean),
    )
  ) {
    throw new Error(`branch '${clean}' already exists on this node`);
  }
  br.name = clean;
  br.updated_at = monotonicUtcNow();
}

export function deleteBranch(ctx: ops.OpContext, branchId: number): void {
  const br = ctx.tables.node_branch.find((b) => b.id === branchId);
  if (!br) throw new Error('branch not found');
  const nid = br.node_id;
  if (!ctx.index.isLive(nid)) throw new Error('node is not in the tree');
  if (br.is_active) throw new Error('cannot delete the currently active branch — switch branches first');
  if (pyCasefold(br.name) === MAIN_BRANCH) throw new Error(`cannot delete '${MAIN_BRANCH}'`);

  const stashId = br.stash_node_id;
  br.stash_node_id = null;
  br.base_snapshot_id = null;
  if (stashId !== null && ctx.tables.node.some((n) => n.id === stashId)) {
    hardDeleteSubtrees(ctx.tables, [stashId]);
  }
  ctx.tables.node_branch = ctx.tables.node_branch.filter((b) => b.id !== branchId);
  const rest = ctx.tables.node_branch.filter((b) => b.node_id === nid);
  if (rest.length === 1 && pyCasefold(rest[0].name) === MAIN_BRANCH && rest[0].is_active === 1) {
    ctx.tables.node_branch = ctx.tables.node_branch.filter((b) => b.id !== rest[0].id);
  }
  ctx.index.rebuild(ctx.tables.node);
}

export function promoteBranch(ctx: ops.OpContext, branchId: number): number {
  const br = ctx.tables.node_branch.find((b) => b.id === branchId);
  if (!br) throw new Error('branch not found');
  const nid = br.node_id;
  if (!ctx.index.isLive(nid)) throw new Error('node is not in the tree');
  if (pyCasefold(br.name) === MAIN_BRANCH) throw new Error('already on main');
  const mainBr = ctx.tables.node_branch.find(
    (b) => b.node_id === nid && pyCasefold(b.name) === MAIN_BRANCH,
  );
  if (!mainBr) throw new Error('main branch not found');

  const now = monotonicUtcNow();
  const [mainPayload, cnt] = mainBr.is_active
    ? serializeSubtree(ctx.tables, nid)
    : serializeSubtree(ctx.tables, mainBr.stash_node_id!, mainBr.id);

  const safetySnapId = ctx.allocId();
  ctx.tables.node_snapshot.push({
    id: safetySnapId,
    node_id: nid,
    label: `Before promoting '${br.name}' to main`,
    branch_name: MAIN_BRANCH,
    node_count: cnt,
    created_at: now,
    payload: JSON.stringify(mainPayload),
  });

  if (!br.is_active) {
    switchBranchInner(ctx, nid, branchId, now);
  }

  const oldMainStash = mainBr.stash_node_id;
  mainBr.is_active = 1;
  mainBr.stash_node_id = null;
  mainBr.updated_at = now;
  ctx.tables.node_branch = ctx.tables.node_branch.filter((b) => b.id !== branchId);
  if (oldMainStash !== null && ctx.tables.node.some((n) => n.id === oldMainStash)) {
    hardDeleteSubtrees(ctx.tables, [oldMainStash]);
  }
  const rest = ctx.tables.node_branch.filter((b) => b.node_id === nid);
  if (rest.length === 1 && pyCasefold(rest[0].name) === MAIN_BRANCH && rest[0].is_active === 1) {
    ctx.tables.node_branch = ctx.tables.node_branch.filter((b) => b.id !== rest[0].id);
  }
  ctx.index.rebuild(ctx.tables.node);
  return safetySnapId;
}

export function forkBranchToSibling(
  ctx: ops.OpContext,
  branchId: number,
  name?: string | null,
): number {
  const br = ctx.tables.node_branch.find((b) => b.id === branchId);
  if (!br) throw new Error('branch not found');
  const nid = br.node_id;
  if (!ctx.index.isLive(nid)) throw new Error('node is not in the tree');
  const owner = ctx.tables.node.find((n) => n.id === nid)!;
  const [rawPayload] = br.is_active
    ? serializeSubtree(ctx.tables, nid)
    : serializeSubtree(ctx.tables, br.stash_node_id!, br.id);
  const safeBr = br.name.replace(/\r\n|\r|\n/g, ' ');
  let forkName = `${rawPayload.name} (${safeBr})`;
  if (name && pyStrip(name)) {
    const clean = pyStrip(name);
    if (clean.includes('\n') || clean.includes('\r')) {
      throw new Error('name must be a single line');
    }
    forkName = clean;
  }
  const payload: SerializedNode = {
    ...rawPayload,
    name: forkName,
  };
  const tid = resolveTypeId(ctx.tables, payload);
  const newId = ops.createNode(ctx, payload.name, owner.parent_id, owner.position + 1, tid);
  applySubtreePayload(ctx, newId, payload, { branchId: null, reuseIds: false });
  return newId;
}

// =============================================================================
// Node snapshots
// =============================================================================

export function createNodeSnapshot(ctx: ops.OpContext, nodeId: number, label = ''): number {
  if (!ctx.index.isLive(nodeId)) throw new Error('node is not in the tree');
  const now = monotonicUtcNow();
  const clean = pyStrip(label) || `Snapshot ${now.slice(0, 16).replace('T', ' ')}`;
  const bname = activeBranchName(ctx.tables, nodeId) ?? MAIN_BRANCH;
  const [payload, cnt] = serializeSubtree(ctx.tables, nodeId);
  const sid = ctx.allocId();
  ctx.tables.node_snapshot.push({
    id: sid,
    node_id: nodeId,
    label: clean,
    branch_name: bname,
    node_count: cnt,
    created_at: now,
    payload: JSON.stringify(payload),
  });
  return sid;
}

export function listNodeSnapshots(tables: DbTables, nodeId: number): SnapshotInfo[] {
  return tables.node_snapshot
    .filter((s) => s.node_id === nodeId)
    .sort((a, b) => (a.created_at < b.created_at ? 1 : a.created_at > b.created_at ? -1 : b.id - a.id))
    .map((s) => ({
      id: s.id,
      node_id: s.node_id,
      label: s.label,
      branch_name: s.branch_name,
      node_count: s.node_count,
      created_at: s.created_at,
    }));
}

export function deleteNodeSnapshot(ctx: ops.OpContext, snapshotId: number): void {
  const srow = ctx.tables.node_snapshot.find((s) => s.id === snapshotId);
  if (!srow) throw new Error('snapshot not found');
  for (const br of ctx.tables.node_branch) {
    if (br.base_snapshot_id === snapshotId) br.base_snapshot_id = null;
  }
  ctx.tables.node_snapshot = ctx.tables.node_snapshot.filter((s) => s.id !== snapshotId);
}

export function restoreNodeSnapshot(
  ctx: ops.OpContext,
  snapshotId: number,
  opts?: { mode?: 'inplace' | 'branch' | 'copy'; branchName?: string | null; copyName?: string | null },
): number {
  const srow = ctx.tables.node_snapshot.find((s) => s.id === snapshotId);
  if (!srow) throw new Error('snapshot not found');
  const nid = srow.node_id;
  const mode = opts?.mode ?? 'inplace';

  if (mode === 'branch') {
    let bname: string;
    if (opts?.branchName && pyStrip(opts.branchName)) {
      bname = pyStrip(opts.branchName);
    } else {
      const existing = new Set(listBranches(ctx.tables, nid).map((b) => pyCasefold(b.name)));
      const base = `from-${srow.id}`;
      bname = base;
      let nTry = 2;
      while (existing.has(pyCasefold(bname))) {
        bname = `${base}-${nTry}`;
        nTry += 1;
      }
    }
    return createBranch(ctx, nid, bname, { fromSnapshotId: snapshotId, switchBranch: true });
  }

  const rawPayload = JSON.parse(srow.payload) as SerializedNode;
  if (mode === 'copy') {
    if (!ctx.index.isLive(nid)) throw new Error('node is not in the tree');
    const owner = ctx.tables.node.find((n) => n.id === nid)!;
    const safeLbl = srow.label.replace(/\r\n|\r|\n/g, ' ');
    let copyNameVal = `${rawPayload.name} (${safeLbl})`;
    if (opts?.copyName && pyStrip(opts.copyName)) {
      const clean = pyStrip(opts.copyName);
      if (clean.includes('\n') || clean.includes('\r')) {
        throw new Error('name must be a single line');
      }
      copyNameVal = clean;
    }
    const payload: SerializedNode = {
      ...rawPayload,
      name: copyNameVal,
    };
    const tid = resolveTypeId(ctx.tables, payload);
    const newId = ops.createNode(ctx, payload.name, owner.parent_id, owner.position + 1, tid);
    applySubtreePayload(ctx, newId, payload, { branchId: null, reuseIds: false });
    return newId;
  }

  if (mode === 'inplace') {
    if (!ctx.index.isLive(nid)) throw new Error('node is not in the tree');
    applySubtreePayload(ctx, nid, rawPayload, { reuseIds: true });
    return nid;
  }

  throw new Error(`unknown restore mode '${mode}'`);
}

// =============================================================================
// Whole-DB snapshots
// =============================================================================

const DB_TABLES = [
  'type',
  'type_default_tag',
  'node',
  'node_tag',
  'field_def',
  'field_value',
  'bookmark',
  'saved_search',
  'voice_readout',
  'planner_profile',
  'planner_context',
  'planner_state',
  'node_snapshot',
  'node_branch',
] as const;

type DumpableTableKey = (typeof DB_TABLES)[number];

interface DbPayload {
  v: number;
  tables: Record<DumpableTableKey, unknown[]>;
}

function dumpDbPayload(tables: DbTables): [DbPayload, number] {
  const dump: Record<string, unknown[]> = {};
  for (const t of DB_TABLES) {
    dump[t] = JSON.parse(JSON.stringify(tables[t] ?? []));
  }
  const liveCount = tables.node.filter((n) => n.deleted_at === null && n.branch_id === null).length;
  return [{ v: 1, tables: dump as Record<DumpableTableKey, unknown[]> }, liveCount];
}

export function createDbSnapshot(ctx: ops.OpContext, label = ''): number {
  const now = monotonicUtcNow();
  const clean = pyStrip(label) || `DB Snapshot ${now.slice(0, 16).replace('T', ' ')}`;
  const [payload, liveCount] = dumpDbPayload(ctx.tables);
  const blob = compressJson(payload);
  const sid = ctx.allocId();
  const row: DbSnapshotRow = {
    id: sid,
    label: clean,
    node_count: liveCount,
    created_at: now,
    payload_gz: blob,
  };
  ctx.tables.db_snapshot.push(row);
  return sid;
}

export function listDbSnapshots(tables: DbTables): DbSnapshotInfo[] {
  return tables.db_snapshot
    .slice()
    .sort((a, b) => (a.created_at < b.created_at ? 1 : a.created_at > b.created_at ? -1 : b.id - a.id))
    .map((r) => ({
      id: r.id,
      label: r.label,
      node_count: r.node_count,
      created_at: r.created_at,
      size_bytes: r.payload_gz.length,
    }));
}

export function deleteDbSnapshot(ctx: ops.OpContext, snapshotId: number): void {
  const idx = ctx.tables.db_snapshot.findIndex((s) => s.id === snapshotId);
  if (idx < 0) throw new Error('DB snapshot not found');
  ctx.tables.db_snapshot.splice(idx, 1);
}

export function restoreDbSnapshot(
  ctx: ops.OpContext,
  snapshotId: number,
  autoSnapshot = true,
): number | null {
  const row = ctx.tables.db_snapshot.find((s) => s.id === snapshotId);
  if (!row) throw new Error('DB snapshot not found');
  const snapLabel = row.label;
  const data = decompressJson(row.payload_gz) as DbPayload;
  let safetyId: number | null = null;
  if (autoSnapshot) {
    safetyId = createDbSnapshot(ctx, `Before restore: ${snapLabel}`);
  }
  for (const t of DB_TABLES) {
    (ctx.tables as unknown as Record<string, unknown>)[t] = JSON.parse(
      JSON.stringify(data.tables[t] ?? []),
    );
  }
  for (const n of ctx.tables.node) n.favourite ??= 0;
  // snapshots taken before schema v7/v14 have no saved_search.pinned / view_mode (the server's column defaults)
  for (const s of ctx.tables.saved_search) {
    s.pinned ??= 0;
    s.view_mode ??= 'list';
  }
  // snapshots taken before schema v12/v13 have no voice_readout.skip_tags / pinned
  for (const v of ctx.tables.voice_readout ?? []) {
    v.skip_tags ??= 0;
    v.pinned ??= 0;
  }
  // snapshots taken before schema v17 have no planner_profile / planner_context.profile_id
  if (!ctx.tables.planner_profile || ctx.tables.planner_profile.length === 0) {
    ctx.tables.planner_profile = [{ id: 1, name: 'Default', position: 0 }];
  }
  for (const c of ctx.tables.planner_context ?? []) {
    c.profile_id ??= 1;
  }
  ctx.index.rebuild(ctx.tables.node);
  return safetyId;
}

// =============================================================================
// Structured Diff Engine
// =============================================================================

function flattenPayload(payload: SerializedNode): [string[], string, SerializedNode][] {
  const out: [string[], string, SerializedNode][] = [];
  const walk = (node: SerializedNode, parts: string[]) => {
    const p = parts.length > 0 ? `${parts.join('/')}/${node.name}` : node.name;
    out.push([parts, p, node]);
    const nextParts = [...parts, node.name];
    for (const ch of node.children ?? []) {
      walk(ch, nextParts);
    }
  };
  walk(payload, []);
  return out;
}

export function diffSheetValues(oldRaw: string | null, newRaw: string | null): SheetCellDiff[] {
  const s1 = oldRaw ? Sheet.loads(oldRaw) : Sheet.empty();
  const s2 = newRaw ? Sheet.loads(newRaw) : Sheet.empty();
  const e1 = s1.evaluate();
  const e2 = s2.evaluate();
  const coords = [...new Set([...Object.keys(s1.cells), ...Object.keys(s2.cells)])].sort();
  const diffs: SheetCellDiff[] = [];
  for (const c of coords) {
    const r1 = c in s1.cells ? s1.cells[c] : null;
    const r2 = c in s2.cells ? s2.cells[c] : null;
    if (r1 !== r2) {
      diffs.push({
        coord: c,
        old_raw: r1,
        new_raw: r2,
        old_display: c in e1 ? e1[c].display : null,
        new_display: c in e2 ? e2[c].display : null,
      });
    }
  }
  return diffs;
}

function formatValSummary(v: SerializedFieldValue | undefined): string | null {
  if (!v) return null;
  const kind = v.kind as FieldKind;
  const parsed = fromStorage(kind, v.value_text, v.currency_code ?? null);
  return formatFieldValue(kind, parsed);
}

/**
 * Simple LCS-based unified diff producing `@@ -a,b +c,d @@` hunks (matching `difflib.unified_diff` style).
 */
export function unifiedDiffLines(oldText: string, newText: string, context = 2): string[] {
  if (oldText === newText) return [];
  const a = oldText === '' ? [] : oldText.replace(/\r\n/g, '\n').split('\n');
  const b = newText === '' ? [] : newText.replace(/\r\n/g, '\n').split('\n');
  const m = a.length;
  const n = b.length;

  // Compute edit ops via DP (with cap fallback for giant notes)
  type Op = { kind: 'eq' | 'del' | 'ins'; line: string; ai: number; bi: number };
  const opsList: Op[] = [];
  if (m * n > 200_000) {
    a.forEach((line, ai) => opsList.push({ kind: 'del', line, ai, bi: 0 }));
    b.forEach((line, bi) => opsList.push({ kind: 'ins', line, ai: m, bi }));
  } else {
    const dp: number[][] = Array.from({ length: m + 1 }, () => new Array<number>(n + 1).fill(0));
    for (let i = m - 1; i >= 0; i--) {
      for (let j = n - 1; j >= 0; j--) {
        dp[i][j] = a[i] === b[j] ? dp[i + 1][j + 1] + 1 : Math.max(dp[i + 1][j], dp[i][j + 1]);
      }
    }
    let i = 0;
    let j = 0;
    while (i < m && j < n) {
      if (a[i] === b[j]) {
        opsList.push({ kind: 'eq', line: a[i], ai: i, bi: j });
        i++;
        j++;
      } else if (dp[i + 1][j] >= dp[i][j + 1]) {
        opsList.push({ kind: 'del', line: a[i], ai: i, bi: j });
        i++;
      } else {
        opsList.push({ kind: 'ins', line: b[j], ai: i, bi: j });
        j++;
      }
    }
    while (i < m) {
      opsList.push({ kind: 'del', line: a[i], ai: i, bi: j });
      i++;
    }
    while (j < n) {
      opsList.push({ kind: 'ins', line: b[j], ai: i, bi: j });
      j++;
    }
  }

  // Group changed indices into hunks with `context` surrounding lines
  const changedIndices: number[] = [];
  opsList.forEach((op, idx) => {
    if (op.kind !== 'eq') changedIndices.push(idx);
  });
  if (changedIndices.length === 0) return [];

  const hunks: [number, number][] = [];
  let hStart = Math.max(0, changedIndices[0] - context);
  let hEnd = Math.min(opsList.length - 1, changedIndices[0] + context);
  for (let k = 1; k < changedIndices.length; k++) {
    const nextStart = Math.max(0, changedIndices[k] - context);
    const nextEnd = Math.min(opsList.length - 1, changedIndices[k] + context);
    if (nextStart <= hEnd + 1) {
      hEnd = nextEnd;
    } else {
      hunks.push([hStart, hEnd]);
      hStart = nextStart;
      hEnd = nextEnd;
    }
  }
  hunks.push([hStart, hEnd]);

  const fmtRange = (start: number, count: number): string => {
    if (count === 1) return `${start + 1}`;
    const beg = count === 0 ? start : start + 1;
    return `${beg},${count}`;
  };
  const out: string[] = [];
  for (const [s, e] of hunks) {
    const slice = opsList.slice(s, e + 1);
    const oldCount = slice.filter((o) => o.kind !== 'ins').length;
    const newCount = slice.filter((o) => o.kind !== 'del').length;
    out.push(`@@ -${fmtRange(slice[0].ai, oldCount)} +${fmtRange(slice[0].bi, newCount)} @@`);
    for (const o of slice) {
      out.push((o.kind === 'eq' ? ' ' : o.kind === 'del' ? '-' : '+') + o.line);
    }
  }
  return out;
}

function diffNodePair(
  path: string,
  left: SerializedNode,
  right: SerializedNode,
  movedFrom: string | null = null,
): NodeDiff | null {
  const oldName = left.name !== right.name ? left.name : null;
  const newName = left.name !== right.name ? right.name : null;
  const oldType = left.type_name !== right.type_name ? left.type_name : null;
  const newType = left.type_name !== right.type_name ? right.type_name : null;

  const notesDiff = unifiedDiffLines(left.notes ?? '', right.notes ?? '', 2);

  const lt = new Set(left.manual_tags ?? []);
  const rt = new Set(right.manual_tags ?? []);
  const tagsAdded = [...rt].filter((t) => !lt.has(t)).sort();
  const tagsRemoved = [...lt].filter((t) => !rt.has(t)).sort();

  const lv = new Map((left.values ?? []).map((v) => [pyCasefold(v.name), v]));
  const rv = new Map((right.values ?? []).map((v) => [pyCasefold(v.name), v]));
  const allKeys = [...new Set([...lv.keys(), ...rv.keys()])].sort();
  const fieldDiffs: FieldDiff[] = [];

  for (const k of allKeys) {
    const a = lv.get(k);
    const b = rv.get(k);
    if (
      a &&
      b &&
      a.kind === b.kind &&
      a.value_text === b.value_text &&
      (a.currency_code ?? null) === (b.currency_code ?? null)
    ) {
      continue;
    }
    const fname = (b ?? a)!.name;
    const fkind = (b ?? a)!.kind;
    let cells: SheetCellDiff[] = [];
    if (fkind === 'spreadsheet') {
      cells = diffSheetValues(
        a && a.kind === fkind ? a.value_text : null,
        b && b.kind === fkind ? b.value_text : null,
      );
      if (cells.length === 0 && a && b && a.kind === b.kind) continue;
    }
    fieldDiffs.push({
      name: fname,
      kind: fkind,
      old_value: formatValSummary(a),
      new_value: formatValSummary(b),
      sheet_cells: cells,
    });
  }

  if (
    !oldName &&
    !oldType &&
    !movedFrom &&
    notesDiff.length === 0 &&
    tagsAdded.length === 0 &&
    tagsRemoved.length === 0 &&
    fieldDiffs.length === 0
  ) {
    return null;
  }

  return {
    path,
    status: 'modified',
    old_name: oldName,
    new_name: newName,
    old_type: oldType,
    new_type: newType,
    moved_from: movedFrom,
    notes_diff: notesDiff,
    tags_added: tagsAdded,
    tags_removed: tagsRemoved,
    field_diffs: fieldDiffs,
  };
}

function summarizeNodes(nodes: NodeDiff[]): string {
  if (nodes.length === 0) return 'No differences';
  const added = nodes.filter((n) => n.status === 'added').length;
  const removed = nodes.filter((n) => n.status === 'removed').length;
  const modified = nodes.filter((n) => n.status === 'modified').length;
  const parts: string[] = [];
  if (added) parts.push(`+${added} added`);
  if (removed) parts.push(`-${removed} removed`);
  if (modified) parts.push(`~${modified} modified`);
  return parts.join(', ');
}

export function diffSubtrees(
  left: SerializedNode,
  right: SerializedNode,
  leftLabel = 'before',
  rightLabel = 'after',
): SubtreeDiff {
  const leftFlat = flattenPayload(left);
  const rightFlat = flattenPayload(right);

  const diffs: NodeDiff[] = [];
  const rootDiff = diffNodePair(rightFlat[0][1], leftFlat[0][2], rightFlat[0][2]);
  if (rootDiff) diffs.push(rootDiff);

  const lItems: [string[], string, SerializedNode][] = leftFlat.slice(1).map(([par, , n]) => {
    const relPar = par.slice(1);
    return [relPar, relPar.length > 0 ? `${relPar.join('/')}/${n.name}` : n.name, n];
  });
  const rItems: [string[], string, SerializedNode][] = rightFlat.slice(1).map(([par, , n]) => {
    const relPar = par.slice(1);
    return [relPar, relPar.length > 0 ? `${relPar.join('/')}/${n.name}` : n.name, n];
  });

  const pathKey = (par: string[], name: string) => JSON.stringify([...par, name]);
  const parEq = (a: string[], b: string[]) => a.length === b.length && a.every((v, idx) => v === b[idx]);

  const lById = new Map<number, [number, string[], string, SerializedNode]>();
  const lByPath = new Map<string, [number, string[], string, SerializedNode][]>();
  lItems.forEach(([par, p, n], i) => {
    if (n.orig_id !== undefined && n.orig_id !== null) {
      lById.set(n.orig_id, [i, par, p, n]);
    }
    const key = pathKey(par, n.name);
    const arr = lByPath.get(key) ?? [];
    arr.push([i, par, p, n]);
    lByPath.set(key, arr);
  });

  const matchedL = new Set<number>();
  const matchedR = new Set<number>();
  const pairs: [number, string[], string, SerializedNode, string[], string, SerializedNode][] = [];

  // 1. Match by orig_id
  rItems.forEach(([rpar, rp, rn], ri) => {
    const oid = rn.orig_id;
    if (oid !== undefined && oid !== null && lById.has(oid)) {
      const [li, lpar, lp, ln] = lById.get(oid)!;
      if (!matchedL.has(li)) {
        matchedL.add(li);
        matchedR.add(ri);
        pairs.push([ri, lpar, lp, ln, rpar, rp, rn]);
      }
    }
  });

  // 2. Match remaining by exact relative parent tuple + name
  rItems.forEach(([rpar, rp, rn], ri) => {
    if (matchedR.has(ri)) return;
    for (const [li, lpar, lp, ln] of lByPath.get(pathKey(rpar, rn.name)) ?? []) {
      if (!matchedL.has(li)) {
        matchedL.add(li);
        matchedR.add(ri);
        pairs.push([ri, lpar, lp, ln, rpar, rp, rn]);
        break;
      }
    }
  });

  pairs.sort((a, b) => a[0] - b[0]);
  for (const [, lpar, lp, ln, rpar, rp, rn] of pairs) {
    const movedFrom = !parEq(lpar, rpar) ? lp : null;
    const nd = diffNodePair(rp, ln, rn, movedFrom);
    if (nd) diffs.push(nd);
  }

  rItems.forEach(([, rp, rn], ri) => {
    if (!matchedR.has(ri)) {
      diffs.push({
        path: rp,
        status: 'added',
        old_name: null,
        new_name: rn.name,
        old_type: null,
        new_type: null,
        moved_from: null,
        notes_diff: [],
        tags_added: [],
        tags_removed: [],
        field_diffs: [],
      });
    }
  });

  lItems.forEach(([, lp, ln], li) => {
    if (!matchedL.has(li)) {
      diffs.push({
        path: lp,
        status: 'removed',
        old_name: ln.name,
        new_name: null,
        old_type: null,
        new_type: null,
        moved_from: null,
        notes_diff: [],
        tags_added: [],
        tags_removed: [],
        field_diffs: [],
      });
    }
  });

  return {
    left_label: leftLabel,
    right_label: rightLabel,
    nodes: diffs,
    is_empty: diffs.length === 0,
    summary: summarizeNodes(diffs),
  };
}

function isNodeLive(tables: DbTables, nodeId: number): boolean {
  let cur: number | null = nodeId;
  const seen = new Set<number>();
  while (cur !== null) {
    if (seen.has(cur)) return false;
    seen.add(cur);
    const row = tables.node.find((n) => n.id === cur);
    if (!row || row.deleted_at !== null || row.branch_id !== null || row.position < 0) {
      return false;
    }
    cur = row.parent_id;
  }
  return true;
}

export function diffNodeSnapshot(tables: DbTables, snapshotId: number): SubtreeDiff {
  const srow = tables.node_snapshot.find((s) => s.id === snapshotId);
  if (!srow) throw new Error('snapshot not found');
  const nid = srow.node_id;
  if (!isNodeLive(tables, nid)) throw new Error('node is not in the tree');
  const snapPayload = JSON.parse(srow.payload) as SerializedNode;
  const [curPayload] = serializeSubtree(tables, nid);
  const curBr = activeBranchName(tables, nid) ?? MAIN_BRANCH;
  return diffSubtrees(
    snapPayload,
    curPayload,
    `snapshot '${srow.label}'`,
    `current (${curBr})`,
  );
}

export function diffBranches(
  tables: DbTables,
  nodeId: number,
  leftBranchId: number,
  rightBranchId: number,
): SubtreeDiff {
  const lb = tables.node_branch.find((b) => b.id === leftBranchId && b.node_id === nodeId);
  const rb = tables.node_branch.find((b) => b.id === rightBranchId && b.node_id === nodeId);
  if (!lb || !rb) throw new Error('branch not found on this node');

  const branchPayload = (br: NodeBranchRow): SerializedNode => {
    if (br.is_active) return serializeSubtree(tables, nodeId)[0];
    return serializeSubtree(tables, br.stash_node_id!, br.id)[0];
  };

  return diffSubtrees(
    branchPayload(lb),
    branchPayload(rb),
    `branch '${lb.name}'`,
    `branch '${rb.name}'`,
  );
}

function virtualRootFromDbTables(tables: Record<DumpableTableKey, unknown[]>): SerializedNode {
  const types = (tables.type ?? []) as DbTables['type'];
  const defs = (tables.field_def ?? []) as DbTables['field_def'];
  const nodes = (tables.node ?? []) as NodeRow[];
  const nodeTags = (tables.node_tag ?? []) as DbTables['node_tag'];
  const fieldValues = (tables.field_value ?? []) as DbTables['field_value'];

  const typesById = new Map(types.map((t) => [t.id, t.name]));
  const defsById = new Map(defs.map((d) => [d.id, d]));

  const liveNodes = nodes.filter(
    (n) => n.deleted_at === null && (n.branch_id === null || n.branch_id === undefined) && n.position >= 0,
  );
  const byParent = new Map<number | null, NodeRow[]>();
  for (const n of liveNodes) {
    const arr = byParent.get(n.parent_id) ?? [];
    arr.push(n);
    byParent.set(n.parent_id, arr);
  }
  for (const kids of byParent.values()) {
    kids.sort((a, b) => a.position - b.position || a.id - b.id);
  }

  const tagsByNode = new Map<number, string[]>();
  for (const r of nodeTags) {
    if (r.source === 'manual') {
      const arr = tagsByNode.get(r.node_id) ?? [];
      arr.push(r.tag);
      tagsByNode.set(r.node_id, arr);
    }
  }

  const valsByNode = new Map<number, SerializedFieldValue[]>();
  for (const v of fieldValues) {
    const fd = defsById.get(v.field_def_id);
    if (!fd) continue;
    const arr = valsByNode.get(v.node_id) ?? [];
    arr.push({
      name: fd.name,
      kind: fd.kind,
      is_adhoc: fd.owner_kind === 'node',
      value_text: v.value_text,
      value_num: v.value_num ?? null,
      currency_code: v.currency_code ?? null,
    });
    valsByNode.set(v.node_id, arr);
  }

  const pack = (n: NodeRow): SerializedNode => ({
    orig_id: n.id,
    name: n.name,
    notes: n.notes ?? '',
    type_id: n.type_id,
    type_name: typesById.get(n.type_id) ?? 'Node',
    manual_tags: (tagsByNode.get(n.id) ?? []).slice().sort(),
    adhoc_defs: [],
    values: valsByNode.get(n.id) ?? [],
    children: (byParent.get(n.id) ?? []).map(pack),
  });

  return {
    orig_id: -1,
    name: '(root)',
    notes: '',
    type_id: ROOT_TYPE_ID,
    type_name: 'Node',
    manual_tags: [],
    adhoc_defs: [],
    values: [],
    children: (byParent.get(null) ?? []).map(pack),
  };
}

export function diffDbSnapshot(tables: DbTables, snapshotId: number): DbDiff {
  const row = tables.db_snapshot.find((s) => s.id === snapshotId);
  if (!row) throw new Error('DB snapshot not found');
  const snapData = decompressJson(row.payload_gz) as DbPayload;
  const [curData] = dumpDbPayload(tables);

  const oldTypes = new Set(((snapData.tables.type ?? []) as DbTables['type']).map((t) => t.name));
  const newTypes = new Set(((curData.tables.type ?? []) as DbTables['type']).map((t) => t.name));
  const typesAdded = [...newTypes].filter((t) => !oldTypes.has(t)).sort();
  const typesRemoved = [...oldTypes].filter((t) => !newTypes.has(t)).sort();

  const sdiff = diffSubtrees(
    virtualRootFromDbTables(snapData.tables),
    virtualRootFromDbTables(curData.tables),
    `DB snapshot '${row.label}'`,
    'current DB',
  );

  const parts: string[] = [];
  if (typesAdded.length > 0) parts.push(`+${typesAdded.length} type(s)`);
  if (typesRemoved.length > 0) parts.push(`-${typesRemoved.length} type(s)`);
  if (!sdiff.is_empty) parts.push(sdiff.summary);

  return {
    snapshot_label: row.label,
    current_label: 'current DB',
    types_added: typesAdded,
    types_removed: typesRemoved,
    subtree_diff: sdiff,
    is_empty: typesAdded.length === 0 && typesRemoved.length === 0 && sdiff.is_empty,
    summary: parts.length > 0 ? parts.join(', ') : 'No differences',
  };
}
