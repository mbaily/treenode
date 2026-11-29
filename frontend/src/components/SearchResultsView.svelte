<script lang="ts">
  /**
   * Full-page results of a saved search (search?id=ID) or any query
   * (search?q=QUERY). Pinned saved searches link here from the chips above
   * the tree. Rows open the node; the notes icon opens the full-screen editor,
   * whose ◀ ▶ step through these results.
   */
  import { onDestroy, onMount, tick } from 'svelte';
  import type { DbController } from '../lib/controller.svelte';
  import { runQuery, stripQueryPrefix } from '../lib/domain/query';
  import Icons from './Icons.svelte';
  import NotesEditor from './NotesEditor.svelte';

  interface Props {
    ctrl: DbController;
    /** a saved search (its current query is used), or null for `query` */
    searchId: number | null;
    query: string;
    onOpenNode: (id: number) => void;
    onFilterTree: (q: string) => void;
    onRevealInTree: (id: number) => void;
    onHome: () => void;
    /** an ad-hoc query was saved: show it as that saved search */
    onSaved: (id: number) => void;
  }

  let { ctrl, searchId, query, onOpenNode, onFilterTree, onRevealInTree, onHome, onSaved }: Props = $props();

  let saved = $derived.by(() => {
    void ctrl.rev;
    if (searchId === null) return null;
    const sid = ctrl.resolveId('saved_search', searchId);
    return ctrl.tables.saved_search.find((s) => s.id === sid) ?? null;
  });
  let q = $derived(stripQueryPrefix(saved ? saved.query : query));
  let result = $derived.by(() => {
    void ctrl.rev;
    if (searchId !== null && !saved) return { ids: [] as number[], error: 'This saved search no longer exists.' };
    if (!q) return { ids: [] as number[], error: 'No query.' };
    try {
      return { ids: runQuery(ctrl.tables, q, { index: ctrl.index }).filter((i) => ctrl.index.isLive(i)), error: null };
    } catch (err) {
      return { ids: [] as number[], error: (err as Error).message };
    }
  });
  let rows = $derived.by(() => {
    void ctrl.rev;
    const withNotes = new Set(ctrl.tables.node.filter((n) => n.notes && n.notes.trim() !== '').map((n) => n.id));
    return result.ids.map((id) => {
      const e = ctrl.index.get(id)!;
      const parent = e.parent_id !== null && ctrl.index.isLive(e.parent_id) ? ctrl.index.path(e.parent_id, ' / ') : '';
      return { id, name: e.name, parent, hasNotes: withNotes.has(id) };
    });
  });

  let cursor = $state<number | null>(null);
  let notesEditorId = $state<number | null>(null);

  function plain(e: MouseEvent): boolean {
    if (e.button !== 0 || e.metaKey || e.ctrlKey || e.shiftKey || e.altKey) return false; // new tab
    e.preventDefault();
    return true;
  }

  async function togglePin() {
    if (!saved) return;
    const on = !saved.pinned;
    await ctrl.run(() => ctrl.client.setSearchPinned(saved!.id, on), on ? `pinned '${saved!.name}'` : `unpinned '${saved!.name}'`);
  }

  async function saveQuery() {
    const name = prompt('Name for this saved search:')?.trim();
    if (!name) return;
    const r = await ctrl.run(() => ctrl.client.saveSearch(name, q), `saved search '${name}'`);
    if (r) onSaved(ctrl.resolveId('saved_search', r.id));
  }

  function selectAll() {
    ctrl.replaceSelection(result.ids, `selected ${result.ids.length} node(s)`);
  }

  function moveCursor(id: number) {
    cursor = id;
    void tick().then(() => document.getElementById(`result-${id}`)?.scrollIntoView({ block: 'nearest' }));
  }

  function handleKeydown(e: KeyboardEvent) {
    if (notesEditorId !== null || e.ctrlKey || e.metaKey || e.altKey) return;
    if (document.querySelector('[data-tn-modal]')) return;
    const t = e.target as HTMLElement | null;
    if (t && (t.tagName === 'INPUT' || t.tagName === 'TEXTAREA' || t.tagName === 'SELECT' || t.isContentEditable)) return;
    const ids = result.ids;
    if (ids.length === 0) return;
    const i = cursor === null ? -1 : ids.indexOf(cursor);
    if (e.key === 'ArrowDown' || e.key === 'j') moveCursor(ids[Math.min(ids.length - 1, i + 1)]);
    else if (e.key === 'ArrowUp' || e.key === 'k') moveCursor(ids[Math.max(0, i - 1)]);
    else if (e.key === 'Enter' && cursor !== null && !t?.closest('a, button')) onOpenNode(cursor);
    else if (e.key === 'e' && cursor !== null) notesEditorId = cursor;
    else return;
    e.preventDefault();
  }

  onMount(() => document.addEventListener('keydown', handleKeydown));
  onDestroy(() => document.removeEventListener('keydown', handleKeydown));
