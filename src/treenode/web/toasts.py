"""Toasts of the browser app and which of them are shown.

toasts.json (in this package) lists every toast id with an example message
and, for toasts shown as errors, a kind ("error": something failed, "cant":
can't do that yet, e.g. nothing selected). The frontend types its ids from the
same file (frontend/src/lib/toasts.ts).

~/.config/treenode/web-toasts.json (paths.toasts_file()) holds your choice per
toast, `"node.renamed": {"on": false, "example": "renamed"}`. treenode-web
keeps it up to date at startup: every toast is listed (new ones as on), your
on/off choices are kept, examples are refreshed, and entries for toasts that
no longer exist are kept but reported. It is written in sections (messages,
errors, can't-do-that) under `//` comment lines, which the reader skips (JSON
itself has no comments). The ids switched off reach every page as
data-toasts-off."""

import json
import os
from functools import cache
from pathlib import Path

_REGISTRY = Path(__file__).with_name("toasts.json")

SECTIONS = [
    ("info", "Messages after an action"),
    ("error", "Errors: something failed or is broken (shown in red)"),
    ("cant", "Errors: can't do that yet, e.g. nothing selected, no query (shown in red)"),
]


@cache
def _registry() -> dict[str, dict]:
    return dict(sorted(json.loads(_REGISTRY.read_text()).items()))


def toast_ids() -> dict[str, str]:
    """Every toast id -> an example message, sorted by id."""
    return {tid: e["example"] for tid, e in _registry().items()}


def toast_kind(tid: str) -> str:
    """"info", "error" (something failed) or "cant" (can't do that yet)."""
    return _registry().get(tid, {}).get("kind", "info")


def _strip_comments(text: str) -> str:
    """Blank out whole-line // comments (the file's section headings)."""
    return "\n".join("" if ln.lstrip().startswith("//") else ln for ln in text.split("\n"))


def _read(path: Path) -> tuple[dict | None, list[str]]:
    """The file's entries (None: missing), and problems reading it."""
    if not path.exists():
        return None, []
    try:
        data = json.loads(_strip_comments(path.read_text()))
    except (ValueError, OSError) as e:
        return None, [f"could not read {path}: {e}; showing every toast (file left as it is)"]
    if not isinstance(data, dict):
        return None, [f"{path}: top level must be an object; showing every toast (file left as it is)"]
    return data, []


def _choices(data: dict, path: Path) -> tuple[dict[str, bool], list[str]]:
    on: dict[str, bool] = {}
    warnings: list[str] = []
    for tid, entry in data.items():
        val = entry.get("on") if isinstance(entry, dict) else entry
        if isinstance(val, bool):
            on[tid] = val
        else:
            warnings.append(f"{path}: {tid}: \"on\" should be true or false; showing it")
    return on, warnings


def plan(path: Path) -> tuple[dict | None, list[str], list[str]]:
    """(the file as it should be, or None to leave it alone; ids switched
    off; warnings)."""
    data, warnings = _read(path)
    if warnings:
        return None, [], warnings
    on, warnings = _choices(data or {}, path)
    ids = toast_ids()
    out: dict = {}
    for tid, example in ids.items():
        out[tid] = {"on": on.get(tid, True), "example": example}
    for tid in sorted(set(data or {}) - set(ids)):
        warnings.append(f"{path}: '{tid}' is not a toast (any more); kept, has no effect")
        out[tid] = data[tid]  # type: ignore[index]
    off = [tid for tid in ids if not out[tid]["on"]]
    return out, off, warnings


def _dump(data: dict) -> str:
    """One toast per line, in sections under // headings."""
    ids = toast_ids()
    groups = [(title, [t for t in data if t in ids and toast_kind(t) == kind]) for kind, title in SECTIONS]
    groups.append(("No longer used (kept, has no effect; delete if you like)", [t for t in data if t not in ids]))
    last = [k for _, ks in groups for k in ks][-1]
    lines = ["{",
             "  // Toasts of the treenode web app. Set \"on\": false to hide one, then restart",
             "  // treenode-web and reload the page. treenode-web rewrites this file at startup:",
             "  // new toasts are added as on, your choices are kept (comments are its own)."]
    for title, ks in groups:
        if not ks:
            continue
        lines += ["", f"  // ---- {title} ----"]
        for k in ks:
            row = f"  {json.dumps(k, ensure_ascii=False)}: {json.dumps(data[k], ensure_ascii=False)}"
            lines.append(row if k == last else row + ",")
    return "\n".join([*lines, "}", ""])


def sync_toasts_file(path: Path) -> tuple[list[str], list[str]]:
    """Bring the file up to date (create it, add new toasts) and return
    (ids switched off, warnings). Writes only when something changed."""
    want, off, warnings = plan(path)
    if want is None:
        return off, warnings
    text = _dump(want)
    try:
        if not path.exists() or path.read_text() != text:
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_name(path.name + ".tmp")
            tmp.write_text(text)
            os.replace(tmp, path)
    except OSError as e:
        warnings.append(f"could not update {path}: {e}")
    return off, warnings


def list_toasts(path: Path) -> str:
    """Every toast with its status in `path` (read only)."""
    _, off, warnings = plan(path)
    ids = toast_ids()
    width = max(map(len, ids))
    lines = [f"Toasts of the web app. Switch one off: set \"on\": false in {path}",
             "then restart treenode-web. off = switched off now."]
    for kind, title in SECTIONS:
        lines += ["", f"{title}:"]
        for tid, example in ids.items():
            if toast_kind(tid) == kind:
                lines.append(f"{'off' if tid in off else '   '}  {tid:<{width}}  {example}")
    return "\n".join([*lines, *(f"warning: {w}" for w in warnings)])
