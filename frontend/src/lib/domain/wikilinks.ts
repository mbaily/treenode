/**
 * Internal wiki-style links (`[[target]]`, `[[target|alias]]`, `[[target#heading]]`)
 * and backlinks calculation.
 * Exact port of `src/treenode/core/wikilinks.py`.
 */

import { NodeIndex } from '../index';
import type { DbTables } from '../types';
import { pyCasefold, pyStrip } from './pystr';
import { stripInlineTags } from './tags';

export type LinkStatus = 'ok' | 'self_anchor' | 'ambiguous' | 'broken';

export interface WikiLink {
  raw: string;
  target: string;
  heading: string | null;
  alias: string | null;
  rawTarget: string;
  start: number;
  end: number;
}

export interface ResolvedLink {
  link: WikiLink;
  status: LinkStatus;
  nodeId: number | null;
  heading: string | null;
  candidates: number[];
}

export interface Backlink {
  sourceId: number;
  fieldDefId: number | null;
  fieldName: string | null;
}

const FENCE_RE = /^[ ]{0,3}(`{3,}|~{3,})(.*)$/;
const ID_RE = /^#(-?\d+)(?:#(.*))?$/;

export function headingSlug(text: string): string {
  // Matches Textual / GitHub heading slug algorithm
  const cleaned = text
    .trim()
    .toLowerCase()
    .replace(/[^\p{L}\p{N}\s_-]/gu, '')
    .replace(/\s+/g, '-');
  return cleaned;
}

export function resolvedLinkLabel(res: ResolvedLink, idx: NodeIndex): string {
  if (res.link.alias) return res.link.alias;
  if (res.link.target.startsWith('#') && res.status === 'ok' && res.nodeId !== null) {
    const name = idx.get(res.nodeId)?.name ?? `#${res.nodeId}`;
    return res.heading ? `${name} § ${res.heading}` : name;
  }
  if (res.link.target === '' && res.heading) return `#${res.heading}`;
  if (res.heading) return `${res.link.target}#${res.heading}`;
  return res.link.rawTarget;
}

export function parseWikilinkInner(
  inner: string,
  raw = '',
  start = 0,
  end = 0,
): WikiLink | null {
  if (!inner || inner.includes('\n') || inner.includes('\r')) return null;
  const pipeIdx = inner.indexOf('|');
  let targetPart = pipeIdx >= 0 ? inner.slice(0, pipeIdx) : inner;
  const aliasPart = pipeIdx >= 0 ? inner.slice(pipeIdx + 1) : '';
  if (pipeIdx >= 0 && targetPart.endsWith('\\')) {
    targetPart = targetPart.slice(0, -1);
  }
  const alias = pipeIdx >= 0 ? pyStrip(aliasPart) || null : null;
  const rawTarget = pyStrip(targetPart);
  if (!rawTarget) return null;

  let target: string;
  let heading: string | null;
  if (rawTarget.startsWith('#')) {
    const m = ID_RE.exec(rawTarget);
    if (m) {
      target = `#${m[1]}`;
      heading = pyStrip(m[2] ?? '') || null;
    } else {
      heading = pyStrip(rawTarget.slice(1)) || null;
      if (!heading) return null;
      target = '';
    }
  } else {
    const hashIdx = rawTarget.indexOf('#');
    target = pyStrip(hashIdx >= 0 ? rawTarget.slice(0, hashIdx) : rawTarget);
    heading = hashIdx >= 0 ? pyStrip(rawTarget.slice(hashIdx + 1)) || null : null;
    if (!target) return null;
  }
  return {
    raw: raw || `[[${inner}]]`,
    target,
    heading,
    alias,
    rawTarget,
    start,
    end,
  };
}

