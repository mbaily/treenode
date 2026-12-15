/**
 * Python-vs-JS cross-engine parity tests: runs real Python `treenode.core`
 * on a rich fixture DB and asserts identical outputs from the TS domain engine
 * for tags, fields, typesys, rollups, fuzzy search, query language, wikilinks,
 * backlinks, and ops.
 */

import { execFileSync } from 'child_process';
import { resolve } from 'path';
import { describe, expect, it } from 'vitest';
import { NodeIndex } from '../index';
import type { DbTables, FieldKind } from '../types';
import { checkTables, repairTables } from './check';
import {
  canonicalText,
  formatFieldValue,
  parseFieldValue,
  toStorage,
  validateFieldValue,
} from './fields';
import { fuzzyScore, fuzzySearchNodes } from './fuzzy';
import { extractMarkdownOutline, renderMarkdown } from './markdown';
import * as ops from './ops';
import {
  combineQueryClause,
  combineTagQuery,
  expandDateTemplates,
  extractSearchTerms,
  matchSnippet,
  parseQuery,
  runGroupedQuery,
  runQuery,
  splitHighlightParts,
} from './query';
import { rollups } from './rollup';
import { allTags, normalizeTag, normalizeTagPattern, parseTags, tagMatches } from './tags';
import { effectiveTypeFields } from './typesys';
import { cleanNodeNameForSpeech, evaluateVoiceReadout } from './voice';
import { backlinks, headingSlug, iterWikilinks, resolveWikilink } from './wikilinks';

const REPO_ROOT = resolve(__dirname, '../../../..');

interface PyFixture {
  tables: DbTables;
  tag_parse: Record<string, string[]>;
  tag_matches: [string, string, boolean][];
  fuzzy_scores: [string, string, number | null][];
  fuzzy_queries: Record<string, number[]>;
  queries: Record<string, number[]>;
  date_templates: Record<string, string>;
  voice_clean: [string, boolean, string][];
  voice_eval: { expanded_query: string; text: string; items: { id: number; name: string; spoken: string }[] };
  combine_tag_queries: Record<string, string>;
  grouped_queries: Record<string, { label: string; keys: string[]; ids: number[] }[]>;
  rollups: Record<string, { field: string; func: string; count: number; formatted: string }[]>;
  all_tags: [string, number][];
  scoped_all_tags: [string, number][];
  wikilinks: Record<
    string,
    { raw: string; status: string; node_id: number | null; heading: string | null }[]
  >;
  backlinks: Record<string, { source_id: number; field_def_id: number | null; field_name: string | null }[]>;
  heading_slugs: Record<string, string>;
  field_roundtrips: { kind: FieldKind; input: string; storage_text: string; formatted: string; canonical: string }[];
  effective_fields: Record<string, { id: number; name: string; required: boolean; min_value: string | null }[]>;
}

