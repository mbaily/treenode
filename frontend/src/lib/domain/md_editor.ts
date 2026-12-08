/**
 * DokuWiki-inspired Markdown-aware textarea editing helpers.
 *
 * Pure text + selection transforms for:
 *  - Enter: continues bullets (`- `, `* `, `+ `), task items (`- [ ] `),
 *    numbered lists (`1. ` -> `2. `), blockquotes (`> `), and indentation;
 *    on an empty nested list/quote item, outdents one level; on a top-level
 *    empty item, clears the marker to exit the list/quote.
 *  - Space: when the cursor is right after an empty list marker (`- |`,
 *    `- [ ] |`, `1. |`), indents the list item by 2 spaces (super handy on
 *    mobile keyboards without a Tab key).
 *  - Backspace: when the cursor is right after a list marker (`  - |` or
 *    `  - |text`), outdents one level (2 spaces) or removes the marker at
 *    level 0; removes one `> ` level on empty blockquotes; snaps leading
 *    whitespace back to 2-space indent stops.
 *  - Tab / Shift+Tab: indents/outdents list lines (updating ordered list
 *    numbering on empty items) or multi-line selections, and inserts 2 spaces
 *    on plain collapsed lines.
 */

import { tick } from 'svelte';
import {
  applyMarkdownAction,
  markdownShortcutAction,
  type MarkdownEditResult,
} from './md_toolbar';

interface ParsedListLine {
  indent: string;
  kind: 'task' | 'ul' | 'ol';
  /** Full marker including trailing space, e.g. `- `, `- [ ] `, `2. `. */
  marker: string;
  /** Bullet character for ul/task (`-`, `*`, `+`), or punctuation for ol (`.`, `)`). */
  bullet: string;
  /** Numeric value for ordered lists. */
  num: number;
  /** Text after the marker. */
  rest: string;
  /** Column index where `rest` begins (relative to line start). */
  contentCol: number;
}

const TASK_RE = /^([ \t]*)([-*+]) \[([ xX])\] (.*)$/;
const UL_RE = /^([ \t]*)([-*+]) (.*)$/;
const OL_RE = /^([ \t]*)(\d+)([.)]) (.*)$/;

function parseListLine(line: string): ParsedListLine | null {
  let m = TASK_RE.exec(line);
  if (m) {
    const marker = `${m[2]} [${m[3]}] `;
    return {
      indent: m[1],
      kind: 'task',
      marker,
      bullet: m[2],
      num: 0,
      rest: m[4],
      contentCol: m[1].length + marker.length,
    };
  }
  m = UL_RE.exec(line);
  if (m) {
    const marker = `${m[2]} `;
    return {
      indent: m[1],
      kind: 'ul',
      marker,
      bullet: m[2],
      num: 0,
      rest: m[3],
      contentCol: m[1].length + marker.length,
    };
  }
  m = OL_RE.exec(line);
  if (m) {
    const marker = `${m[2]}${m[3]} `;
    return {
      indent: m[1],
      kind: 'ol',
      marker,
      bullet: m[3],
      num: Number(m[2]),
      rest: m[4],
      contentCol: m[1].length + marker.length,
    };
  }
  return null;
}

function lineBounds(text: string, pos: number): { lineStart: number; lineEnd: number; line: string } {
  const lineStart = pos === 0 ? 0 : text.lastIndexOf('\n', pos - 1) + 1;
  const nl = text.indexOf('\n', pos);
  const lineEnd = nl === -1 ? text.length : nl;
  return { lineStart, lineEnd, line: text.slice(lineStart, lineEnd) };
}

function outdentPrefix(indent: string): string {
  if (indent.endsWith('  ')) return indent.slice(0, -2);
  if (indent.endsWith('\t') || indent.endsWith(' ')) return indent.slice(0, -1);
  return '';
}

/**
 * Look backward from `lineStart` to find the next ordered-list number at
 * `targetIndent` within the same contiguous list block (stopping at a blank
 * line or a shallower non-list line). Defaults to `1`.
 */