</script>

{#if notesEditorId !== null}
  <NotesEditor
    {ctrl}
    nodeId={notesEditorId}
    order={() => result.ids}
    onClose={(last) => {
      notesEditorId = null;
      moveCursor(last);
    }}
    onOpenNode={(id) => {
      notesEditorId = null;
      onOpenNode(id);
    }}
    onShowInTree={(id) => {
      notesEditorId = null;
      onRevealInTree(id);
    }}
  />
{/if}

<div class="flex flex-col gap-3 max-w-4xl" data-search-page>
  <div class="flex flex-wrap items-center gap-2">
    <h2 class="text-xl font-bold min-w-0 truncate" data-search-title>{saved ? saved.name : 'Search'}</h2>
    {#if saved && !ctrl.readonly}
      <button
        type="button"
        class="btn btn-sm btn-ghost btn-square {saved.pinned ? 'text-warning' : 'opacity-60'}"
        onclick={() => void togglePin()}
        title={saved.pinned ? 'Unpin (remove the shortcut above the tree)' : 'Pin as a shortcut above the tree (all devices)'}
        aria-label={saved.pinned ? 'Unpin search' : 'Pin search'}
        aria-pressed={saved.pinned ? 'true' : 'false'}
        data-pin-search
      ><Icons name="star" /></button>
    {/if}
    <span class="badge badge-ghost" data-search-count>{result.ids.length} match{result.ids.length === 1 ? '' : 'es'}</span>
    <div class="ml-auto flex items-center gap-1">
      <button type="button" class="btn btn-sm btn-ghost" onclick={() => onFilterTree(q)} disabled={!q}>Filter tree</button>
      <button type="button" class="btn btn-sm btn-ghost" onclick={selectAll} disabled={result.ids.length === 0}>Select all</button>
      {#if !saved && q && !ctrl.readonly}
        <button type="button" class="btn btn-sm btn-ghost" onclick={() => void saveQuery()} data-save-search>Save</button>
      {/if}
      <button type="button" class="btn btn-sm btn-ghost" onclick={onHome}>← Tree</button>
    </div>
  </div>
  {#if q}<code class="text-xs opacity-60 bg-neutral-900 px-1.5 py-0.5 rounded whitespace-pre-wrap self-start" data-search-query>?{q}</code>{/if}

  {#if result.error}
    <p class="text-error text-sm">{result.error}</p>
  {:else if rows.length === 0}
    <p class="opacity-60 text-sm">No matches.</p>
  {:else}
    <ul class="flex flex-col text-sm" data-search-results>
      {#each rows as r (r.id)}
        <li
          id="result-{r.id}"
          class="flex items-center gap-2 rounded px-1 py-0.5 {cursor === r.id ? 'bg-primary/30' : 'hover:bg-neutral-900'}"
          data-result={r.id}
        >
          <a
            href="node/{r.id}"
            class="link link-hover font-medium min-w-0 break-words"
            onclick={(e) => { if (plain(e)) onOpenNode(r.id); }}
          >{r.name}</a>
          <a
            href="home?reveal={r.id}&notes=1"
            class="btn btn-xs btn-ghost btn-square h-5 w-5 min-h-0 shrink-0 {r.hasNotes ? 'text-white opacity-100' : 'opacity-25 hover:opacity-70'}"
            title={r.hasNotes ? 'Edit notes (full screen; ◀ ▶ step through these results)' : 'Add notes (full screen)'}
            aria-label="Edit notes"
            onclick={(e) => { if (plain(e)) { cursor = r.id; notesEditorId = r.id; } }}
          ><Icons name="notes" /></a>
          {#if r.parent}<span class="text-xs opacity-50 truncate min-w-0" title={r.parent}>{r.parent}</span>{/if}
        </li>
      {/each}
    </ul>
  {/if}
</div>
