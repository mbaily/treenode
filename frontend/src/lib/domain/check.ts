/**
 * Client-side database integrity check & repair (mirrors `src/treenode/core/check.py`).
 * Used for standalone browser-only IndexedDB databases and offline inspection.
 */

import { NodeIndex } from '../index';
import type { DbTables } from '../types';
import { TAG_PARSED_KINDS } from './fields';
import * as ops from './ops';
import { parseTags } from './tags';
import { allTypes, effectiveTypeFields } from './typesys';
import { iterWikilinks, resolveWikilink } from './wikilinks';

export interface CheckIssue {
  kind: string;
  message: string;
  ids: number[];
  repairable: boolean;
}

function findCycles(rows: Map<number, { parent_id: number | null }>): number[] {
  const state = new Map<number, number>(); // 1=visiting, 2=ok, 3=cyclic
  const out: number[] = [];
  for (const start of rows.keys()) {
    const path: number[] = [];
    let cur: number | null = start;
    while (cur !== null && rows.has(cur) && !state.has(cur)) {
      state.set(cur, 1);
      path.push(cur);
      cur = rows.get(cur)!.parent_id;
    }
    const cyclic = cur !== null && (state.get(cur) === 1 || state.get(cur) === 3);
    for (const p of path) {
      state.set(p, cyclic ? 3 : 2);
      if (cyclic) out.push(p);
    }
  }
  return out;
}

