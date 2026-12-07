<script lang="ts">
  /**
   * Full-screen notes editor (the web counterpart of the TUI's $EDITOR flow).
   *
   * Header: ◀ ▶ (save and step to the previous/next node, staying in the
   * editor) · node path · tree (show the node in the tree) · ↗ (open the
   * node's page) · 👁 preview · ☰ outline · ✕ close · ✓ save.
   * Keys: Ctrl/⌘+S save, Esc close, Alt+↑/↓ previous/next, Tab indents.
   * Saves only when the text changed (no writes while stepping through notes).
   */
  import { onDestroy, onMount, tick } from 'svelte';
  import type { DbController } from '../lib/controller.svelte';
  import { extractMarkdownOutline, renderMarkdown } from '../lib/domain/markdown';
  import { applyMarkdownAction, markdownShortcutAction } from '../lib/domain/md_toolbar';
  import { missingFileLinkMessage } from '../lib/mdlinks';
  import Icons from './Icons.svelte';
  import MarkdownToolbar from './MarkdownToolbar.svelte';

  interface Props {
    ctrl: DbController;
    nodeId: number;
    /** Node ids in the order ◀ ▶ step through (the rows as shown in the tree). */
    order: () => number[];
    /** Closed (saved or cancelled); lastId is the node whose notes were last open. */
    onClose: (lastId: number) => void;
    /** ↗: open this node's page. */
    onOpenNode: (id: number) => void;
    /** Show this node in the tree view (default: just close). */
    onShowInTree?: (id: number) => void;
    /** ◀ ▶ moved to another node (DbShell keeps the URL node/ID/edit in step). */
    onNodeChange?: (id: number) => void;
    /** Unsaved changes appeared/went (so the back button can ask first). */
    onDirtyChange?: (dirty: boolean) => void;
    /** Hands out save() so the host can save on Back. */
    registerSave?: (save: () => Promise<boolean>) => void;
  }

  let { ctrl, nodeId, order, onClose, onOpenNode, onShowInTree, onNodeChange, onDirtyChange, registerSave }: Props = $props();

  let id = $state(0);
  let original = $state('');
  let draft = $state('');
  let preview = $state(false);
  let outlineOpen = $state(false);
  let saving = $state(false);
  let textareaEl = $state<HTMLTextAreaElement | null>(null);
  let rootEl = $state<HTMLDivElement | null>(null);

  let dirty = $derived(draft !== original);
  $effect(() => onDirtyChange?.(dirty));
  let path = $derived.by(() => {
    void ctrl.rev;
    return ctrl.index.isLive(id) ? ctrl.index.path(id, ' / ') : `#${id}`;
  });
  let readonly = $derived(ctrl.readonly);
  let html = $derived(preview ? renderMarkdown(draft, ctrl.index, id) : '');
  let headings = $derived(outlineOpen ? extractMarkdownOutline(draft, ctrl.index, id).headings : []);
  let position = $derived.by(() => {
    void ctrl.rev;
    const seq = order();
    const i = seq.indexOf(id);
    return { i, n: seq.length, prev: i > 0 ? seq[i - 1] : null, next: i >= 0 && i < seq.length - 1 ? seq[i + 1] : null };
  });

  function notesOf(nid: number): string {
    return ctrl.tables.node.find((n) => n.id === nid)?.notes ?? '';
  }

  async function load(nid: number) {
    id = nid;
    onNodeChange?.(nid);
    original = notesOf(nid);
    draft = original;
    outlineOpen = false;
    ctrl.current = nid;
    await tick();
    if (textareaEl) {
      textareaEl.scrollTop = 0;
      textareaEl.setSelectionRange(0, 0);
      if (!preview) textareaEl.focus({ preventScroll: true });
    }
  }

  /** Save if changed; resolves false if saving failed (the editor stays open). */
  async function save(): Promise<boolean> {
    if (!dirty || readonly) return true;
    saving = true;
    const clean = draft.replace(/\r\n/g, '\n');
    const r = await ctrl.run(() => ctrl.client.setNotes(id, clean), ['node.notes_saved', 'notes saved']);
    saving = false;
    if (r === null) return false;
    original = clean;
    draft = clean;
    return true;
  }

  // svelte-ignore state_referenced_locally
  registerSave?.(() => save());

  async function step(target: number | null) {
    if (target === null || saving) return;
    if (await save()) await load(target);
  }

  /** Plain left click: handle in place; modified/middle clicks open the link in a new tab. */
  function plainClick(e: MouseEvent): boolean {
    if (e.button !== 0 || e.metaKey || e.ctrlKey || e.shiftKey || e.altKey) return false;
    e.preventDefault();
    return true;
  }

  function close() {
    if (dirty && !confirm('Discard your changes to these notes?')) return;
    onClose(id);
  }

  /** Before leaving for another view: offer to save; false means stay. */
  async function saveBeforeLeaving(what: string): Promise<boolean> {
    if (!dirty) return true;
    if (!confirm(`Save your changes and ${what}?`)) return false;
    return save();
  }

  async function openNode() {
    if (await saveBeforeLeaving('open the node')) onOpenNode(id);
  }

  async function showInTree() {
    if (!(await saveBeforeLeaving('show the node in the tree'))) return;
    if (onShowInTree) onShowInTree(id);
    else onClose(id);
  }

  /** Put the cursor on a heading's line and scroll it to the top. */
  async function jumpToHeading(h: { level: number; text: string }) {
    outlineOpen = false;
    preview = false;
    await tick();
    const ta = textareaEl;
    if (!ta) return;
    const lines = draft.split('\n');
    const want = h.text.trim();
    const i = lines.findIndex((l) => {
      const m = /^(#{1,6})\s+(.*?)\s*#*\s*$/.exec(l);
      return m && m[1].length === h.level && m[2].trim() === want;
    });
    if (i < 0) return;
    const offset = lines.slice(0, i).reduce((s, l) => s + l.length + 1, 0);
    ta.focus({ preventScroll: true });
    ta.setSelectionRange(offset, offset);
    const lh = parseFloat(getComputedStyle(ta).lineHeight) || 20;
    ta.scrollTop = Math.max(0, i * lh - lh);
  }

  /**
   * Links in the preview: wiki links open that node's notes here (saving
   * first); #heading links (a table of contents) scroll the preview there,
   * instead of following the href, which <base href> would point at the tree.
   */
  function handlePreviewClick(e: MouseEvent) {
    const t = e.target as HTMLElement | null;
    const jump = t?.closest('[data-md-jump]') as HTMLElement | null;
    if (jump?.dataset.mdJump) {
      e.preventDefault();
      const box = e.currentTarget as HTMLElement;
      const h = box.querySelector(`[data-md-heading="${CSS.escape(jump.dataset.mdJump)}"]`) as HTMLElement | null;
      if (h) box.scrollTo({ top: h.offsetTop - box.offsetTop, behavior: 'smooth' });
      return;
    }
    const wiki = t?.closest('[data-wiki-node]') as HTMLElement | null;
    if (wiki?.dataset.wikiNode) {
      e.preventDefault();
      void step(Number(wiki.dataset.wikiNode));
      return;
    }
    const missingFile = missingFileLinkMessage(t);
    if (missingFile) ctrl.showToast('link.file_missing', missingFile, true);
  }

  function handleTextareaKeydown(e: KeyboardEvent) {
    if (readonly) return;
    if (e.key === 'Tab' && !e.ctrlKey && !e.metaKey && !e.altKey) {
      // Tab indents (two spaces) instead of leaving the editor
      e.preventDefault();
      const ta = e.currentTarget as HTMLTextAreaElement;
      const { selectionStart: a, selectionEnd: b } = ta;
      draft = draft.slice(0, a) + '  ' + draft.slice(b);
      void tick().then(() => ta.setSelectionRange(a + 2, a + 2));
      return;
    }
    const action = markdownShortcutAction(e);
    if (action) {
      e.preventDefault();
      const ta = e.currentTarget as HTMLTextAreaElement;
      const prevScroll = ta.scrollTop;
      const res = applyMarkdownAction(action, ta.value, ta.selectionStart, ta.selectionEnd);
      draft = res.text;
      void tick().then(() => {
        ta.setSelectionRange(res.selectionStart, res.selectionEnd);
        ta.scrollTop = prevScroll;
      });
    }
  }

  function handleKeydown(e: KeyboardEvent) {
    if ((e.ctrlKey || e.metaKey) && !e.altKey && e.key.toLowerCase() === 's') {
      e.preventDefault();
      void save();
    } else if (e.key === 'Escape') {
      e.preventDefault();
      if (outlineOpen) outlineOpen = false;
      else close();
    } else if (e.altKey && !e.ctrlKey && !e.metaKey && (e.key === 'ArrowDown' || e.key === 'ArrowUp')) {
      e.preventDefault();
      void step(e.key === 'ArrowDown' ? position.next : position.prev);
    }
  }

  function handleBeforeUnload(e: BeforeUnloadEvent) {
    if (dirty) e.preventDefault();
  }

  // Phones: keep the editor inside the visible area above the on-screen keyboard.
  function fitViewport() {
    const vv = window.visualViewport;
    if (!rootEl || !vv) return;
    rootEl.style.height = `${vv.height}px`;
    rootEl.style.top = `${vv.offsetTop}px`;
  }

  let prevOverflow = '';
  onMount(() => {
    void load(nodeId);
    document.addEventListener('keydown', handleKeydown);
    window.addEventListener('beforeunload', handleBeforeUnload);
    window.visualViewport?.addEventListener('resize', fitViewport);
    window.visualViewport?.addEventListener('scroll', fitViewport);
    fitViewport();
    // The editor covers the page: stop the page behind it scrolling.
    prevOverflow = document.documentElement.style.overflow;
    document.documentElement.style.overflow = 'hidden';
  });
  onDestroy(() => {
    document.removeEventListener('keydown', handleKeydown);
    window.removeEventListener('beforeunload', handleBeforeUnload);
    window.visualViewport?.removeEventListener('resize', fitViewport);
    window.visualViewport?.removeEventListener('scroll', fitViewport);
    document.documentElement.style.overflow = prevOverflow;
  });
</script>

<div
  bind:this={rootEl}
  class="fixed inset-x-0 top-0 h-[100dvh] z-50 bg-black flex flex-col"
  role="dialog"
  aria-modal="true"
  aria-label="Notes editor"
  data-tn-modal
  data-notes-editor
>
  <div class="flex items-center gap-1 px-1 py-1 border-b border-neutral-800 min-w-0">
    <div class="join shrink-0">
      <button
        type="button"
        class="btn btn-sm btn-ghost btn-square join-item"
        onclick={() => void step(position.prev)}
        disabled={position.prev === null || saving}
        title="Save and edit the previous node's notes (Alt+↑)"
        aria-label="Previous node"
      ><Icons name="chevron_left" /></button>
      <button
        type="button"
        class="btn btn-sm btn-ghost btn-square join-item"
        onclick={() => void step(position.next)}
        disabled={position.next === null || saving}
        title="Save and edit the next node's notes (Alt+↓)"
        aria-label="Next node"
      ><Icons name="chevron_right" /></button>
    </div>
    <div class="flex-1 min-w-0 flex items-center gap-1.5 px-1" title={path}>
      {#if dirty}<span class="w-2 h-2 rounded-full bg-warning shrink-0" title="Unsaved changes" data-notes-dirty></span>{/if}
      <span class="truncate text-sm" data-notes-path>{path}</span>
      {#if readonly}<span class="badge badge-ghost badge-xs shrink-0">read-only</span>{/if}
    </div>
    <a
      href="home?reveal={id}"
      class="btn btn-sm btn-ghost btn-square shrink-0"
      onclick={(e) => { if (plainClick(e)) void showInTree(); }}
      title="Show this node in the tree"
      aria-label="Show in tree"
    ><Icons name="tree" /></a>
    <a
      href="node/{id}"
      class="btn btn-sm btn-ghost btn-square shrink-0"
      onclick={(e) => { if (plainClick(e)) void openNode(); }}
      title="Open this node's page"
      aria-label="Open node"
    ><Icons name="open_node" /></a>
    <button
      type="button"
      class="btn btn-sm btn-square shrink-0 {preview ? 'btn-active' : 'btn-ghost'}"
      onclick={() => { preview = !preview; }}
      title="Preview"
      aria-label="Preview"
      aria-pressed={preview}
    ><Icons name="eye" /></button>
    <button
      type="button"
      class="btn btn-sm btn-square shrink-0 {outlineOpen ? 'btn-active' : 'btn-ghost'}"
      onclick={() => { outlineOpen = !outlineOpen; }}
      title="Outline: jump to a heading"
      aria-label="Outline"
      aria-pressed={outlineOpen}
    ><Icons name="outline" /></button>
    <button
      type="button"
      class="btn btn-sm btn-ghost btn-square shrink-0"
      onclick={close}
      title="Close (Esc)"
      aria-label="Close"
    ><Icons name="x_mark" /></button>
    <button
      type="button"
      class="btn btn-sm btn-square shrink-0 {dirty ? 'btn-primary' : 'btn-ghost'}"
      onclick={() => void save()}
      disabled={saving || readonly || !dirty}
      title="Save (Ctrl+S)"
      aria-label="Save"
    ><Icons name="check" /></button>
  </div>

  {#if !readonly}
    <MarkdownToolbar
      textarea={textareaEl}
      value={draft}
      onChange={(next) => { draft = next; }}
      hiddenOnMobile={preview}
      class="border-b border-neutral-800 shrink-0"
    />
  {/if}

  <div class="relative flex-1 min-h-0 flex">
    <textarea
      bind:this={textareaEl}
      bind:value={draft}
      onkeydown={handleTextareaKeydown}
      readonly={readonly}
      class="flex-1 min-w-0 h-full resize-none bg-black p-3 font-mono text-sm leading-relaxed outline-none {preview ? 'hidden md:block md:border-r md:border-neutral-800' : ''}"
      placeholder="Notes (Markdown; #hashtags and [[wiki links]] are picked up)"
      aria-label="notes editor"
      spellcheck="true"
    ></textarea>
    {#if preview}
      <!-- svelte-ignore a11y_click_events_have_key_events, a11y_no_static_element_interactions -->
      <div class="flex-1 min-w-0 h-full overflow-y-auto p-3 tn-md text-sm" data-notes-editor-preview onclick={handlePreviewClick}>
        {#if draft.trim()}{@html html}{:else}<p class="opacity-50">Nothing to preview.</p>{/if}
      </div>
    {/if}
    {#if outlineOpen}
      <div class="absolute right-1 top-1 z-10 w-72 max-w-[90vw] max-h-[70%] overflow-y-auto bg-neutral-900 border border-neutral-700 rounded shadow-lg p-1" data-notes-outline>
        {#if headings.length === 0}
          <p class="text-sm opacity-60 p-2">No headings.</p>
        {:else}
          {#each headings as h, i (i)}
            <button
              type="button"
              class="block w-full text-left text-sm truncate rounded px-2 py-1 hover:bg-neutral-800"
              style="padding-left: {0.5 + (h.level - 1) * 0.75}rem"
              onclick={() => void jumpToHeading(h)}
            >{h.text}</button>
          {/each}
        {/if}
      </div>
    {/if}
  </div>
</div>
