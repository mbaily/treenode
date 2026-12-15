/**
 * Composable structured filter DSL v2 parser and evaluator.
 * Exact port of `src/treenode/core/query.py`.
 */

import Decimal from 'decimal.js';
import { NodeIndex } from '../index';
import type { DbTables, FieldDefRow, FieldKind, NodeRow } from '../types';
import {
  canonicalText,
  fieldDefFromRow,
  fromStorage,
  parseFieldValue,
  toStorage,
  type Money,
  type ParsedFieldDef,
} from './fields';
import { pyCasefold, pyCmp, pyIsSpace, pySplit, pyStrip, PY_WS } from './pystr';
import { normalizeTagPattern, tagMatches } from './tags';
import { allTypes, defaultTags, effectiveTypeFields, findType, typeSubtree } from './typesys';

export class QueryError extends Error {
  constructor(msg: string) {
    super(msg);
    this.name = 'QueryError';
  }
}

// ---- AST --------------------------------------------------------------------

export interface TermExpr {
  node: 'term';
  kind: 'tag' | 'type' | 'name' | 'notes' | 'text' | 'under' | 'children' | 'path' | 'has' | 'defined' | 'cmp' | 'is';
  value: string;
  field?: string;
  op?: string;
}

export interface NotExpr {
  node: 'not';
  expr: Expr;
}

export interface AndExpr {
  node: 'and';
  items: Expr[];
}

export interface OrExpr {
  node: 'or';
  items: Expr[];
}

export interface RelExpr {
  node: 'rel';
  rel: 'parent' | 'child' | 'ancestor' | 'descendant';
  sub: Expr;
}

export interface SortSpec {
  key: string;
  desc: boolean;
}

interface SortMarkerExpr {
  node: 'sort';
  spec: SortSpec;
}

export type Expr = TermExpr | NotExpr | AndExpr | OrExpr | RelExpr | SortMarkerExpr;

/** group:KEY — tag, tagset, type, parent, or a field name (see groupResults). */
export interface GroupSpec {
  key: string;
  desc: boolean;
}

export interface ParsedQuery {
  expr: Expr | null;
  sorts: SortSpec[];
  group?: GroupSpec | null;
}

// ---- Lexer ------------------------------------------------------------------

interface LexTok {
  kind: 'LPAREN' | 'RPAREN' | 'WORD';
  value: string;
  quoted: boolean;
  leadingQuoted: boolean;
  start: number;
  end: number;
}

const CMP_RE = new RegExp(`^([^:=<>!~"]+?)[${PY_WS}]*(<=|>=|!=|=|<|>|~)[${PY_WS}]*(.*)$`, 's');
const QUOTE_KEY_RE = new RegExp(`[${PY_WS}()]`);
const PREFIXES = new Set(['type', 'name', 'notes', 'text', 'under', 'children', 'path', 'has', 'defined', 'is', 'sort', 'group']);
const REL_PREFIXES = new Set(['parent', 'child', 'ancestor', 'descendant']);
const IS_FLAGS = new Set(['trashed', 'tagged', 'leaf', 'root', 'bookmarked']);
const REL_DATE_RE = /^([+-])(\d+)([hdwmy])$/i;
const ISO_DATE_RE = /^(\d{4})-(\d{2})-(\d{2})$/;
const HAS_CODE_RE = /(?<![A-Za-z])[A-Za-z]{3}(?![A-Za-z])/;
const DATE_TPL_RE = /\{\{([^{}]*)\}\}/g;
const DATE_FMT_TOK_RE =
  /\[([^\]]*)\]|%[-]?[YymBbhdAaHIMSpjGVuwFT%]|GGGG|YYYY|yyyy|YY|yy|MMMM|MMM|MM|M|DDDD|DDD|Do|DD|D|dddd|ddd|dd|d|WW|W|HH|H|hh|h|mm|m|ss|s|Q|E|A|a/g;
const MONTHS_FULL = [
  'January', 'February', 'March', 'April', 'May', 'June',
  'July', 'August', 'September', 'October', 'November', 'December',
] as const;
const MONTHS_SHORT = ['Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun', 'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec'] as const;
const DAYS_FULL = ['Sunday', 'Monday', 'Tuesday', 'Wednesday', 'Thursday', 'Friday', 'Saturday'] as const;
const DAYS_SHORT = ['Sun', 'Mon', 'Tue', 'Wed', 'Thu', 'Fri', 'Sat'] as const;
const DAYS_MIN = ['Su', 'Mo', 'Tu', 'We', 'Th', 'Fr', 'Sa'] as const;

export const QUERY_HELP_LINES: readonly [string, string][] = [
  ['#tag  #a/*  #*  #*sub*', 'Exact tag, nested prefix, any tag, or wildcard glob'],
  ['OR  AND  NOT  -  (...)', 'Boolean logic (uppercase OR/AND/NOT; lowercase matches names)'],
  ['completed=false  amt>100', 'Field compare (= != < <= > >= ~); unset checkboxes count as false'],
  ['has:field  defined:field', 'Explicitly set value vs field defined on type/node'],
  ['has:notes  has:children  has:tag', 'Built-in node content/structure/tag presence'],
  ['is:tagged  is:leaf  is:root  is:bookmarked  is:trashed', 'Built-in node state flags'],
  ['type:Name  name:txt  notes:txt  text:txt  under:Path', 'Type, name, notes, full text (name+notes+fields), or subtree'],
  ['children:Path  path:Path', 'Direct children of node (empty if missing) or exact path/name'],
  ['{{YYYY-MM-DD}}  {{+1d:D MMM}}  {{%Y-%m-%d}}', 'Current date template anywhere (any format tokens or strftime; optional ±Nd/w/m/y/h)'],
  ['due<=+7d  modified>=today  depth<=2', 'Relative dates (today/yesterday/tomorrow/±Nd/w/m/y/h) & metadata'],
  ['parent:(...)  child:(...)  ancestor:(...)  descendant:(...)', 'Tree-relational subqueries'],
  ['sort:due  sort:-modified', 'Sort results ascending or descending (missing values last)'],
  ['group:tagset  group:tag', 'Group results by the exact set of matching tags (most tags first) or by each tag'],
  ['group:type  group:status', "Group results by type, parent, or any field's value (group:-key reverses)"],
  ['group:due/week  group:ancestor', 'Group by date bucket (day/week/month/year; also created, modified) or top-level ancestor (ancestor/N)'],
];

function lexQuery(text: string): LexTok[] {
  const tokens: LexTok[] = [];
  let cur = '';
  let inQuote = false;
  let started = false;
  let hadQuote = false;
  let leadingQuoted = false;
  let tokStart = 0;

  const flush = (endPos: number) => {
    if (started) {
      tokens.push({
        kind: 'WORD',
        value: cur,
        quoted: hadQuote,
        leadingQuoted,
        start: tokStart,
        end: endPos,
      });
      cur = '';
      started = false;
      hadQuote = false;
      leadingQuoted = false;
    }
  };

  for (let i = 0; i < text.length; i++) {
    const ch = text[i];
    if (ch === '"') {
      if (!started) {
        leadingQuoted = true;
        tokStart = i;
      }
      inQuote = !inQuote;
      started = true;
      hadQuote = true;
    } else if (!inQuote && ch === '(') {
      flush(i);
      tokens.push({ kind: 'LPAREN', value: '(', quoted: false, leadingQuoted: false, start: i, end: i + 1 });
    } else if (!inQuote && ch === ')') {
      flush(i);
      tokens.push({ kind: 'RPAREN', value: ')', quoted: false, leadingQuoted: false, start: i, end: i + 1 });
    } else if (!inQuote && pyIsSpace(ch)) {
      flush(i);
    } else {
      if (!started) tokStart = i;
      cur += ch;
      started = true;
    }
  }
  if (inQuote) throw new QueryError('unterminated quote');
  flush(text.length);
  return tokens;
}

export function tokenizeQuery(text: string): string[] {
  return lexQuery(text).map((t) => t.value);
}

// ---- Parser -----------------------------------------------------------------

