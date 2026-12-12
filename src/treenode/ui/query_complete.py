"""On-demand completion for query prompts and command arguments."""

from itertools import islice

from textual.widgets import Input

from treenode.core.store import Store
from treenode.core.tagops import all_tags

_PREFIXES = (
    "type:", "under:", "children:", "path:", "has:", "defined:", "is:", "name:", "notes:",
    "text:", "sort:", "group:", "parent:(", "child:(", "ancestor:(", "descendant:(",
)
_KEYS = {
    "is": ("bookmarked", "leaf", "root", "tagged", "trashed"),
    "has": ("children", "notes", "tag"),
    "sort": ("name", "type", "created", "modified", "depth"),
    "group": ("tagset", "tag", "type", "parent", "ancestor", "created/month", "modified/week"),
}


def _span(text: str, cursor: int) -> tuple[int, int]:
    """Replace just the active token, keeping negation, parentheses and later terms."""
    start = 0
    quoted = False
    end = len(text)
    for i, ch in enumerate(text):
        if ch == '"':
            quoted = not quoted
        elif not quoted and (ch.isspace() or ch in "()"):
            if i >= cursor:
                end = i
                break
            start = i + 1
    for marker in "?-":
        if start < cursor and text[start] == marker:
            start += 1
    return start, end


def _quote(value: str) -> str:
    return f'"{value}"' if any(c.isspace() or c in "()" for c in value) else value


def candidates(store: Store, token: str) -> list[str]:
    if not token or token in {"AND", "OR", "NOT"}:
        return []
    key, sep, value = token.partition(":")
    key = key.casefold() if sep else ""
    prefix = key + sep
    if not sep:
        value = token
    if key in ("sort", "group") and value.startswith("-"):
        prefix += "-"
        value = value[1:]
    needle = value.strip('"').casefold()
    choices = []
    if token.startswith("#"):
        counts = all_tags(store)
        choices = ["#" + tag for tag in sorted(counts, key=lambda t: (-counts[t], t))]
    elif key in ("under", "children", "path"):
        idx = store.index
        # Prefer matching branches, even when only the last path component matches.
        paths = []
        for nid in islice(idx.walk(), 2000):
            path = idx.path(nid)
            if needle in path.casefold():
                paths.append((not idx.has_children(nid), len(path), path))
        choices = [p for _, _, p in sorted(paths)]
    elif key == "type":
        choices = [r["name"] for r in store.read("SELECT name FROM type ORDER BY name COLLATE NOCASE")]
    elif key == "is":
        choices = list(_KEYS[key])
    elif key in ("", "sort", "group", "has", "defined"):
        if not key and any(c in token for c in "=!<>~"):
            return []
        choices = list(_KEYS.get(key, ()))
        for row in store.read("SELECT DISTINCT name, kind FROM field_def WHERE overrides_def_id IS NULL "
                              "ORDER BY name COLLATE NOCASE"):
            choices.append(row["name"])
            if key == "group" and row["kind"] in ("date", "datetime"):
                choices.extend(f"{row['name']}/{unit}" for unit in ("week", "month"))
        if not key:
            choices.extend(("created", "modified", "depth"))
    matches = [prefix + _quote(v) for v in choices if needle in v.casefold() and '"' not in v]
    if not key and not token.startswith('"'):
        matches.extend(p for p in _PREFIXES if p.startswith(needle))
    return sorted(dict.fromkeys(matches), key=lambda s: not s.casefold().replace('"', '').startswith(prefix + needle))


class QueryCompletion:
    """Remember the original alternatives while Tab cycles through replacements."""

    def __init__(self):
        self.last = None
        self.options: list[str] = []

    def cycle(self, store: Store, inp: Input, backwards: bool = False) -> bool:
        text, cursor = inp.value, inp.cursor_position
        if (text, cursor, store.version) != self.last:
            start, end = _span(text, cursor)
            self.options = candidates(store, text[start:cursor])
            self.before, self.after = text[:start], text[end:]
            self.index = 0 if backwards else -1
        if not self.options:
            return False
        self.index = (self.index + (-1 if backwards else 1)) % len(self.options)
        left = self.before + self.options[self.index]
        inp.value = left + self.after
        inp.cursor_position = len(left)
        self.last = (inp.value, inp.cursor_position, store.version) if len(self.options) > 1 else None
        return True
