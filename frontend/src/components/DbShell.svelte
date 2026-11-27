<script lang="ts">
  import { onDestroy, onMount, tick, untrack } from 'svelte';
  import { DbController } from '../lib/controller.svelte';
  import { fuzzySearchNodes } from '../lib/domain/fuzzy';
  import * as ops from '../lib/domain/ops';
  import { QUERY_HELP_LINES, QueryError, runQuery } from '../lib/domain/query';
  import { getOfflineOptIns, getOfflineOptInSync, hasOutboxSync } from '../lib/idb';
  import { remapUrlPath } from '../lib/lww';
  import BookmarksView from './BookmarksView.svelte';
  import GoneView from './GoneView.svelte';
  import HistoryView from './HistoryView.svelte';
  import Icons from './Icons.svelte';
  import NodeDetails from './NodeDetails.svelte';
  import SheetView from './SheetView.svelte';
  import SnapshotsView from './SnapshotsView.svelte';
  import TagsView from './TagsView.svelte';
  import TrashView from './TrashView.svelte';
  import TreeView from './TreeView.svelte';
  import TypesView from './TypesView.svelte';

  const MAX_RESULTS = 200;

  interface Props {
    rootPrefix: string; // e.g. "" or "/treenode_web"
    dbBase: string; // e.g. "" (single), "/work", "/treenode_web/work", "/local/abc"
    dbKey: string; // e.g. "single", "mount:work", "local:abc"
    kind: 'server' | 'local';
    initialTitle?: string;
    initialReadonly?: boolean;
    onGoMounts: () => void;
  }

  let {
    rootPrefix,
    dbBase,
    dbKey,
    kind,
    initialTitle = 'treenode',
    initialReadonly = false,
    onGoMounts,
  }: Props = $props();

  type ViewState =
    | { kind: 'home' }
    | { kind: 'node'; id: number }
    | { kind: 'sheet'; nid: number; did: number }
    | { kind: 'trash' }
    | { kind: 'bookmarks' }
    | { kind: 'tags'; q: string }
    | { kind: 'types' }
    | { kind: 'snapshots' }
    | { kind: 'history' };

  let ctrl = $state<DbController | null>(null);
  let view = $state<ViewState>({ kind: 'home' });
  let showLoadingText = $state(false);
  let showPendingBadge = $state(false);
  let pendingTimer: ReturnType<typeof setTimeout> | null = null;
  let loadingTimer: ReturnType<typeof setTimeout> | null = null;
  let searchQuery = $state('');
  let searchOpen = $state(false);
  let saveSearchName = $state('');
  let searchInputEl = $state<HTMLInputElement | null>(null);
  let searchResultsEl = $state<HTMLDivElement | null>(null);

  function cleanBase(): string {
    return dbBase.replace(/\/+$/, '');
  }

  function parseLocation(): void {
    const pathname = window.location.pathname;
    const base = cleanBase();
    let rel = pathname;
    if (base && pathname.startsWith(base)) {
      rel = pathname.slice(base.length);
    }
    rel = rel.replace(/^\/+/, '').replace(/\/+$/, '');
    const qp = new URLSearchParams(window.location.search);

    if (ctrl) {
      if (qp.get('unhoist') || qp.get('hoist') === '0') {
        ctrl.hoist = null;
      } else if (qp.has('hoist') && /^-?\d+$/.test(qp.get('hoist')!)) {
        const hid = Number(qp.get('hoist')!);
        if (ctrl.index.isLive(hid)) {
          ctrl.hoist = hid;
          ctrl.ensureExpanded([hid]);
          ctrl.current = hid;
          const nextSel = new Set(ctrl.selection);
          nextSel.delete(hid);
          ctrl.selection = nextSel;
        } else {
          ctrl.hoist = null;
        }
      } else if (rel === '' || rel === 'home' || rel === 'welcome') {
        ctrl.hoist = null;
      }

      if (qp.has('wrap')) {
        const wv = (qp.get('wrap') || '').toLowerCase();
        ctrl.wrap = ['1', 'true', 'yes', 'on'].includes(wv);
      } else if (rel === '' || rel === 'home' || rel === 'welcome') {
        ctrl.wrap = false;
      }

      if (qp.has('reveal') && /^-?\d+$/.test(qp.get('reveal')!)) {
        const rid = Number(qp.get('reveal')!);
        if (ctrl.index.isLive(rid)) {
          ctrl.current = rid;
          ctrl.ensureExpanded(ctrl.index.ancestors(rid));
          if (ctrl.hoist !== null && rid !== ctrl.hoist && !ctrl.index.ancestors(rid).includes(ctrl.hoist)) {
            ctrl.hoist = null;
          }
        }
      }
    }

    if (rel === '' && qp.has('node') && /^-?\d+$/.test(qp.get('node')!)) {
      const nid = Number(qp.get('node')!);
      if (ctrl) ctrl.ensureExpanded(ctrl.index.ancestors(nid));
      view = { kind: 'node', id: nid };
      return;
    }

    const sheetMatch = /^node\/(-?\d+)\/sheet\/(-?\d+)$/.exec(rel);
    if (sheetMatch) {
      view = { kind: 'sheet', nid: Number(sheetMatch[1]), did: Number(sheetMatch[2]) };
      return;
    }
    const nodeMatch = /^node\/(-?\d+)$/.exec(rel);
    if (nodeMatch) {
      view = { kind: 'node', id: Number(nodeMatch[1]) };
      return;
    }
    if (rel === 'trash') { view = { kind: 'trash' }; return; }
    if (rel === 'bookmarks') { view = { kind: 'bookmarks' }; return; }
    if (rel === 'tags') { view = { kind: 'tags', q: qp.get('q') ?? '' }; return; }
    if (rel === 'types') { view = { kind: 'types' }; return; }
    if (rel === 'snapshots') { view = { kind: 'snapshots' }; return; }
    if (rel === 'history') { view = { kind: 'history' }; return; }
    view = { kind: 'home' };
  }

  function homeQueryString(): string {
    if (!ctrl) return '';
    const params: string[] = [];
    if (ctrl.hoist !== null && ctrl.index.isLive(ctrl.hoist)) {
      params.push(`hoist=${ctrl.hoist}`);
    }
    if (ctrl.wrap) {
      params.push('wrap=1');
    }
    return params.join('&');
  }

  function buildHomeUrl(keepRoot = false): string {
    const base = cleanBase();
    let path = `${base}/home`;
    if (keepRoot) {
      const cur = window.location.pathname;
      if (cur === `${base}/` || cur === (base || '/')) {
        path = `${base}/`;
      }
    }
    const q = homeQueryString();
    return q ? `${path}?${q}` : path;
  }

  function pushUrl(url: string) {
    if (window.location.pathname + window.location.search !== url) {
      window.history.pushState(null, '', url);
    }
  }

  function replaceUrl(url: string) {
    if (window.location.pathname + window.location.search !== url) {
      window.history.replaceState(null, '', url);
    }
  }

  function goHome(scrollToCurrent = true) {
    const wasTree = view.kind === 'home';
    view = { kind: 'home' };
    pushUrl(buildHomeUrl(false));
    if (ctrl && !wasTree && scrollToCurrent) {
      ctrl.shouldScrollCurrentIntoView = true;
    }
  }

  function goNode(id: number, revealAncestors = false) {
    if (ctrl && revealAncestors && ctrl.index.isLive(id)) {
      ctrl.ensureExpanded(ctrl.index.ancestors(id));
    }
    view = { kind: 'node', id };
    pushUrl(`${cleanBase()}/node/${id}`);
  }

  function goSheet(nid: number, did: number) {
    view = { kind: 'sheet', nid, did };
    pushUrl(`${cleanBase()}/node/${nid}/sheet/${did}`);
  }

  function goRevealInTree(id: number) {
    if (ctrl && ctrl.index.isLive(id)) {
      ctrl.current = id;
      ctrl.ensureExpanded(ctrl.index.ancestors(id));
      if (ctrl.hoist !== null && id !== ctrl.hoist && !ctrl.index.ancestors(id).includes(ctrl.hoist)) {
        ctrl.hoist = null;
      }
      ctrl.shouldScrollCurrentIntoView = true;
    }
    view = { kind: 'home' };
    pushUrl(buildHomeUrl(false));
  }

  function goHoist(id: number | null) {
    if (!ctrl) return;
    if (id === null) {
      ctrl.hoist = null;
    } else if (ctrl.index.isLive(id)) {
      ctrl.hoist = id;
      ctrl.ensureExpanded([id]);
      ctrl.current = id;
      const next = new Set(ctrl.selection);
      next.delete(id);
      ctrl.selection = next;
    }
    view = { kind: 'home' };
    pushUrl(buildHomeUrl(false));
  }

  function toggleWrap() {
    if (!ctrl) return;
    ctrl.wrap = !ctrl.wrap;
    replaceUrl(buildHomeUrl(true));
  }

  function goView(kindName: 'trash' | 'bookmarks' | 'tags' | 'types' | 'snapshots' | 'history') {
    if (kindName === 'tags') {
      view = { kind: 'tags', q: '' };
    } else {
      view = { kind: kindName };
    }
    pushUrl(`${cleanBase()}/${kindName}`);
  }

  function handleTagsQueryChange(q: string) {
    const trimmed = q.trim();
    if (view.kind === 'tags') {
      view = { kind: 'tags', q };
    }
    const base = `${cleanBase()}/tags`;
    replaceUrl(trimmed ? `${base}?q=${encodeURIComponent(trimmed)}` : base);
  }

  // ---- Search ---------------------------------------------------------------

  let searchResults = $derived.by(() => {
    if (!ctrl || !searchOpen) return { hits: [] as { id: number; name: string; path: string }[], total: 0, error: null as string | null, isQuery: false, queryBody: '' };
    const q = searchQuery.trim();
    if (!q) return { hits: [], total: 0, error: null, isQuery: false, queryBody: '' };
    const idx = ctrl.index;
    let error: string | null = null;
    let ids: number[] = [];
    if (q.startsWith('?')) {
      try {
        ids = runQuery(ctrl.tables, q.slice(1), { index: idx });
      } catch (e) {
        error = e instanceof QueryError ? e.message : (e as Error).message;
      }
    } else {
      ids = fuzzySearchNodes(idx, q);
    }
    const queryBody = q.startsWith('?') ? q.slice(1).trim() : '';
    return {
      hits: ids.slice(0, MAX_RESULTS).map((i) => ({ id: i, name: idx.get(i)!.name, path: idx.path(i) })),
      total: ids.length,
      error,
      isQuery: q.startsWith('?') && Boolean(queryBody),
      queryBody,
    };
  });

  function alignSearchResults() {
    const sr = searchResultsEl;
    const inp = searchInputEl;
    const nav = document.querySelector('.tn-navbar');
    if (!sr || !inp) return;
    const r = inp.getBoundingClientRect();
    if (window.innerWidth >= 640 && r.width >= 260 && (!nav || nav.scrollWidth <= nav.clientWidth + 1)) {
      sr.style.left = `${r.left}px`;
      sr.style.right = 'auto';
      sr.style.width = `${r.width}px`;
    } else {
      sr.style.left = '';
      sr.style.right = '';
      sr.style.width = '';
    }
  }

  let suppressNextGlobalClick = false;

  function triggerSearchQuery(q: string) {
    suppressNextGlobalClick = true;
    searchQuery = q;
    searchOpen = true;
    void tick().then(() => {
      suppressNextGlobalClick = false;
      alignSearchResults();
      searchInputEl?.focus();
    });
  }

  async function handleSaveSearchFromDropdown(e: SubmitEvent) {
    e.preventDefault();
    if (!ctrl) return;
    const name = saveSearchName.trim();
    const query = searchResults.queryBody;
    const res = await ctrl.mutate(
      `Save search '${name}'`,
      (ctx) => {
        const r = ops.saveSearch(ctx, name, query);
        return { result: r, syncType: 'saved_search.save', payload: { temp_id: r.id, name, query } };
      },
      '',
    );
    if (res) {
      saveSearchName = '';
      ctrl.showToast(`saved search '${name}' (${res.hits.length} match(es))`);
    }
  }

  // ---- Lifecycle ------------------------------------------------------------

  function handleGlobalClick(e: MouseEvent) {
    if (suppressNextGlobalClick) {
      suppressNextGlobalClick = false;
      return;
    }
    const target = e.target as HTMLElement | null;
    if (target && !target.closest('#search-results') && !target.closest('#search')) {
      searchOpen = false;
    }
  }

  function handlePopState() {
    const wasTree = view.kind === 'home';
    parseLocation();
    if (ctrl && !wasTree && view.kind === 'home') {
      ctrl.shouldScrollCurrentIntoView = true;
    }
  }

  function createController(mode: 'online' | 'synced' | 'local'): DbController {
    return new DbController({
      dbKey,
      mode,
      apiBase: cleanBase(),
      title: initialTitle,
      readonly: initialReadonly,
      onRemap: (idMap) => {
        const curUrl = window.location.pathname + window.location.search;
        const nextUrl = remapUrlPath(curUrl, idMap);
        if (nextUrl !== curUrl) {
          window.history.replaceState(null, '', nextUrl);
          if (view.kind === 'node' && idMap.node?.[String(view.id)] !== undefined) {
            view = { kind: 'node', id: idMap.node[String(view.id)] };
          } else if (view.kind === 'sheet') {
            const nextNid = idMap.node?.[String(view.nid)] ?? view.nid;
            const nextDid = idMap.field_def?.[String(view.did)] ?? view.did;
            if (nextNid !== view.nid || nextDid !== view.did) {
              view = { kind: 'sheet', nid: nextNid, did: nextDid };
            }
          }
        }
      },
    });
  }

  function consumeInlineBootstrap() {
    if (typeof document === 'undefined' || kind !== 'server') return null;
    const el = document.getElementById('tn-bootstrap');
    if (!el) return null;
    const raw = el.textContent || '';
    el.remove();
    if (!raw) return null;
    try {
      const snap = JSON.parse(raw);
      if (!snap || snap.db_key !== dbKey || !snap.tables) return null;
      return snap;
    } catch {
      return null;
    }
  }

  // Synchronous Frame-1 hydration from server-inlined snapshot (eliminates blank-tree flash on reload!)
  untrack(() => {
    const snap = consumeInlineBootstrap();
    const isOnline = typeof navigator === 'undefined' || navigator.onLine !== false;
    if (snap && isOnline && !hasOutboxSync(dbKey)) {
      const syncMode = getOfflineOptInSync(dbKey) ? 'synced' : 'online';
      const c = createController(syncMode);
      c.bootstrap(snap);
      ctrl = c;
      parseLocation();
    } else {
      parseLocation();
    }
  });

  onMount(() => {
    window.addEventListener('popstate', handlePopState);
    window.addEventListener('resize', alignSearchResults);
    document.addEventListener('click', handleGlobalClick);

    if (!ctrl || !ctrl.ready) {
      // Only show "Loading…" if async init takes >250ms (e.g. offline/SPA nav)
      loadingTimer = setTimeout(() => {
        if (!ctrl || !ctrl.ready) showLoadingText = true;
      }, 250);
    }

    void (async () => {
      const optIns = await getOfflineOptIns();
      const mode: 'online' | 'synced' | 'local' =
        kind === 'local' ? 'local' : optIns[dbKey] ? 'synced' : 'online';
      if (ctrl && ctrl.engine.mode === mode) {
        await ctrl.init();
      } else {
        const c = createController(mode);
        if (ctrl && ctrl.ready) {
          // Preserve already-rendered tables while switching mode (e.g. IDB opt-in discovered)
          c.engine.tables = ctrl.engine.tables;
          c.engine.lww = ctrl.engine.lww;
          c.engine.meta = ctrl.engine.meta;
          c.engine.index.rebuild(c.engine.tables.node);
          c.expanded = ctrl.expanded;
          c.ready = true;
        }
        ctrl?.destroy();
        ctrl = c;
        await c.init();
        parseLocation();
      }
      showLoadingText = false;
      if (loadingTimer) {
        clearTimeout(loadingTimer);
        loadingTimer = null;
      }
    })();
  });

  onDestroy(() => {
    window.removeEventListener('popstate', handlePopState);
    window.removeEventListener('resize', alignSearchResults);
    document.removeEventListener('click', handleGlobalClick);
    if (pendingTimer) clearTimeout(pendingTimer);
    if (loadingTimer) clearTimeout(loadingTimer);
    ctrl?.destroy();
  });

  // Debounce the blue "syncing" badge by 600ms so fast online edits never flicker the navbar
  $effect(() => {
    const isPendingOnline = Boolean(ctrl && ctrl.status !== 'offline' && ctrl.pendingCount > 0);
    if (!isPendingOnline) {
      if (pendingTimer) {
        clearTimeout(pendingTimer);
        pendingTimer = null;
      }
      showPendingBadge = false;
    } else if (!showPendingBadge && !pendingTimer) {
      pendingTimer = setTimeout(() => {
        pendingTimer = null;
        if (ctrl && ctrl.status !== 'offline' && ctrl.pendingCount > 0) {
          showPendingBadge = true;
        }
      }, 600);
    }
  });

  // Redirect cleanly if a mounted DB was removed on the server
  $effect(() => {
    if (ctrl?.unmounted && kind === 'server') {
      window.location.reload();
    }
  });