function parsePositiveAtomic(tok: string): Expr {
  if (tok.startsWith('#')) {
    const pat = tok.slice(1);
    try {
      const norm = normalizeTagPattern(pat);
      return { node: 'term', kind: 'tag', value: norm };
    } catch (e) {
      throw new QueryError((e as Error).message);
    }
  }

  const colonIdx = tok.indexOf(':');
  if (colonIdx !== -1) {
    const p = tok.slice(0, colonIdx).toLowerCase();
    const rest = tok.slice(colonIdx + 1);
    if (REL_PREFIXES.has(p)) {
      if (!rest) throw new QueryError(`${p}: needs a subquery or term`);
      const sub = parseAtomic(rest, false);
      if (sub.node === 'sort') {
        throw new QueryError('sort: cannot be used inside a subquery');
      }
      return { node: 'rel', rel: p as RelExpr['rel'], sub };
    }
    if (PREFIXES.has(p)) {
      if (!rest) throw new QueryError(`${p}: needs a value`);
      if (p === 'is') {
        const flag = rest.toLowerCase();
        if (!IS_FLAGS.has(flag)) throw new QueryError(`unknown is:${rest}`);
        return { node: 'term', kind: 'is', value: flag };
      }
      if (p === 'group') {
        throw new QueryError('group: can only be used once, at the top level of a query');
      }
      if (p === 'sort') {
        const desc = rest.startsWith('-');
        const key = pyStrip(desc ? rest.slice(1) : rest);
        if (!key) throw new QueryError('sort: needs a key');
        return { node: 'sort', spec: { key, desc } };
      }
      return { node: 'term', kind: p as TermExpr['kind'], value: rest };
    }
  }

  const m = CMP_RE.exec(tok);
  if (m) {
    return {
      node: 'term',
      kind: 'cmp',
      value: m[3],
      field: pyStrip(m[1]),
      op: m[2],
    };
  }
  return { node: 'term', kind: 'name', value: tok };
}

function parseAtomic(raw: string, leadingQuoted: boolean): Expr {
  let negate = false;
  let tok = raw;
  if (!leadingQuoted && tok.startsWith('-') && tok.length > 1) {
    negate = true;
    tok = tok.slice(1);
  }
  const atom = parsePositiveAtomic(tok);
  if (negate) {
    if (atom.node === 'sort') {
      throw new QueryError('sort: cannot be negated (use sort:-key for descending)');
    }
    return { node: 'not', expr: atom };
  }
  return atom;
}

class QueryParser {
  private pos = 0;
  private parenDepth = 0;

  constructor(private readonly tokens: LexTok[]) {}

  private peek(offset = 0): LexTok | undefined {
    return this.tokens[this.pos + offset];
  }

  private consume(): LexTok {
    return this.tokens[this.pos++];
  }

  private isKw(kw: string, offset = 0): boolean {
    const t = this.peek(offset);
    return t !== undefined && t.kind === 'WORD' && !t.quoted && t.value === kw;
  }

  private isSortTok(offset = 0): boolean {
    const t = this.peek(offset);
    if (!t || t.kind !== 'WORD' || t.leadingQuoted) return false;
    const ci = t.value.indexOf(':');
    return ci !== -1 && t.value.slice(0, ci).toLowerCase() === 'sort';
  }

  private isGroupTok(offset = 0): boolean {
    const t = this.peek(offset);
    if (!t || t.kind !== 'WORD' || t.leadingQuoted) return false;
    const ci = t.value.indexOf(':');
    return ci !== -1 && t.value.slice(0, ci).toLowerCase() === 'group';
  }

  private consumeGroup(): GroupSpec {
    const t = this.consume();
    const rest = t.value.slice(t.value.indexOf(':') + 1);
    const desc = rest.startsWith('-');
    const key = pyStrip(desc ? rest.slice(1) : rest);
    if (!key) throw new QueryError('group: needs a key (tag, tagset, type, parent or a field name)');
    return { key, desc };
  }

  private consumeSort(): SortSpec {
    const t = this.consume();
    const rest = t.value.slice(t.value.indexOf(':') + 1);
    if (!rest) throw new QueryError('sort: needs a key');
    const desc = rest.startsWith('-');
    const key = pyStrip(desc ? rest.slice(1) : rest);
    if (!key) throw new QueryError('sort: needs a key');
    return { key, desc };
  }

  parse(): ParsedQuery {
    if (this.tokens.length === 0) return { expr: null, sorts: [], group: null };
    const sorts: SortSpec[] = [];
    const parts: Expr[] = [];
    let group: GroupSpec | null = null;
    while (this.peek() !== undefined) {
      if (this.isSortTok()) {
        sorts.push(this.consumeSort());
      } else if (this.isGroupTok()) {
        if (group) throw new QueryError('group: can only be used once, at the top level of a query');
        group = this.consumeGroup();
      } else {
        parts.push(this.parseOr());
      }
    }
    if (parts.length === 0) return { expr: null, sorts, group };
    if (parts.length === 1) return { expr: parts[0], sorts, group };
    return { expr: { node: 'and', items: parts }, sorts, group };
  }

  private parseOr(): Expr {
    const items: Expr[] = [this.parseAnd()];
    while (this.isKw('OR')) {
      this.consume();
      const nxt = this.peek();
      if (!nxt || nxt.kind === 'RPAREN' || this.isKw('OR') || this.isKw('AND')) {
        throw new QueryError('OR needs a right-hand term');
      }
      if (this.isSortTok()) {
        throw new QueryError('sort: cannot be used inside OR, NOT, or subqueries');
      }
      items.push(this.parseAnd());
    }
    return items.length === 1 ? items[0] : { node: 'or', items };
  }

  private parseAnd(): Expr {
    const items: Expr[] = [this.parseNot()];
    while (true) {
      const nxt = this.peek();
      if (!nxt || nxt.kind === 'RPAREN' || this.isKw('OR')) break;
      if (this.parenDepth === 0 && (this.isSortTok() || this.isGroupTok())) break;
      if (this.isKw('AND')) {
        this.consume();
        const nxt2 = this.peek();
        if (!nxt2 || nxt2.kind === 'RPAREN' || this.isKw('OR') || this.isKw('AND')) {
          throw new QueryError('AND needs a right-hand term');
        }
        if (this.isSortTok()) {
          throw new QueryError('sort: cannot be used after AND');
        }
      }
      items.push(this.parseNot());
    }
    return items.length === 1 ? items[0] : { node: 'and', items };
  }

  private parseNot(): Expr {
    if (this.isKw('NOT')) {
      this.consume();
      const nxt = this.peek();
      if (!nxt || nxt.kind === 'RPAREN' || this.isKw('OR') || this.isKw('AND')) {
        throw new QueryError('NOT needs a term');
      }
      if (this.isSortTok()) throw new QueryError('sort: cannot be negated');
      const sub = this.parseNot();
      if (sub.node === 'sort') throw new QueryError('sort: cannot be negated');
      return { node: 'not', expr: sub };
    }
    const t = this.peek();
    if (t && t.kind === 'WORD' && !t.leadingQuoted && t.value === '-') {
      const nxt = this.peek(1);
      if (nxt && nxt.kind === 'LPAREN') {
        this.consume();
        return { node: 'not', expr: this.parsePrimary() };
      }
    }
    return this.parsePrimary();
  }

  private parsePrimary(): Expr {
    const t = this.peek();
    if (!t) throw new QueryError('unexpected end of query');
    if (t.kind === 'RPAREN') throw new QueryError("unexpected ')'");
    if (t.kind === 'LPAREN') {
      this.consume();
      if (this.peek()?.kind === 'RPAREN') throw new QueryError('empty parentheses');
      this.parenDepth++;
      let inner: Expr;
      try {
        inner = this.parseOr();
      } finally {
        this.parenDepth--;
      }
      const closing = this.peek();
      if (!closing || closing.kind !== 'RPAREN') throw new QueryError("unterminated '('");
      this.consume();
      return inner;
    }
    if (this.isKw('OR') || this.isKw('AND')) {
      throw new QueryError(`unexpected ${t.value}`);
    }
    if (this.isSortTok()) {
      throw new QueryError('sort: cannot be used inside parentheses, OR, NOT, or subqueries');
    }

    this.consume();
    if (!t.leadingQuoted) {
      let negate = false;
      let w = t.value;
      if (w.startsWith('-') && w.length > 1) {
        negate = true;
        w = w.slice(1);
      }
      if (w.endsWith(':') && REL_PREFIXES.has(w.slice(0, -1).toLowerCase())) {
        const nxt = this.peek();
        if (nxt && nxt.kind === 'LPAREN') {
          this.consume();
          if (this.peek()?.kind === 'RPAREN') {
            throw new QueryError(`${w} needs a non-empty subquery`);
          }
          this.parenDepth++;
          let sub: Expr;
          try {
            sub = this.parseOr();
          } finally {
            this.parenDepth--;
          }
          const closing = this.peek();
          if (!closing || closing.kind !== 'RPAREN') throw new QueryError("unterminated '('");
          this.consume();
          const relExpr: RelExpr = { node: 'rel', rel: w.slice(0, -1).toLowerCase() as RelExpr['rel'], sub };
          return negate ? { node: 'not', expr: relExpr } : relExpr;
        }
      }
    }
    return parseAtomic(t.value, t.leadingQuoted);
  }
}

export function stripQueryPrefix(raw: string): string {
  const s = pyStrip(raw);
  return s.startsWith('?') ? pyStrip(s.slice(1)) : s;
}

export function parseQuery(text: string): ParsedQuery {
  return new QueryParser(lexQuery(text)).parse();
}

function formatGroup(g: GroupSpec): string {
  const prefix = g.desc ? '-' : '';
  if (QUOTE_KEY_RE.test(g.key)) return `group:${prefix}"${g.key}"`;
  return `group:${prefix}${g.key}`;
}

