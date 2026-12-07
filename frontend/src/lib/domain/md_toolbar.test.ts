import { describe, expect, it } from 'vitest';
import { applyMarkdownAction } from './md_toolbar';

describe('applyMarkdownAction', () => {
  it('wraps and toggles bold, italic, and bold+italic cleanly', () => {
    // Wrap selection in bold
    let r = applyMarkdownAction('bold', 'hello world', 6, 11);
    expect(r).toEqual({ text: 'hello **world**', selectionStart: 8, selectionEnd: 13 });

    // Toggle italic on already-bold selection -> ***world***
    r = applyMarkdownAction('italic', r.text, r.selectionStart, r.selectionEnd);
    expect(r).toEqual({ text: 'hello ***world***', selectionStart: 9, selectionEnd: 14 });

    // Toggle italic off -> **world**
    r = applyMarkdownAction('italic', r.text, r.selectionStart, r.selectionEnd);
    expect(r).toEqual({ text: 'hello **world**', selectionStart: 8, selectionEnd: 13 });

    // Toggle bold off -> world
    r = applyMarkdownAction('bold', r.text, r.selectionStart, r.selectionEnd);
    expect(r).toEqual({ text: 'hello world', selectionStart: 6, selectionEnd: 11 });

    // Unwrap when markers are inside selection
    r = applyMarkdownAction('bold', 'say **hi** now', 4, 10);
    expect(r).toEqual({ text: 'say hi now', selectionStart: 4, selectionEnd: 6 });

    // Collapsed cursor inserts and removes empty markers
    r = applyMarkdownAction('bold', 'abc', 3, 3);
    expect(r).toEqual({ text: 'abc****', selectionStart: 5, selectionEnd: 5 });
    r = applyMarkdownAction('bold', r.text, r.selectionStart, r.selectionEnd);
    expect(r).toEqual({ text: 'abc', selectionStart: 3, selectionEnd: 3 });
  });

  it('toggles strikethrough, inline code, and wikilinks', () => {
    let r = applyMarkdownAction('strike', 'old text', 0, 3);
    expect(r).toEqual({ text: '~~old~~ text', selectionStart: 2, selectionEnd: 5 });
    r = applyMarkdownAction('strike', r.text, r.selectionStart, r.selectionEnd);
    expect(r).toEqual({ text: 'old text', selectionStart: 0, selectionEnd: 3 });

    r = applyMarkdownAction('code', 'run ls now', 4, 6);
    expect(r).toEqual({ text: 'run `ls` now', selectionStart: 5, selectionEnd: 7 });

    r = applyMarkdownAction('wikilink', 'see Roadmap', 4, 11);
    expect(r).toEqual({ text: 'see [[Roadmap]]', selectionStart: 6, selectionEnd: 13 });
    r = applyMarkdownAction('wikilink', r.text, r.selectionStart, r.selectionEnd);
    expect(r).toEqual({ text: 'see Roadmap', selectionStart: 4, selectionEnd: 11 });

    r = applyMarkdownAction('wikilink', '', 0, 0);
    expect(r).toEqual({ text: '[[]]', selectionStart: 2, selectionEnd: 2 });
  });

  it('toggles and switches heading levels including leading blank line edge case', () => {
    let r = applyMarkdownAction('h1', 'Title', 2, 2);
    expect(r).toEqual({ text: '# Title', selectionStart: 4, selectionEnd: 4 });

    r = applyMarkdownAction('h2', r.text, r.selectionStart, r.selectionEnd);
    expect(r).toEqual({ text: '## Title', selectionStart: 5, selectionEnd: 5 });

    r = applyMarkdownAction('h2', r.text, r.selectionStart, r.selectionEnd);
    expect(r).toEqual({ text: 'Title', selectionStart: 2, selectionEnd: 2 });

    // Cursor at index 0 when text starts with a newline
    r = applyMarkdownAction('h3', '\nsecond', 0, 0);
    expect(r).toEqual({ text: '### \nsecond', selectionStart: 4, selectionEnd: 4 });
  });

  it('toggles and converts bullet, numbered, and task lists across multiple lines', () => {
    let r = applyMarkdownAction('ul', 'one\ntwo\nthree', 0, 7);
    expect(r.text).toBe('- one\n- two\nthree');

    // Convert bullets to numbered list
    r = applyMarkdownAction('ol', r.text, 0, r.text.indexOf('\nthree'));
    expect(r.text).toBe('1. one\n2. two\nthree');

    // Convert numbered to task list
    r = applyMarkdownAction('task', r.text, 0, r.text.indexOf('\nthree'));
    expect(r.text).toBe('- [ ] one\n- [ ] two\nthree');

    // Toggle task list off
    r = applyMarkdownAction('task', r.text, 0, r.text.indexOf('\nthree'));
    expect(r.text).toBe('one\ntwo\nthree');

    // Trailing newline in selection does not alter the next untouched line
    r = applyMarkdownAction('ul', 'a\nb\nc', 0, 2);
    expect(r.text).toBe('- a\nb\nc');
  });

  it('toggles blockquotes and indents/outdents lines', () => {
    let r = applyMarkdownAction('quote', 'line 1\nline 2', 0, 13);
    expect(r.text).toBe('> line 1\n> line 2');
    r = applyMarkdownAction('quote', r.text, r.selectionStart, r.selectionEnd);
    expect(r.text).toBe('line 1\nline 2');

    r = applyMarkdownAction('indent', 'a\nb', 0, 3);
    expect(r.text).toBe('  a\n  b');
    r = applyMarkdownAction('outdent', r.text, r.selectionStart, r.selectionEnd);
    expect(r.text).toBe('a\nb');
  });

  it('inserts links intelligently for text, URLs, and empty cursor', () => {
    let r = applyMarkdownAction('link', 'click docs here', 6, 10);
    expect(r).toEqual({ text: 'click [docs](url) here', selectionStart: 13, selectionEnd: 16 });

    r = applyMarkdownAction('link', 'https://example.com', 0, 19);
    expect(r).toEqual({ text: '[](https://example.com)', selectionStart: 1, selectionEnd: 1 });

    r = applyMarkdownAction('link', '', 0, 0);
    expect(r).toEqual({ text: '[](url)', selectionStart: 1, selectionEnd: 1 });
  });

  it('inserts and unwraps code blocks, tables, and horizontal rules', () => {
    let r = applyMarkdownAction('codeblock', 'const x = 1;', 0, 12);
    expect(r.text).toBe('```\nconst x = 1;\n```');
    expect(r.text.slice(r.selectionStart, r.selectionEnd)).toBe('const x = 1;');

    r = applyMarkdownAction('codeblock', r.text, 0, r.text.length);
    expect(r.text).toBe('const x = 1;');

    r = applyMarkdownAction('codeblock', '', 0, 0);
    expect(r).toEqual({ text: '```\n\n```', selectionStart: 4, selectionEnd: 4 });

    r = applyMarkdownAction('table', '', 0, 0);
    expect(r.text).toBe('| Column 1 | Column 2 |\n| --- | --- |\n| Cell 1 | Cell 2 |');
    expect(r.text.slice(r.selectionStart, r.selectionEnd)).toBe('Column 1');

    // Blank line before --- avoids CommonMark setext heading
    r = applyMarkdownAction('hr', 'para', 4, 4);
    expect(r).toEqual({ text: 'para\n\n---\n', selectionStart: 10, selectionEnd: 10 });
  });
});
