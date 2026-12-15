"""Web UI & sync API for a treenode database: Starlette + Svelte 5 PWA + DaisyUI.

Runs as its own process alongside any number of TUI sessions on the same
file (see Store: simultaneous editing). Browser visits serve the Svelte 5
local-first PWA (`spa.html`) with inline Frame-1 bootstrap, backed by the
`/api/sync/*`, `/api/export/*`, `/api/import/*`, `/api/check`, `/api/repair`,
`/api/backup`, and `/api/meta` JSON endpoints.
"""

from __future__ import annotations

import asyncio
import json
import re
import secrets
from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlsplit
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from jinja2 import Environment, FileSystemLoader, select_autoescape
from starlette.applications import Starlette
from starlette.middleware import Middleware
from starlette.middleware.gzip import GZipMiddleware
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, Response
from starlette.routing import Mount, Route
from starlette.staticfiles import StaticFiles

from treenode import __version__
from treenode.core import check as checkmod
from treenode.core import sync as S
from treenode.core import voice as V
from treenode.core.store import Store
from treenode.db.connection import backup as db_backup
from treenode.db.schema import DEFAULT_PLANNER_PROFILE_NAME, SCHEMA_VERSION
from treenode.errors import ReadOnlyError, TreenodeError, ValidationError
from treenode.io import FORMATS as IO_FORMATS, export_text as io_export_text, import_text as io_import_text
from treenode.web.pwa import asset_version, manifest_response, sw_response

COOKIE = "tn_sid"

TEMPLATES = Path(__file__).parent / "templates"
STATIC = Path(__file__).parent / "static"

_PREFIX_RE = re.compile(r"^(/[A-Za-z0-9._~-]+)*$")
_SAFE_COLOR = re.compile(r"^#?[A-Za-z0-9]{1,30}$")


class WebState:
    """One database's web state: the Store, currency default, and request lock.
    (Several of these run side by side, one per mounted database: see
    treenode.web.server.)"""

    def __init__(self, store: Store | None, default_currency: str = "AUD"):
        self.store = store
        self.default_currency = default_currency
        self.generation = 1 if store is not None else 0
        self.lock = asyncio.Lock()


env = Environment(loader=FileSystemLoader(TEMPLATES), autoescape=select_autoescape(["html"]))
# Server-wide options passed to the browser app on every page (data-* attributes).
env.globals["write_stats"] = False
env.globals["debug_api"] = False
env.globals["toasts_off"] = "[]"
env.globals["version"] = __version__


def set_client_options(*, write_stats: bool = False, debug_api: bool = False,
                       toasts_off: list[str] | None = None) -> None:
    """write_stats: show a counter of bytes this browser app writes to local storage.
    debug_api: expose `window.treenode` (client, storage probe) in the browser console.
    toasts_off: toast ids (or `prefix.*`, `*`) the browser app does not show."""
    env.globals["write_stats"] = write_stats
    env.globals["debug_api"] = debug_api
    env.globals["toasts_off"] = json.dumps(list(toasts_off or []))


def render(name: str, **ctx: Any) -> str:
    ctx.setdefault("asset_version", asset_version())
    return env.get_template(name).render(**ctx)


def safe_color(c: str | None) -> str | None:
    """Type colours go into a style attribute: allow names and hex only."""
    return c if c and _SAFE_COLOR.match(c) else None


def safe_url(u: str | None) -> str | None:
    """Only allow safe URL schemes in rendered <a href> links."""
    if not u:
        return None
    s = u.strip()
    return s if urlsplit(s).scheme.lower() in ("http", "https", "mailto", "ftp") else None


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


def same_origin(request: Request) -> bool:
    origin = request.headers.get("origin") or request.headers.get("referer")
    if not origin:
        return True
    return urlsplit(origin).netloc == request.headers.get("host", "")


