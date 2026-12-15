/**
 * Hashtag parsing, normalization, matching, and rewriting.
 * Exact port of `src/treenode/core/tags.py` and `src/treenode/core/tagops.py`.
 */

import { NodeIndex } from '../index';
import type { DbTables } from '../types';
import { PY_WS, pySplit, pyStrip } from './pystr';
import { defaultTags } from './typesys';

// Not a tag right after `](` (Markdown link target) or `[[` (wiki heading link).
// \s as Python's (pystr.PY_WS): tags parsed here must match the server's.
// Include Unicode combining marks (\p{M}) so `'İ'.toLowerCase() === 'i\u0307'`
// round-trips idempotently through normalizeTag and parseTags (matches tags.py).
const TAG_RE = new RegExp(`(?<![^${PY_WS}(\\[{"'])(?<!\\]\\()(?<!\\[\\[)#([\\p{L}\\p{N}\\p{M}_@/-]+)`, 'gu');
const FULL_TAG_RE = /^[\p{L}\p{N}\p{M}_@/-]+$/u;
const HAS_ALPHA_RE = /\p{L}/u;

function clean(body: string): string | null {
  const trimmed = body.replace(/[-/]+$/, '');
  if (!trimmed || !HAS_ALPHA_RE.test(trimmed)) return null;
  return trimmed.toLowerCase();
}

export function parseTags(text: string): string[] {
  if (!text || !text.includes('#')) return [];
  const seen = new Set<string>();
  const out: string[] = [];
  TAG_RE.lastIndex = 0;
  let m: RegExpExecArray | null;
  while ((m = TAG_RE.exec(text)) !== null) {
    const tag = clean(m[1]);
    if (tag !== null && !seen.has(tag)) {
      seen.add(tag);
      out.push(tag);
    }
  }
  return out;
}

export function normalizeTag(tag: string): string {
  let body = pyStrip(tag);
  if (body.startsWith('#')) body = body.slice(1);
  if (!FULL_TAG_RE.test(body)) {
    throw new Error(`invalid tag: ${JSON.stringify(tag)}`);
  }
  const cleaned = clean(body);
  if (cleaned === null) {
    throw new Error(`invalid tag: ${JSON.stringify(tag)}`);
  }
  return cleaned;
}

const FULL_TAG_PATTERN_RE = /^[\p{L}\p{N}\p{M}_@/*?-]+$/u;

export function normalizeTagPattern(pattern: string): string {
  let body = pyStrip(pattern);
  if (body.startsWith('#')) body = body.slice(1);
  if (!body) {
    throw new Error(`invalid tag: ${JSON.stringify(pattern)}`);
  }
  if (!body.includes('*') && !body.includes('?')) {
    return normalizeTag(body);
  }
  if (body === '*') return '*';
  if (body.endsWith('/*') && !body.slice(0, -2).includes('*') && !body.slice(0, -2).includes('?')) {
    return normalizeTag(body.slice(0, -2)) + '/*';
  }
  if (!FULL_TAG_PATTERN_RE.test(body)) {
    throw new Error(`invalid tag: ${JSON.stringify(pattern)}`);
  }
  return body.toLowerCase();
}

function globToRegex(pattern: string): RegExp {
  let out = '^';
  for (const ch of pattern) {
    if (ch === '*') out += '.*';
    else if (ch === '?') out += '.';
    else out += ch.replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
  }
  out += '$';
  return new RegExp(out, 'u');
}

export function tagMatches(pattern: string, tag: string): boolean {
  if (!tag) return false;
  const p = pattern.toLowerCase();
  const t = tag.toLowerCase();
  if (p === '*') return true;
  if (p.endsWith('/*') && !p.slice(0, -2).includes('*') && !p.slice(0, -2).includes('?')) {
    const base = p.slice(0, -2);
    return t === base || t.startsWith(base + '/');
  }
  if (p.includes('*') || p.includes('?')) {
    return globToRegex(p).test(t);
  }
  return t === p;
}

export function rewriteTags(text: string, fn: (tag: string) => string | null): string {
  if (!text || !text.includes('#')) return text;
  TAG_RE.lastIndex = 0;
  return text.replace(TAG_RE, (full, body: string) => {
    const core = body.replace(/[-/]+$/, '');
    const tag = clean(core);
    if (tag === null) return full;
    const next = fn(tag);
    if (next === null || next === tag) return full;
    return '#' + next + body.slice(core.length);
  });
}

export function stripInlineTags(name: string): string {
  if (!name || !name.includes('#')) return pySplit(name).join(' ');
  TAG_RE.lastIndex = 0;
  const stripped = name.replace(TAG_RE, (full, body: string) =>
    clean(body) !== null ? '' : full,
  );
  return pySplit(stripped).join(' ');
}

export function allTags(
  tables: DbTables,
  index?: NodeIndex,
  nodeIds?: Iterable<number> | null,
): [string, number][] {
  const idx = index ?? new NodeIndex(tables.node);
  const scope = new Set<number>();
  if (nodeIds == null) {
    for (const id of idx.walk()) scope.add(id);
  } else {
    for (const id of nodeIds) {
      if (idx.isLive(id)) scope.add(id);
    }
  }
  if (scope.size === 0) return [];
  const holders = new Map<string, Set<number>>();

  for (const r of tables.node_tag) {
    if (!scope.has(r.node_id)) continue;
    let s = holders.get(r.tag);
    if (!s) {
      s = new Set();
      holders.set(r.tag, s);
    }
    s.add(r.node_id);
  }

  const typeTagCache = new Map<number, Set<string>>();
  for (const t of tables.type) {
    typeTagCache.set(t.id, defaultTags(tables, t.id));
  }
  for (const nid of scope) {
    const tid = idx.get(nid)!.type_id;
    const ttags = typeTagCache.get(tid);
    if (ttags) {
      for (const tg of ttags) {
        let s = holders.get(tg);
        if (!s) {
          s = new Set();
          holders.set(tg, s);
        }
        s.add(nid);
      }
    }
  }

  return [...holders.entries()]
    .sort((a, b) => (a[0] < b[0] ? -1 : a[0] > b[0] ? 1 : 0))
    .map(([t, s]) => [t, s.size]);
}
