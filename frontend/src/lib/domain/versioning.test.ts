import { execFileSync } from 'node:child_process';
import path from 'node:path';
import { describe, expect, it } from 'vitest';
import { NodeIndex } from '../index';
import type { DbTables } from '../types';
import * as ops from './ops';
import { Sheet } from './sheet';
import * as V from './versioning';

const REPO_ROOT = path.resolve(__dirname, '../../../..');

function runPy(script: string): unknown {
  const out = execFileSync('uv', ['run', 'python', '-c', script], {
    cwd: REPO_ROOT,
    encoding: 'utf-8',
  });
  return JSON.parse(out.trim());
}

function makeEmptyDb(): { ctx: ops.OpContext; tables: DbTables; index: NodeIndex } {
  const tables: DbTables = {
    type: [
      {
        id: 1,
        name: 'Node',
        parent_id: null,
        position: 0,
        icon: null,
        color: null,
        builtin: 1,
        child_type_id: null,
      },
    ],
    type_default_tag: [],
    node: [],
    node_tag: [],
    field_def: [],
    field_value: [],
    bookmark: [],
    saved_search: [],
    voice_readout: [],
    planner_profile: [{ id: 1, name: 'Default', position: 0 }],
    planner_context: [],
    planner_state: [],
    node_snapshot: [],
    node_branch: [],
    db_snapshot: [],
  };
  const index = new NodeIndex();
  let nextId = -1;
  const ctx: ops.OpContext = {
    tables,
    index,
    allocId: () => nextId--,
    defaultCurrency: 'AUD',
  };
  return { ctx, tables, index };
}

