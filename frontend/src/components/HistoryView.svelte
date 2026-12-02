<script lang="ts">
  import { untrack } from 'svelte';
  import type { DbController } from '../lib/controller.svelte';
  import { formatLocalDateTime } from '../lib/domain/fields';
  import type { EventLogItem } from '../lib/types';

  interface Props {
    ctrl: DbController;
    onOpenNode?: (id: number) => void;
  }

  let { ctrl, onOpenNode }: Props = $props();

  let items = $derived([...ctrl.undoHistory].reverse());

  let events = $state<EventLogItem[]>([]);
  let hasMore = $state(false);
  let loading = $state(false);
  let offline = $state(false);
  let sourceFilter = $state<'all' | 'tui' | 'web'>('all');
  let searchText = $state('');
  let nodeFilter = $state<{ id: number; name: string } | null>(null);

  let reqSeq = 0;

  function shortSource(src: string): string {
    if (src === 'web' || src.startsWith('web:')) return 'web';
    return src;
  }

  async function loadEvents(append = false) {
    const seq = ++reqSeq;
    loading = true;
    const beforeId = append && events.length > 0 ? events[events.length - 1].id : undefined;
    const res = await ctrl.fetchEvents({
      source: sourceFilter,
      q: searchText,
      nodeId: nodeFilter?.id,
      beforeId,
      limit: 100,
    });
    if (seq !== reqSeq) return;
    loading = false;
    offline = Boolean(res.offline);
    events = append ? [...events, ...res.events] : res.events;
    hasMore = res.hasMore;
  }

  $effect(() => {
    void ctrl.rev;
    void sourceFilter;
    void nodeFilter?.id;
    untrack(() => {
      void loadEvents(false);
    });
  });

  async function handleClear() {
    if (!confirm('Clear all undo history for this session?')) return;
    await ctrl.clearUndo();
  }

  function handleSearchSubmit(e: SubmitEvent) {
    e.preventDefault();
    void loadEvents(false);
  }
</script>

