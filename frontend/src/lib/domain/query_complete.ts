/**
 * Live autocomplete engine for v2 filter queries (`#tags`, `type:`, `under:`,
 * `is:`, `has:`, `defined:`, `sort:`, `group:`, and field names).
 */

import type { NodeIndex } from '../index';
import type { DbTables } from '../types';
import { allTags } from './tags';
import { allTypes } from './typesys';

export interface QuerySuggestion {
  label: string;
  insert: string;
  detail: string;
  kind: 'tag' | 'type' | 'under' | 'field' | 'flag' | 'prefix';
}

export interface AutocompleteResult {
  replaceStart: number;
  replaceEnd: number;
  items: QuerySuggestion[];
}

const IS_FLAGS: readonly [string, string][] = [
  ['bookmarked', 'bookmarked nodes'],
  ['leaf', 'nodes without children'],
  ['root', 'top-level nodes'],
  ['tagged', 'nodes with any tag'],
  ['trashed', 'include trashed nodes'],
];

const HAS_BUILTINS: readonly [string, string][] = [
  ['children', 'has child nodes'],
  ['notes', 'has non-empty notes'],
  ['tag', 'has any tag'],
];

const GROUP_BUILTINS: readonly [string, string][] = [
  ['tagset', 'exact set of matching tags, most tags first'],
  ['tag', 'one group per matching tag'],
  ['type', 'node type'],
  ['parent', 'parent node'],
  ['ancestor', 'top-level ancestor (ancestor/2: at depth 2)'],
  ['created/month', 'created date bucket (day, week, month, year)'],
  ['modified/week', 'modified date bucket (day, week, month, year)'],
];

const SORT_BUILTINS: readonly [string, string][] = [
  ['name', 'node name'],
  ['type', 'node type'],
  ['created', 'created timestamp'],
  ['modified', 'modified timestamp'],
  ['depth', 'tree depth'],
];

const META_FIELDS: readonly [string, string][] = [
  ['created', 'metadata (date)'],
  ['modified', 'metadata (date)'],
  ['depth', 'metadata (int)'],
];

const QUERY_PREFIXES: readonly [string, string][] = [
  ['type:', 'match type (+ subtypes)'],
  ['under:', 'match descendants of node'],
  ['children:', 'match direct children of node'],
  ['path:', 'match exact node path or name'],
  ['has:', 'field/content presence'],
  ['defined:', 'field defined on type/node'],
  ['is:', 'state flag (leaf, root, tagged…)'],
  ['name:', 'match node name'],
  ['notes:', 'match node notes'],
  ['text:', 'full-text search (name, notes & text fields)'],
  ['sort:', 'sort results (prefix - for desc)'],
  ['group:', 'group results (tagset, tag, type, parent, field)'],
  ['parent:(', 'parent matches subquery'],
  ['child:(', 'child matches subquery'],
  ['ancestor:(', 'ancestor matches subquery'],
  ['descendant:(', 'descendant matches subquery'],
];

