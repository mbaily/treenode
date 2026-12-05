"""Multi-database web server: each database is mounted at its own subpath.

    /                     list of mounted databases
    /<name>/...           the web UI for that database (treenode.web.app)
    /admin/mounts         GET list, POST add   (treenode-ctl; token, loopback only)
    /admin/mounts/<name>  DELETE remove
    /static/...           shared assets

Mounts are remembered in a JSON file and restored on start. Behind a reverse
proxy the public prefix comes from X-Forwarded-Prefix (or --root-path); every
page URL is relative to <base href="{prefix}/{name}/">.
"""

import json
import re
import time
import secrets
import sqlite3
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from starlette.applications import Starlette
from starlette.middleware import Middleware
from starlette.middleware.gzip import GZipMiddleware
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from starlette.routing import Mount, Route
from starlette.staticfiles import StaticFiles

from treenode.core.store import Store
from treenode.errors import TreenodeError, ValidationError
from treenode.web.app import STATIC, create_app, render, set_client_options
from treenode.web.auth import (
    AUTH_COOKIE,
    AUTH_REALM,
    AUTH_REVISION_HEADER,
    DEFAULT_SESSION_TTL,
    VERIFIED_USER_HEADER,
    AuthSessions,
    build_public_uri,
    cookie_path,
    format_set_cookie,
    get_cookie_from_header,
    is_browser_fetch,
    is_browser_navigation,
    is_https_request,
    login_redirect_url,
    safe_next_url,
)
from treenode.web.pwa import manifest_response, sw_response

NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
RESERVED = {"admin", "static", "api", "local", "auth", "manifest.webmanifest", "sw.js"}
_PREFIX_RE = re.compile(r"^(/[A-Za-z0-9._~-]+)*$")
_PROXY_HEADERS = (b"x-forwarded-for", b"x-forwarded-prefix", b"x-forwarded-host", b"forwarded",
                  b"via")


@dataclass
class MountEntry:
    name: str
    path: Path
    readonly: bool
    store: Store | None = None
    app: Any = None
    error: str | None = None
    last_try: float = 0.0

    def describe(self, prefix: str) -> dict[str, Any]:
        d: dict[str, Any] = {"name": self.name, "path": str(self.path), "readonly": self.readonly,
                             "url": f"{prefix}/{self.name}/"}
        if self.store is not None:
            self.store.sync()
            d["nodes"] = len(list(self.store.index.walk()))
        else:
            d["error"] = self.error
        return d


def default_name(path: Path) -> str:
    stem = re.sub(r"[^A-Za-z0-9._-]+", "-", path.stem).strip("-.") or "db"
    if not stem[0].isalnum():
        stem = "db" + stem
    return stem[:64]


