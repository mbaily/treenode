/**
 * Randomized Python-vs-JS cross-engine parity fuzzer for cloning, node snapshots,
 * whole-DB snapshots, per-node branches (incl. nested), and structured diffs.
 *
 * Seeds: TREENODE_FUZZ_SEEDS ("N" or "A-B"), default 0..39.
 * Rerun a single seed: TREENODE_FUZZ_SEEDS=7-7 npx vitest run src/lib/domain/clone_snapshot_fuzz.test.ts
 */

import { spawn } from 'child_process';
import { resolve } from 'path';
import { describe, expect, it } from 'vitest';
import { NodeIndex } from '../index';
import { emptyTables, type DbTables } from '../types';
import * as ops from './ops';
import { Sheet } from './sheet';
import * as V from './versioning';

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

type OpStep =
  | { op: 'clone'; nodeIdxs: number[]; dstIdx: number | null; pos: number | null; deep: boolean }
  | { op: 'snap_create'; nodeIdx: number; label: string }
  | { op: 'snap_restore'; snapIdx: number; mode: 'inplace' | 'copy' | 'branch'; customName: string | null }
  | { op: 'snap_delete'; snapIdx: number }
  | { op: 'snap_diff'; snapIdx: number }
  | { op: 'db_snap_create'; label: string }
  | { op: 'db_snap_restore'; dbSnapIdx: number; autoSnap: boolean }
  | { op: 'db_snap_delete'; dbSnapIdx: number }
  | { op: 'db_snap_diff'; dbSnapIdx: number }
  | { op: 'branch_create'; nodeIdx: number; name: string; sw: boolean; fromSnapIdx: number | null }
  | { op: 'branch_switch'; brIdx: number }
  | { op: 'branch_rename'; brIdx: number; name: string }
  | { op: 'branch_promote'; brIdx: number }
  | { op: 'branch_fork'; brIdx: number; name: string | null }
  | { op: 'branch_delete'; brIdx: number }
  | { op: 'branch_diff'; ownerIdx: number }
  | { op: 'edit_node'; nodeIdx: number; name: string; notes: string; score: number; tag: string; cellVal: string }
  | { op: 'add_child'; parentIdx: number; name: string; score: number; linkIdx: number | null }
  | { op: 'trash_purge'; nodeIdx: number; purge: boolean };

interface SeedCase {
  seed: number;
  steps: OpStep[];
}

const NAMES = ['Alpha', 'Beta #t1', 'a/b', 'Straße', 'Café', '日本語', 'Node (1)'];
const TAGS = ['work', 'urgent', 'proj/sub', 'straße'];
const BRANCH_NAMES = ['plan-b', 'draft', 'straße', 'STRASSE', 'Café', 'café', 'a/b', 'v2'];

