/** Wire checks shared by the live sync engine, history commands and cache setup.
 * Keep in step with core/remote_sync.py. */
import {
  TABLE_NAMES, TABLE_PKS, emptyTables,
  type SyncOp, type SyncPullResponse, type SyncPushResponse, type TableName,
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
  if (!data.id_map || typeof data.id_map !== 'object' || Array.isArray(data.id_map) ||
      Object.entries(data.id_map).some(([kind, entries]) =>
        !Object.hasOwn(TABLE_PKS, kind) || !entries || typeof entries !== 'object' || Array.isArray(entries) ||
        Object.entries(entries).some(([uid, sid]) => !/^-?\d+$/.test(uid) || !Number.isSafeInteger(sid) || sid <= 0))) {
    throw new SyncProtocolError('Invalid sync ID mapping');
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
      typeof data.lww !== 'object' || Array.isArray(data.lww)) {
    throw new SyncProtocolError('Invalid sync response metadata');
  }
  if (data.full === true) {
    if (!data.tables || !Number.isInteger(data.schema_version) || TABLE_NAMES.some((t) =>
      (data.schema_version >= (introduced[t] ?? 0) || Object.hasOwn(data.tables, t)) &&
      !Array.isArray(data.tables[t]))) {
      throw new SyncProtocolError('Incomplete sync snapshot');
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
    if (!Object.hasOwn(TABLE_PKS, table) || TABLE_PKS[table].some((k) => pk?.[k] == null)) {
      throw new SyncProtocolError('Invalid sync table or key');
    }
    if (op === 'd' && row === null) continue;
    if ((op !== 'i' && op !== 'u') || !row || TABLE_PKS[table].some((k) => row[k] !== pk[k])) {
      throw new SyncProtocolError('Invalid sync operation or mismatched row key');
    }
  }
  return data;
}
