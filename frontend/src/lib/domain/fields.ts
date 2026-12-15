/**
 * Field kinds: parsing, storage encoding, formatting, validation, and conversion.
 * Exact port of `src/treenode/core/fields.py`.
 */

import Decimal from 'decimal.js';
import type { FieldDefRow, FieldKind } from '../types';
import { PY_WS, pySplit, pyStrip } from './pystr';
import { Sheet } from './sheet';

export const ALL_KINDS: FieldKind[] = [
  'string',
  'text',
  'integer',
  'float',
  'currency',
  'boolean',
  'checkbox',
  'date',
  'datetime',
  'enum',
  'url',
  'node_link',
  'spreadsheet',
];

export const TAG_PARSED_KINDS = new Set<FieldKind>(['string', 'text', 'url']);
export const YES_NO_KINDS = new Set<FieldKind>(['boolean', 'checkbox']);
export const NUMERIC_KINDS = new Set<FieldKind>(['integer', 'float', 'currency']);
export const LENGTH_KINDS = new Set<FieldKind>(['string', 'text', 'url', 'enum']);
export const ROLLUPS = new Set(['none', 'sum', 'count', 'avg', 'min', 'max']);
export const ROLLUP_OPTIONS = ['none', 'sum', 'count', 'avg', 'min', 'max'] as const;

export const CANCELLED = 'cancelled';
export const DEFAULT_CURRENCY = 'AUD';

export interface Money {
  readonly kind: 'money';
  readonly amount: string; // canonical decimal string
  readonly code: string;
}

export interface ParsedFieldDef {
  id: number;
  owner_kind: 'type' | 'node';
  owner_id: number;
  name: string;
  kind: FieldKind;
  position: number;
  required: boolean;
  default_value: string | null;
  min_value: string | null;
  max_value: string | null;
  regex: string | null;
  enum_values: string[] | null;
  rollup: string | null;
  overrides_def_id: number | null;
  allow_cancelled: boolean;
  readonly is_adhoc: boolean;
}

export function fieldDefFromRow(r: FieldDefRow): ParsedFieldDef {
  let enumVals: string[] | null = null;
  if (r.enum_values) {
    try {
      enumVals = JSON.parse(r.enum_values) as string[];
    } catch {
      enumVals = null;
    }
  }
  return {
    id: r.id,
    owner_kind: r.owner_kind,
    owner_id: r.owner_id,
    name: r.name,
    kind: r.kind,
    position: r.position,
    required: Boolean(r.required),
    default_value: r.default_value,
    min_value: r.min_value,
    max_value: r.max_value,
    regex: r.regex,
    enum_values: enumVals,
    rollup: r.rollup,
    overrides_def_id: r.overrides_def_id,
    allow_cancelled: Boolean(r.allow_cancelled),
    is_adhoc: r.owner_kind === 'node',
  };
}

export const OPTION_KEYS = [
  'required',
  'default_value',
  'min_value',
  'max_value',
  'regex',
  'enum_values',
  'rollup',
  'allow_cancelled',
] as const;

const CODE_RE = /^[A-Za-z]{3}$/;
const TRUE_SET = new Set(['true', 'yes', 'y', '1', 'on']);
const FALSE_SET = new Set(['false', 'no', 'n', '0', 'off']);
const CANCELLED_SET = new Set(['cancelled', 'canceled']);
const INT_RE = /^[+-]?\d+$/;
const DATE_RE = /^(\d{4})-(\d{2})-(\d{2})$/;

export function nextCheckboxState(current: unknown, allowCancelled: boolean): boolean | 'cancelled' {
  if (current === CANCELLED) return false;
  if (current) return allowCancelled ? CANCELLED : false;
  return true;
}

export function checkboxLabel(state: unknown): string {
  if (state === CANCELLED) return 'cancelled';
  return state ? 'checked' : 'unchecked';
}

