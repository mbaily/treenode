<script lang="ts">
  import type { DbController } from '../lib/controller.svelte';
  import { ALL_KINDS, ROLLUP_OPTIONS, type ParsedFieldDef } from '../lib/domain/fields';
  import * as ops from '../lib/domain/ops';
  import {
    childTypes,
    effectiveColor,
    effectiveIcon,
    effectiveTypeFields,
    getType,
    ownDefaultTags,
    ownFieldDefs,
    safeColor,
    typeOptions,
    typeSubtree,
  } from '../lib/domain/typesys';
  import type { FieldKind, TypeRow } from '../lib/types';

  interface Props {
    ctrl: DbController;
    onSearchQuery: (q: string) => void;
  }

  let { ctrl, onSearchQuery }: Props = $props();

  let newTypeName = $state('');
  let newTypeParent = $state('1');
  let openFieldEdits = $state<Set<number>>(new Set());
  let openOverrides = $state<Set<string>>(new Set());

  interface TypeDisplayRow {
    t: TypeRow;
    depth: number;
    fields: ParsedFieldDef[];
    inherited: {
      base: ParsedFieldDef;
      eff: ParsedFieldDef;
      fromType: string;
      overridden: boolean;
    }[];
    validParents: { id: number; name: string; label: string }[];
    count: number;
    icon: string | null;
    color: string | null;
    tags: string[];
  }

  let allOpts = $derived(typeOptions(ctrl.tables));

  let rows = $derived.by((): TypeDisplayRow[] => {
    const tables = ctrl.tables;
    const idx = ctrl.index;
    const counts = new Map<number, number>();
    for (const nid of idx.walk()) {
      const tid = idx.get(nid)!.type_id;
      counts.set(tid, (counts.get(tid) ?? 0) + 1);
    }
    const out: TypeDisplayRow[] = [];
    const stack: [number, number][] = childTypes(tables, null)
      .reverse()
      .map((t) => [t.id, 0]);
    while (stack.length > 0) {
      const [tid, depth] = stack.pop()!;
      const t = getType(tables, tid);
      const ownAll = ownFieldDefs(tables, 'type', tid);
      const own = ownAll.filter((d) => d.overrides_def_id === null);
      const overrideBases = new Set(
        ownAll.filter((d) => d.overrides_def_id !== null).map((d) => d.overrides_def_id!),
      );
      const effMap = new Map(effectiveTypeFields(tables, tid).map((d) => [d.id, d]));
      const inherited: TypeDisplayRow['inherited'] = [];
      if (t.parent_id !== null) {
        for (const base of effectiveTypeFields(tables, t.parent_id)) {
          inherited.push({
            base,
            eff: effMap.get(base.id) ?? base,
            fromType: getType(tables, base.owner_id).name,
            overridden: overrideBases.has(base.id),
          });
        }
      }
      const subIds = new Set(typeSubtree(tables, tid));
      out.push({
        t,
        depth,
        fields: own,
        inherited,
        validParents: allOpts.filter((o) => !subIds.has(o.id)),
        count: counts.get(tid) ?? 0,
        icon: effectiveIcon(tables, tid),
        color: safeColor(effectiveColor(tables, tid)),
        tags: ownDefaultTags(tables, tid),
      });
      for (const c of childTypes(tables, tid).reverse()) {
        stack.push([c.id, depth + 1]);
      }
    }
    return out;
  });

  function parseOptsFromForm(fd: FormData, kind: FieldKind): Record<string, unknown> {
    const rl = String(fd.get('rollup') ?? '').trim();
    const opts: Record<string, unknown> = {
      required: Boolean(fd.get('required')),
      default_value: String(fd.get('default_value') ?? '').trim() || null,
      min_value: String(fd.get('min_value') ?? '').trim() || null,
      max_value: String(fd.get('max_value') ?? '').trim() || null,
      regex: String(fd.get('regex') ?? '').trim() || null,
      rollup: rl && rl !== 'none' ? rl : null,
      allow_cancelled: kind === 'checkbox' ? Boolean(fd.get('allow_cancelled')) : false,
    };
    if (kind === 'enum') {
      const vals = String(fd.get('enum_values') ?? '')
        .split(',')
        .map((v) => v.trim())
        .filter(Boolean);
      opts.enum_values = vals.length > 0 ? vals : null;
    } else {
      opts.enum_values = null;
    }
    return opts;
  }

  async function handleCreateType(e: SubmitEvent) {
    e.preventDefault();
    const name = newTypeName.trim();
    const parentId = Number(newTypeParent || '1');
    const tid = await ctrl.mutate(
      `Create type '${name}'`,
      (ctx) => {
        const id = ops.createType(ctx, name, parentId);
        return { result: id, syncType: 'type.create', payload: { temp_id: id, name, parent_id: parentId } };
      },
      `created type '${name}'`,
    );
    if (tid !== null) newTypeName = '';
  }

  async function handleRenameType(tid: number, e: SubmitEvent) {
    e.preventDefault();
    const fd = new FormData(e.currentTarget as HTMLFormElement);
    const name = String(fd.get('name') ?? '').trim();
    await ctrl.mutate(
      `Rename type to '${name}'`,
      (ctx) => {
        ops.renameType(ctx, tid, name);
        return { result: undefined, syncType: 'type.rename', payload: { type_id: tid, name } };
      },
      `renamed type to '${name}'`,
    );
  }

  async function handleMoveType(tid: number, e: SubmitEvent) {
    e.preventDefault();
    const fd = new FormData(e.currentTarget as HTMLFormElement);
    const parentId = Number(fd.get('parent_id') || '1');
    const pName = getType(ctrl.tables, parentId).name;
    await ctrl.mutate(
      'Move type',
      (ctx) => {
        ops.moveType(ctx, tid, parentId);
        return { result: undefined, syncType: 'type.move', payload: { type_id: tid, parent_id: parentId } };
      },
      `moved type under '${pName}'`,
    );
  }

  async function handleShiftType(tid: number, dir: 'up' | 'down') {
    let moved = false;
    await ctrl.mutate(
      'Move type',
      (ctx) => {
        moved = ops.shiftType(ctx, tid, dir);
        return { result: moved, syncType: 'type.shift', payload: { type_id: tid, direction: dir } };
      },
      '',
    );
    ctrl.showToast(moved ? `moved type ${dir}` : "can't move further");
  }

  async function handleDeleteType(tid: number, name: string) {
    if (!confirm(`Delete type '${name}'? Its nodes get the parent type.`)) return;
    await ctrl.mutate(
      'Delete type',
      (ctx) => {
        ops.deleteType(ctx, tid);
        return { result: undefined, syncType: 'type.delete', payload: { type_id: tid, reassign: true } };
      },
      'type deleted (its nodes now use the parent type)',
    );
  }

  async function handleStyle(tid: number, e: SubmitEvent) {
    e.preventDefault();
    const fd = new FormData(e.currentTarget as HTMLFormElement);
    const icon = String(fd.get('icon') ?? '').trim() || null;
    const color = String(fd.get('color') ?? '').trim() || null;
    const tags = String(fd.get('tags') ?? '').trim().split(/\s+/).filter(Boolean);
    await ctrl.mutate(
      'Edit type',
      (ctx) => {
        ops.setTypeStyle(ctx, tid, icon, color, tags);
        return { result: undefined, syncType: 'type.style', payload: { type_id: tid, icon, color, tags } };
      },
      'type saved',
    );
  }

  async function handleChildType(tid: number, tname: string, val: string) {
    const ctid = val ? Number(val) : null;
    const what = ctid !== null ? getType(ctrl.tables, ctid).name : 'inherited / Node';
    await ctrl.mutate(
      'Set child type',
      (ctx) => {
        ops.setTypeChildType(ctx, tid, ctid);
        return { result: undefined, syncType: 'type.child_type', payload: { type_id: tid, child_type_id: ctid } };
      },
      `new children of ${tname}: ${what}`,
    );
  }

  async function handleAddField(tid: number, e: SubmitEvent) {
    e.preventDefault();
    const form = e.currentTarget as HTMLFormElement;
    const fd = new FormData(form);
    const name = String(fd.get('name') ?? '').trim();
    const kind = String(fd.get('kind') ?? 'string') as FieldKind;
    const opts = parseOptsFromForm(fd, kind);
    const did = await ctrl.mutate(
      `Add field '${name}'`,
      (ctx) => {
        const id = ops.addFieldDef(ctx, 'type', tid, name, kind, opts);
        return {
          result: id,
          syncType: 'field_def.add',
          payload: { temp_id: id, owner_kind: 'type', owner_id: tid, name, kind, ...opts },
        };
      },
      `added field '${name}'`,
    );
    if (did !== null) form.reset();
  }

  async function handleEditField(did: number, e: SubmitEvent) {
    e.preventDefault();
    const fd = new FormData(e.currentTarget as HTMLFormElement);
    const name = String(fd.get('name') ?? '').trim();
    const kind = String(fd.get('kind') ?? 'string') as FieldKind;
    const opts = parseOptsFromForm(fd, kind);
    const ok = await ctrl.mutate(
      'Edit field',
      (ctx) => {
        ops.updateFieldDef(ctx, did, { name, kind, opts });
        return { result: true, syncType: 'field_def.update', payload: { def_id: did, name, kind, ...opts } };
      },
      `updated field '${name}'`,
    );
    if (ok) {
      const next = new Set(openFieldEdits);
      next.delete(did);
      openFieldEdits = next;
    }
  }

  async function handleDeleteField(did: number, name: string) {
    if (!confirm(`Delete field '${name}' and all its values?`)) return;
    await ctrl.mutate(
      'Delete field',
      (ctx) => {
        ops.deleteFieldDef(ctx, did);
        return { result: undefined, syncType: 'field_def.delete', payload: { def_id: did } };
      },
      'field deleted',
    );
  }

  async function handleOverride(tid: number, base: ParsedFieldDef, e: SubmitEvent) {
    e.preventDefault();
    const fd = new FormData(e.currentTarget as HTMLFormElement);
    const opts = parseOptsFromForm(fd, base.kind);
    const ok = await ctrl.mutate(
      'Override field',
      (ctx) => {
        ops.setFieldOverride(ctx, tid, base.id, opts);
        return { result: true, syncType: 'field_def.override', payload: { type_id: tid, base_def_id: base.id, ...opts } };
      },
      `saved override for '${base.name}'`,
    );
    if (ok) {
      const next = new Set(openOverrides);
      next.delete(`${tid}-${base.id}`);
      openOverrides = next;
    }
  }

  async function handleResetOverride(tid: number, base: ParsedFieldDef) {
    await ctrl.mutate(
      'Override field',
      (ctx) => {
        ops.setFieldOverride(ctx, tid, base.id, null);
        return { result: undefined, syncType: 'field_def.override', payload: { type_id: tid, base_def_id: base.id, reset: true } };
      },
      `reset override for '${base.name}'`,
    );
  }

  function toggleFieldEdit(did: number) {
    const next = new Set(openFieldEdits);
    if (next.has(did)) next.delete(did);
    else next.add(did);
    openFieldEdits = next;
  }

  function toggleOverrideEdit(key: string) {
    const next = new Set(openOverrides);
    if (next.has(key)) next.delete(key);
    else next.add(key);
    openOverrides = next;
  }
