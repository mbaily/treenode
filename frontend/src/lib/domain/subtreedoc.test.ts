import { execFileSync } from 'node:child_process';
import path from 'node:path';
import { describe, expect, it } from 'vitest';
import { NodeIndex } from '../index';
import { emptyTables } from '../types';
import * as ops from './ops';
import * as SD from './subtreedoc';

const REPO_ROOT = path.resolve(__dirname, '../../../..');

// Mirrors TRICKY_NOTES in tests/test_subtreedoc.py.
const TRICKY_NOTES = [
  '',
  'one line',
  'trailing newline\n',
  '\n',
  '\n\nlead blanks',
  'two\n\nparas\n\n',
  '@@@ looks like a marker',
  '\\@@@ already escaped\n\\\\@@@ twice',
  '@@@',
  '# markdown heading\n## sub\n- [ ] task',
  '  indented\n\ttab',
];

function newCtx() {
  const tables = emptyTables();
  const index = new NodeIndex(tables.node);
  let nextId = 2;
  const ctx: ops.OpContext = { tables, index, allocId: () => nextId++, defaultCurrency: 'AUD' };
  const root = ops.createNode(ctx, 'Garden');
  const beds = ops.createNode(ctx, 'Beds #todo', root, null, null, 'bed notes');
  const tom = ops.createNode(ctx, 'Tomatoes', beds);
  const shed = ops.createNode(ctx, 'Shed', root, null, null, 'fix the door');
  const other = ops.createNode(ctx, 'Elsewhere');
  return { ctx, ids: { root, beds, tom, shed, other } };
}

const names = (ctx: ops.OpContext, parent: number) =>
  ctx.index.children(parent).map((i) => ctx.tables.node.find((n) => n.id === i)!.name);

function pyParseRender(texts: string[]): { secs: [number | null, number, string, string][]; rendered: string }[] {
  const script = `
import json, sys
from treenode.core import subtreedoc as SD
out = []
for t in json.load(sys.stdin):
    secs = SD.parse(t)
    out.append({"secs": [[s.id, s.depth, s.name, s.notes] for s in secs], "rendered": SD.render_sections(secs)})
print(json.dumps(out))
`;
  const out = execFileSync('uv', ['run', 'python', '-c', script], { cwd: REPO_ROOT, encoding: 'utf-8', input: JSON.stringify(texts) });
  return JSON.parse(out.trim());
}

