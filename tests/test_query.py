from datetime import UTC, datetime

import pytest

from treenode.core import ops
from treenode.core.query import (
    AndExpr,
    NotExpr,
    OrExpr,
    QueryError,
    RelExpr,
    SortSpec,
    Term,
    combine_tag_query,
    parse_query,
    run_query,
    tokenize,
)


@pytest.fixture
def tree(store):
    inv = ops.create_type(store, "Invoice")
    sub = ops.create_type(store, "Big Invoice", inv)
    ops.set_type_default_tags(store, inv, ["money"])
    amt = ops.add_field_def(store, "type", inv, "amount", "currency")
    due = ops.add_field_def(store, "type", inv, "due", "date")
    ids = {}
    ids["proj"] = ops.create_node(store, "Projects")
    ids["acme"] = ops.create_node(store, "Acme Corp #client", ids["proj"])
    ids["i1"] = ops.create_node(store, "Invoice 1", ids["acme"], type_id=inv, notes="paid #done")
    ids["i2"] = ops.create_node(store, "Invoice 2", ids["acme"], type_id=sub)
    ids["other"] = ops.create_node(store, "Other #urgent")
    ops.set_field_value(store, ids["i1"], amt, "100 AUD")
    ops.set_field_value(store, ids["i2"], amt, "250 USD")
    ops.set_field_value(store, ids["i1"], due, "2026-12-01")
    ops.add_manual_tags(store, [ids["proj"]], ["work/admin"])
    return ids


def q(store, text, **kw):
    return run_query(store, text, **kw)


def test_tokenize():
    assert tokenize('a  "b c" under:"x y" -"#q"') == ["a", "b c", "under:x y", "-#q"]
    assert tokenize('(#a OR #b) parent:(type:Task)') == [
        "(", "#a", "OR", "#b", ")", "parent:", "(", "type:Task", ")"
    ]
    with pytest.raises(QueryError):
        tokenize('"open')


def test_parse_ast_and_precedence():
    p = parse_query('-#Done price>=10 type:"Big Invoice" foo sort:-price')
    assert isinstance(p.expr, AndExpr)
    assert len(p.expr.items) == 4
    assert isinstance(p.expr.items[0], NotExpr) and p.expr.items[0].expr == Term("tag", "done")
    assert p.expr.items[1] == Term("cmp", "10", field="price", op=">=")
    assert p.expr.items[2] == Term("type", "Big Invoice")
    assert p.expr.items[3] == Term("name", "foo")
    assert p.sorts == (SortSpec("price", True),)

    # Precedence: NOT/- > AND > OR
    p2 = parse_query("#a OR #b -#c")
    assert isinstance(p2.expr, OrExpr)
    assert p2.expr.items[0] == Term("tag", "a")
    assert isinstance(p2.expr.items[1], AndExpr)
    assert p2.expr.items[1].items[0] == Term("tag", "b")
    assert isinstance(p2.expr.items[1].items[1], NotExpr)

    # Lowercase or/and/not are plain name terms
    p3 = parse_query("bread or butter not jam")
    assert isinstance(p3.expr, AndExpr)
    assert all(isinstance(x, Term) and x.kind == "name" for x in p3.expr.items)

    # Quoted uppercase OR is a plain name term
    p4 = parse_query('"OR"')
    assert p4.expr == Term("name", "OR")

    # Relational subquery
    p5 = parse_query("parent:(#work OR #home)")
    assert isinstance(p5.expr, RelExpr) and p5.expr.rel == "parent"
    assert isinstance(p5.expr.sub, OrExpr)


@pytest.mark.parametrize("bad", [
    '"unterminated',
    "(",
    ")",
    "()",
    "(#a",
    "#a)",
    "OR #a",
    "#a OR",
    "AND #a",
    "#a AND",
    "NOT",
    "NOT OR #a",
    "(#a OR)",
    "parent:()",
    "parent:",
    "sort:",
    "sort:-",
    "-sort:name",
    "NOT sort:name",
    "(#a OR sort:name)",
    "parent:(sort:name)",
    "is:bogus",
    "defined:",
    "has:",
    "#1",
])
def test_parse_errors(bad):
    with pytest.raises(QueryError):
        parse_query(bad)


