<script lang="ts">
  import { toastEnabled, type ToastId } from '../lib/toasts';
  import { onMount } from 'svelte';
  import {
    createLocalDb,
    deleteDbBundle,
    getOfflineOptIns,
    getWriteStats,
    listDbMetas,
    listOutboxCounts,
    loadDbBundle,
    resetWriteStats,
    saveDbBundle,
    setMountCache,
    writeStatsEnabled,
    type WriteStats,
  } from '../lib/idb';
  import { exportTablesToJson, importJsonToTables } from '../lib/json_io';
  import { readPull } from '../lib/sync_protocol';
  import { newestSeen } from '../lib/lww';
  import { NodeIndex } from '../lib/index';
  import type { DbMetaRecord, MountInfo } from '../lib/types';

  interface Props {
    rootPrefix: string;
    version?: string;
    missing?: string | null;
    missingError?: string | null;
    onOpenDb?: (url: string) => void;
  }

  let { rootPrefix, version = '', missing = null, missingError = null, onOpenDb }: Props = $props();

  function consumeInlineMounts(): MountInfo[] | null {
    if (typeof document === 'undefined') return null;
    const el = document.getElementById('tn-bootstrap-mounts');
    if (!el) return null;
    const raw = el.textContent || '';
    el.remove();
    if (!raw) return null;
    try {
      const parsed = JSON.parse(raw);
      return Array.isArray(parsed) ? (parsed as MountInfo[]) : null;
    } catch {
      return null;
    }
  }

  const initialMounts = consumeInlineMounts();
  let mounts = $state<MountInfo[]>(initialMounts ?? []);
  let offlineOptIns = $state<Record<string, boolean>>({});
  let cachedMetas = $state<Record<string, DbMetaRecord>>({});
  let outboxCounts = $state<Record<string, number>>({});
  let localDbs = $state<{ meta: DbMetaRecord; nodeCount: number }[]>([]);
  let serverOffline = $state(false);
  let loaded = $state(initialMounts !== null);
  let newLocalName = $state('');
  let statusMsg = $state<string | null>(null);
  let statusError = $state(false);
  let busyKey = $state<string | null>(null);

  function showToast(id: ToastId, msg: string, isErr = false) {
    if (!toastEnabled(id)) return;
    statusMsg = msg;
    statusError = isErr;
    setTimeout(() => {
      if (statusMsg === msg) statusMsg = null;
    }, 3500);
  }

  function cleanPrefix(): string {
    return rootPrefix.replace(/\/+$/, '');
  }

  async function refreshAll() {
    const [optIns, metas, counts] = await Promise.all([
      getOfflineOptIns(),
      listDbMetas(),
      listOutboxCounts(),
    ]);
    offlineOptIns = optIns;
    outboxCounts = counts;

    const byKey: Record<string, DbMetaRecord> = {};
    const locals: { meta: DbMetaRecord; nodeCount: number }[] = [];
    for (const m of metas) {
      byKey[m.dbKey] = m;
      if (m.kind === 'local') {
        const bundle = await loadDbBundle(m.dbKey);
        const cnt = bundle ? [...new NodeIndex(bundle.tables.node).walk()].length : 0;
        locals.push({ meta: m, nodeCount: cnt });
      }
    }
    locals.sort((a, b) => a.meta.title.localeCompare(b.meta.title));
    cachedMetas = byKey;
    localDbs = locals;

    // Fetch live mounts list from server (gracefully fall back to cached mounts if offline)
    try {
      const resp = await fetch(`${cleanPrefix()}/api/mounts`, {
        credentials: 'same-origin',
        headers: { Accept: 'application/json' },
      });
      if (!resp.ok) throw new Error(`HTTP ${resp.status}`);
      const data = (await resp.json()) as { mounts: MountInfo[] };
      mounts = data.mounts;
      serverOffline = false;
    } catch {
      serverOffline = true;
      // Show opted-in cached mounts when server is unreachable
      const cachedMounts: MountInfo[] = [];
      for (const m of metas) {
        const name = m.mountName ?? (m.dbKey.startsWith('mount:') ? m.dbKey.slice(6) : null);
        if (m.kind === 'synced' && name) {
          const bundle = await loadDbBundle(m.dbKey);
          const cnt = bundle ? [...new NodeIndex(bundle.tables.node).walk()].length : 0;
          cachedMounts.push({
            name,
            path: '(cached offline)',
            readonly: m.readonly,
            url: `${cleanPrefix()}/${name}/`,
            nodes: cnt,
            file_uuid: m.fileUuid,
          });
        }
      }
      mounts = cachedMounts;
    } finally {
      loaded = true;
    }
  }

  async function toggleOffline(m: MountInfo, checkbox: HTMLInputElement) {
    const dbKey = `mount:${m.name}`;
    // The native checkbox toggles before the async operation can fail or be cancelled.
    checkbox.checked = Boolean(offlineOptIns[dbKey]);
    if (checkbox.checked) return clearCache(m, true);
    busyKey = dbKey;
    try {
      // Pre-warm cache immediately from /<name>/api/sync/full
      const resp = await fetch(`${cleanPrefix()}/${m.name}/api/sync/full`, {
        credentials: 'same-origin',
        headers: { Accept: 'application/json' },
      });
      if (!resp.ok) throw new Error(`Sync failed (${resp.status})`);
      const snap = await readPull(resp);
      if (!snap.full) throw new Error('Expected a full sync snapshot');
      const pending = await setMountCache(dbKey, {
        meta: {
          dbKey,
          kind: 'synced',
          mountName: m.name,
          title: snap.title || m.name,
          fileUuid: snap.file_uuid,
          seq: snap.seq,
          readonly: Boolean(snap.readonly),
          defaultCurrency: snap.default_currency || 'AUD',
          lastSyncedAt: new Date().toISOString(),
          createdAt: new Date().toISOString(),
          nextTempId: -1,
          clock: newestSeen(snap.lww || {}, snap.now),
        },
        tables: snap.tables,
        outbox: [],
        lww: snap.lww || {},
        idMap: {},
      });
      if (pending.length) throw new Error('Unsynced edits found. Clear the old cache before replacing it.');
      showToast('mounts.offline_enabled', `Offline mode enabled for ${m.name}`);
      await refreshAll();
    } catch (e) {
      showToast('mounts.offline_failed', (e as Error).message || 'Failed to update offline setting', true);
    } finally {
      busyKey = null;
    }
  }

  async function clearCache(m: MountInfo, fromToggle = false) {
    const dbKey = `mount:${m.name}`;
    busyKey = dbKey;
    try {
      let pending = await setMountCache(dbKey, null);
      while (pending.length) {
        if (!confirm(`${pending.length} unsynced local change(s) will be discarded. Clear cache anyway?`)) return;
        pending = await setMountCache(dbKey, null, pending);
      }
      if (fromToggle) showToast('mounts.offline_disabled', `Offline cache cleared for ${m.name}`);
      else showToast('mounts.cache_cleared', `Cleared local cache for ${m.name}`);
      await refreshAll();
    } catch (e) {
      showToast('mounts.offline_failed', (e as Error).message || 'Failed to clear cache', true);
    } finally {
      busyKey = null;
    }
  }

  async function handleCreateLocal(e: Event) {
    e.preventDefault();
    const title = newLocalName.trim();
    if (!title) return;
    try {
      await createLocalDb(title);
      newLocalName = '';
      showToast('mounts.local_created', `Created browser database '${title}'`);
      await refreshAll();
    } catch (err) {
      showToast('mounts.local_create_failed', (err as Error).message, true);
    }
  }

  async function handleDeleteLocal(meta: DbMetaRecord) {
    if (!confirm(`Delete local browser database '${meta.title}'? This cannot be undone.`)) return;
    await deleteDbBundle(meta.dbKey);
    showToast('mounts.local_deleted', `Deleted '${meta.title}'`);
    await refreshAll();
  }

  async function handleExportLocal(meta: DbMetaRecord) {
    const bundle = await loadDbBundle(meta.dbKey);
    if (!bundle) return;
    const json = exportTablesToJson(bundle.tables);
    const blob = new Blob([json], { type: 'application/json;charset=utf-8' });
    const url = URL.createObjectURL(blob);
    const a = document.createElement('a');
    a.href = url;
    a.download = `${meta.title.replace(/[^A-Za-z0-9._-]+/g, '_') || 'treenode'}.json`;
    document.body.appendChild(a);
    a.click();
    a.remove();
    setTimeout(() => URL.revokeObjectURL(url), 1000);
  }

  async function handleImportLocal(e: Event) {
    const input = e.target as HTMLInputElement;
    const file = input.files?.[0];
    if (!file) return;
    try {
      const text = await file.text();
      const { tables, nextId } = importJsonToTables(text);
      const baseName = file.name.replace(/\.json$/i, '') || 'Imported';
      const meta = await createLocalDb(baseName);
      meta.nextTempId = nextId;
      await saveDbBundle({ meta, tables, outbox: [], lww: {}, idMap: {} });
      showToast('mounts.local_imported', `Imported '${baseName}'`);
      await refreshAll();
    } catch (err) {
      showToast('mounts.local_import_failed', (err as Error).message || 'Import failed', true);
    } finally {
      input.value = '';
    }
  }

  function formatRelative(iso: string | null): string {
    if (!iso) return 'never';
    const d = new Date(iso);
    if (Number.isNaN(d.getTime())) return iso;
    return d.toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' });
  }

  function openLink(e: MouseEvent, href: string) {
    if (onOpenDb && !e.metaKey && !e.ctrlKey && !e.shiftKey) {
      e.preventDefault();
      onOpenDb(href);
    }
  }

  // ---- Local write counter (server option --write-stats) ----
  const showWriteStats = writeStatsEnabled();
  let writeStats = $state<WriteStats | null>(null);

  async function refreshWriteStats() {
    if (showWriteStats) writeStats = await getWriteStats();
  }

  async function handleResetWriteStats() {
    if (!confirm('Reset the local write counter to zero?')) return;
    await resetWriteStats();
    await refreshWriteStats();
  }

  function formatBytes(n: number): string {
    if (n < 1024) return `${n} B`;
    if (n < 1024 * 1024) return `${(n / 1024).toFixed(1)} KB`;
    return `${(n / 1024 / 1024).toFixed(2)} MB`;
  }

  onMount(() => {
    void refreshAll();
    if (!showWriteStats) return;
    void refreshWriteStats();
    // Reads only; refresh while the page is visible.
    const timer = setInterval(() => {
      if (document.visibilityState === 'visible') void refreshWriteStats();
    }, 5000);
    return () => clearInterval(timer);
  });