function nextOrderedNumber(text: string, lineStart: number, targetIndent: string): number {
  let end = lineStart - 1;
  while (end >= 0) {
    const start = end === 0 ? 0 : text.lastIndexOf('\n', end - 1) + 1;
    const prev = text.slice(start, end);
    if (prev.trim() === '') break;
    const parsed = parseListLine(prev);
    if (!parsed) break;
    if (parsed.indent.length < targetIndent.length) break;
    if (parsed.indent === targetIndent) {
      if (parsed.kind === 'ol') return parsed.num + 1;
      break;
    }
    end = start - 1;
  }
  return 1;
}

function formatMarkerForIndent(
  text: string,
  lineStart: number,
  parsed: ParsedListLine,
  newIndent: string,
  emptyItem: boolean,
): string {
  if (parsed.kind === 'ol' && emptyItem) {
    const nextNum = nextOrderedNumber(text, lineStart, newIndent);
    return `${nextNum}${parsed.bullet} `;
  }
  return parsed.marker;
}

/**
 * Handle Enter on Markdown lists, blockquotes, and indented lines.
 * Returns `null` when default browser Enter should run.
 */
export function handleMarkdownEnter(
  text: string,
  selStart: number,
  selEnd: number,
): MarkdownEditResult | null {
  if (selStart !== selEnd) return null;
  const { lineStart, lineEnd, line } = lineBounds(text, selStart);
  const col = selStart - lineStart;

  // 1. Lists (bullet, task, ordered)
  const parsed = parseListLine(line);
  if (parsed) {
    // Cursor is inside leading indent or marker itself -> normal Enter
    if (col < parsed.contentCol) return null;

    // Empty list item (marker + optional trailing whitespace only)
    if (parsed.rest.trim() === '') {
      if (parsed.indent.length > 0) {
        const nextIndent = outdentPrefix(parsed.indent);
        const nextMarker = formatMarkerForIndent(text, lineStart, parsed, nextIndent, true);
        const replacement = nextIndent + nextMarker;
        const nextText = text.slice(0, lineStart) + replacement + text.slice(lineEnd);
        const cursor = lineStart + replacement.length;
        return { text: nextText, selectionStart: cursor, selectionEnd: cursor };
      }
      // Top-level empty item: clear marker to exit the list
      const nextText = text.slice(0, lineStart) + text.slice(lineEnd);
      return { text: nextText, selectionStart: lineStart, selectionEnd: lineStart };
    }

    // List item with content: continue on the next line at the same indent
    let nextMarker: string;
    if (parsed.kind === 'task') {
      nextMarker = `${parsed.bullet} [ ] `;
    } else if (parsed.kind === 'ol') {
      nextMarker = `${parsed.num + 1}${parsed.bullet} `;
    } else {
      nextMarker = parsed.marker;
    }
    const insertion = `\n${parsed.indent}${nextMarker}`;
    const nextText = text.slice(0, selStart) + insertion + text.slice(selEnd);
    const cursor = selStart + insertion.length;
    return { text: nextText, selectionStart: cursor, selectionEnd: cursor };
  }

  // 2. Blockquotes (`> text` or `> > text`)
  const quoteMatch = /^([ \t]*)((?:>[ \t]?)+)(.*)$/.exec(line);
  if (quoteMatch) {
    const indent = quoteMatch[1];
    const rawQuotes = quoteMatch[2];
    const rest = quoteMatch[3];
    const prefixLen = indent.length + rawQuotes.length;
    // Require at least `> ` or empty `>` at EOL so we don't catch `>foo`
    const hasSpaceOrEmpty = /[ \t]$/.test(rawQuotes) || rest === '';
    if (!hasSpaceOrEmpty || col < prefixLen) return null;

    if (rest.trim() === '') {
      // Drop one `>` level, or clear the line if only one level deep
      const levels = (rawQuotes.match(/>/g) || []).length;
      const replacement = levels > 1 ? indent + '> '.repeat(levels - 1) : '';
      const nextText = text.slice(0, lineStart) + replacement + text.slice(lineEnd);
      const cursor = lineStart + replacement.length;
      return { text: nextText, selectionStart: cursor, selectionEnd: cursor };
    }

    const levels = (rawQuotes.match(/>/g) || []).length;
    const insertion = `\n${indent}${'> '.repeat(levels)}`;
    const nextText = text.slice(0, selStart) + insertion + text.slice(selEnd);
    const cursor = selStart + insertion.length;
    return { text: nextText, selectionStart: cursor, selectionEnd: cursor };
  }

  // 3. Plain indented line: carry leading whitespace onto the next line
  const indentMatch = /^([ \t]+)/.exec(line);
  if (indentMatch) {
    const indent = indentMatch[1];
    if (line.trim() === '') {
      // Clear trailing spaces on whitespace-only line and insert clean newline
      const nextText = text.slice(0, lineStart) + '\n' + text.slice(lineEnd);
      const cursor = lineStart + 1;
      return { text: nextText, selectionStart: cursor, selectionEnd: cursor };
    }
    const carry = indent.slice(0, Math.min(indent.length, col));
    if (carry.length > 0) {
      const insertion = `\n${carry}`;
      const nextText = text.slice(0, selStart) + insertion + text.slice(selEnd);
      const cursor = selStart + insertion.length;
      return { text: nextText, selectionStart: cursor, selectionEnd: cursor };
    }
  }

  return null;
}

