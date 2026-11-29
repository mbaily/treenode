/**
 * Fill series: continue a pattern in node names, like a spreadsheet fill.
 * Exact port of `src/treenode/core/series.py` (see that module for the
 * recognised patterns and the stepping rules; series.test.ts checks parity).
 */

export const MONTHS = [
  'January', 'February', 'March', 'April', 'May', 'June', 'July',
  'August', 'September', 'October', 'November', 'December',
];
export const WEEKDAYS = ['Monday', 'Tuesday', 'Wednesday', 'Thursday', 'Friday', 'Saturday', 'Sunday'];

const W = '(?<![A-Za-z0-9])';
const WE = '(?![A-Za-z0-9])';
const MONTH_ALT = [...MONTHS, 'Sept', ...MONTHS.filter((m) => m.length > 3).map((m) => m.slice(0, 3))].join('|');
const DAY_ALT = [...WEEKDAYS, ...WEEKDAYS.map((d) => d.slice(0, 3))].join('|');

type Kind = 'date' | 'week' | 'quarter_yq' | 'quarter_qy' | 'month' | 'weekday' | 'time' | 'int';

const PATTERNS: [Kind, string, string][] = [
  ['date', '(?<![0-9])([0-9]{4})-([0-9]{2})-([0-9]{2})(?![0-9])', ''],
  ['week', '(?<![0-9])([0-9]{4})-W([0-9]{2})(?![0-9])', ''],
  ['quarter_yq', '(?<![0-9])([0-9]{4})([- ])([Qq])([1-4])' + WE, ''],
  ['quarter_qy', W + '([Qq])([1-4])(?: ([0-9]{4})(?![0-9]))?' + WE, ''],
  ['month', W + '(' + MONTH_ALT + ')' + WE + '(?: ([0-9]{4})(?![0-9]))?', 'i'],
  ['weekday', W + '(' + DAY_ALT + ')' + WE, 'i'],
  ['time', '(?<![0-9:])([01]?[0-9]|2[0-3]):([0-5][0-9])(?![0-9:])', ''],
  ['int', '[0-9]+', ''],
];
const PRIORITY = new Map<Kind, number>(PATTERNS.map(([k], i) => [k, i]));
const FIND = new Map<Kind, RegExp>(PATTERNS.map(([k, src, f]) => [k, new RegExp(src, f + 'g')]));
const FULL = new Map<Kind, RegExp>(PATTERNS.map(([k, src, f]) => [k, new RegExp('^(?:' + src + ')$', f)]));
const MODULUS: Partial<Record<Kind, number>> = { quarter_qy: 4, month: 12, weekday: 7, time: 1440 };

interface Slot {
  kind: Kind;
  start: number;
  end: number;
  text: string;
}

type Step = number | ['day' | 'month', number];

const fdiv = (a: number, b: number) => Math.floor(a / b);
const mod = (a: number, b: number) => ((a % b) + b) % b;
const pad = (n: number, w: number) => String(n).padStart(w, '0');

// ---- calendar arithmetic (proleptic Gregorian) -------------------------------

function isLeap(y: number): boolean {
  return y % 4 === 0 && (y % 100 !== 0 || y % 400 === 0);
}

function monthLen(y: number, m: number): number {
  return [31, isLeap(y) ? 29 : 28, 31, 30, 31, 30, 31, 31, 30, 31, 30, 31][m - 1];
}

function daysFromCivil(y: number, m: number, d: number): number {
  y -= m <= 2 ? 1 : 0;
  const era = fdiv(y >= 0 ? y : y - 399, 400);
  const yoe = y - era * 400;
  const doy = fdiv(153 * (m + (m > 2 ? -3 : 9)) + 2, 5) + d - 1;
  const doe = yoe * 365 + fdiv(yoe, 4) - fdiv(yoe, 100) + doy;
  return era * 146097 + doe - 719468;
}

function civilFromDays(z: number): [number, number, number] {
  z += 719468;
  const era = fdiv(z >= 0 ? z : z - 146096, 146097);
  const doe = z - era * 146097;
  const yoe = fdiv(doe - fdiv(doe, 1460) + fdiv(doe, 36524) - fdiv(doe, 146096), 365);
  const y = yoe + era * 400;
  const doy = doe - (365 * yoe + fdiv(yoe, 4) - fdiv(yoe, 100));
  const mp = fdiv(5 * doy + 2, 153);
  const d = doy - fdiv(153 * mp + 2, 5) + 1;
  const m = mp + (mp < 10 ? 3 : -9);
  return [y + (m <= 2 ? 1 : 0), m, d];
}

function weekday(days: number): number {
  return mod(days + 3, 7);
}

