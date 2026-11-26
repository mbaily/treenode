"""Optimal sparse-DP fuzzy path matching shared by the TUI picker and Web search."""

from __future__ import annotations

from treenode.core.index import NodeIndex


def fuzzy_score(needle: str, hay: str) -> float | None:
    """Optimal subsequence match score (higher is better), None if no match.

    Uses sparse DP over matching character positions so a contiguous or
    word-start match later in the path (e.g. 'cel' in '.../Blue Celco knife')
    always beats a scattered greedy match earlier in ancestor folders."""
    h = hay.casefold()
    q = "".join(ch for ch in needle.casefold() if not ch.isspace())
    m = len(q)
    if m == 0:
        return -len(h) * 0.02
    n = len(h)
    if m > n:
        return None

    # Fast O(n) forward/backward feasibility bounds: rejects non-matches immediately
    # and prunes positions that cannot participate in any valid alignment.
    first = [0] * m
    pos = 0
    for k, ch in enumerate(q):
        i = h.find(ch, pos)
        if i < 0:
            return None
        first[k] = i
        pos = i + 1

    last = [0] * m
    end = n
    for k in range(m - 1, -1, -1):
        i = h.rfind(q[k], first[k], end)
        last[k] = i
        end = i

    base_start = h.rfind("/") + 1

    def _char_bonus(idx: int) -> float:
        bonus = 4.0 if idx >= base_start else 0.0
        if idx == 0 or h[idx - 1] == "/":
            bonus += 8.0
        elif h[idx - 1] in " -_.#([":
            bonus += 6.0
        return bonus

    ch0 = q[0]
    prev: list[tuple[int, float]] = []
    i = first[0]
    lim = last[0]
    while i <= lim:
        j = h.find(ch0, i, lim + 1)
        if j < 0:
            break
        prev.append((j, _char_bonus(j)))
        i = j + 1

    for k in range(1, m):
        ch = q[k]
        cur: list[tuple[int, float]] = []
        i = first[k]
        lim = last[k]
        while i <= lim:
            j = h.find(ch, i, lim + 1)
            if j < 0:
                break
            cb = _char_bonus(j)
            best = float("-inf")
            for p, ps in prev:
                if p >= j:
                    break
                step = 10.0 if j == p + 1 else -min(j - p - 1, 12) * 0.5
                cand = ps + step + cb
                if cand > best:
                    best = cand
            if best > float("-inf"):
                cur.append((j, best))
            i = j + 1
        if not cur:
            return None
        prev = cur

    return max(sc for _, sc in prev) - n * 0.02


def fuzzy_search_nodes(
    idx: NodeIndex,
    query: str,
    *,
    exclude: set[int] | None = None,
    root: int | None = None,
) -> list[int]:
    """Return live node IDs matching `query` fuzzily by full path, ranked best-first."""
    q = query.strip()
    if not q:
        return []
    excl = exclude or set()
    paths: dict[int | None, str] = {None: ""}
    if root is not None:
        paths[root] = idx.path(root)
    scored: list[tuple[float, int]] = []
    for nid in idx.walk(root):
        e = idx.get(nid)
        parent = paths.get(e.parent_id, "")
        p = f"{parent}/{e.name}" if parent else e.name
        paths[nid] = p
        if nid in excl:
            continue
        sc = fuzzy_score(q, p)
        if sc is not None:
            scored.append((sc, nid))
    scored.sort(key=lambda item: -item[0])
    return [nid for _, nid in scored]
