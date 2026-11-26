"""Unit & integration tests for the spreadsheet engine, formulas, rewriting,
and integration with fields, ops, query, JSON I/O, nodedoc, and check."""

from decimal import Decimal

import pytest

from treenode.core import check as checkmod
from treenode.core import fields as F
from treenode.core import nodedoc, ops
from treenode.core.fields import Kind
from treenode.core.query import run_query
from treenode.core.sheet import (
    DEFAULT_COL_WIDTH,
    ERR_CYCLE,
    ERR_DIV0,
    ERR_ERROR,
    ERR_NAME,
    ERR_NUM,
    ERR_REF,
    ERR_VALUE,
    Sheet,
    close_unmatched_parens,
    col_to_index,
    cycle_ref_at_cursor,
    format_coord,
    format_point_ref,
    formula_expects_ref,
    index_to_col,
    parse_clipboard_block,
    parse_coord,
    shift_formula,
)
from treenode.core.store import Store
from treenode.errors import ReadOnlyError, ValidationError
from treenode.io import export_text, import_text


# =============================================================================
# Coordinates & Serialization
# =============================================================================

def test_coords_roundtrip():
    assert col_to_index("A") == 0
    assert col_to_index("z") == 25
    assert col_to_index("AA") == 26
    assert col_to_index("AZ") == 51
    assert col_to_index("BA") == 52
    assert col_to_index("ZZ") == 701
    for i in (0, 1, 25, 26, 51, 52, 701):
        assert col_to_index(index_to_col(i)) == i
    assert parse_coord("b12") == (11, 1)
    assert format_coord(11, 1) == "B12"

    for bad in ("", "0", "A0", "1A", "AAA1", "A-1", "A99999"):
        with pytest.raises(ValidationError):
            parse_coord(bad)
    for bad_col in ("", "AAA", "1", "A1"):
        with pytest.raises(ValidationError):
            col_to_index(bad_col)


def test_serialization_and_validation():
    empty = Sheet.empty()
    assert Sheet.loads("") == empty
    assert Sheet.loads("{}") == empty
    assert empty.summary() == "empty sheet"
    assert empty.used_bounds() == (0, 0)

    s = (Sheet.empty()
         .set_cell(0, 0, "Item")
         .set_cell(0, 1, "Cost")
         .set_cell(1, 0, "Hosting")
         .set_cell(1, 1, "12.50")
         .set_col_width(0, 20))
    dumped = s.dumps()
    reloaded = Sheet.loads(dumped)
    assert reloaded == s
    assert reloaded.summary() == "2×2 · 4 cells"
    assert reloaded.col_width(0) == 20
    assert reloaded.col_width(1) == DEFAULT_COL_WIDTH

    # Legacy/object cell form tolerated
    s2 = Sheet.loads('{"v":1,"cells":{"a1":{"raw":"hi"}}}')
    assert s2.cells == {"A1": "hi"}

    # Clamping & default removal
    s3 = s.set_col_width(0, 200).set_col_width(1, 1)
    assert s3.col_width(0) == 60
    assert s3.col_width(1) == 4
    s4 = s3.set_col_width(0, DEFAULT_COL_WIDTH)
    assert "A" not in s4.col_widths

    for bad in ("not json", "[]", '{"cells": []}', '{"cells": {"BAD": "1"}}',
                '{"cells": {"A1": 123}}', '{"col_widths": {"A": "wide"}}',
                '{"col_widths": {"A": true}}'):
        with pytest.raises(ValidationError):
            Sheet.loads(bad)


# =============================================================================
# Literals & Formula Engine
# =============================================================================

def _eval(cells: dict[str, str]):
    s = Sheet.empty()
    for k, v in cells.items():
        r, c = parse_coord(k)
        s = s.set_cell(r, c, v)
    return s.evaluate()


