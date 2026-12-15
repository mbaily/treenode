<script lang="ts">
  import type { DbController } from '../lib/controller.svelte';
  import { checkTables, repairTables, type CheckIssue } from '../lib/domain/check';
  import { fuzzySearchNodes } from '../lib/domain/fuzzy';
  import {
    exportCsv,
    exportMarkdown,
    exportOpml,
  } from '../lib/domain/io_formats';
  import * as ops from '../lib/domain/ops';
  import { exportTablesToJson, importJsonToTables } from '../lib/json_io';

  interface Props {
    ctrl: DbController;
    onHome: () => void;
    onOpenNode: (id: number) => void;
    onOpenSettings?: () => void;
  }

  let { ctrl, onHome, onOpenNode, onOpenSettings }: Props = $props();

  const FORMATS = [
    { id: 'json', label: 'JSON (full fidelity)', ext: '.json' },
    { id: 'opml', label: 'OPML', ext: '.opml' },
    { id: 'md', label: 'Markdown', ext: '.md' },
    { id: 'csv', label: 'CSV', ext: '.csv' },
    { id: 'txt', label: 'Indented text', ext: '.txt' },
  ] as const;

  let exportFmt = $state<'json' | 'opml' | 'md' | 'csv' | 'txt'>('json');
  let exportScope = $state<'all' | 'hoist' | 'selected'>('all');

  let importFmt = $state<'json' | 'opml' | 'md' | 'csv' | 'txt'>('txt');
  let importText = $state('');
  let importParentId = $state<number | null>(null);
  let importParentQuery = $state('');
  let importBusy = $state(false);

  let checkIssues = $state<CheckIssue[] | null>(null);
  let checkBusy = $state(false);
  let backupBusy = $state(false);
  let lastBackupName = $state<string | null>(null);

  let isServerOnline = $derived(
    ctrl.engine.mode !== 'local' &&
      ctrl.status !== 'offline' &&
      ctrl.status !== 'error' &&
      ctrl.pendingCount === 0,
  );
  let liveSel = $derived([...ctrl.selection].filter((i) => ctrl.index.isLive(i)));
  let hoistLive = $derived(ctrl.hoist !== null && ctrl.index.isLive(ctrl.hoist) ? ctrl.hoist : null);

  let importParentLabel = $derived(
    importParentId !== null && ctrl.index.isLive(importParentId)
      ? ctrl.index.path(importParentId)
      : '(top level)',
  );

  let importParentHits = $derived.by(() => {
    const q = importParentQuery.trim();
    if (!q) return [];
    const idx = ctrl.index;
    return fuzzySearchNodes(idx, q)
      .slice(0, 15)
      .map((i) => ({ id: i, name: idx.get(i)!.name, path: idx.path(i) }));
  });

  function downloadText(content: string, filename: string, mime: string) {
    const blob = new Blob([content], { type: mime });
    const url = URL.createObjectURL(blob);
    const a = document.createElement('a');
    a.href = url;
    a.download = filename;
    document.body.appendChild(a);
    a.click();
    a.remove();
    setTimeout(() => URL.revokeObjectURL(url), 1000);
  }

  function handleExport() {
    const roots =
      exportScope === 'hoist' && hoistLive !== null
        ? [hoistLive]
        : exportScope === 'selected' && liveSel.length > 0
          ? liveSel
          : null;

    if (isServerOnline) {
      const qs = roots ? `?roots=${roots.join(',')}` : '';
      window.location.href = `${ctrl.engine.apiBase}/api/export/${exportFmt}${qs}`;
      return;
    }

    const safeTitle = (ctrl.title || 'treenode').replace(/[^A-Za-z0-9._-]+/g, '_');
    if (exportFmt === 'json') {
      downloadText(exportTablesToJson(ctrl.tables, roots), `${safeTitle}.json`, 'application/json;charset=utf-8');
    } else if (exportFmt === 'txt') {
      downloadText(ops.exportSubtreeText(ctrl.index, roots), `${safeTitle}.txt`, 'text/plain;charset=utf-8');
    } else if (exportFmt === 'opml') {
      downloadText(exportOpml(ctrl.tables, ctrl.index, roots, ctrl.title), `${safeTitle}.opml`, 'text/xml;charset=utf-8');
    } else if (exportFmt === 'md') {
      downloadText(exportMarkdown(ctrl.tables, ctrl.index, roots), `${safeTitle}.md`, 'text/markdown;charset=utf-8');
    } else if (exportFmt === 'csv') {
      downloadText(exportCsv(ctrl.tables, ctrl.index, roots), `${safeTitle}.csv`, 'text/csv;charset=utf-8');
    }
  }

  async function handleImportFile(e: Event) {
    const inp = e.target as HTMLInputElement;
    const f = inp.files?.[0];
    if (!f) return;
    const lower = f.name.toLowerCase();
    if (lower.endsWith('.json')) importFmt = 'json';
    else if (lower.endsWith('.opml') || lower.endsWith('.xml')) importFmt = 'opml';
    else if (lower.endsWith('.md') || lower.endsWith('.markdown')) importFmt = 'md';
    else if (lower.endsWith('.csv')) importFmt = 'csv';
    else if (lower.endsWith('.txt')) importFmt = 'txt';
    importText = await f.text();
    inp.value = '';
  }

  async function handleImportSubmit(e: SubmitEvent) {
    e.preventDefault();
    if (ctrl.readonly) {
      ctrl.showToast('db.readonly', 'database is read-only', true);
      return;
    }
    const data = importText;
    if (!data.trim()) {
      ctrl.showToast('import.nothing', 'paste text or choose a file to import', true);
      return;
    }
    importBusy = true;
    try {
      if (isServerOnline) {
        const resp = await fetch(`${ctrl.engine.apiBase}/api/import/${importFmt}`, {
          method: 'POST',
          credentials: 'same-origin',
          headers: {
            'Content-Type': 'application/json',
            Accept: 'application/json',
            'X-Requested-With': 'treenode',
          },
          body: JSON.stringify({ text: data, parent_id: importParentId }),
        });
        const res = await resp.json();
        if (!resp.ok || !res.ok) {
          ctrl.showToast('import.failed', res.error || `Import failed (${resp.status})`, true);
          return;
        }
        if (importParentId !== null) ctrl.ensureExpanded([importParentId]);
        await ctrl.engine.syncNow({ force: true });
        importText = '';
        ctrl.showToast('import.done', `imported ${res.count} top-level node(s)`);
        return;
      }

      if (importFmt === 'txt') {
        const ids = await ctrl.run(() => ctrl.client.pasteOutline(data, importParentId, { label: 'Import txt' }), '');
        if (ids) {
          if (importParentId !== null) ctrl.ensureExpanded([importParentId]);
          importText = '';
          ctrl.showToast('import.done', `imported ${ids.length} top-level node(s)`);
        }
      } else if (importFmt === 'opml' || importFmt === 'md' || importFmt === 'csv') {
        const fmt = importFmt;
        const ids = await ctrl.run(() => ctrl.client.importText(fmt, data, importParentId), '');
        if (ids) {
          if (importParentId !== null) ctrl.ensureExpanded([importParentId]);
          importText = '';
          ctrl.showToast('import.done', `imported ${ids.length} top-level node(s)`);
        }
      } else if (importFmt === 'json' && ctrl.engine.mode === 'local') {
        const { tables, nextId } = importJsonToTables(data);
        ctrl.engine.tables = tables;
        ctrl.engine.meta.nextTempId = nextId;
        ctrl.engine.externalEpoch += 1;
        ctrl.client.localUndo = [];
        ctrl.engine.index.rebuild(tables.node);
        await ctrl.engine.persist();
        ctrl.rev += 1;
        importText = '';
        ctrl.showToast('import.json_done', 'imported JSON database');
      } else {
        ctrl.showToast('import.json_offline', 'Full JSON database import while offline is only supported for local databases', true);
      }
    } catch (err) {
      ctrl.showToast('import.failed', (err as Error).message || 'Import failed', true);
    } finally {
      importBusy = false;
    }
  }

  async function handleRunCheck() {
    checkBusy = true;
    try {
      if (isServerOnline) {
        const resp = await fetch(`${ctrl.engine.apiBase}/api/check`, {
          credentials: 'same-origin',
          headers: { Accept: 'application/json' },
        });
        const data = await resp.json();
        if (!resp.ok || !data.ok) {
          ctrl.showToast('check.failed', data.error || 'Check failed', true);
          return;
        }
        checkIssues = data.issues as CheckIssue[];
      } else {
        checkIssues = checkTables(ctrl.tables, ctrl.index);
      }
      if (checkIssues.length === 0) {
        ctrl.showToast('check.clean', 'integrity check: no issues found');
      }
    } catch (err) {
      ctrl.showToast('check.failed', (err as Error).message || 'Check failed', true);
    } finally {
      checkBusy = false;
    }
  }

  async function handleRepair() {
    if (ctrl.readonly) {
      ctrl.showToast('db.readonly', 'database is read-only', true);
      return;
    }
    checkBusy = true;
    try {
      if (isServerOnline) {
        const resp = await fetch(`${ctrl.engine.apiBase}/api/repair`, {
          method: 'POST',
          credentials: 'same-origin',
          headers: {
            'Content-Type': 'application/json',
            Accept: 'application/json',
            'X-Requested-With': 'treenode',
          },
          body: '{}',
        });
        const data = await resp.json();
        if (!resp.ok || !data.ok) {
          ctrl.showToast('repair.failed', data.error || 'Repair failed', true);
          return;
        }
        checkIssues = data.issues as CheckIssue[];
        await ctrl.engine.syncNow({ force: true });
        ctrl.showToast('repair.done',
          `repaired ${data.repaired} issue(s)` +
            (checkIssues.length > 0 ? `; ${checkIssues.length} need manual fixing` : ''),
        );
      } else if (ctrl.engine.mode === 'local') {
        const res = repairTables(ctrl.makeOpCtx());
        await ctrl.engine.persist();
        ctrl.rev += 1;
        checkIssues = res.remaining;
        ctrl.showToast('repair.done',
          `repaired ${res.repaired} issue(s)` +
            (checkIssues.length > 0 ? `; ${checkIssues.length} need manual fixing` : ''),
        );
      } else {
        ctrl.showToast('repair.failed', 'Repair requires an online connection to the server', true);
      }
    } catch (err) {
      ctrl.showToast('repair.failed', (err as Error).message || 'Repair failed', true);
    } finally {
      checkBusy = false;
    }
  }

  async function handleBackup() {
    if (!isServerOnline) {
      ctrl.showToast('backup.unavailable', 'file backups are only available for online server databases', true);
      return;
    }
    backupBusy = true;
    try {
      const resp = await fetch(`${ctrl.engine.apiBase}/api/backup`, {
        method: 'POST',
        credentials: 'same-origin',
        headers: {
          'Content-Type': 'application/json',
          Accept: 'application/json',
          'X-Requested-With': 'treenode',
        },
        body: '{}',
      });
      const data = await resp.json();
      if (!resp.ok || !data.ok) {
        ctrl.showToast('backup.failed', data.error || 'Backup failed', true);
        return;
      }
      lastBackupName = data.filename;
      ctrl.showToast('backup.done', `backed up to ${data.filename}`);
    } catch (err) {
      ctrl.showToast('backup.failed', (err as Error).message || 'Backup failed', true);
    } finally {
      backupBusy = false;
    }
  }
