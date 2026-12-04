/**
 * Randomized Python-vs-JS parity fuzz for the text formats and documents the
 * web client parses itself and the server parses again (sync ops
 * node.paste_outline / node.import_text / node.edit_subtree carry the raw text):
 *  - export of the same random tree (txt, md, opml, csv) is byte-identical;
 *  - import of exported and mangled text (txt, md, opml, csv) gives the same
 *    outline (depth, name, notes, tags, type), or fails in both engines;
 *  - the subtree notes document parses to the same sections (or fails in both).
 * Seeds: TREENODE_FUZZ_SEEDS ("N" or "A-B"), default 0..39; one Python call
 * runs every seed. Rerun one seed with TREENODE_FUZZ_SEEDS=7-7.
 */

import { execFileSync } from 'child_process';
import { resolve } from 'path';
import { describe, expect, it } from 'vitest';
import { NodeIndex } from '../index';
import { emptyTables, type DbTables } from '../types';
import { fuzzySearchNodes } from './fuzzy';
import { exportCsv, exportMarkdown, exportOpml, importCsv, importMarkdown, importOpml } from './io_formats';
import * as ops from './ops';
import { runGroupedQuery, runQuery } from './query';
import * as SD from './subtreedoc';

const REPO_ROOT = resolve(__dirname, '../../../..');

function seeds(): number[] {
  const spec = (process.env.TREENODE_FUZZ_SEEDS ?? '').trim();
  if (!spec) return Array.from({ length: 40 }, (_, i) => i);
  if (spec.includes('-')) {
    const [a, b] = spec.split('-').map(Number);
    return Array.from({ length: b - a + 1 }, (_, i) => a + i);
  }
  return Array.from({ length: Number(spec) }, (_, i) => i);
}

function mulberry32(seed: number) {
  let a = seed >>> 0;
  return () => {
    a = (a + 0x6d2b79f5) >>> 0;
    let t = a;
    t = Math.imul(t ^ (t >>> 15), t | 1);
    t ^= t + Math.imul(t ^ (t >>> 7), t | 61);
    return ((t ^ (t >>> 14)) >>> 0) / 4294967296;
  };
}

const NAME_BITS = [
  'alpha', 'Beta', 'gamma #x', '#lead', 'δέλτα', '日本', 'a,b', 'q"uote', "it's", '<&>', 'a/b', 'x\\y',
  '- dash', '* star', '+ plus', '1. one', '## hash', '@@@', '\\- esc', 'tab\tin', '😀', '#a/b', 'a:b',
  '(paren)', '-', '•', 'nb sp', 'zw​sp', 'ﬁ', '&amp;', ']]>', '<!-- c -->',
  '[ ] box', '[x] done', '[C] stop', '\\[ ] esc',
];
const NOTE_LINES = [
  '', 'plain', '#tag in notes', '  indented', '- [ ] task', '* item', '+ plus', '1. item', '2) item',
  '# heading', '@@@ marker', '\\@@@ esc', '\\- esc', '<b>x</b>', 'a,b,"c"', 'trailing ', '\ttab',
  '[[Alpha]]', '> quote', '```', '---', '日本語', '    deep', '   ', 'x y', '&lt;',
];
const JUNK = ['"', '<', '>', '&', '\n', ' ', '\t', ',', '{', '}', '#', '-', '\\', '\r', '@@@ ', '\r\n',
  '  ', '- ', '* ', '[ ] ', '[X] ', '[C] ', '<outline text="z">', '</outline>', '"\n', ' ', ' ', '\x85', '\x1c', '﻿'];

type TreeNode = { depth: number; name: string; notes: string; tags: string[]; task: boolean };
type Outline = [number, string, string, string[], string, [string, boolean | string][]][];

