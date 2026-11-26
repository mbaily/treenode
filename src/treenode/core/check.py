"""Integrity check and repair (SPEC §17)."""

from dataclasses import dataclass, field

from treenode.core import fields as F
from treenode.core import ops
from treenode.core import typesys as T
from treenode.core import wikilinks
from treenode.core.store import Store, Tx
from treenode.core.tags import parse_tags


@dataclass(slots=True)
class Issue:
    kind: str
    message: str
    ids: list[int] = field(default_factory=list)
    repairable: bool = True


def check(store: Store) -> list[Issue]:
    return _run(store, None)


def repair(store: Store) -> list[Issue]:
    """Fix every repairable issue in one undo group; returns what was found."""
    with store.action("Repair database") as tx:
        issues = _run(store, tx)
    store.index.rebuild()
    return issues


def _run(store: Store, tx: Tx | None) -> list[Issue]:
    issues: list[Issue] = []
    db = tx or store
    nodes = {r["id"]: r for r in db.read(
        "SELECT id, parent_id, position, type_id, deleted_at, branch_id FROM node")}
    types = {r["id"]: r for r in db.read("SELECT id, parent_id, position FROM type")}

    def add(kind: str, msg: str, ids: list[int], repairable: bool = True) -> None:
        issues.append(Issue(kind, msg, ids, repairable))

    # ---- structure: orphans & cycles (nodes and types) -----------------------
    for table, rows in (("node", nodes), ("type", types)):
        orphans = [i for i, r in rows.items()
                   if r["parent_id"] is not None and r["parent_id"] not in rows]
        if orphans:
            add(f"{table}_orphan", f"{len(orphans)} {table}(s) with missing parent", orphans)
            if tx:
                for i in orphans:
                    tx.update(table, i, {"parent_id": None if table == "node" else 1,
                                         "position": 10**9})
                    rows[i]["parent_id"] = None if table == "node" else 1
        cyc = _cycles(rows)
        if cyc:
            add(f"{table}_cycle", f"{len(cyc)} {table}(s) in a parent cycle", cyc)
            if tx:
                for i in cyc:  # break each cycle by lifting one member
                    if i in _cycles(rows):
                        tx.update(table, i, {"parent_id": None if table == "node" else 1,
                                             "position": 10**9})
                        rows[i]["parent_id"] = None if table == "node" else 1

    # ---- trashed roots must be detached -----------------------------------------
    bad_trash = [i for i, r in nodes.items()
                 if r["deleted_at"] is not None and r["parent_id"] is not None]
    if bad_trash:
        add("trash_attached", f"{len(bad_trash)} trashed node(s) still attached", bad_trash)
        if tx:
            for i in bad_trash:
                tx.update("node", i, {"parent_id": None, "position": -1})

    # ---- sibling positions --------------------------------------------------------
    for table in ("node", "type"):
        extra = " AND deleted_at IS NULL AND branch_id IS NULL" if table == "node" else ""
        groups: dict[int | None, list[dict]] = {}
        for r in db.read(f"SELECT id, parent_id, position FROM {table} "
                         f"WHERE position >= 0{extra} ORDER BY position, id"):
            groups.setdefault(r["parent_id"], []).append(r)
        bad = [p for p, kids in groups.items()
               if [k["position"] for k in kids] != list(range(len(kids)))]
        if bad:
            add(f"{table}_positions", f"{len(bad)} {table} sibling list(s) with gaps/duplicates",
                [p for p in bad if p is not None])
            if tx:
                for p in bad:
                    for i, k in enumerate(groups[p]):
                        tx.update(table, k["id"], {"position": i})

    # ---- fields -------------------------------------------------------------------
    defs = {r["id"]: r for r in db.read("SELECT * FROM field_def")}
    dead_defs = [i for i, d in defs.items()
                 if (d["owner_kind"] == "node" and d["owner_id"] not in nodes)
                 or (d["owner_kind"] == "type" and d["owner_id"] not in types)
                 or (d["overrides_def_id"] is not None and d["overrides_def_id"] not in defs)]
    if dead_defs:
        add("field_def_orphan", f"{len(dead_defs)} field definition(s) with missing owner",
            dead_defs)

    stray: set[int] = set()
    chain_cache: dict[int, set[int]] = {}
    for v in db.read("SELECT node_id, field_def_id FROM field_value"):
        d = defs.get(v["field_def_id"])
        nid = v["node_id"]
        if nid not in nodes or d is None or v["field_def_id"] in dead_defs:
            stray.add(nid)
            continue
        if d["owner_kind"] == "node":
            if d["owner_id"] != nid:
                stray.add(nid)
            continue
        tid = nodes[nid]["type_id"]
        if tid not in chain_cache:
            chain_cache[tid] = {x.id for x in T.effective_type_fields(db, tid)}
        if v["field_def_id"] not in chain_cache[tid]:
            stray.add(nid)
    if stray:
        add("field_value_stray", f"{len(stray)} node(s) with values for fields they don't have",
            sorted(stray))
        if tx:
            for nid in sorted(stray):
                if nid not in nodes:
                    for v in tx.read("SELECT * FROM field_value WHERE node_id = ?", (nid,)):
                        tx.delete("field_value", v)
                    continue
                for v in tx.read("SELECT fv.* FROM field_value fv LEFT JOIN field_def fd "
                                 "ON fd.id = fv.field_def_id WHERE fv.node_id = ? AND "
                                 "(fd.id IS NULL OR (fd.owner_kind = 'node' AND fd.owner_id != ?))",
                                 (nid, nid)):
                    tx.delete("field_value", v)
                ops._reconcile_fields(tx, nid, defaults_for=set())
    if dead_defs and tx:
        for i in dead_defs:
            for v in tx.read("SELECT * FROM field_value WHERE field_def_id = ?", (i,)):
                tx.delete("field_value", v)
            if tx.get("field_def", i) is not None:
                tx.delete("field_def", i)

    def _valid_link_target(raw: str) -> bool:
        try:
            return int(raw) in nodes
        except (TypeError, ValueError):
            return False

    links = [v for v in db.read(
        "SELECT fv.* FROM field_value fv JOIN field_def fd ON fd.id = fv.field_def_id "
        "WHERE fd.kind = 'node_link'") if not _valid_link_target(v["value_text"])]
    if links:
        add("broken_link", f"{len(links)} link field(s) pointing at missing nodes",
            sorted({v["node_id"] for v in links}))
        if tx:
            for v in links:
                tx.delete("field_value", v)

    req_types = {t.id for t in T.all_types(db)
                 if any(d.required for d in T.effective_type_fields(db, t.id))}
    has_req_adhoc = {r["owner_id"] for r in db.read(
        "SELECT owner_id FROM field_def WHERE owner_kind = 'node' AND required = 1")}
    cache: dict = {}
    missing = [i for i in store.index.walk()
               if (store.index.get(i).type_id in req_types or i in has_req_adhoc)
               and ops.missing_required(db, i, cache)]
    if missing:
        add("missing_required", f"{len(missing)} node(s) missing required field values",
            missing, repairable=False)

    # ---- tag cache ------------------------------------------------------------------
    stale = []
    parsed: dict[int, set[str]] = {}
    for r in db.read("SELECT node_id, tag FROM node_tag WHERE source = 'parsed'"):
        parsed.setdefault(r["node_id"], set()).add(r["tag"])
    texts: dict[int, list[str]] = {}
    for r in db.read("SELECT id, name, notes FROM node"):
        texts[r["id"]] = [r["name"], r["notes"]]
    kinds = [k.value for k in F.TAG_PARSED_KINDS]
    for r in db.read("SELECT fv.node_id, fv.value_text FROM field_value fv JOIN field_def fd "
                     f"ON fd.id = fv.field_def_id WHERE fd.kind IN ({','.join('?' * len(kinds))})",
                     kinds):
        texts.setdefault(r["node_id"], []).append(r["value_text"])
    for nid, ts in texts.items():
        want = {t for text in ts for t in parse_tags(text)}
        if want != parsed.get(nid, set()):
            stale.append(nid)
    if stale:
        add("tag_cache", f"{len(stale)} node(s) with out-of-date hashtags", stale)
        if tx:
            for nid in stale:
                ops._recompute_parsed_tags(tx, nid)

    # ---- wiki links -----------------------------------------------------------------
    broken_wiki = wikilinks.find_broken_wikilinks(store, db=db)
    if broken_wiki:
        src_ids = sorted({nid for nid, _ in broken_wiki})
        add("broken_wikilink",
            f"{len(broken_wiki)} broken wiki link(s) in {len(src_ids)} node(s)",
            src_ids, repairable=False)

    # ---- branches -------------------------------------------------------------------
    bad_branches = [
        r["node_id"] for r in db.read(
            "SELECT node_id FROM node_branch "
            "WHERE (is_active = 0 AND stash_node_id IS NULL) "
            "   OR (is_active = 1 AND stash_node_id IS NOT NULL)"
        )
    ]
    if bad_branches:
        add("branch_state", f"{len(bad_branches)} branch(es) with inconsistent active/stash state",
            sorted(set(bad_branches)), repairable=False)

    branch_mismatch = [
        i for i, r in nodes.items()
        if r["parent_id"] is not None and r["parent_id"] in nodes
        and nodes[r["parent_id"]]["branch_id"] != r["branch_id"]
    ]
    if branch_mismatch:
        add("branch_parent_mismatch",
            f"{len(branch_mismatch)} node(s) whose branch_id differs from their parent",
            sorted(branch_mismatch), repairable=False)

    return issues


def _cycles(rows: dict[int, dict]) -> list[int]:
    """Ids that are part of (or lead into) a parent cycle."""
    state: dict[int, int] = {}  # 1 = visiting, 2 = ok, 3 = cyclic
    out = []
    for start in rows:
        path = []
        i: int | None = start
        while i is not None and i in rows and state.get(i) is None:
            state[i] = 1
            path.append(i)
            i = rows[i]["parent_id"]
        cyclic = i is not None and state.get(i) in (1, 3)
        for p in path:
            state[p] = 3 if cyclic else 2
            if cyclic:
                out.append(p)
    return out
