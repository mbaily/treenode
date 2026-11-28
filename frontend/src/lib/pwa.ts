/**
 * Service Worker registration & update lifecycle respecting X-Forwarded-Prefix.
 * Surfaces a non-intrusive "New version available — Reload" prompt whenever a
 * new Service Worker finishes installing while an older worker controls the tab.
 */

type UpdateListener = (available: boolean) => void;

const listeners = new Set<UpdateListener>();
let waitingWorker: ServiceWorker | null = null;
let updateAvailable = false;
let reloading = false;
let controllerListenerAttached = false;

function setUpdateAvailable(avail: boolean, worker: ServiceWorker | null = waitingWorker): void {
  waitingWorker = worker;
  updateAvailable = avail;
  for (const cb of listeners) {
    try {
      cb(avail);
    } catch {
      // ignore listener errors
    }
  }
}

export function isPwaUpdateAvailable(): boolean {
  return updateAvailable;
}

export function onPwaUpdate(cb: UpdateListener): () => void {
  listeners.add(cb);
  cb(updateAvailable);
  return () => {
    listeners.delete(cb);
  };
}

export function dismissPwaUpdate(): void {
  setUpdateAvailable(false, waitingWorker);
}

/**
 * Activate the waiting Service Worker (if any) and reload the page so the
 * newly installed assets take effect cleanly.
 */
export function applyPwaUpdate(): void {
  if (typeof window === 'undefined') return;
  if (waitingWorker) {
    if (!controllerListenerAttached && 'serviceWorker' in navigator) {
      controllerListenerAttached = true;
      navigator.serviceWorker.addEventListener('controllerchange', () => {
        if (!reloading) {
          reloading = true;
          window.location.reload();
        }
      });
    }
    try {
      waitingWorker.postMessage({ type: 'SKIP_WAITING' });
    } catch {
      window.location.reload();
      return;
    }
    // Safety fallback in case controllerchange already fired or worker activated immediately
    setTimeout(() => {
      if (!reloading) {
        reloading = true;
        window.location.reload();
      }
    }, 1500);
    return;
  }
  window.location.reload();
}

export function triggerPwaUpdatePrompt(worker: ServiceWorker | null = null): void {
  setUpdateAvailable(true, worker);
}

export async function registerServiceWorker(rootPrefix: string): Promise<ServiceWorkerRegistration | null> {
  if (typeof window !== 'undefined') {
    window.addEventListener('tn-pwa-update', () => {
      setUpdateAvailable(true, waitingWorker);
    });
  }
  if (typeof navigator === 'undefined' || !('serviceWorker' in navigator)) {
    return null;
  }
  const p = rootPrefix.replace(/\/+$/, '');
  const swUrl = `${p}/sw.js`;
  const scope = `${p}/`;
  try {
    const reg = await navigator.serviceWorker.register(swUrl, { scope });
    if (reg.waiting && navigator.serviceWorker.controller) {
      setUpdateAvailable(true, reg.waiting);
    }
    reg.addEventListener('updatefound', () => {
      const installing = reg.installing;
      if (!installing) return;
      installing.addEventListener('statechange', () => {
        if (installing.state === 'installed' && navigator.serviceWorker.controller) {
          setUpdateAvailable(true, reg.waiting ?? installing);
        }
      });
    });
    if (typeof document !== 'undefined') {
      document.addEventListener('visibilitychange', () => {
        if (document.visibilityState === 'visible') {
          void reg.update().catch(() => {});
        }
      });
    }
    return reg;
  } catch {
    return null;
  }
}
