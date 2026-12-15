/**
 * Exact TypeScript mirror of `treenode.io.import_inventory` for browser
 * `node.paste_outline` and `node.import_text` sync payloads, so offline
 * follow-up edits to pasted/imported nodes remap to their server IDs cleanly.
 *
 * Uses a pure-TS synchronous SHA-256 so it works identically in Node, HTTPS,
 * and plain HTTP (where `crypto.subtle` is unavailable).
 */

import type { DbTables } from './types';

const K = new Uint32Array([
  0x428a2f98, 0x71374491, 0xb5c0fbcf, 0xe9b5dba5, 0x3956c25b, 0x59f111f1, 0x923f82a4, 0xab1c5ed5,
  0xd807aa98, 0x12835b01, 0x243185be, 0x550c7dc3, 0x72be5d74, 0x80deb1fe, 0x9bdc06a7, 0xc19bf174,
  0xe49b69c1, 0xefbe4786, 0x0fc19dc6, 0x240ca1cc, 0x2de92c6f, 0x4a7484aa, 0x5cb0a9dc, 0x76f988da,
  0x983e5152, 0xa831c66d, 0xb00327c8, 0xbf597fc7, 0xc6e00bf3, 0xd5a79147, 0x06ca6351, 0x14292967,
  0x27b70a85, 0x2e1b2138, 0x4d2c6dfc, 0x53380d13, 0x650a7354, 0x766a0abb, 0x81c2c92e, 0x92722c85,
  0xa2bfe8a1, 0xa81a664b, 0xc24b8b70, 0xc76c51a3, 0xd192e819, 0xd6990624, 0xf40e3585, 0x106aa070,
  0x19a4c116, 0x1e376c08, 0x2748774c, 0x34b0bcb5, 0x391c0cb3, 0x4ed8aa4a, 0x5b9cca4f, 0x682e6ff3,
  0x748f82ee, 0x78a5636f, 0x84c87814, 0x8cc70208, 0x90befffa, 0xa4506ceb, 0xbef9a3f7, 0xc67178f2,
]);

export function sha256Hex(data: Uint8Array): string {
  const bitLen = data.length * 8;
  const padLen = ((data.length + 9 + 63) & ~63);
  const buf = new Uint8Array(padLen);
  buf.set(data);
  buf[data.length] = 0x80;
  const view = new DataView(buf.buffer);
  view.setUint32(padLen - 8, Math.floor(bitLen / 0x100000000), false);
  view.setUint32(padLen - 4, bitLen >>> 0, false);

  let h0 = 0x6a09e667;
  let h1 = 0xbb67ae85;
  let h2 = 0x3c6ef372;
  let h3 = 0xa54ff53a;
  let h4 = 0x510e527f;
  let h5 = 0x9b05688c;
  let h6 = 0x1f83d9ab;
  let h7 = 0x5be0cd19;
  const w = new Uint32Array(64);

  for (let off = 0; off < padLen; off += 64) {
    for (let i = 0; i < 16; i++) w[i] = view.getUint32(off + i * 4, false);
    for (let i = 16; i < 64; i++) {
      const s0 = ((w[i - 15] >>> 7) | (w[i - 15] << 25)) ^ ((w[i - 15] >>> 18) | (w[i - 15] << 14)) ^ (w[i - 15] >>> 3);
      const s1 = ((w[i - 2] >>> 17) | (w[i - 2] << 15)) ^ ((w[i - 2] >>> 19) | (w[i - 2] << 13)) ^ (w[i - 2] >>> 10);
      w[i] = (w[i - 16] + s0 + w[i - 7] + s1) >>> 0;
    }
    let a = h0, b = h1, c = h2, d = h3, e = h4, f = h5, g = h6, h = h7;
    for (let i = 0; i < 64; i++) {
      const S1 = ((e >>> 6) | (e << 26)) ^ ((e >>> 11) | (e << 21)) ^ ((e >>> 25) | (e << 7));
      const ch = (e & f) ^ (~e & g);
      const temp1 = (h + S1 + ch + K[i] + w[i]) >>> 0;
      const S0 = ((a >>> 2) | (a << 30)) ^ ((a >>> 13) | (a << 19)) ^ ((a >>> 22) | (a << 10));
      const maj = (a & b) ^ (a & c) ^ (b & c);
      const temp2 = (S0 + maj) >>> 0;
      h = g; g = f; f = e; e = (d + temp1) >>> 0;
      d = c; c = b; b = a; a = (temp1 + temp2) >>> 0;
    }
    h0 = (h0 + a) >>> 0; h1 = (h1 + b) >>> 0; h2 = (h2 + c) >>> 0; h3 = (h3 + d) >>> 0;
    h4 = (h4 + e) >>> 0; h5 = (h5 + f) >>> 0; h6 = (h6 + g) >>> 0; h7 = (h7 + h) >>> 0;
  }
  return [h0, h1, h2, h3, h4, h5, h6, h7].map((x) => x.toString(16).padStart(8, '0')).join('');
}

const INVENTORY_TABLES = ['type', 'node', 'field_def'] as const;

export interface InventorySnapshot {
  type: number;
  node: number;
  field_def: number;
}

export function snapshotInventoryLengths(tables: DbTables): InventorySnapshot {
  return {
    type: tables.type.length,
    node: tables.node.length,
    field_def: tables.field_def.length,
  };
}

/**
 * Compute `{ import_ids, import_digest }` matching Python `treenode.io.import_inventory`.
 * `allocOrder` maps each newly allocated id to its allocation sequence number.
 */
export function buildImportInventory(
  tables: DbTables,
  before: InventorySnapshot,
  allocOrder: Map<number, number>,
): { import_ids: Record<string, number[]>; import_digest: string } {
  const inserted: { kind: string; row: Record<string, unknown>; seq: number }[] = [];
  for (const kind of INVENTORY_TABLES) {
    const rows = tables[kind] as unknown as Record<string, unknown>[];
    for (let i = before[kind]; i < rows.length; i++) {
      const row = rows[i];
      const id = row.id as number;
      inserted.push({ kind, row, seq: allocOrder.get(id) ?? Number.MAX_SAFE_INTEGER });
    }
  }
  inserted.sort((a, b) => a.seq - b.seq);

  const ids: Record<string, number[]> = {};
  const ordinal = new Map<string, number>();
  const parts: string[] = [];

  for (const { kind, row } of inserted) {
    const id = row.id as number;
    const entries = (ids[kind] ??= []);
    ordinal.set(`${kind}:${id}`, entries.length);
    entries.push(id);

    const parentId = row.parent_id;
    const parent = parentId != null ? (ordinal.get(`${kind}:${parentId}`) ?? null) : null;
    const ownerKind = row.owner_kind;
    const ownerId = row.owner_id;
    const owner =
      ownerKind != null && ownerId != null
        ? (ordinal.get(`${String(ownerKind)}:${ownerId}`) ?? null)
        : null;
    const shape = [
      kind,
      row.name ?? null,
      row.kind ?? null,
      parent,
      owner,
    ];
    parts.push('[' + shape.map((v) => JSON.stringify(v)).join(', ') + ']');
  }

  const encoder = new TextEncoder();
  return {
    import_ids: ids,
    import_digest: sha256Hex(encoder.encode(parts.join(''))),
  };
}