def test_literals_and_basic_arithmetic():
    ev = _eval({
        "A1": "10",
        "A2": "2,500.50",
        "A3": "25%",
        "A4": "TRUE",
        "A5": "FALSE",
        "A6": "'=notformula",
        "A7": "'007",
        "B1": "=2+3*4",
        "B2": "=(2+3)*4",
        "B3": "=2^3^2",
        "B4": "=-A1 + 5",
        "B5": "=A3 * 200",
        "B6": "=50% + 0.25",
        "B7": "=1/3",
        "B8": "=A1 + B1",
    })
    assert ev["A1"].value == Decimal("10") and ev["A1"].is_number
    assert ev["A2"].value == Decimal("2500.50") and ev["A2"].display == "2500.5"
    assert ev["A3"].value == Decimal("0.25")
    assert ev["A4"].value is True and ev["A4"].display == "TRUE"
    assert ev["A5"].value is False and ev["A5"].display == "FALSE"
    assert ev["A6"].value == "=notformula" and not ev["A6"].is_formula
    assert ev["A7"].value == "007" and not ev["A7"].is_number
    assert ev["B1"].display == "14"
    assert ev["B2"].display == "20"
    assert ev["B3"].display == "512"
    assert ev["B4"].display == "-5"
    assert ev["B5"].display == "50"
    assert ev["B6"].display == "0.75"
    assert ev["B7"].display == "0.3333333333"
    assert ev["B8"].display == "24"


def test_comparisons_and_strings():
    ev = _eval({
        "A1": "Hello",
        "A2": "World",
        "B1": '=A1 & " " & A2',
        "B2": '=10 > 5',
        "B3": '=10 <= 10',
        "B4": '=10 <> 5',
        "B5": '="abc" = "ABC"',
        "B6": '="a""b"',
        "C1": '=LEN(B1)',
        "C2": '=UPPER(A1)',
        "C3": '=LOWER(A2)',
        "C4": '=TRIM("  hi   there  ")',
        "C5": '=LEFT(B1, 5)',
        "C6": '=RIGHT(B1, 5)',
        "C7": '=MID(B1, 7, 5)',
        "C8": '=CONCAT(A1, "-", A2)',
    })
    assert ev["B1"].display == "Hello World"
    assert ev["B2"].value is True
    assert ev["B3"].value is True
    assert ev["B4"].value is True
    assert ev["B5"].value is True
    assert ev["B6"].display == 'a"b'
    assert ev["C1"].display == "11"
    assert ev["C2"].display == "HELLO"
    assert ev["C3"].display == "world"
    assert ev["C4"].display == "hi there"
    assert ev["C5"].display == "Hello"
    assert ev["C6"].display == "World"
    assert ev["C7"].display == "World"
    assert ev["C8"].display == "Hello-World"


def test_aggregates_conditionals_and_math():
    ev = _eval({
        "A1": "Food", "B1": "10",
        "A2": "Rent", "B2": "100",
        "A3": "Food", "B3": "30",
        "A4": "Note", "B4": "skip",
        "C1": "=SUM(B1:B4)",
        "C2": "=AVG(B1:B3)",
        "C3": "=AVERAGE(B3:B1)",  # reversed range
        "C4": "=MIN(B1:B4)",
        "C5": "=MAX(B1:B4)",
        "C6": "=MEDIAN(B1:B3)",
        "C7": "=PRODUCT(B1:B2)",
        "C8": "=COUNT(B1:B4)",
        "C9": "=COUNTA(B1:B4)",
        "C10": "=COUNTBLANK(B1:B6)",
        "D1": '=SUMIF(A1:A4, "Food", B1:B4)',
        "D2": '=COUNTIF(B1:B4, ">20")',
        "D3": '=IF(C1 > 100, "high", "low")',
        "D4": '=AND(1=1, 2>1)',
        "D5": '=OR(1=2, 2>1)',
        "D6": '=NOT(FALSE)',
        "D7": '=ROUND(3.14159, 2)',
        "D8": '=ABS(-42)',
        "D9": '=SQRT(81)',
        "D10": '=MOD(17, 5)',
        "D11": '=FLOOR(3.9)',
        "D12": '=CEIL(3.1)',
        "D13": '=SIGN(-8)',
        "D14": '=POWER(2, 10)',
        "D15": '=ROUND(STDEV(B1:B3), 2)',
        "D16": '=ISBLANK(Z99)',
        "D17": '=ISNUMBER(B1)',
        "D18": '=ISERROR(1/0)',
        "D19": '=IFERROR(1/0, 999)',
    })
    assert ev["C1"].display == "140"
    assert ev["C2"].display == "46.6666666667"
    assert ev["C3"].display == "46.6666666667"
    assert ev["C4"].display == "10"
    assert ev["C5"].display == "100"
    assert ev["C6"].display == "30"
    assert ev["C7"].display == "1000"
    assert ev["C8"].display == "3"
    assert ev["C9"].display == "4"
    assert ev["C10"].display == "2"
    assert ev["D1"].display == "40"
    assert ev["D2"].display == "2"
    assert ev["D3"].display == "high"
    assert ev["D4"].value is True
    assert ev["D5"].value is True
    assert ev["D6"].value is True
    assert ev["D7"].display == "3.14"
    assert ev["D8"].display == "42"
    assert ev["D9"].display == "9"
    assert ev["D10"].display == "2"
    assert ev["D11"].display == "3"
    assert ev["D12"].display == "4"
    assert ev["D13"].display == "-1"
    assert ev["D14"].display == "1024"
    assert ev["D15"].display == "47.26"
    assert ev["D16"].value is True
    assert ev["D17"].value is True
    assert ev["D18"].value is True
    assert ev["D19"].display == "999"


