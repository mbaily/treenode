<script lang="ts">
  import type { DbController } from '../lib/controller.svelte';
  import { DEFAULT_SETTINGS, getSettings, setSetting, type UserSettings } from '../lib/settings';

  interface Props {
    ctrl: DbController;
    onHome: () => void;
  }

  let { ctrl, onHome }: Props = $props();

  let settings = $state<UserSettings>(getSettings());

  function setWrap(on: boolean) {
    settings = setSetting('wrapByDefault', on);
    ctrl.wrap = on; // apply now
    ctrl.showToast('settings.wrap', on ? 'word wrap is on by default' : 'word wrap is off by default');
  }

  function setDragDrop(on: boolean) {
    settings = setSetting('treeDragDrop', on);
    ctrl.dragDrop = on; // apply now
    ctrl.showToast('settings.drag_drop', on ? 'tree drag and drop is on' : 'tree drag and drop is off');
  }
</script>

<div class="flex flex-col gap-6 max-w-4xl" data-settings>
  <div class="flex items-center justify-between gap-2">
    <h2 class="text-xl font-bold">Settings</h2>
    <button type="button" class="btn btn-sm btn-ghost" onclick={onHome}>← Tree</button>
  </div>

  <section class="border border-neutral-800 rounded p-4 bg-neutral-950 flex flex-col gap-3">
    <h3 class="font-bold">Tree</h3>
    <label class="flex items-start gap-3 cursor-pointer">
      <input
        type="checkbox"
        class="toggle toggle-sm toggle-primary mt-0.5"
        checked={settings.wrapByDefault}
        aria-label="Word wrap on by default"
        data-setting-wrap
        onchange={(e) => setWrap(e.currentTarget.checked)}
      />
      <span class="flex flex-col">
        <span>Word wrap on by default</span>
        <span class="text-xs opacity-60">
          Long node names wrap onto more lines instead of being cut off. The tree's wrap button still
          switches it for the current view. Default: {DEFAULT_SETTINGS.wrapByDefault ? 'on' : 'off'}.
        </span>
      </span>
    </label>
    <label class="flex items-start gap-3 cursor-pointer">
      <input
        type="checkbox"
        class="toggle toggle-sm toggle-primary mt-0.5"
        checked={settings.treeDragDrop}
        aria-label="Drag and drop in tree"
        data-setting-drag-drop
        onchange={(e) => setDragDrop(e.currentTarget.checked)}
      />
      <span class="flex flex-col">
        <span>Drag and drop rows</span>
        <span class="text-xs opacity-60">
          Drag rows in the main tree to move or reorder them. Turn off to highlight and copy text directly
          from tree rows. Default: {DEFAULT_SETTINGS.treeDragDrop ? 'on' : 'off'}.
        </span>
      </span>
    </label>
  </section>

  <p class="text-xs opacity-60">Settings are saved in this browser and apply to all databases.</p>
</div>