def test_tags_and_wildcards(store, tree):
    assert q(store, "#client") == [tree["acme"]]
    assert q(store, "#money") == [tree["i1"], tree["i2"]]
    assert q(store, "#work/*") == [tree["proj"]]
    assert q(store, "#work") == []
    assert q(store, "#money -#done") == [tree["i2"]]

    # Any tag: #*, is:tagged, has:tag, has:tags
    all_tagged = [tree["proj"], tree["acme"], tree["i1"], tree["i2"], tree["other"]]
    assert q(store, "#*") == all_tagged
    assert q(store, "is:tagged") == all_tagged
    assert q(store, "has:tag") == all_tagged
    assert q(store, "has:tags") == all_tagged
    untagged = ops.create_node(store, "Plain")
    assert q(store, "-#*") == [untagged]
    assert q(store, "-is:tagged") == [untagged]
    assert q(store, "NOT has:tag") == [untagged]

    # Glob matching
    assert q(store, "#*adm*") == [tree["proj"]]
    assert q(store, "#*rg*") == [tree["other"]]
    assert q(store, "#don?") == [tree["i1"]]


def test_boolean_logic_and_grouping(store, tree):
    assert q(store, "#client OR #urgent") == [tree["acme"], tree["other"]]
    assert q(store, "(#client OR #urgent) -name:Acme") == [tree["other"]]
    assert q(store, "-(#money OR #urgent)") == [tree["proj"], tree["acme"]]
    assert q(store, "NOT (#money OR #urgent)") == [tree["proj"], tree["acme"]]
    assert q(store, "#money AND -#done") == [tree["i2"]]

    # Lowercase or/and/not match node names
    n = ops.create_node(store, "Buy milk or eggs")
    assert q(store, "milk or eggs") == [n]
    assert q(store, '"OR"') == [tree["acme"], n]  # case-insensitive name match ("Acme Corp" + "or")


def test_checkbox_unset_and_defined_vs_has(store):
    task_t = ops.create_type(store, "Task")
    folder_t = ops.create_type(store, "Folder")
    f_done = ops.add_field_def(store, "type", task_t, "completed", "checkbox", allow_cancelled=True)
    f_flag = ops.add_field_def(store, "type", task_t, "flagged", "boolean")

    folder = ops.create_node(store, "Work #work", type_id=folder_t)
    t_unset = ops.create_node(store, "Unset task #work #open", folder, type_id=task_t)
    t_false = ops.create_node(store, "Explicit false #work", folder, type_id=task_t)
    t_true = ops.create_node(store, "Done task #work #done", folder, type_id=task_t)
    t_cancel = ops.create_node(store, "Cancelled task #work", folder, type_id=task_t)
    adhoc_node = ops.create_node(store, "Adhoc #solo")
    f_adhoc = ops.add_field_def(store, "node", adhoc_node, "completed", "checkbox")

    ops.set_field_value(store, t_false, f_done, "false")
    ops.set_field_value(store, t_true, f_done, "true")
    ops.set_field_value(store, t_cancel, f_done, "cancelled")
    ops.set_field_value(store, t_true, f_flag, "false")

    # Unset checkbox fields (both type-level and ad-hoc) evaluate as false!
    assert q(store, "completed=false") == [t_unset, t_false, adhoc_node]
    assert q(store, "completed=no") == [t_unset, t_false, adhoc_node]
    assert q(store, "completed=true") == [t_true]
    assert q(store, "completed=cancelled") == [t_cancel]
    assert q(store, "completed!=true") == [t_unset, t_false, t_cancel, adhoc_node]
    assert q(store, "completed!=true completed!=cancelled") == [t_unset, t_false, adhoc_node]
    assert q(store, "-completed=true") == [folder, t_unset, t_false, t_cancel, adhoc_node]
    assert q(store, "completed~fal") == [t_unset, t_false, adhoc_node]

    # Boolean (non-checkbox) still requires stored value
    assert q(store, "flagged=false") == [t_true]
    assert q(store, "defined:flagged -has:flagged") == [t_unset, t_false, t_cancel]

    # defined: vs has:
    assert q(store, "defined:completed") == [t_unset, t_false, t_true, t_cancel, adhoc_node]
    assert q(store, "has:completed") == [t_false, t_true, t_cancel]
    assert q(store, "defined:completed -has:completed") == [t_unset, adhoc_node]
    del f_adhoc


def test_builtin_is_and_has(store, tree):
    ops.set_bookmark(store, tree["i1"], name="fav")
    assert q(store, "is:root") == [tree["proj"], tree["other"]]
    assert q(store, "is:leaf") == [tree["i1"], tree["i2"], tree["other"]]
    assert q(store, "has:children") == [tree["proj"], tree["acme"]]
    assert q(store, "is:bookmarked") == [tree["i1"]]
    assert q(store, "has:notes") == [tree["i1"]]
    assert q(store, "-has:notes is:root") == [tree["proj"], tree["other"]]


