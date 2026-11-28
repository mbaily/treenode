<script lang="ts">
  import { flushSync, onDestroy, onMount, tick, untrack } from 'svelte';
  import type { DbController } from '../lib/controller.svelte';
  import * as ops from '../lib/domain/ops';
  import {
    MAX_COLS,
    MAX_ROWS,
    Sheet,
    closeUnmatchedParens,
    cycleRefAtCursor,
    formatCoord,
    formatPointRef,
    formulaExpectsRef,
    indexToCol,
    parseClipboardBlock,
    type CellEval,
  } from '../lib/domain/sheet';
  import GoneView from './GoneView.svelte';

  interface Props {
    ctrl: DbController;
    nodeId: number;
    defId: number;
    onHome: () => void;
    onOpenNode: (id: number) => void;
  }

  let { ctrl, nodeId, defId, onHome, onOpenNode }: Props = $props();

  const DEFAULT_MIN_ROWS = 20;
  const DEFAULT_MIN_COLS = 8;

  // Derived authoritative node, field def, and Sheet model
  let isLive = $derived(ctrl.index.isLive(nodeId));
  let node = $derived(isLive ? ctrl.tables.node.find((n) => n.id === nodeId) ?? null : null);
  let fieldDef = $derived(
    node
      ? ops.nodeFields(ctrl.tables, node.id).find((d) => d.id === defId && d.kind === 'spreadsheet') ?? null
      : null,
  );

  let rawSheetText = $derived.by(() => {
    if (!node || !fieldDef) return '';
    const fv = ctrl.tables.field_value.find((v) => v.node_id === node.id && v.field_def_id === fieldDef.id);
    return fv ? fv.value_text : '';
  });

  let sheet = $derived.by(() => {
    try {
      return rawSheetText ? Sheet.loads(rawSheetText) : Sheet.empty();
    } catch {
      return Sheet.empty();
    }
  });

  let evaluated = $derived<Record<string, CellEval>>(sheet.evaluate());
  let usedBounds = $derived(sheet.usedBounds());
  let path = $derived(
    node
      ? ctrl.index
          .ancestors(node.id)
          .reverse()
          .map((a) => ({ id: a, name: ctrl.index.get(a)!.name }))
      : [],
  );

  // Viewport grid dimensions (grow as user navigates or clicks +10 Rows / +4 Cols)
  let minRows = $state(DEFAULT_MIN_ROWS);
  let minCols = $state(DEFAULT_MIN_COLS);
  let rowsCount = $derived(Math.min(MAX_ROWS, Math.max(minRows, usedBounds[0] + 6)));
  let colsCount = $derived(Math.min(MAX_COLS, Math.max(minCols, usedBounds[1] + 3)));

  // Cursor & selection state
  let curR = $state(0);
  let curC = $state(0);
  let anchor = $state<{ r: number; c: number } | null>(null);
  let selDragging = $state(false);

  // Editing & formula bar state
  let editing = $state(false);
  let directEntry = $state(false);
  let editText = $state('');
  let formulaFocused = $state(false);
  let formulaText = $state('');

  // Point mode (clicking/dragging/arrowing cells while typing a formula)
  let pointMode = $state(false);
  let pointDragging = $state(false);
  let pointR = $state(0);
  let pointC = $state(0);
  let pointAnchor = $state<{ r: number; c: number } | null>(null);
  let pointAbsMode = $state(0);
  let pointSpan = $state<{ start: number; end: number } | null>(null);
  let pointTarget = $state<'inline' | 'formula' | null>(null);
  let pointPre = $state<{ val: string; pos: number } | null>(null);

  // UI chrome state
  let fullscreen = $state(false);
  let importOpen = $state(false);
  let importText = $state('');

  // In-sheet clipboard yank (for relative formula shifting)
  interface YankData {
    srcRow: number;
    srcCol: number;
    block: string[][];
    tsv: string;
  }
  let yank: YankData | null = null;

  // DOM refs
  let wrapEl = $state<HTMLDivElement | null>(null);
  let formulaInputEl = $state<HTMLInputElement | null>(null);
  let inlineInputEl = $state<HTMLInputElement | null>(null);
  let importTextareaEl = $state<HTMLTextAreaElement | null>(null);

  let selBounds = $derived.by((): [number, number, number, number] => {
    if (!anchor) return [curR, curC, curR, curC];
    return [
      Math.min(anchor.r, curR),
      Math.min(anchor.c, curC),
      Math.max(anchor.r, curR),
      Math.max(anchor.c, curC),
    ];
  });

  let isMultiSel = $derived(selBounds[0] !== selBounds[2] || selBounds[1] !== selBounds[3]);

  let pointBounds = $derived.by((): [number, number, number, number] | null => {
    if (!pointMode) return null;
    const anch = pointAnchor ?? { r: pointR, c: pointC };
    return [
      Math.min(pointR, anch.r),
      Math.min(pointC, anch.c),
      Math.max(pointR, anch.r),
      Math.max(pointC, anch.c),
    ];
  });

  let addrText = $derived(
    isMultiSel
      ? `${formatCoord(selBounds[0], selBounds[1])}:${formatCoord(selBounds[2], selBounds[3])}`
      : formatCoord(curR, curC),
  );

  let activeCoord = $derived(formatCoord(curR, curC));
  let activeEval = $derived(evaluated[activeCoord] ?? null);

  let statsText = $derived.by(() => {
    if (pointMode) {
      const anch = pointAnchor;
      const ref = formatPointRef(
        pointR,
        pointC,
        anch ? anch.r : null,
        anch ? anch.c : null,
        pointAbsMode,
      );
      return `Picking ${ref} — drag or Shift+Arrows for range · F4 for $ · Enter to commit`;
    }
    if (isMultiSel) {
      const [r1, c1, r2, c2] = selBounds;
      const st = sheet.selectionStats(evaluated, r1, c1, r2, c2);
      let txt = `Range ${formatCoord(r1, c1)}:${formatCoord(r2, c2)} · ${st.count} non-empty`;
      if (st.num_count > 0 && st.sum !== null && st.avg !== null) {
        txt += ` · sum=${st.sum} · avg=${st.avg}`;
      }
      return txt;
    }
    if (activeEval) {
      return `${activeCoord} = ${activeEval.display}${activeEval.is_formula ? ' (formula)' : ''}`;
    }
    return `${activeCoord} (empty) — type directly or press Enter to edit`;
  });

  // Sync formula bar text when cursor or underlying sheet changes (and user isn't editing)
  $effect(() => {
    const raw = sheet.cells[activeCoord] ?? '';
    untrack(() => {
      if (!editing && !formulaFocused) {
        formulaText = raw;
      }
    });
  });

  // Keep body fullscreen class in sync
  $effect(() => {
    document.body.classList.toggle('tn-sheet-fullscreen', fullscreen);
  });

  // Reset cursor bounds if grid shrinks (unlikely) or switching sheets
  let lastSheetKey = '';
  $effect(() => {
    const key = `${nodeId}:${defId}`;
    untrack(() => {
      if (lastSheetKey !== key) {
        lastSheetKey = key;
        curR = 0;
        curC = 0;
        anchor = null;
        editing = false;
        directEntry = false;
        exitPoint(false);
        minRows = DEFAULT_MIN_ROWS;
        minCols = DEFAULT_MIN_COLS;
        importOpen = false;
        importText = '';
      }
    });
  });

  // ---- Persistence via DbController -----------------------------------------

  async function commitSheet(next: Sheet, label: string, toastMsg = ''): Promise<boolean> {
    if (!node || !fieldDef || ctrl.readonly) return false;
    const prevJson = sheet.dumps();
    const nextJson = next.dumps();
    if (nextJson === prevJson) return true; // no-op: do not pollute undo stack
    const nid = node.id;
    const did = fieldDef.id;
    const ok = await ctrl.mutate(
      label,
      (ctx) => {
        ops.updateSheet(ctx, nid, did, nextJson);
        return {
          result: true,
          syncType: 'sheet.update',
          payload: { node_id: nid, def_id: did, sheet_json: nextJson, label },
        };
      },
      toastMsg,
    );
    return Boolean(ok);
  }

  // ---- Navigation -----------------------------------------------------------

  function scrollCellIntoView(r: number, c: number) {
    const td = wrapEl?.querySelector(`td[data-r="${r}"][data-c="${c}"]`) as HTMLElement | null;
    td?.scrollIntoView({ block: 'nearest', inline: 'nearest' });
  }

  function moveTo(r: number, c: number, extend = false) {
    if (extend) {
      if (!anchor) anchor = { r: curR, c: curC };
    } else {
      anchor = null;
    }
    if (r >= rowsCount && rowsCount < MAX_ROWS) {
      minRows = Math.min(MAX_ROWS, r + 1);
    }
    if (c >= colsCount && colsCount < MAX_COLS) {
      minCols = Math.min(MAX_COLS, c + 1);
    }
    curR = Math.max(0, Math.min(Math.max(rowsCount, r + 1) - 1, r));
    curC = Math.max(0, Math.min(Math.max(colsCount, c + 1) - 1, c));
    void tick().then(() => scrollCellIntoView(curR, curC));
  }

  // ---- Point Mode -----------------------------------------------------------

  function activePointInputEl(): HTMLInputElement | null {
    if (pointTarget === 'inline') return inlineInputEl;
    if (pointTarget === 'formula') return formulaInputEl;
    return null;
  }

  function syncInputValue(target: 'inline' | 'formula', val: string, pos?: number) {
    formulaText = val;
    if (editing) editText = val;
    const el = target === 'inline' ? inlineInputEl : formulaInputEl;
    if (el) {
      el.value = val;
      if (pos !== undefined) el.setSelectionRange(pos, pos);
    }
  }

  function applyPointRef() {
    if (!pointMode || !pointTarget || !pointSpan) return;
    const anch = pointAnchor;
    const ref = formatPointRef(
      pointR,
      pointC,
      anch ? anch.r : null,
      anch ? anch.c : null,
      pointAbsMode,
    );
    const curVal = pointTarget === 'inline' ? editText : formulaText;
    const nextVal = curVal.slice(0, pointSpan.start) + ref + curVal.slice(pointSpan.end);
    const newEnd = pointSpan.start + ref.length;
    pointSpan = { start: pointSpan.start, end: newEnd };
    syncInputValue(pointTarget, nextVal, newEnd);
    void tick().then(() => scrollCellIntoView(pointR, pointC));
  }

  function enterPoint(target: 'inline' | 'formula', r: number, c: number, keepAnchor: boolean) {
    const el = target === 'inline' ? inlineInputEl : formulaInputEl;
    const curVal = el ? el.value : target === 'inline' ? editText : formulaText;
    const pos = el?.selectionStart ?? curVal.length;
    pointTarget = target;
    pointPre = { val: curVal, pos };
    pointR = Math.max(0, Math.min(rowsCount - 1, r));
    pointC = Math.max(0, Math.min(colsCount - 1, c));
    pointAnchor = keepAnchor ? { r: pointR, c: pointC } : null;
    pointAbsMode = 0;
    pointSpan = { start: pos, end: pos };
    pointMode = true;
    applyPointRef();
  }

  function exitPoint(restore: boolean) {
    if (!pointMode) return;
    const tgt = pointTarget;
    const pre = pointPre;
    pointMode = false;
    pointDragging = false;
    pointAnchor = null;
    pointSpan = null;
    pointTarget = null;
    pointPre = null;
    if (restore && tgt && pre) {
      syncInputValue(tgt, pre.val, pre.pos);
    }
  }

  function currentFormulaTarget(): 'inline' | 'formula' | null {
    if (editing && inlineInputEl && editText.startsWith('=')) return 'inline';
    if (document.activeElement === formulaInputEl && formulaText.startsWith('=')) return 'formula';
    return null;
  }

  function handleFormulaPointKeydown(target: 'inline' | 'formula', ev: KeyboardEvent): boolean {
    const el = target === 'inline' ? inlineInputEl : formulaInputEl;
    const val = el ? el.value : target === 'inline' ? editText : formulaText;
    if (!val.startsWith('=')) return false;
    const pos = el?.selectionStart ?? val.length;

    if (ev.key === 'F4') {
      ev.preventDefault();
      ev.stopPropagation();
      if (pointMode && pointTarget === target) {
        pointAbsMode = (pointAbsMode + 1) % 4;
        applyPointRef();
      } else {
        const res = cycleRefAtCursor(val, pos);
        if (res) syncInputValue(target, res[0], res[1]);
      }
      return true;
    }

    const arrowMap: Record<string, [number, number]> = {
      ArrowUp: [-1, 0],
      ArrowDown: [1, 0],
      ArrowLeft: [0, -1],
      ArrowRight: [0, 1],
    };
    if (ev.key in arrowMap) {
      const [dr, dc] = arrowMap[ev.key];
      if (pointMode && pointTarget === target) {
        ev.preventDefault();
        ev.stopPropagation();
        if (ev.shiftKey) {
          if (!pointAnchor) pointAnchor = { r: pointR, c: pointC };
        } else {
          pointAnchor = null;
        }
        if (ev.ctrlKey || ev.metaKey) {
          const [jr, jc] = sheet.jumpEdge(pointR, pointC, dr, dc);
          pointR = jr;
          pointC = jc;
        } else {
          pointR = Math.max(0, Math.min(rowsCount - 1, pointR + dr));
          pointC = Math.max(0, Math.min(colsCount - 1, pointC + dc));
        }
        applyPointRef();
        return true;
      }
      if (formulaExpectsRef(val, pos)) {
        ev.preventDefault();
        ev.stopPropagation();
        if (ev.ctrlKey || ev.metaKey) {
          const [jr, jc] = sheet.jumpEdge(curR, curC, dr, dc);
          enterPoint(target, jr, jc, false);
        } else {
          enterPoint(target, curR + dr, curC + dc, false);
        }
        return true;
      }
      return false;
    }

    if (pointMode && pointTarget === target) {
      if (ev.key === 'Escape') {
        ev.preventDefault();
        ev.stopPropagation();
        exitPoint(true);
        return true;
      }
      if (ev.key === 'Shift' || ev.key === 'Control' || ev.key === 'Meta' || ev.key === 'Alt') {
        return false;
      }
      if (ev.key !== 'Enter' && ev.key !== 'Tab') {
        exitPoint(false);
      }
    }
    return false;
  }

  // ---- Inline Editing -------------------------------------------------------

  function beginEdit(initial?: string) {
    if (ctrl.readonly || editing) return;
    const startVal = initial !== undefined ? initial : sheet.cells[activeCoord] ?? '';
    flushSync(() => {
      editing = true;
      directEntry = initial !== undefined;
      anchor = null;
      editText = startVal;
      formulaText = startVal;
    });
    if (inlineInputEl) {
      inlineInputEl.focus();
      inlineInputEl.setSelectionRange(startVal.length, startVal.length);
    }
  }

  async function finishEdit(commit: boolean, dR: number, dC: number, keepFocus = false) {
    if (!editing) return;
    exitPoint(false);
    let val = editText;
    if (commit) val = closeUnmatchedParens(val);
    const r = curR;
    const c = curC;
    const coord = formatCoord(r, c);
    editing = false;
    directEntry = false;
    const old = sheet.cells[coord] ?? '';
    const nextSheet = commit && val !== old ? sheet.setCell(r, c, val) : null;
    if (dR || dC) moveTo(r + dR, c + dC, false);
    if (!keepFocus) wrapEl?.focus({ preventScroll: true });
    if (nextSheet) {
      await commitSheet(nextSheet, `Set ${coord}`);
    }
  }

  async function handleInlineKeydown(ev: KeyboardEvent) {
    if (handleFormulaPointKeydown('inline', ev)) return;
    if (ev.key === 'F2') {
      ev.preventDefault();
      directEntry = false;
      return;
    }
    if (ev.key === 'Enter') {
      ev.preventDefault();
      ev.stopPropagation();
      await finishEdit(true, 1, 0);
    } else if (ev.key === 'Tab') {
      ev.preventDefault();
      ev.stopPropagation();
      await finishEdit(true, 0, ev.shiftKey ? -1 : 1);
    } else if (ev.key === 'Escape') {
      ev.preventDefault();
      ev.stopPropagation();
      await finishEdit(false, 0, 0);
    } else if (!ev.shiftKey && !ev.ctrlKey && !ev.metaKey && !ev.altKey) {
      if (ev.key === 'ArrowUp') {
        ev.preventDefault();
        ev.stopPropagation();
        await finishEdit(true, -1, 0);
      } else if (ev.key === 'ArrowDown') {
        ev.preventDefault();
        ev.stopPropagation();
        await finishEdit(true, 1, 0);
      } else if (directEntry && !editText.startsWith('=')) {
        if (ev.key === 'ArrowLeft') {
          ev.preventDefault();
          ev.stopPropagation();
          await finishEdit(true, 0, -1);
        } else if (ev.key === 'ArrowRight') {
          ev.preventDefault();
          ev.stopPropagation();
          await finishEdit(true, 0, 1);
        }
      }
    }
  }

  function handleInlineBlur() {
    setTimeout(() => {
      if (
        editing &&
        !pointDragging &&
        document.activeElement !== formulaInputEl &&
        document.activeElement !== inlineInputEl
      ) {
        void finishEdit(true, 0, 0, true);
      }
    }, 10);
  }

  // ---- Formula Bar Handlers -------------------------------------------------

  async function handleFormulaKeydown(e: KeyboardEvent) {
    if (ctrl.readonly) return;
    if (handleFormulaPointKeydown('formula', e)) return;
    if (e.key === 'Enter') {
      e.preventDefault();
      exitPoint(false);
      if (editing) {
        await finishEdit(true, 1, 0);
        return;
      }
      formulaFocused = false;
      const r = curR;
      const c = curC;
      const val = closeUnmatchedParens(formulaText);
      const coord = formatCoord(r, c);
      const nextSheet = sheet.setCell(r, c, val);
      moveTo(r + 1, c, false);
      wrapEl?.focus({ preventScroll: true });
      await commitSheet(nextSheet, `Set ${coord}`);
    } else if (e.key === 'Tab') {
      e.preventDefault();
      exitPoint(false);
      if (editing) {
        await finishEdit(true, 0, e.shiftKey ? -1 : 1);
        return;
      }
      formulaFocused = false;
      const r = curR;
      const c = curC;
      const val = closeUnmatchedParens(formulaText);
      const coord = formatCoord(r, c);
      const nextSheet = sheet.setCell(r, c, val);
      moveTo(r, c + (e.shiftKey ? -1 : 1), false);
      wrapEl?.focus({ preventScroll: true });
      await commitSheet(nextSheet, `Set ${coord}`);
    } else if (
      !e.shiftKey &&
      !e.ctrlKey &&
      !e.metaKey &&
      !e.altKey &&
      (e.key === 'ArrowUp' || e.key === 'ArrowDown')
    ) {
      e.preventDefault();
      const dR = e.key === 'ArrowUp' ? -1 : 1;
      exitPoint(false);
      if (editing) {
        await finishEdit(true, dR, 0);
        return;
      }
      formulaFocused = false;
      const r = curR;
      const c = curC;
      const val = closeUnmatchedParens(formulaText);
      const coord = formatCoord(r, c);
      const nextSheet = sheet.setCell(r, c, val);
      moveTo(r + dR, c, false);
      wrapEl?.focus({ preventScroll: true });
      await commitSheet(nextSheet, `Set ${coord}`);
    } else if (e.key === 'Escape') {
      e.preventDefault();
      exitPoint(false);
      if (editing) {
        await finishEdit(false, 0, 0);
        return;
      }
      formulaFocused = false;
      formulaText = sheet.cells[activeCoord] ?? '';
      wrapEl?.focus({ preventScroll: true });
    }
  }

  // ---- Grid Mouse Handlers --------------------------------------------------

  function handleCellMouseDown(r: number, c: number, e: MouseEvent) {
    if (editing && inlineInputEl && e.target === inlineInputEl) return;
    const fTarget = currentFormulaTarget();
    if (fTarget) {
      const el = fTarget === 'inline' ? inlineInputEl : formulaInputEl;
      const val = fTarget === 'inline' ? editText : formulaText;
      const pos = el?.selectionStart ?? val.length;
      if (pointMode || formulaExpectsRef(val, pos)) {
        e.preventDefault();
        if (e.shiftKey && pointMode && pointTarget === fTarget) {
          if (!pointAnchor) pointAnchor = { r: pointR, c: pointC };
          pointR = r;
          pointC = c;
          applyPointRef();
        } else if (pointMode && pointTarget === fTarget) {
          pointAnchor = { r, c };
          pointR = r;
          pointC = c;
          pointDragging = true;
          applyPointRef();
        } else {
          enterPoint(fTarget, r, c, true);
          pointDragging = true;
        }
        return;
      }
    }
    if (editing) {
      void finishEdit(true, 0, 0, true).then(() => {
        moveTo(r, c, e.shiftKey);
        wrapEl?.focus({ preventScroll: true });
      });
      return;
    }
    if (e.button === 0 && !e.shiftKey) {
      moveTo(r, c, false);
      anchor = { r, c };
      selDragging = true;
    } else {
      moveTo(r, c, e.shiftKey);
    }
    wrapEl?.focus({ preventScroll: true });
  }

  function handleCellMouseOver(r: number, c: number) {
    if (pointDragging && pointMode) {
      if (r !== pointR || c !== pointC) {
        pointR = r;
        pointC = c;
        applyPointRef();
      }
      return;
    }
    if (selDragging && !editing) {
      if (r !== curR || c !== curC) {
        curR = r;
        curC = c;
      }
    }
  }

  function handleCellDblClick(r: number, c: number) {
    if (ctrl.readonly) return;
    moveTo(r, c, false);
    beginEdit();
  }

  function handleColHeaderMouseDown(c: number) {
    if (editing) void finishEdit(true, 0, 0, true);
    moveTo(curR, c, false);
    wrapEl?.focus({ preventScroll: true });
  }

  function handleRowHeaderMouseDown(r: number) {
    if (editing) void finishEdit(true, 0, 0, true);
    moveTo(r, curC, false);
    wrapEl?.focus({ preventScroll: true });
  }

  // ---- Grid Keyboard & Clipboard Handlers -----------------------------------

  async function handleGridKeydown(e: KeyboardEvent) {
    if (editing) return;
    const mod = e.ctrlKey || e.metaKey;

    if (mod && e.key.toLowerCase() === 'c') {
      e.preventDefault();
      const [r1, c1, r2, c2] = selBounds;
      const block = sheet.copyRange(r1, c1, r2, c2);
      const tsvRows: string[] = [];
      for (let r = r1; r <= r2; r++) {
        const disp: string[] = [];
        for (let c = c1; c <= c2; c++) {
          const ce = evaluated[formatCoord(r, c)];
          disp.push(ce ? ce.display : '');
        }
        tsvRows.push(disp.join('\t'));
      }
      const tsvStr = tsvRows.join('\n');
      yank = { srcRow: r1, srcCol: c1, block, tsv: tsvStr };
      if (navigator.clipboard && navigator.clipboard.writeText) {
        navigator.clipboard.writeText(tsvStr).catch(() => {});
      }
      const rangeLabel =
        r1 !== r2 || c1 !== c2 ? `${formatCoord(r1, c1)}:${formatCoord(r2, c2)}` : formatCoord(r1, c1);
      ctrl.showToast(`copied ${rangeLabel}`);
      return;
    }

    if (mod && e.key.toLowerCase() === 'v' && !ctrl.readonly) {
      // Allow native paste event to fire so external clipboard text always wins
      return;
    }

    if (mod && e.key.toLowerCase() === 'z' && !e.shiftKey) {
      if (ctrl.readonly) return;
      e.preventDefault();
      await ctrl.undo();
      return;
    }

    if ((mod && e.key.toLowerCase() === 'y') || (mod && e.shiftKey && e.key.toLowerCase() === 'z')) {
      if (ctrl.readonly) return;
      e.preventDefault();
      await ctrl.redo();
      return;
    }

    if (mod && e.key.toLowerCase() === 'd' && !ctrl.readonly) {
      const [r1, c1, r2, c2] = selBounds;
      if (r2 > r1) {
        e.preventDefault();
        const topRow: string[] = [];
        for (let c = c1; c <= c2; c++) topRow.push(sheet.getRaw(r1, c));
        const next = sheet.pasteBlock(r1 + 1, c1, [topRow], {
          srcOrigin: [r1, c1],
          destEnd: [r2, c2],
        });
        await commitSheet(next, 'Fill down');
        wrapEl?.focus({ preventScroll: true });
      }
      return;
    }

    if (e.key === 'ArrowUp') {
      e.preventDefault();
      if (mod) {
        const [jr, jc] = sheet.jumpEdge(curR, curC, -1, 0);
        moveTo(jr, jc, e.shiftKey);
      } else {
        moveTo(curR - 1, curC, e.shiftKey);
      }
      return;
    }
    if (e.key === 'ArrowDown') {
      e.preventDefault();
      if (mod) {
        const [jr, jc] = sheet.jumpEdge(curR, curC, 1, 0);
        moveTo(jr, jc, e.shiftKey);
      } else {
        moveTo(curR + 1, curC, e.shiftKey);
      }
      return;
    }
    if (e.key === 'ArrowLeft') {
      e.preventDefault();
      if (mod) {
        const [jr, jc] = sheet.jumpEdge(curR, curC, 0, -1);
        moveTo(jr, jc, e.shiftKey);
      } else {
        moveTo(curR, curC - 1, e.shiftKey);
      }
      return;
    }
    if (e.key === 'ArrowRight') {
      e.preventDefault();
      if (mod) {
        const [jr, jc] = sheet.jumpEdge(curR, curC, 0, 1);
        moveTo(jr, jc, e.shiftKey);
      } else {
        moveTo(curR, curC + 1, e.shiftKey);
      }
      return;
    }
    if (e.key === 'Tab') {
      e.preventDefault();
      moveTo(curR, curC + (e.shiftKey ? -1 : 1), false);
      return;
    }
    if (e.key === 'Escape') {
      if (anchor) {
        anchor = null;
      } else if (fullscreen) {
        fullscreen = false;
        wrapEl?.focus({ preventScroll: true });
      }
      return;
    }
    if (ctrl.readonly) return;
    if (e.key === 'Enter' || e.key === 'F2') {
      e.preventDefault();
      beginEdit();
      return;
    }
    if (e.key === 'Delete' || e.key === 'Backspace') {
      e.preventDefault();
      const [r1, c1, r2, c2] = selBounds;
      anchor = null;
      const next = sheet.clearRange(r1, c1, r2, c2);
      await commitSheet(next, 'Clear cells');
      wrapEl?.focus({ preventScroll: true });
      return;
    }
    if (!mod && !e.altKey && e.key.length === 1) {
      e.preventDefault();
      beginEdit(e.key);
    }
  }

  async function handleGridPaste(e: ClipboardEvent) {
    if (editing || ctrl.readonly) return;
    const txt = e.clipboardData?.getData('text') ?? '';
    const norm = txt.replace(/\r\n/g, '\n').replace(/\r/g, '\n').replace(/\n$/, '');
    const [r1, c1, r2, c2] = selBounds;
    e.preventDefault();
    if (yank && (norm === '' || norm === yank.tsv)) {
      const next = sheet.pasteBlock(r1, c1, yank.block, {
        srcOrigin: [yank.srcRow, yank.srcCol],
        destEnd: [r2, c2],
      });
      await commitSheet(next, 'Paste cells');
      wrapEl?.focus({ preventScroll: true });
      return;
    }
    const block = parseClipboardBlock(txt);
    if (block.length === 0) return;
    const next = sheet.pasteBlock(r1, c1, block, { destEnd: [r2, c2] });
    await commitSheet(next, 'Paste cells');
    wrapEl?.focus({ preventScroll: true });
  }

  // ---- Toolbar Actions ------------------------------------------------------

  async function handleFormulaSave() {
    if (editing) {
      await finishEdit(true, 0, 0, false);
      return;
    }
    exitPoint(false);
    formulaFocused = false;
    const coord = formatCoord(curR, curC);
    await commitSheet(sheet.setCell(curR, curC, closeUnmatchedParens(formulaText)), `Set ${coord}`);
    wrapEl?.focus({ preventScroll: true });
  }

  async function handleRowInsert(above = false) {
    if (editing) await finishEdit(true, 0, 0, true);
    const at = above ? curR : curR + 1;
    const next = sheet.insertRow(at);
    await commitSheet(next, `Insert row ${at + 1}`);
    moveTo(at, curC, false);
    wrapEl?.focus({ preventScroll: true });
  }

  async function handleRowDelete() {
    if (editing) await finishEdit(true, 0, 0, true);
    const next = sheet.deleteRow(curR);
    await commitSheet(next, `Delete row ${curR + 1}`);
    wrapEl?.focus({ preventScroll: true });
  }

  async function handleColInsert(left = false) {
    if (editing) await finishEdit(true, 0, 0, true);
    const at = left ? curC : curC + 1;
    const next = sheet.insertCol(at);
    await commitSheet(next, `Insert column ${indexToCol(at)}`);
    moveTo(curR, at, false);
    wrapEl?.focus({ preventScroll: true });
  }

  async function handleColDelete() {
    if (editing) await finishEdit(true, 0, 0, true);
    const next = sheet.deleteCol(curC);
    await commitSheet(next, `Delete column ${indexToCol(curC)}`);
    wrapEl?.focus({ preventScroll: true });
  }

  async function handleColWidthDelta(delta: number) {
    if (editing) await finishEdit(true, 0, 0, true);
    const curW = sheet.colWidth(curC);
    const next = sheet.setColWidth(curC, curW + delta);
    await commitSheet(next, `Resize column ${indexToCol(curC)}`);
    wrapEl?.focus({ preventScroll: true });
  }

  async function handleColAutoFit() {
    if (editing) await finishEdit(true, 0, 0, true);
    let maxLen = indexToCol(curC).length;
    for (let r = 0; r < rowsCount; r++) {
      const ce = evaluated[formatCoord(r, curC)];
      if (ce && ce.display.length > maxLen) maxLen = ce.display.length;
    }
    const targetW = Math.max(4, Math.min(60, maxLen + 2));
    const next = sheet.setColWidth(curC, targetW);
    await commitSheet(next, `Auto-fit column ${indexToCol(curC)}`);
    wrapEl?.focus({ preventScroll: true });
  }

  function colWidthStyle(c: number): string | undefined {
    const colKey = indexToCol(c);
    const w = sheet.colWidths[colKey];
    if (w === undefined) return undefined;
    return `min-width: ${w + 2}ch; width: ${w + 2}ch; max-width: ${w + 2}ch;`;
  }

  function handleMoreRows() {
    minRows = Math.min(MAX_ROWS, rowsCount + 10);
    wrapEl?.focus({ preventScroll: true });
  }

  function handleMoreCols() {
    minCols = Math.min(MAX_COLS, colsCount + 4);
    wrapEl?.focus({ preventScroll: true });
  }

  function handleToggleImport() {
    importOpen = !importOpen;
    if (importOpen) {
      void tick().then(() => importTextareaEl?.focus());
    }
  }

  async function handleImportApply() {
    const next = Sheet.fromCsv(importText);
    const ok = await commitSheet(next, 'Import CSV', `imported CSV (${next.summary()})`);
    if (ok) {
      importOpen = false;
      importText = '';
      moveTo(0, 0, false);
      wrapEl?.focus({ preventScroll: true });
    }
  }

  function handleExportCsv(e: MouseEvent, rawFormulas = false) {
    e.preventDefault();
    const csv = sheet.toCsv(!rawFormulas);
    const slug = `${node?.name ?? 'sheet'}_${fieldDef?.name ?? 'data'}`.replace(/[^A-Za-z0-9._-]+/g, '_');
    const blob = new Blob([csv], { type: 'text/csv;charset=utf-8' });
    const url = URL.createObjectURL(blob);
    const a = document.createElement('a');
    a.href = url;
    a.download = `${slug}${rawFormulas ? '_formulas' : ''}.csv`;
    a.click();
    setTimeout(() => URL.revokeObjectURL(url), 1000);
  }

  function handleToggleFullscreen() {
    fullscreen = !fullscreen;
    wrapEl?.focus({ preventScroll: true });
  }

  async function handleUndo() {
    cancelTransientUI();
    await ctrl.undo();
  }

  async function handleRedo() {
    cancelTransientUI();
    await ctrl.redo();
  }

  function cancelTransientUI() {
    if (editing) {
      exitPoint(false);
      editing = false;
      directEntry = false;
    }
    formulaFocused = false;
    if (importOpen) importOpen = false;
  }

  // ---- Global Listeners -----------------------------------------------------

  function handleDocMouseUp() {
    if (pointDragging) pointDragging = false;
    if (selDragging) {
      selDragging = false;
      if (anchor && anchor.r === curR && anchor.c === curC) anchor = null;
    }
  }

  function handleDocMouseDownCapture(e: MouseEvent) {
    const target = e.target as HTMLElement | null;
    const undoBtn = target?.closest(
      "[aria-label='Undo'], [aria-label='Redo'], [data-sheet-undo], [data-sheet-redo]",
    );
    if (undoBtn) {
      cancelTransientUI();
    }
  }

  onMount(() => {
    document.addEventListener('mouseup', handleDocMouseUp);
    document.addEventListener('mousedown', handleDocMouseDownCapture, true);
  });

  onDestroy(() => {
    document.removeEventListener('mouseup', handleDocMouseUp);
    document.removeEventListener('mousedown', handleDocMouseDownCapture, true);
    document.body.classList.remove('tn-sheet-fullscreen');
  });

  function isCellInSelection(r: number, c: number): boolean {
    if (!isMultiSel) return false;
    const [r1, c1, r2, c2] = selBounds;
    return r >= r1 && r <= r2 && c >= c1 && c <= c2;
  }

  function isCellInPointRange(r: number, c: number): boolean {
    if (!pointBounds) return false;
    const [r1, c1, r2, c2] = pointBounds;
    return r >= r1 && r <= r2 && c >= c1 && c <= c2;
  }

  // Keep helper reference used so unused-check stays quiet
  void activePointInputEl;
