"""Spreadsheet data model, formula parser/evaluator, and structural operations.

Stored inside a `Kind.SPREADSHEET` field's `value_text` as sparse JSON:
    {"v": 1, "cells": {"A1": "Item", "B1": "Cost", "B4": "=SUM(B2:B3)"}, "col_widths": {"A": 16}}

All arithmetic uses `Decimal` (matching `fields.py` and `rollup.py`).
Formulas are parsed by a safe recursive-descent parser — never `eval()`.
"""

from __future__ import annotations

import csv
import io
import json
import math
import re
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from typing import Any

from treenode.errors import ValidationError

FORMAT_VERSION = 1
MAX_ROWS = 10_000
MAX_COLS = 702  # A..ZZ
MAX_CELL_STRING = 10_000
DEFAULT_COL_WIDTH = 12
MIN_COL_WIDTH = 4
MAX_COL_WIDTH = 60

# =============================================================================
# Coordinates
# =============================================================================

_COORD_RE = re.compile(r"^([A-Za-z]{1,2})([1-9][0-9]*)$")
_REF_RE = re.compile(r"^(\$?)([A-Za-z]{1,2})(\$?)([1-9][0-9]*)$")
_NUM_RE = re.compile(r"^[+-]?(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?(?:[eE][+-]?\d+)?$|^[+-]?\.\d+(?:[eE][+-]?\d+)?$")
_PCT_RE = re.compile(r"^[+-]?(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?%$|^[+-]?\.\d+%$")


def col_to_index(col: str) -> int:
    """Convert column letters ('A'..'ZZ') to 0-based index."""
    c = col.upper()
    if not c or len(c) > 2 or not c.isascii() or not c.isalpha():
        raise ValidationError(f"invalid column: {col!r}")
    idx = 0
    for ch in c:
        idx = idx * 26 + (ord(ch) - ord("A") + 1)
    idx -= 1
    if idx < 0 or idx >= MAX_COLS:
        raise ValidationError(f"column out of range: {col!r}")
    return idx


def index_to_col(idx: int) -> str:
    """Convert 0-based column index to letters ('A'..'ZZ')."""
    if idx < 0 or idx >= MAX_COLS:
        raise ValidationError(f"column index out of range: {idx}")
    n = idx + 1
    chars: list[str] = []
    while n > 0:
        n, rem = divmod(n - 1, 26)
        chars.append(chr(ord("A") + rem))
    return "".join(reversed(chars))


def parse_coord(coord: str) -> tuple[int, int]:
    """Parse 'A1' -> (0, 0) (0-based row, col)."""
    m = _COORD_RE.match(coord.strip())
    if not m:
        raise ValidationError(f"invalid cell coordinate: {coord!r}")
    col = col_to_index(m.group(1))
    row = int(m.group(2)) - 1
    if row < 0 or row >= MAX_ROWS:
        raise ValidationError(f"row out of range: {coord!r}")
    return row, col


def format_coord(row: int, col: int) -> str:
    """Format 0-based (row, col) -> 'A1'."""
    if row < 0 or row >= MAX_ROWS or col < 0 or col >= MAX_COLS:
        raise ValidationError(f"coordinate out of range: ({row}, {col})")
    return f"{index_to_col(col)}{row + 1}"


def format_point_ref(r1: int, c1: int, r2: int | None = None, c2: int | None = None,
                     abs_mode: int = 0) -> str:
    """Format a pointed cell or range with absolute anchor mode:
    0 = A1, 1 = $A$1, 2 = A$1, 3 = $A1."""
    mode = abs_mode % 4
    abs_col = mode in (1, 3)
    abs_row = mode in (1, 2)
    if r2 is None or c2 is None or (r1 == r2 and c1 == c2):
        return CellRef(r1, c1, abs_row=abs_row, abs_col=abs_col).format()
    lo_r, hi_r = sorted((r1, r2))
    lo_c, hi_c = sorted((c1, c2))
    a = CellRef(lo_r, lo_c, abs_row=abs_row, abs_col=abs_col).format()
    b = CellRef(hi_r, hi_c, abs_row=abs_row, abs_col=abs_col).format()
    return f"{a}:{b}"


def _in_string_at(text: str, pos: int) -> bool:
    in_str = False
    i = 0
    limit = min(pos, len(text))
    while i < limit:
        if text[i] == '"':
            if in_str and i + 1 < limit and text[i + 1] == '"':
                i += 2
                continue
            in_str = not in_str
        i += 1
    return in_str


_REF_TRIGGER_CHARS = frozenset("=(,+-*/^&<>:")


def formula_expects_ref(text: str, cursor: int) -> bool:
    """True when `text` is a formula and `cursor` sits right after an operator,
    '=', '(', ',', or ':' (outside string literals) where a cell ref is expected."""
    if not text.startswith("=") or cursor <= 0:
        return False
    if _in_string_at(text, cursor):
        return False
    before = text[:cursor].rstrip()
    if not before:
        return False
    return before[-1] in _REF_TRIGGER_CHARS


def close_unmatched_parens(text: str) -> str:
    """For formulas, append ')' for any unmatched '(' outside string literals."""
    if not text.startswith("="):
        return text
    depth = 0
    in_str = False
    i = 1
    n = len(text)
    while i < n:
        ch = text[i]
        if ch == '"':
            if in_str and i + 1 < n and text[i + 1] == '"':
                i += 2
                continue
            in_str = not in_str
        elif not in_str:
            if ch == "(":
                depth += 1
            elif ch == ")":
                depth = max(0, depth - 1)
        i += 1
    return text + (")" * depth) if depth > 0 else text


def _next_abs_mode(ref: CellRef) -> int:
    if not ref.abs_col and not ref.abs_row:
        return 1  # $A$1
    if ref.abs_col and ref.abs_row:
        return 2  # A$1
    if not ref.abs_col and ref.abs_row:
        return 3  # $A1
    return 0      # A1


def cycle_ref_at_cursor(text: str, cursor: int) -> tuple[str, int] | None:
    """Cycle `$` anchors on the cell ref or range touching `cursor` in a formula.
    Returns (new_text, new_cursor) or None if cursor is not on a ref."""
    if not text.startswith("=") or cursor < 1:
        return None
    body = text[1:]
    try:
        tokens = tokenize_formula(body)
    except ValidationError:
        return None
    rel = cursor - 1
    i = 0
    while i < len(tokens):
        tok = tokens[i]
        if tok.kind == "REF":
            ref1 = parse_ref(tok.text)
            assert ref1 is not None
            if (i + 2 < len(tokens)
                    and tokens[i + 1].kind == "COLON"
                    and tokens[i + 2].kind == "REF"):
                ref2 = parse_ref(tokens[i + 2].text)
                assert ref2 is not None
                span_start, span_end = tok.start, tokens[i + 2].end
                if span_start <= rel <= span_end:
                    mode = _next_abs_mode(ref1)
                    abs_col = mode in (1, 3)
                    abs_row = mode in (1, 2)
                    rep = (CellRef(ref1.row, ref1.col, abs_row=abs_row, abs_col=abs_col).format()
                           + ":"
                           + CellRef(ref2.row, ref2.col, abs_row=abs_row, abs_col=abs_col).format())
                    new_text = "=" + body[:span_start] + rep + body[span_end:]
                    return new_text, 1 + span_start + len(rep)
                i += 3
                continue
            if tok.start <= rel <= tok.end:
                mode = _next_abs_mode(ref1)
                abs_col = mode in (1, 3)
                abs_row = mode in (1, 2)
                rep = CellRef(ref1.row, ref1.col, abs_row=abs_row, abs_col=abs_col).format()
                new_text = "=" + body[:tok.start] + rep + body[tok.end:]
                return new_text, 1 + tok.start + len(rep)
        i += 1
    return None


