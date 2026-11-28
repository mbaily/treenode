/**
 * Client-side OPML, Markdown, and CSV import/export for offline and local-only
 * IndexedDB databases. Matches `src/treenode/io/{opml,markdown,csv_io}.py`.
 */

import type { NodeIndex } from '../index';
import { ROOT_TYPE_ID, type DbTables, type FieldKind } from '../types';
import { canonicalText } from './fields';
import * as ops from './ops';
import { normalizeTag } from './tags';
import { allTypes } from './typesys';

// ---- Shared helpers ---------------------------------------------------------

function exportRoots(index: NodeIndex, roots?: number[] | null): number[] {
  if (roots && roots.length > 0) {
    return index.topmost(roots.filter((i) => index.isLive(i)));
  }
  return index.children(null);
}

function walkWithDepth(index: NodeIndex, roots: number[]): [number, number][] {
  const out: [number, number][] = [];
  const visit = (nid: number, d: number) => {
    out.push([nid, d]);
    for (const c of index.children(nid)) {
      visit(c, d + 1);
    }
  };
  for (const r of roots) visit(r, 0);
  return out;
}

function manualTagsOf(tables: DbTables, nid: number): string[] {
  return tables.node_tag
    .filter((r) => r.node_id === nid && r.source === 'manual')
    .map((r) => r.tag)
    .sort();
}

function typeNameOf(tables: DbTables, tid: number): string {
  return tables.type.find((t) => t.id === tid)?.name ?? 'Node';
}

function resolveOrCreateType(
  ctx: ops.OpContext,
  name: string | null | undefined,
  cache: Map<string, number>,
): number | null {
  const clean = (name ?? '').trim();
  if (!clean) return null;
  const key = clean.toLowerCase();
  if (cache.has(key)) return cache.get(key)!;
  const existing = allTypes(ctx.tables).find((t) => t.name.toLowerCase() === key);
  const tid = existing ? existing.id : ops.createType(ctx, clean, ROOT_TYPE_ID);
  cache.set(key, tid);
  return tid;
}

function safeAddManualTags(ctx: ops.OpContext, nid: number, rawTags: string[]): void {
  const valid: string[] = [];
  for (const raw of rawTags) {
    const t = raw.trim();
    if (!t) continue;
    try {
      valid.push(normalizeTag(t));
    } catch {
      // skip invalid tags during import, matching Python io/common.py
    }
  }
  if (valid.length > 0) {
    ops.bulkEditManualTags(ctx, [nid], valid, []);
  }
}

interface OutlineItem {
  depth: number;
  name: string;
  notes: string;
  tags: string[];
  typeName: string | null;
}

function buildFromItems(
  ctx: ops.OpContext,
  items: OutlineItem[],
  parentId: number | null,
): number[] {
  const stack: [number, number][] = []; // [depth, nodeId]
  const roots: number[] = [];
  const typeCache = new Map<string, number>();

  for (const it of items) {
    while (stack.length > 0 && stack[stack.length - 1][0] >= it.depth) {
      stack.pop();
    }
    const par = stack.length > 0 ? stack[stack.length - 1][1] : parentId;
    const tid = resolveOrCreateType(ctx, it.typeName, typeCache);
    const nid = ops.createNode(ctx, it.name, par, null, tid, it.notes);
    if (it.tags.length > 0) safeAddManualTags(ctx, nid, it.tags);
    if (par === parentId) roots.push(nid);
    stack.push([it.depth, nid]);
  }
  return roots;
}

// =============================================================================
// OPML 2.0
// =============================================================================

function escapeXml(s: string): string {
  return s
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;');
}

function escapeXmlAttr(s: string): string {
  return escapeXml(s)
    .replace(/\r/g, '&#13;')
    .replace(/\n/g, '&#10;')
    .replace(/\t/g, '&#9;');
}

