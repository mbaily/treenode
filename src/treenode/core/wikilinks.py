"""Internal wiki-style links (`[[target]]`, `[[target|alias]]`, `[[target#heading]]`)
for Markdown notes and multi-line text fields.

Resolution rules:
  - `[[#42]]` / `[[#42#heading]]`  -> live node with ID 42
  - `[[#heading]]`                 -> heading anchor in the current node
  - `[[/A/B]]`                     -> strictly absolute path from tree root
  - `[[./Child]]`, `[[../Sib]]`, `[[..]]` -> strictly relative to current node
  - `[[Target]]` / `[[A/B]]`       -> relative to current node first; if not
                                      found and there is no '/', falls back to
                                      a global live-node name match
  - Segment matching tries case-insensitive exact match first, then falls back
    to matching the node name with inline `#tags` stripped.
"""

from __future__ import annotations

import re
from collections.abc import Iterator
from dataclasses import dataclass, field
from typing import Any, Literal

from markdown_it import MarkdownIt

from treenode.core.index import NodeIndex
from treenode.core.store import Store
from treenode.core.tags import _TAG_RE, _clean

WIKI_SCHEME = "treenode-wiki://"

_FENCE_RE = re.compile(r"^[ ]{0,3}(`{3,}|~{3,})(.*)$")
_ID_RE = re.compile(r"^#(-?\d+)(?:#(.*))?$")
_MD_SCAN = MarkdownIt("commonmark", {"html": False})

LinkStatus = Literal["ok", "self_anchor", "ambiguous", "broken"]


def heading_slug(text: str) -> str:
    """GitHub/Textual-compatible heading slug."""
    try:
        from textual._slug import slug
        return slug(text)
    except Exception:  # pragma: no cover - textual is always installed
        s = re.sub(r"[^\w\s-]", "", text.strip().lower())
        return re.sub(r"\s+", "-", s)


def strip_inline_tags(name: str) -> str:
    """Remove valid `#tag` tokens from a node name and collapse whitespace."""
    def _drop(m: re.Match[str]) -> str:
        return "" if _clean(m.group(1)) is not None else m.group(0)

    return " ".join(_TAG_RE.sub(_drop, name).split())


@dataclass(frozen=True, slots=True)
class WikiLink:
    raw: str
    target: str              # e.g. "Subtask", "/A/B", "../Sib", "#42", or "" for [[#heading]]
    heading: str | None      # heading text without leading '#', or None
    alias: str | None        # explicit display text after '|', or None
    raw_target: str          # unsplit target#heading part before '|'
    start: int
    end: int


@dataclass(slots=True)
class ResolvedLink:
    link: WikiLink
    status: LinkStatus
    node_id: int | None = None
    heading: str | None = None
    candidates: list[int] = field(default_factory=list)
    can_create: bool = False
    create_parent_id: int | None = None
    create_name: str | None = None

    def label(self, store: Store) -> str:
        """Human-readable display text for this link."""
        if self.link.alias:
            return self.link.alias
        if self.link.target.startswith("#") and self.status == "ok" and self.node_id is not None:
            name = store.index.get(self.node_id).name
            return f"{name} § {self.heading}" if self.heading else name
        if self.link.target == "" and self.heading:
            return f"#{self.heading}"
        if self.heading:
            return f"{self.link.target}#{self.heading}"
        return self.link.raw_target


@dataclass(frozen=True, slots=True)
class DocLink:
    """Any link in a Markdown document (wiki link, anchor, or external URL)."""
    kind: Literal["wiki", "anchor", "url", "other"]
    label: str
    href: str
    resolved: ResolvedLink | None = None


@dataclass(frozen=True, slots=True)
class Backlink:
    source_id: int
    field_def_id: int | None = None
    field_name: str | None = None


# ---- parsing (code-aware) ----------------------------------------------------

def parse_wikilink_inner(inner: str, *, raw: str = "", start: int = 0, end: int = 0) -> WikiLink | None:
    """Parse the text inside `[[...]]` into a WikiLink, or None if invalid."""
    if not inner or "\n" in inner or "\r" in inner:
        return None
    target_part, has_pipe, alias_part = inner.partition("|")
    if has_pipe and target_part.endswith("\\"):
        target_part = target_part[:-1]  # support `[[Target\|Alias]]` inside Markdown tables
    alias = alias_part.strip() or None if has_pipe else None
    raw_target = target_part.strip()
    if not raw_target:
        return None
    if raw_target.startswith("#"):
        m = _ID_RE.fullmatch(raw_target)
        if m:
            target = f"#{m.group(1)}"
            heading = (m.group(2) or "").strip() or None
        else:
            heading = raw_target[1:].strip() or None
            if not heading:
                return None
            target = ""
    else:
        t, has_h, h = raw_target.partition("#")
        target = t.strip()
        heading = h.strip() or None if has_h else None
        if not target:
            return None
    return WikiLink(
        raw=raw or f"[[{inner}]]",
        target=target,
        heading=heading,
        alias=alias,
        raw_target=raw_target,
        start=start,
        end=end,
    )


