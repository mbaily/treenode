/**
 * Service Worker registration & update lifecycle respecting X-Forwarded-Prefix.
 */

export async function registerServiceWorker(rootPrefix: string): Promise<ServiceWorkerRegistration | null> {
  if (typeof navigator === 'undefined' || !('serviceWorker' in navigator)) {
    return null;
  }
  const p = rootPrefix.replace(/\/+$/, '');
  const swUrl = `${p}/sw.js`;
  const scope = `${p}/`;
  try {
    const reg = await navigator.serviceWorker.register(swUrl, { scope });
    if (reg.waiting) {
      reg.waiting.postMessage({ type: 'SKIP_WAITING' });
    }
    reg.addEventListener('updatefound', () => {
      const installing = reg.installing;
      if (!installing) return;
      installing.addEventListener('statechange', () => {
        if (installing.state === 'installed' && navigator.serviceWorker.controller) {
          installing.postMessage({ type: 'SKIP_WAITING' });
        }
      });
    });
    return reg;
  } catch {
    return null;
  }
}
