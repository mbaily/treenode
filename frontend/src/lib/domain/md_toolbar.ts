/**
 * Pure Markdown formatting transformations for the notes editor toolbar.
 *
 * Every action takes `(text, selStart, selEnd)` and returns the updated text
 * and next selection range so the caller can restore cursor/focus cleanly.
 */

export type MarkdownAction =
  | 'bold'
  | 'italic'
  | 'strike'
  | 'code'
  | 'h1'
  | 'h2'
  | 'h3'
  | 'ul'
  | 'ol'
  | 'task'
  | 'quote'
  | 'link'
  | 'wikilink'
  | 'codeblock'
  | 'table'
  | 'hr'
  | 'indent'
  | 'outdent';

export interface MarkdownEditResult {
  text: string;
  selectionStart: number;
  selectionEnd: number;
}

function clamp(n: number, lo: number, hi: number): number {
  return Math.max(lo, Math.min(hi, n));
}

function countTrailing(s: string, ch: string): number {
  let n = 0;
  for (let i = s.length - 1; i >= 0 && s[i] === ch; i--) n++;
  return n;
}

function countLeading(s: string, ch: string): number {
  let n = 0;
  for (let i = 0; i < s.length && s[i] === ch; i++) n++;
  return n;
}

function toggleStarStyle(
  text: string,
  start: number,
  end: number,
  kind: 'bold' | 'italic',
): MarkdownEditResult {
  const marker = kind === 'bold' ? '**' : '*';
  const mLen = marker.length;
  const before = text.slice(0, start);
  const selected = text.slice(start, end);
  const after = text.slice(end);

  const isWrappedOuter = (lStars: number, rStars: number) =>
    kind === 'bold' ? lStars >= 2 && rStars >= 2 : lStars % 2 === 1 && rStars % 2 === 1;

  // Collapsed cursor: toggle empty marker pair or insert one with cursor inside.
  if (start === end) {
    const lStars = countTrailing(before, '*');
    const rStars = countLeading(after, '*');
    if (isWrappedOuter(lStars, rStars)) {
      return {
        text: before.slice(0, before.length - mLen) + after.slice(mLen),
        selectionStart: start - mLen,
        selectionEnd: start - mLen,
      };
    }
    return {
      text: before + marker + marker + after,
      selectionStart: start + mLen,
      selectionEnd: start + mLen,
    };
  }

  // Selection includes the markers themselves?
  const selLead = countLeading(selected, '*');
  const selTrail = countTrailing(selected, '*');
  if (selLead + selTrail < selected.length && isWrappedOuter(selLead, selTrail)) {
    const inner = selected.slice(mLen, selected.length - mLen);
    return {
      text: before + inner + after,
      selectionStart: start,
      selectionEnd: start + inner.length,
    };
  }

  // Markers sit immediately outside the selection?
  const lStars = countTrailing(before, '*');
  const rStars = countLeading(after, '*');
  if (isWrappedOuter(lStars, rStars)) {
    return {
      text: before.slice(0, before.length - mLen) + selected + after.slice(mLen),
      selectionStart: start - mLen,
      selectionEnd: end - mLen,
    };
  }

  return {
    text: before + marker + selected + marker + after,
    selectionStart: start + mLen,
    selectionEnd: end + mLen,
  };
}

function toggleWrap(
  text: string,
  start: number,
  end: number,
  prefix: string,
  suffix: string,
): MarkdownEditResult {
  const before = text.slice(0, start);
  const selected = text.slice(start, end);
  const after = text.slice(end);
  const pLen = prefix.length;
  const sLen = suffix.length;

  // Avoid confusing fenced ``` with inline `
  const singleTickCollision =
    prefix === '`' &&
    suffix === '`' &&
    (countTrailing(before, '`') >= 3 || countLeading(after, '`') >= 3);

  if (start === end) {
    if (!singleTickCollision && before.endsWith(prefix) && after.startsWith(suffix)) {
      return {
        text: before.slice(0, before.length - pLen) + after.slice(sLen),
        selectionStart: start - pLen,
        selectionEnd: start - pLen,
      };
    }
    return {
      text: before + prefix + suffix + after,
      selectionStart: start + pLen,
      selectionEnd: start + pLen,
    };
  }

  if (
    selected.length >= pLen + sLen &&
    selected.startsWith(prefix) &&
    selected.endsWith(suffix)
  ) {
    const inner = selected.slice(pLen, selected.length - sLen);
    return {
      text: before + inner + after,
      selectionStart: start,
      selectionEnd: start + inner.length,
    };
  }

  if (!singleTickCollision && before.endsWith(prefix) && after.startsWith(suffix)) {
    return {
      text: before.slice(0, before.length - pLen) + selected + after.slice(sLen),
      selectionStart: start - pLen,
      selectionEnd: end - pLen,
    };
  }

  return {
    text: before + prefix + selected + suffix + after,
    selectionStart: start + pLen,
    selectionEnd: end + pLen,
  };
}

