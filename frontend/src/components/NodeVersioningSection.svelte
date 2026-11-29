<script lang="ts">
  import type { DbController } from '../lib/controller.svelte';
  import { formatLocalDateTime } from '../lib/domain/fields';
  import * as V from '../lib/domain/versioning';
  import DiffView from './DiffView.svelte';

  interface Props {
    ctrl: DbController;
    nodeId: number;
  }

  let { ctrl, nodeId }: Props = $props();

  let newBranchName = $state('');
  let newSnapLabel = $state('');
  let activeDiff = $state<V.SubtreeDiff | null>(null);
  let renamingBranchId = $state<number | null>(null);
  let renameDraft = $state('');
  let restoreBranchSnapId = $state<number | null>(null);
  let restoreBranchNameDraft = $state('');
  let diffLeftId = $state('');
  let diffRightId = $state('');

  let branches = $derived(V.listBranches(ctrl.tables, nodeId));
  let activeBranch = $derived(V.activeBranchName(ctrl.tables, nodeId) ?? V.MAIN_BRANCH);
  let snapshots = $derived(V.listNodeSnapshots(ctrl.tables, nodeId));

  // Clear inline diff when switching to another node
  let lastNid = -1;
  $effect(() => {
    const id = nodeId;
    if (lastNid !== id) {
      lastNid = id;
      activeDiff = null;
      renamingBranchId = null;
      restoreBranchSnapId = null;
      diffLeftId = '';
      diffRightId = '';
    }
  });

  function handleDiffBranchPair(e: SubmitEvent) {
    e.preventDefault();
    if (!diffLeftId || !diffRightId || diffLeftId === diffRightId) {
      ctrl.showToast('branch.compare_needs_two', 'pick two different branches to compare', true);
      return;
    }
    try {
      activeDiff = V.diffBranches(ctrl.tables, nodeId, Number(diffLeftId), Number(diffRightId));
    } catch (err) {
      ctrl.showToast('branch.compare_failed', (err as Error).message, true);
    }
  }

  async function handleCreateBranch(e: SubmitEvent) {
    e.preventDefault();
    const name = newBranchName.trim();
    if (!name) return;
    const bid = await ctrl.run(() => ctrl.client.createBranch(nodeId, name), ['branch.created', `created and switched to branch '${name}'`]);
    if (bid !== null) {
      newBranchName = '';
      activeDiff = null;
    }
  }

  async function handleSwitchBranch(b: V.BranchInfo) {
    await ctrl.run(() => ctrl.client.switchBranch(nodeId, b.id, { label: `Switch branch to '${b.name}'` }), ['branch.switched', `switched to branch '${b.name}'`]);
    activeDiff = null;
  }

  function handleDiffBranch(b: V.BranchInfo) {
    try {
      const others = branches.filter((x) => x.id !== b.id);
      if (others.length === 0) {
        ctrl.showToast('branch.diff_needs_two', 'need at least two branches to diff', true);
        return;
      }
      let leftId: number;
      let rightId: number;
      if (b.name.toLowerCase() !== V.MAIN_BRANCH) {
        const main = others.find((x) => x.name.toLowerCase() === V.MAIN_BRANCH) ?? others[0];
        leftId = main.id;
        rightId = b.id;
      } else {
        const other = others.find((x) => x.is_active) ?? others[0];
        leftId = b.id;
        rightId = other.id;
      }
      activeDiff = V.diffBranches(ctrl.tables, nodeId, leftId, rightId);
    } catch (err) {
      ctrl.showToast('branch.diff_failed', (err as Error).message, true);
    }
  }

  async function handleRenameBranch(b: V.BranchInfo, e: SubmitEvent) {
    e.preventDefault();
    const name = renameDraft.trim();
    if (!name) return;
    const ok = await ctrl.run(() => ctrl.client.renameBranch(b.id, name), ['branch.renamed', `renamed branch to '${name}'`]);
    if (ok !== null) renamingBranchId = null;
  }

  async function handlePromoteBranch(b: V.BranchInfo) {
    if (!confirm(`Promote '${b.name}' to main? Old main will be snapshotted first.`)) return;
    await ctrl.run(() => ctrl.client.promoteBranch(b.id, { label: `Promote branch '${b.name}' to main` }), ['branch.promoted', 'promoted branch to main (old main saved as snapshot)']);
    activeDiff = null;
  }

  async function handleForkBranch(b: V.BranchInfo) {
    const newId = await ctrl.run(() => ctrl.client.forkBranch(b.id, { label: `Fork branch '${b.name}' to sibling` }), '');
    if (newId !== null) {
      const realId = ctrl.resolveId('node', newId);
      const name = ctrl.index.get(realId)?.name ?? 'copy';
      ctrl.showToast('branch.forked', `forked to sibling '${name}'`);
    }
  }

  async function handleDeleteBranch(b: V.BranchInfo) {
    if (!confirm(`Delete branch '${b.name}'?`)) return;
    await ctrl.run(() => ctrl.client.deleteBranch(b.id, { label: `Delete branch '${b.name}'` }), ['branch.deleted', 'branch deleted']);
    activeDiff = null;
  }

  async function handleCreateSnapshot(e: SubmitEvent) {
    e.preventDefault();
    const label = newSnapLabel.trim();
    const sid = await ctrl.run(() => ctrl.client.createNodeSnapshot(nodeId, label), ['snapshot.node_saved', 'snapshot saved']);
    if (sid !== null) newSnapLabel = '';
  }

  function handleDiffSnapshot(s: V.SnapshotInfo) {
    try {
      activeDiff = V.diffNodeSnapshot(ctrl.tables, s.id);
    } catch (err) {
      ctrl.showToast('snapshot.node_save_failed', (err as Error).message, true);
    }
  }

  async function handleRestoreSnapshot(
    s: V.SnapshotInfo,
    mode: 'inplace' | 'branch' | 'copy',
    customBranchName?: string,
  ) {
    if (mode === 'inplace' && !confirm(`Restore '${s.label}' in place?`)) return;
    const bname = customBranchName?.trim() || undefined;
    const msg =
      mode === 'inplace'
        ? 'snapshot restored (undoable)'
        : mode === 'branch'
          ? bname
            ? `restored snapshot into branch '${bname}'`
            : 'restored snapshot into new branch'
          : 'restored snapshot as sibling copy';
    await ctrl.run(() => ctrl.client.restoreNodeSnapshot(s.id, mode, bname, { label: `Restore snapshot '${s.label}'` }), ['snapshot.node_restored', msg]);
    restoreBranchSnapId = null;
    restoreBranchNameDraft = '';
    activeDiff = null;
  }

  async function handleDeleteSnapshot(s: V.SnapshotInfo) {
    if (!confirm(`Delete snapshot '${s.label}'?`)) return;
    await ctrl.run(() => ctrl.client.deleteNodeSnapshot(s.id, { label: `Delete snapshot '${s.label}'` }), ['snapshot.node_deleted', 'snapshot deleted']);
    activeDiff = null;
  }
