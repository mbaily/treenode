/**
 * Randomized Python-vs-JS parity fuzz for the Context / Batch Planner:
 *  - Weighted & unweighted Greedy Set Cover + reverse redundancy pruning
 *  - Tag aliases (incl. cycles), parent-tag implication DAGs (incl. cycles)
 *  - Tree tag inheritance, shadowing, and completed-ancestor hiding
 *  - Optional tag_prefix and treenode scope_query filtering
 *  - `->` / `→` ordered step chains & cycle unrolling (`~visitN`)
 *  - 3-state visit/revisit/exhausted lattice + forced-seed pinned contexts
 *  - Flexible-tag assignments & normalized place name merging
 *  - SHA-256 content-addressed dismissal fingerprints & water-filling previews
 *  - Session temp-ID remapping
 *
 * Seeds: TREENODE_FUZZ_SEEDS ("N" or "A-B"), default 0..39.
 */

import { execFileSync } from 'child_process';
import { resolve } from 'path';
import { describe, expect, it } from 'vitest';
import { NodeIndex } from '../index';
import { emptyTables, type DbTables } from '../types';
import * as ops from './ops';
import {
  buildGroups,
  configToDict,
  evaluatePlanner,
  normalizePlaceName,
  remapPlannerSessionDict,
  sessionToDict,
  type PlannerConfig,
  type PlannerResult,
  type PlannerSession,
} from './planner';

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

const TAG_POOL = [
  'coles', 'woolworths', 'woolies', 'aldi', 'supermarket', 'groceries',
  'bunnings', 'hardware', 'kmart', 'office', 'home', 'garage', 'study',
  'errand', 'bank', 'urgent', 'ctx/a', 'ctx/b', 'ctx/c', 'ctx/flex',
];
const PLACE_POOL = ['Northland', 'Hawker St', 'Hawker St.', 'hawker st', 'Corner Shop', 'Café Hub', 'Desk'];

interface FuzzScenario {
  seed: number;
  nodes: { depth: number; name: string; notes: string; manualTags: string[]; hasCb: boolean; checked: boolean }[];
  contexts: { name: string; tags: string[]; cost: number; pinned: boolean }[];
  config: PlannerConfig;
  sessionOps: {
    visitCtxIndices: number[];
    exhaustCtxIndices: number[];
    assignIdx: [number, string][];
    pinnedPlaces: string[];
    legsDoneNodeIndices: [number, number][];
    pauseNodeIndices: number[];
    dismissNodeIndices: number[];
    shuffleOrder: number[];
  };
}

