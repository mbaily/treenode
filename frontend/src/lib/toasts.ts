/**
 * Every toast has an id, listed with an example message in
 * src/treenode/web/toasts.json (shared with the server). Which toasts are
 * shown is chosen per toast in ~/.config/treenode/web-toasts.json on the
 * server (`treenode-web --list-toasts`); the ids switched off reach the page
 * as data-toasts-off.
 */
import registry from '../../../src/treenode/web/toasts.json';

export type ToastId = keyof typeof registry;
/** A toast to show: [id, message]. */
export type Toast = readonly [ToastId, string];

export const TOAST_IDS = Object.keys(registry) as ToastId[];

let off = new Set<string>();

export function setToastsOff(ids: string[]): void {
  off = new Set(ids.filter((i) => typeof i === 'string'));
}

export function toastEnabled(id: ToastId): boolean {
  return !off.has(id);
}