def _fenced_ranges(text: str) -> list[tuple[int, int]]:
    """Return (start, end) character spans of fenced code blocks."""
    ranges: list[tuple[int, int]] = []
    pos = 0
    fence_char = ""
    fence_len = 0
    block_start = -1
    for line in text.splitlines(keepends=True):
        stripped = line.rstrip("\r\n")
        if not fence_char:
            m = _FENCE_RE.match(stripped)
            if m:
                marker, info = m.group(1), m.group(2)
                if marker[0] == "~" or "`" not in info:
                    fence_char = marker[0]
                    fence_len = len(marker)
                    block_start = pos
        else:
            close_m = re.match(rf"^[ ]{{0,3}}{re.escape(fence_char)}{{{fence_len},}}[ \t]*$", stripped)
            if close_m:
                ranges.append((block_start, pos + len(line)))
                fence_char = ""
                fence_len = 0
                block_start = -1
        pos += len(line)
    if fence_char:
        ranges.append((block_start, len(text)))
    return ranges


def iter_wikilinks(text: str) -> Iterator[WikiLink]:
    """Yield every WikiLink in `text`, skipping fenced code blocks, inline code
    spans, and backslash-escaped `\\[[`."""
    if "[[" not in text:
        return
    fences = _fenced_ranges(text)
    f_idx = 0
    n = len(text)
    i = 0
    while i < n:
        # Skip fenced code block
        while f_idx < len(fences) and fences[f_idx][1] <= i:
            f_idx += 1
        if f_idx < len(fences) and fences[f_idx][0] <= i < fences[f_idx][1]:
            i = fences[f_idx][1]
            continue

        ch = text[i]

        # Backslash escape before `[[`
        if ch == "\\" and text.startswith("[[", i + 1):
            i += 3
            continue

        # Inline code span (CommonMark backtick run)
        if ch == "`":
            j = i
            while j < n and text[j] == "`":
                j += 1
            tick_len = j - i
            # Search for matching run of exact `tick_len` backticks before next fence or blank line
            limit = fences[f_idx][0] if f_idx < len(fences) else n
            k = j
            closed = -1
            while k < limit:
                if text[k] == "\n" and k + 1 < limit and text[k + 1] == "\n":
                    break
                if text[k] == "`":
                    k2 = k
                    while k2 < limit and text[k2] == "`":
                        k2 += 1
                    if k2 - k == tick_len:
                        closed = k2
                        break
                    k = k2
                else:
                    k += 1
            i = closed if closed != -1 else j
            continue

        # Wiki link `[[...]]`
        if ch == "[" and i + 1 < n and text[i + 1] == "[":
            line_end = text.find("\n", i + 2)
            if line_end == -1:
                line_end = n
            if f_idx < len(fences) and fences[f_idx][0] < line_end:
                line_end = fences[f_idx][0]
            close = text.find("]]", i + 2, line_end)
            if close == -1:
                i += 2
                continue
            # If there is another `[[` before `]]`, jump to the inner one
            nested = text.find("[[", i + 2, close)
            if nested != -1:
                i = nested
                continue
            inner = text[i + 2:close]
            wl = parse_wikilink_inner(inner, raw=text[i:close + 2], start=i, end=close + 2)
            if wl is not None:
                yield wl
                i = close + 2
                continue
            i += 2
            continue

        i += 1


# ---- resolution --------------------------------------------------------------

def _match_children(
    idx: NodeIndex,
    parent_id: int | None,
    segment: str,
    *,
    allow_tag_strip: bool = True,
) -> list[int]:
    kids = idx.children(parent_id)
    key = segment.casefold()
    exact = [c for c in kids if idx.get(c).name.casefold() == key]
    if exact or not allow_tag_strip:
        return exact
    return [c for c in kids if (s := strip_inline_tags(idx.get(c).name)) and s.casefold() == key]


def _match_global(
    idx: NodeIndex,
    name: str,
    *,
    allow_tag_strip: bool = True,
) -> list[int]:
    key = name.casefold()
    exact = [i for i in idx.walk() if idx.get(i).name.casefold() == key]
    if exact or not allow_tag_strip:
        return exact
    return [i for i in idx.walk() if (s := strip_inline_tags(idx.get(i).name)) and s.casefold() == key]