@dataclass(frozen=True, slots=True)
class CellRef:
    row: int
    col: int
    abs_row: bool = False
    abs_col: bool = False

    def format(self) -> str:
        c = ("$" if self.abs_col else "") + index_to_col(self.col)
        r = ("$" if self.abs_row else "") + str(self.row + 1)
        return c + r

    @property
    def coord(self) -> str:
        return format_coord(self.row, self.col)


def parse_ref(text: str) -> CellRef | None:
    m = _REF_RE.match(text)
    if not m:
        return None
    try:
        col = col_to_index(m.group(2))
    except ValidationError:
        return None
    row = int(m.group(4)) - 1
    if row < 0 or row >= MAX_ROWS:
        return None
    return CellRef(row=row, col=col, abs_row=bool(m.group(3)), abs_col=bool(m.group(1)))


# =============================================================================
# Values & Errors
# =============================================================================

@dataclass(frozen=True, slots=True)
class CellError:
    code: str  # e.g. '#DIV/0!', '#CYCLE!', '#REF!', '#NAME!', '#VALUE!', '#NUM!', '#ERROR!'

    def __str__(self) -> str:
        return self.code


ERR_DIV0 = CellError("#DIV/0!")
ERR_CYCLE = CellError("#CYCLE!")
ERR_REF = CellError("#REF!")
ERR_NAME = CellError("#NAME!")
ERR_VALUE = CellError("#VALUE!")
ERR_NUM = CellError("#NUM!")
ERR_ERROR = CellError("#ERROR!")

ERROR_CODES = {"#DIV/0!", "#CYCLE!", "#REF!", "#NAME!", "#VALUE!", "#NUM!", "#ERROR!"}


def parse_literal(raw: str) -> Decimal | bool | str | None:
    """Parse a non-formula cell's raw text into a typed Python value."""
    if raw == "":
        return None
    if raw.startswith("'"):
        return raw[1:]
    s = raw.strip()
    if not s:
        return raw
    up = s.upper()
    if up == "TRUE":
        return True
    if up == "FALSE":
        return False
    if _PCT_RE.match(s):
        try:
            d = Decimal(s[:-1].replace(",", "")) / Decimal(100)
            if d.is_finite() and d.adjusted() < 100:
                return d
        except (InvalidOperation, ArithmeticError):
            pass
    if _NUM_RE.match(s):
        try:
            d = Decimal(s.replace(",", ""))
            if d.is_finite() and d.adjusted() < 100:
                return d
        except (InvalidOperation, ArithmeticError):
            pass
    return raw


def format_decimal(d: Decimal) -> str:
    """Clean human-readable formatting for a Decimal result."""
    if not d.is_finite():
        return str(ERR_NUM)
    if d == 0:
        return "0"
    try:
        # Round long fractional parts (e.g. 1/3) to 10 decimal places for display.
        exp = d.as_tuple().exponent
        if isinstance(exp, int) and exp < -10:
            d = d.quantize(Decimal("0.0000000001"), rounding=ROUND_HALF_UP)
        d = d.normalize()
    except (InvalidOperation, ArithmeticError):
        return str(ERR_NUM)
    sign, digits, exp = d.as_tuple()
    assert isinstance(exp, int)
    if abs(d) >= Decimal("1e15") or (d != 0 and abs(d) < Decimal("1e-9")):
        return f"{d:g}"
    if exp > 0:
        # e.g. Decimal('1E+2') -> '100'
        s = format(d.quantize(Decimal(1)), "f")
    else:
        s = format(d, "f")
        if "." in s:
            s = s.rstrip("0").rstrip(".")
    return "0" if s == "-0" else s


def format_cell_value(val: Any) -> str:
    if val is None:
        return ""
    if isinstance(val, CellError):
        return val.code
    if isinstance(val, bool):
        return "TRUE" if val else "FALSE"
    if isinstance(val, Decimal):
        return format_decimal(val)
    return str(val)


@dataclass(frozen=True, slots=True)
class CellEval:
    coord: str
    raw: str
    value: Any
    display: str
    is_formula: bool
    is_number: bool
    is_error: bool


# =============================================================================
# Formula Tokenizer
# =============================================================================

@dataclass(frozen=True, slots=True)
class Token:
    kind: str    # NUMBER, STRING, IDENT, REF, ERROR, OP, LPAREN, RPAREN, COMMA, COLON, EOF
    text: str
    start: int
    end: int


_ERR_TOK_RE = re.compile(r"#[A-Z0-9/]+!", re.IGNORECASE)
_TOK_NUM_RE = re.compile(r"(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?")
_TOK_IDENT_RE = re.compile(r"\$?[A-Za-z_][A-Za-z0-9_$]*")


def tokenize_formula(src: str) -> list[Token]:
    tokens: list[Token] = []
    i = 0
    n = len(src)
    while i < n:
        ch = src[i]
        if ch.isspace():
            i += 1
            continue
        if ch == '"':
            start = i
            i += 1
            buf: list[str] = []
            closed = False
            while i < n:
                if src[i] == '"':
                    if i + 1 < n and src[i + 1] == '"':
                        buf.append('"')
                        i += 2
                    else:
                        i += 1
                        closed = True
                        break
                else:
                    buf.append(src[i])
                    i += 1
            if not closed:
                raise ValidationError("unterminated string literal")
            tokens.append(Token("STRING", "".join(buf), start, i))
            continue
        if ch == "#":
            m = _ERR_TOK_RE.match(src, i)
            if m and m.group(0).upper() in ERROR_CODES:
                tokens.append(Token("ERROR", m.group(0).upper(), i, m.end()))
                i = m.end()
                continue
            raise ValidationError(f"unexpected character '#' at {i}")
        if ch.isdigit() or (ch == "." and i + 1 < n and src[i + 1].isdigit()):
            m = _TOK_NUM_RE.match(src, i)
            assert m is not None
            tokens.append(Token("NUMBER", m.group(0), i, m.end()))
            i = m.end()
            continue
        if ch == "$" or ch.isalpha() or ch == "_":
            m = _TOK_IDENT_RE.match(src, i)
            if m:
                text = m.group(0)
                end = m.end()
                # Peek past whitespace for '(' — functions like LOG10(...) are IDENT, not REF.
                j = end
                while j < n and src[j].isspace():
                    j += 1
                is_call = j < n and src[j] == "("
                if not is_call and parse_ref(text) is not None:
                    tokens.append(Token("REF", text, i, end))
                else:
                    tokens.append(Token("IDENT", text, i, end))
                i = end
                continue
            raise ValidationError(f"unexpected character {ch!r} at {i}")
        two = src[i:i + 2]
        if two in ("<=", ">=", "<>", "!=", "=="):
            tokens.append(Token("OP", two, i, i + 2))
            i += 2
            continue
        if ch in "+-*/^&=<>%":
            tokens.append(Token("OP", ch, i, i + 1))
            i += 1
            continue
        if ch == "(":
            tokens.append(Token("LPAREN", ch, i, i + 1))
            i += 1
            continue
        if ch == ")":
            tokens.append(Token("RPAREN", ch, i, i + 1))
            i += 1
            continue
        if ch == ",":
            tokens.append(Token("COMMA", ch, i, i + 1))
            i += 1
            continue
        if ch == ":":
            tokens.append(Token("COLON", ch, i, i + 1))
            i += 1
            continue
        raise ValidationError(f"unexpected character {ch!r} at {i}")
    tokens.append(Token("EOF", "", n, n))
    return tokens


# =============================================================================
# AST Nodes & Recursive-Descent Parser
# =============================================================================