function formatSort(s: SortSpec): string {
  const prefix = s.desc ? '-' : '';
  if (QUOTE_KEY_RE.test(s.key)) return `sort:${prefix}"${s.key}"`;
  return `sort:${prefix}${s.key}`;
}

export function combineQueryClause(clause: string, filterQuery = ''): string {
  const c = pyStrip(clause);
  const q = pyStrip(filterQuery);
  if (!q) return c;
  if (!c) return q;
  const parsed = parseQuery(q);
  if (parsed.sorts.length === 0 && !parsed.group) {
    if (parsed.expr?.node === 'or') return `${c} (${q})`;
    return `${c} ${q}`;
  }
  const sortsText = [...parsed.sorts.map(formatSort), ...(parsed.group ? [formatGroup(parsed.group)] : [])].join(' ');
  if (parsed.expr === null) return `${c} ${sortsText}`;

  const rawToks = lexQuery(q);
  const cuts: [number, number][] = [];
  let depth = 0;
  for (const t of rawToks) {
    if (t.kind === 'LPAREN') depth++;
    else if (t.kind === 'RPAREN') depth = Math.max(0, depth - 1);
    else if (depth === 0 && !t.leadingQuoted) {
      const ci = t.value.indexOf(':');
      if (ci !== -1 && ['sort', 'group'].includes(t.value.slice(0, ci).toLowerCase())) {
        cuts.push([t.start, t.end]);
      }
    }
  }
  let body = '';
  let pos = 0;
  for (const [s, e] of cuts) {
    body += q.slice(pos, s);
    pos = e;
  }
  body += q.slice(pos);
  body = pySplit(body).join(' ');
  if (!body) return `${c} ${sortsText}`;
  if (parsed.expr.node === 'or') return `${c} (${body}) ${sortsText}`;
  return `${c} ${body} ${sortsText}`;
}

export function combineTagQuery(tag: string, filterQuery = ''): string {
  return combineQueryClause(`#${tag}`, filterQuery);
}

// ---- Relative date helpers --------------------------------------------------

interface LocalDate {
  y: number;
  m: number; // 1..12
  d: number; // 1..31
}

function utcDate(y: number, m0: number, d: number): Date {
  const dt = new Date(0);
  dt.setUTCFullYear(y, m0, d);
  dt.setUTCHours(0, 0, 0, 0);
  return dt;
}

function dateToOrdinal(d: LocalDate): number {
  const ms = utcDate(d.y, d.m - 1, d.d).getTime();
  // Python date(1970, 1, 1).toordinal() === 719163
  return Math.floor(ms / 86400000) + 719163;
}

function localDateOf(dt: Date): LocalDate {
  return { y: dt.getFullYear(), m: dt.getMonth() + 1, d: dt.getDate() };
}

function addDays(d: LocalDate, days: number): LocalDate {
  const dt = utcDate(d.y, d.m - 1, d.d + days);
  return { y: dt.getUTCFullYear(), m: dt.getUTCMonth() + 1, d: dt.getUTCDate() };
}

function daysInMonth(y: number, m: number): number {
  return utcDate(y, m, 0).getUTCDate();
}

function addMonths(d: LocalDate, months: number): LocalDate {
  const total = d.y * 12 + (d.m - 1) + months;
  const y = Math.floor(total / 12);
  const m = ((total % 12) + 12) % 12 + 1;
  const day = Math.min(d.d, daysInMonth(y, m));
  return { y, m, d: day };
}

function pad(n: number, width: number): string {
  return String(n).padStart(width, '0');
}

function ordinal(n: number): string {
  const mod100 = n % 100;
  if (mod100 >= 11 && mod100 <= 13) return `${n}th`;
  const mod10 = n % 10;
  if (mod10 === 1) return `${n}st`;
  if (mod10 === 2) return `${n}nd`;
  if (mod10 === 3) return `${n}rd`;
  return `${n}th`;
}

function isoWeekInfo(y: number, m: number, d: number): [number, number] {
  const utc = utcDate(y, m - 1, d);
  const dayNum = utc.getUTCDay() || 7; // 1=Mon..7=Sun
  utc.setUTCDate(utc.getUTCDate() + 4 - dayNum);
  const isoYear = utc.getUTCFullYear();
  const yearStart = utcDate(isoYear, 0, 1);
  const isoWeek = Math.ceil(((utc.getTime() - yearStart.getTime()) / 86400000 + 1) / 7);
  return [isoYear, isoWeek];
}

function shiftLocalDate(now: Date, spec: string): Date | null {
  const sl = pyStrip(spec).toLowerCase();
  const ld = localDateOf(now);
  const makeLocal = (d: LocalDate): Date => {
    const dt = new Date(0);
    dt.setFullYear(d.y, d.m - 1, d.d);
    dt.setHours(now.getHours(), now.getMinutes(), now.getSeconds(), now.getMilliseconds());
    return dt;
  };
  if (sl === 'today') return now;
  if (sl === 'yesterday') return makeLocal(addDays(ld, -1));
  if (sl === 'tomorrow') return makeLocal(addDays(ld, 1));
  const m = REL_DATE_RE.exec(sl);
  if (!m) return null;
  const sign = m[1] === '+' ? 1 : -1;
  const n = Number(m[2]) * sign;
  const unit = m[3];
  if (unit === 'h') return new Date(now.getTime() + n * 3600 * 1000);
  if (unit === 'd') return makeLocal(addDays(ld, n));
  if (unit === 'w') return makeLocal(addDays(ld, n * 7));
  if (unit === 'm') return makeLocal(addMonths(ld, n));
  return makeLocal(addMonths(ld, n * 12));
}

export function formatDateTemplate(fmt: string, dt: Date): string {
  const y = dt.getFullYear();
  const mo = dt.getMonth() + 1;
  const d = dt.getDate();
  const H = dt.getHours();
  const mi = dt.getMinutes();
  const s = dt.getSeconds();
  const dowSun = dt.getDay();
  const dowIso = dowSun === 0 ? 7 : dowSun;
  const [isoYear, isoWeek] = isoWeekInfo(y, mo, d);
  const doy = Math.floor((Date.UTC(y, mo - 1, d) - Date.UTC(y, 0, 1)) / 86400000) + 1;
  const quarter = Math.floor((mo - 1) / 3) + 1;
  const h12 = H % 12 || 12;
  const ampm = H < 12 ? 'AM' : 'PM';

  return fmt.replace(DATE_FMT_TOK_RE, (tok, lit: string | undefined) => {
    if (lit !== undefined) return lit;
    if (tok.startsWith('%')) {
      switch (tok) {
        case '%%': return '%';
        case '%Y': return pad(y, 4);
        case '%y': return pad(((y % 100) + 100) % 100, 2);
        case '%m': return pad(mo, 2);
        case '%-m': return String(mo);
        case '%B': return MONTHS_FULL[mo - 1];
        case '%b':
        case '%h': return MONTHS_SHORT[mo - 1];
        case '%d': return pad(d, 2);
        case '%-d': return String(d);
        case '%A': return DAYS_FULL[dowSun];
        case '%a': return DAYS_SHORT[dowSun];
        case '%H': return pad(H, 2);
        case '%-H': return String(H);
        case '%I': return pad(h12, 2);
        case '%-I': return String(h12);
        case '%M': return pad(mi, 2);
        case '%-M': return String(mi);
        case '%S': return pad(s, 2);
        case '%-S': return String(s);
        case '%p': return ampm;
        case '%j': return pad(doy, 3);
        case '%-j': return String(doy);
        case '%G': return pad(isoYear, 4);
        case '%V': return pad(isoWeek, 2);
        case '%-V': return String(isoWeek);
        case '%u': return String(dowIso);
        case '%w': return String(dowSun);
        case '%F': return `${pad(y, 4)}-${pad(mo, 2)}-${pad(d, 2)}`;
        case '%T': return `${pad(H, 2)}:${pad(mi, 2)}:${pad(s, 2)}`;
        default: return tok;
      }
    }
    switch (tok) {
      case 'GGGG': return pad(isoYear, 4);
      case 'YYYY':
      case 'yyyy': return pad(y, 4);
      case 'YY':
      case 'yy': return pad(((y % 100) + 100) % 100, 2);
      case 'MMMM': return MONTHS_FULL[mo - 1];
      case 'MMM': return MONTHS_SHORT[mo - 1];
      case 'MM': return pad(mo, 2);
      case 'M': return String(mo);
      case 'DDDD': return pad(doy, 3);
      case 'DDD': return String(doy);
      case 'Do': return ordinal(d);
      case 'DD': return pad(d, 2);
      case 'D': return String(d);
      case 'dddd': return DAYS_FULL[dowSun];
      case 'ddd': return DAYS_SHORT[dowSun];
      case 'dd': return DAYS_MIN[dowSun];
      case 'd': return String(dowSun);
      case 'WW': return pad(isoWeek, 2);
      case 'W': return String(isoWeek);
      case 'HH': return pad(H, 2);
      case 'H': return String(H);
      case 'hh': return pad(h12, 2);
      case 'h': return String(h12);
      case 'mm': return pad(mi, 2);
      case 'm': return String(mi);
      case 'ss': return pad(s, 2);
      case 's': return String(s);
      case 'Q': return String(quarter);
      case 'E': return String(dowIso);
      case 'A': return ampm;
      case 'a': return ampm.toLowerCase();
      default: return tok;
    }
  });
}