function genScenario(seed: number): FuzzScenario {
  const rnd = mulberry32(seed);
  const pick = <T>(xs: T[]): T => xs[Math.floor(rnd() * xs.length)];
  const int = (a: number, b: number) => a + Math.floor(rnd() * (b - a + 1));

  const usePrefix = rnd() < 0.2;
  const tagPrefix = usePrefix ? 'ctx/' : '';
  const tagPool = usePrefix ? ['ctx/a', 'ctx/b', 'ctx/c', 'ctx/flex', 'urgent', 'other'] : TAG_POOL.slice(0, 16);

  // Contexts (1..6)
  const nCtx = int(1, 6);
  const contexts: FuzzScenario['contexts'] = [];
  const usedNames = new Set<string>();
  for (let i = 0; i < nCtx; i++) {
    let cname = pick(PLACE_POOL);
    if (usedNames.has(cname.toLowerCase())) cname = `${cname} ${i + 1}`;
    usedNames.add(cname.toLowerCase());
    const nTags = int(1, 3);
    const tags = Array.from({ length: nTags }, () => pick(tagPool));
    const cost = pick([0.5, 1, 1, 1.5, 2, 3.5]);
    contexts.push({ name: cname, tags, cost, pinned: rnd() < 0.25 });
  }

  // Config: aliases, implies (including occasional cycles!), flexible_tags, muted_tags, scope_query
  const aliases: Record<string, string> = {};
  if (!usePrefix) {
    if (rnd() < 0.6) aliases['woolies'] = 'woolworths';
    if (rnd() < 0.25) {
      const a = pick(tagPool), b = pick(tagPool);
      if (a !== b) aliases[a] = b;
    }
  }
  const implies: Record<string, string[]> = {};
  if (!usePrefix) {
    if (rnd() < 0.7) implies['coles'] = ['supermarket'];
    if (rnd() < 0.7) implies['woolworths'] = ['supermarket'];
    if (rnd() < 0.4) implies['supermarket'] = ['groceries'];
    if (rnd() < 0.2) implies['groceries'] = ['supermarket']; // cycle test!
    if (rnd() < 0.5) implies['bunnings'] = ['hardware'];
  } else if (rnd() < 0.5) {
    implies['ctx/a'] = ['ctx/b'];
  }

  const flexible_tags = rnd() < 0.6 ? [usePrefix ? 'ctx/flex' : pick(['errand', 'bank'])] : [];
  const muted_tags = rnd() < 0.3 ? [pick(tagPool)] : [];
  const scope_query = pick(['', '', '', 'completed=false', 'has:tags', '#urgent OR has:tags']);
  const match_mode: PlannerConfig['match_mode'] = rnd() < 0.35 ? 'all' : 'any';

  const config: PlannerConfig = {
    scope_query,
    tag_prefix: tagPrefix,
    match_mode,
    display_mode: seed % 2 ? 'all' : 'optimised',
    inherit_tags: rnd() < 0.85,
    group_inherited: rnd() < 0.75,
    aliases,
    implies,
    flexible_tags,
    muted_tags,
  };

  // Tree of 3..16 nodes, some with `->` chains, some inheriting, some with checkboxes
  const nNodes = int(3, 16);
  const nodes: FuzzScenario['nodes'] = [];
  let depth = 0;
  for (let i = 0; i < nNodes; i++) {
    depth = i === 0 ? 0 : int(0, Math.min(3, depth + 1));
    let name: string;
    if (rnd() < 0.22) {
      // Ordered step chain `->` or `→`
      const arrow = rnd() < 0.5 ? ' -> ' : ' → ';
      const legs = int(2, 3);
      const segs = Array.from({ length: legs }, () => `#${pick(tagPool)}`);
      name = `Move${i} ${segs.join(arrow)}`;
    } else {
      const nT = rnd() < 0.3 ? 0 : int(1, 2);
      const tags = Array.from({ length: nT }, () => `#${pick(tagPool)}`).join(' ');
      name = `Task ${i}${tags ? ' ' + tags : ''}`;
    }
    const notes = rnd() < 0.3 ? `note ${i}` : '';
    const manualTags = rnd() < 0.25 ? [pick(tagPool)] : [];
    const hasCb = rnd() < 0.5;
    const checked = hasCb && rnd() < 0.25;
    nodes.push({ depth, name, notes, manualTags, hasCb, checked });
  }

  const sessionOps: FuzzScenario['sessionOps'] = {
    visitCtxIndices: Array.from({ length: int(0, 2) }, () => int(0, nCtx - 1)),
    exhaustCtxIndices: rnd() < 0.4 ? [int(0, nCtx - 1)] : [],
    assignIdx: Array.from({ length: int(0, 2) }, () => [int(0, nNodes - 1), pick(PLACE_POOL)]),
    pinnedPlaces: rnd() < 0.3 ? [pick(PLACE_POOL)] : [],
    legsDoneNodeIndices: Array.from({ length: int(0, 2) }, () => [int(0, nNodes - 1), int(1, 2)]),
    pauseNodeIndices: rnd() < 0.4 ? [int(0, nNodes - 1)] : [],
    dismissNodeIndices: rnd() < 0.4 ? [int(0, nNodes - 1)] : [],
    shuffleOrder: Array.from({ length: nCtx }, (_, i) => i).sort(() => rnd() - 0.5),
  };

  return { seed, nodes, contexts, config, sessionOps };
}