@dataclass(frozen=True, slots=True)
class NumLit:
    value: Decimal


@dataclass(frozen=True, slots=True)
class StrLit:
    value: str


@dataclass(frozen=True, slots=True)
class BoolLit:
    value: bool


@dataclass(frozen=True, slots=True)
class ErrLit:
    error: CellError


@dataclass(frozen=True, slots=True)
class RefNode:
    ref: CellRef


@dataclass(frozen=True, slots=True)
class RangeNode:
    start: CellRef
    end: CellRef


@dataclass(frozen=True, slots=True)
class UnaryOp:
    op: str
    operand: Any


@dataclass(frozen=True, slots=True)
class BinOp:
    op: str
    left: Any
    right: Any


@dataclass(frozen=True, slots=True)
class FuncCall:
    name: str
    args: tuple[Any, ...]


class _Parser:
    MAX_DEPTH = 100

    def __init__(self, tokens: list[Token]):
        self.tokens = tokens
        self.pos = 0
        self.depth = 0

    def _enter(self) -> None:
        self.depth += 1
        if self.depth > self.MAX_DEPTH:
            raise ValidationError("formula nesting too deep")

    def _leave(self) -> None:
        self.depth -= 1

    def peek(self, offset: int = 0) -> Token:
        i = self.pos + offset
        return self.tokens[i] if i < len(self.tokens) else self.tokens[-1]

    def consume(self, kind: str | None = None) -> Token:
        tok = self.peek()
        if kind is not None and tok.kind != kind:
            raise ValidationError(f"expected {kind}, got {tok.kind} ({tok.text!r})")
        self.pos += 1
        return tok

    def parse(self) -> Any:
        node = self._comparison()
        if self.peek().kind != "EOF":
            raise ValidationError(f"unexpected token {self.peek().text!r}")
        return node

    def _comparison(self) -> Any:
        left = self._concat()
        while self.peek().kind == "OP" and self.peek().text in ("=", "==", "<>", "!=", "<", "<=", ">", ">="):
            op = self.consume().text
            right = self._concat()
            left = BinOp(op, left, right)
        return left

    def _concat(self) -> Any:
        left = self._additive()
        while self.peek().kind == "OP" and self.peek().text == "&":
            op = self.consume().text
            right = self._additive()
            left = BinOp(op, left, right)
        return left

    def _additive(self) -> Any:
        left = self._multiplicative()
        while self.peek().kind == "OP" and self.peek().text in ("+", "-"):
            op = self.consume().text
            right = self._multiplicative()
            left = BinOp(op, left, right)
        return left

    def _multiplicative(self) -> Any:
        left = self._unary()
        while self.peek().kind == "OP" and self.peek().text in ("*", "/"):
            op = self.consume().text
            right = self._unary()
            left = BinOp(op, left, right)
        return left

    def _unary(self) -> Any:
        if self.peek().kind == "OP" and self.peek().text in ("+", "-"):
            op = self.consume().text
            return UnaryOp(op, self._unary())
        return self._power()

    def _power(self) -> Any:
        left = self._postfix()
        if self.peek().kind == "OP" and self.peek().text == "^":
            self.consume()
            right = self._unary()  # right-associative, allows 2^-3
            return BinOp("^", left, right)
        return left

    def _postfix(self) -> Any:
        node = self._primary()
        while self.peek().kind == "OP" and self.peek().text == "%":
            self.consume()
            node = UnaryOp("%", node)
        return node

    def _primary(self) -> Any:
        tok = self.peek()
        if tok.kind == "NUMBER":
            self.consume()
            try:
                d = Decimal(tok.text)
            except InvalidOperation as e:
                raise ValidationError(f"bad number: {tok.text}") from e
            return NumLit(d)
        if tok.kind == "STRING":
            self.consume()
            return StrLit(tok.text)
        if tok.kind == "ERROR":
            self.consume()
            return ErrLit(CellError(tok.text))
        if tok.kind == "REF":
            self.consume()
            ref = parse_ref(tok.text)
            assert ref is not None
            if self.peek().kind == "COLON":
                self.consume("COLON")
                tok2 = self.consume("REF")
                ref2 = parse_ref(tok2.text)
                assert ref2 is not None
                return RangeNode(ref, ref2)
            return RefNode(ref)
        if tok.kind == "IDENT":
            self.consume()
            up = tok.text.upper()
            if self.peek().kind == "LPAREN":
                self.consume("LPAREN")
                self._enter()
                try:
                    args: list[Any] = []
                    if self.peek().kind != "RPAREN":
                        args.append(self._comparison())
                        while self.peek().kind == "COMMA":
                            self.consume("COMMA")
                            args.append(self._comparison())
                    self.consume("RPAREN")
                    return FuncCall(up, tuple(args))
                finally:
                    self._leave()
            if up == "TRUE":
                return BoolLit(True)
            if up == "FALSE":
                return BoolLit(False)
            return ErrLit(ERR_NAME)
        if tok.kind == "LPAREN":
            self.consume("LPAREN")
            self._enter()
            try:
                expr = self._comparison()
                self.consume("RPAREN")
                return expr
            finally:
                self._leave()
        raise ValidationError(f"unexpected token {tok.text!r}")


def parse_formula(expr: str) -> Any:
    """Parse formula text (without leading '=') into an AST."""
    tokens = tokenize_formula(expr)
    return _Parser(tokens).parse()


# =============================================================================
# Formula Evaluation
# =============================================================================

def _to_number(v: Any) -> Decimal | CellError:
    if isinstance(v, CellError):
        return v
    if v is None:
        return Decimal(0)
    if isinstance(v, bool):
        return Decimal(1) if v else Decimal(0)
    if isinstance(v, Decimal):
        return v
    if isinstance(v, str):
        s = v.strip()
        if s == "":
            return Decimal(0)
        parsed = parse_literal(s)
        if isinstance(parsed, Decimal):
            return parsed
        return ERR_VALUE
    return ERR_VALUE


def _to_bool(v: Any) -> bool | CellError:
    if isinstance(v, CellError):
        return v
    if v is None:
        return False
    if isinstance(v, bool):
        return v
    if isinstance(v, Decimal):
        return v != 0
    if isinstance(v, str):
        up = v.strip().upper()
        if up == "TRUE":
            return True
        if up == "FALSE":
            return False
        return ERR_VALUE
    return ERR_VALUE


def _to_str(v: Any) -> str | CellError:
    if isinstance(v, CellError):
        return v
    return format_cell_value(v)


def _compare_values(a: Any, b: Any) -> int:
    """Spreadsheet comparison order: None acts as 0/''/False against matching type."""
    if a is None and b is None:
        return 0
    if a is None:
        if isinstance(b, Decimal):
            a = Decimal(0)
        elif isinstance(b, bool):
            a = False
        elif isinstance(b, str):
            a = ""
    elif b is None:
        if isinstance(a, Decimal):
            b = Decimal(0)
        elif isinstance(a, bool):
            b = False
        elif isinstance(a, str):
            b = ""
    if type(a) is type(b):
        if isinstance(a, str):
            la, lb = a.casefold(), b.casefold()
            return (la > lb) - (la < lb)
        return (a > b) - (a < b)
    # Cross-type ordering (numbers < strings < booleans, like Excel)
    rank = lambda x: 0 if isinstance(x, Decimal) else (1 if isinstance(x, str) else 2)  # noqa: E731
    return (rank(a) > rank(b)) - (rank(a) < rank(b))