function isoWeekMonday(y: number, w: number): number {
  const jan4 = daysFromCivil(y, 1, 4);
  return jan4 - weekday(jan4) + (w - 1) * 7;
}

function isoWeekOf(days: number): [number, number] {
  const thursday = days + 3 - weekday(days);
  const y = civilFromDays(thursday)[0];
  return [y, fdiv(thursday - daysFromCivil(y, 1, 1), 7) + 1];
}

// ---- slot parsing --------------------------------------------------------------

function isUpper(s: string): boolean {
  return s === s.toUpperCase() && s !== s.toLowerCase();
}

function isLower(s: string): boolean {
  return s === s.toLowerCase() && s !== s.toUpperCase();
}

function matchCase(word: string, like: string): string {
  if (isUpper(like) && like.length > 1) return word.toUpperCase();
  if (isLower(like)) return word.toLowerCase();
  return word;
}

function nameIndex(word: string, names: string[]): number {
  const w = word.toLowerCase();
  const i = names.findIndex((n) => n.toLowerCase() === w || n.slice(0, 3).toLowerCase() === w.slice(0, 3));
  if (i < 0) throw new Error(word);
  return i;
}

function isFull(word: string, names: string[]): boolean {
  return names.some((n) => n.toLowerCase() === word.toLowerCase()) && word.length > 3;
}

/** [ordinal, absolute] for a matched slot, or null when it is not valid. */
function value(kind: Kind, m: RegExpMatchArray): [number, boolean] | null {
  const g = m.slice(1);
  if (kind === 'date') {
    const [y, mo, d] = [Number(g[0]), Number(g[1]), Number(g[2])];
    if (!(mo >= 1 && mo <= 12 && d >= 1 && d <= monthLen(y, mo))) return null;
    return [daysFromCivil(y, mo, d), true];
  }
  if (kind === 'week') {
    const [y, w] = [Number(g[0]), Number(g[1])];
    if (w < 1 || w > 53) return null;
    const [iy, iw] = isoWeekOf(isoWeekMonday(y, w));
    if (iy !== y || iw !== w) return null;
    return [fdiv(isoWeekMonday(y, w), 7), true];
  }
  if (kind === 'quarter_yq') return [Number(g[0]) * 4 + Number(g[3]) - 1, true];
  if (kind === 'quarter_qy') {
    const q = Number(g[1]) - 1;
    return g[2] ? [Number(g[2]) * 4 + q, true] : [q, false];
  }
  if (kind === 'month') {
    const mo = nameIndex(g[0], MONTHS);
    return g[1] ? [Number(g[1]) * 12 + mo, true] : [mo, false];
  }
  if (kind === 'weekday') return [nameIndex(g[0], WEEKDAYS), false];
  if (kind === 'time') return [Number(g[0]) * 60 + Number(g[1]), false];
  if (m[0].length > 15) return null;
  return [Number(m[0]), true];
}

function slots(name: string): Slot[] {
  const found: Slot[] = [];
  for (const [kind] of PATTERNS) {
    for (const m of name.matchAll(FIND.get(kind)!)) {
      if (value(kind, m) !== null) {
        found.push({ kind, start: m.index!, end: m.index! + m[0].length, text: m[0] });
      }
    }
  }
  const keep = found.filter(
    (s, i) =>
      !found.some(
        (o, j) => j !== i && o.start <= s.start && s.end <= o.end && o.end - o.start > s.end - s.start,
      ),
  );
  keep.sort((a, b) => b.end - a.end || a.start - b.start || PRIORITY.get(a.kind)! - PRIORITY.get(b.kind)!);
  const out: Slot[] = [];
  for (const s of keep) {
    if (!out.some((o) => o.start === s.start && o.end === s.end)) out.push(s);
  }
  return out;
}

function parse(kind: Kind, text: string): [number, boolean] | null {
  const m = text.match(FULL.get(kind)!);
  return m ? value(kind, m) : null;
}

// ---- stepping ------------------------------------------------------------------

function dateStep(prev: string, last: string): Step | null {
  const a = prev.match(FULL.get('date')!)!;
  const b = last.match(FULL.get('date')!)!;
  const [ay, am, ad] = [Number(a[1]), Number(a[2]), Number(a[3])];
  const [by, bm, bd] = [Number(b[1]), Number(b[2]), Number(b[3])];
  if (ad === bd && (ay !== by || am !== bm)) return ['month', by * 12 + bm - (ay * 12 + am)];
  const n = daysFromCivil(by, bm, bd) - daysFromCivil(ay, am, ad);
  return n ? ['day', n] : null;
}