function serializeResult(res: PlannerResult, parentNames: Map<number, string>, groupInherited: boolean) {
  return {
    stops: res.stops.map((st) => ({
      key: st.key,
      name: st.name,
      context_id: st.context_id,
      cost: st.cost,
      return_visit: st.return_visit,
      pinned: st.pinned,
      repeat_of: st.repeat_of,
      visit_number: st.visit_number,
      items: st.items.map((it) => ({
        item_key: it.item_key,
        node_id: it.node_id,
        display_name: it.display_name,
        inherited_from: it.inherited_from,
        tags: it.tags,
        flexible_tag: it.flexible_tag,
        fingerprint: it.fingerprint,
        leg: it.leg,
      })),
      groups: buildGroups(st.items, parentNames, { groupInherited }).map((g) => ({
        group_key: g.group_key,
        preview: g.preview,
        keys: g.items.map((x) => x.item_key),
      })),
    })),
    needs_assignment: res.needs_assignment.map((it) => it.item_key),
    unmatched: res.unmatched.map((it) => it.item_key),
    alternatives: res.alternatives.map((a) => [a.key, a.items.map((x) => x.item_key)]),
    paused: res.paused.map((it) => it.item_key),
    dismissed: res.dismissed.map((it) => [it.item_key, it.fingerprint]),
    completed: res.completed.map((it) => it.item_key),
    recognised_tags: res.recognised_tags,
    total_active: res.total_active,
    covered_count: res.covered_count,
    scope_error: res.scope_error,
  };
}

