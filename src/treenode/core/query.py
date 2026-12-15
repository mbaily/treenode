"""Composable structured filter DSL v2 for search, saved searches, `:select`,
and query-scoped browsers.

Grammar:
  - Space-separated terms are implicitly ANDed.
  - Uppercase `OR`, `AND`, `NOT`, `-` prefix negation (including `-(...)`),
    and parentheses `(...)` for grouping. Precedence: NOT/- > AND > OR.
    Lowercase `or`/`and`/`not` stay normal name-search words.
  - Tags: `#tag` (exact), `#a/*` (tag + subtags), `#*` (any tag), glob `#*foo*` / `#a?b`.
  - Prefixes:
      type:Name  name:text  notes:text  under:"path or name"
      children:"path or name"  path:"path or name"
      has:field | has:tag | has:tags | has:notes | has:children
      defined:field
      is:trashed | is:tagged | is:leaf | is:root | is:bookmarked
      parent:(...)  child:(...)  ancestor:(...)  descendant:(...)
      Date templates anywhere in the query: {{YYYY-MM-DD}}, {{DD/MM/YYYY}},
        {{dddd, D MMM}}, {{%Y-%m-%d}}, with optional offset {{+1d:YYYY-MM-DD}}.
      sort:key | sort:-key   (name, type, created, modified, depth, or any field)
      group:key | group:-key (top level, once; see `group_results`):
        tag     one group per matching tag (a node can be in several)
        tagset  one group per exact set of matching tags, most tags first
        type, parent, or any field name: one group per value
        FIELD/day|week|month|year, created/..., modified/...: date buckets
          (UTC dates; weeks are ISO, e.g. 2026-W48)
        ancestor, ancestor/N: the ancestor at depth N (1 = top level)
      "Matching tags" are a node's tags that match the query's positive
      #tag terms (all its tags when the query has none).
  - Field & metadata comparisons:
      field=value  !=  <  <=  >  >=  ~text
      Unset checkbox fields defined on a node's type/node evaluate as `false`.
      Built-in metadata: `created`, `modified`, `depth`.
      Relative dates on date/datetime fields and created/modified:
        today, yesterday, tomorrow, ±Nd, ±Nw, ±Nm, ±Ny, ±Nh
  - Bare words match node names (case-insensitive substring).
"""

import calendar
import re
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any

from treenode.core import fields as F
from treenode.core import typesys as T
from treenode.core.fields import Kind
from treenode.core.store import Store
from treenode.core.tags import normalize_tag_pattern, tag_matches
from treenode.errors import NotFoundError, ValidationError


class QueryError(ValidationError):
    pass


# ---- AST --------------------------------------------------------------------

@dataclass(frozen=True, slots=True)
class Term:
    kind: str           # tag, type, name, notes, under, has, defined, cmp, is
    value: str
    field: str | None = None
    op: str | None = None


@dataclass(frozen=True, slots=True)
class NotExpr:
    expr: "Expr"


@dataclass(frozen=True, slots=True)
class AndExpr:
    items: tuple["Expr", ...]


@dataclass(frozen=True, slots=True)
class OrExpr:
    items: tuple["Expr", ...]


@dataclass(frozen=True, slots=True)
class RelExpr:
    rel: str            # parent, child, ancestor, descendant
    sub: "Expr"


@dataclass(frozen=True, slots=True)
class SortSpec:
    key: str
    desc: bool = False


@dataclass(frozen=True, slots=True)
class GroupSpec:
    key: str            # tag, tagset, type, parent, or a field name
    desc: bool = False


@dataclass(frozen=True, slots=True)
class _SortMarker:
    spec: SortSpec


Expr = Term | NotExpr | AndExpr | OrExpr | RelExpr | _SortMarker


@dataclass(frozen=True, slots=True)
class ParsedQuery:
    expr: Expr | None
    sorts: tuple[SortSpec, ...]
    group: GroupSpec | None = None


# ---- Lexer ------------------------------------------------------------------

@dataclass(frozen=True, slots=True)
class _Tok:
    kind: str           # LPAREN, RPAREN, WORD
    value: str
    quoted: bool = False
    leading_quoted: bool = False
    start: int = 0
    end: int = 0


_CMP_RE = re.compile(r"^([^:=<>!~\"]+?)\s*(<=|>=|!=|=|<|>|~)\s*(.*)$", re.S)
_PREFIXES = frozenset({"type", "name", "notes", "text", "under", "children", "path", "has", "defined", "is", "sort", "group"})
_REL_PREFIXES = frozenset({"parent", "child", "ancestor", "descendant"})
_IS_FLAGS = frozenset({"trashed", "tagged", "leaf", "root", "bookmarked"})
_REL_DATE_RE = re.compile(r"^([+-])(\d+)([hdwmy])$", re.I)
_ISO_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_HAS_CODE = re.compile(r"(?<![A-Za-z])[A-Za-z]{3}(?![A-Za-z])")
_DATE_TPL_RE = re.compile(r"\{\{([^{}]*)\}\}")
_DATE_FMT_TOK_RE = re.compile(
    r"\[([^\]]*)\]"
    r"|%[-]?[YymBbhdAaHIMSpjGVuwFT%]"
    r"|GGGG|YYYY|yyyy|YY|yy|MMMM|MMM|MM|M|DDDD|DDD|Do|DD|D|dddd|ddd|dd|d|WW|W|HH|H|hh|h|mm|m|ss|s|Q|E|A|a"
)
_MONTHS_FULL = (
    "January", "February", "March", "April", "May", "June",
    "July", "August", "September", "October", "November", "December",
)
_MONTHS_SHORT = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")
_DAYS_FULL = ("Sunday", "Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday")
_DAYS_SHORT = ("Sun", "Mon", "Tue", "Wed", "Thu", "Fri", "Sat")
_DAYS_MIN = ("Su", "Mo", "Tu", "We", "Th", "Fr", "Sa")

QUERY_HELP_LINES: tuple[tuple[str, str], ...] = (
    ("#tag  #a/*  #*  #*sub*", "Exact tag, nested prefix, any tag, or wildcard glob"),
    ("OR  AND  NOT  -  (...)", "Boolean logic (uppercase OR/AND/NOT; lowercase matches names)"),
    ("completed=false  amt>100", "Field compare (= != < <= > >= ~); unset checkboxes count as false"),
    ("has:field  defined:field", "Explicitly set value vs field defined on type/node"),
    ("has:notes  has:children  has:tag", "Built-in node content/structure/tag presence"),
    ("is:tagged  is:leaf  is:root  is:bookmarked  is:trashed", "Built-in node state flags"),
    ("type:Name  name:txt  notes:txt  text:txt  under:Path", "Type, name, notes, full text (name+notes+fields), or subtree"),
    ("children:Path  path:Path", "Direct children of node (empty if missing) or exact path/name"),
    ("{{YYYY-MM-DD}}  {{+1d:D MMM}}  {{%Y-%m-%d}}", "Current date template anywhere (any format tokens or strftime; optional ±Nd/w/m/y/h)"),
    ("due<=+7d  modified>=today  depth<=2", "Relative dates (today/yesterday/tomorrow/±Nd/w/m/y/h) & metadata"),
    ("parent:(...)  child:(...)  ancestor:(...)  descendant:(...)", "Tree-relational subqueries"),
    ("sort:due  sort:-modified", "Sort results ascending or descending (missing values last)"),
    ("group:tagset  group:tag", "Group results by the exact set of matching tags (most tags first) or by each tag"),
    ("group:type  group:status", "Group results by type, parent, or any field's value (group:-key reverses)"),
    ("group:due/week  group:ancestor", "Group by date bucket (day/week/month/year; also created, modified) or top-level ancestor (ancestor/N)"),
)


