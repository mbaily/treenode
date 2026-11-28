<script lang="ts">
  import type { DbController } from '../lib/controller.svelte';
  import * as ops from '../lib/domain/ops';
  import {
    QUERY_HELP_LINES,
    QueryError,
    combineQueryClause,
    combineTagQuery,
    runQuery,
    stripQueryPrefix,
  } from '../lib/domain/query';
  import { allTags } from '../lib/domain/tags';
  import QueryInput from './QueryInput.svelte';

  interface Props {
    ctrl: DbController;
    initialQuery?: string;
    onQueryChange?: (q: string) => void;
    onSearchQuery: (q: string) => void;
    onFilterTree?: (q: string) => void;
  }

  let { ctrl, initialQuery = '', onQueryChange, onSearchQuery, onFilterTree }: Props = $props();

  let filterQuery = $state('');
  let tagNameFilter = $state('');
  let saveName = $state('');
  let renamingTag = $state<string | null>(null);
  let renameDraft = $state('');
  let renameIncludeNested = $state(true);
  let lastSyncedProp = '';

  $effect(() => {
    const incoming = initialQuery ?? '';
    if (incoming !== lastSyncedProp) {
      lastSyncedProp = incoming;
      filterQuery = incoming;
    }
  });

  function updateFilter(next: string) {
    filterQuery = next;
    lastSyncedProp = next;
    onQueryChange?.(next);
  }

  let savedSearches = $derived(
    [...ctrl.tables.saved_search].sort((a, b) => a.position - b.position || a.id - b.id),
  );

  let scoped = $derived.by(() => {
    const q = stripQueryPrefix(filterQuery);
    if (!q) {
      return {
        active: false,
        matchedIds: [] as number[],
        matchedCount: null as number | null,
        error: null as string | null,
        tags: allTags(ctrl.tables, ctrl.index),
      };
    }
    try {
      const ids = runQuery(ctrl.tables, q, { index: ctrl.index });
      return {
        active: true,
        matchedIds: ids,
        matchedCount: ids.length,
        error: null as string | null,
        tags: allTags(ctrl.tables, ctrl.index, ids),
      };
    } catch (e) {
      return {
        active: true,
        matchedIds: [] as number[],
        matchedCount: 0,
        error: e instanceof QueryError ? e.message : (e as Error).message,
        tags: [] as [string, number][],
      };
    }
  });

  let items = $derived.by(() => {
    const needle = tagNameFilter.trim().replace(/^#/, '').toLowerCase();
    return scoped.tags
      .filter(([tag]) => !needle || tag.toLowerCase().includes(needle))
      .map(([tag, count]) => ({
        tag,
        count,
        depth: tag.split('/').length - 1,
      }));
  });

  function activeFilterText(): string {
    return scoped.active && !scoped.error ? stripQueryPrefix(filterQuery) : '';
  }

  function openTag(tag: string) {
    const combined = combineTagQuery(tag, activeFilterText());
    onSearchQuery(`?${combined}`);
  }

  function narrowWithTag(tag: string, negate = false) {
    const clause = negate ? `-#${tag}` : `#${tag}`;
    const base = activeFilterText();
    try {
      updateFilter(combineQueryClause(clause, base));
    } catch {
      updateFilter(base ? `${clause} ${base}` : clause);
    }
  }

  function selectTagMatches(tag: string) {
    const combined = combineTagQuery(tag, activeFilterText());
    try {
      const ids = runQuery(ctrl.tables, combined, { index: ctrl.index });
      ctrl.addToSelection(ids, `selected ${ids.length} node(s) matching ${combined}`);
    } catch (err) {
      ctrl.showToast((err as Error).message, true);
    }
  }

  function selectScopedMatches() {
    if (!scoped.active || scoped.error) return;
    const live = scoped.matchedIds.filter((i) => ctrl.index.isLive(i));
    ctrl.addToSelection(live, `selected ${live.length} node(s)`);
  }

  function insertExample(syntax: string) {
    const token = syntax.split(/\s+/)[0] || syntax;
    const cur = stripQueryPrefix(filterQuery);
    updateFilter(cur ? `${cur} ${token}` : token);
  }

  async function handleRenameTag(oldTag: string, e: SubmitEvent) {
    e.preventDefault();
    const rawNew = renameDraft.trim().replace(/^#/, '');
    if (!rawNew || rawNew.toLowerCase() === oldTag.toLowerCase()) {
      renamingTag = null;
      return;
    }
    const existing = new Set(allTags(ctrl.tables, ctrl.index).map(([t]) => t));
    const merging = existing.has(rawNew.toLowerCase());
    if (merging && !confirm(`#${rawNew.toLowerCase()} already exists — merge #${oldTag} into it?`)) {
      return;
    }
    const inc = renameIncludeNested;
    const changed = await ctrl.mutate(
      `Rename #${oldTag} to #${rawNew}`,
      (ctx) => {
        const n = ops.renameTag(ctx, oldTag, rawNew, inc);
        return {
          result: n,
          syncType: 'tag.rename',
          payload: { old: oldTag, new: rawNew, include_nested: inc },
        };
      },
      '',
    );
    if (changed !== null) {
      renamingTag = null;
      ctrl.showToast(
        `${merging ? 'merged' : 'renamed'} #${oldTag} → #${rawNew.toLowerCase()} on ${changed} node(s)`,
      );
    }
  }

  async function handleSaveFilter(e: SubmitEvent) {
    e.preventDefault();
    const name = saveName.trim();
    const query = stripQueryPrefix(filterQuery);
    if (!name || !query) return;
    const res = await ctrl.mutate(
      `Save search '${name}'`,
      (ctx) => {
        const r = ops.saveSearch(ctx, name, query);
        return { result: r, syncType: 'saved_search.save', payload: { temp_id: r.id, name, query } };
      },
      '',
    );
    if (res) {
      saveName = '';
      ctrl.showToast(`saved search '${name}' (${res.hits.length} match(es))`);
    }
  }
</script>

<div class="flex flex-col gap-3 max-w-4xl">
  <div class="flex flex-wrap items-baseline gap-2">
    <h2 class="text-xl font-bold">Tags</h2>
    {#if scoped.active && !scoped.error}
      <span class="text-xs opacity-60" data-tags-scope-status>
        from {scoped.matchedCount} matching node(s)
      </span>
    {/if}
  </div>

  <div class="flex flex-wrap items-start gap-2">
    <QueryInput
      {ctrl}
      id="tags-query-filter"
      multiline
      rows={1}
      value={filterQuery}
      onInput={updateFilter}
      placeholder="Filter nodes by query… e.g. completed=false, type:Task, (#work OR #home)"
      ariaLabel="Filter tags by node query"
      className="textarea textarea-sm textarea-bordered bg-black font-mono min-h-[2rem] py-1"
      wrapperClass="flex-1 min-w-[14rem]"
    />

    {#if savedSearches.length > 0}
      <select
        class="select select-sm select-bordered bg-black max-w-[14rem]"
        aria-label="Filter tags by saved search"
        value={savedSearches.some((s) => s.query === stripQueryPrefix(filterQuery)) ? stripQueryPrefix(filterQuery) : ''}
        onchange={(e) => {
          const v = (e.currentTarget as HTMLSelectElement).value;
          if (v) updateFilter(v);
        }}
      >
        <option value="">Saved search…</option>
        {#each savedSearches as s (s.id)}
          <option value={s.query}>{s.name}</option>
        {/each}
      </select>
    {/if}

    {#if filterQuery.trim()}
      <button
        type="button"
        class="btn btn-sm btn-ghost"
        onclick={() => updateFilter('')}
      >Clear</button>
    {/if}
  </div>

  <div class="flex flex-wrap items-center gap-2">
    <input
      id="tags-name-filter"
      type="search"
      bind:value={tagNameFilter}
      placeholder="Filter tag names…"
      aria-label="Filter tag names"
      class="input input-xs input-bordered bg-black w-56"
      autocomplete="off"
    />
    {#if scoped.active && !scoped.error}
      {#if onFilterTree}
        <button
          type="button"
          class="btn btn-xs btn-ghost"
          onclick={() => onFilterTree(stripQueryPrefix(filterQuery))}
          title="Filter the tree view to nodes matching this query"
        >Filter tree</button>
      {/if}
      <button
        type="button"
        class="btn btn-xs btn-ghost"
        onclick={() => onSearchQuery(`?${stripQueryPrefix(filterQuery)}`)}
        title="Show matching nodes in search dropdown"
      >Show nodes</button>
      <button
        type="button"
        class="btn btn-xs btn-ghost"
        onclick={selectScopedMatches}
        title="Add all matching nodes to selection"
      >Select matches</button>
    {/if}
  </div>

  {#if scoped.error}
    <div class="text-error text-xs" role="alert" data-tags-query-error>{scoped.error}</div>
  {:else if scoped.active && !ctrl.readonly}
    <form class="flex flex-wrap items-center gap-2" onsubmit={handleSaveFilter}>
      <input
        bind:value={saveName}
        name="name"
        required
        class="input input-xs input-bordered bg-black w-56"
        placeholder="Save this filter as…"
        aria-label="Save tags filter name"
      />
      <button type="submit" class="btn btn-xs">Save filter</button>
    </form>
  {/if}

  <details class="text-xs opacity-80">
    <summary class="cursor-pointer opacity-70 hover:opacity-100 select-none">Query syntax help</summary>
    <div class="mt-2 p-2.5 rounded border border-neutral-800 bg-neutral-950 flex flex-col gap-1">
      {#each QUERY_HELP_LINES as [syntax, desc] (syntax)}
        <div class="flex flex-wrap gap-x-3 gap-y-0.5 items-baseline">
          <button
            type="button"
            class="font-mono text-info shrink-0 hover:underline text-left"
            title="Click to add example to query"
            onclick={() => insertExample(syntax)}
          >{syntax}</button>
          <span class="opacity-70">{desc}</span>
        </div>
      {/each}
    </div>
  </details>

  <ul class="text-sm flex flex-col gap-0.5">
    {#each items as it (it.tag)}
      <li
        class="flex flex-wrap items-center gap-1.5 py-0.5 px-1 rounded hover:bg-neutral-900/60"
        style="padding-left: {0.25 + it.depth * 1.25}rem"
      >
        {#if renamingTag === it.tag}
          <form class="flex flex-wrap items-center gap-1.5 flex-1" onsubmit={(e) => handleRenameTag(it.tag, e)}>
            <input
              bind:value={renameDraft}
              required
              class="input input-xs input-bordered bg-black w-40 font-mono"
              aria-label="New tag name"
              placeholder="#new-tag"
            />
            <label class="label cursor-pointer gap-1 py-0 text-xs">
              <input type="checkbox" bind:checked={renameIncludeNested} class="checkbox checkbox-xs" />
              <span>nested</span>
            </label>
            <button type="submit" class="btn btn-xs btn-primary">Save</button>
            <button type="button" class="btn btn-xs btn-ghost" onclick={() => { renamingTag = null; }}>Cancel</button>
          </form>
        {:else}
          <a
            class="link font-medium"
            href="#tag-{it.tag}"
            onclick={(e) => {
              e.preventDefault();
              e.stopPropagation();
              openTag(it.tag);
            }}
          >#{it.tag}</a>
          <span class="opacity-50 text-xs">{it.count}</span>
          <div class="flex items-center gap-1 ml-auto">
            <button
              type="button"
              class="btn btn-xs btn-ghost px-1.5 min-h-0 h-5"
              title="Narrow node filter by adding #{it.tag}"
              aria-label="Include #{it.tag} in filter"
              onclick={() => narrowWithTag(it.tag, false)}
            >+</button>
            <button
              type="button"
              class="btn btn-xs btn-ghost px-1.5 min-h-0 h-5"
              title="Exclude -#{it.tag} from node filter"
              aria-label="Exclude #{it.tag} from filter"
              onclick={() => narrowWithTag(it.tag, true)}
            >−</button>
            {#if onFilterTree}
              <button
                type="button"
                class="btn btn-xs btn-ghost px-1.5 min-h-0 h-5"
                title="Filter tree by #{it.tag}"
                onclick={() => onFilterTree(combineTagQuery(it.tag, activeFilterText()))}
              >Tree</button>
            {/if}
            <button
              type="button"
              class="btn btn-xs btn-ghost px-1.5 min-h-0 h-5"
              title="Select all nodes carrying #{it.tag}"
              onclick={() => selectTagMatches(it.tag)}
            >Select</button>
            {#if !ctrl.readonly}
              <button
                type="button"
                class="btn btn-xs btn-ghost px-1.5 min-h-0 h-5"
                title="Rename or merge #{it.tag}"
                onclick={() => {
                  renamingTag = it.tag;
                  renameDraft = `#${it.tag}`;
                  renameIncludeNested = true;
                }}
              >Rename</button>
            {/if}
          </div>
        {/if}
      </li>
    {:else}
      {#if !scoped.error}
        <li class="opacity-50">
          {#if tagNameFilter.trim()}
            No tags match '{tagNameFilter.trim()}'.
          {:else if scoped.active}
            No tags on nodes matching this query.
          {:else}
            No tags yet.
          {/if}
        </li>
      {/if}
    {/each}
  </ul>
</div>
