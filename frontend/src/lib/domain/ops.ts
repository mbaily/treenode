/**
 * Complete local domain queries & optimistic mutation engine.
 * Mirrors `src/treenode/core/ops.py` so online, offline-synced, and local-only
 * IndexedDB databases execute identical validation, reconciliation, tag parsing,
 * and sibling ordering locally.
 */

import { NodeIndex } from '../index';
import { monotonicUtcNow } from '../lww';
import {
  ROOT_TYPE_ID,
  type DbTables,
  type FieldDefRow,
  type FieldKind,
  type FieldValueRow,
  type NodeRow,
  type TypeRow,
} from '../types';
import {
  CANCELLED,
  checkFieldOptions,
  convertFieldValue,
  DEFAULT_CURRENCY,
  fieldDefFromRow,
  fromStorage,
  nextCheckboxState,
  OPTION_KEYS,
  parseFieldValue,
  TAG_PARSED_KINDS,
  toStorage,
  validateFieldValue,
  YES_NO_KINDS,
  type ParsedFieldDef,
} from './fields';
import { expandDateTemplates, parseQuery, resolveNodeRef, runQuery, stripQueryPrefix } from './query';
import { MAX_FILL, nextInSeries } from './series';
import { expandTabs, PY_WS, pyCasefold, pyCmp, pyLstrip, pyRstrip, pySplit, pyStrip } from './pystr';
import { Sheet } from './sheet';
import { normalizeTag, parseTags, rewriteTags } from './tags';
import {
  childTypes,
  defaultTags,
  effectiveChildType,
  effectiveTypeFields,
  getType,
  ownDefaultTags,
  ownFieldDefs,
  typeChain,
  typeSubtree,
} from './typesys';

export interface OpContext {
  tables: DbTables;
  index: NodeIndex;
  allocId: () => number;
  defaultCurrency: string;
}

// =============================================================================
// Read Helpers
// =============================================================================

export function defaultChildType(tables: DbTables, parentId: number | null): number {
  if (parentId === null) return ROOT_TYPE_ID;
  const row = tables.node.find((n) => n.id === parentId);
  if (!row) return ROOT_TYPE_ID;
  return effectiveChildType(tables, row.type_id) ?? ROOT_TYPE_ID;
}

export function nodeFields(
  tables: DbTables,
  nodeId: number,
  typeCache?: Map<number, ParsedFieldDef[]>,
): ParsedFieldDef[] {
  const node = tables.node.find((n) => n.id === nodeId);
  if (!node) throw new Error(`node ${nodeId} not found`);
  let typeDefs = typeCache?.get(node.type_id);
  if (!typeDefs) {
    typeDefs = effectiveTypeFields(tables, node.type_id);
    typeCache?.set(node.type_id, typeDefs);
  }
  return [...typeDefs, ...ownFieldDefs(tables, 'node', nodeId)];
}

export function nodeValues(tables: DbTables, nodeId: number): Map<number, unknown> {
  const out = new Map<number, unknown>();
  const defById = new Map(tables.field_def.map((d) => [d.id, d]));
  for (const fv of tables.field_value) {
    if (fv.node_id !== nodeId) continue;
    const fd = defById.get(fv.field_def_id);
    if (!fd) continue;
    try {
      out.set(fv.field_def_id, fromStorage(fd.kind, fv.value_text, fv.currency_code));
    } catch {
      out.set(fv.field_def_id, fv.value_text);
    }
  }
  return out;
}

export function missingRequired(
  tables: DbTables,
  nodeId: number,
  typeCache?: Map<number, ParsedFieldDef[]>,
): ParsedFieldDef[] {
  const have = new Set(
    tables.field_value.filter((fv) => fv.node_id === nodeId).map((fv) => fv.field_def_id),
  );
  return nodeFields(tables, nodeId, typeCache).filter((d) => d.required && !have.has(d.id));
}

export function effectiveTags(tables: DbTables, nodeId: number): Map<string, Set<string>> {
  const out = new Map<string, Set<string>>();
  for (const r of tables.node_tag) {
    if (r.node_id !== nodeId) continue;
    let s = out.get(r.tag);
    if (!s) {
      s = new Set();
      out.set(r.tag, s);
    }
    s.add(r.source);
  }
  const node = tables.node.find((n) => n.id === nodeId);
  if (!node) throw new Error(`node ${nodeId} not found`);
  for (const t of defaultTags(tables, node.type_id)) {
    let s = out.get(t);
    if (!s) {
      s = new Set();
      out.set(t, s);
    }
    s.add('type');
  }
  return out;
}

export function checkboxStates(
  tables: DbTables,
  nodeId: number,
  typeCache?: Map<number, ParsedFieldDef[]>,
): [ParsedFieldDef, boolean | 'cancelled'][] {
  const node = tables.node.find((n) => n.id === nodeId);
  if (!node) return [];
  let tdefs = typeCache?.get(node.type_id);
  if (!tdefs) {
    tdefs = effectiveTypeFields(tables, node.type_id).filter((d) => d.kind === 'checkbox');
    typeCache?.set(node.type_id, tdefs);
  }
  const adhoc = ownFieldDefs(tables, 'node', nodeId).filter((d) => d.kind === 'checkbox');
  const defs = [...tdefs, ...adhoc];
  if (defs.length === 0) return [];
  const rawMap = new Map<number, string>();
  for (const fv of tables.field_value) {
    if (fv.node_id === nodeId) rawMap.set(fv.field_def_id, fv.value_text);
  }
  return defs.map((d) => {
    const v = rawMap.get(d.id);
    if (v === 'true') return [d, true];
    if (v === CANCELLED) return [d, CANCELLED];
    return [d, false];
  });
}

export function spreadsheetFields(
  tables: DbTables,
  nodeId: number,
  typeCache?: Map<number, ParsedFieldDef[]>,
): ParsedFieldDef[] {
  const node = tables.node.find((n) => n.id === nodeId);
  if (!node) return [];
  let tdefs = typeCache?.get(node.type_id);
  if (!tdefs) {
    tdefs = effectiveTypeFields(tables, node.type_id).filter((d) => d.kind === 'spreadsheet');
    typeCache?.set(node.type_id, tdefs);
  }
  const adhoc = ownFieldDefs(tables, 'node', nodeId).filter((d) => d.kind === 'spreadsheet');
  return [...tdefs, ...adhoc];
}

export function adhocFieldNames(tables: DbTables, ids: number[]): [string, number][] {
  if (ids.length === 0) return [];
  const idSet = new Set(ids);
  const counts = new Map<string, { name: string; owners: Set<number> }>();
  const defs = tables.field_def
    .filter((d) => d.owner_kind === 'node' && idSet.has(d.owner_id))
    .sort((a, b) => a.position - b.position || a.id - b.id);
  for (const d of defs) {
    const key = pyCasefold(d.name);
    let e = counts.get(key);
    if (!e) {
      e = { name: d.name, owners: new Set() };
      counts.set(key, e);
    }
    e.owners.add(d.owner_id);
  }
  return [...counts.values()]
    .map((v): [string, number] => [v.name, v.owners.size])
    .sort((a, b) => b[1] - a[1] || pyCmp(pyCasefold(a[0]), pyCasefold(b[0])));
}

export function trashItems(tables: DbTables): NodeRow[] {
  return tables.node
    .filter((n) => n.deleted_at !== null && n.branch_id === null)
    .sort(
      (a, b) =>
        (b.deleted_batch ?? 0) - (a.deleted_batch ?? 0) ||
        (a.orig_position ?? 0) - (b.orig_position ?? 0),
    );
}

// =============================================================================
// Internal Mutation Helpers
// =============================================================================

function checkName(name: string): string {
  if (!pyStrip(name)) throw new Error('name cannot be empty');
  if (name.includes('\n')) throw new Error('name must be a single line');
  return name;
}

function getNode(tables: DbTables, nodeId: number): NodeRow {
  const n = tables.node.find((r) => r.id === nodeId);
  if (!n) throw new Error(`node ${nodeId} not found`);
  return n;
}

function requireLive(index: NodeIndex, nodeId: number): void {
  if (!index.isLive(nodeId)) throw new Error(`node ${nodeId} is not in the tree`);
}

function liveSiblings(tables: DbTables, parentId: number | null): NodeRow[] {
  return tables.node
    .filter(
      (n) =>
        n.parent_id === parentId &&
        n.deleted_at === null &&
        n.branch_id === null &&
        n.position >= 0,
    )
    .sort((a, b) => a.position - b.position || a.id - b.id);
}

function detachNode(tables: DbTables, nodeId: number): [number | null, number] {
  const row = getNode(tables, nodeId);
  const parent = row.parent_id;
  const pos = row.position;
  row.position = -1;
  liveSiblings(tables, parent).forEach((s, i) => {
    s.position = i;
  });
  return [parent, pos];
}

function attachNode(
  tables: DbTables,
  nodeId: number,
  parentId: number | null,
  index: number | null,
): number {
  const row = getNode(tables, nodeId);
  const sibs = liveSiblings(tables, parentId).filter((s) => s.id !== nodeId);
  const at =
    index === null || index > sibs.length ? sibs.length : Math.max(0, index);
  for (let i = sibs.length - 1; i >= at; i--) {
    sibs[i].position = i + 1;
  }
  row.parent_id = parentId;
  row.position = at;
  return at;
}

function typeSiblings(tables: DbTables, parentId: number | null): TypeRow[] {
  return tables.type
    .filter((t) => t.parent_id === parentId && t.position >= 0)
    .sort((a, b) => a.position - b.position || a.id - b.id);
}

function detachType(tables: DbTables, typeId: number): [number | null, number] {
  const row = getType(tables, typeId);
  const parent = row.parent_id;
  const pos = row.position;
  row.position = -1;
  typeSiblings(tables, parent).forEach((s, i) => {
    s.position = i;
  });
  return [parent, pos];
}

function attachType(
  tables: DbTables,
  typeId: number,
  parentId: number | null,
  index: number | null,
): number {
  const row = getType(tables, typeId);
  const sibs = typeSiblings(tables, parentId).filter((s) => s.id !== typeId);
  const at = index === null || index > sibs.length ? sibs.length : Math.max(0, index);
  for (let i = sibs.length - 1; i >= at; i--) {
    sibs[i].position = i + 1;
  }
  row.parent_id = parentId;
  row.position = at;
  return at;
}

export function recomputeParsedTags(tables: DbTables, nodeId: number): void {
  const node = getNode(tables, nodeId);
  const texts = [node.name, node.notes];
  const defById = new Map(tables.field_def.map((d) => [d.id, d]));
  for (const fv of tables.field_value) {
    if (fv.node_id !== nodeId) continue;
    const fd = defById.get(fv.field_def_id);
    if (fd && TAG_PARSED_KINDS.has(fd.kind)) texts.push(fv.value_text);
  }
  const want = new Set<string>();
  for (const t of texts) {
    for (const tag of parseTags(t)) want.add(tag);
  }
  tables.node_tag = tables.node_tag.filter(
    (r) => !(r.node_id === nodeId && r.source === 'parsed' && !want.has(r.tag)),
  );
  const have = new Set(
    tables.node_tag
      .filter((r) => r.node_id === nodeId && r.source === 'parsed')
      .map((r) => r.tag),
  );
  for (const t of [...want].sort()) {
    if (!have.has(t)) {
      tables.node_tag.push({ node_id: nodeId, tag: t, source: 'parsed' });
    }
  }
}

function writeFieldValueRow(
  tables: DbTables,
  nodeId: number,
  d: ParsedFieldDef,
  value: unknown,
): boolean {
  const [value_text, value_num, currency_code] = toStorage(d.kind, value);
  const existing = tables.field_value.find(
    (v) => v.node_id === nodeId && v.field_def_id === d.id,
  );
  if (!existing) {
    tables.field_value.push({
      node_id: nodeId,
      field_def_id: d.id,
      value_text,
      value_num,
      currency_code,
    });
    return true;
  }
  if (
    existing.value_text === value_text &&
    existing.value_num === value_num &&
    existing.currency_code === currency_code
  ) {
    return false;
  }
  existing.value_text = value_text;
  existing.value_num = value_num;
  existing.currency_code = currency_code;
  return true;
}

function defOptionsToRowCols(opts: Record<string, unknown>): Partial<FieldDefRow> {
  const out: Partial<FieldDefRow> = {};
  for (const k of OPTION_KEYS) {
    if (!(k in opts)) continue;
    const v = opts[k];
    if (k === 'required' || k === 'allow_cancelled') {
      out[k] = v ? 1 : 0;
    } else if (k === 'enum_values') {
      out.enum_values = Array.isArray(v) ? JSON.stringify(v) : null;
    } else {
      (out as Record<string, unknown>)[k] = v ?? null;
    }
  }
  return out;
}

function uniqueAdhocName(base: string, taken: Set<string>): string {
  let cand = `${base} (old)`;
  let n = 2;
  while (taken.has(pyCasefold(cand))) {
    cand = `${base} (old ${n})`;
    n++;
  }
  return cand;
}

function tryConvert(
  val: unknown,
  srcKind: FieldKind,
  dst: ParsedFieldDef,
  cur: string,
): unknown | null {
  try {
    const conv = convertFieldValue(val, srcKind, dst.kind, cur);
    validateFieldValue(dst, conv);
    return conv;
  } catch {
    return null;
  }
}

