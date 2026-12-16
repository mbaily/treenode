/**
 * Hashtag-based Context / Batch Planner engine.
 * Exact port of `src/treenode/core/planner.py`.
 */

import { NodeIndex } from '../index';
import type { DbTables } from '../types';
import { checkboxStates } from './ops';
import { PY_WS, pyCasefold, pyCmp, pySplit, pyStrip } from './pystr';
import { QueryError, runQuery } from './query';
import { normalizeTag, parseTags, stripInlineTags } from './tags';
import { defaultTags } from './typesys';

const ARROW_RE = new RegExp(`(?<=^|[${PY_WS}])(?:->|→)(?=[${PY_WS}]|$)`, 'u');
const COMBINING_RE = /[\u0300-\u036f]+/g;
const NON_ALNUM_RE = /[^\p{L}\p{N}]+/gu;
const CTX_KEY_RE = /^ctx:(-?\d+)(~visit\d+)?$/;
const ITEM_KEY_RE = /^node:(-?\d+)(~leg\d+)?$/;
const STATE_KEY_RE = /^(config|session):(-?\d+)$/;

// ---- Synchronous SHA-256 (exact match with Python hashlib.sha256) ----------

const SHA256_K = new Uint32Array([
  0x428a2f98, 0x71374491, 0xb5c0fbcf, 0xe9b5dba5, 0x3956c25b, 0x59f111f1, 0x923f82a4, 0xab1c5ed5,
  0xd807aa98, 0x12835b01, 0x243185be, 0x550c7dc3, 0x72be5d74, 0x80deb1fe, 0x9bdc06a7, 0xc19bf174,
  0xe49b69c1, 0xefbe4786, 0x0fc19dc6, 0x240ca1cc, 0x2de92c6f, 0x4a7484aa, 0x5cb0a9dc, 0x76f988da,
  0x983e5152, 0xa831c66d, 0xb00327c8, 0xbf597fc7, 0xc6e00bf3, 0xd5a79147, 0x06ca6351, 0x14292967,
  0x27b70a85, 0x2e1b2138, 0x4d2c6dfc, 0x53380d13, 0x650a7354, 0x766a0abb, 0x81c2c92e, 0x92722c85,
  0xa2bfe8a1, 0xa81a664b, 0xc24b8b70, 0xc76c51a3, 0xd192e819, 0xd6990624, 0xf40e3585, 0x106aa070,
  0x19a4c116, 0x1e376c08, 0x2748774c, 0x34b0bcb5, 0x391c0cb3, 0x4ed8aa4a, 0x5b9cca4f, 0x682e6ff3,
  0x748f82ee, 0x78a5636f, 0x84c87814, 0x8cc70208, 0x90befffa, 0xa4506ceb, 0xbef9a3f7, 0xc67178f2,
]);

function sha256Hex(str: string): string {
  const bytes = new TextEncoder().encode(str);
  const bitLen = bytes.length * 8;
  const paddedLen = Math.ceil((bytes.length + 9) / 64) * 64;
  const buf = new Uint8Array(paddedLen);
  buf.set(bytes);
  buf[bytes.length] = 0x80;
  const dv = new DataView(buf.buffer);
  dv.setUint32(paddedLen - 8, Math.floor(bitLen / 0x100000000), false);
  dv.setUint32(paddedLen - 4, bitLen >>> 0, false);

  let h0 = 0x6a09e667;
  let h1 = 0xbb67ae85;
  let h2 = 0x3c6ef372;
  let h3 = 0xa54ff53a;
  let h4 = 0x510e527f;
  let h5 = 0x9b05688c;
  let h6 = 0x1f83d9ab;
  let h7 = 0x5be0cd19;
  const w = new Uint32Array(64);

  for (let off = 0; off < paddedLen; off += 64) {
    for (let i = 0; i < 16; i++) w[i] = dv.getUint32(off + i * 4, false);
    for (let i = 16; i < 64; i++) {
      const s0 = ((w[i - 15] >>> 7) | (w[i - 15] << 25)) ^ ((w[i - 15] >>> 18) | (w[i - 15] << 14)) ^ (w[i - 15] >>> 3);
      const s1 = ((w[i - 2] >>> 17) | (w[i - 2] << 15)) ^ ((w[i - 2] >>> 19) | (w[i - 2] << 13)) ^ (w[i - 2] >>> 10);
      w[i] = (w[i - 16] + s0 + w[i - 7] + s1) >>> 0;
    }
    let a = h0, b = h1, c = h2, d = h3, e = h4, f = h5, g = h6, h = h7;
    for (let i = 0; i < 64; i++) {
      const S1 = ((e >>> 6) | (e << 26)) ^ ((e >>> 11) | (e << 21)) ^ ((e >>> 25) | (e << 7));
      const ch = (e & f) ^ (~e & g);
      const t1 = (h + S1 + ch + SHA256_K[i] + w[i]) >>> 0;
      const S0 = ((a >>> 2) | (a << 30)) ^ ((a >>> 13) | (a << 19)) ^ ((a >>> 22) | (a << 10));
      const maj = (a & b) ^ (a & c) ^ (b & c);
      const t2 = (S0 + maj) >>> 0;
      h = g; g = f; f = e; e = (d + t1) >>> 0;
      d = c; c = b; b = a; a = (t1 + t2) >>> 0;
    }
    h0 = (h0 + a) >>> 0;
    h1 = (h1 + b) >>> 0;
    h2 = (h2 + c) >>> 0;
    h3 = (h3 + d) >>> 0;
    h4 = (h4 + e) >>> 0;
    h5 = (h5 + f) >>> 0;
    h6 = (h6 + g) >>> 0;
    h7 = (h7 + h) >>> 0;
  }
  return [h0, h1, h2, h3, h4, h5, h6, h7].map((v) => v.toString(16).padStart(8, '0')).join('');
}

// ---- Data structures -------------------------------------------------------

export interface PlannerProfile {
  id: number;
  name: string;
  position: number;
}

export interface PlannerContext {
  id: number;
  profile_id: number;
  name: string;
  tags: string[];
  cost: number;
  position: number;
  pinned: boolean;
}

export type PlannerMatchMode = 'any' | 'all';
export type PlannerDisplayMode = 'all' | 'optimised';

export interface PlannerConfig {
  scope_query: string;
  tag_prefix: string;
  match_mode: PlannerMatchMode;
  display_mode: PlannerDisplayMode;
  inherit_tags: boolean;
  group_inherited: boolean;
  aliases: Record<string, string>;
  implies: Record<string, string[]>;
  flexible_tags: string[];
  muted_tags: string[];
}

export interface VisitRecord {
  item_ids: string[];
  exhausted_ids: string[];
}

export interface PlannerSession {
  order: string[];
  visits: Record<string, VisitRecord>;
  assignments: Record<string, string>;
  pinned_places: string[];
  legs_done: Record<string, number>;
  paused_nodes: number[];
  dismissed: Record<string, string>;
}

export interface LegInfo {
  source_id: number;
  index: number;
  count: number;
  active: boolean;
}

