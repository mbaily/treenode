<script lang="ts">
  import { onDestroy, onMount } from 'svelte';
  import type { NodeIndex } from '../lib/index';
  import { extractMarkdownOutline, renderMarkdown } from '../lib/domain/markdown';
  import { missingFileLinkMessage, showHeadingInUrl } from '../lib/mdlinks';

  interface Props {
    title: string;
    markdown: string;
    index: NodeIndex;
    nodeId: number;
    onClose: () => void;
    onOpenNode: (id: number, scrollHeading?: string) => void;
    onBrokenWikilink: (target: string, raw: string) => void;
    onAmbiguousWikilink: (candidateIds: number[], scrollHeading?: string) => void;
    onToast?: (message: string) => void;
  }

  let {
    title,
    markdown,
    index,
    nodeId,
    onClose,
    onOpenNode,
    onBrokenWikilink,
    onAmbiguousWikilink,
    onToast,
  }: Props = $props();

  let showToc = $state(true);
  let showLinks = $state(false);
  let bodyEl = $state<HTMLDivElement | null>(null);

  let renderedHtml = $derived(renderMarkdown(markdown, index, nodeId));
  let outline = $derived(extractMarkdownOutline(markdown, index, nodeId));

  function scrollToSlug(slug: string) {
    const el = bodyEl?.querySelector(`[data-md-heading="${CSS.escape(slug)}"]`);
    if (el) el.scrollIntoView({ block: 'start', behavior: 'smooth' });
  }

  function handleBodyClick(e: MouseEvent) {
    const target = e.target as HTMLElement | null;
    if (!target) return;
    const jump = target.closest('[data-md-jump]') as HTMLElement | null;
    if (jump?.dataset.mdJump) {
      e.preventDefault();
      scrollToSlug(jump.dataset.mdJump);
      showHeadingInUrl(jump.dataset.mdJump);
      return;
    }
    const missingFile = missingFileLinkMessage(target);
    if (missingFile) {
      e.preventDefault();
      onToast?.(missingFile);
      return;
    }
    const wiki = target.closest('[data-wiki-node]') as HTMLElement | null;
    if (wiki?.dataset.wikiNode) {
      e.preventDefault();
      onOpenNode(Number(wiki.dataset.wikiNode), wiki.dataset.mdScroll || undefined);
      onClose();
      return;
    }
    const amb = target.closest('[data-wiki-candidates]') as HTMLElement | null;
    if (amb?.dataset.wikiCandidates) {
      e.preventDefault();
      const cands = amb.dataset.wikiCandidates
        .split(',')
        .map(Number)
        .filter((n) => Number.isFinite(n));
      onAmbiguousWikilink(cands, amb.dataset.mdScroll || undefined);
      onClose();
      return;
    }
    const brk = target.closest('[data-wiki-broken]') as HTMLElement | null;
    if (brk?.dataset.wikiBroken) {
      e.preventDefault();
      onBrokenWikilink(brk.dataset.wikiBroken, brk.dataset.wikiRaw || `[[${brk.dataset.wikiBroken}]]`);
      onClose();
    }
  }

  function handleKeydown(e: KeyboardEvent) {
    if (e.key === 'Escape') {
      e.preventDefault();
      onClose();
    } else if (e.key === 't' && !e.ctrlKey && !e.metaKey && !e.altKey) {
      e.preventDefault();
      showToc = !showToc;
    } else if (e.key === 'f' && !e.ctrlKey && !e.metaKey && !e.altKey) {
      e.preventDefault();
      showLinks = !showLinks;
    }
  }

  // The reader covers the page: stop the page behind it scrolling too, or it
  // shows a second (outer) scrollbar beside the reader's own.
  let prevOverflow = '';
  onMount(() => {
    document.addEventListener('keydown', handleKeydown);
    prevOverflow = document.documentElement.style.overflow;
    document.documentElement.style.overflow = 'hidden';
  });
  onDestroy(() => {
    document.removeEventListener('keydown', handleKeydown);
    document.documentElement.style.overflow = prevOverflow;
  });
</script>

<div
  class="fixed inset-0 z-50 bg-black/95 flex flex-col"
  role="dialog"
  data-tn-modal
  aria-modal="true"
  aria-label="Markdown reader: {title}"
  data-md-reader
