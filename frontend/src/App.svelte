<script lang="ts">
  import { onDestroy, onMount } from 'svelte';
  import DbShell from './components/DbShell.svelte';
  import MountsPage from './components/MountsPage.svelte';
  import { applyPwaUpdate, dismissPwaUpdate, onPwaUpdate } from './lib/pwa';

  interface Props {
    rootPrefix: string; // e.g. "" or "/treenode_web"
    mode: 'single' | 'multi';
    initialTitle?: string;
    initialReadonly?: boolean;
    missing?: string | null;
    missingError?: string | null;
    version?: string;
  }

  let {
    rootPrefix,
    mode,
    initialTitle = 'treenode',
    initialReadonly = false,
    missing = null,
    missingError = null,
    version = '',
  }: Props = $props();

  type RouteTarget =
    | { kind: 'mounts' }
    | { kind: 'db'; dbKind: 'server' | 'local'; dbBase: string; dbKey: string; title: string };

  function cleanRoot(): string {
    return rootPrefix.replace(/\/+$/, '');
  }

  function resolveRoute(isInitial = false): RouteTarget {
    if (mode === 'single') {
      return {
        kind: 'db',
        dbKind: 'server',
        dbBase: cleanRoot(),
        dbKey: 'single',
        title: initialTitle,
      };
    }
    const root = cleanRoot();
    let rel = window.location.pathname;
    if (root && rel.startsWith(root)) {
      rel = rel.slice(root.length);
    }
    rel = rel.replace(/^\/+/, '');
    if (!rel) return { kind: 'mounts' };
    const [seg, ...rest] = rel.split('/');
    if (!seg) return { kind: 'mounts' };
    if (seg === 'local') {
      const localId = rest[0];
      if (!localId) return { kind: 'mounts' };
      return {
        kind: 'db',
        dbKind: 'local',
        dbBase: `${root}/local/${localId}`,
        dbKey: `local:${localId}`,
        title: localId,
      };
    }
    if (missingMount) return { kind: 'mounts' };
    const useInitialTitle = isInitial && initialTitle && initialTitle !== 'treenode';
    return {
      kind: 'db',
      dbKind: 'server',
      dbBase: `${root}/${seg}`,
      dbKey: `mount:${seg}`,
      title: useInitialTitle ? initialTitle : seg,
    };
  }

  // The server's "nothing mounted at this URL" applies only to the URL the
  // page was loaded at; any later navigation must route normally.
  // svelte-ignore state_referenced_locally
  let missingMount = $state<string | null>(missing);
  // svelte-ignore state_referenced_locally
  let missingMountError = $state<string | null>(missingError);

  let route = $state<RouteTarget>(resolveRoute(true));
  let pwaUpdateAvailable = $state(false);
  let unsubPwaUpdate: (() => void) | null = null;

  $effect(() => {
    const baseEl = document.querySelector('base');
    if (!baseEl) return;
    const href = route.kind === 'mounts' ? `${cleanRoot()}/` : `${route.dbBase.replace(/\/+$/, '')}/`;
    if (baseEl.getAttribute('href') !== href) {
      baseEl.setAttribute('href', href);
    }
  });

  function clearMissing() {
    missingMount = null;
    missingMountError = null;
  }

  function onPopState() {
    clearMissing();
    route = resolveRoute();
  }

  function navigateTo(url: string) {
    window.history.pushState(null, '', url);
    clearMissing();
    route = resolveRoute();
  }

  function goMounts() {
    if (mode === 'single') {
      window.location.href = `${cleanRoot()}/`;
      return;
    }
    navigateTo(`${cleanRoot()}/`);
  }

  onMount(() => {
    window.addEventListener('popstate', onPopState);
    unsubPwaUpdate = onPwaUpdate((avail) => {
      pwaUpdateAvailable = avail;
    });
  });

  onDestroy(() => {
    window.removeEventListener('popstate', onPopState);
    unsubPwaUpdate?.();
  });
</script>

{#if pwaUpdateAvailable}
  <div
    class="fixed bottom-3 right-3 z-50 flex items-center gap-2 bg-neutral-950 border border-primary/60 rounded-box shadow-2xl px-3 py-2 text-xs"
    role="status"
    data-pwa-update-banner
  >
    <span>New version available</span>
    <button
      type="button"
      class="btn btn-xs btn-primary"
      onclick={() => applyPwaUpdate()}
    >Reload</button>
    <button
      type="button"
      class="btn btn-xs btn-ghost btn-square"
      onclick={() => dismissPwaUpdate()}
      title="Dismiss"
      aria-label="Dismiss update notification"
    >✕</button>
  </div>
{/if}

{#if route.kind === 'mounts'}
  <MountsPage
    {rootPrefix}
    {version}
    missing={missingMount}
    missingError={missingMountError}
    onOpenDb={(url) => navigateTo(url)}
  />
{:else}
  {#key route.dbKey}
    <DbShell
      {rootPrefix}
      {version}
      dbBase={route.dbBase}
      dbKey={route.dbKey}
      kind={route.dbKind}
      initialTitle={route.title}
      {initialReadonly}
      onGoMounts={goMounts}
    />
  {/key}
{/if}
