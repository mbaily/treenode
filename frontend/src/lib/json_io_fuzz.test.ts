/**
 * Randomized Python-vs-JS parity & cross-engine round-trip fuzz for
 * full-fidelity JSON export/import (`src/treenode/io/json_io.py` ⇄
 * `frontend/src/lib/json_io.ts`).
 *
 * For each seed, Python builds a rich random database (all 13 field kinds,
 * multi-level types + overrides, ad-hoc fields, cleared defaults, bookmarks,
 * saved searches, voice readouts, trashed nodes, timestamps, unicode) via
 * `tests/test_fuzz_json_export.py:build_rich_db`.
 *
 * Invariants per seed:
 *  1. Whole-DB JSON export: JS `exportTablesToJson(tables)` === Python
 *     `export_text(store, "json")` (byte-for-byte identical).
 *  2. Subtree JSON export: JS `exportTablesToJson(tables, roots)` === Python
 *     `export_text(store, "json", roots)` (byte-for-byte identical).
 *  3. Cross-engine round-trip: Py export -> JS `importJsonToTables` ->
 *     `checkTables` clean, parsed tags & effective type fields match Python,
 *     JS re-export matches normalized Py export, and Python re-imports JS's
 *     re-export cleanly to the same normalized export.
 *  4. Adversarial / mangled JSON into `importJsonToTables`: never throws
 *     `TypeError`/`RangeError`, and any accepted payload produces intact tables.
 *
 * Seeds: TREENODE_FUZZ_SEEDS ("N" or "A-B"), default 0..39.
 */

import { spawn } from 'child_process';
import { resolve } from 'path';
import { describe, expect, it } from 'vitest';
import { checkTables } from './domain/check';
import { OPTION_KEYS } from './domain/fields';
import { effectiveTypeFields } from './domain/typesys';
import { NodeIndex } from './index';
import { exportTablesToJson, importJsonToTables } from './json_io';
import type { DbTables } from './types';

const REPO_ROOT = resolve(__dirname, '../../..');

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

function normalizeJsonDoc(rawText: string): Record<string, unknown> {
  const doc = JSON.parse(rawText) as Record<string, unknown>;
  const refMap = new Map<unknown, number>();

  const collect = (nodes: Record<string, unknown>[]) => {
    for (const n of nodes) {
      if ('ref' in n) refMap.set(n.ref, refMap.size);
      if (Array.isArray(n.children)) collect(n.children as Record<string, unknown>[]);
    }
  };
  if (Array.isArray(doc.nodes)) collect(doc.nodes as Record<string, unknown>[]);

  const rewrite = (nodes: Record<string, unknown>[]) => {
    for (const n of nodes) {
      if ('ref' in n) n.ref = refMap.get(n.ref);
      if (Array.isArray(n.fields)) {
        const next: Record<string, unknown>[] = [];
        for (const f of n.fields as Record<string, unknown>[]) {
          const copy = { ...f };
          if (copy.kind === 'node_link') {
            const raw = copy.value;
            let mapped = refMap.get(raw);
            if (mapped === undefined && typeof raw === 'string' && /^-?\d+$/.test(raw)) {
              mapped = refMap.get(Number(raw));
            }
            if (mapped === undefined) continue;
            copy.value = String(mapped);
          }
          next.push(copy);
        }
        n.fields = next;
      }
      if (Array.isArray(n.children)) rewrite(n.children as Record<string, unknown>[]);
    }
  };
  if (Array.isArray(doc.nodes)) rewrite(doc.nodes as Record<string, unknown>[]);
  if (Array.isArray(doc.bookmarks)) {
    for (const b of doc.bookmarks as Record<string, unknown>[]) {
      b.node = refMap.get(b.node) ?? null;
    }
  }
  return doc;
}