class Registry:
    def __init__(self, mounts_file: Path | None = None, *, default_currency: str = "AUD",
                 undo_depth: int = 1000):
        self.mounts_file = mounts_file
        self.default_currency = default_currency
        self.undo_depth = undo_depth
        self.mounts: dict[str, MountEntry] = {}

    # ---- validation & opening ------------------------------------------------------

    def _open(self, entry: MountEntry, create: bool = False) -> None:
        p = entry.path
        if p.is_dir():
            raise ValidationError(f"{p} is a directory")
        if not p.exists():
            if entry.readonly:
                raise ValidationError(f"{p} does not exist")
            if not create:
                raise ValidationError(f"{p} does not exist (use --create to make a new database)")
            if not p.parent.is_dir():
                raise ValidationError(f"directory {p.parent} does not exist")
        try:
            store = Store.open(p, readonly=entry.readonly, session="web",
                               undo_depth=self.undo_depth)
        except sqlite3.DatabaseError as e:
            raise ValidationError(f"{p}: {e}") from None
        entry.store = store
        entry.app = create_app(store, default_currency=self.default_currency)
        entry.error = None

    def add(self, path: str | Path, name: str | None = None, *, create: bool = False,
            readonly: bool = False) -> MountEntry:
        p = Path(path).expanduser()
        if not p.is_absolute():
            raise ValidationError(f"path must be absolute: {path}")
        p = p.resolve()
        name = name or default_name(p)
        if not NAME_RE.match(name) or name.lower() in RESERVED:
            raise ValidationError(f"invalid name {name!r}: use letters, digits, '.', '_' or '-' "
                                  "(not 'admin' or 'static')")
        if name in self.mounts:
            raise ValidationError(f"{name!r} is already mounted ({self.mounts[name].path}); "
                                  "remove it first or choose another name")
        for other in self.mounts.values():
            if other.path == p:
                raise ValidationError(f"{p} is already mounted as {other.name!r}")
        entry = MountEntry(name, p, readonly)
        self._open(entry, create=create)
        self.mounts[name] = entry
        self.save()
        return entry

    def remove(self, name: str) -> MountEntry:
        entry = self.mounts.pop(name, None)
        if entry is None:
            raise ValidationError(f"no database is mounted as {name!r}")
        if entry.store is not None:
            entry.store.close()
        self.save()
        return entry

    RETRY_SECONDS = 5.0

    def retry(self, entry: MountEntry) -> bool:
        """Reopen a mount that failed (e.g. its encrypted filesystem was not
        unlocked yet at boot). Rate-limited; never creates files."""
        if entry.store is not None:
            return True
        now = time.monotonic()
        if now - entry.last_try < self.RETRY_SECONDS:
            return False
        entry.last_try = now
        try:
            self._open(entry)
        except TreenodeError as e:
            entry.error = str(e)
            return False
        return True

    def close_all(self) -> None:
        for e in self.mounts.values():
            if e.store is not None:
                e.store.close()

    # ---- persistence -------------------------------------------------------------------

    def save(self) -> None:
        if self.mounts_file is None:
            return
        data = {"mounts": [{"name": e.name, "path": str(e.path), "readonly": e.readonly}
                           for e in self.mounts.values()]}
        self.mounts_file.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.mounts_file.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, indent=2) + "\n")
        tmp.replace(self.mounts_file)

    def restore(self) -> list[str]:
        """Reopen saved mounts. Ones that fail stay listed with their error."""
        problems = []
        if self.mounts_file is None or not self.mounts_file.exists():
            return problems
        try:
            data = json.loads(self.mounts_file.read_text())
            items = data["mounts"] if isinstance(data, dict) else None
            if not isinstance(items, list):
                raise TypeError("'mounts' must be a list")
        except (ValueError, KeyError, TypeError, OSError) as e:
            return [f"could not read {self.mounts_file}: {e}"]
        for it in items:
            try:
                entry = MountEntry(str(it["name"]), Path(it["path"]), bool(it.get("readonly")))
            except (KeyError, TypeError):
                continue
            try:
                self._open(entry)
            except TreenodeError as e:
                entry.error = str(e)
                problems.append(f"{entry.name}: {e}")
            self.mounts[entry.name] = entry
        return problems


# ---- ASGI dispatcher --------------------------------------------------------------------

def _header(scope: dict, name: bytes) -> str | None:
    for k, v in scope.get("headers", []):
        if k == name:
            return v.decode("latin-1")
    return None


