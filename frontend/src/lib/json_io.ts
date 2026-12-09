/**
 * Full-fidelity JSON export & import for offline cached and standalone
 * browser-only IndexedDB databases, matching `src/treenode/io/json_io.py`
 * (`format: "treenode", version: 1`).
 */

import {
  ALL_KINDS,
  checkFieldOptions,
  fieldDefFromRow,
  OPTION_KEYS,
  parseFieldValue,
  TAG_PARSED_KINDS,
  toStorage,
  validateFieldValue,
  type ParsedFieldDef,
} from './domain/fields';
import { pyCasefold, pyCmp, pyStrip } from './domain/pystr';
import { Sheet } from './domain/sheet';
import { normalizeTag, parseTags } from './domain/tags';
import { effectiveTypeFields, ownFieldDefs } from './domain/typesys';
import { NodeIndex } from './index';
import {
  configToDict,
  loadPlannerProfiles,
  normalizeConfig,
  normalizeContextTags,
  plannerStateKey,
  sanitizeCost,
  stableJsonStringify,
} from './domain/planner';
import { monotonicUtcNow } from './lww';
import {
  emptyTables,
  ROOT_TYPE_ID,
  type DbTables,
  type FieldDefRow,
  type FieldKind,
  type FieldValueRow,
  type NodeRow,
  type TypeRow,
} from './types';

export interface TreenodeJsonDoc {
  format: 'treenode';
  version: number;
  types: Record<string, unknown>[];
  nodes: Record<string, unknown>[];
  bookmarks: Record<string, unknown>[];
  saved_searches?: Record<string, unknown>[];
  voice_readouts?: Record<string, unknown>[];
  planner_profiles?: Record<string, unknown>[];
  planner_contexts?: Record<string, unknown>[];
  planner_config?: Record<string, unknown>;
}

const VALID_KINDS = new Set<string>(ALL_KINDS);
const ISO_UTC_DT_RE = /^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?Z$/;
const LONE_SURROGATE_RE = /[\uD800-\uDBFF](?![\uDC00-\uDFFF])|(?<![\uD800-\uDBFF])[\uDC00-\uDFFF]/;

function validateParsedJson(root: unknown): void {
  const stack: unknown[] = [root];
  while (stack.length > 0) {
    const cur = stack.pop();
    if (typeof cur === 'string') {
      if (LONE_SURROGATE_RE.test(cur)) {
        throw new Error('JSON contains invalid lone UTF-16 surrogate');
      }
    } else if (typeof cur === 'number') {
      if (!Number.isFinite(cur)) {
        throw new Error('non-finite JSON number not allowed');
      }
    } else if (Array.isArray(cur)) {
      for (let i = 0; i < cur.length; i++) stack.push(cur[i]);
    } else if (cur !== null && typeof cur === 'object') {
      for (const k of Object.keys(cur as Record<string, unknown>)) {
        stack.push(k);
        stack.push((cur as Record<string, unknown>)[k]);
      }
    }
  }
}

function isPlainObject(v: unknown): v is Record<string, unknown> {
  return typeof v === 'object' && v !== null && !Array.isArray(v);
}

function optEqual(a: unknown, b: unknown): boolean {
  if (a === b) return true;
  if (Array.isArray(a) && Array.isArray(b)) {
    return a.length === b.length && a.every((x, i) => x === b[i]);
  }
  return false;
}

function optsOf(d: ParsedFieldDef): Record<string, unknown> {
  const out: Record<string, unknown> = {};
  for (const k of OPTION_KEYS) {
    const v = d[k];
    if (k === 'required' || k === 'allow_cancelled') {
      if (v) out[k] = true;
    } else if (v !== null && v !== undefined) {
      out[k] = v;
    }
  }
  return out;
}

function overrideOptsOf(
  d: ParsedFieldDef,
  base: ParsedFieldDef | undefined,
  parentEff: ParsedFieldDef | undefined,
): Record<string, unknown> {
  const out: Record<string, unknown> = {};
  for (const k of OPTION_KEYS) {
    const v = d[k];
    const diffBase = base !== undefined && !optEqual(v, base[k]);
    const diffParent = parentEff !== undefined && !optEqual(v, parentEff[k]);
    if (k === 'required' || k === 'allow_cancelled') {
      if (v || diffBase || diffParent) out[k] = Boolean(v);
    } else if ((v !== null && v !== undefined) || diffBase || diffParent) {
      out[k] = v ?? null;
    }
  }
  return out;
}

function pythonFloatRepr(n: number): string {
  if (Object.is(n, -0)) return '-0.0';
  if (n === 0) return '0.0';
  const abs = Math.abs(n);
  if (abs < 1e-4 || abs >= 1e16) {
    const exp = n.toExponential();
    // Python always uses at least 2 digits in exponents (e-05, e+16)
    return exp.replace(/e([+-])(\d)$/, 'e$10$2');
  }
  const s = String(n);
  if (!s.includes('.') && !s.includes('e') && !s.includes('E')) {
    return `${s}.0`;
  }
  return s;
}

function uniqueAdhocName(base: string, taken: Set<string>): string {
  let n = 1;
  while (true) {
    const cand = n === 1 ? `${base} (old)` : `${base} (old ${n})`;
    if (!taken.has(pyCasefold(cand))) return cand;
    n += 1;
  }
}

