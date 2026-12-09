/**
 * High-throughput offline-cached web client + sync-back-to-server fuzz suite.
 *
 * Exercises the real production browser stack (`TreenodeClient` + `SyncEngine`
 * + `fake-indexeddb` v4 per-row storage + `NetworkSim` + `idbFaults` +
 * `verifyStorage` + `diffTables`) against the real production Python sync
 * engine (`treenode.core.sync`: `get_full_snapshot`, `get_changes_since`,
 * `apply_sync_ops`, `core.check.check`, `io.export_text`) via a persistent
 * in-memory SQLite Python bridge (one process per shard, ~0.1ms DB reset via
 * `sqlite3.Connection.backup`).
 *
 * Designed to scale to 100,000+ seeds across 12 cores on the dev host:
 *   uv run python tools/fuzz_campaign.py --seeds 100000 --jobs 12 \
 *     frontend/src/lib/offline_sync_fuzz.test.ts
 *
 * Reproduce any failing seed directly:
 *   cd frontend && TREENODE_FUZZ_SEEDS=12345-12345 npx vitest run src/lib/offline_sync_fuzz.test.ts
 */

import 'fake-indexeddb/auto';
import { spawn, type ChildProcessWithoutNullStreams } from 'node:child_process';
import { resolve } from 'node:path';
import { createInterface } from 'node:readline';
import { afterAll, describe, it } from 'vitest';
import type { TreenodeClient } from './client';
import { defaultPlannerConfig, defaultPlannerSession, loadPlannerProfiles } from './domain/planner';
import { seriesNames } from './domain/series';
import { render as renderSubtreeDoc } from './domain/subtreedoc';
import { openHeadless, type Headless } from './headless';
import { deleteDbBundle, idbFaults } from './idb';
import { exportTablesToJson, importJsonToTables } from './json_io';
import { monotonicUtcNow } from './lww';
import { diffTables, verifyStorage } from './storage_verify';
import type { FetchLike } from './sync';
import type { DbTables } from './types';

const REPO_ROOT = resolve(__dirname, '../../..');

const SYNCED_TABLES: (keyof DbTables)[] = [
  'type',
  'type_default_tag',
  'node',
  'node_tag',
  'field_def',
  'field_value',
  'bookmark',
  'saved_search',
  'voice_readout',
  'planner_profile',
  'planner_context',
  'planner_state',
];

function pickSynced(t: DbTables): DbTables {
  const out = { ...t };
  for (const k of Object.keys(out) as (keyof DbTables)[]) {
    if (!SYNCED_TABLES.includes(k)) (out[k] as unknown[]) = [];
  }
  return out;
}