def _lex(text: str) -> list[_Tok]:
    tokens: list[_Tok] = []
    cur: list[str] = []
    in_quote = False
    started = False
    had_quote = False
    leading_quoted = False
    tok_start = 0

    def flush(end_pos: int) -> None:
        nonlocal cur, started, had_quote, leading_quoted
        if started:
            tokens.append(_Tok("WORD", "".join(cur), had_quote, leading_quoted, tok_start, end_pos))
            cur = []
            started = False
            had_quote = False
            leading_quoted = False

    for i, ch in enumerate(text):
        if ch == '"':
            if not started:
                leading_quoted = True
                tok_start = i
            in_quote = not in_quote
            started = True
            had_quote = True
        elif not in_quote and ch == "(":
            flush(i)
            tokens.append(_Tok("LPAREN", "(", start=i, end=i + 1))
        elif not in_quote and ch == ")":
            flush(i)
            tokens.append(_Tok("RPAREN", ")", start=i, end=i + 1))
        elif not in_quote and ch.isspace():
            flush(i)
        else:
            if not started:
                tok_start = i
            cur.append(ch)
            started = True
    if in_quote:
        raise QueryError("unterminated quote")
    flush(len(text))
    return tokens


def tokenize(text: str) -> list[str]:
    """Split query text into tokens (preserving parens as separate tokens)."""
    return [t.value for t in _lex(text)]


# ---- Parser -----------------------------------------------------------------

def _parse_atomic(raw: str, leading_quoted: bool) -> Expr:
    negate = False
    tok = raw
    if not leading_quoted and tok.startswith("-") and len(tok) > 1:
        negate = True
        tok = tok[1:]
    atom = _parse_positive_atomic(tok)
    if negate:
        if isinstance(atom, _SortMarker):
            raise QueryError("sort: cannot be negated (use sort:-key for descending)")
        return NotExpr(atom)
    return atom


def _parse_positive_atomic(tok: str) -> Expr:
    if tok.startswith("#"):
        pat = tok[1:]
        try:
            norm = normalize_tag_pattern(pat)
        except ValueError as e:
            raise QueryError(str(e)) from e
        return Term("tag", norm)

    prefix, sep, rest = tok.partition(":")
    if sep:
        p = prefix.lower()
        if p in _REL_PREFIXES:
            if not rest:
                raise QueryError(f"{p}: needs a subquery or term")
            sub = _parse_atomic(rest, False)
            if isinstance(sub, _SortMarker):
                raise QueryError("sort: cannot be used inside a subquery")
            return RelExpr(p, sub)
        if p in _PREFIXES:
            if not rest:
                raise QueryError(f"{p}: needs a value")
            if p == "is":
                flag = rest.lower()
                if flag not in _IS_FLAGS:
                    raise QueryError(f"unknown is:{rest}")
                return Term("is", flag)
            if p == "group":
                raise QueryError("group: can only be used once, at the top level of a query")
            if p == "sort":
                desc = rest.startswith("-")
                key = rest[1:].strip() if desc else rest.strip()
                if not key:
                    raise QueryError("sort: needs a key")
                return _SortMarker(SortSpec(key, desc))
            return Term(p, rest)

    m = _CMP_RE.match(tok)
    if m:
        return Term("cmp", m.group(3), field=m.group(1).strip(), op=m.group(2))
    return Term("name", tok)


class _Parser:
    def __init__(self, tokens: list[_Tok]):
        self.tokens = tokens
        self.pos = 0
        self.paren_depth = 0

    def peek(self, offset: int = 0) -> _Tok | None:
        i = self.pos + offset
        return self.tokens[i] if 0 <= i < len(self.tokens) else None

    def consume(self) -> _Tok:
        t = self.tokens[self.pos]
        self.pos += 1
        return t

    def is_kw(self, kw: str, offset: int = 0) -> bool:
        t = self.peek(offset)
        return t is not None and t.kind == "WORD" and not t.quoted and t.value == kw

    def is_sort_tok(self, offset: int = 0) -> bool:
        t = self.peek(offset)
        if t is None or t.kind != "WORD" or t.leading_quoted:
            return False
        pref, sep, _ = t.value.partition(":")
        return bool(sep) and pref.lower() == "sort"

    def is_group_tok(self, offset: int = 0) -> bool:
        t = self.peek(offset)
        if t is None or t.kind != "WORD" or t.leading_quoted:
            return False
        pref, sep, _ = t.value.partition(":")
        return bool(sep) and pref.lower() == "group"

    def _consume_group(self) -> GroupSpec:
        t = self.consume()
        _, _, rest = t.value.partition(":")
        desc = rest.startswith("-")
        key = (rest[1:] if desc else rest).strip()
        if not key:
            raise QueryError("group: needs a key (tag, tagset, type, parent or a field name)")
        return GroupSpec(key, desc)

    def _consume_sort(self) -> SortSpec:
        t = self.consume()
        _, _, rest = t.value.partition(":")
        if not rest:
            raise QueryError("sort: needs a key")
        desc = rest.startswith("-")
        key = rest[1:].strip() if desc else rest.strip()
        if not key:
            raise QueryError("sort: needs a key")
        return SortSpec(key, desc)

    def parse(self) -> ParsedQuery:
        if not self.tokens:
            return ParsedQuery(None, ())
        sorts: list[SortSpec] = []
        parts: list[Expr] = []
        group: GroupSpec | None = None
        while self.peek() is not None:
            if self.is_sort_tok():
                sorts.append(self._consume_sort())
            elif self.is_group_tok():
                if group is not None:
                    raise QueryError("group: can only be used once, at the top level of a query")
                group = self._consume_group()
            else:
                parts.append(self.parse_or())
        if not parts:
            return ParsedQuery(None, tuple(sorts), group)
        if len(parts) == 1:
            return ParsedQuery(parts[0], tuple(sorts), group)
        return ParsedQuery(AndExpr(tuple(parts)), tuple(sorts), group)

    def parse_or(self) -> Expr:
        items = [self.parse_and()]
        while self.is_kw("OR"):
            self.consume()
            nxt = self.peek()
            if nxt is None or nxt.kind == "RPAREN" or self.is_kw("OR") or self.is_kw("AND"):
                raise QueryError("OR needs a right-hand term")
            if self.is_sort_tok():
                raise QueryError("sort: cannot be used inside OR, NOT, or subqueries")
            items.append(self.parse_and())
        return items[0] if len(items) == 1 else OrExpr(tuple(items))

    def parse_and(self) -> Expr:
        items = [self.parse_not()]
        while True:
            nxt = self.peek()
            if nxt is None or nxt.kind == "RPAREN" or self.is_kw("OR"):
                break
            if self.paren_depth == 0 and (self.is_sort_tok() or self.is_group_tok()):
                break
            if self.is_kw("AND"):
                self.consume()
                nxt2 = self.peek()
                if nxt2 is None or nxt2.kind == "RPAREN" or self.is_kw("OR") or self.is_kw("AND"):
                    raise QueryError("AND needs a right-hand term")
                if self.is_sort_tok():
                    raise QueryError("sort: cannot be used after AND")
            items.append(self.parse_not())
        return items[0] if len(items) == 1 else AndExpr(tuple(items))

    def parse_not(self) -> Expr:
        if self.is_kw("NOT"):
            self.consume()
            nxt = self.peek()
            if nxt is None or nxt.kind == "RPAREN" or self.is_kw("OR") or self.is_kw("AND"):
                raise QueryError("NOT needs a term")
            if self.is_sort_tok():
                raise QueryError("sort: cannot be negated")
            sub = self.parse_not()
            if isinstance(sub, _SortMarker):
                raise QueryError("sort: cannot be negated")
            return NotExpr(sub)
        t = self.peek()
        if t is not None and t.kind == "WORD" and not t.leading_quoted and t.value == "-":
            nxt = self.peek(1)
            if nxt is not None and nxt.kind == "LPAREN":
                self.consume()
                sub = self.parse_primary()
                return NotExpr(sub)
        return self.parse_primary()

    def parse_primary(self) -> Expr:
        t = self.peek()
        if t is None:
            raise QueryError("unexpected end of query")
        if t.kind == "RPAREN":
            raise QueryError("unexpected ')'")
        if t.kind == "LPAREN":
            self.consume()
            if self.peek() is not None and self.peek().kind == "RPAREN":  # type: ignore[union-attr]
                raise QueryError("empty parentheses")
            self.paren_depth += 1
            try:
                inner = self.parse_or()
            finally:
                self.paren_depth -= 1
            closing = self.peek()
            if closing is None or closing.kind != "RPAREN":
                raise QueryError("unterminated '('")
            self.consume()
            return inner
        if self.is_kw("OR") or self.is_kw("AND"):
            raise QueryError(f"unexpected {t.value}")
        if self.is_sort_tok():
            raise QueryError("sort: cannot be used inside parentheses, OR, NOT, or subqueries")

        self.consume()
        # Check relational prefix followed immediately by `(`: e.g. `parent:(...)`, `-child:(...)`
        if not t.leading_quoted:
            negate = False
            w = t.value
            if w.startswith("-") and len(w) > 1:
                negate = True
                w = w[1:]
            if w.endswith(":") and w[:-1].lower() in _REL_PREFIXES:
                nxt = self.peek()
                if nxt is not None and nxt.kind == "LPAREN":
                    self.consume()  # '('
                    if self.peek() is not None and self.peek().kind == "RPAREN":  # type: ignore[union-attr]
                        raise QueryError(f"{w} needs a non-empty subquery")
                    self.paren_depth += 1
                    try:
                        sub = self.parse_or()
                    finally:
                        self.paren_depth -= 1
                    closing = self.peek()
                    if closing is None or closing.kind != "RPAREN":
                        raise QueryError("unterminated '('")
                    self.consume()
                    rel_expr: Expr = RelExpr(w[:-1].lower(), sub)
                    return NotExpr(rel_expr) if negate else rel_expr
        return _parse_atomic(t.value, t.leading_quoted)


