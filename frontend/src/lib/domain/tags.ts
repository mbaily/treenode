/**
 * Hashtag parsing, normalization, matching, and rewriting.
 * Exact port of `src/treenode/core/tags.py` and `src/treenode/core/tagops.py`.
 */

import { NodeIndex } from '../index';
import type { DbTables } from '../types';
import { defaultTags } from './typesys';

const TAG_RE = /(?<![^\s(\[{"'])#([\p{L}\p{N}_@/-]+)/gu;
const FULL_TAG_RE = /^[\p{L}\p{N}_@/-]+$/u;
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
  let body = tag.trim();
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

export function tagMatches(pattern: string, tag: string): boolean {
  if (pattern.endsWith('/*')) {
    const base = pattern.slice(0, -2);
    return tag === base || tag.startsWith(base + '/');
  }
  return tag === pattern;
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
  if (!name || !name.includes('#')) return name.trim().replace(/\s+/g, ' ');
  TAG_RE.lastIndex = 0;
  const stripped = name.replace(TAG_RE, (full, body: string) =>
    clean(body) !== null ? '' : full,
  );
  return stripped.trim().split(/\s+/).filter(Boolean).join(' ');
}

export function allTags(tables: DbTables, index?: NodeIndex): [string, number][] {
  const idx = index ?? new NodeIndex(tables.node);
  const live = new Set<number>(idx.walk());
  const holders = new Map<string, Set<number>>();

  for (const r of tables.node_tag) {
    if (!live.has(r.node_id)) continue;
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
  for (const nid of live) {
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
