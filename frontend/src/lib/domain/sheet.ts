/**
 * Spreadsheet data model, formula parser/evaluator, and structural operations.
 * 1:1 TypeScript port of `src/treenode/core/sheet.py`.
 *
 * Stored inside a `spreadsheet` field's `value_text` as sparse JSON:
 *   {"v":1,"cells":{"A1":"Item","B1":"Cost","B4":"=SUM(B2:B3)"},"col_widths":{"A":16}}
 */

import Decimal from 'decimal.js';
import { pyCasefold, pyCmp, pySplit } from './pystr';

// Match Python's default Decimal precision (28 significant digits)
export const Dec = Decimal.clone({ precision: 28, rounding: Decimal.ROUND_HALF_EVEN });
export type DecInstance = InstanceType<typeof Dec>;

export const FORMAT_VERSION = 1;
export const MAX_ROWS = 10_000;
export const MAX_COLS = 702; // A..ZZ
export const MAX_CELL_STRING = 10_000;
export const DEFAULT_COL_WIDTH = 12;
export const MIN_COL_WIDTH = 4;
export const MAX_COL_WIDTH = 60;

export class SheetValidationError extends Error {
  constructor(message: string) {
    super(message);
    this.name = 'SheetValidationError';
  }
}

// =============================================================================
// Coordinates
// =============================================================================