def _walk_path(
    idx: NodeIndex,
    start_parent: int | None,
    segments: list[str],
    *,
    allow_tag_strip: bool = True,
) -> tuple[list[int], bool, int | None, str | None]:
    """Walk `segments` from `start_parent` (None = virtual tree root).

    Returns `(matched_node_ids, can_create, create_parent_id, create_name)`.
    """
    current: list[int | None] = [start_parent]
    can_create = False
    create_parent_id: int | None = None
    create_name: str | None = None

    for i, seg in enumerate(segments):
        if seg == ".":
            continue
        if seg == "..":
            nxt: list[int | None] = []
            for cid in current:
                if cid is None:
                    continue  # cannot walk above tree root
                p = idx.get(cid).parent_id
                if p not in nxt:
                    nxt.append(p)
            current = nxt
            if not current:
                return [], False, None, None
            continue

        nxt_ids: list[int] = []
        seen: set[int] = set()
        for cid in current:
            for child in _match_children(idx, cid, seg, allow_tag_strip=allow_tag_strip):
                if child not in seen:
                    seen.add(child)
                    nxt_ids.append(child)
        if not nxt_ids:
            if i == len(segments) - 1 and len(current) == 1 and seg:
                can_create = True
                create_parent_id = current[0]
                create_name = seg
            return [], can_create, create_parent_id, create_name
        current = list(nxt_ids)

    matches = [c for c in current if c is not None]
    return matches, False, None, None


def _resolve_target_path(
    idx: NodeIndex,
    current_node_id: int,
    target: str,
    *,
    allow_tag_strip: bool = True,
) -> tuple[LinkStatus, int | None, list[int], bool, int | None, str | None]:
    is_abs = target.startswith("/")
    is_explicit_rel = target in (".", "..") or target.startswith(("./", "../"))
    body = target[1:] if is_abs else target
    if body.endswith("/") and len(body) > 0:
        body = body[:-1]
    if not body:
        return "broken", None, [], False, None, None
    segments = [s.strip() for s in body.split("/")]
    if any(not s for s in segments):
        return "broken", None, [], False, None, None

    start = None if is_abs else current_node_id
    matches, can_create, create_parent, create_name = _walk_path(
        idx, start, segments, allow_tag_strip=allow_tag_strip
    )
    if len(matches) == 1:
        return "ok", matches[0], [], False, None, None
    if len(matches) > 1:
        return "ambiguous", None, matches, False, None, None

    # Bare name without '/' or explicit './' / '../' falls back to global unique match
    if not is_abs and not is_explicit_rel and len(segments) == 1:
        g_matches = _match_global(idx, segments[0], allow_tag_strip=allow_tag_strip)
        if len(g_matches) == 1:
            return "ok", g_matches[0], [], False, None, None
        if len(g_matches) > 1:
            return "ambiguous", None, g_matches, False, None, None

    return "broken", None, [], can_create, create_parent, create_name


def resolve_wikilink(store: Store, current_node_id: int, link: WikiLink) -> ResolvedLink:
    """Resolve a parsed WikiLink relative to `current_node_id`."""
    idx = store.index

    # 1. Node ID link: `[[#42]]` or `[[#42#heading]]`
    if link.target.startswith("#"):
        nid = int(link.target[1:])
        if idx.is_live(nid):
            return ResolvedLink(link=link, status="ok", node_id=nid, heading=link.heading)
        return ResolvedLink(link=link, status="broken", heading=link.heading)

    # 2. Same-node heading anchor: `[[#My Heading]]`
    if link.target == "" and link.heading:
        return ResolvedLink(link=link, status="self_anchor", node_id=current_node_id, heading=link.heading)

    # 3. If the target contained `#`, check whether `raw_target` is literally a
    #    node name containing an inline `#tag` (e.g. `[[Buy milk #shopping]]`)
    if link.heading is not None and not link.target.startswith("#"):
        st, nid, cands, _, _, _ = _resolve_target_path(
            idx, current_node_id, link.raw_target, allow_tag_strip=False
        )
        if st == "ok":
            return ResolvedLink(link=link, status="ok", node_id=nid, heading=None)
        if st == "ambiguous":
            return ResolvedLink(link=link, status="ambiguous", candidates=cands, heading=None)

    # 4. Normal path resolution
    st, nid, cands, can_create, create_parent, create_name = _resolve_target_path(
        idx, current_node_id, link.target, allow_tag_strip=True
    )
    return ResolvedLink(
        link=link,
        status=st,
        node_id=nid,
        heading=link.heading,
        candidates=cands,
        can_create=can_create,
        create_parent_id=create_parent,
        create_name=create_name,
    )


# ---- TUI rewriting & link extraction -----------------------------------------

def _escape_md_label(label: str) -> str:
    return label.replace("\\", "\\\\").replace("[", "\\[").replace("]", "\\]")


