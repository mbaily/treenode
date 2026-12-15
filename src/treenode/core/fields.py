"""Field kinds: parsing, storage encoding, formatting, validation, conversion
(SPEC §6)."""

import json
import math
import re
from dataclasses import dataclass
from datetime import UTC, date, datetime
from decimal import Decimal, InvalidOperation
from enum import StrEnum
from typing import Any

from treenode.errors import ValidationError


class Kind(StrEnum):
    STRING = "string"
    TEXT = "text"
    INTEGER = "integer"
    FLOAT = "float"
    CURRENCY = "currency"
    BOOLEAN = "boolean"
    CHECKBOX = "checkbox"   # a yes/no shown as a box beside the node's name in trees
    DATE = "date"
    DATETIME = "datetime"
    ENUM = "enum"
    URL = "url"
    NODE_LINK = "node_link"
    SPREADSHEET = "spreadsheet"


TAG_PARSED_KINDS = {Kind.STRING, Kind.TEXT, Kind.URL}
YES_NO_KINDS = {Kind.BOOLEAN, Kind.CHECKBOX}
NUMERIC_KINDS = {Kind.INTEGER, Kind.FLOAT, Kind.CURRENCY}
LENGTH_KINDS = {Kind.STRING, Kind.TEXT, Kind.URL, Kind.ENUM}
ROLLUPS = {"none", "sum", "count", "avg", "min", "max"}


@dataclass(frozen=True, slots=True)
class Money:
    amount: Decimal
    code: str

    def __str__(self) -> str:
        return f"{self.amount} {self.code}"


@dataclass(slots=True)
class FieldDef:
    id: int
    owner_kind: str
    owner_id: int
    name: str
    kind: Kind
    position: int
    required: bool
    default_value: str | None
    min_value: str | None
    max_value: str | None
    regex: str | None
    enum_values: list[str] | None
    rollup: str | None
    overrides_def_id: int | None
    allow_cancelled: bool = False

    @classmethod
    def from_row(cls, r: dict) -> "FieldDef":
        return cls(
            id=r["id"], owner_kind=r["owner_kind"], owner_id=r["owner_id"], name=r["name"],
            kind=Kind(r["kind"]), position=r["position"], required=bool(r["required"]),
            default_value=r["default_value"], min_value=r["min_value"],
            max_value=r["max_value"], regex=r["regex"],
            enum_values=json.loads(r["enum_values"]) if r["enum_values"] else None,
            rollup=r["rollup"], overrides_def_id=r["overrides_def_id"],
            allow_cancelled=bool(r.get("allow_cancelled", 0)),
        )

    @property
    def is_adhoc(self) -> bool:
        return self.owner_kind == "node"


# Option columns that a subtype override may change, and that ad-hoc/type defs carry.
OPTION_KEYS = ("required", "default_value", "min_value", "max_value", "regex",
               "enum_values", "rollup", "allow_cancelled")

CANCELLED = "cancelled"

_CODE_RE = re.compile(r"^[A-Za-z]{3}$")
_TRUE = {"true", "yes", "y", "1", "on"}
_FALSE = {"false", "no", "n", "0", "off"}
_CANCELLED = {"cancelled", "canceled"}


def next_checkbox_state(current: Any, allow_cancelled: bool) -> bool | str:
    """Cycle a checkbox value: False -> True -> ('cancelled' if enabled) -> False."""
    if current == CANCELLED:
        return False
    if current:
        return CANCELLED if allow_cancelled else False
    return True


def checkbox_label(state: Any) -> str:
    if state == CANCELLED:
        return "cancelled"
    return "checked" if state else "unchecked"


def parse(kind: Kind | str, text: str, *, default_currency: str = "AUD") -> Any:
    """Parse user/canonical text into the Python value for `kind`.
    Raises ValidationError on bad input."""
    kind = Kind(kind)
    try:
        return _parse(kind, text, default_currency)
    except ValidationError:
        raise
    except (ValueError, InvalidOperation, ArithmeticError) as e:
        raise ValidationError(f"not a valid {kind}: {text!r}") from e