function jsEffectiveTypes(tables: DbTables) {
  const byId = new Map(tables.type.map((t) => [t.id, t]));
  const childTypesOf = (pid: number | null) =>
    tables.type
      .filter((t) => t.parent_id === pid)
      .sort((a, b) => a.position - b.position || a.id - b.id);
  const out: Record<string, unknown>[] = [];
  const stack = childTypesOf(null).reverse();
  while (stack.length > 0) {
    const t = stack.pop()!;
    stack.push(...childTypesOf(t.id).reverse());
    if (t.builtin) continue;
    const eff = effectiveTypeFields(tables, t.id);
    out.push({
      name: t.name,
      parent: t.parent_id ? byId.get(t.parent_id)?.name ?? null : null,
      icon: t.icon,
      color: t.color,
      child_type: t.child_type_id ? byId.get(t.child_type_id)?.name ?? null : null,
      default_tags: tables.type_default_tag
        .filter((r) => r.type_id === t.id)
        .map((r) => r.tag)
        .sort(),
      effective_fields: eff.map((d) => {
        const entry: Record<string, unknown> = { name: d.name, kind: d.kind };
        for (const k of OPTION_KEYS) entry[k] = d[k];
        return entry;
      }),
    });
  }
  return out;
}

function jsParsedTags(tables: DbTables): string[][] {
  const idx = new NodeIndex(tables.node);
  const out: string[][] = [];
  for (const nid of idx.walk()) {
    const tags = tables.node_tag
      .filter((r) => r.node_id === nid && r.source === 'parsed')
      .map((r) => r.tag)
      .sort();
    out.push(tags);
  }
  return out;
}

function corruptForJs(rnd: () => number, text: string): string {
  const doc = JSON.parse(text) as Record<string, unknown>;
  const pick = <T>(xs: T[]): T => xs[Math.floor(rnd() * xs.length)];
  const c = Math.floor(rnd() * 9);
  if (c === 0) {
    doc.version = pick([2, 99, -1, '1', true, null]);
  } else if (c === 1) {
    doc.format = pick(['other', '', null, 123]);
  } else if (c === 2) {
    doc.types = pick([123, [null], [{ name: 123 }], [{ name: 'T', fields: [null] }], [{ name: 'T', overrides: [null] }]]);
  } else if (c === 3) {
    doc.nodes = pick([123, [null], [{ name: '' }], [{ name: 'a\nb' }], [{ name: 'ok', fields: [null] }], [{ name: 'ok', children: [null] }]]);
  } else if (c === 4) {
    doc.bookmarks = pick([123, [null], [{ node: 1, letter: 'toolong' }]]);
  } else if (c === 5) {
    doc.saved_searches = pick([123, [null], [{ name: '', query: 'a' }]]);
  } else if (c === 6) {
    doc.voice_readouts = pick([123, [null], [{ name: '', query: 'a' }], [{ name: 'ok', query: 'a', max_words: -5 }]]);
  } else if (c === 7) {
    return '\ufeff' + text;
  } else {
    const cut = Math.floor(rnd() * text.length);
    return text.slice(0, cut) + pick(['}', ']', '"', 'null', ',']);
  }
  return JSON.stringify(doc);
}

const PY_GEN = `
import json, random, sys
sys.path.insert(0, "tests")
from test_fuzz_json_export import build_rich_db, effective_type_summary
from treenode.core import sync
from treenode.io import export_text

out = []
for seed in json.loads(sys.stdin.read()):
    rnd = random.Random(seed)
    s = build_rich_db(rnd)
    py_json = export_text(s, "json")
    live = list(s.index.walk())
    dead = [nid for nid in s.index.entries if not s.index.is_live(nid)]
    picks = rnd.sample(live, min(len(live), rnd.randint(1, 3))) if live else []
    py_sub = export_text(s, "json", picks) if picks else None
    py_empty_sub = export_text(s, "json", [])
    parsed_tags = [
        sorted(r["tag"] for r in s.read("SELECT tag FROM node_tag WHERE node_id=? AND source='parsed'", (nid,)))
        for nid in live
    ]
    out.append({
        "seed": seed,
        "tables": sync.get_full_snapshot(s)["tables"],
        "py_json": py_json,
        "picks": picks,
        "dead": dead[:2],
        "py_sub": py_sub,
        "py_empty_sub": py_empty_sub,
        "eff_types": effective_type_summary(s),
        "parsed_tags": parsed_tags,
    })
print(json.dumps(out))
`;