def _make_criteria_matcher(criteria: Any):
    """Build predicate(val) -> bool for SUMIF / COUNTIF."""
    if isinstance(criteria, str):
        m = re.match(r"^(<=|>=|<>|!=|=|<|>)(.*)$", criteria.strip())
        if m:
            op, rhs_s = m.group(1), m.group(2).strip()
            rhs = parse_literal(rhs_s) if rhs_s != "" else ""

            def pred(val: Any) -> bool:
                if isinstance(val, CellError):
                    return False
                if val is None:
                    return False
                if op in ("<", "<=", ">", ">=") and type(val) is not type(rhs):
                    return False
                c = _compare_values(val, rhs)
                if op == "=":
                    return c == 0
                if op in ("<>", "!="):
                    return c != 0
                if op == "<":
                    return c < 0
                if op == "<=":
                    return c <= 0
                if op == ">":
                    return c > 0
                if op == ">=":
                    return c >= 0
                return False

            return pred
    target = parse_literal(criteria) if isinstance(criteria, str) else criteria

    def eq_pred(val: Any) -> bool:
        if isinstance(val, CellError) or val is None:
            return False
        return _compare_values(val, target) == 0

    return eq_pred


class _Evaluator:
    def __init__(self, sheet: "Sheet"):
        self.sheet = sheet
        self.cache: dict[str, CellEval] = {}
        self.visiting: set[str] = set()
        # Pre-index populated cell coordinates as (row, col, coord) for fast sparse range scans
        self._populated: list[tuple[int, int, str]] = []
        for coord in sheet.cells:
            r, c = parse_coord(coord)
            self._populated.append((r, c, coord))
        self._populated.sort()

    def eval_cell(self, coord: str) -> CellEval:
        if coord in self.cache:
            return self.cache[coord]
        raw = self.sheet.cells.get(coord, "")
        if coord in self.visiting:
            return CellEval(coord, raw, ERR_CYCLE, str(ERR_CYCLE), raw.startswith("="), False, True)
        if not raw:
            res = CellEval(coord, "", None, "", False, False, False)
            self.cache[coord] = res
            return res
        if not raw.startswith("="):
            val = parse_literal(raw)
            res = CellEval(
                coord=coord,
                raw=raw,
                value=val,
                display=format_cell_value(val),
                is_formula=False,
                is_number=isinstance(val, Decimal),
                is_error=isinstance(val, CellError),
            )
            self.cache[coord] = res
            return res
        self.visiting.add(coord)
        try:
            expr = raw[1:].strip()
            if not expr:
                val: Any = ERR_ERROR
            else:
                try:
                    ast = parse_formula(expr)
                except (ValidationError, RecursionError):
                    val = ERR_ERROR
                else:
                    try:
                        val = self._eval_node(ast)
                        if isinstance(val, Decimal) and (not val.is_finite() or val.adjusted() >= 100):
                            val = ERR_NUM
                    except RecursionError:
                        val = ERR_ERROR
                    except (InvalidOperation, ArithmeticError, OverflowError, ValueError):
                        val = ERR_NUM
        finally:
            self.visiting.discard(coord)
        res = CellEval(
            coord=coord,
            raw=raw,
            value=val,
            display=format_cell_value(val),
            is_formula=True,
            is_number=isinstance(val, Decimal),
            is_error=isinstance(val, CellError),
        )
        self.cache[coord] = res
        return res

    def _range_bounds(self, node: RangeNode) -> tuple[int, int, int, int]:
        r1, r2 = sorted((node.start.row, node.end.row))
        c1, c2 = sorted((node.start.col, node.end.col))
        return r1, c1, r2, c2

    def _populated_in_range(self, node: RangeNode) -> list[tuple[int, int, str]]:
        r1, c1, r2, c2 = self._range_bounds(node)
        return [(r, c, coord) for r, c, coord in self._populated if r1 <= r <= r2 and c1 <= c <= c2]

    def _iter_arg_values(self, args: tuple[Any, ...], *, skip_empty_ranges: bool = True) -> list[Any]:
        """Flatten arguments (including ranges) into values."""
        out: list[Any] = []
        for a in args:
            if isinstance(a, RangeNode):
                if skip_empty_ranges:
                    for _, _, coord in self._populated_in_range(a):
                        out.append(self.eval_cell(coord).value)
                else:
                    r1, c1, r2, c2 = self._range_bounds(a)
                    area = (r2 - r1 + 1) * (c2 - c1 + 1)
                    if area > 50_000:
                        return [ERR_NUM]
                    for r in range(r1, r2 + 1):
                        for c in range(c1, c2 + 1):
                            coord = format_coord(r, c)
                            out.append(self.eval_cell(coord).value if coord in self.sheet.cells else None)
            else:
                out.append(self._eval_node(a))
        return out

    def _collect_numbers(self, args: tuple[Any, ...]) -> list[Decimal] | CellError:
        """Collect numeric values (ranges skip non-numeric/empty; direct args coerce)."""
        nums: list[Decimal] = []
        for a in args:
            if isinstance(a, RangeNode):
                for _, _, coord in self._populated_in_range(a):
                    v = self.eval_cell(coord).value
                    if isinstance(v, CellError):
                        return v
                    if isinstance(v, Decimal):
                        nums.append(v)
            else:
                v = self._eval_node(a)
                if isinstance(v, CellError):
                    return v
                if v is None:
                    continue
                if isinstance(v, Decimal):
                    nums.append(v)
                elif isinstance(v, bool):
                    nums.append(Decimal(1) if v else Decimal(0))
                else:
                    n = _to_number(v)
                    if isinstance(n, CellError):
                        return n
                    nums.append(n)
        return nums

    def _eval_node(self, node: Any) -> Any:
        if isinstance(node, NumLit):
            if not node.value.is_finite() or node.value.adjusted() >= 100:
                return ERR_NUM
            return node.value
        if isinstance(node, StrLit):
            return node.value
        if isinstance(node, BoolLit):
            return node.value
        if isinstance(node, ErrLit):
            return node.error
        if isinstance(node, RefNode):
            return self.eval_cell(node.ref.coord).value
        if isinstance(node, RangeNode):
            return ERR_VALUE  # bare range outside a function
        if isinstance(node, UnaryOp):
            v = self._eval_node(node.operand)
            n = _to_number(v)
            if isinstance(n, CellError):
                return n
            if node.op == "+":
                return n
            if node.op == "-":
                return -n
            if node.op == "%":
                return n / Decimal(100)
            return ERR_ERROR
        if isinstance(node, BinOp):
            return self._eval_binop(node)
        if isinstance(node, FuncCall):
            return self._eval_func(node)
        return ERR_ERROR

    def _eval_binop(self, node: BinOp) -> Any:
        lv = self._eval_node(node.left)
        if isinstance(lv, CellError):
            return lv
        rv = self._eval_node(node.right)
        if isinstance(rv, CellError):
            return rv
        op = node.op
        if op == "&":
            ls, rs = _to_str(lv), _to_str(rv)
            if isinstance(ls, CellError):
                return ls
            if isinstance(rs, CellError):
                return rs
            if len(ls) + len(rs) > MAX_CELL_STRING:
                return ERR_VALUE
            return ls + rs
        if op in ("=", "==", "<>", "!=", "<", "<=", ">", ">="):
            c = _compare_values(lv, rv)
            if op in ("=", "=="):
                return c == 0
            if op in ("<>", "!="):
                return c != 0
            if op == "<":
                return c < 0
            if op == "<=":
                return c <= 0
            if op == ">":
                return c > 0
            return c >= 0
        ln = _to_number(lv)
        if isinstance(ln, CellError):
            return ln
        rn = _to_number(rv)
        if isinstance(rn, CellError):
            return rn
        try:
            if op == "+":
                res = ln + rn
            elif op == "-":
                res = ln - rn
            elif op == "*":
                res = ln * rn
            elif op == "/":
                if rn == 0:
                    return ERR_DIV0
                res = ln / rn
            elif op == "^":
                if abs(rn) > Decimal(1000):
                    return ERR_NUM
                if rn == rn.to_integral_value() and abs(rn) <= 1000:
                    if ln == 0 and rn < 0:
                        return ERR_DIV0
                    res = ln ** int(rn)
                else:
                    if ln < 0:
                        return ERR_NUM
                    if ln == 0 and rn < 0:
                        return ERR_DIV0
                    f = float(ln) ** float(rn)
                    if not math.isfinite(f):
                        return ERR_NUM
                    res = Decimal(str(f))
            else:
                return ERR_ERROR
            if not res.is_finite() or res.adjusted() >= 100:
                return ERR_NUM
            return res
        except (InvalidOperation, ArithmeticError, OverflowError, ValueError):
            return ERR_NUM

    def _eval_func(self, call: FuncCall) -> Any:
        name = call.name
        args = call.args

        # Short-circuit / error-catching functions first
        if name == "IF":
            if len(args) not in (2, 3):
                return ERR_VALUE
            cond = _to_bool(self._eval_node(args[0]))
            if isinstance(cond, CellError):
                return cond
            if cond:
                return self._eval_node(args[1])
            return self._eval_node(args[2]) if len(args) == 3 else False

        if name == "IFERROR":
            if len(args) != 2:
                return ERR_VALUE
            v = self._eval_node(args[0])
            return self._eval_node(args[1]) if isinstance(v, CellError) else v

        if name == "ISERROR":
            if len(args) != 1:
                return ERR_VALUE
            return isinstance(self._eval_node(args[0]), CellError)

        if name == "ISBLANK":
            if len(args) != 1:
                return ERR_VALUE
            return self._eval_node(args[0]) is None

        if name == "ISNUMBER":
            if len(args) != 1:
                return ERR_VALUE
            v = self._eval_node(args[0])
            return isinstance(v, Decimal)

        # Aggregates
        if name == "SUM":
            nums = self._collect_numbers(args)
            if isinstance(nums, CellError):
                return nums
            return sum(nums, Decimal(0))

        if name in ("AVG", "AVERAGE"):
            nums = self._collect_numbers(args)
            if isinstance(nums, CellError):
                return nums
            if not nums:
                return ERR_DIV0
            return sum(nums, Decimal(0)) / Decimal(len(nums))

        if name == "MIN":
            nums = self._collect_numbers(args)
            if isinstance(nums, CellError):
                return nums
            return min(nums) if nums else Decimal(0)

        if name == "MAX":
            nums = self._collect_numbers(args)
            if isinstance(nums, CellError):
                return nums
            return max(nums) if nums else Decimal(0)

        if name == "MEDIAN":
            nums = self._collect_numbers(args)
            if isinstance(nums, CellError):
                return nums
            if not nums:
                return ERR_NUM
            s = sorted(nums)
            mid = len(s) // 2
            return s[mid] if len(s) % 2 == 1 else (s[mid - 1] + s[mid]) / Decimal(2)

        if name == "PRODUCT":
            nums = self._collect_numbers(args)
            if isinstance(nums, CellError):
                return nums
            if not nums:
                return Decimal(0)
            p = Decimal(1)
            for x in nums:
                p *= x
                if abs(p) >= Decimal("1e100"):
                    return ERR_NUM
            return p

        if name == "STDEV":
            nums = self._collect_numbers(args)
            if isinstance(nums, CellError):
                return nums
            if len(nums) < 2:
                return ERR_DIV0
            mean = sum(nums, Decimal(0)) / Decimal(len(nums))
            var = sum((x - mean) ** 2 for x in nums) / Decimal(len(nums) - 1)
            return var.sqrt()

        if name == "COUNT":
            nums = self._collect_numbers(args)
            if isinstance(nums, CellError):
                return nums
            return Decimal(len(nums))

        if name == "COUNTA":
            vals = self._iter_arg_values(args, skip_empty_ranges=True)
            return Decimal(sum(1 for v in vals if v is not None and v != ""))

        if name == "COUNTBLANK":
            if len(args) != 1:
                return ERR_VALUE
            a = args[0]
            if isinstance(a, RangeNode):
                r1, c1, r2, c2 = self._range_bounds(a)
                total = (r2 - r1 + 1) * (c2 - c1 + 1)
                non_blank = 0
                for _, _, coord in self._populated_in_range(a):
                    v = self.eval_cell(coord).value
                    if v is not None and v != "":
                        non_blank += 1
                return Decimal(total - non_blank)
            v = self._eval_node(a)
            return Decimal(1 if (v is None or v == "") else 0)

        # Conditional aggregates
        if name == "COUNTIF":
            if len(args) != 2 or not isinstance(args[0], RangeNode):
                return ERR_VALUE
            crit = self._eval_node(args[1])
            if isinstance(crit, CellError):
                return crit
            pred = _make_criteria_matcher(crit)
            cnt = 0
            for _, _, coord in self._populated_in_range(args[0]):
                if pred(self.eval_cell(coord).value):
                    cnt += 1
            return Decimal(cnt)

        if name == "SUMIF":
            if len(args) not in (2, 3) or not isinstance(args[0], RangeNode):
                return ERR_VALUE
            crit = self._eval_node(args[1])
            if isinstance(crit, CellError):
                return crit
            pred = _make_criteria_matcher(crit)
            r1, c1, _, _ = self._range_bounds(args[0])
            if len(args) == 3:
                if not isinstance(args[2], RangeNode):
                    return ERR_VALUE
                sr1, sc1, _, _ = self._range_bounds(args[2])
            else:
                sr1, sc1 = r1, c1
            total = Decimal(0)
            for r, c, coord in self._populated_in_range(args[0]):
                if pred(self.eval_cell(coord).value):
                    tr, tc = sr1 + (r - r1), sc1 + (c - c1)
                    if 0 <= tr < MAX_ROWS and 0 <= tc < MAX_COLS:
                        sv = self.eval_cell(format_coord(tr, tc)).value
                        if isinstance(sv, CellError):
                            return sv
                        if isinstance(sv, Decimal):
                            total += sv
            return total

        # Logic
        if name == "AND":
            if not args:
                return ERR_VALUE
            for v in self._iter_arg_values(args, skip_empty_ranges=True):
                b = _to_bool(v)
                if isinstance(b, CellError):
                    return b
                if not b:
                    return False
            return True

        if name == "OR":
            if not args:
                return ERR_VALUE
            for v in self._iter_arg_values(args, skip_empty_ranges=True):
                b = _to_bool(v)
                if isinstance(b, CellError):
                    return b
                if b:
                    return True
            return False

        if name == "NOT":
            if len(args) != 1:
                return ERR_VALUE
            b = _to_bool(self._eval_node(args[0]))
            return b if isinstance(b, CellError) else (not b)

        # Math
        if name == "ABS":
            if len(args) != 1:
                return ERR_VALUE
            n = _to_number(self._eval_node(args[0]))
            return n if isinstance(n, CellError) else abs(n)

        if name == "SIGN":
            if len(args) != 1:
                return ERR_VALUE
            n = _to_number(self._eval_node(args[0]))
            if isinstance(n, CellError):
                return n
            return Decimal(1 if n > 0 else (-1 if n < 0 else 0))

        if name == "SQRT":
            if len(args) != 1:
                return ERR_VALUE
            n = _to_number(self._eval_node(args[0]))
            if isinstance(n, CellError):
                return n
            if n < 0:
                return ERR_NUM
            return n.sqrt()

        if name == "ROUND":
            if len(args) not in (1, 2):
                return ERR_VALUE
            n = _to_number(self._eval_node(args[0]))
            if isinstance(n, CellError):
                return n
            digits = 0
            if len(args) == 2:
                d = _to_number(self._eval_node(args[1]))
                if isinstance(d, CellError):
                    return d
                if abs(d) > 20:
                    return ERR_NUM
                digits = int(d)
            q = Decimal(10) ** (-digits)
            try:
                return n.quantize(q, rounding=ROUND_HALF_UP)
            except InvalidOperation:
                return ERR_NUM

        if name in ("FLOOR", "INT"):
            if len(args) != 1:
                return ERR_VALUE
            n = _to_number(self._eval_node(args[0]))
            return n if isinstance(n, CellError) else Decimal(math.floor(n))

        if name in ("CEIL", "CEILING"):
            if len(args) != 1:
                return ERR_VALUE
            n = _to_number(self._eval_node(args[0]))
            return n if isinstance(n, CellError) else Decimal(math.ceil(n))

        if name == "MOD":
            if len(args) != 2:
                return ERR_VALUE
            a = _to_number(self._eval_node(args[0]))
            b = _to_number(self._eval_node(args[1]))
            if isinstance(a, CellError):
                return a
            if isinstance(b, CellError):
                return b
            if b == 0:
                return ERR_DIV0
            return a % b

        if name in ("POW", "POWER"):
            if len(args) != 2:
                return ERR_VALUE
            return self._eval_binop(BinOp("^", args[0], args[1]))

        # Text
        if name == "LEN":
            if len(args) != 1:
                return ERR_VALUE
            s = _to_str(self._eval_node(args[0]))
            return s if isinstance(s, CellError) else Decimal(len(s))

        if name == "LOWER":
            if len(args) != 1:
                return ERR_VALUE
            s = _to_str(self._eval_node(args[0]))
            return s if isinstance(s, CellError) else s.lower()

        if name == "UPPER":
            if len(args) != 1:
                return ERR_VALUE
            s = _to_str(self._eval_node(args[0]))
            return s if isinstance(s, CellError) else s.upper()

        if name == "TRIM":
            if len(args) != 1:
                return ERR_VALUE
            s = _to_str(self._eval_node(args[0]))
            return s if isinstance(s, CellError) else " ".join(s.split())

        if name == "LEFT":
            if len(args) not in (1, 2):
                return ERR_VALUE
            s = _to_str(self._eval_node(args[0]))
            if isinstance(s, CellError):
                return s
            cnt = Decimal(1) if len(args) == 1 else _to_number(self._eval_node(args[1]))
            if isinstance(cnt, CellError) or cnt < 0:
                return ERR_VALUE
            k = len(s) if cnt > len(s) else int(cnt)
            return s[:k]

        if name == "RIGHT":
            if len(args) not in (1, 2):
                return ERR_VALUE
            s = _to_str(self._eval_node(args[0]))
            if isinstance(s, CellError):
                return s
            cnt = Decimal(1) if len(args) == 1 else _to_number(self._eval_node(args[1]))
            if isinstance(cnt, CellError) or cnt < 0:
                return ERR_VALUE
            k = len(s) if cnt > len(s) else int(cnt)
            return "" if k == 0 else s[-k:]

        if name == "MID":
            if len(args) != 3:
                return ERR_VALUE
            s = _to_str(self._eval_node(args[0]))
            if isinstance(s, CellError):
                return s
            start = _to_number(self._eval_node(args[1]))
            cnt = _to_number(self._eval_node(args[2]))
            if isinstance(start, CellError) or isinstance(cnt, CellError) or start < 1 or cnt < 0:
                return ERR_VALUE
            if start > len(s) + 1:
                return ""
            st = int(start) - 1
            k = len(s) if cnt > len(s) else int(cnt)
            return s[st:st + k]

        if name in ("CONCAT", "CONCATENATE"):
            vals = self._iter_arg_values(args, skip_empty_ranges=True)
            parts: list[str] = []
            total_len = 0
            for v in vals:
                if isinstance(v, CellError):
                    return v
                s = format_cell_value(v)
                total_len += len(s)
                if total_len > MAX_CELL_STRING:
                    return ERR_VALUE
                parts.append(s)
            return "".join(parts)

        return ERR_NAME