def test_errors_and_cycle_detection():
    ev = _eval({
        "A1": "=1/0",
        "A2": "=A1 + 5",           # error propagation
        "B1": "=B1",               # self-cycle
        "C1": "=C2 + 1",           # 2-node cycle
        "C2": "=C1 + 1",
        "D1": "=FOOBAR(1)",        # unknown function
        "D2": '="text" + 1',       # type error
        "D3": "=SQRT(-1)",         # domain error
        "D4": "=10^5000",          # overflow guard
        "D5": "=1 + * 2",          # syntax error
        "D6": "=",                 # empty formula
        "D7": "=#REF! + 1",        # error literal
        "D8": "=A1:A2",            # bare range outside function
    })
    assert ev["A1"].value == ERR_DIV0 and ev["A1"].is_error
    assert ev["A2"].value == ERR_DIV0
    assert ev["B1"].value == ERR_CYCLE
    assert ev["C1"].value == ERR_CYCLE
    assert ev["C2"].value == ERR_CYCLE
    assert ev["D1"].value == ERR_NAME
    assert ev["D2"].value == ERR_VALUE
    assert ev["D3"].value == ERR_NUM
    assert ev["D4"].value == ERR_NUM
    assert ev["D5"].value == ERR_ERROR
    assert ev["D6"].value == ERR_ERROR
    assert ev["D7"].value == ERR_REF
    assert ev["D8"].value == ERR_VALUE


def test_large_sparse_range_is_fast():
    ev = _eval({
        "A1": "5",
        "A5000": "7",
        "B1": "=SUM(A1:A9000)",
        "B2": "=COUNTBLANK(A1:A9000)",
    })
    assert ev["B1"].display == "12"
    assert ev["B2"].display == "8998"


# =============================================================================
# Formula Rewriting & Structural Ops
# =============================================================================

def test_shift_formula_and_paste():
    assert shift_formula("=A1+$B$2+$C3+D$4", 2, 1) == "=B3+$B$2+$C5+E$4"
    assert shift_formula('=A1 & "A1"', 1, 1) == '=B2 & "A1"'  # string untouched
    assert shift_formula("=A1+B1", -1, 0) == "=#REF!+#REF!"   # out of bounds -> #REF!

    s = (Sheet.empty()
         .set_cell(0, 0, "10").set_cell(0, 1, "2").set_cell(0, 2, "=A1*B1")
         .set_cell(1, 0, "20").set_cell(1, 1, "3"))
    block = s.copy_range(0, 2, 0, 2)
    s2 = s.paste_block(1, 2, block, src_origin=(0, 2))
    assert s2.get_raw(1, 2) == "=A2*B2"
    assert s2.evaluate()["C2"].display == "60"