class Server:
    def __init__(
        self,
        registry: Registry,
        *,
        root_path: str = "",
        token: str | None = None,
        auth_secret: str | None = None,
        session_ttl_seconds: int = DEFAULT_SESSION_TTL,
    ):
        self.registry = registry
        self.root_path = root_path.rstrip("/")
        self.token = token
        self.auth = AuthSessions(
            auth_secret or secrets.token_urlsafe(32),
            ttl_seconds=session_ttl_seconds,
        )
        self.top = Starlette(routes=[
            Route("/", self.index, methods=["GET"]),
            Route("/local", self.local_page, methods=["GET"]),
            Route("/local/{rest:path}", self.local_page, methods=["GET"]),
            Route("/manifest.webmanifest", self.manifest, methods=["GET"]),
            Route("/sw.js", self.service_worker, methods=["GET"]),
            Route("/api/mounts", self.api_mounts, methods=["GET"]),
            Route("/auth/check", self.auth_check, methods=["GET", "HEAD"]),
            Route("/auth/login", self.auth_login, methods=["GET", "HEAD"]),
            Route("/auth/logout", self.auth_logout, methods=["GET", "POST"]),
            Route("/admin/mounts", self.admin_list, methods=["GET"]),
            Route("/admin/mounts", self.admin_add, methods=["POST"]),
            Route("/admin/mounts/{name}", self.admin_remove, methods=["DELETE"]),
            Mount("/static", StaticFiles(directory=STATIC), name="static"),
        ], middleware=[Middleware(GZipMiddleware, minimum_size=1000)])

    def public_prefix(self, scope: dict) -> str:
        fwd = _header(scope, b"x-forwarded-prefix")
        if fwd:
            fwd = fwd.rstrip("/")
            if _PREFIX_RE.match(fwd):
                return fwd
        return self.root_path

    async def __call__(self, scope: dict, receive: Any, send: Any) -> None:
        if scope["type"] not in ("http", "websocket"):
            await self.top(scope, receive, send)  # lifespan
            return
        path = scope["path"]
        rp = scope.get("root_path", "").rstrip("/")
        if rp and (path == rp or path.startswith(rp + "/")):
            path = path[len(rp):] or "/"  # uvicorn includes --root-path in path
        seg, slash, rest = path.lstrip("/").partition("/")
        prefix = self.public_prefix(scope)
        base = dict(scope, root_path="", tn_prefix=prefix)
        send = self._wrap_session_cookie_send(scope, seg, path, prefix, send)
        if seg == "" or seg in RESERVED or seg == "api":
            await self.top(dict(base, path=path, raw_path=path.encode()), receive, send)
            return
        entry = self.registry.mounts.get(seg)
        if entry is not None and entry.app is None:
            self.registry.retry(entry)  # may have become available since
        if entry is None or entry.app is None:
            await self.missing(scope, entry, prefix)(base, receive, send)
            return
        if not slash:  # /name -> /name/ so relative URLs work
            q = scope.get("query_string", b"").decode()
            await RedirectResponse(f"{prefix}/{seg}/" + (f"?{q}" if q else ""), 308)(
                base, receive, send)
            return
        sub = "/" + rest
        await entry.app(dict(base, path=sub, raw_path=sub.encode(),
                             tn_prefix=f"{prefix}/{seg}",
                             tn_root_prefix=prefix,
                             tn_multi=True), receive, send)

    def missing(self, scope: dict, entry: MountEntry | None, prefix: str) -> Response:
        accept = _header(scope, b"accept") or ""
        if "/api/" in scope["path"] or "application/json" in accept:
            return JSONResponse(
                {"ok": False, "error": entry.error if entry else "not mounted"},
                status_code=404 if entry is None else 503,
            )
        name = scope["path"].lstrip("/").split("/")[0]
        html = render(
            "spa.html",
            base=prefix + "/",
            root_prefix=prefix,
            mode="multi",
            title="databases",
            readonly=False,
            mounts=self.listing(prefix),
            missing=name,
            error=entry.error if entry else None,
        )
        return HTMLResponse(html, status_code=404 if entry is None else 503)

    def listing(self, prefix: str) -> list[dict[str, Any]]:
        for e in self.registry.mounts.values():
            if e.store is None:
                self.registry.retry(e)
        return [e.describe(prefix) for e in self.registry.mounts.values()]

    def _mounts_payload(self, prefix: str) -> list[dict[str, Any]]:
        items = []
        for e in self.registry.mounts.values():
            if e.store is None:
                self.registry.retry(e)
            d = e.describe(prefix)
            if e.store is not None:
                d["file_uuid"] = e.store.file_uuid()
                d["seq"] = e.store.sync_seq()
            items.append(d)
        return items

    def _safe_json(self, obj: Any) -> str:
        return (
            json.dumps(obj, ensure_ascii=False, separators=(",", ":"))
            .replace("<", "\\u003c")
            .replace(">", "\\u003e")
            .replace("&", "\\u0026")
        )

    async def index(self, request: Request) -> Response:
        prefix = request.scope.get("tn_prefix", "")
        mounts_items = self._mounts_payload(prefix)
        html = render(
            "spa.html",
            base=prefix + "/",
            root_prefix=prefix,
            mode="multi",
            title="databases",
            readonly=False,
            mounts=mounts_items,
            bootstrap_mounts_json=self._safe_json(mounts_items),
            missing=None,
            error=None,
        )
        return HTMLResponse(html, headers={"Cache-Control": "no-store"})

    async def local_page(self, request: Request) -> Response:
        prefix = request.scope.get("tn_prefix", "")
        html = render(
            "spa.html",
            base=prefix + "/",
            root_prefix=prefix,
            mode="multi",
            title="local",
            readonly=False,
            missing=None,
            error=None,
        )
        return HTMLResponse(html, headers={"Cache-Control": "no-store"})

    async def manifest(self, request: Request) -> Response:
        prefix = request.scope.get("tn_prefix", "")
        return manifest_response(prefix)

    async def service_worker(self, request: Request) -> Response:
        prefix = request.scope.get("tn_prefix", "")
        return sw_response(prefix)

    async def api_mounts(self, request: Request) -> Response:
        prefix = request.scope.get("tn_prefix", "")
        return JSONResponse({"prefix": prefix, "mounts": self._mounts_payload(prefix)},
                            headers={"Cache-Control": "no-store"})

    def _wrap_session_cookie_send(
        self, scope: dict, seg: str, path: str, prefix: str, send: Any
    ) -> Any:
        """Silently refresh expiring session cookies and migrate cached Basic Auth tabs."""
        if (
            scope.get("type") != "http"
            or scope.get("method") != "GET"
            or seg in ("auth", "admin", "static", "api")
            or "/api/" in path
        ):
            return send
        cookie_val = get_cookie_from_header(_header(scope, b"cookie"))
        rev = _header(scope, AUTH_REVISION_HEADER.encode("ascii")) or ""
        new_token: str | None = None
        claims = (
            self.auth.verify(cookie_val, expected_rev=rev if rev else None)
            if cookie_val
            else None
        )
        if claims is not None:
            if self.auth.should_refresh(claims):
                new_token = self.auth.mint(claims.user, rev=claims.rev)
        else:
            verified = (_header(scope, VERIFIED_USER_HEADER.encode("ascii")) or "").strip()
            accept = (_header(scope, b"accept") or "").lower()
            if verified and "text/html" in accept:
                new_token = self.auth.mint(verified, rev=rev)
        if new_token is None:
            return send
        cookie_hdr = format_set_cookie(
            new_token,
            path=cookie_path(prefix),
            max_age=self.auth.ttl_seconds,
            secure=is_https_request(scope.get("scheme", "http"), _header(scope, b"x-forwarded-proto")),
        ).encode("latin-1")

        async def wrapped_send(message: dict) -> None:
            if message.get("type") == "http.response.start" and 200 <= message.get("status", 0) < 400:
                headers = list(message.get("headers", []))
                headers.append((b"set-cookie", cookie_hdr))
                message = {**message, "headers": headers}
            await send(message)

        return wrapped_send

    # ---- Caddy forward_auth cookie sessions ------------------------------------------

    async def auth_check(self, request: Request) -> Response:
        """Caddy ``forward_auth`` check endpoint."""
        prefix = request.scope.get("tn_prefix", "")
        rev = request.headers.get(AUTH_REVISION_HEADER, "")
        token = get_cookie_from_header(request.headers.get("cookie"))
        claims = self.auth.verify(token, expected_rev=rev)
        if claims is not None:
            return Response(
                status_code=200,
                headers={
                    "X-Treenode-User": claims.user,
                    "Cache-Control": "no-store",
                },
            )
        method = request.headers.get("x-forwarded-method", "GET")
        fwd_uri = request.headers.get("x-forwarded-uri", "/")
        accept = request.headers.get("accept", "")
        sec_fetch_mode = request.headers.get("sec-fetch-mode", "")
        x_req_with = request.headers.get("x-requested-with", "")
        if is_browser_navigation(method, fwd_uri, accept, sec_fetch_mode, x_req_with):
            target = build_public_uri(fwd_uri, prefix)
            return RedirectResponse(
                login_redirect_url(prefix, target),
                status_code=302,
                headers={"Cache-Control": "no-store"},
            )
        if is_browser_fetch(accept, sec_fetch_mode, x_req_with):
            return JSONResponse(
                {
                    "ok": False,
                    "error": "Session expired — reload to sign in",
                    "login_url": login_redirect_url(prefix, cookie_path(prefix)),
                },
                status_code=401,
                headers={"Cache-Control": "no-store"},
            )
        return Response(
            "Authentication required\n",
            status_code=401,
            media_type="text/plain; charset=utf-8",
            headers={
                "WWW-Authenticate": f'Basic realm="{AUTH_REALM}"',
                "Cache-Control": "no-store",
            },
        )

    async def auth_login(self, request: Request) -> Response:
        """Mint a persistent ``tn_auth`` cookie after Caddy verifies Basic Auth."""
        prefix = request.scope.get("tn_prefix", "")
        user = (request.headers.get(VERIFIED_USER_HEADER) or "").strip()
        if not user:
            return Response(
                "Authentication required\n",
                status_code=401,
                media_type="text/plain; charset=utf-8",
                headers={"Cache-Control": "no-store"},
            )
        rev = request.headers.get(AUTH_REVISION_HEADER, "")
        token = self.auth.mint(user, rev=rev)
        target = safe_next_url(request.query_params.get("next"), prefix)
        secure = is_https_request(request.url.scheme, request.headers.get("x-forwarded-proto"))
        resp = RedirectResponse(target, status_code=303, headers={"Cache-Control": "no-store"})
        resp.headers.append(
            "set-cookie",
            format_set_cookie(
                token,
                path=cookie_path(prefix),
                max_age=self.auth.ttl_seconds,
                secure=secure,
            ),
        )
        return resp

    async def auth_logout(self, request: Request) -> Response:
        """Clear the persistent ``tn_auth`` cookie."""
        prefix = request.scope.get("tn_prefix", "")
        secure = is_https_request(request.url.scheme, request.headers.get("x-forwarded-proto"))
        home = cookie_path(prefix)
        html = (
            "<!doctype html><html lang='en'><head><meta charset='utf-8'>"
            "<title>Signed out — treenode</title>"
            "<style>body{background:#000;color:#e5e5e5;font-family:system-ui,sans-serif;"
            "max-width:32rem;margin:4rem auto;padding:0 1rem}a{color:#60a5fa}</style></head>"
            f"<body><h1>Signed out</h1><p>Your treenode session cookie has been cleared.</p>"
            f"<p><a href='{home}'>Sign in again</a></p></body></html>"
        )
        resp = HTMLResponse(html, headers={"Cache-Control": "no-store"})
        resp.headers.append(
            "set-cookie",
            format_set_cookie("", path=home, max_age=0, secure=secure),
        )
        return resp

    # ---- admin ------------------------------------------------------------------------

    def _authorized(self, request: Request) -> Response | None:
        if any(k in request.headers for k in (h.decode() for h in _PROXY_HEADERS)):
            return JSONResponse({"error": "admin is only available on the local port"}, 403)
        auth = request.headers.get("authorization", "")
        given = auth[7:] if auth.lower().startswith("bearer ") else ""
        if not self.token or not secrets.compare_digest(given.encode(), self.token.encode()):
            return JSONResponse({"error": "bad or missing token"}, 401)
        return None

    async def admin_list(self, request: Request) -> Response:
        if (denied := self._authorized(request)) is not None:
            return denied
        return JSONResponse({"mounts": self.listing(self.root_path)})

    async def admin_add(self, request: Request) -> Response:
        if (denied := self._authorized(request)) is not None:
            return denied
        try:
            body = await request.json()
        except ValueError:
            return JSONResponse({"error": "expected a JSON body"}, 400)
        if not isinstance(body, dict) or not isinstance(body.get("path"), str) or \
                not isinstance(body.get("name") or "", str):
            return JSONResponse({"error": 'expected {"path": "/abs/file.db", "name": "..."}'}, 400)
        try:
            entry = self.registry.add(body["path"], body.get("name") or None,
                                      create=bool(body.get("create")),
                                      readonly=bool(body.get("readonly")))
        except TreenodeError as e:
            return JSONResponse({"error": str(e)}, 400)
        return JSONResponse(entry.describe(self.root_path))

    async def admin_remove(self, request: Request) -> Response:
        if (denied := self._authorized(request)) is not None:
            return denied
        try:
            entry = self.registry.remove(request.path_params["name"])
        except TreenodeError as e:
            return JSONResponse({"error": str(e)}, 404)
        return JSONResponse({"removed": entry.name, "path": str(entry.path)})


def create_server(*, root_path: str = "", token: str | None = None,
                  mounts_file: Path | None = None, default_currency: str = "AUD",
                  undo_depth: int = 1000, write_stats: bool = False,
                  debug_api: bool = False, toasts_off: list[str] | None = None,
                  auth_secret: str | None = None,
                  session_ttl_seconds: int = DEFAULT_SESSION_TTL) -> Server:
    set_client_options(write_stats=write_stats, debug_api=debug_api, toasts_off=toasts_off)
    registry = Registry(mounts_file, default_currency=default_currency, undo_depth=undo_depth)
    return Server(registry, root_path=root_path, token=token,
                  auth_secret=auth_secret, session_ttl_seconds=session_ttl_seconds)