export function checkTables(tables: DbTables, index?: NodeIndex): CheckIssue[] {
  const idx = index ?? new NodeIndex(tables.node);
  const issues: CheckIssue[] = [];
  const add = (kind: string, message: string, ids: number[], repairable = true) => {
    issues.push({ kind, message, ids, repairable });
  };

  const nodeMap = new Map(tables.node.map((n) => [n.id, n]));
  const typeMap = new Map(tables.type.map((t) => [t.id, t]));

  // Orphans & cycles
  const nodeOrphans = tables.node
    .filter((n) => n.parent_id !== null && !nodeMap.has(n.parent_id))
    .map((n) => n.id);
  if (nodeOrphans.length > 0) {
    add('node_orphan', `${nodeOrphans.length} node(s) with missing parent`, nodeOrphans);
  }
  const typeOrphans = tables.type
    .filter((t) => t.parent_id !== null && !typeMap.has(t.parent_id))
    .map((t) => t.id);
  if (typeOrphans.length > 0) {
    add('type_orphan', `${typeOrphans.length} type(s) with missing parent`, typeOrphans);
  }

  const nodeCycles = findCycles(nodeMap);
  if (nodeCycles.length > 0) {
    add('node_cycle', `${nodeCycles.length} node(s) in a parent cycle`, nodeCycles);
  }
  const typeCycles = findCycles(typeMap);
  if (typeCycles.length > 0) {
    add('type_cycle', `${typeCycles.length} type(s) in a parent cycle`, typeCycles);
  }

  // Trashed roots must be detached
  const badTrash = tables.node
    .filter((n) => n.deleted_at !== null && n.parent_id !== null)
    .map((n) => n.id);
  if (badTrash.length > 0) {
    add('trash_attached', `${badTrash.length} trashed node(s) still attached`, badTrash);
  }

  // Sibling positions
  const nodeGroups = new Map<number | null, typeof tables.node>();
  for (const n of tables.node) {
    if (n.deleted_at === null && n.branch_id === null && n.position >= 0) {
      let arr = nodeGroups.get(n.parent_id);
      if (!arr) {
        arr = [];
        nodeGroups.set(n.parent_id, arr);
      }
      arr.push(n);
    }
  }
  const badNodePos: number[] = [];
  let badNodePosCount = 0;
  for (const [p, kids] of nodeGroups) {
    kids.sort((a, b) => a.position - b.position || a.id - b.id);
    if (kids.some((k, i) => k.position !== i)) {
      badNodePosCount++;
      if (p !== null) badNodePos.push(p);
    }
  }
  if (badNodePosCount > 0) {
    add('node_positions', `${badNodePosCount} node sibling list(s) with gaps/duplicates`, badNodePos);
  }

  const typeGroups = new Map<number | null, typeof tables.type>();
  for (const t of tables.type) {
    if (t.position >= 0) {
      let arr = typeGroups.get(t.parent_id);
      if (!arr) {
        arr = [];
        typeGroups.set(t.parent_id, arr);
      }
      arr.push(t);
    }
  }
  const badTypePos: number[] = [];
  let badTypePosCount = 0;
  for (const [p, kids] of typeGroups) {
    kids.sort((a, b) => a.position - b.position || a.id - b.id);
    if (kids.some((k, i) => k.position !== i)) {
      badTypePosCount++;
      if (p !== null) badTypePos.push(p);
    }
  }
  if (badTypePosCount > 0) {
    add('type_positions', `${badTypePosCount} type sibling list(s) with gaps/duplicates`, badTypePos);
  }

  // Field defs & values
  const defMap = new Map(tables.field_def.map((d) => [d.id, d]));
  const deadDefs = tables.field_def
    .filter(
      (d) =>
        (d.owner_kind === 'node' && !nodeMap.has(d.owner_id)) ||
        (d.owner_kind === 'type' && !typeMap.has(d.owner_id)) ||
        (d.overrides_def_id !== null && !defMap.has(d.overrides_def_id)),
    )
    .map((d) => d.id);
  if (deadDefs.length > 0) {
    add('field_def_orphan', `${deadDefs.length} field definition(s) with missing owner`, deadDefs);
  }
  const deadDefSet = new Set(deadDefs);

  const strayNodes = new Set<number>();
  const chainCache = new Map<number, Set<number>>();
  for (const fv of tables.field_value) {
    const d = defMap.get(fv.field_def_id);
    const n = nodeMap.get(fv.node_id);
    if (!n || !d || deadDefSet.has(fv.field_def_id)) {
      strayNodes.add(fv.node_id);
      continue;
    }
    if (d.owner_kind === 'node') {
      if (d.owner_id !== fv.node_id) strayNodes.add(fv.node_id);
      continue;
    }
    let eff = chainCache.get(n.type_id);
    if (!eff) {
      eff = new Set(effectiveTypeFields(tables, n.type_id).map((x) => x.id));
      chainCache.set(n.type_id, eff);
    }
    if (!eff.has(fv.field_def_id)) strayNodes.add(fv.node_id);
  }
  if (strayNodes.size > 0) {
    add(
      'field_value_stray',
      `${strayNodes.size} node(s) with values for fields they don't have`,
      [...strayNodes].sort((a, b) => a - b),
    );
  }

  // Broken node_link fields
  const STRICT_INT_RE = /^[+-]?\d+$/;
  const brokenLinkNodes = new Set<number>();
  let brokenLinkCount = 0;
  for (const fv of tables.field_value) {
    const d = defMap.get(fv.field_def_id);
    if (d && d.kind === 'node_link') {
      const raw = fv.value_text.trim();
      const target = STRICT_INT_RE.test(raw) ? Number(raw) : NaN;
      if (!Number.isInteger(target) || !nodeMap.has(target)) {
        brokenLinkCount++;
        brokenLinkNodes.add(fv.node_id);
      }
    }
  }
  if (brokenLinkCount > 0) {
    add(
      'broken_link',
      `${brokenLinkCount} link field(s) pointing at missing nodes`,
      [...brokenLinkNodes].sort((a, b) => a - b),
    );
  }

  // Missing required fields
  const reqTypes = new Set(
    allTypes(tables)
      .filter((t) => effectiveTypeFields(tables, t.id).some((d) => d.required))
      .map((t) => t.id),
  );
  const hasReqAdhoc = new Set(
    tables.field_def
      .filter((d) => d.owner_kind === 'node' && d.required === 1)
      .map((d) => d.owner_id),
  );
  const typeDefCache = new Map();
  const missingReq: number[] = [];
  for (const nid of idx.walk()) {
    const e = idx.get(nid)!;
    if ((reqTypes.has(e.type_id) || hasReqAdhoc.has(nid)) && ops.missingRequired(tables, nid, typeDefCache).length > 0) {
      missingReq.push(nid);
    }
  }
  if (missingReq.length > 0) {
    add(
      'missing_required',
      `${missingReq.length} node(s) missing required field values`,
      missingReq,
      false,
    );
  }

  // Tag cache
  const parsedByNode = new Map<number, Set<string>>();
  for (const nt of tables.node_tag) {
    if (nt.source === 'parsed') {
      let s = parsedByNode.get(nt.node_id);
      if (!s) {
        s = new Set();
        parsedByNode.set(nt.node_id, s);
      }
      s.add(nt.tag);
    }
  }
  const staleTagNodes: number[] = [];
  for (const n of tables.node) {
    const want = new Set<string>();
    for (const t of parseTags(n.name)) want.add(t);
    for (const t of parseTags(n.notes)) want.add(t);
    for (const fv of tables.field_value) {
      if (fv.node_id !== n.id) continue;
      const d = defMap.get(fv.field_def_id);
      if (d && TAG_PARSED_KINDS.has(d.kind)) {
        for (const t of parseTags(fv.value_text)) want.add(t);
      }
    }
    const have = parsedByNode.get(n.id) ?? new Set<string>();
    if (want.size !== have.size || [...want].some((t) => !have.has(t))) {
      staleTagNodes.push(n.id);
    }
  }
  if (staleTagNodes.length > 0) {
    add('tag_cache', `${staleTagNodes.length} node(s) with out-of-date hashtags`, staleTagNodes);
  }

  // Broken wiki links
  const brokenWikiNodes = new Set<number>();
  let brokenWikiCount = 0;
  for (const n of tables.node) {
    if (!idx.isLive(n.id)) continue;
    if (n.notes.includes('[[')) {
      for (const wl of iterWikilinks(n.notes)) {
        if (resolveWikilink(idx, n.id, wl).status === 'broken') {
          brokenWikiCount++;
          brokenWikiNodes.add(n.id);
        }
      }
    }
  }
  for (const fv of tables.field_value) {
    if (!fv.value_text.includes('[[')) continue;
    if (!idx.isLive(fv.node_id)) continue;
    const d = defMap.get(fv.field_def_id);
    if (d && d.kind === 'text') {
      for (const wl of iterWikilinks(fv.value_text)) {
        if (resolveWikilink(idx, fv.node_id, wl).status === 'broken') {
          brokenWikiCount++;
          brokenWikiNodes.add(fv.node_id);
        }
      }
    }
  }
  if (brokenWikiCount > 0) {
    add(
      'broken_wikilink',
      `${brokenWikiCount} broken wiki link(s) in ${brokenWikiNodes.size} node(s)`,
      [...brokenWikiNodes].sort((a, b) => a - b),
      false,
    );
  }

  return issues;
}

