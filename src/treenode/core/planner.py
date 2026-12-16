"""Hashtag-based Context / Batch Planner engine.

Pure, deterministic planning over treenode's existing tree, tags, checkboxes,
and query engine — no geographic coordinates required.

Core mathematical primitives:
- Equivalence classes (tag aliases + place-name canonicalization)
- Implication DAG + upward closure (parent-tag rules: #coles -> #supermarket)
- Lexical scoping / shadowing (tree ancestor tag inheritance unless overridden)
- Query-scoped eligibility (treenode query chooses the candidate pool)
- Optional tag namespace prefix (e.g. ``ctx/`` or ``@``)
- All matching groups by default, or weighted greedy set cover for optimised stops
- Cover -> disjoint partition (first-fit deduplication)
- Forced-seed Set Cover (pinned contexts & pinned ad-hoc places)
- 3-state monotone edge lattice per (item, context): fresh -> ruled-out -> exhausted,
  solved via two-tier Set Cover (fresh first, then revisit fallback)
- Precedence-constrained Set Cover for ``->`` ordered step chains, with cycle
  unrolling into repeat visits (``<key>~visitN``)
- Content-addressed tombstones (SHA-256 fingerprint) for hide-until-edited
- Max-min fairness (water-filling) for compact grouped previews

Must remain bit-for-bit identical with ``frontend/src/lib/domain/planner.ts``.
"""

from __future__ import annotations

import hashlib
import json
import math
import re
import unicodedata
from dataclasses import dataclass, field
from typing import Any

from treenode.core import ops
from treenode.core.query import QueryError, run_query
from treenode.core.store import Store
from treenode.core.tags import InvalidTagError, normalize_tag, parse_tags
from treenode.core.typesys import default_tags

_ARROW_RE = re.compile(r"(?:(?<=^)|(?<=\s))(?:->|→)(?=\s|$)")
_COMBINING_RE = re.compile(r"[\u0300-\u036f]+")
_NON_WORD_RE = re.compile(r"[\W_]+")
_CTX_KEY_RE = re.compile(r"^ctx:(-?\d+)(~visit\d+)?$")
_ITEM_KEY_RE = re.compile(r"^node:(-?\d+)(~leg\d+)?$")
_STATE_KEY_RE = re.compile(r"^(config|session):(-?\d+)$")


# ---- Data structures -------------------------------------------------------


@dataclass(frozen=True)
class PlannerProfile:
    id: int
    name: str
    position: int


@dataclass(frozen=True)
class PlannerContext:
    id: int
    profile_id: int
    name: str
    tags: tuple[str, ...]
    cost: float
    position: int
    pinned: bool


@dataclass(frozen=True)
class PlannerConfig:
    scope_query: str = ""
    tag_prefix: str = ""
    match_mode: str = "any"  # "any" (OR) | "all" (AND)
    display_mode: str = "all"  # "all" matching groups | "optimised" stops
    inherit_tags: bool = True
    group_inherited: bool = True
    aliases: dict[str, str] = field(default_factory=dict)
    implies: dict[str, tuple[str, ...]] = field(default_factory=dict)
    flexible_tags: tuple[str, ...] = ()
    muted_tags: tuple[str, ...] = ()


@dataclass(frozen=True)
class VisitRecord:
    item_ids: tuple[str, ...] = ()
    exhausted_ids: tuple[str, ...] = ()


@dataclass(frozen=True)
class PlannerSession:
    order: tuple[str, ...] = ()
    visits: dict[str, VisitRecord] = field(default_factory=dict)
    assignments: dict[str, str] = field(default_factory=dict)
    pinned_places: tuple[str, ...] = ()
    legs_done: dict[int, int] = field(default_factory=dict)
    paused_nodes: tuple[int, ...] = ()
    dismissed: dict[int, str] = field(default_factory=dict)


@dataclass(frozen=True)
class LegInfo:
    source_id: int
    index: int       # 0-based leg index
    count: int       # total legs in the chain
    active: bool     # True only for the first remaining leg


@dataclass(frozen=True)
class PlannerItem:
    item_key: str           # "node:<id>" or "node:<id>~leg<k>"
    node_id: int
    name: str
    display_name: str       # prefixed with "(k/n) " for legs
    parent_id: int | None
    inherited_from: int | None
    tags: tuple[str, ...]   # effective resolved tags (after alias + prefix filter)
    all_tags: tuple[str, ...]  # full node tags (for mute check)
    flexible_tag: str | None
    done: bool
    fingerprint: str
    leg: LegInfo | None = None


@dataclass(frozen=True)
class PlannedStop:
    key: str                # "ctx:<id>", "place:<norm>", or "<base>~visit<N>"
    name: str
    context_id: int | None
    cost: float
    items: tuple[PlannerItem, ...]
    return_visit: bool
    pinned: bool
    repeat_of: str | None = None
    visit_number: int | None = None


@dataclass(frozen=True)
class CandidateStop:
    key: str
    name: str
    context_id: int
    cost: float
    position: int
    pinned: bool
    items: tuple[PlannerItem, ...]


@dataclass(frozen=True)
class PlannerGroup:
    group_key: str          # "parent:<id>" or "item:<item_key>"
    parent_id: int | None
    parent_name: str | None
    items: tuple[PlannerItem, ...]
    preview: str


@dataclass(frozen=True)
class PlannerResult:
    stops: tuple[PlannedStop, ...]
    needs_assignment: tuple[PlannerItem, ...]
    unmatched: tuple[PlannerItem, ...]
    alternatives: tuple[CandidateStop, ...]
    paused: tuple[PlannerItem, ...]
    dismissed: tuple[PlannerItem, ...]
    completed: tuple[PlannerItem, ...]
    recognised_tags: tuple[str, ...]
    total_active: int
    covered_count: int
    scope_error: str | None = None


# ---- Normalization & validation helpers ------------------------------------


def normalize_place_name(name: str) -> str:
    """Canonicalize a context/place name for case/punctuation-insensitive merging."""
    nfkd = unicodedata.normalize("NFKD", name)
    no_marks = _COMBINING_RE.sub("", nfkd).casefold()
    no_apos = no_marks.replace("'", "").replace("\u2019", "")
    collapsed = " ".join("".join(c if c.isalnum() else " " for c in no_apos).split())
    if collapsed:
        return collapsed
    return " ".join(name.split()).casefold()


def place_key(name: str) -> str:
    return "place:" + normalize_place_name(name)


