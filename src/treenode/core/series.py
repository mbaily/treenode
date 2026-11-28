"""Fill series: continue a pattern in node names, like a spreadsheet fill.

`next_in_series(names)` takes one or more names in tree order and returns the
name that continues the pattern, or None when no pattern is found.

Recognised slots (rightmost wins; a slot nested inside a larger one, e.g. the
"28" in "2026-11-28", is ignored):

- ISO date      2026-11-28    (+1 day; two names can give a day or month step)
- ISO week      2026-W48      (+1 week)
- quarter       Q4 2026, 2026-Q4, Q4  (+1 quarter; year rolls over)
- month name    Nov, November, Nov 2026  (+1 month; case kept)
- weekday name  Mon, Monday   (+1 day; case kept)
- time          09:30         (+1 hour; wraps at midnight)
- integer       Week 9, Ch 01 (+1; leading zeros kept)

With two or more names the step comes from the last two: the rightmost slot
of the last name whose surrounding text matches the previous name and whose
value differs gives the step (so "Week 1", "Week 3" continues "Week 5").

This module is mirrored exactly by frontend/src/lib/domain/series.ts
(see series.test.ts for the parity test).
"""

import re
from dataclasses import dataclass

MONTHS = ["January", "February", "March", "April", "May", "June", "July",
          "August", "September", "October", "November", "December"]
WEEKDAYS = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"]

_W = "(?<![A-Za-z0-9])"   # word start
_WE = "(?![A-Za-z0-9])"   # word end

_MONTH_ALT = "|".join(MONTHS + ["Sept"] + [m[:3] for m in MONTHS if len(m) > 3])
_DAY_ALT = "|".join(WEEKDAYS + [d[:3] for d in WEEKDAYS])

# (kind, regex). Order is the tie-break priority for identical spans.
_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("date", re.compile(r"(?<![0-9])([0-9]{4})-([0-9]{2})-([0-9]{2})(?![0-9])")),
    ("week", re.compile(r"(?<![0-9])([0-9]{4})-W([0-9]{2})(?![0-9])")),
    ("quarter_yq", re.compile(r"(?<![0-9])([0-9]{4})([- ])([Qq])([1-4])" + _WE)),
    ("quarter_qy", re.compile(_W + r"([Qq])([1-4])(?: ([0-9]{4})(?![0-9]))?" + _WE)),
    ("month", re.compile(_W + "(" + _MONTH_ALT + ")" + _WE + r"(?: ([0-9]{4})(?![0-9]))?",
                         re.IGNORECASE | re.ASCII)),
    ("weekday", re.compile(_W + "(" + _DAY_ALT + ")" + _WE, re.IGNORECASE | re.ASCII)),
    ("time", re.compile(r"(?<![0-9:])([01]?[0-9]|2[0-3]):([0-5][0-9])(?![0-9:])")),
    ("int", re.compile(r"[0-9]+")),
]
_PRIORITY = {k: i for i, (k, _) in enumerate(_PATTERNS)}


@dataclass(frozen=True, slots=True)
class Slot:
    kind: str
    start: int
    end: int
    text: str


# ---- calendar arithmetic (proleptic Gregorian, mirrored in TS) ---------------

def _is_leap(y: int) -> bool:
    return y % 4 == 0 and (y % 100 != 0 or y % 400 == 0)


def _month_len(y: int, m: int) -> int:
    return [31, 29 if _is_leap(y) else 28, 31, 30, 31, 30, 31, 31, 30, 31, 30, 31][m - 1]


def _days_from_civil(y: int, m: int, d: int) -> int:
    """Days since 1970-01-01 (Hinnant's algorithm)."""
    y -= m <= 2
    era = (y if y >= 0 else y - 399) // 400
    yoe = y - era * 400
    doy = (153 * (m + (-3 if m > 2 else 9)) + 2) // 5 + d - 1
    doe = yoe * 365 + yoe // 4 - yoe // 100 + doy
    return era * 146097 + doe - 719468


