"""Core wiki-link parsing, resolution, rewriting, backlinks, and :check tests."""

from treenode.core import check as checkmod
from treenode.core import ops, wikilinks


def test_parse_syntax_and_code_exemptions():
    text = """\
Normal [[Target]] and [[Target|Custom Label]] and [[Target#Section One]]
and [[Target#Section One|Sec]] and [[#Local Heading]] and [[#42]] and [[#42#Sub|ID Sub]].

Inline code `[[InCode]]` and ``[[InDoubleTicks]]`` and escaped \\[[Escaped]] are ignored.
Empty [[]] and [[   ]] and multiline [[Line1
Line2]] are ignored. Nested [[outer [[Inner]]]] parses Inner.

```python
x = "[[InBacktickFence]]"
```

~~~markdown
[[InTildeFence]]
~~~

After fence [[AfterFence]].
"""
    found = list(wikilinks.iter_wikilinks(text))
    assert [(w.target, w.heading, w.alias) for w in found] == [
        ("Target", None, None),
        ("Target", None, "Custom Label"),
        ("Target", "Section One", None),
        ("Target", "Section One", "Sec"),
        ("", "Local Heading", None),
        ("#42", None, None),
        ("#42", "Sub", "ID Sub"),
        ("Inner", None, None),
        ("AfterFence", None, None),
    ]


def test_strip_inline_tags():
    assert wikilinks.strip_inline_tags("Buy milk #shopping") == "Buy milk"
    assert wikilinks.strip_inline_tags("#work Project Alpha #p1/high") == "Project Alpha"
    assert wikilinks.strip_inline_tags("Issue #123") == "Issue #123"
    assert wikilinks.strip_inline_tags("#onlytag") == ""


def test_resolution_relative_absolute_global_id_and_tags(store):
    proj = ops.create_node(store, "Projects")
    alpha = ops.create_node(store, "Alpha #active", proj)
    alpha_tasks = ops.create_node(store, "Tasks", alpha)
    alpha_spec = ops.create_node(store, "Spec #draft", alpha)
    alpha_sub = ops.create_node(store, "Detail", alpha_spec)

    beta = ops.create_node(store, "Beta", proj)
    beta_tasks = ops.create_node(store, "Tasks", beta)

    personal = ops.create_node(store, "Personal")
    unique = ops.create_node(store, "Shopping List #home", personal)
    trashed = ops.create_node(store, "OldNote", personal)
    ops.trash_nodes(store, [trashed])

    def res(src: int, raw: str):
        wl = next(wikilinks.iter_wikilinks(raw))
        return wikilinks.resolve_wikilink(store, src, wl)

    # Relative child wins over duplicate elsewhere
    r = res(alpha, "[[Tasks]]")
    assert r.status == "ok" and r.node_id == alpha_tasks

    # Explicit ./child and descendant path (with tag-stripped segment!)
    r = res(alpha, "[[./Tasks]]")
    assert r.status == "ok" and r.node_id == alpha_tasks
    r = res(alpha, "[[Spec/Detail]]")
    assert r.status == "ok" and r.node_id == alpha_sub
    r = res(alpha, "[[Spec #draft/Detail]]")
    assert r.status == "ok" and r.node_id == alpha_sub

    # Literal node name containing `#tag` does not misparse tag as heading
    r = res(alpha, "[[Spec #draft]]")
    assert r.status == "ok" and r.node_id == alpha_spec and r.heading is None

    # Heading on tag-stripped node name
    r = res(alpha, "[[Spec#Overview]]")
    assert r.status == "ok" and r.node_id == alpha_spec and r.heading == "Overview"

    # Relative parent (..) and sibling (../Beta) and ancestor traversal
    r = res(alpha, "[[..]]")
    assert r.status == "ok" and r.node_id == proj
    r = res(alpha, "[[../Beta]]")
    assert r.status == "ok" and r.node_id == beta
    r = res(alpha_tasks, "[[../../Beta/Tasks]]")
    assert r.status == "ok" and r.node_id == beta_tasks
    # Top-level root sibling via ../
    r = res(proj, "[[../Personal]]")
    assert r.status == "ok" and r.node_id == personal
    # .. from top-level root is broken & not creatable
    r = res(proj, "[[..]]")
    assert r.status == "broken" and not r.can_create

    # Strictly absolute paths with leading /
    r = res(alpha_sub, "[[/Projects/Beta/Tasks]]")
    assert r.status == "ok" and r.node_id == beta_tasks
    r = res(alpha_sub, "[[/Personal]]")
    assert r.status == "ok" and r.node_id == personal
    r = res(alpha, "[[/Tasks]]")  # no top-level node named Tasks
    assert r.status == "broken" and r.can_create and r.create_parent_id is None and r.create_name == "Tasks"

    # Bare name global fallback when unique (case-insensitive & tag-stripped)
    r = res(alpha, "[[shopping list]]")
    assert r.status == "ok" and r.node_id == unique

    # Bare name global fallback is ambiguous when multiple exist and none is child
    r = res(personal, "[[Tasks]]")
    assert r.status == "ambiguous" and set(r.candidates) == {alpha_tasks, beta_tasks}

    # Explicit ./ prevents global fallback and stays broken+creatable under current node
    r = res(alpha, "[[./Shopping List]]")
    assert r.status == "broken" and r.can_create and r.create_parent_id == alpha and r.create_name == "Shopping List"

    # Node ID links (live vs trashed vs nonexistent)
    r = res(personal, f"[[#{alpha}]]")
    assert r.status == "ok" and r.node_id == alpha and r.label(store) == "Alpha #active"
    r = res(personal, f"[[#{alpha}#Plan]]")
    assert r.status == "ok" and r.node_id == alpha and r.heading == "Plan" and r.label(store) == "Alpha #active § Plan"
    r = res(personal, f"[[#{trashed}]]")
    assert r.status == "broken" and not r.can_create
    r = res(personal, "[[#99999]]")
    assert r.status == "broken" and not r.can_create

    # Same-node heading anchor
    r = res(alpha, "[[#My Heading]]")
    assert r.status == "self_anchor" and r.node_id == alpha and r.heading == "My Heading"

    # Missing multi-segment path where intermediate parent doesn't exist is not creatable
    r = res(alpha, "[[NoSuch/Leaf]]")
    assert r.status == "broken" and not r.can_create

    # Missing child where parent exists IS creatable
    r = res(alpha, "[[BrandNew]]")
    assert r.status == "broken" and r.can_create and r.create_parent_id == alpha and r.create_name == "BrandNew"
    r = res(alpha, "[[../NewSib]]")
    assert r.status == "broken" and r.can_create and r.create_parent_id == proj and r.create_name == "NewSib"

    # Escaped pipe inside Markdown tables (`[[Target\|Alias]]`)
    r = res(alpha, r"[[Tasks\|Alpha Tasks]]")
    assert r.status == "ok" and r.node_id == alpha_tasks and r.label(store) == "Alpha Tasks"

    # Duplicate sibling names under the same parent are ambiguous
    dup_a = ops.create_node(store, "Same", personal)
    dup_b = ops.create_node(store, "Same", personal)
    r = res(personal, "[[Same]]")
    assert r.status == "ambiguous" and r.candidates == [dup_a, dup_b]