function isValidIsoDate(s: string): boolean {
  const m = DATE_RE.exec(s);
  if (!m) return false;
  const y = Number(m[1]);
  const mo = Number(m[2]);
  const d = Number(m[3]);
  if (y < 1 || mo < 1 || mo > 12 || d < 1 || d > 31) return false;
  const dt = new Date(0);
  dt.setUTCFullYear(y, mo - 1, d);
  dt.setUTCHours(0, 0, 0, 0);
  return dt.getUTCFullYear() === y && dt.getUTCMonth() === mo - 1 && dt.getUTCDate() === d;
}

function dateToOrdinal(s: string): number {
  const m = DATE_RE.exec(s)!;
  const dt = new Date(0);
  dt.setUTCFullYear(Number(m[1]), Number(m[2]) - 1, Number(m[3]));
  dt.setUTCHours(0, 0, 0, 0);
  // Python date(1970, 1, 1).toordinal() == 719163
  return Math.floor(dt.getTime() / 86400000) + 719163;
}

const DT_RE =
  /^(\d{4}-\d{2}-\d{2})(?:[T ](\d{2}):(\d{2})(?::(\d{2})(?:\.(\d+))?)?(Z|[+-]\d{2}(?::?\d{2})?)?)?$/i;

// Date stores whole milliseconds. Keep the sub-millisecond part until the
// parsed value is serialized into the same UTC storage text as Python.
const extraMicros = new WeakMap<Date, number>();

function isoMicros(d: Date): string {
  const tail = String(extraMicros.get(d) ?? 0).padStart(3, '0');
  return d.toISOString().slice(0, -1) + tail + 'Z';
}

function parseIsoDatetime(text: string): Date {
  const s = pyStrip(text);
  const m = DT_RE.exec(s);
  if (!m || !isValidIsoDate(m[1])) {
    throw new Error(`not a valid datetime: ${JSON.stringify(text)}`);
  }
  const hh = m[2] !== undefined ? Number(m[2]) : 0;
  const mm = m[3] !== undefined ? Number(m[3]) : 0;
  const ss = m[4] !== undefined ? Number(m[4]) : 0;
  if (hh > 23 || mm > 59 || ss > 59) {
    throw new Error(`not a valid datetime: ${JSON.stringify(text)}`);
  }
  let tz = m[6] ?? '';
  if (tz && tz.toUpperCase() !== 'Z') {
    const sign = tz[0];
    const rest = tz.slice(1).replace(':', '');
    const offH = Number(rest.slice(0, 2));
    const offM = rest.length === 4 ? Number(rest.slice(2, 4)) : 0;
    if (offH > 23 || offM > 59) {
      throw new Error(`not a valid datetime: ${JSON.stringify(text)}`);
    }
    tz = `${sign}${String(offH).padStart(2, '0')}:${String(offM).padStart(2, '0')}`;
  } else if (tz) {
    tz = 'Z';
  }
  const micros = (m[5] ?? '').slice(0, 6).padEnd(6, '0');
  const frac = '.' + micros.slice(0, 3);
  const timePart = `${String(hh).padStart(2, '0')}:${String(mm).padStart(2, '0')}:${String(ss).padStart(2, '0')}${frac}`;
  const d = new Date(`${m[1]}T${timePart}${tz}`);
  if (Number.isNaN(d.getTime()) || d.getUTCFullYear() < 1 || d.getUTCFullYear() > 9999) {
    throw new Error(`not a valid datetime: ${JSON.stringify(text)}`);
  }
  if (micros.slice(3) !== '000') extraMicros.set(d, Number(micros.slice(3)));
  return d;
}

