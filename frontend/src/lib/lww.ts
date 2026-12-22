/**
 * Monotonic microsecond UTC timestamps, field-level LWW helpers, and
 * temp-ID remapping across DB tables, outbox ops, wikilinks, and URLs.
 */

import type { DbTables, IdMap, LwwMap, SyncOp, TableName } from './types';
import { pyCmp, pyStrip } from './domain/pystr';
import { TABLE_PKS } from './types';
import { remapPlannerSessionDict, remapPlannerStateKey, stableJsonStringify } from './domain/planner';

let _lastEpochMs = 0;
let _subMsCounter = 0;

/** Generate a strictly monotonic 27-char ISO-8601 UTC microsecond timestamp. */
let _fixedNow: string | null = null;

/**
 * Run fn with monotonicUtcNow() returning ts. Used while applying one edit
 * locally so its row stamps (created_at, modified_at, ...) equal the edit's
 * sync timestamp, which the server also uses as its row stamp (store.row_stamp):
 * the server's echo then matches the local rows and needs no second write.
 */
export function withFixedNow<T>(ts: string, fn: () => T): T {
  const prev = _fixedNow;
  _fixedNow = ts;
  try {
    return fn();
  } finally {
    _fixedNow = prev;
  }
}

export function monotonicUtcNow(): string {
  if (_fixedNow !== null) return _fixedNow;
  const nowMs = Date.now();
  if (nowMs > _lastEpochMs) {
    _lastEpochMs = nowMs;
    _subMsCounter = 0;
  } else {
    _subMsCounter += 1;
    if (_subMsCounter >= 1000) {
      _lastEpochMs += 1;
      _subMsCounter = 0;
    }
  }
  const iso = new Date(_lastEpochMs).toISOString(); // YYYY-MM-DDTHH:MM:SS.mmmZ
  const us = String(_subMsCounter).padStart(3, '0');
  return iso.slice(0, -1) + us + 'Z';
}

/** Same bound as Python `store.MAX_CLIENT_CLOCK_AHEAD`. */
const MAX_CLOCK_AHEAD_MS = 5 * 60 * 1000;

/**
 * Never stamp a later edit at or before `ts`, an edit already seen here.
 * Clocks differ between devices. Without this, renaming a node just pulled
 * from a device whose clock runs ahead loses to the name being replaced.
 */
export function observeUtc(ts: string): void {
  const m = /^(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{3})(\d{3})Z$/.exec(ts);
  const ms = m ? Date.parse(`${m[1]}Z`) : NaN;
  if (!m || Number.isNaN(ms)) return;
  const us = Number(m[2]);
  if (ms > _lastEpochMs || (ms === _lastEpochMs && us > _subMsCounter)) {
    _lastEpochMs = ms;
    _subMsCounter = us;
  }
}

/**
 * The newest edit in a pull ('' if none). A stamp far ahead of the server's
 * clock was left by a device with a wrong date before the server bounded them
 * (S32): never follow that one. Older servers do not send their clock.
 */
export function newestSeen(lww: LwwMap, serverNow: string | undefined): string {
  const now = Date.parse(serverNow ?? '');
  if (Number.isNaN(now)) return '';
  const limit = new Date(now + MAX_CLOCK_AHEAD_MS).toISOString();
  let seen = '';
  for (const [ts] of Object.values(lww)) if (ts > seen && ts <= limit) seen = ts;
  return seen;
}

/** Normalize any ISO-8601 UTC timestamp to fixed 27-char microsecond UTC form. */
export function normalizeTs(ts: string): string {
  const m = /^(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2})(?:\.(\d+))?Z$/.exec(ts.trim());
  if (m) {
    const frac = (m[2] ?? '').padEnd(6, '0').slice(0, 6);
    return `${m[1]}.${frac}Z`;
  }
  const d = new Date(ts);
  if (Number.isNaN(d.getTime())) return monotonicUtcNow();
  return d.toISOString().slice(0, -1) + '000Z';
}

/**
 * Exact match with Python `treenode.core.sync.lww_wins`.
 * Returns true if `(ts, writer)` wins over `current`.
 */