function quoteIfNeeded(val: string): string {
  if (/[\s()"]/.test(val)) {
    return `"${val.replace(/"/g, '')}"`;
  }
  return val;
}

/**
 * Find the token span `[start, cursor]` being edited right before `cursor`.
 * Respects quotes inside `prefix:"foo bar` so multi-word `type:` and `under:`
 * values complete cleanly.
 */
function findActiveToken(text: string, cursor: number): { start: number; raw: string } {
  let i = cursor;
  // Walk backwards; if we hit an unmatched quote we keep walking back to token boundary.
  let quoteCount = 0;
  for (let k = 0; k < cursor; k++) {
    if (text[k] === '"') quoteCount++;
  }
  const insideQuote = quoteCount % 2 === 1;

  if (insideQuote) {
    // Walk back past the opening quote, then back to the start of the token (e.g. `type:"Big Inv`)
    let seenQuote = false;
    while (i > 0) {
      const ch = text[i - 1];
      if (!seenQuote) {
        if (ch === '"') seenQuote = true;
        i--;
      } else {
        if (/[\s()]/.test(ch)) break;
        i--;
      }
    }
  } else {
    while (i > 0) {
      const ch = text[i - 1];
      if (/[\s()]/.test(ch)) break;
      i--;
    }
  }

  return { start: i, raw: text.slice(i, cursor) };
}

function uniqueFieldDefs(tables: DbTables): { name: string; kind: string }[] {
  const map = new Map<string, { name: string; kind: string }>();
  for (const d of tables.field_def) {
    if (d.overrides_def_id !== null) continue;
    const key = d.name.toLowerCase();
    if (!map.has(key)) {
      map.set(key, { name: d.name, kind: d.kind });
    }
  }
  return [...map.values()].sort((a, b) => a.name.toLowerCase().localeCompare(b.name.toLowerCase()));
}

function scoreMatch(candidate: string, needle: string): number | null {
  if (!needle) return 0;
  const lc = candidate.toLowerCase();
  if (lc === needle) return 3;
  if (lc.startsWith(needle)) return 2;
  if (lc.includes(needle)) return 1;
  return null;
}

export function getQuerySuggestions(
  tables: DbTables,
  index: NodeIndex,
  text: string,
  cursorPos: number,
  opts?: { requirePrefix?: boolean; limit?: number },
): AutocompleteResult | null {
  const limit = opts?.limit ?? 10;
  const cursor = Math.max(0, Math.min(cursorPos, text.length));

  if (opts?.requirePrefix) {
    const trimmedStart = text.length - text.trimStart().length;
    if (!text.slice(trimmedStart).startsWith('?') || cursor <= trimmedStart) {
      return null;
    }
  }

  const { start: tokStart, raw } = findActiveToken(text, cursor);
  if (!raw) return null;

  let replaceStart = tokStart;
  let tok = raw;

  // Allow leading `?` on the very first token
  if (tokStart === text.length - text.trimStart().length && tok.startsWith('?')) {
    replaceStart += 1;
    tok = tok.slice(1);
    if (!tok) return null;
  }

  // Preserve leading negation `-`
  if (tok.startsWith('-')) {
    replaceStart += 1;
    tok = tok.slice(1);
    if (!tok) return null;
  }

  // 1. Tag completion: `#...`
  if (tok.startsWith('#')) {
    const needle = tok.slice(1).toLowerCase();
    const tags = allTags(tables, index);
    const scored: { score: number; count: number; tag: string }[] = [];
    for (const [tag, count] of tags) {
      const sc = scoreMatch(tag, needle);
      if (sc !== null) scored.push({ score: sc, count, tag });
    }
    scored.sort((a, b) => b.score - a.score || b.count - a.count || a.tag.localeCompare(b.tag));
    const items: QuerySuggestion[] = scored.slice(0, limit).map((s) => ({
      label: `#${s.tag}`,
      insert: `#${s.tag}`,
      detail: `${s.count}`,
      kind: 'tag',
    }));
    return items.length > 0 ? { replaceStart, replaceEnd: cursor, items } : null;
  }

  // 2. Prefix-based completions: `type:`, `under:`, `is:`, `has:`, `defined:`, `sort:`
  const colonIdx = tok.indexOf(':');
  if (colonIdx > 0) {
    const prefix = tok.slice(0, colonIdx).toLowerCase();
    const after = tok.slice(colonIdx + 1);
    const unquoted = after.replace(/^"/, '');
    const needle = unquoted.toLowerCase();

    if (prefix === 'type') {
      const types = allTypes(tables);
      const scored: { score: number; name: string }[] = [];
      for (const t of types) {
        const sc = scoreMatch(t.name, needle);
        if (sc !== null) scored.push({ score: sc, name: t.name });
      }
      scored.sort((a, b) => b.score - a.score || a.name.toLowerCase().localeCompare(b.name.toLowerCase()));
      const items: QuerySuggestion[] = scored.slice(0, limit).map((s) => ({
        label: `type:${quoteIfNeeded(s.name)}`,
        insert: `type:${quoteIfNeeded(s.name)}`,
        detail: 'type',
        kind: 'type',
      }));
      return items.length > 0 ? { replaceStart, replaceEnd: cursor, items } : null;
    }

    if (prefix === 'under' || prefix === 'children' || prefix === 'path') {
      const scored: { score: number; hasKids: boolean; path: string; name: string }[] = [];
      let scanned = 0;
      for (const nid of index.walk()) {
        if (++scanned > 2000) break;
        const e = index.get(nid)!;
        const path = index.path(nid);
        const scPath = scoreMatch(path, needle);
        const scName = scoreMatch(e.name, needle);
        const sc = Math.max(scPath ?? -1, scName ?? -1);
        if (sc >= 0) {
          scored.push({ score: sc, hasKids: index.hasChildren(nid), path, name: e.name });
        }
      }
      scored.sort(
        (a, b) =>
          b.score - a.score ||
          Number(b.hasKids) - Number(a.hasKids) ||
          a.path.length - b.path.length ||
          a.path.toLowerCase().localeCompare(b.path.toLowerCase()),
      );
      const items: QuerySuggestion[] = scored.slice(0, limit).map((s) => ({
        label: s.path,
        insert: `${prefix}:${quoteIfNeeded(s.path)}`,
        detail: s.hasKids ? 'branch' : 'node',
        kind: 'under',
      }));
      return items.length > 0 ? { replaceStart, replaceEnd: cursor, items } : null;
    }

    if (prefix === 'is') {
      const items: QuerySuggestion[] = [];
      for (const [flag, desc] of IS_FLAGS) {
        if (scoreMatch(flag, needle) !== null) {
          items.push({ label: `is:${flag}`, insert: `is:${flag}`, detail: desc, kind: 'flag' });
        }
      }
      return items.length > 0 ? { replaceStart, replaceEnd: cursor, items: items.slice(0, limit) } : null;
    }

    if (prefix === 'has' || prefix === 'defined') {
      const fields = uniqueFieldDefs(tables);
      const cands: { score: number; name: string; detail: string }[] = [];
      if (prefix === 'has') {
        for (const [b, desc] of HAS_BUILTINS) {
          const sc = scoreMatch(b, needle);
          if (sc !== null) cands.push({ score: sc, name: b, detail: desc });
        }
      }
      for (const f of fields) {
        const sc = scoreMatch(f.name, needle);
        if (sc !== null) cands.push({ score: sc, name: f.name, detail: f.kind });
      }
      cands.sort((a, b) => b.score - a.score || a.name.toLowerCase().localeCompare(b.name.toLowerCase()));
      const items: QuerySuggestion[] = cands.slice(0, limit).map((c) => ({
        label: `${prefix}:${quoteIfNeeded(c.name)}`,
        insert: `${prefix}:${quoteIfNeeded(c.name)}`,
        detail: c.detail,
        kind: 'field',
      }));
      return items.length > 0 ? { replaceStart, replaceEnd: cursor, items } : null;
    }

    if (prefix === 'group') {
      const desc = after.startsWith('-') || unquoted.startsWith('-');
      const rawKey = after.startsWith('-') ? after.slice(1).replace(/^"/, '') : (unquoted.startsWith('-') ? unquoted.slice(1) : unquoted);
      const keyNeedle = rawKey.toLowerCase();
      const sign = desc ? '-' : '';
      const cands: { score: number; name: string; detail: string }[] = [];
      for (const [b, d] of GROUP_BUILTINS) {
        const sc = scoreMatch(b, keyNeedle);
        if (sc !== null) cands.push({ score: sc + 1, name: b, detail: d });
      }
      for (const f of uniqueFieldDefs(tables)) {
        if (f.name.includes('"')) continue;
        const sc = scoreMatch(f.name, keyNeedle);
        if (sc !== null) cands.push({ score: sc, name: f.name, detail: f.kind });
        if (f.kind === 'date' || f.kind === 'datetime') {
          for (const unit of ['week', 'month']) {
            const sc2 = scoreMatch(`${f.name}/${unit}`, keyNeedle);
            if (sc2 !== null) cands.push({ score: sc2, name: `${f.name}/${unit}`, detail: `${f.kind} by ${unit}` });
          }
        }
      }
      cands.sort((a, b) => b.score - a.score || a.name.toLowerCase().localeCompare(b.name.toLowerCase()));
      const items: QuerySuggestion[] = cands.slice(0, limit).map((c) => ({
        label: `group:${sign}${quoteIfNeeded(c.name)}`,
        insert: `group:${sign}${quoteIfNeeded(c.name)}`,
        detail: c.detail,
        kind: 'field',
      }));
      return items.length > 0 ? { replaceStart, replaceEnd: cursor, items } : null;
    }

    if (prefix === 'sort') {
      const desc = after.startsWith('-') || unquoted.startsWith('-');
      const rawKey = after.startsWith('-') ? after.slice(1).replace(/^"/, '') : (unquoted.startsWith('-') ? unquoted.slice(1) : unquoted);
      const keyNeedle = rawKey.toLowerCase();
      const sign = desc ? '-' : '';
      const fields = uniqueFieldDefs(tables);
      const cands: { score: number; name: string; detail: string }[] = [];
      for (const [b, d] of SORT_BUILTINS) {
        const sc = scoreMatch(b, keyNeedle);
        if (sc !== null) cands.push({ score: sc, name: b, detail: d });
      }
      for (const f of fields) {
        if (f.name.includes('"')) continue;
        const sc = scoreMatch(f.name, keyNeedle);
        if (sc !== null) cands.push({ score: sc, name: f.name, detail: f.kind });
      }
      cands.sort((a, b) => b.score - a.score || a.name.toLowerCase().localeCompare(b.name.toLowerCase()));
      const items: QuerySuggestion[] = cands.slice(0, limit).map((c) => ({
        label: `sort:${sign}${quoteIfNeeded(c.name)}`,
        insert: `sort:${sign}${quoteIfNeeded(c.name)}`,
        detail: c.detail,
        kind: 'field',
      }));
      return items.length > 0 ? { replaceStart, replaceEnd: cursor, items } : null;
    }

    return null;
  }

  // 3. Bare word (no operator yet, not quoted, not uppercase boolean keyword):
  // suggest matching field names and query prefixes
  if (tok.startsWith('"') || /[=<>!~]/.test(tok) || tok === 'OR' || tok === 'AND' || tok === 'NOT') {
    return null;
  }

  const needle = tok.toLowerCase();
  const fields = uniqueFieldDefs(tables);
  const scored: { score: number; item: QuerySuggestion }[] = [];

  for (const f of fields) {
    const sc = scoreMatch(f.name, needle);
    if (sc !== null) {
      const ins = quoteIfNeeded(f.name);
      scored.push({
        score: sc + 1,
        item: { label: f.name, insert: ins, detail: f.kind, kind: 'field' },
      });
    }
  }
  for (const [mf, desc] of META_FIELDS) {
    const sc = scoreMatch(mf, needle);
    if (sc !== null && sc >= 2) {
      scored.push({
        score: sc,
        item: { label: mf, insert: mf, detail: desc, kind: 'field' },
      });
    }
  }
  for (const [pfx, desc] of QUERY_PREFIXES) {
    const sc = scoreMatch(pfx, needle);
    if (sc !== null && sc >= 2) {
      scored.push({
        score: sc,
        item: { label: pfx, insert: pfx, detail: desc, kind: 'prefix' },
      });
    }
  }

  scored.sort(
    (a, b) =>
      b.score - a.score ||
      a.item.label.toLowerCase().localeCompare(b.item.label.toLowerCase()),
  );
  const items = scored.slice(0, limit).map((s) => s.item);
  return items.length > 0 ? { replaceStart, replaceEnd: cursor, items } : null;
}

export function applyQuerySuggestion(
  text: string,
  ac: AutocompleteResult,
  item: QuerySuggestion,
): { value: string; cursor: number } {
  const before = text.slice(0, ac.replaceStart);
  const after = text.slice(ac.replaceEnd);
  const value = before + item.insert + after;
  const cursor = before.length + item.insert.length;
  return { value, cursor };
}