interface LineChange {
  line: string;
  /** Column index in original line where prefix edit occurred. */
  col: number;
  /** Characters removed at `col`. */
  removed: number;
  /** Characters inserted at `col`. */
  added: number;
}

function editSelectedLines(
  text: string,
  start: number,
  end: number,
  transform: (lines: string[]) => LineChange[],
): MarkdownEditResult {
  const blockStart = start === 0 ? 0 : text.lastIndexOf('\n', start - 1) + 1;
  // If selection ends right at col 0 of a subsequent line, don't alter that untouched line.
  const effectiveEnd = end > start && text[end - 1] === '\n' ? end - 1 : end;
  const nlAfter = text.indexOf('\n', effectiveEnd);
  const blockEnd = nlAfter === -1 ? text.length : nlAfter;

  const origLines = text.slice(blockStart, blockEnd).split('\n');
  const changes = transform(origLines);

  const origOffsets: number[] = [];
  const newOffsets: number[] = [];
  let origPos = blockStart;
  let newPos = blockStart;
  for (let i = 0; i < origLines.length; i++) {
    origOffsets.push(origPos);
    newOffsets.push(newPos);
    origPos += origLines[i].length + 1;
    newPos += changes[i].line.length + 1;
  }

  const mapOffset = (pos: number): number => {
    if (pos < blockStart) return pos;
    if (pos > blockEnd) return pos + (newPos - origPos);
    // Find the line containing pos
    let idx = origLines.length - 1;
    for (let i = 0; i < origLines.length; i++) {
      const lineEnd = origOffsets[i] + origLines[i].length;
      if (pos <= lineEnd) {
        idx = i;
        break;
      }
    }
    const ch = changes[idx];
    const rel = pos - origOffsets[idx];
    let nextRel: number;
    if (rel < ch.col) {
      nextRel = rel;
    } else if (rel < ch.col + ch.removed) {
      nextRel = ch.col + ch.added;
    } else {
      nextRel = rel + (ch.added - ch.removed);
    }
    return newOffsets[idx] + Math.max(0, nextRel);
  };

  const newBlock = changes.map((c) => c.line).join('\n');
  const nextText = text.slice(0, blockStart) + newBlock + text.slice(blockEnd);

  let nextStart = mapOffset(start);
  let nextEnd: number;
  if (end > start && text[end - 1] === '\n') {
    // Keep the trailing newline included in the selection
    nextEnd = blockStart + newBlock.length + 1;
  } else {
    nextEnd = mapOffset(end);
  }
  if (nextEnd < nextStart) nextEnd = nextStart;

  return {
    text: nextText,
    selectionStart: clamp(nextStart, 0, nextText.length),
    selectionEnd: clamp(nextEnd, 0, nextText.length),
  };
}