</script>

<div class="border border-neutral-800 rounded p-3 bg-neutral-950 flex flex-col gap-3" data-versioning>
  <div class="flex flex-wrap items-center justify-between gap-2">
    <h3 class="font-bold">
      Branches &amp; Snapshots <span class="badge badge-info badge-outline badge-sm ml-1">⎇ {activeBranch}</span>
    </h3>
    <span class="text-xs opacity-60">Covers this node &amp; its entire subtree (undoable)</span>
  </div>

  <div class="grid grid-cols-1 md:grid-cols-2 gap-3">
    <div class="flex flex-col gap-2">
      <div class="text-xs font-bold uppercase opacity-60">Branches</div>
      {#if branches.length > 0}
        <ul class="flex flex-col gap-1 text-sm">
          {#each branches as b (b.id)}
            <li class="flex flex-wrap items-center justify-between gap-1 bg-black border border-neutral-800 rounded px-2 py-1">
              <div class="flex items-center gap-1.5">
                {#if b.is_active}<span class="badge badge-success badge-xs">active</span>{/if}
                {#if renamingBranchId === b.id}
                  <form class="flex gap-1 items-center" onsubmit={(e) => handleRenameBranch(b, e)}>
                    <input
                      bind:value={renameDraft}
                      class="input input-xs input-bordered bg-black w-28"
                      required
                      aria-label="rename branch"
                    />
                    <button class="btn btn-xs btn-primary">Save</button>
                    <button type="button" class="btn btn-xs btn-ghost" onclick={() => { renamingBranchId = null; }}>✕</button>
                  </form>
                {:else}
                  <span class="font-mono font-bold {b.is_active && b.name !== 'main' ? 'text-info' : ''}">{b.name}</span>
                  <span class="text-xs opacity-50">({b.node_count})</span>
                {/if}
              </div>
              <div class="flex flex-wrap gap-1">
                {#if !b.is_active && !ctrl.readonly}
                  <button type="button" class="btn btn-xs btn-primary" onclick={() => handleSwitchBranch(b)}>Switch</button>
                {/if}
                {#if branches.length > 1}
                  <button type="button" class="btn btn-xs btn-ghost" onclick={() => handleDiffBranch(b)}>Diff</button>
                {/if}
                {#if !ctrl.readonly}
                  {#if b.name !== 'main'}
                    <button
                      type="button"
                      class="btn btn-xs btn-ghost"
                      onclick={() => {
                        renamingBranchId = b.id;
                        renameDraft = b.name;
                      }}>Rename</button
                    >
                    <button type="button" class="btn btn-xs btn-outline" onclick={() => handlePromoteBranch(b)}>Promote</button>
                  {/if}
                  <button
                    type="button"
                    class="btn btn-xs btn-ghost"
                    onclick={() => handleForkBranch(b)}
                    title="Copy this branch as a standalone sibling node">Fork copy</button
                  >
                  {#if !b.is_active && b.name !== 'main'}
                    <button type="button" class="btn btn-xs btn-ghost text-error" onclick={() => handleDeleteBranch(b)}>Delete</button>
                  {/if}
                {/if}
              </div>
            </li>
          {/each}
        </ul>
      {:else}
        <p class="text-xs opacity-60">Currently on <span class="font-mono">main</span> (no other branches yet).</p>
      {/if}
      {#if !ctrl.readonly}
        <form class="flex gap-1" onsubmit={handleCreateBranch}>
          <input
            bind:value={newBranchName}
            name="name"
            required
            class="input input-xs input-bordered bg-black flex-1"
            placeholder="new branch name (e.g. plan-b)"
            aria-label="new branch name"
          />
          <button class="btn btn-xs">New branch</button>
        </form>
      {/if}
      {#if branches.length >= 3}
        <form class="flex flex-wrap gap-1 items-center text-xs" onsubmit={handleDiffBranchPair} data-branch-pair-diff>
          <span class="opacity-60">Compare:</span>
          <select bind:value={diffLeftId} class="select select-xs select-bordered bg-black" aria-label="Left branch to compare">
            <option value="">left…</option>
            {#each branches as b (b.id)}<option value={String(b.id)}>{b.name}</option>{/each}
          </select>
          <span class="opacity-60">vs</span>
          <select bind:value={diffRightId} class="select select-xs select-bordered bg-black" aria-label="Right branch to compare">
            <option value="">right…</option>
            {#each branches as b (b.id)}<option value={String(b.id)}>{b.name}</option>{/each}
          </select>
          <button type="submit" class="btn btn-xs btn-ghost">Diff pair</button>
        </form>
      {/if}
    </div>

    <div class="flex flex-col gap-2">
      <div class="text-xs font-bold uppercase opacity-60">Node Snapshots</div>
      {#if !ctrl.readonly}
        <form class="flex gap-1" onsubmit={handleCreateSnapshot}>
          <input
            bind:value={newSnapLabel}
            name="label"
            class="input input-xs input-bordered bg-black flex-1"
            placeholder="snapshot label (optional)"
            aria-label="node snapshot label"
          />
          <button class="btn btn-xs">Take snapshot</button>
        </form>
      {/if}
      {#if snapshots.length > 0}
        <ul class="flex flex-col gap-1 text-sm">
          {#each snapshots as s (s.id)}
            <li class="flex flex-wrap items-center justify-between gap-1 bg-black border border-neutral-800 rounded px-2 py-1">
              <div>
                <span class="font-bold text-xs">{s.label}</span>
                <span class="badge badge-ghost badge-xs ml-1">⎇ {s.branch_name}</span>
                <span class="text-xs opacity-50 ml-1">{s.node_count}n · {formatLocalDateTime(s.created_at)}</span>
              </div>
              <div class="flex flex-wrap gap-1">
                <button type="button" class="btn btn-xs btn-ghost" onclick={() => handleDiffSnapshot(s)}>Diff</button>
                {#if !ctrl.readonly}
                  <button type="button" class="btn btn-xs btn-warning btn-outline" onclick={() => handleRestoreSnapshot(s, 'inplace')}>Restore</button>
                  <button
                    type="button"
                    class="btn btn-xs btn-ghost"
                    onclick={() => {
                      if (restoreBranchSnapId === s.id) {
                        restoreBranchSnapId = null;
                      } else {
                        restoreBranchSnapId = s.id;
                        restoreBranchNameDraft = '';
                      }
                    }}
                    title="Restore snapshot into a new branch">To branch</button
                  >
                  <button
                    type="button"
                    class="btn btn-xs btn-ghost"
                    onclick={() => handleRestoreSnapshot(s, 'copy')}
                    title="Restore snapshot as a sibling copy">As copy</button
                  >
                  <button type="button" class="btn btn-xs btn-ghost text-error" onclick={() => handleDeleteSnapshot(s)}>Delete</button>
                {/if}
              </div>
              {#if restoreBranchSnapId === s.id && !ctrl.readonly}
                <form
                  class="flex gap-1 items-center w-full mt-1"
                  onsubmit={(e) => {
                    e.preventDefault();
                    void handleRestoreSnapshot(s, 'branch', restoreBranchNameDraft);
                  }}
                >
                  <input
                    bind:value={restoreBranchNameDraft}
                    class="input input-xs input-bordered bg-black flex-1"
                    placeholder="Branch name (optional — auto if blank)"
                    aria-label="Branch name for restored snapshot"
                  />
                  <button type="submit" class="btn btn-xs btn-primary">Create branch</button>
                  <button type="button" class="btn btn-xs btn-ghost" onclick={() => { restoreBranchSnapId = null; }}>Cancel</button>
                </form>
              {/if}
            </li>
          {/each}
        </ul>
      {:else}
        <p class="text-xs opacity-60">No snapshots for this node yet.</p>
      {/if}
    </div>
  </div>

  <div id="node-diff-box">
    {#if activeDiff}
      <DiffView diff={activeDiff} onClose={() => { activeDiff = null; }} />
    {/if}
  </div>
</div>