export function repairTables(ctx: ops.OpContext): { repaired: number; remaining: CheckIssue[] } {
  const { tables, index } = ctx;
  const before = checkTables(tables, index);
  const repairableCount = before.filter((i) => i.repairable).length;

  const nodeIds = new Set(tables.node.map((n) => n.id));
  const typeIds = new Set(tables.type.map((t) => t.id));

  // Fix orphans & cycles
  for (const n of tables.node) {
    if (n.parent_id !== null && !nodeIds.has(n.parent_id)) {
      n.parent_id = null;
      n.position = 1_000_000_000;
    }
  }
  for (const t of tables.type) {
    if (t.parent_id !== null && !typeIds.has(t.parent_id)) {
      t.parent_id = 1;
      t.position = 1_000_000_000;
    }
  }
  const nodeMap = new Map(tables.node.map((n) => [n.id, n]));
  for (const cid of findCycles(nodeMap)) {
    if (findCycles(nodeMap).includes(cid)) {
      const n = nodeMap.get(cid)!;
      n.parent_id = null;
      n.position = 1_000_000_000;
    }
  }
  const typeMap = new Map(tables.type.map((t) => [t.id, t]));
  for (const cid of findCycles(typeMap)) {
    if (findCycles(typeMap).includes(cid)) {
      const t = typeMap.get(cid)!;
      t.parent_id = 1;
      t.position = 1_000_000_000;
    }
  }

  // Detach trashed roots
  for (const n of tables.node) {
    if (n.deleted_at !== null && n.parent_id !== null) {
      n.parent_id = null;
      n.position = -1;
    }
  }

  // Compact sibling positions
  const groups = new Map<number | null, typeof tables.node>();
  for (const n of tables.node) {
    if (n.deleted_at === null && n.branch_id === null && n.position >= 0) {
      let arr = groups.get(n.parent_id);
      if (!arr) {
        arr = [];
        groups.set(n.parent_id, arr);
      }
      arr.push(n);
    }
  }
  for (const kids of groups.values()) {
    kids.sort((a, b) => a.position - b.position || a.id - b.id);
    kids.forEach((k, i) => {
      k.position = i;
    });
  }
  const typeGroups = new Map<number | null, typeof tables.type>();
  for (const t of tables.type) {
    if (t.position >= 0) {
      let arr = typeGroups.get(t.parent_id);
      if (!arr) {
        arr = [];
        typeGroups.set(t.parent_id, arr);
      }
      arr.push(t);
    }
  }
  for (const kids of typeGroups.values()) {
    kids.sort((a, b) => a.position - b.position || a.id - b.id);
    kids.forEach((k, i) => {
      k.position = i;
    });
  }

  // Remove orphaned field_defs
  const defIds = new Set(tables.field_def.map((d) => d.id));
  const deadDefs = new Set(
    tables.field_def
      .filter(
        (d) =>
          (d.owner_kind === 'node' && !nodeIds.has(d.owner_id)) ||
          (d.owner_kind === 'type' && !typeIds.has(d.owner_id)) ||
          (d.overrides_def_id !== null && !defIds.has(d.overrides_def_id)),
      )
      .map((d) => d.id),
  );
  if (deadDefs.size > 0) {
    tables.field_def = tables.field_def.filter((d) => !deadDefs.has(d.id));
    tables.field_value = tables.field_value.filter((v) => !deadDefs.has(v.field_def_id));
  }

  // Remove broken node_links & stray field values
  const liveDefMap = new Map(tables.field_def.map((d) => [d.id, d]));
  tables.field_value = tables.field_value.filter((v) => {
    if (!nodeIds.has(v.node_id)) return false;
    const d = liveDefMap.get(v.field_def_id);
    if (!d) return false;
    if (d.owner_kind === 'node' && d.owner_id !== v.node_id) return false;
    if (d.kind === 'node_link') {
      const raw = v.value_text.trim();
      const target = /^[+-]?\d+$/.test(raw) ? Number(raw) : NaN;
      if (!Number.isInteger(target) || !nodeIds.has(target)) return false;
    }
    return true;
  });

  // Reconcile stray type field values and recompute parsed tags
  for (const n of tables.node) {
    ops.reconcileFields(ctx, n.id, new Set());
    ops.recomputeParsedTags(tables, n.id);
  }

  index.rebuild(tables.node);
  return { repaired: repairableCount, remaining: checkTables(tables, index) };
}