export function reconcileFields(
  ctx: OpContext,
  nodeId: number,
  defaultsFor: Set<number> | null = null,
): void {
  const { tables, defaultCurrency } = ctx;
  const node = getNode(tables, nodeId);
  const typeDefs = effectiveTypeFields(tables, node.type_id);
  const byName = new Map(typeDefs.map((d) => [pyCasefold(d.name), d]));
  const effIds = new Set(typeDefs.map((d) => d.id));
  const values = new Map<number, FieldValueRow>(
    tables.field_value
      .filter((v) => v.node_id === nodeId)
      .sort((a, b) => a.field_def_id - b.field_def_id)
      .map((v) => [v.field_def_id, v]),
  );

  const taken = () =>
    new Set([
      ...byName.keys(),
      ...ownFieldDefs(tables, 'node', nodeId).map((d) => pyCasefold(d.name)),
    ]);

  const moveValue = (row: FieldValueRow, srcId: number, dst: ParsedFieldDef, val: unknown) => {
    tables.field_value = tables.field_value.filter(
      (v) => !(v.node_id === nodeId && v.field_def_id === srcId),
    );
    const [value_text, value_num, currency_code] = toStorage(dst.kind, val);
    const nr: FieldValueRow = {
      node_id: nodeId,
      field_def_id: dst.id,
      value_text,
      value_num,
      currency_code,
    };
    tables.field_value.push(nr);
    values.delete(srcId);
    values.set(dst.id, nr);
  };

  const newAdhoc = (src: ParsedFieldDef, name: string): ParsedFieldDef => {
    const pos = ownFieldDefs(tables, 'node', nodeId).length;
    const row: FieldDefRow = {
      id: ctx.allocId(),
      owner_kind: 'node',
      owner_id: nodeId,
      name,
      kind: src.kind,
      position: pos,
      required: src.required ? 1 : 0,
      default_value: src.default_value,
      min_value: src.min_value,
      max_value: src.max_value,
      regex: src.regex,
      enum_values: src.enum_values ? JSON.stringify(src.enum_values) : null,
      rollup: src.rollup,
      overrides_def_id: null,
      allow_cancelled: src.allow_cancelled ? 1 : 0,
    };
    tables.field_def.push(row);
    return fieldDefFromRow(row);
  };

  // 1. Orphaned type-field values
  for (const [defId, row] of [...values.entries()]) {
    const srcRow = tables.field_def.find((d) => d.id === defId);
    if (!srcRow) continue;
    const src = fieldDefFromRow(srcRow);
    if (src.owner_kind !== 'type' || effIds.has(defId)) continue;
    const val = fromStorage(src.kind, row.value_text, row.currency_code);
    const dst = byName.get(pyCasefold(src.name));
    if (dst && !values.has(dst.id)) {
      const conv = tryConvert(val, src.kind, dst, defaultCurrency);
      if (conv !== null) {
        moveValue(row, src.id, dst, conv);
        continue;
      }
    }
    if (src.kind === 'checkbox' && val === false) {
      tables.field_value = tables.field_value.filter(
        (v) => !(v.node_id === nodeId && v.field_def_id === src.id),
      );
      values.delete(src.id);
      continue;
    }
    const t = taken();
    const nm = t.has(pyCasefold(src.name)) ? uniqueAdhocName(src.name, t) : src.name;
    moveValue(row, src.id, newAdhoc(src, nm), val);
  }

  // 2. Ad-hoc fields colliding with type fields
  for (const a of ownFieldDefs(tables, 'node', nodeId)) {
    const dst = byName.get(pyCasefold(a.name));
    if (!dst) continue;
    const row = values.get(a.id);
    if (!row) {
      tables.field_def = tables.field_def.filter((d) => d.id !== a.id);
      continue;
    }
    const val = fromStorage(a.kind, row.value_text, row.currency_code);
    if (!values.has(dst.id)) {
      const conv = tryConvert(val, a.kind, dst, defaultCurrency);
      if (conv !== null) {
        moveValue(row, a.id, dst, conv);
        tables.field_def = tables.field_def.filter((d) => d.id !== a.id);
        continue;
      }
    }
    const fdRow = tables.field_def.find((d) => d.id === a.id);
    if (fdRow) fdRow.name = uniqueAdhocName(a.name, taken());
  }

  // 3. Defaults
  for (const d of typeDefs) {
    if (
      !values.has(d.id) &&
      d.default_value !== null &&
      (defaultsFor === null || defaultsFor.has(d.id))
    ) {
      const parsed = parseFieldValue(d.kind, d.default_value, defaultCurrency);
      writeFieldValueRow(tables, nodeId, d, parsed);
      values.set(d.id, tables.field_value[tables.field_value.length - 1]);
    }
  }
}

function reconcileTypeSubtree(
  ctx: OpContext,
  typeId: number,
  defaultsFor: Set<number> | null = new Set(),
): void {
  const sub = new Set(typeSubtree(ctx.tables, typeId));
  const ids = ctx.tables.node
    .filter((n) => sub.has(n.type_id))
    .map((n) => n.id)
    .sort((a, b) => a - b);
  for (const nid of ids) {
    reconcileFields(ctx, nid, defaultsFor);
    recomputeParsedTags(ctx.tables, nid);
  }
}

function prepareDefOptions(
  kind: FieldKind,
  opts: Record<string, unknown>,
  defaultCurrency: string,
): Record<string, unknown> {
  checkFieldOptions(kind, opts);
  const out = { ...opts };
  if (kind === 'datetime') {
    for (const key of ['min_value', 'max_value']) {
      if (out[key] != null) out[key] = toStorage(kind, String(out[key]))[0];
    }
  }
  if (out.default_value != null) {
    const probe: ParsedFieldDef = {
      id: 0,
      owner_kind: 'node',
      owner_id: 0,
      name: 'default',
      kind,
      position: 0,
      required: false,
      default_value: null,
      min_value: (out.min_value as string | null) ?? null,
      max_value: (out.max_value as string | null) ?? null,
      regex: (out.regex as string | null) ?? null,
      enum_values: (out.enum_values as string[] | null) ?? null,
      rollup: null,
      overrides_def_id: null,
      allow_cancelled: Boolean(out.allow_cancelled),
      is_adhoc: true,
    };
    const val = parseFieldValue(kind, String(out.default_value), defaultCurrency);
    validateFieldValue(probe, val);
    out.default_value = toStorage(kind, val)[0];
    if (kind === 'currency') {
      const m = val as { amount: string; code: string };
      out.default_value = `${m.amount} ${m.code}`;
    }
  }
  return out;
}

// =============================================================================
// Public Mutations (all rebuild index cleanly)
// =============================================================================

export function createNode(
  ctx: OpContext,
  name: string,
  parentId: number | null = null,
  position: number | null = null,
  typeId: number | null = null,
  notes = '',
): number {
  checkName(name);
  if (parentId !== null) requireLive(ctx.index, parentId);
  const tid = typeId ?? defaultChildType(ctx.tables, parentId);
  getType(ctx.tables, tid);
  const now = monotonicUtcNow();
  const nid = ctx.allocId();
  ctx.tables.node.push({
    id: nid,
    parent_id: parentId,
    position: -1,
    type_id: tid,
    name,
    notes,
    favourite: 0,
    expanded: 0,
    created_at: now,
    modified_at: now,
    deleted_at: null,
    deleted_batch: null,
    orig_parent_id: null,
    orig_position: null,
    branch_id: null,
  });
  attachNode(ctx.tables, nid, parentId, position);
  reconcileFields(ctx, nid, null);
  recomputeParsedTags(ctx.tables, nid);
  ctx.index.rebuild(ctx.tables.node);
  return nid;
}

/**
 * Fill series: add one sibling just below the last of ids (tree order) whose
 * name continues the pattern in their names. Copies the last node's type and
 * manual tags. Mirrors `ops.fill_series` in Python.
 */
export function fillSeries(
  ctx: OpContext,
  ids: number[],
): { id: number; name: string; parentId: number | null; position: number; typeId: number; tags: string[] } {
  if (ids.length === 0) throw new Error('nothing selected');
  for (const i of ids) requireLive(ctx.index, i);
  const names = ids.map((i) => getNode(ctx.tables, i).name);
  const name = nextInSeries(names);
  if (name === null) throw new Error(`no series pattern in '${names[names.length - 1]}'`);
  const last = getNode(ctx.tables, ids[ids.length - 1]);
  const parentId = last.parent_id;
  const position = last.position + 1;
  const typeId = last.type_id;
  const tags = ctx.tables.node_tag
    .filter((r) => r.node_id === last.id && r.source === 'manual')
    .map((r) => r.tag);
  const id = createNode(ctx, name, parentId, position, typeId);
  for (const t of tags) ctx.tables.node_tag.push({ node_id: id, tag: t, source: 'manual' });
  return { id, name, parentId, position, typeId, tags };
}

function completedStatus(
  tables: DbTables,
  nodeId: number,
  typeCache: Map<number, ParsedFieldDef[]>,
): boolean | null {
  const row = tables.node.find((n) => n.id === nodeId);
  if (!row) return null;
  let tdefs = typeCache.get(row.type_id);
  if (tdefs === undefined) {
    tdefs = effectiveTypeFields(tables, row.type_id).filter(
      (d) => YES_NO_KINDS.has(d.kind) && pyCasefold(d.name) === 'completed',
    );
    typeCache.set(row.type_id, tdefs);
  }
  const adhoc = tables.field_def
    .filter(
      (d) =>
        d.owner_kind === 'node' &&
        d.owner_id === nodeId &&
        (d.kind === 'checkbox' || d.kind === 'boolean') &&
        pyCasefold(d.name) === 'completed',
    )
    .sort((a, b) => a.position - b.position || a.id - b.id)
    .map(fieldDefFromRow);
  const defs = [...tdefs, ...adhoc];
  if (defs.length === 0) return null;
  const defIds = new Set(defs.map((d) => d.id));
  for (const fv of tables.field_value) {
    if (fv.node_id === nodeId && defIds.has(fv.field_def_id)) {
      if (fv.value_text === 'true' || fv.value_text === CANCELLED) return true;
    }
  }
  return false;
}

export type CarryMode = 'copy' | 'move';

/**
 * Plan which descendants of `sourceId` carry over as uncompleted (copy mode).
 * Mirrors `ops.plan_carry_uncompleted` in Python.
 */
export function planCarryUncompleted(
  tables: DbTables,
  index: NodeIndex,
  sourceId: number,
): { roots: number[]; kids: Map<number, number[]> } {
  if (!index.isLive(sourceId)) return { roots: [], kids: new Map() };
  const typeCache = new Map<number, ParsedFieldDef[]>();
  const candKids = new Map<number, number[]>();
  const isUncompleted = new Map<number, boolean>();
  const order: number[] = [];
  const topCands: number[] = [];
  const stack: [number, number | null][] = [...index.children(sourceId)]
    .reverse()
    .map((c) => [c, null]);
  while (stack.length > 0) {
    const [nid, par] = stack.pop()!;
    const st = completedStatus(tables, nid, typeCache);
    if (st === true) continue;
    isUncompleted.set(nid, st === false);
    order.push(nid);
    if (par === null) {
      topCands.push(nid);
    } else {
      const arr = candKids.get(par);
      if (arr) arr.push(nid);
      else candKids.set(par, [nid]);
    }
    for (const c of [...index.children(nid)].reverse()) {
      stack.push([c, nid]);
    }
  }

  const keep = new Set<number>();
  const kids = new Map<number, number[]>();
  for (let i = order.length - 1; i >= 0; i--) {
    const nid = order[i];
    const keptKids = (candKids.get(nid) ?? []).filter((c) => keep.has(c));
    if (isUncompleted.get(nid) || keptKids.length > 0) {
      keep.add(nid);
      if (keptKids.length > 0) kids.set(nid, keptKids);
    }
  }
  const roots = topCands.filter((c) => keep.has(c));
  return { roots, kids };
}

/**
 * Plan which descendants of `sourceId` carry over in `'move'` mode.
 * Mirrors `ops.plan_carry_move` in Python.
 */
export function planCarryMove(
  tables: DbTables,
  index: NodeIndex,
  sourceId: number,
): { roots: number[]; splitKids: Map<number, number[]>; moveWhole: Set<number> } {
  if (!index.isLive(sourceId)) {
    return { roots: [], splitKids: new Map(), moveWhole: new Set() };
  }
  const typeCache = new Map<number, ParsedFieldDef[]>();
  const candKids = new Map<number, number[]>();
  const isUncompleted = new Map<number, boolean>();
  const allChildCount = new Map<number, number>();
  const order: number[] = [];
  const topCands: number[] = [];
  const stack: [number, number | null][] = [...index.children(sourceId)]
    .reverse()
    .map((c) => [c, null]);
  while (stack.length > 0) {
    const [nid, par] = stack.pop()!;
    const st = completedStatus(tables, nid, typeCache);
    if (st === true) continue;
    order.push(nid);
    if (par === null) {
      topCands.push(nid);
    } else {
      const arr = candKids.get(par);
      if (arr) arr.push(nid);
      else candKids.set(par, [nid]);
    }
    if (st === false) {
      isUncompleted.set(nid, true);
      continue;
    }
    isUncompleted.set(nid, false);
    const children = index.children(nid);
    allChildCount.set(nid, children.length);
    for (let i = children.length - 1; i >= 0; i--) {
      stack.push([children[i], nid]);
    }
  }

  const keep = new Set<number>();
  const moveWhole = new Set<number>();
  const splitKids = new Map<number, number[]>();
  for (let i = order.length - 1; i >= 0; i--) {
    const nid = order[i];
    if (isUncompleted.get(nid)) {
      keep.add(nid);
      moveWhole.add(nid);
      continue;
    }
    const keptKids = (candKids.get(nid) ?? []).filter((c) => keep.has(c));
    if (keptKids.length === 0) continue;
    keep.add(nid);
    if (keptKids.length === allChildCount.get(nid) && keptKids.every((c) => moveWhole.has(c))) {
      moveWhole.add(nid);
    } else {
      splitKids.set(nid, keptKids);
    }
  }
  const roots = topCands.filter((c) => keep.has(c));
  return { roots, splitKids, moveWhole };
}