const DECIMAL_NUM_RE = /^[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?$/;
const HAS_PY_WS_RE = new RegExp(`[${PY_WS}]`);

/** Format a valid decimal string matching Python `str(Decimal)` after `quantize(Decimal(1))` for exp > 0. */
function formatPythonDecimal(raw: string): string {
  const neg = raw.startsWith('-');
  const sign = neg ? '-' : '';
  const body = raw.replace(/^[+-]/, '');
  const [mant, expStr] = body.split(/[eE]/);
  let e = expStr !== undefined ? Number(expStr) : 0;
  const dot = mant.indexOf('.');
  let digits: string;
  if (dot >= 0) {
    const fracLen = mant.length - dot - 1;
    e -= fracLen;
    digits = mant.slice(0, dot) + mant.slice(dot + 1);
  } else {
    digits = mant;
  }
  let c = digits.replace(/^0+/, '') || '0';
  if (e > 0) {
    c = c === '0' ? '0' : c + '0'.repeat(e);
    e = 0;
  }
  const adj = e + c.length - 1;
  if (e <= 0 && adj >= -6) {
    if (e === 0) return sign + c;
    if (-e < c.length) return `${sign}${c.slice(0, c.length + e)}.${c.slice(c.length + e)}`;
    return `${sign}0.${'0'.repeat(-e - c.length)}${c}`;
  }
  const sciMant = c.length === 1 ? c : `${c[0]}.${c.slice(1)}`;
  const eSign = adj < 0 ? '' : '+';
  return `${sign}${sciMant}E${eSign}${adj}`;
}

/** Match Python `repr(float(n))` (scientific notation at < 1e-4 or >= 1e16, 2-digit exponent). */
function pyFloatRepr(n: number): string {
  if (Object.is(n, -0)) return '-0.0';
  if (n === 0) return '0.0';
  const sign = n < 0 ? '-' : '';
  const raw = String(Math.abs(n));
  let digits: string;
  let exp: number;
  const eIdx = raw.indexOf('e');
  if (eIdx >= 0) {
    const mant = raw.slice(0, eIdx);
    exp = Number(raw.slice(eIdx + 1));
    digits = mant.replace('.', '');
  } else {
    const dot = raw.indexOf('.');
    if (dot < 0) {
      digits = raw.replace(/0+$/, '');
      exp = raw.length - 1;
    } else {
      const intPart = raw.slice(0, dot);
      const fracPart = raw.slice(dot + 1);
      if (intPart !== '0') {
        digits = (intPart + fracPart).replace(/0+$/, '');
        exp = intPart.length - 1;
      } else {
        const nz = fracPart.search(/[1-9]/);
        digits = fracPart.slice(nz).replace(/0+$/, '');
        exp = -(nz + 1);
      }
    }
  }
  if (exp < -4 || exp >= 16) {
    const mant = digits.length === 1 ? digits : `${digits[0]}.${digits.slice(1)}`;
    const eSign = exp < 0 ? '-' : '+';
    const eAbs = String(Math.abs(exp)).padStart(2, '0');
    return `${sign}${mant}e${eSign}${eAbs}`;
  }
  if (exp < 0) {
    return `${sign}0.${'0'.repeat(-exp - 1)}${digits}`;
  }
  const intLen = exp + 1;
  if (digits.length <= intLen) {
    return `${sign}${digits}${'0'.repeat(intLen - digits.length)}.0`;
  }
  return `${sign}${digits.slice(0, intLen)}.${digits.slice(intLen)}`;
}

export function parseMoney(text: string, defaultCurrency = DEFAULT_CURRENCY): Money {
  const parts = pySplit(text.replace(/,/g, '').replace(/\$/g, ''));
  let code: string | null = null;
  const nums: string[] = [];
  for (const p of parts) {
    if (CODE_RE.test(p)) {
      if (code !== null) throw new Error(`not a valid currency: ${JSON.stringify(text)}`);
      code = p.toUpperCase();
    } else {
      nums.push(p);
    }
  }
  if (nums.length !== 1 || !DECIMAL_NUM_RE.test(nums[0])) {
    throw new Error(`not a valid currency: ${JSON.stringify(text)}`);
  }
  let dec: Decimal;
  try {
    dec = new Decimal(nums[0]);
  } catch {
    throw new Error(`not a valid currency: ${JSON.stringify(text)}`);
  }
  if (!dec.isFinite() || dec.abs().gte('1e30')) {
    throw new Error(`not a valid currency: ${JSON.stringify(text)}`);
  }
  const amountStr = formatPythonDecimal(nums[0]);
  return { kind: 'money', amount: amountStr, code: code ?? defaultCurrency.toUpperCase() };
}

export function parseFieldValue(
  kind: FieldKind,
  text: string,
  defaultCurrency = DEFAULT_CURRENCY,
): unknown {
  switch (kind) {
    case 'string':
      if (text.includes('\n')) throw new Error('string fields are single-line');
      return text;
    case 'text':
      return text.replace(/\r\n/g, '\n');
    case 'enum':
      return pyStrip(text);
    case 'url': {
      const t = pyStrip(text);
      if (!t || HAS_PY_WS_RE.test(t)) throw new Error(`not a valid url: ${JSON.stringify(text)}`);
      return t;
    }
    case 'integer': {
      const cleaned = pyStrip(text).replace(/[_,]/g, '');
      if (!INT_RE.test(cleaned)) throw new Error(`not a valid integer: ${JSON.stringify(text)}`);
      const n = Number(cleaned);
      if (!Number.isSafeInteger(n)) {
        return BigInt(cleaned);
      }
      return n;
    }
    case 'float': {
      const cleaned = pyStrip(text).replace(/[_,]/g, '');
      if (!cleaned || !DECIMAL_NUM_RE.test(cleaned)) throw new Error(`not a valid float: ${JSON.stringify(text)}`);
      const v = Number(cleaned);
      if (!Number.isFinite(v)) throw new Error(`not a finite number: ${JSON.stringify(text)}`);
      return v;
    }
    case 'currency':
      return parseMoney(text, defaultCurrency);
    case 'boolean': {
      const t = pyStrip(text).toLowerCase();
      if (TRUE_SET.has(t)) return true;
      if (FALSE_SET.has(t)) return false;
      throw new Error(`not a valid boolean: ${JSON.stringify(text)}`);
    }
    case 'checkbox': {
      const t = pyStrip(text).toLowerCase();
      if (TRUE_SET.has(t)) return true;
      if (FALSE_SET.has(t)) return false;
      if (CANCELLED_SET.has(t)) return CANCELLED;
      throw new Error(`not a valid checkbox: ${JSON.stringify(text)}`);
    }
    case 'date': {
      const t = pyStrip(text);
      if (!isValidIsoDate(t)) throw new Error(`not a valid date: ${JSON.stringify(text)}`);
      return t;
    }
    case 'datetime':
      return parseIsoDatetime(text);
    case 'node_link': {
      const cleaned = pyStrip(text).replace(/^#+/, '');
      if (!/^[+-]?\d+$/.test(cleaned)) throw new Error(`not a valid node_link: ${JSON.stringify(text)}`);
      return Number(cleaned);
    }
    case 'spreadsheet': {
      const t = pyStrip(text);
      if (!t) return new Sheet().dumps();
      try {
        return Sheet.loads(t).dumps();
      } catch {
        throw new Error(`not a valid spreadsheet: ${JSON.stringify(text)}`);
      }
    }
  }
}

export function toStorage(
  kind: FieldKind,
  value: unknown,
): [string, number | null, string | null] {
  switch (kind) {
    case 'string':
    case 'text':
    case 'enum':
    case 'url':
      return [String(value), null, null];
    case 'integer': {
      if (typeof value === 'bigint') {
        return [value.toString(), Number(value), null];
      }
      const n = Number(value);
      return [String(Math.trunc(n)), n, null];
    }
    case 'float': {
      const n = Number(value);
      return [pyFloatRepr(n), n, null];
    }
    case 'currency': {
      const m = value as Money;
      return [m.amount, Number(m.amount), m.code];
    }
    case 'boolean':
      return [value ? 'true' : 'false', value ? 1 : 0, null];
    case 'checkbox':
      if (value === CANCELLED) return [CANCELLED, 2, null];
      return [value ? 'true' : 'false', value ? 1 : 0, null];
    case 'date': {
      const s = String(value);
      return [s, dateToOrdinal(s), null];
    }
    case 'datetime': {
      const d = value instanceof Date ? value : parseIsoDatetime(String(value));
      const iso = isoMicros(d).replace(/\.000000Z$/, 'Z');
      const micros = d.getTime() * 1000 + (extraMicros.get(d) ?? 0);
      return [iso, micros / 1_000_000, null];
    }
    case 'node_link': {
      const n = Number(value);
      return [String(n), n, null];
    }
    case 'spreadsheet':
      return [typeof value === 'string' ? value : JSON.stringify(value), null, null];
  }
}

export function fromStorage(
  kind: FieldKind,
  valueText: string,
  currencyCode: string | null = null,
): unknown {
  if (kind === 'currency') {
    return { kind: 'money', amount: valueText, code: currencyCode || '' } as Money;
  }
  return parseFieldValue(kind, valueText);
}

export function canonicalText(kind: FieldKind, value: unknown): string {
  if (kind === 'currency') {
    const m = value as Money;
    return `${m.amount} ${m.code}`.trim();
  }
  return toStorage(kind, value)[0];
}

function addCommas(numStr: string): string {
  const [intPart, fracPart] = numStr.split('.');
  const formattedInt = intPart.replace(/\B(?=(\d{3})+(?!\d))/g, ',');
  return fracPart !== undefined ? `${formattedInt}.${fracPart}` : formattedInt;
}

export function formatLocalDateTime(dt: Date | string): string {
  const d = dt instanceof Date ? dt : new Date(dt);
  if (Number.isNaN(d.getTime())) return String(dt);
  const pad = (n: number) => String(n).padStart(2, '0');
  return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())} ${pad(d.getHours())}:${pad(d.getMinutes())}`;
}

export function formatDatetimeLocalInput(dt: Date): string {
  const pad = (n: number) => String(n).padStart(2, '0');
  return `${dt.getFullYear()}-${pad(dt.getMonth() + 1)}-${pad(dt.getDate())}T${pad(dt.getHours())}:${pad(dt.getMinutes())}`;
}

export function formatFieldValue(kind: FieldKind, value: unknown): string {
  switch (kind) {
    case 'boolean':
      return value ? 'yes' : 'no';
    case 'checkbox':
      if (value === CANCELLED) return '☒';
      return value ? '☑' : '☐';
    case 'date':
      return String(value);
    case 'datetime':
      return formatLocalDateTime(value as Date);
    case 'float':
      return String(Number(value));
    case 'currency': {
      const m = value as Money;
      return `${addCommas(m.amount)} ${m.code}`.trim();
    }
    case 'node_link':
      return `#${value}`;
    case 'spreadsheet':
      return sheetSummaryFromRaw(String(value));
    default:
      return String(value);
  }
}