def test_type_name_notes_under(store, tree):
    assert q(store, "type:invoice") == [tree["i1"], tree["i2"]]
    assert q(store, 'type:"Big Invoice"') == [tree["i2"]]
    assert q(store, "name:invoice") == [tree["i1"], tree["i2"]]
    assert q(store, "invoice 2") == [tree["i2"]]
    assert q(store, "notes:PAID") == [tree["i1"]]
    assert q(store, 'under:"Projects/Acme Corp #client"') == [tree["i1"], tree["i2"]]
    assert q(store, "under:Projects -type:Invoice") == [tree["acme"]]
    with pytest.raises(QueryError):
        q(store, "under:nothing")
    with pytest.raises(QueryError):
        q(store, "type:nothing")


def test_empty_db_validates_type_and_under(store):
    with pytest.raises(QueryError):
        run_query(store, "type:missing")
    with pytest.raises(QueryError):
        run_query(store, "under:missing")


def test_field_compare(store, tree):
    assert q(store, "has:amount") == [tree["i1"], tree["i2"]]
    assert q(store, "amount>150") == [tree["i2"]]
    assert q(store, "amount>50AUD") == []
    assert q(store, '"amount>50 AUD"') == [tree["i1"]]
    assert q(store, "amount<=100") == [tree["i1"]]
    assert q(store, "due<2027-01-01") == [tree["i1"]]
    assert q(store, "amount~usd") == [tree["i2"]]
    assert q(store, "amount!=100") == [tree["i2"]]


def test_relative_dates_and_metadata(store):
    t = ops.create_type(store, "Event")
    f_due = ops.add_field_def(store, "type", t, "due", "date")
    f_at = ops.add_field_def(store, "type", t, "at", "datetime")

    now = datetime(2026, 1, 31, 12, 0, 0, tzinfo=UTC)
    a = ops.create_node(store, "Yesterday", type_id=t)
    b = ops.create_node(store, "Today", a, type_id=t)
    c = ops.create_node(store, "Next Month", b, type_id=t)

    ops.set_field_value(store, a, f_due, "2026-01-30")
    ops.set_field_value(store, b, f_due, "2026-01-31")
    ops.set_field_value(store, c, f_due, "2026-02-28")

    ops.set_field_value(store, a, f_at, "2026-01-31T08:00:00Z")
    ops.set_field_value(store, b, f_at, "2026-01-31T15:00:00Z")

    # Set deterministic created_at / modified_at directly
    store.conn.execute("UPDATE node SET created_at=?, modified_at=? WHERE id=?", ("2026-01-20T05:00:00Z", "2026-01-31T11:30:00Z", a))
    store.conn.execute("UPDATE node SET created_at=?, modified_at=? WHERE id=?", ("2026-01-31T10:00:00Z", "2026-01-31T10:00:00Z", b))
    store.conn.execute("UPDATE node SET created_at=?, modified_at=? WHERE id=?", ("2025-01-31T10:00:00Z", "2025-06-01T10:00:00Z", c))
    store.conn.commit()

    # Date fields with relative dates (including month-end clamp Jan 31 + 1m -> Feb 28!)
    assert q(store, "due=yesterday", now=now) == [a]
    assert q(store, "due=today", now=now) == [b]
    assert q(store, "due<=today", now=now) == [a, b]
    assert q(store, "due=+1m", now=now) == [c]
    assert q(store, "due>+1w", now=now) == [c]

    # Datetime field with ±Nh
    assert q(store, "at>-6h at<+1h", now=now) == [a]
    assert q(store, "at>+1h", now=now) == [b]

    # Metadata: created, modified, depth
    assert q(store, "created=today", now=now) == [b]
    assert q(store, "created>=-14d", now=now) == [a, b]
    assert q(store, "created=-1y", now=now) == [c]
    assert q(store, "modified>-1h", now=now) == [a]
    assert q(store, "depth=0", now=now) == [a]
    assert q(store, "depth>=1", now=now) == [b, c]
    assert q(store, "depth=2", now=now) == [c]


def test_tree_relational_subqueries(store, tree):
    # Direct parent & child
    assert q(store, "parent:(#client)") == [tree["i1"], tree["i2"]]
    assert q(store, "parent:#client") == [tree["i1"], tree["i2"]]
    assert q(store, "child:(#done)") == [tree["acme"]]
    assert q(store, "-child:(#done) is:root") == [tree["proj"], tree["other"]]

    # Ancestor & descendant
    assert q(store, "ancestor:(#work/*)") == [tree["acme"], tree["i1"], tree["i2"]]
    assert q(store, "descendant:(#done)") == [tree["proj"], tree["acme"]]

    # Nested relational subquery
    assert q(store, "parent:(parent:(#work/*))") == [tree["i1"], tree["i2"]]

    # Works even when hoisted under root
    assert q(store, "parent:(#client)", root=tree["acme"]) == [tree["i1"], tree["i2"]]