def clean_tag_prefix(prefix: str) -> str:
    p = prefix.strip()
    if p.startswith("#"):
        p = p[1:]
    return p.lower()


def _safe_norm_tag(raw: str) -> str | None:
    try:
        return normalize_tag(raw)
    except (InvalidTagError, ValueError):
        return None


def normalize_context_tags(raw_tags: Any) -> list[str]:
    """Parse and deduplicate a list (or whitespace/comma-separated string) of tags."""
    if isinstance(raw_tags, str):
        parts = re.split(r"[\s,]+", raw_tags.strip())
    elif isinstance(raw_tags, (list, tuple)):
        parts = [str(x) for x in raw_tags]
    else:
        return []
    seen: dict[str, None] = {}
    for p in parts:
        p = p.strip()
        if not p:
            continue
        t = _safe_norm_tag(p)
        if t is not None:
            seen.setdefault(t, None)
    return list(seen)


def sanitize_cost(raw: Any) -> float:
    if isinstance(raw, bool):
        return 1.0
    try:
        v = float(raw)
    except (TypeError, ValueError):
        return 1.0
    if not math.isfinite(v) or v <= 0:
        return 1.0
    return v


def normalize_config(raw: Any) -> PlannerConfig:
    if not isinstance(raw, dict):
        return PlannerConfig()
    scope_query = str(raw.get("scope_query") or "").strip()
    tag_prefix = clean_tag_prefix(str(raw.get("tag_prefix") or ""))
    match_mode = "all" if str(raw.get("match_mode") or "").strip().lower() == "all" else "any"
    display_mode = "optimised" if raw.get("display_mode") == "optimised" else "all"
    inherit_tags = bool(raw.get("inherit_tags", True))
    group_inherited = bool(raw.get("group_inherited", True))

    aliases: dict[str, str] = {}
    raw_aliases = raw.get("aliases")
    if isinstance(raw_aliases, dict):
        for k, v in raw_aliases.items():
            nk = _safe_norm_tag(str(k))
            nv = _safe_norm_tag(str(v))
            if nk and nv and nk != nv:
                aliases[nk] = nv

    implies: dict[str, tuple[str, ...]] = {}
    raw_implies = raw.get("implies")
    if isinstance(raw_implies, dict):
        for k, v in raw_implies.items():
            nk = _safe_norm_tag(str(k))
            if not nk:
                continue
            targets = [t for t in normalize_context_tags(v) if t != nk]
            if targets:
                implies[nk] = tuple(targets)

    flexible_tags = tuple(normalize_context_tags(raw.get("flexible_tags") or ()))
    muted_tags = tuple(normalize_context_tags(raw.get("muted_tags") or ()))
    return PlannerConfig(
        scope_query=scope_query,
        tag_prefix=tag_prefix,
        match_mode=match_mode,
        display_mode=display_mode,
        inherit_tags=inherit_tags,
        group_inherited=group_inherited,
        aliases=aliases,
        implies=implies,
        flexible_tags=flexible_tags,
        muted_tags=muted_tags,
    )


def config_to_dict(cfg: PlannerConfig) -> dict[str, Any]:
    return {
        "scope_query": cfg.scope_query,
        "tag_prefix": cfg.tag_prefix,
        "match_mode": "all" if cfg.match_mode == "all" else "any",
        "display_mode": "optimised" if cfg.display_mode == "optimised" else "all",
        "inherit_tags": cfg.inherit_tags,
        "group_inherited": cfg.group_inherited,
        "aliases": dict(sorted(cfg.aliases.items())),
        "implies": {k: list(v) for k, v in sorted(cfg.implies.items())},
        "flexible_tags": list(cfg.flexible_tags),
        "muted_tags": list(cfg.muted_tags),
    }


def planner_state_key(kind: str, profile_id: int = 1) -> str:
    return f"{kind}:{int(profile_id)}"


def remap_planner_state_key(key: str, profile_map: dict[int, int] | None = None) -> str:
    if not profile_map:
        return key
    m = _STATE_KEY_RE.match(key)
    if not m:
        return key
    pid = int(m.group(2))
    return f"{m.group(1)}:{profile_map.get(pid, pid)}"


def normalize_session(raw: Any) -> PlannerSession:
    if not isinstance(raw, dict):
        return PlannerSession()
    order_raw = raw.get("order")
    order_seen: dict[str, None] = {}
    if isinstance(order_raw, (list, tuple)):
        for k in order_raw:
            s = str(k).strip()
            if s:
                order_seen.setdefault(s, None)

    visits: dict[str, VisitRecord] = {}
    raw_visits = raw.get("visits")
    if isinstance(raw_visits, dict):
        for k, v in raw_visits.items():
            sk = str(k).strip()
            if not sk or not isinstance(v, dict):
                continue
            iids = tuple(dict.fromkeys(str(x) for x in (v.get("item_ids") or ()) if str(x)))
            eids = tuple(dict.fromkeys(str(x) for x in (v.get("exhausted_ids") or ()) if str(x)))
            if iids or eids:
                visits[sk] = VisitRecord(item_ids=iids, exhausted_ids=eids)

    assignments: dict[str, str] = {}
    raw_assign = raw.get("assignments")
    if isinstance(raw_assign, dict):
        for k, v in raw_assign.items():
            sk = str(k).strip()
            sv = " ".join(str(v).split())
            if sk and sv:
                assignments[sk] = sv

    pinned_places_seen: dict[str, str] = {}
    raw_pp = raw.get("pinned_places")
    if isinstance(raw_pp, (list, tuple)):
        for p in raw_pp:
            sp = " ".join(str(p).split())
            if sp:
                pk = place_key(sp)
                pinned_places_seen.setdefault(pk, sp)

    legs_done: dict[int, int] = {}
    raw_legs = raw.get("legs_done")
    if isinstance(raw_legs, dict):
        for k, v in raw_legs.items():
            try:
                nid = int(k)
                cnt = int(v)
            except (TypeError, ValueError):
                continue
            if cnt > 0:
                legs_done[nid] = cnt

    paused_seen: dict[int, None] = {}
    raw_paused = raw.get("paused_nodes")
    if isinstance(raw_paused, (list, tuple)):
        for x in raw_paused:
            try:
                paused_seen.setdefault(int(x), None)
            except (TypeError, ValueError):
                continue

    dismissed: dict[int, str] = {}
    raw_dism = raw.get("dismissed")
    if isinstance(raw_dism, dict):
        for k, v in raw_dism.items():
            try:
                nid = int(k)
            except (TypeError, ValueError):
                continue
            fp = str(v).strip()
            if fp:
                dismissed[nid] = fp

    return PlannerSession(
        order=tuple(order_seen),
        visits=visits,
        assignments=assignments,
        pinned_places=tuple(pinned_places_seen.values()),
        legs_done=legs_done,
        paused_nodes=tuple(paused_seen),
        dismissed=dismissed,
    )


