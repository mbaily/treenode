<script lang="ts">
  import type { DbController } from '../lib/controller.svelte';
  import * as ops from '../lib/domain/ops';
  import { runQuery } from '../lib/domain/query';
  import Icons from './Icons.svelte';

  interface Props {
    ctrl: DbController;
    onOpenNode: (id: number, reveal?: boolean) => void;
    onRevealInTree: (id: number) => void;
    onHoist: (id: number) => void;
    onSearchQuery: (q: string) => void;
  }

  let { ctrl, onOpenNode, onRevealInTree, onHoist, onSearchQuery }: Props = $props();

  let newSearchName = $state('');
  let newSearchQuery = $state('');

  let bookmarks = $derived.by(() => {
    const idx = ctrl.index;
    return ctrl.tables.bookmark
      .slice()
      .sort((a, b) => a.position - b.position || a.id - b.id)
      .map((r) => {
        const live = idx.isLive(r.node_id);
        return {
          ...r,
          live,
          path: live ? idx.path(r.node_id) : '',
        };
      });
  });

  let searches = $derived(
    ctrl.tables.saved_search
      .slice()
      .sort((a, b) => a.position - b.position || a.id - b.id),
  );

  async function shiftBm(bid: number, delta: number) {
    let moved = false;
    await ctrl.mutate(
      'Reorder bookmark',
      (ctx) => {
        moved = ops.shiftBookmark(ctx, bid, delta);
        return { result: moved, syncType: 'bookmark.shift', payload: { bookmark_id: bid, delta } };
      },
      '',
    );
    ctrl.showToast(moved ? `moved bookmark ${delta < 0 ? 'up' : 'down'}` : "can't move further");
  }

  async function renameBm(bid: number, e: SubmitEvent) {
    e.preventDefault();
    const form = e.currentTarget as HTMLFormElement;
    const fd = new FormData(form);
    const name = String(fd.get('name') ?? '').trim();
    await ctrl.mutate(
      'Rename bookmark',
      (ctx) => {
        ops.renameBookmark(ctx, bid, name);
        return { result: undefined, syncType: 'bookmark.rename', payload: { bookmark_id: bid, name } };
      },
      'bookmark renamed',
    );
  }

  async function deleteBm(bid: number) {
    await ctrl.mutate(
      'Delete bookmark',
      (ctx) => {
        ops.deleteBookmark(ctx, bid);
        return { result: undefined, syncType: 'bookmark.delete', payload: { bookmark_id: bid } };
      },
      'bookmark removed',
    );
  }

  async function addSearch(e: SubmitEvent) {
    e.preventDefault();
    const name = newSearchName.trim();
    const query = newSearchQuery.trim();
    const res = await ctrl.mutate(
      `Save search '${name}'`,
      (ctx) => {
        const r = ops.saveSearch(ctx, name, query);
        return {
          result: r,
          syncType: 'saved_search.save',
          payload: { temp_id: r.id, name, query },
        };
      },
      '',
    );
    if (res) {
      newSearchName = '';
      newSearchQuery = '';
      ctrl.showToast(`saved search '${name}' (${res.hits.length} match(es))`);
    }
  }

  async function updateSearch(sid: number, e: SubmitEvent) {
    e.preventDefault();
    const fd = new FormData(e.currentTarget as HTMLFormElement);
    const name = String(fd.get('name') ?? '').trim();
    const query = String(fd.get('query') ?? '').trim();
    await ctrl.mutate(
      'Edit saved search',
      (ctx) => {
        ops.updateSavedSearch(ctx, sid, name, query);
        return {
          result: undefined,
          syncType: 'saved_search.update',
          payload: { search_id: sid, name, query },
        };
      },
      `updated saved search '${name}'`,
    );
  }

  async function deleteSearch(sid: number) {
    await ctrl.mutate(
      'Delete saved search',
      (ctx) => {
        ops.deleteSavedSearch(ctx, sid);
        return { result: undefined, syncType: 'saved_search.delete', payload: { search_id: sid } };
      },
      'saved search deleted',
    );
  }

  function selectFromSearch(name: string, query: string) {
    try {
      const ids = runQuery(ctrl.tables, query, { index: ctrl.index });
      ctrl.addToSelection(ids, `selected ${ids.length} node(s) from '${name}'`);
    } catch (err) {
      ctrl.showToast((err as Error).message, true);
    }
  }
</script>