function gen(seed: number) {
  const rnd = mulberry32(seed);
  const pick = <T>(xs: T[]): T => xs[Math.floor(rnd() * xs.length)];
  const int = (a: number, b: number) => a + Math.floor(rnd() * (b - a + 1));
  const name = () => {
    const n = Array.from({ length: int(1, 3) }, () => pick(NAME_BITS)).join(' ').trim();
    return n.replace(/^[ \t]+|[ \t]+$/g, '') || 'x';
  };
  const notes = () => (rnd() < 0.4 ? '' : Array.from({ length: int(1, 5) }, () => pick(NOTE_LINES)).join('\n'));
  const tree: TreeNode[] = [];
  let depth = 0;
  for (let i = 0, n = int(1, 15); i < n; i++) {
    depth = i === 0 ? 0 : int(0, depth + 1);
    tree.push({ depth, name: name(), notes: notes(), tags: rnd() < 0.3 ? [pick(['m1', 'a/b', 'x', 'work'])] : [], task: rnd() < 0.4 });
  }
  const mangle = (text: string) => {
    const cs = [...text];
    for (let i = 0, n = int(1, 8); i < n && cs.length; i++) {
      const at = int(0, cs.length - 1);
      const r = rnd();
      if (r < 0.3) cs.splice(at, int(1, 20));
      else if (r < 0.7) cs.splice(at, 0, pick(JUNK));
      else cs.splice(at, 0, ...cs.slice(int(0, cs.length - 1), int(0, cs.length)));
    }
    return cs.join('');
  };
  return { tree, mangle, rnd };
}

function newCtx() {
  const tables = emptyTables();
  const index = new NodeIndex(tables.node);
  let nextId = 2;
  const ctx: ops.OpContext = { tables, index, allocId: () => nextId++, defaultCurrency: 'AUD' };
  return { tables, index, ctx };
}

function buildJs(tree: TreeNode[]) {
  const c = newCtx();
  const task = ops.createType(c.ctx, 'Task');
  ops.addFieldDef(c.ctx, 'type', task, 'score', 'integer');
  const stack: number[] = [];
  for (const t of tree) {
    stack.length = t.depth;
    const id = ops.createNode(c.ctx, t.name, stack.length ? stack[stack.length - 1] : null, null, t.task ? task : null, t.notes);
    if (t.tags.length) ops.bulkEditManualTags(c.ctx, [id], t.tags, []);
    stack.push(id);
  }
  return c;
}

function outlineJs(c: ReturnType<typeof newCtx>): Outline {
  const byId = new Map(c.tables.node.map((n) => [n.id, n]));
  const typeName = new Map(c.tables.type.map((t) => [t.id, t.name]));
  const out: Outline = [];
  for (const id of c.index.walk()) {
    const n = byId.get(id)!;
    const tags = c.tables.node_tag.filter((t) => t.node_id === id && t.source === 'manual').map((t) => t.tag).sort();
    const cbs: [string, boolean | string][] = ops.checkboxStates(c.tables, id).map(([d, st]) => [d.name, st]);
    out.push([c.index.ancestors(id).length, n.name, n.notes, tags, typeName.get(n.type_id) ?? '?', cbs]);
  }
  return out;
}

function importJs(fmt: string, text: string): Outline | 'error' {
  const c = newCtx();
  try {
    if (fmt === 'txt') {
      if (!ops.parseIndented(text).length) return [];
      ops.pasteOutline(c.ctx, text, null);
    } else if (fmt === 'md') importMarkdown(c.ctx, text, null);
    else if (fmt === 'opml') importOpml(c.ctx, text, null);
    else importCsv(c.ctx, text, null);
  } catch {
    return 'error';
  }
  return outlineJs(c);
}

function sectionsJs(text: string): unknown {
  try {
    return SD.parse(text).map((s) => [s.id, s.depth, s.name, s.notes]);
  } catch {
    return 'error';
  }
}

const PY = `
import json, sys
from treenode.core import ops, subtreedoc as SD, typesys as T
from treenode.core.store import Store
from treenode.errors import TreenodeError
from treenode.io import export_text, import_text

def outline(s):
    out = []
    for i in s.index.walk():
        row = s.get("node", i)
        tags = sorted(r["tag"] for r in s.read("SELECT tag FROM node_tag WHERE node_id=? AND source='manual'", (i,)))
        cbs = [[d.name, st] for d, st in ops.checkbox_states(s, i)]
        out.append([len(s.index.ancestors(i)), row["name"], row["notes"], tags, T.get_type(s, row["type_id"]).name, cbs])
    return out

res = []
for case in json.loads(sys.stdin.read()):
    s = Store.memory()
    task = ops.create_type(s, "Task")
    ops.add_field_def(s, "type", task, "score", "integer")
    stack = []
    for t in case["tree"]:
        del stack[t["depth"]:]
        nid = ops.create_node(s, t["name"], stack[-1] if stack else None, notes=t["notes"],
                              type_id=task if t["task"] else None)
        if t["tags"]:
            ops.add_manual_tags(s, [nid], t["tags"])
        stack.append(nid)
    r = {"exports": {f: export_text(s, f) for f in ("txt", "md", "opml", "csv")}, "imports": [], "docs": []}
    for fmt, text in case["texts"]:
        d = Store.memory()
        try:
            import_text(d, fmt, text)
            r["imports"].append(outline(d))
        except TreenodeError:
            r["imports"].append("error")
    for text in case["docs"]:
        try:
            r["docs"].append([[x.id, x.depth, x.name, x.notes] for x in SD.parse(text)])
        except TreenodeError:
            r["docs"].append("error")
    res.append(r)
print(json.dumps(res))
`;

