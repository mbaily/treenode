<script lang="ts">
  import type { DbController } from '../lib/controller.svelte';
  import { formatLocalDateTime } from '../lib/domain/fields';

  interface Props {
    ctrl: DbController;
  }

  let { ctrl }: Props = $props();

  let items = $derived([...ctrl.undoHistory].reverse());
</script>

<div class="flex flex-col gap-2 max-w-3xl">
  <h2 class="text-xl font-bold">Your history</h2>
  <p class="text-sm opacity-60">
    Undo and redo only affect your own actions in this browser. If someone else changed the same thing since, undo is refused.
  </p>
  <ul class="text-sm">
    {#each items as g (g.id)}
      <li class={g.undone ? 'opacity-40 line-through' : ''}>
        {formatLocalDateTime(g.created_at)} — {g.label}
      </li>
    {:else}
      <li class="opacity-50">Nothing yet.</li>
    {/each}
  </ul>
</div>
