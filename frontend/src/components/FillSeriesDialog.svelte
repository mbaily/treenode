<script lang="ts">
  /**
   * Fill series with a preview (web "Fill…" button, `g +`): shows what fill
   * would add and lets you change it before adding: step the value (↑ ↓ or
   * − +), jump to today, add up to today (catch up), add several in a row, or
   * edit the name. Mirrors the TUI's fill screen (`g +`).
   */
  import { onDestroy, onMount, tick } from 'svelte';
  import type { DbController } from '../lib/controller.svelte';
  import * as ops from '../lib/domain/ops';
  import { canJumpToToday, MAX_FILL, seriesNames, seriesUpToToday, type Ymd } from '../lib/domain/series';

  interface Props {
    ctrl: DbController;
    /** the nodes the series continues from, in tree order */
    ids: number[];
    onClose: () => void;
  }

  let { ctrl, ids, onClose }: Props = $props();

  const now = new Date();
  const today: Ymd = [now.getFullYear(), now.getMonth() + 1, now.getDate()];
  // svelte-ignore state_referenced_locally
  const names = ids.map((i) => ctrl.index.get(i)?.name ?? '');
  const lastName = names[names.length - 1] ?? '';
  // svelte-ignore state_referenced_locally
  const sourceId = ids[ids.length - 1];
  const hasToday = canJumpToToday(names);
  const upTo = hasToday ? seriesUpToToday(names, today) : [];
  // svelte-ignore state_referenced_locally
  const carryMoveItems = sourceId !== undefined ? ops.carryUncompletedPreview(ctrl.tables, ctrl.index, sourceId, 'move') : [];
  // svelte-ignore state_referenced_locally
  const carryCopyItems = sourceId !== undefined ? ops.carryUncompletedPreview(ctrl.tables, ctrl.index, sourceId, 'copy') : [];

  type Mode = 'next' | 'today' | 'upto';
  let mode = $state<Mode>('next');
  let offset = $state(1);
  let count = $state(1);
  /** the name typed by hand (adds just that), or null */
  let edited = $state<string | null>(null);
  let carryUncompleted = $state(false);
  let carryMode = $state<ops.CarryMode>('move');
  let carryItems = $derived(carryMode === 'move' ? carryMoveItems : carryCopyItems);
  let inputEl = $state<HTMLInputElement | null>(null);

  let proposal = $derived.by((): string[] | null => {
    if (mode === 'upto') return upTo;
    return seriesNames(names, offset, count, mode === 'today' ? today : null);
  });
  let toAdd = $derived(edited !== null ? (edited.trim() ? [edited] : []) : (proposal ?? []));
  let inputValue = $derived(edited ?? proposal?.[0] ?? '');

  function setMode(m: Mode) {
    mode = m;
    edited = null;
    offset = m === 'today' ? 0 : 1;
    if (m === 'upto') count = 1;
    inputEl?.focus(); // so Enter adds, rather than pressing the button again
  }

  function stepBy(d: number) {
    if (mode === 'upto') setMode('next');
    edited = null;
    // after the last name: never the last name itself or earlier (type it to do that)
    offset = mode === 'next' ? Math.max(1, offset + d) : offset + d;
    inputEl?.focus();
  }

  async function add() {
    if (toAdd.length === 0 || ctrl.readonly) return;
    const list = [...toAdd];
    const carry = carryUncompleted && carryItems.length > 0;
    const suffix = carry
      ? ` (+${carryItems.length} ${carryMode === 'move' ? 'moved' : 'copied'})`
      : '';
    const msg =
      (list.length === 1
        ? `added '${list[0]}'`
        : `added ${list.length} nodes: '${list[0]}' … '${list[list.length - 1]}'`) + suffix;
    await ctrl.run(
      () =>
        ctrl.client.fillSeriesNames(ids, list, {
          carryUncompleted: carry,
          carryMode,
          onApplied: (created) => {
            const target = created[created.length - 1];
            ctrl.current = target;
            if (carry) ctrl.ensureExpanded([target]);
            onClose();
          },
        }),
      ['series.added', msg],
    );
  }

  function handleKeydown(e: KeyboardEvent) {
    if (e.key === 'Escape') {
      e.preventDefault();
      e.stopPropagation();
      onClose();
    } else if (e.key === 'Enter' && !(e.target instanceof HTMLButtonElement)) {
      e.preventDefault();
      e.stopPropagation();
      void add();
    } else if ((e.key === 'ArrowUp' || e.key === 'ArrowDown') && !e.altKey && !e.ctrlKey && !e.metaKey) {
      e.preventDefault();
      e.stopPropagation();
      stepBy(e.key === 'ArrowUp' ? 1 : -1);
    }
  }

  onMount(() => {
    document.addEventListener('keydown', handleKeydown, true);
    void tick().then(() => inputEl?.focus());
  });
  onDestroy(() => {
    document.removeEventListener('keydown', handleKeydown, true);
  });