# =============================================================================
# Formula Reference Rewriting (copy/paste, row/col insert & delete)
# =============================================================================

def _rewrite_formula(raw: str, transform_ref, transform_range=None) -> str:
    """Rewrite cell refs and ranges inside a formula string while leaving
    strings, operators, whitespace, and functions untouched."""
    if not raw.startswith("="):
        return raw
    body = raw[1:]
    try:
        tokens = tokenize_formula(body)
    except ValidationError:
        return raw
    replacements: list[tuple[int, int, str]] = []
    i = 0
    while i < len(tokens):
        tok = tokens[i]
        if tok.kind == "REF":
            ref1 = parse_ref(tok.text)
            assert ref1 is not None
            if (transform_range is not None
                    and i + 2 < len(tokens)
                    and tokens[i + 1].kind == "COLON"
                    and tokens[i + 2].kind == "REF"):
                ref2 = parse_ref(tokens[i + 2].text)
                assert ref2 is not None
                new_text = transform_range(ref1, ref2)
                replacements.append((tok.start, tokens[i + 2].end, new_text))
                i += 3
                continue
            new_text = transform_ref(ref1)
            replacements.append((tok.start, tok.end, new_text))
        i += 1
    if not replacements:
        return raw
    out: list[str] = []
    last = 0
    for start, end, rep in replacements:
        out.append(body[last:start])
        out.append(rep)
        last = end
    out.append(body[last:])
    return "=" + "".join(out)


