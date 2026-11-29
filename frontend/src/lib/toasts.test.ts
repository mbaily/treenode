import { afterEach, describe, expect, it } from 'vitest';
import { setToastsOff, TOAST_IDS, toastEnabled } from './toasts';

describe('toasts switched off on the server', () => {
  afterEach(() => setToastsOff([]));

  it('everything is on by default', () => {
    expect(TOAST_IDS.length).toBeGreaterThan(100);
    expect(TOAST_IDS.every((id) => toastEnabled(id))).toBe(true);
  });

  it('switches off exactly the listed ids', () => {
    setToastsOff(['node.renamed', 'selection.cleared']);
    expect(toastEnabled('node.renamed')).toBe(false);
    expect(toastEnabled('selection.cleared')).toBe(false);
    expect(toastEnabled('node.moved')).toBe(true);
    expect(toastEnabled('selection.empty')).toBe(true);
  });
});