def test_insert_delete_rows_and_cols_rewrite_formulas():
    s = (Sheet.empty()
         .set_cell(0, 0, "10")
         .set_cell(1, 0, "20")
         .set_cell(2, 0, "=SUM(A1:A2)")
         .set_cell(2, 1, "=A1+A2")
         .set_col_width(1, 18))

    # Insert row at index 1 (between row 1 and row 2)
    s_ins = s.insert_row(1)
    assert s_ins.get_raw(0, 0) == "10"
    assert s_ins.get_raw(1, 0) == ""
    assert s_ins.get_raw(2, 0) == "20"
    assert s_ins.get_raw(3, 0) == "=SUM(A1:A3)"
    assert s_ins.get_raw(3, 1) == "=A1+A3"
    assert s_ins.evaluate()["A4"].display == "30"

    # Delete row 1 (which is empty in s_ins) -> back to A1:A2
    s_del = s_ins.delete_row(1)
    assert s_del.get_raw(2, 0) == "=SUM(A1:A2)"
    assert s_del.get_raw(2, 1) == "=A1+A2"

    # Delete row 0 (directly referenced by B3 = A1+A2) -> #REF!
    s_del0 = s.delete_row(0)
    assert s_del0.get_raw(0, 0) == "20"
    assert s_del0.get_raw(1, 0) == "=SUM(A1:A1)"
    assert s_del0.get_raw(1, 1) == "=#REF!+A1"
    ev = s_del0.evaluate()
    assert ev["A2"].display == "20"
    assert ev["B2"].value == ERR_REF

    # Insert column at 0 -> A becomes B, B becomes C, col_width shifts too
    s_ci = s.insert_col(0)
    assert s_ci.get_raw(0, 1) == "10"
    assert s_ci.get_raw(2, 1) == "=SUM(B1:B2)"
    assert s_ci.get_raw(2, 2) == "=B1+B2"
    assert s_ci.col_width(2) == 18

    # Delete column 0 -> shifts back
    s_cd = s_ci.delete_col(0)
    assert s_cd.get_raw(2, 0) == "=SUM(A1:A2)"
    assert s_cd.get_raw(2, 1) == "=A1+A2"
    assert s_cd.col_width(1) == 18


def test_csv_roundtrip_and_selection_stats():
    s = (Sheet.empty()
         .set_cell(0, 0, "Item").set_cell(0, 1, "Cost")
         .set_cell(1, 0, "A").set_cell(1, 1, "10")
         .set_cell(2, 0, "B").set_cell(2, 1, "20")
         .set_cell(3, 0, "Total").set_cell(3, 1, "=SUM(B2:B3)"))
    csv_eval = s.to_csv(evaluated=True)
    assert "Total,30\n" in csv_eval
    csv_raw = s.to_csv(evaluated=False)
    assert "Total,=SUM(B2:B3)\n" in csv_raw

    reloaded = Sheet.from_csv(csv_raw)
    assert reloaded.cells == s.cells
    stats = s.selection_stats(s.evaluate(), 1, 1, 3, 1)
    assert stats == {"count": 3, "num_count": 3, "sum": "60", "avg": "20"}


# =============================================================================
# Integration with treenode core (fields, ops, query, JSON I/O, nodedoc, check)
# =============================================================================

def test_core_integration_and_roundtrips(store: Store):
    n = ops.create_node(store, "Budget")
    did = ops.add_field_def(store, "node", n, "Q1", Kind.SPREADSHEET)
    assert [d.id for d in ops.spreadsheet_fields(store, n)] == [did]

    sheet = Sheet.empty().set_cell(0, 0, "Rent").set_cell(0, 1, "1200").set_cell(1, 1, "=B1*3")
    ops.update_sheet(store, n, did, sheet, label="Populate Q1")
    vals = ops.node_values(store, n)
    assert isinstance(vals[did], Sheet)
    assert vals[did].evaluate()["B2"].display == "3600"
    assert F.format_value(Kind.SPREADSHEET, vals[did]) == "2×2 · 3 cells"

    # Undo/redo with descriptive label
    assert store.undo() == "Populate Q1"
    assert did not in ops.node_values(store, n)
    assert store.redo() == "Populate Q1"
    assert ops.node_values(store, n)[did].cells == sheet.cells

    # Options validation
    with pytest.raises(ValidationError):
        F.check_options(Kind.SPREADSHEET, {"min_value": "1"})
    with pytest.raises(ValidationError):
        F.check_options(Kind.SPREADSHEET, {"rollup": "sum"})

    # Convert SPREADSHEET -> TEXT -> SPREADSHEET is lossless
    as_text = F.convert(sheet, Kind.SPREADSHEET, Kind.TEXT)
    back = F.convert(as_text, Kind.TEXT, Kind.SPREADSHEET)
    assert back == sheet

    # Query support
    assert run_query(store, "has:Q1") == [n]
    assert run_query(store, "Q1~Rent") == [n]
    assert run_query(store, "Q1~NoSuchCell") == []

    # nodedoc ignores spreadsheet fields
    assert "Q1" not in nodedoc.render(store, n)

    # Clone preserves spreadsheet field and values
    (cloned,) = ops.clone_nodes(store, [n], None)
    c_defs = ops.spreadsheet_fields(store, cloned)
    assert len(c_defs) == 1
    assert ops.node_values(store, cloned)[c_defs[0].id] == sheet

    # JSON export/import round-trip preserves spreadsheet
    exported = export_text(store, "json", [n])
    other = Store.memory()
    imported = import_text(other, "json", exported, None)
    assert len(imported) == 1
    imp_defs = ops.spreadsheet_fields(other, imported[0])
    assert len(imp_defs) == 1
    assert ops.node_values(other, imported[0])[imp_defs[0].id] == sheet

    # Integrity check is completely clean
    assert checkmod.check(store) == []
    assert checkmod.check(other) == []


