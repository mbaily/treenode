<script lang="ts">
  import { tick, untrack } from 'svelte';
  import type { DbController } from '../lib/controller.svelte';
  import {
    ALL_KINDS,
    CANCELLED,
    canonicalText,
    formatDatetimeLocalInput,
    formatFieldValue,
    formatLocalDateTime,
    ROLLUP_OPTIONS,
    type ParsedFieldDef,
  } from '../lib/domain/fields';
  import { fuzzySearchNodes } from '../lib/domain/fuzzy';
  import { renderMarkdown } from '../lib/domain/markdown';
  import * as ops from '../lib/domain/ops';
  import { rollups } from '../lib/domain/rollup';
  import { Sheet, sheetPreview, type SheetPreview } from '../lib/domain/sheet';
  import { getType, safeUrl, typeChain, typeOptions } from '../lib/domain/typesys';
  import { backlinks } from '../lib/domain/wikilinks';
  import type { FieldKind } from '../lib/types';
  import GoneView from './GoneView.svelte';
  import Icons from './Icons.svelte';
  import MarkdownReaderModal from './MarkdownReaderModal.svelte';
  import NodeVersioningSection from './NodeVersioningSection.svelte';

  interface Props {
    ctrl: DbController;
    nodeId: number;
    onOpenNode: (id: number) => void;
    onOpenSheet: (nid: number, did: number) => void;
    onHome: () => void;
    onRevealInTree: (id: number) => void;
    onHoist: (id: number) => void;
    onSearchQuery?: (q: string) => void;
    renderVersioning?: boolean;
  }

  let {
    ctrl,
    nodeId,
    onOpenNode,
    onOpenSheet,
    onHome,
    onRevealInTree,
    onHoist,
    onSearchQuery,
  }: Props = $props();

  // Keep HTML `value` attribute in sync with authoritative saved value (for CSS/Playwright selectors)
  function syncValueAttr(el: HTMLInputElement, val: string) {
    el.setAttribute('value', val);
    return {
      update(next: string) {
        el.setAttribute('value', next);
      },
    };
  }

  let isLive = $derived(ctrl.index.isLive(nodeId));
  let inactiveBranchName = $derived.by(() => {
    if (isLive || !ctrl.index.has(nodeId) || !ctrl.index.isInInactiveBranch(nodeId)) return null;
    let cur: number | null = nodeId;
    const seen = new Set<number>();
    while (cur !== null && !seen.has(cur)) {
      seen.add(cur);
      const r = ctrl.tables.node.find((n) => n.id === cur);
      if (!r) return null;
      if (r.branch_id !== null) {
        const b = ctrl.tables.node_branch.find((x) => x.id === r.branch_id);
        return b ? b.name : 'inactive';
      }
      cur = r.parent_id;
    }
    return 'inactive';
  });

  let node = $derived(isLive ? ctrl.tables.node.find((n) => n.id === nodeId) ?? null : null);

  // Dirty-protected form drafts
  let nameDraft = $state('');
  let nameDirty = $state(false);
  let notesDraft = $state('');
  let notesDirty = $state(false);
  let notesEditing = $state(false);
  let tagsDraft = $state('');
  let tagsDirty = $state(false);

  let newChildName = $state('');
  let newChildTypeId = $state('');
  let newSiblingName = $state('');
  let newSiblingTypeId = $state('');
  let newSiblingWhere = $state<'after' | 'before'>('after');
  let childSortKey = $state('name');
  let childSortDesc = $state(false);
  let openFieldEdits = $state<Set<number>>(new Set());
  let openFieldMoves = $state<Set<number>>(new Set());
  let openFieldPromotes = $state<Set<number>>(new Set());
  let promoteTargets = $state<Record<number, string>>({});
  let editingTextFields = $state<Set<number>>(new Set());
  let fieldMoveQueries = $state<Record<number, string>>({});
  let fieldDrafts = $state<Record<number, string>>({});
  let fieldDirty = $state<Set<number>>(new Set());
  let readerModal = $state<{ title: string; markdown: string } | null>(null);
  let ambiguousPicker = $state<{
    candidates: { id: number; name: string; path: string }[];
    scrollHeading?: string;
  } | null>(null);

  let lastNodeId = $state<number | null>(null);

  let nodeTypeAncestors = $derived(
    node ? typeChain(ctrl.tables, node.type_id).reverse() : [],
  );

  let path = $derived(
    node
      ? ctrl.index
          .ancestors(node.id)
          .reverse()
          .map((a) => ({ id: a, name: ctrl.index.get(a)!.name }))
      : [],
  );
  let fullPath = $derived(node ? ctrl.index.path(node.id) : '');
  let allTypeOpts = $derived(typeOptions(ctrl.tables));

  let effectiveTagEntries = $derived.by(() => {
    if (!node) return [] as [string, string[]][];
    const m = ops.effectiveTags(ctrl.tables, node.id);
    return [...m.entries()]
      .sort((a, b) => (a[0] < b[0] ? -1 : a[0] > b[0] ? 1 : 0))
      .map(([tag, s]): [string, string[]] => [tag, [...s].sort()]);
  });

  let manualTagsString = $derived(
    effectiveTagEntries
      .filter(([, srcs]) => srcs.includes('manual'))
      .map(([t]) => `#${t}`)
      .join(' '),
  );

  let hasNotes = $derived(Boolean(node && node.notes.trim() !== ''));
  let notesHtml = $derived(node && hasNotes ? renderMarkdown(node.notes, ctrl.index, node.id) : '');

  let bookmark = $derived(
    node
      ? ctrl.tables.bookmark
          .filter((b) => b.node_id === node.id)
          .sort((a, b) => a.position - b.position || a.id - b.id)[0] ?? null
      : null,
  );

  let nodeRollups = $derived(
    node ? rollups(ctrl.tables, node.id, ctrl.index).filter((r) => r.count > 0) : [],
  );

  let nodeBacklinks = $derived(
    node
      ? backlinks(ctrl.tables, node.id, ctrl.index).map((b) => ({
          id: b.sourceId,
          name: ctrl.index.get(b.sourceId)!.name,
          path: ctrl.index.path(b.sourceId),
          field: b.fieldName,
        }))
      : [],
  );

  let children = $derived(
    node
      ? ctrl.index.children(node.id).map((c) => ({ id: c, name: ctrl.index.get(c)!.name }))
      : [],
  );

  interface FieldRowVM {
    d: ParsedFieldDef;
    kind: FieldKind;
    has: boolean;
    raw: string;
    shown: string;
    value: unknown;
    inputType: string;
    step: string;
    missing: boolean;
    source: string;
    safeUrl: string | null;
    linkLive: boolean;
    sheetPreview: SheetPreview | null;
  }

  const INPUT_TYPES: Partial<Record<FieldKind, string>> = {
    integer: 'number',
    float: 'number',
    date: 'date',
    datetime: 'datetime-local',
    url: 'url',
  };

  let fields = $derived.by((): FieldRowVM[] => {
    if (!node) return [];
    const tables = ctrl.tables;
    const idx = ctrl.index;
    const vals = ops.nodeValues(tables, node.id);
    const missingIds = new Set(ops.missingRequired(tables, node.id).map((d) => d.id));
    return ops.nodeFields(tables, node.id).map((d) => {
      const has = vals.has(d.id);
      const v = vals.get(d.id);
      let raw = '';
      if (!has) {
        raw = '';
      } else if (d.kind === 'datetime' && v instanceof Date) {
        raw = formatDatetimeLocalInput(v);
      } else if (d.kind === 'node_link') {
        const lid = Number(v);
        raw = idx.isLive(lid) ? idx.path(lid) : `#${lid}`;
      } else {
        raw = canonicalText(d.kind, v);
      }

      let shown = '';
      if (has && d.kind === 'node_link') {
        const lid = Number(v);
        if (idx.isLive(lid)) shown = idx.path(lid);
        else shown = `#${lid} (not in tree)`;
      } else if (d.kind === 'spreadsheet') {
        shown = has ? formatFieldValue('spreadsheet', v) : 'empty sheet';
      } else {
        shown = has ? formatFieldValue(d.kind, v) : '';
      }

      let preview: SheetPreview | null = null;
      if (has && d.kind === 'spreadsheet') {
        try {
          preview = sheetPreview(Sheet.loads(String(v)));
        } catch {
          preview = null;
        }
      }

      return {
        d,
        kind: d.kind,
        has,
        raw,
        shown,
        value: v,
        inputType: INPUT_TYPES[d.kind] ?? 'text',
        step: d.kind === 'integer' ? '1' : 'any',
        missing: missingIds.has(d.id),
        source: d.is_adhoc ? 'ad-hoc' : getType(tables, d.owner_id).name,
        safeUrl: has && d.kind === 'url' ? safeUrl(raw) : null,
        linkLive: has && d.kind === 'node_link' && idx.isLive(Number(v)),
        sheetPreview: preview,
      };
    });
  });

  // Sync drafts cleanly when switching nodes or receiving external TUI updates
  $effect(() => {
    const n = node;
    const mTags = manualTagsString;
    const curFields = fields;
    if (!n) return;
    untrack(() => {
      ctrl.current = n.id;
      if (lastNodeId !== n.id) {
        lastNodeId = n.id;
        nameDraft = n.name;
        nameDirty = false;
        notesDraft = n.notes;
        notesDirty = false;
        notesEditing = n.notes.trim() === '';
        tagsDraft = mTags;
        tagsDirty = false;
        openFieldEdits = new Set();
        openFieldMoves = new Set();
        openFieldPromotes = new Set();
        promoteTargets = {};
        editingTextFields = new Set();
        ambiguousPicker = null;
        readerModal = null;
        fieldMoveQueries = {};
        newChildTypeId = String(ops.defaultChildType(ctrl.tables, n.id));
        const parId = ctrl.index.get(n.id)?.parent_id ?? null;
        newSiblingTypeId = String(ops.defaultChildType(ctrl.tables, parId));
        fieldDirty = new Set();
        const fd: Record<number, string> = {};
        for (const f of curFields) fd[f.d.id] = f.raw;
        fieldDrafts = fd;
      } else {
        if (!nameDirty) nameDraft = n.name;
        if (!notesDirty) notesDraft = n.notes;
        if (!tagsDirty) tagsDraft = mTags;
        const nextFd = { ...fieldDrafts };
        let changed = false;
        for (const f of curFields) {
          if (!fieldDirty.has(f.d.id) && nextFd[f.d.id] !== f.raw) {
            nextFd[f.d.id] = f.raw;
            changed = true;
          }
        }
        if (changed) fieldDrafts = nextFd;
      }
    });
  });

  // Handle pending wikilink heading scroll after navigation
  $effect(() => {
    const slug = ctrl.pendingScrollHeading;
    if (slug && node && hasNotes && !notesEditing) {
      untrack(() => {
        ctrl.pendingScrollHeading = null;
      });
      void tick().then(() => scrollToHeading(slug));
    }
  });

  function scrollToHeading(slug: string) {
    const el = document.querySelector(`[data-md-heading="${CSS.escape(slug)}"]`);
    if (el) el.scrollIntoView({ block: 'start', behavior: 'smooth' });
  }

  function openNodeWithHeading(id: number, scrollHeading?: string) {
    if (scrollHeading) ctrl.pendingScrollHeading = scrollHeading;
    onOpenNode(id);
  }

  function handleAmbiguousWikilink(candidateIds: number[], scrollHeading?: string) {
    const idx = ctrl.index;
    const candidates = candidateIds
      .filter((id) => idx.isLive(id))
      .map((id) => ({ id, name: idx.get(id)!.name, path: idx.path(id) }));
    if (candidates.length === 1) {
      openNodeWithHeading(candidates[0].id, scrollHeading);
    } else if (candidates.length > 1) {
      ambiguousPicker = { candidates, scrollHeading };
    }
  }

  async function handleBrokenWikilink(target: string, raw: string) {
    if (!node) return;
    if (ctrl.readonly) {
      ctrl.showToast(`Unresolved link: ${raw}`, true);
      return;
    }
    const clean = target.trim();
    if (!clean || clean.startsWith('#')) {
      ctrl.showToast(`Unresolved link: ${raw}`, true);
      return;
    }
    const isAbs = clean.startsWith('/');
    const body = (isAbs ? clean.slice(1) : clean).replace(/\/+$/, '');
    const parts = body.split('/').map((s) => s.trim()).filter(Boolean);
    if (parts.length === 0) return;
    const leafName = parts[parts.length - 1];
    const parentId = isAbs ? null : node.id;
    const whereLabel = isAbs ? 'at top level' : `under '${node.name}'`;
    if (!confirm(`Node '${leafName}' not found. Create '${leafName}' ${whereLabel} and open it?`)) {
      return;
    }
    const nid = await ctrl.mutate(
      `Create '${leafName}'`,
      (ctx) => {
        const id = ops.createNode(ctx, leafName, parentId, null, null);
        return { result: id, syncType: 'node.create', payload: { temp_id: id, name: leafName, parent_id: parentId } };
      },
      `created '${leafName}'`,
    );
    if (nid !== null) {
      const realId = ctrl.resolveId('node', nid);
      if (parentId !== null) ctrl.ensureExpanded([parentId]);
      onOpenNode(realId);
    }
  }

  function handleNotesPreviewClick(e: MouseEvent) {
    const target = e.target as HTMLElement | null;
    if (!target) return;
    const jump = target.closest('[data-md-jump]') as HTMLElement | null;
    if (jump && jump.dataset.mdJump) {
      e.preventDefault();
      scrollToHeading(jump.dataset.mdJump);
      return;
    }
    const wiki = target.closest('[data-wiki-node]') as HTMLElement | null;
    if (wiki && wiki.dataset.wikiNode) {
      e.preventDefault();
      openNodeWithHeading(Number(wiki.dataset.wikiNode), wiki.dataset.mdScroll || undefined);
      return;
    }
    const amb = target.closest('[data-wiki-candidates]') as HTMLElement | null;
    if (amb && amb.dataset.wikiCandidates) {
      e.preventDefault();
      const cands = amb.dataset.wikiCandidates
        .split(',')
        .map(Number)
        .filter((n) => Number.isFinite(n));
      handleAmbiguousWikilink(cands, amb.dataset.mdScroll || undefined);
      return;
    }
    const brk = target.closest('[data-wiki-broken]') as HTMLElement | null;
    if (brk && brk.dataset.wikiBroken) {
      e.preventDefault();
      void handleBrokenWikilink(brk.dataset.wikiBroken, brk.dataset.wikiRaw || `[[${brk.dataset.wikiBroken}]]`);
    }
  }

  // ---- Node Actions ---------------------------------------------------------

  async function handleRename(e: SubmitEvent) {
    e.preventDefault();
    if (!node) return;
    const nid = node.id;
    const next = nameDraft;
    const ok = await ctrl.mutate(
      `Rename to '${next}'`,
      (ctx) => {
        ops.renameNode(ctx, nid, next);
        return { result: true, syncType: 'node.rename', payload: { node_id: nid, name: next } };
      },
      'renamed',
    );
    if (ok) nameDirty = false;
  }

  async function handleSaveNotes(e: SubmitEvent) {
    e.preventDefault();
    if (!node) return;
    const nid = node.id;
    const clean = notesDraft.replace(/\r\n/g, '\n');
    const ok = await ctrl.mutate(
      'Edit notes',
      (ctx) => {
        ops.setNotes(ctx, nid, clean);
        return { result: true, syncType: 'node.set_notes', payload: { node_id: nid, notes: clean } };
      },
      'notes saved',
    );
    if (ok) {
      notesDirty = false;
      notesEditing = clean.trim() === '';
    }
  }

  async function handleSaveTags(e: SubmitEvent) {
    e.preventDefault();
    if (!node) return;
    const nid = node.id;
    const rawList = tagsDraft.trim().split(/\s+/).filter(Boolean);
    const ok = await ctrl.mutate(
      'Edit tags',
      (ctx) => {
        const diff = ops.setManualTags(ctx, nid, rawList);
        return {
          result: true,
          syncType: 'node.set_tags',
          payload: { node_id: nid, add: diff.add, remove: diff.remove },
        };
      },
      'tags saved',
    );
    if (ok) tagsDirty = false;
  }

  async function handleChangeType(val: string) {
    if (!node) return;
    const nid = node.id;
    const tid = Number(val);
    const tname = getType(ctrl.tables, tid).name;
    await ctrl.mutate(
      'Change type of 1 node',
      (ctx) => {
        ops.changeNodeType(ctx, [nid], tid);
        return { result: undefined, syncType: 'node.change_type', payload: { ids: [nid], type_id: tid } };
      },
      `type set to ${tname}`,
    );
  }

  async function handleMove(how: 'up' | 'down' | 'indent' | 'outdent') {
    if (!node) return;
    const nid = node.id;
    if (how === 'up' || how === 'down') {
      const delta = how === 'up' ? -1 : 1;
      let moved = false;
      await ctrl.mutate(
        how === 'up' ? 'Move up' : 'Move down',
        (ctx) => {
          moved = ops.shiftNodes(ctx, [nid], delta);
          return { result: moved, syncType: 'node.shift', payload: { ids: [nid], delta } };
        },
        '',
      );
      ctrl.showToast(moved ? `moved ${how}` : "can't move further");
    } else if (how === 'indent') {
      await ctrl.mutate(
        'Indent 1 node',
        (ctx) => {
          ops.indentNodes(ctx, [nid]);
          return { result: undefined, syncType: 'node.indent', payload: { ids: [nid] } };
        },
        'moved indent',
      );
      const p = ctrl.index.get(nid)?.parent_id;
      if (p !== null && p !== undefined) ctrl.ensureExpanded([p]);
    } else {
      await ctrl.mutate(
        'Outdent 1 node',
        (ctx) => {
          ops.outdentNodes(ctx, [nid]);
          return { result: undefined, syncType: 'node.outdent', payload: { ids: [nid] } };
        },
        'moved outdent',
      );
    }
  }

  async function handleClone(deep = true) {
    if (!node) return;
    const nid = node.id;
    const e = ctrl.index.get(nid)!;
    const created = await ctrl.mutate(
      'Clone 1 node',
      (ctx) => {
        const ids = ops.cloneNodes(ctx, [nid], e.parent_id, e.position + 1, deep);
        return {
          result: ids,
          syncType: 'node.clone',
          payload: { ids: [nid], parent_id: e.parent_id, position: e.position + 1, deep, temp_ids: ids },
        };
      },
      deep ? 'cloned' : 'cloned (shallow)',
    );
    if (created && created.length > 0) ctrl.current = ctrl.resolveId('node', created[0]);
  }

  async function handleDelete() {
    if (!node) return;
    if (!confirm(`Move '${node.name}' and everything below it to trash?`)) return;
    const nid = node.id;
    const ok = await ctrl.mutate(
      'Delete 1 node',
      (ctx) => {
        ops.trashNodes(ctx, [nid]);
        return { result: true, syncType: 'node.trash', payload: { ids: [nid] } };
      },
      'moved to trash',
    );
    if (ok) {
      if (ctrl.current === nid) ctrl.current = null;
      onHome();
    }
  }

  async function handleToggleBookmark() {
    if (!node) return;
    if (bookmark) {
      const bid = bookmark.id;
      await ctrl.mutate(
        'Delete bookmark',
        (ctx) => {
          ops.deleteBookmark(ctx, bid);
          return { result: undefined, syncType: 'bookmark.delete', payload: { bookmark_id: bid } };
        },
        'bookmark removed',
      );
    } else {
      const nid = node.id;
      const nname = node.name;
      await ctrl.mutate(
        'Set bookmark',
        (ctx) => {
          const bid = ops.setBookmark(ctx, nid);
          return { result: bid, syncType: 'bookmark.add', payload: { temp_id: bid, node_id: nid } };
        },
        `bookmarked '${nname}'`,
      );
    }
  }

  // ---- Field Actions --------------------------------------------------------

  async function handleFieldSave(f: FieldRowVM, e: SubmitEvent) {
    e.preventDefault();
    if (!node) return;
    const nid = node.id;
    const did = f.d.id;
    const raw = (fieldDrafts[did] ?? '').replace(/\r\n/g, '\n');
    if (raw.trim() === '' && f.kind !== 'text') {
      const ok = await ctrl.mutate(
        'Clear field',
        (ctx) => {
          ops.clearFieldValue(ctx, nid, did);
          return { result: true, syncType: 'field_value.clear', payload: { node_id: nid, def_id: did } };
        },
        `${f.d.name} cleared`,
      );
      if (ok) {
        const next = new Set(fieldDirty);
        next.delete(did);
        fieldDirty = next;
      }
      return;
    }
    if (raw === '' && f.kind === 'text') {
      const ok = await ctrl.mutate(
        'Clear field',
        (ctx) => {
          ops.clearFieldValue(ctx, nid, did);
          return { result: true, syncType: 'field_value.clear', payload: { node_id: nid, def_id: did } };
        },
        `${f.d.name} cleared`,
      );
      if (ok) {
        const next = new Set(fieldDirty);
        next.delete(did);
        fieldDirty = next;
      }
      return;
    }
    const ok = await ctrl.mutate(
      'Set field',
      (ctx) => {
        ops.setFieldValue(ctx, nid, did, raw);
        return {
          result: true,
          syncType: 'field_value.set',
          payload: { node_id: nid, def_id: did, value: raw },
        };
      },
      `${f.d.name} saved`,
    );
    if (ok) {
      const next = new Set(fieldDirty);
      next.delete(did);
      fieldDirty = next;
    }
  }

  async function handleFieldSetDirect(f: FieldRowVM, val: string) {
    if (!node) return;
    const nid = node.id;
    const did = f.d.id;
    await ctrl.mutate(
      'Set field',
      (ctx) => {
        ops.setFieldValue(ctx, nid, did, val);
        return {
          result: true,
          syncType: 'field_value.set',
          payload: { node_id: nid, def_id: did, value: val },
        };
      },
      `${f.d.name} saved`,
    );
  }

  async function handleFieldToggle(f: FieldRowVM, el?: HTMLInputElement) {
    if (!node) return;
    const nid = node.id;
    const did = f.d.id;
    const res = await ctrl.mutate(
      'Set field',
      (ctx) => {
        const nxt = ops.toggleFieldValue(ctx, nid, did);
        if (el) el.checked = Boolean(nxt);
        const raw = nxt === CANCELLED ? CANCELLED : nxt ? 'true' : 'false';
        return {
          result: nxt,
          syncType: 'field_value.set',
          payload: { node_id: nid, def_id: did, value: raw },
        };
      },
      '',
    );
    if (res === null && el) {
      el.checked = !el.checked;
    }
  }

  async function handleFieldClear(f: FieldRowVM) {
    if (!node) return;
    const nid = node.id;
    const did = f.d.id;
    await ctrl.mutate(
      'Clear field',
      (ctx) => {
        ops.clearFieldValue(ctx, nid, did);
        return { result: undefined, syncType: 'field_value.clear', payload: { node_id: nid, def_id: did } };
      },
      'cleared',
    );
  }

  async function handleFieldPromote(f: FieldRowVM, targetTypeId?: number) {
    const did = f.d.id;
    const tid = targetTypeId ?? (node ? node.type_id : undefined);
    const newId = await ctrl.mutate(
      'Promote field',
      (ctx) => {
        const id = ops.promoteField(ctx, did, tid);
        return {
          result: id,
          syncType: 'field_def.promote',
          payload: { temp_id: id, adhoc_def_id: did, ...(tid !== undefined ? { type_id: tid } : {}) },
        };
      },
      '',
    );
    if (newId !== null) {
      const realDefId = ctrl.resolveId('field_def', newId);
      const next = new Set(openFieldPromotes);
      next.delete(did);
      openFieldPromotes = next;
      const def = ctrl.tables.field_def.find((d) => d.id === realDefId);
      const tname = def ? getType(ctrl.tables, def.owner_id).name : 'type';
      ctrl.showToast(`'${f.d.name}' is now a field of ${tname}`);
    }
  }

  async function handleFieldDelete(f: FieldRowVM) {
    if (!confirm(`Delete field '${f.d.name}'?`)) return;
    const did = f.d.id;
    await ctrl.mutate(
      'Delete field',
      (ctx) => {
        ops.deleteFieldDef(ctx, did);
        return { result: undefined, syncType: 'field_def.delete', payload: { def_id: did } };
      },
      `deleted field '${f.d.name}'`,
    );
  }

  async function handleFieldEditDef(f: FieldRowVM, e: SubmitEvent) {
    e.preventDefault();
    const fd = new FormData(e.currentTarget as HTMLFormElement);
    const kind = String(fd.get('kind') ?? f.kind) as FieldKind;
    const name = String(fd.get('name') ?? f.d.name).trim() || f.d.name;
    const rl = String(fd.get('rollup') ?? '').trim();
    const opts: Record<string, unknown> = {
      required: Boolean(fd.get('required')),
      default_value: String(fd.get('default_value') ?? '').trim() || null,
      min_value: String(fd.get('min_value') ?? '').trim() || null,
      max_value: String(fd.get('max_value') ?? '').trim() || null,
      regex: String(fd.get('regex') ?? '').trim() || null,
      rollup: rl && rl !== 'none' ? rl : null,
      allow_cancelled: kind === 'checkbox' ? Boolean(fd.get('allow_cancelled')) : false,
      enum_values:
        kind === 'enum'
          ? String(fd.get('enum_values') ?? '')
              .split(',')
              .map((v) => v.trim())
              .filter(Boolean) || null
          : null,
    };
    const ok = await ctrl.mutate(
      'Edit field',
      (ctx) => {
        ops.updateFieldDef(ctx, f.d.id, { name, kind, opts });
        return { result: true, syncType: 'field_def.update', payload: { def_id: f.d.id, name, kind, ...opts } };
      },
      `updated field '${name}'`,
    );
    if (ok) {
      const next = new Set(openFieldEdits);
      next.delete(f.d.id);
      openFieldEdits = next;
    }
  }

  async function handleFieldMove(f: FieldRowVM, dstId: number) {
    if (!node) return;
    const nid = node.id;
    const dstName = ctrl.index.get(dstId)?.name ?? `#${dstId}`;
    const ok = await ctrl.mutate(
      'Move field',
      (ctx) => {
        const newDid = ops.moveFieldToNode(ctx, nid, f.d.id, dstId);
        return {
          result: newDid,
          syncType: 'field_def.move_to_node',
          payload: { src_node_id: nid, def_id: f.d.id, dst_node_id: dstId, temp_id: newDid },
        };
      },
      `moved '${f.d.name}' to ${dstName}`,
    );
    if (ok !== null) {
      const next = new Set(openFieldMoves);
      next.delete(f.d.id);
      openFieldMoves = next;
    }
  }

  async function handleAddField(e: SubmitEvent) {
    e.preventDefault();
    if (!node) return;
    const nid = node.id;
    const form = e.currentTarget as HTMLFormElement;
    const fd = new FormData(form);
    const name = String(fd.get('name') ?? '').trim();
    const kind = String(fd.get('kind') ?? 'string') as FieldKind;
    const val = String(fd.get('value') ?? '').replace(/\r\n/g, '\n').trim();
    const opts: Record<string, unknown> = {};
    if (kind === 'enum') {
      const vals = String(fd.get('enum_values') ?? '')
        .split(',')
        .map((v) => v.trim())
        .filter(Boolean);
      if (vals.length === 0) {
        ctrl.showToast('enum fields need allowed values (comma-separated)', true);
        return;
      }
      opts.enum_values = vals;
    } else if (kind === 'checkbox' && fd.get('allow_cancelled')) {
      opts.allow_cancelled = true;
    }
    const did = await ctrl.mutate(
      `Add field '${name}'`,
      (ctx) => {
        const id = ops.addFieldDef(ctx, 'node', nid, name, kind, opts);
        if (val) ops.setFieldValue(ctx, nid, id, val);
        return {
          result: id,
          syncType: 'field_def.add',
          payload: {
            temp_id: id,
            owner_kind: 'node',
            owner_id: nid,
            name,
            kind,
            value: val || undefined,
            ...opts,
          },
        };
      },
      `added field '${name}'`,
    );
    if (did !== null) form.reset();
  }

  async function handleAddChild(e: SubmitEvent) {
    e.preventDefault();
    if (!node) return;
    const nid = node.id;
    const name = newChildName.trim();
    if (!name) return;
    const typeId = allTypeOpts.length > 1 && newChildTypeId ? Number(newChildTypeId) : null;
    const cid = await ctrl.mutate(
      `Create '${name}'`,
      (ctx) => {
        const id = ops.createNode(ctx, name, nid, null, typeId);
        return {
          result: id,
          syncType: 'node.create',
          payload: { temp_id: id, name, parent_id: nid, ...(typeId !== null ? { type_id: typeId } : {}) },
        };
      },
      '',
    );
    if (cid !== null) {
      newChildName = '';
      ctrl.ensureExpanded([nid]);
    }
  }

  async function handleAddSibling(e: SubmitEvent) {
    e.preventDefault();
    if (!node) return;
    const nid = node.id;
    const entry = ctrl.index.get(nid)!;
    const name = newSiblingName.trim();
    if (!name) return;
    const pos = newSiblingWhere === 'before' ? entry.position : entry.position + 1;
    const typeId = allTypeOpts.length > 1 && newSiblingTypeId ? Number(newSiblingTypeId) : null;
    const sid = await ctrl.mutate(
      `Create '${name}'`,
      (ctx) => {
        const id = ops.createNode(ctx, name, entry.parent_id, pos, typeId);
        return {
          result: id,
          syncType: 'node.create',
          payload: {
            temp_id: id,
            name,
            parent_id: entry.parent_id,
            position: pos,
            ...(typeId !== null ? { type_id: typeId } : {}),
          },
        };
      },
      `created '${name}'`,
    );
    if (sid !== null) newSiblingName = '';
  }

  async function handleSortNodeChildren(e: SubmitEvent) {
    e.preventDefault();
    if (!node) return;
    const nid = node.id;
    const key = childSortKey.trim() || 'name';
    const desc = childSortDesc;
    await ctrl.mutate(
      `Sort by ${key}`,
      (ctx) => {
        ops.sortChildren(ctx, nid, key, desc);
        return {
          result: true,
          syncType: 'node.sort',
          payload: { parent_id: nid, key, descending: desc },
        };
      },
      `sorted children by ${key}${desc ? ' (desc)' : ''}`,
    );
  }

  function moveHitsFor(did: number) {
    const q = (fieldMoveQueries[did] ?? '').trim();
    if (!q || !node) return [];
    const idx = ctrl.index;
    return fuzzySearchNodes(idx, q, { exclude: new Set([node.id]) })
      .slice(0, 20)
      .map((i) => ({ id: i, name: idx.get(i)!.name, path: idx.path(i) }));
  }