export function sheetSummaryFromRaw(raw: string): string {
  try {
    return Sheet.loads(raw).summary();
  } catch {
    return 'empty sheet';
  }
}

function parseBound(kind: FieldKind, text: string): unknown {
  if (NUMERIC_KINDS.has(kind)) {
    const d = new Decimal(text);
    if (!d.isFinite()) throw new Error(`non-finite bound: ${text}`);
    return d;
  }
  if (kind === 'date') {
    if (!isValidIsoDate(text)) throw new Error(`invalid date bound: ${text}`);
    return text;
  }
  if (kind === 'datetime') return isoMicros(parseIsoDatetime(text));
  if (LENGTH_KINDS.has(kind)) {
    const t = pyStrip(text);
    if (!INT_RE.test(t)) throw new Error(`invalid length bound: ${text}`);
    return Number(t);
  }
  throw new Error(`min/max not supported for ${kind} fields`);
}

function measureValue(kind: FieldKind, value: unknown): unknown {
  if (kind === 'currency') return new Decimal((value as Money).amount);
  if (kind === 'integer' || kind === 'float') return new Decimal(String(value));
  if (LENGTH_KINDS.has(kind)) return [...String(value)].length;
  if (kind === 'datetime') return isoMicros(value as Date);
  return value;
}

