"""Hashtag parsing and normalisation (SPEC §4)."""

import re

from treenode.errors import ValidationError


class InvalidTagError(ValidationError, ValueError):
    """Raised for text that is not a valid hashtag."""

# `#` at start of text or after whitespace / an opening bracket or quote,
# followed by a run of letters, digits, `_`, `@`, `-`, `/`. Not a tag right
# after `](` (Markdown link target `[x](#anchor)`) or `[[` (wiki heading link
# `[[#Heading]]`).
_TAG_RE = re.compile(r"""(?<![^\s(\[{"'])(?<!\]\()(?<!\[\[)#([\w@/-]+)""")


def _clean(body: str) -> str | None:
    body = body.rstrip("-/")
    if not body or not any(c.isalpha() for c in body):
        return None
    return body.lower()


def parse_tags(text: str) -> list[str]:
    """Return the distinct normalised tags (without '#') in order of appearance."""
    seen: dict[str, None] = {}
    for m in _TAG_RE.finditer(text):
        tag = _clean(m.group(1))
        if tag is not None:
            seen.setdefault(tag, None)
    return list(seen)


def normalize_tag(tag: str) -> str:
    """Validate a user-entered tag (with or without leading '#') and normalise it.
    Raises ValueError if it is not a valid tag."""
    body = tag.strip()
    if body.startswith("#"):
        body = body[1:]
    if not re.fullmatch(r"[\w@/-]+", body):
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
    if not re.fullmatch(r"[\w@/*?-]+", body):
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

    def sub(m: re.Match) -> str:
        body = m.group(1)
        core = body.rstrip("-/")
        tag = _clean(core)
        if tag is None:
            return m.group(0)
        new = fn(tag)
        if new is None or new == tag:
            return m.group(0)
        return "#" + new + body[len(core):]

    return _TAG_RE.sub(sub, text)