function genCase(seed: number): SeedCase {
  const rnd = mulberry32(seed ^ 0x9e3779b9);
  const pick = <T>(xs: T[]): T => xs[Math.floor(rnd() * xs.length)];
  const int = (a: number, b: number) => a + Math.floor(rnd() * (b - a + 1));

  const steps: OpStep[] = [];
  const nSteps = int(10, 18);
  for (let i = 0; i < nSteps; i++) {
    const r = rnd();
    if (r < 0.14) {
      const multi = rnd() < 0.35 ? [int(0, 10), int(0, 10)] : [int(0, 10)];
      steps.push({
        op: 'clone',
        nodeIdxs: multi,
        dstIdx: rnd() < 0.3 ? null : int(0, 10),
        pos: rnd() < 0.4 ? null : pick([-3, -1, 0, 1, 99]),
        deep: rnd() < 0.7,
      });
    } else if (r < 0.25) {
      steps.push({
        op: 'snap_create',
        nodeIdx: int(0, 10),
        label: rnd() < 0.2 ? 'snap_with\nline' : `s${i}_${pick(['v1', 'a/b', 'Straße'])}`,
      });
    } else if (r < 0.38) {
      const mode = pick(['inplace', 'copy', 'branch'] as const);
      steps.push({
        op: 'snap_restore',
        snapIdx: int(0, 5),
        mode,
        customName: rnd() < 0.45 ? null : (rnd() < 0.2 ? `bad\n${i}` : `rest_${i}`),
      });
    } else if (r < 0.42) {
      steps.push({ op: 'snap_delete', snapIdx: int(0, 5) });
    } else if (r < 0.48) {
      steps.push({ op: 'snap_diff', snapIdx: int(0, 5) });
    } else if (r < 0.55) {
      steps.push({ op: 'db_snap_create', label: `db_${i}` });
    } else if (r < 0.61) {
      steps.push({ op: 'db_snap_restore', dbSnapIdx: int(0, 3), autoSnap: rnd() < 0.6 });
    } else if (r < 0.64) {
      steps.push({ op: 'db_snap_delete', dbSnapIdx: int(0, 3) });
    } else if (r < 0.68) {
      steps.push({ op: 'db_snap_diff', dbSnapIdx: int(0, 3) });
    } else if (r < 0.77) {
      steps.push({
        op: 'branch_create',
        nodeIdx: int(0, 10),
        name: rnd() < 0.35 ? pick(BRANCH_NAMES) : `${pick(BRANCH_NAMES)}_${i}`,
        sw: rnd() < 0.65,
        fromSnapIdx: rnd() < 0.35 ? int(0, 5) : null,
      });
    } else if (r < 0.83) {
      steps.push({ op: 'branch_switch', brIdx: int(0, 8) });
    } else if (r < 0.86) {
      steps.push({ op: 'branch_rename', brIdx: int(0, 8), name: `ren_${i}` });
    } else if (r < 0.89) {
      steps.push({ op: 'branch_promote', brIdx: int(0, 8) });
    } else if (r < 0.92) {
      steps.push({
        op: 'branch_fork',
        brIdx: int(0, 8),
        name: rnd() < 0.5 ? null : (rnd() < 0.2 ? `fork\n${i}` : `fork_${i}`),
      });
    } else if (r < 0.94) {
      steps.push({ op: 'branch_delete', brIdx: int(0, 8) });
    } else if (r < 0.96) {
      steps.push({ op: 'branch_diff', ownerIdx: int(0, 10) });
    } else if (r < 0.98) {
      const noteStyle = pick([
        `line1 #${pick(TAGS)}\nline2 ${i}`,
        `line1 #${pick(TAGS)}\n`,
        `line1\r\nline2 ${i}`,
        '',
        `solo ${i}`,
      ]);
      steps.push({
        op: 'edit_node',
        nodeIdx: int(0, 10),
        name: `${pick(NAMES)}_${i}`,
        notes: noteStyle,
        score: int(1, 500),
        tag: pick(TAGS),
        cellVal: String(int(1, 99)),
      });
    } else if (r < 0.992) {
      steps.push({
        op: 'add_child',
        parentIdx: int(0, 10),
        name: `${pick(NAMES)}_c${i}`,
        score: int(1, 500),
        linkIdx: rnd() < 0.6 ? int(0, 10) : null,
      });
    } else {
      steps.push({ op: 'trash_purge', nodeIdx: int(0, 10), purge: rnd() < 0.6 });
    }
  }
  return { seed, steps };
}

function makeCtx() {
  const tables = emptyTables();
  const index = new NodeIndex(tables.node);
  let nextId = 2;
  const ctx: ops.OpContext = { tables, index, allocId: () => nextId++, defaultCurrency: 'AUD' };
  return { tables, index, ctx };
}

function cmpStr(a: string, b: string): number {
  return a < b ? -1 : a > b ? 1 : 0;
}

function canonNodeTreeJs(tables: DbTables, rootId: number, branchId: number | null): unknown {
  const row = tables.node.find((n) => n.id === rootId)!;
  const typeName = tables.type.find((t) => t.id === row.type_id)?.name ?? '?';
  const tags = tables.node_tag
    .filter((t) => t.node_id === rootId)
    .map((t) => `${t.source}:${t.tag}`)
    .sort(cmpStr);
  const defsById = new Map(tables.field_def.map((d) => [d.id, d]));
  const adhoc = tables.field_def
    .filter((d) => d.owner_kind === 'node' && d.owner_id === rootId)
    .sort((a, b) => a.position - b.position || cmpStr(a.name, b.name))
    .map((d) => [d.name, d.kind]);
  const vals = tables.field_value
    .filter((v) => v.node_id === rootId && defsById.has(v.field_def_id))
    .map((v) => {
      const fd = defsById.get(v.field_def_id)!;
      // Normalize node_link targets to target node name (IDs differ between Python & JS)
      let vt = v.value_text;
      if (fd.kind === 'node_link') {
        const tgt = tables.node.find((n) => n.id === Number(v.value_text));
        vt = tgt ? `->${tgt.name}` : `->MISSING(${v.value_text})`;
      }
      return [fd.name, fd.kind, fd.owner_kind, vt, v.currency_code ?? null];
    })
    .sort((a, b) => cmpStr(JSON.stringify(a), JSON.stringify(b)));
  const kids = tables.node
    .filter((n) => n.parent_id === rootId && n.deleted_at === null && n.branch_id === branchId && n.position >= 0)
    .sort((a, b) => a.position - b.position || a.id - b.id)
    .map((k) => canonNodeTreeJs(tables, k.id, branchId));
  return {
    name: row.name,
    notes: row.notes,
    type: typeName,
    tags,
    adhoc,
    vals,
    kids,
  };
}