describe('subtreedoc', () => {
  it('renders one @@@ section per node with depth indent', () => {
    const { ctx, ids } = newCtx();
    const t = SD.render(ctx, ids.root);
    expect(t.slice(t.indexOf('\n@@@ [') + 1)).toBe(
      `@@@ [${ids.root}] Garden\n\n` +
        `@@@   [${ids.beds}] Beds #todo\nbed notes\n\n` +
        `@@@     [${ids.tom}] Tomatoes\n\n` +
        `@@@   [${ids.shed}] Shed\nfix the door\n\n`,
    );
  });

  it.each(TRICKY_NOTES)('round-trips notes exactly and an unchanged save plans nothing (%j)', (notes) => {
    const { ctx, ids } = newCtx();
    ops.setNotes(ctx, ids.beds, notes);
    ops.setNotes(ctx, ids.shed, notes);
    const secs = SD.subtreeSections(ctx, ids.root);
    const text = SD.renderSections(secs);
    for (const v of [text, text.replace(/\n/g, '\r\n')]) {
      expect(SD.parse(v).map((s) => s.notes)).toEqual(secs.map((s) => s.notes));
    }
    expect(SD.planIsEmpty(SD.plan(ctx, ids.root, SD.parse(text)))).toBe(true);
  });

  it('applies renames, notes and new (nested) nodes', () => {
    const { ctx, ids } = newCtx();
    const base = SD.render(ctx, ids.root);
    const text = base
      .replace('Beds #todo\nbed notes', 'Raised beds #todo\nbed notes\nmore')
      .replace(`[${ids.tom}] Tomatoes\n`, `[${ids.tom}] Tomatoes\nwater daily\n@@@       Cherry\nsmall ones\n\n@@@     Basil\n`)
      .replace('@@@   [', '@@@   New first\n\n@@@   [');
    const p = SD.plan(ctx, ids.root, SD.parse(text), SD.parse(base));
    const { created, payload } = SD.applyPlan(ctx, p);
    expect(created).toHaveLength(3);
    expect(names(ctx, ids.root)).toEqual(['New first', 'Raised beds #todo', 'Shed']);
    expect(names(ctx, ids.beds)).toEqual(['Tomatoes', 'Basil']);
    expect(names(ctx, ids.tom)).toEqual(['Cherry']);
    expect(payload.renames).toEqual({ [ids.beds]: 'Raised beds #todo' });
    expect(Object.keys(payload.notes).map(Number).sort()).toEqual([ids.beds, ids.tom].sort());
    const cherry = payload.creates.find((c) => c.name === 'Cherry')!;
    expect(cherry.parent_id).toBe(ids.tom);
    expect(cherry.after_id).toBeNull();
    const basil = payload.creates.find((c) => c.name === 'Basil')!;
    expect(basil.after_id).toBe(ids.tom);
    expect(SD.planIsEmpty(SD.plan(ctx, ids.root, SD.parse(SD.render(ctx, ids.root))))).toBe(true);
  });

  it('writes only what changed since opening', () => {
    const { ctx, ids } = newCtx();
    const base = SD.subtreeSections(ctx, ids.root);
    const text = SD.renderSections(base).replace('fix the door', 'door fixed');
    ops.setNotes(ctx, ids.beds, 'edited elsewhere');
    ops.createNode(ctx, 'Added elsewhere', ids.root);
    const p = SD.plan(ctx, ids.root, SD.parse(text), base);
    expect([...p.notes.keys()]).toEqual([ids.shed]);
    expect(p.renames.size + p.creates.length).toBe(0);
  });

  it.each([
    ['sections removed', (t: string, i: Record<string, number>) => t.replace(`@@@     [${i.tom}] Tomatoes\n\n`, '')],
    ['moved to another parent', (t: string, i: Record<string, number>) => t.replace(`@@@     [${i.tom}]`, `@@@   [${i.tom}]`)],
    ['not in this subtree', (t: string, i: Record<string, number>) => t.replace(`[${i.tom}]`, `[${i.other}]`)],
    ['appears twice', (t: string, i: Record<string, number>) => t.replace(`[${i.shed}]`, `[${i.tom}]`)],
    ['more than one level', (t: string) => t.replace('@@@     [', '@@@       [')],
    ['two spaces per level', (t: string) => t.replace('@@@     [', '@@@    [')],
    ['only the first section', (t: string) => t.replace('@@@   [', '@@@ [')],
    ['needs a node name', (t: string) => t.replace('Tomatoes', ' ')],
    ['before the first', (t: string) => 'stray text\n' + t],
    ['the first section must be', (t: string) => t.slice(t.indexOf('@@@   ['))],
  ])('rejects: %s', (msg, change) => {
    const { ctx, ids } = newCtx();
    const text = change(SD.render(ctx, ids.root), ids);
    expect(() => SD.plan(ctx, ids.root, SD.parse(text))).toThrow(msg);
  });

  it('parses and renders exactly like Python', () => {
    const { ctx, ids } = newCtx();
    const texts = TRICKY_NOTES.map((n) => {
      ops.setNotes(ctx, ids.tom, n);
      return SD.render(ctx, ids.root);
    });
    texts.push('# c\n@@@ [5] A\nx\n@@@   B no id\n\n@@@   [-3] Temp\n@@@ [7]x\n@@@\ty', '@@@ [1]\n');
    const py = pyParseRender(texts.slice(0, -1));
    texts.slice(0, -1).forEach((t, i) => {
      const secs = SD.parse(t);
      expect(secs.map((s) => [s.id, s.depth, s.name, s.notes])).toEqual(py[i].secs);
      expect(SD.renderSections(secs)).toBe(py[i].rendered);
    });
    expect(() => SD.parse(texts[texts.length - 1])).toThrow('needs a node name');
  });
});
