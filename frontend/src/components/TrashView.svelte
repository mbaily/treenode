<script lang="ts">
  import type { DbController } from '../lib/controller.svelte';
  import { formatLocalDateTime } from '../lib/domain/fields';
  import * as ops from '../lib/domain/ops';

  interface Props {
    ctrl: DbController;
  }

  let { ctrl }: Props = $props();

  let items = $derived.by(() => {
    const idx = ctrl.index;
    return ops.trashItems(ctrl.tables).map((r) => {
      const parent = r.orig_parent_id;
      return {
        id: r.id,
        name: r.name,
        batch: r.deleted_batch ?? 0,
        below: idx.descendants(r.id).length,
        when: r.deleted_at ?? '',
        where: parent !== null && idx.isLive(parent) ? idx.path(parent) : '(top level)',
      };
    });
  });

  async function restore(id: number) {
    let fbCount = 0;
    await ctrl.mutate(
      'Restore 1 node',
      (ctx) => {
        const fb = ops.restoreNodes(ctx, [id]);
        fbCount = fb.length;
        return { result: fb, syncType: 'node.restore', payload: { ids: [id] } };
      },
      'restored',
    );
    if (fbCount > 0) ctrl.showToast('restored to top level');
  }

  async function purge(id: number, name: string) {
    if (!confirm(`Permanently delete '${name}'?`)) return;
    await ctrl.mutate(
      'Purge 1 node',
      (ctx) => {
        ops.purgeNodes(ctx, [id]);
        return { result: undefined, syncType: 'node.purge', payload: { ids: [id] } };
      },
      'permanently deleted (undo still possible)',
    );
  }

  async function emptyAll() {
    if (!confirm('Permanently delete everything in the trash?')) return;
    const n = await ctrl.mutate(
      'Empty trash',
      (ctx) => {
        const cnt = ops.emptyTrash(ctx);
        return { result: cnt, syncType: 'trash.empty', payload: {} };
      },
      '',
    );
    if (n !== null) ctrl.showToast(`purged ${n} item(s)`);
  }
</script>

<div class="flex flex-col gap-3 max-w-4xl">
  <div class="flex items-center gap-2">
    <h2 class="text-xl font-bold">Trash</h2>
    {#if items.length > 0 && !ctrl.readonly}
      <button type="button" class="btn btn-sm btn-error btn-outline ml-auto" onclick={emptyAll}>
        Empty trash
      </button>
    {/if}
  </div>
  <table class="table table-sm">
    <tbody>
      {#each items as it (it.id)}
        <tr>
          <td>
            <span class="opacity-50">[{it.batch}]</span>
            <b>{it.name}</b>
            {#if it.below > 0}<span class="opacity-50"> (+{it.below} below)</span>{/if}
          </td>
          <td class="opacity-60 text-xs">
            from {it.where}<br />{formatLocalDateTime(it.when)}
          </td>
          <td class="text-right">
            <button type="button" class="btn btn-xs" onclick={() => restore(it.id)}>Restore</button>
            <button
              type="button"
              class="btn btn-xs btn-error btn-outline"
              onclick={() => purge(it.id, it.name)}
            >Purge</button>
          </td>
        </tr>
      {:else}
        <tr><td class="opacity-50">The trash is empty.</td></tr>
      {/each}
    </tbody>
  </table>
</div>
