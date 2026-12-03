<script lang="ts">
  import { onDestroy } from 'svelte';
  import type { DbController } from '../lib/controller.svelte';
  import { expandDateTemplates, QUERY_HELP_LINES, QueryError, runQuery } from '../lib/domain/query';
  import {
    DEFAULT_MAX_WORDS,
    evaluateVoiceReadout,
    findVoiceReadout,
    listVoiceReadouts,
    type VoiceReadoutResult,
  } from '../lib/domain/voice';
  import { speakReadout, speechSupported, stopSpeaking } from '../lib/speech';
  import type { VoiceReadoutRow } from '../lib/types';
  import Icons from './Icons.svelte';
  import QueryInput from './QueryInput.svelte';

  interface Props {
    ctrl: DbController;
    dbBase: string;
    isLocal: boolean;
    playName?: string | null;
    onHome: () => void;
    onOpenNode: (id: number) => void;
    onOpenVoice: (name?: string | null) => void;
  }

  let { ctrl, dbBase, isLocal, playName = null, onHome, onOpenNode, onOpenVoice }: Props = $props();

  let newName = $state('');
  let newQuery = $state('');
  let newMaxWords = $state(String(DEFAULT_MAX_WORDS));
  let newSkipTags = $state(false);

  let speakingId = $state<number | null>(null);
  let activeItemIdx = $state<number>(-1);
  let autoplayBlocked = $state(false);
  let speechError = $state<string | null>(null);
  let autoStartedFor = $state<string | null>(null);

  const canSpeak = speechSupported();
  const cleanBase = $derived(dbBase.replace(/\/+$/, ''));

  let readouts = $derived(listVoiceReadouts(ctrl.tables));

  function evaluateSafe(v: VoiceReadoutRow): { res: VoiceReadoutResult | null; error: string | null } {
    try {
      return { res: evaluateVoiceReadout(ctrl.tables, v, { index: ctrl.index }), error: null };
    } catch (e) {
      return { res: null, error: e instanceof QueryError ? e.message : (e as Error).message };
    }
  }

  let evaluatedAll = $derived.by(() => {
    const map = new Map<number, { res: VoiceReadoutResult | null; error: string | null }>();
    for (const v of readouts) {
      map.set(v.id, evaluateSafe(v));
    }
    return map;
  });

  let directRow = $derived(playName ? findVoiceReadout(ctrl.tables, playName) : null);
  let directEval = $derived(directRow ? evaluateSafe(directRow) : null);

  let draftPreview = $derived.by(() => {
    const q = newQuery.trim();
    if (!q) return null;
    const clean = q.startsWith('?') ? q.slice(1).trim() : q;
    if (!clean) return null;
    try {
      const expanded = expandDateTemplates(clean);
      const ids = runQuery(ctrl.tables, clean, { index: ctrl.index });
      return { expanded, count: ids.length, error: null as string | null };
    } catch (e) {
      return { expanded: '', count: 0, error: (e as Error).message };
    }
  });

  function pageUrlFor(name: string): string {
    const origin = typeof window !== 'undefined' ? window.location.origin : '';
    return `${origin}${cleanBase}/voice/${encodeURIComponent(name)}`;
  }

  function apiUrlFor(name: string): string {
    const origin = typeof window !== 'undefined' ? window.location.origin : '';
    return `${origin}${cleanBase}/api/voice/${encodeURIComponent(name)}`;
  }

  function startSpeaking(row: VoiceReadoutRow, autoStart = false) {
    if (!canSpeak) {
      if (!autoStart) {
        ctrl.showToast('voice.speech_unsupported', 'speech synthesis is not supported in this browser', true);
      }
      return;
    }
    const ev = evaluateSafe(row);
    if (ev.error || !ev.res) {
      speechError = ev.error ?? 'Could not evaluate filter';
      if (!autoStart) ctrl.showToast('query.error', speechError, true);
      return;
    }
    speechError = null;
    autoplayBlocked = false;
    speakingId = row.id;
    activeItemIdx = -1;
    const snippets = ev.res.items.map((it) => it.spoken);
    speakReadout(
      snippets,
      ev.res.text,
      {
        onStart: () => {
          speakingId = row.id;
          autoplayBlocked = false;
        },
        onItem: (idx) => {
          activeItemIdx = idx;
        },
        onEnd: () => {
          speakingId = null;
          activeItemIdx = -1;
        },
        onBlocked: () => {
          speakingId = null;
          activeItemIdx = -1;
          autoplayBlocked = true;
        },
        onError: (reason) => {
          speakingId = null;
          activeItemIdx = -1;
          speechError = `Speech error: ${reason}`;
        },
      },
      { autoStart },
    );
  }

  function stopNow() {
    stopSpeaking();
    speakingId = null;
    activeItemIdx = -1;
    autoplayBlocked = false;
  }

  // In direct-player mode (/voice/<name>), automatically attempt speech once loaded.
  $effect(() => {
    if (!playName) {
      autoStartedFor = null;
      return;
    }
    if (!directRow || !canSpeak) return;
    const key = `${directRow.id}:${playName}`;
    if (autoStartedFor === key) return;
    autoStartedFor = key;
    startSpeaking(directRow, true);
  });

  onDestroy(() => {
    stopSpeaking();
  });

  function parseMaxWordsInput(raw: string): number {
    const trimmed = raw.trim();
    if (!trimmed) return DEFAULT_MAX_WORDS;
    if (!/^\d+$/.test(trimmed)) {
      throw new Error('Max words must be a non-negative integer (0 = all words)');
    }
    return Number(trimmed);
  }

  async function addReadout(e: SubmitEvent) {
    e.preventDefault();
    let mw: number;
    try {
      mw = parseMaxWordsInput(newMaxWords);
    } catch (err) {
      ctrl.showToast('op.failed', (err as Error).message, true);
      return;
    }
    const name = newName.trim();
    const query = newQuery.trim();
    const res = await ctrl.run(
      () => ctrl.client.saveVoiceReadout(name, query, mw, newSkipTags),
      ['voice.saved', `saved voice readout '${name}'`],
    );
    if (res) {
      newName = '';
      newQuery = '';
      newMaxWords = String(DEFAULT_MAX_WORDS);
      newSkipTags = false;
    }
  }

  async function updateReadout(vid: number, e: SubmitEvent) {
    e.preventDefault();
    const fd = new FormData(e.currentTarget as HTMLFormElement);
    const name = String(fd.get('name') ?? '').trim();
    const query = String(fd.get('query') ?? '').trim();
    const skipTags = fd.get('skip_tags') === 'on';
    let mw: number;
    try {
      mw = parseMaxWordsInput(String(fd.get('max_words') ?? ''));
    } catch (err) {
      ctrl.showToast('op.failed', (err as Error).message, true);
      return;
    }
    await ctrl.run(
      () => ctrl.client.updateVoiceReadout(vid, name, query, mw, skipTags),
      ['voice.updated', `updated voice readout '${name}'`],
    );
  }

  async function shiftReadout(vid: number, delta: number) {
    const moved = await ctrl.run(() => ctrl.client.shiftVoiceReadout(vid, delta), '');
    ctrl.showToast('voice.shifted', moved ? `moved voice readout ${delta < 0 ? 'up' : 'down'}` : "can't move further");
  }

  async function deleteReadout(vid: number) {
    if (speakingId === vid) stopNow();
    await ctrl.run(() => ctrl.client.deleteVoiceReadout(vid), ['voice.deleted', 'voice readout deleted']);
  }

  async function copyText(text: string, label: string) {
    try {
      await navigator.clipboard.writeText(text);
      ctrl.showToast('clipboard.copied', `Copied ${label}`);
    } catch {
      ctrl.showToast('clipboard.failed', 'Could not copy to clipboard', true);
    }
  }

  function wordLimitLabel(n: number): string {
    if (n <= 0) return 'all words';
    return n === 1 ? 'first 1 word' : `first ${n} words`;
  }