def session_to_dict(sess: PlannerSession) -> dict[str, Any]:
    return {
        "order": list(sess.order),
        "visits": {
            k: {"item_ids": list(v.item_ids), "exhausted_ids": list(v.exhausted_ids)}
            for k, v in sorted(sess.visits.items())
        },
        "assignments": dict(sorted(sess.assignments.items())),
        "pinned_places": list(sess.pinned_places),
        "legs_done": {str(k): v for k, v in sorted(sess.legs_done.items())},
        "paused_nodes": list(sess.paused_nodes),
        "dismissed": {str(k): v for k, v in sorted(sess.dismissed.items())},
    }


def _remap_ctx_key(key: str, ctx_map: dict[int, int]) -> str:
    m = _CTX_KEY_RE.match(key)
    if not m:
        return key
    cid = int(m.group(1))
    mapped = ctx_map.get(cid, cid)
    return f"ctx:{mapped}{m.group(2) or ''}"


def _remap_item_key(key: str, node_map: dict[int, int]) -> str:
    m = _ITEM_KEY_RE.match(key)
    if not m:
        return key
    nid = int(m.group(1))
    mapped = node_map.get(nid, nid)
    return f"node:{mapped}{m.group(2) or ''}"


def session_has_temp_ids(raw: Any) -> bool:
    """Only examine references. A place name such as 'Shop -1' is ordinary text."""
    session = normalize_session(raw)
    if any(n < 0 for n in (*session.paused_nodes, *session.legs_done, *session.dismissed)):
        return True
    for key in (*session.order, *session.visits):
        if (m := _CTX_KEY_RE.fullmatch(key)) and int(m[1]) < 0:
            return True
    items = set(session.assignments)
    for visit in session.visits.values():
        items.update(visit.item_ids)
        items.update(visit.exhausted_ids)
    return any((m := _ITEM_KEY_RE.fullmatch(key)) and int(m[1]) < 0 for key in items)


def remap_planner_session_dict(
    raw: Any,
    node_map: dict[int, int] | None = None,
    ctx_map: dict[int, int] | None = None,
) -> dict[str, Any]:
    """Remap temporary negative node / planner_context IDs inside a session dict."""
    sess = normalize_session(raw)
    nmap = node_map or {}
    cmap = ctx_map or {}
    if not nmap and not cmap:
        return session_to_dict(sess)

    order = tuple(dict.fromkeys(_remap_ctx_key(k, cmap) for k in sess.order))
    visits: dict[str, VisitRecord] = {}
    for k, v in sess.visits.items():
        nk = _remap_ctx_key(k, cmap)
        iids = tuple(dict.fromkeys(_remap_item_key(x, nmap) for x in v.item_ids))
        eids = tuple(dict.fromkeys(_remap_item_key(x, nmap) for x in v.exhausted_ids))
        if nk in visits:
            prev = visits[nk]
            iids = tuple(dict.fromkeys(prev.item_ids + iids))
            eids = tuple(dict.fromkeys(prev.exhausted_ids + eids))
        visits[nk] = VisitRecord(item_ids=iids, exhausted_ids=eids)

    assignments = {
        _remap_item_key(k, nmap): v for k, v in sess.assignments.items()
    }
    legs_done = {nmap.get(nid, nid): cnt for nid, cnt in sess.legs_done.items()}
    paused_nodes = tuple(dict.fromkeys(nmap.get(nid, nid) for nid in sess.paused_nodes))
    dismissed = {nmap.get(nid, nid): fp for nid, fp in sess.dismissed.items()}
    return session_to_dict(
        PlannerSession(
            order=order,
            visits=visits,
            assignments=assignments,
            pinned_places=sess.pinned_places,
            legs_done=legs_done,
            paused_nodes=paused_nodes,
            dismissed=dismissed,
        )
    )


def strip_temp_planner_session_dict(raw: Any) -> dict[str, Any]:
    """Remove any unmapped negative temporary node / context IDs from a session dict."""
    sess = normalize_session(raw)
    is_temp_ctx = lambda k: bool(_CTX_KEY_RE.match(k) and int(_CTX_KEY_RE.match(k).group(1)) < 0)  # type: ignore[union-attr]
    is_temp_item = lambda k: bool(_ITEM_KEY_RE.match(k) and int(_ITEM_KEY_RE.match(k).group(1)) < 0)  # type: ignore[union-attr]

    order = tuple(k for k in sess.order if not is_temp_ctx(k))
    visits: dict[str, VisitRecord] = {}
    for k, v in sess.visits.items():
        if is_temp_ctx(k):
            continue
        iids = tuple(x for x in v.item_ids if not is_temp_item(x))
        eids = tuple(x for x in v.exhausted_ids if not is_temp_item(x))
        if iids or eids:
            visits[k] = VisitRecord(item_ids=iids, exhausted_ids=eids)
    assignments = {k: v for k, v in sess.assignments.items() if not is_temp_item(k)}
    legs_done = {nid: cnt for nid, cnt in sess.legs_done.items() if nid >= 0}
    paused_nodes = tuple(nid for nid in sess.paused_nodes if nid >= 0)
    dismissed = {nid: fp for nid, fp in sess.dismissed.items() if nid >= 0}
    return session_to_dict(
        PlannerSession(
            order=order,
            visits=visits,
            assignments=assignments,
            pinned_places=sess.pinned_places,
            legs_done=legs_done,
            paused_nodes=paused_nodes,
            dismissed=dismissed,
        )
    )


# ---- Tag resolution & implication closure ----------------------------------


def resolve_tag(tag: str, config: PlannerConfig) -> str:
    """Resolve tag through alias equivalence classes (cycle-safe)."""
    cur = tag.lower()
    seen: set[str] = set()
    while cur in config.aliases and cur not in seen:
        seen.add(cur)
        cur = config.aliases[cur]
    return cur


def _passes_prefix(tag: str, prefix: str) -> bool:
    if not prefix:
        return True
    return tag.startswith(prefix) and len(tag) > len(prefix)


