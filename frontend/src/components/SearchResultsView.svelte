<script lang="ts">
  /**
   * Full-page results of a saved search (search?id=ID) or any query
   * (search?q=QUERY). Pinned saved searches link here from the chips above
   * the tree. Rows open the node; the notes icon opens the full-screen editor,
   * whose ◀ ▶ step through these results.
   */
  import { onDestroy, onMount, tick } from 'svelte';
  import type { DbController } from '../lib/controller.svelte';
  import {
    extractSearchTerms,
    findHighlightSpans,
    groupResults,
    matchSnippet,
    parseQuery,
    runQuery,
    splitHighlightParts,
    stripQueryPrefix,
    type ResultGroup,
    type SearchTerm,
    type TextPart,
  } from '../lib/domain/query';
  import Icons from './Icons.svelte';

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
  let q = $derived(saved ? saved.query : stripQueryPrefix(query));
  type Result = { ids: number[]; groups: ResultGroup[] | null; terms: SearchTerm[]; error: string | null };
  let result = $derived.by((): Result => {
    void ctrl.rev;
    if (searchId !== null && !saved) return { ids: [], groups: null, terms: [], error: 'This saved search no longer exists.' };
    if (!q) return { ids: [], groups: null, terms: [], error: 'No query.' };
    try {
      const parsed = parseQuery(q);
      const terms = extractSearchTerms(parsed);
      const ids = runQuery(ctrl.tables, q, { index: ctrl.index }).filter((i) => ctrl.index.isLive(i));
      const groups = parsed.group ? groupResults(ctrl.tables, parsed, ids, { index: ctrl.index }) : null;
      // group:tag can list a node in several groups: step through it once, in group order
      const order = groups ? [...new Set(groups.flatMap((g) => g.ids))] : ids;
      return { ids: order, groups, terms, error: null };
    } catch (err) {
      return { ids: [], groups: null, terms: [], error: (err as Error).message };
    }
  });
  type Row = {
    id: number;
    name: string;
    nameParts: TextPart[];
    parent: string;
    hasNotes: boolean;
    first: boolean;
    snippet: { source: string; parts: TextPart[] } | null;
  };
  /** Sections to show: one per group, or a single unlabelled one. */
  let sections = $derived.by(() => {
    void ctrl.rev;
    const withNotes = new Set(ctrl.tables.node.filter((n) => n.notes && n.notes.trim() !== '').map((n) => n.id));
    const terms = result.terms;
    const nameNeedles = terms.filter((t) => t.scope === 'any').map((t) => t.needle);
    const seen = new Set<number>();
    const row = (id: number): Row => {
      const first = !seen.has(id);
      seen.add(id);
      const e = ctrl.index.get(id)!;
      const parent = e.parent_id !== null && ctrl.index.isLive(e.parent_id) ? ctrl.index.path(e.parent_id, ' / ') : '';
      const nameParts =
        nameNeedles.length > 0
          ? splitHighlightParts(e.name, findHighlightSpans(e.name, nameNeedles))
          : [{ text: e.name, hit: false }];
      const snip = terms.length > 0 ? matchSnippet(ctrl.tables, id, terms, 140) : null;
      return {
        id,
        name: e.name,
        nameParts,
        parent,
        hasNotes: withNotes.has(id),
        first,
        snippet: snip ? { source: snip.source, parts: splitHighlightParts(snip.text, snip.spans) } : null,
      };
    };
    const groups = result.groups ?? [{ label: '', keys: [], ids: result.ids }];
    return groups.map((g) => ({ label: g.label, rows: g.ids.map(row) }));
  });

  let cursor = $state<number | null>(null);
  /** The query text is hidden until the user asks for it. */
  let showQuery = $state(false);
  /** Full-screen notes editor (DbShell, URL node/ID/edit): ◀ ▶ step through these results. */
  function openNotes(id: number) {
    cursor = id;
    ctrl.openNotes(id, { order: () => result.ids, onClose: (last) => moveCursor(last) });
  }

  function plain(e: MouseEvent): boolean {
    if (e.button !== 0 || e.metaKey || e.ctrlKey || e.shiftKey || e.altKey) return false; // new tab
    e.preventDefault();
    return true;
  }

  async function togglePin() {
    if (!saved) return;
    const on = !saved.pinned;
    await ctrl.run(() => ctrl.client.setSearchPinned(saved!.id, on), ['search.pinned', on ? `pinned '${saved!.name}'` : `unpinned '${saved!.name}'`]);
  }

  async function saveQuery() {
    const name = prompt('Name for this saved search:')?.trim();
    if (!name) return;
    const r = await ctrl.run(() => ctrl.client.saveSearch(name, '?' + q), ['search.saved', `saved search '${name}'`]);
    if (r) onSaved(ctrl.resolveId('saved_search', r.id));
  }

  function selectAll() {
    ctrl.replaceSelection(result.ids, ['selection.from_search', `selected ${result.ids.length} node(s)`]);
  }

  function moveCursor(id: number) {
    cursor = id;
    void tick().then(() => document.getElementById(`result-${id}`)?.scrollIntoView({ block: 'nearest' }));
  }

  function handleKeydown(e: KeyboardEvent) {
    if (e.ctrlKey || e.metaKey || e.altKey) return;
    if (document.querySelector('[data-tn-modal]')) return;
    const t = e.target as HTMLElement | null;
    if (t && (t.tagName === 'INPUT' || t.tagName === 'TEXTAREA' || t.tagName === 'SELECT' || t.isContentEditable)) return;
    const ids = result.ids;
    if (ids.length === 0) return;
    const i = cursor === null ? -1 : ids.indexOf(cursor);
    if (e.key === 'ArrowDown' || e.key === 'j') moveCursor(ids[Math.min(ids.length - 1, i + 1)]);
    else if (e.key === 'ArrowUp' || e.key === 'k') moveCursor(ids[Math.max(0, i - 1)]);
    else if (e.key === 'Enter' && cursor !== null && !t?.closest('a, button')) onOpenNode(cursor);
    else if (e.key === 'e' && cursor !== null) openNotes(cursor);
    else return;
    e.preventDefault();
  }

  onMount(() => document.addEventListener('keydown', handleKeydown));
  onDestroy(() => document.removeEventListener('keydown', handleKeydown));
