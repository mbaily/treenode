/**
 * Subtree aggregates of fields marked with a rollup.
 * Exact port of `src/treenode/core/rollup.py`.
 */

import Decimal from 'decimal.js';
import { NodeIndex } from '../index';
import type { DbTables, FieldDefRow } from '../types';

export interface RollupResult {
  field: string;
  func: string;
  value: Decimal | number | Record<string, Decimal> | null;
  count: number;
  formatted: string;
}

function addCommas(numStr: string): string {
  const [intPart, fracPart] = numStr.split('.');
  const formattedInt = intPart.replace(/\B(?=(\d{3})+(?!\d))/g, ',');
  return fracPart !== undefined ? `${formattedInt}.${fracPart}` : formattedInt;
}

function formatDecimalValue(d: Decimal): string {
  if (d.isInteger()) {
    return addCommas(d.toFixed(0));
  }
  const fixed = d.toFixed();
  const trimmed = fixed.includes('.') ? fixed.replace(/\.?0+$/, '') : fixed;
  return addCommas(trimmed);
}

function decimalScale(raw: string): number {
  const dot = raw.indexOf('.');
  return dot >= 0 ? raw.length - dot - 1 : 0;
}

export function formatRollupValue(
  v: Decimal | number | Record<string, Decimal> | null,
  currencyScales?: Record<string, number>,
): string {
  if (v === null) return '—';
  if (typeof v === 'number') return String(v);
  if (v instanceof Decimal) return formatDecimalValue(v);
  return Object.keys(v)
    .sort()
    .map((code) => {
      const dec = v[code];
      const sc = currencyScales?.[code];
      const str = sc !== undefined ? addCommas(dec.toFixed(sc)) : formatDecimalValue(dec);
      return `${str} ${code}`.trim();
    })
    .join(' + ');
}

function applyAgg(func: string, vals: Decimal[]): Decimal {
  switch (func) {
    case 'sum':
      return vals.reduce((acc, x) => acc.plus(x), new Decimal(0));
    case 'avg':
      return vals.reduce((acc, x) => acc.plus(x), new Decimal(0)).div(vals.length);
    case 'min':
      return vals.reduce((a, b) => (b.lt(a) ? b : a));
    case 'max':
      return vals.reduce((a, b) => (b.gt(a) ? b : a));
    default:
      throw new Error(`unknown rollup func: ${func}`);
  }
}

export function rollups(
  tables: DbTables,
  nodeId: number,
  index?: NodeIndex,
): RollupResult[] {
  const idx = index ?? new NodeIndex(tables.node);
  const desc = new Set<number>(idx.walk(nodeId));
  const defById = new Map<number, FieldDefRow>(tables.field_def.map((d) => [d.id, d]));

  // (name.toLowerCase(), func) -> base def ids
  const rollupGroups = new Map<string, { nameKey: string; func: string; defIds: number[] }>();
  for (const r of tables.field_def) {
    if (r.rollup && r.rollup !== 'none') {
      const nameKey = r.name.toLowerCase();
      const mapKey = `${nameKey}\0${r.rollup}`;
      let g = rollupGroups.get(mapKey);
      if (!g) {
        g = { nameKey, func: r.rollup, defIds: [] };
        rollupGroups.set(mapKey, g);
      }
      g.defIds.push(r.overrides_def_id ?? r.id);
    }
  }

  const sortedGroups = [...rollupGroups.values()].sort((a, b) =>
    a.nameKey !== b.nameKey
      ? a.nameKey < b.nameKey
        ? -1
        : 1
      : a.func < b.func
        ? -1
        : a.func > b.func
          ? 1
          : 0,
  );

  const out: RollupResult[] = [];
  for (const g of sortedGroups) {
    const firstDef = g.defIds.map((id) => defById.get(id)).find((d) => d !== undefined);
    if (!firstDef) continue;
    const fieldName = firstDef.name;
    const lowerName = fieldName.toLowerCase();

    const rows = tables.field_value
      .filter((fv) => {
        if (!desc.has(fv.node_id)) return false;
        const d = defById.get(fv.field_def_id);
        return d !== undefined && d.name.toLowerCase() === lowerName;
      })
      .map((fv) => ({ fv, kind: defById.get(fv.field_def_id)!.kind }));

    if (g.func === 'count') {
      out.push({
        field: fieldName,
        func: 'count',
        value: rows.length,
        count: rows.length,
        formatted: String(rows.length),
      });
      continue;
    }

    const nums = rows.filter(
      (r) => r.kind === 'integer' || r.kind === 'float' || r.kind === 'currency',
    );
    if (nums.length === 0) {
      out.push({
        field: fieldName,
        func: g.func,
        value: null,
        count: 0,
        formatted: '—',
      });
      continue;
    }

    const groups = new Map<string, { vals: Decimal[]; maxScale: number }>();
    for (const r of nums) {
      const code = r.kind === 'currency' ? r.fv.currency_code || '' : '';
      let gEntry = groups.get(code);
      if (!gEntry) {
        gEntry = { vals: [], maxScale: 0 };
        groups.set(code, gEntry);
      }
      gEntry.vals.push(new Decimal(r.fv.value_text));
      gEntry.maxScale = Math.max(gEntry.maxScale, decimalScale(r.fv.value_text));
    }

    const agg: Record<string, Decimal> = {};
    const scales: Record<string, number> = {};
    for (const [code, gEntry] of groups.entries()) {
      agg[code] = applyAgg(g.func, gEntry.vals);
      if (g.func !== 'avg' && gEntry.maxScale > 0) {
        scales[code] = gEntry.maxScale;
      }
    }
    const keys = Object.keys(agg);
    const val: Decimal | Record<string, Decimal> =
      keys.length === 1 && keys[0] === '' ? agg[''] : agg;
    out.push({
      field: fieldName,
      func: g.func,
      value: val,
      count: nums.length,
      formatted: formatRollupValue(val, scales),
    });
  }

  return out;
}