function unescapeXml(s: string): string {
  return s
    .replace(/&#x([0-9a-fA-F]+);/g, (_, hex) => String.fromCodePoint(parseInt(hex, 16)))
    .replace(/&#(\d+);/g, (_, dec) => String.fromCodePoint(parseInt(dec, 10)))
    .replace(/&quot;/g, '"')
    .replace(/&apos;/g, "'")
    .replace(/&gt;/g, '>')
    .replace(/&lt;/g, '<')
    .replace(/&amp;/g, '&');
}

export function exportOpml(
  tables: DbTables,
  index: NodeIndex,
  roots?: number[] | null,
  title = 'treenode',
): string {
  const nodeById = new Map(tables.node.map((n) => [n.id, n]));
  const lines: string[] = [
    '<?xml version="1.0" encoding="UTF-8"?>',
    '<opml version="2.0">',
    '  <head>',
    `    <title>${escapeXml(title || 'treenode')}</title>`,
    '  </head>',
    '  <body>',
  ];

  const emit = (nid: number, indent: number) => {
    const row = nodeById.get(nid);
    if (!row) return;
    const pad = '  '.repeat(indent);
    const attrs: string[] = [`text="${escapeXmlAttr(row.name)}"`];
    if (row.notes) attrs.push(`_note="${escapeXmlAttr(row.notes)}"`);
    if (row.type_id !== ROOT_TYPE_ID) {
      attrs.push(`treenode_type="${escapeXmlAttr(typeNameOf(tables, row.type_id))}"`);
    }
    const tags = manualTagsOf(tables, nid);
    if (tags.length > 0) attrs.push(`_tags="${escapeXmlAttr(tags.join(' '))}"`);

    const kids = index.children(nid);
    if (kids.length === 0) {
      lines.push(`${pad}<outline ${attrs.join(' ')} />`);
    } else {
      lines.push(`${pad}<outline ${attrs.join(' ')}>`);
      for (const c of kids) emit(c, indent + 1);
      lines.push(`${pad}</outline>`);
    }
  };

  for (const r of exportRoots(index, roots)) {
    emit(r, 2);
  }
  lines.push('  </body>', '</opml>', '');
  return lines.join('\n');
}

function parseXmlAttrs(attrSrc: string): Record<string, string> {
  const attrs: Record<string, string> = {};
  const re = /([A-Za-z_][\w:.-]*)\s*=\s*(?:"([^"]*)"|'([^']*)')/g;
  let m: RegExpExecArray | null;
  while ((m = re.exec(attrSrc)) !== null) {
    attrs[m[1]] = unescapeXml(m[2] ?? m[3] ?? '');
  }
  return attrs;
}

function parseOpmlItems(text: string): OutlineItem[] {
  // Prefer browser DOMParser when available (validates well-formed XML strictly),
  // with a pure-TS fallback for Node/Vitest environments.
  if (typeof DOMParser !== 'undefined') {
    const doc = new DOMParser().parseFromString(text, 'application/xml');
    const err = doc.querySelector('parsererror');
    if (err) {
      throw new Error(`invalid OPML: ${err.textContent?.trim() || 'XML parse error'}`);
    }
    const body = doc.querySelector('body');
    if (!body) throw new Error('invalid OPML: no <body>');
    const items: OutlineItem[] = [];
    const visit = (el: Element, depth: number) => {
      for (const child of Array.from(el.children)) {
        if (child.tagName.toLowerCase() !== 'outline') continue;
        const rawName = (child.getAttribute('text') || child.getAttribute('title') || '').trim() || '(untitled)';
        const name = rawName.split(/\r?\n/).join(' ');
        const notes = child.getAttribute('_note') ?? '';
        const tags = (child.getAttribute('_tags') ?? '').trim().split(/\s+/).filter(Boolean);
        const typeName = child.getAttribute('treenode_type') || null;
        items.push({ depth, name, notes, tags, typeName });
        visit(child, depth + 1);
      }
    };
    visit(body, 0);
    return items;
  }

  // Pure-TS OPML XML parser (for Node/Vitest tests)
  const bodyMatch = /<body\b[^>]*>([\s\S]*?)<\/body>/i.exec(text);
  if (!bodyMatch) {
    throw new Error('invalid OPML: no <body>');
  }
  const inner = bodyMatch[1];
  const tagRe = /<!--[\s\S]*?-->|<(\/?)outline\b([^>]*?)(\/?)>/gi;
  const items: OutlineItem[] = [];
  let depth = 0;
  let m: RegExpExecArray | null;
  while ((m = tagRe.exec(inner)) !== null) {
    if (m[0].startsWith('<!--')) continue;
    const isClose = m[1] === '/';
    const attrSrc = m[2] ?? '';
    const selfClose = m[3] === '/';
    if (isClose) {
      depth = Math.max(0, depth - 1);
    } else {
      const attrs = parseXmlAttrs(attrSrc);
      const rawName = (attrs.text || attrs.title || '').trim() || '(untitled)';
      const name = rawName.split(/\r?\n/).join(' ');
      const notes = attrs._note ?? '';
      const tags = (attrs._tags ?? '').trim().split(/\s+/).filter(Boolean);
      const typeName = attrs.treenode_type || null;
      items.push({ depth, name, notes, tags, typeName });
      if (!selfClose) depth += 1;
    }
  }
  return items;
}

export function importOpml(
  ctx: ops.OpContext,
  text: string,
  parentId: number | null = null,
): number[] {
  const items = parseOpmlItems(text);
  return buildFromItems(ctx, items, parentId);
}

// =============================================================================
// Markdown outline
// =============================================================================

const MD_HEADING_RE = /^(#{1,6})\s+(.*?)\s*#*\s*$/;
const MD_BULLET_RE = /^(\s*)(?:[-*+•]|\d+[.)])\s+(.*)$/;

function expandTabs(line: string, tabsize = 4): string {
  let out = '';
  let col = 0;
  for (const ch of line) {
    if (ch === '\t') {
      const spaces = tabsize - (col % tabsize);
      out += ' '.repeat(spaces);
      col += spaces;
    } else {
      out += ch;
      col += 1;
    }
  }
  return out;
}

function dedent(text: string): string {
  const lines = text.split('\n');
  let minIndent: number | null = null;
  for (const l of lines) {
    if (!l.trim()) continue;
    const lead = l.length - l.trimStart().length;
    if (minIndent === null || lead < minIndent) minIndent = lead;
  }
  if (!minIndent) return text;
  return lines.map((l) => (l.trim() ? l.slice(minIndent!) : '')).join('\n');
}

export function exportMarkdown(
  tables: DbTables,
  index: NodeIndex,
  roots?: number[] | null,
): string {
  const nodeById = new Map(tables.node.map((n) => [n.id, n]));
  const out: string[] = [];
  for (const [nid, d] of walkWithDepth(index, exportRoots(index, roots))) {
    const row = nodeById.get(nid);
    if (!row) continue;
    const pad = '  '.repeat(d);
    out.push(`${pad}- ${row.name}`);
    if (row.notes) {
      const trimmed = row.notes.replace(/\n+$/, '');
      for (const line of trimmed.split('\n')) {
        out.push(line.trim() ? `${pad}  ${line}` : '');
      }
    }
  }
  return out.length > 0 ? out.join('\n') + '\n' : '';
}

export function importMarkdown(
  ctx: ops.OpContext,
  text: string,
  parentId: number | null = null,
): number[] {
  // stack entries: [kind (0=heading, 1=bullet), level_or_indent]
  const stack: [number, number][] = [];
  const rawItems: { depth: number; name: string; notes: string[] }[] = [];

  const compareKey = (a: [number, number], b: [number, number]): number =>
    a[0] !== b[0] ? a[0] - b[0] : a[1] - b[1];

  const lines = text.replace(/\r\n/g, '\n').replace(/\r/g, '\n').split('\n');
  for (const raw of lines) {
    const line = expandTabs(raw, 4).replace(/[ \t]+$/, '');
    const h = MD_HEADING_RE.exec(line);
    const b = h ? null : MD_BULLET_RE.exec(line);
    if ((h && h[2].trim()) || (b && b[2].trim())) {
      const key: [number, number] = h ? [0, h[1].length] : [1, b![1].length];
      const name = (h ? h[2] : b![2]).trim();
      while (stack.length > 0 && compareKey(stack[stack.length - 1], key) >= 0) {
        stack.pop();
      }
      rawItems.push({ depth: stack.length, name, notes: [] });
      stack.push(key);
    } else if (rawItems.length > 0) {
      rawItems[rawItems.length - 1].notes.push(line);
    } else if (line.trim()) {
      rawItems.push({ depth: 0, name: line.trim(), notes: [] });
      stack.length = 0;
    }
  }

  const built: OutlineItem[] = rawItems.map((it) => ({
    depth: it.depth,
    name: it.name,
    notes: dedent(it.notes.join('\n')).replace(/^\n+|\n+$/g, ''),
    tags: [],
    typeName: null,
  }));
  return buildFromItems(ctx, built, parentId);
}

// =============================================================================
// CSV
// =============================================================================

const CSV_BASE = ['id', 'parent_id', 'path', 'name', 'type', 'tags', 'notes'] as const;
const CSV_BASE_SET = new Set<string>(CSV_BASE);

function escapeCsvPath(name: string): string {
  return name.replace(/\\/g, '\\\\').replace(/\//g, '\\/');
}

function splitCsvPath(path: string): string[] {
  const parts: string[] = [];
  let cur = '';
  let esc = false;
  for (const ch of path) {
    if (esc) {
      cur += ch;
      esc = false;
    } else if (ch === '\\') {
      esc = true;
    } else if (ch === '/') {
      parts.push(cur);
      cur = '';
    } else {
      cur += ch;
    }
  }
  parts.push(cur);
  return parts;
}

function csvCell(val: string | number): string {
  const s = String(val);
  if (/[",\r\n]/.test(s)) {
    return `"${s.replace(/"/g, '""')}"`;
  }
  return s;
}

function parseCsvRows(text: string): string[][] {
  const rows: string[][] = [];
  let row: string[] = [];
  let field = '';
  let inQuotes = false;
  const s = text.replace(/\r\n/g, '\n').replace(/\r/g, '\n');

  for (let i = 0; i < s.length; i++) {
    const ch = s[i];
    if (inQuotes) {
      if (ch === '"') {
        if (s[i + 1] === '"') {
          field += '"';
          i += 1;
        } else {
          inQuotes = false;
        }
      } else {
        field += ch;
      }
    } else if (ch === '"') {
      inQuotes = true;
    } else if (ch === ',') {
      row.push(field);
      field = '';
    } else if (ch === '\n') {
      row.push(field);
      rows.push(row);
      row = [];
      field = '';
    } else {
      field += ch;
    }
  }
  if (field !== '' || row.length > 0) {
    row.push(field);
    rows.push(row);
  }
  return rows;
}

export function exportCsv(
  tables: DbTables,
  index: NodeIndex,
  roots?: number[] | null,
): string {
  const nodeById = new Map(tables.node.map((n) => [n.id, n]));
  const fieldCols = new Map<string, string>(); // lower -> display name
  const paths = new Map<number, string>();
  const rows: Record<string, string | number>[] = [];

  for (const [nid] of walkWithDepth(index, exportRoots(index, roots))) {
    const node = nodeById.get(nid);
    if (!node) continue;
    const own = escapeCsvPath(node.name);
    const par = node.parent_id;
    if (par !== null && !paths.has(par)) {
      const anc = [...index.ancestors(par).reverse(), par];
      paths.set(par, anc.map((i) => escapeCsvPath(index.get(i)!.name)).join('/'));
    }
    const fullPath = par === null ? own : `${paths.get(par)}/${own}`;
    paths.set(nid, fullPath);

    const row: Record<string, string | number> = {
      id: nid,
      parent_id: par ?? '',
      path: fullPath,
      name: node.name,
      type: typeNameOf(tables, node.type_id),
      tags: manualTagsOf(tables, nid)
        .map((t) => `#${t}`)
        .join(' '),
      notes: node.notes,
    };

    const defs = ops.nodeFields(tables, nid);
    const vals = ops.nodeValues(tables, nid);
    for (const d of defs) {
      if (!vals.has(d.id)) continue;
      const key = d.name.toLowerCase();
      if (!fieldCols.has(key)) fieldCols.set(key, d.name);
      row[`f:${key}`] = canonicalText(d.kind, vals.get(d.id));
    }
    rows.push(row);
  }

  const header = [...CSV_BASE, ...fieldCols.values()];
  const out: string[] = [header.map(csvCell).join(',')];
  const fKeys = [...fieldCols.keys()];
  for (const r of rows) {
    const line = [
      ...CSV_BASE.map((c) => csvCell(r[c] ?? '')),
      ...fKeys.map((k) => csvCell(r[`f:${k}`] ?? '')),
    ];
    out.push(line.join(','));
  }
  return out.join('\n') + '\n';
}

export function importCsv(
  ctx: ops.OpContext,
  text: string,
  parentId: number | null = null,
): number[] {
  const parsed = parseCsvRows(text);
  if (parsed.length === 0) return [];
  const cols = parsed[0];
  if (cols.length === 0 || (cols.length === 1 && cols[0] === '')) return [];
  if (!cols.includes('name') && !cols.includes('path')) {
    throw new Error("CSV needs a 'name' or 'path' column");
  }

  const fieldCols = cols.filter((c) => !CSV_BASE_SET.has(c) && c !== '');
  const useIds = cols.includes('id') && cols.includes('parent_id');
  const byOldId = new Map<string, number>();
  const byPath = new Map<string, number>();
  const typeCache = new Map<string, number>();
  const roots: number[] = [];

  const pathKey = (parts: string[]) => JSON.stringify(parts);

  const ensurePath = (parts: string[]): number | null => {
    if (parts.length === 0) return parentId;
    const k = pathKey(parts);
    if (!byPath.has(k)) {
      const par = ensurePath(parts.slice(0, -1));
      const nid = ops.createNode(ctx, parts[parts.length - 1], par, null, null);
      byPath.set(k, nid);
      if (par === parentId) roots.push(nid);
    }
    return byPath.get(k)!;
  };

  for (let i = 1; i < parsed.length; i++) {
    const rawRow = parsed[i];
    if (rawRow.length === 1 && rawRow[0] === '') continue;
    const lineno = i + 1;
    const r: Record<string, string> = {};
    for (let c = 0; c < cols.length; c++) {
      r[cols[c]] = rawRow[c] ?? '';
    }
    const parts = r.path ? splitCsvPath(r.path) : [];
    const name = (r.name || (parts.length > 0 ? parts[parts.length - 1] : '')).trim();
    if (!name) throw new Error(`CSV line ${lineno}: empty name`);

    let par: number | null;
    if (useIds && r.id) {
      par = r.parent_id && byOldId.has(r.parent_id) ? byOldId.get(r.parent_id)! : parentId;
    } else {
      par = ensurePath(parts.slice(0, -1));
    }

    const tid = resolveOrCreateType(ctx, r.type, typeCache);
    const nid = ops.createNode(ctx, name, par, null, tid, r.notes ?? '');
    if (par === parentId) roots.push(nid);
    if (r.id) byOldId.set(r.id, nid);
    if (parts.length > 0) byPath.set(pathKey(parts), nid);

    const rawTags = (r.tags ?? '').trim().split(/\s+/).filter(Boolean);
    if (rawTags.length > 0) safeAddManualTags(ctx, nid, rawTags);

    const defs = new Map(ops.nodeFields(ctx.tables, nid).map((d) => [d.name.toLowerCase(), d]));
    for (const col of fieldCols) {
      const raw = r[col] ?? '';
      if (raw === '') continue;
      let def = defs.get(col.toLowerCase());
      if (!def) {
        const kind: FieldKind = raw.includes('\n') ? 'text' : 'string';
        const did = ops.addFieldDef(ctx, 'node', nid, col, kind, {});
        def = ops.nodeFields(ctx.tables, nid).find((d) => d.id === did)!;
        defs.set(col.toLowerCase(), def);
      }
      try {
        ops.setFieldValue(ctx, nid, def.id, raw);
      } catch (e) {
        throw new Error(`CSV line ${lineno}, column ${JSON.stringify(col)}: ${(e as Error).message}`);
      }
    }
  }
  return roots;
}
