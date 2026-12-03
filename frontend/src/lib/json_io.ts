/**
 * JSON export & import for standalone browser-only IndexedDB databases,
 * compatible with `src/treenode/io/json_io.py` (`format: "treenode", version: 1`).
 */

import { NodeIndex } from './index';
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
  saved_searches: Record<string, unknown>[];
  voice_readouts?: Record<string, unknown>[];
}

export function exportTablesToJson(tables: DbTables): string {
  const index = new NodeIndex(tables.node);
  const typeById = new Map<number, TypeRow>(tables.type.map((t) => [t.id, t]));
  const nodeById = new Map<number, NodeRow>(tables.node.map((n) => [n.id, n]));

  const optsOf = (d: FieldDefRow): Record<string, unknown> => {
    const out: Record<string, unknown> = {};
    if (d.required) out.required = true;
    if (d.allow_cancelled) out.allow_cancelled = true;
    if (d.default_value !== null) out.default_value = d.default_value;
    if (d.min_value !== null) out.min_value = d.min_value;
    if (d.max_value !== null) out.max_value = d.max_value;
    if (d.regex !== null) out.regex = d.regex;
    if (d.enum_values !== null) {
      try {
        out.enum_values = JSON.parse(d.enum_values);
      } catch {
        // ignore
      }
    }
    if (d.rollup !== null) out.rollup = d.rollup;
    return out;
  };

  // Pre-order types
  const childTypesOf = (pid: number | null) =>
    tables.type
      .filter((t) => t.parent_id === pid)
      .sort((a, b) => a.position - b.position || a.id - b.id);

  const types: Record<string, unknown>[] = [];
  const tStack = childTypesOf(null).reverse();
  while (tStack.length > 0) {
    const t = tStack.pop()!;
    tStack.push(...childTypesOf(t.id).reverse());
    if (t.builtin) continue;
    const own = tables.field_def
      .filter((d) => d.owner_kind === 'type' && d.owner_id === t.id)
      .sort((a, b) => a.position - b.position || a.id - b.id);
    const defaultTags = tables.type_default_tag
      .filter((r) => r.type_id === t.id)
      .map((r) => r.tag)
      .sort();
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
        .map((d) => ({ field: d.name, ...optsOf(d) })),
    });
  }

  const defById = new Map<number, FieldDefRow>(tables.field_def.map((d) => [d.id, d]));
  const valsByNode = new Map<number, FieldValueRow[]>();
  for (const v of tables.field_value) {
    const arr = valsByNode.get(v.node_id) ?? [];
    arr.push(v);
    valsByNode.set(v.node_id, arr);
  }
  const manualTagsByNode = new Map<number, string[]>();
  for (const r of tables.node_tag) {
    if (r.source === 'manual') {
      const arr = manualTagsByNode.get(r.node_id) ?? [];
      arr.push(r.tag);
      manualTagsByNode.set(r.node_id, arr);
    }
  }

  const exportedIds = new Set<number>();
  const packNode = (nid: number): Record<string, unknown> => {
    exportedIds.add(nid);
    const row = nodeById.get(nid)!;
    const fvs = valsByNode.get(nid) ?? [];
    const fields: Record<string, unknown>[] = [];
    for (const fv of fvs) {
      const d = defById.get(fv.field_def_id);
      if (!d) continue;
      const val =
        d.kind === 'currency' && fv.currency_code
          ? `${fv.value_text} ${fv.currency_code}`
          : fv.value_text;
      const f: Record<string, unknown> = { name: d.name, kind: d.kind, value: val };
      if (d.owner_kind === 'node') {
        f.adhoc = true;
        Object.assign(f, optsOf(d));
      }
      fields.push(f);
    }
    return {
      ref: nid,
      name: row.name,
      type: typeById.get(row.type_id)?.name ?? 'Node',
      notes: row.notes,
      tags: (manualTagsByNode.get(nid) ?? []).slice().sort(),
      expanded: Boolean(row.expanded),
      created_at: row.created_at,
      modified_at: row.modified_at,
      fields,
      children: index.children(nid).map(packNode),
    };
  };

  const doc: TreenodeJsonDoc = {
    format: 'treenode',
    version: 1,
    types,
    nodes: index.roots().map(packNode),
    bookmarks: tables.bookmark
      .slice()
      .sort((a, b) => a.position - b.position || a.id - b.id)
      .filter((b) => exportedIds.has(b.node_id))
      .map((b) => ({ letter: b.letter, name: b.name, node: b.node_id })),
    saved_searches: tables.saved_search
      .slice()
      .sort((a, b) => a.position - b.position || a.id - b.id)
      .map((s) => ({ name: s.name, query: s.query, ...(s.pinned ? { pinned: true } : {}) })),
    ...((tables.voice_readout ?? []).length > 0
      ? {
          voice_readouts: (tables.voice_readout ?? [])
            .slice()
            .sort((a, b) => a.position - b.position || a.id - b.id)
            .map((v) => ({
              name: v.name,
              query: v.query,
              max_words: v.max_words,
              ...(v.skip_tags ? { skip_tags: true } : {}),
              ...(v.pinned ? { pinned: true } : {}),
            })),
        }
      : {}),
  };
  return JSON.stringify(doc, null, 2) + '\n';
}

