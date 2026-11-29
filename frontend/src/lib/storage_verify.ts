/**
 * Storage verification (debugging API): does what is stored in IndexedDB for
 * a database equal what the engine has in memory? Used after saves in the
 * randomized headless tests (scripts/scenarios/fuzz.ts) and from the console.
 */

import { loadDbBundle } from './idb';
import type { SyncEngine } from './sync';
import { TABLE_NAMES, TABLE_PKS, type DbTables } from './types';

/** 1.0 == 1 (SQLite REAL vs JS number) when comparing rows. */
function norm(v: unknown): unknown {
  return typeof v === 'number' && Number.isInteger(v) ? Math.trunc(v) : v;
}

function rowKey(table: string, row: Record<string, unknown>): string {
  return JSON.stringify(TABLE_PKS[table as keyof typeof TABLE_PKS].map((c) => row[c]));
}

function rowJson(row: Record<string, unknown>): string {
  return JSON.stringify(Object.keys(row).sort().map((k) => [k, norm(row[k])]));
}

/**
 * Differences between two sets of tables, as readable lines (empty: equal).
 * `ignore` lists columns to skip, e.g. to compare client and server rows.
 */
export function diffTables(a: DbTables, b: DbTables, labels = ['a', 'b'], max = 20): string[] {
  const out: string[] = [];
  for (const table of TABLE_NAMES) {
    const am = new Map((a[table] as unknown as Record<string, unknown>[]).map((r) => [rowKey(table, r), r]));
    const bm = new Map((b[table] as unknown as Record<string, unknown>[]).map((r) => [rowKey(table, r), r]));
    for (const [k, r] of am) {
      const o = bm.get(k);
      if (!o) out.push(`${table} ${k}: only in ${labels[0]}: ${JSON.stringify(r)}`);
      else if (rowJson(r) !== rowJson(o)) {
        const cols = Object.keys({ ...r, ...o }).filter((c) => norm(r[c]) !== norm(o[c]));
        out.push(`${table} ${k}: ${cols.map((c) => `${c} ${JSON.stringify(r[c])} vs ${JSON.stringify(o[c])}`).join(', ')}`);
      }
    }
    for (const [k, r] of bm) if (!am.has(k)) out.push(`${table} ${k}: only in ${labels[1]}: ${JSON.stringify(r)}`);
    if (out.length >= max) break;
  }
  return out.slice(0, max);
}

/**
 * Compare what is stored for the engine's database with memory. Saves pending
 * (write-behind) changes first unless `flush` is false. Returns the
 * differences (empty: storage matches memory).
 */
export async function verifyStorage(engine: SyncEngine, opts: { flush?: boolean } = {}): Promise<string[]> {
  if (engine.mode === 'online') return [];
  // Memory must be quiet while comparing: wait for a running sync (e.g. the
  // background sync started when a cached database is opened).
  await engine.whenIdle();
  if (opts.flush !== false) await engine.flush();
  const stored = await loadDbBundle(engine.dbKey);
  if (!stored) return ['nothing stored for this database'];
  const out = diffTables(engine.tables, stored.tables, ['memory', 'storage']);
  const ops = (o: { op_id: string }[]) => JSON.stringify(o.map((x) => x.op_id));
  if (ops(engine.outbox) !== ops(stored.outbox)) {
    out.push(`outbox: memory ${ops(engine.outbox)} vs storage ${ops(stored.outbox)}`);
  } else if (JSON.stringify(engine.outbox) !== JSON.stringify(stored.outbox)) {
    out.push('outbox: same ops, different payloads');
  }
  if (JSON.stringify(engine.lww) !== JSON.stringify(stored.lww)) {
    const keys = new Set([...Object.keys(engine.lww), ...Object.keys(stored.lww)]);
    const bad = [...keys].filter((k) => JSON.stringify(engine.lww[k]) !== JSON.stringify(stored.lww[k]));
    if (bad.length) out.push(`lww differs for ${bad.slice(0, 5).join(', ')}${bad.length > 5 ? ' …' : ''}`);
  }
  const idm = (m: Record<string, Record<string, number>>) =>
    JSON.stringify(Object.keys(m).sort().map((k) => [k, Object.entries(m[k] ?? {}).sort()]));
  if (idm(engine.idMap) !== idm(stored.idMap)) out.push('id map differs');
  for (const f of ['seq', 'nextTempId', 'title', 'fileUuid', 'readonly', 'defaultCurrency'] as const) {
    if (engine.meta[f] !== stored.meta[f]) out.push(`meta.${f}: memory ${engine.meta[f]} vs storage ${stored.meta[f]}`);
  }
  return out;
}
