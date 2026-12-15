/**
 * Python `str` semantics for text both engines parse. The web client applies
 * an edit locally and the server re-applies the same op through Python, so
 * whitespace stripping, splitting and regex classes must agree on every input
 * (Python's str.isspace() has \x1c-\x1f and \x85 but not \ufeff, unlike JS
 * \s / trim()).
 */

import { CASEFOLD_EXTRA } from './casefold_table';

/** Python's str.isspace() set, for use inside a RegExp character class. */
export const PY_WS = '\\t\\n\\v\\f\\r \\x1c-\\x1f\\x85\\xa0\\u1680\\u2000-\\u200a\\u2028\\u2029\\u202f\\u205f\\u3000';
const PY_LSTRIP_RE = new RegExp(`^[${PY_WS}]+`);
const PY_RSTRIP_RE = new RegExp(`[${PY_WS}]+$`);
export const pyLstrip = (s: string): string => s.replace(PY_LSTRIP_RE, '');
export const pyRstrip = (s: string): string => s.replace(PY_RSTRIP_RE, '');
export const pyStrip = (s: string): string => pyRstrip(pyLstrip(s));
const PY_WS_RUN_RE = new RegExp(`[${PY_WS}]+`);
/** Python's str.split() (no argument): runs of whitespace, no empty parts. */
export const pySplit = (s: string): string[] => pyStrip(s).split(PY_WS_RUN_RE).filter(Boolean);

/** Python's str.expandtabs(tabsize). */
export function expandTabs(line: string, tabsize = 4): string {
  let out = '';
  let col = 0;
  for (const ch of line) {
    if (ch === '\t') {
      const spaces = tabsize - (col % tabsize);
      out += ' '.repeat(spaces);
      col += spaces;
    } else if (ch === '\n' || ch === '\r') {
      out += ch;
      col = 0;
    } else {
      out += ch;
      col += 1;
    }
  }
  return out;
}

const ASCII_RE = /^[\x00-\x7f]*$/;

/** Python's str.casefold() (per code point: the casefold table, else lower()). */
export function pyCasefold(s: string): string {
  if (ASCII_RE.test(s)) return s.toLowerCase();
  let out = '';
  for (const ch of s) out += CASEFOLD_EXTRA[ch] ?? ch.toLowerCase();
  return out;
}

/** Python's string ordering (by code point; JS < compares UTF-16 code units). */
export function pyCmp(a: string, b: string): number {
  if (a === b) return 0;
  const n = Math.min(a.length, b.length);
  for (let i = 0; i < n; i++) {
    const x = a.charCodeAt(i);
    const y = b.charCodeAt(i);
    if (x === y) continue;
    // differ at a code unit: compare the code points there (a surrogate pair
    // is above every BMP char, though its first unit is below U+E000..U+FFFF)
    const cx = a.codePointAt(i)!;
    const cy = b.codePointAt(i)!;
    return cx < cy ? -1 : 1;
  }
  return a.length < b.length ? -1 : a.length > b.length ? 1 : 0;
}

const PY_WS_CHAR_RE = new RegExp(`^[${PY_WS}]$`);
/** Python's str.isspace() for one character. */
export const pyIsSpace = (ch: string): boolean => PY_WS_CHAR_RE.test(ch);

/** SQLite's built-in `COLLATE NOCASE` (folds only ASCII A-Z). */
export const sqliteNocase = (s: string): string => s.replace(/[A-Z]/g, (c) => c.toLowerCase());
