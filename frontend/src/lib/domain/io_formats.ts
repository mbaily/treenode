/**
 * Client-side OPML, Markdown, and CSV import/export for offline and local-only
 * IndexedDB databases. Matches `src/treenode/io/{opml,markdown,csv_io}.py`.
 */

import type { NodeIndex } from '../index';
import { ROOT_TYPE_ID, type DbTables, type FieldKind } from '../types';
import { canonicalText } from './fields';
import * as ops from './ops';
import { pyCasefold, sqliteNocase } from './pystr';
import { normalizeTag } from './tags';
import { allTypes } from './typesys';

// ---- Shared helpers ---------------------------------------------------------

function exportRoots(index: NodeIndex, roots?: number[] | null): number[] {
  if (roots != null) {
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
  const clean = ops.pyStrip(name ?? '');
  if (!clean) return null;
  // SQLite `WHERE name = ? COLLATE NOCASE` folds only ASCII A-Z (io/common.py).
  const key = sqliteNocase(clean);
  if (cache.has(key)) return cache.get(key)!;
  const existing = allTypes(ctx.tables).find((t) => sqliteNocase(t.name) === key);
  const tid = existing ? existing.id : ops.createType(ctx, clean, ROOT_TYPE_ID);
  cache.set(key, tid);
  return tid;
}

function safeAddManualTags(ctx: ops.OpContext, nid: number, rawTags: string[]): void {
  const valid: string[] = [];
  for (const raw of rawTags) {
    const t = ops.pyStrip(raw);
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
  checkbox?: ops.CheckboxState | null;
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
    if (it.checkbox !== undefined && it.checkbox !== null) {
      ops.applyCheckbox(ctx, nid, it.checkbox);
    }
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
  return s.replace(/&(?:#x([0-9a-fA-F]+)|#(\d+)|(quot|apos|gt|lt|amp));/g, (m, hex, dec, named) => {
    if (hex) return String.fromCodePoint(parseInt(hex, 16));
    if (dec) return String.fromCodePoint(parseInt(dec, 10));
    if (named === 'quot') return '"';
    if (named === 'apos') return "'";
    if (named === 'gt') return '>';
    if (named === 'lt') return '<';
    if (named === 'amp') return '&';
    return m;
  });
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

/** `" ".join((name.strip() or "(untitled)").splitlines())` as in src/treenode/io/opml.py. */
function opmlName(raw: string): string {
  const name = ops.pyStrip(raw) || '(untitled)';
  return name.split(/\r\n|[\n\r\v\f\x1c\x1d\x1e\x85\u2028\u2029]/).join(' ');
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
    const body = Array.from(doc.documentElement?.children ?? []).find((c) => c.tagName === 'body');
    if (!body) throw new Error('invalid OPML: no <body>');
    const items: OutlineItem[] = [];
    const visit = (el: Element, depth: number) => {
      for (const child of Array.from(el.children)) {
        if (child.tagName !== 'outline') continue;
        const name = opmlName(child.getAttribute('text') || child.getAttribute('title') || '');
        const notes = child.getAttribute('_note') ?? '';
        const tags = ops.pySplit(child.getAttribute('_tags') ?? '');
        const typeName = child.getAttribute('treenode_type') || null;
        items.push({ depth, name, notes, tags, typeName });
        visit(child, depth + 1);
      }
    };
    visit(body, 0);
    return items;
  }

  // Pure-TS OPML XML parser (for Node/Vitest tests)
  const bodyMatch = /<body\b(?:[^>"']|"[^"]*"|'[^']*')*>([\s\S]*?)<\/body>/.exec(text);
  if (!bodyMatch) {
    throw new Error('invalid OPML: no <body>');
  }
  const inner = bodyMatch[1];
  const tagRe = /<!--[\s\S]*?-->|<(\/?)outline\b((?:[^>"']|"[^"]*"|'[^']*')*?)(\/?)>/g;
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
      const name = opmlName(attrs.text || attrs.title || '');
      const notes = attrs._note ?? '';
      const tags = ops.pySplit(attrs._tags ?? '');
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
  text = text.replace(/^\ufeff/, ''); // byte-order mark, as import_text on the server
  const items = parseOpmlItems(text);
  return buildFromItems(ctx, items, parentId);
}

// =============================================================================
// Markdown outline
// =============================================================================

// Python re semantics (the server parses the same text): \s is str.isspace()
// (ops.PY_WS), `.` stops only at \n (flag s), \d is ASCII-only on both sides.
const S = `[${ops.PY_WS}]`;
const MD_HEADING_RE = new RegExp(`^(#{1,6})${S}+(.*?)${S}*#*${S}*$`, 's');
const MD_BULLET_RE = new RegExp(`^(${S}*)(?:[-*+•]|[0-9]+[.)])${S}+(.*)$`, 's');
// A notes line that is a list item once leading backslashes are removed
// (_ESCAPABLE in src/treenode/io/markdown.py: the export adds a backslash, the
// import removes one).
const MD_ESCAPABLE_RE = new RegExp(`^(${S}*)(\\\\*)((?:[-*+•]|[0-9]+[.)])${S}+[^${ops.PY_WS}])`);
const pyRstrip = ops.pyRstrip;

function escapeNote(line: string): string {
  const m = MD_ESCAPABLE_RE.exec(line);
  return m ? line.slice(0, m[1].length) + '\\' + line.slice(m[1].length) : line;
}

function unescapeNote(line: string): string {
  const m = MD_ESCAPABLE_RE.exec(line);
  return m && m[2] ? line.slice(0, m[1].length) + line.slice(m[1].length + 1) : line;
}

/** textwrap.dedent of lines with no tabs and no trailing whitespace. */
function dedent(text: string): string {
  const lines = text.split('\n');
  let minIndent: number | null = null;
  for (const l of lines) {
    if (!l) continue;
    const lead = l.length - l.replace(/^ +/, '').length;
    if (minIndent === null || lead < minIndent) minIndent = lead;
  }
  if (!minIndent) return text;
  return lines.map((l) => l.slice(minIndent!)).join('\n');
}

/** Notes under a bullet whose text starts at column `col` (_content_lines). */
function contentLines(raws: string[], col: number): string[] {
  return raws.map((raw) => {
    if (!ops.pyStrip(raw)) return '';
    const lead = raw.length - raw.replace(/^ +/, '').length;
    if (lead >= col) return raw.slice(col);
    const line = ops.expandTabs(raw, 4);
    const ind = line.length - ops.pyLstrip(line).length;
    return line.slice(Math.min(col, ind));
  });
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
    out.push(`${pad}- ${ops.escapeCheckbox(row.name)}`);
    if (row.notes) {
      const trimmed = row.notes.replace(/\n+$/, '');
      for (const line of trimmed.split('\n')) {
        out.push(ops.pyStrip(line) ? `${pad}  ${escapeNote(line)}` : '');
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
  text = text.replace(/^\ufeff/, ''); // byte-order mark, as import_text on the server
  // stack entries: [kind (0=heading, 1=bullet), level_or_indent]
  const stack: [number, number][] = [];
  const rawItems: { depth: number; name: string; raws: string[]; col: number | null }[] = [];

  const compareKey = (a: [number, number], b: [number, number]): number =>
    a[0] !== b[0] ? a[0] - b[0] : a[1] - b[1];

  const lines = text.replace(/\r\n/g, '\n').replace(/\r/g, '\n').split('\n');
  for (const raw of lines) {
    const line = pyRstrip(ops.expandTabs(raw, 4));
    const h = MD_HEADING_RE.exec(line);
    const b = h ? null : MD_BULLET_RE.exec(line);
    if ((h && ops.pyStrip(h[2])) || (b && ops.pyStrip(b[2]))) {
      const key: [number, number] = h ? [0, h[1].length] : [1, b![1].length];
      // the name from the line as written (tabs inside it kept)
      const m = (h ? MD_HEADING_RE : MD_BULLET_RE).exec(pyRstrip(raw)) ?? h ?? b!;
      const name = ops.pyStrip(m[2]);
      while (stack.length > 0 && compareKey(stack[stack.length - 1], key) >= 0) {
        stack.pop();
      }
      rawItems.push({ depth: stack.length, name, raws: [], col: b ? b[0].length - b[2].length : null });
      stack.push(key);
    } else if (rawItems.length > 0) {
      rawItems[rawItems.length - 1].raws.push(raw);
    } else if (ops.pyStrip(line)) {
      rawItems.push({ depth: 0, name: ops.pyStrip(line), raws: [], col: null });
      stack.length = 0;
    }
  }

  const built: OutlineItem[] = rawItems.map((it) => {
    const noteLines = it.col === null
      ? dedent(it.raws.map((r) => pyRstrip(ops.expandTabs(r, 4))).join('\n')).split('\n')
      : contentLines(it.raws, it.col);
    const [cleanName, checkbox] = ops.stripCheckbox(it.name);
    return {
      depth: it.depth,
      name: cleanName,
      notes: noteLines.map(unescapeNote).join('\n').replace(/^\n+|\n+$/g, ''),
      tags: [],
      typeName: null,
      checkbox,
    };
  });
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

/**
 * CSV rows exactly as Python's csv.reader (excel dialect, non-strict) reads
 * them after src/treenode/io/csv_io.py turns CRLF/CR into LF: the server
 * re-parses the text of a node.import_text op, so both must agree on every
 * input, malformed included. A blank line is an empty row ([]); a quote
 * inside an unquoted field is literal; text after a closing quote joins the
 * field; an unterminated quoted field runs to the end.
 */
function parseCsvRows(text: string): string[][] {
  const s = text.replace(/\r\n/g, '\n').replace(/\r/g, '\n');
  const rows: string[][] = [];
  const START_RECORD = 0, START_FIELD = 1, IN_FIELD = 2, IN_QUOTED = 3, QUOTE_IN_QUOTED = 4, EAT_NL = 5;
  let state = START_RECORD;
  let row: string[] = [];
  let field = '';
  let fieldLen = 0;
  const save = () => {
    row.push(field);
    field = '';
    fieldLen = 0;
  };
  const add = (c: string) => {
    field += c;
    fieldLen += 1;
  };
  // Python feeds the parser one line at a time ('\n' kept) and then an
  // end-of-line marker (EOL); a record is complete when the state is back at
  // START_RECORD after an EOL.
  const step = (c: string | null) => {
    switch (state) {
      case START_RECORD:
        if (c === null) return;
        if (c === '\n') {
          state = EAT_NL;
          return;
        }
        state = START_FIELD;
      // falls through
      case START_FIELD:
        if (c === '\n' || c === null) {
          save();
          state = c === null ? START_RECORD : EAT_NL;
        } else if (c === '"') state = IN_QUOTED;
        else if (c === ',') save();
        else {
          add(c);
          state = IN_FIELD;
        }
        return;
      case IN_FIELD:
        if (c === '\n' || c === null) {
          save();
          state = c === null ? START_RECORD : EAT_NL;
        } else if (c === ',') {
          save();
          state = START_FIELD;
        } else add(c);
        return;
      case IN_QUOTED:
        if (c === null) return;
        if (c === '"') state = QUOTE_IN_QUOTED;
        else add(c);
        return;
      case QUOTE_IN_QUOTED:
        if (c === '"') {
          add('"');
          state = IN_QUOTED;
        } else if (c === ',') {
          save();
          state = START_FIELD;
        } else if (c === '\n' || c === null) {
          save();
          state = c === null ? START_RECORD : EAT_NL;
        } else {
          add(c);
          state = IN_FIELD;
        }
        return;
      case EAT_NL:
        if (c === null) state = START_RECORD;
        return;
    }
  };
  let i = 0;
  while (i < s.length) {
    const nl = s.indexOf('\n', i);
    const end = nl < 0 ? s.length : nl + 1;
    for (const c of s.slice(i, end)) step(c);
    step(null);
    i = end;
    if (state === START_RECORD) {
      rows.push(row);
      row = [];
    }
  }
  if (fieldLen !== 0 || state === IN_QUOTED) {
    save();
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
  text = text.replace(/^\ufeff/, ''); // byte-order mark, as import_text on the server
  const parsed = parseCsvRows(text);
  if (parsed.length === 0) return [];
  const cols = parsed[0];
  if (cols.length === 0) return [];
  if (!cols.includes('name') && !cols.includes('path')) {
    throw new Error("CSV needs a 'name' or 'path' column");
  }

  const fieldCols = cols.filter((c) => !CSV_BASE_SET.has(c));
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
    if (rawRow.length === 0) continue; // blank line (csv.DictReader skips these)
    const lineno = i + 1;
    // dict(zip(cols, row)), then cols past the row's end set to '' (csv.DictReader)
    const r: Record<string, string> = Object.create(null);
    for (let c = 0; c < cols.length; c++) {
      r[cols[c]] = rawRow[c] ?? '';
    }
    const parts = r.path ? splitCsvPath(r.path) : [];
    const name = ops.pyStrip(r.name || (parts.length > 0 ? parts[parts.length - 1] : ''));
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

    const rawTags = ops.pySplit(r.tags ?? '');
    if (rawTags.length > 0) safeAddManualTags(ctx, nid, rawTags);

    const defs = new Map(ops.nodeFields(ctx.tables, nid).map((d) => [pyCasefold(d.name), d]));
    for (const col of fieldCols) {
      const raw = r[col] ?? '';
      if (raw === '') continue;
      let def = defs.get(pyCasefold(col));
      if (!def) {
        const kind: FieldKind = raw.includes('\n') ? 'text' : 'string';
        const did = ops.addFieldDef(ctx, 'node', nid, col, kind, {});
        def = ops.nodeFields(ctx.tables, nid).find((d) => d.id === did)!;
        defs.set(pyCasefold(col), def);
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
