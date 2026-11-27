<script lang="ts">
  import { onDestroy, onMount } from 'svelte';
  import DbShell from './components/DbShell.svelte';
  import MountsPage from './components/MountsPage.svelte';

  interface Props {
    rootPrefix: string; // e.g. "" or "/treenode_web"
    mode: 'single' | 'multi';
    initialTitle?: string;
    initialReadonly?: boolean;
    missing?: string | null;
    missingError?: string | null;
  }

  let {
    rootPrefix,
    mode,
    initialTitle = 'treenode',
    initialReadonly = false,
    missing = null,
    missingError = null,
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
    if (missing) return { kind: 'mounts' };
    const useInitialTitle = isInitial && initialTitle && initialTitle !== 'treenode';
    return {
      kind: 'db',
      dbKind: 'server',
      dbBase: `${root}/${seg}`,
      dbKey: `mount:${seg}`,
      title: useInitialTitle ? initialTitle : seg,
    };
  }

  let route = $state<RouteTarget>(resolveRoute(true));

  $effect(() => {
    const baseEl = document.querySelector('base');
    if (!baseEl) return;
    const href = route.kind === 'mounts' ? `${cleanRoot()}/` : `${route.dbBase.replace(/\/+$/, '')}/`;
    if (baseEl.getAttribute('href') !== href) {
      baseEl.setAttribute('href', href);
    }
  });

  function onPopState() {
    route = resolveRoute();
  }

  function navigateTo(url: string) {
    window.history.pushState(null, '', url);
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
  });

  onDestroy(() => {
    window.removeEventListener('popstate', onPopState);
  });
</script>

{#if route.kind === 'mounts'}
  <MountsPage
    {rootPrefix}
    {missing}
    {missingError}
    onOpenDb={(url) => navigateTo(url)}
  />
{:else}
  {#key route.dbKey}
    <DbShell
      {rootPrefix}
      dbBase={route.dbBase}
      dbKey={route.dbKey}
      kind={route.dbKind}
      initialTitle={route.title}
      {initialReadonly}
      onGoMounts={goMounts}
    />
  {/key}
{/if}
