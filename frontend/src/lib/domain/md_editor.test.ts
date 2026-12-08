import { describe, expect, it } from 'vitest';
import {
  handleMarkdownBackspace,
  handleMarkdownEnter,
  handleMarkdownSpace,
  handleMarkdownTab,
} from './md_editor';

describe('handleMarkdownEnter', () => {
  it('continues bullet, task, and ordered lists at the same indent', () => {
    expect(handleMarkdownEnter('- first', 7, 7)).toEqual({
      text: '- first\n- ',
      selectionStart: 10,
      selectionEnd: 10,
    });
    expect(handleMarkdownEnter('  - nested', 10, 10)).toEqual({
      text: '  - nested\n  - ',
      selectionStart: 15,
      selectionEnd: 15,
    });
    expect(handleMarkdownEnter('  * star', 8, 8)).toEqual({
      text: '  * star\n  * ',
      selectionStart: 13,
      selectionEnd: 13,
    });
    // Completed task continues as unchecked task
    expect(handleMarkdownEnter('  - [x] done', 12, 12)).toEqual({
      text: '  - [x] done\n  - [ ] ',
      selectionStart: 21,
      selectionEnd: 21,
    });
    expect(handleMarkdownEnter('  2. second', 11, 11)).toEqual({
      text: '  2. second\n  3. ',
      selectionStart: 17,
      selectionEnd: 17,
    });
  });

  it('outdents empty nested items and exits top-level empty items', () => {
    // Nested empty bullet -> outdent 2 spaces
    let r = handleMarkdownEnter('- a\n  - ', 8, 8);
    expect(r).toEqual({ text: '- a\n- ', selectionStart: 6, selectionEnd: 6 });

    // Top-level empty bullet -> clear marker
    r = handleMarkdownEnter(r!.text, r!.selectionStart, r!.selectionEnd);
    expect(r).toEqual({ text: '- a\n', selectionStart: 4, selectionEnd: 4 });

    // Nested empty ordered item resumes parent numbering
    const ol = '1. A\n2. B\n  1. b1\n  2. ';
    expect(handleMarkdownEnter(ol, ol.length, ol.length)).toEqual({
      text: '1. A\n2. B\n  1. b1\n3. ',
      selectionStart: 21,
      selectionEnd: 21,
    });
  });

  it('continues and exits blockquotes and preserves plain indentation', () => {
    expect(handleMarkdownEnter('> note', 6, 6)).toEqual({
      text: '> note\n> ',
      selectionStart: 9,
      selectionEnd: 9,
    });
    expect(handleMarkdownEnter('> > ', 4, 4)).toEqual({
      text: '> ',
      selectionStart: 2,
      selectionEnd: 2,
    });
    expect(handleMarkdownEnter('> ', 2, 2)).toEqual({
      text: '',
      selectionStart: 0,
      selectionEnd: 0,
    });
    expect(handleMarkdownEnter('    code', 8, 8)).toEqual({
      text: '    code\n    ',
      selectionStart: 13,
      selectionEnd: 13,
    });
    // Plain unindented line returns null (let browser handle Enter)
    expect(handleMarkdownEnter('plain', 5, 5)).toBeNull();
    // Cursor before marker returns null
    expect(handleMarkdownEnter('  - item', 1, 1)).toBeNull();
  });
});

describe('handleMarkdownSpace', () => {
  it('indents empty list markers like DokuWiki', () => {
    let r = handleMarkdownSpace('- ', 2, 2);
    expect(r).toEqual({ text: '  - ', selectionStart: 4, selectionEnd: 4 });
    r = handleMarkdownSpace(r!.text, r!.selectionStart, r!.selectionEnd);
    expect(r).toEqual({ text: '    - ', selectionStart: 6, selectionEnd: 6 });

    expect(handleMarkdownSpace('- [ ] ', 6, 6)).toEqual({
      text: '  - [ ] ',
      selectionStart: 8,
      selectionEnd: 8,
    });

    // Indenting an empty ordered item starts sub-list at 1.
    const ol = '1. Parent\n2. ';
    expect(handleMarkdownSpace(ol, ol.length, ol.length)).toEqual({
      text: '1. Parent\n  1. ',
      selectionStart: 15,
      selectionEnd: 15,
    });

    // Or continues an existing nested ordered list at the target indent
    const olCont = '1. Parent\n  1. a\n2. ';
    expect(handleMarkdownSpace(olCont, olCont.length, olCont.length)).toEqual({
      text: '1. Parent\n  1. a\n  2. ',
      selectionStart: 22,
      selectionEnd: 22,
    });
  });

  it('does not hijack normal spaces', () => {
    expect(handleMarkdownSpace('-', 1, 1)).toBeNull();
    expect(handleMarkdownSpace('- text', 6, 6)).toBeNull();
    expect(handleMarkdownSpace('- text', 2, 2)).toBeNull();
    expect(handleMarkdownSpace('hello', 5, 5)).toBeNull();
    expect(handleMarkdownSpace('- ', 0, 2)).toBeNull();
  });
});