def strip_query_prefix(text: str) -> str:
    """Strip a single leading `?` prefix (copied from the navbar search box)."""
    s = text.strip()
    if s.startswith("?"):
        return s[1:].strip()
    return s


def parse_query(text: str) -> ParsedQuery:
    """Parse a v2 filter query string into a `ParsedQuery(expr, sorts)`."""
    return _Parser(_lex(text)).parse()


def combine_tag_query(tag: str, filter_query: str = "") -> str:
    """Compose `#<tag>` with an optional node filter query cleanly (preserving
    parentheses around top-level `OR` and keeping `sort:`/`group:` directives at the end)."""
    q = filter_query.strip()
    if not q:
        return f"#{tag}"
    parsed = parse_query(q)
    if not parsed.sorts and parsed.group is None:
        if isinstance(parsed.expr, OrExpr):
            return f"#{tag} ({q})"
        return f"#{tag} {q}"
    sorts_text = " ".join([_format_sort(s) for s in parsed.sorts]
                          + ([_format_group(parsed.group)] if parsed.group else []))
    if parsed.expr is None:
        return f"#{tag} {sorts_text}"
    # Remove top-level sort:... spans verbatim from q so quoting/parens stay exact.
    raw_toks = _lex(q)
    cut: list[tuple[int, int]] = []
    depth = 0
    for t in raw_toks:
        if t.kind == "LPAREN":
            depth += 1
        elif t.kind == "RPAREN":
            depth = max(0, depth - 1)
        elif depth == 0 and not t.leading_quoted:
            pref, sep, _ = t.value.partition(":")
            if sep and pref.lower() in ("sort", "group"):
                cut.append((t.start, t.end))
    pieces: list[str] = []
    pos = 0
    for s, e in cut:
        pieces.append(q[pos:s])
        pos = e
    pieces.append(q[pos:])
    body = " ".join("".join(pieces).split())
    if not body:
        return f"#{tag} {sorts_text}"
    if isinstance(parsed.expr, OrExpr):
        return f"#{tag} ({body}) {sorts_text}"
    return f"#{tag} {body} {sorts_text}"


def _format_group(g: GroupSpec) -> str:
    prefix = "-" if g.desc else ""
    if any(c.isspace() or c in "()" for c in g.key):
        return f'group:{prefix}"{g.key}"'
    return f"group:{prefix}{g.key}"


def _format_sort(s: SortSpec) -> str:
    prefix = "-" if s.desc else ""
    if any(c.isspace() or c in "()" for c in s.key):
        return f'sort:{prefix}"{s.key}"'
    return f"sort:{prefix}{s.key}"


# ---- Relative date helpers --------------------------------------------------

def _add_months(d: date, months: int) -> date:
    total = (d.year * 12 + (d.month - 1)) + months
    y, m0 = divmod(total, 12)
    m = m0 + 1
    day = min(d.day, calendar.monthrange(y, m)[1])
    return date(y, m, day)


def _ordinal(n: int) -> str:
    if 11 <= (n % 100) <= 13:
        return f"{n}th"
    return f"{n}{({1: 'st', 2: 'nd', 3: 'rd'}.get(n % 10, 'th'))}"


def _shift_local_dt(now_local: datetime, spec: str) -> datetime | None:
    sl = spec.strip().lower()
    if sl == "today":
        return now_local
    if sl == "yesterday":
        d = now_local.date() - timedelta(days=1)
        return now_local.replace(year=d.year, month=d.month, day=d.day)
    if sl == "tomorrow":
        d = now_local.date() + timedelta(days=1)
        return now_local.replace(year=d.year, month=d.month, day=d.day)
    m = _REL_DATE_RE.match(sl)
    if not m:
        return None
    sign = 1 if m.group(1) == "+" else -1
    n = int(m.group(2)) * sign
    unit = m.group(3)
    if unit == "h":
        return (now_local.astimezone(UTC) + timedelta(hours=n)).astimezone(now_local.tzinfo)
    if unit == "d":
        d = now_local.date() + timedelta(days=n)
    elif unit == "w":
        d = now_local.date() + timedelta(weeks=n)
    elif unit == "m":
        d = _add_months(now_local.date(), n)
    else:  # unit == "y"
        d = _add_months(now_local.date(), n * 12)
    return now_local.replace(year=d.year, month=d.month, day=d.day)


