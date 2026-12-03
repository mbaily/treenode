/**
 * User settings (per browser, all databases): the Settings page.
 *
 * Kept as one small localStorage record so they are available synchronously
 * at first paint (no flicker). Written only when a setting changes.
 */

import { noteLocalWrite } from './idb';

export interface UserSettings {
  /** Tree rows wrap long names instead of truncating them (the tree's wrap button toggles it for the view). */
  wrapByDefault: boolean;
  /** Drag tree rows to move/reorder them; turn off to select and copy text directly from the tree. */
  treeDragDrop: boolean;
}

export const DEFAULT_SETTINGS: UserSettings = {
  wrapByDefault: true,
  treeDragDrop: true,
};

const KEY = 'tn:settings';

function ls(): Storage | null {
  try {
    return typeof localStorage !== 'undefined' ? localStorage : null;
  } catch {
    return null;
  }
}

export function getSettings(): UserSettings {
  const out = { ...DEFAULT_SETTINGS };
  try {
    const raw = ls()?.getItem(KEY);
    const saved = raw ? (JSON.parse(raw) as Partial<UserSettings>) : {};
    for (const k of Object.keys(DEFAULT_SETTINGS) as (keyof UserSettings)[]) {
      if (typeof saved[k] === typeof DEFAULT_SETTINGS[k]) (out as Record<string, unknown>)[k] = saved[k];
    }
  } catch {
    // unreadable: defaults
  }
  return out;
}

export function setSetting<K extends keyof UserSettings>(key: K, value: UserSettings[K]): UserSettings {
  const next = { ...getSettings(), [key]: value };
  const store = ls();
  if (store) {
    try {
      const raw = JSON.stringify(next);
      if (store.getItem(KEY) !== raw) {
        store.setItem(KEY, raw);
        noteLocalWrite(KEY.length + raw.length);
      }
    } catch {
      // private mode / quota: setting applies for this session only
    }
  }
  return next;
}