const PY_REIMPORT = `
import json, sys
sys.path.insert(0, "tests")
from test_fuzz_json_export import assert_intact, normalize_json_doc
from treenode.core.store import Store
from treenode.io import export_text, import_text

errs = []
for item in json.loads(sys.stdin.read()):
    seed = item["seed"]
    try:
        dst = Store.memory()
        import_text(dst, "json", item["js_json"])
        assert_intact(dst, f"seed={seed} py reimport of js export")
        re = export_text(dst, "json")
        if normalize_json_doc(re) != normalize_json_doc(item["py_json"]):
            errs.append(f"seed {seed}: py reimport of js export diverged from py export")
    except Exception as e:
        errs.append(f"seed {seed}: py reimport failed: {type(e).__name__}: {e}")
print(json.dumps(errs))
`;

type PySeed = {
  seed: number;
  tables: DbTables;
  py_json: string;
  picks: number[];
  dead: number[];
  py_sub: string | null;
  py_empty_sub: string;
  eff_types: unknown[];
  parsed_tags: string[][];
};

const CHUNK = 50;
const ALL = seeds();
const CHUNKS = Array.from({ length: Math.ceil(ALL.length / CHUNK) }, (_, i) => ALL.slice(i * CHUNK, (i + 1) * CHUNK));

function runPython(code: string, input: string): Promise<string> {
  return new Promise((resolvePromise, reject) => {
    const proc = spawn('uv', ['run', 'python', '-c', code], {
      cwd: REPO_ROOT,
      stdio: ['pipe', 'pipe', 'pipe'],
    });
    const out: Buffer[] = [];
    const err: Buffer[] = [];
    proc.stdout.on('data', (chunk: Buffer) => out.push(chunk));
    proc.stderr.on('data', (chunk: Buffer) => err.push(chunk));
    proc.on('error', reject);
    proc.on('close', (codeExit) => {
      if (codeExit !== 0) {
        reject(new Error(`python exited ${codeExit}: ${Buffer.concat(err).toString('utf-8')}`));
      } else {
        resolvePromise(Buffer.concat(out).toString('utf-8'));
      }
    });
    proc.stdin.end(input, 'utf-8');
  });
}