def format_date_template(fmt: str, dt: datetime) -> str:
    """Format `dt` (local datetime) using Moment/Day.js tokens, strftime `%` codes,
    and `[literal]` escapes. Matches `formatDateTemplate` in TypeScript exactly."""
    y = dt.year
    mo = dt.month
    d = dt.day
    H = dt.hour
    mi = dt.minute
    s = dt.second
    dow_sun = (dt.weekday() + 1) % 7
    dow_iso = dt.isoweekday()
    iso_year, iso_week, _ = dt.isocalendar()
    doy = dt.timetuple().tm_yday
    quarter = (mo - 1) // 3 + 1
    h12 = H % 12 or 12
    ampm = "AM" if H < 12 else "PM"

    def repl(m: re.Match[str]) -> str:
        lit = m.group(1)
        if lit is not None:
            return lit
        tok = m.group(0)
        if tok.startswith("%"):
            if tok == "%%":
                return "%"
            if tok == "%Y":
                return f"{y:04d}"
            if tok == "%y":
                return f"{y % 100:02d}"
            if tok == "%m":
                return f"{mo:02d}"
            if tok == "%-m":
                return str(mo)
            if tok == "%B":
                return _MONTHS_FULL[mo - 1]
            if tok in ("%b", "%h"):
                return _MONTHS_SHORT[mo - 1]
            if tok == "%d":
                return f"{d:02d}"
            if tok == "%-d":
                return str(d)
            if tok == "%A":
                return _DAYS_FULL[dow_sun]
            if tok == "%a":
                return _DAYS_SHORT[dow_sun]
            if tok == "%H":
                return f"{H:02d}"
            if tok == "%-H":
                return str(H)
            if tok == "%I":
                return f"{h12:02d}"
            if tok == "%-I":
                return str(h12)
            if tok == "%M":
                return f"{mi:02d}"
            if tok == "%-M":
                return str(mi)
            if tok == "%S":
                return f"{s:02d}"
            if tok == "%-S":
                return str(s)
            if tok == "%p":
                return ampm
            if tok == "%j":
                return f"{doy:03d}"
            if tok == "%-j":
                return str(doy)
            if tok == "%G":
                return f"{iso_year:04d}"
            if tok == "%V":
                return f"{iso_week:02d}"
            if tok == "%-V":
                return str(iso_week)
            if tok == "%u":
                return str(dow_iso)
            if tok == "%w":
                return str(dow_sun)
            if tok == "%F":
                return f"{y:04d}-{mo:02d}-{d:02d}"
            if tok == "%T":
                return f"{H:02d}:{mi:02d}:{s:02d}"
            return tok
        if tok == "GGGG":
            return f"{iso_year:04d}"
        if tok in ("YYYY", "yyyy"):
            return f"{y:04d}"
        if tok in ("YY", "yy"):
            return f"{y % 100:02d}"
        if tok == "MMMM":
            return _MONTHS_FULL[mo - 1]
        if tok == "MMM":
            return _MONTHS_SHORT[mo - 1]
        if tok == "MM":
            return f"{mo:02d}"
        if tok == "M":
            return str(mo)
        if tok == "DDDD":
            return f"{doy:03d}"
        if tok == "DDD":
            return str(doy)
        if tok == "Do":
            return _ordinal(d)
        if tok == "DD":
            return f"{d:02d}"
        if tok == "D":
            return str(d)
        if tok == "dddd":
            return _DAYS_FULL[dow_sun]
        if tok == "ddd":
            return _DAYS_SHORT[dow_sun]
        if tok == "dd":
            return _DAYS_MIN[dow_sun]
        if tok == "d":
            return str(dow_sun)
        if tok == "WW":
            return f"{iso_week:02d}"
        if tok == "W":
            return str(iso_week)
        if tok == "HH":
            return f"{H:02d}"
        if tok == "H":
            return str(H)
        if tok == "hh":
            return f"{h12:02d}"
        if tok == "h":
            return str(h12)
        if tok == "mm":
            return f"{mi:02d}"
        if tok == "m":
            return str(mi)
        if tok == "ss":
            return f"{s:02d}"
        if tok == "s":
            return str(s)
        if tok == "Q":
            return str(quarter)
        if tok == "E":
            return str(dow_iso)
        if tok == "A":
            return ampm
        if tok == "a":
            return ampm.lower()
        return tok

    return _DATE_FMT_TOK_RE.sub(repl, fmt)


def _to_local_dt(now: datetime | None) -> datetime:
    if now is None:
        return datetime.now().astimezone()
    if now.tzinfo is None:
        return now.replace(tzinfo=UTC).astimezone()
    if now.tzinfo is UTC:
        return now.astimezone()
    return now


def expand_date_templates(text: str, now: datetime | None = None) -> str:
    """Expand `{{...}}` date templates against `now` (local timezone, or explicit tz).
    Supports optional relative offset prefix, e.g. `{{+1d:YYYY-MM-DD}}`."""
    if "{{" not in text:
        return text
    now_local = _to_local_dt(now)

    def repl(m: re.Match[str]) -> str:
        body = m.group(1)
        if not body.strip():
            raise QueryError("empty date template {{}}")
        head, sep, rest = body.partition(":")
        target = now_local
        fmt = body
        if sep:
            shifted = _shift_local_dt(now_local, head)
            if shifted is not None:
                if not rest:
                    raise QueryError(f"date template {m.group(0)!r} needs a format after ':'")
                target = shifted
                fmt = rest
        return format_date_template(fmt, target)

    return _DATE_TPL_RE.sub(repl, text)


def _parse_date_query(raw: str, now: datetime) -> tuple[str, Any] | None:
    """Parse an absolute or relative date/datetime query token.
    Returns `("date", date)` for date-only expressions or `("datetime", float_utc_ts)`
    for timestamp expressions, or `None` if not parseable."""
    s = raw.strip()
    sl = s.lower()
    now_local = _to_local_dt(now)
    today = now_local.date()

    if sl == "today":
        return ("date", today)
    if sl == "yesterday":
        return ("date", today - timedelta(days=1))
    if sl == "tomorrow":
        return ("date", today + timedelta(days=1))

    m = _REL_DATE_RE.match(sl)
    if m:
        sign = 1 if m.group(1) == "+" else -1
        n = int(m.group(2)) * sign
        unit = m.group(3)
        if unit == "h":
            return ("datetime", (now.astimezone(UTC) + timedelta(hours=n)).timestamp())
        if unit == "d":
            return ("date", today + timedelta(days=n))
        if unit == "w":
            return ("date", today + timedelta(weeks=n))
        if unit == "m":
            return ("date", _add_months(today, n))
        if unit == "y":
            return ("date", _add_months(today, n * 12))

    if _ISO_DATE_RE.match(s):
        try:
            return ("date", date.fromisoformat(s))
        except ValueError:
            return None

    try:
        dt = F.parse(Kind.DATETIME, s)
        return ("datetime", dt.timestamp())
    except ValidationError:
        return None


def _parse_iso_ts(text: str) -> datetime | None:
    try:
        dt = datetime.fromisoformat(text)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=UTC)
        return dt.astimezone(UTC)
    except ValueError:
        return None


# ---- Evaluation -------------------------------------------------------------

def _has_positive_trashed(e: Expr | None, negated: bool = False) -> bool:
    if e is None:
        return False
    if isinstance(e, Term):
        return e.kind == "is" and e.value == "trashed" and not negated
    if isinstance(e, NotExpr):
        return _has_positive_trashed(e.expr, not negated)
    if isinstance(e, (AndExpr, OrExpr)):
        return any(_has_positive_trashed(x, negated) for x in e.items)
    if isinstance(e, RelExpr):
        return _has_positive_trashed(e.sub, False)
    return False


_OPS: dict[str, Callable[[Any, Any], bool]] = {
    "=": lambda a, b: a == b,
    "!=": lambda a, b: a != b,
    "<": lambda a, b: a < b,
    "<=": lambda a, b: a <= b,
    ">": lambda a, b: a > b,
    ">=": lambda a, b: a >= b,
}


class _EvalCtx:
    def __init__(self, store: Store, now: datetime):
        self.store = store
        self.idx = store.index
        self.now = now
        self._type_fields_cache: dict[int, list[F.FieldDef]] | None = None
        self._type_names_cache: dict[int, str] | None = None
        self._node_meta_cache: dict[int, dict] | None = None
        self._bookmarks_cache: set[int] | None = None
        self._tagged_nodes_cache: set[int] | None = None

    def type_fields(self) -> dict[int, list[F.FieldDef]]:
        if self._type_fields_cache is None:
            self._type_fields_cache = {
                ty.id: T.effective_type_fields(self.store, ty.id)
                for ty in T.all_types(self.store)
            }
        return self._type_fields_cache

    def type_names(self) -> dict[int, str]:
        if self._type_names_cache is None:
            self._type_names_cache = {ty.id: ty.name for ty in T.all_types(self.store)}
        return self._type_names_cache

    def node_meta(self) -> dict[int, dict]:
        if self._node_meta_cache is None:
            self._node_meta_cache = {
                r["id"]: r
                for r in self.store.read("SELECT id, notes, created_at, modified_at FROM node")
            }
        return self._node_meta_cache

    def bookmarked_ids(self) -> set[int]:
        if self._bookmarks_cache is None:
            self._bookmarks_cache = {
                r["node_id"] for r in self.store.read("SELECT DISTINCT node_id FROM bookmark")
            }
        return self._bookmarks_cache

    def tagged_ids(self, cands: set[int]) -> set[int]:
        if self._tagged_nodes_cache is None:
            out = {r["node_id"] for r in self.store.read("SELECT DISTINCT node_id FROM node_tag")}
            types_with_tags = {
                ty.id for ty in T.all_types(self.store) if T.default_tags(self.store, ty.id)
            }
            if types_with_tags:
                for nid, e in self.idx.entries.items():
                    if e.type_id in types_with_tags:
                        out.add(nid)
            self._tagged_nodes_cache = out
        return self._tagged_nodes_cache & cands

    def field_rows(self, name: str) -> list[dict]:
        return self.store.read(
            "SELECT fv.node_id, fv.field_def_id, fv.value_text, fv.value_num, fv.currency_code, fd.kind "
            "FROM field_value fv JOIN field_def fd ON fd.id = fv.field_def_id "
            "WHERE fd.name = ? COLLATE NOCASE",
            (name,),
        )

    def defined_node_ids(self, name: str, cands: set[int], *, kind: Kind | None = None) -> dict[int, list[F.FieldDef]]:
        """Map node_id -> matching effective FieldDefs named `name` (case-insensitive)."""
        key = name.casefold()
        tf = self.type_fields()
        type_matches: dict[int, list[F.FieldDef]] = {}
        for tid, defs in tf.items():
            hits = [d for d in defs if d.name.casefold() == key and (kind is None or d.kind is kind)]
            if hits:
                type_matches[tid] = hits

        out: dict[int, list[F.FieldDef]] = {}
        if type_matches:
            for nid in cands:
                e = self.idx.get(nid)
                hits = type_matches.get(e.type_id)
                if hits:
                    out[nid] = list(hits)

        adhoc_sql = (
            "SELECT * FROM field_def WHERE owner_kind = 'node' AND name = ? COLLATE NOCASE"
            + (" AND kind = ?" if kind is not None else "")
        )
        args: tuple[Any, ...] = (name, kind.value) if kind is not None else (name,)
        for r in self.store.read(adhoc_sql, args):
            nid = r["owner_id"]
            if nid in cands:
                out.setdefault(nid, []).append(F.FieldDef.from_row(r))
        return out


