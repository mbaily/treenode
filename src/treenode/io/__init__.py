"""Import/export registry (SPEC §16)."""

import sys
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from treenode.core.store import Store
from treenode.errors import ValidationError
from treenode.io import csv_io, json_io, markdown, opml, text

FORMATS = {"json": json_io, "opml": opml, "md": markdown, "csv": csv_io, "txt": text}
_EXT = {".json": "json", ".opml": "opml", ".xml": "opml", ".md": "md", ".markdown": "md",
        ".csv": "csv", ".txt": "txt"}


MAX_DEPTH = 20_000


@contextmanager
def _headroom() -> Iterator[None]:
    """Deep trees recurse in the XML/JSON (de)serialisers: allow more frames."""
    old = sys.getrecursionlimit()
    sys.setrecursionlimit(max(old, MAX_DEPTH * 3))
    try:
        yield
    except RecursionError:
        raise ValidationError("tree is too deep for this format") from None
    finally:
        sys.setrecursionlimit(old)


def _module(fmt: str):
    try:
        return FORMATS[fmt]
    except KeyError:
        raise ValidationError(f"unknown format {fmt!r} (use {', '.join(FORMATS)})") from None


def guess_format(path: str | Path) -> str:
    try:
        return _EXT[Path(path).suffix.lower()]
    except KeyError:
        raise ValidationError(f"cannot tell format of {path}; give one of {', '.join(FORMATS)}") from None


def export_text(store: Store, fmt: str, roots: list[int] | None = None) -> str:
    """Export the whole tree (roots=None) or the given subtrees."""
    mod = _module(fmt)
    with _headroom():
        return mod.export(store, roots)


def import_text(store: Store, fmt: str, data: str, parent_id: int | None = None) -> list[int]:
    """Import as children of parent_id (None = top level), as one undo group.
    Returns the new top-level node ids."""
    mod = _module(fmt)
    data = data.removeprefix("\ufeff")  # byte-order mark (e.g. Excel CSV)
    with _headroom(), store.action(f"Import {fmt}") as tx:
        return mod.import_(tx, data, parent_id)


def export_file(store: Store, fmt: str | None, path: str | Path,
                roots: list[int] | None = None) -> None:
    Path(path).write_text(export_text(store, fmt or guess_format(path), roots), encoding="utf-8")


def import_file(store: Store, fmt: str | None, path: str | Path,
                parent_id: int | None = None) -> list[int]:
    data = Path(path).read_text(encoding="utf-8-sig")
    return import_text(store, fmt or guess_format(path), data, parent_id)
