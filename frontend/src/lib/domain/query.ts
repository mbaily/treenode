/**
 * Query language parser and evaluator.
 * Exact port of `src/treenode/core/query.py`.
 */

import Decimal from 'decimal.js';
import { NodeIndex } from '../index';
import type { DbTables, FieldDefRow, FieldKind } from '../types';
import { canonicalText, fromStorage, parseFieldValue, toStorage, type Money } from './fields';
import { normalizeTag, tagMatches } from './tags';
import { allTypes, defaultTags, findType, typeSubtree } from './typesys';

export class QueryError extends Error {
  constructor(msg: string) {
    super(msg);
    this.name = 'QueryError';
  }
}

export interface Term {
  kind: 'tag' | 'type' | 'name' | 'notes' | 'under' | 'has' | 'cmp' | 'is';
  value: string;
  negate: boolean;
  field?: string;
  op?: string;
}

const CMP_RE = /^([^:=<>!~"]+?)\s*(<=|>=|!=|=|<|>|~)\s*(.*)$/s;
const PREFIXES = new Set(['type', 'name', 'notes', 'under', 'has', 'is']);
const HAS_CODE_RE = /(?<![A-Za-z])[A-Za-z]{3}(?![A-Za-z])/;

export function tokenizeQuery(text: string): string[] {
  const tokens: string[] = [];
  let cur = '';
  let inQuote = false;
  let started = false;
  for (const ch of text) {
    if (ch === '"') {
      inQuote = !inQuote;
      started = true;
    } else if (/\s/.test(ch) && !inQuote) {
      if (started) tokens.push(cur);
      cur = '';
      started = false;
    } else {
      cur += ch;
      started = true;
    }
  }
  if (inQuote) throw new QueryError('unterminated quote');
  if (started) tokens.push(cur);
  return tokens;
}

function parseTerm(tok: string, negate: boolean): Term {
  if (tok.startsWith('#')) {
    const pat = tok.slice(1);
    const nested = pat.endsWith('/*');
    try {
      const base = normalizeTag(nested ? pat.slice(0, -2) : pat);
      return { kind: 'tag', value: base + (nested ? '/*' : ''), negate };
    } catch (e) {
      throw new QueryError((e as Error).message);
    }
  }
  const colonIdx = tok.indexOf(':');
  if (colonIdx !== -1) {
    const p = tok.slice(0, colonIdx).toLowerCase();
    const rest = tok.slice(colonIdx + 1);
    if (PREFIXES.has(p)) {
      if (!rest) throw new QueryError(`${p}: needs a value`);
      if (p === 'is' && rest.toLowerCase() !== 'trashed') {
        throw new QueryError(`unknown is:${rest}`);
      }
      return { kind: p as Term['kind'], value: rest, negate };
    }
  }
  const m = CMP_RE.exec(tok);
  if (m) {
    return {
      kind: 'cmp',
      value: m[3],
      negate,
      field: m[1].trim(),
      op: m[2],
    };
  }
  return { kind: 'name', value: tok, negate };
}

export function parseQuery(text: string): Term[] {
  return tokenizeQuery(text).map((raw) => {
    if (raw.startsWith('-') && raw.length > 1) {
      return parseTerm(raw.slice(1), true);
    }
    return parseTerm(raw, false);
  });
}

export function resolveNodeRef(index: NodeIndex, ref: string): number[] {
  const key = ref.toLowerCase();
  const out: number[] = [];
  if (ref.includes('/')) {
    for (const i of index.walk()) {
      if (index.path(i).toLowerCase() === key) out.push(i);
    }
  } else {
    for (const i of index.walk()) {
      if (index.get(i)!.name.toLowerCase() === key) out.push(i);
    }
  }
  return out;
}

function applyCmpOp(op: string, a: number | string | Decimal, b: number | string | Decimal): boolean {
  let cmp: number;
  if (a instanceof Decimal && b instanceof Decimal) {
    cmp = a.comparedTo(b);
  } else if (typeof a === 'number' && typeof b === 'number') {
    cmp = a < b ? -1 : a > b ? 1 : 0;
  } else {
    const sa = String(a);
    const sb = String(b);
    cmp = sa < sb ? -1 : sa > sb ? 1 : 0;
  }
  switch (op) {
    case '=': return cmp === 0;
    case '!=': return cmp !== 0;
    case '<': return cmp < 0;
    case '<=': return cmp <= 0;
    case '>': return cmp > 0;
    case '>=': return cmp >= 0;
    default: return false;
  }
}

export function runQuery(
  tables: DbTables,
  text: string,
  opts?: { index?: NodeIndex; root?: number | null },
): number[] {
  const terms = parseQuery(text);
  const idx = opts?.index ?? new NodeIndex(tables.node);
  const root = opts?.root ?? null;

  const trashed = terms.some((t) => t.kind === 'is' && !t.negate);
  let universe: number[];
  if (trashed) {
    universe = [...idx.entries.keys()].filter((i) => idx.isTrashed(i)).sort((a, b) => a - b);
  } else {
    universe = [...idx.walk(root)];
  }

  let result = new Set<number>(universe);
  const defById = new Map<number, FieldDefRow>(tables.field_def.map((d) => [d.id, d]));

  const fieldRowsByName = (name: string) => {
    const key = name.toLowerCase();
    return tables.field_value
      .map((fv) => {
        const fd = defById.get(fv.field_def_id);
        return fd && fd.name.toLowerCase() === key ? { fv, kind: fd.kind } : null;
      })
      .filter((x): x is { fv: DbTables['field_value'][number]; kind: FieldKind } => x !== null);
  };

  for (const t of terms) {
    if (t.kind === 'is') continue;
    const matched = new Set<number>();

    switch (t.kind) {
      case 'tag': {
        for (const r of tables.node_tag) {
          if (result.has(r.node_id) && tagMatches(t.value, r.tag)) {
            matched.add(r.node_id);
          }
        }
        const matchingTypes = new Set<number>();
        for (const ty of allTypes(tables)) {
          for (const dt of defaultTags(tables, ty.id)) {
            if (tagMatches(t.value, dt)) {
              matchingTypes.add(ty.id);
              break;
            }
          }
        }
        if (matchingTypes.size > 0) {
          for (const i of result) {
            if (matchingTypes.has(idx.get(i)!.type_id)) matched.add(i);
          }
        }
        break;
      }
      case 'type': {
        let ty;
        try {
          ty = findType(tables, t.value);
        } catch (e) {
          throw new QueryError((e as Error).message);
        }
        const types = new Set(typeSubtree(tables, ty.id));
        for (const i of result) {
          if (types.has(idx.get(i)!.type_id)) matched.add(i);
        }
        break;
      }
      case 'name': {
        const needle = t.value.toLowerCase();
        for (const i of result) {
          if (idx.get(i)!.name.toLowerCase().includes(needle)) matched.add(i);
        }
        break;
      }
      case 'notes': {
        const needle = t.value.toLowerCase();
        for (const n of tables.node) {
          if (result.has(n.id) && n.notes && n.notes.toLowerCase().includes(needle)) {
            matched.add(n.id);
          }
        }
        break;
      }
      case 'under': {
        const targets = resolveNodeRef(idx, t.value);
        if (targets.length === 0) {
          throw new QueryError(`under: no node ${JSON.stringify(t.value)}`);
        }
        for (const n of targets) {
          for (const d of idx.descendants(n)) {
            if (result.has(d)) matched.add(d);
          }
        }
        break;
      }
      case 'has': {
        for (const { fv } of fieldRowsByName(t.value)) {
          if (result.has(fv.node_id)) matched.add(fv.node_id);
        }
        break;
      }
      case 'cmp': {
        for (const { fv, kind } of fieldRowsByName(t.field!)) {
          if (!result.has(fv.node_id)) continue;
          if (t.op === '~') {
            try {
              const txt = canonicalText(kind, fromStorage(kind, fv.value_text, fv.currency_code));
              if (txt.toLowerCase().includes(t.value.toLowerCase())) {
                matched.add(fv.node_id);
              }
            } catch {
              // ignore malformed value
            }
            continue;
          }
          if (kind === 'string' || kind === 'text' || kind === 'enum' || kind === 'url') {
            if (applyCmpOp(t.op!, fv.value_text.toLowerCase(), t.value.toLowerCase())) {
              matched.add(fv.node_id);
            }
            continue;
          }
          let qVal: unknown;
          try {
            qVal = parseFieldValue(kind, t.value);
          } catch {
            continue;
          }
          if (kind === 'currency') {
            const qm = qVal as Money;
            if (HAS_CODE_RE.test(t.value) && qm.code !== (fv.currency_code || '')) {
              continue;
            }
            if (applyCmpOp(t.op!, new Decimal(fv.value_text), new Decimal(qm.amount))) {
              matched.add(fv.node_id);
            }
            continue;
          }
          const lhs = fv.value_num;
          const rhs = toStorage(kind, qVal)[1];
          if (lhs !== null && rhs !== null && applyCmpOp(t.op!, lhs, rhs)) {
            matched.add(fv.node_id);
          }
        }
        break;
      }
    }

    if (t.negate) {
      const next = new Set<number>();
      for (const i of result) {
        if (!matched.has(i)) next.add(i);
      }
      result = next;
    } else {
      result = matched;
    }
    if (result.size === 0) break;
  }

  return universe.filter((i) => result.has(i));
}