export interface CarryPreviewItem {
  id: number;
  depth: number;
  name: string;
}

/** Pre-order list of nodes that would carry over from `sourceId`. Mirrors `ops.carry_uncompleted_preview`. */
export function carryUncompletedPreview(
  tables: DbTables,
  index: NodeIndex,
  sourceId: number,
  mode: CarryMode = 'copy',
): CarryPreviewItem[] {
  if (mode === 'move') {
    const { roots, splitKids, moveWhole } = planCarryMove(tables, index, sourceId);
    const out: CarryPreviewItem[] = [];
    const stack: [number, number, boolean][] = [...roots]
      .reverse()
      .map((r) => [r, 0, moveWhole.has(r)]);
    while (stack.length > 0) {
      const [nid, depth, whole] = stack.pop()!;
      const entry = index.get(nid);
      out.push({ id: nid, depth, name: entry ? entry.name : '' });
      if (whole) {
        const ch = index.children(nid);
        for (let i = ch.length - 1; i >= 0; i--) stack.push([ch[i], depth + 1, true]);
      } else {
        const k = splitKids.get(nid);
        if (k) {
          for (let i = k.length - 1; i >= 0; i--) {
            stack.push([k[i], depth + 1, moveWhole.has(k[i])]);
          }
        }
      }
    }
    return out;
  }
  const { roots, kids } = planCarryUncompleted(tables, index, sourceId);
  const out: CarryPreviewItem[] = [];
  const stack: [number, number][] = [...roots].reverse().map((r) => [r, 0]);
  while (stack.length > 0) {
    const [nid, depth] = stack.pop()!;
    const entry = index.get(nid);
    out.push({ id: nid, depth, name: entry ? entry.name : '' });
    const k = kids.get(nid);
    if (k) {
      for (let i = k.length - 1; i >= 0; i--) stack.push([k[i], depth + 1]);
    }
  }
  return out;
}

function carryUncompletedInto(
  ctx: OpContext,
  sourceId: number,
  destId: number,
  mode: CarryMode = 'copy',
): { nodeIds: number[]; defIds: number[] } {
  const now = monotonicUtcNow();
  const nodeIds: number[] = [];
  const defIds: number[] = [];
  const cloneOne = (srcId: number, parId: number, pos: number | null): number => {
    const src = getNode(ctx.tables, srcId);
    const nid = ctx.allocId();
    ctx.tables.node.push({
      ...src,
      favourite: 0,
      id: nid,
      parent_id: parId,
      position: -1,
      created_at: now,
      modified_at: now,
      deleted_at: null,
      deleted_batch: null,
      orig_parent_id: null,
      orig_position: null,
      branch_id: null,
    });
    attachNode(ctx.tables, nid, parId, pos);
    nodeIds.push(nid);
    const defMap = new Map<number, number>();
    const adhocDefs = ctx.tables.field_def
      .filter((x) => x.owner_kind === 'node' && x.owner_id === srcId)
      .sort((a, b) => a.position - b.position || a.id - b.id);
    for (const d of adhocDefs) {
      const ndid = ctx.allocId();
      defMap.set(d.id, ndid);
      defIds.push(ndid);
      ctx.tables.field_def.push({ ...d, id: ndid, owner_id: nid });
    }
    for (const v of ctx.tables.field_value.filter((x) => x.node_id === srcId)) {
      ctx.tables.field_value.push({
        ...v,
        node_id: nid,
        field_def_id: defMap.get(v.field_def_id) ?? v.field_def_id,
      });
    }
    for (const t of ctx.tables.node_tag.filter((x) => x.node_id === srcId)) {
      ctx.tables.node_tag.push({ ...t, node_id: nid });
    }
    return nid;
  };
  if (mode === 'move') {
    const { roots, splitKids, moveWhole } = planCarryMove(ctx.tables, ctx.index, sourceId);
    if (roots.length === 0) return { nodeIds: [], defIds: [] };
    const blocked = new Set([destId, ...ctx.index.ancestors(destId)]);
    let carriedAny = false;
    const stack: [number, number, boolean][] = [...roots].reverse().map((r) => [r, destId, true]);
    while (stack.length > 0) {
      const [srcId, parId, isRoot] = stack.pop()!;
      if (moveWhole.has(srcId)) {
        if (blocked.has(srcId)) continue;
        detachNode(ctx.tables, srcId);
        attachNode(ctx.tables, srcId, parId, null);
        getNode(ctx.tables, srcId).modified_at = now;
      } else {
        const nid = cloneOne(srcId, parId, null);
        const k = splitKids.get(srcId);
        if (k) {
          for (let i = k.length - 1; i >= 0; i--) stack.push([k[i], nid, false]);
        }
      }
      if (isRoot) carriedAny = true;
    }
    if (carriedAny) getNode(ctx.tables, destId).expanded = 1;
    ctx.index.rebuild(ctx.tables.node);
    return { nodeIds, defIds };
  }
  const { roots, kids } = planCarryUncompleted(ctx.tables, ctx.index, sourceId);
  if (roots.length === 0) return { nodeIds: [], defIds: [] };
  for (const r of roots) {
    const newRoot = cloneOne(r, destId, null);
    const stack: [number, number][] = [...(kids.get(r) ?? [])]
      .reverse()
      .map((c) => [c, newRoot]);
    while (stack.length > 0) {
      const [src, par] = stack.pop()!;
      const nid = cloneOne(src, par, null);
      for (const c of [...(kids.get(src) ?? [])].reverse()) {
        stack.push([c, nid]);
      }
    }
  }
  getNode(ctx.tables, destId).expanded = 1;
  ctx.index.rebuild(ctx.tables.node);
  return { nodeIds, defIds };
}

/**
 * The fill preview: siblings named `names`, in order, just below the last of
 * ids, each with its type and manual tags (one undo step). When
 * `carryUncompleted` is true, carries uncompleted children of
 * `ids[ids.length - 1]` into the last created sibling according to `carryMode`
 * (`'copy'` or `'move'`). Mirrors Python ops.fill_series(names=..., carry_uncompleted=..., carry_mode=...).
 */
export function fillSeriesNames(
  ctx: OpContext,
  ids: number[],
  names: string[],
  carryUncompleted = false,
  carryMode: CarryMode = 'copy',
): {
  ids: number[];
  parentId: number | null;
  position: number;
  typeId: number;
  tags: string[];
  carryFromId: number | null;
  carryMode: CarryMode | null;
  carriedNodeIds: number[];
  carriedDefIds: number[];
} {
  if (ids.length === 0) throw new Error('nothing selected');
  if (names.length === 0) throw new Error('nothing to add');
  if (names.length > MAX_FILL) throw new Error(`at most ${MAX_FILL} nodes per fill`);
  for (const i of ids) requireLive(ctx.index, i);
  const last = getNode(ctx.tables, ids[ids.length - 1]);
  const parentId = last.parent_id;
  const position = last.position + 1;
  const typeId = last.type_id;
  const tags = ctx.tables.node_tag
    .filter((r) => r.node_id === last.id && r.source === 'manual')
    .map((r) => r.tag);
  const created: number[] = [];
  names.forEach((name, i) => {
    const id = createNode(ctx, name, parentId, position + i, typeId);
    for (const t of tags) ctx.tables.node_tag.push({ node_id: id, tag: t, source: 'manual' });
    created.push(id);
  });
  let carriedNodeIds: number[] = [];
  let carriedDefIds: number[] = [];
  const carryFromId = carryUncompleted ? last.id : null;
  const modeOut: CarryMode | null = carryUncompleted ? carryMode : null;
  if (carryUncompleted) {
    const carried = carryUncompletedInto(ctx, last.id, created[created.length - 1], carryMode);
    carriedNodeIds = carried.nodeIds;
    carriedDefIds = carried.defIds;
  }
  return {
    ids: created,
    parentId,
    position,
    typeId,
    tags,
    carryFromId,
    carryMode: modeOut,
    carriedNodeIds,
    carriedDefIds,
  };
}

export function renameNode(ctx: OpContext, nodeId: number, name: string): void {
  checkName(name);
  requireLive(ctx.index, nodeId);
  const row = getNode(ctx.tables, nodeId);
  if (row.name !== name) {
    row.name = name;
    row.modified_at = monotonicUtcNow();
    recomputeParsedTags(ctx.tables, nodeId);
    ctx.index.rebuild(ctx.tables.node);
  }
}

export function setNodeFavourite(ctx: OpContext, nodeId: number, favourite: boolean): void {
  requireLive(ctx.index, nodeId);
  getNode(ctx.tables, nodeId).favourite = favourite ? 1 : 0;
}

export function setNotes(ctx: OpContext, nodeId: number, notes: string): void {
  requireLive(ctx.index, nodeId);
  const clean = notes.replace(/\r\n/g, '\n');
  const row = getNode(ctx.tables, nodeId);
  if (row.notes !== clean) {
    row.notes = clean;
    row.modified_at = monotonicUtcNow();
    recomputeParsedTags(ctx.tables, nodeId);
  }
}

export function setManualTags(
  ctx: OpContext,
  nodeId: number,
  rawTags: string[],
): { add: string[]; remove: string[] } {
  requireLive(ctx.index, nodeId);
  const want = new Set(rawTags.filter(Boolean).map((t) => normalizeTag(t)));
  const have = new Set(
    ctx.tables.node_tag
      .filter((r) => r.node_id === nodeId && r.source === 'manual')
      .map((r) => r.tag),
  );
  const add = [...want].filter((t) => !have.has(t)).sort();
  const remove = [...have].filter((t) => !want.has(t)).sort();
  if (remove.length > 0) {
    const remSet = new Set(remove);
    ctx.tables.node_tag = ctx.tables.node_tag.filter(
      (r) => !(r.node_id === nodeId && r.source === 'manual' && remSet.has(r.tag)),
    );
  }
  for (const t of add) {
    ctx.tables.node_tag.push({ node_id: nodeId, tag: t, source: 'manual' });
  }
  return { add, remove };
}

export function bulkEditManualTags(
  ctx: OpContext,
  ids: number[],
  addRaw: string[],
  removeRaw: string[],
): { add: string[]; remove: string[] } {
  const add = [...new Set(addRaw.filter(Boolean).map((t) => normalizeTag(t)))].sort();
  const remove = [...new Set(removeRaw.filter(Boolean).map((t) => normalizeTag(t)))].sort();
  const remSet = new Set(remove);
  for (const nid of ids) {
    requireLive(ctx.index, nid);
    if (remSet.size > 0) {
      ctx.tables.node_tag = ctx.tables.node_tag.filter(
        (r) => !(r.node_id === nid && r.source === 'manual' && remSet.has(r.tag)),
      );
    }
    if (add.length > 0) {
      const have = new Set(
        ctx.tables.node_tag
          .filter((r) => r.node_id === nid && r.source === 'manual')
          .map((r) => r.tag),
      );
      for (const t of add) {
        if (!have.has(t)) {
          ctx.tables.node_tag.push({ node_id: nid, tag: t, source: 'manual' });
        }
      }
    }
  }
  return { add, remove };
}

export function sortChildren(
  ctx: OpContext,
  parentId: number | null,
  key = 'name',
  descending = false,
): void {
  if (parentId !== null) requireLive(ctx.index, parentId);
  const kids = liveSiblings(ctx.tables, parentId);
  if (kids.length <= 1) return;

  const defById = new Map(ctx.tables.field_def.map((d) => [d.id, d]));
  const typeById = new Map(ctx.tables.type.map((t) => [t.id, t]));
  const keyFold = pyCasefold(key);

  type SortVal = { present: true; num?: number; text: string; tie?: string } | { present: false };

  const getKey = (row: NodeRow): SortVal => {
    if (key === 'name') return { present: true, text: pyCasefold(row.name) };
    if (key === 'type') {
      const tname = pyCasefold(typeById.get(row.type_id)?.name ?? '');
      return { present: true, text: tname, tie: pyCasefold(row.name) };
    }
    if (key === 'created') return { present: true, text: row.created_at };
    if (key === 'modified') return { present: true, text: row.modified_at };
    const fv = ctx.tables.field_value.find((v) => {
      if (v.node_id !== row.id) return false;
      const fd = defById.get(v.field_def_id);
      return Boolean(fd && pyCasefold(fd.name) === keyFold);
    });
    if (!fv) return { present: false };
    if (fv.value_num !== null) return { present: true, num: fv.value_num, text: '' };
    return { present: true, text: pyCasefold(fv.value_text) };
  };

  const keyed = kids.map((r) => ({ row: r, k: getKey(r) }));
  const present = keyed.filter((x) => x.k.present);
  const missing = keyed.filter((x) => !x.k.present);

  const dir = descending ? -1 : 1;
  present.sort((a, b) => {
    const ka = a.k as { present: true; num?: number; text: string; tie?: string };
    const kb = b.k as { present: true; num?: number; text: string; tie?: string };
    let c = 0;
    if (ka.num !== undefined && kb.num !== undefined) {
      c = ka.num < kb.num ? -1 : ka.num > kb.num ? 1 : 0;
    } else if (ka.num !== undefined || kb.num !== undefined) {
      c = ka.num !== undefined ? -1 : 1;
    } else {
      c = pyCmp(ka.text, kb.text);
      if (c === 0 && ka.tie !== undefined && kb.tie !== undefined) {
        c = pyCmp(ka.tie, kb.tie);
      }
    }
    return c * dir;
  });

  const ordered = [...present, ...missing];
  ordered.forEach((item, i) => {
    item.row.position = i;
  });
  ctx.index.rebuild(ctx.tables.node);
}

