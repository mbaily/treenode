<script lang="ts">
  import { onDestroy, onMount } from 'svelte';

  interface Props {
    onClose: () => void;
  }

  let { onClose }: Props = $props();

  interface ShortcutSection {
    title: string;
    items: [string, string][];
  }

  const SECTIONS: ShortcutSection[] = [
    {
      title: 'Global & Search',
      items: [
        ['/', 'Focus search bar'],
        ['⌘K / Ctrl+K', 'Focus & select search bar'],
        ["'<letter>  or  `<letter>", 'Jump to lettered bookmark'],
        ['?query', 'Run structured v2 filter DSL in search bar'],
        ['Tab', 'Accept query autocomplete (#tag, type:, under:, field)'],
        ['↑ / ↓ / Enter', 'Navigate search results or autocomplete suggestions'],
        ['Esc', 'Close search dropdown, autocomplete, or modal'],
        ['?', 'Open or close this keyboard shortcuts reference'],
      ],
    },
    {
      title: 'Tree & Queries',
      items: [
        ['↑ / ↓  or  j / k', 'Move the current row in the tree'],
        ['← / →  or  l', 'Collapse / expand (or go to parent / first child)'],
        ['h', 'Go to the parent (collapses nothing)'],
        ['Enter  or  e', 'Edit the current node\'s notes full screen'],
        ['N', 'Subtree notes: the current node and everything below it on one page (edit all as one document)'],
        ['F2', 'Inline-rename the selected or current node in the tree'],
        ['+', 'Fill series: add a sibling below continuing the name (next date, number…)'],
        ['g +', 'Fill… with a preview: step the value (↑ ↓), Today, Up to today, ×N, or edit the name'],
        ['Drag & drop row', 'Drop on top/bottom edge to reorder, middle to reparent'],
        ['Enter (inline rename)', 'Save new node name; Esc cancels'],
        ['Ctrl+Enter / ⌘+Enter', 'Submit multi-line saved search query form'],
      ],
    },
    {
      title: 'Notes editor (full screen)',
      items: [
        ['Ctrl+S / ⌘+S', 'Save (stay in the editor)'],
        ['Esc', 'Close (asks if there are unsaved changes)'],
        ['Alt+↓ / Alt+↑', 'Save and edit the next / previous node\'s notes'],
        ['Tab', 'Indent (two spaces)'],
      ],
    },
    {
      title: 'Spreadsheet',
      items: [
        ['Arrow keys / Tab / Enter', 'Move cell cursor (Shift+Tab / Shift+Enter reverses)'],
        ['Shift+Arrows', 'Extend cell range selection'],
        ['Type / F2 / Enter', 'Edit active cell inline'],
        ['F4 (formula point mode)', 'Cycle absolute/relative cell reference ($)'],
        ['Delete / Backspace', 'Clear selected cell(s)'],
        ['Ctrl+C / Ctrl+V', 'Copy / paste range as TSV'],
        ['Ctrl+Z / Ctrl+Y', 'Undo / redo spreadsheet change'],
        ['Esc', 'Cancel cell edit or exit formula point mode'],
      ],
    },
    {
      title: 'Markdown Reader',
      items: [
        ['t', 'Toggle Table of Contents sidebar'],
        ['f', 'Toggle Links sidebar'],
        ['Esc', 'Close full-screen Markdown reader'],
      ],
    },
  ];

  function handleKeydown(e: KeyboardEvent) {
    if (e.key === 'Escape' || (e.key === '?' && !e.ctrlKey && !e.metaKey && !e.altKey)) {
      e.preventDefault();
      e.stopPropagation();
      onClose();
    }
  }

  onMount(() => {
    document.addEventListener('keydown', handleKeydown, true);
  });
  onDestroy(() => {
    document.removeEventListener('keydown', handleKeydown, true);
  });
</script>

<!-- svelte-ignore a11y_click_events_have_key_events, a11y_no_static_element_interactions -->
<div
  class="fixed inset-0 z-50 bg-black/80 backdrop-blur-sm flex items-center justify-center p-4"
  onclick={(e) => {
    if (e.target === e.currentTarget) onClose();
  }}
  role="dialog"
  data-tn-modal
  aria-modal="true"
  aria-label="Keyboard shortcuts"
  tabindex="-1"
  data-shortcuts-modal
>
  <div class="bg-neutral-950 border border-neutral-700 rounded-box shadow-2xl max-w-2xl w-full max-h-[85vh] flex flex-col overflow-hidden">
    <div class="flex items-center justify-between gap-2 px-4 py-2.5 border-b border-neutral-800">
      <h2 class="font-bold text-base">Keyboard Shortcuts</h2>
      <button
        type="button"
        class="btn btn-xs btn-ghost"
        onclick={onClose}
        aria-label="Close shortcuts"
      >✕ Esc</button>
    </div>
    <div class="p-4 overflow-y-auto grid grid-cols-1 sm:grid-cols-2 gap-4 text-xs">
      {#each SECTIONS as sec (sec.title)}
        <section class="flex flex-col gap-1.5">
          <h3 class="uppercase tracking-wide opacity-60 font-semibold text-[11px] border-b border-neutral-800 pb-1">
            {sec.title}
          </h3>
          <dl class="flex flex-col gap-1">
            {#each sec.items as [keys, desc] (keys)}
              <div class="flex items-baseline justify-between gap-3 py-0.5">
                <dt class="font-mono text-info shrink-0">{keys}</dt>
                <dd class="opacity-80 text-right">{desc}</dd>
              </div>
            {/each}
          </dl>
        </section>
      {/each}
    </div>
  </div>
</div>