def expand_context_tags(tags: tuple[str, ...] | list[str], config: PlannerConfig) -> set[str]:
    """Compute upward closure of a context's tags under aliases + implies DAG (cycle-safe)."""
    out: set[str] = set()
    queue: list[str] = []
    for raw in tags:
        r = resolve_tag(raw, config)
        if r not in out:
            out.add(r)
            queue.append(r)
    while queue:
        cur = queue.pop()
        for parent in config.implies.get(cur, ()):
            rp = resolve_tag(parent, config)
            if rp not in out:
                out.add(rp)
                queue.append(rp)
    if config.tag_prefix:
        return {t for t in out if _passes_prefix(t, config.tag_prefix)}
    return out


# ---- Fingerprints & water-filling previews ---------------------------------


def item_fingerprint(
    *,
    name: str,
    notes: str,
    parent_name: str,
    manual_tags: list[str],
    type_id: int,
    done: bool,
) -> str:
    payload = {
        "done": bool(done),
        "name": name,
        "notes": notes,
        "parent_name": parent_name,
        "tags": sorted(set(manual_tags)),
        "type_id": int(type_id),
    }
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def share_cap(widths: list[int], budget: int) -> float:
    """Max-min fairness (water-filling) cap over a width budget."""
    if not widths:
        return float("inf")
    s = sorted(widths)
    rem = float(budget)
    n = len(s)
    for i, w in enumerate(s):
        share = rem / (n - i)
        if w > share:
            return share
        rem -= w
    return float("inf")


def truncate_to_chars(text: str, cap: int) -> str:
    if len(text) <= cap:
        return text
    if cap <= 1:
        return text[:1] if cap == 1 else ""
    words = text.split(" ")
    best = ""
    for k in range(1, len(words)):
        cand = " ".join(words[:k]).rstrip(" ,;:.-–—(")
        if cand and len(cand) + 1 <= cap:
            best = cand
        else:
            break
    if best:
        return best + "…"
    return text[: max(1, cap - 1)].rstrip() + "…"


def fit_preview_texts(texts: list[str], budget: int = 60, min_width: int = 8) -> list[str]:
    """Water-filling preview truncation across sibling item names."""
    if not texts:
        return []
    widths = [len(t) for t in texts]
    if sum(widths) <= budget:
        return list(texts)
    cap = max(int(math.floor(share_cap(widths, budget))), min_width)
    return [truncate_to_chars(t, cap) for t in texts]


def _clean_display_name(name: str) -> str:
    """Strip inline hashtags for compact preview display."""
    from treenode.core.tags import strip_inline_tags

    return strip_inline_tags(name)


def build_groups(
    items: tuple[PlannerItem, ...] | list[PlannerItem],
    parent_names: dict[int, str],
    *,
    group_inherited: bool = True,
    max_preview_items: int = 3,
    preview_budget: int = 60,
) -> list[PlannerGroup]:
    """Group items inheriting from the same parent into one summary group."""
    groups_map: dict[str, list[PlannerItem]] = {}
    group_parent: dict[str, int | None] = {}
    for it in items:
        if group_inherited and it.inherited_from is not None and it.leg is None:
            gk = f"parent:{it.inherited_from}"
            pid: int | None = it.inherited_from
        else:
            gk = f"item:{it.item_key}"
            pid = it.parent_id
        if gk not in groups_map:
            groups_map[gk] = []
            group_parent[gk] = pid
        groups_map[gk].append(it)

    out: list[PlannerGroup] = []
    for gk, rows in groups_map.items():
        pid = group_parent[gk]
        pname = parent_names.get(pid) if pid is not None else None
        head_rows = rows[: max(1, max_preview_items)]
        cleaned = [_clean_display_name(r.display_name) or r.display_name for r in head_rows]
        fitted = fit_preview_texts(cleaned, budget=preview_budget)
        preview = " · ".join(fitted)
        if len(rows) > len(head_rows):
            preview += f" · +{len(rows) - len(head_rows)} more"
        out.append(
            PlannerGroup(
                group_key=gk,
                parent_id=pid,
                parent_name=pname,
                items=tuple(rows),
                preview=preview,
            )
        )
    return out


# ---- Stop selection --------------------------------------------------------


def _stop_sort_key(stop: CandidateStop) -> tuple[float, int, str, int]:
    return (stop.cost, stop.position, stop.name.casefold(), stop.context_id)


def _better_greedy(
    cov_a: int,
    stop_a: CandidateStop,
    cov_b: int,
    stop_b: CandidateStop,
) -> bool:
    """True iff stop_a beats stop_b in Weighted Greedy Set Cover.

    Compares cov_a / cost_a vs cov_b / cost_b via cross-multiplication
    (cov_a * cost_b vs cov_b * cost_a) to avoid division rounding drift.
    """
    lhs = cov_a * stop_b.cost
    rhs = cov_b * stop_a.cost
    if lhs != rhs:
        return lhs > rhs
    if cov_a != cov_b:
        return cov_a > cov_b
    return _stop_sort_key(stop_a) < _stop_sort_key(stop_b)


def suggest_stops(
    candidates: list[CandidateStop],
    errands: list[PlannerItem],
    *,
    all_matches: bool = False,
) -> tuple[list[CandidateStop], list[CandidateStop], list[PlannerItem]]:
    """Keep all eligible groups or optimise with weighted set cover and disjoint assignment.

    Returns ``(suggested, alternatives, uncovered)``.
    """
    if all_matches:
        covered = {it.item_key for c in candidates for it in c.items}
        return candidates, [], [it for it in errands if it.item_key not in covered]

    errand_keys = {it.item_key for it in errands}
    ordered = sorted(candidates, key=_stop_sort_key)
    item_sets: dict[str, set[str]] = {
        c.key: {it.item_key for it in c.items if it.item_key in errand_keys} for c in ordered
    }
    reachable: set[str] = set()
    for s in item_sets.values():
        reachable.update(s)

    uncovered_items = [it for it in errands if it.item_key not in reachable]
    remaining = set(reachable)
    chosen: list[CandidateStop] = []
    chosen_keys: set[str] = set()

    while remaining:
        best: CandidateStop | None = None
        best_cov = 0
        for c in ordered:
            if c.key in chosen_keys:
                continue
            cov = len(item_sets[c.key] & remaining)
            if cov <= 0:
                continue
            if best is None or _better_greedy(cov, c, best_cov, best):
                best = c
                best_cov = cov
        if best is None:
            break
        chosen.append(best)
        chosen_keys.add(best.key)
        remaining -= item_sets[best.key]

    # Reverse redundancy pruning (inclusion-minimal set cover)
    retained = list(chosen)
    for j in range(len(retained) - 1, -1, -1):
        others_union: set[str] = set()
        for k, st in enumerate(retained):
            if k != j:
                others_union.update(item_sets[st.key])
        if item_sets[retained[j].key].issubset(others_union):
            retained.pop(j)

    retained.sort(key=_stop_sort_key)
    retained_keys = {st.key for st in retained}

    # Disjoint first-fit assignment in display order
    assigned: set[str] = set()
    suggested: list[CandidateStop] = []
    for st in retained:
        own: list[PlannerItem] = []
        seen_in_stop: set[str] = set()
        for it in st.items:
            if it.item_key in errand_keys and it.item_key not in assigned and it.item_key not in seen_in_stop:
                own.append(it)
                seen_in_stop.add(it.item_key)
                assigned.add(it.item_key)
        suggested.append(
            CandidateStop(
                key=st.key,
                name=st.name,
                context_id=st.context_id,
                cost=st.cost,
                position=st.position,
                pinned=st.pinned,
                items=tuple(own),
            )
        )

    alternatives = [c for c in ordered if c.key not in retained_keys]
    return suggested, alternatives, uncovered_items


