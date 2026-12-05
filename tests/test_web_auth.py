"""Tests for Caddy forward_auth persistent cookie sessions."""

from __future__ import annotations

import time
from urllib.parse import parse_qs, urlsplit

import pytest
from starlette.testclient import TestClient

from treenode.core import ops
from treenode.core.store import Store
from treenode.errors import ValidationError
from treenode.web.auth import (
    AUTH_COOKIE,
    AuthSessions,
    build_public_uri,
    safe_next_url,
)
from treenode.web.server import create_server


def test_auth_sessions_mint_verify_and_refresh():
    auth = AuthSessions("super-secret-key", ttl_seconds=3600)
    now = 1_700_000_000
    tok = auth.mint("alice", rev="rev1", now=now)

    claims = auth.verify(tok, expected_rev="rev1", now=now + 10)
    assert claims is not None
    assert claims.user == "alice"
    assert claims.rev == "rev1"
    assert not auth.should_refresh(claims, now=now + 100)
    assert auth.should_refresh(claims, now=now + 2000)

    # Expired
    assert auth.verify(tok, expected_rev="rev1", now=now + 3600) is None
    # Wrong revision
    assert auth.verify(tok, expected_rev="rev2", now=now + 10) is None
    # Tampered signature / payload
    assert auth.verify(tok[:-1] + ("A" if tok[-1] != "A" else "B"), expected_rev="rev1", now=now + 10) is None
    assert auth.verify("not-a-token", expected_rev="rev1", now=now + 10) is None
    # Wrong secret
    other = AuthSessions("different-secret", ttl_seconds=3600)
    assert other.verify(tok, expected_rev="rev1", now=now + 10) is None


def test_safe_next_url_blocks_open_redirects():
    prefix = "/treenode_web"
    assert (
        safe_next_url(
            "/treenode_web/work/todos?path=Todos%20Nov%202026/Todos%202026-12-06",
            prefix,
        )
        == "/treenode_web/work/todos?path=Todos%20Nov%202026/Todos%202026-12-06"
    )
    assert safe_next_url("/treenode_web", prefix) == "/treenode_web/"

    for bad in (
        "",
        None,
        "https://evil.example/treenode_web/",
        "//evil.example/treenode_web/",
        "/\\evil.example",
        "/other_app/foo",
        "/treenode_web/auth/login",
        "/treenode_web/auth/logout",
        "/treenode_web/admin/mounts",
        "/treenode_web/ok\r\nSet-Cookie: evil=1",
    ):
        assert safe_next_url(bad, prefix) == "/treenode_web/", bad

    assert (
        build_public_uri("/work/todos?path=Todos%202026", prefix)
        == "/treenode_web/work/todos?path=Todos%202026"
    )
    assert (
        build_public_uri("/treenode_web/work/", prefix)
        == "/treenode_web/work/"
    )


def test_auth_login_check_and_logout_flow(tmp_path):
    db = tmp_path / "work.db"
    s = Store.open(db)
    ops.create_node(s, "Milk")
    s.close()

    srv = create_server(
        token="admin-tok",
        auth_secret="test-auth-secret",
        mounts_file=tmp_path / "m.json",
    )
    srv.registry.add(db, "work")
    try:
        c = TestClient(srv, follow_redirects=False)
        hdrs = {
            "X-Forwarded-Prefix": "/treenode_web",
            "X-Forwarded-Proto": "https",
        }

        # 1. /auth/login rejects requests without Caddy's verified user header
        r_unauth = c.get("/auth/login", headers=hdrs)
        assert r_unauth.status_code == 401
        assert "set-cookie" not in r_unauth.headers

        # 2. Unauthenticated browser navigation -> 302 to /treenode_web/auth/login?next=...
        r_nav = c.get(
            "/auth/check",
            headers={
                **hdrs,
                "X-Forwarded-Method": "GET",
                "X-Forwarded-Uri": "/work/todos?path=Todos%20Nov%202026/Todos%202026-12-06",
                "Accept": "text/html,application/xhtml+xml",
                "Sec-Fetch-Mode": "navigate",
            },
        )
        assert r_nav.status_code == 302
        assert r_nav.headers["cache-control"] == "no-store"
        loc = r_nav.headers["location"]
        assert loc.startswith("/treenode_web/auth/login?next=")
        parsed_next = parse_qs(urlsplit(loc).query)["next"][0]
        assert parsed_next == "/treenode_web/work/todos?path=Todos%20Nov%202026/Todos%202026-12-06"

        # 3. Unauthenticated browser fetch/API -> 401 JSON WITHOUT WWW-Authenticate
        for uri, extra in (
            ("/work/api/sync/pull?since=1", {"Accept": "application/json", "Sec-Fetch-Mode": "cors"}),
            ("/api/mounts", {"Accept": "application/json"}),
            ("/sw.js", {"Accept": "*/*", "Sec-Fetch-Mode": "same-origin"}),
            ("/manifest.webmanifest", {"Accept": "*/*", "Sec-Fetch-Mode": "cors"}),
            ("/work/api/sync/push", {"X-Forwarded-Method": "POST", "X-Requested-With": "treenode"}),
        ):
            r_api = c.get(
                "/auth/check",
                headers={**hdrs, "X-Forwarded-Method": "GET", "X-Forwarded-Uri": uri, **extra},
            )
            assert r_api.status_code == 401, uri
            assert "www-authenticate" not in r_api.headers, uri
            assert r_api.json()["ok"] is False

        # 4. Plain non-browser client -> 401 with Basic realm="treenode"
        r_curl = c.get(
            "/auth/check",
            headers={**hdrs, "X-Forwarded-Method": "GET", "X-Forwarded-Uri": "/", "Accept": "*/*"},
        )
        assert r_curl.status_code == 401
        assert r_curl.headers["www-authenticate"] == 'Basic realm="treenode"'

        # 5. Caddy-verified /auth/login mints HttpOnly Secure SameSite=Lax cookie and redirects back
        r_login = c.get(
            f"/auth/login?next={parsed_next}",
            headers={**hdrs, "X-Treenode-Verified-User": "alice"},
        )
        assert r_login.status_code == 303
        assert r_login.headers["location"] == parsed_next
        assert r_login.headers["cache-control"] == "no-store"
        sc = r_login.headers["set-cookie"]
        assert f"{AUTH_COOKIE}=" in sc
        assert "Path=/treenode_web/" in sc
        assert "HttpOnly" in sc
        assert "SameSite=Lax" in sc
        assert "Secure" in sc

        # Extract cookie value
        cookie_val = sc.split(";", 1)[0].split("=", 1)[1]

        # 6. Subsequent /auth/check with cookie succeeds
        r_ok = c.get(
            "/auth/check",
            headers={
                **hdrs,
                "X-Forwarded-Method": "GET",
                "X-Forwarded-Uri": "/work/todos",
                "Cookie": f"other=foo; {AUTH_COOKIE}={cookie_val}; junk",
            },
        )
        assert r_ok.status_code == 200
        assert r_ok.headers["x-treenode-user"] == "alice"

        # 7. /auth/logout clears the cookie
        r_out = c.get("/auth/logout", headers=hdrs)
        assert r_out.status_code == 200
        assert "Max-Age=0" in r_out.headers["set-cookie"]
        assert "Path=/treenode_web/" in r_out.headers["set-cookie"]
    finally:
        srv.registry.close_all()


