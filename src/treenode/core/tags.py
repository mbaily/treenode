"""Hashtag parsing and normalisation (SPEC §4)."""

import re
import unicodedata

from treenode.errors import ValidationError


class InvalidTagError(ValidationError, ValueError):
    """Raised for text that is not a valid hashtag."""


# `#` at start of text or after whitespace / an opening bracket or quote,
# not right after `](` (Markdown link target `[x](#anchor)`) or `[[` (wiki
# heading link `[[#Heading]]`). Body characters include Unicode combining marks
# (e.g. U+0307 from `'İ'.lower() == 'i\u0307'`) so normalization is idempotent.
# Retained for compatibility; `_iter_tag_spans` also accepts Unicode combining marks.
_TAG_RE = re.compile(r"""(?<![^\s(\[{"'])(?<!\]\()(?<!\[\[)#([\w@/-]+)""")
_TAG_START_RE = re.compile(r"""(?<![^\s(\[{"'])(?<!\]\()(?<!\[\[)#""")


def _is_mark(ch: str) -> bool:
    return unicodedata.category(ch) in ("Mn", "Mc", "Me")


def _is_tag_char(ch: str) -> bool:
    return ch.isalnum() or ch in "_@/-" or _is_mark(ch)


def _is_tag_body(s: str, *, allow_glob: bool = False) -> bool:
    if not s:
        return False
    extra = "_@/*?-" if allow_glob else "_@/-"
    return all(ch.isalnum() or ch in extra or _is_mark(ch) for ch in s)


def _iter_tag_spans(text: str):
    n = len(text)
    for m in _TAG_START_RE.finditer(text):
        start = m.end()
        end = start
        while end < n and _is_tag_char(text[end]):
            end += 1
        if end > start:
            yield m.start(), end, text[start:end]


def _clean(body: str) -> str | None:
    body = body.rstrip("-/")
    if not body or not any(c.isalpha() for c in body):
        return None
    return body.lower()


def parse_tags(text: str) -> list[str]:
    """Return the distinct normalised tags (without '#') in order of appearance."""
    seen: dict[str, None] = {}
    for _, _, body in _iter_tag_spans(text):
        tag = _clean(body)
        if tag is not None:
            seen.setdefault(tag, None)
    return list(seen)


def normalize_tag(tag: str) -> str:
    """Validate a user-entered tag (with or without leading '#') and normalise it.
    Raises ValueError if it is not a valid tag."""
    body = tag.strip()
    if body.startswith("#"):
        body = body[1:]
    if not _is_tag_body(body):
        raise InvalidTagError(f"invalid tag: {tag!r}")
    cleaned = _clean(body)
    if cleaned is None:
        raise InvalidTagError(f"invalid tag: {tag!r}")
    return cleaned


def normalize_tag_pattern(pattern: str) -> str:
    """Validate and normalise a tag query pattern (`foo`, `a/*`, `*`, `*errand*`, `a?b`).
    Raises InvalidTagError on bad input."""
    body = pattern.strip()
    if body.startswith("#"):
        body = body[1:]
    if not body:
        raise InvalidTagError(f"invalid tag: {pattern!r}")
    if "*" not in body and "?" not in body:
        return normalize_tag(body)
    if body == "*":
        return "*"
    if body.endswith("/*") and "*" not in body[:-2] and "?" not in body[:-2]:
        return normalize_tag(body[:-2]) + "/*"
    if not _is_tag_body(body, allow_glob=True):
        raise InvalidTagError(f"invalid tag: {pattern!r}")
    return body.lower()


def _glob_to_regex(pattern: str) -> re.Pattern[str]:
    parts: list[str] = ["^"]
    for ch in pattern:
        if ch == "*":
            parts.append(".*")
        elif ch == "?":
            parts.append(".")
        else:
            parts.append(re.escape(ch))
    parts.append("$")
    return re.compile("".join(parts))


def tag_matches(pattern: str, tag: str) -> bool:
    """Match a normalised tag against a pattern:
    - `*` matches any non-empty tag
    - `a/*` (no other wildcards) matches `a` and `a/...`
    - glob patterns with `*` / `?` match across the full tag string
    - otherwise exact match."""
    if not tag:
        return False
    p = pattern.lower()
    t = tag.lower()
    if p == "*":
        return True
    if p.endswith("/*") and "*" not in p[:-2] and "?" not in p[:-2]:
        base = p[:-2]
        return t == base or t.startswith(base + "/")
    if "*" in p or "?" in p:
        return _glob_to_regex(p).match(t) is not None
    return t == p


def rewrite_tags(text: str, fn) -> str:
    """Replace each tag occurrence in text: fn(tag) returns the new normalised
    tag (without '#') or None to leave it unchanged. Trailing '-'/'/' kept."""
    if not text or "#" not in text:
        return text
    out: list[str] = []
    pos = 0
    for start, end, body in _iter_tag_spans(text):
        core = body.rstrip("-/")
        tag = _clean(core)
        if tag is None:
            continue
        new = fn(tag)
        if new is None or new == tag:
            continue
        out.append(text[pos:start])
        out.append("#" + new + body[len(core):])
        pos = end
    if pos == 0:
        return text
    out.append(text[pos:])
    return "".join(out)


def strip_inline_tags(name: str) -> str:
    """Remove valid `#tag` tokens from a node name and collapse whitespace."""
    if not name or "#" not in name:
        return " ".join(name.split())
    out: list[str] = []
    pos = 0
    for start, end, body in _iter_tag_spans(name):
        if _clean(body) is None:
            continue
        out.append(name[pos:start])
        pos = end
    if pos == 0:
        return " ".join(name.split())
    out.append(name[pos:])
    return " ".join("".join(out).split())
