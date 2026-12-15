/** Wire checks shared by the live sync engine, history commands and cache setup.
 * Keep in step with core/remote_sync.py. */
import {
  TABLE_NAMES, TABLE_PKS, emptyTables,
  type IdMap, type SyncOp, type SyncPullResponse, type SyncPushResponse, type TableName,
} from './types';

export class SyncProtocolError extends Error {}

async function readJson(response: Response) {
  // Response.json() silently replaces bad UTF-8 inside strings with U+FFFD.
  const bytes = await response.arrayBuffer();
  try {
    const data = JSON.parse(new TextDecoder('utf-8', { fatal: true }).decode(bytes));
    if (data && typeof data === 'object' && !Array.isArray(data)) return data;
  } catch {
    // Report a protocol error separately from a failed network request.
  }
  throw new SyncProtocolError(`Invalid sync response (HTTP ${response.status})`);
}

function validMapping(mapping: unknown): mapping is IdMap {
  return !!mapping && typeof mapping === 'object' && !Array.isArray(mapping) &&
    Object.entries(mapping).every(([kind, entries]) =>
      Object.hasOwn(TABLE_PKS, kind) && TABLE_PKS[kind as TableName][0] === 'id' &&
      entries && typeof entries === 'object' && !Array.isArray(entries) &&
      Object.entries(entries).every(([uid, sid]) =>
        /^-?\d+$/.test(uid) && typeof sid === 'number' && Number.isSafeInteger(sid) && sid > 0));
}

function validKey(table: TableName, row: unknown): boolean {
  if (!row || typeof row !== 'object' || Array.isArray(row)) return false;
  return TABLE_PKS[table].every((col) => {
    const value = (row as Record<string, unknown>)[col];
    return col === 'key' || col === 'tag' || col === 'source'
      ? typeof value === 'string' : Number.isSafeInteger(value);
  });
}

export async function readPush(response: Response, batch: SyncOp[]): Promise<SyncPushResponse> {
  const data: SyncPushResponse = await readJson(response);
  if (!response.ok || data.ok !== true) {
    throw new SyncProtocolError(data.error || `Sync push failed (${response.status})`);
  }
  const pending = new Set(batch.map((op) => op.op_id));
  if (!Array.isArray(data.results) || data.results.length !== batch.length ||
      data.results.some((r) => !r?.op_id || !pending.delete(r.op_id) ||
        !['applied', 'lww_skipped', 'error'].includes(r.status))) {
    throw new SyncProtocolError('Invalid sync push acknowledgements');
  }
  if (!validMapping(data.id_map)) throw new SyncProtocolError('Invalid sync ID mapping');
  for (const { created } of data.results) {
    if (created === undefined) continue; // older servers omit per-op mappings
    if (!validMapping(created) || Object.entries(created).some(([kind, entries]) =>
      Object.entries(entries).some(([uid, sid]) => uid.startsWith('-') && data.id_map[kind]?.[uid] !== sid))) {
      throw new SyncProtocolError('Inconsistent sync ID mapping');
    }
  }
  return data;
}

const introduced: Partial<Record<TableName, number>> = {
  voice_readout: 11, planner_context: 16, planner_state: 16, planner_profile: 17,
};

/** Without a cursor only a full response is valid. */
export async function readPull(
  response: Response, cursor?: { fileUuid: string; seq: number },
): Promise<SyncPullResponse> {
  const data: SyncPullResponse = await readJson(response);
  if (!Number.isSafeInteger(data.seq) || data.seq < 0 || typeof data.file_uuid !== 'string' ||
      !data.file_uuid || typeof data.readonly !== 'boolean' || !data.lww ||
      typeof data.lww !== 'object' || Array.isArray(data.lww) ||
      Object.values(data.lww).some((pair) => !Array.isArray(pair) || pair.length !== 2 ||
        typeof pair[0] !== 'string' || typeof pair[1] !== 'string')) {
    throw new SyncProtocolError('Invalid sync response metadata');
  }
  if (data.full === true) {
    if (!data.tables || !Number.isInteger(data.schema_version) || TABLE_NAMES.some((t) =>
      (data.schema_version >= (introduced[t] ?? 0) || Object.hasOwn(data.tables, t)) &&
      !Array.isArray(data.tables[t]))) {
      throw new SyncProtocolError('Incomplete sync snapshot');
    }
    for (const table of TABLE_NAMES) {
      const seen = new Set<string>();
      for (const row of data.tables[table] ?? []) {
        if (!validKey(table, row)) throw new SyncProtocolError('Invalid sync snapshot key');
        const key = JSON.stringify(TABLE_PKS[table].map((col) => (row as unknown as Record<string, unknown>)[col]));
        if (seen.has(key)) throw new SyncProtocolError('Duplicate sync snapshot key');
        seen.add(key);
      }
    }
    data.tables = { ...emptyTables(), ...data.tables };
    return data;
  }
  if (data.full !== false || !cursor || data.file_uuid !== cursor.fileUuid ||
      !Array.isArray(data.changes) || cursor.seq + data.changes.length !== data.seq) {
    throw new SyncProtocolError('Invalid sync delta range or database');
  }
  for (const [i, change] of data.changes.entries()) {
    if (change?.seq !== cursor.seq + i + 1) throw new SyncProtocolError('Out-of-order sync delta');
    const { table, pk, op, row } = change;
    if (typeof table !== 'string' || !Object.hasOwn(TABLE_PKS, table) || !validKey(table, pk)) {
      throw new SyncProtocolError('Invalid sync table or key');
    }
    if (op === 'd' && row === null) continue;
    if ((op !== 'i' && op !== 'u') || !row || TABLE_PKS[table].some((k) => row[k] !== pk[k])) {
      throw new SyncProtocolError('Invalid sync operation or mismatched row key');
    }
  }
  return data;
}