describe('Python-vs-JS parity & cross-engine fuzz: JSON full-fidelity export/import', () => {
  it.each(CHUNKS.map((c) => [c[0], c[c.length - 1], c]))(
    'seeds %i-%i: JSON full-fidelity export & import agree',
    { timeout: 600_000 },
    async (_a, _b, chunk) => {
      const raw = await runPython(PY_GEN, JSON.stringify(chunk));
      const cases = JSON.parse(raw) as PySeed[];
      const failures: string[] = [];
      const toReimportInPy: { seed: number; py_json: string; js_json: string }[] = [];

      for (const cs of cases) {
        const rnd = mulberry32(cs.seed * 2654435761 + 17);

        // 1. Whole-DB export parity (server vs offline/local JS)
        const jsJson = exportTablesToJson(cs.tables, null);
        if (jsJson !== cs.py_json) {
          failures.push(
            `seed ${cs.seed} whole-DB export mismatch:\n  js: ${jsJson.slice(0, 600)}\n  py: ${cs.py_json.slice(0, 600)}`,
          );
        }

        // 2. Subtree export parity (empty roots, live picks, and dirty roots with non-existent/dead IDs)
        const jsEmptySub = exportTablesToJson(cs.tables, []);
        if (jsEmptySub !== cs.py_empty_sub) {
          failures.push(`seed ${cs.seed} empty-roots export mismatch`);
        }
        if (cs.py_sub !== null && cs.picks.length > 0) {
          const jsSub = exportTablesToJson(cs.tables, cs.picks);
          if (jsSub !== cs.py_sub) {
            failures.push(
              `seed ${cs.seed} subtree export mismatch (picks=${JSON.stringify(cs.picks)}):\n  js: ${jsSub.slice(0, 600)}\n  py: ${cs.py_sub.slice(0, 600)}`,
            );
          }
          const dirty = [...cs.picks, 999999, ...cs.dead];
          const jsDirty = exportTablesToJson(cs.tables, dirty);
          if (jsDirty !== cs.py_sub) {
            failures.push(`seed ${cs.seed} dirty-roots export mismatch (dirty=${JSON.stringify(dirty)})`);
          }
        }

        // 3. Cross-engine round-trip: Py export -> JS import -> checks -> JS re-export -> Py import
        try {
          const imported = importJsonToTables(cs.py_json);
          const idx = new NodeIndex(imported.tables.node);
          const issues = checkTables(imported.tables, idx).filter(
            (x) => x.kind !== 'missing_required' && x.kind !== 'broken_wikilink',
          );
          if (issues.length > 0) {
            failures.push(`seed ${cs.seed} JS import integrity issues: ${JSON.stringify(issues)}`);
          }
          const gotTypes = jsEffectiveTypes(imported.tables);
          if (JSON.stringify(gotTypes) !== JSON.stringify(cs.eff_types)) {
            failures.push(
              `seed ${cs.seed} JS import effective types mismatch:\n  js: ${JSON.stringify(gotTypes)}\n  py: ${JSON.stringify(cs.eff_types)}`,
            );
          }
          const gotParsed = jsParsedTags(imported.tables);
          if (JSON.stringify(gotParsed) !== JSON.stringify(cs.parsed_tags)) {
            failures.push(
              `seed ${cs.seed} JS import parsed tags mismatch:\n  js: ${JSON.stringify(gotParsed)}\n  py: ${JSON.stringify(cs.parsed_tags)}`,
            );
          }
          const jsReExport = exportTablesToJson(imported.tables, null);
          const normJs = normalizeJsonDoc(jsReExport);
          const normPy = normalizeJsonDoc(cs.py_json);
          if (JSON.stringify(normJs) !== JSON.stringify(normPy)) {
            failures.push(
              `seed ${cs.seed} JS round-trip export diverged:\n  js: ${JSON.stringify(normJs).slice(0, 600)}\n  py: ${JSON.stringify(normPy).slice(0, 600)}`,
            );
          }
          toReimportInPy.push({ seed: cs.seed, py_json: cs.py_json, js_json: jsReExport });
        } catch (err) {
          failures.push(`seed ${cs.seed} JS import threw: ${(err as Error).stack || String(err)}`);
        }

        // 3b. Simulate offline negative temp IDs across nodes, types, field_defs, and bookmarks
        if (cs.seed % 5 === 0 && cs.tables.node.length > 0) {
          const cloned = JSON.parse(JSON.stringify(cs.tables)) as DbTables;
          let nextNeg = -1;
          const nodeRemap = new Map<number, number>();
          const typeRemap = new Map<number, number>();
          const defRemap = new Map<number, number>();
          for (const t of cloned.type) {
            if (!t.builtin && rnd() < 0.5) typeRemap.set(t.id, nextNeg--);
          }
          for (const d of cloned.field_def) {
            if (rnd() < 0.5) defRemap.set(d.id, nextNeg--);
          }
          for (const n of cloned.node) {
            if (n.deleted_at === null && n.branch_id === null && rnd() < 0.5) {
              nodeRemap.set(n.id, nextNeg--);
            }
          }
          if (nodeRemap.size > 0 || typeRemap.size > 0 || defRemap.size > 0) {
            for (const t of cloned.type) {
              if (typeRemap.has(t.id)) t.id = typeRemap.get(t.id)!;
              if (t.parent_id !== null && typeRemap.has(t.parent_id)) t.parent_id = typeRemap.get(t.parent_id)!;
              if (t.child_type_id !== null && typeRemap.has(t.child_type_id)) t.child_type_id = typeRemap.get(t.child_type_id)!;
            }
            for (const td of cloned.type_default_tag) {
              if (typeRemap.has(td.type_id)) td.type_id = typeRemap.get(td.type_id)!;
            }
            for (const n of cloned.node) {
              if (nodeRemap.has(n.id)) n.id = nodeRemap.get(n.id)!;
              if (n.parent_id !== null && nodeRemap.has(n.parent_id)) n.parent_id = nodeRemap.get(n.parent_id)!;
              if (typeRemap.has(n.type_id)) n.type_id = typeRemap.get(n.type_id)!;
            }
            for (const r of cloned.node_tag) {
              if (nodeRemap.has(r.node_id)) r.node_id = nodeRemap.get(r.node_id)!;
            }
            for (const d of cloned.field_def) {
              if (defRemap.has(d.id)) d.id = defRemap.get(d.id)!;
              if (d.owner_kind === 'node' && nodeRemap.has(d.owner_id)) d.owner_id = nodeRemap.get(d.owner_id)!;
              if (d.owner_kind === 'type' && typeRemap.has(d.owner_id)) d.owner_id = typeRemap.get(d.owner_id)!;
              if (d.overrides_def_id !== null && defRemap.has(d.overrides_def_id)) {
                d.overrides_def_id = defRemap.get(d.overrides_def_id)!;
              }
            }
            const linkDefIds = new Set(cloned.field_def.filter((d) => d.kind === 'node_link').map((d) => d.id));
            for (const fv of cloned.field_value) {
              if (nodeRemap.has(fv.node_id)) fv.node_id = nodeRemap.get(fv.node_id)!;
              if (defRemap.has(fv.field_def_id)) fv.field_def_id = defRemap.get(fv.field_def_id)!;
              if (linkDefIds.has(fv.field_def_id)) {
                const oldTarget = Number(fv.value_text);
                if (nodeRemap.has(oldTarget)) {
                  const nt = nodeRemap.get(oldTarget)!;
                  fv.value_text = String(nt);
                  fv.value_num = nt;
                }
              }
            }
            for (const b of cloned.bookmark) {
              if (nodeRemap.has(b.node_id)) b.node_id = nodeRemap.get(b.node_id)!;
            }
            const negExport = exportTablesToJson(cloned, null);
            const normNeg = normalizeJsonDoc(negExport);
            const normPy = normalizeJsonDoc(cs.py_json);
            if (JSON.stringify(normNeg) !== JSON.stringify(normPy)) {
              failures.push(`seed ${cs.seed} negative-temp-ID offline export diverged from py export`);
            }
            const negImported = importJsonToTables(negExport);
            const negRe = exportTablesToJson(negImported.tables, null);
            if (JSON.stringify(normalizeJsonDoc(negRe)) !== JSON.stringify(normPy)) {
              failures.push(`seed ${cs.seed} negative-temp-ID JS reimport diverged`);
            }
            toReimportInPy.push({ seed: cs.seed, py_json: cs.py_json, js_json: negExport });
          }
        }

        // 4. Adversarial / mangled JSON into JS importJsonToTables
        for (let i = 0; i < 3; i++) {
          const bad = corruptForJs(rnd, cs.py_json);
          try {
            const res = importJsonToTables(bad);
            const idx = new NodeIndex(res.tables.node);
            const issues = checkTables(res.tables, idx).filter(
              (x) => x.kind !== 'missing_required' && x.kind !== 'broken_wikilink',
            );
            if (issues.length > 0) {
              failures.push(`seed ${cs.seed} mangled #${i} produced corrupt tables: ${JSON.stringify(issues)}`);
            }
            // Must be exportable without crashing
            exportTablesToJson(res.tables, null);
          } catch (err) {
            if (err instanceof TypeError || err instanceof RangeError) {
              failures.push(`seed ${cs.seed} mangled #${i} threw ${err.name}: ${err.message} on ${bad.slice(0, 200)}`);
            }
          }
        }
      }

      if (toReimportInPy.length > 0) {
        const pyErrsRaw = await runPython(PY_REIMPORT, JSON.stringify(toReimportInPy));
        const pyErrs = JSON.parse(pyErrsRaw) as string[];
        failures.push(...pyErrs);
      }

      expect(
        failures.slice(0, 15).join('\n\n') + (failures.length ? `\n\n${failures.length} failures` : ''),
      ).toBe('');
    },
  );
});
