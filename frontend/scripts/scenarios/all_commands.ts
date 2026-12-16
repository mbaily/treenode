/**
 * Scenario for tests/test_headless_probe.py: exercise most TreenodeClient
 * commands against a real server (synced mode), settling after each so ids get
 * remapped, then return the client's tables for comparison with the server's.
 *
 *   npm run headless -- --url http://127.0.0.1:3109 --mount w --json scripts/scenarios/all_commands.ts
 */

import type { TreenodeClient } from '../../src/lib/client';

export default async function ({ client: c, settle }: { client: TreenodeClient; settle: () => Promise<void> }) {
  const step = async <T>(p: Promise<T>): Promise<T> => {
    const r = await p;
    await settle();
    return r;
  };
  const real = (kind: string, id: number) => c.resolveId(kind, id);
  const byName = (name: string) => c.tables.node.find((n) => n.name === name && c.index.isLive(n.id))!.id;

  // types and fields
  const todo = real('type', await step(c.createType('Chore', 1)));
  const done = real('field_def', await step(c.addFieldDef('type', todo, 'Done', 'checkbox', { default_value: 'false' })));
  await step(c.addFieldDef('type', todo, 'Due', 'date'));
  await step(c.setTypeStyle(todo, 'T', '#ff0000', ['task']));
  const project = real('type', await step(c.createType('Project', 1)));
  await step(c.setTypeChildType(project, todo));
  await step(c.renameType(project, 'Projects'));
  await step(c.shiftType(project, 'up'));

  // nodes
  const p = real('node', await step(c.createNode('Work', { typeId: project })));
  const a = real('node', await step(c.createNode('Todos 2026-11-28', { parentId: p })));
  await step(c.fillSeries([a]));
  const b = real('node', await step(c.createNode('Write report', { parentId: p, typeId: todo })));
  await step(c.renameNode(b, 'Write the report'));
  await step(c.setNotes(b, 'Some #urgent notes with [[Work]] link'));
  await step(c.setManualTags(b, ['home', 'errand']));
  await step(c.bulkEditTags([a, b], ['batch'], ['errand']));
  await step(c.toggleFieldValue(b, done));
  await step(c.setFieldValue(b, real('field_def', c.tables.field_def.find((d) => d.name === 'Due')!.id), '2026-12-01'));
  await step(c.shiftNodes([b], -1));
  await step(c.indentNodes([b]));
  await step(c.outdentNodes([b]));
  await step(c.cloneNodes([b], p, 0, true));
  await step(c.sortChildren(p, 'name', false));
  await step(c.pasteOutline('Outline A\n  Child A1\nOutline B', p));
  await step(c.pasteOutline('[ ] Sib Open\n[X] Sib Done\n[C] Sib Cancelled', null, { where: 'below', targetId: a }));
  await step(c.pasteOutline('Sib Above', null, { where: 'above', targetId: a }));
  {
    // subtree notes document: notes on the root, a rename, two new (nested) nodes
    const base = c.subtreeDoc(p);
    const text = base.replace(/^(@@@ \[-?\d+\] Work)$/m, '$1\nWork notes #doc') +
      '@@@   New via doc\nnotes with [[Work]]\n\n@@@     Nested new\n';
    await step(c.editSubtree(p, text.replace('Child A1', 'Child A1 (doc)'), base));
  }
  await step(c.importText('md', '# Heading\n- item one\n- item two', null));
  const other = real('node', await step(c.createNode('Other')));
  await step(c.moveNodes([byName('Outline B')], other));
  await step(c.changeNodeType([other], todo));

  // ad-hoc fields
  const adhoc = real('field_def', await step(c.addFieldDef('node', other, 'Estimate', 'integer', {}, '3')));
  await step(c.updateFieldDef(adhoc, 'Estimate', 'integer', { min_value: '0' }));
  await step(c.addAdhocFieldToMany([a, other], 'Note', 'string', 'x'));
  await step(c.deleteAdhocFieldFromMany([a, other], 'Note'));
  await step(c.moveFieldToNode(other, adhoc, a));

  // tags, bookmarks, searches
  await step(c.renameTag('batch', 'grouped', false));
  const bm = real('bookmark', await step(c.setBookmark(b)));
  await step(c.setNodeFavourite(b, true));
  await step(c.renameBookmark(bm, 'Report'));
  await step(c.setBookmarkLetter(bm, 'r'));
  const s1 = real('saved_search', (await step(c.saveSearch('Urgent', '#urgent'))).id);
  await step(c.saveSearch('Chores', 'type:Chore', 'tree'));
  await step(c.setSearchPinned(s1, true));
  await step(c.setSearchViewMode(s1, 'tree'));
  await step(c.updateSavedSearch(s1, 'Urgent items', '#urgent'));
  await step(c.shiftSavedSearch(s1, 1));

  // voice readouts
  const v1 = real('voice_readout', (await step(c.saveVoiceReadout('Morning', 'children:"Work"', 4, false))).id);
  const v2 = real('voice_readout', (await step(c.saveVoiceReadout('Evening', '#urgent', 0, true))).id);
  await step(c.updateVoiceReadout(v1, 'AM Briefing', 'children:"Work"', 3, true));
  await step(c.setVoiceReadoutPinned(v1, true));
  await step(c.shiftVoiceReadout(v1, 1));
  await step(c.deleteVoiceReadout(v2));

  // context / batch planner (profiles + contexts + match_mode + config + session)
  const pp2 = real('planner_profile', (await step(c.createPlannerProfile('Activities'))).id);
  const ppTmp = real('planner_profile', (await step(c.createPlannerProfile('TempProf'))).id);
  await step(c.renamePlannerProfile(pp2, 'Weekend Activities'));
  await step(c.deletePlannerProfile(ppTmp));
  const pc1 = real('planner_context', (await step(c.savePlannerContext('Shop', ['coles', 'kmart'], 1.5, false, 1))).id);
  const pc2 = real('planner_context', (await step(c.savePlannerContext('Desk', ['code'], 0.5, true, 1))).id);
  const pcAct = real('planner_context', (await step(c.savePlannerContext('Shop', ['sunny', 'beach'], 1.0, false, pp2))).id);
  await step(c.updatePlannerContext(pc1, { name: 'Supermarket', tags: ['coles', 'woolworths'], cost: 1.0 }));
  await step(c.setPlannerContextPinned(pc1, true));
  await step(c.shiftPlannerContext(pc1, 1));
  await step(c.deletePlannerContext(pc2));
  await step(c.setPlannerConfig({
    scope_query: 'has:tags',
    tag_prefix: '',
    match_mode: 'any',
    display_mode: 'optimised',
    inherit_tags: true,
    group_inherited: true,
    aliases: { woolies: 'woolworths' },
    implies: { coles: ['supermarket'] },
    flexible_tags: ['errand'],
    muted_tags: [],
  }, 1));
  await step(c.setPlannerConfig({
    scope_query: '',
    tag_prefix: '',
    match_mode: 'all',
    display_mode: 'all',
    inherit_tags: true,
    group_inherited: false,
    aliases: {},
    implies: {},
    flexible_tags: [],
    muted_tags: [],
  }, pp2));
  await step(c.setPlannerSession({
    order: [`ctx:${pc1}`],
    visits: {},
    assignments: {},
    pinned_places: ['Post Office'],
    legs_done: {},
    paused_nodes: [],
    dismissed: {},
  }, 1));
  await step(c.setPlannerSession({
    order: [`ctx:${pcAct}`],
    visits: {},
    assignments: {},
    pinned_places: [],
    legs_done: {},
    paused_nodes: [],
    dismissed: {},
  }, pp2));

  // trash
  const oa = byName('Outline A');
  await step(c.trashNodes([oa]));
  await step(c.restoreNodes([oa]));
  await step(c.trashNodes([byName('Heading')]));
  await step(c.emptyTrash());

  // undo / redo (server-side history when online)
  await step(c.renameNode(other, 'Other renamed'));
  await c.undo();
  await settle();
  await c.redo();
  await settle();

  return { tables: c.tables };
}
