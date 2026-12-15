/**
 * Voice readout evaluation: run a filter query (with date templates),
 * clean/split hashtags for natural TTS, and format the first N words of each
 * matching node's name for speech synthesis.
 * Exact port of `src/treenode/core/voice.py`.
 */

import { NodeIndex } from '../index';
import type { DbTables, VoiceReadoutRow } from '../types';
import { PY_WS, pyCasefold, pySplit } from './pystr';
import { expandDateTemplates, runQuery } from './query';

export const DEFAULT_MAX_WORDS = 10;
const TERMINAL_PUNCT = new Set(['.', '!', '?', ';', ':']);

const TAG_RE = new RegExp(`(?<![^${PY_WS}(\\[{"'])(?<!\\]\\()(?<!\\[\\[)#([\\p{L}\\p{N}_@/-]+)`, 'gu');
const HAS_ALPHA_RE = /\p{L}/u;
const ASCII_ALPHA_RE = /^[A-Za-z]+$/;
const EMPTY_WRAPPERS_RE = /\(\s*\)|\[\s*\]/g;
const CAMEL_ACRONYM_RE = /([A-Z]+)([A-Z][a-z])/g;
const CAMEL_LOWER_UPPER_RE = /([a-z])([A-Z])/g;
const ALPHA_DIGIT_RE = /([A-Za-z])(\d)/g;
const DIGIT_ALPHA_RE = /(\d)([A-Za-z]{2,})/g;

const JOINED_SUFFIXES: readonly [string, string][] = [
  ['blvd', 'boulevard'],
  ['pkwy', 'parkway'],
  ['cres', 'crescent'],
  ['gdns', 'gardens'],
  ['bvd', 'boulevard'],
  ['crt', 'court'],
  ['pde', 'parade'],
  ['tce', 'terrace'],
  ['hwy', 'highway'],
  ['fwy', 'freeway'],
  ['cct', 'circuit'],
  ['grv', 'grove'],
  ['jct', 'junction'],
  ['trl', 'trail'],
  ['esp', 'esplanade'],
  ['hts', 'heights'],
  ['ave', 'avenue'],
  ['dr', 'drive'],
  ['pl', 'place'],
  ['ln', 'lane'],
  ['sq', 'square'],
  ['cl', 'close'],
  ['cr', 'crescent'],
  ['ct', 'court'],
  ['st', 'street'],
  ['rd', 'road'],
];

const ST_EXCEPTIONS = new Set([
  'against', 'amongst', 'whilst', 'amidst', 'angst', 'earnst',
  'analyst', 'catalyst',
]);
const RD_EXCEPTIONS = new Set(['byrd']);
const LN_EXCEPTIONS = new Set(['kiln', 'lincoln']);
const CRES_EXCEPTIONS = new Set(['acres']);
const AVE_EXCEPTIONS = new Set([
  'behave', 'forgave', 'engrave', 'concave', 'octave', 'microwave',
  'heatwave', 'shockwave', 'shortwave', 'soundwave', 'aftershave',
  'misbehave', 'autoclave', 'conclave', 'enclave',
]);

const TRAILING_TAG_ABBR: Record<string, string> = {
  st: 'street',
  rd: 'road',
  crt: 'court',
  ct: 'court',
  ave: 'avenue',
  av: 'avenue',
  dr: 'drive',
  pl: 'place',
  ln: 'lane',
  bvd: 'boulevard',
  blvd: 'boulevard',
  pde: 'parade',
  tce: 'terrace',
  ter: 'terrace',
  cres: 'crescent',
  cr: 'crescent',
  cct: 'circuit',
  cl: 'close',
  hwy: 'highway',
  fwy: 'freeway',
  pkwy: 'parkway',
  esp: 'esplanade',
  grv: 'grove',
  gr: 'grove',
  sq: 'square',
  hts: 'heights',
  gdns: 'gardens',
  jct: 'junction',
  trl: 'trail',
  cir: 'circle',
  apt: 'apartment',
  bldg: 'building',
  dept: 'department',
};

const LEADING_TAG_ABBR: Record<string, string> = {
  st: 'saint',
  mt: 'mount',
  dr: 'doctor',
  pt: 'point',
};

const GENERAL_TAG_ABBR: Record<string, string> = {
  appt: 'appointment',
  appts: 'appointments',
  mgmt: 'management',
  govt: 'government',
  msg: 'message',
  msgs: 'messages',
  mtg: 'meeting',
  mtgs: 'meetings',
  pkg: 'package',
  acct: 'account',
  accts: 'accounts',
  inv: 'invoice',
  rx: 'prescription',
  wk: 'week',
  yr: 'year',
  yrly: 'yearly',
  mthly: 'monthly',
  wkly: 'weekly',
};

function splitJoinedToken(tok: string): string[] {
  const low = tok.toLowerCase();
  if (low.length < 5 || !/^\p{L}+$/u.test(low)) return [tok];

  if (low.startsWith('mt') && low.length >= 5) {
    return ['mount', ...splitJoinedToken(tok.slice(2))];
  }

  for (const [suf, expanded] of JOINED_SUFFIXES) {
    if (!low.endsWith(suf)) continue;
    const stemLen = low.length - suf.length;
    if (stemLen < 3) continue;
    const prev = low[stemLen - 1];
    if (suf === 'st') {
      if ('aeiour'.includes(prev) || ST_EXCEPTIONS.has(low)) continue;
    } else if (suf === 'rd') {
      if ('aeiour'.includes(prev) || RD_EXCEPTIONS.has(low)) continue;
    } else if (suf === 'ave') {
      if (prev === 'e' || AVE_EXCEPTIONS.has(low)) continue;
    } else if (suf === 'ct') {
      if ('aeiounc'.includes(prev)) continue;
    } else if (suf === 'hts') {
      if (prev === 'g') continue;
    } else if (suf === 'ln') {
      if (LN_EXCEPTIONS.has(low)) continue;
    } else if (suf === 'cres') {
      if (CRES_EXCEPTIONS.has(low)) continue;
    }
    return [tok.slice(0, stemLen), expanded];
  }
  return [tok];
}