</script>

<!-- svelte-ignore a11y_click_events_have_key_events, a11y_no_static_element_interactions -->
<div
  class="fixed inset-0 z-50 bg-black/70 flex items-end sm:items-center justify-center p-2 sm:p-4"
  onclick={(e) => {
    if (e.target === e.currentTarget) onClose();
  }}
  role="dialog"
  data-tn-modal
  aria-modal="true"
  aria-label="Fill series"
  tabindex="-1"
  data-fill-dialog
>
  <div class="bg-neutral-950 border border-neutral-700 rounded-box shadow-2xl w-full max-w-lg flex flex-col gap-3 p-4 text-sm min-w-0">
    <div class="flex items-center justify-between gap-2 min-w-0">
      <h2 class="font-bold truncate min-w-0">Fill after <span class="font-normal opacity-70">{lastName}</span></h2>
      <button type="button" class="btn btn-xs btn-ghost shrink-0" onclick={onClose} aria-label="Close">✕ Esc</button>
    </div>

    <div class="flex items-center gap-1.5 min-w-0">
      <button
        type="button"
        class="btn btn-sm btn-square shrink-0"
        onclick={() => stepBy(-1)}
        disabled={mode === 'next' && offset <= 1 && edited === null}
        title="Earlier (↓)"
        aria-label="Earlier"
        data-fill-down
      >−</button>
      <input
        bind:this={inputEl}
        class="input input-sm input-bordered bg-black flex-1 min-w-0 font-mono"
        value={inputValue}
        oninput={(e) => { edited = (e.currentTarget as HTMLInputElement).value; }}
        aria-label="Name to add"
        data-fill-name
      />
      <button
        type="button"
        class="btn btn-sm btn-square shrink-0"
        onclick={() => stepBy(1)}
        title="Later (↑)"
        aria-label="Later"
        data-fill-up
      >+</button>
    </div>

    <div class="flex flex-wrap items-center gap-1.5">
      <button
        type="button"
        class="btn btn-xs {mode === 'next' && edited === null ? 'btn-active' : 'btn-ghost'}"
        onclick={() => setMode('next')}
        data-fill-next
      >Next</button>
      <button
        type="button"
        class="btn btn-xs {mode === 'today' && edited === null ? 'btn-active' : 'btn-ghost'}"
        onclick={() => setMode('today')}
        disabled={!hasToday}
        title={hasToday ? 'Jump to today' : 'No date, week, month, quarter or weekday in the name'}
        data-fill-today
      >Today</button>
      <button
        type="button"
        class="btn btn-xs {mode === 'upto' && edited === null ? 'btn-active' : 'btn-ghost'}"
        onclick={() => setMode('upto')}
        disabled={upTo.length === 0}
        title={!hasToday
          ? 'No date, week, month, quarter or weekday in the name'
          : upTo.length === 0
            ? 'Already up to today'
            : `Every missing one up to today (${upTo.length})`}
        data-fill-upto
      >Up to today{upTo.length > 0 ? ` (${upTo.length})` : ''}</button>
      <label class="flex items-center gap-1 ml-auto {mode === 'upto' || edited !== null ? 'opacity-40' : ''}">
        <span class="opacity-70">×</span>
        <input
          type="number"
          min="1"
          max={MAX_FILL}
          class="input input-xs input-bordered bg-black w-16"
          value={count}
          disabled={mode === 'upto' || edited !== null}
          oninput={(e) => {
            const v = Number((e.currentTarget as HTMLInputElement).value);
            if (Number.isInteger(v) && v >= 1 && v <= MAX_FILL) count = v;
          }}
          aria-label="How many"
          data-fill-count
        />
      </label>
    </div>

    <div class="flex flex-wrap items-center gap-2 text-xs">
      <label
        class="flex items-center gap-2 select-none {carryItems.length === 0 ? 'opacity-40 cursor-not-allowed' : 'cursor-pointer'}"
        title={carryItems.length === 0
          ? 'No uncompleted children (completed field unchecked) under this node'
          : `${carryMode === 'move' ? 'Move' : 'Copy'} ${carryItems.length} uncompleted child node(s) into the last created node`}
      >
        <input
          type="checkbox"
          class="checkbox checkbox-xs checkbox-primary"
          bind:checked={carryUncompleted}
          disabled={carryItems.length === 0}
          data-fill-carry
        />
        <span>Carry over uncompleted children ({carryItems.length})</span>
      </label>
      {#if carryItems.length > 0}
        <div
          class="join ml-auto {carryUncompleted ? '' : 'opacity-50'}"
          role="group"
          aria-label="Carry over mode"
        >
          <button
            type="button"
            class="btn btn-xs join-item {carryMode === 'move' ? 'btn-primary' : 'btn-ghost border border-neutral-700'}"
            onclick={() => { carryMode = 'move'; carryUncompleted = true; }}
            aria-pressed={carryMode === 'move'}
            title="Move uncompleted children into the last created node"
            data-fill-carry-move
          >Move</button>
          <button
            type="button"
            class="btn btn-xs join-item {carryMode === 'copy' ? 'btn-primary' : 'btn-ghost border border-neutral-700'}"
            onclick={() => { carryMode = 'copy'; carryUncompleted = true; }}
            aria-pressed={carryMode === 'copy'}
            title="Copy uncompleted children into the last created node (keep originals)"
            data-fill-carry-copy
          >Copy</button>
        </div>
      {/if}
    </div>

    <div class="text-xs flex flex-col gap-0.5 min-w-0" data-fill-preview>
      {#if toAdd.length === 0}
        <span class="text-warning">{proposal === null ? 'No value for that (out of range)' : 'Nothing to add'}</span>
      {:else}
        <span class="opacity-60">Adds {toAdd.length} node{toAdd.length === 1 ? '' : 's'} below '{lastName}':</span>
        {#each toAdd.slice(0, 6) as n, i (i)}
          <span class="truncate font-mono">{n}</span>
        {/each}
        {#if toAdd.length > 6}
          <span class="opacity-60">… {toAdd.length - 6} more, to <span class="font-mono">{toAdd[toAdd.length - 1]}</span></span>
        {/if}
        {#if carryUncompleted && carryItems.length > 0}
          <div class="mt-1 pl-2 border-l border-neutral-700 flex flex-col gap-0.5 text-info/90" data-fill-carry-preview>
            <span class="opacity-60">{carryMode === 'move' ? 'Moves' : 'Copies'} into '{toAdd[toAdd.length - 1]}':</span>
            {#each carryItems.slice(0, 8) as item (item.id)}
              <span class="truncate font-mono" style="padding-left: {item.depth * 0.75}rem">↳ {item.name}</span>
            {/each}
            {#if carryItems.length > 8}
              <span class="opacity-60">… {carryItems.length - 8} more {carryMode === 'move' ? 'moved' : 'copied'}</span>
            {/if}
          </div>
        {/if}
      {/if}
    </div>

    <div class="flex items-center justify-between gap-2">
      <span class="text-[11px] opacity-50 hidden sm:inline">↑ ↓ step · Enter add · Esc cancel</span>
      <button
        type="button"
        class="btn btn-sm btn-primary ml-auto"
        onclick={() => void add()}
        disabled={toAdd.length === 0 || ctrl.readonly}
        data-fill-add
      >Add{toAdd.length > 1 ? ` ${toAdd.length}` : ''}</button>
    </div>
  </div>
</div>
