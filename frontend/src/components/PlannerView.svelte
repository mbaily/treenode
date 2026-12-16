<script lang="ts">
  import { onMount, untrack } from 'svelte';
  import type { DbController } from '../lib/controller.svelte';
  import * as ops from '../lib/domain/ops';
  import {
    buildGroups,
    configToDict,
    defaultPlannerSession,
    evaluatePlanner,
    loadPlannerConfig,
    loadPlannerContexts,
    loadPlannerProfiles,
    loadPlannerSession,
    normalizeContextTags,
    sessionToDict,
    type PlannedStop,
    type PlannerConfig,
    type PlannerContext,
    type PlannerItem,
    type PlannerDisplayMode,
    type PlannerMatchMode,
    type PlannerSession,
  } from '../lib/domain/planner';
  import { CANCELLED } from '../lib/domain/fields';
  import Icons from './Icons.svelte';
  import QueryInput from './QueryInput.svelte';

  interface Props {
    ctrl: DbController;
    onHome: () => void;
    onOpenNode: (id: number) => void;
    onRevealInTree: (id: number) => void;
  }

  let { ctrl, onHome, onOpenNode, onRevealInTree }: Props = $props();

  const profileStorageKey = $derived(`tn:planner-profile:${ctrl.engine.dbKey}`);
  function readSavedProfileId(key: string): number | null {
    try {
      const raw = localStorage.getItem(key);
      if (!raw) return null;
      const n = Number.parseInt(raw, 10);
      return Number.isFinite(n) ? n : null;
    } catch {
      return null;
    }
  }
  function persistProfileId(key: string, id: number) {
    try {
      localStorage.setItem(key, String(id));
    } catch {
      // ignore storage errors
    }
  }

  let profiles = $derived(loadPlannerProfiles(ctrl.tables));
  let selectedProfileId = $state<number | null>(untrack(() => readSavedProfileId(`tn:planner-profile:${ctrl.engine.dbKey}`)));
  let selectedProfileName = $state<string | null>(null);

  let activeProfile = $derived.by(() => {
    if (selectedProfileId !== null) {
      const byId = profiles.find((p) => p.id === selectedProfileId);
      if (byId) return byId;
    }
    if (selectedProfileName) {
      const want = selectedProfileName.toLowerCase();
      const byName = profiles.find((p) => p.name.toLowerCase() === want);
      if (byName) return byName;
    }
    return profiles[0];
  });
  let activeProfileId = $derived(activeProfile.id);

  let contexts = $derived(loadPlannerContexts(ctrl.tables, activeProfileId));
  let config = $derived(loadPlannerConfig(ctrl.tables, activeProfileId));
  let session = $derived(loadPlannerSession(ctrl.tables, activeProfileId));
  let plan = $derived(evaluatePlanner(ctrl.tables, ctrl.index, activeProfileId));

  let parentNames = $derived.by(() => {
    const map = new Map<number, string>();
    for (const n of ctrl.tables.node) {
      if (n.deleted_at === null) map.set(n.id, n.name);
    }
    return map;
  });

  let nodesWithNotes = $derived.by(() => {
    const set = new Set<number>();
    for (const n of ctrl.tables.node) {
      if (n.deleted_at === null && n.notes.trim().length > 0) set.add(n.id);
    }
    return set;
  });

  function plannerNoteOrder(): number[] {
    const seen = new Set<number>();
    const out: number[] = [];
    const add = (id: number) => {
      if (!seen.has(id) && ctrl.index.isLive(id)) {
        seen.add(id);
        out.push(id);
      }
    };
    for (const it of plan.needs_assignment) add(it.node_id);
    for (const st of plan.stops) {
      for (const it of st.items) add(it.node_id);
    }
    for (const it of plan.unmatched) add(it.node_id);
    return out;
  }

  // UI state
  let rearrange = $state(false);
  let setupOpen = $state(untrack(() => contexts.length === 0 && config.flexible_tags.length === 0));
  let expandedGroups = $state<Set<string>>(new Set());
  let addPlaceName = $state('');
  let assignDrafts = $state<Record<string, string>>({});

  // Pointer-based drag-handle reorder state (works with mouse and iOS/mobile touch)
  let stopsListEl = $state<HTMLElement | null>(null);
  let dragStopFrom = $state<number | null>(null);
  let dragStopTo = $state<number | null>(null);
  let dragStopCenters: number[] = [];

  let ctxListEl = $state<HTMLElement | null>(null);
  let dragCtxFrom = $state<number | null>(null);
  let dragCtxTo = $state<number | null>(null);
  let dragCtxCenters: number[] = [];

  function arrayMoved<T>(arr: readonly T[], from: number | null, to: number | null): T[] {
    const out = [...arr];
    if (from === null || to === null || from === to || from < 0 || from >= out.length || to < 0 || to >= out.length) {
      return out;
    }
    const [item] = out.splice(from, 1);
    out.splice(to, 0, item);
    return out;
  }

  let displayStops = $derived(arrayMoved(plan.stops, dragStopFrom, dragStopTo));
  let displayContexts = $derived(arrayMoved(contexts, dragCtxFrom, dragCtxTo));

  function computeDragTarget(centers: number[], from: number, clientY: number): number {
    let target = from;
    if (clientY > centers[from]) {
      for (let i = from + 1; i < centers.length; i++) {
        if (clientY > centers[i]) target = i;
      }
    } else if (clientY < centers[from]) {
      for (let i = from - 1; i >= 0; i--) {
        if (clientY < centers[i]) target = i;
      }
    }
    return target;
  }

  function startStopDrag(e: PointerEvent, idx: number) {
    if (e.button !== 0 && e.pointerType === 'mouse') return;
    if (!stopsListEl || plan.stops.length < 2) return;
    e.preventDefault();
    const cards = [...stopsListEl.querySelectorAll<HTMLElement>('[data-planner-stop]')];
    if (cards.length !== plan.stops.length) return;
    dragStopCenters = cards.map((el) => {
      const r = el.getBoundingClientRect();
      return r.top + r.height / 2;
    });
    dragStopFrom = idx;
    dragStopTo = idx;
    (e.currentTarget as HTMLElement).setPointerCapture(e.pointerId);
  }

  function moveStopDrag(e: PointerEvent) {
    if (dragStopFrom === null) return;
    dragStopTo = computeDragTarget(dragStopCenters, dragStopFrom, e.clientY);
  }

  async function endStopDrag(e: PointerEvent, cancelled = false) {
    if (dragStopFrom === null) return;
    const from = dragStopFrom;
    const to = dragStopTo ?? from;
    dragStopFrom = null;
    dragStopTo = null;
    dragStopCenters = [];
    try {
      (e.currentTarget as HTMLElement).releasePointerCapture(e.pointerId);
    } catch {
      // ignore if already released
    }
    if (!cancelled && to !== from) {
      await handleMoveStop(from, to - from);
    }
  }

  function startCtxDrag(e: PointerEvent, idx: number) {
    if (e.button !== 0 && e.pointerType === 'mouse') return;
    if (!ctxListEl || contexts.length < 2) return;
    e.preventDefault();
    const rows = [...ctxListEl.querySelectorAll<HTMLElement>('[data-planner-context-row]')];
    if (rows.length !== contexts.length) return;
    dragCtxCenters = rows.map((el) => {
      const r = el.getBoundingClientRect();
      return r.top + r.height / 2;
    });
    dragCtxFrom = idx;
    dragCtxTo = idx;
    (e.currentTarget as HTMLElement).setPointerCapture(e.pointerId);
  }

  function moveCtxDrag(e: PointerEvent) {
    if (dragCtxFrom === null) return;
    dragCtxTo = computeDragTarget(dragCtxCenters, dragCtxFrom, e.clientY);
  }

  async function endCtxDrag(e: PointerEvent, cancelled = false) {
    if (dragCtxFrom === null) return;
    const from = dragCtxFrom;
    const to = dragCtxTo ?? from;
    const targetCtx = contexts[from];
    dragCtxFrom = null;
    dragCtxTo = null;
    dragCtxCenters = [];
    try {
      (e.currentTarget as HTMLElement).releasePointerCapture(e.pointerId);
    } catch {
      // ignore if already released
    }
    if (!cancelled && targetCtx && to !== from) {
      const delta = to - from;
      await ctrl.run(
        () => ctrl.client.shiftPlannerContext(targetCtx.id, delta),
        ['planner.context_shifted', delta < 0 ? 'moved context up' : 'moved context down'],
      );
    }
  }

  // Profile management inline form
  let profileFormMode = $state<'create' | 'rename' | null>(null);
  let profileNameDraft = $state('');

  // Scope & namespace draft state (synced from stored config / active profile)
  let scopeDraft = $state('');
  let prefixDraft = $state('');
  let syncedProfileId = Number.NaN;
  let syncedScope = '';
  let syncedPrefix = '';

  onMount(() => {
    return ctrl.engine.subscribe((ev) => {
      if (ev.type !== 'remapped' || !ev.idMap) return;
      const ppmap = ev.idMap.planner_profile;
      if (ppmap) {
        const curPid = selectedProfileId ?? (Number.isFinite(syncedProfileId) ? syncedProfileId : null);
        if (curPid !== null && ppmap[String(curPid)] !== undefined) {
          const mapped = ppmap[String(curPid)];
          syncedProfileId = mapped;
          selectedProfileId = mapped;
          persistProfileId(profileStorageKey, mapped);
        }
      }
      const pcmap = ev.idMap.planner_context;
      if (pcmap && editingCtxId !== null && pcmap[String(editingCtxId)] !== undefined) {
        editingCtxId = pcmap[String(editingCtxId)];
      }
      const nmap = ev.idMap.node;
      if ((pcmap || nmap) && expandedGroups.size > 0) {
        let changed = false;
        const next = new Set<string>();
        for (const k of expandedGroups) {
          let nk = k;
          if (pcmap) {
            nk = nk.replace(/^ctx:(-\d+)(?=:|$)/, (m, tid: string) =>
              pcmap[tid] !== undefined ? `ctx:${pcmap[tid]}` : m,
            );
          }
          if (nmap) {
            nk = nk.replace(/:parent:(-\d+)$/, (m, tid: string) =>
              nmap[tid] !== undefined ? `:parent:${nmap[tid]}` : m,
            );
          }
          if (nk !== k) changed = true;
          next.add(nk);
        }
        if (changed) expandedGroups = next;
      }
    });
  });

  $effect(() => {
    const pid = activeProfileId;
    const switched = pid !== syncedProfileId;
    if (switched) {
      persistProfileId(profileStorageKey, pid);
      selectedProfileId = pid;
      selectedProfileName = activeProfile.name;
      if (Number.isFinite(syncedProfileId)) {
        editingCtxId = null;
        rearrange = false;
        profileFormMode = null;
        if (contexts.length === 0 && config.flexible_tags.length === 0) {
          setupOpen = true;
        }
      }
    }
    if (switched || config.scope_query !== syncedScope) {
      syncedScope = config.scope_query;
      scopeDraft = config.scope_query;
    }
    if (switched || config.tag_prefix !== syncedPrefix) {
      syncedPrefix = config.tag_prefix;
      prefixDraft = config.tag_prefix;
    }
    syncedProfileId = pid;
  });

  // Context CRUD form
  let newCtxName = $state('');
  let newCtxTags = $state('');
  let newCtxCost = $state('1');
  let editingCtxId = $state<number | null>(null);
  let editCtxName = $state('');
  let editCtxTags = $state('');
  let editCtxCost = $state('1');

  // Tag rules forms
  let aliasFrom = $state('');
  let aliasTo = $state('');
  let impliesChild = $state('');
  let impliesParents = $state('');
  let newFlexTag = $state('');
  let newMuteTag = $state('');

  let placeSuggestions = $derived.by(() => {
    const names = new Set<string>();
    for (const c of contexts) names.add(c.name);
    for (const p of session.pinned_places) names.add(p);
    for (const v of Object.values(session.assignments)) names.add(v);
    return [...names].sort((a, b) => a.toLowerCase().localeCompare(b.toLowerCase()));
  });

  function toggleGroup(key: string) {
    const next = new Set(expandedGroups);
    if (next.has(key)) next.delete(key);
    else next.add(key);
    expandedGroups = next;
  }

  function primaryCheckbox(nodeId: number): { defId: number; name: string; state: boolean | 'cancelled' } | null {
    const cbs = ops.checkboxStates(ctrl.tables, nodeId);
    if (cbs.length === 0) return null;
    const [def, state] = cbs[cbs.length - 1];
    return { defId: def.id, name: def.name, state };
  }

  async function saveConfig(
    patch: Partial<PlannerConfig>,
    msg = 'planner settings saved',
    onApplied?: () => void,
  ) {
    const pid = activeProfileId;
    const next: PlannerConfig = { ...configToDict(config), ...patch };
    await ctrl.run(
      () => ctrl.client.setPlannerConfig(next, pid, onApplied ? { onApplied } : undefined),
      ['planner.config_saved', msg],
    );
  }

  async function saveSession(
    patch: Partial<PlannerSession>,
    msg?: string,
    onApplied?: () => void,
  ) {
    const pid = activeProfileId;
    const next: PlannerSession = { ...sessionToDict(session), ...patch };
    await ctrl.run(
      () => ctrl.client.setPlannerSession(next, pid, onApplied ? { onApplied } : undefined),
      msg ? ['planner.session_updated', msg] : undefined,
    );
  }

  // ---- Profile CRUD --------------------------------------------------------

  function selectProfile(pid: number) {
    const target = profiles.find((p) => p.id === pid);
    selectedProfileId = pid;
    selectedProfileName = target?.name ?? null;
    persistProfileId(profileStorageKey, pid);
  }

  async function handleProfileFormSubmit(e: SubmitEvent) {
    e.preventDefault();
    const clean = profileNameDraft.trim();
    if (!clean) return;
    if (profileFormMode === 'create') {
      await ctrl.run(
        () =>
          ctrl.client.createPlannerProfile(clean, {
            onApplied: (res) => {
              selectedProfileId = res.id;
              selectedProfileName = res.name;
              persistProfileId(profileStorageKey, res.id);
              profileFormMode = null;
              profileNameDraft = '';
              setupOpen = true;
            },
          }),
        ['planner.profile_created', `created profile '${clean}'`],
      );
    } else if (profileFormMode === 'rename') {
      const pid = activeProfileId;
      await ctrl.run(
        () =>
          ctrl.client.renamePlannerProfile(pid, clean, {
            onApplied: () => {
              selectedProfileName = clean;
              profileFormMode = null;
              profileNameDraft = '';
            },
          }),
        ['planner.profile_renamed', `renamed profile to '${clean}'`],
      );
    }
  }

  async function handleDeleteProfile() {
    if (profiles.length <= 1) return;
    const target = activeProfile;
    const hasData =
      contexts.length > 0 ||
      Boolean(config.scope_query) ||
      config.flexible_tags.length > 0 ||
      Object.keys(config.aliases).length > 0 ||
      Object.keys(config.implies).length > 0;
    if (hasData && !confirm(`Delete planner profile '${target.name}' and its contexts & rules?`)) {
      return;
    }
    const fallback = profiles.find((p) => p.id !== target.id) ?? profiles[0];
    await ctrl.run(
      () =>
        ctrl.client.deletePlannerProfile(target.id, {
          onApplied: () => {
            selectProfile(fallback.id);
          },
        }),
      ['planner.profile_deleted', `deleted profile '${target.name}'`],
    );
  }

  // ---- Context CRUD --------------------------------------------------------

  async function handleAddContext(e: SubmitEvent) {
    e.preventDefault();
    const cost = Number(newCtxCost);
    if (!Number.isFinite(cost) || cost <= 0) {
      ctrl.showToast('op.failed', 'cost must be a positive number', true);
      return;
    }
    const pid = activeProfileId;
    const name = newCtxName;
    const tags = newCtxTags;
    await ctrl.run(
      () =>
        ctrl.client.savePlannerContext(name, tags, cost, false, pid, {
          onApplied: () => {
            newCtxName = '';
            newCtxTags = '';
            newCtxCost = '1';
          },
        }),
      ['planner.context_saved', `saved context '${name.trim()}'`],
    );
  }

  function startEditContext(c: PlannerContext) {
    editingCtxId = c.id;
    editCtxName = c.name;
    editCtxTags = c.tags.map((t) => `#${t}`).join(' ');
    editCtxCost = String(c.cost);
  }

  async function handleUpdateContext(e: SubmitEvent, cid: number) {
    e.preventDefault();
    const cost = Number(editCtxCost);
    if (!Number.isFinite(cost) || cost <= 0) {
      ctrl.showToast('op.failed', 'cost must be a positive number', true);
      return;
    }
    const name = editCtxName;
    const tags = editCtxTags;
    await ctrl.run(
      () =>
        ctrl.client.updatePlannerContext(
          cid,
          { name, tags, cost },
          {
            onApplied: () => {
              editingCtxId = null;
            },
          },
        ),
      ['planner.context_updated', `updated context '${name.trim()}'`],
    );
  }

  // ---- Tag rules -----------------------------------------------------------

  async function handleAddAlias(e: SubmitEvent) {
    e.preventDefault();
    const from = normalizeContextTags(aliasFrom)[0];
    const to = normalizeContextTags(aliasTo)[0];
    if (!from || !to || from === to) {
      ctrl.showToast('op.failed', 'enter two different valid tags', true);
      return;
    }
    await saveConfig({ aliases: { ...config.aliases, [from]: to } }, `alias #${from} → #${to}`, () => {
      aliasFrom = '';
      aliasTo = '';
    });
  }

  async function handleRemoveAlias(from: string) {
    const next = { ...config.aliases };
    delete next[from];
    await saveConfig({ aliases: next }, `removed alias #${from}`);
  }

  async function handleAddImplies(e: SubmitEvent) {
    e.preventDefault();
    const child = normalizeContextTags(impliesChild)[0];
    const parents = normalizeContextTags(impliesParents).filter((t) => t !== child);
    if (!child || parents.length === 0) {
      ctrl.showToast('op.failed', 'enter a child tag and at least one parent tag', true);
      return;
    }
    const merged = [...new Set([...(config.implies[child] ?? []), ...parents])];
    await saveConfig(
      { implies: { ...config.implies, [child]: merged } },
      `#${child} implies ${merged.map((t) => `#${t}`).join(', ')}`,
      () => {
        impliesChild = '';
        impliesParents = '';
      },
    );
  }

  async function handleRemoveImplies(child: string) {
    const next = { ...config.implies };
    delete next[child];
    await saveConfig({ implies: next }, `removed rule for #${child}`);
  }

  async function handleAddFlexTag(e: SubmitEvent) {
    e.preventDefault();
    const added = normalizeContextTags(newFlexTag);
    if (added.length === 0) return;
    await saveConfig(
      { flexible_tags: [...new Set([...config.flexible_tags, ...added])] },
      `added flexible tag ${added.map((t) => `#${t}`).join(', ')}`,
      () => {
        newFlexTag = '';
      },
    );
  }

  async function handleRemoveFlexTag(tag: string) {
    await saveConfig(
      { flexible_tags: config.flexible_tags.filter((t) => t !== tag) },
      `removed flexible tag #${tag}`,
    );
  }

  async function handleToggleMuteTag(tag: string) {
    const isMuted = config.muted_tags.includes(tag);
    const next = isMuted
      ? config.muted_tags.filter((t) => t !== tag)
      : [...config.muted_tags, tag];
    await saveConfig({ muted_tags: next }, isMuted ? `unmuted #${tag}` : `muted #${tag}`);
  }

  async function handleAddMuteTag(e: SubmitEvent) {
    e.preventDefault();
    const added = normalizeContextTags(newMuteTag);
    if (added.length === 0) return;
    await saveConfig(
      { muted_tags: [...new Set([...config.muted_tags, ...added])] },
      `muted ${added.map((t) => `#${t}`).join(', ')}`,
      () => {
        newMuteTag = '';
      },
    );
  }

  // ---- Session actions -----------------------------------------------------

  async function handleMarkVisited(stop: PlannedStop) {
    const baseKey = stop.repeat_of ?? stop.key;
    // Only active legs (or normal items) are recorded so waiting legs are never prematurely ruled out
    const activeKeys = stop.items
      .filter((it) => !it.leg || it.leg.active)
      .map((it) => it.item_key);
    const prev = session.visits[baseKey] ?? { item_ids: [], exhausted_ids: [] };
    const nextItemIds = [...new Set([...prev.item_ids, ...activeKeys])];
    const nextExhausted = stop.return_visit
      ? [...new Set([...prev.exhausted_ids, ...activeKeys])]
      : prev.exhausted_ids;
    await saveSession(
      { visits: { ...session.visits, [baseKey]: { item_ids: nextItemIds, exhausted_ids: nextExhausted } } },
      stop.return_visit ? `marked '${stop.name}' exhausted for remaining items` : `done at '${stop.name}'`,
    );
  }

  async function handleUndoVisit(key: string) {
    const next = { ...session.visits };
    delete next[key];
    await saveSession({ visits: next }, 'visit undone');
  }

  async function handleMoveStop(index: number, delta: number) {
    const keys = plan.stops.map((s) => s.key);
    const j = Math.max(0, Math.min(keys.length - 1, index + delta));
    if (j === index) return;
    const [moved] = keys.splice(index, 1);
    keys.splice(j, 0, moved);
    await saveSession({ order: keys });
  }

  async function handlePinPlace(e: SubmitEvent) {
    e.preventDefault();
    const clean = addPlaceName.trim();
    if (!clean) return;
    // If name matches an existing context, pin that context; otherwise pin as typed place
    const match = contexts.find((c) => c.name.toLowerCase() === clean.toLowerCase());
    if (match) {
      await ctrl.run(
        () => ctrl.client.setPlannerContextPinned(match.id, true),
        ['planner.context_pinned', `pinned '${match.name}'`],
      );
    } else {
      await saveSession({ pinned_places: [...session.pinned_places, clean] }, `pinned '${clean}'`);
    }
    addPlaceName = '';
  }

  async function handleAssignPlace(itemKey: string, place: string) {
    const clean = place.trim();
    const next = { ...session.assignments };
    if (clean) next[itemKey] = clean;
    else delete next[itemKey];
    await saveSession({ assignments: next }, clean ? `assigned to '${clean}'` : 'assignment cleared');
    assignDrafts = { ...assignDrafts, [itemKey]: '' };
  }

  async function handleAssignMany(itemKeys: string[], place: string) {
    const clean = place.trim();
    if (!clean) return;
    const next = { ...session.assignments };
    for (const k of itemKeys) next[k] = clean;
    await saveSession({ assignments: next }, `assigned ${itemKeys.length} item(s) to '${clean}'`);
  }

  async function handleTogglePauseNode(nodeId: number, paused: boolean) {
    const next = paused
      ? [...new Set([...session.paused_nodes, nodeId])]
      : session.paused_nodes.filter((id) => id !== nodeId);
    await saveSession({ paused_nodes: next }, paused ? 'item paused' : 'item resumed');
  }

  async function handleDismissNode(item: PlannerItem) {
    await saveSession(
      { dismissed: { ...session.dismissed, [String(item.node_id)]: item.fingerprint } },
      'hidden until edited',
    );
  }

  async function handleUndismissNode(nodeId: number) {
    const next = { ...session.dismissed };
    delete next[String(nodeId)];
    await saveSession({ dismissed: next }, 'item restored');
  }

  async function handleAdvanceLeg(item: PlannerItem) {
    if (!item.leg) return;
    const { source_id, index, count } = item.leg;
    if (index + 1 >= count) {
      // Last step: check off the node's checkbox if present, and clear leg progress
      const cb = primaryCheckbox(source_id);
      if (cb && !cb.state) {
        await ctrl.run(() => ctrl.client.toggleFieldValue(source_id, cb.defId));
      }
      const resolvedId = ctrl.client.resolveId('node', source_id);
      const nextLegs = { ...session.legs_done };
      delete nextLegs[String(source_id)];
      delete nextLegs[String(resolvedId)];
      await saveSession({ legs_done: nextLegs }, 'all steps done');
    } else {
      await saveSession(
        { legs_done: { ...session.legs_done, [String(source_id)]: index + 1 } },
        `completed step ${index + 1}/${count}`,
      );
    }
  }

  async function handleUndoLeg(nodeId: number) {
    const cur = session.legs_done[String(nodeId)] ?? 0;
    if (cur <= 0) return;
    const nextLegs = { ...session.legs_done };
    if (cur <= 1) delete nextLegs[String(nodeId)];
    else nextLegs[String(nodeId)] = cur - 1;
    await saveSession({ legs_done: nextLegs }, 'stepped back');
  }

  async function handleNewSession() {
    // Reset session state (visits, order, pinned_places, legs_done) while preserving pauses/dismissals/assignments
    const pid = activeProfileId;
    await ctrl.run(
      () =>
        ctrl.client.setPlannerSession(
          {
            ...defaultPlannerSession(),
            paused_nodes: session.paused_nodes,
            dismissed: session.dismissed,
            assignments: session.assignments,
          },
          pid,
        ),
      ['planner.session_reset', 'started new planner session'],
    );
  }

  function visitStopLabel(key: string): string {
    if (key.startsWith('ctx:')) {
      const id = Number(key.slice(4));
      return contexts.find((c) => c.id === id)?.name ?? key;
    }
    if (key.startsWith('place:')) return key.slice(6);
    return key;
  }

  function waitingReason(item: PlannerItem): string | null {
    if (!item.leg || item.leg.active) return null;
    const prevKey = `node:${item.leg.source_id}~leg${item.leg.index}`;
    const prevStops = plan.stops.filter((s) => s.items.some((x) => x.item_key === prevKey));
    if (prevStops.length) return `after ${prevStops.map((s) => s.name).join(' or ')}`;
    if (plan.needs_assignment.some((x) => x.item_key === prevKey)) return 'assign previous step';
    return 'blocked';
  }
