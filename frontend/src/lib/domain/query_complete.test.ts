import { describe, expect, it } from 'vitest';
import { NodeIndex } from '../index';
import { emptyTables } from '../types';
import * as ops from './ops';
import { stripQueryPrefix } from './query';
import { applyQuerySuggestion, getQuerySuggestions } from './query_complete';

function makeFixture() {
  const tables = emptyTables();
  const index = new NodeIndex(tables.node);
  let nextId = 2;
  const ctx: ops.OpContext = {
    tables,
    index,
    allocId: () => nextId++,
    defaultCurrency: 'AUD',
  };
  const projT = ops.createType(ctx, 'Project');
  const bigT = ops.createType(ctx, 'Big Invoice', projT);
  ops.addFieldDef(ctx, 'type', projT, 'completed', 'checkbox');
  ops.addFieldDef(ctx, 'type', projT, 'due', 'date');
  ops.addFieldDef(ctx, 'type', bigT, 'Total Cost', 'currency');

  const p1 = ops.createNode(ctx, 'Work Projects #work/active', null, null, projT);
  ops.createNode(ctx, 'Alpha #urgent #work/sub', p1, null, projT);
  ops.createNode(ctx, 'Beta #home', p1, null, bigT);
  return { tables, index };
}

describe('stripQueryPrefix & query autocomplete', () => {
  it('strips a single leading ? cleanly', () => {
    expect(stripQueryPrefix('?#work completed=false')).toBe('#work completed=false');
    expect(stripQueryPrefix('  ?  #work  ')).toBe('#work');
    expect(stripQueryPrefix('#work')).toBe('#work');
    expect(stripQueryPrefix('?')).toBe('');
    expect(stripQueryPrefix('   ')).toBe('');
  });

  it('completes #tags, type:, under:, is:, has:, defined:, sort:, and field names', () => {
    const { tables, index } = makeFixture();

    // #tags
    const acTag = getQuerySuggestions(tables, index, '#wor', 4)!;
    expect(acTag.items.map((i) => i.insert)).toContain('#work/active');
    expect(acTag.items.map((i) => i.insert)).toContain('#work/sub');
    const appliedTag = applyQuerySuggestion('#wor completed=false', acTag, acTag.items[0]);
    expect(appliedTag.value.startsWith('#work/')).toBe(true);
    expect(appliedTag.value.endsWith(' completed=false')).toBe(true);

    // Negated tag preserves `-`
    const acNeg = getQuerySuggestions(tables, index, '-#urg', 5)!;
    expect(acNeg.items[0].insert).toBe('#urgent');
    expect(applyQuerySuggestion('-#urg', acNeg, acNeg.items[0]).value).toBe('-#urgent');

    // type: quotes names with spaces
    const acType = getQuerySuggestions(tables, index, 'type:Big', 8)!;
    expect(acType.items[0].insert).toBe('type:"Big Invoice"');
    expect(applyQuerySuggestion('type:Big', acType, acType.items[0]).value).toBe('type:"Big Invoice"');

    // under:, children:, path: quote paths with spaces
    const acUnder = getQuerySuggestions(tables, index, 'under:Work', 10)!;
    expect(acUnder.items.some((i) => i.insert.startsWith('under:"Work Projects'))).toBe(true);
    const acChildren = getQuerySuggestions(tables, index, 'children:Work', 13)!;
    expect(acChildren.items.some((i) => i.insert.startsWith('children:"Work Projects'))).toBe(true);
    const acPath = getQuerySuggestions(tables, index, 'path:Work', 9)!;
    expect(acPath.items.some((i) => i.insert.startsWith('path:"Work Projects'))).toBe(true);

    // is:, has:, defined:, sort:
    expect(getQuerySuggestions(tables, index, 'is:le', 5)!.items[0].insert).toBe('is:leaf');
    expect(getQuerySuggestions(tables, index, 'has:no', 6)!.items[0].insert).toBe('has:notes');
    expect(getQuerySuggestions(tables, index, 'defined:du', 10)!.items[0].insert).toBe('defined:due');
    expect(getQuerySuggestions(tables, index, 'sort:-du', 8)!.items[0].insert).toBe('sort:-due');

    // Field name completion on bare word
    const acField = getQuerySuggestions(tables, index, 'comp', 4)!;
    expect(acField.items[0].insert).toBe('completed');

    // requirePrefix: true activates only after `?`
    expect(getQuerySuggestions(tables, index, '#wor', 4, { requirePrefix: true })).toBeNull();
    const acPref = getQuerySuggestions(tables, index, '?#wor', 5, { requirePrefix: true })!;
    expect(acPref.items.some((i) => i.insert === '#work/active')).toBe(true);
    expect(applyQuerySuggestion('?#wor', acPref, acPref.items[0]).value.startsWith('?#work/')).toBe(true);
  });
});