function stepBetween(slot: Slot, prevText: string): Step | null {
  const pv = parse(slot.kind, prevText);
  const lv = parse(slot.kind, slot.text);
  if (pv === null || lv === null || pv[1] !== lv[1]) return null;
  if (slot.kind === 'date') return dateStep(prevText, slot.text);
  let n = lv[0] - pv[0];
  const md = MODULUS[slot.kind];
  if (md !== undefined && !lv[1]) n = mod(n, md);
  return n || null;
}

function advance(slot: Slot, step: Step): string | null {
  const m = slot.text.match(FULL.get(slot.kind)!)!;
  const g = m.slice(1);
  const k = slot.kind;
  if (k === 'date') {
    let [y, mo, d] = [Number(g[0]), Number(g[1]), Number(g[2])];
    const [unit, n] = typeof step === 'number' ? (['day', step] as const) : step;
    if (unit === 'month') {
      const t = y * 12 + (mo - 1) + n;
      y = fdiv(t, 12);
      mo = mod(t, 12) + 1;
      d = Math.min(d, monthLen(y, mo));
    } else {
      [y, mo, d] = civilFromDays(daysFromCivil(y, mo, d) + n);
    }
    if (y < 1 || y > 9999) return null;
    return `${pad(y, 4)}-${pad(mo, 2)}-${pad(d, 2)}`;
  }
  const n = step as number;
  const yearOk = (y: number) => y >= 1 && y <= 9999;
  if (k === 'week') {
    const [y, w] = isoWeekOf(isoWeekMonday(Number(g[0]), Number(g[1])) + 7 * n);
    return yearOk(y) ? `${pad(y, 4)}-W${pad(w, 2)}` : null;
  }
  if (k === 'quarter_yq') {
    const t = Number(g[0]) * 4 + Number(g[3]) - 1 + n;
    return yearOk(fdiv(t, 4)) ? `${pad(fdiv(t, 4), 4)}${g[1]}${g[2]}${mod(t, 4) + 1}` : null;
  }
  if (k === 'quarter_qy') {
    if (g[2]) {
      const t = Number(g[2]) * 4 + Number(g[1]) - 1 + n;
      return yearOk(fdiv(t, 4)) ? `${g[0]}${mod(t, 4) + 1} ${pad(fdiv(t, 4), 4)}` : null;
    }
    return `${g[0]}${mod(Number(g[1]) - 1 + n, 4) + 1}`;
  }
  if (k === 'month') {
    const mo = nameIndex(g[0], MONTHS);
    let nm: string;
    let year = '';
    if (g[1]) {
      const t = Number(g[1]) * 12 + mo + n;
      if (!yearOk(fdiv(t, 12))) return null;
      nm = MONTHS[mod(t, 12)];
      year = ` ${pad(fdiv(t, 12), 4)}`;
    } else {
      nm = MONTHS[mod(mo + n, 12)];
    }
    const word = isFull(g[0], MONTHS) ? nm : nm.slice(0, 3);
    return matchCase(word, g[0]) + year;
  }
  if (k === 'weekday') {
    const nm = WEEKDAYS[mod(nameIndex(g[0], WEEKDAYS) + n, 7)];
    return matchCase(isFull(g[0], WEEKDAYS) ? nm : nm.slice(0, 3), g[0]);
  }
  if (k === 'time') {
    const t = mod(Number(g[0]) * 60 + Number(g[1]) + n, 1440);
    return `${pad(fdiv(t, 60), g[0].length)}:${pad(t % 60, 2)}`;
  }
  const v = Number(slot.text) + n;
  if (v < 0) return null;
  const width = slot.text.startsWith('0') && slot.text.length > 1 ? slot.text.length : 0;
  return pad(v, width);
}

const DEFAULT_STEP: Partial<Record<Kind, number>> = { time: 60 };

/** Kinds that name a calendar period, so "today" means something for them. */
const CALENDAR = new Set<Kind>(['date', 'week', 'quarter_yq', 'quarter_qy', 'month', 'weekday']);
/** Names one fill may create. */
export const MAX_FILL = 400;

/** A local calendar day: [year, month 1-12, day]. */
export type Ymd = [number, number, number];

interface Plan {
  last: string;
  slot: Slot;
  step: Step;
}

/** The slot and step continuing names (tree order), or null. */
function planSeries(names: string[]): Plan | null {
  if (names.length === 0) return null;
  const last = names[names.length - 1];
  const cands = slots(last);
  if (cands.length === 0) return null;
  let chosen: Slot | null = null;
  let step: Step | null = null;
  if (names.length >= 2) {
    const prev = names[names.length - 2];
    for (const s of cands) {
      const pre = last.slice(0, s.start);
      const suf = last.slice(s.end);
      if (prev.length < pre.length + suf.length || !prev.startsWith(pre) || !prev.endsWith(suf)) continue;
      const st = stepBetween(s, prev.slice(pre.length, prev.length - suf.length));
      if (st !== null) {
        chosen = s;
        step = st;
        break;
      }
    }
  }
  if (chosen === null) {
    chosen = cands[0];
    step = DEFAULT_STEP[chosen.kind] ?? 1;
  }
  return { last, slot: chosen, step: step! };
}