export function expandDateTemplates(text: string, now?: Date): string {
  if (!text.includes('{{')) return text;
  const nowDt = now ?? new Date();
  return text.replace(DATE_TPL_RE, (full, body: string) => {
    if (!pyStrip(body)) throw new QueryError('empty date template {{}}');
    const ci = body.indexOf(':');
    let target = nowDt;
    let fmt = body;
    if (ci !== -1) {
      const head = body.slice(0, ci);
      const rest = body.slice(ci + 1);
      const shifted = shiftLocalDate(nowDt, head);
      if (shifted !== null) {
        if (!rest) throw new QueryError(`date template ${JSON.stringify(full)} needs a format after ':'`);
        target = shifted;
        fmt = rest;
      }
    }
    return formatDateTemplate(fmt, target);
  });
}

function parseDateQuery(
  raw: string,
  now: Date,
): { kind: 'date'; value: LocalDate } | { kind: 'datetime'; value: number } | null {
  const s = pyStrip(raw);
  const sl = s.toLowerCase();
  const today = localDateOf(now);

  if (sl === 'today') return { kind: 'date', value: today };
  if (sl === 'yesterday') return { kind: 'date', value: addDays(today, -1) };
  if (sl === 'tomorrow') return { kind: 'date', value: addDays(today, 1) };

  const rm = REL_DATE_RE.exec(sl);
  if (rm) {
    const sign = rm[1] === '+' ? 1 : -1;
    const n = Number(rm[2]) * sign;
    const unit = rm[3];
    if (unit === 'h') return { kind: 'datetime', value: now.getTime() / 1000 + n * 3600 };
    if (unit === 'd') return { kind: 'date', value: addDays(today, n) };
    if (unit === 'w') return { kind: 'date', value: addDays(today, n * 7) };
    if (unit === 'm') return { kind: 'date', value: addMonths(today, n) };
    if (unit === 'y') return { kind: 'date', value: addMonths(today, n * 12) };
  }

  const im = ISO_DATE_RE.exec(s);
  if (im) {
    const y = Number(im[1]);
    const m = Number(im[2]);
    const d = Number(im[3]);
    if (m >= 1 && m <= 12 && d >= 1 && d <= daysInMonth(y, m)) {
      return { kind: 'date', value: { y, m, d } };
    }
    return null;
  }

  try {
    const dt = parseFieldValue('datetime', s) as Date;
    return { kind: 'datetime', value: dt.getTime() / 1000 };
  } catch {
    return null;
  }
}

function parseIsoTs(text: string): Date | null {
  if (!text) return null;
  try {
    const s = pyStrip(text);
    const hasTz = /(?:Z|[+-]\d{2}(?::?\d{2})?)$/i.test(s);
    const norm = s.includes('T') || s.includes(' ')
      ? (hasTz ? s : s + 'Z')
      : `${s}T00:00:00Z`;
    return parseFieldValue('datetime', norm) as Date;
  } catch {
    return null;
  }
}

// ---- Evaluation -------------------------------------------------------------

function hasPositiveTrashed(e: Expr | null, negated = false): boolean {
  if (!e) return false;
  switch (e.node) {
    case 'term':
      return e.kind === 'is' && e.value === 'trashed' && !negated;
    case 'not':
      return hasPositiveTrashed(e.expr, !negated);
    case 'and':
    case 'or':
      return e.items.some((x) => hasPositiveTrashed(x, negated));
    case 'rel':
      return hasPositiveTrashed(e.sub, false);
    default:
      return false;
  }
}

function applyCmpOp(op: string, a: number | string | Decimal, b: number | string | Decimal): boolean {
  let cmp: number;
  if (a instanceof Decimal && b instanceof Decimal) {
    cmp = a.comparedTo(b);
  } else if (typeof a === 'number' && typeof b === 'number') {
    cmp = a < b ? -1 : a > b ? 1 : 0;
  } else {
    const sa = String(a);
    const sb = String(b);
    cmp = pyCmp(sa, sb);
  }
  switch (op) {
    case '=': return cmp === 0;
    case '!=': return cmp !== 0;
    case '<': return cmp < 0;
    case '<=': return cmp <= 0;
    case '>': return cmp > 0;
    case '>=': return cmp >= 0;
    default: return false;
  }
}

export function resolveNodeRef(index: NodeIndex, ref: string): number[] {
  const key = pyCasefold(ref);
  const out: number[] = [];
  if (ref.includes('/')) {
    for (const i of index.walk()) {
      if (pyCasefold(index.path(i)) === key) out.push(i);
    }
  } else {
    for (const i of index.walk()) {
      if (pyCasefold(index.get(i)!.name) === key) out.push(i);
    }
  }
  return out;
}

class EvalCtx {
  readonly defById: Map<number, FieldDefRow>;
  private _typeFieldsCache: Map<number, ParsedFieldDef[]> | null = null;
  private _typeNamesCache: Map<number, string> | null = null;
  private _nodeByIdCache: Map<number, NodeRow> | null = null;
  private _bookmarksCache: Set<number> | null = null;
  private _taggedCache: Set<number> | null = null;

  constructor(
    readonly tables: DbTables,
    readonly idx: NodeIndex,
    readonly now: Date,
  ) {
    this.defById = new Map(tables.field_def.map((d) => [d.id, d]));
  }

  typeFields(): Map<number, ParsedFieldDef[]> {
    if (!this._typeFieldsCache) {
      this._typeFieldsCache = new Map();
      for (const ty of allTypes(this.tables)) {
        this._typeFieldsCache.set(ty.id, effectiveTypeFields(this.tables, ty.id));
      }
    }
    return this._typeFieldsCache;
  }

  typeNames(): Map<number, string> {
    if (!this._typeNamesCache) {
      this._typeNamesCache = new Map(this.tables.type.map((t) => [t.id, t.name]));
    }
    return this._typeNamesCache;
  }

  nodeById(): Map<number, NodeRow> {
    if (!this._nodeByIdCache) {
      this._nodeByIdCache = new Map(this.tables.node.map((n) => [n.id, n]));
    }
    return this._nodeByIdCache;
  }

  bookmarkedIds(): Set<number> {
    if (!this._bookmarksCache) {
      this._bookmarksCache = new Set(this.tables.bookmark.map((b) => b.node_id));
    }
    return this._bookmarksCache;
  }

  taggedIds(cands: Set<number>): Set<number> {
    if (!this._taggedCache) {
      const out = new Set<number>();
      for (const r of this.tables.node_tag) out.add(r.node_id);
      const typesWithTags = new Set<number>();
      for (const ty of allTypes(this.tables)) {
        if (defaultTags(this.tables, ty.id).size > 0) typesWithTags.add(ty.id);
      }
      if (typesWithTags.size > 0) {
        for (const [nid, e] of this.idx.entries) {
          if (typesWithTags.has(e.type_id)) out.add(nid);
        }
      }
      this._taggedCache = out;
    }
    const res = new Set<number>();
    for (const i of cands) {
      if (this._taggedCache.has(i)) res.add(i);
    }
    return res;
  }

  fieldRowsByName(name: string): { fv: DbTables['field_value'][number]; kind: FieldKind }[] {
    const key = pyCasefold(name);
    const out: { fv: DbTables['field_value'][number]; kind: FieldKind }[] = [];
    for (const fv of this.tables.field_value) {
      const fd = this.defById.get(fv.field_def_id);
      if (fd && pyCasefold(fd.name) === key) {
        out.push({ fv, kind: fd.kind });
      }
    }
    return out;
  }

  definedNodeIds(name: string, cands: Set<number>, kind?: FieldKind): Map<number, ParsedFieldDef[]> {
    const key = pyCasefold(name);
    const tf = this.typeFields();
    const typeMatches = new Map<number, ParsedFieldDef[]>();
    for (const [tid, defs] of tf) {
      const hits = defs.filter((d) => pyCasefold(d.name) === key && (!kind || d.kind === kind));
      if (hits.length > 0) typeMatches.set(tid, hits);
    }

    const out = new Map<number, ParsedFieldDef[]>();
    if (typeMatches.size > 0) {
      for (const nid of cands) {
        const e = this.idx.get(nid);
        if (!e) continue;
        const hits = typeMatches.get(e.type_id);
        if (hits) out.set(nid, hits.slice());
      }
    }

    for (const fd of this.tables.field_def) {
      if (
        fd.owner_kind === 'node' &&
        pyCasefold(fd.name) === key &&
        (!kind || fd.kind === kind) &&
        cands.has(fd.owner_id)
      ) {
        const arr = out.get(fd.owner_id) ?? [];
        arr.push(fieldDefFromRow(fd));
        out.set(fd.owner_id, arr);
      }
    }
    return out;
  }
}

