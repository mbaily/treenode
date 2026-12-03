"""JSON Lines (JSONL / NDJSON) import/export.

Each non-empty line is one JSON object: either a bare node object (with optional
recursive `children`, shorthand `fields`, `tags`, `notes`, `type`) or a full
treenode JSON envelope. Export emits one compact root node JSON object per line.
"""

from __future__ import annotations

import json
from typing import Any

from treenode.core.store import Store, Tx
from treenode.errors import TreenodeError, ValidationError
from treenode.io import json_io


def export(store: Store, roots: list[int] | None = None) -> str:
    nodes_out, _, _ = json_io.export_node_dicts(store, roots)
    if not nodes_out:
        return ""
    return "\n".join(json.dumps(n, ensure_ascii=False, separators=(",", ":")) for n in nodes_out) + "\n"


def import_(
    tx: Tx,
    text: str,
    parent_id: int | None,
    *,
    position: int | None = None,
    merge: bool = False,
    merge_key: str | None = None,
    stats: dict[str, int] | None = None,
) -> list[int]:
    docs: list[dict[str, Any]] = []
    lines = text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    for lineno, raw_line in enumerate(lines, 1):
        line = raw_line.strip()
        if not line:
            continue
        try:
            obj = json_io.loads_strict(line)
        except ValidationError as e:
            raise ValidationError(f"line {lineno}: {e}") from e
        try:
            docs.append(json_io._normalize_doc(obj))
        except ValidationError as e:
            raise ValidationError(f"line {lineno}: {e}") from e

    combined: dict[str, Any] = {
        "format": json_io.FORMAT,
        "version": json_io.VERSION,
        "types": [],
        "nodes": [],
        "bookmarks": [],
        "saved_searches": [],
        "voice_readouts": [],
    }
    for doc in docs:
        combined["types"].extend(doc.get("types") or [])
        combined["nodes"].extend(doc.get("nodes") or [])
        combined["bookmarks"].extend(doc.get("bookmarks") or [])
        combined["saved_searches"].extend(doc.get("saved_searches") or [])
        combined["voice_readouts"].extend(doc.get("voice_readouts") or [])
    try:
        return json_io.import_doc(
            tx, combined, parent_id,
            position=position, merge=merge, merge_key=merge_key, stats=stats,
        )
    except TreenodeError:
        raise
    except (KeyError, TypeError, AttributeError, ValueError, IndexError) as e:
        raise ValidationError(f"malformed JSONL item ({type(e).__name__}: {e})") from None