def shift_formula(raw: str, drow: int, dcol: int) -> str:
    """Shift relative references in a formula by (drow, dcol)."""
    if not raw.startswith("=") or (drow == 0 and dcol == 0):
        return raw

    def shift_one(ref: CellRef) -> str:
        nr = ref.row if ref.abs_row else ref.row + drow
        nc = ref.col if ref.abs_col else ref.col + dcol
        if nr < 0 or nr >= MAX_ROWS or nc < 0 or nc >= MAX_COLS:
            return ERR_REF.code
        return CellRef(nr, nc, ref.abs_row, ref.abs_col).format()

    return _rewrite_formula(raw, shift_one)


def _rewrite_for_insert_row(raw: str, at_row: int) -> str:
    def move(ref: CellRef) -> str:
        nr = ref.row + 1 if ref.row >= at_row else ref.row
        if nr >= MAX_ROWS:
            return ERR_REF.code
        return CellRef(nr, ref.col, ref.abs_row, ref.abs_col).format()

    return _rewrite_formula(raw, move)


def _rewrite_for_delete_row(raw: str, at_row: int) -> str:
    def move_one(ref: CellRef) -> str:
        if ref.row == at_row:
            return ERR_REF.code
        nr = ref.row - 1 if ref.row > at_row else ref.row
        return CellRef(nr, ref.col, ref.abs_row, ref.abs_col).format()

    def move_range(a: CellRef, b: CellRef) -> str:
        lo, hi = min(a.row, b.row), max(a.row, b.row)
        if lo == hi == at_row:
            return ERR_REF.code
        def adj(r: int, is_end: bool) -> int:
            if r > at_row:
                return r - 1
            if r == at_row:
                return r - 1 if is_end else r
            return r
        if a.row <= b.row:
            na, nb = adj(a.row, False), adj(b.row, True)
        else:
            nb, na = adj(b.row, False), adj(a.row, True)
        return (CellRef(na, a.col, a.abs_row, a.abs_col).format()
                + ":" + CellRef(nb, b.col, b.abs_row, b.abs_col).format())

    return _rewrite_formula(raw, move_one, move_range)