def test_sorting(store):
    t = ops.create_type(store, "Item")
    f_prio = ops.add_field_def(store, "type", t, "prio", "integer")
    f_done = ops.add_field_def(store, "type", t, "done", "checkbox")

    n_b = ops.create_node(store, "Banana", type_id=t)
    n_a = ops.create_node(store, "Apple", type_id=t)
    n_c = ops.create_node(store, "Cherry", type_id=t)
    n_d = ops.create_node(store, "Date", type_id=t)

    ops.set_field_value(store, n_b, f_prio, "2")
    ops.set_field_value(store, n_a, f_prio, "1")
    ops.set_field_value(store, n_c, f_prio, "1")
    # n_d has no prio (missing!)
    ops.set_field_value(store, n_b, f_done, "true")

    assert q(store, "sort:name") == [n_a, n_b, n_c, n_d]
    assert q(store, "sort:-name") == [n_d, n_c, n_b, n_a]
    # Missing values ALWAYS last, both asc and desc!
    assert q(store, "sort:prio sort:name") == [n_a, n_c, n_b, n_d]
    assert q(store, "sort:-prio sort:name") == [n_b, n_a, n_c, n_d]
    # Unset checkboxes sort as 0 (false) before true
    assert q(store, "sort:-done sort:name") == [n_b, n_a, n_c, n_d]


def test_root_and_trash(store, tree):
    assert q(store, "name:i", root=tree["acme"]) == [tree["i1"], tree["i2"]]
    ops.trash_nodes(store, [tree["other"]])
    assert q(store, "#urgent") == []
    assert q(store, "is:trashed #urgent") == [tree["other"]]
    assert q(store, "is:trashed OR #client") == [tree["acme"], tree["other"]]


def test_field_names_with_spaces(store):
    n = ops.create_node(store, "n")
    d = ops.add_field_def(store, "node", n, "unit price", "float")
    ops.set_field_value(store, n, d, "4.5")
    assert run_query(store, '"unit price>3"') == [n]
    assert run_query(store, '"unit price <= 3"') == []
    assert run_query(store, 'has:"unit price"') == [n]
    assert run_query(store, 'defined:"unit price"') == [n]


def test_combine_tag_query():
    assert combine_tag_query("work", "") == "#work"
    assert combine_tag_query("work", "completed=false") == "#work completed=false"
    assert combine_tag_query("work", "#a OR #b") == "#work (#a OR #b)"
    assert combine_tag_query("work", "completed=false sort:due") == "#work completed=false sort:due"
    assert combine_tag_query("work", "#a OR #b sort:-modified") == "#work (#a OR #b) sort:-modified"
    assert combine_tag_query("work", "sort:name") == "#work sort:name"
    assert combine_tag_query("work", '-type:"Big Invoice" sort:due') == '#work -type:"Big Invoice" sort:due'


# ---- group: ------------------------------------------------------------------

from treenode.core.query import GroupSpec, group_results, run_grouped_query  # noqa: E402


def _groups(store, q):
    return [(g.label, [store.index.get(i).name for i in g.ids]) for g in run_grouped_query(store, q)]


def test_group_tagset_by_descending_cardinality(store):
    """The user's example: OR over place tags; the exact set of matching tags
    is the group key, most tags first; #bank #errand == #errand #bank."""
    todo = ops.create_type(store, "Todo")
    c = ops.add_field_def(store, "type", todo, "completed", "checkbox")
    for name in ("Pay bills #bank #errand", "Deposit #errand #bank", "Groceries #shopping #northland #errand",
                 "Just bank #bank", "Coffee #ivanhoe", "Unrelated #home"):
        ops.create_node(store, name, type_id=todo)
    t = ops.create_node(store, "Done thing #bank", type_id=todo)
    ops.set_field_value(store, t, c, "true")
    q = "(#bank OR #errand OR #ivanhoe OR #northland OR #shopping) completed=false group:tagset"
    assert _groups(store, q) == [
        ("#errand #northland #shopping", ["Groceries #shopping #northland #errand"]),
        ("#bank #errand", ["Pay bills #bank #errand", "Deposit #errand #bank"]),
        ("#bank", ["Just bank #bank"]),
        ("#ivanhoe", ["Coffee #ivanhoe"]),
    ]
    # reversed: fewest tags first
    assert [g for g, _ in _groups(store, q.replace("group:tagset", "group:-tagset"))] == [
        "#ivanhoe", "#bank", "#bank #errand", "#errand #northland #shopping"]