def resolve_node_ref(store: Store, ref: str) -> list[int]:
    """Nodes matching a path ("A/B/C", case-insensitive) or, without '/', a name."""
    idx = store.index
    key = ref.casefold()
    if "/" in ref:
        return [i for i in idx.walk() if idx.path(i).casefold() == key]
    return [i for i in idx.walk() if idx.get(i).name.casefold() == key]


def run_query(
    store: Store,
    text: str,
    root: int | None = None,
    *,
    now: datetime | None = None,
) -> list[int]:
    """Matching node ids in tree order (or sorted by `sort:` directives).
    Live nodes only (below `root` if given), unless the query includes a
    positive `is:trashed` term."""
    now_dt = _to_local_dt(now)
    parsed = parse_query(expand_date_templates(text, now_dt))
    idx = store.index

    live_universe = list(idx.walk(root))
    include_trashed = _has_positive_trashed(parsed.expr)
    if include_trashed:
        trashed_universe = sorted(i for i in idx.entries if idx.is_trashed(i))
        universe = live_universe + trashed_universe
    else:
        universe = live_universe

    ctx = _EvalCtx(store, now_dt)
    universe_set = set(universe)
    if parsed.expr is None:
        matched = universe_set
    else:
        matched = _eval_expr(ctx, parsed.expr, universe_set, root=root)

    ordered = [i for i in universe if i in matched]
    if parsed.sorts:
        ordered = _sort_ids(ctx, ordered, parsed.sorts)
    return ordered


def _eval_expr(ctx: _EvalCtx, expr: Expr, universe: set[int], *, root: int | None) -> set[int]:
    if isinstance(expr, Term):
        return _eval_term(ctx, expr, universe)
    if isinstance(expr, NotExpr):
        return universe - _eval_expr(ctx, expr.expr, universe, root=root)
    if isinstance(expr, AndExpr):
        cur = set(universe)
        for item in expr.items:
            if not cur:
                break
            if isinstance(item, NotExpr):
                cur -= _eval_expr(ctx, item.expr, cur, root=root)
            else:
                cur &= _eval_expr(ctx, item, cur, root=root)
        return cur
    if isinstance(expr, OrExpr):
        out: set[int] = set()
        for item in expr.items:
            out |= _eval_expr(ctx, item, universe, root=root)
        return out
    if isinstance(expr, RelExpr):
        return _eval_rel(ctx, expr, universe)
    raise QueryError(f"unexpected expression: {expr!r}")


def _eval_rel(ctx: _EvalCtx, rel: RelExpr, cands: set[int]) -> set[int]:
    idx = ctx.idx
    live_all = set(idx.walk())
    if _has_positive_trashed(rel.sub):
        sub_universe = live_all | {i for i in idx.entries if idx.is_trashed(i)}
    else:
        sub_universe = live_all
    sub_matched = _eval_expr(ctx, rel.sub, sub_universe, root=None)
    if not sub_matched:
        return set()

    out: set[int] = set()
    if rel.rel == "parent":
        for m in sub_matched:
            out.update(idx.children(m))
    elif rel.rel == "child":
        for m in sub_matched:
            p = idx.get(m).parent_id
            if p is not None:
                out.add(p)
    elif rel.rel == "ancestor":
        for m in sub_matched:
            out.update(idx.walk(m))
    elif rel.rel == "descendant":
        for m in sub_matched:
            out.update(idx.ancestors(m))
    return out & cands


def _eval_term(ctx: _EvalCtx, t: Term, cands: set[int]) -> set[int]:
    if t.kind == "tag":
        return _eval_tag(ctx, t, cands)
    if t.kind == "type":
        return _eval_type(ctx, t, cands)
    if t.kind == "name":
        needle = t.value.casefold()
        idx = ctx.idx
        return {i for i in cands if needle in idx.get(i).name.casefold()}
    if t.kind == "notes":
        needle = t.value.casefold()
        meta = ctx.node_meta()
        return {i for i in cands if i in meta and meta[i]["notes"] and needle in meta[i]["notes"].casefold()}
    if t.kind == "text":
        needle = t.value.casefold()
        idx = ctx.idx
        meta = ctx.node_meta()
        out: set[int] = set()
        for i in cands:
            if needle in idx.get(i).name.casefold():
                out.add(i)
            elif i in meta and meta[i]["notes"] and needle in meta[i]["notes"].casefold():
                out.add(i)
        rem = cands - out
        if rem:
            for r in ctx.store.read(
                "SELECT fv.node_id, fv.value_text FROM field_value fv "
                "JOIN field_def fd ON fd.id = fv.field_def_id "
                "WHERE fd.kind IN ('string', 'text')"
            ):
                nid = r["node_id"]
                if nid in rem and r["value_text"] and needle in r["value_text"].casefold():
                    out.add(nid)
                    rem.discard(nid)
        return out
    if t.kind == "under":
        targets = resolve_node_ref(ctx.store, t.value)
        if not targets:
            raise QueryError(f"under: no node {t.value!r}")
        out: set[int] = set()
        for n in targets:
            out.update(ctx.idx.descendants(n))
        return out & cands
    if t.kind == "children":
        targets = resolve_node_ref(ctx.store, t.value)
        out: set[int] = set()
        for n in targets:
            out.update(ctx.idx.children(n))
        return out & cands
    if t.kind == "path":
        targets = resolve_node_ref(ctx.store, t.value)
        return set(targets) & cands
    if t.kind == "is":
        return _eval_is(ctx, t.value, cands)
    if t.kind == "has":
        return _eval_has(ctx, t.value, cands)
    if t.kind == "defined":
        return set(ctx.defined_node_ids(t.value, cands).keys())
    if t.kind == "cmp":
        return _eval_cmp(ctx, t, cands)
    raise QueryError(f"unknown term kind: {t.kind}")


def _eval_tag(ctx: _EvalCtx, t: Term, cands: set[int]) -> set[int]:
    if t.value == "*":
        return ctx.tagged_ids(cands)
    out: set[int] = set()
    for r in ctx.store.read("SELECT DISTINCT node_id, tag FROM node_tag"):
        if r["node_id"] in cands and tag_matches(t.value, r["tag"]):
            out.add(r["node_id"])
    types = {
        ty.id
        for ty in T.all_types(ctx.store)
        if any(tag_matches(t.value, tag) for tag in T.default_tags(ctx.store, ty.id))
    }
    if types:
        idx = ctx.idx
        out.update(i for i in cands if idx.get(i).type_id in types)
    return out & cands


