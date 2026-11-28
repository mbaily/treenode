"""Web UI & sync API for a treenode database: Starlette + Svelte 5 PWA + DaisyUI.

Runs as its own process alongside any number of TUI sessions on the same
file (see Store: simultaneous editing). Direct browser visits serve the
Svelte 5 local-first PWA (`spa.html`) backed by `/api/sync/*` (with inline
server bootstrap for zero-flicker Frame-1 rendering and optional IndexedDB
offline caching). Legacy htmx fragment routes remain supported for
compatibility and direct HTTP tests.
"""

import asyncio
import html
import json
import re
import secrets
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from jinja2 import Environment, FileSystemLoader, select_autoescape
from markdown_it import MarkdownIt
from markupsafe import Markup
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, Response
from starlette.middleware import Middleware
from starlette.middleware.gzip import GZipMiddleware
from starlette.routing import Mount, Route
from starlette.staticfiles import StaticFiles

from treenode.core import check as checkmod
from treenode.core import fields as F
from treenode.core import ops
from treenode.core import sync as S
from treenode.core import typesys as T
from treenode.core import versioning as V
from treenode.core import wikilinks
from treenode.core.fields import Kind
from treenode.core.fuzzy import fuzzy_search_nodes
from treenode.core.query import QUERY_HELP_LINES, QueryError, combine_tag_query, resolve_node_ref, run_query
from treenode.core.rollup import rollups
from treenode.core.sheet import MAX_COLS, MAX_ROWS, Sheet, format_coord, index_to_col, parse_coord
from treenode.core.store import Store
from treenode.core.tagops import all_tags
from treenode.core.tags import normalize_tag
from treenode.db.connection import backup as db_backup
from treenode.db.schema import SCHEMA_VERSION
from treenode.errors import NotFoundError, ReadOnlyError, TreenodeError, ValidationError
from treenode.io import FORMATS as IO_FORMATS, export_text as io_export_text, import_text as io_import_text
from treenode.web.pwa import manifest_response, sw_response

COOKIE = "tn_sid"
MAX_TREE_ROWS = 3000
MAX_RESULTS = 200
POLL_SECONDS = 2

TEMPLATES = Path(__file__).parent / "templates"
STATIC = Path(__file__).parent / "static"


@dataclass
class WebSession:
    sid: str
    expanded: set[int]
    selection: set[int] = field(default_factory=set)
    current: int | None = None
    hoist: int | None = None
    wrap: bool = False


ROLLUP_OPTIONS = ("none", "sum", "count", "avg", "min", "max")


class WebState:
    """One database's web state: the Store and per-browser view state.
    (Several of these run side by side, one per mounted database: see
    treenode.web.server.)"""

    def __init__(self, store: Store | None, default_currency: str = "AUD"):
        self.store = store
        self.default_currency = default_currency
        self.generation = 1 if store is not None else 0
        self.sessions: dict[str, WebSession] = {}
        self.lock = asyncio.Lock()

    def session(self, sid: str) -> WebSession:
        ws = self.sessions.get(sid)
        if ws is None:
            initial: set[int] = set()
            if self.store is not None:
                initial = {r["id"] for r in self.store.read("SELECT id FROM node WHERE expanded = 1")}
            ws = self.sessions[sid] = WebSession(sid, initial)
        return ws


# ---- helpers ------------------------------------------------------------------------

env = Environment(loader=FileSystemLoader(TEMPLATES), autoescape=select_autoescape(["html"]))


def _local(ts: str | None) -> str:
    if not ts:
        return ""
    try:
        return datetime.fromisoformat(ts).astimezone().strftime("%Y-%m-%d %H:%M")
    except ValueError:
        return ts


env.filters["local"] = _local

_MD = MarkdownIt("commonmark", {"html": False}).enable(["table", "strikethrough"])
_orig_link_open = _MD.renderer.rules.get("link_open")
_orig_heading_open = _MD.renderer.rules.get("heading_open")


def _wikilink_inline_rule(state, silent: bool) -> bool:
    pos = state.pos
    src = state.src
    if pos + 4 > state.posMax or src[pos:pos + 2] != "[[":
        return False
    line_end = src.find("\n", pos + 2, state.posMax)
    limit = state.posMax if line_end == -1 else line_end
    close = src.find("]]", pos + 2, limit)
    if close == -1:
        return False
    # Do not swallow an inner `[[`
    if src.find("[[", pos + 2, close) != -1:
        return False
    inner = src[pos + 2:close]
    wl = wikilinks.parse_wikilink_inner(inner, raw=src[pos:close + 2], start=pos, end=close + 2)
    if wl is None:
        return False
    if not silent:
        tok = state.push("wikilink", "", 0)
        tok.meta = {"link": wl}
    state.pos = close + 2
    return True


_MD.inline.ruler.before("link", "wikilink", _wikilink_inline_rule)


def _render_wikilink(tokens, idx, options, env_dict) -> str:
    wl = tokens[idx].meta["link"]
    store = env_dict.get("store")
    node_id = env_dict.get("node_id")
    if store is None or node_id is None:
        return html.escape(wl.raw)
    res = wikilinks.resolve_wikilink(store, node_id, wl)
    label = html.escape(res.label(store))
    if res.status == "ok" and res.node_id is not None:
        scroll_attr = (
            f' data-md-scroll="{html.escape(wikilinks.heading_slug(res.heading), quote=True)}"'
            if res.heading
            else ""
        )
        return (
            f'<a class="tn-wikilink" hx-get="node/{res.node_id}" hx-target="#panel" '
            f'hx-swap="outerHTML" hx-push-url="true" href="node/{res.node_id}"{scroll_attr}>'
            f"{label}</a>"
        )
    if res.status == "self_anchor" and res.heading:
        sl = html.escape(wikilinks.heading_slug(res.heading), quote=True)
        return f'<a class="tn-wikilink" href="#{sl}" data-md-jump="{sl}">{label}</a>'
    if res.status == "ambiguous":
        paths = ", ".join(store.index.path(c) for c in res.candidates if store.index.is_live(c))
        title = html.escape(f"Ambiguous link: {paths}", quote=True)
        return f'<span class="tn-wikilink-ambiguous" title="{title}">{label}</span>'
    title = html.escape(f"Unresolved link: {wl.raw}", quote=True)
    return f'<span class="tn-wikilink-broken" title="{title}">{label}</span>'


_MD.renderer.rules["wikilink"] = _render_wikilink


def _render_heading_open(tokens, idx, options, env_dict):
    text = ""
    if idx + 1 < len(tokens) and tokens[idx + 1].type == "inline":
        tok = tokens[idx + 1]
        if tok.children:
            text = "".join(
                " " if c.type == "softbreak" else c.content
                for c in tok.children
                if c.type in ("text", "code_inline", "softbreak")
            )
        else:
            text = tok.content
    base = wikilinks.heading_slug(text)
    if base:
        used = env_dict.setdefault("_heading_slugs", {})
        count = used.get(base, 0)
        used[base] = count + 1
        slug_val = f"{base}-{count}" if count else base
        tokens[idx].attrSet("data-md-heading", slug_val)
    if _orig_heading_open is not None:
        return _orig_heading_open(tokens, idx, options, env_dict)
    return _MD.renderer.renderToken(tokens, idx, options, env_dict)


_MD.renderer.rules["heading_open"] = _render_heading_open


def _render_link_open(tokens, idx, options, env_dict):
    href = tokens[idx].attrGet("href") or ""
    if href.startswith(("http://", "https://")):
        tokens[idx].attrSet("target", "_blank")
        tokens[idx].attrSet("rel", "noopener noreferrer")
    elif href.startswith("#") and len(href) > 1:
        tokens[idx].attrSet("data-md-jump", wikilinks.heading_slug(href[1:]))
    if _orig_link_open is not None:
        return _orig_link_open(tokens, idx, options, env_dict)
    return _MD.renderer.renderToken(tokens, idx, options, env_dict)


_MD.renderer.rules["link_open"] = _render_link_open


def _markdown(text: str | None, *, store: Store | None = None, node_id: int | None = None) -> Markup:
    if not text:
        return Markup("")
    md_env: dict[str, Any] = {}
    if store is not None and node_id is not None:
        md_env["store"] = store
        md_env["node_id"] = node_id
    return Markup(_MD.render(text, md_env))


env.filters["markdown"] = _markdown


def render(name: str, **ctx: Any) -> str:
    return env.get_template(name).render(**ctx)


class Ctx:
    """Per-request context handed to handlers."""

    def __init__(self, request: Request, state: WebState, ws: WebSession):
        self.request = request
        self.state = state
        self.store = state.store
        self.ws = ws

    async def form(self) -> dict[str, Any]:
        f = await self.request.form()
        out: dict[str, Any] = {}
        for k, v in f.multi_items():
            if isinstance(v, str):
                out[k] = v
        return out

    def int_param(self, name: str) -> int:
        try:
            return int(self.request.path_params[name])
        except (KeyError, ValueError):
            raise NotFoundError(f"bad {name}") from None


def _parse_int(raw: Any, label: str = "value") -> int:
    try:
        return int(raw)
    except (TypeError, ValueError):
        raise ValidationError(f"invalid {label}") from None


_PREFIX_RE = re.compile(r"^(/[A-Za-z0-9._~-]+)*$")


def url_prefix(request: Request) -> str:
    """Public path prefix ('' or e.g. '/treenode_web'): X-Forwarded-Prefix from
    the reverse proxy (the server only listens on loopback), else uvicorn's
    --root-path. All page URLs are relative to <base href="{prefix}/">."""
    if "tn_prefix" in request.scope:  # set by the multi-database dispatcher
        return request.scope["tn_prefix"]
    for cand in (request.headers.get("x-forwarded-prefix"), request.scope.get("root_path")):
        if cand:
            cand = cand.rstrip("/")
            if _PREFIX_RE.match(cand):
                return cand
    return ""


def poll_div(state: "WebState", oob: bool = False) -> str:
    version = state.store.version if state.store is not None else 0
    return render("poll.html", version=version, generation=state.generation,
                  seconds=POLL_SECONDS, oob=oob)


def toast(ctx: Ctx, message: str, error: bool = False, changed: bool = True,
          status: int = 200) -> HTMLResponse:
    body = render("toast.html", message=message, error=error)
    headers = {"HX-Retarget": "#toast", "HX-Reswap": "innerHTML"}
    if changed:
        headers["HX-Trigger"] = "changed"
        body += poll_div(ctx.state, oob=True)
    return HTMLResponse(body, status_code=status, headers=headers)


def same_origin(request: Request) -> bool:
    origin = request.headers.get("origin") or request.headers.get("referer")
    if not origin:
        return True
    return urlsplit(origin).netloc == request.headers.get("host", "")


Handler = Callable[[Ctx], Awaitable[Response]]