describe('Versioning Python-vs-JS cross-engine parity', () => {
  it('interoperates zlib+base64 gz: DB snapshot compression with Python', () => {
    const sample = { v: 1, hello: 'world 🌍', nums: [1, 2, 3] };
    const jsGz = V.compressJson(sample);
    expect(jsGz.startsWith('gz:')).toBe(true);
    expect(V.decompressJson(jsGz)).toEqual(sample);

    const pyRes = runPy(`
import json
from treenode.core.versioning import _compress_json, _decompress_json
decoded = _decompress_json(${JSON.stringify(jsGz)})
reencoded = _compress_json(decoded)
print(json.dumps({"decoded": decoded, "reencoded": reencoded}))
`) as { decoded: unknown; reencoded: string };

    expect(pyRes.decoded).toEqual(sample);
    expect(V.decompressJson(pyRes.reencoded)).toEqual(sample);
  });

  it('matches Python branch diff, node snapshot diff & restore modes, and DB snapshot diff & restore', () => {
    // 1. Run scenario in Python and capture serialized snapshot + diff results
    const pyData = runPy(`
import json
from treenode.core import ops, versioning as V
from treenode.core.fields import Kind
from treenode.core.sheet import Sheet
from treenode.core.store import Store

s = Store.memory()
proj = ops.create_node(s, "Project")
ops.set_notes(s, proj, "Line 1\\nLine 2")
c1 = ops.create_node(s, "Task A", proj)
sh_did = ops.add_field_def(s, "node", proj, "Budget", Kind.SPREADSHEET)
ops.update_sheet(s, proj, sh_did, Sheet.empty().set_cell(0, 0, "100").set_cell(0, 1, "=A1*2"))

snap1 = V.create_node_snapshot(s, proj, "v1")
b_alt = V.create_branch(s, proj, "plan-b", switch=True)
ops.rename_node(s, proj, "Project Stretch")
ops.set_notes(s, proj, "Line 1\\nLine 2 edited")
ops.create_node(s, "Task B", proj)
alt_sh_did = ops.spreadsheet_fields(s, proj)[0].id
ops.update_sheet(s, proj, alt_sh_did, Sheet.empty().set_cell(0, 0, "500").set_cell(0, 1, "=A1*2"))

brs = {b.name: b for b in V.list_branches(s, proj)}
bdiff = V.diff_branches(s, proj, brs["main"].id, b_alt)
sdiff = V.diff_node_snapshot(s, snap1)

db_s = V.create_db_snapshot(s, "base-db")
t_extra = ops.create_type(s, "Extra")
ops.create_node(s, "Gamma", type_id=t_extra)
dbdiff = V.diff_db_snapshot(s, db_s)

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
                "field_diffs": [
                    {
                        "name": f.name,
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

print(json.dumps({
    "bdiff": ser_diff(bdiff),
    "sdiff": ser_diff(sdiff),
    "dbdiff": {
        "summary": dbdiff.summary(),
        "types_added": dbdiff.types_added,
        "types_removed": dbdiff.types_removed,
        "sub": ser_diff(dbdiff.subtree_diff),
    },
}))
`) as {
      bdiff: unknown;
      sdiff: unknown;
      dbdiff: { summary: string; types_added: string[]; types_removed: string[]; sub: unknown };
    };

    // 2. Run identical scenario in JS engine
    const { ctx, tables } = makeEmptyDb();
    const proj = ops.createNode(ctx, 'Project');
    ops.setNotes(ctx, proj, 'Line 1\nLine 2');
    ops.createNode(ctx, 'Task A', proj);
    const shDid = ops.addFieldDef(ctx, 'node', proj, 'Budget', 'spreadsheet');
    ops.updateSheet(
      ctx,
      proj,
      shDid,
      Sheet.empty().setCell(0, 0, '100').setCell(0, 1, '=A1*2').dumps(),
    );

    const snap1 = V.createNodeSnapshot(ctx, proj, 'v1');
    const bAlt = V.createBranch(ctx, proj, 'plan-b', { switchBranch: true });
    ops.renameNode(ctx, proj, 'Project Stretch');
    ops.setNotes(ctx, proj, 'Line 1\nLine 2 edited');
    ops.createNode(ctx, 'Task B', proj);
    const altShDid = ops.spreadsheetFields(tables, proj)[0].id;
    ops.updateSheet(
      ctx,
      proj,
      altShDid,
      Sheet.empty().setCell(0, 0, '500').setCell(0, 1, '=A1*2').dumps(),
    );

    const brs = Object.fromEntries(V.listBranches(tables, proj).map((b) => [b.name, b]));
    const jsBdiff = V.diffBranches(tables, proj, brs.main.id, bAlt);
    const jsSdiff = V.diffNodeSnapshot(tables, snap1);

    const dbS = V.createDbSnapshot(ctx, 'base-db');
    const tExtra = ops.createType(ctx, 'Extra');
    ops.createNode(ctx, 'Gamma', null, null, tExtra);
    const jsDbDiff = V.diffDbSnapshot(tables, dbS);

    const serJs = (d: V.SubtreeDiff) => ({
      summary: d.summary,
      is_empty: d.is_empty,
      nodes: d.nodes.map((n) => ({
        path: n.path,
        status: n.status,
        old_name: n.old_name,
        new_name: n.new_name,
        field_diffs: n.field_diffs.map((f) => ({
          name: f.name,
          sheet_cells: f.sheet_cells.map((sc) => ({
            coord: sc.coord,
            old_raw: sc.old_raw,
            new_raw: sc.new_raw,
            old_display: sc.old_display,
            new_display: sc.new_display,
          })),
        })),
      })),
    });

    expect(serJs(jsBdiff)).toEqual(pyData.bdiff);
    expect(serJs(jsSdiff)).toEqual(pyData.sdiff);
    expect({
      summary: jsDbDiff.summary,
      types_added: jsDbDiff.types_added,
      types_removed: jsDbDiff.types_removed,
      sub: serJs(jsDbDiff.subtree_diff),
    }).toEqual(pyData.dbdiff);

    // Verify restore modes, promote, fork, delete, and DB restore work cleanly offline!
    const copyId = V.restoreNodeSnapshot(ctx, snap1, { mode: 'copy' });
    expect(ctx.index.get(copyId)?.name).toBe('Project (v1)');

    const forkId = V.forkBranchToSibling(ctx, bAlt);
    expect(ctx.index.get(forkId)?.name).toBe('Project Stretch (plan-b)');

    V.renameBranch(ctx, bAlt, 'plan-winner');
    expect(V.activeBranchName(tables, proj)).toBe('plan-winner');

    const safetySnap = V.promoteBranch(ctx, bAlt);
    expect(V.listBranches(tables, proj)).toEqual([]);
    expect(V.listNodeSnapshots(tables, proj).some((s) => s.id === safetySnap)).toBe(true);

    // Restore DB snapshot -> removes Gamma & creates safety DB snapshot!
    const dbSafety = V.restoreDbSnapshot(ctx, dbS, true);
    expect(dbSafety).not.toBeNull();
    expect(V.listDbSnapshots(tables).length).toBe(2);
    expect([...ctx.index.walk()].map((id) => ctx.index.get(id)?.name)).not.toContain('Gamma');
  });
});
