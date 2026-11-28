import { mount } from 'svelte';
import App from './App.svelte';
import { enableWriteStats } from './lib/idb';
import { registerServiceWorker } from './lib/pwa';

const target = document.getElementById('tn-app');
if (target) {
  const rootPrefix = target.dataset.rootPrefix || '';
  const mode = (target.dataset.mode === 'single' ? 'single' : 'multi') as 'single' | 'multi';
  const initialTitle = target.dataset.title || 'treenode';
  const initialReadonly = target.dataset.readonly === '1';
  const missing = target.dataset.missing || null;
  const missingError = target.dataset.missingError || null;
  // Server option `treenode-web --write-stats`: count local storage writes.
  enableWriteStats(target.dataset.writeStats === '1');

  void registerServiceWorker(rootPrefix);
  target.innerHTML = '';
  mount(App, {
    target,
    props: { rootPrefix, mode, initialTitle, initialReadonly, missing, missingError },
  });
}