>
  <div class="flex flex-wrap items-center gap-2 px-4 py-2.5 border-b border-neutral-800 bg-neutral-950">
    <h2 class="font-bold text-base truncate flex-1">{title}</h2>
    <button
      type="button"
      class="btn btn-xs {showToc ? 'btn-active' : 'btn-ghost'}"
      onclick={() => { showToc = !showToc; }}
      title="Toggle Table of Contents (t)"
    >TOC ({outline.headings.length})</button>
    <button
      type="button"
      class="btn btn-xs {showLinks ? 'btn-active' : 'btn-ghost'}"
      onclick={() => { showLinks = !showLinks; }}
      title="Toggle Links panel (f)"
    >Links ({outline.links.length})</button>
    <button type="button" class="btn btn-xs btn-outline" onclick={onClose}>✕ Close (Esc)</button>
  </div>

  <div class="flex flex-1 min-h-0 overflow-hidden">
    {#if showToc && outline.headings.length > 0}
      <aside
        class="w-64 shrink-0 border-r border-neutral-800 bg-neutral-950/60 overflow-y-auto p-3 text-xs flex flex-col gap-1"
        data-md-toc
      >
        <div class="uppercase tracking-wide opacity-50 font-semibold mb-1">Contents</div>
        {#each outline.headings as h (h.slug)}
          <button
            type="button"
            class="text-left hover:text-info truncate py-0.5 shrink-0"
            style="padding-left: {(h.level - 1) * 0.75}rem"
            onclick={() => scrollToSlug(h.slug)}
          >{h.text}</button>
        {/each}
      </aside>
    {/if}

    <!-- svelte-ignore a11y_click_events_have_key_events, a11y_no_static_element_interactions -->
    <div bind:this={bodyEl} class="flex-1 overflow-y-auto p-6" onclick={handleBodyClick}>
      <div class="tn-md max-w-3xl mx-auto text-sm">
        {@html renderedHtml}
      </div>
    </div>

    {#if showLinks}
      <aside
        class="w-72 shrink-0 border-l border-neutral-800 bg-neutral-950/60 overflow-y-auto p-3 text-xs flex flex-col gap-1.5"
        data-md-links
      >
        <div class="uppercase tracking-wide opacity-50 font-semibold mb-1">Links</div>
        {#each outline.links as lk, idx (idx)}
          {#if lk.kind === 'url' && lk.href}
            <a class="link text-info truncate shrink-0" href={lk.href} target="_blank" rel="noopener noreferrer">{lk.label} ↗</a>
          {:else if lk.kind === 'anchor' && lk.heading}
            <button type="button" class="text-left link truncate shrink-0" onclick={() => scrollToSlug(lk.heading!)}>§ {lk.label}</button>
          {:else if lk.status === 'ok' && lk.nodeId != null}
            <button
              type="button"
              class="text-left link truncate shrink-0"
              onclick={() => {
                onOpenNode(lk.nodeId!, lk.heading || undefined);
                onClose();
              }}
            >→ {lk.label}</button>
          {:else if lk.status === 'self_anchor' && lk.heading}
            <button type="button" class="text-left link truncate shrink-0" onclick={() => scrollToSlug(lk.heading!)}>§ {lk.label}</button>
          {:else if lk.status === 'ambiguous' && lk.candidates}
            <button
              type="button"
              class="text-left text-warning hover:underline truncate shrink-0"
              onclick={() => {
                onAmbiguousWikilink(lk.candidates!, lk.heading || undefined);
                onClose();
              }}
            >? {lk.label} ({lk.candidates.length} matches)</button>
          {:else if lk.kind === 'file'}
            <span class="text-error opacity-70 truncate shrink-0" title="{lk.href}: no node named {lk.target}">✗ {lk.label}</span>
          {:else if lk.status === 'broken' && lk.target}
            <button
              type="button"
              class="text-left text-error hover:underline truncate shrink-0"
              onclick={() => {
                onBrokenWikilink(lk.target!, `[[${lk.target}]]`);
                onClose();
              }}
            >+ Create {lk.label}</button>
          {/if}
        {:else}
          <div class="opacity-50">No links in this document.</div>
        {/each}
      </aside>
    {/if}
  </div>
</div>