# ---- Ordered step chains (`->`) --------------------------------------------


def _move_tag_groups(
    name: str,
    config: PlannerConfig,
    recognised: set[str],
) -> list[list[str]] | None:
    parts = _ARROW_RE.split(name)
    if len(parts) < 2:
        return None
    groups: list[list[str]] = []
    for part in parts:
        g: list[str] = []
        seen: set[str] = set()
        for raw in parse_tags(part):
            r = resolve_tag(raw, config)
            if _passes_prefix(r, config.tag_prefix) and r in recognised and r not in seen:
                seen.add(r)
                g.append(r)
        if g:
            groups.append(g)
    return groups if len(groups) >= 2 else None


def _base_key(stop: PlannedStop) -> str:
    return stop.repeat_of or stop.key


def _order_move_legs(
    stops: list[PlannedStop],
    candidates: list[CandidateStop],
    saved_order: tuple[str, ...],
) -> list[PlannedStop]:
    """Repair stop ordering so every ``->`` chain satisfies stop(leg k-1) <= stop(leg k).

    Unrolls cycles (e.g. ``#a -> #b -> #a``) by inserting repeat visits ``<key>~visitN``.
    """
    mut: list[dict[str, Any]] = [
        {"stop": st, "items": list(st.items)} for st in stops
    ]
    covers: dict[str, set[str]] = {}
    for cand in candidates:
        for it in cand.items:
            if it.leg is not None:
                covers.setdefault(it.item_key, set()).add(cand.key)

    # The same step can appear at several stops. Track each occurrence by its entry.
    legs_by_source: dict[int, list[tuple[PlannerItem, dict[str, Any]]]] = {}
    for entry in mut:
        for it in entry["items"]:
            if it.leg is not None:
                legs_by_source.setdefault(it.leg.source_id, []).append((it, entry))

    saved_pos = {k: i for i, k in enumerate(saved_order)}
    touched: set[int] = set()  # id(entry)

    for source_id in sorted(legs_by_source):
        legs = sorted(legs_by_source[source_id], key=lambda pair: pair[0].leg.index)  # type: ignore[union-attr]
        previous = -1
        for leg, from_entry in legs:
            at = next(i for i, e in enumerate(mut) if e is from_entry)
            if at >= previous:
                previous = at
                continue

            from_stop: PlannedStop = from_entry["stop"]
            from_base = _base_key(from_stop)

            def _fits(e: dict[str, Any]) -> bool:
                st: PlannedStop = e["stop"]
                if _base_key(st) == from_base:
                    return True
                if st.context_id is not None and st.repeat_of is None:
                    return st.key in covers.get(leg.item_key, set())
                return False

            target = next(
                (i for i in range(previous, len(mut)) if _fits(mut[i])),
                -1,
            )
            if target < 0 and len(from_entry["items"]) == 1 and not from_stop.pinned:
                # Only this leg sits on `from_entry`: move the stop itself after `previous`.
                moved = mut.pop(at)
                # Since at < previous, popping at shifts previous down by 1;
                # inserting at `previous` places it right after the old `previous`!
                mut.insert(previous, moved)
                continue

            if target < 0:
                visit_num = 1 + sum(1 for e in mut if _base_key(e["stop"]) == from_base)
                rkey = f"{from_base}~visit{visit_num}"
                repeat_stop = PlannedStop(
                    key=rkey,
                    name=from_stop.name,
                    context_id=from_stop.context_id,
                    cost=from_stop.cost,
                    items=(),
                    return_visit=False,
                    pinned=False,
                    repeat_of=from_base,
                    visit_number=visit_num,
                )
                target = previous + 1
                sp = saved_pos.get(rkey)
                if sp is not None:
                    later = next(
                        (
                            i
                            for i in range(target, len(mut))
                            if saved_pos.get(mut[i]["stop"].key, math.inf) > sp
                        ),
                        -1,
                    )
                    target = len(mut) if later < 0 else later
                mut.insert(target, {"stop": repeat_stop, "items": []})

            # Remove leg from its old entry and append to target
            from_entry["items"].remove(leg)
            touched.add(id(from_entry))
            mut[target]["items"].append(leg)
            previous = target

    out: list[PlannedStop] = []
    for e in mut:
        st: PlannedStop = e["stop"]
        its: list[PlannerItem] = e["items"]
        if its or st.pinned or id(e) not in touched:
            out.append(
                PlannedStop(
                    key=st.key,
                    name=st.name,
                    context_id=st.context_id,
                    cost=st.cost,
                    items=tuple(its),
                    return_visit=st.return_visit,
                    pinned=st.pinned,
                    repeat_of=st.repeat_of,
                    visit_number=st.visit_number,
                )
            )
    return out


# ---- Full Planner Evaluation -----------------------------------------------


def load_planner_profiles(store: Store) -> list[PlannerProfile]:
    rows = store.read("SELECT * FROM planner_profile ORDER BY position, id")
    if not rows:
        return [PlannerProfile(id=1, name="Default", position=0)]
    return [
        PlannerProfile(id=int(r["id"]), name=str(r["name"]), position=int(r["position"]))
        for r in rows
    ]