function runJsScenario(sc: FuzzScenario) {
  const tables: DbTables = emptyTables();
  let nextTypeId = 2;
  let nextDefId = 1;
  let nextNodeId = 1;
  let nextCtxId = 1;
  let nextProfId = 2;
  const idx = new NodeIndex(tables.node);
  const makeCtx = (allocId: () => number): ops.OpContext => ({ tables, index: idx, allocId, defaultCurrency: 'AUD' });

  const taskTid = ops.createType(makeCtx(() => nextTypeId++), 'Task');
  const cbDefId = ops.addFieldDef(makeCtx(() => nextDefId++), 'type', taskTid, 'done', 'checkbox');
  const nodeCtx = makeCtx(() => nextNodeId++);
  const ctxCtx = makeCtx(() => nextCtxId++);
  const profCtx = makeCtx(() => nextProfId++);

  const nodeIds: number[] = [];
  const stack: number[] = [];
  for (const n of sc.nodes) {
    while (stack.length > n.depth) stack.pop();
    const pid = stack.length > 0 ? stack[stack.length - 1] : null;
    const nid = ops.createNode(nodeCtx, n.name, pid, null, n.hasCb ? taskTid : 1);
    if (n.notes) ops.setNotes(nodeCtx, nid, n.notes);
    if (n.manualTags.length > 0) ops.setManualTags(nodeCtx, nid, n.manualTags);
    if (n.checked) ops.setFieldValue(nodeCtx, nid, cbDefId, 'true');
    nodeIds.push(nid);
    stack.push(nid);
  }

  const ctxIds: number[] = [];
  for (const c of sc.contexts) {
    const r = ops.savePlannerContext(ctxCtx, c.name, c.tags, c.cost, c.pinned);
    ctxIds.push(r.id);
  }

  const ctx = ctxCtx;
  ops.setPlannerState(ctx, 'config', configToDict(sc.config) as unknown as Record<string, unknown>);

  // First pass to grab real fingerprints & item keys for realistic session state
  const initRes = evaluatePlanner(tables, idx);
  const fpByNid = new Map<number, string>();
  const allInitItems = [
    ...initRes.stops.flatMap((st) => st.items),
    ...initRes.needs_assignment,
    ...initRes.unmatched,
    ...initRes.paused,
  ];
  for (const it of allInitItems) fpByNid.set(it.node_id, it.fingerprint);

  const visits: PlannerSession['visits'] = {};
  for (const ci of sc.sessionOps.visitCtxIndices) {
    const key = `ctx:${ctxIds[ci]}`;
    const stop = initRes.stops.find((st) => st.key === key);
    if (stop && stop.items.length > 0) {
      visits[key] = {
        item_ids: stop.items.filter((it) => !it.leg || it.leg.active).map((it) => it.item_key),
        exhausted_ids: [],
      };
    }
  }
  for (const ci of sc.sessionOps.exhaustCtxIndices) {
    const key = `ctx:${ctxIds[ci]}`;
    if (visits[key]) {
      visits[key].exhausted_ids = [...visits[key].item_ids];
    }
  }

  const assignments: Record<string, string> = {};
  for (const [ni, place] of sc.sessionOps.assignIdx) {
    const nid = nodeIds[ni];
    const match = initRes.needs_assignment.find((it) => it.node_id === nid);
    if (match) assignments[match.item_key] = place;
  }

  const legs_done: Record<string, number> = {};
  for (const [ni, cnt] of sc.sessionOps.legsDoneNodeIndices) {
    legs_done[String(nodeIds[ni])] = cnt;
  }

  const paused_nodes = sc.sessionOps.pauseNodeIndices.map((ni) => nodeIds[ni]);
  const dismissed: Record<string, string> = {};
  for (const ni of sc.sessionOps.dismissNodeIndices) {
    const nid = nodeIds[ni];
    const fp = fpByNid.get(nid);
    if (fp) dismissed[String(nid)] = fp;
  }

  const order = sc.sessionOps.shuffleOrder.map((ci) => `ctx:${ctxIds[ci]}`);
  const session: PlannerSession = sessionToDict({
    order,
    visits,
    assignments,
    pinned_places: sc.sessionOps.pinnedPlaces,
    legs_done,
    paused_nodes,
    dismissed,
  });
  ops.setPlannerState(ctx, 'session', session as unknown as Record<string, unknown>);

  const finalRes = evaluatePlanner(tables, idx, 1);

  // Also test a 2nd profile with opposite match_mode & overlapping context names
  const pid2 = ops.createPlannerProfile(profCtx, 'ProfileTwo').id;
  for (const c of sc.contexts.slice(0, 2)) {
    ops.savePlannerContext(ctxCtx, c.name, c.tags, c.cost, c.pinned, pid2);
  }
  const cfg2: PlannerConfig = {
    ...sc.config,
    match_mode: sc.config.match_mode === 'all' ? 'any' : 'all',
  };
  ops.setPlannerState(ctx, 'config', configToDict(cfg2) as unknown as Record<string, unknown>, pid2);
  const finalRes2 = evaluatePlanner(tables, idx, pid2);
  const parentNames = new Map(tables.node.filter((n) => n.deleted_at === null).map((n) => [n.id, n.name]));

  // Verify core invariants on JS side too
  // 1. Each item appears once per context, or once overall when optimised.
  const allMatches = sc.config.display_mode === 'all';
  if (allMatches) expect(finalRes.alternatives).toHaveLength(0);
  const seenKeys = new Set<string>();
  for (const st of finalRes.stops) {
    for (const it of st.items) {
      const key = allMatches ? `${st.repeat_of ?? st.key}/${it.item_key}` : it.item_key;
      expect(seenKeys.has(key), `seed=${sc.seed}: duplicate ${key}`).toBe(false);
      seenKeys.add(key);
    }
  }
  // 2. Ordered step chains respect stop order: idx(leg k-1) <= idx(leg k)
  const legPos = new Map<number, [number, number][]>();
  finalRes.stops.forEach((st, stopIdx) => {
    for (const it of st.items) {
      if (it.leg) {
        const arr = legPos.get(it.leg.source_id) ?? [];
        arr.push([it.leg.index, stopIdx]);
        legPos.set(it.leg.source_id, arr);
      }
    }
  });
  for (const [sid, pairs] of legPos.entries()) {
    pairs.sort((a, b) => a[0] - b[0]);
    for (let i = 1; i < pairs.length; i++) {
      expect(pairs[i][1], `seed=${sc.seed}: chain out of order for node ${sid}`).toBeGreaterThanOrEqual(pairs[i - 1][1]);
    }
  }

  // 3. Also test remapPlannerSessionDict parity with negative IDs
  const remapped = remapPlannerSessionDict(
    {
      order: ['ctx:-1', 'ctx:-1~visit2'],
      visits: { 'ctx:-1': { item_ids: ['node:-2', 'node:-3~leg2'], exhausted_ids: ['node:-2'] } },
      assignments: { 'node:-3~leg1': PLACE_POOL[sc.seed % PLACE_POOL.length] },
      legs_done: { '-3': 1 },
      paused_nodes: [-2],
      dismissed: { '-2': 'deadbeef' },
    },
    { '-2': 200, '-3': 300 },
    { '-1': 100 },
  );

  return {
    result: serializeResult(finalRes, parentNames, sc.config.group_inherited),
    result2: serializeResult(finalRes2, parentNames, cfg2.group_inherited),
    remapped,
    normPlaces: PLACE_POOL.map(normalizePlaceName),
  };
}