def _eval_type(ctx: _EvalCtx, t: Term, cands: set[int]) -> set[int]:
    try:
        ty = T.find_type(ctx.store, t.value)
    except NotFoundError as e:
        raise QueryError(str(e)) from e
    types = set(T.type_subtree(ctx.store, ty.id))
    idx = ctx.idx
    return {i for i in cands if idx.get(i).type_id in types}


def _eval_is(ctx: _EvalCtx, flag: str, cands: set[int]) -> set[int]:
    idx = ctx.idx
    if flag == "trashed":
        return {i for i in cands if idx.is_trashed(i)}
    if flag == "tagged":
        return ctx.tagged_ids(cands)
    if flag == "leaf":
        return {i for i in cands if idx.is_live(i) and not idx.has_children(i)}
    if flag == "root":
        return {i for i in cands if idx.is_live(i) and idx.get(i).parent_id is None}
    if flag == "bookmarked":
        return ctx.bookmarked_ids() & cands
    raise QueryError(f"unknown is:{flag}")


def _eval_has(ctx: _EvalCtx, what: str, cands: set[int]) -> set[int]:
    wl = what.casefold()
    out: set[int] = set()
    if wl == "notes":
        meta = ctx.node_meta()
        out.update(i for i in cands if i in meta and bool(meta[i]["notes"]))
    elif wl == "children":
        idx = ctx.idx
        out.update(i for i in cands if idx.is_live(i) and idx.has_children(i))
    elif wl in ("tag", "tags"):
        out.update(ctx.tagged_ids(cands))
    # Also union any custom field matching `what` (so custom fields named e.g. "notes" still work)
    out.update(r["node_id"] for r in ctx.field_rows(what) if r["node_id"] in cands)
    return out


def _cmp_datetime_ts(op: str, node_dt: datetime, raw: str, now: datetime) -> bool:
    parsed = _parse_date_query(raw, now)
    if parsed is None:
        return False
    kind, target = parsed
    if kind == "date":
        return _OPS[op](node_dt.astimezone().date(), target)
    return _OPS[op](node_dt.timestamp(), target)


def _eval_meta_cmp(ctx: _EvalCtx, field_l: str, op: str, raw: str, cands: set[int]) -> set[int]:
    out: set[int] = set()
    if field_l == "depth":
        idx = ctx.idx
        if op == "~":
            needle = raw.casefold()
            return {i for i in cands if needle in str(len(idx.ancestors(i)))}
        try:
            rhs = int(raw.strip())
        except ValueError:
            return set()
        fn = _OPS[op]
        return {i for i in cands if fn(len(idx.ancestors(i)), rhs)}

    # created / modified
    col = "created_at" if field_l == "created" else "modified_at"
    meta = ctx.node_meta()
    for nid in cands:
        row = meta.get(nid)
        if row is None:
            continue
        ts_str = row[col]
        if op == "~":
            if raw.casefold() in ts_str.casefold():
                out.add(nid)
            continue
        dt = _parse_iso_ts(ts_str)
        if dt is not None and _cmp_datetime_ts(op, dt, raw, ctx.now):
            out.add(nid)
    return out


def _comparable(kind: Kind, row: dict, raw: str, now: datetime) -> tuple[Any, Any] | None:
    """(stored, query) values in comparable form, or None if the query value
    does not make sense for this field kind."""
    if kind in (Kind.STRING, Kind.TEXT, Kind.ENUM, Kind.URL):
        return row["value_text"].casefold(), raw.casefold()
    if kind is Kind.DATE:
        parsed = _parse_date_query(raw, now)
        if parsed is None:
            return None
        pkind, pval = parsed
        if pkind == "date":
            rhs = float(pval.toordinal())
        else:
            rhs = float(datetime.fromtimestamp(pval, tz=UTC).astimezone().date().toordinal())
        lhs = row["value_num"]
        return None if lhs is None else (lhs, rhs)
    if kind is Kind.DATETIME:
        parsed = _parse_date_query(raw, now)
        if parsed is None:
            return None
        pkind, pval = parsed
        if pkind == "date":
            dt = _parse_iso_ts(row["value_text"])
            if dt is None:
                return None
            return dt.astimezone().date(), pval
        lhs = row["value_num"]
        return None if lhs is None else (lhs, pval)
    try:
        q = F.parse(kind, raw)
    except ValidationError:
        return None
    if kind is Kind.CURRENCY:
        if _HAS_CODE.search(raw) and q.code != (row["currency_code"] or ""):
            return None  # query named a currency and it differs
        return Decimal(row["value_text"]), q.amount
    lhs = row["value_num"]
    rhs = F.to_storage(kind, q)[1]
    if lhs is None or rhs is None:
        return None
    return lhs, rhs


def _eval_cmp(ctx: _EvalCtx, t: Term, cands: set[int]) -> set[int]:
    assert t.field is not None and t.op is not None
    field_l = t.field.casefold()
    if field_l in ("created", "modified", "depth"):
        return _eval_meta_cmp(ctx, field_l, t.op, t.value, cands)

    out: set[int] = set()
    stored_pairs: set[tuple[int, int]] = set()
    for r in ctx.field_rows(t.field):
        nid = r["node_id"]
        if nid not in cands:
            continue
        stored_pairs.add((nid, r["field_def_id"]))
        kind = Kind(r["kind"])
        if t.op == "~":
            text = F.canonical_text(kind, F.from_storage(kind, r["value_text"], r["currency_code"]))
            if t.value.casefold() in text.casefold():
                out.add(nid)
            continue
        pair = _comparable(kind, r, t.value, ctx.now)
        if pair is not None and _OPS[t.op](*pair):
            out.add(nid)

    # Unset checkbox fields defined on the node's type/node evaluate as `false`
    cb_defs_by_node = ctx.defined_node_ids(t.field, cands, kind=Kind.CHECKBOX)
    if cb_defs_by_node:
        fake_row = {"value_text": "false", "value_num": 0.0, "currency_code": None}
        if t.op == "~":
            cb_matches = t.value.casefold() in "false"
        else:
            pair = _comparable(Kind.CHECKBOX, fake_row, t.value, ctx.now)
            cb_matches = pair is not None and _OPS[t.op](*pair)
        if cb_matches:
            for nid, defs in cb_defs_by_node.items():
                if nid in out:
                    continue
                if any((nid, d.id) not in stored_pairs for d in defs):
                    out.add(nid)

    return out


# ---- Sorting ----------------------------------------------------------------

def _sort_ids(ctx: _EvalCtx, ids: list[int], sorts: tuple[SortSpec, ...]) -> list[int]:
    if len(ids) <= 1:
        return ids
    # Apply sorts from least-significant to most-significant using Python's stable sort,
    # keeping missing values ALWAYS last (regardless of ascending/descending).
    result = list(ids)
    idx = ctx.idx
    meta = ctx.node_meta()
    type_names = ctx.type_names()

    for spec in reversed(sorts):
        kl = spec.key.casefold()
        if kl in ("name", "type", "created", "modified", "depth"):
            def builtin_key(nid: int, k: str = kl) -> Any:
                e = idx.get(nid)
                if k == "name":
                    return e.name.casefold()
                if k == "type":
                    return (type_names.get(e.type_id, "").casefold(), e.name.casefold())
                if k == "created":
                    return meta.get(nid, {}).get("created_at", "")
                if k == "modified":
                    return meta.get(nid, {}).get("modified_at", "")
                return len(idx.ancestors(nid))

            result.sort(key=builtin_key, reverse=spec.desc)
            continue

        # Custom field sort: present values sorted by (type-safe num/text), missing last
        val_map: dict[int, tuple[int, Any]] = {}
        for r in ctx.field_rows(spec.key):
            nid = r["node_id"]
            if nid not in val_map:
                if r["value_num"] is not None:
                    val_map[nid] = (0, r["value_num"])
                else:
                    val_map[nid] = (1, r["value_text"].casefold())
        # Unset checkboxes count as 0.0 (false)
        id_set = set(result)
        for nid in ctx.defined_node_ids(spec.key, id_set, kind=Kind.CHECKBOX):
            if nid not in val_map:
                val_map[nid] = (0, 0.0)

        present = [nid for nid in result if nid in val_map]
        missing = [nid for nid in result if nid not in val_map]
        present.sort(key=lambda nid: val_map[nid], reverse=spec.desc)
        result = present + missing

    return result