<div class="flex flex-col gap-6 max-w-3xl">
  {#if ctrl.engine.mode !== 'local'}
    <section class="flex flex-col gap-2 border border-neutral-800 rounded p-3 bg-neutral-950" data-sync-conflicts>
      <div class="flex flex-wrap items-center gap-2">
        <h3 class="font-bold text-sm">Sync Conflict Log</h3>
        <label class="label cursor-pointer gap-1.5 py-0 text-xs ml-auto">
          <input
            type="checkbox"
            class="checkbox checkbox-xs"
            checked={ctrl.conflictNotify}
            onchange={(e) => ctrl.setConflictNotify((e.currentTarget as HTMLInputElement).checked)}
          />
          <span>Notify on LWW conflict</span>
        </label>
        {#if ctrl.conflicts.length > 0}
          <button
            type="button"
            class="btn btn-xs btn-ghost"
            onclick={() => ctrl.clearConflicts()}
          >Clear log</button>
        {/if}
      </div>
      {#if ctrl.conflicts.length === 0}
        <p class="text-xs opacity-50">No offline edits have been superseded by newer changes.</p>
      {:else}
        <ul class="text-xs flex flex-col gap-1">
          {#each ctrl.conflicts as c (c.id)}
            <li class="flex flex-wrap items-center gap-2 py-1 px-2 rounded border border-warning/30 bg-black" data-conflict-row>
              <span class="opacity-50 font-mono shrink-0">{formatLocalDateTime(c.at)}</span>
              <code class="text-warning font-mono">{c.opType}</code>
              <span class="opacity-80">{c.reason}</span>
            </li>
          {/each}
        </ul>
      {/if}
    </section>
  {/if}

  <section class="flex flex-col gap-3" data-event-log>
    <div class="flex flex-wrap items-center gap-2">
      <h2 class="text-xl font-bold">Event log</h2>
      <span class="text-xs opacity-50">All sessions, append-only</span>
      <div class="ml-auto flex flex-wrap items-center gap-1">
        {#if ctrl.engine.mode !== 'local'}
          {#each [['all', 'All'], ['tui', 'TUI'], ['web', 'Web']] as [val, lbl] (val)}
            <button
              type="button"
              class="btn btn-xs {sourceFilter === val ? 'btn-primary' : 'btn-ghost'}"
              onclick={() => { sourceFilter = val as 'all' | 'tui' | 'web'; }}
              data-event-source={val}
            >{lbl}</button>
          {/each}
        {/if}
        <button
          type="button"
          class="btn btn-xs btn-ghost"
          onclick={() => void loadEvents(false)}
          disabled={loading}
        >Refresh</button>
      </div>
    </div>

    <form class="flex flex-wrap items-center gap-2" onsubmit={handleSearchSubmit}>
      <input
        type="search"
        class="input input-xs input-bordered bg-black flex-1 min-w-44"
        placeholder="Filter events by action or node name…"
        bind:value={searchText}
        data-event-search
      />
      <button type="submit" class="btn btn-xs btn-ghost">Filter</button>
      {#if searchText}
        <button
          type="button"
          class="btn btn-xs btn-ghost"
          onclick={() => { searchText = ''; void loadEvents(false); }}
        >Clear</button>
      {/if}
      {#if nodeFilter}
        <span class="badge badge-sm badge-outline gap-1" data-event-node-filter>
          node: {nodeFilter.name}
          <button
            type="button"
            class="opacity-70 hover:opacity-100"
            onclick={() => { nodeFilter = null; }}
            aria-label="Clear node filter"
          >✕</button>
        </span>
      {/if}
    </form>

    {#if offline}
      <p class="text-xs opacity-60">Offline — connect to the server to browse the full event log.</p>
    {:else if events.length === 0 && !loading}
      <p class="text-sm opacity-50">No matching events.</p>
    {:else}
      <ul class="text-sm flex flex-col gap-1">
        {#each events as ev (ev.id)}
          {@const src = shortSource(ev.source)}
          <li class="flex flex-wrap items-baseline gap-2 py-1 px-2 rounded border border-neutral-900 hover:bg-neutral-950" data-event-row>
            <span class="text-xs opacity-50 font-mono shrink-0">{formatLocalDateTime(ev.created_at)}</span>
            <span
              class="badge badge-xs font-mono shrink-0 {src === 'web' ? 'badge-info badge-outline' : src === 'tui' ? 'badge-success badge-outline' : 'badge-ghost'}"
            >{src}</span>
            <span class="font-medium">{ev.label}</span>
            {#if ev.nodes.length > 0}
              <span class="flex flex-wrap items-center gap-1 text-xs">
                {#each ev.nodes.slice(0, 6) as n (n.id)}
                  {#if ctrl.index.isLive(n.id) && onOpenNode}
                    <a
                      href={`node/${n.id}`}
                      class="link link-hover opacity-80"
                      onclick={(e) => {
                        if (e.metaKey || e.ctrlKey || e.shiftKey || e.altKey || e.button !== 0) return;
                        e.preventDefault();
                        onOpenNode(n.id);
                      }}
                    >{n.name}</a>
                  {:else}
                    <span class="opacity-50">{n.name}</span>
                  {/if}
                  <button
                    type="button"
                    class="opacity-35 hover:opacity-90 text-[10px]"
                    title={`Filter log to ${n.name}`}
                    onclick={() => { nodeFilter = { id: n.id, name: n.name }; }}
                  >⌕</button>
                {/each}
                {#if ev.node_count > Math.min(ev.nodes.length, 6)}
                  <span class="opacity-45">+{ev.node_count - Math.min(ev.nodes.length, 6)} more</span>
                {/if}
              </span>
            {/if}
          </li>
        {/each}
      </ul>
      {#if hasMore}
        <div>
          <button
            type="button"
            class="btn btn-xs btn-ghost"
            onclick={() => void loadEvents(true)}
            disabled={loading}
            data-event-load-more
          >{loading ? 'Loading…' : 'Load older events'}</button>
        </div>
      {/if}
    {/if}
  </section>

  <div class="flex flex-col gap-3">
    <div class="flex flex-wrap items-center gap-2">
      <h2 class="text-xl font-bold">Your history</h2>
      {#if items.length > 0 && !ctrl.readonly}
        <button
          type="button"
          class="btn btn-xs btn-error btn-outline ml-auto"
          onclick={handleClear}
        >Clear history</button>
      {/if}
    </div>
    <p class="text-sm opacity-60">
      Undo and redo only affect your own actions in this browser. If someone else changed the same thing since, undo is refused.
    </p>
    <ul class="text-sm flex flex-col gap-1">
      {#each items as g (g.id)}
        <li class="flex flex-wrap items-center gap-2 py-1 px-2 rounded border border-neutral-900 hover:bg-neutral-950">
          <span class="text-xs opacity-50 font-mono shrink-0">{formatLocalDateTime(g.created_at)}</span>
          <span class="flex-1 {g.undone ? 'opacity-40 line-through' : ''}">{g.label}</span>
          {#if !ctrl.readonly}
            <button
              type="button"
              class="btn btn-xs btn-ghost"
              onclick={() => ctrl.undoTo(g.id)}
              title="Undo or redo to just after this action"
            >Jump here</button>
          {/if}
        </li>
      {:else}
        <li class="opacity-50">Nothing yet.</li>
      {/each}
    </ul>
  </div>
</div>