def test_rewrite_and_extract_document_links(store):
    a = ops.create_node(store, "Alpha")
    b = ops.create_node(store, "Beta", a)
    text = "Go to [[Beta|B]], [[Missing]], [Site](https://example.com), [Sec](#top), `[[Code]]`"
    rewritten, resolved = wikilinks.rewrite_for_tui(store, a, text)
    assert len(resolved) == 2
    assert resolved[0].status == "ok" and resolved[0].node_id == b
    assert resolved[1].status == "broken"
    assert "[B](treenode-wiki://0)" in rewritten
    assert r"[Missing \[?\]](treenode-wiki://1)" in rewritten
    assert "`[[Code]]`" in rewritten

    doc_links = wikilinks.extract_document_links(store, a, text)
    assert [(d.kind, d.label) for d in doc_links] == [
        ("wiki", "B"),
        ("wiki", "Missing"),
        ("url", "Site"),
        ("anchor", "Sec"),
    ]


def test_backlinks_and_check_broken_wikilinks(store):
    a = ops.create_node(store, "Alpha", notes="Links to [[Beta]] and [[DoesNotExist]] and [[Alpha]]")
    b = ops.create_node(store, "Beta", notes="No outgoing links.")
    c = ops.create_node(store, "Gamma", notes="Uses ID [[#2]] and `[[IgnoredBroken]]`")
    d_body = ops.add_field_def(store, "node", c, "body", "text")
    ops.set_field_value(store, c, d_body, "Field links to [[/Beta]] and [[FieldBroken]]")
    trashed = ops.create_node(store, "Trashed", notes="[[Beta]] and [[TrashedBroken]]")
    ops.trash_nodes(store, [trashed])

    bls = wikilinks.backlinks(store, b)
    assert [(x.source_id, x.field_name) for x in bls] == [
        (a, None),
        (c, None),
        (c, "body"),
    ]
    # Self-link excluded
    assert wikilinks.backlinks(store, a) == []

    # :check reports broken wiki links as non-repairable issues (ignoring trashed & code)
    issues = checkmod.check(store)
    wiki_issues = [i for i in issues if i.kind == "broken_wikilink"]
    assert len(wiki_issues) == 1
    assert wiki_issues[0].repairable is False
    assert wiki_issues[0].ids == sorted([a, c])
    assert "2 broken wiki link(s)" in wiki_issues[0].message

    # repair() does not crash or auto-modify notes
    checkmod.repair(store)
    assert "[[DoesNotExist]]" in store.get("node", a)["notes"]
