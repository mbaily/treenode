/**
 * Randomized storage + sync test (seeded random walk) against a real server.
 *
 *   npm run headless -- --url http://127.0.0.1:3109 --mount w --json scripts/scenarios/fuzz.ts --seed 7 --steps 300
 *
 * Mixes random client commands with edits from another device (raw pushes
 * with a different client id), app reloads (sometimes dropping a pending
 * write-behind save, like a tab closed early), offline periods, network
 * faults (dropped requests, 503s, a push whose reply is lost) and aborted
 * IndexedDB saves. Invariants checked as it goes:
 *  - after a save, IndexedDB equals memory (verifyStorage);
 *  - after a reload, the reopened tables equal the tables before it;
 *  - when synced (online, nothing queued), the client's tables equal the server's.
 * Throws with the seed and step on the first violation (rerun with --seed).
 */

import type { TreenodeClient } from '../../src/lib/client';
import type { Headless } from '../../src/lib/headless';
import { exportCsv, exportMarkdown, exportOpml } from '../../src/lib/domain/io_formats';
import { exportSubtreeText } from '../../src/lib/domain/ops';
import { seriesNames, seriesUpToToday } from '../../src/lib/domain/series';
import { render as renderSubtreeDoc } from '../../src/lib/domain/subtreedoc';
import { idbFaults } from '../../src/lib/idb';
import { exportTablesToJson, importJsonToTables } from '../../src/lib/json_io';
import { diffTables, verifyStorage } from '../../src/lib/storage_verify';
import type { DbTables } from '../../src/lib/types';

type Ctx = { h: Headless; arg: (name: string, dflt?: string) => string | undefined; log: (...a: unknown[]) => void };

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

/** Tables the client and the server must agree on once synced. */
const SYNCED: (keyof DbTables)[] = [
  'type', 'type_default_tag', 'node', 'node_tag', 'field_def', 'field_value', 'bookmark', 'saved_search',
];

function pickTables(t: DbTables): DbTables {
  const out = { ...t };
  for (const k of Object.keys(out) as (keyof DbTables)[]) if (!SYNCED.includes(k)) (out[k] as unknown[]) = [];
  return out;
}

