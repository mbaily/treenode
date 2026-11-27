import { execFileSync } from 'node:child_process';
import path from 'node:path';
import { describe, expect, it } from 'vitest';
import {
  Sheet,
  closeUnmatchedParens,
  cycleRefAtCursor,
  formatPointRef,
  formulaExpectsRef,
  parseClipboardBlock,
  shiftFormula,
} from './sheet';

const REPO_ROOT = path.resolve(__dirname, '../../../..');

function runPy(script: string): unknown {
  const out = execFileSync('uv', ['run', 'python', '-c', script], {
    cwd: REPO_ROOT,
    encoding: 'utf-8',
  });
  return JSON.parse(out.trim());
}

describe('Spreadsheet Python-vs-JS cross-engine parity', () => {
  it('matches formula evaluation across arithmetic, comparisons, errors, cycles, and all functions', () => {
    const cells: Record<string, string> = {
      A1: '10',
      A2: '20',
      A3: '30',
      A4: '15.5%',
      A5: '1,234.50',
      A6: "'007",
      A7: 'TRUE',
      A8: 'FALSE',
      A9: 'Hello   World',
      B1: '=SUM(A1:A3)',
      B2: '=AVG(A1:A3)',
      B3: '=AVERAGE(A1:A3, 40)',
      B4: '=MIN(A1:A3)',
      B5: '=MAX(A1:A3)',
      B6: '=MEDIAN(A1:A3)',
      B7: '=MEDIAN(A1:A3, 40)',
      B8: '=PRODUCT(A1:A3)',
      B9: '=STDEV(A1:A3)',
      B10: '=COUNT(A1:A9)',
      B11: '=COUNTA(A1:A9)',
      B12: '=COUNTBLANK(A1:A12)',
      C1: '=COUNTIF(A1:A3, ">15")',
      C2: '=SUMIF(A1:A3, ">=20")',
      C3: '=SUMIF(A1:A3, ">10", A1:A3)',
      C4: '=IF(A1<A2, "yes", "no")',
      C5: '=IFERROR(1/0, "caught")',
      C6: '=ISERROR(1/0)',
      C7: '=ISBLANK(Z99)',
      C8: '=ISNUMBER(A1)',
      C9: '=AND(TRUE, A1>5, NOT(FALSE))',
      C10: '=OR(FALSE, A1=10)',
      D1: '=ABS(-42.5)',
      D2: '=SIGN(-5)',
      D3: '=SQRT(2)',
      D4: '=ROUND(3.14159, 2)',
      D5: '=ROUND(1234, -2)',
      D6: '=FLOOR(-2.3)',
      D7: '=CEIL(-2.3)',
      D8: '=MOD(10, 3)',
      D9: '=MOD(-10, 3)',
      D10: '=POW(2, 10)',
      D11: '=2^-3',
      D12: '=50%',
      E1: '=LEN(A9)',
      E2: '=LOWER(A9)',
      E3: '=UPPER(A9)',
      E4: '=TRIM(A9)',
      E5: '=LEFT(A9, 5)',
      E6: '=RIGHT(A9, 5)',
      E7: '=MID(A9, 3, 4)',
      E8: '=CONCAT("v=", B1, "!")',
      E9: '=A1 & "-" & A2',
      E10: '=1/3',
      E11: '=1/0',
      E12: '=UNKNOWNFUNC(1)',
      E13: '=F1',
      F1: '=E13', // cycle!
      F2: '=SQRT(-1)',
      F3: '=1e16',
      F4: '=1e-10',
      F5: '=A1 + "text"',
      F6: '=A1:A3', // bare range -> #VALUE!
    };

    const pyEval = runPy(`
import json
from treenode.core.sheet import Sheet
s = Sheet(${JSON.stringify(cells)}, {})
ev = s.evaluate()
out = {k: {"display": v.display, "is_formula": v.is_formula, "is_number": v.is_number, "is_error": v.is_error} for k, v in ev.items()}
print(json.dumps({"eval": out, "dumps": s.dumps(), "summary": s.summary(), "csv_eval": s.to_csv(evaluated=True), "csv_raw": s.to_csv(evaluated=False)}))
`) as {
      eval: Record<string, { display: string; is_formula: boolean; is_number: boolean; is_error: boolean }>;
      dumps: string;
      summary: string;
      csv_eval: string;
      csv_raw: string;
    };

    const jsSheet = new Sheet(cells, {});
    const jsEv = jsSheet.evaluate();
    for (const [k, pyCell] of Object.entries(pyEval.eval)) {
      expect(
        {
          display: jsEv[k].display,
          is_formula: jsEv[k].is_formula,
          is_number: jsEv[k].is_number,
          is_error: jsEv[k].is_error,
        },
        `cell ${k} (${cells[k]})`,
      ).toEqual(pyCell);
    }
    expect(jsSheet.dumps()).toBe(pyEval.dumps);
    expect(jsSheet.summary()).toBe(pyEval.summary);
    expect(jsSheet.toCsv(true)).toBe(pyEval.csv_eval);
    expect(jsSheet.toCsv(false)).toBe(pyEval.csv_raw);
  });

  it('matches structural operations: shiftFormula, row/col insert & delete, paste tiling, CSV import, point helpers', () => {
    const initial: Record<string, string> = {
      A1: 'Item',
      B1: 'Cost',
      A2: 'Host',
      B2: '12.50',
      A3: 'Domain',
      B3: '10',
      A4: 'Total',
      B4: '=SUM(B2:B3)+$B$2',
      C2: '=B2*2',
    };

    const pyRes = runPy(`
import json
from treenode.core.sheet import (
    Sheet, shift_formula, format_point_ref, formula_expects_ref,
    close_unmatched_parens, cycle_ref_at_cursor, parse_clipboard_block
)
s = Sheet(${JSON.stringify(initial)}, {"A": 18})
s_ir = s.insert_row(2)
s_dr = s.delete_row(2)
s_ic = s.insert_col(1)
s_dc = s.delete_col(1)
s_paste = s.paste_block(2, 2, [["=B2*2"]], src_origin=(1, 2), dest_end=(3, 2))
s_csv = Sheet.from_csv('A,"B,1"\\n10,"20""x"\\n,=A2+1\\n')
print(json.dumps({
    "ir": s_ir.dumps(),
    "dr": s_dr.dumps(),
    "ic": s_ic.dumps(),
    "dc": s_dc.dumps(),
    "paste": s_paste.dumps(),
    "csv": s_csv.dumps(),
    "shift1": shift_formula("=SUM(A1:$B$2)+C$3+$D4", 2, 1),
    "shift_oob": shift_formula("=A1+B2", -1, 0),
    "pt": [format_point_ref(0, 0, 2, 1, m) for m in range(4)],
    "expects": [formula_expects_ref("=SUM(", 5), formula_expects_ref('="SUM(', 6), formula_expects_ref("=A1", 3)],
    "close": close_unmatched_parens("=SUM(IF(A1>0, A2"),
    "cycle": cycle_ref_at_cursor("=SUM(A1:B2)", 8),
    "clip": parse_clipboard_block('X\\t"Y\\tZ"\\n1\\t2\\n'),
}))
`) as Record<string, unknown>;

    const js = new Sheet(initial, { A: 18 });
    expect(js.insertRow(2).dumps()).toBe(pyRes.ir);
    expect(js.deleteRow(2).dumps()).toBe(pyRes.dr);
    expect(js.insertCol(1).dumps()).toBe(pyRes.ic);
    expect(js.deleteCol(1).dumps()).toBe(pyRes.dc);
    expect(
      js.pasteBlock(2, 2, [['=B2*2']], { srcOrigin: [1, 2], destEnd: [3, 2] }).dumps(),
    ).toBe(pyRes.paste);
    expect(Sheet.fromCsv('A,"B,1"\n10,"20""x"\n,=A2+1\n').dumps()).toBe(pyRes.csv);
    expect(shiftFormula('=SUM(A1:$B$2)+C$3+$D4', 2, 1)).toBe(pyRes.shift1);
    expect(shiftFormula('=A1+B2', -1, 0)).toBe(pyRes.shift_oob);
    expect([0, 1, 2, 3].map((m) => formatPointRef(0, 0, 2, 1, m))).toEqual(pyRes.pt);
    expect([
      formulaExpectsRef('=SUM(', 5),
      formulaExpectsRef('="SUM(', 6),
      formulaExpectsRef('=A1', 3),
    ]).toEqual(pyRes.expects);
    expect(closeUnmatchedParens('=SUM(IF(A1>0, A2')).toBe(pyRes.close);
    expect(cycleRefAtCursor('=SUM(A1:B2)', 8)).toEqual(pyRes.cycle);
    expect(parseClipboardBlock('X\t"Y\tZ"\n1\t2\n')).toEqual(pyRes.clip);
  });
});