/**
 * DokuWiki-style Space: pressing Space right after an empty list marker
 * (`- |`, `- [ ] |`, `1. |`) indents the list item by 2 spaces.
 */
export function handleMarkdownSpace(
  text: string,
  selStart: number,
  selEnd: number,
): MarkdownEditResult | null {
  if (selStart !== selEnd) return null;
  const { lineStart, lineEnd, line } = lineBounds(text, selStart);
  if (selStart !== lineEnd) return null;

  const parsed = parseListLine(line);
  if (!parsed || parsed.rest !== '') return null;

  const nextIndent = '  ' + parsed.indent;
  const nextMarker = formatMarkerForIndent(text, lineStart, parsed, nextIndent, true);
  const replacement = nextIndent + nextMarker;
  const nextText = text.slice(0, lineStart) + replacement + text.slice(lineEnd);
  const cursor = lineStart + replacement.length;
  return { text: nextText, selectionStart: cursor, selectionEnd: cursor };
}

/**
 * DokuWiki-style Backspace:
 *  - Right after a list marker (`  - |` or `  - |text`): outdents one level
 *    when indented, or removes the marker completely at level 0.
 *  - Right after an empty blockquote marker (`> |` or `> > |`): drops one
 *    quote level.
 *  - Inside leading spaces before any text: snaps back to 2-space indent stops.
 */
