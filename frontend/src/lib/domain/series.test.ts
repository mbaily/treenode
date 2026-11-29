import { execFileSync } from 'node:child_process';
import path from 'node:path';
import { describe, expect, it } from 'vitest';
import { canJumpToToday, nextInSeries, seriesNames, seriesUpToToday, type Ymd } from './series';

const REPO_ROOT = path.resolve(__dirname, '../../../..');

function pySeries(inputs: string[][]): (string | null)[] {
  const script = `
import json, sys
from treenode.core.series import next_in_series
print(json.dumps([next_in_series(n) for n in json.load(sys.stdin)]))
`;
  const out = execFileSync('uv', ['run', 'python', '-c', script], {
    cwd: REPO_ROOT,
    encoding: 'utf-8',
    input: JSON.stringify(inputs),
  });
  return JSON.parse(out.trim());
}

// Mirrors CASES in tests/test_series.py.
const CASES: [string[], string | null][] = [
  [['Todos 2026-11-28'], 'Todos 2026-11-29'],
  [['Todos 2026-12-31'], 'Todos 2027-01-01'],
  [['2028-02-28'], '2028-02-29'],
  [['Week 9'], 'Week 10'],
  [['Ch 09'], 'Ch 10'],
  [['Week 1', 'Week 3'], 'Week 5'],
  [['Item 1', 'Item 0'], null],
  [['2026-11-28', '2026-12-05'], '2026-12-12'],
  [['2026-01-31', '2026-03-31'], '2026-05-31'],
  [['2026-W53'], '2027-W01'],
  [['Q4 2026'], 'Q1 2027'],
  [['q4'], 'q1'],
  [['Dec 2026'], 'Jan 2027'],
  [['SEP'], 'OCT'],
  [['sat', 'mon'], 'wed'],
  [['23:30'], '00:30'],
  [['9:00', '9:15'], '9:30'],
  [['Plain'], null],
  [['Item 99999999999999999'], null],
  [['9999-12-31'], null],
  [['Ünïcode 7 ✓'], 'Ünïcode 8 ✓'],
  [[], null],
];

const TOKENS = [
  'Todos', 'Week', 'Ch', 'v1.', 'Q', 'q', 'Nov', 'november', 'SEP', 'Sept', 'May', 'Mon', 'friday',
  'SUN', '2026', '2026-', '2026-11-28', '2024-02-29', '2026-02-30', '0001-01-01', '2026-W01', '2026-W53',
  '2020-W53', 'Q4', '2026-Q1', '2026 Q3', '09:30', '9:05', '23:59', '24:00', '0', '07', '99', '-', ' ',
  ':', 'x', 'é', '✓', 'Monitor', 'Marchant', '1999-12-31', '12', '3',
];

function rng(seed: number) {
  return () => {
    seed = (seed * 1103515245 + 12345) % 2147483648;
    return seed / 2147483648;
  };
}

function randomName(r: () => number): string {
  const n = 1 + Math.floor(r() * 4);
  let s = '';
  for (let i = 0; i < n; i++) s += TOKENS[Math.floor(r() * TOKENS.length)] + (r() < 0.6 ? ' ' : '');
  return s.trim() || 'x';
}

/** A plausible second name: same text with a small numeric tweak. */
function neighbour(r: () => number, name: string): string {
  return name.replace(/[0-9]/g, (d) => (r() < 0.3 ? String((Number(d) + 1 + Math.floor(r() * 3)) % 10) : d));
}

describe('fill series parity with Python', () => {
  it('matches the shared expected cases', () => {
    for (const [names, want] of CASES) {
      expect(nextInSeries(names), JSON.stringify(names)).toBe(want);
    }
  });

  it('matches Python on the cases and on randomized names', () => {
    const r = rng(42);
    const inputs: string[][] = CASES.map(([n]) => n);
    for (let i = 0; i < 2000; i++) {
      const a = randomName(r);
      inputs.push(r() < 0.5 ? [a] : [neighbour(r, a), a]);
    }
    const py = pySeries(inputs);
    const mismatches = inputs
      .map((n, i) => ({ n, py: py[i], js: nextInSeries(n) }))
      .filter((x) => x.py !== x.js);
    expect(mismatches.slice(0, 10)).toEqual([]);
  });

  it('fill preview: offsets, today and up to today match Python', () => {
    const r = rng(7);
    type Q = { names: string[]; offset: number; count: number; today: Ymd | null };
    const qs: Q[] = [];
    const days: Ymd[] = [[2026, 11, 30], [2026, 1, 1], [2024, 2, 29], [2027, 12, 31], [2026, 6, 15]];
    const fixed = [['Journal 2026-11-25'], ['2026-11-01', '2026-11-08'], ['Mon'], ['sep'], ['Nov 2025'], ['Q1'],
      ['2026 Q2'], ['2026-W46'], ['Week 9'], ['09:00'], ['2026-01-31', '2026-02-28'], ['Plain']];
    for (const n of fixed) for (const d of days) qs.push({ names: n, offset: 0, count: 1, today: d });
    for (let i = 0; i < 1500; i++) {
      const a = randomName(r);
      qs.push({
        names: r() < 0.5 ? [a] : [neighbour(r, a), a],
        offset: Math.floor(r() * 7) - 2,
        count: 1 + Math.floor(r() * 4),
        today: r() < 0.5 ? null : days[Math.floor(r() * days.length)],
      });
    }
    const script = `
import json, sys
from treenode.core.series import can_jump_to_today, series_names, series_up_to_today
out = []
for q in json.load(sys.stdin):
    t = tuple(q["today"]) if q["today"] else None
    out.append([series_names(q["names"], q["offset"], q["count"], t),
                series_up_to_today(q["names"], t) if t else [],
                can_jump_to_today(q["names"])])
print(json.dumps(out))
`;
    const py = JSON.parse(
      execFileSync('uv', ['run', 'python', '-c', script], { cwd: REPO_ROOT, encoding: 'utf-8', input: JSON.stringify(qs) }).trim(),
    );
    const mismatches = qs
      .map((q, i) => ({
        q,
        py: py[i],
        js: [seriesNames(q.names, q.offset, q.count, q.today), q.today ? seriesUpToToday(q.names, q.today) : [], canJumpToToday(q.names)],
      }))
      .filter((x) => JSON.stringify(x.py) !== JSON.stringify(x.js));
    expect(mismatches.slice(0, 5)).toEqual([]);
    // a few known answers
    expect(seriesNames(['Journal 2026-11-25'], 0, 1, [2026, 11, 30])).toEqual(['Journal 2026-11-30']);
    expect(seriesUpToToday(['Journal 2026-11-27'], [2026, 11, 30])).toEqual([
      'Journal 2026-11-28', 'Journal 2026-11-29', 'Journal 2026-11-30']);
    expect(seriesUpToToday(['Mon'], [2026, 11, 30])).toEqual([]);
    expect(seriesNames(['Week 9'], 3, 2)).toEqual(['Week 12', 'Week 13']);
  });
});