export function runQuery(
  tables: DbTables,
  text: string,
  opts?: { index?: NodeIndex; root?: number | null; now?: Date },
): number[] {
  const now = opts?.now ?? new Date();
  const parsed = parseQuery(expandDateTemplates(text, now));
  const idx = opts?.index ?? new NodeIndex(tables.node);
  const root = opts?.root ?? null;

  const liveUniverse = [...idx.walk(root)];
  const includeTrashed = hasPositiveTrashed(parsed.expr);
  let universe: number[];
  if (includeTrashed) {
    const trashedUniverse = [...idx.entries.keys()]
      .filter((i) => idx.isTrashed(i))
      .sort((a, b) => a - b);
    universe = [...liveUniverse, ...trashedUniverse];
  } else {
    universe = liveUniverse;
  }

  const ctx = new EvalCtx(tables, idx, now);
  const universeSet = new Set<number>(universe);
  const matched = parsed.expr ? evalExpr(ctx, parsed.expr, universeSet) : universeSet;

  const ordered = universe.filter((i) => matched.has(i));
  if (parsed.sorts.length > 0) {
    return sortIds(ctx, ordered, parsed.sorts);
  }
  return ordered;
}

function evalExpr(ctx: EvalCtx, expr: Expr, universe: Set<number>): Set<number> {
  switch (expr.node) {
    case 'term':
      return evalTerm(ctx, expr, universe);
    case 'not': {
      const sub = evalExpr(ctx, expr.expr, universe);
      const out = new Set<number>();
      for (const i of universe) {
        if (!sub.has(i)) out.add(i);
      }
      return out;
    }
    case 'and': {
      let cur = new Set<number>(universe);
      for (const item of expr.items) {
        if (cur.size === 0) break;
        if (item.node === 'not') {
          const drop = evalExpr(ctx, item.expr, cur);
          for (const d of drop) cur.delete(d);
        } else {
          cur = evalExpr(ctx, item, cur);
        }
      }
      return cur;
    }
    case 'or': {
      const out = new Set<number>();
      for (const item of expr.items) {
        for (const i of evalExpr(ctx, item, universe)) out.add(i);
      }
      return out;
    }
    case 'rel':
      return evalRel(ctx, expr, universe);
    default:
      throw new QueryError(`unexpected expression: ${expr.node}`);
  }
}

function evalRel(ctx: EvalCtx, rel: RelExpr, cands: Set<number>): Set<number> {
  const idx = ctx.idx;
  const liveAll = new Set<number>(idx.walk());
  let subUniverse = liveAll;
  if (hasPositiveTrashed(rel.sub)) {
    subUniverse = new Set<number>(liveAll);
    for (const i of idx.entries.keys()) {
      if (idx.isTrashed(i)) subUniverse.add(i);
    }
  }
  const subMatched = evalExpr(ctx, rel.sub, subUniverse);
  if (subMatched.size === 0) return new Set();

  const out = new Set<number>();
  if (rel.rel === 'parent') {
    for (const m of subMatched) {
      for (const ch of idx.children(m)) {
        if (cands.has(ch)) out.add(ch);
      }
    }
  } else if (rel.rel === 'child') {
    for (const m of subMatched) {
      const p = idx.get(m)?.parent_id ?? null;
      if (p !== null && cands.has(p)) out.add(p);
    }
  } else if (rel.rel === 'ancestor') {
    for (const m of subMatched) {
      for (const d of idx.walk(m)) {
        if (cands.has(d)) out.add(d);
      }
    }
  } else if (rel.rel === 'descendant') {
    for (const m of subMatched) {
      for (const a of idx.ancestors(m)) {
        if (cands.has(a)) out.add(a);
      }
    }
  }
  return out;
}

function evalTerm(ctx: EvalCtx, t: TermExpr, cands: Set<number>): Set<number> {
  const idx = ctx.idx;
  const matched = new Set<number>();

  switch (t.kind) {
    case 'tag': {
      if (t.value === '*') return ctx.taggedIds(cands);
      for (const r of ctx.tables.node_tag) {
        if (cands.has(r.node_id) && tagMatches(t.value, r.tag)) {
          matched.add(r.node_id);
        }
      }
      const matchingTypes = new Set<number>();
      for (const ty of allTypes(ctx.tables)) {
        for (const dt of defaultTags(ctx.tables, ty.id)) {
          if (tagMatches(t.value, dt)) {
            matchingTypes.add(ty.id);
            break;
          }
        }
      }
      if (matchingTypes.size > 0) {
        for (const i of cands) {
          if (matchingTypes.has(idx.get(i)!.type_id)) matched.add(i);
        }
      }
      return matched;
    }
    case 'type': {
      let ty;
      try {
        ty = findType(ctx.tables, t.value);
      } catch (e) {
        throw new QueryError((e as Error).message);
      }
      const types = new Set(typeSubtree(ctx.tables, ty.id));
      for (const i of cands) {
        if (types.has(idx.get(i)!.type_id)) matched.add(i);
      }
      return matched;
    }
    case 'name': {
      const needle = pyCasefold(t.value);
      for (const i of cands) {
        if (pyCasefold(idx.get(i)!.name).includes(needle)) matched.add(i);
      }
      return matched;
    }
    case 'notes': {
      const needle = pyCasefold(t.value);
      const byId = ctx.nodeById();
      for (const i of cands) {
        const n = byId.get(i);
        if (n && n.notes && pyCasefold(n.notes).includes(needle)) matched.add(i);
      }
      return matched;
    }
    case 'text': {
      const needle = pyCasefold(t.value);
      const byId = ctx.nodeById();
      for (const i of cands) {
        if (pyCasefold(idx.get(i)!.name).includes(needle)) {
          matched.add(i);
        } else {
          const n = byId.get(i);
          if (n && n.notes && pyCasefold(n.notes).includes(needle)) matched.add(i);
        }
      }
      if (matched.size < cands.size) {
        for (const fv of ctx.tables.field_value) {
          if (!cands.has(fv.node_id) || matched.has(fv.node_id)) continue;
          const fd = ctx.defById.get(fv.field_def_id);
          if (fd && (fd.kind === 'string' || fd.kind === 'text') && fv.value_text && pyCasefold(fv.value_text).includes(needle)) {
            matched.add(fv.node_id);
          }
        }
      }
      return matched;
    }
    case 'under': {
      const targets = resolveNodeRef(idx, t.value);
      if (targets.length === 0) {
        throw new QueryError(`under: no node ${JSON.stringify(t.value)}`);
      }
      for (const n of targets) {
        for (const d of idx.descendants(n)) {
          if (cands.has(d)) matched.add(d);
        }
      }
      return matched;
    }
    case 'children': {
      const targets = resolveNodeRef(idx, t.value);
      for (const n of targets) {
        for (const ch of idx.children(n)) {
          if (cands.has(ch)) matched.add(ch);
        }
      }
      return matched;
    }
    case 'path': {
      const targets = resolveNodeRef(idx, t.value);
      for (const n of targets) {
        if (cands.has(n)) matched.add(n);
      }
      return matched;
    }
    case 'is': {
      if (t.value === 'trashed') {
        for (const i of cands) if (idx.isTrashed(i)) matched.add(i);
        return matched;
      }
      if (t.value === 'tagged') return ctx.taggedIds(cands);
      if (t.value === 'leaf') {
        for (const i of cands) if (idx.isLive(i) && !idx.hasChildren(i)) matched.add(i);
        return matched;
      }
      if (t.value === 'root') {
        for (const i of cands) if (idx.isLive(i) && idx.get(i)!.parent_id === null) matched.add(i);
        return matched;
      }
      if (t.value === 'bookmarked') {
        const bms = ctx.bookmarkedIds();
        for (const i of cands) if (bms.has(i)) matched.add(i);
        return matched;
      }
      throw new QueryError(`unknown is:${t.value}`);
    }
    case 'has': {
      const wl = pyCasefold(t.value);
      if (wl === 'notes') {
        const byId = ctx.nodeById();
        for (const i of cands) if (byId.get(i)?.notes) matched.add(i);
      } else if (wl === 'children') {
        for (const i of cands) if (idx.isLive(i) && idx.hasChildren(i)) matched.add(i);
      } else if (wl === 'tag' || wl === 'tags') {
        for (const i of ctx.taggedIds(cands)) matched.add(i);
      }
      for (const { fv } of ctx.fieldRowsByName(t.value)) {
        if (cands.has(fv.node_id)) matched.add(fv.node_id);
      }
      return matched;
    }
    case 'defined': {
      for (const nid of ctx.definedNodeIds(t.value, cands).keys()) matched.add(nid);
      return matched;
    }
    case 'cmp':
      return evalCmp(ctx, t, cands);
  }
}