export function handleMarkdownBackspace(
  text: string,
  selStart: number,
  selEnd: number,
): MarkdownEditResult | null {
  if (selStart !== selEnd || selStart === 0) return null;
  const { lineStart, lineEnd, line } = lineBounds(text, selStart);
  const col = selStart - lineStart;
  if (col === 0) return null;

  // 1. Cursor right after a list marker (with or without trailing content)
  const parsed = parseListLine(line);
  if (parsed && col === parsed.contentCol) {
    if (parsed.indent.length > 0) {
      const nextIndent = outdentPrefix(parsed.indent);
      const empty = parsed.rest.trim() === '';
      const nextMarker = formatMarkerForIndent(text, lineStart, parsed, nextIndent, empty);
      const replacement = nextIndent + nextMarker + parsed.rest;
      const nextText = text.slice(0, lineStart) + replacement + text.slice(lineEnd);
      const cursor = lineStart + nextIndent.length + nextMarker.length;
      return { text: nextText, selectionStart: cursor, selectionEnd: cursor };
    }
    // Level 0: strip the list marker cleanly in one tap
    const nextText = text.slice(0, lineStart) + parsed.rest + text.slice(lineEnd);
    return { text: nextText, selectionStart: lineStart, selectionEnd: lineStart };
  }

  // 2. Cursor at end of an empty blockquote prefix (`> |` or `> > |`)
  const quoteMatch = /^([ \t]*)((?:>[ \t]?)+)$/.exec(line);
  if (quoteMatch && selStart === lineEnd) {
    const indent = quoteMatch[1];
    const levels = (quoteMatch[2].match(/>/g) || []).length;
    const replacement = levels > 1 ? indent + '> '.repeat(levels - 1) : indent;
    const nextText = text.slice(0, lineStart) + replacement + text.slice(lineEnd);
    const cursor = lineStart + replacement.length;
    return { text: nextText, selectionStart: cursor, selectionEnd: cursor };
  }

  // 3. Cursor inside leading spaces only (no non-space text before cursor)
  const before = line.slice(0, col);
  if (/^ {2,}$/.test(before)) {
    const remove = col % 2 === 0 ? 2 : 1;
    const nextText = text.slice(0, selStart - remove) + text.slice(selStart);
    const cursor = selStart - remove;
    return { text: nextText, selectionStart: cursor, selectionEnd: cursor };
  }

  return null;
}

/**
 * List-aware Tab / Shift+Tab:
 *  - Multi-line selection: indents/outdents all selected lines by 2 spaces.
 *  - Single list line: indents/outdents the list item (adjusting empty ordered
 *    list numbers just like Space/Backspace).
 *  - Plain line: Tab inserts 2 spaces at cursor; Shift+Tab outdents the line.
 */
export function handleMarkdownTab(
  text: string,
  selStart: number,
  selEnd: number,
  shiftKey: boolean,
): MarkdownEditResult {
  const hasSelection = selStart !== selEnd;
  const multiLine = hasSelection && text.slice(selStart, selEnd).includes('\n');
  if (multiLine) {
    return applyMarkdownAction(shiftKey ? 'outdent' : 'indent', text, selStart, selEnd);
  }

  const { lineStart, lineEnd, line } = lineBounds(text, selStart);
  const parsed = parseListLine(line);
  if (parsed && !hasSelection) {
    const empty = parsed.rest.trim() === '';
    if (shiftKey) {
      if (parsed.indent.length === 0) {
        return { text, selectionStart: selStart, selectionEnd: selEnd };
      }
      const nextIndent = outdentPrefix(parsed.indent);
      const nextMarker = formatMarkerForIndent(text, lineStart, parsed, nextIndent, empty);
      const replacement = nextIndent + nextMarker + parsed.rest;
      const nextText = text.slice(0, lineStart) + replacement + text.slice(lineEnd);
      const delta = (nextIndent.length + nextMarker.length) - parsed.contentCol;
      const col = selStart - lineStart;
      const nextCol = col < parsed.contentCol
        ? Math.max(0, col - (parsed.indent.length - nextIndent.length))
        : Math.max(0, col + delta);
      const cursor = lineStart + nextCol;
      return { text: nextText, selectionStart: cursor, selectionEnd: cursor };
    }
    const nextIndent = '  ' + parsed.indent;
    const nextMarker = formatMarkerForIndent(text, lineStart, parsed, nextIndent, empty);
    const replacement = nextIndent + nextMarker + parsed.rest;
    const nextText = text.slice(0, lineStart) + replacement + text.slice(lineEnd);
    const delta = (nextIndent.length + nextMarker.length) - parsed.contentCol;
    const col = selStart - lineStart;
    const nextCol = col < parsed.contentCol ? col + 2 : col + delta;
    const cursor = lineStart + nextCol;
    return { text: nextText, selectionStart: cursor, selectionEnd: cursor };
  }

  if (shiftKey) {
    return applyMarkdownAction('outdent', text, selStart, selEnd);
  }
  const nextText = text.slice(0, selStart) + '  ' + text.slice(selEnd);
  return { text: nextText, selectionStart: selStart + 2, selectionEnd: selStart + 2 };
}