function neededTypeIds(
  tables: DbTables,
  nodeById: Map<number, NodeRow>,
  exported: Set<number>,
): Set<number> {
  const allById = new Map<number, TypeRow>(tables.type.map((t) => [t.id, t]));
  const needed = new Set<number>();
  const stack: number[] = [];
  for (const nid of exported) {
    const row = nodeById.get(nid);
    if (row) stack.push(row.type_id);
  }
  while (stack.length > 0) {
    const tid = stack.pop()!;
    if (needed.has(tid)) continue;
    const t = allById.get(tid);
    if (!t) continue;
    needed.add(tid);
    if (t.parent_id !== null) stack.push(t.parent_id);
    if (t.child_type_id !== null) stack.push(t.child_type_id);
  }
  return needed;
}

export function exportTablesToJson(tables: DbTables, roots?: number[] | null): string {
  const index = new NodeIndex(tables.node);
  const typeById = new Map<number, TypeRow>(tables.type.map((t) => [t.id, t]));
  const nodeById = new Map<number, NodeRow>(tables.node.map((n) => [n.id, n]));

  const isSubtree = roots !== undefined && roots !== null;
  const rootIds = isSubtree ? index.topmost(roots.filter((r) => index.isLive(r))) : index.roots();

  const valsByNodeDef = new Map<number, Map<number, FieldValueRow>>();
  for (const v of tables.field_value) {
    let m = valsByNodeDef.get(v.node_id);
    if (!m) {
      m = new Map<number, FieldValueRow>();
      valsByNodeDef.set(v.node_id, m);
    }
    m.set(v.field_def_id, v);
  }

  const manualTagsByNode = new Map<number, string[]>();
  for (const r of tables.node_tag) {
    if (r.source === 'manual') {
      let arr = manualTagsByNode.get(r.node_id);
      if (!arr) {
        arr = [];
        manualTagsByNode.set(r.node_id, arr);
      }
      arr.push(r.tag);
    }
  }

  const typeFieldsCache = new Map<number, ParsedFieldDef[]>();
  const getEffTypeFields = (tid: number): ParsedFieldDef[] => {
    let f = typeFieldsCache.get(tid);
    if (!f) {
      f = effectiveTypeFields(tables, tid);
      typeFieldsCache.set(tid, f);
    }
    return f;
  };

  const adhocByNode = new Map<number, ParsedFieldDef[]>();
  for (const r of tables.field_def) {
    if (r.owner_kind === 'node') {
      let arr = adhocByNode.get(r.owner_id);
      if (!arr) {
        arr = [];
        adhocByNode.set(r.owner_id, arr);
      }
      arr.push(fieldDefFromRow(r));
    }
  }
  for (const arr of adhocByNode.values()) {
    arr.sort((a, b) => a.position - b.position || a.id - b.id);
  }

  const exportedIds = new Set<number>();
  const packOneNode = (nid: number): Record<string, unknown> => {
    exportedIds.add(nid);
    const row = nodeById.get(nid)!;
    const valMap = valsByNodeDef.get(nid);
    const typeDefs = getEffTypeFields(row.type_id);
    const adhocDefs = adhocByNode.get(nid);
    const fields: Record<string, unknown>[] = [];
    if (valMap) {
      const pushDef = (d: ParsedFieldDef) => {
        const fv = valMap.get(d.id);
        if (!fv) return;
        const val =
          d.kind === 'currency' && fv.currency_code
            ? `${fv.value_text} ${fv.currency_code}`
            : fv.value_text;
        const f: Record<string, unknown> = { name: d.name, kind: d.kind, value: val };
        if (d.is_adhoc) {
          f.adhoc = true;
          Object.assign(f, optsOf(d));
        }
        fields.push(f);
      };
      for (const d of typeDefs) pushDef(d);
      if (adhocDefs) {
        for (const d of adhocDefs) pushDef(d);
      }
    }
    const rawTags = manualTagsByNode.get(nid);
    const tags = rawTags ? rawTags.slice().sort(pyCmp) : [];
    return {
      ref: nid,
      name: row.name,
      type: typeById.get(row.type_id)?.name ?? 'Node',
      notes: row.notes,
      tags,
      ...(row.favourite ? { favourite: true } : {}),
      expanded: Boolean(row.expanded),
      created_at: row.created_at,
      modified_at: row.modified_at,
      fields,
      children: [],
    };
  };

  // Iterative pre-order tree construction (handles arbitrarily deep trees without stack overflow)
  const nodesOut: Record<string, unknown>[] = [];
  const packStack: { nid: number; target: Record<string, unknown>[] }[] = [];
  for (let i = rootIds.length - 1; i >= 0; i--) {
    packStack.push({ nid: rootIds[i], target: nodesOut });
  }
  while (packStack.length > 0) {
    const { nid, target } = packStack.pop()!;
    const obj = packOneNode(nid);
    target.push(obj);
    const kids = index.children(nid);
    const childArr = obj.children as Record<string, unknown>[];
    for (let i = kids.length - 1; i >= 0; i--) {
      packStack.push({ nid: kids[i], target: childArr });
    }
  }
  const needed = isSubtree ? neededTypeIds(tables, nodeById, exportedIds) : null;

  const allTypeDefsById = new Map<number, ParsedFieldDef>();
  for (const r of tables.field_def) {
    if (r.owner_kind === 'type') allTypeDefsById.set(r.id, fieldDefFromRow(r));
  }
  const parentEffCache = new Map<number, Map<number, ParsedFieldDef>>();
  const getParentEff = (parentId: number | null): Map<number, ParsedFieldDef> => {
    if (parentId === null) return new Map();
    let m = parentEffCache.get(parentId);
    if (!m) {
      m = new Map(effectiveTypeFields(tables, parentId).map((d) => [d.id, d]));
      parentEffCache.set(parentId, m);
    }
    return m;
  };

  // Pre-order types (indexed by parent for O(T))
  const typesByParent = new Map<number | null, TypeRow[]>();
  for (const t of tables.type) {
    let arr = typesByParent.get(t.parent_id);
    if (!arr) {
      arr = [];
      typesByParent.set(t.parent_id, arr);
    }
    arr.push(t);
  }
  for (const arr of typesByParent.values()) {
    arr.sort((a, b) => a.position - b.position || a.id - b.id);
  }
  const defaultTagsByType = new Map<number, string[]>();
  for (const r of tables.type_default_tag) {
    let arr = defaultTagsByType.get(r.type_id);
    if (!arr) {
      arr = [];
      defaultTagsByType.set(r.type_id, arr);
    }
    arr.push(r.tag);
  }

  const types: Record<string, unknown>[] = [];
  const tStack = (typesByParent.get(null) ?? []).slice().reverse();
  while (tStack.length > 0) {
    const t = tStack.pop()!;
    const tKids = typesByParent.get(t.id);
    if (tKids) {
      for (let i = tKids.length - 1; i >= 0; i--) tStack.push(tKids[i]);
    }
    if (t.builtin) continue;
    if (needed !== null && !needed.has(t.id)) continue;
    const own = ownFieldDefs(tables, 'type', t.id);
    const hasOverrides = own.some((d) => d.overrides_def_id !== null);
    const peff = hasOverrides ? getParentEff(t.parent_id) : new Map<number, ParsedFieldDef>();
    const defaultTags = (defaultTagsByType.get(t.id) ?? []).slice().sort(pyCmp);
    types.push({
      name: t.name,
      parent: t.parent_id ? typeById.get(t.parent_id)?.name ?? null : null,
      icon: t.icon,
      color: t.color,
      child_type: t.child_type_id ? typeById.get(t.child_type_id)?.name ?? null : null,
      default_tags: defaultTags,
      fields: own
        .filter((d) => d.overrides_def_id === null)
        .map((d) => ({ name: d.name, kind: d.kind, ...optsOf(d) })),
      overrides: own
        .filter((d) => d.overrides_def_id !== null)
        .map((d) => ({
          field: d.name,
          ...overrideOptsOf(
            d,
            allTypeDefsById.get(d.overrides_def_id!),
            peff.get(d.overrides_def_id!),
          ),
        }))
        .filter((ov) => Object.keys(ov).length > 1)
        .sort((a, b) => pyCmp(a.field, b.field)),
    });
  }

  const doc: TreenodeJsonDoc = {
    format: 'treenode',
    version: 1,
    types,
    nodes: nodesOut,
    bookmarks: tables.bookmark
      .slice()
      .sort((a, b) => a.position - b.position || a.id - b.id)
      .filter((b) => exportedIds.has(b.node_id))
      .map((b) => ({ letter: b.letter, name: b.name, node: b.node_id })),
  };
  if (!isSubtree) {
    doc.saved_searches = tables.saved_search
      .slice()
      .sort((a, b) => a.position - b.position || a.id - b.id)
      .map((s) => ({
        name: s.name,
        query: s.query,
        ...(s.pinned ? { pinned: true } : {}),
        ...(s.view_mode === 'tree' ? { view_mode: 'tree' } : {}),
      }));
    const vr = tables.voice_readout ?? [];
    if (vr.length > 0) {
      doc.voice_readouts = vr
        .slice()
        .sort((a, b) => a.position - b.position || a.id - b.id)
        .map((v) => ({
          name: v.name,
          query: v.query,
          max_words: v.max_words,
          ...(v.skip_tags ? { skip_tags: true } : {}),
          ...(v.pinned ? { pinned: true } : {}),
        }));
    }
    const profiles = loadPlannerProfiles(tables);
    const singleDefault =
      profiles.length === 1 && profiles[0].id === 1 && pyCasefold(profiles[0].name) === 'default';
    const packCtx = (c: (typeof tables.planner_context)[number]) => {
      let rawTags: unknown = [];
      try {
        rawTags = JSON.parse(c.tags || '[]');
      } catch {
        rawTags = [];
      }
      const cost = sanitizeCost(c.cost);
      return {
        name: c.name,
        tags: normalizeContextTags(rawTags),
        ...(cost !== 1.0 ? { cost } : {}),
        ...(c.pinned ? { pinned: true } : {}),
      };
    };
    const loadRawCfg = (pid: number): Record<string, unknown> | undefined => {
      const skey = plannerStateKey('config', pid);
      const row =
        (tables.planner_state ?? []).find((r) => r.key === skey) ??
        (pid === 1 ? (tables.planner_state ?? []).find((r) => r.key === 'config') : undefined);
      if (!row) return undefined;
      try {
        const parsed = JSON.parse(row.value_json);
        if (isPlainObject(parsed)) {
          return configToDict(normalizeConfig(parsed)) as unknown as Record<string, unknown>;
        }
      } catch {
        // ignore malformed stored config
      }
      return undefined;
    };
    if (singleDefault) {
      const pcs = (tables.planner_context ?? []).filter((c) => (c.profile_id ?? 1) === 1);
      if (pcs.length > 0) {
        doc.planner_contexts = pcs
          .slice()
          .sort((a, b) => a.position - b.position || a.id - b.id)
          .map(packCtx);
      }
      const cfg = loadRawCfg(1);
      if (cfg) doc.planner_config = cfg;
    } else {
      doc.planner_profiles = profiles.map((prof) => {
        const pcs = (tables.planner_context ?? [])
          .filter((c) => (c.profile_id ?? 1) === prof.id)
          .slice()
          .sort((a, b) => a.position - b.position || a.id - b.id)
          .map(packCtx);
        const cfg = loadRawCfg(prof.id);
        return {
          name: prof.name,
          contexts: pcs,
          ...(cfg ? { config: cfg } : {}),
        };
      });
    }
  }
  return JSON.stringify(doc, null, 2) + '\n';
}