def load_planner_contexts(store: Store, profile_id: int = 1) -> list[PlannerContext]:
    rows = store.read(
        "SELECT * FROM planner_context WHERE profile_id = ? ORDER BY position, id",
        (int(profile_id),),
    )
    out: list[PlannerContext] = []
    for r in rows:
        try:
            raw_tags = json.loads(r["tags"] or "[]")
        except (TypeError, ValueError):
            raw_tags = []
        out.append(
            PlannerContext(
                id=int(r["id"]),
                profile_id=int(r.get("profile_id", 1)),
                name=str(r["name"]),
                tags=tuple(normalize_context_tags(raw_tags)),
                cost=sanitize_cost(r["cost"]),
                position=int(r["position"]),
                pinned=bool(r["pinned"]),
            )
        )
    return out


def load_planner_config(store: Store, profile_id: int = 1) -> PlannerConfig:
    row = store.get("planner_state", planner_state_key("config", profile_id))
    if row is None and int(profile_id) == 1:
        row = store.get("planner_state", "config")
    if row is None:
        return PlannerConfig()
    try:
        data = json.loads(row["value_json"])
    except (TypeError, ValueError):
        return PlannerConfig()
    return normalize_config(data)


def load_planner_session(store: Store, profile_id: int = 1) -> PlannerSession:
    row = store.get("planner_state", planner_state_key("session", profile_id))
    if row is None and int(profile_id) == 1:
        row = store.get("planner_state", "session")
    if row is None:
        return PlannerSession()
    try:
        data = json.loads(row["value_json"])
    except (TypeError, ValueError):
        return PlannerSession()
    return normalize_session(data)


