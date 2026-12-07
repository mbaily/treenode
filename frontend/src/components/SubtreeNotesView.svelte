<script lang="ts">
  /**
   * Subtree notes (node/ID/notes): the names and notes of a node and all its
   * descendants on one page.
   *
   * Read mode: a summary — each node's name (indented, linking to its page)
   * with its notes rendered as Markdown; live as edits arrive.
   * Edit mode: the whole subtree as one text document (domain/subtreedoc.ts,
   * the same format as the TUI's `g n` in $EDITOR). Saving writes only the
   * names/notes changed since the editor was opened, plus any new '@@@ name'
   * sections as new nodes, as one undo step.
   */
  import { onDestroy, onMount, tick } from 'svelte';
  import type { DbController } from '../lib/controller.svelte';
  import { renderMarkdown } from '../lib/domain/markdown';
  import { applyMarkdownAction, markdownShortcutAction } from '../lib/domain/md_toolbar';
  import { missingFileLinkMessage } from '../lib/mdlinks';
  import * as subtreedoc from '../lib/domain/subtreedoc';
  import Icons from './Icons.svelte';
  import MarkdownToolbar from './MarkdownToolbar.svelte';

  interface Props {
    ctrl: DbController;
    nodeId: number;
    onOpenNode: (id: number) => void;
    onRevealInTree: (id: number) => void;
    onHome: () => void;
  }

  let { ctrl, nodeId, onOpenNode, onRevealInTree, onHome }: Props = $props();

  let rootId = $derived.by(() => {
    void ctrl.rev;
    return ctrl.resolveId('node', nodeId);
  });
  let live = $derived.by(() => {
    void ctrl.rev;
    return ctrl.index.isLive(rootId);
  });
  let sections = $derived.by(() => {
    void ctrl.rev;
    return live ? subtreedoc.subtreeSections(ctrl, rootId) : [];
  });
  let path = $derived.by(() => {
    void ctrl.rev;
    return live ? ctrl.index.path(rootId, ' / ') : `#${nodeId}`;
  });
  let withNotes = $derived(sections.filter((s) => s.notes.trim() !== '').length);

  let notesOnly = $state(false);
  let editing = $state(false);
  let baseText = $state('');
  let draft = $state('');
  let error = $state<string | null>(null);
  let saving = $state(false);
  let textareaEl = $state<HTMLTextAreaElement | null>(null);

  let dirty = $derived(editing && draft !== baseText);
  let readonly = $derived(ctrl.readonly);
  let shown = $derived(notesOnly ? sections.filter((s, i) => i === 0 || s.notes.trim() !== '') : sections);

  function plain(e: MouseEvent): boolean {
    if (e.button !== 0 || e.metaKey || e.ctrlKey || e.shiftKey || e.altKey) return false; // new tab
    e.preventDefault();
    return true;
  }

  async function startEdit(focusId: number | null = null) {
    if (!live) return;
    baseText = subtreedoc.renderSections(sections);
    draft = baseText;
    error = null;
    editing = true;
    await tick();
    if (!textareaEl) return;
    textareaEl.focus({ preventScroll: true });
    // Put the cursor on the first notes line of the section clicked
    let offset = 0;
    if (focusId !== null) {
      const lines = draft.split('\n');
      const i = lines.findIndex((l) => new RegExp(`^@@@ *\\[${focusId}\\]( |$)`).test(l));
      if (i >= 0) {
        offset = lines.slice(0, i + 1).reduce((s, l) => s + l.length + 1, 0);
        const lh = parseFloat(getComputedStyle(textareaEl).lineHeight) || 20;
        textareaEl.scrollTop = Math.max(0, (i - 2) * lh);
      }
    }
    textareaEl.setSelectionRange(offset, offset);
  }

  /** Save if changed; false when it failed (the editor stays open with the error). */
  async function save(): Promise<boolean> {
    if (!dirty || readonly || saving) return true;
    const text = draft.replace(/\r\n/g, '\n');
    let empty: boolean;
    try {
      empty = subtreedoc.planIsEmpty(ctrl.client.planSubtreeEdit(rootId, text, baseText));
    } catch (err) {
      error = (err as Error).message;
      return false;
    }
    error = null;
    if (!empty) {
      saving = true;
      const r = await ctrl.run(() => ctrl.client.editSubtree(rootId, text, baseText), ['subtree.notes_saved', 'subtree notes saved']);
      saving = false;
      if (r === null) return false; // failed (toast shown)
    }
    // Re-open on the saved state (new nodes now have ids), keeping the cursor
    const pos = textareaEl?.selectionStart ?? 0;
    baseText = subtreedoc.render(ctrl, rootId);
    draft = baseText;
    await tick();
    textareaEl?.setSelectionRange(pos, pos);
    return true;
  }

  function cancel() {
    if (dirty && !confirm('Discard your changes?')) return;
    editing = false;
    error = null;
  }

  async function done() {
    if (await save()) editing = false;
  }

  async function leave(fn: () => void) {
    if (dirty) {
      if (!confirm('Save your changes first?')) return;
      if (!(await save())) return;
    }
    fn();
  }

  function handleTextareaKeydown(e: KeyboardEvent) {
    if (readonly) return;
    if (e.key === 'Tab' && !e.ctrlKey && !e.metaKey && !e.altKey) {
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
    if (!editing) return;
    if ((e.ctrlKey || e.metaKey) && !e.altKey && e.key.toLowerCase() === 's') {
      e.preventDefault();
      void save();
    } else if (e.key === 'Escape') {
      e.preventDefault();
      cancel();
    }
  }

  function handleBeforeUnload(e: BeforeUnloadEvent) {
    if (dirty) e.preventDefault();
  }

  /** Wiki links in rendered notes open that node's page. */
  function handleSummaryClick(e: MouseEvent) {
    const t = e.target as HTMLElement | null;
    // #heading links (a table of contents in the notes): that node's heading
    const jump = t?.closest('[data-md-jump]') as HTMLElement | null;
    if (jump?.dataset.mdJump) {
      e.preventDefault();
      const sec = jump.closest('[data-subtree-section]') ?? document;
      sec.querySelector(`[data-md-heading="${CSS.escape(jump.dataset.mdJump)}"]`)?.scrollIntoView({ behavior: 'smooth', block: 'start' });
      return;
    }
    const wiki = t?.closest('[data-wiki-node]') as HTMLElement | null;
    if (wiki?.dataset.wikiNode && plain(e)) {
      onOpenNode(Number(wiki.dataset.wikiNode));
      return;
    }
    const missingFile = missingFileLinkMessage(t);
    if (missingFile) ctrl.showToast('link.file_missing', missingFile, true);
  }

  onMount(() => {
    document.addEventListener('keydown', handleKeydown);
    window.addEventListener('beforeunload', handleBeforeUnload);
  });
  onDestroy(() => {
    document.removeEventListener('keydown', handleKeydown);
    window.removeEventListener('beforeunload', handleBeforeUnload);
  });
</script>

<div class="flex flex-col gap-2 {editing ? 'h-[calc(100dvh-7rem)]' : ''}" data-subtree-notes>
  <div class="flex items-center gap-1 min-w-0 flex-wrap">
    <a
      href="node/{rootId}"
      class="btn btn-sm btn-ghost btn-square shrink-0"
      onclick={(e) => { if (plain(e)) void leave(() => onOpenNode(rootId)); }}
      title="Back to this node's page"
      aria-label="Back to node"
    ><Icons name="back" /></a>
    <div class="flex-1 min-w-0 flex items-center gap-1.5">
      {#if dirty}<span class="w-2 h-2 rounded-full bg-warning shrink-0" title="Unsaved changes" data-subtree-dirty></span>{/if}
      <h2 class="font-bold truncate" title={path} data-subtree-path>{path}</h2>
      {#if readonly}<span class="badge badge-ghost badge-xs shrink-0">read-only</span>{/if}
    </div>
    <span class="text-xs opacity-60 shrink-0" data-subtree-count>{sections.length} nodes · {withNotes} with notes</span>
    <a
      href="home?reveal={rootId}"
      class="btn btn-sm btn-ghost btn-square shrink-0"
      onclick={(e) => { if (plain(e)) void leave(() => onRevealInTree(rootId)); }}
      title="Show this node in the tree"
      aria-label="Show in tree"
    ><Icons name="tree" /></a>
    {#if editing}
      <button
        type="button"
        class="btn btn-sm btn-ghost btn-square shrink-0"
        onclick={cancel}
        title="Cancel editing (Esc)"
        aria-label="Cancel"
        data-subtree-cancel
      ><Icons name="x_mark" /></button>
      <button
        type="button"
        class="btn btn-sm btn-square shrink-0 {dirty ? 'btn-primary' : 'btn-ghost'}"
        onclick={() => void save()}
        disabled={saving || readonly || !dirty}
        title="Save (Ctrl+S)"
        aria-label="Save"
        data-subtree-save
      ><Icons name="check" /></button>
      <button
        type="button"
        class="btn btn-sm shrink-0"
        onclick={() => void done()}
        disabled={saving}
        title="Save and go back to the summary"
        data-subtree-done
      >Done</button>
    {:else}
      <label class="label cursor-pointer gap-1 text-xs shrink-0">
        <input type="checkbox" class="checkbox checkbox-xs" bind:checked={notesOnly} data-subtree-notes-only />
        with notes only
      </label>
      <button
        type="button"
        class="btn btn-sm shrink-0"
        onclick={() => void startEdit()}
        disabled={!live || readonly}
        title="Edit all names and notes as one document"
        data-subtree-edit
      ><Icons name="pencil" /> Edit all</button>
    {/if}
  </div>

  {#if !live}
    <p class="opacity-70">This node is no longer in the tree. <button type="button" class="link" onclick={onHome}>Back to the tree</button></p>
  {:else if editing}
    {#if error}
      <div class="alert alert-error py-2 text-sm" role="alert" data-subtree-error>{error}</div>
    {/if}
    <div class="flex-1 min-h-[50vh] flex flex-col min-w-0">
      {#if !readonly}
        <MarkdownToolbar
          textarea={textareaEl}
          value={draft}
          onChange={(next) => { draft = next; }}
          class="border border-b-0 border-neutral-800 rounded-t shrink-0"
        />
      {/if}
      <textarea
        bind:this={textareaEl}
        bind:value={draft}
        onkeydown={handleTextareaKeydown}
        readonly={readonly}
        class="flex-1 min-h-0 w-full resize-none bg-black p-3 font-mono text-sm leading-relaxed outline-none border border-neutral-800 {!readonly ? 'rounded-b rounded-t-none' : 'rounded'}"
        aria-label="subtree notes editor"
        spellcheck="true"
        data-subtree-editor
      ></textarea>
    </div>
  {:else}
    <!-- svelte-ignore a11y_click_events_have_key_events, a11y_no_static_element_interactions -->
    <div class="flex flex-col" onclick={handleSummaryClick} data-subtree-summary>
      {#each shown as s (s.id)}
        <section
          class="py-1.5 border-b border-neutral-900"
          style="padding-left: {s.depth * 1.25}rem"
          data-subtree-section={s.id}
        >
          <div class="flex items-center gap-1 min-w-0">
            <a
              href="node/{s.id}"
              class="link link-hover font-semibold {s.depth === 0 ? 'text-lg' : ''} min-w-0 break-words"
              onclick={(e) => { if (plain(e)) onOpenNode(s.id!); }}
            >{s.name}</a>
            {#if !readonly}
              <button
                type="button"
                class="btn btn-xs btn-ghost btn-square opacity-50 hover:opacity-100 shrink-0"
                onclick={() => void startEdit(s.id)}
                title="Edit all, starting here"
                aria-label="Edit from {s.name}"
              ><Icons name="pencil" /></button>
            {/if}
          </div>
          {#if s.notes.trim()}
            <div class="tn-md text-sm mt-1">{@html renderMarkdown(s.notes, ctrl.index, s.id!)}</div>
          {/if}
        </section>
      {/each}
    </div>
  {/if}
</div>