const times = (step: Step, k: number): Step => (typeof step === 'number' ? step * k : [step[0], step[1] * k]);

function withSlot(plan: Plan, text: string): string {
  return plan.last.slice(0, plan.slot.start) + text + plan.last.slice(plan.slot.end);
}

/** The name k steps from `slot` (k = 0: slot itself). */
function at(plan: Plan, slot: Slot, k: number): string | null {
  if (k === 0) return withSlot(plan, slot.text);
  const next = advance(slot, times(plan.step, k));
  return next === null ? null : withSlot(plan, next);
}

/** slot's text for the period containing today, in slot's own style. */
function todayText(slot: Slot, today: Ymd): string | null {
  const [y, mo, d] = today;
  const g = slot.text.match(FULL.get(slot.kind)!)!.slice(1);
  const days = daysFromCivil(y, mo, d);
  const k = slot.kind;
  if (k === 'date') return `${pad(y, 4)}-${pad(mo, 2)}-${pad(d, 2)}`;
  if (k === 'week') {
    const [wy, w] = isoWeekOf(days);
    return `${pad(wy, 4)}-W${pad(w, 2)}`;
  }
  const q = fdiv(mo - 1, 3) + 1;
  if (k === 'quarter_yq') return `${pad(y, 4)}${g[1]}${g[2]}${q}`;
  if (k === 'quarter_qy') return g[2] ? `${g[0]}${q} ${pad(y, 4)}` : `${g[0]}${q}`;
  if (k === 'month') {
    const nm = MONTHS[mo - 1];
    const word = matchCase(isFull(g[0], MONTHS) ? nm : nm.slice(0, 3), g[0]);
    return g[1] ? `${word} ${pad(y, 4)}` : word;
  }
  if (k === 'weekday') {
    const nm = WEEKDAYS[weekday(days)];
    return matchCase(isFull(g[0], WEEKDAYS) ? nm : nm.slice(0, 3), g[0]);
  }
  return null;
}

export function canJumpToToday(names: string[]): boolean {
  const plan = planSeries(names);
  return plan !== null && CALENDAR.has(plan.slot.kind);
}

/**
 * `count` names continuing names (tree order), the first `offset` steps after
 * the last name; with `today`, counted from the period containing today
 * instead (offset 0 = today itself). null: no pattern, no calendar slot for
 * today, or a value out of range.
 */
export function seriesNames(names: string[], offset = 1, count = 1, today: Ymd | null = null): string[] | null {
  const plan = planSeries(names);
  if (plan === null || count < 1 || count > MAX_FILL) return null;
  let base = plan.slot;
  if (today !== null) {
    const text = todayText(base, today);
    if (text === null) return null;
    base = { kind: base.kind, start: base.start, end: base.start + text.length, text };
  }
  const out: string[] = [];
  for (let i = 0; i < count; i++) {
    const name = at(plan, base, offset + i);
    if (name === null) return null;
    out.push(name);
  }
  return out;
}

/**
 * Every name after the last one, by the series' step, up to and including
 * the period containing today ([] if the last is already there or later, or
 * there is no calendar slot). At most MAX_FILL names.
 */
export function seriesUpToToday(names: string[], today: Ymd): string[] {
  const plan = planSeries(names);
  if (plan === null || !CALENDAR.has(plan.slot.kind)) return [];
  const target = todayText(plan.slot, today)!;
  const tv = parse(plan.slot.kind, target)!;
  const lv = parse(plan.slot.kind, plan.slot.text)!;
  if (!lv[1] && lv[0] === tv[0]) return []; // cyclic and already today's name
  const out: string[] = [];
  for (let k = 1; k <= MAX_FILL; k++) {
    const next = advance(plan.slot, times(plan.step, k));
    if (next === null) break;
    const v = parse(plan.slot.kind, next)!;
    if (v[1]) {
      if (v[0] > tv[0]) break;
      out.push(withSlot(plan, next));
      if (v[0] === tv[0]) break;
    } else {
      out.push(withSlot(plan, next));
      if (v[0] === tv[0] || k >= MODULUS[plan.slot.kind]!) break;
    }
  }
  return out;
}

/** The name continuing the pattern in names (tree order), or null. */
export function nextInSeries(names: string[]): string | null {
  const r = seriesNames(names);
  return r ? r[0] : null;
}