def _parse(kind: Kind, text: str, default_currency: str) -> Any:
    match kind:
        case Kind.STRING:
            if "\n" in text:
                raise ValidationError("string fields are single-line")
            return text
        case Kind.TEXT:
            return text.replace("\r\n", "\n")
        case Kind.ENUM:
            return text.strip()
        case Kind.URL:
            t = text.strip()
            if not t or any(c.isspace() for c in t):
                raise ValidationError(f"not a valid url: {text!r}")
            return t
        case Kind.INTEGER:
            return int(text.strip().replace("_", "").replace(",", ""))
        case Kind.FLOAT:
            v = float(text.strip().replace("_", "").replace(",", ""))
            if math.isnan(v) or math.isinf(v):
                raise ValidationError(f"not a finite number: {text!r}")
            return v
        case Kind.CURRENCY:
            return _parse_money(text, default_currency)
        case Kind.BOOLEAN:
            t = text.strip().lower()
            if t in _TRUE:
                return True
            if t in _FALSE:
                return False
            raise ValueError(text)
        case Kind.CHECKBOX:
            t = text.strip().lower()
            if t in _TRUE:
                return True
            if t in _FALSE:
                return False
            if t in _CANCELLED:
                return CANCELLED
            raise ValueError(text)
        case Kind.DATE:
            return date.fromisoformat(text.strip())
        case Kind.DATETIME:
            dt = datetime.fromisoformat(text.strip())
            if dt.tzinfo is None:
                dt = dt.astimezone()  # interpret naive input as local time
            return dt.astimezone(UTC)
        case Kind.NODE_LINK:
            return int(text.strip().lstrip("#"))
        case Kind.SPREADSHEET:
            from treenode.core.sheet import Sheet
            return Sheet.loads(text)
    raise ValueError(kind)


def _parse_money(text: str, default_currency: str) -> Money:
    parts = text.replace(",", "").replace("$", "").split()
    code = None
    nums = []
    for p in parts:
        if _CODE_RE.match(p):
            if code is not None:
                raise ValueError(text)
            code = p.upper()
        else:
            nums.append(p)
    if len(nums) != 1:
        raise ValueError(text)
    amount = Decimal(nums[0])
    if not amount.is_finite() or abs(amount) >= Decimal("1e30"):
        raise ValueError(text)
    if amount.as_tuple().exponent > 0:  # 1E+2 -> 100
        amount = amount.quantize(Decimal(1))
    return Money(amount, code or default_currency.upper())


def to_storage(kind: Kind | str, value: Any) -> tuple[str, float | None, str | None]:
    """Encode a value as (value_text, value_num, currency_code)."""
    kind = Kind(kind)
    match kind:
        case Kind.STRING | Kind.TEXT | Kind.ENUM | Kind.URL:
            return value, None, None
        case Kind.INTEGER:
            try:
                num = float(value)
            except OverflowError:  # arbitrary precision: sort key saturates
                num = math.inf if value > 0 else -math.inf
            return str(value), num, None
        case Kind.FLOAT:
            return repr(float(value)), float(value), None
        case Kind.CURRENCY:
            return str(value.amount), float(value.amount), value.code
        case Kind.BOOLEAN:
            return ("true" if value else "false"), (1.0 if value else 0.0), None
        case Kind.CHECKBOX:
            if value == CANCELLED:
                return CANCELLED, 2.0, None
            return ("true" if value else "false"), (1.0 if value else 0.0), None
        case Kind.DATE:
            return value.isoformat(), float(value.toordinal()), None
        case Kind.DATETIME:
            v = value.astimezone(UTC)
            return v.isoformat().replace("+00:00", "Z"), v.timestamp(), None
        case Kind.NODE_LINK:
            return str(value), float(value), None
        case Kind.SPREADSHEET:
            return value.dumps(), None, None
    raise ValueError(kind)


def from_storage(kind: Kind | str, text: str, currency_code: str | None = None) -> Any:
    kind = Kind(kind)
    if kind is Kind.CURRENCY:
        return Money(Decimal(text), currency_code or "")
    return parse(kind, text)


def canonical_text(kind: Kind | str, value: Any) -> str:
    """Lossless text form that `parse` accepts (used for conversion & export)."""
    kind = Kind(kind)
    if kind is Kind.CURRENCY:
        return str(value)
    return to_storage(kind, value)[0]


def format_value(kind: Kind | str, value: Any, *, date_format: str = "%Y-%m-%d",
                 datetime_format: str = "%Y-%m-%d %H:%M") -> str:
    """Human display form."""
    kind = Kind(kind)
    match kind:
        case Kind.BOOLEAN:
            return "yes" if value else "no"
        case Kind.CHECKBOX:
            if value == CANCELLED:
                return "☒"
            return "☑" if value else "☐"
        case Kind.DATE:
            return value.strftime(date_format)
        case Kind.DATETIME:
            return value.astimezone().strftime(datetime_format)
        case Kind.FLOAT:
            return f"{value:g}"
        case Kind.CURRENCY:
            return f"{value.amount:,} {value.code}"
        case Kind.NODE_LINK:
            return f"#{value}"
        case Kind.SPREADSHEET:
            return value.summary()
    return str(value)