function compareMeasured(kind: FieldKind, a: unknown, b: unknown): number {
  if (NUMERIC_KINDS.has(kind)) {
    return (a as Decimal).comparedTo(b as Decimal);
  }
  if (typeof a === 'number' && typeof b === 'number') return a - b;
  const sa = String(a);
  const sb = String(b);
  return sa < sb ? -1 : sa > sb ? 1 : 0;
}

export function validateFieldValue(defn: ParsedFieldDef, value: unknown): void {
  const kind = defn.kind;
  if (kind === 'checkbox' && value === CANCELLED && !defn.allow_cancelled) {
    throw new Error(`${defn.name}: cancelled state is not enabled for this checkbox`);
  }
  if (kind === 'enum' && defn.enum_values !== null && !defn.enum_values.includes(String(value))) {
    throw new Error(`${defn.name}: must be one of ${defn.enum_values.join(', ')}`);
  }
  if (defn.min_value !== null || defn.max_value !== null) {
    const m = measureValue(kind, value);
    const what = LENGTH_KINDS.has(kind) ? 'length' : 'value';
    if (defn.min_value !== null && compareMeasured(kind, m, parseBound(kind, defn.min_value)) < 0) {
      throw new Error(`${defn.name}: ${what} must be ≥ ${defn.min_value}`);
    }
    if (defn.max_value !== null && compareMeasured(kind, m, parseBound(kind, defn.max_value)) > 0) {
      throw new Error(`${defn.name}: ${what} must be ≤ ${defn.max_value}`);
    }
  }
  if (defn.regex !== null && (kind === 'string' || kind === 'text' || kind === 'url')) {
    const re = new RegExp(`^(?:${defn.regex})$`);
    if (!re.test(String(value))) {
      throw new Error(`${defn.name}: does not match /${defn.regex}/`);
    }
  }
}