function cmpDatetimeTs(op: string, nodeDt: Date, raw: string, now: Date): boolean {
  const parsed = parseDateQuery(raw, now);
  if (!parsed) return false;
  if (parsed.kind === 'date') {
    return applyCmpOp(op, dateToOrdinal(localDateOf(nodeDt)), dateToOrdinal(parsed.value));
  }
  return applyCmpOp(op, nodeDt.getTime() / 1000, parsed.value);
}

function evalMetaCmp(
  ctx: EvalCtx,
  fieldL: string,
  op: string,
  raw: string,
  cands: Set<number>,
): Set<number> {
  const out = new Set<number>();
  if (fieldL === 'depth') {
    if (op === '~') {
      const needle = pyCasefold(raw);
      for (const i of cands) {
        if (String(ctx.idx.ancestors(i).length).includes(needle)) out.add(i);
      }
      return out;
    }
    if (!/^[+-]?\d+$/.test(pyStrip(raw))) return out;
    const rhs = Number(pyStrip(raw));
    for (const i of cands) {
      if (applyCmpOp(op, ctx.idx.ancestors(i).length, rhs)) out.add(i);
    }
    return out;
  }

  const byId = ctx.nodeById();
  for (const nid of cands) {
    const n = byId.get(nid);
    if (!n) continue;
    const tsStr = fieldL === 'created' ? n.created_at : n.modified_at;
    if (op === '~') {
      if (pyCasefold(tsStr).includes(pyCasefold(raw))) out.add(nid);
      continue;
    }
    const dt = parseIsoTs(tsStr);
    if (dt && cmpDatetimeTs(op, dt, raw, ctx.now)) out.add(nid);
  }
  return out;
}

function evalFieldRowCmp(
  kind: FieldKind,
  valueText: string,
  valueNum: number | null,
  currencyCode: string | null,
  op: string,
  raw: string,
  now: Date,
): boolean {
  if (op === '~') {
    try {
      const txt = canonicalText(kind, fromStorage(kind, valueText, currencyCode));
      return pyCasefold(txt).includes(pyCasefold(raw));
    } catch {
      return false;
    }
  }
  if (kind === 'string' || kind === 'text' || kind === 'enum' || kind === 'url') {
    return applyCmpOp(op, pyCasefold(valueText), pyCasefold(raw));
  }
  if (kind === 'date') {
    const parsed = parseDateQuery(raw, now);
    if (!parsed || valueNum === null) return false;
    const rhs =
      parsed.kind === 'date'
        ? dateToOrdinal(parsed.value)
        : dateToOrdinal(localDateOf(new Date(parsed.value * 1000)));
    return applyCmpOp(op, valueNum, rhs);
  }
  if (kind === 'datetime') {
    const parsed = parseDateQuery(raw, now);
    if (!parsed) return false;
    if (parsed.kind === 'date') {
      const dt = parseIsoTs(valueText);
      if (!dt) return false;
      return applyCmpOp(op, dateToOrdinal(localDateOf(dt)), dateToOrdinal(parsed.value));
    }
    return valueNum !== null && applyCmpOp(op, valueNum, parsed.value);
  }
  let qVal: unknown;
  try {
    qVal = parseFieldValue(kind, raw);
  } catch {
    return false;
  }
  if (kind === 'currency') {
    const qm = qVal as Money;
    if (HAS_CODE_RE.test(raw) && qm.code !== (currencyCode || '')) return false;
    return applyCmpOp(op, new Decimal(valueText), new Decimal(qm.amount));
  }
  const rhs = toStorage(kind, qVal)[1];
  return valueNum !== null && rhs !== null && applyCmpOp(op, valueNum, rhs);
}

function evalCmp(ctx: EvalCtx, t: TermExpr, cands: Set<number>): Set<number> {
  const field = t.field!;
  const op = t.op!;
  const fieldL = pyCasefold(field);
  if (fieldL === 'created' || fieldL === 'modified' || fieldL === 'depth') {
    return evalMetaCmp(ctx, fieldL, op, t.value, cands);
  }

  const out = new Set<number>();
  const storedPairs = new Set<string>();
  for (const { fv, kind } of ctx.fieldRowsByName(field)) {
    if (!cands.has(fv.node_id)) continue;
    storedPairs.add(`${fv.node_id}:${fv.field_def_id}`);
    if (evalFieldRowCmp(kind, fv.value_text, fv.value_num, fv.currency_code, op, t.value, ctx.now)) {
      out.add(fv.node_id);
    }
  }

  // Unset checkbox fields defined on the node's type/node evaluate as `false`
  const cbDefsByNode = ctx.definedNodeIds(field, cands, 'checkbox');
  if (cbDefsByNode.size > 0) {
    const cbMatches = evalFieldRowCmp('checkbox', 'false', 0, null, op, t.value, ctx.now);
    if (cbMatches) {
      for (const [nid, defs] of cbDefsByNode) {
        if (out.has(nid)) continue;
        if (defs.some((d) => !storedPairs.has(`${nid}:${d.id}`))) {
          out.add(nid);
        }
      }
    }
  }

  return out;
}

// ---- Sorting ----------------------------------------------------------------

/** Python string order (code points). */
const cmpStr = pyCmp;

function sortIds(ctx: EvalCtx, ids: number[], sorts: SortSpec[]): number[] {
  if (ids.length <= 1) return ids;
  let result = ids.slice();
  const idx = ctx.idx;
  const byId = ctx.nodeById();
  const typeNames = ctx.typeNames();

  for (let si = sorts.length - 1; si >= 0; si--) {
    const spec = sorts[si];
    const kl = pyCasefold(spec.key);
    const dir = spec.desc ? -1 : 1;

    if (kl === 'name' || kl === 'type' || kl === 'created' || kl === 'modified' || kl === 'depth') {
      result.sort((a, b) => {
        const ea = idx.get(a)!;
        const eb = idx.get(b)!;
        let c = 0;
        if (kl === 'name') {
          c = cmpStr(pyCasefold(ea.name), pyCasefold(eb.name));
        } else if (kl === 'type') {
          const ta = pyCasefold(typeNames.get(ea.type_id) ?? '');
          const tb = pyCasefold(typeNames.get(eb.type_id) ?? '');
          c = cmpStr(ta, tb) || cmpStr(pyCasefold(ea.name), pyCasefold(eb.name));
        } else if (kl === 'created') {
          c = cmpStr(byId.get(a)?.created_at ?? '', byId.get(b)?.created_at ?? '');
        } else if (kl === 'modified') {
          c = cmpStr(byId.get(a)?.modified_at ?? '', byId.get(b)?.modified_at ?? '');
        } else {
          c = idx.ancestors(a).length - idx.ancestors(b).length;
        }
        return c * dir;
      });
      continue;
    }

    const valMap = new Map<number, { tag: 0; num: number } | { tag: 1; text: string }>();
    for (const { fv } of ctx.fieldRowsByName(spec.key)) {
      if (!valMap.has(fv.node_id)) {
        if (fv.value_num !== null) {
          valMap.set(fv.node_id, { tag: 0, num: fv.value_num });
        } else {
          valMap.set(fv.node_id, { tag: 1, text: pyCasefold(fv.value_text) });
        }
      }
    }
    const idSet = new Set(result);
    for (const nid of ctx.definedNodeIds(spec.key, idSet, 'checkbox').keys()) {
      if (!valMap.has(nid)) {
        valMap.set(nid, { tag: 0, num: 0 });
      }
    }

    const present: number[] = [];
    const missing: number[] = [];
    for (const nid of result) {
      if (valMap.has(nid)) present.push(nid);
      else missing.push(nid);
    }
    present.sort((a, b) => {
      const va = valMap.get(a)!;
      const vb = valMap.get(b)!;
      let c: number;
      if (va.tag !== vb.tag) c = va.tag - vb.tag;
      else if (va.tag === 0 && vb.tag === 0) c = va.num < vb.num ? -1 : va.num > vb.num ? 1 : 0;
      else c = cmpStr((va as { tag: 1; text: string }).text, (vb as { tag: 1; text: string }).text);
      return c * dir;
    });
    result = [...present, ...missing];
  }

  return result;
}


// ---- Grouping (group:KEY) — mirrors group_results in core/query.py ----------

export const NO_TAG_LABEL = '(no tag)';
export const NO_VALUE_LABEL = '(none)';
export const TOP_LEVEL_LABEL = '(top level)';
export const DATE_BUCKETS = ['day', 'week', 'month', 'year'] as const;

