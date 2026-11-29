/**
 * Edit the names and notes of a whole subtree as one plain-text document.
 * Mirrors `src/treenode/core/subtreedoc.py` (format, parse, plan — keep in
 * step; parity is checked in subtreedoc.test.ts and the Python tests).
 *
 *     @@@ [12] Garden
 *     notes for Garden
 *
 *     @@@   [13] Beds #todo
 *     notes...
 *
 *     @@@   New child of Garden
 */

import { createNode, pyStrip, renameNode, setNotes, type OpContext } from './ops';

export const MARK = '@@@';
// `s`: a name may hold U+2028 etc. (Python's `.` only stops at \n)
const MARK_RE = /^@@@(?: (?<indent> *)(?:\[(?<id>-?[0-9]+)\](?: |$))?(?<name>.*))?$/s;
const ESCAPED_RE = /^\\*@@@/;

export const HELP = `\
# Subtree notes. One '@@@ [id] name' line per node; its notes follow, verbatim.
# Edit names and notes. Add a node with a '@@@ name' line without [id], indented
# two spaces per level (under the node above it at one level less).
# Removing, reordering or re-indenting existing sections is not supported (use
# the tree). Save to apply as one undo step; save unchanged to cancel.
`;

export interface Section {
  id: number | null;
  depth: number;
  name: string;
  notes: string;
  line: number;
}

export interface Create {
  key: number;
  parentId: number | null;
  parentNew: number | null;
  afterId: number | null;
  afterNew: number | null;
  name: string;
  notes: string;
}

export interface Plan {
  renames: Map<number, string>;
  notes: Map<number, string>;
  creates: Create[];
}

export function planIsEmpty(p: Plan): boolean {
  return p.renames.size === 0 && p.notes.size === 0 && p.creates.length === 0;
}

export class SubtreeDocError extends Error {}

const escapeLine = (line: string) => (ESCAPED_RE.test(line) ? '\\' + line : line);
const unescapeLine = (line: string) => (line.startsWith('\\') && ESCAPED_RE.test(line) ? line.slice(1) : line);

export function renderSections(sections: Section[], error?: string): string {
  const out: string[] = [];
  if (error) out.push(...error.split('\n').map((l) => `# ERROR: ${l}`), '#');
  out.push(...HELP.replace(/\n$/, '').split('\n'));
  for (const s of sections) {
    const ident = s.id !== null ? `[${s.id}] ` : '';
    out.push(`${MARK} ${'  '.repeat(s.depth)}${ident}${s.name}`);
    if (s.notes !== '') out.push(...s.notes.split('\n').map(escapeLine));
    out.push('');
  }
  return out.join('\n') + '\n';
}

export function subtreeSections(ctx: Pick<OpContext, 'tables' | 'index'>, rootId: number): Section[] {
  if (!ctx.index.isLive(rootId)) throw new SubtreeDocError(`node ${rootId} is not in the tree`);
  const byId = new Map(ctx.tables.node.map((n) => [n.id, n]));
  const out: Section[] = [];
  const walk = (nid: number, depth: number) => {
    const row = byId.get(nid)!;
    out.push({ id: nid, depth, name: row.name, notes: row.notes, line: 0 });
    for (const c of ctx.index.children(nid)) walk(c, depth + 1);
  };
  walk(rootId, 0);
  return out;
}

export function render(ctx: Pick<OpContext, 'tables' | 'index'>, rootId: number, error?: string): string {
  return renderSections(subtreeSections(ctx, rootId), error);
}

export function parse(input: string): Section[] {
  let text = input.replace(/\r\n/g, '\n');
  if (text.endsWith('\n')) text = text.slice(0, -1);
  const lines = text.split('\n');
  const sections: Section[] = [];
  const bodies: string[][] = [];
  lines.forEach((line, i) => {
    const no = i + 1;
    const m = MARK_RE.exec(line);
    if (!m) {
      if (sections.length === 0) {
        if (pyStrip(line) && !pyStrip(line).startsWith('#')) {
          throw new SubtreeDocError(`line ${no}: text before the first '@@@' line (comments start with '#')`);
        }
        return;
      }
      bodies[bodies.length - 1].push(unescapeLine(line));
      return;
    }
    const indent = m.groups?.indent ?? '';
    if (indent.length % 2) throw new SubtreeDocError(`line ${no}: indent with two spaces per level`);
    const name = m.groups?.name ?? '';
    if (!pyStrip(name)) throw new SubtreeDocError(`line ${no}: a '@@@' line needs a node name`);
    const sid = m.groups?.id;
    sections.push({ id: sid ? Number(sid) : null, depth: indent.length / 2, name, notes: '', line: no });
    bodies.push([]);
  });
  sections.forEach((s, i) => {
    let body = bodies[i];
    if (body.length && body[body.length - 1] === '') body = body.slice(0, -1);
    s.notes = body.join('\n');
  });
  return sections;
}

const where = (s: Section) => (s.line ? `line ${s.line}: ` : '');

type Ref = { kind: 'old' | 'new'; id: number };
const refKey = (r: Ref) => `${r.kind}:${r.id}`;

