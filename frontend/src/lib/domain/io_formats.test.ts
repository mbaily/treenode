import { execFileSync } from 'child_process';
import { resolve } from 'path';
import { describe, expect, it } from 'vitest';
import { NodeIndex } from '../index';
import { emptyTables } from '../types';
import {
  exportCsv,
  exportMarkdown,
  exportOpml,
  importCsv,
  importMarkdown,
  importOpml,
} from './io_formats';
import * as ops from './ops';

const REPO_ROOT = resolve(__dirname, '../../../..');

function newCtx() {
  const tables = emptyTables();
  const index = new NodeIndex(tables.node);
  let nextId = 2;
  const ctx: ops.OpContext = {
    tables,
    index,
    allocId: () => nextId++,
    defaultCurrency: 'AUD',
  };
  return { tables, index, ctx };
}

function seedTree() {
  const { tables, index, ctx } = newCtx();
  const taskT = ops.createType(ctx, 'Task');
  const dScore = ops.addFieldDef(ctx, 'type', taskT, 'score', 'integer');
  const p = ops.createNode(ctx, 'Projects & Plans', null, null, null, 'Top <notes>\nLine 2');
  const c1 = ops.createNode(ctx, 'Alpha / One', p, null, taskT, 'Child notes');
  ops.bulkEditManualTags(ctx, [c1], ['work', 'urgent'], []);
  ops.setFieldValue(ctx, c1, dScore, '42');
  ops.createNode(ctx, 'Beta', p);
  return { tables, index, ctx, p, c1 };
}