function checkOptStr(val: unknown, label: string): string | null {
  if (val === undefined || val === null) return null;
  if (typeof val !== 'string') throw new Error(`${label} must be a string`);
  return val;
}

function checkStrList(val: unknown, label: string): string[] {
  if (val === undefined || val === null) return [];
  if (!Array.isArray(val) || !val.every((x) => typeof x === 'string')) {
    throw new Error(`${label} must be a list of strings`);
  }
  return val as string[];
}

function checkOptList(val: unknown, label: string): unknown[] {
  if (val === undefined || val === null) return [];
  if (!Array.isArray(val)) throw new Error(`${label} must be a list`);
  return val;
}

function extractFieldOpts(raw: Record<string, unknown>, base?: FieldDefRow): {
  required: number;
  default_value: string | null;
  min_value: string | null;
  max_value: string | null;
  regex: string | null;
  enum_values: string | null;
  rollup: string | null;
  allow_cancelled: number;
  parsedOpts: Record<string, unknown>;
} {
  const parsed: Record<string, unknown> = base
    ? {
        required: Boolean(base.required),
        default_value: base.default_value,
        min_value: base.min_value,
        max_value: base.max_value,
        regex: base.regex,
        enum_values: base.enum_values ? JSON.parse(base.enum_values) : null,
        rollup: base.rollup,
        allow_cancelled: Boolean(base.allow_cancelled),
      }
    : {
        required: false,
        default_value: null,
        min_value: null,
        max_value: null,
        regex: null,
        enum_values: null,
        rollup: null,
        allow_cancelled: false,
      };

  for (const k of OPTION_KEYS) {
    if (!(k in raw)) continue;
    const v = raw[k];
    if (k === 'required' || k === 'allow_cancelled') {
      parsed[k] = Boolean(v);
    } else if (k === 'enum_values') {
      if (v === null) {
        parsed[k] = null;
      } else if (Array.isArray(v) && v.every((x) => typeof x === 'string')) {
        parsed[k] = v;
      } else {
        throw new Error('enum_values must be a list of strings');
      }
    } else {
      if (v === null) {
        parsed[k] = null;
      } else if (typeof v === 'string') {
        parsed[k] = v;
      } else {
        throw new Error(`${k} must be a string or null`);
      }
    }
  }

  return {
    required: parsed.required ? 1 : 0,
    default_value: parsed.default_value as string | null,
    min_value: parsed.min_value as string | null,
    max_value: parsed.max_value as string | null,
    regex: parsed.regex as string | null,
    enum_values: parsed.enum_values !== null ? JSON.stringify(parsed.enum_values) : null,
    rollup: parsed.rollup as string | null,
    allow_cancelled: parsed.allow_cancelled ? 1 : 0,
    parsedOpts: parsed,
  };
}

