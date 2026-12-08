<script lang="ts">
  import { onDestroy, onMount, tick, untrack } from 'svelte';
  import type { DbController } from '../lib/controller.svelte';
  import {
    ALL_KINDS,
    CANCELLED,
    formatFieldValue,
    type ParsedFieldDef,
  } from '../lib/domain/fields';
  import { fuzzySearchNodes } from '../lib/domain/fuzzy';
  import * as ops from '../lib/domain/ops';
  import { parseQuery, QueryError, runQuery, stripQueryPrefix } from '../lib/domain/query';
  import {
    defaultTags,
    effectiveColor,
    effectiveIcon,
    getType,
    safeColor,
    typeOptions,
  } from '../lib/domain/typesys';
  import { evaluateVoiceReadout } from '../lib/domain/voice';
  import { speakReadout, speechSupported, stopSpeaking } from '../lib/speech';
  import type { FieldKind, VoiceReadoutRow } from '../lib/types';
  import FillSeriesDialog from './FillSeriesDialog.svelte';
  import Icons from './Icons.svelte';
  import QueryInput from './QueryInput.svelte';

  const MAX_TREE_ROWS = 3000;

  interface Props {
    ctrl: DbController;
    focusMode?: boolean;
    quickTodos?: boolean;
    onOpenTodos: (id: number) => void;
    onOpenNode: (id: number) => void;
    onOpenSheet: (nid: number, did: number) => void;
    onHoist: (id: number | null) => void;
    onToggleWrap: () => void;
    onSearchQuery?: (q: string) => void;
    onTreeFilterChange?: (q: string) => void;
    onOpenTags?: (q: string) => void;
    onOpenSearch?: (id: number) => void;
    /** Subtree notes page of a node (N on the current row). */
    onOpenSubtreeNotes?: (id: number) => void;
  }

  let {
    ctrl,
    focusMode = false,
    quickTodos = false,
    onOpenTodos,
    onOpenNode,
    onOpenSheet,
    onHoist,
    onToggleWrap,
    onSearchQuery,
    onTreeFilterChange,
    onOpenTags,
    onOpenSearch,
    onOpenSubtreeNotes,
  }: Props = $props();

  let selectQueryText = $state('');
  let saveFilterName = $state('');
  let newNodeName = $state('');
  let quickAddName = $state('');
  let quickAddTypeId = $state('');
  let bottomAddTypeId = $state('');
  let quickAddInputEl = $state<HTMLInputElement | null>(null);
  let bottomAddInputEl = $state<HTMLInputElement | null>(null);
  let movePickQuery = $state('');
  /** highlighted picker row: 0 = (top level), 1.. = movePickHits; -1 none */
  let movePickActive = $state(-1);
  /** two selected: swap which one moves */
  let pairSwapped = $state(false);
  let bulkTypeId = $state('');
  let bulkTagsInput = $state('');
  let sortOpen = $state(false);
  let sortKey = $state('name');
  let sortDesc = $state(false);
  let rowFieldsOpen = $state(false);
  let pasteOutlineOpen = $state(false);
  let pasteOutlineText = $state('');
  let pasteOutlineWhere = $state<'child' | 'below' | 'above'>('child');
  let lastQuickParentId: number | null | undefined = undefined;
  let lastBottomParentId: number | null | undefined = undefined;

  // Inline node rename state
  let editingNodeId = $state<number | null>(null);
  let editingName = $state('');
  let editInputEl = $state<HTMLInputElement | null>(null);
  let cancelInlineRenameFlag = false;

  // Drag-and-drop state
  let dragIds = $state<number[]>([]);
  let dropTarget = $state<{ id: number; zone: 'before' | 'inside' | 'after' } | null>(null);

  interface TreeRowVM {
    id: number;
    depth: number;
    name: string;
    pathHint: string | null;
    isContext: boolean;
    hasKids: boolean;
    open: boolean;
    icon: string | null;
    color: string | null;
    tags: string[];
    selected: boolean;
    checks: [number, string, boolean | 'cancelled'][];
    sheets: [number, string][];
    branch: string | null;
    missingReq: string[];
    inlineFields: [string, string][];
    current: boolean;
    hasNotes: boolean;
  }

  let hoistInfo = $derived.by(() => {
    const h = ctrl.hoist;
    const idx = ctrl.index;
    if (h === null || !idx.isLive(h)) return null;
    return {
      id: h,
      name: idx.get(h)!.name,
      fullPath: idx.path(h),
      path: idx
        .ancestors(h)
        .reverse()
        .map((a) => ({ id: a, name: idx.get(a)!.name })),
    };
  });

  let filterState = $derived.by(() => {
    const q = stripQueryPrefix(ctrl.treeFilter);
    if (!q) {
      return {
        active: false,
        ids: [] as number[],
        matchSet: null as Set<number> | null,
        ancestorSet: null as Set<number> | null,
        sorted: false,
        error: null as string | null,
      };
    }
    const hoistId = hoistInfo?.id ?? null;
    try {
      const parsed = parseQuery(q);
      const ids = runQuery(ctrl.tables, q, { index: ctrl.index, root: hoistId }).filter((i) =>
        ctrl.index.isLive(i),
      );
      const matchSet = new Set(ids);
      const ancestorSet = new Set<number>();
      if (parsed.sorts.length === 0) {
        for (const id of ids) {
          for (const a of ctrl.index.ancestors(id)) {
            if (a === hoistId) break;
            ancestorSet.add(a);
          }
        }
      }
      return {
        active: true,
        ids,
        matchSet,
        ancestorSet,
        sorted: parsed.sorts.length > 0,
        error: null as string | null,
      };
    } catch (e) {
      return {
        active: true,
        ids: [] as number[],
        matchSet: new Set<number>(),
        ancestorSet: new Set<number>(),
        sorted: false,
        error: e instanceof QueryError ? e.message : (e as Error).message,
      };
    }
  });

  let treeData = $derived.by(() => {
    const tables = ctrl.tables;
    const idx = ctrl.index;
    const exp = ctrl.expanded;
    const sel = ctrl.selection;
    const cur = ctrl.current;
    const withNotes = new Set(tables.node.filter((n) => n.notes && n.notes.trim() !== '').map((n) => n.id));
    const hoistId = hoistInfo?.id ?? null;

    const activeBranches = new Map<number, string>();
    for (const br of tables.node_branch) {
      if (br.is_active && br.name !== 'main') {
        activeBranches.set(br.node_id, br.name);
      }
    }
    const manualTagsByNode = new Map<number, string[]>();
    for (const nt of tables.node_tag) {
      if (nt.source === 'manual') {
        let arr = manualTagsByNode.get(nt.node_id);
        if (!arr) {
          arr = [];
          manualTagsByNode.set(nt.node_id, arr);
        }
        arr.push(nt.tag);
      }
    }

    const styles = new Map<number, [string | null, string | null, Set<string>]>();
    const cbCache = new Map<number, ParsedFieldDef[]>();
    const shCache = new Map<number, ParsedFieldDef[]>();
    const allFieldsCache = new Map<number, ParsedFieldDef[]>();
    const wantedRowFields = ctrl.rowFields.map((s) => s.toLowerCase());
    const fvByNode = new Map<number, Map<number, typeof tables.field_value[number]>>();
    for (const fv of tables.field_value) {
      let m = fvByNode.get(fv.node_id);
      if (!m) {
        m = new Map();
        fvByNode.set(fv.node_id, m);
      }
      m.set(fv.field_def_id, fv);
    }

    const makeRow = (
      nid: number,
      depth: number,
      hasKids: boolean,
      open: boolean,
      isContext: boolean,
      pathHint: string | null,
    ): TreeRowVM => {
      const e = idx.get(nid)!;
      let st = styles.get(e.type_id);
      if (!st) {
        st = [
          effectiveIcon(tables, e.type_id),
          safeColor(effectiveColor(tables, e.type_id)),
          defaultTags(tables, e.type_id),
        ];
        styles.set(e.type_id, st);
      }
      const [icon, color, ttags] = st;
      const tagSet = new Set<string>(ttags);
      for (const mt of manualTagsByNode.get(nid) ?? []) tagSet.add(mt);

      const nDefs = ops.nodeFields(tables, nid, allFieldsCache);
      const nVals = fvByNode.get(nid);
      const missingReq: string[] = [];
      for (const d of nDefs) {
        if (d.required && (!nVals || !nVals.has(d.id))) missingReq.push(d.name);
      }
      const inlineFields: [string, string][] = [];
      if (wantedRowFields.length > 0 && nVals) {
        for (const want of wantedRowFields) {
          const d = nDefs.find((x) => x.name.toLowerCase() === want);
          if (!d) continue;
          const fv = nVals.get(d.id);
          if (!fv) continue;
          let shown = fv.value_text;
          if (d.kind === 'node_link') {
            const lid = Number(fv.value_text);
            shown = idx.isLive(lid) ? idx.get(lid)!.name : `#${lid}`;
          } else if (d.kind === 'currency') {
            shown = fv.currency_code ? `${fv.value_text} ${fv.currency_code}` : fv.value_text;
          } else {
            shown = formatFieldValue(d.kind, ops.nodeValues(tables, nid).get(d.id));
          }
          if (shown) inlineFields.push([d.name, shown]);
        }
      }

      return {
        id: nid,
        depth,
        name: e.name,
        pathHint,
        isContext,
        hasKids,
        open,
        icon,
        color,
        tags: [...tagSet].sort(),
        selected: sel.has(nid),
        checks: ops.checkboxStates(tables, nid, cbCache).map(([d, on]) => [d.id, d.name, on]),
        sheets: ops.spreadsheetFields(tables, nid, shCache).map((d) => [d.id, d.name]),
        branch: activeBranches.get(nid) ?? null,
        missingReq,
        inlineFields,
        current: nid === cur,
        hasNotes: withNotes.has(nid),
      };
    };

    const rows: TreeRowVM[] = [];
    let total = 0;

    if (filterState.active && filterState.sorted) {
      for (const nid of filterState.ids) {
        total += 1;
        if (rows.length < MAX_TREE_ROWS) {
          const parentId = idx.get(nid)?.parent_id ?? null;
          const hint = parentId !== null && idx.isLive(parentId) ? idx.path(parentId) : null;
          rows.push(makeRow(nid, 0, false, false, false, hint));
        }
      }
    } else if (filterState.active && !filterState.error) {
      const mSet = filterState.matchSet!;
      const aSet = filterState.ancestorSet!;
      const visible = (id: number) => mSet.has(id) || aSet.has(id);
      const stack: [number, number][] = idx
        .children(hoistId)
        .filter(visible)
        .reverse()
        .map((c) => [c, 0]);
      while (stack.length > 0) {
        const [nid, depth] = stack.pop()!;
        total += 1;
        const visKids = idx.children(nid).filter(visible);
        const hasKids = visKids.length > 0;
        const open = hasKids;
        if (rows.length < MAX_TREE_ROWS) {
          rows.push(makeRow(nid, depth, hasKids, open, !mSet.has(nid), null));
        }
        if (open) {
          for (let k = visKids.length - 1; k >= 0; k--) {
            stack.push([visKids[k], depth + 1]);
          }
        }
      }
    } else if (!filterState.active) {
      const stack: [number, number][] = idx
        .children(hoistId)
        .slice()
        .reverse()
        .map((c) => [c, 0]);

      while (stack.length > 0) {
        const [nid, depth] = stack.pop()!;
        total += 1;
        const hasKids = idx.hasChildren(nid);
        const open = hasKids && exp.has(nid);
        if (rows.length < MAX_TREE_ROWS) {
          rows.push(makeRow(nid, depth, hasKids, open, false, null));
        }
        if (open) {
          const kids = idx.children(nid);
          for (let k = kids.length - 1; k >= 0; k--) {
            stack.push([kids[k], depth + 1]);
          }
        }
      }
    }

    const slots = rows.reduce((m, r) => Math.max(m, r.checks.length), 0);
    return { rows, total, slots };
  });

  let liveSel = $derived([...ctrl.selection].filter((i) => ctrl.index.isLive(i)));
  let onlySel = $derived.by(() => {
    if (liveSel.length !== 1) return null;
    const id = liveSel[0];
    return { id, name: ctrl.index.get(id)!.name, path: ctrl.index.path(id) };
  });
  /** Exactly two selected: the first one selected moves into the other
   * (the swap button flips them). */
  let pairKey = $derived(liveSel.length === 2 ? liveSel.join(',') : '');
  $effect(() => {
    void pairKey;
    untrack(() => { pairSwapped = false; });
  });
  let movePair = $derived.by(() => {
    if (liveSel.length !== 2) return null;
    const [a, b] = pairSwapped ? [liveSel[1], liveSel[0]] : [liveSel[0], liveSel[1]];
    const idx = ctrl.index;
    // moving a node into its own subtree is impossible
    const blocked = a === b || idx.ancestors(b).includes(a);
    return {
      src: { id: a, name: idx.get(a)!.name, path: idx.path(a) },
      dst: { id: b, name: idx.get(b)!.name, path: idx.path(b) },
      blocked,
    };
  });
  // the picker belongs to this selection: clear it when the selection ends
  $effect(() => {
    if (liveSel.length === 0) {
      untrack(() => {
        movePickQuery = '';
        movePickActive = -1;
      });
    }
  });
  // a new query: nothing highlighted yet
  $effect(() => {
    void movePickQuery;
    untrack(() => { movePickActive = -1; });
  });
  let allTypes = $derived(typeOptions(ctrl.tables));
  let allTypeOpts = $derived(liveSel.length > 0 ? allTypes : []);
  let availableFieldNames = $derived.by(() => {
    const names = new Map<string, string>();
    for (const d of ctrl.tables.field_def) {
      if (d.overrides_def_id !== null || d.kind === 'checkbox' || d.kind === 'spreadsheet') continue;
      const k = d.name.toLowerCase();
      if (!names.has(k)) names.set(k, d.name);
    }
    return [...names.values()].sort((a, b) => a.toLowerCase().localeCompare(b.toLowerCase()));
  });
  let customFieldInfos = $derived.by(() => {
    if (liveSel.length === 0) return [] as { name: string; count: number; nonEmpty: number }[];
    const tables = ctrl.tables;
    const idSet = new Set(liveSel);
    const valByDef = new Map<number, string>();
    for (const fv of tables.field_value) {
      if (idSet.has(fv.node_id)) valByDef.set(fv.field_def_id, fv.value_text);
    }
    const map = new Map<string, { name: string; owners: Set<number>; nonEmpty: Set<number> }>();
    const defs = tables.field_def
      .filter((d) => d.owner_kind === 'node' && idSet.has(d.owner_id))
      .sort((a, b) => a.position - b.position || a.id - b.id);
    for (const d of defs) {
      const key = d.name.toLowerCase();
      let entry = map.get(key);
      if (!entry) {
        entry = { name: d.name, owners: new Set(), nonEmpty: new Set() };
        map.set(key, entry);
      }
      entry.owners.add(d.owner_id);
      const raw = valByDef.get(d.id);
      if (raw !== undefined && raw !== '' && !(d.kind === 'checkbox' && raw === 'false')) {
        entry.nonEmpty.add(d.owner_id);
      }
    }
    return [...map.values()]
      .map((v) => ({ name: v.name, count: v.owners.size, nonEmpty: v.nonEmpty.size }))
      .sort((a, b) => b.count - a.count || a.name.toLowerCase().localeCompare(b.name.toLowerCase()));
  });

  $effect(() => {
    const pid = onlySel?.id ?? null;
    const validIds = new Set(allTypes.map((t) => String(t.id)));
    if (pid === null) {
      lastQuickParentId = undefined;
      return;
    }
    if (pid !== lastQuickParentId || !validIds.has(quickAddTypeId)) {
      lastQuickParentId = pid;
      quickAddTypeId = String(ops.defaultChildType(ctrl.tables, pid));
    }
  });

  let bottomChildTarget = $derived(!quickTodos && focusMode && onlySel && !ctrl.readonly ? onlySel : null);

  $effect(() => {
    const pid = bottomChildTarget?.id ?? hoistInfo?.id ?? null;
    const validIds = new Set(allTypes.map((t) => String(t.id)));
    if (pid !== lastBottomParentId || !validIds.has(bottomAddTypeId)) {
      lastBottomParentId = pid;
      bottomAddTypeId = String(ops.defaultChildType(ctrl.tables, pid));
    }
  });

  let movePickHits = $derived.by(() => {
    const q = movePickQuery.trim();
    if (!q) return [];
    const idx = ctrl.index;
    const roots = idx.topmost(liveSel);
    const exclude = new Set<number>(roots);
    for (const r of roots) {
      for (const d of idx.descendants(r)) exclude.add(d);
    }
    return fuzzySearchNodes(idx, q, { exclude })
      .slice(0, 30)
      .map((i) => ({ id: i, name: idx.get(i)!.name, path: idx.path(i) }));
  });

  function isEditableTarget(el: EventTarget | null): boolean {
    if (!(el instanceof HTMLElement)) return false;
    if (el instanceof HTMLInputElement) {
      const t = el.type.toLowerCase();
      if (t === 'checkbox' || t === 'radio' || t === 'button' || t === 'submit') return false;
      return true;
    }
    const tag = el.tagName;
    return tag === 'TEXTAREA' || tag === 'SELECT' || el.isContentEditable;
  }

  function startInlineRename(nid: number) {
    if (ctrl.readonly || !ctrl.index.isLive(nid)) return;
    editingNodeId = nid;
    editingName = ctrl.index.get(nid)!.name;
    cancelInlineRenameFlag = false;
    void tick().then(() => {
      editInputEl?.focus();
      editInputEl?.select();
    });
  }

  function cancelInlineRename() {
    cancelInlineRenameFlag = true;
    editingNodeId = null;
    editingName = '';
  }

  async function commitInlineRename(nid: number) {
    if (editingNodeId !== nid) return;
    if (cancelInlineRenameFlag) {
      cancelInlineRenameFlag = false;
      return;
    }
    const trimmed = editingName.trim();
    const orig = ctrl.index.get(nid)?.name ?? '';
    editingNodeId = null;
    editingName = '';
    if (!trimmed || trimmed === orig) return;
    await ctrl.run(() => ctrl.client.renameNode(nid, trimmed), ['node.renamed', 'renamed']);
  }

  // ---- Pinned saved searches & voice readouts: shortcut chips above the tree -

  let speakingVoiceId = $state<number | null>(null);

  let favouriteNodes = $derived(ctrl.tables.node.filter((n) => n.favourite && ctrl.index.isLive(n.id)));

  let pinnedSearches = $derived.by(() => {
    const tables = ctrl.tables;
    return tables.saved_search
      .filter((s) => s.pinned)
      .sort((a, b) => a.position - b.position || a.id - b.id)
      .map((s) => {
        let count: number | string = '';
        try {
          count = runQuery(tables, s.query, { index: ctrl.index }).filter((i) => ctrl.index.isLive(i)).length;
        } catch {
          count = '!';
        }
        const viewMode: 'list' | 'tree' = s.view_mode === 'tree' ? 'tree' : 'list';
        return { id: s.id, name: s.name, query: s.query, count, viewMode };
      });
  });

  let pinnedVoices = $derived.by(() => {
    const tables = ctrl.tables;
    return (tables.voice_readout ?? [])
      .filter((v) => v.pinned)
      .sort((a, b) => a.position - b.position || a.id - b.id)
      .map((v) => {
        let count: number | string = '';
        try {
          count = runQuery(tables, v.query, { index: ctrl.index }).filter((i) => ctrl.index.isLive(i)).length;
        } catch {
          count = '!';
        }
        return { row: v, count };
      });
  });

  function togglePinnedVoice(v: VoiceReadoutRow) {
    if (speakingVoiceId === v.id) {
      stopSpeaking();
      speakingVoiceId = null;
      return;
    }
    if (!speechSupported()) {
      ctrl.showToast('voice.speech_unsupported', 'speech synthesis is not supported in this browser', true);
      return;
    }
    try {
      const res = evaluateVoiceReadout(ctrl.tables, v, { index: ctrl.index });
      speakingVoiceId = v.id;
      speakReadout(
        res.items.map((it) => it.spoken),
        res.text,
        {
          onStart: () => {
            speakingVoiceId = v.id;
          },
          onEnd: () => {
            if (speakingVoiceId === v.id) speakingVoiceId = null;
          },
          onBlocked: () => {
            if (speakingVoiceId === v.id) speakingVoiceId = null;
          },
          onError: () => {
            if (speakingVoiceId === v.id) speakingVoiceId = null;
          },
        },
      );
    } catch (e) {
      speakingVoiceId = null;
      ctrl.showToast('query.error', (e as Error).message, true);
    }
  }

  // ---- Keyboard navigation & the full-screen notes editor --------------------

  /** Rows the cursor and the notes editor's ◀ ▶ step through (context rows of a filter excluded). */
  function navRows(): number[] {
    return treeData.rows.filter((r) => !r.isContext).map((r) => r.id);
  }

  function setCurrentRow(id: number) {
    ctrl.current = id;
    void tick().then(() => document.getElementById(`row-${id}`)?.scrollIntoView({ block: 'nearest' }));
  }

  /** Full-screen notes editor (DbShell, URL node/ID/edit): ◀ ▶ step through the tree rows. */
  function openNotesEditor(id: number) {
    ctrl.openNotes(id, { order: navRows, onClose: closeNotesEditor });
  }

  function closeNotesEditor(lastId: number) {
    if (ctrl.index.isLive(lastId)) {
      const p = ctrl.index.ancestors(lastId);
      ctrl.ensureExpanded(p.filter((a) => a !== hoistInfo?.id));
      setCurrentRow(lastId);
    }
  }

  /** ↑↓ / j k move the current row; ← → / l collapse/expand (or parent/child), h parent; Enter / e edits notes. */
  let prevKey = '';

  function handleNavKey(e: KeyboardEvent): boolean {
    const afterMark = prevKey === "'" || prevKey === '`'; // 'x jumps to bookmark x (DbShell)
    prevKey = e.key;
    if (afterMark) return false;
    if (e.ctrlKey || e.metaKey || e.altKey) return false;
    // Enter / Space keep their meaning on a focused button or link
    const t = e.target as HTMLElement | null;
    if (e.key === 'Enter' && t?.closest('a, button, summary, [role="button"]')) return false;
    if (document.querySelector('[data-tn-modal]')) return false;
    const rows = treeData.rows.filter((r) => !r.isContext);
    if (rows.length === 0) return false;
    const i = rows.findIndex((r) => r.id === ctrl.current);
    const cur = i >= 0 ? rows[i] : null;
    switch (e.key) {
      case 'ArrowDown':
      case 'j':
        setCurrentRow(rows[i < 0 ? 0 : Math.min(rows.length - 1, i + 1)].id);
        return true;
      case 'ArrowUp':
      case 'k':
        setCurrentRow(rows[i < 0 ? 0 : Math.max(0, i - 1)].id);
        return true;
      case 'ArrowRight':
      case 'l':
        if (!cur) return false;
        if (cur.hasKids && !cur.open) ctrl.toggleExpand(cur.id);
        else if (cur.hasKids && rows[i + 1]) setCurrentRow(rows[i + 1].id);
        return true;
      case 'ArrowLeft':
      case 'h': {
        if (!cur) return false;
        // ← collapses an expanded node first; h goes straight to the parent
        if (e.key === 'ArrowLeft' && cur.hasKids && cur.open) {
          ctrl.toggleExpand(cur.id);
        } else {
          const p = ctrl.index.get(cur.id)?.parent_id;
          if (p !== null && p !== undefined && rows.some((r) => r.id === p)) setCurrentRow(p);
        }
        return true;
      }
      case 'N':
        if (!cur || !onOpenSubtreeNotes) return false;
        onOpenSubtreeNotes(cur.id);
        return true;
      case 'Enter':
      case 'e':
        if (!cur) return false;
        openNotesEditor(cur.id);
        return true;
    }
    return false;
  }

  function handleTreeKeydown(e: KeyboardEvent) {
    const before = prevKey; // handleNavKey records this key
    if (!isEditableTarget(e.target) && handleNavKey(e)) {
      e.preventDefault();
      return;
    }
    if (e.key === '+' && !e.ctrlKey && !e.metaKey && !e.altKey && !ctrl.readonly) {
      if (isEditableTarget(e.target) || document.querySelector('[data-tn-modal]')) return;
      e.preventDefault();
      if (before === 'g') openFillDialog(); // g + : fill with a preview
      else void handleFillSeries();
      return;
    }
    if (e.key === 'F2' && !e.ctrlKey && !e.metaKey && !e.altKey && !ctrl.readonly) {
      if (isEditableTarget(e.target)) return;
      const targetId = onlySel?.id ?? (ctrl.current !== null && ctrl.index.isLive(ctrl.current) ? ctrl.current : null);
      if (targetId !== null) {
        e.preventDefault();
        startInlineRename(targetId);
      }
    }
  }

  // ---- Drag and drop --------------------------------------------------------

  function canDropIdsOn(ids: number[], targetId: number): boolean {
    if (ids.length === 0 || ctrl.readonly || filterState.active) return false;
    if (!ctrl.index.isLive(targetId)) return false;
    const blocked = new Set<number>(ids);
    if (blocked.has(targetId)) return false;
    for (const a of ctrl.index.ancestors(targetId)) {
      if (blocked.has(a)) return false;
    }
    return true;
  }

  function computeDropZone(e: DragEvent, el: HTMLElement): 'before' | 'inside' | 'after' {
    const rect = el.getBoundingClientRect();
    const frac = (e.clientY - rect.top) / Math.max(1, rect.height);
    if (frac < 0.25) return 'before';
    if (frac > 0.75) return 'after';
    return 'inside';
  }

  function handleRowDragStart(e: DragEvent, nid: number) {
    if (!ctrl.dragDrop || ctrl.readonly || filterState.active || editingNodeId === nid) {
      e.preventDefault();
      return;
    }
    const target = e.target as HTMLElement | null;
    if (target && target.closest('input, button, select, textarea, form')) {
      e.preventDefault();
      return;
    }
    const ids = ctrl.selection.has(nid) && liveSel.length > 0 ? [...liveSel] : [nid];
    dragIds = ctrl.index.topmost(ids);
    if (e.dataTransfer) {
      e.dataTransfer.effectAllowed = 'move';
      e.dataTransfer.setData('text/plain', dragIds.join(','));
    }
  }

  function handleRowDragOver(e: DragEvent, nid: number) {
    if (!ctrl.dragDrop) return;
    const ids = dragIds;
    if (!canDropIdsOn(ids, nid)) {
      if (dropTarget?.id === nid) dropTarget = null;
      return;
    }
    e.preventDefault();
    if (e.dataTransfer) e.dataTransfer.dropEffect = 'move';
    const zone = computeDropZone(e, e.currentTarget as HTMLElement);
    if (!dropTarget || dropTarget.id !== nid || dropTarget.zone !== zone) {
      dropTarget = { id: nid, zone };
    }
  }

  function handleRowDragLeave(e: DragEvent, nid: number) {
    const rel = e.relatedTarget as Node | null;
    if (rel && (e.currentTarget as HTMLElement).contains(rel)) return;
    if (dropTarget?.id === nid) dropTarget = null;
  }

  async function handleRowDrop(e: DragEvent, targetId: number) {
    if (!ctrl.dragDrop) return;
    e.preventDefault();
    let ids = dragIds;
    if (ids.length === 0 && e.dataTransfer) {
      const raw = e.dataTransfer.getData('text/plain') || '';
      ids = raw
        .split(',')
        .map((s) => Number(s.trim()))
        .filter((n) => Number.isFinite(n) && ctrl.index.isLive(n));
    }
    const zone =
      dropTarget && dropTarget.id === targetId
        ? dropTarget.zone
        : computeDropZone(e, e.currentTarget as HTMLElement);
    dragIds = [];
    dropTarget = null;
    if (!canDropIdsOn(ids, targetId)) return;

    const targetEntry = ctrl.index.get(targetId);
    if (!targetEntry) return;

    let newParent: number | null;
    let newPos: number | null;
    if (zone === 'inside') {
      newParent = targetId;
      newPos = null;
    } else if (zone === 'before') {
      newParent = targetEntry.parent_id;
      newPos = targetEntry.position;
    } else {
      newParent = targetEntry.parent_id;
      newPos = targetEntry.position + 1;
    }

    const moved = await ctrl.run(() => ctrl.client.moveNodes(ids, newParent, newPos), '');
    if (moved) {
      if (newParent !== null) ctrl.ensureExpanded([newParent]);
      ctrl.showToast('node.dropped',
        zone === 'inside'
          ? `moved ${moved.length} node(s) under ${targetEntry.name}`
          : `moved ${moved.length} node(s)`,
      );
    }
  }

  function handleRowDragEnd() {
    dragIds = [];
    dropTarget = null;
  }

  onMount(() => {
    document.addEventListener('keydown', handleTreeKeydown);
  });

  onDestroy(() => {
    document.removeEventListener('keydown', handleTreeKeydown);
    if (speakingVoiceId !== null) {
      stopSpeaking();
      speakingVoiceId = null;
    }
  });

  // Scroll current node into view ONLY when explicitly navigating back to tree
  $effect(() => {
    if (ctrl.shouldScrollCurrentIntoView) {
      ctrl.shouldScrollCurrentIntoView = false;
      void tick().then(() => {
        const el = document.querySelector('#tree .tn-current');
        if (el) {
          const r = el.getBoundingClientRect();
          if (r.top < 120 || r.bottom > window.innerHeight - 120) {
            el.scrollIntoView({ block: 'center' });
          }
        }
      });
    }
  });

  async function handleToggleCheck(nid: number, did: number, el?: HTMLInputElement) {
    const res = await ctrl.run(
      () =>
        ctrl.client.toggleFieldValue(nid, did, {
          onApplied: (nxt) => {
            if (el) el.checked = Boolean(nxt);
          },
        }),
      '',
    );
    if (res === null && el) {
      el.checked = !el.checked;
    }
  }

  async function handleSelectQuery(e: SubmitEvent, replace = false) {
    e.preventDefault();
    const q = stripQueryPrefix(selectQueryText);
    if (!q) {
      ctrl.showToast('query.empty', 'enter a query', true);
      return;
    }
    try {
      const ids = runQuery(ctrl.tables, q, { index: ctrl.index, root: hoistInfo?.id ?? null });
      if (ids.length === 0) {
        if (replace) {
          ctrl.replaceSelection([], ['selection.from_query', 'no nodes matched query (selection cleared)']);
        } else {
          ctrl.showToast(
            'selection.from_query',
            liveSel.length > 0 ? `no nodes matched query (${liveSel.length} still selected)` : 'no nodes matched query',
            true,
          );
        }
      } else if (replace) {
        ctrl.replaceSelection(ids, ['selection.from_query', `selected ${ids.length} node(s)`]);
      } else {
        ctrl.addToSelection(ids, ['selection.from_query', `selected ${ids.length} node(s)`]);
      }
    } catch (err) {
      ctrl.showToast('query.error', (err as Error).message, true);
    }
  }

  function applyToolbarQueryAsFilter() {
    const q = stripQueryPrefix(selectQueryText);
    if (!q) {
      ctrl.showToast('query.empty', 'enter a query to filter the tree', true);
      return;
    }
    onTreeFilterChange?.(q);
  }

  async function handleSaveTreeFilter(e: SubmitEvent) {
    e.preventDefault();
    const name = saveFilterName.trim();
    const query = stripQueryPrefix(ctrl.treeFilter);
    if (!name || !query) return;
    const res = await ctrl.run(() => ctrl.client.saveSearch(name, query), '');
    if (res) {
      saveFilterName = '';
      ctrl.showToast('search.saved', `saved search '${name}' (${res.hits.length} match(es))`);
    }
  }

  async function handleAddBottom(e: SubmitEvent) {
    e.preventDefault();
    const name = newNodeName.trim();
    if (!name) return;
    const addingUnderSel = bottomChildTarget !== null;
    const parentId = bottomChildTarget ? bottomChildTarget.id : (hoistInfo?.id ?? null);
    const typeId = allTypes.length > 1 && bottomAddTypeId ? Number(bottomAddTypeId) : null;
    const nid = await ctrl.run(
      () =>
        ctrl.client.createNode(name, { parentId, typeId }, {
          onApplied: (id) => {
            newNodeName = '';
            if (parentId !== null) ctrl.ensureExpanded([parentId]);
            if (!addingUnderSel) ctrl.current = id;
          },
        }),
      '',
    );
    if (nid === null && !newNodeName) {
      newNodeName = name;
    } else if (nid !== null && addingUnderSel) {
      await tick();
      bottomAddInputEl?.focus({ preventScroll: true });
    }
  }

  async function handleQuickAdd(e: SubmitEvent) {
    e.preventDefault();
    if (!onlySel) {
      ctrl.showToast(
        'node.add_child_needs_one',
        liveSel.length > 1
          ? `${liveSel.length} nodes selected — select just one node to add a child under it`
          : 'select exactly one node to add a child under it',
        true,
      );
      return;
    }
    const parentId = onlySel.id;
    const name = quickAddName.trim();
    const typeId = allTypes.length > 1 && quickAddTypeId ? Number(quickAddTypeId) : null;
    const nid = await ctrl.run(
      () =>
        ctrl.client.createNode(name, { parentId, typeId }, {
          onApplied: () => {
            quickAddName = '';
            ctrl.ensureExpanded([parentId]);
          },
        }),
      '',
    );
    if (nid !== null) {
      await tick();
      quickAddInputEl?.focus({ preventScroll: true });
    }
  }

  async function handleShiftSelected(delta: number) {
    if (liveSel.length === 0) {
      ctrl.showToast('selection.empty', 'nothing selected', true);
      return;
    }
    const ids = [...liveSel];
    const moved = await ctrl.run(() => ctrl.client.shiftNodes(ids, delta), '');
    ctrl.showToast('node.shifted', moved ? `moved ${delta < 0 ? 'up' : 'down'}` : "can't move further");
  }

  async function handleIndentSelected(outdent = false) {
    if (liveSel.length === 0) return;
    let ids = [...liveSel];
    const hoistId = hoistInfo?.id ?? null;
    if (outdent && hoistId !== null) {
      // never move a node out of the hoisted subtree (it would vanish from view)
      const kept = ids.filter((id) => ctrl.index.get(id)?.parent_id !== hoistId);
      if (kept.length < ids.length) ctrl.showToast('node.outdent_hoist', "can't outdent past the hoisted node", true);
      ids = kept;
      if (ids.length === 0) return;
    }
    await ctrl.run(() => {
      const label = `${outdent ? 'Outdent' : 'Indent'} ${ids.length} node(s)`;
      return outdent ? ctrl.client.outdentNodes(ids, { label }) : ctrl.client.indentNodes(ids, { label });
    }, outdent ? ['node.outdented', 'outdented selected'] : ['node.indented', 'indented selected']);
    if (!outdent) {
      const parents = ids
        .map((id) => ctrl.index.get(id)?.parent_id)
        .filter((p): p is number => p !== null && p !== undefined);
      ctrl.ensureExpanded(parents);
    }
  }

  async function handleCloneSelected(deep = true) {
    if (liveSel.length === 0) return;
    const roots = ctrl.index.topmost(liveSel);
    if (roots.length === 0) return;
    const first = ctrl.index.get(roots[0])!;
    const created = await ctrl.run(() => ctrl.client.cloneNodes(roots, first.parent_id, first.position + 1, deep), '');
    if (created) {
      ctrl.showToast('node.cloned', `cloned ${created.length} node(s)${deep ? '' : ' (shallow)'}`);
    }
  }

  /** The nodes a fill continues from: the selection in tree order, else the current node. */
  function fillTargets(): number[] {
    return liveSel.length > 0
      ? [...liveSel].sort((a, b) => ctrl.index.compareOrderKey(a, b))
      : ctrl.current !== null && ctrl.index.isLive(ctrl.current)
        ? [ctrl.current]
        : [];
  }

  /** Fill… / `g +`: the fill preview (step, today, up to today, several). */
  let fillDialogIds = $state<number[] | null>(null);

  function openFillDialog() {
    const ids = fillTargets();
    if (ids.length === 0) {
      ctrl.showToast('series.needs_node', 'select a node to fill a series from', true);
      return;
    }
    fillDialogIds = ids;
  }

  async function handleFillSeries() {
    const ids = fillTargets();
    if (ids.length === 0) {
      ctrl.showToast('series.needs_node', 'select a node to fill a series from', true);
      return;
    }
    const created = await ctrl.run(() => ctrl.client.fillSeries(ids), '');
    if (created) {
      ctrl.current = created.id;
      ctrl.showToast('series.added', `added '${created.name}'`);
    }
  }

  async function handleBulkTags(e: SubmitEvent) {
    e.preventDefault();
    if (liveSel.length === 0) return;
    const toks = bulkTagsInput.trim().split(/\s+/).filter(Boolean);
    if (toks.length === 0) {
      ctrl.showToast('tags.bulk_bad_input', 'enter +tag or -tag (e.g. +urgent -later)', true);
      return;
    }
    const add: string[] = [];
    const remove: string[] = [];
    for (const tok of toks) {
      if (tok.startsWith('-')) remove.push(tok.slice(1));
      else if (tok.startsWith('+')) add.push(tok.slice(1));
      else add.push(tok);
    }
    const ids = [...liveSel];
    const ok = await ctrl.run(() => ctrl.client.bulkEditTags(ids, add, remove), '');
    if (ok) {
      bulkTagsInput = '';
      ctrl.showToast('tags.bulk_updated', `updated tags on ${ids.length} node(s)`);
    }
  }

  async function handleSortChildren(e: SubmitEvent) {
    e.preventDefault();
    const targetParent = onlySel ? onlySel.id : hoistInfo?.id ?? null;
    const key = sortKey.trim() || 'name';
    const desc = sortDesc;
    const ok = await ctrl.run(() => ctrl.client.sortChildren(targetParent, key, desc), ['node.children_sorted', `sorted children by ${key}${desc ? ' (desc)' : ''}`]);
    if (ok !== null) sortOpen = false;
  }

  async function handlePasteOutline(e: SubmitEvent) {
    e.preventDefault();
    const text = pasteOutlineText;
    if (!text.trim()) {
      ctrl.showToast('paste.nothing', 'paste indented lines first', true);
      return;
    }
    const useSibling = !!onlySel && (pasteOutlineWhere === 'below' || pasteOutlineWhere === 'above');
    const created = useSibling
      ? await ctrl.run(
          () => ctrl.client.pasteOutline(text, null, { where: pasteOutlineWhere, targetId: onlySel!.id }),
          '',
        )
      : await ctrl.run(
          () => ctrl.client.pasteOutline(text, onlySel ? onlySel.id : hoistInfo?.id ?? null),
          '',
        );
    if (created) {
      if (!useSibling) {
        const targetParent = onlySel ? onlySel.id : hoistInfo?.id ?? null;
        if (targetParent !== null) ctrl.ensureExpanded([targetParent]);
      }
      pasteOutlineText = '';
      pasteOutlineOpen = false;
      ctrl.showToast('paste.done', `pasted ${created.length} top-level node(s)`);
    }
  }

  async function handleReadClipboardForPaste() {
    if (typeof navigator === 'undefined' || !navigator.clipboard || typeof navigator.clipboard.readText !== 'function') {
      ctrl.showToast('clipboard.failed', 'Clipboard reading is not available in this browser', true);
      return;
    }
    try {
      const text = await navigator.clipboard.readText();
      if (!text.trim()) {
        ctrl.showToast('paste.nothing', 'clipboard is empty', true);
        return;
      }
      pasteOutlineText = text;
    } catch {
      ctrl.showToast('clipboard.failed', 'Could not read clipboard (paste manually into the box)', true);
    }
  }

  function toggleRowField(name: string) {
    const cur = ctrl.rowFields;
    const exists = cur.some((f) => f.toLowerCase() === name.toLowerCase());
    if (exists) {
      ctrl.setRowFields(cur.filter((f) => f.toLowerCase() !== name.toLowerCase()));
    } else {
      ctrl.setRowFields([...cur, name]);
    }
  }

  async function handleDeleteSelected() {
    if (liveSel.length === 0) {
      ctrl.showToast('selection.empty', 'nothing selected', true);
      return;
    }
    if (!confirm(`Move ${liveSel.length} node(s) to trash?`)) return;
    const ids = [...liveSel];
    const ok = await ctrl.run(() => ctrl.client.trashNodes(ids), ['node.trashed', `moved ${ids.length} node(s) to trash`]);
    if (ok !== null) ctrl.selection = new Set();
  }

  async function handleMoveSelected(targetId: number | null) {
    if (liveSel.length === 0) return;
    const ids = [...liveSel];
    const where = targetId === null ? 'to top level' : `under ${ctrl.index.get(targetId)?.name ?? ''}`;
    const moved = await ctrl.run(() => ctrl.client.moveNodes(ids, targetId), '');
    if (moved) {
      if (targetId !== null) ctrl.ensureExpanded([targetId]);
      ctrl.selection = new Set();
      movePickQuery = '';
      ctrl.showToast('node.moved', `moved ${moved.length} node(s) ${where}`);
    }
  }

  /** The picker row's target: null = top level. */
  function movePickTarget(i: number): number | null | undefined {
    if (i === 0) return null;
    return movePickHits[i - 1]?.id;
  }

  function handleMovePickKeydown(e: KeyboardEvent) {
    const rows = movePickHits.length + 1;
    if (e.key === 'Escape') {
      e.preventDefault();
      movePickQuery = '';
    } else if (!movePickQuery.trim()) {
      return;
    } else if (e.key === 'ArrowDown') {
      e.preventDefault();
      movePickActive = (movePickActive + 1) % rows;
    } else if (e.key === 'ArrowUp') {
      e.preventDefault();
      movePickActive = movePickActive <= 0 ? rows - 1 : movePickActive - 1;
    } else if (e.key === 'Enter') {
      e.preventDefault();
      if (movePickActive < 0) {
        // first Enter highlights the best match, the second moves
        movePickActive = movePickHits.length > 0 ? 1 : 0;
        return;
      }
      const target = movePickTarget(movePickActive);
      if (target !== undefined) void handleMoveSelected(target);
    }
    if (movePickActive >= 0) {
      void tick().then(() => document.getElementById(`move-pick-${movePickActive}`)?.scrollIntoView({ block: 'nearest' }));
    }
  }

  async function handleMovePair() {
    const pair = movePair;
    if (!pair || pair.blocked) return;
    const moved = await ctrl.run(() => ctrl.client.moveNodes([pair.src.id], pair.dst.id), '');
    if (moved) {
      ctrl.ensureExpanded([pair.dst.id]);
      ctrl.selection = new Set();
      ctrl.showToast('node.moved', `moved ${pair.src.name} under ${pair.dst.name}`);
    }
  }

  async function handleBulkType(e: SubmitEvent) {
    e.preventDefault();
    if (liveSel.length === 0) {
      ctrl.showToast('selection.empty', 'nothing selected', true);
      return;
    }
    if (!bulkTypeId) {
      ctrl.showToast('type.choose', 'choose a type', true);
      return;
    }
    const tid = Number(bulkTypeId);
    const ids = [...liveSel];
    const tname = getType(ctrl.tables, tid).name;
    await ctrl.run(() => ctrl.client.changeNodeType(ids, tid), ['node.type_changed', `${ids.length} node(s) are now ${tname}`]);
  }

  async function handleBulkFieldAdd(e: SubmitEvent) {
    e.preventDefault();
    if (liveSel.length === 0) {
      ctrl.showToast('selection.empty', 'nothing selected', true);
      return;
    }
    const form = e.currentTarget as HTMLFormElement;
    const fd = new FormData(form);
    const name = String(fd.get('name') ?? '').trim();
    const kind = String(fd.get('kind') ?? 'string') as FieldKind;
    const value = String(fd.get('value') ?? '') || null;
    const opts: Record<string, unknown> = {};
    if (kind === 'enum') {
      const vals = String(fd.get('enum_values') ?? '')
        .split(',')
        .map((v) => v.trim())
        .filter(Boolean);
      if (vals.length === 0) {
        ctrl.showToast('field.enum_needs_values', 'enum fields need allowed values (comma-separated)', true);
        return;
      }
      opts.enum_values = vals;
    } else if (kind === 'checkbox' && fd.get('allow_cancelled')) {
      opts.allow_cancelled = true;
    }
    const ids = [...liveSel];
    const res = await ctrl.run(() => ctrl.client.addAdhocFieldToMany(ids, name, kind, value, opts), '');
    if (res) {
      form.reset();
      let msg = `added field '${name}' to ${res.added} node(s)`;
      if (res.skipped > 0) msg += `; ${res.skipped} already had a field of that name`;
      ctrl.showToast('field.bulk_added', msg);
    }
  }

  async function handleBulkFieldDeleteName(name: string, count: number, nonEmpty: number) {
    if (liveSel.length === 0) {
      ctrl.showToast('selection.empty', 'nothing selected', true);
      return;
    }
    const valNote = nonEmpty > 0 ? ` (${nonEmpty} with value${nonEmpty === 1 ? '' : 's'})` : '';
    if (
      !confirm(
        `Delete custom field '${name}' from ${count} selected node${count === 1 ? '' : 's'}${valNote}?`,
      )
    ) {
      return;
    }
    const ids = [...liveSel];
    const n = await ctrl.run(() => ctrl.client.deleteAdhocFieldFromMany(ids, name), '');
    if (n !== null) ctrl.showToast('field.bulk_deleted', `deleted field '${name}' from ${n} node(s)`);
  }