def endpoint(state: WebState, fn: Handler, *, mutating: bool = False) -> Callable[[Request], Awaitable[Response]]:
    async def run(request: Request) -> Response:
        sid = request.cookies.get(COOKIE)
        new_cookie = not sid or len(sid) > 64 or not sid.isalnum()
        if new_cookie:
            sid = secrets.token_hex(16)
        wants_json = (
            request.url.path.startswith("/api/")
            or "application/json" in request.headers.get("accept", "")
        )
        if request.method == "POST":
            # CSRF: htmx sends HX-Request, JSON PWA client sends X-Requested-With: treenode
            # (both are custom headers requiring a CORS preflight cross-site) + same-origin check
            has_csrf_hdr = (
                request.headers.get("hx-request") == "true"
                or request.headers.get("x-requested-with") == "treenode"
            )
            if not has_csrf_hdr or not same_origin(request):
                if wants_json:
                    return JSONResponse({"ok": False, "error": "forbidden"}, status_code=403)
                return HTMLResponse("forbidden", status_code=403)
        async with state.lock:
            ws = state.session(sid)
            store = state.store
            ctx = Ctx(request, state, ws)
            if store is None:
                if getattr(fn, "no_db_ok", False):
                    response = await fn(ctx)
                elif wants_json:
                    response = JSONResponse({"ok": False, "error": "no database open"}, status_code=503)
                else:
                    response = toast(ctx, "No database is open — run: treenode-ctl add PATH",
                                     error=True, changed=False)
            else:
                store.sync()
                try:
                    with store.as_session("web:" + sid):
                        response = await fn(ctx)
                except TreenodeError as e:
                    if wants_json:
                        code = 403 if isinstance(e, ReadOnlyError) and request.url.path.startswith("/api/") else 400
                        response = JSONResponse({"ok": False, "error": str(e)}, status_code=code)
                    else:
                        response = toast(ctx, str(e), error=True)
        if new_cookie:
            response.set_cookie(COOKIE, sid, max_age=10 * 365 * 24 * 3600, httponly=True,
                                samesite="strict", path=url_prefix(request) + "/")
        response.headers["Cache-Control"] = "no-store"
        return response
    run.__name__ = fn.__name__
    return run


# ---- view models ---------------------------------------------------------------------

_SAFE_COLOR = __import__("re").compile(r"^#?[A-Za-z0-9]{1,30}$")


def safe_color(c: str | None) -> str | None:
    """Type colours go into a style attribute: allow names and hex only."""
    return c if c and _SAFE_COLOR.match(c) else None


def safe_url(u: str | None) -> str | None:
    """Only allow safe URL schemes in rendered <a href> links."""
    if not u:
        return None
    s = u.strip()
    return s if urlsplit(s).scheme.lower() in ("http", "https", "mailto", "ftp") else None


def hoist_context(ctx: Ctx) -> dict | None:
    ws, idx = ctx.ws, ctx.store.index
    if ws.hoist is None:
        return None
    if not idx.is_live(ws.hoist):
        ws.hoist = None
        return None
    h = ws.hoist
    return {
        "id": h,
        "name": idx.get(h).name,
        "full_path": idx.path(h),
        "path": [{"id": a, "name": idx.get(a).name} for a in reversed(idx.ancestors(h))],
    }


def _parse_wrap_param(val: str) -> bool:
    return val.strip().lower() in ("1", "true", "yes", "on")


def _home_query(ctx: Ctx) -> str:
    """Canonical query string for the current home view's hoist/wrap state."""
    ws = ctx.ws
    if ws.hoist is not None and (ctx.store is None or not ctx.store.index.is_live(ws.hoist)):
        ws.hoist = None
    params: list[str] = []
    if ws.hoist is not None:
        params.append(f"hoist={ws.hoist}")
    if ws.wrap:
        params.append("wrap=1")
    return "&".join(params)


def home_url(ctx: Ctx) -> str:
    """Relative home URL (for <base href> links and HX-Location)."""
    q = _home_query(ctx)
    return f"home?{q}" if q else "home"


def _abs_home_url(ctx: Ctx, *, keep_root_path: bool = False) -> str:
    """Root-relative URL for HX-Push-Url / HX-Replace-Url (works under any mount prefix)."""
    prefix = url_prefix(ctx.request)
    path = f"{prefix}/home"
    if keep_root_path:
        cur = urlsplit(ctx.request.headers.get("hx-current-url", ""))
        if cur.path in (f"{prefix}/", prefix or "/"):
            path = f"{prefix}/"
    q = _home_query(ctx)
    return f"{path}?{q}" if q else path


def tree_rows(ctx: Ctx) -> tuple[list[dict], int]:
    store, ws = ctx.store, ctx.ws
    idx = store.index
    ws.selection &= {i for i in ws.selection if idx.is_live(i)}
    ws.expanded &= set(idx.entries)
    if ws.hoist is not None and not idx.is_live(ws.hoist):
        ws.hoist = None
    styles: dict[int, tuple[str | None, str | None, set[str]]] = {}
    rows: list[dict] = []
    total = 0
    cb_cache: dict = {}
    sh_cache: dict = {}
    active_branches = V.active_non_main_branches(store)
    stack = [(c, 0) for c in reversed(idx.children(ws.hoist))]
    while stack:
        nid, depth = stack.pop()
        total += 1
        e = idx.get(nid)
        has_kids = idx.has_children(nid)
        open_ = has_kids and nid in ws.expanded
        if len(rows) < MAX_TREE_ROWS:
            if e.type_id not in styles:
                styles[e.type_id] = (T.effective_icon(store, e.type_id),
                                     safe_color(T.effective_color(store, e.type_id)),
                                     T.default_tags(store, e.type_id))
            icon, color, ttags = styles[e.type_id]
            manual = {r["tag"] for r in store.read(
                "SELECT tag FROM node_tag WHERE node_id = ? AND source = 'manual'", (nid,))}
            rows.append({"id": nid, "depth": depth, "name": e.name, "has_kids": has_kids,
                         "open": open_, "icon": icon, "color": color,
                         "tags": sorted(manual | ttags), "selected": nid in ws.selection,
                         "checks": [(d.id, d.name, on) for d, on in ops.checkbox_states(store, nid, cb_cache)],
                         "sheets": [(d.id, d.name) for d in ops.spreadsheet_fields(store, nid, sh_cache)],
                         "branch": active_branches.get(nid),
                         "current": nid == ws.current})
        if open_:
            stack.extend((c, depth + 1) for c in reversed(idx.children(nid)))
    # every row reserves room for the most checkboxes any row has, so text
    # lines up between siblings and sits one indent step under its parent
    slots = max((len(r["checks"]) for r in rows), default=0)
    for r in rows:
        r["slots"] = slots
    return rows, total


INPUT_TYPES = {Kind.INTEGER: "number", Kind.FLOAT: "number", Kind.DATE: "date",
               Kind.DATETIME: "datetime-local", Kind.URL: "url"}


def _sheet_payload(sheet: Sheet, min_rows: int = 16, min_cols: int = 8) -> dict[str, Any]:
    ur, uc = sheet.used_bounds()
    num_rows = max(min_rows, ur + 4)
    num_cols = max(min_cols, uc + 2)
    evaluated = sheet.evaluate()
    return {
        "rows": num_rows,
        "cols": num_cols,
        "col_labels": [index_to_col(c) for c in range(num_cols)],
        "col_widths": sheet.col_widths,
        "cells": sheet.cells,
        "eval": {
            coord: {
                "display": ce.display,
                "is_formula": ce.is_formula,
                "is_number": ce.is_number,
                "is_error": ce.is_error,
            }
            for coord, ce in evaluated.items()
        },
        "summary": sheet.summary(),
    }


def _sheet_preview(sheet: Sheet, max_rows: int = 6, max_cols: int = 6) -> dict[str, Any] | None:
    ur, uc = sheet.used_bounds()
    if ur == 0 or uc == 0:
        return None
    pr = min(ur, max_rows)
    pc = min(uc, max_cols)
    evaluated = sheet.evaluate()
    grid = []
    for r in range(pr):
        row = []
        for c in range(pc):
            ce = evaluated.get(format_coord(r, c))
            row.append({
                "display": ce.display if ce else "",
                "is_number": ce.is_number if ce else False,
                "is_formula": ce.is_formula if ce else False,
                "is_error": ce.is_error if ce else False,
            })
        grid.append(row)
    return {
        "cols": [index_to_col(c) for c in range(pc)],
        "rows": grid,
        "truncated": ur > max_rows or uc > max_cols,
    }


def field_rows(store: Store, nid: int) -> list[dict]:
    vals = ops.node_values(store, nid)
    missing = {d.id for d in ops.missing_required(store, nid)}
    out = []
    for d in ops.node_fields(store, nid):
        v = vals.get(d.id)
        has = d.id in vals
        if not has:
            raw = ""
        elif d.kind is Kind.DATETIME:
            raw = v.astimezone().strftime("%Y-%m-%dT%H:%M")
        elif d.kind is Kind.NODE_LINK:
            raw = store.index.path(v) if store.index.is_live(v) else f"#{v}"
        else:
            raw = F.canonical_text(d.kind, v)
        if has and d.kind is Kind.NODE_LINK:
            if store.index.is_live(v):
                shown = store.index.path(v)
            elif v in store.index and store.index.is_in_inactive_branch(v):
                bname = V.inactive_branch_label(store, v) or "inactive"
                shown = f"{store.index.get(v).name} (in branch '{bname}')"
            else:
                shown = f"#{v} (not in tree)"
        elif d.kind is Kind.SPREADSHEET:
            shown = v.summary() if isinstance(v, Sheet) else "empty sheet"
        else:
            shown = F.format_value(d.kind, v) if has else ""
        sheet_preview = _sheet_preview(v) if d.kind is Kind.SPREADSHEET and isinstance(v, Sheet) else None
        source = "ad-hoc" if d.is_adhoc else T.get_type(store, d.owner_id).name
        out.append({"d": d, "kind": d.kind.value, "has": has, "raw": raw, "shown": shown,
                    "value": v, "input": INPUT_TYPES.get(d.kind, "text"),
                    "step": "1" if d.kind is Kind.INTEGER else "any",
                    "missing": d.id in missing, "source": source,
                    "sheet_preview": sheet_preview,
                    "safe_url": safe_url(raw) if has and d.kind is Kind.URL else None,
                    "link_live": has and d.kind is Kind.NODE_LINK and store.index.is_live(v)})
    return out


def only_selected(ctx: "Ctx") -> dict | None:
    """The selected node when exactly one is selected (for 'add child')."""
    sel = [i for i in ctx.ws.selection if ctx.store.index.is_live(i)]
    if len(sel) != 1:
        return None
    return {"id": sel[0], "name": ctx.store.index.get(sel[0]).name, "path": ctx.store.index.path(sel[0])}


def bars_context(ctx: "Ctx") -> dict:
    """What the selection bars show."""
    sel = [i for i in ctx.ws.selection if ctx.store.index.is_live(i)]
    return {"selected": len(ctx.ws.selection), "only": only_selected(ctx),
            "types": type_options(ctx.store) if sel else [],
            "kinds": [k.value for k in Kind] if sel else [],
            "custom": ops.adhoc_field_names(ctx.store, sel) if sel else []}


def type_options(store: Store) -> list[dict]:
    out = []
    for t in T.all_types(store):
        chain = T.type_chain(store, t.id)
        out.append({"id": t.id, "name": t.name, "label": " / ".join(x.name for x in chain)})
    out.sort(key=lambda o: o["label"].casefold())
    return out


def _safe_inline_json(obj: Any) -> str:
    return (
        json.dumps(obj, ensure_ascii=False, separators=(",", ":"))
        .replace("<", "\\u003c")
        .replace(">", "\\u003e")
        .replace("&", "\\u0026")
    )


