import { mount } from 'svelte';
import App from './App.svelte';
import { registerServiceWorker } from './lib/pwa';

const target = document.getElementById('tn-app');
if (target) {
  const rootPrefix = target.dataset.rootPrefix || '';
  const mode = (target.dataset.mode === 'single' ? 'single' : 'multi') as 'single' | 'multi';
  void registerServiceWorker(rootPrefix);
  mount(App, {
    target,
    props: { rootPrefix, mode },
  });
}