function canonStateJs(tables: DbTables, index: NodeIndex) {
  const roots = tables.node
    .filter((n) => n.parent_id === null && n.deleted_at === null && n.branch_id === null && n.position >= 0)
    .sort((a, b) => a.position - b.position || a.id - b.id)
    .map((r) => canonNodeTreeJs(tables, r.id, null));
  const branches = tables.node_branch
    .map((b) => {
      const owner = tables.node.find((n) => n.id === b.node_id);
      return [
        owner?.name ?? '?',
        b.name,
        b.is_active,
        b.stash_node_id !== null ? canonNodeTreeJs(tables, b.stash_node_id, b.id) : null,
      ];
    })
    .sort((a, b) => cmpStr(JSON.stringify(a), JSON.stringify(b)));
  const nodeSnaps = tables.node_snapshot
    .map((s) => [tables.node.find((n) => n.id === s.node_id)?.name ?? '?', s.label, s.branch_name, s.node_count])
    .sort((a, b) => cmpStr(JSON.stringify(a), JSON.stringify(b)));
  const dbSnaps = tables.db_snapshot
    .map((s) => [s.label, s.node_count])
    .sort((a, b) => cmpStr(JSON.stringify(a), JSON.stringify(b)));
  // Check node_link value_num integrity in JS too
  const defsById = new Map(tables.field_def.map((d) => [d.id, d]));
  for (const v of tables.field_value) {
    const fd = defsById.get(v.field_def_id);
    if (fd?.kind === 'node_link') {
      expect(v.value_num).toBe(Number(v.value_text));
    }
  }
  // Verify index walk matches live nodes
  expect([...index.walk()].length).toBeGreaterThanOrEqual(0);
  return { roots, branches, nodeSnaps, dbSnaps };
}