def rewrite_for_tui(store: Store, current_node_id: int, text: str) -> tuple[str, list[ResolvedLink]]:
    """Rewrite wiki links in `text` into `[label](treenode-wiki://i)` links for
    Textual's Markdown widget, returning `(rewritten_markdown, resolved_links)`."""
    links = list(iter_wikilinks(text))
    if not links:
        return text, []
    resolved: list[ResolvedLink] = []
    parts: list[str] = []
    pos = 0
    for wl in links:
        parts.append(text[pos:wl.start])
        res = resolve_wikilink(store, current_node_id, wl)
        idx = len(resolved)
        resolved.append(res)
        label = res.label(store)
        if res.status == "broken":
            label = f"{label} [?]"
        elif res.status == "ambiguous":
            label = f"{label} [{len(res.candidates)} matches]"
        parts.append(f"[{_escape_md_label(label)}]({WIKI_SCHEME}{idx})")
        pos = wl.end
    parts.append(text[pos:])
    return "".join(parts), resolved


def extract_document_links(store: Store, current_node_id: int, text: str) -> list[DocLink]:
    """Return every link in `text` (both wiki links and standard Markdown links)
    in document order, ignoring code blocks and inline code spans."""
    rewritten, resolved = rewrite_for_tui(store, current_node_id, text)
    tokens = _MD_SCAN.parse(rewritten)
    out: list[DocLink] = []
    for tok in tokens:
        if tok.type != "inline" or not tok.children:
            continue
        children = tok.children
        i = 0
        while i < len(children):
            c = children[i]
            if c.type == "link_open":
                href = str(c.attrGet("href") or "")
                label_parts: list[str] = []
                i += 1
                while i < len(children) and children[i].type != "link_close":
                    if children[i].type in ("text", "code_inline", "softbreak"):
                        label_parts.append(" " if children[i].type == "softbreak" else children[i].content)
                    i += 1
                label = "".join(label_parts).strip() or href
                if href.startswith(WIKI_SCHEME):
                    widx = int(href[len(WIKI_SCHEME):])
                    res = resolved[widx]
                    out.append(DocLink(kind="wiki", label=res.label(store), href=href, resolved=res))
                elif href.startswith("#"):
                    out.append(DocLink(kind="anchor", label=label, href=href))
                elif "://" in href or href.startswith("mailto:"):
                    out.append(DocLink(kind="url", label=label, href=href))
                else:
                    out.append(DocLink(kind="other", label=label, href=href))
            i += 1
    return out


# ---- backlinks & integrity check --------------------------------------------

def _candidate_texts(store: Store, db: Any = None) -> Iterator[tuple[int, int | None, str | None, str]]:
    """Yield `(node_id, field_def_id, field_name, text)` for every live node's
    notes and `text`-kind fields that contain `[[`."""
    reader = db or store
    idx = store.index
    for r in reader.read("SELECT id, notes FROM node WHERE deleted_at IS NULL AND branch_id IS NULL AND notes LIKE '%[[%'"):
        nid = r["id"]
        if idx.is_live(nid):
            yield nid, None, None, r["notes"]
    for r in reader.read(
        "SELECT fv.node_id, fv.field_def_id, fd.name AS field_name, fv.value_text "
        "FROM field_value fv JOIN field_def fd ON fd.id = fv.field_def_id "
        "WHERE fd.kind = 'text' AND fv.value_text LIKE '%[[%'"
    ):
        nid = r["node_id"]
        if idx.is_live(nid):
            yield nid, r["field_def_id"], r["field_name"], r["value_text"]


def backlinks(store: Store, target_node_id: int) -> list[Backlink]:
    """Return live nodes (and optional text fields) that have a resolved wiki
    link pointing to `target_node_id`, in tree order (excluding self-links)."""
    if not store.index.is_live(target_node_id):
        return []
    seen: set[tuple[int, int | None]] = set()
    found: list[Backlink] = []
    for src_id, fdef_id, fname, text in _candidate_texts(store):
        if src_id == target_node_id:
            continue
        key = (src_id, fdef_id)
        if key in seen:
            continue
        for wl in iter_wikilinks(text):
            res = resolve_wikilink(store, src_id, wl)
            if res.status == "ok" and res.node_id == target_node_id:
                seen.add(key)
                found.append(Backlink(source_id=src_id, field_def_id=fdef_id, field_name=fname))
                break
    found.sort(key=lambda b: (store.index.order_key(b.source_id), b.field_def_id or 0))
    return found


def find_broken_wikilinks(store: Store, db: Any = None) -> list[tuple[int, str]]:
    """Return `(source_node_id, raw_link)` for every broken wiki link in live
    nodes' notes and `text` fields."""
    broken: list[tuple[int, str]] = []
    for src_id, _, _, text in _candidate_texts(store, db=db):
        for wl in iter_wikilinks(text):
            res = resolve_wikilink(store, src_id, wl)
            if res.status == "broken":
                broken.append((src_id, wl.raw))
    return broken