describe('handleMarkdownBackspace', () => {
  it('outdents indented list markers and removes level-0 markers in one tap', () => {
    let r = handleMarkdownBackspace('    - ', 6, 6);
    expect(r).toEqual({ text: '  - ', selectionStart: 4, selectionEnd: 4 });
    r = handleMarkdownBackspace(r!.text, r!.selectionStart, r!.selectionEnd);
    expect(r).toEqual({ text: '- ', selectionStart: 2, selectionEnd: 2 });
    r = handleMarkdownBackspace(r!.text, r!.selectionStart, r!.selectionEnd);
    expect(r).toEqual({ text: '', selectionStart: 0, selectionEnd: 0 });

    // Also works when cursor is right after the marker before existing text
    r = handleMarkdownBackspace('  - item', 4, 4);
    expect(r).toEqual({ text: '- item', selectionStart: 2, selectionEnd: 2 });
    r = handleMarkdownBackspace(r!.text, r!.selectionStart, r!.selectionEnd);
    expect(r).toEqual({ text: 'item', selectionStart: 0, selectionEnd: 0 });

    // Removes task marker cleanly in one tap
    expect(handleMarkdownBackspace('- [ ] task', 6, 6)).toEqual({
      text: 'task',
      selectionStart: 0,
      selectionEnd: 0,
    });

    // Outdenting ordered item restores parent list's next number
    const ol = '1. A\n  1. a\n  2. ';
    expect(handleMarkdownBackspace(ol, ol.length, ol.length)).toEqual({
      text: '1. A\n  1. a\n2. ',
      selectionStart: 15,
      selectionEnd: 15,
    });
  });

  it('handles empty blockquotes and 2-space indent stops', () => {
    expect(handleMarkdownBackspace('> > ', 4, 4)).toEqual({
      text: '> ',
      selectionStart: 2,
      selectionEnd: 2,
    });
    expect(handleMarkdownBackspace('> ', 2, 2)).toEqual({
      text: '',
      selectionStart: 0,
      selectionEnd: 0,
    });
    expect(handleMarkdownBackspace('    ', 4, 4)).toEqual({
      text: '  ',
      selectionStart: 2,
      selectionEnd: 2,
    });
    expect(handleMarkdownBackspace('   ', 3, 3)).toEqual({
      text: '  ',
      selectionStart: 2,
      selectionEnd: 2,
    });
    // Mid-word backspace returns null (normal browser Backspace)
    expect(handleMarkdownBackspace('- hello', 5, 5)).toBeNull();
  });
});

describe('handleMarkdownTab', () => {
  it('indents and outdents list lines and multi-line selections', () => {
    let r = handleMarkdownTab('- item', 6, 6, false);
    expect(r).toEqual({ text: '  - item', selectionStart: 8, selectionEnd: 8 });
    r = handleMarkdownTab(r.text, r.selectionStart, r.selectionEnd, true);
    expect(r).toEqual({ text: '- item', selectionStart: 6, selectionEnd: 6 });

    // Empty ordered item resets to 1. on Tab
    const ol = '1. A\n2. ';
    expect(handleMarkdownTab(ol, ol.length, ol.length, false)).toEqual({
      text: '1. A\n  1. ',
      selectionStart: 10,
      selectionEnd: 10,
    });

    // Multi-line selection indents/outdents all selected lines
    r = handleMarkdownTab('- a\n- b', 0, 7, false);
    expect(r.text).toBe('  - a\n  - b');
    r = handleMarkdownTab(r.text, r.selectionStart, r.selectionEnd, true);
    expect(r.text).toBe('- a\n- b');

    // Plain collapsed line inserts 2 spaces
    expect(handleMarkdownTab('abc', 1, 1, false)).toEqual({
      text: 'a  bc',
      selectionStart: 3,
      selectionEnd: 3,
    });
  });
});
