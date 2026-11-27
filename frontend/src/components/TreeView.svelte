<script lang="ts">
  import { tick } from 'svelte';
  import type { DbController } from '../lib/controller.svelte';
  import { ALL_KINDS, CANCELLED, type ParsedFieldDef } from '../lib/domain/fields';
  import { fuzzySearchNodes } from '../lib/domain/fuzzy';
  import * as ops from '../lib/domain/ops';
  import { runQuery } from '../lib/domain/query';
  import {
    defaultTags,
    effectiveColor,
    effectiveIcon,
    getType,
    safeColor,
    typeOptions,
  } from '../lib/domain/typesys';
  import type { FieldKind } from '../lib/types';
  import Icons from './Icons.svelte';

  const MAX_TREE_ROWS = 3000;

  interface Props {
    ctrl: DbController;
    onOpenNode: (id: number) => void;
    onOpenSheet: (nid: number, did: number) => void;
    onHoist: (id: number | null) => void;
    onToggleWrap: () => void;
  }

  let { ctrl, onOpenNode, onOpenSheet, onHoist, onToggleWrap }: Props = $props();

  let selectQueryText = $state('');
  let newNodeName = $state('');
  let quickAddName = $state('');
  let quickAddTypeId = $state('');
  let bottomAddTypeId = $state('');
  let quickAddInputEl = $state<HTMLInputElement | null>(null);
  let movePickQuery = $state('');
  let bulkTypeId = $state('');
  let lastQuickParentId: number | null | undefined = undefined;
  let lastBottomParentId: number | null | undefined = undefined;

  interface TreeRowVM {
    id: number;
    depth: number;
    name: string;
    hasKids: boolean;
    open: boolean;
    icon: string | null;
    color: string | null;
    tags: string[];
    selected: boolean;
    checks: [number, string, boolean | 'cancelled'][];
    sheets: [number, string][];
    branch: string | null;
    current: boolean;
  }

  let hoistInfo = $derived.by(() => {
    const h = ctrl.hoist;
    const idx = ctrl.index;
    if (h === null || !idx.isLive(h)) return null;
    return {
      id: h,
      name: idx.get(h)!.name,
      fullPath: idx.path(h),
      path: idx
        .ancestors(h)
        .reverse()
        .map((a) => ({ id: a, name: idx.get(a)!.name })),
    };
  });

  let treeData = $derived.by(() => {
    const tables = ctrl.tables;
    const idx = ctrl.index;
    const exp = ctrl.expanded;
    const sel = ctrl.selection;
    const cur = ctrl.current;
    const hoistId = hoistInfo?.id ?? null;

    const activeBranches = new Map<number, string>();
    for (const br of tables.node_branch) {
      if (br.is_active && br.name !== 'main') {
        activeBranches.set(br.node_id, br.name);
      }
    }
    const manualTagsByNode = new Map<number, string[]>();
    for (const nt of tables.node_tag) {
      if (nt.source === 'manual') {
        let arr = manualTagsByNode.get(nt.node_id);
        if (!arr) {
          arr = [];
          manualTagsByNode.set(nt.node_id, arr);
        }
        arr.push(nt.tag);
      }
    }

    const styles = new Map<number, [string | null, string | null, Set<string>]>();
    const cbCache = new Map<number, ParsedFieldDef[]>();
    const shCache = new Map<number, ParsedFieldDef[]>();

    const rows: TreeRowVM[] = [];
    let total = 0;
    const stack: [number, number][] = idx
      .children(hoistId)
      .slice()
      .reverse()
      .map((c) => [c, 0]);

    while (stack.length > 0) {
      const [nid, depth] = stack.pop()!;
      total += 1;
      const e = idx.get(nid)!;
      const hasKids = idx.hasChildren(nid);
      const open = hasKids && exp.has(nid);
      if (rows.length < MAX_TREE_ROWS) {
        let st = styles.get(e.type_id);
        if (!st) {
          st = [
            effectiveIcon(tables, e.type_id),
            safeColor(effectiveColor(tables, e.type_id)),
            defaultTags(tables, e.type_id),
          ];
          styles.set(e.type_id, st);
        }
        const [icon, color, ttags] = st;
        const tagSet = new Set<string>(ttags);
        for (const mt of manualTagsByNode.get(nid) ?? []) tagSet.add(mt);

        rows.push({
          id: nid,
          depth,
          name: e.name,
          hasKids,
          open,
          icon,
          color,
          tags: [...tagSet].sort(),
          selected: sel.has(nid),
          checks: ops.checkboxStates(tables, nid, cbCache).map(([d, on]) => [d.id, d.name, on]),
          sheets: ops.spreadsheetFields(tables, nid, shCache).map((d) => [d.id, d.name]),
          branch: activeBranches.get(nid) ?? null,
          current: nid === cur,
        });
      }
      if (open) {
        const kids = idx.children(nid);
        for (let k = kids.length - 1; k >= 0; k--) {
          stack.push([kids[k], depth + 1]);
        }
      }
    }

    const slots = rows.reduce((m, r) => Math.max(m, r.checks.length), 0);
    return { rows, total, slots };
  });

  let liveSel = $derived([...ctrl.selection].filter((i) => ctrl.index.isLive(i)));
  let onlySel = $derived.by(() => {
    if (liveSel.length !== 1) return null;
    const id = liveSel[0];
    return { id, name: ctrl.index.get(id)!.name, path: ctrl.index.path(id) };
  });
  let allTypes = $derived(typeOptions(ctrl.tables));
  let allTypeOpts = $derived(liveSel.length > 0 ? allTypes : []);
  let customFieldInfos = $derived.by(() => {
    if (liveSel.length === 0) return [] as { name: string; count: number; nonEmpty: number }[];
    const tables = ctrl.tables;
    const idSet = new Set(liveSel);
    const valByDef = new Map<number, string>();
    for (const fv of tables.field_value) {
      if (idSet.has(fv.node_id)) valByDef.set(fv.field_def_id, fv.value_text);
    }
    const map = new Map<string, { name: string; owners: Set<number>; nonEmpty: Set<number> }>();
    const defs = tables.field_def
      .filter((d) => d.owner_kind === 'node' && idSet.has(d.owner_id))
      .sort((a, b) => a.position - b.position || a.id - b.id);
    for (const d of defs) {
      const key = d.name.toLowerCase();
      let entry = map.get(key);
      if (!entry) {
        entry = { name: d.name, owners: new Set(), nonEmpty: new Set() };
        map.set(key, entry);
      }
      entry.owners.add(d.owner_id);
      const raw = valByDef.get(d.id);
      if (raw !== undefined && raw !== '' && !(d.kind === 'checkbox' && raw === 'false')) {
        entry.nonEmpty.add(d.owner_id);
      }
    }
    return [...map.values()]
      .map((v) => ({ name: v.name, count: v.owners.size, nonEmpty: v.nonEmpty.size }))
      .sort((a, b) => b.count - a.count || a.name.toLowerCase().localeCompare(b.name.toLowerCase()));
  });

  $effect(() => {
    const pid = onlySel?.id ?? null;
    const validIds = new Set(allTypes.map((t) => String(t.id)));
    if (pid === null) {
      lastQuickParentId = undefined;
      return;
    }
    if (pid !== lastQuickParentId || !validIds.has(quickAddTypeId)) {
      lastQuickParentId = pid;
      quickAddTypeId = String(ops.defaultChildType(ctrl.tables, pid));
    }
  });

  $effect(() => {
    const pid = hoistInfo?.id ?? null;
    const validIds = new Set(allTypes.map((t) => String(t.id)));
    if (pid !== lastBottomParentId || !validIds.has(bottomAddTypeId)) {
      lastBottomParentId = pid;
      bottomAddTypeId = String(ops.defaultChildType(ctrl.tables, pid));
    }
  });

  let movePickHits = $derived.by(() => {
    const q = movePickQuery.trim();
    if (!q) return [];
    const idx = ctrl.index;
    const roots = idx.topmost(liveSel);
    const exclude = new Set<number>(roots);
    for (const r of roots) {
      for (const d of idx.descendants(r)) exclude.add(d);
    }
    return fuzzySearchNodes(idx, q, { exclude })
      .slice(0, 30)
      .map((i) => ({ id: i, name: idx.get(i)!.name, path: idx.path(i) }));
  });

  // Scroll current node into view ONLY when explicitly navigating back to tree
  $effect(() => {
    if (ctrl.shouldScrollCurrentIntoView) {
      ctrl.shouldScrollCurrentIntoView = false;
      void tick().then(() => {
        const el = document.querySelector('#tree .tn-current');
        if (el) {
          const r = el.getBoundingClientRect();
          if (r.top < 120 || r.bottom > window.innerHeight - 120) {
            el.scrollIntoView({ block: 'center' });
          }
        }
      });
    }
  });

  async function handleToggleCheck(nid: number, did: number, el?: HTMLInputElement) {
    const res = await ctrl.mutate(
      'Set field',
      (ctx) => {
        const nxt = ops.toggleFieldValue(ctx, nid, did);
        if (el) el.checked = Boolean(nxt);
        const raw = nxt === CANCELLED ? CANCELLED : nxt ? 'true' : 'false';
        return {
          result: nxt,
          syncType: 'field_value.set',
          payload: { node_id: nid, def_id: did, value: raw },
        };
      },
      '',
    );
    if (res === null && el) {
      el.checked = !el.checked;
    }
  }

  async function handleSelectQuery(e: SubmitEvent) {
    e.preventDefault();
    const q = selectQueryText.trim();
    if (!q) {
      ctrl.showToast('enter a query', true);
      return;
    }
    try {
      const ids = runQuery(ctrl.tables, q, { index: ctrl.index });
      ctrl.addToSelection(ids, `selected ${ids.length} node(s)`);
    } catch (err) {
      ctrl.showToast((err as Error).message, true);
    }
  }

  async function handleAddBottom(e: SubmitEvent) {
    e.preventDefault();
    const name = newNodeName.trim();
    if (!name) return;
    const parentId = hoistInfo?.id ?? null;
    const typeId = allTypes.length > 1 && bottomAddTypeId ? Number(bottomAddTypeId) : null;
    const nid = await ctrl.mutate(
      `Create '${name}'`,
      (ctx) => {
        const id = ops.createNode(ctx, name, parentId, null, typeId);
        newNodeName = '';
        if (parentId !== null) ctrl.ensureExpanded([parentId]);
        ctrl.current = id;
        return {
          result: id,
          syncType: 'node.create',
          payload: { temp_id: id, name, parent_id: parentId, ...(typeId !== null ? { type_id: typeId } : {}) },
        };
      },
      '',
    );
    if (nid === null && !newNodeName) {
      newNodeName = name;
    }
  }

  async function handleQuickAdd(e: SubmitEvent) {
    e.preventDefault();
    if (!onlySel) {
      ctrl.showToast('select exactly one node to add a child under it', true);
      return;
    }
    const parentId = onlySel.id;
    const name = quickAddName.trim();
    const typeId = allTypes.length > 1 && quickAddTypeId ? Number(quickAddTypeId) : null;
    const nid = await ctrl.mutate(
      `Create '${name}'`,
      (ctx) => {
        const id = ops.createNode(ctx, name, parentId, null, typeId);
        quickAddName = '';
        ctrl.ensureExpanded([parentId]);
        return {
          result: id,
          syncType: 'node.create',
          payload: { temp_id: id, name, parent_id: parentId, ...(typeId !== null ? { type_id: typeId } : {}) },
        };
      },
      '',
    );
    if (nid !== null) {
      await tick();
      quickAddInputEl?.focus({ preventScroll: true });
    }
  }

  async function handleShiftSelected(delta: number) {
    if (liveSel.length === 0) {
      ctrl.showToast('nothing selected', true);
      return;
    }
    const ids = [...liveSel];
    let moved = false;
    await ctrl.mutate(
      delta < 0 ? 'Move up' : 'Move down',
      (ctx) => {
        moved = ops.shiftNodes(ctx, ids, delta);
        return { result: moved, syncType: 'node.shift', payload: { ids, delta } };
      },
      '',
    );
    ctrl.showToast(moved ? `moved ${delta < 0 ? 'up' : 'down'}` : "can't move further");
  }

  async function handleDeleteSelected() {
    if (liveSel.length === 0) {
      ctrl.showToast('nothing selected', true);
      return;
    }
    if (!confirm(`Move ${liveSel.length} node(s) to trash?`)) return;
    const ids = [...liveSel];
    const ok = await ctrl.mutate(
      `Delete ${ids.length} node${ids.length === 1 ? '' : 's'}`,
      (ctx) => {
        ops.trashNodes(ctx, ids);
        return { result: true, syncType: 'node.trash', payload: { ids } };
      },
      `moved ${ids.length} node(s) to trash`,
    );
    if (ok) ctrl.selection = new Set();
  }

  async function handleMoveSelected(targetId: number | null) {
    if (liveSel.length === 0) return;
    const ids = [...liveSel];
    const moved = await ctrl.mutate(
      `Move ${ids.length} node${ids.length === 1 ? '' : 's'}`,
      (ctx) => {
        const res = ops.moveNodes(ctx, ids, targetId);
        return { result: res, syncType: 'node.move', payload: { ids, parent_id: targetId } };
      },
      '',
    );
    if (moved) {
      if (targetId !== null) ctrl.ensureExpanded([targetId]);
      ctrl.selection = new Set();
      movePickQuery = '';
      ctrl.showToast(`moved ${moved.length} node(s)`);
    }
  }

  async function handleBulkType(e: SubmitEvent) {
    e.preventDefault();
    if (liveSel.length === 0) {
      ctrl.showToast('nothing selected', true);
      return;
    }
    if (!bulkTypeId) {
      ctrl.showToast('choose a type', true);
      return;
    }
    const tid = Number(bulkTypeId);
    const ids = [...liveSel];
    const tname = getType(ctrl.tables, tid).name;
    await ctrl.mutate(
      `Change type of ${ids.length} node${ids.length === 1 ? '' : 's'}`,
      (ctx) => {
        ops.changeNodeType(ctx, ids, tid);
        return { result: undefined, syncType: 'node.change_type', payload: { ids, type_id: tid } };
      },
      `${ids.length} node(s) are now ${tname}`,
    );
  }

  async function handleBulkFieldAdd(e: SubmitEvent) {
    e.preventDefault();
    if (liveSel.length === 0) {
      ctrl.showToast('nothing selected', true);
      return;
    }
    const form = e.currentTarget as HTMLFormElement;
    const fd = new FormData(form);
    const name = String(fd.get('name') ?? '').trim();
    const kind = String(fd.get('kind') ?? 'string') as FieldKind;
    const value = String(fd.get('value') ?? '') || null;
    const opts: Record<string, unknown> = {};
    if (kind === 'enum') {
      const vals = String(fd.get('enum_values') ?? '')
        .split(',')
        .map((v) => v.trim())
        .filter(Boolean);
      if (vals.length === 0) {
        ctrl.showToast('enum fields need allowed values (comma-separated)', true);
        return;
      }
      opts.enum_values = vals;
    } else if (kind === 'checkbox' && fd.get('allow_cancelled')) {
      opts.allow_cancelled = true;
    }
    const ids = [...liveSel];
    const res = await ctrl.mutate(
      `Add field '${name}' to ${ids.length} node${ids.length === 1 ? '' : 's'}`,
      (ctx) => {
        const r = ops.addAdhocFieldToMany(ctx, ids, name, kind, value, opts);
        return {
          result: r,
          syncType: 'field_def.bulk_add',
          payload: { ids, name, kind, value, temp_ids: r.tempIds, ...opts },
        };
      },
      '',
    );
    if (res) {
      form.reset();
      let msg = `added field '${name}' to ${res.added} node(s)`;
      if (res.skipped > 0) msg += `; ${res.skipped} already had a field of that name`;
      ctrl.showToast(msg);
    }
  }

  async function handleBulkFieldDeleteName(name: string, count: number, nonEmpty: number) {
    if (liveSel.length === 0) {
      ctrl.showToast('nothing selected', true);
      return;
    }
    const valNote = nonEmpty > 0 ? ` (${nonEmpty} with value${nonEmpty === 1 ? '' : 's'})` : '';
    if (
      !confirm(
        `Delete custom field '${name}' from ${count} selected node${count === 1 ? '' : 's'}${valNote}?`,
      )
    ) {
      return;
    }
    const ids = [...liveSel];
    const n = await ctrl.mutate(
      `Delete field '${name}' from ${ids.length} node${ids.length === 1 ? '' : 's'}`,
      (ctx) => {
        const cnt = ops.deleteAdhocFieldFromMany(ctx, ids, name);
        return { result: cnt, syncType: 'field_def.bulk_delete', payload: { ids, name } };
      },
      '',
    );
    if (n !== null) ctrl.showToast(`deleted field '${name}' from ${n} node(s)`);
  }