/** ISO 8601 week-numbering year and week of a calendar date. */
function isoWeek(y: number, m: number, d: number): [number, number] {
  const dt = new Date(Date.UTC(y, m - 1, d));
  const dow = (dt.getUTCDay() + 6) % 7; // Monday = 0
  dt.setUTCDate(dt.getUTCDate() - dow + 3); // the Thursday of this week
  const isoYear = dt.getUTCFullYear();
  const jan4 = new Date(Date.UTC(isoYear, 0, 4));
  const jan4Thu = new Date(jan4);
  jan4Thu.setUTCDate(jan4.getUTCDate() - ((jan4.getUTCDay() + 6) % 7) + 3);
  return [isoYear, 1 + Math.round((dt.getTime() - jan4Thu.getTime()) / (7 * 86400000))];
}

/** '2026-11-29...' -> its day / ISO week / month / year label (mirrors _date_bucket). */
export function dateBucket(text: string | null | undefined, unit: string): string | null {
  if (!text) return null;
  const m = /^(\d{4})-(\d{2})-(\d{2})/.exec(text);
  if (!m) return null;
  const [y, mo, d] = [Number(m[1]), Number(m[2]), Number(m[3])];
  const probe = new Date(Date.UTC(y, mo - 1, d));
  if (probe.getUTCMonth() !== mo - 1 || probe.getUTCDate() !== d) return null;
  const pad = (n: number, w = 2) => String(n).padStart(w, '0');
  if (unit === 'day') return `${pad(y, 4)}-${pad(mo)}-${pad(d)}`;
  if (unit === 'week') {
    const [wy, w] = isoWeek(y, mo, d);
    return `${pad(wy, 4)}-W${pad(w)}`;
  }
  if (unit === 'month') return `${pad(y, 4)}-${pad(mo)}`;
  return pad(y, 4);
}

export interface ResultGroup {
  /** "#bank #errand", "Task", "(no tag)"... */
  label: string;
  /** the tags (tag/tagset), else [label]; [] for the "none" group */
  keys: string[];
  /** in result order */
  ids: number[];
}

/** Positive #tag patterns of a query (not under NOT or in relational subqueries). */
export function queryTagPatterns(expr: Expr | null): string[] {
  const out: string[] = [];
  const walk = (e: Expr | null) => {
    if (!e) return;
    if (e.node === 'term') {
      if (e.kind === 'tag' && !out.includes(e.value)) out.push(e.value);
    } else if (e.node === 'and' || e.node === 'or') {
      e.items.forEach(walk);
    }
  };
  walk(expr);
  return out;
}

/** Python-style ordering of sort keys (numbers, strings, arrays). */
type GKey = number | string | GKey[];
function cmpGKey(a: GKey, b: GKey): number {
  if (Array.isArray(a) && Array.isArray(b)) {
    for (let i = 0; i < Math.min(a.length, b.length); i++) {
      const c = cmpGKey(a[i], b[i]);
      if (c !== 0) return c;
    }
    return a.length - b.length;
  }
  if (typeof a === 'number' && typeof b === 'number') return a - b;
  return pyCmp(String(a), String(b));
}

const fold = pyCasefold;

/**
 * Split query results into groups for `parsed.group`: `tag` (one group per
 * matching tag), `tagset` (exact set of matching tags, most tags first),
 * `type`, `parent`, or a field name (one group per value). Groups keep the
 * results' order inside; the "none" group comes last.
 */
export function groupResults(
  tables: DbTables,
  parsed: ParsedQuery,
  ids: number[],
  opts?: { index?: NodeIndex },
): ResultGroup[] {
  const spec = parsed.group;
  if (!spec) return [{ label: '', keys: [], ids: [...ids] }];
  const idx = opts?.index ?? new NodeIndex(tables.node);
  const ctx = new EvalCtx(tables, idx, new Date());
  const key = fold(spec.key);
  const buckets = new Map<string, { label: string; keys: string[]; ids: number[]; sk: GKey }>();
  const none: number[] = [];
  let noneLabel = NO_VALUE_LABEL;
  const add = (k: string, nid: number, label: string, keys: string[], sk: GKey) => {
    let b = buckets.get(k);
    if (!b) {
      b = { label, keys, ids: [], sk };
      buckets.set(k, b);
    }
    b.ids.push(nid);
  };

  if (key === 'tag' || key === 'tags' || key === 'tagset') {
    noneLabel = NO_TAG_LABEL;
    const pats = queryTagPatterns(parsed.expr);
    const want = new Set(ids);
    const nodeTags = new Map<number, Set<string>>(ids.map((i) => [i, new Set<string>()]));
    for (const r of tables.node_tag) if (want.has(r.node_id)) nodeTags.get(r.node_id)!.add(r.tag);
    const typeTags = new Map<number, Set<string>>();
    for (const i of ids) {
      const tid = idx.get(i)!.type_id;
      if (!typeTags.has(tid)) typeTags.set(tid, defaultTags(tables, tid));
      for (const t of typeTags.get(tid)!) nodeTags.get(i)!.add(t);
    }
    for (const nid of ids) {
      const tags = [...nodeTags.get(nid)!]
        .filter((t) => pats.length === 0 || pats.some((p) => tagMatches(p, t)))
        .sort(cmpGKey);
      if (tags.length === 0) none.push(nid);
      else if (key === 'tagset') add(JSON.stringify(tags), nid, tags.map((t) => '#' + t).join(' '), tags, [-tags.length, tags]);
      else for (const t of tags) add(JSON.stringify([t]), nid, '#' + t, [t], t);
    }
  } else if (key.split('/')[0] === 'ancestor') {
    const arg = key.includes('/') ? key.slice(key.indexOf('/') + 1) : '';
    const level = /^\d+$/.test(arg) ? Number(arg) : arg ? 0 : 1;
    if (level < 1) throw new QueryError('group:ancestor/N needs a depth N of 1 or more (1 = top level)');
    noneLabel = `(above level ${level})`;
    for (const nid of ids) {
      const chain = [...idx.ancestors(nid).reverse(), nid]; // top level first
      if (chain.length < level) {
        none.push(nid);
        continue;
      }
      const a = chain[level - 1];
      const path = idx.path(a);
      add(String(a), nid, path, [path], idx.isLive(a) ? idx.orderKey(a) : [1 << 30, a]);
    }
  } else if (key === 'created' || key === 'modified' || (key.includes('/') && !hasField(tables, spec.key))) {
    // date buckets: FIELD/unit, created[/unit], modified[/unit] (default: day)
    const cut = spec.key.lastIndexOf('/');
    const base = cut >= 0 ? spec.key.slice(0, cut) : spec.key;
    const unit = cut >= 0 ? fold(spec.key.slice(cut + 1)) : 'day';
    if (!(DATE_BUCKETS as readonly string[]).includes(unit)) {
      throw new QueryError(`group: unknown date bucket '${unit}' (use day, week, month or year)`);
    }
    const texts = new Map<number, string>();
    const bl = fold(base);
    if (bl === 'created' || bl === 'modified') {
      const byId = ctx.nodeById();
      for (const i of ids) {
        const n = byId.get(i);
        if (n) texts.set(i, bl === 'created' ? n.created_at : n.modified_at);
      }
    } else {
      const rows = ctx.fieldRowsByName(base);
      if (rows.length === 0 && !hasField(tables, base)) throw new QueryError(`group: no field named '${base}'`);
      for (const { fv, kind } of rows) {
        if (kind !== 'date' && kind !== 'datetime') {
          throw new QueryError(`group: '${base}' is not a date field (buckets need date or datetime)`);
        }
        if (!texts.has(fv.node_id)) texts.set(fv.node_id, fv.value_text);
      }
    }
    for (const nid of ids) {
      const b = dateBucket(texts.get(nid), unit);
      if (b === null) none.push(nid);
      else add(b, nid, b, [b], b);
    }
  } else if (key === 'type') {
    const names = ctx.typeNames();
    for (const nid of ids) {
      const tid = idx.get(nid)!.type_id;
      const name = names.get(tid) ?? '';
      add(String(tid), nid, name, [name], [fold(name), tid]);
    }
  } else if (key === 'parent') {
    for (const nid of ids) {
      const p = idx.get(nid)!.parent_id;
      if (p === null) add('top', nid, TOP_LEVEL_LABEL, [TOP_LEVEL_LABEL], []);
      else {
        const path = idx.path(p);
        add(String(p), nid, path, [path], idx.isLive(p) ? idx.orderKey(p) : [1 << 30, p]);
      }
    }
  } else {
    if (!hasField(tables, spec.key)) {
      throw new QueryError(`group: no field named '${spec.key}' (use tag, tagset, type, parent or a field name)`);
    }
    const vals = new Map<number, { sk: GKey; text: string }>();
    for (const { fv } of ctx.fieldRowsByName(spec.key)) {
      if (!vals.has(fv.node_id)) {
        const text = fv.value_text;
        vals.set(fv.node_id, { sk: fv.value_num !== null && fv.value_num !== undefined ? [0, fv.value_num] : [1, fold(text)], text });
      }
    }
    for (const nid of ctx.definedNodeIds(spec.key, new Set(ids), 'checkbox').keys()) {
      if (!vals.has(nid)) vals.set(nid, { sk: [0, 0], text: 'false' });
    }
    for (const nid of ids) {
      const v = vals.get(nid);
      if (!v) none.push(nid);
      else add(JSON.stringify(v.text), nid, v.text, [v.text], v.sk);
    }
  }

  const ordered = [...buckets.values()].sort((a, b) => cmpGKey(a.sk, b.sk) * (spec.desc ? -1 : 1));
  const out: ResultGroup[] = ordered.map((b) => ({ label: b.label, keys: b.keys, ids: b.ids }));
  if (none.length) out.push({ label: noneLabel, keys: [], ids: none });
  return out;
}

