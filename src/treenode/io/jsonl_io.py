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
    for lineno, raw_line in enumerate(text.splitlines(), 1):
        line = raw_line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except json.JSONDecodeError as e:
            raise ValidationError(f"line {lineno}: invalid JSON: {e}") from e
        try:
            docs.append(json_io._normalize_doc(obj))
        except ValidationError as e:
            raise ValidationError(f"line {lineno}: {e}") from e

    all_roots: list[int] = []
    cur_pos = position
    for doc in docs:
        before_sibs = len(tx.index.children(parent_id)) if cur_pos is not None else 0
        try:
            got = json_io.import_doc(
                tx, doc, parent_id,
                position=cur_pos, merge=merge, merge_key=merge_key, stats=stats,
            )
        except TreenodeError:
            raise
        except (KeyError, TypeError, AttributeError, ValueError, IndexError) as e:
            raise ValidationError(f"malformed JSONL item ({type(e).__name__}: {e})") from None
        all_roots.extend(got)
        if cur_pos is not None:
            cur_pos += max(0, len(tx.index.children(parent_id)) - before_sibs)
    return all_roots
