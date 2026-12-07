<script lang="ts">
  /**
   * Single-row, horizontally scrollable Markdown formatting toolbar.
   *
   * Stays strictly on one line across both mobile and desktop viewports
   * (`flex-nowrap` + `.tn-md-toolbar` horizontal touch scrolling) and keeps
   * focus/selection inside the bound `<textarea>`.
   */
  import { tick } from 'svelte';
  import { applyMarkdownAction, type MarkdownAction } from '../lib/domain/md_toolbar';

  interface Props {
    textarea: HTMLTextAreaElement | null;
    value: string;
    onChange: (next: string) => void;
    disabled?: boolean;
    hiddenOnMobile?: boolean;
    class?: string;
  }

  let {
    textarea,
    value,
    onChange,
    disabled = false,
    hiddenOnMobile = false,
    class: extraClass = '',
  }: Props = $props();

  interface ToolbarItem {
    action: MarkdownAction;
    label: string;
    ariaLabel: string;
    title: string;
    labelClass?: string;
  }

  const GROUPS: ToolbarItem[][] = [
    [
      { action: 'bold', label: 'B', ariaLabel: 'Bold', title: 'Bold (**text**, Ctrl+B)', labelClass: 'font-bold' },
      { action: 'italic', label: 'I', ariaLabel: 'Italic', title: 'Italic (*text*, Ctrl+I)', labelClass: 'italic' },
      { action: 'strike', label: 'S', ariaLabel: 'Strikethrough', title: 'Strikethrough (~~text~~)', labelClass: 'line-through' },
      { action: 'code', label: '`', ariaLabel: 'Inline code', title: 'Inline code (`code`)' },
    ],
    [
      { action: 'h1', label: 'H1', ariaLabel: 'Heading 1', title: 'Heading 1 (# )', labelClass: 'font-bold' },
      { action: 'h2', label: 'H2', ariaLabel: 'Heading 2', title: 'Heading 2 (## )', labelClass: 'font-bold' },
      { action: 'h3', label: 'H3', ariaLabel: 'Heading 3', title: 'Heading 3 (### )', labelClass: 'font-bold' },
    ],
    [
      { action: 'ul', label: '•', ariaLabel: 'Bullet list', title: 'Bullet list (- item)' },
      { action: 'ol', label: '1.', ariaLabel: 'Numbered list', title: 'Numbered list (1. item)' },
      { action: 'task', label: '[ ]', ariaLabel: 'Task list', title: 'Task list (- [ ] item)' },
      { action: 'quote', label: '>', ariaLabel: 'Blockquote', title: 'Blockquote (> text)' },
    ],
    [
      { action: 'link', label: 'Link', ariaLabel: 'Link', title: 'Link ([text](url))' },
      { action: 'wikilink', label: '[[]]', ariaLabel: 'Wiki link', title: 'Wiki link ([[node]])' },
      { action: 'codeblock', label: '```', ariaLabel: 'Code block', title: 'Code block (```)' },
      { action: 'table', label: 'Table', ariaLabel: 'Table', title: 'Insert Markdown table' },
      { action: 'hr', label: '---', ariaLabel: 'Horizontal rule', title: 'Horizontal rule (---)' },
    ],
    [
      { action: 'indent', label: '⇥', ariaLabel: 'Indent', title: 'Indent lines (+2 spaces)' },
      { action: 'outdent', label: '⇤', ariaLabel: 'Outdent', title: 'Outdent lines (-2 spaces)' },
    ],
  ];

  async function apply(action: MarkdownAction) {
    if (disabled) return;
    const ta = textarea;
    const cur = ta ? ta.value : value;
    const start = ta ? ta.selectionStart : cur.length;
    const end = ta ? ta.selectionEnd : cur.length;
    const prevScroll = ta ? ta.scrollTop : 0;
    const res = applyMarkdownAction(action, cur, start, end);
    onChange(res.text);
    await tick();
    if (ta) {
      ta.focus({ preventScroll: true });
      ta.setSelectionRange(res.selectionStart, res.selectionEnd);
      ta.scrollTop = prevScroll;
    }
  }
</script>

<div
  class="tn-md-toolbar {hiddenOnMobile ? 'hidden md:flex' : 'flex'} flex-nowrap items-center gap-0.5 px-1.5 py-1 bg-neutral-950 select-none min-w-0 w-full {extraClass}"
  role="toolbar"
  aria-label="Markdown formatting"
  data-md-toolbar
>
  {#each GROUPS as group, gi (gi)}
    {#if gi > 0}
      <span class="w-px h-4 bg-neutral-800 mx-0.5 shrink-0" aria-hidden="true"></span>
    {/if}
    {#each group as item (item.action)}
      <button
        type="button"
        class="btn btn-sm btn-ghost h-7 min-h-7 px-2 font-mono text-xs shrink-0 whitespace-nowrap"
        onmousedown={(e) => e.preventDefault()}
        onclick={() => void apply(item.action)}
        {disabled}
        title={item.title}
        aria-label={item.ariaLabel}
        data-md-action={item.action}
      >
        <span class={item.labelClass}>{item.label}</span>
      </button>
    {/each}
  {/each}
</div>
