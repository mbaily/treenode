/**
 * Storage probe (debugging API): records every IndexedDB write the app makes
 * and summarises them by store / table, e.g. to see what one edit costs.
 *
 *   const probe = new StorageProbe().start();
 *   await client.toggleFieldValue(nodeId, defId);
 *   console.log(probe.format());   // commits, records and bytes per table
 *
 * Sizes are logical (JSON length of value + key), the same measure as the
 * --write-stats counter; physical flash writes are higher.
 */

import { addWriteObserver, type WriteEvent } from './idb';

export interface ProbeTarget {
  /** store, or `rows:<table>` for records in the rows store */
  target: string;
  puts: number;
  deletes: number;
  bytes: number;
}

export interface ProbeSummary {
  commits: number;
  aborts: number;
  puts: number;
  deletes: number;
  bytes: number;
  targets: ProbeTarget[];
}

function targetOf(ev: WriteEvent): string {
  if (ev.store === 'rows' && Array.isArray(ev.key)) return `rows:${String(ev.key[1])}`;
  if (ev.store === 'prefs' && typeof ev.key === 'string') return `prefs:${ev.key}`;
  return ev.store;
}

export class StorageProbe {
  events: WriteEvent[] = [];
  private stopFn: (() => void) | null = null;

  start(): this {
    if (!this.stopFn) this.stopFn = addWriteObserver((ev) => this.events.push(ev));
    return this;
  }

  stop(): this {
    this.stopFn?.();
    this.stopFn = null;
    return this;
  }

  reset(): this {
    this.events = [];
    return this;
  }

  summary(): ProbeSummary {
    const by = new Map<string, ProbeTarget>();
    const s: ProbeSummary = { commits: 0, aborts: 0, puts: 0, deletes: 0, bytes: 0, targets: [] };
    for (const ev of this.events) {
      if (ev.kind === 'commit') s.commits += 1;
      else if (ev.kind === 'abort') s.aborts += 1;
      else {
        const t = targetOf(ev);
        const e = by.get(t) ?? { target: t, puts: 0, deletes: 0, bytes: 0 };
        if (ev.kind === 'put') {
          e.puts += 1;
          s.puts += 1;
        } else {
          e.deletes += 1;
          s.deletes += 1;
        }
        e.bytes += ev.bytes;
        s.bytes += ev.bytes;
        by.set(t, e);
      }
    }
    s.targets = [...by.values()].sort((a, b) => b.bytes - a.bytes);
    return s;
  }

  /** Human-readable table of the summary. */
  format(): string {
    const s = this.summary();
    const lines = [
      `${s.bytes} bytes in ${s.puts} put(s) + ${s.deletes} delete(s), ${s.commits} commit(s)` +
        (s.aborts ? `, ${s.aborts} abort(s)` : ''),
    ];
    for (const t of s.targets) {
      lines.push(
        `  ${t.target.padEnd(24)} ${String(t.puts).padStart(4)} put ${String(t.deletes).padStart(4)} del ` +
          `${String(t.bytes).padStart(8)} bytes`,
      );
    }
    return lines.join('\n');
  }
}
