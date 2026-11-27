/**
 * Type tree queries and inheritance resolution.
 * Exact port of `src/treenode/core/typesys.py`.
 */

import type { DbTables, TypeRow } from '../types';
import { fieldDefFromRow, OPTION_KEYS, type ParsedFieldDef } from './fields';

export function getType(tables: DbTables, typeId: number): TypeRow {
  const t = tables.type.find((r) => r.id === typeId);
  if (!t) throw new Error(`type ${typeId} not found`);
  return t;
}

export function findType(tables: DbTables, name: string): TypeRow {
  const key = name.toLowerCase();
  const t = tables.type.find((r) => r.name.toLowerCase() === key);
  if (!t) throw new Error(`no type named ${JSON.stringify(name)}`);
  return t;
}

export function allTypes(tables: DbTables): TypeRow[] {
  return tables.type
    .slice()
    .sort((a, b) => (a.parent_id ?? -1) - (b.parent_id ?? -1) || a.position - b.position || a.id - b.id);
}

export function childTypes(tables: DbTables, typeId: number | null): TypeRow[] {
  return tables.type
    .filter((r) => r.parent_id === typeId)
    .sort((a, b) => a.position - b.position || a.id - b.id);
}

export function typeChain(tables: DbTables, typeId: number): TypeRow[] {
  const chain: TypeRow[] = [];
  const seen = new Set<number>();
  let cur: number | null = typeId;
  while (cur !== null && !seen.has(cur)) {
    seen.add(cur);
    const t = getType(tables, cur);
    chain.push(t);
    cur = t.parent_id;
  }
  chain.reverse();
  return chain;
}

export function typeSubtree(tables: DbTables, typeId: number): number[] {
  const out = [typeId];
  const seen = new Set<number>([typeId]);
  let i = 0;
  while (i < out.length) {
    const pid = out[i++];
    for (const r of tables.type) {
      if (r.parent_id === pid && !seen.has(r.id)) {
        seen.add(r.id);
        out.push(r.id);
      }
    }
  }
  return out;
}

export function ownFieldDefs(
  tables: DbTables,
  ownerKind: 'type' | 'node',
  ownerId: number,
): ParsedFieldDef[] {
  return tables.field_def
    .filter((r) => r.owner_kind === ownerKind && r.owner_id === ownerId)
    .sort((a, b) => a.position - b.position || a.id - b.id)
    .map(fieldDefFromRow);
}

export function effectiveTypeFields(tables: DbTables, typeId: number): ParsedFieldDef[] {
  const base: ParsedFieldDef[] = [];
  const overrides = new Map<number, ParsedFieldDef>();
  for (const t of typeChain(tables, typeId)) {
    for (const d of ownFieldDefs(tables, 'type', t.id)) {
      if (d.overrides_def_id === null) {
        base.push(d);
      } else {
        overrides.set(d.overrides_def_id, d);
      }
    }
  }
  return base.map((d) => {
    const o = overrides.get(d.id);
    if (!o) return d;
    const merged: ParsedFieldDef = { ...d };
    for (const k of OPTION_KEYS) {
      (merged as unknown as Record<string, unknown>)[k] = o[k];
    }
    return merged;
  });
}

export function effectiveIcon(tables: DbTables, typeId: number): string | null {
  const chain = typeChain(tables, typeId);
  for (let i = chain.length - 1; i >= 0; i--) {
    if (chain[i].icon) return chain[i].icon;
  }
  return null;
}

export function effectiveColor(tables: DbTables, typeId: number): string | null {
  const chain = typeChain(tables, typeId);
  for (let i = chain.length - 1; i >= 0; i--) {
    if (chain[i].color) return chain[i].color;
  }
  return null;
}

export function effectiveChildType(tables: DbTables, typeId: number): number | null {
  const chain = typeChain(tables, typeId);
  for (let i = chain.length - 1; i >= 0; i--) {
    if (chain[i].child_type_id !== null) return chain[i].child_type_id;
  }
  return null;
}

export function ownDefaultTags(tables: DbTables, typeId: number): string[] {
  return tables.type_default_tag
    .filter((r) => r.type_id === typeId)
    .map((r) => r.tag)
    .sort();
}

export function defaultTags(tables: DbTables, typeId: number): Set<string> {
  const out = new Set<string>();
  for (const t of typeChain(tables, typeId)) {
    for (const tag of ownDefaultTags(tables, t.id)) {
      out.add(tag);
    }
  }
  return out;
}

export function typeOptions(tables: DbTables): { id: number; name: string; label: string }[] {
  const out = allTypes(tables).map((t) => ({
    id: t.id,
    name: t.name,
    label: typeChain(tables, t.id)
      .map((x) => x.name)
      .join(' / '),
  }));
  out.sort((a, b) => a.label.toLowerCase().localeCompare(b.label.toLowerCase()));
  return out;
}

const SAFE_COLOR_RE = /^#?[A-Za-z0-9]{1,30}$/;
export function safeColor(c: string | null): string | null {
  return c && SAFE_COLOR_RE.test(c) ? c : null;
}

export function safeUrl(u: string | null): string | null {
  if (!u) return null;
  const s = u.trim();
  try {
    const parsed = new URL(s);
    return ['http:', 'https:', 'mailto:', 'ftp:'].includes(parsed.protocol.toLowerCase()) ? s : null;
  } catch {
    return null;
  }
}