/** What saving `doc` changes, relative to `base` (the rendered document; default: the subtree now). */
export function plan(
  ctx: Pick<OpContext, 'tables' | 'index'>,
  rootId: number,
  doc: Section[],
  base: Section[] = subtreeSections(ctx, rootId),
): Plan {
  if (doc.length === 0) throw new SubtreeDocError("the document has no '@@@' lines");
  const first = doc[0];
  if (first.id !== rootId || first.depth !== 0) {
    throw new SubtreeDocError(`${where(first)}the first section must be '[${rootId}]' with no indent`);
  }
  const baseById = new Map(base.map((s) => [s.id!, s]));
  const baseParent = new Map<number, number | null>();
  const stack: number[] = [];
  for (const s of base) {
    stack.length = s.depth;
    baseParent.set(s.id!, stack.length ? stack[stack.length - 1] : null);
    stack.push(s.id!);
  }
  const out: Plan = { renames: new Map(), notes: new Map(), creates: [] };
  const seen = new Set<number>();
  const openAt: Ref[] = [];
  const lastChild = new Map<string, Ref>();
  let prevDepth = -1;
  const order: number[] = [];
  for (const s of doc) {
    if (s.depth > prevDepth + 1) throw new SubtreeDocError(`${where(s)}indented more than one level below the line above`);
    if (s !== first && s.depth === 0) throw new SubtreeDocError(`${where(s)}only the first section can have no indent`);
    prevDepth = s.depth;
    openAt.length = s.depth;
    const parent = openAt.length ? openAt[openAt.length - 1] : null;
    let ref: Ref;
    if (s.id !== null) {
      if (seen.has(s.id)) throw new SubtreeDocError(`${where(s)}[${s.id}] appears twice`);
      seen.add(s.id);
      const b = baseById.get(s.id);
      if (!b) throw new SubtreeDocError(`${where(s)}[${s.id}] is not in this subtree`);
      const wantParent = baseParent.get(s.id)!;
      if (s !== first && (parent === null || parent.kind !== 'old' || parent.id !== wantParent)) {
        throw new SubtreeDocError(
          `${where(s)}[${s.id}] '${b.name}' moved to another parent; moving nodes is not supported`,
        );
      }
      if (!pyStrip(s.name)) throw new SubtreeDocError(`${where(s)}name cannot be empty`);
      if (s.name !== b.name) out.renames.set(s.id, s.name);
      if (s.notes !== b.notes) out.notes.set(s.id, s.notes);
      order.push(s.id);
      ref = { kind: 'old', id: s.id };
    } else {
      const prev = lastChild.get(refKey(parent!));
      const c: Create = {
        key: out.creates.length,
        parentId: parent!.kind === 'old' ? parent!.id : null,
        parentNew: parent!.kind === 'new' ? parent!.id : null,
        afterId: prev && prev.kind === 'old' ? prev.id : null,
        afterNew: prev && prev.kind === 'new' ? prev.id : null,
        name: s.name,
        notes: s.notes,
      };
      out.creates.push(c);
      ref = { kind: 'new', id: c.key };
    }
    if (parent) lastChild.set(refKey(parent), ref);
    openAt.push(ref);
  }
  const missing = base.filter((s) => !seen.has(s.id!));
  if (missing.length) {
    const names = missing.slice(0, 3).map((s) => `[${s.id}] '${s.name}'`).join(', ');
    const more = missing.length > 3 ? ` and ${missing.length - 3} more` : '';
    throw new SubtreeDocError(`sections removed: ${names}${more}; deleting nodes is not supported here (use the tree)`);
  }
  if (order.join(',') !== base.map((s) => s.id).join(',')) {
    throw new SubtreeDocError('existing sections were reordered; reordering is not supported (use the tree)');
  }
  return out;
}

/** The `node.edit_subtree` sync payload, as produced by applyPlan. */
export interface EditSubtreePayload {
  renames: Record<string, string>;
  notes: Record<string, string>;
  creates: { temp_id: number; parent_id: number; after_id: number | null; name: string; notes: string; type_id: number }[];
}

/** Apply locally; returns the new node ids (plan order) and the sync payload. */
export function applyPlan(ctx: OpContext, p: Plan): { created: number[]; payload: EditSubtreePayload } {
  const payload: EditSubtreePayload = { renames: {}, notes: {}, creates: [] };
  for (const [nid, name] of p.renames) {
    if (!ctx.index.isLive(nid)) continue;
    renameNode(ctx, nid, name);
    payload.renames[String(nid)] = name;
  }
  for (const [nid, notes] of p.notes) {
    if (!ctx.index.isLive(nid)) continue;
    setNotes(ctx, nid, notes);
    payload.notes[String(nid)] = notes;
  }
  // null = skipped (its parent is gone); ids may be negative temp ids.
  const created: (number | null)[] = [];
  for (const c of p.creates) {
    const parent = c.parentNew !== null ? created[c.parentNew] : c.parentId;
    if (parent === null || !ctx.index.isLive(parent)) {
      created.push(null);
      continue;
    }
    // A skipped sibling implies a skipped parent, so `after` is never null-by-skip here.
    const after = c.afterNew !== null ? created[c.afterNew] : c.afterId;
    const kids = ctx.index.children(parent);
    const pos = after === null ? 0 : kids.includes(after) ? kids.indexOf(after) + 1 : kids.length;
    const nid = createNode(ctx, c.name, parent, pos, null, c.notes);
    const typeId = ctx.tables.node.find((n) => n.id === nid)!.type_id;
    created.push(nid);
    payload.creates.push({ temp_id: nid, parent_id: parent, after_id: after, name: c.name, notes: c.notes, type_id: typeId });
  }
  return { created: created.filter((i): i is number => i !== null), payload };
}
