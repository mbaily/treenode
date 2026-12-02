<script lang="ts">
  import { untrack } from 'svelte';
  import type { DbController } from '../lib/controller.svelte';
  import { formatLocalDateTime } from '../lib/domain/fields';
  import type { EventLogItem } from '../lib/types';

  interface Props {
    ctrl: DbController;
    nodeId: number;
  }

  let { ctrl, nodeId }: Props = $props();

  let open = $state(false);
  let events = $state<EventLogItem[]>([]);
  let hasMore = $state(false);
  let loading = $state(false);
  let offline = $state(false);
  let reqSeq = 0;

  function shortSource(src: string): string {
    if (src === 'web' || src.startsWith('web:')) return 'web';
    return src;
  }

  async function load(append = false) {
    const seq = ++reqSeq;
    loading = true;
    const beforeId = append && events.length > 0 ? events[events.length - 1].id : undefined;
    const res = await ctrl.fetchEvents({ nodeId, beforeId, limit: 50 });
    if (seq !== reqSeq) return;
    loading = false;
    offline = Boolean(res.offline);
    events = append ? [...events, ...res.events] : res.events;
    hasMore = res.hasMore;
  }

  $effect(() => {
    void nodeId;
    void ctrl.rev;
    if (!open) return;
    untrack(() => {
      void load(false);
    });
  });

  function handleToggle(e: Event) {
    open = (e.currentTarget as HTMLDetailsElement).open;
  }
</script>

<details
  class="border border-neutral-800 rounded p-3 bg-neutral-950"
  {open}
  ontoggle={handleToggle}
  data-node-event-log
>
  <summary class="cursor-pointer font-semibold text-sm select-none">
    Event log
  </summary>

  <div class="mt-3 flex flex-col gap-2">
    <div class="flex items-center gap-2">
      <span class="text-xs opacity-50">Events touching this node across all sessions</span>
      <button
        type="button"
        class="btn btn-xs btn-ghost ml-auto"
        onclick={() => void load(false)}
        disabled={loading}
      >Refresh</button>
    </div>

    {#if offline}
      <p class="text-xs opacity-60">Offline — connect to the server to view this node's event log.</p>
    {:else if events.length === 0 && !loading}
      <p class="text-xs opacity-50">No events recorded for this node yet.</p>
    {:else}
      <ul class="text-xs flex flex-col gap-1">
        {#each events as ev (ev.id)}
          {@const src = shortSource(ev.source)}
          <li class="flex flex-wrap items-baseline gap-2 py-1 px-2 rounded border border-neutral-900 bg-black" data-node-event-row>
            <span class="opacity-50 font-mono shrink-0">{formatLocalDateTime(ev.created_at)}</span>
            <span
              class="badge badge-xs font-mono shrink-0 {src === 'web' ? 'badge-info badge-outline' : src === 'tui' ? 'badge-success badge-outline' : 'badge-ghost'}"
            >{src}</span>
            <span class="font-medium">{ev.label}</span>
          </li>
        {/each}
      </ul>
      {#if hasMore}
        <div>
          <button
            type="button"
            class="btn btn-xs btn-ghost"
            onclick={() => void load(true)}
            disabled={loading}
          >{loading ? 'Loading…' : 'Load older events'}</button>
        </div>
      {/if}
    {/if}
  </div>
</details>