</script>

{#snippet addNodeForm()}
  <form class="flex gap-1 mt-2 w-full max-w-xl min-w-0" {...{ 'hx-post': 'node/new' }} onsubmit={handleAddBottom} data-bottom-add>
    <input
      bind:this={bottomAddInputEl}
      bind:value={newNodeName}
      name="name"
      required
      class="input input-sm input-bordered bg-black flex-1 min-w-0 w-full"
      placeholder={bottomChildTarget ? `Add child under ${bottomChildTarget.name}` : hoistInfo ? `New child under ${hoistInfo.name}` : 'New top-level node'}
      aria-label={bottomChildTarget ? `add child under ${bottomChildTarget.name}` : hoistInfo ? `new child under ${hoistInfo.name}` : 'new top-level node'}
    />
    {#if allTypes.length > 1}
      <select
        bind:value={bottomAddTypeId}
        name="type_id"
        class="select select-sm select-bordered bg-black max-w-[6.5rem] sm:max-w-[8rem] min-w-0 shrink"
        aria-label={bottomChildTarget ? 'type for new child' : 'type for new node'}
        title={bottomChildTarget ? 'Type for new child' : 'Type for new node'}
      >
        {#each allTypes as t (t.id)}<option value={String(t.id)}>{t.label}</option>{/each}
      </select>
    {/if}
    <button
      class="btn btn-sm btn-primary btn-square shrink-0"
      title={bottomChildTarget ? `Add child under ${bottomChildTarget.name}` : hoistInfo ? `Add child under ${hoistInfo.name}` : 'Add node'}
      aria-label={bottomChildTarget ? `Add child under ${bottomChildTarget.name}` : hoistInfo ? `Add child under ${hoistInfo.name}` : 'Add node'}
    ><Icons name="plus" /></button>
  </form>
{/snippet}


<div class="flex flex-col gap-2">
  {#if !focusMode && (favouriteNodes.length || pinnedSearches.length || pinnedVoices.length)}
    <div class="flex flex-wrap items-center gap-1" data-pinned-searches>
      {#each favouriteNodes as n (n.id)}
        <a
          href="todos?hoist={n.id}"
          class="badge badge-outline gap-1 hover:badge-primary no-underline"
          title="Quick todos: {ctrl.index.path(n.id)}"
          data-favourite-node={n.id}
          onclick={(e) => {
            if (e.button !== 0 || e.metaKey || e.ctrlKey || e.shiftKey || e.altKey) return;
            e.preventDefault();
            onOpenTodos(n.id);
          }}
        ><Icons name="star" />{n.name}</a>
      {/each}
      {#each pinnedSearches as p (p.id)}
        {#if p.viewMode === 'tree'}
          {@const active = stripQueryPrefix(ctrl.treeFilter) === stripQueryPrefix(p.query)}
          <a
            href="home?filter={encodeURIComponent(p.query)}"
            class="badge gap-1 no-underline {active ? 'badge-primary' : 'badge-outline hover:badge-primary'}"
            title={active ? `Clear tree filter: ?${p.query}` : `Filter tree: ?${p.query}`}
            aria-current={active ? 'true' : undefined}
            data-pinned-search={p.id}
            data-pinned-search-view="tree"
            onclick={(e) => {
              if (!onTreeFilterChange || e.button !== 0 || e.metaKey || e.ctrlKey || e.shiftKey || e.altKey) return;
              e.preventDefault();
              onTreeFilterChange(active ? '' : p.query);
            }}
          ><Icons name="star" />{p.name}<span class="opacity-60">{p.count}</span></a>
        {:else}
          <a
            href="search?id={p.id}"
            class="badge badge-outline gap-1 hover:badge-primary no-underline"
            title="Saved search: ?{p.query}"
            data-pinned-search={p.id}
            data-pinned-search-view="list"
            onclick={(e) => {
              if (!onOpenSearch || e.button !== 0 || e.metaKey || e.ctrlKey || e.shiftKey || e.altKey) return;
              e.preventDefault();
              onOpenSearch(p.id);
            }}
          ><Icons name="star" />{p.name}<span class="opacity-60">{p.count}</span></a>
        {/if}
      {/each}
      {#each pinnedVoices as pv (pv.row.id)}
        {@const speaking = speakingVoiceId === pv.row.id}
        <button
          type="button"
          class="badge gap-1 cursor-pointer {speaking ? 'badge-error' : 'badge-outline hover:badge-primary'}"
          title={speaking ? `Stop speaking '${pv.row.name}'` : `Speak voice readout: ${pv.row.query}`}
          aria-pressed={speaking ? 'true' : 'false'}
          data-pinned-voice={pv.row.id}
          onclick={() => togglePinnedVoice(pv.row)}
        ><Icons name="voice" />{pv.row.name}<span class="opacity-60">{speaking ? 'Stop' : pv.count}</span></button>
      {/each}
    </div>
  {/if}
  {#if hoistInfo}
    <div class="flex flex-wrap items-center gap-2 bg-neutral-950 border border-neutral-800 rounded px-2.5 py-1.5 text-sm">
      <span class="opacity-60"><Icons name="hoist" /></span>
      <div class="text-sm breadcrumbs py-0 flex-1 min-w-0">
        <ul>
          <li>
            <a
              href="home"
              class="opacity-70"
              onclick={(e) => {
                e.preventDefault();
                onHoist(null);
              }}
            >Tree</a>
          </li>
          {#each hoistInfo.path as p (p.id)}
            <li>
              <a
                href="home?hoist={p.id}"
                onclick={(e) => {
                  e.preventDefault();
                  onHoist(p.id);
                }}
              >{p.name}</a>
            </li>
          {/each}
          <li class="font-bold">
            <a
              href="node/{hoistInfo.id}"
              onclick={(e) => {
                e.preventDefault();
                onOpenNode(hoistInfo.id);
              }}
            >{hoistInfo.name}</a>
          </li>
        </ul>
      </div>
      <button
        type="button"
        class="btn btn-xs btn-ghost btn-square"
        onclick={() => ctrl.copyText(hoistInfo!.fullPath)}
        title="Copy path: {hoistInfo.fullPath}"
        aria-label="Copy path"
      ><Icons name="copy" /></button>
      <button
        type="button"
        class="btn btn-xs btn-ghost btn-square"
        onclick={() => onHoist(null)}
        title="Zoom out (full tree)"
        aria-label="Zoom out"
      ><Icons name="unhoist" /></button>
    </div>
    {#if quickTodos && !ctrl.readonly}
      {@render addNodeForm()}
    {/if}
  {/if}

  {#if !focusMode}
  <div
    data-tree-toolbar
    class="sticky top-14 z-20 bg-black/95 backdrop-blur border-b border-neutral-800/70 py-1 px-0.5 flex gap-1 flex-wrap items-center text-xs"
  >
    <button type="button" class="btn btn-xs btn-ghost btn-square" onclick={() => ctrl.expandAll()} title="Expand all" aria-label="Expand all"><Icons name="expand_all" /></button>
    <button type="button" class="btn btn-xs btn-ghost btn-square" onclick={() => ctrl.collapseAll()} title="Collapse all" aria-label="Collapse all"><Icons name="collapse_all" /></button>
    <button
      type="button"
      class="btn btn-xs btn-square {ctrl.wrap ? 'btn-active' : 'btn-ghost'}"
      onclick={onToggleWrap}
      title="Toggle word wrap"
      aria-label="Toggle word wrap"
      aria-pressed={ctrl.wrap ? 'true' : 'false'}
    ><Icons name="wrap" /></button>
    <button
      type="button"
      class="btn btn-xs btn-ghost"
      onclick={() => ctrl.selectAllVisible(treeData.rows.map((r) => r.id))}
      title="Select all visible rows"
    >All</button>
    <button
      type="button"
      class="btn btn-xs btn-ghost"
      onclick={() => ctrl.invertSelection(treeData.rows.map((r) => r.id))}
      title="Invert selection among visible rows"
    >Inv</button>
    {#if !ctrl.readonly}
      <button
        type="button"
        class="btn btn-xs {sortOpen ? 'btn-active' : 'btn-ghost'}"
        onclick={() => { sortOpen = !sortOpen; }}
        title="Sort children of {onlySel ? onlySel.name : hoistInfo ? hoistInfo.name : 'top level'}"
      >Sort</button>
      <button
        type="button"
        class="btn btn-xs {pasteOutlineOpen ? 'btn-active' : 'btn-ghost'}"
        onclick={() => { pasteOutlineOpen = !pasteOutlineOpen; }}
        title="Paste indented text outline as nodes"
      >Paste</button>
    {/if}
    {#if availableFieldNames.length > 0}
      <button
        type="button"
        class="btn btn-xs {rowFieldsOpen || ctrl.rowFields.length > 0 ? 'btn-active' : 'btn-ghost'}"
        onclick={() => { rowFieldsOpen = !rowFieldsOpen; }}
        title="Choose inline fields to show on tree rows"
      >Fields{#if ctrl.rowFields.length > 0} ({ctrl.rowFields.length}){/if}</button>
    {/if}
    <div class="flex items-center min-h-[1.75rem] flex-1 basis-full sm:basis-auto min-w-0 sm:min-w-[14rem] max-w-2xl">
      {#if onlySel && !ctrl.readonly}
        <div id="quick-add" class="flex-1 min-w-0 w-full">
          <form class="flex gap-1 items-center w-full min-w-0" onsubmit={handleQuickAdd}>
            <input
              bind:this={quickAddInputEl}
              bind:value={quickAddName}
              name="name"
              required
              class="input input-xs input-bordered bg-black flex-1 min-w-0 w-full h-7"
              placeholder="child of {onlySel.name}"
              aria-label="add child under selected"
              autocomplete="off"
            />
            {#if allTypes.length > 1}
              <select
                bind:value={quickAddTypeId}
                name="type_id"
                class="select select-xs select-bordered bg-black max-w-[6.5rem] sm:max-w-[8rem] min-w-0 shrink h-7"
                aria-label="type for new child"
                title="Type for new child"
              >
                {#each allTypes as t (t.id)}<option value={String(t.id)}>{t.label}</option>{/each}
              </select>
            {/if}
            <button type="submit" class="btn btn-xs btn-primary btn-square h-7 w-7 min-h-0 shrink-0" title="Add child" aria-label="Add child"><Icons name="plus" /></button>
          </form>
        </div>
      {:else}
        <form class="flex gap-1 items-center flex-1 min-w-0 w-full" onsubmit={(e) => handleSelectQuery(e, false)}>
          <QueryInput
            {ctrl}
            bind:value={selectQueryText}
            name="q"
            placeholder="select by query"
            ariaLabel="select by query"
            className="input input-xs input-bordered bg-black h-7"
            wrapperClass="flex-1 min-w-0 max-w-[14rem]"
          />
          <button type="submit" class="btn btn-xs btn-ghost h-7 min-h-0" title="Add query matches to selection">+Sel</button>
          <button
            type="button"
            class="btn btn-xs btn-ghost h-7 min-h-0"
            onclick={() => {
              const q = stripQueryPrefix(selectQueryText);
              if (!q) { ctrl.showToast('query.empty', 'enter a query', true); return; }
              try {
                const ids = runQuery(ctrl.tables, q, { index: ctrl.index, root: hoistInfo?.id ?? null });
                ctrl.replaceSelection(
                  ids,
                  ['selection.from_query', ids.length === 0 ? 'no nodes matched query (selection cleared)' : `selected ${ids.length} node(s)`],
                );
              } catch (err) {
                ctrl.showToast('query.error', (err as Error).message, true);
              }
            }}
            title="Replace selection with query matches"
          >=Sel</button>
          <button
            type="button"
            class="btn btn-xs btn-ghost h-7 min-h-0"
            onclick={applyToolbarQueryAsFilter}
            title="Filter tree view to matching nodes"
          >Filter</button>
        </form>
      {/if}
    </div>
  </div>

  {#if sortOpen && !onlySel && !ctrl.readonly}
    <form
      class="flex flex-wrap items-center gap-1.5 bg-neutral-950 border border-neutral-800 rounded px-2.5 py-1.5 text-xs"
      onsubmit={handleSortChildren}
      data-sort-children-bar
    >
      <span class="opacity-70">Sort children of <b>{hoistInfo ? hoistInfo.name : 'top level'}</b> by:</span>
      <select bind:value={sortKey} class="select select-xs select-bordered bg-black" aria-label="Sort key">
        <option value="name">name</option>
        <option value="type">type</option>
        <option value="created">created</option>
        <option value="modified">modified</option>
        {#each availableFieldNames as fn (fn)}
          <option value={fn}>field: {fn}</option>
        {/each}
      </select>
      <label class="label cursor-pointer gap-1 py-0">
        <input type="checkbox" bind:checked={sortDesc} class="checkbox checkbox-xs" />
        <span>descending</span>
      </label>
      <button type="submit" class="btn btn-xs btn-primary">Sort</button>
      <button type="button" class="btn btn-xs btn-ghost" onclick={() => { sortOpen = false; }}>Close</button>
    </form>
  {/if}

  {#if rowFieldsOpen && availableFieldNames.length > 0}
    <div
      class="flex flex-wrap items-center gap-1.5 bg-neutral-950 border border-neutral-800 rounded px-2.5 py-1.5 text-xs"
      data-row-fields-bar
    >
      <span class="opacity-70">Inline row fields:</span>
      {#each availableFieldNames as fn (fn)}
        {@const on = ctrl.rowFields.some((f) => f.toLowerCase() === fn.toLowerCase())}
        <button
          type="button"
          class="badge badge-sm cursor-pointer {on ? 'badge-primary' : 'badge-ghost opacity-70 hover:opacity-100'}"
          onclick={() => toggleRowField(fn)}
        >{fn}</button>
      {/each}
      {#if ctrl.rowFields.length > 0}
        <button type="button" class="btn btn-xs btn-ghost" onclick={() => ctrl.setRowFields([])}>Clear</button>
      {/if}
      <button type="button" class="btn btn-xs btn-ghost ml-auto" onclick={() => { rowFieldsOpen = false; }}>Done</button>
    </div>
  {/if}

  {#if pasteOutlineOpen && !ctrl.readonly}
    <form
      class="flex flex-col gap-1.5 bg-neutral-950 border border-neutral-800 rounded p-2.5 text-xs"
      onsubmit={handlePasteOutline}
      data-paste-outline-bar
    >
      <div class="flex flex-wrap items-center gap-1.5">
        {#if onlySel}
          <span class="opacity-70">Paste</span>
          <div class="join" role="group" aria-label="Paste placement">
            <button
              type="button"
              class="btn btn-xs join-item {pasteOutlineWhere === 'child' ? 'btn-primary' : 'btn-ghost border-neutral-700'}"
              data-paste-where="child"
              onclick={() => { pasteOutlineWhere = 'child'; }}
            >as children of</button>
            <button
              type="button"
              class="btn btn-xs join-item {pasteOutlineWhere === 'below' ? 'btn-primary' : 'btn-ghost border-neutral-700'}"
              data-paste-where="below"
              onclick={() => { pasteOutlineWhere = 'below'; }}
            >as siblings below</button>
            <button
              type="button"
              class="btn btn-xs join-item {pasteOutlineWhere === 'above' ? 'btn-primary' : 'btn-ghost border-neutral-700'}"
              data-paste-where="above"
              onclick={() => { pasteOutlineWhere = 'above'; }}
            >as siblings above</button>
          </div>
          <b>{onlySel.name}</b>
        {:else}
          <span class="opacity-70">
            Paste lines under <b>{hoistInfo ? hoistInfo.name : 'top level'}</b> (select one node to paste as siblings)
          </span>
        {/if}
      </div>
      <div class="opacity-50 text-[11px]">
        One node per line, indent to nest; optional <code>[ ]</code>, <code>[x]</code>, <code>[C]</code> checkboxes.
      </div>
      <textarea
        bind:value={pasteOutlineText}
        rows="4"
        class="textarea textarea-xs textarea-bordered bg-black font-mono"
        placeholder={'[ ] Task 1\n  Sub-item\n[x] Done task\n[C] Cancelled task'}
        aria-label="Paste outline text"
      ></textarea>
      <div class="flex flex-wrap gap-1.5">
        <button type="submit" class="btn btn-xs btn-primary">Paste as nodes</button>
        {#if typeof navigator !== 'undefined' && navigator.clipboard && typeof navigator.clipboard.readText === 'function'}
          <button
            type="button"
            class="btn btn-xs btn-ghost border border-neutral-700"
            data-paste-read-clipboard
            onclick={handleReadClipboardForPaste}
          >Read clipboard</button>
        {/if}
        <button type="button" class="btn btn-xs btn-ghost" onclick={() => { pasteOutlineOpen = false; }}>Cancel</button>
      </div>
    </form>
  {/if}
  {/if}

  {#if !focusMode && filterState.active}
    <div
      class="flex flex-col gap-1.5 bg-neutral-950 border border-info/40 rounded px-2.5 py-2 text-xs"
      data-tree-filter-bar
    >
      <div class="flex flex-wrap items-start gap-1.5">
        <span class="badge badge-info badge-xs shrink-0 mt-1">Filter</span>
        <QueryInput
          {ctrl}
          id="tree-filter-input"
          multiline
          rows={1}
          value={ctrl.treeFilter}
          onInput={(v) => onTreeFilterChange?.(v)}
          className="textarea textarea-xs textarea-bordered bg-black font-mono min-h-[1.75rem] py-0.5"
          wrapperClass="flex-1 min-w-[12rem]"
          placeholder="Filter query… e.g. (#work OR #home) completed=false"
          ariaLabel="Tree filter query"
        />
        {#if !filterState.error}
          <span class="opacity-70 whitespace-nowrap mt-0.5" data-tree-filter-count>
            {filterState.ids.length} match(es){#if filterState.sorted} · sorted{/if}
          </span>
          {#if filterState.ids.length > 0}
            <button
              type="button"
              class="btn btn-xs btn-ghost"
              onclick={() => ctrl.addToSelection(filterState.ids, ['selection.from_filter', `selected ${filterState.ids.length} node(s)`])}
            >Select all</button>
          {/if}
          {#if onOpenTags}
            <button
              type="button"
              class="btn btn-xs btn-ghost"
              onclick={() => onOpenTags(stripQueryPrefix(ctrl.treeFilter))}
            >Tags</button>
          {/if}
        {/if}
        <button
          type="button"
          class="btn btn-xs btn-ghost"
          onclick={() => onTreeFilterChange?.('')}
          title="Clear tree filter"
        >Clear</button>
      </div>
      {#if filterState.error}
        <div class="text-error" role="alert" data-tree-filter-error>{filterState.error}</div>
      {:else if !ctrl.readonly}
        <form class="flex flex-wrap items-center gap-1.5" onsubmit={handleSaveTreeFilter}>
          <input
            bind:value={saveFilterName}
            name="name"
            required
            class="input input-xs input-bordered bg-black w-48"
            placeholder="Save this filter as…"
            aria-label="Save tree filter name"
          />
          <button type="submit" class="btn btn-xs">Save filter</button>
        </form>
      {/if}
    </div>
  {/if}

  <div id="tree">
    <div id="sel-zone">
      {#if liveSel.length > 0}
        <div id="selection-bar" class="fixed bottom-0 inset-x-0 z-40 border-t border-neutral-700 bg-neutral-950/95 backdrop-blur">
          <div class="max-w-6xl mx-auto p-2 flex flex-col gap-2 text-sm">
            <form onsubmit={(e) => e.preventDefault()} class="flex flex-col gap-1" id="move-form">
              {#if movePair}
                <div class="flex items-center gap-1.5 min-w-0" data-move-pair>
                  <span class="opacity-60 shrink-0">Move</span>
                  <span class="truncate min-w-0 font-semibold" title={movePair.src.path} data-move-src>{movePair.src.name}</span>
                  <button
                    type="button"
                    class="btn btn-sm btn-ghost btn-square shrink-0"
                    onclick={() => { pairSwapped = !pairSwapped; }}
                    title="Swap: move {movePair.dst.name} into {movePair.src.name} instead"
                    aria-label="Swap source and destination"
                    data-move-swap
                  ><Icons name="swap" /></button>
                  <span class="opacity-60 shrink-0">into</span>
                  <span class="truncate min-w-0 font-semibold" title={movePair.dst.path} data-move-dst>{movePair.dst.name}</span>
                  <button
                    type="button"
                    class="btn btn-sm btn-primary btn-square shrink-0 ml-auto"
                    onclick={handleMovePair}
                    disabled={movePair.blocked || ctrl.readonly}
                    title={movePair.blocked
                      ? `${movePair.dst.name} is inside ${movePair.src.name}: swap to move it the other way`
                      : `Move ${movePair.src.name} into ${movePair.dst.name} (as its last child)`}
                    aria-label="Move source into destination"
                    data-move-pair-go
                  ><Icons name="move_into" /></button>
                </div>
              {:else if movePickQuery.trim()}
                <div id="pick-results" class="flex flex-col gap-1">
                  <ul
                    class="bg-black border border-neutral-700 rounded-box p-1 max-h-36 sm:max-h-60 overflow-y-auto overflow-x-hidden flex flex-col"
                    role="listbox"
                    aria-label="Move target"
                  >
                    {#each [{ id: null, name: '(top level)', path: '' }, ...movePickHits] as h, i (h.id ?? 'top')}
                      <li class="min-w-0">
                        <button
                          type="button"
                          id="move-pick-{i}"
                          role="option"
                          aria-selected={movePickActive === i}
                          class="w-full text-left px-3 py-2 rounded-lg min-w-0 block {movePickActive === i
                            ? 'bg-primary/20 ring-1 ring-primary'
                            : 'hover:bg-neutral-800'}"
                          onclick={() => { movePickActive = i; }}
                          ondblclick={() => void handleMoveSelected(h.id)}
                        >
                          <span class="block truncate">{h.name}</span>
                          {#if h.path && h.path !== h.name}
                            <span class="block truncate text-xs opacity-50">{h.path}</span>
                          {/if}
                        </button>
                      </li>
                    {/each}
                  </ul>
                  {#if movePickActive >= 0 && movePickTarget(movePickActive) !== undefined}
                    {@const target = movePickTarget(movePickActive)}
                    <button
                      type="button"
                      class="btn btn-sm btn-primary w-full min-w-0"
                      onclick={() => void handleMoveSelected(target!)}
                      data-move-confirm
                    >
                      <span class="truncate">
                        Move {liveSel.length} node(s) {target === null ? 'to top level' : `under ${ctrl.index.get(target!)?.name ?? ''}`}
                      </span>
                    </button>
                  {/if}
                </div>
              {/if}
              <div class="flex flex-wrap gap-2 items-center">
                <button
                  type="button"
                  class="btn btn-xs btn-ghost btn-square"
                  onclick={() => ctrl.clearSelection()}
                  title="Clear selection"
                  aria-label="Clear selection"
                ><Icons name="x_mark" /></button>
                <span class="font-bold whitespace-nowrap">{liveSel.length} selected</span>
                <div class="join">
                  <button
                    type="button"
                    id="selection-move-up"
                    class="btn btn-xs btn-square join-item"
                    onclick={() => handleShiftSelected(-1)}
                    title="Move selected up"
                    aria-label="Move selected up"
                  ><Icons name="arrow_up" /></button>
                  <button
                    type="button"
                    id="selection-move-down"
                    class="btn btn-xs btn-square join-item"
                    onclick={() => handleShiftSelected(1)}
                    title="Move selected down"
                    aria-label="Move selected down"
                  ><Icons name="arrow_down" /></button>
                  <button
                    type="button"
                    class="btn btn-xs join-item"
                    onclick={() => handleIndentSelected(true)}
                    title="Outdent selected"
                    aria-label="Outdent selected"
                  >⇤</button>
                  <button
                    type="button"
                    class="btn btn-xs join-item"
                    onclick={() => handleIndentSelected(false)}
                    title="Indent selected"
                    aria-label="Indent selected"
                  >⇥</button>
                </div>
                <div class="join">
                  <button
                    type="button"
                    class="btn btn-xs btn-ghost join-item"
                    onclick={() => ctrl.selectSubtree(liveSel)}
                    title="Include descendants of selected nodes"
                  >Subtree</button>
                  <button
                    type="button"
                    class="btn btn-xs btn-ghost join-item"
                    onclick={() => ctrl.expandSubtree(liveSel)}
                    title="Expand selected subtrees"
                  >Expand</button>
                  <button
                    type="button"
                    class="btn btn-xs btn-ghost join-item"
                    onclick={() => ctrl.collapseSubtree(liveSel)}
                    title="Collapse selected subtrees"
                  >Collapse</button>
                </div>
                <button
                  type="button"
                  id="selection-fill-series"
                  class="btn btn-xs btn-square"
                  onclick={handleFillSeries}
                  title="Fill series (+): add a sibling below continuing the name (next date, number…)"
                  aria-label="Fill series"
                ><Icons name="fill_series" /></button>
                {#if !ctrl.readonly}
                  <button
                    type="button"
                    id="selection-fill-series-preview"
                    class="btn btn-xs btn-ghost"
                    onclick={openFillDialog}
                    title="Fill… (g +): choose what to add: step the value, today, up to today, several"
                  >Fill…</button>
                {/if}
                <div class="join">
                  <button
                    type="button"
                    class="btn btn-xs btn-ghost join-item"
                    onclick={() => handleCloneSelected(true)}
                    title="Deep clone selected (with children)"
                  >Clone</button>
                  <button
                    type="button"
                    class="btn btn-xs btn-ghost join-item"
                    onclick={() => handleCloneSelected(false)}
                    title="Shallow clone selected (without children)"
                  >Shallow</button>
                </div>
                <button
                  type="button"
                  class="btn btn-xs btn-ghost"
                  onclick={() => ctrl.copyText(ops.exportSubtreeText(ctrl.index, liveSel))}
                  title="Copy selected subtree(s) as indented text"
                >Copy txt</button>
                {#if onlySel}
                  <button
                    type="button"
                    class="btn btn-xs btn-ghost btn-square"
                    onclick={() => onHoist(onlySel!.id)}
                    title="Zoom into {onlySel.name}"
                    aria-label="Zoom into {onlySel.name}"
                  ><Icons name="hoist" /></button>
                  <button
                    type="button"
                    class="btn btn-xs btn-ghost btn-square"
                    onclick={() => ctrl.copyText(onlySel!.path)}
                    title="Copy path: {onlySel.path}"
                    aria-label="Copy path"
                  ><Icons name="copy" /></button>
                  {#if !ctrl.readonly}
                    <button
                      type="button"
                      class="btn btn-xs {sortOpen ? 'btn-active' : 'btn-ghost'}"
                      onclick={() => { sortOpen = !sortOpen; }}
                      title="Sort children of {onlySel.name}"
                    >Sort</button>
                  {/if}
                {/if}
                <button
                  type="button"
                  class="btn btn-xs btn-error btn-outline btn-square"
                  onclick={handleDeleteSelected}
                  title="Delete selected"
                  aria-label="Delete selected"
                ><Icons name="trash" /></button>
                {#if !movePair}
                  <input
                    type="search"
                    bind:value={movePickQuery}
                    name="q"
                    class="input input-xs input-bordered bg-black flex-1 min-w-[12rem]"
                    placeholder="Move selected under… (type a name)"
                    autocomplete="off"
                    onkeydown={handleMovePickKeydown}
                    aria-label="Move selected under"
                  />
                {/if}
              </div>
            </form>

            {#if sortOpen && onlySel && !ctrl.readonly}
              <form
                class="flex flex-wrap items-center gap-1.5 border-t border-neutral-800 pt-1.5 text-xs"
                onsubmit={handleSortChildren}
                data-sort-children-bar
              >
                <span class="opacity-70">Sort children of <b>{onlySel.name}</b> by:</span>
                <select bind:value={sortKey} class="select select-xs select-bordered bg-black" aria-label="Sort key">
                  <option value="name">name</option>
                  <option value="type">type</option>
                  <option value="created">created</option>
                  <option value="modified">modified</option>
                  {#each availableFieldNames as fn (fn)}
                    <option value={fn}>field: {fn}</option>
                  {/each}
                </select>
                <label class="label cursor-pointer gap-1 py-0">
                  <input type="checkbox" bind:checked={sortDesc} class="checkbox checkbox-xs" />
                  <span>descending</span>
                </label>
                <button type="submit" class="btn btn-xs btn-primary">Sort</button>
                <button type="button" class="btn btn-xs btn-ghost" onclick={() => { sortOpen = false; }}>Close</button>
              </form>
            {/if}

            <div class="flex flex-wrap gap-2 items-center">
              <form class="flex gap-1 items-center flex-1 min-w-[14rem]" onsubmit={handleBulkType}>
                <select bind:value={bulkTypeId} name="type_id" class="select select-xs select-bordered bg-black flex-1" aria-label="type for selected">
                  <option value="">Change type of selected to…</option>
                  {#each allTypeOpts as t (t.id)}<option value={String(t.id)}>{t.label}</option>{/each}
                </select>
                <button class="btn btn-xs btn-square" title="Set type" aria-label="Set type"><Icons name="check" /></button>
              </form>
              <form class="flex gap-1 items-center flex-1 min-w-[13rem]" onsubmit={handleBulkTags}>
                <input
                  bind:value={bulkTagsInput}
                  class="input input-xs input-bordered bg-black flex-1"
                  placeholder="Bulk tags: +work -later"
                  aria-label="Bulk tags for selected"
                />
                <button type="submit" class="btn btn-xs" title="Apply bulk tags">Tag</button>
              </form>
              {#if !onlySel}
                <div class="text-xs opacity-60">Select just one node to add children under it quickly.</div>
              {/if}
            </div>

            {#if customFieldInfos.length > 0}
              <div class="flex flex-wrap gap-1.5 items-center text-xs" data-custom-fields-bar>
                <span class="opacity-60 whitespace-nowrap">Custom fields:</span>
                {#each customFieldInfos as cf (cf.name)}
                  <button
                    type="button"
                    class="badge badge-sm gap-1 cursor-pointer hover:bg-neutral-800 {cf.count === liveSel.length ? 'badge-outline border-neutral-700' : 'badge-ghost opacity-75'}"
                    onclick={() => handleBulkFieldDeleteName(cf.name, cf.count, cf.nonEmpty)}
                    title="Delete custom field '{cf.name}' from {cf.count} of {liveSel.length} selected node(s)"
                    aria-label="Delete field {cf.name}"
                  >
                    <span>{cf.name}</span>
                    {#if liveSel.length > 1}
                      <span class="opacity-60">{cf.count}/{liveSel.length}</span>
                    {/if}
                    <span class="text-error font-bold" aria-hidden="true">×</span>
                  </button>
                {/each}
              </div>
            {/if}

            <div class="flex flex-wrap gap-2 items-center">
              <form class="flex flex-wrap gap-1 items-center flex-1 min-w-[16rem]" onsubmit={handleBulkFieldAdd}>
                <input name="name" required class="input input-xs input-bordered bg-black w-32" placeholder="field name" aria-label="field name for selected" />
                <select name="kind" class="select select-xs select-bordered bg-black" aria-label="field kind for selected">
                  {#each ALL_KINDS as k}<option value={k}>{k}</option>{/each}
                </select>
                <input name="value" class="input input-xs input-bordered bg-black w-28" placeholder="value (optional)" aria-label="field value for selected" />
                <input name="enum_values" class="input input-xs input-bordered bg-black w-24" placeholder="enum: a, b" aria-label="enum values for selected" />
                <label class="label cursor-pointer gap-1 text-xs">
                  <input type="checkbox" name="allow_cancelled" class="checkbox checkbox-xs" aria-label="allow cancelled for selected" /> cancelled
                </label>
                <button class="btn btn-xs btn-square" title="Add field to all" aria-label="Add field to all"><Icons name="plus" /></button>
              </form>
            </div>
          </div>
        </div>
      {/if}
    </div>

    {#if treeData.total === 0}
      {#if filterState.active}
        {#if !filterState.error}
          <p class="opacity-60 p-2 text-sm">No nodes match this filter.</p>
        {/if}
      {:else}
        <p class="opacity-60 p-2 text-sm">Empty — add a node below.</p>
      {/if}
    {/if}

    <ul class="text-sm{ctrl.wrap ? ' tn-wrap' : ''}">
      {#each treeData.rows as r (r.id)}
        {@const dz = dropTarget && dropTarget.id === r.id ? dropTarget.zone : null}
        <li
          class="tn-row group flex items-center gap-1 rounded px-1 {r.current ? 'tn-current bg-primary/30' : r.selected ? 'bg-secondary/25' : ''} {r.isContext ? 'opacity-50' : ''} {dragIds.includes(r.id) ? 'opacity-40' : ''} {dz === 'before' ? 'border-t-2 border-primary' : dz === 'after' ? 'border-b-2 border-primary' : dz === 'inside' ? 'ring-1 ring-primary bg-primary/20' : ''}"
          id="row-{r.id}"
          data-node-id={r.id}
          data-drop-zone={dz ?? undefined}
          draggable={ctrl.dragDrop && !ctrl.readonly && !filterState.active && editingNodeId !== r.id}
          ondragstart={(e) => handleRowDragStart(e, r.id)}
          ondragover={(e) => handleRowDragOver(e, r.id)}
          ondragleave={(e) => handleRowDragLeave(e, r.id)}
          ondrop={(e) => handleRowDrop(e, r.id)}
          ondragend={handleRowDragEnd}
        >
          <input
            type="checkbox"
            class="checkbox checkbox-xs shrink-0"
            checked={r.selected}
            aria-label="select"
            onchange={() => ctrl.toggleSelect(r.id)}
          />
          <span class="shrink-0" style="width: {r.depth * 1.25}rem"></span>
          {#if r.hasKids}
            <button
              type="button"
              class="w-4 shrink-0 opacity-70"
              aria-label="toggle"
              onclick={() => ctrl.toggleExpand(r.id)}
            >{r.open ? '▾' : '▸'}</button>
          {:else}
            <span class="w-4 shrink-0"></span>
          {/if}
          {#if treeData.slots > 0}
            <span class="tn-checks shrink-0 flex justify-end gap-1" style="width: {treeData.slots * 1.5}rem">
              {#each r.checks as [did, fname, st] (did)}
                <input
                  type="checkbox"
                  class="checkbox checkbox-sm {st === CANCELLED ? 'checkbox-error tn-cancelled' : 'checkbox-success'} shrink-0"
                  checked={Boolean(st)}
                  title="{fname}{st === CANCELLED ? ' (cancelled)' : ''}"
                  aria-label={fname}
                  data-state={st === CANCELLED ? 'cancelled' : st ? 'checked' : 'unchecked'}
                  onchange={(e) => handleToggleCheck(r.id, did, e.currentTarget)}
                />
              {/each}
            </span>
          {/if}
          <!-- name + notes icon + tags: one line; flows as wrapping text in word-wrap mode -->
          <span class="tn-row-main flex items-center gap-1 flex-1 min-w-0">
            {#if editingNodeId === r.id}
              <form
                class="flex items-center gap-1 flex-1 min-w-0 max-w-lg"
                onsubmit={(e) => {
                  e.preventDefault();
                  void commitInlineRename(r.id);
                }}
              >
                <input
                  bind:this={editInputEl}
                  bind:value={editingName}
                  data-inline-rename-input
                  aria-label="Rename node"
                  class="input input-xs input-bordered bg-black flex-1 min-w-[8rem] h-6 min-h-0 px-1.5 text-sm"
                  onkeydown={(e) => {
                    if (e.key === 'Escape') {
                      e.preventDefault();
                      e.stopPropagation();
                      cancelInlineRename();
                    }
                  }}
                  onblur={() => void commitInlineRename(r.id)}
                />
                <button
                  type="submit"
                  class="btn btn-xs btn-primary btn-square h-6 w-6 min-h-0"
                  title="Save name"
                  aria-label="Save rename"
                  onmousedown={(e) => e.preventDefault()}
                ><Icons name="check" /></button>
                <button
                  type="button"
                  class="btn btn-xs btn-ghost btn-square h-6 w-6 min-h-0"
                  title="Cancel rename"
                  aria-label="Cancel rename"
                  onmousedown={(e) => {
                    e.preventDefault();
                    cancelInlineRename();
                  }}
                ><Icons name="x_mark" /></button>
              </form>
            {:else}
              <a
                class="tn-node-name {ctrl.dragDrop ? 'cursor-pointer' : 'cursor-text'} hover:underline truncate"
                href={ctrl.dragDrop ? `node/${r.id}` : undefined}
                draggable={ctrl.dragDrop ? undefined : false}
                style={r.color ? `color: ${r.color}` : undefined}
                onclick={(e) => {
                  if (!ctrl.dragDrop && window.getSelection()?.toString()) {
                    e.preventDefault();
                    return;
                  }
                  if (e.metaKey || e.ctrlKey || e.shiftKey) {
                    if (!ctrl.dragDrop) {
                      window.open(`node/${r.id}`, '_blank');
                    }
                    return;
                  }
                  e.preventDefault();
                  onOpenNode(r.id);
                }}
              >{#if r.icon}{r.icon} {/if}{r.name}</a>
              <a
                href="node/{r.id}/edit"
                class="btn btn-xs btn-ghost btn-square h-5 w-5 min-h-0 shrink-0 {r.hasNotes ? 'text-white opacity-100' : 'opacity-25 hover:opacity-70'}"
                title={r.hasNotes ? 'Edit notes (full screen)' : 'Add notes (full screen)'}
                aria-label="Edit notes"
                data-has-notes={r.hasNotes ? '1' : '0'}
                onclick={(e) => {
                  if (e.button !== 0 || e.metaKey || e.ctrlKey || e.shiftKey || e.altKey) return; // new tab
                  e.preventDefault();
                  ctrl.current = r.id;
                  openNotesEditor(r.id);
                }}
              ><Icons name="notes" /></a>
            {/if}
            {#if r.missingReq.length > 0}
              <span
                class="badge badge-error badge-xs font-bold shrink-0"
                data-missing-req
                title="Missing required field(s): {r.missingReq.join(', ')}"
              >!</span>
            {/if}
            {#if r.pathHint}
              <span class="text-xs opacity-45 truncate max-w-[14rem] shrink-0" title={r.pathHint}>{r.pathHint}</span>
            {/if}
            {#each r.inlineFields as [fname, fval] (fname)}
              <span class="text-xs opacity-65 shrink-0 font-mono" data-row-field={fname}>
                <span class="opacity-60">{fname}:</span>{fval}
              </span>
            {/each}
            {#if r.branch}
              <span class="badge badge-info badge-outline badge-xs shrink-0" title="Active branch">⎇ {r.branch}</span>
            {/if}
            {#each r.sheets as [did, sname] (did)}
              <a
                class="btn btn-xs btn-ghost px-1 min-h-0 h-5 opacity-70 hover:opacity-100 shrink-0"
                href="node/{r.id}/sheet/{did}"
                title="Open spreadsheet: {sname}"
                aria-label="Open spreadsheet {sname}"
                onclick={(e) => {
                  if (!e.metaKey && !e.ctrlKey && !e.shiftKey) {
                    e.preventDefault();
                    onOpenSheet(r.id, did);
                  }
                }}
              >⊞</a>
            {/each}
            {#each r.tags as t (t)}
              <button
                type="button"
                class="badge badge-ghost badge-xs shrink-0 cursor-pointer hover:badge-primary"
                title="Search #{t}"
                onclick={() => onSearchQuery?.(`?#${t}`)}
              >#{t}</button>
            {/each}
          </span>
        </li>
      {/each}
    </ul>

    {#if treeData.rows.length < treeData.total}
      <p class="text-xs opacity-60 p-2">
        Showing {treeData.rows.length} of {treeData.total} visible rows — collapse branches or search.
      </p>
    {/if}
  </div>

  {#if !quickTodos}
    {@render addNodeForm()}
  {/if}
</div>

{#if fillDialogIds}
  <FillSeriesDialog {ctrl} ids={fillDialogIds} onClose={() => { fillDialogIds = null; }} />
{/if}