function toggleHeading(text: string, start: number, end: number, level: 1 | 2 | 3): MarkdownEditResult {
  const want = `${'#'.repeat(level)} `;
  return editSelectedLines(text, start, end, (lines) => {
    const allMatch = lines.every((l) => l.startsWith(want));
    return lines.map((l) => {
      if (allMatch) {
        return { line: l.slice(want.length), col: 0, removed: want.length, added: 0 };
      }
      const m = /^(#{1,6}\s+)/.exec(l);
      if (m) {
        const rem = m[1].length;
        return { line: want + l.slice(rem), col: 0, removed: rem, added: want.length };
      }
      return { line: want + l, col: 0, removed: 0, added: want.length };
    });
  });
}

const ANY_LIST_RE = /^(\s*)(?:[-*+]\s+\[[ xX]\]\s+|[-*+]\s+|\d+\.\s+)/;

function toggleList(
  text: string,
  start: number,
  end: number,
  kind: 'ul' | 'ol' | 'task',
): MarkdownEditResult {
  return editSelectedLines(text, start, end, (lines) => {
    const matchRe =
      kind === 'ul'
        ? /^(\s*)([-*+]\s+)(?!\[[ xX]\]\s+)/
        : kind === 'task'
          ? /^(\s*)([-*+]\s+\[[ xX]\]\s+)/
          : /^(\s*)(\d+\.\s+)/;
    const allMatch = lines.every((l) => matchRe.test(l));
    return lines.map((l, i) => {
      if (allMatch) {
        const m = matchRe.exec(l)!;
        const col = m[1].length;
        const rem = m[2].length;
        return { line: m[1] + l.slice(col + rem), col, removed: rem, added: 0 };
      }
      const marker = kind === 'ul' ? '- ' : kind === 'task' ? '- [ ] ' : `${i + 1}. `;
      const existing = ANY_LIST_RE.exec(l);
      if (existing) {
        const col = existing[1].length;
        const rem = existing[0].length - col;
        return { line: existing[1] + marker + l.slice(existing[0].length), col, removed: rem, added: marker.length };
      }
      const indent = /^(\s*)/.exec(l)![1];
      return { line: indent + marker + l.slice(indent.length), col: indent.length, removed: 0, added: marker.length };
    });
  });
}

function toggleQuote(text: string, start: number, end: number): MarkdownEditResult {
  return editSelectedLines(text, start, end, (lines) => {
    const allQuoted = lines.every((l) => /^>\s?/.test(l));
    return lines.map((l) => {
      if (allQuoted) {
        const m = /^(>\s?)/.exec(l)!;
        return { line: l.slice(m[1].length), col: 0, removed: m[1].length, added: 0 };
      }
      return { line: '> ' + l, col: 0, removed: 0, added: 2 };
    });
  });
}

function indentLines(text: string, start: number, end: number): MarkdownEditResult {
  return editSelectedLines(text, start, end, (lines) =>
    lines.map((l) => ({ line: '  ' + l, col: 0, removed: 0, added: 2 })),
  );
}

function outdentLines(text: string, start: number, end: number): MarkdownEditResult {
  return editSelectedLines(text, start, end, (lines) =>
    lines.map((l) => {
      if (l.startsWith('  ')) return { line: l.slice(2), col: 0, removed: 2, added: 0 };
      if (l.startsWith('\t') || l.startsWith(' ')) return { line: l.slice(1), col: 0, removed: 1, added: 0 };
      return { line: l, col: 0, removed: 0, added: 0 };
    }),
  );
}

function insertLink(text: string, start: number, end: number): MarkdownEditResult {
  const before = text.slice(0, start);
  const selected = text.slice(start, end);
  const after = text.slice(end);
  if (start === end) {
    return {
      text: `${before}[](url)${after}`,
      selectionStart: start + 1,
      selectionEnd: start + 1,
    };
  }
  const trimmed = selected.trim();
  if (/^https?:\/\/\S+$/i.test(trimmed)) {
    return {
      text: `${before}[](${trimmed})${after}`,
      selectionStart: start + 1,
      selectionEnd: start + 1,
    };
  }
  const inserted = `[${selected}](url)`;
  const urlStart = start + selected.length + 3;
  return {
    text: `${before}${inserted}${after}`,
    selectionStart: urlStart,
    selectionEnd: urlStart + 3,
  };
}

function toggleCodeBlock(text: string, start: number, end: number): MarkdownEditResult {
  const before = text.slice(0, start);
  const selected = text.slice(start, end);
  const after = text.slice(end);

  if (start !== end) {
    const fenced = /^```[^\n]*\n([\s\S]*?)\n```$/.exec(selected);
    if (fenced) {
      const inner = fenced[1];
      return {
        text: before + inner + after,
        selectionStart: start,
        selectionEnd: start + inner.length,
      };
    }
    const lead = start > 0 && text[start - 1] !== '\n' ? '\n' : '';
    const trail = end < text.length && text[end] !== '\n' ? '\n' : '';
    const open = `${lead}\`\`\`\n`;
    const close = `\n\`\`\`${trail}`;
    return {
      text: before + open + selected + close + after,
      selectionStart: start + open.length,
      selectionEnd: start + open.length + selected.length,
    };
  }

  const lead = start > 0 && text[start - 1] !== '\n' ? '\n' : '';
  const trail = end < text.length && text[end] !== '\n' ? '\n' : '';
  const inserted = `${lead}\`\`\`\n\n\`\`\`${trail}`;
  const cursor = start + lead.length + 4;
  return {
    text: before + inserted + after,
    selectionStart: cursor,
    selectionEnd: cursor,
  };
}

function blockLead(text: string, start: number): string {
  if (start === 0) return '';
  if (text[start - 1] === '\n') {
    return start >= 2 && text[start - 2] === '\n' ? '' : '\n';
  }
  return '\n\n';
}

function insertTable(text: string, start: number, end: number): MarkdownEditResult {
  const before = text.slice(0, start);
  const after = text.slice(end);
  const lead = blockLead(text, start);
  const trail = end === text.length ? '' : text[end] === '\n' ? '' : '\n\n';
  const tpl = '| Column 1 | Column 2 |\n| --- | --- |\n| Cell 1 | Cell 2 |';
  const colStart = start + lead.length + 2;
  return {
    text: `${before}${lead}${tpl}${trail}${after}`,
    selectionStart: colStart,
    selectionEnd: colStart + 8,
  };
}

function insertHorizontalRule(text: string, start: number, end: number): MarkdownEditResult {
  const before = text.slice(0, start);
  const after = text.slice(end);
  // Blank line before `---` prevents CommonMark setext H2 heading interpretation.
  const lead = blockLead(text, start);
  const trail = end < text.length && text[end] !== '\n' ? '\n\n' : '\n';
  const inserted = `${lead}---${trail}`;
  const cursor = start + lead.length + 4;
  return {
    text: `${before}${inserted}${after}`,
    selectionStart: cursor,
    selectionEnd: cursor,
  };
}

export function applyMarkdownAction(
  action: MarkdownAction,
  text: string,
  selStart: number,
  selEnd: number,
): MarkdownEditResult {
  const a = clamp(Math.min(selStart, selEnd), 0, text.length);
  const b = clamp(Math.max(selStart, selEnd), 0, text.length);
  switch (action) {
    case 'bold':
      return toggleStarStyle(text, a, b, 'bold');
    case 'italic':
      return toggleStarStyle(text, a, b, 'italic');
    case 'strike':
      return toggleWrap(text, a, b, '~~', '~~');
    case 'code':
      return toggleWrap(text, a, b, '`', '`');
    case 'wikilink':
      return toggleWrap(text, a, b, '[[', ']]');
    case 'h1':
      return toggleHeading(text, a, b, 1);
    case 'h2':
      return toggleHeading(text, a, b, 2);
    case 'h3':
      return toggleHeading(text, a, b, 3);
    case 'ul':
      return toggleList(text, a, b, 'ul');
    case 'ol':
      return toggleList(text, a, b, 'ol');
    case 'task':
      return toggleList(text, a, b, 'task');
    case 'quote':
      return toggleQuote(text, a, b);
    case 'link':
      return insertLink(text, a, b);
    case 'codeblock':
      return toggleCodeBlock(text, a, b);
    case 'table':
      return insertTable(text, a, b);
    case 'hr':
      return insertHorizontalRule(text, a, b);
    case 'indent':
      return indentLines(text, a, b);
    case 'outdent':
      return outdentLines(text, a, b);
  }
}

export function markdownShortcutAction(e: KeyboardEvent): MarkdownAction | null {
  if (!(e.ctrlKey || e.metaKey) || e.altKey || e.shiftKey) return null;
  const k = e.key.toLowerCase();
  if (k === 'b') return 'bold';
  if (k === 'i') return 'italic';
  return null;
}