</script>

<div class="flex flex-col gap-6 max-w-4xl">
  <div class="flex items-center justify-between gap-2">
    <h2 class="text-xl font-bold">Import, Export &amp; Maintenance</h2>
    <div class="flex items-center gap-1">
      <a
        href="settings"
        class="btn btn-sm btn-ghost"
        data-open-settings
        onclick={(e) => {
          if (e.button !== 0 || e.metaKey || e.ctrlKey || e.shiftKey || e.altKey) return; // new tab
          e.preventDefault();
          onOpenSettings?.();
        }}
      >Settings</a>
      <button type="button" class="btn btn-sm btn-ghost" onclick={onHome}>← Tree</button>
    </div>
  </div>

  <section class="border border-neutral-800 rounded p-4 bg-neutral-950 flex flex-col gap-3" data-tools-export>
    <h3 class="font-bold">Export</h3>
    <div class="flex flex-wrap items-center gap-2 text-sm">
      <select bind:value={exportFmt} class="select select-sm select-bordered bg-black" aria-label="Export format">
        {#each FORMATS as f (f.id)}<option value={f.id}>{f.label}</option>{/each}
      </select>
      <select bind:value={exportScope} class="select select-sm select-bordered bg-black" aria-label="Export scope">
        <option value="all">Whole tree</option>
        {#if hoistLive !== null}
          <option value="hoist">Hoisted subtree ({ctrl.index.get(hoistLive)?.name})</option>
        {/if}
        {#if liveSel.length > 0}
          <option value="selected">Selected nodes ({liveSel.length})</option>
        {/if}
      </select>
      <button type="button" class="btn btn-sm btn-primary" onclick={handleExport}>Download export</button>
    </div>
  </section>

  {#if !ctrl.readonly}
    <section class="border border-neutral-800 rounded p-4 bg-neutral-950 flex flex-col gap-3" data-tools-import>
      <div class="flex flex-wrap items-center justify-between gap-2">
        <h3 class="font-bold">Import</h3>
        <label class="btn btn-xs btn-ghost">
          Load from file…
          <input type="file" accept=".json,.opml,.xml,.md,.markdown,.csv,.txt" class="hidden" onchange={handleImportFile} />
        </label>
      </div>
      <form class="flex flex-col gap-2" onsubmit={handleImportSubmit}>
        <div class="flex flex-wrap items-center gap-2 text-xs">
          <select bind:value={importFmt} class="select select-xs select-bordered bg-black" aria-label="Import format">
            {#each FORMATS as f (f.id)}<option value={f.id}>{f.label}</option>{/each}
          </select>
          <span class="opacity-60">Under: <b class="opacity-100">{importParentLabel}</b></span>
          {#if importParentId !== null}
            <button type="button" class="btn btn-xs btn-ghost" onclick={() => { importParentId = null; }}>Top level</button>
          {/if}
          <input
            type="search"
            bind:value={importParentQuery}
            placeholder="Pick parent node…"
            aria-label="Pick import parent node"
            class="input input-xs input-bordered bg-black w-48"
            autocomplete="off"
          />
        </div>
        {#if importParentHits.length > 0}
          <ul class="menu menu-xs bg-black border border-neutral-700 rounded-box max-h-40 overflow-y-auto">
            {#each importParentHits as h (h.id)}
              <li>
                <button
                  type="button"
                  onclick={() => {
                    importParentId = h.id;
                    importParentQuery = '';
                  }}
                >
                  <span>{h.name}</span>
                  <span class="opacity-50 text-xs">{h.path}</span>
                </button>
              </li>
            {/each}
          </ul>
        {/if}
        <textarea
          bind:value={importText}
          rows="5"
          class="textarea textarea-bordered bg-black font-mono text-xs"
          placeholder="Paste JSON, OPML, Markdown, CSV, or indented plain text here…"
          aria-label="Import text"
        ></textarea>
        <div>
          <button type="submit" class="btn btn-sm btn-primary" disabled={importBusy}>
            {importBusy ? 'Importing…' : 'Import'}
          </button>
        </div>
      </form>
    </section>
  {/if}

  <section class="border border-neutral-800 rounded p-4 bg-neutral-950 flex flex-col gap-3" data-tools-check>
    <div class="flex flex-wrap items-center gap-2">
      <h3 class="font-bold">Integrity Check &amp; Repair</h3>
      <button type="button" class="btn btn-xs btn-primary ml-auto" disabled={checkBusy} onclick={handleRunCheck}>
        Run check
      </button>
      {#if checkIssues && checkIssues.some((i) => i.repairable) && !ctrl.readonly}
        <button type="button" class="btn btn-xs btn-warning btn-outline" disabled={checkBusy} onclick={handleRepair}>
          Repair fixable
        </button>
      {/if}
    </div>
    {#if checkIssues === null}
      <p class="text-xs opacity-60">Checks tree structure, field consistency, hashtags, links, and branch invariants.</p>
    {:else if checkIssues.length === 0}
      <div class="text-sm text-success" data-check-ok>✓ No issues found.</div>
    {:else}
      <ul class="flex flex-col gap-2 text-sm">
        {#each checkIssues as iss (iss.kind + iss.message)}
          <li class="border border-neutral-800 rounded p-2 bg-black flex flex-col gap-1">
            <div class="flex items-center gap-2">
              <span class="badge badge-xs {iss.repairable ? 'badge-success' : 'badge-error'}">
                {iss.repairable ? 'fixable' : 'manual'}
              </span>
              <span>{iss.message}</span>
            </div>
            {#if iss.ids.length > 0}
              {@const liveLinks = iss.ids.filter((id) => ctrl.index.isLive(id)).slice(0, 20)}
              {#if liveLinks.length > 0}
                <div class="flex flex-wrap gap-1.5 text-xs opacity-80">
                  {#each liveLinks as nid (nid)}
                    <button
                      type="button"
                      class="link"
                      onclick={() => onOpenNode(nid)}
                    >{ctrl.index.get(nid)?.name ?? `#${nid}`}</button>
                  {/each}
                </div>
              {/if}
            {/if}
          </li>
        {/each}
      </ul>
    {/if}
  </section>

  {#if isServerOnline}
    <section class="border border-neutral-800 rounded p-4 bg-neutral-950 flex flex-col gap-2" data-tools-backup>
      <div class="flex flex-wrap items-center gap-2">
        <div>
          <h3 class="font-bold">File Backup</h3>
          <p class="text-xs opacity-60">Creates a consistent SQLite backup (<code>.bak-YYYYmmdd-HHMMSS</code>) next to the database file.</p>
        </div>
        <button type="button" class="btn btn-sm btn-outline ml-auto" disabled={backupBusy} onclick={handleBackup}>
          {backupBusy ? 'Backing up…' : 'Back up now'}
        </button>
      </div>
      {#if lastBackupName}
        <div class="text-xs text-success">Last backup: <code>{lastBackupName}</code></div>
      {/if}
    </section>
  {/if}
</div>
