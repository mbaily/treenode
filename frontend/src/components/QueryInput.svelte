<script lang="ts">
  import { tick } from 'svelte';
  import type { DbController } from '../lib/controller.svelte';
  import {
    applyQuerySuggestion,
    getQuerySuggestions,
    type QuerySuggestion,
  } from '../lib/domain/query_complete';

  interface Props {
    ctrl: DbController;
    value?: string;
    multiline?: boolean;
    rows?: number;
    id?: string;
    name?: string;
    placeholder?: string;
    ariaLabel?: string;
    required?: boolean;
    className?: string;
    wrapperClass?: string;
    onInput?: (val: string) => void;
  }

  let {
    ctrl,
    value = $bindable(''),
    multiline = false,
    rows = 1,
    id,
    name,
    placeholder = '',
    ariaLabel,
    required = false,
    className = '',
    wrapperClass = 'flex-1 min-w-[12rem]',
    onInput,
  }: Props = $props();

  let inputEl = $state<HTMLInputElement | HTMLTextAreaElement | null>(null);
  let focused = $state(false);
  let dismissed = $state(false);
  let cursorPos = $state(0);
  let activeIdx = $state(-1);

  let ac = $derived.by(() => {
    if (!focused || dismissed) return null;
    return getQuerySuggestions(ctrl.tables, ctrl.index, value, cursorPos);
  });

  $effect(() => {
    const len = ac?.items.length ?? 0;
    if (len === 0 || activeIdx >= len) {
      activeIdx = -1;
    }
  });

  function syncTextareaHeight() {
    if (!multiline || !(inputEl instanceof HTMLTextAreaElement)) return;
    inputEl.style.height = 'auto';
    const maxH = 160;
    const h = Math.min(inputEl.scrollHeight, maxH);
    if (h > 0) inputEl.style.height = `${h}px`;
  }

  $effect(() => {
    // Re-sync height when value changes programmatically
    void value;
    if (multiline) {
      void tick().then(syncTextareaHeight);
    }
  });

  function syncCursor() {
    if (!inputEl) return;
    cursorPos = inputEl.selectionStart ?? value.length;
  }

  function handleInput(e: Event) {
    const target = e.currentTarget as HTMLInputElement | HTMLTextAreaElement;
    value = target.value;
    cursorPos = target.selectionStart ?? value.length;
    dismissed = false;
    activeIdx = -1;
    onInput?.(value);
    syncTextareaHeight();
  }

  function acceptSuggestion(item: QuerySuggestion) {
    if (!ac) return;
    const next = applyQuerySuggestion(value, ac, item);
    value = next.value;
    cursorPos = next.cursor;
    activeIdx = -1;
    // Keep popup open if we just completed a prefix like `type:` or `under:` so its values appear immediately
    dismissed = !(item.insert.endsWith(':') || item.insert.endsWith('('));
    onInput?.(value);
    void tick().then(() => {
      if (inputEl) {
        inputEl.focus();
        inputEl.setSelectionRange(next.cursor, next.cursor);
        syncTextareaHeight();
      }
    });
  }

  function handleKeydown(e: KeyboardEvent) {
    if (ac && ac.items.length > 0) {
      if (e.key === 'ArrowDown') {
        e.preventDefault();
        activeIdx = (activeIdx + 1) % ac.items.length;
        return;
      }
      if (e.key === 'ArrowUp') {
        e.preventDefault();
        activeIdx = activeIdx <= 0 ? ac.items.length - 1 : activeIdx - 1;
        return;
      }
      if (e.key === 'Tab') {
        e.preventDefault();
        acceptSuggestion(ac.items[activeIdx >= 0 ? activeIdx : 0]);
        return;
      }
      if (e.key === 'Enter' && activeIdx >= 0) {
        e.preventDefault();
        acceptSuggestion(ac.items[activeIdx]);
        return;
      }
      if (e.key === 'Escape') {
        e.preventDefault();
        dismissed = true;
        activeIdx = -1;
        return;
      }
    }
    if (multiline && (e.ctrlKey || e.metaKey) && e.key === 'Enter') {
      e.preventDefault();
      inputEl?.form?.requestSubmit();
    }
  }
</script>

<div class="relative {wrapperClass}">
  {#if multiline}
    <textarea
      bind:this={inputEl}
      {id}
      {name}
      {rows}
      {required}
      {value}
      {placeholder}
      aria-label={ariaLabel}
      autocomplete="off"
      spellcheck="false"
      class="w-full resize-y leading-snug {className}"
      oninput={handleInput}
      onfocus={() => {
        focused = true;
        dismissed = false;
        syncCursor();
        syncTextareaHeight();
      }}
      onblur={() => {
        focused = false;
        activeIdx = -1;
      }}
      onclick={syncCursor}
      onkeyup={(e) => {
        if (!['ArrowDown', 'ArrowUp', 'Enter', 'Tab', 'Escape'].includes(e.key)) {
          syncCursor();
        }
      }}
      onkeydown={handleKeydown}
    ></textarea>
  {:else}
    <input
      bind:this={inputEl}
      type="text"
      {id}
      {name}
      {required}
      {value}
      {placeholder}
      aria-label={ariaLabel}
      autocomplete="off"
      spellcheck="false"
      class="w-full {className}"
      oninput={handleInput}
      onfocus={() => {
        focused = true;
        dismissed = false;
        syncCursor();
      }}
      onblur={() => {
        focused = false;
        activeIdx = -1;
      }}
      onclick={syncCursor}
      onkeyup={(e) => {
        if (!['ArrowDown', 'ArrowUp', 'Enter', 'Tab', 'Escape'].includes(e.key)) {
          syncCursor();
        }
      }}
      onkeydown={handleKeydown}
    />
  {/if}

  {#if ac && ac.items.length > 0}
    <ul
      class="absolute left-0 right-0 top-full mt-1 z-50 bg-neutral-950 border border-neutral-700 rounded shadow-xl max-h-56 overflow-y-auto text-xs py-1"
      role="listbox"
      data-query-ac-list
    >
      {#each ac.items as item, idx (`${item.kind}:${item.insert}`)}
        <li>
          <button
            type="button"
            class="w-full flex items-center justify-between gap-2 px-2 py-1 text-left font-mono hover:bg-neutral-800 {idx === activeIdx ? 'bg-neutral-800 text-primary' : ''}"
            data-query-ac-item
            onmousedown={(e) => {
              e.preventDefault();
              acceptSuggestion(item);
            }}
          >
            <span class="truncate">{item.label}</span>
            <span class="opacity-50 font-sans text-[11px] shrink-0">{item.detail}</span>
          </button>
        </li>
      {/each}
    </ul>
  {/if}
</div>