def convert(value: Any, from_kind: Kind | str, to_kind: Kind | str, *,
            default_currency: str = "AUD") -> Any:
    """Convert a value between kinds. Raises ValidationError if impossible."""
    from_kind, to_kind = Kind(from_kind), Kind(to_kind)
    if from_kind is to_kind:
        return value
    if from_kind is Kind.FLOAT and to_kind is Kind.INTEGER:
        if float(value).is_integer():
            return int(value)
        raise ValidationError(f"{value} is not a whole number")
    if from_kind is Kind.CURRENCY and to_kind in (Kind.INTEGER, Kind.FLOAT):
        return parse(to_kind, str(value.amount))
    if from_kind is Kind.DATETIME and to_kind is Kind.DATE:
        return value.astimezone().date()
    return parse(to_kind, canonical_text(from_kind, value), default_currency=default_currency)


def _bound(kind: Kind, text: str) -> Any:
    if kind in NUMERIC_KINDS:
        d = Decimal(text)
        if not d.is_finite():
            raise ValueError(f"non-finite bound: {text!r}")
        return d
    if kind is Kind.DATE:
        return date.fromisoformat(text)
    if kind is Kind.DATETIME:
        return parse(Kind.DATETIME, text)
    if kind in LENGTH_KINDS:
        return int(text)
    raise ValidationError(f"min/max not supported for {kind} fields")


def _measure(kind: Kind, value: Any) -> Any:
    if kind is Kind.CURRENCY:
        return value.amount
    if kind in (Kind.INTEGER, Kind.FLOAT):
        return Decimal(str(value))
    if kind in LENGTH_KINDS:
        return len(value)
    return value


def validate(defn: FieldDef, value: Any) -> None:
    """Check a parsed value against the def's constraints (not `required`)."""
    kind = defn.kind
    if kind is Kind.CHECKBOX and value == CANCELLED and not defn.allow_cancelled:
        raise ValidationError(f"{defn.name}: cancelled state is not enabled for this checkbox")
    if kind is Kind.ENUM and defn.enum_values is not None and value not in defn.enum_values:
        raise ValidationError(f"{defn.name}: must be one of {', '.join(defn.enum_values)}")
    if defn.min_value is not None or defn.max_value is not None:
        m = _measure(kind, value)
        what = "length" if kind in LENGTH_KINDS else "value"
        if defn.min_value is not None and m < _bound(kind, defn.min_value):
            raise ValidationError(f"{defn.name}: {what} must be ≥ {defn.min_value}")
        if defn.max_value is not None and m > _bound(kind, defn.max_value):
            raise ValidationError(f"{defn.name}: {what} must be ≤ {defn.max_value}")
    if defn.regex is not None and kind in (Kind.STRING, Kind.TEXT, Kind.URL):
        if re.fullmatch(defn.regex, value) is None:
            raise ValidationError(f"{defn.name}: does not match /{defn.regex}/")


def check_options(kind: Kind, opts: dict, *, default_currency: str = "AUD") -> None:
    """Validate the option values of a field def before storing them."""
    if opts.get("default_value") is not None and not isinstance(opts["default_value"], str):
        raise ValidationError(f"invalid default_value: {opts['default_value']!r}")
    bounds: dict[str, Any] = {}
    for key in ("min_value", "max_value"):
        if opts.get(key) is not None:
            if not isinstance(opts[key], str):
                raise ValidationError(f"invalid {key}: {opts[key]!r}")
            try:
                bounds[key] = _bound(kind, opts[key])
            except (ValueError, InvalidOperation) as e:
                raise ValidationError(f"invalid {key}: {opts[key]!r}") from e
    if "min_value" in bounds and "max_value" in bounds and bounds["min_value"] > bounds["max_value"]:
        raise ValidationError("min_value cannot exceed max_value")
    if opts.get("regex") is not None:
        if not isinstance(opts["regex"], str):
            raise ValidationError(f"invalid regex: {opts['regex']!r}")
        try:
            re.compile(opts["regex"])
        except re.error as e:
            raise ValidationError(f"invalid regex: {e}") from e
    if opts.get("rollup") is not None and (not isinstance(opts["rollup"], str) or opts["rollup"] not in ROLLUPS):
        raise ValidationError(f"invalid rollup: {opts['rollup']!r}")
    if opts.get("rollup") not in (None, "none", "count") and kind not in NUMERIC_KINDS:
        raise ValidationError(f"rollup {opts['rollup']} needs a numeric field")
    ev = opts.get("enum_values")
    if ev is not None and (not isinstance(ev, list) or not all(isinstance(x, str) for x in ev)):
        raise ValidationError("enum_values must be a list of strings")
    if opts.get("allow_cancelled") and kind is not Kind.CHECKBOX:
        raise ValidationError("allow_cancelled is only supported for checkbox fields")