const PY_SCRIPT = `
import json
from datetime import UTC, datetime
from treenode.core import fields as F, fuzzy, ops, query, rollup, sync, tagops, tags, typesys as T, voice, wikilinks
from treenode.core.store import Store

s = Store.memory()
proj_t = ops.create_type(s, "Project", icon="P", color="#60a5fa")
task_t = ops.create_type(s, "Task", parent_id=proj_t)
ops.set_type_default_tags(s, proj_t, ["proj"])
ops.set_type_default_tags(s, task_t, ["work/todo"])
f_cost = ops.add_field_def(s, "type", proj_t, "cost", "currency", rollup="sum")
f_done = ops.add_field_def(s, "type", task_t, "done", "checkbox", allow_cancelled=True)
f_due = ops.add_field_def(s, "type", task_t, "due", "date")
ops.set_field_override(s, task_t, f_cost, min_value="0", required=True)

p1 = ops.create_node(s, "Projects #active", type_id=proj_t, notes="# Overview\\n\\nSee [[Alpha#Details|A]] and [[Missing]].")
a = ops.create_node(s, "Alpha #urgent", p1, type_id=task_t, notes="## Details\\n\\nLink to [[../Beta]] and [[#1]]")
b = ops.create_node(s, "Beta Celco knife", p1, type_id=task_t, notes="Back to [[Alpha]]")
d = ops.create_node(s, "Delta open #errand", p1, type_id=task_t)
c = ops.create_node(s, "Inbox", notes="Check [[Projects/Alpha]]")
plain = ops.create_node(s, "Plain untagged or milk")

ops.set_field_value(s, a, f_cost, "12.50 USD")
ops.set_field_value(s, b, f_cost, "7.50 USD")
ops.set_field_value(s, a, f_done, "true")
ops.set_field_value(s, b, f_done, "cancelled")
# d has unset checkbox \`done\`!
ops.set_field_value(s, a, f_due, "2026-06-14")
ops.set_field_value(s, b, f_due, "2026-06-15")
ops.set_field_value(s, d, f_due, "2026-07-15")
f_num = ops.add_field_def(s, "node", a, "score", "integer", rollup="avg")
ops.set_field_value(s, a, f_num, "10")
f_num2 = ops.add_field_def(s, "node", b, "score", "integer")
ops.set_field_value(s, b, f_num2, "20")
ops.add_manual_tags(s, [c], ["home/chores"])
ops.set_bookmark(s, a, name="top")

# overlapping tag sets for group:tag / group:tagset
ops.add_manual_tags(s, [a], ["errand", "home/chores"])
ops.add_manual_tags(s, [d], ["home/chores"])

# Fixed timestamps for deterministic created/modified parity
s.conn.execute("UPDATE node SET created_at=?, modified_at=? WHERE id=?", ("2026-06-01T10:00:00Z", "2026-06-15T11:30:00Z", p1))
s.conn.execute("UPDATE node SET created_at=?, modified_at=? WHERE id=?", ("2026-06-14T10:00:00Z", "2026-06-14T10:00:00Z", a))
s.conn.execute("UPDATE node SET created_at=?, modified_at=? WHERE id=?", ("2026-06-15T09:00:00Z", "2026-06-15T09:00:00Z", b))
s.conn.execute("UPDATE node SET created_at=?, modified_at=? WHERE id=?", ("2026-05-01T10:00:00Z", "2026-05-01T10:00:00Z", d))
s.conn.execute("UPDATE node SET created_at=?, modified_at=? WHERE id=?", ("2026-06-10T10:00:00Z", "2026-06-10T10:00:00Z", c))
s.conn.execute("UPDATE node SET created_at=?, modified_at=? WHERE id=?", ("2025-06-15T10:00:00Z", "2025-06-15T10:00:00Z", plain))
s.conn.commit()

fixed_now = datetime(2026, 6, 15, 12, 0, 0, tzinfo=UTC)
snap = sync.get_full_snapshot(s)

tag_samples = [
    "hello #work/item #123 #a-b/ (#paren) foo#notatag #Test-/",
    "#alpha #beta #alpha",
    "[Tables](#tables) [[#Heading]] [#br] (#paren2) # Heading",
]
tag_match_cases = [
    ("work/*", "work"),
    ("work/*", "work/todo"),
    ("work/*", "workshop"),
    ("work", "work/todo"),
    ("work", "work"),
    ("*", "work/todo"),
    ("*", ""),
    ("*err*", "errand"),
    ("*err*", "work"),
    ("a?c", "abc"),
]
fuzzy_score_cases = [
    ("cel", "Projects/Beta Celco knife"),
    ("prj alp", "Projects/Alpha #urgent"),
    ("zzz", "Projects/Alpha"),
    ("", "Inbox"),
]
fuzzy_q = ["cel", "alp", "prj b", "inb"]
query_cases = [
    "Alpha\x85OR\x1cBeta",
    "Alpha\ufeffOR\ufeffBeta",
    'name:Alpha sort:"\x85name\x1c"',
    "#active",
    "#work/*",
    "#*",
    "-#*",
    "#*err*",
    "is:tagged",
    "-is:tagged",
    "has:tag",
    "has:notes",
    "has:children",
    "is:leaf",
    "is:root",
    "is:bookmarked",
    "type:Project",
    "type:Task",
    "-type:Task",
    "cost>10",
    "cost=12.50 USD",
    'cost="12.50 USD"',
    'cost="12.50 AUD"',
    "has:score",
    "score>=15",
    "done=false",
    "done!=true",
    "done=cancelled",
    "defined:done",
    "defined:done -has:done",
    "(#urgent OR #errand)",
    "(#urgent OR #errand) done=false",
    "-(#urgent OR #errand) type:Task",
    "NOT (#active OR #home/*)",
    "untagged or milk",
    'under:"Projects #active"',
    'children:"Projects #active"',
    'children:"Missing/Node"',
    'path:"Projects #active"',
    'path:"Projects #active/Alpha #urgent"',
    'parent:(path:"Projects #active")',
    'due={{YYYY-MM-DD}}',
    'due={{yesterday:YYYY-MM-DD}}',
    'due={{+1m:%Y-%m-%d}}',
    "notes:Details",
    "name:celco",
    "due=yesterday",
    "due=today",
    "due=+1m",
    "created=today",
    "modified>-1h",
    "created=-1y",
    "depth=0",
    "depth=1",
    "parent:(#active)",
    "child:(done=false)",
    "ancestor:(#active)",
    "descendant:(#errand)",
    "sort:name",
    "sort:-name",
    "sort:cost sort:name",
    "sort:-cost sort:name",
    "type:Task sort:-done sort:name",
]
group_cases = [
    "(#urgent OR #errand OR #home/*) group:tagset",
    "(#urgent OR #errand OR #home/*) group:-tagset",
    "(#urgent OR #errand OR #home/*) group:tag sort:name",
    "#* group:tag",
    "group:tagset",
    "is:leaf group:type",
    "is:leaf group:-parent",
    "type:Task group:done",
    "group:score",
    "group:due sort:-name",
    "group:due/week",
    "group:due/month",
    "group:-due/year",
    "group:created/month",
    "group:modified",
    "group:ancestor",
    "group:ancestor/2",
    "is:leaf group:-ancestor/2",
]
combine_cases = [
    ("work", "done=false group:tagset"),
    ("work", "#a OR #b group:-tag sort:name"),
    ("work", ""),
    ("work", "done=false"),
    ("work", "#a OR #b"),
    ("work", "#a OR #b sort:-modified"),
    ("work", "done=false sort:due"),
    ("work", "sort:name"),
]
heading_cases = ["Hello World", "Section 1: Overview!", "Foo_Bar -- Baz"]
field_cases = [
    ("string", "hello world"),
    ("integer", "1,234"),
    ("float", "3.5"),
    ("currency", "12.50 EUR"),
    ("boolean", "yes"),
    ("checkbox", "cancelled"),
    ("date", "2026-04-15"),
    ("url", "https://example.com/a"),
    ("node_link", "#2"),
]

open_ids = query.run_query(s, "done=false", now=fixed_now)

out = {
    "tables": snap["tables"],
    "tag_parse": {x: tags.parse_tags(x) for x in tag_samples},
    "tag_matches": [[p, t, tags.tag_matches(p, t)] for p, t in tag_match_cases],
    "fuzzy_scores": [[n, h, fuzzy.fuzzy_score(n, h)] for n, h in fuzzy_score_cases],
    "fuzzy_queries": {q: fuzzy.fuzzy_search_nodes(s.index, q) for q in fuzzy_q},
    "queries": {q: query.run_query(s, q, now=fixed_now) for q in query_cases},
    "date_templates": {
        tpl: query.expand_date_templates(tpl, fixed_now)
        for tpl in [
            "{{YYYY-MM-DD}}",
            "{{DD/MM/YYYY}}",
            "{{dddd, MMMM Do, YYYY}}",
            "{{YYYY-[W]WW}}",
            "{{%Y-%m-%d %a %b %-d}}",
            "{{yesterday:YYYY-MM-DD}}",
            "{{tomorrow:D MMM YY}}",
            "{{+7d:YYYY-MM-DD}}",
            "{{-1m:YYYY-MM}}",
        ]
    },
    "voice_clean": [
        [txt, skip, voice.clean_node_name_for_speech(txt, skip_tags=skip)]
        for txt in [
            "Fix fence #loyolacrt #urgent",
            "Meet at #smithst and #sydneyrd",
            "Call #dentist #checklist #password #project #microwave",
            "Drive #oakave #riverdr #parkpl #westln #marinepde #northtce #oakcres #mtwaverley",
            "Visit #StKilda with #DrSmith on #GeorgeSt #work/appt #todo2026",
            "#loyolacrt",
            "Invoice #42 (#urgent)",
        ]
        for skip in (False, True)
    ],
    "voice_eval": (
        lambda vr: {
            "expanded_query": vr.expanded_query,
            "text": vr.text,
            "items": [{"id": it.id, "name": it.name, "spoken": it.spoken} for it in vr.items],
        }
    )(voice.evaluate_voice_readout(
        s,
        {"id": 1, "name": "Tasks", "query": 'children:"Projects #active" sort:name', "max_words": 2, "position": 0},
        now=fixed_now,
    )),
    "combine_tag_queries": {f"{t}|{f}": query.combine_tag_query(t, f) for t, f in combine_cases},
    "grouped_queries": {
        q: [{"label": g.label, "keys": list(g.keys), "ids": list(g.ids)}
            for g in query.run_grouped_query(s, q, now=fixed_now)]
        for q in group_cases
    },
    "rollups": {
        str(nid): [{"field": r.field, "func": r.func, "count": r.count, "formatted": r.format()}
                   for r in rollup.rollups(s, nid)]
        for nid in (p1, a)
    },
    "all_tags": [[k, v] for k, v in tagops.all_tags(s).items()],
    "scoped_all_tags": [[k, v] for k, v in tagops.all_tags(s, node_ids=open_ids).items()],
    "wikilinks": {
        str(nid): [
            {"raw": wl.raw, "status": r.status, "node_id": r.node_id, "heading": r.heading}
            for wl in wikilinks.iter_wikilinks(s.get("node", nid)["notes"])
            for r in [wikilinks.resolve_wikilink(s, nid, wl)]
        ]
        for nid in (p1, a, b, c)
    },
    "backlinks": {
        str(nid): [{"source_id": bl.source_id, "field_def_id": bl.field_def_id, "field_name": bl.field_name}
                   for bl in wikilinks.backlinks(s, nid)]
        for nid in (p1, a, b, c)
    },
    "heading_slugs": {h: wikilinks.heading_slug(h) for h in heading_cases},
    "field_roundtrips": [
        {
            "kind": k,
            "input": inp,
            "storage_text": F.to_storage(k, v)[0],
            "formatted": F.format_value(k, v),
            "canonical": F.canonical_text(k, v),
        }
        for k, inp in field_cases
        for v in [F.parse(k, inp)]
    ],
    "effective_fields": {
        str(tid): [{"id": d.id, "name": d.name, "required": d.required, "min_value": d.min_value}
                   for d in T.effective_type_fields(s, tid)]
        for tid in (1, proj_t, task_t)
    },
}
print(json.dumps(out))
`;

