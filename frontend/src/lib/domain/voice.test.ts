import { describe, expect, it } from 'vitest';
import { NodeIndex } from '../index';
import { emptyTables } from '../types';
import * as ops from './ops';
import { expandDateTemplates, QueryError, runQuery } from './query';
import {
  cleanHashtagForSpeech,
  cleanNodeNameForSpeech,
  evaluateVoiceReadout,
  findVoiceReadout,
  formatVoiceText,
  listVoiceReadouts,
  takeFirstWords,
} from './voice';

function makeCtx() {
  const tables = emptyTables();
  const index = new NodeIndex(tables.node);
  let nextId = -1;
  return {
    tables,
    index,
    allocId: () => nextId--,
    defaultCurrency: 'AUD',
  };
}

describe('Date templates & children:/path: selectors', () => {
  it('expands Moment-style, strftime, literal escapes, and relative offsets', () => {
    const dt = new Date(2026, 11, 3, 14, 5, 9); // local 2026-12-03 14:05:09 (Thursday)
    expect(expandDateTemplates('{{YYYY-MM-DD}}', dt)).toBe('2026-12-03');
    expect(expandDateTemplates('{{yyyy-MM-DD}}', dt)).toBe('2026-12-03');
    expect(expandDateTemplates('{{DD/MM/YYYY}}', dt)).toBe('03/12/2026');
    expect(expandDateTemplates('{{D MMM YY}}', dt)).toBe('3 Dec 26');
    expect(expandDateTemplates('{{dddd, MMMM Do, YYYY}}', dt)).toBe('Thursday, December 3rd, 2026');
    expect(expandDateTemplates('{{YYYY-[W]WW}}', dt)).toBe('2026-W49');
    expect(expandDateTemplates('{{HH:mm:ss}} {{h:mm a}} {{A}}', dt)).toBe('14:05:09 2:05 pm PM');
    expect(expandDateTemplates('{{%Y-%m-%d %a %b %-d %H:%M %p %%}}', dt)).toBe('2026-12-03 Thu Dec 3 14:05 PM %');
    expect(expandDateTemplates('{{yesterday:YYYY-MM-DD}}', dt)).toBe('2026-12-02');
    expect(expandDateTemplates('{{tomorrow:YYYY-MM-DD}}', dt)).toBe('2026-12-04');
    expect(expandDateTemplates('{{+7d:YYYY-MM-DD}}', dt)).toBe('2026-12-10');
    expect(expandDateTemplates('{{-1w:YYYY-MM-DD}}', dt)).toBe('2026-11-26');
    expect(expandDateTemplates('{{+1m:YYYY-MM-DD}}', dt)).toBe('2027-01-03');
    expect(() => expandDateTemplates('{{}}', dt)).toThrow(QueryError);
    expect(() => expandDateTemplates('{{+1d:}}', dt)).toThrow(QueryError);
  });

  it('selects direct children via children: and exact nodes via path:', () => {
    const ctx = makeCtx();
    const daily = ops.createNode(ctx, 'Daily');
    const day = ops.createNode(ctx, '2026-12-03', daily);
    const c1 = ops.createNode(ctx, 'Buy milk and eggs from store', day);
    ops.createNode(ctx, 'Grandchild detail', c1);
    const c2 = ops.createNode(ctx, 'Call dentist today', day);
    const dt = new Date(2026, 11, 3, 9, 0, 0);

    expect(runQuery(ctx.tables, 'children:"Daily/{{YYYY-MM-DD}}"', { index: ctx.index, now: dt })).toEqual([c1, c2]);
    expect(runQuery(ctx.tables, 'children:"Daily/{{-2d:YYYY-MM-DD}}"', { index: ctx.index, now: dt })).toEqual([]);
    expect(runQuery(ctx.tables, 'path:"Daily/{{YYYY-MM-DD}}"', { index: ctx.index, now: dt })).toEqual([day]);
    expect(runQuery(ctx.tables, 'parent:(path:"Daily/{{YYYY-MM-DD}}")', { index: ctx.index, now: dt })).toEqual([c1, c2]);
  });
});