</script>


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
    {#if q}
      <button
        type="button"
        class="btn btn-xs btn-ghost btn-square {showQuery ? 'btn-active' : 'opacity-60'}"
        onclick={() => { showQuery = !showQuery; }}
        title={showQuery ? 'Hide the search query' : 'Show the search query'}
        aria-label={showQuery ? 'Hide query' : 'Show query'}
        aria-pressed={showQuery}
        data-toggle-query
      ><Icons name="search_query" /></button>
    {/if}
    <span class="badge badge-ghost" data-search-count>{result.ids.length} match{result.ids.length === 1 ? '' : 'es'}</span>
    {#if result.groups}<span class="badge badge-ghost" data-search-group-count>{result.groups.length} group{result.groups.length === 1 ? '' : 's'}</span>{/if}
    <div class="ml-auto flex items-center gap-1">
      <button type="button" class="btn btn-sm btn-ghost" onclick={() => onFilterTree(q)} disabled={!q}>Filter tree</button>
      <button type="button" class="btn btn-sm btn-ghost" onclick={selectAll} disabled={result.ids.length === 0}>Select all</button>
      {#if !saved && q && !ctrl.readonly}
        <button type="button" class="btn btn-sm btn-ghost" onclick={() => void saveQuery()} data-save-search>Save</button>
      {/if}
      <button type="button" class="btn btn-sm btn-ghost" onclick={onHome}>← Tree</button>
    </div>
  </div>
  {#if q && showQuery}<code class="text-xs opacity-60 bg-neutral-900 px-1.5 py-0.5 rounded whitespace-pre-wrap self-start" data-search-query>?{q}</code>{/if}

  {#if result.error}
    <p class="text-error text-sm">{result.error}</p>
  {:else if result.ids.length === 0}
    <p class="opacity-60 text-sm">No matches.</p>
  {:else}
    {#each sections as sec, gi (gi)}
      <section class="flex flex-col" data-search-group={sec.label || null}>
        {#if sec.label}
          <h3 class="flex items-baseline gap-2 font-semibold text-sm mt-2 pb-0.5 border-b border-neutral-800" data-search-group-label>
            <span class="min-w-0 break-words">{sec.label}</span>
            <span class="text-xs opacity-50 font-normal shrink-0">{sec.rows.length}</span>
          </h3>
        {/if}
        <ul class="flex flex-col text-sm" data-search-results>
          {#each sec.rows as r (r.id)}
            <li
              id={r.first ? `result-${r.id}` : undefined}
              class="block rounded px-1 py-0.5 break-words {cursor === r.id ? 'bg-primary/30' : 'hover:bg-neutral-900'}"
              data-result={r.id}
            >
              <a
                href="node/{r.id}"
                class="link link-hover font-medium"
                onclick={(e) => { if (plain(e)) onOpenNode(r.id); }}
              >{#each r.nameParts as p, pi (pi)}{#if p.hit}<mark class="bg-warning/30 text-warning rounded-sm px-0.5">{p.text}</mark>{:else}{p.text}{/if}{/each}</a>
              <a
                href="node/{r.id}/edit"
                class="btn btn-xs btn-ghost btn-square h-5 w-5 min-h-0 align-top mx-1 {r.hasNotes ? 'text-white opacity-100' : 'opacity-25 hover:opacity-70'}"
                title={r.hasNotes ? 'Edit notes (full screen; ◀ ▶ step through these results)' : 'Add notes (full screen)'}
                aria-label="Edit notes"
                onclick={(e) => { if (plain(e)) openNotes(r.id); }}
              ><Icons name="notes" /></a>
              {#if r.parent}<span class="text-xs opacity-50" data-result-parent>{r.parent}</span>{/if}
              {#if r.snippet}
                <div class="text-xs opacity-70 pl-1 mt-0.5 break-words" data-result-snippet>
                  {#if r.snippet.source !== 'notes'}<span class="text-info/80 font-mono mr-1">{r.snippet.source}:</span>{/if}{#each r.snippet.parts as p, pi (pi)}{#if p.hit}<mark class="bg-warning/30 text-warning rounded-sm px-0.5">{p.text}</mark>{:else}{p.text}{/if}{/each}
                </div>
              {/if}
            </li>
          {/each}
        </ul>
      </section>
    {/each}
  {/if}
</div>
