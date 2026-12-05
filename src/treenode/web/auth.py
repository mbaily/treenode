"""Signed persistent session cookies for Caddy ``forward_auth``.

Caddy authenticates the user once on ``/auth/login`` using ``basic_auth``
(against ``/etc/caddy/treenode-users``) and passes ``X-Treenode-Verified-User``
to this app. ``/auth/login`` mints a long-lived HMAC-SHA256 signed ``tn_auth``
cookie (``HttpOnly; Secure; SameSite=Lax``) and redirects back to ``next``.

Subsequent browser requests are checked by Caddy ``forward_auth`` against
``/auth/check``:
- Valid ``tn_auth`` cookie -> ``200 OK`` (with ``X-Treenode-User``).
- Missing/invalid cookie on a browser page navigation -> ``302 Found`` to
  ``{prefix}/auth/login?next=...``.
- Missing/invalid cookie on a browser fetch/API/asset request -> ``401`` JSON
  *without* ``WWW-Authenticate`` so background polling never triggers a browser
  Basic Auth popup.
- Missing/invalid cookie on a non-browser client -> ``401`` with
  ``WWW-Authenticate: Basic realm="treenode"``.

Non-browser clients sending ``Authorization: Basic ...`` (TUI remote sync, CLI,
iOS Shortcuts) bypass ``forward_auth`` via Caddy's ``@treenode_basic`` matcher.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import time
from dataclasses import dataclass
from urllib.parse import quote, urlsplit

AUTH_COOKIE = "tn_auth"
DEFAULT_SESSION_TTL = 90 * 24 * 3600  # 90 days
VERIFIED_USER_HEADER = "x-treenode-verified-user"
AUTH_REVISION_HEADER = "x-treenode-auth-revision"
AUTH_REALM = "treenode"
_MAX_TOKEN_LEN = 2048
_CLOCK_SKEW_SECS = 300


@dataclass(frozen=True)
class SessionClaims:
    user: str
    iat: int
    exp: int
    rev: str = ""


def _b64url_encode(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _b64url_decode(text: str) -> bytes | None:
    if not text:
        return None
    pad = "=" * (-len(text) % 4)
    try:
        return base64.urlsafe_b64decode(text + pad)
    except Exception:
        return None


class AuthSessions:
    """Stateless HMAC-SHA256 signed session cookie issuer/verifier."""

    def __init__(self, secret: str | bytes, ttl_seconds: int = DEFAULT_SESSION_TTL):
        raw = secret.encode("utf-8") if isinstance(secret, str) else bytes(secret)
        if not raw:
            raise ValueError("auth secret must not be empty")
        self._key = hashlib.sha256(b"treenode-web-auth-v1:" + raw).digest()
        self.ttl_seconds = max(60, int(ttl_seconds))

    def _sign(self, payload_b64: str) -> str:
        sig = hmac.new(self._key, payload_b64.encode("ascii"), hashlib.sha256).digest()
        return _b64url_encode(sig)

    def mint(self, user: str, *, rev: str = "", now: int | None = None) -> str:
        clean_user = user.strip()
        if not clean_user or len(clean_user) > 256:
            raise ValueError("invalid username")
        ts = int(time.time()) if now is None else int(now)
        payload = {
            "v": 1,
            "u": clean_user,
            "iat": ts,
            "exp": ts + self.ttl_seconds,
            "rev": rev,
        }
        payload_b64 = _b64url_encode(
            json.dumps(payload, separators=(",", ":"), ensure_ascii=True).encode("ascii")
        )
        return f"{payload_b64}.{self._sign(payload_b64)}"

    def verify(
        self,
        token: str | None,
        *,
        expected_rev: str | None = "",
        now: int | None = None,
    ) -> SessionClaims | None:
        if not token or not isinstance(token, str) or len(token) > _MAX_TOKEN_LEN:
            return None
        payload_b64, sep, sig_b64 = token.partition(".")
        if not sep or "." in sig_b64 or not payload_b64 or not sig_b64:
            return None
        expected_sig = self._sign(payload_b64)
        if not hmac.compare_digest(sig_b64, expected_sig):
            return None
        raw = _b64url_decode(payload_b64)
        if raw is None:
            return None
        try:
            data = json.loads(raw.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            return None
        if not isinstance(data, dict) or data.get("v") != 1:
            return None
        user = data.get("u")
        iat = data.get("iat")
        exp = data.get("exp")
        rev = data.get("rev", "")
        if (
            not isinstance(user, str)
            or not user.strip()
            or len(user) > 256
            or type(iat) is not int
            or type(exp) is not int
            or not isinstance(rev, str)
        ):
            return None
        ts = int(time.time()) if now is None else int(now)
        if exp <= ts or iat > ts + _CLOCK_SKEW_SECS:
            return None
        if expected_rev is not None and not hmac.compare_digest(rev, expected_rev):
            return None
        return SessionClaims(user=user, iat=iat, exp=exp, rev=rev)

    def should_refresh(self, claims: SessionClaims, *, now: int | None = None) -> bool:
        ts = int(time.time()) if now is None else int(now)
        return (claims.exp - ts) < (self.ttl_seconds // 2)


def cookie_path(prefix: str) -> str:
    p = prefix.rstrip("/")
    return f"{p}/" if p else "/"


def is_https_request(scheme: str, x_forwarded_proto: str | None) -> bool:
    if (scheme or "").lower() == "https":
        return True
    if x_forwarded_proto:
        first = x_forwarded_proto.split(",")[0].strip().lower()
        return first == "https"
    return False


def format_set_cookie(
    value: str,
    *,
    path: str,
    max_age: int,
    secure: bool,
) -> str:
    parts = [
        f"{AUTH_COOKIE}={value}",
        f"Path={path}",
        f"Max-Age={max_age}",
        "HttpOnly",
        "SameSite=Lax",
    ]
    if secure:
        parts.append("Secure")
    return "; ".join(parts)


def get_cookie_from_header(cookie_header: str | None, name: str = AUTH_COOKIE) -> str | None:
    """Parse a single cookie value without failing on unrelated malformed cookies."""
    if not cookie_header:
        return None
    for part in cookie_header.split(";"):
        k, sep, v = part.partition("=")
        if sep and k.strip() == name:
            return v.strip().strip('"')
    return None


def safe_next_url(raw: str | None, prefix: str) -> str:
    """Validate a post-login redirect target (strictly same-origin within ``prefix``)."""
    default = cookie_path(prefix)
    if not raw or not isinstance(raw, str):
        return default
    if "\\" in raw or any(ord(c) < 0x20 or ord(c) == 0x7F for c in raw):
        return default
    parts = urlsplit(raw)
    if parts.scheme or parts.netloc:
        return default
    path = parts.path
    if not path or path.startswith("//"):
        return default
    p = prefix.rstrip("/")
    if p:
        if path == p:
            path = p + "/"
            rel = "/"
        elif path.startswith(p + "/"):
            rel = path[len(p):]
        else:
            return default
    else:
        if not path.startswith("/"):
            return default
        rel = path
    if rel == "/auth" or rel.startswith("/auth/") or rel == "/admin" or rel.startswith("/admin/"):
        return default
    return path + (f"?{parts.query}" if parts.query else "")


def build_public_uri(fwd_uri: str | None, prefix: str) -> str:
    """Combine ``X-Forwarded-Prefix`` and ``X-Forwarded-Uri`` into a safe redirect target."""
    p = prefix.rstrip("/")
    uri = (fwd_uri or "/").strip() or "/"
    if p and (uri == p or uri.startswith(p + "/") or uri.startswith(p + "?")):
        full = uri
    else:
        full = f"{p}{uri if uri.startswith('/') else '/' + uri}"
    return safe_next_url(full, prefix)


def login_redirect_url(prefix: str, target: str) -> str:
    p = prefix.rstrip("/")
    safe_target = safe_next_url(target, prefix)
    return f"{p}/auth/login?next={quote(safe_target, safe='/')}"


def is_browser_navigation(
    method: str,
    uri: str,
    accept: str,
    sec_fetch_mode: str,
    x_requested_with: str,
) -> bool:
    if (method or "GET").upper() not in ("GET", "HEAD"):
        return False
    path = urlsplit(uri or "/").path
    parts = [seg for seg in path.split("/") if seg]
    if "api" in parts or "static" in parts:
        return False
    if path.endswith("/sw.js") or path.endswith("/manifest.webmanifest"):
        return False
    xrw = (x_requested_with or "").lower()
    if xrw == "treenode" or "xmlhttprequest" in xrw:
        return False
    sfm = (sec_fetch_mode or "").lower()
    if sfm:
        return sfm == "navigate"
    return "text/html" in (accept or "").lower()


def is_browser_fetch(accept: str, sec_fetch_mode: str, x_requested_with: str) -> bool:
    """True when the caller is a browser fetch/subresource that must not get Basic challenge."""
    if (sec_fetch_mode or "").strip():
        return True
    xrw = (x_requested_with or "").lower()
    if xrw == "treenode" or "xmlhttprequest" in xrw:
        return True
    return "application/json" in (accept or "").lower()