describe('Voice readouts domain & ops', () => {
  it('truncates words and formats spoken text cleanly', () => {
    expect(takeFirstWords('Buy   fresh\tmilk and eggs', 3)).toBe('Buy fresh milk');
    expect(takeFirstWords('Buy   fresh milk', 0)).toBe('Buy fresh milk');
    expect(formatVoiceText('Morning', ['Buy milk', 'Call dentist!'])).toBe('Buy milk. Call dentist!');
    expect(formatVoiceText('Morning', [])).toBe('No items for Morning.');
  });

  it('cleans hashtags and splits common street/place suffixes without false positives', () => {
    expect(cleanHashtagForSpeech('loyolacrt')).toBe('loyola court');
    expect(cleanHashtagForSpeech('smithst')).toBe('smith street');
    expect(cleanHashtagForSpeech('sydneyrd')).toBe('sydney road');
    expect(cleanHashtagForSpeech('oakave')).toBe('oak avenue');
    expect(cleanHashtagForSpeech('riverdr')).toBe('river drive');
    expect(cleanHashtagForSpeech('marinepde')).toBe('marine parade');
    expect(cleanHashtagForSpeech('northtce')).toBe('north terrace');
    expect(cleanHashtagForSpeech('oakcres')).toBe('oak crescent');
    expect(cleanHashtagForSpeech('mtwaverley')).toBe('mount waverley');
    expect(cleanHashtagForSpeech('StKilda')).toBe('saint Kilda');
    expect(cleanHashtagForSpeech('DrSmith')).toBe('doctor Smith');
    expect(cleanHashtagForSpeech('GeorgeSt')).toBe('George street');
    expect(cleanHashtagForSpeech('home/errands')).toBe('home errands');

    for (const w of ['dentist', 'checklist', 'first', 'west', 'password', 'project', 'microwave', 'acres', 'urgent']) {
      expect(cleanHashtagForSpeech(w)).toBe(w);
    }

    expect(cleanNodeNameForSpeech('Fix fence #loyolacrt #urgent', false)).toBe('Fix fence loyola court urgent');
    expect(cleanNodeNameForSpeech('Fix fence #loyolacrt (#urgent)', true)).toBe('Fix fence');
    expect(cleanNodeNameForSpeech('#loyolacrt', true)).toBe('loyola court');
    expect(cleanNodeNameForSpeech('Invoice #42 #loyolacrt', true)).toBe('Invoice #42');
  });

  it('creates, updates, reorders, evaluates, and deletes voice readouts', () => {
    const ctx = makeCtx();
    const daily = ops.createNode(ctx, 'Daily');
    const day = ops.createNode(ctx, '2026-12-03', daily);
    ops.createNode(ctx, 'Buy organic milk and fresh bread', day);
    ops.createNode(ctx, 'Call dentist about checkup', day);

    const { id: v1 } = ops.saveVoiceReadout(ctx, 'Morning', 'children:"Daily/{{YYYY-MM-DD}}"', 3);
    const { id: v2 } = ops.saveVoiceReadout(ctx, 'Evening', '#evening', 0);
    expect(listVoiceReadouts(ctx.tables).map((v) => v.name)).toEqual(['Morning', 'Evening']);

    const dt = new Date(2026, 11, 3, 9, 0, 0);
    const res = evaluateVoiceReadout(ctx.tables, findVoiceReadout(ctx.tables, 'morning')!, { index: ctx.index, now: dt });
    expect(res.expandedQuery).toBe('children:"Daily/2026-12-03"');
    expect(res.items.map((i) => i.spoken)).toEqual(['Buy organic milk', 'Call dentist about']);
    expect(res.text).toBe('Buy organic milk. Call dentist about.');

    ops.updateVoiceReadout(ctx, v1, 'AM', 'children:"Daily/{{YYYY-MM-DD}}"', 2);
    expect(findVoiceReadout(ctx.tables, 'am')!.max_words).toBe(2);
    ops.setVoiceReadoutPinned(ctx, v1, true);
    expect(findVoiceReadout(ctx.tables, 'am')!.pinned).toBe(1);
    ops.setVoiceReadoutPinned(ctx, v1, false);
    expect(findVoiceReadout(ctx.tables, 'am')!.pinned).toBe(0);
    expect(ops.shiftVoiceReadout(ctx, v1, 1)).toBe(true);
    expect(listVoiceReadouts(ctx.tables).map((v) => v.id)).toEqual([v2, v1]);
    ops.deleteVoiceReadout(ctx, v2);
    expect(listVoiceReadouts(ctx.tables).map((v) => v.id)).toEqual([v1]);

    expect(() => ops.saveVoiceReadout(ctx, 'a/b', '#x', 5)).toThrow();
    expect(() => ops.saveVoiceReadout(ctx, 'Neg', '#x', -1)).toThrow();
  });
});