function fencedRanges(text: string): [number, number][] {
  const ranges: [number, number][] = [];
  let pos = 0;
  let fenceChar = '';
  let fenceLen = 0;
  let blockStart = -1;
  const lines = text.match(/[^\n]*\n|[^\n]+/g) ?? [];
  for (const line of lines) {
    const stripped = line.replace(/\r?\n$/, '');
    if (!fenceChar) {
      const m = FENCE_RE.exec(stripped);
      if (m) {
        const marker = m[1];
        const info = m[2];
        if (marker[0] === '~' || !info.includes('`')) {
          fenceChar = marker[0];
          fenceLen = marker.length;
          blockStart = pos;
        }
      }
    } else {
      const closeRe = new RegExp(`^[ ]{0,3}${fenceChar === '~' ? '~' : '`'}{${fenceLen},}[ \\t]*$`);
      if (closeRe.test(stripped)) {
        ranges.push([blockStart, pos + line.length]);
        fenceChar = '';
        fenceLen = 0;
        blockStart = -1;
      }
    }
    pos += line.length;
  }
  if (fenceChar) ranges.push([blockStart, text.length]);
  return ranges;
}

export function iterWikilinks(text: string): WikiLink[] {
  if (!text || !text.includes('[[')) return [];
  const out: WikiLink[] = [];
  const fences = fencedRanges(text);
  let fIdx = 0;
  const n = text.length;
  let i = 0;
  while (i < n) {
    while (fIdx < fences.length && fences[fIdx][1] <= i) fIdx++;
    if (fIdx < fences.length && fences[fIdx][0] <= i && i < fences[fIdx][1]) {
      i = fences[fIdx][1];
      continue;
    }
    const ch = text[i];
    if (ch === '\\' && text.startsWith('[[', i + 1)) {
      i += 3;
      continue;
    }
    if (ch === '`') {
      let j = i;
      while (j < n && text[j] === '`') j++;
      const tickLen = j - i;
      const limit = fIdx < fences.length ? fences[fIdx][0] : n;
      let k = j;
      let closed = -1;
      while (k < limit) {
        if (text[k] === '\n' && k + 1 < limit && text[k + 1] === '\n') break;
        if (text[k] === '`') {
          let k2 = k;
          while (k2 < limit && text[k2] === '`') k2++;
          if (k2 - k === tickLen) {
            closed = k2;
            break;
          }
          k = k2;
        } else {
          k++;
        }
      }
      i = closed !== -1 ? closed : j;
      continue;
    }
    if (ch === '[' && i + 1 < n && text[i + 1] === '[') {
      let lineEnd = text.indexOf('\n', i + 2);
      if (lineEnd === -1) lineEnd = n;
      if (fIdx < fences.length && fences[fIdx][0] < lineEnd) lineEnd = fences[fIdx][0];
      const close = text.indexOf(']]', i + 2);
      if (close === -1 || close >= lineEnd) {
        i += 2;
        continue;
      }
      const nested = text.indexOf('[[', i + 2);
      if (nested !== -1 && nested < close) {
        i = nested;
        continue;
      }
      const inner = text.slice(i + 2, close);
      const wl = parseWikilinkInner(inner, text.slice(i, close + 2), i, close + 2);
      if (wl) {
        out.push(wl);
        i = close + 2;
        continue;
      }
      i += 2;
      continue;
    }
    i++;
  }
  return out;
}

function matchChildren(
  idx: NodeIndex,
  parentId: number | null,
  segment: string,
  allowTagStrip = true,
): number[] {
  const kids = idx.children(parentId);
  const key = pyCasefold(segment);
  const exact = kids.filter((c) => pyCasefold(idx.get(c)!.name) === key);
  if (exact.length > 0 || !allowTagStrip) return exact;
  return kids.filter((c) => {
    const s = stripInlineTags(idx.get(c)!.name);
    return Boolean(s) && pyCasefold(s) === key;
  });
}

function matchGlobal(idx: NodeIndex, name: string, allowTagStrip = true): number[] {
  const key = pyCasefold(name);
  const exact: number[] = [];
  for (const i of idx.walk()) {
    if (pyCasefold(idx.get(i)!.name) === key) exact.push(i);
  }
  if (exact.length > 0 || !allowTagStrip) return exact;
  const out: number[] = [];
  for (const i of idx.walk()) {
    const s = stripInlineTags(idx.get(i)!.name);
    if (s && pyCasefold(s) === key) out.push(i);
  }
  return out;
}

function walkPath(
  idx: NodeIndex,
  startParent: number | null,
  segments: string[],
  allowTagStrip = true,
): number[] {
  let current: (number | null)[] = [startParent];
  for (const seg of segments) {
    if (seg === '.') continue;
    if (seg === '..') {
      const nxt: (number | null)[] = [];
      for (const cid of current) {
        if (cid === null) continue;
        const p = idx.get(cid)!.parent_id;
        if (!nxt.includes(p)) nxt.push(p);
      }
      current = nxt;
      if (current.length === 0) return [];
      continue;
    }
    const nxtIds: number[] = [];
    const seen = new Set<number>();
    for (const cid of current) {
      for (const child of matchChildren(idx, cid, seg, allowTagStrip)) {
        if (!seen.has(child)) {
          seen.add(child);
          nxtIds.push(child);
        }
      }
    }
    if (nxtIds.length === 0) return [];
    current = nxtIds;
  }
  return current.filter((c): c is number => c !== null);
}

function resolveTargetPath(
  idx: NodeIndex,
  currentNodeId: number,
  target: string,
  allowTagStrip = true,
): [LinkStatus, number | null, number[]] {
  const isAbs = target.startsWith('/');
  const isExplicitRel = target === '.' || target === '..' || target.startsWith('./') || target.startsWith('../');
  let body = isAbs ? target.slice(1) : target;
  if (body.endsWith('/') && body.length > 0) body = body.slice(0, -1);
  if (!body) return ['broken', null, []];
  const segments = body.split('/').map((s) => pyStrip(s));
  if (segments.some((s) => !s)) return ['broken', null, []];

  const start = isAbs ? null : currentNodeId;
  const matches = walkPath(idx, start, segments, allowTagStrip);
  if (matches.length === 1) return ['ok', matches[0], []];
  if (matches.length > 1) return ['ambiguous', null, matches];

  if (!isAbs && !isExplicitRel && segments.length === 1) {
    const gMatches = matchGlobal(idx, segments[0], allowTagStrip);
    if (gMatches.length === 1) return ['ok', gMatches[0], []];
    if (gMatches.length > 1) return ['ambiguous', null, gMatches];
  }
  return ['broken', null, []];
}

export function resolveWikilink(
  idx: NodeIndex,
  currentNodeId: number,
  link: WikiLink,
): ResolvedLink {
  if (link.target.startsWith('#')) {
    const nid = Number(link.target.slice(1));
    if (idx.isLive(nid)) {
      return { link, status: 'ok', nodeId: nid, heading: link.heading, candidates: [] };
    }
    return { link, status: 'broken', nodeId: null, heading: link.heading, candidates: [] };
  }
  if (link.target === '' && link.heading) {
    return { link, status: 'self_anchor', nodeId: currentNodeId, heading: link.heading, candidates: [] };
  }
  if (link.heading !== null && !link.target.startsWith('#')) {
    const [st, nid, cands] = resolveTargetPath(idx, currentNodeId, link.rawTarget, false);
    if (st === 'ok') return { link, status: 'ok', nodeId: nid, heading: null, candidates: [] };
    if (st === 'ambiguous') return { link, status: 'ambiguous', nodeId: null, heading: null, candidates: cands };
  }
  const [st, nid, cands] = resolveTargetPath(idx, currentNodeId, link.target, true);
  return { link, status: st, nodeId: nid, heading: link.heading, candidates: cands };
}

export interface ResolvedFileLink {
  status: LinkStatus;
  /** the file name the link points at, e.g. `README.md` */
  fileName: string;
  nodeId: number | null;
  candidates: number[];
  /** the `#fragment`, if any */
  heading: string | null;
}

/** A link scheme (`https:`, `mailto:`, …) or protocol-relative `//host`. */
const SCHEME_RE = /^(?:[a-zA-Z][a-zA-Z0-9+.-]*:|\/\/)/;

/** A relative file link such as `../README.md` or `docs/setup.md#install`. */
export function isFileLink(href: string): boolean {
  return href !== '' && !href.startsWith('#') && !SCHEME_RE.test(href);
}

/**
 * Notes imported from files keep links like `../README.md`, which the web app
 * can't follow. Match the file name to a node instead: a node named
 * `README.md`, else one named `README` (case-insensitive, like a wikilink).
 */
export function resolveFileLink(idx: NodeIndex, href: string): ResolvedFileLink {
  const hashAt = href.indexOf('#');
  const path = (hashAt === -1 ? href : href.slice(0, hashAt)).split('?')[0].replace(/\/+$/, '');
  const frag = hashAt === -1 ? '' : href.slice(hashAt + 1);
  const decode = (s: string) => {
    try {
      return decodeURIComponent(s);
    } catch {
      return s;
    }
  };
  const fileName = decode(path.slice(path.lastIndexOf('/') + 1)).trim();
  const heading = frag ? decode(frag) : null;
  if (!fileName || fileName === '.' || fileName === '..') {
    return { status: 'broken', fileName, nodeId: null, candidates: [], heading };
  }
  let matches = matchGlobal(idx, fileName, false);
  const dot = fileName.lastIndexOf('.');
  if (matches.length === 0 && dot > 0) matches = matchGlobal(idx, fileName.slice(0, dot), false);
  if (matches.length === 1) return { status: 'ok', fileName, nodeId: matches[0], candidates: [], heading };
  if (matches.length > 1) return { status: 'ambiguous', fileName, nodeId: null, candidates: matches, heading };
  return { status: 'broken', fileName, nodeId: null, candidates: [], heading };
}

export function backlinks(
  tables: DbTables,
  targetNodeId: number,
  index?: NodeIndex,
): Backlink[] {
  const idx = index ?? new NodeIndex(tables.node);
  if (!idx.isLive(targetNodeId)) return [];

  const seen = new Set<string>();
  const found: Backlink[] = [];
  const defById = new Map(tables.field_def.map((d) => [d.id, d]));

  const scan = (srcId: number, fdefId: number | null, fname: string | null, text: string) => {
    if (srcId === targetNodeId || !idx.isLive(srcId) || !text.includes('[[')) return;
    const key = `${srcId}:${fdefId ?? ''}`;
    if (seen.has(key)) return;
    for (const wl of iterWikilinks(text)) {
      const res = resolveWikilink(idx, srcId, wl);
      if (res.status === 'ok' && res.nodeId === targetNodeId) {
        seen.add(key);
        found.push({ sourceId: srcId, fieldDefId: fdefId, fieldName: fname });
        break;
      }
    }
  };

  for (const n of tables.node) {
    if (n.deleted_at === null && n.branch_id === null && n.notes.includes('[[')) {
      scan(n.id, null, null, n.notes);
    }
  }
  for (const fv of tables.field_value) {
    if (!fv.value_text.includes('[[')) continue;
    const fd = defById.get(fv.field_def_id);
    if (fd && fd.kind === 'text') {
      scan(fv.node_id, fd.id, fd.name, fv.value_text);
    }
  }

  found.sort((a, b) => idx.compareOrderKey(a.sourceId, b.sourceId) || (a.fieldDefId ?? 0) - (b.fieldDefId ?? 0));
  return found;
}