# ---- Grouping (group:KEY) ---------------------------------------------------

NO_TAG_LABEL = "(no tag)"
NO_VALUE_LABEL = "(none)"
TOP_LEVEL_LABEL = "(top level)"
DATE_BUCKETS = ("day", "week", "month", "year")


def _date_bucket(text: str | None, unit: str) -> str | None:
    """'2026-11-29...' -> its day / ISO week / month / year label (sorts chronologically)."""
    if not text:
        return None
    try:
        d = date.fromisoformat(text[:10])
    except ValueError:
        return None
    if unit == "day":
        return d.isoformat()
    if unit == "week":
        y, w, _ = d.isocalendar()
        return f"{y:04d}-W{w:02d}"
    if unit == "month":
        return f"{d.year:04d}-{d.month:02d}"
    return f"{d.year:04d}"


@dataclass(frozen=True, slots=True)
class ResultGroup:
    label: str               # "#bank #errand", "Task", "(no tag)"...
    keys: tuple[str, ...]    # the tags (tag/tagset), else (label,); () for the "none" group
    ids: tuple[int, ...]     # in result order


def query_tag_patterns(expr: Expr | None) -> list[str]:
    """Positive #tag patterns of a query (not under NOT; relational
    subqueries are about other nodes, so they are skipped)."""
    out: list[str] = []

    def walk(e: Expr | None) -> None:
        if isinstance(e, Term):
            if e.kind == "tag" and e.value not in out:
                out.append(e.value)
        elif isinstance(e, (AndExpr, OrExpr)):
            for i in e.items:
                walk(i)

    walk(expr)
    return out


def _node_tags(ctx: "_EvalCtx", ids: list[int]) -> dict[int, set[str]]:
    want = set(ids)
    tags: dict[int, set[str]] = {i: set() for i in ids}
    for r in ctx.store.read("SELECT DISTINCT node_id, tag FROM node_tag"):
        if r["node_id"] in want:
            tags[r["node_id"]].add(r["tag"])
    type_tags: dict[int, set[str]] = {}
    for i in ids:
        tid = ctx.idx.get(i).type_id
        if tid not in type_tags:
            type_tags[tid] = set(T.default_tags(ctx.store, tid))
        tags[i] |= type_tags[tid]
    return tags


def group_results(store: Store, parsed: ParsedQuery, ids: list[int]) -> list[ResultGroup]:
    """Split query results into groups for `parsed.group` (see module doc).
    Groups keep the results' order inside; the "none" group comes last."""
    spec = parsed.group
    if spec is None:
        return [ResultGroup("", (), tuple(ids))]
    ctx = _EvalCtx(store, datetime.now(UTC))
    idx = ctx.idx
    key = spec.key.casefold()
    buckets: dict[Any, list[int]] = {}
    labels: dict[Any, tuple[str, tuple[str, ...]]] = {}
    sort_key: dict[Any, Any] = {}
    none: list[int] = []
    none_label = NO_VALUE_LABEL

    def add(k: Any, nid: int, label: str, keys: tuple[str, ...], sk: Any) -> None:
        if k not in buckets:
            buckets[k] = []
            labels[k] = (label, keys)
            sort_key[k] = sk
        buckets[k].append(nid)

    if key in ("tag", "tags", "tagset"):
        none_label = NO_TAG_LABEL
        pats = query_tag_patterns(parsed.expr)
        node_tags = _node_tags(ctx, ids)
        for nid in ids:
            tags = sorted(t for t in node_tags[nid] if not pats or any(tag_matches(p, t) for p in pats))
            if not tags:
                none.append(nid)
            elif key == "tagset":
                k = tuple(tags)
                add(k, nid, " ".join("#" + t for t in k), k, (-len(k), k))
            else:
                for t in tags:
                    add(t, nid, "#" + t, (t,), t)
    elif key.partition("/")[0] == "ancestor":
        arg = key.partition("/")[2]
        level = int(arg) if (arg.isascii() and arg.isdigit()) else (1 if not arg else 0)
        if level < 1:
            raise QueryError("group:ancestor/N needs a depth N of 1 or more (1 = top level)")
        none_label = f"(above level {level})"
        for nid in ids:
            chain = [*reversed(idx.ancestors(nid)), nid]       # top level first
            if len(chain) < level:
                none.append(nid)
                continue
            a = chain[level - 1]
            path = idx.path(a)
            add(a, nid, path, (path,), idx.order_key(a) if idx.is_live(a) else (1 << 30, a))
    elif key in ("created", "modified") or ("/" in key and not _has_field(store, spec.key)):
        # date buckets: FIELD/unit, created[/unit], modified[/unit] (default: day)
        base, _, unit = spec.key.rpartition("/") if "/" in key else (spec.key, "/", "day")
        unit = unit.casefold()
        if unit not in DATE_BUCKETS:
            raise QueryError(f"group: unknown date bucket {unit!r} (use day, week, month or year)")
        texts: dict[int, str] = {}
        if base.casefold() in ("created", "modified"):
            meta = ctx.node_meta()
            col = base.casefold() + "_at"
            texts = {i: meta[i][col] for i in ids if i in meta}
        else:
            rows = ctx.field_rows(base)
            if not rows and not _has_field(store, base):
                raise QueryError(f"group: no field named {base!r}")
            for r in rows:
                if r["kind"] not in (Kind.DATE.value, Kind.DATETIME.value):
                    raise QueryError(f"group: {base!r} is not a date field (buckets need date or datetime)")
                texts.setdefault(r["node_id"], r["value_text"])
        for nid in ids:
            b = _date_bucket(texts.get(nid), unit)
            if b is None:
                none.append(nid)
            else:
                add(b, nid, b, (b,), b)
    elif key == "type":
        names = ctx.type_names()
        for nid in ids:
            tid = idx.get(nid).type_id
            name = names.get(tid, "")
            add(tid, nid, name, (name,), (name.casefold(), tid))
    elif key == "parent":
        for nid in ids:
            p = idx.get(nid).parent_id
            if p is None:
                add(None, nid, TOP_LEVEL_LABEL, (TOP_LEVEL_LABEL,), ())
            else:
                path = idx.path(p)
                add(p, nid, path, (path,), idx.order_key(p) if idx.is_live(p) else (1 << 30, p))
    else:
        vals: dict[int, tuple[Any, str]] = {}
        for r in ctx.field_rows(spec.key):
            nid = r["node_id"]
            if nid not in vals:
                text = r["value_text"]
                vals[nid] = ((0, r["value_num"]) if r["value_num"] is not None else (1, text.casefold()), text)
        id_set = set(ids)
        for nid in ctx.defined_node_ids(spec.key, id_set, kind=Kind.CHECKBOX):
            vals.setdefault(nid, ((0, 0.0), "false"))
        if not _has_field(store, spec.key):
            raise QueryError(f"group: no field named {spec.key!r} (use tag, tagset, type, parent or a field name)")
        for nid in ids:
            v = vals.get(nid)
            if v is None:
                none.append(nid)
            else:
                add(v[1], nid, v[1], (v[1],), v[0])

    order = sorted(buckets, key=lambda k: sort_key[k], reverse=spec.desc)
    out = [ResultGroup(labels[k][0], labels[k][1], tuple(buckets[k])) for k in order]
    if none:
        out.append(ResultGroup(none_label, (), tuple(none)))
    return out


def _has_field(store: Store, name: str) -> bool:
    return store.scalar("SELECT 1 FROM field_def WHERE name = ? COLLATE NOCASE LIMIT 1", (name,)) is not None