</script>

<div class="flex flex-col gap-4 max-w-5xl">
  <h2 class="text-xl font-bold">Types</h2>
  {#if !ctrl.readonly}
    <form class="flex flex-wrap gap-1 items-center" onsubmit={handleCreateType}>
      <input bind:value={newTypeName} name="name" required class="input input-sm input-bordered bg-black" placeholder="New type name" />
      <span class="text-sm opacity-60">under</span>
      <select bind:value={newTypeParent} name="parent_id" class="select select-sm select-bordered bg-black">
        {#each allOpts as t (t.id)}<option value={String(t.id)}>{t.label}</option>{/each}
      </select>
      <button class="btn btn-sm btn-primary">Create type</button>
    </form>
  {/if}

  {#each rows as r (r.t.id)}
    <div class="border border-neutral-800 rounded p-3" style="margin-left: {r.depth * 1.5}rem">
      <div class="flex flex-wrap items-center gap-2">
        <span class="font-bold" style={r.color ? `color: ${r.color}` : undefined}>
          {#if r.icon}{r.icon} {/if}{r.t.name}
        </span>
        <a
          class="link text-xs opacity-60 hover:opacity-100"
          href="#type-{r.t.id}"
          onclick={(e) => {
            e.preventDefault();
            const qName = /[\s()]/.test(r.t.name) ? `"${r.t.name}"` : r.t.name;
            onSearchQuery(`?type:${qName}`);
          }}
          title="Show all nodes of type {r.t.name}"
        >{r.count} node(s)</a>
        {#if r.t.builtin}<span class="text-xs opacity-50">· built-in</span>{/if}
        {#if !r.t.builtin && !ctrl.readonly}
          <div class="flex items-center gap-1 ml-auto">
            <button type="button" class="btn btn-xs btn-ghost btn-square" onclick={() => handleShiftType(r.t.id, 'up')} title="Move type up" aria-label="Move {r.t.name} up">↑</button>
            <button type="button" class="btn btn-xs btn-ghost btn-square" onclick={() => handleShiftType(r.t.id, 'down')} title="Move type down" aria-label="Move {r.t.name} down">↓</button>
            <button type="button" class="btn btn-xs btn-ghost text-error" onclick={() => handleDeleteType(r.t.id, r.t.name)}>delete type</button>
          </div>
        {/if}
      </div>

      {#if !r.t.builtin && !ctrl.readonly}
        <details class="mt-2 text-xs">
          <summary class="cursor-pointer opacity-60 hover:opacity-100">Rename / move type</summary>
          <div class="flex flex-wrap gap-2 mt-1.5 items-center">
            <form class="flex gap-1 items-center" onsubmit={(e) => handleRenameType(r.t.id, e)}>
              <input name="name" value={r.t.name} required class="input input-xs input-bordered bg-black w-40" aria-label="Rename {r.t.name}" />
              <button class="btn btn-xs">Rename</button>
            </form>
            <form class="flex gap-1 items-center" onsubmit={(e) => handleMoveType(r.t.id, e)}>
              <span class="opacity-60">parent</span>
              <select name="parent_id" value={String(r.t.parent_id ?? 1)} class="select select-xs select-bordered bg-black" aria-label="Parent of {r.t.name}">
                {#each r.validParents as t (t.id)}<option value={String(t.id)}>{t.label}</option>{/each}
              </select>
              <button class="btn btn-xs">Move</button>
            </form>
          </div>
        </details>
      {/if}

      <form class="flex flex-wrap gap-1 mt-2 items-center text-sm" onsubmit={(e) => handleStyle(r.t.id, e)}>
        <input name="icon" value={r.t.icon ?? ''} class="input input-xs input-bordered bg-black w-16" placeholder="icon" />
        <input name="color" value={r.t.color ?? ''} class="input input-xs input-bordered bg-black w-28" placeholder="colour" />
        <input name="tags" value={r.tags.map((t) => `#${t}`).join(' ')} class="input input-xs input-bordered bg-black w-48" placeholder="default tags" />
        <button class="btn btn-xs">Save</button>
      </form>

      <div class="flex gap-1 mt-2 items-center text-sm">
        <span class="opacity-70">New children are</span>
        <select
          name="child_type_id"
          value={r.t.child_type_id !== null ? String(r.t.child_type_id) : ''}
          class="select select-xs select-bordered bg-black"
          aria-label="new children of {r.t.name}"
          onchange={(e) => handleChildType(r.t.id, r.t.name, (e.currentTarget as HTMLSelectElement).value)}
        >
          <option value="">— (inherited, or plain Node)</option>
          {#each allOpts as t (t.id)}<option value={String(t.id)}>{t.label}</option>{/each}
        </select>
      </div>

      {#if r.fields.length > 0}
        <ul class="text-sm mt-2 flex flex-col gap-1">
          {#each r.fields as d (d.id)}
            <li class="border-l-2 border-neutral-800 pl-2">
              <div class="flex flex-wrap items-center gap-2">
                <span class="font-medium">{d.name}</span>
                <span class="text-xs opacity-50">
                  {d.kind}{#if d.required}, required{/if}{#if d.default_value !== null}, default {d.default_value}{/if}{#if d.min_value !== null}, min {d.min_value}{/if}{#if d.max_value !== null}, max {d.max_value}{/if}{#if d.regex}, regex /{d.regex}/{/if}{#if d.enum_values}, {d.enum_values.join('/')}{/if}{#if d.rollup && d.rollup !== 'none'}, rollup {d.rollup}{/if}{#if d.allow_cancelled}, allow cancelled{/if}
                </span>
                {#if !ctrl.readonly}
                  <a class="link opacity-60 text-xs" href="#edit-{d.id}" onclick={(e) => { e.preventDefault(); toggleFieldEdit(d.id); }}>edit</a>
                  <a class="link text-error opacity-60 text-xs" href="#del-{d.id}" onclick={(e) => { e.preventDefault(); void handleDeleteField(d.id, d.name); }}>delete</a>
                {/if}
              </div>
              {#if !ctrl.readonly && openFieldEdits.has(d.id)}
                <form
                  class="flex flex-wrap gap-1 mt-1.5 items-center text-xs bg-neutral-950 border border-neutral-800 rounded p-2"
                  onsubmit={(e) => handleEditField(d.id, e)}
                >
                  <input name="name" value={d.name} required class="input input-xs input-bordered bg-black w-32" placeholder="field name" aria-label="Edit field name" />
                  <select name="kind" value={d.kind} class="select select-xs select-bordered bg-black" aria-label="Edit field kind">
                    {#each ALL_KINDS as k}<option value={k}>{k}</option>{/each}
                  </select>
                  <input name="default_value" value={d.default_value ?? ''} class="input input-xs input-bordered bg-black w-24" placeholder="default" />
                  <input name="min_value" value={d.min_value ?? ''} class="input input-xs input-bordered bg-black w-20" placeholder="min" />
                  <input name="max_value" value={d.max_value ?? ''} class="input input-xs input-bordered bg-black w-20" placeholder="max" />
                  <input name="regex" value={d.regex ?? ''} class="input input-xs input-bordered bg-black w-28 font-mono" placeholder="regex" />
                  <input name="enum_values" value={d.enum_values ? d.enum_values.join(', ') : ''} class="input input-xs input-bordered bg-black w-28" placeholder="enum: a, b" />
                  <select name="rollup" value={d.rollup ?? 'none'} class="select select-xs select-bordered bg-black" aria-label="Edit field rollup">
                    {#each ROLLUP_OPTIONS as rl}<option value={rl}>rollup: {rl}</option>{/each}
                  </select>
                  <label class="label cursor-pointer gap-1"><input type="checkbox" name="required" class="checkbox checkbox-xs" checked={d.required} /> required</label>
                  <label class="label cursor-pointer gap-1"><input type="checkbox" name="allow_cancelled" class="checkbox checkbox-xs" checked={d.allow_cancelled} /> allow cancelled</label>
                  <button class="btn btn-xs btn-primary">Save</button>
                </form>
              {/if}
            </li>
          {/each}
        </ul>
      {/if}

      {#if r.inherited.length > 0}
        <div class="mt-2">
          <div class="text-xs opacity-50 mb-1">Inherited fields</div>
          <ul class="text-xs flex flex-col gap-1">
            {#each r.inherited as inh (inh.base.id)}
              {@const okey = `${r.t.id}-${inh.base.id}`}
              <li class="border-l-2 border-neutral-800 pl-2">
                <div class="flex flex-wrap items-center gap-2">
                  <span class="opacity-80">{inh.eff.name}</span>
                  <span class="opacity-50">
                    from {inh.fromType} · {inh.eff.kind}{#if inh.eff.required}, required{/if}{#if inh.eff.default_value !== null}, default {inh.eff.default_value}{/if}{#if inh.eff.min_value !== null}, min {inh.eff.min_value}{/if}{#if inh.eff.max_value !== null}, max {inh.eff.max_value}{/if}{#if inh.eff.regex}, regex /{inh.eff.regex}/{/if}{#if inh.eff.enum_values}, {inh.eff.enum_values.join('/')}{/if}{#if inh.eff.rollup && inh.eff.rollup !== 'none'}, rollup {inh.eff.rollup}{/if}{#if inh.eff.allow_cancelled}, allow cancelled{/if}
                  </span>
                  {#if inh.overridden}<span class="badge badge-xs badge-info badge-outline">overridden</span>{/if}
                  {#if !ctrl.readonly}
                    <a class="link opacity-60" href="#ovr-{okey}" onclick={(e) => { e.preventDefault(); toggleOverrideEdit(okey); }}>override</a>
                    {#if inh.overridden}
                      <a class="link text-error opacity-60" href="#rst-{okey}" onclick={(e) => { e.preventDefault(); void handleResetOverride(r.t.id, inh.base); }}>reset</a>
                    {/if}
                  {/if}
                </div>
                {#if !ctrl.readonly && openOverrides.has(okey)}
                  <form
                    class="flex flex-wrap gap-1 mt-1.5 items-center bg-neutral-950 border border-neutral-800 rounded p-2"
                    onsubmit={(e) => handleOverride(r.t.id, inh.base, e)}
                  >
                    <input name="default_value" value={inh.eff.default_value ?? ''} class="input input-xs input-bordered bg-black w-24" placeholder="default" />
                    <input name="min_value" value={inh.eff.min_value ?? ''} class="input input-xs input-bordered bg-black w-20" placeholder="min" />
                    <input name="max_value" value={inh.eff.max_value ?? ''} class="input input-xs input-bordered bg-black w-20" placeholder="max" />
                    <input name="regex" value={inh.eff.regex ?? ''} class="input input-xs input-bordered bg-black w-28 font-mono" placeholder="regex" />
                    <input name="enum_values" value={inh.eff.enum_values ? inh.eff.enum_values.join(', ') : ''} class="input input-xs input-bordered bg-black w-28" placeholder="enum: a, b" />
                    <select name="rollup" value={inh.eff.rollup ?? 'none'} class="select select-xs select-bordered bg-black" aria-label="Override rollup">
                      {#each ROLLUP_OPTIONS as rl}<option value={rl}>rollup: {rl}</option>{/each}
                    </select>
                    <label class="label cursor-pointer gap-1"><input type="checkbox" name="required" class="checkbox checkbox-xs" checked={inh.eff.required} /> required</label>
                    {#if inh.base.kind === 'checkbox'}
                      <label class="label cursor-pointer gap-1"><input type="checkbox" name="allow_cancelled" class="checkbox checkbox-xs" checked={inh.eff.allow_cancelled} /> allow cancelled</label>
                    {/if}
                    <button class="btn btn-xs btn-primary">Save override</button>
                  </form>
                {/if}
              </li>
            {/each}
          </ul>
        </div>
      {/if}

      {#if !ctrl.readonly}
        <form class="flex flex-wrap gap-1 mt-2 items-center text-sm" onsubmit={(e) => handleAddField(r.t.id, e)}>
          <input name="name" required class="input input-xs input-bordered bg-black w-32" placeholder="field name" />
          <select name="kind" class="select select-xs select-bordered bg-black">
            {#each ALL_KINDS as k}<option value={k}>{k}</option>{/each}
          </select>
          <input name="default_value" class="input input-xs input-bordered bg-black w-24" placeholder="default" />
          <input name="min_value" class="input input-xs input-bordered bg-black w-20" placeholder="min" />
          <input name="max_value" class="input input-xs input-bordered bg-black w-20" placeholder="max" />
          <input name="regex" class="input input-xs input-bordered bg-black w-24 font-mono" placeholder="regex" />
          <input name="enum_values" class="input input-xs input-bordered bg-black w-28" placeholder="enum: a, b" />
          <select name="rollup" class="select select-xs select-bordered bg-black" aria-label="New field rollup">
            {#each ROLLUP_OPTIONS as rl}<option value={rl}>rollup: {rl}</option>{/each}
          </select>
          <label class="label cursor-pointer gap-1"><input type="checkbox" name="required" class="checkbox checkbox-xs" /> required</label>
          <label class="label cursor-pointer gap-1"><input type="checkbox" name="allow_cancelled" class="checkbox checkbox-xs" /> allow cancelled</label>
          <button class="btn btn-xs">Add field</button>
        </form>
      {/if}
    </div>
  {/each}
</div>