const PY_RUNNER = `
import json, sys
from treenode.core import ops
from treenode.core.planner import (
    build_groups,
    config_to_dict,
    evaluate_planner,
    normalize_place_name,
    remap_planner_session_dict,
    session_to_dict,
)
from treenode.core.store import Store

PLACE_POOL = ${JSON.stringify(PLACE_POOL)}

def ser(res, parent_names, group_inherited):
    return {
        "stops": [
            {
                "key": st.key,
                "name": st.name,
                "context_id": st.context_id,
                "cost": st.cost,
                "return_visit": st.return_visit,
                "pinned": st.pinned,
                "repeat_of": st.repeat_of,
                "visit_number": st.visit_number,
                "items": [
                    {
                        "item_key": it.item_key,
                        "node_id": it.node_id,
                        "display_name": it.display_name,
                        "inherited_from": it.inherited_from,
                        "tags": list(it.tags),
                        "flexible_tag": it.flexible_tag,
                        "fingerprint": it.fingerprint,
                        "leg": None if it.leg is None else {
                            "source_id": it.leg.source_id,
                            "index": it.leg.index,
                            "count": it.leg.count,
                            "active": it.leg.active,
                        },
                    }
                    for it in st.items
                ],
                "groups": [
                    {
                        "group_key": g.group_key,
                        "preview": g.preview,
                        "keys": [x.item_key for x in g.items],
                    }
                    for g in build_groups(st.items, parent_names, group_inherited=group_inherited)
                ],
            }
            for st in res.stops
        ],
        "needs_assignment": [it.item_key for it in res.needs_assignment],
        "unmatched": [it.item_key for it in res.unmatched],
        "alternatives": [[a.key, [x.item_key for x in a.items]] for a in res.alternatives],
        "paused": [it.item_key for it in res.paused],
        "dismissed": [[it.item_key, it.fingerprint] for it in res.dismissed],
        "completed": [it.item_key for it in res.completed],
        "recognised_tags": list(res.recognised_tags),
        "total_active": res.total_active,
        "covered_count": res.covered_count,
        "scope_error": res.scope_error,
    }

scenarios = json.load(sys.stdin)
out = []
for sc in scenarios:
    s = Store.memory()
    task_tid = ops.create_type(s, "Task")
    cb_def_id = ops.add_field_def(s, "type", task_tid, "done", "checkbox")
    node_ids = []
    stack = []
    for n in sc["nodes"]:
        while len(stack) > n["depth"]:
            stack.pop()
        pid = stack[-1] if stack else None
        nid = ops.create_node(s, n["name"], pid, type_id=task_tid if n["hasCb"] else 1)
        if n["notes"]:
            ops.set_notes(s, nid, n["notes"])
        if n["manualTags"]:
            ops.add_manual_tags(s, [nid], n["manualTags"])
        if n["checked"]:
            ops.set_field_value(s, nid, cb_def_id, "true")
        node_ids.append(nid)
        stack.append(nid)

    ctx_ids = []
    for c in sc["contexts"]:
        cid = ops.save_planner_context(s, c["name"], c["tags"], c["cost"], pinned=c["pinned"])
        ctx_ids.append(cid)

    ops.set_planner_config(s, sc["config"])
    init_res = evaluate_planner(s)
    fp_by_nid = {}
    for st in init_res.stops:
        for it in st.items:
            fp_by_nid[it.node_id] = it.fingerprint
    for bucket in (init_res.needs_assignment, init_res.unmatched, init_res.paused):
        for it in bucket:
            fp_by_nid[it.node_id] = it.fingerprint

    sops = sc["sessionOps"]
    visits = {}
    for ci in sops["visitCtxIndices"]:
        key = f"ctx:{ctx_ids[ci]}"
        st = next((x for x in init_res.stops if x.key == key), None)
        if st and st.items:
            visits[key] = {
                "item_ids": [it.item_key for it in st.items if it.leg is None or it.leg.active],
                "exhausted_ids": [],
            }
    for ci in sops["exhaustCtxIndices"]:
        key = f"ctx:{ctx_ids[ci]}"
        if key in visits:
            visits[key]["exhausted_ids"] = list(visits[key]["item_ids"])

    assignments = {}
    for ni, place in sops["assignIdx"]:
        nid = node_ids[ni]
        m = next((it for it in init_res.needs_assignment if it.node_id == nid), None)
        if m:
            assignments[m.item_key] = place

    legs_done = {str(node_ids[ni]): cnt for ni, cnt in sops["legsDoneNodeIndices"]}
    paused_nodes = [node_ids[ni] for ni in sops["pauseNodeIndices"]]
    dismissed = {}
    for ni in sops["dismissNodeIndices"]:
        nid = node_ids[ni]
        if nid in fp_by_nid:
            dismissed[str(nid)] = fp_by_nid[nid]

    order = [f"ctx:{ctx_ids[ci]}" for ci in sops["shuffleOrder"]]
    ops.set_planner_session(s, {
        "order": order,
        "visits": visits,
        "assignments": assignments,
        "pinned_places": sops["pinnedPlaces"],
        "legs_done": legs_done,
        "paused_nodes": paused_nodes,
        "dismissed": dismissed,
    })

    final_res = evaluate_planner(s, profile_id=1)
    pid2 = ops.create_planner_profile(s, "ProfileTwo")
    for c in sc["contexts"][:2]:
        ops.save_planner_context(s, c["name"], c["tags"], c["cost"], pinned=c["pinned"], profile_id=pid2)
    cfg2 = dict(sc["config"])
    cfg2["match_mode"] = "any" if sc["config"].get("match_mode") == "all" else "all"
    ops.set_planner_config(s, cfg2, profile_id=pid2)
    final_res2 = evaluate_planner(s, profile_id=pid2)
    parent_names = {r["id"]: r["name"] for r in s.read("SELECT id, name FROM node WHERE deleted_at IS NULL")}
    remapped = remap_planner_session_dict(
        {
            "order": ["ctx:-1", "ctx:-1~visit2"],
            "visits": {"ctx:-1": {"item_ids": ["node:-2", "node:-3~leg2"], "exhausted_ids": ["node:-2"]}},
            "assignments": {"node:-3~leg1": PLACE_POOL[sc["seed"] % len(PLACE_POOL)]},
            "legs_done": {"-3": 1},
            "paused_nodes": [-2],
            "dismissed": {"-2": "deadbeef"},
        },
        node_map={-2: 200, -3: 300},
        ctx_map={-1: 100},
    )
    out.append({
        "result": ser(final_res, parent_names, sc["config"]["group_inherited"]),
        "result2": ser(final_res2, parent_names, cfg2["group_inherited"]),
        "remapped": remapped,
        "normPlaces": [normalize_place_name(p) for p in PLACE_POOL],
    })
    s.close()

print(json.dumps(out))
`;

describe('Python-vs-JS parity fuzz: Context / Batch Planner', () => {
  const seedList = seeds();
  it(`seeds ${seedList[0]}-${seedList[seedList.length - 1]}: planner evaluation, chains, visits, fingerprints & previews agree`, () => {
    const scenarios = seedList.map(genScenario);
    const pyOutRaw = execFileSync('uv', ['run', 'python', '-c', PY_RUNNER], {
      cwd: REPO_ROOT,
      input: JSON.stringify(scenarios),
      encoding: 'utf-8',
      maxBuffer: 64 * 1024 * 1024,
    });
    const pyResults = JSON.parse(pyOutRaw) as ReturnType<typeof runJsScenario>[];
    expect(pyResults.length).toBe(scenarios.length);
    for (let i = 0; i < scenarios.length; i++) {
      const jsRes = runJsScenario(scenarios[i]);
      expect(jsRes, `seed=${scenarios[i].seed}`).toEqual(pyResults[i]);
    }
  }, 180_000);
});
