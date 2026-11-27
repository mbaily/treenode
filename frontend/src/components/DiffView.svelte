<script lang="ts">
  import type { SubtreeDiff } from '../lib/domain/versioning';

  interface Props {
    diff: SubtreeDiff;
    summary?: string;
    isEmpty?: boolean;
    typesAdded?: string[];
    typesRemoved?: string[];
    onClose: () => void;
  }

  let {
    diff,
    summary,
    isEmpty,
    typesAdded = [],
    typesRemoved = [],
    onClose,
  }: Props = $props();

  let shownSummary = $derived(summary ?? diff.summary);
  let shownEmpty = $derived(isEmpty ?? diff.is_empty);
</script>

<div class="border border-neutral-800 rounded p-3 bg-neutral-950 flex flex-col gap-2 text-sm" data-diff-view>
  <div class="flex flex-wrap items-center justify-between gap-2">
    <div>
      <span class="font-bold text-info">{diff.left_label}</span>
      <span class="opacity-50 mx-1">→</span>
      <span class="font-bold text-info">{diff.right_label}</span>
      <span class="text-xs opacity-60 ml-2">{shownSummary}</span>
    </div>
    <button type="button" class="btn btn-xs btn-ghost" onclick={onClose}>✕ Close</button>
  </div>

  {#if typesAdded.length > 0 || typesRemoved.length > 0}
    <div class="text-xs flex flex-wrap gap-2">
      {#each typesAdded as t}<span class="badge badge-success badge-sm">+ type {t}</span>{/each}
      {#each typesRemoved as t}<span class="badge badge-error badge-sm">- type {t}</span>{/each}
    </div>
  {/if}

  {#if shownEmpty}
    <p class="text-xs opacity-60 italic">Identical — no differences.</p>
  {:else}
    <div class="flex flex-col gap-2">
      {#each diff.nodes as nd}
        <div class="border border-neutral-800 rounded p-2 bg-black">
          <div class="flex items-center gap-2 font-mono text-xs">
            {#if nd.status === 'added'}
              <span class="badge badge-success badge-xs">added</span>
            {:else if nd.status === 'removed'}
              <span class="badge badge-error badge-xs">removed</span>
            {:else}
              <span class="badge badge-warning badge-xs">changed</span>
            {/if}
            <span class="font-bold">{nd.path}</span>
          </div>

          {#if nd.old_name !== null}
            <div class="text-xs mt-1">
              <span class="opacity-60">Name:</span>
              <span class="text-error line-through">{nd.old_name}</span> → <span class="text-success">{nd.new_name}</span>
            </div>
          {/if}
          {#if nd.old_type !== null}
            <div class="text-xs mt-1">
              <span class="opacity-60">Type:</span>
              <span class="text-error">{nd.old_type}</span> → <span class="text-success">{nd.new_type}</span>
            </div>
          {/if}
          {#if nd.moved_from}
            <div class="text-xs mt-1 opacity-75">Moved from: <span class="font-mono">{nd.moved_from}</span></div>
          {/if}
          {#if nd.tags_added.length > 0 || nd.tags_removed.length > 0}
            <div class="text-xs mt-1 flex flex-wrap gap-1">
              {#each nd.tags_added as t}<span class="badge badge-success badge-xs">+#{t}</span>{/each}
              {#each nd.tags_removed as t}<span class="badge badge-error badge-xs">-#{t}</span>{/each}
            </div>
          {/if}

          {#each nd.field_diffs as fd}
            {#if fd.sheet_cells.length > 0}
              <div class="mt-2">
                <div class="text-xs font-bold opacity-80">Spreadsheet: {fd.name}</div>
                <table class="table table-xs font-mono text-xs mt-1">
                  <thead><tr><th>Cell</th><th>Before</th><th>After</th></tr></thead>
                  <tbody>
                    {#each fd.sheet_cells as sc}
                      <tr>
                        <td class="font-bold text-info">{sc.coord}</td>
                        <td class="text-error">
                          {#if sc.old_raw !== null}
                            {sc.old_raw}{#if sc.old_display !== sc.old_raw} <span class="opacity-60">[{sc.old_display}]</span>{/if}
                          {:else}
                            <span class="opacity-40">(empty)</span>
                          {/if}
                        </td>
                        <td class="text-success">
                          {#if sc.new_raw !== null}
                            {sc.new_raw}{#if sc.new_display !== sc.new_raw} <span class="opacity-60">[{sc.new_display}]</span>{/if}
                          {:else}
                            <span class="opacity-40">(empty)</span>
                          {/if}
                        </td>
                      </tr>
                    {/each}
                  </tbody>
                </table>
              </div>
            {:else}
              <div class="text-xs mt-1">
                <span class="opacity-60">{fd.name}:</span>
                <span class="text-error">{fd.old_value !== null ? fd.old_value : '(empty)'}</span>
                →
                <span class="text-success">{fd.new_value !== null ? fd.new_value : '(empty)'}</span>
              </div>
            {/if}
          {/each}

          {#if nd.notes_diff.length > 0}
            <pre class="mt-2 p-2 rounded bg-neutral-950 text-xs font-mono overflow-x-auto">{#each nd.notes_diff as ln}<span class={ln.startsWith('+') ? 'text-success' : ln.startsWith('-') ? 'text-error' : ln.startsWith('@@') ? 'text-info' : 'opacity-70'}>{ln}</span>{'\n'}{/each}</pre>
          {/if}
        </div>
      {/each}
    </div>
  {/if}
</div>