def run_grouped_query(
    store: Store, text: str, root: int | None = None, *, now: datetime | None = None,
) -> list[ResultGroup] | None:
    """`run_query` split by its `group:` directive; None when it has none."""
    now_dt = _to_local_dt(now)
    expanded = expand_date_templates(text, now_dt)
    parsed = parse_query(expanded)
    if parsed.group is None:
        return None
    return group_results(store, parsed, run_query(store, expanded, root, now=now_dt))


# ---- full-text grep & highlighted snippets ----------------------------------


@dataclass(frozen=True, slots=True)
class SearchTerm:
    """A positive full-text / note / field-contains term extracted from a query."""
    scope: str   # "any" (text:), "notes" (notes:), or "field:<casefolded_name>" (field~)
    needle: str


@dataclass(frozen=True, slots=True)
class Snippet:
    """Highlighted excerpt from a node's notes or a string/text field."""
    source: str                      # "notes" or field display name
    text: str                        # single-line excerpt (may have leading/trailing '…')
    spans: tuple[tuple[int, int], ...]


def extract_search_terms(parsed: ParsedQuery) -> list[SearchTerm]:
    """Positive text:/notes:/field~ terms from a parsed query (skips NOT and
    relational subqueries). Empty if the query has no note/full-text terms."""
    out: list[SearchTerm] = []
    seen: set[tuple[str, str]] = set()

    def walk(e: Expr | None) -> None:
        if e is None or isinstance(e, (NotExpr, RelExpr, _SortMarker)):
            return
        if isinstance(e, (AndExpr, OrExpr)):
            for item in e.items:
                walk(item)
            return
        if isinstance(e, Term):
            val = e.value
            if not val:
                return
            if e.kind == "text":
                key = ("any", val.casefold())
                if key not in seen:
                    seen.add(key)
                    out.append(SearchTerm("any", val))
            elif e.kind == "notes":
                key = ("notes", val.casefold())
                if key not in seen:
                    seen.add(key)
                    out.append(SearchTerm("notes", val))
            elif e.kind == "cmp" and e.op == "~" and e.field:
                scope = "field:" + e.field.casefold()
                key = (scope, val.casefold())
                if key not in seen:
                    seen.add(key)
                    out.append(SearchTerm(scope, val))

    walk(parsed.expr)
    return out


def find_highlight_spans(text: str, needles: list[str]) -> list[tuple[int, int]]:
    """Sorted, merged, non-overlapping case-insensitive match spans in `text`."""
    raw: list[tuple[int, int]] = []
    for needle in needles:
        if not needle:
            continue
        for m in re.finditer(re.escape(needle), text, re.IGNORECASE):
            if m.end() > m.start():
                raw.append((m.start(), m.end()))
    if not raw:
        return []
    raw.sort()
    merged: list[tuple[int, int]] = [raw[0]]
    for s, e in raw[1:]:
        ps, pe = merged[-1]
        if s <= pe:
            merged[-1] = (ps, max(pe, e))
        else:
            merged.append((s, e))
    return merged


def _excerpt_from_text(raw: str, needles: list[str], max_len: int = 120) -> tuple[str, tuple[tuple[int, int], ...]] | None:
    """Return `(excerpt, spans)` if `raw` matches any needle, else None."""
    folded_needles = [n.casefold() for n in needles if n]
    if not folded_needles:
        return None
    raw_fold = raw.casefold()
    if not any(fn in raw_fold for fn in folded_needles):
        return None

    # Prefer the first matching line (clean Markdown context without merging unrelated blocks)
    chosen: str | None = None
    for line in raw.splitlines():
        stripped = re.sub(r"\s+", " ", line).strip()
        if not stripped:
            continue
        lf = stripped.casefold()
        if any(fn in lf for fn in folded_needles):
            chosen = stripped
            break
    if chosen is None:
        chosen = re.sub(r"\s+", " ", raw).strip()

    spans = find_highlight_spans(chosen, needles)
    if len(chosen) <= max_len:
        return chosen, tuple(spans)

    first_start = spans[0][0] if spans else 0
    win_start = max(0, first_start - max_len // 3)
    win_end = min(len(chosen), win_start + max_len)
    if win_end - win_start < max_len:
        win_start = max(0, win_end - max_len)

    # Nudge edges slightly to word boundaries when clean
    if win_start > 0:
        sp = chosen.find(" ", win_start, min(len(chosen), win_start + 12))
        if sp != -1 and sp < first_start:
            win_start = sp + 1
    if win_end < len(chosen):
        sp = chosen.rfind(" ", max(win_start, win_end - 12), win_end)
        last_match_end = spans[0][1] if spans else win_start
        if sp != -1 and sp >= last_match_end:
            win_end = sp

    lead = "…" if win_start > 0 else ""
    tail = "…" if win_end < len(chosen) else ""
    clipped = lead + chosen[win_start:win_end].strip() + tail
    return clipped, tuple(find_highlight_spans(clipped, needles))


def match_snippet(
    store: Store,
    node_id: int,
    terms: list[SearchTerm],
    *,
    max_len: int = 120,
) -> Snippet | None:
    """Best highlighted snippet for `node_id` from notes or string/text fields."""
    if not terms:
        return None
    note_needles = [t.needle for t in terms if t.scope in ("any", "notes")]
    if note_needles:
        row = store.get("node", node_id)
        if row and row["notes"]:
            ex = _excerpt_from_text(row["notes"], note_needles, max_len=max_len)
            if ex is not None:
                return Snippet("notes", ex[0], ex[1])

    any_needles = [t.needle for t in terms if t.scope == "any"]
    field_needles: dict[str, list[str]] = {}
    for t in terms:
        if t.scope.startswith("field:"):
            field_needles.setdefault(t.scope[6:], []).append(t.needle)

    if any_needles or field_needles:
        rows = store.read(
            "SELECT fd.name, fd.kind, fv.value_text FROM field_value fv "
            "JOIN field_def fd ON fd.id = fv.field_def_id "
            "WHERE fv.node_id = ? ORDER BY fd.position, fd.id",
            (node_id,),
        )
        for r in rows:
            val = r["value_text"]
            if not val:
                continue
            needles: list[str] = []
            if r["kind"] in ("string", "text") and any_needles:
                needles.extend(any_needles)
            fn = field_needles.get(r["name"].casefold())
            if fn:
                needles.extend(fn)
            if not needles:
                continue
            ex = _excerpt_from_text(val, needles, max_len=max_len)
            if ex is not None:
                return Snippet(r["name"], ex[0], ex[1])
    return None


def _quote_query_val(v: str) -> str:
    if not v or any(c.isspace() or c in '()"' for c in v):
        escaped = v.replace("\\", "\\\\").replace('"', '\\"')
        return f'"{escaped}"'
    return v


def build_grep_query(raw: str) -> str:
    """Turn free-form full-text input (e.g. `oauth "refresh token" #work`) into
    a valid query DSL string where bare words become `text:` terms."""
    cleaned = strip_query_prefix(raw)
    if not cleaned:
        return ""
    tokens = _lex(cleaned)
    out: list[str] = []
    for tok in tokens:
        if tok.kind == "LPAREN":
            out.append("(")
            continue
        if tok.kind == "RPAREN":
            out.append(")")
            continue
        v = tok.value
        if not tok.leading_quoted:
            if v in ("OR", "AND", "NOT", "-"):
                out.append(v)
                continue
            neg = v.startswith("-") and len(v) > 1
            body = v[1:] if neg else v
            if body.startswith("#") and len(body) > 1:
                out.append(v)
                continue
            if ":" in body:
                p, rest = body.split(":", 1)
                pl = p.lower()
                if pl in _PREFIXES or pl in _REL_PREFIXES:
                    prefix = ("-" if neg else "") + p + ":"
                    out.append(prefix + (_quote_query_val(rest) if rest else ""))
                    continue
            if _CMP_RE.match(body):
                out.append(v)
                continue
            if neg:
                out.append("-text:" + _quote_query_val(body))
                continue
        out.append("text:" + _quote_query_val(v))
    return " ".join(out)