/** Node ids differ between the engines (JS shares one id counter); OPML may
 * write a tab as &#9; or &#09;. */
function normExport(fmt: string, text: string): string {
  if (fmt === 'opml') return text.replace(/&#0*9;/g, '&#9;');
  if (fmt !== 'csv') return text;
  const ids = new Map<string, number>();
  const id = (x: string) => (x === '' ? '' : String(ids.get(x) ?? (ids.set(x, ids.size + 1), ids.size)));
  return text.replace(/^(\d+),(\d*),/gm, (_m, a: string, b: string) => `${id(a)},${id(b)},`);
}

// one Python call per chunk; a chunk is one test (a long synchronous test
// would starve the vitest worker's RPC)
const CHUNK = 50;
const ALL = seeds();
const CHUNKS = Array.from({ length: Math.ceil(ALL.length / CHUNK) }, (_, i) => ALL.slice(i * CHUNK, (i + 1) * CHUNK));

describe('Python-vs-JS parity fuzz: text formats and subtree document', () => {
  it.each(CHUNKS.map((c) => [c[0], c[c.length - 1], c]))('seeds %i-%i: exports, imports and documents agree', { timeout: 600_000 }, (_a, _b, chunk) => {
    const cases = (chunk as number[]).map((seed) => {
      const { tree, mangle } = gen(seed);
      const c = buildJs(tree);
      const exports: Record<string, string> = {
        txt: ops.exportSubtreeText(c.index, null),
        md: exportMarkdown(c.tables, c.index, null),
        opml: exportOpml(c.tables, c.index, null),
        csv: exportCsv(c.tables, c.index, null),
      };
      const texts: [string, string][] = [];
      for (const fmt of ['txt', 'md', 'opml', 'csv']) {
        texts.push([fmt, exports[fmt]]);
        for (let i = 0; i < 3; i++) texts.push([fmt, mangle(exports[fmt])]);
      }
      const roots = c.index.children(null);
      const doc = roots.length ? SD.render(c.ctx, roots[0]) : '';
      const docs = [doc, mangle(doc), mangle(doc)];
      return { seed, tree, c, exports, texts, docs };
    });
    const raw = execFileSync('uv', ['run', 'python', '-c', PY], {
      cwd: REPO_ROOT,
      input: JSON.stringify(cases.map(({ tree, texts, docs }) => ({ tree, texts, docs }))),
      encoding: 'utf-8',
      maxBuffer: 1 << 30,
    });
    const py = JSON.parse(raw) as { exports: Record<string, string>; imports: (Outline | 'error')[]; docs: unknown[] }[];
    const failures: string[] = [];
    cases.forEach((cs, k) => {
      const r = py[k];
      for (const fmt of Object.keys(cs.exports)) {
        if (normExport(fmt, cs.exports[fmt]) !== normExport(fmt, r.exports[fmt])) {
          failures.push(`seed ${cs.seed} export ${fmt}:\n  js ${JSON.stringify(cs.exports[fmt])}\n  py ${JSON.stringify(r.exports[fmt])}`);
        }
      }
      cs.texts.forEach(([fmt, text], i) => {
        const js = importJs(fmt, text);
        if (JSON.stringify(js) !== JSON.stringify(r.imports[i])) {
          failures.push(`seed ${cs.seed} import ${fmt} #${i}: ${JSON.stringify(text)}\n  js ${JSON.stringify(js)}\n  py ${JSON.stringify(r.imports[i])}`);
        }
      });
      cs.docs.forEach((text, i) => {
        const js = sectionsJs(text);
        if (JSON.stringify(js) !== JSON.stringify(r.docs[i])) {
          failures.push(`seed ${cs.seed} subtreedoc #${i}: ${JSON.stringify(text)}\n  js ${JSON.stringify(js)}\n  py ${JSON.stringify(r.docs[i])}`);
        }
      });
    });
    expect(failures.slice(0, 15).join('\n\n') + (failures.length ? `\n\n${failures.length} mismatches` : '')).toBe('');
  });
});

// ---- query language --------------------------------------------------------
// Python builds random databases (tests/test_fuzz_formats.py: build, rquery)
// and evaluates random queries; the JS engine must give the same ids, groups
// and fuzzy-search ranking on the same tables (the web app searches locally).

const PY_QUERY = `
import json, random, sys
from datetime import UTC, datetime
sys.path.insert(0, "tests")
from test_fuzz_formats import build, rquery
from treenode.core import sync
from treenode.core.fuzzy import fuzzy_search_nodes
from treenode.core.query import QueryError, run_grouped_query, run_query
from treenode.errors import TreenodeError

now = datetime(2026, 11, 29, 12, 0, 0, tzinfo=UTC)
out = []
for seed in json.loads(sys.stdin.read()):
    rnd = random.Random(seed * 7919 + 1)
    s = build(rnd, rnd.randint(1, 30))
    # spread created/modified over a year so date terms and buckets matter
    for i in list(s.index.entries):
        ts = datetime.fromtimestamp(1764000000 - rnd.randint(0, 400) * 86400 + rnd.randint(0, 86399), UTC)
        st = ts.strftime("%Y-%m-%dT%H:%M:%S.%f") + "Z"
        s.conn.execute("UPDATE node SET created_at=?, modified_at=? WHERE id=?", (st, st, i))
    s.conn.commit()
    live = list(s.index.walk())
    cases = []
    for _ in range(30):
        q = rquery(rnd)
        root = rnd.choice(live) if live and rnd.random() < 0.2 else None
        try:
            ids = run_query(s, q, root, now=now)
            g = run_grouped_query(s, q, root, now=now)
            groups = None if g is None else [{"label": x.label, "keys": list(x.keys), "ids": list(x.ids)} for x in g]
            cases.append({"q": q, "root": root, "ids": ids, "groups": groups})
        except TreenodeError:
            cases.append({"q": q, "root": root, "ids": "error", "groups": None})
    fuzzy = {w: fuzzy_search_nodes(s.index, w) for w in ("al", "beta", "日", "x y", "ga #", "δ")}
    out.append({"seed": seed, "tables": sync.get_full_snapshot(s)["tables"], "cases": cases, "fuzzy": fuzzy})
print(json.dumps(out))
`;

type PyQueryCase = { q: string; root: number | null; ids: number[] | 'error'; groups: unknown };

describe('Python-vs-JS parity fuzz: query language', () => {
  it.each(CHUNKS.map((c) => [c[0], c[c.length - 1], c]))('seeds %i-%i: queries agree', { timeout: 600_000 }, (_a, _b, chunk) => {
    const raw = execFileSync('uv', ['run', 'python', '-c', PY_QUERY], {
      cwd: REPO_ROOT,
      input: JSON.stringify(chunk),
      encoding: 'utf-8',
      maxBuffer: 1 << 30,
    });
    const py = JSON.parse(raw) as { seed: number; tables: DbTables; cases: PyQueryCase[]; fuzzy: Record<string, number[]> }[];
    const now = new Date('2026-11-29T12:00:00Z');
    const failures: string[] = [];
    for (const db of py) {
      const index = new NodeIndex(db.tables.node);
      for (const cs of db.cases) {
        let ids: number[] | 'error';
        let groups: unknown = null;
        try {
          ids = runQuery(db.tables, cs.q, { index, root: cs.root, now });
          groups = runGroupedQuery(db.tables, cs.q, { index, root: cs.root, now });
        } catch {
          ids = 'error';
          groups = null;
        }
        if (JSON.stringify(ids) !== JSON.stringify(cs.ids) || JSON.stringify(groups) !== JSON.stringify(cs.groups)) {
          failures.push(`seed ${db.seed} query ${JSON.stringify(cs.q)} root ${cs.root}:\n  js ${JSON.stringify(ids)} ${JSON.stringify(groups)}\n  py ${JSON.stringify(cs.ids)} ${JSON.stringify(cs.groups)}`);
        }
      }
      for (const [w, expected] of Object.entries(db.fuzzy)) {
        const got = fuzzySearchNodes(index, w);
        if (JSON.stringify(got) !== JSON.stringify(expected)) failures.push(`seed ${db.seed} fuzzy ${JSON.stringify(w)}:\n  js ${JSON.stringify(got)}\n  py ${JSON.stringify(expected)}`);
      }
    }
    expect(failures.slice(0, 15).join('\n\n') + (failures.length ? `\n\n${failures.length} mismatches` : '')).toBe('');
  });
});
