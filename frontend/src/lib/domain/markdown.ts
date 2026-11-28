/**
 * Safe CommonMark + GFM tables + strikethrough + [[wikilinks]] renderer.
 * Exact parity with `_MD` in `src/treenode/web/app.py`.
 */

import MarkdownIt from 'markdown-it';
import type { NodeIndex } from '../index';
import {
  headingSlug,
  iterWikilinks,
  parseWikilinkInner,
  resolvedLinkLabel,
  resolveWikilink,
  type LinkStatus,
  type WikiLink,
} from './wikilinks';

function escapeHtml(s: string): string {
  return s
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;')
    .replace(/'/g, '&#39;');
}

const md = new MarkdownIt('commonmark', { html: false }).enable(['table', 'strikethrough']);

md.inline.ruler.before('link', 'wikilink', (state, silent) => {
  const pos = state.pos;
  const src = state.src;
  if (pos + 4 > state.posMax || src.slice(pos, pos + 2) !== '[[') return false;
  const lineEnd = src.indexOf('\n', pos + 2);
  const limit = lineEnd === -1 || lineEnd > state.posMax ? state.posMax : lineEnd;
  const close = src.indexOf(']]', pos + 2);
  if (close === -1 || close >= limit) return false;
  const nested = src.indexOf('[[', pos + 2);
  if (nested !== -1 && nested < close) return false;
  const inner = src.slice(pos + 2, close);
  const wl = parseWikilinkInner(inner, src.slice(pos, close + 2), pos, close + 2);
  if (!wl) return false;
  if (!silent) {
    const tok = state.push('wikilink', '', 0);
    tok.meta = { link: wl };
  }
  state.pos = close + 2;
  return true;
});

interface MdEnv {
  index?: NodeIndex;
  nodeId?: number;
  _headingSlugs?: Record<string, number>;
}

md.renderer.rules.wikilink = (tokens, idx, _options, env: MdEnv) => {
  const wl = tokens[idx].meta.link as WikiLink;
  if (!env.index || env.nodeId === undefined) {
    return escapeHtml(wl.raw);
  }
  const res = resolveWikilink(env.index, env.nodeId, wl);
  const label = escapeHtml(resolvedLinkLabel(res, env.index));
  if (res.status === 'ok' && res.nodeId !== null) {
    const scrollAttr = res.heading
      ? ` data-md-scroll="${escapeHtml(headingSlug(res.heading))}"`
      : '';
    return `<a class="tn-wikilink" href="node/${res.nodeId}" data-wiki-node="${res.nodeId}"${scrollAttr}>${label}</a>`;
  }
  if (res.status === 'self_anchor' && res.heading) {
    const sl = escapeHtml(headingSlug(res.heading));
    return `<a class="tn-wikilink" href="#${sl}" data-md-jump="${sl}">${label}</a>`;
  }
  if (res.status === 'ambiguous') {
    const liveCands = res.candidates.filter((c) => env.index!.isLive(c));
    const paths = liveCands.map((c) => env.index!.path(c)).join(', ');
    const scrollAttr = res.heading
      ? ` data-md-scroll="${escapeHtml(headingSlug(res.heading))}"`
      : '';
    return `<span class="tn-wikilink-ambiguous" role="button" tabindex="0" data-wiki-candidates="${liveCands.join(',')}"${scrollAttr} title="${escapeHtml(`Ambiguous link — click to choose: ${paths}`)}">${label}</span>`;
  }
  return `<span class="tn-wikilink-broken" role="button" tabindex="0" data-wiki-broken="${escapeHtml(wl.target)}" data-wiki-raw="${escapeHtml(wl.raw)}" title="${escapeHtml(`Unresolved link: ${wl.raw} — click to create node`)}">${label}</span>`;
};

const origHeadingOpen = md.renderer.rules.heading_open;
md.renderer.rules.heading_open = (tokens, idx, options, env: MdEnv, self) => {
  let text = '';
  if (idx + 1 < tokens.length && tokens[idx + 1].type === 'inline') {
    const tok = tokens[idx + 1];
    if (tok.children) {
      text = tok.children
        .filter((c) => c.type === 'text' || c.type === 'code_inline' || c.type === 'softbreak')
        .map((c) => (c.type === 'softbreak' ? ' ' : c.content))
        .join('');
    } else {
      text = tok.content;
    }
  }
  const base = headingSlug(text);
  if (base) {
    const used = (env._headingSlugs ??= {});
    const count = used[base] ?? 0;
    used[base] = count + 1;
    const slugVal = count ? `${base}-${count}` : base;
    tokens[idx].attrSet('data-md-heading', slugVal);
  }
  if (origHeadingOpen) return origHeadingOpen(tokens, idx, options, env, self);
  return self.renderToken(tokens, idx, options);
};

const origLinkOpen = md.renderer.rules.link_open;
md.renderer.rules.link_open = (tokens, idx, options, env: MdEnv, self) => {
  const href = tokens[idx].attrGet('href') || '';
  if (href.startsWith('http://') || href.startsWith('https://')) {
    tokens[idx].attrSet('target', '_blank');
    tokens[idx].attrSet('rel', 'noopener noreferrer');
  } else if (href.startsWith('#') && href.length > 1) {
    tokens[idx].attrSet('data-md-jump', headingSlug(href.slice(1)));
  }
  if (origLinkOpen) return origLinkOpen(tokens, idx, options, env, self);
  return self.renderToken(tokens, idx, options);
};

export function renderMarkdown(
  text: string | null | undefined,
  index?: NodeIndex,
  nodeId?: number,
): string {
  if (!text) return '';
  const env: MdEnv = {};
  if (index && nodeId !== undefined) {
    env.index = index;
    env.nodeId = nodeId;
  }
  return md.render(text, env);
}

export interface MdHeading {
  level: number;
  text: string;
  slug: string;
}

export interface MdLinkEntry {
  kind: 'wiki' | 'url' | 'anchor';
  label: string;
  status?: LinkStatus;
  nodeId?: number | null;
  heading?: string | null;
  target?: string;
  candidates?: number[];
  href?: string;
}

export function extractMarkdownOutline(
  text: string | null | undefined,
  index?: NodeIndex,
  nodeId?: number,
): { headings: MdHeading[]; links: MdLinkEntry[] } {
  if (!text) return { headings: [], links: [] };
  const tokens = md.parse(text, {});
  const headings: MdHeading[] = [];
  const usedSlugs: Record<string, number> = {};
  const links: MdLinkEntry[] = [];
  const seenHref = new Set<string>();

  for (let i = 0; i < tokens.length; i++) {
    const tok = tokens[i];
    if (tok.type === 'heading_open' && i + 1 < tokens.length && tokens[i + 1].type === 'inline') {
      const level = Number(tok.tag.slice(1)) || 1;
      const inl = tokens[i + 1];
      const hText = inl.children
        ? inl.children
            .filter((c) => c.type === 'text' || c.type === 'code_inline' || c.type === 'softbreak')
            .map((c) => (c.type === 'softbreak' ? ' ' : c.content))
            .join('')
        : inl.content;
      const base = headingSlug(hText);
      if (base) {
        const count = usedSlugs[base] ?? 0;
        usedSlugs[base] = count + 1;
        headings.push({ level, text: hText.trim(), slug: count ? `${base}-${count}` : base });
      }
    } else if (tok.type === 'inline' && tok.children) {
      for (let j = 0; j < tok.children.length; j++) {
        const c = tok.children[j];
        if (c.type === 'link_open') {
          const href = c.attrGet('href') || '';
          const nextTok = tok.children[j + 1];
          const label = nextTok && nextTok.type === 'text' ? nextTok.content : href;
          if (href && !seenHref.has(href)) {
            seenHref.add(href);
            if (href.startsWith('#') && href.length > 1) {
              links.push({ kind: 'anchor', label, heading: headingSlug(href.slice(1)), href });
            } else if (href.startsWith('http://') || href.startsWith('https://')) {
              links.push({ kind: 'url', label, href });
            }
          }
        }
      }
    }
  }

  if (index && nodeId !== undefined) {
    const seenWiki = new Set<string>();
    for (const wl of iterWikilinks(text)) {
      if (seenWiki.has(wl.raw)) continue;
      seenWiki.add(wl.raw);
      const res = resolveWikilink(index, nodeId, wl);
      links.push({
        kind: 'wiki',
        label: resolvedLinkLabel(res, index),
        status: res.status,
        nodeId: res.nodeId,
        heading: res.heading ? headingSlug(res.heading) : null,
        target: wl.target,
        candidates: res.candidates.filter((c) => index.isLive(c)),
      });
    }
  }

  return { headings, links };
}
