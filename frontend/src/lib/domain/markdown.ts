/**
 * Safe CommonMark + GFM tables + strikethrough + [[wikilinks]] renderer.
 * Exact parity with `_MD` in `src/treenode/web/app.py`.
 */

import MarkdownIt from 'markdown-it';
import type { NodeIndex } from '../index';
import {
  headingSlug,
  parseWikilinkInner,
  resolvedLinkLabel,
  resolveWikilink,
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
    const paths = res.candidates
      .filter((c) => env.index!.isLive(c))
      .map((c) => env.index!.path(c))
      .join(', ');
    return `<span class="tn-wikilink-ambiguous" title="${escapeHtml(`Ambiguous link: ${paths}`)}">${label}</span>`;
  }
  return `<span class="tn-wikilink-broken" title="${escapeHtml(`Unresolved link: ${wl.raw}`)}">${label}</span>`;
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