def test_group_tag_lists_node_under_each_matching_tag(store):
    ops.create_node(store, "Pay bills #bank #errand")
    ops.create_node(store, "Walk #home")
    assert _groups(store, "(#bank OR #errand OR #home) group:tag") == [
        ("#bank", ["Pay bills #bank #errand"]),
        ("#errand", ["Pay bills #bank #errand"]),
        ("#home", ["Walk #home"]),
    ]
    # no tag terms: all of the node's tags; untagged nodes go last
    ops.create_node(store, "Plain")
    assert _groups(store, "group:tag")[-1] == ("(no tag)", ["Plain"])


def test_group_by_type_parent_and_field(store, tree):
    g = _groups(store, "type:Invoice group:type")
    assert [lbl for lbl, _ in g] == ["Big Invoice", "Invoice"]
    g = _groups(store, "is:leaf group:parent")
    assert all(lbl for lbl, _ in g)
    g = run_grouped_query(store, "type:Invoice group:amount")
    assert g[-1].label == "(none)" or all(gr.keys for gr in g)
    with pytest.raises(QueryError, match="no field named"):
        run_grouped_query(store, "group:nosuchfield")


@pytest.mark.parametrize("bad", ["(group:tag)", "#a OR group:tag", "-group:tag", "group:tag group:type",
                                 "group:", "NOT group:tag"])
def test_group_parse_errors(bad):
    with pytest.raises(QueryError):
        parse_query(bad)


def test_group_parse_and_combine():
    p = parse_query("#a group:-tagset sort:name")
    assert p.group == GroupSpec("tagset", True) and p.sorts == (SortSpec("name"),)
    assert parse_query("#a").group is None
    assert combine_tag_query("w", "#a OR #b group:tag") == "#w (#a OR #b) group:tag"
    assert run_grouped_query.__doc__
    assert group_results


def test_group_date_buckets(store):
    from treenode.core.query import _date_bucket
    assert _date_bucket("2026-11-29", "week") == "2026-W48"
    assert _date_bucket("2027-01-01", "week") == "2026-W53"   # ISO week-year
    assert _date_bucket("2026-12-28T10:00:00Z", "month") == "2026-12"
    assert _date_bucket("2026-12-28", "year") == "2026"
    assert _date_bucket("", "day") is None and _date_bucket("junk", "day") is None
    t = ops.create_type(store, "Job")
    due = ops.add_field_def(store, "type", t, "due", "date")
    for name, d in (("a", "2026-11-23"), ("b", "2026-11-29"), ("c", "2026-11-30"), ("d", "2026-12-15"), ("e", None)):
        n = ops.create_node(store, name, type_id=t)
        if d:
            ops.set_field_value(store, n, due, d)
    assert _groups(store, "type:Job group:due/week") == [
        ("2026-W48", ["a", "b"]), ("2026-W49", ["c"]), ("2026-W51", ["d"]), ("(none)", ["e"])]
    assert _groups(store, "type:Job group:-due/month") == [
        ("2026-12", ["d"]), ("2026-11", ["a", "b", "c"]), ("(none)", ["e"])]
    created = _groups(store, "type:Job group:created")           # created/modified: day by default
    assert len(created) == 1 and len(created[0][1]) == 5
    with pytest.raises(QueryError, match="unknown date bucket"):
        run_grouped_query(store, "group:due/fortnight")
    lab = ops.add_field_def(store, "type", t, "label", "string")
    ops.set_field_value(store, store.index.roots()[0], lab, "x")
    with pytest.raises(QueryError, match="not a date field"):
        run_grouped_query(store, "group:label/week")


def test_group_by_ancestor_level(store):
    home = ops.create_node(store, "Home")
    garden = ops.create_node(store, "Garden", home)
    ops.create_node(store, "Weed #job", garden)
    ops.create_node(store, "Dishes #job", home)
    work = ops.create_node(store, "Work")
    ops.create_node(store, "Report #job", work)
    ops.create_node(store, "Top #job")
    assert _groups(store, "#job group:ancestor") == [
        ("Home", ["Weed #job", "Dishes #job"]), ("Work", ["Report #job"]), ("Top #job", ["Top #job"])]
    assert _groups(store, "#job group:ancestor/2") == [
        ("Home/Garden", ["Weed #job"]), ("Home/Dishes #job", ["Dishes #job"]),
        ("Work/Report #job", ["Report #job"]), ("(above level 2)", ["Top #job"])]
    with pytest.raises(QueryError, match="depth N of 1 or more"):
        run_grouped_query(store, "group:ancestor/0")
