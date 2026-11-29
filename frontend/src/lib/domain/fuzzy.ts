/**
 * Optimal sparse-DP fuzzy path matching.
 * Exact port of `src/treenode/core/fuzzy.py`.
 */

import type { NodeIndex } from '../index';
import { pyCasefold, pyIsSpace, pyStrip } from './pystr';

export function fuzzyScore(needle: string, hay: string): number | null {
  // arrays of code points with Python's casefold/isspace, so positions, gaps
  // and lengths (hence scores and ranking) match the Python engine exactly
  const h = [...pyCasefold(hay)];
  const q = [...pyCasefold(needle)].filter((ch) => !pyIsSpace(ch));
  const m = q.length;
  if (m === 0) return -h.length * 0.02;
  const n = h.length;
  if (m > n) return null;

  const first = new Int32Array(m);
  let pos = 0;
  for (let k = 0; k < m; k++) {
    const i = h.indexOf(q[k], pos);
    if (i < 0) return null;
    first[k] = i;
    pos = i + 1;
  }

  const last = new Int32Array(m);
  let end = n;
  for (let k = m - 1; k >= 0; k--) {
    const i = h.lastIndexOf(q[k], end - 1);
    if (i < first[k]) return null;
    last[k] = i;
    end = i;
  }

  const baseStart = h.lastIndexOf('/') + 1;
  const charBonus = (idx: number): number => {
    let bonus = idx >= baseStart ? 4.0 : 0.0;
    if (idx === 0 || h[idx - 1] === '/') {
      bonus += 8.0;
    } else if (' -_.#(['.includes(h[idx - 1])) {
      bonus += 6.0;
    }
    return bonus;
  };

  let prev: [number, number][] = [];
  {
    const ch0 = q[0];
    let i = first[0];
    const lim = last[0];
    while (i <= lim) {
      const j = h.indexOf(ch0, i);
      if (j < 0 || j > lim) break;
      prev.push([j, charBonus(j)]);
      i = j + 1;
    }
  }

  for (let k = 1; k < m; k++) {
    const ch = q[k];
    const cur: [number, number][] = [];
    let i = first[k];
    const lim = last[k];
    while (i <= lim) {
      const j = h.indexOf(ch, i);
      if (j < 0 || j > lim) break;
      const cb = charBonus(j);
      let best = -Infinity;
      for (const [p, ps] of prev) {
        if (p >= j) break;
        const step = j === p + 1 ? 10.0 : -Math.min(j - p - 1, 12) * 0.5;
        const cand = ps + step + cb;
        if (cand > best) best = cand;
      }
      if (best > -Infinity) {
        cur.push([j, best]);
      }
      i = j + 1;
    }
    if (cur.length === 0) return null;
    prev = cur;
  }

  let maxSc = -Infinity;
  for (const [, sc] of prev) {
    if (sc > maxSc) maxSc = sc;
  }
  return maxSc - n * 0.02;
}

export function fuzzySearchNodes(
  idx: NodeIndex,
  query: string,
  opts?: { exclude?: Set<number>; root?: number | null },
): number[] {
  const q = pyStrip(query);
  if (!q) return [];
  const excl = opts?.exclude ?? new Set<number>();
  const root = opts?.root ?? null;
  const paths = new Map<number | null, string>([[null, '']]);
  if (root !== null) {
    paths.set(root, idx.path(root));
  }
  const scored: [number, number][] = [];
  for (const nid of idx.walk(root)) {
    const e = idx.get(nid)!;
    const parent = paths.get(e.parent_id) ?? '';
    const p = parent ? `${parent}/${e.name}` : e.name;
    paths.set(nid, p);
    if (excl.has(nid)) continue;
    const sc = fuzzyScore(q, p);
    if (sc !== null) {
      scored.push([sc, nid]);
    }
  }
  scored.sort((a, b) => b[0] - a[0]);
  return scored.map(([, nid]) => nid);
}
