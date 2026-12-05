"""Dynamic PWA manifest and Service Worker generation, scoped to X-Forwarded-Prefix."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

from starlette.responses import JSONResponse, Response

STATIC = Path(__file__).parent / "static"


def _asset_version() -> str:
    h = hashlib.sha256()
    for rel in (
        "daisyui.min.css",
        "app.css",
        "app/app.js",
        "app/app.css",
        "icons/icon-192.png",
        "icons/icon-512.png",
    ):
        p = STATIC / rel
        if p.is_file():
            st = p.stat()
            h.update(f"{rel}:{st.st_size}:{st.st_mtime_ns}".encode())
    return h.hexdigest()[:12]


def manifest_response(prefix: str, *, title: str = "treenode") -> JSONResponse:
    p = prefix.rstrip("/")
    start = f"{p}/" if p else "/"
    data = {
        "id": start,
        "name": title,
        "short_name": "treenode",
        "description": "Local-first hierarchical tree node editor",
        "start_url": start,
        "scope": start,
        "display": "standalone",
        "background_color": "#000000",
        "theme_color": "#000000",
        "icons": [
            {
                "src": f"{p}/static/icons/icon-192.png",
                "sizes": "192x192",
                "type": "image/png",
                "purpose": "any",
            },
            {
                "src": f"{p}/static/icons/icon-512.png",
                "sizes": "512x512",
                "type": "image/png",
                "purpose": "any",
            },
            {
                "src": f"{p}/static/icons/icon-512-maskable.png",
                "sizes": "512x512",
                "type": "image/png",
                "purpose": "maskable",
            },
        ],
    }
    return JSONResponse(
        data,
        media_type="application/manifest+json; charset=utf-8",
        headers={"Cache-Control": "no-cache"},
    )


def sw_response(prefix: str) -> Response:
    p = prefix.rstrip("/")
    scope = f"{p}/" if p else "/"
    ver = _asset_version()
    precache = [
        scope,
        f"{p}/manifest.webmanifest",
        f"{p}/static/daisyui.min.css",
        f"{p}/static/app.css",
        f"{p}/static/icons/icon-192.png",
        f"{p}/static/icons/icon-512.png",
        f"{p}/static/icons/icon-512-maskable.png",
        f"{p}/static/icons/apple-touch-icon.png",
    ]
    if (STATIC / "app" / "app.js").is_file():
        precache.append(f"{p}/static/app/app.js")
    if (STATIC / "app" / "app.css").is_file():
        precache.append(f"{p}/static/app/app.css")

    js = f"""/* treenode offline PWA service worker (generated, scoped to {scope}) */
const PREFIX = {json.dumps(p)};
const SCOPE = {json.dumps(scope)};
const CACHE_NAME = {json.dumps("treenode-pwa-" + ver)};
const PRECACHE = {json.dumps(precache)};

self.addEventListener("install", (event) => {{
  event.waitUntil((async () => {{
    const cache = await caches.open(CACHE_NAME);
    await Promise.all(PRECACHE.map(async (url) => {{
      try {{
        const headers = url === SCOPE ? {{ Accept: "text/html,application/xhtml+xml,*/*;q=0.8" }} : undefined;
        const req = new Request(url, {{ credentials: "same-origin", cache: "reload", headers }});
        const resp = await fetch(req);
        if (resp && resp.ok) {{
          await cache.put(url, resp.clone());
        }}
      }} catch (_) {{
        // Ignore individual asset failures during install
      }}
    }}));
  }})());
}});

self.addEventListener("activate", (event) => {{
  event.waitUntil((async () => {{
    const keys = await caches.keys();
    await Promise.all(
      keys.filter((k) => k.startsWith("treenode-pwa-") && k !== CACHE_NAME)
          .map((k) => caches.delete(k))
    );
    await self.clients.claim();
  }})());
}});

self.addEventListener("message", (event) => {{
  if (event.data && event.data.type === "SKIP_WAITING") {{
    self.skipWaiting();
  }}
}});

function isBypassPath(pathname) {{
  const rel = PREFIX && pathname.startsWith(PREFIX) ? pathname.slice(PREFIX.length) : pathname;
  if (rel.startsWith("/api/") || rel.startsWith("/admin/") || rel === "/auth" || rel.startsWith("/auth/")) return true;
  // Also bypass per-mount API endpoints: /<mount>/api/...
  const parts = rel.split("/").filter(Boolean);
  if (parts.length >= 2 && parts[1] === "api") return true;
  if (parts.length >= 1 && (parts[0] === "poll" || parts[1] === "poll")) return true;
  return false;
}}

function isStaticPath(pathname) {{
  const rel = PREFIX && pathname.startsWith(PREFIX) ? pathname.slice(PREFIX.length) : pathname;
  if (rel.startsWith("/static/") || rel === "/manifest.webmanifest") return true;
  const parts = rel.split("/").filter(Boolean);
  return parts.length >= 2 && parts[1] === "static";
}}

self.addEventListener("fetch", (event) => {{
  const req = event.request;
  if (req.method !== "GET") return;
  const url = new URL(req.url);
  if (url.origin !== self.location.origin) return;
  if (PREFIX && !url.pathname.startsWith(PREFIX + "/") && url.pathname !== PREFIX) return;
  if (isBypassPath(url.pathname)) return;

  if (req.mode === "navigate") {{
    event.respondWith((async () => {{
      const cache = await caches.open(CACHE_NAME);
      try {{
        const net = await fetch(req);
        if (net && net.ok) {{
          // Refresh cached root shell on successful navigation
          const ct = net.headers.get("content-type") || "";
          if (ct.includes("text/html")) {{
            cache.put(req.url, net.clone()).catch(() => {{}});
            if (url.pathname === SCOPE || url.pathname === PREFIX) {{
              cache.put(SCOPE, net.clone()).catch(() => {{}});
            }}
          }}
        }}
        return net;
      }} catch (_) {{
        // Offline navigation: serve cached page or app shell so SPA boots offline
        const exact = await cache.match(req.url, {{ ignoreSearch: true }});
        if (exact) return exact;
        const shell = await cache.match(SCOPE);
        if (shell) return shell;
        return new Response("Offline — app shell not cached yet.", {{
          status: 503,
          headers: {{ "Content-Type": "text/plain; charset=utf-8" }},
        }});
      }}
    }})());
    return;
  }}

  if (isStaticPath(url.pathname)) {{
    event.respondWith((async () => {{
      const cache = await caches.open(CACHE_NAME);
      const cached = await cache.match(req, {{ ignoreSearch: true }});
      if (cached) return cached;
      try {{
        const net = await fetch(req);
        if (net && net.ok) {{
          cache.put(req, net.clone()).catch(() => {{}});
        }}
        return net;
      }} catch (_) {{
        // Fallback: try mapping /<mount>/static/... to /static/...
        const idx = url.pathname.indexOf("/static/");
        if (idx !== -1) {{
          const topStatic = await cache.match(PREFIX + url.pathname.slice(idx), {{ ignoreSearch: true }});
          if (topStatic) return topStatic;
        }}
        return new Response("", {{ status: 504 }});
      }}
    }})());
  }}
}});
"""
    return Response(
        js,
        media_type="application/javascript; charset=utf-8",
        headers={
            "Cache-Control": "no-cache",
            "Service-Worker-Allowed": scope,
        },
    )
