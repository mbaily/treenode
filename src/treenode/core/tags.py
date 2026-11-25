"""Hashtag parsing and normalisation (SPEC §4)."""

import re

from treenode.errors import ValidationError


class InvalidTagError(ValidationError, ValueError):
    """Raised for text that is not a valid hashtag."""

# `#` at start of text or after whitespace / an opening bracket or quote,
# followed by a run of letters, digits, `_`, `@`, `-`, `/`.
_TAG_RE = re.compile(r"""(?<![^\s(\[{"'])#([\w@/-]+)""")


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


def tag_matches(pattern: str, tag: str) -> bool:
    """`a/*` matches `a` and `a/...`; otherwise exact match."""
    if pattern.endswith("/*"):
        base = pattern[:-2]
        return tag == base or tag.startswith(base + "/")
    return tag == pattern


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