def test_type_inheritance_promote_trash_and_reconciliation(store: Store):
    # Create a custom Spreadsheet type with a 'Sheet' field
    t_sheet = ops.create_type(store, "Spreadsheet", icon="⊞")
    d_type = ops.add_field_def(store, "type", t_sheet, "Sheet", Kind.SPREADSHEET)
    n1 = ops.create_node(store, "Model", type_id=t_sheet)
    assert [d.id for d in ops.spreadsheet_fields(store, n1)] == [d_type]

    sh = Sheet.empty().set_cell(0, 0, "42").set_cell(0, 1, "=A1*2")
    ops.update_sheet(store, n1, d_type, sh)

    # Change type back to plain Node -> reconciliation preserves spreadsheet as ad-hoc field!
    ops.change_node_type(store, [n1], 1)
    adhoc_sheets = ops.spreadsheet_fields(store, n1)
    assert len(adhoc_sheets) == 1 and adhoc_sheets[0].is_adhoc
    assert ops.node_values(store, n1)[adhoc_sheets[0].id] == sh

    # Change type back to Spreadsheet -> absorbs ad-hoc sheet back into type field!
    ops.change_node_type(store, [n1], t_sheet)
    assert [d.id for d in ops.spreadsheet_fields(store, n1)] == [d_type]
    assert ops.node_values(store, n1)[d_type] == sh

    # Promote an ad-hoc spreadsheet field to a type
    n2 = ops.create_node(store, "Plain")
    d_ad = ops.add_field_def(store, "node", n2, "Ledger", Kind.SPREADSHEET)
    ops.update_sheet(store, n2, d_ad, sh)
    d_prom = ops.promote_field(store, d_ad, 1)
    assert ops.node_values(store, n2)[d_prom] == sh

    # Trash & restore preserves spreadsheet cleanly
    ops.trash_nodes(store, [n1])
    ops.restore_nodes(store, [n1])
    assert ops.node_values(store, n1)[d_type] == sh
    assert checkmod.check(store) == []


def test_formula_point_helpers():
    # formula_expects_ref
    assert formula_expects_ref("=", 1) is True
    assert formula_expects_ref("=SUM(", 5) is True
    assert formula_expects_ref("=SUM(A1, ", 9) is True
    assert formula_expects_ref("=A1 + ", 6) is True
    assert formula_expects_ref("=SUM", 4) is False
    assert formula_expects_ref("=A1", 3) is False
    assert formula_expects_ref('="SUM(', 6) is False   # inside string
    assert formula_expects_ref("plain(", 6) is False   # not a formula

    # close_unmatched_parens
    assert close_unmatched_parens("=SUM(A1:A5") == "=SUM(A1:A5)"
    assert close_unmatched_parens("=IF(A1>0, SUM(B1:B3") == "=IF(A1>0, SUM(B1:B3))"
    assert close_unmatched_parens('="hello (world"') == '="hello (world"'
    assert close_unmatched_parens("plain (text") == "plain (text"

    # format_point_ref
    assert format_point_ref(0, 0, abs_mode=0) == "A1"
    assert format_point_ref(0, 0, abs_mode=1) == "$A$1"
    assert format_point_ref(0, 0, abs_mode=2) == "A$1"
    assert format_point_ref(0, 0, abs_mode=3) == "$A1"
    assert format_point_ref(4, 1, 1, 0, abs_mode=0) == "A2:B5"
    assert format_point_ref(4, 1, 1, 0, abs_mode=1) == "$A$2:$B$5"

    # cycle_ref_at_cursor (single ref and range)
    t, p = "=A1+B2", 3
    t, p = cycle_ref_at_cursor(t, p)
    assert (t, p) == ("=$A$1+B2", 5)
    t, p = cycle_ref_at_cursor(t, p)
    assert (t, p) == ("=A$1+B2", 4)
    t, p = cycle_ref_at_cursor(t, p)
    assert (t, p) == ("=$A1+B2", 4)
    t, p = cycle_ref_at_cursor(t, p)
    assert (t, p) == ("=A1+B2", 3)

    t2, p2 = cycle_ref_at_cursor("=SUM(A1:B3)", 10)
    assert t2 == "=SUM($A$1:$B$3)" and p2 == 14
    assert cycle_ref_at_cursor('="A1"', 4) is None