export function convertFieldValue(
  value: unknown,
  fromKind: FieldKind,
  toKind: FieldKind,
  defaultCurrency = DEFAULT_CURRENCY,
): unknown {
  if (fromKind === toKind) return value;
  if (fromKind === 'float' && toKind === 'integer') {
    const n = Number(value);
    if (Number.isInteger(n)) return n;
    throw new Error(`${value} is not a whole number`);
  }
  if (fromKind === 'currency' && (toKind === 'integer' || toKind === 'float')) {
    return parseFieldValue(toKind, (value as Money).amount, defaultCurrency);
  }
  if (fromKind === 'datetime' && toKind === 'date') {
    const d = value as Date;
    const pad = (n: number) => String(n).padStart(2, '0');
    return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}`;
  }
  return parseFieldValue(toKind, canonicalText(fromKind, value), defaultCurrency);
}

export function checkFieldOptions(kind: FieldKind, opts: Record<string, unknown>): void {
  let minB: unknown;
  let maxB: unknown;
  if (opts.min_value != null) {
    try {
      minB = parseBound(kind, String(opts.min_value));
    } catch {
      throw new Error(`invalid min_value: ${JSON.stringify(opts.min_value)}`);
    }
  }
  if (opts.max_value != null) {
    try {
      maxB = parseBound(kind, String(opts.max_value));
    } catch {
      throw new Error(`invalid max_value: ${JSON.stringify(opts.max_value)}`);
    }
  }
  if (minB !== undefined && maxB !== undefined && compareMeasured(kind, minB, maxB) > 0) {
    throw new Error('min_value cannot exceed max_value');
  }
  if (opts.regex != null) {
    try {
      new RegExp(String(opts.regex));
    } catch (e) {
      throw new Error(`invalid regex: ${(e as Error).message}`);
    }
  }
  if (opts.rollup != null && !ROLLUPS.has(String(opts.rollup))) {
    throw new Error(`invalid rollup: ${JSON.stringify(opts.rollup)}`);
  }
  if (
    opts.rollup != null &&
    opts.rollup !== 'none' &&
    opts.rollup !== 'count' &&
    !NUMERIC_KINDS.has(kind)
  ) {
    throw new Error(`rollup ${opts.rollup} needs a numeric field`);
  }
  if (opts.enum_values != null) {
    if (!Array.isArray(opts.enum_values) || !opts.enum_values.every((x) => typeof x === 'string')) {
      throw new Error('enum_values must be a list of strings');
    }
  }
  if (opts.allow_cancelled && kind !== 'checkbox') {
    throw new Error('allow_cancelled is only supported for checkbox fields');
  }
}