</script>

<datalist id="planner-place-suggestions">
  {#each placeSuggestions as name (name)}
    <option value={name}></option>
  {/each}
</datalist>

{#snippet notesLink(nodeId: number)}
  {@const hasNotes = nodesWithNotes.has(nodeId)}
  {#if !ctrl.readonly || hasNotes}
    <a
      href="node/{nodeId}/edit"
      class="btn btn-xs btn-ghost btn-square h-5 w-5 min-h-0 shrink-0 {hasNotes ? 'text-white opacity-100' : 'opacity-25 hover:opacity-70'}"
      title={hasNotes ? 'Edit notes (full screen)' : 'Add notes (full screen)'}
      aria-label="Edit notes"
      data-has-notes={hasNotes ? '1' : '0'}
      onclick={(e) => {
        if (e.button !== 0 || e.metaKey || e.ctrlKey || e.shiftKey || e.altKey) return;
        e.preventDefault();
        ctrl.current = nodeId;
        ctrl.openNotes(nodeId, { order: plannerNoteOrder });
      }}
    ><Icons name="notes" /></a>
  {/if}
{/snippet}

<div class="flex flex-col gap-3" data-planner-view>
  <!-- Top header -->
  <div class="flex flex-wrap items-center gap-2">
    <button type="button" class="btn btn-sm btn-ghost btn-square" onclick={onHome} title="Back to tree" aria-label="Back to tree">
      <Icons name="back" />
    </button>
    <h1 class="text-lg font-bold flex items-center gap-1.5">
      <Icons name="planner" />
      <span>Batch Planner</span>
    </h1>
    <!-- Profile switcher -->
    <div class="flex items-center gap-1" data-planner-profile-controls>
      <select
        class="select select-xs select-bordered bg-black max-w-[12rem]"
        aria-label="Planner profile"
        data-planner-profile-select
        value={String(activeProfileId)}
        onchange={(e) => selectProfile(Number((e.currentTarget as HTMLSelectElement).value))}
      >
        {#each profiles as prof (prof.id)}
          <option value={String(prof.id)}>{prof.name}</option>
        {/each}
      </select>
      {#if !ctrl.readonly}
        <button
          type="button"
          class="btn btn-xs btn-ghost btn-square"
          title="New profile"
          aria-label="New planner profile"
          data-planner-new-profile
          onclick={() => {
            profileFormMode = profileFormMode === 'create' ? null : 'create';
            profileNameDraft = '';
          }}
        ><Icons name="plus" /></button>
        <button
          type="button"
          class="btn btn-xs btn-ghost btn-square"
          title="Rename profile"
          aria-label="Rename planner profile"
          data-planner-rename-profile
          onclick={() => {
            profileFormMode = profileFormMode === 'rename' ? null : 'rename';
            profileNameDraft = activeProfile.name;
          }}
        ><Icons name="pencil" /></button>
        {#if profiles.length > 1}
          <button
            type="button"
            class="btn btn-xs btn-ghost btn-square text-error"
            title="Delete profile"
            aria-label="Delete planner profile"
            data-planner-delete-profile
            onclick={handleDeleteProfile}
          ><Icons name="trash" /></button>
        {/if}
      {/if}
    </div>
    <span class="badge badge-sm badge-outline" data-planner-summary>
      {plan.stops.length} context{plan.stops.length === 1 ? '' : 's'} · {plan.covered_count}/{plan.total_active} covered
    </span>
    {#if config.match_mode === 'all'}
      <span class="badge badge-xs badge-info badge-outline" title="Items must match all tags in a context" data-planner-match-badge>match: ALL</span>
    {/if}
    <div class="ml-auto flex items-center gap-1">
      <button
        type="button"
        class="btn btn-xs {rearrange ? 'btn-active' : 'btn-ghost'}"
        onclick={() => { rearrange = !rearrange; }}
        data-planner-rearrange
      >Reorder</button>
      {#if !ctrl.readonly}
        <button
          type="button"
          class="btn btn-xs btn-ghost"
          onclick={handleNewSession}
          title="Clear visits, order, and step progress for a fresh session"
          data-planner-new-session
        >New session</button>
      {/if}
    </div>
  </div>

  <!-- Inline Create / Rename Profile form -->
  {#if profileFormMode && !ctrl.readonly}
    <form
      class="flex flex-wrap items-center gap-1.5 bg-neutral-950 border border-neutral-800 rounded p-2 text-xs"
      onsubmit={handleProfileFormSubmit}
      data-planner-profile-form
    >
      <span class="opacity-70">{profileFormMode === 'create' ? 'New profile:' : `Rename '${activeProfile.name}':`}</span>
      <input
        bind:value={profileNameDraft}
        required
        class="input input-xs input-bordered bg-black w-48"
        placeholder={profileFormMode === 'create' ? 'e.g. Activities, Errands, Work' : 'Profile name'}
        aria-label="Planner profile name"
      />
      <button type="submit" class="btn btn-xs btn-primary">{profileFormMode === 'create' ? 'Create' : 'Save'}</button>
      <button type="button" class="btn btn-xs btn-ghost" onclick={() => { profileFormMode = null; profileNameDraft = ''; }}>Cancel</button>
    </form>
  {/if}

  <!-- Scope query bar -->
  {#if !ctrl.readonly}
    <form
      class="flex flex-wrap items-center gap-1.5 bg-neutral-950 border border-neutral-800 rounded p-2 text-xs"
      onsubmit={(e) => {
        e.preventDefault();
        void saveConfig({ scope_query: scopeDraft }, scopeDraft.trim() ? 'scope query saved' : 'scope query cleared');
      }}
      data-planner-scope-form
    >
      <span class="opacity-65 shrink-0">Scope query:</span>
      <QueryInput
        {ctrl}
        bind:value={scopeDraft}
        name="scope_query"
        placeholder="all live nodes (e.g. completed=false or type:Task)"
        ariaLabel="Planner scope query"
        className="input input-xs input-bordered bg-black font-mono"
        wrapperClass="flex-1 min-w-[12rem]"
      />
      <button type="submit" class="btn btn-xs btn-primary">Apply</button>
      {#if config.scope_query}
        <button
          type="button"
          class="btn btn-xs btn-ghost"
          onclick={() => {
            scopeDraft = '';
            void saveConfig({ scope_query: '' }, 'scope query cleared');
          }}
        >Clear</button>
      {/if}
    </form>
  {:else if config.scope_query}
    <div class="text-xs opacity-70">Scope query: <code class="font-mono">{config.scope_query}</code></div>
  {/if}

  {#if plan.scope_error}
    <div class="alert alert-error py-2 text-xs" role="alert" data-planner-scope-error>
      Scope query error: {plan.scope_error}
    </div>
  {/if}

  <!-- Pin / add context bar in reorder mode -->
  {#if rearrange && !ctrl.readonly}
    <form class="flex flex-wrap items-center gap-1.5 bg-neutral-950 border border-neutral-800 rounded p-2 text-xs" onsubmit={handlePinPlace}>
      <span class="opacity-70">Pin context or ad-hoc bucket:</span>
      <input
        bind:value={addPlaceName}
        list="planner-place-suggestions"
        class="input input-xs input-bordered bg-black flex-1 min-w-[10rem]"
        placeholder="Context or bucket name…"
        aria-label="Pin context or bucket"
      />
      <button type="submit" class="btn btn-xs btn-primary">Pin</button>
    </form>
  {/if}

  <!-- Needs assignment (flexible tags) -->
  {#if plan.needs_assignment.length > 0}
    <section class="border border-info/40 rounded bg-neutral-950 p-2.5 flex flex-col gap-2" data-planner-needs-assignment>
      <div class="flex items-center justify-between text-xs font-semibold text-info">
        <span>Needs assignment ({plan.needs_assignment.length})</span>
      </div>
      {#each buildGroups(plan.needs_assignment, parentNames, { groupInherited: config.group_inherited }) as grp (grp.group_key)}
        {#if grp.items.length > 1 && grp.parent_name}
          <div class="flex flex-wrap items-center gap-1.5 text-xs border-b border-neutral-800 pb-1">
            <span class="font-semibold opacity-80">{grp.parent_name}</span>
            {#if !ctrl.readonly}
              <form
                class="flex items-center gap-1 ml-auto"
                onsubmit={(e) => {
                  e.preventDefault();
                  void handleAssignMany(grp.items.map((x) => x.item_key), assignDrafts[grp.group_key] ?? '');
                }}
              >
                <input
                  value={assignDrafts[grp.group_key] ?? ''}
                  oninput={(e) => { assignDrafts = { ...assignDrafts, [grp.group_key]: (e.currentTarget as HTMLInputElement).value }; }}
                  list="planner-place-suggestions"
                  class="input input-xs input-bordered bg-black w-36"
                  placeholder="All at…"
                  aria-label="Assign all in {grp.parent_name}"
                />
                <button type="submit" class="btn btn-xs btn-ghost">Assign all</button>
              </form>
            {/if}
          </div>
        {/if}
        {#each grp.items as it (it.item_key)}
          <div class="flex flex-wrap items-center gap-1.5 text-sm">
            <button type="button" class="hover:underline text-left flex-1 min-w-0 truncate" onclick={() => onOpenNode(it.node_id)}>
              {it.display_name}
            </button>
            {@render notesLink(it.node_id)}
            {#if it.flexible_tag}
              <span class="badge badge-xs badge-outline">#{it.flexible_tag}</span>
            {/if}
            {#if !ctrl.readonly}
              <form
                class="flex items-center gap-1"
                onsubmit={(e) => {
                  e.preventDefault();
                  void handleAssignPlace(it.item_key, assignDrafts[it.item_key] ?? '');
                }}
              >
                <input
                  value={assignDrafts[it.item_key] ?? ''}
                  oninput={(e) => { assignDrafts = { ...assignDrafts, [it.item_key]: (e.currentTarget as HTMLInputElement).value }; }}
                  list="planner-place-suggestions"
                  class="input input-xs input-bordered bg-black w-36"
                  placeholder="Assign context…"
                  aria-label="Assign context for {it.display_name}"
                />
                <button type="submit" class="btn btn-xs btn-primary">Set</button>
              </form>
            {/if}
          </div>
        {/each}
      {/each}
    </section>
  {/if}

  <!-- Suggested Plan (Context Cards) -->
  <section class="flex flex-col gap-2" data-planner-stops bind:this={stopsListEl}>
    {#if plan.stops.length === 0}
      <div class="border border-neutral-800 rounded bg-neutral-950 p-3 text-sm opacity-70">
        {#if contexts.length === 0 && config.flexible_tags.length === 0}
          No contexts configured yet. Add contexts (e.g. <span class="font-mono">Supermarket</span> covering <span class="font-mono">#coles #woolworths</span>) in <b>Contexts &amp; Tag Rules</b> below.
        {:else if plan.paused.length > 0}
          No active planned items ({plan.paused.length} paused).
        {:else}
          No active matching items. Tag nodes with recognised context tags (e.g. {plan.recognised_tags.slice(0, 5).map((t) => `#${t}`).join(' ') || '#tag'}).
        {/if}
      </div>
    {:else}
      {#each displayStops as stop, idx (stop.key)}
        {@const groups = buildGroups(stop.items, parentNames, { groupInherited: config.group_inherited })}
        {@const isDragging = dragStopFrom !== null && dragStopTo === idx}
        <div
          class="border rounded bg-neutral-950 p-2.5 flex flex-col gap-1.5 {isDragging ? 'border-primary ring-1 ring-primary/50 opacity-85' : stop.return_visit ? 'border-warning/70' : 'border-neutral-800'}"
          data-planner-stop={stop.key}
          data-return-visit={stop.return_visit ? '1' : undefined}
        >
          <div class="flex flex-wrap items-center gap-1.5">
            {#if rearrange && !ctrl.readonly}
              <button
                type="button"
                class="btn btn-xs btn-ghost btn-square touch-none cursor-grab active:cursor-grabbing select-none"
                disabled={plan.stops.length < 2}
                onpointerdown={(e) => startStopDrag(e, idx)}
                onpointermove={moveStopDrag}
                onpointerup={(e) => void endStopDrag(e, false)}
                onpointercancel={(e) => void endStopDrag(e, true)}
                onkeydown={(e) => {
                  if (e.key === 'ArrowUp') { e.preventDefault(); void handleMoveStop(idx, -1); }
                  else if (e.key === 'ArrowDown') { e.preventDefault(); void handleMoveStop(idx, 1); }
                }}
                title="Drag to reorder (or press ↑ / ↓)"
                aria-label="Drag to reorder {stop.name}"
                data-planner-stop-handle={stop.key}
              ><Icons name="grip" /></button>
            {/if}
            <span class="font-bold text-sm">{stop.name}</span>
            {#if stop.visit_number && stop.visit_number > 1}
              <span class="badge badge-xs badge-info badge-outline">Pass {stop.visit_number}</span>
            {/if}
            {#if stop.pinned}
              <span class="badge badge-xs badge-primary badge-outline">Pinned</span>
            {/if}
            {#if stop.return_visit}
              <span class="badge badge-xs badge-warning">Revisit</span>
            {/if}
            {#if stop.cost !== 1}
              <span class="badge badge-xs badge-ghost font-mono" title="Context cost/weight">cost {stop.cost}</span>
            {/if}
            <span class="text-xs opacity-60">{groups.length} group{groups.length === 1 ? '' : 's'} ({stop.items.length} item{stop.items.length === 1 ? '' : 's'})</span>
            {#if !ctrl.readonly}
              <button
                type="button"
                class="btn btn-xs ml-auto {stop.return_visit ? 'btn-warning btn-outline' : 'btn-ghost border border-neutral-700'}"
                onclick={() => handleMarkVisited(stop)}
                data-planner-mark-visited
              >{stop.return_visit ? 'Still skipped ✓' : 'Done here ✓'}</button>
            {/if}
          </div>

          {#if !rearrange}
            {#if stop.items.length === 0}
              <div class="text-xs opacity-50">Pinned context — no open items assigned.</div>
            {:else}
              <ul class="flex flex-col gap-1">
                {#each groups as grp (grp.group_key)}
                  {#if grp.items.length > 1 && grp.parent_id !== null}
                    {@const open = expandedGroups.has(`${stop.key}:${grp.group_key}`)}
                    <li class="flex flex-col gap-1">
                      <div class="flex items-center gap-1.5 text-sm">
                        <button
                          type="button"
                          class="btn btn-xs btn-ghost btn-square h-5 w-5 min-h-0"
                          onclick={() => toggleGroup(`${stop.key}:${grp.group_key}`)}
                          aria-label="Toggle group"
                        >{open ? '▾' : '▸'}</button>
                        <button
                          type="button"
                          class="font-medium hover:underline text-left truncate"
                          onclick={() => onRevealInTree(grp.parent_id!)}
                        >{grp.parent_name ?? 'Group'}</button>
                        {@render notesLink(grp.parent_id)}
                        <span class="text-xs opacity-60 truncate flex-1 min-w-0">{grp.preview}</span>
                      </div>
                      {#if open}
                        <ul class="pl-5 flex flex-col gap-1">
                          {#each grp.items as it (it.item_key)}
                            {@const cb = primaryCheckbox(it.node_id)}
                            <li class="flex items-center gap-1.5 text-sm" data-planner-item={it.item_key}>
                              {#if cb && !ctrl.readonly}
                                <input
                                  type="checkbox"
                                  class="checkbox checkbox-xs {cb.state === CANCELLED ? 'checkbox-error' : 'checkbox-success'}"
                                  checked={Boolean(cb.state)}
                                  aria-label="Toggle {it.display_name}"
                                  onchange={() => ctrl.run(() => ctrl.client.toggleFieldValue(it.node_id, cb.defId))}
                                />
                              {/if}
                              <button type="button" class="hover:underline text-left flex-1 min-w-0 truncate" onclick={() => onOpenNode(it.node_id)}>
                                {it.display_name}
                              </button>
                              {@render notesLink(it.node_id)}
                              {#if !ctrl.readonly}
                                <button type="button" class="btn btn-xs btn-ghost px-1 min-h-0 h-5 opacity-60 hover:opacity-100" title="Pause item" onclick={() => handleTogglePauseNode(it.node_id, true)}>Pause</button>
                                <button type="button" class="btn btn-xs btn-ghost btn-square min-h-0 h-5 w-5 opacity-60 hover:opacity-100" title="Hide until edited" aria-label="Hide until edited" onclick={() => handleDismissNode(it)}>×</button>
                              {/if}
                            </li>
                          {/each}
                        </ul>
                      {/if}
                    </li>
                  {:else}
                    {#each grp.items as it (it.item_key)}
                      {@const cb = primaryCheckbox(it.node_id)}
                      {@const wait = waitingReason(it)}
                      <li class="flex flex-wrap items-center gap-1.5 text-sm {wait ? 'opacity-50' : ''}" data-planner-item={it.item_key}>
                        {#if it.leg}
                          {#if !ctrl.readonly && it.leg.active}
                            <button
                              type="button"
                              class="btn btn-xs btn-success btn-outline px-1.5 min-h-0 h-5"
                              onclick={() => handleAdvanceLeg(it)}
                              data-planner-advance-leg
                            >Done step ✓</button>
                          {/if}
                          {#if !ctrl.readonly && it.leg.active && it.leg.index > 0}
                            <button
                              type="button"
                              class="btn btn-xs btn-ghost px-1 min-h-0 h-5"
                              onclick={() => handleUndoLeg(it.leg!.source_id)}
                            >Undo step</button>
                          {/if}
                        {:else if cb && !ctrl.readonly}
                          <input
                            type="checkbox"
                            class="checkbox checkbox-xs {cb.state === CANCELLED ? 'checkbox-error' : 'checkbox-success'}"
                            checked={Boolean(cb.state)}
                            aria-label="Toggle {it.display_name}"
                            onchange={() => ctrl.run(() => ctrl.client.toggleFieldValue(it.node_id, cb.defId))}
                          />
                        {/if}
                        <button type="button" class="hover:underline text-left flex-1 min-w-0 truncate" onclick={() => onOpenNode(it.node_id)}>
                          {it.display_name}
                        </button>
                        {@render notesLink(it.node_id)}
                        {#if wait}
                          <span class="badge badge-xs badge-ghost">{wait}</span>
                        {/if}
                        {#if session.assignments[it.item_key] && !ctrl.readonly}
                          <button
                            type="button"
                            class="btn btn-xs btn-ghost px-1 min-h-0 h-5 opacity-65 hover:opacity-100"
                            onclick={() => handleAssignPlace(it.item_key, '')}
                            title="Unassign context"
                          >Unassign</button>
                        {/if}
                        {#if !ctrl.readonly}
                          <button type="button" class="btn btn-xs btn-ghost px-1 min-h-0 h-5 opacity-60 hover:opacity-100" title="Pause item" onclick={() => handleTogglePauseNode(it.node_id, true)}>Pause</button>
                          <button type="button" class="btn btn-xs btn-ghost btn-square min-h-0 h-5 w-5 opacity-60 hover:opacity-100" title="Hide until edited" aria-label="Hide until edited" onclick={() => handleDismissNode(it)}>×</button>
                        {/if}
                      </li>
                    {/each}
                  {/if}
                {/each}
              </ul>
            {/if}
          {/if}
        </div>
      {/each}
    {/if}
  </section>

  <!-- Unmatched / Deferred -->
  {#if plan.unmatched.length > 0}
    <details class="border border-neutral-800 rounded bg-neutral-950 p-2.5 text-xs" open data-planner-unmatched>
      <summary class="cursor-pointer font-semibold opacity-80 select-none">
        Unmatched / Deferred ({plan.unmatched.length})
      </summary>
      <ul class="mt-2 flex flex-col gap-1">
        {#each plan.unmatched as it (it.item_key)}
          <li class="flex items-center gap-1.5 text-sm">
            <button type="button" class="hover:underline text-left flex-1 min-w-0 truncate" onclick={() => onOpenNode(it.node_id)}>
              {it.display_name}
            </button>
            {@render notesLink(it.node_id)}
            <span class="text-xs opacity-50">{it.tags.map((t) => `#${t}`).join(' ')}</span>
          </li>
        {/each}
      </ul>
    </details>
  {/if}

  <!-- Alternatives (collapsed by default) -->
  {#if plan.alternatives.length > 0}
    <details class="border border-neutral-800 rounded bg-neutral-950 p-2.5 text-xs" data-planner-alternatives>
      <summary class="cursor-pointer font-semibold opacity-80 select-none">
        Alternatives ({plan.alternatives.length})
      </summary>
      <div class="mt-2 flex flex-col gap-1.5">
        {#each plan.alternatives as alt (alt.key)}
          <div class="flex flex-wrap items-center gap-1.5">
            <span class="font-medium text-sm">{alt.name}</span>
            {#if alt.cost !== 1}
              <span class="badge badge-xs badge-ghost font-mono">cost {alt.cost}</span>
            {/if}
            <span class="opacity-60">covers {alt.items.length} item{alt.items.length === 1 ? '' : 's'}</span>
            {#if !ctrl.readonly}
              <button
                type="button"
                class="btn btn-xs btn-ghost ml-auto"
                onclick={() =>
                  ctrl.run(
                    () => ctrl.client.setPlannerContextPinned(alt.context_id, true),
                    ['planner.context_pinned', `pinned '${alt.name}'`],
                  )}
              >Pin</button>
            {/if}
          </div>
        {/each}
      </div>
    </details>
  {/if}

  <!-- Visited this session -->
  {#if Object.keys(session.visits).length > 0}
    <details class="border border-neutral-800 rounded bg-neutral-950 p-2.5 text-xs" data-planner-visited>
      <summary class="cursor-pointer font-semibold opacity-80 select-none">
        Visited this session ({Object.keys(session.visits).length})
      </summary>
      <div class="mt-2 flex flex-col gap-1">
        {#each Object.entries(session.visits) as [vkey, vrec] (vkey)}
          <div class="flex items-center gap-2">
            <span class="font-medium">{visitStopLabel(vkey)}</span>
            <span class="opacity-60">
              {vrec.item_ids.length} skipped{#if vrec.exhausted_ids.length > 0}, {vrec.exhausted_ids.length} deferred{/if}
            </span>
            {#if !ctrl.readonly}
              <button type="button" class="btn btn-xs btn-ghost ml-auto" onclick={() => handleUndoVisit(vkey)}>Undo</button>
            {/if}
          </div>
        {/each}
      </div>
    </details>
  {/if}

  <!-- Paused & Hidden -->
  {#if plan.paused.length > 0 || plan.dismissed.length > 0 || config.muted_tags.length > 0}
    <details class="border border-neutral-800 rounded bg-neutral-950 p-2.5 text-xs" data-planner-paused>
      <summary class="cursor-pointer font-semibold opacity-80 select-none">
        Paused &amp; Hidden ({plan.paused.length} paused · {config.muted_tags.length} muted tags · {plan.dismissed.length} hidden)
      </summary>
      <div class="mt-2 flex flex-col gap-2">
        {#if config.muted_tags.length > 0}
          <div class="flex flex-wrap items-center gap-1">
            <span class="opacity-60">Muted tags:</span>
            {#each config.muted_tags as t (t)}
              <button
                type="button"
                class="badge badge-sm badge-warning badge-outline gap-1 cursor-pointer"
                disabled={ctrl.readonly}
                onclick={() => handleToggleMuteTag(t)}
                title="Unmute #{t}"
              >#{t} ×</button>
            {/each}
          </div>
        {/if}
        {#if plan.paused.length > 0}
          <ul class="flex flex-col gap-1">
            {#each plan.paused as it (it.item_key)}
              <li class="flex items-center gap-1.5 text-sm">
                <button type="button" class="hover:underline text-left flex-1 min-w-0 truncate" onclick={() => onOpenNode(it.node_id)}>
                  {it.name}
                </button>
                {#if !ctrl.readonly && session.paused_nodes.includes(it.node_id)}
                  <button type="button" class="btn btn-xs btn-ghost" onclick={() => handleTogglePauseNode(it.node_id, false)}>Resume</button>
                {/if}
              </li>
            {/each}
          </ul>
        {/if}
        {#if plan.dismissed.length > 0}
          <ul class="flex flex-col gap-1">
            {#each plan.dismissed as it (it.item_key)}
              <li class="flex items-center gap-1.5 text-sm opacity-70">
                <button type="button" class="hover:underline text-left flex-1 min-w-0 truncate" onclick={() => onOpenNode(it.node_id)}>
                  {it.name}
                </button>
                <span class="text-xs opacity-60">hidden until edited</span>
                {#if !ctrl.readonly}
                  <button type="button" class="btn btn-xs btn-ghost" onclick={() => handleUndismissNode(it.node_id)}>Restore</button>
                {/if}
              </li>
            {/each}
          </ul>
        {/if}
      </div>
    </details>
  {/if}

  <!-- Collapsible Setup: Contexts & Tag Rules -->
  <details
    class="border border-neutral-800 rounded bg-neutral-950 p-2.5 text-xs"
    bind:open={setupOpen}
    data-planner-setup
  >
    <summary class="cursor-pointer font-semibold select-none">
      Contexts &amp; Tag Rules ({contexts.length} context{contexts.length === 1 ? '' : 's'})
    </summary>

    <div class="mt-3 flex flex-col gap-4">
      <div class="flex flex-wrap items-center gap-1.5">
        <label class="font-semibold opacity-80" for="planner-display-mode">Display mode</label>
        <select
          class="select select-xs select-bordered bg-black"
          id="planner-display-mode"
          aria-describedby="planner-display-help"
          data-planner-display-mode
          disabled={ctrl.readonly}
          value={config.display_mode}
          onchange={(e) => {
            const mode = e.currentTarget.value as PlannerDisplayMode;
            void saveConfig({ display_mode: mode });
          }}
        >
          <option value="all">All matching groups</option>
          <option value="optimised">Optimised stops</option>
        </select>
        <span class="opacity-70" id="planner-display-help">
          {config.display_mode === 'all'
            ? 'Each item appears in every matching context. Checking it off once completes it everywhere.'
            : 'Each item appears at one stop. Other eligible stops appear under Alternatives.'}
        </span>
      </div>

      <!-- Contexts CRUD -->
      <div class="flex flex-col gap-2">
        <div class="font-semibold opacity-80">Contexts (sets of tags + optional cost/weight)</div>
        {#if contexts.length > 0}
          <ul class="flex flex-col gap-1.5" bind:this={ctxListEl}>
            {#each displayContexts as c, idx (c.id)}
              {@const isDraggingCtx = dragCtxFrom !== null && dragCtxTo === idx}
              <li
                class="border rounded p-2 bg-black flex flex-col gap-1.5 {isDraggingCtx ? 'border-primary ring-1 ring-primary/50 opacity-85' : 'border-neutral-800'}"
                data-planner-context-row={c.id}
              >
                {#if editingCtxId === c.id}
                  <form class="flex flex-wrap items-center gap-1.5" onsubmit={(e) => handleUpdateContext(e, c.id)}>
                    <input bind:value={editCtxName} required class="input input-xs input-bordered bg-black w-36" placeholder="Name" aria-label="Edit context name" />
                    <input bind:value={editCtxTags} class="input input-xs input-bordered bg-black flex-1 min-w-[10rem] font-mono" placeholder="#coles #kmart" aria-label="Edit context tags" />
                    <input bind:value={editCtxCost} type="number" step="any" min="0.01" required class="input input-xs input-bordered bg-black w-20 font-mono" placeholder="Cost" aria-label="Edit context cost" />
                    <button type="submit" class="btn btn-xs btn-primary">Save</button>
                    <button type="button" class="btn btn-xs btn-ghost" onclick={() => { editingCtxId = null; }}>Cancel</button>
                  </form>
                {:else}
                  <div class="flex flex-wrap items-center gap-1.5">
                    {#if !ctrl.readonly && contexts.length > 1}
                      <button
                        type="button"
                        class="btn btn-xs btn-ghost btn-square touch-none cursor-grab active:cursor-grabbing select-none"
                        onpointerdown={(e) => startCtxDrag(e, idx)}
                        onpointermove={moveCtxDrag}
                        onpointerup={(e) => void endCtxDrag(e, false)}
                        onpointercancel={(e) => void endCtxDrag(e, true)}
                        onkeydown={(e) => {
                          if (e.key === 'ArrowUp') {
                            e.preventDefault();
                            void ctrl.run(() => ctrl.client.shiftPlannerContext(c.id, -1), ['planner.context_shifted', 'moved context up']);
                          } else if (e.key === 'ArrowDown') {
                            e.preventDefault();
                            void ctrl.run(() => ctrl.client.shiftPlannerContext(c.id, 1), ['planner.context_shifted', 'moved context down']);
                          }
                        }}
                        title="Drag to reorder (or press ↑ / ↓)"
                        aria-label="Drag to reorder {c.name}"
                        data-planner-context-handle={c.id}
                      ><Icons name="grip" /></button>
                    {/if}
                    <span class="font-semibold text-sm">{c.name}</span>
                    <span class="font-mono opacity-75">{c.tags.map((t) => `#${t}`).join(' ') || '(no tags)'}</span>
                    {#if c.cost !== 1}
                      <span class="badge badge-xs badge-ghost font-mono">cost {c.cost}</span>
                    {/if}
                    {#if !ctrl.readonly}
                      <div class="ml-auto flex items-center gap-0.5">
                        <button
                          type="button"
                          class="btn btn-xs {c.pinned ? 'btn-primary' : 'btn-ghost'}"
                          onclick={() =>
                            ctrl.run(
                              () => ctrl.client.setPlannerContextPinned(c.id, !c.pinned),
                              ['planner.context_pinned', c.pinned ? `unpinned '${c.name}'` : `pinned '${c.name}'`],
                            )}
                        >{c.pinned ? 'Pinned' : 'Pin'}</button>
                        <button type="button" class="btn btn-xs btn-ghost btn-square" onclick={() => startEditContext(c)} aria-label="Edit {c.name}"><Icons name="pencil" /></button>
                        <button
                          type="button"
                          class="btn btn-xs btn-ghost btn-square text-error"
                          onclick={() => ctrl.run(() => ctrl.client.deletePlannerContext(c.id), ['planner.context_deleted', 'context deleted'])}
                          aria-label="Delete {c.name}"
                        ><Icons name="trash" /></button>
                      </div>
                    {/if}
                  </div>
                {/if}
              </li>
            {/each}
          </ul>
        {/if}

        {#if !ctrl.readonly}
          <form class="flex flex-wrap items-center gap-1.5" onsubmit={handleAddContext} data-planner-add-context>
            <input bind:value={newCtxName} required class="input input-xs input-bordered bg-black w-36" placeholder="Context name" aria-label="New context name" />
            <input bind:value={newCtxTags} class="input input-xs input-bordered bg-black flex-1 min-w-[10rem] font-mono" placeholder="#tag1 #tag2" aria-label="New context tags" />
            <input bind:value={newCtxCost} type="number" step="any" min="0.01" required class="input input-xs input-bordered bg-black w-20 font-mono" title="Relative cost/weight (lower = preferred)" aria-label="New context cost" />
            <button type="submit" class="btn btn-xs btn-primary">Add context</button>
          </form>
        {/if}
      </div>

      <!-- Parent tags (Implies) -->
      <div class="flex flex-col gap-1.5 border-t border-neutral-800 pt-2">
        <div class="font-semibold opacity-80">Parent tags (implies: e.g. #coles → #supermarket)</div>
        {#if Object.keys(config.implies).length > 0}
          <div class="flex flex-wrap gap-1">
            {#each Object.entries(config.implies) as [child, parents] (child)}
              <span class="badge badge-sm badge-outline gap-1 font-mono">
                #{child} → {parents.map((p) => `#${p}`).join(', ')}
                {#if !ctrl.readonly}
                  <button type="button" class="hover:text-error" onclick={() => handleRemoveImplies(child)} aria-label="Remove implies {child}">×</button>
                {/if}
              </span>
            {/each}
          </div>
        {/if}
        {#if !ctrl.readonly}
          <form class="flex flex-wrap items-center gap-1.5" onsubmit={handleAddImplies}>
            <input bind:value={impliesChild} class="input input-xs input-bordered bg-black w-32 font-mono" placeholder="#coles" aria-label="Implies child tag" />
            <span class="opacity-60">→</span>
            <input bind:value={impliesParents} class="input input-xs input-bordered bg-black flex-1 min-w-[10rem] font-mono" placeholder="#supermarket #groceries" aria-label="Implies parent tags" />
            <button type="submit" class="btn btn-xs">Add rule</button>
          </form>
        {/if}
      </div>

      <!-- Tag aliases -->
      <div class="flex flex-col gap-1.5 border-t border-neutral-800 pt-2">
        <div class="font-semibold opacity-80">Tag aliases (synonyms: e.g. #woolies = #woolworths)</div>
        {#if Object.keys(config.aliases).length > 0}
          <div class="flex flex-wrap gap-1">
            {#each Object.entries(config.aliases) as [from, to] (from)}
              <span class="badge badge-sm badge-outline gap-1 font-mono">
                #{from} = #{to}
                {#if !ctrl.readonly}
                  <button type="button" class="hover:text-error" onclick={() => handleRemoveAlias(from)} aria-label="Remove alias {from}">×</button>
                {/if}
              </span>
            {/each}
          </div>
        {/if}
        {#if !ctrl.readonly}
          <form class="flex flex-wrap items-center gap-1.5" onsubmit={handleAddAlias}>
            <input bind:value={aliasFrom} class="input input-xs input-bordered bg-black w-32 font-mono" placeholder="#woolies" aria-label="Alias tag" />
            <span class="opacity-60">=</span>
            <input bind:value={aliasTo} class="input input-xs input-bordered bg-black w-36 font-mono" placeholder="#woolworths" aria-label="Canonical tag" />
            <button type="submit" class="btn btn-xs">Add alias</button>
          </form>
        {/if}
      </div>

      <!-- Flexible tags (ask-for-context) -->
      <div class="flex flex-col gap-1.5 border-t border-neutral-800 pt-2">
        <div class="font-semibold opacity-80">Flexible tags (prompt to assign a context, e.g. #errand #bank)</div>
        {#if config.flexible_tags.length > 0}
          <div class="flex flex-wrap gap-1">
            {#each config.flexible_tags as t (t)}
              <span class="badge badge-sm badge-outline gap-1 font-mono">
                #{t}
                {#if !ctrl.readonly}
                  <button type="button" class="hover:text-error" onclick={() => handleRemoveFlexTag(t)} aria-label="Remove flexible tag {t}">×</button>
                {/if}
              </span>
            {/each}
          </div>
        {/if}
        {#if !ctrl.readonly}
          <form class="flex flex-wrap items-center gap-1.5" onsubmit={handleAddFlexTag}>
            <input bind:value={newFlexTag} class="input input-xs input-bordered bg-black w-44 font-mono" placeholder="#errand #bank" aria-label="Add flexible tag" />
            <button type="submit" class="btn btn-xs">Add flexible tag</button>
          </form>
        {/if}
      </div>

      <!-- Muted tags -->
      <div class="flex flex-col gap-1.5 border-t border-neutral-800 pt-2">
        <div class="font-semibold opacity-80">Muted tags (temporarily exclude matching items)</div>
        {#if plan.recognised_tags.length > 0 && !ctrl.readonly}
          <div class="flex flex-wrap gap-1">
            {#each plan.recognised_tags as t (t)}
              {@const muted = config.muted_tags.includes(t)}
              <button
                type="button"
                class="badge badge-xs font-mono cursor-pointer {muted ? 'badge-warning' : 'badge-ghost opacity-70 hover:opacity-100'}"
                onclick={() => handleToggleMuteTag(t)}
              >#{t}{muted ? ' (muted)' : ''}</button>
            {/each}
          </div>
        {/if}
        {#if !ctrl.readonly}
          <form class="flex flex-wrap items-center gap-1.5" onsubmit={handleAddMuteTag}>
            <input bind:value={newMuteTag} class="input input-xs input-bordered bg-black w-44 font-mono" placeholder="#ikea" aria-label="Mute tag" />
            <button type="submit" class="btn btn-xs">Mute tag</button>
          </form>
        {/if}
      </div>

      <!-- Matching, Namespace & Inheritance options -->
      <div class="flex flex-col gap-2 border-t border-neutral-800 pt-2">
        <div class="font-semibold opacity-80">Matching, Namespace &amp; Inheritance</div>
        {#if !ctrl.readonly}
          <div class="flex flex-wrap items-center gap-1.5">
            <span class="opacity-70">Tag matching:</span>
            <select
              class="select select-xs select-bordered bg-black"
              aria-label="Tag match mode"
              data-planner-match-mode
              value={config.match_mode}
              onchange={(e) => {
                const mode = (e.currentTarget as HTMLSelectElement).value as PlannerMatchMode;
                void saveConfig(
                  { match_mode: mode },
                  mode === 'all' ? 'match mode: all tags (AND)' : 'match mode: any tag (OR)',
                );
              }}
            >
              <option value="any">Any tag (OR) — e.g. errands, stops</option>
              <option value="all">All tags (AND) — e.g. activities with multiple conditions</option>
            </select>
          </div>
          <form
            class="flex flex-wrap items-center gap-1.5"
            onsubmit={(e) => {
              e.preventDefault();
              void saveConfig({ tag_prefix: prefixDraft }, prefixDraft.trim() ? `tag prefix set to '${prefixDraft.trim()}'` : 'tag prefix cleared');
            }}
          >
            <span class="opacity-70">Optional tag prefix:</span>
            <input
              bind:value={prefixDraft}
              class="input input-xs input-bordered bg-black w-32 font-mono"
              placeholder="e.g. ctx/ or @"
              aria-label="Planner tag prefix"
            />
            <button type="submit" class="btn btn-xs">Set prefix</button>
          </form>
          <div class="flex flex-wrap gap-4">
            <label class="label cursor-pointer gap-1.5 py-0">
              <input
                type="checkbox"
                class="checkbox checkbox-xs"
                checked={config.inherit_tags}
                onchange={(e) => saveConfig({ inherit_tags: (e.currentTarget as HTMLInputElement).checked })}
              />
              <span>Inherit context tags from parent nodes (shadowed by child tags)</span>
            </label>
            <label class="label cursor-pointer gap-1.5 py-0">
              <input
                type="checkbox"
                class="checkbox checkbox-xs"
                checked={config.group_inherited}
                onchange={(e) => saveConfig({ group_inherited: (e.currentTarget as HTMLInputElement).checked })}
              />
              <span>Group inherited sibling items</span>
            </label>
          </div>
        {/if}
      </div>
    </div>
  </details>
</div>
