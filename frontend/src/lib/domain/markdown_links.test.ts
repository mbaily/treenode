import { describe, expect, it } from 'vitest';
import { NodeIndex } from '../index';
import { emptyTables } from '../types';
import { extractMarkdownOutline, renderMarkdown } from './markdown';
import * as ops from './ops';
import { isFileLink, resolveFileLink } from './wikilinks';

function newCtx() {
  const tables = emptyTables();
  const index = new NodeIndex(tables.node);
  let nextId = 2;
  const ctx: ops.OpContext = { tables, index, allocId: () => nextId++, defaultCurrency: 'AUD' };
  const help = ops.createNode(ctx, 'help');
  const readme = ops.createNode(ctx, 'README');
  const setupA = ops.createNode(ctx, 'setup.md', help);
  const setupB = ops.createNode(ctx, 'setup.md');
  return { ctx, ids: { help, readme, setupA, setupB } };
}

describe('file links in notes', () => {
  it('tells file links from urls and anchors', () => {
    for (const h of ['../README.md', 'README.md', 'docs/a.md#x', '/abs/file.txt', './x']) expect(isFileLink(h)).toBe(true);
    for (const h of ['#x', 'https://a', 'mailto:a@b', '//host/x', 'javascript:x', '']) expect(isFileLink(h)).toBe(false);
  });

  it('resolves by file name, with or without the extension', () => {
    const { ctx, ids } = newCtx();
    expect(resolveFileLink(ctx.index, '../README.md')).toMatchObject({ status: 'ok', nodeId: ids.readme, heading: null });
    expect(resolveFileLink(ctx.index, '../readme.MD#Intro%20part')).toMatchObject({
      status: 'ok', nodeId: ids.readme, heading: 'Intro part',
    });
    expect(resolveFileLink(ctx.index, 'docs/setup.md')).toMatchObject({ status: 'ambiguous', candidates: [ids.setupA, ids.setupB] });
    expect(resolveFileLink(ctx.index, '../CHANGES.md')).toMatchObject({ status: 'broken', fileName: 'CHANGES.md' });
    expect(resolveFileLink(ctx.index, '../')).toMatchObject({ status: 'broken' });
  });

  it('renders file links as node links, choosers or dead buttons, never a raw href', () => {
    const { ctx, ids } = newCtx();
    const html = renderMarkdown('[a](../README.md#Intro) [b](docs/setup.md) [c](../CHANGES.md)', ctx.index, ids.help);
    expect(html).toContain(`href="node/${ids.readme}#intro"`);
    expect(html).toContain(`data-wiki-node="${ids.readme}"`);
    expect(html).toContain('data-md-scroll="intro"');
    expect(html).toContain(`data-wiki-candidates="${ids.setupA},${ids.setupB}"`);
    expect(html).toContain('data-md-file-missing="CHANGES.md"');
    expect(html).not.toContain('href="../');
    expect(html).not.toContain('href="docs/');
  });

  it('heading links carry the node in their href', () => {
    const { ctx, ids } = newCtx();
    const html = renderMarkdown('# Top\n\n[go](#Top) [[#Top]]', ctx.index, ids.help);
    expect(html.match(new RegExp(`href="node/${ids.help}#top"`, 'g'))?.length).toBe(2);
    expect(html).toContain('data-md-jump="top"');
  });

  it('lists file links in the outline', () => {
    const { ctx, ids } = newCtx();
    const { links } = extractMarkdownOutline('[r](../README.md) [x](../CHANGES.md)', ctx.index, ids.help);
    expect(links).toMatchObject([
      { kind: 'file', status: 'ok', nodeId: ids.readme },
      { kind: 'file', status: 'broken', target: 'CHANGES.md' },
    ]);
  });
});