def evaluate_planner(store: Store, profile_id: int = 1) -> PlannerResult:
    """Evaluate the full Context / Batch Planner over ``store`` for ``profile_id``."""
    contexts = load_planner_contexts(store, profile_id)
    config = load_planner_config(store, profile_id)
    session = load_planner_session(store, profile_id)

    # 1. Context tag support (upward closure under aliases + implies) & recognised set K
    ctx_support: dict[int, set[str]] = {
        c.id: expand_context_tags(c.tags, config) for c in contexts
    }
    k_d: set[str] = set()
    for sup in ctx_support.values():
        k_d.update(sup)
    flex_set: set[str] = set()
    for ft in config.flexible_tags:
        rt = resolve_tag(ft, config)
        if _passes_prefix(rt, config.tag_prefix):
            flex_set.add(rt)
    recognised = k_d | flex_set
    muted_set = {resolve_tag(t, config) for t in config.muted_tags}

    # 2. Scope query (Fix #4: treenode query restricts candidate node pool)
    scope_error: str | None = None
    walk_order = list(store.index.walk())
    if config.scope_query:
        try:
            qids = set(run_query(store, config.scope_query))
            candidate_ids = [nid for nid in walk_order if nid in qids]
        except QueryError as e:
            scope_error = str(e)
            candidate_ids = []
    else:
        candidate_ids = walk_order

    # Pre-read node rows, manual tags, type default tags, checkbox states
    nodes_by_id: dict[int, dict[str, Any]] = {
        r["id"]: r for r in store.read("SELECT * FROM node WHERE deleted_at IS NULL")
    }
    manual_tags_by_node: dict[int, list[str]] = {}
    parsed_tags_by_node: dict[int, list[str]] = {}
    for r in store.read("SELECT node_id, tag, source FROM node_tag"):
        if r["source"] == "manual":
            manual_tags_by_node.setdefault(r["node_id"], []).append(r["tag"])
        else:
            parsed_tags_by_node.setdefault(r["node_id"], []).append(r["tag"])
    type_tag_cache: dict[int, set[str]] = {}
    cb_cache: dict[int, list] = {}
    done_cache: dict[int, bool] = {}

    def _is_done(nid: int) -> bool:
        if nid not in done_cache:
            cbs = ops.checkbox_states(store, nid, cb_cache)
            done_cache[nid] = bool(cbs) and bool(cbs[-1][1])
        return done_cache[nid]

    def _raw_node_tags(nid: int) -> list[str]:
        row = nodes_by_id.get(nid)
        if row is None:
            return []
        tid = row["type_id"]
        if tid not in type_tag_cache:
            type_tag_cache[tid] = default_tags(store, tid)
        seen: dict[str, None] = {}
        # Deterministic order: inline tags in name order, then sorted manual, then sorted type defaults
        for t in parse_tags(row["name"]):
            seen.setdefault(t, None)
        for t in sorted(manual_tags_by_node.get(nid, [])):
            seen.setdefault(t, None)
        for t in sorted(type_tag_cache[tid]):
            seen.setdefault(t, None)
        return list(seen)

    def _recognised_resolved(raw_tags: list[str]) -> list[str]:
        out: list[str] = []
        seen: set[str] = set()
        for t in raw_tags:
            r = resolve_tag(t, config)
            if _passes_prefix(r, config.tag_prefix) and r in recognised and r not in seen:
                seen.add(r)
                out.append(r)
        return out

    paused_node_set = set(session.paused_nodes)

    active_items: list[PlannerItem] = []
    paused_items: list[PlannerItem] = []
    dismissed_items: list[PlannerItem] = []
    completed_items: list[PlannerItem] = []

    for nid in candidate_ids:
        row = nodes_by_id.get(nid)
        if row is None:
            continue
        own_raw = _raw_node_tags(nid)
        own_resolved_all = list(dict.fromkeys(resolve_tag(t, config) for t in own_raw))
        own_rec = _recognised_resolved(own_raw)

        inherited_from: int | None = None
        eff_rec = own_rec
        eff_all = list(own_resolved_all)

        # Lexical scoping / shadowing: inherit from nearest uncompleted ancestor with recognised tags
        if not own_rec and config.inherit_tags:
            for anc in store.index.ancestors(nid):
                if _is_done(anc):
                    # A completed ancestor hides its inherited tasks
                    eff_rec = []
                    break
                anc_raw = _raw_node_tags(anc)
                anc_rec = _recognised_resolved(anc_raw)
                if anc_rec:
                    eff_rec = anc_rec
                    inherited_from = anc
                    for t in anc_raw:
                        rt = resolve_tag(t, config)
                        if rt not in eff_all:
                            eff_all.append(rt)
                    break

        if not eff_rec:
            continue

        parent_id = row["parent_id"]
        parent_name = nodes_by_id[parent_id]["name"] if parent_id in nodes_by_id else ""
        done = _is_done(nid)
        fp = item_fingerprint(
            name=row["name"],
            notes=row["notes"] or "",
            parent_name=parent_name,
            manual_tags=manual_tags_by_node.get(nid, []),
            type_id=row["type_id"],
            done=done,
        )

        # Check ordered step chain (`->`) only when node has own recognised tags (not inherited)
        move_groups = _move_tag_groups(row["name"], config, recognised) if inherited_from is None else None
        first_flex = next((t for t in eff_rec if t in flex_set), None)
        base_item = PlannerItem(
            item_key=f"node:{nid}",
            node_id=nid,
            name=row["name"],
            display_name=row["name"],
            parent_id=parent_id,
            inherited_from=inherited_from,
            tags=tuple(eff_rec),
            all_tags=tuple(eff_all),
            flexible_tag=first_flex,
            done=done,
            fingerprint=fp,
            leg=None,
        )

        # Content-addressed tombstone: dismissed iff hash still matches (or done while dismissed)
        saved_fp = session.dismissed.get(nid)
        if saved_fp is not None and (done or saved_fp == fp):
            dismissed_items.append(base_item)
            continue

        if done:
            completed_items.append(base_item)
            continue

        # Two-dimensional pause blacklist (item OR any effective tag muted)
        if nid in paused_node_set or any(t in muted_set for t in eff_all):
            paused_items.append(base_item)
            continue

        if move_groups is not None:
            count = len(move_groups)
            done_legs = max(0, min(session.legs_done.get(nid, 0), count - 1))
            non_place = [t for t in eff_all if t not in recognised]
            for idx in range(done_legs, count):
                g_tags = tuple(move_groups[idx])
                leg_flex = next((t for t in g_tags if t in flex_set), None)
                active_items.append(
                    PlannerItem(
                        item_key=f"node:{nid}~leg{idx + 1}",
                        node_id=nid,
                        name=row["name"],
                        display_name=f"({idx + 1}/{count}) {row['name']}",
                        parent_id=parent_id,
                        inherited_from=None,
                        tags=g_tags,
                        all_tags=tuple(dict.fromkeys(list(g_tags) + non_place)),
                        flexible_tag=leg_flex,
                        done=False,
                        fingerprint=fp,
                        leg=LegInfo(
                            source_id=nid,
                            index=idx,
                            count=count,
                            active=(idx == done_legs),
                        ),
                    )
                )
        else:
            active_items.append(base_item)

    # 3. Build bipartite candidate stops (context -> matching active items)
    def _ruled_out(key: str, item_key: str) -> bool:
        v = session.visits.get(key)
        return bool(v and item_key in v.item_ids)

    def _exhausted(key: str, item_key: str) -> bool:
        v = session.visits.get(key)
        return bool(v and item_key in v.exhausted_ids)

    raw_candidates: list[CandidateStop] = []
    match_all = config.match_mode == "all"
    for c in contexts:
        sup = ctx_support[c.id]
        if match_all:
            matched = tuple(it for it in active_items if it.tags and all(t in sup for t in it.tags))
        else:
            matched = tuple(it for it in active_items if any(t in sup for t in it.tags))
        raw_candidates.append(
            CandidateStop(
                key=f"ctx:{c.id}",
                name=c.name,
                context_id=c.id,
                cost=c.cost,
                position=c.position,
                pinned=c.pinned,
                items=matched,
            )
        )

    reachable_any: set[str] = set()
    for c in raw_candidates:
        for it in c.items:
            reachable_any.add(it.item_key)

    # Separate flexible-tag items into assigned / needs_assignment vs context-covered
    assigned_flex = [
        it for it in active_items
        if it.flexible_tag is not None and bool(session.assignments.get(it.item_key, "").strip())
    ]
    assigned_flex_keys = {it.item_key for it in assigned_flex}
    needs_assignment = [
        it for it in active_items
        if it.flexible_tag is not None
        and it.item_key not in assigned_flex_keys
        and it.item_key not in reachable_any
    ]
    needs_assignment_keys = {it.item_key for it in needs_assignment}
    context_items = [
        it for it in active_items
        if it.item_key not in assigned_flex_keys and it.item_key not in needs_assignment_keys
    ]

    usable = [
        CandidateStop(
            key=c.key,
            name=c.name,
            context_id=c.context_id,
            cost=c.cost,
            position=c.position,
            pinned=c.pinned,
            items=tuple(it for it in c.items if it.item_key not in assigned_flex_keys),
        )
        for c in raw_candidates
    ]

    # 4. Pins take priority, but only claim exclusive matches in optimised mode.
    all_matches = config.display_mode == "all"
    taken: set[str] = set()
    pinned_stops: list[PlannedStop] = []
    pinned_ctx_keys: set[str] = set()
    for c in usable:
        if not c.pinned:
            continue
        pinned_ctx_keys.add(c.key)
        own = tuple(
            it for it in c.items
            if not _ruled_out(c.key, it.item_key)
            and (all_matches or it.item_key not in taken)
            and it.item_key not in needs_assignment_keys
        )
        # A visited pinned context stays only while it has fresh items
        if c.key in session.visits and not own:
            continue
        for it in own:
            taken.add(it.item_key)
        pinned_stops.append(
            PlannedStop(
                key=c.key,
                name=c.name,
                context_id=c.context_id,
                cost=c.cost,
                items=own,
                return_visit=False,
                pinned=True,
            )
        )

    # 5. Tier 1: Fresh matches
    remaining_items = [it for it in context_items if it.item_key not in taken]
    tier1_cands = [
        CandidateStop(
            key=c.key,
            name=c.name,
            context_id=c.context_id,
            cost=c.cost,
            position=c.position,
            pinned=c.pinned,
            items=tuple(
                it for it in c.items
                if (all_matches or it.item_key not in taken) and not _ruled_out(c.key, it.item_key)
            ),
        )
        for c in usable
        if c.key not in pinned_ctx_keys
    ]
    tier1_cands = [c for c in tier1_cands if c.items]
    fresh_suggested, alternatives, fresh_uncovered = suggest_stops(
        tier1_cands, remaining_items, all_matches=all_matches
    )

    # 6. Tier 2: Allow revisits only for items with no fresh match
    fresh_uncovered_keys = {it.item_key for it in fresh_uncovered}
    tier2_cands = [
        CandidateStop(
            key=c.key,
            name=c.name,
            context_id=c.context_id,
            cost=c.cost,
            position=c.position,
            pinned=c.pinned,
            items=tuple(
                it for it in c.items
                if it.item_key in fresh_uncovered_keys
                and _ruled_out(c.key, it.item_key)
                and not _exhausted(c.key, it.item_key)
            ),
        )
        for c in usable
    ]
    tier2_cands = [c for c in tier2_cands if c.items]
    again_suggested, _, final_uncovered = suggest_stops(tier2_cands, fresh_uncovered, all_matches=all_matches)

    planned: list[PlannedStop] = list(pinned_stops) + [
        PlannedStop(
            key=st.key,
            name=st.name,
            context_id=st.context_id,
            cost=st.cost,
            items=st.items,
            return_visit=False,
            pinned=False,
        )
        for st in fresh_suggested
    ]
    for st in again_suggested:
        existing_idx = next((i for i, p in enumerate(planned) if p.key == st.key), -1)
        if existing_idx >= 0:
            ex = planned[existing_idx]
            planned[existing_idx] = PlannedStop(
                key=ex.key,
                name=ex.name,
                context_id=ex.context_id,
                cost=ex.cost,
                items=ex.items + st.items,
                return_visit=ex.return_visit,
                pinned=ex.pinned,
            )
        else:
            planned.append(
                PlannedStop(
                    key=st.key,
                    name=st.name,
                    context_id=st.context_id,
                    cost=st.cost,
                    items=st.items,
                    return_visit=True,
                    pinned=False,
                )
            )

    # 7. Merge assigned flexible-tag items into existing planned / saved contexts by normalized name
    planned_by_norm: dict[str, int] = {}
    for i, st in enumerate(planned):
        norm = normalize_place_name(st.name)
        planned_by_norm.setdefault(norm, i)
    ctx_by_norm: dict[str, PlannerContext] = {}
    for c in contexts:
        ctx_by_norm.setdefault(normalize_place_name(c.name), c)

    pinned_place_norms = {normalize_place_name(p) for p in session.pinned_places}
    ctx_linked: dict[str, dict[str, Any]] = {}
    typed_stops: dict[str, dict[str, Any]] = {}
    typed_unmatched: list[PlannerItem] = []

    for it in assigned_flex:
        raw_name = " ".join(session.assignments[it.item_key].split())
        norm = normalize_place_name(raw_name)
        tkey = "place:" + norm
        if norm in planned_by_norm:
            idx = planned_by_norm[norm]
            ex = planned[idx]
            if _exhausted(ex.key, it.item_key) or (tkey != ex.key and _exhausted(tkey, it.item_key)):
                typed_unmatched.append(it)
                continue
            is_ro = _ruled_out(ex.key, it.item_key) or (tkey != ex.key and _ruled_out(tkey, it.item_key))
            if not any(x.item_key == it.item_key for x in ex.items):
                planned[idx] = PlannedStop(
                    key=ex.key,
                    name=ex.name,
                    context_id=ex.context_id,
                    cost=ex.cost,
                    items=ex.items + (it,),
                    return_visit=(ex.return_visit if is_ro else False),
                    pinned=ex.pinned,
                )
            continue

        if norm in ctx_by_norm:
            mc = ctx_by_norm[norm]
            ckey = f"ctx:{mc.id}"
            if _exhausted(ckey, it.item_key) or _exhausted(tkey, it.item_key):
                typed_unmatched.append(it)
                continue
            is_ro = _ruled_out(ckey, it.item_key) or _ruled_out(tkey, it.item_key)
            entry = ctx_linked.get(norm)
            if entry is None:
                entry = {
                    "key": ckey,
                    "name": mc.name,
                    "context_id": mc.id,
                    "cost": mc.cost,
                    "items": [],
                    "return_visit": True,
                    "pinned": mc.pinned or (norm in pinned_place_norms),
                }
                ctx_linked[norm] = entry
            entry["items"].append(it)
            entry["return_visit"] = entry["return_visit"] and is_ro
            continue

        if _exhausted(tkey, it.item_key):
            typed_unmatched.append(it)
            continue
        is_ro = _ruled_out(tkey, it.item_key)
        entry = typed_stops.get(tkey)
        if entry is None:
            entry = {
                "key": tkey,
                "name": raw_name,
                "context_id": None,
                "cost": 1.0,
                "items": [],
                "return_visit": True,
                "pinned": norm in pinned_place_norms,
            }
            typed_stops[tkey] = entry
        entry["items"].append(it)
        entry["return_visit"] = entry["return_visit"] and is_ro

    # Add empty pinned ad-hoc places (unless visited)
    for pp in session.pinned_places:
        norm = normalize_place_name(pp)
        tkey = "place:" + norm
        if tkey in session.visits:
            continue
        if norm in planned_by_norm or norm in ctx_linked or tkey in typed_stops:
            continue
        typed_stops[tkey] = {
            "key": tkey,
            "name": pp,
            "context_id": None,
            "cost": 1.0,
            "items": [],
            "return_visit": False,
            "pinned": True,
        }

    extra = list(ctx_linked.values()) + list(typed_stops.values())
    extra.sort(key=lambda e: (e["name"].casefold(), e["key"]))
    for e in extra:
        planned.append(
            PlannedStop(
                key=e["key"],
                name=e["name"],
                context_id=e["context_id"],
                cost=e["cost"],
                items=tuple(e["items"]),
                return_visit=e["return_visit"],
                pinned=e["pinned"],
            )
        )

    # 8. Apply user-dragged stop order (new stops append at end)
    pos_map = {k: i for i, k in enumerate(session.order)}
    indexed = list(enumerate(planned))
    indexed.sort(key=lambda pair: (pos_map.get(pair[1].key, math.inf), pair[0]))
    ordered_stops = [st for _, st in indexed]

    # 9. Enforce `->` ordered step chain constraints (with cycle unrolling into repeat visits)
    # Only optimised stops may transfer a step to a different matching context.
    final_stops = _order_move_legs(ordered_stops, [] if all_matches else usable, session.order)

    # Compute distinct source node coverage (a `->` node counts as covered iff ALL remaining legs are planned)
    planned_item_keys: set[str] = set()
    for st in final_stops:
        for it in st.items:
            planned_item_keys.add(it.item_key)
    by_source: dict[int, list[str]] = {}
    for it in active_items:
        by_source.setdefault(it.node_id, []).append(it.item_key)
    covered_sources = sum(
        1 for keys in by_source.values() if all(k in planned_item_keys for k in keys)
    )

    return PlannerResult(
        stops=tuple(final_stops),
        needs_assignment=tuple(needs_assignment),
        unmatched=tuple(final_uncovered + typed_unmatched),
        alternatives=tuple(alternatives),
        paused=tuple(paused_items),
        dismissed=tuple(dismissed_items),
        completed=tuple(completed_items),
        recognised_tags=tuple(sorted(recognised)),
        total_active=len(by_source),
        covered_count=covered_sources,
        scope_error=scope_error,
    )