/** Import a treenode JSON export string into a fresh DbTables + nextId. */
export function importJsonToTables(text: string): { tables: DbTables; nextId: number } {
  let doc: Record<string, unknown>;
  try {
    doc = JSON.parse(text) as Record<string, unknown>;
  } catch (e) {
    throw new Error(`Invalid JSON: ${(e as Error).message}`);
  }
  if (!doc || typeof doc !== 'object' || doc.format !== 'treenode') {
    throw new Error('Not a treenode JSON export');
  }
  if (typeof doc.version === 'number' && doc.version > 1) {
    throw new Error('JSON export is from a newer version');
  }

  const tables = emptyTables();
  let nextId = 2;
  const alloc = () => nextId++;
  const now = monotonicUtcNow();

  const typeByName = new Map<string, TypeRow>([['node', tables.type[0]]]);
  const rawTypes = Array.isArray(doc.types) ? (doc.types as Record<string, unknown>[]) : [];
  const createdTypes: { raw: Record<string, unknown>; row: TypeRow }[] = [];

  for (const t of rawTypes) {
    const name = String(t.name ?? '').trim();
    if (!name || typeByName.has(name.toLowerCase())) continue;
    const parentName = typeof t.parent === 'string' ? t.parent.toLowerCase() : 'node';
    const parentId = typeByName.get(parentName)?.id ?? ROOT_TYPE_ID;
    const pos = tables.type.filter((x) => x.parent_id === parentId).length;
    const row: TypeRow = {
      id: alloc(),
      parent_id: parentId,
      position: pos,
      name,
      icon: typeof t.icon === 'string' ? t.icon : null,
      color: typeof t.color === 'string' ? t.color : null,
      builtin: 0,
      child_type_id: null,
    };
    tables.type.push(row);
    typeByName.set(name.toLowerCase(), row);
    if (Array.isArray(t.default_tags)) {
      for (const tg of t.default_tags) {
        if (typeof tg === 'string' && tg.trim()) {
          tables.type_default_tag.push({ type_id: row.id, tag: tg.trim().replace(/^#/, '').toLowerCase() });
        }
      }
    }
    if (Array.isArray(t.fields)) {
      let fpos = 0;
      for (const f of t.fields as Record<string, unknown>[]) {
        tables.field_def.push({
          id: alloc(),
          owner_kind: 'type',
          owner_id: row.id,
          name: String(f.name ?? ''),
          kind: (String(f.kind ?? 'string') as FieldKind),
          position: fpos++,
          required: f.required ? 1 : 0,
          default_value: f.default_value != null ? String(f.default_value) : null,
          min_value: f.min_value != null ? String(f.min_value) : null,
          max_value: f.max_value != null ? String(f.max_value) : null,
          regex: f.regex != null ? String(f.regex) : null,
          enum_values: Array.isArray(f.enum_values) ? JSON.stringify(f.enum_values) : null,
          rollup: f.rollup != null ? String(f.rollup) : null,
          overrides_def_id: null,
          allow_cancelled: f.allow_cancelled ? 1 : 0,
        });
      }
    }
    createdTypes.push({ raw: t, row });
  }

  // Wire child_type_id
  for (const { raw, row } of createdTypes) {
    if (typeof raw.child_type === 'string') {
      const ct = typeByName.get(raw.child_type.toLowerCase());
      if (ct) row.child_type_id = ct.id;
    }
  }

  const refMap = new Map<unknown, number>();
  const pendingLinks: { nodeId: number; defId: number; ref: string }[] = [];

  const getTypeDefs = (tid: number): FieldDefRow[] => {
    const chain: number[] = [];
    let cur: number | null = tid;
    while (cur !== null) {
      chain.push(cur);
      const t = tables.type.find((x) => x.id === cur);
      cur = t ? t.parent_id : null;
    }
    chain.reverse();
    const out: FieldDefRow[] = [];
    for (const c of chain) {
      out.push(...tables.field_def.filter((d) => d.owner_kind === 'type' && d.owner_id === c && d.overrides_def_id === null));
    }
    return out;
  };

  const importNode = (n: Record<string, unknown>, parentId: number | null, pos: number) => {
    const typeName = typeof n.type === 'string' ? n.type.toLowerCase() : 'node';
    const tid = typeByName.get(typeName)?.id ?? ROOT_TYPE_ID;
    const nid = alloc();
    const row: NodeRow = {
      id: nid,
      parent_id: parentId,
      position: pos,
      type_id: tid,
      name: String(n.name ?? 'Untitled'),
      notes: typeof n.notes === 'string' ? n.notes : '',
      expanded: n.expanded ? 1 : 0,
      created_at: typeof n.created_at === 'string' ? n.created_at : now,
      modified_at: typeof n.modified_at === 'string' ? n.modified_at : now,
      deleted_at: null,
      deleted_batch: null,
      orig_parent_id: null,
      orig_position: null,
      branch_id: null,
    };
    tables.node.push(row);
    if ('ref' in n) refMap.set(n.ref, nid);

    if (Array.isArray(n.tags)) {
      for (const tg of n.tags) {
        if (typeof tg === 'string' && tg.trim()) {
          tables.node_tag.push({
            node_id: nid,
            tag: tg.trim().replace(/^#/, '').toLowerCase(),
            source: 'manual',
          });
        }
      }
    }

    const typeDefs = getTypeDefs(tid);
    const fields = Array.isArray(n.fields) ? (n.fields as Record<string, unknown>[]) : [];
    let adhocPos = 0;
    for (const f of fields) {
      const fname = String(f.name ?? '').trim();
      if (!fname) continue;
      const fkind = String(f.kind ?? 'string') as FieldKind;
      let def = !f.adhoc
        ? typeDefs.find((d) => d.name.toLowerCase() === fname.toLowerCase())
        : undefined;
      if (!def) {
        def = {
          id: alloc(),
          owner_kind: 'node',
          owner_id: nid,
          name: fname,
          kind: fkind,
          position: adhocPos++,
          required: f.required ? 1 : 0,
          default_value: f.default_value != null ? String(f.default_value) : null,
          min_value: f.min_value != null ? String(f.min_value) : null,
          max_value: f.max_value != null ? String(f.max_value) : null,
          regex: f.regex != null ? String(f.regex) : null,
          enum_values: Array.isArray(f.enum_values) ? JSON.stringify(f.enum_values) : null,
          rollup: f.rollup != null ? String(f.rollup) : null,
          overrides_def_id: null,
          allow_cancelled: f.allow_cancelled ? 1 : 0,
        };
        tables.field_def.push(def);
      }
      const rawVal = String(f.value ?? '');
      if (fkind === 'node_link') {
        pendingLinks.push({ nodeId: nid, defId: def.id, ref: rawVal });
      } else if (fkind === 'currency') {
        const parts = rawVal.trim().split(/\s+/);
        const amt = parts[0] ?? '0';
        const code = parts[1] ?? 'AUD';
        const num = Number(amt);
        tables.field_value.push({
          node_id: nid,
          field_def_id: def.id,
          value_text: amt,
          value_num: Number.isFinite(num) ? num : null,
          currency_code: code.toUpperCase(),
        });
      } else {
        let num: number | null = null;
        if (fkind === 'integer' || fkind === 'float') {
          const parsed = Number(rawVal);
          num = Number.isFinite(parsed) ? parsed : null;
        } else if (fkind === 'boolean' || fkind === 'checkbox') {
          num = rawVal === 'cancelled' ? 2 : rawVal === 'true' ? 1 : 0;
        }
        tables.field_value.push({
          node_id: nid,
          field_def_id: def.id,
          value_text: rawVal,
          value_num: num,
          currency_code: null,
        });
      }
    }

    const kids = Array.isArray(n.children) ? (n.children as Record<string, unknown>[]) : [];
    kids.forEach((c, idx) => importNode(c, nid, idx));
  };

  const rootNodes = Array.isArray(doc.nodes) ? (doc.nodes as Record<string, unknown>[]) : [];
  rootNodes.forEach((n, idx) => importNode(n, null, idx));

  for (const lk of pendingLinks) {
    const target = refMap.get(Number(lk.ref)) ?? refMap.get(lk.ref);
    if (target !== undefined) {
      tables.field_value.push({
        node_id: lk.nodeId,
        field_def_id: lk.defId,
        value_text: String(target),
        value_num: target,
        currency_code: null,
      });
    }
  }

  if (Array.isArray(doc.bookmarks)) {
    let pos = 0;
    for (const b of doc.bookmarks as Record<string, unknown>[]) {
      const target = refMap.get(b.node);
      if (target === undefined) continue;
      tables.bookmark.push({
        id: alloc(),
        letter: typeof b.letter === 'string' ? b.letter : null,
        name: String(b.name ?? ''),
        node_id: target,
        position: pos++,
      });
    }
  }

  if (Array.isArray(doc.saved_searches)) {
    let pos = 0;
    for (const s of doc.saved_searches as Record<string, unknown>[]) {
      if (typeof s.name === 'string' && typeof s.query === 'string') {
        tables.saved_search.push({
          id: alloc(),
          name: s.name,
          query: s.query,
          position: pos++,
          pinned: s.pinned ? 1 : 0,
        });
      }
    }
  }

  if (Array.isArray(doc.voice_readouts)) {
    let pos = 0;
    for (const v of doc.voice_readouts as Record<string, unknown>[]) {
      if (typeof v.name === 'string' && typeof v.query === 'string') {
        const rawMw = v.max_words;
        const mw = typeof rawMw === 'number' && Number.isInteger(rawMw) && rawMw >= 0 ? rawMw : 10;
        tables.voice_readout.push({
          id: alloc(),
          name: v.name.trim(),
          query: v.query,
          max_words: mw,
          position: pos++,
          skip_tags: v.skip_tags ? 1 : 0,
          pinned: v.pinned ? 1 : 0,
        });
      }
    }
  }

  return { tables, nextId };
}