def _civil_from_days(z: int) -> tuple[int, int, int]:
    z += 719468
    era = (z if z >= 0 else z - 146096) // 146097
    doe = z - era * 146097
    yoe = (doe - doe // 1460 + doe // 36524 - doe // 146096) // 365
    y = yoe + era * 400
    doy = doe - (365 * yoe + yoe // 4 - yoe // 100)
    mp = (5 * doy + 2) // 153
    d = doy - (153 * mp + 2) // 5 + 1
    m = mp + (3 if mp < 10 else -9)
    return y + (m <= 2), m, d


def _weekday(days: int) -> int:
    """Monday = 0 for a day number from _days_from_civil."""
    return (days + 3) % 7


def _iso_week_monday(y: int, w: int) -> int:
    jan4 = _days_from_civil(y, 1, 4)
    return jan4 - _weekday(jan4) + (w - 1) * 7


def _iso_week_of(days: int) -> tuple[int, int]:
    thursday = days + 3 - _weekday(days)
    y = _civil_from_days(thursday)[0]
    return y, (thursday - _days_from_civil(y, 1, 1)) // 7 + 1


# ---- slot parsing ------------------------------------------------------------

def _match_case(word: str, like: str) -> str:
    if like.isupper() and len(like) > 1:
        return word.upper()
    if like.islower():
        return word.lower()
    return word


def _name_index(word: str, names: list[str]) -> int:
    w = word.lower()
    for i, n in enumerate(names):
        if n.lower() == w or n[:3].lower() == w[:3]:
            return i
    raise ValueError(word)


def _value(kind: str, m: re.Match[str]) -> tuple[int, bool] | None:
    """(ordinal, absolute) for a matched slot. absolute=False means the value
    is cyclic (month/weekday/quarter with no year) and only meaningful mod n."""
    g = m.groups()
    if kind == "date":
        y, mo, d = int(g[0]), int(g[1]), int(g[2])
        if not (1 <= mo <= 12 and 1 <= d <= _month_len(y, mo)):
            return None
        return _days_from_civil(y, mo, d), True
    if kind == "week":
        y, w = int(g[0]), int(g[1])
        if not 1 <= w <= 53 or _iso_week_of(_iso_week_monday(y, w)) != (y, w):
            return None
        return _iso_week_monday(y, w) // 7, True
    if kind == "quarter_yq":
        return int(g[0]) * 4 + int(g[3]) - 1, True
    if kind == "quarter_qy":
        q = int(g[1]) - 1
        return (int(g[2]) * 4 + q, True) if g[2] else (q, False)
    if kind == "month":
        mo = _name_index(g[0], MONTHS)
        return (int(g[1]) * 12 + mo, True) if g[1] else (mo, False)
    if kind == "weekday":
        return _name_index(g[0], WEEKDAYS), False
    if kind == "time":
        return int(g[0]) * 60 + int(g[1]), False
    text = m.group(0)
    if len(text) > 15:  # beyond exact float range in the JS mirror
        return None
    return int(text), True


_MODULUS = {"quarter_qy": 4, "month": 12, "weekday": 7, "time": 1440}


def _slots(name: str) -> list[Slot]:
    """Candidate slots, rightmost first, without slots nested in bigger ones."""
    found: list[Slot] = []
    for kind, rx in _PATTERNS:
        for m in rx.finditer(name):
            if _value(kind, m) is not None:
                found.append(Slot(kind, m.start(), m.end(), m.group(0)))
    keep = [s for s in found if not any(
        o is not s and o.start <= s.start and s.end <= o.end and (o.end - o.start) > (s.end - s.start)
        for o in found)]
    # identical spans: keep the higher-priority kind only
    out: list[Slot] = []
    for s in sorted(keep, key=lambda s: (-s.end, s.start, _PRIORITY[s.kind])):
        if not any(o.start == s.start and o.end == s.end for o in out):
            out.append(s)
    return out


def _parse(kind: str, text: str) -> tuple[int, bool] | None:
    rx = dict(_PATTERNS)[kind]
    m = rx.fullmatch(text)
    return _value(kind, m) if m else None


# ---- stepping ----------------------------------------------------------------

def _date_step(prev: str, last: str) -> tuple[str, int] | None:
    """('day', n) or ('month', n) between two ISO dates."""
    rx = dict(_PATTERNS)["date"]
    a, b = rx.fullmatch(prev), rx.fullmatch(last)
    assert a and b
    ay, am, ad = (int(x) for x in a.groups())
    by, bm, bd = (int(x) for x in b.groups())
    if ad == bd and (ay, am) != (by, bm):
        return "month", (by * 12 + bm) - (ay * 12 + am)
    n = _days_from_civil(by, bm, bd) - _days_from_civil(ay, am, ad)
    return ("day", n) if n else None


def _step_between(slot: Slot, prev_text: str) -> int | tuple[str, int] | None:
    pv, lv = _parse(slot.kind, prev_text), _parse(slot.kind, slot.text)
    if pv is None or lv is None or pv[1] != lv[1]:
        return None
    if slot.kind == "date":
        return _date_step(prev_text, slot.text)
    n = lv[0] - pv[0]
    if slot.kind in _MODULUS and not lv[1]:
        n %= _MODULUS[slot.kind]
    return n or None


def _advance(slot: Slot, step: int | tuple[str, int]) -> str | None:
    rx = dict(_PATTERNS)[slot.kind]
    m = rx.fullmatch(slot.text)
    assert m
    g = m.groups()
    k = slot.kind
    if k == "date":
        y, mo, d = int(g[0]), int(g[1]), int(g[2])
        unit, n = step if isinstance(step, tuple) else ("day", step)
        if unit == "month":
            t = y * 12 + (mo - 1) + n
            y, mo = t // 12, t % 12 + 1
            d = min(d, _month_len(y, mo))
        else:
            y, mo, d = _civil_from_days(_days_from_civil(y, mo, d) + n)
        if not 1 <= y <= 9999:
            return None
        return f"{y:04d}-{mo:02d}-{d:02d}"
    assert isinstance(step, int)
    if k == "week":
        y, w = _iso_week_of(_iso_week_monday(int(g[0]), int(g[1])) + 7 * step)
        return f"{y:04d}-W{w:02d}" if 1 <= y <= 9999 else None
    if k == "quarter_yq":
        t = int(g[0]) * 4 + int(g[3]) - 1 + step
        return f"{t // 4:04d}{g[1]}{g[2]}{t % 4 + 1}" if 1 <= t // 4 <= 9999 else None
    if k == "quarter_qy":
        if g[2]:
            t = int(g[2]) * 4 + int(g[1]) - 1 + step
            return f"{g[0]}{t % 4 + 1} {t // 4:04d}" if 1 <= t // 4 <= 9999 else None
        return f"{g[0]}{(int(g[1]) - 1 + step) % 4 + 1}"
    if k == "month":
        mo = _name_index(g[0], MONTHS)
        if g[1]:
            t = int(g[1]) * 12 + mo + step
            if not 1 <= t // 12 <= 9999:
                return None
            nm, year = MONTHS[t % 12], f" {t // 12:04d}"
        else:
            nm, year = MONTHS[(mo + step) % 12], ""
        word = nm if _is_full(g[0], MONTHS) else nm[:3]
        return _match_case(word, g[0]) + year
    if k == "weekday":
        nm = WEEKDAYS[(_name_index(g[0], WEEKDAYS) + step) % 7]
        word = nm if _is_full(g[0], WEEKDAYS) else nm[:3]
        return _match_case(word, g[0])
    if k == "time":
        t = (int(g[0]) * 60 + int(g[1]) + step) % 1440
        h = str(t // 60).zfill(len(g[0]))
        return f"{h}:{t % 60:02d}"
    n = int(slot.text) + step
    if n < 0:
        return None
    width = len(slot.text) if slot.text.startswith("0") and len(slot.text) > 1 else 0
    return str(n).zfill(width)


def _is_full(word: str, names: list[str]) -> bool:
    return any(word.lower() == n.lower() for n in names) and len(word) > 3


_DEFAULT_STEP = {"time": 60}


def next_in_series(names: list[str]) -> str | None:
    """The name continuing the pattern in names (tree order), or None."""
    if not names:
        return None
    last = names[-1]
    slots = _slots(last)
    if not slots:
        return None
    chosen: Slot | None = None
    step: int | tuple[str, int] | None = None
    if len(names) >= 2:
        prev = names[-2]
        for s in slots:
            pre, suf = last[:s.start], last[s.end:]
            if len(prev) < len(pre) + len(suf) or not prev.startswith(pre) or not prev.endswith(suf):
                continue
            st = _step_between(s, prev[len(pre):len(prev) - len(suf)])
            if st is not None:
                chosen, step = s, st
                break
    if chosen is None:
        chosen = slots[0]
        step = _DEFAULT_STEP.get(chosen.kind, 1)
    assert step is not None
    new = _advance(chosen, step)
    if new is None:
        return None
    return last[:chosen.start] + new + last[chosen.end:]
