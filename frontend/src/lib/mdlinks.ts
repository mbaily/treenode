/** Click helpers shared by the views that show rendered notes. */

/** A file link (`../README.md`) with no node of that name: the toast text. */
export function missingFileLinkMessage(target: HTMLElement | null): string | null {
  const el = target?.closest('[data-md-file-missing]') as HTMLElement | null;
  const name = el?.dataset.mdFileMissing;
  return name ? `No node named ${name}` : null;
}

/**
 * Show the heading just jumped to in the address bar (`node/85#slug`), so it
 * can be copied or reloaded; replaces the entry, Back is not one per jump.
 */
export function showHeadingInUrl(slug: string): void {
  const url = `${window.location.pathname}${window.location.search}#${slug}`;
  window.history.replaceState(window.history.state, '', url);
}

/** The `#slug` of the current URL, if any. */
export function headingFromUrl(): string | null {
  const h = window.location.hash.slice(1);
  if (!h) return null;
  try {
    return decodeURIComponent(h);
  } catch {
    return h;
  }
}