def _rewrite_for_insert_col(raw: str, at_col: int) -> str:
    def move(ref: CellRef) -> str:
        nc = ref.col + 1 if ref.col >= at_col else ref.col
        if nc >= MAX_COLS:
            return ERR_REF.code
        return CellRef(ref.row, nc, ref.abs_row, ref.abs_col).format()

    return _rewrite_formula(raw, move)


def _rewrite_for_delete_col(raw: str, at_col: int) -> str:
    def move_one(ref: CellRef) -> str:
        if ref.col == at_col:
            return ERR_REF.code
        nc = ref.col - 1 if ref.col > at_col else ref.col
        return CellRef(ref.row, nc, ref.abs_row, ref.abs_col).format()

    def move_range(a: CellRef, b: CellRef) -> str:
        lo, hi = min(a.col, b.col), max(a.col, b.col)
        if lo == hi == at_col:
            return ERR_REF.code
        def adj(c: int, is_end: bool) -> int:
            if c > at_col:
                return c - 1
            if c == at_col:
                return c - 1 if is_end else c
            return c
        if a.col <= b.col:
            na, nb = adj(a.col, False), adj(b.col, True)
        else:
            nb, na = adj(b.col, False), adj(a.col, True)
        return (CellRef(a.row, na, a.abs_row, a.abs_col).format()
                + ":" + CellRef(b.row, nb, b.abs_row, b.abs_col).format())

    return _rewrite_formula(raw, move_one, move_range)


# =============================================================================
# Sheet Model
# =============================================================================