</script>

<div class="flex flex-col gap-2">
  {#if hoistInfo}
    <div class="flex flex-wrap items-center gap-2 bg-neutral-950 border border-neutral-800 rounded px-2.5 py-1.5 text-sm">
      <span class="opacity-60"><Icons name="hoist" /></span>
      <div class="text-sm breadcrumbs py-0 flex-1 min-w-0">
        <ul>
          <li>
            <a
              href="home"
              class="opacity-70"
              onclick={(e) => {
                e.preventDefault();
                onHoist(null);
              }}
            >Tree</a>
          </li>
          {#each hoistInfo.path as p (p.id)}
            <li>
              <a
                href="home?hoist={p.id}"
                onclick={(e) => {
                  e.preventDefault();
                  onHoist(p.id);
                }}
              >{p.name}</a>
            </li>
          {/each}
          <li class="font-bold">
            <a
              href="node/{hoistInfo.id}"
              onclick={(e) => {
                e.preventDefault();
                onOpenNode(hoistInfo.id);
              }}
            >{hoistInfo.name}</a>
          </li>
        </ul>
      </div>
      <button
        type="button"
        class="btn btn-xs btn-ghost btn-square"
        onclick={() => ctrl.copyText(hoistInfo!.fullPath)}
        title="Copy path: {hoistInfo.fullPath}"
        aria-label="Copy path"
      ><Icons name="copy" /></button>
      <button
        type="button"
        class="btn btn-xs btn-ghost btn-square"
        onclick={() => onHoist(null)}
        title="Zoom out (full tree)"
        aria-label="Zoom out"
      ><Icons name="unhoist" /></button>
    </div>
  {/if}

  <div class="flex gap-1 flex-wrap items-center text-xs">
    <button type="button" class="btn btn-xs btn-ghost btn-square" onclick={() => ctrl.expandAll()} title="Expand all" aria-label="Expand all"><Icons name="expand_all" /></button>
    <button type="button" class="btn btn-xs btn-ghost btn-square" onclick={() => ctrl.collapseAll()} title="Collapse all" aria-label="Collapse all"><Icons name="collapse_all" /></button>
    <button
      type="button"
      class="btn btn-xs btn-square {ctrl.wrap ? 'btn-active' : 'btn-ghost'}"
      onclick={onToggleWrap}
      title="Toggle word wrap"
      aria-label="Toggle word wrap"
      aria-pressed={ctrl.wrap ? 'true' : 'false'}
    ><Icons name="wrap" /></button>
    <form class="flex gap-1" onsubmit={handleSelectQuery}>
      <input
        bind:value={selectQueryText}
        name="q"
        class="input input-xs input-bordered bg-black w-44"
        placeholder="select by query"
        aria-label="select by query"
      />
    </form>
  </div>

  <div id="tree">
    <div id="sel-zone">
      {#if onlySel}
        <div id="quick-add" class="fixed top-14 inset-x-0 z-20 bg-black/95 backdrop-blur border-b border-neutral-800">
          <form class="flex gap-2 items-center max-w-6xl mx-auto px-3 py-2" onsubmit={handleQuickAdd}>
            <input
              bind:this={quickAddInputEl}
              bind:value={quickAddName}
              name="name"
              required
              class="input input-sm input-bordered bg-black flex-1 min-w-0"
              placeholder="child of {onlySel.name}"
              aria-label="add child under selected"
              autocomplete="off"
            />
            {#if allTypes.length > 1}
              <select
                bind:value={quickAddTypeId}
                name="type_id"
                class="select select-sm select-bordered bg-black max-w-[8rem] shrink-0"
                aria-label="type for new child"
                title="Type for new child"
              >
                {#each allTypes as t (t.id)}<option value={String(t.id)}>{t.label}</option>{/each}
              </select>
            {/if}
            <button type="submit" class="btn btn-sm btn-primary btn-square" title="Add child" aria-label="Add child"><Icons name="plus" /></button>
          </form>
        </div>
      {/if}

      {#if liveSel.length > 0}
        <div id="selection-bar" class="fixed bottom-0 inset-x-0 z-40 border-t border-neutral-700 bg-neutral-950/95 backdrop-blur">
          <div class="max-w-6xl mx-auto p-2 flex flex-col gap-2 text-sm">
            <form onsubmit={(e) => e.preventDefault()} class="flex flex-col gap-1" id="move-form">
              <div id="pick-results" class="max-h-60 overflow-y-auto">
                {#if movePickQuery.trim()}
                  <ul class="menu menu-xs bg-black border border-neutral-700 rounded-box mt-1 max-h-48 overflow-y-auto">
                    <li>
                      <a
                        href="#move-top"
                        onclick={(e) => {
                          e.preventDefault();
                          void handleMoveSelected(null);
                        }}
                      >(top level)</a>
                    </li>
                    {#each movePickHits as h (h.id)}
                      <li>
                        <a
                          href="#move-{h.id}"
                          onclick={(e) => {
                            e.preventDefault();
                            void handleMoveSelected(h.id);
                          }}
                        >
                          <span>{h.name}</span>
                          <span class="opacity-50 text-xs">{h.path}</span>
                        </a>
                      </li>
                    {/each}
                  </ul>
                {/if}
              </div>
              <div class="flex flex-wrap gap-2 items-center">
                <span class="font-bold whitespace-nowrap">{liveSel.length} selected</span>
                <div class="join">
                  <button
                    type="button"
                    id="selection-move-up"
                    class="btn btn-xs btn-square join-item"
                    onclick={() => handleShiftSelected(-1)}
                    title="Move selected up"
                    aria-label="Move selected up"
                  ><Icons name="arrow_up" /></button>
                  <button
                    type="button"
                    id="selection-move-down"
                    class="btn btn-xs btn-square join-item"
                    onclick={() => handleShiftSelected(1)}
                    title="Move selected down"
                    aria-label="Move selected down"
                  ><Icons name="arrow_down" /></button>
                </div>
                <button
                  type="button"
                  class="btn btn-xs btn-ghost btn-square"
                  onclick={() => ctrl.clearSelection()}
                  title="Clear selection"
                  aria-label="Clear selection"
                ><Icons name="x_mark" /></button>
                {#if onlySel}
                  <button
                    type="button"
                    class="btn btn-xs btn-ghost btn-square"
                    onclick={() => onHoist(onlySel!.id)}
                    title="Zoom into {onlySel.name}"
                    aria-label="Zoom into {onlySel.name}"
                  ><Icons name="hoist" /></button>
                  <button
                    type="button"
                    class="btn btn-xs btn-ghost btn-square"
                    onclick={() => ctrl.copyText(onlySel!.path)}
                    title="Copy path: {onlySel.path}"
                    aria-label="Copy path"
                  ><Icons name="copy" /></button>
                {/if}
                <button
                  type="button"
                  class="btn btn-xs btn-error btn-outline btn-square"
                  onclick={handleDeleteSelected}
                  title="Delete selected"
                  aria-label="Delete selected"
                ><Icons name="trash" /></button>
                <input
                  type="search"
                  bind:value={movePickQuery}
                  name="q"
                  class="input input-xs input-bordered bg-black flex-1 min-w-[12rem]"
                  placeholder="Move selected under… (type a name)"
                  autocomplete="off"
                />
              </div>
            </form>

            <div class="flex flex-wrap gap-2 items-center">
              <form class="flex gap-1 items-center flex-1 min-w-[14rem]" onsubmit={handleBulkType}>
                <select bind:value={bulkTypeId} name="type_id" class="select select-xs select-bordered bg-black flex-1" aria-label="type for selected">
                  <option value="">Change type of selected to…</option>
                  {#each allTypeOpts as t (t.id)}<option value={String(t.id)}>{t.label}</option>{/each}
                </select>
                <button class="btn btn-xs btn-square" title="Set type" aria-label="Set type"><Icons name="check" /></button>
              </form>
              {#if !onlySel}
                <div class="text-xs opacity-60 flex-1">Select just one node to add children under it quickly.</div>
              {/if}
            </div>

            {#if customFieldInfos.length > 0}
              <div class="flex flex-wrap gap-1.5 items-center text-xs" data-custom-fields-bar>
                <span class="opacity-60 whitespace-nowrap">Custom fields:</span>
                {#each customFieldInfos as cf (cf.name)}
                  <button
                    type="button"
                    class="badge badge-sm gap-1 cursor-pointer hover:bg-neutral-800 {cf.count === liveSel.length ? 'badge-outline border-neutral-700' : 'badge-ghost opacity-75'}"
                    onclick={() => handleBulkFieldDeleteName(cf.name, cf.count, cf.nonEmpty)}
                    title="Delete custom field '{cf.name}' from {cf.count} of {liveSel.length} selected node(s)"
                    aria-label="Delete field {cf.name}"
                  >
                    <span>{cf.name}</span>
                    {#if liveSel.length > 1}
                      <span class="opacity-60">{cf.count}/{liveSel.length}</span>
                    {/if}
                    <span class="text-error font-bold" aria-hidden="true">×</span>
                  </button>
                {/each}
              </div>
            {/if}

            <div class="flex flex-wrap gap-2 items-center">
              <form class="flex flex-wrap gap-1 items-center flex-1 min-w-[16rem]" onsubmit={handleBulkFieldAdd}>
                <input name="name" required class="input input-xs input-bordered bg-black w-32" placeholder="field name" aria-label="field name for selected" />
                <select name="kind" class="select select-xs select-bordered bg-black" aria-label="field kind for selected">
                  {#each ALL_KINDS as k}<option value={k}>{k}</option>{/each}
                </select>
                <input name="value" class="input input-xs input-bordered bg-black w-28" placeholder="value (optional)" aria-label="field value for selected" />
                <input name="enum_values" class="input input-xs input-bordered bg-black w-24" placeholder="enum: a, b" aria-label="enum values for selected" />
                <label class="label cursor-pointer gap-1 text-xs">
                  <input type="checkbox" name="allow_cancelled" class="checkbox checkbox-xs" aria-label="allow cancelled for selected" /> cancelled
                </label>
                <button class="btn btn-xs btn-square" title="Add field to all" aria-label="Add field to all"><Icons name="plus" /></button>
              </form>
            </div>
          </div>
        </div>
      {/if}
    </div>

    {#if treeData.total === 0}
      <p class="opacity-60 p-2 text-sm">Empty — add a node below.</p>
    {/if}

    <ul class="text-sm{ctrl.wrap ? ' tn-wrap' : ''}">
      {#each treeData.rows as r (r.id)}
        <li
          class="tn-row flex items-center gap-1 rounded px-1 {r.current ? 'tn-current bg-primary/30' : r.selected ? 'bg-secondary/25' : ''}"
          id="row-{r.id}"
        >
          <input
            type="checkbox"
            class="checkbox checkbox-xs shrink-0"
            checked={r.selected}
            aria-label="select"
            onchange={() => ctrl.toggleSelect(r.id)}
          />
          <span class="shrink-0" style="width: {r.depth * 1.25}rem"></span>
          {#if r.hasKids}
            <button
              type="button"
              class="w-4 shrink-0 opacity-70"
              aria-label="toggle"
              onclick={() => ctrl.toggleExpand(r.id)}
            >{r.open ? '▾' : '▸'}</button>
          {:else}
            <span class="w-4 shrink-0"></span>
          {/if}
          {#if treeData.slots > 0}
            <span class="tn-checks shrink-0 flex justify-end gap-1" style="width: {treeData.slots * 1.5}rem">
              {#each r.checks as [did, fname, st] (did)}
                <input
                  type="checkbox"
                  class="checkbox checkbox-sm {st === CANCELLED ? 'checkbox-error tn-cancelled' : 'checkbox-success'} shrink-0"
                  checked={Boolean(st)}
                  title="{fname}{st === CANCELLED ? ' (cancelled)' : ''}"
                  aria-label={fname}
                  data-state={st === CANCELLED ? 'cancelled' : st ? 'checked' : 'unchecked'}
                  onchange={(e) => handleToggleCheck(r.id, did, e.currentTarget)}
                />
              {/each}
            </span>
          {/if}
          <a
            class="tn-node-name cursor-pointer hover:underline truncate"
            href="node/{r.id}"
            style={r.color ? `color: ${r.color}` : undefined}
            onclick={(e) => {
              if (!e.metaKey && !e.ctrlKey && !e.shiftKey) {
                e.preventDefault();
                onOpenNode(r.id);
              }
            }}
          >{#if r.icon}{r.icon} {/if}{r.name}</a>
          {#if r.branch}
            <span class="badge badge-info badge-outline badge-xs shrink-0" title="Active branch">⎇ {r.branch}</span>
          {/if}
          {#each r.sheets as [did, sname] (did)}
            <a
              class="btn btn-xs btn-ghost px-1 min-h-0 h-5 opacity-70 hover:opacity-100 shrink-0"
              href="node/{r.id}/sheet/{did}"
              title="Open spreadsheet: {sname}"
              aria-label="Open spreadsheet {sname}"
              onclick={(e) => {
                if (!e.metaKey && !e.ctrlKey && !e.shiftKey) {
                  e.preventDefault();
                  onOpenSheet(r.id, did);
                }
              }}
            >⊞</a>
          {/each}
          {#each r.tags as t (t)}
            <span class="badge badge-ghost badge-xs shrink-0">#{t}</span>
          {/each}
        </li>
      {/each}
    </ul>

    {#if treeData.rows.length < treeData.total}
      <p class="text-xs opacity-60 p-2">
        Showing {treeData.rows.length} of {treeData.total} visible rows — collapse branches or search.
      </p>
    {/if}
  </div>

  <form class="flex gap-1 mt-2 max-w-xl" {...{ 'hx-post': 'node/new' }} onsubmit={handleAddBottom}>
    <input
      bind:value={newNodeName}
      name="name"
      required
      class="input input-sm input-bordered bg-black flex-1"
      placeholder={hoistInfo ? `New child under ${hoistInfo.name}` : 'New top-level node'}
      aria-label={hoistInfo ? `new child under ${hoistInfo.name}` : 'new top-level node'}
    />
    {#if allTypes.length > 1}
      <select
        bind:value={bottomAddTypeId}
        name="type_id"
        class="select select-sm select-bordered bg-black max-w-[8rem] shrink-0"
        aria-label="type for new node"
        title="Type for new node"
      >
        {#each allTypes as t (t.id)}<option value={String(t.id)}>{t.label}</option>{/each}
      </select>
    {/if}
    <button
      class="btn btn-sm btn-primary btn-square"
      title={hoistInfo ? `Add child under ${hoistInfo.name}` : 'Add node'}
      aria-label={hoistInfo ? `Add child under ${hoistInfo.name}` : 'Add node'}
    ><Icons name="plus" /></button>
  </form>
</div>