def test_parse_clipboard_block():
    assert parse_clipboard_block("") == []
    assert parse_clipboard_block("\n") == []
    assert parse_clipboard_block("42") == [["42"]]
    assert parse_clipboard_block("a\nb\nc\n") == [["a"], ["b"], ["c"]]
    assert parse_clipboard_block("Item\tCost\r\nHost\t12.50\r\n") == [
        ["Item", "Cost"],
        ["Host", "12.50"],
    ]
    # Quoted multiline TSV cell (from Google Sheets / Excel)
    assert parse_clipboard_block('"line1\nline2"\t99\nplain\t1\n') == [
        ["line1\nline2", "99"],
        ["plain", "1"],
    ]


def test_paste_tiling_and_jump_edge():
    s = (Sheet.empty()
         .set_cell(0, 0, "10").set_cell(0, 1, "2").set_cell(0, 2, "=A1*B1")
         .set_cell(1, 0, "20").set_cell(1, 1, "3")
         .set_cell(2, 0, "30").set_cell(2, 1, "4")
         .set_cell(3, 0, "40").set_cell(3, 1, "5"))

    # Tile 1x1 formula cell C1 across C2:C4 -> shifts for every row!
    block = s.copy_range(0, 2, 0, 2)
    s2 = s.paste_block(1, 2, block, src_origin=(0, 2), dest_end=(3, 2))
    ev = s2.evaluate()
    assert s2.get_raw(1, 2) == "=A2*B2" and ev["C2"].display == "60"
    assert s2.get_raw(2, 2) == "=A3*B3" and ev["C3"].display == "120"
    assert s2.get_raw(3, 2) == "=A4*B4" and ev["C4"].display == "200"

    # Non-multiple target range pastes once at top-left without corrupting
    block2 = s.copy_range(0, 0, 1, 0)  # 2x1
    s3 = s.paste_block(5, 0, block2, src_origin=(0, 0), dest_end=(7, 0))  # 3x1 (not multiple of 2)
    assert s3.get_raw(5, 0) == "10" and s3.get_raw(6, 0) == "20" and s3.get_raw(7, 0) == ""

    # jump_edge along contiguous block and across gaps
    s4 = (Sheet.empty()
          .set_cell(0, 0, "1").set_cell(1, 0, "2").set_cell(2, 0, "3")
          .set_cell(6, 0, "7").set_cell(7, 0, "8"))
    assert s4.jump_edge(0, 0, 1, 0) == (2, 0)   # contiguous block end
    assert s4.jump_edge(2, 0, 1, 0) == (6, 0)   # jump over gap to next data
    assert s4.jump_edge(6, 0, 1, 0) == (7, 0)   # end of second block
    assert s4.jump_edge(7, 0, -1, 0) == (6, 0)  # top of second block
    assert s4.jump_edge(6, 0, -1, 0) == (2, 0)  # jump back over gap
    assert s4.jump_edge(2, 0, -1, 0) == (0, 0)  # top of first block