export function cleanHashtagForSpeech(body: string): string {
  const raw = body.replace(/[-/]+$/, '');
  const rawParts = raw.split(/[/_\-@]+/).filter(Boolean);
  const words: string[] = [];
  for (const part of rawParts) {
    const s = part
      .replace(CAMEL_ACRONYM_RE, '$1 $2')
      .replace(CAMEL_LOWER_UPPER_RE, '$1 $2')
      .replace(ALPHA_DIGIT_RE, '$1 $2')
      .replace(DIGIT_ALPHA_RE, '$1 $2');
    for (const piece of pySplit(s)) {
      words.push(...splitJoinedToken(piece));
    }
  }
  if (words.length === 0) return '';

  const out: string[] = [];
  const n = words.length;
  const has = Object.prototype.hasOwnProperty;
  for (let i = 0; i < n; i++) {
    const w = words[i];
    const wl = w.toLowerCase();
    if (i === 0 && n > 1 && has.call(LEADING_TAG_ABBR, wl)) {
      out.push(LEADING_TAG_ABBR[wl]);
    } else if (i === n - 1 && n > 1 && has.call(TRAILING_TAG_ABBR, wl)) {
      out.push(TRAILING_TAG_ABBR[wl]);
    } else if (has.call(GENERAL_TAG_ABBR, wl)) {
      out.push(GENERAL_TAG_ABBR[wl]);
    } else {
      out.push(w);
    }
  }
  return out.join(' ');
}

function isRealTag(body: string): boolean {
  const b = body.replace(/[-/]+$/, '');
  return Boolean(b) && HAS_ALPHA_RE.test(b);
}

export function cleanNodeNameForSpeech(text: string, skipTags = false): string {
  if (skipTags) {
    TAG_RE.lastIndex = 0;
    const stripped = text
      .replace(TAG_RE, (full, body: string) => (isRealTag(body) ? '' : full))
      .replace(EMPTY_WRAPPERS_RE, '');
    const parts = pySplit(stripped);
    if (parts.length > 0) return parts.join(' ');
  }
  TAG_RE.lastIndex = 0;
  const cleaned = text.replace(TAG_RE, (full, body: string) =>
    isRealTag(body) ? cleanHashtagForSpeech(body) : full,
  );
  return pySplit(cleaned).join(' ');
}

export function takeFirstWords(text: string, maxWords: number): string {
  const words = pySplit(text);
  const sliced = maxWords > 0 ? words.slice(0, maxWords) : words;
  return sliced.join(' ');
}

export function formatVoiceText(name: string, snippets: string[]): string {
  const parts: string[] = [];
  for (const raw of snippets) {
    const s = raw.trim();
    if (!s) continue;
    parts.push(TERMINAL_PUNCT.has(s[s.length - 1]) ? s : `${s}.`);
  }
  if (parts.length === 0) {
    const cleanName = name.trim();
    return cleanName ? `No items for ${cleanName}.` : 'No items.';
  }
  return parts.join(' ');
}

export interface VoiceItem {
  id: number;
  name: string;
  spoken: string;
}

export interface VoiceReadoutResult {
  id: number;
  name: string;
  query: string;
  expandedQuery: string;
  maxWords: number;
  skipTags: boolean;
  items: VoiceItem[];
  text: string;
}

export function listVoiceReadouts(tables: DbTables): VoiceReadoutRow[] {
  return (tables.voice_readout ?? [])
    .slice()
    .sort((a, b) => a.position - b.position || a.id - b.id);
}

export function findVoiceReadout(tables: DbTables, name: string): VoiceReadoutRow | null {
  const clean = name.trim();
  if (!clean) return null;
  const key = pyCasefold(clean);
  return (tables.voice_readout ?? []).find((v) => pyCasefold(v.name) === key) ?? null;
}

export function evaluateVoiceReadout(
  tables: DbTables,
  readout: VoiceReadoutRow,
  opts?: { index?: NodeIndex; now?: Date },
): VoiceReadoutResult {
  const now = opts?.now ?? new Date();
  const idx = opts?.index ?? new NodeIndex(tables.node);
  const skipTags = Boolean(readout.skip_tags);
  const expandedQuery = expandDateTemplates(readout.query, now);
  const ids = runQuery(tables, readout.query, { index: idx, now });
  const items: VoiceItem[] = [];
  for (const nid of ids) {
    const entry = idx.get(nid);
    if (!entry) continue;
    const cleaned = cleanNodeNameForSpeech(entry.name, skipTags);
    const spoken = takeFirstWords(cleaned, readout.max_words);
    if (spoken) {
      items.push({ id: nid, name: entry.name, spoken });
    }
  }
  const text = formatVoiceText(readout.name, items.map((it) => it.spoken));
  return {
    id: readout.id,
    name: readout.name,
    query: readout.query,
    expandedQuery,
    maxWords: readout.max_words,
    skipTags,
    items,
    text,
  };
}