describe('client-side OPML, Markdown, and CSV import/export', () => {
  it('roundtrips OPML with hierarchy, notes, types, tags, and XML escaping', () => {
    const { tables, index } = seedTree();
    const xml = exportOpml(tables, index, null, 'My DB');
    expect(xml).toContain('<opml version="2.0">');
    expect(xml).toContain('Projects &amp; Plans');
    expect(xml).toContain('treenode_type="Task"');
    expect(xml).toContain('_tags="urgent work"');

    const dest = newCtx();
    const roots = importOpml(dest.ctx, xml, null);
    expect(roots).toHaveLength(1);
    const rootNode = dest.tables.node.find((n) => n.id === roots[0])!;
    expect(rootNode.name).toBe('Projects & Plans');
    expect(rootNode.notes).toBe('Top <notes>\nLine 2');
    const kids = dest.index.children(roots[0]);
    expect(kids).toHaveLength(2);
    const alpha = dest.tables.node.find((n) => n.id === kids[0])!;
    expect(alpha.name).toBe('Alpha / One');
    expect(alpha.notes).toBe('Child notes');
    const alphaType = dest.tables.type.find((t) => t.id === alpha.type_id)!;
    expect(alphaType.name).toBe('Task');
    const alphaTags = dest.tables.node_tag
      .filter((r) => r.node_id === alpha.id && r.source === 'manual')
      .map((r) => r.tag)
      .sort();
    expect(alphaTags).toEqual(['urgent', 'work']);

    expect(() => importOpml(dest.ctx, '<notopml/>', null)).toThrow(/no <body>/i);
  });

  it('roundtrips Markdown outline and imports ATX headings + bullets + notes', () => {
    const { tables, index } = seedTree();
    const md = exportMarkdown(tables, index, null);
    expect(md).toContain('- Projects & Plans\n');
    expect(md).toContain('  - Alpha / One\n');

    const dest = newCtx();
    const roots = importMarkdown(dest.ctx, '# Heading 1\nIntro line\n\n## Sub\n- Bullet A\n  Note A\n- Bullet B\n', null);
    expect(roots).toHaveLength(1);
    const h1 = dest.tables.node.find((n) => n.id === roots[0])!;
    expect(h1.name).toBe('Heading 1');
    expect(h1.notes).toBe('Intro line');
    const subId = dest.index.children(h1.id)[0];
    expect(dest.index.get(subId)!.name).toBe('Sub');
    const bullets = dest.index.children(subId);
    expect(bullets.map((i) => dest.index.get(i)!.name)).toEqual(['Bullet A', 'Bullet B']);
    expect(dest.tables.node.find((n) => n.id === bullets[0])!.notes).toBe('Note A');
  });

  it('roundtrips CSV including escaped paths, tags, notes, and custom fields', () => {
    const { tables, index } = seedTree();
    const csv = exportCsv(tables, index, null);
    expect(csv.split('\n')[0]).toBe('id,parent_id,path,name,type,tags,notes,score');

    const dest = newCtx();
    const roots = importCsv(dest.ctx, csv, null);
    expect(roots).toHaveLength(1);
    const kids = dest.index.children(roots[0]);
    expect(kids.map((i) => dest.index.get(i)!.name)).toEqual(['Alpha / One', 'Beta']);
    const alphaId = kids[0];
    const scoreDef = ops.nodeFields(dest.tables, alphaId).find((d) => d.name === 'score')!;
    expect(ops.nodeValues(dest.tables, alphaId).get(scoreDef.id)).toBe('42');

    // Path-only CSV import (without id/parent_id) rebuilds hierarchy & unescapes \/
    const dest2 = newCtx();
    const r2 = importCsv(dest2.ctx, 'path,notes\nA/B\\/C,hi\n', null);
    expect(r2).toHaveLength(1);
    expect(dest2.index.get(r2[0])!.name).toBe('A');
    const cId = dest2.index.children(r2[0])[0];
    expect(dest2.index.get(cId)!.name).toBe('B/C');

    expect(() => importCsv(dest2.ctx, 'foo,bar\n1,2\n', null)).toThrow(/name.*path/i);
  });

  it('interoperates cleanly with Python treenode.io for OPML, Markdown, and CSV', () => {
    const { tables, index } = seedTree();
    const opml = exportOpml(tables, index);
    const md = exportMarkdown(tables, index);
    const csv = exportCsv(tables, index);

    const pyCheck = `
import json, sys
from treenode.core.store import Store
from treenode.io import import_text, export_text

payload = json.loads(sys.stdin.read())
out = {}
for fmt in ("opml", "md", "csv"):
    s = Store.memory()
    roots = import_text(s, fmt, payload[fmt])
    out[fmt] = {
        "root_count": len(roots),
        "names": [s.index.get(i).name for i in s.index.walk()],
        "reexported": export_text(s, fmt),
    }
    s.close()
print(json.dumps(out))
`;
    const raw = execFileSync('uv', ['run', 'python', '-c', pyCheck], {
      cwd: REPO_ROOT,
      input: JSON.stringify({ opml, md, csv }),
      encoding: 'utf-8',
    });
    const res = JSON.parse(raw);
    for (const fmt of ['opml', 'md', 'csv']) {
      expect(res[fmt].root_count).toBe(1);
      expect(res[fmt].names).toEqual(['Projects & Plans', 'Alpha / One', 'Beta']);
    }
    // Import Python's re-exports back into TS
    for (const [fmt, fn] of [
      ['opml', importOpml],
      ['md', importMarkdown],
      ['csv', importCsv],
    ] as const) {
      const d = newCtx();
      const ids = fn(d.ctx, res[fmt].reexported, null);
      expect(ids).toHaveLength(1);
      expect([...d.index.walk()].map((i) => d.index.get(i)!.name)).toEqual([
        'Projects & Plans',
        'Alpha / One',
        'Beta',
      ]);
    }
  });

  it('parses [ ], [x]/[X], [C]/[c] checkboxes in pasteOutline and importMarkdown and escapes literals', () => {
    // 1. Plain nodes -> ad-hoc 'completed' checkbox
    const d1 = newCtx();
    const roots = ops.pasteOutline(
      d1.ctx,
      '[ ] open\n  - [x] sub done\n[X] done\n- [C] dropped\n[c] dropped2\nplain\n',
      null,
    );
    expect(roots.map((i) => d1.index.get(i)!.name)).toEqual(['open', 'done', 'dropped', 'dropped2', 'plain']);
    const sub = d1.index.children(roots[0])[0];
    expect(d1.index.get(sub)!.name).toBe('sub done');

    const cbOf = (c: ReturnType<typeof newCtx>, nid: number) =>
      ops.checkboxStates(c.tables, nid).map(([def, st]) => [def.name, def.is_adhoc, def.allow_cancelled, st]);

    expect(cbOf(d1, roots[0])).toEqual([['completed', true, false, false]]);
    expect(cbOf(d1, sub)).toEqual([['completed', true, false, true]]);
    expect(cbOf(d1, roots[1])).toEqual([['completed', true, false, true]]);
    expect(cbOf(d1, roots[2])).toEqual([['completed', true, true, 'cancelled']]);
    expect(cbOf(d1, roots[3])).toEqual([['completed', true, true, 'cancelled']]);
    expect(cbOf(d1, roots[4])).toEqual([]);

    // 2. Typed nodes with existing checkbox field -> sets first checkbox, overrides default, enables allow_cancelled
    const d2 = newCtx();
    const taskT = ops.createType(d2.ctx, 'Task');
    ops.addFieldDef(d2.ctx, 'type', taskT, 'done', 'checkbox', { default_value: 'true' });
    const listT = ops.createType(d2.ctx, 'List');
    ops.setTypeChildType(d2.ctx, listT, taskT);
    const parent = ops.createNode(d2.ctx, 'Sprint', null, null, listT);
    const mdKids = importMarkdown(d2.ctx, '- [ ] a\n- [x] b\n- [C] c\n', parent);
    expect(mdKids.map((i) => d2.index.get(i)!.name)).toEqual(['a', 'b', 'c']);
    expect(cbOf(d2, mdKids[0])).toEqual([['done', false, true, false]]);
    expect(cbOf(d2, mdKids[1])).toEqual([['done', false, true, true]]);
    expect(cbOf(d2, mdKids[2])).toEqual([['done', false, true, 'cancelled']]);

    // 3. Literal checkbox names round-trip without creating checkboxes
    const d3 = newCtx();
    const litNames = ['[ ] literal', '[x] done lit', '[C] cancel lit', '\\[ ] esc', '- [ ] dash box', '[ ]'];
    for (const n of litNames) ops.createNode(d3.ctx, n);
    for (const [exp, imp] of [
      [() => ops.exportSubtreeText(d3.index), (ctx: ops.OpContext, t: string) => ops.pasteOutline(ctx, t, null)],
      [() => exportMarkdown(d3.tables, d3.index), (ctx: ops.OpContext, t: string) => importMarkdown(ctx, t, null)],
    ] as const) {
      const dst = newCtx();
      const ids = imp(dst.ctx, exp());
      expect(ids.map((i) => dst.index.get(i)!.name)).toEqual(litNames);
      for (const i of ids) expect(ops.checkboxStates(dst.tables, i)).toEqual([]);
    }

    // 4. pasteOutline as siblings below and above
    const d4 = newCtx();
    const p = ops.createNode(d4.ctx, 'Parent');
    const a = ops.createNode(d4.ctx, 'A', p);
    ops.createNode(d4.ctx, 'B', p);
    ops.pasteOutline(d4.ctx, '[x] X\n  SubX\n[ ] Y\n', null, { where: 'below', targetId: a });
    expect(d4.index.children(p).map((i) => d4.index.get(i)!.name)).toEqual(['A', 'X', 'Y', 'B']);
    ops.pasteOutline(d4.ctx, 'Top0\n', null, { where: 'above', targetId: a });
    expect(d4.index.children(p).map((i) => d4.index.get(i)!.name)).toEqual(['Top0', 'A', 'X', 'Y', 'B']);
  });
});
