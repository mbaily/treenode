<script lang="ts">
  import MountsPage from './components/MountsPage.svelte';

  interface Props {
    rootPrefix: string;
    mode: 'single' | 'multi';
  }

  let { rootPrefix, mode }: Props = $props();
</script>

{#if mode === 'multi'}
  <MountsPage {rootPrefix} />
{:else}
  <div class="p-4 text-sm opacity-70">treenode Svelte 5 PWA shell ready.</div>
{/if}