export function renameTag(
  ctx: OpContext,
  oldTag: string,
  newTag: string,
  includeNested = true,
): number {
  const oldNorm = normalizeTag(oldTag);
  const newNorm = normalizeTag(newTag);
  if (oldNorm === newNorm) return 0;

  const mapTag = (tag: string): string | null => {
    if (tag === oldNorm) return newNorm;
    if (includeNested && tag.startsWith(oldNorm + '/')) {
      return newNorm + tag.slice(oldNorm.length);
    }
    return null;
  };

  const changed = new Set<number>();
  const manualSet = new Set<string>();
  const nextNodeTags: typeof ctx.tables.node_tag = [];
  for (const r of ctx.tables.node_tag) {
    if (r.source === 'manual') {
      const to = mapTag(r.tag);
      const finalTag = to ?? r.tag;
      if (to !== null) changed.add(r.node_id);
      const pk = `${r.node_id}:${finalTag}`;
      if (!manualSet.has(pk)) {
        manualSet.add(pk);
        nextNodeTags.push({ node_id: r.node_id, tag: finalTag, source: 'manual' });
      }
    } else {
      nextNodeTags.push(r);
    }
  }
  ctx.tables.node_tag = nextNodeTags;

  const typeTagSet = new Set<string>();
  const nextTypeTags: typeof ctx.tables.type_default_tag = [];
  for (const r of ctx.tables.type_default_tag) {
    const to = mapTag(r.tag);
    const finalTag = to ?? r.tag;
    const pk = `${r.type_id}:${finalTag}`;
    if (!typeTagSet.has(pk)) {
      typeTagSet.add(pk);
      nextTypeTags.push({ type_id: r.type_id, tag: finalTag });
    }
  }
  ctx.tables.type_default_tag = nextTypeTags;

  const parsedNodes = new Set<number>();
  for (const r of ctx.tables.node_tag) {
    if (r.source === 'parsed' && mapTag(r.tag) !== null) {
      parsedNodes.add(r.node_id);
    }
  }
  const defById = new Map(ctx.tables.field_def.map((d) => [d.id, d]));
  const now = monotonicUtcNow();
  for (const nid of [...parsedNodes].sort((a, b) => a - b)) {
    const n = ctx.tables.node.find((x) => x.id === nid);
    if (!n) continue;
    n.name = rewriteTags(n.name, mapTag);
    n.notes = rewriteTags(n.notes, mapTag);
    for (const fv of ctx.tables.field_value) {
      if (fv.node_id !== nid) continue;
      const fd = defById.get(fv.field_def_id);
      if (fd && TAG_PARSED_KINDS.has(fd.kind)) {
        fv.value_text = rewriteTags(fv.value_text, mapTag);
      }
    }
    n.modified_at = now;
    recomputeParsedTags(ctx.tables, nid);
    changed.add(nid);
  }
  ctx.index.rebuild(ctx.tables.node);
  return changed.size;
}

export { expandTabs, PY_WS, pyLstrip, pyRstrip, pySplit, pyStrip };

// A name that reads as a bulleted line once leading backslashes are removed
// (see escape_bullet in src/treenode/io/common.py).
const ESCAPABLE_BULLET_RE = /^(\\*)[-*+•](?: |$)/;
// A name that reads as a checkbox prefix (`[ ] `, `[x] `, `[X] `, `[c] `, `[C] `)
// once leading backslashes are removed (see escape_checkbox in src/treenode/io/common.py).
const ESCAPABLE_CHECKBOX_RE = /^(\\*)\[([ xXcC])\][ \t]+([^\n]+)$/;

export type CheckboxState = boolean | typeof CANCELLED;

export function escapeBullet(name: string): string {
  return ESCAPABLE_BULLET_RE.test(name) ? '\\' + name : name;
}

export function escapeCheckbox(name: string): string {
  return ESCAPABLE_CHECKBOX_RE.test(name) ? '\\' + name : name;
}

export function stripCheckbox(text: string): [string, CheckboxState | null] {
  const m = ESCAPABLE_CHECKBOX_RE.exec(text);
  if (!m) return [text, null];
  if (m[1]) return [text.slice(1), null];
  const name = pyStrip(m[3]);
  if (!name) return [text, null];
  const ch = m[2];
  const state: CheckboxState = ch === ' ' ? false : ch === 'x' || ch === 'X' ? true : CANCELLED;
  return [name, state];
}

function pickCheckboxName(taken: Set<string>): string {
  for (const cand of ['completed', 'done', 'checked', 'checkbox']) {
    if (!taken.has(cand)) return cand;
  }
  let i = 2;
  while (taken.has(`completed_${i}`)) i++;
  return `completed_${i}`;
}

export function applyCheckbox(ctx: OpContext, nid: number, state: CheckboxState): void {
  const node = getNode(ctx.tables, nid);
  const typeId = node.type_id;
  const cbDefs = effectiveTypeFields(ctx.tables, typeId).filter((d) => d.kind === 'checkbox');
  let def: ParsedFieldDef;
  if (cbDefs.length > 0) {
    def = cbDefs[0];
    if (state === CANCELLED && !def.allow_cancelled) {
      let effId = def.id;
      for (const t of typeChain(ctx.tables, typeId)) {
        for (const od of ownFieldDefs(ctx.tables, 'type', t.id)) {
          if (od.id === def.id || od.overrides_def_id === def.id) {
            effId = od.id;
          }
        }
      }
      const row = ctx.tables.field_def.find((r) => r.id === effId);
      if (row) row.allow_cancelled = 1;
      def = { ...def, allow_cancelled: true };
    }
  } else {
    const taken = new Set(nodeFields(ctx.tables, nid).map((f) => pyCasefold(f.name)));
    const name = pickCheckboxName(taken);
    const did = addFieldDef(
      ctx,
      'node',
      nid,
      name,
      'checkbox',
      state === CANCELLED ? { allow_cancelled: true } : {},
    );
    const row = ctx.tables.field_def.find((r) => r.id === did)!;
    def = fieldDefFromRow(row);
  }
  if (state === false) {
    const cur = ctx.tables.field_value.find((v) => v.node_id === nid && v.field_def_id === def.id);
    if (cur && cur.value_text !== 'false') {
      writeFieldValueRow(ctx.tables, nid, def, false);
    }
  } else {
    writeFieldValueRow(ctx.tables, nid, def, state);
  }
}

/** Indented outline text -> [depth, name] (parse_indented in src/treenode/io/common.py). */
export function parseIndented(text: string): [number, string][] {
  const items: [number, string][] = [];
  const stack: number[] = [];
  // without a byte-order mark, as import_text on the server
  const lines = text.replace(/^\ufeff/, '').replace(/\r\n/g, '\n').replace(/\r/g, '\n').split('\n');
  for (const raw of lines) {
    const line = pyRstrip(expandTabs(raw, 4));
    let name = pyStrip(raw); // the name as written (tabs inside it kept)
    const esc = ESCAPABLE_BULLET_RE.exec(name);
    if (esc && esc[1]) {
      name = name.slice(1);
    } else if (['- ', '* ', '+ ', '• '].some((b) => name.startsWith(b))) {
      name = pyStrip(name.slice(2));
    } else if (['-', '*', '+', '•'].includes(name)) {
      name = '';
    }
    if (!name) continue;
    const indent = line.length - pyLstrip(line).length;
    while (stack.length > 0 && stack[stack.length - 1] >= indent) stack.pop();
    stack.push(indent);
    items.push([stack.length - 1, name]);
  }
  return items;
}

export function exportSubtreeText(
  index: NodeIndex,
  roots?: number[] | null,
): string {
  const topRoots =
    roots != null
      ? index.topmost(roots.filter((i) => index.isLive(i)))
      : index.children(null);
  const lines: string[] = [];
  const visit = (nid: number, depth: number) => {
    const e = index.get(nid);
    if (!e) return;
    lines.push('  '.repeat(depth) + escapeCheckbox(escapeBullet(e.name)));
    for (const c of index.children(nid)) {
      visit(c, depth + 1);
    }
  };
  for (const r of topRoots) visit(r, 0);
  return lines.length > 0 ? lines.join('\n') + '\n' : '';
}

export type PastePlacement = {
  where?: 'child' | 'below' | 'above' | 'top';
  targetId?: number | null;
};

export function pasteOutline(
  ctx: OpContext,
  text: string,
  parentId: number | null = null,
  placement?: PastePlacement,
): number[] {
  let dstParent: number | null = parentId;
  let dstPos: number | null = null;
  const where = placement?.where;
  if (where) {
    if (where === 'top') {
      dstParent = null;
      dstPos = null;
    } else {
      const anchor =
        placement?.targetId !== undefined && placement.targetId !== null ? placement.targetId : parentId;
      if (anchor === null) {
        dstParent = null;
        dstPos = null;
      } else {
        requireLive(ctx.index, anchor);
        if (where === 'child') {
          dstParent = anchor;
          dstPos = null;
        } else {
          const e = ctx.index.get(anchor)!;
          dstParent = e.parent_id;
          dstPos = e.position + (where === 'below' ? 1 : 0);
        }
      }
    }
  } else if (dstParent !== null) {
    requireLive(ctx.index, dstParent);
  }

  const parsed = parseIndented(text);
  if (parsed.length === 0) throw new Error('nothing to paste');

  const topCreated: number[] = [];
  const stack: number[] = []; // node id at each depth
  let curPos = dstPos;
  for (const [depth, rawName] of parsed) {
    const [name, cb] = stripCheckbox(rawName);
    stack.length = Math.min(depth, stack.length);
    const isTop = stack.length === 0;
    const targetParent = isTop ? dstParent : stack[stack.length - 1];
    const pos = isTop && curPos !== null ? curPos++ : null;
    const nid = createNode(ctx, name, targetParent, pos, null);
    if (cb !== null) applyCheckbox(ctx, nid, cb);
    if (isTop) topCreated.push(nid);
    stack.push(nid);
  }
  return topCreated;
}

export function changeNodeType(ctx: OpContext, ids: number[], typeId: number): void {
  getType(ctx.tables, typeId);
  const now = monotonicUtcNow();
  for (const nid of ids) {
    requireLive(ctx.index, nid);
    const row = getNode(ctx.tables, nid);
    if (row.type_id !== typeId) {
      row.type_id = typeId;
      row.modified_at = now;
      reconcileFields(ctx, nid, null);
      recomputeParsedTags(ctx.tables, nid);
    }
  }
  ctx.index.rebuild(ctx.tables.node);
}

export function moveNodes(
  ctx: OpContext,
  ids: number[],
  parentId: number | null,
  position: number | null = null,
): number[] {
  for (const i of ids) requireLive(ctx.index, i);
  const roots = ctx.index.topmost(ids);
  if (parentId !== null) {
    requireLive(ctx.index, parentId);
    const blocked = new Set([parentId, ...ctx.index.ancestors(parentId)]);
    if (roots.some((r) => blocked.has(r))) {
      throw new Error('cannot move a node into itself or its own descendant');
    }
  }
  const current = liveSiblings(ctx.tables, parentId).map((s) => s.id);
  const rootSet = new Set(roots);
  const anchor =
    position !== null ? current.slice(position).find((s) => !rootSet.has(s)) ?? null : null;
  for (const r of roots) detachNode(ctx.tables, r);
  let idx: number | null = anchor !== null ? getNode(ctx.tables, anchor).position : null;
  const now = monotonicUtcNow();
  roots.forEach((r, k) => {
    const at = attachNode(ctx.tables, r, parentId, idx === null ? null : idx + k);
    if (idx === null) idx = at - k;
    getNode(ctx.tables, r).modified_at = now;
  });
  ctx.index.rebuild(ctx.tables.node);
  return roots;
}

export function shiftNodes(ctx: OpContext, ids: number[], delta: number, moved: number[] = []): boolean {
  for (const i of ids) requireLive(ctx.index, i);
  const step = delta < 0 ? -1 : 1;
  const roots = ctx.index.topmost(ids);
  const ordered = step < 0 ? roots : [...roots].reverse();
  const blocked = new Set<number>();
  for (const r of ordered) {
    const row = getNode(ctx.tables, r);
    const sibs = liveSiblings(ctx.tables, row.parent_id).map((s) => s.id);
    const j = sibs.indexOf(r) + step;
    if (j < 0 || j >= sibs.length || blocked.has(sibs[j])) {
      blocked.add(r);
      continue;
    }
    detachNode(ctx.tables, r);
    attachNode(ctx.tables, r, row.parent_id, j);
    moved.push(r);
  }
  ctx.index.rebuild(ctx.tables.node);
  if (step > 0) moved.reverse();
  return moved.length > 0;
}