function validateAndCanonicalizeDefOptions(
  kind: FieldKind,
  opts: ReturnType<typeof extractFieldOpts>,
): void {
  checkFieldOptions(kind, opts.parsedOpts);
  if (opts.default_value !== null) {
    const val = parseFieldValue(kind, opts.default_value);
    const probe: ParsedFieldDef = {
      id: 0,
      owner_kind: 'type',
      owner_id: 0,
      name: 'default',
      kind,
      position: 0,
      required: false,
      default_value: null,
      min_value: opts.min_value,
      max_value: opts.max_value,
      regex: opts.regex,
      enum_values: opts.parsedOpts.enum_values as string[] | null,
      rollup: opts.rollup,
      overrides_def_id: null,
      allow_cancelled: Boolean(opts.allow_cancelled),
      is_adhoc: false,
    };
    validateFieldValue(probe, val);
  }
}

/** Import a treenode JSON export string into a fresh DbTables + nextId. */
export function importJsonToTables(text: string): { tables: DbTables; nextId: number } {
  const cleaned = text.startsWith('\ufeff') ? text.slice(1) : text;
  let parsed: unknown;
  try {
    parsed = JSON.parse(cleaned);
  } catch (e) {
    throw new Error(`Invalid JSON: ${(e as Error).message}`);
  }
  validateParsedJson(parsed);
  if (!isPlainObject(parsed) || parsed.format !== 'treenode') {
    throw new Error('Not a treenode JSON export');
  }
  const doc = parsed;
  if ('version' in doc) {
    const ver = doc.version;
    if (typeof ver !== 'number' || !Number.isInteger(ver) || ver < 0) {
      throw new Error('Invalid JSON export version');
    }
    if (ver > 1) {
      throw new Error('JSON export is from a newer version');
    }
  }

  for (const key of ['types', 'nodes', 'bookmarks', 'saved_searches', 'voice_readouts', 'planner_contexts', 'planner_profiles'] as const) {
    if (key in doc && doc[key] !== null && doc[key] !== undefined && !Array.isArray(doc[key])) {
      throw new Error(`JSON export '${key}' must be a list`);
    }
  }
  if ('planner_config' in doc && doc.planner_config !== null && doc.planner_config !== undefined && !isPlainObject(doc.planner_config)) {
    throw new Error("JSON export 'planner_config' must be an object");
  }

  const tables = emptyTables();
  let nextId = 2;
  const alloc = () => nextId++;
  const now = monotonicUtcNow();

  const typeByName = new Map<string, TypeRow>([[pyCasefold('Node'), tables.type[0]]]);
  const rawTypes = checkOptList(doc.types, "'types'");
  const createdTypes: { raw: Record<string, unknown>; row: TypeRow }[] = [];

  for (const item of rawTypes) {
    if (!isPlainObject(item) || typeof item.name !== 'string') {
      throw new Error("type entries must be objects with a string 'name'");
    }
    const name = pyStrip(item.name);
    if (!name) {
      throw new Error(`invalid type name: ${JSON.stringify(item.name)}`);
    }
    const key = pyCasefold(name);
    if (typeByName.has(key)) continue;

    const parentName = checkOptStr(item.parent, "type 'parent'");
    const parentId =
      parentName !== null
        ? typeByName.get(pyCasefold(parentName))?.id ?? ROOT_TYPE_ID
        : ROOT_TYPE_ID;
    const icon = checkOptStr(item.icon, "type 'icon'");
    const color = checkOptStr(item.color, "type 'color'");
    const pos = tables.type.filter((x) => x.parent_id === parentId).length;
    const row: TypeRow = {
      id: alloc(),
      parent_id: parentId,
      position: pos,
      name,
      icon,
      color,
      builtin: 0,
      child_type_id: null,
    };
    tables.type.push(row);
    typeByName.set(key, row);

    const defTags = checkStrList(item.default_tags, "type 'default_tags'");
    const seenDefTags = new Set<string>();
    for (const tg of defTags) {
      let norm: string;
      try {
        norm = normalizeTag(tg);
      } catch {
        continue;
      }
      if (!seenDefTags.has(norm)) {
        seenDefTags.add(norm);
        tables.type_default_tag.push({ type_id: row.id, tag: norm });
      }
    }

    const rawFields = checkOptList(item.fields, "type 'fields'");
    let fpos = 0;
    for (const fItem of rawFields) {
      if (!isPlainObject(fItem) || typeof fItem.name !== 'string' || typeof fItem.kind !== 'string') {
        throw new Error("type field entries must have string 'name' and 'kind'");
      }
      const fname = pyStrip(fItem.name);
      if (!fname) throw new Error('field name cannot be empty');
      if (!VALID_KINDS.has(fItem.kind)) {
        throw new Error(`invalid field kind: ${JSON.stringify(fItem.kind)}`);
      }
      const fkind = fItem.kind as FieldKind;
      const opts = extractFieldOpts(fItem);
      validateAndCanonicalizeDefOptions(fkind, opts);
      tables.field_def.push({
        id: alloc(),
        owner_kind: 'type',
        owner_id: row.id,
        name: fname,
        kind: fkind,
        position: fpos++,
        required: opts.required,
        default_value: opts.default_value,
        min_value: opts.min_value,
        max_value: opts.max_value,
        regex: opts.regex,
        enum_values: opts.enum_values,
        rollup: opts.rollup,
        overrides_def_id: null,
        allow_cancelled: opts.allow_cancelled,
      });
    }
    createdTypes.push({ raw: item, row });
  }

  // Wire child_type_id and apply subtype field overrides (in pre-order so ancestors precede subtypes)
  const defRowById = new Map<number, FieldDefRow>(tables.field_def.map((d) => [d.id, d]));
  for (const { raw, row } of createdTypes) {
    const childTypeName = checkOptStr(raw.child_type, "type 'child_type'");
    if (childTypeName) {
      const ct = typeByName.get(pyCasefold(childTypeName));
      if (ct) row.child_type_id = ct.id;
    }

    const rawOverrides = checkOptList(raw.overrides, "type 'overrides'");
    if (rawOverrides.length > 0) {
      const eff = new Map(
        effectiveTypeFields(tables, row.id).map((d) => [pyCasefold(d.name), d]),
      );
      for (const oItem of rawOverrides) {
        if (!isPlainObject(oItem) || typeof oItem.field !== 'string') {
          throw new Error("type override entries must have string 'field'");
        }
        const baseEff = eff.get(pyCasefold(oItem.field));
        if (!baseEff || baseEff.owner_id === row.id) continue;
        const baseRow = defRowById.get(baseEff.id);
        if (!baseRow) continue;
        const hasAnyOpt = OPTION_KEYS.some((k) => k in oItem);
        if (!hasAnyOpt) continue;
        const opts = extractFieldOpts(oItem, baseRow);
        validateAndCanonicalizeDefOptions(baseRow.kind, opts);
        // Remove any prior override for this (row.id, baseRow.id)
        const existingIdx = tables.field_def.findIndex(
          (d) =>
            d.owner_kind === 'type' &&
            d.owner_id === row.id &&
            d.overrides_def_id === baseRow.id,
        );
        if (existingIdx >= 0) tables.field_def.splice(existingIdx, 1);
        const ovRow: FieldDefRow = {
          id: alloc(),
          owner_kind: 'type',
          owner_id: row.id,
          name: baseRow.name,
          kind: baseRow.kind,
          position: -1,
          required: opts.required,
          default_value: opts.default_value,
          min_value: opts.min_value,
          max_value: opts.max_value,
          regex: opts.regex,
          enum_values: opts.enum_values,
          rollup: opts.rollup,
          overrides_def_id: baseRow.id,
          allow_cancelled: opts.allow_cancelled,
        };
        tables.field_def.push(ovRow);
        defRowById.set(ovRow.id, ovRow);
      }
    }
  }

  const refMap = new Map<unknown, number>();
  const pendingLinks: { nodeId: number; defId: number; ref: string }[] = [];
  type TypeFieldMeta = {
    byFold: Map<string, ParsedFieldDef>;
    takenBase: Set<string>;
  };
  const typeMetaCache = new Map<number, TypeFieldMeta>();
  const getTypeMeta = (tid: number): TypeFieldMeta => {
    let m = typeMetaCache.get(tid);
    if (!m) {
      const defs = effectiveTypeFields(tables, tid);
      const byFold = new Map<string, ParsedFieldDef>();
      const takenBase = new Set<string>();
      for (const d of defs) {
        const fold = pyCasefold(d.name);
        byFold.set(fold, d);
        takenBase.add(fold);
      }
      m = { byFold, takenBase };
      typeMetaCache.set(tid, m);
    }
    return m;
  };

  let rootTypeChildCount = tables.type.filter((x) => x.parent_id === ROOT_TYPE_ID).length;
  const resolveOrCreateType = (tname: string | null): number => {
    if (!tname) return ROOT_TYPE_ID;
    const stripped = pyStrip(tname);
    if (!stripped) return ROOT_TYPE_ID;
    const key = pyCasefold(stripped);
    const existing = typeByName.get(key);
    if (existing) return existing.id;
    const row: TypeRow = {
      id: alloc(),
      parent_id: ROOT_TYPE_ID,
      position: rootTypeChildCount++,
      name: stripped,
      icon: null,
      color: null,
      builtin: 0,
      child_type_id: null,
    };
    tables.type.push(row);
    typeByName.set(key, row);
    return row.id;
  };

  const nodeById = new Map<number, NodeRow>();

  const importOneNode = (
    item: unknown,
    parentId: number | null,
    pos: number,
  ): { nid: number; children: unknown[] } => {
    if (!isPlainObject(item) || typeof item.name !== 'string') {
      throw new Error("each node must be an object with a string 'name' field");
    }
    const name = item.name;
    if (!pyStrip(name) || name.includes('\n')) {
      throw new Error(`invalid node name: ${JSON.stringify(name)}`);
    }
    const notes = checkOptStr(item.notes, "node 'notes'") ?? '';
    const tags = checkStrList(item.tags, "node 'tags'");
    const children = checkOptList(item.children, "node 'children'");
    const typeName = checkOptStr(item.type, "node 'type'");
    const createdAt = checkOptStr(item.created_at, "node 'created_at'") || now;
    const modifiedAt = checkOptStr(item.modified_at, "node 'modified_at'") || now;

    const tid = resolveOrCreateType(typeName);
    const nid = alloc();
    const row: NodeRow = {
      id: nid,
      parent_id: parentId,
      position: pos,
      type_id: tid,
      name,
      notes,
      favourite: item.favourite ? 1 : 0,
      expanded: item.expanded ? 1 : 0,
      created_at: createdAt,
      modified_at: modifiedAt,
      deleted_at: null,
      deleted_batch: null,
      orig_parent_id: null,
      orig_position: null,
      branch_id: null,
    };
    tables.node.push(row);
    nodeById.set(nid, row);

    if ('ref' in item && item.ref !== null && item.ref !== undefined) {
      const ref = item.ref;
      if (
        typeof ref === 'boolean' ||
        (typeof ref !== 'string' && !(typeof ref === 'number' && Number.isInteger(ref)))
      ) {
        throw new Error("node 'ref' must be a string or integer");
      }
      refMap.set(ref, nid);
    }

    if (tags.length > 0) {
      const seenManual = new Set<string>();
      for (const tg of tags) {
        let norm: string;
        try {
          norm = normalizeTag(tg);
        } catch {
          continue;
        }
        if (!seenManual.has(norm)) {
          seenManual.add(norm);
          tables.node_tag.push({ node_id: nid, tag: norm, source: 'manual' });
        }
      }
    }

    const typeMeta = getTypeMeta(tid);
    const parsedTagTexts: string[] = [name, notes];

    const rawFields = checkOptList(item.fields, "node 'fields'");
    if (rawFields.length > 0) {
      const takenNames = new Set(typeMeta.takenBase);
      let adhocPos = 0;
      const writtenRowByDef = new Map<number, FieldValueRow>();

      for (const fItem of rawFields) {
        if (!isPlainObject(fItem) || typeof fItem.name !== 'string' || !pyStrip(fItem.name)) {
          throw new Error("field list entries must be objects with a non-empty string 'name'");
        }
        const fname = fItem.name;
        if (fItem.value === undefined || fItem.value === null) continue;
        if (typeof fItem.kind !== 'string' || !VALID_KINDS.has(fItem.kind)) {
          throw new Error(`invalid field kind: ${JSON.stringify(fItem.kind)}`);
        }
        const fkind = fItem.kind as FieldKind;

        let def: ParsedFieldDef | undefined = !fItem.adhoc
          ? typeMeta.byFold.get(pyCasefold(fname))
          : undefined;

        if (!def || (fkind === 'node_link') !== (def.kind === 'node_link')) {
          const fnameFold = pyCasefold(fname);
          const adhocName = takenNames.has(fnameFold)
            ? uniqueAdhocName(fname, takenNames)
            : fname;
          takenNames.add(pyCasefold(adhocName));
          const opts = fItem.adhoc ? extractFieldOpts(fItem) : extractFieldOpts({});
          validateAndCanonicalizeDefOptions(fkind, opts);
          const adhocRow: FieldDefRow = {
            id: alloc(),
            owner_kind: 'node',
            owner_id: nid,
            name: adhocName,
            kind: fkind,
            position: adhocPos++,
            required: opts.required,
            default_value: opts.default_value,
            min_value: opts.min_value,
            max_value: opts.max_value,
            regex: opts.regex,
            enum_values: opts.enum_values,
            rollup: opts.rollup,
            overrides_def_id: null,
            allow_cancelled: opts.allow_cancelled,
          };
          tables.field_def.push(adhocRow);
          def = fieldDefFromRow(adhocRow);
        }

        const rawVal =
          typeof fItem.value === 'string'
            ? fItem.value
            : typeof fItem.value === 'boolean'
              ? fItem.value
                ? 'true'
                : 'false'
              : typeof fItem.value === 'number'
                ? String(fItem.value)
                : JSON.stringify(fItem.value);

        if (fkind === 'node_link') {
          pendingLinks.push({ nodeId: nid, defId: def.id, ref: rawVal });
          continue;
        }

        let val: unknown;
        if (fkind === 'spreadsheet') {
          val = Sheet.loads(rawVal).dumps();
        } else {
          val = parseFieldValue(fkind, rawVal);
        }
        if (fkind !== def.kind) {
          validateFieldValue(def, val);
        }

        let [vText, vNum, vCode] = toStorage(def.kind, val);
        if (def.kind === 'float') {
          vText = pythonFloatRepr(Number(val));
        } else if (def.kind === 'datetime' && ISO_UTC_DT_RE.test(rawVal.trim())) {
          vText = rawVal.trim();
        }

        const existingRow = writtenRowByDef.get(def.id);
        if (existingRow) {
          existingRow.value_text = vText;
          existingRow.value_num = vNum;
          existingRow.currency_code = vCode;
        } else {
          const fvRow: FieldValueRow = {
            node_id: nid,
            field_def_id: def.id,
            value_text: vText,
            value_num: vNum,
            currency_code: vCode,
          };
          writtenRowByDef.set(def.id, fvRow);
          tables.field_value.push(fvRow);
        }

        if (TAG_PARSED_KINDS.has(def.kind)) {
          parsedTagTexts.push(vText);
        }
      }
    }

    // Recompute parsed tags (matches ops._recompute_parsed_tags)
    const seenParsed = new Set<string>();
    for (const txt of parsedTagTexts) {
      if (!txt.includes('#')) continue;
      for (const tg of parseTags(txt)) {
        if (!seenParsed.has(tg)) {
          seenParsed.add(tg);
          tables.node_tag.push({ node_id: nid, tag: tg, source: 'parsed' });
        }
      }
    }

    return { nid, children };
  };

  // Iterative pre-order node import (handles arbitrarily deep trees without stack overflow)
  const rootNodes = checkOptList(doc.nodes, "'nodes'");
  const importStack: { item: unknown; parentId: number | null; pos: number }[] = [];
  for (let i = rootNodes.length - 1; i >= 0; i--) {
    importStack.push({ item: rootNodes[i], parentId: null, pos: i });
  }
  while (importStack.length > 0) {
    const { item, parentId, pos } = importStack.pop()!;
    const { nid, children } = importOneNode(item, parentId, pos);
    for (let i = children.length - 1; i >= 0; i--) {
      importStack.push({ item: children[i], parentId: nid, pos: i });
    }
  }

  const writtenLinkPairs = new Set<string>();
  for (const lk of pendingLinks) {
    let target = refMap.get(lk.ref);
    if (target === undefined && /^-?\d+$/.test(lk.ref.trim())) {
      target = refMap.get(Number(lk.ref.trim()));
    }
    if (target !== undefined) {
      const key = `${lk.nodeId}:${lk.defId}`;
      if (!writtenLinkPairs.has(key)) {
        writtenLinkPairs.add(key);
        tables.field_value.push({
          node_id: lk.nodeId,
          field_def_id: lk.defId,
          value_text: String(target),
          value_num: target,
          currency_code: null,
        });
      }
    }
  }

  const rawBookmarks = checkOptList(doc.bookmarks, "'bookmarks'");
  const usedLetters = new Set<string>();
  let bmPos = 0;
  for (const bItem of rawBookmarks) {
    if (!isPlainObject(bItem)) throw new Error('bookmark entries must be objects');
    const bnode = bItem.node;
    if (
      typeof bnode === 'boolean' ||
      (typeof bnode !== 'string' && !(typeof bnode === 'number' && Number.isInteger(bnode)))
    ) {
      continue;
    }
    const target = refMap.get(bnode);
    if (target === undefined) continue;
    let letter = checkOptStr(bItem.letter, "bookmark 'letter'");
    if (letter !== null) {
      if (letter.length !== 1 || !/^\p{L}$/u.test(letter)) {
        throw new Error('bookmark letter must be a single letter');
      }
      if (usedLetters.has(letter)) {
        letter = null;
      } else {
        usedLetters.add(letter);
      }
    }
    const bname = checkOptStr(bItem.name, "bookmark 'name'");
    const label = bname || nodeById.get(target)?.name || '';
    tables.bookmark.push({
      id: alloc(),
      letter,
      name: label,
      node_id: target,
      position: bmPos++,
    });
  }

  const rawSearches = checkOptList(doc.saved_searches, "'saved_searches'");
  const seenSearchNames = new Set<string>();
  let ssPos = 0;
  for (const sItem of rawSearches) {
    if (!isPlainObject(sItem) || typeof sItem.name !== 'string' || typeof sItem.query !== 'string') {
      throw new Error("saved_search entries must have string 'name' and 'query'");
    }
    if (!pyStrip(sItem.name)) throw new Error('search name cannot be empty');
    const rawVm = sItem.view_mode;
    if (rawVm !== undefined && rawVm !== null && rawVm !== 'list' && rawVm !== 'tree') {
      throw new Error("saved_search 'view_mode' must be 'list' or 'tree'");
    }
    const viewMode: 'list' | 'tree' = rawVm === 'tree' ? 'tree' : 'list';
    if (seenSearchNames.has(sItem.name)) continue;
    seenSearchNames.add(sItem.name);
    tables.saved_search.push({
      id: alloc(),
      name: sItem.name,
      query: sItem.query,
      position: ssPos++,
      pinned: sItem.pinned ? 1 : 0,
      view_mode: viewMode,
    });
  }

  const rawVoice = checkOptList(doc.voice_readouts, "'voice_readouts'");
  const seenVoiceNames = new Set<string>();
  let vrPos = 0;
  for (const vItem of rawVoice) {
    if (!isPlainObject(vItem) || typeof vItem.name !== 'string' || typeof vItem.query !== 'string') {
      throw new Error("voice_readout entries must have string 'name' and 'query'");
    }
    const cleanName = pyStrip(vItem.name);
    if (!cleanName) throw new Error('voice readout name cannot be empty');
    if (!pyStrip(vItem.query)) throw new Error('voice readout query cannot be empty');
    const rawMw = 'max_words' in vItem ? vItem.max_words : 10;
    if (typeof rawMw !== 'number' || !Number.isInteger(rawMw) || rawMw < 0) {
      throw new Error("voice_readout 'max_words' must be a non-negative integer");
    }
    const vKey = pyCasefold(cleanName);
    if (seenVoiceNames.has(vKey)) continue;
    seenVoiceNames.add(vKey);
    tables.voice_readout.push({
      id: alloc(),
      name: cleanName,
      query: vItem.query,
      max_words: rawMw,
      position: vrPos++,
      skip_tags: vItem.skip_tags ? 1 : 0,
      pinned: vItem.pinned ? 1 : 0,
    });
  }

  const importPlannerContexts = (rawList: unknown[], targetPid: number) => {
    const seenPcNames = new Set<string>(
      tables.planner_context
        .filter((c) => (c.profile_id ?? 1) === targetPid)
        .map((c) => pyCasefold(c.name)),
    );
    let pcPos = tables.planner_context.filter((c) => (c.profile_id ?? 1) === targetPid).length;
    for (const pcItem of rawList) {
      if (!isPlainObject(pcItem) || typeof pcItem.name !== 'string') {
        throw new Error("planner_context entries must have a string 'name'");
      }
      const cleanName = pyStrip(pcItem.name);
      if (!cleanName) throw new Error('context name cannot be empty');
      const rawTags = 'tags' in pcItem ? pcItem.tags : [];
      if (!Array.isArray(rawTags) || !rawTags.every((x) => typeof x === 'string')) {
        throw new Error("planner_context 'tags' must be a list of strings");
      }
      const rawCost = 'cost' in pcItem ? pcItem.cost : 1.0;
      if (typeof rawCost !== 'number' || !Number.isFinite(rawCost) || rawCost <= 0) {
        throw new Error("planner_context 'cost' must be a positive number");
      }
      const pcKey = pyCasefold(cleanName);
      if (seenPcNames.has(pcKey)) continue;
      seenPcNames.add(pcKey);
      tables.planner_context.push({
        id: alloc(),
        profile_id: targetPid,
        name: cleanName,
        tags: JSON.stringify(normalizeContextTags(rawTags)),
        cost: rawCost,
        position: pcPos++,
        pinned: pcItem.pinned ? 1 : 0,
      });
    }
  };

  const writePlannerConfig = (rawCfg: unknown, targetPid: number, label: string) => {
    if (!isPlainObject(rawCfg)) {
      throw new Error(`${label} must be an object`);
    }
    const cleanCfg = configToDict(normalizeConfig(rawCfg));
    const skey = plannerStateKey('config', targetPid);
    const valJson = stableJsonStringify(cleanCfg);
    const existing = tables.planner_state.find((r) => r.key === skey);
    if (existing) existing.value_json = valJson;
    else tables.planner_state.push({ key: skey, value_json: valJson });
  };

  const rawPlannerProfiles = checkOptList(doc.planner_profiles, "'planner_profiles'");
  if (rawPlannerProfiles.length > 0) {
    let usedFreshDefault = false;
    for (let idxP = 0; idxP < rawPlannerProfiles.length; idxP++) {
      const ppItem = rawPlannerProfiles[idxP];
      if (!isPlainObject(ppItem) || typeof ppItem.name !== 'string') {
        throw new Error("planner_profile entries must have a string 'name'");
      }
      const pname = pyStrip(ppItem.name);
      if (!pname) throw new Error('profile name cannot be empty');
      const pKey = pyCasefold(pname);
      const existing = tables.planner_profile.find((p) => pyCasefold(p.name) === pKey);
      let tpid: number;
      if (existing) {
        tpid = existing.id;
      } else if (idxP === 0 && !usedFreshDefault && tables.planner_profile.length === 1 && tables.planner_profile[0].id === 1) {
        tables.planner_profile[0].name = pname;
        tpid = 1;
        usedFreshDefault = true;
      } else {
        tpid = alloc();
        tables.planner_profile.push({
          id: tpid,
          name: pname,
          position: tables.planner_profile.length,
        });
      }
      importPlannerContexts(checkOptList(ppItem.contexts, "'contexts'"), tpid);
      if (ppItem.config !== undefined && ppItem.config !== null) {
        writePlannerConfig(ppItem.config, tpid, "planner_profile 'config'");
      }
    }
  } else {
    importPlannerContexts(checkOptList(doc.planner_contexts, "'planner_contexts'"), 1);
    if (doc.planner_config !== undefined && doc.planner_config !== null) {
      writePlannerConfig(doc.planner_config, 1, "JSON export 'planner_config'");
    }
  }

  return { tables, nextId };
}