const COORD_RE = /^([A-Za-z]{1,2})([1-9][0-9]*)$/;
const REF_RE = /^(\$?)([A-Za-z]{1,2})(\$?)([1-9][0-9]*)$/;
const NUM_RE =
  /^[+-]?(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?(?:[eE][+-]?\d+)?$|^[+-]?\.\d+(?:[eE][+-]?\d+)?$/;
const PCT_RE = /^[+-]?(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?%$|^[+-]?\.\d+%$/;

export function colToIndex(col: string): number {
  const c = col.toUpperCase();
  if (!c || c.length > 2 || !/^[A-Z]+$/.test(c)) {
    throw new SheetValidationError(`invalid column: '${col}'`);
  }
  let idx = 0;
  for (let i = 0; i < c.length; i++) {
    idx = idx * 26 + (c.charCodeAt(i) - 65 + 1);
  }
  idx -= 1;
  if (idx < 0 || idx >= MAX_COLS) {
    throw new SheetValidationError(`column out of range: '${col}'`);
  }
  return idx;
}

export function indexToCol(idx: number): string {
  if (idx < 0 || idx >= MAX_COLS) {
    throw new SheetValidationError(`column index out of range: ${idx}`);
  }
  let n = idx + 1;
  const chars: string[] = [];
  while (n > 0) {
    const rem = (n - 1) % 26;
    n = Math.floor((n - 1) / 26);
    chars.push(String.fromCharCode(65 + rem));
  }
  return chars.reverse().join('');
}

export function parseCoord(coord: string): [number, number] {
  const m = COORD_RE.exec(coord.trim());
  if (!m) {
    throw new SheetValidationError(`invalid cell coordinate: '${coord}'`);
  }
  const col = colToIndex(m[1]);
  const row = parseInt(m[2], 10) - 1;
  if (row < 0 || row >= MAX_ROWS) {
    throw new SheetValidationError(`row out of range: '${coord}'`);
  }
  return [row, col];
}

export function formatCoord(row: number, col: number): string {
  if (row < 0 || row >= MAX_ROWS || col < 0 || col >= MAX_COLS) {
    throw new SheetValidationError(`coordinate out of range: (${row}, ${col})`);
  }
  return `${indexToCol(col)}${row + 1}`;
}

export class CellRef {
  readonly row: number;
  readonly col: number;
  readonly absRow: boolean;
  readonly absCol: boolean;

  constructor(row: number, col: number, absRow = false, absCol = false) {
    this.row = row;
    this.col = col;
    this.absRow = absRow;
    this.absCol = absCol;
  }

  format(): string {
    const c = (this.absCol ? '$' : '') + indexToCol(this.col);
    const r = (this.absRow ? '$' : '') + String(this.row + 1);
    return c + r;
  }

  get coord(): string {
    return formatCoord(this.row, this.col);
  }
}

export function parseRef(text: string): CellRef | null {
  const m = REF_RE.exec(text);
  if (!m) return null;
  let col: number;
  try {
    col = colToIndex(m[2]);
  } catch {
    return null;
  }
  const row = parseInt(m[4], 10) - 1;
  if (row < 0 || row >= MAX_ROWS) return null;
  return new CellRef(row, col, Boolean(m[3]), Boolean(m[1]));
}

export function formatPointRef(
  r1: number,
  c1: number,
  r2: number | null = null,
  c2: number | null = null,
  absMode = 0,
): string {
  const mode = ((absMode % 4) + 4) % 4;
  const absCol = mode === 1 || mode === 3;
  const absRow = mode === 1 || mode === 2;
  if (r2 === null || c2 === null || (r1 === r2 && c1 === c2)) {
    return new CellRef(r1, c1, absRow, absCol).format();
  }
  const loR = Math.min(r1, r2);
  const hiR = Math.max(r1, r2);
  const loC = Math.min(c1, c2);
  const hiC = Math.max(c1, c2);
  const a = new CellRef(loR, loC, absRow, absCol).format();
  const b = new CellRef(hiR, hiC, absRow, absCol).format();
  return `${a}:${b}`;
}

export function inStringAt(text: string, pos: number): boolean {
  let inStr = false;
  let i = 0;
  const limit = Math.min(pos, text.length);
  while (i < limit) {
    if (text[i] === '"') {
      if (inStr && i + 1 < limit && text[i + 1] === '"') {
        i += 2;
        continue;
      }
      inStr = !inStr;
    }
    i += 1;
  }
  return inStr;
}

const REF_TRIGGER_CHARS = '=(,+-*/^&<>:';

export function formulaExpectsRef(text: string, cursor: number): boolean {
  if (!text.startsWith('=') || cursor <= 0) return false;
  if (inStringAt(text, cursor)) return false;
  const before = text.slice(0, cursor).trimEnd();
  if (!before) return false;
  return REF_TRIGGER_CHARS.includes(before[before.length - 1]);
}

export function closeUnmatchedParens(text: string): string {
  if (!text.startsWith('=')) return text;
  let depth = 0;
  let inStr = false;
  let i = 1;
  const n = text.length;
  while (i < n) {
    const ch = text[i];
    if (ch === '"') {
      if (inStr && i + 1 < n && text[i + 1] === '"') {
        i += 2;
        continue;
      }
      inStr = !inStr;
    } else if (!inStr) {
      if (ch === '(') depth += 1;
      else if (ch === ')') depth = Math.max(0, depth - 1);
    }
    i += 1;
  }
  return depth > 0 ? text + ')'.repeat(depth) : text;
}

function nextAbsMode(ref: CellRef): number {
  if (!ref.absCol && !ref.absRow) return 1; // $A$1
  if (ref.absCol && ref.absRow) return 2; // A$1
  if (!ref.absCol && ref.absRow) return 3; // $A1
  return 0; // A1
}

export function cycleRefAtCursor(text: string, cursor: number): [string, number] | null {
  if (!text.startsWith('=') || cursor < 1) return null;
  const body = text.slice(1);
  let tokens: Token[];
  try {
    tokens = tokenizeFormula(body);
  } catch {
    return null;
  }
  const rel = cursor - 1;
  let i = 0;
  while (i < tokens.length) {
    const tok = tokens[i];
    if (tok.kind === 'REF') {
      const ref1 = parseRef(tok.text)!;
      if (
        i + 2 < tokens.length &&
        tokens[i + 1].kind === 'COLON' &&
        tokens[i + 2].kind === 'REF'
      ) {
        const ref2 = parseRef(tokens[i + 2].text)!;
        const spanStart = tok.start;
        const spanEnd = tokens[i + 2].end;
        if (spanStart <= rel && rel <= spanEnd) {
          const mode = nextAbsMode(ref1);
          const absCol = mode === 1 || mode === 3;
          const absRow = mode === 1 || mode === 2;
          const rep =
            new CellRef(ref1.row, ref1.col, absRow, absCol).format() +
            ':' +
            new CellRef(ref2.row, ref2.col, absRow, absCol).format();
          const newText = '=' + body.slice(0, spanStart) + rep + body.slice(spanEnd);
          return [newText, 1 + spanStart + rep.length];
        }
        i += 3;
        continue;
      }
      if (tok.start <= rel && rel <= tok.end) {
        const mode = nextAbsMode(ref1);
        const absCol = mode === 1 || mode === 3;
        const absRow = mode === 1 || mode === 2;
        const rep = new CellRef(ref1.row, ref1.col, absRow, absCol).format();
        const newText = '=' + body.slice(0, tok.start) + rep + body.slice(tok.end);
        return [newText, 1 + tok.start + rep.length];
      }
    }
    i += 1;
  }
  return null;
}

// =============================================================================
// Values & Errors
// =============================================================================

export class CellError {
  readonly code: string;
  constructor(code: string) {
    this.code = code;
  }
  toString(): string {
    return this.code;
  }
}

export const ERR_DIV0 = new CellError('#DIV/0!');
export const ERR_CYCLE = new CellError('#CYCLE!');
export const ERR_REF = new CellError('#REF!');
export const ERR_NAME = new CellError('#NAME!');
export const ERR_VALUE = new CellError('#VALUE!');
export const ERR_NUM = new CellError('#NUM!');
export const ERR_ERROR = new CellError('#ERROR!');

export const ERROR_CODES = new Set([
  '#DIV/0!',
  '#CYCLE!',
  '#REF!',
  '#NAME!',
  '#VALUE!',
  '#NUM!',
  '#ERROR!',
]);

export type CellValue = DecInstance | boolean | string | CellError | null;

function isDec(v: unknown): v is DecInstance {
  return Decimal.isDecimal(v);
}

export function parseLiteral(raw: string): DecInstance | boolean | string | null {
  if (raw === '') return null;
  if (raw.startsWith("'")) return raw.slice(1);
  const s = raw.trim();
  if (!s) return raw;
  const up = s.toUpperCase();
  if (up === 'TRUE') return true;
  if (up === 'FALSE') return false;
  if (PCT_RE.test(s)) {
    try {
      const d = new Dec(s.slice(0, -1).replace(/,/g, '')).div(100);
      if (d.isFinite() && d.e < 100) return d;
    } catch {
      // fall through
    }
  }
  if (NUM_RE.test(s)) {
    try {
      const d = new Dec(s.replace(/,/g, ''));
      if (d.isFinite() && d.e < 100) return d;
    } catch {
      // fall through
    }
  }
  return raw;
}

export function formatDecimal(d: DecInstance): string {
  if (!d.isFinite()) return ERR_NUM.code;
  if (d.isZero()) return '0';
  let cur = d;
  try {
    if (cur.decimalPlaces() > 10) {
      cur = cur.toDecimalPlaces(10, Decimal.ROUND_HALF_UP);
    }
  } catch {
    return ERR_NUM.code;
  }
  if (cur.isZero()) return '0';
  const abs = cur.abs();
  if (abs.gte('1e15') || abs.lt('1e-9')) {
    // Match Python `f"{d.normalize():g}"` (lowercase e, trim trailing fractional zeros)
    const expStr = cur.toExponential();
    const [mant, expPart] = expStr.split('e');
    const cleanMant = mant.includes('.') ? mant.replace(/\.?0+$/, '') : mant;
    const expNum = parseInt(expPart, 10);
    const sign = expNum >= 0 ? '+' : '-';
    const absExp = String(Math.abs(expNum)).padStart(2, '0');
    return `${cleanMant}e${sign}${absExp}`;
  }
  let s = cur.toFixed();
  if (s.includes('.')) {
    s = s.replace(/0+$/, '').replace(/\.$/, '');
  }
  return s === '-0' ? '0' : s;
}

export function formatCellValue(val: CellValue): string {
  if (val === null || val === undefined) return '';
  if (val instanceof CellError) return val.code;
  if (typeof val === 'boolean') return val ? 'TRUE' : 'FALSE';
  if (isDec(val)) return formatDecimal(val);
  return String(val);
}

export interface CellEval {
  coord: string;
  raw: string;
  value: CellValue;
  display: string;
  is_formula: boolean;
  is_number: boolean;
  is_error: boolean;
}

// =============================================================================
// Formula Tokenizer
// =============================================================================

export type TokenKind =
  | 'NUMBER'
  | 'STRING'
  | 'IDENT'
  | 'REF'
  | 'ERROR'
  | 'OP'
  | 'LPAREN'
  | 'RPAREN'
  | 'COMMA'
  | 'COLON'
  | 'EOF';

export interface Token {
  kind: TokenKind;
  text: string;
  start: number;
  end: number;
}

const ERR_TOK_RE = /#[A-Z0-9/]+!/iy;
const TOK_NUM_RE = /(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?/y;
const TOK_IDENT_RE = /\$?[A-Za-z_][A-Za-z0-9_$]*/y;

export function tokenizeFormula(src: string): Token[] {
  const tokens: Token[] = [];
  let i = 0;
  const n = src.length;
  while (i < n) {
    const ch = src[i];
    if (/\s/.test(ch)) {
      i += 1;
      continue;
    }
    if (ch === '"') {
      const start = i;
      i += 1;
      const buf: string[] = [];
      let closed = false;
      while (i < n) {
        if (src[i] === '"') {
          if (i + 1 < n && src[i + 1] === '"') {
            buf.push('"');
            i += 2;
          } else {
            i += 1;
            closed = true;
            break;
          }
        } else {
          buf.push(src[i]);
          i += 1;
        }
      }
      if (!closed) throw new SheetValidationError('unterminated string literal');
      tokens.push({ kind: 'STRING', text: buf.join(''), start, end: i });
      continue;
    }
    if (ch === '#') {
      ERR_TOK_RE.lastIndex = i;
      const m = ERR_TOK_RE.exec(src);
      if (m && ERROR_CODES.has(m[0].toUpperCase())) {
        const end = i + m[0].length;
        tokens.push({ kind: 'ERROR', text: m[0].toUpperCase(), start: i, end });
        i = end;
        continue;
      }
      throw new SheetValidationError(`unexpected character '#' at ${i}`);
    }
    if ((ch >= '0' && ch <= '9') || (ch === '.' && i + 1 < n && src[i + 1] >= '0' && src[i + 1] <= '9')) {
      TOK_NUM_RE.lastIndex = i;
      const m = TOK_NUM_RE.exec(src)!;
      const end = i + m[0].length;
      tokens.push({ kind: 'NUMBER', text: m[0], start: i, end });
      i = end;
      continue;
    }
    if (ch === '$' || (ch >= 'A' && ch <= 'Z') || (ch >= 'a' && ch <= 'z') || ch === '_') {
      TOK_IDENT_RE.lastIndex = i;
      const m = TOK_IDENT_RE.exec(src);
      if (m) {
        const text = m[0];
        const end = i + text.length;
        let j = end;
        while (j < n && /\s/.test(src[j])) j += 1;
        const isCall = j < n && src[j] === '(';
        if (!isCall && parseRef(text) !== null) {
          tokens.push({ kind: 'REF', text, start: i, end });
        } else {
          tokens.push({ kind: 'IDENT', text, start: i, end });
        }
        i = end;
        continue;
      }
      throw new SheetValidationError(`unexpected character '${ch}' at ${i}`);
    }
    const two = src.slice(i, i + 2);
    if (two === '<=' || two === '>=' || two === '<>' || two === '!=' || two === '==') {
      tokens.push({ kind: 'OP', text: two, start: i, end: i + 2 });
      i += 2;
      continue;
    }
    if ('+-*/^&=<>%'.includes(ch)) {
      tokens.push({ kind: 'OP', text: ch, start: i, end: i + 1 });
      i += 1;
      continue;
    }
    if (ch === '(') {
      tokens.push({ kind: 'LPAREN', text: ch, start: i, end: i + 1 });
      i += 1;
      continue;
    }
    if (ch === ')') {
      tokens.push({ kind: 'RPAREN', text: ch, start: i, end: i + 1 });
      i += 1;
      continue;
    }
    if (ch === ',') {
      tokens.push({ kind: 'COMMA', text: ch, start: i, end: i + 1 });
      i += 1;
      continue;
    }
    if (ch === ':') {
      tokens.push({ kind: 'COLON', text: ch, start: i, end: i + 1 });
      i += 1;
      continue;
    }
    throw new SheetValidationError(`unexpected character '${ch}' at ${i}`);
  }
  tokens.push({ kind: 'EOF', text: '', start: n, end: n });
  return tokens;
}

// =============================================================================
// AST Nodes & Recursive-Descent Parser
// =============================================================================

type AstNode =
  | { type: 'num'; value: DecInstance }
  | { type: 'str'; value: string }
  | { type: 'bool'; value: boolean }
  | { type: 'err'; error: CellError }
  | { type: 'ref'; ref: CellRef }
  | { type: 'range'; start: CellRef; end: CellRef }
  | { type: 'unary'; op: string; operand: AstNode }
  | { type: 'bin'; op: string; left: AstNode; right: AstNode }
  | { type: 'call'; name: string; args: AstNode[] };

class Parser {
  private static readonly MAX_DEPTH = 100;
  private tokens: Token[];
  private pos = 0;
  private depth = 0;

  constructor(tokens: Token[]) {
    this.tokens = tokens;
  }

  private enter(): void {
    this.depth += 1;
    if (this.depth > Parser.MAX_DEPTH) {
      throw new SheetValidationError('formula nesting too deep');
    }
  }

  private leave(): void {
    this.depth -= 1;
  }

  private peek(offset = 0): Token {
    const i = this.pos + offset;
    return i < this.tokens.length ? this.tokens[i] : this.tokens[this.tokens.length - 1];
  }

  private consume(kind?: TokenKind): Token {
    const tok = this.peek();
    if (kind !== undefined && tok.kind !== kind) {
      throw new SheetValidationError(`expected ${kind}, got ${tok.kind} ('${tok.text}')`);
    }
    this.pos += 1;
    return tok;
  }

  parse(): AstNode {
    const node = this.comparison();
    if (this.peek().kind !== 'EOF') {
      throw new SheetValidationError(`unexpected token '${this.peek().text}'`);
    }
    return node;
  }

  private comparison(): AstNode {
    let left = this.concat();
    while (
      this.peek().kind === 'OP' &&
      ['=', '==', '<>', '!=', '<', '<=', '>', '>='].includes(this.peek().text)
    ) {
      const op = this.consume().text;
      const right = this.concat();
      left = { type: 'bin', op, left, right };
    }
    return left;
  }

  private concat(): AstNode {
    let left = this.additive();
    while (this.peek().kind === 'OP' && this.peek().text === '&') {
      const op = this.consume().text;
      const right = this.additive();
      left = { type: 'bin', op, left, right };
    }
    return left;
  }

  private additive(): AstNode {
    let left = this.multiplicative();
    while (this.peek().kind === 'OP' && (this.peek().text === '+' || this.peek().text === '-')) {
      const op = this.consume().text;
      const right = this.multiplicative();
      left = { type: 'bin', op, left, right };
    }
    return left;
  }

  private multiplicative(): AstNode {
    let left = this.unary();
    while (this.peek().kind === 'OP' && (this.peek().text === '*' || this.peek().text === '/')) {
      const op = this.consume().text;
      const right = this.unary();
      left = { type: 'bin', op, left, right };
    }
    return left;
  }

  private unary(): AstNode {
    if (this.peek().kind === 'OP' && (this.peek().text === '+' || this.peek().text === '-')) {
      const op = this.consume().text;
      return { type: 'unary', op, operand: this.unary() };
    }
    return this.power();
  }

  private power(): AstNode {
    const left = this.postfix();
    if (this.peek().kind === 'OP' && this.peek().text === '^') {
      this.consume();
      const right = this.unary();
      return { type: 'bin', op: '^', left, right };
    }
    return left;
  }

  private postfix(): AstNode {
    let node = this.primary();
    while (this.peek().kind === 'OP' && this.peek().text === '%') {
      this.consume();
      node = { type: 'unary', op: '%', operand: node };
    }
    return node;
  }

  private primary(): AstNode {
    const tok = this.peek();
    if (tok.kind === 'NUMBER') {
      this.consume();
      try {
        return { type: 'num', value: new Dec(tok.text) };
      } catch {
        throw new SheetValidationError(`bad number: ${tok.text}`);
      }
    }
    if (tok.kind === 'STRING') {
      this.consume();
      return { type: 'str', value: tok.text };
    }
    if (tok.kind === 'ERROR') {
      this.consume();
      return { type: 'err', error: new CellError(tok.text) };
    }
    if (tok.kind === 'REF') {
      this.consume();
      const ref = parseRef(tok.text)!;
      if (this.peek().kind === 'COLON') {
        this.consume('COLON');
        const tok2 = this.consume('REF');
        const ref2 = parseRef(tok2.text)!;
        return { type: 'range', start: ref, end: ref2 };
      }
      return { type: 'ref', ref };
    }
    if (tok.kind === 'IDENT') {
      this.consume();
      const up = tok.text.toUpperCase();
      if (this.peek().kind === 'LPAREN') {
        this.consume('LPAREN');
        this.enter();
        try {
          const args: AstNode[] = [];
          if (this.peek().kind !== 'RPAREN') {
            args.push(this.comparison());
            while (this.peek().kind === 'COMMA') {
              this.consume('COMMA');
              args.push(this.comparison());
            }
          }
          this.consume('RPAREN');
          return { type: 'call', name: up, args };
        } finally {
          this.leave();
        }
      }
      if (up === 'TRUE') return { type: 'bool', value: true };
      if (up === 'FALSE') return { type: 'bool', value: false };
      return { type: 'err', error: ERR_NAME };
    }
    if (tok.kind === 'LPAREN') {
      this.consume('LPAREN');
      this.enter();
      try {
        const expr = this.comparison();
        this.consume('RPAREN');
        return expr;
      } finally {
        this.leave();
      }
    }
    throw new SheetValidationError(`unexpected token '${tok.text}'`);
  }
}

export function parseFormula(expr: string): AstNode {
  return new Parser(tokenizeFormula(expr)).parse();
}

// =============================================================================
// Formula Evaluation
// =============================================================================

function toNumber(v: CellValue): DecInstance | CellError {
  if (v instanceof CellError) return v;
  if (v === null) return new Dec(0);
  if (typeof v === 'boolean') return new Dec(v ? 1 : 0);
  if (isDec(v)) return v;
  if (typeof v === 'string') {
    const s = v.trim();
    if (s === '') return new Dec(0);
    const parsed = parseLiteral(s);
    if (isDec(parsed)) return parsed;
    return ERR_VALUE;
  }
  return ERR_VALUE;
}

function toBool(v: CellValue): boolean | CellError {
  if (v instanceof CellError) return v;
  if (v === null) return false;
  if (typeof v === 'boolean') return v;
  if (isDec(v)) return !v.isZero();
  if (typeof v === 'string') {
    const up = v.trim().toUpperCase();
    if (up === 'TRUE') return true;
    if (up === 'FALSE') return false;
    return ERR_VALUE;
  }
  return ERR_VALUE;
}

function toStr(v: CellValue): string | CellError {
  if (v instanceof CellError) return v;
  return formatCellValue(v);
}

function valueKind(v: CellValue): 'dec' | 'str' | 'bool' | 'other' {
  if (isDec(v)) return 'dec';
  if (typeof v === 'string') return 'str';
  if (typeof v === 'boolean') return 'bool';
  return 'other';
}

function compareValues(a: CellValue, b: CellValue): number {
  if (a === null && b === null) return 0;
  let la = a;
  let lb = b;
  if (la === null) {
    if (isDec(lb)) la = new Dec(0);
    else if (typeof lb === 'boolean') la = false;
    else if (typeof lb === 'string') la = '';
  } else if (lb === null) {
    if (isDec(la)) lb = new Dec(0);
    else if (typeof la === 'boolean') lb = false;
    else if (typeof la === 'string') lb = '';
  }
  const ka = valueKind(la);
  const kb = valueKind(lb);
  if (ka === kb) {
    if (ka === 'str') {
      return pyCmp(pyCasefold(la as string), pyCasefold(lb as string));
    }
    if (ka === 'dec') {
      return (la as DecInstance).comparedTo(lb as DecInstance);
    }
    if (ka === 'bool') {
      return Number(la) - Number(lb);
    }
    return 0;
  }
  const rank = (k: string) => (k === 'dec' ? 0 : k === 'str' ? 1 : 2);
  return rank(ka) - rank(kb);
}

function makeCriteriaMatcher(criteria: CellValue): (val: CellValue) => boolean {
  if (typeof criteria === 'string') {
    const m = /^(<=|>=|<>|!=|=|<|>)(.*)$/.exec(criteria.trim());
    if (m) {
      const op = m[1];
      const rhsS = m[2].trim();
      const rhs = rhsS !== '' ? parseLiteral(rhsS) : '';
      return (val: CellValue): boolean => {
        if (val instanceof CellError || val === null) return false;
        if (['<', '<=', '>', '>='].includes(op) && valueKind(val) !== valueKind(rhs)) {
          return false;
        }
        const c = compareValues(val, rhs);
        if (op === '=') return c === 0;
        if (op === '<>' || op === '!=') return c !== 0;
        if (op === '<') return c < 0;
        if (op === '<=') return c <= 0;
        if (op === '>') return c > 0;
        if (op === '>=') return c >= 0;
        return false;
      };
    }
  }
  const target = typeof criteria === 'string' ? parseLiteral(criteria) : criteria;
  return (val: CellValue): boolean => {
    if (val instanceof CellError || val === null) return false;
    return compareValues(val, target) === 0;
  };
}

class Evaluator {
  private sheet: Sheet;
  private cache = new Map<string, CellEval>();
  private visiting = new Set<string>();
  private populated: [number, number, string][] = [];

  constructor(sheet: Sheet) {
    this.sheet = sheet;
    for (const coord of Object.keys(sheet.cells)) {
      const [r, c] = parseCoord(coord);
      this.populated.push([r, c, coord]);
    }
    this.populated.sort((a, b) => a[0] - b[0] || a[1] - b[1]);
  }

  evalCell(coord: string): CellEval {
    const cached = this.cache.get(coord);
    if (cached) return cached;
    const raw = this.sheet.cells[coord] ?? '';
    if (this.visiting.has(coord)) {
      return {
        coord,
        raw,
        value: ERR_CYCLE,
        display: ERR_CYCLE.code,
        is_formula: raw.startsWith('='),
        is_number: false,
        is_error: true,
      };
    }
    if (!raw) {
      const res: CellEval = {
        coord,
        raw: '',
        value: null,
        display: '',
        is_formula: false,
        is_number: false,
        is_error: false,
      };
      this.cache.set(coord, res);
      return res;
    }
    if (!raw.startsWith('=')) {
      const val = parseLiteral(raw);
      const res: CellEval = {
        coord,
        raw,
        value: val,
        display: formatCellValue(val),
        is_formula: false,
        is_number: isDec(val),
        is_error: false,
      };
      this.cache.set(coord, res);
      return res;
    }
    this.visiting.add(coord);
    let val: CellValue;
    try {
      const expr = raw.slice(1).trim();
      if (!expr) {
        val = ERR_ERROR;
      } else {
        let ast: AstNode | null = null;
        try {
          ast = parseFormula(expr);
        } catch {
          val = ERR_ERROR;
        }
        if (ast !== null) {
          try {
            val = this.evalNode(ast);
            if (isDec(val) && (!val.isFinite() || val.e >= 100)) {
              val = ERR_NUM;
            }
          } catch (e) {
            val = e instanceof RangeError ? ERR_ERROR : ERR_NUM;
          }
        } else {
          val = ERR_ERROR;
        }
      }
    } finally {
      this.visiting.delete(coord);
    }
    const res: CellEval = {
      coord,
      raw,
      value: val,
      display: formatCellValue(val),
      is_formula: true,
      is_number: isDec(val),
      is_error: val instanceof CellError,
    };
    this.cache.set(coord, res);
    return res;
  }

  private rangeBounds(node: { start: CellRef; end: CellRef }): [number, number, number, number] {
    const r1 = Math.min(node.start.row, node.end.row);
    const r2 = Math.max(node.start.row, node.end.row);
    const c1 = Math.min(node.start.col, node.end.col);
    const c2 = Math.max(node.start.col, node.end.col);
    return [r1, c1, r2, c2];
  }

  private populatedInRange(node: { start: CellRef; end: CellRef }): [number, number, string][] {
    const [r1, c1, r2, c2] = this.rangeBounds(node);
    return this.populated.filter(([r, c]) => r >= r1 && r <= r2 && c >= c1 && c <= c2);
  }

  private iterArgValues(args: AstNode[], skipEmptyRanges = true): CellValue[] {
    const out: CellValue[] = [];
    for (const a of args) {
      if (a.type === 'range') {
        if (skipEmptyRanges) {
          for (const [, , coord] of this.populatedInRange(a)) {
            out.push(this.evalCell(coord).value);
          }
        } else {
          const [r1, c1, r2, c2] = this.rangeBounds(a);
          const area = (r2 - r1 + 1) * (c2 - c1 + 1);
          if (area > 50_000) return [ERR_NUM];
          for (let r = r1; r <= r2; r++) {
            for (let c = c1; c <= c2; c++) {
              const coord = formatCoord(r, c);
              out.push(coord in this.sheet.cells ? this.evalCell(coord).value : null);
            }
          }
        }
      } else {
        out.push(this.evalNode(a));
      }
    }
    return out;
  }

  private collectNumbers(args: AstNode[]): DecInstance[] | CellError {
    const nums: DecInstance[] = [];
    for (const a of args) {
      if (a.type === 'range') {
        for (const [, , coord] of this.populatedInRange(a)) {
          const v = this.evalCell(coord).value;
          if (v instanceof CellError) return v;
          if (isDec(v)) nums.push(v);
        }
      } else {
        const v = this.evalNode(a);
        if (v instanceof CellError) return v;
        if (v === null) continue;
        if (isDec(v)) nums.push(v);
        else if (typeof v === 'boolean') nums.push(new Dec(v ? 1 : 0));
        else {
          const n = toNumber(v);
          if (n instanceof CellError) return n;
          nums.push(n);
        }
      }
    }
    return nums;
  }

  private evalNode(node: AstNode): CellValue {
    switch (node.type) {
      case 'num':
        if (!node.value.isFinite() || node.value.e >= 100) return ERR_NUM;
        return node.value;
      case 'str':
        return node.value;
      case 'bool':
        return node.value;
      case 'err':
        return node.error;
      case 'ref':
        return this.evalCell(node.ref.coord).value;
      case 'range':
        return ERR_VALUE;
      case 'unary': {
        const v = this.evalNode(node.operand);
        const n = toNumber(v);
        if (n instanceof CellError) return n;
        if (node.op === '+') return n;
        if (node.op === '-') return n.neg();
        if (node.op === '%') return n.div(100);
        return ERR_ERROR;
      }
      case 'bin':
        return this.evalBinOp(node);
      case 'call':
        return this.evalFunc(node.name, node.args);
    }
  }

  private evalBinOp(node: { op: string; left: AstNode; right: AstNode }): CellValue {
    const lv = this.evalNode(node.left);
    if (lv instanceof CellError) return lv;
    const rv = this.evalNode(node.right);
    if (rv instanceof CellError) return rv;
    const op = node.op;
    if (op === '&') {
      const ls = toStr(lv);
      const rs = toStr(rv);
      if (ls instanceof CellError) return ls;
      if (rs instanceof CellError) return rs;
      if (ls.length + rs.length > MAX_CELL_STRING) return ERR_VALUE;
      return ls + rs;
    }
    if (['=', '==', '<>', '!=', '<', '<=', '>', '>='].includes(op)) {
      const c = compareValues(lv, rv);
      if (op === '=' || op === '==') return c === 0;
      if (op === '<>' || op === '!=') return c !== 0;
      if (op === '<') return c < 0;
      if (op === '<=') return c <= 0;
      if (op === '>') return c > 0;
      return c >= 0;
    }
    const ln = toNumber(lv);
    if (ln instanceof CellError) return ln;
    const rn = toNumber(rv);
    if (rn instanceof CellError) return rn;
    try {
      let res: DecInstance;
      if (op === '+') res = ln.plus(rn);
      else if (op === '-') res = ln.minus(rn);
      else if (op === '*') res = ln.times(rn);
      else if (op === '/') {
        if (rn.isZero()) return ERR_DIV0;
        res = ln.div(rn);
      } else if (op === '^') {
        if (rn.abs().gt(1000)) return ERR_NUM;
        if (rn.isInteger() && rn.abs().lte(1000)) {
          if (ln.isZero() && rn.lt(0)) return ERR_DIV0;
          res = ln.pow(rn.toNumber());
        } else {
          if (ln.lt(0)) return ERR_NUM;
          if (ln.isZero() && rn.lt(0)) return ERR_DIV0;
          const f = Math.pow(ln.toNumber(), rn.toNumber());
          if (!Number.isFinite(f)) return ERR_NUM;
          res = new Dec(String(f));
        }
      } else {
        return ERR_ERROR;
      }
      if (!res.isFinite() || res.e >= 100) return ERR_NUM;
      return res;
    } catch {
      return ERR_NUM;
    }
  }

  private evalFunc(name: string, args: AstNode[]): CellValue {
    if (name === 'IF') {
      if (args.length !== 2 && args.length !== 3) return ERR_VALUE;
      const cond = toBool(this.evalNode(args[0]));
      if (cond instanceof CellError) return cond;
      if (cond) return this.evalNode(args[1]);
      return args.length === 3 ? this.evalNode(args[2]) : false;
    }
    if (name === 'IFERROR') {
      if (args.length !== 2) return ERR_VALUE;
      const v = this.evalNode(args[0]);
      return v instanceof CellError ? this.evalNode(args[1]) : v;
    }
    if (name === 'ISERROR') {
      if (args.length !== 1) return ERR_VALUE;
      return this.evalNode(args[0]) instanceof CellError;
    }
    if (name === 'ISBLANK') {
      if (args.length !== 1) return ERR_VALUE;
      return this.evalNode(args[0]) === null;
    }
    if (name === 'ISNUMBER') {
      if (args.length !== 1) return ERR_VALUE;
      return isDec(this.evalNode(args[0]));
    }

    // Aggregates
    if (name === 'SUM') {
      const nums = this.collectNumbers(args);
      if (nums instanceof CellError) return nums;
      return nums.reduce((acc, x) => acc.plus(x), new Dec(0));
    }
    if (name === 'AVG' || name === 'AVERAGE') {
      const nums = this.collectNumbers(args);
      if (nums instanceof CellError) return nums;
      if (nums.length === 0) return ERR_DIV0;
      const sum = nums.reduce((acc, x) => acc.plus(x), new Dec(0));
      return sum.div(nums.length);
    }
    if (name === 'MIN') {
      const nums = this.collectNumbers(args);
      if (nums instanceof CellError) return nums;
      if (nums.length === 0) return new Dec(0);
      return nums.reduce((m, x) => (x.lt(m) ? x : m));
    }
    if (name === 'MAX') {
      const nums = this.collectNumbers(args);
      if (nums instanceof CellError) return nums;
      if (nums.length === 0) return new Dec(0);
      return nums.reduce((m, x) => (x.gt(m) ? x : m));
    }
    if (name === 'MEDIAN') {
      const nums = this.collectNumbers(args);
      if (nums instanceof CellError) return nums;
      if (nums.length === 0) return ERR_NUM;
      const s = [...nums].sort((a, b) => a.comparedTo(b));
      const mid = Math.floor(s.length / 2);
      return s.length % 2 === 1 ? s[mid] : s[mid - 1].plus(s[mid]).div(2);
    }
    if (name === 'PRODUCT') {
      const nums = this.collectNumbers(args);
      if (nums instanceof CellError) return nums;
      if (nums.length === 0) return new Dec(0);
      let p = new Dec(1);
      for (const x of nums) {
        p = p.times(x);
        if (p.abs().gte('1e100')) return ERR_NUM;
      }
      return p;
    }
    if (name === 'STDEV') {
      const nums = this.collectNumbers(args);
      if (nums instanceof CellError) return nums;
      if (nums.length < 2) return ERR_DIV0;
      const mean = nums.reduce((acc, x) => acc.plus(x), new Dec(0)).div(nums.length);
      const sqSum = nums.reduce((acc, x) => acc.plus(x.minus(mean).pow(2)), new Dec(0));
      return sqSum.div(nums.length - 1).sqrt();
    }
    if (name === 'COUNT') {
      const nums = this.collectNumbers(args);
      if (nums instanceof CellError) return nums;
      return new Dec(nums.length);
    }
    if (name === 'COUNTA') {
      const vals = this.iterArgValues(args, true);
      return new Dec(vals.filter((v) => v !== null && v !== '').length);
    }
    if (name === 'COUNTBLANK') {
      if (args.length !== 1) return ERR_VALUE;
      const a = args[0];
      if (a.type === 'range') {
        const [r1, c1, r2, c2] = this.rangeBounds(a);
        const total = (r2 - r1 + 1) * (c2 - c1 + 1);
        let nonBlank = 0;
        for (const [, , coord] of this.populatedInRange(a)) {
          const v = this.evalCell(coord).value;
          if (v !== null && v !== '') nonBlank += 1;
        }
        return new Dec(total - nonBlank);
      }
      const v = this.evalNode(a);
      return new Dec(v === null || v === '' ? 1 : 0);
    }

    // Conditional aggregates
    if (name === 'COUNTIF') {
      if (args.length !== 2 || args[0].type !== 'range') return ERR_VALUE;
      const crit = this.evalNode(args[1]);
      if (crit instanceof CellError) return crit;
      const pred = makeCriteriaMatcher(crit);
      let cnt = 0;
      for (const [, , coord] of this.populatedInRange(args[0])) {
        if (pred(this.evalCell(coord).value)) cnt += 1;
      }
      return new Dec(cnt);
    }
    if (name === 'SUMIF') {
      if ((args.length !== 2 && args.length !== 3) || args[0].type !== 'range') return ERR_VALUE;
      const crit = this.evalNode(args[1]);
      if (crit instanceof CellError) return crit;
      const pred = makeCriteriaMatcher(crit);
      const [r1, c1] = this.rangeBounds(args[0]);
      let sr1 = r1;
      let sc1 = c1;
      if (args.length === 3) {
        if (args[2].type !== 'range') return ERR_VALUE;
        [sr1, sc1] = this.rangeBounds(args[2]);
      }
      let total = new Dec(0);
      for (const [r, c, coord] of this.populatedInRange(args[0])) {
        if (pred(this.evalCell(coord).value)) {
          const tr = sr1 + (r - r1);
          const tc = sc1 + (c - c1);
          if (tr >= 0 && tr < MAX_ROWS && tc >= 0 && tc < MAX_COLS) {
            const sv = this.evalCell(formatCoord(tr, tc)).value;
            if (sv instanceof CellError) return sv;
            if (isDec(sv)) total = total.plus(sv);
          }
        }
      }
      return total;
    }

    // Logic
    if (name === 'AND') {
      if (args.length === 0) return ERR_VALUE;
      for (const v of this.iterArgValues(args, true)) {
        const b = toBool(v);
        if (b instanceof CellError) return b;
        if (!b) return false;
      }
      return true;
    }
    if (name === 'OR') {
      if (args.length === 0) return ERR_VALUE;
      for (const v of this.iterArgValues(args, true)) {
        const b = toBool(v);
        if (b instanceof CellError) return b;
        if (b) return true;
      }
      return false;
    }
    if (name === 'NOT') {
      if (args.length !== 1) return ERR_VALUE;
      const b = toBool(this.evalNode(args[0]));
      return b instanceof CellError ? b : !b;
    }

    // Math
    if (name === 'ABS') {
      if (args.length !== 1) return ERR_VALUE;
      const n = toNumber(this.evalNode(args[0]));
      return n instanceof CellError ? n : n.abs();
    }
    if (name === 'SIGN') {
      if (args.length !== 1) return ERR_VALUE;
      const n = toNumber(this.evalNode(args[0]));
      if (n instanceof CellError) return n;
      return new Dec(n.gt(0) ? 1 : n.lt(0) ? -1 : 0);
    }
    if (name === 'SQRT') {
      if (args.length !== 1) return ERR_VALUE;
      const n = toNumber(this.evalNode(args[0]));
      if (n instanceof CellError) return n;
      if (n.lt(0)) return ERR_NUM;
      return n.sqrt();
    }
    if (name === 'ROUND') {
      if (args.length !== 1 && args.length !== 2) return ERR_VALUE;
      const n = toNumber(this.evalNode(args[0]));
      if (n instanceof CellError) return n;
      let digits = 0;
      if (args.length === 2) {
        const d = toNumber(this.evalNode(args[1]));
        if (d instanceof CellError) return d;
        if (d.abs().gt(20)) return ERR_NUM;
        digits = Math.trunc(d.toNumber());
      }
      try {
        // Match Python's `Decimal(10) ** (-digits)` quantize exponent:
        // when digits >= 0, exponent is -digits; when digits < 0, `Decimal(10) ** (-digits)` has exponent 0.
        const places = digits >= 0 ? digits : 0;
        return n.toDecimalPlaces(places, Decimal.ROUND_HALF_UP);
      } catch {
        return ERR_NUM;
      }
    }
    if (name === 'FLOOR' || name === 'INT') {
      if (args.length !== 1) return ERR_VALUE;
      const n = toNumber(this.evalNode(args[0]));
      return n instanceof CellError ? n : n.floor();
    }
    if (name === 'CEIL' || name === 'CEILING') {
      if (args.length !== 1) return ERR_VALUE;
      const n = toNumber(this.evalNode(args[0]));
      return n instanceof CellError ? n : n.ceil();
    }
    if (name === 'MOD') {
      if (args.length !== 2) return ERR_VALUE;
      const a = toNumber(this.evalNode(args[0]));
      const b = toNumber(this.evalNode(args[1]));
      if (a instanceof CellError) return a;
      if (b instanceof CellError) return b;
      if (b.isZero()) return ERR_DIV0;
      return a.mod(b);
    }
    if (name === 'POW' || name === 'POWER') {
      if (args.length !== 2) return ERR_VALUE;
      return this.evalBinOp({ op: '^', left: args[0], right: args[1] });
    }

    // Text
    if (name === 'LEN') {
      if (args.length !== 1) return ERR_VALUE;
      const s = toStr(this.evalNode(args[0]));
      return s instanceof CellError ? s : new Dec(Array.from(s).length);
    }
    if (name === 'LOWER') {
      if (args.length !== 1) return ERR_VALUE;
      const s = toStr(this.evalNode(args[0]));
      return s instanceof CellError ? s : s.toLowerCase();
    }
    if (name === 'UPPER') {
      if (args.length !== 1) return ERR_VALUE;
      const s = toStr(this.evalNode(args[0]));
      return s instanceof CellError ? s : s.toUpperCase();
    }
    if (name === 'TRIM') {
      if (args.length !== 1) return ERR_VALUE;
      const s = toStr(this.evalNode(args[0]));
      return s instanceof CellError ? s : pySplit(s).join(' ');
    }
    if (name === 'LEFT') {
      if (args.length !== 1 && args.length !== 2) return ERR_VALUE;
      const s = toStr(this.evalNode(args[0]));
      if (s instanceof CellError) return s;
      const cnt = args.length === 1 ? new Dec(1) : toNumber(this.evalNode(args[1]));
      if (cnt instanceof CellError || cnt.lt(0)) return ERR_VALUE;
      const chars = Array.from(s);
      const k = cnt.gt(chars.length) ? chars.length : Math.trunc(cnt.toNumber());
      return chars.slice(0, k).join('');
    }
    if (name === 'RIGHT') {
      if (args.length !== 1 && args.length !== 2) return ERR_VALUE;
      const s = toStr(this.evalNode(args[0]));
      if (s instanceof CellError) return s;
      const cnt = args.length === 1 ? new Dec(1) : toNumber(this.evalNode(args[1]));
      if (cnt instanceof CellError || cnt.lt(0)) return ERR_VALUE;
      const chars = Array.from(s);
      const k = cnt.gt(chars.length) ? chars.length : Math.trunc(cnt.toNumber());
      return k === 0 ? '' : chars.slice(-k).join('');
    }
    if (name === 'MID') {
      if (args.length !== 3) return ERR_VALUE;
      const s = toStr(this.evalNode(args[0]));
      if (s instanceof CellError) return s;
      const start = toNumber(this.evalNode(args[1]));
      const cnt = toNumber(this.evalNode(args[2]));
      if (start instanceof CellError || cnt instanceof CellError || start.lt(1) || cnt.lt(0)) {
        return ERR_VALUE;
      }
      const chars = Array.from(s);
      if (start.gt(chars.length + 1)) return '';
      const st = Math.trunc(start.toNumber()) - 1;
      const k = cnt.gt(chars.length) ? chars.length : Math.trunc(cnt.toNumber());
      return chars.slice(st, st + k).join('');
    }
    if (name === 'CONCAT' || name === 'CONCATENATE') {
      const vals = this.iterArgValues(args, true);
      const parts: string[] = [];
      let totalLen = 0;
      for (const v of vals) {
        if (v instanceof CellError) return v;
        const s = formatCellValue(v);
        totalLen += s.length;
        if (totalLen > MAX_CELL_STRING) return ERR_VALUE;
        parts.push(s);
      }
      return parts.join('');
    }
    return ERR_NAME;
  }
}

// =============================================================================
// Formula Reference Rewriting
// =============================================================================

function rewriteFormula(
  raw: string,
  transformRef: (ref: CellRef) => string,
  transformRange?: (a: CellRef, b: CellRef) => string,
): string {
  if (!raw.startsWith('=')) return raw;
  const body = raw.slice(1);
  let tokens: Token[];
  try {
    tokens = tokenizeFormula(body);
  } catch {
    return raw;
  }
  const replacements: [number, number, string][] = [];
  let i = 0;
  while (i < tokens.length) {
    const tok = tokens[i];
    if (tok.kind === 'REF') {
      const ref1 = parseRef(tok.text)!;
      if (
        transformRange &&
        i + 2 < tokens.length &&
        tokens[i + 1].kind === 'COLON' &&
        tokens[i + 2].kind === 'REF'
      ) {
        const ref2 = parseRef(tokens[i + 2].text)!;
        const newText = transformRange(ref1, ref2);
        replacements.push([tok.start, tokens[i + 2].end, newText]);
        i += 3;
        continue;
      }
      replacements.push([tok.start, tok.end, transformRef(ref1)]);
    }
    i += 1;
  }
  if (replacements.length === 0) return raw;
  const out: string[] = [];
  let last = 0;
  for (const [start, end, rep] of replacements) {
    out.push(body.slice(last, start), rep);
    last = end;
  }
  out.push(body.slice(last));
  return '=' + out.join('');
}

export function shiftFormula(raw: string, drow: number, dcol: number): string {
  if (!raw.startsWith('=') || (drow === 0 && dcol === 0)) return raw;
  return rewriteFormula(raw, (ref) => {
    const nr = ref.absRow ? ref.row : ref.row + drow;
    const nc = ref.absCol ? ref.col : ref.col + dcol;
    if (nr < 0 || nr >= MAX_ROWS || nc < 0 || nc >= MAX_COLS) return ERR_REF.code;
    return new CellRef(nr, nc, ref.absRow, ref.absCol).format();
  });
}

function rewriteForInsertRow(raw: string, atRow: number): string {
  return rewriteFormula(raw, (ref) => {
    const nr = ref.row >= atRow ? ref.row + 1 : ref.row;
    if (nr >= MAX_ROWS) return ERR_REF.code;
    return new CellRef(nr, ref.col, ref.absRow, ref.absCol).format();
  });
}

function rewriteForDeleteRow(raw: string, atRow: number): string {
  return rewriteFormula(
    raw,
    (ref) => {
      if (ref.row === atRow) return ERR_REF.code;
      const nr = ref.row > atRow ? ref.row - 1 : ref.row;
      return new CellRef(nr, ref.col, ref.absRow, ref.absCol).format();
    },
    (a, b) => {
      const lo = Math.min(a.row, b.row);
      const hi = Math.max(a.row, b.row);
      if (lo === atRow && hi === atRow) return ERR_REF.code;
      const adj = (r: number, isEnd: boolean) =>
        r > atRow ? r - 1 : r === atRow ? (isEnd ? r - 1 : r) : r;
      let na: number;
      let nb: number;
      if (a.row <= b.row) {
        na = adj(a.row, false);
        nb = adj(b.row, true);
      } else {
        nb = adj(b.row, false);
        na = adj(a.row, true);
      }
      return (
        new CellRef(na, a.col, a.absRow, a.absCol).format() +
        ':' +
        new CellRef(nb, b.col, b.absRow, b.absCol).format()
      );
    },
  );
}

function rewriteForInsertCol(raw: string, atCol: number): string {
  return rewriteFormula(raw, (ref) => {
    const nc = ref.col >= atCol ? ref.col + 1 : ref.col;
    if (nc >= MAX_COLS) return ERR_REF.code;
    return new CellRef(ref.row, nc, ref.absRow, ref.absCol).format();
  });
}

function rewriteForDeleteCol(raw: string, atCol: number): string {
  return rewriteFormula(
    raw,
    (ref) => {
      if (ref.col === atCol) return ERR_REF.code;
      const nc = ref.col > atCol ? ref.col - 1 : ref.col;
      return new CellRef(ref.row, nc, ref.absRow, ref.absCol).format();
    },
    (a, b) => {
      const lo = Math.min(a.col, b.col);
      const hi = Math.max(a.col, b.col);
      if (lo === atCol && hi === atCol) return ERR_REF.code;
      const adj = (c: number, isEnd: boolean) =>
        c > atCol ? c - 1 : c === atCol ? (isEnd ? c - 1 : c) : c;
      let na: number;
      let nb: number;
      if (a.col <= b.col) {
        na = adj(a.col, false);
        nb = adj(b.col, true);
      } else {
        nb = adj(b.col, false);
        na = adj(a.col, true);
      }
      return (
        new CellRef(a.row, na, a.absRow, a.absCol).format() +
        ':' +
        new CellRef(b.row, nb, b.absRow, b.absCol).format()
      );
    },
  );
}

// =============================================================================
// CSV Helpers
// =============================================================================

function escapeCsvCell(val: string): string {
  if (val.includes(',') || val.includes('"') || val.includes('\n') || val.includes('\r')) {
    return '"' + val.replace(/"/g, '""') + '"';
  }
  return val;
}

function parseCsvText(text: string, delimiter = ','): string[][] {
  const rows: string[][] = [];
  let row: string[] = [];
  let cell = '';
  let inQuotes = false;
  let i = 0;
  const n = text.length;

  while (i < n) {
    const ch = text[i];
    if (inQuotes) {
      if (ch === '"') {
        if (i + 1 < n && text[i + 1] === '"') {
          cell += '"';
          i += 2;
        } else {
          inQuotes = false;
          i += 1;
        }
      } else {
        cell += ch;
        i += 1;
      }
    } else {
      if (ch === '"' && cell === '') {
        inQuotes = true;
        i += 1;
      } else if (ch === delimiter) {
        row.push(cell);
        cell = '';
        i += 1;
      } else if (ch === '\r' || ch === '\n') {
        if (ch === '\r' && i + 1 < n && text[i + 1] === '\n') i += 2;
        else i += 1;
        row.push(cell);
        rows.push(row);
        row = [];
        cell = '';
      } else {
        cell += ch;
        i += 1;
      }
    }
  }
  if (row.length > 0 || cell !== '') {
    row.push(cell);
    rows.push(row);
  }
  return rows;
}

export function parseClipboardBlock(text: string): string[][] {
  let norm = text.replace(/\r\n/g, '\n').replace(/\r/g, '\n');
  if (norm.endsWith('\n')) norm = norm.slice(0, -1);
  if (!norm) return [];
  if (norm.includes('\t')) return parseCsvText(norm, '\t');
  return norm.split('\n').map((line) => [line]);
}

// =============================================================================
// Sheet Model
// =============================================================================

export interface SheetPreviewCell {
  display: string;
  is_number: boolean;
  is_formula: boolean;
  is_error: boolean;
}

export interface SheetPreview {
  cols: string[];
  rows: SheetPreviewCell[][];
  truncated: boolean;
}

export class Sheet {
  readonly cells: Record<string, string>;
  readonly colWidths: Record<string, number>;

  constructor(cells: Record<string, string> = {}, colWidths: Record<string, number> = {}) {
    this.cells = cells;
    this.colWidths = colWidths;
  }

  static empty(): Sheet {
    return new Sheet({}, {});
  }

  copy(): Sheet {
    return new Sheet({ ...this.cells }, { ...this.colWidths });
  }

  static loads(text: string): Sheet {
    const s = (text ?? '').trim();
    if (!s) return Sheet.empty();
    let data: unknown;
    try {
      data = JSON.parse(s);
    } catch (e) {
      throw new SheetValidationError(`invalid spreadsheet JSON: ${(e as Error).message}`);
    }
    if (!data || typeof data !== 'object' || Array.isArray(data)) {
      throw new SheetValidationError('spreadsheet JSON must be an object');
    }
    const obj = data as Record<string, unknown>;
    const rawCells = obj.cells ?? {};
    if (!rawCells || typeof rawCells !== 'object' || Array.isArray(rawCells)) {
      throw new SheetValidationError("spreadsheet 'cells' must be an object");
    }
    const cells: Record<string, string> = {};
    for (const [k, rawVal] of Object.entries(rawCells as Record<string, unknown>)) {
      const [r, c] = parseCoord(k);
      const canon = formatCoord(r, c);
      let v = rawVal;
      if (v && typeof v === 'object' && 'raw' in (v as Record<string, unknown>)) {
        v = (v as Record<string, unknown>).raw;
      }
      if (typeof v !== 'string') {
        throw new SheetValidationError(`cell ${canon} value must be a string`);
      }
      if (v !== '') cells[canon] = v;
    }
    const rawWidths = obj.col_widths ?? {};
    if (!rawWidths || typeof rawWidths !== 'object' || Array.isArray(rawWidths)) {
      throw new SheetValidationError("spreadsheet 'col_widths' must be an object");
    }
    const colWidths: Record<string, number> = {};
    for (const [k, v] of Object.entries(rawWidths as Record<string, unknown>)) {
      if (typeof v !== 'number' || !Number.isInteger(v)) {
        throw new SheetValidationError(`invalid column width: '${k}': ${String(v)}`);
      }
      const idx = colToIndex(k);
      colWidths[indexToCol(idx)] = Math.max(MIN_COL_WIDTH, Math.min(MAX_COL_WIDTH, v));
    }
    return new Sheet(cells, colWidths);
  }

  dumps(): string {
    const orderedCells: Record<string, string> = {};
    const keys = Object.keys(this.cells).sort((a, b) => {
      const [ra, ca] = parseCoord(a);
      const [rb, cb] = parseCoord(b);
      return ra - rb || ca - cb;
    });
    for (const k of keys) orderedCells[k] = this.cells[k];

    const widthKeys = Object.keys(this.colWidths).sort((a, b) => colToIndex(a) - colToIndex(b));
    const obj: Record<string, unknown> = { v: FORMAT_VERSION, cells: orderedCells };
    if (widthKeys.length > 0) {
      const orderedWidths: Record<string, number> = {};
      for (const k of widthKeys) orderedWidths[k] = this.colWidths[k];
      obj.col_widths = orderedWidths;
    }
    return JSON.stringify(obj);
  }

  usedBounds(): [number, number] {
    const keys = Object.keys(this.cells);
    if (keys.length === 0) return [0, 0];
    let maxR = -1;
    let maxC = -1;
    for (const k of keys) {
      const [r, c] = parseCoord(k);
      if (r > maxR) maxR = r;
      if (c > maxC) maxC = c;
    }
    return [maxR + 1, maxC + 1];
  }

  summary(): string {
    const n = Object.keys(this.cells).length;
    if (n === 0) return 'empty sheet';
    const [rows, cols] = this.usedBounds();
    return `${rows}×${cols} · ${n} ${n === 1 ? 'cell' : 'cells'}`;
  }

  colWidth(col: number): number {
    return this.colWidths[indexToCol(col)] ?? DEFAULT_COL_WIDTH;
  }

  setColWidth(col: number, width: number): Sheet {
    const out = this.copy();
    const w = Math.max(MIN_COL_WIDTH, Math.min(MAX_COL_WIDTH, width));
    const key = indexToCol(col);
    if (w === DEFAULT_COL_WIDTH) delete out.colWidths[key];
    else out.colWidths[key] = w;
    return out;
  }

  getRaw(row: number, col: number): string {
    return this.cells[formatCoord(row, col)] ?? '';
  }

  setCell(row: number, col: number, raw: string): Sheet {
    const coord = formatCoord(row, col);
    const out = this.copy();
    if (raw === '') delete out.cells[coord];
    else out.cells[coord] = raw;
    return out;
  }

  clearRange(r1: number, c1: number, r2: number, c2: number): Sheet {
    const loR = Math.min(r1, r2);
    const hiR = Math.max(r1, r2);
    const loC = Math.min(c1, c2);
    const hiC = Math.max(c1, c2);
    const out = this.copy();
    for (const k of Object.keys(out.cells)) {
      const [r, c] = parseCoord(k);
      if (r >= loR && r <= hiR && c >= loC && c <= hiC) delete out.cells[k];
    }
    return out;
  }

  insertRow(atRow: number): Sheet {
    if (atRow < 0 || atRow >= MAX_ROWS) throw new SheetValidationError('row out of range');
    const newCells: Record<string, string> = {};
    for (const [k, raw] of Object.entries(this.cells)) {
      const [r, c] = parseCoord(k);
      const nr = r >= atRow ? r + 1 : r;
      if (nr >= MAX_ROWS) continue;
      newCells[formatCoord(nr, c)] = rewriteForInsertRow(raw, atRow);
    }
    return new Sheet(newCells, { ...this.colWidths });
  }

  deleteRow(atRow: number): Sheet {
    if (atRow < 0 || atRow >= MAX_ROWS) throw new SheetValidationError('row out of range');
    const newCells: Record<string, string> = {};
    for (const [k, raw] of Object.entries(this.cells)) {
      const [r, c] = parseCoord(k);
      if (r === atRow) continue;
      const nr = r > atRow ? r - 1 : r;
      newCells[formatCoord(nr, c)] = rewriteForDeleteRow(raw, atRow);
    }
    return new Sheet(newCells, { ...this.colWidths });
  }

  insertCol(atCol: number): Sheet {
    if (atCol < 0 || atCol >= MAX_COLS) throw new SheetValidationError('column out of range');
    const newCells: Record<string, string> = {};
    for (const [k, raw] of Object.entries(this.cells)) {
      const [r, c] = parseCoord(k);
      const nc = c >= atCol ? c + 1 : c;
      if (nc >= MAX_COLS) continue;
      newCells[formatCoord(r, nc)] = rewriteForInsertCol(raw, atCol);
    }
    const newWidths: Record<string, number> = {};
    for (const [k, w] of Object.entries(this.colWidths)) {
      const c = colToIndex(k);
      const nc = c >= atCol ? c + 1 : c;
      if (nc < MAX_COLS) newWidths[indexToCol(nc)] = w;
    }
    return new Sheet(newCells, newWidths);
  }

  deleteCol(atCol: number): Sheet {
    if (atCol < 0 || atCol >= MAX_COLS) throw new SheetValidationError('column out of range');
    const newCells: Record<string, string> = {};
    for (const [k, raw] of Object.entries(this.cells)) {
      const [r, c] = parseCoord(k);
      if (c === atCol) continue;
      const nc = c > atCol ? c - 1 : c;
      newCells[formatCoord(r, nc)] = rewriteForDeleteCol(raw, atCol);
    }
    const newWidths: Record<string, number> = {};
    for (const [k, w] of Object.entries(this.colWidths)) {
      const c = colToIndex(k);
      if (c === atCol) continue;
      const nc = c > atCol ? c - 1 : c;
      newWidths[indexToCol(nc)] = w;
    }
    return new Sheet(newCells, newWidths);
  }

  copyRange(r1: number, c1: number, r2: number, c2: number): string[][] {
    const loR = Math.min(r1, r2);
    const hiR = Math.max(r1, r2);
    const loC = Math.min(c1, c2);
    const hiC = Math.max(c1, c2);
    const out: string[][] = [];
    for (let r = loR; r <= hiR; r++) {
      const row: string[] = [];
      for (let c = loC; c <= hiC; c++) row.push(this.getRaw(r, c));
      out.push(row);
    }
    return out;
  }

  pasteBlock(
    destR: number,
    destC: number,
    block: string[][],
    opts?: { srcOrigin?: [number, number] | null; destEnd?: [number, number] | null },
  ): Sheet {
    if (!block || block.length === 0) return this.copy();
    const bh = block.length;
    const bw = block.reduce((m, r) => Math.max(m, r.length), 0);
    if (bw === 0) return this.copy();

    let loR = destR;
    let loC = destC;
    let hiR = destR + bh - 1;
    let hiC = destC + bw - 1;
    const destEnd = opts?.destEnd ?? null;
    if (destEnd) {
      loR = Math.min(destR, destEnd[0]);
      const endR = Math.max(destR, destEnd[0]);
      loC = Math.min(destC, destEnd[1]);
      const endC = Math.max(destC, destEnd[1]);
      const th = endR - loR + 1;
      const tw = endC - loC + 1;
      if (th % bh === 0 && tw % bw === 0) {
        hiR = endR;
        hiC = endC;
      } else {
        hiR = loR + bh - 1;
        hiC = loC + bw - 1;
      }
    }

    const srcOrigin = opts?.srcOrigin ?? null;
    const out = this.copy();
    for (let tr = loR; tr < Math.min(hiR + 1, MAX_ROWS); tr++) {
      const bi = (tr - loR) % bh;
      const rowVals = block[bi];
      for (let tc = loC; tc < Math.min(hiC + 1, MAX_COLS); tc++) {
        const bj = (tc - loC) % bw;
        const raw = bj < rowVals.length ? rowVals[bj] : '';
        let val = raw;
        if (srcOrigin) {
          const drow = tr - (srcOrigin[0] + bi);
          const dcol = tc - (srcOrigin[1] + bj);
          val = shiftFormula(raw, drow, dcol);
        }
        const coord = formatCoord(tr, tc);
        if (val === '') delete out.cells[coord];
        else out.cells[coord] = val;
      }
    }
    return out;
  }

  jumpEdge(row: number, col: number, drow: number, dcol: number): [number, number] {
    const [ur, uc] = this.usedBounds();
    if (drow !== 0) {
      const pop = Object.keys(this.cells)
        .map((k) => parseCoord(k))
        .filter(([, c]) => c === col)
        .map(([r]) => r)
        .sort((a, b) => a - b);
      const popSet = new Set(pop);
      if (drow > 0) {
        const maxR = Math.max(ur - 1, row);
        if (popSet.has(row) && popSet.has(row + 1)) {
          let r = row + 1;
          while (popSet.has(r + 1)) r += 1;
          return [r, col];
        }
        const nxt = pop.find((r) => r > row);
        return [nxt !== undefined ? nxt : maxR, col];
      } else {
        if (popSet.has(row) && popSet.has(row - 1)) {
          let r = row - 1;
          while (popSet.has(r - 1)) r -= 1;
          return [r, col];
        }
        const prev = [...pop].reverse().find((r) => r < row);
        return [prev !== undefined ? prev : 0, col];
      }
    } else {
      const pop = Object.keys(this.cells)
        .map((k) => parseCoord(k))
        .filter(([r]) => r === row)
        .map(([, c]) => c)
        .sort((a, b) => a - b);
      const popSet = new Set(pop);
      if (dcol > 0) {
        const maxC = Math.max(uc - 1, col);
        if (popSet.has(col) && popSet.has(col + 1)) {
          let c = col + 1;
          while (popSet.has(c + 1)) c += 1;
          return [row, c];
        }
        const nxt = pop.find((c) => c > col);
        return [row, nxt !== undefined ? nxt : maxC];
      } else {
        if (popSet.has(col) && popSet.has(col - 1)) {
          let c = col - 1;
          while (popSet.has(c - 1)) c -= 1;
          return [row, c];
        }
        const prev = [...pop].reverse().find((c) => c < col);
        return [row, prev !== undefined ? prev : 0];
      }
    }
  }

  evaluate(): Record<string, CellEval> {
    const ev = new Evaluator(this);
    const out: Record<string, CellEval> = {};
    for (const coord of Object.keys(this.cells)) {
      out[coord] = ev.evalCell(coord);
    }
    return out;
  }

  selectionStats(
    evaluated: Record<string, CellEval>,
    r1: number,
    c1: number,
    r2: number,
    c2: number,
  ): { count: number; num_count: number; sum: string | null; avg: string | null } {
    const loR = Math.min(r1, r2);
    const hiR = Math.max(r1, r2);
    const loC = Math.min(c1, c2);
    const hiC = Math.max(c1, c2);
    let count = 0;
    const nums: DecInstance[] = [];
    for (const [coord, ce] of Object.entries(evaluated)) {
      const [r, c] = parseCoord(coord);
      if (r >= loR && r <= hiR && c >= loC && c <= hiC) {
        count += 1;
        if (ce.is_number && isDec(ce.value)) nums.push(ce.value);
      }
    }
    const total = nums.length > 0 ? nums.reduce((acc, x) => acc.plus(x), new Dec(0)) : null;
    const avg = total !== null && nums.length > 0 ? total.div(nums.length) : null;
    return {
      count,
      num_count: nums.length,
      sum: total !== null ? formatDecimal(total) : null,
      avg: avg !== null ? formatDecimal(avg) : null,
    };
  }

  toCsv(evaluated = true): string {
    const [rows, cols] = this.usedBounds();
    if (rows === 0 || cols === 0) return '';
    const ev = evaluated ? this.evaluate() : null;
    const lines: string[] = [];
    for (let r = 0; r < rows; r++) {
      const colsArr: string[] = [];
      for (let c = 0; c < cols; c++) {
        const coord = formatCoord(r, c);
        if (ev) {
          const ce = ev[coord];
          colsArr.push(escapeCsvCell(ce ? ce.display : ''));
        } else {
          colsArr.push(escapeCsvCell(this.cells[coord] ?? ''));
        }
      }
      lines.push(colsArr.join(','));
    }
    return lines.join('\n') + '\n';
  }

  static fromCsv(text: string): Sheet {
    const parsed = parseCsvText(text, ',');
    const cells: Record<string, string> = {};
    for (let r = 0; r < parsed.length && r < MAX_ROWS; r++) {
      const row = parsed[r];
      for (let c = 0; c < row.length && c < MAX_COLS; c++) {
        if (row[c] !== '') cells[formatCoord(r, c)] = row[c];
      }
    }
    return new Sheet(cells, {});
  }
}

export function sheetPreview(sheet: Sheet, maxRows = 6, maxCols = 6): SheetPreview | null {
  const [ur, uc] = sheet.usedBounds();
  if (ur === 0 || uc === 0) return null;
  const pr = Math.min(ur, maxRows);
  const pc = Math.min(uc, maxCols);
  const evaluated = sheet.evaluate();
  const rows: SheetPreviewCell[][] = [];
  for (let r = 0; r < pr; r++) {
    const row: SheetPreviewCell[] = [];
    for (let c = 0; c < pc; c++) {
      const ce = evaluated[formatCoord(r, c)];
      row.push({
        display: ce ? ce.display : '',
        is_number: ce ? ce.is_number : false,
        is_formula: ce ? ce.is_formula : false,
        is_error: ce ? ce.is_error : false,
      });
    }
    rows.push(row);
  }
  return {
    cols: Array.from({ length: pc }, (_, c) => indexToCol(c)),
    rows,
    truncated: ur > maxRows || uc > maxCols,
  };
}