</script>

<div class="max-w-4xl mx-auto flex flex-col gap-6 p-6">
  <div class="flex items-center justify-between gap-2">
    <div class="flex items-baseline gap-2">
      <h1 class="text-2xl font-bold">treenode</h1>
      {#if version}
        <span class="text-xs opacity-40 font-mono select-none" data-app-version>v{version}</span>
      {/if}
    </div>
    {#if serverOffline}
      <span class="badge badge-warning badge-sm">Offline — showing cached databases</span>
    {/if}
  </div>

  {#if statusMsg}
    <div role="alert" class="alert {statusError ? 'alert-error' : 'alert-success'} py-2 text-sm">
      <span>{statusMsg}</span>
    </div>
  {/if}

  {#if missing}
    <div class="alert {missingError ? 'alert-error' : 'alert-warning'}">
      {#if missingError}
        The database at <b>{missing}/</b> could not be opened: {missingError}
      {:else}
        Nothing is mounted at <b>{missing}/</b> (it may have been removed).
      {/if}
    </div>
  {/if}

  <section class="flex flex-col gap-2">
    <h2 class="text-sm font-semibold uppercase tracking-wide opacity-60">Server Databases</h2>
    <div class="overflow-x-auto">
      <table class="table">
        <thead>
          <tr>
            <th>Database</th>
            <th>File</th>
            <th>Status</th>
            <th>Offline</th>
          </tr>
        </thead>
        <tbody>
          {#each mounts as m (m.name)}
            {@const dbKey = `mount:${m.name}`}
            {@const opted = Boolean(offlineOptIns[dbKey])}
            {@const cached = cachedMetas[dbKey]}
            {@const pending = outboxCounts[dbKey] || 0}
            <tr>
              <td>
                {#if m.error}
                  <span class="font-bold opacity-60">{m.name}</span>
                {:else}
                  <a
                    class="link link-primary font-bold"
                    href="{m.name}/"
                    onclick={(e) => openLink(e, `${cleanPrefix()}/${m.name}/`)}
                  >{m.name}</a>
                {/if}
              </td>
              <td class="font-mono text-sm opacity-70">{m.path}</td>
              <td class="text-sm">
                {#if m.error}
                  <span class="text-error">{m.error}</span>
                {:else}
                  <span>{m.nodes ?? 0} node(s){#if m.readonly} · read-only{/if}</span>
                  {#if opted && cached}
                    <div class="text-xs opacity-60 flex items-center gap-2 mt-0.5">
                      <span>Synced {formatRelative(cached.lastSyncedAt)}</span>
                      {#if pending > 0}
                        <span class="badge badge-warning badge-xs">{pending} pending</span>
                      {/if}
                    </div>
                  {/if}
                {/if}
              </td>
              <td>
                {#if !m.error}
                  <div class="flex items-center gap-2">
                    <label class="label cursor-pointer gap-1.5 py-0">
                      <input
                        type="checkbox"
                        class="toggle toggle-xs toggle-primary"
                        checked={opted}
                        disabled={busyKey === dbKey || serverOffline}
                        aria-label="Enable offline mode for {m.name}"
                        onchange={(e) => toggleOffline(m, e.currentTarget)}
                      />
                      <span class="text-xs">{opted ? 'Cached' : 'Online'}</span>
                    </label>
                    {#if opted}
                      <button
                        type="button"
                        class="btn btn-xs btn-ghost text-error"
                        disabled={busyKey === dbKey}
                        onclick={() => clearCache(m)}
                      >Clear</button>
                    {/if}
                  </div>
                {/if}
              </td>
            </tr>
          {:else}
            {#if loaded}
              <tr><td colspan="4" class="opacity-60">No databases mounted yet.</td></tr>
            {/if}
          {/each}
        </tbody>
      </table>
    </div>
  </section>

  <section class="flex flex-col gap-3 border-t border-neutral-800 pt-4">
    <div class="flex flex-wrap items-center justify-between gap-2">
      <h2 class="text-sm font-semibold uppercase tracking-wide opacity-60">Local Browser Databases (Offline-Only)</h2>
      <label class="btn btn-xs btn-ghost">
        Import JSON
        <input type="file" accept=".json,application/json" class="hidden" aria-label="Import JSON into browser database" onchange={handleImportLocal} />
      </label>
    </div>

    {#if localDbs.length > 0}
      <div class="overflow-x-auto">
        <table class="table">
          <thead>
            <tr><th>Database</th><th>Nodes</th><th>Actions</th></tr>
          </thead>
          <tbody>
            {#each localDbs as item (item.meta.dbKey)}
              <tr>
                <td>
                  <a
                    class="link link-primary font-bold"
                    href="local/{item.meta.localId}/"
                    onclick={(e) => openLink(e, `${cleanPrefix()}/local/${item.meta.localId}/`)}
                  >{item.meta.title}</a>
                </td>
                <td class="text-sm opacity-70">{item.nodeCount} node(s)</td>
                <td class="flex gap-1">
                  <button type="button" class="btn btn-xs btn-ghost" onclick={() => handleExportLocal(item.meta)}>Export JSON</button>
                  <button type="button" class="btn btn-xs btn-ghost text-error" onclick={() => handleDeleteLocal(item.meta)}>Delete</button>
                </td>
              </tr>
            {/each}
          </tbody>
        </table>
      </div>
    {:else if loaded}
      <p class="text-sm opacity-60">No local browser-only databases yet.</p>
    {/if}

    <form class="flex gap-2 max-w-md" onsubmit={handleCreateLocal}>
      <input
        type="text"
        bind:value={newLocalName}
        placeholder="New local database name"
        aria-label="New local database name"
        class="input input-sm input-bordered bg-black flex-1"
        required
      />
      <button type="submit" class="btn btn-sm btn-primary">Create local DB</button>
    </form>
  </section>

  {#if showWriteStats && writeStats}
    <section class="text-sm border-t border-neutral-800 pt-4" data-write-stats>
      <div class="flex flex-wrap items-center gap-x-3 gap-y-1">
        <span class="font-semibold">Local storage writes</span>
        <span data-write-stats-bytes>{formatBytes(writeStats.bytes)}</span>
        <span class="opacity-70">in {writeStats.writes} write(s) since {new Date(writeStats.since).toLocaleString()}</span>
        <button type="button" class="btn btn-xs btn-ghost" onclick={handleResetWriteStats}>Reset</button>
      </div>
      <p class="text-xs opacity-60 mt-1">
        Everything this app has written to this browser's IndexedDB and localStorage, all tabs and
        databases. Logical size; actual flash writes are higher (browser logs and page overhead).
      </p>
    </section>
  {/if}

  <div class="text-sm opacity-70 border-t border-neutral-800 pt-4">
    Manage server mounts from a terminal on the server:
    <pre class="bg-neutral-900 rounded p-3 mt-2">treenode-ctl add ~/notes/work.db work     # serve it at …/work/
treenode-ctl list
treenode-ctl remove work</pre>
  </div>
</div>