def test_adversarial_formulas_never_crash():
    ev = _eval({
        "A1": "=ROUND(1e50, 2)",
        "A2": '=LEFT("abc", 1e30)',
        "A3": '=RIGHT("abc", 1e30)',
        "A4": '=MID("abc", 1e30, 5)',
        "A5": '=MID("abc", 1, 1e30)',
        "A6": "=" + "(" * 200 + "1" + ")" * 200,
        "A7": "=SUM()",
        "A8": "=AVG()",
        "A9": "=STDEV(1e60, 2e60)",
    })
    assert ev["A1"].value == ERR_NUM
    assert ev["A2"].display == "abc"
    assert ev["A3"].display == "abc"
    assert ev["A4"].display == ""
    assert ev["A5"].display == "abc"
    assert ev["A6"].value == ERR_ERROR
    assert ev["A7"].display == "0"
    assert ev["A8"].value == ERR_DIV0
    assert ev["A9"].value in (ERR_NUM,) or ev["A9"].is_number


def test_move_field_to_node_adhoc_type_conflicts_and_undo(store: Store):
    from treenode.errors import NameConflictError

    src = ops.create_node(store, "Source")
    dst = ops.create_node(store, "Target")
    did = ops.add_field_def(store, "node", src, "Budget", Kind.SPREADSHEET)
    sh = Sheet.empty().set_cell(0, 0, "10").set_cell(0, 1, "=A1*5")
    ops.update_sheet(store, src, did, sh)

    # Move ad-hoc spreadsheet field from Source -> Target
    new_did = ops.move_field_to_node(store, src, did, dst)
    assert ops.spreadsheet_fields(store, src) == []
    assert [d.id for d in ops.spreadsheet_fields(store, dst)] == [new_did]
    assert ops.node_values(store, dst)[new_did] == sh
    assert checkmod.check(store) == []

    # Undo & redo cleanly restore and re-move
    assert store.undo() == "Move field"
    assert [d.id for d in ops.spreadsheet_fields(store, src)] == [did]
    assert ops.node_values(store, src)[did] == sh
    assert ops.spreadsheet_fields(store, dst) == []
    assert checkmod.check(store) == []
    assert store.redo() == "Move field"
    assert ops.node_values(store, dst)[new_did] == sh

    # Moving to self raises ValidationError
    with pytest.raises(ValidationError):
        ops.move_field_to_node(store, dst, new_did, dst)

    # Conflict when target already has a field with the same name and a value (or different kind)
    d_str = ops.add_field_def(store, "node", src, "Budget", Kind.STRING)
    with pytest.raises(NameConflictError):
        ops.move_field_to_node(store, dst, new_did, src)
    ops.delete_field_def(store, d_str)

    # Moving into a matching empty type field on destination populates it and removes ad-hoc def
    t = ops.create_type(store, "WithBudget")
    t_did = ops.add_field_def(store, "type", t, "Budget", Kind.SPREADSHEET)
    typed = ops.create_node(store, "TypedNode", type_id=t)
    landed = ops.move_field_to_node(store, dst, new_did, typed)
    assert landed == t_did
    assert ops.spreadsheet_fields(store, dst) == []
    assert ops.node_values(store, typed)[t_did] == sh

    # Moving a type field's value out moves the value to an ad-hoc field on destination
    moved_back = ops.move_field_to_node(store, typed, t_did, src)
    assert t_did not in ops.node_values(store, typed)
    assert ops.node_values(store, src)[moved_back] == sh
    assert checkmod.check(store) == []

    # Moving a string field with hashtags recomputes parsed tags on both nodes
    d_tag = ops.add_field_def(store, "node", src, "Label", Kind.STRING)
    ops.set_field_value(store, src, d_tag, "hello #movedtag")
    assert "movedtag" in ops.effective_tags(store, src)
    ops.move_field_to_node(store, src, d_tag, dst)
    assert "movedtag" not in ops.effective_tags(store, src)
    assert "movedtag" in ops.effective_tags(store, dst)
    assert checkmod.check(store) == []


def test_readonly_store_blocks_sheet_updates(tmp_path):
    db = tmp_path / "ro.db"
    s = Store.open(db)
    n = ops.create_node(s, "RO")
    did = ops.add_field_def(s, "node", n, "Sheet", Kind.SPREADSHEET)
    s.close()

    ro = Store.open(db, readonly=True)
    try:
        with pytest.raises(ReadOnlyError):
            ops.update_sheet(ro, n, did, Sheet.empty().set_cell(0, 0, "1"))
    finally:
        ro.close()