export function indentNodes(ctx: OpContext, ids: number[]): number[] {
  const moved: number[] = [];
  for (const i of ids) requireLive(ctx.index, i);
  for (const r of ctx.index.topmost(ids)) {
    const row = getNode(ctx.tables, r);
    const sibs = liveSiblings(ctx.tables, row.parent_id).map((s) => s.id);
    const i = sibs.indexOf(r);
    if (i <= 0) continue;
    const newParent = sibs[i - 1];
    detachNode(ctx.tables, r);
    attachNode(ctx.tables, r, newParent, null);
    getNode(ctx.tables, newParent).expanded = 1;
    moved.push(r);
  }
  ctx.index.rebuild(ctx.tables.node);
  return moved;
}

export function outdentNodes(ctx: OpContext, ids: number[]): number[] {
  const moved: number[] = [];
  for (const i of ids) requireLive(ctx.index, i);
  for (const r of [...ctx.index.topmost(ids)].reverse()) {
    const row = getNode(ctx.tables, r);
    if (row.parent_id === null) continue;
    const parent = getNode(ctx.tables, row.parent_id);
    detachNode(ctx.tables, r);
    attachNode(ctx.tables, r, parent.parent_id, parent.position + 1);
    moved.push(r);
  }
  ctx.index.rebuild(ctx.tables.node);
  return moved.reverse();
}

export function cloneNodes(
  ctx: OpContext,
  ids: number[],
  parentId: number | null,
  position: number | null = null,
  deep = true,
  idsOut?: { nodeIds?: number[]; defIds?: number[] },
): number[] {
  if (parentId !== null) requireLive(ctx.index, parentId);
  for (const i of ids) requireLive(ctx.index, i);
  const roots = ctx.index.topmost(ids);
  const kidsMap = new Map<number, number[]>();
  if (deep) {
    const stack = [...roots];
    while (stack.length > 0) {
      const n = stack.pop()!;
      const k = ctx.index.children(n);
      kidsMap.set(n, k);
      stack.push(...k);
    }
  }
  const now = monotonicUtcNow();
  const cloneOne = (srcId: number, parId: number | null, pos: number | null): number => {
    const src = getNode(ctx.tables, srcId);
    const nid = ctx.allocId();
    ctx.tables.node.push({
      ...src,
      favourite: 0,
      id: nid,
      parent_id: parId,
      position: -1,
      created_at: now,
      modified_at: now,
      deleted_at: null,
      deleted_batch: null,
      orig_parent_id: null,
      orig_position: null,
      branch_id: null,
    });
    attachNode(ctx.tables, nid, parId, pos);
    idsOut?.nodeIds?.push(nid);
    const defMap = new Map<number, number>();
    for (const d of ctx.tables.field_def
      .filter((x) => x.owner_kind === 'node' && x.owner_id === srcId)
      .sort((a, b) => a.position - b.position || a.id - b.id)) {
      const ndid = ctx.allocId();
      defMap.set(d.id, ndid);
      ctx.tables.field_def.push({ ...d, id: ndid, owner_id: nid });
      idsOut?.defIds?.push(ndid);
    }
    for (const v of ctx.tables.field_value.filter((x) => x.node_id === srcId)) {
      ctx.tables.field_value.push({
        ...v,
        node_id: nid,
        field_def_id: defMap.get(v.field_def_id) ?? v.field_def_id,
      });
    }
    for (const t of ctx.tables.node_tag.filter((x) => x.node_id === srcId)) {
      ctx.tables.node_tag.push({ ...t, node_id: nid });
    }
    return nid;
  };

  const basePos = position === null ? null : Math.max(position, 0);
  const out: number[] = [];
  roots.forEach((r, k) => {
    const pos = basePos === null ? null : basePos + k;
    const newRoot = cloneOne(r, parentId, pos);
    out.push(newRoot);
    const stack: [number, number][] = (kidsMap.get(r) ?? [])
      .slice()
      .reverse()
      .map((c) => [c, newRoot]);
    while (stack.length > 0) {
      const [src, par] = stack.pop()!;
      const nid = cloneOne(src, par, null);
      for (const c of (kidsMap.get(src) ?? []).slice().reverse()) {
        stack.push([c, nid]);
      }
    }
  });
  ctx.index.rebuild(ctx.tables.node);
  return out;
}

export function trashNodes(ctx: OpContext, ids: number[]): number | null {
  for (const i of ids) requireLive(ctx.index, i);
  const roots = ctx.index.topmost(ids);
  if (roots.length === 0) return null;
  const maxBatch = ctx.tables.node.reduce((m, n) => Math.max(m, n.deleted_batch ?? 0), 0);
  const batch = maxBatch + 1;
  const origPos = new Map(roots.map((r) => [r, getNode(ctx.tables, r).position]));
  const now = monotonicUtcNow();
  for (const r of roots) {
    const [parent] = detachNode(ctx.tables, r);
    const row = getNode(ctx.tables, r);
    row.deleted_at = now;
    row.deleted_batch = batch;
    row.orig_parent_id = parent;
    row.orig_position = origPos.get(r) ?? 0;
    row.parent_id = null;
  }
  ctx.index.rebuild(ctx.tables.node);
  return batch;
}

export function restoreNodes(ctx: OpContext, ids: number[]): number[] {
  const rows = ids
    .map((i) => getNode(ctx.tables, i))
    .sort((a, b) => (a.orig_position ?? 0) - (b.orig_position ?? 0));
  const fallback: number[] = [];
  for (const r of rows) {
    if (r.deleted_at === null) continue;
    let parent = r.orig_parent_id;
    const origParent = parent;
    const origPos = r.orig_position;
    if (parent !== null && !ctx.index.isLive(parent)) {
      parent = null;
      fallback.push(r.id);
    }
    r.deleted_at = null;
    r.deleted_batch = null;
    r.orig_parent_id = null;
    r.orig_position = null;
    attachNode(ctx.tables, r.id, parent, parent === origParent ? origPos : null);
    ctx.index.rebuild(ctx.tables.node);
  }
  return fallback;
}

export function restoreBatch(ctx: OpContext, batch: number): { ids: number[]; fallback: number[] } {
  const ids = ctx.tables.node
    .filter((n) => n.deleted_at !== null && n.branch_id === null && n.deleted_batch === batch)
    .map((n) => n.id);
  const fallback = restoreNodes(ctx, ids);
  return { ids, fallback };
}

export function purgeNodes(ctx: OpContext, ids: number[]): void {
  for (const i of ids) {
    const r = getNode(ctx.tables, i);
    if (r.deleted_at === null) throw new Error('only trashed nodes can be purged');
  }
  const doomed = new Set<number>();
  const stack = [...ids];
  while (stack.length > 0) {
    const nid = stack.pop()!;
    if (doomed.has(nid)) continue;
    doomed.add(nid);
    for (const n of ctx.tables.node) {
      if (n.parent_id === nid && !doomed.has(n.id)) stack.push(n.id);
    }
    for (const br of ctx.tables.node_branch) {
      if (br.node_id === nid && br.stash_node_id !== null && !doomed.has(br.stash_node_id)) {
        stack.push(br.stash_node_id);
      }
    }
  }
  const doomedStrs = new Set([...doomed].map(String));
  const linkDefIds = new Set(
    ctx.tables.field_def.filter((d) => d.kind === 'node_link').map((d) => d.id),
  );
  ctx.tables.field_value = ctx.tables.field_value.filter(
    (v) =>
      !doomed.has(v.node_id) &&
      !(linkDefIds.has(v.field_def_id) && doomedStrs.has(v.value_text)),
  );
  ctx.tables.node_tag = ctx.tables.node_tag.filter((r) => !doomed.has(r.node_id));
  ctx.tables.field_def = ctx.tables.field_def.filter(
    (d) => !(d.owner_kind === 'node' && doomed.has(d.owner_id)),
  );
  const doomedSnapIds = new Set(
    ctx.tables.node_snapshot.filter((s) => doomed.has(s.node_id)).map((s) => s.id),
  );
  for (const br of ctx.tables.node_branch) {
    if (br.base_snapshot_id !== null && doomedSnapIds.has(br.base_snapshot_id)) {
      br.base_snapshot_id = null;
    }
  }
  ctx.tables.bookmark = ctx.tables.bookmark.filter((b) => !doomed.has(b.node_id));
  ctx.tables.node_branch = ctx.tables.node_branch.filter((b) => !doomed.has(b.node_id));
  ctx.tables.node_snapshot = ctx.tables.node_snapshot.filter((s) => !doomedSnapIds.has(s.id));
  ctx.tables.node = ctx.tables.node.filter((n) => !doomed.has(n.id));
  ctx.index.rebuild(ctx.tables.node);
}

export function emptyTrash(ctx: OpContext): number {
  const ids = trashItems(ctx.tables).map((r) => r.id);
  if (ids.length > 0) purgeNodes(ctx, ids);
  return ids.length;
}

// ---- Fields -----------------------------------------------------------------

export function setFieldValue(
  ctx: OpContext,
  nodeId: number,
  defId: number,
  rawValue: unknown,
): void {
  requireLive(ctx.index, nodeId);
  const d = nodeFields(ctx.tables, nodeId).find((x) => x.id === defId);
  if (!d) throw new Error(`field ${defId} is not a field of this node`);

  let value: unknown = rawValue;
  if (d.kind === 'node_link' && typeof rawValue === 'string') {
    const text = pyStrip(rawValue);
    if (text.startsWith('#') && /^-?\d+$/.test(text.slice(1))) {
      value = Number(text.slice(1));
    } else if (/^-?\d+$/.test(text)) {
      value = Number(text);
    } else {
      const hits = resolveNodeRef(ctx.index, text);
      if (hits.length !== 1) {
        throw new Error(
          `${hits.length === 0 ? 'no' : hits.length} node(s) named ${JSON.stringify(text)} — use a path like A/B or #id`,
        );
      }
      value = hits[0];
    }
  } else if (typeof rawValue === 'string') {
    value = parseFieldValue(d.kind, rawValue, ctx.defaultCurrency);
  }
  validateFieldValue(d, value);
  if (d.kind === 'node_link' && !ctx.index.has(Number(value))) {
    throw new Error(`no node #${value}`);
  }
  if (writeFieldValueRow(ctx.tables, nodeId, d, value)) {
    getNode(ctx.tables, nodeId).modified_at = monotonicUtcNow();
    if (TAG_PARSED_KINDS.has(d.kind)) recomputeParsedTags(ctx.tables, nodeId);
  }
}

export function clearFieldValue(ctx: OpContext, nodeId: number, defId: number): void {
  requireLive(ctx.index, nodeId);
  const d = nodeFields(ctx.tables, nodeId).find((x) => x.id === defId);
  if (!d) throw new Error(`field ${defId} is not a field of this node`);
  if (d.required) throw new Error(`${d.name} is required`);
  const before = ctx.tables.field_value.length;
  ctx.tables.field_value = ctx.tables.field_value.filter(
    (v) => !(v.node_id === nodeId && v.field_def_id === defId),
  );
  if (ctx.tables.field_value.length !== before) {
    getNode(ctx.tables, nodeId).modified_at = monotonicUtcNow();
    if (TAG_PARSED_KINDS.has(d.kind)) recomputeParsedTags(ctx.tables, nodeId);
  }
}

export function toggleFieldValue(
  ctx: OpContext,
  nodeId: number,
  defId: number,
): boolean | 'cancelled' {
  requireLive(ctx.index, nodeId);
  const d = nodeFields(ctx.tables, nodeId).find((x) => x.id === defId);
  if (!d) throw new Error(`field ${defId} is not a field of this node`);
  if (!YES_NO_KINDS.has(d.kind)) throw new Error('not a yes/no field');
  const cur = nodeValues(ctx.tables, nodeId).get(defId);
  const nxt =
    d.kind === 'checkbox'
      ? nextCheckboxState(cur, d.allow_cancelled)
      : !Boolean(cur);
  setFieldValue(ctx, nodeId, defId, nxt);
  return nxt;
}

function typeNamesInScope(tables: DbTables, typeId: number): Set<string> {
  const names = new Set(effectiveTypeFields(tables, typeId).map((d) => pyCasefold(d.name)));
  for (const t of typeSubtree(tables, typeId).slice(1)) {
    for (const d of ownFieldDefs(tables, 'type', t)) {
      if (d.overrides_def_id === null) names.add(pyCasefold(d.name));
    }
  }
  return names;
}

