<script lang="ts">
  import { headingFromUrl } from '../lib/mdlinks';
  import { onDestroy, onMount, tick, untrack } from 'svelte';
  import { DbController, type OpenNotesOpts } from '../lib/controller.svelte';
  import { setDebugController } from '../lib/debug';
  import { fuzzySearchNodes } from '../lib/domain/fuzzy';
  import {
    extractSearchTerms,
    findHighlightSpans,
    matchSnippet,
    parseQuery,
    QUERY_HELP_LINES,
    QueryError,
    runQuery,
    splitHighlightParts,
    stripQueryPrefix,
    type SearchTerm,
    type TextPart,
  } from '../lib/domain/query';
  import {
    applyQuerySuggestion,
    getQuerySuggestions,
    type QuerySuggestion,
  } from '../lib/domain/query_complete';
  import { getOfflineOptIns, getOfflineOptInSync, hasOutboxSync } from '../lib/idb';
  import { remapUrlPath } from '../lib/lww';
  import BookmarksView from './BookmarksView.svelte';
  import GoneView from './GoneView.svelte';
  import HistoryView from './HistoryView.svelte';
  import Icons from './Icons.svelte';
  import NodeDetails from './NodeDetails.svelte';
  import SheetView from './SheetView.svelte';
  import ShortcutsModal from './ShortcutsModal.svelte';
  import SnapshotsView from './SnapshotsView.svelte';
  import TagsView from './TagsView.svelte';
  import ToolsView from './ToolsView.svelte';
  import SettingsView from './SettingsView.svelte';
  import SearchResultsView from './SearchResultsView.svelte';
  import SubtreeNotesView from './SubtreeNotesView.svelte';
  import NotesEditor from './NotesEditor.svelte';
  import { getSettings } from '../lib/settings';
  import TrashView from './TrashView.svelte';
  import TreeView from './TreeView.svelte';
  import TypesView from './TypesView.svelte';
  import VoiceView from './VoiceView.svelte';
  import PlannerView from './PlannerView.svelte';

  const MAX_RESULTS = 200;

  interface Props {
    rootPrefix: string; // e.g. "" or "/treenode_web"
    version?: string;
    dbBase: string; // e.g. "" (single), "/work", "/treenode_web/work", "/local/abc"
    dbKey: string; // e.g. "single", "mount:work", "local:abc"
    kind: 'server' | 'local';
    initialTitle?: string;
    initialReadonly?: boolean;
    onGoMounts: () => void;
  }

  let {
    rootPrefix,
    version = '',
    dbBase,
    dbKey,
    kind,
    initialTitle = 'treenode',
    initialReadonly = false,
    onGoMounts,
  }: Props = $props();

  type ViewState =
    | { kind: 'home' }
    | { kind: 'todos'; path: string; id: number | null }
    | { kind: 'node'; id: number }
    | { kind: 'sheet'; nid: number; did: number }
    | { kind: 'trash' }
    | { kind: 'bookmarks' }
    | { kind: 'tags'; q: string }
    | { kind: 'types' }
    | { kind: 'snapshots' }
    | { kind: 'history' }
    | { kind: 'tools' }
    | { kind: 'settings' }
    | { kind: 'search'; id: number | null; q: string }
    | { kind: 'subtree'; id: number }
    | { kind: 'voice'; name: string | null }
    | { kind: 'planner' };

  let ctrl = $state<DbController | null>(null);
  let view = $state<ViewState>({ kind: 'home' });

  /** Which page is shown: changes when another node's page (or another
   * page) opens, not when a search/tag filter is edited. */
  function pageKey(v: ViewState): string {
    switch (v.kind) {
      case 'node':
      case 'subtree':
        return `${v.kind}:${v.id}`;
      case 'sheet':
        return `sheet:${v.nid}:${v.did}`;
      case 'voice':
        return `voice:${v.name ?? ''}`;
      default:
        return v.kind;
    }
  }
  // svelte-ignore state_referenced_locally
  let shownPage = pageKey(view);
  // A newly opened page starts at the top, not at the tree's scroll position
  // (the tree itself scrolls back to the current node on return; a node page
  // opened at a #heading scrolls there afterwards).
  $effect(() => {
    const key = pageKey(view);
    if (key === shownPage) return;
    shownPage = key;
    if (view.kind !== 'home') window.scrollTo(0, 0);
  });
  let pendingMarkJump = $state(false);
  let markJumpTimer: ReturnType<typeof setTimeout> | null = null;
  let showLoadingText = $state(false);
  let showPendingBadge = $state(false);
  let pendingTimer: ReturnType<typeof setTimeout> | null = null;
  let loadingTimer: ReturnType<typeof setTimeout> | null = null;
  let searchQuery = $state('');
  let searchCursor = $state(0);
  let searchOpen = $state(false);
  let shortcutsOpen = $state(false);
  let savedFocusMode = $state((() => {
    try {
      return typeof sessionStorage !== 'undefined' && sessionStorage.getItem('tn:focus') === '1';
    } catch {
      return false;
    }
  })());
  let focusMode = $derived(view.kind === 'todos' || savedFocusMode);
  let todoMatches = $derived.by(() => {
    if (view.kind !== 'todos' || !ctrl?.ready) return [];
    if (view.id !== null) return ctrl.index.isLive(view.id) ? [view.id] : [];
    return ctrl.index.matchingNamePath(view.path);
  });
  $effect.pre(() => {
    if (view.kind !== 'todos' || !ctrl?.ready) return;
    const id = todoMatches.length === 1 ? todoMatches[0] : null;
    if (ctrl.hoist !== id) {
      ctrl.hoist = id;
      ctrl.current = id;
      if (id !== null) ctrl.ensureExpanded([id]);
    }
  });

  function toggleFocusMode() {
    savedFocusMode = !focusMode;
    if (view.kind === 'todos') goHome(false);
    try {
      if (typeof sessionStorage !== 'undefined') {
        if (savedFocusMode) sessionStorage.setItem('tn:focus', '1');
        else sessionStorage.removeItem('tn:focus');
      }
    } catch {
      // private mode / restricted storage: session-only state still works
    }
  }
  let activeSearchIdx = $state(-1);
  let saveSearchName = $state('');
  let searchInputEl = $state<HTMLInputElement | null>(null);
  let searchResultsEl = $state<HTMLDivElement | null>(null);

  function cleanBase(): string {
    return dbBase.replace(/\/+$/, '');
  }

  function resolveCachedUrl(): boolean {
    if (!ctrl) return false;
    const current = window.location.pathname + window.location.search;
    const next = remapUrlPath(current, ctrl.engine.idMap);
    if (current === next) return false;
    window.history.replaceState(window.history.state, '', next + window.location.hash);
    return true;
  }

  function parseLocation(): void {
    // Back/forward entries may still refer to a node created offline.
    resolveCachedUrl();
    const pathname = window.location.pathname;
    const base = cleanBase();
    let rel = pathname;
    if (base && pathname.startsWith(base)) {
      rel = pathname.slice(base.length);
    }
    rel = rel.replace(/^\/+/, '').replace(/\/+$/, '');
    const qp = new URLSearchParams(window.location.search);

    // Old notes-editor links (home?reveal=ID&notes=1) now go to node/ID/edit
    if ((rel === '' || rel === 'home') && qp.get('notes') === '1' && /^-?\d+$/.test(qp.get('reveal') ?? '')) {
      replaceUrl(notesUrl(Number(qp.get('reveal'))));
      parseLocation();
      return;
    }

    // The full-screen notes editor has its own URL; it covers the current view.
    const editMatch = /^node\/(-?\d+)\/edit$/.exec(rel);
    if (editMatch) {
      if (notesEdit === null) {
        // opened from its URL (new tab, reload, forward): the tree is behind it
        const nid = Number(editMatch[1]);
        notesLastId = nid;
        notesEdit = { id: nid, order: () => ctrl?.visibleOrder() ?? [], pushed: false };
        if (ctrl && ctrl.index.isLive(nid)) {
          ctrl.current = nid;
          ctrl.ensureExpanded(ctrl.index.ancestors(nid));
        }
      }
      return;
    }
    if (notesEdit !== null) {
      // Back button (or any navigation) away from the editor closes it,
      // saving unsaved changes first (a confirm here is unreliable in browsers)
      if (notesDirty) void notesSave?.();
      const closed = notesEdit;
      notesEdit = null;
      notesDirty = false;
      closed.onClose?.(notesLastId);
    }

    if (rel === 'todos') {
      const hoist = qp.get('hoist') ?? '';
      view = { kind: 'todos', path: qp.get('path') ?? '', id: /^-?\d+$/.test(hoist) ? Number(hoist) : null };
      if (ctrl) {
        ctrl.treeFilter = '';
        ctrl.selection = new Set();
      }
      return;
    }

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
        ctrl.wrap = getSettings().wrapByDefault; // Settings page
      }

      if (qp.has('filter')) {
        ctrl.treeFilter = qp.get('filter') ?? '';
      } else if (rel === '' || rel === 'home' || rel === 'welcome') {
        ctrl.treeFilter = '';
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
    const subtreeMatch = /^node\/(-?\d+)\/notes$/.exec(rel);
    if (subtreeMatch) {
      view = { kind: 'subtree', id: Number(subtreeMatch[1]) };
      return;
    }
    const nodeMatch = /^node\/(-?\d+)$/.exec(rel);
    if (nodeMatch) {
      view = { kind: 'node', id: Number(nodeMatch[1]) };
      // node/ID#heading (a copied heading link): open at that heading
      const heading = headingFromUrl();
      if (heading && ctrl) ctrl.pendingScrollHeading = heading;
      return;
    }
    if (rel === 'trash') { view = { kind: 'trash' }; return; }
    if (rel === 'bookmarks') { view = { kind: 'bookmarks' }; return; }
    if (rel === 'tags') { view = { kind: 'tags', q: qp.get('q') ?? '' }; return; }
    if (rel === 'types') { view = { kind: 'types' }; return; }
    if (rel === 'snapshots') { view = { kind: 'snapshots' }; return; }
    if (rel === 'history') { view = { kind: 'history' }; return; }
    if (rel === 'tools') { view = { kind: 'tools' }; return; }
    if (rel === 'settings') { view = { kind: 'settings' }; return; }
    if (rel === 'planner') { view = { kind: 'planner' }; return; }
    if (rel === 'voice') { view = { kind: 'voice', name: null }; return; }
    const voiceMatch = /^voice\/(.+)$/.exec(rel);
    if (voiceMatch) {
      let decoded = voiceMatch[1];
      try {
        decoded = decodeURIComponent(decoded);
      } catch {
        // leave raw if malformed percent-encoding
      }
      view = { kind: 'voice', name: decoded };
      return;
    }
    if (rel === 'search') {
      const sid = qp.get('id');
      view = { kind: 'search', id: sid && /^-?\d+$/.test(sid) ? Number(sid) : null, q: qp.get('q') ?? '' };
      return;
    }
    view = { kind: 'home' };
  }

  function homeQueryString(): string {
    if (!ctrl) return '';
    const params: string[] = [];
    if (ctrl.hoist !== null && ctrl.index.isLive(ctrl.hoist)) {
      params.push(`hoist=${ctrl.hoist}`);
    }
    // only when it differs from the user's default (Settings page)
    if (ctrl.wrap !== getSettings().wrapByDefault) {
      params.push(`wrap=${ctrl.wrap ? 1 : 0}`);
    }
    const cleanFilter = stripQueryPrefix(ctrl.treeFilter);
    if (cleanFilter) {
      params.push(`filter=${encodeURIComponent(cleanFilter)}`);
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

  function goTreeRoot() {
    if (ctrl) {
      ctrl.hoist = null;
      ctrl.treeFilter = '';
    }
    const wasTree = view.kind === 'home';
    view = { kind: 'home' };
    pushUrl(buildHomeUrl(false));
    if (wasTree) {
      window.scrollTo(0, 0);
    } else if (ctrl) {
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

  /** Subtree notes: summary + one-document editor of a node and its descendants. */
  function goSubtreeNotes(id: number) {
    view = { kind: 'subtree', id };
    pushUrl(`${cleanBase()}/node/${id}/notes`);
  }

  // ---- Full-screen notes editor (URL node/ID/edit) ---------------------------

  type NotesEditState = { id: number; order: () => number[]; onClose?: (lastId: number) => void; pushed: boolean };
  let notesEdit = $state<NotesEditState | null>(null);
  let notesLastId = 0; // the node whose notes are open (◀ ▶ change it)
  let notesDirty = false;
  let notesSave: (() => Promise<boolean>) | null = null; // the open editor's save

  function notesUrl(id: number): string {
    return `${cleanBase()}/node/${id}/edit`;
  }

  /** ctrl.openNotes(): push the editor's URL so Back closes it. */
  function openNotes(id: number, opts: OpenNotesOpts) {
    if (!ctrl || !ctrl.index.isLive(id)) return;
    notesLastId = id;
    notesDirty = false;
    notesEdit = { id, order: opts.order ?? (() => ctrl?.visibleOrder() ?? []), onClose: opts.onClose, pushed: true };
    pushUrl(notesUrl(id));
  }

  /** The editor's ✕ / Esc (it has already confirmed discarding changes). */
  function closeNotes(lastId: number) {
    notesLastId = lastId;
    notesDirty = false;
    if (notesEdit?.pushed) {
      window.history.back(); // popstate closes it, back on the page it was opened from
      return;
    }
    // opened from its URL: the tree, showing that node
    leaveNotesTo(`${cleanBase()}/home?reveal=${lastId}`);
  }

  /** Close the editor and replace its history entry with url. */
  function leaveNotesTo(url: string) {
    notesEdit = null;
    notesDirty = false;
    replaceUrl(url);
    parseLocation();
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

  function goView(kindName: 'trash' | 'bookmarks' | 'tags' | 'types' | 'snapshots' | 'history' | 'tools' | 'settings' | 'voice' | 'planner') {
    if (kindName === 'tags') {
      view = { kind: 'tags', q: '' };
    } else if (kindName === 'voice') {
      view = { kind: 'voice', name: null };
    } else {
      view = { kind: kindName };
    }
    pushUrl(`${cleanBase()}/${kindName}`);
  }

  function goVoice(name: string | null = null) {
    searchOpen = false;
    view = { kind: 'voice', name };
    pushUrl(name ? `${cleanBase()}/voice/${encodeURIComponent(name)}` : `${cleanBase()}/voice`);
  }

  function handleTagsQueryChange(q: string) {
    const trimmed = stripQueryPrefix(q);
    if (view.kind === 'tags') {
      view = { kind: 'tags', q };
    }
    const base = `${cleanBase()}/tags`;
    replaceUrl(trimmed ? `${base}?q=${encodeURIComponent(trimmed)}` : base);
  }

  function goTagsWithQuery(q: string) {
    const trimmed = stripQueryPrefix(q);
    searchOpen = false;
    view = { kind: 'tags', q: trimmed };
    const base = `${cleanBase()}/tags`;
    pushUrl(trimmed ? `${base}?q=${encodeURIComponent(trimmed)}` : base);
  }

  /** Full-page results: a saved search (by id) or a query. */
  function goSearch(id: number | null, q = '') {
    searchOpen = false;
    view = { kind: 'search', id, q: stripQueryPrefix(q) };
    pushUrl(`${cleanBase()}/search?${id !== null ? `id=${id}` : `q=${encodeURIComponent(stripQueryPrefix(q))}`}`);
  }

  function goFilterTree(q: string) {
    if (!ctrl) return;
    ctrl.treeFilter = stripQueryPrefix(q);
    searchOpen = false;
    view = { kind: 'home' };
    pushUrl(buildHomeUrl(false));
  }

  function handleTreeFilterChange(q: string) {
    if (!ctrl) return;
    ctrl.treeFilter = q;
    replaceUrl(buildHomeUrl(true));
  }

  // ---- Search ---------------------------------------------------------------

  let savedSearches = $derived(
    ctrl
      ? [...ctrl.tables.saved_search].sort((a, b) => a.position - b.position || a.id - b.id)
      : [],
  );

  type DropdownHit = {
    id: number;
    name: string;
    nameParts: TextPart[];
    path: string;
    snippet: { source: string; parts: TextPart[] } | null;
  };

  let searchResults = $derived.by(() => {
    if (!ctrl || !searchOpen) {
      return {
        ids: [] as number[],
        hits: [] as DropdownHit[],
        total: 0,
        error: null as string | null,
        isQuery: false,
        queryBody: '',
      };
    }
    const q = searchQuery.trim();
    if (!q || q === '?') {
      return { ids: [], hits: [] as DropdownHit[], total: 0, error: null, isQuery: false, queryBody: '' };
    }
    const idx = ctrl.index;
    let error: string | null = null;
    let ids: number[] = [];
    let terms: SearchTerm[] = [];
    if (q.startsWith('?')) {
      try {
        const body = q.slice(1);
        const parsed = parseQuery(body);
        terms = extractSearchTerms(parsed);
        ids = runQuery(ctrl.tables, body, { index: idx });
      } catch (e) {
        error = e instanceof QueryError ? e.message : (e as Error).message;
      }
    } else {
      ids = fuzzySearchNodes(idx, q);
    }
    const queryBody = q.startsWith('?') ? q.slice(1).trim() : '';
    const nameNeedles = terms.filter((t) => t.scope === 'any').map((t) => t.needle);
    return {
      ids,
      hits: ids.slice(0, MAX_RESULTS).map((i): DropdownHit => {
        const name = idx.get(i)!.name;
        const nameParts =
          nameNeedles.length > 0
            ? splitHighlightParts(name, findHighlightSpans(name, nameNeedles))
            : [{ text: name, hit: false }];
        const snip = terms.length > 0 ? matchSnippet(ctrl!.tables, i, terms, 100) : null;
        return {
          id: i,
          name,
          nameParts,
          path: idx.path(i),
          snippet: snip ? { source: snip.source, parts: splitHighlightParts(snip.text, snip.spans) } : null,
        };
      }),
      total: ids.length,
      error,
      isQuery: q.startsWith('?') && Boolean(queryBody),
      queryBody,
    };
  });

  function selectSearchMatches(replace: boolean) {
    if (!ctrl || searchResults.error) return;
    const live = searchResults.ids.filter((i) => ctrl!.index.isLive(i));
    if (replace) {
      ctrl.replaceSelection(live, ['selection.from_search', `selected ${live.length} node(s)`]);
    } else {
      ctrl.addToSelection(live, ['selection.from_search', `selected ${live.length} node(s)`]);
    }
    searchOpen = false;
    goHome(false);
  }

  function insertSearchExample(syntax: string) {
    const token = syntax.split(/\s+/)[0] || syntax;
    const cur = searchQuery.trim();
    const body = cur.startsWith('?') ? cur.slice(1).trim() : cur;
    searchQuery = body ? `?${body} ${token}` : `?${token}`;
    searchOpen = true;
    activeSearchIdx = -1;
    void tick().then(() => {
      alignSearchResults();
      searchInputEl?.focus();
    });
  }

  let searchAc = $derived.by(() => {
    if (!ctrl || !searchOpen) return null;
    return getQuerySuggestions(ctrl.tables, ctrl.index, searchQuery, searchCursor, {
      requirePrefix: true,
      limit: 8,
    });
  });

  function acceptSearchSuggestion(item: QuerySuggestion) {
    if (!searchAc) return;
    const next = applyQuerySuggestion(searchQuery, searchAc, item);
    searchQuery = next.value;
    searchCursor = next.cursor;
    activeSearchIdx = -1;
    void tick().then(() => {
      alignSearchResults();
      if (searchInputEl) {
        searchInputEl.focus();
        searchInputEl.setSelectionRange(next.cursor, next.cursor);
      }
    });
  }

  function handleSearchKeydown(e: KeyboardEvent) {
    if (e.key === 'Escape') {
      searchOpen = false;
      activeSearchIdx = -1;
      (e.currentTarget as HTMLInputElement).blur();
      return;
    }
    if (!searchOpen) return;
    if (e.key === 'Tab' && searchAc && searchAc.items.length > 0) {
      e.preventDefault();
      acceptSearchSuggestion(searchAc.items[0]);
      return;
    }
    const hits = searchResults.hits;
    if (e.key === 'ArrowDown' && hits.length > 0) {
      e.preventDefault();
      activeSearchIdx = (activeSearchIdx + 1) % hits.length;
    } else if (e.key === 'ArrowUp' && hits.length > 0) {
      e.preventDefault();
      activeSearchIdx = activeSearchIdx <= 0 ? hits.length - 1 : activeSearchIdx - 1;
    } else if (e.key === 'Enter') {
      if (activeSearchIdx >= 0 && activeSearchIdx < hits.length) {
        e.preventDefault();
        const hit = hits[activeSearchIdx];
        searchOpen = false;
        activeSearchIdx = -1;
        goNode(hit.id, true);
      } else if (searchResults.isQuery && !searchResults.error) {
        e.preventDefault();
        goFilterTree(searchResults.queryBody);
      } else if (hits.length > 0) {
        e.preventDefault();
        const hit = hits[0];
        searchOpen = false;
        activeSearchIdx = -1;
        goNode(hit.id, true);
      }
    }
  }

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
    activeSearchIdx = -1;
    // Reset in a macrotask (after the full click event dispatch completes,
    // NOT in a microtask like tick() which flushes before document listeners).
    setTimeout(() => {
      suppressNextGlobalClick = false;
    }, 0);
    void tick().then(() => {
      alignSearchResults();
      searchInputEl?.focus();
    });
  }

  async function handleSaveSearchFromDropdown(e: SubmitEvent) {
    e.preventDefault();
    if (!ctrl) return;
    const name = saveSearchName.trim();
    const query = searchResults.queryBody;
    const c = ctrl;
    const res = await c.run(() => c.client.saveSearch(name, query), '');
    if (res) {
      saveSearchName = '';
      ctrl.showToast('search.saved', `saved search '${name}' (${res.hits.length} match(es))`);
    }
  }

  // ---- Lifecycle ------------------------------------------------------------

  function handleGlobalClick(e: MouseEvent) {
    if (suppressNextGlobalClick) {
      suppressNextGlobalClick = false;
      return;
    }
    // Use composedPath so clicks on elements inside #search-results that re-render
    // and detach during the click handler are still recognized as inside clicks.
    const path = typeof e.composedPath === 'function' ? e.composedPath() : [];
    if (
      (searchResultsEl && path.includes(searchResultsEl)) ||
      (searchInputEl && path.includes(searchInputEl))
    ) {
      return;
    }
    const target = e.target as HTMLElement | null;
    if (target && !target.closest('#search-results') && !target.closest('#search')) {
      searchOpen = false;
      activeSearchIdx = -1;
    }
  }

  function isEditableTarget(el: EventTarget | null): boolean {
    if (!(el instanceof HTMLElement)) return false;
    const tag = el.tagName;
    if (tag === 'INPUT' || tag === 'TEXTAREA' || tag === 'SELECT' || el.isContentEditable) return true;
    return Boolean(el.closest('[data-sheet-wrap]'));
  }

  function handleGlobalKeydown(e: KeyboardEvent) {
    if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === 'k') {
      if (isEditableTarget(e.target) && e.target !== searchInputEl) return;
      e.preventDefault();
      searchOpen = true;
      alignSearchResults();
      searchInputEl?.focus();
      searchInputEl?.select();
      return;
    }
    if (isEditableTarget(e.target)) return;
    if (pendingMarkJump) {
      pendingMarkJump = false;
      if (markJumpTimer) { clearTimeout(markJumpTimer); markJumpTimer = null; }
      if (!e.ctrlKey && !e.metaKey && !e.altKey && /^[a-zA-Z]$/.test(e.key) && ctrl) {
        const bm = ctrl.tables.bookmark.find((b) => b.letter === e.key);
        if (bm && ctrl.index.isLive(bm.node_id)) {
          e.preventDefault();
          goNode(bm.node_id, true);
          ctrl.showToast('bookmark.jumped', `jumped to '${e.key} (${bm.name})`);
        } else {
          ctrl.showToast('bookmark.jump_missing', `no live bookmark '${e.key}`, true);
        }
        return;
      }
    }
    if (!e.ctrlKey && !e.metaKey && !e.altKey && (e.key === "'" || e.key === '`')) {
      e.preventDefault();
      pendingMarkJump = true;
      if (markJumpTimer) clearTimeout(markJumpTimer);
      markJumpTimer = setTimeout(() => { pendingMarkJump = false; markJumpTimer = null; }, 2000);
      return;
    }
    if (!e.ctrlKey && !e.metaKey && !e.altKey && e.key === '/') {
      e.preventDefault();
      searchOpen = true;
      alignSearchResults();
      searchInputEl?.focus();
      return;
    }
    if (!e.ctrlKey && !e.metaKey && !e.altKey && e.key === '?') {
      e.preventDefault();
      shortcutsOpen = !shortcutsOpen;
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
    const c = new DbController({
      dbKey,
      mode,
      apiBase: cleanBase(),
      title: initialTitle,
      readonly: initialReadonly,
      onRemap: (idMap) => {
        if (notesEdit) {
          if (idMap.node?.[String(notesLastId)] !== undefined) notesLastId = idMap.node[String(notesLastId)];
          if (idMap.node?.[String(notesEdit.id)] !== undefined) {
            notesEdit = { ...notesEdit, id: idMap.node[String(notesEdit.id)] };
          }
        }
        if (idMap.planner_profile) {
          try {
            const pkey = `tn:planner-profile:${dbKey}`;
            const saved = localStorage.getItem(pkey);
            if (saved && idMap.planner_profile[saved] !== undefined) {
              localStorage.setItem(pkey, String(idMap.planner_profile[saved]));
            }
          } catch {
            // ignore storage errors
          }
        }
        const curUrl = window.location.pathname + window.location.search;
        const nextUrl = remapUrlPath(curUrl, idMap);
        if (nextUrl !== curUrl) {
          window.history.replaceState(null, '', nextUrl + window.location.hash);
          // same page under its server id: keep the scroll position
          if (view.kind === 'todos' && view.id !== null && idMap.node?.[String(view.id)] !== undefined) {
            view = { ...view, id: idMap.node[String(view.id)] };
          } else if (view.kind === 'node' && idMap.node?.[String(view.id)] !== undefined) {
            view = { kind: 'node', id: idMap.node[String(view.id)] };
            shownPage = pageKey(view);
          } else if (view.kind === 'subtree' && idMap.node?.[String(view.id)] !== undefined) {
            view = { kind: 'subtree', id: idMap.node[String(view.id)] };
            shownPage = pageKey(view);
          } else if (view.kind === 'search' && view.id !== null && idMap.saved_search?.[String(view.id)] !== undefined) {
            view = { ...view, id: idMap.saved_search[String(view.id)] };
          } else if (view.kind === 'sheet') {
            const nextNid = idMap.node?.[String(view.nid)] ?? view.nid;
            const nextDid = idMap.field_def?.[String(view.did)] ?? view.did;
            if (nextNid !== view.nid || nextDid !== view.did) {
              view = { kind: 'sheet', nid: nextNid, did: nextDid };
              shownPage = pageKey(view);
            }
          }
        }
      },
    });
    setDebugController(c);
    c.openNotesHandler = openNotes;
    return c;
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

  let shellDestroyed = false;

  onMount(() => {
    window.addEventListener('popstate', handlePopState);
    window.addEventListener('resize', alignSearchResults);
    document.addEventListener('click', handleGlobalClick);
    document.addEventListener('keydown', handleGlobalKeydown);

    if (!ctrl || !ctrl.ready) {
      // Only show "Loading…" if async init takes >250ms (e.g. offline/SPA nav)
      loadingTimer = setTimeout(() => {
        if (!ctrl || !ctrl.ready) showLoadingText = true;
      }, 250);
    }

    void (async () => {
      const optIns = await getOfflineOptIns();
      if (shellDestroyed) return;
      const mode: 'online' | 'synced' | 'local' =
        kind === 'local' ? 'local' : optIns[dbKey] ? 'synced' : 'online';
      if (ctrl && ctrl.engine.mode === mode) {
        await ctrl.init();
        if (!shellDestroyed && resolveCachedUrl()) parseLocation();
      } else {
        const c = createController(mode);
        if (ctrl && ctrl.ready) {
          // Preserve already-rendered tables and any Frame-1 edits while switching mode
          c.engine.tables = ctrl.engine.tables;
          c.engine.lww = ctrl.engine.lww;
          c.engine.meta = ctrl.engine.meta;
          c.engine.outbox = ctrl.engine.outbox;
          c.engine.idMap = ctrl.engine.idMap;
          c.client.localUndo = ctrl.client.localUndo;
          c.engine.index.rebuild(c.engine.tables.node);
          c.expanded = ctrl.expanded;
          c.ready = true;
        }
        ctrl?.destroy();
        if (shellDestroyed) {
          c.destroy();
          return;
        }
        ctrl = c;
        await c.init();
        if (shellDestroyed) return;
        parseLocation();
      }
      if (shellDestroyed) return;
      showLoadingText = false;
      if (loadingTimer) {
        clearTimeout(loadingTimer);
        loadingTimer = null;
      }
    })();
  });

  onDestroy(() => {
    shellDestroyed = true;
    window.removeEventListener('popstate', handlePopState);
    window.removeEventListener('resize', alignSearchResults);
    document.removeEventListener('click', handleGlobalClick);
    document.removeEventListener('keydown', handleGlobalKeydown);
    if (pendingTimer) clearTimeout(pendingTimer);
    if (loadingTimer) clearTimeout(loadingTimer);
    if (markJumpTimer) clearTimeout(markJumpTimer);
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

  // Without an offline cache the tab holds the only copy until push succeeds.
  let unsavedOnline = $derived(ctrl?.engine.mode === 'online' && ctrl.pendingCount > 0);
  $effect(() => {
    if (!unsavedOnline) return;
    const warn = (event: BeforeUnloadEvent) => event.preventDefault();
    window.addEventListener('beforeunload', warn);
    return () => window.removeEventListener('beforeunload', warn);
  });

  // Redirect cleanly if a mounted DB was removed on the server
  $effect(() => {
    if (ctrl?.unmounted && kind === 'server') {
      window.location.reload();
    }
  });
</script>

<header class="sticky top-0 z-30 bg-neutral-950 relative">
  <div class="navbar tn-navbar gap-1 px-2 py-0.5 min-h-0 h-9">
    <a
      class="btn btn-sm btn-ghost btn-square shrink-0"
      href="{rootPrefix.replace(/\/+$/, '')}/"
      title="All databases"
      aria-label="All databases"
      onclick={(e) => {
        if (!e.metaKey && !e.ctrlKey && !e.shiftKey) {
          e.preventDefault();
          if (unsavedOnline && !confirm('Unsynced edits are only in this tab. Leave and risk losing them?')) return;
          onGoMounts();
        }
      }}
    ><Icons name="databases" /></a>

    <button
      type="button"
      class="btn btn-sm btn-ghost normal-case font-normal opacity-80 px-2 max-w-[10rem] sm:max-w-xs shrink-0"
      onclick={goTreeRoot}
      title="Back to the tree root"
      aria-label="Tree"
    ><span class="truncate">{ctrl ? ctrl.title : initialTitle}{#if ctrl ? ctrl.readonly : initialReadonly} · read-only{/if}</span></button>

    <div class="flex-1 min-w-[8rem]">
      <input
        bind:this={searchInputEl}
        id="search"
        type="search"
        name="q"
        bind:value={searchQuery}
        oninput={(e) => {
          searchCursor = (e.currentTarget as HTMLInputElement).selectionStart ?? searchQuery.length;
          searchOpen = true;
          activeSearchIdx = -1;
          alignSearchResults();
        }}
        onchange={(e) => { searchQuery = (e.currentTarget as HTMLInputElement).value; }}
        onclick={(e) => { searchCursor = (e.currentTarget as HTMLInputElement).selectionStart ?? searchQuery.length; }}
        onkeyup={(e) => { searchCursor = (e.currentTarget as HTMLInputElement).selectionStart ?? searchQuery.length; }}
        onfocus={(e) => {
          searchCursor = (e.currentTarget as HTMLInputElement).selectionStart ?? searchQuery.length;
          if (searchQuery.trim() || savedSearches.length > 0) { searchOpen = true; alignSearchResults(); }
        }}
        onkeydown={handleSearchKeydown}
        placeholder="Fuzzy search (/ or ⌘K)…  or ?query: ?#tag completed=false (a OR b)"
        class="input input-sm input-bordered w-full bg-black"
        autocomplete="off"
        aria-label="search"
      />
    </div>

    {#if ctrl && ctrl.status === 'offline'}
      <span class="badge badge-warning badge-xs shrink-0" title={ctrl.engine.mode === 'online' ? 'Offline — keep this tab open until edits sync' : 'Offline — edits queued locally'} data-sync-status="offline">
        offline{#if ctrl.pendingCount > 0} ({ctrl.pendingCount}){/if}
      </span>
    {:else if ctrl && ctrl.status === 'error'}
      <span class="badge badge-warning badge-xs shrink-0" title={ctrl.engine.lastError ?? 'Sync failed'} data-sync-status="error">
        sync failed{#if ctrl.pendingCount > 0} ({ctrl.pendingCount} pending){/if}
      </span>
    {:else if ctrl && showPendingBadge && ctrl.pendingCount > 0}
      <span class="badge badge-info badge-xs shrink-0" title="Syncing {ctrl.pendingCount} pending change(s) to server" data-sync-status="pending">
        syncing {ctrl.pendingCount}
      </span>
    {:else if ctrl && ctrl.status === 'local'}
      <span class="badge badge-ghost badge-xs shrink-0" title="Local browser-only database" data-sync-status="local">local</span>
    {/if}
    {#if ctrl && ctrl.conflicts.length > 0}
      <button
        type="button"
        class="badge badge-warning badge-xs shrink-0 cursor-pointer"
        onclick={() => goView('history')}
        title="{ctrl.conflicts.length} offline edit(s) superseded by newer server changes — click to view"
        data-conflict-badge
      >⚠ {ctrl.conflicts.length}</button>
    {/if}

    <button
      type="button"
      class="btn btn-sm btn-square shrink-0 {focusMode ? 'btn-active text-info' : 'btn-ghost'}"
      onclick={toggleFocusMode}
      title={focusMode ? 'Exit full-screen mode (show favourites, tree controls, and filter bar)' : 'Full-screen mode (hide favourites, tree controls, and filter bar)'}
      aria-label={focusMode ? 'Exit full-screen mode' : 'Full-screen mode'}
      aria-pressed={focusMode ? 'true' : 'false'}
      data-focus-mode-toggle
    ><Icons name={focusMode ? 'exit_fullscreen' : 'fullscreen'} /></button>
    <button type="button" class="btn btn-sm btn-ghost btn-square shrink-0" onclick={() => ctrl?.undo()} title="Undo your last action" aria-label="Undo"><Icons name="undo" /></button>
    <button type="button" class="btn btn-sm btn-ghost btn-square shrink-0" onclick={() => ctrl?.redo()} title="Redo" aria-label="Redo"><Icons name="redo" /></button>
    <button type="button" class="btn btn-sm btn-ghost btn-square shrink-0" onclick={() => goView('trash')} title="Trash" aria-label="Trash"><Icons name="trash" /></button>
    <button type="button" class="btn btn-sm btn-ghost btn-square shrink-0" onclick={() => goView('bookmarks')} title="Bookmarks & saved searches" aria-label="Bookmarks"><Icons name="bookmark" /></button>
    <button type="button" class="btn btn-sm btn-ghost btn-square shrink-0" onclick={() => goVoice(null)} title="Voice readouts" aria-label="Voice readouts"><Icons name="voice" /></button>
    <button type="button" class="btn btn-sm btn-ghost btn-square shrink-0" onclick={() => goView('planner')} title="Batch / Context Planner" aria-label="Planner"><Icons name="planner" /></button>
    <button type="button" class="btn btn-sm btn-ghost btn-square shrink-0" onclick={() => goView('tags')} title="Tags" aria-label="Tags"><Icons name="tag" /></button>
    <button type="button" class="btn btn-sm btn-ghost btn-square shrink-0" onclick={() => goView('types')} title="Types" aria-label="Types"><Icons name="types" /></button>
    <button type="button" class="btn btn-sm btn-ghost btn-square shrink-0" onclick={() => goView('snapshots')} title="Database snapshots" aria-label="Snapshots"><Icons name="snapshots" /></button>
    <button type="button" class="btn btn-sm btn-ghost btn-square shrink-0" onclick={() => goView('history')} title="Your history" aria-label="History"><Icons name="history" /></button>
    <button type="button" class="btn btn-sm btn-ghost btn-square shrink-0" onclick={() => goView('tools')} title="Import, export &amp; maintenance" aria-label="Tools"><Icons name="tools" /></button>
    <button type="button" class="btn btn-sm btn-ghost btn-square shrink-0" onclick={() => { shortcutsOpen = !shortcutsOpen; }} title="Keyboard shortcuts (?)" aria-label="Keyboard shortcuts"><Icons name="help" /></button>
    {#if version}
      <span class="text-xs opacity-40 font-mono shrink-0 px-1 select-none" data-app-version>v{version}</span>
    {/if}
  </div>

  <div bind:this={searchResultsEl} id="search-results" class="absolute top-full left-1 right-1 z-50">
    {#if searchOpen && (searchQuery.trim() || savedSearches.length > 0)}
      <div class="tn-search-results bg-neutral-950 border border-neutral-700 rounded-box shadow-xl mt-1 overflow-y-auto">
        {#if !searchQuery.trim() || searchQuery.trim() === '?'}
          {#if savedSearches.length > 0}
            <div class="p-2 flex flex-col gap-1">
              <div class="text-xs uppercase tracking-wide opacity-50 px-1">Saved searches</div>
              {#each savedSearches as s (s.id)}
                <div class="flex items-center gap-1.5 px-1 py-0.5 rounded hover:bg-neutral-900">
                  <button
                    type="button"
                    class="text-sm font-medium text-left flex-1 truncate hover:underline"
                    onclick={() => triggerSearchQuery(`?${s.query}`)}
                  >
                    {s.name}
                    <span class="font-mono text-xs opacity-50 ml-1.5">?{s.query}</span>
                  </button>
                  <button
                    type="button"
                    class="btn btn-xs btn-ghost px-1.5 min-h-0 h-5"
                    onclick={() => goFilterTree(s.query)}
                    title="Filter tree using '{s.name}'"
                  >Tree</button>
                  <button
                    type="button"
                    class="btn btn-xs btn-ghost px-1.5 min-h-0 h-5"
                    onclick={() => goTagsWithQuery(s.query)}
                    title="Browse tags for '{s.name}'"
                  >Tags</button>
                  <a
                    href="search?id={s.id}"
                    class="btn btn-xs btn-ghost btn-square min-h-0 h-5 w-5"
                    title="Open '{s.name}' results as a full page"
                    aria-label="Open {s.name} results page"
                    onclick={(e) => {
                      if (e.button !== 0 || e.metaKey || e.ctrlKey || e.shiftKey || e.altKey) return;
                      e.preventDefault();
                      goSearch(s.id);
                    }}
                  ><Icons name="open_node" /></a>
                  {#if ctrl && !ctrl.readonly}
                    <button
                      type="button"
                      class="btn btn-xs btn-ghost btn-square min-h-0 h-5 w-5 {s.pinned ? 'text-warning' : 'opacity-50'}"
                      title={s.pinned ? `Unpin '${s.name}'` : `Pin '${s.name}' as a shortcut above the tree (all devices)`}
                      aria-label={s.pinned ? `Unpin ${s.name}` : `Pin ${s.name}`}
                      aria-pressed={s.pinned ? 'true' : 'false'}
                      onclick={() => {
                        const c = ctrl!;
                        void c.run(() => c.client.setSearchPinned(s.id, !s.pinned), ['search.pinned', s.pinned ? `unpinned '${s.name}'` : `pinned '${s.name}'`]);
                      }}
                    ><Icons name="star" /></button>
                  {/if}
                </div>
              {/each}
            </div>
          {/if}
        {:else}
          {#if searchAc && searchAc.items.length > 0}
            <div class="flex flex-wrap items-center gap-1 px-2 py-1.5 border-b border-neutral-800 bg-neutral-950 text-xs" data-query-ac-list>
              <span class="opacity-45 mr-0.5">Tab:</span>
              {#each searchAc.items as item (`${item.kind}:${item.insert}`)}
                <button
                  type="button"
                  class="badge badge-sm badge-outline border-neutral-700 hover:badge-primary font-mono cursor-pointer gap-1"
                  data-query-ac-item
                  onmousedown={(e) => {
                    e.preventDefault();
                    acceptSearchSuggestion(item);
                  }}
                >
                  <span>{item.label}</span>
                  <span class="opacity-50 font-sans text-[10px]">{item.detail}</span>
                </button>
              {/each}
            </div>
          {/if}
          {#if searchResults.error}
            <div class="p-2 text-error text-sm">{searchResults.error}</div>
          {/if}
          {#if searchResults.isQuery && !searchResults.error}
            <div class="flex flex-wrap items-center gap-1.5 px-2 py-1.5 border-b border-neutral-800 text-xs bg-black/50" data-search-query-actions>
              <span class="opacity-60">{searchResults.total} match(es)</span>
              <button
                type="button"
                class="btn btn-xs btn-primary"
                onclick={() => goFilterTree(searchResults.queryBody)}
                title="Show these query results directly in the tree view"
              >Filter tree</button>
              {#if searchResults.total > 0}
                <button
                  type="button"
                  class="btn btn-xs btn-ghost"
                  onclick={() => selectSearchMatches(false)}
                  title="Add all matching nodes to selection"
                >+Select</button>
                <button
                  type="button"
                  class="btn btn-xs btn-ghost"
                  onclick={() => selectSearchMatches(true)}
                  title="Replace selection with matching nodes"
                >Select only</button>
              {/if}
              <button
                type="button"
                class="btn btn-xs btn-ghost"
                onclick={() => goTagsWithQuery(searchResults.queryBody)}
                title="Open Tags browser scoped to this query"
              >Tags</button>
              <a
                href="search?q={encodeURIComponent(searchResults.queryBody)}"
                class="btn btn-xs btn-ghost"
                title="Show all results as a full page"
                data-open-search-page
                onclick={(e) => {
                  if (e.button !== 0 || e.metaKey || e.ctrlKey || e.shiftKey || e.altKey) return;
                  e.preventDefault();
                  goSearch(null, searchResults.queryBody);
                }}
              >Full page</a>
            </div>
          {/if}
          <ul class="menu menu-sm">
            {#each searchResults.hits as h, idx (h.id)}
              <li>
                <a
                  class="tn-search-hit {idx === activeSearchIdx ? 'active bg-neutral-800' : ''}"
                  href="node/{h.id}"
                  onclick={(e) => {
                    e.preventDefault();
                    searchOpen = false;
                    activeSearchIdx = -1;
                    goNode(h.id, true);
                  }}
                >
                  <span>{#each h.nameParts as p, pi (pi)}{#if p.hit}<mark class="bg-warning/30 text-warning rounded-sm px-0.5">{p.text}</mark>{:else}{p.text}{/if}{/each}</span>
                  <span class="opacity-50 text-xs">{h.path}</span>
                  {#if h.snippet}
                    <span class="col-span-full text-xs opacity-70 truncate" data-search-snippet>
                      {#if h.snippet.source !== 'notes'}<span class="text-info/80 font-mono mr-1">{h.snippet.source}:</span>{/if}{#each h.snippet.parts as p, pi (pi)}{#if p.hit}<mark class="bg-warning/30 text-warning rounded-sm px-0.5">{p.text}</mark>{:else}{p.text}{/if}{/each}
                    </span>
                  {/if}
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
        {/if}
        {#if searchQuery.trim().startsWith('?')}
          <details class="text-xs px-2 py-1.5 border-t border-neutral-800 opacity-80">
            <summary class="cursor-pointer opacity-70 hover:opacity-100 select-none">Query syntax help</summary>
            <div class="mt-1.5 flex flex-col gap-1">
              {#each QUERY_HELP_LINES as [syntax, desc] (syntax)}
                <div class="flex flex-wrap gap-x-2 items-baseline">
                  <button
                    type="button"
                    class="font-mono text-info shrink-0 hover:underline text-left"
                    title="Click to insert into query"
                    onclick={() => insertSearchExample(syntax)}
                  >{syntax}</button>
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

<main class={focusMode ? 'px-2 py-0.5 w-full' : 'p-3 max-w-6xl mx-auto'} data-focus-mode={focusMode ? '1' : undefined}>
  <div id="panel">
    {#if !ctrl || !ctrl.ready}
      {#if showLoadingText}
        <p class="opacity-60 p-2 text-sm">Loading…</p>
      {/if}
    {:else if view.kind === 'todos' && todoMatches.length !== 1}
      <p role="alert">
        {#if view.id !== null}
          This node is no longer in the tree.
        {:else if !view.path}
          Supply a node name or breadcrumb in the path query parameter.
        {:else if !todoMatches.length}
          No node matches “{view.path}”.
        {:else}
          Multiple nodes match “{view.path}”. Include more of the breadcrumb in the link.
        {/if}
      </p>
    {:else if view.kind === 'home' || view.kind === 'todos'}
      <TreeView
        quickTodos={view.kind === 'todos'}
        onOpenTodos={(id) => {
          pushUrl(`${cleanBase()}/todos?hoist=${id}`);
          parseLocation();
        }}
        {ctrl}
        {focusMode}
        onOpenNode={(id) => goNode(id)}
        onOpenSheet={(nid, did) => goSheet(nid, did)}
        onHoist={goHoist}
        onToggleWrap={toggleWrap}
        onSearchQuery={triggerSearchQuery}
        onTreeFilterChange={handleTreeFilterChange}
        onOpenTags={goTagsWithQuery}
        onOpenSearch={(id) => goSearch(id)}
        onOpenSubtreeNotes={goSubtreeNotes}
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
        onSearchQuery={triggerSearchQuery}
        onOpenSubtreeNotes={goSubtreeNotes}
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
        onFilterTree={goFilterTree}
        onOpenTags={goTagsWithQuery}
        onOpenSearch={(id) => goSearch(id)}
      />
    {:else if view.kind === 'tags'}
      <TagsView
        {ctrl}
        initialQuery={view.q}
        onQueryChange={handleTagsQueryChange}
        onSearchQuery={triggerSearchQuery}
        onFilterTree={goFilterTree}
      />
    {:else if view.kind === 'types'}
      <TypesView {ctrl} onSearchQuery={triggerSearchQuery} />
    {:else if view.kind === 'history'}
      <HistoryView {ctrl} onOpenNode={(id) => goNode(id, true)} />
    {:else if view.kind === 'snapshots'}
      <SnapshotsView {ctrl} onHome={() => goHome(true)} />
    {:else if view.kind === 'tools'}
      <ToolsView {ctrl} onHome={() => goHome(true)} onOpenNode={(id) => goNode(id, true)} onOpenSettings={() => goView('settings')} />
    {:else if view.kind === 'search'}
      {#key `${view.id}:${view.q}`}
        <SearchResultsView
          {ctrl}
          searchId={view.id}
          query={view.q}
          onOpenNode={(id) => goNode(id, true)}
          onFilterTree={goFilterTree}
          onRevealInTree={goRevealInTree}
          onHome={() => goHome(true)}
          onSaved={(id) => goSearch(id)}
        />
      {/key}
    {:else if view.kind === 'subtree'}
      {#key view.id}
        <SubtreeNotesView
          {ctrl}
          nodeId={view.id}
          onOpenNode={(id) => goNode(id, true)}
          onRevealInTree={goRevealInTree}
          onHome={() => goHome(true)}
        />
      {/key}
    {:else if view.kind === 'settings'}
      <SettingsView {ctrl} onHome={() => goHome(true)} />
    {:else if view.kind === 'planner'}
      <PlannerView
        {ctrl}
        onHome={() => goHome(true)}
        onOpenNode={(id) => goNode(id, true)}
        onRevealInTree={goRevealInTree}
      />
    {:else if view.kind === 'voice'}
      {#key view.name ?? ''}
        <VoiceView
          {ctrl}
          {dbBase}
          isLocal={kind === 'local'}
          playName={view.name}
          onHome={() => goHome(true)}
          onOpenNode={(id) => goNode(id, true)}
          onOpenVoice={(name) => goVoice(name ?? null)}
        />
      {/key}
    {:else}
      <GoneView onHome={() => goHome(true)} />
    {/if}
  </div>
</main>

{#if notesEdit && ctrl && ctrl.ready}
  {#key notesEdit}
    <NotesEditor
      {ctrl}
      nodeId={notesEdit.id}
      order={notesEdit.order}
      onClose={closeNotes}
      onNodeChange={(id) => {
        notesLastId = id;
        replaceUrl(notesUrl(id));
      }}
      onDirtyChange={(d) => { notesDirty = d; }}
      registerSave={(fn) => { notesSave = fn; }}
      onShowInTree={(id) => leaveNotesTo(`${cleanBase()}/home?reveal=${id}`)}
      onOpenNode={(id) => leaveNotesTo(`${cleanBase()}/node/${id}`)}
    />
  {/key}
{/if}

{#if shortcutsOpen}
  <ShortcutsModal onClose={() => { shortcutsOpen = false; }} />
{/if}

<div id="toast" class="toast toast-top toast-end z-50 mt-10 pointer-events-none">
  {#if ctrl && ctrl.toastMsg}
    <div role="alert" class="alert {ctrl.toastError ? 'alert-error' : 'alert-success'} py-2 text-sm shadow-lg">
      <span>{ctrl.toastMsg}</span>
    </div>
  {/if}
</div>
