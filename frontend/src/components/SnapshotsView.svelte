<script lang="ts">
  import type { DbController } from '../lib/controller.svelte';
  import { formatLocalDateTime } from '../lib/domain/fields';
  import * as V from '../lib/domain/versioning';
  import DiffView from './DiffView.svelte';

  interface Props {
    ctrl: DbController;
    onHome: () => void;
  }

  let { ctrl, onHome }: Props = $props();

  let snapLabel = $state('');
  let activeDiff = $state<V.DbDiff | null>(null);

  let snapshots = $derived(V.listDbSnapshots(ctrl.tables));

  async function handleTakeSnapshot(e: SubmitEvent) {
    e.preventDefault();
    const label = snapLabel.trim();
    const sid = await ctrl.mutate(
      `DB snapshot '${label || 'auto'}'`,
      (ctx) => {
        const id = V.createDbSnapshot(ctx, label);
        return {
          result: id,
          syncType: 'db_snapshot.create',
          payload: { temp_id: id, label },
        };
      },
      'database snapshot saved',
      false, // DB snapshot creation does not disturb undo/redo stack
    );
    if (sid !== null) snapLabel = '';
  }

  function handleDiff(s: V.DbSnapshotInfo) {
    try {
      activeDiff = V.diffDbSnapshot(ctrl.tables, s.id);
    } catch (err) {
      ctrl.showToast((err as Error).message, true);
    }
  }

  async function handleRestore(s: V.DbSnapshotInfo) {
    if (
      !confirm(
        `Restore entire database to '${s.label}'? (A safety snapshot of current state will be saved first.)`,
      )
    ) {
      return;
    }
    await ctrl.mutate(
      `Restore DB snapshot '${s.label}'`,
      (ctx) => {
        const safetyId = V.restoreDbSnapshot(ctx, s.id, true);
        return {
          result: safetyId,
          syncType: 'db_snapshot.restore',
          payload: { snapshot_id: s.id, auto_snapshot: true },
        };
      },
      'database restored (safety snapshot saved; undoable)',
    );
    activeDiff = null;
  }

  async function handleDelete(s: V.DbSnapshotInfo) {
    if (!confirm(`Delete database snapshot '${s.label}'?`)) return;
    await ctrl.mutate(
      `Delete DB snapshot '${s.label}'`,
      (ctx) => {
        V.deleteDbSnapshot(ctx, s.id);
        return { result: true, syncType: 'db_snapshot.delete', payload: { snapshot_id: s.id } };
      },
      'database snapshot deleted',
      false, // deleting DB snapshot does not disturb undo/redo stack
    );
    activeDiff = null;
  }
</script>

<div class="flex flex-col gap-3 max-w-4xl">
  <div class="flex flex-wrap items-center justify-between gap-2">
    <div>
      <h2 class="text-xl font-bold">Database Snapshots</h2>
      <p class="text-xs opacity-60">
        Full compressed checkpoints stored inside this .db file. Restoring saves a safety snapshot first and is undoable.
      </p>
    </div>
    <button type="button" class="btn btn-sm btn-ghost" onclick={onHome}>← Tree</button>
  </div>

  {#if !ctrl.readonly}
    <form class="flex gap-2 items-center" onsubmit={handleTakeSnapshot}>
      <input
        bind:value={snapLabel}
        name="label"
        class="input input-sm input-bordered bg-black flex-1"
        placeholder="Snapshot label (optional — defaults to timestamp)"
        aria-label="snapshot label"
      />
      <button class="btn btn-sm btn-primary">Take DB snapshot</button>
    </form>
  {/if}

  <div id="db-diff-box">
    {#if activeDiff}
      <DiffView
        diff={activeDiff.subtree_diff}
        summary={activeDiff.summary}
        isEmpty={activeDiff.is_empty}
        typesAdded={activeDiff.types_added}
        typesRemoved={activeDiff.types_removed}
        onClose={() => { activeDiff = null; }}
      />
    {/if}
  </div>

  <table class="table table-sm text-sm">
    <thead>
      <tr><th>Label</th><th>Nodes</th><th>Size</th><th>Created</th><th></th></tr>
    </thead>
    <tbody>
      {#each snapshots as s (s.id)}
        <tr>
          <td class="font-bold">{s.label}</td>
          <td class="opacity-70">{s.node_count}</td>
          <td class="opacity-70 font-mono text-xs">~{Math.max(1, Math.floor((s.size_bytes + 1023) / 1024))} KB</td>
          <td class="opacity-60 text-xs">{formatLocalDateTime(s.created_at)}</td>
          <td class="flex flex-wrap gap-1 justify-end">
            <button type="button" class="btn btn-xs btn-ghost" onclick={() => handleDiff(s)}>Diff</button>
            {#if !ctrl.readonly}
              <button type="button" class="btn btn-xs btn-warning btn-outline" onclick={() => handleRestore(s)}>Restore</button>
              <button type="button" class="btn btn-xs btn-ghost text-error" onclick={() => handleDelete(s)}>Delete</button>
            {/if}
          </td>
        </tr>
      {:else}
        <tr><td colspan="5" class="opacity-50">No database snapshots yet.</td></tr>
      {/each}
    </tbody>
  </table>
</div>