def test_seamless_basic_auth_migration_and_sliding_refresh(tmp_path):
    db = tmp_path / "work.db"
    s = Store.open(db)
    ops.create_node(s, "Task")
    s.close()

    srv = create_server(
        token="admin-tok",
        auth_secret="test-auth-secret",
        session_ttl_seconds=3600,
        mounts_file=tmp_path / "m.json",
    )
    srv.registry.add(db, "work")
    try:
        c = TestClient(srv, follow_redirects=False)
        hdrs = {
            "X-Forwarded-Prefix": "/treenode_web",
            "X-Forwarded-Proto": "https",
        }

        # Existing browser tab with cached Basic Auth gets tn_auth silently on HTML GET
        r_html = c.get(
            "/",
            headers={**hdrs, "Accept": "text/html", "X-Treenode-Verified-User": "alice"},
        )
        assert r_html.status_code == 200
        sc_headers = r_html.headers.get_list("set-cookie")
        assert any(h.startswith(f"{AUTH_COOKIE}=") and "Path=/treenode_web/" in h for h in sc_headers)

        # JSON API request with Basic Auth does NOT receive Set-Cookie
        r_json = c.get(
            "/api/mounts",
            headers={**hdrs, "Accept": "application/json", "X-Treenode-Verified-User": "alice"},
        )
        assert r_json.status_code == 200
        assert not any(h.startswith(f"{AUTH_COOKIE}=") for h in r_json.headers.get_list("set-cookie"))

        # Fresh cookie is NOT re-issued on every page load
        fresh_tok = srv.auth.mint("alice")
        r_fresh = c.get(
            "/",
            headers={**hdrs, "Accept": "text/html", "Cookie": f"{AUTH_COOKIE}={fresh_tok}"},
        )
        assert r_fresh.status_code == 200
        assert not any(h.startswith(f"{AUTH_COOKIE}=") for h in r_fresh.headers.get_list("set-cookie"))

        # Expiring cookie (> half TTL old) IS silently refreshed
        old_tok = srv.auth.mint("alice", now=int(time.time()) - 2500)
        r_ref = c.get(
            "/",
            headers={**hdrs, "Accept": "text/html", "Cookie": f"{AUTH_COOKIE}={old_tok}"},
        )
        assert r_ref.status_code == 200
        ref_headers = [h for h in r_ref.headers.get_list("set-cookie") if h.startswith(f"{AUTH_COOKIE}=")]
        assert len(ref_headers) == 1
        new_tok = ref_headers[0].split(";", 1)[0].split("=", 1)[1]
        assert new_tok != old_tok
        assert srv.auth.verify(new_tok) is not None
    finally:
        srv.registry.close_all()


def test_sw_bypasses_auth_and_auth_name_is_reserved(tmp_path):
    db = tmp_path / "a.db"
    Store.open(db).close()
    srv = create_server(token="t", mounts_file=tmp_path / "m.json")
    try:
        c = TestClient(srv)
        sw = c.get("/sw.js", headers={"X-Forwarded-Prefix": "/treenode_web"})
        assert sw.status_code == 200
        assert 'rel.startsWith("/auth/")' in sw.text

        with pytest.raises(ValidationError):
            srv.registry.add(db, "auth")
    finally:
        srv.registry.close_all()