function seeds(): number[] {
  const spec = (process.env.TREENODE_FUZZ_SEEDS ?? '').trim();
  if (!spec) return Array.from({ length: 12 }, (_, i) => i);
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

const PY_SYNC_BRIDGE = `
import json, sqlite3, sys
from treenode.core import sync as S
from treenode.core.check import check
from treenode.core.store import Store
from treenode.errors import TreenodeError
from treenode.io import export_text

template = Store.memory().conn
store = None

def fresh_store():
    global store
    if store is not None:
        store.close()
    conn = sqlite3.connect(":memory:", isolation_level=None, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    template.backup(conn)
    conn.execute("PRAGMA foreign_keys = ON")
    store = Store(conn, undo_depth=64)

fresh_store()

for line in sys.stdin:
    line = line.strip()
    if not line:
        continue
    req = json.loads(line)
    op = req["op"]
    try:
        if op == "reset":
            fresh_store()
            resp = {"status": 200, "body": {"ok": True}}
        elif op == "full":
            snap = S.get_full_snapshot(store, default_currency="AUD")
            snap["title"] = "fuzz.db"
            snap["generation"] = 1
            resp = {"status": 200, "body": snap}
        elif op == "pull":
            data = S.get_changes_since(
                store,
                int(req.get("since", 0)),
                file_uuid=req.get("file_uuid") or None,
                default_currency="AUD",
            )
            data["title"] = "fuzz.db"
            data["generation"] = 1
            resp = {"status": 200, "body": data}
        elif op == "push":
            body = req["body"]
            res = S.apply_sync_ops(
                store,
                str(body["client_id"]).strip(),
                body["ops"],
                default_currency="AUD",
                base_seq=body.get("base_seq") if isinstance(body.get("base_seq"), int) else None,
            )
            resp = {"status": 200, "body": res}
        elif op == "export_json":
            resp = {"status": 200, "text": export_text(store, "json")}
        elif op == "integrity":
            fk = [tuple(r) for r in store.conn.execute("PRAGMA foreign_key_check").fetchall()]
            issues = [
                f"{i.kind}: {i.message}"
                for i in check(store)
                if i.kind not in ("missing_required", "broken_wikilink")
            ]
            resp = {"status": 200, "body": {"fk": fk, "issues": issues}}
        else:
            resp = {"status": 400, "body": {"ok": False, "error": f"unknown op {op}"}}
    except TreenodeError as e:
        resp = {"status": 400, "body": {"ok": False, "error": str(e)}}
    except Exception as e:
        resp = {"status": 500, "body": {"ok": False, "error": f"{type(e).__name__}: {e}"}}
    sys.stdout.write(json.dumps(resp, separators=(",", ":"), ensure_ascii=False) + "\\n")
    sys.stdout.flush()
`;

interface BridgeResp {
  status: number;
  body?: unknown;
  text?: string;
}

class PySyncBridge {
  private proc: ChildProcessWithoutNullStreams;
  private queue: ((resp: BridgeResp) => void)[] = [];
  private closed = false;

  constructor() {
    this.proc = spawn('uv', ['run', 'python', '-u', '-c', PY_SYNC_BRIDGE], {
      cwd: REPO_ROOT,
      stdio: ['pipe', 'pipe', 'pipe'],
    });
    const rl = createInterface({ input: this.proc.stdout });
    rl.on('line', (line) => {
      const resolveNext = this.queue.shift();
      if (resolveNext) resolveNext(JSON.parse(line) as BridgeResp);
    });
    this.proc.on('exit', (code) => {
      this.closed = true;
      while (this.queue.length > 0) {
        const fn = this.queue.shift()!;
        fn({ status: 500, body: { ok: false, error: `python bridge exited (${code})` } });
      }
    });
  }

  call(req: Record<string, unknown>): Promise<BridgeResp> {
    if (this.closed) {
      return Promise.reject(new Error('python bridge already closed'));
    }
    return new Promise((res) => {
      this.queue.push(res);
      this.proc.stdin.write(JSON.stringify(req) + '\n');
    });
  }

  readonly fetch: FetchLike = async (input, init) => {
    const url = new URL(String(input));
    const path = url.pathname;
    let resp: BridgeResp;
    if (path.endsWith('/api/sync/full')) {
      resp = await this.call({ op: 'full' });
    } else if (path.endsWith('/api/sync/pull')) {
      resp = await this.call({
        op: 'pull',
        since: Number(url.searchParams.get('since') ?? '0'),
        file_uuid: url.searchParams.get('file_uuid') ?? '',
      });
    } else if (path.endsWith('/api/sync/push')) {
      const body = typeof init?.body === 'string' ? JSON.parse(init.body) : {};
      resp = await this.call({ op: 'push', body });
    } else if (path.endsWith('/api/export/json')) {
      resp = await this.call({ op: 'export_json' });
      return new Response(resp.text ?? '', {
        status: resp.status,
        headers: { 'Content-Type': 'application/json' },
      });
    } else {
      return new Response(JSON.stringify({ ok: false, error: `unhandled ${path}` }), { status: 404 });
    }
    return new Response(JSON.stringify(resp.body), {
      status: resp.status,
      headers: { 'Content-Type': 'application/json' },
    });
  };

  close() {
    if (!this.closed) {
      this.closed = true;
      this.proc.stdin.end();
      this.proc.kill();
    }
  }
}

const WORDS = ['Todos 2026-11-28', 'Week 3', 'Groceries', 'Plan', 'Notes', 'Idea #fuzz', 'Milk #coles', 'Hike #sunny #park'];
const TAGS = ['coles', 'woolworths', 'supermarket', 'sunny', 'park', 'indoor', 'errand', 'fuzz', 'home', 'a/b'];
const ODD = ['- dash', '* star', '#tag', 'x\u00a0#nb', '日本 #日本', '[[Plan]]', 'tab\tin', '\\- esc'];

async function runOfflineSyncSeed(bridge: PySyncBridge, seed: number): Promise<void> {
  const rnd = mulberry32(seed ^ 0x51a7c0de);
  const pick = <T>(xs: readonly T[]): T => xs[Math.floor(rnd() * xs.length)];
  const int = (a: number, b: number) => a + Math.floor(rnd() * (b - a + 1));

  await bridge.call({ op: 'reset' });
  await deleteDbBundle('mount:w');
  idbFaults.abortNextWrites = 0;

  let h: Headless = await openHeadless({
    serverUrl: 'http://sim',
    mount: 'w',
    mode: 'synced',
    fetchFn: bridge.fetch,
    persistDelayMs: 0,
  });

  let step = 0;
  let action = 'setup';
  const trace: string[] = [];

  const c = (): TreenodeClient => h.client;
  const fail = (what: string, details: string[]): never => {
    throw new Error(
      `offline-sync seed ${seed} step ${step} (${action}): ${what}\n  ${details.join('\n  ')}` +
        `\n  trace:\n    ${trace.slice(-20).join('\n    ')}`,
    );
  };

  const serverTables = async (): Promise<DbTables> => {
    const r = await bridge.call({ op: 'full' });
    return (r.body as { tables: DbTables }).tables;
  };

  const checkStorage = async () => {
    const d = await verifyStorage(c().engine);
    if (d.length) fail('IndexedDB differs from memory', d);
  };

  const checkSynced = async () => {
    h.net.offline = false;
    h.net.failNext = 0;
    h.net.serverErrorNext = 0;
    h.net.pushLostReply = 0;
    await h.settle(15);
    for (let i = 0; i < 10; i++) {
      await c().engine.syncNow();
      if (c().engine.status === 'idle' && c().engine.outbox.length === 0) break;
    }
    await c().engine.flush();
    if (c().engine.outbox.length > 0) {
      fail('outbox not empty after sync', [JSON.stringify(c().engine.outbox)]);
    }
    const srv = await serverTables();
    const d = diffTables(pickSynced(c().tables), pickSynced(srv), ['client', 'server']);
    if (d.length) fail('client tables differ from server after sync', d);
    await checkStorage();
  };

  const liveIds = () => c().tables.node.filter((n) => c().index.isLive(n.id)).map((n) => n.id);
  const someNode = (): number | null => {
    const ids = liveIds();
    return ids.length ? pick(ids) : null;
  };

  try {
    // Seed initial type + fields + 2 root nodes online
    const rawTid = await c().createType(`Todo${seed % 97}`, 1);
    await h.settle();
    const typeId = c().resolveId('type', rawTid);
    const tid = () => c().resolveId('type', typeId);
    await c().addFieldDef('type', tid(), 'Done', 'checkbox', { default_value: 'false' });
    await c().addFieldDef('type', tid(), 'completed', 'checkbox', { default_value: 'false', allow_cancelled: true });
    await c().addFieldDef('type', tid(), 'Due', 'date');
    await c().createNode('Root A #coles', { typeId: tid() });
    await c().createNode('Root B #sunny #park', { typeId: 1 });
    await checkSynced();

    const defOf = (name: string) =>
      c().tables.field_def.find((d) => d.owner_kind === 'type' && d.owner_id === tid() && d.name === name)?.id;

    // Helper: push concurrent edits from another device directly onto the server
    const otherDevicePush = async () => {
      const srv = await serverTables();
      const liveSrv = srv.node.filter((n) => n.deleted_at === null && n.branch_id === null);
      const todoSrv = liveSrv.filter((n) => n.type_id === tid());
      const compDef = defOf('completed');
      const profs = srv.planner_profile ?? [{ id: 1, name: 'Default', position: 0 }];
      const ctxs = srv.planner_context ?? [];
      const opsBatch: Record<string, unknown>[] = [];
      const nOps = int(1, 3);
      for (let k = 0; k < nOps; k++) {
        // Generate timestamp near monotonicUtcNow (sometimes slightly behind/ahead to test both LWW winners)
        const baseTs = monotonicUtcNow();
        const r = rnd();
        let op: Record<string, unknown>;
        if (r < 0.22 && liveSrv.length > 0) {
          op = { type: 'node.rename', payload: { node_id: pick(liveSrv).id, name: `Other ${int(1, 99)} #${pick(TAGS)}` } };
        } else if (r < 0.40 && todoSrv.length > 0 && compDef) {
          op = {
            type: 'field_value.set',
            payload: { node_id: pick(todoSrv).id, def_id: compDef, value: pick([true, false, 'cancelled']) },
          };
        } else if (r < 0.56) {
          op = {
            type: 'node.create',
            payload: {
              temp_id: -(k + 1),
              name: `OtherNew ${seed}-${step}-${k} #${pick(TAGS)}`,
              parent_id: liveSrv.length > 0 && rnd() < 0.5 ? pick(liveSrv).id : null,
              type_id: rnd() < 0.5 ? tid() : 1,
            },
          };
        } else if (r < 0.68 && liveSrv.length > 0) {
          op = {
            type: 'node.set_notes',
            payload: { node_id: pick(liveSrv).id, notes: `other notes #${pick(TAGS)}` },
          };
        } else if (r < 0.78 && liveSrv.length > 0) {
          op = {
            type: 'node.set_favourite',
            payload: { node_id: pick(liveSrv).id, favourite: rnd() < 0.5 },
          };
        } else if (r < 0.83 && liveSrv.length > 2) {
          op = {
            type: 'node.trash',
            payload: { ids: [pick(liveSrv).id] },
          };
        } else if (r < 0.89) {
          const p = pick(profs);
          op = {
            type: 'planner_context.save',
            payload: {
              temp_id: -(k + 10),
              profile_id: p.id,
              name: `OtherCtx_${int(1, 5)}`,
              tags: [pick(TAGS), pick(TAGS)],
              cost: pick([0.5, 1.0, 2.0]),
              pinned: rnd() < 0.4,
            },
          };
        } else if (r < 0.93 && ctxs.length > 0) {
          const pc = pick(ctxs);
          op =
            rnd() < 0.5
              ? { type: 'planner_context.pin', payload: { context_id: pc.id, pinned: !pc.pinned } }
              : { type: 'planner_context.delete', payload: { context_id: pc.id } };
        } else if (r < 0.96 && profs.length > 1) {
          const p = pick(profs.slice(1));
          op = { type: 'planner_profile.delete', payload: { profile_id: p.id } };
        } else {
          const p = pick(profs);
          op = {
            type: 'planner_state.set_config',
            payload: {
              profile_id: p.id,
              config: {
                ...defaultPlannerConfig(),
                match_mode: rnd() < 0.5 ? 'all' : 'any',
                flexible_tags: rnd() < 0.5 ? ['errand'] : [],
              },
            },
          };
        }
        opsBatch.push({ op_id: `od-${seed}-${step}-${k}`, ts: baseTs, ...op });
      }
      await bridge.call({
        op: 'push',
        body: { client_id: 'other-device', ops: opsBatch },
      });
    };

    const runClientAction = async (kind: string) => {
      if (kind === 'create') {
        const parent = rnd() < 0.55 ? someNode() : null;
        await c().createNode(`${pick(WORDS)} ${int(1, 99)}`, { parentId: parent, typeId: rnd() < 0.5 ? tid() : null });
      } else if (kind === 'rename') {
        const n = someNode();
        if (n !== null) await c().renameNode(n, rnd() < 0.25 ? pick(ODD) : `${pick(WORDS)} r${int(1, 99)}`);
      } else if (kind === 'notes') {
        const n = someNode();
        const target = someNode();
        if (n !== null) {
          const link = target !== null && rnd() < 0.4 ? ` [[#${target}]]` : '';
          await c().setNotes(n, rnd() < 0.2 ? 'Long note line #fuzz\n'.repeat(40) + link : `note ${step}${link} #${pick(TAGS)}`);
        }
      } else if (kind === 'tags') {
        const n = someNode();
        if (n !== null) await c().setManualTags(n, rnd() < 0.7 ? [pick(TAGS), pick(TAGS)] : []);
      } else if (kind === 'toggle') {
        const d = defOf(rnd() < 0.5 ? 'Done' : 'completed');
        const todos = c().tables.node.filter((x) => c().index.isLive(x.id) && x.type_id === tid()).map((x) => x.id);
        if (d !== undefined && todos.length > 0) await c().toggleFieldValue(pick(todos), d);
      } else if (kind === 'date') {
        const d = defOf('Due');
        const todos = c().tables.node.filter((x) => c().index.isLive(x.id) && x.type_id === tid()).map((x) => x.id);
        if (d !== undefined && todos.length > 0) {
          const n = pick(todos);
          if (rnd() < 0.75) await c().setFieldValue(n, d, `2026-12-${String(int(1, 28)).padStart(2, '0')}`);
          else await c().clearFieldValue(n, d);
        }
      } else if (kind === 'move') {
        const a = someNode();
        const b = rnd() < 0.35 ? null : someNode();
        if (a !== null) await c().moveNodes([a], b);
      } else if (kind === 'shift') {
        const n = someNode();
        if (n !== null) await c().shiftNodes([n], rnd() < 0.5 ? -1 : 1);
      } else if (kind === 'indent') {
        const n = someNode();
        if (n !== null) await (rnd() < 0.5 ? c().indentNodes([n]) : c().outdentNodes([n]));
      } else if (kind === 'clone') {
        const n = someNode();
        if (n !== null) {
          const e = c().index.get(n)!;
          await c().cloneNodes([n], e.parent_id, e.position + 1, rnd() < 0.6);
        }
      } else if (kind === 'fill') {
        const n = someNode();
        if (n !== null) {
          if (rnd() < 0.5) {
            await c().fillSeries([n]);
          } else {
            const base = `Day 2026-11-${String(int(1, 25)).padStart(2, '0')}`;
            await c().renameNode(n, base);
            const names = seriesNames([base], 1, 2);
            if (names && names.length) await c().fillSeriesNames([n], names, { carryUncompleted: rnd() < 0.6 });
          }
        }
      } else if (kind === 'favourite') {
        const n = someNode();
        if (n !== null) {
          const row = c().tables.node.find((x) => x.id === n)!;
          await c().setNodeFavourite(n, !row.favourite);
        }
      } else if (kind === 'trash') {
        const ids = liveIds();
        if (ids.length > 1) await c().trashNodes([pick(ids)]);
      } else if (kind === 'restore') {
        const t = c().tables.node.filter((x) => x.deleted_at !== null && x.branch_id === null && x.position === -1);
        const roots = t.filter((x) => !t.some((p) => p.id === x.parent_id));
        if (roots.length > 0) await c().restoreNodes([pick(roots).id]);
      } else if (kind === 'paste') {
        await c().pasteOutline(`P${step}A #${pick(TAGS)}\n  P${step}A1\n[ ] P${step}B`, rnd() < 0.5 ? null : someNode());
      } else if (kind === 'subtree-doc') {
        const n = someNode();
        if (n !== null) {
          const base = renderSubtreeDoc({ tables: c().tables, index: c().index }, n);
          const edited = base + `@@@   DocChild ${step} #${pick(TAGS)}\ndoc notes\n`;
          await c().editSubtree(n, edited, base);
        }
      } else if (kind === 'adhoc') {
        const n = someNode();
        if (n !== null) {
          const did = await c().addFieldDef('node', n, `af${int(1, 3)}`, pick(['string', 'integer', 'checkbox'] as const));
          await c().setFieldValue(n, did, pick(['ok', '7', 'true']));
        }
      } else if (kind === 'bookmark') {
        const n = someNode();
        if (n !== null) await c().setBookmark(n);
      } else if (kind === 'search') {
        const r = await c().saveSearch(`s${int(1, 4)}`, `#${pick(TAGS)}`, rnd() < 0.5 ? 'tree' : 'list');
        if (rnd() < 0.5) await c().setSearchPinned(r.id, rnd() < 0.5);
      } else if (kind === 'voice') {
        const vrs = c().tables.voice_readout ?? [];
        if (vrs.length === 0 || rnd() < 0.65) {
          await c().saveVoiceReadout(`v${int(1, 4)}`, `#${pick(TAGS)}`, int(0, 10), rnd() < 0.5);
        } else {
          const v = pick(vrs);
          if (rnd() < 0.5) await c().setVoiceReadoutPinned(v.id, !v.pinned);
          else await c().deleteVoiceReadout(v.id);
        }
      } else if (kind === 'planner-profile') {
        const profs = loadPlannerProfiles(c().tables);
        const r = rnd();
        if (profs.length < 3 && r < 0.55) {
          await c().createPlannerProfile(`Prof_${seed % 100}_${step}`);
        } else if (r < 0.85) {
          const p = pick(profs);
          await c().renamePlannerProfile(p.id, `Ren_${step}`);
        } else if (profs.length > 1) {
          const p = pick(profs.slice(1));
          await c().deletePlannerProfile(p.id);
        }
      } else if (kind === 'planner-ctx') {
        const profs = loadPlannerProfiles(c().tables);
        const pid = pick(profs).id;
        const ctxs = (c().tables.planner_context ?? []).filter((x) => (x.profile_id ?? 1) === pid);
        const r = rnd();
        if (ctxs.length === 0 || r < 0.55) {
          await c().savePlannerContext(
            `Ctx_${int(1, 4)}`,
            [pick(TAGS), pick(TAGS)],
            pick([0.5, 1.0, 2.5]),
            rnd() < 0.35,
            pid,
          );
        } else if (r < 0.75) {
          const pc = pick(ctxs);
          await c().updatePlannerContext(pc.id, { tags: [pick(TAGS)], cost: pick([1.0, 3.0]) });
        } else if (r < 0.88) {
          const pc = pick(ctxs);
          await c().setPlannerContextPinned(pc.id, !pc.pinned);
        } else if (r < 0.94 && ctxs.length >= 2) {
          await c().shiftPlannerContext(pick(ctxs).id, rnd() < 0.5 ? -1 : 1);
        } else {
          await c().deletePlannerContext(pick(ctxs).id);
        }
      } else if (kind === 'planner-state') {
        const profs = loadPlannerProfiles(c().tables);
        const pid = pick(profs).id;
        if (rnd() < 0.5) {
          await c().setPlannerConfig(
            {
              ...defaultPlannerConfig(),
              match_mode: rnd() < 0.5 ? 'all' : 'any',
              scope_query: rnd() < 0.4 ? 'has:tags' : '',
              aliases: rnd() < 0.4 ? { woolies: 'woolworths' } : {},
              implies: rnd() < 0.5 ? { coles: ['supermarket'] } : {},
              flexible_tags: rnd() < 0.5 ? ['errand'] : [],
              muted_tags: rnd() < 0.25 ? [pick(TAGS)] : [],
            },
            pid,
          );
        } else {
          const ctxs = (c().tables.planner_context ?? []).filter((x) => (x.profile_id ?? 1) === pid);
          const n = someNode();
          const cid = ctxs.length > 0 ? pick(ctxs).id : null;
          await c().setPlannerSession(
            {
              ...defaultPlannerSession(),
              order: cid !== null ? [`ctx:${cid}`] : [],
              paused_nodes: n !== null && rnd() < 0.5 ? [n] : [],
              visits:
                cid !== null && n !== null && rnd() < 0.5
                  ? { [`ctx:${cid}`]: { item_ids: [`node:${n}`], exhausted_ids: [] } }
                  : {},
              assignments: n !== null && rnd() < 0.4 ? { [`node:${n}`]: 'Corner Shop' } : {},
              pinned_places: rnd() < 0.3 ? ['Post Office'] : [],
            },
            pid,
          );
        }
      } else if (kind === 'undo') {
        await c().undo();
      } else if (kind === 'redo') {
        await c().redo();
      } else if (kind === 'reopen') {
        const before = JSON.parse(JSON.stringify(c().tables)) as DbTables;
        const outboxBefore = c().engine.outbox.length;
        await h.reopen();
        const d = diffTables(before, c().tables, ['before-reopen', 'after-reopen']);
        if (d.length) fail('reopened tables differ from pre-reopen tables', d);
        if (h.net.offline && c().engine.outbox.length !== outboxBefore) {
          fail('offline reopen changed outbox length', [`before=${outboxBefore} after=${c().engine.outbox.length}`]);
        }
      } else if (kind === 'idb-abort') {
        idbFaults.abortNextWrites = 1;
        const n = someNode();
        if (n !== null) await c().renameNode(n, `Abort_${step}`).catch(() => {});
        idbFaults.abortNextWrites = 0;
        await c().engine.schedulePersist();
        await c().engine.flush();
      }
    };

    const offlinePool = [
      'create', 'create', 'create',
      'rename', 'rename',
      'notes', 'tags',
      'toggle', 'toggle', 'date',
      'move', 'shift', 'indent', 'clone', 'fill', 'favourite',
      'trash', 'restore', 'paste', 'subtree-doc', 'adhoc',
      'bookmark', 'search', 'voice',
      'planner-profile', 'planner-ctx', 'planner-ctx', 'planner-state', 'planner-state',
      'undo', 'redo',
      'reopen', 'reopen',
      'idb-abort',
    ];

    // 2 to 3 offline-burst -> concurrent-other-device -> faulted-reconnect-sync cycles per seed
    const cycles = int(2, 3);
    for (let cyc = 0; cyc < cycles; cyc++) {
      // 1. Go offline; optionally let other-device push BEFORE our edits (tests offline client winning LWW)
      h.net.offline = true;
      if (rnd() < 0.45) {
        step += 1;
        action = 'other-device-before';
        await otherDevicePush();
        trace.push(`${step} other-device-before`);
      }
      const burst = int(4, 9);
      for (let b = 0; b < burst; b++) {
        step += 1;
        action = `offline:${pick(offlinePool)}`;
        const kind = action.slice(8);
        try {
          await runClientAction(kind);
        } catch (e) {
          const msg = e instanceof Error ? e.message : String(e);
          if (msg.startsWith('offline-sync seed')) throw e;
          // Validation / expected rejection (e.g. moving node into descendant) is fine
        }
        trace.push(`${step} ${action} | outbox=${c().engine.outbox.length} status=${c().engine.status}`);
        if (idbFaults.abortNextWrites === 0 && (b === burst - 1 || rnd() < 0.35)) {
          await checkStorage();
        }
      }

      // 2. Concurrent edits arrive on the server from another device while we're offline
      if (rnd() < 0.75) {
        step += 1;
        action = 'other-device';
        await otherDevicePush();
        trace.push(`${step} other-device`);
      }

      // 3. Reconnect with realistic network faults (503, dropped request, lost push reply -> duplicate op_id replay!)
      step += 1;
      action = 'reconnect-sync';
      h.net.offline = false;
      if (rnd() < 0.65) {
        const fault = pick(['failNext', 'serverErrorNext', 'pushLostReply'] as const);
        h.net[fault] = 1;
        trace.push(`${step} arm:${fault}`);
      }
      await c().engine.syncNow();
      await checkSynced();
      trace.push(`${step} synced seq=${c().engine.meta.seq} conflicts=${c().engine.conflicts.length}`);

      // 4. Occasionally do an online edit + tab-closed-before-save reopen ({ save: false }) -> sync recovery
      if (rnd() < 0.3) {
        step += 1;
        action = 'reopen-drop-save';
        const n = someNode();
        if (n !== null) {
          await c().renameNode(n, `DropSave_${step}`);
          await h.settle();
        }
        await h.reopen({ save: false });
        await checkSynced();
      }
    }

    // Final server SQLite integrity check
    action = 'integrity';
    const integ = (await bridge.call({ op: 'integrity' })).body as { fk: unknown[]; issues: string[] };
    if (integ.fk.length > 0) fail('server FK violation', [JSON.stringify(integ.fk)]);
    if (integ.issues.length > 0) fail('server check() issues', integ.issues);

    // Periodic byte-for-byte JSON export parity check (offline cache vs server /api/export/json)
    if (seed % 20 === 0) {
      action = 'json-parity';
      const srvJson = (await bridge.call({ op: 'export_json' })).text ?? '';
      const cliJson = exportTablesToJson(c().tables);
      if (cliJson !== srvJson) {
        const cl = cliJson.split('\n');
        const sl = srvJson.split('\n');
        let idx = 0;
        while (idx < cl.length && idx < sl.length && cl[idx] === sl[idx]) idx++;
        fail('offline cache JSON export differs from server', [
          `first diff at line ${idx + 1} (client ${cliJson.length}B vs server ${srvJson.length}B):`,
          `  client: ${cl[idx] ?? '<EOF>'}`,
          `  server: ${sl[idx] ?? '<EOF>'}`,
        ]);
      }
      const reimp = importJsonToTables(cliJson);
      exportTablesToJson(reimp.tables);
    }
  } finally {
    idbFaults.abortNextWrites = 0;
    h.close();
  }
}

describe('Offline cached web client + sync-back-to-server fuzz', () => {
  const seedList = seeds();
  let bridge: PySyncBridge | null = null;

  afterAll(() => {
    bridge?.close();
  });

  it(`seeds ${seedList[0]}-${seedList[seedList.length - 1]}: offline bursts, reloads, faults, conflicts & full convergence`, async () => {
    bridge = new PySyncBridge();
    for (const s of seedList) {
      await runOfflineSyncSeed(bridge, s);
    }
  }, 3_600_000);
});