function loadPythonFixture(): PyFixture {
  const raw = execFileSync('uv', ['run', 'python', '-c', PY_SCRIPT], {
    cwd: REPO_ROOT,
    encoding: 'utf-8',
  });
  return JSON.parse(raw) as PyFixture;
}

describe('Python-vs-JS Cross-Engine Parity', () => {
  const py = loadPythonFixture();
  const idx = new NodeIndex(py.tables.node);

  it('matches parseTags & tagMatches & allTags identically', () => {
    for (const [text, expected] of Object.entries(py.tag_parse)) {
      expect(parseTags(text)).toEqual(expected);
    }
    for (const [pat, tag, expected] of py.tag_matches) {
      expect(tagMatches(pat, tag)).toBe(expected);
    }
    expect(allTags(py.tables, idx)).toEqual(py.all_tags);
    const openIds = runQuery(py.tables, 'done=false', { index: idx, now: new Date('2026-06-15T12:00:00Z') });
    expect(allTags(py.tables, idx, openIds)).toEqual(py.scoped_all_tags);
    expect(normalizeTag('#Work/Sub-/')).toBe('work/sub');
    expect(normalizeTagPattern('#*')).toBe('*');
    expect(normalizeTagPattern('#*Errand*')).toBe('*errand*');
  });

  it('matches field parse / toStorage / formatValue / canonicalText identically', () => {
    for (const row of py.field_roundtrips) {
      const parsed = parseFieldValue(row.kind, row.input);
      expect(toStorage(row.kind, parsed)[0]).toBe(row.storage_text);
      expect(formatFieldValue(row.kind, parsed)).toBe(row.formatted);
      expect(canonicalText(row.kind, parsed)).toBe(row.canonical);
    }
  });

  it('matches type inheritance & field overrides identically', () => {
    for (const [tid, expected] of Object.entries(py.effective_fields)) {
      const got = effectiveTypeFields(py.tables, Number(tid)).map((d) => ({
        id: d.id,
        name: d.name,
        required: d.required,
        min_value: d.min_value,
      }));
      expect(got).toEqual(expected);
    }
  });

  it('matches fuzzyScore & fuzzySearchNodes identically', () => {
    for (const [needle, hay, expected] of py.fuzzy_scores) {
      const got = fuzzyScore(needle, hay);
      if (expected === null) {
        expect(got).toBeNull();
      } else {
        expect(got).toBeCloseTo(expected, 6);
      }
    }
    for (const [q, expected] of Object.entries(py.fuzzy_queries)) {
      expect(fuzzySearchNodes(idx, q)).toEqual(expected);
    }
  });

  it('matches query language evaluation identically', () => {
    const fixedNow = new Date('2026-06-15T12:00:00Z');
    for (const [q, expected] of Object.entries(py.queries)) {
      expect(runQuery(py.tables, q, { index: idx, now: fixedNow }), `query: ${q}`).toEqual(expected);
    }
    for (const [tpl, expected] of Object.entries(py.date_templates)) {
      expect(expandDateTemplates(tpl, fixedNow), `date template: ${tpl}`).toBe(expected);
    }
    for (const [txt, skip, expected] of py.voice_clean) {
      expect(cleanNodeNameForSpeech(txt, skip), `voice_clean: ${txt} skip=${skip}`).toBe(expected);
    }
    const vr = evaluateVoiceReadout(
      py.tables,
      { id: 1, name: 'Tasks', query: 'children:"Projects #active" sort:name', max_words: 2, position: 0 },
      { index: idx, now: fixedNow },
    );
    expect({ expanded_query: vr.expandedQuery, text: vr.text, items: vr.items }).toEqual(py.voice_eval);
    for (const [key, expected] of Object.entries(py.combine_tag_queries)) {
      const [tag, filter] = key.split('|');
      expect(combineTagQuery(tag, filter), `combine: ${key}`).toBe(expected);
    }
    for (const [q, expected] of Object.entries(py.grouped_queries)) {
      expect(runGroupedQuery(py.tables, q, { index: idx, now: fixedNow }), `grouped: ${q}`).toEqual(expected);
    }
  });

  it('matches rollups identically', () => {
    for (const [nid, expected] of Object.entries(py.rollups)) {
      const got = rollups(py.tables, Number(nid), idx).map((r) => ({
        field: r.field,
        func: r.func,
        count: r.count,
        formatted: r.formatted,
      }));
      expect(got).toEqual(expected);
    }
  });

  it('matches wikilinks resolution, backlinks, and heading slugs identically', () => {
    for (const [h, expected] of Object.entries(py.heading_slugs)) {
      expect(headingSlug(h)).toBe(expected);
    }
    for (const [nidStr, expected] of Object.entries(py.wikilinks)) {
      const nid = Number(nidStr);
      const node = py.tables.node.find((n) => n.id === nid)!;
      const got = iterWikilinks(node.notes).map((wl) => {
        const r = resolveWikilink(idx, nid, wl);
        return { raw: wl.raw, status: r.status, node_id: r.nodeId, heading: r.heading };
      });
      expect(got).toEqual(expected);
    }
    for (const [nidStr, expected] of Object.entries(py.backlinks)) {
      const got = backlinks(py.tables, Number(nidStr), idx).map((b) => ({
        source_id: b.sourceId,
        field_def_id: b.fieldDefId,
        field_name: b.fieldName,
      }));
      expect(got).toEqual(expected);
    }
  });

  it('renders Markdown + wikilinks safely without XSS', () => {
    const html = renderMarkdown('# Hi\n\n[[Alpha#Details|Go <b>safe</b>]] [bad](javascript:alert(1)) <script>x</script>', idx, 1);
    expect(html).toContain('data-md-heading="hi"');
    expect(html).toContain('data-md-scroll="details"');
    expect(html).toContain('Go &lt;b&gt;safe&lt;/b&gt;');
    expect(html).not.toContain('<script>');
    expect(html).not.toContain('href="javascript:');
  });

  it('executes local ops (create, rename, move, fields, trash, restore, types) cleanly', () => {
    const tables: DbTables = JSON.parse(JSON.stringify(py.tables));
    const localIdx = new NodeIndex(tables.node);
    let nextId = -1;
    const ctx: ops.OpContext = {
      tables,
      index: localIdx,
      allocId: () => nextId--,
      defaultCurrency: 'AUD',
    };
    const nid = ops.createNode(ctx, 'Offline Task #new', 1);
    expect(localIdx.isLive(nid)).toBe(true);
    expect(ops.effectiveTags(tables, nid).has('new')).toBe(true);
    const did = ops.addFieldDef(ctx, 'node', nid, 'priority', 'integer', { min_value: '1', max_value: '5' });
    ops.setFieldValue(ctx, nid, did, '3');
    expect(ops.nodeValues(tables, nid).get(did)).toBe(3);
    expect(() => ops.setFieldValue(ctx, nid, did, '99')).toThrow();
    ops.trashNodes(ctx, [nid]);
    expect(localIdx.isLive(nid)).toBe(false);
    ops.restoreNodes(ctx, [nid]);
    expect(localIdx.isLive(nid)).toBe(true);
    expect(validateFieldValue).toBeTypeOf('function');
  });

  it('supports Phase 1 & 2 TS domain ops (sort, bulk tags, renameTag, restoreBatch, outline, check/repair, markdown outline)', () => {
    const tables: DbTables = JSON.parse(JSON.stringify(py.tables));
    const localIdx = new NodeIndex(tables.node);
    let nextId = -1;
    const ctx: ops.OpContext = {
      tables,
      index: localIdx,
      allocId: () => nextId--,
      defaultCurrency: 'AUD',
    };

    // combineQueryClause preserves sort: and parenthesizes OR
    expect(combineQueryClause('-#done', '#a OR #b sort:name')).toBe('-#done (#a OR #b) sort:name');

    // pasteOutline + exportSubtreeText + sortChildren
    const root = ops.createNode(ctx, 'Sandbox');
    const topIds = ops.pasteOutline(ctx, 'Zebra\n  Sub B\n  Sub A\nApple\n', root);
    expect(topIds.length).toBe(2);
    expect(ops.exportSubtreeText(localIdx, [root])).toBe('Sandbox\n  Zebra\n    Sub B\n    Sub A\n  Apple\n');
    ops.sortChildren(ctx, root, 'name', false);
    expect(localIdx.children(root).map((i) => localIdx.get(i)!.name)).toEqual(['Apple', 'Zebra']);

    // bulkEditManualTags + renameTag
    ops.bulkEditManualTags(ctx, topIds, ['alpha', 'beta/sub'], []);
    expect(ops.effectiveTags(tables, topIds[0]).has('alpha')).toBe(true);
    ops.bulkEditManualTags(ctx, topIds, [], ['alpha']);
    expect(ops.effectiveTags(tables, topIds[0]).has('alpha')).toBe(false);
    const renamed = ops.renameTag(ctx, 'beta', 'gamma', true);
    expect(renamed).toBe(2);
    expect(ops.effectiveTags(tables, topIds[0]).has('gamma/sub')).toBe(true);

    // restoreBatch
    const batch = ops.trashNodes(ctx, topIds);
    expect(batch).not.toBeNull();
    expect(localIdx.isLive(topIds[0])).toBe(false);
    const restored = ops.restoreBatch(ctx, batch!);
    expect(restored.ids.length).toBe(2);
    expect(localIdx.isLive(topIds[0])).toBe(true);
    expect(localIdx.isLive(topIds[1])).toBe(true);

    // setBookmarkLetter
    const bid = ops.setBookmark(ctx, root, { name: 'Box' });
    ops.setBookmarkLetter(ctx, bid, 'z');
    expect(tables.bookmark.find((b) => b.id === bid)?.letter).toBe('z');

    // checkTables & repairTables
    tables.node.find((n) => n.id === topIds[0])!.position = 99;
    expect(checkTables(tables, localIdx).some((i) => i.kind === 'node_positions')).toBe(true);
    const rep = repairTables(ctx);
    expect(rep.repaired).toBeGreaterThanOrEqual(1);
    expect(rep.remaining.some((i) => i.kind === 'node_positions')).toBe(false);

    // Markdown outline + interactive broken/ambiguous wikilinks
    const dup1 = ops.createNode(ctx, 'DupTarget', root);
    const dup2 = ops.createNode(ctx, 'DupTarget', root);
    const mdDoc = '# Title\n## Sub\nSee [[DupTarget]] and [[NoSuchNode]] and [ext](https://example.com)';
    const html = renderMarkdown(mdDoc, localIdx, root);
    expect(html).toContain(`data-wiki-candidates="${dup1},${dup2}"`);
    expect(html).toContain('data-wiki-broken="NoSuchNode"');
    const outline = extractMarkdownOutline(mdDoc, localIdx, root);
    expect(outline.headings.map((h) => h.slug)).toEqual(['title', 'sub']);
    expect(outline.links.some((l) => l.kind === 'url' && l.href === 'https://example.com')).toBe(true);
    expect(outline.links.some((l) => l.kind === 'wiki' && l.status === 'ambiguous')).toBe(true);
    expect(outline.links.some((l) => l.kind === 'wiki' && l.status === 'broken')).toBe(true);

    // Full-text `text:` query + highlighted snippets
    const ftA = ops.createNode(ctx, 'OAuth Config', root, null, 1, 'Setup.\nRotate the refresh token often.');
    const ftB = ops.createNode(ctx, 'Mobile Client', root, null, 1, 'Plain notes');
    const sumDef = ops.addFieldDef(ctx, 'node', ftB, 'summary', 'string');
    ops.setFieldValue(ctx, ftB, sumDef, 'Uses OAuth PKCE flow');
    expect(runQuery(tables, 'text:oauth', { index: localIdx })).toEqual([ftA, ftB]);
    expect(runQuery(tables, 'text:refresh', { index: localIdx })).toEqual([ftA]);
    expect(runQuery(tables, 'text:pkce', { index: localIdx })).toEqual([ftB]);

    const tTerms = extractSearchTerms(parseQuery('text:refresh'));
    const snA = matchSnippet(tables, ftA, tTerms);
    expect(snA?.source).toBe('notes');
    expect(snA && snA.text.slice(snA.spans[0][0], snA.spans[0][1]).toLowerCase()).toBe('refresh');
    const fTerms = extractSearchTerms(parseQuery('text:pkce'));
    const snB = matchSnippet(tables, ftB, fTerms);
    expect(snB?.source).toBe('summary');
    expect(splitHighlightParts(snB!.text, snB!.spans).some((p) => p.hit && p.text === 'PKCE')).toBe(true);
  });
});