</script>

{#if playName !== null}
  <!-- Direct named voice readout player (/voice/<name>) -->
  <div class="flex flex-col gap-5 max-w-3xl" data-voice-player>
    <div class="flex flex-wrap items-center justify-between gap-2">
      <div class="flex items-center gap-2">
        <Icons name="voice" />
        <h2 class="text-xl font-bold">{directRow ? directRow.name : playName}</h2>
        {#if directRow && !ctrl.readonly}
          <button
            type="button"
            class="btn btn-xs btn-ghost btn-square {directRow.pinned ? 'text-warning' : 'opacity-50'}"
            onclick={() => {
              const r = directRow!;
              void ctrl.run(
                () => ctrl.client.setVoiceReadoutPinned(r.id, !r.pinned),
                ['voice.pinned', r.pinned ? `unpinned '${r.name}'` : `pinned '${r.name}'`],
              );
            }}
            title={directRow.pinned ? 'Unpin (remove chip above the tree)' : 'Favourite (show as a quick-speak chip above the tree)'}
            aria-label={directRow.pinned ? `Unpin ${directRow.name}` : `Pin ${directRow.name}`}
            aria-pressed={directRow.pinned ? 'true' : 'false'}
            data-voice-pin={directRow.id}
          ><Icons name="star" /></button>
        {/if}
      </div>
      <div class="flex items-center gap-1">
        <button type="button" class="btn btn-sm btn-ghost" onclick={() => onOpenVoice(null)}>All voice readouts</button>
        <button type="button" class="btn btn-sm btn-ghost" onclick={onHome}>← Tree</button>
      </div>
    </div>

    {#if !directRow}
      <div class="border border-neutral-800 rounded p-4 bg-neutral-950 flex flex-col gap-3">
        <p class="text-error text-sm">Voice readout <code class="font-mono">{playName}</code> was not found.</p>
        <div>
          <button type="button" class="btn btn-sm btn-primary" onclick={() => onOpenVoice(null)}>Configure voice readouts</button>
        </div>
      </div>
    {:else if directEval?.error}
      <div class="border border-error/50 rounded p-4 bg-neutral-950 text-error text-sm">
        Filter error: {directEval.error}
      </div>
    {:else if directEval?.res}
      {@const res = directEval.res}
      {@const isPlaying = speakingId === directRow.id}
      <div class="border border-neutral-800 rounded p-4 bg-neutral-950 flex flex-col gap-3">
        {#if !canSpeak}
          <div class="text-warning text-sm">Speech synthesis is not supported in this browser.</div>
        {:else if isPlaying}
          <button
            type="button"
            class="btn btn-lg btn-error w-full"
            onclick={stopNow}
            data-voice-stop
          >
            Stop speaking
            {#if res.items.length > 0 && activeItemIdx >= 0}
              ({activeItemIdx + 1} / {res.items.length})
            {/if}
          </button>
        {:else}
          <button
            type="button"
            class="btn btn-lg btn-primary w-full"
            onclick={() => startSpeaking(directRow, false)}
            data-voice-speak
          >
            {autoplayBlocked ? 'Tap to Speak' : 'Say now'}
          </button>
          {#if autoplayBlocked}
            <p class="text-xs opacity-70 text-center">
              Browser blocked automatic speech on page load — tap above to speak, or use the iOS Shortcuts URL below for hands-free speech.
            </p>
          {/if}
        {/if}

        {#if speechError}
          <p class="text-xs text-error">{speechError}</p>
        {/if}

        <div class="flex flex-wrap items-center gap-2 text-xs opacity-70">
          <span class="badge badge-sm badge-ghost">{res.items.length} item(s)</span>
          <span class="badge badge-sm badge-ghost">{wordLimitLabel(res.maxWords)}</span>
          {#if res.skipTags}
            <span class="badge badge-sm badge-ghost">skip #tags</span>
          {/if}
          <code class="font-mono bg-black px-1.5 py-0.5 rounded">{res.expandedQuery}</code>
        </div>
      </div>

      <div class="flex flex-col gap-1.5" data-voice-items>
        {#each res.items as item, idx (item.id)}
          <div
            class="border rounded px-3 py-2 flex items-baseline justify-between gap-2 text-sm {isPlaying && activeItemIdx === idx ? 'border-primary bg-primary/10' : 'border-neutral-800 bg-neutral-950'}"
          >
            <div class="flex flex-col gap-0.5 min-w-0">
              <span class="font-semibold">{item.spoken}</span>
              {#if item.spoken !== item.name}
                <span class="text-xs opacity-50 truncate">{item.name}</span>
              {/if}
            </div>
            <a
              href="node/{item.id}"
              class="btn btn-xs btn-ghost shrink-0"
              onclick={(e) => {
                e.preventDefault();
                stopNow();
                onOpenNode(item.id);
              }}
            >Open</a>
          </div>
        {:else}
          <p class="opacity-60 text-sm">{res.text}</p>
        {/each}
      </div>

      <details class="text-xs border border-neutral-800 rounded p-3 bg-neutral-950">
        <summary class="cursor-pointer opacity-75 hover:opacity-100 select-none">Spoken text &amp; iOS shortcut URLs</summary>
        <div class="mt-2 flex flex-col gap-2">
          <div>
            <div class="opacity-60 mb-0.5">Spoken text:</div>
            <p class="p-2 rounded bg-black border border-neutral-800 whitespace-pre-wrap">{res.text}</p>
          </div>
          <div>
            <div class="opacity-60 mb-0.5">Home Screen / Browser URL:</div>
            <div class="flex items-center gap-1">
              <code class="font-mono bg-black px-2 py-1 rounded border border-neutral-800 flex-1 truncate">{pageUrlFor(directRow.name)}</code>
              <button type="button" class="btn btn-xs btn-ghost" onclick={() => copyText(pageUrlFor(directRow.name), 'page URL')}>Copy</button>
            </div>
          </div>
          {#if !isLocal}
            <div>
              <div class="opacity-60 mb-0.5">iOS Shortcuts URL (Get Contents of URL → Speak Text):</div>
              <div class="flex items-center gap-1">
                <code class="font-mono bg-black px-2 py-1 rounded border border-neutral-800 flex-1 truncate">{apiUrlFor(directRow.name)}</code>
                <button type="button" class="btn btn-xs btn-ghost" onclick={() => copyText(apiUrlFor(directRow.name), 'iOS Shortcuts URL')}>Copy</button>
              </div>
              <p class="opacity-50 mt-1">Returns plain text by default (add <code>?format=json</code> for JSON, or <code>?tz=Australia/Sydney</code> if server timezone differs).</p>
            </div>
          {/if}
        </div>
      </details>
    {/if}
  </div>
{:else}
  <!-- Voice Readouts configuration & quick-speak page (/voice) -->
  <div class="flex flex-col gap-6 max-w-4xl" data-voice-config>
    <div class="flex flex-wrap items-center justify-between gap-2">
      <div class="flex items-center gap-2">
        <Icons name="voice" />
        <h2 class="text-xl font-bold">Voice Readouts</h2>
      </div>
      <button type="button" class="btn btn-sm btn-ghost" onclick={onHome}>← Tree</button>
    </div>

    {#if !canSpeak}
      <div class="border border-warning/40 rounded p-3 text-xs text-warning bg-neutral-950">
        Speech synthesis is not available in this browser. You can still configure readouts here and use the iOS Shortcuts endpoint.
      </div>
    {/if}

    <ul class="flex flex-col gap-2.5" data-voice-list>
      {#each readouts as v (v.id)}
        {@const ev = evaluatedAll.get(v.id)}
        {@const isPlaying = speakingId === v.id}
        <li class="border border-neutral-800 rounded p-3 flex flex-col gap-2 text-sm bg-neutral-950" data-voice-row={v.name}>
          <div class="flex flex-wrap items-center gap-2">
            <a
              class="link font-semibold"
              href="voice/{encodeURIComponent(v.name)}"
              onclick={(e) => {
                if (e.button !== 0 || e.metaKey || e.ctrlKey || e.shiftKey || e.altKey) return;
                e.preventDefault();
                onOpenVoice(v.name);
              }}
            >{v.name}</a>
            <span class="badge badge-xs badge-ghost">{wordLimitLabel(v.max_words)}</span>
            {#if v.skip_tags}
              <span class="badge badge-xs badge-ghost">skip #tags</span>
            {/if}
            {#if ev?.error}
              <span class="badge badge-xs badge-error" title={ev.error}>filter error</span>
            {:else if ev?.res}
              <span class="badge badge-xs badge-ghost opacity-70">{ev.res.items.length} item(s)</span>
            {/if}
            <code class="text-xs opacity-70 bg-black px-1.5 py-0.5 rounded whitespace-pre-wrap">{v.query}</code>
            <div class="flex items-center gap-1 ml-auto">
              {#if isPlaying}
                <button
                  type="button"
                  class="btn btn-xs btn-error"
                  onclick={stopNow}
                  data-voice-stop
                >Stop</button>
              {:else}
                <button
                  type="button"
                  class="btn btn-xs btn-primary"
                  onclick={() => startSpeaking(v, false)}
                  disabled={!canSpeak || Boolean(ev?.error)}
                  title="Read matching items aloud now"
                  data-voice-say
                >Say now</button>
              {/if}
              <a
                href="voice/{encodeURIComponent(v.name)}"
                class="btn btn-xs btn-ghost"
                title="Open direct readout page (for Home Screen bookmark)"
                onclick={(e) => {
                  if (e.button !== 0 || e.metaKey || e.ctrlKey || e.shiftKey || e.altKey) return;
                  e.preventDefault();
                  onOpenVoice(v.name);
                }}
              >Open</a>
              {#if !ctrl.readonly}
                <button
                  type="button"
                  class="btn btn-xs btn-ghost btn-square {v.pinned ? 'text-warning' : 'opacity-50'}"
                  onclick={() =>
                    void ctrl.run(
                      () => ctrl.client.setVoiceReadoutPinned(v.id, !v.pinned),
                      ['voice.pinned', v.pinned ? `unpinned '${v.name}'` : `pinned '${v.name}'`],
                    )}
                  title={v.pinned ? 'Unpin (remove chip above the tree)' : 'Favourite (show as a quick-speak chip above the tree on all devices)'}
                  aria-label={v.pinned ? `Unpin ${v.name}` : `Pin ${v.name}`}
                  aria-pressed={v.pinned ? 'true' : 'false'}
                  data-voice-pin={v.id}
                ><Icons name="star" /></button>
                <button
                  type="button"
                  class="btn btn-xs btn-ghost btn-square"
                  onclick={() => shiftReadout(v.id, -1)}
                  title="Move up"
                  aria-label="Move voice readout up"
                >↑</button>
                <button
                  type="button"
                  class="btn btn-xs btn-ghost btn-square"
                  onclick={() => shiftReadout(v.id, 1)}
                  title="Move down"
                  aria-label="Move voice readout down"
                >↓</button>
                <button
                  type="button"
                  class="btn btn-xs btn-ghost text-error"
                  onclick={() => deleteReadout(v.id)}
                >Delete</button>
              {/if}
            </div>
          </div>

          <div class="flex flex-wrap gap-x-4 gap-y-1 text-xs">
            <details class="flex-1 min-w-[14rem]">
              <summary class="cursor-pointer opacity-60 hover:opacity-100 select-none">Preview &amp; iOS Shortcut URLs</summary>
              <div class="mt-2 flex flex-col gap-2">
                {#if ev?.error}
                  <p class="text-error">{ev.error}</p>
                {:else if ev?.res}
                  {#if ev.res.expandedQuery !== v.query}
                    <div>
                      <span class="opacity-60">Expanded query today: </span>
                      <code class="font-mono bg-black px-1.5 py-0.5 rounded">{ev.res.expandedQuery}</code>
                    </div>
                  {/if}
                  <div>
                    <span class="opacity-60">Spoken text: </span>
                    <span class="italic">{ev.res.text}</span>
                  </div>
                {/if}
                <div class="flex items-center gap-1">
                  <span class="opacity-60 shrink-0">Page URL:</span>
                  <code class="font-mono bg-black px-1.5 py-0.5 rounded flex-1 truncate">{pageUrlFor(v.name)}</code>
                  <button type="button" class="btn btn-xs btn-ghost" onclick={() => copyText(pageUrlFor(v.name), 'page URL')}>Copy</button>
                </div>
                {#if !isLocal}
                  <div class="flex items-center gap-1">
                    <span class="opacity-60 shrink-0">iOS Shortcuts URL:</span>
                    <code class="font-mono bg-black px-1.5 py-0.5 rounded flex-1 truncate">{apiUrlFor(v.name)}</code>
                    <button type="button" class="btn btn-xs btn-ghost" onclick={() => copyText(apiUrlFor(v.name), 'iOS Shortcuts URL')}>Copy</button>
                  </div>
                {/if}
              </div>
            </details>

            {#if !ctrl.readonly}
              <details class="w-full">
                <summary class="cursor-pointer opacity-60 hover:opacity-100 select-none">Edit</summary>
                <form class="flex flex-col sm:flex-row gap-1.5 items-stretch sm:items-start mt-1.5" onsubmit={(e) => updateReadout(v.id, e)}>
                  <input
                    name="name"
                    value={v.name}
                    required
                    class="input input-xs input-bordered bg-black sm:w-36"
                    placeholder="Name"
                    aria-label="Voice readout name"
                  />
                  <input
                    name="max_words"
                    type="number"
                    min="0"
                    step="1"
                    value={String(v.max_words)}
                    required
                    class="input input-xs input-bordered bg-black sm:w-24"
                    title="First N words per item (0 = all words)"
                    aria-label="Max words"
                  />
                  <label class="flex items-center gap-1.5 text-xs cursor-pointer self-center whitespace-nowrap">
                    <input
                      name="skip_tags"
                      type="checkbox"
                      class="checkbox checkbox-xs"
                      checked={Boolean(v.skip_tags)}
                    />
                    <span>Skip #tags</span>
                  </label>
                  <QueryInput
                    {ctrl}
                    multiline
                    rows={2}
                    name="query"
                    value={v.query}
                    required
                    placeholder={'Filter query, e.g. children:"Daily/{{YYYY-MM-DD}}"'}
                    ariaLabel="Voice readout query"
                    className="textarea textarea-xs textarea-bordered bg-black font-mono"
                    wrapperClass="flex-1 min-w-[12rem]"
                  />
                  <button class="btn btn-xs">Save</button>
                </form>
              </details>
            {/if}
          </div>
        </li>
      {:else}
        <li class="opacity-50 text-sm">No voice readouts configured yet. Add one below (or use <code>:voice</code> in the TUI).</li>
      {/each}
    </ul>

    {#if !ctrl.readonly}
      <section class="border border-neutral-800 rounded p-4 bg-neutral-950 flex flex-col gap-3">
        <h3 class="font-bold text-sm">Add voice readout</h3>
        <form class="flex flex-col gap-2" onsubmit={addReadout} data-voice-add-form>
          <div class="flex flex-col sm:flex-row gap-2">
            <input
              bind:value={newName}
              required
              class="input input-sm input-bordered bg-black sm:w-48"
              placeholder="Name (e.g. Morning)"
              aria-label="New voice readout name"
            />
            <label class="flex items-center gap-1.5 text-xs">
              <span class="opacity-70 whitespace-nowrap">First words:</span>
              <input
                bind:value={newMaxWords}
                type="number"
                min="0"
                step="1"
                required
                class="input input-sm input-bordered bg-black w-20"
                title="Number of words to read from each matching item (0 = all words)"
                aria-label="Max words per item"
              />
              <span class="opacity-50">(0 = all)</span>
            </label>
            <label class="flex items-center gap-1.5 text-xs cursor-pointer">
              <input
                type="checkbox"
                class="checkbox checkbox-xs"
                bind:checked={newSkipTags}
              />
              <span>Skip #tags</span>
              <span class="opacity-50">(otherwise #tags are spoken cleaned)</span>
            </label>
          </div>
          <div class="flex flex-col sm:flex-row gap-2 items-stretch sm:items-start">
            <QueryInput
              {ctrl}
              multiline
              rows={2}
              bind:value={newQuery}
              required
              placeholder={'Filter query, e.g. children:"Daily/{{YYYY-MM-DD}}" or parent:("{{YYYY-MM-DD}}")'}
              ariaLabel="New voice readout query"
              className="textarea textarea-sm textarea-bordered bg-black font-mono"
              wrapperClass="flex-1 min-w-[14rem]"
            />
            <button class="btn btn-sm btn-primary">Save readout</button>
          </div>
          {#if draftPreview}
            <div class="text-xs">
              {#if draftPreview.error}
                <span class="text-error">{draftPreview.error}</span>
              {:else}
                <span class="opacity-70">Matches today: <strong>{draftPreview.count}</strong></span>
                {#if draftPreview.expanded !== newQuery.trim().replace(/^\?\s*/, '')}
                  <span class="opacity-60 ml-2">Expanded: <code class="font-mono">{draftPreview.expanded}</code></span>
                {/if}
              {/if}
            </div>
          {/if}
        </form>

        <details class="text-xs opacity-80">
          <summary class="cursor-pointer opacity-70 hover:opacity-100 select-none">Filter &amp; date template syntax help</summary>
          <div class="mt-2 p-2.5 rounded border border-neutral-800 bg-black flex flex-col gap-1">
            {#each QUERY_HELP_LINES as [syntax, desc] (syntax)}
              <div class="flex flex-wrap gap-x-3 gap-y-0.5">
                <code class="font-mono text-info shrink-0">{syntax}</code>
                <span class="opacity-70">{desc}</span>
              </div>
            {/each}
          </div>
        </details>
      </section>
    {/if}
  </div>
{/if}