function hasField(tables: DbTables, name: string): boolean {
  const k = pyCasefold(name);
  return tables.field_def.some((d) => pyCasefold(d.name) === k);
}

/** runQuery split by its group: directive; null when it has none. */
export function runGroupedQuery(
  tables: DbTables,
  text: string,
  opts?: { index?: NodeIndex; root?: number | null; now?: Date },
): ResultGroup[] | null {
  const now = opts?.now ?? new Date();
  const expanded = expandDateTemplates(text, now);
  const parsed = parseQuery(expanded);
  if (!parsed.group) return null;
  return groupResults(tables, parsed, runQuery(tables, expanded, { ...opts, now }), { index: opts?.index });
}

// ---- full-text highlighted snippets (mirrors core/query.py) -----------------

export interface SearchTerm {
  /** 'any' (text:), 'notes' (notes:), or 'field:<casefolded_name>' (field~) */
  scope: string;
  needle: string;
}

export interface Snippet {
  /** 'notes' or field display name */
  source: string;
  text: string;
  spans: [number, number][];
}

export interface TextPart {
  text: string;
  hit: boolean;
}

export function extractSearchTerms(parsed: ParsedQuery): SearchTerm[] {
  const out: SearchTerm[] = [];
  const seen = new Set<string>();
  const walk = (e: Expr | null): void => {
    if (!e || e.node === 'not' || e.node === 'rel' || e.node === 'sort') return;
    if (e.node === 'and' || e.node === 'or') {
      for (const item of e.items) walk(item);
      return;
    }
    if (e.node === 'term') {
      const val = e.value;
      if (!val) return;
      if (e.kind === 'text') {
        const key = `any\0${pyCasefold(val)}`;
        if (!seen.has(key)) {
          seen.add(key);
          out.push({ scope: 'any', needle: val });
        }
      } else if (e.kind === 'notes') {
        const key = `notes\0${pyCasefold(val)}`;
        if (!seen.has(key)) {
          seen.add(key);
          out.push({ scope: 'notes', needle: val });
        }
      } else if (e.kind === 'cmp' && e.op === '~' && e.field) {
        const scope = `field:${pyCasefold(e.field)}`;
        const key = `${scope}\0${pyCasefold(val)}`;
        if (!seen.has(key)) {
          seen.add(key);
          out.push({ scope, needle: val });
        }
      }
    }
  };
  walk(parsed.expr);
  return out;
}

function escapeRegExp(s: string): string {
  return s.replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
}

export function findHighlightSpans(text: string, needles: string[]): [number, number][] {
  const raw: [number, number][] = [];
  for (const needle of needles) {
    if (!needle) continue;
    const rx = new RegExp(escapeRegExp(needle), 'giu');
    let m: RegExpExecArray | null;
    while ((m = rx.exec(text)) !== null) {
      if (m[0].length > 0) raw.push([m.index, m.index + m[0].length]);
      else rx.lastIndex++;
    }
  }
  if (raw.length === 0) return [];
  raw.sort((a, b) => a[0] - b[0] || a[1] - b[1]);
  const merged: [number, number][] = [raw[0]];
  for (let i = 1; i < raw.length; i++) {
    const [s, e] = raw[i];
    const last = merged[merged.length - 1];
    if (s <= last[1]) last[1] = Math.max(last[1], e);
    else merged.push([s, e]);
  }
  return merged;
}

export function splitHighlightParts(text: string, spans: [number, number][]): TextPart[] {
  if (spans.length === 0) return [{ text, hit: false }];
  const parts: TextPart[] = [];
  let pos = 0;
  for (const [s, e] of spans) {
    if (s > pos) parts.push({ text: text.slice(pos, s), hit: false });
    if (e > s) parts.push({ text: text.slice(s, e), hit: true });
    pos = e;
  }
  if (pos < text.length) parts.push({ text: text.slice(pos), hit: false });
  return parts;
}

function excerptFromText(raw: string, needles: string[], maxLen = 120): { text: string; spans: [number, number][] } | null {
  const foldedNeedles = needles.filter(Boolean).map((n) => pyCasefold(n));
  if (foldedNeedles.length === 0) return null;
  const rawFold = pyCasefold(raw);
  if (!foldedNeedles.some((fn) => rawFold.includes(fn))) return null;

  let chosen: string | null = null;
  for (const line of raw.split(/\r?\n/)) {
    const stripped = line.replace(/\s+/g, ' ').trim();
    if (!stripped) continue;
    const lf = pyCasefold(stripped);
    if (foldedNeedles.some((fn) => lf.includes(fn))) {
      chosen = stripped;
      break;
    }
  }
  if (chosen === null) chosen = raw.replace(/\s+/g, ' ').trim();

  const spans = findHighlightSpans(chosen, needles);
  if (chosen.length <= maxLen) return { text: chosen, spans };

  const firstStart = spans.length > 0 ? spans[0][0] : 0;
  let winStart = Math.max(0, firstStart - Math.floor(maxLen / 3));
  let winEnd = Math.min(chosen.length, winStart + maxLen);
  if (winEnd - winStart < maxLen) winStart = Math.max(0, winEnd - maxLen);

  if (winStart > 0) {
    const sp = chosen.indexOf(' ', winStart);
    if (sp !== -1 && sp < Math.min(chosen.length, winStart + 12) && sp < firstStart) {
      winStart = sp + 1;
    }
  }
  if (winEnd < chosen.length) {
    const lo = Math.max(winStart, winEnd - 12);
    const sp = winEnd > 0 ? chosen.lastIndexOf(' ', winEnd - 1) : -1;
    const lastMatchEnd = spans.length > 0 ? spans[0][1] : winStart;
    if (sp !== -1 && sp >= lo && sp >= lastMatchEnd) {
      winEnd = sp;
    }
  }

  const lead = winStart > 0 ? '…' : '';
  const tail = winEnd < chosen.length ? '…' : '';
  const clipped = lead + chosen.slice(winStart, winEnd).trim() + tail;
  return { text: clipped, spans: findHighlightSpans(clipped, needles) };
}

export function matchSnippet(
  tables: DbTables,
  nodeId: number,
  terms: SearchTerm[],
  maxLen = 120,
): Snippet | null {
  if (terms.length === 0) return null;
  const noteNeedles = terms.filter((t) => t.scope === 'any' || t.scope === 'notes').map((t) => t.needle);
  if (noteNeedles.length > 0) {
    const row = tables.node.find((n) => n.id === nodeId);
    if (row && row.notes) {
      const ex = excerptFromText(row.notes, noteNeedles, maxLen);
      if (ex) return { source: 'notes', text: ex.text, spans: ex.spans };
    }
  }

  const anyNeedles = terms.filter((t) => t.scope === 'any').map((t) => t.needle);
  const fieldNeedles = new Map<string, string[]>();
  for (const t of terms) {
    if (t.scope.startsWith('field:')) {
      const k = t.scope.slice(6);
      const arr = fieldNeedles.get(k);
      if (arr) arr.push(t.needle);
      else fieldNeedles.set(k, [t.needle]);
    }
  }

  if (anyNeedles.length > 0 || fieldNeedles.size > 0) {
    const defById = new Map(tables.field_def.map((d) => [d.id, d]));
    const rows = tables.field_value
      .filter((fv) => fv.node_id === nodeId && Boolean(fv.value_text))
      .map((fv) => ({ fv, fd: defById.get(fv.field_def_id) }))
      .filter((x): x is { fv: DbTables['field_value'][number]; fd: DbTables['field_def'][number] } => Boolean(x.fd))
      .sort((a, b) => a.fd.position - b.fd.position || a.fd.id - b.fd.id);
    for (const { fv, fd } of rows) {
      const needles: string[] = [];
      if ((fd.kind === 'string' || fd.kind === 'text') && anyNeedles.length > 0) {
        needles.push(...anyNeedles);
      }
      const fn = fieldNeedles.get(pyCasefold(fd.name));
      if (fn) needles.push(...fn);
      if (needles.length === 0) continue;
      const ex = excerptFromText(fv.value_text, needles, maxLen);
      if (ex) return { source: fd.name, text: ex.text, spans: ex.spans };
    }
  }
  return null;
}
