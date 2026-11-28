<script lang="ts">
  import type { DbController } from '../lib/controller.svelte';
  import { formatLocalDateTime } from '../lib/domain/fields';

  interface Props {
    ctrl: DbController;
  }

  let { ctrl }: Props = $props();

  let items = $derived([...ctrl.undoHistory].reverse());

  async function handleClear() {
    if (!confirm('Clear all undo history for this session?')) return;
    await ctrl.clearUndo();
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
