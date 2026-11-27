<script lang="ts">
  import type { DbController } from '../lib/controller.svelte';
  import { allTags } from '../lib/domain/tags';

  interface Props {
    ctrl: DbController;
    onSearchQuery: (q: string) => void;
  }

  let { ctrl, onSearchQuery }: Props = $props();

  let items = $derived(
    allTags(ctrl.tables, ctrl.index).map(([tag, count]) => ({
      tag,
      count,
      depth: tag.split('/').length - 1,
    })),
  );
</script>

<div class="flex flex-col gap-2 max-w-3xl">
  <h2 class="text-xl font-bold">Tags</h2>
  <ul class="text-sm">
    {#each items as it (it.tag)}
      <li style="padding-left: {it.depth * 1.25}rem">
        <a
          class="link"
          href="#tag-{it.tag}"
          onclick={(e) => {
            e.preventDefault();
            onSearchQuery(`?#${it.tag}`);
          }}
        >#{it.tag}</a>
        <span class="opacity-50">{it.count}</span>
      </li>
    {:else}
      <li class="opacity-50">No tags yet.</li>
    {/each}
  </ul>
</div>