export interface PlannerItem {
  item_key: string;
  node_id: number;
  name: string;
  display_name: string;
  parent_id: number | null;
  inherited_from: number | null;
  tags: string[];
  all_tags: string[];
  flexible_tag: string | null;
  done: boolean;
  fingerprint: string;
  leg: LegInfo | null;
}

export interface PlannedStop {
  key: string;
  name: string;
  context_id: number | null;
  cost: number;
  items: PlannerItem[];
  return_visit: boolean;
  pinned: boolean;
  repeat_of: string | null;
  visit_number: number | null;
}

export interface CandidateStop {
  key: string;
  name: string;
  context_id: number;
  cost: number;
  position: number;
  pinned: boolean;
  items: PlannerItem[];
}

export interface PlannerGroup {
  group_key: string;
  parent_id: number | null;
  parent_name: string | null;
  items: PlannerItem[];
  preview: string;
}

export interface PlannerResult {
  stops: PlannedStop[];
  needs_assignment: PlannerItem[];
  unmatched: PlannerItem[];
  alternatives: CandidateStop[];
  paused: PlannerItem[];
  dismissed: PlannerItem[];
  completed: PlannerItem[];
  recognised_tags: string[];
  total_active: number;
  covered_count: number;
  scope_error: string | null;
}

// ---- Normalization helpers -------------------------------------------------

export function defaultPlannerConfig(): PlannerConfig {
  return {
    scope_query: '',
    tag_prefix: '',
    match_mode: 'any',
    display_mode: 'all',
    inherit_tags: true,
    group_inherited: true,
    aliases: {},
    implies: {},
    flexible_tags: [],
    muted_tags: [],
  };
}

export function plannerStateKey(kind: 'config' | 'session', profileId = 1): string {
  return `${kind}:${Math.trunc(profileId)}`;
}

export function remapPlannerStateKey(key: string, profileMap?: Record<string, number>): string {
  if (!profileMap) return key;
  const m = STATE_KEY_RE.exec(key);
  if (!m) return key;
  const mapped = profileMap[m[2]];
  return mapped !== undefined ? `${m[1]}:${mapped}` : key;
}

export function defaultPlannerSession(): PlannerSession {
  return {
    order: [],
    visits: {},
    assignments: {},
    pinned_places: [],
    legs_done: {},
    paused_nodes: [],
    dismissed: {},
  };
}

export function stableJsonStringify(obj: unknown): string {
  if (obj === null || typeof obj !== 'object') return JSON.stringify(obj);
  if (Array.isArray(obj)) return '[' + obj.map(stableJsonStringify).join(',') + ']';
  const rec = obj as Record<string, unknown>;
  const keys = Object.keys(rec).sort(pyCmp);
  return '{' + keys.map((k) => `${JSON.stringify(k)}:${stableJsonStringify(rec[k])}`).join(',') + '}';
}