function applyEditToTextarea(
  ta: HTMLTextAreaElement,
  res: MarkdownEditResult,
  onChange: (next: string) => void,
  keepBottomVisible = false,
): void {
  const prevScroll = ta.scrollTop;
  const wasAtBottom = keepBottomVisible && prevScroll + ta.clientHeight >= ta.scrollHeight - 24;
  onChange(res.text);
  void tick().then(() => {
    ta.setSelectionRange(res.selectionStart, res.selectionEnd);
    ta.scrollTop = wasAtBottom ? ta.scrollHeight : prevScroll;
  });
}

/**
 * Shared `onkeydown` handler for Markdown-aware textareas.
 * Handles Tab/Shift+Tab, Ctrl/Cmd+B/I, and DokuWiki-style Enter, Space, Backspace.
 */
export function handleMarkdownTextareaKeydown(
  e: KeyboardEvent,
  readonly: boolean,
  onChange: (next: string) => void,
): void {
  if (readonly || e.isComposing || e.key === 'Process' || e.key === 'Unidentified') return;
  const ta = e.currentTarget as HTMLTextAreaElement;

  if (e.key === 'Tab' && !e.ctrlKey && !e.metaKey && !e.altKey) {
    e.preventDefault();
    const res = handleMarkdownTab(ta.value, ta.selectionStart, ta.selectionEnd, e.shiftKey);
    applyEditToTextarea(ta, res, onChange);
    return;
  }

  const shortcut = markdownShortcutAction(e);
  if (shortcut) {
    e.preventDefault();
    const res = applyMarkdownAction(shortcut, ta.value, ta.selectionStart, ta.selectionEnd);
    applyEditToTextarea(ta, res, onChange);
    return;
  }

  if (e.ctrlKey || e.metaKey || e.altKey || e.shiftKey) return;

  let res: MarkdownEditResult | null = null;
  if (e.key === 'Enter') {
    res = handleMarkdownEnter(ta.value, ta.selectionStart, ta.selectionEnd);
  } else if (e.key === ' ') {
    res = handleMarkdownSpace(ta.value, ta.selectionStart, ta.selectionEnd);
  } else if (e.key === 'Backspace') {
    res = handleMarkdownBackspace(ta.value, ta.selectionStart, ta.selectionEnd);
  }

  if (res) {
    e.preventDefault();
    applyEditToTextarea(ta, res, onChange, e.key === 'Enter');
  }
}

/**
 * Shared `onbeforeinput` fallback for mobile virtual keyboards (e.g. Android
 * Gboard) that report `key === 'Unidentified'` on `keydown` but emit typed
 * `InputEvent.inputType` values (`insertLineBreak`, `insertText`, `deleteContentBackward`).
 */
export function handleMarkdownTextareaBeforeInput(
  e: InputEvent,
  readonly: boolean,
  onChange: (next: string) => void,
): void {
  if (readonly || !e.cancelable || e.isComposing) return;
  const ta = e.currentTarget as HTMLTextAreaElement;

  let res: MarkdownEditResult | null = null;
  let isEnter = false;
  if (e.inputType === 'insertLineBreak' || (e.inputType === 'insertText' && e.data === '\n')) {
    res = handleMarkdownEnter(ta.value, ta.selectionStart, ta.selectionEnd);
    isEnter = true;
  } else if (e.inputType === 'insertText' && e.data === ' ') {
    res = handleMarkdownSpace(ta.value, ta.selectionStart, ta.selectionEnd);
  } else if (e.inputType === 'deleteContentBackward') {
    res = handleMarkdownBackspace(ta.value, ta.selectionStart, ta.selectionEnd);
  }

  if (res) {
    e.preventDefault();
    applyEditToTextarea(ta, res, onChange, isEnter);
  }
}