<div class="flex flex-col gap-6 max-w-4xl">
  <div>
    <h2 class="text-xl font-bold mb-2">Bookmarks</h2>
    <ul class="flex flex-col gap-2">
      {#each bookmarks as b (b.id)}
        <li class="border border-neutral-800 rounded p-2 flex flex-wrap items-center gap-2 text-sm">
          {#if b.letter}<span class="badge badge-primary badge-sm font-mono">'{b.letter}</span>{/if}
          {#if b.live}
            <a
              class="link font-semibold"
              href="node/{b.node_id}"
              onclick={(e) => {
                e.preventDefault();
                onOpenNode(b.node_id, true);
              }}
            >{b.name}</a>
            <span class="text-xs opacity-50">{b.path}</span>
            <button
              type="button"
              class="btn btn-xs btn-ghost btn-square"
              onclick={() => onRevealInTree(b.node_id)}
              title="Show in tree"
              aria-label="Show in tree"
            ><Icons name="tree" /></button>
            <button
              type="button"
              class="btn btn-xs btn-ghost btn-square"
              onclick={() => onHoist(b.node_id)}
              title="Zoom into subtree"
              aria-label="Zoom into subtree"
            ><Icons name="hoist" /></button>
          {:else}
            <span class="font-semibold opacity-50">{b.name}</span>
            <span class="text-xs opacity-40">(not in tree)</span>
          {/if}
          {#if !ctrl.readonly}
            <div class="flex items-center gap-1 ml-auto">
              <button
                type="button"
                class="btn btn-xs btn-ghost btn-square"
                onclick={() => shiftBm(b.id, -1)}
                title="Move up"
                aria-label="Move bookmark up"
              >↑</button>
              <button
                type="button"
                class="btn btn-xs btn-ghost btn-square"
                onclick={() => shiftBm(b.id, 1)}
                title="Move down"
                aria-label="Move bookmark down"
              >↓</button>
              <details class="inline-block">
                <summary class="btn btn-xs btn-ghost cursor-pointer">Rename</summary>
                <form class="flex gap-1 items-center mt-1" onsubmit={(e) => renameBm(b.id, e)}>
                  <input name="name" value={b.name} required class="input input-xs input-bordered bg-black w-40" aria-label="Bookmark name" />
                  <button class="btn btn-xs">Save</button>
                </form>
              </details>
              <button type="button" class="btn btn-xs btn-ghost text-error" onclick={() => deleteBm(b.id)} title="Delete bookmark">Delete</button>
            </div>
          {/if}
        </li>
      {:else}
        <li class="opacity-50 text-sm">No bookmarks yet. Open any node and click its bookmark icon to pin it here.</li>
      {/each}
    </ul>
  </div>

  <div>
    <h2 class="text-xl font-bold mb-2">Saved Searches</h2>
    <ul class="flex flex-col gap-2">
      {#each searches as s (s.id)}
        <li class="border border-neutral-800 rounded p-2 flex flex-col gap-2 text-sm">
          <div class="flex flex-wrap items-center gap-2">
            <a
              class="link font-semibold"
              href="#search-{s.id}"
              onclick={(e) => {
                e.preventDefault();
                onSearchQuery(`?${s.query}`);
              }}
            >{s.name}</a>
            <code class="text-xs opacity-60 bg-neutral-900 px-1.5 py-0.5 rounded">?{s.query}</code>
            <div class="flex items-center gap-1 ml-auto">
              <button type="button" class="btn btn-xs btn-ghost" onclick={() => onSearchQuery(`?${s.query}`)}>Run</button>
              <button
                type="button"
                class="btn btn-xs btn-ghost"
                onclick={() => selectFromSearch(s.name, s.query)}
                title="Select all matching nodes in the tree"
              >Select</button>
              {#if !ctrl.readonly}
                <button type="button" class="btn btn-xs btn-ghost text-error" onclick={() => deleteSearch(s.id)}>Delete</button>
              {/if}
            </div>
          </div>
          {#if !ctrl.readonly}
            <details class="text-xs">
              <summary class="cursor-pointer opacity-60 hover:opacity-100">Edit name / query</summary>
              <form class="flex flex-wrap gap-1 items-center mt-1" onsubmit={(e) => updateSearch(s.id, e)}>
                <input name="name" value={s.name} required class="input input-xs input-bordered bg-black w-40" placeholder="name" aria-label="Search name" />
                <input name="query" value={s.query} required class="input input-xs input-bordered bg-black flex-1 min-w-[12rem] font-mono" placeholder="query" aria-label="Search query" />
                <button class="btn btn-xs">Save</button>
              </form>
            </details>
          {/if}
        </li>
      {:else}
        <li class="opacity-50 text-sm">No saved searches yet. Run a <code>?</code> query in the search bar or add one below.</li>
      {/each}
    </ul>

    {#if !ctrl.readonly}
      <form class="flex flex-wrap gap-1 mt-3 items-center" onsubmit={addSearch}>
        <input bind:value={newSearchName} required class="input input-sm input-bordered bg-black w-44" placeholder="Search name" aria-label="New saved search name" />
        <input bind:value={newSearchQuery} required class="input input-sm input-bordered bg-black flex-1 min-w-[14rem] font-mono" placeholder="Query (without ?), e.g. #urgent type:Task" aria-label="New saved search query" />
        <button class="btn btn-sm btn-primary">Save search</button>
      </form>
    {/if}
  </div>
</div>