@dataclass(slots=True)
class Sheet:
    cells: dict[str, str]
    col_widths: dict[str, int]

    @classmethod
    def empty(cls) -> "Sheet":
        return cls({}, {})

    def copy(self) -> "Sheet":
        return Sheet(dict(self.cells), dict(self.col_widths))

    @classmethod
    def loads(cls, text: str) -> "Sheet":
        s = text.strip()
        if not s:
            return cls.empty()
        try:
            data = json.loads(s)
        except json.JSONDecodeError as e:
            raise ValidationError(f"invalid spreadsheet JSON: {e}") from e
        if not isinstance(data, dict):
            raise ValidationError("spreadsheet JSON must be an object")
        raw_cells = data.get("cells", {})
        if not isinstance(raw_cells, dict):
            raise ValidationError("spreadsheet 'cells' must be an object")
        cells: dict[str, str] = {}
        for k, v in raw_cells.items():
            if not isinstance(k, str):
                raise ValidationError(f"invalid cell key: {k!r}")
            r, c = parse_coord(k)
            canon = format_coord(r, c)
            if isinstance(v, dict) and "raw" in v:
                v = v["raw"]
            if not isinstance(v, str):
                raise ValidationError(f"cell {canon} value must be a string")
            if v != "":
                cells[canon] = v
        raw_widths = data.get("col_widths", {})
        if not isinstance(raw_widths, dict):
            raise ValidationError("spreadsheet 'col_widths' must be an object")
        col_widths: dict[str, int] = {}
        for k, v in raw_widths.items():
            if not isinstance(k, str) or not isinstance(v, int) or isinstance(v, bool):
                raise ValidationError(f"invalid column width: {k!r}: {v!r}")
            idx = col_to_index(k)
            col_widths[index_to_col(idx)] = max(MIN_COL_WIDTH, min(MAX_COL_WIDTH, v))
        return cls(cells, col_widths)

    def dumps(self) -> str:
        # Sort keys deterministically for stable equality, undo diffs, and JSON export.
        ordered_cells = dict(sorted(self.cells.items(), key=lambda kv: parse_coord(kv[0])))
        ordered_widths = dict(sorted(self.col_widths.items(), key=lambda kv: col_to_index(kv[0])))
        obj: dict[str, Any] = {"v": FORMAT_VERSION, "cells": ordered_cells}
        if ordered_widths:
            obj["col_widths"] = ordered_widths
        return json.dumps(obj, ensure_ascii=False, separators=(",", ":"))

    def used_bounds(self) -> tuple[int, int]:
        """(rows, cols) covering all populated cells, or (0, 0) if empty."""
        if not self.cells:
            return 0, 0
        max_r = max_c = -1
        for k in self.cells:
            r, c = parse_coord(k)
            if r > max_r:
                max_r = r
            if c > max_c:
                max_c = c
        return max_r + 1, max_c + 1

    def summary(self) -> str:
        if not self.cells:
            return "empty sheet"
        rows, cols = self.used_bounds()
        n = len(self.cells)
        return f"{rows}×{cols} · {n} {'cell' if n == 1 else 'cells'}"

    def col_width(self, col: int) -> int:
        return self.col_widths.get(index_to_col(col), DEFAULT_COL_WIDTH)

    def set_col_width(self, col: int, width: int) -> "Sheet":
        out = self.copy()
        w = max(MIN_COL_WIDTH, min(MAX_COL_WIDTH, width))
        key = index_to_col(col)
        if w == DEFAULT_COL_WIDTH:
            out.col_widths.pop(key, None)
        else:
            out.col_widths[key] = w
        return out

    def get_raw(self, row: int, col: int) -> str:
        return self.cells.get(format_coord(row, col), "")

    def set_cell(self, row: int, col: int, raw: str) -> "Sheet":
        coord = format_coord(row, col)
        out = self.copy()
        if raw == "":
            out.cells.pop(coord, None)
        else:
            out.cells[coord] = raw
        return out

    def clear_range(self, r1: int, c1: int, r2: int, c2: int) -> "Sheet":
        lo_r, hi_r = sorted((r1, r2))
        lo_c, hi_c = sorted((c1, c2))
        out = self.copy()
        for k in list(out.cells):
            r, c = parse_coord(k)
            if lo_r <= r <= hi_r and lo_c <= c <= hi_c:
                del out.cells[k]
        return out

    def insert_row(self, at_row: int) -> "Sheet":
        if at_row < 0 or at_row >= MAX_ROWS:
            raise ValidationError("row out of range")
        new_cells: dict[str, str] = {}
        for k, raw in self.cells.items():
            r, c = parse_coord(k)
            nr = r + 1 if r >= at_row else r
            if nr >= MAX_ROWS:
                continue
            new_cells[format_coord(nr, c)] = _rewrite_for_insert_row(raw, at_row)
        return Sheet(new_cells, dict(self.col_widths))

    def delete_row(self, at_row: int) -> "Sheet":
        if at_row < 0 or at_row >= MAX_ROWS:
            raise ValidationError("row out of range")
        new_cells: dict[str, str] = {}
        for k, raw in self.cells.items():
            r, c = parse_coord(k)
            if r == at_row:
                continue
            nr = r - 1 if r > at_row else r
            new_cells[format_coord(nr, c)] = _rewrite_for_delete_row(raw, at_row)
        return Sheet(new_cells, dict(self.col_widths))

    def insert_col(self, at_col: int) -> "Sheet":
        if at_col < 0 or at_col >= MAX_COLS:
            raise ValidationError("column out of range")
        new_cells: dict[str, str] = {}
        for k, raw in self.cells.items():
            r, c = parse_coord(k)
            nc = c + 1 if c >= at_col else c
            if nc >= MAX_COLS:
                continue
            new_cells[format_coord(r, nc)] = _rewrite_for_insert_col(raw, at_col)
        new_widths: dict[str, int] = {}
        for k, w in self.col_widths.items():
            c = col_to_index(k)
            nc = c + 1 if c >= at_col else c
            if nc < MAX_COLS:
                new_widths[index_to_col(nc)] = w
        return Sheet(new_cells, new_widths)

    def delete_col(self, at_col: int) -> "Sheet":
        if at_col < 0 or at_col >= MAX_COLS:
            raise ValidationError("column out of range")
        new_cells: dict[str, str] = {}
        for k, raw in self.cells.items():
            r, c = parse_coord(k)
            if c == at_col:
                continue
            nc = c - 1 if c > at_col else c
            new_cells[format_coord(r, nc)] = _rewrite_for_delete_col(raw, at_col)
        new_widths: dict[str, int] = {}
        for k, w in self.col_widths.items():
            c = col_to_index(k)
            if c == at_col:
                continue
            nc = c - 1 if c > at_col else c
            new_widths[index_to_col(nc)] = w
        return Sheet(new_cells, new_widths)

    def copy_range(self, r1: int, c1: int, r2: int, c2: int) -> list[list[str]]:
        lo_r, hi_r = sorted((r1, r2))
        lo_c, hi_c = sorted((c1, c2))
        return [
            [self.get_raw(r, c) for c in range(lo_c, hi_c + 1)]
            for r in range(lo_r, hi_r + 1)
        ]

    def paste_block(self, dest_r: int, dest_c: int, block: list[list[str]],
                    *, src_origin: tuple[int, int] | None = None,
                    dest_end: tuple[int, int] | None = None) -> "Sheet":
        """Paste a 2D block of raw strings at (dest_r, dest_c).
        If src_origin is provided, formulas are shifted relative to (target - src).
        If dest_end is provided and covers a range whose dimensions are an exact
        multiple of `block` (e.g. a 1×1 formula cell pasted into C2:C10, or a
        1×N row pasted into multiple rows), `block` is tiled across the range
        with per-tile relative formula shifting."""
        if not block:
            return self.copy()
        bh = len(block)
        bw = max((len(r) for r in block), default=0)
        if bw == 0:
            return self.copy()

        lo_r, lo_c = dest_r, dest_c
        hi_r, hi_c = dest_r + bh - 1, dest_c + bw - 1
        if dest_end is not None:
            lo_r, end_r = sorted((dest_r, dest_end[0]))
            lo_c, end_c = sorted((dest_c, dest_end[1]))
            th = end_r - lo_r + 1
            tw = end_c - lo_c + 1
            if th % bh == 0 and tw % bw == 0:
                hi_r, hi_c = end_r, end_c
            else:
                hi_r, hi_c = lo_r + bh - 1, lo_c + bw - 1

        out = self.copy()
        for tr in range(lo_r, min(hi_r + 1, MAX_ROWS)):
            bi = (tr - lo_r) % bh
            row_vals = block[bi]
            for tc in range(lo_c, min(hi_c + 1, MAX_COLS)):
                bj = (tc - lo_c) % bw
                raw = row_vals[bj] if bj < len(row_vals) else ""
                if src_origin is not None:
                    drow = tr - (src_origin[0] + bi)
                    dcol = tc - (src_origin[1] + bj)
                    val = shift_formula(raw, drow, dcol)
                else:
                    val = raw
                coord = format_coord(tr, tc)
                if val == "":
                    out.cells.pop(coord, None)
                else:
                    out.cells[coord] = val
        return out

    def jump_edge(self, row: int, col: int, drow: int, dcol: int) -> tuple[int, int]:
        """Excel-style Ctrl+Arrow jump along row or column to the edge of a
        contiguous block of populated cells (or the next populated cell)."""
        assert (drow == 0) != (dcol == 0)
        ur, uc = self.used_bounds()
        if drow != 0:
            # Collect populated rows in this column
            pop = sorted(r for k in self.cells for r, c in (parse_coord(k),) if c == col)
            pop_set = set(pop)
            if drow > 0:
                max_r = max(ur - 1, row)
                if row in pop_set and (row + 1) in pop_set:
                    r = row + 1
                    while (r + 1) in pop_set:
                        r += 1
                    return r, col
                nxt = next((r for r in pop if r > row), None)
                return (nxt if nxt is not None else max_r), col
            else:
                if row in pop_set and (row - 1) in pop_set:
                    r = row - 1
                    while (r - 1) in pop_set:
                        r -= 1
                    return r, col
                prev = next((r for r in reversed(pop) if r < row), None)
                return (prev if prev is not None else 0), col
        else:
            pop = sorted(c for k in self.cells for r, c in (parse_coord(k),) if r == row)
            pop_set = set(pop)
            if dcol > 0:
                max_c = max(uc - 1, col)
                if col in pop_set and (col + 1) in pop_set:
                    c = col + 1
                    while (c + 1) in pop_set:
                        c += 1
                    return row, c
                nxt = next((c for c in pop if c > col), None)
                return row, (nxt if nxt is not None else max_c)
            else:
                if col in pop_set and (col - 1) in pop_set:
                    c = col - 1
                    while (c - 1) in pop_set:
                        c -= 1
                    return row, c
                prev = next((c for c in reversed(pop) if c < col), None)
                return row, (prev if prev is not None else 0)

    def evaluate(self) -> dict[str, CellEval]:
        """Evaluate every populated cell in the sheet."""
        ev = _Evaluator(self)
        return {coord: ev.eval_cell(coord) for coord in self.cells}

    def selection_stats(self, evaluated: dict[str, CellEval],
                        r1: int, c1: int, r2: int, c2: int) -> dict[str, Any]:
        """Aggregate stats for a selected rectangle."""
        lo_r, hi_r = sorted((r1, r2))
        lo_c, hi_c = sorted((c1, c2))
        count = 0
        nums: list[Decimal] = []
        for coord, ce in evaluated.items():
            r, c = parse_coord(coord)
            if lo_r <= r <= hi_r and lo_c <= c <= hi_c:
                count += 1
                if ce.is_number:
                    nums.append(ce.value)
        total = sum(nums, Decimal(0)) if nums else None
        avg = (total / Decimal(len(nums))) if (total is not None and nums) else None
        return {
            "count": count,
            "num_count": len(nums),
            "sum": format_decimal(total) if total is not None else None,
            "avg": format_decimal(avg) if avg is not None else None,
        }

    def to_csv(self, *, evaluated: bool = True) -> str:
        rows, cols = self.used_bounds()
        if rows == 0 or cols == 0:
            return ""
        ev = self.evaluate() if evaluated else None
        buf = io.StringIO()
        w = csv.writer(buf, lineterminator="\n")
        for r in range(rows):
            line = []
            for c in range(cols):
                coord = format_coord(r, c)
                if ev is not None:
                    ce = ev.get(coord)
                    line.append(ce.display if ce is not None else "")
                else:
                    line.append(self.cells.get(coord, ""))
            w.writerow(line)
        return buf.getvalue()

    @classmethod
    def from_csv(cls, text: str) -> "Sheet":
        reader = csv.reader(io.StringIO(text))
        cells: dict[str, str] = {}
        for r, row in enumerate(reader):
            if r >= MAX_ROWS:
                break
            for c, val in enumerate(row):
                if c >= MAX_COLS:
                    break
                if val != "":
                    cells[format_coord(r, c)] = val
        return cls(cells, {})


def parse_clipboard_block(text: str) -> list[list[str]]:
    """Parse pasted clipboard text (TSV from spreadsheets, or plain lines)
    into a 2D block of cell strings."""
    norm = text.replace("\r\n", "\n").replace("\r", "\n")
    if norm.endswith("\n"):
        norm = norm[:-1]
    if not norm:
        return []
    if "\t" in norm:
        return list(csv.reader(io.StringIO(norm), delimiter="\t"))
    return [[line] for line in norm.split("\n")]