export default async function ({ h, arg, log }: Ctx) {
  const seed = Number(arg('seed', '1'));
  const steps = Number(arg('steps', '200'));
  const rnd = mulberry32(seed);
  const pick = <T>(xs: T[]): T => xs[Math.floor(rnd() * xs.length)];
  const c = (): TreenodeClient => h.client;
  const counts: Record<string, number> = {};
  let step = 0;
  let action = 'setup';

  const trace: string[] = [];
  const fail = (what: string, details: string[]): never => {
    throw new Error(
      `fuzz seed ${seed} step ${step} (${action}): ${what}\n  ${details.join('\n  ')}` +
        `\n  last steps:\n    ${trace.slice(-25).join('\n    ')}`,
    );
  };
  const serverTables = async (): Promise<DbTables> => {
    const r = await fetch(`${c().engine.apiBase}/api/sync/full`, { headers: { Accept: 'application/json' } });
    return ((await r.json()) as { tables: DbTables }).tables;
  };
  const checkStorage = async () => {
    const d = await verifyStorage(c().engine);
    if (d.length) fail('IndexedDB differs from memory', d);
  };
  const checkSynced = async () => {
    h.net.offline = false;
    await h.settle();
    // one more clean pull for other-device edits; armed network faults may fail
    // a few attempts (a 503 or dropped request leaves the pull undone)
    for (let i = 0; i < 10; i++) {
      await c().engine.syncNow();
      if (c().engine.status === 'idle' && !c().engine.outbox.length) break;
    }
    await c().engine.flush();
    if (c().engine.outbox.length) fail('outbox not empty after settling', [JSON.stringify(c().engine.outbox)]);
    const d = diffTables(pickTables(c().tables), pickTables(await serverTables()), ['client', 'server']);
    if (d.length) fail('client differs from server', d);
    await checkStorage();
  };
  const liveIds = () => c().tables.node.filter((n) => c().index.isLive(n.id)).map((n) => n.id);
  const someNode = () => {
    const ids = liveIds();
    return ids.length ? pick(ids) : null;
  };
  const words = ['Todos 2026-11-28', 'Week 3', 'Groceries', 'Plan', 'Q4 2026', 'Notes', 'Mon', 'Idea #fuzz'];
  // awkward text: both engines must parse it the same (tags, bullets, whitespace)
  const odd = ['- dash', '* star', '+ plus', '1. one', '\\- esc', '#tag', '#a/b', 'x\u00a0#nb', '\u0085#nel',
    '\ufeff#bom', 'tab\tin', '日本 #日本', '@@@ x', '[[Plan]]', '<&>', 'a,"b"', '#-', '#9', 'q\u2028r'];
  const oddText = (n: number) => Array.from({ length: 1 + Math.floor(rnd() * n) }, () => pick(odd.concat(words))).join(' ');
  const oddNotes = () => Array.from({ length: 1 + Math.floor(rnd() * 4) }, () => (rnd() < 0.4 ? '  ' : '') + oddText(3)).join('\n');
  const mangle = (text: string) => {
    const cs = [...text];
    for (let i = 0, n = 1 + Math.floor(rnd() * 5); i < n && cs.length; i++) {
      const at = Math.floor(rnd() * cs.length);
      if (rnd() < 0.5) cs.splice(at, 1 + Math.floor(rnd() * 8));
      else cs.splice(at, 0, pick(['\n', '  ', '- ', '"', ',', '\t', '#x ', '@@@ ', '<', '\r\n']));
    }
    return cs.join('');
  };

  // setup: a type with checkboxes ('Done' + 'completed' with cancelled) and a date field
  const typeId = c().resolveId('type', await c().createType(`FuzzTodo${seed}`, 1));
  await h.settle();
  await c().addFieldDef('type', c().resolveId('type', typeId), 'Done', 'checkbox', { default_value: 'false' });
  await c().addFieldDef('type', c().resolveId('type', typeId), 'completed', 'checkbox', { default_value: 'false', allow_cancelled: true });
  await c().addFieldDef('type', c().resolveId('type', typeId), 'Due', 'date');
  await checkSynced();
  const tid = () => c().resolveId('type', typeId);
  const defOf = (name: string) => c().tables.field_def.find((d) => d.owner_kind === 'type' && d.owner_id === tid() && d.name === name)?.id;

  type Act = [string, number, () => Promise<unknown>];
  const actions: Act[] = [
    ['create', 8, () => c().createNode(`${pick(words)} ${Math.floor(rnd() * 100)}`, { parentId: rnd() < 0.5 ? someNode() : null, typeId: rnd() < 0.5 ? tid() : null })],
    ['rename', 5, async () => { const n = someNode(); if (n) await c().renameNode(n, `${pick(words)} r${Math.floor(rnd() * 100)}`); }],
    ['notes', 3, async () => { const n = someNode(); if (n) await c().setNotes(n, rnd() < 0.3 ? 'Long notes line #tag\n'.repeat(200) : `short ${rnd()}`); }],
    ['tags', 2, async () => { const n = someNode(); if (n) await c().setManualTags(n, rnd() < 0.5 ? ['home', `t${Math.floor(rnd() * 5)}`] : []); }],
    ['toggle', 6, async () => {
      const d = defOf(rnd() < 0.5 ? 'Done' : 'completed');
      const n = pick(c().tables.node.filter((x) => c().index.isLive(x.id) && x.type_id === tid()).map((x) => x.id).concat([-999]));
      if (d && n !== -999) await c().toggleFieldValue(n, d);
    }],
    ['date', 2, async () => {
      const d = defOf('Due');
      const n = pick(c().tables.node.filter((x) => c().index.isLive(x.id) && x.type_id === tid()).map((x) => x.id).concat([-999]));
      if (d && n !== -999) await (rnd() < 0.8 ? c().setFieldValue(n, d, `2026-12-${String(1 + Math.floor(rnd() * 28)).padStart(2, '0')}`) : c().clearFieldValue(n, d));
    }],
    ['move', 3, async () => { const a = someNode(); const b = rnd() < 0.3 ? null : someNode(); if (a) await c().moveNodes([a], b); }],
    ['shift', 2, async () => { const n = someNode(); if (n) await c().shiftNodes([n], rnd() < 0.5 ? -1 : 1); }],
    ['indent', 2, async () => { const n = someNode(); if (n) await (rnd() < 0.5 ? c().indentNodes([n]) : c().outdentNodes([n])); }],
    ['clone', 1, async () => { const n = someNode(); if (n) { const e = c().index.get(n)!; await c().cloneNodes([n], e.parent_id, e.position + 1, rnd() < 0.5); } }],
    ['fill', 2, async () => { const n = someNode(); if (n) await c().fillSeries([n]); }],
    // the Fill… preview: stepped, ×N, from today, up to today, and carry-over uncompleted (node.fill_series)
    ['fill-preview', 3, async () => {
      const n = someNode();
      if (!n) return;
      const last = c().index.get(n)!.name;
      const base = rnd() < 0.5 ? last : `Day 2026-11-${String(1 + Math.floor(rnd() * 28)).padStart(2, '0')}`;
      if (base !== last) await c().renameNode(n, base);
      const today: [number, number, number] = [2026, 12, 1 + Math.floor(rnd() * 5)];
      const r = rnd();
      const names = r < 0.4 ? seriesNames([base], 1 + Math.floor(rnd() * 3), 1 + Math.floor(rnd() * 3))
        : r < 0.7 ? seriesNames([base], Math.floor(rnd() * 3) - 1, 1 + Math.floor(rnd() * 2), today)
          : seriesUpToToday([base], today).slice(0, 12);
      if (names && names.length) await c().fillSeriesNames([n], names, { carryUncompleted: rnd() < 0.65 });
    }],
    ['favourite', 2, async () => {
      const id = someNode();
      if (id !== null) {
        const node = c().tables.node.find((row) => row.id === id)!;
        await c().setNodeFavourite(id, !node.favourite);
      }
    }],
    ['trash', 2, async () => { const n = someNode(); if (n) await c().trashNodes([n]); }],
    ['restore', 1, async () => {
      const t = c().tables.node.filter((n) => n.deleted_at !== null && n.branch_id === null && n.position === -1 && n.orig_parent_id !== undefined);
      const roots = t.filter((n) => !t.some((p) => p.id === n.parent_id));
      if (roots.length) await c().restoreNodes([pick(roots).id]);
    }],
    ['sort', 1, () => c().sortChildren(rnd() < 0.5 ? null : someNode(), pick(['name', 'created']), rnd() < 0.5)],
    ['paste', 1, () => c().pasteOutline('Pasted A\n  Pasted A1\nPasted B', rnd() < 0.5 ? null : someNode())],
    ['odd-rename', 2, async () => { const n = someNode(); if (n) await c().renameNode(n, oddText(3)); }],
    ['odd-notes', 2, async () => { const n = someNode(); if (n) await c().setNotes(n, oddNotes()); }],
    ['odd-paste', 1, async () => {
      const lines = Array.from({ length: 1 + Math.floor(rnd() * 5) }, () => pick(['', '  ', '\t', '    ']) + oddText(2));
      await c().pasteOutline(lines.join(pick(['\n', '\r\n'])), rnd() < 0.5 ? null : someNode());
    }],
    ['import', 2, async () => {
      // re-import part of the tree in another format, sometimes damaged
      const n = someNode();
      if (!n) return;
      const fmt = pick(['md', 'opml', 'csv', 'txt'] as const);
      const t = c().tables, ix = c().index;
      let text = fmt === 'md' ? exportMarkdown(t, ix, [n]) : fmt === 'opml' ? exportOpml(t, ix, [n]) : fmt === 'csv' ? exportCsv(t, ix, [n]) : exportSubtreeText(ix, [n]);
      if (rnd() < 0.5) text = mangle(text);
      const parent = rnd() < 0.5 ? null : someNode();
      await (fmt === 'txt' ? c().pasteOutline(text, parent) : c().importText(fmt, text, parent));
    }],
    ['subtree-doc', 2, async () => {
      const n = someNode();
      if (!n) return;
      const base = renderSubtreeDoc({ tables: c().tables, index: c().index }, n);
      const lines = base.split('\n');
      for (let i = 0; i < lines.length; i++) {
        if (lines[i].startsWith('@@@ ') && rnd() < 0.3) lines[i] = lines[i].replace(/\] .*$/, `] ${oddText(2)}`);
        else if (lines[i] === '' && rnd() < 0.2) lines.splice(i, 0, oddText(3));
        else if (lines[i].startsWith('@@@ ') && rnd() < 0.15) {
          const ind = /^@@@ ( *)/.exec(lines[i])![1];
          lines.splice(i + 1, 0, `@@@ ${ind}  new ${oddText(1)}`, oddNotes(), '');
        }
      }
      await c().editSubtree(n, rnd() < 0.2 ? mangle(lines.join('\n')) : lines.join('\n'), base);
    }],
    ['odd-tags', 1, async () => { const n = someNode(); if (n) await c().setManualTags(n, [oddText(1), pick(['x', 'a/b', '日本'])]); }],
    ['rename-tag', 1, () => c().renameTag(pick(['fuzz', 'home', 'tag', 'a/b', 'x']), pick(['fuzz2', 'home', 'a/c', 'z']), rnd() < 0.5)],
    ['retype', 1, async () => { const n = someNode(); if (n) await c().changeNodeType([n], rnd() < 0.5 ? tid() : 1); }],
    ['adhoc-field', 1, async () => {
      const n = someNode();
      if (!n) return;
      const kind = pick(['string', 'integer', 'text', 'date', 'checkbox', 'currency'] as const);
      const id = c().resolveId('field_def', await c().addFieldDef('node', n, `f${Math.floor(rnd() * 3)}`, kind));
      await c().setFieldValue(n, id, pick(['3', '2026-01-02', 'yes', oddText(2), '4.5 USD', '-1']));
    }],
    ['purge', 1, async () => {
      const t = c().tables.node.filter((x) => x.deleted_at !== null && x.branch_id === null && !c().tables.node.some((p) => p.id === x.parent_id && p.deleted_at !== null));
      if (t.length) await (rnd() < 0.2 ? c().emptyTrash() : c().purgeNodes([pick(t).id]));
    }],
    ['bookmark', 1, async () => { const n = someNode(); if (n) await c().setBookmark(n); }],
    ['search', 1, () => c().saveSearch(`s${Math.floor(rnd() * 1000)}`, '#fuzz')],
    ['undo', 2, () => c().undo()],
    ['redo', 1, () => c().redo()],
    ['other-device', 4, async () => {
      // another device edits through the server directly
      const ids = c().tables.node.filter((n) => n.id > 0 && c().index.isLive(n.id)).map((n) => n.id);
      const todoIds = c().tables.node.filter((n) => n.id > 0 && c().index.isLive(n.id) && n.type_id === tid()).map((n) => n.id);
      const compDef = defOf('completed');
      const r = rnd();
      const op = r < 0.35 && todoIds.length && compDef
        ? { type: 'field_value.set', payload: { node_id: pick(todoIds), def_id: compDef, value: pick([true, false, 'cancelled']) } }
        : r < 0.7 && ids.length
          ? { type: 'node.rename', payload: { node_id: pick(ids), name: `other ${Math.floor(rnd() * 100)}` } }
          : { type: 'node.create', payload: { temp_id: -1, name: `from other ${Math.floor(rnd() * 100)}` } };
      await fetch(`${c().engine.apiBase}/api/sync/push`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json', Accept: 'application/json', 'X-Requested-With': 'treenode' },
        body: JSON.stringify({ client_id: 'fuzz-other-device', ops: [{ op_id: `o${seed}-${step}`, ts: new Date().toISOString(), ...op }] }),
      });
    }],
    ['sync', 3, () => c().engine.syncNow()],
    ['reopen', 2, async () => {
      const before = JSON.parse(JSON.stringify(c().tables)) as DbTables;
      await h.reopen();
      const d = diffTables(before, c().tables, ['before', 'after']); // row order may differ; rows may not
      if (d.length) fail('reopened tables differ', d);
    }],
    ['reopen-drop-save', 1, async () => {
      // tab closed before a deferred save: only allowed when nothing is queued
      // (the server has every edit), so after a sync nothing may be lost
      await h.reopen({ save: false });
      await checkSynced();
    }],
    ['offline', 2, async () => { h.net.offline = !h.net.offline; }],
    ['net-fault', 2, async () => {
      const f = pick(['failNext', 'serverErrorNext', 'pushLostReply'] as const);
      h.net[f] += 1;
    }],
    ['idb-abort', 1, async () => {
      idbFaults.abortNextWrites = 1;
      const n = someNode();
      if (n) await c().renameNode(n, `abort ${step}`).catch(() => {});
      idbFaults.abortNextWrites = 0;
      // the failed save is retried by the next save
      await c().engine.schedulePersist();
      await c().engine.flush();
    }],
    ['check', 3, checkSynced],
  ];
  const total = actions.reduce((s, a) => s + a[1], 0);

  for (step = 1; step <= steps; step++) {
    let r = rnd() * total;
    const act = actions.find((a) => (r -= a[1]) < 0) ?? actions[0];
    action = act[0];
    counts[action] = (counts[action] ?? 0) + 1;
    let note = '';
    try {
      await act[2]();
    } catch (e) {
      const msg = e instanceof Error ? e.message : String(e);
      if (msg.startsWith('fuzz seed')) throw e;
      note = ` rejected: ${msg.slice(0, 60)}`;
      counts['rejected'] = (counts['rejected'] ?? 0) + 1; // validation errors are fine; state is rolled back
    }
    const e = c().engine;
    trace.push(
      `${step} ${action}${note} | outbox ${e.outbox.map((o) => o.type).join(',') || '-'} status ${e.status}` +
        `${h.net.offline ? ' OFFLINE' : ''}${h.net.failNext || h.net.serverErrorNext || h.net.pushLostReply ? ' net-fault-armed' : ''}` +
        ` seq ${e.meta.seq} conflicts ${e.conflicts.length}`,
    );
    if (idbFaults.abortNextWrites === 0) await checkStorage();
  }
  action = 'final';
  await checkSynced();
  // Verify offline cache JSON full-fidelity export matches server /api/export/json byte-for-byte
  const srvJsonResp = await fetch(`${c().engine.apiBase}/api/export/json`, { headers: { Accept: 'application/json' } });
  if (!srvJsonResp.ok) fail('server /api/export/json failed', [String(srvJsonResp.status)]);
  const srvJson = await srvJsonResp.text();
  const cliJson = exportTablesToJson(c().tables);
  if (cliJson !== srvJson) {
    fail('offline cache JSON export differs from server /api/export/json', [
      `client (${cliJson.length}B): ${cliJson.slice(0, 400)}`,
      `server (${srvJson.length}B): ${srvJson.slice(0, 400)}`,
    ]);
  }
  // Verify browser re-import of the JSON export succeeds cleanly
  const reimp = importJsonToTables(cliJson);
  exportTablesToJson(reimp.tables);
  log(`fuzz seed ${seed}: ${steps} steps ok`, JSON.stringify(counts));
  return { seed, steps, counts, nodes: liveIds().length };
}