def _parse_tz_now(tz_raw: str | None) -> datetime | None:
    """Parse an optional `?tz=` query parameter (IANA name like `Australia/Sydney`
    or fixed offset like `+11:00` / `-0500`) and return the current time in that zone."""
    if not tz_raw or not tz_raw.strip():
        return None
    s = tz_raw.strip()
    # Unencoded `+11:00` in URL query strings decodes as ` 11:00`; treat bare `HH:MM` as positive offset.
    m = re.match(r"^([+-]?)(\d{2}):?(\d{2})$", s)
    if m:
        sign = -1 if m.group(1) == "-" else 1
        hours, mins = int(m.group(2)), int(m.group(3))
        if hours > 23 or mins > 59:
            raise ValidationError(f"invalid timezone offset {s!r}")
        if hours == 0 and mins == 0:
            # Avoid the `timezone.utc` singleton: `_to_local_dt` treats bare UTC
            # as a server-clock timestamp and converts it to local time.
            return datetime.now(ZoneInfo("UTC"))
        tz = timezone(timedelta(hours=hours, minutes=mins) * sign)
        return datetime.now(tz)
    try:
        return datetime.now(ZoneInfo(s))
    except (ZoneInfoNotFoundError, KeyError, ValueError):
        raise ValidationError(f"unknown timezone {s!r}") from None


def _wants_json(request: Request) -> bool:
    fmt = (request.query_params.get("format") or "").strip().lower()
    if fmt == "json":
        return True
    if fmt in ("text", "txt", "plain"):
        return False
    accept = (request.headers.get("accept") or "").lower()
    return "application/json" in accept and "text/plain" not in accept


def _parse_int(raw: Any, label: str = "value") -> int:
    try:
        return int(raw)
    except (TypeError, ValueError):
        raise ValidationError(f"invalid {label}") from None


def _safe_inline_json(obj: Any) -> str:
    return (
        json.dumps(obj, ensure_ascii=False, separators=(",", ":"))
        .replace("<", "\\u003c")
        .replace(">", "\\u003e")
        .replace("&", "\\u0026")
    )


def _db_title(store: Store | None) -> str:
    if store is None:
        return "no database"
    return store.path.name if store.path else "memory"


class Ctx:
    """Per-request context handed to handlers."""

    def __init__(self, request: Request, state: WebState):
        self.request = request
        self.state = state
        self.store = state.store


Handler = Callable[[Ctx], Awaitable[Response]]


def endpoint(state: WebState, fn: Handler) -> Callable[[Request], Awaitable[Response]]:
    async def run(request: Request) -> Response:
        sid = request.cookies.get(COOKIE)
        new_cookie = not sid or len(sid) > 64 or not sid.isalnum()
        if new_cookie:
            sid = secrets.token_hex(16)
        if request.method == "POST":
            # CSRF: JSON PWA client sends custom header X-Requested-With: treenode
            # (requires CORS preflight cross-site) + same-origin check
            has_csrf_hdr = request.headers.get("x-requested-with") == "treenode"
            if not has_csrf_hdr or not same_origin(request):
                return JSONResponse({"ok": False, "error": "forbidden"}, status_code=403)
        async with state.lock:
            store = state.store
            ctx = Ctx(request, state)
            if store is None:
                if getattr(fn, "no_db_ok", False):
                    response = await fn(ctx)
                else:
                    response = JSONResponse({"ok": False, "error": "no database open"}, status_code=503)
            else:
                store.sync()
                try:
                    with store.as_session("web:" + sid):
                        response = await fn(ctx)
                except TreenodeError as e:
                    code = 403 if isinstance(e, ReadOnlyError) else 400
                    response = JSONResponse({"ok": False, "error": str(e)}, status_code=code)
        if new_cookie:
            response.set_cookie(COOKIE, sid, max_age=10 * 365 * 24 * 3600, httponly=True,
                                samesite="strict", path=url_prefix(request) + "/")
        response.headers["Cache-Control"] = "no-store"
        return response

    run.__name__ = fn.__name__
    return run