</script>

{#if !node}
  <GoneView
    message={inactiveBranchName
      ? `This node is currently inside inactive branch '${inactiveBranchName}'.`
      : undefined}
    {onHome}
  />
{:else}
  <div class="flex flex-col gap-4 max-w-4xl">
    <div class="flex items-center gap-1">
      <button
        type="button"
        class="btn btn-sm btn-ghost btn-square shrink-0"
        onclick={() => onRevealInTree(node!.id)}
        title="Show in tree"
        aria-label="Show in tree"
      ><Icons name="tree" /></button>
      <button
        type="button"
        class="btn btn-sm btn-ghost btn-square shrink-0"
        onclick={() => onHoist(node!.id)}
        title="Zoom into this subtree"
        aria-label="Zoom into this subtree"
      ><Icons name="hoist" /></button>
      <button
        type="button"
        class="btn btn-sm btn-ghost btn-square shrink-0"
        onclick={() => ctrl.copyText(fullPath)}
        title="Copy path: {fullPath}"
        aria-label="Copy path"
      ><Icons name="copy" /></button>
      {#if !ctrl.readonly}
        {#if bookmark}
          <button
            type="button"
            class="btn btn-sm btn-ghost btn-square shrink-0 text-warning"
            onclick={handleToggleBookmark}
            title="Remove bookmark"
            aria-label="Remove bookmark"
          ><Icons name="bookmark_solid" /></button>
        {:else}
          <button
            type="button"
            class="btn btn-sm btn-ghost btn-square shrink-0"
            onclick={handleToggleBookmark}
            title="Bookmark this node"
            aria-label="Bookmark this node"
          ><Icons name="bookmark" /></button>
        {/if}
      {/if}
      <div class="text-sm breadcrumbs py-0 ml-1">
        <ul>
          <li>
            <a
              href="home"
              class="opacity-70"
              onclick={(e) => {
                e.preventDefault();
                onHome();
              }}
            >Tree</a>
          </li>
          {#each path as p (p.id)}
            <li>
              <a
                href="node/{p.id}"
                onclick={(e) => {
                  e.preventDefault();
                  onOpenNode(p.id);
                }}
              >{p.name}</a>
            </li>
          {/each}
          <li class="font-bold">{node.name}</li>
        </ul>
      </div>
    </div>

    <form class="flex gap-2" onsubmit={handleRename}>
      <input
        name="name"
        bind:value={nameDraft}
        use:syncValueAttr={node.name}
        oninput={() => { nameDirty = true; }}
        class="input input-bordered bg-black flex-1 text-lg font-bold"
        aria-label="name"
      />
      <button class="btn btn-primary">Rename</button>
    </form>

    <div class="flex flex-wrap gap-2 items-center">
      <select
        name="type_id"
        value={String(node.type_id)}
        onchange={(e) => handleChangeType((e.currentTarget as HTMLSelectElement).value)}
        class="select select-sm select-bordered bg-black"
        aria-label="type"
      >
        {#each allTypeOpts as t (t.id)}<option value={String(t.id)}>{t.label}</option>{/each}
      </select>
      <div class="join">
        <button type="button" class="btn btn-sm join-item" onclick={() => handleMove('up')} title="Move up">↑</button>
        <button type="button" class="btn btn-sm join-item" onclick={() => handleMove('down')} title="Move down">↓</button>
        <button type="button" class="btn btn-sm join-item" onclick={() => handleMove('outdent')} title="Outdent">⇤</button>
        <button type="button" class="btn btn-sm join-item" onclick={() => handleMove('indent')} title="Indent">⇥</button>
      </div>
      <button type="button" class="btn btn-sm" onclick={() => handleClone(true)}>Clone</button>
      <button type="button" class="btn btn-sm btn-ghost" onclick={() => handleClone(false)} title="Clone without children">Shallow clone</button>
      <button
        type="button"
        class="btn btn-sm btn-ghost"
        onclick={() => ctrl.copyText(ops.exportSubtreeText(ctrl.index, [node!.id]))}
        title="Copy subtree as indented text"
      >Copy txt</button>
      <button type="button" class="btn btn-sm btn-error btn-outline" onclick={handleDelete}>Delete</button>
      <span class="text-xs opacity-50 ml-auto">
        created {formatLocalDateTime(node.created_at)} · modified {formatLocalDateTime(node.modified_at)}
      </span>
    </div>

    <div class="flex flex-col gap-1">
      <div class="flex flex-wrap gap-1">
        {#each effectiveTagEntries as [tag, srcs] (tag)}
          <button
            type="button"
            class="badge cursor-pointer hover:opacity-80 {srcs.includes('manual') ? 'badge-primary' : 'badge-ghost'}"
            title="{srcs.join(', ')} — click to search #{tag}"
            onclick={() => onSearchQuery?.(`?#${tag}`)}
          >#{tag}</button>
        {/each}
      </div>
      <form class="flex gap-2" onsubmit={handleSaveTags}>
        <input
          name="tags"
          bind:value={tagsDraft}
          oninput={() => { tagsDirty = true; }}
          class="input input-sm input-bordered bg-black flex-1"
          placeholder="manual tags, e.g. #home #errand"
          aria-label="tags"
        />
        <button class="btn btn-sm">Save tags</button>
      </form>
    </div>

    <div class="flex flex-col gap-2" data-notes-box>
      <div class="flex items-center justify-between">
        <h3 class="font-bold">Notes</h3>
        {#if hasNotes}
          <div class="flex items-center gap-1">
            <button
              type="button"
              class="btn btn-xs btn-ghost"
              data-notes-reader
              onclick={() => { readerModal = { title: `${node!.name} — Notes`, markdown: node!.notes }; }}
              title="Open full-screen Markdown reader with TOC &amp; links"
            >Reader</button>
            <button
              type="button"
              class="btn btn-xs btn-ghost"
              data-notes-toggle
              onclick={() => { notesEditing = !notesEditing; }}
            >{notesEditing ? 'Preview' : 'Edit'}</button>
          </div>
        {/if}
      </div>
      {#if hasNotes && !notesEditing}
        <!-- svelte-ignore a11y_click_events_have_key_events, a11y_no_static_element_interactions -->
        <div
          class="tn-md border border-neutral-800 rounded p-3 bg-neutral-950 text-sm"
          data-notes-preview
          onclick={handleNotesPreviewClick}
        >
          {@html notesHtml}
        </div>
      {/if}
      <form
        class="flex flex-col gap-2"
        class:hidden={hasNotes && !notesEditing}
        data-notes-form
        onsubmit={handleSaveNotes}
      >
        <textarea
          name="notes"
          rows="6"
          bind:value={notesDraft}
          oninput={() => { notesDirty = true; }}
          class="textarea textarea-bordered bg-black font-mono text-sm"
          placeholder="Notes (Markdown supported; #hashtags are picked up)"
          aria-label="notes"
        ></textarea>
        <div class="flex gap-2">
          <button class="btn btn-sm self-start">Save notes</button>
          {#if hasNotes}
            <button
              type="button"
              class="btn btn-sm btn-ghost"
              data-notes-toggle
              onclick={() => { notesEditing = false; }}
            >Preview</button>
          {/if}
        </div>
      </form>
    </div>

    <div>
      <h3 class="font-bold mb-2">Fields</h3>
      <table class="table table-sm">
        <tbody>
          {#each fields as f (f.d.id)}
            <tr>
              <td class="w-48 align-top">
                <div class="font-semibold">
                  {f.d.name}{#if f.d.required} <span class="text-error">*</span>{/if}
                </div>
                <div class="text-xs opacity-50">{f.kind} · {f.source}</div>
              </td>
              <td>
                {#if f.kind === 'checkbox' && (f.d.allow_cancelled || f.value === CANCELLED)}
                  <div class="flex items-center gap-2">
                    <input
                      type="checkbox"
                      class="checkbox checkbox-sm {f.value === CANCELLED ? 'checkbox-error tn-cancelled' : 'checkbox-success'}"
                      checked={Boolean(f.value)}
                      aria-label={f.d.name}
                      data-state={f.value === CANCELLED ? 'cancelled' : f.value ? 'checked' : 'unchecked'}
                      onchange={(e) => handleFieldToggle(f, e.currentTarget)}
                    />
                    <div class="join">
                      <button type="button" class="btn btn-xs join-item {!f.value ? 'btn-active' : ''}" onclick={() => handleFieldSetDirect(f, 'false')}>Unchecked</button>
                      <button type="button" class="btn btn-xs join-item {f.value === true ? 'btn-success' : ''}" onclick={() => handleFieldSetDirect(f, 'true')}>Checked</button>
                      {#if f.d.allow_cancelled}
                        <button type="button" class="btn btn-xs join-item {f.value === CANCELLED ? 'btn-error' : ''}" onclick={() => handleFieldSetDirect(f, CANCELLED)}>Cancelled</button>
                      {/if}
                    </div>
                  </div>
                {:else if f.kind === 'boolean' || f.kind === 'checkbox'}
                  <input
                    type="checkbox"
                    class="toggle toggle-sm"
                    checked={Boolean(f.value)}
                    aria-label={f.d.name}
                    onchange={(e) => handleFieldToggle(f, e.currentTarget)}
                  />
                {:else if f.kind === 'spreadsheet'}
                  <div class="flex flex-col gap-2">
                    <div class="flex items-center gap-2">
                      <a
                        class="btn btn-sm btn-primary"
                        href="node/{node.id}/sheet/{f.d.id}"
                        aria-label="Open {f.d.name}"
                        onclick={(e) => {
                          if (!e.metaKey && !e.ctrlKey && !e.shiftKey) {
                            e.preventDefault();
                            onOpenSheet(node!.id, f.d.id);
                          }
                        }}
                      >⊞ Open spreadsheet</a>
                      <span class="text-xs opacity-60">{f.shown}</span>
                    </div>
                    {#if f.sheetPreview}
                      <div class="overflow-x-auto max-w-xl">
                        <table class="tn-sheet-preview">
                          <thead>
                            <tr>
                              <th></th>
                              {#each f.sheetPreview.cols as col}<th>{col}</th>{/each}
                            </tr>
                          </thead>
                          <tbody>
                            {#each f.sheetPreview.rows as row, rIdx}
                              <tr>
                                <th>{rIdx + 1}</th>
                                {#each row as cell}
                                  <td
                                    class:tn-cell-err={cell.is_error}
                                    class:tn-cell-formula={!cell.is_error && cell.is_formula}
                                    class:tn-cell-num={!cell.is_error && !cell.is_formula && cell.is_number}
                                    class:tn-align-r={cell.is_number}
                                  >{cell.display}</td>
                                {/each}
                              </tr>
                            {/each}
                          </tbody>
                        </table>
                        {#if f.sheetPreview.truncated}
                          <div class="text-xs opacity-50 mt-0.5">Preview truncated — open spreadsheet to view all cells.</div>
                        {/if}
                      </div>
                    {/if}
                  </div>
                {:else if f.kind === 'text'}
                  {@const hasTextVal = f.has && f.raw.trim() !== ''}
                  {@const isEditingText = !hasTextVal || editingTextFields.has(f.d.id)}
                  <div class="flex flex-col gap-1.5" data-text-field={f.d.id}>
                    {#if hasTextVal}
                      <div class="flex items-center gap-1 justify-end">
                        <button
                          type="button"
                          class="btn btn-xs btn-ghost"
                          onclick={() => { readerModal = { title: `${node!.name} — ${f.d.name}`, markdown: f.raw }; }}
                          title="Open full-screen Markdown reader"
                        >Reader</button>
                        <button
                          type="button"
                          class="btn btn-xs btn-ghost"
                          data-text-field-toggle={f.d.id}
                          onclick={() => {
                            const next = new Set(editingTextFields);
                            if (next.has(f.d.id)) next.delete(f.d.id);
                            else next.add(f.d.id);
                            editingTextFields = next;
                          }}
                        >{isEditingText ? 'Preview' : 'Edit'}</button>
                      </div>
                    {/if}
                    {#if hasTextVal && !isEditingText}
                      <!-- svelte-ignore a11y_click_events_have_key_events, a11y_no_static_element_interactions -->
                      <div
                        class="tn-md border border-neutral-800 rounded p-2.5 bg-neutral-950 text-sm"
                        data-text-field-preview={f.d.id}
                        onclick={handleNotesPreviewClick}
                      >
                        {@html renderMarkdown(f.raw, ctrl.index, node.id)}
                      </div>
                    {/if}
                    <form
                      class="flex gap-1 items-start"
                      class:hidden={hasTextVal && !isEditingText}
                      onsubmit={async (e) => {
                        await handleFieldSave(f, e);
                        const next = new Set(editingTextFields);
                        next.delete(f.d.id);
                        editingTextFields = next;
                      }}
                    >
                      <textarea
                        name="value"
                        rows="3"
                        bind:value={fieldDrafts[f.d.id]}
                        oninput={() => { fieldDirty = new Set([...fieldDirty, f.d.id]); }}
                        class="textarea textarea-sm textarea-bordered bg-black flex-1 font-mono"
                        aria-label={f.d.name}
                      ></textarea>
                      <button class="btn btn-sm">Save</button>
                    </form>
                  </div>
                {:else}
                  <form class="flex gap-1 items-start" onsubmit={(e) => handleFieldSave(f, e)}>
                    {#if f.kind === 'enum' && f.d.enum_values}
                      <select
                        name="value"
                        bind:value={fieldDrafts[f.d.id]}
                        onchange={() => { fieldDirty = new Set([...fieldDirty, f.d.id]); }}
                        class="select select-sm select-bordered bg-black"
                        aria-label={f.d.name}
                      >
                        <option value="">—</option>
                        {#each f.d.enum_values as v}<option value={v}>{v}</option>{/each}
                      </select>
                    {:else}
                      <input
                        name="value"
                        type={f.inputType}
                        step={f.inputType === 'number' ? f.step : undefined}
                        bind:value={fieldDrafts[f.d.id]}
                        oninput={() => { fieldDirty = new Set([...fieldDirty, f.d.id]); }}
                        class="input input-sm input-bordered bg-black flex-1"
                        aria-label={f.d.name}
                        placeholder={f.kind === 'currency'
                          ? 'amount [CODE]'
                          : f.kind === 'node_link'
                            ? 'path, name or #id'
                            : ''}
                      />
                    {/if}
                    <button class="btn btn-sm">Save</button>
                  </form>
                {/if}

                <div class="text-xs mt-1 flex flex-wrap gap-2">
                  {#if f.missing}<span class="text-error">required</span>{/if}
                  {#if f.linkLive}
                    <a
                      class="link"
                      href="node/{f.value}"
                      onclick={(e) => {
                        e.preventDefault();
                        onOpenNode(Number(f.value));
                      }}
                    >→ {f.shown}</a>
                  {/if}
                  {#if f.safeUrl}
                    <a class="link" href={f.safeUrl} target="_blank" rel="noopener noreferrer">open ↗</a>
                  {/if}
                  {#if f.has && !f.d.required}
                    <a class="link opacity-60" href="#clr-{f.d.id}" onclick={(e) => { e.preventDefault(); void handleFieldClear(f); }}>clear</a>
                  {/if}
                  {#if (f.d.is_adhoc || (f.has && !f.d.required)) && !ctrl.readonly}
                    <a
                      class="link opacity-60"
                      href="#mv-{f.d.id}"
                      data-field-move-toggle={f.d.id}
                      title="Move this field to another node"
                      onclick={(e) => {
                        e.preventDefault();
                        const next = new Set(openFieldMoves);
                        if (next.has(f.d.id)) next.delete(f.d.id);
                        else next.add(f.d.id);
                        openFieldMoves = next;
                      }}
                    >move to node</a>
                  {/if}
                  {#if f.d.is_adhoc}
                    {#if !ctrl.readonly}
                      <a
                        class="link opacity-60"
                        href="#ed-{f.d.id}"
                        title="Edit field name, kind, or constraints"
                        onclick={(e) => {
                          e.preventDefault();
                          const next = new Set(openFieldEdits);
                          if (next.has(f.d.id)) next.delete(f.d.id);
                          else next.add(f.d.id);
                          openFieldEdits = next;
                        }}
                      >edit def</a>
                    {/if}
                    <a
                      class="link opacity-60"
                      href="#prom-{f.d.id}"
                      title="Make this a field of the node's type (or an ancestor type)"
                      onclick={(e) => {
                        e.preventDefault();
                        if (nodeTypeAncestors.length > 1) {
                          const next = new Set(openFieldPromotes);
                          if (next.has(f.d.id)) {
                            next.delete(f.d.id);
                          } else {
                            next.add(f.d.id);
                            promoteTargets = { ...promoteTargets, [f.d.id]: String(node!.type_id) };
                          }
                          openFieldPromotes = next;
                        } else {
                          void handleFieldPromote(f);
                        }
                      }}
                    >promote to type</a>
                    <a class="link text-error opacity-70" href="#del-{f.d.id}" onclick={(e) => { e.preventDefault(); void handleFieldDelete(f); }}>delete field</a>
                  {/if}
                </div>

                {#if f.d.is_adhoc && !ctrl.readonly && openFieldPromotes.has(f.d.id)}
                  <form
                    class="mt-1.5 flex flex-wrap gap-1 items-center text-xs p-2 border border-neutral-800 rounded bg-neutral-950"
                    onsubmit={(e) => {
                      e.preventDefault();
                      void handleFieldPromote(f, Number(promoteTargets[f.d.id] || node!.type_id));
                    }}
                  >
                    <span class="opacity-70">Promote '{f.d.name}' to:</span>
                    <select
                      bind:value={promoteTargets[f.d.id]}
                      class="select select-xs select-bordered bg-black"
                      aria-label="Target type for promoting {f.d.name}"
                    >
                      {#each nodeTypeAncestors as t (t.id)}
                        <option value={String(t.id)}>{t.name}{t.id === node.type_id ? ' (current)' : ''}</option>
                      {/each}
                    </select>
                    <button type="submit" class="btn btn-xs btn-primary">Promote</button>
                    <button
                      type="button"
                      class="btn btn-xs btn-ghost"
                      onclick={() => {
                        const next = new Set(openFieldPromotes);
                        next.delete(f.d.id);
                        openFieldPromotes = next;
                      }}
                    >Cancel</button>
                  </form>
                {/if}

                {#if f.d.is_adhoc && !ctrl.readonly && openFieldEdits.has(f.d.id)}
                  <div class="mt-2 p-2 border border-neutral-800 rounded bg-neutral-950" id="field-edit-box-{f.d.id}">
                    <form class="flex flex-wrap gap-1 items-center text-xs" onsubmit={(e) => handleFieldEditDef(f, e)}>
                      <input name="name" value={f.d.name} required class="input input-xs input-bordered bg-black w-32" placeholder="name" aria-label="Field name" />
                      <select name="kind" value={f.kind} class="select select-xs select-bordered bg-black" aria-label="Field kind">
                        {#each ALL_KINDS as k}<option value={k}>{k}</option>{/each}
                      </select>
                      <input name="default_value" value={f.d.default_value ?? ''} class="input input-xs input-bordered bg-black w-24" placeholder="default" />
                      <input name="min_value" value={f.d.min_value ?? ''} class="input input-xs input-bordered bg-black w-20" placeholder="min" />
                      <input name="max_value" value={f.d.max_value ?? ''} class="input input-xs input-bordered bg-black w-20" placeholder="max" />
                      <input name="regex" value={f.d.regex ?? ''} class="input input-xs input-bordered bg-black w-28 font-mono" placeholder="regex" />
                      <input name="enum_values" value={f.d.enum_values ? f.d.enum_values.join(', ') : ''} class="input input-xs input-bordered bg-black w-28" placeholder="enum: a, b" />
                      <select name="rollup" value={f.d.rollup ?? 'none'} class="select select-xs select-bordered bg-black" aria-label="Rollup">
                        {#each ROLLUP_OPTIONS as rl}<option value={rl}>rollup: {rl}</option>{/each}
                      </select>
                      <label class="label cursor-pointer gap-1"><input type="checkbox" name="required" class="checkbox checkbox-xs" checked={f.d.required} /> req</label>
                      <label class="label cursor-pointer gap-1"><input type="checkbox" name="allow_cancelled" class="checkbox checkbox-xs" checked={f.d.allow_cancelled} /> allow cancelled</label>
                      <button class="btn btn-xs btn-primary">Save def</button>
                    </form>
                  </div>
                {/if}

                {#if (f.d.is_adhoc || (f.has && !f.d.required)) && !ctrl.readonly && openFieldMoves.has(f.d.id)}
                  <div class="mt-1" id="field-move-box-{f.d.id}">
                    <form onsubmit={(e) => e.preventDefault()} class="flex gap-1 items-center">
                      <input
                        type="search"
                        bind:value={fieldMoveQueries[f.d.id]}
                        name="q"
                        class="input input-xs input-bordered bg-black w-56"
                        placeholder="Move '{f.d.name}' to node…"
                        aria-label="Move {f.d.name} to node"
                        autocomplete="off"
                      />
                    </form>
                    <div id="field-move-hits-{f.d.id}">
                      {#if (fieldMoveQueries[f.d.id] ?? '').trim()}
                        <ul class="menu menu-xs bg-black border border-neutral-700 rounded-box mt-1 max-h-48 overflow-y-auto">
                          {#each moveHitsFor(f.d.id) as h (h.id)}
                            <li>
                              <button type="button" onclick={() => handleFieldMove(f, h.id)}>
                                <span>{h.name}</span>
                                <span class="opacity-50 text-xs">{h.path}</span>
                              </button>
                            </li>
                          {:else}
                            <li class="disabled"><span>no matches</span></li>
                          {/each}
                        </ul>
                      {/if}
                    </div>
                  </div>
                {/if}
              </td>
            </tr>
          {:else}
            <tr><td class="opacity-50">No fields.</td></tr>
          {/each}
        </tbody>
      </table>

      {#if !ctrl.readonly}
        <form class="flex flex-wrap gap-1 mt-2 items-center" onsubmit={handleAddField}>
          <input name="name" required class="input input-sm input-bordered bg-black w-36" placeholder="new field name" />
          <select name="kind" class="select select-sm select-bordered bg-black">
            {#each ALL_KINDS as k}<option value={k}>{k}</option>{/each}
          </select>
          <input name="value" class="input input-sm input-bordered bg-black w-40" placeholder="value (optional)" />
          <input name="enum_values" class="input input-sm input-bordered bg-black w-40" placeholder="enum: a, b, c" />
          <label class="label cursor-pointer gap-1 text-xs">
            <input type="checkbox" name="allow_cancelled" class="checkbox checkbox-xs" /> allow cancelled
          </label>
          <button class="btn btn-sm">Add field</button>
        </form>
      {/if}
    </div>

    {#if nodeRollups.length > 0}
      <div>
        <h3 class="font-bold mb-1">Rollups (over descendants)</h3>
        <ul class="text-sm">
          {#each nodeRollups as r (`${r.func}:${r.field}`)}
            <li>
              <span class="opacity-60">{r.func}({r.field})</span>
              {r.formatted}
              <span class="opacity-50">[{r.count} values]</span>
            </li>
          {/each}
        </ul>
      </div>
    {/if}

    {#if nodeBacklinks.length > 0}
      <div data-backlinks>
        <h3 class="font-bold mb-1">Backlinks</h3>
        <ul class="text-sm flex flex-col gap-0.5">
          {#each nodeBacklinks as b (`${b.id}:${b.field ?? ''}`)}
            <li>
              <a
                class="link"
                href="node/{b.id}"
                onclick={(e) => {
                  e.preventDefault();
                  onOpenNode(b.id);
                }}
              >{b.name}</a>
              {#if b.path !== b.name}<span class="text-xs opacity-50 ml-1">{b.path}</span>{/if}
              {#if b.field}<span class="text-xs opacity-50 ml-1">[{b.field}]</span>{/if}
            </li>
          {/each}
        </ul>
      </div>
    {/if}

    <div class="grid grid-cols-1 md:grid-cols-2 gap-2">
      <form class="flex gap-1" onsubmit={handleAddChild}>
        <input bind:value={newChildName} name="name" required class="input input-sm input-bordered bg-black flex-1 min-w-0" placeholder="New child" />
        {#if allTypeOpts.length > 1}
          <select bind:value={newChildTypeId} class="select select-sm select-bordered bg-black max-w-[7rem]" aria-label="Type for new child">
            {#each allTypeOpts as t (t.id)}<option value={String(t.id)}>{t.label}</option>{/each}
          </select>
        {/if}
        <button class="btn btn-sm">Add child</button>
      </form>
      <form class="flex gap-1" onsubmit={handleAddSibling}>
        <input bind:value={newSiblingName} name="name" required class="input input-sm input-bordered bg-black flex-1 min-w-0" placeholder="New sibling {newSiblingWhere === 'before' ? 'above' : 'below'}" />
        <select bind:value={newSiblingWhere} class="select select-sm select-bordered bg-black" aria-label="Sibling position">
          <option value="after">below</option>
          <option value="before">above</option>
        </select>
        {#if allTypeOpts.length > 1}
          <select bind:value={newSiblingTypeId} class="select select-sm select-bordered bg-black max-w-[7rem]" aria-label="Type for new sibling">
            {#each allTypeOpts as t (t.id)}<option value={String(t.id)}>{t.label}</option>{/each}
          </select>
        {/if}
        <button class="btn btn-sm">Add sibling</button>
      </form>
    </div>

    {#if children.length > 0}
      <div>
        <div class="flex flex-wrap items-center gap-2 mb-1">
          <h3 class="font-bold">Children</h3>
          {#if children.length > 1 && !ctrl.readonly}
            <form class="flex flex-wrap items-center gap-1 text-xs ml-auto" onsubmit={handleSortNodeChildren}>
              <select bind:value={childSortKey} class="select select-xs select-bordered bg-black" aria-label="Sort children by">
                <option value="name">name</option>
                <option value="type">type</option>
                <option value="created">created</option>
                <option value="modified">modified</option>
              </select>
              <label class="label cursor-pointer gap-1 py-0">
                <input type="checkbox" bind:checked={childSortDesc} class="checkbox checkbox-xs" />
                <span>desc</span>
              </label>
              <button type="submit" class="btn btn-xs btn-ghost">Sort</button>
            </form>
          {/if}
        </div>
        <ul class="text-sm">
          {#each children as c (c.id)}
            <li>
              <a
                class="link"
                href="node/{c.id}"
                onclick={(e) => {
                  e.preventDefault();
                  onOpenNode(c.id);
                }}
              >{c.name}</a>
            </li>
          {/each}
        </ul>
      </div>
    {/if}

    <NodeVersioningSection {ctrl} nodeId={node.id} />
  </div>

  {#if ambiguousPicker}
    <div
      class="fixed inset-0 z-50 bg-black/80 flex items-center justify-center p-4"
      role="dialog"
      aria-modal="true"
      aria-label="Disambiguate wiki link"
      data-wiki-disambig
    >
      <div class="bg-neutral-950 border border-neutral-700 rounded-box p-4 max-w-lg w-full flex flex-col gap-3 shadow-2xl">
        <div class="flex items-center justify-between">
          <h3 class="font-bold text-sm">Multiple nodes match this link — choose one:</h3>
          <button type="button" class="btn btn-xs btn-ghost" onclick={() => { ambiguousPicker = null; }}>✕</button>
        </div>
        <ul class="menu menu-sm bg-black border border-neutral-800 rounded-box max-h-64 overflow-y-auto">
          {#each ambiguousPicker.candidates as c (c.id)}
            <li>
              <button
                type="button"
                onclick={() => {
                  const scrollH = ambiguousPicker?.scrollHeading;
                  ambiguousPicker = null;
                  openNodeWithHeading(c.id, scrollH);
                }}
              >
                <span class="font-semibold">{c.name}</span>
                <span class="text-xs opacity-50">{c.path}</span>
              </button>
            </li>
          {/each}
        </ul>
      </div>
    </div>
  {/if}

  {#if readerModal}
    <MarkdownReaderModal
      title={readerModal.title}
      markdown={readerModal.markdown}
      index={ctrl.index}
      nodeId={node.id}
      onClose={() => { readerModal = null; }}
      onOpenNode={(id, heading) => openNodeWithHeading(id, heading)}
      onBrokenWikilink={(target, raw) => void handleBrokenWikilink(target, raw)}
      onAmbiguousWikilink={(cands, heading) => handleAmbiguousWikilink(cands, heading)}
    />
  {/if}
{/if}