def panel(ctx: Ctx, url: str, template: str, **kw: Any) -> HTMLResponse:
    """A view in the main pane. Direct browser visits get the Svelte 5 PWA shell;
    htmx/legacy requests get the fragment."""
    h = ctx.request.headers
    is_hx = h.get("hx-request") == "true" and h.get("hx-history-restore-request") != "true"
    if not is_hx and "text/html" in h.get("accept", ""):
        store = ctx.store
        title = "no database" if store is None else (store.path.name if store.path else "memory")
        prefix = url_prefix(ctx.request)
        is_multi = bool(ctx.request.scope.get("tn_multi"))
        root_prefix = ctx.request.scope.get("tn_root_prefix", prefix) if is_multi else prefix
        bootstrap_json: str | None = None
        if store is not None and len(store.index.entries) <= 2000:
            snap = S.get_full_snapshot(store, default_currency=ctx.state.default_currency)
            snap["title"] = title
            snap["generation"] = ctx.state.generation
            snap["db_key"] = f"mount:{prefix.rsplit('/', 1)[-1]}" if is_multi else "single"
            raw = _safe_inline_json(snap)
            if len(raw) <= 524_288:
                bootstrap_json = raw
        return HTMLResponse(
            render(
                "spa.html",
                base=prefix + "/",
                root_prefix=root_prefix,
                mode="multi" if is_multi else "single",
                title=title,
                readonly=bool(store and store.readonly),
                missing=None,
                error=None,
                bootstrap_json=bootstrap_json,
            )
        )
    inner = render(template, url=url, **kw)
    wrapper = Markup(render("panel.html", url=url, inner=Markup(inner)))
    if is_hx:
        return HTMLResponse(wrapper)
    store = ctx.store
    if store is None:
        title = "no database"
    else:
        title = store.path.name if store.path else "memory"
    return HTMLResponse(render("base.html", title=title, readonly=bool(store and store.readonly),
                               state=ctx.state, poll_seconds=POLL_SECONDS,
                               base=url_prefix(ctx.request) + "/", panel=wrapper))


# ---- pages & fragments ----------------------------------------------------------------

