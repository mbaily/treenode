<script lang="ts">
  import type { DbController } from '../lib/controller.svelte';
  import * as ops from '../lib/domain/ops';
  import {
    QUERY_HELP_LINES,
    QueryError,
    combineTagQuery,
    runQuery,
  } from '../lib/domain/query';
  import { allTags } from '../lib/domain/tags';

  interface Props {
    ctrl: DbController;
    initialQuery?: string;
    onQueryChange?: (q: string) => void;
    onSearchQuery: (q: string) => void;
  }

  let { ctrl, initialQuery = '', onQueryChange, onSearchQuery }: Props = $props();

  let filterQuery = $state('');
  let saveName = $state('');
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
    const q = filterQuery.trim();
    if (!q) {
      return {
        active: false,
        matchedCount: null as number | null,
        error: null as string | null,
        tags: allTags(ctrl.tables, ctrl.index),
      };
    }
    try {
      const ids = runQuery(ctrl.tables, q, { index: ctrl.index });
      return {
        active: true,
        matchedCount: ids.length,
        error: null as string | null,
        tags: allTags(ctrl.tables, ctrl.index, ids),
      };
    } catch (e) {
      return {
        active: true,
        matchedCount: 0,
        error: e instanceof QueryError ? e.message : (e as Error).message,
        tags: [] as [string, number][],
      };
    }
  });

  let items = $derived(
    scoped.tags.map(([tag, count]) => ({
      tag,
      count,
      depth: tag.split('/').length - 1,
    })),
  );

  function openTag(tag: string) {
    const activeFilter = scoped.active && !scoped.error ? filterQuery.trim() : '';
    const combined = combineTagQuery(tag, activeFilter);
    onSearchQuery(`?${combined}`);
  }

  async function handleSaveFilter(e: SubmitEvent) {
    e.preventDefault();
    const name = saveName.trim();
    const query = filterQuery.trim();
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

<div class="flex flex-col gap-3 max-w-3xl">
  <div class="flex flex-wrap items-baseline gap-2">
    <h2 class="text-xl font-bold">Tags</h2>
    {#if scoped.active && !scoped.error}
      <span class="text-xs opacity-60" data-tags-scope-status>
        from {scoped.matchedCount} matching node(s)
      </span>
    {/if}
  </div>

  <div class="flex flex-wrap items-center gap-2">
    <input
      id="tags-query-filter"
      type="search"
      value={filterQuery}
      oninput={(e) => updateFilter((e.currentTarget as HTMLInputElement).value)}
      placeholder="Filter nodes by query… e.g. completed=false, type:Task, (#work OR #home)"
      aria-label="Filter tags by node query"
      class="input input-sm input-bordered bg-black flex-1 min-w-[14rem]"
      autocomplete="off"
    />

    {#if savedSearches.length > 0}
      <select
        class="select select-sm select-bordered bg-black max-w-[14rem]"
        aria-label="Filter tags by saved search"
        value={savedSearches.some((s) => s.query === filterQuery.trim()) ? filterQuery.trim() : ''}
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
        <div class="flex flex-wrap gap-x-3 gap-y-0.5">
          <code class="font-mono text-info shrink-0">{syntax}</code>
          <span class="opacity-70">{desc}</span>
        </div>
      {/each}
    </div>
  </details>

  <ul class="text-sm">
    {#each items as it (it.tag)}
      <li style="padding-left: {it.depth * 1.25}rem">
        <a
          class="link"
          href="#tag-{it.tag}"
          onclick={(e) => {
            e.preventDefault();
            e.stopPropagation();
            openTag(it.tag);
          }}
        >#{it.tag}</a>
        <span class="opacity-50">{it.count}</span>
      </li>
    {:else}
      {#if !scoped.error}
        <li class="opacity-50">
          {#if scoped.active}
            No tags on nodes matching this query.
          {:else}
            No tags yet.
          {/if}
        </li>
      {/if}
    {/each}
  </ul>
</div>