def build_routes(state: WebState) -> list[Route]:
    def get(path: str, fn: Handler) -> Route:
        return Route(path, endpoint(state, fn), methods=["GET"])

    def post(path: str, fn: Handler) -> Route:
        return Route(path, endpoint(state, fn), methods=["POST"])

    async def spa_page(ctx: Ctx) -> Response:
        store = ctx.store
        title = _db_title(store)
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

    spa_page.no_db_ok = True  # type: ignore[attr-defined]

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

    def check_desktop_schema(ctx: Ctx, data: dict | None = None) -> None:
        """Older replicas cannot insert profile-scoped Planner rows into SQLite."""
        headers = ctx.request.headers
        raw = headers.get("x-treenode-schema")
        if raw is None and not headers.get("user-agent", "").startswith("treenode/"):
            return
        try:
            version = int(raw) if raw is not None else 14
        except ValueError:
            raise ValidationError("invalid X-Treenode-Schema") from None
        if version >= 17:
            return
        assert ctx.store is not None
        # Keep old desktops working on databases with only the default profile.
        if data is not None and data["full"]:
            tables = data["tables"]
            used = tables["planner_context"] or tables["planner_state"] or any(
                p["id"] != 1 or p["name"] != DEFAULT_PLANNER_PROFILE_NAME for p in tables["planner_profile"]
            )
        else:
            used = ctx.store.scalar(
                "SELECT EXISTS(SELECT 1 FROM planner_context) OR EXISTS(SELECT 1 FROM planner_state) "
                "OR EXISTS(SELECT 1 FROM planner_profile WHERE id != 1 OR name COLLATE BINARY != ?)",
                (DEFAULT_PLANNER_PROFILE_NAME,),
            ) or (data and any(c["table"].startswith("planner_") for c in data["changes"]))
        if used:
            raise ValidationError("Upgrade treenode desktop to schema 17 or newer to sync this Planner database")

    def sync_read_response(ctx: Ctx, data: dict) -> Response:
        check_desktop_schema(ctx, data)
        # Desktop replicas insert rows directly into SQLite. Clients through v14
        # identify themselves by User-Agent and do not send a schema header.
        headers = ctx.request.headers
        if headers.get("user-agent", "").startswith("treenode/") and "x-treenode-schema" not in headers:
            if data["full"]:
                for row in data["tables"]["node"]:
                    row.pop("favourite", None)
                data["schema_version"] = 14
            else:
                for change in data["changes"]:
                    if change["table"] == "node" and change["row"] is not None:
                        change["row"].pop("favourite", None)
        data["title"] = _db_title(ctx.store)
        data["generation"] = ctx.state.generation
        return JSONResponse(data)

    async def api_sync_full(ctx: Ctx) -> Response:
        assert ctx.store is not None
        snap = S.get_full_snapshot(ctx.store, default_currency=ctx.state.default_currency)
        return sync_read_response(ctx, snap)

    async def api_sync_pull(ctx: Ctx) -> Response:
        assert ctx.store is not None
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
        return sync_read_response(ctx, data)

    async def api_sync_push(ctx: Ctx) -> Response:
        assert ctx.store is not None
        check_desktop_schema(ctx)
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
        # Check before applying *any* ops, including undo/redo. Older clients
        # omit file_uuid, so continue to accept those requests.
        if "file_uuid" in body and body["file_uuid"] != ctx.store.file_uuid():
            return JSONResponse({
                "ok": False,
                "error": "This mount now points to a different database. Reconnect to the original to sync.",
            }, status_code=409)
        base_seq = body.get("base_seq")
        res = S.apply_sync_ops(
            ctx.store,
            client_id.strip(),
            ops_list,
            default_currency=ctx.state.default_currency,
            base_seq=base_seq if isinstance(base_seq, int) else None,
        )
        return JSONResponse(res)

    async def api_events(ctx: Ctx) -> Response:
        assert ctx.store is not None
        qp = ctx.request.query_params
        node_id: int | None = None
        if raw_nid := qp.get("node_id"):
            node_id = _parse_int(raw_nid, "node_id")
        before_id: int | None = None
        if raw_before := qp.get("before_id"):
            before_id = _parse_int(raw_before, "before_id")
        limit = 100
        if raw_limit := qp.get("limit"):
            limit = max(1, min(500, _parse_int(raw_limit, "limit")))
        source = (qp.get("source") or "").strip() or None
        query = (qp.get("q") or "").strip() or None
        rows = ctx.store.event_log(
            node_id=node_id,
            source=source,
            query=query,
            before_id=before_id,
            limit=limit + 1,
        )
        has_more = len(rows) > limit
        return JSONResponse({
            "ok": True,
            "events": rows[:limit],
            "has_more": has_more,
        })

    async def api_export_fmt(ctx: Ctx) -> Response:
        assert ctx.store is not None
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
            "jsonl": "application/x-ndjson; charset=utf-8",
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
        assert ctx.store is not None
        if ctx.store.readonly:
            raise ReadOnlyError()
        fmt = ctx.request.path_params["fmt"].lower()
        if fmt not in IO_FORMATS:
            raise ValidationError(f"unknown import format {fmt!r}")
        try:
            body = await ctx.request.json()
        except ValueError as e:
            raise ValidationError(f"invalid JSON body: {e}") from e
        if not isinstance(body, dict):
            raise ValidationError("expected JSON object")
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
        assert ctx.store is not None
        issues = checkmod.check(ctx.store)
        return JSONResponse({
            "ok": True,
            "issues": [
                {"kind": i.kind, "message": i.message, "ids": i.ids, "repairable": i.repairable}
                for i in issues
            ],
        })

    async def api_repair(ctx: Ctx) -> Response:
        assert ctx.store is not None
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

    async def api_voice_list(ctx: Ctx) -> Response:
        assert ctx.store is not None
        prefix = url_prefix(ctx.request)
        rows = V.list_voice_readouts(ctx.store)
        return JSONResponse({
            "ok": True,
            "readouts": [
                {
                    **r,
                    "url": f"{prefix}/voice/{quote(r['name'], safe='')}",
                    "api_url": f"{prefix}/api/voice/{quote(r['name'], safe='')}",
                }
                for r in rows
            ],
        })

    async def api_voice_readout(ctx: Ctx) -> Response:
        assert ctx.store is not None
        name = ctx.request.path_params["name"]
        want_json = _wants_json(ctx.request)
        row = V.find_voice_readout(ctx.store, name)
        if row is None:
            msg = f"voice readout not found: {name}"
            if want_json:
                return JSONResponse({"ok": False, "error": msg}, status_code=404)
            return Response(msg, status_code=404, media_type="text/plain; charset=utf-8")
        now_dt = _parse_tz_now(ctx.request.query_params.get("tz"))
        result = V.evaluate_voice_readout(ctx.store, row, now=now_dt)
        if want_json:
            return JSONResponse(result.to_dict())
        return Response(result.text, media_type="text/plain; charset=utf-8")

    async def api_backup(ctx: Ctx) -> Response:
        import sqlite3
        assert ctx.store is not None
        if ctx.store.path is None:
            raise ValidationError("cannot back up an in-memory database")
        try:
            dest = db_backup(ctx.store.path, keep=20, conn=ctx.store.conn)
        except (OSError, sqlite3.Error) as e:
            raise ValidationError(str(e)) from e
        if dest is None:
            raise ValidationError("database file does not exist")
        return JSONResponse({"ok": True, "filename": dest.name, "path": str(dest)})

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
        get("/api/events", api_events),
        get("/api/export/{fmt}", api_export_fmt),
        post("/api/import/{fmt}", api_import_fmt),
        get("/api/check", api_check),
        post("/api/repair", api_repair),
        post("/api/backup", api_backup),
        get("/api/voice", api_voice_list),
        get("/api/voice/{name}", api_voice_readout),
        # SPA page routes (all rendered via spa.html with Frame-1 bootstrap)
        get("/", spa_page),
        get("/home", spa_page),
        get("/todos", spa_page),
        get("/node/{id}", spa_page),
        get("/node/{id}/sheet/{did}", spa_page),
        get("/node/{id}/notes", spa_page),
        get("/node/{id}/edit", spa_page),
        get("/trash", spa_page),
        get("/bookmarks", spa_page),
        get("/tags", spa_page),
        get("/types", spa_page),
        get("/snapshots", spa_page),
        get("/history", spa_page),
        get("/tools", spa_page),
        get("/settings", spa_page),
        get("/search", spa_page),
        get("/voice", spa_page),
        get("/voice/{name}", spa_page),
        get("/planner", spa_page),
        get("/welcome", spa_page),
        get("/nodb", spa_page),
    ]


def create_app(store: Store | None, *, default_currency: str = "AUD") -> Starlette:
    state = WebState(store, default_currency)
    routes: list = [*build_routes(state), Mount("/static", StaticFiles(directory=STATIC), name="static")]
    app = Starlette(routes=routes, middleware=[Middleware(GZipMiddleware, minimum_size=1000)])
    app.state.tn = state
    return app
