from datetime import UTC, date, datetime
from decimal import Decimal

import pytest

from treenode.core import fields as F
from treenode.core.fields import FieldDef, Kind, Money
from treenode.errors import ValidationError


def fdef(kind, **kw):
    base = dict(id=1, owner_kind="node", owner_id=1, name="f", kind=Kind(kind), position=0,
                required=False, default_value=None, min_value=None, max_value=None, regex=None,
                enum_values=None, rollup=None, overrides_def_id=None)
    return FieldDef(**(base | kw))


@pytest.mark.parametrize("kind,text,value", [
    ("integer", "1,234", 1234),
    ("float", "2.5", 2.5),
    ("currency", "12.50", Money(Decimal("12.50"), "AUD")),
    ("currency", "usd 3", Money(Decimal("3"), "USD")),
    ("currency", "$1,000.00 EUR", Money(Decimal("1000.00"), "EUR")),
    ("boolean", "Yes", True),
    ("boolean", "off", False),
    ("date", "2026-11-25", date(2026, 11, 25)),
    ("datetime", "2026-11-25T10:00:00Z", datetime(2026, 11, 25, 10, tzinfo=UTC)),
    ("node_link", "#42", 42),
    ("url", " https://x.y ", "https://x.y"),
])
def test_parse(kind, text, value):
    assert F.parse(kind, text) == value


@pytest.mark.parametrize("kind,text", [
    ("integer", "1.5"), ("float", "abc"), ("currency", "12 AUD USD"), ("currency", "nan"),
    ("boolean", "maybe"), ("date", "2026-13-01"), ("url", "a b"), ("string", "a\nb"),
])
def test_parse_errors(kind, text):
    with pytest.raises(ValidationError):
        F.parse(kind, text)


@pytest.mark.parametrize("kind,text", [
    ("integer", "-7"), ("float", "0.1"), ("currency", "9.99 USD"), ("boolean", "true"),
    ("date", "2020-02-29"), ("datetime", "2026-01-01T00:00:00+10:00"), ("text", "a\nb"),
])
def test_storage_roundtrip(kind, text):
    v = F.parse(kind, text)
    t, num, code = F.to_storage(kind, v)
    assert F.from_storage(kind, t, code) == v


def test_datetime_stored_utc():
    v = F.parse("datetime", "2026-01-01T10:00:00+10:00")
    assert F.to_storage("datetime", v)[0] == "2026-01-01T00:00:00Z"


def test_validate():
    F.validate(fdef("integer", min_value="1", max_value="10"), 5)
    with pytest.raises(ValidationError):
        F.validate(fdef("integer", min_value="1"), 0)
    with pytest.raises(ValidationError):
        F.validate(fdef("string", max_value="3"), "abcd")
    with pytest.raises(ValidationError):
        F.validate(fdef("string", regex=r"[a-z]+"), "abc1")
    with pytest.raises(ValidationError):
        F.validate(fdef("enum", enum_values=["a", "b"]), "c")
    with pytest.raises(ValidationError):
        F.validate(fdef("currency", max_value="100"), Money(Decimal("100.01"), "AUD"))
    with pytest.raises(ValidationError):
        F.validate(fdef("date", min_value="2026-01-01"), date(2025, 12, 31))


def test_convert():
    assert F.convert(3, "integer", "float") == 3.0
    assert F.convert(3.0, "float", "integer") == 3
    with pytest.raises(ValidationError):
        F.convert(3.5, "float", "integer")
    assert F.convert("12", "string", "integer") == 12
    assert F.convert(Money(Decimal("5.5"), "USD"), "currency", "string") == "5.5 USD"
    assert F.convert("5.5 USD", "string", "currency") == Money(Decimal("5.5"), "USD")
    assert F.convert(Money(Decimal("5.5"), "USD"), "currency", "float") == 5.5
    with pytest.raises(ValidationError):
        F.convert("abc", "string", "integer")


def test_check_options():
    with pytest.raises(ValidationError):
        F.check_options(Kind.STRING, {"regex": "("})
    with pytest.raises(ValidationError):
        F.check_options(Kind.STRING, {"rollup": "sum"})
    with pytest.raises(ValidationError):
        F.check_options(Kind.INTEGER, {"min_value": "x"})
    F.check_options(Kind.CURRENCY, {"rollup": "sum", "min_value": "0"})


def test_numeric_edge_values():
    big = int("9" * 400)
    assert F.parse("integer", "9" * 400) == big
    assert F.to_storage("integer", big)[1] == float("inf")
    assert F.to_storage("integer", -big)[1] == float("-inf")
    for bad in ("nan", "inf", "-inf", "1e400"):
        with pytest.raises(ValidationError):
            F.parse("float", bad)
    assert F.parse("currency", "1E+2") == Money(Decimal("100"), "AUD")
    assert F.format_value("currency", F.parse("currency", "1E+2 usd")) == "100 USD"
    with pytest.raises(ValidationError):
        F.parse("currency", "1e40")


def test_checkbox_cancelled_state():
    assert F.parse("checkbox", "cancelled") == F.CANCELLED
    assert F.parse("checkbox", "CANCELED") == F.CANCELLED
    with pytest.raises(ValidationError):
        F.parse("boolean", "cancelled")

    t, num, code = F.to_storage("checkbox", F.CANCELLED)
    assert (t, num, code) == ("cancelled", 2.0, None)
    assert F.from_storage("checkbox", t, code) == F.CANCELLED
    assert F.format_value("checkbox", False) == "☐"
    assert F.format_value("checkbox", True) == "☑"
    assert F.format_value("checkbox", F.CANCELLED) == "☒"

    # Disabled by default
    d_default = fdef("checkbox")
    assert d_default.allow_cancelled is False
    F.validate(d_default, True)
    F.validate(d_default, False)
    with pytest.raises(ValidationError, match="cancelled"):
        F.validate(d_default, F.CANCELLED)

    # Enabled explicitly
    d_tri = fdef("checkbox", allow_cancelled=True)
    F.validate(d_tri, F.CANCELLED)
    F.check_options(Kind.CHECKBOX, {"allow_cancelled": True})
    with pytest.raises(ValidationError, match="checkbox"):
        F.check_options(Kind.BOOLEAN, {"allow_cancelled": True})
    with pytest.raises(ValidationError, match="checkbox"):
        F.check_options(Kind.STRING, {"allow_cancelled": True})

    # State cycling
    assert F.next_checkbox_state(False, False) is True
    assert F.next_checkbox_state(True, False) is False
    assert F.next_checkbox_state(F.CANCELLED, False) is False
    assert F.next_checkbox_state(False, True) is True
    assert F.next_checkbox_state(True, True) == F.CANCELLED
    assert F.next_checkbox_state(F.CANCELLED, True) is False