</script>

{#if !node}
  <GoneView message="This node is no longer in the tree." {onHome} />
{:else if !fieldDef}
  <div class="flex flex-col gap-3 max-w-lg">
    <p class="opacity-70">This spreadsheet is no longer on this node.</p>
    <div class="flex gap-2">
      <button type="button" class="btn btn-sm btn-primary" onclick={() => onOpenNode(node!.id)}>
        Back to node details
      </button>
      <button type="button" class="btn btn-sm btn-ghost" onclick={onHome}>Back to tree</button>
    </div>
  </div>
{:else}
  <div
    id="tn-sheet-app"
    class="flex flex-col gap-3"
    data-nid={node.id}
    data-did={fieldDef.id}
    data-readonly={ctrl.readonly ? '1' : '0'}
  >
    <div class="flex flex-wrap items-center justify-between gap-2">
      <div class="text-sm breadcrumbs py-0">
        <ul>
          <li>
            <a
              href="home"
              class="opacity-70"
              onclick={(e) => {
                e.preventDefault();
                onHome();
              }}>Tree</a
            >
          </li>
          {#each path as p (p.id)}
            <li>
              <a
                href="node/{p.id}"
                onclick={(e) => {
                  e.preventDefault();
                  onOpenNode(p.id);
                }}>{p.name}</a
              >
            </li>
          {/each}
          <li>
            <a
              href="node/{node.id}"
              onclick={(e) => {
                e.preventDefault();
                onOpenNode(node!.id);
              }}>{node.name}</a
            >
          </li>
          <li class="font-bold">{fieldDef.name}</li>
        </ul>
      </div>

      <div class="flex flex-wrap items-center gap-1">
        <span class="text-xs opacity-60 mr-2" data-sheet-summary>{sheet.summary()}</span>
        {#if !ctrl.readonly}
          <div class="join tn-fs-only">
            <button type="button" class="btn btn-xs join-item" data-sheet-undo onclick={handleUndo} title="Undo (Ctrl+Z)">↶ Undo</button>
            <button type="button" class="btn btn-xs join-item" data-sheet-redo onclick={handleRedo} title="Redo (Ctrl+Y)">↷ Redo</button>
          </div>
          <div class="join">
            <button type="button" class="btn btn-xs join-item" data-sheet-act="row-ins-above" onclick={() => handleRowInsert(true)} title="Insert row above active cell">+ Row ↑</button>
            <button type="button" class="btn btn-xs join-item" data-sheet-act="row-ins" onclick={() => handleRowInsert(false)} title="Insert row below active cell">+ Row</button>
            <button type="button" class="btn btn-xs join-item" data-sheet-act="row-del" onclick={handleRowDelete} title="Delete active row">− Row</button>
          </div>
          <div class="join">
            <button type="button" class="btn btn-xs join-item" data-sheet-act="col-ins-left" onclick={() => handleColInsert(true)} title="Insert column left of active cell">+ Col ←</button>
            <button type="button" class="btn btn-xs join-item" data-sheet-act="col-ins" onclick={() => handleColInsert(false)} title="Insert column right of active cell">+ Col</button>
            <button type="button" class="btn btn-xs join-item" data-sheet-act="col-del" onclick={handleColDelete} title="Delete active column">− Col</button>
          </div>
          <div class="join">
            <button type="button" class="btn btn-xs join-item" data-sheet-act="col-narrow" onclick={() => handleColWidthDelta(-3)} title="Narrow active column">−W</button>
            <button type="button" class="btn btn-xs join-item" data-sheet-act="col-autofit" onclick={handleColAutoFit} title="Auto-fit active column width">Fit</button>
            <button type="button" class="btn btn-xs join-item" data-sheet-act="col-widen" onclick={() => handleColWidthDelta(3)} title="Widen active column">+W</button>
          </div>
          <button type="button" class="btn btn-xs btn-ghost" data-sheet-act="more-rows" onclick={handleMoreRows} title="Show 10 more rows">+10 Rows</button>
          <button type="button" class="btn btn-xs btn-ghost" data-sheet-act="more-cols" onclick={handleMoreCols} title="Show 4 more columns">+4 Cols</button>
          <button type="button" class="btn btn-xs btn-ghost" data-sheet-act="import-toggle" onclick={handleToggleImport}>Import CSV</button>
        {/if}
        <a
          class="btn btn-xs btn-ghost"
          href="node/{node.id}/sheet/{fieldDef.id}/csv"
          download
          onclick={(e) => handleExportCsv(e, false)}>Export CSV</a
        >
        <a
          class="btn btn-xs btn-ghost"
          href="node/{node.id}/sheet/{fieldDef.id}/csv?raw=1"
          download
          title="Export CSV with raw formulas instead of evaluated values"
          onclick={(e) => handleExportCsv(e, true)}>CSV (fx)</a
        >
        <button
          type="button"
          class="btn btn-xs btn-ghost"
          data-sheet-act="fullscreen"
          aria-pressed={fullscreen ? 'true' : 'false'}
          onclick={handleToggleFullscreen}
          title="Toggle full screen (Esc to exit)">{fullscreen ? '✕ Exit full screen' : '⛶ Full screen'}</button
        >
        <a
          class="btn btn-xs btn-outline"
          href="node/{node.id}"
          onclick={(e) => {
            e.preventDefault();
            onOpenNode(node!.id);
          }}>← Details</a
        >
      </div>
    </div>

    {#if !ctrl.readonly}
      <div
        class="border border-neutral-800 rounded p-3 bg-neutral-950 flex flex-col gap-2"
        class:hidden={!importOpen}
        data-sheet-import-box
      >
        <div class="text-xs opacity-70">Paste CSV text (replaces the sheet as one undoable step):</div>
        <textarea
          bind:this={importTextareaEl}
          bind:value={importText}
          class="textarea textarea-sm textarea-bordered bg-black font-mono text-xs"
          rows="4"
          data-sheet-import-text
          placeholder={'Item,Cost\nHosting,12.50\nTotal,=SUM(B2:B2)'}
        ></textarea>
        <div class="flex gap-2">
          <button type="button" class="btn btn-xs btn-primary" data-sheet-act="import-apply" onclick={handleImportApply}>Import</button>
          <button type="button" class="btn btn-xs btn-ghost" data-sheet-act="import-toggle" onclick={handleToggleImport}>Cancel</button>
        </div>
      </div>
    {/if}

    <div class="flex items-center gap-2 bg-neutral-950 border border-neutral-800 rounded px-2 py-1.5">
      <span class="badge badge-primary font-mono font-bold min-w-[3.5rem]" data-sheet-addr>{addrText}</span>
      <span class="text-xs opacity-50 font-mono select-none">fx</span>
      <input
        bind:this={formulaInputEl}
        bind:value={formulaText}
        type="text"
        class="input input-xs input-bordered bg-black font-mono flex-1"
        data-sheet-formula
        aria-label="formula"
        placeholder="Enter value or formula (e.g. =SUM(A1:A5))"
        readonly={ctrl.readonly}
        onfocus={() => {
          if (!ctrl.readonly) formulaFocused = true;
        }}
        onblur={() => {
          if (!editing && !pointDragging) {
            exitPoint(false);
            formulaFocused = false;
          }
        }}
        oninput={() => {
          if (editing) editText = formulaText;
        }}
        onkeydown={handleFormulaKeydown}
      />
      <span
        class="text-xs font-mono opacity-80 px-1"
        class:hidden={!(activeEval && activeEval.is_formula)}
        class:text-error={Boolean(activeEval && activeEval.is_error)}
        class:text-success={Boolean(activeEval && activeEval.is_formula && !activeEval.is_error)}
        data-sheet-preview
      >
        {#if activeEval && activeEval.is_formula}→ {activeEval.display}{/if}
      </span>
      {#if !ctrl.readonly}
        <button type="button" class="btn btn-xs btn-primary" data-sheet-act="formula-save" onclick={handleFormulaSave}>Set</button>
      {/if}
    </div>

    <!-- svelte-ignore a11y_no_noninteractive_tabindex, a11y_no_noninteractive_element_interactions -->
    <div
      bind:this={wrapEl}
      class="tn-sheet-wrap border border-neutral-800 rounded bg-black overflow-auto"
      tabindex="0"
      role="region"
      data-sheet-wrap
      aria-label="spreadsheet grid"
      onkeydown={handleGridKeydown}
      onpaste={handleGridPaste}
    >
      <table class="tn-sheet-table" data-sheet-grid>
        <thead>
          <tr>
            <th class="tn-sheet-corner"></th>
            {#each { length: colsCount } as _, c (c)}
              <th
                class="tn-sheet-colhdr"
                class:tn-hdr-active={c >= selBounds[1] && c <= selBounds[3]}
                style={colWidthStyle(c)}
                data-col={c}
                onmousedown={() => handleColHeaderMouseDown(c)}
              >
                {indexToCol(c)}
              </th>
            {/each}
          </tr>
        </thead>
        <tbody>
          {#each { length: rowsCount } as _, r (r)}
            <tr data-row={r}>
              <th
                class="tn-sheet-rowhdr"
                class:tn-hdr-active={r >= selBounds[0] && r <= selBounds[2]}
                data-row={r}
                onmousedown={() => handleRowHeaderMouseDown(r)}
              >
                {r + 1}
              </th>
              {#each { length: colsCount } as _, c (c)}
                {@const coord = formatCoord(r, c)}
                {@const ce = evaluated[coord]}
                {@const isActive = r === curR && c === curC}
                {@const isEditingCell = editing && isActive}
                <!-- svelte-ignore a11y_mouse_events_have_key_events -->
                <td
                  class="tn-sheet-cell"
                  class:tn-cell-err={Boolean(ce?.is_error)}
                  class:tn-cell-formula={Boolean(ce && !ce.is_error && ce.is_formula)}
                  class:tn-cell-num={Boolean(ce && !ce.is_error && !ce.is_formula && ce.is_number)}
                  class:tn-align-r={Boolean(ce?.is_number)}
                  class:tn-cell-active={isActive}
                  class:tn-cell-sel={isCellInSelection(r, c)}
                  class:tn-cell-point-range={isCellInPointRange(r, c)}
                  class:tn-cell-point={pointMode && r === pointR && c === pointC}
                  class:tn-cell-editing={isEditingCell}
                  style={colWidthStyle(c)}
                  data-r={r}
                  data-c={c}
                  data-coord={coord}
                  onmousedown={(e) => handleCellMouseDown(r, c, e)}
                  onmouseover={() => handleCellMouseOver(r, c)}
                  ondblclick={() => handleCellDblClick(r, c)}
                >{ce ? ce.display : ''}{#if isEditingCell}<input
                      bind:this={inlineInputEl}
                      bind:value={editText}
                      type="text"
                      class="tn-sheet-inline"
                      aria-label="edit {coord}"
                      oninput={() => {
                        formulaText = editText;
                      }}
                      onkeydown={handleInlineKeydown}
                      onblur={handleInlineBlur}
                    />{/if}</td>
              {/each}
            </tr>
          {/each}
        </tbody>
      </table>
    </div>

    <div class="flex flex-wrap items-center justify-between text-xs opacity-60 px-1 gap-2">
      <span data-sheet-stats>{statsText}</span>
      <span>Arrows/Tab: move · Del: clear · Ctrl+C/V: copy/paste · Ctrl+Z: undo</span>
    </div>
  </div>
{/if}