export function addFieldDef(
  ctx: OpContext,
  ownerKind: 'type' | 'node',
  ownerId: number,
  name: string,
  kind: FieldKind,
  opts: Record<string, unknown> = {},
): number {
  const cleanName = pyStrip(name);
  if (!cleanName) throw new Error('field name cannot be empty');
  const prepared = prepareDefOptions(kind, opts, ctx.defaultCurrency);
  let taken: Set<string>;
  if (ownerKind === 'type') {
    getType(ctx.tables, ownerId);
    taken = typeNamesInScope(ctx.tables, ownerId);
  } else {
    requireLive(ctx.index, ownerId);
    taken = new Set(nodeFields(ctx.tables, ownerId).map((d) => pyCasefold(d.name)));
  }
  if (taken.has(pyCasefold(cleanName))) {
    throw new Error(`a field named ${JSON.stringify(cleanName)} already exists here`);
  }
  const pos = ownFieldDefs(ctx.tables, ownerKind, ownerId).length;
  const did = ctx.allocId();
  ctx.tables.field_def.push({
    id: did,
    owner_kind: ownerKind,
    owner_id: ownerId,
    name: cleanName,
    kind,
    position: pos,
    required: 0,
    default_value: null,
    min_value: null,
    max_value: null,
    regex: null,
    enum_values: null,
    rollup: null,
    overrides_def_id: null,
    allow_cancelled: 0,
    ...defOptionsToRowCols(prepared),
  });
  if (ownerKind === 'type') {
    reconcileTypeSubtree(ctx, ownerId, new Set([did]));
  } else {
    reconcileFields(ctx, ownerId, new Set([did]));
  }
  return did;
}

export function updateFieldDef(
  ctx: OpContext,
  defId: number,
  changes: { name?: string; kind?: FieldKind; opts?: Record<string, unknown> },
  dateConversions?: Map<string, string>,
): void {
  const row = ctx.tables.field_def.find((d) => d.id === defId);
  if (!row) throw new Error(`field ${defId} not found`);
  const d = fieldDefFromRow(row);
  if (d.overrides_def_id !== null) throw new Error('edit overrides with set_field_override');
  const newKind = changes.kind ?? d.kind;
  const merged: Record<string, unknown> = {};
  for (const k of OPTION_KEYS) merged[k] = d[k];
  Object.assign(merged, changes.opts ?? {});
  if (newKind !== 'checkbox' && !('allow_cancelled' in (changes.opts ?? {}))) {
    merged.allow_cancelled = false;
  }
  const prepared = prepareDefOptions(newKind, merged, ctx.defaultCurrency);
  const newName = changes.name !== undefined ? pyStrip(changes.name) : d.name;
  if (!newName) throw new Error('field name cannot be empty');
  if (pyCasefold(newName) !== pyCasefold(d.name)) {
    const taken =
      d.owner_kind === 'type'
        ? typeNamesInScope(ctx.tables, d.owner_id)
        : new Set(nodeFields(ctx.tables, d.owner_id).map((x) => pyCasefold(x.name)));
    if (taken.has(pyCasefold(newName))) {
      throw new Error(`a field named ${JSON.stringify(newName)} already exists here`);
    }
  }
  if (newKind !== d.kind) {
    for (const fv of ctx.tables.field_value.filter((v) => v.field_def_id === defId)) {
      const oldVal = fromStorage(d.kind, fv.value_text, fv.currency_code);
      const newVal = convertFieldValue(oldVal, d.kind, newKind, ctx.defaultCurrency);
      const [vt, vn, cc] = toStorage(newKind, newVal);
      // Match core/ops.py. Replay must use the editor's local time zone.
      if (newKind === 'datetime' || (d.kind === 'datetime' && newKind === 'date')) {
        dateConversions?.set(fv.value_text, vt);
      }
      fv.value_text = vt;
      fv.value_num = vn;
      fv.currency_code = cc;
    }
  }
  row.name = newName;
  row.kind = newKind;
  Object.assign(row, defOptionsToRowCols(prepared));
  if (d.owner_kind === 'type' && newName !== d.name) {
    reconcileTypeSubtree(ctx, d.owner_id, new Set());
  }
  const affected = new Set(
    ctx.tables.field_value.filter((v) => v.field_def_id === defId).map((v) => v.node_id),
  );
  for (const nid of affected) recomputeParsedTags(ctx.tables, nid);
}

export function deleteFieldDef(ctx: OpContext, defId: number): void {
  const row = ctx.tables.field_def.find((d) => d.id === defId);
  if (!row) throw new Error(`field ${defId} not found`);
  const affected = ctx.tables.field_value
    .filter((v) => v.field_def_id === defId)
    .map((v) => v.node_id);
  ctx.tables.field_def = ctx.tables.field_def.filter(
    (d) => d.id !== defId && d.overrides_def_id !== defId,
  );
  ctx.tables.field_value = ctx.tables.field_value.filter((v) => v.field_def_id !== defId);
  if (TAG_PARSED_KINDS.has(row.kind)) {
    for (const nid of affected) recomputeParsedTags(ctx.tables, nid);
  }
}

export function setFieldOverride(
  ctx: OpContext,
  typeId: number,
  baseDefId: number,
  opts: Record<string, unknown> | null,
): void {
  const baseRow = ctx.tables.field_def.find((d) => d.id === baseDefId);
  if (!baseRow) throw new Error(`field ${baseDefId} not found`);
  const base = fieldDefFromRow(baseRow);
  const chainIds = typeChain(ctx.tables, typeId).map((t) => t.id);
  if (base.owner_kind !== 'type' || !chainIds.slice(0, -1).includes(base.owner_id)) {
    throw new Error('can only override a field inherited from an ancestor type');
  }
  ctx.tables.field_def = ctx.tables.field_def.filter(
    (d) => !(d.owner_kind === 'type' && d.owner_id === typeId && d.overrides_def_id === baseDefId),
  );
  if (!opts || Object.keys(opts).length === 0) return;
  const merged: Record<string, unknown> = {};
  for (const k of OPTION_KEYS) merged[k] = base[k];
  Object.assign(merged, opts);
  const prepared = prepareDefOptions(base.kind, merged, ctx.defaultCurrency);
  ctx.tables.field_def.push({
    id: ctx.allocId(),
    owner_kind: 'type',
    owner_id: typeId,
    name: base.name,
    kind: base.kind,
    position: -1,
    required: 0,
    default_value: null,
    min_value: null,
    max_value: null,
    regex: null,
    enum_values: null,
    rollup: null,
    overrides_def_id: baseDefId,
    allow_cancelled: 0,
    ...defOptionsToRowCols(prepared),
  });
  reconcileTypeSubtree(ctx, typeId, new Set());
}

export function promoteField(ctx: OpContext, adhocDefId: number, typeId?: number): number {
  const row = ctx.tables.field_def.find((d) => d.id === adhocDefId);
  if (!row) throw new Error(`field ${adhocDefId} not found`);
  const a = fieldDefFromRow(row);
  if (!a.is_adhoc) throw new Error('field is not an ad-hoc field');
  const nodeType = getNode(ctx.tables, a.owner_id).type_id;
  const target = typeId ?? nodeType;
  if (!typeChain(ctx.tables, nodeType).some((t) => t.id === target)) {
    throw new Error("target type must be the node's type or an ancestor");
  }
  const opts: Record<string, unknown> = {};
  for (const k of OPTION_KEYS) opts[k] = a[k];
  return addFieldDef(ctx, 'type', target, a.name, a.kind, opts);
}

export function moveFieldToNode(
  ctx: OpContext,
  srcNodeId: number,
  defId: number,
  dstNodeId: number,
): number {
  requireLive(ctx.index, srcNodeId);
  requireLive(ctx.index, dstNodeId);
  if (srcNodeId === dstNodeId) throw new Error('source and target node are the same');
  const d = nodeFields(ctx.tables, srcNodeId).find((x) => x.id === defId);
  if (!d) throw new Error(`field ${defId} is not a field of this node`);
  const valRow = ctx.tables.field_value.find(
    (v) => v.node_id === srcNodeId && v.field_def_id === d.id,
  );
  if (!d.is_adhoc) {
    if (!valRow) throw new Error(`${JSON.stringify(d.name)} has no value to move`);
    if (d.required) throw new Error(`${JSON.stringify(d.name)} is required on this node`);
  }
  const dstDefs = nodeFields(ctx.tables, dstNodeId);
  const existing = dstDefs.find((x) => pyCasefold(x.name) === pyCasefold(d.name));
  let dstDef: ParsedFieldDef;
  if (existing) {
    if (existing.kind !== d.kind) {
      throw new Error(
        `target node already has a ${existing.kind} field named ${JSON.stringify(existing.name)}`,
      );
    }
    if (
      valRow &&
      ctx.tables.field_value.some((v) => v.node_id === dstNodeId && v.field_def_id === existing.id)
    ) {
      throw new Error(`target node already has a value for ${JSON.stringify(existing.name)}`);
    }
    dstDef = existing;
  } else {
    const opts: Record<string, unknown> = {};
    for (const k of OPTION_KEYS) opts[k] = d[k];
    if (!d.is_adhoc) opts.required = false;
    const prepared = prepareDefOptions(d.kind, opts, ctx.defaultCurrency);
    const cols = defOptionsToRowCols(prepared);
    const newDid = ctx.allocId();
    const pos = ownFieldDefs(ctx.tables, 'node', dstNodeId).length;
    const newRow: FieldDefRow = {
      id: newDid,
      owner_kind: 'node',
      owner_id: dstNodeId,
      name: d.name,
      kind: d.kind,
      position: pos,
      required: cols.required ?? 0,
      default_value: (cols.default_value as string | null) ?? null,
      min_value: (cols.min_value as string | null) ?? null,
      max_value: (cols.max_value as string | null) ?? null,
      regex: (cols.regex as string | null) ?? null,
      enum_values: (cols.enum_values as string | null) ?? null,
      rollup: (cols.rollup as string | null) ?? null,
      overrides_def_id: null,
      allow_cancelled: cols.allow_cancelled ?? 0,
    };
    ctx.tables.field_def.push(newRow);
    dstDef = fieldDefFromRow(newRow);
  }
  if (valRow) {
    const parsed = fromStorage(d.kind, valRow.value_text, valRow.currency_code);
    validateFieldValue(dstDef, parsed);
    writeFieldValueRow(ctx.tables, dstNodeId, dstDef, parsed);
    ctx.tables.field_value = ctx.tables.field_value.filter(
      (v) => !(v.node_id === srcNodeId && v.field_def_id === d.id),
    );
  }
  if (d.is_adhoc) {
    ctx.tables.field_def = ctx.tables.field_def.filter((x) => x.id !== d.id);
  }
  const now = monotonicUtcNow();
  getNode(ctx.tables, srcNodeId).modified_at = now;
  getNode(ctx.tables, dstNodeId).modified_at = now;
  if (TAG_PARSED_KINDS.has(d.kind)) {
    recomputeParsedTags(ctx.tables, srcNodeId);
    recomputeParsedTags(ctx.tables, dstNodeId);
  }
  return dstDef.id;
}

export function addAdhocFieldToMany(
  ctx: OpContext,
  ids: number[],
  name: string,
  kind: FieldKind,
  value: string | null,
  opts: Record<string, unknown> = {},
): { added: number; skipped: number; tempIds: Record<string, number> } {
  let added = 0;
  let skipped = 0;
  const tempIds: Record<string, number> = {};
  const clean = pyCasefold(pyStrip(name));
  const now = monotonicUtcNow();
  for (const nid of ids) {
    requireLive(ctx.index, nid);
    if (nodeFields(ctx.tables, nid).some((d) => pyCasefold(d.name) === clean)) {
      skipped++;
      continue;
    }
    const did = addFieldDef(ctx, 'node', nid, name, kind, opts);
    tempIds[String(nid)] = did;
    if (value !== null && pyStrip(value) !== '') {
      setFieldValue(ctx, nid, did, value);
    }
    getNode(ctx.tables, nid).modified_at = now;
    added++;
  }
  if (added === 0) {
    throw new Error(`every selected node already has a field named ${JSON.stringify(name)}`);
  }
  return { added, skipped, tempIds };
}

export function deleteAdhocFieldFromMany(
  ctx: OpContext, ids: number[], name: string, deleted?: Map<number, number>,
): number {
  const key = pyCasefold(pyStrip(name));
  let count = 0;
  const now = monotonicUtcNow();
  for (const nid of ids) {
    requireLive(ctx.index, nid);
    for (const d of ownFieldDefs(ctx.tables, 'node', nid)) {
      if (pyCasefold(d.name) === key) {
        deleteFieldDef(ctx, d.id);
        deleted?.set(nid, d.id);
        getNode(ctx.tables, nid).modified_at = now;
        count++;
      }
    }
  }
  if (count === 0) {
    throw new Error(`no selected node has a custom field named ${JSON.stringify(name)}`);
  }
  return count;
}

// ---- Types ------------------------------------------------------------------

/** Match SQLite's built-in ASCII-only `COLLATE NOCASE` used by unique indexes. */
function sqliteNocase(s: string): string {
  return s.replace(/[A-Z]/g, (c) => c.toLowerCase());
}

function checkTypeName(tables: DbTables, name: string, excludeId?: number): string {
  const clean = pyStrip(name);
  if (!clean) throw new Error('type name cannot be empty');
  const key = sqliteNocase(clean);
  const clash = tables.type.find(
    (t) => sqliteNocase(t.name) === key && t.id !== excludeId,
  );
  if (clash) throw new Error(`a type named ${JSON.stringify(clean)} already exists`);
  return clean;
}

