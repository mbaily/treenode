<script lang="ts">
  interface Props {
    message?: string;
    backLabel?: string;
    onBack?: () => void;
    onHome: () => void;
  }

  let { message, backLabel, onBack, onHome }: Props = $props();
</script>

<div class="flex flex-col gap-3 max-w-xl">
  <div class="alert alert-warning">
    {message || 'This node is no longer in the tree (deleted, perhaps by another session).'}
  </div>
  <div class="flex gap-2">
    {#if onBack}
      <button type="button" class="btn btn-sm btn-primary" onclick={onBack}>
        {backLabel || 'Back'}
      </button>
    {/if}
    <button type="button" class="btn btn-sm" onclick={onHome}>Back to the tree</button>
  </div>
</div>