export function normalizePlaceName(name: string): string {
  const nfkd = name.normalize('NFKD');
  const noMarks = pyCasefold(nfkd.replace(COMBINING_RE, ''));
  const noApos = noMarks.replace(/'|\u2019/g, '');
  const collapsed = pySplit(noApos.replace(NON_ALNUM_RE, ' ')).join(' ');
  if (collapsed) return collapsed;
  return pyCasefold(pySplit(name).join(' '));
}

export function placeKey(name: string): string {
  return 'place:' + normalizePlaceName(name);
}

export function cleanTagPrefix(prefix: string): string {
  let p = pyStrip(prefix);
  if (p.startsWith('#')) p = p.slice(1);
  return p.toLowerCase();
}

function safeNormTag(raw: string): string | null {
  try {
    return normalizeTag(raw);
  } catch {
    return null;
  }
}

export function normalizeContextTags(rawTags: unknown): string[] {
  let parts: string[] = [];
  if (typeof rawTags === 'string') {
    parts = pyStrip(rawTags).split(new RegExp(`[${PY_WS},]+`, 'u'));
  } else if (Array.isArray(rawTags)) {
    parts = rawTags.map((x) => String(x));
  } else {
    return [];
  }
  const seen = new Set<string>();
  const out: string[] = [];
  for (const p of parts) {
    const trimmed = pyStrip(p);
    if (!trimmed) continue;
    const t = safeNormTag(trimmed);
    if (t !== null && !seen.has(t)) {
      seen.add(t);
      out.push(t);
    }
  }
  return out;
}

export function sanitizeCost(raw: unknown): number {
  if (typeof raw === 'boolean') return 1.0;
  const v = typeof raw === 'number' ? raw : Number(raw);
  if (!Number.isFinite(v) || v <= 0) return 1.0;
  return v;
}

export function normalizeConfig(raw: unknown): PlannerConfig {
  if (!raw || typeof raw !== 'object' || Array.isArray(raw)) return defaultPlannerConfig();
  const obj = raw as Record<string, unknown>;
  const scope_query = pyStrip(String(obj.scope_query ?? ''));
  const tag_prefix = cleanTagPrefix(String(obj.tag_prefix ?? ''));
  const display_mode = obj.display_mode === 'optimised' ? 'optimised' : 'all';
  const match_mode: PlannerMatchMode = pyStrip(String(obj.match_mode ?? '')).toLowerCase() === 'all' ? 'all' : 'any';
  const inherit_tags = obj.inherit_tags === undefined ? true : Boolean(obj.inherit_tags);
  const group_inherited = obj.group_inherited === undefined ? true : Boolean(obj.group_inherited);

  const aliases: Record<string, string> = {};
  if (obj.aliases && typeof obj.aliases === 'object' && !Array.isArray(obj.aliases)) {
    for (const [k, v] of Object.entries(obj.aliases as Record<string, unknown>)) {
      const nk = safeNormTag(String(k));
      const nv = safeNormTag(String(v));
      if (nk && nv && nk !== nv) aliases[nk] = nv;
    }
  }

  const implies: Record<string, string[]> = {};
  if (obj.implies && typeof obj.implies === 'object' && !Array.isArray(obj.implies)) {
    for (const [k, v] of Object.entries(obj.implies as Record<string, unknown>)) {
      const nk = safeNormTag(String(k));
      if (!nk) continue;
      const targets = normalizeContextTags(v).filter((t) => t !== nk);
      if (targets.length > 0) implies[nk] = targets;
    }
  }

  const flexible_tags = normalizeContextTags(obj.flexible_tags ?? []);
  const muted_tags = normalizeContextTags(obj.muted_tags ?? []);
  return { scope_query, tag_prefix, match_mode, display_mode, inherit_tags, group_inherited, aliases, implies, flexible_tags, muted_tags };
}

export function configToDict(cfg: PlannerConfig): PlannerConfig {
  const aliases: Record<string, string> = {};
  for (const k of Object.keys(cfg.aliases).sort(pyCmp)) aliases[k] = cfg.aliases[k];
  const implies: Record<string, string[]> = {};
  for (const k of Object.keys(cfg.implies).sort(pyCmp)) implies[k] = [...cfg.implies[k]];
  return {
    scope_query: cfg.scope_query,
    tag_prefix: cfg.tag_prefix,
    match_mode: cfg.match_mode === 'all' ? 'all' : 'any',
    display_mode: cfg.display_mode === 'optimised' ? 'optimised' : 'all',
    inherit_tags: cfg.inherit_tags,
    group_inherited: cfg.group_inherited,
    aliases,
    implies,
    flexible_tags: [...cfg.flexible_tags],
    muted_tags: [...cfg.muted_tags],
  };
}

function dedupStr(arr: unknown): string[] {
  if (!Array.isArray(arr)) return [];
  const seen = new Set<string>();
  const out: string[] = [];
  for (const x of arr) {
    const s = String(x);
    if (s && !seen.has(s)) {
      seen.add(s);
      out.push(s);
    }
  }
  return out;
}

export function normalizeSession(raw: unknown): PlannerSession {
  if (!raw || typeof raw !== 'object' || Array.isArray(raw)) return defaultPlannerSession();
  const obj = raw as Record<string, unknown>;

  const order: string[] = [];
  const orderSeen = new Set<string>();
  if (Array.isArray(obj.order)) {
    for (const k of obj.order) {
      const s = pyStrip(String(k));
      if (s && !orderSeen.has(s)) {
        orderSeen.add(s);
        order.push(s);
      }
    }
  }

  const visits: Record<string, VisitRecord> = {};
  if (obj.visits && typeof obj.visits === 'object' && !Array.isArray(obj.visits)) {
    for (const [k, v] of Object.entries(obj.visits as Record<string, unknown>)) {
      const sk = pyStrip(String(k));
      if (!sk || !v || typeof v !== 'object' || Array.isArray(v)) continue;
      const vo = v as Record<string, unknown>;
      const item_ids = dedupStr(vo.item_ids);
      const exhausted_ids = dedupStr(vo.exhausted_ids);
      if (item_ids.length > 0 || exhausted_ids.length > 0) {
        visits[sk] = { item_ids, exhausted_ids };
      }
    }
  }

  const assignments: Record<string, string> = {};
  if (obj.assignments && typeof obj.assignments === 'object' && !Array.isArray(obj.assignments)) {
    for (const [k, v] of Object.entries(obj.assignments as Record<string, unknown>)) {
      const sk = pyStrip(String(k));
      const sv = pySplit(String(v)).join(' ');
      if (sk && sv) assignments[sk] = sv;
    }
  }

  const pinnedPlacesMap = new Map<string, string>();
  if (Array.isArray(obj.pinned_places)) {
    for (const p of obj.pinned_places) {
      const sp = pySplit(String(p)).join(' ');
      if (sp) {
        const pk = placeKey(sp);
        if (!pinnedPlacesMap.has(pk)) pinnedPlacesMap.set(pk, sp);
      }
    }
  }

  const legs_done: Record<string, number> = {};
  if (obj.legs_done && typeof obj.legs_done === 'object' && !Array.isArray(obj.legs_done)) {
    for (const [k, v] of Object.entries(obj.legs_done as Record<string, unknown>)) {
      const nid = Number.parseInt(k, 10);
      const cnt = typeof v === 'number' ? Math.trunc(v) : Number.parseInt(String(v), 10);
      if (Number.isFinite(nid) && String(nid) === k.trim() && Number.isFinite(cnt) && cnt > 0) {
        legs_done[String(nid)] = cnt;
      }
    }
  }

  const paused_nodes: number[] = [];
  const pausedSeen = new Set<number>();
  if (Array.isArray(obj.paused_nodes)) {
    for (const x of obj.paused_nodes) {
      const nid = typeof x === 'number' ? Math.trunc(x) : Number.parseInt(String(x), 10);
      if (Number.isFinite(nid) && !pausedSeen.has(nid)) {
        pausedSeen.add(nid);
        paused_nodes.push(nid);
      }
    }
  }

  const dismissed: Record<string, string> = {};
  if (obj.dismissed && typeof obj.dismissed === 'object' && !Array.isArray(obj.dismissed)) {
    for (const [k, v] of Object.entries(obj.dismissed as Record<string, unknown>)) {
      const nid = Number.parseInt(k, 10);
      const fp = pyStrip(String(v));
      if (Number.isFinite(nid) && String(nid) === k.trim() && fp) {
        dismissed[String(nid)] = fp;
      }
    }
  }

  return {
    order,
    visits,
    assignments,
    pinned_places: [...pinnedPlacesMap.values()],
    legs_done,
    paused_nodes,
    dismissed,
  };
}

export function sessionToDict(sess: PlannerSession): PlannerSession {
  const visits: Record<string, VisitRecord> = {};
  for (const k of Object.keys(sess.visits).sort(pyCmp)) {
    visits[k] = {
      item_ids: [...sess.visits[k].item_ids],
      exhausted_ids: [...sess.visits[k].exhausted_ids],
    };
  }
  const assignments: Record<string, string> = {};
  for (const k of Object.keys(sess.assignments).sort(pyCmp)) assignments[k] = sess.assignments[k];
  const legs_done: Record<string, number> = {};
  for (const k of Object.keys(sess.legs_done).sort((a, b) => Number(a) - Number(b))) {
    legs_done[k] = sess.legs_done[k];
  }
  const dismissed: Record<string, string> = {};
  for (const k of Object.keys(sess.dismissed).sort((a, b) => Number(a) - Number(b))) {
    dismissed[k] = sess.dismissed[k];
  }
  return {
    order: [...sess.order],
    visits,
    assignments,
    pinned_places: [...sess.pinned_places],
    legs_done,
    paused_nodes: [...sess.paused_nodes],
    dismissed,
  };
}

function remapCtxKey(key: string, ctxMap?: Record<string, number>): string {
  if (!ctxMap) return key;
  const m = CTX_KEY_RE.exec(key);
  if (!m) return key;
  const mapped = ctxMap[m[1]];
  return mapped !== undefined ? `ctx:${mapped}${m[2] ?? ''}` : key;
}

function remapItemKey(key: string, nodeMap?: Record<string, number>): string {
  if (!nodeMap) return key;
  const m = ITEM_KEY_RE.exec(key);
  if (!m) return key;
  const mapped = nodeMap[m[1]];
  return mapped !== undefined ? `node:${mapped}${m[2] ?? ''}` : key;
}

export function remapPlannerSessionDict(
  raw: unknown,
  nodeMap?: Record<string, number>,
  ctxMap?: Record<string, number>,
): PlannerSession {
  const sess = normalizeSession(raw);
  const hasN = Boolean(nodeMap && Object.keys(nodeMap).length > 0);
  const hasC = Boolean(ctxMap && Object.keys(ctxMap).length > 0);
  if (!hasN && !hasC) return sessionToDict(sess);

  const order = dedupStr(sess.order.map((k) => remapCtxKey(k, ctxMap)));
  const visits: Record<string, VisitRecord> = {};
  for (const [k, v] of Object.entries(sess.visits)) {
    const nk = remapCtxKey(k, ctxMap);
    const iids = dedupStr(v.item_ids.map((x) => remapItemKey(x, nodeMap)));
    const eids = dedupStr(v.exhausted_ids.map((x) => remapItemKey(x, nodeMap)));
    if (visits[nk]) {
      visits[nk] = {
        item_ids: dedupStr([...visits[nk].item_ids, ...iids]),
        exhausted_ids: dedupStr([...visits[nk].exhausted_ids, ...eids]),
      };
    } else {
      visits[nk] = { item_ids: iids, exhausted_ids: eids };
    }
  }
  const assignments: Record<string, string> = {};
  for (const [k, v] of Object.entries(sess.assignments)) {
    assignments[remapItemKey(k, nodeMap)] = v;
  }
  const legs_done: Record<string, number> = {};
  for (const [k, v] of Object.entries(sess.legs_done)) {
    const mapped = nodeMap?.[k];
    legs_done[mapped !== undefined ? String(mapped) : k] = v;
  }
  const pausedSeen = new Set<number>();
  const paused_nodes: number[] = [];
  for (const nid of sess.paused_nodes) {
    const mapped = nodeMap?.[String(nid)] ?? nid;
    if (!pausedSeen.has(mapped)) {
      pausedSeen.add(mapped);
      paused_nodes.push(mapped);
    }
  }
  const dismissed: Record<string, string> = {};
  for (const [k, v] of Object.entries(sess.dismissed)) {
    const mapped = nodeMap?.[k];
    dismissed[mapped !== undefined ? String(mapped) : k] = v;
  }
  return sessionToDict({
    order,
    visits,
    assignments,
    pinned_places: sess.pinned_places,
    legs_done,
    paused_nodes,
    dismissed,
  });
}

// ---- Tag resolution & implication closure ----------------------------------

export function resolveTag(tag: string, config: PlannerConfig): string {
  let cur = tag.toLowerCase();
  const seen = new Set<string>();
  while (Object.prototype.hasOwnProperty.call(config.aliases, cur) && !seen.has(cur)) {
    seen.add(cur);
    cur = config.aliases[cur];
  }
  return cur;
}

function passesPrefix(tag: string, prefix: string): boolean {
  if (!prefix) return true;
  return tag.startsWith(prefix) && tag.length > prefix.length;
}

export function expandContextTags(tags: readonly string[], config: PlannerConfig): Set<string> {
  const out = new Set<string>();
  const queue: string[] = [];
  for (const raw of tags) {
    const r = resolveTag(raw, config);
    if (!out.has(r)) {
      out.add(r);
      queue.push(r);
    }
  }
  while (queue.length > 0) {
    const cur = queue.pop()!;
    const parents = Object.prototype.hasOwnProperty.call(config.implies, cur) ? config.implies[cur] : [];
    for (const parent of parents) {
      const rp = resolveTag(parent, config);
      if (!out.has(rp)) {
        out.add(rp);
        queue.push(rp);
      }
    }
  }
  if (config.tag_prefix) {
    const filtered = new Set<string>();
    for (const t of out) {
      if (passesPrefix(t, config.tag_prefix)) filtered.add(t);
    }
    return filtered;
  }
  return out;
}

// ---- Fingerprints & water-filling previews ---------------------------------

export function itemFingerprint(opts: {
  name: string;
  notes: string;
  parent_name: string;
  manual_tags: string[];
  type_id: number;
  done: boolean;
}): string {
  const sortedTags = [...new Set(opts.manual_tags)].sort(pyCmp);
  // Key order matches Python json.dumps(..., sort_keys=True, separators=(",", ":"), ensure_ascii=False)
  const payload = {
    done: Boolean(opts.done),
    name: opts.name,
    notes: opts.notes,
    parent_name: opts.parent_name,
    tags: sortedTags,
    type_id: Math.trunc(opts.type_id),
  };
  return sha256Hex(JSON.stringify(payload));
}

export function shareCap(widths: readonly number[], budget: number): number {
  if (widths.length === 0) return Infinity;
  const s = [...widths].sort((a, b) => a - b);
  let rem = budget;
  const n = s.length;
  for (let i = 0; i < n; i++) {
    const share = rem / (n - i);
    if (s[i] > share) return share;
    rem -= s[i];
  }
  return Infinity;
}

export function truncateToChars(text: string, cap: number): string {
  const chars = [...text];
  if (chars.length <= cap) return text;
  if (cap <= 1) return cap === 1 ? chars[0] : '';
  const words = text.split(' ');
  let best = '';
  for (let k = 1; k < words.length; k++) {
    const cand = words.slice(0, k).join(' ').replace(/[ ,;:.\-–—(]+$/u, '');
    if (cand && [...cand].length + 1 <= cap) {
      best = cand;
    } else {
      break;
    }
  }
  if (best) return best + '…';
  return chars.slice(0, Math.max(1, cap - 1)).join('').replace(/\s+$/u, '') + '…';
}

export function fitPreviewTexts(texts: readonly string[], budget = 60, minWidth = 8): string[] {
  if (texts.length === 0) return [];
  const widths = texts.map((t) => [...t].length);
  const sum = widths.reduce((a, b) => a + b, 0);
  if (sum <= budget) return [...texts];
  const cap = Math.max(Math.floor(shareCap(widths, budget)), minWidth);
  return texts.map((t) => truncateToChars(t, cap));
}

export function buildGroups(
  items: readonly PlannerItem[],
  parentNames: ReadonlyMap<number, string>,
  opts?: { groupInherited?: boolean; maxPreviewItems?: number; previewBudget?: number },
): PlannerGroup[] {
  const groupInherited = opts?.groupInherited ?? true;
  const maxPreview = Math.max(1, opts?.maxPreviewItems ?? 3);
  const budget = opts?.previewBudget ?? 60;

  const groupsMap = new Map<string, PlannerItem[]>();
  const groupParent = new Map<string, number | null>();
  for (const it of items) {
    let gk: string;
    let pid: number | null;
    if (groupInherited && it.inherited_from !== null && it.leg === null) {
      gk = `parent:${it.inherited_from}`;
      pid = it.inherited_from;
    } else {
      gk = `item:${it.item_key}`;
      pid = it.parent_id;
    }
    let arr = groupsMap.get(gk);
    if (!arr) {
      arr = [];
      groupsMap.set(gk, arr);
      groupParent.set(gk, pid);
    }
    arr.push(it);
  }

  const out: PlannerGroup[] = [];
  for (const [gk, rows] of groupsMap.entries()) {
    const pid = groupParent.get(gk) ?? null;
    const pname = pid !== null ? parentNames.get(pid) ?? null : null;
    const headRows = rows.slice(0, maxPreview);
    const cleaned = headRows.map((r) => stripInlineTags(r.display_name) || r.display_name);
    const fitted = fitPreviewTexts(cleaned, budget);
    let preview = fitted.join(' · ');
    if (rows.length > headRows.length) {
      preview += ` · +${rows.length - headRows.length} more`;
    }
    out.push({
      group_key: gk,
      parent_id: pid,
      parent_name: pname,
      items: rows,
      preview,
    });
  }
  return out;
}

// ---- Weighted Greedy Set Cover + Reverse Redundancy Pruning ----------------

function cmpStop(a: CandidateStop, b: CandidateStop): number {
  if (a.cost !== b.cost) return a.cost - b.cost;
  if (a.position !== b.position) return a.position - b.position;
  const na = pyCasefold(a.name);
  const nb = pyCasefold(b.name);
  if (na !== nb) return pyCmp(na, nb);
  return a.context_id - b.context_id;
}

function betterGreedy(
  covA: number,
  stopA: CandidateStop,
  covB: number,
  stopB: CandidateStop,
): boolean {
  const lhs = covA * stopB.cost;
  const rhs = covB * stopA.cost;
  if (lhs !== rhs) return lhs > rhs;
  if (covA !== covB) return covA > covB;
  return cmpStop(stopA, stopB) < 0;
}

export function suggestStops(
  candidates: readonly CandidateStop[],
  errands: readonly PlannerItem[],
  allMatches = false,
): { suggested: CandidateStop[]; alternatives: CandidateStop[]; uncovered: PlannerItem[] } {
  if (allMatches) {
    const covered = new Set<string>();
    for (const c of candidates) for (const it of c.items) covered.add(it.item_key);
    return { suggested: [...candidates], alternatives: [], uncovered: errands.filter((it) => !covered.has(it.item_key)) };
  }

  const errandKeys = new Set(errands.map((it) => it.item_key));
  const ordered = [...candidates].sort(cmpStop);
  const itemSets = new Map<string, Set<string>>();
  const reachable = new Set<string>();
  for (const c of ordered) {
    const s = new Set(c.items.filter((it) => errandKeys.has(it.item_key)).map((it) => it.item_key));
    itemSets.set(c.key, s);
    for (const k of s) reachable.add(k);
  }

  const uncovered = errands.filter((it) => !reachable.has(it.item_key));
  const remaining = new Set(reachable);
  const chosen: CandidateStop[] = [];
  const chosenKeys = new Set<string>();

  while (remaining.size > 0) {
    let best: CandidateStop | null = null;
    let bestCov = 0;
    for (const c of ordered) {
      if (chosenKeys.has(c.key)) continue;
      const s = itemSets.get(c.key)!;
      let cov = 0;
      for (const k of s) {
        if (remaining.has(k)) cov += 1;
      }
      if (cov <= 0) continue;
      if (best === null || betterGreedy(cov, c, bestCov, best)) {
        best = c;
        bestCov = cov;
      }
    }
    if (best === null) break;
    chosen.push(best);
    chosenKeys.add(best.key);
    for (const k of itemSets.get(best.key)!) remaining.delete(k);
  }

  // Reverse redundancy pruning
  const retained = [...chosen];
  for (let j = retained.length - 1; j >= 0; j--) {
    const others = new Set<string>();
    for (let k = 0; k < retained.length; k++) {
      if (k !== j) {
        for (const id of itemSets.get(retained[k].key)!) others.add(id);
      }
    }
    let subset = true;
    for (const id of itemSets.get(retained[j].key)!) {
      if (!others.has(id)) {
        subset = false;
        break;
      }
    }
    if (subset) retained.splice(j, 1);
  }

  retained.sort(cmpStop);
  const retainedKeys = new Set(retained.map((st) => st.key));

  // Disjoint first-fit assignment
  const assigned = new Set<string>();
  const suggested: CandidateStop[] = [];
  for (const st of retained) {
    const own: PlannerItem[] = [];
    const seenInStop = new Set<string>();
    for (const it of st.items) {
      if (errandKeys.has(it.item_key) && !assigned.has(it.item_key) && !seenInStop.has(it.item_key)) {
        own.push(it);
        seenInStop.add(it.item_key);
        assigned.add(it.item_key);
      }
    }
    suggested.push({ ...st, items: own });
  }

  const alternatives = ordered.filter((c) => !retainedKeys.has(c.key));
  return { suggested, alternatives, uncovered };
}

// ---- Ordered step chains (`->`) --------------------------------------------

function moveTagGroups(
  name: string,
  config: PlannerConfig,
  recognised: ReadonlySet<string>,
): string[][] | null {
  const parts = name.split(ARROW_RE);
  if (parts.length < 2) return null;
  const groups: string[][] = [];
  for (const part of parts) {
    const g: string[] = [];
    const seen = new Set<string>();
    for (const raw of parseTags(part)) {
      const r = resolveTag(raw, config);
      if (passesPrefix(r, config.tag_prefix) && recognised.has(r) && !seen.has(r)) {
        seen.add(r);
        g.push(r);
      }
    }
    if (g.length > 0) groups.push(g);
  }
  return groups.length >= 2 ? groups : null;
}

function baseKey(stop: PlannedStop): string {
  return stop.repeat_of ?? stop.key;
}

function orderMoveLegs(
  stops: readonly PlannedStop[],
  candidates: readonly CandidateStop[],
  savedOrder: readonly string[],
): PlannedStop[] {
  type MutEntry = { stop: PlannedStop; items: PlannerItem[] };
  const mut: MutEntry[] = stops.map((stop) => ({ stop, items: [...stop.items] }));

  const covers = new Map<string, Set<string>>();
  for (const cand of candidates) {
    for (const it of cand.items) {
      if (it.leg !== null) {
        let s = covers.get(it.item_key);
        if (!s) {
          s = new Set();
          covers.set(it.item_key, s);
        }
        s.add(cand.key);
      }
    }
  }

  // The same step can appear at several stops. Track each occurrence by its entry.
  const legsBySource = new Map<number, { item: PlannerItem; fromEntry: MutEntry }[]>();
  for (const entry of mut) {
    for (const it of entry.items) {
      if (it.leg !== null) {
        let arr = legsBySource.get(it.leg.source_id);
        if (!arr) {
          arr = [];
          legsBySource.set(it.leg.source_id, arr);
        }
        arr.push({ item: it, fromEntry: entry });
      }
    }
  }

  const savedPos = new Map(savedOrder.map((k, i) => [k, i]));
  const touched = new Set<MutEntry>();

  const sourceIds = [...legsBySource.keys()].sort((a, b) => a - b);
  for (const sid of sourceIds) {
    const legs = legsBySource.get(sid)!.sort((a, b) => a.item.leg!.index - b.item.leg!.index);
    let previous = -1;
    for (const { item: leg, fromEntry } of legs) {
      const at = mut.indexOf(fromEntry);
      if (at >= previous) {
        previous = at;
        continue;
      }

      const fromStop = fromEntry.stop;
      const fromBase = baseKey(fromStop);

      const fits = (e: MutEntry): boolean => {
        if (baseKey(e.stop) === fromBase) return true;
        if (e.stop.context_id !== null && e.stop.repeat_of === null) {
          return covers.get(leg.item_key)?.has(e.stop.key) ?? false;
        }
        return false;
      };

      let target = -1;
      for (let i = previous; i < mut.length; i++) {
        if (fits(mut[i])) {
          target = i;
          break;
        }
      }

      if (target < 0 && fromEntry.items.length === 1 && !fromStop.pinned) {
        const [moved] = mut.splice(at, 1);
        mut.splice(previous, 0, moved);
        continue;
      }

      if (target < 0) {
        const visitNum = 1 + mut.filter((e) => baseKey(e.stop) === fromBase).length;
        const rkey = `${fromBase}~visit${visitNum}`;
        const repeatStop: PlannedStop = {
          key: rkey,
          name: fromStop.name,
          context_id: fromStop.context_id,
          cost: fromStop.cost,
          items: [],
          return_visit: false,
          pinned: false,
          repeat_of: fromBase,
          visit_number: visitNum,
        };
        target = previous + 1;
        const sp = savedPos.get(rkey);
        if (sp !== undefined) {
          let later = -1;
          for (let i = target; i < mut.length; i++) {
            if ((savedPos.get(mut[i].stop.key) ?? Infinity) > sp) {
              later = i;
              break;
            }
          }
          target = later < 0 ? mut.length : later;
        }
        mut.splice(target, 0, { stop: repeatStop, items: [] });
      }

      fromEntry.items = fromEntry.items.filter((x) => x.item_key !== leg.item_key);
      touched.add(fromEntry);
      mut[target].items.push(leg);
      previous = target;
    }
  }

  return mut
    .filter((e) => e.items.length > 0 || e.stop.pinned || !touched.has(e))
    .map((e) => ({ ...e.stop, items: e.items }));
}

// ---- Full Planner Evaluation -----------------------------------------------

export function loadPlannerProfiles(tables: DbTables): PlannerProfile[] {
  const rows = [...(tables.planner_profile ?? [])].sort(
    (a, b) => a.position - b.position || a.id - b.id,
  );
  if (rows.length === 0) {
    return [{ id: 1, name: 'Default', position: 0 }];
  }
  return rows.map((r) => ({ id: r.id, name: r.name, position: r.position }));
}

export function loadPlannerContexts(tables: DbTables, profileId = 1): PlannerContext[] {
  const pid = Math.trunc(profileId);
  const rows = [...(tables.planner_context ?? [])]
    .filter((r) => (r.profile_id ?? 1) === pid)
    .sort((a, b) => a.position - b.position || a.id - b.id);
  return rows.map((r) => {
    let rawTags: unknown = [];
    try {
      rawTags = JSON.parse(r.tags || '[]');
    } catch {
      rawTags = [];
    }
    return {
      id: r.id,
      profile_id: r.profile_id ?? 1,
      name: r.name,
      tags: normalizeContextTags(rawTags),
      cost: sanitizeCost(r.cost),
      position: r.position,
      pinned: Boolean(r.pinned),
    };
  });
}

export function loadPlannerConfig(tables: DbTables, profileId = 1): PlannerConfig {
  const pid = Math.trunc(profileId);
  const key = plannerStateKey('config', pid);
  const row =
    (tables.planner_state ?? []).find((r) => r.key === key) ??
    (pid === 1 ? (tables.planner_state ?? []).find((r) => r.key === 'config') : undefined);
  if (!row) return defaultPlannerConfig();
  try {
    return normalizeConfig(JSON.parse(row.value_json));
  } catch {
    return defaultPlannerConfig();
  }
}

export function loadPlannerSession(tables: DbTables, profileId = 1): PlannerSession {
  const pid = Math.trunc(profileId);
  const key = plannerStateKey('session', pid);
  const row =
    (tables.planner_state ?? []).find((r) => r.key === key) ??
    (pid === 1 ? (tables.planner_state ?? []).find((r) => r.key === 'session') : undefined);
  if (!row) return defaultPlannerSession();
  try {
    return normalizeSession(JSON.parse(row.value_json));
  } catch {
    return defaultPlannerSession();
  }
}

export function evaluatePlanner(tables: DbTables, index?: NodeIndex, profileId = 1): PlannerResult {
  const idx = index ?? new NodeIndex(tables.node);
  const contexts = loadPlannerContexts(tables, profileId);
  const config = loadPlannerConfig(tables, profileId);
  const session = loadPlannerSession(tables, profileId);

  // 1. Context tag support & recognised vocabulary K
  const ctxSupport = new Map<number, Set<string>>();
  const kD = new Set<string>();
  for (const c of contexts) {
    const sup = expandContextTags(c.tags, config);
    ctxSupport.set(c.id, sup);
    for (const t of sup) kD.add(t);
  }
  const flexSet = new Set<string>();
  for (const ft of config.flexible_tags) {
    const rt = resolveTag(ft, config);
    if (passesPrefix(rt, config.tag_prefix)) flexSet.add(rt);
  }
  const recognised = new Set<string>([...kD, ...flexSet]);
  const mutedSet = new Set<string>(config.muted_tags.map((t) => resolveTag(t, config)));

  // 2. Scope query
  let scopeError: string | null = null;
  const walkOrder = [...idx.walk()];
  let candidateIds: number[];
  if (config.scope_query) {
    try {
      const qids = new Set(runQuery(tables, config.scope_query, { index: idx }));
      candidateIds = walkOrder.filter((nid) => qids.has(nid));
    } catch (e) {
      scopeError = e instanceof QueryError ? e.message : (e as Error).message;
      candidateIds = [];
    }
  } else {
    candidateIds = walkOrder;
  }

  const nodesById = new Map(tables.node.filter((n) => n.deleted_at === null).map((n) => [n.id, n]));
  const manualTagsByNode = new Map<number, string[]>();
  for (const nt of tables.node_tag) {
    if (nt.source === 'manual') {
      let arr = manualTagsByNode.get(nt.node_id);
      if (!arr) {
        arr = [];
        manualTagsByNode.set(nt.node_id, arr);
      }
      arr.push(nt.tag);
    }
  }
  const typeTagCache = new Map<number, Set<string>>();
  const cbCache = new Map<number, ReturnType<typeof checkboxStates> extends (infer _)[] ? never : never>();
  const doneCache = new Map<number, boolean>();

  const isDone = (nid: number): boolean => {
    let v = doneCache.get(nid);
    if (v === undefined) {
      const cbs = checkboxStates(tables, nid, cbCache as never);
      v = cbs.length > 0 && Boolean(cbs[cbs.length - 1][1]);
      doneCache.set(nid, v);
    }
    return v;
  };

  const rawNodeTags = (nid: number): string[] => {
    const row = nodesById.get(nid);
    if (!row) return [];
    let ttags = typeTagCache.get(row.type_id);
    if (!ttags) {
      ttags = defaultTags(tables, row.type_id);
      typeTagCache.set(row.type_id, ttags);
    }
    const seen = new Set<string>();
    const out: string[] = [];
    for (const t of parseTags(row.name)) {
      if (!seen.has(t)) {
        seen.add(t);
        out.push(t);
      }
    }
    for (const t of [...(manualTagsByNode.get(nid) ?? [])].sort(pyCmp)) {
      if (!seen.has(t)) {
        seen.add(t);
        out.push(t);
      }
    }
    for (const t of [...ttags].sort(pyCmp)) {
      if (!seen.has(t)) {
        seen.add(t);
        out.push(t);
      }
    }
    return out;
  };

  const recognisedResolved = (rawTags: readonly string[]): string[] => {
    const out: string[] = [];
    const seen = new Set<string>();
    for (const t of rawTags) {
      const r = resolveTag(t, config);
      if (passesPrefix(r, config.tag_prefix) && recognised.has(r) && !seen.has(r)) {
        seen.add(r);
        out.push(r);
      }
    }
    return out;
  };

  const pausedNodeSet = new Set(session.paused_nodes);
  const activeItems: PlannerItem[] = [];
  const pausedItems: PlannerItem[] = [];
  const dismissedItems: PlannerItem[] = [];
  const completedItems: PlannerItem[] = [];

  for (const nid of candidateIds) {
    const row = nodesById.get(nid);
    if (!row) continue;
    const ownRaw = rawNodeTags(nid);
    const ownResolvedAll = [...new Set(ownRaw.map((t) => resolveTag(t, config)))];
    const ownRec = recognisedResolved(ownRaw);

    let inheritedFrom: number | null = null;
    let effRec = ownRec;
    const effAll = [...ownResolvedAll];

    if (ownRec.length === 0 && config.inherit_tags) {
      for (const anc of idx.ancestors(nid)) {
        if (isDone(anc)) {
          effRec = [];
          break;
        }
        const ancRaw = rawNodeTags(anc);
        const ancRec = recognisedResolved(ancRaw);
        if (ancRec.length > 0) {
          effRec = ancRec;
          inheritedFrom = anc;
          for (const t of ancRaw) {
            const rt = resolveTag(t, config);
            if (!effAll.includes(rt)) effAll.push(rt);
          }
          break;
        }
      }
    }

    if (effRec.length === 0) continue;

    const parentId = row.parent_id;
    const parentName = parentId !== null ? (nodesById.get(parentId)?.name ?? '') : '';
    const done = isDone(nid);
    const fp = itemFingerprint({
      name: row.name,
      notes: row.notes || '',
      parent_name: parentName,
      manual_tags: manualTagsByNode.get(nid) ?? [],
      type_id: row.type_id,
      done,
    });

    const moveGroups = inheritedFrom === null ? moveTagGroups(row.name, config, recognised) : null;
    const firstFlex = effRec.find((t) => flexSet.has(t)) ?? null;
    const baseItem: PlannerItem = {
      item_key: `node:${nid}`,
      node_id: nid,
      name: row.name,
      display_name: row.name,
      parent_id: parentId,
      inherited_from: inheritedFrom,
      tags: effRec,
      all_tags: effAll,
      flexible_tag: firstFlex,
      done,
      fingerprint: fp,
      leg: null,
    };

    const savedFp = session.dismissed[String(nid)];
    if (savedFp !== undefined && (done || savedFp === fp)) {
      dismissedItems.push(baseItem);
      continue;
    }

    if (done) {
      completedItems.push(baseItem);
      continue;
    }

    if (pausedNodeSet.has(nid) || effAll.some((t) => mutedSet.has(t))) {
      pausedItems.push(baseItem);
      continue;
    }

    if (moveGroups !== null) {
      const count = moveGroups.length;
      const doneLegs = Math.max(0, Math.min(session.legs_done[String(nid)] ?? 0, count - 1));
      const nonPlace = effAll.filter((t) => !recognised.has(t));
      for (let i = doneLegs; i < count; i++) {
        const gTags = moveGroups[i];
        const legFlex = gTags.find((t) => flexSet.has(t)) ?? null;
        activeItems.push({
          item_key: `node:${nid}~leg${i + 1}`,
          node_id: nid,
          name: row.name,
          display_name: `(${i + 1}/${count}) ${row.name}`,
          parent_id: parentId,
          inherited_from: null,
          tags: gTags,
          all_tags: [...new Set([...gTags, ...nonPlace])],
          flexible_tag: legFlex,
          done: false,
          fingerprint: fp,
          leg: {
            source_id: nid,
            index: i,
            count,
            active: i === doneLegs,
          },
        });
      }
    } else {
      activeItems.push(baseItem);
    }
  }

  // 3. Bipartite candidate stops
  const ruledOut = (key: string, itemKey: string): boolean =>
    session.visits[key]?.item_ids.includes(itemKey) ?? false;
  const exhausted = (key: string, itemKey: string): boolean =>
    session.visits[key]?.exhausted_ids.includes(itemKey) ?? false;

  const matchAll = config.match_mode === 'all';
  const rawCandidates: CandidateStop[] = contexts.map((c) => {
    const sup = ctxSupport.get(c.id)!;
    const matched = matchAll
      ? activeItems.filter((it) => it.tags.length > 0 && it.tags.every((t) => sup.has(t)))
      : activeItems.filter((it) => it.tags.some((t) => sup.has(t)));
    return {
      key: `ctx:${c.id}`,
      name: c.name,
      context_id: c.id,
      cost: c.cost,
      position: c.position,
      pinned: c.pinned,
      items: matched,
    };
  });

  const reachableAny = new Set<string>();
  for (const c of rawCandidates) {
    for (const it of c.items) reachableAny.add(it.item_key);
  }

  const assignedFlex = activeItems.filter(
    (it) => it.flexible_tag !== null && Boolean(pyStrip(session.assignments[it.item_key] ?? '')),
  );
  const assignedFlexKeys = new Set(assignedFlex.map((it) => it.item_key));
  const needsAssignment = activeItems.filter(
    (it) =>
      it.flexible_tag !== null &&
      !assignedFlexKeys.has(it.item_key) &&
      !reachableAny.has(it.item_key),
  );
  const needsAssignmentKeys = new Set(needsAssignment.map((it) => it.item_key));
  const contextItems = activeItems.filter(
    (it) => !assignedFlexKeys.has(it.item_key) && !needsAssignmentKeys.has(it.item_key),
  );

  const usable: CandidateStop[] = rawCandidates.map((c) => ({
    ...c,
    items: c.items.filter((it) => !assignedFlexKeys.has(it.item_key)),
  }));

  // 4. Pins take priority, but only claim exclusive matches in optimised mode.
  const allMatches = config.display_mode === 'all';
  const taken = new Set<string>();
  const pinnedStops: PlannedStop[] = [];
  const pinnedCtxKeys = new Set<string>();
  for (const c of usable) {
    if (!c.pinned) continue;
    pinnedCtxKeys.add(c.key);
    const own = c.items.filter(
      (it) =>
        !ruledOut(c.key, it.item_key) &&
        (allMatches || !taken.has(it.item_key)) &&
        !needsAssignmentKeys.has(it.item_key),
    );
    if (c.key in session.visits && own.length === 0) continue;
    for (const it of own) taken.add(it.item_key);
    pinnedStops.push({
      key: c.key,
      name: c.name,
      context_id: c.context_id,
      cost: c.cost,
      items: own,
      return_visit: false,
      pinned: true,
      repeat_of: null,
      visit_number: null,
    });
  }

  // 5. Tier 1: Fresh matches
  const remainingItems = contextItems.filter((it) => !taken.has(it.item_key));
  const tier1Cands = usable
    .filter((c) => !pinnedCtxKeys.has(c.key))
    .map((c) => ({
      ...c,
      items: c.items.filter((it) => (allMatches || !taken.has(it.item_key)) && !ruledOut(c.key, it.item_key)),
    }))
    .filter((c) => c.items.length > 0);
  const fresh = suggestStops(tier1Cands, remainingItems, allMatches);

  // 6. Tier 2: Allow revisits only for items with no fresh match
  const freshUncoveredKeys = new Set(fresh.uncovered.map((it) => it.item_key));
  const tier2Cands = usable
    .map((c) => ({
      ...c,
      items: c.items.filter(
        (it) =>
          freshUncoveredKeys.has(it.item_key) &&
          ruledOut(c.key, it.item_key) &&
          !exhausted(c.key, it.item_key),
      ),
    }))
    .filter((c) => c.items.length > 0);
  const again = suggestStops(tier2Cands, fresh.uncovered, allMatches);

  const planned: PlannedStop[] = [
    ...pinnedStops,
    ...fresh.suggested.map((st): PlannedStop => ({
      key: st.key,
      name: st.name,
      context_id: st.context_id,
      cost: st.cost,
      items: st.items,
      return_visit: false,
      pinned: false,
      repeat_of: null,
      visit_number: null,
    })),
  ];
  for (const st of again.suggested) {
    const existing = planned.find((p) => p.key === st.key);
    if (existing) {
      existing.items = [...existing.items, ...st.items];
    } else {
      planned.push({
        key: st.key,
        name: st.name,
        context_id: st.context_id,
        cost: st.cost,
        items: st.items,
        return_visit: true,
        pinned: false,
        repeat_of: null,
        visit_number: null,
      });
    }
  }

  // 7. Merge assigned flexible-tag items by normalized name
  const plannedByNorm = new Map<string, PlannedStop>();
  for (const st of planned) {
    const norm = normalizePlaceName(st.name);
    if (!plannedByNorm.has(norm)) plannedByNorm.set(norm, st);
  }
  const ctxByNorm = new Map<string, PlannerContext>();
  for (const c of contexts) {
    const norm = normalizePlaceName(c.name);
    if (!ctxByNorm.has(norm)) ctxByNorm.set(norm, c);
  }

  const pinnedPlaceNorms = new Set(session.pinned_places.map(normalizePlaceName));
  const ctxLinked = new Map<string, PlannedStop>();
  const typedStops = new Map<string, PlannedStop>();
  const typedUnmatched: PlannerItem[] = [];

  for (const it of assignedFlex) {
    const rawName = pySplit(session.assignments[it.item_key]).join(' ');
    const norm = normalizePlaceName(rawName);
    const tkey = 'place:' + norm;
    const existing = plannedByNorm.get(norm);
    if (existing) {
      if (exhausted(existing.key, it.item_key) || (tkey !== existing.key && exhausted(tkey, it.item_key))) {
        typedUnmatched.push(it);
        continue;
      }
      const isRo = ruledOut(existing.key, it.item_key) || (tkey !== existing.key && ruledOut(tkey, it.item_key));
      if (!existing.items.some((x) => x.item_key === it.item_key)) {
        existing.items = [...existing.items, it];
      }
      if (!isRo) existing.return_visit = false;
      continue;
    }
    const mc = ctxByNorm.get(norm);
    if (mc) {
      const ckey = `ctx:${mc.id}`;
      if (exhausted(ckey, it.item_key) || exhausted(tkey, it.item_key)) {
        typedUnmatched.push(it);
        continue;
      }
      const isRo = ruledOut(ckey, it.item_key) || ruledOut(tkey, it.item_key);
      let st = ctxLinked.get(norm);
      if (!st) {
        st = {
          key: ckey,
          name: mc.name,
          context_id: mc.id,
          cost: mc.cost,
          items: [],
          return_visit: true,
          pinned: mc.pinned || pinnedPlaceNorms.has(norm),
          repeat_of: null,
          visit_number: null,
        };
        ctxLinked.set(norm, st);
      }
      st.items.push(it);
      st.return_visit = st.return_visit && isRo;
      continue;
    }
    if (exhausted(tkey, it.item_key)) {
      typedUnmatched.push(it);
      continue;
    }
    const isRo = ruledOut(tkey, it.item_key);
    let st = typedStops.get(tkey);
    if (!st) {
      st = {
        key: tkey,
        name: rawName,
        context_id: null,
        cost: 1.0,
        items: [],
        return_visit: true,
        pinned: pinnedPlaceNorms.has(norm),
        repeat_of: null,
        visit_number: null,
      };
      typedStops.set(tkey, st);
    }
    st.items.push(it);
    st.return_visit = st.return_visit && isRo;
  }

  for (const pp of session.pinned_places) {
    const norm = normalizePlaceName(pp);
    const tkey = 'place:' + norm;
    if (tkey in session.visits) continue;
    if (plannedByNorm.has(norm) || ctxLinked.has(norm) || typedStops.has(tkey)) continue;
    typedStops.set(tkey, {
      key: tkey,
      name: pp,
      context_id: null,
      cost: 1.0,
      items: [],
      return_visit: false,
      pinned: true,
      repeat_of: null,
      visit_number: null,
    });
  }

  const extra = [...ctxLinked.values(), ...typedStops.values()].sort((a, b) => {
    const na = pyCasefold(a.name);
    const nb = pyCasefold(b.name);
    return na !== nb ? pyCmp(na, nb) : pyCmp(a.key, b.key);
  });
  planned.push(...extra);

  // 8. Apply user-dragged order
  const posMap = new Map(session.order.map((k, i) => [k, i]));
  const orderedStops = planned
    .map((st, i) => ({ st, i }))
    .sort((a, b) => (posMap.get(a.st.key) ?? Infinity) - (posMap.get(b.st.key) ?? Infinity) || a.i - b.i)
    .map((x) => x.st);

  // 9. Enforce `->` ordered step chains
  // Only optimised stops may transfer a step to a different matching context.
  const finalStops = orderMoveLegs(orderedStops, allMatches ? [] : usable, session.order);

  const plannedKeys = new Set<string>();
  for (const st of finalStops) {
    for (const it of st.items) plannedKeys.add(it.item_key);
  }
  const bySource = new Map<number, string[]>();
  for (const it of activeItems) {
    let arr = bySource.get(it.node_id);
    if (!arr) {
      arr = [];
      bySource.set(it.node_id, arr);
    }
    arr.push(it.item_key);
  }
  let coveredSources = 0;
  for (const keys of bySource.values()) {
    if (keys.every((k) => plannedKeys.has(k))) coveredSources += 1;
  }

  return {
    stops: finalStops,
    needs_assignment: needsAssignment,
    unmatched: [...again.uncovered, ...typedUnmatched],
    alternatives: fresh.alternatives,
    paused: pausedItems,
    dismissed: dismissedItems,
    completed: completedItems,
    recognised_tags: [...recognised].sort(pyCmp),
    total_active: bySource.size,
    covered_count: coveredSources,
    scope_error: scopeError,
  };
}