export function createType(
  ctx: OpContext,
  name: string,
  parentId = ROOT_TYPE_ID,
  position: number | null = null,
): number {
  const clean = checkTypeName(ctx.tables, name);
  getType(ctx.tables, parentId);
  const tid = ctx.allocId();
  ctx.tables.type.push({
    id: tid,
    parent_id: parentId,
    position: -1,
    name: clean,
    icon: null,
    color: null,
    builtin: 0,
    child_type_id: null,
  });
  attachType(ctx.tables, tid, parentId, position);
  return tid;
}

export function renameType(ctx: OpContext, typeId: number, name: string): void {
  const t = getType(ctx.tables, typeId);
  if (t.builtin) throw new Error('the built-in type cannot be renamed');
  t.name = checkTypeName(ctx.tables, name, typeId);
}

export function setTypeStyle(
  ctx: OpContext,
  typeId: number,
  icon: string | null,
  color: string | null,
  tags: string[],
) {
  const t = getType(ctx.tables, typeId);
  const before = new Set(ownDefaultTags(ctx.tables, typeId));
  const norm = new Set(tags.filter(Boolean).map((x) => normalizeTag(x)));
  const added = [...norm].filter((tag) => !before.has(tag)).sort();
  const removed = [...before].filter((tag) => !norm.has(tag));
  const oldIcon = t.icon;
  const oldColor = t.color;
  t.icon = (icon ? pyStrip(icon) : '') || null;
  t.color = (color ? pyStrip(color) : '') || null;
  const sorted = [...norm].sort();
  if (added.length || removed.length) {
    ctx.tables.type_default_tag = ctx.tables.type_default_tag.filter((r) => r.type_id !== typeId);
    for (const tag of sorted) ctx.tables.type_default_tag.push({ type_id: typeId, tag });
  }
  return {
    ...(oldIcon !== t.icon && { icon: t.icon }),
    ...(oldColor !== t.color && { color: t.color }),
    // Keep the full replacement list for older servers.
    ...((added.length || removed.length) && { tags: sorted, add_tags: added, remove_tags: removed }),
  };
}

export function setTypeChildType(
  ctx: OpContext,
  typeId: number,
  childTypeId: number | null,
): void {
  const t = getType(ctx.tables, typeId);
  if (childTypeId !== null) getType(ctx.tables, childTypeId);
  t.child_type_id = childTypeId;
}

export function moveType(
  ctx: OpContext,
  typeId: number,
  parentId: number,
  position: number | null = null,
): void {
  const t = getType(ctx.tables, typeId);
  if (t.builtin) throw new Error('the built-in type cannot be moved');
  const sub = typeSubtree(ctx.tables, typeId);
  if (sub.includes(parentId)) throw new Error('cannot move a type under itself');
  getType(ctx.tables, parentId);
  const oldParent = t.parent_id;
  if (parentId !== oldParent) {
    const chainNames = new Set(effectiveTypeFields(ctx.tables, parentId).map((d) => pyCasefold(d.name)));
    const clash: string[] = [];
    for (const s of sub) {
      for (const d of ownFieldDefs(ctx.tables, 'type', s)) {
        if (d.overrides_def_id === null && chainNames.has(pyCasefold(d.name))) {
          clash.push(pyCasefold(d.name));
        }
      }
    }
    if (clash.length > 0) {
      throw new Error(`field name conflict: ${[...new Set(clash)].sort(pyCmp).join(', ')}`);
    }
  }
  detachType(ctx.tables, typeId);
  attachType(ctx.tables, typeId, parentId, position);
  if (parentId !== oldParent) {
    for (const s of sub) {
      const inherited = new Set(effectiveTypeFields(ctx.tables, s).map((d) => d.id));
      ctx.tables.field_def = ctx.tables.field_def.filter(
        (d) =>
          !(
            d.owner_kind === 'type' &&
            d.owner_id === s &&
            d.overrides_def_id !== null &&
            !inherited.has(d.overrides_def_id)
          ),
      );
    }
    reconcileTypeSubtree(ctx, typeId, null);
  }
}

export function shiftType(ctx: OpContext, typeId: number, direction: 'up' | 'down'): boolean {
  const t = getType(ctx.tables, typeId);
  if (t.builtin || t.parent_id === null) throw new Error('the built-in type cannot be moved');
  const sibs = childTypes(ctx.tables, t.parent_id).map((s) => s.id);
  const pos = sibs.indexOf(typeId);
  const newPos = direction === 'up' ? pos - 1 : pos + 1;
  if (newPos < 0 || newPos >= sibs.length) return false;
  moveType(ctx, typeId, t.parent_id, newPos);
  return true;
}

export function deleteType(ctx: OpContext, typeId: number): void {
  const t = getType(ctx.tables, typeId);
  if (t.builtin) throw new Error('the built-in type cannot be deleted');
  const parent = t.parent_id!;
  const affectedTypes = typeSubtree(ctx.tables, typeId).slice(1);
  for (const c of childTypes(ctx.tables, typeId)) {
    detachType(ctx.tables, c.id);
    attachType(ctx.tables, c.id, parent, null);
  }
  const now = monotonicUtcNow();
  const affectedNodes = new Set<number>();
  for (const n of ctx.tables.node) {
    if (n.type_id === typeId) {
      n.type_id = parent;
      n.modified_at = now;
      affectedNodes.add(n.id);
    } else if (affectedTypes.includes(n.type_id)) {
      affectedNodes.add(n.id);
    }
  }
  for (const nid of [...affectedNodes].sort((a, b) => a - b)) reconcileFields(ctx, nid, new Set());
  for (const d of ownFieldDefs(ctx.tables, 'type', typeId)) {
    deleteFieldDef(ctx, d.id);
  }
  ctx.tables.type_default_tag = ctx.tables.type_default_tag.filter((r) => r.type_id !== typeId);
  for (const other of ctx.tables.type) {
    if (other.child_type_id === typeId) other.child_type_id = null;
  }
  detachType(ctx.tables, typeId);
  ctx.tables.type = ctx.tables.type.filter((x) => x.id !== typeId);
  for (const nid of affectedNodes) recomputeParsedTags(ctx.tables, nid);
  ctx.index.rebuild(ctx.tables.node);
}

// ---- Bookmarks & Saved Searches ---------------------------------------------

export function setBookmark(
  ctx: OpContext,
  nodeId: number,
  opts?: { letter?: string | null; name?: string | null },
): number {
  const node = getNode(ctx.tables, nodeId);
  const letter = opts?.letter ?? null;
  if (letter !== null) {
    if (letter.length !== 1 || !/^[A-Za-z]$/.test(letter)) {
      throw new Error('bookmark letter must be a single letter');
    }
    ctx.tables.bookmark = ctx.tables.bookmark.filter((b) => b.letter !== letter);
  }
  const bid = ctx.allocId();
  ctx.tables.bookmark.push({
    id: bid,
    letter,
    name: opts?.name || node.name,
    node_id: nodeId,
    position: ctx.tables.bookmark.length,
  });
  return bid;
}

export function renameBookmark(ctx: OpContext, bookmarkId: number, name: string): void {
  const clean = pyStrip(name);
  if (!clean) throw new Error('bookmark name cannot be empty');
  const b = ctx.tables.bookmark.find((x) => x.id === bookmarkId);
  if (!b) throw new Error('bookmark not found');
  b.name = clean;
}

export function setBookmarkLetter(ctx: OpContext, bookmarkId: number, letter: string | null): void {
  const clean = (letter ? pyStrip(letter) : '') || null;
  if (clean !== null && !/^[A-Za-z]$/.test(clean)) {
    throw new Error('bookmark letter must be a single letter');
  }
  const b = ctx.tables.bookmark.find((x) => x.id === bookmarkId);
  if (!b) throw new Error('bookmark not found');
  if (clean !== null) {
    for (const other of ctx.tables.bookmark) {
      if (other.id !== bookmarkId && other.letter === clean) other.letter = null;
    }
  }
  b.letter = clean;
}

export function shiftBookmark(ctx: OpContext, bookmarkId: number, delta: number): boolean {
  const ordered = ctx.tables.bookmark
    .slice()
    .sort((a, b) => a.position - b.position || a.id - b.id);
  const i = ordered.findIndex((b) => b.id === bookmarkId);
  if (i < 0) throw new Error('bookmark not found');
  const j = Math.max(0, Math.min(ordered.length - 1, i + delta));
  if (i === j) return false;
  const [item] = ordered.splice(i, 1);
  ordered.splice(j, 0, item);
  ordered.forEach((b, pos) => {
    b.position = pos;
  });
  return true;
}

export function deleteBookmark(ctx: OpContext, bookmarkId: number): void {
  ctx.tables.bookmark = ctx.tables.bookmark.filter((b) => b.id !== bookmarkId);
}

function validateSearchViewMode(viewMode: string): 'list' | 'tree' {
  if (viewMode !== 'list' && viewMode !== 'tree') {
    throw new Error("saved search view_mode must be 'list' or 'tree'");
  }
  return viewMode;
}

export function saveSearch(
  ctx: OpContext,
  name: string,
  query: string,
  viewMode?: 'list' | 'tree',
): { id: number; hits: number[] } {
  const cleanName = pyStrip(name);
  if (!cleanName) throw new Error('search name cannot be empty');
  const cleanQ = stripQueryPrefix(query);
  if (!cleanQ) throw new Error('query cannot be empty');
  const vm = viewMode !== undefined ? validateSearchViewMode(viewMode) : undefined;
  const hits = runQuery(ctx.tables, cleanQ, { index: ctx.index });
  const existing = ctx.tables.saved_search.find((s) => s.name === cleanName);
  if (existing) {
    existing.query = cleanQ;
    if (vm !== undefined) existing.view_mode = vm;
    return { id: existing.id, hits };
  }
  const sid = ctx.allocId();
  ctx.tables.saved_search.push({
    id: sid,
    name: cleanName,
    query: cleanQ,
    position: ctx.tables.saved_search.length,
    pinned: 0,
    view_mode: vm ?? 'list',
  });
  return { id: sid, hits };
}

/** Pin a saved search as a quick shortcut (synced to all devices). Mirrors ops.set_search_pinned. */
export function setSearchPinned(ctx: OpContext, searchId: number, pinned: boolean): void {
  const row = ctx.tables.saved_search.find((s) => s.id === searchId);
  if (!row) throw new Error(`saved search ${searchId} not found`);
  row.pinned = pinned ? 1 : 0;
}

/** Set whether a pinned saved search opens as a flat 'list' or filtered 'tree'. Mirrors ops.set_search_view_mode. */
export function setSearchViewMode(ctx: OpContext, searchId: number, viewMode: 'list' | 'tree'): void {
  const vm = validateSearchViewMode(viewMode);
  const row = ctx.tables.saved_search.find((s) => s.id === searchId);
  if (!row) throw new Error(`saved search ${searchId} not found`);
  row.view_mode = vm;
}

export function updateSavedSearch(
  ctx: OpContext,
  searchId: number,
  name: string,
  query: string,
): void {
  const row = ctx.tables.saved_search.find((s) => s.id === searchId);
  if (!row) throw new Error('saved search not found');
  const cleanName = pyStrip(name) || row.name;
  const cleanQ = stripQueryPrefix(query);
  if (!cleanQ) throw new Error('query cannot be empty');
  runQuery(ctx.tables, cleanQ, { index: ctx.index });
  const clash = ctx.tables.saved_search.find((s) => s.name === cleanName && s.id !== searchId);
  if (clash) throw new Error(`a saved search named ${JSON.stringify(cleanName)} exists`);
  row.name = cleanName;
  row.query = cleanQ;
}

export function shiftSavedSearch(ctx: OpContext, searchId: number, delta: number): boolean {
  const ordered = ctx.tables.saved_search
    .slice()
    .sort((a, b) => a.position - b.position || a.id - b.id);
  const i = ordered.findIndex((s) => s.id === searchId);
  if (i < 0) throw new Error('saved search not found');
  const j = Math.max(0, Math.min(ordered.length - 1, i + delta));
  if (i === j) return false;
  const [item] = ordered.splice(i, 1);
  ordered.splice(j, 0, item);
  ordered.forEach((s, pos) => {
    s.position = pos;
  });
  return true;
}

export function deleteSavedSearch(ctx: OpContext, searchId: number): void {
  ctx.tables.saved_search = ctx.tables.saved_search.filter((s) => s.id !== searchId);
}

function validateVoiceName(raw: string): string {
  const name = pyStrip(raw);
  if (!name) throw new Error('voice readout name cannot be empty');
  if (name.includes('/')) throw new Error("voice readout name cannot contain '/'");
  return name;
}

function validateVoiceQuery(raw: string): string {
  const cleanQ = stripQueryPrefix(raw);
  if (!cleanQ) throw new Error('voice readout query cannot be empty');
  parseQuery(expandDateTemplates(cleanQ));
  return cleanQ;
}

function validateMaxWords(maxWords: number): number {
  if (!Number.isInteger(maxWords) || maxWords < 0) {
    throw new Error('max_words must be a non-negative integer (0 = all words)');
  }
  return maxWords;
}