</script>

<header class="sticky top-0 z-30 bg-neutral-950 border-b border-neutral-800 relative">
  <div class="navbar tn-navbar gap-1 px-2 min-h-0 h-14">
    <a
      class="btn btn-sm btn-ghost btn-square shrink-0"
      href="{rootPrefix.replace(/\/+$/, '')}/"
      title="All databases"
      aria-label="All databases"
      onclick={(e) => {
        if (!e.metaKey && !e.ctrlKey && !e.shiftKey) {
          e.preventDefault();
          onGoMounts();
        }
      }}
    ><Icons name="databases" /></a>

    <button
      type="button"
      class="btn btn-sm btn-ghost normal-case font-normal opacity-80 px-2 max-w-[10rem] sm:max-w-xs shrink-0"
      onclick={() => goHome(true)}
      title="Back to the tree"
      aria-label="Tree"
    ><span class="truncate">{ctrl ? ctrl.title : initialTitle}{#if ctrl ? ctrl.readonly : initialReadonly} · read-only{/if}</span></button>

    <div class="flex-1 min-w-[8rem]">
      <input
        bind:this={searchInputEl}
        id="search"
        type="search"
        name="q"
        bind:value={searchQuery}
        oninput={() => { searchOpen = true; alignSearchResults(); }}
        onfocus={() => { if (searchQuery.trim()) { searchOpen = true; alignSearchResults(); } }}
        onkeydown={(e) => { if (e.key === 'Escape') { searchOpen = false; (e.currentTarget as HTMLInputElement).blur(); } }}
        placeholder="Fuzzy search names/paths…  (start with ? for query: ?#tag completed=false (a OR b))"
        class="input input-sm input-bordered w-full bg-black"
        autocomplete="off"
        aria-label="search"
      />
    </div>

    {#if ctrl && ctrl.status === 'offline'}
      <span class="badge badge-warning badge-xs shrink-0" title="Offline — edits queued locally" data-sync-status="offline">
        offline{#if ctrl.pendingCount > 0} ({ctrl.pendingCount}){/if}
      </span>
    {:else if ctrl && showPendingBadge && ctrl.pendingCount > 0}
      <span class="badge badge-info badge-xs shrink-0" title="Syncing {ctrl.pendingCount} pending change(s) to server" data-sync-status="pending">
        syncing {ctrl.pendingCount}
      </span>
    {:else if ctrl && ctrl.status === 'local'}
      <span class="badge badge-ghost badge-xs shrink-0" title="Local browser-only database" data-sync-status="local">local</span>
    {/if}

    <button type="button" class="btn btn-sm btn-ghost btn-square shrink-0" onclick={() => ctrl?.undo()} title="Undo your last action" aria-label="Undo"><Icons name="undo" /></button>
    <button type="button" class="btn btn-sm btn-ghost btn-square shrink-0" onclick={() => ctrl?.redo()} title="Redo" aria-label="Redo"><Icons name="redo" /></button>
    <button type="button" class="btn btn-sm btn-ghost btn-square shrink-0" onclick={() => goView('trash')} title="Trash" aria-label="Trash"><Icons name="trash" /></button>
    <button type="button" class="btn btn-sm btn-ghost btn-square shrink-0" onclick={() => goView('bookmarks')} title="Bookmarks & saved searches" aria-label="Bookmarks"><Icons name="bookmark" /></button>
    <button type="button" class="btn btn-sm btn-ghost btn-square shrink-0" onclick={() => goView('tags')} title="Tags" aria-label="Tags"><Icons name="tag" /></button>
    <button type="button" class="btn btn-sm btn-ghost btn-square shrink-0" onclick={() => goView('types')} title="Types" aria-label="Types"><Icons name="types" /></button>
    <button type="button" class="btn btn-sm btn-ghost btn-square shrink-0" onclick={() => goView('snapshots')} title="Database snapshots" aria-label="Snapshots"><Icons name="snapshots" /></button>
    <button type="button" class="btn btn-sm btn-ghost btn-square shrink-0" onclick={() => goView('history')} title="Your history" aria-label="History"><Icons name="history" /></button>
  </div>

  <div bind:this={searchResultsEl} id="search-results" class="absolute top-full left-1 right-1 z-50">
    {#if searchOpen && searchQuery.trim()}
      <div class="tn-search-results bg-neutral-950 border border-neutral-700 rounded-box shadow-xl mt-1 overflow-y-auto">
        {#if searchResults.error}
          <div class="p-2 text-error text-sm">{searchResults.error}</div>
        {/if}
        <ul class="menu menu-sm">
          {#each searchResults.hits as h (h.id)}
            <li>
              <a
                class="tn-search-hit"
                href="node/{h.id}"
                onclick={(e) => {
                  e.preventDefault();
                  searchOpen = false;
                  goNode(h.id, true);
                }}
              >
                <span>{h.name}</span>
                <span class="opacity-50 text-xs">{h.path}</span>
              </a>
            </li>
          {:else}
            {#if !searchResults.error}
              <li class="disabled"><span>no matches</span></li>
            {/if}
          {/each}
        </ul>
        {#if searchResults.total > searchResults.hits.length}
          <div class="text-xs opacity-60 p-2">{searchResults.total} matches; showing {searchResults.hits.length}</div>
        {/if}
        {#if searchResults.isQuery && !searchResults.error && ctrl && !ctrl.readonly}
          <form class="flex gap-1 items-center p-2 border-t border-neutral-800" onsubmit={handleSaveSearchFromDropdown}>
            <input
              bind:value={saveSearchName}
              name="name"
              required
              class="input input-xs input-bordered bg-black flex-1"
              placeholder="Save this query as…"
              aria-label="Save query name"
            />
            <button class="btn btn-xs">Save search</button>
          </form>
        {/if}
        {#if searchQuery.trim().startsWith('?')}
          <details class="text-xs px-2 py-1.5 border-t border-neutral-800 opacity-80">
            <summary class="cursor-pointer opacity-70 hover:opacity-100 select-none">Query syntax help</summary>
            <div class="mt-1.5 flex flex-col gap-1">
              {#each QUERY_HELP_LINES as [syntax, desc] (syntax)}
                <div class="flex flex-wrap gap-x-2">
                  <code class="font-mono text-info shrink-0">{syntax}</code>
                  <span class="opacity-70">{desc}</span>
                </div>
              {/each}
            </div>
          </details>
        {/if}
      </div>
    {/if}
  </div>
</header>

<main class="p-3 max-w-6xl mx-auto">
  <div id="panel">
    {#if !ctrl || !ctrl.ready}
      {#if showLoadingText}
        <p class="opacity-60 p-2 text-sm">Loading…</p>
      {/if}
    {:else if view.kind === 'home'}
      <TreeView
        {ctrl}
        onOpenNode={(id) => goNode(id)}
        onOpenSheet={(nid, did) => goSheet(nid, did)}
        onHoist={goHoist}
        onToggleWrap={toggleWrap}
      />
    {:else if view.kind === 'node'}
      <NodeDetails
        {ctrl}
        nodeId={view.id}
        onOpenNode={(id) => goNode(id)}
        onOpenSheet={(nid, did) => goSheet(nid, did)}
        onHome={() => goHome(true)}
        onRevealInTree={goRevealInTree}
        onHoist={goHoist}
      />
    {:else if view.kind === 'sheet'}
      <SheetView
        {ctrl}
        nodeId={view.nid}
        defId={view.did}
        onHome={() => goHome(true)}
        onOpenNode={(id) => goNode(id)}
      />
    {:else if view.kind === 'trash'}
      <TrashView {ctrl} />
    {:else if view.kind === 'bookmarks'}
      <BookmarksView
        {ctrl}
        onOpenNode={(id, rev) => goNode(id, rev)}
        onRevealInTree={goRevealInTree}
        onHoist={goHoist}
        onSearchQuery={triggerSearchQuery}
      />
    {:else if view.kind === 'tags'}
      <TagsView
        {ctrl}
        initialQuery={view.q}
        onQueryChange={handleTagsQueryChange}
        onSearchQuery={triggerSearchQuery}
      />
    {:else if view.kind === 'types'}
      <TypesView {ctrl} onSearchQuery={triggerSearchQuery} />
    {:else if view.kind === 'history'}
      <HistoryView {ctrl} />
    {:else if view.kind === 'snapshots'}
      <SnapshotsView {ctrl} onHome={() => goHome(true)} />
    {:else}
      <GoneView onHome={() => goHome(true)} />
    {/if}
  </div>
</main>

<div id="toast" class="toast toast-top toast-end z-50 mt-14 pointer-events-none">
  {#if ctrl && ctrl.toastMsg}
    <div role="alert" class="alert {ctrl.toastError ? 'alert-error' : 'alert-success'} py-2 text-sm shadow-lg">
      <span>{ctrl.toastMsg}</span>
    </div>
  {/if}
</div>