def build_routes(state: WebState) -> list[Route]:
    def get(path: str, fn: Handler) -> Route:
        return Route(path, endpoint(state, fn), methods=["GET"])

    def post(path: str, fn: Handler) -> Route:
        return Route(path, endpoint(state, fn, mutating=True), methods=["POST"])

    async def index(ctx: Ctx) -> Response:
        store = ctx.store
        if store is None:
            return panel(ctx, "nodb", "nodb.html")
        wanted = ctx.request.query_params.get("node", "")
        if wanted.isdigit() and store.index.is_live(int(wanted)):  # direct link to a node
            ctx.ws.expanded |= set(store.index.ancestors(int(wanted)))
            return node_panel(ctx, int(wanted))
        return await home(ctx)

    index.no_db_ok = True  # type: ignore[attr-defined]

    async def nodb(ctx: Ctx) -> Response:
        if ctx.store is not None:
            return await home(ctx)
        return panel(ctx, "nodb", "nodb.html")

    nodb.no_db_ok = True  # type: ignore[attr-defined]

    async def home(ctx: Ctx) -> Response:
        """The main view: the tree."""
        qp = ctx.request.query_params
        h = ctx.request.headers
        is_hx = h.get("hx-request") == "true"
        is_history_restore = h.get("hx-history-restore-request") == "true"
        is_panel_refresh = is_hx and not is_history_restore and h.get("hx-trigger") == "panel"
        authoritative_url = (not is_hx) or is_history_restore

        idx = ctx.store.index
        if qp.get("unhoist") or qp.get("hoist") == "0":
            ctx.ws.hoist = None
        elif (hv := qp.get("hoist", "")).isdigit():
            hid = int(hv)
            if idx.is_live(hid):
                ctx.ws.hoist = hid
                ctx.ws.expanded.add(hid)
                ctx.ws.current = hid
                ctx.ws.selection.discard(hid)
            elif authoritative_url:
                ctx.ws.hoist = None
        elif authoritative_url:
            ctx.ws.hoist = None

        if "wrap" in qp:
            ctx.ws.wrap = _parse_wrap_param(qp["wrap"])
        elif authoritative_url:
            ctx.ws.wrap = False

        rev = qp.get("reveal", "")
        if rev.isdigit():
            nid = int(rev)
            if idx.is_live(nid):
                ctx.ws.current = nid
                ctx.ws.expanded |= set(idx.ancestors(nid))
                if (ctx.ws.hoist is not None and nid != ctx.ws.hoist
                        and ctx.ws.hoist not in idx.ancestors(nid)):
                    ctx.ws.hoist = None

        rows, total = tree_rows(ctx)
        resp = panel(ctx, "home", "home.html", rows=rows, total=total, shown=len(rows),
                     indent=1.25, hoist=hoist_context(ctx), wrap=ctx.ws.wrap, **bars_context(ctx))
        if is_hx and not is_history_restore:
            if is_panel_refresh:
                cur = urlsplit(h.get("hx-current-url", ""))
                if cur.query != _home_query(ctx):
                    resp.headers["HX-Replace-Url"] = _abs_home_url(ctx, keep_root_path=True)
            else:
                resp.headers["HX-Push-Url"] = _abs_home_url(ctx)
        return resp

    welcome = home  # old URL

    async def tree(ctx: Ctx) -> Response:
        if ctx.store is None:
            return HTMLResponse('<p class="opacity-60 p-2 text-sm">No database open.</p>')
        rows, total = tree_rows(ctx)
        return HTMLResponse(render("tree.html", rows=rows, total=total, shown=len(rows),
                                   indent=1.25, wrap=ctx.ws.wrap, **bars_context(ctx)))

    tree.no_db_ok = True  # type: ignore[attr-defined]

    async def poll(ctx: Ctx) -> Response:
        q = ctx.request.query_params
        try:
            v, g = int(q.get("v", "-1")), int(q.get("g", "-1"))
        except ValueError:
            v = g = -1
        if g != state.generation:  # another database was opened: reload the page
            return Response(status_code=204, headers={"HX-Refresh": "true"})
        current = ctx.store.version if ctx.store is not None else 0
        if v == current:
            return Response(status_code=204)
        return HTMLResponse(poll_div(state), headers={"HX-Trigger": "changed"})

    poll.no_db_ok = True  # type: ignore[attr-defined]

    # -- tree state (per browser) --
    async def toggle(ctx: Ctx) -> Response:
        nid = ctx.int_param("id")
        ctx.ws.expanded ^= {nid}
        return toast(ctx, "", changed=True)

    async def toggle_wrap(ctx: Ctx) -> Response:
        ctx.ws.wrap = not ctx.ws.wrap
        return toast(ctx, "", changed=True)

    async def expand_all(ctx: Ctx) -> Response:
        idx = ctx.store.index
        if ctx.ws.hoist is not None and idx.is_live(ctx.ws.hoist):
            ctx.ws.expanded |= {ctx.ws.hoist} | {
                i for i in idx.descendants(ctx.ws.hoist) if idx.has_children(i)
            }
        else:
            ctx.ws.expanded = {i for i in idx.walk() if idx.has_children(i)}
        return toast(ctx, "expanded all")

    async def collapse_all(ctx: Ctx) -> Response:
        idx = ctx.store.index
        if ctx.ws.hoist is not None and idx.is_live(ctx.ws.hoist):
            ctx.ws.expanded -= set(idx.descendants(ctx.ws.hoist))
            ctx.ws.expanded.add(ctx.ws.hoist)
        else:
            ctx.ws.expanded = set()
        return toast(ctx, "collapsed all")

    async def select(ctx: Ctx) -> Response:
        """Tick/untick: only the selection bars change (no full redraw, which
        made the page jump); the row highlight is toggled in the browser."""
        nid = ctx.int_param("id")
        if not ctx.store.index.is_live(nid):
            raise NotFoundError("node is not in the tree")
        ctx.ws.selection ^= {nid}
        bars = render("selbars.html", **bars_context(ctx))
        return HTMLResponse(f'<div id="sel-zone" hx-swap-oob="true">{bars}</div>',
                            headers={"HX-Retarget": "#toast", "HX-Reswap": "none"})

    async def select_clear(ctx: Ctx) -> Response:
        ctx.ws.selection.clear()
        return toast(ctx, "selection cleared")

    async def select_query(ctx: Ctx) -> Response:
        f = await ctx.form()
        q = (f.get("q") or "").strip()
        if not q:
            raise ValidationError("enter a query")
        ids = run_query(ctx.store, q)
        ctx.ws.selection |= set(ids)
        return toast(ctx, f"selected {len(ids)} node(s)")

    async def reveal(ctx: Ctx) -> Response:
        nid = ctx.int_param("id")
        idx = ctx.store.index
        if not idx.is_live(nid):
            raise NotFoundError("node is not in the tree")
        ctx.ws.expanded |= set(idx.ancestors(nid))
        resp = node_panel(ctx, nid)
        resp.headers["HX-Trigger"] = "current"
        return resp

    # -- node details --
    def node_panel(ctx: Ctx, nid: int) -> HTMLResponse:
        store = ctx.store
        if not store.index.is_live(nid):
            if nid in store.index and store.index.is_in_inactive_branch(nid):
                bname = V.inactive_branch_label(store, nid) or "inactive"
                return panel(ctx, f"node/{nid}", "gone.html",
                             message=f"This node is currently inside inactive branch '{bname}'.")
            return panel(ctx, f"node/{nid}", "gone.html")
        moved = ctx.ws.current != nid
        ctx.ws.current = nid
        node = store.get("node", nid)
        assert node is not None
        idx = store.index
        path = [{"id": a, "name": idx.get(a).name} for a in reversed(idx.ancestors(nid))]
        tags = ops.effective_tags(store, nid)
        manual = sorted(t for t, src in tags.items() if "manual" in src)
        ru = [r for r in rollups(store, nid) if r.count]
        children = [{"id": c, "name": idx.get(c).name} for c in idx.children(nid)]
        notes_html = _markdown(node["notes"], store=store, node_id=nid)
        bls = [
            {
                "id": b.source_id,
                "name": idx.get(b.source_id).name,
                "path": idx.path(b.source_id),
                "field": b.field_name,
            }
            for b in wikilinks.backlinks(store, nid)
        ]
        brs = V.list_branches(store, nid)
        active_branch = next((b.name for b in brs if b.is_active), V.MAIN_BRANCH)
        nsnaps = V.list_node_snapshots(store, nid)
        bm = store.read_one(
            "SELECT id FROM bookmark WHERE node_id = ? ORDER BY position, id LIMIT 1", (nid,)
        )
        resp = panel(ctx, f"node/{nid}", "details.html", node=node, path=path, full_path=idx.path(nid),
                     tags=sorted(tags.items()), manual=" ".join("#" + t for t in manual),
                     fields=field_rows(store, nid), types=type_options(store),
                     kinds=[k.value for k in Kind], rollups=ru, rollups_list=ROLLUP_OPTIONS,
                     children=children, notes_html=notes_html, backlinks=bls,
                     readonly=store.readonly, branches=brs, active_branch=active_branch,
                     node_snapshots=nsnaps, bookmark_id=bm["id"] if bm else None)
        if moved:  # highlight the new current row in the tree
            resp.headers["HX-Trigger"] = "current"
        return resp

    async def node_get(ctx: Ctx) -> Response:
        return node_panel(ctx, ctx.int_param("id"))

    def _parent_pos(ctx: Ctx, f: dict) -> tuple[int | None, int | None]:
        where = f.get("where", "child")
        ref = f.get("ref") or ""
        if not ref:
            return None, None
        rid = _parse_int(ref, "reference node")
        idx = ctx.store.index
        if not idx.is_live(rid):
            raise NotFoundError("node is not in the tree")
        if where == "child":
            return rid, None
        e = idx.get(rid)
        return e.parent_id, e.position + (1 if where == "after" else 0)

    async def node_new(ctx: Ctx) -> Response:
        f = await ctx.form()
        name = (f.get("name") or "").strip()
        parent, pos = _parent_pos(ctx, f)
        tid = _parse_int(f["type_id"], "type") if f.get("type_id") else None  # None: parent's child type
        nid = ops.create_node(ctx.store, name, parent, pos, type_id=tid)
        if parent is not None:
            ctx.ws.expanded.add(parent)
        ctx.ws.current = nid
        if f.get("where", "child") == "child":
            return toast(ctx, "")
        return toast(ctx, f"created {name!r}")

    async def node_rename(ctx: Ctx) -> Response:
        f = await ctx.form()
        ops.rename_node(ctx.store, ctx.int_param("id"), f.get("name") or "")
        return toast(ctx, "renamed")

    async def node_notes(ctx: Ctx) -> Response:
        f = await ctx.form()
        notes = (f.get("notes") or "").replace("\r\n", "\n")
        ops.set_notes(ctx.store, ctx.int_param("id"), notes)
        return toast(ctx, "notes saved")

    async def node_tags(ctx: Ctx) -> Response:
        nid = ctx.int_param("id")
        f = await ctx.form()
        want = [normalize_tag(t) for t in (f.get("tags") or "").split()]
        store = ctx.store
        have = [r["tag"] for r in store.read(
            "SELECT tag FROM node_tag WHERE node_id = ? AND source = 'manual'", (nid,))]
        with store.action("Edit tags"):
            ops.remove_manual_tags(store, [nid], [t for t in have if t not in want])
            ops.add_manual_tags(store, [nid], [t for t in want if t not in have])
        return toast(ctx, "tags saved")

    async def node_type(ctx: Ctx) -> Response:
        f = await ctx.form()
        tid = _parse_int(f.get("type_id") or 0, "type")
        ops.change_node_type(ctx.store, [ctx.int_param("id")], tid)
        return toast(ctx, f"type set to {T.get_type(ctx.store, tid).name}")

    def _field_def(ctx: Ctx, nid: int, did: int) -> F.FieldDef:
        for d in ops.node_fields(ctx.store, nid):
            if d.id == did:
                return d
        raise NotFoundError("field not found on this node")

    async def field_set(ctx: Ctx) -> Response:
        nid, did = ctx.int_param("id"), ctx.int_param("did")
        f = await ctx.form()
        raw = (f.get("value") or "").replace("\r\n", "\n")
        d = _field_def(ctx, nid, did)
        store = ctx.store
        if raw.strip() == "" and d.kind is not Kind.TEXT:
            ops.clear_field_value(store, nid, did)
            return toast(ctx, f"{d.name} cleared")
        if d.kind is Kind.NODE_LINK:
            text = raw.strip()
            if text.startswith("#") and text[1:].isdigit():
                target = int(text[1:])
            else:
                hits = resolve_node_ref(store, text)
                if len(hits) != 1:
                    raise ValidationError(f"{'no' if not hits else len(hits)} node(s) named {text!r}"
                                          " — use a path like A/B or #id")
                target = hits[0]
            ops.set_field_value(store, nid, did, target)
        else:
            if raw == "" and d.kind is Kind.TEXT:
                ops.clear_field_value(store, nid, did)
                return toast(ctx, f"{d.name} cleared")
            ops.set_field_value(store, nid, did, raw, default_currency=ctx.state.default_currency)
        return toast(ctx, f"{d.name} saved")

    async def field_toggle(ctx: Ctx) -> Response:
        nid, did = ctx.int_param("id"), ctx.int_param("did")
        d = _field_def(ctx, nid, did)
        if d.kind not in F.YES_NO_KINDS:
            raise ValidationError("not a yes/no field")
        cur = ops.node_values(ctx.store, nid).get(did)
        nxt = F.next_checkbox_state(cur, d.allow_cancelled) if d.kind is Kind.CHECKBOX else not bool(cur)
        ops.set_field_value(ctx.store, nid, did, nxt)
        return toast(ctx, "")

    async def field_clear(ctx: Ctx) -> Response:
        nid, did = ctx.int_param("id"), ctx.int_param("did")
        ops.clear_field_value(ctx.store, nid, did)
        return toast(ctx, "cleared")

    async def field_delete(ctx: Ctx) -> Response:
        nid, did = ctx.int_param("id"), ctx.int_param("did")
        d = _field_def(ctx, nid, did)
        if not d.is_adhoc:
            raise ValidationError("this field comes from the type — edit the type to remove it")
        ops.delete_field_def(ctx.store, did)
        return toast(ctx, f"deleted field {d.name!r}")

    async def field_promote(ctx: Ctx) -> Response:
        nid, did = ctx.int_param("id"), ctx.int_param("did")
        d = _field_def(ctx, nid, did)
        new = ops.promote_field(ctx.store, d.id)
        tname = T.get_type(ctx.store, ops.get_field_def(ctx.store, new).owner_id).name
        return toast(ctx, f"{d.name!r} is now a field of {tname}")

    async def field_move_pick(ctx: Ctx) -> Response:
        nid, did = ctx.int_param("id"), ctx.int_param("did")
        _field_def(ctx, nid, did)
        q = (ctx.request.query_params.get("q") or "").strip()
        idx = ctx.store.index
        ids = fuzzy_search_nodes(idx, q, exclude={nid})[:20] if q else []
        hits = [{"id": i, "name": idx.get(i).name, "path": idx.path(i)} for i in ids]
        return HTMLResponse(render("pick_field_move.html", hits=hits, q=q, nid=nid, did=did))

    async def field_move(ctx: Ctx) -> Response:
        nid, did = ctx.int_param("id"), ctx.int_param("did")
        d = _field_def(ctx, nid, did)
        f = await ctx.form()
        raw_target = (f.get("target") or "").strip()
        if not raw_target.isdigit():
            raise ValidationError("choose a target node")
        dst = int(raw_target)
        ops.move_field_to_node(ctx.store, nid, did, dst)
        dst_name = ctx.store.index.get(dst).name
        return toast(ctx, f"moved {d.name!r} to {dst_name}")

    def _parse_field_opts(f: dict[str, Any], kind: str) -> dict[str, Any]:
        rl = (f.get("rollup") or "").strip()
        opts: dict[str, Any] = {
            "required": bool(f.get("required")),
            "default_value": (f.get("default_value") or "").strip() or None,
            "min_value": (f.get("min_value") or "").strip() or None,
            "max_value": (f.get("max_value") or "").strip() or None,
            "regex": (f.get("regex") or "").strip() or None,
            "rollup": rl if rl and rl != "none" else None,
            "allow_cancelled": bool(f.get("allow_cancelled")) if kind == "checkbox" else False,
        }
        if kind == "enum":
            vals = [v.strip() for v in (f.get("enum_values") or "").split(",") if v.strip()]
            opts["enum_values"] = vals or None
        else:
            opts["enum_values"] = None
        return opts

    async def field_edit(ctx: Ctx) -> Response:
        nid, did = ctx.int_param("id"), ctx.int_param("did")
        d = _field_def(ctx, nid, did)
        if not d.is_adhoc:
            raise ValidationError("this field comes from the type — edit it under Types")
        f = await ctx.form()
        kind = (f.get("kind") or d.kind.value).strip()
        name = (f.get("name") or "").strip()
        opts = _parse_field_opts(f, kind)
        ops.update_field_def(ctx.store, did, name=name or d.name, kind=kind,
                             default_currency=ctx.state.default_currency, **opts)
        return toast(ctx, f"updated field {name or d.name!r}")

    async def field_add(ctx: Ctx) -> Response:
        nid = ctx.int_param("id")
        f = await ctx.form()
        kind = f.get("kind") or "string"
        opts: dict[str, Any] = {}
        if kind == "enum":
            vals = [v.strip() for v in (f.get("enum_values") or "").split(",") if v.strip()]
            if not vals:
                raise ValidationError("enum fields need allowed values (comma-separated)")
            opts["enum_values"] = vals
        elif kind == "checkbox" and f.get("allow_cancelled"):
            opts["allow_cancelled"] = True
        store = ctx.store
        with store.action(f"Add field {f.get('name')!r}"):
            did = ops.add_field_def(store, "node", nid, f.get("name") or "", kind, **opts)
            value = (f.get("value") or "").replace("\r\n", "\n").strip()
            if value:
                ops.set_field_value(store, nid, did, value,
                                    default_currency=ctx.state.default_currency)
        return toast(ctx, f"added field {f.get('name')!r}")

    # -- spreadsheet --
    def _sheet_field(ctx: Ctx) -> tuple[int, int, dict, F.FieldDef, Sheet]:
        nid, did = ctx.int_param("id"), ctx.int_param("did")
        store = ctx.store
        if not store.index.is_live(nid):
            raise NotFoundError("node is not in the tree")
        node = store.get("node", nid)
        assert node is not None
        d = _field_def(ctx, nid, did)
        if d.kind is not Kind.SPREADSHEET:
            raise ValidationError(f"{d.name!r} is not a spreadsheet field")
        v = ops.node_values(store, nid).get(did)
        sheet = v if isinstance(v, Sheet) else Sheet.empty()
        return nid, did, node, d, sheet

    async def _body_dict(ctx: Ctx) -> dict[str, Any]:
        ctype = ctx.request.headers.get("content-type", "")
        if "application/json" in ctype:
            try:
                data = await ctx.request.json()
            except ValueError as e:
                raise ValidationError(f"invalid JSON body: {e}") from e
            if not isinstance(data, dict):
                raise ValidationError("expected JSON object")
            return data
        return await ctx.form()

    def _sheet_dims(data: dict[str, Any]) -> tuple[int, int]:
        try:
            mr = int(data.get("min_rows", 16) or 16)
            mc = int(data.get("min_cols", 8) or 8)
        except (TypeError, ValueError):
            raise ValidationError("invalid grid dimensions") from None
        return max(16, min(2000, mr)), max(8, min(MAX_COLS, mc))

    def _sheet_json(ctx: Ctx, sheet: Sheet, *, message: str = "",
                    min_rows: int = 16, min_cols: int = 8) -> JSONResponse:
        return JSONResponse({
            "ok": True,
            "message": message,
            "version": ctx.store.version,
            "sheet": _sheet_payload(sheet, min_rows=min_rows, min_cols=min_cols),
        })

    async def sheet_get(ctx: Ctx) -> Response:
        nid, did = ctx.int_param("id"), ctx.int_param("did")
        store = ctx.store
        if not store.index.is_live(nid):
            if nid in store.index and store.index.is_in_inactive_branch(nid):
                bname = V.inactive_branch_label(store, nid) or "inactive"
                return panel(ctx, f"node/{nid}/sheet/{did}", "gone.html",
                             message=f"This node is currently inside inactive branch '{bname}'.")
            return panel(ctx, f"node/{nid}/sheet/{did}", "gone.html")
        try:
            _, _, node, d, sheet = _sheet_field(ctx)
        except (NotFoundError, ValidationError):
            return panel(
                ctx, f"node/{nid}/sheet/{did}", "gone.html",
                message="This spreadsheet field is no longer on this node (deleted, moved, or undone).",
                back_url=f"node/{nid}", back_label="Back to node details",
            )
        ctx.ws.current = nid
        idx = store.index
        path = [{"id": a, "name": idx.get(a).name} for a in reversed(idx.ancestors(nid))]
        payload = _sheet_payload(sheet)
        safe_json = (json.dumps(payload, ensure_ascii=False)
                     .replace("<", "\\u003c").replace(">", "\\u003e").replace("&", "\\u0026"))
        return panel(ctx, f"node/{nid}/sheet/{did}", "sheet.html",
                     node=node, field=d, path=path, readonly=store.readonly,
                     sheet=payload, sheet_json=safe_json)

    async def sheet_cell(ctx: Ctx) -> Response:
        nid, did, _, _, sheet = _sheet_field(ctx)
        data = await _body_dict(ctx)
        try:
            row = int(data["row"])
            col = int(data["col"])
        except (KeyError, TypeError, ValueError):
            raise ValidationError("invalid cell coordinate") from None
        raw = str(data.get("raw", "")).replace("\r\n", "\n")
        min_rows, min_cols = _sheet_dims(data)
        coord = format_coord(row, col)
        old = sheet.get_raw(row, col)
        if raw != old:
            new_sheet = sheet.set_cell(row, col, raw)
            label = f"Set {coord}" if raw else f"Clear {coord}"
            ops.update_sheet(ctx.store, nid, did, new_sheet, label=label)
            sheet = new_sheet
        return _sheet_json(ctx, sheet, min_rows=min_rows, min_cols=min_cols)

    async def sheet_clear_range(ctx: Ctx) -> Response:
        nid, did, _, _, sheet = _sheet_field(ctx)
        data = await _body_dict(ctx)
        try:
            r1, c1 = int(data["r1"]), int(data["c1"])
            r2, c2 = int(data["r2"]), int(data["c2"])
        except (KeyError, TypeError, ValueError):
            raise ValidationError("invalid range") from None
        format_coord(r1, c1)
        format_coord(r2, c2)
        min_rows, min_cols = _sheet_dims(data)
        new_sheet = sheet.clear_range(r1, c1, r2, c2)
        if new_sheet.cells != sheet.cells:
            lo_r, hi_r = sorted((r1, r2))
            lo_c, hi_c = sorted((c1, c2))
            span = (f"{format_coord(lo_r, lo_c)}:{format_coord(hi_r, hi_c)}"
                    if (lo_r != hi_r or lo_c != hi_c) else format_coord(lo_r, lo_c))
            ops.update_sheet(ctx.store, nid, did, new_sheet, label=f"Clear {span}")
            sheet = new_sheet
        return _sheet_json(ctx, sheet, message="cleared", min_rows=min_rows, min_cols=min_cols)

    async def sheet_paste(ctx: Ctx) -> Response:
        nid, did, _, _, sheet = _sheet_field(ctx)
        data = await _body_dict(ctx)
        try:
            row = int(data["row"])
            col = int(data["col"])
        except (KeyError, TypeError, ValueError):
            raise ValidationError("invalid destination coordinate") from None
        format_coord(row, col)
        block = data.get("block")
        if isinstance(block, str):
            try:
                block = json.loads(block)
            except json.JSONDecodeError as e:
                raise ValidationError(f"invalid paste block: {e}") from None
        if not isinstance(block, list) or not all(isinstance(r, list) for r in block):
            raise ValidationError("paste block must be a 2D list")
        clean_block = [[str(v) for v in r] for r in block]
        src_origin = None
        if data.get("src_row") is not None and data.get("src_col") is not None:
            try:
                src_origin = (int(data["src_row"]), int(data["src_col"]))
            except (TypeError, ValueError):
                raise ValidationError("invalid source coordinate") from None
        dest_end = None
        if data.get("end_row") is not None and data.get("end_col") is not None:
            try:
                dest_end = (int(data["end_row"]), int(data["end_col"]))
            except (TypeError, ValueError):
                raise ValidationError("invalid end coordinate") from None
            format_coord(*dest_end)
        min_rows, min_cols = _sheet_dims(data)
        new_sheet = sheet.paste_block(row, col, clean_block, src_origin=src_origin, dest_end=dest_end)
        if dest_end is not None and dest_end != (row, col):
            lo_r, hi_r = sorted((row, dest_end[0]))
            lo_c, hi_c = sorted((col, dest_end[1]))
            dest = f"{format_coord(lo_r, lo_c)}:{format_coord(hi_r, hi_c)}"
        else:
            dest = format_coord(row, col)
        if new_sheet != sheet:
            ops.update_sheet(ctx.store, nid, did, new_sheet, label=f"Paste at {dest}")
            sheet = new_sheet
        return _sheet_json(ctx, sheet, message=f"pasted at {dest}",
                           min_rows=min_rows, min_cols=min_cols)

    async def sheet_row_op(ctx: Ctx) -> Response:
        nid, did, _, _, sheet = _sheet_field(ctx)
        op = ctx.request.path_params["op"]
        data = await _body_dict(ctx)
        try:
            idx = int(data["index"])
        except (KeyError, TypeError, ValueError):
            raise ValidationError("invalid row index") from None
        min_rows, min_cols = _sheet_dims(data)
        if op == "insert":
            new_sheet = sheet.insert_row(idx)
            label = f"Insert row {idx + 1}"
        elif op == "delete":
            new_sheet = sheet.delete_row(idx)
            label = f"Delete row {idx + 1}"
        else:
            raise NotFoundError(op)
        if new_sheet != sheet:
            ops.update_sheet(ctx.store, nid, did, new_sheet, label=label)
            sheet = new_sheet
        return _sheet_json(ctx, sheet, message=label.lower(),
                           min_rows=min_rows, min_cols=min_cols)

    async def sheet_col_op(ctx: Ctx) -> Response:
        nid, did, _, _, sheet = _sheet_field(ctx)
        op = ctx.request.path_params["op"]
        data = await _body_dict(ctx)
        try:
            idx = int(data["index"])
        except (KeyError, TypeError, ValueError):
            raise ValidationError("invalid column index") from None
        min_rows, min_cols = _sheet_dims(data)
        cname = index_to_col(idx)
        if op == "insert":
            new_sheet = sheet.insert_col(idx)
            label = f"Insert column {cname}"
        elif op == "delete":
            new_sheet = sheet.delete_col(idx)
            label = f"Delete column {cname}"
        else:
            raise NotFoundError(op)
        if new_sheet != sheet:
            ops.update_sheet(ctx.store, nid, did, new_sheet, label=label)
            sheet = new_sheet
        return _sheet_json(ctx, sheet, message=label.lower(),
                           min_rows=min_rows, min_cols=min_cols)

    async def sheet_csv(ctx: Ctx) -> Response:
        _, _, node, d, sheet = _sheet_field(ctx)
        raw_mode = ctx.request.query_params.get("raw") == "1"
        body = sheet.to_csv(evaluated=not raw_mode)
        safe = re.sub(r"[^A-Za-z0-9._-]+", "_", f"{node['name']}-{d.name}").strip("_") or "sheet"
        return Response(
            body,
            media_type="text/csv; charset=utf-8",
            headers={"Content-Disposition": f'attachment; filename="{safe}.csv"'},
        )

    async def sheet_import_csv(ctx: Ctx) -> Response:
        nid, did, _, _, sheet = _sheet_field(ctx)
        data = await _body_dict(ctx)
        text = str(data.get("csv", ""))
        new_sheet = Sheet.from_csv(text)
        if new_sheet != sheet:
            ops.update_sheet(ctx.store, nid, did, new_sheet, label="Import CSV")
            sheet = new_sheet
        return _sheet_json(ctx, sheet, message=f"imported {sheet.summary()}")

    async def node_move(ctx: Ctx) -> Response:
        nid = ctx.int_param("id")
        how = ctx.request.path_params["how"]
        store = ctx.store
        match how:
            case "up" | "down":
                if not ops.shift_nodes(store, [nid], -1 if how == "up" else 1):
                    return toast(ctx, "can't move further", changed=False)
            case "indent":
                ops.indent_nodes(store, [nid])
                p = store.index.get(nid).parent_id
                if p is not None:
                    ctx.ws.expanded.add(p)
            case "outdent":
                ops.outdent_nodes(store, [nid])
            case _:
                raise NotFoundError(how)
        return toast(ctx, f"moved {how}")

    async def node_clone(ctx: Ctx) -> Response:
        nid = ctx.int_param("id")
        if not ctx.store.index.is_live(nid):
            raise NotFoundError("node not found")
        e = ctx.store.index.get(nid)
        (new,) = ops.clone_nodes(ctx.store, [nid], e.parent_id, e.position + 1)
        ctx.ws.current = new
        return toast(ctx, "cloned")

    async def node_delete(ctx: Ctx) -> Response:
        nid = ctx.int_param("id")
        ops.trash_nodes(ctx.store, [nid])
        resp = toast(ctx, "moved to trash")
        if re.search(rf"/node/{nid}(?:[/?#]|$)", ctx.request.headers.get("hx-current-url", "")):
            # deleted the node being viewed: flip the main pane back to the tree
            resp.headers["HX-Location"] = json.dumps(
                {"path": home_url(ctx), "target": "#panel", "swap": "outerHTML"})
            # no "changed" refresh as well: it would race the navigation and
            # re-show the deleted node's page
            del resp.headers["HX-Trigger"]
        if ctx.ws.current == nid:
            ctx.ws.current = None
        return resp

    async def selection_add_child(ctx: Ctx) -> Response:
        """Add a child under the selected node — only when exactly one is selected."""
        f = await ctx.form()
        only = only_selected(ctx)
        if only is None:
            raise ValidationError("select exactly one node to add a child under it")
        tid = _parse_int(f["type_id"], "type") if f.get("type_id") else None
        ops.create_node(ctx.store, f.get("name") or "", only["id"], type_id=tid)
        ctx.ws.expanded.add(only["id"])
        return toast(ctx, "")

    async def nodes_type(ctx: Ctx) -> Response:
        """Change the type of every selected node (one undo step)."""
        f = await ctx.form()
        ids = sorted(ctx.ws.selection)
        if not ids:
            raise ValidationError("nothing selected")
        if not f.get("type_id"):
            raise ValidationError("choose a type")
        tid = _parse_int(f["type_id"], "type")
        ops.change_node_type(ctx.store, ids, tid)
        return toast(ctx, f"{len(ids)} node(s) are now {T.get_type(ctx.store, tid).name}")

    async def nodes_field_add(ctx: Ctx) -> Response:
        """Add a custom field (optionally with a value) to every selected node."""
        f = await ctx.form()
        ids = sorted(ctx.ws.selection)
        if not ids:
            raise ValidationError("nothing selected")
        name = (f.get("name") or "").strip()
        kind = f.get("kind") or "string"
        opts: dict[str, Any] = {}
        if kind == "enum":
            opts["enum_values"] = [v.strip() for v in (f.get("enum_values") or "").split(",") if v.strip()]
            if not opts["enum_values"]:
                raise ValidationError("enum fields need allowed values (comma-separated)")
        elif kind == "checkbox" and f.get("allow_cancelled"):
            opts["allow_cancelled"] = True
        added, skipped = ops.add_adhoc_field_to_many(
            ctx.store, ids, name, kind, f.get("value") or None,
            default_currency=ctx.state.default_currency, **opts)
        msg = f"added field {name!r} to {added} node(s)"
        if skipped:
            msg += f"; {skipped} already had a field of that name"
        return toast(ctx, msg)

    async def nodes_field_delete(ctx: Ctx) -> Response:
        """Delete a custom field from every selected node that has it."""
        f = await ctx.form()
        ids = sorted(ctx.ws.selection)
        if not ids:
            raise ValidationError("nothing selected")
        name = (f.get("name") or "").strip()
        if not name:
            raise ValidationError("choose a field")
        n = ops.delete_adhoc_field_from_many(ctx.store, ids, name)
        return toast(ctx, f"deleted field {name!r} from {n} node(s)")

    async def nodes_delete(ctx: Ctx) -> Response:
        ids = sorted(ctx.ws.selection)
        if not ids:
            raise ValidationError("nothing selected")
        ops.trash_nodes(ctx.store, ids)
        ctx.ws.selection.clear()
        return toast(ctx, f"moved {len(ids)} node(s) to trash")

    async def selection_shift(ctx: Ctx) -> Response:
        direction = ctx.request.path_params["direction"]
        if direction not in ("up", "down"):
            raise NotFoundError(direction)
        if not ctx.ws.selection:
            raise ValidationError("nothing selected")
        if not ops.shift_nodes(ctx.store, ctx.ws.selection, -1 if direction == "up" else 1):
            return toast(ctx, "can't move further", changed=False)
        return toast(ctx, f"moved {direction}")

    async def nodes_move(ctx: Ctx) -> Response:
        f = await ctx.form()
        ids = sorted(ctx.ws.selection)
        if not ids:
            raise ValidationError("nothing selected")
        target = f.get("target") or ""
        parent = _parse_int(target, "target node") if target else None
        moved = ops.move_nodes(ctx.store, ids, parent)
        if parent is not None:
            ctx.ws.expanded.add(parent)
        ctx.ws.selection.clear()
        return toast(ctx, f"moved {len(moved)} node(s)")

    async def pick(ctx: Ctx) -> Response:
        q = (ctx.request.query_params.get("q") or "").strip()
        idx = ctx.store.index
        roots = idx.topmost(sorted(ctx.ws.selection)) if ctx.ws.selection else []
        exclude = set(roots)
        for r in roots:
            exclude.update(idx.descendants(r))
        ids = fuzzy_search_nodes(idx, q, exclude=exclude)[:30] if q else []
        hits = [{"id": i, "name": idx.get(i).name, "path": idx.path(i)} for i in ids]
        return HTMLResponse(render("pick.html", hits=hits, q=q))

    async def search(ctx: Ctx) -> Response:
        q = (ctx.request.query_params.get("q") or "").strip()
        idx = ctx.store.index
        error = None
        ids: list[int] = []
        if q.startswith("?"):
            try:
                ids = run_query(ctx.store, q[1:])
            except QueryError as e:
                error = str(e)
        elif q:
            ids = fuzzy_search_nodes(idx, q)
        hits = [{"id": i, "name": idx.get(i).name, "path": idx.path(i)} for i in ids[:MAX_RESULTS]]
        query_body = q[1:].strip() if q.startswith("?") else ""
        return HTMLResponse(render("search.html", hits=hits, total=len(ids), q=q, error=error,
                                   is_query=q.startswith("?") and bool(query_body),
                                   query_body=query_body, readonly=ctx.store.readonly,
                                   query_help=QUERY_HELP_LINES))

    # -- bookmarks & saved searches --
    async def bookmarks_page(ctx: Ctx) -> Response:
        store = ctx.store
        idx = store.index
        bms = []
        for r in store.read("SELECT * FROM bookmark ORDER BY position, id"):
            nid = r["node_id"]
            live = idx.is_live(nid)
            bms.append({
                "id": r["id"], "letter": r["letter"], "name": r["name"],
                "node_id": nid, "live": live,
                "path": idx.path(nid) if live else "",
            })
        searches = [dict(r) for r in store.read("SELECT * FROM saved_search ORDER BY position, id")]
        return panel(ctx, "bookmarks", "bookmarks.html", bookmarks=bms, searches=searches,
                     readonly=store.readonly)

    async def node_bookmark(ctx: Ctx) -> Response:
        nid = ctx.int_param("id")
        if not ctx.store.index.is_live(nid):
            raise NotFoundError("node is not in the tree")
        ops.set_bookmark(ctx.store, nid)
        return toast(ctx, f"bookmarked {ctx.store.index.get(nid).name!r}")

    async def bookmark_delete(ctx: Ctx) -> Response:
        bid = ctx.int_param("bid")
        if ctx.store.get("bookmark", bid) is None:
            raise NotFoundError("bookmark not found")
        ops.delete_bookmark(ctx.store, bid)
        return toast(ctx, "bookmark removed")

    async def bookmark_rename(ctx: Ctx) -> Response:
        bid = ctx.int_param("bid")
        if ctx.store.get("bookmark", bid) is None:
            raise NotFoundError("bookmark not found")
        f = await ctx.form()
        ops.rename_bookmark(ctx.store, bid, f.get("name") or "")
        return toast(ctx, "bookmark renamed")

    async def bookmark_shift(ctx: Ctx) -> Response:
        bid = ctx.int_param("bid")
        if ctx.store.get("bookmark", bid) is None:
            raise NotFoundError("bookmark not found")
        direction = ctx.request.path_params["direction"]
        if direction not in ("up", "down"):
            raise NotFoundError(direction)
        if not ops.shift_bookmark(ctx.store, bid, -1 if direction == "up" else 1):
            return toast(ctx, "can't move further", changed=False)
        return toast(ctx, f"moved bookmark {direction}")

    async def search_save(ctx: Ctx) -> Response:
        f = await ctx.form()
        name = (f.get("name") or "").strip()
        query = (f.get("query") or "").strip()
        if query.startswith("?"):
            query = query[1:].strip()
        if not query:
            raise ValidationError("query cannot be empty")
        hits = run_query(ctx.store, query)
        ops.save_search(ctx.store, name, query)
        return toast(ctx, f"saved search {name!r} ({len(hits)} match(es))")

    async def search_update(ctx: Ctx) -> Response:
        sid = ctx.int_param("sid")
        row = ctx.store.get("saved_search", sid)
        if row is None:
            raise NotFoundError("saved search not found")
        f = await ctx.form()
        name = (f.get("name") or "").strip()
        query = (f.get("query") or "").strip()
        if query.startswith("?"):
            query = query[1:].strip()
        if not query:
            raise ValidationError("query cannot be empty")
        run_query(ctx.store, query)
        with ctx.store.action("Edit saved search"):
            if name and name != row["name"]:
                ops.rename_search(ctx.store, sid, name)
            ops.save_search(ctx.store, name or row["name"], query)
        return toast(ctx, f"updated saved search {name or row['name']!r}")

    async def search_delete(ctx: Ctx) -> Response:
        sid = ctx.int_param("sid")
        if ctx.store.get("saved_search", sid) is None:
            raise NotFoundError("saved search not found")
        ops.delete_search(ctx.store, sid)
        return toast(ctx, "saved search deleted")

    async def search_select(ctx: Ctx) -> Response:
        sid = ctx.int_param("sid")
        row = ctx.store.get("saved_search", sid)
        if row is None:
            raise NotFoundError("saved search not found")
        ids = run_query(ctx.store, row["query"])
        ctx.ws.selection |= set(ids)
        return toast(ctx, f"selected {len(ids)} node(s) from {row['name']!r}")

    # -- trash --
    async def trash(ctx: Ctx) -> Response:
        idx = ctx.store.index
        items = []
        for r in ops.trash_items(ctx.store):
            parent = r["orig_parent_id"]
            items.append({"id": r["id"], "name": r["name"], "batch": r["deleted_batch"],
                          "below": len(idx.descendants(r["id"])), "when": r["deleted_at"],
                          "where": idx.path(parent) if parent is not None and idx.is_live(parent)
                          else "(top level)"})
        return panel(ctx, "trash", "trash.html", items=items)

    async def trash_restore(ctx: Ctx) -> Response:
        fb = ops.restore_nodes(ctx.store, [ctx.int_param("id")])
        return toast(ctx, "restored" + (" to top level" if fb else ""))

    async def trash_purge(ctx: Ctx) -> Response:
        ops.purge_nodes(ctx.store, [ctx.int_param("id")])
        return toast(ctx, "permanently deleted (undo still possible)")

    async def trash_empty(ctx: Ctx) -> Response:
        n = ops.empty_trash(ctx.store)
        return toast(ctx, f"purged {n} item(s)")

    # -- tags & types --
    async def tags(ctx: Ctx) -> Response:
        q = (ctx.request.query_params.get("q") or "").strip()
        error = None
        matched_count = None
        if q:
            try:
                ids = run_query(ctx.store, q)
                matched_count = len(ids)
                tag_counts = all_tags(ctx.store, node_ids=ids)
            except QueryError as e:
                error = str(e)
                tag_counts = {}
        else:
            tag_counts = all_tags(ctx.store)
        items = [
            {
                "tag": t,
                "count": c,
                "depth": t.count("/"),
                "query": combine_tag_query(t, q if q and not error else ""),
            }
            for t, c in tag_counts.items()
        ]
        saved = ctx.store.read("SELECT id, name, query FROM saved_search ORDER BY position, id")
        return panel(
            ctx,
            "tags",
            "tags.html",
            items=items,
            q=q,
            error=error,
            matched_count=matched_count,
            saved_searches=saved,
            query_help=QUERY_HELP_LINES,
            readonly=ctx.store.readonly,
        )

    async def types(ctx: Ctx) -> Response:
        store = ctx.store
        idx = store.index
        counts: dict[int, int] = {}
        for nid in idx.walk():
            tid_n = idx.get(nid).type_id
            counts[tid_n] = counts.get(tid_n, 0) + 1
        all_opts = type_options(store)
        rows = []
        stack = [(t.id, 0) for t in reversed(T.child_types(store, None))]
        while stack:
            tid, depth = stack.pop()
            t = T.get_type(store, tid)
            own_all = T.own_field_defs(store, "type", tid)
            own = [d for d in own_all if d.overrides_def_id is None]
            override_bases = {d.overrides_def_id for d in own_all if d.overrides_def_id is not None}
            eff_map = {d.id: d for d in T.effective_type_fields(store, tid)}
            inherited = []
            if t.parent_id is not None:
                for base in T.effective_type_fields(store, t.parent_id):
                    eff = eff_map.get(base.id, base)
                    inherited.append({
                        "base": base,
                        "eff": eff,
                        "from_type": T.get_type(store, base.owner_id).name,
                        "overridden": base.id in override_bases,
                    })
            subtree_ids = set(T.type_subtree(store, tid))
            valid_parents = [o for o in all_opts if o["id"] not in subtree_ids]
            n = counts.get(tid, 0)
            rows.append({"t": t, "depth": depth, "fields": own, "inherited": inherited,
                         "valid_parents": valid_parents, "count": n,
                         "icon": T.effective_icon(store, tid),
                         "color": safe_color(T.effective_color(store, tid)),
                         "tags": T.own_default_tags(store, tid)})
            stack.extend((c.id, depth + 1) for c in reversed(T.child_types(store, tid)))
        return panel(ctx, "types", "types.html", rows=rows, types=all_opts,
                     kinds=[k.value for k in Kind], rollups_list=ROLLUP_OPTIONS,
                     readonly=store.readonly)

    async def type_new(ctx: Ctx) -> Response:
        f = await ctx.form()
        parent = _parse_int(f.get("parent_id") or 1, "parent type")
        ops.create_type(ctx.store, f.get("name") or "", parent)
        return toast(ctx, f"created type {f.get('name')!r}")

    async def type_rename(ctx: Ctx) -> Response:
        f = await ctx.form()
        tid = ctx.int_param("id")
        name = (f.get("name") or "").strip()
        ops.rename_type(ctx.store, tid, name)
        return toast(ctx, f"renamed type to {name!r}")

    async def type_move(ctx: Ctx) -> Response:
        f = await ctx.form()
        tid = ctx.int_param("id")
        parent = _parse_int(f.get("parent_id") or 1, "parent type")
        ops.move_type(ctx.store, tid, parent)
        return toast(ctx, f"moved type under {T.get_type(ctx.store, parent).name!r}")

    async def type_shift(ctx: Ctx) -> Response:
        tid = ctx.int_param("id")
        direction = ctx.request.path_params["direction"]
        if direction not in ("up", "down"):
            raise NotFoundError(direction)
        t = T.get_type(ctx.store, tid)
        if t.builtin or t.parent_id is None:
            raise ValidationError("the built-in type cannot be moved")
        sibs = T.child_types(ctx.store, t.parent_id)
        ids = [s.id for s in sibs]
        pos = ids.index(tid)
        new_pos = pos - 1 if direction == "up" else pos + 1
        if new_pos < 0 or new_pos >= len(ids):
            return toast(ctx, "can't move further", changed=False)
        ops.move_type(ctx.store, tid, t.parent_id, new_pos)
        return toast(ctx, f"moved type {direction}")

    async def type_field(ctx: Ctx) -> Response:
        f = await ctx.form()
        tid = ctx.int_param("id")
        kind = (f.get("kind") or "string").strip()
        opts = _parse_field_opts(f, kind)
        ops.add_field_def(ctx.store, "type", tid, f.get("name") or "", kind,
                          default_currency=ctx.state.default_currency, **opts)
        return toast(ctx, f"added field {f.get('name')!r}")

    async def type_edit_field(ctx: Ctx) -> Response:
        f = await ctx.form()
        tid, did = ctx.int_param("id"), ctx.int_param("did")
        d = ops.get_field_def(ctx.store, did)
        if d.owner_kind != "type" or d.owner_id != tid or d.overrides_def_id is not None:
            raise NotFoundError("field not found on this type")
        kind = (f.get("kind") or d.kind.value).strip()
        name = (f.get("name") or "").strip()
        opts = _parse_field_opts(f, kind)
        ops.update_field_def(ctx.store, did, name=name or d.name, kind=kind,
                             default_currency=ctx.state.default_currency, **opts)
        return toast(ctx, f"updated field {name or d.name!r}")

    async def type_override_field(ctx: Ctx) -> Response:
        f = await ctx.form()
        tid, base_did = ctx.int_param("id"), ctx.int_param("did")
        base = ops.get_field_def(ctx.store, base_did)
        if f.get("reset"):
            ops.set_field_override(ctx.store, tid, base_did)
            return toast(ctx, f"reset override for {base.name!r}")
        opts = _parse_field_opts(f, base.kind.value)
        ops.set_field_override(ctx.store, tid, base_did, **opts)
        return toast(ctx, f"saved override for {base.name!r}")

    async def type_style(ctx: Ctx) -> Response:
        f = await ctx.form()
        tid = ctx.int_param("id")
        with ctx.store.action("Edit type"):
            ops.set_type_style(ctx.store, tid, icon=(f.get("icon") or "").strip() or None,
                               color=(f.get("color") or "").strip() or None)
            ops.set_type_default_tags(ctx.store, tid, (f.get("tags") or "").split())
        return toast(ctx, "type saved")

    async def type_child(ctx: Ctx) -> Response:
        f = await ctx.form()
        tid = ctx.int_param("id")
        child = _parse_int(f["child_type_id"], "child type") if f.get("child_type_id") else None
        ops.set_type_child_type(ctx.store, tid, child)
        what = T.get_type(ctx.store, child).name if child else "inherited / Node"
        return toast(ctx, f"new children of {T.get_type(ctx.store, tid).name}: {what}")

    async def type_delete_field(ctx: Ctx) -> Response:
        ops.delete_field_def(ctx.store, ctx.int_param("did"))
        return toast(ctx, "field deleted")

    async def type_delete(ctx: Ctx) -> Response:
        ops.delete_type(ctx.store, ctx.int_param("id"), reassign=True)
        return toast(ctx, "type deleted (its nodes now use the parent type)")

    # -- branches & snapshots --
    async def node_branch_create(ctx: Ctx) -> Response:
        nid = ctx.int_param("id")
        f = await ctx.form()
        name = (f.get("name") or "").strip()
        V.create_branch(ctx.store, nid, name, switch=True)
        return toast(ctx, f"created and switched to branch {name!r}")

    async def node_branch_switch(ctx: Ctx) -> Response:
        nid, bid = ctx.int_param("id"), ctx.int_param("bid")
        name = V.switch_branch(ctx.store, nid, bid)
        return toast(ctx, f"switched to branch {name!r}")

    def _require_node_branch(ctx: Ctx, nid: int, bid: int) -> dict:
        br = ctx.store.get("node_branch", bid)
        if br is None or br["node_id"] != nid:
            raise NotFoundError("branch not found on this node")
        return br

    def _require_node_snapshot(ctx: Ctx, nid: int, sid: int) -> dict:
        srow = ctx.store.get("node_snapshot", sid)
        if srow is None or srow["node_id"] != nid:
            raise NotFoundError("snapshot not found on this node")
        return srow

    async def node_branch_rename(ctx: Ctx) -> Response:
        nid, bid = ctx.int_param("id"), ctx.int_param("bid")
        _require_node_branch(ctx, nid, bid)
        f = await ctx.form()
        name = (f.get("name") or "").strip()
        V.rename_branch(ctx.store, bid, name)
        return toast(ctx, f"renamed branch to {name!r}")

    async def node_branch_promote(ctx: Ctx) -> Response:
        nid, bid = ctx.int_param("id"), ctx.int_param("bid")
        _require_node_branch(ctx, nid, bid)
        V.promote_branch(ctx.store, bid)
        return toast(ctx, "promoted branch to main (old main saved as snapshot)")

    async def node_branch_fork(ctx: Ctx) -> Response:
        nid, bid = ctx.int_param("id"), ctx.int_param("bid")
        _require_node_branch(ctx, nid, bid)
        new_id = V.fork_branch_to_sibling(ctx.store, bid)
        new_name = ctx.store.index.get(new_id).name
        return toast(ctx, f"forked to sibling {new_name!r}")

    async def node_branch_delete(ctx: Ctx) -> Response:
        nid, bid = ctx.int_param("id"), ctx.int_param("bid")
        _require_node_branch(ctx, nid, bid)
        V.delete_branch(ctx.store, bid)
        return toast(ctx, "branch deleted")

    async def node_branch_diff(ctx: Ctx) -> Response:
        nid, bid = ctx.int_param("id"), ctx.int_param("bid")
        brs = V.list_branches(ctx.store, nid)
        target = next((b for b in brs if b.id == bid), None)
        if target is None:
            raise NotFoundError("branch not found")
        others = [b for b in brs if b.id != bid]
        if not others:
            raise ValidationError("need at least two branches to diff")
        if target.name.casefold() != V.MAIN_BRANCH:
            main = next((b for b in others if b.name.casefold() == V.MAIN_BRANCH), others[0])
            left_id, right_id = main.id, target.id
        else:
            other = next((b for b in others if b.is_active), others[0])
            left_id, right_id = target.id, other.id
        diff = V.diff_branches(ctx.store, nid, left_id, right_id)
        return HTMLResponse(render(
            "diff.html", diff=diff, summary=diff.summary(), is_empty=diff.is_empty,
            types_added=[], types_removed=[],
        ))

    async def node_snapshot_create(ctx: Ctx) -> Response:
        nid = ctx.int_param("id")
        f = await ctx.form()
        V.create_node_snapshot(ctx.store, nid, f.get("label") or "")
        return toast(ctx, "snapshot saved")

    async def node_snapshot_restore(ctx: Ctx) -> Response:
        nid, sid = ctx.int_param("id"), ctx.int_param("sid")
        _require_node_snapshot(ctx, nid, sid)
        f = await ctx.form()
        mode = (f.get("mode") or "inplace").strip()
        bname = (f.get("branch_name") or "").strip() or None
        V.restore_node_snapshot(ctx.store, sid, mode=mode, branch_name=bname)
        msg = {
            "inplace": "snapshot restored (undoable)",
            "branch": "restored snapshot into new branch",
            "copy": "restored snapshot as sibling copy",
        }.get(mode, "snapshot restored")
        return toast(ctx, msg)

    async def node_snapshot_delete(ctx: Ctx) -> Response:
        nid, sid = ctx.int_param("id"), ctx.int_param("sid")
        _require_node_snapshot(ctx, nid, sid)
        V.delete_node_snapshot(ctx.store, sid)
        return toast(ctx, "snapshot deleted")

    async def node_snapshot_diff(ctx: Ctx) -> Response:
        nid, sid = ctx.int_param("id"), ctx.int_param("sid")
        _require_node_snapshot(ctx, nid, sid)
        diff = V.diff_node_snapshot(ctx.store, sid)
        return HTMLResponse(render(
            "diff.html", diff=diff, summary=diff.summary(), is_empty=diff.is_empty,
            types_added=[], types_removed=[],
        ))

    async def db_snapshots_get(ctx: Ctx) -> Response:
        snaps = V.list_db_snapshots(ctx.store)
        return panel(ctx, "snapshots", "snapshots.html", snapshots=snaps,
                     readonly=ctx.store.readonly)

    async def db_snapshot_create(ctx: Ctx) -> Response:
        f = await ctx.form()
        V.create_db_snapshot(ctx.store, f.get("label") or "")
        return toast(ctx, "database snapshot saved")

    async def db_snapshot_restore(ctx: Ctx) -> Response:
        sid = ctx.int_param("sid")
        V.restore_db_snapshot(ctx.store, sid, auto_snapshot=True)
        return toast(ctx, "database restored (safety snapshot saved; undoable)")

    async def db_snapshot_delete(ctx: Ctx) -> Response:
        sid = ctx.int_param("sid")
        V.delete_db_snapshot(ctx.store, sid)
        return toast(ctx, "database snapshot deleted")

    async def db_snapshot_diff(ctx: Ctx) -> Response:
        sid = ctx.int_param("sid")
        d = V.diff_db_snapshot(ctx.store, sid)
        return HTMLResponse(render(
            "diff.html", diff=d.subtree_diff, summary=d.summary(), is_empty=d.is_empty,
            types_added=d.types_added, types_removed=d.types_removed,
        ))

    # -- JSON & Offline Sync API --
    def _db_title(store: Store | None) -> str:
        if store is None:
            return "no database"
        return store.path.name if store.path else "memory"

    async def api_meta(ctx: Ctx) -> Response:
        store = ctx.store
        if store is None:
            return JSONResponse({
                "ok": False,
                "generation": ctx.state.generation,
                "error": "no database open",
            }, status_code=503)
        return JSONResponse({
            "ok": True,
            "title": _db_title(store),
            "file_uuid": store.file_uuid(),
            "schema_version": SCHEMA_VERSION,
            "seq": store.sync_seq(),
            "version": store.version,
            "generation": ctx.state.generation,
            "readonly": store.readonly,
            "default_currency": ctx.state.default_currency,
        })

    api_meta.no_db_ok = True  # type: ignore[attr-defined]

    async def api_sync_full(ctx: Ctx) -> Response:
        snap = S.get_full_snapshot(ctx.store, default_currency=ctx.state.default_currency)
        snap["title"] = _db_title(ctx.store)
        snap["generation"] = ctx.state.generation
        return JSONResponse(snap)

    async def api_sync_pull(ctx: Ctx) -> Response:
        qp = ctx.request.query_params
        try:
            since = int(qp.get("since", "0"))
        except ValueError:
            raise ValidationError("since must be an integer") from None
        file_uuid = qp.get("file_uuid") or None
        data = S.get_changes_since(
            ctx.store,
            since,
            file_uuid=file_uuid,
            default_currency=ctx.state.default_currency,
        )
        data["title"] = _db_title(ctx.store)
        data["generation"] = ctx.state.generation
        return JSONResponse(data)

    async def api_sync_push(ctx: Ctx) -> Response:
        try:
            body = await ctx.request.json()
        except ValueError as e:
            raise ValidationError(f"invalid JSON body: {e}") from e
        if not isinstance(body, dict):
            raise ValidationError("expected JSON object")
        client_id = body.get("client_id")
        ops_list = body.get("ops")
        if not isinstance(client_id, str) or not client_id.strip():
            raise ValidationError("client_id is required")
        if not isinstance(ops_list, list):
            raise ValidationError("ops must be a list")
        res = S.apply_sync_ops(
            ctx.store,
            client_id.strip(),
            ops_list,
            default_currency=ctx.state.default_currency,
        )
        return JSONResponse(res)

    async def api_export_fmt(ctx: Ctx) -> Response:
        fmt = ctx.request.path_params["fmt"].lower()
        if fmt not in IO_FORMATS:
            raise ValidationError(f"unknown export format {fmt!r}")
        raw_roots = ctx.request.query_params.get("roots") or ctx.request.query_params.get("root") or ""
        roots: list[int] | None = None
        if raw_roots.strip():
            roots = [_parse_int(p.strip(), "node id") for p in raw_roots.split(",") if p.strip()]
        text = io_export_text(ctx.store, fmt, roots)
        safe = re.sub(r"[^A-Za-z0-9._-]+", "_", _db_title(ctx.store).removesuffix(".db")).strip("_") or "treenode"
        mime = {
            "json": "application/json; charset=utf-8",
            "opml": "text/xml; charset=utf-8",
            "md": "text/markdown; charset=utf-8",
            "csv": "text/csv; charset=utf-8",
            "txt": "text/plain; charset=utf-8",
        }[fmt]
        return Response(
            text,
            media_type=mime,
            headers={"Content-Disposition": f'attachment; filename="{safe}.{fmt}"'},
        )

    async def api_import_fmt(ctx: Ctx) -> Response:
        if ctx.store.readonly:
            raise ReadOnlyError()
        fmt = ctx.request.path_params["fmt"].lower()
        if fmt not in IO_FORMATS:
            raise ValidationError(f"unknown import format {fmt!r}")
        body = await _body_dict(ctx)
        text = str(body.get("text") or "")
        if not text.strip():
            raise ValidationError("import content is empty")
        raw_parent = body.get("parent_id")
        parent_id: int | None = None
        if raw_parent is not None and str(raw_parent).strip() != "":
            parent_id = _parse_int(raw_parent, "parent_id")
            if not ctx.store.index.is_live(parent_id):
                raise ValidationError("target parent node is not in the tree")
        new_ids = io_import_text(ctx.store, fmt, text, parent_id=parent_id)
        return JSONResponse({"ok": True, "ids": new_ids, "count": len(new_ids)})

    async def api_check(ctx: Ctx) -> Response:
        issues = checkmod.check(ctx.store)
        return JSONResponse({
            "ok": True,
            "issues": [
                {"kind": i.kind, "message": i.message, "ids": i.ids, "repairable": i.repairable}
                for i in issues
            ],
        })

    async def api_repair(ctx: Ctx) -> Response:
        if ctx.store.readonly:
            raise ReadOnlyError()
        found = checkmod.repair(ctx.store)
        remaining = checkmod.check(ctx.store)
        repaired_count = len([i for i in found if i.repairable])
        return JSONResponse({
            "ok": True,
            "repaired": repaired_count,
            "issues": [
                {"kind": i.kind, "message": i.message, "ids": i.ids, "repairable": i.repairable}
                for i in remaining
            ],
        })

    async def api_backup(ctx: Ctx) -> Response:
        import sqlite3
        if ctx.store.path is None:
            raise ValidationError("cannot back up an in-memory database")
        try:
            dest = db_backup(ctx.store.path, keep=20, conn=ctx.store.conn)
        except (OSError, sqlite3.Error) as e:
            raise ValidationError(str(e)) from e
        if dest is None:
            raise ValidationError("database file does not exist")
        return JSONResponse({"ok": True, "filename": dest.name, "path": str(dest)})

    async def tools_page(ctx: Ctx) -> Response:
        return panel(ctx, "tools", "home.html", rows=[], truncated=0,
                     wrap=ctx.ws.wrap, hoist=None, only_selected=None,
                     selection_count=0, types=[], custom_fields=[], slots=0)

    # -- undo --
    async def history(ctx: Ctx) -> Response:
        items = list(reversed(ctx.store.undo_history()))
        return panel(ctx, "history", "history.html", items=items)

    async def undo(ctx: Ctx) -> Response:
        label = ctx.store.undo()
        return toast(ctx, f"undid: {label}" if label else "nothing to undo", changed=bool(label))

    async def redo(ctx: Ctx) -> Response:
        label = ctx.store.redo()
        return toast(ctx, f"redid: {label}" if label else "nothing to redo", changed=bool(label))

    async def pwa_manifest(ctx: Ctx) -> Response:
        prefix = url_prefix(ctx.request)
        return manifest_response(prefix, title=_db_title(ctx.store))

    pwa_manifest.no_db_ok = True  # type: ignore[attr-defined]

    async def pwa_sw(ctx: Ctx) -> Response:
        prefix = url_prefix(ctx.request)
        return sw_response(prefix)

    pwa_sw.no_db_ok = True  # type: ignore[attr-defined]

    return [
        get("/manifest.webmanifest", pwa_manifest),
        get("/sw.js", pwa_sw),
        get("/api/meta", api_meta),
        get("/api/sync/full", api_sync_full),
        get("/api/sync/pull", api_sync_pull),
        post("/api/sync/push", api_sync_push),
        get("/api/export/{fmt}", api_export_fmt),
        post("/api/import/{fmt}", api_import_fmt),
        get("/api/check", api_check),
        post("/api/repair", api_repair),
        post("/api/backup", api_backup),
        get("/tools", tools_page),
        get("/", index), get("/nodb", nodb), get("/welcome", welcome), get("/home", home), get("/tree", tree), get("/poll", poll),
        post("/toggle/{id}", toggle), post("/toggle-wrap", toggle_wrap), post("/expand-all", expand_all),
        post("/collapse-all", collapse_all), post("/select/{id}", select),
        post("/select-clear", select_clear), post("/select-query", select_query),
        post("/reveal/{id}", reveal),
        get("/node/{id}", node_get), post("/node/new", node_new),
        post("/node/{id}/rename", node_rename), post("/node/{id}/notes", node_notes),
        post("/node/{id}/tags", node_tags), post("/node/{id}/type", node_type),
        post("/node/{id}/field/{did}", field_set), post("/node/{id}/field/{did}/toggle", field_toggle),
        post("/node/{id}/field/{did}/clear", field_clear),
        post("/node/{id}/field/{did}/delete", field_delete),
        post("/node/{id}/field/{did}/edit", field_edit),
        post("/node/{id}/field/{did}/promote", field_promote),
        get("/node/{id}/field/{did}/pick", field_move_pick),
        post("/node/{id}/field/{did}/move", field_move),
        post("/node/{id}/field-add", field_add),
        get("/node/{id}/sheet/{did}", sheet_get),
        post("/node/{id}/sheet/{did}/cell", sheet_cell),
        post("/node/{id}/sheet/{did}/clear-range", sheet_clear_range),
        post("/node/{id}/sheet/{did}/paste", sheet_paste),
        post("/node/{id}/sheet/{did}/row/{op}", sheet_row_op),
        post("/node/{id}/sheet/{did}/col/{op}", sheet_col_op),
        get("/node/{id}/sheet/{did}/csv", sheet_csv),
        post("/node/{id}/sheet/{did}/import-csv", sheet_import_csv),
        post("/node/{id}/move/{how}", node_move),
        post("/node/{id}/clone", node_clone), post("/node/{id}/delete", node_delete),
        post("/nodes/delete", nodes_delete), post("/nodes/field-add", nodes_field_add),
        post("/nodes/field-delete", nodes_field_delete), post("/nodes/type", nodes_type), post("/selection/add-child", selection_add_child), post("/nodes/move", nodes_move),
        post("/selection/shift/{direction}", selection_shift),
        get("/pick", pick), get("/search", search),
        get("/trash", trash), post("/trash/{id}/restore", trash_restore),
        post("/trash/{id}/purge", trash_purge), post("/trash/empty", trash_empty),
        post("/node/{id}/bookmark", node_bookmark),
        get("/bookmarks", bookmarks_page),
        post("/bookmarks/{bid}/delete", bookmark_delete),
        post("/bookmarks/{bid}/rename", bookmark_rename),
        post("/bookmarks/{bid}/shift/{direction}", bookmark_shift),
        post("/searches", search_save),
        post("/searches/{sid}/update", search_update),
        post("/searches/{sid}/delete", search_delete),
        post("/searches/{sid}/select", search_select),
        get("/tags", tags), get("/types", types), post("/types", type_new),
        post("/types/{id}/rename", type_rename),
        post("/types/{id}/move", type_move),
        post("/types/{id}/shift/{direction}", type_shift),
        post("/types/{id}/field", type_field),
        post("/types/{id}/field/{did}/edit", type_edit_field),
        post("/types/{id}/override/{did}", type_override_field),
        post("/types/{id}/style", type_style),
        post("/types/{id}/field/{did}/delete", type_delete_field),
        post("/types/{id}/child-type", type_child),
        post("/types/{id}/delete", type_delete),
        post("/node/{id}/branch", node_branch_create),
        post("/node/{id}/branch/{bid}/switch", node_branch_switch),
        post("/node/{id}/branch/{bid}/rename", node_branch_rename),
        post("/node/{id}/branch/{bid}/promote", node_branch_promote),
        post("/node/{id}/branch/{bid}/fork", node_branch_fork),
        post("/node/{id}/branch/{bid}/delete", node_branch_delete),
        get("/node/{id}/branch/{bid}/diff", node_branch_diff),
        post("/node/{id}/snapshot", node_snapshot_create),
        post("/node/{id}/snapshot/{sid}/restore", node_snapshot_restore),
        post("/node/{id}/snapshot/{sid}/delete", node_snapshot_delete),
        get("/node/{id}/snapshot/{sid}/diff", node_snapshot_diff),
        get("/snapshots", db_snapshots_get),
        post("/snapshots", db_snapshot_create),
        post("/snapshots/{sid}/restore", db_snapshot_restore),
        post("/snapshots/{sid}/delete", db_snapshot_delete),
        get("/snapshots/{sid}/diff", db_snapshot_diff),
        get("/history", history), post("/undo", undo), post("/redo", redo),
    ]


def create_app(store: Store | None, *, default_currency: str = "AUD") -> Starlette:
    state = WebState(store, default_currency)
    routes: list = [*build_routes(state), Mount("/static", StaticFiles(directory=STATIC), name="static")]
    app = Starlette(routes=routes, middleware=[Middleware(GZipMiddleware, minimum_size=1000)])
    app.state.tn = state
    return app
