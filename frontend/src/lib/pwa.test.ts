import { describe, expect, it, vi } from 'vitest';
import {
  dismissPwaUpdate,
  isPwaUpdateAvailable,
  onPwaUpdate,
  triggerPwaUpdatePrompt,
} from './pwa';

describe('PWA update prompt lifecycle', () => {
  it('notifies subscribers when a new SW update becomes available and supports dismiss', () => {
    const seen: boolean[] = [];
    const unsub = onPwaUpdate((avail) => seen.push(avail));
    expect(seen).toEqual([false]);
    expect(isPwaUpdateAvailable()).toBe(false);

    const fakeWorker = { postMessage: vi.fn() } as unknown as ServiceWorker;
    triggerPwaUpdatePrompt(fakeWorker);
    expect(isPwaUpdateAvailable()).toBe(true);
    expect(seen).toEqual([false, true]);

    dismissPwaUpdate();
    expect(isPwaUpdateAvailable()).toBe(false);
    expect(seen).toEqual([false, true, false]);
    unsub();
  });
});