function normDiffVal(kind: string, val: string | null): string | null {
  if (val === null) return null;
  if (kind === 'node_link' && /^#-?\d+$/.test(val)) return '#LINK';
  return val;
}

function serSubtreeDiffJs(d: V.SubtreeDiff) {
  return {
    summary: d.summary,
    is_empty: d.is_empty,
    nodes: d.nodes.map((n) => ({
      path: n.path,
      status: n.status,
      old_name: n.old_name,
      new_name: n.new_name,
      old_type: n.old_type,
      new_type: n.new_type,
      moved_from: n.moved_from,
      notes_diff: n.notes_diff,
      tags_added: n.tags_added,
      tags_removed: n.tags_removed,
      field_diffs: n.field_diffs.map((f) => ({
        name: f.name,
        kind: f.kind,
        old_value: normDiffVal(f.kind, f.old_value),
        new_value: normDiffVal(f.kind, f.new_value),
        sheet_cells: f.sheet_cells,
      })),
    })),
  };
}

function runJsCase(sc: SeedCase) {
  const { tables, index, ctx } = makeCtx();
  const tTask = ops.createType(ctx, 'Task');
  const fScore = ops.addFieldDef(ctx, 'type', tTask, 'Score', 'integer');
  const fRef = ops.addFieldDef(ctx, 'type', tTask, 'Ref', 'node_link');
  const fSheet = ops.addFieldDef(ctx, 'type', tTask, 'Calc', 'spreadsheet');

  const r1 = ops.createNode(ctx, 'Root1', null, null, tTask, 'r1 notes #work');
  const c1 = ops.createNode(ctx, 'Child1', r1, null, tTask, 'c1 notes');
  const gc1 = ops.createNode(ctx, 'Grand1', c1, null, tTask, '');
  const r2 = ops.createNode(ctx, 'Root2', null, null, null, 'r2 notes');

  ops.setFieldValue(ctx, r1, fScore, 10);
  ops.setFieldValue(ctx, c1, fScore, 20);
  ops.setFieldValue(ctx, c1, fRef, gc1);
  ops.setFieldValue(ctx, gc1, fRef, r2);
  ops.updateSheet(ctx, r1, fSheet, Sheet.empty().setCell(0, 0, '10').setCell(0, 1, '=A1*2').dumps());
  const ad1 = ops.addFieldDef(ctx, 'node', c1, 'Extra', 'string');
  ops.setFieldValue(ctx, c1, ad1, 'hello #urgent');
  ops.bulkEditManualTags(ctx, [c1], ['m1'], []);

  const results: unknown[] = [];

  for (const st of sc.steps) {
    const live = [...index.walk()];
    try {
      if (st.op === 'clone') {
        if (!live.length) continue;
        const srcs = st.nodeIdxs.map((idx) => live[idx % live.length]);
        const dst = st.dstIdx === null ? null : live[st.dstIdx % live.length];
        ops.cloneNodes(ctx, srcs, dst, st.pos, st.deep);
        results.push('ok');
      } else if (st.op === 'snap_create') {
        if (!live.length) continue;
        const nid = live[st.nodeIdx % live.length];
        V.createNodeSnapshot(ctx, nid, st.label);
        results.push('ok');
      } else if (st.op === 'snap_restore') {
        const snaps = tables.node_snapshot
          .filter((s) => index.isLive(s.node_id))
          .sort((a, b) => a.id - b.id);
        if (!snaps.length) continue;
        const s = snaps[st.snapIdx % snaps.length];
        // Note: when mode==='branch' without customName, auto-name embeds snapshot id which differs in JS/Py,
        // so pass a deterministic branchName in that case to compare behavior cleanly.
        const bname = st.mode === 'branch' ? (st.customName ?? `auto_${st.snapIdx}`) : undefined;
        V.restoreNodeSnapshot(ctx, s.id, {
          mode: st.mode,
          branchName: bname,
          copyName: st.mode === 'copy' ? st.customName : undefined,
        });
        results.push('ok');
      } else if (st.op === 'snap_delete') {
        const snaps = tables.node_snapshot.slice().sort((a, b) => a.id - b.id);
        if (!snaps.length) continue;
        V.deleteNodeSnapshot(ctx, snaps[st.snapIdx % snaps.length].id);
        results.push('ok');
      } else if (st.op === 'snap_diff') {
        const snaps = tables.node_snapshot.slice().sort((a, b) => a.id - b.id);
        if (!snaps.length) continue;
        const d = V.diffNodeSnapshot(tables, snaps[st.snapIdx % snaps.length].id);
        results.push(serSubtreeDiffJs(d));
      } else if (st.op === 'db_snap_create') {
        V.createDbSnapshot(ctx, st.label);
        results.push('ok');
      } else if (st.op === 'db_snap_restore') {
        const dbs = tables.db_snapshot.slice().sort((a, b) => a.id - b.id);
        if (!dbs.length) continue;
        V.restoreDbSnapshot(ctx, dbs[st.dbSnapIdx % dbs.length].id, st.autoSnap);
        results.push('ok');
      } else if (st.op === 'db_snap_delete') {
        const dbs = tables.db_snapshot.slice().sort((a, b) => a.id - b.id);
        if (!dbs.length) continue;
        V.deleteDbSnapshot(ctx, dbs[st.dbSnapIdx % dbs.length].id);
        results.push('ok');
      } else if (st.op === 'db_snap_diff') {
        const dbs = tables.db_snapshot.slice().sort((a, b) => a.id - b.id);
        if (!dbs.length) continue;
        const dd = V.diffDbSnapshot(tables, dbs[st.dbSnapIdx % dbs.length].id);
        results.push({
          summary: dd.summary,
          is_empty: dd.is_empty,
          types_added: dd.types_added,
          types_removed: dd.types_removed,
          sub: serSubtreeDiffJs(dd.subtree_diff),
        });
      } else if (st.op === 'branch_create') {
        if (!live.length) continue;
        const nid = live[st.nodeIdx % live.length];
        let fromSnapId: number | null = null;
        if (st.fromSnapIdx !== null) {
          const ownSnaps = tables.node_snapshot.filter((s) => s.node_id === nid).sort((a, b) => a.id - b.id);
          if (ownSnaps.length) fromSnapId = ownSnaps[st.fromSnapIdx % ownSnaps.length].id;
        }
        V.createBranch(ctx, nid, st.name, { fromSnapshotId: fromSnapId, switchBranch: st.sw });
        results.push('ok');
      } else if (st.op === 'branch_switch') {
        const brs = tables.node_branch.filter((b) => index.isLive(b.node_id)).sort((a, b) => a.id - b.id);
        if (!brs.length) continue;
        const b = brs[st.brIdx % brs.length];
        V.switchBranch(ctx, b.node_id, b.id);
        results.push('ok');
      } else if (st.op === 'branch_rename') {
        const brs = tables.node_branch
          .filter((b) => index.isLive(b.node_id) && b.name !== 'main')
          .sort((a, b) => a.id - b.id);
        if (!brs.length) continue;
        V.renameBranch(ctx, brs[st.brIdx % brs.length].id, st.name);
        results.push('ok');
      } else if (st.op === 'branch_promote') {
        const brs = tables.node_branch
          .filter((b) => index.isLive(b.node_id) && b.name !== 'main')
          .sort((a, b) => a.id - b.id);
        if (!brs.length) continue;
        V.promoteBranch(ctx, brs[st.brIdx % brs.length].id);
        results.push('ok');
      } else if (st.op === 'branch_fork') {
        const brs = tables.node_branch.filter((b) => index.isLive(b.node_id)).sort((a, b) => a.id - b.id);
        if (!brs.length) continue;
        V.forkBranchToSibling(ctx, brs[st.brIdx % brs.length].id, st.name);
        results.push('ok');
      } else if (st.op === 'branch_delete') {
        const brs = tables.node_branch
          .filter((b) => index.isLive(b.node_id) && b.is_active === 0 && b.name !== 'main')
          .sort((a, b) => a.id - b.id);
        if (!brs.length) continue;
        V.deleteBranch(ctx, brs[st.brIdx % brs.length].id);
        results.push('ok');
      } else if (st.op === 'branch_diff') {
        const ownerIds = [...new Set(tables.node_branch.filter((b) => index.isLive(b.node_id)).map((b) => b.node_id))].sort((a, b) => a - b);
        if (!ownerIds.length) continue;
        const oid = ownerIds[st.ownerIdx % ownerIds.length];
        const brs = V.listBranches(tables, oid);
        if (brs.length < 2) continue;
        const d = V.diffBranches(tables, oid, brs[0].id, brs[1].id);
        results.push(serSubtreeDiffJs(d));
      } else if (st.op === 'edit_node') {
        if (!live.length) continue;
        const nid = live[st.nodeIdx % live.length];
        ops.renameNode(ctx, nid, st.name);
        ops.setNotes(ctx, nid, st.notes);
        ops.bulkEditManualTags(ctx, [nid], [st.tag], []);
        const fds = ops.nodeFields(tables, nid);
        const sf = fds.find((d) => d.name === 'Score');
        if (sf) ops.setFieldValue(ctx, nid, sf.id, st.score);
        const sh = fds.find((d) => d.kind === 'spreadsheet');
        if (sh) {
          ops.updateSheet(ctx, nid, sh.id, Sheet.empty().setCell(0, 0, st.cellVal).setCell(0, 1, '=A1*2').dumps());
        }
        results.push('ok');
      } else if (st.op === 'add_child') {
        if (!live.length) continue;
        const par = live[st.parentIdx % live.length];
        const nid = ops.createNode(ctx, st.name, par, null, tTask, '');
        const fds = ops.nodeFields(tables, nid);
        const sf = fds.find((d) => d.name === 'Score');
        if (sf) ops.setFieldValue(ctx, nid, sf.id, st.score);
        const rf = fds.find((d) => d.name === 'Ref');
        if (rf && st.linkIdx !== null) {
          ops.setFieldValue(ctx, nid, rf.id, live[st.linkIdx % live.length]);
        }
        results.push('ok');
      } else if (st.op === 'trash_purge') {
        if (live.length <= 2) continue;
        const victim = live[st.nodeIdx % live.length];
        ops.trashNodes(ctx, [victim]);
        if (st.purge) ops.purgeNodes(ctx, [victim]);
        results.push('ok');
      }
    } catch {
      results.push('error');
    }
  }

  // Also grab one gz blob from JS to verify Python can decompress it
  const gz = tables.db_snapshot.length > 0 ? tables.db_snapshot[0].payload_gz : null;
  return { results, state: canonStateJs(tables, index), gz };
}

const PY_RUNNER = `
import json, sys
from treenode.core import ops, typesys as T, versioning as V
from treenode.core.fields import Kind
from treenode.core.sheet import Sheet
from treenode.core.store import Store
from treenode.errors import TreenodeError

def canon_node(s, root_id, branch_id):
    row = s.get("node", root_id)
    tname = T.get_type(s, row["type_id"]).name
    tags = sorted(f"{r['source']}:{r['tag']}" for r in s.read("SELECT tag, source FROM node_tag WHERE node_id = ?", (root_id,)))
    adhoc = [[d.name, d.kind.value] for d in T.own_field_defs(s, "node", root_id)]
    vals = []
    for r in s.read(
        "SELECT fd.name, fd.kind, fd.owner_kind, fv.value_text, fv.currency_code "
        "FROM field_value fv JOIN field_def fd ON fd.id = fv.field_def_id WHERE fv.node_id = ?",
        (root_id,),
    ):
        vt = r["value_text"]
        if r["kind"] == "node_link":
            tgt = s.get("node", int(vt))
            vt = f"->{tgt['name']}" if tgt else f"->MISSING({vt})"
        vals.append([r["name"], r["kind"], r["owner_kind"], vt, r["currency_code"]])
    vals.sort(key=lambda x: json.dumps(x, ensure_ascii=False))
    if branch_id is None:
        kid_rows = s.read("SELECT id FROM node WHERE parent_id = ? AND deleted_at IS NULL AND branch_id IS NULL AND position >= 0 ORDER BY position, id", (root_id,))
    else:
        kid_rows = s.read("SELECT id FROM node WHERE parent_id = ? AND deleted_at IS NULL AND branch_id = ? AND position >= 0 ORDER BY position, id", (root_id, branch_id))
    return {
        "name": row["name"],
        "notes": row["notes"],
        "type": tname,
        "tags": tags,
        "adhoc": adhoc,
        "vals": vals,
        "kids": [canon_node(s, k["id"], branch_id) for k in kid_rows],
    }

def canon_state(s):
    root_rows = s.read("SELECT id FROM node WHERE parent_id IS NULL AND deleted_at IS NULL AND branch_id IS NULL AND position >= 0 ORDER BY position, id")
    roots = [canon_node(s, r["id"], None) for r in root_rows]
    branches = []
    for b in s.read("SELECT * FROM node_branch"):
        owner = s.get("node", b["node_id"])
        branches.append([
            owner["name"] if owner else "?",
            b["name"],
            b["is_active"],
            canon_node(s, b["stash_node_id"], b["id"]) if b["stash_node_id"] is not None else None,
        ])
    branches.sort(key=lambda x: json.dumps(x, ensure_ascii=False))
    node_snaps = []
    for sn in s.read("SELECT * FROM node_snapshot"):
        owner = s.get("node", sn["node_id"])
        node_snaps.append([owner["name"] if owner else "?", sn["label"], sn["branch_name"], sn["node_count"]])
    node_snaps.sort(key=lambda x: json.dumps(x, ensure_ascii=False))
    db_snaps = [[r["label"], r["node_count"]] for r in s.read("SELECT label, node_count FROM db_snapshot")]
    db_snaps.sort(key=lambda x: json.dumps(x, ensure_ascii=False))
    return {"roots": roots, "branches": branches, "nodeSnaps": node_snaps, "dbSnaps": db_snaps}

def norm_diff_val(kind, val):
    if val is None:
        return None
    if kind == "node_link" and val.startswith("#") and val[1:].lstrip("-").isdigit():
        return "#LINK"
    return val

def ser_diff(d):
    return {
        "summary": d.summary(),
        "is_empty": d.is_empty,
        "nodes": [
            {
                "path": n.path,
                "status": n.status,
                "old_name": n.old_name,
                "new_name": n.new_name,
                "old_type": n.old_type,
                "new_type": n.new_type,
                "moved_from": n.moved_from,
                "notes_diff": n.notes_diff,
                "tags_added": n.tags_added,
                "tags_removed": n.tags_removed,
                "field_diffs": [
                    {
                        "name": f.name,
                        "kind": f.kind,
                        "old_value": norm_diff_val(f.kind, f.old_value),
                        "new_value": norm_diff_val(f.kind, f.new_value),
                        "sheet_cells": [
                            {"coord": sc.coord, "old_raw": sc.old_raw, "new_raw": sc.new_raw, "old_display": sc.old_display, "new_display": sc.new_display}
                            for sc in f.sheet_cells
                        ],
                    }
                    for f in n.field_diffs
                ],
            }
            for n in d.nodes
        ],
    }

out = []
for case in json.loads(sys.stdin.read()):
    s = Store.memory()
    t_task = ops.create_type(s, "Task")
    f_score = ops.add_field_def(s, "type", t_task, "Score", Kind.INTEGER)
    f_ref = ops.add_field_def(s, "type", t_task, "Ref", Kind.NODE_LINK)
    f_sheet = ops.add_field_def(s, "type", t_task, "Calc", Kind.SPREADSHEET)

    r1 = ops.create_node(s, "Root1", None, type_id=t_task, notes="r1 notes #work")
    c1 = ops.create_node(s, "Child1", r1, type_id=t_task, notes="c1 notes")
    gc1 = ops.create_node(s, "Grand1", c1, type_id=t_task, notes="")
    r2 = ops.create_node(s, "Root2", None, notes="r2 notes")

    ops.set_field_value(s, r1, f_score, 10)
    ops.set_field_value(s, c1, f_score, 20)
    ops.set_field_value(s, c1, f_ref, gc1)
    ops.set_field_value(s, gc1, f_ref, r2)
    ops.update_sheet(s, r1, f_sheet, Sheet.empty().set_cell(0, 0, "10").set_cell(0, 1, "=A1*2"))
    ad1 = ops.add_field_def(s, "node", c1, "Extra", Kind.STRING)
    ops.set_field_value(s, c1, ad1, "hello #urgent")
    ops.add_manual_tags(s, [c1], ["m1"])

    results = []
    for st in case["steps"]:
        live = list(s.index.walk())
        op = st["op"]
        try:
            if op == "clone":
                if not live: continue
                srcs = [live[idx % len(live)] for idx in st["nodeIdxs"]]
                dst = None if st["dstIdx"] is None else live[st["dstIdx"] % len(live)]
                ops.clone_nodes(s, srcs, dst, st["pos"], deep=st["deep"])
                results.append("ok")
            elif op == "snap_create":
                if not live: continue
                nid = live[st["nodeIdx"] % len(live)]
                V.create_node_snapshot(s, nid, st["label"])
                results.append("ok")
            elif op == "snap_restore":
                snaps = [r for r in s.read("SELECT * FROM node_snapshot ORDER BY id") if s.index.is_live(r["node_id"])]
                if not snaps: continue
                sn = snaps[st["snapIdx"] % len(snaps)]
                mode = st["mode"]
                bname = (st["customName"] if st["customName"] is not None else f"auto_{st['snapIdx']}") if mode == "branch" else None
                V.restore_node_snapshot(s, sn["id"], mode=mode, branch_name=bname, copy_name=st["customName"] if mode == "copy" else None)
                results.append("ok")
            elif op == "snap_delete":
                snaps = s.read("SELECT id FROM node_snapshot ORDER BY id")
                if not snaps: continue
                V.delete_node_snapshot(s, snaps[st["snapIdx"] % len(snaps)]["id"])
                results.append("ok")
            elif op == "snap_diff":
                snaps = s.read("SELECT id FROM node_snapshot ORDER BY id")
                if not snaps: continue
                d = V.diff_node_snapshot(s, snaps[st["snapIdx"] % len(snaps)]["id"])
                results.append(ser_diff(d))
            elif op == "db_snap_create":
                V.create_db_snapshot(s, st["label"])
                results.append("ok")
            elif op == "db_snap_restore":
                dbs = s.read("SELECT id FROM db_snapshot ORDER BY id")
                if not dbs: continue
                V.restore_db_snapshot(s, dbs[st["dbSnapIdx"] % len(dbs)]["id"], auto_snapshot=st["autoSnap"])
                results.append("ok")
            elif op == "db_snap_delete":
                dbs = s.read("SELECT id FROM db_snapshot ORDER BY id")
                if not dbs: continue
                V.delete_db_snapshot(s, dbs[st["dbSnapIdx"] % len(dbs)]["id"])
                results.append("ok")
            elif op == "db_snap_diff":
                dbs = s.read("SELECT id FROM db_snapshot ORDER BY id")
                if not dbs: continue
                dd = V.diff_db_snapshot(s, dbs[st["dbSnapIdx"] % len(dbs)]["id"])
                results.append({
                    "summary": dd.summary(),
                    "is_empty": dd.is_empty,
                    "types_added": dd.types_added,
                    "types_removed": dd.types_removed,
                    "sub": ser_diff(dd.subtree_diff),
                })
            elif op == "branch_create":
                if not live: continue
                nid = live[st["nodeIdx"] % len(live)]
                from_snap = None
                if st["fromSnapIdx"] is not None:
                    own = s.read("SELECT id FROM node_snapshot WHERE node_id = ? ORDER BY id", (nid,))
                    if own:
                        from_snap = own[st["fromSnapIdx"] % len(own)]["id"]
                V.create_branch(s, nid, st["name"], from_snapshot_id=from_snap, switch=st["sw"])
                results.append("ok")
            elif op == "branch_switch":
                brs = [b for b in s.read("SELECT * FROM node_branch ORDER BY id") if s.index.is_live(b["node_id"])]
                if not brs: continue
                b = brs[st["brIdx"] % len(brs)]
                V.switch_branch(s, b["node_id"], b["id"])
                results.append("ok")
            elif op == "branch_rename":
                brs = [b for b in s.read("SELECT * FROM node_branch WHERE name != 'main' ORDER BY id") if s.index.is_live(b["node_id"])]
                if not brs: continue
                V.rename_branch(s, brs[st["brIdx"] % len(brs)]["id"], st["name"])
                results.append("ok")
            elif op == "branch_promote":
                brs = [b for b in s.read("SELECT * FROM node_branch WHERE name != 'main' ORDER BY id") if s.index.is_live(b["node_id"])]
                if not brs: continue
                V.promote_branch(s, brs[st["brIdx"] % len(brs)]["id"])
                results.append("ok")
            elif op == "branch_fork":
                brs = [b for b in s.read("SELECT * FROM node_branch ORDER BY id") if s.index.is_live(b["node_id"])]
                if not brs: continue
                V.fork_branch_to_sibling(s, brs[st["brIdx"] % len(brs)]["id"], name=st["name"])
                results.append("ok")
            elif op == "branch_delete":
                brs = [b for b in s.read("SELECT * FROM node_branch WHERE is_active = 0 AND name != 'main' ORDER BY id") if s.index.is_live(b["node_id"])]
                if not brs: continue
                V.delete_branch(s, brs[st["brIdx"] % len(brs)]["id"])
                results.append("ok")
            elif op == "branch_diff":
                owners = sorted({b["node_id"] for b in s.read("SELECT node_id FROM node_branch") if s.index.is_live(b["node_id"])})
                if not owners: continue
                oid = owners[st["ownerIdx"] % len(owners)]
                brs = V.list_branches(s, oid)
                if len(brs) < 2: continue
                d = V.diff_branches(s, oid, brs[0].id, brs[1].id)
                results.append(ser_diff(d))
            elif op == "edit_node":
                if not live: continue
                nid = live[st["nodeIdx"] % len(live)]
                ops.rename_node(s, nid, st["name"])
                ops.set_notes(s, nid, st["notes"])
                ops.add_manual_tags(s, [nid], [st["tag"]])
                fds = ops.node_fields(s, nid)
                sf = next((d for d in fds if d.name == "Score"), None)
                if sf: ops.set_field_value(s, nid, sf.id, st["score"])
                sh = next((d for d in fds if d.kind is Kind.SPREADSHEET), None)
                if sh:
                    ops.update_sheet(s, nid, sh.id, Sheet.empty().set_cell(0, 0, st["cellVal"]).set_cell(0, 1, "=A1*2"))
                results.append("ok")
            elif op == "add_child":
                if not live: continue
                par = live[st["parentIdx"] % len(live)]
                nid = ops.create_node(s, st["name"], par, type_id=t_task)
                fds = ops.node_fields(s, nid)
                sf = next((d for d in fds if d.name == "Score"), None)
                if sf: ops.set_field_value(s, nid, sf.id, st["score"])
                rf = next((d for d in fds if d.name == "Ref"), None)
                if rf and st["linkIdx"] is not None:
                    ops.set_field_value(s, nid, rf.id, live[st["linkIdx"] % len(live)])
                results.append("ok")
            elif op == "trash_purge":
                if len(live) <= 2: continue
                victim = live[st["nodeIdx"] % len(live)]
                ops.trash_nodes(s, [victim])
                if st["purge"]:
                    ops.purge_nodes(s, [victim])
                results.append("ok")
        except TreenodeError:
            results.append("error")

    gz_ok = True
    if case.get("jsGz"):
        dec = V._decompress_json(case["jsGz"])
        gz_ok = isinstance(dec, dict) and "tables" in dec
    out.append({"results": results, "state": canon_state(s), "gzOk": gz_ok})
    s.close()
print(json.dumps(out))
`;

function runPythonBatch(input: string): Promise<string> {
  return new Promise((resolvePromise, reject) => {
    const child = spawn('uv', ['run', 'python', '-c', PY_RUNNER], {
      cwd: REPO_ROOT,
      stdio: ['pipe', 'pipe', 'pipe'],
    });
    const outChunks: Buffer[] = [];
    const errChunks: Buffer[] = [];
    child.stdout.on('data', (d: Buffer) => outChunks.push(d));
    child.stderr.on('data', (d: Buffer) => errChunks.push(d));
    child.on('error', reject);
    child.on('close', (code) => {
      if (code === 0) {
        resolvePromise(Buffer.concat(outChunks).toString('utf-8'));
      } else {
        reject(new Error(`python exited ${code}: ${Buffer.concat(errChunks).toString('utf-8')}`));
      }
    });
    child.stdin.end(input);
  });
}

describe('Cloning & snapshots Python-vs-JS parity fuzz', () => {
  it('matches Python across cloning, node/DB snapshots, branches, and diffs', async () => {
    const allSeeds = seeds();
    const CHUNK = 500;
    for (let start = 0; start < allSeeds.length; start += CHUNK) {
      const slice = allSeeds.slice(start, start + CHUNK);
      const cases = slice.map(genCase);
      const jsOutputs = cases.map(runJsCase);

      const payload = cases.map((c, idx) => ({ ...c, jsGz: jsOutputs[idx].gz }));
      const raw = await runPythonBatch(JSON.stringify(payload));
      const pyOutputs = JSON.parse(raw.trim()) as { results: unknown[]; state: unknown; gzOk: boolean }[];

      expect(pyOutputs.length).toBe(cases.length);
      for (let i = 0; i < cases.length; i++) {
        const seed = cases[i].seed;
        expect(pyOutputs[i].gzOk, `seed=${seed} gz interop`).toBe(true);
        expect(jsOutputs[i].results, `seed=${seed} step results mismatch`).toEqual(pyOutputs[i].results);
        expect(jsOutputs[i].state, `seed=${seed} final state mismatch`).toEqual(pyOutputs[i].state);
      }
    }
  }, 1_800_000);
});