export function lwwWins(
  current: [string, string] | undefined,
  ts: string,
  writer: string,
): boolean {
  if (!current) return true;
  const [curTs, curWriter] = current;
  if (ts !== curTs) return ts > curTs;
  if (writer === curWriter) return true;
  return pyCmp(writer, curWriter) > 0;
}

export function mergeLwwMaps(base: LwwMap, incoming: LwwMap): LwwMap {
  const out: LwwMap = { ...base };
  for (const [k, [ts, writer]] of Object.entries(incoming)) {
    if (lwwWins(out[k], ts, writer)) {
      out[k] = [ts, writer];
    }
  }
  return out;
}

const TEMP_WIKILINK_RE = /\[\[([ \t]*)#(-\d+)(?=[ \t]*(?:\\?\||\]|#))/g;

export function remapWikilinksText(text: string, nodeMap: Record<string, number>): string {
  if (!text || !text.includes('[[') || !text.includes('#-')) return text;
  return text.replace(TEMP_WIKILINK_RE, (full, ws: string, negId: string) => {
    const mapped = nodeMap[negId];
    return mapped !== undefined ? `[[${ws}#${mapped}` : full;
  });
}

export function remapSnapshotPayload(
  payloadJson: string,
  nodeMap: Record<string, number> | undefined,
  typeMap: Record<string, number> | undefined,
): string {
  if (!payloadJson || (!nodeMap && !typeMap)) return payloadJson;
  let root: unknown;
  try {
    root = JSON.parse(payloadJson);
  } catch {
    return payloadJson;
  }
  if (!root || typeof root !== 'object' || Array.isArray(root)) return payloadJson;
  let changed = false;

  const walk = (node: Record<string, unknown>) => {
    if (node.orig_id != null && nodeMap) {
      const mapped = nodeMap[String(node.orig_id)];
      if (mapped !== undefined) {
        node.orig_id = mapped;
        changed = true;
      }
    }
    if (node.type_id != null && typeMap) {
      const mapped = typeMap[String(node.type_id)];
      if (mapped !== undefined) {
        node.type_id = mapped;
        changed = true;
      }
    }
    if (typeof node.notes === 'string' && nodeMap) {
      const next = remapWikilinksText(node.notes, nodeMap);
      if (next !== node.notes) {
        node.notes = next;
        changed = true;
      }
    }
    if (Array.isArray(node.adhoc_defs) && nodeMap) {
      for (const d of node.adhoc_defs) {
        if (d && typeof d === 'object' && d.options && typeof d.options === 'object') {
          const opts = d.options as Record<string, unknown>;
          if (typeof opts.default_value === 'string') {
            const next = remapFieldDefault(d.kind, opts.default_value, nodeMap);
            if (next !== opts.default_value) {
              opts.default_value = next;
              changed = true;
            }
          }
        }
      }
    }
    if (Array.isArray(node.values) && nodeMap) {
      for (const v of node.values) {
        if (v && typeof v === 'object' && typeof v.value_text === 'string') {
          if (v.kind === 'node_link') {
            const mapped = nodeMap[v.value_text];
            if (mapped !== undefined) {
              v.value_text = String(mapped);
              v.value_num = mapped;
              changed = true;
            }
          } else if (v.kind === 'text') {
            const next = remapWikilinksText(v.value_text, nodeMap);
            if (next !== v.value_text) {
              v.value_text = next;
              changed = true;
            }
          }
        }
      }
    }
    if (Array.isArray(node.children)) {
      for (const c of node.children) {
        if (c && typeof c === 'object' && !Array.isArray(c)) walk(c as Record<string, unknown>);
      }
    }
  };

  walk(root as Record<string, unknown>);
  return changed ? JSON.stringify(root) : payloadJson;
}

function remapFieldDefault(kind: unknown, value: string, nodeMap: Record<string, number>): string {
  if (kind === 'text') return remapWikilinksText(value, nodeMap);
  if (kind === 'node_link') {
    const target = pyStrip(value).replace(/^#+/, '');
    if (/^-\d+$/.test(target)) {
      const mapped = nodeMap[String(Number(target))];
      if (mapped !== undefined) return String(mapped);
    }
  }
  return value;
}

function mapNum(map: Record<string, number> | undefined, val: number | null): number | null {
  if (val === null || val === undefined || !map) return val;
  const m = map[String(val)];
  return m !== undefined ? m : val;
}

function mapReq(map: Record<string, number> | undefined, val: number): number {
  if (!map) return val;
  const m = map[String(val)];
  return m !== undefined ? m : val;
}

function dedupByKey<T, K>(rows: T[], keyOf: (r: T) => K): T[] {
  const byKey = new Map<K, T>();
  for (const r of rows) byKey.set(keyOf(r), r);
  return [...byKey.values()];
}

/**
 * Remap temporary negative IDs to server IDs across all tables in-place (returns new tables object).
 */
export function remapTables(tables: DbTables, idMap: IdMap): DbTables {
  const nmap = idMap.node;
  const tmap = idMap.type;
  const fmap = idMap.field_def;
  const bmap = idMap.bookmark;
  const smap = idMap.saved_search;
  const vmap = idMap.voice_readout;
  const ppmap = idMap.planner_profile;
  const pcmap = idMap.planner_context;
  const brmap = idMap.node_branch;
  const nsmap = idMap.node_snapshot;
  const dsmap = idMap.db_snapshot;

  const hasAny = Boolean(nmap || tmap || fmap || bmap || smap || vmap || ppmap || pcmap || brmap || nsmap || dsmap);
  if (!hasAny) return tables;

  // Lookup field_def kinds before remapping so we know which field_values are node_link / text
  const defKinds = new Map<number, string>();
  for (const d of tables.field_def) {
    defKinds.set(d.id, d.kind);
    const mappedId = mapReq(fmap, d.id);
    defKinds.set(mappedId, d.kind);
  }

  return {
    type: dedupByKey(
      tables.type.map((t) => ({
        ...t,
        id: mapReq(tmap, t.id),
        parent_id: mapNum(tmap, t.parent_id),
        child_type_id: mapNum(tmap, t.child_type_id),
      })),
      (t) => t.id,
    ),
    type_default_tag: dedupByKey(
      tables.type_default_tag.map((r) => ({
        ...r,
        type_id: mapReq(tmap, r.type_id),
      })),
      (r) => `${r.type_id}\0${r.tag}`,
    ),
    node: tables.node.map((n) => ({
      ...n,
      id: mapReq(nmap, n.id),
      parent_id: mapNum(nmap, n.parent_id),
      orig_parent_id: mapNum(nmap, n.orig_parent_id),
      type_id: mapReq(tmap, n.type_id),
      branch_id: mapNum(brmap, n.branch_id),
      notes: nmap ? remapWikilinksText(n.notes, nmap) : n.notes,
    })),
    node_tag: tables.node_tag.map((r) => ({
      ...r,
      node_id: mapReq(nmap, r.node_id),
    })),
    field_def: dedupByKey(
      tables.field_def.map((d) => ({
        ...d,
        id: mapReq(fmap, d.id),
        owner_id: d.owner_kind === 'type' ? mapReq(tmap, d.owner_id) : mapReq(nmap, d.owner_id),
        overrides_def_id: mapNum(fmap, d.overrides_def_id),
        default_value: nmap && d.default_value != null
          ? remapFieldDefault(d.kind, d.default_value, nmap) : d.default_value,
      })),
      (d) => d.id,
    ),
    field_value: tables.field_value.map((v) => {
      const nid = mapReq(nmap, v.node_id);
      const did = mapReq(fmap, v.field_def_id);
      const kind = defKinds.get(did);
      let value_text = v.value_text;
      let value_num = v.value_num;
      if (kind === 'node_link' && nmap) {
        const mappedTarget = nmap[value_text];
        if (mappedTarget !== undefined) {
          value_text = String(mappedTarget);
          value_num = mappedTarget;
        }
      } else if (kind === 'text' && nmap) {
        value_text = remapWikilinksText(value_text, nmap);
      }
      return { ...v, node_id: nid, field_def_id: did, value_text, value_num };
    }),
    bookmark: dedupByKey(
      tables.bookmark.map((b) => ({
        ...b,
        id: mapReq(bmap, b.id),
        node_id: mapReq(nmap, b.node_id),
      })),
      (b) => b.id,
    ),
    saved_search: dedupByKey(
      tables.saved_search.map((s) => ({
        ...s,
        id: mapReq(smap, s.id),
      })),
      (s) => s.id,
    ),
    voice_readout: dedupByKey(
      (tables.voice_readout ?? []).map((v) => ({
        ...v,
        id: mapReq(vmap, v.id),
      })),
      (v) => v.id,
    ),
    planner_profile: dedupByKey(
      (tables.planner_profile ?? []).map((p) => ({
        ...p,
        id: mapReq(ppmap, p.id),
      })),
      (p) => p.id,
    ),
    planner_context: dedupByKey(
      (tables.planner_context ?? []).map((c) => ({
        ...c,
        id: mapReq(pcmap, c.id),
        profile_id: mapReq(ppmap, c.profile_id ?? 1),
      })),
      (c) => c.id,
    ),
    planner_state: dedupByKey(
      (tables.planner_state ?? []).map((r) => {
        const nextKey = remapPlannerStateKey(r.key, ppmap);
        if ((nextKey === 'session' || nextKey.startsWith('session:')) && (nmap || pcmap)) {
          try {
            const parsed = JSON.parse(r.value_json);
            const remapped = remapPlannerSessionDict(parsed, nmap, pcmap);
            return { key: nextKey, value_json: stableJsonStringify(remapped) };
          } catch {
            return { ...r, key: nextKey };
          }
        }
        return nextKey === r.key ? r : { ...r, key: nextKey };
      }),
      (r) => r.key,
    ),
    node_branch: dedupByKey(
      tables.node_branch.map((b) => ({
        ...b,
        id: mapReq(brmap, b.id),
        node_id: mapReq(nmap, b.node_id),
        stash_node_id: mapNum(nmap, b.stash_node_id),
        base_snapshot_id: mapNum(nsmap, b.base_snapshot_id),
      })),
      (b) => b.id,
    ),
    node_snapshot: dedupByKey(
      tables.node_snapshot.map((s) => ({
        ...s,
        id: mapReq(nsmap, s.id),
        node_id: mapReq(nmap, s.node_id),
        payload: (nmap || tmap) ? remapSnapshotPayload(s.payload, nmap, tmap) : s.payload,
      })),
      (s) => s.id,
    ),
    db_snapshot: dedupByKey(
      tables.db_snapshot.map((s) => ({
        ...s,
        id: mapReq(dsmap, s.id),
      })),
      (s) => s.id,
    ),
  };
}

/** Remap temporary IDs inside pending outbox ops. */
export function remapOutbox(ops: SyncOp[], idMap: IdMap, defs: DbTables['field_def']): SyncOp[] {
  const nmap = idMap.node;
  const tmap = idMap.type;
  const fmap = idMap.field_def;
  const bmap = idMap.bookmark;
  const ppmap = idMap.planner_profile;
  const pcmap = idMap.planner_context;
  const brmap = idMap.node_branch;
  const nsmap = idMap.node_snapshot;
  const dsmap = idMap.db_snapshot;

  const mapVal = (map: Record<string, number> | undefined, v: unknown): unknown => {
    if (v === null || v === undefined || !map) return v;
    const m = map[String(v)];
    return m !== undefined ? m : v;
  };
  const mapList = (map: Record<string, number> | undefined, v: unknown): unknown => {
    if (!Array.isArray(v) || !map) return v;
    return v.map((x) => mapVal(map, x));
  };

  return ops.map((op) => {
    const p = { ...op.payload };
    if ('node_id' in p) p.node_id = mapVal(nmap, p.node_id);
    if ('carry_from_id' in p) p.carry_from_id = mapVal(nmap, p.carry_from_id);
    if ('target_id' in p) p.target_id = mapVal(nmap, p.target_id);
    if ('src_node_id' in p) p.src_node_id = mapVal(nmap, p.src_node_id);
    if ('dst_node_id' in p) p.dst_node_id = mapVal(nmap, p.dst_node_id);
    if ('parent_id' in p) {
      const m = op.type.startsWith('type.') ? tmap : nmap;
      p.parent_id = mapVal(m, p.parent_id);
    }
    if ('ids' in p) p.ids = mapList(nmap, p.ids);
    if ('parent_ids' in p) p.parent_ids = mapList(nmap, p.parent_ids);
    if ('before_ids' in p) p.before_ids = mapList(nmap, p.before_ids);
    if ('before_id' in p) p.before_id = mapVal(nmap, p.before_id);
    // The entry this one was placed before, in a list of the same kind.
    if ('next_id' in p) p.next_id = mapVal(idMap[op.type.split('.')[0]], p.next_id);
    // Preserve edit targets across split pushes so the server can detect
    // creates merged by name (types, planner profiles and contexts, saved
    // searches, readouts). References still remap (see remote_sync.py).
    if ('type_id' in p && !op.type.startsWith('type.')) p.type_id = mapVal(tmap, p.type_id);
    if ('child_type_id' in p) p.child_type_id = mapVal(tmap, p.child_type_id);
    if ('def_id' in p) p.def_id = mapVal(fmap, p.def_id);
    if ('def_ids' in p) p.def_ids = mapList(fmap, p.def_ids);
    if ('base_def_id' in p) p.base_def_id = mapVal(fmap, p.base_def_id);
    if ('adhoc_def_id' in p) p.adhoc_def_id = mapVal(fmap, p.adhoc_def_id);
    if ('owner_id' in p) {
      p.owner_id = mapVal(p.owner_kind === 'type' ? tmap : nmap, p.owner_id);
    }
    if ('bookmark_id' in p) p.bookmark_id = mapVal(bmap, p.bookmark_id);
    if ('profile_id' in p && !op.type.startsWith('planner_profile.')) p.profile_id = mapVal(ppmap, p.profile_id);
    if (op.type === 'planner_state.set_session' && p.session && typeof p.session === 'object' && (nmap || pcmap)) {
      p.session = remapPlannerSessionDict(p.session, nmap, pcmap);
    }
    if ('branch_id' in p) p.branch_id = mapVal(brmap, p.branch_id);
    if ('from_snapshot_id' in p) p.from_snapshot_id = mapVal(nsmap, p.from_snapshot_id);
    if ('snapshot_id' in p) {
      p.snapshot_id = mapVal(op.type.startsWith('db_snapshot.') ? dsmap : nsmap, p.snapshot_id);
    }
    if (op.type === 'node.edit_subtree' && (nmap || tmap)) {
      const keys = (o: unknown) =>
        Object.fromEntries(Object.entries((o ?? {}) as Record<string, string>).map(([k, v]) => [String(mapVal(nmap, k)), v]));
      if (nmap) {
        p.renames = keys(p.renames);
        p.notes = Object.fromEntries(
          Object.entries(keys(p.notes)).map(([k, v]) => [k, remapWikilinksText(v, nmap)]),
        );
      }
      p.creates = ((p.creates ?? []) as Record<string, unknown>[]).map((c) => ({
        ...c,
        parent_id: mapVal(nmap, c.parent_id),
        after_id: mapVal(nmap, c.after_id),
        type_id: mapVal(tmap, c.type_id),
        notes: nmap && typeof c.notes === 'string' ? remapWikilinksText(c.notes, nmap) : c.notes,
      }));
    }
    if (typeof p.notes === 'string' && nmap) {
      p.notes = remapWikilinksText(p.notes, nmap);
    }
    if (op.type.startsWith('field_def.') && nmap && typeof p.default_value === 'string') {
      const kind = p.kind ?? defs.find((d) => d.id === (p.base_def_id ?? p.def_id))?.kind;
      p.default_value = remapFieldDefault(kind, p.default_value, nmap);
    }
    // Match remote_sync._remap_outbox_payload. A literal '#-2' in a
    // text field or '[[#-2]]' in a string field must survive unchanged.
    if ((op.type === 'field_value.set' || op.type === 'field_def.add' || op.type === 'field_def.bulk_add') && nmap) {
      const kind = op.type === 'field_value.set'
        ? p.value_kind ?? defs.find((d) => d.id === p.def_id)?.kind
        : (p.kind as string | undefined);
      if (p.value !== undefined && p.value !== null) {
        if (kind === 'node_link') {
          const match = /^(#?)(-\d+)$/.exec(pyStrip(String(p.value)));
          if (match && nmap[match[2]] !== undefined) {
            const id = nmap[match[2]];
            p.value = match[1] ? `#${id}` : id;
          }
        } else if (kind === 'text' && typeof p.value === 'string') {
          p.value = remapWikilinksText(p.value, nmap);
        }
      }
      if (op.type === 'field_def.bulk_add' && p.temp_ids && typeof p.temp_ids === 'object' && !Array.isArray(p.temp_ids)) {
        p.temp_ids = Object.fromEntries(
          Object.entries(p.temp_ids as Record<string, unknown>).map(([k, v]) => [String(mapVal(nmap, k)), v]),
        );
      }
    }
    return { ...op, payload: p };
  });
}

/** Remap temporary IDs inside a URL path/query (e.g. /node/-1, /node/-1/sheet/-10, ?hoist=-1). */
export function remapUrlPath(url: string, idMap: IdMap): string {
  // Only rewrite route segments and recognized query parameters. Search text
  // and fragments can themselves contain strings such as /node/-2.
  const [, path, query, fragment] = /^([^?#]*)([^#]*)(.*)$/s.exec(url)!;
  const route = path.replace(/\/(node|sheet)\/(-\d+)(?=\/|$)/g,
    (match, segment: string, tid: string) => {
      const id = (segment === 'node' ? idMap.node : idMap.field_def)?.[tid];
      return id === undefined ? match : `/${segment}/${id}`;
    });
  const params = query.replace(/([?&])(hoist|reveal|node|id)=(-\d+)(?=&|$)/g,
    (match, sep: string, key: string, tid: string) => {
      if (key === 'id' && !/\/search\/?$/.test(path)) return match;
      const id = (key === 'id' ? idMap.saved_search : idMap.node)?.[tid];
      return id === undefined ? match : `${sep}${key}=${id}`;
    });
  return route + params + fragment;
}


export function pkMatches(
  table: TableName,
  row: Record<string, unknown>,
  pk: Record<string, unknown>,
): boolean {
  for (const col of TABLE_PKS[table]) {
    if (row[col] !== pk[col]) return false;
  }
  return true;
}

/** Apply incremental server changes onto an in-memory DbTables snapshot. */
export function applyServerChanges(
  tables: DbTables,
  changes: { table: TableName; op: 'i' | 'u' | 'd'; pk: Record<string, unknown>; row: Record<string, unknown> | null }[],
): DbTables {
  if (changes.length === 0) return tables;
  const next: DbTables = { ...tables };
  const cloned = new Set<TableName>();

  const ensureClone = (t: TableName): Record<string, unknown>[] => {
    if (!cloned.has(t)) {
      (next as unknown as Record<string, unknown>)[t] = [...(tables[t] as unknown as Record<string, unknown>[])];
      cloned.add(t);
    }
    return next[t] as unknown as Record<string, unknown>[];
  };

  for (const ch of changes) {
    const arr = ensureClone(ch.table);
    const idx = arr.findIndex((r) => pkMatches(ch.table, r, ch.pk));
    if (ch.op === 'd' || ch.row === null) {
      if (idx >= 0) arr.splice(idx, 1);
    } else if (idx >= 0) {
      arr[idx] = ch.row;
    } else {
      arr.push(ch.row);
    }
  }
  return next;
}