export function saveVoiceReadout(
  ctx: OpContext,
  name: string,
  query: string,
  maxWords = 10,
  skipTags = false,
): { id: number } {
  const cleanName = validateVoiceName(name);
  const cleanQ = validateVoiceQuery(query);
  const mw = validateMaxWords(maxWords);
  const st = skipTags ? 1 : 0;
  ctx.tables.voice_readout ??= [];
  const key = sqliteNocase(cleanName);
  const existing = ctx.tables.voice_readout.find((v) => sqliteNocase(v.name) === key);
  if (existing) {
    existing.name = cleanName;
    existing.query = cleanQ;
    existing.max_words = mw;
    existing.skip_tags = st;
    return { id: existing.id };
  }
  const vid = ctx.allocId();
  ctx.tables.voice_readout.push({
    id: vid,
    name: cleanName,
    query: cleanQ,
    max_words: mw,
    position: ctx.tables.voice_readout.length,
    skip_tags: st,
    pinned: 0,
  });
  return { id: vid };
}

export function updateVoiceReadout(
  ctx: OpContext,
  readoutId: number,
  name: string,
  query: string,
  maxWords: number,
  skipTags?: boolean,
): void {
  ctx.tables.voice_readout ??= [];
  const row = ctx.tables.voice_readout.find((v) => v.id === readoutId);
  if (!row) throw new Error(`voice readout ${readoutId} not found`);
  const cleanName = validateVoiceName(name);
  const cleanQ = validateVoiceQuery(query);
  const mw = validateMaxWords(maxWords);
  const key = sqliteNocase(cleanName);
  const clash = ctx.tables.voice_readout.find((v) => sqliteNocase(v.name) === key && v.id !== readoutId);
  if (clash) throw new Error(`a voice readout named ${JSON.stringify(cleanName)} exists`);
  row.name = cleanName;
  row.query = cleanQ;
  row.max_words = mw;
  if (skipTags !== undefined) row.skip_tags = skipTags ? 1 : 0;
}

export function shiftVoiceReadout(ctx: OpContext, readoutId: number, delta: number): boolean {
  ctx.tables.voice_readout ??= [];
  const ordered = ctx.tables.voice_readout
    .slice()
    .sort((a, b) => a.position - b.position || a.id - b.id);
  const i = ordered.findIndex((v) => v.id === readoutId);
  if (i < 0) throw new Error(`voice readout ${readoutId} not found`);
  const j = Math.max(0, Math.min(ordered.length - 1, i + delta));
  if (i === j) return false;
  const [item] = ordered.splice(i, 1);
  ordered.splice(j, 0, item);
  ordered.forEach((v, pos) => {
    v.position = pos;
  });
  return true;
}

export function setVoiceReadoutPinned(ctx: OpContext, readoutId: number, pinned: boolean): void {
  const row = (ctx.tables.voice_readout ?? []).find((v) => v.id === readoutId);
  if (!row) throw new Error(`voice readout ${readoutId} not found`);
  row.pinned = pinned ? 1 : 0;
}

export function deleteVoiceReadout(ctx: OpContext, readoutId: number): void {
  ctx.tables.voice_readout = (ctx.tables.voice_readout ?? []).filter((v) => v.id !== readoutId);
}

// ---- Context / Batch Planner -----------------------------------------------

function validatePlannerContextName(name: string): string {
  const clean = pyStrip(name);
  if (!clean) throw new Error('context name cannot be empty');
  return clean;
}

function validatePlannerProfileName(name: string): string {
  const clean = pyStrip(name);
  if (!clean) throw new Error('profile name cannot be empty');
  return clean;
}

function ensurePlannerProfile(ctx: OpContext, profileId: number): number {
  const pid = Math.trunc(profileId);
  ctx.tables.planner_profile ??= [];
  if (!ctx.tables.planner_profile.some((p) => p.id === pid)) {
    if (pid === 1 && ctx.tables.planner_profile.length === 0) {
      ctx.tables.planner_profile.push({ id: 1, name: 'Default', position: 0 });
    } else {
      throw new Error(`planner profile ${pid} not found`);
    }
  }
  return pid;
}

function plannerStateKeyLocal(kind: 'config' | 'session', profileId: number): string {
  return `${kind}:${Math.trunc(profileId)}`;
}

export function createPlannerProfile(ctx: OpContext, name: string): { id: number; name: string } {
  const cleanName = validatePlannerProfileName(name);
  ctx.tables.planner_profile ??= [];
  if (ctx.tables.planner_profile.length === 0) {
    ensurePlannerProfile(ctx, 1);
  }
  const key = sqliteNocase(cleanName);
  if (ctx.tables.planner_profile.some((p) => sqliteNocase(p.name) === key)) {
    throw new Error(`a planner profile named ${JSON.stringify(cleanName)} exists`);
  }
  const pid = ctx.allocId();
  ctx.tables.planner_profile.push({
    id: pid,
    name: cleanName,
    position: ctx.tables.planner_profile.length,
  });
  return { id: pid, name: cleanName };
}

export function renamePlannerProfile(ctx: OpContext, profileId: number, name: string): string {
  const cleanName = validatePlannerProfileName(name);
  ctx.tables.planner_profile ??= [];
  if (profileId === 1 && ctx.tables.planner_profile.length === 0) {
    ensurePlannerProfile(ctx, 1);
  }
  const row = ctx.tables.planner_profile.find((p) => p.id === profileId);
  if (!row) throw new Error(`planner profile ${profileId} not found`);
  const key = sqliteNocase(cleanName);
  const clash = ctx.tables.planner_profile.find((p) => sqliteNocase(p.name) === key && p.id !== profileId);
  if (clash) throw new Error(`a planner profile named ${JSON.stringify(cleanName)} exists`);
  row.name = cleanName;
  return cleanName;
}

export function deletePlannerProfile(ctx: OpContext, profileId: number): void {
  ctx.tables.planner_profile ??= [];
  if (!ctx.tables.planner_profile.some((p) => p.id === profileId)) {
    throw new Error(`planner profile ${profileId} not found`);
  }
  if (ctx.tables.planner_profile.length <= 1) {
    throw new Error('cannot delete the last planner profile');
  }
  ctx.tables.planner_context = (ctx.tables.planner_context ?? []).filter(
    (c) => (c.profile_id ?? 1) !== profileId,
  );
  const dropKeys = new Set<string>([
    plannerStateKeyLocal('config', profileId),
    plannerStateKeyLocal('session', profileId),
  ]);
  if (profileId === 1) {
    dropKeys.add('config');
    dropKeys.add('session');
  }
  ctx.tables.planner_state = (ctx.tables.planner_state ?? []).filter((r) => !dropKeys.has(r.key));
  ctx.tables.planner_profile = ctx.tables.planner_profile.filter((p) => p.id !== profileId);
}

function validatePlannerCost(cost: number): number {
  if (typeof cost !== 'number' || !Number.isFinite(cost) || cost <= 0) {
    throw new Error('context cost must be a positive number');
  }
  return cost;
}

function normalizePlannerTagsLocal(raw: unknown): string[] {
  let parts: string[] = [];
  if (typeof raw === 'string') {
    parts = pyStrip(raw).split(new RegExp(`[${PY_WS},]+`, 'u'));
  } else if (Array.isArray(raw)) {
    parts = raw.map((x) => String(x));
  } else {
    return [];
  }
  const seen = new Set<string>();
  const out: string[] = [];
  for (const p of parts) {
    const tr = pyStrip(p);
    if (!tr) continue;
    try {
      const nt = normalizeTag(tr);
      if (!seen.has(nt)) {
        seen.add(nt);
        out.push(nt);
      }
    } catch {
      // ignore invalid tags
    }
  }
  return out;
}

export function savePlannerContext(
  ctx: OpContext,
  name: string,
  tags: unknown,
  cost = 1.0,
  pinned = false,
  profileId = 1,
): { id: number; tags: string[]; cost: number; profileId: number } {
  const cleanName = validatePlannerContextName(name);
  const normTags = normalizePlannerTagsLocal(tags);
  const cleanCost = validatePlannerCost(cost);
  const pin = pinned ? 1 : 0;
  const tagsJson = JSON.stringify(normTags);
  const pid = ensurePlannerProfile(ctx, profileId);
  ctx.tables.planner_context ??= [];
  const key = sqliteNocase(cleanName);
  const existing = ctx.tables.planner_context.find(
    (c) => (c.profile_id ?? 1) === pid && sqliteNocase(c.name) === key,
  );
  if (existing) {
    existing.name = cleanName;
    existing.tags = tagsJson;
    existing.cost = cleanCost;
    existing.pinned = pin;
    return { id: existing.id, tags: normTags, cost: cleanCost, profileId: pid };
  }
  const cid = ctx.allocId();
  const pos = ctx.tables.planner_context.filter((c) => (c.profile_id ?? 1) === pid).length;
  ctx.tables.planner_context.push({
    id: cid,
    profile_id: pid,
    name: cleanName,
    tags: tagsJson,
    cost: cleanCost,
    position: pos,
    pinned: pin,
  });
  return { id: cid, tags: normTags, cost: cleanCost, profileId: pid };
}

export function updatePlannerContext(
  ctx: OpContext,
  contextId: number,
  updates: { name?: string; tags?: unknown; cost?: number; pinned?: boolean },
): { name: string; tags: string[]; cost: number; pinned: boolean } {
  ctx.tables.planner_context ??= [];
  const row = ctx.tables.planner_context.find((c) => c.id === contextId);
  if (!row) throw new Error(`planner context ${contextId} not found`);
  const pid = row.profile_id ?? 1;
  const newName = updates.name !== undefined ? validatePlannerContextName(updates.name) : row.name;
  let normTags: string[];
  if (updates.tags !== undefined) {
    normTags = normalizePlannerTagsLocal(updates.tags);
  } else {
    try {
      normTags = normalizePlannerTagsLocal(JSON.parse(row.tags || '[]'));
    } catch {
      normTags = [];
    }
  }
  const newCost = updates.cost !== undefined ? validatePlannerCost(updates.cost) : row.cost;
  const newPin = updates.pinned !== undefined ? (updates.pinned ? 1 : 0) : row.pinned;
  const key = sqliteNocase(newName);
  const clash = ctx.tables.planner_context.find(
    (c) => (c.profile_id ?? 1) === pid && sqliteNocase(c.name) === key && c.id !== contextId,
  );
  if (clash) throw new Error(`a planner context named ${JSON.stringify(newName)} exists`);
  row.name = newName;
  row.tags = JSON.stringify(normTags);
  row.cost = newCost;
  row.pinned = newPin;
  return { name: newName, tags: normTags, cost: newCost, pinned: Boolean(newPin) };
}

export function shiftPlannerContext(ctx: OpContext, contextId: number, delta: number): boolean {
  ctx.tables.planner_context ??= [];
  const target = ctx.tables.planner_context.find((c) => c.id === contextId);
  if (!target) throw new Error(`planner context ${contextId} not found`);
  const pid = target.profile_id ?? 1;
  const ordered = ctx.tables.planner_context
    .filter((c) => (c.profile_id ?? 1) === pid)
    .sort((a, b) => a.position - b.position || a.id - b.id);
  const i = ordered.findIndex((c) => c.id === contextId);
  if (i < 0) throw new Error(`planner context ${contextId} not found`);
  const j = Math.max(0, Math.min(ordered.length - 1, i + delta));
  if (i === j) return false;
  const [item] = ordered.splice(i, 1);
  ordered.splice(j, 0, item);
  ordered.forEach((c, pos) => {
    c.position = pos;
  });
  return true;
}

export function setPlannerContextPinned(ctx: OpContext, contextId: number, pinned: boolean): void {
  const row = (ctx.tables.planner_context ?? []).find((c) => c.id === contextId);
  if (!row) throw new Error(`planner context ${contextId} not found`);
  row.pinned = pinned ? 1 : 0;
}

export function deletePlannerContext(ctx: OpContext, contextId: number): void {
  ctx.tables.planner_context = (ctx.tables.planner_context ?? []).filter((c) => c.id !== contextId);
}

function stableJsonStringify(obj: unknown): string {
  if (obj === null || typeof obj !== 'object') return JSON.stringify(obj);
  if (Array.isArray(obj)) return '[' + obj.map(stableJsonStringify).join(',') + ']';
  const rec = obj as Record<string, unknown>;
  const keys = Object.keys(rec).sort(pyCmp);
  return '{' + keys.map((k) => `${JSON.stringify(k)}:${stableJsonStringify(rec[k])}`).join(',') + '}';
}

export function setPlannerState(
  ctx: OpContext,
  kind: 'config' | 'session',
  value: Record<string, unknown>,
  profileId = 1,
): void {
  const pid = ensurePlannerProfile(ctx, profileId);
  const key = plannerStateKeyLocal(kind, pid);
  ctx.tables.planner_state ??= [];
  const valueJson = stableJsonStringify(value);
  const existing = ctx.tables.planner_state.find((r) => r.key === key);
  if (existing) {
    existing.value_json = valueJson;
  } else {
    ctx.tables.planner_state.push({ key, value_json: valueJson });
  }
}

export function updateSheet(ctx: OpContext, nodeId: number, defId: number, sheetJson: string): void {
  const def = nodeFields(ctx.tables, nodeId).find((d) => d.id === defId);
  if (!def) throw new Error('field does not belong to this node');
  if (def.kind !== 'spreadsheet') throw new Error('field is not a spreadsheet');
  const sheet = Sheet.loads(sheetJson);
  const hasVal = ctx.tables.field_value.some((v) => v.node_id === nodeId && v.field_def_id === def.id);
  if (!hasVal && Object.keys(sheet.cells).length === 0 && Object.keys(sheet.colWidths).length === 0) return;
  setFieldValue(ctx, nodeId, defId, sheet.dumps());
}
